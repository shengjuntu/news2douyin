"""Durable polling against the same typed observation contract as manual refresh."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event

from fastapi import HTTPException
import pytest
from sqlmodel import Session, select

from news2douyin.storage.articles import lock_news
from news2douyin.storage.db import create_schema, make_engine
from news2douyin.storage.models import NewsWriteLock
from news2douyin.trade_needs import service as registry
from news2douyin.trade_needs.service import need_key, replace_subscriptions, save_matter
from news2douyin.trade_observations import MonthlyQuery
from news2douyin.trade_review import observations
from news2douyin.trade_review.observation_models import TradeObservationVersion
from news2douyin.trade_review.runtime import PEER, REFRESH_SECONDS, RETRY_SECONDS, ObservationPollWorker
from news2douyin.trade_review.runtime_models import TradeReviewPeer, TradeReviewPoll
from test_postgres_integration import postgres_url  # noqa: F401

QUERY = MonthlyQuery('trade_value', 156, 842, 'X', 'H6', '850152', '202510')
OTHER = MonthlyQuery('trade_value', 156, 392, 'X', 'H6', '850152', '202510')
NOW = datetime(2026, 12, 7, 4, tzinfo=timezone.utc)


@pytest.fixture(params=['sqlite', 'postgres'])
def poll_engine(request, tmp_path, monkeypatch):
    target = (f'sqlite:///{tmp_path / "observations.db"}' if request.param == 'sqlite'
              else request.getfixturevalue('postgres_url'))
    engine = make_engine(target)
    create_schema(engine)
    with Session(engine) as session:
        session.add(NewsWriteLock(name='collection'))
        session.commit()
    monkeypatch.delenv('NEWS2DOUYIN_TRADE_REVIEW_AUTO', raising=False)
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_VIEW_BASE_URL', 'https://trade.example')
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_VIEW_API_KEY', 'poll-fixture')
    monkeypatch.setattr(registry, '_stamp', lambda: (NOW - timedelta(days=1)).isoformat())
    try:
        yield engine
    finally:
        engine.dispose()


class Peer:
    def __init__(self, engine):
        self.engine = engine
        self.calls = []
        self.value = 175
        self.online = True

    def monthly(self, query):
        # A short DB writer remains possible during the external request.
        with Session(self.engine) as session:
            lock_news(session, 'poll-test-probe')
            session.commit()
        self.calls.append(query.params())
        if not self.online:
            raise HTTPException(504, 'TradeView 暂未响应')
        return dict(contract_version=1, query=query.params(),
                    coverage=dict(publication='published', local='verified', record='present'),
                    value=self.value, unit='USD',
                    evidence=dict(provider='UN Comtrade', revision=str(self.value),
                                  files=[dict(file_id=1, task_id=2, sha256='a' * 64)]))


def enroll(engine, owner, matter, *queries):
    with Session(engine) as session:
        save_matter(session, matter, matter)
        replace_subscriptions(session, owner, matter, queries)
        session.commit()


def test_coalesced_refresh_and_restart_publish_only_new_versions(poll_engine):
    enroll(poll_engine, 'manual:one', 'matter-one', QUERY)
    enroll(poll_engine, 'manual:two', 'matter-two', QUERY)
    peer = Peer(poll_engine)
    worker = ObservationPollWorker(poll_engine, client_factory=lambda: peer)
    assert worker.step(NOW)
    assert peer.calls == [QUERY.params()]
    with Session(poll_engine) as session:
        row = session.get(TradeReviewPoll, need_key(QUERY))
        assert row.due_at == NOW.timestamp() + REFRESH_SECONDS and row.error == ''
        for matter in ('matter-one', 'matter-two'):
            assert observations.latest(session, matter)[0]['payload']['value'] == 175

    restarted = ObservationPollWorker(poll_engine, client_factory=lambda: peer)
    assert not restarted.step(NOW + timedelta(seconds=REFRESH_SECONDS-1))
    assert restarted.step(NOW + timedelta(seconds=REFRESH_SECONDS))
    peer.value = 225
    assert restarted.step(NOW + timedelta(seconds=2*REFRESH_SECONDS))
    with Session(poll_engine) as session:
        versions = session.exec(select(TradeObservationVersion).order_by(TradeObservationVersion.version)).all()
        assert [item.version for item in versions] == [1, 2]
        old = observations.latest(session, 'matter-one', as_of=NOW + timedelta(seconds=2*REFRESH_SECONDS))
        assert old[0]['payload']['value'] == 175
        assert observations.latest(session, 'matter-two')[0]['payload']['value'] == 225


def test_peer_cooldown_survives_restart_and_no_config_means_no_read(poll_engine, monkeypatch):
    enroll(poll_engine, 'manual:one', 'matter-one', QUERY, OTHER)
    peer = Peer(poll_engine)
    worker = ObservationPollWorker(poll_engine, client_factory=lambda: peer)
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_REVIEW_AUTO', '0')
    assert not worker.step(NOW)
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_REVIEW_AUTO', '1')
    monkeypatch.delenv('NEWS2DOUYIN_TRADE_VIEW_API_KEY')
    assert not worker.step(NOW) and peer.calls == []
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_VIEW_API_KEY', 'poll-fixture')

    peer.online = False
    assert worker.step(NOW)
    assert len(peer.calls) == 1
    with Session(poll_engine) as session:
        state = session.get(TradeReviewPeer, PEER)
        assert state.cooldown_until == NOW.timestamp() + RETRY_SECONDS

    restarted = ObservationPollWorker(poll_engine, client_factory=lambda: peer)
    assert not restarted.step(NOW + timedelta(seconds=100))
    assert len(peer.calls) == 1
    peer.online = True
    retry = NOW + timedelta(seconds=RETRY_SECONDS)
    assert restarted.step(retry) and restarted.step(retry)
    assert len(peer.calls) == 3
    with Session(poll_engine) as session:
        assert session.get(TradeReviewPeer, PEER).cooldown_until == 0
        assert not any(row.error for row in session.exec(select(TradeReviewPoll)))


def test_concurrent_worker_does_not_fetch_while_peer_lease_is_owned(poll_engine):
    enroll(poll_engine, 'manual:one', 'matter-one', QUERY)
    started, release = Event(), Event()

    class WaitingPeer(Peer):
        def monthly(self, query):
            started.set()
            assert release.wait(timeout=8)
            return super().monthly(query)

    peer = WaitingPeer(poll_engine)
    worker = ObservationPollWorker(poll_engine, client_factory=lambda: peer)
    candidate = ObservationPollWorker(poll_engine, client_factory=lambda: peer)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(worker.step, NOW)
        try:
            assert started.wait(timeout=5)
            assert not candidate.step(NOW)
        finally:
            release.set()
        assert running.result(timeout=5)
    assert peer.calls == [QUERY.params()]

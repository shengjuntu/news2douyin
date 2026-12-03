"""Exercise calendar boundaries, idempotent scheduling, and interrupted publications."""
from datetime import datetime, timedelta, timezone

from sqlmodel import Session
import pytest

from news2douyin.semantic import daily
from news2douyin.semantic.daily_models import SemanticMapDay
from news2douyin.semantic.models import ActionVector, ActionVectorControl, SemanticDayChange
from news2douyin.storage.db import create_schema, make_engine
from test_postgres_integration import postgres_url


@pytest.fixture(params=['sqlite', 'postgres'])
def map_engine(request, tmp_path):
    url = (request.getfixturevalue('postgres_url') if request.param == 'postgres'
           else 'sqlite:///' + str(tmp_path / 'map.db'))
    engine = make_engine(url)
    create_schema(engine)
    with Session(engine) as session:
        session.add(ActionVectorControl(key='scan', done=True))
        session.commit()
    yield engine
    engine.dispose()


def test_calendar_midnight_resume_and_late_context(map_engine, monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_SEMANTIC_MAP_TIME', '00:30')
    worker = daily.SemanticMapWorker(map_engine)
    before = datetime(2026, 11, 24, 16, 29, tzinfo=timezone.utc)  # Beijing Nov 25
    worker.step(before)
    with Session(map_engine) as s:
        assert daily.read_day(s, '2026-11-23')['revision'] == 1
        assert daily.read_day(s, '2026-11-24')['state'] == 'absent'
        daily.request_days(s, '2026-11-25', '2026-11-25', now=before)
        s.commit()
    worker.step(before)
    worker.step(before + timedelta(minutes=1))
    with Session(map_engine) as s:
        assert daily.latest_published_day(s) == '2026-11-25'
        assert daily.read_day(s, '2026-11-24')['revision'] == 1
        s.add(SemanticDayChange(day='2026-11-21', revision=1))
        s.commit()
        assert daily.read_day(s, '2026-11-25')['stale']
    # A missing historic edition catches up first. Existing 7-day editions
    # wait for the coalescing interval; a manual refresh bypasses that delay.
    worker.step(before + timedelta(minutes=2))
    with Session(map_engine) as s:
        assert daily.read_day(s, '2026-11-25')['revision'] == 1
        daily.request_days(s, '2026-11-25', '2026-11-25', now=before)
        s.commit()
    worker.step(before + timedelta(minutes=3))
    with Session(map_engine) as s:
        assert daily.read_day(s, '2026-11-25')['revision'] == 2
        assert not daily.read_day(s, '2026-11-25')['stale']
    resumed = daily.SemanticMapWorker(map_engine)
    for _ in range(8):
        resumed.step(before + timedelta(days=3, minutes=1))
    with Session(map_engine) as s:
        for day in ['25','26','27']:
            assert daily.read_day(s, '2026-11-' + day)['revision'] >= 1


def test_failed_manual_refresh_keeps_previous_payload_and_expires_lost_lease(map_engine, monkeypatch):
    now = datetime(2026, 11, 25, 4, tzinfo=timezone.utc)
    worker = daily.SemanticMapWorker(map_engine)
    with Session(map_engine) as s:
        daily.request_days(s, '2026-11-25', '2026-11-25', now=now)
        s.commit()
    assert worker.step(now)
    with Session(map_engine) as s:
        original = daily.read_day(s, '2026-11-25')
        daily.request_days(s, '2026-11-25', '2026-11-25', now=now)
        s.commit()
    with monkeypatch.context() as m:
        def fail(*args, **kwargs):
            raise RuntimeError('temporary')
        m.setattr(daily, 'build_layout', fail)
        assert worker.step(now)
    with Session(map_engine) as s:
        snap = daily.read_day(s, '2026-11-25')
        assert snap['state'] == 'failed' and snap['layout'] == original['layout']
        assert snap['revision'] == 1 and snap['error'] == 'RuntimeError'
        daily.request_days(s, '2026-11-25', '2026-11-25', now=now)
        s.commit()
    key, token = daily._claim(map_engine, now)
    assert key == '2026-11-25'
    assert worker.step(now+timedelta(seconds=daily.LEASE_SECONDS+1))
    with Session(map_engine) as s:
        assert daily.read_day(s, key)['revision'] == 2
        assert s.get(SemanticMapDay, key).lease != token


def test_intraday_build_overlapping_daily_close_requeues(map_engine):
    before = datetime(2026, 11, 24, 15, 59, tzinfo=timezone.utc)  # Beijing 23:59
    after = before + timedelta(minutes=31)
    with Session(map_engine) as s:
        daily.request_days(s, '2026-11-24', '2026-11-24', now=before)
        s.commit()
    day, token = daily._claim(map_engine, before)
    assert day == '2026-11-24'
    # A second worker advances the calendar while the old intraday build is finishing.
    with Session(map_engine) as s:
        daily._calendar(s, after)
        s.commit()
    result = daily._layout(map_engine, day, before, lambda: None)
    daily._publish(map_engine, day, token, result, after)
    with Session(map_engine) as s:
        snap = daily.read_day(s, day)
        assert snap['state'] == 'queued' and snap['revision'] == 1
        assert snap['cutoff_at'] == before.isoformat()
    daily.SemanticMapWorker(map_engine).step(after)
    with Session(map_engine) as s:
        snap = daily.read_day(s, day)
        assert snap['revision'] == 2 and snap['state'] == 'empty'
        assert snap['cutoff_at'] == '2026-11-24T16:00:00+00:00'


def test_manual_retry_includes_failed_background_days(map_engine):
    now = datetime(2026, 11, 25, 7, tzinfo=timezone.utc)
    with Session(map_engine) as session:
        for day in ('2026-11-18', '2026-11-19', '2026-11-25'):
            session.add(ActionVector(action_id=day, first_day=day, state='failed'))
        session.commit()
        daily.request_days(session, '2026-11-25', '2026-11-25', now=now)
        session.commit()
        assert session.get(ActionVector, '2026-11-18').state == 'failed'
        assert session.get(ActionVector, '2026-11-19').state == 'pending'
        assert session.get(ActionVector, '2026-11-25').state == 'pending'

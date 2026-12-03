from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session, select

from news2douyin.storage.db import create_schema, make_engine
from news2douyin.world_radar import index_worker
from news2douyin.world_radar.checkpoints import WorldIndexCursor
from news2douyin.world_radar.index_worker import WorldIndexWorker, coverage
from news2douyin.world_radar.models import WorldProgress
from test_world_radar_developments import official, preview


@pytest.fixture
def engine(tmp_path):
    engine = make_engine('sqlite:///' + str(tmp_path / 'story.db'))
    create_schema(engine)
    yield engine
    engine.dispose()


def test_historical_paging_restart_recent_and_late_evidence(engine):
    now = datetime(2026, 11, 25, 5, tzinfo=timezone.utc)
    with Session(engine) as session:
        for n in range(70):
            url = 'https://agency.test/story/' + str(n)
            official(session, str(1000 + n), url, event_date='2022-11-24', stamp='2022-11-24T05:00:00Z')
            if n:
                preview(session, url, 'Shipment suspended after flooding at location ' + str(n))
        session.commit()
    worker = WorldIndexWorker(engine, batch_size=25)
    worker.step(now=now)
    with Session(engine) as session:
        assert session.get(WorldIndexCursor, 'official').history_key == '1045'
        # Imported now while a historical sweep is in progress.
        official(session, '9999', 'https://fresh.test/storm', event_date='2026-11-25', stamp='2026-11-25T04:00:00Z')
        preview(session, 'https://fresh.test/storm', 'Flooding disrupts shipments in the port')
        session.commit()
    worker = WorldIndexWorker(engine, batch_size=25)
    worker.step(now=now)
    with Session(engine) as session:
        assert session.get(WorldProgress, 'gdelt:9999')
        assert session.get(WorldIndexCursor, 'official').scanned == 50
    worker.step(now=now)
    with Session(engine) as session:
        assert len(session.exec(select(WorldProgress.key)).all()) == 70
        status = coverage(session)
        assert status['state'] == 'scanned' and status['scanned'] == 70 and status['indexed'] == 69
        preview(session, 'https://agency.test/story/0', 'Newly archived title for older flood coverage')
        # Lower-key out-of-order historical import be picked up on next complete sweep.
        official(session, '0101', 'https://late.test/archive', event_date='2001-11-25', stamp='2001-11-25T04:00:00Z')
        preview(session, 'https://late.test/archive', 'Older earthquake report from the national agency')
        session.commit()
    for _ in range(3):
        worker.step(now=now + timedelta(hours=7))
    with Session(engine) as session:
        assert session.get(WorldProgress, 'gdelt:1000')
        assert session.get(WorldProgress, 'gdelt:0101')
        assert coverage(session)['indexed'] == 72


def test_cursor_does_not_advance_when_batch_fails(engine, monkeypatch):
    now = datetime(2026, 11, 25, 5, tzinfo=timezone.utc)
    with Session(engine) as session:
        url = 'https://fresh.test/port'
        official(session, '1987', url, event_date='2022-11-24', stamp='2022-11-24T05:00:00Z')
        preview(session, url, 'Earthquake closes the port of the city')
        session.commit()
    with monkeypatch.context() as patch:
        real = index_worker.index_rows

        def broken(session, cards):
            real(session, cards)
            raise RuntimeError('injected failure')

        patch.setattr(index_worker, 'index_rows', broken)
        with pytest.raises(RuntimeError, match='injected failure'):
            WorldIndexWorker(engine).step(now=now)
    with Session(engine) as session:
        assert session.get(WorldProgress, 'gdelt:1987') is None
        assert session.get(WorldIndexCursor, 'official') is None
    WorldIndexWorker(engine).step(now=now)
    with Session(engine) as session:
        assert session.get(WorldProgress, 'gdelt:1987')
        assert coverage(session)['scanned'] == 1


def test_moment_withdrawn_and_event_merged(engine):
    import json
    from news2douyin.storage.models import Article, ArticleEventLink, Event, EventMoment, EventState

    now = datetime(2026, 11, 25, 5, tzinfo=timezone.utc)
    stamp = '2026-11-23T01:00:00Z'
    url = 'https://ports.test/closed'
    with Session(engine) as session:
        session.add_all([Event(event_key='port', event_title='Harbor closure', last_seen_at=stamp),
                         Article(article_key='notice', title='Port closes after flooding', url=url, fetched_at=stamp),
                         ArticleEventLink(event_key='port', article_key='notice'),
                         EventMoment(moment_key='closure', event_key='port', title='Port closes after flooding',
                                     time_kind='occurred', certainty='exact', date_start='2026-11-23', reviewed=True,
                                     sources_json=json.dumps([dict(article_key='notice', revision=1, url=url,
                                                                   title='Port closes after flooding', excerpt='Closure.')]))])
        session.commit()
    worker = WorldIndexWorker(engine)
    worker.step(now=now)
    with Session(engine) as session:
        assert session.exec(select(WorldProgress.key)).all() == ['closure']
        session.get(EventMoment, 'closure').deleted = True
        session.commit()
    worker.step(now=now + timedelta(hours=7))
    with Session(engine) as session:
        assert session.exec(select(WorldProgress.key)).all() == ['local:port']
        session.add(EventState(event_key='port', merged_into='other-port'))
        session.commit()
    worker.step(now=now + timedelta(hours=14))
    with Session(engine) as session:
        assert session.exec(select(WorldProgress.key)).all() == []


def test_maximum_worker_batch_respects_preview_loader_limit(engine):
    with Session(engine) as session:
        for n in range(101):
            official(session, str(1000 + n), 'https://wire.test/story/' + str(n))
        # One malformed historical date should not poison all future pages.
        official(session, '1', 'https://wire.test/bad-date', event_date='2026-11-25T01:00:00')
        session.commit()
    WorldIndexWorker(engine, batch_size=200).step(now=datetime(2026, 11, 26, tzinfo=timezone.utc))
    with Session(engine) as session:
        assert coverage(session)['scanned'] == 102
        assert coverage(session)['state'] == 'scanned'

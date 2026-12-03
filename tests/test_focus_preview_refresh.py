from datetime import datetime, timedelta, timezone
import json

import pytest
from sqlmodel import Session, select

from news2douyin.desk import focus_leads, focus_previews
from news2douyin.desk.focus_models import FocusLead
from news2douyin.desk.models import DeskMeta, RadarEntry, Watch, WatchEvent
from news2douyin.digest.models import DailyDigestIssue
from news2douyin.intake.official_models import OfficialEvent, OfficialFocusUpdate, OfficialMention
from news2douyin.selection.source_models import FocusPreviewUpdate, SourcePreview, SourcePreviewJob
from news2douyin.selection.source_runtime import SourceContentWorker
from news2douyin.storage.articles import identity_key
from news2douyin.storage.db import init_db, make_engine
from news2douyin.storage.models import Event
from test_focus_leads import ARRIVED, cursor
from test_postgres_integration import postgres_url

TITLE = 'Officials discuss tariffs'
EXCERPT = 'The meeting discussed the new tariff schedule.'
URL = 'https://wire.example/tariffs'
STAMP = focus_leads._timestamp


@pytest.fixture(params=['sqlite', 'postgres'])
def preview_engine(request, tmp_path):
    url = (request.getfixturevalue('postgres_url') if request.param == 'postgres'
           else f'sqlite:///{tmp_path / "focus-preview.db"}')
    engine = make_engine(url)
    init_db(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _add_event(session, event_id='123', source=URL):
    event = OfficialEvent(event_id=event_id, event_date=ARRIVED.date().isoformat(),
        first_seen=STAMP(ARRIVED), last_seen=STAMP(ARRIVED), ingested_at=STAMP(ARRIVED),
        feed='events_english', stamp='20261119053000', row_index=1, source_url=source)
    session.add(event)
    return event


def _publish(engine, tmp_path, url=URL):
    key = identity_key({'url': url})
    with Session(engine) as session:
        session.merge(SourcePreviewJob(key=key, source_url=url))
        session.commit()
    worker = SourceContentWorker(engine, tmp_path)
    job = worker._claim()
    assert job['key'] == key
    assert worker._publish(job, dict(title=TITLE, excerpt=EXCERPT, language='en'))


def test_late_publication_is_recalled_without_advancing_other_entries(preview_engine, tmp_path):
    engine = preview_engine
    with Session(engine) as session:
        watch = Watch(key='tariffs', name='关税', kind='长期事件', scope='tariff')
        session.add(watch)
        cursor(session, [watch])
        event = _add_event(session)
        session.add(OfficialFocusUpdate(event_id=event.event_id, available_at=STAMP(ARRIVED)))
        session.commit()

    after = ARRIVED + timedelta(minutes=8)
    assert focus_leads.scan_step(engine, tmp_path, now=after)
    with Session(engine) as session:
        assert session.exec(select(FocusLead)).first() is None
        before = session.get(DeskMeta, focus_leads.CURSOR).value

    _publish(engine, tmp_path)
    assert focus_previews.step(engine)
    assert not focus_previews.step(engine)
    _publish(engine, tmp_path)
    assert focus_previews.step(engine)

    with Session(engine) as session:
        row = session.exec(select(FocusLead)).one()
        assert (row.watch, row.candidate, row.observed_at, row.title, row.excerpt, row.language) == (
            'tariffs', 'gdelt:123', STAMP(ARRIVED), TITLE, EXCERPT, 'en')
        assert session.get(DeskMeta, focus_leads.CURSOR).value == before
        assert session.get(OfficialFocusUpdate, '123').available_at == STAMP(ARRIVED)
        for model in (FocusPreviewUpdate, DailyDigestIssue, Event, RadarEntry, WatchEvent):
            assert session.exec(select(model).limit(1)).first() is None


def test_upgrade_replay_resumes_and_matches_a_mention_only(preview_engine, monkeypatch):
    engine = preview_engine
    monkeypatch.setattr(focus_previews, 'BATCH', 1)
    FocusPreviewUpdate.__table__.drop(engine)  # This queue is absent before the upgrade.
    url = URL + '?utm_medium=news'
    with Session(engine) as session:
        session.add(Watch(key='tariffs', name='关税', kind='长期事件', scope='tariff'))
        _add_event(session, source='https://wire.example/different')
        session.add(OfficialMention(key='mention', event_id='123', doc_identifier=url,
            last_seen=STAMP(ARRIVED), first_feed='mentions_english', last_feed='mentions_english',
            first_stamp='20261119053000', last_stamp='20261119053000', first_row_index=1, last_row_index=1))
        for index, source in enumerate(('https://wire.example/unlinked', url, 'https://wire.example/old')):
            fetched = ARRIVED + (timedelta(days=-40) if index == 2 else timedelta(hours=index))
            session.add(SourcePreview(key=identity_key({'url': source}), source_url=source,
                title=TITLE, excerpt=EXCERPT, fetched_at=STAMP(fetched)))
        session.commit()

    init_db(engine)
    now = ARRIVED + timedelta(days=14)
    assert focus_previews.step(engine, now=now)
    with Session(engine) as session:
        pointer = json.loads(session.get(DeskMeta, focus_previews.BACKFILL).value)
        assert pointer['after'][0] == STAMP(ARRIVED)
        assert session.exec(select(FocusLead)).first() is None

    assert focus_previews.step(engine, now=now)
    assert focus_previews.step(engine, now=now)
    assert not focus_previews.step(engine, now=now)
    with Session(engine) as session:
        row = session.exec(select(FocusLead)).one()
        assert (row.candidate, row.url, row.observed_at) == ('gdelt:123', url, STAMP(ARRIVED))
        assert json.loads(session.get(DeskMeta, focus_previews.BACKFILL).value)['done']


def test_replacement_during_recall_is_available_to_next_tick(preview_engine, tmp_path, monkeypatch):
    engine = preview_engine
    with Session(engine) as session:
        session.add(Watch(key='tariffs', name='关税', kind='长期事件', scope='tariff'))
        _add_event(session)
        session.commit()
    _publish(engine, tmp_path)
    original_store = focus_leads._store

    def replace_before_ack(*args):
        monkeypatch.setattr(focus_leads, '_store', original_store)
        _publish(engine, tmp_path)
        return original_store(*args)

    monkeypatch.setattr(focus_leads, '_store', replace_before_ack)
    now = datetime.now(timezone.utc)
    assert focus_previews.step(engine, now=now)
    with Session(engine) as session:
        assert session.exec(select(FocusPreviewUpdate)).one()
    assert focus_previews.step(engine, now=now)
    with Session(engine) as session:
        assert session.exec(select(FocusPreviewUpdate)).first() is None
        assert session.exec(select(FocusLead)).one().candidate == 'gdelt:123'

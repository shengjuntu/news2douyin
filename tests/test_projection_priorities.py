"""Priorities apply across GDELT feeds while each batch has its own durable offset."""
from datetime import datetime, timezone

from sqlmodel import Session

from news2douyin.intake import projection
from news2douyin.intake.models import IntakeBatch
from news2douyin.intake.official_models import OfficialEvent
from test_intake_projection import archive, line
from test_official_events import engine, _stage, event_line
from test_postgres_integration import postgres_url

NOW = datetime(2026, 12, 4, 4, tzinfo=timezone.utc).timestamp()


def test_newest_batch_feeds_and_priority_classes_all_make_progress(engine, tmp_path, monkeypatch):
    latest, other_live = '20261204040000', '20261204034500'
    recent, history = '20261201000000', '20220223000000'

    def add(feed, stamp, count):
        return archive(engine, tmp_path, [line(stamp, i) for i in range(count)], stamp=stamp, feed=feed)

    en = add('gkg_english', latest, 7)
    tr = add('gkg_translation', latest, 7)
    add('gkg_english', other_live, 7)
    add('gkg_english', recent, 6)
    old = add('gkg_english', history, 2)
    monkeypatch.setattr(projection, 'wall_time', lambda: NOW)

    progress = []
    for _ in range(10):
        # Every step reopens its session; a worker restart cannot reset the cycle.
        assert projection.project_step(engine, tmp_path, limit=1, observer=progress.append)
    assert [row['key'] for row in progress if row['priority'] == 'live'] == [en, tr, en, tr, en, tr]
    assert [row['priority'] for row in progress].count('recent') == 3
    assert progress[-1]['key'] == old
    metrics = {row['feed']: row for row in projection.projection_status(engine)['per_feed']}
    en_metrics = metrics['gkg_english']
    assert en_metrics['last_chunk']['stamp'] == history
    assert en_metrics['latest_processed_stamp'] == en_metrics['last_chunk']['latest_processed_stamp'] == latest
    assert en_metrics['latest_completed_stamp'] == ''
    assert en_metrics['pending_by_priority'] == {'live': 11, 'recent': 3, 'history': 1}
    with Session(engine) as session:
        assert session.get(IntakeBatch, old).projected_offset == 1


def test_history_processed_after_latest_does_not_move_event_or_progress_back(engine, tmp_path, monkeypatch):
    latest, older = '20261204040000', '20220223120000'
    _stage(engine, tmp_path, 'events_english', [event_line(added=older, code='071')], stamp=older)
    _stage(engine, tmp_path, 'events_english', [event_line(added=latest, code='072')], stamp=latest)
    monkeypatch.setattr(projection, 'wall_time', lambda: NOW)
    progress = []
    for _ in range(2):
        assert projection.project_step(engine, tmp_path, limit=1, observer=progress.append)
    assert [row['stamp'] for row in progress] == [latest, older]
    assert progress[-1]['latest_completed_stamp'] == latest
    with Session(engine) as session:
        event = session.get(OfficialEvent, '001234567')
        assert (event.event_code, event.stamp) == ('072', latest)
        assert event.first_seen == '2022-02-23T12:00:00Z'
        assert event.last_seen == '2026-12-04T04:00:00Z'


def test_worker_indexes_legacy_raw_lookup_and_keeps_oldest_matching_identity(engine, tmp_path):
    from sqlalchemy import inspect
    from news2douyin.storage.models import Article
    from news2douyin.intake.projection import ProjectionWorker, import_document

    url = 'https://wire.example/story/oldest'
    with Session(engine) as session:
        # One old row has only a raw URL; the newer duplicate has only a
        # canonical match. This mirrors versions created before the ledger.
        session.add(Article(article_key='old', url=url, canonical_url=''))
        session.flush()
        session.add(Article(article_key='new', url=url+'?edition=uk', canonical_url=url))
        session.commit()
    worker = ProjectionWorker(engine, tmp_path)
    worker.indexes.ensure()
    assert not worker.step()
    inspector = inspect(engine)
    assert 'ix_intakebatch_projection_pending' in {i['name'] for i in inspector.get_indexes('intakebatch')}
    assert 'ix_article_projection_source_url' in {i['name'] for i in inspector.get_indexes('article')}
    result = import_document(engine, dict(provider='direct',record_id='1',uri=url,title='Confirmed source'))
    assert result['article_key'] == 'old'


def test_optional_index_failure_does_not_interrupt_projection(engine, tmp_path, monkeypatch):
    worker = projection.ProjectionWorker(engine, tmp_path)
    def ddl_denied():
        raise PermissionError()

    monkeypatch.setattr(worker.indexes, 'ensure', ddl_denied)
    worker.indexes.start()
    try:
        from time import monotonic, sleep
        deadline = monotonic() + 2
        while worker.index_status['state'] != 'waiting' and monotonic() < deadline:
            sleep(.01)
        assert worker.index_status['error'] == 'PermissionError'
        assert worker.index_status['retry_after'] > projection.wall_time()
        stamp = '20261204040000'
        archive(engine, tmp_path, [line(stamp, 1)], stamp=stamp)
        assert worker.step()
    finally:
        worker.stop()

"""Action identity, time, model changes, and restart semantics for the shared vector index."""
from struct import unpack
from time import time

import pytest
from sqlalchemy import delete
from sqlmodel import Session, select

from news2douyin.llm.client.embedding import EmbeddingError
from news2douyin.semantic import vectors
from news2douyin.semantic.models import ActionVector, ActionVectorControl, SemanticDayChange
from news2douyin.semantic.vector_inputs import record_missing
from news2douyin.storage.models import Event
from news2douyin.world_radar.index import index_rows, remove_rows
from test_postgres_integration import postgres_url
from test_world_radar_developments import radar_db
from test_world_story_index import card


class Fake:
    base_url = 'http://test.invalid/v1'
    model = 'bge-test'
    dimensions = 2

    def __init__(self):
        self.calls = []
        self.hook = None

    def resolve_model(self):
        return self.model

    def get_embedding(self, values):
        self.calls.append(values)
        if self.hook:
            self.hook()
        return [[3., 4.] for _ in values]


def current(session):
    session.expire_all()
    return session.exec(select(ActionVector)).one()


def test_aliases_first_observation_and_revision(radar_db, monkeypatch):
    a = dict(card('gdelt:1', local='', raw='first'), action_context='A signed a contract with B', action_signature='same')
    b = dict(card('gdelt:2', local='', raw='second'), action_signature='same')
    b['observed_at'] = '2026-11-19T16:00:10Z'
    index_rows(radar_db, [a, b])
    radar_db.commit()
    client = Fake()
    worker = vectors.ActionVectorWorker(radar_db.get_bind(), client)
    assert worker.step()
    row = current(radar_db)
    assert row.first_day == '2026-11-20' and row.occurred_on == a['occurred_on']
    assert row.progress_key == a['key'] and row.state == 'ready'
    assert row.embedding and unpack('<2f', row.embedding) == pytest.approx([.6,.8])
    assert client.calls == [[row.document]] and a['action_context'] in row.document
    assert not worker.step()
    before = row.profile
    monkeypatch.setenv('NEWS2DOUYIN_EVENT_EMBEDDING_MODEL_REVISION', 'new-release')
    assert worker.step()
    assert current(radar_db).profile != before and len(client.calls) == 2
    remove_rows(radar_db, [a['key']])
    radar_db.commit()
    assert current(radar_db).progress_key == b['key'] and current(radar_db).state == 'pending'
    assert worker.step() and len(client.calls) == 3
    remove_rows(radar_db, [b['key']])
    radar_db.commit()
    assert radar_db.exec(select(ActionVector)).all() == []


def test_refresh_in_flight_then_retry_and_restart(radar_db):
    original = card('a')
    index_rows(radar_db, [original])
    radar_db.commit()
    engine = radar_db.get_bind()
    client = Fake()

    def replace():
        with Session(engine) as writer:
            index_rows(writer, [dict(original, title='A corrected action')])
            writer.commit()

    client.hook = replace
    assert vectors.ActionVectorWorker(engine, client).step()
    row = current(radar_db)
    assert row.state == 'pending' and row.embedding == b'' and not row.lease

    def fail():
        raise EmbeddingError('unavailable')

    client.hook = fail
    worker = vectors.ActionVectorWorker(engine, client)
    for _ in range(len(vectors.RETRY_DELAYS) + 1):
        # Accelerate cooldown without bypassing the durable claim path.
        current(radar_db).available_at = time() - 1
        radar_db.commit()
        assert worker.step()
    row = current(radar_db)
    assert row.state == 'failed' and row.error == 'unavailable'
    assert vectors.retry_day(radar_db, row.first_day) == 1
    radar_db.commit()
    client.hook = None
    assert vectors.ActionVectorWorker(engine, client).step()
    row = current(radar_db)
    assert row.state == 'ready' and 'A corrected action' in client.calls[-1][0]


def test_old_progress_upgrade_and_no_readable_source(radar_db):
    # Observed at the server in November; the action itself was in March.
    radar_db.add(Event(event_key='port', event_title='Container port', first_seen_at='2026-11-10T16:01:00Z'))
    radar_db.commit()
    index_rows(radar_db, [card('a', day='2026-03-01')])
    radar_db.commit()
    radar_db.execute(delete(ActionVector))
    radar_db.execute(delete(SemanticDayChange))
    radar_db.execute(delete(ActionVectorControl))
    radar_db.commit()
    assert not vectors.source_coverage(radar_db)['bootstrap_complete']
    assert vectors.ActionVectorWorker(radar_db.get_bind(), Fake()).step()
    row = current(radar_db)
    assert row.first_day == '2026-11-11' and row.occurred_on == '2026-03-01'
    assert vectors.source_coverage(radar_db) == dict(scanned=1, bootstrap_complete=True)
    days = {'other': '2026-11-13T16:05:00Z'}
    record_missing(radar_db, 'official', days, {'other'})
    record_missing(radar_db, 'official', days, {'other'})
    radar_db.commit()
    missing = radar_db.exec(select(ActionVector).where(ActionVector.state == 'missing')).one()
    assert missing.first_day == '2026-11-14' and not missing.embedding
    record_missing(radar_db, 'official', days, set())
    radar_db.commit()
    assert current(radar_db).action_id == row.action_id


def test_official_revision_preserves_first_local_receipt(radar_db):
    from news2douyin.intake.official_projection import project_row
    from news2douyin.intake.official_models import OfficialEvent
    from news2douyin.semantic.models import SemanticOfficialReceipt

    raw = dict(feed='events_english', stamp='20220301120000', row_index=1, valid=True,
               metadata=dict(event_id='1', event_date='2022-03-01', added_at='2022-03-01T12:00:00Z'),
               observed_at='2026-11-10T16:01:00Z')
    project_row(radar_db, raw)
    project_row(radar_db, dict(raw, stamp='20220301121500', observed_at='2026-11-25T03:00:00Z'))
    radar_db.commit()
    assert radar_db.get(OfficialEvent, '1').ingested_at == '2026-11-25T03:00:00Z'
    assert radar_db.get(SemanticOfficialReceipt, '1').first_day == '2026-11-11'
    index_rows(radar_db, [card('gdelt:1', day='2022-03-01', local='')])
    radar_db.commit()
    row = current(radar_db)
    assert row.occurred_on == '2022-03-01' and row.first_day == '2026-11-11'


def test_hot_and_historical_queues_both_advance(radar_db):
    today = vectors.datetime.now(vectors.BEIJING).date().isoformat()
    old = '2019-04-15'
    for i in range(2 * vectors.BATCH_SIZE):
        for day in [today, old]:
            radar_db.add(ActionVector(action_id=f'{day}:{i:02}', first_day=day, document=f'{day} progress {i}'))
    radar_db.commit()
    client = Fake()
    worker = vectors.ActionVectorWorker(radar_db.get_bind(), client)
    for _ in range(2):
        assert worker.step()
        docs = client.calls[-1]
        assert sum(txt.startswith(old) for txt in docs) == vectors.BATCH_SIZE // 4
        assert len(docs) == vectors.BATCH_SIZE

"""Guard the focus model split and evidence-first graph paths."""
from datetime import datetime, timezone
import json

import pytest

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.desk import focus_admission, focus_jobs, intent, service as desk
from news2douyin.desk.focus_models import FocusCandidate, FocusLead
from news2douyin.desk.models import RadarEntry, WatchEvent
from news2douyin.event_embeddings.models import EventEmbeddingJob, EventEmbeddingRecord
from news2douyin.intake.official_models import OfficialEvent
from news2douyin.server.app import create_app
from news2douyin.storage.db import init_db, make_engine
from news2douyin.storage.models import Event
from test_postgres_integration import postgres_url
from test_focus_jobs import candidate, card


def _spec():
    return dict(name='政策进展', kind='长期事件', admission='graph',
                entities=[dict(name='Donald Trump', type='person', role='actor')])


@pytest.mark.parametrize('layout', ['legacy', 'separate'])
def test_draft_uses_large_model_and_vector_review_uses_small_model(tmp_path, monkeypatch, layout):
    app = create_app(db_url=f'sqlite:///{tmp_path / "focus.db"}', storage_root=tmp_path)
    engine = app.state.engine
    monkeypatch.setenv('NEWS2DOUYIN_ATTRIBUTION_BASE_URL', 'http://big.test/v1')
    monkeypatch.setenv('NEWS2DOUYIN_ATTRIBUTION_MODEL', 'large-test')
    monkeypatch.setenv('OPENAI_BASE_URL', 'http://small.test/v1')
    monkeypatch.setenv('MODEL', 'small-test')
    if layout == 'separate':
        monkeypatch.setenv('MODEL', 'general-test')
        monkeypatch.setenv('NEWS2DOUYIN_ATTRIBUTION_MODEL', 'attribution-test')
        monkeypatch.setenv('NEWS2DOUYIN_LLM_FOCUS_GRAPH_BASE_URL', 'http://big.test/v1')
        monkeypatch.setenv('NEWS2DOUYIN_LLM_FOCUS_GRAPH_MODEL', 'large-test')
        monkeypatch.setenv('NEWS2DOUYIN_LLM_FOCUS_FILTER_BASE_URL', 'http://small.test/v1')
        monkeypatch.setenv('NEWS2DOUYIN_LLM_FOCUS_FILTER_MODEL', 'small-test')
    calls = []

    def fake_post(url, *, json, **kwargs):
        from types import SimpleNamespace
        calls.append((url, json['model']))
        if json['model'] == 'large-test':
            answer = _spec()
        else:
            payload = __import__('json').loads(json['messages'][1]['content'])
            source = payload['sources'][0]
            assert payload['recall']['paths'][0]['seed'] == 'seed'
            answer = dict(decision='core', reason='该动作延续同一政策',
                          evidence=[dict(article=source['article'], revision=source['revision'], quote=source['title'])])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            'choices': [{'message': {'content': __import__('json').dumps(answer)}}]})

    monkeypatch.setattr('requests.post', fake_post)
    with Session(engine) as session:
        session.add(Event(event_key='seed', event_title='已整理的政策事件'))
        session.commit()
    client = TestClient(app)
    try:
        response = client.post('/api/focus/interpret', json={
            'description':'跟踪这项政策的后续行动','graph':True,'seed':'seed'})
        assert response.status_code == 202
        draft_key = response.json()['key']
        assert focus_jobs.build_step(engine)
        draft = client.get('/api/focus/interpret/'+draft_key).json()
        assert draft['status'] == 'ready'
        assert any(node['event_key'] == 'seed' for node in draft['spec']['entities'])
        response = client.post('/api/focus/from-description', json={
            'draft':draft_key,'spec':draft['spec'],'seed':'seed'})
        assert response.status_code == 201
        watch = response.json()['key']
        event_key = card(engine)
        repeated = card(engine, 9)
        with Session(engine) as session:
            for ident in (event_key, repeated):
                row = session.get(RadarEntry, ident)
                [source] = json.loads(row.sources)
                source['actions'] = [dict(article=source['key'], revision=1, date='2026-11-12',
                    kind='statement', status='reported', quote='The trade ministry confirmed the revised policy.',
                    arguments=[dict(role='actor', text='Trade ministry')])]
                row.sources = json.dumps([source])
                session.add(row)
            # Simulate existing ready embeddings from the same profile.
            for ident, values in [('seed', [1,0]), (event_key, [.95,.1]), (repeated, [.92,.1])]:
                session.add(EventEmbeddingJob(event_key=ident, state='ready'))
                session.add(EventEmbeddingRecord(event_key=ident, profile='test-profile', model='embed',
                    content_hash=ident, embedding=json.dumps(values)))
            session.commit()
        key = candidate(engine, watch, event_key)
        assert key and focus_jobs.judge_step(engine)
        duplicate = candidate(engine, watch, repeated)
        assert duplicate and focus_jobs.judge_step(engine)
        with Session(engine) as session:
            assert session.get(WatchEvent, (watch, event_key)).choice == 'auto'
            assert '种子事件' in session.get(FocusCandidate, key).reason
            assert session.get(FocusCandidate, duplicate).method == 'group'
            assert session.get(WatchEvent, (watch, repeated)) is None
        assert calls == [('http://big.test/v1/chat/completions', 'large-test'),
                         ('http://small.test/v1/chat/completions', 'small-test')]
    finally:
        client.close()
        engine.dispose()


def test_direct_rule_uses_participation_and_versioned_quote(engine, monkeypatch):
    spec = intent.validate_spec(_spec())
    key = card(engine, 8)
    with Session(engine) as session:
        row = session.get(RadarEntry, key)
        [source] = json.loads(row.sources)
        source['actions'] = [dict(article=source['key'], revision=1, quote=source['title'],
            date='2026-11-12', kind='statement', status='reported',
            arguments=[dict(role='actor', text='Donald Trump')])]
        row.sources = json.dumps([source])
        session.add(row)
        watch = focus_jobs._write_definition(session, spec, '跟踪特朗普', 'model')
        session.commit()
        watch_key = watch.key
    monkeypatch.setattr(intent, '_llm_chat', lambda *_, **__: (_ for _ in ()).throw(AssertionError('rule called a model')))
    focus_key = candidate(engine, watch_key, key)
    assert focus_jobs.judge_step(engine)
    with Session(engine) as session:
        assert session.get(FocusCandidate, focus_key).method == 'graph_rule'
        assert session.get(WatchEvent, (watch_key, key)).choice == 'auto'


@pytest.fixture(params=['sqlite','postgres'])
def source_engine(request, tmp_path):
    url = (request.getfixturevalue('postgres_url') if request.param == 'postgres'
           else 'sqlite:///' + str(tmp_path / 'official.db'))
    engine = make_engine(url)
    init_db(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def test_official_event_reuses_event_and_keeps_its_article_sources(source_engine, monkeypatch):
    engine = source_engine
    monkeypatch.setenv('NEWS2DOUYIN_GKG_AUTO_EVENTS', '0')
    now = datetime(2026, 12, 4, 7, 5, tzinfo=timezone.utc)
    at = '2026-12-04T07:00:00Z'
    with Session(engine) as session:
        focus = focus_jobs._write_definition(session, _spec(), '关注特朗普动作', 'model')
        watch_key = focus.key
        session.add(OfficialEvent(event_id='1234', event_date='2026-12-04', last_seen=at,
            actor1_name='Donald Trump', actor2_name='Canada', event_code='042', feed='events_english', stamp='20261204070000', row_index=1))
        for number in (1, 2):
            session.add(FocusLead(key='lead'+str(number), watch=watch_key, scope_version=1,
                status='graph_pending', candidate='gdelt:1234', observed_at=at,
                title='Trump signs the trade agreement', url=f'https://example.net/report/{number}',
                provider='gdelt', excerpt='The official signed an agreement with Canada on Friday.'))
        session.commit()
    assert focus_admission.official_step(engine, now=now)
    assert focus_admission.official_step(engine, now=now)
    assert not focus_admission.official_step(engine, now=now)
    assert desk.drain(engine) == 1
    with Session(engine) as session:
        event = session.exec(select(Event)).one()
        assert event.article_count == 2
        assert session.get(WatchEvent, (watch_key, event.event_key)).choice == 'auto'
        assert session.exec(select(FocusCandidate)).one().method == 'graph_official'
        assert {lead.decision for lead in session.exec(select(FocusLead))} == {'core'}

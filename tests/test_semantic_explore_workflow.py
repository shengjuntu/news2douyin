"""Exercise a user's search, day changes, evidence inspection and deliberate dispatch."""
from contextlib import closing
from datetime import date, timedelta
import json

from fastapi.testclient import TestClient
import pytest
from sqlmodel import Session

from news2douyin.semantic import layout
from news2douyin.storage.models import ArticleVersion
from news2douyin.world_radar.index import index_rows
from test_embedding_client import endpoint
from test_postgres_integration import postgres_url
from test_semantic_workflow import API, build_map, run_vectors, semantic_case, source_card


@pytest.fixture
def exploration(semantic_case, monkeypatch):
    app, day, service = semantic_case
    previous = (date.fromisoformat(day) - timedelta(days=2)).isoformat()
    # A small render budget gives the fixture a searchable, non-rendered action.
    monkeypatch.setattr(layout, 'MAX_POINTS', 2)
    quote = 'The port authority confirmed that scheduled freight service had resumed.'
    card = source_card('notice', day)
    card['title'] = '港口重新开放'
    pointer = card['sources'][0]
    pointer.update(title=card['title'], path='/articles/notice?revision=1', excerpt=quote)
    with Session(app.state.engine) as session:
        session.add(ArticleVersion(article_key='notice', revision=1, content_hash='published',
            payload_json=json.dumps(dict(url=pointer['url'], title=card['title'], published_at=day,
                                         content=quote))))
        index_rows(session, [card])
        session.commit()
    rows = run_vectors(app)
    keys = {row.progress_key: row.action_id for row in rows}
    with closing(TestClient(app)) as client:
        for edition in (previous, day):
            assert client.post(API + '/generate', json={'start_day': edition, 'end_day': edition}).status_code == 202
            build_map(app, edition, client, 'ready')
        service.calls.clear()
        yield app, client, day, previous, keys, quote, service


def request_json(client, endpoint, **payload):
    response = client.post(API + '/' + endpoint, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def test_search_select_and_follow_across_days_without_reencoding(exploration):
    _, client, day, prev, ids, quote, service = exploration
    span = dict(start_day=day, end_day=day, map_day=day)
    snapshot = client.get(API, params={'day': day}).json()
    visible = {p['action_id'] for p in snapshot['layout']['points']}
    assert not service.calls

    query = '港口运输恢复了吗'
    found = request_json(client, 'search', query=query, **span)
    by_id = {p['action_id']: p for p in found['items']}
    assert ids['notice'] in by_id
    unsampled = next(p for key, p in by_id.items() if key not in visible)
    assert isinstance(unsampled['x'], (float, int)) and isinstance(unsampled['y'], (float, int))
    assert found['map_revision'] == snapshot['revision']
    results = request_json(client, 'search', query=query, start_day=prev, end_day=prev, map_day=prev)
    assert [p['action_id'] for p in results['items']] == [ids['context']]

    detail = client.get(API + '/action', params={'action_id': ids['notice']})
    assert detail.status_code == 200, detail.text
    report = next(source for source in detail.json()['sources'] if source['kind'] == 'archived')
    assert report['revision'] == 1 and quote in report['excerpt']
    neighbors = request_json(client, 'neighbors', anchor_id=ids['notice'], **span)
    assert all(row['action_id'] != ids['notice'] for row in neighbors['items'])
    earlier = request_json(client, 'trace', anchor_id=ids['notice'], start_day=prev, end_day=prev, map_day=prev)
    same = next(row for row in earlier['items'] if row['action_id'] == ids['context'])
    assert same['match_kind'] == 'same_story' and same['sources']
    assert [body['input'] for method, _, _, body in service.calls if method == 'POST'] == [[query]]


def test_model_and_dispatch_endpoints_require_same_origin_and_a_bounded_selection(exploration):
    _, client, day, _, ids, _, service = exploration
    case = dict(question='What did the signed notice confirm?', action_ids=[ids['notice']],
                start_day=day, end_day=day)
    for endpoint in ('answer', 'research'):
        payload = dict(case, request_id='local-origin-check') if endpoint == 'research' else case
        denied = client.post(API + '/' + endpoint, json=payload, headers={'Origin': 'https://elsewhere.example'})
        assert denied.status_code == 403
        empty = client.post(API + '/' + endpoint, json={**payload, 'action_ids': []})
        assert 400 <= empty.status_code < 500
    assert service.calls == []


def test_explicit_answer_and_research_transfer_only_selected_material(exploration, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from test_causal_model_isolated import completion
    from test_research import FakeRunDesk

    app, client, day, _, ids, quote, _ = exploration
    calls = []
    user_question = '所选材料对港口恢复营运有何证据？'

    class LocalModel(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((self.path, request))
            payload = json.dumps(completion({'findings':[{
                'text':'据港务局公告，定班货运已经恢复。', 'stance':'attributed',
                'citations':[{'id':'S1','quote':quote}]}]})).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            pass

    case = dict(question=user_question, action_ids=[ids['notice']], anchor_id=ids['notice'],
                start_day=day, end_day=day)
    with ThreadingHTTPServer(('127.0.0.1', 0), LocalModel) as server:
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval':.025}, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv('OPENAI_BASE_URL', f'http://127.0.0.1:{server.server_port}/v1')
            monkeypatch.setenv('MODEL', 'page-question-model')
            result = request_json(client, 'answer', **case)
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert len(calls) == 1 and calls[0][0] == '/v1/chat/completions'
    assert calls[0][1]['model'] == 'page-question-model'
    sent = json.loads(calls[0][1]['messages'][-1]['content'])
    assert quote in sent['sources'][0]['excerpt']
    assert len(sent['sources']) == 1 and sent['question'] == user_question
    citation = result['findings'][0]['citations'][0]
    assert citation['action_id'] == ids['notice'] and citation['revision'] == 1 and citation['quote'] == quote

    fake = FakeRunDesk()
    config = app.state.research_settings
    config.write({**config.get(), 'runtime_mode':'local', 'search_provider':'rundesk'})
    app.state.research.client_factory = lambda _: fake
    assert client.post('/api/research/setup').status_code == 200
    assert not fake.sessions
    with_receipt = dict(**case, request_id='local-qa-map-request')
    first = request_json(client, 'research', **with_receipt)
    again = request_json(client, 'research', **with_receipt)
    assert first['run_id'] and first['run_id'] == again['run_id']
    app.state.research.dispatch(first['run_id'])
    assert len(fake.sessions) == 1
    followup = client.get('/api/research/cases/' + first['case_id']).json()
    selection = followup['strategy']['semantic_selection']
    assert selection['query'] == user_question and selection['action_ids'] == [ids['notice']]
    assert selection['start_day'] == selection['end_day'] == day
    assert len(followup['sources']) == 1
    assert followup['sources'][0]['url'].endswith('/notice')

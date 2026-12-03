"""Exercise the shared action index, actual embedding HTTP client and daily maps."""
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event as sql_event
from sqlmodel import Session, select

from news2douyin.digest.calendar import BEIJING
from news2douyin.server.app import create_app
from news2douyin.world_radar.index import index_rows
from test_embedding_client import endpoint
from test_postgres_integration import postgres_url


API = '/api/radar/world/semantic'


def source_card(key, day, *, occurred=None, signature=None):
    return {
        'key': key, 'event_key': '' if signature else 'port',
        'source_kind': 'gdelt' if signature else 'local',
        'occurred_on': occurred or day, 'observed_at': day + 'T02:00:00Z',
        'action_signature': signature, 'category': 'transport', 'categories': ['transport'],
        'title': '港口关闭后的货运新进展 ' + (signature or key), 'country': 'cn',
        'source_title': '港务局发布通知',
        'sources': [dict(url='https://test.example/' + key, title='港务局发布通知',
                         excerpt='港口关闭后货轮等待调度。')],
    }


@pytest.fixture(params=['sqlite', 'postgres'])
def semantic_case(request, endpoint, tmp_path, monkeypatch):
    url = (request.getfixturevalue('postgres_url') if request.param == 'postgres'
           else 'sqlite:///' + str(tmp_path / 'semantic.db'))
    monkeypatch.setenv('EMBEDDING_BASE_URL', endpoint.url)
    monkeypatch.setenv('EMBEDDING_MODEL', endpoint.models[0])
    monkeypatch.setenv('EMBEDDING_DIMENSIONS', str(endpoint.dimensions))
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    monkeypatch.setenv('no_proxy', '127.0.0.1,localhost')
    monkeypatch.setenv('NEWS2DOUYIN_FALKOR_URL', '')
    monkeypatch.setenv('NEWS2DOUYIN_SEMANTIC_MAP_ENABLED', '1')
    monkeypatch.setenv('NEWS2DOUYIN_EVENT_EMBEDDING_ENABLED', '1')
    monkeypatch.setenv('NEWS2DOUYIN_ENV_FILE', str(tmp_path / 'no.env'))
    app = create_app(db_url=url, storage_root=str(tmp_path / 'runs'))
    today = datetime.now(BEIJING).date()
    day = today.isoformat()
    context = (today - timedelta(days=2)).isoformat()
    historical = (today - timedelta(days=40)).isoformat()
    cards = [source_card('context', context),
             source_card('delayed-document', day, occurred=historical),
             source_card('gdelt:41', day, signature='one-port-action'),
             source_card('gdelt:42', day, signature='one-port-action')]
    with Session(app.state.engine) as session:
        index_rows(session, cards)
        session.commit()
    try:
        yield app, day, endpoint
    finally:
        app.state.engine.dispose()


def run_vectors(app):
    from news2douyin.semantic.models import ActionVector
    from news2douyin.semantic.vectors import ActionVectorWorker

    worker = ActionVectorWorker(app.state.engine)
    for _ in range(24):
        worker.step()
        with Session(app.state.engine) as session:
            rows = session.exec(select(ActionVector)).all()
            if rows and all(row.state == 'ready' for row in rows):
                return rows
    pytest.fail('The action index did not reach the ready state')


def build_map(app, day, client, state):
    from news2douyin.semantic.daily import SemanticMapWorker

    worker = SemanticMapWorker(app.state.engine)
    base = datetime.now(timezone.utc)
    for step in range(20):
        worker.step(now=base + timedelta(minutes=step))
        response = client.get(API, params={'day': day})
        assert response.status_code == 200, response.text
        body = response.json()
        if body['state'] == state:
            return body
    pytest.fail(f'Day never reached {state}: {body}')


def test_partial_to_full_map_reads_shared_action_vectors(semantic_case):
    app, day, endpoint = semantic_case
    writes = []
    def audit(conn, cursor, sql, *args):
        if sql.strip().split(None, 1)[0].upper() in {'INSERT', 'DELETE', 'CREATE', 'UPDATE', 'DROP'}:
            writes.append(sql)

    client = TestClient(app)
    sql_event.listen(app.state.engine, 'before_cursor_execute', audit)
    try:
        assert client.get('/radar/world/semantic', params={'day': day}).status_code == 200
        assert client.get(API, params={'day': day}).status_code == 200
        app.state.action_vectors.error = 'private endpoint error'
        diagnostic = client.get(API, params={'day': day})
        assert diagnostic.json()['embedding_state'] == 'error'
        assert 'private endpoint error' not in diagnostic.text
        app.state.action_vectors.error = ''
        assert writes == []
        span = dict(start_day=day, end_day=day)
        assert client.post(API + '/generate', json=span,
                           headers={'Origin': 'https://other.example'}).status_code == 403
        assert client.post(API + '/generate', json=span).status_code == 202
        assert endpoint.calls == []
        partial = build_map(app, day, client, 'partial')
        assert partial['coverage']['total'] == 2
        assert partial['coverage']['ready'] == 0
        assert partial['source_coverage']['bootstrap_complete'] is False

        rows = run_vectors(app)
        assert len(rows) == 3
        assert all(len(row.embedding) == 4 * 1024 for row in rows)
        inputs = [text for method, path, _, body in endpoint.calls if method == 'POST'
                  for text in body['input']]
        assert len(inputs) == 3, inputs
        full = build_map(app, day, client, 'ready')
        assert full['revision'] > partial['revision']
        assert full['coverage']['ready'] == 2
        assert full['source_coverage']['bootstrap_complete'] is True
        assert full['background_coverage']['ready'] == 3
        assert full['layout']['point_count'] == 3
        assert full['profile'] == rows[0].profile
        assert len({row.profile for row in rows}) == 1
        assert sum(row.occurred_on < row.first_day for row in rows) == 1
        prior_posts = len([c for c in endpoint.calls if c[0] == 'POST'])
        run_vectors(app)
        assert len([c for c in endpoint.calls if c[0] == 'POST']) == prior_posts
    finally:
        sql_event.remove(app.state.engine, 'before_cursor_execute', audit)
        client.close()

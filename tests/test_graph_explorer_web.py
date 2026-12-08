"""Check public navigation and graph routing on the actual application."""
from html import unescape
from urllib.parse import parse_qs, urlsplit
import re

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from news2douyin.desk.models import WatchEvent
from news2douyin.server.app import create_app
from news2douyin.server.desk import safe_back
from news2douyin.storage.models import Event, EventMoment


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_FALKOR_URL', '')
    app = create_app(db_url=f'sqlite:///{tmp_path / "test.db"}', storage_root=str(tmp_path))
    browser = TestClient(app)
    try:
        yield browser
    finally:
        browser.close()
        app.state.engine.dispose()


def _create_focus(client, name):
    response = client.post('/api/focus', json={'name': name, 'kind': '人物', 'scope': name})
    assert response.status_code == 201, response.text
    return response.json()


def test_each_focus_links_to_its_own_graph_and_global_remains_separate(client):
    a = _create_focus(client, 'Argentina')
    b = _create_focus(client, 'Brussels & partners')
    for watch in (a, b):
        key = watch['key']
        focus = client.get(f'/focus/{key}')
        assert '?view=graph' in focus.text
        page = client.get('/graphs', params={'view': 'focus', 'focus': key})
        assert page.status_code == 200
        assert page.url.path == f'/focus/{key}' and page.url.params['view'] == 'graph'
        assert f'data-endpoint="/api/graphs?view=focus&amp;focus={key}&amp;' in page.text
        assert 'id="graph-focus-key"' not in page.text
        assert 'Brussels &amp; partners' in page.text
        assert 'cosmos-graph-3.6.0.min.js' in page.text
        graph = client.get('/api/graphs', params={'view': 'focus', 'focus': key})
        assert graph.status_code == 200
        assert graph.json()['view'] == 'focus'
    global_page = client.get('/graphs')
    assert global_page.url.path == '/radar'
    assert global_page.url.params['view'] == 'graph' and global_page.url.params['scope'] == 'global'
    data_url = unescape(re.search(r'data-endpoint="([^"]+)"', global_page.text).group(1))
    assert parse_qs(urlsplit(data_url).query)['scope'] == ['global']
    assert client.get('/api/graphs').json()['view'] == 'global'
    expanded = client.get('/graphs', params={'limit': 480})
    assert expanded.url.params['graph_limit'] == '480' and 'limit' not in expanded.url.params
    assert client.get('/api/graphs', params={'limit': 480}).json()['node_limit'] == 480


def test_missing_deleted_or_invalid_graphs_have_explicit_responses(client):
    empty = client.get('/graphs', params={'view': 'focus'})
    assert empty.url.path == '/focus'
    assert client.get('/api/graphs', params={'view': 'focus'}).status_code == 422
    assert client.get('/api/graphs', params={'limit': 5000}).json()['node_limit'] == 5000
    assert client.get('/api/graphs', params={'limit': 5001}).status_code == 422
    assert client.get('/api/graphs', params={'view': 'focus', 'focus': 'test', 'limit': 801}).status_code == 422
    assert client.get('/api/graphs', params={'view': 'raw'}).status_code == 422
    for url in ('/graphs', '/api/graphs'):
        assert client.get(url, params={'view': 'global', 'lens': 'people'}).status_code == 422
        assert client.get(url, params={'view': 'focus', 'lens': 'invalid'}).status_code == 422
        assert client.get(url, params={'view': 'focus', 'lens': 'people', 'days': 31}).status_code == 422
        assert client.get(url, params={'view': 'focus', 'lens': 'people', 'until': '2026-02-30'}).status_code == 422
    watch = _create_focus(client, 'Archived focus')
    key = watch['key']
    result = client.request('DELETE', f'/api/focus/{key}', json={'version': watch['version']})
    assert result.status_code == 200, result.text
    for url in ('/graphs', '/api/graphs'):
        assert client.get(url, params={'view': 'focus', 'focus': key}).status_code == 404
        assert client.get(url, params={'view': 'focus', 'focus': key, 'lens': 'people'}).status_code == 404


def test_focus_graph_investigations_are_saved_under_the_selected_focus(client, monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_ATTRIBUTION_BASE_URL', 'http://model.test/v1')
    monkeypatch.setenv('NEWS2DOUYIN_ATTRIBUTION_MODEL', 'fixture-model')
    focus = _create_focus(client, '焦点甲')['key']
    other = _create_focus(client, '焦点乙')['key']
    with Session(client.app.state.engine) as session:
        session.add(Event(event_key='evt_root', event_title='用于溯源的事件'))
        session.add(EventMoment(moment_key='root_date', event_key='evt_root', title='发生',
                                reviewed=True, time_kind='occurred', certainty='exact', date_start='2026-11-18'))
        session.add(WatchEvent(watch=focus, event='evt_root', choice='include'))
        session.commit()

    base = '/api/causal/investigations'
    root = client.post(base, json={'text': '用于溯源的事件', 'focus_key': focus, 'event_key': 'evt_root'})
    assert root.status_code == 202, root.text
    case = root.json()
    assert case['event_at'] == '2026-11-18' and case['focus_key'] == focus
    assert case['nodes'][0]['event_key'] == 'evt_root'
    prose = client.post(base, json={'text': '自由输入的描述', 'focus_key': other})
    assert prose.status_code == 202
    assert prose.json()['focus_key'] == other and prose.json()['nodes'][0]['event_key'] == ''
    assert client.post(base, json={'text': '其他焦点的事件', 'focus_key': other, 'event_key': 'evt_root'}).status_code == 422
    assert client.post(base, json={'text': '不存在的焦点', 'focus_key': 'missing'}).status_code == 404
    assert [item['key'] for item in client.get(base, params={'focus_key': focus}).json()['investigations']] == [case['key']]
    assert client.get(base + '/' + case['key'], params={'focus_key': other}).status_code == 404
    assert client.get(base + '/' + case['key']).status_code == 200

    graph_path = f"/graphs?view=focus&focus={focus}&investigation={case['key']}"
    assert safe_back(graph_path) == graph_path
    assert safe_back(f'https://outside.test{graph_path}') == '/radar'
    graph = client.get(graph_path)
    assert graph.status_code == 200 and 'id="causal-form"' in graph.text and case['key'] in graph.text
    assert 'id="causal-form"' not in client.get('/graphs').text
    assert '>查找前因</a>' not in client.get('/radar').text
    event = client.get('/events/evt_root', params={'back': graph_path})
    assert event.status_code == 200 and '返回焦点图谱' in event.text
    assert 'id="causal-event-link"' not in event.text

def test_graph_bookmarks_and_list_position(client):
    from news2douyin.server.graph_explorer import organized_context
    for legacy in ('network', 'countries'):
        old = client.get('/radar', params=dict(source='local', view=legacy, q='transit', offset=30),
                         follow_redirects=False)
        query = parse_qs(urlsplit(old.headers['location']).query)
        assert old.status_code == 302 and query['view'] == ['graph']
        assert query['q'] == ['transit'] and query['offset'] == ['30']
    values = dict(scope='organized', center='evt a', relation='all', entity='', start='', end='')
    ctx = organized_context(dict(q='transit', period='7', source='local', view='list', limit=30),
                            values, 2000, 60, ['evt b'])
    card = parse_qs(urlsplit(ctx['graph_event_urls']['evt b']).query)
    assert card['center'] == ['evt b'] and card['offset'] == ['60'] and card['graph_limit'] == ['2000']
    back = urlsplit(ctx['list_url'])
    assert back.fragment == 'event-evt%20a' and parse_qs(back.query)['limit'] == ['30']


def test_graph_query_preserves_scope_and_rejects_conflicting_or_raw_requests(client, monkeypatch):
    from news2douyin.desk import graph_explorer, graph_language
    seen = []
    def record(*args, **kwargs):
        seen.append(kwargs)
        return {'nodes': [], 'edges': [], 'query': {'cypher': 'RETURN $id', 'executed': False}}
    monkeypatch.setattr(graph_explorer, 'explore', record)
    monkeypatch.setattr(graph_language, 'interpret', lambda text: dict(
        plan={'q': 'export', 'relation': 'sources'}, summary='报道', interpretation='rules'))
    path = '/api/graphs/query?scope=organized&limit=2000&period=7&provider=worldnewsapi&center=evt_a'
    response = client.post(path, json={'question': '哪些报道提到了出口？'})
    assert response.status_code == 200 and response.json()['query']['executed'] is False
    assert response.json()['query']['plan']['relation'] == 'sources'
    opts = seen[-1]
    assert (opts['relation'], opts['seed'], opts['scope'], opts['limit']) == ('sources','evt_a','organized',2000)
    assert opts['filters']['period'] == '7' and opts['filters']['provider'] == 'worldnewsapi'
    for suffix in ('&q=shipping','&relation=people'):
        assert client.post(path + suffix, json={'question':'外贸'}).status_code == 422
    assert client.post(path, json={'question':'外贸','cypher':'RETURN 1'}).status_code == 422
    assert client.post(path, headers={'Origin':'https://example.org'}, json={'question':'外贸'}).status_code == 403
    assert client.get('/api/graphs?start=2026-03-01&end=2026-02-01').status_code == 422
    assert client.get('/api/graphs?end=2026-02-30').status_code == 422
    assert len(seen) == 1


def test_calendar_dates_only_narrow_an_explicit_rolling_window(client):
    from datetime import datetime, timedelta, timezone
    from news2douyin.desk.models import RadarEntry
    from test_radar_views import seed

    old = datetime.now(timezone.utc) - timedelta(days=40)
    day = old.date().isoformat()
    seed(client.app, 'old', event='evt_old')
    with Session(client.app.state.engine) as s:
        item = s.get(RadarEntry, 'evt_old')
        item.seen = old.strftime('%Y-%m-%dT08:00:00Z')
        s.add(item)
        s.commit()
    url = '/api/graphs?scope=organized'
    positive = client.get(url, params={'period':'all','start':day,'end':day}).json()
    assert any(node['id'] == 'Event:evt_old' for node in positive['nodes'])
    filtered = client.get(url, params={'period':'7','start':day,'end':day})
    assert filtered.status_code == 200 and not filtered.json()['nodes']
    natural = client.post('/api/graphs/query?scope=organized&period=7',
                          json={'question':f'查看 {day} 至 {day} 的来源报道'})
    assert natural.status_code == 200, natural.text
    assert natural.json()['query']['filters']['period'] == '7'
    assert natural.json()['nodes'] == []

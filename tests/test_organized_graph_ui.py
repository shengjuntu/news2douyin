"""Public links must preserve list position and clearly identify a scope reset."""
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from news2douyin.server.app import create_app


class Links(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.links.append(dict(attrs))


def test_scoped_graph_controls_and_explicit_global_sample(tmp_path):
    app = create_app(db_url='sqlite:///' + str(tmp_path / 'news.db'), storage_root=str(tmp_path))
    try:
        client = TestClient(app)
        query = {'source': 'local', 'view': 'graph', 'q': 'ports', 'offset': 20, 'graph_limit': 2000, 'center': 'example'}
        response = client.get('/radar', params=query)
        assert response.status_code == 200
        html = response.text
        assert 'id="graph-query-form"' in html and 'id="graph-query-cypher"' in html
        assert 'value="2000" selected' in html and 'value="5000"' in html
        assert 'data-radar-network' not in html and '国家行动圆图' not in html
        links = Links(html).links
        assert not any(link.get('href') == '/graphs' for link in links)
        tab = next(link for link in links if link.get('data-radar-view') == 'list')
        target = urlsplit(tab['href'])
        assert target.fragment == 'event-example'
        params = parse_qs(target.query)
        assert params['offset'] == ['20'] and params['q'] == ['ports']
        all_time = next(link['href'] for link in links if 'scope=global' in link.get('href', ''))
        params = parse_qs(urlsplit(all_time).query)
        assert params['period'] == ['all'] and params['graph_limit'] == ['2000']
        assert 'q' not in params and 'center' not in params
    finally:
        app.state.engine.dispose()

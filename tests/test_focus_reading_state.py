"""Reading a focus can span pages, new arrivals and multiple independent readers."""
import re

import pytest

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.desk.models import FocusReadMark, RadarEntry, Watch, WatchEvent
from news2douyin.server.app import create_app
from test_postgres_integration import postgres_url


def add_event(s, n, watch='w_read'):
    key = f'evt_{n:03d}'
    if not s.get(RadarEntry, key):
        s.add(RadarEntry(key=key, title=key, seen=f'2026-11-01T01:{n // 60:02d}:{n % 60:02d}Z',
            priority=1, band='', reason='', evidence='', headings='', material='', sources='[]', geography=''))
    s.add(WatchEvent(watch=watch, event=key, choice='include', branch='jobs' if n else 'other', relevance=n % 3))


def keys(html):
    return re.findall('data-read-key="([^"]+)"', html)


@pytest.mark.parametrize('database', ['sqlite', 'postgres'])
def test_progress_uses_anonymous_reader_and_stable_anchors_across_pages(tmp_path, database, request):
    url = request.getfixturevalue('postgres_url') if database == 'postgres' else f'sqlite:///{tmp_path / "reader.db"}'
    app = create_app(db_url=url, storage_root=str(tmp_path))
    engine = app.state.engine
    try:
        with Session(engine) as s:
            for watch in ('w_read', 'w_other'):
                s.add(Watch(key=watch, name=watch, kind='人物', scope='topic'))
            for n in range(61):
                add_event(s, n)
            add_event(s, 30, 'w_other')
            s.commit()
        a = TestClient(app)
        b = TestClient(app)
        path, endpoint = '/focus/w_read', '/api/focus/w_read/reading'
        page = a.get(path)
        assert len(keys(page.text)) == 30 and 'HttpOnly' in page.headers['set-cookie']
        assert b.get(path).status_code == 200 and a.cookies.get('n2d_reading') != b.cookies.get('n2d_reading')
        for n in (60, 59, 30, 0, 30):
            assert a.post(endpoint, json={'event': f'evt_{n:03d}', 'read': True}).status_code == 200
        unread = a.get(path, params=dict(unread=1)).text
        assert keys(unread)[0] == 'evt_058' and '57 项未读' in unread
        assert keys(b.get(path, params=dict(unread=1)).text)[0] == 'evt_060'
        assert keys(a.get('/focus/w_other?unread=1').text) == ['evt_030']
        with Session(engine) as s:
            assert len(s.exec(select(FocusReadMark)).all()) == 4
            for n in range(61, 93):
                add_event(s, n)
            s.commit()
        restored = a.get(path, params=dict(resume='evt_030', branch='jobs')).text
        assert 'data-offset="60"' in restored
        assert 'data-position-key="evt_030"' in restored
        nearest = a.get(path, params=dict(resume='evt_030', branch='jobs', unread=1)).text
        assert 'data-position-key="evt_029"' in nearest
        relevance = a.get(path, params=dict(order='relevance', resume='evt_030')).text
        assert 'data-position-key="evt_030"' in relevance and 'data-offset="60"' in relevance
        missing = a.get(path, params=dict(resume='unknown', offset=990)).text
        assert 'data-missing-anchor="1"' in missing and 'data-offset="90"' in missing
        assert a.post(endpoint, json=dict(event='evt_999', read=True)).status_code == 404
        assert a.post(endpoint, json=dict(event='evt_030', read=False)).status_code == 200
        assert 'data-position-key="evt_030"' in a.get(path, params=dict(unread=1, resume='evt_030')).text
        assert a.post(endpoint, json=dict(event='evt_030', read=True), headers={'Origin':'https://other.example'}).status_code == 403
    finally:
        engine.dispose()

"""Exercise the durable story index from source rows through the HTTP API."""
from datetime import datetime, timedelta
import json

from fastapi.testclient import TestClient
import pytest
from sqlmodel import Session
from sqlalchemy import event as sql_event

from news2douyin.digest.calendar import BEIJING
from news2douyin.server.app import create_app
from news2douyin.storage.models import Article, ArticleEventLink, ArticleVersion, Event, EventMoment

from test_postgres_integration import postgres_url


def seed_story(session, key, moments):
    day = moments[-1][0]
    stamp = day + 'T02:00:00Z'
    title = '出口限制政策公告 ' + key
    url = f'https://test.example/{key}'
    source = dict(url=url, title=title, excerpt='公布出口限制细则', article_key=key, revision=1,
                  content_hash=key)
    session.add_all([Article(article_key=key, title=title, url=url, fetched_at=stamp),
                     ArticleVersion(article_key=key, revision=1, content_hash=key, observed_at=stamp,
                                    payload_json=json.dumps(dict(url=url, title=title, content=source['excerpt']))),
                     Event(event_key=key, event_title=title, last_seen_at=stamp),
                     ArticleEventLink(article_key=key, event_key=key)])
    for date, label in moments:
        session.add(EventMoment(moment_key=label, event_key=key, title='出口监管进展 ' + label,
                                time_kind='occurred', date_start=date, date_end=date, certainty='exact',
                                reviewed=True, sources_json=json.dumps([source]), updated_at=stamp))


@pytest.fixture(params=['sqlite', 'postgres'])
def indexed_world(request, tmp_path, monkeypatch):
    from news2douyin.world_radar.index_worker import WorldIndexWorker

    uri = request.getfixturevalue('postgres_url') if request.param == 'postgres' else 'sqlite:///' + str(tmp_path/'world.db')
    monkeypatch.setenv('NEWS2DOUYIN_FALKOR_URL', '')
    app = create_app(db_url=uri, storage_root=str(tmp_path/'runs'))
    day = datetime.now(BEIJING).date() - timedelta(days=1)
    old = (day - timedelta(days=14)).isoformat()
    yesterday = day.isoformat()
    with Session(app.state.engine) as session:
        seed_story(session, 'main', [(old, 'historical')] + [(yesterday, f'stage-{i:02d}') for i in range(43)])
        for i in range(65):
            seed_story(session, f'notice-{i:02d}', [(yesterday, f'other-{i:02d}')])
        session.commit()
    worker = WorldIndexWorker(app.state.engine, batch_size=12)
    try:
        for _ in range(40):
            worker.step()
        yield app, yesterday
    finally:
        app.state.engine.dispose()


def test_paged_stories_reach_older_progress_and_sources(indexed_world):
    app, day = indexed_world
    writes = []
    def watch(_, __, sql, *args):
        if sql.strip().split(None, 1)[0].upper() in {'CREATE', 'DELETE', 'INSERT', 'UPDATE', 'DROP'}:
            writes.append(sql)
    sql_event.listen(app.state.engine, 'before_cursor_execute', watch)
    try:
        client = TestClient(app)  # No lifespan: no unrelated service workers.
        try:
            seen = []
            for page in range(1, 5):
                response = client.get('/api/radar/world/stories', params=dict(day=day, days=1, page=page))
                assert response.status_code == 200, response.text
                body = response.json()
                assert body['indexed']['total'] == 66, body
                seen.extend(body['indexed']['items'])
            assert len({row['id'] for row in seen}) == len(seen) == 66
            story = next(row for row in seen if row['count'] >= 40)
            base = '/api/radar/world/stories/' + story['id']
            latest = client.get(base).json()
            older = client.get(base, params={'page': 2}).json()
            assert len(latest['items']) == 40
            assert latest['total'] >= 44
            historical = next(row for row in older['items'] if row.get('moment_key') == 'historical')
            assert historical['occurred_on'] < day
            assert historical['sources'][0]['url'] == 'https://test.example/main'
            assert historical['sources'][0]['path'] == '/articles/main?revision=1'
            assert 'historical' in historical['research_path']
            assert client.get('/radar/world/stories/' + story['id'], params={'page': 2}).status_code == 200
        finally:
            client.close()
    finally:
        sql_event.remove(app.state.engine, 'before_cursor_execute', watch)
    assert not writes, writes

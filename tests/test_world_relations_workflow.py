"""Run relation proposal and editorial review through the real timeline and HTTP API."""
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event as sql_event
from sqlmodel import Session, select

from news2douyin.server.app import create_app
from news2douyin.storage.models import ArticleVersion
from news2douyin.world_radar.index_worker import WorldIndexWorker
from test_postgres_integration import postgres_url
from test_world_story_workflow import seed_story

QUOTE = '航道关闭延长了货船航程，导致铜精矿延迟抵港。'
CAUSE = 'canal-closed'
EFFECT = 'shipments-delayed'
BASE = '/api/radar/world/relations'


@pytest.fixture(params=['sqlite', 'postgres'])
def relation_app(request, tmp_path, monkeypatch):
    url = (request.getfixturevalue('postgres_url') if request.param == 'postgres'
           else 'sqlite:///' + str(tmp_path / 'relations.db'))
    monkeypatch.setenv('NEWS2DOUYIN_FALKOR_URL', '')
    app = create_app(db_url=url, storage_root=str(tmp_path / 'runs'))
    try:
        with Session(app.state.engine) as session:
            seed_story(session, 'canal', [('2026-11-01', CAUSE)])
            seed_story(session, 'port', [('2026-11-03', EFFECT)])
            seed_story(session, 'unrelated', [('2026-11-10', 'another-event')])
            for article in ('canal', 'port', 'unrelated'):
                version = session.exec(select(ArticleVersion).where(ArticleVersion.article_key == article)).one()
                doc = json.loads(version.payload_json)
                doc['content'] += '。' + QUOTE
                if article == 'canal':
                    doc['content_kind'] = 'summary'
                version.payload_json = json.dumps(doc)
                session.add(version)
            session.commit()
        WorldIndexWorker(app.state.engine).step()
        yield app
    finally:
        app.state.engine.dispose()


def test_review_claim_from_timeline_to_archived_evidence(relation_app):
    client = TestClient(relation_app)
    observed = []
    def record_sql(_conn, _cur, stmt, *_args):
        observed.append(stmt.split(None, 1)[0].upper())

    sql_event.listen(relation_app.state.engine, 'before_cursor_execute', record_sql)
    try:
        params = dict(progress=EFFECT)
        target = '/radar/world/relations'
        stories = client.get('/api/radar/world/stories', params=dict(day='2026-11-03', days=1)).json()
        story_id = stories['indexed']['items'][0]['id']
        timeline = client.get('/radar/world/stories/' + story_id)
        assert timeline.status_code == 200 and '进展关系' in timeline.text
        assert client.get(target, params=params).status_code == 200
        assert client.get(BASE, params=params).status_code == 200
        assert not set(observed) & {'INSERT','UPDATE','DELETE','CREATE','DROP'}, observed

        claim = dict(from_key=CAUSE, to_key=EFFECT, kind='amplifies', mechanism='航道关闭延长了货船运输时间。',
                     alternative='也可能有清关延迟。')
        assert client.post(BASE, json=claim, headers={'Origin': 'https://other.example'}).status_code == 403
        r = client.post(BASE, json=claim)
        assert r.status_code == 200, r.text
        rel = r.json()
        assert rel['state'] == 'candidate'
        path = BASE + '/' + rel['id']
        assert client.post(BASE, json=claim).json()['id'] == rel['id']
        observed.clear()
        evidence = client.get(path + '/evidence', params=params)
        assert evidence.status_code == 200 and 'port' in evidence.text, evidence.text
        assert not set(observed) & {'INSERT','UPDATE','DELETE','CREATE','DROP'}, observed

        payload = dict(progress_key=EFFECT, decision='confirm', article_key='port', revision=1, quote=QUOTE)
        for change in [dict(article_key='unrelated'), dict(article_key='canal'), dict(quote='猜测的因果机制')]:
            denied = client.post(path + '/review', json={**payload, **change})
            assert denied.status_code in (409, 422), denied.text
        confirmed = client.post(path + '/review', json=payload)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()['state'] == 'confirmed'
        assert confirmed.json()['quote'] == QUOTE
        revoked = client.post(path + '/review', json=dict(progress_key=EFFECT, decision='revoke'))
        assert revoked.status_code == 200 and revoked.json()['state'] == 'revoked', revoked.text
    finally:
        sql_event.remove(relation_app.state.engine, 'before_cursor_execute', record_sql)
        client.close()

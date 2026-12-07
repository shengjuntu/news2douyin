from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.server.app import create_app
from news2douyin.trade_needs.models import TradeDataNeed, TradeNeedChange, TradeResearchMatter
from news2douyin.trade_needs.routes import FEED_PATH
from news2douyin.trade_needs.service import (
    initialize, need_key, normalize_query, replace_subscriptions, save_matter,
)
from news2douyin.trade_observations import MonthlyQuery
from test_postgres_integration import postgres_url


AUTH = {'X-API-Key': 'news-data-interop-fixture'}
QUERY = MonthlyQuery('trade_value', 156, 842, 'X', 'H6', '850152', '202510')
CUSTOMS_QUERY = MonthlyQuery('trade_value', 156, 502, 'X', 'CNHS2025', '85015200', '202510', 'gacc', 'CNY')


@pytest.fixture(params=['sqlite', 'postgres'])
def desk(request, tmp_path, monkeypatch):
    db_url = ('sqlite:///' + str(tmp_path / 'trade-need-test.db') if request.param == 'sqlite'
              else request.getfixturevalue('postgres_url'))
    monkeypatch.setenv('NEWS2DOUYIN_INTEROP_API_KEY', AUTH['X-API-Key'])
    app = create_app(db_url=db_url, storage_root=str(tmp_path / 'run'))
    client = TestClient(app)
    try:
        yield app.state.engine, client
    finally:
        client.close()
        app.state.engine.dispose()


def _feed(client, after=0, limit=100):
    response = client.get(FEED_PATH, params={'after': after, 'limit': limit}, headers=AUTH)
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'no-store'
    return response.json()


def test_authenticated_append_only_feed_shared_subscriptions_and_stream_identity(desk, monkeypatch):
    engine, client = desk
    assert client.get(FEED_PATH).status_code == 401
    assert client.post(FEED_PATH, headers=AUTH).status_code == 405
    assert client.get(FEED_PATH, params={'limit': 201}, headers=AUTH).status_code == 422
    monkeypatch.delenv('NEWS2DOUYIN_INTEROP_API_KEY')
    assert client.get(FEED_PATH, headers=AUTH).status_code == 503
    monkeypatch.setenv('NEWS2DOUYIN_INTEROP_API_KEY', AUTH['X-API-Key'])

    baseline = _feed(client)
    assert baseline['contract_version'] == 1
    assert len(baseline['stream_id']) == 32
    assert baseline['items'] == []
    initialize(engine)
    assert _feed(client) == baseline

    with Session(engine) as session:
        key = save_matter(session, 'issue-a', '待核材料').key
        first_ids = replace_subscriptions(session, 'weekly:one', key, [QUERY, QUERY])
        assert first_ids == (need_key(QUERY),)
        session.commit()
    with Session(engine) as session:
        key = save_matter(session, 'issue-b', '独立研究事项').key
        replace_subscriptions(session, 'workbench:two', key, [QUERY, CUSTOMS_QUERY])
        replace_subscriptions(session, 'workbench:two', key, [CUSTOMS_QUERY, QUERY])
        session.commit()

    first = _feed(client, limit=1)
    assert first['has_more'] and first['items'][0]['query'] == QUERY.params()
    assert 'currency' not in first['items'][0]['query']
    close = _feed(client, after=first['next_cursor'])
    assert not close['has_more'] and close['items'][0]['query'] == CUSTOMS_QUERY.params()
    assert first['stream_id'] == close['stream_id'] == baseline['stream_id']
    assert close['items'][0]['need_id'] == need_key(CUSTOMS_QUERY)
    assert len(close['items']) == 1 and close['items'][0]['active']

    with Session(engine) as session:
        replace_subscriptions(session, 'weekly:one', None, [])
        session.commit()
    assert _feed(client, after=close['next_cursor'])['items'] == []
    with Session(engine) as session:
        replace_subscriptions(session, 'workbench:two', None, [])
        session.commit()
    final = _feed(client, after=close['next_cursor'])
    assert {item['need_id'] for item in final['items']} == {need_key(QUERY), need_key(CUSTOMS_QUERY)}
    assert all(not item['active'] for item in final['items'])
    assert sorted(item['seq'] for item in final['items']) == [item['seq'] for item in final['items']]
    with Session(engine) as session:
        assert session.get(TradeResearchMatter, 'issue-a').title == '待核材料'
        assert not session.get(TradeDataNeed, need_key(QUERY)).active
        replace_subscriptions(session, 'weekly:one', 'issue-a', [QUERY])
        session.commit()
    recovered, = _feed(client, after=final['next_cursor'])['items']
    assert recovered['active'] and recovered['need_id'] == need_key(QUERY)


def test_rollback_unpublished_and_concurrent_cursor_commit_order(desk):
    engine, client = desk
    with Session(engine) as session:
        save_matter(session, 'throwaway', '将被回滚的需求')
        replace_subscriptions(session, 'workbench:throwaway', 'throwaway', [QUERY])
        session.rollback()
    assert not _feed(client)['items']

    first_flushed, second_preparing, release_first = Event(), Event(), Event()

    def first_writer():
        with Session(engine) as session:
            save_matter(session, 'issue-one', '第一笔')
            replace_subscriptions(session, 'weekly:one', 'issue-one', [QUERY])
            first_flushed.set()
            assert release_first.wait(10)
            session.commit()

    def second_writer():
        assert first_flushed.wait(10)
        with Session(engine) as session:
            second_preparing.set()
            save_matter(session, 'issue-two', '第二笔')
            replace_subscriptions(session, 'weekly:two', 'issue-two', [CUSTOMS_QUERY])
            session.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        one, two = pool.submit(first_writer), pool.submit(second_writer)
        try:
            assert second_preparing.wait(10)
            assert _feed(client)['items'] == []
        finally:
            release_first.set()
        one.result(10)
        two.result(10)
    first, second = _feed(client)['items']
    assert first['need_id'] == need_key(QUERY) and first['seq'] < second['seq']
    assert second['need_id'] == need_key(CUSTOMS_QUERY)
    with Session(engine) as session:
        assert len(session.exec(select(TradeNeedChange)).all()) == 2


def test_canonical_need_key_keeps_sources_and_native_code_distinct():
    query = QUERY.params()
    assert need_key(dict(reversed(list(query.items())))) == need_key(QUERY)
    assert normalize_query({**query, 'currency': None}) == query
    assert need_key(QUERY) != need_key(CUSTOMS_QUERY)
    with pytest.raises(ValueError):
        normalize_query({**query, 'partner_code': True})
    with pytest.raises(ValueError):
        normalize_query({**query, 'currency': 'CNY'})
    with pytest.raises(ValueError):
        normalize_query({**query, 'cmd_code': '85015200'})
    with pytest.raises(ValueError):
        normalize_query({**query, 'reporter_code': 251})

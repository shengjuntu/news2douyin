from datetime import datetime, timezone
from json import loads
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.export_weekly.models import ExportNeedRegistration, ExportWatch, ExportWatchSource
from news2douyin.server import trade_needs
from news2douyin.server.app import create_app
from news2douyin.trade_needs.models import TradeDataNeed, TradeNeedChange, TradeSubscription
from test_postgres_integration import postgres_url


@pytest.fixture(params=['sqlite', 'postgres'])
def desk(request, tmp_path, monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_EXPORT_WEEKLY_AUTO', '0')
    db = request.getfixturevalue('postgres_url') if request.param == 'postgres' else 'sqlite:///'+str(tmp_path / 'desk.db')
    app = create_app(db_url=db, storage_root=str(tmp_path))
    yield app, TestClient(app)
    app.state.engine.dispose()


def _register(client, **fields):
    payload = {'title': '一个研究事项', 'market': 'us', 'hs': '850152', 'classification': 'H6', 'month': '2025-04'}
    response = client.post(trade_needs.PAGE, data={**payload, **fields}, follow_redirects=False)
    assert response.status_code == 303, response.text
    return parse_qs(urlsplit(response.headers['location']).query)['matter'][0]


def test_workbench_deduplicates_across_matters_and_checks_one_remote_status(desk, monkeypatch):
    app, client = desk
    calls = []
    monkeypatch.setattr(trade_needs, 'trade_view_settings', lambda: ('https://tv.test', 'key'))

    def status(base, key, path, *, raw):
        calls.append(path)
        return dict(contract_version=1, need_id=path.rsplit('/', 1)[-1], active=True,
                    state='pending_import', reason='从海关导入所需月份', task_id=None, checked_at='2025-05-02')

    monkeypatch.setattr(trade_needs, 'trade_view_get', status)
    assert client.get(trade_needs.PAGE).status_code == 200
    first = _register(client)
    second = _register(client)
    assert first != second
    assert _register(client, matter=first) == first
    with Session(app.state.engine) as session:
        need, = session.exec(select(TradeDataNeed)).all()
        key = need.key
        head, = session.exec(select(TradeNeedChange)).all()
        assert head.active and head.need_id == key
        assert len(session.exec(select(TradeSubscription)).all()) == 2
    assert len(calls) == 0
    text = client.get(trade_needs.PAGE, params={'matter': first, 'need': key}).text
    assert '待导入海关原表' in text and '从海关导入所需月份' in text
    assert calls == [trade_needs.STATUS_PATH + key]

    with Session(app.state.engine) as session:
        canonical = loads(session.get(TradeDataNeed, key).query)

    def observed(base, secret, path, *, raw):
        return dict(contract_version=1, need_id=key, state='ready', checked_at='2025-05-02T02:13:00+00:00',
                    observation=dict(contract_version=1, query=canonical, value=0, unit='USD',
                                     coverage={'local':'verified','publication':'published','record':'present'},
                                     evidence={'provider':'UN Comtrade','files':[{'file_id':5,'task_id':7}],
                                               'revision':'monthly:revision'}))

    monkeypatch.setattr(trade_needs, 'trade_view_get', observed)
    observed_page = client.get(trade_needs.PAGE, params={'need': key}).text
    assert '0.00 美元' in observed_page and '归档编号 5' in observed_page
    assert '2025-05-02 10:13 北京时间' in observed_page

    for matter in (first, second):
        response = client.post(trade_needs.PAGE+'/stop', data={'matter': matter, 'need': key}, follow_redirects=False)
        assert response.status_code == 303
        with Session(app.state.engine) as session:
            need = session.get(TradeDataNeed, key)
            assert need.active is (matter == first)
    with Session(app.state.engine) as session:
        assert [row.active for row in session.exec(select(TradeNeedChange).order_by(TradeNeedChange.seq))] == [True, False]

    def unseen(*a, **kw):
        raise HTTPException(404)

    monkeypatch.setattr(trade_needs, 'trade_view_get', unseen)
    assert '暂无该需求的状态' in client.get(trade_needs.PAGE, params={'need': key}).text


def test_weekly_backfill_keeps_original_watch_and_cross_year_scope(desk):
    app, client = desk
    with Session(app.state.engine) as session:
        active = ExportWatch(key='legacy-weekly', matter='text with spaces', title='长' * 490,
                             source='file:///unverified', market='us', effective='2026-01-01',
                             hs='85015200', classification='CNHS2026', mechanism='证据', created='2025-01-01',
                             due=4_000_000_000)
        session.add(active)
        session.flush()
        session.add(ExportWatchSource(watch=active.key, source='gacc', currency='CNY', partner_code='502'))
        session.add(ExportWatch(key='ended-weekly', matter='inactive', title='结束跟踪', source='',
                                market='us', effective='2025-05-01', hs='850152', classification='H6',
                                mechanism='', created='2025-01-01', active=False))
        session.commit()
    worker = app.state.export_weekly_worker
    now = datetime(2026, 1, 4, tzinfo=timezone.utc)
    assert worker.step(now)
    assert not worker.step(now)
    with Session(app.state.engine) as session:
        assert session.get(ExportNeedRegistration, 'legacy-weekly') is not None
        assert session.get(ExportNeedRegistration, 'ended-weekly') is None
        need, = session.exec(select(TradeDataNeed)).all()
        assert '"period":"202601"' in need.query and '"currency":"CNY"' in need.query
        assert len(session.get(ExportWatch, 'legacy-weekly').title) == 490
        key = need.key
    response = client.post('/workbench/export-weekly/finish',
                           data={'week': '2025-12-22', 'key': 'legacy-weekly'}, follow_redirects=False)
    assert response.status_code == 303
    with Session(app.state.engine) as session:
        assert not session.get(TradeDataNeed, key).active
        assert not session.get(ExportWatch, 'legacy-weekly').active


def test_old_customs_status_requires_aggregate_before_showing_ready(desk, monkeypatch):
    app, client = desk
    matter = _register(client, amount_series='gacc/CNY')
    with Session(app.state.engine) as session:
        row, = session.exec(select(TradeDataNeed)).all()
        key, query = row.key, loads(row.query)
    proof = {'provider': 'gacc', 'revision': 'r1', 'files': [{'file_id': 3, 'task_id': 4}]}
    observation = dict(contract_version=1, query=query, value=12345, unit='CNY', evidence=proof,
                       coverage=dict(local='verified', publication='published', record='present'))
    monkeypatch.setattr(trade_needs, 'trade_view_settings', lambda: ('https://tv.test', 'key'))
    monkeypatch.setattr(trade_needs, 'trade_view_get', lambda *a, **kw: dict(
        contract_version=1, need_id=key, state='ready', observation=observation))
    params = dict(matter=matter, need=key)
    old = client.get(trade_needs.PAGE, params=params).text
    assert '汇总范围待复核' in old and '12,345' not in old and '数据可用' not in old
    proof['scope_check'] = 'customs-aggregate-v1'
    ready = client.get(trade_needs.PAGE, params=params).text
    assert '12,345.00 元人民币' in ready and '数据可用' in ready

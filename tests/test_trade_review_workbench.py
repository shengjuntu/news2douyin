from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from sqlmodel import Session

from news2douyin.desk.models import Watch
from news2douyin.server import trade_needs, trade_review
from news2douyin.server.app import create_app
from news2douyin.trade_review import observations
from news2douyin.trade_needs.models import TradeDataNeed
from news2douyin.trade_needs.service import need_key, save_matter

MATTER = 'scope/china-export'
FOCUS = 'w_115752f0d58b4a7d80286daa97384001'


def test_trade_matter_routes_render_observations_and_immutable_handoff(tmp_path):
    app = create_app(db_url='sqlite:///' + str(tmp_path / 'trade-review.db'), storage_root=str(tmp_path))
    client = TestClient(app)
    with Session(app.state.engine) as session:
        save_matter(session, MATTER, '出口政策研究')
        session.add(Watch(key=FOCUS, name='供应链焦点', kind='长期事件', scope='工业用电机'))
        session.commit()

    path = trade_review.PAGE
    assert '外贸周报' in client.get('/workbench').text
    assert '贸易研究事项' in client.get('/workbench/export-weekly/references').text
    assert '出口政策研究' in client.get(path).text
    assert client.post(path + '/focus', data={'matter': MATTER, 'focus': FOCUS},
                       headers={'Origin': 'https://other.example'}).status_code == 403
    assert client.post(path + '/focus', data={'matter': MATTER, 'focus': FOCUS},
                       follow_redirects=False).status_code == 303
    response = client.get('/focus/' + FOCUS)
    assert response.status_code == 200 and '出口政策研究' in response.text
    assert '供应链焦点' in client.get(path, params={'matter': MATTER}).text

    for period, value in (('2024-05', 0), ('2025-05', 2)):
        registration = client.post(trade_needs.PAGE, follow_redirects=False, data={
            'matter': MATTER, 'market': 'us', 'hs': '850152', 'classification': 'H6', 'month': period,
        })
        assert registration.status_code == 303, registration.text
        query = trade_needs.build_query('un_comtrade/USD', 'us', '', 'trade_value', 'X', 'H6', '850152', period)
        key = need_key(query)
        with Session(app.state.engine) as session:
            assert session.get(TradeDataNeed, key)
            observations.record(session, MATTER, key, dict(
                contract_version=1, query=query.params(), value=value, unit='USD',
                coverage=dict(publication='published', local='verified', record='present'),
                evidence=dict(provider='UN Comtrade', revision=f'monthly:test:{period}',
                              files=[dict(file_id=10, task_id=20)]),
            ), observed_at=datetime.now(timezone.utc))
            session.commit()

    detail = client.get(path, params={'matter': MATTER})
    assert detail.status_code == 200
    assert '0.00 美元' in detail.text and '同比' in detail.text and '归档编号 10' in detail.text
    assert client.get(path, params={'matter': MATTER, 'as_of': '2026-12-07T12:00'}).status_code == 422
    packet_response = client.get(path+'/packet.json', params={'matter': MATTER})
    assert packet_response.status_code == 200
    packet = packet_response.json()
    assert packet['comparisons']['yoy'][0]['relative_pct'] is None
    data = dict(matter=MATTER, as_of=packet['as_of'], receipt=packet['snapshot_id'])
    first = client.post(path+'/rundesk', data=data, follow_redirects=False)
    second = client.post(path+'/rundesk', data=data, follow_redirects=False)
    assert first.status_code == second.status_code == 303
    assert first.headers['location'] == second.headers['location']
    case = client.get(first.headers['location'])
    assert case.status_code == 200 and '返回贸易研究事项的取证版本' in case.text
    snapshot = client.get(path+'/packet.json', params=dict(matter=MATTER, snapshot=packet['snapshot_id'])).json()
    assert snapshot == packet
    wrong = client.post(path+'/rundesk', data=dict(data, receipt='0'*64), follow_redirects=False)
    assert wrong.status_code == 409

    undo = client.post(path+'/focus', data={'matter': MATTER, 'focus': FOCUS, 'action': 'unlink'},
                       follow_redirects=False)
    assert undo.status_code == 303 and parse_qs(urlsplit(undo.headers['location']).query)['matter'] == [MATTER]
    assert '出口政策研究' not in client.get('/focus/' + FOCUS).text
    app.state.engine.dispose()

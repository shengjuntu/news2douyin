from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.candidates.models import SourceReport
from news2douyin.finance.models import FinanceDocument
from news2douyin.geoeconomics import extract, runtime, service
from news2douyin.geoeconomics.models import PolicyAction, PolicyDocument, TradeExposure, TradeExposureEvidence
from news2douyin.server.app import create_app
from news2douyin.trade_observations import REPORTERS, interop
from news2douyin.world_radar import briefing
from test_postgres_integration import postgres_url


@pytest.fixture(params=('sqlite','postgres'))
def setup(request, tmp_path, monkeypatch):
    url = ('sqlite:///' + str(tmp_path/'state.db') if request.param == 'sqlite'
           else request.getfixturevalue('postgres_url'))
    monkeypatch.setenv('NEWS2DOUYIN_COUNTRY_AUTO','0')
    monkeypatch.setenv('NEWS2DOUYIN_COUNTRY_USE_MODEL','0')
    app = create_app(db_url=url, storage_root=str(tmp_path))
    yield app, TestClient(app)
    app.state.engine.dispose()


def add(session, day, key, title, domain='mofcom.gov.cn', provider='wire'):
    clock = day+'T06:00:00Z'
    session.add(SourceReport(key=key,provider=provider,batch='',row_index=1,
        url='https://'+domain+'/'+key,title=title,observed_at=clock,published_at=clock))


def test_real_entry_points_and_time_cutoff(setup, monkeypatch):
    app, client = setup
    root = '/radar/world/country-relations'
    a = '商务部公告2023年第91号 对原产于日本和美国的进口样品启动反倾销调查'
    b = '商务部公告2023年第91号 决定暂停对原产于日本和美国的进口样品调查'
    with Session(app.state.engine) as s:
        add(s,'2023-07-01','one',a)
        add(s,'2023-07-01','copy',a)
        add(s,'2023-07-02','two',b)
        add(s,'2023-07-02','press','美国贸易代表办公室向中国提出贸易磋商','wire.example')
        add(s,'2023-07-02','global','商务部公告2023年第92号 关于实施出口管制的公告')
        add(s,'2023-07-02','uncertain','商务部否认已批准对日本的出口许可')
        s.commit()
    for day in ('2023-07-01','2023-07-02','2023-07-02'):
        assert client.post(root+'/scan',data={'day':day},follow_redirects=False).status_code == 303
        assert app.state.policy_worker.step(datetime.fromisoformat(day+'T14:00:00+00:00'))
    with Session(app.state.engine) as s:
        old = service.states(s,'2023-07-01','jp')
        assert len(old) == 1 and old[0][0].stage == 'inquiry' and not old[0][1]
        current = service.states(s,'2023-07-02','jp')
        assert len(current) == 1 and current[0][1] == 'inquiry'
        matter = current[0][0].matter
        assert current[0][0].stage == 'suspended'
        assert {a.target for a,p in service.states(s,'2023-07-02')} == {'jp','us',''}
        assert len(service.matter_history(s,matter,'2023-07-02')) == 6
        assert s.exec(select(PolicyDocument).where(PolicyDocument.state=='unresolved')).first()
        assert any(a.actor=='us' and a.target=='cn' and not a.official for a in s.exec(select(PolicyAction)))
    assert '国家关系' in client.get('/radar/world').text
    assert '暂无' not in client.get(root+'?day=2023-07-01&partner=jp').text.split('政策与双边关系')[1].split('扫描状态')[0]
    assert '启动调查或复审' in client.get(root+'?matter='+matter+'&day=2023-07-01').text
    assert '暂停或延期' not in client.get(root+'?matter='+matter+'&day=2023-07-01').text
    assert client.get(root+'?matter='+matter+'&day=2023-06-30').status_code==404
    assert '跟踪「' in client.get('/focus?new=1&policy='+matter+'&policy_day=2023-07-01').text
    assert client.post(root+'/scan',data={'day':'2023-07-02'},headers={'Origin':'https://other.example'}).status_code == 403
    data = briefing.prepare(app.state.engine,'2023-07-02',use_model=False)
    assert any(x['matter']==matter for x in data['country_changes'])
    assert not any(x['actor']=='us' for x in data['country_changes'])
    monkeypatch.setattr(interop,'trade_view_settings',lambda: ('http://trade.example','test'))
    def facts(base,key,path,params,raw,include_headers=False):
        if path == REPORTERS:
            assert include_headers
            return [], {}
        assert raw and path.endswith('/392') and params['partner_code']==156
        return dict(window={'current_from':'202307','current_to':'202307'},market={'reporter_code':392,
            'share_pct':35,'current_usd':100,'partner_current_usd':35},flow_code='M',currency='USD',
            cmd_code='2603',classification_code='H6',partner_code=156)
    monkeypatch.setattr(interop,'trade_view_get',facts)
    form=dict(matter=matter,buyer='jp',supplier='cn',hs='2603',revision='H6',period='202307')
    assert client.post(root+'/exposure',data=form,follow_redirects=False).status_code==303
    assert client.post(root+'/exposure',data=form,follow_redirects=False).status_code==303
    assert '35.0%' in client.get(root+'?matter='+matter).text
    assert '35.0%' not in client.get(root+'?matter='+matter+'&day=2023-07-02').text
    with Session(app.state.engine) as s:
        [exposure] = s.exec(select(TradeExposure)).all()
        assert s.get(TradeExposureEvidence, exposure.key).payload


def test_unknown_country_and_optional_model(monkeypatch):
    quote='美国贸易代表办公室向中国提出贸易磋商'
    doc=PolicyDocument(key='a',day='2023-07-02',observed='2023-07-02T00:00:00Z',url='https://ustr.gov/news',
        title='关于美中贸易政策的说明',excerpt=quote,provider='wire')
    monkeypatch.setattr(extract,'_chat',lambda *args,**kw: {'actions':[
        dict(agency='ustr',stage='consultation',quote=quote),
        dict(agency='ustr',stage='effective',quote='虚构的贸易措施已生效')]})
    rows=extract.extract(doc,use_model=True)
    assert len(rows)==1 and rows[0]['actor']=='us' and rows[0]['target']=='cn'
    doc.excerpt='据传，'+quote+'，尚待核实。'
    assert not extract.extract(doc,use_model=True)


def test_public_comments_and_consultations_coexist_with_policy(setup):
    app, client = setup
    with Session(app.state.engine) as s:
        for day,key,tail in [
            ('2023-07-01','rule','对日本实施出口管制的公告'),
            ('2023-07-02','comment','表示对日本的出口许可已获批准'),
            ('2023-07-03','repeat','表示对日本的出口许可已获批准')]:
            add(s,day,key,'商务部公告2023年第95号 '+tail)
        s.commit()
    for day in ('2023-07-01','2023-07-02','2023-07-03'):
        runtime.request_day(app.state.engine,day)
        app.state.policy_worker.step(datetime.fromisoformat(day+'T13:00:00+00:00'))
    with Session(app.state.engine) as s:
        latest=service.states(s,'2023-07-03','jp')
        assert {a.stage for a,_ in latest} == {'adopted','statement'}
        assert not service.brief_changes(s,'2023-07-03')
        assert service.brief_changes(s,'2023-07-02')[0]['stage'] == '公开表态'
        assert ('cn','jp','政策程序',1) in service.partner_overview(s,'2023-07-03')
    assert '按贸易伙伴查看行动' in client.get('/radar/world/country-relations?day=2023-07-03').text


def test_late_official_notice_visible_on_receipt_day(setup):
    app, _ = setup
    with Session(app.state.engine) as s:
        s.add(FinanceDocument(key='d', identity='i', revision=1, feed='mofcom',
            title='商务部公告2023年第23号 关于实施出口管制的公告', url='https://www.mofcom.gov.cn/d',
            published='2023-07-03', edition_day='2023-07-03', observed_at='2023-07-08T01:00:00Z'))
        s.commit()
    for day in ('2023-07-03','2023-07-08'):
        runtime.request_day(app.state.engine,day)
        app.state.policy_worker.step(datetime.fromisoformat(day+'T12:00:00+00:00'))
    with Session(app.state.engine) as s:
        assert not service.states(s,'2023-07-07')
        [(a, previous)] = service.states(s,'2023-07-08')
        assert (a.action_day, a.day, a.target) == ('2023-07-03','2023-07-08','')
        assert previous is None

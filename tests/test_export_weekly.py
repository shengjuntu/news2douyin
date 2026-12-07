from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit
import json

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.candidates.models import SourceReport
from news2douyin.trade_observations import DETAIL, MARKET, REPORTERS, TREND
from news2douyin.export_weekly import runtime, trade
from news2douyin.export_weekly.models import ExportReading, ExportWatch, ExportWeekEdition, ExportWeekJob
from news2douyin.server.app import create_app
from test_postgres_integration import postgres_url

PAGE = '/workbench/export-weekly'


def clock(iso):
    return datetime.fromisoformat(iso).replace(tzinfo=timezone.utc)


@pytest.fixture(params=['sqlite','postgres'])
def desk(request,tmp_path,monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_EXPORT_WEEKLY_AUTO','0')
    database = request.getfixturevalue('postgres_url') if request.param=='postgres' else 'sqlite:///'+str(tmp_path/'d.db')
    app = create_app(db_url=database,storage_root=str(tmp_path))
    yield app, TestClient(app)
    app.state.engine.dispose()


@pytest.fixture
def peer(monkeypatch):
    state = dict(offline=False, amount=None, requests=[])
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url=urlsplit(self.path)
            q={k:v[0] for k,v in parse_qs(url.query).items()}
            state['requests'].append((url.path,q))
            if self.headers.get('X-API-Key')!='local-test' or state['offline']:
                self.send_error(503)
                return
            period = q.get('period_from') or q.get('end_period')
            amount = 150 if period=='202306' else state['amount']
            if url.path == REPORTERS:
                body = []
            elif url.path == TREND:
                body=dict(dataset='UN Comtrade',reporter_code=156,flow_code='X',currency='USD',
                    basis='reporter_exports',frequency='monthly',classification_code='H6',cmd_code='1006',
                    partner_code=392,items=[dict(period=period,value_usd=amount,
                    observed_value_usd=999,coverage=dict(status='verified' if amount is not None else 'no_catalog'),
                    file_id=5 if amount is not None else None,task_id=3 if amount is not None else None)])
            elif url.path == DETAIL:
                body=dict(total=1,items=[dict(period=period,reporter_code=156,partner_code=392,
                    flow_code='X',classification_code='H6',cmd_code='1006',primary_value=amount,
                    quantity=10,quantity_unit='kg',file_id=5,partner2_code=0,customs_code='C00',transport_mode_code=0)])
            elif url.path == MARKET+'392':
                body=dict(flow_code='M',currency='USD',classification_code='H6',cmd_code='1006',partner_code=156,
                    window=dict(current_from=period,current_to=period),market=dict(reporter_code=392,
                    current_usd=100,partner_current_usd=20,share_pct=20))
            else:
                self.send_error(404); return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())
        def log_message(self,*args):
            pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread=Thread(target=server.serve_forever,daemon=True)
    thread.start()
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_VIEW_BASE_URL',f'http://127.0.0.1:{server.server_port}')
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_VIEW_API_KEY','local-test')
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


def test_weekly_lifecycle_peer_outage_publication_and_revisions(desk,peer,monkeypatch):
    app, client = desk
    worker=app.state.export_weekly_worker
    week='2023-07-17'
    def make(week,at):
        assert client.post(PAGE+'/generate',data={'week':week},follow_redirects=False).status_code==303
        assert worker.step(clock(at))
        return client.get(PAGE+'/download',params=dict(week=week,revision=1,evidence='true')).json()
    with Session(app.state.engine) as s:
        for key,title,seen in [('a','Port strike delays exports','2023-07-20T03:00:00Z'),
                               ('b','Port strike delays exports','2023-07-20T04:00:00Z'),
                               ('c','Export ban after cutoff','2023-07-23T16:00:00Z')]:
            s.add(SourceReport(key=key,provider='wire',batch='',row_index=0,url='https://wire.test/'+key,
                title=title,observed_at=seen))
        s.commit()
    assert '中国出口周报' in client.get('/workbench').text
    issue=make(week,'2023-07-24T02:00')
    assert len(issue['items'])==1 and issue['items'][0]['indirect']
    item=issue['items'][0]['key']
    assert client.get(PAGE+'?week='+week).status_code==200
    assert client.post(PAGE+'/review',data=dict(week=week,revision=1),follow_redirects=False).status_code==303
    assert '已复核' in client.get(PAGE+'/download',params=dict(week=week,revision=1)).text
    form=dict(week=week,revision=1,item=item,market='jp',hs='1006',classification='H6',
              effective='2023-07-20',mechanism='测试假设：采购方可能调整订单。')
    from news2douyin.server import export_weekly
    monkeypatch.setattr(export_weekly,'datetime',type('Clock',(datetime,),{
        'now':classmethod(lambda cls,tz=None:clock('2023-07-24T03:00').astimezone(tz))}))
    assert client.post(PAGE+'/watch',data=form,headers={'Origin':'https://bad.example'}).status_code==403
    for _ in range(2):
        assert client.post(PAGE+'/watch',data=form,follow_redirects=False).status_code==303
    monkeypatch.setattr(export_weekly,'datetime',datetime)
    # Network outage is recoverable; it cannot block a weekly edition.
    peer['offline']=True
    assert worker.step(clock('2023-07-24T04:00'))
    with Session(app.state.engine) as s:
        [w]=s.exec(select(ExportWatch)).all()
        assert w.failures==1 and not s.exec(select(ExportReading)).all()
        key=w.key
    peer['offline']=False
    worker.step(clock('2023-07-25T00:00'))
    issue=make('2023-07-24','2023-07-31T02:00')
    assert len(issue['waiting'])==1 and issue['updates'][0]['data']['baseline']['usd']==150
    assert issue['updates'][0]['data']['baseline']['qty']==10
    assert issue['updates'][0]['data']['target']['period']=='202308' and issue['updates'][0]['data']['target']['usd'] is None
    peer['amount']=0
    worker.step(clock('2023-09-01T02:00'))
    issue=make('2023-08-28','2023-09-04T02:00')
    assert not issue['waiting'] and issue['updates'][0]['data']['target']['usd']==0
    assert issue['updates'][0]['data']['share']['percent']==20
    assert 'local-test' not in json.dumps(issue)
    peer['amount']=210
    worker.step(clock('2023-09-09T02:00'))
    issue=make('2023-09-04','2023-09-11T02:00')
    assert issue['updates'][0]['data']['target']['usd']==210 and issue['updates'][0]['prior']['target']['usd']==0
    assert all(q['flow_code']=='X' for p,q in peer['requests'] if p==TREND)
    assert client.get(PAGE+'/download',params=dict(week='2023-08-28',revision=1,evidence='true')).json()['updates'][0]['data']['target']['usd']==0
    response=client.post(PAGE+'/research',data=dict(week='2023-09-04',revision=1,item=key),follow_redirects=False)
    assert response.status_code==303 and response.headers['location'].startswith('/research/')
    assert client.get(response.headers['location']).status_code==200


def test_schedule_and_retry_are_durable(desk,monkeypatch):
    app, client=desk
    worker=app.state.export_weekly_worker
    monkeypatch.setenv('NEWS2DOUYIN_EXPORT_WEEKLY_AUTO','1')
    assert runtime.schedule(clock('2023-07-23T22:59'))==date(2023,7,10)
    assert runtime.schedule(clock('2023-07-23T23:00'))==date(2023,7,17)
    # A restart after missed Mondays catches up one week per step.
    assert worker.step(clock('2023-07-24T01:00'))
    again=runtime.WeeklyWorker(app.state.engine)
    for _ in range(3):
        assert again.step(clock('2023-08-14T02:00'))
    assert not again.step(clock('2023-08-14T02:00'))
    with Session(app.state.engine) as s:
        assert len(s.exec(select(ExportWeekEdition)).all())==4
        assert len(s.exec(select(ExportWeekJob)).all())==4
    assert trade.months('2024-01-01')==('202312','202401')
    assert {k:trade.markets()[k][1] for k in ('us','fr','in')} == {'us':842,'fr':251,'in':699}
    assert trade.months('2024-02-29')==('202401','202403')


def test_partial_amounts_and_revision_identity(desk,monkeypatch):
    app,client=desk
    worker=app.state.export_weekly_worker
    snapshots=[
        {'baseline':{'period':'202306','usd':100,'qty':9,'unit':'kg','file_id':8},'target':{'period':'202308','usd':None},'share':None},
        {'baseline':{'period':'202306','usd':100,'qty':None,'unit':None,'file_id':8,'quantity_error':True},
         'target':{'period':'202308','usd':None},'share':None},
    ]
    with Session(app.state.engine) as s:
        s.add(ExportWatch(key='watch',matter='matter',title='贸易措施',source='https://example.org',
            market='jp',hs='1006',classification='H6',effective='2023-07-11',mechanism='假设',
            created='2023-07-12T00:00:00Z'))
        s.commit()
    monkeypatch.setattr(trade,'read',lambda *args:snapshots.pop(0))
    for day in ('2023-09-01','2023-09-04'):
        worker.step(clock(day+'T03:00'))
    with Session(app.state.engine) as s:
        [reading]=s.exec(select(ExportReading)).all()
        assert reading.version==1 and json.loads(reading.payload)['baseline']['qty']==9
    form=dict(key='watch',week='2023-07-10')
    assert client.post(PAGE+'/finish',data=form,follow_redirects=False).status_code==303
    assert client.post(PAGE+'/check',data=form).status_code==409


def test_legacy_watch_with_unknown_market_still_renders_and_archives(desk):
    app, client = desk
    with Session(app.state.engine) as s:
        s.add(ExportWatch(key='historic', matter='historic-matter', title='历史观察', market='zz',
            hs='0406', classification='H6', effective='2023-07-20', created='2023-07-21T00:00:00Z',
            active=False, mechanism='旧记录', source='https://example.org/primary'))
        s.commit()
    assert client.get(PAGE, params={'week':'2023-07-17'}).status_code == 200
    assert client.post(PAGE+'/generate',data={'week':'2023-07-17'},follow_redirects=False).status_code == 303
    assert app.state.export_weekly_worker.step(clock('2023-07-24T02:00'))
    data = client.get(PAGE+'/download',params=dict(week='2023-07-17',revision=1,evidence='true')).json()
    assert data['waiting'][0]['market'] == 'ZZ'

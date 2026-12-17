"""Dispatch safety with a disposable DB, concurrent operators and faulting RDCA receipts."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import runpy
from threading import Event,Lock

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select,update,func

from test_wiki93 import client
from test_wiki_goals import GROUP,FOCUS,save
from test_wiki_budget import get,post
from test_postgres_integration import postgres_url
from test_trade_policy import policy_database
from news2douyin.server.app import create_app
from news2douyin.server import wiki_budget as jb,wiki_goals as goals,wiki_dispatch as dj
from news2douyin.server import wiki_dispatch_remote as rd

MCP=dj.MCP
ROOT=dj.ROOT
OP='operator-'+('X'*27)
CTRL='controller-'+('Y'*27)
SECRET='test-server-'+('Z'*27)


def config(**extra):
    options=dict(MODE='sandbox',TOKEN=CTRL,APPROVAL=OP,URL='http://127.0.0.1:38001',
                 RUNDESK_TOKEN=SECRET,WORKSPACE='workspace',INSTANCE='default')
    return rd.Config({rd.PREFIX+k:v for k,v in dict(options,**extra).items()})


class Queue:
    def __init__(self):
        self.lock=Lock()
        self.tasks={}
        self.receipts={}
        self.posts=[]
        self.cancels=[]
        self.calls=[]
        self.demo=True
        self.fault=''
        self.started=Event()
        self.release=Event()

    def request(self,method,path,payload=None,*,key=None):
        self.calls.append((method,path))
        if path=='/meta':
            return dict(apiVersions=['v1'],capabilities=['api-v1','idempotency','configuration-summary'],demo=self.demo)
        if path.startswith('/requests/'):
            k=path.split('/')[-1]
            if self.fault=='processing':
                return dict(state='processing',path='/tasks',method='POST')
            if k not in self.receipts:
                raise rd.RemoteError('none',status=404,code='request_not_found')
            return deepcopy(self.receipts[k])
        if path=='/tasks' and method=='POST':
            with self.lock:
                self.posts.append((key,deepcopy(payload)))
                if self.fault=='before':
                    raise rd.RemoteError(SECRET,uncertain=True)
                name='task-'+str(len(self.tasks)+1)
                task=dict(id=name,sessionId='session-'+name,runId='',spec=deepcopy(payload),status='queued')
                self.tasks[name]=task
                self.receipts[key]=dict(path=path,state='completed',method='POST',httpStatus=202,response=deepcopy(task))
            if self.fault=='after':
                raise rd.RemoteError(SECRET,uncertain=True)
            if self.fault=='crash':
                raise SystemExit('simulate termination')
            if self.fault=='hold':
                self.started.set()
                assert self.release.wait(8)
            return deepcopy(task)
        name=path.split('/')[2]
        t=self.tasks[name]
        if path.endswith('/cancel'):
            self.cancels.append(name)
            t['status']='completed' if self.fault=='race' else 'canceled'
        if self.fault=='mismatch':
            return dict(t,id='other')
        return deepcopy(t)


def setup(c,**extra):
    core=c.app.state.wiki_core
    save(core,dict(GROUP,subjects='甲国、乙国、丙国、丁国'))
    assert post(c,get(c,budget=8)).status_code==303
    q=Queue()
    service=dj.Dispatcher(core,config(**extra),lambda _:q)
    return service,q


def approve(s,n=1):
    b=s.board()
    return s.approve(b['day'],b['revision'],b['token'],b['binding'],[t['key'] for t in b['choices'][:n]])


def rpc(c,name='',args=None,token=CTRL,headers=None):
    info=dict(jsonrpc='2.0',id=7,method='tools/list' if not name else 'tools/call',
              params=dict(name='wiki_dispatch_'+name,arguments=args or {}) if name else {})
    return c.post(MCP,json=info,headers={'authorization':'Bearer '+token,'mcp-protocol-version':'2025-11-25',**(headers or {})})


def test_default_off_and_bad_secrets(client):
    assert rpc(client).status_code==503
    assert '派发已关闭' in client.get(ROOT).text
    assert config(TOKEN='brief').mode=='off'
    assert config(MODE='live',APPROVAL=CTRL).mode=='off'
    assert config(MODE='live',APPROVAL='').mode=='off'
    assert config(POINTS='-1').mode=='off'
    assert rd.Config({rd.PREFIX+'MODE':'sandbox',rd.PREFIX+'TOKEN':CTRL,'NEWS2DOUYIN_WIKI_MCP_TOKEN':CTRL}).mode=='off'
    with pytest.raises(ValueError):
        config(URL='https://invalid.example').resolve(client.app.state.wiki_core)
    with pytest.raises(ValueError):
        config(RUNDESK_TOKEN=CTRL).resolve(client.app.state.wiki_core)


def test_claim_before_after_lost_reply_and_recovery(client):
    s,q=setup(client)
    a,b=approve(s,2)
    q.fault='before'
    r=s.act('claim',a['id'],0)
    assert r['state']=='uncertain' and not q.tasks and s.board()['spent']==2
    assert s.act('sync',a['id'],1)['state']=='uncertain' and len(q.posts)==1
    q.fault=''
    assert s.act('retry',a['id'],1)['state']=='queued'
    assert q.posts[0]==q.posts[1] and s.board()['spent']==2
    q.fault='after'
    second=s.act('claim',b['id'],0)
    assert second['state']=='uncertain' and len(q.tasks)==2
    assert SECRET not in json.dumps(s.board(job_id=b['id']))
    q.fault=''
    q.tasks['task-2']['status']='completed'
    fixed=s.act('sync',b['id'],1)
    assert fixed['state']=='completed' and len(q.posts)==3 and s.board()['spent']==4
    assert s.act('claim',b['id'],0)==fixed


def test_process_restart_and_lost_receipt(client):
    s,q=setup(client)
    a,=approve(s)
    q.fault='crash'
    with pytest.raises(SystemExit):
        s.act('claim',a['id'],0)
    assert len(q.posts)==1 and s.board()['active']==1
    with s.core.engine.begin() as conn:
        row=conn.execute(select(dj.J)).mappings().one()
        assert json.loads(row.payload)==q.posts[0][1] and row.operation==q.posts[0][0]
        conn.execute(update(dj.J).values(until='2001-01-01'))
    s=dj.Dispatcher(s.core,s.config,lambda _:q)
    q.fault=''
    r=s.act('sync',a['id'],1)
    assert r['state']=='queued' and r['remote']=='task-1'
    assert len(q.posts)==1 and r['attempt']==1 and s.board()['spent']==2


@pytest.mark.parametrize('status',['failed','interrupted'])
def test_new_attempt_rechecks_and_limits(client,status):
    s,q=setup(client)
    a,=approve(s)
    first=s.act('claim',a['id'],0)
    q.tasks[first['remote']]['status']=status
    assert s.act('sync',a['id'],1)['state']==status
    with ThreadPoolExecutor(4) as pool:
        copies=list(pool.map(lambda _:s.act('retry',a['id'],1),range(4)))
    assert all(r['attempt']==2 for r in copies) and s.board()['spent']==4
    assert len(q.posts)==2 and len({k for k,p in q.posts})==2
    with pytest.raises(ValueError):
        s.act('cancel',a['id'],1)
    q.tasks['task-2']['status']='failed'
    assert s.act('sync',a['id'],2)['state']=='failed'
    with pytest.raises(ValueError,match='尝试上限'):
        s.act('retry',a['id'],2)
    assert not q.cancels


def test_cancel_before_claim_and_in_flight(client):
    s,q=setup(client)
    a,b=approve(s,2)
    assert s.act('cancel',a['id'],0)['state']=='canceled'
    with pytest.raises(ValueError):
        s.act('claim',a['id'],0)
    assert not q.posts and s.board()['spent']==0
    q.fault='hold'
    with ThreadPoolExecutor(2) as pool:
        pending=pool.submit(s.act,'claim',b['id'],0)
        assert q.started.wait(4)
        assert s.act('cancel',b['id'],1)['stop']
        q.release.set()
        assert pending.result()['state']=='canceled'
    assert len(q.cancels)==1 and s.board()['spent']==2
    assert s.act('cancel',b['id'],1)['state']=='canceled' and len(q.cancels)==1


def test_no_resubmit_to_cancel_unknown_and_race(client):
    s,q=setup(client)
    a,b=approve(s,2)
    q.fault='before'
    assert s.act('claim',a['id'],0)['state']=='uncertain'
    r=s.act('cancel',a['id'],1)
    assert r['stop'] and r['state']=='uncertain' and len(q.posts)==1
    with pytest.raises(ValueError):
        s.act('retry',a['id'],1)
    q.fault='race'
    s.act('claim',b['id'],0)
    assert s.act('cancel',b['id'],1)['state']=='completed'
    assert len(q.posts)==2


def test_stale_selection_withdrawal_and_new_revision_budget(client):
    s,q=setup(client,POINTS='3')
    initial=s.board()
    with pytest.raises(ValueError):
        s.approve(initial['day'],1,initial['token'],initial['binding'],[initial['choices'][0]['key'],'a'*64])
    assert not s.board()['approved']
    a,b=approve(s,2)
    s.act('claim',a['id'],0)
    q.tasks['task-1']['status']='completed'
    s.act('sync',a['id'],1)
    assert post(client,get(client,budget=6)).status_code==303
    with pytest.raises(ValueError):
        s.act('claim',b['id'],0)
    next_one,=approve(s)
    with pytest.raises(ValueError,match='剩余'):
        s.act('claim',next_one['id'],0)
    assert len(q.posts)==1
    assert post(client,get(client),action='clear').status_code==303
    assert s.board()['spent']==2 and not s.board()['revision']
    with pytest.raises(ValueError):
        s.act('claim',next_one['id'],0)


def test_late_goal_edit_and_rollover(client,monkeypatch):
    s,q=setup(client)
    a,b=approve(s,2)
    s.act('claim',a['id'],0)
    save(s.core,FOCUS)
    with pytest.raises(ValueError,match='候选'):
        s.act('claim',b['id'],0)
    tomorrow=goals.local_day()+timedelta(days=1)
    monkeypatch.setattr(goals,'local_day',lambda:tomorrow)
    with pytest.raises(ValueError,match='当日'):
        s.act('claim',b['id'],0)
    assert s.board()['active']==1 and s.board()['spent']==0
    assert s.act('cancel',a['id'],1)['state']=='canceled'


def test_wrong_binding_in_progress_and_foreign_receipt(client):
    s,q=setup(client)
    a,b=approve(s,2)
    rotated=dj.Dispatcher(s.core,config(RUNDESK_TOKEN='new-secret'),lambda _:q)
    with pytest.raises(ValueError,match='绑定'):
        rotated.act('claim',a['id'],0)
    q.demo=False
    assert s.act('claim',a['id'],0)['state']=='uncertain' and not q.posts
    q.demo=True
    q.fault='processing'
    assert s.act('retry',a['id'],1)['state']=='uncertain' and not q.posts
    q.fault='mismatch'
    assert s.act('claim',b['id'],0)['state']=='uncertain'
    assert s.act('cancel',b['id'],1)['state']=='uncertain' and not q.cancels


def test_approval_and_auth_mcp_with_demo(tmp_path):
    factory=runpy.run_path(str(Path(__file__).resolve().parents[1]/'tools/wiki_inbox_preview.py'))['dispatch_demo']
    cfg=config(MODE='sandbox')
    with TestClient(factory(tmp_path,cfg)) as c:
        s=c.app.state.wiki_dispatch
        q=Queue()
        s.client_factory=lambda _:q
        assert rpc(c,token=SECRET).status_code==401
        assert rpc(c,headers={'Origin':'https://example.org'}).status_code==403
        tools=rpc(c).json()['result']['tools']
        assert len(tools)==5 and not any('approve' in t['name'] for t in tools)
        assert rpc(c,'list').json()['result']['structuredContent']['items']==[]
        info=s.board()
        fields=dict(day=info['day'],token=info['token'],revision=info['revision'],binding=info['binding'],
                    keys=[t['key'] for t in info['choices'][:2]])
        assert c.post(ROOT+'/approve',data=fields,headers={'Origin':'https://example.org'}).status_code==403
        for _ in range(2):
            assert c.post(ROOT+'/approve',data=fields,follow_redirects=False).status_code==303
        assert len(s.board()['approved'])==2 and not q.calls
        listed=rpc(c,'list').json()['result']['structuredContent']
        assert [x['position'] for x in listed['items']]==[1,2]
        t=listed['items'][0]['id']
        assert rpc(c,'claim',dict(task_id=t,cost=0)).json()['result']['isError']
        assert rpc(c,'claim',dict(task_id=t)).json()['result']['structuredContent']['state']=='queued'
        assert rpc(c,'cancel',dict(task_id=t,attempt=1)).json()['result']['structuredContent']['state']=='canceled'
        html=c.get(ROOT+'?job='+t).text
        assert 'RunDesk 任务' in html and SECRET not in html and CTRL not in html


def test_live_requires_separate_approval_and_non_demo(tmp_path,monkeypatch):
    for k,v in dict(MODE='live',APPROVAL=OP,TOKEN=CTRL,URL='http://127.0.0.1:38001',RUNDESK_TOKEN=SECRET,
                    WORKSPACE='workspace',INSTANCE='default').items():
        monkeypatch.setenv(rd.PREFIX+k,v)
    app=create_app(db_url='sqlite:///'+str(tmp_path/'db'),storage_root=str(tmp_path))
    c=TestClient(app)
    try:
        app.state.wiki_inbox.scan()
        s=app.state.wiki_dispatch
        _,q=setup(c)
        s.client_factory=lambda _:q
        info=s.board()
        fields=dict(day=info['day'],token=info['token'],revision=info['revision'],binding=info['binding'],
                    keys=info['choices'][0]['key'])
        assert c.post(ROOT+'/approve',data=fields).status_code==403
        assert c.post(ROOT+'/approve',data=dict(fields,operator=CTRL)).status_code==403
        assert c.post(ROOT+'/approve',data=dict(fields,operator=OP)).status_code==200
        assert rpc(c,token=OP).status_code==401
        task=s.listing()['items'][0]
        assert s.act('claim',task['id'],0)['state']=='uncertain' and not q.posts
        q.demo=False
        assert s.act('retry',task['id'],1)['state']=='queued'
        assert 'data-area="wiki" aria-current="true"' in c.get(ROOT).text
        assert SECRET not in json.dumps(q.posts) and CTRL not in json.dumps(q.posts)
    finally:
        c.close()
        app.state.engine.dispose()


def test_cross_worker_limits_and_atomic_claim(policy_database,tmp_path,monkeypatch):
    from contextlib import nullcontext
    # Exercise the actual database locks, without relying on process-local serialization.
    monkeypatch.setattr(dj,'LOCK',nullcontext())
    app=create_app(db_url=policy_database,storage_root=str(tmp_path))
    c=TestClient(app)
    try:
        app.state.wiki_inbox.scan()
        s,q=setup(c,CONCURRENCY='1',POINTS='3')
        a,b=approve(s,2)
        with ThreadPoolExecutor(max_workers=5) as pool:
            jobs=list(pool.map(lambda _:s.act('claim',a['id'],0),range(5)))
        assert len(q.posts)==1 and all(j['attempt']==1 for j in jobs)
        with pytest.raises(ValueError,match='剩余'):
            s.act('claim',b['id'],0)
        s.config.limit=8
        with pytest.raises(ValueError,match='并发'):
            s.act('claim',b['id'],0)
        assert s.act('cancel',a['id'],1)['state']=='canceled'
        assert s.act('claim',b['id'],0)['state']=='queued'
        with s.core.engine.connect() as conn:
            assert conn.scalar(select(func.sum(dj.J.c.cost*dj.J.c.attempt)))==4
        assert s.board()['active']==1
        assert jb.preview(s.core)['matches']
    finally:
        c.close()
        app.state.engine.dispose()



def test_status_polls_do_not_fill_audit_log(client):
    s,q=setup(client)
    a,=approve(s)
    r=s.act('claim',a['id'],0)
    assert r['state']=='queued'
    for _ in range(5):
        s.act('sync',a['id'],1)
    logs=s.board(job_id=a['id'])['logs']
    assert [t['state'] for t in logs]==['queued','sending','ready']
    assert s.board()['spent']==2


def test_non_authorized_operator_cannot_change_existing_job(tmp_path,monkeypatch):
    cfg=config(MODE='live')
    with pytest.raises(PermissionError):
        cfg.authorize(CTRL)
    with pytest.raises(PermissionError):
        cfg.authorize('')
    cfg.authorize(OP)
    assert cfg.mode=='live'


def test_retry_cannot_spend_over_daily_limit(client):
    s,q=setup(client,POINTS='3')
    a,=approve(s)
    r=s.act('claim',a['id'],0)
    q.tasks[r['remote']]['status']='failed'
    assert s.act('sync',a['id'],1)['state']=='failed'
    with pytest.raises(ValueError,match='剩余 1 点'):
        s.act('retry',a['id'],1)
    assert len(q.posts)==1 and s.board()['spent']==2


def test_repeated_approval_and_replaced_plan_do_not_restart_same_question(client):
    s,q=setup(client)
    b=s.board()
    key=b['choices'][0]['key']
    a,=approve(s)
    s.act('claim',a['id'],0)
    s.act('cancel',a['id'],1)
    assert post(client,get(client,budget=9)).status_code==303
    v=s.board()
    with pytest.raises(ValueError,match='当天已派发'):
        s.approve(v['day'],v['revision'],v['token'],v['binding'],[key])
    assert len(q.posts)==1 and v['spent']==2

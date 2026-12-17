"""v1.9: agent results are suggestions. Only reviewed evidence changes coverage."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import json
from pathlib import Path
import runpy

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select,func

from test_postgres_integration import postgres_url
from test_trade_policy import policy_database
from test_wiki_dispatch import setup,approve,config,CTRL,OP,SECRET
from test_wiki93 import client
from news2douyin.server.app import create_app
from news2douyin.server import wiki_feedback as fb, wiki_feedback_review as review
from news2douyin.server import wiki_feedback_remote as remote, wiki_budget as budget
from news2douyin.server import wiki_claims as claims, wiki_dispatch as jobs, wiki_framework as fw
from news2douyin.server import wiki_replay as replay, wiki_planning as planning

SAMPLE=dict(entity='港口甲',qualifier='港口集团A',predicate='冷藏箱数量',scope='2025 年 12 月',
            value='120',kind='fact',quote='冷藏箱共计120个。',reason='年报的设备附注。',
            source='港口年报',position='第 6 页',url='https://example.org/report')


def report(*rows,**kw):
    return remote.Report(summary='演示报告',findings=list(rows),**kw)


def finish(c,**options):
    s,q=setup(c,**options)
    key=approve(s)[0]['id']
    job=s.act('claim',key,0)
    q.tasks[job['remote']].update(status='completed',runId='runA')
    j=s.act('sync',key,1)
    assert j['state']=='completed'
    return s,key,j


def post(s,k,**args):
    d=review.detail(s,k)
    return review.decide(s,k,d['token'],'post','采用经核对的设备附注。',**dict(dict(level=1,selected=[0]),**args))


def active(s,j):
    return next((r for r in budget.preview(s.core)['rows'] if r['key']==j['item']),None)


def test_return_post_replay_and_withdraw(client):
    s,k,j=finish(client)
    before=replay.report(s.core)
    original=budget.preview(s.core)
    row=fb.receive(s,k,1,report(SAMPLE))
    assert fb.receive(s,k,1,report(SAMPLE))==row
    with pytest.raises(ValueError):
        fb.receive(s,k,1,report(dict(SAMPLE,value='111')))
    assert s.core.research_index.read().docs=={}
    assert budget.preview(s.core)['token']==original['token']
    token=review.detail(s,k)['token']
    r=post(s,k)
    assert r['review_id'] and r['version']
    assert active(s,j) is None
    d=review.detail(s,k)
    assert d['status']['confirmed']==1 and d['latest']==r['review_id']
    assert d['items'][0]['same']
    check=client.get('/wiki/claims/group/'+d['items'][0]['existing'])
    assert check.status_code==200 and SAMPLE['quote'] in check.text
    assert client.get('/wiki/version/'+str(r['version'])).status_code==200
    assert replay.report(s.core)==before
    with pytest.raises(ValueError):
        review.decide(s,k,token,'post','重复提交',level=1,selected=[0])
    fb.cost(s,k,1,'USD','0.000001','order-1')
    review.decide(s,k,d['token'],'withdraw','更正来源')
    assert review.detail(s,k)['status']['confirmed']==0 and 'review' in active(s,j)['triggers']
    assert fb.queue(s)['costs']=={'USD':{'total':'0.000001','count':1}}
    assert not s.core.research_index.read().docs and s.core.version(r['version']).body
    assert replay.report(s.core)==before


def test_conflicting_reports_and_ack(client):
    s,k,j=finish(client)
    fb.receive(s,k,1,report(SAMPLE,dict(SAMPLE,value='125',quote='共125个')))
    assert review.detail(s,k)['conflict']
    for kw in (dict(),dict(selected=[1,0],ack=True),dict(selected=[-1]),dict(selected=[2]),dict(level=4)):
        with pytest.raises(ValueError):
            post(s,k,**kw)
    post(s,k,selected=[1],ack=True)
    d=review.detail(s,k)
    assert d['items'][1]['same'] and not d['items'][0]['same']
    assert '共125个' in s.core.version(d['f'].version).body and SAMPLE['quote'] not in s.core.version(d['f'].version).body


def test_conflict_with_previous_ledger_and_review_race(client):
    s,k,j=finish(client)
    fb.receive(s,k,1,report(SAMPLE))
    old=review.detail(s,k)
    data=old['data']
    with s.core.engine.begin() as conn:
        q=review.ensure_question(conn,old)
    s.core.manual('旧版.md','# 年度资料\n去年有118个','')
    claims.submit(s.core,q.id,q.version,[dict(SAMPLE,quote='去年有118个',version=s.core.head('旧版.md').id,value='118')])
    d=review.detail(s,k)
    assert d['conflict'] and d['items'][0]['old']==[('fact','118')]
    with pytest.raises(ValueError,match='刷新'):
        review.decide(s,k,old['token'],'post','旧表单冲突',level=1,selected=[0],ack=True)
    with pytest.raises(ValueError,match='分歧'):
        post(s,k)
    post(s,k,ack=True)
    assert review.detail(s,k)['status']['confirmed']==1


def test_keep_followup_after_target_met_then_close(client):
    s,k,j=finish(client)
    fb.receive(s,k,1,report(SAMPLE))
    post(s,k,notice='核对租赁箱')
    r=active(s,j)
    assert r['level']==1 and 'review' in r['triggers'] and '核对租赁箱' in r['reasons'][0]
    assert k in r['href']
    review.decide(s,k,review.detail(s,k)['token'],'close','租赁口径已经核对')
    assert active(s,j) is None and review.detail(s,k)['status']['confirmed']==1


def test_incomplete_report_is_not_coverage(client):
    s,k,j=finish(client)
    fb.receive(s,k,1,remote.decode('尚未找到可引用的证据'))
    with pytest.raises(ValueError):
        post(s,k)
    d=review.detail(s,k)
    review.decide(s,k,d['token'],'gap','证据不足',notice='请查原始财报')
    t=active(s,j)
    assert t['level']==0 and any('原始财报' in x for x in t['reasons'])
    assert not s.core.research_index.read().docs
    review.decide(s,k,review.detail(s,k)['token'],'close','另有研究处理')
    assert active(s,j)['triggers']==['gap']


def test_local_source_changes_invalidate_live_depth(client):
    s,k,j=finish(client)
    s.core.manual('年报.md','# 年报\n两次重复\n两次重复\n','')
    src=s.core.head('年报.md')
    raw=dict(SAMPLE,version=src.id,quote='两次重复',source='',url='',position='')
    with pytest.raises(ValueError,match='多次'):
        fb.receive(s,k,1,report(raw))
    raw.update(start=src.body.index('两次重复'))
    fb.receive(s,k,1,report(raw))
    post(s,k)
    d=review.detail(s,k)
    assert d['status']['confirmed']==1
    assert '核对原始版本' in client.get('/wiki/claims/group/'+d['items'][0]['existing']).text
    s.core.manual('年报.md','# 年报\n修订数字',src.digest)
    assert review.detail(s,k)['status']['coverage']=='stale' and active(s,j)['level']==0


def test_local_quote_must_be_current_at_adoption(client):
    s,k,j=finish(client)
    s.core.manual('台账.md','正文','')
    src=s.core.head('台账.md')
    raw=dict(SAMPLE,version=src.id,quote='正文',source='',url='',position='')
    fb.receive(s,k,1,report(raw))
    s.core.manual('台账.md','更改',src.digest)
    with pytest.raises(ValueError):
        post(s,k)
    assert review.detail(s,k)['items'][0]['issue']


def test_modified_card_cannot_be_removed(client):
    s,k,j=finish(client)
    fb.receive(s,k,1,report(SAMPLE))
    p=post(s,k)
    src=s.core.version(p['version'])
    s.core.manual(src.path,'后续人工修改',src.digest)
    with pytest.raises(ValueError):
        review.decide(s,k,review.detail(s,k)['token'],'withdraw','后续版本需保护')
    assert s.core.head(src.path).body=='后续人工修改'


def test_database_failure_compensates_files(client,monkeypatch):
    s,k,j=finish(client)
    fb.receive(s,k,1,report(SAMPLE))
    def fail(*a,**kw):
        raise RuntimeError('模拟失败')
    monkeypatch.setattr(fw,'write_review',fail)
    with pytest.raises(RuntimeError):
        post(s,k)
    assert not list(s.core.root.rglob('*.md'))
    assert review.detail(s,k)['f'].state=='pending'
    assert active(s,j)['question_id']==0


def test_billing_for_each_attempt_and_rejected_duplicates(client):
    s,q=setup(client)
    k=approve(s)[0]['id']
    with pytest.raises(ValueError):
        fb.cost(s,k,1,'CNY','1','foo')
    job=s.act('claim',k,0)
    q.tasks[job['remote']]['status']='failed'
    assert s.act('sync',k,1)['state']=='failed'
    with pytest.raises(ValueError):
        fb.receive(s,k,1,report(SAMPLE))
    second=s.act('retry',k,1)
    q.tasks[second['remote']]['status']='completed'
    s.act('sync',k,2)
    assert not fb.cost(s,k,1,'USD','0','acct-0')['duplicate']
    assert fb.cost(s,k,1,'USD','0.00','acct-0')['duplicate']
    for value,receipt in (('1.10','acct-0'),('-1','x'),('1e3','x'),('NaN','x'),('0.0000001','x')):
        with pytest.raises(ValueError):
            fb.cost(s,k,2,'CNY',value,receipt)
    fb.cost(s,k,2,'CNY','1.200001','acct-1')
    with pytest.raises(ValueError):
        fb.cost(s,k,2,'CNY','1.30','acct-2')
    assert fb.queue(s)['costs']==dict(CNY=dict(count=1,total='1.200001'),USD=dict(count=1,total='0'))
    assert len(review.detail(s,k)['bills'])==2 and fb.queue(s)['missing']==0
    assert s.board()['spent']==4


@pytest.mark.parametrize('bad',[dict(url='javascript:alert(0)'),dict(url='https://user@invalid.test'),
    dict(reason=''),dict(scope='  '),dict(quote=''),dict(kind='certain'),dict(version=1),dict(actor='人工')])
def test_bad_finding(bad):
    with pytest.raises(ValidationError):
        report(dict(SAMPLE,**bad))


def test_precise_run_boundaries_and_last_message():
    j=dict(session='sid',run='r1',remote='job',mode='sandbox',payload=json.dumps(
        dict(source={},workspaceId='w',instanceId='i')))
    class Client:
        other=False
        def request(self,method,path,params=None):
            if path=='/meta':
                return dict(apiVersions=['v1'],capabilities=['api-v1','idempotency','configuration-summary'],demo=True)
            if path=='/tasks/job':
                return dict(id='job',sessionId='sid',runId='r1',status='completed',spec=json.loads(j['payload']))
            def ev(i,name,direction='internal',**kw):
                return dict(id=i,sessionId='sid',direction=direction,method=name,data=kw)
            def reply(i,t):
                return ev(i,'item/completed','in',params=dict(turnId='t',item=dict(type='agentMessage',text=t)))
            if not params['after']:
                return [ev(1,'run/input',runId='r0',taskId='other'),reply(2,'ignore'),
                        ev(3,'run/input',runId='r1',taskId='other' if self.other else 'job'),reply(4,'草稿')]
            assert params['after']==4
            return [reply(5,report(SAMPLE).model_dump_json()),
                ev(6,'turn/completed','in',params=dict(turn=dict(id='t',status='completed'))),
                ev(7,'run/state',runId='r1',status='completed'),reply(8,'after')]
    client=Client()
    result,info=remote.read_run(client,j)
    assert result==report(SAMPLE) and info['event']==5
    client.other=True
    with pytest.raises(ValueError):
        remote.read_run(client,j)


def test_web_and_mcp(tmp_path):
    demo=runpy.run_path(str(Path(__file__).resolve().parents[1]/'tools/wiki_inbox_preview.py'))['feedback_demo']
    a=demo(tmp_path)
    s=a.state.wiki_dispatch
    def rpc(name='',token=None,**params):
        return c.post(fb.MCP,json=dict(jsonrpc='2.0',id=7,method='tools/list' if not name else 'tools/call',
            params=dict(name='wiki_feedback_'+name,arguments=params) if name else {}),
            headers={'authorization':'Bearer '+(token or s.config.controller),'mcp-protocol-version':'2025-11-25'})
    with TestClient(a) as c:
        assert rpc(token='wrong').status_code==401
        assert len(rpc().json()['result']['tools'])==4
        row,=rpc('list',state='missing').json()['result']['structuredContent']['items']
        key=row['task_id']
        path=row['url']
        assert c.get(fb.ROOT).status_code==200 and c.get(path).status_code==200
        args=dict(task_id=key,attempt=1,report=report(SAMPLE).model_dump())
        assert rpc('submit',**args,level=1).json()['result']['isError']
        assert not rpc('submit',**args).json()['result']['isError']
        d=review.detail(s,key)
        assert not d['f'].version
        data=dict(action='post',token=d['token'],level=1,selected=0,note='依据充分')
        assert c.post(path,data=data,headers={'origin':'https://other.invalid'}).status_code==403
        a.state.wiki_feedback_sandbox=False
        assert c.post(path,data=data).status_code==403
        a.state.wiki_feedback_sandbox=True
        assert c.post(path,data=data,follow_redirects=False).status_code==303
        assert '过账 #' in c.get(path).text
        assert c.post(path,data=data).status_code==409


def test_concurrent_idempotency_and_withdrawal(policy_database,tmp_path,monkeypatch):
    monkeypatch.setattr(jobs,'LOCK',nullcontext())
    app=create_app(db_url=policy_database,storage_root=str(tmp_path))
    c=TestClient(app)
    try:
        app.state.wiki_inbox.scan()
        s,k,j=finish(c)
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows=list(pool.map(lambda _:fb.receive(s,k,1,report(SAMPLE)),range(4)))
            costs=list(pool.map(lambda _:fb.cost(s,k,1,'USD','0.25','a-1'),range(4)))
        assert len(set(r['operation'] for r in rows))==1
        assert sum(not row['duplicate'] for row in costs)==1
        t=review.detail(s,k)['token']
        p=post(s,k)
        assert p['review_id'] and review.detail(s,k)['status']['confirmed']==1
        with s.core.engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(fb.F))==1
        review.decide(s,k,review.detail(s,k)['token'],'withdraw','撤回')
        assert active(s,j)['level']==0 and fb.queue(s)['missing']==0
    finally:
        c.close()
        app.state.engine.dispose()


def test_real_mode_page_rights_and_revision_no_remote_calls(tmp_path,monkeypatch):
    cfg=dict(MODE='live',APPROVAL=OP,TOKEN=CTRL,URL='http://127.0.0.1:38001',RUNDESK_TOKEN=SECRET,
             WORKSPACE='workspace',INSTANCE='default')
    for k,v in cfg.items():
        monkeypatch.setenv(remote.rd.PREFIX+k,v)
    app=create_app(db_url='sqlite:///'+str(tmp_path/'db'),storage_root=str(tmp_path))
    c=TestClient(app)
    try:
        app.state.wiki_inbox.scan()
        s=app.state.wiki_dispatch
        _,q=setup(c)
        s.client_factory=lambda _:q
        q.demo=False
        key=approve(s)[0]['id']
        task=s.act('claim',key,0)
        q.tasks[task['remote']]['status']='completed'
        s.act('sync',key,1)
        path=fb.ROOT+'/'+key
        first=report(unresolved='没有依据')
        params=dict(action='submit',attempt=1,report=first.model_dump_json())
        assert c.post(path,data=dict(params,operator=CTRL)).status_code==403
        assert c.post(path,data=dict(params,operator=OP)).status_code==200
        d=review.detail(s,key)
        assert not d['items']
        amend=dict(action='amend',token=d['f'].fingerprint,operator=OP,note='补充公告内容',report=report(SAMPLE).model_dump_json())
        assert c.post(path,data=amend).status_code==200
        assert c.post(path,data=amend).status_code==409
        d=review.detail(s,key)
        assert d['audit'][0]['before']['report']['unresolved']=='没有依据'
        params=dict(action='post',token=d['token'],level=1,note='已核对',selected=0)
        assert c.post(path,data=dict(params,operator=CTRL)).status_code==403
        assert c.post(path,data=dict(params,operator=OP)).status_code==200
        assert '研究成果' in c.get(fb.ROOT).text and SECRET not in c.get(path).text
        assert '查看研究任务' in c.get('/wiki/version/'+str(review.detail(s,key)['f'].version)).text
    finally:
        c.close()
        app.state.engine.dispose()


def test_open_list_includes_partial_acceptance_and_closing(client):
    s,k,j=finish(client)
    fb.receive(s,k,1,report(SAMPLE))
    post(s,k,notice='继续核实')
    assert fb.queue(s)['total']==1 and fb.queue(s,state='open')['total']==1
    assert fb.queue(s,state='posted')['total']==1
    review.decide(s,k,review.detail(s,k)['token'],'close','补查完毕')
    assert fb.queue(s,state='open')['items']==[] and fb.queue(s)['total']==1


def test_new_conflict_after_post_reopens_confirmed_question(client):
    s,k,j=finish(client)
    fb.receive(s,k,1,report(SAMPLE))
    post(s,k)
    q=review.detail(s,k)['q']
    s.core.manual('追加.md','年报附注已修订为115个。','')
    claims.submit(s.core,q.id,q.version,[dict(SAMPLE,value='115',version=s.core.head('追加.md').id,quote='修订为115个')])
    assert 'conflict' in active(s,j)['triggers']
    assert review.detail(s,k)['status']['confirmed']==0


def test_unbound_preexisting_question_is_attached_explicitly(client):
    s,k,j=finish(client)
    fb.receive(s,k,1,report(SAMPLE))
    fields=fw.planning.validate(j['subject'],j['domain'],j['title'],'工业体系',target=1)
    fields.pop('identity')
    qid=fw.planning.save(s.core,fields)
    with pytest.raises(ValueError):
        post(s,k)
    p=post(s,k,ack=True)
    assert p['question_id']==qid and active(s,j) is None


def test_followup_next_day_retains_original_replay(client,monkeypatch):
    from datetime import timedelta
    s,k,j=finish(client)
    day=budget.goals.local_day()
    previous=replay.report(s.core,start=day.isoformat(),end=day.isoformat())
    fb.receive(s,k,1,report(SAMPLE))
    post(s,k,notice='继续核实供应商关系')
    tomorrow=day+timedelta(days=1)
    monkeypatch.setattr(budget.goals,'local_day',lambda:tomorrow)
    plan=budget.preview(s.core)
    task,=[r for r in plan['rows'] if r['key']==j['item']]
    assert 'review' in task['triggers'] and '供应商关系' in task['reasons'][0]
    assert task['level']==1 and task['waits']==0
    assert replay.report(s.core,start=day.isoformat(),end=day.isoformat())==previous


def test_repeated_bills_do_not_cross_modes_or_jobs(client):
    s,q=setup(client)
    a,b=approve(s,2)
    for job in (a,b):
        s.act('claim',job['id'],0)
        s.act('cancel',job['id'],1)
    fb.cost(s,a['id'],1,'CNY','1.25','detail-001')
    with pytest.raises(ValueError):
        fb.cost(s,b['id'],1,'CNY','1.25','detail-001')
    other=jobs.Dispatcher(s.core,config(MODE='live'),lambda _:q)
    assert fb.queue(other)['total']==0 and fb.queue(other)['costs']=={}
    with pytest.raises(KeyError):
        review.detail(other,a['id'])
    assert fb.queue(s)['missing']==1

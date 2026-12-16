"""v1.6. Shared daily allocation, legacy isolation, and saved-round fairness."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
import random
import runpy

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func
from test_wiki93 import client
from test_wiki_goals import save, GROUP, FOCUS
from test_wiki_events import trade, edition, TRADE
from test_wiki_tasks import trial, persist
from test_postgres_integration import postgres_url
from test_trade_policy import policy_database
from news2douyin.server.app import create_app
from news2douyin.server import wiki_budget as jb, wiki_budget_rules as rules, wiki_goals as goals
from news2douyin.server import wiki_planning as pl, wiki_framework as fw

ROOT = jb.ROOT
API = '/api'+ROOT


def get(c,**options):
    r=c.get(API,params=options)
    assert r.status_code==200 and 'no-store' in r.headers['cache-control']
    assert 'pending' not in r.json()
    return r.json()


def post(c,r,headers=None,**change):
    fields=dict(r['params'],token=r['token'],revision=r['revision'])
    return c.post(ROOT+'/save',data=dict(fields,**change),headers=headers,follow_redirects=False)


@pytest.mark.parametrize('case,active,event,left,fixed',[
    ('hot',12,8,0,20),('quiet',19,0,1,12),('sparse',4,12,4,12)])
def test_budget_demos(tmp_path,case,active,event,left,fixed):
    factory=runpy.run_path(str(Path(__file__).resolve().parents[1]/'tools/wiki_inbox_preview.py'))['budget_demo']
    with TestClient(factory(tmp_path,case)) as c:
        r=get(c)
        s=r['stats']
        assert (s['research']['used'],s['event']['used'],s['remaining'])==(active,event,left)
        assert s['feasible']==min(active,8)
        assert get(c,borrow=0)['stats']['used']==fixed
        assert r['previous'] and r['history']==[r['previous']] and s['compensated']
        assert s['dual']==(12 if event else 0)
        assert s['dual_selected']==s['event']['selected']
        assert s['count']==len(set(t['key'] for t in r['rows']))
        assert not get(c,aging=0)['stats']['compensated']
        if case=='hot':
            assert len(r['domains'])==2 and len(r['subjects'])==6
            assert c.get(ROOT,params=dict(tab='all')).text.count('article class="entry ')==20
            assert c.get(ROOT,params=dict(tab='all',start=20)).text.count('article class="entry ')==4
            scoped=c.get(ROOT,params=dict(tab='dual',subject='甲国',domain=TRADE,lane='event')).text
            assert scoped.count('article class="entry event"')==2 and r['token'] in scoped
            assert get(c)==r
        assert post(c,r).status_code==303
        assert get(c)['matches']
        snap=c.get(API+'/saved',params=dict(day=r['day'])).json()
        assert snap['items']==[t for t in r['rows'] if t['order']]
        assert snap['stats']==s and snap['revision']==1 and snap['token']==r['token']


def test_empty_bounds_stale_and_cross_site(client):
    c=client
    assert c.get(ROOT).status_code==200
    assert post(c,get(c)).status_code==422
    for args in [dict(budget=0),dict(budget=10001),dict(share=61),dict(cap=39),
                 dict(reserve=61),dict(aging=2),dict(borrow=-1)]:
        assert c.get(API,params=args).status_code==422
    assert c.get(API+'/saved?day=2026-02-31').status_code==422
    assert c.get(API+'/saved?day=2000-01-01').status_code==404
    assert c.get(ROOT+'?tab=other').status_code==422
    assert c.get(ROOT+'?lane=x').status_code==422
    core=c.app.state.wiki_core
    save(core,GROUP)
    r=get(c)
    assert post(c,r,headers={'origin':'https://example.net'}).status_code==403
    assert post(c,r,action='dispatch').status_code==422
    assert post(c,r,cap=0).status_code==422
    assert post(c,r,budget=5).status_code==409
    save(core,FOCUS)
    assert post(c,r).status_code==409
    assert not get(c)['saved'] and not pl.preview(core)['count']


def test_wait_only_accrues_on_final_saved_round(client,monkeypatch):
    core=client.app.state.wiki_core
    save(core,GROUP)
    day=goals.local_day()
    monkeypatch.setattr(goals,'local_day',lambda:day)
    a=get(client,budget=2,share=0)
    assert a['stats']['pending']==1 and len(a['rows'])==2
    assert post(client,a).status_code==303
    assert post(client,a).status_code==303
    assert get(client)['revision']==1
    other=get(client,budget=4)
    assert post(client,other).status_code==303
    assert post(client,a).status_code==409
    assert post(client,get(client,budget=2)).status_code==303
    last=get(client)
    assert last['revision']==3 and not last['stats']['compensated']
    day+=timedelta(days=4)
    assert post(client,last).status_code==409
    b=get(client)
    assert b==get(client) and b['params']==a['params'] and b['previous']==a['day']
    assert b['rows'][0]['key']==a['rows'][1]['key'] and b['rows'][0]['bonus']==1
    assert get(client,aging=0)['rows'][0]['key']==a['rows'][0]['key']
    assert post(client,b).status_code==303
    current=get(client)
    assert current['matches'] and current['rows']==b['rows']
    assert post(client,current,action='clear').status_code==303
    assert post(client,b).status_code==409
    assert not get(client)['saved']
    assert client.get(API+'/saved',params=dict(day=b['day'])).status_code==404
    day+=timedelta(days=1)
    assert get(client)['rows']==b['rows'] and get(client)['history']==[a['day']]
    assert post(client,get(client)).status_code==303
    day+=timedelta(days=1)
    assert get(client)['rows'][0]['key']==a['rows'][0]['key']
    assert get(client)['rows'][1]['waits']==0


@pytest.mark.parametrize('state',['paused','waiting','done'])
def test_blocked_never_charged_or_promoted(client,state):
    core=client.app.state.wiki_core
    trade(core)
    edition(core,goals.local_day(),count=5)
    before=get(client)
    row,=[t for t in before['rows'] if t['dual']]
    pl.transition(core,row['question_id'],1,state,pl.evidence_key([]))
    assert post(client,before).status_code==409
    r=get(client)
    t=next(t for t in r['rows'] if t['key']==row['key'])
    assert t['status']=='blocked' and not t['order'] and not t['waits']
    assert r['stats']['blocked']==1 and not r['stats']['event']['used']


def test_global_plan_and_concurrent_save(policy_database,tmp_path):
    app=create_app(db_url=policy_database,storage_root=str(tmp_path))
    c=TestClient(app)
    core=app.state.wiki_core
    try:
        app.state.wiki_inbox.scan()
        trade(core)
        save(core,GROUP)
        old=trial(c,domain=TRADE)
        assert persist(c,old,'breadth').status_code==303
        no_event=get(c)
        edition(core,goals.local_day(),count=5)
        assert post(c,no_event).status_code==409
        existing=trial(c,domain=TRADE)
        r=get(c)
        assert r['stats']['dual']==1 and r['stats']['dual_selected']==1
        assert set(r['domains'])=={GROUP['domain'],TRADE}
        assert sum(t['cost'] for t in r['rows'] if t['order'])==r['stats']['used']
        assert c.get(ROOT).status_code==200
        with ThreadPoolExecutor(max_workers=4) as pool:
            result=list(pool.map(lambda _:jb.commit(core,r['token'],r['revision'],**r['params']),range(4)))
        assert sum(result)==1
        assert get(c)['revision']==1 and get(c)['matches']
        assert trial(c,domain=TRADE)==existing
        assert post(c,get(c),action='clear').status_code==303
        assert trial(c,domain=TRADE)==existing
        with core.engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(jb.D))==1
            assert conn.scalar(select(func.count()).select_from(fw.Q))==6
    finally:
        c.close()
        core.engine.dispose()


def row(i,cost,event=False,**options):
    t=dict(key=str(i),subject='国'+str(i%3),domain='例',cost=cost,question_id=i+1,
           version=1,assessed='',target=1,wake=[],triggers=['gap'],reasons=['待查'],
           priority=3,blocked='',due='',slot_order=i)
    if event:
        t.update(event=dict(channel='daily',reference=i,rank=2),triggers=['event'],reasons=['变化'])
    return dict(t,**options)


def test_dedup_wait_identity_and_limits():
    t=row(0,2)
    alert=row(0,2,True)
    result=rules.allocate([t,alert,alert],budget=5)
    item,=result['rows']
    assert item['dual'] and item['lane']=='event' and result['stats']['used']==2
    assert item['reasons']==['待查','变化']
    credit={'0':[rules.generation(t),9]}
    assert rules.allocate([t,alert],credit)['rows'][0]['bonus']==5
    assert rules.allocate([dict(t,version=2)],credit)['rows'][0]['bonus']==0
    assert rules.allocate([alert],credit)['rows'][0]['bonus']==0
    again=dict(alert,event=dict(alert['event'],reference=123))
    assert not rules.allocate([again],{'0':[rules.generation(alert),2]})['rows'][0]['waits']
    limited=rules.allocate([alert,row(1,7)],budget=3,cap=50)
    assert not limited['pending'] and all(t['status']=='limit' for t in limited['rows'])
    with pytest.raises(ValueError):
        rules.allocate([t,dict(alert,cost=5)])
    with pytest.raises(ValueError):
        rules.allocate([row(0,0)])


def test_whole_task_guarantee_and_equal_rank_turns():
    # A naive 5 first would leave only 1 point, missing the feasible 3+3.
    r=rules.allocate([row(0,5),row(1,3),row(2,3)],budget=6,reserve=100,share=0)
    assert [t['cost'] for t in r['rows'] if t['order']]==[3,3]
    r=rules.allocate([row(i,1,subject='甲' if i<4 else '乙') for i in range(6)],budget=4,share=0)
    assert [t['subject'] for t in r['rows'] if t['order']]==['甲','乙','甲','乙']


def test_random_allocations_against_reachable_sums():
    rng=random.Random(160)
    for _ in range(500):
        total=rng.randint(1,40)
        share=rng.randint(0,100)
        p=dict(budget=total,reserve=rng.randint(0,100-share),share=share,cap=rng.randint(share,100),
               borrow=rng.randint(0,1))
        rows=[row(i,rng.randint(1,12),i%3==2,priority=rng.randint(1,5)) for i in range(rng.randint(0,16))]
        r=rules.allocate(rows,**p)
        s=r['stats']
        sums={0}
        for t in rows:
            if 'event' not in t:
                sums|={v+t['cost'] for v in sums}
        limit=total if p['borrow'] else total-total*share//100
        feasible=min((p['reserve']*total+99)//100,max(v for v in sums if v<=limit))
        assert s['feasible']==feasible<=s['research']['used']<=limit
        assert s['event']['used']<=total*(p['cap'] if p['borrow'] else share)//100
        assert s['used']==s['research']['used']+s['event']['used']<=total
        assert s['remaining']==total-s['used']
        assert s['selected']+s['deferred']==len(rows)
        assert sum(t['borrowed'] for t in r['rows'])==sum(s[k]['borrowed'] for k in rules.LANES)
        assert rules.allocate(list(reversed(rows)),**p)==r


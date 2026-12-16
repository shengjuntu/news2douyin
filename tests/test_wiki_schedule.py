"""Research queue invariants, evidence subscriptions and interaction with batch withdrawal."""
from datetime import datetime, timedelta, timezone
from random import Random

from test_wiki93 import client, submit, deliver
from test_wiki_withdraw import preview as withdrawal
from news2douyin.server import wiki_planning as plan

URL='/wiki/schedule'
API='/api/wiki/schedule'
SAMPLE=dict(subject='甲国',domain='贸易',title='关税怎样执行？',keywords='甲国 关税,贸易署 执行',lane='base')


def first(c):
    return c.get(API).json()['rows'][0]


def state(c,row,action):
    return c.post(f"{URL}/{row['id']}/state",data=dict(version=row['version'],state=action,
                                                     material_key=row['material_key']))


def test_question_crud_states_validation_and_headers(client):
    c=client
    assert '登记研究问题' in c.get(URL).text
    assert c.get(API+'?budget=0').status_code==422
    for bad in [dict(level=3,target=1),dict(cost=-1),dict(lane='none'),dict(keywords=''),
                dict(keywords='甲'),dict(keywords='*?'),dict(title=' ')]:
        assert c.post(URL+'/save',data={**SAMPLE,**bad}).status_code==422
    assert c.post(URL+'/save',data=SAMPLE,headers={'Sec-Fetch-Site':'cross-site'}).status_code==403
    assert c.post(URL+'/save',data=SAMPLE).status_code==200
    assert c.post(URL+'/save',data=dict(SAMPLE,title='关税 怎样执行?')).status_code==422
    row=first(c)
    assert row['matched']==0 and row['next_step']=='定向补查'
    assert state(c,row,'paused').status_code==200
    assert state(c,row,'done').status_code==409
    assert not c.get(API).json()['selected']
    assert state(c,first(c),'done').status_code==200
    assert first(c)['status']=='done'
    assert state(c,first(c),'active').status_code==200
    row=first(c)
    edit=dict(SAMPLE,title='<script>bad()</script>',version=row['version'],key=row['id'],priority=5)
    assert c.post(URL+'/save',data=edit).status_code==200
    assert c.post(URL+'/save',data=edit).status_code==409
    assert '<script>bad()' not in c.get(URL).text
    assert first(c)['priority']==5


def test_wait_ignores_irrelevant_pending_and_uncommitted_then_wakes(client):
    c=client
    box=c.app.state.wiki_inbox
    core=box.core
    core.manual('甲国.md','关税说明','')
    c.post(URL+'/save',data=SAMPLE)
    row=first(c)
    assert row['matched']==1
    core.manual('机构.md','贸易署的执行机构','')
    assert state(c,row,'waiting').status_code==409
    assert state(c,first(c),'waiting').status_code==200
    assert first(c)['status']=='waiting'
    core.manual('其他.md','乙国关税','')
    job=submit(c)
    deliver(job,[dict(path='新文件.md',body='甲国关税',base='',reason='暂缓')])
    box.scan()
    assert first(c)['status']=='waiting'
    (core.root/'其他.md').write_text('甲国关税调整',encoding='utf-8')
    assert first(c)['status']=='waiting'
    box.scan()
    r=first(c)
    assert r['woken'] and r['new_count']==1 and r['evidence'][0]['path']=='其他.md'
    assert c.get(r['evidence'][0]['version_href']).status_code==200
    assert c.get(API).json()['woken']==1
    assert state(c,r,'waiting').status_code==200
    assert not first(c)['woken']
    doc=core.head('其他.md')
    core.manual('其他.md','甲国关税版本更新',doc.digest)
    assert first(c)['woken']
    assert not state(c,first(c),'paused').is_error
    assert first(c)['status']=='paused'


def test_removed_batch_cannot_keep_waking_research(client):
    c=client
    box=c.app.state.wiki_inbox
    core=box.core
    core.manual('原文.md','甲国关税，原文','')
    c.post(URL+'/save',data=SAMPLE)
    state(c,first(c),'waiting')
    job=submit(c)
    deliver(job,[dict(path='新页.md',body='甲国关税政策',base=''),
                 dict(path='原文.md',body='甲国关税新数据',base=core.head('原文.md').digest)])
    box.scan()
    assert first(c)['new_count']==2
    url,data=withdrawal(c,job)
    assert c.post(url,data=data).status_code==200
    row=first(c)
    assert row['matched']==1 and not row['woken'] and row['status']=='waiting'


def test_overflow_pool_scoring_age_and_capacity(client):
    core=client.app.state.wiki_core
    for n,cost in enumerate([8,1,6]):
        plan.save(core,dict(SAMPLE,title='问题'+str(n),cost=cost,level=1,priority=5-n))
    snap=plan.preview(core,10)
    assert snap['used']==9 and snap['selected']==2 and snap['deferred']==1
    assert any(r['reason']=='共用余量' for r in snap['rows'])
    future=plan.preview(core,10,datetime.now(timezone.utc)+timedelta(days=120))
    assert future['rows'][0]['score']==snap['rows'][0]['score']+15
    assert plan.split_budget(20)==dict(base=7,event=6,gap=4,refresh=2,explore=1)
    rng=Random(2)
    for budget in range(1,151):
        sample=[dict(eligible=i%2==0,score=rng.randrange(101),lane=rng.choice(list(plan.LANES)),updated='',
                     cost=rng.randint(1,30),id=i,order=0) for i in range(100)]
        usage=plan.allocate(sample,budget)
        assert sum(u['quota'] for u in usage)==budget
        assert sum(u['used'] for u in usage)==sum(r['cost'] for r in sample if r['order'])<=budget
        assert all(r['eligible'] for r in sample if r['order'])


def test_reserved_shares_and_deterministic_rerun(client):
    core=client.app.state.wiki_core
    for lane in plan.LANES:
        for i in range(12):
            plan.save(core,dict(SAMPLE,title=f'{lane}-{i}',lane=lane,priority=5 if lane=='event' else 1,cost=1))
    first_plan=plan.preview(core)
    assert all(l['used']==l['quota'] for l in first_plan['usage'])
    assert first_plan['rows']==plan.preview(core)['rows']
    assert len(client.get(API).json()['rows'])==60
    assert '下一页' in client.get(URL).text
    assert '上一页' in client.get(URL+'?start=50').text


def test_scope_after_global_allocation_and_paged_update(client):
    core=client.app.state.wiki_core
    for i in range(28):
        key=plan.save(core,dict(SAMPLE,subject='甲国',title='政策'+str(i),priority=5,cost=1))
    key=plan.save(core,dict(SAMPLE,subject='乙国',title='乙国政策',priority=1,cost=1))
    r=client.get(URL,params=dict(subject='乙国',domain='贸易',budget=1))
    assert '乙国政策' in r.text and '政策0' not in r.text
    assert '剩余预算不足' in r.text and '1</strong> 项建议开展' in r.text
    assert '乙国政策' in client.get(URL,params=dict(locate=key)).text

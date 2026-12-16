"""Real SQLite/HTTP checks. No external service or news feed is needed."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from sqlalchemy import select
import pytest

from test_wiki93 import client
from test_wiki_claims import evidence, page, items, decide
from test_wiki_goals import GROUP, FOCUS, save
from news2douyin.server import wiki_tasks as tasks, wiki_goals as goals, wiki_framework as fw
from news2douyin.server import wiki_claims as claims, wiki_planning as pl


ROOT=tasks.ROOT
API='/api'+ROOT
IND='工业体系'
TRIO=dict(GROUP,subjects='甲国、乙国、丙国')


def trial(c,**kw):
    r=c.get(API,params=kw)
    assert r.status_code==200,r.text[:300]
    assert r.headers.get('cache-control')=='no-store'
    return r.json()


def persist(c,r,mode,headers=None,**change):
    fields=dict(r['params'],token=r['token'],revision=r['revision'],mode=mode)
    return c.post(ROOT+'/save',data=dict(fields,**change),headers=headers,follow_redirects=False)


def seeded(c):
    core=c.app.state.wiki_core
    save(core,TRIO)
    save(core,FOCUS)
    return core


def selected(r,mode):
    by_key={t['key']:t for t in r['tasks']}
    return [by_key[row['key']] for row in r['plans'][mode]['rows'] if row['order']]


def test_empty_and_unplanned_question(client):
    core=client.app.state.wiki_core
    pl.save(core,dict(subject='甲国',domain='财政部',keywords='财税',title='税基'))
    assert trial(client)['tasks']==[]
    assert '先确定' in client.get(ROOT).text
    for bad in (dict(budget=0),dict(budget=10001),dict(domain='财政部'),dict(subject='甲国'),
                dict(group='forged'),dict(tab='else')):
        assert client.get(ROOT,params=bad).status_code==422


def test_same_budget_different_reach_replay_and_limits(client):
    seeded(client)
    result=trial(client)
    assert result==trial(client)
    assert result['draft'] is None and result['revision']==0
    assert len(result['tasks'])==5
    assert [t['target'] for t in selected(result,'depth')]==[1,2,3]
    assert {t['subject'] for t in selected(result,'depth')}=={'甲国'}
    breadth=selected(result,'breadth')
    assert [t['target'] for t in breadth]==[1,1,1,2]
    assert len({t['subject'] for t in breadth[:3]})==3 and breadth[0]['subject']=='甲国'
    assert all(p['used']==9 for p in result['plans'].values())
    for budget in (1,2,3,5,7,10,10000):
        r=trial(client,budget=budget)
        for k,p in r['plans'].items():
            chosen=selected(r,k)
            assert len(chosen)==len({t['key'] for t in chosen})==p['selected']
            assert p['used']==sum(t['cost'] for t in chosen)==budget-p['remaining']<=budget
            assert p['selected']+p['deferred']==len(p['rows'])==5
            assert all(row['why'] and row['remaining']>=0 for row in p['rows'])
    assert persist(client,trial(client,budget=1),'depth').status_code==422
    assert client.get('/api/wiki/schedule').json()['count']==0


def test_group_and_focus_intersection(client):
    core=seeded(client)
    pair=save(core,dict(GROUP,label='高优组',priority=4))
    r=trial(client,subject='乙国',group=pair,budget=3)
    assert set(r['subjects'])=={'甲国','乙国'}
    assert {t['subject'] for t in selected(r,'depth')}=={'乙国'}
    assert {t['subject'] for t in selected(r,'breadth')}=={'甲国'}
    assert client.get(API,params=dict(group=pair,subject='丙国')).status_code==422
    assert '高优组' in client.get(ROOT,params=r['params']).text
    assert len([t for t in r['tasks'] if t['subject']=='甲国'])==3


def test_stable_template_slot_during_manual_registration_and_refresh(client):
    core=client.app.state.wiki_core
    save(core,dict(FOCUS,target=1))
    r=trial(client)
    only,=r['tasks']
    assert 'industry-products' in only['href'] and client.get(only['href']).status_code==200
    fw.apply_templates(core,'甲国',['industry-products'],1,4)
    assert client.get(only['href']).status_code==409
    assert persist(client,r,'depth').status_code==409
    ready=trial(client)
    current,=ready['tasks']
    assert current['key']==only['key'] and current['question_id']==1
    assert persist(client,ready,'breadth').status_code==303
    v=page(core)
    fw.record(core,1,1,1,'核实产品',[v.id])
    r=trial(client)
    assert not r['tasks'] and not r['draft_matches']
    assert '与本次不同' in client.get(ROOT).text
    core.manual(v.path,'调整后的公告',v.digest)
    changed,=trial(client)['tasks']
    assert changed['triggers']==['review'] and '变更' in changed['reasons'][0]
    assert changed['key']==only['key']
    assert client.get('/api/wiki/schedule').json()['count']==1


def test_due_date_and_real_conflict_coalesce(client):
    core=client.app.state.wiki_core
    save(core,dict(FOCUS,target=1))
    fw.apply_templates(core,'甲国',['industry-products'],1,3)
    a=page(core)
    b=page(core,'补充.md','关税为 8%。')
    fw.record(core,1,1,1,'试例',[a.id])
    day=goals.datetime.fromisoformat(fw.questions(core,core.research_index.read())[0]['assessed']).astimezone(goals.ZONE).date()
    assert not tasks.preview(core,today=day+timedelta(days=29))['tasks']
    due=day+timedelta(days=30)
    stale,=tasks.preview(core,today=due)['tasks']
    assert stale['level']==0 and stale['due']==due.isoformat()
    claims.submit(core,1,2,[evidence(a),evidence(b,value='8%')])
    conflict,=trial(client)['tasks']
    assert conflict['triggers']==['conflict'] and conflict['level']==1
    assert client.get(conflict['href']).status_code==200
    r=tasks.preview(core,today=due)
    both,=r['tasks']
    assert set(both['triggers'])=={'review','conflict'}
    assert r['plans']['breadth']['used']==both['cost']==2
    g,=items(core)
    decide(core,g,[1])
    assert not trial(client)['tasks']
    assert tasks.preview(core,today=due)['tasks'][0]['triggers']==['review']


def test_custom_goal_and_supplementary_disagreements(client):
    core=client.app.state.wiki_core
    save(core,dict(FOCUS,domain='财政部'))
    blank,=trial(client)['tasks']
    assert blank['action']=='登记问题' and blank['cost']==4
    q=pl.save(core,dict(subject='甲国',domain='财政部',title='税基？',keywords='财税',target=2,cost=7))
    r=trial(client)
    assert r['tasks'][0]['action']=='调整问题目标'
    assert r['plans']['depth']['used']==7
    save(core,dict(FOCUS,target=1))
    a=page(core)
    b=page(core,'补充.md','关税为 8%。')
    local=pl.save(core,dict(subject='甲国',domain=IND,title='特别税率？',keywords='税率'))
    for i in [local,q]:
        claims.submit(core,i,1,[evidence(a),evidence(b,value='8%')])
    r=trial(client,domain=IND)
    first,second=selected(r,'depth')
    assert first['supplementary'] and first['question_id']==local and first['triggers']==['conflict']
    assert second['triggers']==['gap']
    custom,=trial(client,domain='财政部')['tasks']
    assert custom['question_id']==q and custom['triggers']==['conflict','gap']


@pytest.mark.parametrize('state',['paused','waiting','done'])
def test_respect_pauses_and_reactivate_only_when_matching(client,state):
    core=client.app.state.wiki_core
    save(core,dict(FOCUS,target=1))
    fw.apply_templates(core,'甲国',['industry-products'],1,4)
    pl.transition(core,1,1,state,pl.evidence_key([]))
    result=trial(client)
    assert all(plan['used']==0 for plan in result['plans'].values())
    assert result['tasks'][0]['blocked']
    page(core,'新报.md','甲国 工业 最新数据。')
    updated=trial(client)
    assert updated['plans']['depth']['selected']==int(state=='waiting')
    assert updated['tasks'][0]['state']==state


def test_save_is_conditional_clear_and_restartable(client):
    core=seeded(client)
    first=trial(client)
    assert persist(client,first,'depth',headers={'origin':'https://example.com'}).status_code==403
    assert persist(client,first,'invalid').status_code==422
    assert persist(client,first,'depth',budget=11).status_code==409
    assert persist(client,first,'depth').status_code==303
    assert persist(client,first,'depth').status_code==303
    assert persist(client,first,'breadth').status_code==409
    a=trial(client)
    assert a['revision']==1 and [t['order'] for t in a['draft']['items']]==[1,2,3]
    assert persist(client,a,'breadth').status_code==303
    b=trial(client)
    assert b['revision']==2 and b['draft']['mode']=='breadth'
    assert persist(client,a,'clear').status_code==409
    assert persist(client,b,'clear').status_code==303
    assert persist(client,first,'depth').status_code==409
    assert trial(client)['draft'] is None
    with core.engine.connect() as conn:
        assert len(conn.execute(select(tasks.D)).all())==1
    assert not pl.preview(core)['count']


def test_concurrent_saves(client):
    core=seeded(client)
    view=trial(client)
    def write(mode):
        try:
            return tasks.save(core,mode,view['token'],0,**view['params'])
        except FileExistsError:
            return False
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(write,['depth','breadth']*2))==1
    assert trial(client)['revision']==1


def test_planning_changes_retire_last_rule_and_clear(client):
    core=client.app.state.wiki_core
    series=save(core,FOCUS)
    r=trial(client)
    assert persist(client,r,'depth').status_code==303
    save(core,dict(action='retire',series=series,version=1))
    assert persist(client,r,'depth').status_code==409
    r=trial(client)
    assert not r['subjects'] and r['draft'] and not r['draft_matches']
    assert persist(client,r,'clear').status_code==303
    assert trial(client)['domains']==[]


def test_full_directory_paging_and_filter_never_reallocate(client):
    core=client.app.state.wiki_core
    save(core,dict(scope='directory',domain='政府机构',target=4,priority=3,days=30))
    r=trial(client,budget=6)
    assert len(r['tasks'])==5*len(goals.directory())
    assert len(selected(r,'breadth'))==3
    pages=[client.get(ROOT,params=dict(start=start,budget=6)).text for start in (0,20)]
    assert all(p.count('article class="record reason"')==20 and r['token'] in p for p in pages)
    assert pages[0]!=pages[1]
    result=client.get(ROOT,params=dict(tab='breadth',budget=6))
    assert result.text.count('article class="record reason"')==3
    assert trial(client,budget=6)==r


def test_unbound_manual_question_cannot_bypass_pause_or_charge_twice(client):
    core=client.app.state.wiki_core
    save(core,dict(FOCUS,target=1))
    title=fw.TEMPLATES[IND][0][2]
    q=pl.save(core,dict(subject='甲国',domain=IND,title=title.rstrip('？'),keywords='关税',cost=6))
    original,=trial(client)['tasks']
    assert original['action']=='关联基础题'
    a=page(core)
    b=page(core,'补充.md','关税为 8%。')
    claims.submit(core,q,1,[evidence(a),evidence(b,value='8%')])
    r=trial(client)
    task,=r['tasks']
    assert task['question_id']==q and r['plans']['breadth']['used']==6
    pl.transition(core,q,1,'paused','')
    assert trial(client)['plans']['depth']['used']==0
    assert fw.apply_templates(core,'甲国',['industry-products'],1,4)['added']==0
    registered,=trial(client)['tasks']
    assert registered['key']==original['key'] and registered['blocked']


def test_group_names_escaped_and_eligibility_options(client):
    core=seeded(client)
    label='</script><script>window.injected=1</script>'
    pair=save(core,dict(GROUP,subjects='甲国、'+label,label=label))
    r=trial(client,group=pair)
    assert set(r['members'][pair])=={'甲国',label}
    assert len(r['members'][''])==4
    assert label not in client.get(ROOT,params=dict(group=pair)).text

"""v1.5.0. Exercise the same ledger, trial and tariff tables used in the application."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import runpy
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, select, update

from test_wiki93 import client
from test_wiki_tasks import trial, selected, persist, ROOT, API
from test_wiki_goals import save, GROUP
from test_postgres_integration import postgres_url
from test_trade_policy import policy_database
from test_tariff_watch import snap, act, year, ARGS, ROUTE, PAGE
from news2douyin.digest.models import DailyDigestIssue as Issue
from news2douyin.policy_sources.models import PolicySignal as P
from news2douyin.tariff_watch.models import TariffIdea as I, TariffWatch as W
from news2douyin.tariff_watch import runtime
from news2douyin.server.app import create_app
from news2douyin.server import wiki_daily as daily, wiki_goals as goals, wiki_framework as fw
from news2douyin.server import wiki_tasks as tasks, wiki_planning as pl, wiki_event_index as index
from news2douyin.server.wiki_core import encode,now

TRADE='贸易政策'


@pytest.fixture
def demo(tmp_path):
    factory=runpy.run_path(str(Path(__file__).resolve().parents[1]/'tools/wiki_inbox_preview.py'))['event_demo']
    with TestClient(factory(tmp_path)) as c:
        yield c


def hits(r):
    return {(t['subject'],t['slot']):t['event'] for t in r['tasks'] if 'event' in t}


def trade(core,subjects='甲国、乙国',depth=2):
    save(core,dict(GROUP,domain=TRADE,subjects=subjects,target=depth))
    fw.apply_templates(core,subjects,['trade-doc','trade-scope','trade-roles'],depth,3)


def edition(core,day,title='甲国宣布对乙国加征关税',count=1,same=True):
    Issue.metadata.create_all(core.engine,tables=[Issue.__table__])
    rows=[dict(key=str(i),title=title,source_url='https://example.org/'+('news' if same else str(i))+
               '?utm_source='+str(i)) for i in range(count)]
    day=day.isoformat()
    with core.engine.begin() as conn:
        conn.execute(delete(Issue).where(Issue.day==day))
        conn.execute(insert(Issue.__table__).values(day=day,status='ready',items_json=encode(rows)))
    return daily.run(core,day,daily.reserve(core,day),propagate=True)


def test_demo_scope_comparison_persistence_and_expiry(demo):
    r=trial(demo,budget=4)
    base=trial(demo,budget=4,signals=0)
    assert not hits(base)
    assert [t['subject'] for t in selected(base,'breadth')]==['新西兰','中国']
    assert [t['subject'] for t in selected(r,'breadth')]==['中国','智利']
    assert set(hits(r))=={('中国','trade-doc'),('智利','trade-scope')}
    assert all(e['channel']=='tariff' for e in hits(r).values())
    assert r['impact']['changes']==dict(depth=0,breadth=3)
    assert all(p['used']==4 for p in r['plans'].values())
    assert persist(demo,r,'breadth').status_code==303
    saved=trial(demo,budget=4)
    assert saved['draft_matches'] and saved['draft']['items'][0]['event']['hs']=='080929'
    assert trial(demo,budget=4)==saved
    core=demo.app.state.wiki_core
    assert len(hits(tasks.preview(core,today=goals.local_day()+timedelta(days=6))))==2
    later=tasks.preview(core,today=goals.local_day()+timedelta(days=7),budget=4)
    assert not later['draft_matches'] and later['draft']==saved['draft']
    assert later['plans']==base['plans'] and later['tasks']==base['tasks']
    assert not hits(tasks.preview(core,today=goals.local_day()-timedelta(days=1)))
    assert demo.get(ROOT,params=dict(tab='event')).text.count('class="cue"')==2
    assert demo.get(API,params=dict(signals=2)).status_code==422
    assert persist(demo,saved,'breadth',signals=0).status_code==409
    assert persist(demo,trial(demo,budget=4,signals=0),'breadth').status_code==303
    assert trial(demo,budget=4,signals=0)['draft_matches']


def test_notice_specific_agency_and_retire(demo):
    core=demo.app.state.wiki_core
    q=pl.save(core,dict(subject='中国',domain='海关总署',title='无关问题',keywords='中国 棉花'))
    event,=hits(trial(demo,domain='海关总署')).values()
    assert event['agency']=='海关总署' and event['version']=='demo-1'
    assert event['channel']=='notice'
    save(core,dict(GROUP,domain='商务部'))
    with core.engine.begin() as conn:
        conn.execute(update(P).values(action='initial'))
    assert not hits(trial(demo,domain='海关总署'))
    with core.engine.begin() as conn:
        conn.execute(update(P).values(action='revision',url='javascript:alert(0)'))
    assert not hits(trial(demo,domain='海关总署'))
    assert not hits(trial(demo,domain='商务部'))


def test_tradeview_superseded_paused_historical_and_invalid(demo):
    core=demo.app.state.wiki_core
    for changes in (dict(status='history'),dict(superseded_by='revision'),dict(evidence='{}')):
        with core.engine.begin() as conn:
            old=conn.execute(select(I.__table__)).mappings().one()
            conn.execute(update(I).values(**changes))
        assert {k:v['channel'] for k,v in hits(trial(demo)).items()}=={('中国','trade-doc'):'daily'}
        with core.engine.begin() as conn:
            conn.execute(update(I).values(**{key:old[key] for key in changes}))
    with core.engine.begin() as conn:
        conn.execute(update(W).values(enabled=False))
    assert hits(trial(demo))[('中国','trade-doc')]['channel']=='daily'


def test_duplicate_over_days_has_one_window_and_cannot_reopen(client):
    core=client.app.state.wiki_core
    trade(core)
    today=goals.local_day()
    first=edition(core,today-timedelta(days=2),count=5)
    assert daily.read(core,batch=first)['stats']['unique']==1
    r=trial(client)
    assert set(hits(r))=={('甲国','trade-doc')}
    assert edition(core,today-timedelta(days=2),count=5)==first
    assert r==trial(client)
    edition(core,today)
    event,=hits(trial(client)).values()
    assert event['first']==(today-timedelta(days=2)).isoformat() and event['through']==today.isoformat()
    assert not hits(tasks.preview(core,today=today+timedelta(days=1)))
    assert client.get(event['href']).status_code==200


@pytest.mark.parametrize('title',['甲国关税概况','甲国可能上调关税','甲国未调整关税','网传甲国下调关税','甲国拟下调关税'])
def test_daily_match_without_a_change_cue_does_not_promote(client,title):
    core=client.app.state.wiki_core
    trade(core)
    batch=edition(core,goals.local_day(),title)
    assert daily.read(core,batch=batch)['stats']['matched']==1
    assert not hits(trial(client))


def test_batch_change_retires_task_and_rejects_stale_save(client):
    core=client.app.state.wiki_core
    trade(core)
    today=goals.local_day()
    previous=trial(client)
    batch=edition(core,today)
    new=trial(client)
    assert persist(client,previous,'depth').status_code==409
    assert persist(client,new,'breadth').status_code==303
    assert edition(core,today,count=0)>batch
    after=trial(client)
    assert not hits(after) and not after['draft_matches']
    assert after['token']==previous['token'] and daily.read(core,batch=batch)['stats']['matched']==1
    assert persist(client,new,'depth').status_code==409


def test_daily_index_backfill_and_atomicity(client,monkeypatch):
    core=client.app.state.wiki_core
    trade(core)
    day=goals.local_day()
    number=edition(core,day)
    with core.engine.begin() as conn:
        conn.execute(delete(index.X))
        conn.execute(delete(index.E))
    assert trial(client)['impact']['pending']==[day.isoformat()]
    assert edition(core,day)==number and trial(client)['impact']['active']==1
    def fail(*args):
        raise RuntimeError('simulated publish failure')
    monkeypatch.setattr(index,'publish',fail)
    with pytest.raises(RuntimeError):
        edition(core,day,count=0)
    assert trial(client)['impact']['active']==1 and daily.read(core)['batch']==number


def test_current_wiki_head_and_exact_question_version(client):
    core=client.app.state.wiki_core
    trade(core)
    day=goals.local_day().isoformat()
    core.manual('甲.md','# 甲国宣布加征关税','')
    daily.run(core,day,daily.reserve(core,day),propagate=True)
    assert trial(client)['impact']['active']==1
    core.manual('甲.md','# 无关资料',core.head('甲.md').digest)
    assert not hits(trial(client))
    edition(core,goals.local_day())
    assert hits(trial(client))
    pl.save(core,dict(subject='甲国',domain=TRADE,title='另一个问题',keywords='葡萄'),key=1,version=1)
    assert not hits(trial(client))


@pytest.mark.parametrize('state',['paused','waiting','done'])
def test_states_are_respected_even_for_policy_alerts(demo,state):
    core=demo.app.state.wiki_core
    q=next(t for t in trial(demo)['tasks'] if t['subject']=='中国' and t['slot']=='trade-doc')
    pl.transition(core,q['question_id'],1,state,pl.evidence_key([]))
    result=trial(demo,subject='中国')
    assert all(t['key']!=q['key'] for mode in tasks.MODES for t in selected(result,mode))
    assert next(t for t in result['tasks'] if t['key']==q['key'])['state']==state


def test_recheck_without_changing_confirmed_depth(client):
    core=client.app.state.wiki_core
    trade(core,depth=1)
    core.manual('原件.md','# 原件','')
    version=core.head('原件.md').id
    fw.record(core,1,1,1,'先前核对',[version])
    assert not any(t['question_id']==1 for t in trial(client)['tasks'])
    edition(core,goals.local_day())
    t=next(t for t in trial(client)['tasks'] if t['question_id']==1)
    assert t['level']==1 and t['triggers']==['event'] and t['target']==1
    fw.record(core,1,2,1,'复核完成',[version])
    assert not hits(trial(client))
    edition(core,goals.local_day())
    assert not hits(trial(client))


def test_large_pagination_direct_source_and_no_unrelated_group(client):
    core=client.app.state.wiki_core
    trade(core)
    group=save(core,dict(GROUP,domain=TRADE,subjects='乙国、丙国',label='未涉及组'))
    edition(core,goals.local_day(),count=72,same=False)
    assert not hits(trial(client,group=group))
    r=trial(client)
    event,=hits(r).values()
    assert event['channel']=='daily'
    html=client.get(event['href']).text
    assert 'id="'+event['href'].split('#')[1]+'"' in html
    assert client.get('/wiki/daily?batch=1&route=matched&locate=8888').status_code==404
    assert r['impact']['active']==1 and len({t['key'] for t in r['tasks']})==len(r['tasks'])


def test_real_monitor_worker_and_daily_publication(policy_database,tmp_path,monkeypatch):
    """Run the actual worker and publication transactions on SQLite and PostgreSQL."""
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_VIEW_BASE_URL','http://inside.example:7000')
    app=create_app(db_url=policy_database,storage_root=str(tmp_path))
    c=TestClient(app)
    core=app.state.wiki_core
    app.state.wiki_inbox.scan()
    trade(core,'中国、新西兰')
    today=goals.local_day()
    instant=datetime.now(timezone.utc)
    worker=app.state.tariff_worker
    source=snap(annual=[year(today.year-1,2),year(today.year,1)],release=today.isoformat())
    def fake(w,item=None):
        return {'trade':{},'companies':[]} if item else source
    monkeypatch.setattr(runtime,'fetch',fake)
    try:
        assert c.post(PAGE+'/watch',data=ARGS).status_code==200
        assert worker.step(instant) and worker.step(instant)
        assert not hits(trial(c))
        source=snap(actions=[act(day=today.isoformat())],release=today.isoformat())
        assert c.post(ROUTE,data={'action':'check'}).status_code==200
        assert worker.step(instant)
        changed=trial(c)
        assert set(hits(changed))=={('中国','trade-doc'),('新西兰','trade-scope')}
        e=hits(changed)[('中国','trade-doc')]
        assert e['line']=='3' and c.get(e['href']).status_code==200
        edition(core,today,'中国公布最新关税调整公告',count=340,same=False)
        assert trial(c)['impact']['active']==2
        with core.engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(index.E))==340
        assert persist(c,trial(c),'breadth').status_code==303
        assert trial(c)['draft_matches']
        assert c.post(ROUTE,data={'action':'pause'}).status_code==200
        r=trial(c)
        assert len(hits(r))==1 and not r['draft_matches']
        assert c.get(next(iter(hits(r).values()))['href']).status_code==200
    finally:
        c.close()
        core.engine.dispose()


def test_wits_annual_is_not_a_new_tariff_law_and_applies_to_planned_slots(demo):
    core=demo.app.state.wiki_core
    year=str(goals.local_day().year)
    data=dict(source='WITS',date=year,kind='annual',historical=False,delta=1,before=3,after=4,
              meta=dict(batch=3,sha='b'*64,url='https://example.org/annual'))
    with core.engine.begin() as conn:
        conn.execute(update(I).values(kind='annual',day=year,evidence=encode(data)))
    r=hits(trial(demo))
    assert r['中国','trade-doc']['channel']=='daily'
    assert r['中国','trade-scope']['label']=='TradeView · WITS'
    assert r['智利','trade-scope']['channel']=='tariff'
    assert '年度' in r['中国','trade-scope']['rule']
    with core.engine.begin() as conn:
        conn.execute(update(I).values(evidence=encode(dict(data,delta=-9))))
    assert len(hits(trial(demo)))==1


def test_preplanned_slots_react_without_registration_or_charging_twice(client):
    core=client.app.state.wiki_core
    save(core,dict(GROUP,domain=TRADE,subjects='中国、美国'))
    P.metadata.create_all(core.engine,tables=[P.__table__])
    with core.engine.begin() as conn:
        conn.execute(insert(P.__table__).values(key='notice',source='tariff_cn',topic='tariff',
            action='notice',title='演示关税公告',observed_at=now(),current_ref='v1',url='https://example.org/1'))
    watch=trial(client,budget=2)
    assert set(hits(watch))=={('中国','trade-doc')}
    assert selected(watch,'breadth')[0]['question_id']==0
    assert not pl.preview(core)['count']
    assert watch['plans']['breadth']['used']==2


def test_moved_tab_includes_displaced_task_and_no_network(demo,monkeypatch):
    def network(*args,**kw):
        raise AssertionError('trial must never fetch')
    monkeypatch.setattr(runtime,'fetch',network)
    page=demo.get(ROOT,params=dict(tab='changed',budget=4))
    assert page.status_code==200
    assert page.text.count('article class="record reason"')==3
    assert '让出名额' in page.text and '原第 1 项' in page.text
    assert 'data-area="wiki"' in page.text or '本地预览' in page.text

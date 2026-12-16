"""Daily integration exercises real projections, immutable views and manual decisions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import runpy

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, update

from test_wiki93 import client
from test_wiki_goals import save, FOCUS
from news2douyin.server import wiki_daily as daily, wiki_goals as goals, wiki_planning as pl
from news2douyin.server.wiki_daily_sources import safe_url, same_day
from news2douyin.desk.focus_models import FocusLead, FocusTrash
from news2douyin.desk.models import Watch, WatchEvent
from news2douyin.digest.models import DailyDigestIssue


ROOT=daily.ROOT
API='/api'+ROOT


@pytest.fixture
def mixed(tmp_path,monkeypatch):
    monkeypatch.delenv('NEWS2DOUYIN_WIKI_AGENT_ROOT',raising=False)
    build=runpy.run_path(str(Path(__file__).resolve().parents[1]/'tools/wiki_inbox_preview.py'))['daily_demo']
    c=TestClient(build(tmp_path))
    yield c
    c.close()
    c.app.state.wiki_core.engine.dispose()


def read(c,**params):
    r=c.get(API,params=params)
    assert r.status_code==200,r.text[-300:]
    assert 'no-store' in r.headers['cache-control']
    return r.json()


def run(c,day=None):
    value=day or goals.local_day().isoformat()
    r=c.post(ROOT+'/run',data=dict(day=value))
    assert r.status_code==200
    view=read(c,day=value)
    assert view['job']['state']=='done'
    return view


def form(data,action='accept'):
    row=next(r for r in data['items'] if r['route']=='proposed')
    return dict(batch=data['batch'],item=row['id'],proposal=row['hits'][0]['proposal'],choice=action)


def test_preview_is_read_only_mixed_origins_and_replay(mixed):
    c=mixed
    first=read(c)
    assert first['batch']==1
    assert (first['stats']['total'],first['stats']['unique'],first['stats']['folded'])==(10,3,7)
    assert {k:first['stats'][k] for k in daily.ROUTES}==dict(matched=1,proposed=1,archive=1)
    story,=read(c,route='matched')['items']
    assert len(story['refs'])==8 and len(story['counts'])==6
    hit,=story['hits']
    assert hit['id']==1 and hit['terms']==['甲国','关税']
    assert '天气' in read(c,route='archive')['items'][0]['title']
    assert '每日增量' in c.get('/wiki/research-tasks').text
    assert read(c,limit=1,start=1)['items']==[story]
    assert run(c)['batch']==1
    assert read(c)['items']==first['items']
    assert len(read(c)['history'])==1 and c.get('/api/wiki/schedule').json()['count']==1


def test_adoption_preserves_old_view_and_updates_only_one_group(mixed):
    c=mixed
    before=read(c)
    params=form(before)
    assert c.post(ROOT+'/review',data=params,headers={'origin':'https://example.net'}).status_code==403
    assert c.post(ROOT+'/review',data=dict(params,proposal='a'*64)).status_code==422
    assert c.post(ROOT+'/review',data=params).status_code==200
    assert c.post(ROOT+'/review',data=params).status_code==409
    assert c.get('/api/wiki/atlas').json()['stats']['level']==0
    assert c.get('/api/wiki/schedule').json()['count']==2
    r=run(c)
    assert r['batch']==2 and r['stats']['changed']==1 and r['stats']['added']==0
    assert r['stats']['matched']==2 and r['stats']['archive']==1
    old=read(c,batch=1)
    assert old['stats']==before['stats'] and old['latest']==2
    assert old['following']==2 and r['previous']==1
    assert old['items'][0]['hits'][0]['decision']['question']==2
    assert '正在查看历史批次' in c.get(ROOT,params=dict(batch=1)).text
    with c.app.state.wiki_core.engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(daily.I))==4
    assert run(c)['batch']==2


def test_skip_persists_without_creating_questions(mixed):
    params=form(read(mixed),'dismiss')
    assert mixed.post(ROOT+'/review',data=params).status_code==200
    assert run(mixed)['items'][0]['hits'][0]['decision']['choice']=='dismiss'
    assert mixed.get('/api/wiki/schedule').json()['count']==1
    assert mixed.post(ROOT+'/review',data=dict(params,choice='accept')).status_code==409


@pytest.mark.parametrize('change',['exclude','pause','scope','delete'])
def test_obsolete_or_excluded_focus_cannot_be_approved(mixed,change):
    data=read(mixed)
    with mixed.app.state.wiki_core.engine.begin() as conn:
        if change=='exclude':
            conn.execute(update(FocusLead).where(FocusLead.key=='demo1').values(decision='exclude'))
        elif change=='pause':
            conn.execute(update(Watch).values(enabled=False))
        elif change=='scope':
            conn.execute(update(Watch).values(version=2))
        else:
            conn.execute(insert(FocusTrash.__table__).values(watch='demo',name='已移除'))
    assert mixed.post(ROOT+'/review',data=form(data)).status_code==409
    r=run(mixed)
    assert r['stats']['proposed']==0 and r['stats']['removed']>=1
    assert read(mixed,batch=1)['stats']['total']==10


def test_published_only_manual_exclusion_and_no_cross_ref_match(mixed):
    core=mixed.app.state.wiki_core
    with core.engine.begin() as conn:
        conn.execute(update(DailyDigestIssue).values(status='building'))
        conn.execute(update(WatchEvent).values(choice='exclude'))
        conn.execute(update(FocusLead).where(FocusLead.key=='demo1').values(title='乙国消息',excerpt=''))
        conn.execute(update(FocusLead).where(FocusLead.key=='demo2').values(
                     title='工业产量',excerpt='',url='https://example.org/plants?utm_campaign=x'))
    r=run(mixed)
    assert 'digest' not in r['stats']['by_source'] and 'watch' not in r['stats']['by_source']
    assert r['stats']['proposed']==0 and r['stats']['archive']==1
    assert r['stats']['unique']==2
    assert read(mixed,route='archive')['items'][0]['counts']=={'focus':2}


def test_wiki_current_only_stale_proposal_rejected_and_old_batch_readable(client):
    c=client
    core=c.app.state.wiki_core
    save(core,dict(FOCUS,target=1))
    core.manual('甲国.md','# 统计\n甲国工业产量回升。','')
    before=run(c)
    assert before['stats']['channels']==['wiki']
    old=core.head('甲国.md')
    core.manual('甲国.md','# 统计\n无关报道。',old.digest)
    assert c.post(ROOT+'/review',data=form(before)).status_code==409
    after=run(c)
    assert after['stats']['superseded']==1 and after['stats']['archive']==1
    ref=read(c,batch=before['batch'])['items'][0]['refs'][0]
    assert ref['revision']==old.id and '甲国工业' in c.get(ref['href']).text
    (core.root/'甲国.md').write_text('本地待同步的修改',encoding='utf-8')
    later=run(c)
    assert later['stats']['pending_pages']==1 and later['stats']['unique']==0
    assert later['stats']['removed']==1
    assert read(c,batch=after['batch'])['stats']['archive']==1


def test_plan_change_and_stale_batch_are_guarded(client):
    core=client.app.state.wiki_core
    key=save(core,dict(FOCUS,target=1))
    core.manual('工厂.md','甲国工业产量','')
    first=run(client)
    core.manual('另一条.md','新增材料','')
    second=run(client)
    assert client.post(ROOT+'/review',data=form(first)).status_code==409
    save(core,dict(action='retire',series=key,version=1))
    assert client.post(ROOT+'/review',data=form(second)).status_code==409
    assert run(client)['stats']['archive']==2


def test_qualified_matches_whole_page_and_no_title_only_merge(client):
    core=client.app.state.wiki_core
    pl.save(core,dict(subject='甲国',domain='贸易政策',title='关税',keywords='甲国 关税,Chile tariff'))
    for i,body in enumerate(('甲国调整关税','甲国','CHILE Tariff changes','Chile tariffs')):
        core.manual(str(i)+'.md','# 同一个标题\n'+'填充'*800+body,'')
    result=run(client)
    assert result['stats']['unique']==4 and result['stats']['matched']==2
    assert all(t['hits'][0]['context'] for t in result['items'] if t['route']=='matched')
    assert not pl.preview(core)['rows'][0]['level']


def test_failure_rolls_back_and_retry_keeps_first_batch(client,monkeypatch):
    core=client.app.state.wiki_core
    day=goals.local_day().isoformat()
    core.manual('1.md','材料一','')
    run(client)
    core.manual('2.md','材料二','')
    original=daily._write
    def fail(*args):
        original(*args)
        raise OSError('injected')
    with monkeypatch.context() as patch:
        patch.setattr(daily,'_write',fail)
        assert daily.run(core,day,daily.reserve(core,day)) is None
    failed=read(client)
    assert failed['job']['state']=='failed' and len(failed['history'])==1 and failed['total']==1
    assert run(client)['total']==2 and read(client,batch=1)['total']==1


def test_concurrent_reservations_timeout_and_reclaim(client):
    core=client.app.state.wiki_core
    day=goals.local_day().isoformat()
    with ThreadPoolExecutor(4) as pool:
        owners=[v for v in pool.map(lambda _:daily.reserve(core,day),range(4)) if v]
    first,=owners
    assert not daily.reserve(core,day)
    old=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
    with core.engine.begin() as conn:
        conn.execute(update(daily.J).values(touched=old))
    assert read(client)['job']['expired']
    second=daily.reserve(core,day)
    assert second and second!=first
    with pytest.raises(FileExistsError):
        daily.run(core,day,first,propagate=True)
    assert daily.run(core,day,second,propagate=True)==1


def test_previous_day_timer_is_optional_and_idempotent(client,monkeypatch):
    core=client.app.state.wiki_core
    day=goals.local_day()-timedelta(days=2)
    stamp=datetime.combine(day,datetime.min.time(),goals.ZONE)
    core.manual('合并.md','演示材料','')
    with core.engine.begin() as conn:
        conn.execute(update(daily.sources.R).values(created=stamp.isoformat()))
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_DAILY_AT','25:90')
    assert not daily.DailyWorker(core).valid
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_DAILY_AT','06:15')
    worker=daily.DailyWorker(core)
    assert not worker.once(stamp+timedelta(days=1,hours=6,minutes=14))
    assert worker.once(stamp+timedelta(days=1,hours=6,minutes=15))==1
    assert not worker.once(stamp+timedelta(days=1,hours=7))
    r=read(client,day=day.isoformat())
    assert r['total']==1
    assert same_day((stamp-timedelta(microseconds=1)).isoformat(),day) is False
    assert same_day(stamp.astimezone(timezone.utc).isoformat(),day) is True
    assert same_day((stamp+timedelta(days=1)).isoformat(),day) is False


def test_invalid_day_filters_and_untrusted_inputs(client):
    assert not read(client)['batch']
    assert client.get(ROOT).status_code==200
    for bad in ('1978-12-31','2024-02-31','2099-12-31','20240201'):
        assert client.get(API,params=dict(day=bad)).status_code==422
    assert client.get(API,params=dict(route='none')).status_code==422
    assert client.get(API,params=dict(batch=999)).status_code==404
    assert client.post(ROOT+'/run',data=dict(day=goals.local_day().isoformat()),
                       headers={'sec-fetch-site':'cross-site'}).status_code==403
    for value in ('javascript:alert(1)','https://u:p@site','https://[bad','https://ex.org/\n','file:///file'):
        assert not safe_url(value)
    c=client.app.state.wiki_core
    c.manual('杂项.md','# <script>window.injected=true</script>','')
    run(client)
    assert '<script>window.injected' not in client.get(ROOT).text


def test_independent_sources_share_one_question_decision(client):
    core=client.app.state.wiki_core
    save(core,dict(FOCUS,target=1))
    for i,body in enumerate(['甲国公布工业年报','甲国北部工厂开工','甲国第四季度产量上升']):
        core.manual(str(i)+'.md',body,'')
    before=run(client)
    assert before['stats']['suggestions']==1 and before['stats']['proposed']==3
    view=read(client,route='suggestions')
    row,=view['items']
    hit,=row['hits']
    assert hit['support']==3
    assert '同题的 3 条线索' in client.get(ROOT,params=dict(route='suggestions')).text
    sources=read(client,route='p-'+hit['proposal'])
    assert len(sources['items'])==3
    params=form(sources)
    assert client.post(ROOT+'/review',data=params).status_code==200
    assert client.post(ROOT+'/review',data=form(view)).status_code==409
    updated=read(client,route='proposed')
    assert all(r['hits'][0]['decision']['question']==1 for r in updated['items'])
    assert run(client)['stats']['matched']==3 and read(client,route='suggestions')['total']==0
    assert read(client,batch=1,route='suggestions')['total']==1


def test_separate_proposals_sharing_a_source_and_limit(client):
    core=client.app.state.wiki_core
    save(core,FOCUS)
    core.manual('发展.md','甲国工业产量受制于原材料，库存和交付尚待确认。','')
    r=run(client)
    assert r['stats']['unique']==1 and r['stats']['suggestions']==3
    first=read(client,route='suggestions',limit=1)
    other=read(client,route='suggestions',limit=1,start=1)
    assert first['items'][0]['hits'][0]['proposal']!=other['items'][0]['hits'][0]['proposal']
    assert client.post(ROOT+'/review',data=form(first,'dismiss')).status_code==200
    assert client.post(ROOT+'/review',data=form(other)).status_code==200
    assert client.get('/api/wiki/schedule').json()['count']==1

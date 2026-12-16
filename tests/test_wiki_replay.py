"""v1.7. Reproducible six-way comparison from frozen inputs, not live joins."""
import csv
from datetime import datetime,timedelta,timezone
from hashlib import sha256
import json
from pathlib import Path
import runpy
import zlib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete,func,select,update,event

from test_wiki93 import client
from test_wiki_goals import GROUP, FOCUS, save
from test_wiki_budget import get, post
from test_wiki_events import trade,edition
from test_postgres_integration import postgres_url
from test_trade_policy import policy_database
from news2douyin.server.app import create_app
from news2douyin.server import wiki_budget as jb, wiki_goals as goals, wiki_replay as replay
from news2douyin.server import wiki_replay_archive as archive, wiki_planning as pl
from news2douyin.server.wiki_core import encode

ROOT=replay.ROOT
API='/api'+ROOT
R=archive.R


@pytest.fixture
def demo(tmp_path):
    factory=runpy.run_path(str(Path(__file__).resolve().parents[1]/'tools/wiki_inbox_preview.py'))['replay_demo']
    with TestClient(factory(tmp_path)) as c:
        yield c


def read(c,**params):
    r=c.get(API,params=params)
    assert r.status_code==200,r.text[:300]
    assert 'no-store' in r.headers['cache-control']
    return r.json()


def test_pairs_and_daily_accounting(demo):
    r=read(demo)
    assert len(r['plans'])==len(r['summary'])==6 and len(r['daily'])==7
    assert not r['excluded'] and len(r['rows'])==24
    assert r==read(demo)
    for k,t in r['summary'].items():
        days=[d['plans'][k] for d in r['daily']]
        for metric in ('cost','selected','borrowed','research','event','reviews','repeats','budget'):
            assert t[metric]==sum(d[metric] for d in days)
        assert t['coverage']==sum(d['added'] for d in days)==days[-1]['coverage']
        assert t['backlog']==days[-1]['backlog']
        assert t['oldest']==max(d['oldest'] for d in days)
        assert t['budget']==140 and t['cost']<=140
        if k.endswith('fixed'):
            assert not t['borrowed']
            assert all(d['event']<=8 and d['research']<=12 for d in days)
        assert all(d['event']<=12 and d['cost']<=20 for d in days)
    assert all(d['plans']['mixed_dynamic']['original'] for d in r['daily'])
    s=r['summary']
    a,b=s['mixed_fixed'],s['mixed_dynamic']
    assert (a['selected'],a['repeats'],a['cost'],a['coverage'])==(51,16,114,12)
    assert (b['selected'],b['repeats'],b['cost'],b['coverage'])==(63,23,140,12)
    assert b['oldest']==2 and b['reviews']==16 and b['repeat_pct']==36.5
    assert s['depth_fixed']['countries']==1 and s['depth_fixed']['oldest']==6
    assert all('event' not in t for t in r['rows'])
    assert any(t['change']=='gain' for t in r['rows'])


def test_same_day_is_stable_even_with_newer_frames_and_view_filters(demo):
    r=read(demo)
    dates=[d['day'] for d in r['daily']]
    prefix=read(demo,end=dates[2],start=dates[0])
    assert prefix['daily']==r['daily'][:3]
    assert prefix['rows']==r['rows']
    detail=read(demo,day=dates[1],mode='breadth')
    assert detail['fingerprint']==r['fingerprint'] and detail['summary']==r['summary']
    assert sum('event' in t for t in detail['rows'])==12
    assert all(len(t['choices'])==6 for t in detail['rows'])
    for d in dates:
        one=read(demo,start=d,end=d)
        assert one['daily'][0]['plans']['mixed_dynamic']['original']
    assert read(demo,budget=2)['summary']['mixed_dynamic']['cost']<=14
    assert read(demo,subject='甲国')['params']['subject']=='甲国'
    assert read(demo)==r


def test_http_csv_detail_and_navigation(demo):
    page=demo.get(ROOT)
    assert page.status_code==200 and '七天虚构数据' in page.text and '指标口径' in page.text
    assert page.text.count('<article class="task">')==15
    assert demo.get(ROOT+'?offset=15').text.count('<article class="task">')==9
    assert demo.get(ROOT+'?changed=1').text.count('<article class="task">')==4
    response=demo.get(API+'?format=csv')
    assert 'attachment' in response.headers['content-disposition']
    table=list(csv.reader(response.content.decode('utf-8-sig').splitlines()))
    assert len(table)==43 and all(len(row)==len(table[0]) for row in table)
    assert all(row[-1]==read_hash for read_hash in [read(demo)['fingerprint']] for row in table[1:])
    assert ROOT in demo.get(jb.ROOT).text


def test_bounds_missing_and_invalid(client):
    today=goals.local_day()
    result=read(client)
    assert not result['summary'] and not result['rows'] and len(result['excluded'])==7
    assert '这段时间还没有' in client.get(ROOT).text
    for params in [dict(start='2026-02-31'),dict(budget='0'),dict(budget='10001'),dict(mode='none'),
                   dict(end=(today+timedelta(days=1)).isoformat()),dict(start=(today-timedelta(days=31)).isoformat()),
                   dict(day=today.isoformat()),dict(day='oops'),dict(start=today.isoformat(),end='2000-01-01')]:
        assert client.get(API,params=params).status_code==422
    assert client.get(ROOT+'?start=bad').status_code==422
    assert client.post(API).status_code==405
    assert client.get(API+'?format=pdf').status_code==422


def test_no_current_data_or_future_countries(client,monkeypatch):
    core=client.app.state.wiki_core
    save(core,GROUP)
    day=goals.local_day()-timedelta(days=2)
    monkeypatch.setattr(goals,'local_day',lambda:day)
    monkeypatch.setattr(jb,'now',lambda:datetime.combine(day,datetime.min.time(),tzinfo=goals.ZONE).isoformat())
    assert post(client,get(client,budget=2)).status_code==303
    first=day.isoformat()
    before=read(client,start=first,end=first)
    assert len(before['rows'])==2 and before['available']==2
    day+=timedelta(days=1)
    save(core,dict(FOCUS,subjects='新国'))
    core.manual('新消息.md','# 新国实施新规','')
    assert post(client,get(client)).status_code==303
    after=read(client,start=first,end=first)
    assert after==before and '新国' not in json.dumps(after,ensure_ascii=False)
    assert client.get(API,params=dict(subject='新国')).status_code==422
    assert read(client)['daily'][0]==before['daily'][0]
    assert read(client)['daily'][1]['available']>before['available']
    def forbidden(*a,**kw):
        raise AssertionError('no live re-planning')
    monkeypatch.setattr(core.research_index,'read',forbidden)
    monkeypatch.setattr(jb,'_read',forbidden)
    assert read(client,start=first,end=first)==before


def test_replacement_rollback_clear_and_legacy(client,monkeypatch):
    core=client.app.state.wiki_core
    save(core,GROUP)
    r=get(client,budget=2)
    assert post(client,r).status_code==303
    previous=read(client)
    assert previous['daily'][0]['revision']==1 and len(previous['rows'])==2
    assert post(client,r).status_code==303 and read(client)==previous
    newer=get(client,budget=4)
    def fail(conn,*a,**kw):
        conn.execute(delete(R))
        raise RuntimeError('archive unavailable')
    with monkeypatch.context() as patch:
        patch.setattr(archive,'replace',fail)
        with pytest.raises(RuntimeError):
            jb.commit(core,newer['token'],newer['revision'],**newer['params'])
    assert read(client)==previous and get(client)['revision']==1
    assert post(client,newer).status_code==303 and post(client,r).status_code==409
    updated=read(client)
    assert updated['fingerprint']!=previous['fingerprint'] and updated['daily'][0]['revision']==2
    assert post(client,get(client),action='clear').status_code==303
    assert not read(client)['daily']
    with core.engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(R))==0
    assert post(client,get(client)).status_code==303
    with core.engine.begin() as conn:
        conn.execute(delete(R))
    legacy=read(client)
    assert legacy['excluded'][-1]['reason']=='legacy' and not legacy['summary']
    assert client.get('/api/wiki/research-budget/saved',params=dict(day=r['day'])).status_code==200
    assert '仅有原计划' in client.get(ROOT).text


@pytest.mark.parametrize('bad',['future','time','corrupt','revision','review'])
def test_invalid_or_future_information_is_quarantined(client,bad):
    core=client.app.state.wiki_core
    trade(core)
    edition(core,goals.local_day())
    assert post(client,get(client)).status_code==303
    assert read(client)['daily']
    with core.engine.begin() as conn:
        f=json.loads(zlib.decompress(conn.scalar(select(R.c.payload))))
        event=next(t['event'] for t in f['rows'] if 'event' in t)
        future=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()
        if bad=='future':
            event.update(observed=future,title='未来事件')
        if bad=='review':
            f['rows'][0]['assessed']=future
        if bad=='time':
            event['first']=future[:10]
        if bad=='revision':
            f['revision']+=1
        b=encode(f).encode()
        conn.execute(update(R).values(payload=b'bad' if bad=='corrupt' else zlib.compress(b),
                                      fingerprint=sha256(b).hexdigest()))
    blocked=read(client)
    assert blocked['excluded'][-1]['reason']=='invalid' and not blocked['rows']
    assert '未来事件' not in json.dumps(blocked,ensure_ascii=False)


def test_parameter_isolation_and_zero_selection(client):
    core=client.app.state.wiki_core
    save(core,GROUP)
    assert post(client,get(client)).status_code==303
    blocked=read(client,budget=1)
    assert all(t['cost']==0 and t['repeat_pct'] is None and t['backlog']==2
               for t in blocked['summary'].values())
    assert blocked['daily'][0]['original_params']['budget']==20
    assert get(client)['matches'] and get(client)['revision']==1
    assert not pl.preview(core)['count']


def test_transactional_database_capture(policy_database,tmp_path):
    app=create_app(db_url=policy_database,storage_root=str(tmp_path))
    c=TestClient(app)
    core=app.state.wiki_core
    try:
        app.state.wiki_inbox.scan()
        trade(core)
        save(core,GROUP)
        edition(core,goals.local_day(),count=5)
        assert post(c,get(c,budget=7)).status_code==303
        reads=[]
        def record(conn,cursor,stmt,params,context,many):
            if stmt.lstrip().upper().startswith('SELECT'):
                reads.append(stmt)
        event.listen(core.engine,'before_cursor_execute',record)
        r=read(c)
        event.remove(core.engine,'before_cursor_execute',record)
        assert len(reads)==1 and 'wiki_replay_day' in reads[0]
        assert r['daily'][0]['plans']['mixed_dynamic']['original']
        assert r['summary']['mixed_dynamic']['budget']==7
        assert sum('event' in t for t in r['rows'])==1
        page=c.get(ROOT)
        assert page.status_code==200 and 'data-area="wiki" aria-current="true"' in page.text
        assert '1.7.0' in page.text
        assert post(c,get(c),action='clear').status_code==303
        assert not read(c)['daily']
    finally:
        c.close()
        core.engine.dispose()


"""Research policy can change, while questions and their evidence remain untouched."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import re

import pytest
from sqlalchemy import update

from test_wiki93 import client
from news2douyin.server import wiki_goals as g, wiki_framework as fw, wiki_planning as pl

ROOT='/wiki/country-plan'
API='/api/wiki/country-plan'
GROUP=dict(scope='group',domain='工业体系',subjects='甲国、乙国',label='第一组',priority=3,target=1,days=90)
FOCUS=dict(scope='focus',domain='工业体系',subjects='甲国',priority=5,target=3,days=30)


def preview(client,data):
    r=client.post(ROOT+'/change',data=data)
    assert r.status_code==200,r.text[-500:]
    assert r.headers.get('cache-control')=='no-store'
    return dict(data,token=re.search('name="token" value="([a-f0-9]{64})"',r.text)[1])


def submit(client,data):
    params=preview(client,data)
    result=client.post(ROOT+'/change',data=params)
    assert result.status_code==200 and '规划已保存' in result.text
    return client.get(API).json()['rules'][0]


def cell(c,name='甲国',domain='工业体系'):
    return next(r for r in c.get(API).json()['cells'] if r['subject']==name and r['domain']==domain)


def save(core,params):
    v=g.preview(core,**params)
    return g.commit(core,v['token'],**params)


def test_no_side_effects_and_rule_history(client):
    assert '国别规划' in client.get('/wiki/atlas').text
    assert '国别规划' in client.get('/wiki/schedule').text
    args=preview(client,GROUP)
    assert client.get(API).json()['cells']==[]
    assert client.post(ROOT+'/change',data=args,headers={'origin':'https://example.net'}).status_code==403
    assert client.post(ROOT+'/change',data=dict(args,days=25)).status_code==409
    assert client.post(ROOT+'/change',data=args).status_code==200
    assert client.post(ROOT+'/change',data=args).status_code==409
    r=submit(client,FOCUS)
    row=cell(client)
    assert (row['priority'],row['target'],row['days'],row['state'])==(5,3,30,'empty')
    assert len(row['sources'])==2 and row['unregistered']==3
    assert cell(client,'乙国')['priority']==3
    assert '来自哪里' in client.get(ROOT+'/cell',params=dict(subject='甲国',domain='工业体系')).text
    old=dict(series=r['series'],action='retire',version=1)
    submit(client,old)
    assert (cell(client)['priority'],cell(client)['days'])==(3,90)
    assert client.post(ROOT+'/change',data=old).status_code==409
    submit(client,dict(series=r['series'],action='restore',version=2))
    assert cell(client)['priority']==5
    history=g.history(client.app.state.wiki_core,r['series'])
    assert [v['active'] for v in history]==[1,0,1]
    assert client.get('/api/wiki/schedule').json()['count']==0
    assert client.get('/api/wiki/atlas').json()['stats']['count']==0


def test_overlapping_groups_reordering_and_minimum(client):
    a=submit(client,dict(GROUP,target=3,days=60))
    b=submit(client,dict(GROUP,subjects='乙国，丙国',label='第二组',target=2,priority=4,days=90))
    submit(client,dict(FOCUS,subjects='乙国',target=1,priority=5,days=120))
    r=cell(client,'乙国')
    assert (r['priority'],r['target'],r['days'])==(5,3,60)
    change=dict(GROUP,series=a['series'],version=1,subjects='甲国,丁国',days=10)
    stale=preview(client,change)
    submit(client,dict(GROUP,series=b['series'],version=1,label='第二组',subjects='乙国、丙国',target=2,days=35))
    assert client.post(ROOT+'/change',data=stale).status_code==409
    submit(client,change)
    r=cell(client,'乙国')
    assert (r['priority'],r['target'],r['days'])==(5,2,35)
    assert cell(client,'丁国')['days']==10
    assert client.get(API).json()['cells'][0]['subject']=='乙国'
    assert client.post(ROOT+'/change',data=dict(change,version=2,domain='贸易政策')).status_code==422


def test_directory_and_custom_subject_separation(client):
    submit(client,dict(FOCUS,scope='directory',subjects='',priority=2,target=1))
    submit(client,dict(FOCUS,domain='财政部'))
    rows=client.get(API).json()['cells']
    assert len(rows)==len(g.directory())+1
    assert not any(c['subject']=='甲国' and c['domain']=='工业体系' for c in rows)
    assert all(r['subject'] in g.directory() for r in rows if r['domain']=='工业体系')
    assert '下一页' in client.get(ROOT).text
    assert '上一页' in client.get(ROOT+'?start=30').text
    assert '未规划' in client.get(ROOT,params=dict(search='巴西',domain='媒体关系')).text
    assert client.get(ROOT+'?domain=unknown').status_code==422
    assert client.get(ROOT+'?state=unknown').status_code==422
    member=fw.compound_names()[0]
    params=dict(GROUP,subjects=member+'、乙国、乙国')
    assert submit(client,params)['members']==[member,'乙国']


def test_invalid_inputs_and_escaped_notes(client):
    for changes in [dict(days=0),dict(days=3651),dict(priority=6),dict(target=0),dict(domain=''),
                    dict(scope='bad'),dict(label=''),dict(subjects='甲国、甲国'),dict(scope='focus')]:
        assert client.post(ROOT+'/change',data=dict(GROUP,**changes)).status_code==422
    assert client.get(ROOT+'/edit?series=unknown').status_code==404
    assert client.get(ROOT+'/edit?scope=invalid').status_code==422
    assert client.get(API).json()['rules']==[]
    r=submit(client,dict(FOCUS,note='<script>bad()</script>\r\n测试'))
    page=client.get(ROOT+'/edit?series='+r['series'])
    assert '&lt;script&gt;bad()&lt;/script&gt;' in page.text and '<script>bad()' not in page.text


def test_core_goals_require_verified_slots_and_no_overwrite(client):
    core=client.app.state.wiki_core
    assert set(fw.TEMPLATES)==set(g.DOMAINS)
    for d,slots in fw.TEMPLATES.items():
        assert set(n for _,n,_,_ in slots)=={1,2,3,4}
    save(core,FOCUS)
    url='/wiki/atlas/templates'
    def missing():
        r=client.get(url,params=dict(planned=1,subject='甲国',domain='工业体系'))
        return re.findall('name="slots"[^>]+value="([^"]+)"[^>]+checked',r.text)
    assert missing()==['industry-products','industry-links','industry-process']
    assert fw.apply_templates(core,'甲国',missing(),3,5)['added']==3
    assert not missing() and cell(client)['state']=='pending'
    core.manual('工业.md','甲国机电制造业。','')
    h=core.head('工业.md')
    fw.record(core,1,1,1,'产品已核对',[h.id])
    assert cell(client)['state']=='partial' and cell(client)['covered']==1
    fw.record(core,2,1,2,'供应关系已核对',[h.id])
    fw.record(core,3,1,3,'运作已核对',[h.id])
    assert cell(client)['state']=='met'
    before=fw.questions(core,core.research_index.read())
    rule=client.get(API).json()['rules'][0]
    submit(client,dict(FOCUS,series=rule['series'],version=1,target=4,priority=1))
    assert missing()==['industry-test']
    assert fw.questions(core,core.research_index.read())==before
    core.manual('工业.md','已更正。',h.digest)
    result=cell(client)
    assert result['state']=='review' and result['review']==3 and result['covered']==0
    assert '产品已核对' in client.get('/wiki/atlas/question/1').text


def test_shanghai_midnight_and_renewal_do_not_change_evidence(client,monkeypatch):
    core=client.app.state.wiki_core
    pl.save(core,dict(subject='甲国',domain='财政部',keywords='机构',title='负责人？',target=2,level=2))
    assert cell(client,domain='财政部')['state']=='unplanned'
    submit(client,dict(FOCUS,domain='财政部',target=2,days=2))
    assert cell(client,domain='财政部')['state']=='pending'
    core.manual('记录.md','甲国财政部机构说明','')
    version=core.head('记录.md').id
    key=fw.record(core,1,1,2,'核对过的任命记录',[version])
    with core.engine.begin() as conn:
        conn.execute(update(fw.V).where(fw.V.c.id==key).values(created='2026-03-01T16:01:00+00:00'))
    def check(day):
        return g.board(core,today=date(2026,3,day))['cells']['甲国','财政部']
    assert check(3)['state']=='met' and check(3)['due']=='2026-03-04'
    assert check(4)['state']=='review' and check(4)['checks'][0]['reason']=='复核周期已到'
    assert client.get('/api/wiki/atlas').json()['stats']['met']==1
    new=fw.record(core,1,2,2,'重新核对',[version])
    with core.engine.begin() as conn:
        conn.execute(update(fw.V).where(fw.V.c.id==new).values(created='2026-03-04T02:00:00+00:00'))
    assert check(4)['state']=='met' and check(4)['due']=='2026-03-06'
    assert '核对过的任命记录' in client.get('/wiki/atlas/question/1').text


def test_concurrent_preview_and_same_record_updates(client):
    core=client.app.state.wiki_core
    def race(arguments):
        t=g.preview(core,**arguments)
        def apply(_):
            try:
                return bool(g.commit(core,t['token'],**arguments))
            except FileExistsError:
                return False
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(apply,range(2)))==[False,True]
        return t['row']['series']
    k=race(GROUP)
    race(dict(GROUP,series=k,version=1,days=15))
    assert len(g.history(core,k))==2


def test_completed_high_priority_does_not_hide_unstarted_department(client):
    core=client.app.state.wiki_core
    save(core,dict(FOCUS,target=1))
    save(core,dict(FOCUS,domain='工业部',priority=3,target=4))
    fw.apply_templates(core,'甲国',['industry-products'],1,5)
    core.manual('工业.md','甲国主要产业','')
    fw.record(core,1,1,1,'核对过的产品',[core.head('工业.md').id])
    rows=g.matrix(g.board(core))['rows']
    assert rows[0]['best']['domain']=='工业部'
    assert cell(client)['state']=='met'
    html=client.get('/wiki/schedule',params=dict(subject='甲国',domain='工业部',target=4,priority=3,create=1)).text
    assert re.search(r'name="target"[^>]+value="4"',html)
    assert re.search(r'name="priority"[^>]+value="3"',html)
    assert client.get('/api/wiki/schedule').json()['count']==1

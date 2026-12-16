"""Contract checks for mixed templates, manual assessments and evidence lifecycle."""
import re
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_wiki93 import client, submit, deliver
from test_wiki_withdraw import preview as withdrawal
from news2douyin.server import wiki_framework as fw, wiki_planning as planning

ROOT='/wiki/atlas'
TPL=ROOT+'/templates'
Q=ROOT+'/question/'
BATCH=dict(subjects='甲国、乙国,甲国',slots=['gov-agencies','trade-scope','trade-roles','trade-impact'],depth=2,priority=4)


def init(c):
    core=c.app.state.wiki_core
    assert c.post(TPL,data=BATCH).status_code==200
    return core


def matrix(c):
    return c.get('/api/wiki/atlas').json()


def questions(core):
    return fw.questions(core,core.research_index.read())


def question(core,code='trade-roles',subject='甲国'):
    return next(q for q in questions(core) if q['code']==code and q['subject']==subject)


def confirm(c,q,refs,level=1,note='逐页核对'):
    return c.post(Q+str(q['id']),data=dict(version=q['version'],refs=refs,note=note,level=level))


def test_country_directory_templates_and_scoped_questions(client):
    c=client
    assert '从一个国家开始' in c.get(ROOT).text
    assert '巴西' in c.get(TPL).text
    core=init(c)
    assert len(questions(core))==6
    m=matrix(c)
    assert m['stats']==dict(count=6,met=0,missing=6,level=0,stale=0,target=8,pct=0)
    assert m['rows'][0]['cells']['贸易政策']['target']==3
    assert c.get('/api/wiki/schedule').json()['count']==6
    assert c.post(TPL,data=BATCH).status_code==200
    assert len(questions(core))==6
    assert len([r for r in questions(core) if r['subject']=='甲国'])==3
    assert '谁决定税率' in c.get(ROOT+'/cell',params={'subject':'甲国','domain':'贸易政策'}).text
    assert '主管经济' not in c.get(ROOT+'/cell',params={'subject':'甲国','domain':'贸易政策'}).text
    assert c.get(ROOT,params=dict(domain='缺少')).status_code==422
    assert '乙国</a>' not in c.get(ROOT,params=dict(search='甲国')).text
    assert '已达标问题' in c.get(ROOT,params=dict(gaps=1)).text


def test_reapplying_after_local_edit_and_existing_question(client):
    c=client
    core=c.app.state.wiki_core
    code,_,title,_=fw.TEMPLATES['政府机构'][0]
    key=planning.save(core,dict(subject='甲国',domain='政府机构',title=title,keywords='进口',level=2))
    init(c)
    q=question(core,code)
    assert q['id']==key and q['coverage']=='declared' and q['confirmed']==0
    assert q['priority']==3 and q['keywords']=='进口'
    planning.save(core,dict(subject='甲国',domain='政府机构',title='本地问题',keywords='测试资料'),key=key,version=q['version'])
    assert c.post(TPL,data=BATCH).status_code==200
    assert question(core,code)['title']=='本地问题'
    assert len(questions(core))==6


def test_apply_is_atomic_and_validated(client):
    c=client
    for changes in (dict(subjects=''),dict(subjects='甲国,乙'),dict(slots=['invalid']),dict(slots=[]),
                    dict(subjects=','.join(str(i)+'国别' for i in range(21))),dict(slots=['trade-impact'])):
        assert c.post(TPL,data={**BATCH,**changes}).status_code==422
    assert c.post(TPL,data=BATCH,headers={'origin':'https://example.org'}).status_code==403
    assert matrix(c)['stats']['count']==0


def test_confirm_exact_versions_and_resume_after_stale_evidence(client):
    c=client
    core=init(c)
    q=question(core)
    core.manual('甲.md','# 甲国关税','')
    core.manual('乙.md','# 海关执行','')
    a=core.head('甲.md')
    b=core.head('乙.md')
    assert q['coverage']=='missing'
    assert matrix(c)['stats']['level']==0
    assert confirm(c,q,[a.id,b.id],2,'<script>核对</script>').status_code==200
    assert confirm(c,q,[a.id],2).status_code==409
    assert matrix(c)['stats']['met']==1 and matrix(c)['stats']['pct']==25
    assert question(core)['coverage']=='met'
    core.manual('乙.md','# 海关修订',b.digest)
    current=question(core)
    assert current['coverage']=='stale' and current['confirmed']==0 and current['gap']==2
    assert matrix(c)['stats']['stale']==1 and matrix(c)['stats']['pct']==0
    assert '需复核' in c.get('/wiki/schedule').text
    record=next(r for r in planning.preview(core)['rows'] if r['id']==q['id'])
    assert record['factors']['知识缺口']==20
    assert confirm(c,current,[a.id,b.id],2).status_code==409
    new=core.head('乙.md')
    assert confirm(c,current,[a.id,new.id],1).status_code==200
    assert question(core)['coverage']=='partial'
    text=c.get(Q+str(q['id'])).text
    assert '<script>核对</script>' not in text and '核对历史 · 2' in text
    assert f'/wiki/version/{b.id}' in text
    assert confirm(c,question(core),[],0).status_code==200
    assert question(core)['coverage']=='missing' and matrix(c)['stats']['level']==0


def test_reject_stale_form_foreign_origin_invalid_notes_and_unsynced_files(client):
    c=client
    core=init(c)
    q=question(core)
    core.manual('附件.md','附件','')
    v=core.head('附件.md')
    assert c.post(Q+str(q['id']),data=dict(version=1,level=1,note='测试',refs=[v.id]),
                  headers={'sec-fetch-site':'cross-site'}).status_code==403
    for refs,level,note in (([],1,'已检查'),([v.id],3,'已检查'),([v.id],1,'   ')):
        assert confirm(c,q,refs,level,note).status_code==422
    assert confirm(c,q,[999999]).status_code==409
    (core.root/'附件.md').write_text('刚修改了',encoding='utf8')
    assert confirm(c,q,[v.id]).status_code==409
    assert '核对历史 · 0' in c.get(Q+str(q['id'])).text
    assert c.get(Q+'9999').status_code==404


def test_withdrawn_evidence_requires_review_and_pending_never_counts(client):
    c=client
    core=init(c)
    q=question(core)
    job=submit(c)
    deliver(job,[dict(path='新.md',body='甲国关税',base=''),dict(path='未决.md',body='甲国关税',base='',reason='待查')])
    c.app.state.wiki_inbox.scan()
    h=core.head('新.md')
    assert '未决.md' not in c.get(Q+str(q['id'])).text
    assert confirm(c,q,[h.id],2).status_code==200
    url,data=withdrawal(c,job)
    assert c.post(url,data=data).status_code==200
    assert question(core)['coverage']=='stale' and matrix(c)['stats']['met']==0
    assert '当前版本不可用' in c.get(Q+str(q['id'])).text
    assert c.get('/wiki/version/'+str(h.id)).status_code==200
    assert confirm(c,question(core),[h.id]).status_code==409
    assert confirm(c,question(core),[core.head('新.md').id]).status_code==409


def test_simultaneous_confirmation_is_version_checked(client):
    core=init(client)
    q=question(core)
    core.manual('并发.md','并发','')
    v=core.head('并发.md')
    def send(n):
        try:
            fw.record(core,q['id'],q['version'],1,'测试'+str(n),[v.id])
            return True
        except FileExistsError:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send,[1,2]))==[False,True]


def test_subject_change_prevents_silent_transfer_of_assessment(client):
    core=init(client)
    q=question(core)
    core.manual('源.md','贸易资料','')
    confirm(client,q,[core.head('源.md').id],2)
    planning.save(core,dict(subject='丙国',domain=q['domain'],title=q['title'],keywords='甲国 关税'),
                  q['id'],q['version']+1)
    assert question(core,subject='丙国')['coverage']=='stale'


def test_reader_preserves_wikilinks_crosslinks_and_scope(client):
    c=client
    core=init(c)
    core.manual('甲国/港口.md','# 港口\n甲国海关 [[决定书]]','')
    core.manual('乙国/港口.md','# 港口\n乙国海关','')
    core.manual('公告/通告.md','# 决定书\n甲国关税 [[港口]] [[甲国/港口.md|明确指向]] [[缺页]]\n\n'
                '[运输](../甲国/港口.md) [非页面](../../outside.md) [恶意](javascript:alert(2))\n<script>alert(3)</script>','')
    v=core.head('公告/通告.md')
    q=question(core)
    confirm(c,q,[v.id])
    params=dict(question=q['id'],path=v.path)
    text=c.get('/wiki/reader',params=params).text
    prose=re.search(r'<article.*?</article>',text,re.S)[0]
    assert '明确指向' in prose and 'question='+str(q['id']) in prose
    assert '<script>alert' not in text and 'javascript:' not in prose and 'outside.md' not in prose
    assert '带此页去核对' in text and '引用此页的问题' in text
    assert '同名待选' in text and '尚未建页' in text
    assert '反向链接 · 1' in text
    assert '2 个同名页面' in c.get('/wiki/reader',params=dict(alias='港口')).text
    assert '乙国/港口.md' not in c.get('/wiki/reader',params=dict(subject='甲国',domain='贸易政策')).text
    assert '乙国/港口.md' in c.get('/wiki/reader',params=dict(folder='乙国')).text
    assert '已移走或尚未同步' in c.get('/wiki/reader',params=dict(path='../a.md')).text
    assert c.get('/wiki/reader?question=987654').status_code==404


def test_all_routes_on_main_workspace(tmp_path):
    from fastapi.testclient import TestClient
    from news2douyin.server.app import create_app
    app=create_app(db_url='sqlite:///'+str(tmp_path/'main.sqlite'),storage_root=str(tmp_path/'data'))
    c=TestClient(app)
    try:
        core=init(c)
        core.manual('测试.md','甲国关税','')
        for path in (ROOT,TPL,'/wiki/reader',ROOT+'/cell?subject=甲国&domain=贸易政策',Q+'1'):
            res=c.get(path)
            assert res.status_code==200 and 'data-area="wiki" aria-current="true"' in res.text
    finally:
        c.close()
        app.state.engine.dispose()


def test_every_country_name_can_use_templates(client):
    from news2douyin.server.countries import directory_context
    names=[r['zh'] for r in directory_context()['countries']]
    core=client.app.state.wiki_core
    for start in range(0,len(names),20):
        batch=names[start:start+20]
        result=fw.apply_templates(core,'、'.join(batch),['trade-doc'],1,3)
        assert result['subjects']==batch
        assert result['added']==len(batch)
    assert len(questions(core))==len(names)
    core.manual('刚果.md','# 刚果（金）关税','')
    snapshot=core.research_index.read()
    for name in ('刚果（布）','刚果（金）'):
        q=question(core,'trade-doc',name)
        assert len(planning.matches(snapshot,q['keywords']))==int(name=='刚果（金）')


def test_find_other_evidence_without_losing_question(client):
    core=init(client)
    q=question(core)
    core.manual('甲/来源.md','# 来源\n甲国关税 [[来源]]','')
    core.manual('乙/来源.md','# 来源\n独立报道','')
    url='/wiki/reader'
    page=client.get(url,params=dict(question=q['id'])).text
    assert 'name="question" value="'+str(q['id'])+'"' in page
    assert '乙/来源.md' not in page
    assert '2 个同名页面' in client.get(url,params=dict(question=q['id'],alias='来源')).text
    found=client.get(url,params=dict(search='独立报道',question=q['id'])).text
    assert '乙/来源.md' in found and Q+str(q['id'])+'?pick=' in found

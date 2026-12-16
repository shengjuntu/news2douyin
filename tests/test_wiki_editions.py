"""Cross-country trials must not change earlier answers or silently create work."""
from concurrent.futures import ThreadPoolExecutor
import json
import re

import pytest
from sqlalchemy import select
from test_wiki93 import client
from test_wiki_claims import evidence, items, decide
from news2douyin.server import wiki_editions as ed, wiki_framework as fw, wiki_planning as pl, wiki_claims as claims

URL='/wiki/claims/templates/1/trial'
ALL='甲国、乙国、丙国'
TITLE='由谁签发原产地证明？'
CHANGE=dict(mode='revise',title='由谁核验电子证书？',terms='核验 电子证书',target=3)


def seed(client):
    core=client.app.state.wiki_core
    pl.save(core,dict(subject='甲国',domain='贸易政策',title=TITLE,keywords='甲国 签发',target=2))
    core.manual('甲.md','# 签发办法\n甲国海关签发原产地证明。','')
    core.manual('乙.md','乙国由商会签发。','')
    core.manual('核验.md','乙国海关核验电子证书。','')
    fw.record(core,1,1,2,'甲国海关签发',[core.head('甲.md').id])
    fw.suggest(core,1,2,TITLE,'签发 原产地','不同国家主体可能不同。')
    return core


def preview(client,**kwargs):
    r=client.get(URL,params=dict(dict(subjects=ALL),**kwargs))
    assert r.status_code==200,r.text[-500:]
    assert r.headers['cache-control']=='no-store'
    token=re.search('name="token" value="([a-f0-9]{64})"',r.text)[1]
    return dict(dict(subjects=ALL,note='已核对',token=token),**kwargs)


def post(client,choice,**kwargs):
    params=preview(client,mode=choice,**kwargs)
    r=client.post(URL,data=dict(params,choice=choice))
    assert r.status_code==200,r.text[-500:]
    return r


def questions(core):
    return fw.questions(core,core.research_index.read())


def test_read_only_trial_local_rule_and_no_implicit_approvals(client):
    core=seed(client)
    before=questions(core)
    t=ed.trial(core,1,subjects=ALL+',甲国')
    assert [r['count'] for r in t['rows']]==[1,1,0]
    assert [r['can_add'] for r in t['rows']]==[False,True,True]
    assert t['rows'][1]['samples'][0]['version']==core.head('乙.md').id
    assert t['rows'][0]['question'].id==1
    assert t['rows'][0]['samples'][0]['excerpt']=='甲国海关签发原产地证明。'
    assert t['impact']['matched']==2
    assert t['rows'][1]['fields']['keywords']=='乙国 签发,乙国 原产地'
    data=dict(preview(client,mode='publish'),choice='dismiss')
    assert questions(core)==before
    assert client.post(URL,data=data,headers={'origin':'https://example.net'}).status_code==403
    assert client.post(URL,data=dict(data,note='  ')).status_code==422
    assert '已决定仅保留本地问题' in client.post(URL,data=data).text
    assert client.post(URL,data=data).status_code==409
    assert questions(core)==before and fw.templates_for(core)==fw.TEMPLATES
    assert fw.suggest(core,1,2,TITLE,'签发','新提案')==2


def test_publish_apply_revive_and_preserve_cross_batch_posting(client):
    core=seed(client)
    post(client,'publish')
    assert len(questions(core))==1
    args=dict(preview(client,mode='use'),choice='apply',priority=5)
    for selected in ([],['甲国'],['乙国','丁国']):
        assert client.post(URL,data=dict(args,selected=selected)).status_code==422
    assert len(questions(core))==1
    data=dict(args,selected=['乙国','乙国'])
    assert client.post(URL,data=data).status_code==200
    assert client.post(URL,data=data).status_code==409
    a,b=questions(core)
    b=next(x for x in (a,b) if x['subject']=='乙国')
    assert (b['priority'],b['target'],b['level'],b['refs'])==(5,2,0,[])
    assert b['keywords']=='乙国 签发,乙国 原产地'
    qid=b['id']
    pl.save(core,dict(subject='乙国',domain='贸易政策',title='当地由哪个商会签发？',keywords='商会',target=2),qid,1)
    doc=core.head('乙.md')
    claims.submit(core,qid,2,[evidence(doc,entity='乙国',predicate='签发机构',value='商会')])
    decision=decide(core,items(core)[0],[1])
    claims.post(core,qid,2,[decision],2,'乙国的结论由原文过账')
    before=questions(core)
    trial=ed.trial(core,1,subjects=ALL,**CHANGE)
    assert (trial['rows'][1]['added'],trial['rows'][1]['lost'])==(1,1)
    assert trial['impact']['protected']==1
    assert not trial['rows'][1]['can_add']
    params=preview(client,**CHANGE)
    assert client.post(URL,data=dict(params,choice='revise',target=2)).status_code==409
    assert client.post(URL,data=dict(params,choice='revise')).status_code==200
    assert questions(core)==before
    assert fw.apply_templates(core,'乙国',['local-1'],4,3)['kept']==1
    assert fw.apply_templates(core,'丙国',['local-1'],4,3)['added']==1
    after=questions(core)
    assert next(q for q in after if q['subject']=='丙国')['title']==CHANGE['title']
    cell=client.get('/wiki/atlas/cell',params=dict(subject='丙国',domain='贸易政策'))
    assert '来源模板 · 第 2 版' in cell.text
    post(client,'rollback',origin=1)
    assert questions(core)==after
    assert fw.templates_for(core)['贸易政策'][-1][2]==TITLE
    post(client,'pause')
    assert fw.templates_for(core)==fw.TEMPLATES
    with pytest.raises(ValueError):
        fw.apply_templates(core,'甲国',['local-1'],4,3)
    post(client,'restore',origin=2)
    assert questions(core)==after
    h=ed.trial(core,1,subjects=ALL)['history']
    assert [v['action'] for v in h]==['restore','pause','rollback','revise','publish']
    assert h[0]['title']==CHANGE['title'] and h[2]['origin']==1
    assert h[4]['trial']['rows'][1]['examples']==[doc.id]
    assert items(core)[0]['state']=='accepted'
    assert '乙国的结论由原文过账' in client.get('/wiki/atlas/question/'+str(qid)).text


def test_stale_evidence_scoped_changes_and_competing_edits(client):
    core=seed(client)
    args=dict(preview(client,mode='publish'),choice='publish')
    assert client.post(URL,data=dict(args,subjects='丁国')).status_code==409
    core.manual('乙.md','乙国另有规定。',core.head('乙.md').digest)
    assert client.post(URL,data=args).status_code==409
    args=dict(preview(client,mode='publish'),choice='publish')
    core.manual('无关.md','天气晴朗。','')
    assert client.post(URL,data=args).status_code==200
    args=preview(client,**CHANGE)
    fw.record(core,1,2,1,'需补充材料',[core.head('甲.md').id])
    assert client.post(URL,data=dict(args,choice='revise')).status_code==409
    t=ed.trial(core,1,subjects=ALL,**CHANGE)
    def race(_):
        try:
            ed.commit(core,1,t['token'],'revise','并发',subjects=ALL,**CHANGE)
            return True
        except (ValueError,FileExistsError):
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(race,range(2)))==[False,True]
    assert ed.trial(core,1)['number']==2


def test_legacy_template_migration_optimistic_catalog_and_no_local_takeover(client):
    core=seed(client)
    fw.rule_template(core,1,'accepted','原版的意见')
    data=dict(subjects='甲国、乙国',slots=['local-1'],depth=4,editions=json.dumps({'local-1':1}))
    assert client.post('/wiki/atlas/templates',data=data).status_code==200
    assert next(q for q in questions(core) if q['subject']=='甲国')['code'] is None
    original=questions(core)
    args=preview(client,**CHANGE)
    assert client.post(URL,data=dict(args,choice='revise')).status_code==200
    r=client.post('/wiki/atlas/templates',data=dict(data,subjects='丁国'))
    assert r.status_code==409 and '模板版本已变化' in r.text
    assert questions(core)==original
    post(client,'rollback',origin=1)
    assert questions(core)==original
    with core.engine.connect() as conn:
        old=conn.execute(select(fw.E).where(fw.E.c.number==1)).mappings().one()
    assert old.note=='原版的意见' and old.action=='legacy' and old.title==TITLE


def test_invalid_trials_and_colliding_titles(client):
    core=seed(client)
    assert client.get('/wiki/claims/templates/999/trial').status_code==404
    assert client.get(URL,params={'subjects':','.join('国家'+str(x) for x in range(21))}).status_code==422
    post(client,'publish')
    for bad in [dict(terms='税'),dict(terms='核验，编号'),dict(title='甲国税率'),dict(target=5),
                dict(title=fw.TEMPLATES['贸易政策'][0][2]),dict(title=TITLE,terms='签发 原产地',target=2)]:
        r=client.get(URL,params=dict(CHANGE,**bad))
        assert r.status_code==422 and 'id="decision"' not in r.text
    assert client.get(URL,params=dict(mode='rollback',origin=100)).status_code==422
    data=preview(client,**CHANGE)
    assert client.post(URL,data=dict(data,choice='revise')).status_code==200
    fw.suggest(core,1,2,TITLE,'签发','新问题占用旧标题')
    assert client.get(URL,params=dict(mode='rollback',origin=1)).status_code==422
    assert ed.trial(core,1)['number']==2


def test_shared_pages_distinct_counts_and_rejection_receipt(client):
    core=seed(client)
    core.manual('共同通告.md','甲国、乙国均可签发。','')
    t=ed.trial(core,1,subjects=ALL)
    assert t['impact']['matched']==2
    assert t['impact']['pages']==3 and t['impact']['shared']==1
    assert [r['shared'] for r in t['rows']]==[1,1,0]
    assert '同时匹配多个对象' in client.get(URL,params=dict(subjects=ALL)).text
    args=preview(client,mode='publish')
    assert client.post(URL,data=dict(args,choice='dismiss')).status_code==200
    view=ed.trial(core,1)
    assert view['history']==[] and view['number']==0
    assert view['rejection']['trial']['shared']==1
    assert '审核时试填了 3 个对象' in client.get(URL).text
    assert fw.templates_for(core)==fw.TEMPLATES


def test_trial_and_promoted_apply_preserve_v1_branch_lineage(client):
    from news2douyin.server import wiki_branches as br
    core=seed(client)
    key=br.propose(core,1,2,'由谁核验电子证书？','甲国 核验',2,'需要了解核验流程',
                   [dict(version=core.head('甲.md').id,quote='甲国海关签发原产地证明。')])
    with core.engine.connect() as conn:
        r=conn.execute(select(br.B)).mappings().one()
        token=br._token(r,br.locked_question(conn,1))
    child=br.decide(core,r.id,token,'accept','先在本地建题',r.title,r.keywords,2)
    assert fw.suggest(core,child,1,r.title,'核验','比较各国核验制度')==2
    t=ed.trial(core,2,subjects=ALL)
    assert t['source'].id==child
    ed.commit(core,2,t['token'],'publish','审核通过',subjects=ALL)
    res=fw.apply_templates(core,ALL,['local-2'],3,3,{'local-2':1})
    assert res['kept']==1 and res['added']==2
    assert '建题依据' in client.get('/wiki/atlas/question/'+str(child)).text
    assert next(q for q in questions(core) if q['id']==child)['code'] is None

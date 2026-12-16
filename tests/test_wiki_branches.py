"""One release, one boundary: discovery may suggest, only a human can register."""
from concurrent.futures import ThreadPoolExecutor
import re
from test_wiki93 import client, submit, deliver
from test_wiki_withdraw import preview as withdrawal
from test_wiki_mcp import preview as mcp_client, rpc, tool, READ, WRITE
from news2douyin.server import wiki_branches as br, wiki_planning as pl, wiki_framework as fw

BASE='/wiki/branches'
PARENT=dict(subject='甲国',domain='贸易政策',title='税率由谁决定？',keywords='甲国 税率',priority=4)


def seed(c):
    core=c.app.state.wiki_core
    assert pl.save(core,PARENT)==1
    return core


def page(core,name='通告.md',body='甲国调整税率，见 [[税则授权书]]。',**kwargs):
    core.manual(name,body,'',**kwargs)
    return core.head(name)


def rows(core,key=1):
    return br.listing(core,key,0,50)['items']


def token(c,key=1):
    result=c.get(f'{BASE}/{key}')
    assert result.status_code==200
    return re.search('name="token" value="([a-f0-9]{64})"',result.text)[1]


def request_data(c):
    return dict(token=token(c),choice='accept',note='补充职责分工的材料',
                title='谁签发税则授权书？',keywords='甲国 授权书',target=2)


def agents(r,**extra):
    return dict(dict(question_id=1,question_version=1,title='谁负责起草？',keywords='起草',
                     reason='原文只写了结果，尚未明确谁起草。',target=2,
                     evidence=[dict(version=r.id,quote='甲国调整税率')]),**extra)


def test_same_gap_across_documents_once_and_local_only(client):
    c=client
    core=seed(c)
    pl.save(core,dict(PARENT,subject='乙国',keywords='乙国 税率'))
    page(core)
    page(core,'职能.md','甲国税率变化，详见[[税则授权书|相关文件]]和[[税则授权书]]。')
    page(core,'别国.md','乙国税率，见[[外部文件]]。')
    page(core,'执行.md','甲国税率按申报时间执行。',details=dict(relations=[
         dict(kind='依据',target='税则授权书',note='主管机关文件')]))
    assert '选择父问题' in c.get(BASE).text
    assert '研究分支' in c.get('/wiki/atlas').text
    assert c.get(BASE+'?q=1').status_code==200 and rows(core)==[]
    for i in (1,0):
        response=c.post(BASE+'/scan/1',data={'version':1})
        assert f'新增或更新 {i} 项提议' in response.text
    r,=rows(core)
    assert len(set(r['versions']))==3
    assert '关系 · 依据' in c.get(r['href']).text
    assert len(fw.questions(core,core.research_index.read()))==2
    data=request_data(c)
    assert c.post(r['href'],data=data).status_code==200
    assert c.post(r['href'],data=data).status_code==409
    assert br.scan(core,1,1)['changed']==0
    q=next(r for r in fw.questions(core,core.research_index.read()) if r['id']==3)
    assert (q['subject'],q['domain'],q['priority'],q['target'],q['level'])==('甲国','贸易政策',4,2,0)
    assert q['lane']=='gap' and q['code'] is None and q['coverage']=='missing'
    assert fw.templates_for(core)==fw.TEMPLATES  # Local branches never change the catalogue.
    assert rows(core,2)==[] and rows(core)[0]['child_id']==3
    assert '建题依据' in c.get('/wiki/atlas/question/3').text
    assert '上一级' in c.get(BASE+'?q=3').text
    assert '建题依据' in c.get('/wiki/atlas/cell?subject=甲国&domain=贸易政策').text
    assert br.scan(core,3,1)['changed']==0
    assert c.get('/api/wiki/schedule').json()['count']==3


def test_ignore_ambiguity_code_fences_existing_pages_and_unapproved_drafts(client):
    core=seed(client)
    page(core,'甲/港口.md','# 港口')
    page(core,'乙/港口.md','# 港口')
    page(core,'已存在.md','# 已存在')
    page(core,'规则.md','甲国税率 [[港口]] [[已存在]]\n```\n[[样例]]\n```')
    job=submit(client)
    deliver(job,[dict(path='未审.md',body='甲国税率 [[待审]]',base='',reason='有争议')])
    client.app.state.wiki_inbox.scan()
    summary=br.scan(core,1,1)
    assert summary['ambiguous']==1 and summary['targets']==0 and not rows(core)


def test_no_auto_approval_when_edited_or_link_filled(client):
    core=seed(client)
    doc=page(core)
    br.scan(core,1,1)
    saved=request_data(client)
    core.manual(doc.path,'甲国税率新版本 [[税则授权书]]。',doc.digest)
    assert rows(core)[0]['state']=='stale'
    assert client.post(BASE+'/1',data=saved).status_code==409
    assert br.scan(core,1,1)['changed']==1
    assert len(rows(core))==1 and rows(core)[0]['state']=='pending'
    assert client.post(BASE+'/1',data=saved).status_code==409
    updated=request_data(client)
    page(core,'税则授权书.md','# 正式材料')
    assert client.post(BASE+'/1',data=updated).status_code==409
    assert '目标页已补齐' in client.get(BASE+'/1').text
    assert pl.preview(core)['count']==1


def test_rescan_after_keyword_change_and_parent_identity_protection(client):
    core=seed(client)
    page(core)
    br.scan(core,1,1)
    pl.save(core,dict(PARENT,keywords='甲国 调整'),1,1)
    assert rows(core)[0]['state']=='stale'
    assert client.post(BASE+'/scan/1',data={'version':1}).status_code==409
    assert br.scan(core,1,2)['changed']==1
    data=request_data(client)
    pl.save(core,dict(PARENT,subject='丙国'),1,2)
    assert client.post(BASE+'/1',data=data).status_code==409
    assert rows(core)[0]['state']=='stale'


def test_rejection_not_revived_by_identical_input_and_new_source_allows_recheck(client):
    core=seed(client)
    page(core)
    br.scan(core,1,1)
    response=client.post(BASE+'/1',data=dict(token=token(client),choice='dismiss',note='没有价值'))
    assert response.status_code==200
    assert br.scan(core,1,1)['changed']==0
    page(core,'新增.md')
    assert br.scan(core,1,1)['changed']==1
    assert [r['state'] for r in rows(core)]==['pending','dismissed']
    assert '没有价值' in client.get(BASE+'/1').text
    assert pl.preview(core)['count']==1


def test_concurrent_scan_and_decision_and_validation(client):
    core=seed(client)
    page(core)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _:br.scan(core,1,1)['changed'],range(2)))==[0,1]
    form=request_data(client)
    for changes in (dict(title=PARENT['title']),dict(keywords='甲'),dict(target=5),dict(note='  ')):
        assert client.post(BASE+'/1',data={**form,**changes}).status_code==422
    assert client.post(BASE+'/1',data=form,headers={'origin':'https://example.net'}).status_code==403
    assert client.post(BASE+'/scan/1',data={'version':1},headers={'sec-fetch-site':'cross-site'}).status_code==403
    def race(n):
        try:
            br.decide(core,1,**dict(form,title=f'并发测试 {n}'))
            return True
        except FileExistsError:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(race,range(2)))==[False,True]
    assert pl.preview(core)['count']==2


def test_agent_provenance_after_real_withdrawal(client):
    core=seed(client)
    job=submit(client)
    deliver(job,[dict(path='来源.md',body='甲国调整税率',base='')])
    client.app.state.wiki_inbox.scan()
    r=core.head('来源.md')
    one=br.propose(core,**agents(r))
    two=br.propose(core,**agents(r,title='是否有生效期限？'))
    assert client.post(one['href'],data=request_data(client)).status_code==200
    url,data=withdrawal(client,job)
    assert client.post(url,data=data).status_code==200
    assert [i['state'] for i in rows(core)]==['stale','accepted']
    assert '子问题仍可独立研究' in client.get(one['href']).text
    assert '采纳并建题' not in client.get(two['href']).text
    assert client.get('/wiki/version/'+str(r.id)).status_code==200
    assert pl.preview(core)['count']==2


def test_mcp_can_only_propose_current_and_replay_safe(tmp_path,monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_MCP_TOKEN',READ)
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_MCP_PROPOSE_TOKEN',WRITE)
    c=mcp_client(tmp_path)
    try:
        core=seed(c)
        r=page(core,body='🚢甲国调整税率，甲国调整税率')
        name='wiki_propose_branch'
        args=agents(r)
        assert rpc(c,'tools/call',dict(name=name,arguments=args)).json()['error']['code']==-32602
        tool(c,name,args,WRITE,True)
        args['evidence'][0]['start']=1
        for changes in (dict(question_version=3),dict(evidence=[]),dict(evidence=[dict(version=r.id,quote='编造')]),
                        dict(subject='偷换对象'),dict(title=PARENT['title'])):
            tool(c,name,{**args,**changes},WRITE,True)
        assert tool(c,name,args,WRITE)['added']
        assert not tool(c,name,args,WRITE)['added']
        one,=tool(c,'wiki_branches',dict(question_id=1))['items']
        assert one['actor']=='agent' and one['state']=='pending'
        assert rpc(c,'tools/call',dict(name='wiki_approve_branch'),token=WRITE).json()['error']['code']==-32602
        assert pl.preview(core)['count']==1
        (core.root/'通告.md').write_text('未同步',encoding='utf-8')
        assert rows(core)[0]['state']=='stale'
        tool(c,name,args,WRITE,True)
    finally:
        c.close()
        core.engine.dispose()


def test_bounded_scan_and_pagination(client):
    core=seed(client)
    page(core,body='甲国税率 '+''.join(f'[[文件{i:03d}]]' for i in range(56)))
    assert br.scan(core,1,1)['changed']==50
    assert br.scan(core,1,1)['changed']==6
    assert br.scan(core,1,1)['changed']==0
    assert '下一页' in client.get(BASE).text
    assert '上一页' in client.get(BASE+'?start=50').text
    assert len(rows(core))==50
    assert client.get(BASE+'?q=99999').status_code==404
    assert client.get(BASE+'/99999').status_code==404


def test_suggested_terms_isolate_parent_country_and_preserve_pending_archive(client):
    core=seed(client)
    page(core)
    page(core,'另一个市场.md','乙国的税则授权书')
    assert br.scan(core,1,1)['changed']==1
    assert 'value="甲国 税则授权书"' in client.get(BASE+'/1').text
    form=dict(request_data(client),keywords='甲国 税则授权书')
    assert client.post(BASE+'/1',data=form).status_code==200
    title='谁核准甲国的关税？'
    pl.save(core,dict(PARENT,title=title,keywords='甲国 税则授权书'),2,1)
    assert br.scan(core,1,1)['changed']==0
    assert rows(core)[0]['title']==form['title']
    assert title in client.get(BASE+'/1').text
    row=next(i for i in pl.preview(core)['rows'] if i['id']==2)
    assert row['matched']==1

"""Cross-batch claim and question lifecycle over live SQLite / FastAPI."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_wiki93 import client, submit, deliver
from test_wiki_withdraw import preview
from test_wiki_mcp import preview as mcp_client, tool, rpc, READ, WRITE
from news2douyin.server import wiki_claims as claims, wiki_framework as fw, wiki_planning as pl


def seed(c):
    core=c.app.state.wiki_core
    assert pl.save(core,dict(subject='甲国',domain='贸易政策',title='关税怎样执行？',keywords='关税'))==1
    return core


def page(core,name='通告.md',body='关税为 5%。'):
    core.manual(name,body,'')
    return core.head(name)


def evidence(doc,**kwargs):
    return dict(dict(entity='水果',qualifier='乙国原产',predicate='进口关税',scope='本年度从价税',
                     kind='fact',value='5%',quote=doc.body,version=doc.id,reason='见正式通告'),**kwargs)


def items(core):
    snap=core.research_index.read()
    with core.engine.connect() as conn:
        return claims.groups(conn,snap,detail=True)


def decide(core,g,selected):
    return claims.decide(core,g['key'],g['token'],selected,'人工选择')


def stats(c):
    return c.get('/api/wiki/atlas').json()['stats']


def test_three_batches_replay_disagreement_and_post(client):
    core=seed(client)
    records=[]
    for i,rate in enumerate(['3%','5%','5%']):
        job=submit(client,f'附件{i}.md')
        path=f'导入/{i}.md'
        deliver(job,[dict(path=path,body='关税是'+rate,base='')])
        client.app.state.wiki_inbox.scan()
        records.append(evidence(core.head(path),value=rate))
    r=claims.submit(core,1,1,records)
    assert r['added']==3 and claims.submit(core,1,1,records)['duplicates']==3
    g,=items(core)
    assert (g['jobs'],g['pages'],g['alternatives'],g['state'])==(3,3,2,'conflict')
    url=next(iter(r['groups'].values()))
    assert '第 1 行' in client.get(url).text
    assert '3 个导入批次' in client.get('/wiki/claims').text
    data=dict(token=g['token'],choice='accept',selected=[1,2],note='核对')
    assert client.post(url,data=data).status_code==422
    data['selected']=[2,3]
    assert client.post(url,data=data,headers={'origin':'https://example.net'}).status_code==403
    assert client.post(url,data=data).status_code==200
    assert client.post(url,data=data).status_code==409
    assert stats(client)['met']==0
    g,=items(core)
    assert g['accepted']['value']=='5%'
    post=dict(version=1,decisions=[g['decision_id']],level=2,note='两份材料均指向 5%。')
    assert client.post('/wiki/claims/post/1',data=post,headers={'sec-fetch-site':'cross-site'}).status_code==403
    rep=client.post('/wiki/claims/post/1',data=post)
    assert '引文 #2' in rep.text and '裁决 #1' in rep.text
    assert stats(client)['met']==1
    assert client.post('/wiki/claims/post/1',data=post).status_code==409
    filtered=client.get('/wiki/claims',params={'job':job.name})
    assert '3 个导入批次' in filtered.text
    assert '还没有主张引用' in client.get('/wiki/claims?job='+'0'*32).text
    url,data=preview(client,job)
    assert '查看引用本批的主张' in client.get(url).text
    assert client.post(url,data=data).status_code==200
    g,=items(core)
    assert g['state']=='stale' and stats(client)['stale']==1
    assert client.get(g['options'][1]['evidence'][1]['href']).status_code==200
    assert pl.preview(core)['rows'][0]['factors']['知识缺口']==20
    with pytest.raises(FileExistsError):
        claims.post(core,1,2,[g['decision_id']],1,'不能沿用旧决定')


def test_scope_name_and_inference_boundaries(client):
    core=seed(client)
    h=page(core)
    variants=[{},dict(qualifier='不同地区'),dict(scope='上年度从价税'),dict(kind='inference'),
              dict(entity='同名水果'),dict(predicate='出口税')]
    claims.submit(core,1,1,[evidence(h,**v) for v in variants])
    rows=items(core)
    assert len(rows)==5
    assert sum(g['state']=='conflict' for g in rows)==1
    assert '分析推断' in client.get('/wiki/claims?state=conflict').text
    assert '出口税' not in client.get('/wiki/claims?search=不同地区').text


def test_atomic_strict_quotes_and_browser_offset(client):
    core=seed(client)
    r=page(core,body='🚢运单\n关税。关税。')
    for bad in [dict(quote='关税。'),dict(quote='关税。',start=1),dict(quote='编造'),dict(reason=' '),
                dict(qualifier=''),dict(kind='news')]:
        with pytest.raises(ValueError):
            claims.submit(core,1,1,[evidence(r),evidence(r,**bad)])
    assert not items(core)
    data=dict(question_version=1,**evidence(r,quote='关税。',start=4))
    url='/wiki/claims/new/1'
    assert client.post(url,data=data).status_code==200
    e=items(core)[0]['options'][0]['evidence'][0]
    assert e['line']==2 and '<mark' in client.get(e['href']).text
    other=page(core,'换行.md','标题\r\n正文\r\n第二段')
    data.update(quote='正文\r\n第二段',start=3,version=other.id)
    assert client.post(url,data=data).status_code==200
    assert items(core)[0]['options'][0]['evidence'][1]['start']==4
    (core.root/'换行.md').write_text('未同步',encoding='utf8')
    assert client.post(url,data=data).status_code==409


def test_accepted_reopens_on_conflicting_evidence_and_changed_verdict(client):
    core=seed(client)
    d=page(core)
    claims.submit(core,1,1,[evidence(d)])
    g,=items(core)
    did=decide(core,g,[1])
    claims.post(core,1,1,[did],2,'第一次')
    claims.submit(core,1,2,[evidence(page(core,'同意.md'))])
    assert stats(client)['met']==1
    old,=items(core)
    claims.submit(core,1,2,[evidence(page(core,'相反.md','关税为 4%'),value='4%')])
    with pytest.raises(FileExistsError):
        decide(core,old,[1])
    g,=items(core)
    assert g['state']=='conflict' and stats(client)['stale']==1
    assert '需复核' in client.get('/wiki/atlas/question/1').text
    new=decide(core,g,[1])
    assert new!=did and stats(client)['stale']==1
    claims.post(core,1,2,[new],2,'第二次')
    assert stats(client)['met']==1
    g,=items(core)
    claims.decide(core,g['key'],g['token'],[],'不再适用',dismiss=True)
    assert stats(client)['stale']==1 and items(core)[0]['state']=='dismissed'


def test_identity_and_cross_question_isolation(client):
    core=seed(client)
    doc=page(core)
    pl.save(core,dict(subject='甲国',domain='进口',title='涉及哪些货物？',keywords='关税'))
    for i in [1,2]:
        claims.submit(core,i,1,[evidence(doc)])
    g=next(r for r in items(core) if r['question_id']==1)
    with pytest.raises(ValueError):
        decide(core,g,[2])
    d=decide(core,g,[1])
    with pytest.raises(FileExistsError):
        claims.post(core,2,1,[d],1,'另一个问题')
    pl.save(core,dict(subject='乙国',domain='贸易政策',title='另一个问题',keywords='关税'),1,1)
    old=next(r for r in items(core) if r['question_id']==1)
    assert not old['identity_ok'] and old['state']=='stale'
    assert client.get('/wiki/claims/new/1?like='+g['key']).status_code==409
    with pytest.raises(ValueError):
        decide(core,old,[1])


def test_version_and_concurrent_writes(client):
    core=seed(client)
    r=page(core)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:claims.submit(core,1,1,[evidence(r)]),range(2)))
        assert sorted(x['added'] for x in results)==[0,1]
        g,=items(core)
        def race(n):
            try:
                decide(core,g,[1])
                return True
            except FileExistsError:
                return False
        assert sorted(pool.map(race,range(2)))==[False,True]
    core.manual(r.path,'新通告',r.digest)
    with pytest.raises(FileExistsError):
        claims.submit(core,1,1,[evidence(r)])
    assert items(core)[0]['state']=='stale'


def test_template_review_and_reuse(client):
    core=seed(client)
    url='/wiki/claims/templates'
    assert '通用问题' in client.get(url+'?q=1').text
    fields=dict(version=1,title='由谁签发？',terms='签发 证书',reason='多国都需要')
    assert client.post(url+'/new/1',data={**fields,'title':'甲国谁签发'}).status_code==422
    assert client.post(url+'/new/1',data=fields).status_code==200
    assert client.post(url+'/new/1',data=fields).status_code==422
    def use():
        return client.post('/wiki/atlas/templates',data=dict(subjects='乙国',slots=['local-1'],depth=2))
    assert use().status_code==422
    d=dict(choice='accepted',note='适合跨国对照')
    assert client.post(url+'/rule/1',data=d).status_code==200
    assert client.post(url+'/rule/1',data=d).status_code==409
    assert '由谁签发' in client.get('/wiki/atlas/templates').text
    assert use().status_code==200 and use().status_code==200
    rows=fw.questions(core,core.research_index.read())
    q,=[r for r in rows if r['code']=='local-1']
    assert len(rows)==2 and q['subject']=='乙国' and q['keywords']=='乙国 签发,乙国 证书'
    assert q['confirmed']==0 and q['refs']==[]
    assert client.post(url+'/new/2',data=fields).status_code==422


def test_agent_tools_scope_and_exact_provenance(tmp_path,monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_MCP_TOKEN',READ)
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_MCP_PROPOSE_TOKEN',WRITE)
    c=mcp_client(tmp_path)
    try:
        core=seed(c)
        doc=page(core)
        q,=tool(c,'wiki_questions',dict(query='甲国'))['items']
        data=dict(question_id=q['id'],question_version=q['version'],claims=[evidence(doc)])
        name='wiki_propose_claims'
        assert rpc(c,'tools/call',dict(name=name,arguments=data)).json()['error']['code']==-32602
        assert tool(c,name,data,WRITE)['added']==1
        assert tool(c,name,data,WRITE)['duplicates']==1
        tool(c,name,{**data,'question_version':99},WRITE,True)
        tool(c,name,{**data,'claims':[evidence(doc,quote='编造')]},WRITE,True)
        summary,=tool(c,'wiki_claims',dict(question_id=1))['items']
        assert summary['accepted'] is None and summary['state']=='pending'
        info=tool(c,'wiki_claims',dict(question_id=1,group_key=summary['group_key']))
        assert info['items'][0]['quote']==doc.body
        assert rpc(c,'tools/call',dict(name='wiki_decide',arguments={}),token=WRITE).json()['error']['code']==-32602
        assert core.head(doc.path).id==doc.id
    finally:
        c.close()
        c.app.state.wiki_core.engine.dispose()

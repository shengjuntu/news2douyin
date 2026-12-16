"""Wiki tools: real HTTP dispatch, scoped reads, idempotent proposals, and web-only decisions."""
from concurrent.futures import ThreadPoolExecutor
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from news2douyin.server import wiki_inbox,wiki_pages
from news2douyin.server.app import create_app

READ='unit-read'
WRITE='unit-propose'
PATH='/mcp/wiki'
PROTO='2025-11-25'


def preview(root):
    app=FastAPI()
    render=lambda *a,**kw:'page'
    wiki_inbox.register(app,root,render)
    wiki_pages.register(app,root,render)
    return TestClient(app)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_MCP_TOKEN',READ)
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_MCP_PROPOSE_TOKEN',WRITE)
    monkeypatch.delenv('NEWS2DOUYIN_WIKI_AGENT_ROOT',raising=False)


@pytest.fixture
def client(tmp_path,configured):
    c=preview(tmp_path)
    yield c
    c.close()
    c.app.state.wiki_core.engine.dispose()


def rpc(c,method,params=None,token=READ,headers=None,notice=False):
    request={'jsonrpc':'2.0','method':method,'params':params or {}}
    if not notice:
        request['id']=1
    return c.post(PATH,json=request,headers={'authorization':'Bearer '+token,'mcp-protocol-version':PROTO,**(headers or {})})


def tool(c,name,args=None,token=READ,fail=False):
    res=rpc(c,'tools/call',{'name':name,'arguments':args or {}},token)
    assert res.status_code==200,res.text[:500]
    result=res.json()['result']
    assert result['isError']==fail,result
    if fail:
        return result['content'][0]['text']
    assert json.loads(result['content'][0]['text'])==result['structuredContent']
    return result['structuredContent']


def proposal(path='示例/进口.md'):
    return dict(request_id='op-00000001',report='归纳一页',changes=[
        dict(path=path,base='',body='# 进口\n\n示例',reason='请确认统计口径。',sources=[dict(name='统计资料',position='第 1 页')])])


def test_roles_transports_and_disabled(client,monkeypatch,tmp_path):
    c=client
    assert rpc(c,'initialize',dict(protocolVersion=PROTO)).json()['result']['serverInfo']['name']=='news2douyin-wiki'
    assert rpc(c,'notifications/initialized',notice=True).status_code==202
    assert rpc(c,'tools/list',token='unknown').status_code==401
    assert rpc(c,'tools/list',headers={'origin':'https://elsewhere.invalid'}).status_code==403
    assert c.get(PATH,headers={'authorization':'Bearer '+READ}).status_code==405
    assert rpc(c,'tools/list',headers={'mcp-protocol-version':'unknown'}).status_code==400
    assert c.post(PATH,headers={'authorization':'Bearer '+WRITE,'content-type':'application/json'},
        content=b'x'*(4194304+1)).status_code==413
    for token,count in [(READ,14),(WRITE,17)]:
        tools=rpc(c,'tools/list',token=token).json()['result']['tools']
        assert len(tools)==count
        assert all(t['inputSchema']['additionalProperties'] is False for t in tools)
        assert [t['name'] for t in tools if not t['annotations']['readOnlyHint']]==(['wiki_propose','wiki_propose_claims','wiki_propose_branch'] if token==WRITE else [])
        assert rpc(c,'tools/call',{'name':'wiki_approve'},token=token).json()['error']['code']==-32602
    assert rpc(c,'tools/call',dict(name='wiki_propose',arguments=proposal())).json()['error']['code']==-32602
    assert not c.app.state.wiki_core.pending()
    for val in ('','same-token'):
        monkeypatch.setenv('NEWS2DOUYIN_WIKI_MCP_TOKEN',val)
        monkeypatch.setenv('NEWS2DOUYIN_WIKI_MCP_PROPOSE_TOKEN',val)
        other=preview(tmp_path/'off')
        assert rpc(other,'tools/list',token=val).status_code==503
        other.app.state.wiki_core.engine.dispose()


def test_discovery_modern_and_header_check(client):
    ver='2026-07-28'
    headers={'mcp-protocol-version':ver,'mcp-method':'server/discover'}
    meta={'io.modelcontextprotocol/protocolVersion':ver,'io.modelcontextprotocol/clientCapabilities':{}}
    assert rpc(client,'server/discover',dict(_meta=meta),headers=headers).json()['result']['supportedVersions']==[ver]
    headers.update({'mcp-method':'tools/call','mcp-name':'wiki_sources'})
    args=dict(name='wiki_search',arguments={},_meta=meta)
    assert rpc(client,'tools/call',args,headers=headers).status_code==400
    headers['mcp-name']='wiki_search'
    assert rpc(client,'tools/call',args,headers=headers).json()['result']['resultType']=='complete'


def test_reads_are_versioned_and_do_not_create_versions(client):
    c=client
    core=c.app.state.wiki_core
    path='进口.md'
    core.manual('供应链.md','# 供应链\n[[进口]]','')
    c.post('/wiki/save',data={'title':'进口','body':'# 进口\n\n正文内容','sources':'贸易统计 | 第 2 页','relations':'涉及 | 供应链 | 商品'})
    hit=tool(c,'wiki_search',dict(query='正文内容'))['items'][0]
    assert hit['path']==path
    first=tool(c,'wiki_get_page',dict(path=path,limit=2))
    assert first['next_offset']==2 and first['base']==hit['base']
    links=tool(c,'wiki_relations',dict(path=path))['items']
    assert {edge['direction'] for edge in links}=={'in','out'}
    assert tool(c,'wiki_relations',dict(path='供应链.md',direction='in'))['items'][0]['kind']=='涉及'
    core.manual(path,'第二版',first['base'],dict(sources=[],relations=[]))
    tool(c,'wiki_get_page',dict(path=path,expected_base=first['base'],offset=2),fail=True)
    old=dict(path=path,version=first['version'])
    assert tool(c,'wiki_get_page',old)['body'].endswith('正文内容')
    assert tool(c,'wiki_sources',old)['items'][0]['position']=='第 2 页'
    delta=tool(c,'wiki_diff',dict(path=path,before=first['version']))
    assert '第二版' in delta['diff'] and delta['metadata_changes']['relations']['removed']
    assert tool(c,'wiki_history',dict(path=path,limit=1))['next_offset']==1
    tool(c,'wiki_get_page',{**old,'path':'供应链.md'},fail=True)
    assert len(core.history(path))==2
    for args in ({'limit':0},{'limit':'10'},{'unexpected':'field'}):
        tool(c,'wiki_search',args,fail=True)


def test_proposals_are_human_only_and_survive_restart(client,tmp_path):
    c=client
    core=c.app.state.wiki_core
    req=proposal()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results=list(pool.map(lambda _:tool(c,'wiki_propose',req,WRITE),range(3)))
    assert sum(not r['replayed'] for r in results)==1
    assert len({r['job_id'] for r in results})==1
    row=results[0]['changes'][0]
    assert row['state']=='open'
    assert tool(c,'wiki_search')['total']==0
    assert len(core.pending())==1
    tool(c,'wiki_propose',{**req,'report':'different'},WRITE,True)
    c.app.state.wiki_inbox.scan()
    assert not (core.root/row['path']).exists()
    assert c.post(row['href'],data=dict(version='0',choice='accept',note='核过原件')).status_code==200
    assert (core.root/row['path']).is_file()
    restarted=preview(tmp_path)
    try:
        assert tool(restarted,'wiki_propose',req,WRITE)['replayed']
        detail=tool(restarted,'wiki_get_change',dict(key=row['key']))
        assert detail['decision']=='核过原件' and detail['state']=='accepted'
        assert detail['result_version']==core.head(row['path']).id
        assert tool(restarted,'wiki_list_changes',dict(state='pending'))['items']==[]
        report=tool(restarted,'wiki_get_job',dict(job_id=results[0]['job_id']))
        assert report['body']=='归纳一页' and report['state']=='closed'
    finally:
        restarted.app.state.wiki_core.engine.dispose()


def test_invalid_batch_never_partially_stages(client,tmp_path):
    c=client
    template=proposal()
    for bad in [dict(path='../out.md'),dict(path='/tmp/out.md'),dict(path='C:/file.md'),
                dict(path='file.txt'),dict(sources=[]),dict(sources=[dict(name='x',url='javascript:alert()')]),
                dict(body=' '),dict(base='bad'),dict(reason=' '),dict(extra='x')]:
        changes=template['changes']+[dict({**template['changes'][0],'path':'another.md'},**bad)]
        tool(c,'wiki_propose',{**template,'changes':changes},WRITE,True)
    for path in ('../outside.md','/etc/passwd','x\\out.md'):
        tool(c,'wiki_get_page',dict(path=path),fail=True)
    assert not c.app.state.wiki_core.pending()
    assert not (tmp_path/'out.md').exists()


def test_mcp_receipt_in_actual_inbox_and_no_secrets_in_web(configured,tmp_path):
    app=create_app(db_url='sqlite:///'+str(tmp_path/'app.db'),storage_root=str(tmp_path/'root'))
    c=TestClient(app)
    try:
        page=c.get('/wiki/agent').text
        assert READ not in page and WRITE not in page and 'wiki_propose' in page
        assert c.post('/mcp/focus',headers={'authorization':'Bearer '+WRITE},json={}).status_code in (401,503)
        box=app.state.wiki_inbox
        box.scan()
        (box.source/'intro.md').write_text('input')
        box.scan()
        box.scan()
        item=box.listing()['rows'][0]
        job=box.submit(item['key'],item['revision'],'')[0]
        text=(box.jobs/job/'task.json').read_text(encoding='utf-8')
        assert READ not in text and WRITE not in text
        assert json.loads(text)['mcp_delivery']['job_id']==job
        request={**proposal(),'job_id':job}
        res=tool(c,'wiki_propose',request,WRITE)
        assert res['job_id']==job
        assert box.listing()['rows'][0]['state']=='review'
        assert box.details(item['key'])[0]['report']=='归纳一页'
        assert '归纳一页' in c.get(res['href']).text
        assert not json.loads((box.jobs/job/'decisions.json').read_bytes())['complete']
        assert c.post(res['changes'][0]['href'],data=dict(choice='keep',version='0',note='尚需核对')).status_code==200
        assert box.listing()['rows'][0]['state']=='kept'
        assert json.loads((box.jobs/job/'decisions.json').read_bytes())['complete']
        tool(c,'wiki_propose',{**request,'request_id':'another-id'},WRITE,True)
        tool(c,'wiki_propose',{**request,'job_id':'a'*32},WRITE,True)
    finally:
        c.close()
        app.state.engine.dispose()


def test_mcp_first_page_without_background_scanner(tmp_path,configured):
    root=tmp_path/'fresh'/'data'
    app=create_app(db_url='sqlite:///'+str(tmp_path/'fresh.db'),storage_root=str(root))
    c=TestClient(app)
    try:
        submitted=tool(c,'wiki_propose',proposal(),WRITE)
        assert not (root/'wiki'/'示例'/'进口.md').exists()
        response=c.post(submitted['changes'][0]['href'],data=dict(version='0',choice='accept',note='已核实'))
        assert response.status_code==200
        assert (root/'wiki'/'示例'/'进口.md').is_file()
    finally:
        c.close()
        app.state.engine.dispose()

"""Contract checks for the local index, graph, versioned quotes and read-only MCP."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from jinja2 import Environment,FileSystemLoader,select_autoescape

from news2douyin.server import wiki_pages,wiki_inbox
from news2douyin.server.template_filters import local_ts
from news2douyin.server.wiki_explore import graph,context
from news2douyin.server.wiki_index import passages


@pytest.fixture
def client(tmp_path,monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_MCP_TOKEN','reader')
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_MCP_PROPOSE_TOKEN','author')
    monkeypatch.delenv('NEWS2DOUYIN_WIKI_AGENT_ROOT',raising=False)
    app=FastAPI()
    env=Environment(loader=FileSystemLoader(Path(wiki_pages.__file__).parent/'templates'),
                    autoescape=select_autoescape(['html']))
    env.filters['local_ts']=local_ts
    def render(t,**kw):
        return HTMLResponse(env.get_template(t).render(inbox_only=True,**kw))
    wiki_inbox.register(app,tmp_path,render)
    wiki_pages.register(app,tmp_path,render)
    app.state.wiki_inbox.scan()
    with TestClient(app) as c:
        yield c
    app.state.wiki_core.engine.dispose()


def add(core,path,body,relations=(),sources=()):
    head=core.head(path)
    details=dict(sources=[dict(name=s,position='第 6 页',url='') for s in sources],
                 relations=[dict(kind=k,target=t,note=n) for k,t,n in relations])
    core.manual(path,body,head.digest if head else '',details,version=str(head.id) if head else '0')


def tool(c,name,args,token='reader',failed=False,legacy=False):
    headers={'authorization':'Bearer '+token}
    if not legacy:
        headers['mcp-protocol-version']='2025-11-25'
    r=c.post('/mcp/wiki',headers=headers,json={
        'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':args}})
    assert r.status_code==200,r.text[:200]
    item=r.json()['result']
    assert item['isError']==failed,item
    if failed:
        return None
    content=json.loads(item['content'][0]['text'])
    if legacy:
        assert 'structuredContent' not in item
    else:
        assert item['structuredContent']==content
    return content


def model(response):
    assert response.status_code==200 and response.headers['cache-control']=='no-store'
    return json.loads(re.search('id="wx-data">(.*?)</script>',response.text,re.S)[1])


def test_titles_sources_keywords_and_english_identifiers(client):
    core=client.app.state.wiki_core
    add(core,'专题/协定.md','# 进口关税\n智利和中国签订模拟协定。US Trade ８５０１。',
        [('适用','智利车厘子','原产地规则')],['协定附录'])
    add(core,'谈判.md','# 谈判\nBusiness news。进口关税变化。')
    for query,label in [('进口关税','标题'),('协定附录','来源'),('原产地','关系'),('智利 中国','正文'),
                        ('8501','正文'),('US','正文'),('税','标题')]:
        hit=context(core,query=query)['items'][0]
        assert hit['path']=='专题/协定.md' and label in hit['matched']
    assert context(core,query='US')['match_count']==1
    assert context(core,query='找不到的XYZ')['items']==[]
    assert '没有找到匹配' in client.get('/wiki/explore',params={'q':'zzplaceholder'}).text


def test_graph_aliases_directions_cycles_and_context(client):
    core=client.app.state.wiki_core
    add(core,'港口.md','# 港口\n[[合同]] 和 [[市场]]，[[未建]]，`[[不属于链接]]`。',
        [('运输','公司/承运.md','第一程')])
    add(core,'公司/承运.md','# 乙方\n[[港口]]')
    add(core,'销售.md','# 市场\n[[价格]]')
    add(core,'价格.md','# 价格')
    add(core,'甲/合同.md','# 甲')
    add(core,'乙/合同.md','# 乙')
    one=graph(core,'港口.md')
    assert len(one['nodes'])==3 and len(one['edges'])==3
    assert sorted(e['match_count'] for e in one['issues'])==[0,2]
    two=graph(core,'港口.md',hops=2)
    assert two['nodes'][-1]['path']=='价格.md' and two['nodes'][-1]['depth']==2
    assert graph(core,'港口.md',direction='in')['edges'][0]['origin']=='公司/承运.md'
    assert len(graph(core,'港口.md',direction='out')['edges'])==2
    assert graph(core,'港口.md',kind='运输')['edges'][0]['note']=='第一程'
    linked=context(core,path='港口.md',hops=2)['items'][-1]
    assert linked['role']=='linked' and len(linked['trace'])==2
    assert linked['trace'][0]['target']=='销售.md'
    assert len(context(core,path='港口.md',direction='out',kind='运输')['items'])==2
    assert graph(core,'港口.md',limit=2)['omitted_neighbors']==1


def test_refresh_on_metadata_only_rename_delete_and_accept(client):
    core=client.app.state.wiki_core
    add(core,'A.md','# A\n公开结论。')
    index=core.research_index
    old=index.read()
    assert index.read() is old
    add(core,'A.md','# A\n公开结论。',sources=['研究报告'])
    new=index.read()
    assert old.info['snapshot']!=new.info['snapshot']
    assert context(core,'研究报告')['items'][0]['sources'][0]['name']=='研究报告'
    a=core.root/'A.md'
    a.write_text('# A\n未同步外部文本。',encoding='utf-8')
    assert context(core,'研究报告')['items']==[] and index.read().info['waiting']==1
    assert context(core,'未同步')['items']==[]
    client.app.state.wiki_inbox.scan()
    assert context(core,'未同步')['items']
    a.rename(core.root/'B.md')
    assert index.read().info['pages']==0
    client.app.state.wiki_inbox.scan()
    assert context(core,'未同步')['items'][0]['path']=='B.md'
    (core.root/'B.md').unlink()
    assert index.read().info['pages']==0


def test_real_inbox_pending_and_approval(client):
    core=client.app.state.wiki_core
    from news2douyin.wiki_agent.cli import main
    box=client.app.state.wiki_inbox
    (box.source/'表格.csv').write_text('主题,指标,口径,数值\n关税,税率,同日,1%\n关税,税率,同日,2%\n',encoding='utf8')
    box.scan()
    box.scan()
    item,=box.listing()['rows']
    job=box.submit(item['key'],item['revision'],'')[0]
    assert main(['once','--root',str(box.root),'--job',job])==0
    box.scan()
    entry,=core.pending()
    assert not tool(client,'wiki_context',{'query':'税率'})['items']
    assert '还没有可研究' in client.get('/wiki/explore').text
    core.publish(entry.key,'edit',expected='',version='0',body='# 关税\n税率存在分歧。',note='等待核对')
    hit=tool(client,'wiki_context',{'query':'税率'})['items'][0]
    assert hit['path']=='专题/关税.md' and hit['source_count']==2 and '2%' not in hit['quote']['text']
    assert '税率存在分歧' in client.get(hit['quote_href']).text


def test_quote_budget_unicode_and_version_pin(client):
    core=client.app.state.wiki_core
    for i in range(10):
        add(core,str(i)+'.md','# 文本 '+str(i)+'\n\n'+'世界'*500+'银杏'+str(i)+'。'+'测试文本'*500)
    pack=context(core,'银杏',limit=10,chars=600)
    assert len(pack['items'])==10 and pack['quote_chars']<=600
    for item in pack['items']:
        body=core.version(item['version']).body
        q=item['quote']
        assert '银杏' in q['text']==body[q['start']:q['end']]
        assert q['column']==q['start']-body.rfind('\n',0,q['start'])
        assert q['line']==1+body.count('\n',0,q['start'])
    first=pack['items'][0]
    add(core,first['path'],'# 已修改')
    assert '银杏' in client.get(first['quote_href']).text
    for params in [dict(start=20,end=1),dict(end=4),dict(start=-1,end=2),dict(start=0,end=3000)]:
        assert client.get(first['version_href'],params=params).status_code==422


@pytest.mark.parametrize('text',['x'*3200,'世界\n'*3000,'A\r\n\r\n'+'λ'*600+'\n','🙂'*5000])
def test_passages_preserve_offsets(text):
    chunks=list(passages(text))
    assert chunks[-1].end==len(text)
    for c in chunks:
        assert c.line==text.count('\n',0,c.start)+1
        assert c.column==c.start-text.rfind('\n',0,c.start)
        assert c.end-c.start<=580


def test_snapshot_does_not_follow_links(client):
    core=client.app.state.wiki_core
    add(core,'页.md','# 页\n敏感内容')
    assert context(core,'敏感')['items']
    target=core.root/'页.md'
    try:
        extra=core.home/'outside'
        extra.hardlink_to(target)
    except OSError:
        pytest.skip('no hardlinks')
    result=context(core,'敏感')
    assert not result['items'] and result['index']['skipped']==1
    target.unlink()
    target.symlink_to(extra)
    assert not context(core,'敏感')['items']


def test_html_and_mcp_share_data_and_safe_rendering(client):
    core=client.app.state.wiki_core
    marker='</script><script>alert(233)</script>'
    add(core,'文档.md','# 文档\n材料'+marker+'\n[[案例]]')
    add(core,'案例.md','# 案例')
    response=client.get('/wiki/explore',params={'q':'材料'})
    data=model(response)
    assert marker not in response.text and marker in data['context']['items'][0]['quote']['text']
    assert tool(client,'wiki_context',{'query':'材料','limit':8,'chars':4400},legacy=True)==data['context']
    for role in ['reader','author']:
        assert tool(client,'wiki_context',{'query':'材料','limit':8,'chars':4400},role)==data['context']
        assert tool(client,'wiki_graph',{'path':'文档.md'},role)['edges']==data['graph']['edges']
    assert not core.pending()
    assert '原中心页' in client.get('/wiki/explore',params={'path':'..'}).text


@pytest.mark.parametrize('name,args',[('wiki_graph',{'path':'../xxxx.md'}),('wiki_graph',{'path':'A.md','hops':3}),
    ('wiki_context',{}),('wiki_context',{'query':'a','chars':0}),('wiki_context',{'query':'a','limit':100}),
    ('wiki_context',{'query':'a','direction':'wrong'}),('wiki_context',{'query':'a','command':'bad'})])
def test_mcp_validation(client,name,args):
    assert tool(client,name,args,failed=True) is None


def test_concurrent_reads_same_snapshot_and_relation_limits(client):
    core=client.app.state.wiki_core
    add(core,'A.md','# A\n[[B]]',[('边'+str(i),'B','') for i in range(95)])
    add(core,'B.md','# B\n[[A]]')
    with ThreadPoolExecutor(max_workers=5) as pool:
        results=list(pool.map(lambda _:graph(core,'A.md',hops=2),range(15)))
    assert all(r==results[0] for r in results)
    assert len(results[0]['edges'])==80 and results[0]['omitted_edges']==17


def test_common_word_does_not_evict_all_neighbors(client):
    core=client.app.state.wiki_core
    for i in range(10):
        add(core,f'{i}.md','# 贸易通报\n贸易')
    add(core,'焦点.md','# 贸易\n商品编号 X20170，参见 [[相关]]。')
    add(core,'相关.md','# 贸易通报\n贸易')
    pack=context(core,'X20170 贸易',limit=6)
    assert pack['items'][0]['path']=='焦点.md'
    assert len({x['path'] for x in pack['items']})==6
    near=next(x for x in pack['items'] if x['path']=='相关.md')
    assert near['matched_terms']==['贸易'] and near['trace'][0]['target']=='相关.md'

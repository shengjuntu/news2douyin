"""Integration tests for reversible batches, including re-running the actual CLI."""
import json
import re
import pytest
from test_wiki93 import client, submit, deliver
from news2douyin.server import wiki_withdraw as undo
from news2douyin.server.wiki_core import metadata, row_info
from news2douyin.wiki_agent.cli import main


def preview(client,job):
    url='/wiki/withdraw/'+job.name
    r=client.get(url)
    assert r.status_code==200, r.text[-500:]
    return url,dict(token=re.search('name="token" value="([a-f0-9]{64})"',r.text)[1],
                    note='材料选错',confirm='yes')


def setup_job(client):
    box=client.app.state.wiki_inbox
    core=box.core
    raw='\ufeff# 原始页面\r\n正文'.encode()
    core.root.mkdir(exist_ok=True)
    (core.root/'A.md').write_bytes(raw)
    box.scan()
    core.manual('A.md',raw.decode(),core.head('A.md').digest,metadata(dict(
        sources=[dict(name='原件')],relations=[dict(kind='旧关系',target='乙')])))
    before=core.head('A.md')
    job=submit(client)
    deliver(job,[dict(path='A.md',base=before.digest,body='新正文',sources=[dict(name='提案')],
                      relations=[dict(kind='新关系',target='新页')]),
                 dict(path='B/新页.md',base='',body='# 新页\n新页正文'),
                 dict(path='C.md',base='',body='不应公开',reason='需要核对')])
    box.scan()
    return box,job,before,raw


def test_withdraw_mixed_batch_and_keep_history(client):
    box,job,before,raw=setup_job(client)
    core=box.core
    added=core.head('B/新页.md')
    assert core.research_index.read().info['pages']==2
    url,data=preview(client,job)
    assert client.post(url,data=data,headers={'origin':'https://example.org'}).status_code==403
    assert client.post(url,data={**data,'confirm':''}).status_code==422
    assert (core.root/'B/新页.md').exists()
    assert '本批已撤回' in client.post(url,data=data).text
    assert (core.root/'A.md').read_bytes()==raw
    assert row_info(before)==row_info(core.head('A.md'))
    assert not (core.root/'B/新页.md').exists()
    assert core.research_index.read().info['pages']==1
    assert not core.pending()
    assert (box.source/'研究附件.md').read_text(encoding='utf8')=='研究资料'
    assert len(json.loads((job/'decisions.json').read_text(encoding='utf8'))['withdrawal']['items'])==3
    assert '材料选错' in (job/'summary.md').read_text(encoding='utf8')
    assert '新页正文' in client.get('/wiki/version/'+str(added.id)).text
    length=len(core.history('A.md'))
    assert client.post(url,data=data).status_code==200
    box.scan()
    assert len(core.history('A.md'))==length
    assert box.listing()['rows'][0]['state']=='withdrawn'
    key=core.head('B/新页.md').id
    assert client.post(f'/wiki/version/{added.id}/restore',data={'version':str(key),'rev':''}).status_code==200
    assert core.head('B/新页.md').digest==added.digest


@pytest.mark.parametrize('mode',['disk','manual','metadata','missing','decision'])
def test_stop_entire_batch_if_changed(client,mode):
    box,job,before,raw=setup_job(client)
    core=box.core
    url,data=preview(client,job)
    p=core.root/'B/新页.md'
    if mode=='disk':
        p.write_text('外部修改',encoding='utf8')
    if mode=='manual' or mode=='metadata':
        old=core.head('B/新页.md')
        core.manual(old.path,old.body if mode=='metadata' else '有后续编辑',old.digest,metadata({}))
    if mode=='missing':
        p.unlink()
    if mode=='decision':
        core.publish(core.pending()[0].key,'accept',version='0')
    assert client.post(url,data=data).status_code==409
    assert core.head('A.md').body=='新正文'
    assert 'withdrawal' not in json.loads((job/'decisions.json').read_text(encoding='utf8'))
    if mode!='decision':
        assert '暂停整批撤回' in client.get(url).text


def test_interrupted_write_compensates_files(client,monkeypatch):
    box,job,before,raw=setup_job(client)
    core=box.core
    url,data=preview(client,job)
    fn=undo._swap
    def interrupt(*args):
        fn(*args)
        if args[1].startswith('B/'):
            raise OSError()
    monkeypatch.setattr(undo,'_swap',interrupt)
    assert client.post(url,data=data).status_code==409
    assert (core.root/'A.md').read_text(encoding='utf8')=='新正文'
    assert (core.root/'B/新页.md').is_file()
    assert core.head('A.md').body=='新正文'
    assert len(core.pending())==1
    assert preview(client,job)==(url,data)


def test_same_source_reimport_bypasses_withdrawn_cache(client):
    box=client.app.state.wiki_inbox
    job=submit(client)
    run=lambda k: main(['once','--root',str(box.root),'--job',k])
    assert run(job.name)==0
    box.scan()
    assert box.listing()['rows'][0]['state']=='done'
    url,data=preview(client,job)
    assert client.post(url,data=data).status_code==200
    item=box.listing()['rows'][0]
    assert item['action']=='重新导入'
    new=box.submit(item['key'],item['revision'],item['last'])[0]
    assert new!=job.name and run(new)==0
    box.scan()
    assert box.listing()['rows'][0]['state']=='done'
    assert box.core.research_index.read().info['pages']==1
    assert len(box.history())==2

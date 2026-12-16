"""One real directory and local application per test. Agent receipts are fixtures."""
import json
import re
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from news2douyin.server.wiki_core import merge
from news2douyin.server.wiki_pages import load
from news2douyin.server.app import create_app
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from news2douyin.server import wiki_pages, wiki_inbox
from news2douyin.server.template_filters import local_ts


def standalone(root):
    app=FastAPI()
    env=Environment(loader=FileSystemLoader(Path(wiki_pages.__file__).parent/'templates'),
                    autoescape=select_autoescape(['html']))
    env.filters['local_ts']=local_ts
    def render(template,**ctx):
        return HTMLResponse(env.get_template(template).render(inbox_only=True,**ctx))
    wiki_inbox.register(app,root,render)
    wiki_pages.register(app,root,render)
    return app


@pytest.fixture
def client(tmp_path,monkeypatch):
    monkeypatch.delenv('NEWS2DOUYIN_WIKI_AGENT_ROOT',raising=False)
    app=standalone(tmp_path)
    c=TestClient(app)
    c.app.state.wiki_inbox.scan()
    yield c
    c.close()
    c.app.state.wiki_core.engine.dispose()


def submit(c,name='研究附件.md'):
    box=c.app.state.wiki_inbox
    box.scan()
    (box.source/name).write_text('研究资料',encoding='utf-8')
    box.scan()
    box.scan()
    item=next(i for i in box.listing()['rows'] if i['name']==name)
    job=box.jobs/box.submit(item['key'],item['revision'],item['last'])[0]
    task=json.loads((job/'task.json').read_text(encoding='utf8'))
    assert task['protocol']=='wiki-proposals-v1'
    return job


def deliver(job,changes):
    for item in changes:
        path=job/'drafts'/item['path']
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(item.pop('body'),encoding='utf-8')
    (job/'proposals.json').write_text(json.dumps(dict(job_id=job.name,changes=changes)),encoding='utf8')
    (job/'report.md').write_text('本次导入完成',encoding='utf-8')


def test_full_stack_mixed_job_manual_adjudication_and_replay(tmp_path,monkeypatch):
    monkeypatch.delenv('NEWS2DOUYIN_WIKI_AGENT_ROOT',raising=False)
    app=create_app(db_url='sqlite:///'+str(tmp_path/'main.sqlite'),storage_root=str(tmp_path/'storage'))
    c=TestClient(app)
    try:
        box=app.state.wiki_inbox
        core=app.state.wiki_core
        c.post('/wiki/save',data={'title':'协议','body':'# 协议\n第一条','sources':'原简报 | 页 1'})
        prior=core.head('协议.md')
        job=submit(c)
        deliver(job,[dict(path='协议.md',base=prior.digest,body='# 协议\n第二条',reason='两个口径不一致',
                          sources=[dict(name='新文件',position='页 2',url='https://example.org/a')]),
                     dict(path='机构/协会.md',base='',body='# 协会\n[[协议]]',relations=[dict(kind='参与',target='协议',note='谈判')])])
        box.scan()
        assert box.listing()['rows'][0]['state']=='review'
        assert (core.root/'机构'/'协会.md').exists()
        assert core.head('协议.md').id==prior.id
        assert '谈判' in c.get('/wiki/page',params={'path':'协议.md'}).text
        assert '两个口径不一致' in c.get('/wiki/review').text
        row=core.pending()[0]
        uri='/wiki/review/'+row.key
        r=c.get(uri)
        assert r.status_code==200 and '原简报' in r.text and '新文件' in r.text
        fields={'choice':'edit','body':'# 协议\n第一、二条','rev':prior.digest,'version':str(prior.id),
                'note':'两种口径分别保留','sources':'原简报 | 页 1\n新文件 | 页 2 | https://example.org/a'}
        assert c.post(uri,data=fields,headers={'origin':'https://example.org'}).status_code==403
        assert c.post(uri,data={**fields,'note':''}).status_code==422
        assert c.post(uri,data=fields).status_code==200
        assert c.post(uri,data=fields).status_code==409
        head=core.head('协议.md')
        assert head.note==fields['note'] and head.job==job.name and head.body==fields['body']
        assert '两种口径分别保留' in c.get('/wiki/review?past=true').text
        assert '新文件' in c.get('/wiki/version/'+str(head.id)).text
        assert box.listing()['rows'][0]['state']=='done'
        url='/wiki/version/'+str(prior.id)+'/restore'
        restore={'rev':head.digest,'version':str(head.id)}
        assert c.post(url,data=restore).status_code==200
        assert c.post(url,data=restore).status_code==409
        assert core.head('协议.md').details==prior.details
        box.scan()
        assert len(core.history('协议.md'))==3
        assert core.head('协议.md').body==prior.body
        assert box.details(box.listing()['rows'][0]['key'])[0]['pages'][0]['href'].startswith('/wiki/version/')
    finally:
        c.close()
        app.state.engine.dispose()


def test_incremental_three_way_and_idempotence(client):
    c=client
    core=c.app.state.wiki_core
    box=c.app.state.wiki_inbox
    core.manual('A.md','old\nsecond\nthird','')
    prior=core.head('A.md')
    job=submit(c)
    core.manual('A.md','human\nsecond\nthird',prior.digest)
    deliver(job,[dict(path='A.md',body='old\nsecond\nagent',base=prior.digest)])
    box.scan()
    assert core.head('A.md').body=='human\nsecond\nagent'
    assert core.pending(all_states=True)[0].state=='merged'
    box.scan()
    assert len(core.history('A.md'))==3
    assert len(core.pending(all_states=True))==1
    assert box.listing()['rows'][0]['state']=='done'


@pytest.mark.parametrize('action',['accept','keep'])
def test_overlap_stale_and_reopen(client,action):
    core=client.app.state.wiki_core
    box=client.app.state.wiki_inbox
    core.manual('A.md','A','')
    prior=core.head('A.md')
    job=submit(client)
    core.manual('A.md','B',prior.digest)
    deliver(job,[dict(path='A.md',body='C',base=prior.digest)])
    box.scan()
    entry=core.pending()[0]
    assert entry.state=='open'
    head=core.head('A.md')
    uri='/wiki/review/'+entry.key
    (core.root/'A.md').write_text('D')
    payload={'choice':action,'rev':head.digest,'version':head.id,'note':'reason'}
    assert client.post(uri,data=payload).status_code==409
    new=core.head('A.md')
    assert client.post(uri,data={**payload,'rev':new.digest,'version':new.id}).status_code==200
    assert core.head('A.md').body==('C' if action=='accept' else 'D')
    assert box.listing()['rows'][0]['state']==('done' if action=='accept' else 'kept')
    reopened=standalone(core.home)
    reopened.state.wiki_inbox.scan()
    assert reopened.state.wiki_core.lookup(entry.key).note=='reason'
    assert not reopened.state.wiki_core.pending()
    reopened.state.wiki_core.engine.dispose()


def test_atomic_validation_links_and_bad_evidence(client):
    core=client.app.state.wiki_core
    box=client.app.state.wiki_inbox
    job=submit(client)
    deliver(job,[dict(path='one.md',base='',body='one'),dict(path='bad.md',base='',body='two',
        sources=[dict(name='unsafe',url='javascript:alert(1)')])])
    box.scan()
    assert box.listing()['rows'][0]['state']=='reported'
    assert not core.root.exists()
    assert not core.pending()
    data=json.loads((job/'proposals.json').read_bytes())
    for bad in ['../one.md','/invalid.md','bad.exe','x\\test.md']:
        data['changes'][1]=dict(path=bad,base='')
        (job/'proposals.json').write_text(json.dumps(data))
        box.scan()
        assert not core.pending() and not core.root.exists()
    (job/'proposals.json').write_text('{"job_id":"wrong"}')
    box.scan()
    assert box.listing()['rows'][0]['state']=='reported'


def test_changed_source_blocks_publish(client):
    job=submit(client)
    box=client.app.state.wiki_inbox
    deliver(job,[dict(path='test.md',base='',body='one')])
    (box.source/'研究附件.md').write_text('changed')
    box.scan()
    assert not (box.root/'wiki'/'test.md').exists()
    assert box.listing()['rows'][0]['state']=='review'


def test_external_changes_and_same_text_metadata(client):
    c=client
    core=c.app.state.wiki_core
    core.root.mkdir()
    raw=core.root/'outside.md'
    raw.write_text('initial')
    c.post('/wiki/sync')
    head=core.head('outside.md')
    data=dict(path='outside.md',rev=head.digest,body='initial',version=head.id,sources='audio | 3:10',relations='proposes | test')
    assert c.post('/wiki/save',data=data).status_code==200
    assert c.post('/wiki/save',data=data).status_code==409
    assert len(core.history('outside.md'))==2
    raw.write_text('second')
    c.app.state.wiki_inbox.scan()
    assert 'audio' in core.head('outside.md').details
    assert len(core.history('outside.md'))==3


def test_merge_rules():
    assert merge('a\nb','b\nb','c\nb') is None
    assert merge('a','a\nb','a\nc') is None
    assert merge('a\nb','c\nb','a\nd')=='c\nd'
    assert merge('a\nb','c\nb','c\nb')=='c\nb'


def test_retains_prior_and_shares_decision_after_restart(client):
    box=client.app.state.wiki_inbox
    core=client.app.state.wiki_core
    core.manual('A.md','old','')
    prior=core.head('A.md')
    job=submit(client)
    deliver(job,[dict(path='A.md',base=prior.digest,body='new')])
    (job/'review.md').write_text('needs review')
    box.scan()
    assert core.head('A.md').body=='old'
    entry=core.pending()[0]
    assert not json.loads((job/'decisions.json').read_bytes())['complete']
    core.publish(entry.key,'accept',expected=prior.digest,version=str(prior.id),note='checked')
    assert core.lookup(entry.key).prior_id==prior.id
    assert 'old' in client.get('/wiki/review/'+entry.key).text
    (job/'decisions.json').unlink()
    box.scan()
    receipt=json.loads((job/'decisions.json').read_bytes())
    assert receipt['complete'] and receipt['changes'][0]['decision']=='checked'
    assert receipt['changes'][0]['before']==prior.id


def test_new_agent_prompt_and_directory_legacy_compatibility(client):
    job=submit(client)
    core=client.app.state.wiki_core
    box=client.app.state.wiki_inbox
    core.root.mkdir()
    (core.root/'legacy.md').write_text('# Legacy')
    (job/'result.json').write_text(json.dumps(dict(job_id=job.name,pages=['legacy.md'])))
    (job/'report.md').write_text('Legacy')
    box.scan()
    assert box.listing()['rows'][0]['state']=='done'
    assert core.head('legacy.md').actor=='目录同步'
    again=submit(client)
    task=json.loads((again/'task.json').read_bytes())
    assert task['previous']==job.name
    assert 'decisions.json' in task['instruction']

"""Integration with the same inbox, revision store and proposal path used in the UI."""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import threading

from fastapi import FastAPI
import pytest

from news2douyin.server import wiki_inbox, wiki_pages
from news2douyin.wiki_agent.cli import main, run
from news2douyin.wiki_agent.delivery import deliver
from news2douyin.wiki_agent.jobs import Busy, Job, queue, read
from news2douyin.wiki_agent.planner import model_plan


@pytest.fixture
def box(tmp_path,monkeypatch):
    monkeypatch.delenv('NEWS2DOUYIN_WIKI_AGENT_ROOT',raising=False)
    monkeypatch.delenv('NEWS2DOUYIN_WIKI_AGENT_API_KEY',raising=False)
    app = FastAPI()
    wiki_inbox.register(app,tmp_path,lambda *a,**kw:None)
    wiki_pages.register(app,tmp_path,lambda *a,**kw:None)
    inbox = app.state.wiki_inbox
    inbox.scan()
    yield inbox
    inbox.core.engine.dispose()


def submit(box):
    box.scan()
    box.scan()
    i, = box.listing()['rows']
    assert i['action']
    return Job(box.root,box.submit(i['key'],i['revision'],i['last'])[0])


def plan(job,**change):
    ref = job.context()['evidence'][0]['id']
    page = {'path':'专题/到货.md','body':'# 到货\n\n按签收统计。','evidence':[ref]}
    page.update(change)
    return dict(job_id=job.id,summary='先核对来源',changes=[page])


def test_local_conflict_incremental_and_carry_over(box):
    root = box.source/'智利'
    root.mkdir()
    (root/'简报.md').write_text('截至除夕。',encoding='utf-8')
    data = root/'清单.csv'
    data.write_text('主题,指标,口径,数值\n到货,数量,除夕,1500\n销售,数量,除夕,1300\n',encoding='utf-8')
    other = root/'报表.jsonl'
    other.write_text('{"topic":"到货","field":"数量","scope":"除夕","value":1350}\n',encoding='utf-8')
    job = submit(box)
    assert run(job)['review']==1
    assert not list((box.root/'wiki').rglob('*.md'))
    box.scan()
    assert box.listing()['rows'][0]['state']=='review'
    entry, = box.core.pending()
    entry = box.core.lookup(entry.key)
    assert '1500' in entry.reason and '1350' in entry.reason and '1300' not in entry.reason
    assert '数据第 1 条' in entry.draft and '第 1 行' in entry.draft
    assert len(list((box.root/'wiki').rglob('*.md')))==2
    box.core.publish(entry.key,'edit',expected='',version='0',body='# 到货\n暂缓采用数字。',note='需签收单')
    assert '需签收单' in (job.folder/'summary.md').read_text(encoding='utf-8')
    assert '需签收单' in str(box.details(job.task['item']['key'])[0]['outcomes'])
    stamp = data.stat().st_mtime_ns+2_000_000_000
    os.utime(data,ns=(stamp,stamp))
    second = submit(box)
    assert run(second)['pages']==0
    box.scan()
    assert box.listing()['rows'][0]['state']=='unchanged'
    assert read(second.folder/'agent-report.json')['reused']==3
    assert len(box.core.history('专题/到货.md'))==1
    other.write_text('{"topic":"到货","field":"数量","scope":"除夕","value":1500}\n',encoding='utf-8')
    third = submit(box)
    assert run(third)['pages']==1
    box.scan()
    assert '需签收单' in str(third.context()['decisions'])
    row, = box.core.pending()
    row = box.core.lookup(row.key)
    assert row.base==box.core.head(row.path).digest
    assert '暂缓采用数字。' in row.draft
    assert '暂缓采用数字。' in box.core.head(row.path).body
    box.core.publish(row.key,'keep',expected=row.base,version=str(box.core.head(row.path).id),note='尚未核实')
    (root/'简报.md').unlink()
    fourth = submit(box)
    assert run(fourth)['pages']==0
    box.scan()
    assert '已移除' in (fourth.folder/'report.md').read_text(encoding='utf-8')
    assert box.core.head('资料/智利.md') and not box.core.pending()


def test_exclusive_claim_and_no_auto_start(box):
    (box.source/'资料.txt').write_text('text')
    box.scan()
    box.scan()
    assert main(['once','--root',str(box.root)])==0 and not list(box.jobs.iterdir())
    job = submit(box)
    def take(_):
        try:
            return run(Job(box.root,job.id))['pages']
        except Busy:
            return 0
    with ThreadPoolExecutor(5) as pool:
        assert sum(pool.map(take,range(8)))==1
    assert not list(queue(box.root))
    assert not (job.folder/'error.md').exists()
    box.scan()
    assert box.listing()['rows'][0]['state']=='done'


def test_rundesk_assignment_and_uncertain(box):
    (box.source/'notes.md').write_text('fact')
    box.agent_root='/workspace'
    job = submit(box)
    assert not list(queue(box.root))
    with pytest.raises(Busy):
        run(job)
    (job.folder/'running.json').write_text('{"session":"abcd"}')
    assert run(job,assigned=True,prepare=True)['evidence']==1
    assert read(job.folder/'running.json')=={'session':'abcd'}
    (job.folder/'uncertain.md').write_text('check')
    with pytest.raises(Busy):
        deliver(job,plan(job))


def test_external_assigned_job_and_pinned_base(box):
    path = '专题/到货.md'
    box.core.manual(path,'# 到货\n版本一','')
    before = box.core.head(path)
    (box.source/'statement.md').write_text('到货尚未签收。',encoding='utf-8')
    job = submit(box)
    opts = ['--root',str(box.root),'--job',job.id]
    assert main(['prepare',*opts])==0
    assert main(['prepare','--resume',*opts])==0
    proposal = box.root/'work.json'
    assert job.context()['wiki'][path]['base']==before.digest
    box.core.manual(path,'# 到货\n人工修订',before.digest,version=str(before.id))
    proposal.write_text(json.dumps(plan(job,relations=[dict(kind='涉及',target='港口')])))
    assert main(['deliver',*opts,'--plan',str(proposal)])==0
    box.scan()
    entry, = box.core.pending()
    entry = box.core.lookup(entry.key)
    assert entry.base==before.digest and entry.state=='open'
    assert '人工修订' in box.core.head(path).body
    assert main(['deliver',*opts,'--plan',str(proposal)])==1
    assert not (job.folder/'error.md').exists()


@pytest.mark.parametrize('bad',[dict(evidence=['fake']),dict(path='../a.md'),dict(path='CON.md'),
                                 dict(body=' '),dict(sources=[{'name':'fake'}]),dict(base=''),
                                 dict(relations=[dict(kind='x',target='a|b')])])
def test_bad_plan_cannot_commit_subset(box,bad):
    (box.source/'facts.md').write_text('facts')
    job = submit(box)
    run(job,prepare=True)
    obj = plan(job)
    obj['changes'].append({**obj['changes'][0],'path':'b.md',**bad})
    with pytest.raises(ValueError):
        deliver(job,obj)
    assert not (job.folder/'drafts').exists()
    assert not (job.folder/'report.md').exists()
    assert deliver(job,plan(job))['review']==1


def test_changed_input_abort_and_retry(box):
    path = box.source/'原件.md'
    path.write_text('original')
    job = submit(box)
    run(job,prepare=True)
    path.write_text('modified content')
    with pytest.raises(ValueError):
        deliver(job,plan(job))
    assert main(['abort','--root',str(box.root),'--job',job.id])==0
    job2 = submit(box)
    assert run(job2)['pages']==1
    assert job2.context()['evidence'][0]['text']=='modified content'


def test_plugin_audio_only_without_mutating_source(box):
    audio = box.source/'现场.wav'
    audio.write_bytes(b'placeholder')
    job = submit(box)
    opts = ['--root',str(box.root),'--job',job.id]
    assert main(['prepare',*opts])==0
    assert not job.context()['evidence']
    batch = dict(job_id=job.id,plugin='ASR demo',segments=[
        dict(name='其他.wav',position='00:01–00:06',text='货物已经签收。')])
    with pytest.raises(ValueError):
        job.extend(batch)
    batch['segments'][0]['name']=audio.name
    p=box.root/'asr.json'
    p.write_text(json.dumps(batch))
    assert main(['extend',*opts,'--plan',str(p)])==0
    assert job.extend(batch)['added']==[]
    assert len(job.context()['evidence'])==1
    deliver(job,plan(job))
    box.scan()
    record, = box.core.pending()
    record = box.core.lookup(record.key)
    assert 'ASR demo' in record.details and '00:01' in record.details and record.state=='open'
    assert audio.read_bytes()==b'placeholder'


def test_captions_unsupported_binary_and_reused_text(box):
    root=box.source/'混合'
    root.mkdir()
    (root/'会场.mp4').write_bytes(b'placeholder')
    (root/'会场.srt').write_text('1\n00:00:02,300 --> 00:00:05,100\n字幕片段\n',encoding='utf-8')
    (root/'abc.zip').write_bytes(b'unknown')
    (root/'bad.json').write_bytes(b'{')
    (root/'空白.txt').write_bytes(b'\x00')
    (root/'来源.tsv').write_text('subject\tpredicate\tobject\n主体\t字段\t0',encoding='utf-8')
    job=submit(box)
    assert run(job)['warnings']==4
    ctx=job.context()
    assert len(ctx['evidence'])==2
    assert any('00:00:02' in c['position'] for c in ctx['evidence'])
    assert any(c['fact'].get('value')=='0' for c in ctx['evidence'])
    report=(job.folder/'report.md').read_text(encoding='utf-8')
    assert '仅使用字幕' in report and 'abc.zip' in report


def test_failure_not_false_success(box):
    (box.source/'a.zip').write_bytes(b'unsupported')
    job=submit(box)
    assert main(['once','--root',str(box.root)])==1
    assert box.listing()['rows'][0]['state']=='failed'
    assert '没有可读证据' in (job.folder/'error.md').read_text(encoding='utf-8')
    assert not (job.folder/'report.md').exists()


def test_links_do_not_escape(box):
    source=box.source/'input'
    source.mkdir()
    secret=box.root/'private.txt'
    secret.write_text('private_token')
    outside=box.root/'outside'
    outside.mkdir()
    try:
        (source/'link.txt').symlink_to(secret)
        (source/'hard.txt').hardlink_to(secret)
    except OSError:
        pytest.skip('no links here')
    (source/'note.md').write_text('safe')
    job=submit(box)
    run(job,prepare=True)
    assert 'private_token' not in str(job.context())
    (job.folder/'drafts').symlink_to(outside,target_is_directory=True)
    with pytest.raises(ValueError):
        deliver(job,plan(job))
    assert not list(outside.iterdir())


def test_model_transport_uses_minimal_context_and_review(box,monkeypatch):
    box.core.manual('无关.md','# 无关\nprivate_wiki','')
    (box.source/'note.md').write_text('separate document')
    job=submit(box)
    received=[]
    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            obj=json.loads(self.rfile.read(int(self.headers['content-length'])))
            ctx=json.loads(obj['messages'][1]['content'])
            received.append((ctx,self.headers.get('Authorization')))
            content=json.dumps(plan(job))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({'choices':[{'message':{'content':content}}]}).encode())
    monkeypatch.setenv('NEWS2DOUYIN_WIKI_AGENT_API_KEY','fake-for-unit-test')
    with HTTPServer(('127.0.0.1',0),Endpoint) as srv:
        thread=threading.Thread(target=srv.serve_forever,daemon=True)
        thread.start()
        try:
            assert run(job,model='test',endpoint=f'http://127.0.0.1:{srv.server_port}/v1/chat/completions')['review']==1
        finally:
            srv.shutdown()
            thread.join(3)
    assert received[0][1]=='Bearer fake-for-unit-test'
    assert 'private_wiki' not in str(received)
    assert 'fake-for-unit-test' not in (job.folder/'report.md').read_text(encoding='utf-8')
    box.scan()
    assert len(box.core.pending())==1 and not box.core.head('专题/到货.md')
    for url in ['http://example.org','https://user:token@example.org','file:///tmp/1','https://example.org?secret=1']:
        with pytest.raises(ValueError):
            model_plan(job.context(),url,'test')


def test_long_text_auto_splits_without_dropping_citations(box):
    (box.source/'notes.txt').write_text('\n'.join('line '+str(i) for i in range(120)))
    job=submit(box)
    assert run(job)['pages']==2
    manifest=read(job.folder/'proposals.json')
    assert [len(x['sources']) for x in manifest['changes']]==[100,20]
    assert read(job.folder/'agent-report.json')['cited_count']==120


def test_optional_html_and_pdf_locators(box):
    pytest.importorskip('bs4')
    pypdf=pytest.importorskip('pypdf')
    from pypdf.generic import DecodedStreamObject,NameObject,DictionaryObject
    root=box.source/'docs'
    root.mkdir()
    (root/'page.html').write_text('<html><script>do_not_run()</script><p>quoted text</p></html>')
    doc=pypdf.PdfWriter()
    page=doc.add_blank_page(width=200,height=100)
    font=DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),
                           NameObject('/BaseFont'):NameObject('/Helvetica')})
    page[NameObject('/Resources')]=DictionaryObject({
        NameObject('/Font'):DictionaryObject({NameObject('/F1'):font})})
    contents=DecodedStreamObject()
    contents.set_data(b'BT /F1 14 Tf 10 70 Td (Example text) Tj ET')
    page[NameObject('/Contents')]=doc._add_object(contents)
    doc.write(root/'brief.pdf')
    job=submit(box)
    run(job,prepare=True)
    evidence=job.context()['evidence']
    assert any('Example text' in c['text'] and c['position']=='第 1 页' for c in evidence)
    assert 'do_not_run' not in str(evidence) and 'quoted text' in str(evidence)


def test_same_values_different_scope_not_conflated(box):
    (box.source/'scope.csv').write_text('主题,指标,口径,数值\n到货,数量,周一,1\n到货,数量,周二,2\n',encoding='utf-8')
    job=submit(box)
    assert run(job)['review']==0
    box.scan()
    assert box.core.head('专题/到货.md')
    assert len(box.core.history('专题/到货.md'))==1


def test_empty_receipt_needs_matching_revision(box):
    (box.source/'original.txt').write_text('facts')
    job=submit(box)
    run(job,prepare=True)
    deliver(job,dict(job_id=job.id,summary='已覆盖',changes=[]))
    box.scan()
    assert box.listing()['rows'][0]['state']=='unchanged'
    (job.folder/'unchanged.json').write_text('{"job_id":"x"}')
    assert box.listing()['rows'][0]['state']=='reported'


def test_plugin_added_after_wiki_change_preserves_first_base(box):
    box.core.manual('主题.md','# 主题\n第一版','')
    head=box.core.head('主题.md')
    (box.source/'a.txt').write_text('主题',encoding='utf-8')
    job=submit(box)
    run(job,prepare=True)
    box.core.manual('主题.md','# 主题\n第二版',head.digest,version=str(head.id))
    job.extend(dict(job_id=job.id,plugin='读取器',segments=[
        dict(name='a.txt',position='行 1',text='主题')]))
    assert job.context()['wiki']['主题.md']['base']==head.digest

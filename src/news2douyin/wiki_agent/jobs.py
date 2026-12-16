"""Shared filesystem protocol. This module never opens an application database."""
from __future__ import annotations

import hashlib
import json
import re
import stat
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

from ..server.wiki_core import clean, regular
from ..server.wiki_inbox import JOB_ID, atomic_json, digest, linked, snapshot, status
from ..server.wiki_pages import catalog, load
from .extract import MAX_CHUNKS, MAX_TEXT, extract

LIMIT = 8*1024**2
WORKER = 'news2douyin-wiki-agent/1'


class Busy(Exception):
    """The job is not available for this consumer."""


def directory(path):
    st = path.lstat()
    if linked(st) or not stat.S_ISDIR(st.st_mode):
        raise ValueError('共享目录不能通过链接访问。')
    return path


def read(path, limit=LIMIT):
    result = json.loads(regular(path,limit))
    if not isinstance(result,dict):
        raise ValueError('需要 JSON 对象。')
    return result


def exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def exclusive(path, payload):
    try:
        with path.open('x',encoding='utf-8') as stream:
            json.dump(payload,stream)
    except FileExistsError:
        raise Busy('该任务已被领取。') from None


def scope(root, data):
    """Only include relevant pages. Missing bases are never guessed."""
    catalog_names, skipped = catalog(root, stamps=True)
    words = ' '.join(c['text'] for c in data['evidence'])
    topics = {c['fact']['topic'] for c in data['evidence'] if c['fact']}
    known = {c['path'] for c in data['decisions']} | set(data['groups'])
    matches = []
    for path in catalog_names:
        stem = Path(path).stem
        if path in known or stem in topics or len(stem)>=2 and stem in words:
            matches.append((path not in known,stem not in topics,path))
    # Keep the original read version even when plugin evidence arrives later.
    pages = dict(data.get('wiki',{}))
    remaining = 36_000 - sum(len(p['body']) for p in pages.values())
    missed = len(skipped)
    for _, _, path in sorted(matches):
        if path in pages:
            continue
        if len(pages)>=12 or remaining<=0:
            missed += 1
            continue
        try:
            page = load(root,path)
            if len(page.body)>remaining:
                missed += 1
                continue
            pages[path] = dict(base=page.rev, body=page.body)
            remaining -= len(page.body)
        except (ValueError,OSError):
            missed += 1
    data['wiki'] = pages
    data['omitted_pages'] = missed


class Job:
    def __init__(self,root,job_id):
        if not JOB_ID.fullmatch(job_id):
            raise ValueError('请输入 32 位任务号。')
        self.root = directory(Path(root).absolute())
        self.jobs = directory(self.root/'wiki-jobs')
        self.folder = directory(self.jobs/job_id)
        self.id = job_id
        self.task = task = read(self.folder/'task.json',32_768)
        if task.get('protocol')!='wiki-proposals-v1':
            raise Busy('跳过旧任务。')
        item = task['item']
        name = item['name']
        if (not name or name.startswith('.') or re.search(r'[\\/\x00]',name)
                or PureWindowsPath(name).drive or item['key']!=digest(name)
                or task['id']!=job_id or task['source']!='wiki-inbox/'+name
                or task['target']!='wiki' or task['output']!='wiki-jobs/'+job_id
                or task['agent'] not in ('Agent','RunDesk')
                or task['previous'] and not JOB_ID.fullmatch(task['previous'])
                or digest([item['key'],item['revision'],task['previous']])!=job_id):
            raise ValueError('任务号、目录或版本不一致。')
        self.source = self.root/'wiki-inbox'/name
        self.claim_path = self.folder/('running.json' if task['agent']=='Agent' else 'prepared-by.json')
        self.marker = dict(worker=WORKER,job_id=self.id)

    def check(self):
        directory(self.source.parent)
        item = self.task['item']
        current = snapshot(self.source) or {}
        if current.get('revision')!=item['revision'] and not (
                item.get('portable') and item['portable']==current.get('portable')):
            raise ValueError('资料已变更，请等待收件箱刷新后重新导入。')
        return current['revision']

    def available(self):
        directory(self.jobs)
        directory(self.folder)
        if status(self.folder) not in ('queued','running') or any(
                exists(self.folder/n) for n in ('report.md','error.md','uncertain.md','review.md','result.json')):
            raise Busy('任务已结束或派发结果不确定。')

    def claim(self, *, assigned=False, resume=False):
        self.available()
        if self.task['agent']=='RunDesk' and not assigned:
            raise Busy('已分配给 RunDesk。')
        if resume:
            if read(self.claim_path,2048)!=self.marker:
                raise Busy('并非本工具领取的任务。')
        else:
            if any(exists(self.folder/f) for f in ('proposals.json','drafts','context.json')):
                raise Busy('任务已有工作成果。')
            exclusive(self.claim_path,self.marker)

    @contextmanager
    def writing(self):
        self.available()
        if read(self.claim_path,2048)!=self.marker:
            raise Busy('请先领取任务。')
        lock = self.folder/'.wiki-agent.lock'
        exclusive(lock,self.marker)
        try:
            self.available()
            yield
        finally:
            lock.unlink(missing_ok=True)

    def previous(self):
        prior = self.task['previous']
        for _ in range(32):
            if not prior:
                break
            try:
                old = Job(self.root,prior)
            except (FileNotFoundError,Busy):
                break
            if old.task['item']['key']!=self.task['item']['key']:
                raise ValueError('上次任务属于其他资料。')
            if status(old.folder)=='failed':
                prior = old.task['previous']
                continue
            decisions = {}
            context = {}
            report = {}
            if exists(old.folder/'context.json') and exists(old.folder/'agent-report.json'):
                context = read(old.folder/'context.json')
                report = read(old.folder/'agent-report.json')
                if context['job_id']!=prior or report['job_id']!=prior:
                    raise ValueError('上次整理记录与任务号不符。')
                decisions = {r['path']:r for r in context['decisions']}
            if exists(old.folder/'decisions.json'):
                outcome = read(old.folder/'decisions.json')
                if outcome['job_id']!=prior or not outcome['complete']:
                    raise ValueError('上次任务的裁决尚未完成。')
                if outcome.get('withdrawal'):
                    prior = old.task['previous']
                    continue
                for row in outcome['changes']:
                    decisions[row['path']] = {k:row[k] for k in ('path','state','reason','decision')}
            elif exists(old.folder/'resolved.md'):
                from ..server.wiki_inbox import read_file
                decisions[''] = dict(path='',state='legacy',reason='旧任务人工说明',
                                     decision=read_file(old.folder/'resolved.md',4096))
            return context, list(decisions.values()), report.get('groups',{})
        return {}, [], {}

    def prepare(self, *, allow_empty=False):
        with self.writing():
            stamp = self.check()
            context_file = self.folder/'context.json'
            if exists(context_file):
                return self.context()
            prior, decisions, groups = self.previous()
            data = extract(self.source,prior)
            data.update(job_id=self.id,previous=self.task['previous'],revision=self.task['item']['revision'],
                        name=self.source.name,skipped=self.task['item'].get('skipped',0),
                        decisions=decisions,groups=groups)
            if not data['evidence'] and not allow_empty:
                notes = '，'.join(f['name']+'（'+f['warning']+'）' for f in data['files'][:15])
                atomic_json(self.folder/'inventory.json',data['files'])
                raise ValueError('没有可读证据，请补充文本、字幕或插件输出后再导入。'+notes)
            scope(self.root/'wiki',data)
            if stamp!=self.check():
                raise ValueError('读取期间资料已变化。')
            if len(json.dumps(data,ensure_ascii=False,indent=2).encode())>LIMIT:
                raise ValueError('上下文过大，请按专题拆分。')
            atomic_json(context_file,data)
            return data

    def extend(self,batch):
        """Accept explicit plugin results for originals listed in this frozen inventory."""
        with self.writing():
            self.check()
            data = self.context()
            if (set(batch)!={'job_id','plugin','segments'} or batch['job_id']!=self.id
                    or not isinstance(batch['segments'],list) or not 1<=len(batch['segments'])<=MAX_CHUNKS):
                raise ValueError('插件结果应含本任务号、插件名和非空 segments。')
            plugin = clean(batch['plugin'],80)
            inventory = {f['name']:f for f in data['files']}
            ids = {c['id'] for c in data['evidence']}
            added = []
            remaining = MAX_TEXT-sum(len(c['text']) for c in data['evidence'])
            for item in batch['segments']:
                if not isinstance(item,dict) or set(item)!={'name','position','text'}:
                    raise ValueError('插件片段字段有误。')
                name, pos, text = clean(item['name']),clean(item['position'],480),item['text']
                f = inventory.get(name)
                if (not plugin or not pos or not f or f['warning'].startswith('略过') or
                        not isinstance(text,str) or not text.strip() or len(text)>2400 or '\0' in text):
                    raise ValueError('请核对插件名、原件名、定位和片段正文。')
                loc = pos+' · 插件 '+plugin
                key = hashlib.sha256(json.dumps([name,loc,text,plugin]).encode()).hexdigest()[:16]
                if key in ids:
                    continue
                ids.add(key)
                added.append(key)
                remaining -= len(text)
                if len(ids)>MAX_CHUNKS or remaining<0:
                    raise ValueError('插件片段超出当前批次上限。')
                data['evidence'].append(dict(id=key,name=name,position=loc,text=text,fact={},plugin=plugin))
                f['count'] += 1
                f['warning'] = '含外部插件片段，未核验原件'
            scope(self.root/'wiki',data)
            if len(json.dumps(data,ensure_ascii=False,indent=2).encode())>LIMIT:
                raise ValueError('补充后上下文过大，请拆分。')
            self.check()
            atomic_json(self.folder/'context.json',data)
            return dict(job_id=self.id,added=added,context=str(self.folder/'context.json'))

    def context(self):
        data = read(self.folder/'context.json')
        if data['job_id']!=self.id or data['revision']!=self.task['item']['revision']:
            raise ValueError('上下文版本不一致。')
        return data


def queue(root):
    jobs = directory(directory(Path(root).absolute())/'wiki-jobs')
    for folder in sorted(jobs.iterdir()):
        if not JOB_ID.fullmatch(folder.name):
            continue
        try:
            directory(folder)
            if status(folder)=='queued' and exists(folder/'task.json'):
                job = Job(root,folder.name)
                if job.task['agent']=='Agent':
                    yield job
        except (OSError,ValueError,TypeError,KeyError,Busy,RecursionError):
            continue

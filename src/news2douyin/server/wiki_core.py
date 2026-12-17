"""Versioned Wiki. Markdown is portable; the existing SQL store keeps evidence and decisions."""
from __future__ import annotations

from datetime import datetime, timezone
from difflib import SequenceMatcher, unified_diff
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit

from sqlalchemy import select, func, insert, update, create_engine, URL

from ..storage.wiki_schema import revision as R, change as C, submission as M, withdrawal as W, question as Q
from ..storage.wiki_schema import framework_slot, question_review, claim, claim_decision, template_proposal, branch_proposal, template_edition, template_binding, country_goal, research_draft, daily_job, daily_batch, daily_item, daily_review, daily_suggestion, event_hit, event_index, budget_day, replay_day, dispatch_job, dispatch_log, feedback, feedback_cost, feedback_source
from .wiki_pages import LOCK, checked, load, page_url, store

log = logging.getLogger(__name__)
FIELDS = {'sources': ('name', 'position', 'url'), 'relations': ('kind', 'target', 'note')}
STATES = {'withdrawn':'已撤回','ready':'待合并', 'open':'待裁决', 'kept':'保留原文', 'accepted':'采用草稿',
          'edited':'人工合并', 'applied':'已写入', 'same':'无变化', 'merged':'自动合并'}
ACTIVE = ('ready', 'open')


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def clean(value, size=640):
    if not isinstance(value, str) or len(value)>size or any(ord(c)<32 for c in value) or '|' in value:
        raise ValueError('资料字段过长或含有不支持的字符。')
    value.encode('utf-8')
    return value.strip()


def metadata(obj):
    result = {}
    for group, keys in FIELDS.items():
        values = obj.get(group, [])
        if not isinstance(values, list) or len(values)>100:
            raise ValueError('每页的来源和关系分别最多 100 条。')
        items = []
        for v in values:
            if not isinstance(v, dict) or set(v)-set(keys):
                raise ValueError('来源或关系字段不完整，请检查交付格式。')
            item = {key:clean(v.get(key,''), 2048 if key=='url' else 640) for key in keys}
            if not item[keys[0]] or (group=='relations' and not item['target']):
                raise ValueError('请填写来源名，关系须同时填写关系名和目标页。')
            if item.get('url'):
                u=urlsplit(item['url'])
                if u.scheme not in ('http','https') or not u.hostname or u.username or '\\' in item['url']:
                    raise ValueError('来源链接须使用有效的 HTTP 或 HTTPS 地址。')
            if item not in items:
                items.append(item)
        result[group]=items
    return result


def parse_form(sources, relations):
    def lines(text, fields):
        for line in text.splitlines():
            if line.strip():
                parts=line.split('|')
                if len(parts)>len(fields):
                    raise ValueError('每条记录最多三个字段，请用竖线分隔。')
                yield dict(zip(fields,parts))
    return metadata({k:list(lines(text,FIELDS[k])) for k,text in
                     [('sources',sources),('relations',relations)]})


def form_text(info):
    return {k:'\n'.join(' | '.join(row[f] for f in keys).rstrip(' |') for row in info.get(k,[]))
            for k,keys in FIELDS.items()}


def union(old, additions):
    return metadata({k:old.get(k,[])+[a for a in additions.get(k,[]) if a not in old.get(k,[])]
                     for k in FIELDS})


def merge(base, left, right):
    """Conservative three-way line merge. Ambiguous changes require a person."""
    if left==right or right==base:
        return left
    if left==base:
        return right
    src=base.splitlines(True)
    edits=[]
    for text in (left,right):
        dest=text.splitlines(True)
        if max(len(src),len(dest))>3000 or len(src)*len(dest)>2_000_000:
            return None
        for tag,i,j,a,b in SequenceMatcher(None,src,dest,autojunk=False).get_opcodes():
            if tag=='equal':
                continue
            edit=(i,j,dest[a:b])
            if edit in edits:
                continue
            for x,y,_ in edits:
                if max(i,x)<min(j,y) or (i==j and x<=i<=y) or (x==y and i<=x<=j):
                    return None
            edits.append(edit)
    for i,j,content in sorted(edits,reverse=True):
        src[i:j]=content
    result=''.join(src)
    return result if result.strip() else None


def diff(old, new):
    if old==new:
        return ''
    a=old.splitlines(True)
    b=new.splitlines(True)
    if len(a)+len(b)>12000 or len(old)+len(new)>550000:
        return '页面较长，请对照完整正文。'
    return '\n'.join(x.rstrip('\n') for x in unified_diff(a,b,'原文','新稿',n=2,lineterm=''))[:60000]


def row_info(row):
    return json.loads(row['details']) if row else metadata({})


def source_record(path, info):
    return dict(path=path, href=page_url(path), **info)


def tip(conn,path):
    return conn.execute(select(R).where(R.c.path==path).order_by(R.c.id.desc()).limit(1)).mappings().first()


def live(row):
    # A blank digest is a compensating version for a page created by a withdrawn batch.
    return row if row and row['digest'] else None


def page_at(root,path):
    try:
        return load(root,path)
    except FileNotFoundError:
        # Validate even the missing tail before a proposal may create its parent directories.
        checked(root,path,new=True,allow_missing=True)
        return None


def remember(conn, page, actor='目录同步', job='', note='', details=None):
    if page is None:
        return None
    prior=tip(conn,page.path)
    info=details if details is not None else row_info(prior)
    if prior and prior['digest']==page.rev and row_info(prior)==info:
        return prior
    value=dict(path=page.path,digest=page.rev,body=page.body,created=now(),
               actor=actor,job=job,details=encode(info),note=note)
    key=conn.execute(insert(R).values(**value)).inserted_primary_key[0]
    return dict(id=key,**value)


def signature(row):
    return str(row['id']) if row else '0'


def regular(path,limit):
    st=path.lstat()
    if (not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_size>limit or
            getattr(st,'st_file_attributes',0)&1024):
        raise ValueError('任务文件不可用或超过大小限制。')
    return path.read_bytes()


def current_heads():
    return select(func.max(R.c.id)).group_by(R.c.path)


class Core:
    def __init__(self,storage,engine=None):
        self.home=Path(storage).absolute()
        self.root=self.home/'wiki'
        if engine is None:
            self.home.mkdir(parents=True,exist_ok=True)
            db=self.home/'wiki-ledger.sqlite3'
            if db.is_symlink():
                raise ValueError('预览数据库不能是链接。')
            engine=create_engine(URL.create('sqlite',database=str(db)))
            R.metadata.create_all(engine,tables=[R,C,M,W,Q,framework_slot,question_review,claim,claim_decision,template_proposal,branch_proposal,template_edition,template_binding,country_goal,research_draft,daily_job,daily_batch,daily_item,daily_review,daily_suggestion,event_hit,event_index,budget_day,replay_day,dispatch_job,dispatch_log,feedback,feedback_cost,feedback_source])
        self.engine=engine
        self.seen={}
        self.errors={}
        self.dirty=set()

    def head(self,path):
        with self.engine.connect() as conn:
            return tip(conn,path)

    def history(self,path):
        with self.engine.connect() as conn:
            return conn.execute(select(R.c.id,R.c.actor,R.c.created,R.c.note,R.c.job,R.c.digest)
                .where(R.c.path==path).order_by(R.c.id.desc())).mappings().all()

    def version(self,key):
        with self.engine.connect() as conn:
            return conn.execute(select(R).where(R.c.id==key)).mappings().first()

    def incoming(self,pages,lookup,path):
        with self.engine.connect() as conn:
            rows=conn.execute(select(R.c.path,R.c.details).where(R.c.id.in_(current_heads())))
            return [source_record(name,rel) for name,details in rows if name in pages
                    for rel in json.loads(details)['relations'] if lookup(rel['target'])==[path]]

    def manual(self,path,body,rev,details=None,version='',note='',actor='人工编辑'):
        with LOCK:
            old=page_at(self.root,path)
            with self.engine.begin() as conn:
                head=remember(conn,old)
            if (old.rev if old else '')!=rev or (version and version!=signature(head)):
                raise FileExistsError('页面已存在或已被其他人修改。你的编辑保留在下方，请对照当前版本。')
            if not rev and live(self.head(path)):
                raise FileExistsError('历史中存在同名页面，请核实文件是否已移走。')
            url=store(self.home,path,body,rev)
            with self.engine.begin() as conn:
                remember(conn,load(self.root,path),actor,note=note,details=details)
            return url

    def observe(self):
        # Track both new and changed files, not just edits submitted through the web UI.
        from .wiki_pages import catalog
        pages, skipped = catalog(self.root,stamps=True)
        for path,stamp in pages.items():
            if self.seen.get(path)==stamp:
                continue
            with LOCK:
                try:
                    current=load(self.root,path)
                except (ValueError,OSError):
                    continue
                with self.engine.begin() as conn:
                    remember(conn,current)
                self.seen[path]=stamp
        self.seen={k:v for k,v in self.seen.items() if k in pages}
        return len(pages),len(skipped)

    def pending(self,job='',path='',all_states=False):
        stmt=select(C.c.key,C.c.path,C.c.reason,C.c.job,C.c.state,C.c.created,
                    C.c.decided,C.c.note,C.c.prior_id,C.c.result_id)
        if not all_states:
            stmt=stmt.where(C.c.state.in_(ACTIVE))
        if job:
            stmt=stmt.where(C.c.job==job)
        if path:
            stmt=stmt.where(C.c.path==path)
        with self.engine.connect() as conn:
            return conn.execute(stmt.order_by(C.c.created.desc(),C.c.path)).mappings().all()

    def lookup(self,key):
        with self.engine.connect() as conn:
            return conn.execute(select(C).where(C.c.key==key)).mappings().first()

    def stage(self,folder,task,source):
        job=folder.name
        manifest=json.loads(regular(folder/'proposals.json',512000))
        if not isinstance(manifest,dict) or manifest.get('job_id')!=job or task['id']!=job:
            raise ValueError('提案与任务号不符。')
        changes=manifest.get('changes')
        if not isinstance(changes,list) or not 1<=len(changes)<=200:
            raise ValueError('每批应含 1 至 200 个页面提案。')
        if (folder/'result.json').exists():
            raise ValueError('请选用一种交付方式，避免重复写入。')
        entries=[]
        paths=set()
        total=0
        for el in changes:
            if not isinstance(el,dict) or set(el)-{'path','base','reason','sources','relations'}:
                raise ValueError('提案字段有误。')
            path=el.get('path')
            draft=load(folder/'drafts',path)
            total+=len(draft.body.encode())
            if path.casefold() in paths or total>32*1024*1024:
                raise ValueError('页面路径重复或草稿合计超过 32 MiB。')
            paths.add(path.casefold())
            page_at(self.root,path)
            base=el.get('base')
            if not isinstance(base,str) or not re.fullmatch('(?:[a-f0-9]{64})?',base):
                raise ValueError('新页 base 应为空字符串，更新时填写原文件的 SHA-256。')
            reason=clean(el.get('reason',''),1200)
            if (folder/'review.md').exists():
                reason='Agent 另附待裁决说明，请同时查看收件箱。'+reason
            if not source or source.get('revision')!=task['item']['revision']:
                reason='原始资料已变化或移走，请先核对。'+reason
            info=metadata(el)
            if not info['sources']:
                info['sources']=[dict(name=clean(task['item']['name'].replace('|','｜')),position='',url='')]
            key=sha256((job+'\0'+path).encode()).hexdigest()
            entries.append(dict(key=key,path=path,job=job,base=base,draft=draft.body,details=encode(info),
                                reason=reason,state='ready',created=now()))
        # No page is published before every draft and its metadata have been checked.
        with self.engine.begin() as conn:
            if conn.execute(select(M.c.job).where(M.c.job==job)).first():
                raise ValueError('任务已经通过 MCP 交付。')
            conn.execute(insert(C),entries)

    def publish(self,key,choice='auto',*,expected='',version='',body='',note='',info=None):
        with LOCK:
            entry=self.lookup(key)
            if not entry or entry['state']!=('ready' if choice=='auto' else 'open'):
                raise FileExistsError('该项已经处理，请重新打开裁决记录。')
            path=entry['path']
            page=page_at(self.root,path)
            rev=page.rev if page else ''
            original=page.body if page else ''
            with self.engine.begin() as conn:
                head=remember(conn,page)
                base=conn.execute(select(R.c.body).where(R.c.path==path,R.c.digest==entry['base'])
                                    .limit(1)).scalar_one_or_none() if entry['base'] else None
                removed=not page and live(tip(conn,path)) is not None
            if choice!='auto' and (rev!=expected or version!=signature(head)):
                raise FileExistsError('裁决期间页面发生了变化，请对照最新版本再决定。')
            reason=entry['reason']
            state='applied'
            text=entry['draft']
            if choice=='auto':
                if removed or (entry['base'] and not page):
                    reason=reason or '原页面已移走，无法确认是否应该恢复。'
                elif text==original:
                    state='same'
                elif entry['base']!=rev:
                    merged=merge(base,original,text) if base is not None else None
                    if merged is None:
                        reason=reason or ('两份修改涉及同一段落。' if base is not None else '同名页面已存在或缺少原始版本。')
                    else:
                        text=merged
                        state='merged'
                if reason:
                    with self.engine.begin() as conn:
                        conn.execute(update(C).where(C.c.key==key).values(state='open',reason=reason))
                    return 'open'
            elif choice=='keep':
                state='kept'
            elif choice=='accept':
                state='accepted'
            elif choice=='edit':
                text=body
                state='edited'
            else:
                raise ValueError('未识别的裁决选项。')
            result=head
            if state!='kept':
                details=info if choice=='edit' and info is not None else union(row_info(head),row_info(entry))
                if not page or text!=original:
                    checked(self.root,path,new=True,parents=True)
                    store(self.home,path,text,rev)
                elif load(self.root,path).rev!=rev:
                    raise FileExistsError('页面已更新，请重新核对。')
                if state=='same' and row_info(head)!=details:
                    state='applied'
            with self.engine.begin() as conn:
                if state!='kept':
                    result=remember(conn,load(self.root,path),STATES[state],entry['job'],note,details)
                stmt=update(C).where(C.c.key==key,C.c.state==entry['state']).values(
                    state=state,note=note,decided=now(),prior_id=head['id'] if head else None,result_id=result['id'] if result else None)
                if conn.execute(stmt).rowcount!=1:
                    raise FileExistsError('裁决已被处理，请刷新。')
            if choice!='auto':
                self.feedback(entry['job'])
            return state

    def submission(self,job):
        with self.engine.connect() as conn:
            return conn.execute(select(M).where(M.c.job==job)).mappings().first()

    def feedback(self,job):
        # A recoverable, read-only projection of committed decisions for the next Agent.
        from .wiki_inbox import atomic_json, atomic_text, read_file
        if not re.fullmatch('[a-f0-9]{32}',job):
            return
        folder=self.home/'wiki-jobs'/job
        if not folder.exists():
            return
        try:
            for d in (folder.parent,folder):
                st=d.lstat()
                if not stat.S_ISDIR(st.st_mode) or getattr(st,'st_file_attributes',0)&1024:
                    return
            with LOCK:
                rows=self.pending(job=job,all_states=True)
                payload={'job_id':job,'complete':not any(r.state in ACTIVE for r in rows),
                         'changes':[dict(path=r.path,state=r.state,reason=r.reason,
                                  decision=r.note,before=r.prior_id,after=r.result_id,
                                  decided_at=r.decided) for r in rows]}
                if any(r.state=='withdrawn' for r in rows):
                    with self.engine.connect() as conn:
                        receipt=conn.execute(select(W).where(W.c.job==job)).mappings().one()
                    payload['withdrawal']=dict(created=receipt.created,note=receipt.note,
                                               items=json.loads(receipt['items']))
                atomic_json(folder/'decisions.json',payload)
                title='处理完成' if payload['complete'] else '处理中'
                if 'withdrawal' in payload:
                    title='已撤回'
                lines=['# Wiki 导入结果 · '+title, '', '任务 '+job, '']
                if 'withdrawal' in payload:
                    lines.extend(['撤回说明 · '+payload['withdrawal']['note'],''])
                for r in rows:
                    lines.append(f'- {STATES[r.state]} · {r.path}')
                    if r.reason:
                        lines.append('  - 待核对事项 · '+r.reason)
                    if r.note:
                        lines.append('  - 裁决说明 · '+r.note)
                receipt=self.submission(job)
                report=receipt.report if receipt else read_file(folder/'report.md')
                atomic_text(folder/'summary.md','\n'.join(lines+['','## Agent 原始报告','',report,'']))
                self.dirty.discard(job)
        except OSError:
            self.dirty.add(job)
            log.warning('Could not export Wiki decision summary for %s',job)

    def process(self,box,items):
        self.observe()
        errors={}
        completed={}
        for item in self.pending(all_states=True):
            completed.setdefault(item['job'],[]).append(item)
        for folder in box.jobs.iterdir():
            if (not re.fullmatch('[a-f0-9]{32}',folder.name) or folder.is_symlink()
                    or getattr(folder.lstat(),'st_file_attributes',0)&1024 or not folder.is_dir()):
                continue
            previous=completed.get(folder.name,[])
            if previous and all(r.state!='ready' for r in previous):
                if (folder.name in self.dirty or not (folder/'decisions.json').is_file()
                        or not (folder/'summary.md').is_file()):
                    self.feedback(folder.name)
                continue
            if not (folder/'proposals.json').is_file():
                continue
            try:
                if not (folder/'report.md').exists() or (folder/'error.md').exists():
                    continue
                if not regular(folder/'report.md',512000).decode('utf-8-sig').strip():
                    raise ValueError('缺少导入报告。')
                if folder.name not in completed:
                    task=json.loads(regular(folder/'task.json',32768))
                    if not isinstance(task,dict) or task.get('protocol')!='wiki-proposals-v1':
                        raise ValueError('旧任务请按原有方式交付。')
                    from .wiki_inbox import digest
                    key=task['item']['key']
                    if digest([key,task['item']['revision'],task['previous']])!=folder.name:
                        raise ValueError('任务资料版本不匹配。')
                    with LOCK:
                        self.stage(folder,task,items.get(key))
                    rows=self.pending(job=folder.name)
                else:
                    rows=completed[folder.name]
                for row in rows:
                    if row['state']=='ready':
                        try:
                            self.publish(row['key'])
                        except (OSError,ValueError):
                            with self.engine.begin() as conn:
                                conn.execute(update(C).where(C.c.key==row['key'],C.c.state=='ready').values(
                                    state='open',reason='目录权限或页面状态发生变化，请检查后重新决定。'))
                self.feedback(folder.name)
            except (OSError,ValueError,TypeError,KeyError,RecursionError) as exc:
                errors[folder.name]=str(exc) if type(exc) is ValueError else '请核对草稿、报告、路径和清单格式。'
                log.warning('Unprocessed Wiki proposal %s (%s)',folder.name,type(exc).__name__)
        self.errors=errors

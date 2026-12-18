"""The Markdown workspace shared with inbox agents. No external service is required."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import html
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import threading
from urllib.parse import quote, urlsplit
from uuid import uuid4

import mistune
from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

MAX_BYTES = 2 * 1024 * 1024
LINK = re.compile(r'\[\[([^\[\]\n|]{1,400})(?:\|([^\[\]\n]{1,250}))?\]\]')
HEADER = re.compile(r'(?m)^#\s+([^\n]+)')
PORTABLE = re.compile(r'[<>:"|?*\\\x00-\x1f\x7f]')
RESERVED = re.compile(r'(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', re.I)
LOCK = threading.RLock()


def checked(root:Path, name:str, *, new=False, parents=False, allow_missing=False):
    """Only plain Markdown paths within this root, without symlinked ancestors."""
    if not isinstance(name,str) or not name.lower().endswith('.md') or len(name)>640:
        raise ValueError('需要相对于 Wiki 的 Markdown 路径。')
    parts=name.split('/')
    if (PureWindowsPath(name).drive or any(not part or part.startswith('.') or
            part.endswith(('.', ' ')) or PORTABLE.search(part) or RESERVED.fullmatch(part)
            or len(part.encode('utf-8'))>255 for part in parts)):
        raise ValueError('页面路径不合法。')
    p=root
    for i,part in enumerate([None,*parts]):
        if part is not None:
            p=p/part
        try:
            st=p.lstat()
        except FileNotFoundError:
            if new and i==len(parts):
                return p
            if allow_missing:
                return root.joinpath(*parts)
            if not parents:
                raise
            p.mkdir(exist_ok=True,parents=(i==0))
            st=p.lstat()
        if stat.S_ISLNK(st.st_mode) or getattr(st,'st_file_attributes',0)&1024:
            raise ValueError('不支持链接目录或文件。')
        if i<len(parts) and not stat.S_ISDIR(st.st_mode):
            raise ValueError('页面上级目录不可用。')
        if i==len(parts) and (not stat.S_ISREG(st.st_mode) or st.st_nlink!=1):
            raise ValueError('仅支持普通文件。')
    return p


def page_url(path):
    return '/wiki/page?path='+quote(path,safe='')


@dataclass(frozen=True)
class Page:
    path:str
    title:str
    body:str
    rev:str
    updated:str
    outgoing:tuple
    @property
    def href(self):
        return page_url(self.path)


@lru_cache(maxsize=256)
def _load(path,name,mtime,ctime,size,inode):
    if size>MAX_BYTES:
        raise ValueError('单页超过 2 MiB，请将长文拆分为多张卡片。')
    with path.open('rb') as f:
        raw=f.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:
        raise ValueError('页面超长。')
    text=raw.decode('utf-8-sig')
    if not text.strip() or '\x00' in text:
        raise ValueError('页面没有可读正文。')
    heading=HEADER.search(text)
    title=heading[1].strip() if heading else path.stem
    clean=re.sub(r'(?ms)^```.*?^```[^\n]*|^~~~.*?^~~~[^\n]*|`[^`\n]*`','', text)
    links=tuple(dict.fromkeys(m[1].strip() for m in LINK.finditer(clean)))
    return Page(name,title,text,hashlib.sha256(raw).hexdigest(),
                datetime.fromtimestamp(mtime/1e9,timezone.utc).isoformat(),links)


def load(root,name):
    path=checked(root,name)
    st=path.stat()
    return _load(path,name,st.st_mtime_ns,st.st_ctime_ns,st.st_size,st.st_ino)


def proof(root,job,created):
    """Only accept a task-specific receipt and check its actual Markdown output."""
    try:
        p=job/'result.json'
        st=p.lstat()
        if (not stat.S_ISREG(st.st_mode) or getattr(st,'st_file_attributes',0)&1024 or
                st.st_nlink!=1 or st.st_size>256000):
            return [], '结果清单不可读或过大。'
        data=json.loads(p.read_bytes())
        if not isinstance(data,dict) or data.get('job_id')!=job.name:
            return [], '结果清单与任务号不符。'
        names=data.get('pages')
        if not isinstance(names,list) or not names or len(names)>2000:
            return [], '请列明本次写入的 1 至 2000 个 Markdown 页面。'
        if not all(isinstance(n,str) for n in names) or len(set(names))!=len(names):
            return [], '请提供不重复的页面相对路径。'
        pages=[]
        for name in names:
            page=load(root,name)
            if datetime.fromisoformat(page.updated).timestamp()+2 < created:
                return [], '清单包含早于本次任务的旧页面，请核对本次修改。'
            pages.append(dict(title=page.title,path=name,href=page.href))
        return pages, ''
    except FileNotFoundError:
        return [], '尚未找到结果清单或清单所列页面。'
    except (OSError,ValueError,TypeError,OverflowError,RecursionError):
        return [], '结果清单或页面无法核验，请检查路径、格式和正文。'


def catalog(root, *, stamps=False):
    pages, skipped = {}, []
    if not root.exists():
        return pages,skipped
    if root.is_symlink() or not root.is_dir() or getattr(root.lstat(),'st_file_attributes',0)&1024:
        return pages,['Wiki 目录不可用']
    def error(exc):
        skipped.append('无法读取目录')
    for base,dirs,files in os.walk(root,onerror=error):
        keep=[]
        for d in dirs:
            if d.startswith('.'):
                continue
            try:
                st=(Path(base)/d).lstat()
                if not stat.S_ISLNK(st.st_mode) and not getattr(st,'st_file_attributes',0)&1024:
                    keep.append(d)
            except OSError:
                skipped.append(d)
        dirs[:]=keep
        for f in files:
            if f.startswith('.') or not f.lower().endswith('.md'):
                continue
            name=(Path(base)/f).relative_to(root).as_posix()
            try:
                if stamps:
                    st=(Path(base)/f).lstat()
                    if (not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or
                            getattr(st,'st_file_attributes',0)&1024):
                        skipped.append(name)
                        continue
                    pages[name]=(st.st_mtime_ns,st.st_ctime_ns,st.st_ino,st.st_size)
                else:
                    pages[name]=load(root,name)
            except (OSError,ValueError):
                skipped.append(name)
    return pages,skipped


def index(pages):
    by_name={}
    for p in pages.values():
        for key in (p.title,Path(p.path).stem,p.path[:-3],p.path):
            by_name.setdefault(key.casefold(),set()).add(p.path)
    def lookup(name):
        if name in pages:
            return [name]
        return sorted(by_name.get(name.casefold(),()))
    return lookup


class Renderer(mistune.HTMLRenderer):
    def image(self,text,url,title=None):
        return '[图片] ' + html.escape(text)
    def link(self,text,url,title=None):
        try:
            link=urlsplit(url)
            if link.scheme in ('http','https') and link.hostname:
                return '<a rel="noopener noreferrer" target="_blank" href="'+html.escape(url,quote=True)+'">'+text+'</a>'
            if url.startswith(('/wiki/','/articles/','/focus/','/events/','/workbench/')) and '\\' not in url:
                return super().link(text,url,title)
        except ValueError:
            pass
        return text


def markdown(text,lookup,*,renderer=None):
    def parse(inline,match,state):
        m=LINK.fullmatch(match[0])
        if m is None:
            return None
        name=m[1].strip()
        paths=lookup(name)
        url=page_url(paths[0]) if len(paths)==1 else '/wiki?q='+quote(name,safe='')
        state.append_token({'type':'link','attrs':{'url':url},
                            'children':[{'type':'text','raw':m[2] or name}]})
        return match.end()
    def plugin(md):
        md.inline.register('wikilink',LINK.pattern,parse,before='link')
    return mistune.create_markdown(escape=True, renderer=renderer or Renderer(escape=True),plugins=[plugin,'table'])(text)


def versions_dir(storage,name,*,create=False):
    parent=storage/'wiki-history'
    folder=parent/hashlib.sha256(name.encode()).hexdigest()
    for d in (parent,folder):
        if create:
            d.mkdir(exist_ok=True)
        if not d.exists() and not d.is_symlink():
            return None
        if d.is_symlink() or getattr(d.lstat(),'st_file_attributes',0)&1024 or not d.is_dir():
            raise ValueError('无法安全读取历史记录。')
    return folder


def revisions(storage,name):
    folder=versions_dir(storage,name)
    if not folder:
        return []
    history=[]
    for p in folder.iterdir():
        if re.fullmatch('[a-f0-9]{64}\\.md',p.name):
            st=p.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_nlink==1 and not getattr(st,'st_file_attributes',0)&1024:
                history.append((p.stem,datetime.fromtimestamp(st.st_mtime,timezone.utc).isoformat()))
    return sorted(history,key=lambda h:h[1],reverse=True)


def store(storage,name,body,rev):
    if not body.strip() or '\x00' in body or len(body.encode())>MAX_BYTES:
        raise ValueError('请输入有效正文，单页最多 2 MiB。')
    with LOCK:
        root=storage/'wiki'
        root.mkdir(exist_ok=True,parents=True)
        path=checked(root,name,new=True,parents=not rev)
        old=load(root,name) if path.exists() else None
        if (old.rev if old else '') != rev:
            raise FileExistsError('页面已存在或已被其他人修改。你的编辑保留在下方，请对照当前版本。')
        if old:
            snapshot=path.read_bytes()
            if hashlib.sha256(snapshot).hexdigest()!=old.rev:
                raise FileExistsError('备份时页面已被修改，请对照当前版本。')
            folder=versions_dir(storage,name,create=True)
            try:
                with (folder/(old.rev+'.md')).open('xb') as out:
                    out.write(snapshot)
            except FileExistsError:
                if load(folder,old.rev+'.md').rev!=old.rev:
                    raise ValueError('历史页与版本编号不符。')
        tmp=path.with_name('.'+uuid4().hex)
        try:
            with tmp.open('x',encoding='utf-8',newline='') as f:
                f.write(body)
            if old:
                if load(root,name).rev!=rev:
                    raise FileExistsError('保存时检测到并发更新，请对照当前版本。')
                tmp.replace(path)
            else:
                os.link(tmp,path)
        finally:
            tmp.unlink(missing_ok=True)
    return page_url(name)


def register(app,storage_root,render,*,dispatch_options=None):
    storage=Path(storage_root).absolute()
    root=storage/'wiki'
    from . import wiki_core as wk, wiki_review
    core=app.state.wiki_core=wk.Core(storage,getattr(app.state,'engine',None))
    wiki_review.register(app,core,render)
    from . import wiki_mcp, wiki_explore, wiki_withdraw, wiki_schedule, wiki_atlas, wiki_reader, wiki_claim_routes, wiki_branch_routes, wiki_edition_routes, wiki_goal_routes, wiki_task_routes, wiki_daily_routes, wiki_budget_routes
    wiki_explore.register(app,core,render)
    wiki_schedule.register(app,core,render)
    wiki_atlas.register(app,core,render)
    wiki_goal_routes.register(app,core,render)
    wiki_task_routes.register(app,core,render)
    wiki_budget_routes.register(app,core,render)
    from . import wiki_replay_routes
    wiki_replay_routes.register(app,core,render)
    wiki_daily_routes.register(app,core,render)
    wiki_claim_routes.register(app,core,render)
    wiki_branch_routes.register(app,core,render)
    wiki_edition_routes.register(app,core,render)
    wiki_reader.register(app,core,render)
    wiki_withdraw.register(app,core,render)
    wiki_mcp.register(app,core)
    from . import wiki_dispatch_routes
    wiki_dispatch_routes.register(app,core,render,dispatch_options)
    from . import wiki_feedback_routes
    wiki_feedback_routes.register(app,app.state.wiki_dispatch,render)
    from . import wiki_desk
    wiki_desk.register(app,core,render)
    from . import wiki_probe_routes
    wiki_probe_routes.register(app,render)

    @app.get('/wiki/agent',include_in_schema=False)
    def agent():
        return render('wiki_agent.html',active='wiki',config=app.state.wiki_mcp)

    if hasattr(app.state,'wiki_inbox'):
        app.state.wiki_inbox.core=core
        app.state.wiki_inbox.mcp_proposals=app.state.wiki_mcp["propose"]

    def retrieve(path):
        try:
            return load(root,path)
        except (ValueError,OSError) as exc:
            raise HTTPException(404,'页面不存在或无法读取。') from exc

    @app.get('/wiki',include_in_schema=False)
    def wiki_home(q:str=Query('',max_length=400),start:int=Query(0,ge=0),folder:str=Query('',max_length=640)):
        pages,skipped=catalog(root)
        term=q.strip().casefold()
        folders=sorted({p.path.split('/')[0] for p in pages.values() if '/' in p.path})
        hits=[p for p in pages.values() if (not folder or p.path.startswith(folder+'/')) and (not term or any(
            term in x.casefold() for x in (p.title,p.path,p.body)))]
        hits.sort(key=lambda p:p.updated,reverse=True)
        if term:
            hits.sort(key=lambda p:term not in p.title.casefold())
        if start>=len(hits):
            start=0
        from .wiki_desk import overview
        summary=overview(core,app.state.wiki_dispatch) if not (q or folder or start) else None
        return render('wiki_home.html',active='wiki',q=q,items=hits[start:start+30],total=len(hits),
                      folder=folder,folders=folders,summary=summary,
                      start=start,skipped=skipped,root=str(root),count=len(pages),pending=len(core.pending()))

    @app.get('/wiki/page',include_in_schema=False)
    def wiki_read(path:str,q:str=Query('',max_length=400),start:int=Query(0,ge=0),folder:str=Query('',max_length=640)):
        page=retrieve(path)
        pages,_=catalog(root)
        lookup=index(pages)
        back=[p for p in pages.values() if p.path!=path and any(
            lookup(v)==[path] for v in p.outgoing)]
        links=[(name,lookup(name)) for name in page.outgoing]
        try:
            history=revisions(storage,path)
        except (ValueError,OSError):
            history=None
        head=core.head(path)
        info=wk.row_info(head)
        for rel in info['relations']:
            targets=lookup(rel['target'])
            rel['url']=page_url(targets[0]) if len(targets)==1 else '/wiki?q='+quote(rel['target'],safe='')
        return render('wiki_read.html',active='wiki',page=page,q=q,start=start,folder=folder,backlinks=back,links=links,
                      prose=markdown(page.body,lookup),history=history,
                      info=info,versions=core.history(path),pending=core.pending(path=path),
                      incoming=core.incoming(pages,lookup,path),synced=head and head.digest==page.rev)

    @app.get('/wiki/edit',include_in_schema=False)
    def wiki_edit(path:str='',title:str=Query('',max_length=120),restore:str=Query('',pattern='^(?:[0-9a-f]{64})?$')):
        page=retrieve(path) if path else None
        text=page.body if page else ('# '+title+'\n\n' if title else '')
        if restore:
            try:
                folder=versions_dir(storage,path)
                if not page or not folder:
                    raise ValueError()
                prior=load(folder,restore+'.md')
                if prior.rev!=restore:
                    raise ValueError()
                text=prior.body
            except (OSError,ValueError):
                raise HTTPException(404,'找不到有效的历史版本。') from None
        head=core.head(path) if path else None
        return render('wiki_edit.html',active='wiki',path=path,title=title,rev=page.rev if page else '',
                      body=text,restore=restore,version=wk.signature(head) if head else '',**wk.form_text(wk.row_info(head)))

    @app.post('/wiki/save',include_in_schema=False)
    def wiki_save(request:Request, path:str=Form(''),title:str=Form(''),
                  body:str=Form(''),rev:str=Form(''),version:str=Form(''),note:str=Form(''),
                  sources:str=Form(''),relations:str=Form(''),extra:str=Form('')):
        wiki_review.local(request)
        try:
            if path and not rev or rev and not path:
                raise ValueError('缺少原始版本标识，请重新打开页面。')
            if not path and (not title.strip() or '/' in title or len(title)>120):
                raise ValueError('请输入不含斜线的页面名称，最多 120 个字符。')
            if len(note)>1200 or '\x00' in note:
                raise ValueError('修改说明过长或格式有误。')
            data=wk.parse_form(sources,relations) if extra or sources or relations else None
            url=core.manual(path or title.strip()+'.md',body.replace('\r\n','\n'),rev,data,version,note.strip())
        except (ValueError,OSError) as exc:
            message=str(exc) if isinstance(exc,ValueError) or (isinstance(exc,FileExistsError) and not exc.errno) else '保存失败，请检查页面名称和目录权限。'
            response=render('wiki_edit.html',active='wiki',path=path,title=title,rev=rev,body=body,error=message,version=version,note=note,sources=sources,relations=relations)
            response.status_code=409 if isinstance(exc,FileExistsError) else 422
            return response
        return RedirectResponse(url,303)

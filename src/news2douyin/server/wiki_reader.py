"""Three-column reader over the exact synchronized snapshot used by research."""
from __future__ import annotations

import posixpath
from urllib.parse import parse_qs, unquote, urlsplit

from fastapi import HTTPException, Query

from . import wiki_framework as fw
from . import wiki_pages as pages
from . import wiki_planning as planning


class ReaderRenderer(pages.Renderer):
    def __init__(self,current,docs,browse):
        super().__init__(escape=True)
        self.current=current
        self.docs=docs
        self.browse=browse

    def link(self,text,url,title=None):
        try:
            u=urlsplit(url)
        except ValueError:
            return text
        if not u.scheme and not u.netloc and not url.startswith('//') and '\\' not in url:
            if u.path=='/wiki/page':
                target=parse_qs(u.query).get('path',[''])[0]
            elif u.path=='/wiki':
                name=parse_qs(u.query).get('q',[''])[0]
                if name:
                    return super().link(text,self.browse(alias=name[:400],search='',folder=''),title)
                return super().link(text,url,title)
            elif not u.path.startswith('/') and u.path.lower().endswith('.md'):
                target=posixpath.normpath(posixpath.join(posixpath.dirname(self.current),unquote(u.path)))
            else:
                target=None
            if target in self.docs:
                return super().link(text,self.browse(path=target),title)
        return super().link(text,url,title)


def build(core,path='',subject='',domain='',question=0,search='',folder='',alias='',start=0):
    snap=core.research_index.read()
    docs=snap.docs
    questions=fw.questions(core,snap)
    by_key={q['id']:q for q in questions}
    if question and question not in by_key:
        raise HTTPException(404,'研究问题不存在。')
    current=by_key.get(question)
    if current:
        subject,domain=current['subject'],current['domain']
    subset=[q for q in questions if (not subject or q['subject']==subject)
            and (not domain or q['domain']==domain) and (not question or q['id']==question)]
    filtered=bool(subject or domain or question)
    scoped=filtered and not alias and not (current and search.strip())
    bindings=[]
    scope=set()
    if scoped:
        for q in subset:
            scope.update(ref['path'] for ref in q['refs'] if ref['path'] in docs)
            scope.update(d.page.path for d in planning.matches(snap,q['keywords']))
    lookup=pages.index({k:d.page for k,d in docs.items()})
    if alias:
        choices=lookup(alias)
    elif search.strip():
        choices=[i['path'] for i in snap.rank(search)]
    else:
        choices=sorted(docs,key=lambda k:(-docs[k].version,k))
    if scoped:
        choices=[k for k in choices if k in scope]
    directories=sorted({k.split('/',1)[0] for k in docs if '/' in k})
    if folder:
        choices=[k for k in choices if k.startswith(folder+'/')]
    notice=''
    if path and path not in docs:
        notice='这个页面已移走或尚未同步。请重新选择，或在知识库检查目录。'
    elif path and path not in choices:
        notice='当前页在筛选范围之外。左侧仍保留原来的阅读列表。'
    elif not path and not alias and choices:
        path=choices[start] if start<len(choices) else choices[0]
    elif not path and alias and len(choices)==1:
        path=choices[0]
    doc=docs.get(path)
    position=choices.index(path) if path in choices else -1
    if start>=len(choices):
        start=0
    if position>=0 and not start<=position<start+40:
        start=position//40*40
    params=dict(subject=subject,domain=domain,question=question,search=search,folder=folder,alias=alias)
    def browse(**kw):
        return fw.url('/wiki/reader',**{**params,**kw})
    def page_link(p):
        return dict(path=p,title=docs[p].page.title[:180],href=browse(path=p))
    body=''
    links=[]
    incoming=[]
    missing=[]
    if doc:
        renderer=ReaderRenderer(path,docs,browse)
        body=pages.markdown(doc.page.body,lookup,renderer=renderer)
        for link in snap.links.get(path,()):
            rel=dict(kind=link.kind,note=link.note,via=link.via)
            if link.origin==path:
                links.append(dict(page_link(link.resolved),**rel))
            else:
                incoming.append(dict(page_link(link.origin),**rel))
        for edge in snap.issues.get(path,()):
            missing.append(dict(title=edge.target,kind=edge.kind,hits=len(edge.candidates),
                                href=browse(alias=edge.target,search='',folder='')))
        bindings=[q for q in questions if any(ref['path']==path for ref in q['refs'])]
    return dict(doc=doc,body=body,info=snap.info,notice=notice,items=[page_link(p) for p in choices[start:start+40]],
                total=len(choices),start=start,position=position,browse=browse,url=fw.url,
                previous=page_link(choices[position-1]) if position>0 else None,
                following=page_link(choices[position+1]) if 0<=position<len(choices)-1 else None,
                links=links,incoming=incoming,issues=missing,bindings=bindings,current=current,
                subjects=sorted({q['subject'] for q in questions}),domains=sorted({q['domain'] for q in questions}),
                directories=directories,options=subset if filtered and not question else [],**params)


def register(app,core,render):
    @app.get('/wiki/reader',include_in_schema=False)
    def reader(path:str=Query('',max_length=640),subject:str=Query('',max_length=80),
               domain:str=Query('',max_length=80),question:int=Query(0,ge=0),search:str=Query('',max_length=200),
               folder:str=Query('',max_length=255),alias:str=Query('',max_length=640),start:int=Query(0,ge=0)):
        response=render('wiki_reader.html',active='wiki',
            **build(core,path,subject,domain,question,search,folder,alias,start))
        response.headers['Cache-Control']='no-store'
        return response

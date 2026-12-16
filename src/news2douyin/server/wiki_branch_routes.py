"""Research branch discovery, bounded list views and human-only review."""
from urllib.parse import urlencode

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError

from . import wiki_branches as br, wiki_framework as fw
from .wiki_review import local

B,Q=br.B,br.Q
SIZE=25


def register(app,core,render):
    def show(template,**ctx):
        response=render('wiki_'+template+'.html',active='wiki',states=br.STATES,
                        sources=br.SOURCES,levels=fw.LEVELS,url=fw.url,**ctx)
        response.headers['Cache-Control']='no-store'
        return response

    def checked(request,fn,*args):
        local(request)
        try:
            return fn(core,*args)
        except KeyError as exc:
            raise HTTPException(404,'找不到这项提议。') from exc
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        except FileExistsError as exc:
            raise HTTPException(409,str(exc) or '资料已变化，请刷新后再试。') from exc
        except IntegrityError as exc:
            raise HTTPException(409,'另一次操作已提交，请刷新。') from exc

    @app.get('/wiki/branches',include_in_schema=False)
    def board(q:int=Query(0,ge=0),find:str=Query('',max_length=140),state:str='',
              start:int=Query(0,ge=0),offset:int=Query(0,ge=0),
              matched:int|None=Query(None,ge=0),changed:int=Query(0,ge=0),targets:int=Query(0,ge=0),
              ambiguous:int=Query(0,ge=0),skipped:int=Query(0,ge=0)):
        if state not in ('','pending','accepted','dismissed'):
            raise HTTPException(422,'未知筛选条件。')
        snap=core.research_index.read()
        row=parent=None
        options=[]
        with core.engine.connect() as conn:
            stmt=select(B)
            if q:
                row=conn.execute(select(Q).where(Q.c.id==q)).mappings().first()
                if not row:
                    raise HTTPException(404,'研究问题不存在。')
                parent=br.parent_of(conn,q)
                stmt=stmt.where(B.c.parent_id==q)
            else:
                questions=select(Q.c.id,Q.c.title,Q.c.subject,Q.c.domain)
                if find.strip():
                    term=find.strip()
                    questions=questions.where(Q.c.subject.contains(term,autoescape=True) |
                                              Q.c.domain.contains(term,autoescape=True) |
                                              Q.c.title.contains(term,autoescape=True))
                options=conn.execute(questions.order_by(Q.c.updated.desc(),Q.c.id)
                                     .offset(offset).limit(9)).mappings().all()
            counts=dict(conn.execute(stmt.with_only_columns(B.c.state,func.count())
                                     .group_by(B.c.state)).all())
            total=counts.get(state,0) if state else sum(counts.values())
            if state:
                stmt=stmt.where(B.c.state==state)
            if start>=total:
                start=0
            records=conn.execute(stmt.order_by((B.c.state=='pending').desc(),B.c.id.desc())
                                 .offset(start).limit(SIZE)).mappings().all()
            ids={r.parent_id for r in records}
            parents={p.id:p for p in conn.execute(select(Q).where(Q.c.id.in_(ids))).mappings()}
        entries=[br.describe(b,parents.get(b.parent_id),snap) for b in records]
        return show('branches',q=row,parent=parent,entries=entries,counts=counts,options=options,
                    find=find,state=state,start=start,total=total,offset=offset,size=SIZE,info=snap.info,
                    matched=matched,changed=changed,targets=targets,ambiguous=ambiguous,
                    skipped=skipped,cap=br.MAX_BATCH)

    @app.post('/wiki/branches/scan/{q}',include_in_schema=False)
    def scan(request:Request,q:int,version:int=Form(...)):
        report=checked(request,br.scan,q,version)
        return RedirectResponse('/wiki/branches?'+urlencode(dict(q=q,**report)),303)

    @app.get('/wiki/branches/{key}',include_in_schema=False)
    def detail(key:int):
        snap=core.research_index.read()
        with core.engine.connect() as conn:
            b=conn.execute(select(B).where(B.c.id==key)).mappings().first()
            if not b:
                raise HTTPException(404,'找不到这项提议。')
            q=conn.execute(select(Q).where(Q.c.id==b.parent_id)).mappings().first()
            child=conn.execute(select(Q).where(Q.c.id==b.child_id)).mappings().first() if b.child_id else None
        return show('branch',b=br.describe(b,q,snap),q=q,child=child)

    @app.post('/wiki/branches/{key}',include_in_schema=False)
    def review(request:Request,key:int,token:str=Form(...),choice:str=Form(...),note:str=Form(''),
               title:str=Form(''),keywords:str=Form(''),target:int=Form(1)):
        checked(request,br.decide,key,token,choice,note,title,keywords,target)
        return RedirectResponse('/wiki/branches/'+str(key),303)

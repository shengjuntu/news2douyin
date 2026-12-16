"""Read-only comparisons, web-only decisions and manual posting."""
from collections import Counter
import json

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from . import wiki_framework as fw, wiki_claims as claims, wiki_planning as planning
from .wiki_review import local


def register(app,core,render):
    def show(name,**ctx):
        response=render('wiki_'+name+'.html',active='wiki',statuses=claims.STATES,
                        kinds=claims.KINDS,levels=fw.LEVELS,url=fw.url,**ctx)
        response.headers['Cache-Control']='no-store'
        return response

    def checked(request,callback,*args,**kwargs):
        local(request)
        try:
            return callback(core,*args,**kwargs)
        except (KeyError,ValueError,FileExistsError) as exc:
            code=404 if isinstance(exc,KeyError) else 409 if isinstance(exc,FileExistsError) else 422
            msg='找不到该主张组。' if code==404 else str(exc) or '资料已更新，请重新核对。'
            raise HTTPException(code,msg) from exc

    def question(key):
        with core.engine.connect() as conn:
            row=conn.execute(select(fw.Q).where(fw.Q.c.id==key)).mappings().first()
        if row is None:
            raise HTTPException(404,'找不到该问题。')
        return row

    @app.get('/wiki/claims',include_in_schema=False)
    def queue(q:int=Query(0,ge=0),state:str='',search:str=Query('',max_length=140),
              start:int=Query(0,ge=0),job:str=Query('',pattern='^(?:[a-f0-9]{32})?$')):
        if state and state not in claims.STATES:
            raise HTTPException(422,'未知筛选条件。')
        row=question(q) if q else None
        snap=core.research_index.read()
        with core.engine.connect() as conn:
            all_groups=claims.groups(conn,snap,question=q,job=job)
        ready=[g for g in all_groups if g['accepted']]
        needle=search.strip().casefold()
        items=[g for g in all_groups if not needle or any(needle in g[k].casefold() for k in
               ['subject','domain','title','entity','qualifier','predicate','scope'])]
        counts=Counter(g['state'] for g in items)
        if state:
            items=[g for g in items if g['state']==state]
        if start>=len(items):
            start=0
        return show('claims',q=row,job=job,groups=items[start:start+30],total=len(items),counts=counts,
                    state=state,search=search,start=start,ready=ready if q else [],info=snap.info)

    @app.get('/wiki/claims/group/{key}',include_in_schema=False)
    def compare(key:str):
        snap=core.research_index.read()
        with core.engine.connect() as conn:
            rows=claims.groups(conn,snap,keys=[key],detail=True)
            if not rows:
                raise HTTPException(404,'找不到该主张组。')
            D=claims.D
            history=[dict(r,selected=json.loads(r.selected)) for r in conn.execute(
                      select(D).where(D.c.group_key==key).order_by(D.c.id.desc())).mappings()]
        g=rows[0]
        return show('comparison',g=g,history=history,variants={o['key']:o for o in g['options']})

    @app.post('/wiki/claims/group/{key}',include_in_schema=False)
    def decide(request:Request,key:str,token:str=Form(...),selected:list[int]=Form([]),
               choice:str=Form(...),note:str=Form('')):
        if choice not in ('accept','dismiss'):
            raise HTTPException(422,'未知操作。')
        checked(request,claims.decide,key,token,selected,note,dismiss=choice=='dismiss')
        return RedirectResponse('/wiki/claims/group/'+key,303)

    @app.post('/wiki/claims/post/{q}',include_in_schema=False)
    def post(request:Request,q:int,version:int=Form(...),decisions:list[int]=Form([]),
             level:int=Form(...),note:str=Form('')):
        saved=checked(request,claims.post,q,version,decisions,level,note)
        return RedirectResponse(f'/wiki/atlas/question/{q}?saved={saved}',303)

    @app.get('/wiki/claims/new/{q}',include_in_schema=False)
    def new(q:int,version:int=Query(0,ge=0),find:str=Query('',max_length=200),
            start:int=Query(0,ge=0),like:str=Query('',max_length=64)):
        row=question(q)
        snap=core.research_index.read()
        seed={}
        if like:
            with core.engine.connect() as conn:
                C=claims.C
                seed=conn.execute(select(C.c.entity,C.c.qualifier,C.c.predicate,C.c.scope).where(
                    C.c.question_id==q,C.c.group_key==like,C.c.question_identity==row.identity)).mappings().first()
                if not seed:
                    raise HTTPException(409,'问题已更改，无法沿用原来的比较范围。')
        doc=None
        items=[]
        if version:
            doc=next((d for d in snap.docs.values() if d.version==version),None)
            if not doc:
                raise HTTPException(409,'该版本已不是同步中的当前版本。')
        elif find.strip():
            items=[snap.docs[i['path']] for i in snap.rank(find)]
        else:
            items=planning.matches(snap,row.keywords)
        return show('statement',q=row,doc=doc,seed=seed,like=like,find=find,start=start,total=len(items),
                    items=[d.brief() for d in items[start:start+20]])

    @app.post('/wiki/claims/new/{q}',include_in_schema=False)
    def submit(request:Request,q:int,question_version:int=Form(...),version:int=Form(...),
               entity:str=Form(''),qualifier:str=Form(''),predicate:str=Form(''),scope:str=Form(''),
               value:str=Form(''),kind:str=Form(''),reason:str=Form(''),quote:str=Form(''),
               start:int|None=Form(None)):
        raw=dict(entity=entity,qualifier=qualifier,predicate=predicate,scope=scope,value=value,
                 kind=kind,reason=reason,quote=quote.replace('\r\n','\n'),version=version,start=start)
        result=checked(request,claims.submit,q,question_version,[raw])
        return RedirectResponse(next(iter(result['groups'].values())),303)

    @app.get('/wiki/claims/templates',include_in_schema=False)
    def proposals(q:int=Query(0,ge=0)):
        with core.engine.connect() as conn:
            data=conn.execute(select(fw.P).order_by(fw.P.c.id.desc())).mappings().all()
        return show('promote',q=question(q) if q else None,proposals=data)

    @app.post('/wiki/claims/templates/new/{q}',include_in_schema=False)
    def suggest(request:Request,q:int,version:int=Form(...),title:str=Form(''),
                terms:str=Form(''),reason:str=Form('')):
        key=checked(request,fw.suggest,q,version,title,terms,reason)
        return RedirectResponse(f'/wiki/claims/templates#t{key}',303)

    @app.post('/wiki/claims/templates/rule/{key}',include_in_schema=False)
    def rule(request:Request,key:int,choice:str=Form(...),note:str=Form('')):
        checked(request,fw.rule_template,key,choice,note)
        return RedirectResponse(f'/wiki/claims/templates#t{key}',303)

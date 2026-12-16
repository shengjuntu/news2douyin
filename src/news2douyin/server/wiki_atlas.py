"""Knowledge coverage, template selection and traceable human assessments."""
from __future__ import annotations

import json

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select

from . import wiki_framework as fw, wiki_branches as br
from . import wiki_planning as planning
from .countries import directory_context
from .wiki_review import local

STATUS={'missing':'待研究','declared':'待核对','stale':'需复核','partial':'部分确认','met':'已达标'}


def register(app,core,render):
    def show(name,**ctx):
        if 'templates' not in ctx:
            ctx['templates']=fw.templates_for(core)
        result=render(name+'.html',active='wiki',levels=fw.LEVELS,
                      status_labels=STATUS,url=fw.url,states=planning.STATES,**ctx)
        result.headers['Cache-Control']='no-store'
        return result

    @app.get('/wiki/atlas',include_in_schema=False)
    def atlas(search:str=Query('',max_length=80),domain:str=Query('',max_length=80),
              gaps:bool=False,start:int=Query(0,ge=0),added:int=Query(0,ge=0),kept:int=Query(0,ge=0)):
        snap=core.research_index.read()
        try:
            model=fw.matrix(core,snap,search.strip(),domain,gaps)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        total=len(model['rows'])
        if start>=total:
            start=0
        model['rows']=model['rows'][start:start+40]
        return show('wiki_atlas',model=model,search=search,domain=domain,gaps=gaps,total=total,
                    start=start,added=added,kept=kept,info=snap.info)

    @app.get('/api/wiki/atlas')
    def export():
        snap=core.research_index.read()
        data=fw.matrix(core,snap)
        return JSONResponse(dict(data,source=snap.info),
                  headers={'Cache-Control':'no-store','Content-Disposition':'attachment; filename="wiki-coverage.json"'})

    def template_form(subject,domain,depth,priority,chosen=None,error=''):
        with core.engine.connect() as conn:
            catalog,numbers=fw.catalogue(conn)
            subjects=conn.execute(select(fw.Q.c.subject).distinct()).scalars().all()
        choices=list(dict.fromkeys(sorted(subjects)+[r['zh'] for r in directory_context()['countries']]))
        if chosen is None:
            chosen={s[0] for d,rows in catalog.items() if not domain or d==domain for s in rows
                    if domain or (d in ('政府机构','贸易政策') and not s[0].startswith('local-'))}
        return show('wiki_templates',templates=catalog,numbers=numbers,subjects=subject,domain=domain,choices=choices,depth=depth,
                    priority=priority,chosen=chosen,error=error,compound_names=fw.compound_names())

    @app.get('/wiki/atlas/templates',include_in_schema=False)
    def templates(subject:str=Query('',max_length=80),domain:str=Query('',max_length=80),planned:bool=False,slot:str=Query('',max_length=80)):
        if planned:
            from . import wiki_goals as goals
            goal=goals.board(core)['cells'].get((goals.norm(subject),domain))
            if not goal or not goal['target'] or domain not in fw.TEMPLATES:
                raise HTTPException(409,'规划已变化，请回到国别规划。')
            missing={item['code'] for item in goal['checks'] if not item['id']}
            if slot and slot not in missing:
                raise HTTPException(409,'该问题已登记或已移出目标，请重新试排。')
            return template_form(subject,domain,goal['target'],goal['priority'],{slot} if slot else missing)
        return template_form(subject,domain,3,3)

    @app.post('/wiki/atlas/templates',include_in_schema=False)
    def apply(request:Request,subjects:str=Form(''),slots:list[str]=Form([]),
              depth:int=Form(3),priority:int=Form(3),editions:str=Form('')):
        local(request)
        try:
            versions=json.loads(editions) if editions else None
            if editions and not isinstance(versions,dict):
                raise ValueError('模板版本格式不正确。')
            result=fw.apply_templates(core,subjects,slots,depth,priority,versions)
        except (ValueError,FileExistsError) as exc:
            resp=template_form(subjects,'',depth,priority,set(slots),str(exc))
            resp.status_code=409 if isinstance(exc,FileExistsError) else 422
            return resp
        selected=result.pop('subjects')
        return RedirectResponse(fw.url('/wiki/atlas',search=selected[0] if len(selected)==1 else '',**result),303)

    @app.get('/wiki/atlas/cell',include_in_schema=False)
    def cell(subject:str=Query(...,min_length=1,max_length=80),domain:str=Query(...,min_length=1,max_length=80)):
        snap=core.research_index.read()
        rows=[q for q in fw.questions(core,snap) if q['subject']==subject and q['domain']==domain]
        with core.engine.connect() as conn:
            bindings=dict(conn.execute(select(fw.B.c.question_id,fw.B.c.number)
                      .join(fw.Q,fw.B.c.question_id==fw.Q.c.id)
                      .where(fw.Q.c.subject==subject,fw.Q.c.domain==domain)).all())
            origins={r.child_id:r for r in conn.execute(select(br.B.c.id,br.B.c.child_id,br.B.c.parent_id,
                     br.B.c.parent_title).join(fw.Q,br.B.c.child_id==fw.Q.c.id)
                     .where(fw.Q.c.subject==subject,fw.Q.c.domain==domain)).mappings()}
        for q in rows:
            q['edition']=bindings.get(q['id'],1)
            q['origin']=origins.get(q['id'])
            hits=planning.matches(snap,q['keywords'])
            q.update(matched=len(hits),examples=[d.brief() for d in hits[:3]])
        rows.sort(key=lambda q: (q['coverage']!='stale',q['coverage']=='met',-q['gap'],q['id']))
        return show('wiki_cell',subject=subject,domain=domain,records=rows,stats=fw.summarize(rows))

    @app.get('/wiki/atlas/question/{key}',include_in_schema=False)
    def question(key:int,find:str=Query('',max_length=200),pick:str=Query('',max_length=640),
                 start:int=Query(0,ge=0),saved:int=Query(0,ge=0)):
        snap=core.research_index.read()
        with core.engine.connect() as conn:
            row=conn.execute(select(fw.Q).where(fw.Q.c.id==key)).mappings().first()
            origin=br.parent_of(conn,key)
            history=conn.execute(select(fw.V).where(fw.V.c.question_id==key)
                                 .order_by(fw.V.c.id.desc())).mappings().all()
        if not row:
            raise HTTPException(404,'找不到研究问题。')
        latest=history[0] if history else None
        info=fw.status(row,fw.review_rows(core,snap,[key]).get(key),snap)
        current={r['path']:r['version'] for r in info['refs'] if r['valid']}
        selected=[r['path'] for r in info['refs'] if r['path'] in snap.docs]
        if pick and pick not in snap.docs:
            raise HTTPException(409,'页面未同步或已被移走，请回到问题重新选页。')
        if pick:
            selected.insert(0,pick)
        selected=list(dict.fromkeys(selected))
        candidates=([r['path'] for r in snap.rank(find)] if find.strip() else
                    [d.page.path for d in planning.matches(snap,row.keywords)])
        other=[p for p in candidates if p not in selected]
        if start>=len(other):
            start=0
        pages=[dict(snap.docs[p].brief(),pinned=p in current,picked=p==pick)
               for p in selected+other[start:start+12]]
        records=[dict(r,refs=json.loads(r.refs)) for r in history]
        return show('wiki_assess',q=row,origin=origin,info=info,history=records,pages=pages,other=len(other),
                    start=start,find=find,pick=pick,saved=saved and latest and latest.id==saved)

    @app.post('/wiki/atlas/question/{key}',include_in_schema=False)
    def confirm(request:Request,key:int,version:int=Form(...),level:int=Form(...),note:str=Form(''),
                refs:list[int]=Form([])):
        local(request)
        try:
            saved=fw.record(core,key,version,level,note,refs)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        except FileExistsError as exc:
            raise HTTPException(409,'问题或引用页面发生变化，未确认。请重新打开并核对版本。') from exc
        return RedirectResponse(fw.url('/wiki/atlas/question/'+str(key),saved=saved),303)

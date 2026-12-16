"""Plan before registering questions. A plan update is always previewed first."""
from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select

from . import wiki_framework as fw, wiki_goals as goals
from .wiki_review import local

ROOT='/wiki/country-plan'


def register(app,core,render):
    def show(name,**ctx):
        response=render('wiki_goal_'+name+'.html',active='wiki',base=ROOT,levels=fw.LEVELS,
                        scopes=goals.SCOPES,labels=goals.LABELS,url=fw.url,**ctx)
        response.headers['Cache-Control']='no-store'
        return response

    @app.get(ROOT,include_in_schema=False)
    def overview(search:str=Query('',max_length=80),domain:str=Query('',max_length=80),
                 state:str='',show_all:bool=False,start:int=Query(0,ge=0),saved:int=0):
        model=goals.board(core)
        try:
            view=goals.matrix(model,search,domain,state,show_all)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        total=len(view['rows'])
        if start>=total:
            start=0
        view['rows']=view['rows'][start:start+30]
        return show('board',view=view,domains=model['domains'],rules=model['rules'],
                    total=total,start=start,saved=saved,date=model['date'],info=model['info'],
                    filters=dict(search=search,domain=domain,state=state,show_all=show_all),
                    directory_count=len(goals.directory()))

    @app.get('/api/wiki/country-plan')
    def export():
        model=goals.board(core)
        return JSONResponse(dict(date=model['date'],domains=model['domains'],source=model['info'],labels=goals.LABELS,
                    rules=model['rules'],cells=sorted(model['cells'].values(),key=goals.rank)),
                    headers={'Cache-Control':'no-store','Content-Disposition':'attachment; filename="country-plan.json"'})

    @app.get(ROOT+'/cell',include_in_schema=False)
    def cell(subject:str=Query(...,min_length=1,max_length=80),domain:str=Query(...,min_length=1,max_length=80)):
        model=goals.board(core)
        code=goals.norm(subject)
        row=model['cells'].get((code,domain)) or goals.blank(subject,domain)
        rules=[r for r in model['rules'] if r['series'] in row['sources']]
        focus=next((r for r in model['rules'] if r['scope']=='focus' and r['domain']==domain
                    and goals.norm(r['label'])==code),None)
        return show('cell',cell=row,rules=rules,focus=focus,date=model['date'],built_in=domain in fw.TEMPLATES)

    def form_page(data,error='',status=200):
        with core.engine.connect() as conn:
            subjects=conn.scalars(select(fw.Q.c.subject).distinct()).all()
            domains=conn.scalars(select(fw.Q.c.domain).distinct()).all()
            domains.extend(r['domain'] for r in goals.latest(conn))
        history=goals.history(core,data['series']) if data['series'] else []
        response=show('editor',form=data,error=error,history=history,
                      subjects=list(dict.fromkeys([*sorted(subjects),*goals.directory()])),
                      domains=list(dict.fromkeys([*goals.DOMAINS,*sorted(domains)])),
                      directory_count=len(goals.directory()))
        response.status_code=status
        return response

    @app.get(ROOT+'/edit',include_in_schema=False)
    def edit(series:str=Query('',max_length=64),scope:str='focus',subject:str=Query('',max_length=80),
             domain:str=Query('',max_length=80)):
        if series:
            versions=goals.history(core,series)
            if not versions:
                raise HTTPException(404,'找不到该规划。')
            r=versions[0]
            return form_page(dict(scope=r['scope'],series=series,version=r['version'],domain=r['domain'],
                subjects='，'.join(r['members']),label=r['label'],priority=r['priority'],days=r['days'],
                target=r['target'],note=''))
        if scope not in goals.SCOPES:
            raise HTTPException(422,'未知范围。')
        return form_page(dict(scope=scope,series='',version=0,domain=domain or '政府机构',subjects=subject,
                         label='',priority=4 if scope=='focus' else 2,days=90,target=2 if scope=='focus' else 1,note=''))

    @app.post(ROOT+'/change',include_in_schema=False)
    def change(request:Request,scope:str=Form(''),subjects:str=Form(''),label:str=Form(''),domain:str=Form(''),
               days:int=Form(90),priority:int=Form(3),target:int=Form(1),note:str=Form(''),action:str=Form('save'),
               series:str=Form('',max_length=64),version:int=Form(0),token:str=Form('')):
        local(request)
        params=dict(scope=scope,subjects=subjects,label=label,domain=domain,days=days,
                    priority=priority,target=target,note=note.replace('\r\n','\n'),series=series,
                    version=version,action=action)
        try:
            if token:
                goals.commit(core,token,**params)
                return RedirectResponse(ROOT+'?saved=1',303)
            trial=goals.preview(core,**params)
            return show('preview',params=params,trial=trial)
        except (ValueError,FileExistsError) as exc:
            status=409 if isinstance(exc,FileExistsError) else 422
            if token:
                raise HTTPException(status,str(exc)) from exc
            return form_page(params,str(exc),status)

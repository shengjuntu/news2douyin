"""Form endpoints and a read-only JSON view for the research desk."""
from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from . import wiki_planning as planning
from .wiki_review import local


def register(app,core,render):
    def board(budget,tab='all',start=0,edit=0,seed='',warning='',form=None,subject='',domain='',locate=0,create=False,priority=3,target=2):
        data = planning.preview(core,budget)
        rows = data.pop('rows')
        item = next((r for r in rows if r['id']==edit),None)
        if edit and not item and form is None:
            raise HTTPException(404,'找不到这个问题。')
        subjects=sorted({r['subject'] for r in rows})
        domains=sorted({r['domain'] for r in rows})
        # Scope the view only after global allocation. Filters never redistribute the budget.
        rows = [r for r in rows if (not subject or r['subject']==subject)
                and (not domain or r['domain']==domain)]
        counts={k:sum(r['status']==k for r in rows) for k in planning.LABELS}
        counts.update(all=len(rows),woken=sum(r['woken'] for r in rows))
        if tab!='all':
            rows = [r for r in rows if r['status']==tab or (tab=='woken' and r['woken'])]
        if locate:
            pos=next((i for i,r in enumerate(rows) if r['id']==locate),0)
            start=(pos//25)*25
        if start>=len(rows):
            start=0
        defaults = dict(id=0,version=0,subject=subject,domain=domain,title='',keywords=seed,lane='base',
                        priority=priority,level=0,target=target,cost=2,reuse=2,urgency=0)
        response=render('wiki_schedule.html',active='wiki',plan=data,records=rows[start:start+25],
                        lanes=planning.LANES,labels=planning.LABELS,tab=tab,start=start,total=len(rows),
                        form=form or item or defaults,opened=bool(create or form or item or seed),
                        warning=warning,subjects=subjects,domains=domains,subject=subject,
                        domain=domain,counts=counts)
        response.headers['Cache-Control']='no-store'
        return response

    @app.get('/wiki/schedule', include_in_schema=False)
    def schedule(budget:int=Query(20,ge=1,le=10000),tab:str=Query('all',max_length=16),
                 start:int=Query(0,ge=0),edit:int=Query(0,ge=0),seed:str=Query('',max_length=240),
                 subject:str=Query('',max_length=80),domain:str=Query('',max_length=80),
                 locate:int=Query(0,ge=0),create:bool=False,priority:int=Query(3,ge=1,le=5),
                 target:int=Query(2,ge=1,le=4)):
        if tab not in ('all','woken',*planning.LABELS):
            raise HTTPException(422,'未知筛选项。')
        return board(budget,tab,start,edit,seed,subject=subject,domain=domain,locate=locate,create=create,priority=priority,target=target)

    @app.get('/api/wiki/schedule')
    def export(budget:int=Query(20,ge=1,le=10000)):
        return JSONResponse(planning.preview(core,budget),headers={'Cache-Control':'no-store',
            'Content-Disposition':'attachment; filename="wiki-schedule.json"'})

    @app.post('/wiki/schedule/save',include_in_schema=False)
    def save(request:Request,subject:str=Form(''),domain:str=Form(''),title:str=Form(''),
             keywords:str=Form(''),lane:str=Form('base'),priority:int=Form(3),cost:int=Form(2),
             level:int=Form(0),target:int=Form(2),reuse:int=Form(2),urgency:int=Form(0),
             key:int=Form(0,ge=0),version:int=Form(0,ge=0),budget:int=Form(20,ge=1,le=10000)):
        local(request)
        fields=dict(subject=subject,domain=domain,title=title,keywords=keywords,lane=lane,
                    priority=priority,cost=cost,level=level,target=target,reuse=reuse,urgency=urgency)
        try:
            changed=planning.save(core,fields,key,version)
        except FileExistsError:
            raise HTTPException(409,'问题已被修改，请刷新后编辑。') from None
        except ValueError as exc:
            response=board(budget,warning=str(exc),form=dict(fields,id=key,version=version))
            response.status_code=422
            return response
        return RedirectResponse(f'/wiki/schedule?budget={budget}&locate={changed}#q{changed}',303)

    @app.post('/wiki/schedule/{key}/state',include_in_schema=False)
    def state(request:Request,key:int,version:int=Form(...),state:str=Form(...),
              material_key:str=Form(''),budget:int=Form(20,ge=1,le=10000)):
        local(request)
        try:
            planning.transition(core,key,version,state,material_key)
        except FileExistsError:
            raise HTTPException(409,'问题或匹配资料已经变化，请重新试排。') from None
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        return RedirectResponse(f'/wiki/schedule?budget={budget}&locate={key}#q{key}',303)

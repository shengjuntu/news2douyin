"""Explicit, same-origin actions. GET requests only read saved daily batches."""
from fastapi import BackgroundTasks, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from . import wiki_daily as daily, wiki_framework as fw, wiki_goals as goals, wiki_planning as planning
from .wiki_daily_sources import LABELS
from .wiki_review import local

ROOT=daily.ROOT


def register(app,core,render):
    worker=app.state.wiki_daily=daily.DailyWorker(core)

    def get(**params):
        try:
            return daily.read(core,**params)
        except (ValueError,LookupError) as exc:
            raise HTTPException(422 if isinstance(exc,ValueError) else 404,str(exc)) from exc

    @app.get(ROOT,include_in_schema=False)
    def board(day:str=Query('',max_length=10),batch:int=Query(0,ge=0),route:str='',
              start:int=Query(0,ge=0),notice:str='',locate:int=Query(0,ge=0,le=2147483647)):
        data=get(day=day,batch=batch,route=route,start=start,locate=locate)
        response=render('wiki_daily.html',active='wiki',base=ROOT,url=fw.url,data=data,
                        labels=LABELS,routes=daily.ROUTES,states=planning.STATES,notice=notice,
                        today=goals.local_day().isoformat(),clock=worker.at if worker.valid else '',
                        invalid=bool(worker.at and not worker.valid),main=hasattr(app.state,'engine'))
        response.headers['Cache-Control']='no-store'
        return response

    @app.get('/api'+ROOT)
    def listing(day:str=Query('',max_length=10),batch:int=Query(0,ge=0),route:str='',
                start:int=Query(0,ge=0),limit:int=Query(20,ge=1,le=100)):
        return JSONResponse(get(day=day,batch=batch,route=route,start=start,limit=limit),
                            headers={'Cache-Control':'private, no-store'})

    @app.post(ROOT+'/run')
    def start_day(request:Request,background:BackgroundTasks,day:str=Form(...,min_length=10,max_length=10)):
        local(request)
        try:
            owner=daily.reserve(core,day)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        if owner:
            background.add_task(daily.run,core,day,owner)
        return RedirectResponse(fw.url(ROOT,day=day),303)

    @app.post(ROOT+'/review',include_in_schema=False)
    def review(request:Request,batch:int=Form(...,ge=1),item:int=Form(...,ge=1),
               proposal:str=Form(...,pattern='^[0-9a-f]{64}$'),choice:str=Form(...),
               route:str=Form(''),start:int=Form(0,ge=0)):
        local(request)
        if not daily.valid_route(route):
            raise HTTPException(422,'未知分组。')
        try:
            daily.decide(core,batch,item,proposal,choice)
        except (FileExistsError,ValueError) as exc:
            raise HTTPException(409 if isinstance(exc,FileExistsError) else 422,str(exc)) from exc
        target=proposal if route=='suggestions' else str(item)
        return RedirectResponse(fw.url(ROOT,batch=batch,route=route,start=start,notice=choice)+'#i'+target,303)

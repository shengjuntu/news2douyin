"""A global plan. Tabs, pagination and display filters cannot change quotas."""
from urllib.parse import urlencode

from fastapi import Depends, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from . import wiki_budget as budget
from .wiki_budget_rules import DEFAULTS, LANES
from .wiki_review import local

ROOT = budget.ROOT
TABS = dict(selected='入选',deferred='额度暂缓',blocked='状态暂缓',dual='双重触发',wait='等待补偿',all='全部')
SIZE = 20


def _options(budget:int|None=Query(None,ge=1,le=10000),reserve:int|None=Query(None,ge=0,le=100),
             share:int|None=Query(None,ge=0,le=100),cap:int|None=Query(None,ge=0,le=100),
             borrow:int|None=Query(None,ge=0,le=1),aging:int|None=Query(None,ge=0,le=1)):
    return dict(budget=budget,reserve=reserve,share=share,cap=cap,borrow=borrow,aging=aging)


def _json(data,name):
    return JSONResponse(data,headers={'Cache-Control':'private, no-store',
                         'Content-Disposition':'attachment; filename="'+name+'.json"'})


def register(app,core,render):
    def get(options):
        try:
            return budget.preview(core,**options)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc

    @app.get('/api'+ROOT)
    def export(options:dict=Depends(_options)):
        return _json(get(options),'research-budget')

    @app.get('/api'+ROOT+'/saved')
    def saved(day:str=Query(...,min_length=10,max_length=10)):
        try:
            return _json(budget.saved_plan(core,day),'research-budget-'+day)
        except (ValueError,LookupError) as exc:
            raise HTTPException(422 if isinstance(exc,ValueError) else 404,str(exc)) from exc

    @app.get(ROOT,include_in_schema=False)
    def show(options:dict=Depends(_options),tab:str='selected',start:int=Query(0,ge=0),
             domain:str=Query('',max_length=80),subject:str=Query('',max_length=80),lane:str=''):
        if tab not in TABS or lane and lane not in LANES:
            raise HTTPException(422,'未知筛选条件。')
        data = get(options)
        p = data['params']
        filters = dict(subject=subject,domain=domain,lane=lane)
        rows = [t for t in data['rows'] if all(not value or t[key]==value for key,value in filters.items())]
        buckets = dict(all=rows,selected=[t for t in rows if t['order']],
                       deferred=[t for t in rows if t['status'] in ('deferred','limit')],
                       blocked=[t for t in rows if t['status']=='blocked'],
                       dual=[t for t in rows if t['dual']],wait=[t for t in rows if t['bonus']])
        filtered = buckets[tab]
        if start>=len(filtered):
            start=0
        def link(view=tab,offset=0):
            return ROOT+'?'+urlencode(dict(p,**filters,tab=view,start=offset))+'#list'
        res=render('wiki_budget.html',active='wiki',base=ROOT,data=data,p=p,s=data['stats'],
                   main=hasattr(app.state,'engine'),demo=getattr(app.state,'wiki_budget_demo',''),
                   tabs=TABS,tab=tab,lanes=LANES,start=start,size=SIZE,filters=filters,
                   counts={k:len(v) for k,v in buckets.items()},rows=filtered[start:start+SIZE],
                   link=link,query=urlencode(p),defaults=urlencode(DEFAULTS))
        res.headers['Cache-Control']='no-store'
        return res

    @app.post(ROOT+'/save',include_in_schema=False)
    def save(request:Request,token:str=Form(...,pattern='^[0-9a-f]{64}$'),revision:int=Form(...,ge=0),
             action:str=Form('save'),budget_points:int=Form(...,alias='budget',ge=1,le=10000),
             reserve:int=Form(...,ge=0,le=100),share:int=Form(...,ge=0,le=100),cap:int=Form(...,ge=0,le=100),
             borrow:int=Form(...,ge=0,le=1),aging:int=Form(...,ge=0,le=1)):
        local(request)
        params=dict(budget=budget_points,reserve=reserve,share=share,cap=cap,borrow=borrow,aging=aging)
        try:
            budget.commit(core,token,revision,action,**params)
        except (FileExistsError,ValueError) as exc:
            raise HTTPException(409 if isinstance(exc,FileExistsError) else 422,str(exc)) from exc
        return RedirectResponse(ROOT+'?'+urlencode(params),303)

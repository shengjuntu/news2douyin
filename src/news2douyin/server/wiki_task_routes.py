"""Local research trial comparison and an explicitly saved, non-executable shortlist."""
from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from . import wiki_framework as fw, wiki_tasks as tasks
from .wiki_review import local

ROOT=tasks.ROOT
TABS={'all':'全部候选','depth':'纵深入选','breadth':'横向入选','event':'事件影响','changed':'顺序变化','deferred':'两边都暂缓'}
SIZE=20


def register(app,core,render):
    def compare(domain,subject,group,budget,signals):
        try:
            return tasks.preview(core,domain=domain,subject=subject,group=group,budget=budget,signals=signals)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc

    @app.get('/api'+ROOT)
    def export(domain:str=Query('',max_length=80),subject:str=Query('',max_length=80),
               group:str=Query('',max_length=64),budget:int=Query(9,ge=1,le=10000),signals:int=Query(1,ge=0,le=1)):
        return JSONResponse(compare(domain,subject,group,budget,signals),
                headers={'Cache-Control':'no-store','Content-Disposition':'attachment; filename="research-tasks.json"'})

    @app.get(ROOT,include_in_schema=False)
    def preview(domain:str=Query('',max_length=80),subject:str=Query('',max_length=80),
                group:str=Query('',max_length=64),budget:int=Query(9,ge=1,le=10000),
                tab:str='all',start:int=Query(0,ge=0),signals:int=Query(1,ge=0,le=1)):
        if tab not in TABS:
            raise HTTPException(422,'未知筛选条件。')
        data=compare(domain,subject,group,budget,signals)
        lookup={r['key']:r for r in data['tasks']}
        lines={m:{r['key']:r for r in p['rows']} for m,p in data['plans'].items()}
        chosen={m:[lookup[r['key']] for r in p['rows'] if r['order']] for m,p in data['plans'].items()}
        other=[t for k,t in lookup.items() if not any(group[k]['order'] for group in lines.values())]
        moved={r['key'] for rows in lines.values() for r in rows.values()
               if 'original_order' in r and r['order']!=(r['original_order'] or 0)}
        buckets=dict(all=data['tasks'],deferred=other,event=[t for t in data['tasks'] if 'event' in t],
                     changed=[t for t in data['tasks'] if t['key'] in moved],**chosen)
        rows=buckets[tab]
        if start>=len(rows):
            start=0
        res=render('wiki_tasks.html',active='wiki',base=ROOT,url=fw.url,data=data,p=data['params'],
                   modes=tasks.MODES,tabs=TABS,tab=tab,start=start,size=SIZE,lines=lines,chosen=chosen,
                   counts={k:len(v) for k,v in buckets.items()},rows=rows[start:start+SIZE],
                   toggle=fw.url(ROOT,**dict(data['params'],signals=str(1-signals))),
                   demo=getattr(app.state,'wiki_event_demo',False),main=hasattr(app.state,'engine'),builtin=data['params']['domain'] in fw.TEMPLATES)
        res.headers['Cache-Control']='no-store'
        return res

    @app.post(ROOT+'/save',include_in_schema=False)
    def save(request:Request,mode:str=Form(...),token:str=Form(...,min_length=64,max_length=64),
             revision:int=Form(...,ge=0),domain:str=Form(...,min_length=1,max_length=80),
             subject:str=Form('',max_length=80),group:str=Form('',max_length=64),
             budget:int=Form(...,ge=1,le=10000),signals:int=Form(1,ge=0,le=1)):
        local(request)
        params=dict(domain=domain,subject=subject,group=group,budget=budget,signals=signals)
        try:
            tasks.save(core,mode,token,revision,**params)
        except (FileExistsError,ValueError) as exc:
            raise HTTPException(409 if isinstance(exc,FileExistsError) else 422,str(exc)) from exc
        return RedirectResponse(ROOT if mode=='clear' else fw.url(ROOT,**dict(params,signals=str(signals))),303)

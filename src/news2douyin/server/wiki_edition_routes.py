"""Public previews, local human decisions. No automatic application on a GET."""
from fastapi import Form, HTTPException, Path, Query, Request
from fastapi.responses import RedirectResponse

from . import wiki_editions as ed, wiki_framework as fw
from .wiki_review import local

ROOT='/wiki/claims/templates/'


def register(app,core,render):
    @app.get(ROOT+'{key}/trial',include_in_schema=False)
    def preview(key:int=Path(...,ge=1,le=2147483647),subjects:str=Query('',max_length=2000),mode:str='',origin:int=0,
                title:str=Query('',max_length=300),terms:str=Query('',max_length=120),target:int=0,
                saved:int=0,added:int=0):
        status=200
        error=''
        try:
            view=ed.trial(core,key,subjects=subjects,mode=mode,origin=origin,title=title,terms=terms,target=target)
        except KeyError as exc:
            raise HTTPException(404,'找不到该模板。') from exc
        except (ValueError,FileExistsError) as exc:
            status=409 if isinstance(exc,FileExistsError) else 422
            error=str(exc)
            try:
                view=ed.trial(core,key)
            except (ValueError,FileExistsError) as fallback:
                raise HTTPException(status,str(fallback)) from exc
        response=render('wiki_trial.html',active='wiki',url=fw.url,levels=fw.LEVELS,
                        labels=ed.ACTIONS,route=f'{ROOT}{key}/trial',
                        saved=saved,added=added,error=error,
                        input_subjects=subjects if error else view['subjects'],
                        edit=dict(title=title,terms=terms,target=target) if error and mode=='revise'
                        else view['candidate'],**view)
        response.headers['Cache-Control']='no-store'
        response.status_code=status
        return response

    @app.post(ROOT+'{key}/trial',include_in_schema=False)
    def decision(request:Request,key:int=Path(...,ge=1,le=2147483647),token:str=Form(...),choice:str=Form(...),
                 mode:str=Form(...),subjects:str=Form(...),origin:int=Form(0),
                 title:str=Form(''),terms:str=Form(''),target:int=Form(0),note:str=Form(''),
                 selected:list[str]=Form([]),priority:int=Form(3)):
        local(request)
        try:
            result=ed.commit(core,key,token,choice,note,selected,priority,
                             subjects=subjects,mode=mode,origin=origin,title=title,terms=terms,target=target)
        except KeyError as exc:
            raise HTTPException(404,'找不到该模板。') from exc
        except (ValueError,FileExistsError) as exc:
            raise HTTPException(409 if isinstance(exc,FileExistsError) else 422,str(exc)) from exc
        return RedirectResponse(fw.url(f'{ROOT}{key}/trial',subjects=subjects,**result),303)

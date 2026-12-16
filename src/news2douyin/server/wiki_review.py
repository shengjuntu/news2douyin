"""Read-only comparison screens and explicit, version-checked actions."""
from urllib.parse import urlsplit
from fastapi import Form, Request, HTTPException, Query
from fastapi.responses import RedirectResponse

from . import wiki_core as wk
from .wiki_pages import markdown, index, catalog


def local(request):
    try:
        site=urlsplit(request.headers.get('origin',''))
    except ValueError:
        raise HTTPException(403,'请从知识库页面操作。') from None
    if (request.headers.get('sec-fetch-site')=='cross-site' or
        (request.headers.get('origin') and (site.scheme,site.netloc)!=(request.url.scheme,request.url.netloc))):
        raise HTTPException(403,'请从知识库页面操作。')


def register(app,core,render):
    def display(template,**ctx):
        return render(template+'.html',active='wiki',states=wk.STATES,**ctx)

    @app.get('/wiki/review',include_in_schema=False)
    def queue(job:str=Query('',pattern='^(?:[0-9a-f]{32})?$'),past:bool=False):
        rows=core.pending(job=job,all_states=True)
        todo=[r for r in rows if r.state in wk.ACTIVE]
        closed=[r for r in rows if r.state not in wk.ACTIVE]
        return display('wiki_queue',todo=todo,closed=closed,job=job,past=past,receipt=core.submission(job) if job else None)

    def get(key):
        row=core.lookup(key)
        if not row:
            raise HTTPException(404,'找不到这项修改。')
        return row

    def compare(key,problem='',fields=None):
        row=get(key)
        try:
            page=wk.page_at(core.root,row.path)
        except (ValueError,OSError) as exc:
            raise HTTPException(409,'当前页面暂时无法读取。') from exc
        head=core.head(row.path) if page else None
        original=page.body if page else ''
        before=wk.row_info(head)
        if row.decided:
            at_review=core.version(row.prior_id) if row.prior_id else None
            before=wk.row_info(at_review)
            original=at_review.body if at_review else ''
        proposed=wk.row_info(row)
        if fields is None:
            fields=wk.form_text({k:before[k]+[v for v in proposed[k] if v not in before[k]] for k in wk.FIELDS})
            fields.update(body=row.draft,note='')
        return display('wiki_decision',item=row,page=page,version=wk.signature(head),
                       original=original,fields=fields,old=before,new=proposed,
                       delta=wk.diff(original,row.draft),error=problem)

    @app.get('/wiki/review/{key}',include_in_schema=False)
    def decision(key:str):
        return compare(key)

    @app.post('/wiki/review/{key}',include_in_schema=False)
    def decide(request:Request,key:str,choice:str=Form(...),rev:str=Form(''),version:str=Form(...),
               body:str=Form(''),note:str=Form(''),sources:str=Form(''),relations:str=Form('')):
        local(request)
        row=get(key)
        if choice not in ('accept','edit','keep'):
            raise HTTPException(422,'请选择一种处理方式。')
        try:
            if not note.strip() or len(note)>1200 or '\x00' in note:
                raise ValueError('请填写裁决理由，最多 1200 字。')
            core.publish(key,choice,expected=rev,version=version,body=body.replace('\r\n','\n'),
                         note=note.strip(),info=wk.parse_form(sources,relations) if choice=='edit' else None)
        except (OSError,ValueError) as exc:
            msg=str(exc) if isinstance(exc,ValueError) or isinstance(exc,FileExistsError) and not exc.errno else '写入失败，请检查目录权限。'
            resp=compare(key,msg,dict(body=body,note=note,sources=sources,relations=relations))
            resp.status_code=409 if isinstance(exc,FileExistsError) else 422
            return resp
        return RedirectResponse('/wiki/review?job='+row.job,303)

    @app.get('/wiki/version/{number}',include_in_schema=False)
    def version(number:int,start:int|None=None,end:int|None=None):
        row=core.version(number)
        if not row:
            raise HTTPException(404,'版本不存在。')
        quote=None
        if start is not None or end is not None:
            if (start is None or end is None or not 0<=start<end<=len(row.body) or end-start>2000):
                raise HTTPException(422,'请检查引用范围。')
            quote=dict(line=row.body.count('\n',0,start)+1,body=row.body[start:end],
                       before=row.body[max(0,start-125):start],after=row.body[end:end+125])
        records=core.history(row.path)
        older=next((v for v in records if v.id<number),None)
        prior=core.version(older.id) if older else None
        pages,_=catalog(core.root)
        page=pages.get(row.path)
        head=core.head(row.path)
        return display('wiki_version',item=row,quote=quote,info=wk.row_info(row),before=wk.row_info(prior),
                       page=page,version=wk.signature(head),prior=prior,archived=not page and not head.digest,
                       delta=wk.diff(prior.body if prior else '',row.body),
                       prose=markdown(row.body,index(pages)),is_latest=head.id==number and page and page.rev==row.digest)

    @app.post('/wiki/version/{number}/restore',include_in_schema=False)
    def restore(request:Request,number:int,rev:str=Form(''),version:str=Form(...)):
        local(request)
        row=core.version(number)
        if not row:
            raise HTTPException(404,'版本不存在。')
        try:
            with wk.LOCK:
                if not row.digest:
                    raise ValueError('移出记录没有正文。')
                if not rev:
                    head=core.head(row.path)
                    if head.digest or version!=wk.signature(head):
                        raise FileExistsError()
                    version='0'
                url=core.manual(row.path,row.body,rev,wk.row_info(row),version,'恢复自版本 '+str(number),'版本恢复')
        except (OSError,ValueError) as exc:
            raise HTTPException(409,'版本发生变化或无法恢复，请重新核对。') from exc
        return RedirectResponse(url,303)

    @app.post('/wiki/sync',include_in_schema=False)
    def sync(request:Request):
        local(request)
        app.state.wiki_inbox.scan()
        return RedirectResponse('/wiki',303)

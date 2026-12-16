"""Compensating Wiki changes. Files are staged on the same volume, never in the inbox."""
from __future__ import annotations

from hashlib import sha256
import json
import logging
import os
from uuid import uuid4

from fastapi import Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import insert, select, update
from sqlalchemy.exc import SQLAlchemyError

from . import wiki_core as wk
from .wiki_core import C, R, W
from .wiki_inbox import JOB_ID
from .wiki_pages import LOCK, MAX_BYTES, checked, load, versions_dir
from .wiki_review import local

log = logging.getLogger(__name__)
ACTIONS = {'restore':'还原旧页', 'archive':'移出新页', 'close':'关闭待裁决', 'skip':'保留原状'}


def plan(conn, core, job, *, lock=False):
    if not JOB_ID.fullmatch(job):
        raise HTTPException(404, '没有这个版本化批次。')
    query = select(C.c.key,C.c.path,C.c.state,C.c.prior_id,C.c.result_id,
                   C.c.decided,C.c.note).where(C.c.job==job).order_by(C.c.path)
    rows = conn.execute(query.with_for_update() if lock else query).mappings().all()
    if not rows:
        raise HTTPException(404, '仅支持有逐页提案和版本记录的导入。')
    past = conn.execute(select(W).where(W.c.job==job)).mappings().first()
    if past:
        return dict(job=job, receipt=past, rows=json.loads(past['items']), blocked=False, token='')
    items = []
    for row in rows:
        action, issue = 'skip', ''
        if row.state=='open':
            action = 'close'
        elif row.state=='ready':
            issue = '仍在处理，请稍后刷新。'
        elif row.state not in ('same','kept') and row.result_id!=row.prior_id:
            action = 'restore' if row.prior_id else 'archive'
            head = wk.tip(conn,row.path)
            if not head or head.id!=row.result_id or head.job!=job:
                issue = '已有后续版本，保留后来修改。'
            elif row.prior_id and not conn.execute(select(R.c.id).where(
                    R.c.id==row.prior_id,R.c.path==row.path,R.c.digest!='')).first():
                issue = '缺少导入前的版本。'
            elif conn.execute(select(C.c.key).where(C.c.path==row.path,C.c.job!=job,
                    C.c.prior_id==row.result_id,C.c.state.notin_(('kept','withdrawn'))).limit(1)).first():
                issue = '后续批次已采用这一版本，请先核对后续导入。'
            else:
                try:
                    if load(core.root,row.path).rev!=head.digest:
                        issue = '文件已在目录中修改，请先核对。'
                except (OSError,ValueError):
                    issue = '文件已移走或不可安全读取。'
        items.append(dict(row,action=action,issue=issue))
    token = sha256(wk.encode([job,items]).encode()).hexdigest()
    return dict(job=job, receipt=None, rows=items, blocked=any(i['issue'] for i in items), token=token)


def _swap(core, path, expected, replacement, journal):
    """Retain the exact old bytes, including any BOM. Each changed file gets an undo entry."""
    file = checked(core.root,path)
    raw = wk.regular(file,MAX_BYTES)
    if sha256(raw).hexdigest()!=expected:
        raise FileExistsError()
    archive = versions_dir(core.home,path,create=True)/(expected+'.md')
    try:
        with archive.open('xb') as f:
            f.write(raw)
    except FileExistsError:
        if wk.regular(archive,MAX_BYTES)!=raw:
            raise ValueError('历史快照不一致。')
    backup = file.with_name('.withdraw-'+uuid4().hex)
    tmp = file.with_name('.restore-'+uuid4().hex)
    try:
        if replacement is not None:
            with tmp.open('xb') as f:
                f.write(replacement)
        if load(core.root,path).rev!=expected:
            raise FileExistsError()
        file.replace(backup)
        entry = [file,backup,None]
        journal.append(entry)
        if wk.regular(backup,MAX_BYTES)!=raw:
            raise FileExistsError()
        if replacement is not None:
            os.link(tmp,file)  # never overwrite a concurrent external create
            entry[2] = replacement
    finally:
        tmp.unlink(missing_ok=True)


def _compensate(journal):
    failed = False
    for file,backup,new in reversed(journal):
        try:
            if new is not None:
                if wk.regular(file,MAX_BYTES)!=new:
                    raise FileExistsError()
                backup.replace(file)
            else:
                os.link(backup,file)
                backup.unlink()
        except (ValueError,OSError):
            log.exception('Inspect retained Wiki backup %s',backup)
            failed = True
    if failed:
        raise HTTPException(500,'文件系统发生并发变化，请暂停写入并检查服务日志中的备份。')


def withdraw(core, job, token, note):
    note = wk.clean(note,400)
    if not note:
        raise ValueError('请填写撤回原因。')
    with LOCK:
        journal = []
        try:
            with core.engine.begin() as conn:
                report = plan(conn,core,job,lock=True)
                if report['receipt']:
                    return
                if report['blocked'] or report['token']!=token:
                    raise FileExistsError()
                stamp = wk.now()
                for item in report['rows']:
                    path = item['path']
                    if item['action'] in ('restore','archive'):
                        before = conn.execute(select(R).where(R.c.id==item['prior_id'])).mappings().first()
                        raw = None
                        if before:
                            raw = before.body.encode()
                            if sha256(raw).hexdigest()!=before.digest:
                                raw = b'\xef\xbb\xbf'+raw
                                if sha256(raw).hexdigest()!=before.digest or len(raw)>MAX_BYTES:
                                    raise ValueError('无法还原原始字节。')
                        head = wk.tip(conn,path)
                        if head.id!=item['result_id']:
                            raise FileExistsError()
                        if not before or before.digest!=head.digest:
                            _swap(core,path,head.digest,raw,journal)
                        version = dict(path=path,digest=before.digest if before else '',
                                       body=before.body if before else '',created=stamp,job=job,
                                       details=wk.encode(wk.row_info(before)),note=note,
                                       actor='批次撤回' if before else '撤回移出')
                        item['undo_id'] = conn.execute(insert(R).values(**version)).inserted_primary_key[0]
                    if conn.execute(update(C).where(C.c.key==item['key'],C.c.state==item['state'])
                            .values(state='withdrawn')).rowcount!=1:
                        raise FileExistsError()
                conn.execute(insert(W).values(job=job,created=stamp,note=note,items=wk.encode(report['rows'])))
        except BaseException:
            _compensate(journal)
            raise
        for file,backup,_ in journal:
            try:
                backup.unlink()
            except OSError:
                log.warning('Redundant backup retained at %s', backup)
        core.dirty.add(job)
        core.feedback(job)


def register(app,core,render):
    @app.get('/wiki/withdraw/{job}',include_in_schema=False)
    def preview(job:str):
        with LOCK, core.engine.connect() as conn:
            data = plan(conn,core,job)
        response = render('wiki_withdraw.html',active='wiki',states=wk.STATES,actions=ACTIONS,**data)
        response.headers['Cache-Control']='no-store'
        return response

    @app.post('/wiki/withdraw/{job}',include_in_schema=False)
    def apply(request:Request,job:str,token:str=Form(...),note:str=Form(...),confirm:str=Form('')):
        local(request)
        if confirm!='yes':
            raise HTTPException(422,'请先确认本次撤回范围。')
        try:
            box=app.state.wiki_inbox
            with box.scan_lock, box.lock:
                withdraw(core,job,token,note)
        except (ValueError,OSError,SQLAlchemyError) as exc:
            raise HTTPException(409,'未完成撤回。请重新预览，核对页面版本、撤回说明和目录权限。') from exc
        return RedirectResponse('/wiki/withdraw/'+job,303)

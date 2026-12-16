"""Operations available to external Wiki agents. All writes are proposals awaiting a human."""
from hashlib import sha256
import json
import stat

from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from ..storage.wiki_schema import change as C, revision as R, submission as M
from . import wiki_core as wk
from . import wiki_pages as pages
from .wiki_inbox import digest, linked, status


def window(items, offset, limit):
    block=items[offset:offset+limit]
    end=offset+len(block)
    return dict(items=block, total=len(items), next_offset=end if end<len(items) else None)


def text_slice(text,offset,limit):
    part=text[offset:offset+limit]
    end=offset+len(part)
    return dict(body=part,offset=offset,length=len(text),next_offset=end if end<len(text) else None)


def sql_page(core,stmt,offset,limit):
    with core.engine.connect() as conn:
        rows=conn.execute(stmt.limit(limit+1).offset(offset)).mappings().all()
    return dict(items=[dict(r) for r in rows[:limit]],next_offset=offset+limit if len(rows)>limit else None)


def search(core,query,offset,limit):
    docs,skipped=pages.catalog(core.root)
    q=query.strip().casefold()
    hits=[]
    for page in docs.values():
        idx=page.body.casefold().find(q)
        rank=0 if q==page.title.casefold() else 1 if q in page.title.casefold() else 2 if q in page.path.casefold() else 3
        if rank==3 and idx<0:
            continue
        start=max(0,idx-60)
        hits.append((rank,page.path,dict(path=page.path,title=page.title[:300],updated=page.updated,
                     base=page.rev,excerpt=page.body[start:start+240],href=page.href)))
    hits.sort(key=lambda hit:hit[1])
    hits.sort(key=lambda hit:hit[2]['updated'],reverse=True)
    hits.sort(key=lambda hit:hit[0])
    return dict(**window([v for _,_,v in hits],offset,limit), skipped_count=len(skipped))


def _version(core,path,version):
    row=core.version(version)
    if row is None or row.path!=path:
        raise KeyError()
    return row


def _read(core,path,version):
    if version is not None:
        row=_version(core,path,version)
        return (dict(path=path,version=row.id,base=row.digest,actor=row.actor,updated=row.created,
                     href=f'/wiki/version/{row.id}',snapshot=True,job_id=row.job),
                row.body,wk.row_info(row))
    page=pages.load(core.root,path)
    head=core.head(path)
    synced=bool(head and head.digest==page.rev)
    return (dict(path=path,title=page.title[:300],version=head.id if synced else None,
                 base=page.rev,updated=page.updated,href=page.href,snapshot=False,
                 metadata_version=head.id if head else None,metadata_synced=synced),
            page.body,wk.row_info(head))


def get_page(core,path,version,offset,limit,expected_base):
    info,body,meta=_read(core,path,version)
    if expected_base and expected_base!=info['base']:
        raise ValueError('页面已变化，请从头读取或指定历史版本。')
    return dict(**info,**text_slice(body,offset,limit),source_count=len(meta['sources']),
                relation_count=len(meta['relations']))


def sources(core,path,version,offset,limit):
    info,_,meta=_read(core,path,version)
    return dict(**info,**window(meta['sources'],offset,limit))


def relations(core,path,direction,offset,limit):
    info,_,meta=_read(core,path,None)
    docs,_=pages.catalog(core.root)
    lookup=pages.index(docs)
    edges=[]
    visited=set()
    def edge(origin,target,kind,note,via):
        token=(origin,target,kind,note,via)
        if token in visited:
            return
        visited.add(token)
        matches=lookup(target)
        if origin!=path and matches!=[path]:
            return
        edges.append(dict(origin=origin,kind=kind,target=target,note=note,via=via,
                          direction='out' if origin==path else 'in',
                          resolved=matches[0] if len(matches)==1 else None,
                          match_count=len(matches),candidates=matches[:5]))
    if direction!='in':
        for rel in meta['relations']:
            edge(path,rel['target'],rel['kind'],rel['note'],'relation')
        for target in docs[path].outgoing:
            edge(path,target,'引用','','link')
    if direction!='out':
        for rel in core.incoming(docs,lookup,path):
            if rel['path']!=path:
                edge(rel['path'],rel['target'],rel['kind'],rel['note'],'relation')
        for other in docs.values():
            if other.path!=path:
                for target in other.outgoing:
                    if lookup(target)==[path]:
                        edge(other.path,target,'引用','','link')
    edges.sort(key=lambda e:(e['direction'],e['origin'],e['kind'],e['target']))
    return dict(**info,**window(edges,offset,limit))


def history(core,path,offset,limit):
    stmt=select(R.c.id.label('version'),R.c.actor,R.c.created,R.c.note,R.c.job.label('job_id'),
                R.c.digest.label('base')).where(R.c.path==path).order_by(R.c.id.desc())
    return dict(path=path,**sql_page(core,stmt,offset,limit))


def compare(core,path,before,after):
    a=_version(core,path,before)
    info,body,meta=_read(core,path,after)
    previous=wk.row_info(a)
    out={}
    for field in wk.FIELDS:
        out[field]=dict(added=[v for v in meta[field] if v not in previous[field]],
                        removed=[v for v in previous[field] if v not in meta[field]])
    delta=wk.diff(a.body,body)
    return dict(**info,before=before,body_changed=a.body!=body,diff=delta,
                diff_limited=len(delta)>=60000 or delta.startswith('页面较长'),metadata_changes=out)


def changes(core,path,job_id,state,offset,limit):
    stmt=select(C.c.key,C.c.path,C.c.job.label('job_id'),C.c.state,C.c.reason,C.c.created,
                C.c.decided,C.c.note,C.c.prior_id,C.c.result_id)
    if job_id:
        stmt=stmt.where(C.c.job==job_id)
    if path:
        stmt=stmt.where(C.c.path==path)
    if state=='pending':
        stmt=stmt.where(C.c.state.in_(wk.ACTIVE))
    elif state=='closed':
        stmt=stmt.where(C.c.state.not_in(wk.ACTIVE))
    elif state!='all':
        stmt=stmt.where(C.c.state==state)
    result=sql_page(core,stmt.order_by(C.c.created.desc(),C.c.key),offset,limit)
    for row in result['items']:
        row.update(label=wk.STATES[row['state']],href='/wiki/review/'+row['key'])
    return result


def get_change(core,key,offset,limit):
    row=core.lookup(key)
    if not row:
        raise KeyError()
    return dict(key=row.key,path=row.path,job_id=row.job,base=row.base,state=row.state,label=wk.STATES[row.state],
                reason=row.reason,created=row.created,decision=row.note,decided_at=row.decided,
                prior_version=row.prior_id,result_version=row.result_id,href='/wiki/review/'+key,
                **wk.row_info(row),**text_slice(row.draft,offset,limit))


def _task(core,job_id):
    jobs=core.home/'wiki-jobs'
    folder=jobs/job_id
    for d in (jobs,folder):
        st=d.lstat()
        if linked(st) or not stat.S_ISDIR(st.st_mode):
            raise KeyError()
    task=json.loads(wk.regular(folder/'task.json',32768))
    if (task['id']!=job_id or digest([task['item']['key'],task['item']['revision'],task['previous']])!=job_id
            or digest(task['item']['name'])!=task['item']['key']):
        raise ValueError('收件箱任务与资料编号不符。')
    return folder,task


def job(core,job_id,offset,limit):
    receipt=core.submission(job_id)
    with core.engine.connect() as conn:
        states=conn.execute(select(C.c.state).where(C.c.job==job_id)).scalars().all()
    if receipt is None:
        folder,task=_task(core,job_id)
        report=wk.regular(folder/'report.md',512000).decode('utf-8-sig') if (folder/'report.md').exists() else ''
        method=task['agent']
        state=status(folder)
    else:
        report=receipt.report
        method='MCP'
        state='review'
    if states:
        state='withdrawn' if 'withdrawn' in states else ('review' if any(s in wk.ACTIVE for s in states) else 'closed')
    return dict(job_id=job_id,via=method,state=state,counts={s:states.count(s) for s in sorted(set(states))},
                href='/wiki/review?job='+job_id,**text_slice(report,offset,limit))


def _reply(core,receipt,payload_hash,replayed):
    if receipt.payload_hash!=payload_hash:
        raise ValueError('此 request_id 已用于其他内容。重试必须使用原请求，新的修改请换编号。')
    rows=core.pending(job=receipt.job,all_states=True)
    return dict(job_id=receipt.job,replayed=replayed,href='/wiki/review?job='+receipt.job,
                changes=[dict(key=r.key,path=r.path,state=r.state,href='/wiki/review/'+r.key) for r in rows])


def propose(core,request_id,job_id,report,changes):
    """Freeze a submission and the full set of open changes together. Never call publish."""
    request_hash=sha256(('wiki-mcp-v1:'+request_id).encode()).hexdigest()
    payload_hash=sha256(wk.encode([job_id,report,changes]).encode()).hexdigest()
    token=job_id or request_hash[:32]

    def previous():
        with core.engine.connect() as conn:
            return conn.execute(select(M).where(M.c.request_hash==request_hash)).mappings().first()

    with pages.LOCK:
        existing=previous()
        if existing:
            return _reply(core,existing,payload_hash,True)
        if not report.strip() or '\x00' in report:
            raise ValueError('请提交非空的批次说明。')
        if job_id:
            folder,task=_task(core,job_id)
            if task.get('protocol')!='wiki-proposals-v1' or status(folder) not in ('queued','running'):
                raise ValueError('任务已交付、等待核对或使用旧协议，请勿重复提交。')
            if any((folder/f).exists() for f in ('proposals.json','result.json','drafts')):
                raise ValueError('任务已使用目录交付，请勿重复提交。')
        if core.pending(job=token,all_states=True):
            raise ValueError('该批次已经处理，请查询合并记录。')
        entries=[]
        seen=set()
        stamp=wk.now()
        for item in changes:
            path=item['path']
            page=wk.page_at(core.root,path)
            if path.casefold() in seen:
                raise ValueError('批次包含重复页面。')
            seen.add(path.casefold())
            text=item['body'].replace('\r\n','\n')
            if not text.strip() or '\x00' in text or len(text.encode())>pages.MAX_BYTES:
                raise ValueError('需提供完整非空 Markdown 正文，每页最多 2 MiB。')
            base=item['base']
            reason=wk.clean(item['reason'],1200)
            if not reason:
                raise ValueError('请说明本次修改理由及需要人工确认的问题。')
            if base!=(page.rev if page else ''):
                reason='基准版本与当前页不一致，请核对后决定。'+reason
            key=sha256((token+'\0'+path).encode()).hexdigest()
            entries.append(dict(key=key,path=path,job=token,base=base,draft=text,details=wk.encode(wk.metadata(item)),
                                reason=reason,state='open',created=stamp))
        try:
            with core.engine.begin() as conn:
                conn.execute(insert(M).values(request_hash=request_hash,payload_hash=payload_hash,
                             job=token,report=report,created=stamp))
                conn.execute(insert(C),entries)
        except IntegrityError:
            existing=previous()
            if existing:
                return _reply(core,existing,payload_hash,True)
            raise ValueError('该任务已被领取或处理，请检查已有记录。') from None
        if job_id:
            core.feedback(job_id)
        return _reply(core,core.submission(token),payload_hash,False)

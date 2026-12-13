"""Transactional queue and content-addressed policy archive."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from sqlmodel import Session, select

from ..geoeconomics.service import archive_notice
from ..storage.articles import lock_news
from ..trade_discovery.ingress import append, policy_evidence
from . import fetch
from .models import PolicySourceDocument, PolicySourceJob, PolicySourceRun, PolicySourceSchedule, PolicySourceVersion
from .registry import MONITORS, SOURCES, notice_source


MIN_REVISIT = timedelta(days=1)
QUEUE_LOCK = 'policy-source-jobs'
ID_RE = re.compile(r'[a-f0-9]{64}\Z')


def now_utc():
    return datetime.now(timezone.utc)


def at(now):
    return now.astimezone(timezone.utc).isoformat()


def ident(*parts):
    return sha256(json.dumps(parts, ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def schedule_enabled():
    return os.getenv('NEWS2DOUYIN_POLICY_SOURCES_AUTO', '').strip().lower() in ('1','true','yes','on')


def schedule_settings(session, source_key):
    override = session.get(PolicySourceSchedule, source_key)
    if override is None:
        return dict(enabled=schedule_enabled(), interval_minutes=int(MIN_REVISIT.total_seconds() // 60), mode='default')
    return dict(enabled=override.enabled, interval_minutes=override.interval_minutes,
                mode='on' if override.enabled else 'off')


def set_schedule(session, source_key, *, mode, interval_minutes):
    if source_key not in MONITORS or mode not in ('default', 'on', 'off') or not 5 <= interval_minutes <= 10080:
        raise ValueError('请选择已登记的政策来源，检查间隔须为 5 至 10080 分钟')
    lock_news(session, QUEUE_LOCK)
    override = session.get(PolicySourceSchedule, source_key)
    if mode == 'default':
        if override is not None:
            session.delete(override)
        return
    row = override or PolicySourceSchedule(source_key=source_key)
    row.enabled, row.interval_minutes = mode == 'on', interval_minutes
    session.add(row)


def _queue(session, source, kind, url, now, *, title='', parent='', notice='', manual=False, revisit=MIN_REVISIT):
    stamp = at(now)
    document_id = ident(kind, source.key, url, parent) if kind != 'index' else ''
    job_key = ident(kind, source.key, (document_id or 'index'))
    row = session.get(PolicySourceJob, job_key)
    if row is not None and row.state in ('queued','running'):
        return row
    if row is not None and not manual and row.url == url:
        last = datetime.fromisoformat(row.updated_at)
        if last + revisit > now:
            return row
    if row is None:
        row = PolicySourceJob(key=job_key,source_key=source.key,kind=kind,url=url,document_id=document_id,
                              creation_title=title,created_at=stamp)
    row.url, row.priority = url, 0 if manual else (3 if kind == 'index' else 1 if kind == 'attachment' else 2)
    row.state, row.updated_at, row.attempts, row.retry_at, row.error = 'queued', stamp, 0, 0, ''
    session.add(row)
    if document_id:
        doc = session.get(PolicySourceDocument, document_id)
        if doc is None:
            session.add(PolicySourceDocument(key=document_id,source_key=source.key,kind=kind,url=url,
                            title=title,notice_id=notice or document_id,parent_version_id=parent,updated_at=stamp))
    return row


def queue_notice(engine, url):
    source, clean = notice_source(url)
    with Session(engine) as session:
        lock_news(session, QUEUE_LOCK)
        job = _queue(session,source,'notice',clean,now_utc(),manual=True)
        document_id = job.document_id
        session.commit()
        return document_id


def queue_scan(engine, source_key):
    source = MONITORS.get(source_key)
    if source is None:
        raise ValueError('未知政策来源')
    url = source.checked(source.index_url)
    with Session(engine) as session:
        lock_news(session, QUEUE_LOCK)
        job = _queue(session,source,'index',url,now_utc(),manual=True)
        key = job.key
        session.commit()
        return key


def queue_reparse(engine, version_id):
    with Session(engine) as session:
        lock_news(session, QUEUE_LOCK)
        row = session.get(PolicySourceVersion, version_id)
        doc = session.get(PolicySourceDocument, row.document_id) if row else None
        if doc is None:
            raise LookupError('附件版本不存在')
        if doc.kind != 'attachment':
            raise ValueError('请选择已归档的附件')
        if row.key != doc.latest_version_id or fetch.attachment_text_quality(row.body, row.extraction_error) == 2:
            return doc.latest_version_id
        # A local job is keyed by the immutable version whose bytes the editor selected.
        job = session.get(PolicySourceJob, row.key)
        if job is None or job.state not in ('queued', 'running'):
            stamp = at(now_utc())
            if job is None:
                job = PolicySourceJob(key=row.key, source_key=doc.source_key, kind='reparse',
                                      url=row.url, document_id=doc.key, priority=0, created_at=stamp)
            job.state, job.updated_at, job.retry_at, job.attempts, job.error = 'queued', stamp, 0, 0, ''
            session.add(job)
            session.commit()
        return version_id


def _doc_data(doc):
    return dict(id=doc.key,source_key=doc.source_key,kind=doc.kind,url=doc.url,title=doc.title,
                latest_version_id=doc.latest_version_id,updated_at=doc.updated_at,state=doc.state,error=doc.error,
                notice_id=doc.notice_id,parent_version_id=doc.parent_version_id)


def list_documents(session, limit=50, offset=0, source=''):
    stmt = select(PolicySourceDocument).where(PolicySourceDocument.kind=='notice')
    if source:
        stmt = stmt.where(PolicySourceDocument.source_key==source)
    rows = session.exec(stmt.order_by(PolicySourceDocument.updated_at.desc(),PolicySourceDocument.key)
                        .offset(max(0,offset)).limit(min(101,max(1,limit)))).all()
    return [_doc_data(doc) for doc in rows]


def list_artifacts(session, notice_version_id):
    rows = session.exec(select(PolicySourceDocument).where(
        PolicySourceDocument.parent_version_id==notice_version_id).order_by(PolicySourceDocument.key)).all()
    return [_doc_data(doc) for doc in rows]


def _evidence(row, doc):
    return dict(id=row.key,document_id=row.document_id,notice_id=doc.notice_id,
                parent_version_id=doc.parent_version_id,source_key=doc.source_key,kind=doc.kind,
                url=row.url,title=row.title,body=row.body,sha256=row.sha256,published_at=row.published_at,
                issued_on=row.issued_on,effective_on=row.effective_on,notice_number=row.notice_number,
                fetched_at=row.fetched_at,mime=row.mime,filename=row.filename,size_bytes=row.size_bytes,
                origin=row.origin,extraction_error=row.extraction_error,archive_path='objects/'+row.sha256[:2]+'/'+row.sha256,
                policy_document_key=row.policy_document_key, revision=row.revision)


def get_evidence(session, version_id):
    row = session.get(PolicySourceVersion,version_id)
    if row is None:
        return None
    doc = session.get(PolicySourceDocument,row.document_id)
    return _evidence(row,doc) if doc else None


def list_versions(session, document_id, *, brief=True):
    doc = session.get(PolicySourceDocument,document_id)
    if doc is None:
        return []
    row_type = PolicySourceVersion
    if brief:
        rows = session.exec(select(row_type.key,row_type.sha256,row_type.fetched_at,row_type.revision,row_type.title)
            .where(row_type.document_id==document_id).order_by(row_type.revision.desc()).limit(100)).all()
        return [dict(id=key,sha256=digest,fetched_at=stamp,revision=revision,title=title)
                for key,digest,stamp,revision,title in rows]
    rows = session.exec(select(row_type).where(row_type.document_id==document_id)
                        .order_by(row_type.revision.desc()).limit(100)).all()
    return [_evidence(row,doc) for row in rows]


def source_status(session, *, include_csl=False):
    result = []
    for key, source in (MONITORS if include_csl else SOURCES).items():
        row = session.get(PolicySourceRun,key)
        job = session.get(PolicySourceJob,ident('index',key,'index'))
        result.append(dict(source_key=key,label=source.label,index_url=source.index_url,
            checked_at=row.checked_at if row else '',last_success=row.last_success if row else '',
            error=(row.error or (job.error if job else '')) if row else (job.error if job else ''),
            found=row.found if row else 0,**schedule_settings(session, key),state=job.state if job else 'idle'))
    return result


def _artifact_path(root, digest):
    if not isinstance(digest,str) or not ID_RE.fullmatch(digest):
        raise ValueError('资料标识无效')
    return Path(root) / 'policy-sources' / 'objects' / digest[:2] / digest


def save_artifact(root, data):
    digest = sha256(data).hexdigest()
    path = _artifact_path(root,digest)
    if path.is_file() and sha256(path.read_bytes()).hexdigest()==digest:
        return digest
    path.parent.mkdir(parents=True,exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)
    return digest


def read_artifact(root, version):
    path = _artifact_path(root,version.get('sha256'))
    _verified_bytes(path, version)
    return path, version['filename']


def _verified_bytes(path, version):
    try:
        if path.stat().st_size != version['size_bytes']:
            raise ValueError('原始政策资料完整性校验失败')
        data = path.read_bytes()
    except OSError:
        raise FileNotFoundError('原始政策资料暂不可用') from None
    if sha256(data).hexdigest() != version['sha256']:
        raise ValueError('原始政策资料完整性校验失败')
    return data


def parse_archived(engine, root, version_id):
    with Session(engine) as session:
        item = get_evidence(session, version_id)
    if not item or item['kind'] != 'attachment':
        raise ValueError('附件归档版本不存在')
    data = _verified_bytes(_artifact_path(root, item['sha256']), item)
    return fetch.parse_attachment(item['url'], item['filename'], item['title'], item['mime'], data)


def commit_index(session, job, entries, source, now):
    from .models import PolicyInitialNotice
    state = session.get(PolicySourceRun,source.key) or PolicySourceRun(source_key=source.key)
    for item in entries:
        task = _queue(session,source,'notice',item.url,now,title=item.title)
        if not state.last_success:
            doc = session.get(PolicySourceDocument,task.document_id)
            if doc and not doc.latest_version_id and not session.get(PolicyInitialNotice, doc.key):
                session.add(PolicyInitialNotice(document_id=doc.key))
    state.checked_at = state.last_success = at(now)
    state.error, state.found = '', len(entries)
    session.add(state)


def fingerprint(capture, digest, kind):
    if kind != 'notice':
        return ident('attachment', digest, capture.body, capture.extraction_error)
    return ident(capture.title,capture.body,capture.published_at,capture.issued_on,
                 capture.effective_on,capture.notice_number,capture.origin,
                 [(entry.url,entry.title) for entry in capture.attachments])


def commit_capture(session, job, capture, root, source, now):
    doc = session.get(PolicySourceDocument,job.document_id)
    if doc is None:
        raise ValueError('原始公告记录缺失')
    previous = session.get(PolicySourceVersion,doc.latest_version_id) if doc.latest_version_id else None
    digest = sha256(capture.data).hexdigest()
    semantic_hash = fingerprint(capture,digest,doc.kind)
    evidence = None
    unchanged = previous is not None and previous.semantic_hash == semantic_hash
    if doc.kind == 'attachment' and previous and previous.sha256 == digest:
        unchanged = (fetch.attachment_text_quality(capture.body, capture.extraction_error)
                     <= fetch.attachment_text_quality(previous.body, previous.extraction_error))
    if unchanged:
        row = previous
        # An archive from a pre-journal installation may predate its signal.
        if doc.kind == 'notice':
            from .signals import record_notice
            record_notice(session,doc,row,None,archived=True)
        if row.sha256 == digest and not _artifact_path(root,digest).exists():
            save_artifact(root,capture.data)
    else:
        version_key = ident(doc.key,semantic_hash,previous.key if previous else '')
        save_artifact(root,capture.data)
        name = (source.attachment_name(capture.url) if doc.kind=='attachment'
                else 'official-notice.json' if capture.origin=='official_republication' else 'official-notice.html')
        policy_key = ''
        if doc.kind=='notice':
            policy_key = archive_notice(session,dict(title=capture.title,excerpt=capture.body,
                observed_at=at(now),published=capture.published_at,url=capture.url,
                provider=(source.key if source.key!='gacc' else 'gacc_official'
                          if capture.origin=='official' else 'gacc_republication')))
        base_notice = (session.get(PolicySourceVersion,doc.parent_version_id)
                       if doc.kind=='attachment' and doc.parent_version_id else None)
        row = PolicySourceVersion(key=version_key,document_id=doc.key,revision=(previous.revision+1 if previous else 1),
            semantic_hash=semantic_hash,sha256=digest,url=capture.url,title=capture.title,body=capture.body,mime=capture.mime,filename=name,
            size_bytes=len(capture.data),published_at=capture.published_at,issued_on=capture.issued_on,
            effective_on=capture.effective_on,fetched_at=at(now),notice_number=capture.notice_number,
            origin=base_notice.origin if base_notice else capture.origin,
            extraction_error=capture.extraction_error,policy_document_key=policy_key)
        session.add(row)
        doc.latest_version_id, doc.title, doc.updated_at = row.key,row.title,at(now)
        from .signals import record_notice, is_initial_notice
        if doc.kind == 'notice':
            historical = record_notice(session,doc,row,previous)
        else:
            historical = bool(base_notice and is_initial_notice(session,base_notice.key))
        from ..flow.producers import record_policy
        record_policy(session, doc, row, source, base_notice, historical=historical)
        evidence = policy_evidence(doc, row)
    if job.kind != 'reparse':
        doc.state,doc.error = 'ready',''
    for item in capture.attachments:
        _queue(session,source,'attachment',item.url,now,title=item.title,parent=row.key,notice=doc.notice_id)
    if evidence:
        append(session, evidence)

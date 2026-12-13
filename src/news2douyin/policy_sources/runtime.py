"""Retryable, single-lease acquisition with no network I/O inside transactions."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import logging
from threading import Event, Thread

from sqlmodel import Session, select

from ..scheduler.resources import permit
from ..desk.leases import LeaseLost, acquire
from ..storage.articles import lock_news
from . import fetch, service
from .models import PolicySourceDocument, PolicySourceJob, PolicySourceRun
from .registry import MONITORS
from . import signals


LOG = logging.getLogger(__name__)
LEASE = 'official-policy-sources'
MAX_ATTEMPTS = 4


class PolicySourceWorker:
    def __init__(self, engine, root):
        self.engine, self.root = engine, root
        self.closed = Event()
        self.signal = Event()
        self.thread = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.closed.clear()
        self.thread = Thread(target=self._run,name=LEASE,daemon=True)
        self.thread.start()

    def stop(self):
        self.closed.set()
        self.signal.set()
        if self.thread:
            self.thread.join(timeout=2)

    def wake(self):
        self.signal.set()
        return True

    def _run(self):
        while not self.closed.is_set():
            self.signal.clear()
            try:
                active = self.step()
            except LeaseLost:
                active = False
            except Exception:
                LOG.exception('Policy source worker pass failed')
                active = False
            self.signal.wait(0.25 if active else 30)

    def _claim(self, lease, now):
        with Session(self.engine) as session:
            lock_news(session,service.QUEUE_LOCK,'lease/'+LEASE)
            lease.confirm(session)
            for key, source in MONITORS.items():
                settings = service.schedule_settings(session, key)
                if not settings['enabled']:
                    continue
                try:
                    url = source.checked(source.index_url)
                except ValueError as exc:
                    state = session.get(PolicySourceRun,key) or PolicySourceRun(source_key=key)
                    state.checked_at, state.error = service.at(now),str(exc)[:300]
                    session.add(state)
                    continue
                service._queue(session, source, 'index', url, now,
                               revisit=timedelta(minutes=settings['interval_minutes']))
            job = session.exec(select(PolicySourceJob).where(
                PolicySourceJob.state.in_(('queued','retry','running')),
                PolicySourceJob.retry_at<=now.timestamp()).order_by(
                    PolicySourceJob.priority,PolicySourceJob.created_at,PolicySourceJob.key).limit(1)).first()
            if job:
                job.state = 'running'
                if job.document_id:
                    doc = session.get(PolicySourceDocument,job.document_id)
                    if doc and not doc.latest_version_id:
                        doc.state='running'
                session.flush()
                session.expunge(job)
            session.commit()
            return job

    def step(self, now=None):
        if self.closed.is_set():
            return False
        fixed_time = now
        def clock():
            return fixed_time if fixed_time is not None else datetime.now(timezone.utc)
        with acquire(self.engine,LEASE,seconds=100) as lease:
            if not lease:
                return False
            job = self._claim(lease,clock())
            if job is None:
                return False
            source = MONITORS[job.source_key]
            reservation = (nullcontext(True) if job.kind == 'reparse' else
                           permit(self.engine, 'policy-' + job.source_key, lane='live'))
            with reservation as admitted:
                if not admitted:
                    self._finish(lease, job, source, clock(), None, '等待采集资源', interrupted=True)
                    return False
                error = ''
                try:
                    if source.key == 'csl':
                        payload = signals.collect(self.engine,self.root)
                    elif job.kind == 'index':
                        payload = fetch.index(source)
                    elif job.kind == 'notice':
                        payload = fetch.read_notice(source,job.url)
                    elif job.kind == 'reparse':
                        payload = service.parse_archived(self.engine,self.root,job.key)
                    else:
                        payload = fetch.read_attachment(source,job.url,job.creation_title)
                except (ValueError,UnicodeError,OSError) as exc:
                    payload, error = None, str(exc)[:300] or '政策资料读取失败'
            completed_at = clock()
            if self.closed.is_set():
                self._finish(lease,job,source,completed_at,None,'已停止，将重新尝试',interrupted=True)
            else:
                try:
                    self._finish(lease,job,source,completed_at,payload,error)
                except ValueError as exc:
                    self._finish(lease,job,source,completed_at,None,str(exc)[:300] or '资料校验失败')
                except OSError:
                    self._finish(lease,job,source,completed_at,None,'无法写入政策原件归档')
            return True

    def _finish(self,lease,job,source,now,payload,error,*,interrupted=False):
        with Session(self.engine) as session:
            lock_news(session,service.QUEUE_LOCK,'lease/'+LEASE)
            lease.confirm(session)
            current = session.get(PolicySourceJob,job.key)
            current.updated_at = service.at(now)
            if not error:
                current.state,current.error,current.retry_at='ready','',0
                if source.key == 'csl':
                    signals.commit(session,payload,now)
                elif job.kind=='index':
                    service.commit_index(session,job,payload,source,now)
                elif job.kind=='reparse':
                    doc = session.get(PolicySourceDocument,job.document_id)
                    if doc and doc.latest_version_id == job.key:
                        service.commit_capture(session,job,payload,self.root,source,now)
                        if doc.latest_version_id == job.key:
                            current.error = payload.extraction_error
                else:
                    service.commit_capture(session,job,payload,self.root,source,now)
            elif interrupted:
                current.state,current.retry_at = 'queued',0
                if job.document_id:
                    doc = session.get(PolicySourceDocument,job.document_id)
                    if doc and not doc.latest_version_id:
                        doc.state = 'queued'
            else:
                current.attempts+=1
                current.state = 'failed' if job.kind=='reparse' or current.attempts>=MAX_ATTEMPTS else 'retry'
                current.error,current.retry_at = error,now.timestamp() + min(3600,120*2**(current.attempts-1))
                if job.kind=='index':
                    state = session.get(PolicySourceRun,source.key) or PolicySourceRun(source_key=source.key)
                    state.checked_at,state.error=service.at(now),error
                    session.add(state)
                elif job.kind!='reparse':
                    doc = session.get(PolicySourceDocument,job.document_id)
                    if doc:
                        doc.state= 'ready' if doc.latest_version_id else current.state
                        doc.error=error
            session.commit()

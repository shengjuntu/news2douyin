"""Durable, low-priority daily briefing jobs. A published edition is never in flight."""
from datetime import datetime, time, timedelta, timezone
import logging
import os
from threading import Event, Thread
from uuid import uuid4

from sqlalchemy import and_, or_
from sqlmodel import Session, select

from ..digest.calendar import BEIJING
from ..storage.articles import lock_news
from . import briefing
from .models import WorldBriefJob as Job

log = logging.getLogger(__name__)
LOCK = 'world-brief:queue'
ATTEMPTS = 3
LEASE = 600
RETRY_SECONDS = (300, 900)


def schedule_time():
    raw = os.getenv('NEWS2DOUYIN_WORLD_BRIEF_TIME', '07:00')
    try:
        value = datetime.strptime(raw, '%H:%M').time()
    except ValueError:
        return time(7)
    return value


def auto_enabled():
    return os.getenv('NEWS2DOUYIN_WORLD_BRIEF_AUTO_ENABLED', '1').strip().lower() in ('1','true','yes','on')


def _scheduled_day(now):
    local = now.astimezone(BEIJING)
    days_ago = 1 if local.time() >= schedule_time() else 2
    return (local.date() - timedelta(days=days_ago)).isoformat()


def _enqueue(session, day, use_model, automatic, now):
    job = session.get(Job, day)
    if job is None:
        job = Job(day=day, due_at=now, automatic=automatic,
                  use_model=use_model, auto_requested=automatic)
    elif automatic and job.auto_requested:
        return job
    elif job.state in ('queued', 'running'):
        # An automatic request shares work already in progress. A manual
        # click upgrades a queued automatic request to the chosen options.
        if automatic:
            job.auto_requested = True
        elif job.state == 'queued':
            job.automatic = False
            job.use_model = use_model
            job.due_at = now
            job.attempts = 0
            job.error = ''
    else:
        job.state, job.due_at = 'queued', now
        job.lease, job.lease_until, job.attempts, job.error = '', 0, 0, ''
        job.automatic, job.use_model = automatic, use_model
        job.auto_requested = job.auto_requested or automatic
    session.add(job)
    return job


def request(engine, day, *, use_model, now=None):
    with Session(engine) as session:
        lock_news(session, LOCK)
        _enqueue(session, day, use_model, False, (now or datetime.now(timezone.utc)).timestamp())
        session.commit()


def job_view(session, day):
    row = session.get(Job, day)
    return dict(state=row.state, error=row.error, attempts=row.attempts,
                published_revision=row.published_revision, automatic=row.automatic) if row else dict(state='idle')


def _due(now):
    return select(Job).where(or_(and_(Job.state == 'queued', Job.due_at <= now),
                                 and_(Job.state == 'running', Job.lease_until <= now)))


def _claim(engine, now):
    stamp = now.timestamp()
    automatic_day = _scheduled_day(now) if auto_enabled() else ''
    with Session(engine) as session:
        missed = session.get(Job, automatic_day) if automatic_day else None
        unscheduled = bool(automatic_day and (missed is None or not missed.auto_requested))
        if not unscheduled and session.exec(_due(stamp).with_only_columns(Job.day).limit(1)).first() is None:
            return None
    with Session(engine) as session:
        lock_news(session, LOCK)
        if unscheduled:
            model = os.getenv('NEWS2DOUYIN_WORLD_BRIEF_AUTO_USE_MODEL', '0').strip().lower() in ('1','true','yes','on')
            _enqueue(session, automatic_day, model, True, stamp)
            session.flush()
        busy = session.exec(select(Job.day).where(Job.state == 'running', Job.lease_until > stamp).limit(1)).first()
        if busy:
            session.commit()
            return None
        while job := session.exec(_due(stamp).order_by(Job.automatic, Job.due_at, Job.day).limit(1)).first():
            if job.attempts >= ATTEMPTS:
                job.state, job.error, job.lease, job.lease_until = 'failed', '后台任务多次中断，请重新生成。', '', 0
                session.add(job)
                session.flush()
                continue
            job.state, job.lease, job.lease_until = 'running', uuid4().hex, stamp + LEASE
            job.attempts += 1
            payload = job.day, job.lease, job.use_model
            session.add(job)
            session.commit()
            return payload
        session.commit()
        return None


def _finish(engine, day, token, started, finished, data):
    stamp = finished.timestamp()
    with Session(engine) as session:
        lock_news(session, LOCK)
        job = session.get(Job, day)
        if not job or job.lease != token or job.lease_until <= stamp:
            return
        no_inputs = data is not None and not data['indexed'] and not data.get('country_changes') and job.automatic
        if (data is None or no_inputs) and job.attempts < ATTEMPTS:
            job.state = 'queued'
            job.error = '等待事件索引补齐。' if no_inputs else '生成暂未完成，后台将重试。'
            job.due_at = stamp + RETRY_SECONDS[job.attempts - 1]
        elif data is None:
            job.state, job.error = 'failed', '生成失败，已有版本仍可阅读。可手动重试。'
        else:
            job.published_revision = briefing.publish(session, day, data, started, finished)
            job.state, job.error = 'ready', ''
        job.lease, job.lease_until = '', 0
        session.add(job)
        session.commit()


class WorldBriefWorker:
    def __init__(self, engine):
        self.engine = engine
        self.stop_event = Event()
        self.wake_event = Event()
        self.thread = None

    def step(self, now=None):
        started = now or datetime.now(timezone.utc)
        claimed = _claim(self.engine, started)
        if not claimed:
            return False
        day, token, use_model = claimed
        try:
            data = briefing.prepare(self.engine, day, use_model=use_model)
        except Exception:
            log.exception('Could not build world briefing for %s', day)
            data = None
        _finish(self.engine, day, token, started, now or datetime.now(timezone.utc), data)
        return True

    def wake(self):
        self.wake_event.set()

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = Thread(target=self._loop, name='world-brief', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake()
        if self.thread:
            self.thread.join(timeout=5)

    def _loop(self):
        while not self.stop_event.is_set():
            self.wake_event.clear()
            try:
                if self.step():
                    continue
            except Exception:
                log.exception('World briefing worker could not claim or publish a job')
            self.wake_event.wait(30)

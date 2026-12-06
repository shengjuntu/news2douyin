"""Daily country-policy discovery; durable scans and independently retryable extraction."""
from datetime import date, datetime, timedelta, timezone
import logging
import os
from threading import Event, Thread

from sqlmodel import Session, select
from sqlalchemy import delete, update

from ..causal.model import CausalModelError
from ..desk.leases import LeaseLost, acquire
from ..digest.calendar import BEIJING, day_bounds_utc
from ..finance.service import stamp
from ..storage.articles import lock_news
from ..storage.utils import dumps
from .extract import extract
from .models import PolicyAction, PolicyDocument, PolicyScan
from .service import scan

LOG = logging.getLogger(__name__)
LEASE = 'country-policy'
def enabled(name, default='1'):
    return os.getenv('NEWS2DOUYIN_COUNTRY_' + name, default).lower() in ('1','yes','true','on')


def request_day(engine, day):
    with Session(engine) as session:
        lock_news(session, 'policy-scan/' + day)
        row = session.get(PolicyScan, day) or PolicyScan(day=day)
        if row.state != 'running':
            row.state = 'pending'
        session.add(row)
        # Explicit rescans also give previously unresolved material a new pass.
        session.execute(update(PolicyDocument).where(PolicyDocument.day == day,
            PolicyDocument.state.in_(('unresolved', 'retry', 'model_error')))
            .values(state='pending', retry_at=0, attempts=0))
        session.commit()


def due(session, now):
    today = now.astimezone(BEIJING).date()
    if enabled('AUTO'):
        for day in (today, today - timedelta(days=1)):
            key = day.isoformat()
            row = session.get(PolicyScan, key)
            if not row or (row.state == 'ready' and (not row.checked or
                    (row.checked < stamp(day_bounds_utc(day)[1]) and
                     row.checked < stamp(now-timedelta(hours=4))))):
                return key
    return session.exec(select(PolicyScan.day).where(
        (PolicyScan.state.in_(('pending','running'))) |
        ((PolicyScan.state == 'error') & (PolicyScan.checked < stamp(now-timedelta(minutes=20)))))
        .order_by(PolicyScan.day.desc()).limit(1)).first()


class PolicyWorker:
    def __init__(self, engine, root):
        self.engine, self.root = engine, root
        self.closed = Event()
        self.signal = Event()
        self.thread = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.closed.clear()
        self.thread = Thread(target=self._run, name='country-policy', daemon=True)
        self.thread.start()

    def stop(self):
        self.closed.set()
        self.signal.set()
        if self.thread:
            self.thread.join(timeout=2)

    def _run(self):
        self.signal.wait(10)
        while not self.closed.is_set():
            self.signal.clear()
            try:
                active = self.step()
            except Exception:
                LOG.exception('Country policy worker failed')
                active = False
            self.signal.wait(0.5 if active else 30)

    def step(self, now=None):
        now = now or datetime.now(timezone.utc)
        with acquire(self.engine, LEASE, seconds=300) as lease:
            if not lease:
                return False
            def checkpoint():
                if self.closed.is_set():
                    raise LeaseLost('stopping')
                lease.touch()
            with Session(self.engine) as session:
                day = due(session, now)
            if day:
                with Session(self.engine) as session:
                    lock_news(session, 'policy-scan/' + day)
                    job = session.get(PolicyScan, day) or PolicyScan(day=day)
                    job.state = 'running'
                    session.add(job)
                    session.commit()
                try:
                    counts = scan(self.engine, self.root, date.fromisoformat(day), now, checkpoint)
                    error = ''
                except LeaseLost:
                    raise
                except Exception:
                    LOG.exception('Country policy intake failed for %s', day)
                    counts, error = {}, '扫描失败，后台将重试'
                with Session(self.engine) as session:
                    lock_news(session, 'lease/' + LEASE, 'policy-scan/' + day)
                    lease.confirm(session)
                    job = session.get(PolicyScan, day)
                    job.state, job.checked, job.error = ('error' if error else 'ready'), stamp(now), error
                    job.counts = dumps(counts)
                    session.commit()
            with Session(self.engine) as session:
                docs = session.exec(select(PolicyDocument).where(PolicyDocument.state.in_(('pending','retry')),
                    PolicyDocument.retry_at <= now.timestamp()).order_by(PolicyDocument.day.desc(),
                    PolicyDocument.key).limit(16)).all()
                session.expunge_all()
            for doc in docs:
                checkpoint()
                try:
                    actions = extract(doc, use_model=enabled('USE_MODEL'))
                    state = 'matched' if actions else 'unresolved'
                except CausalModelError:
                    actions, state = [], 'retry'
                with Session(self.engine) as session:
                    lock_news(session, 'lease/' + LEASE)
                    lease.confirm(session)
                    row = session.get(PolicyDocument, doc.key)
                    if row.observed != doc.observed:
                        continue
                    row.attempts += 1
                    row.state = state
                    if state == 'retry':
                        if row.attempts >= 3:
                            row.state = 'model_error'
                        row.retry_at = now.timestamp() + min(21600, 300 * 2**min(row.attempts-1, 7))
                    else:
                        session.execute(delete(PolicyAction).where(PolicyAction.document == doc.key))
                        session.add_all([PolicyAction(**a) for a in actions])
                    session.commit()
            return bool(day or docs)

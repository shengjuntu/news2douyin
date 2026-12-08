"""Claim one unit of work at a time; readers always see immutable published editions."""
from datetime import datetime, timedelta, timezone
import logging
import os
from threading import Event, Thread

from fastapi import HTTPException
from sqlmodel import Session, select

from ..desk.leases import acquire, LeaseLost
from ..digest.calendar import BEIJING
from ..finance.service import stamp
from ..storage.articles import lock_news
from ..storage.utils import dumps, loads
from . import edition, needs, trade
from .models import ExportNeedRegistration, ExportReading, ExportWatch, ExportWatchSource, ExportWeekEdition, ExportWeekJob

LOG = logging.getLogger(__name__)
LEASE = 'export-weekly-worker'


def schedule(now):
    local = now.astimezone(BEIJING)
    week = edition.monday(local.date())
    if now < edition.saturday_close(week.isoformat()):
        week -= timedelta(weeks=1)
    return week


def request_week(engine, week):
    with Session(engine) as s:
        lock_news(s, 'export-week/'+week)
        job = s.get(ExportWeekJob, week) or ExportWeekJob(week=week)
        if job.state != 'running':
            job.state, job.attempts, job.error, job.due = 'queued', 0, '', 0
        s.add(job)
        s.commit()


class WeeklyWorker:
    def __init__(self, engine):
        self.engine = engine
        self.closed, self.signal = Event(), Event()
        self.thread = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.closed.clear()
        self.thread = Thread(target=self._run, name='export-weekly', daemon=True)
        self.thread.start()

    def stop(self):
        self.closed.set()
        self.signal.set()
        if self.thread:
            self.thread.join(timeout=2)

    def _run(self):
        while not self.closed.is_set():
            self.signal.clear()
            try:
                active = self.step()
            except Exception:
                LOG.exception('Weekly export worker encountered an error')
                active = False
            self.signal.wait(1 if active else 60)

    def _queue(self, now):
        week = schedule(now)
        with Session(self.engine) as s:
            if os.getenv('NEWS2DOUYIN_EXPORT_WEEKLY_AUTO','1').lower() not in ('0','false','off','no'):
                previous = s.exec(select(ExportWeekJob.week).where(ExportWeekJob.automatic.is_(True))
                                  .order_by(ExportWeekJob.week.desc()).limit(1)).first()
                if previous:
                    week = min(week, datetime.fromisoformat(previous).date()+timedelta(weeks=1))
                key = week.isoformat()
                if previous != key:
                    lock_news(s, 'export-week/'+key)
                    job = s.get(ExportWeekJob, key) or ExportWeekJob(week=key)
                    job.automatic = True
                    s.add(job)
                    s.commit()
            return s.exec(select(ExportWeekJob.week).where(
                ExportWeekJob.state.in_(('queued','running','retry')), ExportWeekJob.due <= now.timestamp())
                .order_by(ExportWeekJob.week.desc()).limit(1)).first()

    def step(self, now=None):
        fixed_time = now
        def clock():
            return fixed_time if fixed_time is not None else datetime.now(timezone.utc)
        now = clock()
        with acquire(self.engine, LEASE, seconds=300) as lease:
            if not lease:
                return False
            def checkpoint():
                if self.closed.is_set():
                    raise LeaseLost('worker stopping')
                lease.touch()
            registered = self._backfill_subscriptions(checkpoint)
            week = self._queue(now)
            if week:
                self._generate(week, now, lease, checkpoint)
            with Session(self.engine) as s:
                watch = s.exec(select(ExportWatch).where(ExportWatch.active.is_(True), ExportWatch.due <= now.timestamp())
                    .order_by(ExportWatch.due, ExportWatch.key).limit(1)).first()
                selection = s.get(ExportWatchSource, watch.key) if watch else None
                s.expunge_all()
            if watch:
                checkpoint()
                self._check(watch, clock, lease, selection)
            return bool(week or watch or registered)

    def _backfill_subscriptions(self, checkpoint):
        with Session(self.engine) as session:
            keys = session.exec(select(ExportWatch.key)
                .outerjoin(ExportNeedRegistration, ExportNeedRegistration.watch == ExportWatch.key)
                .where(ExportWatch.active.is_(True), ExportNeedRegistration.watch.is_(None))
                .order_by(ExportWatch.key).limit(10)).all()
        for key in keys:
            checkpoint()
            with Session(self.engine) as session:
                lock_news(session, 'export-watch/'+key)
                watch = session.get(ExportWatch, key)
                if watch and watch.active and session.get(ExportNeedRegistration, key) is None:
                    needs.sync(session, watch, session.get(ExportWatchSource, key))
                    session.commit()
        return bool(keys)

    def _generate(self, week, now, lease, checkpoint):
        with Session(self.engine) as s:
            lock_news(s, 'export-week/'+week)
            job = s.get(ExportWeekJob, week)
            job.state = 'running'
            s.commit()
        try:
            with Session(self.engine) as s:
                if self.engine.dialect.name == 'postgresql':
                    s.connection(execution_options={'isolation_level':'REPEATABLE READ'})
                else:
                    s.connection().exec_driver_sql('BEGIN')
                data = edition.compose(s, week, checkpoint, window=edition.edition_window(s, week))
        except LeaseLost:
            raise
        except Exception:
            LOG.exception('Weekly export edition %s failed', week)
            with Session(self.engine) as s:
                lock_news(s, 'export-week/'+week, 'lease/'+LEASE)
                lease.confirm(s)
                job = s.get(ExportWeekJob, week)
                job.attempts += 1
                job.state = 'retry' if job.attempts < 3 else 'error'
                job.error, job.due = '周报生成失败，可重新生成', now.timestamp()+300*job.attempts
                s.commit()
            return
        with Session(self.engine) as s:
            lock_news(s, 'export-week/'+week, 'lease/'+LEASE)
            lease.confirm(s)
            old = edition.latest(s, week)
            payload = dumps(data)
            if not old or (old.payload != payload and 'editor_body' not in loads(old.payload, {})):
                s.add(ExportWeekEdition(week=week,revision=old.revision+1 if old else 1,
                                        published=stamp(now),payload=payload))
            job = s.get(ExportWeekJob, week)
            job.state, job.error, job.attempts = 'ready', '', 0
            s.commit()

    def _check(self, watch, clock, lease, selection):
        try:
            data = trade.read(watch, clock().astimezone(BEIJING).date(), selection)
            error = ''
        except (ValueError, KeyError, TypeError, AttributeError, HTTPException) as exc:
            error = str(exc.detail if isinstance(exc, HTTPException) else exc)[:180]
            data = None
        now = clock()
        with Session(self.engine) as s:
            lock_news(s, 'export-watch/'+watch.key, 'lease/'+LEASE)
            lease.confirm(s)
            row = s.get(ExportWatch, watch.key)
            if not row or not row.active:
                return
            row.checked = stamp(now)
            if data is None:
                row.failures += 1
                row.due = now.timestamp() + min(86400, 900 * 2**min(row.failures-1,7))
                row.status = '查询失败 · ' + error
            else:
                old = s.exec(select(ExportReading).where(ExportReading.watch == row.key)
                             .order_by(ExportReading.version.desc()).limit(1)).first()
                previous = trade.checked_reading(loads(old.payload, {}), selection) if old else {}
                # Optional detail outages must not invalidate previously verified figures.
                # Carry a quantity only for the same file, value and denominator scope.
                for name in ('baseline','target'):
                    point, prior = data[name], previous.get(name,{})
                    if (point.pop('quantity_error', False) and prior.get('qty') is not None
                            and trade.amount_value(prior) == trade.amount_value(point)
                            and prior.get('file_id') == point.get('file_id')):
                        point['qty'], point['unit'] = prior['qty'], prior['unit']
                    if point.get('qty') is not None:
                        same = (all(point.get(k) == prior.get(k) for k in ('qty','unit','file_id','currency'))
                                and trade.amount_value(point) == trade.amount_value(prior))
                        point['quantity_observed'] = prior.get('quantity_observed',stamp(now)) if same else stamp(now)
                if data.pop('share_error', False):
                    data['share'] = previous.get('share')
                    if 'share_pending' in previous:
                        data['share_pending'] = previous['share_pending']
                if data['share']:
                    prior_share = previous.get('share') or {}
                    same = all(data['share'].get(k) == prior_share.get(k) for k in
                               ('period','percent','from_china_usd','total_imports_usd','evidence'))
                    data['share']['observed'] = prior_share.get('observed',stamp(now)) if same else stamp(now)
                payload = dumps(data)
                if not old or (old.payload != payload and 'editor_body' not in loads(old.payload, {})):
                    s.add(ExportReading(watch=row.key, version=old.version+1 if old else 1,
                                        observed=stamp(now), payload=payload))
                available = trade.amount_value(data['target']) is not None
                row.status = '已取得目标月金额，定期核对修订' if available else trade.waiting_status(data['target'])
                row.failures = 0
                row.due = now.timestamp() + (7 if available else 1)*86400
            s.commit()

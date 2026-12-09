"""Independent, lease-protected daily finance publisher."""

import logging
import os
from datetime import date, datetime, timedelta, timezone
from tempfile import SpooledTemporaryFile
from threading import Event, Thread

from sqlmodel import Session, select

from ..desk.leases import LeaseLost, acquire
from ..digest.calendar import BEIJING
from ..storage.articles import lock_news
from ..storage.models import utc_now_iso
from ..storage.utils import dumps
from . import feeds, service, subscriptions
from .models import FinanceEdition, FinanceFeed

log = logging.getLogger(__name__)
LEASE_KEY = 'daily-finance'
TODAY_REFRESH = timedelta(hours=2)
RETRY = timedelta(minutes=15)
PUBLISH_HOUR = 7


def auto_enabled():
    return os.getenv('NEWS2DOUYIN_FINANCE_AUTO_ENABLED', '1').strip().lower() not in {'0', 'false', 'off', 'no'}


def _elapsed(since, now):
    return now - datetime.fromisoformat(since.replace('Z', '+00:00')) if since else timedelta.max


def request(engine, day):
    with Session(engine) as session:
        lock_news(session, 'finance-edition/' + day)
        row = session.get(FinanceEdition, day) or FinanceEdition(day=day)
        if row.state not in {'pending', 'building'} or not row.requested:
            row.state = 'pending'
            row.requested = utc_now_iso()
            row.error = ''
            session.add(row)
            session.commit()


def _scheduled_day(session, now):
    local = now.astimezone(BEIJING)
    today = local.date()
    yesterday = (today - timedelta(days=1)).isoformat()
    current = today.isoformat()
    if local.hour >= PUBLISH_HOUR:
        row = session.get(FinanceEdition, yesterday)
        if not row or (not row.final and _elapsed(row.attempted, now) >= RETRY):
            return yesterday
    row = session.get(FinanceEdition, current)
    if not row or _elapsed(row.attempted, now) >= (RETRY if row.state == 'error' else TODAY_REFRESH):
        return current
    return None


class Interrupted(RuntimeError):
    pass


class FinanceWorker:
    def __init__(self, engine, storage_root):
        self.engine = engine
        self.storage_root = storage_root
        self.closed = Event()
        self.signal = Event()
        self.thread = None

    def start(self):
        if not self.thread or not self.thread.is_alive():
            self.closed.clear()
            self.thread = Thread(target=self._loop, name='daily-finance', daemon=True)
            self.thread.start()

    def stop(self):
        self.closed.set()
        self.signal.set()
        if self.thread:
            self.thread.join(timeout=2)

    def wake(self):
        self.signal.set()

    def _loop(self):
        self.signal.wait(5)
        while not self.closed.is_set():
            self.signal.clear()
            try:
                self.run_once()
            except (Interrupted, LeaseLost):
                if self.closed.is_set():
                    return
            except Exception:
                log.exception('Daily finance worker failed')
            self.signal.wait(30)

    def run_once(self, now=None):
        now = now or datetime.now(timezone.utc)
        with acquire(self.engine, LEASE_KEY, seconds=120) as lease:
            if lease is None:
                return False

            def checkpoint():
                if self.closed.is_set():
                    raise Interrupted()
                lease.touch()

            with Session(self.engine) as session:
                job = session.exec(select(FinanceEdition.day).where(FinanceEdition.state.in_(('pending', 'building')))
                                   .order_by(FinanceEdition.requested, FinanceEdition.day).limit(1)).first()
                automatic = auto_enabled()
                due = job or (_scheduled_day(session, now) if automatic else None)
                feed_states = {row.key: row for row in session.exec(select(FinanceFeed))}
            if not due and not automatic:
                return False
            for key, configured in feeds.FEEDS.items():
                checkpoint()
                state = feed_states.get(key)
                delay = RETRY if state and state.error else timedelta(seconds=configured.interval)
                if not state or _elapsed(state.checked, now) >= delay:
                    feeds.refresh(self.engine, key)
            if not due:
                return False
            with SpooledTemporaryFile(max_size=262144, mode='w+t', encoding='ascii') as receipts:
                self._build(due, now, lease, checkpoint, receipts)
            return True

    def _build(self, day, now, lease, checkpoint, receipts):
        with Session(self.engine) as session:
            lock_news(session, 'lease/' + LEASE_KEY, 'finance-edition/' + day)
            lease.confirm(session)
            row = session.get(FinanceEdition, day) or FinanceEdition(day=day, requested=service.stamp(now))
            row.state = 'building'
            row.attempted = service.stamp(now)
            row.error = ''
            session.add(row)
            session.commit()
        try:
            cutoff = datetime.now(timezone.utc)
            result = service.build(self.engine, self.storage_root, date.fromisoformat(day), cutoff, checkpoint, receipts=receipts)
            checkpoint()
        except (LeaseLost, Interrupted):
            raise
        except Exception:
            log.exception('Daily finance build failed for %s', day)
            with Session(self.engine) as session:
                lock_news(session, 'lease/' + LEASE_KEY, 'finance-edition/' + day)
                lease.confirm(session)
                row = session.get(FinanceEdition, day)
                row.state = 'error'
                row.error = '生成失败，请重试。上次已发布的版本仍可查看。'
                session.commit()
            return

        with Session(self.engine) as session:
            lock_news(session, 'lease/' + LEASE_KEY, 'finance-edition/' + day)
            lease.confirm(session)
            service.save_evidence(session, result)
            row = session.get(FinanceEdition, day)
            row.state = 'ready'
            row.final = day < now.astimezone(BEIJING).date().isoformat()
            row.published = utc_now_iso()
            row.revision += 1
            row.payload = dumps(result)
            subscriptions.acknowledge(session, receipts, day)
            session.commit()

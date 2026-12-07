"""Bounded background discovery, independent of edition and focus jobs."""
from datetime import datetime, timezone
import logging
import os
from threading import Event, Thread

from sqlalchemy import func
from sqlmodel import Session, select

from ..desk.leases import LeaseLost, acquire
from ..digest.calendar import BEIJING
from ..storage.articles import lock_news
from . import config, ingress, service
from .ingress_models import DiscoveryInput
from .models import TradeDiscoveryCursor, TradeDiscoveryReplay


LOG = logging.getLogger(__name__)
LEASE = 'trade-discovery'
BATCH = 60
SEED_SOURCES = ('policy', 'documents', 'reports')


def automatic_enabled():
    return os.getenv('NEWS2DOUYIN_TRADE_DISCOVERY_AUTO', '1').strip().lower() in ('1','true','yes','on')


class DiscoveryWorker:
    def __init__(self, engine):
        self.engine = engine
        self.closed, self.signal = Event(), Event()
        self.thread = None
        self.last_error = ''
        self.active_config = ''

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.closed.clear()
        self.thread = Thread(target=self._run, name=LEASE, daemon=True)
        self.thread.start()

    def stop(self):
        self.closed.set()
        self.signal.set()
        if self.thread:
            self.thread.join(timeout=2)

    def wake(self):
        self.signal.set()

    def _run(self):
        while not self.closed.is_set():
            self.signal.clear()
            try:
                changed = self.step()
                self.last_error = ''
            except LeaseLost:
                changed = False
            except ValueError as exc:
                changed = False
                self.last_error = str(exc)[:400]
            except Exception:
                LOG.exception('Trade discovery batch failed')
                changed = False
                self.last_error = '最近一批发现处理失败，稍后重试。'
            self.signal.wait(0.1 if changed else 30)

    def _live(self, session, settings, key, now):
        start, _ = service.replay_bounds(service.recent_start(now), now.astimezone(BEIJING).date().isoformat())
        changed = False
        for engine in service.engines_for(settings):
            cursor_id = service.cursor_key(key, engine)
            cursor = session.get(TradeDiscoveryCursor, cursor_id)
            if cursor is None:
                recent_seq = session.exec(select(func.min(DiscoveryInput.seq))
                    .where(DiscoveryInput.observed_at >= service.stamp(start))).one()
                sequence = (recent_seq-1 if recent_seq is not None else
                            session.exec(select(func.max(DiscoveryInput.seq))).one() or 0)
                cursor = TradeDiscoveryCursor(key=cursor_id, config_key=key, engine=engine,
                                              seq=sequence, updated_at=service.stamp(now))
                session.add(cursor)
            rows = ingress.after(session, seq=cursor.seq, limit=BATCH)
            if not rows:
                continue
            service.assess(session, rows, settings, (engine,), now=now)
            cursor.seq, cursor.updated_at = rows[-1].seq, service.stamp(now)
            changed = True
        return changed

    def _replay(self, session, replay, settings, now):
        start, end = (service.stamp(x) for x in service.replay_bounds(replay.start_day, replay.end_day))
        if replay.source_index < len(SEED_SOURCES):
            replay.state = 'scanning'
            source = SEED_SOURCES[replay.source_index]
            replay.source_cursor, exhausted, count = ingress.seed_batch(
                session, source, replay.source_cursor, start, end, BATCH)
            replay.processed += count
            if exhausted:
                replay.source_index += 1
                replay.source_cursor = ''
                if replay.source_index == len(SEED_SOURCES):
                    replay.input_until = session.exec(select(func.max(DiscoveryInput.seq))).one() or 0
                    replay.state = 'evaluating'
        else:
            rows = session.exec(select(DiscoveryInput).where(
                DiscoveryInput.seq > replay.input_seq, DiscoveryInput.seq <= replay.input_until,
                DiscoveryInput.observed_at >= start, DiscoveryInput.observed_at < end)
                .order_by(DiscoveryInput.seq).limit(BATCH)).all()
            if rows:
                service.assess(session, rows, settings, service.engines_for(settings), now=now)
                replay.input_seq = rows[-1].seq
                replay.assessed += len(rows)
            else:
                replay.state = 'done'
        replay.updated_at = service.stamp(now)

    def step(self, now=None):
        if self.closed.is_set():
            return False
        now = now or datetime.now(timezone.utc)
        settings = config.load_settings()
        key = service.config_key(settings)
        self.active_config = key
        enabled = automatic_enabled()
        with acquire(self.engine, LEASE, seconds=90) as lease:
            if not lease:
                return False
            with Session(self.engine) as session:
                lock_news(session, 'lease/' + LEASE)
                lease.confirm(session)
                if enabled and session.get(TradeDiscoveryReplay, service.digest(key, 'bootstrap')) is None:
                    service.queue_replay(session, settings, service.recent_start(now),
                                         now.astimezone(BEIJING).date().isoformat(), bootstrap=True, now=now)
                active = self._live(session, settings, key, now) if enabled else False
                # Let live candidates advance once each pass before taking a replay chunk.
                replay = session.exec(select(TradeDiscoveryReplay).where(
                    TradeDiscoveryReplay.config_key == key, TradeDiscoveryReplay.state.in_(service.RUNNING_REPLAY))
                    .order_by(TradeDiscoveryReplay.created_at, TradeDiscoveryReplay.key).limit(1)).first()
                if replay:
                    try:
                        with session.begin_nested():
                            self._replay(session, replay, settings, now)
                            replay.error = ''
                    except Exception:
                        LOG.exception('Trade discovery replay interrupted')
                        replay.error = '此批材料处理失败，后台将从断点重试。'
                        replay.updated_at = service.stamp(now)
                        session.commit()
                        return False
                session.commit()
                return active or replay is not None

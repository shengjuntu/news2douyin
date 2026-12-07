"""Poll registered trade needs independently of the weekly report."""
from datetime import datetime, timezone
import logging
import os
from threading import Event, Thread

from sqlalchemy import or_
from sqlmodel import Session, select

from ..desk.leases import LeaseLost, acquire
from ..server.interop import trade_view_settings
from ..storage.articles import lock_news
from ..trade_needs.models import TradeDataNeed
from ..trade_needs.service import LOCK_NAME
from . import observations
from .runtime_models import TradeReviewPeer, TradeReviewPoll


LOG = logging.getLogger(__name__)
LEASE = 'trade-observation-poll'
PEER = 'tradeview'
REFRESH_SECONDS = 6 * 60 * 60
RETRY_SECONDS = 15 * 60
PEER_RETRY_CAP = 60 * 60
PEER_UNAVAILABLE = frozenset({401, 403, 429, 502, 503, 504})


def automatic_polling_enabled():
    return (os.getenv('NEWS2DOUYIN_TRADE_REVIEW_AUTO', '1').strip().lower() in ('1', 'true', 'yes', 'on')
            and trade_view_settings() is not None)


def _stamp(instant):
    return instant.astimezone(timezone.utc).isoformat(timespec='microseconds')


def _delay(failures, maximum):
    return min(maximum, RETRY_SECONDS * 2**min(failures - 1, 10))


class ObservationPollWorker:
    def __init__(self, engine, *, client_factory=None):
        self.engine = engine
        self.client_factory = client_factory
        self.closed, self.signal = Event(), Event()
        self.thread = None
        self.last_error = ''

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
                active = self.step()
            except LeaseLost:
                active = False
            except Exception:
                LOG.exception('TradeView observation poll failed')
                self.last_error = '贸易观测读取失败，后台将重试。'
                active = False
            self.signal.wait(1 if active else 60)

    def _pick(self, instant):
        with Session(self.engine) as session:
            peer = session.get(TradeReviewPeer, PEER)
            if peer and peer.cooldown_until > instant.timestamp():
                self.last_error = peer.error
                return None
            return session.exec(select(TradeDataNeed.key, TradeDataNeed.updated_at)
                .outerjoin(TradeReviewPoll, TradeReviewPoll.need_id == TradeDataNeed.key)
                .where(TradeDataNeed.active.is_(True), or_(TradeReviewPoll.need_id.is_(None),
                       TradeReviewPoll.need_revision != TradeDataNeed.updated_at,
                       TradeReviewPoll.due_at <= instant.timestamp()))
                .order_by(TradeReviewPoll.due_at.asc().nulls_first(), TradeDataNeed.key).limit(1)).first()

    def _finish(self, key, revision, instant, result, lease):
        failures = result['errors']
        error = failures[0]['error'] if failures else ''
        peer_error = next((failure['error'] for failure in failures
                           if failure.get('http_status') in PEER_UNAVAILABLE), '')
        checked = _stamp(instant)
        with Session(self.engine) as session:
            lock_news(session, 'lease/' + LEASE, LOCK_NAME)
            lease.confirm(session)
            need = session.get(TradeDataNeed, key)
            if not need or not need.active or need.updated_at != revision:
                return
            schedule = session.get(TradeReviewPoll, key) or TradeReviewPoll(
                need_id=key, need_revision=revision, checked_at=checked, due_at=0)
            schedule.need_revision, schedule.checked_at = revision, checked
            schedule.failures = schedule.failures + 1 if error else 0
            interval = _delay(schedule.failures, REFRESH_SECONDS) if error else REFRESH_SECONDS
            schedule.due_at, schedule.error = instant.timestamp() + interval, error
            session.add(schedule)
            if peer_error or not error:
                peer = session.get(TradeReviewPeer, PEER) or TradeReviewPeer(key=PEER)
                if peer_error:
                    peer.failures += 1
                    peer.cooldown_until = instant.timestamp() + _delay(peer.failures, PEER_RETRY_CAP)
                    peer.error = peer_error
                else:
                    peer.failures, peer.cooldown_until, peer.error = 0, 0, ''
                    peer.last_success = checked
                session.add(peer)
            session.commit()
        self.last_error = error

    def step(self, now=None):
        def clock():
            return now if now is not None else datetime.now(timezone.utc)

        if self.closed.is_set() or not automatic_polling_enabled():
            self.last_error = ''
            return False
        if not self._pick(clock()):
            return False
        with acquire(self.engine, LEASE, seconds=120) as lease:
            if not lease:
                return False
            pending = self._pick(clock())
            if not pending or self.closed.is_set():
                return False
            key, revision = pending
            lease.touch()

            def before_record(session):
                lock_news(session, 'lease/' + LEASE)
                lease.confirm(session)

            try:
                result = observations.refresh_need(self.engine, key, client_factory=self.client_factory,
                                                   clock=clock, before_record=before_record)
            except LookupError:
                # The owner withdrew this need while the remote read was pending.
                return False
            self._finish(key, revision, clock(), result, lease)
            return True

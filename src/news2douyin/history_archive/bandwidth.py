"""Give active live intake transfers bandwidth on the same international link."""
import logging
import os
from time import monotonic, time

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from ..scheduler.resources import AcquisitionResource
from ..intake.models import FeedState
from ..intake.service import runtime_enabled

log = logging.getLogger(__name__)


class HistoryBandwidth:
    def __init__(self, engine):
        self.engine = engine
        try:
            limit = int(os.getenv('NEWS2DOUYIN_HISTORY_LIVE_KIB_PER_SECOND', '32'))
        except ValueError:
            limit = 32
        self.limit = max(0, limit) * 1024
        self.active = False
        self.probe_failed = False
        self.next_check = 0.0
        self.finish = 0.0

    def _live_transfer(self):
        with Session(self.engine) as session:
            if session.exec(select(AcquisitionResource.source).where(
                    AcquisitionResource.lane == 'live', AcquisitionResource.active_until > time()).limit(1)).first():
                return True
            return runtime_enabled() and session.exec(select(FeedState.key).where(
                FeedState.enabled.is_(True), FeedState.lease_until > time(),
                FeedState.lease != '').limit(1)).first() is not None

    def charge(self, size, worker):
        if not self.limit:
            return 0
        now = monotonic()
        if now >= self.next_check:
            try:
                active = self._live_transfer()
                self.probe_failed = False
            except SQLAlchemyError:
                # Preserve the verified download even if the status read fails.
                if not self.probe_failed:
                    log.warning('Cannot read live intake leases; limiting historical bandwidth')
                self.probe_failed = True
                active = True
            if active and not self.active:
                self.finish = now
            self.active = active
            self.next_check = now + 5
        if not self.active:
            return 0
        # Credit elapsed network time. A slow response gains no extra delay if
        # the previous block naturally took at least its bandwidth allowance.
        self.finish = max(now, self.finish + size / self.limit)
        while (remaining := self.finish - monotonic()) > 0:
            if worker.is_set():
                raise InterruptedError('历史归档已暂停')
            worker.stop_event.wait(min(remaining, 0.25))
        return self.limit

"""Cross-process admission for source transfers. Transactions only book/release slots."""
from contextlib import contextmanager, nullcontext
import logging
import os
import re
from threading import Event, Thread
from time import sleep, time
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Field, Session, SQLModel, select

from ..storage.articles import lock_news

LOG = logging.getLogger(__name__)
# A separate historical slot allows progress even when live sources are busy.
LANES = {
    'newsnow': 'local', 'worldnewsapi': 'live', 'gdelt': 'live', 'gkg': 'live',
    'gdelt-live': 'live', 'policy-mofcom': 'live', 'policy-gacc': 'live',
    'policy-tariff_cn': 'live', 'policy-bis': 'live', 'policy-csl': 'live',
    'gdelt-history': 'history', 'gdelt-repair': 'history',
    'gdelt-projection': 'projection', 'newsnow-projection': 'projection',
}
LEASE_SECONDS = 120
LOCK = 'acquisition-resource-budgets'


class AcquisitionResource(SQLModel, table=True):
    source: str = Field(primary_key=True)
    lane: str
    owner: str = ''
    active_until: float = 0
    last_grant_at: float = 0
    last_release_at: float = 0
    wait_since: float = 0
    waiting_until: float = 0
    reason: str = ''
    grants: int = 0
    deferrals: int = 0


class JoinedCollectionRequest(SQLModel, table=True):
    """Client idempotency key that joined an already-scheduled source fetch."""
    key: str = Field(primary_key=True)
    task_id: str = Field(index=True)
    request_hash: str


def _integer(name, default, low, high):
    try:
        return max(low, min(high, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def _limit(lane):
    if lane == 'live':
        return _integer('NEWS2DOUYIN_ACQUISITION_LIVE_SLOTS', 3, 1, 16)
    if lane == 'projection':
        return _integer('NEWS2DOUYIN_ACQUISITION_PROJECTION_SLOTS', 1, 1, 8)
    return 1


def _try(engine, source, lane, owner, now):
    with Session(engine) as session:
        lock_news(session, LOCK)
        row = session.get(AcquisitionResource, source) or AcquisitionResource(source=source, lane=lane)
        peers = session.exec(select(AcquisitionResource).where(
            AcquisitionResource.lane == lane, AcquisitionResource.source != source)).all()
        quota_due = (row.last_grant_at + _integer('NEWS2DOUYIN_WORLDNEWS_MIN_INTERVAL_SECONDS', 0, 0, 3600)
                     if source == 'worldnewsapi' and row.last_grant_at else 0)
        reason = ''
        if row.active_until > now:
            reason = '同一来源正在采集'
        elif quota_due > now:
            reason = '等待 World News API 调用间隔'
        elif sum(p.active_until > now for p in peers) >= _limit(lane):
            reason = {'history': '等待历史下载时隙', 'projection': '等待数据库投影时隙',
                      'local': '等待本地来源时隙', 'live': '等待实时网络时隙'}[lane]
        elif lane in ('history', 'projection') and any(p.waiting_until > now and
                (row.waiting_until <= now or p.wait_since < row.wait_since) for p in peers):
            # Two independent repair queues share this lane. Hand off at package boundaries.
            reason = '较早的任务正在等待同一资源'
        if reason:
            if row.waiting_until <= now:
                row.wait_since = now
            row.reason = reason
            row.waiting_until = max(quota_due, now + (6 if lane in ('history', 'projection') else 35))
            row.deferrals += 1
        else:
            row.owner, row.active_until, row.last_grant_at = owner, now + LEASE_SECONDS, now
            row.reason, row.wait_since, row.waiting_until = '', 0, 0
            row.grants += 1
        session.add(row)
        session.commit()
        return not reason


def _renew(engine, source, owner, done):
    while not done.wait(LEASE_SECONDS / 3):
        try:
            now = time()
            with Session(engine) as session:
                result = session.exec(update(AcquisitionResource).where(
                    AcquisitionResource.source == source, AcquisitionResource.owner == owner,
                    AcquisitionResource.active_until > now).values(active_until=now + LEASE_SECONDS))
                session.commit()
                if not result.rowcount:
                    return
        except SQLAlchemyError:
            LOG.exception('Cannot renew acquisition permit for %s', source)


@contextmanager
def permit(engine, source, *, lane=None, wait=False, check=None, stop=None):
    """False means leave the job in its own queue. Blocking callers can check cancellation."""
    lane = LANES.get(source, lane)
    if lane not in ('local', 'live', 'history', 'projection') or not re.fullmatch(r'[a-z][a-z0-9._-]{0,79}', source):
        raise ValueError('采集来源或资源通道无效')
    owner = uuid4().hex
    while True:
        if stop is not None and stop.is_set():
            yield False
            return
        if check:
            check()
        if _try(engine, source, lane, owner, time()):
            break
        if not wait:
            yield False
            return
        if stop is None:
            sleep(1)
        else:
            stop.wait(1)
    done = Event()
    heartbeat = Thread(target=_renew, args=(engine, source, owner, done),
                       name='acquisition-heartbeat', daemon=True)
    heartbeat.start()
    try:
        yield True
    finally:
        done.set()
        heartbeat.join(timeout=2)
        with Session(engine) as session:
            session.exec(update(AcquisitionResource).where(
                AcquisitionResource.source == source, AcquisitionResource.owner == owner)
                .values(owner='', active_until=0, last_release_at=time()))
            session.commit()


class AcquisitionDeferred(Exception):
    """The durable job remains eligible after its resource wait."""
    def __init__(self, source):
        super().__init__(source)
        self.source = source


def acquisition_retry_at(session, source):
    now = time()
    if source == 'worldnewsapi':
        row = session.get(AcquisitionResource, source)
        if row:
            minimum = _integer('NEWS2DOUYIN_WORLDNEWS_MIN_INTERVAL_SECONDS', 0, 0, 3600)
            return max(now + 5, row.last_grant_at + minimum)
    return now + 5


def provider_permit(engine, source, *, wait, check=None):
    if source in LANES:
        return permit(engine, source, wait=wait, check=check)
    return nullcontext(True)


def resource_snapshot(session):
    now = time()
    saved = {row.source: row for row in session.exec(select(AcquisitionResource))}
    rows = []
    sources = dict(LANES) | {source: row.lane for source, row in saved.items()}
    for source, lane in sources.items():
        row = saved.get(source) or AcquisitionResource(source=source, lane=lane)
        active = row.active_until > now
        waiting = row.waiting_until > now
        rows.append(dict(source=source, lane=lane, state='active' if active else 'waiting' if waiting else 'idle',
                         reason=row.reason if waiting else '', active_until=row.active_until,
                         last_grant_at=row.last_grant_at, last_release_at=row.last_release_at,
                         grants=row.grants, deferrals=row.deferrals))
    return rows

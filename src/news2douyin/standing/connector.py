"""Bounded delivery to the real application-scoped RunDesk Bot API.

No database transaction spans an HTTP call. Epochs fence configuration
receipts. Immutable observation IDs allow concurrent senders or lost replies.
"""
import time
from importlib.resources import files
from urllib.parse import quote

from sqlmodel import Session, select

from ..desk.models import WatchEvent
from ..desk.service import current_membership
from ..research.rundesk import RemoteError, RunDeskClient, register_application
from ..storage.articles import lock_news
from ..storage.models import utc_now_iso
from .models import StandingMission, StandingObservation


BATCH_SIZE = 12


def bot_path(mission_key):
    return '/applications/news2douyin/bots/' + quote(mission_key, safe='')


def invalidate(engine, mission_key, epoch, message):
    with Session(engine) as session:
        lock_news(session, 'watch:' + mission_key)
        row = session.get(StandingMission, mission_key)
        if row and row.epoch == epoch:
            row.remote_status, row.last_error, row.next_try = 'pending', message[:600], 0
            session.add(row)
            session.commit()


def _select_work(session):
    due = StandingMission.next_try <= time.time()
    row = session.exec(select(StandingMission).where(due, StandingMission.remote_status != 'synced')
                       .order_by(StandingMission.next_try, StandingMission.updated_at, StandingMission.key)
                       .limit(1)).first()
    if row:
        return row, None
    # Look up pending receipts in the current epoch. Obsolete rows remain inspectable without
    # cleanup scans on configuration changes or a replay on resume.
    pending = select(StandingObservation.id).where(
        StandingObservation.mission_key == StandingMission.key,
        StandingObservation.epoch == StandingMission.epoch,
        StandingObservation.status == 'pending').correlate(StandingMission).exists()
    row = session.exec(select(StandingMission).where(due, StandingMission.enabled.is_(True),
        StandingMission.remote_status == 'synced', pending)
        .order_by(StandingMission.delivered_at, StandingMission.key).limit(1)).first()
    if not row:
        return None, None
    # Recheck enrollment and membership under the lock used by focus writers.
    # This prevents a stale withdrawal from undoing a concurrent re-inclusion.
    watch_key = row.key
    session.rollback()
    lock_news(session, 'watch:' + watch_key)
    row = session.get(StandingMission, watch_key)
    if not row or not row.enabled or row.remote_status != 'synced' or row.next_try > time.time():
        return None, None
    batch = session.exec(select(StandingObservation).where(
        StandingObservation.mission_key == row.key, StandingObservation.epoch == row.epoch,
        StandingObservation.status == 'pending').order_by(
            StandingObservation.observed_at, StandingObservation.id).limit(BATCH_SIZE)).all()
    included = set(session.exec(select(WatchEvent.event).where(
        WatchEvent.watch == row.key, WatchEvent.event.in_([item.event_key for item in batch]),
        WatchEvent.choice != 'exclude', current_membership())))
    items = []
    for item in batch:
        if item.event_key in included:
            items.append(dict(id=item.id, kind='focus_event', title=item.title, summary=item.summary,
                              ref=item.ref, fingerprint=item.fingerprint, observedAt=item.observed_at))
        else:
            item.status = 'withdrawn'
            session.add(item)
    return row, items


def _register_missing(settings, client, original):
    with settings.setup_lock:
        config = settings.get()
        if any(config.get(k) != original.get(k) for k in ('rundesk_url', 'rundesk_token', 'installation_id')):
            raise ValueError('连接设置已更新，稍后用新设置重试')
        skill = files('news2douyin.research').joinpath('news-research.md').read_text(encoding='utf-8')
        register_application(client, config, skill)
        settings.write(config)


def _configure(settings, config, client, row):
    meta = client.request('GET', '/meta')
    if (not isinstance(meta, dict) or 'v1' not in (meta.get('apiVersions') or [])
            or not {'proactive-bots-v1', 'proactive-source-checks-v1'}.issubset(meta.get('capabilities') or [])):
        raise ValueError('持续研究需要支持定向核查的 RunDesk 0.77.0 或更新版本')
    path = bot_path(row.key)
    agenda = []
    if row.source:
        agenda.append(dict(question=row.question, dueAt=row.due_at,
                           watch=dict(source=row.source, condition=row.condition)))
    seed = dict(agenda=agenda, waitForEvidence=True)
    adopt = row.seed_epoch != row.registered_seed_epoch
    payload = dict(mission=row.question, enabled=row.enabled, epoch=row.epoch, seed=seed, adoptSeed=adopt)
    try:
        return client.request('PUT', path, payload)
    except RemoteError as exc:
        if exc.status != 404 or exc.code != 'application_not_found':
            raise
    # Only a missing application warrants registration. A normal scoped key
    # can configure its Bot directly without admin/configuration endpoints.
    _register_missing(settings, client, config)
    return client.request('PUT', path, payload)


def sync_once(engine, settings, *, client_factory=RunDeskClient):
    with Session(engine, expire_on_commit=False) as session:
        row, items = _select_work(session)
        if not row:
            return 0
        session.commit()
    if items == []:
        return 1
    try:
        config = settings.get()
        client = client_factory(config)
        view = (_configure(settings, config, client, row) if items is None else
                client.request('POST', bot_path(row.key) + '/observations',
                               dict(epoch=row.epoch, items=items)))
        if (not isinstance(view, dict) or view.get('epoch') != row.epoch
                or view.get('key') != row.key or view.get('appId') != 'news2douyin'
                or view.get('enabled') is not row.enabled):
            raise ValueError('RunDesk 回执不属于当前焦点或配置版本')
    except (ValueError, OSError) as exc:
        with Session(engine) as session:
            lock_news(session, 'watch:' + row.key)
            current = session.get(StandingMission, row.key)
            if current and current.epoch == row.epoch:
                current.attempts += 1
                current.next_try = time.time() + min(300, 2 ** min(current.attempts, 9))
                current.last_error = str(exc)[:600]
                if items is None or isinstance(exc, RemoteError) and exc.code in (
                        'bot_not_found', 'application_not_found', 'bot_conflict'):
                    current.remote_status = 'error'
                session.add(current)
                session.commit()
        return 1
    with Session(engine) as session:
        lock_news(session, 'watch:' + row.key)
        current = session.get(StandingMission, row.key)
        if not current or current.epoch != row.epoch:
            return 1
        current.attempts, current.next_try, current.last_error = 0, 0, ''
        if items is None:
            current.remote_status = 'synced'
            current.registered_seed_epoch = row.seed_epoch
        else:
            stamp = utc_now_iso()
            for item in items:
                observation = session.get(StandingObservation, item['id'])
                if observation and observation.status == 'pending':
                    observation.status, observation.delivered_at = 'sent', stamp
                    current.last_event_id = observation.event_key
                    current.last_event_title = observation.title
                    current.delivered_at = stamp
                    session.add(observation)
        session.add(current)
        session.commit()
    return 1

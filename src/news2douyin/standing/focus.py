"""Focus-owned mission configuration and the transactional evidence outbox."""
import hashlib
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from sqlalchemy import func
from sqlmodel import select

from ..desk.focus_lifecycle import require_active
from ..storage.articles import lock_news
from ..storage.models import Article, ArticleEventLink, ArticleVersion, Event, utc_now_iso
from ..storage.utils import dumps
from ..tasks.control import TaskConflict
from .models import StandingMission, StandingObservation


def get_mission(session, watch_key):
    row = session.get(StandingMission, watch_key)
    if row is None:
        return None
    fields = ('key', 'question', 'source', 'condition', 'due_at', 'enabled',
              'include_in_export_weekly', 'epoch', 'remote_status', 'last_error',
              'delivered_at', 'last_event_id', 'last_event_title', 'updated_at')
    return {name: getattr(row, name) for name in fields}


def _epoch_check(row, expected):
    if expected is not None and expected != (row.epoch if row else 0):
        raise TaskConflict('持续研究设置已更新，请刷新后再保存')


def _changed(session, row):
    from .actions import retire_epoch
    retire_epoch(session, row.key, row.epoch)
    row.epoch += 1
    row.remote_status, row.last_error = 'pending', ''
    row.attempts, row.next_try = 0, 0
    row.updated_at = utc_now_iso()


def _utc(value):
    try:
        instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if instant.utcoffset() is None:
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ValueError('首次核查时间必须包含时区') from None
    return instant.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _start_capture(session, row):
    # Both watermarks are a primary-key maximum, with no history replay.
    row.article_watermark = session.exec(select(func.max(ArticleVersion.id))).one() or 0
    row.link_watermark = session.exec(select(func.max(ArticleEventLink.id))).one() or 0


def configure(session, watch_key, *, question, source='', condition='', due_at='',
              include_in_export_weekly=False, enabled=True, expected_epoch=None):
    from .check import validate_watch
    if source or condition or due_at:
        if not all((source, condition, due_at)):
            raise ValueError('定时核查须同时填写官方来源、核查条件和首次核查时间')
        source, condition = validate_watch(source, condition)
        due_at = _utc(due_at)
    question = question.strip()
    if not 1 <= len(question) <= 1000:
        raise ValueError('长期问题应为 1 至 1000 字')
    settings = dict(question=question, source=source, condition=condition, due_at=due_at)
    lock_news(session, 'watch:' + watch_key)
    watch = require_active(session, watch_key)
    if enabled and not watch.enabled:
        raise ValueError('请先恢复焦点跟踪')
    row = session.get(StandingMission, watch_key)
    _epoch_check(row, expected_epoch)
    if row is None:
        row = StandingMission(key=watch_key, **settings)
        if enabled:
            _start_capture(session, row)
    else:
        changed = any(getattr(row, name) != value for name, value in settings.items())
        if changed or row.enabled != enabled:
            _changed(session, row)
            if enabled:
                _start_capture(session, row)
        if changed:
            row.seed_epoch = row.epoch
            for name, value in settings.items():
                setattr(row, name, value)
    row.enabled = enabled
    row.include_in_export_weekly = include_in_export_weekly
    session.add(row)
    session.commit()
    return get_mission(session, watch_key)


def pause_for_focus(session, key):
    """Called under the focus write lock as part of the lifecycle transaction."""
    row = session.get(StandingMission, key)
    if row and row.enabled:
        row.enabled = False
        _changed(session, row)
        session.add(row)


def set_enabled(session, watch_key, enabled, *, expected_epoch=None):
    lock_news(session, 'watch:' + watch_key)
    watch = require_active(session, watch_key)
    row = session.get(StandingMission, watch_key)
    if row is None:
        raise KeyError('此焦点尚未设置持续研究')
    _epoch_check(row, expected_epoch)
    if enabled and not watch.enabled:
        raise ValueError('请先恢复焦点跟踪')
    if row.enabled != enabled:
        _changed(session, row)
        if enabled:
            _start_capture(session, row)
        row.enabled = enabled
        session.add(row)
    session.commit()
    return get_mission(session, watch_key)


def _digest(parts):
    return hashlib.sha256(dumps(parts).encode('utf-8')).hexdigest()


def capture_radar_change(session, watch_key, event_key, *, initial_snapshot):
    from ..desk.models import WatchEvent
    from ..desk.service import current_membership
    mission = session.get(StandingMission, watch_key)
    if not mission or not mission.enabled:
        return
    if initial_snapshot:
        # A rebuild can create a first radar card for a pre-opt-in manual
        # link. Only newly linked or revised sources warrant delivery then.
        fresh_link = select(ArticleEventLink.id).where(ArticleEventLink.event_key == event_key,
                                                        ArticleEventLink.id > mission.link_watermark)
        fresh_revision = (select(ArticleVersion.id).join(ArticleEventLink,
            ArticleEventLink.article_key == ArticleVersion.article_key)
            .where(ArticleEventLink.event_key == event_key, ArticleVersion.id > mission.article_watermark))
        if not session.exec(select(fresh_link.exists() | fresh_revision.exists())).one():
            return
    if session.exec(select(WatchEvent.event).where(WatchEvent.watch == watch_key, WatchEvent.event == event_key,
            WatchEvent.choice != 'exclude', current_membership())).first():
        capture(session, watch_key, event_key)


def capture(session, watch_key, event_key):
    """Snapshot one already accepted event inside its ordinary writer transaction.

    Look up only its index entries and at most six latest article revisions.
    The raw article payload never enters an observation or the Bot inbox.
    """
    mission = session.get(StandingMission, watch_key)
    if not mission or not mission.enabled:
        return
    event = session.exec(select(func.substr(Event.event_title, 1, 600),
                                func.substr(Event.summary, 1, 1200))
                         .where(Event.event_key == event_key)).first()
    if not event:
        return
    latest = (select(func.max(ArticleVersion.id)).where(ArticleVersion.article_key == Article.article_key)
              .correlate(Article).scalar_subquery())
    stmt = (select(Article.article_key, func.substr(Article.url, 1, 1600),
                   ArticleVersion.revision, ArticleVersion.content_hash)
            .select_from(ArticleEventLink).join(Article, Article.article_key == ArticleEventLink.article_key)
            .outerjoin(ArticleVersion, ArticleVersion.id == latest)
            .where(ArticleEventLink.event_key == event_key)
            .order_by(ArticleVersion.id.desc().nullslast(), Article.article_key).limit(6))
    sources = [dict(article_key=key, url=url, revision=revision or 0, content_hash=digest or '')
               for key, url, revision, digest in session.exec(stmt)]
    title, summary = event
    content = _digest([title, summary, sorted({s['content_hash'] for s in sources})])
    identity = _digest([watch_key, mission.epoch, event_key, content,
                        [(s['article_key'], s['revision']) for s in sources]])
    # All publishers hold the focus write lock. Even if two processes' clocks
    # disagree, the newer revision must sort after its predecessor at RunDesk.
    when = datetime.now(timezone.utc)
    if mission.last_observed_at:
        floor = datetime.fromisoformat(mission.last_observed_at.replace('Z', '+00:00'))
        when = max(when, floor + timedelta(microseconds=1))
    stamp = when.isoformat(timespec='microseconds').replace('+00:00', 'Z')
    values = dict(id='focus-' + identity, mission_key=watch_key, epoch=mission.epoch,
                  event_key=event_key, title=title, summary=summary, fingerprint=content,
                  sources_json=dumps(sources), ref='/events/' + quote(event_key, safe=''),
                  observed_at=stamp, status='pending', delivered_at='')
    from sqlalchemy.dialects import postgresql, sqlite
    dialect = postgresql if session.get_bind().dialect.name == 'postgresql' else sqlite
    published = session.execute(dialect.insert(StandingObservation).values(**values)
        .on_conflict_do_update(index_elements=['id'], set_={'status': 'pending'},
                               where=StandingObservation.status == 'withdrawn')
        .returning(StandingObservation.id)).first()
    if published:
        mission.last_observed_at = stamp
        session.add(mission)

"""Build the persistent story index outside Web requests, from the SQL source indexes."""
from datetime import datetime, timedelta, timezone
import logging
import os
from threading import Event as StopEvent, Thread

from sqlalchemy import func, text, tuple_
from sqlmodel import Session, select

from ..events.service import timestamp
from ..intake.official_models import OfficialEvent
from ..selection.event_content import MAX_EVENT_PAGE
from ..storage.models import Event, EventMoment, EventState
from .checkpoints import WorldIndexCursor
from .events import _local_materials, _local_query, _official_materials, _stamp
from .index import index_rows, remove_rows
from .models import WorldProgress
from ..semantic.vector_inputs import official_first_days, record_missing

log = logging.getLogger(__name__)
STREAMS = ('local', 'official')
_LOCK_ID = 61230617


def enabled():
    return os.getenv('NEWS2DOUYIN_WORLD_INDEX_ENABLED', '1').strip().lower() not in ('0', 'false', 'off', 'no')


def coverage(session, worker=None):
    stored = {row.stream: row for row in session.exec(select(WorldIndexCursor))}
    rows = []
    for stream in STREAMS:
        c = stored.get(stream) or WorldIndexCursor(stream=stream)
        rows.append(dict(stream=stream, scanned=c.scanned, indexed=c.indexed, passes=c.passes,
                         live_scanned=c.live_scanned, live_indexed=c.live_indexed,
                         updated_at=c.updated_at, completed_at=c.completed_at))
    state = 'pending'
    if stored:
        state = 'scanned' if all(stream in stored and stored[stream].passes and not stored[stream].history_key
                                 for stream in STREAMS) else 'indexing'
    error = getattr(worker, 'error_type', '')
    if not enabled():
        state = 'disabled'
    elif error:
        state = 'error'
    return dict(state=state, error_type=error, streams=rows, updated_at=max(r['updated_at'] for r in rows),
                **{field: sum(r[field] for r in rows) for field in ('scanned', 'indexed', 'live_scanned', 'live_indexed')})


def _source_page(session, checkpoint, live, size, now):
    local = checkpoint.stream == 'local'
    key = Event.id if local else OfficialEvent.event_id
    seen = Event.last_seen_at if local else OfficialEvent.last_seen
    source_id = Event.event_key if local else OfficialEvent.event_id
    query = select(key, source_id, seen)
    if live:
        at = checkpoint.live_time or _stamp(now - timedelta(days=1))
        after = int(checkpoint.live_key or 0) if local else checkpoint.live_key
        query = query.where(seen < _stamp(now + timedelta(seconds=1)),
                            tuple_(seen, key) > (at, after)).order_by(seen, key)
    else:
        if checkpoint.history_key:
            before = int(checkpoint.history_key) if local else checkpoint.history_key
            query = query.where(key < before)
        query = query.order_by(key.desc())
    return session.exec(query.limit(size)).all()


def _sync_local(session, ids, now):
    parents = _local_query(select(Event.event_key, Event.last_seen_at,
        func.coalesce(EventState.title_override, Event.event_title)), '').where(Event.event_key.in_(ids))
    rows = session.exec(parents).all()
    eligible = [r[0] for r in rows]
    agenda = session.exec(select(EventMoment, Event.last_seen_at).join(Event, Event.event_key == EventMoment.event_key)
        .where(EventMoment.event_key.in_(eligible), EventMoment.reviewed.is_(True), EventMoment.deleted.is_(False),
               EventMoment.time_kind == 'occurred', EventMoment.certainty == 'exact')).all() if eligible else []
    cards = _local_materials(session, agenda, rows, _stamp(now + timedelta(seconds=1)))
    existing = session.exec(select(WorldProgress.key).where(WorldProgress.event_key.in_(ids))).all()
    active = {card['key'] for card in cards}
    remove_rows(session, set(existing) - active)
    index_rows(session, cards)
    ready = {card['event_key'] for card in cards}
    dates = dict(session.exec(select(Event.event_key, Event.first_seen_at).where(Event.event_key.in_(ids))).all())
    record_missing(session, 'local', dates, set(eligible) - ready)
    return len(ready)


def _sync_official(session, ids):
    rows = session.exec(select(OfficialEvent).where(OfficialEvent.event_id.in_(ids))).all()
    dates = official_first_days(session, {r.event_id: r.ingested_at for r in rows})
    eligible = [row for row in rows if (day := timestamp(row.event_date))
                and day.date().isoformat() == row.event_date and timestamp(row.last_seen)]
    cards = []
    for start in range(0, len(eligible), MAX_EVENT_PAGE):
        cards.extend(_official_materials(session, eligible[start:start + MAX_EVENT_PAGE]))
    index_rows(session, cards)
    found = {card['key'] for card in cards}
    remove_rows(session, [key for id_ in ids if (key := 'gdelt:' + id_) not in found])
    record_missing(session, 'official', dates, {k for k in dates if 'gdelt:' + k not in found})
    return len(found)


class WorldIndexWorker:
    def __init__(self, engine, *, batch_size=None):
        self.engine = engine
        self.batch_size = batch_size
        self.thread = None
        self.stop_event = StopEvent()
        self.error_type = ''

    def start(self):
        if not enabled() or self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = Thread(target=self._loop, name='world-story-index', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _page(self, stream, live, size, now):
        with Session(self.engine) as session:
            if self.engine.dialect.name == 'postgresql':
                if not session.execute(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': _LOCK_ID}).scalar():
                    return False
            else:
                session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            c = session.get(WorldIndexCursor, stream) or WorldIndexCursor(stream=stream)
            if not live and not c.history_key and c.completed_at:
                if now - datetime.fromisoformat(c.completed_at) < timedelta(hours=6):
                    return False
                c.scanned = c.indexed = 0
            page = _source_page(session, c, live, size, now)
            if live and not page:
                return False
            ids = [r[1] for r in page]
            count = (_sync_local(session, ids, now) if stream == 'local' else _sync_official(session, ids)) if ids else 0
            if live:
                c.live_time, c.live_key = page[-1][2], str(page[-1][0])
                c.live_scanned += len(page)
                c.live_indexed += count
            else:
                c.scanned += len(page)
                c.indexed += count
                c.history_key = str(page[-1][0]) if len(page) == size else ''
                if not c.history_key:
                    c.passes += 1
                    c.completed_at = now.isoformat()
            c.updated_at = now.isoformat()
            session.add(c)
            session.commit()
            return bool(page)

    def step(self, now=None):
        now = now or datetime.now(timezone.utc)
        size = self.batch_size or int(os.getenv('NEWS2DOUYIN_WORLD_INDEX_BATCH_SIZE', '32'))
        if not 1 <= size <= 200:
            raise ValueError('NEWS2DOUYIN_WORLD_INDEX_BATCH_SIZE must be between 1 and 200')
        more = False
        errors = []
        for live in (True, False):
            for stream in STREAMS:
                if self.stop_event.is_set():
                    return more
                try:
                    more |= self._page(stream, live, size, now)
                except Exception as exc:
                    errors.append(exc)
        if errors:
            raise errors[0]
        return more

    def _loop(self):
        delay = 2
        while not self.stop_event.wait(delay):
            try:
                delay = 1 if self.step() else 30
                self.error_type = ''
            except Exception as exc:
                if self.error_type != type(exc).__name__:
                    log.exception('World story index batch deferred')
                self.error_type = type(exc).__name__
                delay = 30

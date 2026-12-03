"""Publish a Beijing-day semantic map, preserving the previous snapshot until commit."""
from datetime import date, datetime, time, timedelta, timezone
from threading import Event, Thread
from time import monotonic
from uuid import uuid4
import json
import logging
import os

from sqlalchemy import case, delete, func, or_, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import Session, select

from ..digest.calendar import BEIJING
from .daily_models import SemanticMapBasis as Basis, SemanticMapCalendar as Calendar
from .daily_models import SemanticMapDay as Day, SemanticMapInput as Input, SemanticMapSnapshot as Snapshot
from .layout import LAYOUT_VERSION, build_layout
from .models import ActionVector, SemanticDayChange
from .vectors import active_profile, retry_day, source_coverage
from ..world_radar.index_worker import coverage as world_index_coverage

log = logging.getLogger(__name__)
LEASE_SECONDS = 300
AUTO_REFRESH_SECONDS = 600
STATES = ('pending', 'running', 'ready', 'failed', 'missing')
EMPTY_COVERAGE = dict.fromkeys(('total', *STATES), 0)


def enabled():
    return os.getenv('NEWS2DOUYIN_SEMANTIC_MAP_ENABLED', '1').strip().lower() not in ('0', 'no', 'false', 'off')


def _time():
    raw = os.getenv('NEWS2DOUYIN_SEMANTIC_MAP_TIME', '00:30').strip()
    try:
        return datetime.strptime(raw, '%H:%M').time()
    except ValueError:
        raise ValueError('NEWS2DOUYIN_SEMANTIC_MAP_TIME 应使用 HH:MM') from None


def _now(now=None):
    return now or datetime.now(timezone.utc)


def _date(raw):
    day = raw if type(raw) is date else date.fromisoformat(raw)
    if day.year < 1979:
        raise ValueError('日期须在 1979 年或之后')
    return day


def _days(start, end):
    return [(start + timedelta(days=i)).isoformat() for i in range((end-start).days + 1)]


def _insert(session, model, values, keys, changes=None):
    insert = pg_insert if session.get_bind().dialect.name == 'postgresql' else sqlite_insert
    stmt = insert(model).values(values)
    if changes is None:
        stmt = stmt.on_conflict_do_nothing(index_elements=keys)
    else:
        stmt = stmt.on_conflict_do_update(index_elements=keys, set_=changes)
    return session.execute(stmt)


def _request(session, days, priority):
    if not days:
        return
    _insert(session, Day, [dict(day=day, priority=priority) for day in days], ['day'])
    # Lock each requested row even during publication. An overlapping manual or midnight
    # close request needs one follow-up build with a fresh snapshot and cutoff.
    running = Day.state == 'building'
    session.execute(update(Day).where(Day.day.in_(days)).values(
        state=case((running, 'building'), else_='queued'), rerun=running, due_at=0, error='',
        attempts=case((running, Day.attempts), else_=0),
        priority=case((Day.priority > priority, Day.priority), else_=priority),
    ))


def request_days(session, start_day, end_day, *, now=None):
    start, end = _date(start_day), _date(end_day)
    if end < start or (end-start).days >= 365 or end > _now(now).astimezone(BEIJING).date():
        raise ValueError('请选择截至今天、最多 365 天的日期范围')
    if not enabled():
        raise ValueError('语义地图后台已停用')
    dates = _days(start, end)
    _request(session, dates, 100)
    background_start = (start - timedelta(days=6)).isoformat()
    failed_dates = session.exec(select(ActionVector.first_day).distinct().where(
        ActionVector.first_day.between(background_start, end.isoformat()), ActionVector.state == 'failed'
    )).all()
    for value in sorted(failed_dates):
        retry_day(session, value)
    return dict(start_day=start.isoformat(), end_day=end.isoformat(), requested=len(dates))


def latest_published_day(session):
    return session.exec(select(func.max(Day.day)).where(Day.revision > 0)).one()


def day_history(session, *, limit=30):
    rows = session.exec(select(Day.day, Day.state, Day.revision, Day.generated_at, Day.error)
                        .order_by(Day.day.desc()).limit(max(1, min(limit, 100)))).all()
    return [dict(row._mapping) for row in rows]


def _versions(session, dates):
    versions = dict(session.exec(select(SemanticDayChange.day, SemanticDayChange.revision)
                                 .where(SemanticDayChange.day.in_(dates))).all())
    return {day: versions.get(day, 0) for day in dates}


def read_day(session, day, *, now=None):
    key = _date(day).isoformat()
    joined = session.exec(select(Day, Snapshot).outerjoin(Snapshot, Day.day == Snapshot.day)
                          .where(Day.day == key).execution_options(populate_existing=True)).first()
    record, snap = joined if joined else (None, None)
    stamp = record or Day(day=key)
    discovery = source_coverage(session)
    stale = False
    if snap:
        consumed = dict(session.exec(select(Input.source_day, Input.revision).where(Input.day == key)).all())
        stale = (_versions(session, list(consumed)) != consumed or stamp.profile != active_profile(session)
                 or stamp.bootstrap_complete != discovery['bootstrap_complete']
                 or stamp.layout_version != LAYOUT_VERSION or stamp.state in ('queued', 'building', 'failed'))
    return dict(day=key, state=stamp.state if record else 'absent', revision=stamp.revision,
                generated_at=stamp.generated_at, cutoff_at=stamp.cutoff_at,
                profile=stamp.profile, stale=stale, error=stamp.error, source_coverage=discovery,
                world_index_coverage=world_index_coverage(session),
                enabled=enabled(), schedule_time=_time().strftime('%H:%M'),
                coverage={**EMPTY_COVERAGE, **json.loads(stamp.coverage_json)},
                background_coverage={**EMPTY_COVERAGE, **json.loads(stamp.background_json)},
                layout=json.loads(snap.layout_json) if snap else {})


def _calendar(session, now):
    local = now.astimezone(BEIJING)
    due_day = local.date() - timedelta(days=1 if local.time() >= _time() else 2)
    due = due_day.isoformat()
    cursor = session.get(Calendar, 'daily')
    first = date.fromisoformat(cursor.last_day) + timedelta(days=1) if cursor else due_day
    if first <= due_day:
        last = min(due_day, first + timedelta(days=30))
        _request(session, _days(first, last), 50)
        _insert(session, Calendar, dict(key='daily', last_day=last.isoformat()), ['key'], dict(last_day=last.isoformat()))
    # Historical imports can introduce an older observation day after the scheduled run.
    missing = session.exec(select(SemanticDayChange.day).outerjoin(Day, Day.day == SemanticDayChange.day)
                           .where(SemanticDayChange.day <= due, Day.day.is_(None))
                           .order_by(SemanticDayChange.day.desc()).limit(32)).all()
    _request(session, list(missing), 10)


def _schedule_changes(session, now):
    profile = active_profile(session)
    has_basis = session.get(Basis, (profile, LAYOUT_VERSION)) is not None if profile else False
    changed_days = (select(Input.day).outerjoin(SemanticDayChange, Input.source_day == SemanticDayChange.day)
                    .where(Input.revision != func.coalesce(SemanticDayChange.revision, 0)))
    discovered = source_coverage(session)['bootstrap_complete']
    session.execute(update(Day).where(Day.state.in_(['partial', 'ready', 'empty']), or_(
        Day.day.in_(changed_days), Day.profile != profile, Day.layout_version != LAYOUT_VERSION,
        Day.stable_basis != has_basis, Day.bootstrap_complete != discovered
    )).values(state='queued', priority=5, due_at=Day.next_refresh_at))


def _claim(engine, now):
    with Session(engine) as session:
        if engine.dialect.name == 'postgresql':
            if not session.execute(text('SELECT pg_try_advisory_xact_lock(64319228)')).scalar():
                return None
        else:
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        _calendar(session, now)
        _schedule_changes(session, now)
        reclaim = (Day.state == 'building') & (Day.lease_until < now.timestamp())
        pending = Day.state.in_(['queued', 'failed']) & (Day.due_at <= now.timestamp()) & (Day.attempts < 5)
        row = session.exec(select(Day).where(pending | reclaim)
                           .order_by(Day.priority.desc(), Day.due_at, Day.day.desc()).limit(1)
                           .with_for_update()).first()
        if not row:
            session.commit()
            return None
        day, token = row.day, uuid4().hex
        row.state, row.lease, row.lease_until = 'building', token, now.timestamp() + LEASE_SECONDS
        row.rerun = False
        row.attempts += 1
        session.add(row)
        session.commit()
        return day, token


def _inputs(session, days, profile):
    state = case(((ActionVector.state == 'ready') & (ActionVector.profile != profile), 'pending'),
                 else_=ActionVector.state)
    rows = session.exec(select(ActionVector.first_day, state, func.count()).where(ActionVector.first_day.in_(days))
                        .group_by(ActionVector.first_day, state)).all()
    daily, overall = EMPTY_COVERAGE.copy(), EMPTY_COVERAGE.copy()
    for day, value, count in rows:
        overall[value] += count
        overall['total'] += count
        if day == days[-1]:
            daily[value] += count
            daily['total'] += count
    return daily, overall


def _layout(engine, day, now, checkpoint):
    selected = _date(day)
    dates = _days(selected-timedelta(days=6), selected)
    with Session(engine) as session:
        if engine.dialect.name == 'postgresql':
            session.connection(execution_options={'isolation_level':'REPEATABLE READ'})
        else:
            session.connection().exec_driver_sql('BEGIN')
        versions = _versions(session, dates)
        profile = active_profile(session)
        saved = session.get(Basis, (profile, LAYOUT_VERSION)) if profile else None
        basis = json.loads(saved.basis_json) if saved else None
        daily, total = _inputs(session, dates, profile)
        discovered = source_coverage(session)['bootstrap_complete']
        # Stable hash samples make the layout independent of cursor order. Avoid sorting
        # millions of full vectors or fetching evidence text just to plot the coordinates.
        query = (select(ActionVector.action_id, ActionVector.first_day.label('day'),
                        ActionVector.embedding.label('vector'), ActionVector.title, ActionVector.progress_key,
                        ActionVector.story_id, ActionVector.country, ActionVector.occurred_on, ActionVector.category)
                 .where(ActionVector.first_day.in_(dates), ActionVector.state == 'ready', ActionVector.profile == profile)
                 .execution_options(yield_per=256))

        def stream():
            try:
                yield from session.execute(query).mappings()
            finally:
                session.close()  # Release the consistent read before fitting/clustering the spooled vectors.

        data = build_layout(stream(), day=day, profile=profile, basis=basis, checkpoint=checkpoint)
    fitted = data.pop('_basis', None)
    # Historical views are rebuilt from evidence available at build time.
    cutoff = min(now, datetime.combine(selected+timedelta(days=1), time.min, BEIJING))
    return dict(layout=data, coverage=daily, background=total, profile=profile, versions=versions,
                had_basis=basis is not None, discovered=discovered, fitted=fitted, cutoff=cutoff.astimezone(timezone.utc).isoformat())


def _publish(engine, day, token, built, now):
    with Session(engine) as session:
        if engine.dialect.name == 'sqlite':
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')
        row = session.exec(select(Day).where(Day.day == day, Day.lease == token).with_for_update()).first()
        if row is None:
            return
        use_fit = built['fitted'] is not None
        if use_fit:
            added = _insert(session, Basis, dict(profile=built['profile'], version=LAYOUT_VERSION,
                                                 basis_json=json.dumps(built['fitted'])), ['profile', 'version'])
            if not added.rowcount:  # A concurrent build established a different coordinate system.
                row.state, row.lease, row.due_at, row.attempts = 'queued', '', 0, 0
                session.add(row)
                session.commit()
                return
        snapshot = json.dumps(built['layout'], ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        _insert(session, Snapshot, dict(day=day, layout_json=snapshot), ['day'], dict(layout_json=snapshot))
        session.execute(delete(Input).where(Input.day == day))
        session.add_all(Input(day=day, source_day=source, revision=revision)
                        for source, revision in built['versions'].items())
        overall = built['background']
        row.bootstrap_complete = built['discovered']
        row.state = 'partial'
        if row.bootstrap_complete and overall['total'] == overall['ready']:
            row.state = 'ready' if overall['total'] else 'empty'
        if row.rerun:
            row.state, row.rerun, row.due_at = 'queued', False, 0
        else:
            row.priority = 10
        row.next_refresh_at = now.timestamp() + AUTO_REFRESH_SECONDS
        row.profile, row.layout_version = built['profile'], LAYOUT_VERSION
        row.revision += 1
        row.attempts, row.error, row.lease, row.lease_until = 0, '', '', 0
        row.stable_basis = built['had_basis'] or use_fit
        row.generated_at, row.cutoff_at = now.isoformat(), built['cutoff']
        row.background_json, row.coverage_json = json.dumps(overall), json.dumps(built['coverage'])
        session.add(row)
        session.commit()


class SemanticMapWorker:
    def __init__(self, engine):
        self.engine = engine
        self._stop = Event()
        self._wake = Event()
        self.thread = None

    def step(self, now=None):
        if not enabled():
            return False
        start = _now(now)
        job = _claim(self.engine, start)
        if not job:
            return False
        day, token = job
        tick = monotonic()
        def checkpoint():
            nonlocal tick
            if self._stop.is_set():
                raise InterruptedError()
            if monotonic() - tick < 20:
                return
            with self.engine.begin() as con:
                alive = con.execute(update(Day).where(Day.day == day, Day.lease == token)
                                    .values(lease_until=_now().timestamp()+LEASE_SECONDS)).rowcount
            if not alive:
                raise InterruptedError()
            tick = monotonic()
        try:
            result = _layout(self.engine, day, start, checkpoint)
            _publish(self.engine, day, token, result, _now(now))
        except Exception as exc:
            with Session(self.engine) as session:
                row = session.exec(select(Day).where(Day.day == day, Day.lease == token).with_for_update()).first()
                if row:
                    row.state = 'queued' if isinstance(exc, InterruptedError) else 'failed'
                    row.error = '' if isinstance(exc, InterruptedError) else type(exc).__name__
                    row.due_at = start.timestamp() + min(600, 10 * 2 ** min(5, row.attempts))
                    if isinstance(exc, InterruptedError):
                        row.attempts, row.due_at = 0, 0
                    row.lease = ''
                    session.add(row)
                session.commit()
            if not isinstance(exc, InterruptedError):
                log.exception('Semantic daily map generation failed for %s', day)
        return True

    def wake(self):
        self._wake.set()

    def start(self):
        if enabled() and not (self.thread and self.thread.is_alive()):
            self._stop.clear()
            self.thread = Thread(target=self._loop, name='semantic-daily-map', daemon=True)
            self.thread.start()

    def stop(self):
        self._stop.set()
        self.wake()
        if self.thread:
            self.thread.join(timeout=5)

    def _loop(self):
        while not self._stop.is_set():
            try:
                wait = 1 if self.step() else 30
            except Exception:
                log.exception('Semantic daily map scheduler failed')
                wait = 30
            self._wake.wait(wait)
            self._wake.clear()

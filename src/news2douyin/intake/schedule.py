"""Live-first acquisition with a durable, compressed ledger of unverified slots."""
from datetime import datetime, timedelta
from sqlmodel import select

from .models import IntakeCoverage, IntakeGap

_FORMAT = '%Y%m%d%H%M%S'
_SLOT = timedelta(minutes=15)
RECENT_TURNS = 3


def shift(stamp, slots):
    return (datetime.strptime(stamp, _FORMAT) + slots * _SLOT).strftime(_FORMAT)


def _slots(first, last):
    if not first or not last or first > last:
        return 0
    return 1 + (datetime.strptime(last, _FORMAT) - datetime.strptime(first, _FORMAT)) // _SLOT


def _new_range(coverage, state, latest):
    if coverage and coverage.accounted_through:
        first = shift(coverage.accounted_through, 1)
    else:
        first = state.next_batch or (shift(state.last_complete, 1) if state.last_complete else latest)
    return (first, latest) if first and first <= latest else None


def choose(s, state, latest, now):
    """Plan without writes before taking the lease-guarded batch and feed locks."""
    coverage = s.get(IntakeCoverage, state.key)
    fresh = _new_range(coverage, state, latest)
    # Honor an operator's explicit starting slot once on a fresh installation.
    if fresh and not coverage and state.next_batch and not (state.last_complete or state.last_error):
        return fresh[0]
    oldest = bool(coverage and coverage.recent_turns >= RECENT_TURNS)
    if fresh and not oldest:
        return fresh[1]
    column = IntakeGap.first_stamp if oldest else IntakeGap.last_stamp
    q = select(column).where(IntakeGap.feed == state.key, IntakeGap.retry_at <= now)
    due = s.exec(q.order_by(IntakeGap.first_stamp if oldest else IntakeGap.first_stamp.desc()).limit(1)).first()
    if due:
        return due
    return fresh[0 if oldest else 1] if fresh else None


def observe(s, state, latest):
    coverage = s.get(IntakeCoverage, state.key)
    fresh = _new_range(coverage, state, latest)
    if coverage is None:
        coverage = IntakeCoverage(feed=state.key, first_stamp=fresh[0] if fresh else state.next_batch or latest,
                                  latest_archived=state.last_complete, accounted_through=state.last_complete)
    if fresh:
        first, last = fresh
        s.add(IntakeGap(feed=state.key, first_stamp=first, last_stamp=last))
        coverage.accounted_through = last
        coverage.gap_slots += _slots(first, last)
        if not state.next_batch:
            state.next_batch = first
    s.add(coverage)
    return coverage


def settle(s, state, stamp, *, retry_at=0):
    coverage = s.get(IntakeCoverage, state.key)
    row = s.exec(select(IntakeGap).where(IntakeGap.feed == state.key, IntakeGap.first_stamp <= stamp)
                 .order_by(IntakeGap.first_stamp.desc()).limit(1)).first()
    if not row or row.last_stamp < stamp:
        raise ValueError('目标批次不在当前待核范围')
    # Reuse the leftmost row to preserve its primary key when splitting.
    first, last, attempts = row.first_stamp, row.last_stamp, row.attempts
    if first < stamp:
        row.last_stamp = shift(stamp, -1)
        s.add(row)
        point = IntakeGap(feed=state.key, first_stamp=stamp, last_stamp=stamp)
    else:
        point = row
    if last > stamp:
        s.add(IntakeGap(feed=state.key, first_stamp=shift(stamp, 1), last_stamp=last))
    if retry_at:
        point.last_stamp = stamp
        point.attempts = attempts + 1
        point.retry_at = retry_at
        s.add(point)
    else:
        if point is row:
            s.delete(row)
        coverage.gap_slots -= 1
        coverage.latest_archived = max(stamp, coverage.latest_archived)
    coverage.recent_turns = (coverage.recent_turns + 1) % (RECENT_TURNS + 1)
    s.add(coverage)
    s.flush()
    gap = s.exec(select(IntakeGap.first_stamp).where(IntakeGap.feed == state.key)
                 .order_by(IntakeGap.first_stamp).limit(1)).first()
    state.next_batch = gap or shift(coverage.accounted_through, 1)
    if gap != coverage.first_stamp:
        state.last_complete = shift(gap, -1) if gap else coverage.accounted_through
    s.add(state)


def coverage_snapshot(session, feedstates):
    states = list(feedstates)
    stored = {r.feed: r for r in session.exec(select(IntakeCoverage))}
    result = {}
    for state in states:
        coverage = stored.get(state.key)
        slots = coverage.gap_slots if coverage else _slots(state.next_batch, state.latest_available)
        retry = session.exec(select(IntakeGap.retry_at).where(IntakeGap.feed == state.key, IntakeGap.retry_at > 0)
                             .order_by(IntakeGap.retry_at).limit(1)).first() if coverage and slots else None
        result[state.key] = dict(latest_archived=coverage.latest_archived if coverage else state.last_complete,
                                 contiguous_through=state.last_complete, gap_slots=slots,
                                 oldest_gap=state.next_batch if slots else '', next_gap_retry=retry,
                                 coverage_tracked=coverage is not None)
    return result

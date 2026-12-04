"""Reevaluate late source material on a focus-owned schedule."""

from datetime import datetime, timedelta, timezone
import json

from sqlalchemy import delete, tuple_
from sqlmodel import Session, select

from ..dedup.normalize import canonicalize_url
from ..digest.calendar import BEIJING
from ..digest.candidate_pool import Candidate
from ..digest.sources import _report
from ..intake.official_models import OfficialEvent, OfficialMention
from ..selection.source_models import FocusPreviewUpdate, SourcePreview
from ..storage.articles import lock_news
from . import focus_leads, focus_monitor
from .leases import acquire
from .models import DeskMeta
from .official_indexes import URL_PREFIX, ensure_preview_indexes, url_prefix

LEASE = 'focus-leads/previews'
BACKFILL = 'focus_preview_backfill_v1'
LOOKBACK = timedelta(days=30)
BATCH = 32
EVENTS_PER_URL = 16


def _live(session):
    q = FocusPreviewUpdate
    return list(session.exec(select(q.key, q.generation).order_by(q.queued_at, q.key).limit(BATCH)))


def _backfill(session, instant):
    row = session.get(DeskMeta, BACKFILL)
    state = json.loads(row.value) if row else dict(
        after=[focus_leads._timestamp(instant - LOOKBACK), ''],
        until=focus_leads._timestamp(instant),
    )
    if state.get('done'):
        return [], None
    p = SourcePreview
    query = select(p.fetched_at, p.key).where(
        tuple_(p.fetched_at, p.key) > tuple_(*state['after']), p.fetched_at <= state['until']
    ).order_by(p.fetched_at, p.key).limit(BATCH)
    rows = list(session.exec(query))
    if rows:
        state['after'] = list(rows[-1])
    state['done'] = len(rows) < BATCH
    return [key for _, key in rows], state


def _events(session, preview, report):
    # An index prefix narrows lookup. Full URL equality is required for evidence.
    urls = {report.url, canonicalize_url(report.url)}
    final = canonicalize_url(preview.final_url)
    if final and final == canonicalize_url(report.url):
        urls.add(preview.final_url)
    urls.discard('')
    prefixes = sorted({url[:URL_PREFIX] for url in urls})
    event = OfficialEvent
    mention = OfficialMention
    columns = (event.event_id, event.last_seen, event.actor1_name, event.actor2_name)
    direct = select(*columns).where(url_prefix(event.source_url).in_(prefixes), event.source_url.in_(urls))
    cited = select(*columns).join(mention, mention.event_id == event.event_id).where(
        url_prefix(mention.doc_identifier).in_(prefixes), mention.doc_identifier.in_(urls))
    found = {}
    for query in (direct.order_by(event.last_seen.desc(), event.event_id),
                  cited.order_by(mention.last_seen.desc(), mention.key)):
        for row in session.exec(query.limit(EVENTS_PER_URL)):
            found[row[0]] = row
    return sorted(found.values(), key=lambda row: (row[1], row[0]), reverse=True)


def _leads(session, keys, matcher, stop_event, metrics):
    leads = {}
    previews = {row.key: row for row in session.exec(
        select(SourcePreview).where(SourcePreview.key.in_(keys)))}
    for key in keys:
        preview = previews.get(key)
        if preview is None:
            metrics.counts['missing_preview'] += 1
            continue
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError
        report = _report(preview.title, preview.source_url, preview.excerpt)
        if not report:
            metrics.counts['unreadable_preview'] += 1
            continue
        events = _events(session, preview, report)
        if not events:
            metrics.counts['unlinked_preview'] += 1
        else:
            metrics.counts['linked_preview'] += 1
            metrics.counts['event_links'] += len(events)
        for event_id, observed, actor1, actor2 in events:
            candidate = Candidate(key='gdelt:' + event_id, title=report.title, excerpt=report.excerpt,
                observed_at=observed, source_url=report.url, source_kind='gdelt',
                actors=tuple(actor for actor in (actor1, actor2) if actor), language=preview.language)
            for lead in focus_leads._recalled(matcher, candidate, metrics):
                leads.setdefault(lead.key, lead)
    return leads


def step(engine, *, now=None, stop_event=None, phase=None):
    """Match one bounded live batch and one bounded upgrade-backfill batch."""
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        raise ValueError('focus preview scan needs an aware cutoff')
    instant = instant.astimezone(timezone.utc)
    judge_day = instant.astimezone(BEIJING).date().isoformat()
    with Session(engine) as session:
        scopes = list(focus_leads._scopes(session))
        marker = session.get(DeskMeta, BACKFILL)
        if not scopes:
            if phase:
                phase('no_active_focus')
            return False
        if marker and json.loads(marker.value).get('done'):
            queued = session.exec(select(FocusPreviewUpdate.key).limit(1)).first()
            if queued is None:
                if phase:
                    phase('queue_empty')
                return False

    # PostgreSQL builds indexes concurrently. Do this before the worker lease
    # because the first build on an upgraded database can take several minutes.
    if not getattr(engine, '_n2d_focus_preview_indexes', False):
        if phase:
            phase('build_indexes')
        ensure_preview_indexes(engine)
        engine._n2d_focus_preview_indexes = True
    if phase:
        phase('lease')
    with acquire(engine, LEASE) as lease:
        if lease is None:
            if phase:
                phase('lease_busy')
            return False
        if phase:
            phase('link_reports')
        metrics = focus_monitor.Batch()
        with Session(engine) as session:
            live = _live(session)
            replay, state = _backfill(session, instant)
            keys = list(dict.fromkeys([key for key, _ in live] + replay))
            metrics.counts.update(live=len(live), backfill=len(replay), previews=len(keys))
            try:
                leads = _leads(session, keys, focus_leads._Matcher(scopes), stop_event, metrics) if keys else {}
            except InterruptedError:
                return False
        if not live and state is None:
            return False
        if stop_event is not None and stop_event.is_set():
            return False

        if phase:
            phase('save')
        lease.touch()
        batch = {}
        for lead in leads.values():
            batch[lead.key] = lead
            if len(batch) >= focus_leads.WRITE_BATCH:
                lease.touch()
                focus_leads._store(engine, lease, batch, judge_day, metrics)
        focus_leads._store(engine, lease, batch, judge_day, metrics)
        with Session(engine) as session:
            lock_news(session, 'lease/' + lease.key, 'source-preview-queue')
            lease.confirm(session)
            if live:
                # A newer preview may have replaced the one seen by this step.
                session.exec(delete(FocusPreviewUpdate).where(
                    tuple_(FocusPreviewUpdate.key, FocusPreviewUpdate.generation).in_(live)
                ).execution_options(synchronize_session=False))
            if state is not None:
                session.merge(DeskMeta(key=BACKFILL, value=json.dumps(state)))
            metrics.save(session, focus_monitor.PREVIEW, scopes, instant)
            session.commit()
        return True

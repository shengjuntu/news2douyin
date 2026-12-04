"""Read-only status for each step between source acquisition and a focus."""

import json
import re

from fastapi import Depends
from fastapi.responses import JSONResponse
from sqlmodel import select

from ..candidates.models import SourceReport
from ..desk import focus_leads, focus_monitor, focus_previews, service
from ..desk.focus_models import FocusLead, FocusLeadAdmission
from ..desk.models import RadarEntry, WatchEvent
from ..intake.feeds import FEEDS
from ..intake.fetch_diagnostics import IntakeFetchDiagnostic
from ..intake.schedule import coverage_snapshot
from ..intake.models import FeedState
from ..intake.official_models import OfficialEvent
from ..intake.projection import IntakeProjectionCounter
from ..selection.source_models import FocusPreviewUpdate, SourcePreviewJob
from .tasks import task_call

NO_CACHE = {'Cache-Control': 'private, no-store'}


def _feeds(session):
    states = {row.key: row for row in session.exec(select(FeedState).where(FeedState.key.in_(FEEDS)))}
    coverage = coverage_snapshot(session, states.values())
    diagnostics = {row.feed: json.loads(row.detail_json) for row in session.exec(
        select(IntakeFetchDiagnostic).where(IntakeFetchDiagnostic.feed.in_(FEEDS)))}
    counters = {row.key: (json.loads(row.last_chunk_json), row.updated) for row in session.exec(
        select(IntakeProjectionCounter).where(IntakeProjectionCounter.key.in_(FEEDS)))}
    result = []
    for feed, spec in FEEDS.items():
        state = states.get(feed)
        attempt = diagnostics.get(feed, {})
        chunk, updated = counters.get(feed, ({}, ''))
        result.append(dict(feed=feed, label=spec['label'],
            enabled=state.enabled if state else None,
            offered=state.latest_available if state else '', archived=coverage[feed]['latest_archived'] if state else '',
            contiguous_through=state.last_complete if state else '', gap_slots=coverage[feed]['gap_slots'] if state else None,
            fetch={key: attempt.get(key) for key in ('status', 'phase', 'http_status', 'error_kind', 'attempted_at')},
            projection=dict(stamp=chunk.get('stamp', ''), at=chunk.get('at') or updated,
                latest_processed_stamp=chunk.get('latest_processed_stamp', ''),
                latest_completed_stamp=chunk.get('latest_completed_stamp', ''), priority=chunk.get('priority', ''))))
    return result


def _source_preview(session, worker):
    job = SourcePreviewJob
    ready = session.exec(select(job.updated_at).where(job.state == 'ready')
                         .order_by(job.updated_at.desc()).limit(1)).first()
    recent_errors = [session.exec(select(job.state, job.updated_at, job.error_kind, job.error)
        .where(job.state == state).order_by(job.updated_at.desc()).limit(1)).first()
        for state in ('failed', 'unavailable')]
    latest = max((row for row in recent_errors if row is not None), key=lambda row: row[1], default=None)
    failure = None
    if latest:
        state, at, kind, message = latest
        status = re.search(r'HTTP\s+(\d{3})\b', message) if kind == 'http_error' else None
        failure = dict(state=state, at=at, kind=kind, http_status=int(status[1]) if status else None)
    return dict(enabled=worker.enabled, running=worker.running, state=worker.state,
                last_ready_at=ready, discovery=dict(worker.last_discovery), latest_failure=failure)


def _batch(session, key, watch, pulse):
    saved = focus_monitor.read_meta(session, key)
    result = {key: value for key, value in saved.items() if key != 'focus'}
    scope = saved.get('focus', {}).get(watch.key)
    result['focus'] = scope if scope and scope['version'] == watch.version else None
    result['worker'] = pulse.snapshot()
    return result


def _latest(session, column, *conditions):
    return session.exec(select(column).where(*conditions).order_by(column.desc()).limit(1)).first() or ''


def snapshot(session, watch, state):
    workers = state.desk
    scan = _batch(session, focus_monitor.SCAN, watch, workers.focus_scan_pulse)
    scan['through'] = focus_monitor.read_meta(session, focus_leads.CURSOR).get('through', '')
    preview = _batch(session, focus_monitor.PREVIEW, watch, workers.focus_preview_pulse)
    marker = focus_monitor.read_meta(session, focus_previews.BACKFILL)
    preview['indexes_ready_in_process'] = getattr(workers.engine, '_n2d_focus_preview_indexes', False)
    preview['backfill'] = dict(state=('done' if marker.get('done') else 'running') if marker else 'not_started',
                               through=marker.get('after', [''])[0], until=marker.get('until', ''))
    preview['queue_oldest_at'] = session.exec(select(FocusPreviewUpdate.queued_at)
        .order_by(FocusPreviewUpdate.queued_at, FocusPreviewUpdate.key).limit(1)).first()

    latest_event = session.exec(select(RadarEntry.seen).join(WatchEvent, WatchEvent.event == RadarEntry.key)
        .where(WatchEvent.watch == watch.key, WatchEvent.choice != 'exclude', service.current_membership())
        .order_by(RadarEntry.seen.desc()).limit(1)).first()
    latest_lead = _latest(session, FocusLead.observed_at, FocusLead.watch == watch.key,
                          FocusLead.scope_version == watch.version, FocusLead.decision != 'exclude')
    a = FocusLeadAdmission
    latest = session.exec(select(a.state, a.reason, a.updated, a.event).where(
        a.watch == watch.key, a.scope_version == watch.version).order_by(a.updated.desc(), a.lead.desc()).limit(1)).first()
    last_event = session.exec(select(a.updated, a.event).where(a.watch == watch.key,
        a.scope_version == watch.version, a.state == 'admitted').order_by(a.updated.desc(), a.lead.desc()).limit(1)).first()
    recent = session.exec(select(a.state).where(a.watch == watch.key, a.scope_version == watch.version)
                          .order_by(a.updated.desc(), a.lead.desc()).limit(100)).all()
    from collections import Counter
    admission = dict(sample_size=len(recent), sample_counts=dict(Counter(recent)), worker=workers.focus_admission_pulse.snapshot(),
        latest=dict(latest._mapping) if latest else {}, last_admitted_at=last_event[0] if last_event else '',
        last_event=last_event[1] if last_event else '')
    return dict(admission=admission, focus=dict(key=watch.key, enabled=watch.enabled, version=watch.version,
                           latest_lead=latest_lead, latest_event=latest_event),
                scan=scan, preview=preview, source_preview=_source_preview(session, state.source_content),
                intake=dict(receiving=state.intake.running, projecting=state.intake_projection.running,
                    projection_error=state.intake_projection.last_error,
                    feeds=_feeds(session), latest_official=_latest(session, OfficialEvent.last_seen),
                    latest_collected=_latest(session, SourceReport.observed_at),
                    latest_radar=_latest(session, RadarEntry.seen)))


def register(app, db, render):
    @app.get('/api/focus/{key}/updates')
    def data(key: str, session=Depends(db)):
        watch = task_call(service.get_watch, session, key)
        return JSONResponse(snapshot(session, watch, app.state), headers=NO_CACHE)

    @app.get('/focus/{key}/updates')
    def page(key: str, session=Depends(db)):
        watch = task_call(service.get_watch, session, key)
        response = render('focus_updates.html', active='focus', watch=watch,
                          update=snapshot(session, watch, app.state))
        response.headers.update(NO_CACHE)
        return response

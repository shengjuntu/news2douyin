"""Editable focus rules, a read-only recall trial and opt-in historical replay."""
from datetime import datetime, timedelta, timezone
import json
import re
from types import SimpleNamespace

from sqlalchemy import tuple_
from sqlmodel import Session, select

from ..digest.candidate_pool import Candidate
from ..storage.articles import lock_news
from ..storage.models import utc_now_iso
from ..tasks.control import TaskConflict
from . import intent, rules
from .focus_lifecycle import require_active, visible_watch
from .focus_models import FocusBackfill, FocusDefinition, FocusFilterPolicy, FocusLead, FocusLeadReplay
from .models import Watch

PREVIEW_LIMIT = 500
REPLAY_BATCH = 48


def legacy_spec(w):
    names = [value.strip() for value in re.split(r'[,，;；、\n]+', w.scope) if value.strip()]
    entities = []
    for name in names[:24]:
        kind, aliases = intent._ANCHORS.get(intent._canonical(name), ('person' if w.kind == '人物' else 'unknown', []))
        entities.append(dict(name=name[:160], type=kind,
                             aliases=list(dict.fromkeys([*aliases, *rules.ALIASES.get(name.casefold(), [])]))[:16]))
    return intent.validate_spec(dict(name=w.name, kind=w.kind, admission='graph', entities=entities,
        keywords=[term[:160] for term in rules.terms(w.dimensions)][:48],
        exclude=[term[:400] for term in rules.terms(w.exclude)][:12],
        questions=[w.question[:400]] if w.question else []), w.question or w.scope)


def editor(s, key):
    w = require_active(s, key)
    saved = s.get(FocusDefinition, key)
    warning = ''
    try:
        spec = intent.saved_spec(saved) if saved else legacy_spec(w)
    except ValueError:
        if not saved:
            raise
        spec = legacy_spec(w)
        warning = '已保存的过滤图格式无效，已用现有关注词恢复草稿。'
    spec.admission = 'graph'
    return dict(spec=spec.model_dump(), version=w.version, saved=bool(saved), warning=warning)


def remember_policy(s, w, previous, had_definition):
    policy = s.get(FocusFilterPolicy, w.key)
    at = utc_now_iso()
    if policy is None:
        policy = FocusFilterPolicy(watch=w.key, version=previous, baseline_version=previous,
                                   legacy_until='' if had_definition else at, effective_at=at)
    elif policy.version != previous:
        policy.baseline_version = previous
        policy.legacy_until = '' if had_definition else at
    policy.version, policy.effective_at = w.version, at
    s.add(policy)
    for table in (FocusBackfill, FocusLeadReplay):
        job = s.get(table, w.key)
        if job and job.status in ('pending', 'running', 'paused', 'failed'):
            job.status, job.updated = 'superseded', at
            s.add(job)


def _route(spec, lead):
    card = SimpleNamespace(headings=rules.norm(lead.title), material=rules.norm(lead.excerpt), sources='[]')
    return intent.recall(spec, card)


def _utc(moment):
    return moment.isoformat(timespec='seconds').replace('+00:00', 'Z')


def preview(s, key, version, raw, description='', *, now=None):
    w = require_active(s, key)
    if w.version != version:
        raise TaskConflict('焦点已更新，请刷新后再试算')
    spec = intent.validate_spec(raw, description)
    end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    low, high = _utc(end - timedelta(hours=24)), _utc(end)
    lead = FocusLead
    # Rank keys only, then fetch at most one preview page of text. This also
    # handles a trial immediately after a forward-only version change.
    latest = (select(lead.key).where(lead.watch == key, lead.observed_at >= low, lead.observed_at <= high)
              .order_by(lead.observed_at.desc(), lead.key.desc()).limit(PREVIEW_LIMIT + 1))
    rows = s.exec(select(lead.title, lead.excerpt, lead.key, lead.url)
        .where(lead.key.in_(latest)).order_by(lead.observed_at.desc(), lead.key.desc())).all()
    matches = []
    for lead in rows[:PREVIEW_LIMIT]:
        route = _route(spec, lead)
        if route:
            matches.append(dict(title=lead.title, reason=route['reason'], key=lead.key, url=lead.url))
    return dict(checked=min(len(rows), PREVIEW_LIMIT), matched=len(matches), limited=len(rows) > PREVIEW_LIMIT,
                limit=PREVIEW_LIMIT, since=low, through=high, examples=matches[:5])


def queue_replay(s, key, version):
    from .focus_jobs import queue_backfill
    lock_news(s, 'watch:' + key)
    w = require_active(s, key)
    if not w.enabled or w.version != version:
        raise TaskConflict('请刷新并确认焦点已启用')
    if not s.get(FocusDefinition, key):
        raise TaskConflict('请先保存过滤图')
    job = s.get(FocusLeadReplay, key)
    if job is None or job.version != version or job.status == 'superseded':
        job = FocusLeadReplay(watch=key, version=version, until=utc_now_iso())
        s.merge(job)
        queue_backfill(s, w)
        s.commit()
    return dict(status=job.status, checked=job.checked, matched=job.matched, until=job.until,
                invalid_sources=job.invalid_sources, error=job.error)


def _observation(s, row, provenance):
    data = provenance or {}
    kind = row.candidate.partition(':')[0]
    if kind == 'report' and ('material_sha256' not in data or 'content_kind' not in data):
        from ..candidates.models import SourceReport
        from ..candidates.service import REPORT_COLUMNS, _report_candidate
        record = s.exec(select(*REPORT_COLUMNS).where(SourceReport.key == row.candidate)).first()
        if record:
            candidate = _report_candidate(record)
            if (not isinstance(candidate.source_ref, dict) or candidate.title != row.title
                    or candidate.source_url != row.url or candidate.excerpt != row.excerpt):
                raise ValueError('原报道与线索快照不符')
            return candidate
    return Candidate(key=row.candidate, title=row.title, observed_at=row.observed_at,
        source_url=row.url, source_kind=kind, excerpt=row.excerpt, language=row.language,
        source_ref={'provider': row.provider, 'material_sha256':data.get('material_sha256', ''),
                    'content_kind':data.get('content_kind', '')},
        source_clock={'published_at':data.get('published_at', '')},
        reconstruction={'unknown': True} if data.get('reconstructed', kind == 'gdelt') else None)


def _rematch(s, matcher, old, version):
    from .focus_leads import _recalled, source_observation
    if old.decision in ('exclude', 'excluded'):
        return None
    provenance = source_observation(old)
    if old.scope_version == version:
        return old
    observation = _observation(s, old, provenance)
    fresh = next(_recalled(matcher, observation), None)
    if fresh is None:
        return None
    saved = s.get(FocusLead, fresh.key)
    if saved:
        if saved.decision in ('exclude', 'excluded'):
            return None
        source_observation(saved)
        return saved
    route = json.loads(fresh.recall_json)
    if provenance is not None:
        route['source_observation'].update(provenance)
    elif observation.source_kind != 'report' or not observation.source_ref.get('material_sha256'):
        route.pop('source_observation', None)
    route['historical_replay'] = True
    fresh.recall_json = json.dumps(route, ensure_ascii=False)
    # Admission rechecks source evidence. Do not bypass the live small-model
    # budget by bulk-enqueuing judgements for historical titles.
    fresh.status = 'done'
    s.add(fresh)
    return fresh


def replay_step(engine):
    from .focus_leads import _Matcher
    from .leases import acquire
    with Session(engine) as s:
        key = s.exec(select(FocusLeadReplay.watch).where(FocusLeadReplay.status.in_(('pending', 'running')))
            .order_by(FocusLeadReplay.updated, FocusLeadReplay.watch).limit(1)).first()
    if not key:
        return False
    with acquire(engine, 'focus-lead-replay/' + key, 60) as lease:
        if lease is None:
            return False
        with Session(engine) as s:
            lock_news(s, 'lease/' + lease.key, 'watch:' + key, 'focus-leads/write')
            lease.confirm(s)
            job = s.get(FocusLeadReplay, key)
            w = s.exec(select(Watch).where(Watch.key == key, Watch.enabled.is_(True), visible_watch())).first()
            if not job or job.status not in ('pending', 'running'):
                return False
            definition = s.get(FocusDefinition, key)
            if not w or not definition or job.version != w.version or definition.scope_version != job.version:
                job.status, job.updated = 'superseded', utc_now_iso()
                s.add(job)
                s.commit()
                return True
            matcher = _Matcher([(w, definition)])
            if key in matcher.invalid:
                job.status, job.error, job.updated = 'failed', '已保存的过滤图格式无效，请重新生成并保存', utc_now_iso()
                s.add(job)
                s.commit()
                return True
            lead = FocusLead
            query = select(lead).where(lead.watch == key, lead.scope_version <= job.version,
                                       lead.observed_at <= job.until)
            if job.after_key:
                query = query.where(tuple_(lead.scope_version, lead.observed_at, lead.key) <
                                    tuple_(job.after_version, job.after_time, job.after_key))
            # Descending versions keep the copies made below behind the cursor.
            rows = s.exec(query.order_by(lead.scope_version.desc(), lead.observed_at.desc(), lead.key.desc())
                          .limit(REPLAY_BATCH)).all()
            from .focus_lead_admission import enqueue_lead
            for old in rows:
                try:
                    current = _rematch(s, matcher, old, job.version)
                except ValueError:
                    job.invalid_sources += 1
                    continue
                if current:
                    enqueue_lead(s, current, replay=True)
                    job.matched += 1
            job.checked += len(rows)
            if rows:
                last = rows[-1]
                job.after_version, job.after_time, job.after_key = last.scope_version, last.observed_at, last.key
            job.status = 'running' if len(rows) == REPLAY_BATCH else 'complete'
            job.updated = utc_now_iso()
            s.add(job)
            s.commit()
            return True

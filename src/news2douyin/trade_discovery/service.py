"""Store reviewable hypotheses and surface the active and comparison views."""
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json

from sqlalchemy import and_, case, func
from sqlalchemy.orm import aliased
from sqlmodel import select

from ..digest.calendar import BEIJING, day_bounds_utc
from ..storage.articles import lock_news
from ..trade_needs.models import TradeResearchMatter
from ..trade_needs.service import save_matter
from . import ingress, rules
from .ingress_models import DiscoveryInput
from .models import (TradeDiscoveryAssessment, TradeDiscoveryCandidate, TradeDiscoveryCursor,
                     TradeDiscoveryDecision, TradeDiscoveryReplay)


PAGE_SIZE = 25
MAX_REPLAY_DAYS = 31
RUNNING_REPLAY = ('queued', 'scanning', 'evaluating')
REPLAY_LOCK = 'trade-discovery-replays'
REVIEW_LOCK = 'trade-discovery-review'


class ReviewConflict(ValueError):
    """The supplied revision no longer identifies the current review state."""


def stamp(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec='microseconds')


def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(*parts):
    return sha256(pack(parts).encode()).hexdigest()


def config_key(settings):
    return digest(settings.digest, rules.VERSION, rules.LEGACY_VERSION)


def active_engine(settings):
    return 'legacy' if settings.mode == 'legacy' else 'new'


def engines_for(settings):
    return ('new', 'legacy') if settings.mode == 'shadow' else (active_engine(settings),)


def cursor_key(key, engine):
    return digest(key, engine)


def _version(engine):
    return rules.VERSION if engine == 'new' else rules.LEGACY_VERSION


def _read_proposals(evidence, settings, engine):
    if engine == 'new':
        return rules.evaluate(evidence, settings)
    proposal = rules.evaluate_legacy(evidence, settings)
    return (proposal,) if proposal else ()


def _candidate_key(key, engine, evidence, proposal):
    anchor = (evidence.ref_id, evidence.version) if evidence.kind in ('policy_notice', 'policy_attachment') else ()
    return digest(key, engine, evidence.matter_id, anchor, proposal.mechanism, ' '.join(proposal.quote.split()),
                  proposal.markets, evidence.published_at, evidence.effective_on)


def assess(session, inputs, settings, engines, *, now=None):
    if not inputs:
        return
    key = config_key(settings)
    snapshot = pack(settings.snapshot())
    known = set(session.exec(select(TradeDiscoveryAssessment.key).where(
        TradeDiscoveryAssessment.key.in_([digest(key, engine, row.seq)
            for row in inputs for engine in engines]))))
    recorded_at = stamp(now)
    candidates = {}
    for row in inputs:
        evidence = ingress.snapshot(row)
        for engine in engines:
            record = digest(key, engine, row.seq)
            if record in known:
                continue
            links = []
            for proposal in _read_proposals(evidence, settings, engine):
                candidate_id = _candidate_key(key, engine, evidence, proposal)
                links.append({'id': candidate_id, 'mechanism': proposal.mechanism})
                candidates.setdefault(candidate_id, TradeDiscoveryCandidate(
                    key=candidate_id, config_key=key, input_seq=row.seq, engine=engine,
                    mechanism=proposal.mechanism, model_version=_version(engine),
                    config_revision=str(settings.revision), config_json=snapshot,
                    matter_id=evidence.matter_id, proposal_json=pack(asdict(proposal)),
                    created_at=recorded_at, updated_at=recorded_at))
            session.add(TradeDiscoveryAssessment(
                key=record, config_key=key, input_seq=row.seq, engine=engine,
                model_version=_version(engine), candidates_json=pack(links),
                candidate_count=len(links), assessed_at=recorded_at))
    if candidates:
        existing = set(session.exec(select(TradeDiscoveryCandidate.key).where(
            TradeDiscoveryCandidate.key.in_(tuple(candidates)))))
        session.add_all(row for ident, row in candidates.items() if ident not in existing)


def _selected(row, settings):
    return row.config_key == config_key(settings) and row.engine == active_engine(settings)


def _candidate(row, evidence, settings):
    return dict(json.loads(row.proposal_json), id=row.key, state=row.state, revision=row.revision,
                matter_id=row.matter_id, engine=row.engine, mechanism=row.mechanism,
                model_version=row.model_version, config_revision=row.config_revision,
                evidence=asdict(evidence), created_at=row.created_at, selected=_selected(row, settings))


def details(session, candidate_id, settings):
    row = session.get(TradeDiscoveryCandidate, candidate_id)
    if row is None:
        return None
    source = session.get(DiscoveryInput, row.input_seq)
    result = _candidate(row, ingress.snapshot(source), settings)
    result['decisions'] = [dict(decision=item.decision, revision=item.revision, note=item.note, at=item.at)
                           for item in session.exec(select(TradeDiscoveryDecision)
                           .where(TradeDiscoveryDecision.candidate_id == row.key)
                           .order_by(TradeDiscoveryDecision.revision.desc()))]
    result['config'] = json.loads(row.config_json)
    return result


def review(session, candidate_id, settings, *, decision, note='', expected_revision):
    lock_news(session, REVIEW_LOCK)
    row = session.get(TradeDiscoveryCandidate, candidate_id)
    if row is None:
        raise LookupError('研究候选不存在')
    if row.revision != expected_revision:
        raise ReviewConflict('候选已被更新，请刷新后复核')
    note = note.strip()
    if len(note) > 1600:
        raise ValueError('审核备注请控制在 1600 字以内')
    if decision == 'accept':
        if row.state != 'candidate' or not _selected(row, settings):
            raise ReviewConflict('只能建立当前模型的待审核事项')
        source = ingress.snapshot(session.get(DiscoveryInput, row.input_seq))
        # Serialize concurrent creation with the existing policy and trade workbench.
        lock_news(session, 'policy-research-matter:' + row.matter_id)
        if session.get(TradeResearchMatter, row.matter_id) is None:
            save_matter(session, row.matter_id, source.title[:240], source_url=source.url,
                        note='来自研究发现；各假设及其原文保存在该候选的审核记录。')
        row.state = 'accepted'
    elif decision == 'dismiss' and row.state == 'candidate':
        row.state = 'dismissed'
    elif decision == 'reopen' and row.state in ('accepted', 'dismissed'):
        row.state = 'candidate'
    else:
        raise ReviewConflict('候选状态已改变，请刷新后复核')
    row.revision += 1
    row.updated_at = stamp()
    session.add(TradeDiscoveryDecision(candidate_id=row.key, revision=row.revision,
                                       decision=decision, note=note, at=row.updated_at))
    session.flush()
    return details(session, row.key, settings)


def _comparison(session, key, offset):
    newer = aliased(TradeDiscoveryAssessment)
    older = aliased(TradeDiscoveryAssessment)
    both = (select(newer, older, DiscoveryInput)
            .join(older, and_(newer.input_seq == older.input_seq, older.config_key == key,
                              older.engine == 'legacy'))
            .join(DiscoveryInput, DiscoveryInput.seq == newer.input_seq)
            .where(newer.config_key == key, newer.engine == 'new'))
    category = case((newer.candidate_count > 0,
                     case((older.candidate_count > 0, 'both'), else_='new_only')),
                    (older.candidate_count > 0, 'legacy_only'), else_='neither')
    counts = dict(session.exec(both.with_only_columns(category, func.count()).group_by(category)).all())
    # Inspect disagreements first, while retaining samples neither model selected.
    items = both.order_by(case((category.in_(('new_only','legacy_only')), 0),
                               (category == 'both', 1), else_=2),
                          DiscoveryInput.seq.desc()).offset(offset).limit(PAGE_SIZE)
    rows = []
    for new, old, source in session.exec(items):
        new_links, old_links = json.loads(new.candidates_json), json.loads(old.candidates_json)
        status = ('both' if old_links else 'new_only') if new_links else ('legacy_only' if old_links else 'neither')
        rows.append(dict(status=status, evidence=asdict(ingress.snapshot(source)), new=new_links, legacy=old_links))
    return rows, counts


def _replay_dict(row):
    return dict(id=row.key, state=row.state, start_day=row.start_day, end_day=row.end_day,
                processed=row.processed, assessed=row.assessed, error=row.error, updated_at=row.updated_at)


def dashboard(session, settings, *, view='active', offset=0):
    key = config_key(settings)
    current = TradeDiscoveryCandidate
    cursor = {item.engine: dict(seq=item.seq, updated_at=item.updated_at) for item in session.exec(
        select(TradeDiscoveryCursor).where(TradeDiscoveryCursor.config_key == key))}
    replays = [_replay_dict(row) for row in session.exec(select(TradeDiscoveryReplay)
        .where(TradeDiscoveryReplay.config_key == key).order_by(TradeDiscoveryReplay.created_at.desc()).limit(8))]
    active = (current.state == 'candidate', current.config_key == key, current.engine == active_engine(settings))
    counts = dict(session.exec(select(current.state, func.count())
        .where(current.state.in_(('accepted','dismissed'))).group_by(current.state)).all())
    counts['candidate'] = session.exec(select(func.count()).select_from(current).where(*active)).one()
    if view == 'compare':
        comparisons, stats = _comparison(session, key, offset)
        return dict(rows=[], total=sum(stats.values()), counts=counts, cursor=cursor, replays=replays,
                    comparisons=comparisons, comparison_counts=stats)
    filters = active if view == 'active' else (current.state == view,)
    stmt = (select(current, DiscoveryInput).join(DiscoveryInput, DiscoveryInput.seq == current.input_seq)
            .where(*filters).order_by(current.input_seq.desc(), current.key).offset(offset).limit(PAGE_SIZE))
    rows = [_candidate(candidate, ingress.snapshot(source), settings) for candidate, source in session.exec(stmt)]
    return dict(rows=rows, total=counts.get('candidate' if view == 'active' else view, 0),
                counts=counts, cursor=cursor, replays=replays, comparisons=[], comparison_counts={})


def replay_bounds(start_day, end_day):
    start, end = date.fromisoformat(start_day), date.fromisoformat(end_day)
    start_at, _ = day_bounds_utc(start)
    _, end_at = day_bounds_utc(end)
    return start_at, end_at


def queue_replay(session, settings, start, end, *, bootstrap=False, now=None):
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError) as exc:
        raise ValueError('请填写有效的起止日期') from exc
    today = (now or datetime.now(timezone.utc)).astimezone(BEIJING).date()
    if first > last or last > today or first.year < 1970 or (last-first).days >= MAX_REPLAY_DAYS:
        raise ValueError(f'请选择最近已到达的日期，每次最多重扫 {MAX_REPLAY_DAYS} 天')
    key = config_key(settings)
    job_key = digest(key, 'bootstrap') if bootstrap else digest(key, first.isoformat(), last.isoformat())
    lock_news(session, REPLAY_LOCK)
    row = session.get(TradeDiscoveryReplay, job_key)
    if row and (row.state in RUNNING_REPLAY or bootstrap):
        return row.key
    queued = session.exec(select(TradeDiscoveryReplay.key).where(
        TradeDiscoveryReplay.config_key == key, TradeDiscoveryReplay.state.in_(RUNNING_REPLAY))
        .limit(4)).all()
    if len(queued) >= 4:
        if bootstrap:
            return ''
        raise ValueError('已有四项等待处理，请等当前重扫完成')
    at = stamp(now)
    if row:
        # A second scan of the same dates may contain newly obtained original materials.
        row.source_index = row.input_seq = row.input_until = row.processed = row.assessed = 0
        row.state, row.source_cursor, row.error, row.updated_at = 'queued', '', '', at
    else:
        row = TradeDiscoveryReplay(key=job_key, config_key=key, start_day=first.isoformat(), end_day=last.isoformat(),
                                   created_at=at, updated_at=at)
        session.add(row)
    session.flush()
    return row.key


def recent_start(now):
    return (now.astimezone(BEIJING).date()-timedelta(days=6)).isoformat()

"""Translate host assignments and persisted research evidence at the app boundary."""
import json

from sqlmodel import select

from ..research import service as svc
from ..research.materials import original_body
from ..research.models import ResearchCase, ResearchClaim, ResearchReport, ResearchRun, ResearchSource
from ..storage.articles import lock_news
from ..storage.models import ArticleVersion, utc_now_iso
from .action_models import StandingAction, StandingHostView
from .models import StandingMission, StandingObservation


OPEN = ('pending', 'researching', 'ready')


def retire(s, binding):
    if binding.state not in OPEN:
        return
    binding.state, binding.updated_at = 'superseded', utc_now_iso()
    binding.lease_id, binding.lease_until = '', 0
    s.add(binding)
    if binding.run_id:
        svc.locked(s)
        run = s.get(ResearchRun, binding.run_id)
        if run and run.status in svc.ACTIVE:
            if run.status == 'queued':
                run.status, run.finished_at = 'paused', utc_now_iso()
            else:
                run.status = 'stopping'
            s.add(run)


def retire_epoch(s, mission_key, epoch):
    # The caller holds the same focus lock used by the worker's enqueue guard.
    rows = s.exec(select(StandingAction).where(StandingAction.mission_key == mission_key,
                  StandingAction.epoch == epoch, StandingAction.state.in_(OPEN))).all()
    for binding in rows:
        retire(s, binding)


class StaleAction(Exception):
    """Another epoch owns the mission, or another worker finished this action."""


def require_current(s, key, epoch):
    mission = s.get(StandingMission, key)
    if not mission or not mission.enabled or mission.epoch != epoch or mission.remote_status != 'synced':
        raise StaleAction()
    return mission


def guard(s, key, epoch):
    lock_news(s, 'watch:' + key)
    return require_current(s, key, epoch)


def action_key(key, epoch, action_id):
    return svc.digest([key, epoch, action_id])


def remember(s, key, epoch, view):
    """Accept only the bound bot. Concurrent polls cannot rewind its displayed state."""
    if (view.get('appId') != 'news2douyin' or view.get('key') != key or
            view.get('epoch') != epoch or view.get('enabled') is not True):
        raise StaleAction()
    action = view.get('action') or {}
    if action and (action.get('epoch') != epoch or not action.get('id') or
                   action.get('kind') not in {'observe', 'investigate'}):
        raise ValueError('RunDesk 返回的行动无效')
    mission = require_current(s, key, epoch)
    row = s.get(StandingHostView, key)
    stamp = view.get('updatedAt') or utc_now_iso()
    if row and row.epoch == epoch and row.host_updated_at and svc.timestamp(stamp) < svc.timestamp(row.host_updated_at):
        return None
    if not row:
        row = StandingHostView(mission_key=key, epoch=epoch, seed_epoch=mission.seed_epoch)
    if row.seed_epoch != mission.seed_epoch:
        # A replacement mission can use a different seed and has its own timeline.
        row.action_id, row.judgment, row.judgment_at = '', '', ''
        row.latest_report_action, row.check_json, row.decision = '', '{}', ''
    if row.epoch == epoch and row.action_id and row.action_id != action.get('id'):
        prior = s.get(StandingAction, action_key(key, epoch, row.action_id))
        if prior and prior.state in ('pending', 'researching'):
            retire(s, prior)
    row.epoch, row.seed_epoch = epoch, mission.seed_epoch
    history = [h for h in view.get('history') or [] if h.get('epoch') == epoch]
    action_id = action.get('id', '')
    decision = view.get('lastDecision', '')
    if decision != row.decision or action_id != row.action_id:
        row.decision_at = stamp
    judgment = view.get('judgment', '')
    if judgment != row.judgment:
        record = next((h for h in history if h.get('changed') and h.get('judgment') == judgment), {})
        row.judgment_at = (record.get('at') or stamp) if judgment else ''
    checks = [h['check'] for h in history if h.get('check')]
    checks.extend(q['lastCheck'] for q in view.get('agenda') or [] if q.get('lastCheck'))
    if checks:
        row.check_json = svc.dump(max(checks, key=lambda c: svc.timestamp(c['checkedAt'])))
    agenda = [q for q in view.get('agenda') or [] if q.get('dueAt')]
    next_item = min(agenda, key=lambda q: svc.timestamp(q.get('retryAt') or q['dueAt']), default={})
    row.next_due_at = next_item.get('retryAt') or next_item.get('dueAt', '')
    row.retry_at = view.get('blockedUntil') or next_item.get('retryAt', '')
    row.decision, row.action_id, row.judgment = decision, action_id, judgment
    row.host_updated_at, row.last_error = stamp, view.get('lastError', '')
    s.add(row)
    if not action:
        return None
    identity = action_key(key, epoch, action_id)
    binding = s.get(StandingAction, identity)
    if not binding:
        binding = StandingAction(key=identity, mission_key=key, epoch=epoch, action_id=action_id,
                                 kind=action['kind'], action_json=svc.dump(action), previous_judgment=judgment)
        if binding.kind == 'investigate':
            binding.case_id, binding.run_id = 'research_' + identity[:24], 'rrun_' + identity[:24]
        s.add(binding)
    return identity


def latest_status(s, mission_key, epoch):
    view = s.get(StandingHostView, mission_key)
    mission = s.get(StandingMission, mission_key)
    if not view or not mission or mission.epoch != epoch or mission.seed_epoch != view.seed_epoch:
        return {}
    historical = view.epoch != epoch
    active = s.get(StandingAction, action_key(mission_key, epoch, view.action_id)) if not historical and view.action_id else None
    report = s.get(StandingAction, view.latest_report_action) if view.latest_report_action else None
    decision = ('wait' if mission.enabled else 'paused') if historical else view.decision
    return dict(decision=decision, decision_at=mission.updated_at if historical else view.decision_at, judgment=view.judgment,
                judgment_at=view.judgment_at, check=json.loads(view.check_json),
                case_id=report.case_id if report else '', run_id=report.run_id if report else '',
                report_id=report.report_id if report else '', report_url='/research/' + report.case_id if report else '',
                action_state=active.state if active else '', last_error=(active.last_error if active else '') or view.last_error,
                next_due_at=view.next_due_at, retry_at=view.retry_at)


def _pinned_documents(s, binding, action, seed_epoch):
    docs = {}
    for material in action.get('materials') or []:
        packet = s.get(StandingObservation, material['id'])
        if not packet or packet.mission_key != binding.mission_key or not seed_epoch <= packet.epoch <= binding.epoch:
            continue
        for ref in json.loads(packet.sources_json):
            key = ref['article_key']
            if key in docs:
                continue
            version = s.exec(select(ArticleVersion).where(ArticleVersion.article_key == key,
                                  ArticleVersion.revision == ref['revision'])).first()
            if version:
                doc = json.loads(version.payload_json)
                doc.update(article_key=key, revision=version.revision, content_hash=version.content_hash)
                if not original_body(doc):
                    doc['source_kind'] = 'search_snippet'
                docs[key] = doc
                if len(docs) == 12:
                    return list(docs.values())
    return list(docs.values())


def prepare_case(s, engine, binding):
    if s.get(ResearchCase, binding.case_id):
        return
    action = json.loads(binding.action_json)
    mission = require_current(s, binding.mission_key, binding.epoch)
    documents = _pinned_documents(s, binding, action, mission.seed_epoch)
    question = action['question']
    goal = question + '\n依据可回查的原始材料回答，列出引文并明确尚待核对的事项。'
    if action.get('watch'):
        watch = action['watch']
        goal += '\n本次核对的官方来源：' + watch['source'] + '\n指定条件：' + watch['condition']
    if binding.previous_judgment:
        goal += '\n上次判断（请重新核对）：' + binding.previous_judgment
    svc.create_case(engine, dict(title=question, goal=goal[:6000], article_keys=[doc['article_key'] for doc in documents]),
                    fixed_case_id=binding.case_id, frozen_sources=documents, allow_empty=True, session=s)
    case = s.get(ResearchCase, binding.case_id)
    for material in action.get('materials') or []:
        ref = material.get('ref', '')
        svc.add_source(s, case, title=material.get('title') or question, url=ref,
                       text=material.get('summary') or material.get('title') or question,
                       kind='search_snippet', provenance=dict(observation_id=material.get('id'), requires_original_text=True))
    check_ref = (action.get('check') or {}).get('evidenceRef')
    if action.get('reason') == 'source_changed' and check_ref:
        observed = s.exec(select(StandingAction).where(StandingAction.mission_key == binding.mission_key,
                          StandingAction.epoch.between(mission.seed_epoch, binding.epoch), StandingAction.kind == 'observe',
                          StandingAction.evidence_ref == check_ref, StandingAction.checked_at == action['check']['checkedAt'])
                          .order_by(StandingAction.created_at.desc())).first()
        if observed and observed.checked_document_json:
            doc = json.loads(observed.checked_document_json)
            if doc.get('evidenceRef') == check_ref and doc.get('text') and doc.get('url'):
                # The ordinary source table bounds each document at 100,000 characters.
                for offset in range(0, len(doc['text']), 100000):
                    svc.add_source(s, case, title=doc['title'], url=doc['url'], text=doc['text'][offset:offset + 100000],
                                   kind='official_watch_snapshot', provenance=dict(evidence_ref=check_ref,
                                   text_offset=offset, observe_action_id=observed.action_id,
                                   checked_at=action['check'].get('checkedAt', '')))


def report_result(s, binding, run):
    """Derive the returned judgment from claims actually cited by this action's report."""
    payload = dict(epoch=binding.epoch, actionId=binding.action_id)
    if run.status not in {'completed', 'partial'}:
        return {**payload, 'error': (run.error or '研究执行结束，未交付报告')[:1500]}, ''
    report = s.exec(select(ResearchReport).where(ResearchReport.case_id == binding.case_id,
                    ResearchReport.run_id == binding.run_id).order_by(ResearchReport.version.desc())).first()
    if not report:
        return {**payload, 'error': '本轮未保存研究报告'}, ''
    evidence, judgments = [], []
    claim_ids = dict.fromkeys(cid for section in json.loads(report.sections_json) for cid in section.get('claim_ids', []))
    for cid in claim_ids:
        claim = s.get(ResearchClaim, cid)
        if not claim or claim.case_id != binding.case_id or claim.kind == 'unverified':
            continue
        if sum(map(len, judgments)) + len(judgments) + len(claim.text) > 4000:
            break
        refs = []
        for e in json.loads(claim.evidence_json):
            source = s.get(ResearchSource, e['source_id'])
            if not source or source.case_id != binding.case_id or source.kind in {'search_snippet', 'event_metadata'}:
                continue
            quote = e.get('quote', '')
            if not quote or not any(p['id'] == e.get('paragraph_id') and quote in p['text']
                                    for p in json.loads(source.paragraphs_json)):
                continue
            provenance = json.loads(source.provenance_json)
            refs.append(dict(source_id=source.source_id, paragraph_id=e['paragraph_id'], quote=quote[:1000],
                             relation=e.get('relation', 'supports'), url=source.url[:3000], claim_id=cid,
                             evidenceRef=provenance.get('evidence_ref', '') or source.url[:3000] or source.source_id,
                             report_id=report.report_id, case_id=binding.case_id, run_id=binding.run_id,
                             completeness=report.completeness, ref=f'/api/research/cases/{binding.case_id}/reports/{report.report_id}/download'))
            if len(evidence) + len(refs) >= 20:
                break
        if refs:
            judgments.append(claim.text)
            evidence.extend(refs)
        if len(evidence) >= 20:
            break
    if not evidence:
        return {**payload, 'error': '本轮报告缺少可回查的原文段落引证'}, ''
    judgment = '\n'.join(judgments)
    return {**payload, 'changed': judgment != binding.previous_judgment, 'judgment': judgment,
            'evidence': evidence}, report.report_id

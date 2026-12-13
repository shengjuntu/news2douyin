"""Consume subscribed changes into durable, matter-scoped RunDesk research."""
import hashlib
import json
import logging
import threading
import time

from sqlalchemy import Index, func
from sqlmodel import Field, Session, SQLModel, select

from ..dedup.normalize import normalize_text, normalize_title
from ..flow import service as flow
from ..flow.models import FlowDelivery, FlowObservation
from ..policy_sources.fetch import attachment_text_quality
from ..policy_sources.models import PolicySourceVersion
from ..policy_sources.registry import SOURCES
from ..research import lifecycle, service
from ..research.models import ResearchCase, ResearchClaim, ResearchReport, ResearchRun, ResearchSource, ResearchSubmission
from ..selection.source_content import source_url
from ..trade_discovery.contracts import source_matter
from ..trade_needs.models import TradeResearchMatter
from ..trade_review.handoff import QUESTIONS
from ..trade_review.observation_models import TradeObservationVersion

log = logging.getLogger(__name__)
TARGET = 'external_trade'
MAX_ACTIVE = 2


class TradeEventResearch(SQLModel, table=True):
    """The local queue retains a stable run key across retries and restarts."""
    __table_args__ = (
        Index('ix_tradeevent_pending', 'finished', 'check_after', 'delivery_id'),
        Index('ix_tradeevent_matter_change', 'matter_id', 'fingerprint'),
        Index('ix_tradeevent_headline_date', 'headline_key', 'observed_epoch'),
    )
    delivery_id: int = Field(primary_key=True, foreign_key='flowdelivery.id')
    matter_id: str
    case_id: str
    run_id: str = Field(index=True)
    fingerprint: str
    headline_key: str = ''
    observed_epoch: float = 0
    reserved_until: float = 0
    check_after: float = 0
    finished: bool = False
    failures: int = 0


def _matter(session, obs, attrs, headline_key, observed_epoch):
    from ..policy_sources.service import ident

    if obs.kind in ('policy_notice', 'policy_attachment') and obs.source in SOURCES:
        return 'policy:' + hashlib.sha256(obs.subject_id.encode()).hexdigest()[:40]
    if obs.kind == 'screening_change' and obs.source == 'csl':
        return 'source:' + service.digest(['csl', obs.subject_id])[:40]
    if obs.kind == 'trade_observation' and obs.source == 'tradeview' and attrs.get('matter_id'):
        return attrs['matter_id']
    # News feeds may point directly at an official notice. Match its validated
    # publisher URL even when the press item arrived before the official crawl.
    for url in (attrs.get('original_url'), obs.url):
        if not source_url(url):
            continue
        for key, registry in SOURCES.items():
            try:
                notice_url = registry.checked(url, kind='notice')
            except ValueError:
                continue
            doc_id = ident('notice', key, notice_url, '')
            return 'policy:' + hashlib.sha256(doc_id.encode()).hexdigest()[:40]
    if headline_key:
        window = 3 * 86400
        earlier = session.exec(select(TradeEventResearch.matter_id).where(
            TradeEventResearch.headline_key == headline_key,
            TradeEventResearch.observed_epoch.between(observed_epoch - window, observed_epoch + window))
            .order_by(TradeEventResearch.delivery_id).limit(1)).first()
        if earlier:
            return earlier
    if source_url(obs.url):
        return source_matter(obs.url)
    return 'source:' + service.digest([obs.source, obs.subject_id])[:40]


def _fingerprint(obs, attrs):
    if obs.kind in ('newsnow_item', 'article', 'gdelt_article') and source_url(obs.url):
        return service.digest(['report', normalize_title(obs.title), normalize_text(str(attrs.get('excerpt', '')))])
    return obs.identity


def _queue(session, now, configured):
    pending = session.exec(select(FlowDelivery, FlowObservation)
        .join(FlowObservation, FlowObservation.id == FlowDelivery.obs_id)
        .where(FlowDelivery.target == TARGET, FlowDelivery.state == 'pending')
        .order_by(FlowDelivery.id).limit(30)).all()
    for delivery, obs in pending:
        attrs = json.loads(obs.attributes_json)
        headline = normalize_title(obs.title)
        specific = len(headline.replace(' ', '')) >= 20
        headline_key = service.digest(headline) if specific and obs.kind in (
            'newsnow_item', 'article', 'gdelt_article', 'policy_notice') else ''
        observed_epoch = service.timestamp(obs.observed_at).timestamp()
        matter_id = _matter(session, obs, attrs, headline_key, observed_epoch)
        fingerprint = _fingerprint(obs, attrs)
        duplicate = session.exec(select(TradeEventResearch.delivery_id)
            .where(TradeEventResearch.matter_id == matter_id,
                   TradeEventResearch.fingerprint == fingerprint).limit(1)).first()
        if duplicate is not None:
            flow.set_delivery_state(session, delivery.id, state='skipped', detail=f'已收录相同内容，投递 {duplicate}')
            continue
        row = TradeEventResearch(delivery_id=delivery.id, matter_id=matter_id,
                                 case_id='research_' + service.digest(['trade-flow', matter_id])[:24],
                                 run_id='rrun_' + service.digest(['trade-flow', obs.identity])[:24],
                                 fingerprint=fingerprint, headline_key=headline_key, observed_epoch=observed_epoch, check_after=now)
        session.add(row)
        if configured:
            flow.set_delivery_state(session, delivery.id, state='processing', detail='待研究执行')
        else:
            flow.set_delivery_state(session, delivery.id, state='waiting_configuration', detail='请在研究设置中连接 RunDesk')
    return len(pending)


def _attach(session, case, obs, attrs):
    """Only content verified against its native immutable store can support claims directly."""
    provenance = dict(observation_id=obs.id, evidence_ref=obs.evidence_ref, version=obs.version,
                      source=obs.source, subject_id=obs.subject_id)
    kind = 'search_snippet'
    text = attrs.get('excerpt') or obs.title
    if (obs.kind == 'external_observation' and obs.source.startswith('external.')
            and obs.evidence_ref.startswith('external:')):
        from ..flow.external import ExternalObservationPayload
        payload = session.get(ExternalObservationPayload, obs.evidence_ref.removeprefix('external:'))
        if payload:
            fields = json.loads(payload.document)
            text = obs.title + '\n' + service.dump({'measurement': fields['measurement'], 'data': fields['data']})[:8000]
            provenance['content_hash'] = payload.digest
    if obs.kind in ('policy_notice', 'policy_attachment') and obs.source in SOURCES:
        archived = session.get(PolicySourceVersion, obs.version)
        if archived and archived.url == obs.url and attachment_text_quality(archived.body, archived.extraction_error):
            kind, text = 'policy_excerpt', archived.body[:24000]
            provenance['sha256'] = archived.sha256
    if obs.kind == 'trade_observation' and obs.source == 'tradeview' and attrs.get('need_id') and obs.version.isdecimal():
        archive = session.get(TradeObservationVersion, (attrs['need_id'], int(obs.version)))
        if archive:
            saved = json.loads(archive.payload)
            cov = saved['coverage']
            if cov['local'] == 'verified' and cov['record'] == 'present' and saved['evidence'].get('files'):
                kind, text = 'trade_observation', archive.payload
                provenance['fingerprint'] = archive.fingerprint
    provenance['requires_original_text'] = kind == 'search_snippet'
    return service.add_source(session, case, title=obs.title or obs.subject_id, url=source_url(obs.url),
                              text=text or obs.evidence_ref, kind=kind, provenance=provenance)


def _instruction(row, source):
    return (f'外贸周报常设任务，继续研究事项 {row.matter_id}。本轮变化的资料是 {source.source_id}。'
            '用 research_get_case 读取该事项上次报告和待核问题，核实最新原文、适用商品及目的市场；'
            '有税目依据时，用 research_follow_trade_series 登记相关商品、目的市场与月份，并查取已有数据；'
            '引用税则编码及其出处，数据到齐后会回访本事项。采用当时已公开且口径一致的数据。'
            '区分事实、统计观测和推断，说明哪项判断因新证据改变。'
            '在本轮报告 gaps 中写清仍待验证的问题及需要等待的证据；缺少贸易数据时保留未知。')


def _settle(session, row, state, detail, now, delay=None):
    flow.set_delivery_state(session, row.delivery_id, state=state, detail=detail)
    row.reserved_until = 0
    row.finished = delay is None
    row.check_after = 0 if delay is None else now + delay
    session.add(row)


def _reconcile(session, row, run, now):
    submission = session.get(ResearchSubmission, run.run_id)
    remote_id = submission.rundesk_run_id if submission else ''
    if run.status in service.ACTIVE:
        state = 'accepted' if remote_id else 'queued'
        _settle(session, row, state, f'{run.run_id} · {run.status} · '
                + (f'RunDesk {remote_id}' if remote_id else '等待远端运行回执'), now, 20)
        return
    if run.status in ('completed', 'partial'):
        report = session.exec(select(ResearchReport.report_id).where(ResearchReport.run_id == run.run_id)
                              .order_by(ResearchReport.version.desc()).limit(1)).first()
        if remote_id:
            _settle(session, row, 'delivered', f'RunDesk {remote_id} · ' + (f'已存报告 {report}' if report else '尚无报告'), now)
            return
    _settle(session, row, 'failed', f'{run.run_id} · {run.status} · {run.error or "未取得完成回执"}', now)


class TradeResearchEventWorker:
    def __init__(self, engine, runtime=None):
        self.engine, self.runtime = engine, runtime
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, name='trade-research-events', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                work = self.step()
            except Exception:
                log.exception('外贸研究收件箱处理失败')
                work = False
            self.stop_event.wait(.2 if work else 5)

    def step(self, now=None):
        now = time.time() if now is None else now
        config = self.runtime.settings.get() if self.runtime else {}
        configured = bool(config.get('instance_id') and config.get('workspace_id'))
        due = select(TradeEventResearch).where(TradeEventResearch.finished.is_(False),
                                               TradeEventResearch.check_after <= now)
        if not configured:
            # Leave already-marked items quietly waiting until the environment changes.
            due = due.join(FlowDelivery, FlowDelivery.id == TradeEventResearch.delivery_id).where(
                FlowDelivery.state != 'waiting_configuration')
        with Session(self.engine) as session:
            if (session.exec(select(FlowDelivery.id).where(FlowDelivery.target == TARGET,
                    FlowDelivery.state == 'pending').limit(1)).first() is None
                    and session.exec(due.limit(1)).first() is None):
                return False
        with Session(self.engine, expire_on_commit=False) as session:
            service.locked(session)
            queued = _queue(session, now, configured)
            session.flush()
            row = session.exec(due.order_by(TradeEventResearch.check_after, TradeEventResearch.delivery_id).limit(1)).first()
            if row is None:
                session.commit()
                return bool(queued)
            run = session.get(ResearchRun, row.run_id)
            if run:
                _reconcile(session, row, run, now)
                session.commit()
                return True
            if not (config.get('instance_id') and config.get('workspace_id')):
                _settle(session, row, 'waiting_configuration', '请在研究设置中连接 RunDesk', now, 60)
                session.commit()
                return True
            active = session.exec(select(func.count()).select_from(ResearchRun).join(
                TradeEventResearch, TradeEventResearch.run_id == ResearchRun.run_id)
                .where(ResearchRun.status.in_(service.ACTIVE))).one()
            reserved = session.exec(select(func.count()).select_from(TradeEventResearch).where(
                TradeEventResearch.reserved_until > now,
                ~select(ResearchRun.run_id).where(ResearchRun.run_id == TradeEventResearch.run_id).exists())).one()
            earlier = session.exec(select(TradeEventResearch.delivery_id).where(
                TradeEventResearch.matter_id == row.matter_id, TradeEventResearch.delivery_id < row.delivery_id,
                TradeEventResearch.finished.is_(False)).limit(1)).first()
            if earlier is not None or active + reserved >= MAX_ACTIVE:
                _settle(session, row, 'queued', '等待在途研究', now, 15)
                session.commit()
                return True
            try:
                with session.begin_nested():
                    instruction = self._prepare(session, row)
            except lifecycle.ResearchConflict:
                _settle(session, row, 'skipped', '研究事项已由用户归档或删除', now)
                session.commit()
                return True
            except ValueError as exc:
                row.failures += 1
                _settle(session, row, 'retry', str(exc)[:400], now, min(900, 15 * 2 ** min(row.failures, 6)))
                session.commit()
                return True
            if instruction is None:
                _settle(session, row, 'queued', '等待该事项上一轮研究结束', now, 15)
                session.commit()
                return True
            _settle(session, row, 'processing', '正在交接本轮资料', now, 60)
            row.reserved_until = now + 60
            session.commit()
        try:
            self.runtime.enqueue(row.case_id, instruction=instruction, refresh_cutoff=True, request_run_id=row.run_id)
        except (ValueError, lifecycle.ResearchConflict) as exc:
            with Session(self.engine) as session:
                service.locked(session)
                row = session.get(TradeEventResearch, row.delivery_id)
                if session.get(ResearchRun, row.run_id) is None:
                    row.failures += 1
                    _settle(session, row, 'retry', str(exc)[:400], now, min(900, 10 * 2 ** min(row.failures, 7)))
                session.commit()
            return True
        with Session(self.engine) as session:
            service.locked(session)
            row = session.get(TradeEventResearch, row.delivery_id)
            run = session.get(ResearchRun, row.run_id)
            if run:
                _reconcile(session, row, run, now)
            session.commit()
        return True


    def _prepare(self, session, row):
        obs = session.get(FlowObservation, session.get(FlowDelivery, row.delivery_id).obs_id)
        prior = session.exec(select(TradeEventResearch.case_id).where(
            TradeEventResearch.matter_id == row.matter_id, TradeEventResearch.delivery_id < row.delivery_id)
            .order_by(TradeEventResearch.delivery_id.desc()).limit(1)).first()
        if prior:
            row.case_id = prior
        case = session.get(ResearchCase, row.case_id)
        archived = lifecycle.archive_state(session, row.case_id)
        if archived['deleted_at'] or (archived['version'] and case is None):
            raise lifecycle.ResearchConflict('研究事项已由用户归档或删除')
        strategy = dict(name='外贸周报事项跟踪', questions=QUESTIONS)
        if case is not None:
            previous = session.get(ResearchRun, case.active_run_id) if case.active_run_id else None
            if previous and previous.status in service.ACTIVE:
                return None
            sources = session.exec(select(func.count()).select_from(ResearchSource)
                                   .where(ResearchSource.case_id == case.case_id)).one()
            claims = session.exec(select(func.count()).select_from(ResearchClaim)
                                  .where(ResearchClaim.case_id == case.case_id)).one()
            # Existing case tools cap one case at 120 sources / 200 claims. Leave
            # room for the next run and preserve a frozen pointer across chapters.
            if sources >= 100 or claims >= 180:
                report = session.exec(select(ResearchReport).where(ResearchReport.case_id == case.case_id)
                                      .order_by(ResearchReport.version.desc()).limit(1)).first()
                strategy['trade_continuation'] = dict(case_id=case.case_id, report_id=report.report_id if report else '',
                    gaps=json.loads(report.gaps_json)[:8] if report else [],
                    summary=' '.join(s['body'] for s in json.loads(report.sections_json))[:1600] if report else '')
                row.case_id = 'research_' + service.digest(['trade-flow-next', case.case_id, row.run_id])[:24]
                case = session.get(ResearchCase, row.case_id)
        if case is None:
            matter = session.get(TradeResearchMatter, row.matter_id)
            title = matter.title if matter else obs.title
            service.create_case(self.engine, dict(title=title or obs.subject_id, strategy_id='policy',
                goal='持续评估本事项对中国出口的影响，按新材料核实和修正判断。'),
                fixed_case_id=row.case_id, allow_empty=True, session=session, budget_override=strategy)
            case = session.get(ResearchCase, row.case_id)
        source = _attach(session, case, obs, json.loads(obs.attributes_json))
        return _instruction(row, source)


def _report_references(session, case_id, sections, seed=None):
    refs = []
    cited = list(dict.fromkeys(key for section in sections for key in section.get('claim_ids', [])))
    if cited:
        claims = session.exec(select(ResearchClaim).where(ResearchClaim.case_id == case_id, ResearchClaim.claim_id.in_(cited))).all()
        source_ids = {ref['source_id'] for claim in claims for ref in json.loads(claim.evidence_json)}
        if source_ids:
            sources = session.exec(select(ResearchSource).where(ResearchSource.case_id == case_id, ResearchSource.source_id.in_(source_ids))
                                   .order_by(ResearchSource.source_id).limit(24))
            for source in sources:
                provenance = json.loads(source.provenance_json)
                refs.append(dict(title=source.title, source=source.kind, evidence_ref=source.source_id,
                                 version=provenance.get('version') or source.content_hash, url=source.url))
    if seed is not None:
        refs.append(dict(title=seed.title, source=seed.source, evidence_ref=seed.evidence_ref,
                         version=seed.version, url=seed.url))
    return refs


def _finding(report, sections, matter, observed_at, refs):
    return dict(matter_id=matter, case_id=report.case_id, run_id=report.run_id,
                report_id=report.report_id, title=report.title, completeness=report.completeness,
                created_at=report.created_at, observed_at=observed_at,
                summary='\n\n'.join(str(s['body']).strip() for s in sections if s.get('body'))[:2400],
                gaps=json.loads(report.gaps_json), references=refs,
                path=f'/api/research/cases/{report.case_id}/reports/{report.report_id}/download')


def _standing_findings(session, start, end, limit):
    from ..standing.action_models import StandingAction
    from ..standing.models import StandingMission

    rows = session.exec(select(ResearchReport, StandingAction)
        .select_from(StandingAction)
        .join(StandingMission, StandingMission.key == StandingAction.mission_key)
        .join(ResearchRun, ResearchRun.run_id == StandingAction.run_id)
        .join(ResearchReport, (ResearchReport.report_id == StandingAction.report_id) &
              (ResearchReport.run_id == ResearchRun.run_id) & (ResearchReport.case_id == StandingAction.case_id))
        .where(StandingMission.include_in_export_weekly.is_(True),
               StandingAction.kind == 'investigate', StandingAction.state == 'delivered',
               StandingAction.updated_at >= start, StandingAction.updated_at < end,
               ResearchReport.created_at < end, ResearchRun.status.in_(('completed', 'partial')),
               lifecycle.visible(StandingAction.case_id))
        .order_by(StandingAction.updated_at.desc(), ResearchReport.report_id).limit(limit))
    findings = []
    for report, action in rows:
        receipt = json.loads(action.result_json)
        judgment = (receipt.get('judgment') or '').strip()
        evidence = [item for item in receipt.get('evidence', ()) if item.get('report_id') == report.report_id
                    and item.get('source_id') and item.get('paragraph_id') and item.get('quote')]
        if not judgment or not evidence:
            continue
        ids = {item['source_id'] for item in evidence}
        sources = {item.source_id: item for item in session.exec(select(ResearchSource).where(
            ResearchSource.source_id.in_(ids), ResearchSource.case_id == report.case_id))}
        refs = []
        for item in evidence:
            source = sources.get(item['source_id'])
            if source:
                refs.append(dict(title=source.title, url=source.url, source=source.kind,
                                 evidence_ref=source.source_id, version=source.content_hash,
                                 paragraph_id=item['paragraph_id'], quote=item['quote']))
        if refs:
            findings.append(_finding(report, [{'body': judgment}], 'standing:' + action.key, action.updated_at, refs))
    return findings


def weekly_findings(session, start, end, limit=30):
    """Latest archived result per matter, known during the report's time window."""
    def bound(value):
        if not isinstance(value, str):
            value = value.isoformat()
        return service.timestamp(value).isoformat(timespec='seconds').replace('+00:00', 'Z')

    start, end = bound(start), bound(end)
    limit = min(100, max(1, limit))
    ranked = (select(ResearchReport.report_id.label('report_id'), TradeEventResearch.delivery_id.label('delivery_id'),
                     func.row_number().over(partition_by=TradeEventResearch.matter_id,
                         order_by=(ResearchReport.created_at.desc(), ResearchReport.version.desc())).label('rank'))
              .select_from(TradeEventResearch)
              .join(ResearchRun, ResearchRun.run_id == TradeEventResearch.run_id)
              .join(ResearchReport, ResearchReport.run_id == ResearchRun.run_id)
              .where(ResearchRun.finished_at >= start, ResearchRun.finished_at < end,
                     ResearchReport.created_at < end,
                     ResearchRun.status.in_(('completed', 'partial')), lifecycle.visible(TradeEventResearch.case_id))
              .subquery())
    rows = session.exec(select(ResearchReport, TradeEventResearch, FlowObservation)
        .select_from(ranked).join(ResearchReport, ResearchReport.report_id == ranked.c.report_id)
        .join(TradeEventResearch, TradeEventResearch.delivery_id == ranked.c.delivery_id)
        .join(FlowDelivery, FlowDelivery.id == TradeEventResearch.delivery_id)
        .join(FlowObservation, FlowObservation.id == FlowDelivery.obs_id)
        .where(ranked.c.rank == 1).order_by(ResearchReport.created_at.desc(), ResearchReport.report_id)
        .limit(limit))
    findings = []
    for report, work, obs in rows:
        sections = json.loads(report.sections_json)
        refs = _report_references(session, report.case_id, sections, obs)
        findings.append(_finding(report, sections, work.matter_id, obs.observed_at, refs))
    standing = _standing_findings(session, start, end, limit)
    if standing:
        seen = {row['report_id'] for row in findings}
        findings.extend(row for row in standing if row['report_id'] not in seen)
        findings.sort(key=lambda row: (row['created_at'], row['report_id']), reverse=True)
    return findings[:limit]

"""Small, local checkpoints for the operations dashboard. No network or archive I/O."""
from datetime import datetime, timezone
import json
import logging
from threading import Lock
from time import monotonic

from sqlalchemy import func, or_, text
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from ..attention.models import AttentionInbox, AttentionTopic
from ..causal.models import CausalInvestigation, CausalJob
from ..desk import focus_monitor
from ..desk.focus_event_models import FocusEventGraph
from ..desk.focus_models import FocusBackfill, FocusBuild, FocusCandidate, FocusLeadAdmission, FocusLeadReplay
from ..desk.models import DeskDirty, GraphPending
from ..digest.models import DailyDigestIssue
from ..event_embeddings.models import EventEmbeddingJob
from ..extraction.models import VersionReading
from ..finance.models import FinanceEdition
from ..export_weekly.models import ExportWeekJob, ExportWeekEdition, ExportWatch
from ..georisk.models import GeoriskDay
from ..history_archive.models import HistoryControl, HistoryGroup, HistoryJob, HistoryProviderCooldown
from ..intake.feeds import FEEDS
from ..intake.models import DailyRepairJob, FeedState
from ..intake.projection import IntakeProjectionCounter
from ..intake.schedule import coverage_snapshot
from ..intake.service import runtime_enabled
from ..policy_sources.models import PolicySourceJob
from ..policy_sources.service import source_status as policy_source_status
from ..digest.service import worker_enabled as digest_enabled
from ..event_embeddings.queue import enqueue_enabled
from ..semantic.daily import enabled as semantic_enabled
from ..world_radar.index_worker import enabled as index_enabled
from ..selection.ngram_enrichment import enabled as ngram_enabled
from ..selection.ngram_models import NgramTarget
from ..selection.source_models import SourcePreviewJob
from ..semantic.daily_models import SemanticMapDay
from ..semantic.models import ActionVector
from ..storage.models import RunRecord, TaskRecord, utc_now_iso
from ..trade_discovery.models import TradeDiscoveryCursor, TradeDiscoveryReplay
from ..trade_discovery.runtime import automatic_enabled as discovery_enabled
from ..trade_discovery.service import RUNNING_REPLAY
from ..trade_needs.models import TradeDataNeed
from ..trade_review.runtime import PEER as TRADE_REVIEW_PEER, automatic_polling_enabled
from ..trade_review.runtime_models import TradeReviewPeer, TradeReviewPoll
from ..world_radar.index_worker import coverage as index_coverage
from ..world_radar.models import WorldBriefEdition, WorldBriefJob

log = logging.getLogger(__name__)
# The key of an independent worker is its app.state attribute. Desk work shares
# one runtime and is identified by its actual thread entry point.
GROUPS = (
    ('intake', '数据接收与补档', (
        ('intake', 'GDELT 实时接收', '/intake'),
        ('intake_projection', 'GDELT 投影入库', '/intake'),
        ('repair', '按日补采', '/admin/daily-radar'),
        ('history_archive', '历史归档下载', '/admin/history-archive'),
        ('scheduler', '定时采集', '/profiles'),
        ('policy_source_worker', '一手政策公告', '/workbench/policy-evidence'),
        ('worker', '通用执行队列', '/tasks'),
        ('attention', 'NewsNow 榜单整理', '/radar?source=attention'),
    )),
    ('focus', '焦点跟踪', (
        ('focus_lead_loop', '候选报道扫描', '/focus'),
        ('source_content', '原文预览', '/radar?source=gdelt'),
        ('focus_preview_loop', '迟到预览补匹配', '/focus'),
        ('focus_admission_loop', '线索收录为事件', '/focus'),
        ('focus_judge_loop', '焦点相关性判定', '/focus'),
        ('focus_build_loop', '过滤图草拟', '/focus'),
        ('focus_history_loop', '历史重新匹配', '/focus'),
        ('focus_event_graph_loop', '焦点图谱重建', '/focus'),
    )),
    ('knowledge', '事件与知识处理', (
        ('index_loop', '事件雷达索引与提纲', '/knowledge'),
        ('read_loop', '规则抽取', '/knowledge'),
        ('model_loop', '模型抽取', '/knowledge'),
        ('graph_loop', '全局图投影', '/radar?source=local&view=graph&scope=global&period=all'),
        ('ngram_worker', 'GDELT 报道片段补证', '/radar?source=gdelt'),
        ('event_embeddings', '事件向量', '/radar/causes'),
        ('world_indexer', '世界事件索引', '/radar/world'),
        ('action_vectors', '进展向量', '/radar/world/semantic'),
    )),
    ('editions', '日报与态势', (
        ('digest_worker', '每日精选', '/admin/daily-radar'),
        ('finance_worker', '每日财经', '/radar/finance'),
        ('export_weekly_worker', '中国出口周报', '/workbench/export-weekly'),
        ('georisk', '地缘风险日度汇总', '/radar/georisk'),
        ('semantic_map_worker', '每日语义地图', '/radar/world/semantic'),
        ('world_brief_worker', '世界简报', '/radar/world/brief'),
    )),
    ('research', '调查与研究', (
        ('trade_discovery_worker', '贸易研究发现', '/workbench/export-discovery'),
        ('trade_observation_worker', '贸易观测复核', '/workbench/trade-research'),
        ('causal', '事件溯源', '/radar/causes'),
        ('research', 'RunDesk 研究', '/workbench'),
    )),
)
CACHE_SECONDS = 10
QUEUE_LIMIT = 100
ENABLED = {'intake': runtime_enabled, 'repair': runtime_enabled, 'digest_worker': digest_enabled,
           'semantic_map_worker': semantic_enabled, 'world_indexer': index_enabled,
           'event_embeddings': enqueue_enabled, 'ngram_worker': ngram_enabled}


def _queue(session, column, *conditions):
    # Count up to the display limit. Large queues never need an exact global count.
    keys = select(column).where(*conditions).limit(QUEUE_LIMIT + 1).subquery()
    number = session.exec(select(func.count()).select_from(keys)).one()
    return f'{QUEUE_LIMIT}+' if number > QUEUE_LIMIT else str(number)


def _latest(session, column, *conditions):
    return session.exec(select(column).where(*conditions).order_by(column.desc()).limit(1)).first() or ''


def _iso_epoch(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec='seconds') if value else ''


def _batch_time(stamp):
    if not stamp:
        return ''
    return datetime.strptime(stamp, '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc).isoformat()


def _receive(session, state, rows):
    states = list(session.exec(select(FeedState).where(FeedState.key.in_(FEEDS))))
    by_key = {feed.key: feed for feed in states}
    schedule = coverage_snapshot(session, states)
    counters = {c.key: c for c in session.exec(select(IntakeProjectionCounter)
                .where(IntakeProjectionCounter.key.in_(FEEDS)))}
    streams = []
    for key, spec in FEEDS.items():
        feed = by_key.get(key)
        data = schedule.get(key, {})
        counter = counters.get(key)
        chunk = json.loads(counter.last_chunk_json) if counter else {}
        offered = _batch_time(feed.latest_available) if feed else ''
        archived = _batch_time(data.get('latest_archived'))
        lag_minutes = None
        if archived and offered:
            lag_minutes = max(0, int((datetime.fromisoformat(offered) - datetime.fromisoformat(archived)).total_seconds() / 60))
        streams.append(dict(feed=key, label=spec['label'], enabled=feed.enabled if feed else None,
                            offered=offered, archived=archived, lag_minutes=lag_minutes,
                            contiguous=_batch_time(data.get('contiguous_through')),
                            gaps=data.get('gap_slots'), tracked=data.get('coverage_tracked', False),
                            oldest_gap=_batch_time(data.get('oldest_gap')),
                            retry=_iso_epoch(data.get('next_gap_retry') or (feed.retry_after if feed else 0)),
                            failed=bool(feed and feed.last_error),
                            projection=_batch_time(chunk.get('latest_completed_stamp')),
                            last_slice=_batch_time(chunk.get('stamp')), priority=chunk.get('priority', '')))
    rows['intake'].update(streams=streams, input=max((s['offered'] for s in streams), default=''),
                          output=max((s['archived'] for s in streams), default=''),
                          note='分流覆盖见下表', alarm=rows['intake']['alarm'] or any(s['failed'] for s in streams))
    rows['intake_projection'].update(output=max((c.updated for c in counters.values() if c.projected or c.skipped), default=''),
                                     note='本地投影片段提交时间')
    index = state.intake_projection.index_status
    if index.get('error'):
        rows['intake_projection']['note'] += ' · 调度索引等待重试'
        rows['intake_projection']['retry'] = _iso_epoch(index.get('retry_after'))
    repair = session.exec(select(DailyRepairJob.day, DailyRepairJob.status, DailyRepairJob.updated_at,
                          DailyRepairJob.last_error).order_by(DailyRepairJob.day.desc()).limit(1)).first()
    if repair:
        rows['repair'].update(input=repair.updated_at, note=f'{repair.day} · {repair.status}', alarm=bool(repair.last_error))
    active = session.exec(select(HistoryGroup.period, HistoryGroup.ready_files, HistoryGroup.total_files)
                          .where(HistoryGroup.state == 'running').limit(1)).first()
    main = session.get(HistoryJob, 'main')
    control = session.get(HistoryControl, 'archive')
    cooldown = session.get(HistoryProviderCooldown, 'gdelt')
    history = rows['history_archive']
    if main:
        history.update(note=f'{main.date_from} 至 {main.date_to} · {main.state}', alarm=history['alarm'] or bool(main.error))
    if active:
        history.update(note=f'{active.period} · 已入库 {active.ready_files}/{active.total_files} 个文件')
    transfer = state.history_archive.transfer
    if transfer:
        history['input'] = _iso_epoch(transfer.get('updated_at'))
        limit = transfer.get('live_bandwidth_limit_bps')
        if limit:
            history['note'] += f' · 实时接收期间限速 {limit // 1024} KiB/s'
    if control and control.paused:
        history['note'] = '历史下载已暂停'
    if cooldown and cooldown.resume_at > datetime.now(timezone.utc).timestamp():
        history['retry'] = _iso_epoch(cooldown.resume_at)
    run = session.exec(select(RunRecord.id, RunRecord.started_at, RunRecord.finished_at, RunRecord.status)
                       .where(RunRecord.trigger_type == 'schedule').order_by(RunRecord.id.desc()).limit(1)).first()
    if run:
        rows['scheduler'].update(input=run.started_at, output=run.finished_at if run.status == 'succeeded' else '',
                                 note=f'最近采集 #{run.id} · {run.status}', alarm=run.status == 'failed')
    rows['worker']['waiting'] = _queue(session, TaskRecord.task_id, TaskRecord.status == 'queued')
    source_checks = policy_source_status(session)
    policy = rows['policy_source_worker']
    policy.update(
        input=max((item['checked_at'] for item in source_checks), default=''),
        output=max((item['last_success'] for item in source_checks), default=''),
        waiting=_queue(session, PolicySourceJob.key, PolicySourceJob.state.in_(('queued', 'retry'))),
        alarm=policy['alarm'] or any(item['error'] for item in source_checks),
        note='定时扫描开启' if any(item['enabled'] for item in source_checks) else '手动扫描',
    )
    rows['attention'].update(waiting=_queue(session, AttentionInbox.key, AttentionInbox.state == 'pending'),
                             output=_latest(session, AttentionTopic.last_seen), note='榜单最近观测时间')


def _focus(session, state, rows):
    for key, kind in [('focus_lead_loop', focus_monitor.SCAN), ('focus_preview_loop', focus_monitor.PREVIEW)]:
        report = focus_monitor.read_meta(session, kind)
        items = report.get('focus', {})
        rows[key].update(input=report.get('last_input_at', ''),
                         output=max((v.get('last_inserted_at', '') for v in items.values()), default=''),
                         note=f"最近一批新增 {sum(v.get('inserted', 0) for v in items.values())} 条线索" if report else '')
        if items:
            watch = max(items, key=lambda key: items[key].get('last_inserted_at', ''))
            rows[key]['url'] = f'/focus/{watch}/updates'
    source = rows['source_content']
    source.update(input=state.source_content.last_discovery.get('at', ''),
                  output=_latest(session, SourcePreviewJob.updated_at, SourcePreviewJob.state == 'ready'),
                  waiting=_queue(session, SourcePreviewJob.key, SourcePreviewJob.state == 'pending'))
    failure = session.exec(select(SourcePreviewJob.error_kind, SourcePreviewJob.updated_at)
                           .where(SourcePreviewJob.state == 'unavailable')
                           .order_by(SourcePreviewJob.updated_at.desc()).limit(1)).first()
    if failure:
        source.update(note=f'最近不可读原因 · {failure.error_kind}', incident_at=failure.updated_at)
    rows['focus_build_loop']['waiting'] = _queue(session, FocusBuild.key, FocusBuild.status == 'pending')
    rows['focus_history_loop']['waiting'] = _queue(session, FocusBackfill.watch, FocusBackfill.status.in_(('pending','running')))
    replays = _queue(session, FocusLeadReplay.watch, FocusLeadReplay.status.in_(('pending', 'running')))
    rows['focus_history_loop']['note'] = f'待匹配线索任务 {replays} 个，等待列为事件回扫任务'
    rows['focus_judge_loop']['waiting'] = _queue(session, FocusCandidate.key, FocusCandidate.status == 'pending')
    rows['focus_event_graph_loop']['waiting'] = _queue(session, FocusEventGraph.watch, FocusEventGraph.state == 'queued')
    rows['focus_admission_loop']['waiting'] = _queue(session, FocusLeadAdmission.lead, FocusLeadAdmission.state == 'pending')
    row = session.exec(select(FocusLeadAdmission.updated, FocusLeadAdmission.watch)
                       .where(FocusLeadAdmission.state == 'admitted')
                       .order_by(FocusLeadAdmission.updated.desc()).limit(1)).first()
    held = session.exec(select(FocusLeadAdmission.updated, FocusLeadAdmission.reason)
                        .where(FocusLeadAdmission.state == 'held')
                        .order_by(FocusLeadAdmission.updated.desc()).limit(1)).first()
    if held:
        rows['focus_admission_loop'].update(incident_at=held.updated, incident='最近暂缓 · ' + held.reason)
    if row:
        rows['focus_admission_loop'].update(output=row.updated, note='最近一次线索收录', url=f'/focus/{row.watch}/updates')


def _knowledge(session, state, rows):
    rows['index_loop']['waiting'] = _queue(session, DeskDirty.key)
    for key, statuses in [('read_loop', ('baseline','focus_baseline')), ('model_loop', ('model_queued',))]:
        rows[key]['waiting'] = _queue(session, VersionReading.version_id, VersionReading.state.in_(statuses))
    rows['graph_loop'].update(waiting=_queue(session, GraphPending.key, GraphPending.token != GraphPending.written),
                              heartbeat=state.desk.graph.last_ok)
    rows['ngram_worker'].update(output=_latest(session, NgramTarget.observed_at, NgramTarget.state == 'ready'),
                                waiting=_queue(session, NgramTarget.key, NgramTarget.state == 'pending'))
    rows['event_embeddings']['waiting'] = _queue(session, EventEmbeddingJob.event_key, EventEmbeddingJob.state == 'pending')
    world = index_coverage(session, state.world_indexer)
    rows['world_indexer'].update(input=world['updated_at'], note=f"实时已索引 {world['live_indexed']} 次，历史已索引 {world['indexed']} 次")
    rows['action_vectors']['waiting'] = _queue(session, ActionVector.action_id, ActionVector.state == 'pending')


def _editions(session, state, rows):
    # Read only metadata for the latest issue by calendar day, including failed
    # or building issues. Large edition JSON and map vectors stay in storage.
    for key, day, status, published, error in (
        ('digest_worker', DailyDigestIssue.day, DailyDigestIssue.status, DailyDigestIssue.generated_at, DailyDigestIssue.error),
        ('finance_worker', FinanceEdition.day, FinanceEdition.state, FinanceEdition.published, FinanceEdition.error),
        ('semantic_map_worker', SemanticMapDay.day, SemanticMapDay.state, SemanticMapDay.generated_at, SemanticMapDay.error),
    ):
        item = session.exec(select(day, status, published, error).order_by(day.desc()).limit(1)).first()
        if item:
            rows[key].update(output=item[2], note=f'{item[0]} · {item[1]}', alarm=bool(item[3]))
    brief = session.exec(select(WorldBriefEdition.day, WorldBriefEdition.revision, WorldBriefEdition.published_at)
                         .order_by(WorldBriefEdition.day.desc(), WorldBriefEdition.revision.desc()).limit(1)).first()
    if brief:
        rows['world_brief_worker'].update(output=brief.published_at, note=f'{brief.day} · 第 {brief.revision} 版')
    rows['world_brief_worker']['waiting'] = _queue(session, WorldBriefJob.day, WorldBriefJob.state == 'queued')
    report = session.exec(select(ExportWeekEdition.week, ExportWeekEdition.revision, ExportWeekEdition.published)
        .order_by(ExportWeekEdition.week.desc(), ExportWeekEdition.revision.desc()).limit(1)).first()
    weekly = rows['export_weekly_worker']
    if report:
        weekly.update(output=report.published, note=f'{report.week} · 第 {report.revision} 版')
    weekly['waiting'] = _queue(session, ExportWeekJob.week, ExportWeekJob.state.in_(('queued','retry')))
    outstanding = _queue(session, ExportWatch.key, ExportWatch.active.is_(True),
                         ExportWatch.due <= datetime.now(timezone.utc).timestamp())
    weekly['note'] = (weekly.get('note','') + f' · 到期复查 {outstanding} 项').strip(' ·')
    weekly['alarm'] = (_queue(session, ExportWeekJob.week, ExportWeekJob.state == 'error') != '0' or
                       _queue(session, ExportWatch.key, ExportWatch.active.is_(True), ExportWatch.failures > 0) != '0')
    cfg = state.georisk._config
    if cfg:
        risk = session.exec(select(GeoriskDay.day, GeoriskDay.available_batches, GeoriskDay.archived_batches,
                            GeoriskDay.updated_at).where(GeoriskDay.config_key == cfg)
                            .order_by(GeoriskDay.day.desc()).limit(1)).first()
        if risk:
            rows['georisk'].update(output=risk.updated_at, note=f'{risk.day} · 已分析 {risk.available_batches}/{risk.archived_batches} 批')


def _research(session, state, rows):
    from ..research.models import ResearchActivity, ResearchRun
    discovery = rows['trade_discovery_worker']
    status = state.trade_discovery_worker
    cursor_scope = TradeDiscoveryCursor.config_key == status.active_config
    replay_scope = TradeDiscoveryReplay.config_key == status.active_config
    discovery.update(output=_latest(session, TradeDiscoveryCursor.updated_at, cursor_scope),
                     waiting=_queue(session, TradeDiscoveryReplay.key,
                                    replay_scope, TradeDiscoveryReplay.state.in_(RUNNING_REPLAY)),
                     alarm=discovery['alarm'] or bool(_latest(session, TradeDiscoveryReplay.error,
                                      replay_scope, TradeDiscoveryReplay.state.in_(RUNNING_REPLAY))),
                     note=status.last_error or ('持续发现与重扫' if discovery_enabled() else '仅按需重扫'))
    poll = rows['trade_observation_worker']
    if automatic_polling_enabled():
        peer = session.get(TradeReviewPeer, TRADE_REVIEW_PEER)
        pending = (select(TradeDataNeed.key).outerjoin(TradeReviewPoll, TradeReviewPoll.need_id == TradeDataNeed.key)
                   .where(TradeDataNeed.active.is_(True), or_(TradeReviewPoll.need_id.is_(None),
                          TradeReviewPoll.need_revision != TradeDataNeed.updated_at,
                          TradeReviewPoll.due_at <= datetime.now(timezone.utc).timestamp())))
        poll.update(output=peer.last_success if peer else '', waiting=_queue(session, TradeDataNeed.key,
                    TradeDataNeed.key.in_(pending)), note=state.trade_observation_worker.last_error or '检查已登记的观测需求',
                    retry=_iso_epoch(peer.cooldown_until) if peer else '')
    else:
        poll.update(process='disabled', note='仅按需复核')
    rows['causal'].update(input=_latest(session, CausalInvestigation.updated_at),
                          waiting=_queue(session, CausalJob.node_key, CausalJob.state == 'pending'))
    activity = session.exec(select(ResearchActivity.created_at, ResearchActivity.kind)
                            .order_by(ResearchActivity.id.desc()).limit(1)).first()
    rows['research']['waiting'] = _queue(session, ResearchRun.run_id, ResearchRun.status == 'queued')
    if activity:
        rows['research'].update(input=activity.created_at, note=f'最近研究记录 · {activity.kind}')


def _process(state, key):
    desk = state.desk
    if key.endswith('_loop'):
        thread = next((t for t in desk.threads if t.name == 'desk-' + key), None)
        worker = desk.graph if key == 'graph_loop' else desk
    else:
        worker = getattr(state, 'intake' if key == 'repair' else key)
        thread = getattr(worker, 'thread', None) or getattr(worker, '_thread', None)
    running = bool(thread and thread.is_alive())
    enabled = ENABLED[key]() if not running and key in ENABLED else getattr(worker, 'enabled', None)
    status = 'running' if running else 'disabled' if enabled is False else 'stopped'
    error = any(getattr(worker, field, '') for field in ('last_error', 'status_error', 'error', 'error_type'))
    if key == 'graph_loop' and not worker.url:
        status, error = 'disabled', False
    data = dict(process=status, alarm=error, heartbeat='', input='', output='', note='', waiting=None)
    for target, name in [('focus_lead_loop', 'focus_scan_pulse'), ('focus_preview_loop', 'focus_preview_pulse'),
                         ('focus_admission_loop', 'focus_admission_pulse')]:
        if key == target:
            pulse = getattr(desk, name, None)
            if pulse:
                info = pulse.snapshot()
                data.update(heartbeat=max(info['started_at'], info['finished_at'], info['phase_at']),
                            alarm=bool(info['error']), failures=info['failures'])
    return data


class OperationsOverview:
    """One small snapshot per application instance, shared by HTML and JSON."""
    def __init__(self, engine, state):
        self.engine, self.state = engine, state
        self._lock = Lock()
        self._expires = 0
        self._cached = None

    def snapshot(self):
        with self._lock:
            if self._cached and monotonic() < self._expires:
                return self._cached
            rows = {key: dict(key=key, label=label, url=url, **_process(self.state, key))
                    for _, _, group in GROUPS for key, label, url in group}
            readers = dict(intake=_receive, focus=_focus, knowledge=_knowledge, editions=_editions, research=_research)
            result = []
            with Session(self.engine) as session:
                try:
                    session.connection()
                    failed_connection = False
                except SQLAlchemyError as exc:
                    log.warning('Operations database unavailable (%s)', type(exc).__name__)
                    failed_connection = True
                for key, label, group in GROUPS:
                    problem = failed_connection
                    if not problem:
                        try:
                            if self.engine.dialect.name == 'postgresql':
                                session.execute(text("SET LOCAL statement_timeout = '800ms'"))
                            readers[key](session, self.state, rows)
                        except (SQLAlchemyError, ValueError, TypeError, KeyError) as exc:
                            log.warning('Operations overview %s deferred (%s)', key, type(exc).__name__)
                            session.rollback()
                            problem = True
                            failed_connection = getattr(exc, 'connection_invalidated', False)
                    result.append(dict(key=key, label=label, unavailable=problem, rows=[rows[t[0]] for t in group]))
            self._cached = dict(checked_at=utc_now_iso(), groups=result)
            self._expires = monotonic() + CACHE_SECONDS
            return self._cached

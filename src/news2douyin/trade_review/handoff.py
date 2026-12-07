"""Open an evidence-bound research case and optionally queue its first RunDesk run."""
import json
import re
from urllib.parse import urlencode

from sqlmodel import Session, select

from ..policy_sources.models import PolicySourceVersion
from ..research import lifecycle
from ..research import service as research
from ..research.models import ResearchCase, ResearchRun
from ..selection.source_content import source_url
from .handoff_models import TradeMatterResearchHandoff


QUESTIONS = [
    '核对政策或报道原文、对象、实施或修订时间，区分原文记载、各方说法和待核假设。',
    '按同一来源、地区、税目版本、期间及单位核对统计值，再解释同比、同季和市场对照可支持的判断。',
    '列出竞争解释、可区分它们的证据和目前仍缺少的观测。仅有前后两个数值时作描述性比较。',
]
OFFICIAL_QUOTE_KINDS = {'policy_notice', 'policy_attachment', 'policy_goods', 'policy_archive'}
PACKET_FRAGMENT_SIZE = 60_000
MAX_QUOTED_SOURCES = 24
MAX_OBSERVATION_SOURCES = 72


def _matter_path(matter_id, snapshot_id):
    return '/workbench/trade-research?' + urlencode({'matter': matter_id, 'snapshot': snapshot_id})


def _view(row):
    return dict(case_id=row.case_id, matter_id=row.matter_id, snapshot_id=row.snapshot_id,
                path=_matter_path(row.matter_id, row.snapshot_id), case_path='/research/'+row.case_id,
                created_at=row.created_at)


def case_link(session, case_id):
    row = session.get(TradeMatterResearchHandoff, case_id)
    return _view(row) if row else None


def case_links(session, matter_id):
    stmt = (select(TradeMatterResearchHandoff).join(
        ResearchCase, ResearchCase.case_id == TradeMatterResearchHandoff.case_id)
        .where(TradeMatterResearchHandoff.matter_id == matter_id, lifecycle.visible(ResearchCase.case_id))
        .order_by(TradeMatterResearchHandoff.created_at.desc(), TradeMatterResearchHandoff.case_id.desc())
        .limit(30))
    return [_view(row) for row in session.exec(stmt)]


def _add_packet_index(session, case, packet, identity):
    """Make the whole frozen packet pageable through the existing case-scoped MCP."""
    serialized = research.dump(packet)
    parts = [serialized[i:i+PACKET_FRAGMENT_SIZE] for i in range(0, len(serialized), PACKET_FRAGMENT_SIZE)]
    rows = []
    for n, part in enumerate(parts, start=1):
        if len(parts) == 1:
            text = part
        else:
            # JSON-encode the fragment so meaningful whitespace at a split survives source normalization.
            text = research.dump({'fragment': n, 'fragments': len(parts), 'json_fragment': part})
        item = research.add_source(session, case, title=f'事项冻结证据包 {n}/{len(parts)}',
                                   url=identity['source_path'], text=text, kind='search_snippet',
                                   provenance={**identity, 'purpose': 'trade_review_packet', 'fragment': n,
                                               'fragments': len(parts)})
        rows.append(item.source_id)
    return rows


def _add_quotes(session, case, items, identity):
    rows = []
    preferred = sorted(items, key=lambda item: item['kind'] not in OFFICIAL_QUOTE_KINDS)
    for item in preferred:
        if len(rows) >= MAX_QUOTED_SOURCES:
            break
        title = item['label']
        quote = item['quote'].strip()
        if not quote and item['kind'] == 'policy_archive' and item.get('sha256'):
            archived = session.get(PolicySourceVersion, item['version'])
            if archived and archived.sha256 == item['sha256']:
                quote = archived.body[:24_000].strip()
        if not quote:
            continue
        # Archived government excerpts identify published wording; other materials need this round's
        # original-source check and remain ineligible for direct claims.
        official = item['kind'] in OFFICIAL_QUOTE_KINDS and bool(item.get('sha256'))
        source = research.add_source(
            session, case, title=title, url=source_url(item['url']) or '', text=quote,
            kind='policy_excerpt' if official else 'search_snippet',
            provenance={**identity, 'purpose': 'policy_evidence' if official else 'reported_lead',
                        'evidence_id': item['id'], 'original_kind': item['kind'], 'reported_url': item['url'],
                        'version': item['version'], 'sha256': item.get('sha256', ''),
                        'evidence_path': item.get('source_path', ''), 'observed_at': item['observed_at'],
                        'requires_original_text': not official})
        rows.append(source.source_id)
    return rows


def _add_observations(session, case, items, identity):
    rows = []
    for item in items:
        if len(rows) >= MAX_OBSERVATION_SOURCES:
            break
        payload = item['payload']
        coverage = payload.get('coverage', {})
        evidence = payload.get('evidence', {})
        value = payload.get('value')
        if not (type(value) in (int, float) and coverage.get('local') == 'verified'
                and coverage.get('record') == 'present' and evidence.get('revision') and evidence.get('files')):
            continue
        query = payload['query']
        title = f"贸易观测 · {query['period']} · {query['source']} · {query['cmd_code']}"
        line = (f"{query['period']} | {query['metric']} | {query['reporter_code']}→{query['partner_code']} | "
                f"{query['flow_code']} | {query['classification_code']} {query['cmd_code']} | "
                f"{value} {payload['unit']}")
        source = research.add_source(
            session, case, title=title, url='', text=line+'\n'+research.dump(payload), kind='trade_observation',
            provenance={**identity, 'purpose': 'verified_trade_observation', 'need_id': item['need_id'],
                        'observation_version': item['version'], 'fingerprint': item['fingerprint'],
                        'observed_at': item['observed_at'], 'source_revision': evidence['revision'],
                        'files': evidence['files']})
        rows.append(source.source_id)
    return rows


def _initialize_sources(session, case, packet):
    matter_id, snapshot_id = packet['matter']['id'], packet['snapshot_id']
    identity = {'matter_id': matter_id, 'snapshot_id': snapshot_id, 'as_of': packet['as_of'],
                'source_path': _matter_path(matter_id, snapshot_id)}
    sources = dict(
        packet_sources=_add_packet_index(session, case, packet, identity),
        quote_sources=_add_quotes(session, case, packet['evidence'], identity),
        observation_sources=_add_observations(session, case, packet['observations'], identity),
    )
    strategy = json.loads(case.strategy_json)
    strategy['trade_review'] = {**identity, **sources}
    case.strategy_json = research.dump(strategy)


def _instruction(matter_id, snapshot_id):
    return (f'研读冻结事项 {matter_id}，证据版本 {snapshot_id}。'
            '从 research_get_case 的 strategy.trade_review 查看引用编号。'
            '用 research_read_source(source_id) 核对有出处的政策段落与统计，冻结包和转述只用于定位。'
            '列出证据所支持的判断、其他可能解释及下一步需要的资料。'
            '同比、同季及市场对照是描述性观测，只能用一致口径比较。'
            '核对修订和未知覆盖，保留零值，涉及后续材料时明确其取得时间。')


def open_case(engine, runtime, packet, *, launch=False):
    """Freeze the shared packet, reuse its case, and launch only on explicit request."""
    from . import service

    matter_id, snapshot_id = packet['matter']['id'], packet['snapshot_id']
    if not matter_id or not re.fullmatch(r'[a-f0-9]{64}', snapshot_id):
        raise ValueError('事项证据版本无效')
    case_id = 'research_' + research.digest(['trade-review', matter_id, snapshot_id])[:24]
    response = dict(case_id=case_id, matter_id=matter_id, snapshot_id=snapshot_id,
                    path='/research/'+case_id, run_id='', status='draft', error='')
    with Session(engine, expire_on_commit=False) as session:
        research.locked(session)
        service.pin_packet(session, packet)
        session.flush()
        packet = service.pinned_packet(session, matter_id, snapshot_id)
        if packet is None:
            raise ValueError('研究证据版本未能保存')
        case = session.get(ResearchCase, case_id)
        if case is None:
            research.create_case(engine, dict(title=packet['matter']['title'], cutoff=packet['as_of'],
                goal='核查该贸易研究事项的冻结政策证据和贸易统计。分别解释事实、假设与待核问题，说明观测口径与局限。'),
                fixed_case_id=case_id, allow_empty=True, session=session,
                budget_override=dict(name='贸易研究事项深度研究', questions=QUESTIONS))
            case = research.require_case(session, case_id)
            _initialize_sources(session, case, packet)
            if session.get(TradeMatterResearchHandoff, case_id) is None:
                session.add(TradeMatterResearchHandoff(case_id=case_id, matter_id=matter_id, snapshot_id=snapshot_id))
            research.activity(session, case_id, 'trade_review_snapshot', f'已保存研究事项 {matter_id} 的冻结证据版本 {snapshot_id}。')
        archive = lifecycle.archive_state(session, case_id)
        if archive['deleted_at']:
            raise ValueError('该证据版本对应的研究已归档，请先从回收站恢复')
        saved = session.get(ResearchRun, case.active_run_id) if case.active_run_id else None
        request_run = 'rrun_' + research.digest(['trade-review', case_id, archive['version']])[:24]
        session.commit()

    if saved:
        return dict(response, run_id=saved.run_id, status=saved.status)
    if launch:
        if runtime is None:
            return dict(response, error='请在研究设置中配置 RunDesk')
        try:
            run = runtime.enqueue(case_id, instruction=_instruction(matter_id, snapshot_id), request_run_id=request_run)
        except ValueError as exc:
            return dict(response, error=str(exc))
        return dict(response, run_id=run['run_id'], status=run['status'])
    return response

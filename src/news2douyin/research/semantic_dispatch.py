"""Freeze a semantic-map selection and queue one user-initiated RunDesk research case."""
import json
import re
from datetime import date, datetime

from sqlmodel import Session

from ..digest.calendar import BEIJING
from ..selection.source_content import source_url
from . import service
from .models import ResearchCase, ResearchRun


QUESTIONS = [
    '逐项核对用户关注的主体、动作、地点及各自来源，区分直接记载、转述和否认。',
    '按发生时间梳理同一事件的前后进展，单列相近但不同的事件、冲突证据与待查事项。',
]
SOURCE_FIELDS = ('progress_key', 'reference_id', 'article_key', 'revision', 'published_at', 'path')
ACTION_FIELDS = ('action_id', 'progress_key', 'story_id', 'title', 'day', 'occurred_on', 'country',
                 'place', 'category', 'actors')


def _freeze(session, case, action_ids):
    from ..semantic.explore import action_detail

    items = []
    for key in action_ids:
        action = action_detail(session, key, limit=8)
        item = {field: action.get(field) for field in ACTION_FIELDS}
        item['sources'] = []
        item['sources_more'] = action['sources_more']
        for ref in action['sources']:
            url = source_url(ref.get('url'))
            title = ref.get('title') or action['title']
            if not url or not title:
                continue
            excerpt = ref.get('excerpt') or ''
            kind = ref.get('kind')
            is_original = bool(excerpt.strip()) and kind in ('archived', 'publisher')
            provenance = {field: ref.get(field) for field in SOURCE_FIELDS}
            provenance.update(action_id=key, kind=kind, requires_original_text=not is_original)
            source = service.add_source(session, case, title=title, url=url, text=excerpt or title,
                kind='semantic_excerpt' if is_original else 'search_snippet',
                published_at=ref.get('published_at') or '', provenance=provenance)
            # One report may be evidence for several actions. Keep each link, even when
            # add_source deduplicates an identical excerpt in the research case.
            item['sources'].append(dict(source_id=source.source_id, **provenance))
        items.append(item)
    return items


def _instruction(selection):
    # Send a compact index in the initial turn. Even if the agent's MCP client
    # truncates get_case, every selected source can be paged by ID individually.
    lines = [selection['query'], f"首次收录窗口 {selection['start_day']} 至 {selection['end_day']}。",
             '先从 research_get_case 核对已选进展，再用 research_read_source(source_id) 查看原文。'
             '下列每行依次为行动编号及其资料编号，资料中的 search_snippet 仅用于寻找原文。']
    if selection.get('search_query'):
        lines.insert(1, '原始地图检索词：' + selection['search_query'])
    for item in selection['items']:
        refs = ' '.join(ref['source_id'] for ref in item['sources'])
        lines.append(f"{item['action_id']} {refs or '暂无可读来源'}")
    return '\n'.join(lines)


def start(engine, runtime, *, query, action_ids, start_day, end_day, request_id, anchor_id='', search_query=''):
    """User POST only. Retries reuse the frozen case even when its original rows change."""
    query = query.strip()
    search_query = search_query.strip()
    if not query or len(query) > 600 or not re.fullmatch(r'[A-Za-z0-9_-]{8,96}', request_id):
        raise ValueError('请提供研究问题（最多 600 字）及有效请求编号')
    if not 1 <= len(action_ids) <= 8 or any(not key or len(key) > 256 for key in action_ids) or len(anchor_id) > 256:
        raise ValueError('请选择 1 至 8 项进展')
    if len(search_query) > 600:
        raise ValueError('原始地图检索词最多 600 字')
    lower, upper = date.fromisoformat(start_day), date.fromisoformat(end_day)
    if (str(lower) != start_day or str(upper) != end_day or lower.year < 1979
            or not 0 <= (upper - lower).days <= 6 or upper > datetime.now(BEIJING).date()):
        raise ValueError('请选择截至今天、最多七天的检索窗口')

    action_ids = sorted(set(action_ids))
    selection = dict(query=query, action_ids=action_ids, anchor_id=anchor_id, start_day=start_day, end_day=end_day)
    if search_query:
        selection['search_query'] = search_query
    receipt = service.digest(['semantic-map', selection])
    case_id, run_id = 'research_' + receipt[:24], 'rrun_' + receipt[:24]
    path = '/research/' + case_id

    with Session(engine, expire_on_commit=False) as session:
        service.locked(session)
        case = session.get(ResearchCase, case_id)
        if case is None:
            goal = (f'从语义地图继续调查以下用户问题。\n{query}\n'
                    '从 research_get_case 返回的 strategy.semantic_selection 读取已选行动、资料和地图日期。'
                    '日期范围表示首次收录窗口；可按研究需要追查更早的历史或之后的发展，注明实际发生及发表日期。'
                    '先读已有出处，再针对缺口补查；地图邻近只能提出线索。')
            service.create_case(engine, dict(title='地图研究 · ' + query[:160], goal=goal),
                fixed_case_id=case_id, allow_empty=True, session=session,
                budget_override=dict(name='语义地图深入调查', questions=QUESTIONS))
            case = service.require_case(session, case_id)
            keys = list(dict.fromkeys(([anchor_id] if anchor_id else []) + action_ids))
            snapshot = json.loads(case.strategy_json)
            snapshot['semantic_selection'] = dict(selection, request_id=request_id, sources_per_action_limit=8,
                                                   items=_freeze(session, case, keys))
            case.strategy_json = service.dump(snapshot)
            session.add(case)
        # Looking up the saved first run before re-enqueue allows the user to reopen the
        # result even after RunDesk settings change. Explicit continuations live in /research.
        saved = session.get(ResearchRun, case.active_run_id) if case.active_run_id else None
        if not saved:
            instruction = _instruction(json.loads(case.strategy_json)['semantic_selection'])
        session.commit()

    if saved:
        return dict(case_id=case_id, run_id=saved.run_id, status=saved.status, path=path)
    try:
        run = runtime.enqueue(case_id, instruction=instruction, request_run_id=run_id)
    except ValueError as exc:
        return dict(case_id=case_id, run_id='', status='draft', path=path, error=str(exc))
    return dict(case_id=case_id, run_id=run['run_id'], status=run['status'], path=path)

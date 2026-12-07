"""Review evidence-linked export hypotheses in the research workbench."""

from datetime import datetime
import re
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import Form, HTTPException, Path, Query, Request
from fastapi.responses import RedirectResponse
from sqlmodel import Session

from ..digest.calendar import BEIJING
from ..export_weekly.trade import market_label
from ..selection.source_content import source_url
from ..trade_discovery import config, runtime, service
from ..trade_needs.models import TradeResearchMatter
from .policy_sources import PAGE as POLICY_PAGE
from .research import same_origin


PAGE = '/workbench/export-discovery'
KEY = r'^[a-zA-Z0-9][a-zA-Z0-9_.~-]{0,127}$'
KEY_OR_EMPTY = r'^(?:[a-zA-Z0-9][a-zA-Z0-9_.~-]{0,127})?$'
DAY = r'^\d{4}-\d{2}-\d{2}$'
CandidateKey = Annotated[str, Path(pattern=KEY)]
View = Literal['active', 'accepted', 'dismissed', 'compare']
TABS = {'active': '待核线索', 'accepted': '已登记', 'dismissed': '已退回', 'compare': '新旧模型对照'}
STATES = {'candidate': '待核线索', 'accepted': '已登记', 'dismissed': '已退回'}
DECISIONS = {'accept': '登记研究事项', 'dismiss': '退回线索', 'reopen': '重新打开线索'}
MECHANISMS = {'direct_trade_policy': '直接政策影响', 'third_country_substitution': '第三国替代机会',
              'legacy_weekly': '原周报线索'}
COMPARISONS = {'new_only': '新模型发现', 'legacy_only': '原规则发现', 'both': '两种方案均发现', 'neither': '两种方案均未发现'}
REPLAY_STATES = {'queued': '待扫描', 'scanning': '登记材料中', 'evaluating': '按模型筛选中',
                 'done': '已完成', 'error': '扫描失败'}
MODES = {'new': '新模型', 'shadow': '新旧模型并行对照', 'legacy': '原周报规则'}


def archive_url(evidence):
    version = str(evidence.get('version') or '')
    if evidence.get('kind') in {'policy_notice', 'policy_attachment'} and re.fullmatch(KEY, version):
        return f'{POLICY_PAGE}/versions/{version}'
    return ''


def region_label(value):
    code = value.lower().removeprefix('country:') if isinstance(value, str) else ''
    if code == 'eu':
        return '欧盟'
    return market_label(code) if re.fullmatch(r'[a-z]{2}', code) else value


def _notice_link(view, candidate='', **params):
    if candidate:
        params['candidate'] = candidate
    return PAGE + '?' + urlencode({'view': view, **params})


def _settings():
    try:
        return config.load_settings()
    except ValueError as exc:
        raise HTTPException(409, str(exc)[:400]) from None


def register(app, engine, render):
    @app.get(PAGE)
    def page(view: View = 'active', candidate: str = Query('', pattern=KEY_OR_EMPTY),
             offset: int = Query(0, ge=0, le=100000), queued: bool = False, saved: bool = False):
        try:
            settings = _settings()
        except HTTPException as exc:
            return render('export_discovery.html', active='workbench', settings=None, error=exc.detail)
        with Session(engine) as session:
            dashboard = service.dashboard(session, settings, view=view, offset=offset) if not candidate else None
            chosen = service.details(session, candidate, settings) if candidate else None
            matter = chosen['matter_id'] if chosen and session.get(TradeResearchMatter, chosen['matter_id']) else ''
        if candidate and chosen is None:
            raise HTTPException(404, '此出口线索不存在')
        page_size = service.PAGE_SIZE
        notice = '历史复跑已登记，可查看扫描进度。' if queued else '审核记录已保存。' if saved else ''
        return render(
            'export_discovery.html', active='workbench', path=PAGE, view=view, settings=settings, dashboard=dashboard,
            selected=chosen, matter=matter, tabs=TABS, states=STATES, decisions=DECISIONS, mechanisms=MECHANISMS,
            comparison_states=COMPARISONS, replay_states=REPLAY_STATES, modes=MODES,
            automatic=runtime.automatic_enabled(), max_replay_days=service.MAX_REPLAY_DAYS,
            scan_error=getattr(app.state.trade_discovery_worker, 'last_error', ''),
            archive_url=archive_url, original_url=source_url, region_label=region_label,
            candidate_url=_notice_link, today=datetime.now(BEIJING).date().isoformat(), notice=notice,
            previous=_notice_link(view, offset=max(0, offset - page_size)) if dashboard and offset else '',
            following=_notice_link(view, offset=offset + page_size)
            if dashboard and offset + page_size < dashboard['total'] else '',
        )

    @app.post(PAGE + '/replay')
    def replay(request: Request, start: str = Form(pattern=DAY), end: str = Form(pattern=DAY)):
        same_origin(request)
        settings = _settings()
        try:
            with Session(engine) as session:
                service.queue_replay(session, settings, start, end)
                session.commit()
        except ValueError as exc:
            raise HTTPException(422, str(exc)[:400]) from None
        app.state.trade_discovery_worker.wake()
        return RedirectResponse(_notice_link('active', queued=1) + '#scans', 303)

    @app.post(PAGE + '/{candidate_id}/decision')
    def review(request: Request, candidate_id: CandidateKey, decision: Literal['accept', 'dismiss', 'reopen'] = Form(),
               note: str = Form(min_length=1, max_length=1200), expected_revision: int = Form(ge=1), view: View = Form('active')):
        same_origin(request)
        settings = _settings()
        try:
            with Session(engine) as session:
                service.review(session, candidate_id, settings, decision=decision, note=note,
                               expected_revision=expected_revision)
                session.commit()
        except service.ReviewConflict as exc:
            raise HTTPException(409, str(exc)[:400]) from None
        except LookupError:
            raise HTTPException(404, '此出口线索不存在') from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)[:400]) from None
        return RedirectResponse(_notice_link(view, candidate_id, saved=1), 303)

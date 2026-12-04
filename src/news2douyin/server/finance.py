"""Daily finance and the shared library of institutional research sources."""

from datetime import datetime
from urllib.parse import urlencode

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlmodel import Session, select

from ..digest.calendar import BEIJING
from ..finance import runtime, service
from ..finance.feeds import FEEDS, REPORTS
from ..finance.models import FinanceDocument, FinanceEdition, FinanceFeed
from ..finance.policy import SOURCES, VIEWS
from ..research import lifecycle
from ..research import service as research
from ..research.models import ResearchRun
from ..storage.utils import loads
from ..workbench.service import candidate_material
from .research import call, same_origin
from .semantic_map import _day

PAGE = '/radar/finance'
LIBRARY = '/research/materials'
RESEARCH = '/research/finance-source'
PIN = LIBRARY + '/pin'
GOAL = ('核对这条线索的原文、日期与事实，补充重要背景和独立来源。'
        '把已证实的事实、机构观点、可能的传导机制和证据缺口分别列出。')


def _post(request):
    same_origin(request)
    if request.headers.get('sec-fetch-site') == 'cross-site':
        raise HTTPException(403, '跨来源请求被拒绝')


def _case_for_attachment(session, key):
    case = research.require_case(session, key)
    if lifecycle.archive_state(session, key)['deleted_at']:
        raise KeyError('研究课题已归档')
    return case


def _item(session, key):
    return call(service.resolve_item, session, key)


def register(app, engine, storage_root, render):
    @app.get(PAGE)
    def daily(day: str = Query('', max_length=10), view: str = Query('trade', max_length=20)):
        today = datetime.now(BEIJING).date()
        selected = _day(day, today) if day else today.isoformat()
        if view not in VIEWS:
            raise HTTPException(422, '未知财经视图')
        with Session(engine, expire_on_commit=False) as session:
            row = session.get(FinanceEdition, selected)
            result = loads(row.payload, {}) if row else {}
            status = {state.key: state for state in session.exec(select(FinanceFeed))}
            docs = [doc for key in result.get('reports', []) if (doc := session.get(FinanceDocument, key))]
        cards = result.get('cards', {})
        order = result.get('order', {})
        return render('daily_finance.html', active='radar', day=selected, today=today.isoformat(),
                      views=VIEWS, view=view, labels=SOURCES, edition=row,
                      items=[cards[key] for key in order.get(view, [])], order=order, reports=docs,
                      stats=result.get('stats', {}), enabled=runtime.auto_enabled(), feeds=FEEDS, status=status)

    @app.post(PAGE)
    def generate(request: Request, day: str = Form(..., min_length=10, max_length=10),
                 view: str = Form('trade', max_length=20)):
        _post(request)
        selected = _day(day, datetime.now(BEIJING).date())
        runtime.request(engine, selected)
        app.state.finance_worker.wake()
        return RedirectResponse(PAGE + '?' + urlencode({'day': selected, 'view': view if view in VIEWS else 'trade'}), 303)

    @app.get(LIBRARY)
    def materials(q: str = Query('', max_length=200), institution: str = Query('', max_length=20),
                  case_id: str = Query('', max_length=160), offset: int = Query(0, ge=0)):
        if institution and institution not in REPORTS:
            raise HTTPException(422, '未知报告机构')
        with Session(engine, expire_on_commit=False) as session:
            case = call(_case_for_attachment, session, case_id) if case_id else None
            revision = (select(FinanceDocument.identity, func.max(FinanceDocument.revision).label('revision'))
                        .where(FinanceDocument.feed.in_(REPORTS)).group_by(FinanceDocument.identity).subquery())
            query = select(FinanceDocument).join(revision, (FinanceDocument.identity == revision.c.identity)
                                                & (FinanceDocument.revision == revision.c.revision))
            if institution:
                query = query.where(FinanceDocument.feed == institution)
            if q.strip():
                query = query.where(FinanceDocument.title.ilike('%' + q.strip().replace('!', '!!')
                                          .replace('%', '!%').replace('_', '!_') + '%', escape='!'))
            docs = list(session.exec(query.order_by(FinanceDocument.observed_at.desc(), FinanceDocument.key)
                                    .offset(offset).limit(41)))
        return render('finance_materials.html', active='workbench', labels=SOURCES, reports=docs[:40],
                      institutions=REPORTS, institution=institution, q=q, case=case, offset=offset,
                      has_more=len(docs) > 40)

    @app.post(PIN)
    def pin(request: Request, case_id: str = Form(..., min_length=1, max_length=160),
            key: str = Form(..., min_length=1, max_length=160)):
        _post(request)
        with Session(engine) as session:
            research.locked(session)
            case = call(_case_for_attachment, session, case_id)
            item = _item(session, key)
            if item['provider'] not in REPORTS:
                raise HTTPException(422, '请选择研究报告')
            run = session.get(ResearchRun, case.active_run_id) if case.active_run_id else None
            if run is not None and run.status in research.ACTIVE:
                raise HTTPException(409, '研究正在运行，请在本轮结束后添加资料')
            ref = service.research_reference(session, key)
            text = '\n'.join(value for value in (item['title'], SOURCES[item['provider']],
                              item['published'], item['edition_label'], f'收录版本 r{item["revision"]}', '目录记录，请打开原文核查。') if value)
            call(research.add_source, session, case, title=item['title'], url=item['url'],
                 text=text, kind='search_snippet', provenance=ref)
            session.commit()
        return RedirectResponse('/research/' + case_id, 303)

    @app.get(RESEARCH)
    def prepare(key: str = Query(..., min_length=1, max_length=160)):
        with Session(engine) as session:
            item = _item(session, key)
        return render('finance_research.html', active='workbench', item=item, labels=SOURCES, goal=GOAL)

    @app.post(RESEARCH)
    def start(request: Request, key: str = Form(..., min_length=1, max_length=160),
              goal: str = Form(..., min_length=1, max_length=6000)):
        _post(request)
        with Session(engine) as session:
            item = _item(session, key)
            document, _ = call(candidate_material, session, storage_root, key)
        ref = 'finance_' + research.digest(key)[:32]
        document['article_key'] = ref
        case_id = 'research_' + research.digest(['finance', key, goal.strip()])[:24]
        case = call(research.create_case, engine, dict(title=item['title'][:250], goal=goal, article_keys=[ref]),
                    frozen_sources=[document], fixed_case_id=case_id)
        return RedirectResponse('/research/' + case['case_id'], 303)

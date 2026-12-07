from datetime import date, datetime
from typing import Annotated
from urllib.parse import urlencode

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func
from sqlmodel import select

from ..digest.calendar import BEIJING, day_bounds_utc
from ..finance.service import stamp
from ..geoeconomics import runtime, service, trade
from ..geoeconomics.extract import DIMENSIONS, STAGES
from ..geoeconomics.models import PolicyScan, PolicyDocument, TradeExposure, TradeExposureEvidence
from ..geoeconomics.registry import AGENCIES, BY_KEY, country_terms
from ..storage.articles import lock_news
from ..storage.db import session_scope
from ..storage.utils import loads
from .research import same_origin
from .semantic_map import _day

PAGE = '/radar/world/country-relations'
Day = Annotated[str, Query(max_length=10)]
Matter = Annotated[str, Query(pattern=r'^(?:[a-f0-9]{40})?$')]


def register(app, engine, render):
    names = {code:terms[0] for code,terms in country_terms().items()}

    @app.get(PAGE, response_class=HTMLResponse)
    def observe(day: Day = '', partner: str = Query('',max_length=2), matter: Matter = '',
                page: int = Query(1, ge=1, le=100000)):
        today = datetime.now(BEIJING).date()
        day = _day(day or today.isoformat(), today)
        if partner and partner not in names:
            raise HTTPException(422,'未知贸易伙伴')
        with session_scope(engine) as session:
            history = service.matter_history(session, matter, day) if matter else []
            if matter and not history:
                raise HTTPException(404,'该日尚未收录这项政策')
            end = stamp(day_bounds_utc(date.fromisoformat(day))[1])
            exposures = session.exec(select(TradeExposure).where(TradeExposure.matter == matter,
                TradeExposure.observed < end).order_by(TradeExposure.observed.desc()).limit(40)).all() if matter else []
            evidence = {row.exposure: loads(row.payload,{}) for row in session.exec(select(TradeExposureEvidence).where(
                TradeExposureEvidence.exposure.in_([row.key for row in exposures])))} if exposures else {}
            rows = service.states(session, day, partner, (page-1)*30, 31)
            reported = service.changes(session, day, official=False, partner=partner, limit=10)
            overview = service.partner_overview(session, day) if not (matter or partner) else []
            scan = session.get(PolicyScan, day)
            counts = loads(scan.counts,{}) if scan else {}
            queue = (session.exec(select(PolicyDocument.state, func.count()).where(
                PolicyDocument.day == day).group_by(PolicyDocument.state)).all())
            href = lambda p: PAGE + '?' + urlencode(dict(day=day,partner=partner,page=p))
            return render('country_relations.html', active='radar', path=PAGE, day=day, today=str(today),
                partner=partner, matter=matter, names=names, stages=STAGES, agencies=BY_KEY,
                registry=AGENCIES, overview=overview, dimensions=DIMENSIONS, rows=rows[:30], reported=reported, history=history,
                exposures=exposures, exposure_evidence=evidence, trade_regions=trade.regions(),
                scan=scan, counts=counts, queue=dict(queue), next_url=href(page+1) if len(rows)>30 else '',
                prev_url=href(page-1) if page>1 else '')

    @app.post(PAGE+'/scan')
    def scan_day(request: Request, day: str = Form(...,max_length=10)):
        same_origin(request)
        selected = _day(day, datetime.now(BEIJING).date())
        runtime.request_day(engine, selected)
        app.state.policy_worker.signal.set()
        return RedirectResponse(PAGE+'?'+urlencode({'day':selected}),303)

    @app.post(PAGE+'/exposure')
    def add_exposure(request: Request, matter: str = Form(pattern=r'^[a-f0-9]{40}$'),
            buyer: str = Form(min_length=2,max_length=2), supplier: str = Form(min_length=2,max_length=2),
            hs: str = Form(pattern=r'^(?:\d{2}){1,3}$'), revision: str = Form(pattern=r'^H[0-6]$'),
            period: str = Form(pattern=r'^[1-9]\d{3}(?:0[1-9]|1[0-2])$')):
        same_origin(request)
        today = datetime.now(BEIJING).date()
        with session_scope(engine) as session:
            if not service.matter_history(session, matter, today.isoformat()):
                raise HTTPException(404,'政策事项不存在')
        if period > today.strftime('%Y%m') or 'cn' not in (buyer,supplier):
            raise HTTPException(422, '请选择已到达的统计月份及与中国有关的贸易方向')
        try:
            reading, evidence = trade.observation(matter, buyer, supplier, hs, revision, period)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from None
        with session_scope(engine) as session:
            lock_news(session, 'policy-exposure/'+matter)
            if not session.get(TradeExposure, reading.key):
                session.add(reading)
                session.flush()
                session.add(evidence)
                session.commit()
        return RedirectResponse(PAGE+'?'+urlencode({'matter':matter}),303)

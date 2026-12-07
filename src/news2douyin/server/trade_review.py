"""Shared trade matter evidence, focus references and explicit research handoff."""

from datetime import datetime, timezone
from typing import Literal
from urllib.parse import quote, urlencode

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlmodel import Session, select

from ..desk.focus_lifecycle import require_active, visible_watch
from ..desk.models import Watch
from ..digest.calendar import BEIJING
from ..selection.source_content import source_url
from ..trade_needs.models import TradeResearchMatter
from ..trade_review import handoff, observations, service
from .export_discovery import MECHANISMS, region_label
from .research import same_origin


PAGE = '/workbench/trade-research'
MATTER_PATTERN = r'^[a-zA-Z0-9][a-zA-Z0-9:_/-]{0,119}$'
FOCUS_PATTERN = r'^[a-zA-Z0-9][a-zA-Z0-9_-]{0,119}$'
PAGE_SIZE = 20
UNITS = {'USD': '美元', 'CNY': '人民币', 'percent': '%'}


def matter_url(**params):
    query = urlencode({key: value for key, value in params.items() if value is not None and value != ''})
    return PAGE + ('?' + query if query else '')


def unit_label(unit):
    return UNITS.get(unit, unit)


def _selector(as_of='', snapshot='', week='', revision=0):
    if bool(week) != bool(revision) or sum(map(bool, (as_of, snapshot, week))) > 1:
        raise HTTPException(422, '请选择一个证据版本、截止时间或周报版本')
    if as_of:
        try:
            selected = datetime.fromisoformat(as_of.replace('Z', '+00:00'))
            if selected.tzinfo is None:
                raise ValueError('timezone required')
            as_of = selected.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError) as exc:
            raise HTTPException(422, '截止时间须包含时区') from exc
    if week:
        try:
            datetime.strptime(week, '%Y-%m-%d')
        except ValueError as exc:
            raise HTTPException(422, '周报日期无效') from exc
    return dict(as_of=as_of, snapshot=snapshot, week=week, revision=revision)


def _packet(session, matter, selector):
    try:
        if selector['week']:
            packet = service.weekly_packet(session, matter, selector['week'], selector['revision'])
        elif selector['snapshot']:
            packet = service.pinned_packet(session, matter, selector['snapshot'])
        elif selector['as_of']:
            packet = service.build_packet(session, matter, as_of=selector['as_of'])
        else:
            packet = service.build_packet(session, matter)
    except (LookupError, ValueError):
        packet = None
    if packet is None:
        raise HTTPException(404, '这项研究没有对应的证据版本')
    return packet


def _beijing_cutoff(value):
    try:
        cutoff = datetime.fromisoformat(value)
        if cutoff.tzinfo is not None or 'T' not in value:
            raise ValueError('local datetime required')
        return cutoff.replace(tzinfo=BEIJING).isoformat()
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, '请填写北京时间的日期和时刻') from exc


def _watch(session, focus):
    try:
        return require_active(session, focus)
    except KeyError:
        raise HTTPException(404, '焦点不存在或已移入回收站') from None


def register(app, engine, render):
    @app.get(PAGE)
    def page(matter: str = Query('', max_length=120), focus: str = Query('', max_length=120),
             q: str = Query('', max_length=120), offset: int = Query(0, ge=0, le=10000),
             as_of: str = Query('', max_length=60), snapshot: str = Query('', max_length=80),
             beijing_time: str = Query('', max_length=26),
             week: str = Query('', max_length=10), revision: int = Query(0, ge=0),
             checked: int | None = Query(None, ge=0, le=1000), created: int = Query(0, ge=0, le=1000),
             failed: int = Query(0, ge=0, le=1000)):
        if beijing_time:
            if as_of:
                raise HTTPException(422, '请选择一个证据截止时间')
            as_of = _beijing_cutoff(beijing_time)
        selector = _selector(as_of, snapshot, week, revision)
        if not matter:
            if as_of or snapshot or week:
                raise HTTPException(422, '请先选择研究事项')
            with Session(engine, expire_on_commit=False) as session:
                watch = _watch(session, focus) if focus else None
                linked = service.matters_for_focus(session, focus) if watch else []
                rows = service.list_matters(session, q=q, offset=offset, limit=PAGE_SIZE + 1)
                return render('trade_review_list.html', active='workbench', path=PAGE, link=matter_url,
                              watch=watch, linked=linked, q=q, matters=rows[:PAGE_SIZE],
                              following=matter_url(focus=focus, q=q, offset=offset + PAGE_SIZE)
                              if len(rows) > PAGE_SIZE else '',
                              previous=matter_url(focus=focus, q=q, offset=max(0, offset - PAGE_SIZE))
                              if offset else '')
        with Session(engine, expire_on_commit=False) as session:
            packet = _packet(session, matter, selector)
            focus_links = service.focuses_for(session, matter)
            focus_choices = session.exec(select(Watch.key, Watch.name).where(visible_watch())
                                         .order_by(Watch.name, Watch.key).limit(80)).all()
            requests = observations.requests(session, matter)
            cases = handoff.case_links(session, matter)
        frozen = bool(snapshot or week or as_of)
        transfer = {**selector, 'as_of': selector['as_of'] or ('' if frozen else packet.get('as_of', ''))}
        download = {key: value for key, value in transfer.items() if value}
        download['matter'] = matter
        return render('trade_review.html', active='workbench', path=PAGE, link=matter_url, packet=packet,
                      selected_matter=matter, frozen=frozen, selector=transfer,
                      download_url=PAGE + '/packet.json?' + urlencode(download),
                      focus_links=focus_links, focus_choices=focus_choices, requests=requests, cases=cases,
                      checked=checked, created=created, failed=failed,
                      mechanisms=MECHANISMS, region_label=region_label, unit_label=unit_label,
                      safe_source=source_url)

    @app.get(PAGE + '/packet.json')
    def packet_json(matter: str = Query(pattern=MATTER_PATTERN), as_of: str = Query('', max_length=60),
                    snapshot: str = Query('', max_length=80), week: str = Query('', max_length=10),
                    revision: int = Query(0, ge=0)):
        with Session(engine) as session:
            packet = _packet(session, matter, _selector(as_of, snapshot, week, revision))
        filename = 'trade-evidence-' + str(packet['snapshot_id'])[:12] + '.json'
        return JSONResponse(packet, headers={'Cache-Control': 'private, no-store',
                            'Content-Disposition': f'attachment; filename="{filename}"'})

    @app.post(PAGE + '/focus')
    def associate(request: Request, matter: str = Form(pattern=MATTER_PATTERN),
                  focus: str = Form(pattern=FOCUS_PATTERN), action: Literal['link', 'unlink'] = Form('link'),
                  return_to: Literal['matter', 'focus'] = Form('matter')):
        same_origin(request)
        with Session(engine) as session:
            if session.get(TradeResearchMatter, matter) is None:
                raise HTTPException(404, '研究事项不存在')
            _watch(session, focus)
            try:
                service.set_focus(session, matter, focus, active=action == 'link')
                session.commit()
            except (LookupError, ValueError) as exc:
                raise HTTPException(404, '焦点或研究事项已不可用') from exc
        destination = '/focus/' + quote(focus, safe='') if return_to == 'focus' else matter_url(matter=matter)
        return RedirectResponse(destination, 303)

    @app.post(PAGE + '/refresh')
    def refresh(request: Request, matter: str = Form(pattern=MATTER_PATTERN),
                need_id: str = Form('', pattern=r'^(?:[a-f0-9]{64})?$')):
        same_origin(request)
        try:
            outcome = observations.refresh(engine, matter, need_id=need_id)
        except LookupError:
            raise HTTPException(404, '研究事项或观察需求不存在') from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return RedirectResponse(matter_url(matter=matter, checked=outcome['checked'], created=outcome['created'],
                                           failed=len(outcome['errors'])) + '#trade-observations', 303)

    @app.post(PAGE + '/rundesk')
    def rundesk(request: Request, matter: str = Form(pattern=MATTER_PATTERN),
                as_of: str = Form('', max_length=60), snapshot: str = Form('', max_length=80),
                week: str = Form('', max_length=10), revision: int = Form(0, ge=0),
                receipt: str = Form('', max_length=80)):
        same_origin(request)
        with Session(engine) as session:
            packet = _packet(session, matter, _selector(as_of, snapshot, week, revision))
        if receipt and packet['snapshot_id'] != receipt:
            raise HTTPException(409, '证据已有新版本，请返回核对后重新建立研究草稿')
        try:
            outcome = handoff.open_case(engine, app.state.research, packet)
        except (LookupError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return RedirectResponse(outcome['path'], 303)

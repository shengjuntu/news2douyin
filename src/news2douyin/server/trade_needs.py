"""Trade observation registrations from the research workbench."""
from datetime import datetime
from hashlib import sha256
from typing import Literal
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlmodel import Session, select

from ..digest.calendar import BEIJING
from ..export_weekly.trade import AMOUNT_SERIES, CURRENCY_LABELS, customs_destination, markets
from ..storage.utils import loads
from ..trade_needs import service
from ..trade_needs.models import TradeDataNeed, TradeResearchMatter, TradeSubscription
from ..trade_observations import CUSTOMS, CUSTOMS_SCOPE_PENDING, MonthlyQuery, validate_monthly
from .interop import trade_view_get, trade_view_settings
from .product_pages import trade_view_public_url
from .research import same_origin

PAGE = '/workbench/trade-needs'
STATUS_PATH = '/api/v1/trade-needs/status/'
NEED_PATTERN = r'^[a-f0-9]{64}$'
MATTER_PATTERN = r'^[a-zA-Z0-9][a-zA-Z0-9:_/-]{0,119}$'
STATES = {
    'pending_check': '待核对',
    'pending_release': '待确认数据发布',
    'queued': '已进入采集队列',
    'pending_import': '待导入海关原表',
    'ready': '数据可用',
    'no_record': '已核验，暂无可引用值',
    'inapplicable': '待核对口径',
    'error': '处理失败，待重试',
    'withdrawn': '已结束补数',
    'needs_collection': '待采集',
}


def manual_owner(matter, need):
    return 'manual:' + sha256(f'{matter}/{need}'.encode()).hexdigest()


def redirect(matter=''):
    return RedirectResponse(PAGE + ('?' + urlencode({'matter': matter}) if matter else ''), 303)


def build_query(series, market, native_partner, metric, flow, classification, hs, month):
    if series not in AMOUNT_SERIES:
        raise ValueError('请选择贸易来源及币种')
    month = month.replace('-', '')
    source, currency = series.split('/')
    if source == CUSTOMS:
        if market:
            if flow != 'X':
                raise ValueError('海关进口观察请清空目的市场，按原表填写原生伙伴码')
            native_partner = customs_destination(market, month, native_partner or None)
        if not native_partner:
            raise ValueError('请填中国海关原表中的三位伙伴代码')
        return MonthlyQuery(metric, 156, int(native_partner), flow, classification, hs, month, source, currency)
    if metric == 'import_share':
        return MonthlyQuery.from_regions(metric, market, 'cn', flow, classification, hs, month)
    return MonthlyQuery.from_regions(metric, 'cn', market, flow, classification, hs, month)


def display_check_time(raw):
    if not isinstance(raw, str) or not raw:
        return ''
    try:
        when = datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        return ''
    return when.astimezone(BEIJING).strftime('%Y-%m-%d %H:%M 北京时间') if when.tzinfo else ''


def remote_status(need_id, expected_query):
    settings = trade_view_settings()
    if not settings:
        return {'label': 'TradeView 尚未配置'}
    try:
        result = trade_view_get(*settings, STATUS_PATH + need_id, raw=True)
    except HTTPException as exc:
        if exc.status_code == 404:
            return {'label': 'TradeView 暂无该需求的状态', 'reason': '请检查版本、需求同步设置，或稍后重试。'}
        if exc.status_code in (401, 403):
            return {'label': 'TradeView 状态读取权限不足', 'reason': '请检查只读接口密钥与 TradeView 版本。'}
        return {'label': 'TradeView 状态暂时无法读取'}
    state = result.get('state')
    if (type(result.get('contract_version')) is not int or result['contract_version'] != 1
            or result.get('need_id') != need_id or not isinstance(state, str) or state not in STATES):
        return {'label': 'TradeView 状态协议不匹配'}
    reason = result.get('reason')
    observation = result.get('observation')
    reading = ''
    files = []
    if isinstance(observation, dict):
        try:
            reading_data = validate_monthly(observation, MonthlyQuery(**expected_query))
        except (TypeError, ValueError):
            return {'label': 'TradeView 返回的观测口径不匹配'}
        if reading_data['coverage'].get('reason') == CUSTOMS_SCOPE_PENDING:
            state, reason = 'inapplicable', CUSTOMS_SCOPE_PENDING
        if reading_data['value'] is not None:
            unit = CURRENCY_LABELS.get(reading_data['unit'], '%')
            reading = f"{reading_data['value']:,.2f} {unit}"
            files = [item['file_id'] for item in reading_data['evidence']['files'][:8]]
    elif expected_query.get('source') == CUSTOMS and state in ('ready', 'no_record'):
        state, reason = 'inapplicable', CUSTOMS_SCOPE_PENDING
    return {'label': STATES[state], 'reason': reason if isinstance(reason, str) else '',
            'checked_at': display_check_time(result.get('checked_at')), 'reading': reading, 'files': files,
            'task_id': result.get('task_id') if type(result.get('task_id')) is int else None}


def register(app, engine, render):
    @app.get(PAGE)
    def page(matter: str = Query('', max_length=120), need: str = Query('', pattern=r'^(?:[a-f0-9]{64})?$'),
             offset: int = Query(0, ge=0, le=10000), matter_q: str = Query('', max_length=120)):
        with Session(engine) as session:
            chosen_matter = session.get(TradeResearchMatter, matter) if matter else None
            if matter and chosen_matter is None:
                raise HTTPException(404, '研究事项不存在')
            chosen_need = session.get(TradeDataNeed, need) if need else None
            if need and chosen_need is None:
                raise HTTPException(404, '贸易需求不存在')
            subscribers = select(
                TradeSubscription.need_id, func.count(func.distinct(TradeSubscription.matter_id)).label('count')
            ).where(TradeSubscription.active.is_(True)).group_by(TradeSubscription.need_id).subquery()
            need_rows = select(TradeDataNeed, func.coalesce(subscribers.c.count, 0)).outerjoin(
                subscribers, subscribers.c.need_id == TradeDataNeed.key
            )
            if chosen_matter:
                need_rows = need_rows.where(TradeDataNeed.key.in_(select(TradeSubscription.need_id).where(
                    TradeSubscription.matter_id == matter, TradeSubscription.active.is_(True))))
                manual = set(session.exec(select(TradeSubscription.need_id).where(
                    TradeSubscription.matter_id == matter, TradeSubscription.active.is_(True),
                    TradeSubscription.owner.startswith('manual:'))))
            else:
                need_rows = need_rows.where(TradeDataNeed.active.is_(True))
                manual = set()
            rows = session.exec(need_rows.order_by(TradeDataNeed.updated_at.desc(), TradeDataNeed.key)
                                .offset(offset).limit(41)).all()
            entries = [{'key': row.key, 'query': loads(row.query, {}), 'subscribers': count, 'manual': row.key in manual}
                       for row, count in rows[:40]]
            matter_list = select(TradeResearchMatter)
            if matter_q.strip():
                matter_list = matter_list.where(TradeResearchMatter.title.contains(matter_q.strip(), autoescape=True))
            matters = session.exec(matter_list.order_by(
                TradeResearchMatter.updated_at.desc(), TradeResearchMatter.key).limit(20)).all()
            selected_need = loads(chosen_need.query, {}) if chosen_need else {}
        status = remote_status(need, selected_need) if need else None
        params = {k: v for k, v in {'matter': matter, 'matter_q': matter_q}.items() if v}
        return render(
            'trade_needs.html', active='workbench', path=PAGE, matter=chosen_matter, matters=matters,
            entries=entries, selected=need, selected_need=selected_need, status=status, matter_q=matter_q,
            markets=markets(), series=AMOUNT_SERIES, trade_view_url=trade_view_public_url(),
            prev_page=urlencode({**params, 'offset': max(0, offset-40)}) if offset else '',
            next_page=urlencode({**params, 'offset': offset+40}) if len(rows)>40 else '',
        )

    @app.post(PAGE)
    def subscribe(request: Request, title: str = Form('', max_length=240), matter: str = Form('', max_length=120),
                  source_url: str = Form('', max_length=2048), note: str = Form('', max_length=1600),
                  amount_series: str = Form('un_comtrade/USD', max_length=20),
                  market: str = Form('', pattern=r'^(?:[a-z]{2})?$'),
                  gacc_partner_code: str = Form('', pattern=r'^(?:[0-9]{3})?$'),
                  hs: str = Form(pattern=r'^[0-9]{2}(?:[0-9]{2}){0,3}$'),
                  classification: str = Form(max_length=8),
                  month: str = Form(pattern=r'^[1-9][0-9]{3}-?(?:0[1-9]|1[0-2])$'),
                  flow: Literal['X', 'M'] = Form('X'), metric: Literal['trade_value', 'import_share'] = Form('trade_value')):
        same_origin(request)
        try:
            query = build_query(amount_series, market, gacc_partner_code, metric, flow, classification, hs, month)
            with Session(engine) as session:
                if matter:
                    if session.get(TradeResearchMatter, matter) is None:
                        raise HTTPException(404, '研究事项不存在')
                else:
                    matter = 'matter:' + uuid4().hex
                    service.save_matter(session, matter, title, source_url=source_url, note=note)
                need_id = service.need_key(query)
                service.replace_subscriptions(session, manual_owner(matter, need_id), matter, (query,))
                session.commit()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return redirect(matter)

    @app.post(PAGE+'/stop')
    def stop(request: Request, matter: str = Form(pattern=MATTER_PATTERN),
             need: str = Form(pattern=NEED_PATTERN)):
        same_origin(request)
        owner = manual_owner(matter, need)
        with Session(engine) as session:
            item = session.get(TradeSubscription, (owner, need))
            if not item or item.matter_id != matter:
                raise HTTPException(404, '该研究事项没有这项手工订阅')
            service.replace_subscriptions(session, owner, None, ())
            session.commit()
        return redirect(matter)

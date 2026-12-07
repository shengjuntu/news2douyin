"""Turn shared observations into the weekly snapshot's presentation fields."""
from datetime import date, timedelta
from functools import lru_cache
from importlib.resources import files
import json

from fastapi import HTTPException
from sqlalchemy import literal, or_
from sqlmodel import select

from ..server.countries import directory_context
from ..trade_needs.models import TradeSubscriptionPeriod
from .models import ExportWatch, ExportWatchSource
from ..trade_observations import (CUSTOMS, CUSTOMS_SCOPE_PENDING, SOURCE, MonthlyQuery, TradeObservations,
                                  areas, customs_scope_pending, month_bounds, valid_commodity)


AMOUNT_SERIES = {
    'un_comtrade/USD': 'UN Comtrade · 美元',
    'gacc/CNY': '中国海关 · 人民币',
    'gacc/USD': '中国海关 · 美元',
}
CURRENCY_LABELS = {'USD': '美元', 'CNY': '元人民币'}


def amount_label(source, currency):
    return AMOUNT_SERIES.get(f'{source}/{currency}', '')


def amount_value(point):
    return point.get('amount', point.get('usd')) if point else None


def checked_reading(reading, selection):
    """Project a stored watch reading for current use, preserving the archived edition."""
    if not selection or not reading:
        return reading
    result = dict(reading)
    for name in ('baseline', 'target'):
        point = reading.get(name)
        if not point:
            continue
        coverage = point.get('coverage_detail') or {}
        if customs_scope_pending(selection.source, coverage, point.get('evidence') or {}, amount_value(point)):
            result[name] = dict(period=point['period'], amount=None, currency=selection.currency,
                                coverage='scope_mismatch', coverage_detail=dict(
                                    publication=coverage.get('publication', 'unknown'), local='unknown',
                                    record='unknown', reason=CUSTOMS_SCOPE_PENDING))
    return result


def format_amount(point):
    value = amount_value(point)
    if value is None:
        return '待数据'
    return f"{value:,.2f} {CURRENCY_LABELS[point.get('currency', 'USD')]}"


@lru_cache(maxsize=1)
def country_names():
    return {r['a2'].lower(): r['zh'] for r in directory_context()['countries']}


def market_label(region):
    return country_names().get(region, region.upper())


@lru_cache(maxsize=1)
def markets():
    directory = areas()['partner']
    current = {region: next((row['code'] for row in reversed(records) if row['to'] is None), None)
               for region, records in directory.items() if region != 'cn'}
    return {region: (name, current[region]) for region, name in country_names().items() if region in current}


def months(effective):
    day = date.fromisoformat(effective)
    first = day.replace(day=1)
    after = first if day.day == 1 else (first + timedelta(days=32)).replace(day=1)
    return (first - timedelta(days=1)).strftime('%Y%m'), after.strftime('%Y%m')


@lru_cache(maxsize=1)
def _customs_destinations():
    data = files('news2douyin.server').joinpath('data/gacc-destinations-v1.json')
    catalog = json.loads(data.read_text(encoding='utf-8'))
    if (catalog['source'], catalog['role']) != (CUSTOMS, 'export_destination'):
        raise ValueError('中国海关出口目的地代码表的来源或角色不符')
    return catalog['editions']


def customs_destination(market, period, supplied=None):
    month_bounds(period)
    matches = [edition['destinations'][market] for edition in _customs_destinations()
               if edition['from'] <= period and (not edition['to'] or period <= edition['to'])
               and market in edition['destinations']]
    if len(matches) != 1:
        raise ValueError(f'{market_label(market)}在 {period} 缺少唯一已核的海关出口目的地代码')
    code = matches[0]
    if supplied is not None and supplied != code:
        raise ValueError(f'登记的海关代码 {supplied or "（空）"} 与{market_label(market)}不符，应为 {code}，请重新登记观察')
    return code


def resolve_customs_partner(market, effective, supplied=None):
    before, target = months(effective)
    code = customs_destination(market, target, supplied)
    if customs_destination(market, before) != code:
        raise ValueError('基线月与目标月的海关目的地编码不同，需分期核对')
    return code


def scope_error(watch, selection):
    if selection is None:
        return ''
    try:
        if getattr(selection, 'source', CUSTOMS) != CUSTOMS:
            raise ValueError('观察的金额来源需要重新核对')
        resolve_customs_partner(watch.market, watch.effective, selection.partner_code or '')
    except ValueError as exc:
        return str(exc)
    return ''


def invalid_watch_keys(session, matter_id=None):
    rows = select(ExportWatch, ExportWatchSource).join(
        ExportWatchSource, ExportWatchSource.watch == ExportWatch.key)
    if matter_id is not None:
        owners = select(TradeSubscriptionPeriod.owner).where(TradeSubscriptionPeriod.matter_id == matter_id)
        rows = rows.where(or_(ExportWatch.matter == matter_id, (literal('weekly:') + ExportWatch.key).in_(owners)))
    return {watch.key for watch, selection in session.exec(rows) if scope_error(watch, selection)}


def metadata(observation):
    return {key: observation[key] for key in ('contract_version','query','evidence','path','params')} | {
        'coverage_detail': observation['coverage']}


def pending_amount(period, selection, coverage, reason=''):
    point = dict(period=period, coverage=coverage)
    if selection is None:
        return dict(point, usd=None)
    if reason:
        point['coverage_detail'] = dict(publication='unknown', local='unknown', record='unknown', reason=reason)
    return dict(point, amount=None, currency=selection.currency)


def pending_scope_reading(watch, selection, reason):
    baseline, target = months(watch.effective)
    return dict(baseline=pending_amount(baseline, selection, 'scope_mismatch', reason),
                target=pending_amount(target, selection, 'scope_mismatch', reason), share=None)


def value_query(watch, period, selection):
    if not selection:
        return MonthlyQuery.from_regions('trade_value', 'cn', watch.market, 'X', watch.classification, watch.hs, period)
    if not valid_commodity(CUSTOMS, watch.classification, watch.hs, period):
        return None
    partner = customs_destination(watch.market, period, selection.partner_code)
    return MonthlyQuery('trade_value', 156, int(partner), 'X', watch.classification, watch.hs,
                        period, CUSTOMS, selection.currency)


def trade_value(client, watch, period, selection):
    query = value_query(watch, period, selection)
    if query is None:
        return pending_amount(period, selection, 'scope_mismatch', '基线月份使用另一年度的中国税目，待核对应编码')
    item = client.monthly(query)
    quantity = item['quantity'] or {}
    file = next(iter(item['evidence']['files']), {})
    amount = {'usd': item['value']} if selection is None else {'amount': item['value'], 'currency': item['unit']}
    point = dict(period=period, coverage=item.get('upstream_status', item['coverage']['local']), **amount,
                 task_id=file.get('task_id'), file_id=file.get('file_id'), qty=quantity.get('value'),
                 unit=quantity.get('unit'), **metadata(item))
    point.update({key: item[key] for key in ('quantity_path','quantity_params','quantity_error') if key in item})
    return point


def share_query(watch, period, selection):
    commodity, classification = watch.hs, watch.classification
    if selection and selection.share_hs:
        commodity, classification = selection.share_hs, selection.share_classification
    if not valid_commodity(SOURCE, classification, commodity, period):
        return None
    return MonthlyQuery.from_regions('import_share', watch.market, 'cn', 'M', classification, commodity, period)


def need_queries(watch, selection):
    """Compile the same observations as the worker, without a network call."""
    if watch.market not in markets() or scope_error(watch, selection):
        return ()
    try:
        baseline, target = months(watch.effective)
    except ValueError:
        return ()
    queries = []
    for build, period in ((value_query, baseline), (value_query, target), (share_query, target)):
        try:
            query = build(watch, period, selection)
        except (ValueError, TypeError):
            # Historical settings may not identify a valid source-specific region or taxonomy.
            continue
        if query is not None:
            queries.append(query)
    return tuple(queries)


def trade_share(client, watch, period, selection):
    query = share_query(watch, period, selection)
    if query is None:
        return None, {'coverage_detail': {'reason': '中国税目尚未关联已核对的国际 HS，暂缺目的市场份额。'}}
    item = client.monthly(query)
    if item['value'] is None:
        return None, metadata(item)
    share = dict(period=period, percent=item['value'], from_china_usd=item['components']['partner_usd'],
                 total_imports_usd=item['components']['world_usd'], **metadata(item))
    if selection and selection.share_hs:
        share['mapping_basis'] = selection.share_basis
    return share, None


def read(watch, today, selection=None):
    if watch.market not in markets():
        raise ValueError('此观察的目的市场需要重新登记并核对统计口径')
    problem = scope_error(watch, selection)
    if problem:
        return pending_scope_reading(watch, selection, problem)
    client = TradeObservations()
    baseline, target = months(watch.effective)
    last_closed = (today.replace(day=1) - timedelta(days=1)).strftime('%Y%m')
    observed = {}
    for name, period in [('baseline', baseline), ('target', target)]:
        observed[name] = (trade_value(client, watch, period, selection) if period <= last_closed else
                          pending_amount(period, selection, 'month_open'))
    observed['share'] = None
    if target <= last_closed:
        try:
            observed['share'], missing = trade_share(client, watch, target, selection)
            if missing is not None:
                observed['share_pending'] = missing
        except (HTTPException, ValueError):
            observed['share_error'] = True
    return observed


def waiting_status(point):
    if point.get('coverage') == 'month_open':
        return '等目标月份结束'
    if point.get('coverage') == 'scope_mismatch':
        return coverage_reason(point)
    detail = point.get('coverage_detail') or {}
    if detail.get('local') == 'verified':
        if detail.get('record') == 'absent':
            return '目标月已核验 · 该商品与市场无精确记录'
        return '目标月已核验 · 尚无可引用金额'
    if detail.get('publication') == 'published':
        return '目标月已发布 · 本地覆盖待补齐'
    return '目标月尚无可核验覆盖 · 官方发布状态待确认'


def coverage_reason(point):
    detail = point.get('coverage_detail') or {}
    return detail.get('reason') or ''

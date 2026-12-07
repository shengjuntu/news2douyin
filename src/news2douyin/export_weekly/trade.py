"""Turn shared observations into the weekly snapshot's presentation fields."""
from datetime import date, timedelta
from functools import lru_cache

from fastapi import HTTPException

from ..server.countries import directory_context
from ..trade_observations import MonthlyQuery, TradeObservations, areas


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


def metadata(observation):
    return {key: observation[key] for key in ('contract_version','query','evidence','path','params')} | {
        'coverage_detail': observation['coverage']}


def trade_value(client, watch, period):
    query = MonthlyQuery.from_regions('trade_value', 'cn', watch.market, 'X', watch.classification, watch.hs, period)
    item = client.monthly(query)
    quantity = item['quantity'] or {}
    file = next(iter(item['evidence']['files']), {})
    point = dict(period=period, coverage=item.get('upstream_status', item['coverage']['local']), usd=item['value'],
                 task_id=file.get('task_id'), file_id=file.get('file_id'), qty=quantity.get('value'),
                 unit=quantity.get('unit'), **metadata(item))
    point.update({key: item[key] for key in ('quantity_path','quantity_params','quantity_error') if key in item})
    return point


def trade_share(client, watch, period):
    query = MonthlyQuery.from_regions('import_share', watch.market, 'cn', 'M', watch.classification, watch.hs, period)
    item = client.monthly(query)
    if item['value'] is None:
        return None, metadata(item)
    return dict(period=period, percent=item['value'], from_china_usd=item['components']['partner_usd'],
                total_imports_usd=item['components']['world_usd'], **metadata(item)), None


def read(watch, today):
    if watch.market not in markets():
        raise ValueError('此观察的目的市场需要重新登记并核对统计口径')
    client = TradeObservations()
    baseline, target = months(watch.effective)
    last_closed = (today.replace(day=1) - timedelta(days=1)).strftime('%Y%m')
    observed = {}
    for name, period in [('baseline', baseline), ('target', target)]:
        observed[name] = (trade_value(client, watch, period) if period <= last_closed else
                          dict(period=period, coverage='month_open', usd=None))
    observed['share'] = None
    if target <= last_closed:
        try:
            observed['share'], missing = trade_share(client, watch, target)
            if missing is not None:
                observed['share_pending'] = missing
        except (HTTPException, ValueError):
            observed['share_error'] = True
    return observed


def waiting_status(point):
    if point.get('coverage') == 'month_open':
        return '等目标月份结束'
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

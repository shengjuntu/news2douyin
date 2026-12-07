"""Versioned monthly trade observations shared by the trade research consumers."""
from calendar import monthrange
from dataclasses import asdict, dataclass
from datetime import date
from functools import lru_cache
from importlib.resources import files
import json
from math import isfinite
import re

from fastapi import HTTPException

from .server import interop

SOURCE = 'un_comtrade'
CUSTOMS = 'gacc'
CUSTOMS_SCOPE_PENDING = '海关原表汇总范围待复核，请通过 TradeView 5.25.1 或兼容版本重新读取。'
VERSION = 1
CAPABILITIES = '/api/v1/research-trade/capabilities'
MONTHLY = '/api/v1/research-trade/monthly'
REPORTERS = '/api/v1/comtrade/reporters'
TREND = '/api/v1/comtrade/china-exports/trend'
DETAIL = '/api/v1/comtrade/observations'
MARKET = '/api/v1/comtrade/analysis/market/'


@lru_cache(maxsize=1)
def areas():
    return json.loads(files('news2douyin.server').joinpath('data/comtrade-areas-v1.json').read_text(encoding='utf-8'))


def month_bounds(period):
    if not re.fullmatch(r'[1-9][0-9]{3}(?:0[1-9]|1[0-2])', period):
        raise ValueError('请选择有效的统计月份')
    year, month = int(period[:4]), int(period[4:])
    return date(year, month, 1).isoformat(), date(year, month, monthrange(year, month)[1]).isoformat()


def region_code(region, role, period):
    first, last = month_bounds(period)
    selected = {row['code'] for row in areas()[role].get(region, [])
                if row['from'] <= first and (row['to'] is None or last <= row['to'])}
    if len(selected) != 1:
        label = '报告方' if role == 'reporter' else '伙伴'
        raise ValueError(f'所选统计月无法核对 {region.upper()} 的 Comtrade {label}代码')
    return selected.pop()


@dataclass(frozen=True)
class MonthlyQuery:
    metric: str
    reporter_code: int
    partner_code: int
    flow_code: str
    classification_code: str
    cmd_code: str
    period: str
    source: str = SOURCE
    currency: str | None = None

    def __post_init__(self):
        month_bounds(self.period)
        if not valid_commodity(self.source, self.classification_code, self.cmd_code, self.period):
            raise ValueError('请选择有效的 HS 版本和商品码')
        if ((self.source == SOURCE and self.reporter_code == self.partner_code)
                or not 1 <= self.reporter_code <= 999 or not 0 <= self.partner_code <= 999
                or self.flow_code not in ('X','M') or self.metric not in ('trade_value','import_share')
                or (self.metric == 'import_share' and (self.flow_code != 'M' or self.partner_code == 0))):
            raise ValueError('请选择有效的贸易统计方向和报告地区')
        if self.source == CUSTOMS:
            if (self.metric != 'trade_value' or self.reporter_code != 156 or self.currency not in ('CNY', 'USD')
                    or self.partner_code == 0):
                raise ValueError('中国海关金额观测需要中国报告方和明确的 CNY 或 USD 币种')
        elif self.source != SOURCE or self.currency is not None:
            raise ValueError('请选择可用的观测来源与币种')

    @classmethod
    def from_regions(cls, metric, reporter, partner, flow, classification, commodity, period):
        return cls(metric, region_code(reporter, 'reporter', period), region_code(partner, 'partner', period),
                   flow, classification, commodity, period)

    def params(self):
        # V1 peers and snapshots never included the optional currency selector.
        return {key: value for key, value in asdict(self).items() if value is not None}


def valid_commodity(source, classification, code, period):
    if source == CUSTOMS and classification.startswith('CNHS'):
        return classification == 'CNHS' + period[:4] and re.fullmatch(r'[0-9]{8}', code) is not None
    return re.fullmatch(r'H[0-6]', classification) is not None and re.fullmatch(r'(?:[0-9]{2}){1,3}', code) is not None


def customs_scope_pending(source, coverage, evidence, value=None):
    """Old customs peers could label a subset as the aggregate for this query."""
    return (source == CUSTOMS and (value is not None or coverage.get('local') == 'verified')
            and evidence.get('scope_check') != 'customs-aggregate-v1')


def number(value):
    try:
        return type(value) in (int, float) and isfinite(value) and value >= 0
    except OverflowError:
        return False


def share_matches(value, partner, world):
    return (all(number(v) for v in (value, partner, world))
            and world > 0 and partner <= world and value <= 100 and abs(value - partner / world * 100) < .01)


def validate_monthly(response, query):
    identifier = query.params()
    actual = response.get('query')
    if (type(response.get('contract_version')) is not int or response['contract_version'] != VERSION
            or not isinstance(actual, dict)
            or any(type(actual.get(k)) is not type(v) or actual[k] != v for k, v in identifier.items())):
        raise ValueError('TradeView 返回的观测契约或统计口径不一致')
    coverage = response.get('coverage')
    if (not isinstance(coverage, dict)
            or coverage.get('publication') not in ('published', 'unknown')
            or coverage.get('local') not in ('verified', 'partial', 'missing', 'unknown')
            or coverage.get('record') not in ('present', 'absent', 'unknown')
            or coverage.get('reason') is not None and not isinstance(coverage['reason'], str)):
        raise ValueError('TradeView 返回的覆盖状态无效')

    value, quantity, components = response.get('value'), response.get('quantity'), response.get('components')
    expected_unit = (query.currency or 'USD') if query.metric == 'trade_value' else 'percent'
    if response.get('unit') != expected_unit or (value is not None and not (
            number(value) and coverage['local'] == 'verified' and coverage['record'] == 'present')):
        raise ValueError('TradeView 返回的数值与覆盖或统计单位不一致')
    if quantity is not None and (query.metric != 'trade_value' or value is None
            or not isinstance(quantity, dict) or not number(quantity.get('value'))
            or not isinstance(quantity.get('unit'), str) or not quantity['unit'].strip()):
        raise ValueError('TradeView 返回的数量或数量单位无效')
    if components is not None and (query.metric != 'import_share' or value is None or not isinstance(components, dict)
            or not share_matches(value, components.get('partner_usd'), components.get('world_usd'))):
        raise ValueError('TradeView 返回的进口金额与份额不一致')
    if query.metric == 'import_share' and value is not None and components is None:
        raise ValueError('TradeView 返回的进口份额没有可核对的分子和分母')

    evidence = response.get('evidence')
    if not isinstance(evidence, dict) or not isinstance(evidence.get('provider'), str) or not isinstance(evidence.get('files'), list):
        raise ValueError('TradeView 未返回可引用的来源说明')
    for item in evidence['files']:
        if (not isinstance(item, dict)
                or type(item.get('file_id')) is not int or item['file_id'] <= 0
                or type(item.get('task_id')) is not int or item['task_id'] <= 0
                or item.get('sha256') is not None and not (
                    isinstance(item['sha256'], str) and re.fullmatch(r'[a-fA-F0-9]{64}', item['sha256']))):
            raise ValueError('TradeView 返回的归档文件引用无效')
    if any(evidence.get(k) is not None and not isinstance(evidence[k], str) for k in ('published_at', 'revision')):
        raise ValueError('TradeView 返回的来源版本无效')
    if value is not None and (not evidence['files'] or not evidence.get('revision')):
        raise ValueError('TradeView 返回的统计值没有归档依据')
    if customs_scope_pending(query.source, coverage, evidence, value):
        value = quantity = None
        coverage = dict(coverage, local='unknown', record='unknown', reason=CUSTOMS_SCOPE_PENDING)
    return dict(contract_version=VERSION, query=identifier, coverage=coverage, value=value, unit=expected_unit,
                quantity=quantity, components=components, evidence=evidence, path=MONTHLY, params=identifier)


class TradeObservations:
    """Negotiate once for a group of reads, using the existing read-only reporters route."""
    def __init__(self):
        self.settings = interop.trade_view_settings()
        if not self.settings:
            raise ValueError('尚未配置 TradeView 地址和密钥')
        reporters, headers = self._get(REPORTERS, include_headers=True)
        if not isinstance(reporters, list):
            raise ValueError('TradeView 报告地区目录响应无效')
        self.capabilities = None
        advertised = headers.get('x-trade-research-contract')
        if advertised is not None:
            if advertised != str(VERSION):
                raise ValueError('TradeView 的研究观测接口版本不受支持')
            body = self._get(CAPABILITIES)
            sources = body.get('sources')
            if (type(body.get('contract_version')) is not int or body['contract_version'] != VERSION
                    or not isinstance(sources, dict)):
                raise ValueError('TradeView 研究观测能力响应无效')
            self.capabilities = sources

    def _get(self, path, params=None, **options):
        return interop.trade_view_get(*self.settings, path, params, raw=True, **options)

    def monthly(self, query):
        if self.capabilities is not None:
            source = self.capabilities.get(query.source)
            if not isinstance(source, dict):
                raise ValueError('当前 TradeView 未提供所请求的统计来源')
            if source.get('available') is not True:
                raise ValueError('TradeView 当前无法读取所请求来源的研究观测')
            metrics = source.get('metrics')
            if not isinstance(metrics, list) or query.metric not in metrics:
                raise ValueError('TradeView 不支持所请求的贸易指标')
            if query.metric == 'trade_value':
                reporters = source.get('trade_value_reporters')
                if not isinstance(reporters, list) or query.reporter_code not in reporters:
                    raise ValueError('TradeView 不支持所请求报告地区的贸易总额')
            if query.currency is not None:
                currencies = source.get('currencies')
                if not isinstance(currencies, list) or query.currency not in currencies:
                    raise ValueError('TradeView 不支持所请求来源的币种')
            return validate_monthly(self._get(MONTHLY, query.params()), query)
        if query.source != SOURCE:
            raise ValueError('当前 TradeView 未提供所请求的统计来源')
        if query.metric == 'import_share':
            return self._legacy_share(query)
        if query.reporter_code != 156:
            raise ValueError('旧版 TradeView 只支持中国报告的贸易总额')
        return self._legacy_value(query)

    def _legacy_value(self, query):
        params = dict(classification_code=query.classification_code, cmd_code=query.cmd_code, partner_code=query.partner_code,
                      flow_code=query.flow_code, period_from=query.period, period_to=query.period)
        body = self._get(TREND, params)
        scope = {k: params[k] for k in ('flow_code','classification_code','cmd_code','partner_code')}
        scope.update(dataset='UN Comtrade', reporter_code=query.reporter_code,
                     basis='reporter_exports' if query.flow_code == 'X' else 'reporter_imports',
                     currency='USD', frequency='monthly')
        rows = body.get('items')
        if (any(body.get(k) != v for k, v in scope.items()) or not isinstance(rows, list)
                or len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get('period') != query.period):
            raise ValueError('TradeView 返回的贸易总额与统计口径不一致')
        row = rows[0]
        coverage = row.get('coverage')
        if not isinstance(coverage, dict) or not isinstance(coverage.get('status'), str):
            raise ValueError('TradeView 未提供覆盖状态')
        value = row.get('value_usd') if coverage['status'] == 'verified' else None
        if value is not None and not number(value):
            raise ValueError('TradeView 返回的贸易金额无效')
        result = legacy_record(query, TREND, params, coverage['status'], value, [(row.get('file_id'), row.get('task_id'))],
                               reason=coverage.get('reason'))
        if value is not None:
            self._legacy_quantity(query, row, params, result)
        return result

    def _legacy_quantity(self, query, row, params, result):
        detail_params = dict(params, reporter_code=query.reporter_code, page=1, page_size=25)
        result.update(quantity_path=DETAIL, quantity_params=detail_params)
        try:
            detail = self._get(DETAIL, detail_params)
            rows = detail.get('items')
            if not isinstance(rows, list) or detail.get('total') != len(rows):
                return
            matches = [r for r in rows if isinstance(r, dict) and r.get('period') == query.period
                       and r.get('reporter_code') == query.reporter_code and r.get('file_id') == row.get('file_id')
                       and row.get('file_id') is not None and r.get('primary_value') == result['value']
                       and all(r.get(k) == params[k] for k in ('classification_code','cmd_code','partner_code','flow_code'))
                       and r.get('partner2_code') in (None, 0) and r.get('customs_code') in (None, '', 'C00')
                       and r.get('transport_mode_code') in (None, 0)]
            if (len(matches) == 1 and number(matches[0].get('quantity'))
                    and isinstance(matches[0].get('quantity_unit'), str) and matches[0]['quantity_unit'].strip()):
                result['quantity'] = dict(value=matches[0]['quantity'], unit=matches[0]['quantity_unit'])
        except (ValueError, HTTPException):
            result['quantity_error'] = True

    def _legacy_share(self, query):
        path = MARKET + str(query.reporter_code)
        params = dict(cmd_code=query.cmd_code, classification_code=query.classification_code,
                      partner_code=query.partner_code, months=1, end_period=query.period)
        body = self._get(path, params)
        market, window = body.get('market'), body.get('window')
        scope = dict(cmd_code=query.cmd_code, classification_code=query.classification_code,
                     partner_code=query.partner_code, currency='USD', flow_code='M')
        if (not isinstance(market, dict) or not isinstance(window, dict)
                or any(body.get(k) != v for k, v in scope.items())
                or market.get('reporter_code') != query.reporter_code
                or window.get('current_from') != query.period or window.get('current_to') != query.period):
            raise ValueError('TradeView 返回的进口份额与统计口径不一致')
        value, partner, world = (market.get(k) for k in ('share_pct','partner_current_usd','current_usd'))
        month = next((r for r in body.get('trend', []) if isinstance(r, dict) and r.get('period') == query.period), {})
        legacy_status = month.get('status', 'verified' if value is not None else 'unknown')
        references = [(month.get(k+'_file_id'), month.get(k+'_task_id')) for k in ('partner','world')]
        if value is not None and (not share_matches(value, partner, world) or legacy_status != 'verified'):
            raise ValueError('TradeView 返回的进口金额与份额不一致')
        components = dict(partner_usd=partner, world_usd=world) if value is not None else None
        return legacy_record(query, path, params, legacy_status, value, references,
                             components=components, reason=month.get('reason'))


def legacy_record(query, path, params, status, value, references, *, components=None, reason=None):
    if status == 'verified':
        local = 'verified'
    elif status == 'no_catalog':
        local = 'missing'
    elif status in ('partial','incomplete'):
        local = 'partial'
    else:
        local = 'unknown'
    files = [dict(file_id=file_id, task_id=task_id, sha256=None)
             for file_id, task_id in dict.fromkeys(references) if type(file_id) is int and file_id > 0]
    return dict(contract_version=0, query=query.params(), coverage=dict(
        publication='unknown' if status in ('no_catalog','unknown') else 'published',
        local=local, record='present' if value is not None else 'unknown', reason=reason),
        upstream_status=status, value=value, unit='USD' if query.metric == 'trade_value' else 'percent',
        quantity=None, components=components, evidence=dict(provider='UN Comtrade', files=files,
            published_at=None, revision=None), path=path, params=params)

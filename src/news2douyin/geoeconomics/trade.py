"""Link verified Comtrade import shares to an explicit commodity and data vintage."""
from datetime import datetime, timezone
from math import isfinite

from ..server.countries import directory_context
from ..server.interop import trade_view_get, trade_view_settings
from .extract import identity
from .models import TradeExposure
from ..finance.service import stamp

PATH = '/api/v1/comtrade/analysis/market/'


def observation(matter, buyer, supplier, hs, revision, period):
    countries = {row['a2'].lower(): int(row['num']) for row in directory_context()['countries']}
    if buyer == supplier or buyer not in countries or supplier not in countries:
        raise ValueError('请选择两个不同的贸易统计地区')
    cfg = trade_view_settings()
    if not cfg:
        raise ValueError('TradeView 尚未配置')
    data = trade_view_get(*cfg, PATH + str(countries[buyer]), dict(cmd_code=hs, classification_code=revision,
        partner_code=countries[supplier], months=1, end_period=period), raw=True)
    market = data.get('market') or {}
    window = data.get('window') or {}
    if not (data.get('cmd_code') == hs and data.get('classification_code') == revision
            and data.get('partner_code') == countries[supplier] and data.get('currency') == 'USD'
            and data.get('flow_code') == 'M' and market.get('reporter_code') == countries[buyer]
            and window.get('current_from') == window.get('current_to') == period):
        raise ValueError('TradeView 返回的统计口径与请求不符')
    share, total, part = (market.get(k) for k in ('share_pct','current_usd','partner_current_usd'))
    if not all(type(v) in (float,int) and isfinite(v) for v in (share,total,part)) or not (
            0 <= share <= 100 and 0 <= part <= total and total > 0 and abs(share - part/total*100) < .01):
        raise ValueError('该期缺少可核对的进口总额或伙伴金额')
    return TradeExposure(key=identity(matter,buyer,supplier,hs,revision,period,str(total),str(part)),
        matter=matter, buyer=buyer, supplier=supplier, hs=hs, revision=revision, period=period,
        observed=stamp(datetime.now(timezone.utc)), share=share, total_usd=total, supplier_usd=part)

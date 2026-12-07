"""Link verified Comtrade import shares to an explicit commodity and vintage."""
from datetime import datetime, timezone

from ..finance.service import stamp
from ..storage.utils import dumps
from ..trade_observations import MonthlyQuery, TradeObservations, areas
from .extract import identity
from .models import TradeExposure, TradeExposureEvidence


def regions():
    directory = areas()
    return dict(buyer=set(directory['reporter']), supplier=set(directory['partner']))


def observation(matter, buyer, supplier, hs, revision, period):
    if buyer == supplier:
        raise ValueError('请选择两个不同的贸易统计地区')
    query = MonthlyQuery.from_regions('import_share', buyer, supplier, 'M', revision, hs, period)
    observation = TradeObservations().monthly(query)
    if observation['value'] is None:
        reason = observation['coverage']['reason']
        raise ValueError(reason or '该期缺少可核对的进口总额或伙伴金额')

    share = observation['value']
    total, part = (observation['components'][field] for field in ('world_usd','partner_usd'))
    payload = dumps(observation)
    key = identity(matter, buyer, supplier, hs, revision, period, payload)
    reading = TradeExposure(key=key, matter=matter, buyer=buyer, supplier=supplier, hs=hs, revision=revision,
                            period=period, observed=stamp(datetime.now(timezone.utc)), share=share,
                            total_usd=total, supplier_usd=part)
    return reading, TradeExposureEvidence(exposure=key, payload=payload)

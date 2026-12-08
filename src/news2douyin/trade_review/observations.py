"""Versioned reads of registered trade needs and comparable descriptive views."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from itertools import combinations
import json
from math import isfinite

from fastapi import HTTPException
from sqlalchemy import case, func, literal, or_, union_all
from sqlmodel import Session, select

from ..export_weekly import trade
from ..export_weekly.models import ExportReading, ExportWatch
from ..storage.articles import lock_news
from ..trade_needs.models import TradeDataNeed, TradeResearchMatter, TradeSubscription, TradeSubscriptionPeriod
from ..trade_needs.service import LOCK_NAME, need_key
from ..trade_observations import MonthlyQuery, TradeObservations, validate_monthly
from .observation_models import TradeObservationVersion


REFRESH_LIMIT = 12
COMPARISON_LIMIT = 36
NOTE = '按已核对的统计口径作描述性比较。数值差异本身无法识别政策效果。'


def now_utc():
    return datetime.now(timezone.utc)


def _instant(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError('观测时间须包含时区')
    return value.astimezone(timezone.utc)


def _stamp(value):
    return _instant(value).isoformat(timespec='microseconds')


def _old_bound(value):
    """The weekly ledger used second resolution and the Z spelling."""
    instant = _instant(value)
    if instant.microsecond:
        instant = instant.replace(microsecond=0) + timedelta(seconds=1)
    return instant.isoformat(timespec='seconds').replace('+00:00', 'Z')


def _encode(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _signature(payload):
    # The order of archive references does not change the observed result.
    evidence = dict(payload['evidence'])
    evidence['files'] = sorted(evidence['files'], key=_encode)
    return sha256(_encode(dict(payload, evidence=evidence)).encode()).hexdigest()


def _validated(payload, query):
    if not isinstance(payload, dict):
        raise ValueError('TradeView 返回的观测内容无效')
    return validate_monthly(payload, query)


def _native_snapshot(row):
    return dict(need_id=row.need_id, version=row.version, observed_at=row.observed_at,
                fingerprint=row.fingerprint, origin='ledger', payload=json.loads(row.payload))


def _active_requests(matter_id):
    stmt = select(TradeSubscription.need_id).where(TradeSubscription.active.is_(True))
    return stmt.where(TradeSubscription.matter_id == matter_id) if matter_id is not None else stmt


def requests(session, matter_id, *, need_id='', limit=120):
    stmt = select(TradeDataNeed).where(TradeDataNeed.key.in_(_active_requests(matter_id)))
    if need_id:
        stmt = stmt.where(TradeDataNeed.key == need_id)
    rows = session.exec(stmt.order_by(TradeDataNeed.updated_at.desc(), TradeDataNeed.key).limit(limit))
    return [dict(need_id=row.key, query=json.loads(row.query)) for row in rows]


def _notify_matters(session, row, payload, previous):
    """Route a changed statistical vintage to the matters following that series."""
    from ..flow.service import publish_many

    def reported(value):
        return (value['coverage']['local'] == 'verified' and value['coverage']['record'] == 'present'
                and value['value'] is not None and bool(value['evidence'].get('files')))

    # A formerly reported value can be retracted. Missing-series heartbeats
    # should never spend a research run, but a retraction is worth checking.
    if not reported(payload) and (previous is None or not reported(json.loads(previous.payload))):
        return
    matters = session.exec(select(TradeSubscription.matter_id).where(
        TradeSubscription.need_id == row.need_id, TradeSubscription.active.is_(True)).distinct())
    query = payload['query']
    publish_many(session, (dict(
        kind='trade_observation', source='tradeview', publisher=query['source'],
        subject_id=matter + '/' + row.need_id, version=str(row.version),
        title=f"{query['period']} · {query['classification_code']} {query['cmd_code']} · {query['metric']}",
        evidence_ref=f'trade-observation:{row.need_id}:{row.version}', observed_at=row.observed_at,
        attributes={'matter_id': matter, 'need_id': row.need_id, 'period': query['period'],
                    'value': payload['value'], 'unit': payload['unit'], 'reported': reported(payload)}
    ) for matter in matters))


def record(session, matter_id, need_id, response, *, observed_at):
    """Append one change to a shared request; the caller owns the write transaction."""
    lock_news(session, LOCK_NAME)
    pending = requests(session, matter_id, need_id=need_id, limit=1)
    if not pending:
        raise LookupError('研究事项没有这项有效的统计需求')
    payload = _validated(response, MonthlyQuery(**pending[0]['query']))
    fingerprint = _signature(payload)
    observed_at = _stamp(observed_at)
    previous = session.exec(select(TradeObservationVersion).where(TradeObservationVersion.need_id == need_id)
                            .order_by(TradeObservationVersion.version.desc()).limit(1)).first()
    if previous is not None and (observed_at < previous.observed_at or fingerprint == previous.fingerprint):
        return _native_snapshot(previous), False
    row = TradeObservationVersion(need_id=need_id, version=1 if previous is None else previous.version+1,
                                  observed_at=observed_at, fingerprint=fingerprint, payload=_encode(payload))
    session.add(row)
    _notify_matters(session, row, payload, previous)
    return _native_snapshot(row), True


def _error(need_id, exc):
    if isinstance(exc, HTTPException):
        return dict(need_id=need_id, error=str(exc.detail)[:350], http_status=exc.status_code)
    return dict(need_id=need_id, error=str(exc)[:350])


def refresh(engine, matter_id, *, need_id='', client_factory=None, clock=None):
    """Pull only registered queries without holding a connection over peer I/O."""
    with Session(engine) as session:
        if session.get(TradeResearchMatter, matter_id) is None:
            raise LookupError('研究事项不存在')
        pending = requests(session, matter_id, need_id=need_id, limit=REFRESH_LIMIT + 1)
    if need_id and not pending:
        raise LookupError('研究事项没有这项有效的统计需求')
    return _read_remote(engine, matter_id, pending, client_factory, clock)


def refresh_need(engine, need_id, *, client_factory=None, clock=None, before_record=None):
    """Refresh a shared request only while at least one active enrollment remains."""
    with Session(engine) as session:
        pending = requests(session, None, need_id=need_id, limit=1)
    if not pending:
        raise LookupError('这项统计需求已停止订阅或不存在')
    return _read_remote(engine, None, pending, client_factory, clock, before_record)


def _read_remote(engine, matter_id, pending, client_factory, clock, before_record=None):
    results, errors = [], []
    report = dict(checked=0, created=0, errors=errors, results=results,
                  has_more=len(pending) > REFRESH_LIMIT)
    if not pending:
        return report
    pending = pending[:REFRESH_LIMIT]
    try:
        client = (client_factory or TradeObservations)()
    except (ValueError, HTTPException) as exc:
        errors.extend(_error(item['need_id'], exc) for item in pending)
        return report

    clock = clock or now_utc
    for index, item in enumerate(pending):
        key = item['need_id']
        report['checked'] += 1
        try:
            payload = client.monthly(MonthlyQuery(**item['query']))
            acquired = clock()
            with Session(engine) as session:
                if before_record is not None:
                    before_record(session)
                snapshot, created = record(session, matter_id, key, payload, observed_at=acquired)
                session.commit()
            results.append(snapshot)
            report['created'] += int(created)
        except LookupError as exc:
            if matter_id is None:
                raise
            errors.append(_error(key, exc))
        except (ValueError, HTTPException) as exc:
            errors.append(_error(key, exc))
            if isinstance(exc, HTTPException) and exc.status_code in (401, 403, 502, 503, 504):
                errors.extend(dict(need_id=remaining['need_id'], error='TradeView 暂不可用，余下需求未查询')
                              for remaining in pending[index+1:])
                break
    return report


def _periods(invalid_watches, matter_id=None):
    period = TradeSubscriptionPeriod
    stmt = select(period.owner, period.need_id, period.matter_id, period.started_at, period.ended_at)
    if matter_id is not None:
        stmt = stmt.where(period.matter_id == matter_id)
    if invalid_watches:
        stmt = stmt.where(period.owner.not_in(['weekly:' + key for key in invalid_watches]))
    return stmt.subquery()


def _legacy_stamp(column):
    # ExportWatch and ExportReading use UTC seconds ending in Z. All interval
    # comparisons use UTC microseconds with +00:00, including at day boundaries.
    return func.substr(column, 1, 19) + literal('.000000+00:00')


def _watch_links(periods, invalid_watches, matter_id=None):
    links = select(periods.c.matter_id, func.substr(periods.c.owner, 8).label('watch_id'),
                   periods.c.need_id, periods.c.started_at, periods.c.ended_at).where(
                       periods.c.owner.startswith('weekly:'))
    # Directly linked watches can predate the subscription registry. Their
    # legacy access ends when explicit ownership begins, including reassignment.
    watch, matter, sub = ExportWatch, TradeResearchMatter, TradeSubscription
    enrolled_at = case((func.substr(sub.created_at, 20, 1) == '.', sub.created_at),
                       else_=_legacy_stamp(sub.created_at))
    entries = (select(sub.owner, func.min(enrolled_at).label('first'))
               .where(sub.owner.startswith('weekly:')).group_by(sub.owner).subquery())
    created = case((func.substr(matter.created_at, 20, 1) == '.', matter.created_at),
                   else_=_legacy_stamp(matter.created_at))
    opened = _legacy_stamp(watch.created)
    start = case((opened > created, opened), else_=created)
    stopped = case((watch.stopped != '', _legacy_stamp(watch.stopped)), else_=None)
    end = case((stopped.is_(None), entries.c.first), (entries.c.first < stopped, entries.c.first), else_=stopped)
    direct = (select(matter.key, watch.key, literal(None), start, end)
              .join(watch, watch.matter == matter.key)
              .outerjoin(entries, entries.c.owner == literal('weekly:') + watch.key)
              .where(_before_close(start, end)))
    if matter_id is not None:
        direct = direct.where(matter.key == matter_id)
    if invalid_watches:
        direct = direct.where(watch.key.not_in(invalid_watches))
    return union_all(links, direct).subquery()


def _before_close(clock, ended_at):
    return or_(ended_at.is_(None), clock < ended_at)


def _weekly_payload(point, name):
    if not isinstance(point, dict) or type(point.get('contract_version')) is not int or point['contract_version'] != 1:
        return None
    try:
        query = MonthlyQuery(**point['query'])
        if name.startswith('share'):
            value = point.get('percent')
            components = (dict(partner_usd=point.get('from_china_usd'), world_usd=point.get('total_imports_usd'))
                          if value is not None else None)
            unit, quantity = 'percent', None
        else:
            value = point.get('amount', point.get('usd'))
            components = None
            unit = point.get('currency', 'USD')
            quantity = dict(value=point['qty'], unit=point.get('unit')) if point.get('qty') is not None else None
        return _validated(dict(contract_version=1, query=point['query'], coverage=point['coverage_detail'],
                               value=value, unit=unit, quantity=quantity, components=components,
                               evidence=point['evidence']), query)
    except (KeyError, TypeError, ValueError):
        return None


def _weekly_snapshots(session, links, as_of, limit):
    clock = _legacy_stamp(ExportReading.observed)
    numbered = (select(ExportReading.watch, ExportReading.version, links.c.need_id,
                       func.row_number().over(partition_by=(ExportReading.watch, links.c.need_id),
                           order_by=(ExportReading.observed.desc(), ExportReading.version.desc())).label('rank'))
                .join(links, links.c.watch_id == ExportReading.watch)
                .where(_before_close(clock, links.c.ended_at)))
    if as_of is not None:
        numbered = numbered.where(ExportReading.observed < _old_bound(as_of), links.c.started_at < _stamp(as_of))
    ranked = numbered.subquery()
    stmt = (select(ExportReading, ranked.c.need_id).join(ranked, (ranked.c.watch == ExportReading.watch)
                                                  & (ranked.c.version == ExportReading.version))
            .where(ranked.c.rank == 1).order_by(ExportReading.observed.desc(), ExportReading.watch, ranked.c.need_id)
            .limit(limit * 4))
    result = []
    for row, allowed_need in session.exec(stmt):
        reading = json.loads(row.payload)
        for name in ('baseline', 'target', 'share', 'share_pending'):
            if name == 'share_pending' and reading.get('share'):
                continue
            payload = _weekly_payload(reading.get(name), name)
            if payload is not None:
                try:
                    key = need_key(payload['query'])
                except ValueError:
                    continue
                if allowed_need is not None and key != allowed_need:
                    continue
                result.append(dict(need_id=key, version=row.version,
                                   observed_at=_stamp(row.observed), origin='weekly', watch_id=row.watch,
                                   fingerprint=_signature(payload), payload=payload))
    return result


def latest(session, matter_id, *, as_of=None, limit=120):
    """Latest known vintage of each associated statistical cell at an exclusive cutoff."""
    invalid = trade.invalid_watch_keys(session, matter_id)
    periods = _periods(invalid, matter_id)
    # Opening a subscription also grants the latest already-held vintage. The
    # exclusive close caps that grant permanently until the next subscription.
    has_access = select(periods.c.need_id).where(periods.c.need_id == TradeObservationVersion.need_id,
                       _before_close(TradeObservationVersion.observed_at, periods.c.ended_at))
    if as_of is not None:
        has_access = has_access.where(periods.c.started_at < _stamp(as_of))
    numbered = (select(TradeObservationVersion.need_id, TradeObservationVersion.version,
                      func.row_number().over(partition_by=TradeObservationVersion.need_id,
                      order_by=TradeObservationVersion.version.desc()).label('rank'))
                .where(has_access.exists()))
    if as_of is not None:
        numbered = numbered.where(TradeObservationVersion.observed_at < _stamp(as_of))
    ranked = numbered.subquery()
    stmt = (select(TradeObservationVersion).join(ranked, (ranked.c.need_id == TradeObservationVersion.need_id)
                                 & (ranked.c.version == TradeObservationVersion.version))
            .where(ranked.c.rank == 1)
            .order_by(TradeObservationVersion.observed_at.desc(), TradeObservationVersion.need_id).limit(limit))
    points = [_native_snapshot(row) for row in session.exec(stmt)]
    points.extend(_weekly_snapshots(session, _watch_links(periods, invalid, matter_id), as_of, limit))
    points.sort(key=lambda point: (point['observed_at'], point['origin'] == 'ledger',
                                  point['version'], point['need_id'], point.get('watch_id', '')), reverse=True)
    unique = {}
    for point in points:
        unique.setdefault(point['need_id'], point)
        if len(unique) >= limit:
            break
    return list(unique.values())


def changes(session, start, end, limit=40):
    """Find matters given a new observation or access to an existing vintage."""
    lower, upper = _stamp(start), _stamp(end)
    old_lower, old_upper = _old_bound(start), _old_bound(end)
    invalid = trade.invalid_watch_keys(session)
    periods = _periods(invalid)
    point = TradeObservationVersion
    native = (select(periods.c.matter_id, point.observed_at.label('clock'))
              .join(point, point.need_id == periods.c.need_id)
              .where(point.observed_at >= lower, point.observed_at < upper,
                     periods.c.started_at <= point.observed_at, _before_close(point.observed_at, periods.c.ended_at)))
    # Rejoining after a pause makes the current shared vintage visible again.
    acquired = select(point.need_id).where(point.need_id == periods.c.need_id,
                                          point.observed_at < periods.c.started_at).exists()
    new_link = select(periods.c.matter_id, periods.c.started_at).where(
        periods.c.started_at >= lower, periods.c.started_at < upper, ~periods.c.owner.startswith('weekly:'),
        _before_close(periods.c.started_at, periods.c.ended_at), acquired)
    links = _watch_links(periods, invalid)
    clock = _legacy_stamp(ExportReading.observed)
    weekly = (select(links.c.matter_id, clock).join(ExportReading, ExportReading.watch == links.c.watch_id)
              .where(ExportReading.observed >= old_lower, ExportReading.observed < old_upper,
                     links.c.started_at <= clock, _before_close(clock, links.c.ended_at)))
    observations = union_all(native, weekly, new_link).subquery()
    last_change = func.max(observations.c.clock)
    stmt = (select(observations.c.matter_id, last_change).group_by(observations.c.matter_id)
            .order_by(last_change.desc(), observations.c.matter_id).limit(limit))
    return [(matter, _instant(at)) for matter, at in session.exec(stmt)]


def _point_ref(point):
    return {key: point[key] for key in ('need_id', 'version', 'observed_at', 'fingerprint', 'origin', 'watch_id')
            if key in point}


def _scope(point):
    payload = point['payload']
    query = payload['query']
    return (query['source'], query['metric'], query['reporter_code'], query['partner_code'], query['flow_code'],
            query['classification_code'], query['cmd_code'], payload['unit'])


def _dec(value):
    return Decimal(str(value))


def _finite(value):
    result = float(value)
    return result if isfinite(result) else None


def _measure(points):
    samples = [point['payload'] for point in points]
    if len(samples) == 1:
        return _dec(samples[0]['value'])
    if samples[0]['unit'] == 'percent':
        partner = sum(_dec(row['components']['partner_usd']) for row in samples)
        world = sum(_dec(row['components']['world_usd']) for row in samples)
        return partner / world * 100
    return sum(_dec(row['value']) for row in samples)


def _quantity_comparison(current, baseline):
    units = {row['payload']['quantity']['unit'] if row['payload']['quantity'] else None
             for row in (*current, *baseline)}
    if len(units) != 1 or None in units:
        return None
    a, b = (sum(_dec(row['payload']['quantity']['value']) for row in group) for group in (current, baseline))
    values = [_finite(item) for item in (a, b, a-b)]
    if None in values:
        return None
    return dict(unit=units.pop(), current=values[0], baseline=values[1], difference=values[2],
                relative_pct=_finite((a-b)/b*100) if b else None)


def _compare(current, baseline, period, baseline_period, *, market_code=None, baseline_market_code=None):
    data = current[-1]['payload']
    a, b = _measure(current), _measure(baseline)
    value, before, difference = _finite(a), _finite(b), _finite(a-b)
    if value is None or before is None or difference is None:
        return None
    row = dict(metric=data['query']['metric'], unit=data['unit'], query=data['query'], period=period,
               baseline_period=baseline_period, current=value, baseline=before, difference=difference,
               relative_pct=_finite((a-b)/b*100) if b and data['unit'] != 'percent' else None,
               current_refs=[_point_ref(point) for point in current],
               baseline_refs=[_point_ref(point) for point in baseline])
    quantity = _quantity_comparison(current, baseline)
    if quantity is not None:
        row['quantity_comparison'] = quantity
    if market_code is not None:
        row.update(market_code=market_code, baseline_market_code=baseline_market_code)
    return row


def _calendar_rows(points):
    years, seasons = [], []
    present = {point['payload']['query']['period']: point for point in points}
    ordered = sorted(present.items(), reverse=True)
    delta = None
    if len(ordered) >= 2:
        (after, recent), (before, prior) = ordered[:2]
        delta = _compare([recent], [prior], after, before)
    for period, current in ordered:
        year, month = int(period[:4]), int(period[4:])
        if year <= 1000:
            continue
        old = f'{year-1:04d}{month:02d}'
        baseline = present.get(old)
        if baseline:
            years.append(_compare([current], [baseline], period, old))
        if month % 3 == 0:
            periods = (tuple(f'{year-delta:04d}{m:02d}' for m in range(month-2, month+1)) for delta in (0, 1))
            recent, prior = ([present.get(item) for item in names] for names in periods)
            if all(recent) and all(prior):
                quarter = month // 3
                seasons.append(_compare(recent, prior, f'{year}-Q{quarter}', f'{year-1}-Q{quarter}'))
    return years, seasons, delta


def _peer_groups(points):
    groups = defaultdict(dict)
    for point in points:
        scope = list(_scope(point))
        # Export/import amount uses the partner; a market share uses the reporting market.
        index = 2 if scope[1] == 'import_share' else 3
        market, scope[index] = scope[index], None
        if market:
            groups[(point['payload']['query']['period'], *scope)][market] = point
    return groups


def comparisons(points):
    """Compare equivalent monthly cells; never fill missing months or infer effects."""
    present = [point for point in points if point['payload']['value'] is not None]
    series = defaultdict(list)
    for point in present:
        series[_scope(point)].append(point)
    years, seasons, peers, deltas = [], [], [], []
    for group in series.values():
        annual, quarterly, delta = _calendar_rows(group)
        years.extend(row for row in annual if row is not None)
        seasons.extend(row for row in quarterly if row is not None)
        if delta is not None:
            deltas.append(delta)
    for scope, group in sorted(_peer_groups(present).items(), reverse=True):
        period = scope[0]
        if len(peers) >= COMPARISON_LIMIT:
            break
        for (ref_code, reference), (current_code, current) in combinations(sorted(group.items()), 2):
            row = _compare([current], [reference], period, period, market_code=current_code,
                           baseline_market_code=ref_code)
            if row:
                peers.append(row)
            if len(peers) >= COMPARISON_LIMIT:
                break
    order = lambda row: (row['period'], row['current_refs'][0]['need_id'])
    return dict(status='descriptive' if years or seasons or peers or deltas else 'insufficient_data',
                note=NOTE, yoy=sorted(years, key=order, reverse=True)[:COMPARISON_LIMIT],
                season=sorted(seasons, key=order, reverse=True)[:COMPARISON_LIMIT], markets=peers,
                period_delta=sorted(deltas, key=order, reverse=True)[:COMPARISON_LIMIT])

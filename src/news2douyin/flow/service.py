"""Source-independent intake and fanout; all writes belong to the caller's transaction."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from itertools import islice
import json
from urllib.parse import urlsplit

from sqlalchemy import case, func, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select

from ..storage.models import utc_now_iso
from .models import FlowDelivery, FlowFilterFailure, FlowObservation, FlowSubscription
from .rules import DEFAULT_TRADE_KINDS, DIMENSIONS, RuleIndex, definition, match_fields, slug


DEFAULT_KEY = 'external_trade'
PREVIEW_MAX = 2000


def _insert(session, cls):
    return pg_insert(cls) if session.get_bind().dialect.name == 'postgresql' else sqlite_insert(cls)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _string(value, field, size, *, required=False):
    if not isinstance(value, str) or len(value) > size or '\x00' in value or (required and not value.strip()):
        raise ValueError(f'{field} 无效或过长')
    return value.strip()


def _stamp(value, *, day_ok=False):
    if day_ok and len(value) == 10:
        return date.fromisoformat(value).isoformat()
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('时间戳必须包含时区')
    return dt.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _attributes(value):
    if value is None:
        return '{}'
    if not isinstance(value, dict) or len(value) > 64:
        raise ValueError('观测属性须为有界 JSON 对象')
    try:
        raw = _json(value)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError('观测属性不是有效 JSON') from exc
    if len(raw.encode('utf8')) > 32768 or '\\u0000' in raw:
        raise ValueError('观测属性过大或包含空字符')
    return raw


def _row(*, kind, source, subject_id, version, title, evidence_ref, publisher='', url='',
         observed_at='', published_at='', mode='live', attributes=None, **extra):
    if extra or mode not in ('live', 'history'):
        raise ValueError('未知观测字段或采集模式')
    kind, source = slug(kind, '观测类型'), slug(source, '采集渠道')
    subject_id = _string(subject_id, '对象编号', 1024, required=True)
    version = _string(version, '版本', 512, required=True)
    url = _string(url, '链接', 4096)
    if url:
        try:
            link = urlsplit(url)
            if link.scheme not in ('http', 'https') or not link.hostname or link.username or link.password:
                url = ''
        except ValueError:
            url = ''
    attributes_json = _attributes(attributes)
    record_count = valid_count = None
    if kind == 'gdelt_batch' and attributes:
        counts = [attributes.get(name) for name in ('rows', 'valid_rows')]
        if any(value is not None and (type(value) is not int or not 0 <= value <= 2**63-1) for value in counts):
            raise ValueError('归档批次记录数无效')
        record_count, valid_count = counts
    return dict(identity=sha256(_json([source, kind, subject_id, version]).encode()).hexdigest(),
                kind=kind, source=source, subject_id=subject_id, version=version,
                title=_string(title, '标题', 4096), evidence_ref=_string(evidence_ref, '证据编号', 4096, required=True),
                publisher=_string(publisher, '发布方', 512), url=url, mode=mode,
                observed_at=_stamp(observed_at or utc_now_iso()),
                published_at=_stamp(published_at, day_ok=True) if published_at else '',
                attributes_json=attributes_json, record_count=record_count, valid_count=valid_count, recorded_at=utc_now_iso())


_PUBLIC_FIELDS = ('id', 'kind', 'source', 'subject_id', 'version', 'observed_at', 'published_at',
                  'recorded_at', 'title', 'url', 'publisher', 'mode', 'evidence_ref')


def observation(row):
    return {**{name: getattr(row, name) for name in _PUBLIC_FIELDS},
            'attributes': json.loads(row.attributes_json)}


def _new_observation(data, obs_id):
    # A live predicate and a replay see the same versioned public fields.
    return {**{name: data[name] for name in _PUBLIC_FIELDS if name != 'id'}, 'id': obs_id,
            'attributes': json.loads(data['attributes_json'])}


def _subscription(row):
    return dict(key=row.key, label=row.label, target=row.target, enabled=row.enabled, **json.loads(row.rule_json))


def subscriptions(session):
    rows = session.exec(select(FlowSubscription).order_by(FlowSubscription.key).execution_options(populate_existing=True))
    return [_subscription(row) for row in rows]


def _config_row(key, label, target, enabled, rules):
    if not isinstance(enabled, bool):
        raise ValueError('订阅启用开关须为布尔值')
    return dict(key=slug(key, '订阅编号'), label=_string(label, '订阅名称', 150, required=True),
                target=slug(target, '目标编号'), enabled=enabled, rule_json=_json(definition(**rules)),
                updated_at=utc_now_iso())


def ensure_defaults(session):
    """Insert once. Startup may run concurrently and must preserve operator edits."""
    data = _config_row(DEFAULT_KEY, '外贸研究', DEFAULT_KEY, True,
                       dict(kinds=DEFAULT_TRADE_KINDS, trade_only=True))
    session.execute(_insert(session, FlowSubscription).values(**data).on_conflict_do_nothing(
        index_elements=[FlowSubscription.key]))


def save_subscription(session, key, *, label, target=DEFAULT_KEY, enabled=True, **rules):
    data = _config_row(key, label, target, enabled, rules)
    if rules.get('python_filter') is not None:
        from .strategies import resolve
        resolve(session, rules['python_filter'])
    stmt = _insert(session, FlowSubscription).values(**data)
    session.execute(stmt.on_conflict_do_update(index_elements=[FlowSubscription.key],
                                              set_={k: v for k, v in data.items() if k != 'key'}))
    return dict(key=key, label=data['label'], target=target, enabled=enabled, **json.loads(data['rule_json']))


def _followed_policies(session, items):
    keys = list({(item['source'], item['subject_id']) for item in items
                 if item['kind'] in ('policy_notice', 'policy_attachment')})
    followed = set()
    for start in range(0, len(keys), 200):
        query = select(FlowObservation.source, FlowObservation.subject_id).join(
            FlowDelivery, FlowDelivery.obs_id == FlowObservation.id).where(
            tuple_(FlowObservation.source, FlowObservation.subject_id).in_(keys[start:start+200]),
            FlowObservation.kind.in_(('policy_notice', 'policy_attachment')),
            FlowDelivery.target == DEFAULT_KEY).distinct()
        followed.update(tuple(row) for row in session.exec(query))
    return followed


def _decisions(session, shortlist):
    """Batch each distinct version and parameter set, sharing work between subscriptions."""
    groups = defaultdict(list)
    group_keys = {}
    for rule, item, field_reason in shortlist:
        ref = rule.get('python_filter')
        if ref is None:
            yield rule, item, True, field_reason
        else:
            if rule['key'] not in group_keys:
                group_keys[rule['key']] = _json(ref)
            groups[group_keys[rule['key']]].append((rule, item, field_reason))

    if groups:
        from .external import filter_input_batches
        from .python_filter import evaluate_rows
        from .strategies import resolve
    for candidates in groups.values():
        ref = candidates[0][0]['python_filter']
        unique = {item['id']: item for _, item, _ in candidates}
        try:
            source = resolve(session, ref).source
        except ValueError as exc:
            outcomes = dict.fromkeys(unique, (None, str(exc)))
        else:
            outcomes = {}
            for batch in filter_input_batches(session, list(unique.values())):
                ids = [item['id'] for item in batch]
                try:
                    answers = evaluate_rows(source, batch, ref['params'])
                    outcomes.update(zip(ids, answers, strict=True))
                except ValueError as exc:
                    outcomes.update(dict.fromkeys(ids, (None, str(exc))))
        for rule, item, field_reason in candidates:
            passed, reason = outcomes[item['id']]
            # Keep the pinned implementation visible even when field reasons are long.
            prefix = f"{ref['key']} v{ref['version']}"
            yield rule, item, passed, f'{prefix} · {reason} · {field_reason}'


def _record_filter_errors(session, failures):
    if not failures:
        return
    # Aggregate failures per subscription/version, including how many observations were affected.
    moment = utc_now_iso()
    rows = [dict(subscription_key=key, strategy_key=strategy, version=version, count=count,
                 observation_id=obs_id, detail=reason[:1500], last_failed_at=moment)
            for (key, strategy, version), (count, obs_id, reason) in sorted(failures.items())]
    for start in range(0, len(rows), 60):
        ins = _insert(session, FlowFilterFailure).values(rows[start:start+60])
        latest = ins.excluded.last_failed_at >= FlowFilterFailure.last_failed_at
        session.execute(ins.on_conflict_do_update(
            index_elements=['subscription_key', 'strategy_key', 'version'],
            set_=dict(count=FlowFilterFailure.count + ins.excluded.count,
                      observation_id=case((latest, ins.excluded.observation_id), else_=FlowFilterFailure.observation_id),
                      detail=case((latest, ins.excluded.detail), else_=FlowFilterFailure.detail),
                      last_failed_at=case((latest, ins.excluded.last_failed_at), else_=FlowFilterFailure.last_failed_at))))


def filter_failures(session, limit=20):
    rows = session.exec(select(FlowFilterFailure).order_by(FlowFilterFailure.last_failed_at.desc(),
                        FlowFilterFailure.subscription_key).limit(_limit(limit)))
    fields = ('subscription_key', 'strategy_key', 'version', 'count', 'observation_id', 'detail', 'last_failed_at')
    return [{name: getattr(row, name) for name in fields} for row in rows]


def _route(session, items, index):
    items = list(items)
    followed = _followed_policies(session, items)
    receipts = defaultdict(list)
    failures = {}
    newly_followed = set()
    initial_trade = set()

    def apply(shortlist):
        for rule, item, passed, reason in _decisions(session, shortlist):
            if rule['key'] == DEFAULT_KEY and rule['target'] == DEFAULT_KEY:
                initial_trade.add(item['id'])
            if passed is None:
                ref = rule['python_filter']
                key = (rule['key'], ref['key'], ref['version'])
                old = failures.get(key)
                failures[key] = ((old[0] if old else 0) + 1, item['id'], reason)
            elif passed:
                receipts[(item['id'], rule['target'])].append((rule['key'], reason))
                if rule['target'] == DEFAULT_KEY and item['kind'] == 'policy_notice':
                    newly_followed.add((item['source'], item['subject_id']))

    apply((rule, item, reason) for item in items for rule, reason in index.coarse_matches(item, followed))
    # Extend the default follow-up rule only from notices actually accepted, including the Python verdict.
    newly_followed.difference_update(followed)
    if newly_followed and index.trade_rule:
        followups = ((index.trade_rule, item, reason) for item in items
                     if item['id'] not in initial_trade and item['kind'] in ('policy_notice', 'policy_attachment')
                     and (item['source'], item['subject_id']) in newly_followed
                     and (reason := match_fields(index.trade_rule, item, following=True)))
        apply(followups)
    _record_filter_errors(session, failures)
    deliveries = []
    for (obs_id, target), reasons in receipts.items():
        reasons.sort()
        deliveries.append(dict(obs_id=obs_id, target=target, subscription_key=reasons[0][0],
                               reason='；'.join(f'{key} · {reason}' for key, reason in reasons)[:4000],
                               state='pending', detail='', received_at='', routed_at=utc_now_iso()))
    count = 0
    for start in range(0, len(deliveries), 60):
        stmt = _insert(session, FlowDelivery).values(deliveries[start:start+60]).on_conflict_do_nothing(
            index_elements=[FlowDelivery.target, FlowDelivery.obs_id]).returning(FlowDelivery.id)
        count += len(session.execute(stmt).all())
    return count


def _new(session, rows, index):
    # De-duplicate the batch before INSERT also handles repeated rows under PostgreSQL.
    ordered = {item['identity']: item for item in rows}
    values = [ordered[key] for key in sorted(ordered)]
    statement = _insert(session, FlowObservation).values(values).on_conflict_do_nothing(
        index_elements=[FlowObservation.identity]).returning(FlowObservation.id, FlowObservation.identity)
    new = session.execute(statement).all()
    if new:
        items = (_new_observation(ordered[key], new_id) for new_id, key in new)
        _route(session, items, index)
    return len(new)


def publish_many(session, items):
    """Persist observations + subscription receipts atomically in bounded batches."""
    records = iter(items)
    index = None
    inserted = 0
    batch_size = 300 if session.get_bind().dialect.name == 'postgresql' else 50
    while part := list(islice(records, batch_size)):
        if index is None:
            index = RuleIndex(subscriptions(session))
        inserted += _new(session, [_row(**item) for item in part], index)
    return inserted


def publish(session, **item):
    data = _row(**item)
    _new(session, [data], RuleIndex(subscriptions(session)))
    return session.exec(select(FlowObservation).where(FlowObservation.identity == data['identity'])).one()


def set_delivery_state(session, delivery_id, *, state, detail=''):
    states = ('pending', 'processing', 'waiting_configuration', 'queued', 'accepted', 'delivered', 'retry', 'failed', 'skipped')
    if state not in states:
        raise ValueError('未知投递状态')
    row = session.get(FlowDelivery, delivery_id)
    if row is None:
        raise ValueError('投递不存在')
    row.state = state
    row.detail = _string(detail, '投递说明', 4000)
    if state in ('accepted', 'delivered') and not row.received_at:
        row.received_at = utc_now_iso()
    session.add(row)
    return row


def _since(hours):
    if not isinstance(hours, int) or not 1 <= hours <= 168:
        raise ValueError('查询时段须为 1 至 168 小时')
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec='seconds').replace('+00:00','Z')


def _limit(value):
    if not isinstance(value, int) or not 1 <= value <= 100:
        raise ValueError('展示条数须为 1 至 100')
    return value


def preview(session, key, *, rule=None, hours=168, limit=25):
    """Dry run, including for unsaved and disabled rules; never enqueue historical research."""
    if rule is not None:
        candidate = {k: v for k, v in rule.items() if k not in ('key', 'label', 'target', 'enabled')}
        criteria = definition(**candidate)
        target = rule.get('target', DEFAULT_KEY)
    else:
        saved = session.get(FlowSubscription, key, populate_existing=True)
        if not saved:
            raise ValueError('订阅不存在')
        criteria = json.loads(saved.rule_json)
        target = saved.target
    start = _since(hours)
    _limit(limit)
    query = select(FlowObservation).where(FlowObservation.recorded_at >= start)
    # A quiet publisher must remain visible even when the week has millions of
    # unrelated rows. Narrow by exact criteria before applying the sample cap.
    for name, field in DIMENSIONS.items():
        if criteria[name]:
            query = query.where(getattr(FlowObservation, field).in_(criteria[name]))
    if not criteria['include_history']:
        query = query.where(FlowObservation.mode == 'live')
    rows = session.exec(query.order_by(FlowObservation.recorded_at.desc(), FlowObservation.id.desc())
                        .limit(PREVIEW_MAX + 1)).all()
    rule = {**criteria, 'key': key, 'target': target}
    if ref := rule.get('python_filter'):
        from .strategies import resolve
        resolve(session, ref)
    items = [observation(row) for row in rows[:PREVIEW_MAX]]
    followed = _followed_policies(session, items) if key == DEFAULT_KEY and target == DEFAULT_KEY else set()
    shortlist = []
    answers = {}
    for item in items:
        following = (item['kind'] in ('policy_notice', 'policy_attachment')
                     and (item['source'], item['subject_id']) in followed)
        reason = match_fields(criteria, item, following=following)
        if reason:
            shortlist.append((rule, item, reason))
    for _, item, passed, reason in _decisions(session, shortlist):
        answers[item['id']] = (passed, reason)
    matches, misses, errors = [], [], []
    n_matches = n_errors = 0
    for item in items:
        passed, reason = answers.get(item['id'], (False, '未通过字段或内容条件'))
        if passed is None:
            n_errors += 1
            dest = errors
        elif passed:
            n_matches += 1
            dest = matches
        else:
            dest = misses
        if len(dest) < limit:
            dest.append({**item, 'reason': reason})
    return dict(hours=hours, total_examined=len(items), matched=n_matches, errors=n_errors,
                samples=matches, unmatched_samples=misses, error_samples=errors, truncated=len(rows)>PREVIEW_MAX)


def snapshot(session, *, hours=24, source='', target='', limit=40, offset=0):
    """Actual recorded counts, grouped by unit; edges count deliveries, not documents."""
    if type(offset) is not int or not 0 <= offset <= 10000:
        raise ValueError('页起点应在 0 至 10000 之间')
    start = _since(hours)
    source_filter = [FlowObservation.source == source] if source else []
    target_filter = [FlowDelivery.target == target] if target else []
    amt = func.count()
    source_rows = session.exec(select(FlowObservation.source, FlowObservation.kind, amt,
                                     func.sum(FlowObservation.record_count), func.sum(FlowObservation.valid_count))
        .where(FlowObservation.recorded_at >= start, *source_filter)
        .group_by(FlowObservation.source, FlowObservation.kind)
        .order_by(FlowObservation.source, FlowObservation.kind)).all()
    delivery_rows = session.exec(select(FlowObservation.source,FlowDelivery.target,FlowDelivery.state,amt)
        .join(FlowObservation, FlowObservation.id == FlowDelivery.obs_id)
        .where(FlowDelivery.routed_at >= start, *source_filter, *target_filter)
        .group_by(FlowObservation.source,FlowDelivery.target,FlowDelivery.state)
        .order_by(FlowObservation.source,FlowDelivery.target,FlowDelivery.state)).all()
    query = select(FlowObservation, FlowDelivery).join(FlowDelivery, FlowDelivery.obs_id == FlowObservation.id,
                                                       isouter=not bool(target))
    recent = session.exec(query.where(FlowObservation.recorded_at >= start, *source_filter, *target_filter)
        .order_by(FlowObservation.recorded_at.desc(), FlowObservation.id.desc(), FlowDelivery.id.desc())
        .offset(offset).limit(_limit(limit) + 1)).all()
    return dict(hours=hours, has_more=len(recent) > limit,
                sources=[dict(source=src, kind=kind, count=count,
                              raw_rows=int(raw) if raw is not None else None,
                              valid_rows=int(valid) if valid is not None else None)
                         for src, kind, count, raw, valid in source_rows],
                edges=[dict(source=src, target=dst, state=state, count=count)
                       for src, dst, state, count in delivery_rows],
                recent=[dict(**observation(obs), target=d.target if d else '', reason=d.reason if d else '',
                             state=d.state if d else '', detail=d.detail if d else '',
                             received_at=d.received_at if d else '', routed_at=d.routed_at if d else '')
                        for obs,d in recent[:limit]])

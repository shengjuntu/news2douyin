"""Catalog of source filters and daily selectors. Callers own each transaction."""
import hashlib
import json

from sqlalchemy import update
from sqlmodel import select

from ..digest import selection
from ..digest.service import worker_enabled
from ..storage.articles import lock_news
from ..storage.models import utc_now_iso
from . import python_filter
from .models import FlowFilterVersion, FlowObservation, FlowSubscription
from .rules import slug

_FIELD_RULES = 'field_rules'
_TRADE_SIGNAL = 'trade_signal'


def _params(value):
    if not isinstance(value, dict):
        raise ValueError('策略参数须为 JSON 对象')
    try:
        encoded = json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(',', ':'))
        if len(encoded.encode('utf-8')) > 8192 or '\\u0000' in encoded:
            raise ValueError('策略参数过长或含空字符')
        return json.loads(encoded)
    except (TypeError, RecursionError, UnicodeError) as exc:
        raise ValueError('策略参数须为有效 JSON') from exc


def normalize_ref(ref):
    if not isinstance(ref, dict) or not {'key', 'version'} <= ref.keys() <= {'key', 'version', 'params'}:
        raise ValueError('过滤器引用须包含策略编号和版本，可附带参数')
    version = ref['version']
    if type(version) is not int or not 1 <= version <= 2**31-1:
        raise ValueError('过滤器版本须为正整数')
    return dict(key=slug(ref['key'], '策略编号'), version=version, params=_params(ref.get('params', {})))


def get_version(session, key, version):
    ident = normalize_ref({'key': key, 'version': version})
    row = session.get(FlowFilterVersion, (ident['key'], version), populate_existing=True)
    if row is None:
        raise ValueError('未找到指定版本的过滤器')
    return row


def resolve(session, ref):
    ref = normalize_ref(ref)
    row = get_version(session, ref['key'], ref['version'])
    if row.state != 'published':
        raise ValueError('订阅只能引用已发布的过滤器版本')
    return row


def create_draft(session, *, key, label, source):
    key = slug(key, '策略编号')
    if key in {_FIELD_RULES, _TRADE_SIGNAL}:
        raise ValueError('该策略编号已由内置过滤器使用')
    if not isinstance(label, str) or not label.strip() or len(label) > 150 or '\x00' in label:
        raise ValueError('策略名称须为 1 至 150 个字符')
    label = label.strip()
    python_filter.validate_source(source)
    digest = hashlib.sha256(source.encode('utf-8')).hexdigest()
    lock_news(session, 'flow-filter:' + key)
    previous = session.exec(select(FlowFilterVersion).where(FlowFilterVersion.key == key)
                            .order_by(FlowFilterVersion.version.desc()).limit(1)).first()
    # A retried upload of the current file reopens the same revision.
    if previous and previous.digest == digest and previous.label == label:
        return previous
    row = FlowFilterVersion(key=key, version=previous.version + 1 if previous else 1, label=label,
                            source=source, digest=digest, created_at=utc_now_iso())
    session.add(row)
    session.flush()
    return row


def trial(session, key, version, *, params=None, limit=12, source=''):
    from .external import filter_input_batches
    from .service import observation

    row = get_version(session, key, version)
    params = _params({} if params is None else params)
    if type(limit) is not int or not 1 <= limit <= 25:
        raise ValueError('一次试跑可选 1 至 25 条归档观测')
    query = select(FlowObservation)
    if source:
        query = query.where(FlowObservation.source == slug(source, '采集来源'))
    records = session.exec(query.order_by(FlowObservation.recorded_at.desc(), FlowObservation.id.desc())
                           .limit(limit)).all()
    samples = []
    if records:
        items = [observation(record) for record in records]
        results = [result for batch in filter_input_batches(session, items)
                   for result in python_filter.evaluate(row.source, batch, params)]
        for item, (matched, reason) in zip(items, results, strict=True):
            samples.append(dict(id=item['id'], source=item['source'], title=item['title'],
                                matched=matched, reason=reason))
        if row.state == 'draft':
            session.exec(update(FlowFilterVersion).where(FlowFilterVersion.key == key,
                         FlowFilterVersion.version == version, FlowFilterVersion.state == 'draft')
                         .values(tested_at=utc_now_iso(), sample_count=len(samples)))
    return dict(samples=samples, examined=len(samples), matched=sum(s['matched'] for s in samples))


def publish_version(session, key, version):
    # A successful trial on this immutable source revision is a publication prerequisite.
    row = get_version(session, key, version)
    if row.state == 'published':
        return row
    if not row.tested_at or not row.sample_count:
        raise ValueError('请先在真实归档观测上成功试跑此版本')
    session.exec(update(FlowFilterVersion).where(FlowFilterVersion.key == key,
                 FlowFilterVersion.version == version, FlowFilterVersion.state == 'draft',
                 FlowFilterVersion.sample_count > 0).values(state='published', published_at=utc_now_iso()))
    return get_version(session, key, version)


def daily_settings():
    enabled = worker_enabled()
    try:
        key, limit = selection.configured_selection()
        return dict(key=key, limit=limit, enabled=enabled, error='')
    except (OSError, ValueError) as exc:
        return dict(key='', limit=None, enabled=enabled, error=str(exc))


def catalog(session):
    enabled_rules = [json.loads(raw) for raw in session.exec(select(FlowSubscription.rule_json)
                                                           .where(FlowSubscription.enabled.is_(True)))]
    bound = {(ref['key'], ref['version']) for rule in enabled_rules if (ref := rule.get('python_filter'))}
    entries = [
        dict(key=_FIELD_RULES, label='来源与字段条件', version=1, kind='filter', implementation='builtin',
             state='built_in', active=any(any(rule.get(k) for k in ('kinds', 'sources', 'publishers',
                                                                   'subjects', 'terms')) for rule in enabled_rules)),
        dict(key=_TRADE_SIGNAL, label='涉贸信号', version=1, kind='filter', implementation='builtin',
             state='built_in', active=any(rule.get('trade_only') for rule in enabled_rules)),
    ]
    # Source bytes stay out of list requests, including when many old versions exist.
    fields = (FlowFilterVersion.key, FlowFilterVersion.version, FlowFilterVersion.label,
              FlowFilterVersion.state, FlowFilterVersion.tested_at, FlowFilterVersion.sample_count)
    versions = session.exec(select(*fields).order_by(FlowFilterVersion.key, FlowFilterVersion.version.desc()))
    for key, version, label, state, tested, count in versions:
        entries.append(dict(key=key, label=label, version=version, kind='filter', implementation='python',
                            state=state, active=(key, version) in bound, tested_at=tested, sample_count=count))
    current = daily_settings()
    builtins = {item.id: item for item in selection.STRATEGIES.all()}
    for key in selection.list_selection_strategies():
        builtin = builtins.get(key)
        entries.append(dict(key=key, label=builtin.label if builtin else key, version=builtin.version if builtin else '',
                            kind='selection', implementation='builtin' if builtin else 'entry_point',
                            state='built_in' if builtin else 'installed',
                            active=current['enabled'] and key == current['key']))
    return entries

"""Change the registry in a short transaction shared with its caller."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import insert, text, update
from sqlmodel import Session, select

from ..storage.articles import lock_news
from ..trade_observations import MonthlyQuery
from ..trade_review.models import TradeMatterHeader
from .models import TradeDataNeed, TradeNeedChange, TradeNeedStream, TradeResearchMatter, TradeSubscription, TradeSubscriptionPeriod


LOCK_NAME = 'trade-needs:registry'
_STREAM_NAME = 'monthly'
_IDENT = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9:_/-]{0,119}\Z')


def _stamp():
    return datetime.now(timezone.utc).isoformat()


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _lock(session):
    transaction = session.get_transaction()
    if transaction is not None and session.info.get(LOCK_NAME) is transaction:
        return
    # Serialization includes subscribers and sequences. A change committed after
    # a later cursor was read must never receive a smaller sequence number.
    lock_news(session, LOCK_NAME)
    session.info[LOCK_NAME] = session.get_transaction()


def _identifier(value):
    if not isinstance(value, str) or not _IDENT.fullmatch(value):
        raise ValueError('研究事项或订阅标识无效')
    return value


def _source_url(value):
    if not value:
        return ''
    value = value.strip()
    url = urlsplit(value)
    if (len(value) > 2048 or any(ord(c) < 33 for c in value) or '\\' in value
            or url.scheme not in ('https', 'http') or not url.hostname or url.username or url.password):
        raise ValueError('研究事项来源网址无效')
    return value


def normalize_query(query):
    raw = query.params() if isinstance(query, MonthlyQuery) else query
    if not isinstance(raw, dict):
        raise ValueError('贸易观测须提供完整查询条件')
    for key in ('reporter_code', 'partner_code'):
        if type(raw.get(key)) is not int:
            raise ValueError('贸易观测报告方与伙伴编码须为整数')
    for key in ('metric', 'flow_code', 'classification_code', 'cmd_code', 'period'):
        if not isinstance(raw.get(key), str):
            raise ValueError('贸易观测须提供完整查询条件')
    for key in ('source', 'currency'):
        if key in raw and raw[key] is not None and not isinstance(raw[key], str):
            raise ValueError('贸易观测来源或币种无效')
    try:
        query = MonthlyQuery(**raw)
    except (TypeError, ValueError) as exc:
        raise ValueError('贸易观测的查询条件无效') from exc
    if query.metric == 'trade_value' and query.reporter_code != 156:
        raise ValueError('贸易金额需求目前支持中国报告方')
    return query.params()


def need_key(query):
    return sha256(_json(normalize_query(query)).encode()).hexdigest()


def _remember_header(session, matter):
    stamp = datetime.fromisoformat(matter.updated_at.replace('Z','+00:00')).astimezone(timezone.utc)
    known_at = stamp.isoformat(timespec='microseconds')
    if session.get(TradeMatterHeader, (matter.key, known_at)) is None:
        session.add(TradeMatterHeader(matter_id=matter.key, known_at=known_at,
                                      title=matter.title, source_url=matter.source_url, note=matter.note))


def save_matter(session: Session, key: str, title: str, *, source_url='', note=''):
    """Save the independent research matter without generating feed changes."""
    _identifier(key)
    title, source_url, note = title.strip(), _source_url(source_url), note.strip()
    if not title or len(title) > 240 or len(note) > 1600:
        raise ValueError('请填写有效的研究事项名称和说明')
    _lock(session)
    matter = session.get(TradeResearchMatter, key)
    if matter is None:
        now = _stamp()
        matter = TradeResearchMatter(key=key, title=title, source_url=source_url, note=note,
                                     created_at=now, updated_at=now)
        session.add(matter)
        session.flush()
        _remember_header(session, matter)
    elif (matter.title, matter.source_url, matter.note) != (title, source_url, note):
        _remember_header(session, matter)
        matter.title, matter.source_url, matter.note, matter.updated_at = title, source_url, note, _stamp()
        _remember_header(session, matter)
    session.flush()
    return matter


def _period_stamp(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc).isoformat(timespec='microseconds')


def _end_period(session, owner, need_id, ended):
    period = TradeSubscriptionPeriod
    session.execute(update(period).where(period.owner == owner, period.need_id == need_id,
                                         period.ended_at.is_(None)).values(ended_at=ended))


def replace_subscriptions(session: Session, owner: str, matter: str | None, queries):
    """Reconcile one owner's subscriptions without disturbing other owners."""
    _identifier(owner)
    if matter is not None:
        _identifier(matter)
    desired = {}
    for query in queries:
        payload = _json(normalize_query(query))
        desired[sha256(payload.encode()).hexdigest()] = payload
    if desired and matter is None:
        raise ValueError('登记观测需求前需选择研究事项')

    _lock(session)
    if desired and session.get(TradeResearchMatter, matter) is None:
        raise ValueError('研究事项不存在')
    previous = {row.need_id: row for row in session.exec(
        select(TradeSubscription).where(TradeSubscription.owner == owner))}
    changes = {key for key, row in previous.items() if row.active != (key in desired)}
    changes.update(desired.keys() - previous.keys())
    now = _stamp()
    boundary = _period_stamp(now)
    for key, payload in sorted(desired.items()):
        need = session.get(TradeDataNeed, key)
        if need is None:
            session.add(TradeDataNeed(key=key, query=payload, created_at=now, updated_at=now))
            session.flush()
        row = previous.get(key)
        if row is None or not row.active or row.matter_id != matter:
            if row is not None and row.active:
                _end_period(session, owner, key, boundary)
            session.add(TradeSubscriptionPeriod(owner=owner, need_id=key, matter_id=matter,
                                                started_at=boundary))
        if row is None:
            session.add(TradeSubscription(owner=owner, need_id=key, matter_id=matter,
                                          created_at=now, updated_at=now))
        elif not row.active or row.matter_id != matter:
            row.active, row.matter_id, row.updated_at = True, matter, now
    for key, row in previous.items():
        if key not in desired and row.active:
            _end_period(session, owner, key, boundary)
            row.active, row.updated_at = False, now
    session.flush()

    if changes:
        remaining = set(session.exec(select(TradeSubscription.need_id).where(
            TradeSubscription.need_id.in_(changes), TradeSubscription.active.is_(True)
        ).group_by(TradeSubscription.need_id)))
        for key in sorted(changes):
            need = session.get(TradeDataNeed, key)
            active = key in remaining
            if need.active != active:
                need.active, need.updated_at = active, now
                session.add(TradeNeedChange(need_id=key, active=active, query=need.query, created_at=now))
        session.flush()
    return tuple(sorted(desired))


def initialize(engine):
    # Initialization is idempotent across processes. The observed stream identity
    # belongs to the database and persists across service restarts.
    with Session(engine) as session:
        _lock(session)
        session.execute(text(
            'INSERT INTO tradeneedstream (name, stream_id) VALUES (:name, :stream_id) '
            'ON CONFLICT (name) DO NOTHING'
        ), {'name': _STREAM_NAME, 'stream_id': uuid4().hex})
        # The old ledger kept only the most recent transition for each owner/need.
        # An already closed subscription proves access immediately before closure,
        # not continuous membership back to creation. Preserve its final vintage
        # without attributing this matter's earlier history to unknown owners.
        old, period = TradeSubscription, TradeSubscriptionPeriod
        recorded = select(period.id).where(period.owner == old.owner, period.need_id == old.need_id).exists()
        rows = session.exec(select(old.owner, old.need_id, old.matter_id, old.active, old.updated_at)
                            .where(~recorded).order_by(old.owner, old.need_id).execution_options(yield_per=500))
        for batch in rows.partitions(500):
            values = []
            for owner, need, matter, active, changed_at in batch:
                boundary = _period_stamp(changed_at)
                values.append(dict(owner=owner, need_id=need, matter_id=matter,
                                   started_at=boundary, ended_at=None if active else boundary))
            session.execute(insert(period.__table__), values)
        session.commit()


def read_changes(session: Session, cursor: int, limit: int):
    stream = session.get(TradeNeedStream, _STREAM_NAME)
    if stream is None:
        raise RuntimeError('贸易需求流尚未初始化')
    rows = session.exec(select(TradeNeedChange).where(TradeNeedChange.seq > cursor).order_by(
        TradeNeedChange.seq).limit(limit + 1)).all()
    items = [{'seq': row.seq, 'need_id': row.need_id, 'active': row.active, 'query': json.loads(row.query)}
             for row in rows[:limit]]
    return {'contract_version': 1, 'stream_id': stream.stream_id, 'items': items,
            'next_cursor': items[-1]['seq'] if items else cursor, 'has_more': len(rows) > limit}

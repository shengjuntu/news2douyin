"""Read opt-in subscriptions for the issue's Beijing day of delivery."""

from collections import defaultdict
from itertools import islice

from sqlalchemy import tuple_, update
from sqlmodel import Session, select

from ..digest.calendar import day_bounds_utc
from ..flow.models import FlowDelivery, FlowObservation
from ..storage.models import utc_now_iso
from ..storage.utils import loads

TARGET = 'daily_finance'
PAGE_SIZE = 200
OUTCOMES = {
    'candidate': ('delivered', '已进入财经候选池，最终入选见当日版'),
    'no_source': ('skipped', '缺少有效的标题或原文链接'),
    'not_financial': ('skipped', '未匹配当日财经分类'),
    'batch': ('skipped', '归档批次只有数据规模，缺少单条报道'),
}


def _provider(record):
    if record.kind == 'gdelt_article':
        return 'gkg'
    if record.source == 'newsnow' and record.publisher in ('cls', 'wallstreetcn'):
        return record.publisher
    if record.source == 'mofcom':
        # The source monitors the whole ministry; the legacy finance feed covers trade remedies.
        return 'mofcom_policy'
    return record.source if record.source in ('newsnow', 'gdelt', 'gacc', 'worldnewsapi') else 'subscription'


def visit(engine, day, cutoff, checkpoint, consider, stats, receipts):
    from .service import item_from, stamp

    begin, end = day_bounds_utc(day)
    start, stop = stamp(begin), stamp(min(end, cutoff))
    cursor = None
    query = (select(FlowDelivery, FlowObservation).join(FlowObservation, FlowObservation.id == FlowDelivery.obs_id)
             .where(FlowDelivery.target == TARGET, FlowDelivery.routed_at >= start, FlowDelivery.routed_at < stop)
             .order_by(FlowDelivery.routed_at, FlowDelivery.id).limit(PAGE_SIZE))
    with Session(engine) as session:
        # Use the destination index even on installations with no finance subscriptions.
        if session.exec(select(FlowDelivery.id).where(FlowDelivery.target == TARGET).limit(1)).first() is None:
            return
    while True:
        with Session(engine) as session:
            page = query if cursor is None else query.where(tuple_(FlowDelivery.routed_at, FlowDelivery.id) > cursor)
            rows = session.exec(page).all()
        if not rows:
            return
        checkpoint()
        for delivery, record in rows:
            if record.kind == 'gdelt_batch':
                outcome = 'batch'
            else:
                attrs = loads(record.attributes_json, {})
                # External observations may legitimately have structured values for these fields.
                excerpt, country, language = (value if isinstance(value, str) else '' for value in
                                              (attrs.get('excerpt'), attrs.get('country'), attrs.get('language')))
                item = item_from(source=record.evidence_ref, provider=_provider(record), title=record.title.strip(),
                                 url=record.url, observed_at=delivery.routed_at, published=record.published_at,
                                 excerpt=excerpt, country=country, language=language,
                                 reference=dict(observation_id=record.id, evidence_ref=record.evidence_ref,
                                     kind=record.kind, source=record.source, publisher=record.publisher,
                                     subject_id=record.subject_id, version=record.version, mode=record.mode,
                                     source_observed_at=record.observed_at, delivery_id=delivery.id,
                                     subscription_key=delivery.subscription_key, reason=delivery.reason))
                if item and item['title']:
                    outcome = 'candidate' if consider(item) else 'not_financial'
                else:
                    outcome = 'no_source'
            counter = 'subscription_' + outcome
            stats[counter] = stats.get(counter, 0) + 1
            if receipts is not None and delivery.state == 'pending':
                receipts.write(f'{delivery.id} {outcome}\n')
        cursor = (rows[-1][0].routed_at, rows[-1][0].id)
        if len(rows) < PAGE_SIZE:
            return


def acknowledge(session, receipts, day):
    """Commit receipts in the same transaction as evidence and publication.

    Use only the IDs actually read so a concurrent insert with an older route
    timestamp cannot accidentally be acknowledged by a time-range update.
    """
    receipts.seek(0)
    now = utc_now_iso()
    while lines := list(islice(receipts, PAGE_SIZE)):
        groups = defaultdict(list)
        for line in lines:
            ident, outcome = line.split()
            groups[outcome].append(int(ident))
        for outcome, ids in groups.items():
            state, detail = OUTCOMES[outcome]
            session.execute(update(FlowDelivery).where(
                FlowDelivery.target == TARGET, FlowDelivery.state == 'pending', FlowDelivery.id.in_(ids)
            ).values(state=state, detail=f'{day} 每日财经 · {detail}', received_at=now))

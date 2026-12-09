"""Build a small financial edition from shared records and public documents."""

from datetime import datetime
from hashlib import sha256
from urllib.parse import urlsplit

from sqlmodel import Session, select

from ..attention.lake import AttentionLake, AttentionLakeBusy
from ..attention.models import AttentionItem
from ..digest.archive import iter_gkg
from ..digest.calendar import day_bounds_utc
from ..digest.sources import iter_official_day
from ..selection.source_content import source_url
from ..storage.utils import dumps, loads
from . import subscriptions
from .feeds import REPORTS
from .models import FinanceDocument, FinanceEvidence
from .policy import Shortlist, classify

NEWSNOW = ('cls', 'wallstreetcn')


def stamp(moment):
    return moment.isoformat(timespec='seconds').replace('+00:00', 'Z')


def item_from(*, source, provider, title, url, observed_at, country='', excerpt='', language='', reference=None,
              published='', edition_label='', revision=0):
    url = source_url(url)
    if not url or '\\' in url:
        return None
    item = dict(source=source, provider=provider, title=title[:500], url=url, observed_at=observed_at,
                country=country, excerpt=excerpt[:520], language=language,
                ref=reference or {}, published=published, edition_label=edition_label, revision=revision)
    item['key'] = 'finance:' + sha256(dumps(item).encode()).hexdigest()
    return item


def document_payload(row):
    return dict(key='finance-doc:' + row.key, source=row.key, provider=row.feed, title=row.title, url=row.url,
                observed_at=row.observed_at, country='', excerpt='', language='zh' if row.feed == 'mofcom' else 'en',
                ref={'document_identity': row.identity, 'edition_day': row.edition_day}, published=row.published,
                edition_label=row.edition_label, revision=row.revision)


def _newsnow(session, start, end, checkpoint, stats, sources):
    if not sources:
        return
    query = select(AttentionItem).where(AttentionItem.source_id.in_(sources),
                                       AttentionItem.first_seen >= start, AttentionItem.first_seen < end,
                                       AttentionItem.last_seen < end)
    # The first observation freezes the issue day even if later hotlists
    # repeat the same item. Distinguish the exact provider inside a topic.
    for rows in session.exec(query.execution_options(yield_per=500)).partitions():
        checkpoint()
        for row in rows:
            stats[row.source_id] += 1
            yield item_from(source=row.key, provider=row.source_id, title=row.title, url=row.url,
                            observed_at=row.first_seen, excerpt=row.excerpt, language='zh',
                            reference={'source_id': row.source_id, 'attention_topic': row.topic,
                                       'snapshot': loads(row.snapshot_ref_json, {})})


def _from_candidate(row):
    reference = dict(row.source_ref or {})
    if row.source_clock:
        reference['clock'] = row.source_clock
    return item_from(source=row.key, provider=row.source_kind, title=row.title, url=row.source_url,
                     observed_at=row.observed_at, country=row.country, excerpt=row.excerpt, language=row.language,
                     reference=reference)


def build(engine, storage_root, day, cutoff, checkpoint, *, receipts=None):
    shortlist = Shortlist()
    stats = dict(cls=0, wallstreetcn=0, trade_matches=0, domestic_matches=0)
    def consider(item):
        if item and item['title']:
            matched = classify(item['title'], item['excerpt'], provider=item['provider'], country=item['country'])
            for view in matched:
                stats[view + '_matches'] += 1
            if matched:
                shortlist.add(item, matched)
            return bool(matched)
        return False

    report_keys = visit_inputs(engine, storage_root, day, cutoff, checkpoint, stats, consider,
                              lambda title: bool(classify(title)))
    subscriptions.visit(engine, day, cutoff, checkpoint, consider, stats, receipts)
    cards, order = shortlist.finish()
    return dict(cards=cards, order=order, reports=report_keys, stats=stats)


def save_evidence(session, edition):
    items = {item['key']: item for card in edition['cards'].values() for item in card['sources']
             if item['key'].startswith('finance:')}
    if not items:
        return
    existing = set(session.exec(select(FinanceEvidence.key).where(FinanceEvidence.key.in_(list(items)))))
    for key, item in items.items():
        if key not in existing:
            session.add(FinanceEvidence(key=key, payload=dumps(item)))


def resolve_item(session, key, cutoff=''):
    if key.startswith('finance-doc:'):
        row = session.get(FinanceDocument, key.partition(':')[2])
        item = document_payload(row) if row else None
    elif key.startswith('finance:'):
        row = session.get(FinanceEvidence, key)
        item = loads(row.payload, None) if row else None
    else:
        item = None
    if not item or (cutoff and item['observed_at'] >= cutoff):
        raise KeyError('未找到可用的财经来源')
    return item


def resolve_material(session, key, cutoff=''):
    from ..candidates.service import _material, _point_candidate

    item = resolve_item(session, key, cutoff)
    reference = dict(item['ref'], finance_key=key, source_key=item['source'],
                     publication_date=item['published'], edition=item['edition_label'])
    if item['revision']:
        reference['revision'] = item['revision']
    row = _point_candidate(key, title=item['title'], url=item['url'], observed=item['observed_at'],
                           kind='finance', reference=reference, language=item['language'], content=item['excerpt'])
    return _material(row, content=item['excerpt'], content_kind='summary' if item['excerpt'] else 'metadata',
                     provider=item['provider'], country=item['country'])


def research_reference(session, key):
    item = resolve_item(session, key)
    return dict(finance_key=key, provider=item['provider'], publication_date=item['published'],
                edition=item['edition_label'], source_revision=item['revision'], observed_at=item['observed_at'],
                source_key=item['source'], source_domain=urlsplit(item['url']).hostname,
                source_ref=item['ref'], requires_original_text=True)


def visit_inputs(engine, storage_root, day, cutoff, checkpoint, stats, consider, headline_filter,
                 *, by_observation=False):
    """Visit observed material before ranking. Callers supply their own selection policy."""
    begin, stop = day_bounds_utc(day)
    start, end = stamp(begin), stamp(min(stop, cutoff))
    coverage, observations = {}, []
    if storage_root is not None:
        try:
            coverage, observations = AttentionLake(storage_root).first_observations(NEWSNOW, start, end)
        except AttentionLakeBusy:
            stats['newsnow_snapshot_busy'] = True
    stats['newsnow_coverage'] = coverage
    for observation in observations:
        provider = observation['source_id']
        stats[provider] += 1
        consider(item_from(source=observation['key'], provider=provider, title=observation['title'],
                           url=observation['url'], observed_at=observation['observed_at'],
                           excerpt=observation['excerpt'], language='zh',
                           reference={key: observation[key] for key in ('archive_ref', 'archive_sha256', 'content_key')}))

    with Session(engine) as session:
        documents = select(FinanceDocument).where(FinanceDocument.observed_at <= stamp(cutoff))
        if by_observation:
            documents = documents.where(FinanceDocument.feed == 'mofcom',
                FinanceDocument.observed_at >= start, FinanceDocument.observed_at < stamp(stop))
        else:
            documents = documents.where(FinanceDocument.edition_day == day.isoformat())
        documents = documents.order_by(FinanceDocument.revision.desc(),
                                      FinanceDocument.observed_at.desc(), FinanceDocument.key)
        seen = set()
        report_keys = []
        for row in session.exec(documents):
            if not by_observation and row.identity in seen:
                continue
            seen.add(row.identity)
            if row.feed == 'mofcom':
                consider(document_payload(row))
            elif row.feed in REPORTS:
                report_keys.append(row.key)
        for item in _newsnow(session, start, end, checkpoint, stats, [s for s in NEWSNOW if s not in coverage]):
            consider(item)
        for row in iter_official_day(session, day, cutoff=cutoff, stats=stats, checkpoint=checkpoint):
            consider(_from_candidate(row))

    # The lake reader holds only short-lived chunk connections. Its filter
    # checks headlines before constructing candidates, including URL normalization.
    if storage_root is not None:
        for row in iter_gkg(storage_root, day, cutoff=cutoff, stats=stats, checkpoint=checkpoint,
                            headline_filter=headline_filter):
            consider(_from_candidate(row))
    return report_keys

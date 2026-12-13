"""Small observations pointing to documents, board snapshots and GDELT receipts."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

from sqlalchemy import case
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select

from ..dedup.normalize import canonicalize_url
from .models import FlowMaterialHead, FlowObservation
from .service import publish, publish_many


def _digest(*parts):
    return sha256(json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _text(value, limit):
    return str(value or '').replace('\x00', '')[:limit]


def _link(value):
    # A long upstream URL is retained in the evidence record.
    return value if len(value) <= 4096 else ''


def _date(value):
    if not isinstance(value, str) or not value:
        return ''
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return ''
    if len(value) == 10:
        return dt.date().isoformat()
    return dt.isoformat() if dt.tzinfo else ''


def _publish_materials(session, records):
    """Atomically advance each object's native observation clock, then emit only real transitions.

    Remember the clock even for a repeated value, so a delayed older snapshot cannot undo it.
    Equal source times use a stable tie breaker. The raw source retains every observation.
    """
    insert = pg_insert if session.get_bind().dialect.name == 'postgresql' else sqlite_insert
    pending = {}

    def flush():
        statement = insert(FlowMaterialHead).values([pending[key][0] for key in sorted(pending)])
        fresh = statement.excluded
        stmt = statement.on_conflict_do_update(index_elements=['key'], set_={
            'source_cursor': fresh.source_cursor, 'material': fresh.material,
            'version': case((FlowMaterialHead.material != fresh.material, fresh.version),
                            else_=FlowMaterialHead.version),
        }, where=FlowMaterialHead.source_cursor < fresh.source_cursor).returning(
            FlowMaterialHead.key, FlowMaterialHead.version)
        versions = dict(session.execute(stmt).all())
        count = publish_many(session, (event for key, (head, event) in pending.items()
                                      if versions.get(key) == head['version']))
        pending.clear()
        return count

    emitted = 0
    for event, observed, tie in records:
        key = _digest(event['kind'], event['source'], event['subject_id'])
        if key in pending or len(pending) >= 100:
            emitted += flush()
        stamp = datetime.fromisoformat(observed.replace('Z', '+00:00')).astimezone(timezone.utc)
        cursor = stamp.strftime('%Y%m%d%H%M%S%f') + ':' + tie
        material = event['version']
        version = _digest(material, cursor)
        event['version'] = version
        pending[key] = (dict(key=key, source_cursor=cursor, material=material, version=version), event)
    return emitted + (flush() if pending else 0)


def _source(provider):
    return provider if re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}', provider) else 'external_document'


def record_connector_receipt(session, document, receipt):
    # Connectors can provide a durable document without a public URL or a readable
    # headline. Its article version and receipt are still valid source evidence.
    publish(session, kind='article', source=_source(document.provider), publisher=document.provider,
            subject_id=_digest(document.provider, receipt.article_key), version=str(receipt.revision),
            title=_text(document.title, 4096), url=_link(document.uri), evidence_ref=receipt.key,
            observed_at=document.observed_at, published_at=document.published_at,
            attributes=dict(article_key=receipt.article_key, revision=receipt.revision,
                            record_id=_text(document.record_id, 500), excerpt=_text(document.content, 520),
                            country=document.country, language=document.language))


def report_change(row):
    url = row['url']
    provider = row['provider']
    return dict(kind='article', source=_source(provider), publisher=_text(urlsplit(url).hostname, 512),
                subject_id=_digest(canonicalize_url(url)), version=_digest(row['title'], row['content'], row['published_at']),
                title=row['title'], url=_link(url), evidence_ref=row['key'], observed_at=row['observed_at'],
                published_at=row['published_at'], attributes=dict(excerpt=row['excerpt'], language=row['language'],
                country=row['country'], provider=_text(provider, 150)))


def record_report_changes(session, rows, received_at):
    def changes():
        for row in rows:
            ref = json.loads(row['provenance_json'])
            clock = _date(ref.get('source_observed_at'))
            observed = clock if len(clock) > 10 else received_at
            tie = _digest(row['batch']) + f"{row['row_index']:012d}"
            yield report_change(row), observed, tie
    return _publish_materials(session, changes())


def newsnow_changes(batch):
    for board in batch['sources']:
        if board['status'] != 'success':
            continue
        for item in board['items']:
            position = item['observed_list_position']
            tier = 'top3' if position <= 3 else 'top10' if position <= 10 else 'other'
            subject = _digest(board['source_id'], item['native_id'] or item['canonical_url'])
            event = dict(kind='newsnow_item', source='newsnow', publisher=board['source_id'],
                       subject_id=subject, version=_digest(item['title'], item['excerpt'], tier, item['canonical_url']),
                       evidence_ref=board['archive_ref'], title=_text(item['title'], 2000), url=_link(item['url']),
                       observed_at=board['observed_at'], published_at=_date(item.get('published_at')),
                       attributes=dict(board_id=board['source_id'], board_kind=board['kind'],
                                       position=position, position_tier=tier,
                                       excerpt=_text(item['excerpt'], 1000), item_id=_text(item['native_id'], 512)))
            seen = datetime.fromisoformat(board['observed_at'].replace('Z', '+00:00')).astimezone(timezone.utc)
            tie = seen.strftime('%Y%m%d%H%M%S%f') + board['archive_sha256']
            yield event, board['snapshot_reported_at'] or board['observed_at'], tie


def record_newsnow(session, batch):
    return _publish_materials(session, newsnow_changes(batch))


def record_policy(session, doc, row, source, parent=None, *, historical=False):
    excerpt = row.body
    if parent:
        excerpt = parent.title + ' ' + excerpt
    publish(session, kind='policy_attachment' if doc.kind == 'attachment' else 'policy_notice',
            mode='history' if historical else 'live',
            source=doc.source_key, publisher=source.label, subject_id=doc.notice_id, version=row.key,
            evidence_ref=row.key, title=_text(row.title, 4096), url=_link(row.url),
            observed_at=row.fetched_at, published_at=_date(row.published_at),
            attributes=dict(excerpt=_text(excerpt, 1800), document_id=doc.key,
                            parent_version_id=doc.parent_version_id, sha256=row.sha256,
                            notice_number=_text(row.notice_number, 180), effective_on=row.effective_on))


def record_intake_batch(session, stored, *, mode):
    from ..intake.service import url_for

    publish(session, kind='gdelt_batch', source='gdelt', publisher='GDELT',
            subject_id=stored.key, version=stored.sha256, evidence_ref=stored.key,
            title=f'GDELT {stored.feed} · {stored.stamp}', url=url_for(stored.feed, stored.stamp),
            observed_at=stored.completed_at, mode=mode,
            attributes=dict(feed=stored.feed, stamp=stored.stamp, rows=stored.rows,
                            valid_rows=stored.valid_rows, unit='records'))


def record_history_batch(session, group, publication, relative):
    publish(session, kind='gdelt_batch', source='gdelt', publisher='GDELT', mode='history',
            subject_id='history:' + relative, version=publication.manifest['parquet_sha256'],
            evidence_ref=relative, title=f'GDELT {group.kind} · {group.period}',
            attributes=dict(feed=group.kind, period=group.period, rows=publication.rows,
                            valid_rows=publication.valid_rows, unit='records', format='parquet'))


def _gkg_change(evidence, history):
    # GKG references carry a feed publication timestamp, separate from the
    # local completion time. Catch-up scans must not wake current research.
    _, feed, stamp, _ = evidence.ref_id.split(':')
    batch_time = datetime.strptime(stamp, '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
    observed = datetime.fromisoformat(evidence.observed_at.replace('Z', '+00:00'))
    history = history or observed - batch_time > timedelta(days=1)
    return dict(kind='gdelt_article', source='gdelt', publisher=_text(urlsplit(evidence.url).hostname, 512),
                subject_id=_digest(canonicalize_url(evidence.url)), version=_digest(evidence.title, evidence.body),
                title=_text(evidence.title, 1000), observed_at=evidence.observed_at, url=_link(evidence.url),
                evidence_ref=evidence.ref_id, mode='history' if history else 'live',
                attributes=dict(feed=feed, stamp=stamp, excerpt=_text(evidence.body, 1000)))


def record_gkg_reports(session, discovery, *, historical_scan):
    records = []
    for evidence in discovery:
        if evidence.provider == 'gkg' and evidence.ref_id.startswith('gkg:'):
            _, feed, stamp, _ = evidence.ref_id.split(':')
            records.append((feed + '_' + stamp, evidence))
    if not records:
        return
    batches = {key for key, _ in records}
    history = set(session.exec(select(FlowObservation.subject_id).where(
        FlowObservation.source == 'gdelt', FlowObservation.kind == 'gdelt_batch',
        FlowObservation.mode == 'history', FlowObservation.subject_id.in_(batches))))
    publish_many(session, (_gkg_change(evidence, historical_scan or key in history) for key, evidence in records))

"""Project original source versions into a replayable discovery input log."""
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re

from sqlalchemy import or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select

from ..storage.articles import lock_news
from ..policy_sources.fetch import attachment_text_quality
from .contracts import Evidence, source_matter
from .ingress_models import DiscoveryInput
from .legacy import label_for
from .rules import DIRECT, FOREIGN_SUPPLY


_LOCK = 'trade-discovery-ingress'
_OFFICIAL = {'policy_notice', 'policy_attachment'}
_SIGNAL = re.compile(
    r'贸易|进出口|进口|出口|转口|关税|海关|边境税|双反|反倾销|反补贴|原产地|检验检疫|'
    r'许可证|配额|制裁|禁运|管制|供应链|供应中断|暂停生产|停产|采购禁令|货运|航运|航道|通关|跨境|本地含量|清关|港口|合规|'
    r'\b(?:trad(?:e|ing)|tariffs?|dut(?:ies|y)|customs|import(?:s|ed|ing|ers?)?|export(?:s|ed|ing|ers?)?|'
    r'embargo(?:es)?|quotas?|sanctions?|anti[- ]?dumping|countervailing|clearance|'
    r'cross[- ]border|rules of origin|licen[cs](?:e[sd]?|ing)|supply (?:chain|disruption)|production halt|shipping|freight|'
    r'procurement bans?|safeguards?|local content|CBAM|EUDR|WTO|HTS)\b|'
    r'\bport\b.{0,20}\b(?:closure|strike|blockade)|'
    r'\b(?:restrict\w*|suspend\w*|halt\w*|limit\w*|stop\w*)\b.{0,32}\b(?:suppl(?:y|ies)|production)', re.I)
_BODY_LIMIT = 16000


def relevant(title, body):
    """Cheap recall filter. Inclusion never asserts a policy or trade impact."""
    return bool(_SIGNAL.search(title[:500]) or _SIGNAL.search(body[:12000]))


def archive_relevant(title, excerpt=''):
    """Restrict high-volume archive ingress to measures and supply disruptions."""
    head = title[:500]
    body = excerpt[:520]
    return bool(DIRECT.search(head) or FOREIGN_SUPPLY.search(head) or label_for(head)
                or body and (DIRECT.search(body) or FOREIGN_SUPPLY.search(body) or label_for(body)))


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _version_key(evidence):
    return sha256(_json([evidence.kind, evidence.ref_id, evidence.version]).encode()).hexdigest()


def append_many(session, evidence_items):
    rows = {}
    for item in evidence_items:
        if not item or not item.title or not item.url or not item.observed_at:
            continue
        if item.kind not in _OFFICIAL and item.kind != 'archive_report' and not relevant(item.title, item.body):
            continue
        identity = _version_key(item)
        observed = _instant(item.observed_at).isoformat(timespec='microseconds')
        rows[identity] = dict(identity=identity, observed_at=observed, payload=_json(asdict(item)))
    if not rows:
        return []
    postgres = session.get_bind().dialect.name == 'postgresql'
    if postgres:
        # Sequences alone do not order PostgreSQL commits. Serializing only
        # this write makes a checkpoint safe if another producer is in flight.
        lock_news(session, _LOCK)
    insert = pg_insert if postgres else sqlite_insert
    inserted = []
    values = list(rows.values())
    for offset in range(0, len(values), 100):
        stmt = (insert(DiscoveryInput).values(values[offset:offset + 100])
                .on_conflict_do_nothing(index_elements=[DiscoveryInput.identity]).returning(DiscoveryInput.seq))
        inserted.extend(session.execute(stmt).scalars().all())
    return inserted


def append(session, evidence):
    """Append once for this upstream reference and version, within its transaction."""
    sequences = append_many(session, (evidence,))
    return sequences[0] if sequences else None


def after(session, seq=0, limit=100):
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('发现输入单批大小须为 1–500')
    query = select(DiscoveryInput).where(DiscoveryInput.seq > seq).order_by(DiscoveryInput.seq).limit(limit)
    return session.exec(query).all()


def snapshot(row):
    return Evidence(**json.loads(row.payload))


def _instant(value):
    instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if instant.tzinfo is None:
        raise ValueError('发现回放时间须包含时区')
    return instant.astimezone(timezone.utc)


def _observed(value):
    return _instant(value).isoformat().replace('+00:00', 'Z')


def policy_evidence(document, row):
    attachment = document.kind == 'attachment'
    if attachment and not attachment_text_quality(row.body, row.extraction_error):
        return None
    provider = {'mofcom': 'mofcom', 'gacc': 'gacc_official' if row.origin == 'official'
                else 'gacc_republication'}.get(document.source_key, document.source_key)
    return Evidence(kind='policy_attachment' if attachment else 'policy_notice', ref_id=document.key,
                    version=row.key, matter_id='policy:' + sha256(document.notice_id.encode()).hexdigest()[:40],
                    provider=provider, title=row.title, body=row.body[:_BODY_LIMIT], url=row.url,
                    observed_at=_observed(row.fetched_at), published_at=row.published_at,
                    effective_on=row.effective_on, sha256=row.sha256)


def _mapping(row):
    if isinstance(row, dict):
        return row
    return row.model_dump()


def document_evidence(row):
    doc = _mapping(row)
    if not relevant(doc['title'], doc['excerpt']):
        return None
    return Evidence(kind='policy_document', ref_id=doc['key'], version='1', matter_id=source_matter(doc['url']),
                    provider=doc['provider'], title=doc['title'], body=doc['excerpt'], url=doc['url'],
                    observed_at=_observed(doc['observed']), published_at=doc['published'])


def report_evidence(row):
    report = _mapping(row)
    if not relevant(report['title'], report['content'] or report['excerpt']):
        return None
    return Evidence(kind='source_report', ref_id=report['key'], version='1', matter_id=source_matter(report['url']),
                    provider=report['provider'], title=report['title'],
                    body=(report['content'] or report['excerpt'])[:_BODY_LIMIT], url=report['url'],
                    observed_at=_observed(report['observed_at']), published_at=report['published_at'],
                    sha256=sha256(report['content'].encode()).hexdigest() if report['content'] else '')


def archive_evidence(item):
    title, excerpt, source = item['title'], item['excerpt'], item['source']
    if not source or not archive_relevant(title, excerpt):
        return None
    version = str(item['revision'] or sha256(_json([title, excerpt]).encode()).hexdigest())
    digest = item['ref'].get('archive_sha256', '')
    return Evidence(kind='archive_report', ref_id=source, version=version, matter_id=source_matter(item['url']),
                    provider=item['provider'], title=title, body=excerpt, url=item['url'],
                    observed_at=_observed(item['observed_at']), published_at=item['published'],
                    sha256=digest if isinstance(digest, str) else '')


def _old_range(start, end, suffix):
    low, high = _instant(start), _instant(end)
    if low >= high:
        raise ValueError('发现回放结束日期须晚于开始日期')
    if suffix == 'offset':
        return low.isoformat(), high.isoformat()
    # These upstream timestamps have second precision. Rounding the bounds
    # toward the next representable instant preserves a half-open interval.
    def ceiling(instant):
        if instant.microsecond:
            instant = instant.replace(microsecond=0) + timedelta(seconds=1)
        return instant.isoformat(timespec='seconds').replace('+00:00', 'Z')
    return ceiling(low), ceiling(high)


def seed_batch(session, source, after, start, end, limit):
    """Replay exactly one bounded keyset page of an existing material source."""
    from ..candidates.models import SourceReport
    from ..geoeconomics.models import PolicyDocument
    from ..policy_sources.models import PolicySourceDocument, PolicySourceVersion

    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('发现回放单批大小须为 1–500')
    if source == 'policy':
        clock, key = PolicySourceVersion.fetched_at, PolicySourceVersion.key
        query = select(PolicySourceDocument, PolicySourceVersion).join(PolicySourceVersion,
                PolicySourceVersion.document_id == PolicySourceDocument.key)
        encode = lambda row: policy_evidence(*row)
    elif source == 'documents':
        clock, key = PolicyDocument.observed, PolicyDocument.key
        archived = select(PolicySourceVersion.key).where(PolicySourceVersion.policy_document_key == key).exists()
        query = select(PolicyDocument).where(~archived)
        encode = document_evidence
    elif source == 'reports':
        clock, key = SourceReport.observed_at, SourceReport.key
        query = select(SourceReport)
        encode = report_evidence
    else:
        raise ValueError('发现回放信源无效')
    low, high = _old_range(start, end, 'offset' if source == 'policy' else 'z')
    query = query.where(clock >= low, clock < high)
    if after:
        stamp, record = json.loads(after)
        query = query.where(or_(clock > stamp, (clock == stamp) & (key > record)))
    rows = session.exec(query.order_by(clock, key).limit(limit)).all()
    append_many(session, (encode(row) for row in rows))
    if rows:
        last = rows[-1][1] if source == 'policy' else rows[-1]
        after = _json([getattr(last, clock.key), last.key])
    return after, len(rows) < limit, len(rows)

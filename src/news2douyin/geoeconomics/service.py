"""Pre-shortlist intake and time-bounded views of policy evidence."""
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import case, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import Session, select

from ..candidates.models import SourceReport
from ..dedup.normalize import canonicalize_url
from ..digest.calendar import BEIJING, day_bounds_utc
from ..finance.service import stamp, visit_inputs
from ..selection.source_content import source_url
from ..trade_discovery.ingress import append_many, archive_evidence, archive_relevant, document_evidence
from .extract import candidate, identity, STAGES, DIMENSIONS
from .models import PolicyAction as Action, PolicyDocument as Document, PolicyScan


def moment(value):
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (ValueError, TypeError, AttributeError):
        return None


def document(item, cutoff):
    if not item:
        return None
    title = (item.get('title') or '').strip()[:500]
    excerpt = (item.get('excerpt') or '').strip()[:1600]
    provider = item.get('provider') or ''
    observed = moment(item.get('observed_at'))
    if not observed or observed > cutoff or not candidate(title, excerpt, provider):
        return None
    day = observed.astimezone(BEIJING).date().isoformat()
    try:
        url = source_url(item.get('url') or '')
        canonical = canonicalize_url(url)
    except ValueError:
        return None
    if not canonical or not url or '\\' in url:
        return None
    published = (item.get('published') or '')[:10]
    try:
        published = date.fromisoformat(published).isoformat()
    except ValueError:
        published = ''
    if published and published > day:
        published = ''
    return dict(key=identity(canonical, title, excerpt), observed=stamp(observed), day=day,
                published=published, title=title, excerpt=excerpt, provider=provider, url=url)


def upsert_documents(session, docs, *, discover=True):
    if not docs:
        return
    docs = list(docs)
    insert = pg_insert if session.get_bind().dialect.name == 'postgresql' else sqlite_insert
    stmt = insert(Document).values(docs)
    # Replaying older days after a live observation preserves the first sighting.
    session.execute(stmt.on_conflict_do_update(index_elements=[Document.key],
        set_=dict(observed=stmt.excluded.observed, day=stmt.excluded.day, state='pending', retry_at=0),
        where=stmt.excluded.observed < Document.observed))
    if discover:
        append_many(session, (document_evidence(doc) for doc in docs))


def scan(engine, storage_root, day, cutoff, checkpoint):
    counts = Counter(cls=0, wallstreetcn=0)
    buffer = {}
    discovery = []

    def flush():
        if buffer or discovery:
            checkpoint()
            with Session(engine) as session:
                upsert_documents(session, buffer.values(), discover=False)
                from ..flow.producers import record_gkg_reports
                historical_scan = day < cutoff.astimezone(BEIJING).date() - timedelta(days=1)
                record_gkg_reports(session, discovery, historical_scan=historical_scan)
                append_many(session, discovery)
                session.commit()
            buffer.clear()
            discovery.clear()

    def accept(item, *, archive=True):
        if archive and item:
            observed = moment(item.get('observed_at'))
            if observed and observed <= cutoff and observed.astimezone(BEIJING).date() == day:
                evidence = archive_evidence(item)
                if evidence:
                    discovery.append(evidence)
        row = document(item, cutoff)
        if row and row['day'] == day.isoformat():
            counts['candidate_observations'] += 1
            buffer[row['key']] = row
        if len(buffer) >= 80 or len(discovery) >= 80:
            flush()

    visit_inputs(engine, storage_root, day, cutoff, checkpoint, counts, accept,
                 lambda title: candidate(title) or archive_relevant(title), by_observation=True)
    start, end = day_bounds_utc(day)
    with Session(engine) as session:
        query = (select(SourceReport.key, SourceReport.title, SourceReport.url, SourceReport.excerpt,
                        SourceReport.provider, SourceReport.observed_at, SourceReport.published_at)
                 .where(SourceReport.observed_at >= stamp(start), SourceReport.observed_at < stamp(end),
                        SourceReport.observed_at <= stamp(cutoff))
                 .execution_options(yield_per=256))
        for rows in session.exec(query).partitions():
            checkpoint()
            for row in rows:
                accept(dict(title=row.title, excerpt=row.excerpt, url=row.url, provider=row.provider,
                            observed_at=row.observed_at, published=row.published_at), archive=False)
    flush()
    return {key:counts[key] for key in ('candidate_observations','gkg_archives','gkg_seen','cls','wallstreetcn')}


def changes(session, end_day, *, official=None, partner='', offset=0, limit=30):
    """Material changes ordered by first evidence; corroboration/reprints do not re-alert."""
    key = [Action.matter, Action.actor, Action.target, Action.stage, Action.official]
    first = func.row_number().over(partition_by=key, order_by=(Action.day, Action.action_day, Action.key))
    q = select(Action.key, first.label('n')).where(Action.day <= end_day)
    if partner:
        q = q.where((Action.actor == partner) | (Action.target == partner))
    ranked = q.subquery()
    stmt = select(Action).join(ranked, ranked.c.key == Action.key).where(ranked.c.n == 1)
    if official is not None:
        stmt = stmt.where(Action.official.is_(official))
    return session.exec(stmt.order_by(Action.day.desc(), Action.official.desc(), Action.key)
                        .offset(offset).limit(limit)).all()


def matter_history(session, matter, end_day):
    return session.exec(select(Action, Document).join(Document, Document.key == Action.document)
        .where(Action.matter == matter, Action.day <= end_day)
        .order_by(Action.action_day.desc(), Action.day.desc(), Action.official.desc(), Action.key)).all()


def _transitions(end_day, partner='', *, before=''):
    # Statements and consultations evolve alongside the instrument itself.
    dimension = case(DIMENSIONS, value=Action.stage).label('dimension')
    keys = [Action.actor, Action.target, Action.matter]
    order = (Action.action_day, Document.observed, Action.key)
    sequence = (select(Action.key, Action.stage, *keys, Action.action_day, Action.day,
                       Document.observed, dimension, func.lag(Action.stage).over(
                       partition_by=[*keys, dimension], order_by=order).label('previous'))
                .join(Document, Document.key == Action.document)
                .where(Action.official.is_(True), Action.day <= end_day))
    if before:
        sequence = sequence.where(Document.observed < before)
    if partner:
        sequence = sequence.where((Action.actor == partner) | (Action.target == partner))
    seq = sequence.subquery()
    latest = func.row_number().over(partition_by=(seq.c.actor, seq.c.target, seq.c.matter, seq.c.dimension),
        order_by=(seq.c.action_day.desc(), seq.c.observed.desc(), seq.c.key.desc()))
    return select(seq, latest.label('pos')).where(
        seq.c.previous.is_(None) | (seq.c.stage != seq.c.previous)).subquery()


def brief_changes(session, day):
    changed = _transitions(day)
    rows = session.exec(select(Action, changed.c.previous, Document.url).join(
        changed, changed.c.key == Action.key).join(Document, Document.key == Action.document)
        .where(changed.c.pos == 1, changed.c.day == day)
        .order_by(changed.c.observed.desc(), Action.matter, Action.target, Action.key))
    # A multi-partner notice occupies just one slot in the brief.
    items = {}
    for action, previous, url in rows:
        key = (action.matter, action.actor, action.stage, previous)
        if key not in items:
            if len(items) == 4:
                continue
            items[key] = dict(matter=action.matter, title=action.issue,
                stage=STAGES[action.stage], previous=STAGES.get(previous, '首次观察'),
                actor=action.actor, targets=[], day=action.day, quote=action.quote, url=url)
        if action.target and action.target not in items[key]['targets']:
            items[key]['targets'].append(action.target)
    return list(items.values())


def states(session, end_day, partner='', offset=0, limit=30):
    changed = _transitions(end_day, partner)
    return session.exec(select(Action, changed.c.previous).join(changed, changed.c.key == Action.key)
        .where(changed.c.pos == 1).order_by(changed.c.day.desc(), Action.key).offset(offset).limit(limit)).all()


def partner_overview(session, day):
    """Summarize the current directed states by counterparty across all result pages."""
    changed = _transitions(day)
    count = func.count().label('count')
    stmt = (select(changed.c.actor, changed.c.target, changed.c.dimension, count)
            .where(changed.c.pos == 1).group_by(changed.c.actor, changed.c.target, changed.c.dimension)
            .order_by(changed.c.actor, changed.c.target, changed.c.dimension))
    return session.exec(stmt).all()


def archive_notice(session, item):
    """Accept one immutable notice through the same evidence ingress as the scanner."""
    observed = moment(item.get('observed_at'))
    row = document(item, observed) if observed else None
    if row is None:
        return ''
    # The source archiver supplies the richer immutable notice or attachment.
    upsert_documents(session, (row,), discover=False)
    return row['key']

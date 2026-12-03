"""Transactional index for world-radar story membership and evidence pointers."""
from collections import defaultdict
from datetime import date, timezone
from hashlib import sha256

from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select

from ..dedup.normalize import canonicalize_url
from ..digest.calendar import BEIJING
from ..events.service import timestamp
from ..storage.articles import lock_news
from ..storage.utils import dumps, loads
from .models import WorldProgress as Progress, WorldProgressCategory as Category
from .models import WorldStory as Story, WorldStorySource as Source
from .stories import story_key
from ..semantic.vector_inputs import refresh_actions


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _sources(row):
    # Keep each referenced version. The separate document id deduplicates a
    # report for the displayed count even across multiple versions or actions.
    primary = dict(url=row.get("source_url"), path=row.get("source_path"),
                   title=row.get("source_title"), excerpt=row.get("excerpt"))
    refs = {}
    for item in [primary, *row.get("sources", ())]:
        if not item or not item.get("url"):
            continue
        url = item["url"]
        canonical = canonicalize_url(url)
        path = item.get("path") or url
        key = (canonical, path if path.startswith("/articles/") else "")
        if key not in refs:
            refs[key] = dict(progress_key=row["key"], reference_id=_digest(dumps(key)),
                             document_id=_digest(canonical), ordinal=len(refs), url=url,
                             path=path, title=item.get("title") or "", excerpt=(item.get("excerpt") or "")[:320])
    return list(refs.values())


def _prepare(row):
    key = story_key(row)
    signature = row.get("action_signature") if row.get("source_kind") == "gdelt" else None
    if signature and key == ("event", row["key"]):
        key = ("gdelt_action", signature)
    anchor = dumps(key)
    action_id = _digest(dumps([anchor, signature or row["key"]]))
    story_id = "ws_" + _digest(anchor)[:32]
    observed = timestamp(row.get("observed_at"))
    day = row.get("occurred_on") or (observed and observed.astimezone(BEIJING).date().isoformat())
    if not day:
        raise ValueError("进展缺少可核对的日期")
    day = date.fromisoformat(day).isoformat()
    categories = list(dict.fromkeys(row.get("categories") or [row.get("category") or "other"]))
    card = {key: row[key] for key in (
        "key", "title", "category", "category_label", "stage", "observed_at", "occurred_on",
        "country", "place", "latitude", "longitude", "precision", "source_kind", "event_path",
        "event_key", "candidate_key", "moment_key", "status", "geography_basis", "action_context",
    ) if key in row}
    card["categories"] = categories
    refs = _sources(row)
    payload = dumps(card)
    member = dict(key=row["key"], story_id=story_id, action_id=action_id, event_key=row.get("event_key") or "", day=day,
                  observed_at=observed.astimezone(timezone.utc).isoformat() if observed else "",
                  country=row.get("country") or "", card_json=payload,
                  fingerprint=_digest(dumps([action_id, payload, refs])))
    return dict(id=story_id, anchor_json=anchor), member, refs


def _chunks(items, size):
    for pos in range(0, len(items), size):
        yield items[pos:pos + size]


def index_rows(session, rows):
    """Insert or refresh complete cards atomically, returning changed progress count."""
    prepared = {row["key"]: _prepare(row) for row in rows}
    if not prepared:
        return 0
    # Protect the prior action ID as well as the new one when a card moves.
    lock_news(session, 'semantic-action-inputs')
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    anchors = {anchor["id"]: anchor for anchor, _, _ in prepared.values()}
    for ids in _chunks(sorted(anchors), 80):
        session.execute(insert(Story).values([anchors[key] for key in ids]).on_conflict_do_nothing())
    changed = 0
    for keys in _chunks(sorted(prepared), 60):
        previous = dict(session.exec(select(Progress.key, Progress.action_id)
                                     .where(Progress.key.in_(keys))).all())
        statement = insert(Progress).values([prepared[key][1] for key in keys])
        update = {name: getattr(statement.excluded, name) for name in prepared[keys[0]][1] if name != "key"}
        # Updating the parent obtains its row lock before replacing child
        # evidence. A retry with identical input writes no membership rows.
        changed_keys = session.execute(statement.on_conflict_do_update(
            index_elements=[Progress.key], set_=update,
            where=Progress.fingerprint != statement.excluded.fingerprint,
        ).returning(Progress.key)).scalars().all()
        if not changed_keys:
            continue
        _clear_children(session, changed_keys)
        refs, facets = [], []
        for key in changed_keys:
            _, member, sources = prepared[key]
            refs.extend(sources)
            facets.extend(dict(progress_key=key, category=kind) for kind in loads(member["card_json"], {})["categories"])
        if refs:
            session.execute(Source.__table__.insert(), refs)
        session.execute(Category.__table__.insert(), facets)
        affected = {prepared[key][1]['action_id'] for key in changed_keys}
        affected.update(previous[key] for key in changed_keys if key in previous)
        refresh_actions(session, affected, changed_keys)
        changed += len(changed_keys)
    return changed


def _clear_children(session, keys):
    for table in (Category, Source):
        session.execute(delete(table).where(table.progress_key.in_(keys)))


def remove_rows(session, keys):
    """Remove authoritative deletions only, retaining source tables and story anchors."""
    keys = sorted(set(keys))
    if not keys:
        return 0
    lock_news(session, 'semantic-action-inputs')
    removed = 0
    for batch in _chunks(keys, 200):
        locked = session.exec(select(Progress.key, Progress.action_id).where(Progress.key.in_(batch))
                              .order_by(Progress.key).with_for_update()).all()
        if locked:
            keys, actions = zip(*locked)
            _clear_children(session, keys)
            removed += session.execute(delete(Progress).where(Progress.key.in_(keys))).rowcount
            refresh_actions(session, actions)
    return removed


def remove_event(session, event_key, *, keep_keys=()):
    if not event_key:
        raise ValueError("缺少本地事件编号")
    keys = session.exec(select(Progress.key).where(Progress.event_key == event_key)).all()
    return remove_rows(session, set(keys).difference(keep_keys))


def _page(limit, offset):
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("分页范围无效")


def _cards(session, entries):
    refs = defaultdict(list)
    if entries:
        action_ids = [row.action_id for row in entries]
        # Select representative evidence first, then distinct pinned references
        # from all records coding that action. Bound the hydrated detail payload.
        representative = Progress.key.in_([row.key for row in entries]).desc()
        ordering = (representative, Source.ordinal, Source.progress_key, Source.reference_id)
        per_ref = func.row_number().over(partition_by=(Progress.action_id, Source.reference_id),
                                         order_by=ordering)
        candidates = select(Progress.action_id, Source.progress_key, Source.reference_id, Source.ordinal,
                            per_ref.label("ref_rank")).join(Source, Source.progress_key == Progress.key
                                                           ).where(Progress.action_id.in_(action_ids)).subquery()
        row = candidates.c
        per_action = func.row_number().over(partition_by=row.action_id, order_by=(
            row.progress_key.in_([entry.key for entry in entries]).desc(),
            row.ordinal, row.progress_key, row.reference_id))
        ranked = select(row.action_id, row.progress_key, row.reference_id, per_action.label("n")
                        ).where(row.ref_rank == 1).subquery()
        sources = session.exec(select(ranked.c.action_id, Source).join(Source, (
            (Source.progress_key == ranked.c.progress_key) & (Source.reference_id == ranked.c.reference_id)
        )).where(ranked.c.n <= 17).order_by(ranked.c.action_id, ranked.c.n)).all()
        for action_id, source in sources:
            refs[action_id].append(dict(url=source.url, path=source.path, title=source.title, excerpt=source.excerpt))
    result = {}
    for entry in entries:
        card = loads(entry.card_json, {})
        sources = refs[entry.action_id]
        primary = sources[0] if sources else {}
        card.update(sources=sources[:16], sources_truncated=len(sources) > 16, source_url=primary.get("url", ""), source_title=primary.get("title", ""),
                    source_path=primary.get("path", ""), excerpt=primary.get("excerpt", ""))
        result[entry.key] = card
    return result


def _order():
    return (Progress.day.desc(), Progress.observed_at.desc(), Progress.key.desc())


def list_stories(session, *, start_day, end_day, country="", category="", limit=60, offset=0):
    """Count and rank narrow filtered keys; read card payloads only for this page."""
    _page(limit, offset)
    conditions = [Progress.day.between(start_day, end_day)]
    if country:
        conditions.append(Progress.country == country.lower())
    if category:
        conditions.append(Progress.key.in_(select(Category.progress_key).where(Category.category == category)))
    total = session.exec(select(func.count(func.distinct(Progress.story_id))).where(*conditions)).one()
    result = dict(items=[], total=total, offset=offset, limit=limit)
    if total <= offset:
        return result
    latest = func.max(Progress.day)
    freshness = func.max(Progress.day + "|" + Progress.observed_at)
    groups = session.exec(select(Progress.story_id, func.count(func.distinct(Progress.action_id)), latest).where(*conditions)
                          .group_by(Progress.story_id).order_by(freshness.desc(), Progress.story_id)
                          .offset(offset).limit(limit)).all()
    page_ids = [story_id for story_id, _, _ in groups]
    conditions.append(Progress.story_id.in_(page_ids))
    rank = func.row_number().over(partition_by=Progress.story_id, order_by=_order())
    ranked = select(Progress.key, rank.label("rank")).where(*conditions).subquery()
    newest = session.exec(select(Progress).join(ranked, Progress.key == ranked.c.key)
                          .where(ranked.c.rank == 1)).all()
    cards = _cards(session, newest)
    by_story = {row.story_id: cards[row.key] for row in newest}
    counts = dict(session.exec(select(Progress.story_id, func.count(func.distinct(Source.document_id)))
                               .join(Source, Source.progress_key == Progress.key)
                               .where(*conditions).group_by(Progress.story_id)).all())
    countries, categories = defaultdict(list), defaultdict(list)
    for sid, value in session.exec(select(Progress.story_id, Progress.country)
                                   .where(*conditions, Progress.country != "").distinct()):
        countries[sid].append(value)
    for sid, value in session.exec(select(Progress.story_id, Category.category)
                                   .join(Category, Category.progress_key == Progress.key)
                                   .where(*conditions).distinct()):
        categories[sid].append(value)
    result["items"] = [dict(id=sid, title=by_story[sid]["title"], count=count, reports=counts.get(sid, 0),
                            latest_day=last, latest=by_story[sid], countries=sorted(countries[sid]),
                            categories=sorted(categories[sid]))
                       for sid, count, last in groups if sid in by_story]
    return result


def story_detail(session, story_id, *, limit=40, offset=0):
    _page(limit, offset)
    filtered = Progress.story_id == story_id
    total = session.exec(select(func.count(func.distinct(Progress.action_id))).where(filtered)).one()
    if not total:
        return None
    rank = func.row_number().over(partition_by=Progress.action_id, order_by=_order())
    ranked = select(Progress.key, rank.label("rank")).where(filtered).subquery()
    query = select(Progress).join(ranked, ranked.c.key == Progress.key).where(ranked.c.rank == 1).order_by(*_order())
    rows = session.exec(query.offset(offset).limit(limit)).all()
    newest = rows[0] if offset == 0 and rows else session.exec(query.limit(1)).first()
    if newest is None:
        return None
    cards = _cards(session, rows)
    return dict(id=story_id, title=loads(newest.card_json, {})["title"], total=total, limit=limit,
                offset=offset, items=[cards[row.key] for row in rows])

"""Read cited actions and follow a selected action across observation days."""
from datetime import date, datetime
from urllib.parse import urlsplit

from sqlalchemy import func, tuple_
from sqlmodel import Session, select

from ..dedup.normalize import canonicalize_url
from ..digest.calendar import BEIJING
from ..intake.official_models import OfficialEvent
from ..selection.service import _country_words
from ..selection.source_content import compatible_titles, source_url
from ..selection.source_models import SourcePreview
from ..storage.articles import identity_key
from ..storage.utils import loads
from ..world_radar.events import _article_path
from ..world_radar.models import WorldProgress as Progress, WorldStorySource as Source
from ..world_radar.relations import _parse_path, archived_originals
from ..world_radar.stories import _FACILITIES
from .models import ActionVector


MAX_SOURCES = 64
MAX_STORY = 24
MAX_NEARBY = 48
MAX_POSSIBLE = 6


def _action_row():
    return (select(ActionVector.action_id, ActionVector.progress_key, ActionVector.story_id,
                   ActionVector.title, ActionVector.first_day, ActionVector.occurred_on,
                   ActionVector.category, ActionVector.country, ActionVector.state, Progress.card_json)
            .join(Progress, (Progress.key == ActionVector.progress_key) &
                            (Progress.action_id == ActionVector.action_id)))


def _actions(session, rows):
    official_ids = [row.progress_key[6:] for row in rows if row.progress_key.startswith('gdelt:')]
    actors = {key: [name for name in dict.fromkeys((first, second)) if name]
              for key, first, second in session.exec(select(OfficialEvent.event_id, OfficialEvent.actor1_name,
                     OfficialEvent.actor2_name).where(OfficialEvent.event_id.in_(official_ids)))} if official_ids else {}
    actions = {}
    for row in rows:
        card = loads(row.card_json, {})
        actions[row.action_id] = dict(action_id=row.action_id, progress_key=row.progress_key, story_id=row.story_id,
            title=row.title, first_day=row.first_day, day=row.first_day, occurred_on=row.occurred_on,
            country=row.country, category=row.category, state=row.state, place=card.get('place') or '',
            actors=actors.get(row.progress_key[6:], []) if row.progress_key.startswith('gdelt:') else [],
            date_basis=card.get('status') or '', source_kind=card.get('source_kind') or '')
    return actions


def _pointers(session, action_id, offset, limit):
    # A single action can contain many official progress rows. Several may
    # have the same URL and version. Page over distinct evidence pointers.
    keys = session.exec(select(func.min(Source.progress_key), Source.reference_id)
                        .join(Progress, Progress.key == Source.progress_key)
                        .where(Progress.action_id == action_id).group_by(Source.reference_id)
                        .order_by(func.min(Source.ordinal), Source.reference_id)
                        .offset(offset).limit(limit + 1)).all()
    refs = {}
    if keys:
        refs = {(s.progress_key, s.reference_id): s for s in session.exec(select(Source).where(
            tuple_(Source.progress_key, Source.reference_id).in_(keys[:limit])))}
    return [refs[k] for k in keys[:limit] if k in refs], len(keys) > limit


def _read_sources(session, rows):
    rows = [r for r in rows if source_url(r.url) and chr(92) not in r.url]
    # Only exact local article paths and direct publisher links may resolve
    # archived originals. A stale pin must never fall through to a different revision.
    local = {}
    for r in rows:
        try:
            key, rev = _parse_path(r.path)
        except (ValueError, UnicodeError):
            continue
        if (key and r.path == _article_path(key, rev)) or r.path == r.url:
            local[(r.url, r.path)] = (key, rev)
    archived = archived_originals(session, local)
    preview_keys = {identity_key({'url': url}) for (url, path), (_, rev) in local.items()
                    if not rev and (url, path) not in archived}
    previews = {p.key: p for p in session.exec(select(SourcePreview).where(SourcePreview.key.in_(preview_keys),
                SourcePreview.origin == 'source_page'))} if preview_keys else {}
    sources = []
    for r in rows:
        pair = (r.url, r.path)
        source = dict(reference_id=r.reference_id, progress_key=r.progress_key, url=r.url, path=r.url,
                      title=r.title, excerpt=r.excerpt, kind='index', article_key='', revision=0,
                      published_at='', domain=urlsplit(r.url).hostname or '')
        if pair in archived:
            key, rev, doc, body = archived[pair]
            # Keep the displayed excerpt verbatim and, where possible, near the evidence cited in the index.
            pos = max(0, body.find(r.excerpt.strip())) if r.excerpt.strip() else 0
            source.update(kind='archived', article_key=key, revision=rev, path=_article_path(key, rev),
                          title=doc.get('title') or r.title, published_at=doc.get('published_at') or '',
                          excerpt=body[pos:pos + 1200].strip())
        elif pair in local and not local[pair][1]:
            p = previews.get(identity_key({'url': r.url}))
            if (p and p.excerpt.strip() and canonicalize_url(p.source_url) == canonicalize_url(r.url)
                    and (not r.title or compatible_titles(p.title, r.title))):
                source.update(kind='publisher', title=p.title or r.title, excerpt=p.excerpt[:1200],
                              published_at=p.published_at)
        sources.append(source)
    return sources


def action_detail(session, action_id, *, limit=16, offset=0):
    if not 1 <= limit <= MAX_SOURCES or offset < 0:
        raise ValueError('进展来源分页超出范围')
    action = _actions(session, session.exec(_action_row().where(ActionVector.action_id == action_id)).all()).get(action_id)
    if action is None:
        raise KeyError('进展已撤回或尚未进入索引')
    pointers, more = _pointers(session, action_id, offset, limit)
    return dict(action, sources=_read_sources(session, pointers), sources_more=more, source_offset=offset,
                next_offset=offset + limit if more else None)


def _timeline_sources(session, ids):
    """Fetch a bounded set of references per action in one query, including aliased records."""
    if not ids:
        return {}
    ranking = func.row_number().over(partition_by=Progress.action_id,
                                     order_by=(Source.ordinal, Progress.key, Source.reference_id))
    ranked = (select(Progress.action_id, Source.reference_id, Source.url, Source.title, ranking.label('seq'))
              .join(Progress, Progress.key == Source.progress_key)
              .where(Progress.action_id.in_(ids))).subquery()
    rows = session.exec(select(ranked.c.action_id, ranked.c.reference_id, ranked.c.url, ranked.c.title)
                        .where(ranked.c.seq <= 3).order_by(ranked.c.action_id, ranked.c.seq))
    grouped = {}
    for key, reference, url, title in rows:
        group = grouped.setdefault(key, {})
        if source_url(url) and chr(92) not in url:
            group.setdefault(reference, dict(url=url, path=url, title=title, kind='index', reference_id=reference))
    return {key: list(refs.values()) for key, refs in grouped.items()}


def _name(name):
    return ' '.join(name.casefold().split())


def _possible(anchor, other, score):
    if score < 0.65:
        return ''
    shared = set(_name(n) for n in anchor['actors']) & set(_name(n) for n in other['actors'])
    place, second = _name(anchor['place']), _name(other['place'])
    if place and place == second and place not in _country_words() and shared:
        return '同一地点及参与方，内容相近，关联待核'
    if len(shared) >= 2 and anchor['category'] == other['category'] and anchor['category'] != 'other':
        return '两方参与者和行动类别相同，关联待核'
    for pattern in _FACILITIES.values():
        if pattern.search(anchor['title']) and pattern.search(other['title']):
            return '涉及同一处设施，内容相近，关联待核'
    return ''


def trace(engine, search, *, anchor_id, start_day, end_day, map_day, country=''):
    """Return dated observations in a receipt window. Never infer causal edges from similarity."""
    from .search import SearchUnavailable

    start, end = date.fromisoformat(start_day), date.fromisoformat(end_day)
    if (start.isoformat() != start_day or end.isoformat() != end_day or start.year < 1979 or
            not 0 <= (end - start).days <= 6 or end > datetime.now(BEIJING).date()):
        raise ValueError('请选择截至今天的 1 至 7 个首次收录日')
    with Session(engine) as session:
        anchor = action_detail(session, anchor_id, limit=2)

    availability = ''
    try:
        found = search.find(anchor_id=anchor_id, start_day=start_day, end_day=end_day, map_day=map_day,
                            country=country, limit=MAX_NEARBY)
    except SearchUnavailable as exc:
        availability = str(exc)
        found = dict(items=[], coverage={}, scanned=0)

    neighbors = {row['action_id']: row for row in found['items']}
    with Session(engine) as session:
        within = [ActionVector.first_day.between(start_day, end_day), ActionVector.action_id != anchor_id]
        if country:
            within.append(ActionVector.country == country)
        story = session.exec(_action_row().where(*within, Progress.story_id == anchor['story_id'])
                             .order_by(ActionVector.first_day.desc(), ActionVector.action_id)
                             .limit(MAX_STORY + 1)).all()
        others = session.exec(_action_row().where(*within, ActionVector.action_id.in_(list(neighbors)))).all() if neighbors else []
        candidates = _actions(session, list(story[:MAX_STORY]) + list(others))
        milestones, undated = [], []
        refs = _timeline_sources(session, list(candidates))
        count_similar = 0
        # Preserve vector ranking when keeping only a few tentative cross-story matches.
        keys = dict.fromkeys([*(row.action_id for row in story[:MAX_STORY]), *neighbors])
        for key in keys:
            item = candidates.get(key)
            if not item or key not in refs or not refs[key]:
                continue
            point = neighbors.get(key, {})
            same = item['story_id'] == anchor['story_id']
            reason = '同一索引议题' if same else _possible(anchor, item, point.get('score', 0))
            if not reason or (not same and count_similar >= MAX_POSSIBLE):
                continue
            count_similar += int(not same)
            entry = {**point, **item, 'match_kind': 'same_story' if same else 'possible',
                     'reason': reason, 'sources': refs[key], 'date': item['occurred_on']}
            (milestones if item['occurred_on'] else undated).append(entry)
    order = lambda item: (item['occurred_on'], item['first_day'], item['action_id'])
    return dict(anchor=anchor, items=sorted(milestones, key=order), undated=sorted(undated, key=order),
                scanned=found.get('scanned', 0), coverage=found.get('coverage', {}),
                start_day=start_day, end_day=end_day, map_day=map_day, unavailable=availability,
                map_revision=found.get('map_revision', 0), projection=found.get('projection', 'unavailable'),
                same_story_truncated=len(story) > MAX_STORY)

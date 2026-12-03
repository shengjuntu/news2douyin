"""Read relations for one indexed progress and explicitly review a proposed link."""
from contextlib import contextmanager
from typing import Annotated, Literal
from urllib.parse import quote, urlencode

from fastapi import Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import select

from ..selection.source_content import source_url
from ..storage.db import session_scope
from ..storage.utils import loads
from ..world_radar import relation_candidates, relations
from ..world_radar.models import WorldProgress, WorldStorySource
from .desk import safe_back
from .research import same_origin

PATH = '/radar/world/relations'
API = '/api' + PATH
KEY = Annotated[str, Field(min_length=1, max_length=512)]
Kind = Literal['causes', 'amplifies', 'mitigates', 'followup']
KINDS = dict(causes='导致', amplifies='加剧', mitigates='缓解', followup='后续进展')
STATES = dict(candidate='待核', confirmed='已核对', rejected='已驳回', revoked='已撤销')


class Proposal(BaseModel):
    model_config = ConfigDict(extra='forbid')
    from_key: KEY
    to_key: KEY
    kind: Kind
    mechanism: str = Field(min_length=1, max_length=2000)
    alternative: str = Field(default='', max_length=2000)


class ImportNode(BaseModel):
    model_config = ConfigDict(extra='forbid')
    to_key: KEY
    case_key: KEY
    node_key: KEY


class Review(BaseModel):
    model_config = ConfigDict(extra='forbid')
    progress_key: KEY
    decision: Literal['confirm', 'reject', 'revoke']
    article_key: str = Field(default='', max_length=512)
    revision: int = Field(default=0, ge=0)
    quote: str = Field(default='', max_length=2000)


@contextmanager
def _errors():
    try:
        yield
    except KeyError as exc:
        raise HTTPException(404, '找不到对应的进展或关系。') from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _progress(session, key):
    row = session.get(WorldProgress, key)
    if row is None:
        raise HTTPException(404, '这项进展已不在当前索引中。')
    return row


def _brief(row):
    card = loads(row.card_json, {})
    return dict(key=row.key, action_id=row.action_id, title=card.get('title') or row.key, day=row.day,
                occurred_on=card.get('occurred_on', ''), story_id=row.story_id)


def _safe_url(raw):
    return source_url(raw) if isinstance(raw, str) and '\\' not in raw else ''


def _materials(session, target):
    rows = session.exec(select(WorldStorySource).where(WorldStorySource.progress_key == target.key)
                        .order_by(WorldStorySource.ordinal).limit(16)).all()
    return [dict(title=row.title or '打开原文', url=url) for row in rows if (url := _safe_url(row.url))]


def _search(session, target, query):
    # Key lookup works over the complete index. Fuzzy lookup is explicitly
    # bounded so a short or empty query never scans millions of JSON payloads.
    query = query.strip()
    direct = session.get(WorldProgress, query) if query else None
    if direct:
        item, current = _brief(direct), _brief(target)
        if (direct.action_id == target.action_id or item['occurred_on'] and current['occurred_on']
                and item['occurred_on'] > current['occurred_on']):
            return []
        return [item]
    base = select(WorldProgress).where(WorldProgress.day <= target.day)
    members = session.exec(base.where(WorldProgress.story_id == target.story_id)
                           .order_by(WorldProgress.day.desc(), WorldProgress.observed_at.desc(),
                                     WorldProgress.key.desc()).limit(200)).all()
    if query:
        members += session.exec(base.order_by(WorldProgress.day.desc(), WorldProgress.story_id.desc())
                                .limit(200)).all()
    seen = {target.action_id}
    items = []
    for row in members:
        if row.action_id in seen:
            continue
        item = _brief(row)
        if query and query.casefold() not in item['title'].casefold():
            continue
        seen.add(row.action_id)
        items.append(item)
        if len(items) == 24:
            break
    return items


def _state(session, target, page):
    items = relations.for_progress(session, target.key, limit=26, offset=25 * (page - 1))
    if page > 1 and not items:
        raise HTTPException(404, '这一页没有关系记录。')
    return dict(progress=_brief(target), items=items[:25], page=page, has_more=len(items) > 25,
                candidates=relation_candidates.candidates(session, target.key), sources=_materials(session, target))


def _linked(session, relation_id, target):
    item = relations.get_relation(session, relation_id)
    if target.key not in (item['from_key'], item['to_key']) and target.action_id not in (
            item.get('from_action'), item.get('to_action')):
        raise HTTPException(409, '关系与当前进展不匹配。')
    return item


def register(app, engine, render):
    @app.get(PATH, response_class=HTMLResponse)
    def relation_page(progress: KEY, back: Annotated[str, Query(max_length=1500)] = '',
                      page: Annotated[int, Query(ge=1, le=1000000)] = 1):
        with session_scope(engine) as session, _errors():
            data = _state(session, _progress(session, progress), page)
        story_path = '/radar/world/stories/' + quote(data['progress']['story_id'], safe='')
        previous = safe_back(back)
        if previous.partition('?')[0] not in (story_path, '/radar/world/semantic'):
            previous = story_path
        for item in data['items']:
            item['source_url'] = _safe_url(item.get('source_url'))
            item['origin_url'] = _safe_url(item.get('origin_url'))
        for lead in data['candidates']:
            lead['source_url'] = _safe_url(lead.get('source_url'))
        return render('world_relations.html', active='radar', data=data, back=previous, kinds=KINDS, states=STATES,
                      causal_path='/radar/causes?' + urlencode(dict(progress_key=progress)),
                      prev_url='?' + urlencode(dict(progress=progress, back=previous, page=page-1)),
                      next_url='?' + urlencode(dict(progress=progress, back=previous, page=page+1)))

    @app.get(API)
    def progress_relations(progress: KEY, page: Annotated[int, Query(ge=1, le=1000000)] = 1):
        with session_scope(engine) as session, _errors():
            return _state(session, _progress(session, progress), page)

    @app.get(API + '/search')
    def search_progress(progress: KEY, q: Annotated[str, Query(max_length=512)] = ''):
        with session_scope(engine) as session:
            return dict(items=_search(session, _progress(session, progress), q))

    @app.post(API, dependencies=[Depends(same_origin)])
    def create_proposal(body: Proposal):
        with session_scope(engine) as session, _errors():
            result = relations.propose(session, **body.model_dump())
            session.commit()
            return result

    @app.post(API + '/import', dependencies=[Depends(same_origin)])
    def import_proposal(body: ImportNode):
        with session_scope(engine) as session, _errors():
            result = relation_candidates.import_candidate(session, **body.model_dump())
            session.commit()
            return result

    @app.get(API + '/{relation_id}/evidence')
    def evidence(relation_id: KEY, progress: KEY):
        with session_scope(engine) as session, _errors():
            _linked(session, relation_id, _progress(session, progress))
            return dict(items=relations.evidence_options(session, relation_id))

    @app.post(API + '/{relation_id}/review', dependencies=[Depends(same_origin)])
    def review(relation_id: KEY, body: Review):
        with session_scope(engine) as session, _errors():
            _linked(session, relation_id, _progress(session, body.progress_key))
            result = relations.review(session, relation_id, **body.model_dump(exclude={'progress_key'}))
            session.commit()
            return result

"""Browse published daily maps. Only explicit POST requests schedule work."""
from datetime import date, datetime, timedelta
from typing import Annotated

from fastapi import Depends, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..desk.places import countries
from ..digest.calendar import BEIJING
from ..event_embeddings.queue import enabled as vectors_enabled, enqueue_enabled
from ..semantic import daily
from ..storage.db import session_scope
from ..world_radar.events import CATEGORIES
from .research import same_origin


PAGE = '/radar/world/semantic'
API = '/api' + PAGE
SelectedDay = Annotated[str, Query(max_length=10)]


def _day(value, today):
    try:
        parsed = date.fromisoformat(value)
        if str(parsed) != value or not date(1979, 1, 1) <= parsed <= today:
            raise ValueError
    except ValueError:
        raise HTTPException(422, '请选择 1979 年至今天之间的日期。') from None
    return value


class DayRange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    start_day: str
    end_day: str


ShortID = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]


class SearchWindow(DayRange):
    map_day: str
    country: str = Field(default='', max_length=8, pattern=r'^(?:[A-Za-z]{2})?$')
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, lt=500)


class TextSearch(SearchWindow):
    query: Question


class AnchorSearch(SearchWindow):
    anchor_id: ShortID


class SelectedMaterials(DayRange):
    question: Question
    action_ids: list[ShortID] = Field(min_length=1, max_length=8)
    anchor_id: str = Field(default='', max_length=256)


class ResearchRequest(SelectedMaterials):
    request_id: str = Field(min_length=8, max_length=96, pattern=r'^[A-Za-z0-9_-]+$')
    search_query: str = Field(default='', max_length=600)


def _window(body):
    today = datetime.now(BEIJING).date()
    start = date.fromisoformat(_day(body.start_day, today))
    end = date.fromisoformat(_day(body.end_day, today))
    if not 0 <= (end - start).days <= 6:
        raise HTTPException(422, '请选择连续 1 至 7 个北京时间日')
    if isinstance(body, SearchWindow):
        _day(body.map_day, today)


def _result(fn, *args, **kwargs):
    from ..llm.client.embedding import EmbeddingError
    from ..semantic.search import SearchBusy, SearchUnavailable
    try:
        value = fn(*args, **kwargs)
    except KeyError:
        raise HTTPException(404, '所选进展已不可用，请刷新选择') from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except SearchBusy:
        raise HTTPException(429, '已有语义检索正在运行，请稍后重试', headers={'Retry-After': '3'}) from None
    except SearchUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    except EmbeddingError:
        raise HTTPException(503, '暂时无法生成查询向量，请检查向量服务与索引模型配置') from None
    return JSONResponse(value, headers={'Cache-Control': 'no-store'})


def register(app, engine, render):
    from ..semantic.search import SemanticSearch
    from ..semantic.explore import action_detail, trace
    from ..semantic.answer import answer_selected
    from ..research import semantic_dispatch
    from ..semantic.transcription import configured as transcription_configured
    from .semantic_voice import register_transcription

    app.state.semantic_search = SemanticSearch(engine)
    explicit = [Depends(same_origin)]
    register_transcription(app)

    def selected(session, value, today):
        if value:
            return _day(value, today)
        return daily.latest_published_day(session) or str(today - timedelta(days=1))

    @app.get(PAGE, response_class=HTMLResponse)
    def semantic_page(day: SelectedDay = '', q: Annotated[str, Query(max_length=600)] = ''):
        today = datetime.now(BEIJING).date()
        with session_scope(engine) as session:
            day = selected(session, day, today)
        return render('semantic_map.html', active='radar', selected_day=day, today=str(today), initial_query=q,
                      labels={'country': countries(), 'category': CATEGORIES})

    @app.get(API)
    def semantic_data(day: SelectedDay = ''):
        today = datetime.now(BEIJING).date()
        with session_scope(engine) as session:
            data = daily.read_day(session, selected(session, day, today))
            data['history'] = daily.day_history(session, limit=30)
            data['voice_transcription'] = transcription_configured()
            if not vectors_enabled():
                data['embedding_state'] = 'disabled'
            elif not enqueue_enabled():
                data['embedding_state'] = 'unconfigured'
            elif getattr(app.state.action_vectors, 'error', ''):
                data['embedding_state'] = 'error'
            else:
                data['embedding_state'] = 'configured'
        return JSONResponse(data, headers={'Cache-Control': 'no-store'})

    @app.post(API + '/generate', status_code=202, dependencies=[Depends(same_origin)])
    def generate(body: DayRange):
        today = datetime.now(BEIJING).date()
        start = _day(body.start_day, today)
        end = _day(body.end_day, today)
        if end < start:
            raise HTTPException(422, '结束日期早于开始日期。')
        try:
            with session_scope(engine) as session:
                result = daily.request_days(session, start, end)
                session.commit()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        app.state.semantic_map_worker.wake()
        return result

    @app.post(API + '/search', dependencies=explicit)
    def find_actions(body: TextSearch):
        _window(body)
        return _result(app.state.semantic_search.find, **body.model_dump())

    @app.get(API + '/action')
    def selected_action(action_id: Annotated[str, Query(min_length=1, max_length=256)],
                        limit: Annotated[int, Query(ge=1, le=32)] = 16,
                        offset: Annotated[int, Query(ge=0, le=1000)] = 0):
        with session_scope(engine) as session:
            return _result(action_detail, session, action_id, limit=limit, offset=offset)

    @app.post(API + '/neighbors', dependencies=explicit)
    def neighbors(body: AnchorSearch):
        _window(body)
        return _result(app.state.semantic_search.find, **body.model_dump())

    @app.post(API + '/trace', dependencies=explicit)
    def follow_action(body: AnchorSearch):
        _window(body)
        return _result(trace, engine, app.state.semantic_search, country=body.country.lower(),
                       **body.model_dump(exclude={'limit', 'offset', 'country'}))

    @app.post(API + '/answer', dependencies=explicit)
    def answer(body: SelectedMaterials):
        _window(body)
        return _result(answer_selected, engine, body.question, body.action_ids)

    @app.post(API + '/research', dependencies=explicit)
    def start_research(body: ResearchRequest):
        _window(body)
        return _result(semantic_dispatch.start, engine, app.state.research, query=body.question,
                       **body.model_dump(exclude={'question'}))

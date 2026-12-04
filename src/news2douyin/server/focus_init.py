"""Endpoints for local scope drafts and asynchronous interpretation."""
from typing import Annotated, Literal

from fastapi import Depends
from pydantic import BaseModel, Field
from sqlmodel import Session

from ..desk import focus_filter, focus_jobs
from .research import same_origin
from .tasks import task_call


Anchor = Annotated[str, Field(min_length=2, max_length=160)]
Anchors = Annotated[list[Anchor], Field(min_length=1, max_length=12)]


class InterpretInput(BaseModel):
    description: str = Field(min_length=1, max_length=4000)
    method: Literal['local', 'model'] = 'model'
    graph: bool = False
    seed: str = Field(default='', max_length=160)
    watch: str = Field(default='', max_length=160)
    instruction: str = Field(default='', max_length=1000)
    anchors: Anchors | None = None


class CreateInput(BaseModel):
    prospective: bool = False
    draft: str = Field(min_length=1, max_length=80)
    spec: dict | None = None
    seed: str = Field(default='', max_length=160)
    anchors: Anchors | None = None


class VersionInput(BaseModel):
    version: int = Field(ge=1)


class PreviewInput(VersionInput):
    spec: dict
    description: str = Field(default='', max_length=4000)


class DefinitionInput(VersionInput):
    prospective: bool = False
    description: str = Field(default='', max_length=4000)
    spec: dict | None = None
    draft: str = Field(default='', max_length=80)
    anchors: Anchors | None = None


def register(app, engine):
    def db():
        with Session(engine, expire_on_commit=False) as session:
            yield session

    @app.post('/api/focus/interpret', status_code=202, dependencies=[Depends(same_origin)])
    def interpret(payload: InterpretInput, s=Depends(db)):
        return task_call(focus_jobs.submit_build, s, payload.description, method=payload.method, graph=payload.graph, seed=payload.seed,
                         watch=payload.watch, instruction=payload.instruction, anchors=payload.anchors)

    @app.get('/api/focus/interpret/{key}')
    def get_interpretation(key: str, s=Depends(db)):
        return task_call(focus_jobs.get_build, s, key)

    @app.post('/api/focus/from-description', status_code=201, dependencies=[Depends(same_origin)])
    def create(payload: CreateInput, s=Depends(db)):
        return task_call(focus_jobs.create_from_build, s, payload.draft, payload.spec, payload.seed,
                         anchors=payload.anchors, prospective=payload.prospective)

    @app.put('/api/focus/{key}/definition', dependencies=[Depends(same_origin)])
    def edit(key: str, payload: DefinitionInput, s=Depends(db)):
        return task_call(focus_jobs.update_definition, s, key, payload.version,
                         payload.description, payload.spec, payload.draft, anchors=payload.anchors,
                         prospective=payload.prospective)

    @app.get('/api/focus/{key}/filter')
    def filter_editor(key: str, s=Depends(db)):
        return task_call(focus_filter.editor, s, key)

    @app.post('/api/focus/{key}/filter/preview', dependencies=[Depends(same_origin)])
    def filter_preview(key: str, payload: PreviewInput, s=Depends(db)):
        return task_call(focus_filter.preview, s, key, payload.version, payload.spec, payload.description)

    @app.post('/api/focus/{key}/filter/replay', status_code=202, dependencies=[Depends(same_origin)])
    def filter_replay(key: str, payload: VersionInput, s=Depends(db)):
        return task_call(focus_filter.queue_replay, s, key, payload.version)

    @app.get('/api/focus/{key}/tracking')
    def tracking(key: str, s=Depends(db)):
        return task_call(focus_jobs.status, s, key)

    @app.post('/api/focus/{key}/tracking/retry', dependencies=[Depends(same_origin)])
    def retry(key: str, s=Depends(db)):
        return task_call(focus_jobs.retry, s, key)

    @app.get('/api/focus/{key}/decisions/{event}')
    def decisions(key: str, event: str, s=Depends(db)):
        return task_call(focus_jobs.decisions, s, key, event)

"""Focus mission settings and the last durable receipts from the research worker."""

import json
from urllib.parse import quote

from fastapi import Depends, Form, HTTPException, Path
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func
from sqlmodel import select

from ..desk import service as desk
from ..policy_sources.registry import SOURCES
from ..standing import actions, focus
from ..standing.action_models import StandingAction
from ..tasks.control import TaskConflict
from .research import same_origin
from .tasks import task_call


class MissionInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question: str = Field(min_length=1, max_length=1000)
    source: str = Field('', max_length=2048)
    condition: str = Field('', max_length=100)
    due_at: str = Field('', max_length=64)
    enabled: bool = True
    include_in_export_weekly: bool = False
    expected_epoch: int | None = Field(None, ge=0)


class MissionState(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool
    expected_epoch: int | None = Field(None, ge=0)


def snapshot(session, key):
    mission = focus.get_mission(session, key)
    status = actions.latest_status(session, mission['key'], mission['epoch']) if mission else {}
    check = status.get('check') or {}
    if check.get('evidenceRef') and check.get('checkedAt'):
        sample = session.exec(select(StandingAction.key).where(
            StandingAction.mission_key == key, StandingAction.evidence_ref == check['evidenceRef'],
            StandingAction.checked_at == check['checkedAt'], StandingAction.kind == 'observe',
            StandingAction.state == 'delivered', StandingAction.checked_document_json != ''
        ).limit(1)).first()
        if sample:
            status['snapshot_url'] = '/focus/' + quote(key, safe='') + '/standing/samples/' + sample
    return dict(mission=mission, status=status)


def page_context(session, key):
    return dict(**snapshot(session, key), sources=tuple(SOURCES.values()))


def register(app, db, render):
    root = '/api/focus/{key}/standing'

    @app.get(root)
    def read(key: str, session=Depends(db)):
        task_call(desk.get_watch, session, key)
        return JSONResponse(task_call(snapshot, session, key), headers={'Cache-Control': 'private, no-store'})

    @app.get('/focus/{key}/standing/samples/{sample}')
    def checked_sample(key: str, sample: str = Path(pattern=r'^[0-9a-f]{64}$'), session=Depends(db)):
        watch = task_call(desk.get_watch, session, key)
        row = session.exec(select(StandingAction.checked_document_json, StandingAction.result_json,
                                  StandingAction.evidence_ref).where(
            StandingAction.key == sample, StandingAction.mission_key == key, StandingAction.kind == 'observe',
            StandingAction.state == 'delivered', func.length(StandingAction.checked_document_json).between(1, 1_000_000),
            func.length(StandingAction.result_json) <= 40_000)).first()
        if not row:
            raise HTTPException(404, '找不到这次官方核验的样本')
        document, receipt, ref = json.loads(row[0]), json.loads(row[1]), row[2]
        check = receipt.get('check') or {}
        if not ref or document.get('evidenceRef') != ref or check.get('evidenceRef') != ref:
            raise HTTPException(404, '此样本缺少对应的核验回执')
        response = render('focus_standing_sample.html', active='focus', w=watch, document=document, check=check)
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @app.put(root, dependencies=[Depends(same_origin)])
    def save(key: str, body: MissionInput, session=Depends(db)):
        return task_call(focus.configure, session, key, **body.model_dump())

    @app.put(root + '/enabled', dependencies=[Depends(same_origin)])
    def switch(key: str, body: MissionState, session=Depends(db)):
        return task_call(focus.set_enabled, session, key, **body.model_dump())

    def back(key):
        return RedirectResponse('/focus/' + quote(key, safe='') + '?view=standing#standing-research', 303)

    def form_error(session, key, error, **context):
        session.rollback()
        watch = task_call(desk.get_watch, session, key)
        response = render('focus_standing_error.html', active='focus', w=watch,
                          standing=page_context(session, key), error=str(error), **context)
        response.status_code = 409 if isinstance(error, TaskConflict) else 422
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @app.post('/focus/{key}/standing', dependencies=[Depends(same_origin)], include_in_schema=False)
    def save_form(key: str, question: str = Form(max_length=1000), source: str = Form('', max_length=2048),
                  condition: str = Form('', max_length=100), due_local: str = Form('', max_length=32),
                  include_in_export_weekly: bool = Form(False), expected_epoch: int = Form(ge=0),
                  session=Depends(db)):
        current = focus.get_mission(session, key)
        fields = dict(question=question, source=source, condition=condition,
                      include_in_export_weekly=include_in_export_weekly)
        try:
            # datetime-local has no offset. The form labels the time zone explicitly.
            focus.configure(session, key, **fields, due_at=(due_local + '+08:00') if due_local else '',
                            enabled=current['enabled'] if current else True, expected_epoch=expected_epoch)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            return form_error(session, key, exc, draft=dict(**fields, due_local=due_local))
        return back(key)

    @app.post('/focus/{key}/standing/enabled', dependencies=[Depends(same_origin)], include_in_schema=False)
    def switch_form(key: str, enabled: bool = Form(), expected_epoch: int = Form(ge=1), session=Depends(db)):
        try:
            focus.set_enabled(session, key, enabled, expected_epoch=expected_epoch)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            return form_error(session, key, exc)
        return back(key)

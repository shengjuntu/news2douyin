"""Read published world briefings and queue refresh requests."""
from datetime import datetime
from urllib.parse import urlencode

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from ..digest.calendar import BEIJING
from ..storage.db import session_scope
from ..world_radar import brief_runtime, briefing
from .research import same_origin
from .semantic_map import _day


PAGE = '/radar/world/brief'


def register(app, engine, render):
    def date_for(session, raw, today):
        return _day(raw, today) if raw else (briefing.latest_day(session, today.isoformat()) or today.isoformat())

    @app.get(PAGE, response_class=HTMLResponse)
    def page(day: str = Query('', max_length=10), revision: int | None = Query(None, ge=1)):
        today = datetime.now(BEIJING).date()
        with session_scope(engine) as session:
            selected = date_for(session, day, today)
            edition = briefing.read(session, selected, revision)
            job = brief_runtime.job_view(session, selected)
        if revision and not edition:
            raise HTTPException(404, '该版简报不存在')
        return render('world_brief.html', active='radar', day=selected, edition=edition,
                      today=today.isoformat(), job=job, pinned=bool(revision),
                      auto_enabled=brief_runtime.auto_enabled(),
                      auto_time=brief_runtime.schedule_time().strftime('%H:%M'))

    @app.post(PAGE)
    def generate(request: Request, day: str = Form(..., min_length=10, max_length=10),
                 use_model: bool = Form(False)):
        same_origin(request)
        if request.headers.get('sec-fetch-site') == 'cross-site':
            raise HTTPException(403, '跨来源请求被拒绝')
        selected = _day(day, datetime.now(BEIJING).date())
        brief_runtime.request(engine, selected, use_model=use_model)
        app.state.world_brief_worker.wake()
        return RedirectResponse(PAGE + '?' + urlencode({'day': selected}), 303)

    @app.get('/api' + PAGE + '/status')
    def status(day: str = Query(..., min_length=10, max_length=10)):
        selected = _day(day, datetime.now(BEIJING).date())
        with session_scope(engine) as session:
            job = brief_runtime.job_view(session, selected)
        return JSONResponse(job, headers={'Cache-Control': 'no-store'})

    @app.get(PAGE + '.md')
    def export(day: str = Query('', max_length=10), revision: int | None = Query(None, ge=1)):
        with session_scope(engine) as session:
            selected = date_for(session, day, datetime.now(BEIJING).date())
            edition = briefing.read(session, selected, revision)
        if not edition:
            raise HTTPException(404, '请先生成这一天的简报')
        return Response(briefing.markdown(edition), media_type='text/markdown',
                        headers={'Content-Disposition': f'attachment; filename="world-brief-{selected}-r{edition["revision"]}.md"'})

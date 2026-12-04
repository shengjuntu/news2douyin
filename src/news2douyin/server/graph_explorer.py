"""Global activity graph and focus graph pages."""
from typing import Literal
from urllib.parse import quote, urlencode

from fastapi import Depends, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session

from ..desk.people_view import DAY_OPTIONS
from ..search.dates import calendar_day
from .research import same_origin
from .tasks import task_call


def _graph_scope(view: Literal['global', 'focus'] = 'global',
                 lens: Literal['all', 'people'] = 'all',
                 days: int = Query(30), until: str = Query('', max_length=10)):
    if lens == 'people' and view != 'focus':
        raise HTTPException(422, '人物与组织视图需要指定焦点')
    if days not in DAY_OPTIONS:
        raise HTTPException(422, '事件窗口须为30、90或365天')
    if until:
        task_call(calendar_day, until, 'Asia/Shanghai')
    return view, lens, days, until


def focus_context(watch, *, lens, days, until, limit, investigation):
    from ..desk.graph_explorer import DEFAULT_LIMIT, MAX_LIMIT
    root = '/focus/' + quote(watch.key, safe='')
    view = {'view': 'graph'}
    if days != 30:
        view['days'] = days
    if until:
        view['until'] = until
    if limit != DEFAULT_LIMIT:
        view['limit'] = limit
    api = dict(view='focus', focus=watch.key, lens=lens, days=days, until=until, limit=limit)
    if lens == 'people':
        view['lens'] = 'people'
    return dict(mode='focus', selected=watch, graph_page=root, endpoint='/api/graphs?' + urlencode(api),
                lens=lens, days=days, until=until, day_options=DAY_OPTIONS, limit=limit,
                graph_all_url=root + '?' + urlencode({**view, 'lens': 'all'}),
                graph_people_url=root + '?' + urlencode({**view, 'lens': 'people'}),
                causal_page_root=root + '?' + urlencode(view), task_key=investigation,
                node_limits=sorted({100, DEFAULT_LIMIT, 480, MAX_LIMIT, limit}))


def register(app, engine, render):
    from ..desk.graph_explorer import DEFAULT_LIMIT, MAX_LIMIT, explore, focuses
    from ..desk import focus_event_runtime

    @app.get('/graphs', response_class=HTMLResponse, include_in_schema=False)
    def page(focus: str = Query('', max_length=100),
             limit: int = Query(DEFAULT_LIMIT, ge=20, le=MAX_LIMIT),
             investigation: str = Query('', max_length=35), scope=Depends(_graph_scope)):
        view, lens, days, until = scope
        if view == 'focus':
            if not focus:
                return RedirectResponse('/focus', status_code=302)
            with Session(engine) as session:
                if not any(item['key'] == focus for item in task_call(focuses, session)):
                    raise HTTPException(404, '没有找到这个焦点')
            url = '/focus/' + quote(focus, safe='') + '?' + urlencode(dict(
                view='graph', lens=lens, days=days, until=until, limit=limit, investigation=investigation))
            return RedirectResponse(url, status_code=302)
        if focus:
            raise HTTPException(422, '焦点编号只用于焦点图')
        return render('graph_explorer.html', active='graphs', mode='global', selected=None, lens='all',
                      graph_page='/graphs', endpoint='/api/graphs?' + urlencode(dict(view='global', **({'limit': limit} if limit != DEFAULT_LIMIT else {}))),
                      limit=limit, node_limits=sorted({100, DEFAULT_LIMIT, 480, MAX_LIMIT, limit}))

    @app.get('/api/graphs')
    def data(focus: str = Query('', max_length=100),
             limit: int = Query(DEFAULT_LIMIT, ge=20, le=MAX_LIMIT), scope=Depends(_graph_scope)):
        view, lens, days, until = scope
        if view == 'focus' and not focus:
            raise HTTPException(422, '请为焦点图提供焦点编号')
        if view == 'global' and focus:
            raise HTTPException(422, '焦点编号只用于焦点图')
        if view == 'focus':
            with Session(engine) as session:
                return task_call(focus_event_runtime.read, session, focus, lens=lens, limit=limit)
        return task_call(explore, engine, app.state.desk.graph, view=view, focus=focus, limit=limit)

    @app.get('/api/graphs/focus/{key}/rebuild')
    def rebuild_status(key: str):
        with Session(engine) as session:
            return task_call(focus_event_runtime.status, session, key)

    @app.post('/api/graphs/focus/{key}/rebuild', status_code=202, dependencies=[Depends(same_origin)])
    def rebuild(key: str, days: int = Query(30), until: str = Query('', max_length=10)):
        if days not in DAY_OPTIONS:
            raise HTTPException(422, '事件窗口须为30、90或365天')
        with Session(engine) as session:
            return task_call(focus_event_runtime.request, session, key, days=days, until=until)


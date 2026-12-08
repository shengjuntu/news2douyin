"""HTTP entry points for the organized event graph and private focus views."""
from typing import Literal
from urllib.parse import quote, urlencode

from fastapi import Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session

from ..desk.graph_explorer import DEFAULT_LIMIT, FOCUS_MAX_LIMIT, MAX_LIMIT
from ..desk.people_view import DAY_OPTIONS
from ..knowledge import radar as projection
from ..search.dates import calendar_day
from .research import same_origin
from .tasks import task_call


class GraphQuestion(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question: str = Field(min_length=1, max_length=500)


def _options(scope: Literal['organized', 'global'] = 'organized',
             center: str = Query('', max_length=160),
             relation: Literal['all', 'sources', 'people', 'organizations', 'places', 'related'] = 'all',
             entity: str = Query('', max_length=160), start: str = Query('', max_length=10),
             end: str = Query('', max_length=10)):
    for day in (start, end):
        if day:
            task_call(calendar_day, day, 'Asia/Shanghai')
    if start and end and start > end:
        raise HTTPException(422, '起始日期不能晚于结束日期')
    if entity.strip() and relation not in ('all', 'people', 'organizations'):
        raise HTTPException(422, '指定人物或机构时，请选择全部关系、人物或机构')
    return dict(scope=scope, center=center.strip(), relation=relation, entity=entity.strip(), start=start, end=end)


def _radar_filters(q: str = Query('', max_length=200), country: str = Query('', max_length=100),
                   topic: str = Query('', max_length=160), mode: Literal['contains', 'terms'] = 'contains',
                   period: str = 'auto', band: str = Query('', max_length=30),
                   channel: str = 'all', provider: str = 'all'):
    return task_call(projection.checked, q=q, country=country, topic=topic, mode=mode, band=band,
                     period=period, channel=channel, provider=provider)


def _path(path, values):
    return path + '?' + urlencode({k: v for k, v in values.items() if v != ''})


def organized_context(params, options, graph_limit, offset, keys=()):
    """Keep list position and graph budget distinct across every view switch."""
    filters = {k: v for k, v in params.items() if k not in ('view', 'limit', 'source')}
    stable = dict(params, source='local', offset=offset)
    graph_params = dict(stable, view='graph')
    graph_options = dict(options, graph_limit=graph_limit)
    graph_values = dict(graph_params, **graph_options)
    api = dict(filters, **options, limit=graph_limit)
    from ..desk.graph_query import unrestricted
    global_sample_active = (options['scope'] == 'global' and not options['center'] and
                            options['relation'] == 'all' and unrestricted({**filters, **options}))
    global_sample_url = _path('/radar', dict(source='local', view='graph', scope='global',
                                            period='all', graph_limit=graph_limit))
    list_url = _path('/radar', {**stable, **graph_options, 'view': 'list'})
    if options['center']:
        list_url += '#event-' + quote(options['center'], safe='')
    return dict(mode='global', lens='all', selected=None, graph_page='/radar', graph_params=graph_params,
                graph_options=graph_options, graph_url=_path('/radar', graph_values), list_url=list_url,
                global_sample_active=global_sample_active, global_sample_url=global_sample_url,
                graph_event_urls={key: _path('/radar', {**graph_values, 'center': key}) for key in keys},
                clear_center_url=_path('/radar', {**graph_values, 'center': ''}),
                endpoint=_path('/api/graphs', {'view': 'global', **api}),
                query_endpoint=_path('/api/graphs/query', api),
                node_limits=sorted({100, DEFAULT_LIMIT, 480, 800, 2000, MAX_LIMIT, graph_limit}))


def graph_page_data():
    # The graph endpoint fetches its own bounded seeds. A second page of event
    # cards or full-table facet counts would add cost without changing the map.
    return dict(total=None, historical=False, items=[], metrics={}, sources_by_event={}, has_more=False,
                radar_stats=dict(total=None, analyzed=None, source_count=None),
                channels=[dict(id=k, label=v, count=None) for k, v in projection.CHANNELS.items()],
                providers=[dict(id=k, label=v, count=None) for k, v in projection.PROVIDERS.items()])


def _search(app, engine, radar, options, limit, plan=None):
    filters = {k: v for k, v in radar.items() if k != 'view'}
    filters.update({k: options[k] for k in ('entity', 'start', 'end') if options[k]})
    relation = options['relation']
    if plan:
        labels = dict(q='关键词', entity='人物或机构', country='国家', channel='频道', period='时间',
                      start='起始日期', end='结束日期', provider='采集来源', relation='关系类型')
        current = dict(filters, relation=relation)
        for key, value in plan.items():
            existing = current.get(key)
            if key not in labels:
                raise HTTPException(422, '查询解释包含不支持的条件')
            if existing not in (None, '', 'all', 'auto') and str(existing).casefold() != str(value).casefold():
                # Explicit dates supplied by NL may refine a selected rolling
                # window. Keep that window as an additional constraint.
                if key == 'period' and value == 'all' and ('start' in plan or 'end' in plan):
                    continue
                raise HTTPException(422, '问句与当前' + labels[key] + '筛选冲突，请调整筛选后重试')
            if key == 'relation':
                relation = value
            else:
                filters[key] = value
    from ..desk.graph_explorer import explore
    return task_call(explore, engine, app.state.desk.graph, view='global', limit=limit, filters=filters,
                     scope=options['scope'], seed=options['center'], relation=relation)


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
                node_limits=sorted({100, DEFAULT_LIMIT, 480, FOCUS_MAX_LIMIT, limit}))


def register(app, engine, render):
    from ..desk.graph_explorer import focuses
    from ..desk import focus_event_runtime

    @app.get('/graphs', response_class=HTMLResponse, include_in_schema=False)
    def page(request: Request, focus: str = Query('', max_length=100),
             limit: int = Query(DEFAULT_LIMIT, ge=20, le=MAX_LIMIT),
             investigation: str = Query('', max_length=35), scope=Depends(_graph_scope)):
        view, lens, days, until = scope
        if view == 'focus':
            if limit > FOCUS_MAX_LIMIT:
                raise HTTPException(422, '焦点图最多展示 800 个节点')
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
        accepted = ('q', 'country', 'topic', 'mode', 'band', 'period', 'channel', 'provider',
                    'scope', 'center', 'relation', 'entity', 'start', 'end')
        params = dict(source='local', view='graph', scope='global', period='all', graph_limit=limit)
        params.update({k: request.query_params[k] for k in accepted if k in request.query_params})
        return RedirectResponse(_path('/radar', params), status_code=302)

    @app.get('/api/graphs')
    def data(request: Request, focus: str = Query('', max_length=100),
             limit: int = Query(DEFAULT_LIMIT, ge=20, le=MAX_LIMIT), scope=Depends(_graph_scope),
             radar=Depends(_radar_filters), options=Depends(_options)):
        view, lens, days, until = scope
        if view == 'focus' and not focus:
            raise HTTPException(422, '请为焦点图提供焦点编号')
        if view == 'global' and focus:
            raise HTTPException(422, '焦点编号只用于焦点图')
        if view == 'focus':
            if limit > FOCUS_MAX_LIMIT:
                raise HTTPException(422, '焦点图最多展示 800 个节点')
            with Session(engine) as session:
                return task_call(focus_event_runtime.read, session, focus, lens=lens, limit=limit)
        if 'scope' not in request.query_params:
            # Older API clients requested the unfiltered activity graph.
            options = {**options, 'scope': 'global'}
            if 'period' not in request.query_params:
                radar = {**radar, 'period': 'all'}
        return _search(app, engine, radar, options, limit)

    @app.post('/api/graphs/query', dependencies=[Depends(same_origin)])
    def natural_language(body: GraphQuestion, view: Literal['global'] = 'global',
                         focus: str = Query('', max_length=100), limit: int = Query(DEFAULT_LIMIT, ge=20, le=MAX_LIMIT),
                         options=Depends(_options), radar=Depends(_radar_filters)):
        from ..desk.graph_language import interpret
        if focus:
            raise HTTPException(422, '事件关系图查询不接受焦点编号')
        interpretation = task_call(interpret, body.question.strip())
        graph = _search(app, engine, radar, options, limit, interpretation['plan'])
        graph['query'].update(interpretation, question=body.question.strip())
        return graph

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


from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlencode
from fastapi import Request, Query, Depends, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import Session, select
from ..desk import person_focus, service as desk
from ..desk.models import Watch, WatchEvent, DeskDirty, RadarEntry, GraphPending, WatchReview, EventPlace
from ..desk.rules import Scope, PRESETS, match
from ..search.service import event_query
from ..storage.models import Event, EventMoment
from ..storage.articles import lock_news
from ..research.models import ResearchRun, ResearchCase, ResearchQuestion, ResearchReport
from ..research.lifecycle import visible as research_visible
from .research import same_origin
from .tasks import task_call
from .graph_explorer import _options as graph_options, graph_page_data, organized_context
from ..desk.graph_explorer import DEFAULT_LIMIT as GRAPH_DEFAULT, MAX_LIMIT as GRAPH_MAX
from ..storage.queries import all_rows
import re


def safe_back(raw):
    if not raw or '\\' in raw or any(ord(c)<32 for c in raw):return '/radar'
    try: u=urlsplit(raw)
    except ValueError:return '/radar'
    if u.scheme or u.netloc or not re.fullmatch(r'/(radar(?:/world(?:/stories/ws_[0-9a-f]{32}|/semantic|/brief)?|/georisk|/hotspots(?:/risk)?|/causes)?|focus(?:/w_[0-9a-f]{32})?|graphs)',u.path):return '/radar'
    return u.path+('?' + u.query if u.query else '')


class PlaceInput(BaseModel):
    role:str
    iso:str=Field(max_length=2)
    article:str=Field(max_length=160)
    revision:int=Field(ge=1)
    quote:str=Field(min_length=1,max_length=1500)

class Edit(Scope):
    version:int=Field(ge=1)

class Check(BaseModel):
    event:str=Field(default='',max_length=160)
    action:str='check'
    cutoff:str=Field(default='',max_length=10)

class Link(BaseModel):
    event:str=Field(min_length=1,max_length=160)
    action:str
class Create(Scope):
    seed:str=Field(default='',max_length=160)

class RemoveFocus(BaseModel):
    version:int=Field(ge=1)


def register_desk(app,engine,render):
    static = Path(__file__).with_name('static')
    focus_script_version = sha256((static / 'focus.js').read_bytes()).hexdigest()[:16]
    focus_style_version = sha256((static / 'focus.css').read_bytes()).hexdigest()[:16]
    def db():
        with Session(engine,expire_on_commit=False) as s:yield s
    from .extraction import register as register_extraction
    from ..extraction import outline
    from ..extraction.service import focus_timeline
    from ..extraction.schema import LABELS
    from ..extraction.models import FocusPoint
    register_extraction(app,db)
    from .focus_init import register as register_focus_init
    register_focus_init(app,engine)
    from .focus_updates import register as register_focus_updates
    register_focus_updates(app, db, render)
    from . import focus_standing
    focus_standing.register(app, db, render)
    from . import focus_reading
    focus_reading.register(app, db)
    from .gdelt_events import register as register_gdelt_events
    register_gdelt_events(app,engine,render)
    def remember(response,view):
        response.set_cookie('n2d_desk',view,max_age=31536000,httponly=True,samesite='lax')
        return response
    def context(request,s):
        mirror=app.state.desk.graph
        from ..knowledge.service import status
        return dict(back=request.url.path+('?' + request.url.query if request.url.query else ''),
            indexing=s.exec(select(func.count()).select_from(DeskDirty)).one(),
            graph_enabled=bool(mirror.url),graph_error=mirror.last_error,knowledge=status(s,mirror))

    def focus_people(s, watch, *, person, days, until):
        from ..desk.people_view import page
        return task_call(page, s, watch, person=person, days=days, until=until)

    @app.get('/api/focus/{key}/people')
    def people(key: str, person: str = Query('', max_length=160), days: int = Query(30, ge=1, le=365),
               until: str = Query('', max_length=10), s=Depends(db)):
        return JSONResponse(focus_people(s, key, person=person, days=days, until=until),
                            headers={'Cache-Control': 'private, no-cache'})

    @app.post('/api/focus/{key}/people/extraction', status_code=202, dependencies=[Depends(same_origin)])
    def fill_people_extraction(key: str, days: int = Query(30, ge=1, le=365),
                               until: str = Query('', max_length=10), s=Depends(db)):
        from ..desk.people_repair import request_missing
        return task_call(request_missing, s, key, days=days, until=until)

    @app.get('/')
    def home(request:Request):
        return RedirectResponse('/focus' if request.cookies.get('n2d_desk')=='focus' else '/radar',302)
    @app.get('/events',include_in_schema=False)
    def old_list(request:Request):
        return RedirectResponse('/radar'+('?' + request.url.query if request.url.query else ''),307)

    @app.get('/api/radar/daily')
    def daily_issue(day: str | None = None, summary: bool = False, s=Depends(db)):
        from .daily_radar import issue_data
        return issue_data(s, day, summary=summary)

    @app.post('/api/radar/daily', status_code=202, dependencies=[Depends(same_origin)])
    def request_daily_issue(day: str = Query(..., max_length=10)):
        from ..digest.service import request_issue
        from .daily_radar import resolve_day
        selected_day, _ = resolve_day(day)
        try:
            return task_call(request_issue, engine, selected_day)
        except RuntimeError as exc:
            raise HTTPException(503, '日报后台任务已停用。启用后可生成或更新日报。') from exc

    @app.get('/radar')
    def radar(request:Request,q:str='',country:str='',topic:str='',mode:str='contains',band:str='',
              period:str='auto',channel:str='all',provider:str='all',view:str='list',
              group_by:str='none',sort_by:str='recommended',source:str='',day:str | None=None,cameo:str='',min_sources:int=Query(0,ge=0,le=1000),watch:str='',preset:str='',order:str='recent',
              event:str=Query('',pattern=r'^\d{0,30}$'),
              attention_topic:str=Query('',max_length=128),
              limit:int=Query(30,ge=1,le=500),offset:int=Query(0,ge=0),
              graph_limit:int=Query(GRAPH_DEFAULT,ge=20,le=GRAPH_MAX),options=Depends(graph_options),s=Depends(db)):
        if not source:
            # Existing source-less search, filter and network bookmarks target the local radar.
            source = 'daily' if set(request.query_params).issubset({'day', 'source', 'group_by', 'sort_by'}) else 'local'
        if source == 'daily':
            from .daily_radar import page_context
            return remember(render('daily_radar.html', active='radar', **page_context(s, day, group_by, sort_by)), 'radar')
        if source=='attention':
            from .attention import page_context
            result=page_context(s,q=q,period='72h' if period=='auto' else period,
                order='attention' if order=='recent' and 'order' not in request.query_params else order,
                watch=watch,offset=offset,limit=min(limit,100),attention_topic=attention_topic)
            return remember(render('attention_radar.html',active='radar',**result),'radar')
        if source=='gdelt':
            from .gdelt_events import page_context
            result=page_context(s,q=q,country=country,cameo=cameo,period='72h' if period=='auto' else period,
                min_sources=min_sources,watch=watch,preset=preset,order=order,offset=offset,limit=min(limit,100))
            result['open_event']=event
            return remember(render('gdelt_events.html',active='radar',**result),'radar')
        if source!='local':raise HTTPException(422,'事件来源视图无效')
        from ..knowledge import radar as projection
        if view in ('network', 'countries'):
            # Preserve source/date filters and pagination from older bookmarks.
            redirect = {**request.query_params, 'view': 'graph', 'source': 'local'}
            return RedirectResponse('/radar?' + urlencode(redirect), status_code=302)
        params=task_call(projection.checked,q=q,country=country,topic=topic,mode=mode,band=band,
            period=period,channel=channel,provider=provider,view=('list' if view == 'graph' else view))
        facet_url='/api/radar/facets?'+urlencode({k:v for k,v in params.items() if k != 'view'})
        if view == 'graph':
            data, areas, members = graph_page_data(), {}, {}
        else:
            data=task_call(projection.preview,s,params,offset,limit)
            from ..desk.places import countries
            labels=countries();areas={}
            keys = [e.key for e in data['items']]
            for mark in s.exec(select(EventPlace).where(EventPlace.event.in_(keys))):
                label=('行动地' if mark.role=='action' else '影响')+' · '+labels.get(mark.iso,mark.iso)
                areas.setdefault(mark.event,set()).add(label)
            members=desk.memberships_many(s,keys)
        params.update(source='local', view=view, limit=limit)
        graph=organized_context(params, options, graph_limit, offset, [e.key for e in data['items']])
        return remember(render('desk_radar.html',active='radar',offset=offset,limit=limit,
            params=params,areas=areas,querystr=urlencode(params),facet_url=facet_url, members=members,
            **graph,**data,**(context(request,s) if view == 'list' else {})),'radar')

    @app.get('/focus')
    @app.get('/focus/{key}')
    def focus(request:Request,key:str='',seed:str='',order:str='recent',branch:str='',offset:int=Query(0,ge=0),
              unread:bool=False,resume:str=Query('',max_length=256),
              lead_offset:int=Query(0,ge=0,le=100000),video_day:str=Query('',max_length=10),
              video_key:str=Query('',max_length=160),policy:str=Query('',pattern=r'^(?:[a-f0-9]{40})?$'),
              policy_day:str=Query('',max_length=10),hotspot:str=Query('',max_length=128),risk:str=Query('',max_length=76),
              day:str=Query('',max_length=10),
              date_basis:Literal['observed','occurred']='observed',
              view:Literal['events','leads','archive','people','graph','person','standing']='events',
              period:Literal['day','week']='week', anchor:str=Query('',max_length=10),
              story:int=Query(0,ge=0,le=8),
              dimension:Literal['time','people','stories']='time',
              group:str=Query('',max_length=160),
              lens:Literal['all','people']='all', days:int=Query(30), until:str=Query('',max_length=10),
              limit:int=Query(240,ge=20,le=800), investigation:str=Query('',max_length=35),
              person:str=Query('',max_length=160),people_days:int=Query(30,ge=1,le=365),
              people_until:str=Query('',max_length=10),s=Depends(db)):
        from ..desk.focus_lifecycle import visible_watch, trash_items
        from ..desk.focus_leads import recent
        from ..desk.focus_read import checked_dates
        if day:
            task_call(checked_dates,day,day,date_basis)
        if lead_offset and 'view' not in request.query_params:
            view='leads'
        seed_text, seed_name, seed_terms = '', '', []
        if policy:
            if key or seed or risk or hotspot or video_day or video_key:
                raise HTTPException(422, '政策事项只能用于新建焦点')
            from ..geoeconomics.service import matter_history
            from ..geoeconomics.registry import BY_KEY
            from .semantic_map import _day
            from ..digest.calendar import BEIJING
            from datetime import datetime as policy_clock
            today = policy_clock.now(BEIJING).date()
            records = matter_history(s, policy, _day(policy_day or str(today), today))
            if not records:
                raise HTTPException(404,'政策事项不存在')
            action, doc = records[0]
            seed_name = action.issue[:80]
            seed_text = f'跟踪「{action.issue}」的正式决定、执行和有关贸易伙伴的回应。起始证据：{doc.url}'
            seed_terms = [BY_KEY[action.agency].name]
        if risk:
            if key or seed or hotspot or video_day or video_key:
                raise HTTPException(422, '风险线索只能用于新建焦点')
            from .georisk import focus_seed
            seed_name, seed_text = focus_seed(s, risk)
        if hotspot:
            if key or seed or video_day or video_key:
                raise HTTPException(422, '热点只能用于新建焦点')
            topic = app.state.hotspot_board.get(s, hotspot)
            if topic is None:
                raise HTTPException(404, '这个热点已更新，请从热点页重新打开')
            seed_name = topic['title'][:80]
            seed_terms = list(dict.fromkeys(term.strip() for term in topic.get('focus_terms', ())
                                             if isinstance(term, str) and 2 <= len(term.strip()) <= 160))[:12]
            seed_text = topic.get('focus_description') or f'持续跟踪「{seed_name}」的后续进展，记录重要行动和来源。'
            event_keys = [event[6:] for item in topic['sources']
                          if (event := item.get('event_key', '')).startswith('local:')]
            if event_keys:
                indexed = set(s.exec(select(Event.event_key).where(Event.event_key.in_(event_keys))))
                seed = next((event for event in event_keys if event in indexed), '')
        if video_day or video_key:
            if key or seed or not (video_day and video_key):
                raise HTTPException(422, '视频候选只能用于新建焦点')
            from .daily_radar import resolve_day
            from ..digest.video_service import read_issue
            edition_day, _ = resolve_day(video_day)
            card = next((item for item in read_issue(s, edition_day)['items'] if item['key'] == video_key), None)
            if card is None:
                raise HTTPException(404, '该期视频候选中没有这条材料')
            seed_text = f'持续跟踪「{card["title"]}」的后续进展，记录当事人的行动、具体变化和生活影响。'
        watches=s.exec(select(Watch).where(visible_watch()).order_by(Watch.created,Watch.key)).all()
        w=task_call(desk.get_watch,s,key) if key else None
        person_summary = None
        profile = None
        if w and view == 'person':
            if w.kind != '人物':
                raise HTTPException(404, '人物进展用于人物焦点')
            profile = person_focus.load_profile(s, key)
            person_summary = task_call(person_focus.timeline, s, key, anchor, period, date_basis, story, profile,
                dimension=dimension, watch=w)
        events=bool(w and view=='events')
        archive=bool(w and view=='archive')
        graph = {}
        if w and view == 'graph':
            from .graph_explorer import _graph_scope, focus_context
            _graph_scope('focus', lens, days, until)
            graph = focus_context(w, lens=lens, days=days, until=until, limit=limit, investigation=investigation)

        people_data=focus_people(s,w,person=person,days=people_days,until=people_until) if w and view=='people' else None
        leads,more_leads=recent(s,w,offset=lead_offset) if w and view=='leads' else ([],False)
        lead_events = {}
        admissions = {}
        if leads:
            from ..desk.focus_admission import source_event_key
            from ..desk.models import DeskMeta
            from ..events.workbench import canonical_event
            from ..desk.focus_models import FocusLeadAdmission
            admissions = {row.lead: row for row in s.exec(select(FocusLeadAdmission).where(
                FocusLeadAdmission.lead.in_([lead.key for lead in leads])))}
            lead_events = {key: canonical_event(s, row.event) for key, row in admissions.items()
                           if row.state == 'admitted' and row.event}
            for lead in leads:
                if lead.key in lead_events or lead.decision != 'core' or not lead.candidate.startswith('gdelt:'):
                    continue
                receipt = s.get(DeskMeta, 'focus_source/' + source_event_key(lead.candidate))
                if receipt:
                    lead_events[lead.key] = canonical_event(s, receipt.value)

        token = focus_reading.browser_token(request)
        new_token = focus_reading.fresh_token() if events and not token else ''
        reading = (focus_reading.reading_page(s, key, focus_reading.reader_key(token or new_token),
            offset=offset, order=order, branch=branch, day=day, date_basis=date_basis, unread=unread, resume=resume)
            if events else dict(total=0, items=[], read=set(), offset=offset, anchor='', missing=False))
        total, items, offset = reading['total'], reading['items'], reading['offset']
        reviews=s.exec(select(WatchReview,ResearchCase,ResearchRun).outerjoin(ResearchCase,ResearchCase.case_id==WatchReview.case_key)
              .outerjoin(ResearchRun,ResearchRun.run_id==ResearchCase.active_run_id).where(WatchReview.watch==key, research_visible(WatchReview.case_key))
              .order_by(WatchReview.created.desc()).limit(30)).all() if archive else []
        material = select(WatchEvent.event).where(WatchEvent.watch==key,WatchEvent.choice!='exclude',desk.current_membership())
        branches = s.exec(select(WatchEvent.branch).where(WatchEvent.watch==key,WatchEvent.choice!='exclude',desk.current_membership())
            .distinct().order_by(WatchEvent.branch)).all() if events else []
        tags = dict(s.exec(select(WatchEvent.event, WatchEvent.branch).where(WatchEvent.watch==key,
            WatchEvent.event.in_([card.key for card,_ in items]))).all()) if items else {}
        moments=s.exec(select(EventMoment).where(EventMoment.event_key.in_(material),
            EventMoment.deleted==False,EventMoment.time_kind=='occurred',EventMoment.date_start!='')
            .order_by(EventMoment.date_start.desc(),EventMoment.moment_key).limit(100)).all() if archive else []
        excluded=s.exec(select(RadarEntry).join(WatchEvent,WatchEvent.event==RadarEntry.key)
            .where(WatchEvent.watch==key,WatchEvent.choice=='exclude')
            .order_by(RadarEntry.seen.desc()).limit(100)).all() if archive else []
        cases=select(WatchReview.case_key).where(WatchReview.watch==key, research_visible(WatchReview.case_key))
        questions=s.exec(select(ResearchQuestion).where(ResearchQuestion.case_id.in_(cases))
            .order_by(ResearchQuestion.updated_at.desc()).limit(30)).all() if archive else []
        summaries=s.exec(select(ResearchReport).where(ResearchReport.case_id.in_(cases))
            .order_by(ResearchReport.created_at.desc()).limit(12)).all() if archive else []
        seed_event=s.exec(select(Event).where(Event.event_key==seed)).first() if seed else None
        from ..knowledge.models import FocusChange,FocusVisit,PointMaterial
        from ..workbench.service import related
        visit=s.get(FocusVisit,key) if events else None
        changes=s.exec(select(FocusChange).where(FocusChange.watch==key,FocusChange.created>(visit.seen if visit else ''))
            .order_by(FocusChange.created.desc()).limit(5)).all() if events and not day else []
        point_material={}
        if archive:
            material_rows=all_rows(s,select(PointMaterial.point,RadarEntry.key,RadarEntry.title,PointMaterial.reason)
                .select_from(PointMaterial).join(FocusPoint,FocusPoint.key==PointMaterial.point)
                .join(RadarEntry,RadarEntry.key==PointMaterial.event)
                .join(WatchEvent,(WatchEvent.event==RadarEntry.key)&(WatchEvent.watch==key))
                .where(FocusPoint.watch==key,WatchEvent.choice!='exclude',desk.current_membership())
                .order_by(PointMaterial.point,RadarEntry.key),name='desk.focus_point_materials')
            for point,event,title,reason in material_rows:
                point_material.setdefault(point,[]).append(dict(key=event,title=title,reason=reason))
        if seed and not seed_event:raise HTTPException(404,'事件不存在')
        from ..desk.focus_jobs import definition as focus_definition, status as focus_status
        from ..trade_review.service import matters_for_focus
        paging=urlencode(dict(view=view,order=order,branch=branch,day=day,date_basis=date_basis,unread=int(unread)))
        response = render('desk_focus.html',active='focus',w=w,data=w.model_dump() if w else {},watches=watches,
            trashed=trash_items(s),trash_open=request.query_params.get('trash')=='1',
            intent_definition=focus_definition(s,key) if w else None,
            tracking=focus_status(s,key) if w else {},
            standing=focus_standing.page_context(s, key) if w and view == 'standing' else {},
            trade_matters=matters_for_focus(s,key,limit=6) if w else [],
            total=total,items=items,offset=offset,reading=reading,unread=unread,reviews=reviews,presets=PRESETS,seed=seed,
            leads=leads,lead_offset=lead_offset,more_leads=more_leads,lead_events=lead_events,admissions=admissions,
            changes=changes,point_material=point_material,content_tasks=related(s,watch=key) if archive else [],
            person_summary=person_summary, person_profile=profile, person_period=period, person_story=story, person_dimension=dimension, person_group=group,
            person_template=person_focus.us_template().model_dump_json(indent=2) if person_summary else '',
            order=order,branch=branch,branches=branches,tags=tags,questions=questions,summaries=summaries,
            candidate_dates=focus_timeline(s,key) if archive else [],action_labels=LABELS,points=outline.points(s,key) if archive else [],point_history=outline.history(s,key) if archive else [],
            timeline=moments,excluded=excluded,paging=paging,focus_view=view,day=day,date_basis=date_basis,people=people_data,
            seed_title=seed_event.event_title if seed_event else '',seed_text=seed_text,
            seed_name=seed_name,seed_terms=seed_terms,
            draft_scope=f'policy/{policy}' if policy else f'hotspot/{hotspot}' if hotspot else f'risk/{risk}' if risk else f'{video_day}/{video_key}' if video_key else seed,
            focus_script_version=focus_script_version,focus_style_version=focus_style_version,**graph,**context(request,s))
        response.headers['Cache-Control'] = 'private, no-cache'
        if new_token:
            response.set_cookie(focus_reading.COOKIE, new_token, httponly=True, samesite='lax',
                                secure=request.url.scheme == 'https', max_age=365 * 24 * 3600)
        return remember(response,'focus')

    @app.get('/focus/{key}/survey')
    def survey_page(key:str,day:str='',s=Depends(db)):
        from ..extraction import survey
        watch=task_call(desk.get_watch,s,key)
        plan=survey.build(s,watch,task_call(survey.cutoff_date,day))
        return render('focus_survey.html',active='focus',w=watch,plan=plan,day=day)

    @app.put('/api/focus/{key}/person-profile', dependencies=[Depends(same_origin)])
    def save_person_profile(key: str, profile: person_focus.Profile, version: int = Query(ge=1), s=Depends(db)):
        return task_call(person_focus.save_profile, s, key, version, profile)

    @app.post('/api/focus',status_code=201,dependencies=[Depends(same_origin)])
    def create(p:Create,s=Depends(db)):
        return task_call(desk.save_watch,s,Scope(**p.model_dump()),seed=p.seed)
    @app.put('/api/focus/{key}',dependencies=[Depends(same_origin)])
    def edit(key:str,p:Edit,s=Depends(db)):
        return task_call(desk.save_watch,s,Scope(**p.model_dump()),key,p.version)
    @app.get('/api/focus/trash')
    def trash(s=Depends(db)):
        from ..desk.focus_lifecycle import trash_items
        return dict(items=trash_items(s))
    @app.delete('/api/focus/{key}',dependencies=[Depends(same_origin)])
    def remove_focus(key:str,p:RemoveFocus,s=Depends(db)):
        from ..desk.focus_lifecycle import remove
        return task_call(remove,s,key,p.version)
    @app.post('/api/focus/{key}/restore',dependencies=[Depends(same_origin)])
    def restore_focus(key:str,p:RemoveFocus,s=Depends(db)):
        from ..desk.focus_lifecycle import restore
        return task_call(restore,s,key,p.version)
    @app.post('/api/focus/preview',dependencies=[Depends(same_origin)])
    def preview(p:Scope,s=Depends(db)):
        stmt=select(RadarEntry).order_by(RadarEntry.seen.desc(),RadarEntry.key).limit(250)
        checked=s.exec(stmt).all()
        matches=[{'key':c.key,'title':c.title,'reason':why} for c in checked if (why:=match(p,c))]
        included={row['key'] for row in matches}
        misses=[c.title for c in checked if c.key not in included][:3]
        return dict(checked=len(checked),matched=len(matches),examples=matches[:6],excluded=misses)
    @app.post('/api/focus/{key}/links',dependencies=[Depends(same_origin)])
    def add(key:str,p:Link,s=Depends(db)):
        task_call(desk.link_event,s,key,p.event,p.action)
        return {'ok':True}
    @app.post('/api/focus/{key}/reviews',dependencies=[Depends(same_origin)])
    def check(key:str,p:Check,s=Depends(db)):
        lock_news(s,'watch:'+key)
        w=task_call(desk.get_watch,s,key)
        member=s.get(WatchEvent,(key,p.event))
        if p.event and (not member or member.choice=='exclude'):raise HTTPException(409,'请先将事件加入焦点')
        now = datetime.now(timezone.utc)
        day = p.cutoff or now.date().isoformat()
        try:
            end = datetime.strptime(day, '%Y-%m-%d').replace(hour=23,minute=59,second=59,tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(422, '截止日期格式无效')
        if end.date() > now.date() or (p.event and p.cutoff):
            raise HTTPException(422, '截止日期不能晚于今天')
        cutoff = min(now,end).isoformat(timespec='seconds').replace('+00:00','Z')
        row=desk.make_review(s,w,p.event,('manual-' if p.event else 'summary-')+day,cutoff=cutoff)
        if row.status=='blocked':row.status='pending';s.add(row)
        s.commit()
        return dict(key=row.key,status=row.status)
    @app.post('/api/focus/{key}/reviews/{ticket}/retry',dependencies=[Depends(same_origin)])
    def retry(key:str,ticket:str,s=Depends(db)):
        lock_news(s,'watch:'+key,'watch-review:'+ticket)
        task_call(desk.get_watch,s,key)
        row=s.get(WatchReview,ticket)
        if not row or row.watch!=key:raise HTTPException(404,'补查不存在')
        if row.status=='blocked':
            row.status='pending';row.message='';s.add(row);s.commit()
        return {'status':row.status}
    @app.get('/api/desk/map-shapes')
    def shapes():
        from fastapi.responses import FileResponse
        from pathlib import Path
        return FileResponse(Path(__file__).parent/'data/desk-map.json',media_type='application/json')
    @app.post('/api/desk/events/{key}/places',dependencies=[Depends(same_origin)])
    def place(key:str,p:PlaceInput,s=Depends(db)):
        from ..desk.places import add
        return task_call(add,s,key,**p.model_dump())
    @app.delete('/api/desk/events/{key}/places/{place_id}',dependencies=[Depends(same_origin)])
    def remove_place(key:str,place_id:str,s=Depends(db)):
        from ..desk.models import EventPlace
        lock_news(s,'event:'+key)
        row=s.get(EventPlace,place_id)
        if not row or row.event!=key:raise HTTPException(404,'标注不存在')
        s.delete(row);s.commit();return {'ok':True}
    @app.get('/api/desk/events/{key}/neighbors')
    def neighbors(key:str,s=Depends(db)):
        mirror=app.state.desk.graph
        if not mirror.url:return {'state':'未配置 FalkorDB','items':[]}
        try:matched=mirror.neighbors(key)
        except Exception:return {'state':'图未就绪或不可达','items':[]}
        result=[]
        for target,entity in matched:
            entry=s.get(RadarEntry,target)
            if entry:result.append({'key':target,'title':entry.title,'entity':entity})
        return {'state':'同实体线索，事件关系待核','items':result}
    @app.get('/api/desk/status')
    def status(request:Request,s=Depends(db)):
        return dict(**context(request,s),graph_pending=s.exec(select(func.count()).select_from(GraphPending)
             .where(GraphPending.written!=GraphPending.token)).one())
    @app.post('/api/desk/rebuild-graphs',dependencies=[Depends(same_origin)])
    def rebuild(s=Depends(db)):
        if not app.state.desk.graph.url:raise HTTPException(409,'尚未配置 FalkorDB')
        lock_news(s,'graph-queue-rebuild')
        from ..desk.graph_focus import force_rebuild
        force_rebuild(s,app.state.desk.graph)
        for row in s.exec(select(GraphPending)):
            desk.enqueue_graph(s,row.key)
        s.commit()
        return {'ok':True}

    @app.post('/api/desk/graph-maintenance/retry',dependencies=[Depends(same_origin)])
    def retry_graph_maintenance():
        mirror=app.state.desk.graph
        if not mirror.url:raise HTTPException(409,'尚未配置 FalkorDB')
        from ..desk.graph_indexes import reset
        from ..desk.graph_gc import retry
        reset(mirror)
        mirror._queue_index_checked=False
        mirror.bootstrapped=False
        mirror._maintenance_error=''
        retry(engine,mirror)
        # This only schedules work. No graph query, index build, node deletion
        # or full projection rebuild occurs in the HTTP request.
        return {'queued':True}

    @app.post('/api/desk/graph-maintenance/pause',dependencies=[Depends(same_origin)])
    def pause_graph_maintenance():
        mirror=app.state.desk.graph
        if not mirror.url:raise HTTPException(409,'尚未配置 FalkorDB')
        from ..desk.graph_gc import set_paused
        # Only the maintenance control changes. The current bounded batch may
        # finish its checkpoint; event/topic projection keeps running.
        return set_paused(engine,mirror,True)

    @app.post('/api/desk/graph-maintenance/resume',dependencies=[Depends(same_origin)])
    def resume_graph_maintenance():
        mirror=app.state.desk.graph
        if not mirror.url:raise HTTPException(409,'尚未配置 FalkorDB')
        from ..desk.graph_gc import enabled, set_paused
        if not enabled(mirror):raise HTTPException(409,'自动清理已在服务配置中关闭，请先启用该配置')
        # Resuming preserves the scan cursor and cycle, rather than pretending
        # that a pending/partially completed scan has finished.
        return set_paused(engine,mirror,False)

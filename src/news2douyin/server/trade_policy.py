"""One journal for official notices and screened-party snapshot changes."""

from datetime import date, datetime, time, timedelta, timezone
import json
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import Depends, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func, or_
from sqlmodel import Session, select

from ..policy_sources import service, signals
from ..policy_sources.models import PolicySignal, PolicySnapshot, PolicySourceJob
from ..policy_sources.registry import MONITORS
from ..storage.articles import lock_news
from .research import same_origin
from .product_pages import trade_view_public_url
from .tariff_watch import counts as tariff_counts

PAGE = '/radar/trade-policy'
API = '/api/v1/trade-policy'
ZONE = ZoneInfo('Asia/Shanghai')
SIZE = 30


def filters(
    source: str = '',
    action: str = '',
    topic: str = '',
    q: str = Query('', max_length=100),
    start: str = '',
    end: str = '',
    changes: bool = False,
    page: int = Query(1, ge=1, le=10000),
):
    for key, choices in ((source, MONITORS), (action, signals.ACTIONS), (topic, signals.TOPICS)):
        if key and key not in choices:
            raise HTTPException(422, '未知的筛选项')
    try:
        start = date.fromisoformat(start) if start else None
        end = date.fromisoformat(end) if end else None
    except ValueError:
        raise HTTPException(422, '请检查起止日期') from None
    if start and end and start > end or any(d and not 1900 <= d.year <= 9998 for d in (start, end)):
        raise HTTPException(422, '请检查起止日期')
    if '\x00' in q:
        raise HTTPException(422, '检索词无效')
    return dict(
        source=source,
        action=action,
        topic=topic,
        q=q.strip(),
        start=start,
        end=end,
        changes=changes,
        page=page,
    )


def _midnight(day):
    return datetime.combine(day, time.min, tzinfo=ZONE).astimezone(timezone.utc).isoformat()


def journal(session, params):
    T = PolicySignal
    where = [getattr(T, k) == params[k] for k in ('source', 'topic', 'action') if params[k]]
    if params['changes']:
        where.append(T.action != 'initial')
    if params['start']:
        where.append(T.observed_at >= _midnight(params['start']))
    if params['end']:
        where.append(T.observed_at < _midnight(params['end'] + timedelta(days=1)))
    if params['q']:
        where.append(
            or_(
                *(
                    func.lower(col).contains(params['q'].lower(), autoescape=True)
                    for col in (T.title, T.list_name, T.record_id, T.details)
                )
            )
        )
    count = session.exec(select(func.count()).select_from(T).where(*where)).one()
    rows = session.exec(
        select(T)
        .where(*where)
        .order_by(T.observed_at.desc(), T.key)
        .offset((params['page'] - 1) * SIZE)
        .limit(SIZE)
    ).all()
    items = []
    for row in rows:
        item = row.model_dump()
        item['details'] = json.loads(item['details'])
        item['issuer'] = MONITORS[row.source].label
        item['action_label'] = signals.ACTIONS[row.action]
        item['topic_label'] = signals.TOPICS[row.topic]
        prefix = PAGE + '/snapshots/' if row.source == 'csl' else '/workbench/policy-evidence/versions/'
        item['evidence'] = prefix + row.current_ref
        item['previous'] = prefix + row.previous_ref if row.previous_ref else ''
        items.append(item)
    return dict(
        total=count,
        page=params['page'],
        page_size=SIZE,
        pages=max(1, (count + SIZE - 1) // SIZE),
        items=items,
    )


def overview(session):
    sources = service.source_status(session, include_csl=True)
    counts = session.exec(
        select(PolicySourceJob.source_key, PolicySourceJob.state, func.count())
        .where(PolicySourceJob.kind != 'index', PolicySourceJob.state != 'ready')
        .group_by(PolicySourceJob.source_key, PolicySourceJob.state)
    ).all()
    for item in sources:
        by_state = {state: n for name, state, n in counts if name == item['source_key']}
        item['pending'] = sum(by_state.get(key, 0) for key in ('queued', 'running', 'retry'))
        item['failed'] = by_state.get('failed', 0)
    snap = signals.latest(session)
    return dict(sources=sources, snapshot=snap.model_dump() if snap else None)


def register(app, engine, storage_root, render):
    @app.get(API + '/events', tags=['贸易政策'])
    def events(params=Depends(filters)):
        with Session(engine) as session:
            return journal(session, params)

    @app.get(API + '/status', tags=['贸易政策'])
    def status():
        with Session(engine) as session:
            return overview(session)

    @app.get(PAGE, include_in_schema=False)
    def dashboard(params=Depends(filters), queued: bool = False):
        with Session(engine) as session:
            data = journal(session, params)
            meta = overview(session)
            meta['tariff_unread'] = tariff_counts(session).get('new',0)

        def url(page):
            return (
                PAGE + '?' + urlencode({k: v for k, v in dict(params, page=page).items() if v}) + '#records'
            )

        return render(
            'trade_policy.html',
            active='radar',
            path=PAGE,
            query=params,
            actions=signals.ACTIONS,
            topics=signals.TOPICS,
            queued=queued,
            pager=url,
            trade_view_public_url=trade_view_public_url(),
            **meta,
            **data,
        )

    @app.post(PAGE + '/scan', include_in_schema=False)
    def scan(request: Request, source: str = Form(..., max_length=40)):
        same_origin(request)
        if source not in MONITORS and source != 'all':
            raise HTTPException(400, '未知政策来源')
        selected = MONITORS.values() if source == 'all' else [MONITORS[source]]
        with Session(engine) as session:
            lock_news(session, service.QUEUE_LOCK)
            now = service.now_utc()
            try:
                for target in selected:
                    service._queue(
                        session, target, 'index', target.checked(target.index_url), now, manual=True
                    )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            session.commit()
        app.state.policy_source_worker.wake()
        return RedirectResponse(PAGE + '?queued=1', 303)

    @app.get(PAGE + '/snapshots/{revision}', include_in_schema=False)
    def snapshot(revision: int):
        if not 0 < revision < 2**31:
            raise HTTPException(404, '清单版本不存在')
        with Session(engine) as session:
            row = session.get(PolicySnapshot, revision)
            if row is None:
                raise HTTPException(404, '清单版本不存在')
            item = row.model_dump()
        try:
            path, name = service.read_artifact(storage_root, dict(item, filename=f'CSL-v{revision}.csv'))
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from None
        return FileResponse(
            path,
            filename=name,
            media_type='application/octet-stream',
            headers={'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, no-store'},
        )

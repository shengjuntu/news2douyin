"""Operations views for the observation ledger, delivery receipts and subscriptions."""
from collections import defaultdict
from hashlib import sha256
import json
import os
import re
from typing import Literal
from urllib.parse import urlencode

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import literal, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from ..flow import service, strategies
from ..flow.models import FlowObservation
from ..intake import service as intake
from ..intake.feeds import FEEDS
from ..intake.models import FeedState
from ..policy_sources import service as policy
from ..storage.articles import lock_news
from ..storage.models import CollectJob, CollectProfile, ProfileState
from .research import same_origin
from .strategy_admin_ui import parse_params, register_strategies
from .strategy_auth import require_admin

SOURCE_PAGE = '/admin/sources'
SUBSCRIPTIONS = '/admin/subscriptions'
PAGE_SIZE = 25
SLUG = r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
LABELS = {'bis':'美国 BIS','tariff_cn':'财政部关税司','csl':'美国综合筛查清单',
          'policy-tariff_cn':'财政部关税司','policy-csl':'美国综合筛查清单','policy-bis':'美国 BIS',
          'mofcom': '商务部', 'gacc': '海关总署', 'gdelt': 'GDELT', 'gkg': 'GDELT GKG',
          'gdelt-live': 'GDELT 实时', 'gdelt-repair': 'GDELT 缺口回补', 'gdelt-history': 'GDELT 历史归档',
          'policy-mofcom': '商务部', 'policy-gacc': '海关总署', 'newsnow-projection': 'NewsNow 榜单投影',
          'gdelt-projection': 'GDELT 数据投影', 'newsnow': 'NewsNow', 'worldnewsapi': 'World News API', 'external_trade': '外贸研究', 'daily_finance': '每日财经候选'}
KINDS = {'screening_change':'清单变动', 'policy_notice': '公告版本', 'policy_attachment': '附件版本', 'article': '报道版本',
         'newsnow_item': '榜单变化', 'gdelt_batch': '归档批次', 'gdelt_article': 'GKG 报道',
         'external_observation': '外部观测'}
STATES = {'pending': '待处理', 'processing': '处理中', 'queued': '已入本地队列',
          'waiting_configuration': '等待配置', 'retry': '等待重试', 'skipped': '已略过',
          'accepted': 'RunDesk 已接收', 'delivered': '目的端已接收', 'failed': '投递失败'}


def _traffic_url(hours, source='', target='', offset=0, anchor='flow-records'):
    query = {'view': 'flow', 'hours': hours}
    if source:
        query['source'] = source
    if target:
        query['target'] = target
    if offset:
        query['offset'] = offset
    return '/admin?' + urlencode(query) + '#' + anchor


def traffic_context(engine, hours, source, target, offset):
    """The structure view issues no flow queries. Read failures leave /admin usable."""
    from ..scheduler.resources import resource_snapshot

    options = dict(hours=hours, source=source, target=target, flow_url=_traffic_url,
                   flow_states=STATES, flow_kinds=KINDS, flow_labels=LABELS)
    with Session(engine) as session:
        try:
            snapshot = service.snapshot(session, hours=hours, source=source, target=target,
                                        limit=PAGE_SIZE, offset=offset)
        except SQLAlchemyError:
            session.rollback()
            snapshot = None
        try:
            resources = resource_snapshot(session)
        except SQLAlchemyError:
            session.rollback()
            resources = None

    stats = defaultdict(dict)
    batch_rows = {}
    edges = defaultdict(dict)
    for row in (snapshot or {}).get('sources', []):
        stats[row['source']][row['kind']] = row['count']
        if row['kind'] == 'gdelt_batch':
            batch_rows[row['source']] = row.get('raw_rows')
    for row in (snapshot or {}).get('edges', []):
        edges[(row['source'], row['target'])][row['state']] = row['count']
    result = []
    for (provider, destination), states in edges.items():
        result.append(dict(source=provider, target=destination, states=states, count=sum(states.values())))
    provider_names = sorted(set(stats) | {edge['source'] for edge in result})
    targets = sorted({edge['target'] for edge in result})
    # Limit the diagram to occupied channels. The table below retains every measured edge.
    visible = provider_names[:12]
    height = 50 + 48 * max(len(visible), len(targets), 1)
    source_y = {name: 48 + i*48 for i, name in enumerate(visible)}
    target_y = {name: 28 + (i + 0.5)*(height-40)/len(targets) for i, name in enumerate(targets)}
    return dict(**options, snapshot=snapshot, resources=resources, sources=stats, batch_rows=batch_rows, edges=result,
                source_y=source_y, target_y=target_y, height=height, diagram_cut=len(provider_names)>len(visible),
                previous=_traffic_url(hours, source, target, offset-PAGE_SIZE) if offset >= PAGE_SIZE else '',
                following=_traffic_url(hours, source, target, offset+PAGE_SIZE)
                if snapshot and snapshot['has_more'] and offset+PAGE_SIZE <= 10000 else '')


def _source_inventory(session):
    jobs = session.exec(select(CollectProfile.name, CollectProfile.provider, ProfileState.enabled,
                               CollectJob.name, CollectJob.enabled, CollectJob.cron_expr, CollectJob.timezone)
                        .outerjoin(ProfileState, ProfileState.name == CollectProfile.name)
                        .outerjoin(CollectJob, (CollectJob.profile_name == CollectProfile.name)
                                   & (CollectJob.schedule_type != 'archived'))
                        .order_by(CollectProfile.provider, CollectProfile.name, CollectJob.name)).all()
    profiles = defaultdict(list)
    for name, provider, enabled, job_name, job_enabled, cron, zone in jobs:
        profiles[provider].append(dict(name=name, enabled=enabled is not False, job=job_name,
                                       cron=cron, zone=zone, scheduled=job_enabled and enabled is not False,
                                       url='/profiles?' + urlencode({'selected': name})))
    feeds = {row.key: row for row in session.exec(select(FeedState))}
    try:
        connectors = json.loads(os.getenv('NEWS2DOUYIN_OBSERVATION_TOKENS', '{}'))
    except ValueError:
        connectors = {}
    external = sorted('external.' + k for k,v in connectors.items()
                      if re.fullmatch(r'[a-z][a-z0-9_-]{0,47}', k) and isinstance(v,str) and v) if isinstance(connectors,dict) else []
    # Restrict lookups to registered sources. Every lookup uses the source/time index
    # and retrieves a title only; opening settings never scans raw payloads.
    keys = sorted(set(profiles) | {'worldnewsapi', 'newsnow', 'mofcom', 'gacc', 'gdelt', 'csl', 'bis', 'tariff_cn'} | set(external))[:128]
    recent = dict.fromkeys(keys)
    lookups = []
    for key in keys:
        latest = select(literal(key).label('source'), FlowObservation.title, FlowObservation.recorded_at,
                        FlowObservation.url).where(FlowObservation.source == key).order_by(
                            FlowObservation.recorded_at.desc(), FlowObservation.id.desc()).limit(1).subquery()
        lookups.append(select(latest))
    for key, title, recorded_at, url in session.execute(union_all(*lookups)):
        recent[key] = (title, recorded_at, url)
    return dict(profiles=profiles, recent=recent, external=external, providers=sorted(set(profiles) | {'worldnewsapi', 'newsnow'}),
                policies=policy.source_status(session, include_csl=True), live=intake.runtime_enabled(),
                enabled_feeds=sum(key in feeds and feeds[key].enabled for key in FEEDS))


def _blank(key=''):
    return dict(key=key, label='', target='external_trade', enabled=True, kinds=[], sources=[],
                publishers=[], subjects=[], terms=[], include_history=False, trade_only=False)


def _revision(rule):
    if not rule:
        return ''
    content = json.dumps(rule, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return sha256(content.encode('utf-8')).hexdigest()


def register(app, engine, render):
    register_strategies(app, engine, render)

    def settings(session, *, key='', edit=False, draft=None, revision=None, report=None, message='', error='',
                 status=200, params_text=None):
        rules = service.subscriptions(session)
        saved = next((r for r in rules if r['key'] == key), None)
        if key and saved is None and draft is None:
            raise HTTPException(404, '订阅不存在')
        selected = draft or saved or _blank()
        revision = _revision(saved) if revision is None else revision
        selected_filter = selected.get('python_filter') or {}
        if params_text is None:
            params_text = json.dumps(selected_filter.get('params', {}), ensure_ascii=False, indent=2)
        filters = [r for r in strategies.catalog(session) if r['implementation'] == 'python' and r['state'] == 'published']
        page = render('flow_subscriptions.html', active='subscriptions', rules=rules, selected=selected, report=report,
                      edit=edit or bool(key or draft), filters=filters, params_text=params_text,
                      daily=strategies.daily_settings(), failures=service.filter_failures(session, limit=20),
                      message=message, error=error, revision=revision, flow_labels=LABELS, flow_kinds=KINDS)
        page.status_code = status
        page.headers['Cache-Control'] = 'private, no-store'
        return page

    @app.get(SOURCE_PAGE)
    def sources(key: str = Query('', max_length=128), saved: bool = False):
        if key:
            return RedirectResponse(SUBSCRIPTIONS + '?' + urlencode({'key': key, 'saved': int(saved)}) + '#rule', 303)
        with Session(engine) as session:
            return render('flow_sources.html', active='home', message='设置已保存。' if saved else '',
                          flow_labels=LABELS, **_source_inventory(session))

    @app.get(SUBSCRIPTIONS)
    def subscriptions(key: str = Query('', max_length=128), new: bool = False, saved: bool = False,
                      strategy: str = Query('', max_length=128), version: int | None = Query(None, ge=1)):
        with Session(engine) as session:
            draft = None
            if strategy or version is not None:
                if key or not new or not strategy or not version:
                    raise HTTPException(422, '为新订阅选择策略时须指定策略和版本')
                try:
                    row = strategies.resolve(session, dict(key=strategy, version=version))
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from None
                draft = dict(_blank(), python_filter=dict(key=row.key, version=row.version, params={}))
            return settings(session, key=key, edit=new, draft=draft, message='设置已保存。' if saved else '')

    @app.post(SOURCE_PAGE + '/subscriptions')
    @app.post(SUBSCRIPTIONS)
    def subscription(request: Request, key: str = Form(pattern=SLUG), label: str = Form(min_length=1, max_length=150),
                     action: Literal['save', 'preview'] = Form(), enabled: bool = Form(False),
                     revision: str = Form('', max_length=64),
                     include_history: bool = Form(False), trade_only: bool = Form(False),
                     sources: str = Form('', max_length=6000), kinds: str = Form('', max_length=6000),
                     publishers: str = Form('', max_length=8000), terms: str = Form('', max_length=8000),
                     subjects: str = Form('', max_length=24000), strategy_ref: str = Form('', max_length=160),
                     params: str = Form('{}', max_length=8192), admin_token: str = Form(''),
                     target: Literal['external_trade', 'daily_finance'] | None = Form(None)):
        same_origin(request)

        def values(text):
            return [item.strip() for item in text.replace('，', '\n').replace(',', '\n').splitlines() if item.strip()]

        rule = dict(label=label, target=target or 'external_trade', enabled=enabled, sources=values(sources),
                    kinds=values(kinds), publishers=values(publishers), terms=values(terms),
                    subjects=values(subjects), include_history=include_history, trade_only=trade_only)
        with Session(engine) as session:
            try:
                if action == 'save':
                    lock_news(session, 'flow-rule/' + key)
                existing = next((r for r in service.subscriptions(session) if r['key'] == key), None)
                if target is None and existing:
                    rule['target'] = existing['target']
                if strategy_ref or (existing and existing.get('python_filter')):
                    require_admin(request, admin_token)
                if strategy_ref:
                    strategy, separator, version = strategy_ref.rpartition('@')
                    if not separator or not version.isascii() or not version.isdigit():
                        raise ValueError('请选择已发布的策略版本')
                    rule['python_filter'] = dict(key=strategy, version=int(version), params={})
                    rule['python_filter']['params'] = parse_params(params)
                if action == 'preview':
                    report = service.preview(session, key, rule=rule, hours=168, limit=25)
                    return settings(session, draft=dict(key=key, **rule), revision=revision, report=report,
                                    params_text=params)
                if _revision(existing) != revision:
                    return settings(session, draft=dict(key=key, **rule), revision=revision, status=409,
                                    error='该编号已有订阅或订阅在编辑期间发生改变，请重新打开后核对。')
                service.save_subscription(session, key, **rule)
                session.commit()
            except ValueError as exc:
                session.rollback()
                return settings(session, draft=dict(key=key, **rule), revision=revision, error=str(exc),
                                status=422, params_text=params)
        return RedirectResponse(SUBSCRIPTIONS + '?' + urlencode({'key': key, 'saved': 1}) + '#rule', 303)

    @app.post(SOURCE_PAGE + '/policy/{source_key}')
    def policy_schedule(request: Request, source_key: str, mode: Literal['default', 'on', 'off'] = Form(),
                        interval_minutes: int = Form(ge=5, le=10080)):
        same_origin(request)
        with Session(engine) as session:
            try:
                policy.set_schedule(session, source_key, mode=mode, interval_minutes=interval_minutes)
                session.commit()
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        app.state.policy_source_worker.wake()
        return RedirectResponse(SOURCE_PAGE + '?saved=1#policy', 303)

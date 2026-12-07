"""HTML workbench, frozen Markdown and evidence bundles for weekly export research."""
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import func
from sqlmodel import Session, select

from ..digest.calendar import BEIJING
from ..export_weekly import edition, needs, runtime, trade
from ..export_weekly.models import ExportReading, ExportWeekEdition, ExportWeekJob, ExportWatch, ExportWatchSource
from ..finance.service import stamp
from ..geoeconomics.extract import identity
from ..research import service as research
from ..storage.utils import dumps
from ..storage.articles import lock_news
from ..storage.utils import loads
from ..trade_observations import CUSTOMS, CUSTOMS_SCOPE_PENDING, SOURCE, valid_commodity
from .product_pages import trade_view_public_url
from .research import call, same_origin

PAGE = '/workbench/export-weekly'


def selected(value):
    try:
        start = edition.monday(date.fromisoformat(value))
    except ValueError:
        raise HTTPException(422, '请选择有效的周日期') from None
    this_week = edition.monday(datetime.now(BEIJING).date())
    if start >= this_week or start.year < 1979:
        raise HTTPException(422, '请选择已经结束的一周')
    return start.isoformat()


def frozen(s, week, revision):
    record = s.get(ExportWeekEdition, (week, revision)) if revision else edition.latest(s, week)
    if not record:
        raise HTTPException(404,'这期周报尚未生成')
    return record, loads(record.payload, {})


def find_item(issue, key):
    for it in issue['items']:
        if it['key'] == key:
            return it
    raise HTTPException(404, '本期对应版本中没有这个事项')


def study_url(matter, week, revision):
    return '/workbench/trade-research?' + urlencode({'matter': matter, 'week': week, 'revision': revision})


def register(app, engine, render):
    @app.get(PAGE)
    def page(week: str = Query('', max_length=10), revision: int = Query(0,ge=0)):
        last = (edition.monday(datetime.now(BEIJING).date())-timedelta(weeks=1)).isoformat()
        with Session(engine) as s:
            if not week:
                week = s.exec(select(ExportWeekEdition.week).order_by(ExportWeekEdition.week.desc()).limit(1)).first() or last
            week = selected(week)
            row = edition.latest(s, week)
            current = row.revision if row else 0
            if revision:
                row, _ = frozen(s, week, revision)
            watches = s.exec(select(ExportWatch).order_by(ExportWatch.created.desc(), ExportWatch.key)
                             .limit(101)).all()
            keys = [w.key for w in watches[:100]]
            selections = {row.watch: row for row in s.exec(select(ExportWatchSource).where(ExportWatchSource.watch.in_(keys)))}
            last_version = select(ExportReading.watch, func.max(ExportReading.version).label('n')).where(
                ExportReading.watch.in_(keys)).group_by(ExportReading.watch).subquery()
            live = {r.watch: loads(r.payload,{}) for r in s.exec(select(ExportReading).join(last_version,
                (ExportReading.watch == last_version.c.watch) & (ExportReading.version == last_version.c.n)))}
            status_overrides = {}
            for watch in watches[:100]:
                selection = selections.get(watch.key)
                problem = trade.scope_error(watch, selection)
                if problem:
                    status_overrides[watch.key] = '须重新登记出口目的市场'
                    live[watch.key] = trade.pending_scope_reading(watch, selection, problem)
                elif watch.key in live:
                    live[watch.key] = trade.checked_reading(live[watch.key], selection)
                    if any(trade.coverage_reason(live[watch.key].get(field) or {}) == CUSTOMS_SCOPE_PENDING
                           for field in ('baseline', 'target')):
                        status_overrides[watch.key] = '待复核海关原表汇总范围'
            return render('export_weekly.html', status_overrides=status_overrides, active='workbench', path=PAGE, week=week, last=last, latest=current,
                trade_public=trade_view_public_url(), job=s.get(ExportWeekJob,week), issue=loads(row.payload,{}) if row else None,
                live=live, reviewed=row.reviewed if row else '', revision=row.revision if row else 0, published=row.published if row else '', markets=trade.markets(),
                watches=watches[:100], has_more=len(watches)>100, selections=selections,
                format_amount=trade.format_amount, amount_value=trade.amount_value,
                amount_series=trade.AMOUNT_SERIES, amount_label=trade.amount_label, source_label=edition.source_label,
                market_label=trade.market_label, coverage_reason=trade.coverage_reason, waiting_status=trade.waiting_status,
                study_url=study_url, study_summary=edition.study_summary)

    @app.post(PAGE+'/generate')
    def generate(request: Request, week: str = Form(max_length=10)):
        same_origin(request)
        week = selected(week)
        runtime.request_week(engine, week)
        app.state.export_weekly_worker.signal.set()
        return RedirectResponse(PAGE+'?week='+week,303)

    @app.post(PAGE+'/review')
    def review(request: Request, week: str = Form(max_length=10), revision: int = Form(ge=1)):
        same_origin(request)
        week = selected(week)
        with Session(engine) as s:
            lock_news(s, 'export-week/'+week)
            row, _ = frozen(s,week,revision)
            if not row.reviewed:
                row.reviewed = stamp(datetime.now(timezone.utc))
                s.commit()
        return RedirectResponse(PAGE+f'?week={week}&revision={revision}',303)

    @app.get(PAGE+'/download')
    def download(week: str = Query(max_length=10), revision: int = Query(ge=1), evidence: bool = False):
        with Session(engine) as s:
            row, issue = frozen(s, selected(week), revision)
            filename = f'china-exports-{week}-r{revision}.'+('json' if evidence else 'md')
            headers = {'Content-Disposition':f'attachment; filename="{filename}"'}
            if evidence:
                return JSONResponse(dict(published=row.published,reviewed=row.reviewed,revision=revision,**issue),headers=headers)
            return Response(edition.markdown(issue,revision, reviewed=row.reviewed),media_type='text/markdown; charset=utf-8',headers=headers)

    @app.post(PAGE+'/watch')
    def watch(request: Request, week: str = Form(max_length=10), revision: int = Form(ge=1),
              item: str = Form(max_length=180), market: str = Form(min_length=2,max_length=2),
              hs: str = Form(pattern=r'^(?:[0-9]{2}){1,4}$'), classification: str = Form(max_length=8),
              effective: date = Form(), mechanism: str = Form(min_length=1,max_length=700),
              amount_series: str = Form('un_comtrade/USD', max_length=20),
              gacc_partner_code: str = Form('', pattern=r'^(?:[0-9]{3})?$'),
              share_hs: str = Form('', max_length=6), share_classification: str = Form('', max_length=2),
              share_basis: str = Form('', max_length=700)):
        same_origin(request)
        if market not in trade.markets() or not mechanism.strip() or not 1979 <= effective.year <= 2100:
            raise HTTPException(422,'请核对目的市场、生效日与商品映射依据')
        if amount_series not in trade.AMOUNT_SERIES:
            raise HTTPException(422, '请选择支持的金额来源与币种')
        source, currency = amount_series.split('/')
        _, target = trade.months(effective.isoformat())
        if not valid_commodity(source, classification, hs, target):
            raise HTTPException(422, '请核对金额来源的税号、分类版本和目标月份。中国年度税目须对应目标月年份')
        settings = None
        if source == CUSTOMS:
            try:
                gacc_partner_code = trade.resolve_customs_partner(market, effective.isoformat(), gacc_partner_code or None)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            if any((share_hs, share_classification, share_basis)) and (
                    not share_basis.strip() or not valid_commodity(SOURCE, share_classification, share_hs, target)):
                raise HTTPException(422, '请填写已核对的份额 HS 编码、版本及映射依据')
            settings = dict(source=source, currency=currency, partner_code=gacc_partner_code,
                            share_hs=share_hs, share_classification=share_classification, share_basis=share_basis.strip())
        week = selected(week)
        scope = (item, market, hs, classification, effective.isoformat())
        key = identity(*scope, amount_series, gacc_partner_code, share_hs, share_classification) if settings else identity(*scope)
        with Session(engine) as s:
            lock_news(s,'export-watch/'+key)
            _, issue = frozen(s, week, revision)
            it = find_item(issue, item)
            existing = s.get(ExportWatch,key)
            if existing and not existing.active:
                raise HTTPException(409,'这个商品和月份的跟踪已结束')
            if not existing:
                existing = ExportWatch(key=key, matter=item, title=it['title'], source=it['url'],
                                       market=market, hs=hs, classification=classification, effective=effective.isoformat(),
                                       mechanism=mechanism.strip(), created=stamp(datetime.now(timezone.utc)))
                s.add(existing)
                s.flush()
                if settings:
                    s.add(ExportWatchSource(watch=key, **settings))
                    s.flush()
            needs.sync(s, existing, s.get(ExportWatchSource, key))
            s.commit()
        app.state.export_weekly_worker.signal.set()
        return RedirectResponse(PAGE+'?week='+week+'#checks',303)

    @app.post(PAGE+'/check')
    def check(request: Request, key: str = Form(max_length=40), week: str = Form(max_length=10)):
        same_origin(request)
        week = selected(week)
        with Session(engine) as s:
            lock_news(s,'export-watch/'+key)
            w = s.get(ExportWatch,key)
            if not w:
                raise HTTPException(404,'未找到复查事项')
            if not w.active:
                raise HTTPException(409,'该项跟踪已结束')
            w.due = 0
            s.commit()
        app.state.export_weekly_worker.signal.set()
        return RedirectResponse(PAGE+'?week='+week+'#checks',303)

    @app.post(PAGE+'/finish')
    def finish(request: Request, key: str = Form(max_length=40), week: str = Form(max_length=10)):
        same_origin(request)
        week = selected(week)
        with Session(engine) as s:
            lock_news(s, 'export-watch/'+key)
            row = s.get(ExportWatch,key)
            if not row:
                raise HTTPException(404,'未找到复查事项')
            if row.active:
                row.active, row.status, row.stopped = False, '已结束跟踪', stamp(datetime.now(timezone.utc))
                s.flush()
                needs.sync(s, row, None)
                s.commit()
        return RedirectResponse(PAGE+'?week='+week+'#checks',303)

    @app.post(PAGE+'/research')
    def new_case(request: Request, week: str = Form(max_length=10), revision: int = Form(ge=1),
                 item: str = Form(max_length=180)):
        same_origin(request)
        with Session(engine) as s:
            _, issue = frozen(s, selected(week), revision)
        choices = [*issue['items'], *issue['updates']]
        it = next((x for x in choices if x['key']==item), None)
        matter = it.get('study', item) if it else item
        packet = next((study for study in issue.get('studies', ()) if study['matter']['id'] == matter), None)
        if packet:
            from ..trade_review.handoff import open_case
            case = call(open_case, engine, app.state.research, packet)
            return RedirectResponse('/research/'+case['case_id'], 303)
        if not it:
            raise HTTPException(404,'未找到本期研究事项')
        key = 'export_'+identity(week, str(revision), item)
        doc = dict(article_key=key, title=it['title'], url=it['url'], content=it.get('excerpt') or it['title'],
                   source_kind='search_snippet', provider='export_weekly')
        goal = '核实政策原文、生效日和商品范围，说明影响中国出口的机制，核对竞争市场和替代解释。'
        if 'data' in it:
            goal += (f" 复核 {it['market']}、{it['classification']} / HS {it['hs']} 的基线和目标月。"
                     f" 周报冻结的中国出口金额：{trade.format_amount(it['data']['baseline'])}、{trade.format_amount(it['data']['target'])}。"
                     f" 观测版本 {it['version']}，核对日 {it['observed']}。待验证：{it['mechanism']}")
            if edition.source_label(it):
                goal += f" 金额来源为{edition.source_label(it)}，目的市场份额采用 UN Comtrade 报告方数据。"
        reference = dict(weekly_export=True, week=week, revision=revision, item=item)
        with Session(engine) as s:
            case = call(research.create_case, engine, dict(title=it['title'][:250],goal=goal,article_keys=[key]),
                frozen_sources=[doc],fixed_case_id='research_'+identity(key)[:24],session=s,
                budget_override=dict(name='中国出口影响研究',market_impact=reference))
            if 'data' in it:
                # Existing research_read_source can read and cite this exact pinned revision.
                statement = (f"中国出口到{it['market']}，{it['classification']} / HS {it['hs']}。"
                             f" 基线 {it['data']['baseline']['period']} {trade.format_amount(it['data']['baseline'])}，"
                             f"目标 {it['data']['target']['period']} {trade.format_amount(it['data']['target'])}。")
                if edition.source_label(it):
                    statement += f" 金额来源为{edition.source_label(it)}。"
                row = research.require_case(s, case['case_id'])
                call(research.add_source,s,row,title='周报已归档贸易观测',
                     url='',text=statement+'\n'+dumps(it['data']),kind='trade_observation',
                     published_at=it['observed'],provenance=dict(**reference,reading_version=it['version']))
            s.commit()
        return RedirectResponse('/research/'+case['case_id'],303)

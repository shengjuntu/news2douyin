"""Compose a closed Beijing week using only observations known by its cutoff."""
from datetime import date, timedelta
import re
from sqlalchemy import func
from sqlmodel import select

from ..candidates.models import SourceReport
from ..dedup.normalize import canonicalize_url
from ..digest.calendar import BEIJING, day_bounds_utc
from ..digest.markdown_text import _md, _md_link, _url
from ..finance.models import FinanceEdition
from ..finance.service import stamp
from ..geoeconomics.extract import STAGES, identity
from ..geoeconomics.models import PolicyAction, PolicyDocument, PolicyScan
from ..geoeconomics.service import _transitions, moment
from ..storage.utils import loads
from ..world_radar.models import WorldProgress, WorldStorySource
from .models import ExportReading, ExportWatch, ExportWatchSource, ExportWeekEdition
from .trade import amount_label, amount_value, coverage_reason, format_amount, market_label, months, waiting_status

CHANNELS = (
    ('贸易政策', r'出口管制|进出口禁令|关税|反倾销|出口禁令|限制出口|tariffs?|anti.?dumping|export (?:controls?|ban|policy|restriction)|prohibit.{0,16}export|export.{0,40}prohibit'),
    ('物流', r'港口.{0,10}(?:关闭|罢工|封锁)|航道.{0,8}中断|port.{0,20}(?:closure|strike|blockade)|shipping disruption'),
    ('供应与需求', r'停产|供应中断|进口配额|采购禁令|supply disruption|production halt|import quota|procurement ban'),
)
RULES = [(label, re.compile(expr, re.I)) for label, expr in CHANNELS]
CHINA = re.compile(r'中国|中方|对华|输华|\bchin(?:a|ese)\b', re.I)


def monday(day):
    return day - timedelta(days=day.weekday())


def bounds(week):
    start = date.fromisoformat(week)
    return day_bounds_utc(start)[0], day_bounds_utc(start + timedelta(days=6))[1]


def latest(session, week):
    return session.exec(select(ExportWeekEdition).where(ExportWeekEdition.week == week)
                        .order_by(ExportWeekEdition.revision.desc()).limit(1)).first()


def identifiers(title, url):
    title_key = identity('title', re.sub(r'[^\w]', '', title.casefold()))
    return [title_key, identity('url', canonicalize_url(url) or url)]


def impact_context(title, actor='', target='', channel=''):
    """Give the editor a falsifiable question; classifications are not evidence of an effect."""
    if actor == 'cn' and re.search(r'进口|原产于', title):
        return '上游投入', '先核实该进口品是否用于中国出口产品，再观察下游出口数量或单位价值。'
    if actor == 'cn' and re.search(r'出口|输往', title):
        return '出口政策', '核对受控货物、豁免及生效日，再比较中国对适用市场的出口。'
    if target == 'cn' or re.search(r'自华进口|原产于中国|imports? from China', title, re.I):
        return '市场准入', '核对目的市场的适用税目，再比较中国出口与该市场从中国进口的份额。'
    if channel == '物流':
        return '物流', '核实中国出口是否经过受影响的港口或航线，区分交货推迟与需求变化。'
    return '竞争与替代待核', '先查中国是否向同一目的市场供应可替代商品，再观察订单或进口份额是否变化。'


def discover(session, week, checkpoint):
    start, end = bounds(week)
    last = (date.fromisoformat(week) + timedelta(days=6)).isoformat()
    # These tokens identify already published evidence, including before later regenerations.
    old = set()
    earlier = session.exec(select(ExportWeekEdition.payload).where(ExportWeekEdition.week < week,
        ExportWeekEdition.week >= (date.fromisoformat(week)-timedelta(weeks=12)).isoformat()))
    for payload in earlier:
        for item in loads(payload, {}).get('items', []):
            old.update(item['tokens'])
    pools = {'policy': {}, 'lead': {}, 'foreign': {}}
    def offer(kind, title, quote, url, day, matter='', stage='', token='', indirect=False, actor='', target=''):
        url = _url(url)
        if not title or not url:
            return
        tokens = identifiers(title, url)
        if token:
            tokens.insert(0, token)
        if old.intersection(tokens if not token else [token]):
            return
        matter = matter or tokens[0]
        channel, question = impact_context(title, actor, target, stage)
        rank = (int(channel in ('出口政策','市场准入')), day, title, url, token, quote or '')
        pool = pools['foreign' if indirect else kind]
        if matter in pool and pool[matter][0] >= rank:
            return
        pool[matter] = (rank, dict(key=matter, title=title[:500], excerpt=(quote or '')[:700],
            url=url, day=day, stage=stage, kind=kind, indirect=indirect, tokens=tokens, channel=channel, question=question))
        if len(pool)>32:
            del pool[min(pool, key=lambda k: (pool[k][0], k))]

    change = _transitions(last)
    stmt = (select(PolicyAction, PolicyDocument.url).join(change, change.c.key == PolicyAction.key)
            .join(PolicyDocument, PolicyDocument.key == PolicyAction.document)
            .where(change.c.day >= week, change.c.pos == 1))
    for action, url in session.exec(stmt):
        offer('policy', action.issue, action.quote, url, action.day, action.matter, STAGES[action.stage],
              identity(action.matter, action.stage, action.day, action.target), actor=action.actor, target=action.target)

    def lead(title, excerpt, url, observed, key=''):
        when = moment(observed)
        if not when or not start <= when < end:
            return
        label = next((name for name, expr in RULES if expr.search(title or '')), '')
        if label:
            offer('lead', title, excerpt, url, when.astimezone(BEIJING).date().isoformat(),
                  key, label, indirect=not bool(CHINA.search((title or '')+' '+(excerpt or ''))))

    for payload in session.exec(select(FinanceEdition.payload).where(FinanceEdition.day >= week, FinanceEdition.day <= last,
            FinanceEdition.published < stamp(end))):
        issue = loads(payload, {})
        for key in issue.get('order', {}).get('trade', []):
            card = issue.get('cards', {}).get(key, {})
            lead(card.get('title'), card.get('excerpt'), card.get('url'), card.get('observed_at'))
    # Scan indexed time ranges in bounded partitions. Raw archives are never replayed on a page request.
    stmt = (select(SourceReport.title, SourceReport.excerpt, SourceReport.url, SourceReport.observed_at)
            .execution_options(yield_per=1000))
    pattern = '|'.join(expr.pattern for _, expr in RULES)
    if session.get_bind().dialect.name == 'postgresql':
        stmt = stmt.where(SourceReport.title.op('~*')(pattern))
    else:
        stmt = stmt.where(SourceReport.title.op('REGEXP')('(?i)'+pattern))
    for offset in range(7):
        checkpoint()
        day_start = start + timedelta(days=offset)
        daily = stmt.where(SourceReport.observed_at >= stamp(day_start),
                           SourceReport.observed_at < stamp(day_start + timedelta(days=1)))
        for batch in session.exec(daily).partitions():
            for row in batch:
                lead(*row)
            checkpoint()
    stmt = (select(WorldProgress.story_id, WorldProgress.card_json, WorldProgress.observed_at, WorldStorySource.url)
            .join(WorldStorySource, WorldStorySource.progress_key == WorldProgress.key)
            .where(WorldProgress.observed_at >= start.isoformat(), WorldProgress.observed_at < end.isoformat(),
                   WorldProgress.day >= week, WorldProgress.day <= last, WorldStorySource.ordinal == 0).execution_options(yield_per=500))
    for batch in session.exec(stmt).partitions():
        checkpoint()
        for story, raw, observed, url in batch:
            card = loads(raw, {})
            lead(card.get('title'), '', url, observed, story)
    official, direct, foreign = (sorted(p.values(), reverse=True, key=lambda x:(x[0], x[1]['key'])) for p in pools.values())
    leads = sorted(direct + foreign, reverse=True, key=lambda x:(x[0],x[1]['key']))
    picked, used, keys = [], set(), set()
    for _, item in official[:4] + foreign[:1] + official[4:] + leads:
        if item['key'] in keys or used.intersection(item['tokens']):
            continue
        picked.append(item)
        used.update(item['tokens'])
        keys.add(item['key'])
        if len(picked) == 5:
            break
    return picked


def watch_info(w, selection=None):
    before, target = months(w.effective)
    info = dict(key=w.key, matter=w.matter, title=w.title, url=w.source, market=market_label(w.market),
                hs=w.hs, classification=w.classification, effective=w.effective, mechanism=w.mechanism,
                baseline_period=before, target_period=target)
    if selection:
        info.update(amount_source=selection.source, amount_currency=selection.currency,
                    gacc_partner_code=selection.partner_code)
    return info


def compose(session, week, checkpoint):
    start, end = bounds(week)
    items = discover(session, week, checkpoint)
    last = (date.fromisoformat(week) + timedelta(days=6)).isoformat()
    known = session.exec(select(ExportWatch, ExportWatchSource)
                         .outerjoin(ExportWatchSource, ExportWatchSource.watch == ExportWatch.key)
                         .where(ExportWatch.created < stamp(end))
                         .order_by(ExportWatch.created, ExportWatch.key)).all()
    updates, waiting = [], []
    for w, selection in known:
        checkpoint()
        info = watch_info(w, selection)
        readings = session.exec(select(ExportReading).where(ExportReading.watch == w.key,
            ExportReading.observed < stamp(end)).order_by(ExportReading.version.desc()).limit(2)).all()
        current = loads(readings[0].payload, {}) if readings else {}
        if amount_value(current.get('target')) is None and (not w.stopped or w.stopped >= stamp(end)):
            pending = dict(**info, baseline=current.get('baseline'), checked=readings[0].observed if readings else '')
            if current.get('target', {}).get('coverage_detail'):
                pending['target'] = current['target']
            waiting.append(pending)
        prior = loads(readings[1].payload, {}) if len(readings)>1 else {}
        has_data = any(amount_value(snapshot.get(k)) is not None for snapshot in (current, prior) for k in ('baseline', 'target'))
        if readings and readings[0].observed >= stamp(start) and (has_data or current.get('share') or prior.get('share')):
            updates.append(dict(**info, data=current, version=readings[0].version, observed=readings[0].observed,
                prior=loads(readings[1].payload, {}) if len(readings)>1 else None))
    scans = session.exec(select(func.count()).select_from(PolicyScan).where(PolicyScan.day >= week,
        PolicyScan.day <= last, PolicyScan.state == 'ready')).one()
    return dict(week=week, end=last, items=items, updates=updates, waiting=waiting, policy_days=scans)


def source_label(row):
    return amount_label(row.get('amount_source'), row.get('amount_currency'))


def markdown(issue, revision, *, reviewed=''):
    lines = ['# 国际事件与中国出口影响周报', '',
             f"{issue['week']} 至 {issue['end']}（北京时间） · 第 {revision} 版 · {('已复核 '+reviewed) if reviewed else '待复核'}", '',
             '## 本周新变化', '']
    for item in issue['items']:
        lines += ['- '+_md_link(item['url'],item['title'])+' · '+_md(item['stage'])+' · '+
                  ('机构行动' if item['kind']=='policy' else '报道线索，出口关联待核')]
        lines.append('  待验证 · '+_md(item['question']))
        if item['excerpt'] and item['excerpt'] != item['title']:
            lines.append('  '+_md(item['excerpt']))
    if not issue['items']:
        lines.append('本周材料中暂无符合条件的新进展。')
    lines += ['', '## 本周取得的贸易观测', '']
    for row in issue['updates']:
        data = row['data']
        lines += ['- '+_md_link(row['url'],row['title'])+f" · {_md(row['market'])} · {row['classification']} / HS {row['hs']}",
            f"  中国出口：{data['baseline']['period']} {format_amount(data['baseline'])}；{data['target']['period']} {format_amount(data['target'])}。",
            '  待验证机制：'+_md(row['mechanism']), f"  核对时间 {row['observed']} · 观测版本 {row['version']}"]
        series = source_label(row)
        if series:
            lines.append(f"  金额来源 {series} · 海关伙伴代码 {row['gacc_partner_code']}。")
        for point in (data['baseline'], data['target']):
            if point.get('qty') is not None:
                lines.append(f"  {point['period']} 数量 {point['qty']:,} {_md(point['unit'])}")
            if series and amount_value(point) is None and coverage_reason(point):
                lines.append(f"  {point['period']} · {_md(coverage_reason(point))}")
            if series:
                for file in point.get('evidence', {}).get('files', []):
                    archived = f"  {point['period']} 海关原表档案 {file['file_id']}"
                    if file.get('filename'):
                        archived += ' · '+_md(file['filename'])
                    if file.get('sheet'):
                        archived += ' · '+_md(file['sheet'])
                    if file.get('source_row'):
                        archived += f" · 第 {file['source_row']} 行"
                    lines.append(archived)
        if data.get('share_pending'):
            reason = coverage_reason(data['share_pending'])
            if reason:
                lines.append('  进口份额 · '+_md(reason))
        if data.get('share'):
            lines.append(f"  目的市场当月进口中来自中国的份额 {data['share']['percent']:.2f}%。")
            if series:
                query = data['share']['query']
                lines.append(f"  份额来源 UN Comtrade · {query['classification_code']} / HS {query['cmd_code']}。")
                if data['share'].get('mapping_basis'):
                    lines.append('  份额税目依据 · '+_md(data['share']['mapping_basis']))
        if row['prior'] and amount_value(row['prior']['target']) != amount_value(data['target']):
            lines.append('  上一观测版本的目标月金额：'+format_amount(row['prior']['target'])+'。')
    if not issue['updates']:
        lines.append('本周尚无新的贸易观测。')
    lines += ['', '## 接下来等什么', '']
    for row in issue['waiting']:
        lines.append('- '+_md_link(row['url'],row['title'])+
            f" · {_md(row['market'])} · {row['classification']} / HS {row['hs']} · 等待 {row['target_period']} 的已核出口数据；基线 {format_amount(row['baseline'])}。")
        if source_label(row):
            lines.append(f"  金额来源 {source_label(row)} · 海关伙伴代码 {row['gacc_partner_code']}。")
        if row.get('target'):
            lines.append('  '+_md(coverage_reason(row['target']) or waiting_status(row['target'])))
    if not issue['waiting']:
        lines.append('暂无已登记且等待目标月份的观察。')
    lines += ['', f"国家关系已扫描 {issue['policy_days']}/7 天。统计按核对日期进入相应周次。基线取生效前一个月，目标取首个完整实施月。"]
    return '\n'.join(lines)+'\n'

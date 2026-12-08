"""Compose a closed Beijing week using only observations known by its cutoff."""
from datetime import date, datetime, time, timedelta, timezone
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
from ..trade_discovery.legacy import CHANNELS, CHINA, RULES, is_indirect, label_for
from ..world_radar.models import WorldProgress, WorldStorySource
from .models import ExportReading, ExportWatch, ExportWatchSource, ExportWeekEdition
from .needs import weekly_matter
from .trade import (amount_label, amount_value, checked_reading, coverage_reason, format_amount,
                    market_label, months, pending_scope_reading, scope_error, waiting_status)

def monday(day):
    return day - timedelta(days=day.weekday())


def bounds(week):
    start = date.fromisoformat(week)
    return day_bounds_utc(start)[0], day_bounds_utc(start + timedelta(days=6))[1]


def saturday_close(week):
    saturday = date.fromisoformat(week) + timedelta(days=5)
    return datetime.combine(saturday, time(18), BEIJING).astimezone(timezone.utc)


def edition_window(session, week):
    """Keep immutable archived windows and bridge a pre-upgrade Monday-based edition."""
    existing = latest(session, week)
    if existing:
        saved = loads(existing.payload, {})
        if saved.get('cutoff') and saved.get('from'):
            return moment(saved['from']), moment(saved['cutoff'])
        return bounds(week)
    end = saturday_close(week)
    start = end - timedelta(days=7)
    previous = (date.fromisoformat(week) - timedelta(weeks=1)).isoformat()
    prior = latest(session, previous)
    if prior:
        prior_end = loads(prior.payload, {}).get('cutoff')
        start = moment(prior_end) if prior_end else bounds(previous)[1]
    # When filling an older missing issue preceding a legacy edition, cover
    # the complete intervening weekend, up to that edition's known start.
    next_week = (date.fromisoformat(week) + timedelta(weeks=1)).isoformat()
    following = latest(session, next_week)
    if following:
        following_start = loads(following.payload, {}).get('from')
        end = moment(following_start) if following_start else bounds(next_week)[0]
    return start, end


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


def discover(session, week, checkpoint, *, window=None):
    start, end = window or bounds(week)
    first = start.astimezone(BEIJING).date().isoformat()
    last = (end - timedelta(microseconds=1)).astimezone(BEIJING).date().isoformat()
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

    change = _transitions(last, before=stamp(end))
    stmt = (select(PolicyAction, PolicyDocument.url).join(change, change.c.key == PolicyAction.key)
            .join(PolicyDocument, PolicyDocument.key == PolicyAction.document)
            .where(change.c.observed >= stamp(start), change.c.pos == 1))
    for action, url in session.exec(stmt):
        offer('policy', action.issue, action.quote, url, action.day, action.matter, STAGES[action.stage],
              identity(action.matter, action.stage, action.day, action.target), actor=action.actor, target=action.target)

    def lead(title, excerpt, url, observed, key=''):
        when = moment(observed)
        if not when or not start <= when < end:
            return
        label = label_for(title)
        if label:
            offer('lead', title, excerpt, url, when.astimezone(BEIJING).date().isoformat(),
                  key, label, indirect=is_indirect(title, excerpt))

    for payload in session.exec(select(FinanceEdition.payload).where(FinanceEdition.day >= first, FinanceEdition.day <= last,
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
    day_start = start
    while day_start < end:
        checkpoint()
        day_end = min(day_start + timedelta(days=1), end)
        daily = stmt.where(SourceReport.observed_at >= stamp(day_start),
                           SourceReport.observed_at < stamp(day_end))
        for batch in session.exec(daily).partitions():
            for row in batch:
                lead(*row)
            checkpoint()
        day_start = day_end
    stmt = (select(WorldProgress.story_id, WorldProgress.card_json, WorldProgress.observed_at, WorldStorySource.url)
            .join(WorldStorySource, WorldStorySource.progress_key == WorldProgress.key)
            .where(WorldProgress.observed_at >= start.isoformat(), WorldProgress.observed_at < end.isoformat(),
                   WorldProgress.day >= first, WorldProgress.day <= last, WorldStorySource.ordinal == 0).execution_options(yield_per=500))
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


def compose(session, week, checkpoint, *, window=None):
    from ..trade_review.service import packets_for_week

    start, end = window or bounds(week)
    items = discover(session, week, checkpoint, window=(start, end))
    first = start.astimezone(BEIJING).date().isoformat()
    last = (end - timedelta(microseconds=1)).astimezone(BEIJING).date().isoformat()
    known = session.exec(select(ExportWatch, ExportWatchSource)
                         .outerjoin(ExportWatchSource, ExportWatchSource.watch == ExportWatch.key)
                         .where(ExportWatch.created < stamp(end))
                         .order_by(ExportWatch.created, ExportWatch.key)).all()
    updates, waiting = [], []
    for w, selection in known:
        checkpoint()
        info = watch_info(w, selection)
        problem = scope_error(w, selection)
        if problem:
            if not w.stopped or w.stopped >= stamp(end):
                pending = pending_scope_reading(w, selection, problem)
                waiting.append(dict(**info, baseline=pending['baseline'], target=pending['target'], checked=''))
            continue
        readings = session.exec(select(ExportReading).where(ExportReading.watch == w.key,
            ExportReading.observed < stamp(end)).order_by(ExportReading.version.desc()).limit(2)).all()
        current = checked_reading(loads(readings[0].payload, {}), selection) if readings else {}
        if amount_value(current.get('target')) is None and (not w.stopped or w.stopped >= stamp(end)):
            pending = dict(**info, baseline=current.get('baseline'), checked=readings[0].observed if readings else '')
            if current.get('target', {}).get('coverage_detail'):
                pending['target'] = current['target']
            waiting.append(pending)
        prior = checked_reading(loads(readings[1].payload, {}), selection) if len(readings)>1 else {}
        has_data = any(amount_value(snapshot.get(k)) is not None for snapshot in (current, prior) for k in ('baseline', 'target'))
        if readings and readings[0].observed >= stamp(start) and (has_data or current.get('share') or prior.get('share')):
            updates.append(dict(**info, data=current, version=readings[0].version, observed=readings[0].observed,
                prior=prior or None))
    scans = session.exec(select(func.count()).select_from(PolicyScan).where(PolicyScan.day >= first,
        PolicyScan.day <= last, PolicyScan.state == 'ready')).one()
    issue = dict(week=week, end=last, items=items, updates=updates, waiting=waiting, policy_days=scans)
    checkpoint()
    studies = packets_for_week(session, start, end)
    if studies:
        issue['studies'] = studies
        available = {packet['matter']['id'] for packet in studies}
        matches = {}
        for watch, _ in known:
            matter = watch.matter if watch.matter in available else weekly_matter(watch)
            if matter in available:
                matches[watch.key] = matter
                matches[watch.matter] = matter
        for row in (*items, *updates, *waiting):
            matter = row['key'] if row['key'] in available else matches.get(row['key'])
            if matter:
                row['study'] = matter
    if window:
        from .research_events import weekly_findings
        issue.update(format_version=2, **{'from': stamp(start), 'cutoff': stamp(end)})
        findings = weekly_findings(session, stamp(start), stamp(end))
        if findings:
            issue['findings'] = findings
    return issue


def source_label(row):
    return amount_label(row.get('amount_source'), row.get('amount_currency'))


def study_summary(packet):
    units = {'USD': '美元', 'CNY': '元人民币', 'percent': '%'}
    metrics = {'trade_value': '贸易金额', 'import_share': '进口份额'}

    def scope(query):
        source = amount_label(query.get('source'), query.get('currency')) or query.get('source', '')
        return (f"{source} · {query['classification_code']} / HS {query['cmd_code']} · "
                f"{'出口' if query['flow_code'] == 'X' else '进口'} · "
                f"报告方 {query['reporter_code']} / 伙伴 {query['partner_code']}")

    readings, descriptions = [], []
    for snapshot in packet.get('observations', [])[:6]:
        payload = snapshot['payload']
        query = payload['query']
        value = payload.get('value')
        amount = (f"{value:,.2f} {units[payload['unit']]}" if value is not None
                  else payload.get('coverage', {}).get('reason') or '待核统计')
        quantity = payload.get('quantity')
        if quantity is not None:
            amount += f" · 数量 {quantity['value']:,.2f} {quantity['unit']}"
        readings.append(f"{query['period']} · {metrics[query['metric']]} {amount} · "
                        f"{scope(query)} · 版本 {snapshot['version']} · 核对 {snapshot['observed_at']}")
    comparisons = packet.get('comparisons', {})
    shown = set()
    for group, label in (('yoy', '同比'), ('season', '同季'), ('markets', '可比市场'), ('period_delta', '两期对照')):
        for result in comparisons.get(group, [])[:3]:
            pair = tuple(tuple((item['need_id'], item['version']) for item in result.get(key, ()))
                         for key in ('current_refs', 'baseline_refs'))
            if group == 'period_delta' and pair in shown:
                continue
            shown.add(pair)
            unit = units[result['unit']]
            difference_unit = '个百分点' if result['unit'] == 'percent' else unit
            peer = (f"（{result['market_code']} / {result['baseline_market_code']}）"
                    if group == 'markets' else '')
            relative = result.get('relative_pct')
            relative_text = f" · 相对差 {relative:+,.2f}%" if relative is not None else ''
            quantity = result.get('quantity_comparison')
            quantity_text = f" · 数量差 {quantity['difference']:+,.2f} {quantity['unit']}" if quantity else ''
            descriptions.append(f"{label}{peer} · {result['period']} {result['current']:,.2f} {unit}，"
                                f"{result['baseline_period']} {result['baseline']:,.2f} {unit} · "
                                f"差值 {result['difference']:+,.2f} {difference_unit}{relative_text}{quantity_text} · "
                                f"{scope(result['query'])}")
    return dict(readings=readings, comparisons=descriptions)


def briefing(issue):
    """Build readable sections by matter from this edition's frozen references only."""
    from urllib.parse import urlsplit

    sections = {}

    def section(key, title):
        return sections.setdefault(key, dict(title=title, lines=[], links=[]))

    def link(block, url, label):
        url = _url(url)
        if url and all(ref[0] != url for ref in block['links']):
            block['links'].append((url, label or urlsplit(url).hostname))

    for finding in issue.get('findings', ()):
        block = section(finding['matter_id'], finding['title'])
        if finding.get('summary'):
            prefix = '阶段性结论：' if finding.get('completeness') != 'complete' else ''
            block['lines'].append(prefix + finding['summary'])
        block['lines'].extend('待核实：' + gap for gap in finding.get('gaps', ()) if gap)
        for ref in finding.get('references', ()):
            link(block, ref.get('url'), ref.get('title'))
    for item in issue.get('items', ()):
        block = section(item.get('study') or item['key'], item['title'])
        if item.get('excerpt') and item['excerpt'] != item['title']:
            block['lines'].append(item['excerpt'])
        if item.get('question'):
            block['lines'].append('待核实：' + item['question'])
        link(block, item.get('url'), item.get('stage') or '事件出处')
    for row in issue.get('updates', ()):
        block = section(row.get('study') or row['matter'], row['title'])
        values = []
        for point in (row['data']['baseline'], row['data']['target']):
            values.append(f"{point['period']} 为 {format_amount(point)}")
            for file in (point.get('evidence') or {}).get('files', ()):
                if file.get('filename'):
                    reference = f"原表《{file['filename']}》"
                    if file.get('source_row'):
                        reference += f"第 {file['source_row']} 行"
                    values[-1] += f"（{reference}）"
        block['lines'].append(f"中国对{row['market']}出口，{row['classification']} / HS {row['hs']}，" +
                              '，'.join(values) + '。')
        if row.get('mechanism'):
            block['lines'].append('待验证：' + row['mechanism'])
        link(block, row.get('url'), '事件出处')
    for packet in issue.get('studies', ()):
        block = section(packet['matter']['id'], packet['matter']['title'])
        block['lines'].extend(h['title'] + '（待验证）：' + h['reason'] for h in packet['hypotheses'])
        summary = study_summary(packet)
        block['lines'].extend(summary['readings'] + summary['comparisons'])
        block['lines'].extend('待核实：' + gap for gap in packet.get('gaps', ())[:2])
        for ref in packet['evidence']:
            link(block, ref.get('url'), ref.get('label'))
    for row in issue.get('waiting', ()):
        block = section(row.get('study') or row['matter'], row['title'])
        if row.get('target'):
            reason = coverage_reason(row['target']) or waiting_status(row['target'])
        else:
            reason = '等待统计发布'
        block['lines'].append(f"后续核对{row['market']} {row['classification']} / HS {row['hs']} "
                              f"在 {row['target_period']} 的数据。{reason}")
        link(block, row.get('url'), '事件出处')
    lines = []
    displayed = list(sections.values())[:8]
    if len(displayed) > 1:
        lines.append('本期关注　' + '、'.join(_md(block['title']) for block in displayed[:3]) + '。')
    for block in displayed:
        lines.append('## ' + _md(block['title']))
        lines.extend(_md(line, 2400) for line in dict.fromkeys(block['lines']))
        if block['links']:
            lines.append('依据　' + '、'.join(_md_link(url, label) for url, label in block['links']))
    if len(sections) > len(displayed):
        lines.append(f"更多 {len(sections) - len(displayed)} 项材料见本期原始资料参考。")
    return '\n\n'.join(lines) or '本期尚未取得可写入周报的新进展。'


def markdown(issue, revision, *, reviewed=''):
    if issue.get('format_version') == 2 or 'editor_body' in issue:
        first = moment(issue.get('from'))
        end = moment(issue.get('cutoff'))
        bounds = (first.astimezone(BEIJING).strftime('%Y-%m-%d %H:%M') + ' 至 ' +
                  end.astimezone(BEIJING).strftime('%Y-%m-%d %H:%M') if first and end
                  else f"{issue['week']} 至 {issue['end']}")
        body = issue['editor_body'] if 'editor_body' in issue else briefing(issue)
        status = '已复核 ' + reviewed if reviewed else '待复核'
        return f"# 国际事件与中国出口影响周报\n\n{bounds}（北京时间） · 第 {revision} 版 · {status}\n\n{body}\n"
    return legacy_markdown(issue, revision, reviewed=reviewed)


def legacy_markdown(issue, revision, *, reviewed=''):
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
        lines.append('事项的贸易观测见下方复核。' if any(packet['observations'] for packet in issue.get('studies', ()))
                     else '本周尚无新的贸易观测。')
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
    if issue.get('studies'):
        lines += ['', '## 研究事项复核', '']
        for packet in issue['studies']:
            matter = packet['matter']
            lines += [f"### {_md(matter['title'])}", '',
                      f"事项 {_md(matter['id'])} · 证据包 {_md(packet['snapshot_id'])} · 截至 {_md(packet['as_of'])}"]
            for hypothesis in packet['hypotheses']:
                lines.append(f"- 研究假设 · {_md(hypothesis['title'])} · {_md(hypothesis['reason'])}")
            for reference in packet['evidence'][:2]:
                link = _url(reference.get('url'))
                label = reference['label']
                origin = _md_link(link, label) if link else _md(label)
                quote = f" · {_md(reference['quote'], 180)}" if reference['quote'] else ''
                lines.append(f"- 依据 · {origin}{quote}")
            summary = study_summary(packet)
            lines.extend('- '+_md(value) for value in summary['readings'] + summary['comparisons'])
            for note in dict.fromkeys([packet.get('comparisons', {}).get('note'), *packet['gaps']]):
                if note:
                    lines.append('- '+_md(note))
            lines.append('')
    lines += ['', f"国家关系已扫描 {issue['policy_days']}/7 天。统计按核对日期进入相应周次。基线取生效前一个月，目标取首个完整实施月。"]
    return '\n'.join(lines)+'\n'

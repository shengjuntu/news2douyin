"""Temporary review priority from local observations. No data fetching or writes."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from math import isfinite
import re

from sqlalchemy import inspect, select
from ..policy_sources.models import PolicySignal
from ..tariff_watch.models import TariffIdea, TariffWatch
from . import wiki_event_index as index, wiki_framework as fw, wiki_goals as goals, wiki_planning as planning
from .wiki_daily_rules import _contains
from .wiki_daily_sources import LABELS, safe_url, stream, text, unpack
from .wiki_index import norm

POLICY_DAYS = 7
ISSUERS = {'mofcom': ('中国','商务部'), 'gacc': ('中国','海关总署'),
           'tariff_cn': ('中国','财政部关税司'), 'bis': ('美国','美国 BIS')}
TOPIC = {'tariff':'关税','control':'出口管制','access':'准入与检疫','remedy':'贸易救济'}


def _stamp(value):
    try:
        dt = datetime.fromisoformat(value.replace('Z','+00:00'))
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (ValueError,TypeError,AttributeError,OverflowError):
        return None


def _window(stamp,today):
    dt = _stamp(stamp)
    if dt is None:
        return None
    day = dt.astimezone(goals.ZONE).date()
    if not 0 <= (today-day).days < POLICY_DAYS:
        return None
    return day


def _bounds(column,today):
    return column.between((today-timedelta(days=POLICY_DAYS+1)).isoformat(),
                          (today+timedelta(days=2)).isoformat())


def _event(channel,tag,title,agency,observed,start,days,why,href,link,key,**extra):
    return dict(channel=channel,label=tag,title=title,agency=agency,observed=observed,
                first=start.isoformat(),through=(start+timedelta(days=days-1)).isoformat(),
                rank=1 if channel=='daily' else 2,rule=why,href=href,url=safe_url(link),
                reference=key,**extra)


def _tariffs(conn,today):
    """Use only the existing worker's nonhistorical, current changes, never the baseline."""
    from ..tariff_watch.runtime import MARKETS
    names = {row['num']: row['zh'] for row in fw.directory_context()['countries']}
    names.update({k:v[1] for k,v in MARKETS.items() if k not in names})
    names.pop('000',None)
    I,W = TariffIdea,TariffWatch
    stmt = (select(I.key,I.kind,I.day,I.evidence,I.found,I.product,I.watch,I.status,W.reporter,W.partner,W.hs)
            .join_from(I,W,I.watch==W.key)
            .where(W.enabled.is_(True),I.status.in_(['new','read','selected']),I.superseded_by=='',
                   _bounds(I.found,today)))
    for row in stream(conn,stmt):
        start = _window(row.found,today)
        country,partner = names.get(row.reporter),names.get(row.partner)
        if not start or not country or not re.fullmatch(r'[0-9]{6}',row.hs):
            continue
        ev = unpack(row.evidence,{})
        annual = row.kind in ('annual','wits_revision')
        if not annual and row.kind not in ('action','wto_revision'):
            continue
        batch = ev.get('meta')
        delta = ev.get('delta')
        if (ev.get('historical') is not False or ev.get('date')!=row.day or ev.get('kind')!=row.kind
            or ev.get('source')!=('WITS' if annual else 'WTO–IMF')
            or type(delta) not in (int,float) or abs(delta)>1e9 or not isfinite(delta)
            or (not delta and not row.kind.endswith('revision'))
            or not isinstance(batch,dict) or not re.fullmatch('[a-fA-F0-9]{64}',text(batch.get('sha')))):
            continue
        before,after = ev.get('before'),ev.get('after')
        if any(v is not None and (type(v) not in (int,float) or abs(v)>1e9 or not isfinite(v)) for v in (before,after)):
            continue
        if before is not None and after is not None and abs((after-before)-delta)>1e-6:
            continue
        if annual:
            if not re.fullmatch(r'[12][0-9]{3}',row.day) or int(row.day)>today.year:
                continue
        else:
            try:
                date.fromisoformat(row.day)
            except ValueError:
                continue
        market = country+'进口'+(' · 来源地'+partner if partner else '')
        kind = '年度均值' if annual else '实施记录'
        if row.kind.endswith('revision'):
            kind+='修订'
        why = '年度数据仅提示复核商品范围' if annual else '进口方核对关税文件与日期'
        label = 'TradeView · '+ev['source']
        title = f'{market} · {text(row.product,80)} HS {row.hs} · {row.day} {kind} · {delta:+g} 个百分点'
        href = fw.url('/radar/trade-policy/tariffs',watch=row.watch,tab=row.status)
        e = _event('tariff',label,title,'',row.found,start,POLICY_DAYS,why,href,
                   batch.get('url') or ev.get('reference'),row.key,hs=row.hs,period=row.day,
                   sha=batch['sha'],reporter=row.reporter,partner=row.partner,
                   batch=str(batch.get('batch',''))[:60],line=str(ev.get('line',''))[:24])
        yield country,('trade-scope' if annual else 'trade-doc'),e
        if partner and partner!=country:
            yield partner,'trade-scope',dict(e,rule='贸易伙伴仅核对商品与原产地范围')


def _official(conn,today):
    T = PolicySignal
    stmt = (select(T.key,T.source,T.action,T.topic,T.title,T.observed_at,T.url,T.current_ref,T.effective)
            .where(T.action.in_(('notice','revision')),T.source.in_(ISSUERS),
                   _bounds(T.observed_at,today)).order_by(T.observed_at.desc(),T.key.desc()))
    seen = set()
    for row in stream(conn,stmt):
        day = _window(row.observed_at,today)
        country,agency = ISSUERS[row.source]
        link = safe_url(row.url)
        if not day or not link or not row.current_ref or not text(row.title) or (row.source,link) in seen:
            continue
        seen.add((row.source,link))
        if row.topic not in TOPIC:
            continue
        kind = '原文修订' if row.action=='revision' else '新公告'
        topic = TOPIC[row.topic]
        href = fw.url('/radar/trade-policy',source=row.source,topic=row.topic,
                      start=day.isoformat(),end=day.isoformat())
        e = _event('notice',agency+' · '+kind,text(row.title),agency,row.observed_at,day,POLICY_DAYS,
                   topic+'公告，核对正式文件与日期',href,link,row.key,
                   topic=topic,version=row.current_ref,effective=text(row.effective,32))
        if row.topic=='tariff':
            yield country,'trade-doc',e
        if re.search('报关|通关|豁免|申报',row.title):
            yield country,'trade-process',dict(e,rule='公告标题涉及通关、豁免或申报')
        # Other topics apply only to an explicitly matched local research question.
        yield country,'',dict(e,rule='发布机构与问题关键词匹配')


def _fresh(event,question):
    if not question or not question['confirmed']:
        return True
    checked = _stamp(question['assessed'])
    observed = _stamp(event['observed'])
    if not checked or not observed:
        return False
    if event['channel']=='daily' and checked.astimezone(goals.ZONE).date().isoformat()>event['first']:
        return False
    return observed>checked


def _better(event,previous):
    def order(e):
        return e['rank'],e['first'],e['observed'],e['channel'],e['reference']
    return previous is None or order(event)>order(previous)


def _local(row,event):
    # The issuer supplies the country. Never use a mentioned trade partner as issuer.
    subject = norm(row['subject'])
    description = norm(' '.join([event['agency'],event['topic'],event['title']]))
    # Country alone is insufficient even when a user configured a very broad keyword.
    return any(any(term!=subject for term in group)
               and all(term==subject or _contains(description,term) for term in group)
               for group in planning.groups(row['keywords']))


class Signals:
    """One best current reason per question or required slot, independent of volume."""
    def __init__(self,conn,domain,today,snap,cells,questions):
        self.by_id = {}
        self.by_slot = {}
        self.pending = index.missing(conn,today)
        tables = set(inspect(conn).get_table_names())
        self.tariffs = {TariffIdea.__tablename__,TariffWatch.__tablename__} <= tables
        self.notices = PolicySignal.__tablename__ in tables
        self.days = list(conn.scalars(select(index.X.c.day).where(index.X.c.day.between(
            (today-timedelta(days=index.NEWS_DAYS-1)).isoformat(),today.isoformat())).order_by(index.X.c.day.desc())))
        subjects = {norm(cell['subject']) for cell in cells}
        registered = {q['id']:q for q in questions if norm(q['subject']) in subjects}
        if registered:
            for row,data in index.recent(conn,domain,today,snap):
                q = registered.get(row.question)
                if not q:
                    continue
                e = _event('daily',LABELS[data['kind']],data['title'],'',row.created,
                           date.fromisoformat(row.start),index.NEWS_DAYS,
                           '标题出现变化，命中「'+' + '.join(data['terms'])+'」',
                           fw.url('/wiki/daily',batch=row.id,route='matched',locate=row.item)+'#i'+str(row.item),
                           data['url'],row.event,batch=row.id,source=data['key'])
                if _fresh(e,q) and _better(e,self.by_id.get(q['id'])):
                    self.by_id[q['id']] = e
        local = defaultdict(list)
        builtin = {r[0] for r in fw.TEMPLATES.get(domain,())}
        for q in registered.values():
            if q['code'] not in builtin:
                local[norm(q['subject'])].append(q)
        streams = []
        if domain=='贸易政策' and self.tariffs:
            streams.append(_tariffs(conn,today))
        if self.notices and (domain=='贸易政策' or local):
            streams.append(_official(conn,today))
        for rows in streams:
            for country,slot,e in rows:
                subject = norm(country)
                if subject not in subjects:
                    continue
                if slot:
                    if slot in builtin and _better(e,self.by_slot.get((subject,slot))):
                        self.by_slot[subject,slot] = e
                    continue
                if domain not in ('贸易政策',e['agency']):
                    continue
                for q in local[subject]:
                    if _local(q,e) and _fresh(e,q) and _better(e,self.by_id.get(q['id'])):
                        self.by_id[q['id']] = e

    def get(self,cell,check,q):
        hit = self.by_id.get(check['id'])
        slot = self.by_slot.get((norm(cell['subject']),check['code']))
        if slot and _fresh(slot,q) and _better(slot,hit):
            return slot
        return hit

    def status(self):
        return dict(pending=self.pending,days=self.days,tradeview=self.tariffs,policy=self.notices,
                    news_days=index.NEWS_DAYS,policy_days=POLICY_DAYS)

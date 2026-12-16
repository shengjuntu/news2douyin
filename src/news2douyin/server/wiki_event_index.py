"""Index only event-like hits on named, already registered questions during daily publication."""
from datetime import timedelta
import json
import re

from sqlalchemy import insert, select, update
from ..dedup.normalize import canonicalize_url
from ..storage.wiki_schema import (daily_batch as B, daily_item as I, event_hit as E,
                                  event_index as X, framework_slot as S, question as Q)
from .wiki_claims import digest
from .wiki_core import encode
from .wiki_index import norm
from .wiki_daily_sources import safe_url, stream

NEWS_DAYS = 3
CHANGE = re.compile(
    r'上调|下调|加征|提高|降低|调整|修订|修改|生效|取消|暂停|豁免|恢复|延长|实施|'
    r'发布|宣布|公布|批准|通过|任命|就任|卸任|辞职|接替|改组|撤销|新设|合并|'
    r'收购|出售|增持|减持|停产|投产|减产|增产|停工|罢工|中断|断供|扩产|关停|'
    r'\b(?:rais(?:e[sd]?|ing)|cuts?|impos(?:e[sd]?|ing)|suspends?|announc(?:ed|es)|'
    r'appoint(?:ed|s)|resigns?|takes? effect|approv(?:es|ed)|revis(?:es|ed))\b')
UNCERTAIN = re.compile(
    r'网传|传闻|据传|谣言|辟谣|澄清|否认|未曾|并未|暂未|尚未|未调整|不(?:会|再|予)?(?:上调|下调|加征|调整|提高|降低)|'
    r'可能|预计|考虑|计划|拟|建议|有望|如果|假如|是否|解读|回顾|假设|[?？]|'
    r'\b(?:may|might|could|would|rumou?rs?|denies|not|plans?|proposes?)\b')

# A generic "tariff" word in the roles template is not evidence that duties changed hands.
SPECIFIC = {
    'trade-doc': r'关税|税率|税则|tariff|duties',
    'trade-scope': r'原产地|贸易伙伴|适用范围|税目|税号|商品清单|商品范围',
    'trade-roles': r'负责征收|征收职责|主管机关|征税机关|决定权|权限|职责分工',
    'trade-process': r'申报|通关|豁免|报关',
    'trade-impact': r'价格|运费|需求',
    'gov-leaders': r'任命|就任|辞职|接替|卸任|appoint|resign',
    'gov-agencies': r'改组|新设|合并|撤销|重组|设立',
    'gov-impact': r'改组|新设|合并|撤销|重组|权限',
    'leaders-test': r'人事|任命|就职|接替|卸任|辞职',
}


def _rows(row, slots):
    for hit in json.loads(row.payload)['hits']:
        qid = hit['id']
        source = hit['source']
        title = source['title']
        headline = norm(title)
        if not CHANGE.search(headline) or UNCERTAIN.search(headline):
            continue
        subject = norm(hit['subject'])
        if subject not in headline and subject not in norm(hit['context']):
            continue
        pattern = SPECIFIC.get(slots.get(qid))
        if pattern and not re.search(pattern, headline):
            continue
        if slots.get(qid)=='trade-doc':
            # “甲国对乙国加征关税” is a lead about the issuer's tariff document.
            before,found,_ = headline.partition(subject)
            if (not found or re.search(r'(?:对|针对|自|来自|向|从|涉及|对来自|on |from |against )$',before.rstrip() if not subject.isascii() else before)
                    or CHANGE.search(before)):
                continue
        link = safe_url(source['url'])
        # Use the same key across batches and tracking URLs. Reprocessing an old
        # report must never cause a new priority window to start today.
        identity = canonicalize_url(link) if link else ' '.join(headline.split())
        data = dict(title=title, url=link, kind=source['kind'], key=source['source'],
                    terms=hit['terms'], revision=source.get('revision',0))
        yield dict(item=row.id, question=qid, version=hit['version'], day=row.day,
                   domain=hit['domain'], event=digest(identity), evidence=encode(data))


def publish(conn, day, batch):
    """Same transaction as daily publication. First rerun also covers a v1.4 batch."""
    old = conn.scalar(select(X.c.batch).where(X.c.day==day))
    if old == batch:
        return
    slots = dict(conn.execute(select(S.c.question_id,S.c.code)).all())
    stmt = select(I.c.id,I.c.day,I.c.payload).where(
        I.c.closed==0,I.c.day==day,I.c.route=='matched',I.c.opened>(old or 0))
    pending = []
    for row in stream(conn,stmt):
        pending.extend(_rows(row,slots))
        if len(pending)>=300:
            conn.execute(insert(E),pending)
            pending.clear()
    if pending:
        conn.execute(insert(E),pending)
    if old:
        conn.execute(update(X).where(X.c.day==day).values(batch=batch))
    else:
        conn.execute(insert(X).values(day=day,batch=batch))


def missing(conn,today):
    stmt = (select(B.c.day).outerjoin(X,X.c.day==B.c.day)
            .where(B.c.day.between((today-timedelta(days=NEWS_DAYS-1)).isoformat(),today.isoformat()),
                   X.c.day.is_(None)).distinct().order_by(B.c.day.desc()))
    return list(conn.scalars(stmt))


def recent(conn,domain,today,snap):
    # Seek the first observation by event and question. A closed first version
    # still fixes the age. Only a current item can supply the displayed evidence.
    old = E.alias()
    start = (today-timedelta(days=NEWS_DAYS-1)).isoformat()
    first = (select(old.c.item).where(old.c.event==E.c.event,old.c.question==E.c.question)
             .order_by(old.c.day,old.c.item).limit(1).correlate(E).scalar_subquery())
    original = I.alias()
    observed = B.alias()
    stmt = (select(E.c.item,E.c.question,E.c.event,E.c.evidence,original.c.day.label('start'),B.c.id,observed.c.created)
            .select_from(E.join(I,E.c.item==I.c.id).join(B,I.c.opened==B.c.id)
                         .join(original,original.c.id==first).join(observed,original.c.opened==observed.c.id)
                         .join(Q,(Q.c.id==E.c.question)&(E.c.version==Q.c.version)))
            .where(E.c.domain==domain,E.c.day.between(start,today.isoformat()),I.c.closed==0)
            .order_by(E.c.day,E.c.item))
    for row in stream(conn,stmt):
        if row.start<start:
            continue
        data = json.loads(row.evidence)
        if data['kind']=='wiki':
            doc = snap.docs.get(data['key'])
            if not doc or doc.version!=data['revision'] or doc.actor=='批次撤回':
                continue
        yield row,data

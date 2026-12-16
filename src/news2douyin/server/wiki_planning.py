"""Research questions and a deterministic allocation preview. No worker or remote calls."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import re

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from ..storage.wiki_schema import question as Q
from .wiki_core import clean, encode, now
from .wiki_index import IS_HAN, norm, tokens

LANES = {'base':'基础建设','event':'事件研究','gap':'知识补全','refresh':'更新维护','explore':'探索研究'}
SHARES = {'base':35,'event':30,'gap':20,'refresh':10,'explore':5}
STATES = {'active':'候选','waiting':'等待资料','paused':'已暂停','done':'已完成'}
LABELS = {'selected':'建议开展','deferred':'预算暂缓',**STATES}


def groups(keywords):
    """Comma = alternatives, whitespace = AND within a single page."""
    phrases = []
    for group in re.split('[,，、]',norm(keywords)):
        words = tuple(dict.fromkeys(group.split()))
        if not words:
            continue
        if any(not list(tokens(w)) or len(w)>64 or len(w)<2 or
               (any(len(t)==1 and IS_HAN.match(t) for t in tokens(w))
                and not re.fullmatch(r'[\u3400-\u9fff]{2,}\([\u3400-\u9fff]\)',w))
               for w in words):
            raise ValueError('单个关键词需 2 到 64 字，连续中文至少两个字。')
        phrases.append(words)
    if not 1<=len(phrases)<=8 or sum(map(len,phrases))>16:
        raise ValueError('请填写 1 至 8 组关键词，合计最多 16 个。')
    return phrases


def question_identity(subject,domain,title):
    return sha256(encode([re.sub(r'\s+','',norm(s)).rstrip('?。')
                              for s in (subject,domain,title)]).encode()).hexdigest()


def validate(subject, domain, title, keywords, lane='base', priority=3, level=0, target=2,
             cost=2, reuse=2, urgency=0):
    subject,domain,title,keywords = [clean(x,n) for x,n in
                                   ((subject,80),(domain,80),(title,300),(keywords,240))]
    if not subject or not domain or not title or lane not in LANES:
        raise ValueError('请填写研究对象、领域、问题并选择队列。')
    groups(keywords)
    if not (0<=level<=target<=4 and target and 1<=cost<=100 and 1<=priority<=5
            and 0<=urgency<=5 and 0<=reuse<=5):
        raise ValueError('检查深度、优先级及成本，当前深度不能高于目标。')
    identity = question_identity(subject,domain,title)
    return dict(subject=subject,domain=domain,title=title,keywords=keywords,lane=lane,
                priority=priority,level=level,target=target,cost=cost,reuse=reuse,urgency=urgency,
                identity=identity)


def save(core,fields,key=0,version=0):
    values = validate(**fields)
    stamp = now()
    try:
        with core.engine.begin() as conn:
            if key:
                row = conn.execute(select(Q).where(Q.c.id==key)).mappings().first()
                if not row or row.version!=version:
                    raise FileExistsError()
                if row.keywords!=values['keywords'] and row.state=='waiting':
                    values.update(state='active',since_id=0)
                change(conn,key,version,**values)
                return key
            res=conn.execute(insert(Q).values(**values,state='active',since_id=0,version=1,
                                              updated=stamp,created=stamp))
            return res.inserted_primary_key[0]
    except IntegrityError:
        raise ValueError('同一对象、领域下已有这个问题，请编辑原记录。') from None


def change(conn,key,version,**values):
    if conn.execute(update(Q).where(Q.c.id==key,Q.c.version==version)
                    .values(**values,updated=now(),version=version+1)).rowcount!=1:
        raise FileExistsError('记录已更新，请刷新。')


def matches(snapshot,keywords):
    """Start with the rarest posting. Require exact terms, not just partial bigrams."""
    paths = set()
    for words in groups(keywords):
        terms = {t for word in words for t in tokens(word)}
        rare = min(terms,key=lambda t:len(snapshot.postings.get(t,())))
        candidates = {p for p,_,_ in snapshot.postings.get(rare,())}
        for path in candidates-paths:
            doc = snapshot.docs[path]
            if all(any(word in s for s in doc.fields) or any(word in part.text for part in doc.parts)
                   or (len(word)>48 and word in norm(doc.page.body)) for word in words):
                paths.add(path)
    return sorted((snapshot.docs[p] for p in paths),key=lambda d:-d.version)


def evidence_key(docs):
    return sha256(encode([d.version for d in docs]).encode()).hexdigest()


def transition(core,key,version,state,expected):
    if state not in STATES:
        raise ValueError('未识别的状态。')
    since = 0
    if state=='waiting':
        with core.engine.connect() as conn:
            row = conn.execute(select(Q).where(Q.c.id==key)).mappings().first()
        if not row or row.version!=version:
            raise FileExistsError()
        docs = matches(core.research_index.read(),row.keywords)
        if expected!=evidence_key(docs):
            raise FileExistsError('可用资料有变化，请重新查看。')
        since = max((d.version for d in docs),default=0)
    with core.engine.begin() as conn:
        change(conn,key,version,state=state,since_id=since)


def split_budget(budget):
    if not 1<=budget<=10000:
        raise ValueError('预算范围为 1 到 10000 点。')
    quota = {k:budget*v//100 for k,v in SHARES.items()}
    for k in sorted(SHARES,key=lambda k:-(SHARES[k]*budget%100))[:budget-sum(quota.values())]:
        quota[k]+=1
    return quota


def allocate(rows,budget):
    """Reserve each queue's share first. Lend only leftover units. Never split a task."""
    quota = split_budget(budget)
    used = Counter()
    available = budget
    ranked = sorted((r for r in rows if r['eligible']),
                    key=lambda r:(-r['score'],r['cost'],r['updated'],r['id']))
    order = 0
    for pooled in (False,True):
        for r in ranked:
            lane,cost = r['lane'],r['cost']
            if r.get('order') or cost>available or (not pooled and cost+used[lane]>quota[lane]):
                continue
            available -= cost
            used[lane]+=cost
            order+=1
            r.update(order=order,status='selected',reason='共用余量' if pooled else '队列预算')
    return [dict(lane=k,title=v,weight=SHARES[k],quota=quota[k],used=used[k]) for k,v in LANES.items()]


def assess(q,docs,stamp,coverage=None):
    changes = [d for d in docs if d.version>q.since_id and d.actor!='批次撤回']
    woken = q.state=='waiting' and bool(changes)
    eligible = q.state=='active' or woken
    days = max(0,(stamp-datetime.fromisoformat(q.updated)).days)
    # Preserve the recorded level, but don't score superseded evidence as current.
    level = 0 if coverage=='stale' else q.level
    factors = {
        '战略重要性':5*q.priority,
        '知识缺口':round(20*(q.target-level)/q.target,1),
        '外部变化':3*q.urgency,
        '复用价值':3*q.reuse,
        '资料页数':min(10,len(docs)*4),
        '距上次维护':round(min(days/90,1)*10,1) if q.level else 0,
        '等待时间':round(min(days/30,1)*5,1),
    }
    status = 'deferred' if eligible else q.state
    if not eligible:
        reason = '尚无新的匹配版本' if q.state=='waiting' else '不参与本轮'
    else:
        reason = '剩余预算不足'
    return dict(q,coverage=coverage,eligible=eligible,status=status,reason=reason,days=days,
                woken=woken,new_count=len(changes) if woken else 0,matched=len(docs),
                material_key=evidence_key(docs),evidence=[d.brief() for d in (changes if woken else docs)[:5]],
                factors=factors,score=round(sum(factors.values()),1),order=0,
                next_step='核对现有资料' if docs else '定向补查')


def preview(core,budget=20,stamp=None):
    stamp = stamp or datetime.now(timezone.utc)
    with core.engine.connect() as conn:
        questions=conn.execute(select(Q).order_by(Q.c.id)).mappings().all()
    snap=core.research_index.read()
    from . import wiki_framework as fw
    reviews=fw.review_rows(core,snap)
    rows=[]
    cache={}
    for q in questions:
        if q.keywords not in cache:
            cache[q.keywords] = matches(snap,q.keywords)
        coverage=fw.status(q,reviews.get(q.id),snap)['coverage']
        rows.append(assess(q,cache[q.keywords],stamp,coverage))
    usage=allocate(rows,budget)
    rows.sort(key=lambda r:(not r['eligible'],not r['order'],r['order'],-r['score'],r['id']))
    counts=Counter(r['status'] for r in rows)
    return dict(budget=budget,used=sum(x['used'] for x in usage),count=len(rows),usage=usage,
                selected=counts['selected'],waiting=counts['waiting'],woken=sum(r['woken'] for r in rows),
                deferred=counts['deferred'],stats=snap.info,rows=rows,mode='preview',as_of=stamp.isoformat())

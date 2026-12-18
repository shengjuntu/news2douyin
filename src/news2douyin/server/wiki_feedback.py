"""Result inbox and actual costs. Receiving a report never updates the Wiki."""
from datetime import date
from decimal import Decimal
import json
import re

from sqlalchemy import select,insert,func,update,or_

from ..storage.wiki_schema import feedback as F,feedback_cost as B,feedback_source as U
from . import wiki_dispatch as jobs, wiki_feedback_remote as remote, wiki_claims as claims
from .wiki_core import encode,now

ROOT='/wiki/feedback'
MCP='/mcp/wiki-feedback'
J,L=jobs.J,jobs.L
LABELS={'missing':'待回传','pending':'待裁决','posted':'已过账','gap':'待补证',
        'dismissed':'未采纳','withdrawn':'已撤回','closed':'已结案','expense':'仅对账'}


def scope(service,conn,key):
    j=jobs._find(conn,service.config.mode,key)
    if not j['attempt'] or j['state'] not in jobs.DONE:
        raise ValueError('请先核对派发记录，等待本次运行结束。')
    return j


def spec(j):
    # Both 1.8 and 1.9 end the exact persisted request with one JSON line.
    payload=json.loads(j['payload'])
    data=payload['spec'] if j['operation'].startswith('kp-') else json.loads(payload['input']['text'].rsplit('\n',1)[1])
    if any(data[k]!=j[k] for k in ('subject','domain','title')):
        raise ValueError('派发请求与研究题不一致。')
    return data


def current(conn,j):
    return conn.execute(select(F).where(F.c.operation==j['operation'])).mappings().first()


def brief(f):
    return dict(operation=f['operation'],state=f['state'],fingerprint=f['fingerprint'],
                review_id=f['review_id'],version=f['version'],notice=f['notice'],url=ROOT+'/'+f['job'])


def receive(service,key,attempt,report=None,*,origin='MCP',probe_id=None):
    """A network failure is retryable without keeping a write transaction open."""
    def check(conn):
        j=scope(service,conn,key)
        if j['state']!='completed' or attempt!=j['attempt']:
            raise ValueError('只接收当前已完成尝试的研究报告。')
        if j['operation'].startswith('kp-') and (not probe_id or j['remote']!=probe_id or origin!='KnowledgeProbe'):
            raise ValueError('请从原 KnowledgeProbe 任务核对引文并送审。')
        return j,current(conn,j)

    info={}
    if report is None:
        with service.core.engine.connect() as conn:
            j,f=check(conn)
            if f:
                return brief(f)
        report,info=remote.fetch(service,j)
        origin='RunDesk'
    data=report.model_dump()
    fingerprint=claims.digest(data)
    with jobs._write(service.core) as conn:
        j,f=check(conn)
        if f:
            if f.fingerprint!=fingerprint:
                raise ValueError('该次运行已有另一份报告，不能覆盖。')
            return brief(f)
        for raw in data['findings']:
            if raw['version']:
                try:
                    src=claims.verify(service.core,conn,raw['version'])
                except FileExistsError:
                    raise ValueError('引用版本已失效。请使用当前 Wiki 原文。') from None
                claims.locate_quote(src,raw,'Agent')
        record=dict(job=key,operation=j['operation'],item=j['item'],domain=j['domain'],mode=j['mode'],
            state='pending',created=now(),origin=origin,payload=encode(dict(report=data,info=info)),
            fingerprint=fingerprint,question_id=spec(j)['question_id'] or 0,version=0,review_id=0,
            notice='',audit='[]')
        conn.execute(insert(F).values(**record))
        return brief(record)


def money(micros):
    return format(Decimal(micros)/1000000,'.6f').rstrip('0').rstrip('.') or '0'


def cost(service,key,attempt,currency,amount,receipt,*,origin='MCP'):
    """One final (not incremental) statement per attempt, even if execution failed."""
    if not re.fullmatch(r'[A-Z]{3}',currency) or not re.fullmatch(r'(?:0|[1-9]\d{0,8})(?:\.\d{1,6})?',amount,re.ASCII):
        raise ValueError('请填写三位大写币种和非负金额，最多九位整数与六位小数。')
    receipt=receipt.strip()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_:/.-]{0,159}',receipt):
        raise ValueError('请提供唯一账单明细编号，可用英文、数字、点、冒号、斜线、横线或下划线。')
    micros=int(Decimal(amount)*1000000)
    with jobs._write(service.core) as conn:
        j=jobs._find(conn,service.config.mode,key)
        op=conn.scalar(select(L.c.operation).where(L.c.job==key,L.c.attempt==attempt,
            L.c.attempt>0,L.c.state.in_(jobs.DONE)).order_by(L.c.id.desc()).limit(1))
        if not op:
            raise ValueError('没有已结束的对应尝试，不能记账。')
        prior=conn.execute(select(B).where(B.c.mode==j['mode'],or_(B.c.operation==op,
                          B.c.receipt==receipt))).mappings().all()
        if prior:
            if len(prior)!=1 or any(prior[0][k]!=v for k,v in dict(operation=op,
                            currency=currency,micros=micros,receipt=receipt).items()):
                raise ValueError('已有不同账单或该明细编号已使用。原账单未改动。')
        else:
            conn.execute(insert(B).values(job=key,operation=op,mode=j['mode'],day=j['day'],
                currency=currency,micros=micros,receipt=receipt,origin=origin,created=now()))
        return dict(operation=op,amount=money(micros),currency=currency,duplicate=bool(prior))


def ledger(conn,j):
    items={}
    for r in conn.execute(select(L.c.attempt,L.c.operation,L.c.state).where(L.c.job==j['id'],
            L.c.attempt>0,L.c.state.in_(jobs.DONE)).order_by(L.c.id)).mappings():
        items[r.operation]=dict(r)
    for r in conn.execute(select(B).where(B.c.job==j['id'])).mappings():
        items[r.operation].update(currency=r.currency,amount=money(r.micros),receipt=r.receipt,origin=r.origin)
    return list(items.values())


def queue(service,offset=0,limit=25,state='',day=''):
    mode=service.config.mode
    if day:
        try:
            if date.fromisoformat(day).isoformat()!=day:
                raise ValueError
        except ValueError:
            raise ValueError('派发日无效。') from None
    if state and state not in LABELS and state!='open':
        raise ValueError('无效的结果状态。')
    with service.core.engine.connect() as conn:
        jobs.budget.tasks._snapshot(conn)
        q=select(J.c.id.label('task_id'),J.c.day,J.c.title,J.c.subject,J.c.domain,J.c.attempt,J.c.operation,
                 J.c.state.label('execution'),F.c.state,F.c.notice,F.c.review_id,F.c.version,B.c.currency,B.c.micros
            ).outerjoin(F,F.c.job==J.c.id).outerjoin(B,B.c.operation==J.c.operation).where(
                J.c.mode==mode,J.c.attempt>0,J.c.state.in_(jobs.DONE))
        bills=select(B.c.currency,func.sum(B.c.micros),func.count()).where(B.c.mode==mode)
        attempts=select(func.count(func.distinct(L.c.operation))).select_from(L).join(J,J.c.id==L.c.job).where(
            J.c.mode==mode,L.c.attempt>0,L.c.state.in_(jobs.DONE))
        if day:
            q=q.where(J.c.day==day)
            bills=bills.where(B.c.day==day)
            attempts=attempts.where(J.c.day==day)
        counts={'missing':0,'pending':0}
        for status,execution,n in conn.execute(q.with_only_columns(F.c.state,J.c.state,func.count(),
                    maintain_column_froms=True).group_by(F.c.state,J.c.state)):
            k=status or ('missing' if execution=='completed' else 'expense')
            counts[k]=counts.get(k,0)+n
        counts['open']=conn.scalar(select(func.count()).select_from(q.where(F.c.notice!='').subquery()))
        if state=='open':
            q=q.where(F.c.notice!='')
        elif state=='missing':
            q=q.where(J.c.state=='completed',F.c.job.is_(None))
        elif state=='expense':
            q=q.where(J.c.state!='completed')
        elif state:
            q=q.where(F.c.state==state)
        costs={cur:dict(total=money(m),count=n) for cur,m,n in conn.execute(bills.group_by(B.c.currency))}
        missing=conn.scalar(attempts)-sum(row['count'] for row in costs.values())
        items=[]
        for r in conn.execute(q.order_by(J.c.updated.desc(),J.c.id).limit(limit).offset(offset)).mappings():
            items.append(dict(r,state=r.state or ('missing' if r.execution=='completed' else 'expense'),
                              url=ROOT+'/'+r.task_id,amount=money(r.micros) if r.currency else None))
        return dict(mode=mode,items=items,counts=counts,offset=offset,limit=limit,day=day,state=state,
                    total=counts.get(state,0) if state else sum(counts.values())-counts['open'],costs=costs,missing=missing)


def amend(service,key,token,report,note):
    """Web-only correction before adjudication, preserving the original in the audit."""
    with jobs._write(service.core) as conn:
        j=scope(service,conn,key)
        f=current(conn,j)
        if not f or f.state!='pending' or f.fingerprint!=token:
            raise ValueError('报告已变化或已裁决。')
        data=report.model_dump()
        if claims.digest(data)==token:
            raise ValueError('本次修订未更改内容。')
        audit=json.loads(f.audit)
        if len(audit)>=5:
            raise ValueError('本次报告已修订五次，请通过新任务重新研究。')
        audit.append(dict(action='amend',created=now(),note=claims.explanation(note),before=json.loads(f.payload)))
        conn.execute(update(F).where(F.c.operation==f.operation).values(
            payload=encode(dict(report=data,info=json.loads(f.payload)['info'])),
            fingerprint=claims.digest(data),audit=encode(audit)))

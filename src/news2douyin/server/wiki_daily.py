"""Incremental, immutable daily views over the local radar, focus and Wiki stores."""
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from itertools import islice
import json
import logging
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import threading
import time
from uuid import uuid4

from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from ..storage.wiki_schema import daily_batch as B, daily_item as I, daily_job as J, daily_review as V, daily_suggestion as T
from . import wiki_framework as fw, wiki_goals as goals, wiki_daily_sources as sources
from .wiki_daily_rules import Matcher, Spool
from . import wiki_event_index
from .wiki_core import encode, now
from .wiki_pages import LOCK
from .wiki_claims import verify

LOG=logging.getLogger(__name__)
ROOT='/wiki/daily'
ROUTES={'matched':'匹配已有问题','proposed':'新问题建议','archive':'仅归档'}
TTL=timedelta(minutes=45)
STALE='批次、资料或研究目标已变化，请重新整理后再判断。'


def parse_day(value):
    try:
        day=date.fromisoformat(value) if value else goals.local_day()
        if (value and day.isoformat()!=value) or not date(1979,1,1)<=day<=goals.local_day():
            raise ValueError
        return day
    except ValueError as exc:
        raise ValueError('日期请选择 1979-01-01 至上海今天。') from exc


def latest(conn,day):
    return conn.execute(select(B).where(B.c.day==day).order_by(B.c.id.desc()).limit(1)).mappings().first()


def expired(job):
    return job['state']=='running' and datetime.fromisoformat(job['touched'])<datetime.now(timezone.utc)-TTL


def reserve(core,day,origin='manual',cutoff=''):
    day=parse_day(day).isoformat()
    stamp=now()
    values=dict(day=day,owner=uuid4().hex,state='running',origin=origin,started=stamp,touched=stamp,
                stage='等待整理',count=0,batch=0)
    try:
        with core.engine.begin() as conn:
            old=conn.execute(select(J).where(J.c.day==day).with_for_update()).mappings().first()
            if old:
                if old.state=='running' and not expired(old):
                    return ''
                if origin=='timer' and ((old.state=='done' and old.touched>=cutoff) or
                        (old.state=='failed' and datetime.fromisoformat(old.touched)>
                         datetime.now(timezone.utc)-timedelta(minutes=15))):
                    return ''
                cond=(J.c.day==day,J.c.owner==old.owner,J.c.touched==old.touched)
                if conn.execute(update(J).where(*cond).values(**values)).rowcount!=1:
                    return ''
            else:
                conn.execute(insert(J).values(**values))
    except IntegrityError:
        return ''
    return values['owner']


def _chunks(rows,size=300):
    it=iter(rows)
    while part:=list(islice(it,size)):
        yield part


def _write(conn,day,spool,batch):
    local=spool.db
    local.execute('CREATE TABLE prior (key TEXT PRIMARY KEY,id INTEGER,digest TEXT) WITHOUT ROWID')
    stmt=select(I.c.key,I.c.id,I.c.digest).where(I.c.day==day,I.c.closed==0)
    with conn.execute(stmt.execution_options(yield_per=500)) as result:
        local.executemany('INSERT INTO prior VALUES (?,?,?)',(tuple(row) for row in result))
    removed=added=changed=0
    close=local.execute("""SELECT p.id,r.key FROM prior p LEFT JOIN results r ON r.key=p.key
                           WHERE r.key IS NULL OR r.digest<>p.digest""")
    for rows in _chunks(close):
        ids=[r[0] for r in rows]
        removed+=sum(k is None for i,k in rows)
        conn.execute(update(I).where(I.c.id.in_(ids)).values(closed=batch))
    fresh=local.execute("""SELECT r.key,r.route,r.digest,r.payload,p.id FROM results r
                           LEFT JOIN prior p ON r.key=p.key WHERE p.id IS NULL OR r.digest<>p.digest""")
    for rows in _chunks(fresh,100):
        changes=sum(r[-1] is not None for r in rows)
        changed+=changes
        added+=len(rows)-changes
        conn.execute(insert(I),[dict(key=k,day=day,opened=batch,closed=0,route=route,digest=sig,payload=data)
                               for k,route,sig,data,_ in rows])
        proposed={k:json.loads(data)['hits'] for k,route,_,data,_ in rows if route=='proposed'}
        if proposed:
            ids=conn.execute(select(I.c.id,I.c.key).where(I.c.day==day,I.c.opened==batch,I.c.key.in_(proposed)))
            conn.execute(insert(T),[dict(item=i,proposal=h['proposal']) for i,k in ids for h in proposed[k]])
    return dict(added=added,changed=changed,removed=removed)


def publish(core,day,owner,spool,signature,stats):
    with core.engine.begin() as conn:
        guard=(J.c.day==day,J.c.owner==owner,J.c.state=='running')
        # The conditional update also obtains SQLite's writer lock.
        if conn.execute(update(J).where(*guard).values(touched=now())).rowcount!=1:
            raise FileExistsError('已由另一轮整理接管。')
        origin=conn.scalar(select(J.c.origin).where(*guard))
        previous=latest(conn,day)
        if previous and previous.signature==signature:
            batch=previous.id
            stage='内容无变化，沿用上次批次'
        else:
            batch=conn.execute(insert(B).values(day=day,created=now(),origin=origin,signature=signature,
                               stats='{}')).inserted_primary_key[0]
            stats.update(_write(conn,day,spool,batch))
            conn.execute(update(B).where(B.c.id==batch).values(stats=encode(stats)))
            stage='整理完成'
        wiki_event_index.publish(conn,day,batch)
        conn.execute(update(J).where(*guard).values(state='done',stage=stage,count=stats['total'],
                                                    batch=batch,touched=now()))
        return batch


def run(core,day,owner,*,propagate=False):
    if not owner:
        raise ValueError('本日已有整理任务。')
    last=0
    def tick(stage,count,force=False):
        nonlocal last
        if not force and time.monotonic()-last<10:
            return
        with core.engine.begin() as conn:
            result=conn.execute(update(J).where(J.c.day==day,J.c.owner==owner,J.c.state=='running')
                                 .values(touched=now(),stage=stage,count=count))
            if result.rowcount!=1:
                raise FileExistsError('该任务已过期。')
        last=time.monotonic()

    try:
        selected=parse_day(day)
        stats=dict(total=0,matched=0,proposed=0,archive=0,superseded=0,by_source=Counter())
        tick('读取本地资料',0,True)
        with TemporaryDirectory(prefix='n2d-daily-') as directory:
            spool=Spool(Path(directory)/'day.sqlite')
            with closing(spool.db):
                with core.engine.connect() as conn:
                    postgres=conn.dialect.name=='postgresql'
                    if postgres:
                        conn.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                    elif not conn.connection.driver_connection.in_transaction:
                        conn.exec_driver_sql('BEGIN')
                    matcher=Matcher(conn)
                    for src,body in sources.observations(core,conn,selected,stats):
                        hits=matcher.hits(src['title'],body)
                        spool.append(src,hits)
                        stats['total']+=1
                        stats['by_source'][src['kind']]+=1
                        if postgres and stats['total']%500==0:
                            tick('按规则匹配',stats['total'])
                tick('合并转载',stats['total'],True)
                signature=spool.finish(stats,tick)
                tick('保存批次差异',stats['unique'],True)
                return publish(core,day,owner,spool,signature,stats)
    except Exception:
        LOG.exception('Wiki daily intake failed for %s',day)
        with core.engine.begin() as conn:
            conn.execute(update(J).where(J.c.day==day,J.c.owner==owner,J.c.state=='running')
                         .values(touched=now(),state='failed',stage='整理失败，上个批次已保留。请检查日志并重试。'))
        if propagate:
            raise
        return None


def _live(day,batch):
    return (I.c.day==day,I.c.opened<=batch,or_(I.c.closed==0,I.c.closed>batch))


def _groups(day,batch):
    return (select(T.c.proposal,func.min(T.c.item).label('anchor'),func.count().label('size'))
            .select_from(T.join(I,I.c.id==T.c.item)).where(*_live(day,batch)).group_by(T.c.proposal))


def valid_route(route):
    return not route or route in ROUTES or route=='suggestions' or bool(re.fullmatch('p-[0-9a-f]{64}',route))


def decide(core,batch,item,proposal,choice):
    """Only a live suggestion from the latest day snapshot may create a question."""
    if choice not in ('accept','dismiss'):
        raise ValueError('未知审核操作。')
    try:
        with LOCK, core.engine.begin() as conn:
            if conn.dialect.name=='sqlite' and not conn.connection.driver_connection.in_transaction:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
            if conn.dialect.name=='postgresql':
                conn.exec_driver_sql('LOCK TABLE wiki_country_goal IN SHARE MODE')
            b=conn.execute(select(B).where(B.c.id==batch)).mappings().first()
            if not b:
                raise ValueError('没有这个整理批次。')
            state=conn.scalar(select(J.c.state).where(J.c.day==b.day).with_for_update())
            if state=='running':
                raise FileExistsError('请等当日整理完成再审核。')
            row=conn.execute(select(I).where(I.c.id==item,I.c.day==b.day,I.c.route=='proposed',
                              I.c.closed==0,I.c.opened<=batch)).mappings().first()
            if not row or latest(conn,b.day).id!=batch:
                raise FileExistsError(STALE)
            hit=next((x for x in json.loads(row.payload)['hits'] if x['proposal']==proposal),None)
            if not hit:
                raise ValueError('这条记录没有该提议。')
            anchor=conn.execute(_groups(b.day,batch).where(T.c.proposal==proposal)).one().anchor
            if conn.scalar(select(V.c.choice).where(V.c.item==anchor,V.c.proposal==proposal)):
                raise FileExistsError('该提议已处理。')
            qid=0
            if choice=='accept':
                matcher=Matcher(conn)
                current=matcher.rules.get(proposal)
                if not current or any(hit[k]!=v for k,v in current.items()):
                    raise FileExistsError(STALE)
                src=hit['source']
                if src['kind']=='wiki':
                    body=verify(core,conn,src['revision']).body
                else:
                    if not sources.present(conn,date.fromisoformat(b.day),src):
                        raise FileExistsError(STALE)
                    body=src['excerpt']
                hits=matcher.hits(src['title'],body)
                if proposal not in hits or any('id' in h for h in hits.values()):
                    raise FileExistsError(STALE)
                code,fields=matcher.planned[proposal]
                if fw.insert_questions(conn,[(code,fields)],{})!=1:
                    raise FileExistsError(STALE)
                qid=conn.scalar(select(fw.Q.c.id).where(fw.Q.c.identity==fields['identity']))
            conn.execute(insert(V).values(item=anchor,evidence_item=item,proposal=proposal,choice=choice,question=qid,created=now()))
            return qid
    except IntegrityError as exc:
        raise FileExistsError(STALE) from exc


def read(core,day='',batch=0,route='',start=0,limit=20,locate=0):
    if not valid_route(route):
        raise ValueError('未知分组。')
    with core.engine.connect() as conn:
        selected=conn.execute(select(B).where(B.c.id==batch)).mappings().first() if batch else None
        if batch and not selected:
            raise LookupError('未找到这个整理批次。')
        day=selected.day if selected else parse_day(day).isoformat()
        last=latest(conn,day)
        b=selected or last
        previous=following=None
        if b:
            previous=conn.scalar(select(func.max(B.c.id)).where(B.c.day==day,B.c.id<b.id))
            following=conn.scalar(select(func.min(B.c.id)).where(B.c.day==day,B.c.id>b.id))
        job=conn.execute(select(J).where(J.c.day==day)).mappings().first()
        recent=conn.execute(select(B.c.day,B.c.id,B.c.created,B.c.stats).order_by(B.c.id.desc()).limit(20))
        history=[dict(day=r.day,id=r.id,created=r.created,count=json.loads(r.stats)['unique']) for r in recent]
        stats=json.loads(b.stats) if b else {}
        total=stats.get(route or 'unique',0)
        specific=route[2:] if route.startswith('p-') else ''
        if specific and b:
            group=conn.execute(_groups(day,b.id).where(T.c.proposal==specific)).first()
            total=group.size if group else 0
        if locate:
            if not b or route!='matched':
                raise ValueError('请指定匹配批次。')
            cond=(*_live(day,b.id),I.c.route=='matched')
            key=conn.scalar(select(I.c.key).where(*cond,I.c.id==locate))
            if not key:
                raise LookupError('未在该批次中找到匹配资料。')
            offset=conn.scalar(select(func.count()).select_from(I).where(*cond,I.c.key<key))
            start=offset//limit*limit
        if start>=total:
            start=0
        records=[]
        if b and total:
            group_info={}
            if route=='suggestions':
                keys=conn.execute(_groups(day,b.id).order_by(T.c.proposal).offset(start).limit(limit)).all()
                group_info={r.proposal:r for r in keys}
                examples=conn.execute(select(I).where(I.c.id.in_([r.anchor for r in keys]))).mappings()
                by_id={r.id:r for r in examples}
                hits=[]
                for key in keys:
                    r=by_id[key.anchor]
                    data=json.loads(r.payload)
                    data['hits']=[h for h in data['hits'] if h['proposal']==key.proposal]
                    data['hit_count']=1
                    hits.append((r,data))
            else:
                query=select(I).where(*_live(day,b.id))
                if specific:
                    query=query.join(T,T.c.item==I.c.id).where(T.c.proposal==specific)
                elif route:
                    query=query.where(I.c.route==route)
                query=query.order_by(I.c.route.desc(),I.c.key)
                items=conn.execute(query.offset(start).limit(limit)).mappings()
                hits=[(r,json.loads(r.payload)) for r in items]
                proposals={h['proposal'] for _,data in hits for h in data['hits'] if 'proposal' in h}
                for part in _chunks(proposals):
                    grouped=conn.execute(_groups(day,b.id).where(T.c.proposal.in_(part)))
                    group_info.update({r.proposal:r for r in grouped})
            reviews={}
            for part in _chunks({v.anchor for v in group_info.values()}):
                reviews.update({(r.item,r.proposal):dict(r)
                                for r in conn.execute(select(V).where(V.c.item.in_(part))).mappings()})
            qids={h['id'] for _,data in hits for h in data['hits'] if 'id' in h}
            versions={}
            for part in _chunks(qids):
                versions.update(dict(conn.execute(select(fw.Q.c.id,fw.Q.c.version).where(fw.Q.c.id.in_(part))).all()))
            for r,data in hits:
                for hit in data['hits']:
                    if 'proposal' in hit:
                        info=group_info[hit['proposal']]
                        hit['support']=info.size
                        hit['decision']=reviews.get((info.anchor,hit['proposal']))
                    else:
                        hit['changed']=versions.get(hit['id'])!=hit['version']
                records.append(dict(id=r.id,key=r.key,route=r.route,**data))
        return dict(day=day,batch=b.id if b else 0,latest=last.id if last else 0,created=b.created if b else '',
                    stats=stats,job=dict(state=job.state,stage=job.stage,count=job.count,touched=job.touched,
                        expired=expired(job),batch=job.batch) if job else None,history=history,
                    previous=previous,following=following,route=route,start=start,limit=limit,total=total,
                    items=records,channels=sources.channels(conn))


class DailyWorker:
    """Optional server-side pass for yesterday. Manual runs share the same day lease."""
    def __init__(self,core):
        self.core=core
        self.at=os.getenv('NEWS2DOUYIN_WIKI_DAILY_AT','').strip()
        self.valid=bool(re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',self.at))
        self.halt=threading.Event()
        self.thread=None

    def start(self):
        if self.valid and not self.thread:
            self.halt.clear()
            self.thread=threading.Thread(target=self.loop,daemon=True,name='wiki-daily')
            self.thread.start()

    def stop(self):
        self.halt.set()
        if self.thread:
            self.thread.join(timeout=5)
            if not self.thread.is_alive():
                self.thread=None

    def once(self,clock):
        moment=clock.astimezone(goals.ZONE)
        if not self.valid or moment.strftime('%H:%M')<self.at:
            return
        day=(moment.date()-timedelta(days=1)).isoformat()
        cutoff=datetime.fromisoformat(moment.date().isoformat()+'T'+self.at).replace(tzinfo=goals.ZONE)
        owner=reserve(self.core,day,'timer',cutoff.astimezone(timezone.utc).isoformat())
        if owner:
            return run(self.core,day,owner)

    def loop(self):
        while not self.halt.is_set():
            try:
                self.once(datetime.now(goals.ZONE))
            except Exception:
                LOG.exception('Daily scheduler could not start a batch')
            self.halt.wait(60)

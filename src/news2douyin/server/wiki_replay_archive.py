"""Only the server-side save transaction can freeze a replay frame.

Each day has the same lifetime as the corresponding joint plan. Historical
readers never reconstruct missing data from today's Wiki or a current signal.
"""
from datetime import datetime
from hashlib import sha256
import json
import zlib

from sqlalchemy import delete, insert, select

from ..storage.wiki_schema import budget_day as D, replay_day as R
from . import wiki_goals as goals
from .wiki_budget_rules import settings
from .wiki_core import encode

SCHEMA = 1
# Exclude all allocation results except the original ordering and entering waits.
BASE = ('key','subject','domain','title','slot','slot_order','question_id','version',
        'priority','cost','level','target','state','assessed','due','triggers','reasons',
        'blocked','wake','event','disputes')


def replace(conn,data,stamp,revision,*,clear=False):
    day=data['day']
    conn.execute(delete(R).where(R.c.day==day))
    if clear:
        return
    frame = dict(schema=SCHEMA, day=day, captured=stamp, revision=revision, token=data['token'],
                 params=data['params'], previous=data['previous'],
                 waits={t['key']:t['waits'] for t in data['rows'] if t['waits']},
                 selected=[t['key'] for t in data['rows'] if t['order']],
                 rows=[{k:t[k] for k in BASE if k in t} for t in data['rows']])
    raw=encode(frame).encode('utf-8')
    conn.execute(insert(R).values(day=day,revision=revision,token=data['token'],
                  fingerprint=sha256(raw).hexdigest(),payload=zlib.compress(raw,3)))


def instant(value):
    dt=datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError('缺少时区')
    return dt


def unpack(row,cutoff):
    raw=zlib.decompress(row.payload)
    if sha256(raw).hexdigest()!=row.fingerprint:
        raise ValueError('内容校验失败')
    f=json.loads(raw)
    if (f['schema']!=SCHEMA or f['day']!=row.day or f['captured']!=row.updated or
        f['revision']!=row.revision or f['token']!=row.token or
        row.token!=row.archived_token or row.revision!=row.archived_revision):
        raise ValueError('版本不一致')
    stamp=instant(f['captured'])
    if stamp.astimezone(goals.ZONE).date().isoformat()!=row.day or stamp>cutoff:
        raise ValueError('保存时点无效')
    if f['previous'] and f['previous']>=row.day:
        raise ValueError('错误的前序轮次')
    if settings(**f['params'])!=f['params']:
        raise ValueError('缺少参数')
    seen=set()
    for t in f['rows']:
        if t['key'] in seen or t['cost']<=0:
            raise ValueError('候选异常')
        seen.add(t['key'])
        if t['assessed'] and instant(t['assessed'])>stamp:
            raise ValueError('核对发生在保存之后')
        if 'event' in t:
            event=t['event']
            if instant(event['observed'])>stamp or not event['first']<=row.day<=event['through']:
                raise ValueError('事件未在保存时点生效')
    if not set(f['selected'])<=seen or not f['selected']:
        raise ValueError('入选清单异常')
    f['fingerprint']=row.fingerprint
    return f


def frames(conn,start,end,cutoff):
    # Ordered streaming keeps the decompressed candidate pool bounded to a day.
    stmt=(select(D.c.day,D.c.revision,D.c.token,D.c.updated,
                 R.c.revision.label('archived_revision'),R.c.token.label('archived_token'),
                 R.c.fingerprint,R.c.payload).outerjoin(R,D.c.day==R.c.day)
          .where(D.c.day.between(start,end),D.c.token!='').order_by(D.c.day))
    cursor=conn.execute(stmt.execution_options(yield_per=1))
    try:
        for row in cursor:
            if row.payload is None:
                yield row.day,None,'legacy'
                continue
            try:
                frame=unpack(row,cutoff)
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError,zlib.error):
                yield row.day,None,'invalid'
                continue
            yield row.day,frame,'ready'
    finally:
        cursor.close()


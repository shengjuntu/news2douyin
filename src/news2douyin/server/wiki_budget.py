"""Cross-domain trial using one database snapshot, one budget and one explicit daily save."""
from collections import defaultdict
from datetime import date
import json

from sqlalchemy import insert, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from ..storage.db import is_lock_error
from ..storage.wiki_schema import budget_day as D
from . import wiki_goals as goals, wiki_tasks as tasks
from .wiki_budget_rules import allocate, settings
from . import wiki_replay_archive as archive
from .wiki_claims import digest
from .wiki_core import encode, now
from .wiki_pages import LOCK

ROOT = '/wiki/research-budget'
STALE = '日期、候选、依据或已保存的计划发生了变化。请重新试排后再保存。'


def _read(core,conn,today,options,*,include_pending=False):
    day = today.isoformat()
    current = conn.execute(select(D.c.revision,D.c.token,D.c.settings,D.c.snapshot,D.c.updated)
                           .where(D.c.day==day)).mappings().first()
    prior = conn.execute(select(D.c.day,D.c.settings,D.c.pending)
                         .where(D.c.day<day,D.c.token!='').order_by(D.c.day.desc()).limit(1)).mappings().first()
    latest = current if current and current.token else prior
    params = json.loads(latest.settings) if latest else {}
    params.update({k:v for k,v in options.items() if v is not None})
    params = settings(**params)
    queued = json.loads(prior.pending) if prior else {}
    rules = [r for r in goals.latest(conn) if r['active']]
    groups = defaultdict(list)
    for cell in goals.resolve(rules).values():
        groups[cell['domain']].append(cell)
    snap = core.research_index.read(connection=conn)
    candidates = []
    info = {}
    for domain in sorted(groups):
        scoped,_,info = tasks.candidates(core,conn,domain,groups[domain],today,snap,True)
        candidates.extend(scoped)
    result = allocate(candidates,queued,**params)
    if not include_pending:
        result.pop('pending')
    previous = prior.day if prior else ''
    token = digest([day,params,previous,[(r['series'],r['version']) for r in rules],result['rows']])
    saved = json.loads(current.snapshot) if current and current.token else None
    history = list(conn.scalars(select(D.c.day).where(D.c.day<=day,D.c.token!='')
                                .order_by(D.c.day.desc()).limit(14)))
    result.update(day=day,token=token,revision=current.revision if current else 0,
                  saved=saved,matches=bool(saved and current.token==token),previous=previous,
                  history=history,domains=sorted(groups),subjects=sorted({c['subject'] for g in groups.values() for c in g}),
                  info=snap.info,sources=info)
    return result


def preview(core,**options):
    with core.engine.connect() as conn:
        tasks._snapshot(conn)
        return _read(core,conn,goals.local_day(),options)


def saved_plan(core,day):
    try:
        if date.fromisoformat(day).isoformat()!=day:
            raise ValueError
    except (ValueError,TypeError):
        raise ValueError('日期格式应为年-月-日。') from None
    with core.engine.connect() as conn:
        data = conn.scalar(select(D.c.snapshot).where(D.c.day==day,D.c.token!=''))
    if not data:
        raise LookupError('这一天没有已保存的联合计划。')
    return json.loads(data)


def snapshot(data,stamp,revision):
    return dict(day=data['day'],updated=stamp,revision=revision,token=data['token'],params=data['params'],
                stats=data['stats'],previous=data['previous'],items=[r for r in data['rows'] if r['order']])


def commit(core,token,revision,action='save',**options):
    """Only the final saved version of a day can affect the next saved round."""
    if action not in ('save','clear'):
        raise ValueError('未知预算操作。')
    try:
        with LOCK,core.engine.begin() as conn:
            if conn.dialect.name=='postgresql':
                tasks._snapshot(conn)
                conn.exec_driver_sql('LOCK TABLE wiki_budget_day IN SHARE ROW EXCLUSIVE MODE')
            else:
                tasks._snapshot(conn,write=True)
            data = _read(core,conn,goals.local_day(),options,include_pending=True)
            if data['token']!=token:
                raise FileExistsError(STALE)
            if action=='save' and data['matches']:
                return False
            if action=='clear' and not data['saved']:
                return False
            if data['revision']!=revision:
                raise FileExistsError(STALE)
            day = data['day']
            stamp = now()
            values = dict(revision=revision+1,updated=stamp,settings='{}',pending='{}',snapshot='',token='')
            if action=='save':
                if not data['stats']['selected']:
                    raise ValueError('尚无入选任务，请调整预算或核对任务状态。')
                values.update(settings=encode(data['params']),pending=encode(data['pending']),
                              snapshot=encode(snapshot(data,stamp,revision+1)),token=token)
            if day!=goals.local_day().isoformat():
                raise FileExistsError(STALE)
            if revision:
                if conn.execute(update(D).where(D.c.day==day,D.c.revision==revision).values(**values)).rowcount!=1:
                    raise FileExistsError(STALE)
            else:
                conn.execute(insert(D).values(day=day,**values))
            archive.replace(conn,data,stamp,revision+1,clear=action=='clear')
            return True
    except IntegrityError as exc:
        raise FileExistsError(STALE) from exc
    except DBAPIError as exc:
        if is_lock_error(exc):
            raise FileExistsError(STALE) from exc
        raise

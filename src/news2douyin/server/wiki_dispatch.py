"""One human-approved question per RunDesk task, with durable idempotency and accounting."""
from contextlib import contextmanager
from datetime import datetime,timedelta,timezone
import json
from uuid import uuid4

from sqlalchemy import insert,select,update,func,or_

from ..storage.wiki_schema import dispatch_job as J,dispatch_log as L
from . import wiki_budget as budget,wiki_goals as goals,wiki_dispatch_remote as rd
from .wiki_core import encode,now
from .wiki_pages import LOCK

ROOT='/wiki/dispatch'
MCP='/mcp/wiki-dispatch'
STATES={'ready':'允许领取','sending':'正在提交','queued':'已排队','dispatching':'正在派发',
        'starting':'启动中','running':'运行中','waiting':'等待确认','stopping':'取消中',
        'completed':'已完成','canceled':'已取消','interrupted':'已中断','failed':'失败',
        'uncertain':'待核对','unconfirmed':'远端未确认','expired':'原批准已失效'}
DONE={'completed','canceled','interrupted','failed'}
ACTIVE=set(STATES)-DONE-{'ready','expired'}
RETRY={'failed','interrupted'}
PUBLIC=('id','day','revision','position','lane','item','subject','domain','title','cost','state','attempt',
        'operation','remote','session','run','stop','updated','note','mode')
STALE='计划或候选已变化，请回到联合预算重新试排并保存。'


def _public(job):
    return dict({k:job[k] for k in PUBLIC},label=STATES[job['state']])


def _log(conn,j):
    conn.execute(insert(L).values(job=j['id'],created=j['updated'],
                 **{k:j[k] for k in ('attempt','operation','remote','session','run','state','note')}))


def _change(conn,j,**changes):
    values=dict(changes,updated=now())
    conn.execute(update(J).where(J.c.id==j['id']).values(**values))
    current=dict(j,**values)
    # Identical status polls must not grow the audit trail without bound.
    if any(k not in ('lease','until') and j[k]!=v for k,v in changes.items()):
        _log(conn,current)
    return current


def _find(conn,mode,job_id):
    j=conn.execute(select(J).where(J.c.mode==mode,J.c.id==job_id)).mappings().first()
    if not j:
        raise KeyError('没有该派发任务。')
    return dict(j)


@contextmanager
def _write(core):
    # All writers acquire budget before dispatch. No network call holds either lock.
    with LOCK,core.engine.begin() as conn:
        if conn.dialect.name=='postgresql':
            conn.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            conn.exec_driver_sql('LOCK TABLE wiki_budget_day IN SHARE MODE')
            conn.exec_driver_sql('LOCK TABLE wiki_dispatch_job IN SHARE ROW EXCLUSIVE MODE')
        else:
            budget.tasks._snapshot(conn,write=True)
        yield conn


def _plan(core,conn,day,revision,token):
    today=goals.local_day()
    if today.isoformat()!=day:
        raise ValueError('只能领取或重试上海当日的计划。历史任务仍能核对和取消。')
    live=budget._read(core,conn,today,{})
    if not live['matches'] or live['revision']!=revision or live['token']!=token:
        raise ValueError(STALE)
    return live['saved']


def _usage(conn,mode,day):
    charge=conn.scalar(select(func.sum(J.c.cost*J.c.attempt)).where(J.c.mode==mode,J.c.day==day)) or 0
    busy=conn.scalar(select(func.count()).select_from(J).where(J.c.mode==mode,J.c.state.in_(ACTIVE)))
    return charge,busy


def _operable(conn,mode,item,day,except_id=''):
    q=select(J.c.id).where(J.c.mode==mode,J.c.item==item,J.c.id!=except_id,
                           or_(J.c.state.in_(ACTIVE),(J.c.day==day)&(J.c.attempt>0)))
    if conn.scalar(q.limit(1)):
        raise ValueError('本题已有在途任务或当天已派发。请从原记录核对或重试。')


class Dispatcher:
    def __init__(self,core,config=None,client_factory=rd.RunDeskClient):
        self.core=core
        self.config=config or rd.Config()
        self.client_factory=client_factory

    def _destination(self):
        return self.config.resolve(self.core)

    def board(self,*,day='',job_id='',offset=0):
        cfg=self.config
        today=goals.local_day().isoformat()
        day=day or today
        mode=cfg.mode
        binding=error=destination=''
        if mode!='off':
            try:
                cfg_data,binding=self._destination()
                destination=cfg_data['instance_id']+' / '+cfg_data['workspace_id']
            except ValueError as exc:
                error=str(exc)
        with self.core.engine.connect() as conn:
            budget.tasks._snapshot(conn)
            if job_id:
                day=_find(conn,mode,job_id)['day']
            raw=conn.scalar(select(budget.D.c.snapshot).where(budget.D.c.day==day,budget.D.c.token!=''))
            plan=json.loads(raw) if raw else {}
            cap=min(plan['params']['budget'],cfg.limit) if plan else 0
            spent,active=_usage(conn,mode,day)
            jobs=[]
            logs=[]
            prior=list(conn.scalars(select(J.c.day).where(J.c.mode==mode).distinct().order_by(J.c.day.desc()).limit(30)))
            query=select(J).where(J.c.mode==mode,or_(J.c.day==day,J.c.state.in_(ACTIVE))).order_by(J.c.updated.desc(),J.c.id)
            jobs_by_key={}
            for j in conn.execute(query).mappings():
                linked=bool(plan and day==today==j.day and j.revision==plan['revision'] and j.plan==plan['token'])
                row=_public(j)
                if j.state=='ready' and (not linked or j.binding!=binding):
                    row.update(state='expired',label=STATES['expired'])
                if j.attempt or row['state']=='ready':
                    jobs_by_key[j.item]=row
                jobs.append(row)
            if job_id:
                logs=[dict(r) for r in conn.execute(select(L).where(L.c.job==job_id)
                        .order_by(L.c.id.desc()).limit(100)).mappings()]
        choices=[]
        for t in plan.get('items',[]):
            if t['key'] not in jobs_by_key:
                choices.append({k:t[k] for k in ('key','subject','domain','title','cost','order','lane')})
        if offset>=len(choices):
            offset=0
        return dict(mode=mode,error=cfg.error or error,destination=destination,today=today,day=day,revision=plan.get('revision',0),
                    token=plan.get('token',''),binding=binding,limit=cap,daily_limit=cfg.limit,spent=spent,
                    remaining=max(0,cap-spent),active=active,parallel=cfg.parallel,max_attempts=cfg.attempts,
                    prior=prior,approved=jobs,logs=logs,job_id=job_id,count=len(choices),
                    choices=choices[offset:offset+20],offset=offset,total=len(plan.get('items',[])))

    def approve(self,day,revision,token,binding,keys):
        cfg=self.config
        _,current=self._destination()
        if binding!=current:
            raise ValueError('RunDesk 绑定已变化，请刷新后再批准。')
        if not 1<=len(keys)<=20 or len(set(keys))!=len(keys):
            raise ValueError('一次勾选 1 至 20 道不同的题。')
        with _write(self.core) as conn:
            plan=_plan(self.core,conn,day,revision,token)
            candidates={t['key']:t for t in plan['items']}
            if not set(keys)<=candidates.keys():
                raise ValueError('仅允许批准本版已经入选的题。')
            results=[]
            for key in keys:
                t=candidates[key]
                existing=conn.execute(select(J).where(J.c.mode==cfg.mode,J.c.day==day,J.c.item==key,
                    J.c.revision==revision,J.c.binding==binding,J.c.plan==token,J.c.state!='canceled')).mappings().first()
                if existing:
                    results.append(_public(existing))
                    continue
                _operable(conn,cfg.mode,key,day)
                row=dict(id=uuid4().hex,day=day,revision=revision,plan=token,item=key,mode=cfg.mode,
                         position=t['order'],lane=t['lane'],
                         binding=binding,state='ready',attempt=0,operation='',payload='',remote='',session='',run='',
                         stop=0,lease='',until='',updated=now(),note='已批准，尚未占用点数。',
                         **{k:t[k] for k in ('subject','domain','title','cost')})
                conn.execute(insert(J).values(**row))
                _log(conn,row)
                results.append(_public(row))
            return results

    def listing(self,*,offset=0,limit=25):
        b=self.board()
        rows=[t for t in b['approved'] if t['state']!='expired']
        rows.sort(key=lambda t:(0 if t['state']=='ready' else 1 if t['state'] in ACTIVE else 2,t['position'],t['id']))
        return dict(day=b['day'],mode=b['mode'],spent=b['spent'],remaining=b['remaining'],
                    active=b['active'],parallel=b['parallel'],total=len(rows),items=rows[offset:offset+limit])

    def _reserve(self,conn,j,target,*,prepare=None):
        cfg=self.config
        plan=_plan(self.core,conn,j['day'],j['revision'],j['plan'])
        item=next((x for x in plan['items'] if x['key']==j['item']),None)
        if not item or item['cost']!=j['cost'] or j['cost']<1:
            raise ValueError(STALE)
        _operable(conn,cfg.mode,j['item'],j['day'],j['id'])
        spent,active=_usage(conn,cfg.mode,j['day'])
        cap=min(plan['params']['budget'],cfg.limit)
        if j['attempt']>=cfg.attempts:
            raise ValueError('已达到单题尝试上限。')
        if spent+j['cost']>cap:
            raise ValueError(f"本题需 {j['cost']} 点，今日剩余 {max(0,cap-spent)} 点。")
        if active>=cfg.parallel:
            raise ValueError('在途任务已达并发上限，请先核对状态。')
        attempt=j['attempt']+1
        operation=('kp-' if prepare else 'wiki-')+j['id']+'-'+str(attempt)
        request=prepare(item,operation) if prepare else rd.payload(target,item,operation)
        return dict(operation=operation,attempt=attempt,payload=encode(request),
                    remote='',session='',run='',state='sending',note='已预占点数，记录提交编号和请求。')

    def act(self,action,task_id,attempt):
        if action not in ('claim','sync','retry','cancel'):
            raise ValueError('未知派发操作。')
        mode=self.config.mode
        target,binding=self._destination()
        send=False
        with _write(self.core) as conn:
            j=_find(conn,mode,task_id)
            state=j['state']
            if j['operation'].startswith('kp-'):
                raise ValueError('请从 KnowledgeProbe 详情核对或停止研究。')
            if j['binding']!=binding:
                raise ValueError('连接或凭据已更换。请恢复原绑定核对任务，不会跨凭据重发。')
            if action=='claim' and attempt!=0:
                raise ValueError('领取时尝试号应为 0。')
            if attempt!=j['attempt']:
                if action in ('claim','retry') and attempt<j['attempt']:
                    return _public(j)
                raise ValueError('尝试号已变化，请刷新后操作。')
            if action=='cancel' and (state in DONE or state=='ready'):
                if state=='ready':
                    j=_change(conn,j,state='canceled',stop=1,note='领取前已撤销，不计点。')
                return _public(j)
            if action=='sync' and state not in ACTIVE:
                return _public(j)
            if action=='cancel' and not j['stop']:
                j=_change(conn,j,stop=1,note='已记录取消请求，等待远端确认。')
            if j['lease'] and j['until']>now():
                return _public(j)
            changes={}
            if action=='claim' or (action=='retry' and state in RETRY):
                if (action=='claim' and state!='ready') or j['stop']:
                    raise ValueError('当前状态不能领取或重试。')
                changes=self._reserve(conn,j,target)
                send=True
            elif action=='retry':
                if state not in ('sending','uncertain') or j['remote'] or j['stop']:
                    raise ValueError('任务未明确失败，先按原编号核对。')
                _plan(self.core,conn,j['day'],j['revision'],j['plan'])
                send=True
            if send and j['day']!=goals.local_day().isoformat():
                raise ValueError(STALE)
            lease=uuid4().hex
            until=(datetime.now(timezone.utc)+timedelta(minutes=6)).isoformat()
            j=_change(conn,j,**changes,lease=lease,until=until)
        # Task spec and key are committed before any network I/O.
        try:
            outcome=rd.exchange(self.client_factory(target),mode,j,send)
        except Exception:
            outcome=dict(state='uncertain',note='连接中断，请按原编号核对。')
        with _write(self.core) as conn:
            current=_find(conn,mode,task_id)
            if current['lease']!=lease:
                return _public(current)
            if current['stop'] and outcome['state'] in ACTIVE:
                outcome['note']='取消待确认。请再次核对，不会发起新任务。'
            row=_change(conn,current,**outcome,lease='',until='')
        if not j['stop'] and row['stop'] and row['state'] in ACTIVE and row['remote']:
            return self.act('sync',task_id,row['attempt'])
        return _public(row)


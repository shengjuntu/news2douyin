"""Reproducible, local country research trials. Never create a question or dispatch work."""
from collections import defaultdict
import json

from sqlalchemy import insert, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from ..storage.db import is_lock_error
from ..storage.wiki_schema import research_draft as D, feedback as F
from . import wiki_claims as claims, wiki_framework as fw, wiki_goals as goals, wiki_planning as pl
from .wiki_events import Signals
from .wiki_core import encode, now
from .wiki_index import norm
from .wiki_pages import LOCK

MODES={'depth':'单国纵深','breadth':'跨国横向'}
CHANGED='规划、候选或已保存的清单已变化。请刷新试排后再保存。'
ROOT='/wiki/research-tasks'


def _task_key(subject,domain,code,qid,slot_order):
    identity=code if code and code in slot_order else ('q-'+str(qid) if qid else 'open')
    return claims.digest([norm(subject),domain,identity])


def _candidate(cell,check,q,disputes,snap,cache,slot_order,extra=False):
    subject,domain=cell['subject'],cell['domain']
    qid=check['id']
    target=check['target']
    code=check['code']
    # Unregistered built-ins and their registered counterparts share a key.
    # A custom domain has a single coverage requirement. Additional disagreements
    # are attached to the specific local question.
    key=_task_key(subject,domain,code,qid,slot_order)
    triggers=[]
    reasons=[]
    if disputes:
        triggers.append('conflict')
        reasons.append(f'{len(disputes)} 组主张有分歧')
    if check.get('unbound'):
        reasons.append('同名问题尚未关联到基础题')
        triggers.append('gap')
    elif check['reason']:
        triggers.append('review')
        reasons.append(check['reason']+(' · '+check['due'] if check['due'] else ''))
    elif not extra and not check['met']:
        triggers.append('gap')
        reasons.append('尚未登记' if not q else '缺少有效核对' if not check['level']
                       else f"已核对到 L{check['level']}，还需达到 L{target}")
    blocked=''
    wake=[]
    state=q['state'] if q else 'new'
    if state=='waiting':
        words=q['keywords']
        if words not in cache:
            cache[words]=pl.matches(snap,words)
        wake=[d.version for d in cache[words] if d.version>q['since_id'] and d.actor!='批次撤回']
        if wake:
            reasons.append(f'等到 {len(wake)} 个新版本')
        else:
            blocked='等待资料，尚无新匹配版本'
    elif state=='paused':
        blocked='问题已暂停，需手动恢复'
    elif state=='done':
        blocked='问题已标记完成，需手动重开'
    args=dict(subject=subject,domain=domain)
    if blocked:
        action='查看状态'
        href=fw.url('/wiki/schedule',locate=qid)+'#q'+str(qid)
    elif disputes:
        action='比较主张'
        href=disputes[0]['href']
    elif check.get('unbound'):
        if q['code']:
            action='核对同名题'
            href=f'/wiki/atlas/question/{qid}'
        else:
            action='关联基础题'
            href=fw.url('/wiki/atlas/templates',**args,planned=1,slot=code)
    elif q and q['target']<target:
        action='调整问题目标'
        href=f'/wiki/schedule?edit={qid}#editor'
    elif q:
        action='复核依据' if check['reason'] else '核对资料'
        href=f'/wiki/atlas/question/{qid}'
    elif code:
        action='预填这道题'
        href=fw.url('/wiki/atlas/templates',**args,planned=1,slot=code)
    else:
        action='登记问题'
        href=fw.url('/wiki/schedule',**args,create=1,target=target,priority=cell['priority'])+'#editor'
    title=check['title'] if q or code else f'为{domain}确定一道研究题，核对到 L{target}'
    return dict(key=key,subject=subject,domain=domain,title=title,slot=code,
                question_id=qid,version=q['version'] if q else 0,state=state,
                priority=cell['priority'],cost=q['cost'] if q else target+1,
                target=target,level=check['level'],assessed=check['assessed'],due=check['due'],
                triggers=triggers,reasons=reasons,disputes=disputes,blocked=blocked,
                slot_order=slot_order.get(code,999),supplementary=extra,
                wake=claims.digest(wake) if wake else '',action=action,href=href,
                cell=fw.url('/wiki/country-plan/cell',**args),sources=cell['sources'])


def candidates(core,conn,domain,cells,today,snap,signals):
    grouped=defaultdict(list)
    disputes=defaultdict(list)
    cache={}
    slots={r[0]:i for i,r in enumerate(fw.TEMPLATES.get(domain,()))}
    questions=fw.questions(core,snap,domain=domain,connection=conn)
    events=Signals(conn,domain,today,snap,cells,questions) if signals else None
    for q in questions:
        grouped[norm(q['subject'])].append(q)
    for group in claims.groups(conn,snap,domain=domain):
        if group['state']=='conflict':
            disputes[group['question_id']].append(dict(key=group['key'],token=group['token'],
                alternatives=group['alternatives'],predicate=group['predicate'],
                href='/wiki/claims/group/'+group['key']))
    tasks=[]
    baseline=[]
    # Only human-confirmed, still-open questions. Never scan report bodies.
    follow=defaultdict(list)
    for row in conn.execute(select(F.c.job,F.c.item,F.c.question_id,F.c.notice).where(
            F.c.domain==domain,F.c.notice!='',F.c.state.in_(('posted','gap')))
            .order_by(F.c.created.desc(),F.c.job)).mappings():
        follow[row.item].append(row)
        if row.question_id:
            follow[row.question_id].append(row)

    def add(cell,item,q,extra=False):
        qid=item['id']
        event=events.get(cell,item,q) if events else None
        key=_task_key(cell['subject'],domain,item['code'],qid,slots)
        reminders=follow.get(key,[])
        # A previously empty open-domain task may now have a registered question.
        if not slots and not extra and qid:
            generic=_task_key(cell['subject'],domain,'',0,slots)
            reminders=reminders+[r for r in follow.get(generic,[]) if not r.question_id or r.question_id==qid]
        elif not slots and extra:
            reminders=reminders+[r for r in follow.get(qid,[]) if r.item!=key]
        needed=bool(reminders) or bool(disputes.get(qid)) or (not extra and not item['met'])
        if not needed and not event:
            return
        t=_candidate(cell,item,q,disputes.get(qid,[]),snap,cache,slots,extra=extra)
        if reminders:
            if 'review' not in t['triggers']:
                t['triggers'].append('review')
            t['reasons'].append(f"待补证 {len(reminders)} 项 · "+reminders[0].notice)
            t['wake']=claims.digest([t['wake'],[r.job for r in reminders]])
            if not t['blocked'] and not disputes.get(qid):
                t.update(action='查看未决问题',href='/wiki/feedback/'+reminders[0].job)
        if needed:
            baseline.append(t)
        if event:
            t=dict(t,event=event,triggers=t['triggers']+['event'],
                   reasons=t['reasons']+['事件复核至 '+event['through']])
            if not needed and not t['blocked']:
                t['action']='复核依据'
        tasks.append(t)
    for cell in cells:
        qs=grouped[norm(cell['subject'])]
        by_id={q['id']:q for q in qs}
        checked=goals.assess(cell,qs,today)
        seen=set()
        existing={q['identity']:q for q in qs if q['code'] not in slots}
        for item in checked['checks']:
            # Reuse the same identity check as template registration. An
            # unbound local question must not be billed twice or unpaused.
            if not item['id'] and item['code'] and existing:
                identity=pl.question_identity(cell['subject'],domain,item['title'])
                local=existing.get(identity)
                if local:
                    item=dict(item,id=local['id'],unbound=True)
            qid=item['id']
            seen.add(qid)
            add(cell,item,by_id.get(qid))
        # A local research question can disagree even when the core goal is met.
        for q in qs:
            if q['id'] in seen:
                continue
            # Explicitly registered local questions can receive a cue. Built-in
            # questions above this country's planning depth stay out of scope.
            if q['id'] not in follow and q['id'] not in disputes and (q['code'] in slots or not events or q['id'] not in events.by_id):
                continue
            level,due,reason=goals._evidence(q,cell['days'],today)
            item=dict(id=q['id'],title=q['title'],code=q['code'] or '',target=q['target'],
                      assessed=q['assessed'],level=level,due=due,reason=reason)
            add(cell,item,q,extra=True)
    return tasks,baseline,events.status() if events else {}


def _need(t):
    if t['disputes']:
        return 0
    if t.get('event'):
        return 3-t['event']['rank']
    return 3 if 'review' in t['triggers'] else 4


def _order(t):
    return (_need(t),t['target'],t['slot_order'],t['due'] or '9999',t['cost'],t['key'])


def _allocate(tasks,mode,focus,budget):
    # Round numbers count eligible candidates only. A paused question cannot
    # consume a country's first turn. Scope and budget are per alternative.
    rounds=defaultdict(int)
    ranked=[]
    for t in sorted(tasks,key=_order):
        subject=t['subject']
        blocked=t['blocked']
        if mode=='depth' and subject!=focus:
            blocked='本方案只研究'+focus
        if not blocked:
            rounds[subject]+=1
        turn=rounds[subject]
        if mode=='breadth':
            rank=(turn,_need(t),t['target'],t['slot_order'],-t['priority'],t['cost'],subject,t['key'])
        else:
            rank=_order(t)
        ranked.append(((bool(blocked),rank),t,blocked,turn))
    rows=[]
    used=selected=0
    nations=set()
    for _,t,blocked,turn in sorted(ranked,key=lambda entry:entry[0]):
        room=budget-used
        order=0
        if blocked:
            why=blocked
        elif t['cost']>room:
            why=f"还剩 {room} 点，需要 {t['cost']} 点"
        else:
            used+=t['cost']
            nations.add(t['subject'])
            selected+=1
            order=selected
            basis=('分歧待裁决','政策复核','事件复核','复核优先',f"补到 L{t['target']}")[_need(t)]
            why=(f"第 {turn} 轮 · P{t['priority']}" if mode=='breadth' else focus+'纵深')+' · '+basis
        rows.append(dict(key=t['key'],order=order,why=why,remaining=budget-used,
                         status='selected' if order else 'blocked' if blocked else 'budget'))
    rows.sort(key=lambda r:not r['order'])
    return dict(mode=mode,label=MODES[mode],used=used,remaining=budget-used,selected=selected,
                deferred=len(rows)-selected,countries=len(nations),rows=rows)


def _read(core,conn,*,domain='',subject='',group='',budget=9,today=None,signals=True):
    if not 1<=budget<=10000:
        raise ValueError('预算范围为 1 至 10000 点。')
    today=today or goals.local_day()
    rules=[r for r in goals.latest(conn) if r['active']]
    priorities=defaultdict(int)
    for r in rules:
        priorities[r['domain']]=max(priorities[r['domain']],r['priority'])
    domains=sorted(priorities,key=lambda d:(-priorities[d],d))
    stored=conn.execute(select(D.c.domain).where(D.c.payload!='').order_by(D.c.domain)).scalars().all()
    domains.extend(d for d in stored if d not in domains)
    domain=domain or (domains[0] if domains else '')
    if domain and domain not in domains:
        raise ValueError('该领域没有有效规划或保存的清单。')
    rules=[r for r in rules if r['domain']==domain]
    groups={r['series']:r['label'] for r in rules if r['scope']=='group'}
    if group and group not in groups:
        raise ValueError('该国家组已变更，请重选。')
    all_cells=sorted(goals.resolve(rules).values(),key=lambda c:(-c['priority'],-c['target'],c['subject']))
    members={'':[c['subject'] for c in all_cells]}
    for c in all_cells:
        for key in c['sources']:
            if key in groups:
                members.setdefault(key,[]).append(c['subject'])
    cells=[c for c in all_cells if not group or group in c['sources']]
    names={norm(c['subject']):c['subject'] for c in cells}
    if subject and norm(subject) not in names:
        raise ValueError('请选择本领域和国家组内的研究对象。')
    row=conn.execute(select(D).where(D.c.domain==domain)).mappings().first()
    draft=json.loads(row.payload) if row and row.payload else None
    snap=core.research_index.read(connection=conn)
    tasks,baseline,status=candidates(core,conn,domain,cells,today,snap,signals) if cells else ([],[],{})
    tasks.sort(key=lambda t:(-t['priority'],_order(t),t['subject']))
    focus=names.get(norm(subject)) or next((t['subject'] for t in tasks if not t['blocked']),
                                          next(iter(names.values()),''))
    params=dict(domain=domain,subject=focus,budget=budget,group=group)
    plans={mode:_allocate(tasks,mode,focus,budget) for mode in MODES}
    if not signals:
        params['signals']=0
    active=sum('event' in t for t in tasks)
    impact=dict(enabled=bool(signals),active=active,changes={},**status)
    if active:
        # Keep the same country, scope and budget in the comparison.
        for mode,plan in plans.items():
            previous=_allocate(baseline,mode,focus,budget)
            before={r['key']:r['order'] for r in previous['rows']}
            changed=0
            for r in plan['rows']:
                old=before.get(r['key'])
                if r['order']!=(old or 0):
                    changed+=1
                r['original_order']=old
            impact['changes'][mode]=changed
    fingerprint=claims.digest([params,[(r['series'],r['version']) for r in rules],tasks,plans])
    return dict(params=params,date=today.isoformat(),domains=domains,subjects=list(names.values()),groups=groups,members=members,
                tasks=tasks,plans=plans,token=fingerprint,revision=row.revision if row else 0,draft=draft,
                draft_matches=bool(draft and draft['token']==fingerprint),updated=row.updated if draft else '',
                info=snap.info,impact=impact)


def _snapshot(conn,write=False):
    # Use one database snapshot for goals, questions, decisions and Wiki heads.
    if conn.dialect.name=='postgresql':
        conn.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        if write:
            conn.exec_driver_sql('LOCK TABLE wiki_research_draft IN SHARE ROW EXCLUSIVE MODE')
    elif conn.dialect.name=='sqlite' and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql('BEGIN IMMEDIATE' if write else 'BEGIN')


def preview(core,**params):
    with core.engine.connect() as conn:
        _snapshot(conn)
        return _read(core,conn,**params)


def save(core,mode,token,revision,**params):
    if mode not in MODES and mode!='clear':
        raise ValueError('未知试排策略。')
    try:
        with LOCK, core.engine.begin() as conn:
            _snapshot(conn,write=True)
            try:
                result=_read(core,conn,**params)
            except ValueError as exc:
                raise FileExistsError(CHANGED) from exc
            if token!=result['token'] or not result['params']['domain']:
                raise FileExistsError(CHANGED)
            previous=result['draft']
            payload=''
            if mode!='clear':
                plan=result['plans'][mode]
                if not plan['selected']:
                    raise ValueError('本方案没有入选任务。')
                if result['draft_matches'] and previous['mode']==mode:
                    return False
                lookup={t['key']:t for t in result['tasks']}
                chosen=[dict(lookup[r['key']],order=r['order'],why=r['why']) for r in plan['rows'] if r['order']]
                payload=encode(dict(mode=mode,params=result['params'],token=token,items=chosen,
                                    used=plan['used'],date=result['date']))
            elif not previous:
                return False
            if revision!=result['revision']:
                raise FileExistsError(CHANGED)
            values=dict(revision=revision+1,payload=payload,updated=now())
            domain=result['params']['domain']
            if revision:
                if conn.execute(update(D).where(D.c.domain==domain,D.c.revision==revision)
                                .values(**values)).rowcount!=1:
                    raise FileExistsError(CHANGED)
            else:
                conn.execute(insert(D).values(domain=domain,**values))
            return True
    except IntegrityError as exc:
        raise FileExistsError(CHANGED) from exc
    except DBAPIError as exc:
        if is_lock_error(exc):
            raise FileExistsError(CHANGED) from exc
        raise

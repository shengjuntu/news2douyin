"""Country planning. Rules describe desired coverage, never create work or change evidence."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json

from sqlalchemy import func, insert, select
from sqlalchemy.exc import IntegrityError

from ..storage.wiki_schema import country_goal as G
from . import wiki_framework as fw
from .countries import directory_context
from .wiki_claims import digest
from .wiki_core import clean, encode, now
from .wiki_index import norm
from .wiki_pages import LOCK

ZONE=ZoneInfo('Asia/Shanghai')
SCOPES={'group':'跨国共同目标','focus':'单国重点','directory':'目录全部国家和地区'}
LABELS={'unplanned':'未规划','empty':'未研究','pending':'待核对','partial':'有缺口',
        'review':'需复核','met':'已达标'}
ORDER={'review':0,'empty':1,'pending':2,'partial':3,'met':4,'unplanned':5}
CONFLICT='规划已变化，请刷新页面并重新预览。'
DOMAINS=('政要关系','政府机构','工业体系','媒体关系','贸易政策')


def local_day():
    return datetime.now(ZONE).date()


def directory():
    return [r['zh'] for r in directory_context()['countries']]


def _row(r):
    return dict(r,members=json.loads(r.members))


def latest(conn):
    keys=select(func.max(G.c.id)).group_by(G.c.series)
    return [_row(r) for r in conn.execute(select(G).where(G.c.id.in_(keys)).order_by(G.c.id.desc())).mappings()]


def history(core,series):
    with core.engine.connect() as conn:
        return [_row(r) for r in conn.execute(select(G).where(G.c.series==series)
                                          .order_by(G.c.version.desc())).mappings()]


def audience(r):
    return directory() if r['scope']=='directory' else r['members']


def _rule(scope,domain,subjects,label,target,priority,days,note):
    domain=clean(domain,80)
    label=clean(label,80)
    note=note.strip()
    if not domain or scope not in SCOPES or len(note)>1200 or '\x00' in note:
        raise ValueError('请选择范围并填写领域，说明不超过 1200 字。')
    if not (1<=target<=4 and 1<=priority<=5 and 1<=days<=3650):
        raise ValueError('请核对目标深度、优先级和 1 至 3650 天的复核周期。')
    members=[] if scope=='directory' else fw.subject_names(subjects,limit=250)
    if scope=='directory':
        label='全部国家和地区'
    elif scope=='focus':
        if len(members)!=1:
            raise ValueError('单国重点每次只能设置一个对象。')
        label=members[0]
    elif not label or len(members)<2:
        raise ValueError('请填写组名，并选择至少两个不同的研究对象。')
    return dict(series=digest([scope,domain,norm(label)]),scope=scope,domain=domain,
                label=label,members=members,target=target,priority=priority,days=days,
                note=note,active=1)


def resolve(rules):
    """The union of minima is independent of creation order."""
    cells={}
    for rule in rules:
        if not rule['active']:
            continue
        for subject in audience(rule):
            k=(norm(subject),rule['domain'])
            item=cells.setdefault(k,dict(subject=subject,domain=rule['domain'],priority=0,
                                         target=0,days=3651,sources=[]))
            item['target']=max(item['target'],rule['target'])
            item['priority']=max(item['priority'],rule['priority'])
            item['days']=min(item['days'],rule['days'])
            item['sources'].append(rule['series'])
    return cells


def _change(rules,*,scope='',domain='',subjects='',label='',target=1,priority=3,days=90,
            note='',series='',version=0,action='save'):
    by_id={r['series']:r for r in rules}
    old=by_id.get(series)
    if series and (not old or old['version']!=version):
        raise FileExistsError(CONFLICT)
    if action=='save':
        row=_rule(scope,domain,subjects,label,target,priority,days,note)
        if series and row['series']!=series:
            raise ValueError('修改时不能更换范围、名称或领域，请另建目标。')
        if not series and row['series'] in by_id:
            raise FileExistsError('已存在同名规划，请从规划记录打开修改或恢复。')
    elif action in ('retire','restore') and old:
        if old['active']!=int(action=='retire'):
            raise FileExistsError(CONFLICT)
        row={k:v for k,v in old.items() if k not in ('id','version','created')}
        row['active']=int(action=='restore')
        note=note.strip()
        if len(note)>1200 or '\x00' in note:
            raise ValueError('说明最多 1200 字。')
        row['note']=note or ('恢复目标' if row['active'] else '撤销目标')
    else:
        raise ValueError('无效的规划操作。')
    row['version']=1 if not old else old['version']+1
    same_domain=[r for r in rules if r['domain']==row['domain'] and r['active']]
    before=resolve(same_domain)
    after=resolve([r for r in same_domain if r['series']!=row['series']]+[row])
    names={norm(n):n for rule in (old,row) if rule for n in audience(rule)}
    changes=[]
    for code,name in names.items():
        key=(code,row['domain'])
        a,b=before.get(key),after.get(key)
        differs=not (a and b and all(a[k]==b[k] for k in ('target','priority','days')))
        changes.append(dict(subject=name,before=a,after=b,changed=differs))
    token=digest([action,row,[(r['series'],r['version']) for r in same_domain],changes])
    return dict(row=row,token=token,changes=changes,action=action,
                changed=sum(c['changed'] for c in changes),old=old)


def preview(core,**data):
    with core.engine.connect() as conn:
        return _change(latest(conn),**data)


def commit(core,token,**data):
    try:
        with LOCK, core.engine.begin() as conn:
            if conn.dialect.name=='postgresql':
                # Coordinates first writes as well as updates from other web workers.
                conn.exec_driver_sql('LOCK TABLE wiki_country_goal IN SHARE ROW EXCLUSIVE MODE')
            trial=_change(latest(conn),**data)
            if token!=trial['token']:
                raise FileExistsError(CONFLICT)
            row=trial['row']
            conn.execute(insert(G).values(**dict(row,members=encode(row['members'])),created=now()))
            return row['series']
    except IntegrityError as exc:
        raise FileExistsError(CONFLICT) from exc


def _evidence(q,days,today):
    """Return fresh depth, next check date, and an explanation when review is due."""
    if q['coverage']=='stale':
        return 0,'','问题、依据或裁决已变更'
    if not q['confirmed']:
        return 0,'',''
    try:
        stamp=datetime.fromisoformat(q['assessed'].replace('Z','+00:00'))
        if stamp.tzinfo is None:
            raise ValueError
        checked=stamp.astimezone(ZONE).date()
        if checked>today:
            raise ValueError
        due=checked+timedelta(days=days)
    except (ValueError,TypeError,OverflowError):
        return 0,'','核对日期异常'
    if due<=today:
        return 0,due.isoformat(),'复核周期已到'
    return q['confirmed'],due.isoformat(),''


def assess(goal,questions,today):
    """A fixed domain requires the core questions through L. Other questions remain
    supplementary. For an open domain require one independently verified answer at L.
    """
    required=[(code,n,title) for code,n,title,_ in fw.TEMPLATES.get(goal['domain'],())
              if n<=goal['target']]
    review={q['id']:_evidence(q,goal['days'],today) for q in questions}
    slots={q['code']:q for q in questions if q['code']}
    def item(q,n,title,code):
        level,due,reason=review[q['id']] if q else (0,'','')
        return dict(id=q['id'] if q else 0,title=q['title'] if q else title,code=code,
                    target=n,level=level,due=due,reason=reason,met=level>=n,
                    local_target=q['target'] if q else None,assessed=q['assessed'] if q else '')
    if required:
        checks=[item(slots.get(code),n,title,code) for code,n,title in required]
    else:
        # Pick the most complete, latest valid answer. If none are current,
        # prefer a due answer over an unrelated blank question.
        best=max(questions,key=lambda q:(review[q['id']][0],bool(review[q['id']][2]),
                                         q['assessed'],q['id']),default=None)
        checks=[item(best,goal['target'],'至少一题有达到目标深度的有效核对记录','')]
    covered=sum(r['met'] for r in checks)
    stale=sum(bool(r['reason']) for r in checks)
    gap=sum(not r['id'] for r in checks)
    due=min((r['due'] for r in checks if r['due']),default='')
    if stale:
        state='review'
    elif covered==len(checks):
        state='met'
    elif any(r['level'] for r in checks):
        state='partial'
    elif any(r['id'] for r in checks):
        state='pending'
    else:
        state='empty'
    return dict(goal,state=state,covered=covered,total=len(checks),review=stale,checks=checks,
                registered=len(questions),unregistered=gap,due=due)


def board(core,*,today=None):
    today=today or local_day()
    with core.engine.connect() as conn:
        rules=latest(conn)
    goals=resolve(rules)
    snap=core.research_index.read()
    grouped=defaultdict(list)
    for q in fw.questions(core,snap):
        grouped[(norm(q['subject']),q['domain'])].append(q)
    cells={k:assess(goal,grouped[k],today) for k,goal in goals.items()}
    for key,qs in grouped.items():
        if key not in cells:
            cells[key]=blank(qs[0]['subject'],qs[0]['domain'],len(qs))
    current={norm(c['subject']):c['subject'] for c in cells.values()}
    subjects={norm(n):n for n in directory()}
    subjects.update(current)
    domains=list(dict.fromkeys([*DOMAINS,*(c['domain'] for c in cells.values()),*fw.templates_for(core)]))
    return dict(cells=cells,subjects=subjects,current=current,domains=domains,rules=rules,
                date=today.isoformat(),info=snap.info)


def blank(subject,domain,count=0):
    return dict(subject=subject,domain=domain,state='unplanned',priority=0,registered=count,
                target=0,days=0,due='',sources=[],checks=[],review=0,covered=0,total=0,unregistered=0)


def rank(c):
    # Completed maintenance must not crowd out open work, even at P5.
    return (c['state'] in ('met','unplanned'),-c['priority'],ORDER[c['state']],
            c['due'] or '9999-12-31',c['subject'],c['domain'])


def matrix(model,search='',domain='',state='',show_all=False):
    if domain and domain not in model['domains']:
        raise ValueError('未知领域。')
    if state and state not in LABELS:
        raise ValueError('未知状态。')
    columns=[domain] if domain else model['domains']
    names=model['subjects'] if show_all or search.strip() or state=='unplanned' else model['current']
    rows=[]
    counts=Counter()
    for code,name in names.items():
        if norm(search.strip()) not in code:
            continue
        cells=[model['cells'].get((code,d)) or blank(name,d) for d in columns]
        counts.update(c['state'] for c in cells)
        visible=[c for c in cells if not state or c['state']==state]
        if visible:
            rows.append(dict(subject=name,cells=cells,best=min(visible,key=rank)))
    rows.sort(key=lambda r:rank(r['best']))
    return dict(rows=rows,columns=columns,counts=counts,planned=sum(counts.values())-counts['unplanned'])

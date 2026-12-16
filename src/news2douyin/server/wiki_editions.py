"""Cross-object trials of a human proposal. Only the explicit 'apply' action
creates questions. Publishing an edition never changes an existing question.
"""
from collections import Counter
import json

from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError

from . import wiki_framework as fw, wiki_planning as planning
from .wiki_framework import B, E, P, Q, S
from .wiki_claims import digest, explanation
from .wiki_core import encode, now
from .wiki_index import norm
from .wiki_pages import LOCK

ACTIONS={'publish':'首次发布','revise':'修订','rollback':'回退','pause':'停用','restore':'恢复',
         'legacy':'原版采纳','use':'当前版本','dismiss':'仅保留本地问题'}
CHANGED='模板、问题或对应的资料已经变化，请重新试填。'


def _spec(row):
    return {field:row[field] for field in ('title','terms','target')}


def _history(conn,p):
    records=[dict(r,trial=json.loads(r.trial)) for r in conn.execute(
        select(E).where(E.c.proposal_id==p.id).order_by(E.c.number.desc())).mappings()]
    if not records and p.state=='accepted':
        records.append(dict(proposal_id=p.id,number=1,action='legacy',origin=0,**_spec(p),
                            created=p.decided,note=p.note,trial={}))
    return records


def _candidate(conn,p,q,history,mode,origin,title,terms,target):
    change=_spec(p)
    if mode=='revise' and p.state=='accepted':
        title,terms,_=fw.validate_template(q.subject,p.domain,title,terms)
        if not 1<=target<=4:
            raise ValueError('目标深度应为 L1 至 L4。')
        change=dict(title=title,terms=terms,target=target)
        if change==_spec(p):
            raise ValueError('内容没有变化，请修改问题、关键词或目标深度后再试填。')
    elif mode in ('rollback','restore') and p.state in ('accepted','paused'):
        old=next((v for v in history if v['number']==origin and v['action']!='pause'),None)
        if not old or (p.state=='paused')!=(mode=='restore'):
            raise ValueError('请选择本模板的有效历史版本。')
        change=_spec(old)
        if p.state=='accepted' and change==_spec(p):
            raise ValueError('所选历史内容与当前版本相同。')
    elif (mode,p.state) not in {('publish','pending'),('pause','accepted'),
                               ('use','accepted'),('paused','paused'),('dismiss','dismissed')}:
        raise FileExistsError(CHANGED)
    if mode not in ('rollback','restore') and origin:
        raise ValueError('只有回退或恢复才需要指定历史版本。')
    if mode in ('revise','rollback','restore','publish'):
        identity=fw.template_fields('示例对象',p.domain,**change)['identity']
        if conn.scalar(select(P.c.id).where(P.c.active_key==identity,P.c.id!=p.id)):
            raise ValueError('同领域已有同名提议或模板，请先处理重名。')
    return change


def _sample(doc,terms,subject):
    """Prefer a sentence naming both the country and term over a matching heading."""
    words=norm(terms).split()
    country=norm(subject)
    excerpt=''
    best=0
    for part in doc.parts:
        if not any(w in part.text for w in words):
            continue
        for line in doc.page.body[part.start:part.end].splitlines():
            text=norm(line)
            pos=min((text.index(w) for w in words if w in text),default=-1)
            if pos<0:
                continue
            score=1+int(not line.lstrip().startswith('#'))+2*int(country in text)
            if score>best:
                start=max(0,pos-40)
                excerpt=('…' if start else '')+line[start:start+128].strip()+('…' if start+128<len(line) else '')
                best=score
                if score==4:
                    break
        if best==4:
            break
    return dict(doc.brief(),excerpt=excerpt)


def _trial(conn,snap,key,subjects='',mode='',origin=0,title='',terms='',target=0,*,lock=False):
    stmt=select(P).where(P.c.id==key)
    p=conn.execute(stmt.with_for_update() if lock else stmt).mappings().first()
    if not p:
        raise KeyError(key)
    q=conn.execute(select(Q).where(Q.c.id==p.question_id)).mappings().first()
    if not q:
        raise FileExistsError('已找不到最初的本地问题。')
    history=_history(conn,p)
    number=history[0]['number'] if history else 0
    code=f'local-{key}'
    mode=mode or {'accepted':'use','pending':'publish','paused':'paused','dismissed':'dismiss'}[p.state]
    candidate=_candidate(conn,p,q,history,mode,origin,title,terms,target)
    if not subjects.strip():
        others=conn.scalars(select(Q.c.subject).where(Q.c.domain==p.domain,Q.c.subject!=q.subject)
                             .group_by(Q.c.subject).order_by(func.min(Q.c.id)).limit(2)).all()
        subjects='，'.join([q.subject,*others])
    names=fw.subject_names(subjects)
    # A trial shares the actual keyword compiler and posting list lookup. Only
    # matched pages enter its fingerprint, so unrelated imports cannot block it.
    params=[fw.template_fields(name,p.domain,**candidate) for name in names]
    bound=conn.execute(select(Q.c.id,Q.c.subject,Q.c.domain,Q.c.title,Q.c.version,B.c.number)
                       .join(S,S.c.question_id==Q.c.id).outerjoin(B,B.c.question_id==Q.c.id)
                       .where(S.c.code==code).order_by(Q.c.id)).mappings().all()
    slots={norm(r.subject):r for r in bound if r.domain==p.domain}
    exact={r.identity:r for r in conn.execute(select(Q.c.id,Q.c.subject,Q.c.title,Q.c.identity,Q.c.version)
                      .where(Q.c.identity.in_([f['identity'] for f in params]))).mappings()}
    rows=[]
    summary=[]
    counts=Counter()
    matched_versions=[]
    pending=mode in ('pause','paused','dismiss')
    for f in params:
        name=f['subject']
        slot=slots.get(norm(name))
        existing=slot or exact.get(f['identity'])
        keep='保留已建问题' if slot else '保留同名问题' if existing else '不建题' if pending else '可新建'
        hits=planning.matches(snap,f['keywords'])
        prior=hits
        if mode in ('revise','rollback','restore') and p.terms!=candidate['terms']:
            prior=planning.matches(snap,fw.template_fields(name,p.domain,**_spec(p))['keywords'])
        new_ids={d.version for d in hits}
        old_ids={d.version for d in prior}
        counts.update(new_ids)
        matched_versions.append(new_ids)
        report=dict(name=name,count=len(hits),added=len(new_ids-old_ids),lost=len(old_ids-new_ids),
                    old=len(prior),effect=keep,existing=existing.id if existing else 0,
                    version=existing.version if existing else 0,
                    evidence=planning.evidence_key(hits),previous=planning.evidence_key(prior),
                    examples=[d.version for d in hits[:3]])
        summary.append(report)
        rows.append(dict(report,fields=f,question=existing,can_add=not pending and not existing,
                         samples=[_sample(doc,candidate['terms'],name) for doc in hits[:3]],
                         lost_pages=[d.brief() for d in prior if d.version not in new_ids][:3]))
    for row,report,ids in zip(rows,summary,matched_versions):
        report['shared']=row['shared']=sum(counts[v]>1 for v in ids)
        for sample in row['samples']:
            sample['shared']=counts[sample['version']]>1
    impact=dict(rows=summary,pages=len(counts),shared=sum(n>1 for n in counts.values()),protected=len(bound),matched=sum(r['count']>0 for r in rows),
                available=sum(r['can_add'] for r in rows))
    token=digest([key,number,p.state,mode,origin,candidate,q.id,q.version,
                  [(r.id,r.version,r.number) for r in bound],impact])
    rejection=history.pop() if p.state=='dismissed' and history else None
    return dict(proposal=p,source=q,code=code,number=number,history=history,rejection=rejection,mode=mode,origin=origin,
                candidate=candidate,rows=rows,subjects='，'.join(names),bound=bound,
                impact=impact,token=token,info=snap.info)


def trial(core,key,**kwargs):
    snap=core.research_index.read()
    with core.engine.connect() as conn:
        return _trial(conn,snap,key,**kwargs)


def commit(core,key,token,choice,note='',selected=(),priority=3,**params):
    """Recompute on submit. Publish and rollback append editions. Neither
    touches a slot, question, claim or review. Apply is independently scoped.
    """
    with LOCK:
        snap=core.research_index.read()
        try:
            with core.engine.begin() as conn:
                view=_trial(conn,snap,key,lock=True,**params)
                if view['token']!=token:
                    raise FileExistsError(CHANGED)
                p=view['proposal']
                mode=view['mode']
                n=view['number']
                candidate=view['candidate']
                if choice=='apply' and mode=='use':
                    names=set(selected)
                    eligible={r['name']:r for r in view['rows'] if r['can_add']}
                    if not names or not names<=eligible.keys() or not 1<=priority<=5:
                        raise ValueError('请选择试填中可新建的对象，并检查优先级。')
                    code=view['code']
                    requests=[(code,dict(r['fields'],priority=priority)) for name,r in eligible.items() if name in names]
                    added=fw.insert_questions(conn,requests,{code:n})
                    if added!=len(names):
                        raise FileExistsError(CHANGED)
                    return dict(added=added)
                note=explanation(note)
                if choice=='dismiss' and mode=='publish':
                    result=conn.execute(update(P).where(P.c.id==key,P.c.state=='pending')
                              .values(state='dismissed',note=note,decided=now(),active_key=None))
                    if result.rowcount!=1:
                        raise FileExistsError(CHANGED)
                    # Keep the local-only decision without assigning a published edition.
                    conn.execute(insert(E).values(proposal_id=key,number=0,action='dismiss',origin=0,
                              **candidate,note=note,created=now(),trial=encode(view['impact'])))
                    return {}
                if choice!=mode or mode not in ('publish','revise','rollback','restore','pause'):
                    raise ValueError('请重新预览本次操作。')
                if n==1 and view['history'][0]['action']=='legacy':
                    conn.execute(insert(E).values(**dict(view['history'][0],trial=encode({}))))
                stamp=now()
                state='paused' if mode=='pause' else 'accepted'
                identity=fw.template_fields('示例对象',p.domain,**candidate)['identity']
                result=conn.execute(update(P).where(P.c.id==key,P.c.state==p.state)
                        .values(**candidate,state=state,active_key=identity,decided=stamp,note=note))
                if result.rowcount!=1:
                    raise FileExistsError(CHANGED)
                conn.execute(insert(E).values(proposal_id=key,number=n+1,action=mode,origin=view['origin'],
                         **candidate,note=note,created=stamp,trial=encode(view['impact'])))
                return dict(saved=n+1)
        except IntegrityError as exc:
            raise FileExistsError('版本或同名模板已经变更，请刷新后再试。') from exc

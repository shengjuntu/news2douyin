"""Discover research questions without treating a missing link as an established fact."""
from collections import defaultdict
import json
from pathlib import PurePosixPath

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from ..storage.wiki_schema import branch_proposal as B, question as Q
from . import wiki_planning as planning
from .wiki_claims import digest, explanation, locate_quote, locked_question, verify
from .wiki_core import encode, now
from .wiki_index import norm
from .wiki_pages import LOCK

STATES={'pending':'待审核','stale':'线索已变','accepted':'已建题','dismissed':'未采纳'}
SOURCES={'rule':'缺页线索','agent':'Agent 提议'}
MAX_REFS=12
MAX_BATCH=50


def reference(version,path,**data):
    return dict(version=version,path=path,**data)


def parent_of(conn,child):
    return conn.execute(select(B).where(B.c.child_id==child)).mappings().first()


def _fields(q,title,keywords,target):
    # Local questions always start unconfirmed in the existing gap queue.
    return planning.validate(q.subject,q.domain,title,keywords,target=target,priority=q.priority,
                             lane='gap',cost=target+1)


def _missing(doc,snap):
    # Multiple matches require disambiguation, not another page.
    return {link.target for link in snap.issues.get(doc.page.path,()) if not link.candidates}


def _token(b,q):
    return digest([b.id,b.fingerprint,b.state,q.version if q else None])


def describe(b,q,snap):
    refs=json.loads(b.refs)
    same=bool(q and q.identity==b.parent_identity)
    problem='' if same else '原问题的对象、领域或题目已改变。'
    lost=False
    for ref in refs:
        doc=snap.docs.get(ref['path'])
        ref['current']=doc.version if doc else None
        ref['valid']=bool(doc and doc.version==ref['version'])
        if not ref['valid']:
            lost=True
        ref['href']='/wiki/version/'+str(ref['version'])
        if 'start' in ref:
            ref['href']+=f"?start={ref['start']}&end={ref['start']+len(ref['quote'])}#quote"
    if not problem and lost:
        problem='原始引文已改版、撤回或尚未同步。'
    if not problem and b.actor=='rule' and b.state=='pending':
        if refs[0]['match_key']!=digest(q.keywords):
            problem='父问题的匹配词已变化，请重新扫描。'
        elif not all(ref['link'] in _missing(snap.docs[ref['path']],snap) for ref in refs):
            problem='目标页已补齐或出现同名页面，请重新检查。'
    state='stale' if problem and b.state=='pending' else b.state
    return dict(b,refs=refs,status=state,warning=problem,token=_token(b,q))


def _store(conn,q,fields,actor,topic,refs,reason,prior):
    # The current input set identifies a retry, independent of evidence order.
    refs=sorted(refs,key=lambda r:(r['version'],r.get('start',0),r.get('quote','')))
    fp=digest([q.id,q.identity,actor,topic,refs])
    old=next((b for b in prior if b.fingerprint==fp),None)
    if old:
        return old.id,False
    same=[b for b in prior if b.parent_identity==q.identity and b.actor==actor and b.topic==topic]
    accepted=next((b for b in same if b.state=='accepted'),None)
    if accepted:
        return accepted.id,False
    pending=next((b for b in same if b.state=='pending'),None)
    data=dict(parent_id=q.id,parent_identity=q.identity,parent_title=q.title,subject=q.subject,
              domain=q.domain,title=fields['title'],keywords=fields['keywords'],target=fields['target'],
              topic=topic,actor=actor,refs=encode(refs),reason=reason,fingerprint=fp,
              created=now(),state='pending')
    if pending and actor=='rule':
        # Re-scanning may refresh an unreviewed rule suggestion, never a decided row.
        changed=conn.execute(update(B).where(B.c.id==pending.id,B.c.state=='pending',
                             B.c.fingerprint==pending.fingerprint).values(**data))
        if changed.rowcount!=1:
            raise FileExistsError('候选已变化，请刷新。')
        return pending.id,True
    key=conn.execute(insert(B).values(**data)).inserted_primary_key[0]
    return key,True


def scan(core,question_id,question_version):
    """One explicit, bounded scan per parent. It consumes only the existing Wiki index."""
    with LOCK:
        snap=core.research_index.read()
        with core.engine.begin() as conn:
            q=locked_question(conn,question_id,question_version)
            missing=defaultdict(list)
            candidates=planning.matches(snap,q.keywords)
            ambiguous=0
            ancestor=parent_of(conn,q.id)
            match_key=digest(q.keywords)
            for doc in candidates:
                visited=set()
                for link in snap.issues.get(doc.page.path,()):
                    if link.candidates:
                        ambiguous+=1
                        continue
                    topic=norm(link.target.strip())
                    if not topic or topic in visited:
                        continue
                    if ancestor and ancestor.actor=='rule' and topic==ancestor.topic:
                        continue
                    visited.add(topic)
                    missing[topic].append(reference(doc.version,doc.page.path,link=link.target,
                                                    via=link.via,relation=link.kind,match_key=match_key))
            prior=defaultdict(list)
            history=select(B.c.id,B.c.fingerprint,B.c.parent_identity,B.c.actor,B.c.topic,B.c.state).where(
                          B.c.parent_id==q.id,B.c.actor=='rule')
            for record in conn.execute(history).mappings():
                prior[record.topic].append(record)
            existing=set(conn.scalars(select(Q.c.identity).where(Q.c.subject==q.subject,Q.c.domain==q.domain)))
            changed=skipped=0
            for topic,refs in sorted(missing.items(),key=lambda x:(-len(x[1]),x[0])):
                if changed>=MAX_BATCH:
                    break
                label=refs[0]['link'].strip()
                title=f'「{label}」能为原问题补充哪些依据？'
                term=PurePosixPath(label).stem if label.lower().endswith('.md') else label
                # A child belongs to the same country. Never treat a comma in a
                # missing page name as an instruction to match another country.
                terms=f"{q.subject.replace('、',' ')} {term}"
                try:
                    if any(c in terms for c in (',','，','、')):
                        raise ValueError()
                    fields=_fields(q,title,terms,1)
                except ValueError:
                    try:
                        fields=_fields(q,title,q.keywords,1)
                    except ValueError:
                        skipped+=1
                        continue
                if fields['identity'] in existing:
                    continue
                reason=f'{len(refs)} 个匹配页面指向尚未建页的「{label}」。请判断是否值得单独研究。'
                if len(refs)>MAX_REFS:
                    reason+=f'列出最近 {MAX_REFS} 个页面版本。'
                _,updated=_store(conn,q,fields,'rule',topic,refs[:MAX_REFS],reason,prior[topic])
                changed+=int(updated)
            return dict(matched=len(candidates),targets=len(missing),changed=changed,
                        ambiguous=ambiguous,skipped=skipped)


def propose(core,question_id,question_version,title,keywords,target,reason,evidence):
    """MCP write boundary: propose only. Never accept or generate new questions here."""
    if not 1<=len(evidence)<=6:
        raise ValueError('请提供 1 到 6 条当前 Wiki 的引文。')
    try:
        with LOCK, core.engine.begin() as conn:
            q=locked_question(conn,question_id,question_version)
            fields=_fields(q,title,keywords,target)
            reason=explanation(reason)
            refs={}
            for part in evidence:
                src=verify(core,conn,part['version'])
                quote,start,end=locate_quote(src,part,'Agent')
                refs[src.id,start,end]=reference(src.id,src.path,quote=quote,start=start,
                                                line=src.body.count('\n',0,start)+1)
            prior=conn.execute(select(B).where(B.c.parent_id==q.id,B.c.actor=='agent',
                               B.c.topic==fields['identity'])).mappings().all()
            if not any(r.parent_identity==q.identity and r.state=='accepted' for r in prior):
                if conn.scalar(select(Q.c.id).where(Q.c.identity==fields['identity'])):
                    raise ValueError('研究问题已登记，请参考现有问题。')
            key,added=_store(conn,q,fields,'agent',fields['identity'],list(refs.values()),reason,prior)
            return dict(id=key,added=added,href=f'/wiki/branches/{key}')
    except (FileExistsError,IntegrityError) as exc:
        raise ValueError('问题或引用版本已变更，请重读后再提交。') from exc


def decide(core,key,token,choice,note,title='',keywords='',target=1):
    if choice not in ('accept','dismiss'):
        raise ValueError('未知审核操作。')
    note=explanation(note)
    try:
        with LOCK:
            snap=core.research_index.read()
            with core.engine.begin() as conn:
                pid=conn.scalar(select(B.c.parent_id).where(B.c.id==key))
                if pid is None:
                    raise KeyError(key)
                q=locked_question(conn,pid)
                b=conn.execute(select(B).where(B.c.id==key).with_for_update()).mappings().one()
                if b.state!='pending' or _token(b,q)!=token:
                    raise FileExistsError('问题或候选已变化，请刷新后再决定。')
                child=None
                stamp=now()
                values=dict(state='dismissed',decision=note,decided=stamp)
                if choice=='accept':
                    entry=describe(b,q,snap)
                    if entry['warning']:
                        raise FileExistsError(entry['warning'])
                    for ref in entry['refs']:
                        verify(core,conn,ref['version'])
                    fields=_fields(q,title,keywords,target)
                    existing=conn.scalar(select(Q.c.id).where(Q.c.identity==fields['identity']))
                    if existing is not None:
                        raise ValueError(f'问题 #{existing} 已登记，请改写题目或不采纳。')
                    child=conn.execute(insert(Q).values(**fields,state='active',since_id=0,
                                       version=1,created=stamp,updated=stamp)).inserted_primary_key[0]
                    values.update(child_id=child,adopted_title=fields['title'],state='accepted')
                res=conn.execute(update(B).where(B.c.id==key,B.c.state=='pending',
                                    B.c.fingerprint==b.fingerprint).values(**values))
                if res.rowcount!=1:
                    raise FileExistsError('已由其他人审核。')
                return child
    except IntegrityError as exc:
        raise FileExistsError('其他人已经登记了同一问题，请刷新。') from exc


def listing(core,question_id,offset,limit):
    snap=core.research_index.read()
    with core.engine.connect() as conn:
        q=conn.execute(select(Q).where(Q.c.id==question_id)).mappings().first()
        if not q:
            raise ValueError('找不到研究问题。')
        rows=conn.execute(select(B).where(B.c.parent_id==q.id).order_by(B.c.id.desc())
                          .offset(offset).limit(limit+1)).mappings().all()
    result=[]
    for b in rows[:limit]:
        entry=describe(b,q,snap)
        result.append(dict(id=b.id,title=b.adopted_title or b.title,state=entry['status'],
                           actor=b.actor,reason=b.reason,warning=entry['warning'],child_id=b.child_id,
                           versions=[r['version'] for r in entry['refs']],href=f'/wiki/branches/{b.id}'))
    return dict(question_id=q.id,items=result,next_offset=offset+limit if len(rows)>limit else None)

"""One comparison per question, identified entity, attribute and reporting scope.

Claims, decisions and postings are distinct. Only the last one changes coverage.
"""
from collections import defaultdict
from hashlib import sha256
import json
from unicodedata import normalize

from sqlalchemy import insert, select, func
from sqlalchemy.exc import IntegrityError

from ..storage.wiki_schema import claim as C, claim_decision as D, question as Q, feedback_source as U
from .wiki_core import clean, encode, now, R, tip
from .wiki_pages import LOCK, load

STATES={'conflict':'有分歧','stale':'需复核','pending':'待裁决','accepted':'已采纳','dismissed':'未采纳'}
KINDS={'fact':'事实主张','inference':'分析推断'}


def digest(parts):
    return sha256(encode(parts).encode('utf-8')).hexdigest()


def key_text(text):
    # Preserve case, punctuation, signs and units. Do not equate 1 and ①, or different codes.
    return ' '.join(normalize('NFC',text).split())


def required(text,limit):
    value=clean(text,limit)
    if not value:
        raise ValueError('对象、身份标识、指标、适用范围和结论均须填写。')
    return value


def explanation(text):
    text=text.strip()
    if not text or len(text)>1500 or '\x00' in text:
        raise ValueError('请写明依据或理由，最多 1500 字。')
    return text


def locked_question(conn,key,version=None):
    row=conn.execute(select(Q).where(Q.c.id==key).with_for_update()).mappings().first()
    if not row or (version is not None and row.version!=version):
        raise FileExistsError('研究问题已变化，请刷新后重试。')
    return row


def verify(core,conn,number):
    src=conn.execute(select(R).where(R.c.id==number)).mappings().first()
    if not src or not src.digest or tip(conn,src.path).id!=number:
        raise FileExistsError('引用版本已失效，请重新选择。')
    try:
        page=load(core.root,src.path)
    except (OSError,ValueError) as exc:
        raise FileExistsError('引用页暂时不可用。') from exc
    if page.rev!=src.digest or page.body!=src.body:
        raise FileExistsError('引用页已变更，请同步后重新核对。')
    return src


def locate_quote(src,raw,actor):
    quote=raw['quote']
    start=raw.get('start')
    if not 1<=len(quote)<=2000 or not quote.strip() or '\x00' in quote:
        raise ValueError('引用须为 1 到 2000 字的连续原文。')
    if actor=='人工' and '\r' in src.body:
        # HTML textareas expose normalized LF; persist actual offsets into the immutable body.
        body=src.body.replace('\r\n','\n').replace('\r','\n')
        if start is None and body.find(quote)>=0 and body.find(quote)==body.rfind(quote):
            start=body.index(quote)
        if start is not None and start>=0 and body[start:start+len(quote)]==quote:
            def original_offset(n):
                pos=0
                for _ in range(n):
                    pos+=2 if src.body.startswith('\r\n',pos) else 1
                return pos
            start,end=original_offset(start),original_offset(start+len(quote))
            quote=src.body[start:end]
            if len(quote)>2000:
                raise ValueError('原始引文超过 2000 字，请缩短范围。')
    if start is None:
        start=src.body.find(quote)
        if start>=0 and src.body.find(quote,start+1)>=0:
            raise ValueError('原文出现多次，请选取更长片段或指定起始位置。')
    end=start+len(quote)
    if start<0 or src.body[start:end]!=quote:
        raise ValueError('引文与所选版本不符，请逐字复制原文。')
    return quote,start,end


def prepare(q,src,raw,actor):
    entity=required(raw['entity'],140)
    qualifier=required(raw['qualifier'],140)
    predicate=required(raw['predicate'],140)
    scope=required(raw['scope'],180)
    value=required(raw['value'],500)
    kind=raw['kind']
    if kind not in KINDS:
        raise ValueError('请选择事实主张或分析推断。')
    reason=explanation(raw['reason'])
    quote,start,end=locate_quote(src,raw,actor)
    group=digest([q.id,q.identity,*map(key_text,(entity,qualifier,predicate,scope))])
    option=digest([group,kind,key_text(value)])
    return dict(group_key=group,option=option,question_id=q.id,question_identity=q.identity,
                question_title=q.title,entity=entity,qualifier=qualifier,predicate=predicate,
                scope=scope,value=value,kind=kind,reason=reason,quote=quote,start=start,
                line=src.body.count('\n',0,start)+1,version=src.id,job=src.job,path=src.path,
                fingerprint=digest([option,src.id,start,end]),actor=actor,created=now())


def submit(core,question_id,question_version,claims,*,actor='人工'):
    """All or nothing. Retry identity is the statement plus exact evidence span."""
    if not 1<=len(claims)<=30:
        raise ValueError('一次提交 1 至 30 条主张。')
    groups={}
    added=0
    try:
        with LOCK, core.engine.begin() as conn:
            q=locked_question(conn,question_id,question_version)
            cache={}
            for raw in claims:
                number=raw['version']
                if number not in cache:
                    cache[number]=verify(core,conn,number)
                data=prepare(q,cache[number],raw,actor)
                exists=conn.scalar(select(C.c.id).where(C.c.fingerprint==data['fingerprint']))
                if not exists:
                    conn.execute(insert(C).values(**data))
                    added+=1
                groups[data['group_key']]='/wiki/claims/group/'+data['group_key']
    except IntegrityError as exc:
        raise FileExistsError('另一次提交抢先写入，请刷新。') from exc
    return dict(added=added,duplicates=len(claims)-added,groups=groups,question_id=q.id)


def describe(items,decision,snap):
    row=items[0]
    identity_ok=row['question_identity']==row['current_identity']
    options={}
    valid={}
    jobs=set()
    pages=set()
    chosen=set(json.loads(decision.selected)) if decision else set()
    seen=set(json.loads(decision.considered)) if decision else set()
    for item in items:
        doc=snap.docs.get(item['path'])
        item['current']=doc.version if doc else None
        item['live']=identity_ok and item['version']==item['current']
        if item.get('upstream'):
            orig=snap.docs.get(item['upstream_path'])
            item['upstream_current']=orig.version if orig else None
            item['live']=item['live'] and item['upstream_current']==item['upstream']
        item['chosen']=item['id'] in chosen
        if 'quote' in item:
            item['href']=(f"/wiki/version/{item['version']}?start={item['start']}"
                          f"&end={item['start']+len(item['quote'])}#quote")
        opt=options.setdefault(item['option'],dict(key=item['option'],value=item['value'],
                               kind=item['kind'],evidence=[],live=0,picked=False))
        opt['evidence'].append(item)
        if item['live']:
            valid[item['id']]=item
            opt['live']+=1
            if item['job']:
                jobs.add(item['job'])
            pages.add(item['path'])
        if item['chosen']:
            opt['picked']=True
    active=[opt for opt in options.values() if opt['live']]
    accepted=None
    unseen=set(valid)-seen
    if decision and not decision.option and not unseen:
        state='dismissed'
    elif not valid or (chosen and not chosen.issubset(valid)):
        state='stale'
    elif chosen and not any(valid[i]['option']!=decision.option for i in unseen):
        state='accepted'
        accepted=options[decision.option]
    else:
        state='conflict' if len(active)>1 else 'pending'
    did=decision.id if decision else 0
    token=digest([row['group_key'],row['qversion'],did,[(i['id'],i['current'],i['upstream_current'])
                  if i.get('upstream') else (i['id'],i['current']) for i in items]])
    return dict(key=row['group_key'],question_id=row['question_id'],title=row['question_title'],
                subject=row['subject'],domain=row['domain'],identity_ok=identity_ok,entity=row['entity'],
                qualifier=row['qualifier'],predicate=row['predicate'],scope=row['scope'],state=state,
                options=list(options.values()),alternatives=len(active),evidence_count=len(valid),
                jobs=len(jobs),pages=len(pages),decision_id=did,decision_note=decision.note if decision else '',
                accepted=accepted,selected=sorted(chosen),token=token,last=items[-1]['id'])


def groups(conn,snap,*,question=0,keys=None,detail=False,job='',domain=''):
    """The queue omits quotations and reasoning. Fetch those only for a comparison."""
    if job:
        # Select whole groups, including the other batches that corroborate or dispute them.
        keys=select(C.c.group_key).where(C.c.job==job).distinct()
    if not job and keys is not None and not keys:
        return []
    fields=list(C.c) if detail else [c for c in C.c if c.name not in
                                     {'quote','reason','fingerprint','created','start','line','actor'}]
    stmt=select(*fields,Q.c.subject,Q.c.domain,Q.c.identity.label('current_identity'),
                Q.c.version.label('qversion'),U.c.version.label('upstream'),
                U.c.path.label('upstream_path'),U.c.start.label('upstream_start')).join(
                    Q,C.c.question_id==Q.c.id).outerjoin(U,U.c.claim_id==C.c.id)
    if domain:
        stmt=stmt.where(Q.c.domain==domain)
    if question:
        stmt=stmt.where(C.c.question_id==question)
    if keys is not None:
        stmt=stmt.where(C.c.group_key.in_(keys))
    buckets=defaultdict(list)
    for row in conn.execute(stmt.order_by(C.c.id)).mappings():
        buckets[row.group_key].append(dict(row))
    latest={}
    if buckets:
        sub=select(func.max(D.c.id)).group_by(D.c.group_key)
        if keys is not None:
            sub=sub.where(D.c.group_key.in_(keys))
        elif domain:
            sub=sub.where(D.c.group_key.in_(select(C.c.group_key).join(Q,C.c.question_id==Q.c.id).where(Q.c.domain==domain)))
        elif question:
            sub=sub.where(D.c.group_key.in_(select(C.c.group_key).where(C.c.question_id==question)))
        for d in conn.execute(select(D).where(D.c.id.in_(sub))).mappings():
            latest[d.group_key]=d
    data=[describe(v,latest.get(k),snap) for k,v in buckets.items()]
    return sorted(data,key=lambda g:(list(STATES).index(g['state']),-g['last']))


def decide(core,key,token,selected,note,*,dismiss=False):
    note=explanation(note)
    ids=sorted(set(selected))
    if (dismiss and ids) or (not dismiss and not 1<=len(ids)<=20):
        raise ValueError('采纳须选择同一结论的 1 至 20 条依据，不采纳时请勿勾选。')
    with LOCK:
        snap=core.research_index.read()
        with core.engine.begin() as conn:
            qid=conn.scalar(select(C.c.question_id).where(C.c.group_key==key).limit(1))
            if not qid:
                raise KeyError(key)
            locked_question(conn,qid)
            g,=groups(conn,snap,keys=[key])
            if token!=g['token']:
                raise FileExistsError('主张、问题或依据已变动，请重新比较。')
            live={r['id']:r for opt in g['options'] for r in opt['evidence'] if r['live']}
            if not set(ids)<=live.keys() or len({live[i]['option'] for i in ids})>1:
                raise ValueError('不可同时采纳不同结论，也不可选择失效或其他组的引文。')
            for n in {live[i]['upstream'] for i in ids if live[i]['upstream']}:
                verify(core,conn,n)
            for n in {live[i]['version'] for i in ids}:
                verify(core,conn,n)
            return conn.execute(insert(D).values(group_key=key,option=live[ids[0]]['option'] if ids else '',
                    selected=encode(ids),considered=encode(sorted(live)),note=note,
                    created=now())).inserted_primary_key[0]


def valid_decisions(conn,snap,ids):
    """Only still-active verdicts may support a posted question review."""
    valid=set()
    numbers=sorted(set(ids))
    for pos in range(0,len(numbers),400):
        keys=conn.scalars(select(D.c.group_key).where(D.c.id.in_(numbers[pos:pos+400]))).all()
        valid.update(g['decision_id'] for g in groups(conn,snap,keys=keys) if g['accepted'])
    return valid


def post(core,question,version,decisions,level,note):
    from . import wiki_framework as fw
    wanted=set(decisions)
    if not 1<=len(wanted)<=20 or level<1:
        raise ValueError('请选择 1 至 20 项已采纳的裁决和本次确认深度。')
    with LOCK:
        snap=core.research_index.read()
        with core.engine.begin() as conn:
            q=locked_question(conn,question,version)
            chosen=[g for g in groups(conn,snap,question=question)
                    if g['accepted'] and g['decision_id'] in wanted]
            if len(chosen)!=len(wanted):
                raise FileExistsError('裁决已变化或不属于当前问题，请重新检查。')
            links=defaultdict(list)
            for g in chosen:
                for item in g['accepted']['evidence']:
                    if item['chosen']:
                        if item.get('upstream'):
                            verify(core,conn,item['upstream'])
                        links[item['version']].append(dict(group=g['key'],decision=g['decision_id'],
                                                           claim=item['id']))
            return fw.write_review(core,conn,q,level,note,list(links),links)


def research_questions(core,query,offset,limit):
    stmt=select(Q.c.id,Q.c.version,Q.c.title,Q.c.subject,Q.c.domain,Q.c.keywords,
                Q.c.state,Q.c.target).order_by(Q.c.id)
    if query.strip():
        word=query.strip()
        stmt=stmt.where(Q.c.title.contains(word,autoescape=True) |
                        Q.c.subject.contains(word,autoescape=True) |
                        Q.c.domain.contains(word,autoescape=True))
    with core.engine.connect() as conn:
        rows=conn.execute(stmt.offset(offset).limit(limit+1)).mappings().all()
    return dict(items=[dict(r) for r in rows[:limit]],
                next_offset=offset+limit if len(rows)>limit else None)


def ledger(core,question_id,offset,limit,group_key=''):
    """Read back verdicts and precise provenance without exposing any decision action."""
    snap=core.research_index.read()
    with core.engine.connect() as conn:
        data=groups(conn,snap,question=question_id,keys=[group_key] if group_key else None,
                    detail=bool(group_key))
    result=[]
    for group in data:
        if group_key:
            opt=[dict(id=r['id'],value=r['value'],kind=r['kind'],version=r['version'],
                      path=r['path'],start=r['start'],quote=r['quote'],reason=r['reason'],
                      href=r['href'],job=r['job'],current=r['live'],chosen=r['chosen'])
                 for option in group['options'] for r in option['evidence']]
            return dict(group_key=group_key,state=group['state'],decision=group['decision_id'],
                        note=group['decision_note'],items=opt[offset:offset+limit],
                        next_offset=offset+limit if offset+limit<len(opt) else None)
        result.append(dict(group_key=group['key'],entity=group['entity'],qualifier=group['qualifier'],
                    predicate=group['predicate'],scope=group['scope'],state=group['state'],
                    current_count=group['evidence_count'],job_count=group['jobs'],
                    alternatives=group['alternatives'],decision=group['decision_id'],
                    accepted=group['accepted']['value'] if group['accepted'] else None,
                    kind=group['accepted']['kind'] if group['accepted'] else None))
    if group_key:
        raise ValueError('没有匹配该研究问题的主张组。')
    return dict(items=result[offset:offset+limit],total=len(result),
                next_offset=offset+limit if offset+limit<len(result) else None)


def via_agent(core,question_id,question_version,claims):
    try:
        return submit(core,question_id,question_version,claims,actor='Agent')
    except FileExistsError as exc:
        raise ValueError(str(exc)) from exc

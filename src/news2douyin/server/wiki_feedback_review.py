"""Human-only posting via the existing quote, decision and review ledgers."""
from collections import defaultdict
from hashlib import sha256
import json
import re

from sqlalchemy import insert,select,update
from sqlalchemy.exc import IntegrityError

from . import wiki_claims as claims, wiki_core as wk, wiki_framework as fw, wiki_pages as pages
from . import wiki_feedback as fb, wiki_dispatch as jobs, wiki_withdraw as undo
from .wiki_core import encode,now
from .wiki_index import norm
from .wiki_feedback import F,U


def bind(conn,data,f):
    """Never bind by title alone across countries, departments or template slots."""
    subject,domain,title=(data[k] for k in ('subject','domain','title'))
    slot=data['slot']
    qid=f.question_id
    identity=fw.planning.question_identity(subject,domain,title)
    stmt=select(fw.Q,fw.S.c.code).outerjoin(fw.S,fw.Q.c.id==fw.S.c.question_id)
    row=conn.execute(stmt.where(fw.Q.c.id==qid if qid else fw.Q.c.identity==identity)).mappings().first()
    if row:
        if row.identity!=identity or (slot and row.code and row.code!=slot):
            return row,'原问题对象或题意已改变，不能将旧报告过账给新问题。'
        if row.state in ('paused','done'):
            return row,'该题已暂停或完成，请先在研究计划中核对。'
        if slot and not row.code:
            if not any(t[0]==slot and t[2]==title for t in fw.TEMPLATES.get(domain,())):
                return row,'请先核对问题与模板的关联。'
            names=conn.scalars(select(fw.Q.c.subject).join(fw.S,fw.Q.c.id==fw.S.c.question_id)
                                .where(fw.S.c.code==slot,fw.Q.c.domain==domain))
            if any(norm(name)==norm(subject) for name in names):
                return row,'该国的同一基础题已关联其他问题，请先核对。'
        return row,''
    if qid:
        return None,'原问题已不存在。'
    if slot:
        for name in conn.scalars(select(fw.Q.c.subject).join(fw.S,fw.Q.c.id==fw.S.c.question_id)
                                 .where(fw.S.c.code==slot,fw.Q.c.domain==domain)):
            if norm(name)==norm(subject):
                return None,'该国的基础题已有其他题名，请核对后重新研究。'
        template=next((x for x in fw.TEMPLATES.get(domain,()) if x[0]==slot),None)
        if not template or template[2]!=title:
            return None,'题目模板已变化。'
    return None,''


def comparison(core,conn,j,f,snap):
    data=fb.spec(j)
    q,error=bind(conn,data,f)
    review=fw.review_rows(core,snap,[q.id],connection=conn).get(q.id) if q else None
    status=fw.status(q,review,snap) if q else {}
    groups=claims.groups(conn,snap,question=q.id) if q else []
    by_key={g['key']:g for g in groups}
    report=json.loads(f.payload)['report']
    items=[]
    options=defaultdict(set)
    for n,raw in enumerate(report['findings']):
        fields=[claims.key_text(raw[k].strip()) for k in ('entity','qualifier','predicate','scope')]
        group=claims.digest([q.id,q.identity,*fields] if q else fields)
        pair=(raw['kind'],claims.key_text(raw['value']))
        existing=by_key.get(group,{})
        old={(o['kind'],claims.key_text(o['value'])) for o in existing.get('options',[]) if o['live']}
        options[group].update(old|{pair})
        issue=''
        if raw['version']:
            try:
                src=claims.verify(core,conn,raw['version'])
                if src.actor=='研究过账':
                    raise ValueError('请核对并引用原始出处，不要直接引用研究结论页。')
                claims.locate_quote(src,raw,'Agent')
            except (FileExistsError,ValueError) as exc:
                issue=str(exc)
        items.append(dict(raw,idx=n,group=group,old=sorted(old),pair=pair,issue=issue,
                          existing=existing.get('key',''),same=pair in old))
    for item in items:
        item['conflict']=len(options[item['group']])>1
    token=claims.digest([j['operation'],f.fingerprint,f.state,f.notice,f.audit,
                         [q.id,q.version,q.code] if q else None,review['id'] if review else 0,
                         [(g['key'],g['token'],g['state']) for g in groups],
                         [i['issue'] for i in items],error])
    return dict(data=data,q=q,error=error,status=status,items=items,token=token,
                latest=review['id'] if review else 0,cap=min(data['target'],q.target) if q else data['target'],
                changed=bool(q and (q.version!=data['version'] or (data['slot'] and not q.code)) and f.state=='pending'),
                conflict=any(t['conflict'] for t in items))


def detail(service,key):
    core=service.core
    with core.engine.connect() as conn:
        jobs.budget.tasks._snapshot(conn)
        j=fb.scope(service,conn,key)
        f=fb.current(conn,j)
        result=dict(j=jobs._public(j),f=f,bills=fb.ledger(conn,j))
        if f:
            payload=json.loads(f.payload)
            c=comparison(core,conn,j,f,core.research_index.read(connection=conn))
            result.update(c,report=payload['report'],info=payload['info'],audit=json.loads(f.audit),
                raw=json.dumps(payload['report'],ensure_ascii=False,indent=2))
        return result


def ensure_question(conn,comparison):
    q,data=comparison['q'],comparison['data']
    if comparison['error']:
        raise ValueError(comparison['error'])
    if q:
        qrow=claims.locked_question(conn,q.id,q.version)
        if data['slot'] and not q.code:
            conn.execute(insert(fw.S).values(question_id=q.id,code=data['slot']))
        return qrow
    subject,domain,title=(data[k] for k in ('subject','domain','title'))
    if data['slot']:
        template=next(t for t in fw.TEMPLATES[domain] if t[0]==data['slot'])
        fields=fw.template_fields(subject,domain,title,template[3],data['target'])
        if fw.insert_questions(conn,[(template[0],fields)],{})!=1:
            raise ValueError('模板绑定已变化，请刷新。')
    else:
        fields=fw.planning.validate(subject,domain,title,domain,target=data['target'])
        stamp=now()
        conn.execute(insert(fw.Q).values(**fields,state='active',since_id=0,
                                          version=1,created=stamp,updated=stamp))
    return claims.locked_question(conn,conn.scalar(select(fw.Q.c.id).where(fw.Q.c.identity==fields['identity'])))


def archive(core,conn,j,rows,note,files):
    path='研究证据/'+j['operation']+'.md'
    # Literal sections protect the reader from links, headings and markup in quoted material.
    def literal(text):
        return '\n'.join('    '+s for s in text.split('\n'))+'\n\n'
    body='# 研究证据 · '+j['id'][:8]+'\n\n'+literal(j['subject']+' · '+j['domain']+' · '+j['title'])
    body+='## 人工核对意见\n\n'+literal(note)+'派发编号 `'+j['operation']+'`\n\n'
    sources=[]
    for i,r in enumerate(rows,1):
        if r['version']:
            src=claims.verify(core,conn,r['version'])
            _,start,_=claims.locate_quote(src,r,'Agent')
            r['upstream']=dict(version=src.id,path=src.path,start=start)
            label=f'Wiki v{src.id} · {src.path} · 字符 {start}'
        else:
            label=r['source']+' · '+r['position']+' · '+r['url']
            sources.append(dict(name=r['source'],position=r['position'],url=r['url']))
        body+=f"## {i} · {claims.KINDS[r['kind']]}\n\n"
        body+=literal(' · '.join(r[k] for k in ('entity','qualifier','predicate','scope','value')))
        body+=literal(r['reason'])+literal(label)
        # Use a fence longer than any run in the text, preserving exact quote offsets.
        fence='~'*(1+max([2]+[len(m) for m in re.findall('~+',r['quote'])]))
        body+=fence+'\n'
        r['start']=len(body)
        body+=r['quote']+'\n'+fence+'\n\n'
    if wk.tip(conn,path):
        raise ValueError('证据页已有历史，不允许覆盖。')
    digest=sha256(body.encode()).hexdigest()
    pages.store(core.home,path,body,'')
    files.append((path,digest))
    page=pages.load(core.root,path)
    if page.rev!=digest:
        raise ValueError('证据页被并发修改。')
    wk.remember(conn,page,'研究过账',note=j['operation'],details=wk.metadata(dict(sources=sources)))
    return wk.tip(conn,path)


def publish(core,conn,j,c,selected,level,note,ack,files):
    if not selected or len(selected)!=len(set(selected)) or not set(selected)<=set(range(len(c['items']))):
        raise ValueError('请明确勾选本次采用的依据。')
    rows=[dict(c['items'][n]) for n in sorted(selected)]
    if not 1<=level<=c['cap'] or any(r['issue'] for r in rows):
        raise ValueError('所选依据已失效或确认深度超出目标。')
    if (c['latest'] or c['changed'] or any(r['conflict'] for r in rows)) and not ack:
        raise ValueError('请核对分歧、题目版本和原有结论，明确确认本次裁决。')
    if len({r['group'] for r in rows})!=len({(r['group'],r['pair']) for r in rows}):
        raise ValueError('同一对象、指标与范围内只能选择一个结论。')
    q=ensure_question(conn,c)
    snap=core.research_index.read(connection=conn)
    prior={g['key']:g for g in claims.groups(conn,snap,question=q.id)}
    src=archive(core,conn,j,rows,note,files)
    buckets=defaultdict(list)
    for raw in rows:
        rec=claims.prepare(q,src,raw,'研究过账')
        cid=conn.execute(insert(claims.C).values(**rec)).inserted_primary_key[0]
        if raw.get('upstream'):
            conn.execute(insert(U).values(claim_id=cid,**raw['upstream']))
        buckets[rec['group_key']].append((cid,rec['option']))
    links=[]
    for key,chosen in buckets.items():
        seen=[r['id'] for o in prior.get(key,{}).get('options',[]) for r in o['evidence'] if r['live']]
        ids=[r[0] for r in chosen]
        did=conn.execute(insert(claims.D).values(group_key=key,option=chosen[0][1],
            selected=encode(ids),considered=encode(sorted(seen+ids)),note=note,created=now())).inserted_primary_key[0]
        links.extend(dict(group=key,decision=did,claim=cid) for cid in ids)
    review=fw.write_review(core,conn,q,level,note,[src['id']],{src['id']:links})
    return dict(question_id=q.id,review_id=review,version=src['id'],state='posted')


def decide(service,key,token,action,note,*,selected=(),level=0,ack=False,notice=''):
    """No file change until review, and compensate if a later DB write fails."""
    core=service.core
    note=claims.explanation(note)
    notice=notice.strip()
    if '\x00' in notice or len(notice)>1000:
        raise ValueError('未解决问题最多 1000 字。')
    journal=[]
    files=[]
    with pages.LOCK:
        try:
            with jobs._write(core) as conn:
                j=fb.scope(service,conn,key)
                f=fb.current(conn,j)
                if not f:
                    raise ValueError('请先接收研究成果。')
                c=comparison(core,conn,j,f,core.research_index.read(connection=conn))
                if c['token']!=token:
                    raise ValueError('报告、问题或依据已变化，请刷新后再裁决。')
                change=dict(notice='')
                if action=='withdraw' and f.state=='posted':
                    src=conn.execute(select(wk.R).where(wk.R.c.id==f.version)).mappings().one()
                    path=src.path
                    if wk.tip(conn,path).id!=f.version:
                        raise ValueError('证据页已有后续版本，请先人工核查。')
                    undo._swap(core,path,src.digest,None,journal)
                    conn.execute(insert(wk.R).values(path=path,digest='',body='',details=encode(wk.metadata({})),
                        actor='撤回移出',note=note,created=now(),job=''))
                    change.update(state='withdrawn')
                elif action=='close' and f.notice:
                    change.update(state='closed' if f.state=='gap' else f.state)
                elif f.state!='pending':
                    raise ValueError('当前状态不能重复裁决。')
                elif action=='post':
                    change.update(publish(core,conn,j,c,selected,level,note,ack,files),notice=notice)
                elif action=='gap':
                    if not notice:
                        raise ValueError('请明确下一轮需要补查的内容。')
                    change.update(state='gap',notice=notice)
                elif action=='dismiss':
                    change.update(state='dismissed')
                else:
                    raise ValueError('未知裁决。')
                audit=json.loads(f.audit)
                audit.append(dict(action=action,created=now(),note=note,notice=change['notice'],
                                  selected=sorted(selected) if action=='post' else [],level=level if action=='post' else 0))
                conn.execute(update(F).where(F.c.operation==f.operation).values(**change,audit=encode(audit)))
        except BaseException as exc:
            undo._compensate(journal)
            for path,digest in files:
                if pages.load(core.root,path).rev==digest:
                    pages.checked(core.root,path).unlink()
            if isinstance(exc,IntegrityError):
                raise ValueError('问题已被并发登记，请刷新。') from exc
            raise
        for _,backup,_ in journal:
            backup.unlink(missing_ok=True)
    return change

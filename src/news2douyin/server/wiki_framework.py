"""Questions are shared with the existing planner. Only an explicit, version-bound
human review contributes confirmed depth to the coverage matrix.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
import json
import re
from urllib.parse import urlencode

from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError

from ..storage.wiki_schema import framework_slot as S, question_review as V, question as Q
from ..storage.wiki_schema import template_proposal as P, template_edition as E, template_binding as B
from . import wiki_planning as planning
from .countries import directory_context
from .wiki_core import clean, encode, now
from .wiki_index import norm
from .wiki_pages import LOCK, load

LEVELS = ('未研究','基础事实','结构关系','运作机制','分析判断')
# Stable slot IDs survive changes to local question wording.
TEMPLATES = {
    '政府机构': (
        ('gov-agencies',1,'主管经济与贸易的中央机构有哪些？','部门 机构 商务部'),
        ('gov-leaders',1,'主要负责人是谁，何时就任？','任命 部长 就任'),
        ('gov-chain',2,'主管部门、下属机关和地方机构怎样分工？','隶属 职责 分工'),
        ('gov-process',3,'政策从提出到执行要经过哪些部门？','决策 审批 执行'),
        ('gov-impact',4,'部门调整怎样改变了实际决策权？','改组 权限 影响'),
    ),
    '贸易政策': (
        ('trade-doc',1,'关税调整的正式文件和生效日期是什么？','关税 生效 税率'),
        ('trade-scope',1,'涉及哪些商品、原产地和贸易伙伴？','商品 原产地 贸易伙伴'),
        ('trade-roles',2,'谁决定税率，谁发布文件，谁负责征收？','关税 海关 征收'),
        ('trade-process',3,'从公告到通关执行，企业要经过哪些环节？','通关 豁免 申报'),
        ('trade-impact',4,'哪些证据能区分政策、需求与运费对价格的影响？','价格 运费 需求'),
    ),
    '政要关系': (
        ('leaders-roles',1,'哪些政要担任关键公职，任期起止时间如何？','任期 就任 职务'),
        ('leaders-links',2,'哪些任命、共事或公开结盟关系有原始记录？','任命 共事 联盟'),
        ('leaders-process',3,'政要通过哪些正式程序协调政策分歧？','协商 表决 内阁'),
        ('leaders-test',4,'哪些公开证据能检验人事变化与政策转向之间的联系？','人事 政策 调整'),
    ),
    '工业体系': (
        ('industry-products',1,'主要工业产品、产区和代表性企业有哪些？','工业 工厂 产量'),
        ('industry-links',2,'关键原材料、零部件和下游用户怎样连接？','原材料 零部件 供应商'),
        ('industry-process',3,'上游供应变化怎样传到产能和交付周期？','产能 交付 库存'),
        ('industry-test',4,'哪些数据能检验进口替代是否缓解了供应瓶颈？','进口 替代 瓶颈'),
    ),
    '媒体关系': (
        ('media-outlets',1,'主要媒体、运营主体和受众分别是谁？','媒体 报社 电视台'),
        ('media-ownership',2,'有哪些可核实的股权、出资或隶属关系？','股权 出资 隶属'),
        ('media-process',3,'同一条报道从首发到转载经历了哪些编辑环节？','首发 转载 编辑'),
        ('media-test',4,'怎样区分独立采写、引用同一来源和直接转载？','引用 消息源 原创'),
    ),
}


def url(route, /, **args):
    query=urlencode({k:v for k,v in args.items() if v not in (None,'',0) or (k=='signals' and v==0)})
    return route+('?'+query if query else '')


def compound_names():
    return [r['zh'] for r in directory_context()['countries'] if '、' in r['zh']]


def subject_names(text,limit=20):
    if len(text)>max(2000,81*limit):
        raise ValueError('对象列表过长。')
    # A full name from the country directory can itself contain a list separator.
    if '\x00' in text:
        raise ValueError('对象名含有无效字符。')
    for full in compound_names():
        text=text.replace(full,full.replace('、','\x00'))
    names={}
    for part in re.split('[,，、\r\n]',text):
        name=clean(part.replace('\x00','、'),80)
        if name:
            names.setdefault(norm(name),name)
    if not 1<=len(names)<=limit:
        raise ValueError(f'每次可选择 1 至 {limit} 个研究对象。')
    return list(names.values())


def proposal_rows(conn, *, active=False, slots=None):
    """Read title and edition together. For writes lock only selected proposals."""
    where=[P.c.state=='accepted'] if active else []
    if slots is not None:
        ids=[int(s[6:]) for s in slots if re.fullmatch(r'local-[0-9]{1,10}',s) and int(s[6:])<=2147483647]
        if not ids:
            return []
        where.append(P.c.id.in_(ids))
        conn.execute(select(P.c.id).where(*where).order_by(P.c.id).with_for_update()).all()
    number=select(func.max(E.c.number)).where(E.c.proposal_id==P.c.id).scalar_subquery()
    rows=conn.execute(select(P,number.label('edition')).where(*where).order_by(P.c.id)).mappings()
    return [dict(p,number=p.edition if p.edition is not None else int(p.state=='accepted')) for p in rows]


def catalogue(conn,slots=None):
    catalog=dict(TEMPLATES)
    numbers={}
    for p in proposal_rows(conn,active=True,slots=slots):
        code='local-'+str(p['id'])
        numbers[code]=p['number']
        domain=p['domain']
        catalog[domain]=catalog.get(domain,())+((code,p['target'],p['title'],p['terms']),)
    return catalog,numbers


def template_fields(subject,domain,title,terms,target,priority=3):
    keywords=','.join(subject.replace('、',' ')+' '+word for word in terms.split())
    return planning.validate(subject,domain,title,keywords,priority=priority,
                             target=target,cost=target+1,reuse=4)


def apply_templates(core,subjects,slots,depth,priority,versions=None):
    """Validate and apply one snapshot. Old clients can still request the latest edition."""
    names=subject_names(subjects)
    try:
        with LOCK, core.engine.begin() as conn:
            catalog,numbers=catalogue(conn,slots=slots)
            valid={s[0] for template in catalog.values() for s in template}
            if versions is not None and any(code.startswith('local-') and
                      (code not in numbers or versions.get(code)!=numbers[code]) for code in slots):
                raise FileExistsError('模板版本已变化或已停用，请重新选择。')
            if not slots or not set(slots)<=valid or not 1<=depth<=4 or not 1<=priority<=5:
                raise ValueError('请核对问题、目标深度与优先级。')
            requests=[(code,template_fields(subject,domain,title,terms,target,priority))
                      for subject in names for domain,template in catalog.items()
                      for code,target,title,terms in template if target<=depth and code in slots]
            if not requests:
                raise ValueError('所选问题超出目标深度，请调整深度或选择其他问题。')
            added=insert_questions(conn,requests,numbers)
    except IntegrityError:
        raise FileExistsError('另一项修改已提交，请刷新后重试。') from None
    return dict(added=added,kept=len(requests)-added,subjects=names)


def insert_questions(conn,requests,numbers):
    stamp=now()
    codes={code for code,_ in requests}
    identities={field['identity'] for _,field in requests}
    # Restrict lookups to matching identities and stable slots. Do not fetch
    # every research question on each use of a template.
    occupied=set()
    by_id={}
    for r in conn.execute(select(Q.c.subject,Q.c.domain,S.c.code)
                          .join(S,S.c.question_id==Q.c.id).where(S.c.code.in_(codes))):
        occupied.add((norm(r.subject),r.domain,r.code))
    keys=list(identities)
    for i in range(0,len(keys),500):
        for r in conn.execute(select(Q.c.id,Q.c.identity,S.c.code)
                          .outerjoin(S,S.c.question_id==Q.c.id).where(Q.c.identity.in_(keys[i:i+500]))):
            by_id[r.identity]=r
    added=0
    for code,fields in requests:
        slot=(norm(fields['subject']),fields['domain'],code)
        if slot in occupied:
            continue
        row=by_id.get(fields['identity'])
        if row:
            # Built-ins retain their v0.98 behaviour. A promoted template must
            # never claim ownership of a matching custom question.
            if row.code or code in numbers:
                continue
            key=row.id
        else:
            key=conn.execute(insert(Q).values(**fields,state='active',since_id=0,
                             version=1,created=stamp,updated=stamp)).inserted_primary_key[0]
            added+=1
        conn.execute(insert(S).values(question_id=key,code=code))
        if code in numbers:
            conn.execute(insert(B).values(question_id=key,proposal_id=int(code[6:]),number=numbers[code]))
        occupied.add(slot)
    return added


def review_rows(core,snap,keys=None,*,connection=None):
    latest=select(func.max(V.c.id)).group_by(V.c.question_id)
    if keys is not None:
        latest=latest.where(V.c.question_id.in_(keys))
    with (core.engine.connect() if connection is None else nullcontext(connection)) as conn:
        rows={r.question_id:r for r in conn.execute(select(V).where(V.c.id.in_(latest))).mappings()}
        links={}
        for qid,r in rows.items():
            decisions={link['decision'] for ref in json.loads(r.refs) for link in ref.get('claims',[])}
            if decisions:
                links[qid]=decisions
        if links:
            from .wiki_claims import valid_decisions
            valid=valid_decisions(conn,snap,set().union(*links.values()))
            for qid,ids in links.items():
                rows[qid]=dict(rows[qid],decisions_ok=ids<=valid)
        return rows


def status(q,review,snap):
    state='missing' if not q.level else 'declared'
    refs=[]
    level=0
    if review:
        if not review['level']:
            state='missing' if not q.level else 'declared'
        else:
            refs=json.loads(review['refs'])
            for ref in refs:
                doc=snap.docs.get(ref['path'])
                ref['current']=doc.version if doc else None
                ref['valid']=ref['current']==ref['version']
            if (review['question_identity']!=q.identity or review['level']!=q.level
                    or not review.get('decisions_ok',True) or not refs or not all(r['valid'] for r in refs)):
                state='stale'
            else:
                level=review['level']
                state='met' if level>=q.target else 'partial'
    return dict(coverage=state,confirmed=level,gap=q.target-level,refs=refs,
                conclusion=review['note'] if review else '',assessed=review['created'] if review else '')


def questions(core,snap,*,domain='',connection=None):
    stmt=select(Q,S.c.code).outerjoin(S,S.c.question_id==Q.c.id)
    if domain:
        stmt=stmt.where(Q.c.domain==domain)
    with (core.engine.connect() if connection is None else nullcontext(connection)) as conn:
        rows=conn.execute(stmt.order_by(Q.c.subject,Q.c.domain,Q.c.id)).mappings().all()
        keys=select(Q.c.id).where(Q.c.domain==domain) if domain else None
        reviews=review_rows(core,snap,keys,connection=conn)
    return [dict(row,**status(row,reviews.get(row.id),snap)) for row in rows]


def summarize(rows):
    count=len(rows)
    target=sum(q['target'] for q in rows)
    level=sum(q['confirmed'] for q in rows)
    met=sum(q['coverage']=='met' for q in rows)
    stale=sum(q['coverage']=='stale' for q in rows)
    return dict(count=count,met=met,missing=count-met,stale=stale,level=level,target=target,
                pct=100*level//target if target else 0)


def matrix(core,snap,search='',domain='',only_gap=False):
    items=questions(core,snap)
    domains=list(dict.fromkeys([*templates_for(core),*(q['domain'] for q in items)]))
    subjects=sorted({q['subject'] for q in items})
    columns=[domain] if domain else domains
    if domain and domain not in domains:
        raise ValueError('未知领域。')
    selected=[q for q in items if (not domain or domain==q['domain'])
              and (not search or norm(search) in norm(q['subject']))]
    groups=defaultdict(lambda:defaultdict(list))
    for q in selected:
        groups[q['subject']][q['domain']].append(q)
    rows=[]
    for name,cells in groups.items():
        stats=summarize([q for cell in cells.values() for q in cell])
        if only_gap and not stats['missing']:
            continue
        rows.append(dict(subject=name,stats=stats,cells={key:summarize(group) for key,group in cells.items()}))
    rows.sort(key=lambda r:(-r['stats']['stale'],-r['stats']['missing'],r['subject']))
    visible={r['subject'] for r in rows}
    return dict(rows=rows,stats=summarize([q for q in selected if q['subject'] in visible]),
                subjects=subjects,columns=columns,domains=domains)


def record(core,key,version,level,note,versions):
    """Pin only committed, visible versions. Re-check files and DB after the form was opened."""
    from .wiki_claims import locked_question
    with LOCK, core.engine.begin() as conn:
        return write_review(core,conn,locked_question(conn,key,version),level,note,versions)


def write_review(core,conn,row,level,note,versions,links=None):
    """Use one transaction for checked decisions, immutable references and level."""
    from .wiki_claims import verify
    note=note.strip()
    if not note or len(note)>3000 or '\x00' in note:
        raise ValueError('请写明依据或调整原因，最多 3000 字。')
    if not 0<=level<=4 or (level and not versions) or len(versions)>20:
        raise ValueError('确认 L1 至 L4 需要选择 1 至 20 个当前版本。')
    if level>row.target:
        raise ValueError('确认深度不能超过目标，请先调整目标。')
    refs=[]
    if level:
        for number in dict.fromkeys(versions):
            src=verify(core,conn,number)
            ref=dict(version=number,path=src.path,title=load(core.root,src.path).title[:220])
            if links:
                ref['claims']=links[number]
            refs.append(ref)
    planning.change(conn,row.id,row.version,level=level)
    return conn.execute(insert(V).values(question_id=row.id,question_identity=row.identity,title=row.title,
              level=level,note=note,refs=encode(refs),created=now())).inserted_primary_key[0]


def templates_for(core):
    with core.engine.connect() as conn:
        return catalogue(conn)[0]


def validate_template(subject,domain,title,terms):
    title=clean(title,300)
    terms=clean(terms,120)
    words=terms.split()
    if not 1<=len(words)<=4 or any(sep in norm(terms) for sep in ('、',',')):
        raise ValueError('填写一到四个通用关键词，仅用空格分隔。')
    if norm(subject) in norm(title+' '+terms):
        raise ValueError('请去掉本地对象名称，改用可复用的通用问题和关键词。')
    fields=template_fields('示例对象',domain,title,terms,1)
    if any(template_fields('示例对象',domain,t[2],t[3],1)['identity']==fields['identity']
           for t in TEMPLATES.get(domain,())):
        raise ValueError('已经存在同名内置问题。')
    return title,terms,fields['identity']


def suggest(core,key,version,title,terms,reason):
    from .wiki_claims import locked_question, explanation
    try:
        with LOCK, core.engine.begin() as conn:
            q=locked_question(conn,key,version)
            if conn.scalar(select(S.c.code).where(S.c.question_id==key)):
                raise ValueError('请从自定义问题提出模板。')
            title,terms,identity=validate_template(q.subject,q.domain,title,terms)
            return conn.execute(insert(P).values(question_id=q.id,original=q.title,
                    domain=q.domain,title=title,terms=terms,target=q.target,reason=explanation(reason),
                    state='pending',created=now(),active_key=identity)).inserted_primary_key[0]
    except IntegrityError as exc:
        raise ValueError('同领域已有同名提议或通用问题。') from exc


def rule_template(core,key,choice,note):
    from .wiki_claims import explanation
    if choice not in ('accepted','dismissed'):
        raise ValueError('请选择采纳或退回。')
    values=dict(state=choice,decided=now(),note=explanation(note))
    if choice=='dismissed':
        values['active_key']=None
    with core.engine.begin() as conn:
        res=conn.execute(update(P).where(P.c.id==key,P.c.state=='pending').values(**values))
        if not res.rowcount:
            raise FileExistsError('模板提议已经处理。')

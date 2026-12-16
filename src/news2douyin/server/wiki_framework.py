"""Questions are shared with the existing planner. Only an explicit, version-bound
human review contributes confirmed depth to the coverage matrix.
"""
from __future__ import annotations

from collections import defaultdict
import json
import re
from urllib.parse import urlencode

from sqlalchemy import func, insert, select
from sqlalchemy.exc import IntegrityError

from ..storage.wiki_schema import framework_slot as S, question_review as V, question as Q
from . import wiki_planning as planning
from .countries import directory_context
from .wiki_core import R, clean, encode, now, tip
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
}


def url(route, **args):
    query=urlencode({k:v for k,v in args.items() if v not in (None,'',0)})
    return route+('?'+query if query else '')


def compound_names():
    return [r['zh'] for r in directory_context()['countries'] if '、' in r['zh']]


def subject_names(text):
    if len(text)>2000:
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
    if not 1<=len(names)<=20:
        raise ValueError('每次可选择 1 至 20 个研究对象。')
    return list(names.values())


def apply_templates(core,subjects,slots,depth,priority):
    """Apply selected slots as one SQL transaction. Replays preserve local edits."""
    names=subject_names(subjects)
    valid={s[0] for template in TEMPLATES.values() for s in template}
    if not slots or not set(slots)<=valid or not 1<=depth<=4 or not 1<=priority<=5:
        raise ValueError('请核对问题、目标深度与优先级。')
    requests=[]
    for subject in names:
        for domain,template in TEMPLATES.items():
            for code,target,title,terms in template:
                if target>depth or code not in slots:
                    continue
                keywords=','.join(subject.replace('、',' ')+' '+word for word in terms.split())
                fields=planning.validate(subject,domain,title,keywords,priority=priority,
                                         target=target,cost=target+1,reuse=4)
                requests.append((code,fields))
    if not requests:
        raise ValueError('所选问题超出目标深度，请调整深度或选择其他问题。')
    stamp=now()
    added=0
    try:
        with core.engine.begin() as conn:
            rows=conn.execute(select(Q.c.id,Q.c.subject,Q.c.domain,Q.c.identity,S.c.code)
                              .outerjoin(S,S.c.question_id==Q.c.id)).mappings().all()
            by_id={row.identity:row for row in rows}
            existing={(norm(r.subject),r.domain,r.code) for r in rows if r.code}
            for code,fields in requests:
                slot=(norm(fields['subject']),fields['domain'],code)
                if slot in existing:
                    continue
                row=by_id.get(fields['identity'])
                if row:
                    if row.code:
                        continue
                    key=row.id
                else:
                    key=conn.execute(insert(Q).values(**fields,state='active',since_id=0,
                                     version=1,created=stamp,updated=stamp)).inserted_primary_key[0]
                    added+=1
                conn.execute(insert(S).values(question_id=key,code=code))
                existing.add(slot)
    except IntegrityError:
        raise FileExistsError('另一项修改已提交，请刷新后重试。') from None
    return dict(added=added,kept=len(requests)-added,subjects=names)


def review_rows(core,keys=None):
    latest=select(func.max(V.c.id)).group_by(V.c.question_id)
    if keys is not None:
        latest=latest.where(V.c.question_id.in_(keys))
    with core.engine.connect() as conn:
        return {r.question_id:r for r in conn.execute(select(V).where(V.c.id.in_(latest))).mappings()}


def status(q,review,snap):
    state='missing' if not q.level else 'declared'
    refs=[]
    level=0
    if review:
        if not review.level:
            state='missing' if not q.level else 'declared'
        else:
            refs=json.loads(review.refs)
            for ref in refs:
                doc=snap.docs.get(ref['path'])
                ref['current']=doc.version if doc else None
                ref['valid']=ref['current']==ref['version']
            if (review.question_identity!=q.identity or review.level!=q.level
                    or not refs or not all(r['valid'] for r in refs)):
                state='stale'
            else:
                level=review.level
                state='met' if level>=q.target else 'partial'
    return dict(coverage=state,confirmed=level,gap=q.target-level,refs=refs,
                conclusion=review.note if review else '',assessed=review.created if review else '')


def questions(core,snap):
    with core.engine.connect() as conn:
        rows=conn.execute(select(Q,S.c.code).outerjoin(S,S.c.question_id==Q.c.id)
                          .order_by(Q.c.subject,Q.c.domain,Q.c.id)).mappings().all()
    reviews=review_rows(core)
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
    domains=list(dict.fromkeys([*TEMPLATES,*(q['domain'] for q in items)]))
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
    note=note.strip()
    if not note or len(note)>3000 or '\x00' in note:
        raise ValueError('请写明依据或调整原因，最多 3000 字。')
    if not 0<=level<=4 or (level and not versions) or len(versions)>20:
        raise ValueError('确认 L1 至 L4 需要选择 1 至 20 个当前版本。')
    refs=[]
    with LOCK, core.engine.begin() as conn:
        row=conn.execute(select(Q).where(Q.c.id==key).with_for_update()).mappings().first()
        if not row or row.version!=version:
            raise FileExistsError()
        if level>row.target:
            raise ValueError('确认深度不能超过目标，请先调整目标。')
        if level:
            for number in dict.fromkeys(versions):
                old=conn.execute(select(R.c.path,R.c.digest).where(R.c.id==number)).mappings().first()
                if not old or not old.digest or tip(conn,old.path).id!=number:
                    raise FileExistsError()
                try:
                    page=load(core.root,old.path)
                except (ValueError,OSError) as exc:
                    raise FileExistsError() from exc
                if page.rev!=old.digest:
                    raise FileExistsError()
                refs.append(dict(version=number,path=old.path,title=page.title[:220]))
        planning.change(conn,key,version,level=level)
        return conn.execute(insert(V).values(question_id=key,question_identity=row.identity,title=row.title,
                  level=level,note=note,refs=encode(refs),created=now())).inserted_primary_key[0]

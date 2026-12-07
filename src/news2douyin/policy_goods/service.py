"""Register proposals and decisions without rewriting their document anchors."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

from sqlalchemy import or_
from sqlmodel import Session, select

from ..storage.articles import lock_news
from .candidates import MAX_EXCERPT, RELATION_TYPES, Proposal, proposals
from .models import PolicyGoodsRelation, PolicyGoodsReview


_SHA256 = re.compile(r'[a-f0-9]{64}\Z')
_EDITION = re.compile(r'(?:H[0-6]|CNHS(?:19|20)[0-9]{2})\Z')
MAX_LIST = 500


class ReviewConflict(ValueError):
    """The saved review version can no longer accept the requested transition."""


def _stamp():
    return datetime.now(timezone.utc).isoformat()


def get_evidence(session, version_id):
    from ..policy_sources.service import get_evidence as read_archived_evidence

    return read_archived_evidence(session, version_id)


def _evidence(session, source_version_id):
    info = get_evidence(session, source_version_id)
    if not info or not info.get('notice_id'):
        raise ValueError('找不到可回查的公告或附件版本')
    if (info.get('id') != source_version_id or info.get('kind') not in ('notice', 'attachment')
            or not isinstance(info.get('body'), str) or not _SHA256.fullmatch(info.get('sha256') or '')):
        raise ValueError('公告或附件的归档信息无效')
    return info


def _catalogue_url(raw):
    if not raw:
        return ''
    raw = raw.strip()
    if len(raw) > 2048 or any(ord(c) < 33 for c in raw) or '\\' in raw:
        raise ValueError('请提供有效的商品目录出处')
    try:
        url = urlsplit(raw)
        if url.scheme != 'https' or not url.hostname or url.username or url.password:
            raise ValueError
        url.port
    except (ValueError, UnicodeError) as exc:
        raise ValueError('商品目录出处须为可追溯的 HTTPS 地址') from exc
    return raw


def _relation_key(source_version_id, proposal):
    payload = [source_version_id, proposal.relation_type, proposal.code,
               proposal.concept, proposal.start, proposal.end]
    return sha256(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _build(evidence, identity, candidate):
    if not candidate.excerpt or evidence['body'][candidate.start:candidate.end] != candidate.excerpt:
        raise ValueError('候选引文须与指定归档版本逐字一致')
    if evidence['body'][candidate.context_start:candidate.context_end] != candidate.context_excerpt:
        raise ValueError('表头引文须与指定归档版本逐字一致')
    now = _stamp()
    row = PolicyGoodsRelation(
        id=identity, notice_id=evidence['notice_id'], source_version_id=evidence['id'],
        source_title=evidence.get('title') or '', source_url=evidence.get('url') or '',
        source_kind=evidence['kind'], source_sha256=evidence['sha256'],
        relation_type=candidate.relation_type, excerpt=candidate.excerpt,
        excerpt_start=candidate.start, excerpt_end=candidate.end, concept=candidate.concept,
        context_excerpt=candidate.context_excerpt, context_start=candidate.context_start,
        context_end=candidate.context_end, source_page=candidate.source_page,
        proposed_code=candidate.code, candidate_basis=candidate.basis,
        created_at=now, updated_at=now,
    )
    return row


def _preserve(session, evidence, results):
    keyed = {_relation_key(evidence['id'], item): item for item in results}
    existing = {row.id: row for row in session.exec(select(PolicyGoodsRelation)
                .where(PolicyGoodsRelation.id.in_(keyed)))}
    new = {identity: _build(evidence, identity, item)
           for identity, item in keyed.items() if identity not in existing}
    session.add_all(new.values())
    session.flush()
    return [existing.get(identity) or new[identity] for identity in keyed]


def generate_candidates(session: Session, source_version_id: str, *, code=''):
    if code and not re.fullmatch(r'(?:[0-9]{2}){1,5}', code):
        raise ValueError('请输入公告中列示的完整数字税号')
    evidence = _evidence(session, source_version_id)
    results = proposals(evidence['body'], code=code)
    if not results:
        return []
    lock_news(session, 'policy-goods:' + evidence['notice_id'])
    return _preserve(session, evidence, results)


def add_candidate(session: Session, source_version_id: str, *, relation_type: str, concept: str, excerpt: str):
    """Record a reviewer-proposed technical relationship anchored in exact text."""
    if relation_type not in RELATION_TYPES or relation_type == 'covered_good':
        raise ValueError('请从官方税号文本提取直接列示的税号')
    concept, excerpt = concept.strip(), excerpt.strip()
    if not 1 <= len(concept) <= 240 or not 2 <= len(excerpt) <= MAX_EXCERPT:
        raise ValueError('请填写商品描述和可回查的原文引文')
    evidence = _evidence(session, source_version_id)
    start = evidence['body'].find(excerpt)
    if start < 0:
        raise ValueError('原文引文未出现在指定归档版本')
    candidate = Proposal(relation_type, excerpt, start, start + len(excerpt), concept, basis='reviewer_proposal')
    lock_news(session, 'policy-goods:' + evidence['notice_id'])
    return _preserve(session, evidence, [candidate])[0]


def get_relation(session: Session, relation_id: str):
    row = session.get(PolicyGoodsRelation, relation_id)
    if row is None:
        raise ValueError('找不到商品关系候选')
    return row


def list_for_notice(session: Session, notice_id: str, *, limit=100, code=''):
    if type(limit) is not int or not 1 <= limit <= MAX_LIST:
        raise ValueError('商品关系返回范围无效')
    query = select(PolicyGoodsRelation).where(PolicyGoodsRelation.notice_id == notice_id)
    if code:
        query = query.where(or_(PolicyGoodsRelation.proposed_code == code, PolicyGoodsRelation.reviewed_code == code))
    return session.exec(query
                        .order_by(PolicyGoodsRelation.updated_at.desc(), PolicyGoodsRelation.id)
                        .limit(limit)).all()


def history(session: Session, relation_id: str):
    get_relation(session, relation_id)
    return session.exec(select(PolicyGoodsReview).where(PolicyGoodsReview.relation_id == relation_id)
                        .order_by(PolicyGoodsReview.revision.desc())).all()


def _check_mapping(taxonomy, code):
    if not _EDITION.fullmatch(taxonomy):
        raise ValueError('请选择明确的贸易税目版本，例如 H6 或 CNHS2025')
    pattern = r'(?:[0-9]{8}|[0-9]{10})' if taxonomy.startswith('CNHS') else r'(?:[0-9]{2}|[0-9]{4}|[0-9]{6})'
    if not re.fullmatch(pattern, code):
        raise ValueError('税号位数与所选版本不匹配')


def _official_reference(catalogue_reference, taxonomy, code):
    if not isinstance(catalogue_reference, dict):
        raise ValueError('商品目录核验响应无效')
    expected_scheme = 'CNHS' if taxonomy.startswith('CNHS') else 'HS'
    if (type(catalogue_reference.get('contract_version')) is not int or catalogue_reference['contract_version'] != 1
            or catalogue_reference.get('scheme') != expected_scheme
            or catalogue_reference.get('edition') != taxonomy or catalogue_reference.get('code') != code
            or catalogue_reference.get('status') != 'exact'):
        raise ValueError('商品目录未核验这一税号及版本')
    ref = catalogue_reference.get('reference')
    if not isinstance(ref, dict) or not _SHA256.fullmatch(ref.get('sha256') or ''):
        raise ValueError('商品目录缺少可追溯的来源版本')
    url = _catalogue_url(ref.get('source_url') or '')
    if not url:
        raise ValueError('商品目录缺少官方出处')
    return url, ref['sha256']


def _confirmed_mapping(relation, taxonomy, code, catalog_url, catalogue_reference):
    if relation.proposed_code and code != relation.proposed_code:
        raise ValueError('确认的税号必须与公告原文列示的税号一致')
    if not (taxonomy or code or catalog_url or catalogue_reference):
        return '', '', '', '', 'concept_review'
    _check_mapping(taxonomy, code)
    if catalogue_reference is not None:
        url, digest = _official_reference(catalogue_reference, taxonomy, code)
        return taxonomy, code, url, digest, 'official_catalogue'
    url = _catalogue_url(catalog_url)
    if not url and not relation.proposed_code:
        raise ValueError('把技术描述映射为税号时需提供商品目录依据')
    return taxonomy, code, url, '', 'reviewer_citation' if url else 'policy_text'


def review(session: Session, relation_id: str, *, decision: str, expected_revision: int, note='',
           taxonomy='', code='', catalog_url='', catalogue_reference=None, replacement_id=''):
    row = get_relation(session, relation_id)
    lock_news(session, 'policy-goods:' + row.notice_id)
    row = get_relation(session, relation_id)
    if type(expected_revision) is not int or row.revision != expected_revision:
        raise ReviewConflict('商品关系已被更新，请刷新后复核')
    note, code, taxonomy = note.strip(), code.strip(), taxonomy.strip().upper()
    if not 1 <= len(note) <= 1600:
        raise ValueError('请填写简明的审核依据')
    if decision == 'confirm' and row.status == 'candidate':
        taxonomy, code, url, digest, verified = _confirmed_mapping(
            row, taxonomy, code, catalog_url, catalogue_reference)
        row.status = 'confirmed'
        row.reviewed_taxonomy, row.reviewed_code = taxonomy, code
        row.catalogue_url, row.catalogue_sha256, row.verification_state = url, digest, verified
    elif decision == 'reject' and row.status == 'candidate':
        row.status = 'rejected'
    elif decision == 'supersede' and row.status == 'confirmed':
        replacement = get_relation(session, replacement_id)
        if (replacement.id == row.id or replacement.notice_id != row.notice_id
                or replacement.relation_type != row.relation_type or replacement.status != 'confirmed'):
            raise ValueError('请选择同一公告下已确认的同类替代关系')
        row.status, row.replacement_id = 'superseded', replacement.id
    else:
        raise ReviewConflict('当前状态不能执行这项审核操作')

    row.revision += 1
    row.updated_at = _stamp()
    session.add(PolicyGoodsReview(
        relation_id=row.id, revision=row.revision, decision=decision, status=row.status, note=note,
        taxonomy=row.reviewed_taxonomy, code=row.reviewed_code, catalogue_url=row.catalogue_url,
        catalogue_sha256=row.catalogue_sha256, verification_state=row.verification_state,
        replacement_id=row.replacement_id, reviewed_at=row.updated_at,
    ))
    session.flush()
    return row

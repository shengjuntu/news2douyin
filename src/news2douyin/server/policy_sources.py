"""Official policy archives and evidence-bound goods review."""
from hashlib import sha256
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import Form, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlmodel import Session

from ..policy_goods import service as goods
from ..policy_goods.candidates import RELATION_TYPES
from ..policy_sources import service as sources
from ..policy_sources.models import PolicySourceJob
from ..storage.articles import lock_news
from ..trade_needs import service as trade_needs
from ..trade_needs.models import TradeResearchMatter
from .interop import trade_view_get, trade_view_settings
from .product_pages import trade_view_public_url
from .research import same_origin

PAGE = '/workbench/policy-evidence'
CATALOGUE_PATH = '/api/v1/hs-reference/resolve'
KEY = r'^[a-zA-Z0-9][a-zA-Z0-9_.~-]{0,127}$'
ArchiveKey = Annotated[str, Path(pattern=KEY)]
PAGE_SIZE = 40
RELATION_PAGE = 30

RELATION_STATUS = {
    'candidate': '待审核',
    'confirmed': '已确认',
    'rejected': '已退回',
    'superseded': '已替换',
}
VERIFICATION = {
    'official_catalogue': '官方目录已核对',
    'reviewer_citation': '有审核人提供的目录依据',
    'policy_text': '已核对政策原文，目录待核',
    'concept_review': '概念关系已核对',
}
CATALOGUE_FAILURES = {
    'not_found': '目录中没有该税号。',
    'catalog_unavailable': 'TradeView 尚未取得该版本目录。',
    'unsupported_national': 'TradeView 暂未提供国内年度目录的权威核验。',
    'unverified_catalog': 'TradeView 当前目录缺少可核验的原始依据。',
    'ambiguous': 'TradeView 找到多条冲突的目录证据。',
}


def _failure(exc, default):
    return HTTPException(400, (str(exc).strip() or default)[:400])


def _evidence(session, version_id):
    try:
        item = sources.get_evidence(session, version_id)
    except (KeyError, ValueError):
        item = None
    if not item:
        raise HTTPException(404, '公告版本不存在')
    return item


def _relation(session, relation_id):
    try:
        row = goods.get_relation(session, relation_id)
    except (KeyError, ValueError):
        row = None
    if not row:
        raise HTTPException(404, '商品关系不存在')
    return row


def _historical_notice_version(version):
    return version.get('parent_version_id') or version['id']


def _catalogue(taxonomy, code):
    if not taxonomy or not code:
        raise HTTPException(400, '请填写明确的税则版本与税号')
    settings = trade_view_settings()
    if not settings:
        raise HTTPException(409, '请配置 TradeView 的服务地址与只读密钥')
    try:
        data = trade_view_get(*settings, CATALOGUE_PATH, params={'edition': taxonomy, 'code': code}, raw=True)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(409, '该 TradeView 未提供税则核验，请检查版本') from None
        raise HTTPException(exc.status_code, 'TradeView 税则核验暂不可用') from None
    if (type(data.get('contract_version')) is not int or data['contract_version'] != 1
            or data.get('edition') != taxonomy or data.get('code') != code):
        raise HTTPException(502, 'TradeView 返回的税则范围不匹配')
    if data.get('status') != 'exact':
        message = CATALOGUE_FAILURES.get(data.get('status'), 'TradeView 没有返回可核验的目录条目。')
        raise HTTPException(409, message)
    if not isinstance(data.get('reference'), dict):
        raise HTTPException(502, 'TradeView 返回的目录依据不完整')
    return data


def register(app, engine, storage_root, render):
    @app.get(PAGE)
    def page(source: str = Query('', pattern=r'^[a-z0-9_-]{0,30}$'),
             offset: int = Query(0, ge=0, le=100000), queued: bool = False):
        with Session(engine) as session:
            statuses = sources.source_status(session)
            if source and source not in {item['source_key'] for item in statuses}:
                raise HTTPException(404, '政策来源不存在')
            rows = sources.list_documents(session, limit=PAGE_SIZE + 1, offset=offset, source=source)
        previous = urlencode({'source': source, 'offset': offset - PAGE_SIZE}) if offset >= PAGE_SIZE else ''
        following = urlencode({'source': source, 'offset': offset + PAGE_SIZE}) if len(rows) > PAGE_SIZE else ''
        return render('policy_evidence.html', active='workbench', path=PAGE, sources=statuses, notices=rows[:PAGE_SIZE],
                      source=source, queued=queued, automatic=any(item['enabled'] for item in statuses), previous=previous,
                      following=following)

    @app.post(PAGE + '/queue')
    def queue(request: Request, source: str = Form('', max_length=30), url: str = Form('', max_length=2048)):
        same_origin(request)
        source, url = source.strip(), url.strip()
        if bool(source) == bool(url):
            raise HTTPException(400, '请选择一个公告来源或填写一个官方原文地址')
        try:
            if source:
                sources.queue_scan(engine, source)
            else:
                sources.queue_notice(engine, url)
        except (KeyError, ValueError) as exc:
            raise _failure(exc, '公告来源或地址无效') from None
        app.state.policy_source_worker.wake()
        return RedirectResponse(PAGE + '?queued=1', 303)

    @app.get(PAGE + '/documents/{document_id}')
    def document(document_id: ArchiveKey):
        with Session(engine) as session:
            versions = sources.list_versions(session, document_id)
        if not versions:
            raise HTTPException(404, '公告尚无可核对的归档版本')
        return RedirectResponse(f"{PAGE}/versions/{versions[0]['id']}", 303)

    @app.get(PAGE + '/versions/{version_id}')
    def version(version_id: ArchiveKey, relation: str = Query('', max_length=128),
                code: str = Query('', pattern=r'^[0-9]{0,10}$'),
                offset: int = Query(0, ge=0, le=500)):
        with Session(engine) as session:
            item = _evidence(session, version_id)
            versions = sources.list_versions(session, item['document_id'])
            job = session.get(PolicySourceJob, version_id) if item['kind'] == 'attachment' else None
            reparse = dict(state=job.state, error=job.error) if job else None
            parent = _historical_notice_version(item)
            attachments = sources.list_artifacts(session, parent)
            notice_id = item.get('notice_id') or item['document_id']
            rows = goods.list_for_notice(session, notice_id, limit=500, code=code)
            confirmed = [row for row in rows if row.status == 'confirmed']
            audit = ()
            selected = None
            if relation:
                selected = _relation(session, relation)
                if selected.notice_id != notice_id:
                    raise HTTPException(404, '本公告下没有该商品关系')
                audit = goods.history(session, relation)
        can_verify = bool(trade_view_settings())
        public = trade_view_public_url()
        return render('policy_evidence_version.html', active='workbench', path=PAGE, item=item, versions=versions,
                      attachments=attachments, rows=rows[offset:offset + RELATION_PAGE], confirmed=confirmed, parent=parent,
                      reparse=reparse,
                      relation_types=RELATION_TYPES, code=code,
                      previous=urlencode({'code': code, 'offset': max(0, offset - RELATION_PAGE)}) if offset else '',
                      following=urlencode({'code': code, 'offset': offset + RELATION_PAGE})
                      if len(rows) > offset + RELATION_PAGE else '',
                      statuses=RELATION_STATUS, verification=VERIFICATION, audit=audit, selected=selected,
                      can_verify=can_verify, tariffs=public + '/tariffs/' if public else '', catalogue=public + '/hs-catalog/' if public else '',
                      body=(item.get('body') or '')[:24000], truncated=len(item.get('body') or '') > 24000)

    @app.post(PAGE + '/versions/{version_id}/reparse')
    def reparse(request: Request, version_id: ArchiveKey):
        same_origin(request)
        try:
            current = sources.queue_reparse(engine, version_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise _failure(exc, '请选择归档附件') from None
        app.state.policy_source_worker.wake()
        return RedirectResponse(f'{PAGE}/versions/{current}#text-heading', 303)

    @app.get(PAGE + '/versions/{version_id}/download')
    def download(version_id: ArchiveKey):
        with Session(engine) as session:
            item = _evidence(session, version_id)
        try:
            path, filename = sources.read_artifact(storage_root, item)
        except (FileNotFoundError, KeyError, OSError, ValueError):
            raise HTTPException(404, '归档原件不可用') from None
        return FileResponse(path, media_type='application/octet-stream', filename=filename,
                            headers={'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store'})

    @app.post(PAGE + '/versions/{version_id}/candidates')
    def candidates(request: Request, version_id: ArchiveKey, code: str = Form('', pattern=r'^[0-9]{0,10}$')):
        same_origin(request)
        try:
            with Session(engine) as session:
                _evidence(session, version_id)
                goods.generate_candidates(session, version_id, code=code)
                session.commit()
        except ValueError as exc:
            raise _failure(exc, '没有可提取的原文') from None
        query = '?' + urlencode({'code': code}) if code else ''
        return RedirectResponse(f'{PAGE}/versions/{version_id}{query}#relations', 303)

    @app.post(PAGE + '/versions/{version_id}/relations')
    def propose(request: Request, version_id: ArchiveKey, relation_type: str = Form(max_length=40),
                concept: str = Form(max_length=240), excerpt: str = Form(max_length=2000)):
        same_origin(request)
        try:
            with Session(engine) as session:
                _evidence(session, version_id)
                goods.add_candidate(session, version_id, relation_type=relation_type, concept=concept, excerpt=excerpt)
                session.commit()
        except ValueError as exc:
            raise _failure(exc, '请提供可在原件中复核的引用') from None
        return RedirectResponse(f'{PAGE}/versions/{version_id}#relations', 303)

    @app.post(PAGE + '/relations/{relation_id}/review')
    def review(request: Request, relation_id: ArchiveKey,
               decision: Literal['confirm', 'reject', 'supersede'] = Form(), expected_revision: int = Form(ge=1),
               note: str = Form('', max_length=1600), taxonomy: str = Form('', max_length=24),
               code: str = Form('', max_length=12), catalog_url: str = Form('', max_length=2048),
               replacement_id: str = Form('', max_length=128), verify_catalogue: bool = Form(False)):
        same_origin(request)
        catalogue_reference = None
        taxonomy, code = taxonomy.strip().upper(), code.strip()
        with Session(engine) as session:
            row = _relation(session, relation_id)
            if row.revision != expected_revision:
                raise HTTPException(409, '商品关系已被更新，请刷新后复核')
            proposed = row.proposed_code
            source_version_id = row.source_version_id
        if decision == 'confirm':
            code = code or proposed
            if verify_catalogue:
                catalogue_reference = _catalogue(taxonomy, code)
        try:
            with Session(engine) as session:
                goods.review(session, relation_id, decision=decision, expected_revision=expected_revision, note=note,
                             taxonomy=taxonomy, code=code, catalog_url=catalog_url, replacement_id=replacement_id,
                             catalogue_reference=catalogue_reference)
                session.commit()
        except goods.ReviewConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise _failure(exc, '审核无法保存，请刷新该候选记录') from None
        return RedirectResponse(f'{PAGE}/versions/{source_version_id}?relation={relation_id}#audit', 303)

    @app.post(PAGE + '/versions/{version_id}/matter')
    def make_matter(request: Request, version_id: ArchiveKey):
        same_origin(request)
        with Session(engine) as session:
            selected = _evidence(session, version_id)
            notice_version = _evidence(session, _historical_notice_version(selected))
            notice_id = notice_version.get('notice_id') or notice_version['document_id']
            key = 'policy:' + sha256(notice_id.encode()).hexdigest()[:40]
            lock_news(session, 'policy-research-matter:' + key)
            if session.get(TradeResearchMatter, key) is None:
                trade_needs.save_matter(session, key, notice_version['title'][:240],
                                        source_url=notice_version['url'],
                                        note=f"政策档案版本 {notice_version['id']}")
            session.commit()
        return RedirectResponse('/workbench/trade-needs?' + urlencode({'matter': key}), 303)

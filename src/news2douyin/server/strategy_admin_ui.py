"""Strategy catalogue and version lifecycle for the operations UI."""
import json
import os
from urllib.parse import urlencode

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from ..flow import strategies
from .research import same_origin
from .strategy_auth import require_admin

PAGE = '/admin/strategies'
# Includes MIME boundaries, metadata and source. Cap streamed bodies before spooling.
MAX_UPLOAD = 96 * 1024


def parse_params(raw):
    try:
        result = json.loads(raw.strip() or '{}')
        if not isinstance(result, dict):
            raise ValueError()
        json.dumps(result, allow_nan=False)
    except (ValueError, RecursionError):
        raise ValueError('策略参数须为有效的 JSON 对象') from None
    return result


def _detail_url(key, version):
    return PAGE + '?' + urlencode({'key': key, 'version': version}) + '#version'


def register_strategies(app, engine, render):
    def page(session, *, selected=None, report=None, params='{}', source='', limit=12, error='', status=200):
        response = render('flow_strategies.html', active='subscriptions', catalog=strategies.catalog(session),
                          selected=selected, report=report, params=params, source=source, limit=limit, error=error,
                          operator_configured=bool(os.environ.get('NEWS2DOUYIN_STRATEGY_ADMIN_TOKEN', '').strip()))
        response.status_code = status
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    def version_or_404(session, key, version):
        try:
            result = strategies.get_version(session, key, version)
        except (ValueError, KeyError):
            result = None
        if result is None:
            raise HTTPException(404, '策略版本不存在')
        return result

    @app.get(PAGE)
    def catalogue(key: str = Query('', max_length=128), version: int | None = Query(None, ge=1)):
        if bool(key) != (version is not None):
            raise HTTPException(422, '请选择策略及其版本')
        with Session(engine) as session:
            selected = version_or_404(session, key, version) if key else None
            return page(session, selected=selected)

    def store_upload(key, label, source):
        with Session(engine) as session:
            try:
                row = strategies.create_draft(session, key=key, label=label, source=source)
                location = _detail_url(row.key, row.version)
                session.commit()
            except ValueError as exc:
                session.rollback()
                return page(session, error=str(exc), status=422)
        return RedirectResponse(location, 303)

    @app.post(PAGE + '/upload')
    async def upload(request: Request):
        same_origin(request)
        if not request.headers.get('content-type', '').lower().startswith('multipart/form-data'):
            raise HTTPException(415, '请使用表单上传 .py 文件')

        async def limited_stream():
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD:
                    raise MultiPartException('上传内容过大')
                yield chunk

        try:
            data = await MultiPartParser(request.headers, limited_stream(), max_files=1, max_fields=3).parse()
        except MultiPartException as exc:
            raise HTTPException(413 if exc.message == '上传内容过大' else 400, exc.message) from None
        except ValueError:
            raise HTTPException(400, '上传表单格式无效。') from None
        except ValueError:
            raise HTTPException(400, '上传表单格式无效') from None
        try:
            key, label, token = (data.get(name, '') for name in ('key', 'label', 'admin_token'))
            if not all(isinstance(value, str) for value in (key, label, token)):
                raise HTTPException(422, '策略表单无效')
            require_admin(request, token)
            file = data.get('file')
            if not isinstance(file, UploadFile) or not (file.filename or '').lower().endswith('.py'):
                raise HTTPException(422, '请选择 .py 文件')
            try:
                code = (await file.read()).decode('utf-8-sig')
            except UnicodeDecodeError:
                raise HTTPException(422, '请以 UTF-8 保存 Python 文件') from None
        finally:
            await data.close()
        return await run_in_threadpool(store_upload, key.strip(), label.strip(), code)

    @app.post(PAGE + '/{key}/{version}/trial')
    def trial(request: Request, key: str, version: int, params: str = Form('{}', max_length=8192),
              source: str = Form('', max_length=128), limit: int = Form(12, ge=1, le=25), admin_token: str = Form('')):
        require_admin(request, admin_token)
        with Session(engine) as session:
            selected = version_or_404(session, key, version)
            try:
                result = strategies.trial(session, key, version, params=parse_params(params), limit=limit, source=source)
                session.commit()
            except ValueError as exc:
                session.rollback()
                return page(session, selected=selected, error=str(exc), params=params, source=source, limit=limit,
                            status=422)
            return page(session, selected=selected, report=result, params=params, source=source, limit=limit)

    @app.post(PAGE + '/{key}/{version}/publish')
    def publish(request: Request, key: str, version: int, admin_token: str = Form('')):
        require_admin(request, admin_token)
        with Session(engine) as session:
            selected = version_or_404(session, key, version)
            try:
                strategies.publish_version(session, key, version)
                session.commit()
            except ValueError as exc:
                session.rollback()
                return page(session, selected=selected, error=str(exc), status=422)
        return RedirectResponse(_detail_url(key, version), 303)

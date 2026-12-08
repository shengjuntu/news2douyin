"""Source-scoped push ingress. Only registered connector credentials can submit or read raw data."""
import hmac
import json
import os

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from ..flow.external import ExternalObservationPayload, ObservationInput, RevisionConflict, record


MAX_PAYLOAD = 64 * 1024


def _source(request):
    try:
        tokens = json.loads(os.environ.get('NEWS2DOUYIN_OBSERVATION_TOKENS', '{}'))
    except ValueError:
        tokens = None
    if not isinstance(tokens, dict) or not tokens:
        raise HTTPException(503, '外部观测接入尚未配置')
    scheme, _, credential = request.headers.get('authorization', '').partition(' ')
    matches = [source for source, token in tokens.items() if isinstance(token, str) and token
               and hmac.compare_digest(token.encode(), credential.encode())]
    if scheme.lower() != 'bearer' or len(matches) != 1:
        raise HTTPException(401, '观测来源认证失败', headers={'WWW-Authenticate': 'Bearer'})
    return matches[0]


def register(app, engine):
    @app.post('/api/v1/observations')
    async def accept_observation(request: Request):
        source = _source(request)
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > MAX_PAYLOAD:
                raise HTTPException(413, '观测记录超过 64 KiB')
            body.extend(part)
        try:
            item = ObservationInput.model_validate_json(bytes(body))
        except (ValidationError, ValueError, RecursionError):
            raise HTTPException(422, '无效的观测字段、时间或数据') from None
        if source != item.source:
            raise HTTPException(403, '凭证与观测来源不匹配')

        def persist():
            with Session(engine) as session:
                try:
                    key, created = record(session, item)
                    session.commit()
                except RevisionConflict as exc:
                    raise HTTPException(409, str(exc)) from None
                except (ValueError, RecursionError):
                    raise HTTPException(422, '数据中包含不支持的值') from None
                return JSONResponse({'key': key, 'created': created}, status_code=201 if created else 200)
        return await run_in_threadpool(persist)

    @app.get('/api/v1/observations/{key}')
    def source_payload(key: str, request: Request):
        source = _source(request)
        with Session(engine) as session:
            row = session.get(ExternalObservationPayload, key) if len(key) == 64 else None
            if row is not None:
                document = json.loads(row.document)
                if document['source'] == source:
                    return document
            raise HTTPException(404, '未找到该来源的观测')

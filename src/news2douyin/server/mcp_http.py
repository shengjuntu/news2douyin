"""Common stateless Streamable HTTP for Focus and Wiki MCP endpoints."""
from base64 import b64decode
from collections import deque
from importlib.metadata import PackageNotFoundError, version
import hmac
import json
import logging
import math
from time import monotonic
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

_LOG = logging.getLogger(__name__)
_LEGACY = ('2025-11-25', '2025-06-18', '2025-03-26')
_MODERN = '2026-07-28'
_VERSION_KEY = 'io.modelcontextprotocol/protocolVersion'
_CAPABILITIES_KEY = 'io.modelcontextprotocol/clientCapabilities'
_CAPABILITIES = {'tools': {'listChanged': False}}
_NAME_PARAMS = {'tools/call': 'name', 'prompts/get': 'name', 'resources/read': 'uri'}
_HEADERS = {'Cache-Control': 'private, no-store'}


def _error(request_id, code, message, *, status=200, data=None):
    error = {'code': code, 'message': message}
    if data is not None:
        error['data'] = data
    return JSONResponse({'jsonrpc': '2.0', 'id': request_id, 'error': error},
                        status_code=status, headers=_HEADERS)


def _tool_error(message):
    return {'isError': True, 'content': [{'type': 'text', 'text': message}]}


def _tool_result(data, protocol):
    data = jsonable_encoder(data)
    text = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    result = {'isError': False, 'content': [{'type': 'text', 'text': text}]}
    if protocol != '2025-03-26':
        result['structuredContent'] = data
    return result


def _name_header(value):
    if value.startswith('=?base64?') and value.endswith('?='):
        try:
            return b64decode(value[9:-2], validate=True).decode('utf-8')
        except (ValueError, UnicodeError):
            return None
    return value


def _protocol(request, request_id, method, params):
    header = request.headers.get('mcp-protocol-version')
    meta = params.get('_meta')
    declared = meta.get(_VERSION_KEY) if isinstance(meta, dict) else None
    if header is not None and header not in (_MODERN, *_LEGACY):
        return _error(request_id, -32022, 'Unsupported protocol version', status=400,
                      data={'supported': [_MODERN, *_LEGACY], 'requested': header})
    if header != _MODERN and declared is None and method != 'server/discover':
        return header or _LEGACY[-1]
    if header != _MODERN or (declared is not None and declared != header):
        return _error(request_id, -32020, 'MCP-Protocol-Version does not match the request metadata', status=400)
    if declared is None or not isinstance(meta.get(_CAPABILITIES_KEY), dict):
        return _error(request_id, -32602, 'Missing protocol version or client capabilities in _meta', status=400)
    if request.headers.get('mcp-method') != method:
        return _error(request_id, -32020, 'Mcp-Method does not match the request', status=400)
    name_param = _NAME_PARAMS.get(method)
    if name_param:
        name = _name_header(request.headers.get('mcp-name', ''))
        if not name or name != params.get(name_param):
            return _error(request_id, -32020, 'Mcp-Name does not match the request', status=400)
    return _MODERN


def register_http(app, *, path, name, label, instructions, credentials, invoke,
                  missing_message, calls_per_minute=300, max_bytes=65536, writes=(), external=(), destructive=()):
    """Resolve the tool catalog by credential before dispatch. Tokens stay in this closure."""
    try:
        server_version=version('news2douyin')
    except PackageNotFoundError:
        server_version='1.16.0'
    info={'name':'news2douyin-'+name,'version':server_version}
    roles=[]
    for token,catalog in credentials:
        if not token:
            continue
        tools=[
            {'name':key,'title':title,'description':desc,'inputSchema':model.model_json_schema(),
             'annotations':{'readOnlyHint':key not in writes,'destructiveHint':key in destructive,
                            'idempotentHint':True,'openWorldHint':key in external}}
            for key,(model,_,title,desc) in catalog.items()
        ]
        roles.append((token,catalog,tools,deque()))

    def authorize(request):
        origin=request.headers.get('origin')
        if origin:
            try:
                parsed=urlsplit(origin)
                valid=parsed.scheme==request.url.scheme and parsed.netloc==request.url.netloc
            except ValueError:
                valid=False
            if not valid:
                raise HTTPException(403,'跨来源请求被拒绝',headers=_HEADERS)
        if not roles:
            raise HTTPException(503,label+' MCP 尚未配置',headers=_HEADERS)
        scheme,_,bearer=request.headers.get('authorization','').partition(' ')
        for token,catalog,tool_list,calls in roles:
            if scheme.lower()=='bearer' and hmac.compare_digest(bearer.encode(),token):
                return catalog,tool_list,calls
        raise HTTPException(401,'MCP 认证失败',headers={**_HEADERS,'WWW-Authenticate':'Bearer'})

    @app.get(path, include_in_schema=False)
    @app.delete(path, include_in_schema=False)
    def no_stream(request: Request):
        authorize(request)
        return Response(status_code=405, headers={**_HEADERS, 'Allow': 'POST'})

    @app.post(path, include_in_schema=False)
    async def rpc(request: Request):
        catalog,tool_list,call_times=authorize(request)
        if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
            return _error(None, -32600, 'Expected application/json', status=415)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > max_bytes:
                return _error(None, -32600, f'Request exceeds {max_bytes//1024} KiB', status=413)
            raw.extend(chunk)
        try:
            value = json.loads(raw.decode('utf-8'))
            json.dumps(value,ensure_ascii=False,allow_nan=False).encode('utf-8')
        except (ValueError, RecursionError):
            return _error(None, -32700, 'Invalid JSON', status=400)
        if not isinstance(value, dict):
            return _error(None, -32600, 'Expected a single JSON-RPC object', status=400)
        request_id, method = value.get('id'), value.get('method')
        if 'id' in value and type(request_id) not in {str, int}:
            return _error(None, -32600, 'Invalid request ID', status=400)
        if value.get('jsonrpc') != '2.0' or not isinstance(method, str) or not method:
            return _error(request_id, -32600, 'Invalid JSON-RPC request', status=400)
        params = value.get('params', {})
        if not isinstance(params, dict):
            return _error(request_id, -32602, 'Expected params object', status=400)
        protocol = _protocol(request, request_id, method, params)
        if isinstance(protocol, Response):
            return protocol
        if 'id' not in value:
            return Response(status_code=202, headers=_HEADERS)

        if method == 'initialize' and protocol in _LEGACY:
            requested = params.get('protocolVersion')
            chosen = requested if requested in _LEGACY else _LEGACY[0]
            result = {'protocolVersion': chosen, 'serverInfo': info, 'capabilities': _CAPABILITIES,
                      'instructions': instructions}
        elif method == 'server/discover':
            result = {'supportedVersions': [_MODERN], 'capabilities': _CAPABILITIES, 'instructions': instructions}
        elif method == 'ping':
            result = {}
        elif method == 'tools/list':
            if params.get('cursor') is not None:
                return _error(request_id, -32602, 'The tool catalog has one page')
            result = {'tools': tool_list}
        elif method == 'tools/call':
            tool_name, supplied = params.get('name'), params.get('arguments', {})
            if not isinstance(tool_name, str) or tool_name not in catalog:
                return _error(request_id, -32602, f'Unknown {name} tool')
            if not isinstance(supplied, dict):
                return _error(request_id, -32602, 'Expected tool arguments object')
            schema, handler, _, _ = catalog[tool_name]
            try:
                args = schema.model_validate(supplied)
                now = monotonic()
                while call_times and call_times[0] <= now - 60:
                    call_times.popleft()
                if len(call_times) >= calls_per_minute:
                    delay = max(1, math.ceil(60 - (now - call_times[0])))
                    return JSONResponse({'detail': label+' MCP 请求过多，请稍后重试'}, status_code=429,
                                        headers={**_HEADERS, 'Retry-After': str(delay)})
                call_times.append(now)
                result = _tool_result(await run_in_threadpool(invoke, handler, args), protocol)
            except ValidationError as exc:
                details = '; '.join(f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in exc.errors(include_input=False))
                result = _tool_error(details[:800])
            except KeyError:
                result = _tool_error(missing_message)
            except ValueError as exc:
                result = _tool_error(str(exc)[:800])
            except Exception:
                _LOG.error('%s MCP tool failed: %s',name,tool_name)
                return _error(request_id, -32603, label+'操作暂时失败，请稍后重试。', status=500)
        else:
            return _error(request_id, -32601, 'Method not found', status=404 if protocol == _MODERN else 200)
        if protocol == _MODERN:
            result = {**result, 'resultType': 'complete', '_meta': {'io.modelcontextprotocol/serverInfo': info}}
        return JSONResponse({'jsonrpc': '2.0', 'id': request_id, 'result': result}, headers=_HEADERS)

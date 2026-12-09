"""Operator authorization for uploaded subscription predicates and their bindings."""
from hmac import compare_digest
import os

from fastapi import HTTPException, Request

from .research import same_origin


def require_admin(request: Request, token: str = '') -> None:
    same_origin(request)
    secret = os.environ.get('NEWS2DOUYIN_STRATEGY_ADMIN_TOKEN', '').strip()
    if not secret:
        raise HTTPException(503, '请在服务器设置 NEWS2DOUYIN_STRATEGY_ADMIN_TOKEN 后管理 Python 过滤器。')
    authorization = request.headers.get('authorization')
    if authorization is not None:
        scheme, _, value = authorization.partition(' ')
        token = value if scheme.lower() == 'bearer' else ''
    if not compare_digest(token.encode('utf-8'), secret.encode('utf-8')):
        raise HTTPException(403, '策略管理令牌无效。')

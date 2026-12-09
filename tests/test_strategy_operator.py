import pytest
from fastapi import HTTPException
from starlette.requests import Request

from news2douyin.server.strategy_auth import require_admin


def request(headers=()):
    return Request({'type': 'http', 'scheme': 'https', 'server': ('example.test', 443),
                    'path': '/', 'headers': [(b'host', b'example.test'), *headers]})


def test_operator_key_required_and_never_reflected(monkeypatch):
    key = 'operator-in-test'
    name = 'NEWS2DOUYIN_STRATEGY_ADMIN_TOKEN'
    monkeypatch.delenv(name, raising=False)
    with pytest.raises(HTTPException) as absent:
        require_admin(request(), key)
    assert absent.value.status_code == 503
    monkeypatch.setenv(name, key)
    for headers, token in [([], 'invalid'), ([(b'origin', b'https://other.test')], key),
                           ([(b'authorization', b'Basic wrong')], key)]:
        with pytest.raises(HTTPException) as denied:
            require_admin(request(headers), token)
        assert denied.value.status_code == 403 and key not in denied.value.detail
    require_admin(request([(b'origin', b'https://example.test')]), key)
    require_admin(request([(b'authorization', b'Bearer operator-in-test')]))

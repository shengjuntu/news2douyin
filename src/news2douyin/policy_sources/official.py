"""Government-only transport. Use the application's direct fetcher unless a proxy is requested."""

import os
from time import monotonic

import requests

from .registry import CSL_URL


def use_proxy():
    return os.getenv('NEWS2DOUYIN_POLICY_USE_ENV_PROXY', '').strip().lower() in ('1', 'true', 'yes', 'on')


def download(url, *, timeout, validate):
    # The larger allowance is only for the fixed CSV endpoint, never arbitrary URLs.
    limit = (40 if url == CSL_URL else 4) * 1024 * 1024
    deadline = monotonic() + timeout
    try:
        for _ in range(4):
            url = validate(url)
            left = deadline - monotonic()
            if left <= 0:
                raise ValueError('官方数据下载超时')
            with requests.get(
                url, stream=True, timeout=(min(12, left), min(27, left)), allow_redirects=False
            ) as response:
                if response.is_redirect:
                    from urllib.parse import urljoin

                    url = validate(urljoin(url, response.headers['Location']))
                    continue
                if response.status_code != 200:
                    raise ValueError(f'官方数据返回 HTTP {response.status_code}')
                data = bytearray()
                for block in response.iter_content(65536):
                    if monotonic() > deadline:
                        raise ValueError('官方数据下载超时')
                    if len(data) + len(block) > limit:
                        raise ValueError('官方数据超出本次下载上限')
                    data.extend(block)
                return url, response.headers.get('Content-Type', ''), bytes(data)
    except requests.RequestException as exc:
        raise ValueError(f'无法下载官方资料，请检查网络或代理设置（{type(exc).__name__}）') from None
    raise ValueError('官方资料重定向次数过多')

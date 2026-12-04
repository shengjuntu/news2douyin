"""Resolve chat models by purpose after the process has loaded its environment."""

from dataclasses import dataclass, replace
import os
from typing import Literal
import urllib.request

ModelRole = Literal['default', 'event_attribution', 'focus_graph', 'focus_filter']
ROLE_LABELS = {
    'default': '通用模型',
    'event_attribution': '事件归因模型',
    'focus_graph': '焦点建图模型',
    'focus_filter': '焦点精筛模型',
}
_FIELDS = ('BASE_URL', 'MODEL', 'API_KEY')
_LEGACY_DEFAULT = ('OPENAI_BASE_URL', 'MODEL', 'OPENAI_API_KEY')
_LEGACY_ATTRIBUTION = tuple('NEWS2DOUYIN_ATTRIBUTION_' + field for field in _FIELDS)
_BUILTIN_DEFAULT = ('http://127.0.0.1:19993/v1', 'MiniCPM5-2B', 'vllm')
_INHERITS = {'focus_graph': 'event_attribution', 'focus_filter': 'default'}


@dataclass(frozen=True)
class LLMSettings:
    base_url: str
    api_key: str
    model: str

    @property
    def headers(self) -> dict[str, str]:
        headers = {'Content-Type': 'application/json'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        return headers


@dataclass(frozen=True)
class ResolvedModel:
    settings: LLMSettings
    source: Literal['role', 'legacy', 'built_in', 'unconfigured']
    variables: tuple[str, str, str]
    defaulted: tuple[str, ...] = ()
    inherited_from: str = ''


def role_variables(role: ModelRole) -> tuple[str, str, str]:
    prefix = 'NEWS2DOUYIN_LLM_' + role.upper() + '_'
    return prefix + 'BASE_URL', prefix + 'MODEL', prefix + 'API_KEY'


def _from_values(values):
    base, model, key = values
    return LLMSettings(base.strip().rstrip('/'), key.strip(), model.strip())


def resolve_model(role: ModelRole = 'default') -> ResolvedModel:
    """Select a whole connection profile, including its own optional key."""
    if role not in ROLE_LABELS:
        raise ValueError('未知模型用途')
    variables = role_variables(role)
    values = tuple(os.getenv(name, '') for name in variables)
    if any(value.strip() for value in values):
        return ResolvedModel(_from_values(values), 'role', variables)
    if parent := _INHERITS.get(role):
        return replace(resolve_model(parent), inherited_from=parent)
    if role == 'default':
        old = _LEGACY_DEFAULT
        values = tuple(os.getenv(name, default) for name, default in zip(old, _BUILTIN_DEFAULT))
        defaulted = tuple(name for name in (old[0], old[2], old[1]) if name not in os.environ)
        return ResolvedModel(_from_values(values), 'built_in' if len(defaulted) == 3 else 'legacy',
                             old, defaulted)
    values = tuple(os.getenv(name, '') for name in _LEGACY_ATTRIBUTION)
    if any(value.strip() for value in values):
        return ResolvedModel(_from_values(values), 'legacy', _LEGACY_ATTRIBUTION)
    return ResolvedModel(_from_values(values), 'unconfigured', variables)


def get_settings(role: ModelRole = 'default') -> LLMSettings:
    return resolve_model(role).settings


def get_attribution_settings() -> LLMSettings:
    return get_settings('event_attribution')


def attribution_context_tokens():
    from_new = os.getenv('NEWS2DOUYIN_LLM_EVENT_ATTRIBUTION_CONTEXT_TOKENS', '').strip()
    return int(from_new or os.getenv('NEWS2DOUYIN_ATTRIBUTION_CONTEXT_TOKENS', '32768'))


def probe_endpoint(timeout: float = 3.0) -> bool:
    settings = get_settings()
    if not settings.base_url or not settings.model:
        return False
    try:
        request = urllib.request.Request(settings.base_url + '/models', headers=settings.headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except Exception:
        return False

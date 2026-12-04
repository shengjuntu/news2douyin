"""Operational model routing and migration preserve endpoint/key boundaries."""
import io

import pytest
from fastapi.testclient import TestClient
from types import SimpleNamespace

from news2douyin.causal import model as causal_model
from news2douyin.llm.settings import attribution_context_tokens, get_settings, resolve_model, role_variables
from news2douyin.server import readiness
from news2douyin.server.app import create_app


@pytest.fixture
def configured(monkeypatch):
    legacy = {
        'OPENAI_BASE_URL': 'https://general.test/v1', 'MODEL': 'general-v1', 'OPENAI_API_KEY': 'general-key',
        'NEWS2DOUYIN_ATTRIBUTION_BASE_URL': 'https://cause.test/v1',
        'NEWS2DOUYIN_ATTRIBUTION_MODEL': 'cause-v1', 'NEWS2DOUYIN_ATTRIBUTION_API_KEY': 'cause-key',
        'NEWS2DOUYIN_ATTRIBUTION_CONTEXT_TOKENS': '16384',
    }
    for name, value in legacy.items():
        monkeypatch.setenv(name, value)
    for role in ('default', 'event_attribution', 'focus_graph', 'focus_filter'):
        for name in role_variables(role):
            monkeypatch.setenv(name, '')
    monkeypatch.setenv('NEWS2DOUYIN_LLM_EVENT_ATTRIBUTION_CONTEXT_TOKENS', '')
    return monkeypatch


def test_legacy_credentials_migrate_as_connection_groups(configured):
    assert get_settings('focus_graph') == causal_model.configure()
    assert get_settings('focus_filter') == get_settings()
    assert get_settings().api_key == 'general-key'
    assert causal_model.configure().api_key == 'cause-key'
    assert attribution_context_tokens() == 16384
    configured.setenv('NEWS2DOUYIN_LLM_EVENT_ATTRIBUTION_CONTEXT_TOKENS', '65536')
    assert attribution_context_tokens() == 65536
    for variable, value in zip(role_variables('event_attribution'), ('https://new.test/v1/', 'cause-v2', '')):
        configured.setenv(variable, value)
    assert causal_model.configure().base_url == 'https://new.test/v1'
    assert not causal_model.configure().api_key
    assert get_settings('focus_graph').model == 'cause-v2'
    assert get_settings('focus_filter').api_key == 'general-key'


def test_partial_specialized_settings_expose_an_error_without_inheriting_a_key(configured):
    configured.setenv('NEWS2DOUYIN_LLM_FOCUS_FILTER_MODEL', 'small-v2')
    resolved = resolve_model('focus_filter')
    assert resolved.source == 'role' and not resolved.inherited_from
    assert not resolved.settings.api_key and not resolved.settings.base_url
    report = readiness.probe_model(role='focus_filter')
    assert report['state'] == 'invalid'
    assert not report['configuration']['key_present']
    configured.setenv('NEWS2DOUYIN_LLM_FOCUS_FILTER_MODEL', '')
    assert resolve_model('focus_filter').inherited_from == 'default'


def test_readiness_lists_and_probes_the_effective_models(configured, tmp_path):
    configured.setenv('NEWS2DOUYIN_LLM_FOCUS_GRAPH_BASE_URL', 'https://build.test/v1')
    configured.setenv('NEWS2DOUYIN_LLM_FOCUS_GRAPH_MODEL', 'builder')
    configured.setenv('NEWS2DOUYIN_LLM_FOCUS_FILTER_BASE_URL', 'https://filter.test/v1')
    configured.setenv('NEWS2DOUYIN_LLM_FOCUS_FILTER_MODEL', 'filter')
    configured.setenv('NEWS2DOUYIN_LLM_FOCUS_FILTER_API_KEY', 'filter-key')
    seen = []

    class Response(io.BytesIO):
        status = 200

    def models(req, timeout):
        seen.append((req.full_url, req.get_header('Authorization')))
        return Response(b'{"data":[{"id":"builder"},{"id":"filter"},{"id":"cause-v1"}]}')

    configured.setattr(readiness, 'build_opener', lambda *args: SimpleNamespace(open=models))
    app = create_app(db_url=f'sqlite:///{tmp_path/"models.db"}', storage_root=tmp_path)
    client = TestClient(app)
    try:
        page = client.get('/setup')
        assert all(f'data-model-role="{role}"' in page.text for role in
                   ('default', 'event_attribution', 'focus_graph', 'focus_filter'))
        report = client.get('/api/setup/check')
        details = report.json()['models']
        assert details['event_attribution']['source'] == 'legacy'
        assert details['focus_graph']['model'] == 'builder'
        assert details['focus_filter']['model'] == 'filter'
        assert not seen
        for role in ('focus_graph', 'focus_filter', 'attribution'):
            probe = client.post('/api/setup/model-probe', params={'role': role})
            assert probe.json()['state'] == 'listed'
            assert 'filter-key' not in probe.text
        assert 'filter-key' not in report.text
        assert seen == [('https://build.test/v1/models', None),
                        ('https://filter.test/v1/models', 'Bearer filter-key'),
                        ('https://cause.test/v1/models', 'Bearer cause-key')]
    finally:
        client.close()
        app.state.engine.dispose()

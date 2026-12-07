from json import loads
from pathlib import Path

import pytest

from news2douyin.trade_discovery.config import load_settings, settings_from_mapping
from news2douyin.trade_discovery.contracts import Evidence
from news2douyin.trade_discovery.rules import evaluate, evaluate_legacy


def evidence(title, body='', *, url='https://public.example.test/notice', provider='wire'):
    return Evidence('report', 'source', '1', 'matter', provider, title, body, url, '2026-12-07T01:00:00Z')


def test_official_india_announcement_proposes_substitution_before_market_confirmation():
    example = Path(__file__).parents[1] / 'examples/india-export-replay-2023-07.jsonl'
    notice = loads(example.read_text(encoding='utf-8'))
    source = evidence(notice['title'], url=notice['url'], provider=notice['provider'])
    settings = settings_from_mapping({})
    candidate, = evaluate(source, settings)
    assert candidate.mechanism == 'third_country_substitution'
    assert (candidate.actor, candidate.quote, candidate.product) == ('in', source.title, 'Non Basmati White Rice')
    assert candidate.markets == ()
    assert any('共同服务' in gap for gap in candidate.gaps)
    assert evaluate_legacy(source, settings).mechanism == 'legacy_weekly'
    assert evaluate(evidence(source.title), settings) == ()


def test_one_material_can_support_two_distinct_mechanism_quotes():
    source = evidence('印度限制向日本出口白米', '印度公布对中国原产白米加征进口关税。')
    candidates = {candidate.mechanism: candidate for candidate in evaluate(source, settings_from_mapping({}))}
    direct, substitution = candidates['direct_trade_policy'], candidates['third_country_substitution']
    assert (direct.quote, direct.actor, direct.markets) == (source.body, 'in', ('in',))
    assert (substitution.quote, substitution.actor, substitution.markets) == (source.title, 'in', ('jp',))


def test_adding_existing_market_requires_only_scope_update():
    source = evidence('印度限制向巴西出口白米')
    previous = settings_from_mapping({})
    assert evaluate(source, previous) == ()
    configured = settings_from_mapping({'markets': [*previous.markets, 'country:BR'], 'revision': 2})
    assert evaluate(source, configured)[0].markets == ('br',)
    assert configured.digest != previous.digest
    multiple = evidence('India bans exports of white rice to Brazil and Japan.')
    assert evaluate(multiple, previous)[0].markets == ('jp',)


@pytest.mark.parametrize('title', [
    'India denies the export ban.',
    'India lifts the export ban.',
    '中国和日本官员讨论关税与供应问题',
    '印度并未限制出口至日本的白米',
    'Japan and China discuss tariff scenarios',
])
def test_new_detectors_exclude_unsubstantiated_matches_from_legacy(title):
    settings = settings_from_mapping({})
    assert evaluate(evidence(title), settings) == ()
    assert evaluate_legacy(evidence(title), settings) is not None


def test_scope_identity_ignores_runtime_selection_mode_and_resolves_iso_tokens(tmp_path, monkeypatch):
    file = tmp_path / 'trade-scope.yaml'
    file.write_text('mode: shadow\nrevision: 17\nmarkets: [NO, JP]\nmodels: [direct_trade_policy]\n', encoding='utf-8')
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_DISCOVERY_CONFIG', str(file))
    monkeypatch.delenv('NEWS2DOUYIN_TRADE_DISCOVERY_MODE', raising=False)
    shadow = load_settings()
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_DISCOVERY_MODE', 'legacy')
    legacy = load_settings()
    assert (shadow.mode, legacy.mode, shadow.revision, shadow.markets) == ('shadow', 'legacy', '17', ('jp', 'no'))
    assert (shadow.models, shadow.digest) == (('direct_trade_policy',), legacy.digest)
    assert settings_from_mapping(shadow.snapshot()) == shadow

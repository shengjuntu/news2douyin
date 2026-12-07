"""Contract mismatches cannot change the trade scope or fall back to legacy values."""
from dataclasses import asdict
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from news2douyin.export_weekly import trade as weekly
from news2douyin.geoeconomics import trade as policy
from news2douyin import trade_observations as trade


@pytest.fixture
def peer(monkeypatch):
    state = SimpleNamespace(advertised='1', calls=[], report_error=None, observe=None, available=True)
    monkeypatch.setattr(trade.interop, 'trade_view_settings', lambda: ('http://trade.test', 'reader'))

    def request(base, key, path, params, *, raw=False, include_headers=False):
        assert (base, key, raw) == ('http://trade.test', 'reader', True)
        state.calls.append((path, params))
        if path == trade.REPORTERS:
            assert include_headers
            if state.report_error:
                raise HTTPException(state.report_error)
            return [], {'x-trade-research-contract': state.advertised} if state.advertised is not None else {}
        if path == trade.CAPABILITIES:
            return {'contract_version': 1, 'sources': {'un_comtrade': {
                'metrics': ['trade_value', 'import_share'], 'trade_value_reporters': [156], 'available': state.available}}}
        if path == trade.MONTHLY:
            return state.observe(params)
        raise AssertionError(f'Unexpected fallback to {path}')

    monkeypatch.setattr(trade.interop, 'trade_view_get', request)
    return state


def observation(query, *, value=0, local='verified', record='present', publication='published'):
    share = query['metric'] == 'import_share'
    return dict(contract_version=1, query=query.copy(), coverage=dict(publication=publication, local=local,
                record=record, reason=None), value=value, unit='percent' if share else 'USD',
                quantity={'value': 42, 'unit':'kg'} if not share and value is not None else None,
                components={'partner_usd': 20, 'world_usd': 100} if share and value is not None else None,
                evidence=dict(provider='UN Comtrade', files=[dict(file_id=8, task_id=6, sha256='a'*64)],
                              published_at='2024-02-05T00:00:00Z', revision='observed-r2'))


def test_both_trade_paths_use_same_versioned_import_share_and_archive_proof(peer):
    peer.observe = lambda query: observation(query, value=20 if query['metric']=='import_share' else 0)
    watch = SimpleNamespace(market='us',hs='850152',classification='H6',effective='2024-03-01')
    result = weekly.read(watch, date(2024, 5, 1))
    entry, evidence = policy.observation('matter', 'us', 'cn', '850152', 'H6', '202403')
    shares = [query for path, query in peer.calls if path == trade.MONTHLY and query['metric'] == 'import_share']
    assert shares == [asdict(trade.MonthlyQuery('import_share', 842, 156, 'M', 'H6', '850152', '202403'))] * 2
    assert result['baseline']['qty'] == 42
    assert (result['target']['usd'], result['target']['query']['partner_code']) == (0, 842)
    assert entry.share == result['share']['percent'] == 20 and entry.key == evidence.exposure
    assert '"revision": "observed-r2"' in evidence.payload
    assert result['share']['evidence']['files'][0]['file_id'] == 8


def test_wrong_scope_or_unauthorized_peer_is_not_treated_as_older(peer):
    query = trade.MonthlyQuery('trade_value', 156, 842, 'X', 'H6', '0406', '202402')
    for status in (401, 403, 502):
        peer.report_error = status
        with pytest.raises(HTTPException) as error:
            trade.TradeObservations()
        assert error.value.status_code == status
    peer.report_error = None
    peer.observe = lambda q: observation({**q, 'partner_code': 840})
    with pytest.raises(ValueError, match='口径不一致'):
        trade.TradeObservations().monthly(query)
    peer.advertised = '2'
    with pytest.raises(ValueError, match='版本不受支持'):
        trade.TradeObservations()
    peer.advertised = '1'
    peer.available = False
    with pytest.raises(ValueError, match='无法读取'):
        trade.TradeObservations().monthly(query)


def test_missing_is_distinct_from_zero_and_codes_are_time_and_role_sensitive(peer):
    client = trade.TradeObservations()
    query = trade.MonthlyQuery('trade_value', 156, 842, 'X', 'H6', '0406', '202402')
    peer.observe = lambda q: observation(q, value=None, local='missing', record='unknown', publication='unknown')
    result = client.monthly(query)
    assert result['value'] is None and result['coverage']['publication'] == 'unknown'
    peer.observe = lambda q: observation(q, local='missing')
    with pytest.raises(ValueError, match='覆盖'):
        client.monthly(query)
    assert trade.region_code('us', 'partner', '198012') == 841
    assert trade.region_code('us', 'partner', '198101') == 842
    assert trade.region_code('fr', 'reporter', '202402') == 251
    assert trade.region_code('cn', 'reporter', '202402') == 156
    assert trade.region_code('cn', 'partner', '202402') == 156
    assert trade.region_code('tw', 'partner', '202402') == 158
    with pytest.raises(ValueError, match='报告方代码'):
        trade.region_code('tw', 'reporter', '202402')
    with pytest.raises(ValueError, match='月份'):
        trade.region_code('us', 'partner', '202400')

"""Contract mismatches cannot change the trade scope or fall back to legacy values."""
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from news2douyin.export_weekly import trade as weekly
from news2douyin.geoeconomics import trade as policy
from news2douyin import trade_observations as trade


@pytest.fixture
def peer(monkeypatch):
    state = SimpleNamespace(advertised='1', calls=[], report_error=None, observe=None, available=True, customs=False)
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
            sources = {'un_comtrade': {'metrics': ['trade_value', 'import_share'],
                                        'trade_value_reporters': [156], 'available': state.available}}
            if state.customs:
                sources['gacc'] = {'metrics': ['trade_value'], 'trade_value_reporters': [156],
                                   'available': True, 'currencies': ['CNY', 'USD']}
            return {'contract_version': 1, 'sources': sources}
        if path == trade.MONTHLY:
            return state.observe(params)
        raise AssertionError(f'Unexpected fallback to {path}')

    monkeypatch.setattr(trade.interop, 'trade_view_get', request)
    return state


def observation(query, *, value=0, local='verified', record='present', publication='published'):
    share = query['metric'] == 'import_share'
    return dict(contract_version=1, query=query.copy(), coverage=dict(publication=publication, local=local,
                record=record, reason=None), value=value, unit='percent' if share else query.get('currency', 'USD'),
                quantity={'value': 42, 'unit':'kg'} if not share and value is not None else None,
                components={'partner_usd': 20, 'world_usd': 100} if share and value is not None else None,
                evidence=dict(provider=query['source'], files=[dict(file_id=8, task_id=6, sha256='a'*64)],
                              **({'scope_check': 'customs-aggregate-v1'} if query['source'] == 'gacc' else {}),
                              published_at='2024-02-05T00:00:00Z', revision='observed-r2'))


def test_older_customs_peer_keeps_a_subset_out_of_a_new_report(peer):
    peer.customs = True
    def uncertified(params):
        result = observation(params, value=100)
        result['evidence'].pop('scope_check')
        return result
    peer.observe = uncertified
    q = trade.MonthlyQuery('trade_value', 156, 502, 'X', 'H6', '0406', '202402', 'gacc', 'CNY')
    result = trade.TradeObservations().monthly(q)
    assert result['value'] is None and result['quantity'] is None
    assert result['coverage']['record'] == 'unknown' and '汇总范围待复核' in result['coverage']['reason']
    raw = {'target': {'period': '202402', 'amount': 100, 'currency': 'CNY', 'qty': 10}}
    view = weekly.checked_reading(raw, SimpleNamespace(source='gacc', currency='CNY'))
    assert view['target']['amount'] is None and 'qty' not in view['target']
    assert raw['target']['amount'] == 100


def test_both_trade_paths_use_same_versioned_import_share_and_archive_proof(peer):
    peer.observe = lambda query: observation(query, value=20 if query['metric']=='import_share' else 0)
    watch = SimpleNamespace(market='us',hs='850152',classification='H6',effective='2024-03-01')
    result = weekly.read(watch, date(2024, 5, 1))
    entry, evidence = policy.observation('matter', 'us', 'cn', '850152', 'H6', '202403')
    shares = [query for path, query in peer.calls if path == trade.MONTHLY and query['metric'] == 'import_share']
    assert shares == [trade.MonthlyQuery('import_share', 842, 156, 'M', 'H6', '850152', '202403').params()] * 2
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


def test_customs_currency_and_native_partner_with_separate_share(peer):
    peer.customs = True
    peer.observe = lambda q: observation(q, value=20 if q['metric'] == 'import_share' else 0)
    watch = SimpleNamespace(market='us', hs='0406', classification='H6', effective='2024-03-01')
    selection = SimpleNamespace(currency='CNY', partner_code='502', share_hs='', share_classification='', share_basis='')
    snapshot = weekly.read(watch, date(2024, 5, 1), selection)
    assert snapshot['target']['amount'] == 0 and 'usd' not in snapshot['target']
    assert snapshot['target']['currency'] == 'CNY' and weekly.format_amount(snapshot['target']) == '0.00 元人民币'
    assert snapshot['target']['query']['partner_code'] == 502
    assert snapshot['share']['query']['reporter_code'] == 842 and snapshot['share']['query']['source'] == 'un_comtrade'
    assert 'currency' not in snapshot['share']['query']
    assert trade.MonthlyQuery('trade_value', 156, 156, 'X', 'H6', '0406', '202402', 'gacc', 'CNY').partner_code == 156
    peer.observe = lambda q: {**observation(q), 'unit': 'USD'}
    with pytest.raises(ValueError, match='统计单位'):
        weekly.read(watch, date(2024, 5, 1), selection)
    peer.customs = False
    with pytest.raises(ValueError, match='当前 TradeView 未提供'):
        weekly.read(watch, date(2024, 5, 1), selection)


def test_national_taxonomy_uses_only_matched_year_and_no_implicit_share(peer):
    peer.customs = True
    peer.observe = lambda q: observation(q, value=20 if q['metric'] == 'import_share' else 1263)
    watch = SimpleNamespace(market='us', hs='04061000', classification='CNHS2024', effective='2024-01-01')
    selection = SimpleNamespace(currency='USD', partner_code='502', share_hs='', share_classification='', share_basis='')
    result = weekly.read(watch, date(2024, 3, 1), selection)
    assert result['baseline']['coverage'] == 'scope_mismatch'
    assert result['target']['amount'] == 1263 and result['target']['query']['cmd_code'] == '04061000'
    assert result['share'] is None and '国际 HS' in weekly.coverage_reason(result['share_pending'])
    assert [q['period'] for path, q in peer.calls if path == trade.MONTHLY] == ['202401']
    selection.share_classification, selection.share_hs = 'H6', '040610'
    selection.share_basis = '依据经复核的税目对照表'
    result = weekly.read(watch, date(2024, 3, 1), selection)
    assert result['share']['mapping_basis'] == selection.share_basis
    assert result['share']['query']['cmd_code'] == selection.share_hs

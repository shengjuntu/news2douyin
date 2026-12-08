"""Market labels and source-native export destinations must agree before using a figure."""
from datetime import date
import json

import pytest
from sqlmodel import Session

from news2douyin.export_weekly import edition, needs, trade
from news2douyin.export_weekly.models import ExportReading, ExportWatch, ExportWatchSource, ExportWeekEdition
from news2douyin.server.trade_needs import build_query
from news2douyin.trade_needs import service
from news2douyin.trade_needs.models import TradeDataNeed, TradeSubscription
from news2douyin.trade_observations import MonthlyQuery
from test_export_weekly import PAGE, desk
from test_postgres_integration import postgres_url


def test_native_code_and_period_scopes():
    assert trade.resolve_customs_partner('jp', '2024-04-01') == '116'
    assert trade.resolve_customs_partner('us', '2024-04-01', '502') == '502'
    for market, effective, supplied in [('jp','2024-04-01','392'), ('jp','2024-04-01','502'),
                                        ('us','2019-01-01','502'), ('zz','2024-04-01', None)]:
        with pytest.raises(ValueError):
            trade.resolve_customs_partner(market, effective, supplied)

    def manual(market, partner, flow='X'):
        return build_query('gacc/CNY', market, partner, 'trade_value', flow, 'H6', '1006', '202403')

    assert manual('jp', '').partner_code == 116
    assert manual('', '502', flow='M').partner_code == 502
    with pytest.raises(ValueError):
        manual('jp', '502')
    with pytest.raises(ValueError):
        manual('jp', '116', flow='M')


def test_invalid_legacy_watch_withdrawal_live_and_archive(desk, monkeypatch):
    app, client = desk
    engine = app.state.engine
    watch = ExportWatch(key='wrong-market', matter='legacy-item', title='对日出口', source='https://wire.test/p',
                        market='jp', hs='1006', classification='H6', effective='2024-04-01', mechanism='出口',
                        created='2024-04-01T00:00:00Z', status='已取得目标月金额')
    source = ExportWatchSource(watch=watch.key, source='gacc', currency='CNY', partner_code='502')
    query = MonthlyQuery('trade_value', 156, 502, 'X', 'H6', '1006', '202404', 'gacc', 'CNY')
    point = dict(period='202404', amount=671356, currency='CNY', evidence={'scope_check':'customs-aggregate-v1'})
    old_data = dict(target=point, baseline=dict(point, period='202403'), share=None)
    week = '2024-05-06'
    old_issue = dict(week=week, end='2024-05-12', items=[], updates=[], waiting=[], policy_days=0,
                     recorded_legacy_payload=old_data)
    frozen = dict(week=week, revision=1, evidence='true')
    with Session(engine) as session:
        session.add(watch)
        session.flush()
        session.add(source)
        session.add(ExportReading(watch=watch.key, version=1, observed='2024-05-08T00:00:00Z',
                                  payload=json.dumps(old_data)))
        session.add(ExportWeekEdition(week=week, revision=1, published='2024-05-13T00:00:00Z',
                                      payload=json.dumps(old_issue)))
        matter = needs.weekly_matter(watch)
        service.save_matter(session, matter, '日本')
        service.save_matter(session, 'independent-us', '美国')
        [key] = service.replace_subscriptions(session, needs.weekly_owner(watch.key), matter, [query])
        service.replace_subscriptions(session, 'independent', 'independent-us', [query])
        session.commit()
        monkeypatch.setattr(trade, 'TradeObservations', lambda: pytest.fail('wrong-market network request'))
        assert trade.read(watch, date(2024, 5, 9), source)['target']['amount'] is None
        assert trade.need_queries(watch, source) == ()
        assert trade.invalid_watch_keys(session, matter) == {watch.key}
        assert trade.invalid_watch_keys(session, 'independent-us') == set()
    initial = client.get(PAGE + '/download', params=frozen).content
    assert b'671356' in initial
    for _ in range(2):
        needs.reconcile_customs_scopes(engine)
    with Session(engine) as session:
        assert not session.get(TradeSubscription, (needs.weekly_owner('wrong-market'), key)).active
        assert session.get(TradeSubscription, ('independent', key)).active and session.get(TradeDataNeed, key).active
        issue = edition.compose(session, week, lambda: None)
        assert issue['updates'] == []
        [waiting] = issue['waiting']
        assert waiting['baseline']['amount'] is None and waiting['target']['amount'] is None
        assert '116' in trade.coverage_reason(waiting['target'])
    response = client.get(PAGE + '/references', params={'week': week})
    assert response.status_code == 200
    assert '671,356' not in response.text and '须重新登记' in response.text
    assert client.get(PAGE + '/download', params=frozen).content == initial

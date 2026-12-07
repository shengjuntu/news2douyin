from dataclasses import replace
from datetime import datetime, timezone

import pytest
from sqlalchemy import func
from sqlmodel import Session, select

from news2douyin.storage.db import create_schema, make_engine
from news2douyin.trade_discovery import ingress, service
from news2douyin.trade_discovery.config import load_settings
from news2douyin.trade_discovery.contracts import Evidence, source_matter
from news2douyin.trade_discovery.runtime import DiscoveryWorker
from news2douyin.trade_needs.models import TradeDataNeed, TradeResearchMatter
from test_postgres_integration import postgres_url  # noqa: F401


@pytest.fixture(params=['sqlite', 'postgres'])
def discovery_db(request, tmp_path):
    database = (f'sqlite:///{tmp_path}/discovery.db' if request.param == 'sqlite'
                else request.getfixturevalue('postgres_url'))
    engine = make_engine(database)
    create_schema(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def test_repeat_evidence_shares_candidates_and_mode_preserves_comparison(discovery_db, monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_DISCOVERY_MODE', 'shadow')
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_DISCOVERY_AUTO', '1')
    monkeypatch.delenv('NEWS2DOUYIN_TRADE_DISCOVERY_CONFIG', raising=False)
    now = datetime(2026, 12, 7, 2, tzinfo=timezone.utc)
    url = 'https://example.com/rice'
    original = Evidence('source_report', 'report-a', '1', source_matter(url), 'test',
                        '印度对白米实施出口禁令',
                        '印度限制向日本出口白米。印度公布对中国原产白米加征进口关税。',
                        url, '2026-12-06T17:00:00Z')
    second = replace(original, kind='archive_report', ref_id='archive-a', observed_at='2026-12-07T01:00:00Z')
    with Session(discovery_db) as session:
        assert ingress.append(session, original) is not None
        assert ingress.append(session, second) is not None
        session.commit()
    for _ in range(12):
        # Restart between batches to exercise the stored cursors rather than memory.
        if not DiscoveryWorker(discovery_db).step(now):
            break
    else:
        pytest.fail('discovery did not finish the bounded replay')

    with Session(discovery_db) as session:
        settings = load_settings()
        current = service.dashboard(session, settings)
        assert {row['mechanism'] for row in current['rows']} == {
            'direct_trade_policy', 'third_country_substitution'}
        assert current['total'] == 2
        assert current['replays'][0]['state'] == 'done'
        comparison = service.dashboard(session, settings, view='compare')
        assert comparison['comparison_counts'] == {'both': 2}
        assert {row['evidence']['ref_id'] for row in comparison['comparisons']} == {'report-a','archive-a'}
        assert comparison['comparisons'][0]['new'] == comparison['comparisons'][1]['new']
        for row in current['rows']:
            result = service.review(session, row['id'], settings, decision='accept', expected_revision=1)
            assert result['matter_id'] == original.matter_id
        session.commit()
        assert session.exec(select(func.count()).select_from(TradeResearchMatter)).one() == 1
        assert session.exec(select(func.count()).select_from(TradeDataNeed)).one() == 0
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_DISCOVERY_MODE', 'legacy')
    with Session(discovery_db) as session:
        result = service.dashboard(session, load_settings())
        assert [row['mechanism'] for row in result['rows']] == ['legacy_weekly']


def test_bootstrap_yields_to_full_manual_queue(discovery_db, monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_DISCOVERY_AUTO', '1')
    now = datetime(2026, 12, 7, 2, tzinfo=timezone.utc)
    settings = load_settings()
    with Session(discovery_db) as session:
        for day in ('2026-11-01', '2026-11-02', '2026-11-03', '2026-11-04'):
            service.queue_replay(session, settings, day, day, now=now)
        session.commit()
    assert DiscoveryWorker(discovery_db).step(now)
    with Session(discovery_db) as session:
        assert any(item['state'] == 'scanning' for item in service.dashboard(session, settings)['replays'])

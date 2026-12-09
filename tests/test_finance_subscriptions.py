from datetime import date, datetime, timezone
from io import StringIO

import pytest
from sqlmodel import Session, select, update

from news2douyin.finance import service, subscriptions
from news2douyin.finance.models import FinanceEvidence
from news2douyin.flow import service as flow
from news2douyin.flow.models import FlowDelivery
from news2douyin.storage.db import create_schema, make_engine
from test_postgres_integration import postgres_url  # noqa: F401


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_subscription_delivery_day_ranking_evidence_and_atomic_ack(tmp_path, monkeypatch, backend, request):
    url = f'sqlite:///{tmp_path / "finance.db"}' if backend == "sqlite" else request.getfixturevalue("postgres_url")
    engine = make_engine(url)
    create_schema(engine)
    monkeypatch.setattr(subscriptions, 'PAGE_SIZE', 2)
    checkpoint = []
    day = date(2026, 12, 3)
    cutoff = datetime(2026, 12, 3, 6, tzinfo=timezone.utc)
    with Session(engine) as session:
        for name, target in [('extra', 'daily_finance'), ('other', 'external_trade')]:
            flow.save_subscription(session, name, label=name, target=target, sources=['test'])
        for subject, heading, url, kind, routed in [
            ('wheat', '中国公布进口小麦关税调整', 'https://example.com/report', 'article', '2026-12-02T16:00:00Z'),
            ('no-link', '欧盟调整进口关税', '', 'article', '2026-12-03T05:55:00Z'),
            ('other', '城市举办足球比赛', 'https://example.com/ball', 'article', '2026-12-03T05:55:00Z'),
            ('batch', 'GDELT归档', 'https://example.com/archive', 'gdelt_batch', '2026-12-03T05:55:00Z'),
            ('later', '铁矿石进口关税', 'https://example.com/later', 'article', '2026-12-03T06:00:00Z'),
            ('prior', '铁矿石关税', 'https://example.com/prior', 'article', '2026-12-02T15:59:59Z'),
        ]:
            row = flow.publish(session, subject_id=subject, source='test', version='r2', title=heading,
                               kind=kind, url=url, evidence_ref='source/' + subject,
                               observed_at='2023-01-01T00:00:00Z')
            session.exec(update(FlowDelivery).where(FlowDelivery.obs_id == row.id).values(routed_at=routed))
        session.commit()

    results = []
    for rollback in [True, False]:
        with StringIO() as receipts:
            output = service.build(engine, None, day, cutoff, lambda: checkpoint.append(1), receipts=receipts)
            assert output['stats']['subscription_candidate'] == 1
            assert output['stats']['subscription_no_source'] == output['stats']['subscription_not_financial'] == 1
            assert output['stats']['subscription_batch'] == 1
            keys = output['order']['trade']
            assert len(keys) == 1
            evidence = output['cards'][keys[0]]['sources'][0]
            assert evidence['ref']['evidence_ref'] == 'source/wheat'
            assert evidence['ref']['source_observed_at'].startswith('2023-01-01')
            assert evidence['ref']['version'] == 'r2' and 'extra' in evidence['ref']['reason']
            assert evidence['observed_at'] == '2026-12-02T16:00:00Z'
            results.append(output)
            with Session(engine) as session:
                assert all(d.state == 'pending' for d in session.exec(select(FlowDelivery)))
                service.save_evidence(session, output)
                subscriptions.acknowledge(session, receipts, day.isoformat())
                if rollback:
                    session.rollback()
                else:
                    session.commit()
    assert len(checkpoint) >= 4
    with Session(engine) as session:
        assert session.get(FinanceEvidence, keys[0])
        rows = session.exec(select(FlowDelivery).order_by(FlowDelivery.id)).all()
        assert [row.state for row in rows if row.target == 'daily_finance'] == [
            'delivered', 'skipped', 'skipped', 'skipped', 'pending', 'pending']
        assert all(row.state == 'pending' for row in rows if row.target == 'external_trade')
    results.append(service.build(engine, None, day, cutoff, lambda: None))
    assert results[0] == results[1] == results[2]
    engine.dispose()

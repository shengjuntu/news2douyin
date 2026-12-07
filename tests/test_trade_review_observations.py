from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
import pytest
from sqlmodel import Session

from news2douyin.export_weekly.models import ExportReading, ExportWatch
from news2douyin.export_weekly.needs import weekly_matter, weekly_owner
from news2douyin.storage.db import create_schema, make_engine
from news2douyin.storage.utils import dumps
from news2douyin.trade_needs import service as needs
from news2douyin.trade_observations import MonthlyQuery
from news2douyin.trade_review import observations
from test_postgres_integration import postgres_url  # noqa: F401


def at(day):
    return datetime(2026, 12, day, tzinfo=timezone.utc)


@pytest.fixture(params=['sqlite', 'postgres'])
def ledger_db(request, tmp_path):
    database = (f'sqlite:///{tmp_path}/observation.db' if request.param == 'sqlite'
                else request.getfixturevalue('postgres_url'))
    engine = make_engine(database)
    create_schema(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def amount(month, market=842, classification='H6', source='un_comtrade', currency=None):
    return MonthlyQuery('trade_value', 156, market, 'X', classification, '850152', month, source, currency)


def payload(query, value, revision='release-a', *, qty=None, qty_unit='kg', components=None, files=None):
    missing = value is None
    return dict(contract_version=1, query=query.params(), value=value,
                unit='percent' if query.metric == 'import_share' else query.currency or 'USD',
                quantity=dict(value=qty, unit=qty_unit) if qty is not None else None, components=components,
                coverage=dict(publication='published', local='missing' if missing else 'verified',
                              record='unknown' if missing else 'present', reason=None),
                evidence=dict(provider='UN Comtrade', revision=revision,
                              files=[dict(file_id=1, task_id=2, sha256='a'*64)] if files is None else files))


def bind(engine, monkeypatch, matter, query, *, day=1, owner=None):
    owner = owner or matter
    monkeypatch.setattr(needs, '_stamp', lambda: at(day).isoformat())
    with Session(engine) as session:
        needs.save_matter(session, matter, '关税与出口数据研究')
        [need] = needs.replace_subscriptions(session, owner, matter, [query])
        session.commit()
    return need


def test_revision_cutoff_shared_links_and_withdrawn_history(ledger_db, monkeypatch):
    query = amount('202604')
    key = bind(ledger_db, monkeypatch, 'matter-a', query)
    files = [dict(file_id=1, task_id=2, sha256='a'*64), dict(file_id=2, task_id=2, sha256='b'*64)]
    with Session(ledger_db) as session:
        initial, created = observations.record(session, 'matter-a', key, payload(query, 175, files=files),
                                               observed_at=at(2))
        assert created and initial['version'] == 1
        session.commit()
    assert bind(ledger_db, monkeypatch, 'matter-b', query, day=4) == key
    with Session(ledger_db) as session:
        duplicate, created = observations.record(session, None, key, payload(query, 175, files=files[::-1]),
                                                 observed_at=at(5))
        assert not created and duplicate == initial
        correction, created = observations.record(session, None, key, payload(query, 225, revision='release-b'),
                                                  observed_at=at(6))
        assert created and correction['version'] == 2
        session.commit()
    with Session(ledger_db) as session:
        assert observations.latest(session, 'matter-a', as_of=at(6)) == [initial]
        assert observations.latest(session, 'matter-a', as_of=at(7)) == [correction]
        assert observations.latest(session, 'matter-b', as_of=at(3)) == []
        assert observations.latest(session, 'matter-b', as_of=at(4)) == []
        assert observations.latest(session, 'matter-b', as_of=at(5)) == [initial]
        assert observations.changes(session, at(4), at(5)) == [('matter-b', at(4))]
        assert {matter for matter, _ in observations.changes(session, at(6), at(7))} == {'matter-a','matter-b'}
        needs.replace_subscriptions(session, 'matter-a', None, ())
        session.commit()
    with Session(ledger_db) as session:
        assert observations.requests(session, 'matter-a') == []
        assert observations.latest(session, 'matter-a') == [correction]


def test_registered_only_refresh_and_validation_keeps_prior_state(ledger_db, monkeypatch):
    query = amount('202604')
    key = bind(ledger_db, monkeypatch, 'matter-a', query)
    expected = payload(query, 0)
    calls = []

    class Available:
        def monthly(self, request):
            # Peer I/O has no open SQL transaction, including capability discovery.
            assert ledger_db.pool.checkedout() == 0
            calls.append(request)
            return expected

    def before_record(session):
        calls.append('lease check')

    result = observations.refresh_need(ledger_db, key, client_factory=Available, clock=lambda: at(3),
                                       before_record=before_record)
    assert calls == [query, 'lease check']
    assert result['created'] == 1 and result['results'][0]['payload']['value'] == 0

    class NotAvailable:
        def monthly(self, request):
            raise HTTPException(504, '测试：读取超时')

    failed = observations.refresh_need(ledger_db, key, client_factory=NotAvailable, clock=lambda: at(4))
    assert failed['errors'] == [dict(need_id=key, error='测试：读取超时', http_status=504)]
    with Session(ledger_db) as session:
        assert observations.latest(session, 'matter-a') == result['results']
        wrong = payload(amount('202605'), 17)
        with pytest.raises(ValueError, match='统计口径'):
            observations.record(session, 'matter-a', key, wrong, observed_at=at(5))
        session.rollback()
        with pytest.raises(LookupError):
            observations.record(session, 'other', key, expected, observed_at=at(5))
    assert observations.refresh(ledger_db, 'matter-a', client_factory=Available, clock=lambda: at(6))['created'] == 0
    with pytest.raises(LookupError):
        observations.refresh(ledger_db, 'matter-a', need_id='0'*64, client_factory=Available)


def _point(query, value, **optional):
    return dict(need_id=needs.need_key(query), version=1, observed_at=at(6).isoformat(),
                fingerprint='a'*64, origin='ledger', payload=payload(query, value, **optional))


def test_comparisons_supply_descriptions_only_with_compatible_points():
    values = {'202504':90, '202505':100, '202506':110,
              '202604':150, '202605':175, '202606':160}
    points = [_point(amount(month), value, qty=2 if month.startswith('2026') else 1)
              for month, value in values.items()]
    points.append(_point(amount('202605', market=392), 0))
    points.append(_point(amount('202605', market=124, classification='H5'), 21))
    points.append(_point(amount('202605', market=276, source='gacc', currency='CNY'), 21))
    points.append(_point(amount('202605', market=826), None))
    compared = observations.comparisons(points)
    assert compared['status'] == 'descriptive'
    assert '无法识别政策效果' in compared['note']
    [quarter] = compared['season']
    assert (quarter['period'], quarter['baseline_period'], quarter['current'], quarter['baseline']) == (
        '2026-Q2', '2025-Q2', 485, 300)
    assert len(quarter['current_refs']) == len(quarter['baseline_refs']) == 3
    assert quarter['quantity_comparison'] == dict(unit='kg', current=6, baseline=3, difference=3, relative_pct=100)
    may = next(row for row in compared['yoy'] if row['period'] == '202605')
    assert may['relative_pct'] == 75
    [peer] = compared['markets']
    assert (peer['market_code'], peer['baseline_market_code'], peer['current'], peer['baseline']) == (842, 392, 175, 0)
    assert peer['relative_pct'] is None
    [delta] = compared['period_delta']
    assert (delta['period'], delta['baseline_period'], delta['difference']) == ('202606','202605',-15)
    assert observations.comparisons(points[:2])['season'] == []
    assert observations.comparisons(points[-1:])['status'] == 'insufficient_data'


def test_same_quarter_share_reuses_denominators_and_returns_percentage_points():
    points = []
    for year, monthly in (('2025', [(1,100), (2,100), (1,200)]),
                          ('2026', [(3,10), (4,20), (5,70)])):
        for month, (num, den) in enumerate(monthly, 4):
            query = MonthlyQuery('import_share', 842, 156, 'M', 'H6', '850152', f'{year}{month:02}')
            points.append(_point(query, num/den*100, components=dict(partner_usd=num, world_usd=den)))
    [same_quarter] = observations.comparisons(points)['season']
    assert (same_quarter['current'], same_quarter['baseline'], same_quarter['difference']) == (12, 1, 11)
    assert same_quarter['unit'] == 'percent'
    assert same_quarter['relative_pct'] is None


def test_v1_weekly_archive_adapts_without_rewriting_old_reading(ledger_db, monkeypatch):
    watch = ExportWatch(key='watch-1', matter='old-reading-matter', title='旧报道复查', source='https://example.com/',
                        market='us', hs='850152', classification='H6', effective='2026-06-01',
                        mechanism='实际数据可追溯', created='2026-12-01T00:00:00Z')
    query = amount('202606')
    matter = weekly_matter(watch)
    key = bind(ledger_db, monkeypatch, matter, query, owner=weekly_owner(watch.key))
    watch_id = watch.key
    result = payload(query, 12, qty=3)
    point = dict(contract_version=1, query=result['query'], coverage_detail=result['coverage'],
                 usd=result['value'], qty=3, unit='kg', evidence=result['evidence'])
    old = dumps(dict(baseline=dict(usd=5), target=point, share=None))
    with Session(ledger_db) as session:
        session.add(watch)
        session.flush()
        session.add(ExportReading(watch=watch_id, version=1, observed='2026-12-02T00:00:00Z', payload=old))
        session.commit()
    with Session(ledger_db) as session:
        assert observations.latest(session, matter, as_of=at(2)) == []
        [converted] = observations.latest(session, matter, as_of=at(2) + timedelta(microseconds=1))
        assert (converted['origin'], converted['need_id'], converted['watch_id']) == ('weekly', key, watch_id)
        assert converted['payload']['value'] == 12 and converted['payload']['quantity']['value'] == 3
        assert observations.changes(session, at(2), at(3)) == [(matter, at(2))]
        assert session.get(ExportReading, (watch_id, 1)).payload == old

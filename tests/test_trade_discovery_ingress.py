from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from threading import Event

import pytest
from sqlmodel import SQLModel, Session, select

from news2douyin.candidates.models import SourceReport
from news2douyin.candidates.service import record_reports
from news2douyin.geoeconomics import service as geoeconomics
from news2douyin.geoeconomics.models import PolicyDocument
from news2douyin.intake.lake import Lake
from news2douyin.flow.models import FlowObservation, FlowSubscription, FlowDelivery, FlowMaterialHead
from news2douyin.policy_sources.models import PolicySourceDocument, PolicySourceVersion
from news2douyin.storage.db import create_schema, make_engine
from news2douyin.trade_discovery import ingress
from news2douyin.trade_discovery.contracts import Evidence
from news2douyin.trade_discovery.ingress_models import DiscoveryInput
from test_postgres_integration import postgres_url  # noqa: F401


START = '2025-07-02T00:00:00Z'
END = '2025-07-03T00:00:00Z'
TITLE = 'Tariffs for copper imports take effect'
POLICY = 'https://official.example/copper'


@pytest.fixture(params=['sqlite', 'postgres'])
def engine(request, tmp_path):
    url = f'sqlite:///{tmp_path}/ingress.db' if request.param == 'sqlite' else request.getfixturevalue('postgres_url')
    db = make_engine(url)
    SQLModel.metadata.create_all(db, tables=[SourceReport.__table__, PolicyDocument.__table__,
        PolicySourceDocument.__table__, PolicySourceVersion.__table__, DiscoveryInput.__table__,
        FlowObservation.__table__, FlowSubscription.__table__, FlowDelivery.__table__, FlowMaterialHead.__table__])
    try:
        yield db
    finally:
        db.dispose()


def test_native_report_first_archive_is_replayed_in_exact_range(engine):
    report = dict(url=POLICY, title=TITLE, content='The first published rate was 5 percent.')
    with Session(engine) as session:
        one, noise = record_reports(session, [report, dict(report, title='The local barista won a medal')],
                                    provider='press', batch='batch-1', observed_at=START)
        later, = record_reports(session, [report], provider='press', batch='batch-2', observed_at=END)
        record_reports(session, [dict(report, content='This changed without a new immutable batch.')],
                       provider='press', batch='batch-1', observed_at=START)
        session.commit()
    with Session(engine) as session:
        observations = session.exec(select(FlowObservation).order_by(FlowObservation.id)).all()
        assert {o.evidence_ref for o in observations} == {one, noise, later}
        assert len(observations) == 3  # same-URL correction returns to the first headline; replay is silent
        consumed = [ingress.snapshot(row) for row in ingress.after(session)]
        assert {row.ref_id for row in consumed} == {one, later}
        assert {row.body for row in consumed} == {report['content']}
        dates = select(DiscoveryInput).where(DiscoveryInput.observed_at >= '2025-07-02T00:00:00.000000+00:00',
                                            DiscoveryInput.observed_at < '2025-07-03T00:00:00.000000+00:00')
        edge, = session.exec(dates).all()
        assert ingress.snapshot(edge).ref_id == one
        historical = SourceReport(key='historical-report', provider='press', batch='older-batch', row_index=1,
                                  url=POLICY, title=TITLE, excerpt=report['content'], observed_at=START)
        session.add(historical)
        session.commit()
        cursor, done, scanned = ingress.seed_batch(session, 'reports', '', START, END, 1)
        assert cursor and not done and scanned == 1
        cursor, done, scanned = ingress.seed_batch(session, 'reports', cursor, START, END, 5)
        assert cursor and done and scanned == 2
        session.commit()
        replayed = [ingress.snapshot(row).ref_id for row in ingress.after(session)]
        assert replayed.count(one) == replayed.count(later) == replayed.count(historical.key) == 1
        assert noise not in replayed


def test_preupgrade_report_refresh_publishes_new_pointer_and_rolls_back_together(engine):
    old = SourceReport(key='preupgrade', provider='worldnewsapi', batch='old', row_index=0,
                       url=POLICY, title=TITLE, content='Original.', observed_at=START)
    first = dict(url=POLICY, title=TITLE, content='Original.')
    with Session(engine) as session:
        session.add(old)
        session.commit()
        current, = record_reports(session, [first], provider='worldnewsapi', batch='new', observed_at=END)
        session.commit()
        record_reports(session, [first], provider='worldnewsapi', batch='same', observed_at=END)
        session.commit()
        changed, = record_reports(session, [dict(first, content='Correction.')], provider='worldnewsapi',
                                  batch='corrected', observed_at=END)
        session.rollback()
        observation, = session.exec(select(FlowObservation)).all()
        assert observation.evidence_ref == current
        assert session.get(SourceReport, changed) is None


@pytest.mark.parametrize('kind', ['article', 'newsnow_item'])
def test_unversioned_sources_emit_reversions_and_ignore_delayed_replays(engine, kind):
    from news2douyin.flow.producers import record_newsnow

    def send(session, ordinal, label, delivery):
        clock = f'2025-07-02T00:0{ordinal}:00Z'
        when = f'2025-07-02T01:0{delivery}:00Z'
        if kind == 'article':
            record_reports(session, [dict(url=POLICY, title=label, fetched_at=clock)],
                           provider='press', batch=str(delivery), observed_at=when)
        else:
            board = dict(status='success', kind='hottest', source_id='news', snapshot_reported_at=clock,
                         archive_sha256=str(delivery), archive_ref=f'{delivery}.json', observed_at=when)
            item = dict(native_id='same-story', title=label, observed_list_position=1, excerpt='',
                        canonical_url=POLICY, url=POLICY)
            record_newsnow(session, dict(sources=[dict(board, items=[item])]))
        session.commit()

    with Session(engine) as session:
        for index, (clock, title) in enumerate(((1, 'Policy A'), (2, 'Policy B'), (1, 'Policy A'),
                                                (3, 'Policy A'), (5, 'Policy A'), (4, 'Policy B'))):
            send(session, clock, title, index)
        changes = session.exec(select(FlowObservation).order_by(FlowObservation.id)).all()
        assert [change.title for change in changes] == ['Policy A', 'Policy B', 'Policy A']
        assert len({change.version for change in changes}) == 3


def test_historical_policy_seeds_retain_artifact_and_document_ancestry(engine):
    with Session(engine) as session:
        archived = PolicySourceDocument(key='notice', source_key='gacc', kind='notice', url=POLICY,
                                        title=TITLE, notice_id='notice')
        duplicate = PolicyDocument(key='projected', day='2025-07-02', observed=START, title=TITLE,
                                   url=POLICY, excerpt='Tariffs will increase to 5 percent.', provider='gacc')
        independent = PolicyDocument(key='other', day='2025-07-02', observed=START, title=TITLE,
                                     url=POLICY+'/earlier', excerpt='Copper imports were suspended.', provider='gacc')
        session.add_all([archived, duplicate, independent])
        session.flush()
        session.add(PolicySourceVersion(key='checked-version', document_id='notice', revision=1, semantic_hash='sem',
            sha256='file-hash', url=POLICY, title=TITLE, body=duplicate.excerpt, mime='text/html', filename='notice.html',
            size_bytes=100, fetched_at='2025-07-02T00:00:00+00:00', effective_on='2025-07-02',
            origin='official_republication', policy_document_key='projected'))
        session.commit()
        for source in ('policy', 'documents'):
            cursor, done, scanned = ingress.seed_batch(session, source, '', START, END, 10)
            assert cursor and done and scanned == 1
        session.commit()
        official, material = map(ingress.snapshot, ingress.after(session))
        assert (official.kind, official.ref_id, official.version, official.sha256) == (
            'policy_notice', 'notice', 'checked-version', 'file-hash')
        assert official.provider == 'gacc_republication'
        assert official.matter_id.startswith('policy:') and official.effective_on == '2025-07-02'
        assert material.kind == 'policy_document' and material.ref_id == 'other'


def test_raw_gkg_discovers_non_china_measures_without_altering_geo_projection(tmp_path):
    db = make_engine(f'sqlite:///{tmp_path}/archive.db')
    create_schema(db)
    stamp = '20250702000000'
    titles = ('印度稻米供应中断', 'China announces copper import tariffs', 'Unrelated headline')
    lake = Lake(tmp_path)
    with lake.connection(create=True) as connection:
        connection.execute("""INSERT INTO intake_archives
            (feed, stamp, sha256, md5, compressed_bytes, archive_path, rows, valid_rows, invalid_rows, completed_at)
            VALUES ('gkg_english', ?, 'a', 'b', 0, '', 3, 3, 0, ?)""", [stamp, START])
        for ordinal, title in enumerate(titles, 1):
            connection.execute("""INSERT INTO intake_records_v2
                (feed, stamp, row_index, record_id, document_date, url, title, valid, error, observed_at)
                VALUES ('gkg_english', ?, ?, ?, ?, ?, ?, true, '', ?)""",
                [stamp, ordinal, str(ordinal), stamp, f'{POLICY}/{ordinal}', title, START])
    try:
        counts = geoeconomics.scan(db, tmp_path, date(2025, 7, 2),
                                   datetime.fromisoformat('2025-07-02T02:00:00+00:00'), lambda: None)
        assert counts['candidate_observations'] == 1
        with Session(db) as session:
            document, = session.exec(select(PolicyDocument)).all()
            assert document.title == titles[1]
            snapshots = list(map(ingress.snapshot, ingress.after(session)))
            assert [(item.kind, item.title) for item in snapshots] == [('archive_report', word) for word in titles[:2]]
            assert [item.ref_id for item in snapshots] == [f'gkg:gkg_english:{stamp}:{ordinal}' for ordinal in (1, 2)]
            assert all(item.observed_at == START for item in snapshots)
            assert snapshots[0].url == POLICY + '/1'
            changes = session.exec(select(FlowObservation).where(FlowObservation.kind == 'gdelt_article')).all()
            assert {(change.evidence_ref, change.mode) for change in changes} == {
                (event.ref_id, 'live') for event in snapshots}
    finally:
        db.dispose()


def _write(session, key):
    return ingress.append(session, Evidence(kind='source_report', ref_id=key, version='1',
                          matter_id='matter', provider='press', title=TITLE, body='', url=POLICY,
                          observed_at=START))


def test_postgres_ingress_cursor_follows_commit_order(postgres_url):
    db = make_engine(postgres_url)
    DiscoveryInput.__table__.create(db)
    trying = Event()
    def other_producer():
        with Session(db) as session:
            trying.set()
            seq = _write(session, 'second')
            session.commit()
            return seq
    try:
        with ThreadPoolExecutor(max_workers=1) as executor, Session(db) as first:
            first_seq = _write(first, 'first')
            second = executor.submit(other_producer)
            assert trying.wait(10)
            try:
                with Session(db) as consumer:
                    assert ingress.after(consumer) == []
            finally:
                first.commit()
            assert second.result(10) > first_seq
        with Session(db) as consumer:
            assert [ingress.snapshot(row).ref_id for row in ingress.after(consumer, seq=first_seq)] == ['second']
    finally:
        db.dispose()

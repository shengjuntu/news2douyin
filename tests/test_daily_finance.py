import os

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.attention.lake import AttentionLake
from news2douyin.attention.models import AttentionItem
from news2douyin.finance import feeds, runtime
from news2douyin.finance.models import FinanceDocument, FinanceEdition, FinanceEvidence
from news2douyin.finance.policy import classify
from news2douyin.intake.lake import Lake
from news2douyin.intake.official_models import OfficialEvent
from news2douyin.selection.source_models import SourcePreview
from news2douyin.storage.articles import identity_key
from news2douyin.server.app import create_app
from news2douyin.storage.utils import loads

NOTICE = '商务部公告2026年第44号 公布对原产于欧盟的进口对硝基甲苯发起反倾销立案调查'
NOTICE_URL = 'https://trb.mofcom.gov.cn/myjjdc/art/2026/art_632ad036953c4cb58b3a32bfb8f847e7.html'
REPORT = 'Global Trade Update (November 2026): Accelerating climate action requires trade cooperation'
REPORT_URL = 'https://unctad.org/publication/global-trade-update-november-2026'
WB_URL = 'https://openknowledge.worldbank.org/bitstreams/b89c473c-d071-4aa4-9f4d-174281aaf0be/download'


def test_public_sources_use_real_notice_and_preserve_manual_dates():
    base = feeds.FEEDS['mofcom'].url
    official_html = f'''<ul><li><a href="{NOTICE_URL}">{NOTICE}</a><span>[2026-10-03]</span></li>
        <li><a href="https://outside.example/notice.html">{NOTICE}</a></li></ul>'''
    assert feeds.parse('mofcom', base, official_html) == [feeds.Entry(NOTICE, NOTICE_URL, '2026-10-03')]
    assert feeds.parse('unctad', feeds.FEEDS['unctad'].url,
                       f'<h3><a href="{REPORT_URL}">{REPORT}</a></h3>') == [
        feeds.Entry(REPORT, REPORT_URL, edition_label='November 2026')]
    assert feeds.parse('worldbank', feeds.FEEDS['worldbank'].url,
                       f'<h2><a href="{WB_URL}">Commodity Markets Outlook, October 2026</a></h2>') == [
        feeds.Entry('Commodity Markets Outlook, October 2026', WB_URL, edition_label='October 2026')]


def test_international_and_domestic_classification():
    assert set(classify('中国公布进口大豆关税调整')) == {'trade', 'domestic'}
    assert set(classify('PBOC announces a rate cut')) == {'domestic'}
    assert classify('美联储央行宣布降息') == {}
    assert classify('A股三只个股盘中涨停') == {}
    assert set(classify('Copper supply disruption following major mine closure')) == {'trade'}


def test_edition_report_and_research_flow(tmp_path, monkeypatch):
    from news2douyin.digest.calendar import BEIJING

    db_url = os.getenv("NEWS2DOUYIN_FINANCE_TEST_POSTGRES_URL") or f'sqlite:///{tmp_path / "finance.db"}'
    app = create_app(db_url=db_url, storage_root=str(tmp_path))
    engine = app.state.engine
    now = datetime.now(timezone.utc)
    today = now.astimezone(BEIJING).date().isoformat()
    seen = now.replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    heading = '中国公布进口大豆关税调整'
    original = 'https://finance.example/news/soya'
    # Exercise the normal worker and official metadata parser with a public notice
    # and synthetic observations in this test database.
    monkeypatch.setattr(feeds, 'read_index', lambda feed: {
        'mofcom': [feeds.Entry(NOTICE, NOTICE_URL, '2026-10-03')],
        'unctad': [feeds.Entry(REPORT, REPORT_URL)],
        'worldbank': [feeds.Entry('Commodity Markets Outlook, October 2026', WB_URL, edition_label='October 2026')],
    }[feed])
    with Session(engine) as session:
        session.add(AttentionItem(key='cls:', topic='finance-test', title=heading, url=original,
                    source_id='cls', first_seen=seen, last_seen=seen))
        session.add(AttentionItem(key='wscn:', topic='finance-test', title='中国公布进口大豆关税调整',
                    url=original + '?utm_source=newsnow', source_id='wallstreetcn', first_seen=seen, last_seen=seen))
        session.add(AttentionItem(key='noise:', topic='finance-test', title='A股三只个股盘中涨停',
                    url='https://finance.example/noise', source_id='cls', first_seen=seen, last_seen=seen))
        session.add(AttentionItem(key='other:', topic='finance-test', title='中国公布降准决议',
                    url='https://finance.example/other', source_id='an_unselected_feed', first_seen=seen, last_seen=seen))
        event_url = 'https://publisher.example/steel'
        session.add(OfficialEvent(event_id='12345', event_date=today, first_seen=seen, last_seen=seen,
                    ingested_at=seen, source_url=event_url, feed='events_english', stamp='20261003011500', row_index=1))
        session.add(SourcePreview(key=identity_key({'url': event_url}), source_url=event_url,
                    title='EU opens new tariff investigation on steel imports', fetched_at=seen))
        session.commit()
    lake = Lake(tmp_path)
    with lake.connection(create=True) as connection:
        # Schema column names are specified rather than relying on positional archive layouts.
        assert 'intake_archives' in lake.tables(connection)
        connection.execute("""INSERT INTO intake_archives
            (feed, stamp, sha256, md5, compressed_bytes, archive_path, rows, valid_rows, invalid_rows, completed_at)
            VALUES ('gkg_english', '20261003011500', 'a', 'b', 0, '', 1, 1, 0, ?)""", [seen])
        connection.execute("""INSERT INTO intake_records_v2
            (feed, stamp, row_index, record_id, document_date, url, title, valid, error, observed_at)
            VALUES ('gkg_english', '20261003011500', 1, 'demo', '20261003011500', ?,
             'Copper supply disruption following major mine closure', true, '', ?)""",
            ['https://publisher.example/mine', seen])
    # Ensure all fixtures are earlier than the exclusive edition cutoff.
    monkeypatch.setattr(runtime, 'datetime', type('AdvancingClock', (datetime,), {
        'now': classmethod(lambda cls, tz=None: datetime.now(tz) + timedelta(seconds=2))}))
    client = TestClient(app)
    assert client.get('/radar').status_code == 200
    assert '每日财经' in client.get('/radar').text
    assert client.post('/radar/finance', data={'day': today}, follow_redirects=False).status_code == 303
    assert app.state.finance_worker.run_once()
    trade = client.get('/radar/finance').text
    domestic = client.get('/radar/finance', params={'day': today, 'view': 'domestic'}).text
    assert trade.count(f'. {heading}</h2>') == 1
    assert domestic.count(f'. {heading}</h2>') == 1
    assert '盘中涨停' not in domestic
    assert 'Copper supply disruption' in trade
    assert 'EU opens new tariff investigation on steel imports' in trade
    assert REPORT in trade
    with Session(engine) as session:
        edition = session.get(FinanceEdition, today)
        published = loads(edition.payload, {})
        first_key = published['order']['domestic'][0]
        assert published['stats']['official_emitted'] == 1
        assert first_key in published['order']['domestic']
        assert len(published['cards'][first_key]['sources']) == 2
        assert session.get(FinanceEvidence, first_key)
        reports = list(session.exec(select(FinanceDocument).where(FinanceDocument.feed == 'unctad')))
        report_key = 'finance-doc:' + reports[0].key
    assert client.get('/research/market-impact', params={'candidate_key': first_key}).status_code == 200
    assert client.get('/research/finance-source', params={'key': first_key}).status_code == 200
    cases = []
    for goal in ('验证事件起点', '继续核对其他资料'):
        response = client.post('/research/finance-source', data={'key': first_key, 'goal': goal},
                               follow_redirects=False)
        assert response.status_code == 303, response.text
        cases.append(response.headers['location'].split('/')[-1])
    for case in cases:
        library = client.get('/research/materials', params={'case_id': case})
        assert library.status_code == 200 and '加入此课题' in library.text
        for _ in range(2):
            assert client.post('/research/materials/pin', data={'case_id': case, 'key': report_key},
                               follow_redirects=False).status_code == 303
        sources = client.get('/api/research/cases/' + case).json()['sources']
        assert len(sources) == 2
        reference = next(item for item in sources if item['url'] == REPORT_URL)
        assert reference['provenance']['finance_key'] == report_key
        assert reference['provenance']['requires_original_text']
    assert client.get('/research/materials', params={'q': 'Commodity', 'institution': 'worldbank'}).status_code == 200
    assert 'Commodity Markets Outlook' in client.get('/research/materials').text
    assert client.post('/radar/finance', data={'day': '2026-10-03'}, follow_redirects=False).status_code == 303
    assert app.state.finance_worker.run_once()
    official = client.get('/radar/finance?day=2026-10-03')
    assert NOTICE in official.text and NOTICE_URL in official.text
    assert client.post('/radar/finance', data={'day': today}, follow_redirects=False).status_code == 303
    assert app.state.finance_worker.run_once()
    with Session(engine) as session:
        assert session.get(FinanceEdition, today).revision == 2
        assert len(session.exec(select(FinanceDocument)).all()) == 3
        assert len(session.exec(select(FinanceEvidence)).all()) == 4


def test_report_changes_publish_once_without_fake_date(engine):
    url = REPORT_URL
    old = feeds.Entry(REPORT, url, edition_label='November 2026')
    new = feeds.Entry(REPORT + ' (revised)', url, edition_label='November 2026')
    with Session(engine) as session:
        feeds.record(session, 'unctad', [old], '2026-12-01T03:00:00Z')
        session.commit()
        feeds.record(session, 'unctad', [new], '2026-12-02T03:00:00Z')
        session.commit()
        feeds.record(session, 'unctad', [new], '2026-12-03T03:00:00Z')
        session.commit()
        items = session.exec(select(FinanceDocument).order_by(FinanceDocument.revision)).all()
    assert [(item.revision, item.edition_day, item.published) for item in items] == [
        (1, '', ''), (2, '2026-12-02', '')]



def test_newsnow_reads_original_daily_snapshot_and_count_state(tmp_path):
    from news2douyin.attention.lake import _stamp
    from news2douyin.storage.utils import dumps

    lake = AttentionLake(tmp_path)
    first = '2026-12-01T03:00:00Z'
    within = '2026-12-02T03:00:00Z'
    with lake._connect() as db:
        db.executemany('INSERT INTO attention_observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', [
            [id_, source, source, 'hottest', 'cn_platform', status, when, _stamp(when), '', '',
             content, 'fixture', 'checksum', 1, ''] for id_, source, status, when, content in [
                ('1', 'cls', 'success', first, 'previous'),
                ('2', 'cls', 'success', within, 'changed'),
                ('3', 'wallstreetcn', 'failed', within, ''),
                ('4', 'wallstreetcn', 'empty', within, ''),
            ]])
        db.executemany('INSERT INTO attention_content_items VALUES (?,?,?,?,?)', [
            [content, item_key, 'cls', 1, dumps({'title': title})] for content, item_key, title in [
                ('previous', 'old', '昨日报道'), ('changed', 'old', '来自旧快讯'), ('changed', 'new', '新增报道'),
            ]])
    coverage, items = lake.first_observations(('cls', 'wallstreetcn'), '2026-12-02T00:00:00Z',
                                              '2026-12-03T00:00:00Z')
    assert coverage == {'cls': {'success': 1}, 'wallstreetcn': {'failed': 1, 'empty': 1}}
    assert [(item['key'], item['title'], item['archive_ref']) for item in items] == [('new', '新增报道', 'fixture')]

"""Deterministic, isolated snapshots, fetched notice evidence and HTTP controls."""

import csv
import json
from datetime import datetime, timedelta, timezone
from io import StringIO

from fastapi.testclient import TestClient
import pytest
from sqlmodel import Session, select

from test_postgres_integration import postgres_url  # noqa: F401
from news2douyin.flow.models import FlowObservation
from news2douyin.policy_sources import fetch, official, service, signals
from news2douyin.policy_sources.models import PolicySignal, PolicySnapshot, PolicySourceJob
from news2douyin.policy_sources.registry import SOURCES, MONITORS, CSL_URL, notice_source
from news2douyin.policy_sources.runtime import PolicySourceWorker
from news2douyin.server.app import create_app
from news2douyin.server.trade_policy import PAGE, API

NOW = datetime(2026, 12, 10, 18, tzinfo=timezone.utc)
MF = 'https://gss.mof.gov.cn/gzdt/zhengcefabu/202611/t20261109_4004260.htm'
US = 'https://www.govinfo.gov/content/pkg/FR-2026-12-10/html/2026-25027.htm'
EL = 'Entity List (EL) - Bureau of Industry and Security'
FIELDS = sorted(signals.REQUIRED | {'source_list_url', 'ids'})


def csv_data(rows, names=FIELDS):
    out = StringIO()
    writer = csv.DictWriter(out, fieldnames=names)
    writer.writeheader()
    for uid, source, name, *extra in rows:
        writer.writerow(dict(_id=uid, source=source, name=name, **(extra[0] if extra else {})))
    return out.getvalue().encode('utf-8-sig')


def sample(n=10010):
    return [(str(i), EL if i % 8 == 0 else 'list' + str(i % 8), 'Party ' + str(i)) for i in range(n)]


@pytest.fixture(autouse=True)
def offline_policy(monkeypatch):
    for key in ('SOURCES_AUTO', 'USE_ENV_PROXY'):
        monkeypatch.setenv('NEWS2DOUYIN_POLICY_' + key, '0')


def test_parse_separates_lists_ignores_spacing_and_metadata():
    rows = [('1', EL, 'Example Inc.'), ('1', 'Other', 'Other Name')]
    a = signals.parse_csv(csv_data(rows))
    b = signals.parse_csv(csv_data([rows[1], ('1', EL, 'Example   Inc.', {'source_list_url': 'new'})]))
    assert signals.compare(a, b) == []
    for bad in (
        b'',
        b'<html>Unavailable',
        csv_data([]),
        csv_data(rows + rows),
        csv_data([('', 'list', 'a')]),
        csv_data(rows) + b'broken,row',
        csv_data([('1', 'x', 'a\x00b')]),
    ):
        with pytest.raises(ValueError):
            signals.parse_csv(bad)
    with pytest.raises(ValueError, match='分表'):
        signals.compare(a, signals.parse_csv(csv_data(rows[:1])))


def test_mass_change_does_not_generate_alerts():
    rows = sample(100)
    with pytest.raises(ValueError, match='异常'):
        signals.compare(
            signals.parse_csv(csv_data(rows)),
            signals.parse_csv(csv_data([(k, s, 'replaced') for k, s, _ in rows])),
        )


@pytest.fixture(params=['sqlite', 'postgres'])
def policy_database(request, tmp_path):
    return (
        request.getfixturevalue('postgres_url')
        if request.param == 'postgres'
        else f'sqlite:///{tmp_path}/policy.db'
    )


def test_csl_worker_baseline_changes_replay_and_invalid_input(tmp_path, monkeypatch, policy_database):
    app = create_app(db_url=policy_database, storage_root=str(tmp_path))
    engine = app.state.engine
    worker = app.state.policy_source_worker
    client = TestClient(app)
    rows = sample()
    original = csv_data(rows)
    data = original

    def download(url, *, timeout, validate):
        assert validate(url) == CSL_URL
        return url, 'text/csv', data

    monkeypatch.setattr(official, 'download', download)

    def run(t):
        service.queue_scan(engine, 'csl')
        assert worker.step(NOW + timedelta(days=t))

    run(0)
    with Session(engine) as session:
        assert signals.latest(session).row_count == len(rows)
        assert not session.exec(select(PolicySignal)).all()
        assert not session.exec(select(FlowObservation).where(FlowObservation.source == 'csl')).all()
    data = csv_data(list(reversed(rows)))
    run(1)
    assert client.get(API + '/status').json()['snapshot']['revision'] == 1
    revised = rows[1:-1] + [
        ('added', EL, 'New <X>'),
        (rows[-1][0], rows[-1][1], 'changed', {'ids': 'secret-id'}),
    ]
    data = csv_data(revised)
    run(2)
    run(3)
    changes = client.get(
        API + '/events', params=dict(source='csl', start='2026-12-13', end='2026-12-13')
    ).json()
    assert changes['total'] == 3
    assert {item['action'] for item in changes['items']} == {'added', 'removed', 'changed'}
    assert all(not i['effective'] and not i['published'] for i in changes['items'])
    assert 'secret-id' not in json.dumps(changes)
    assert client.get(API + '/events?q=New').json()['total'] == 1
    assert client.get(API + '/events?q=%25').json()['total'] == 0
    assert client.get(API + '/events?end=2026-12-12').json()['total'] == 0
    assert client.get(PAGE + '/snapshots/1').content == original
    assert client.get(PAGE + '/snapshots/2').content == data
    assert client.get(PAGE + '/snapshots/3').status_code == 404
    html = client.get(PAGE).text
    assert 'New &lt;X&gt;' in html and 'secret-id' not in html
    with Session(engine) as session:
        assert (
            len(session.exec(select(FlowObservation).where(FlowObservation.kind == 'screening_change')).all())
            == 3
        )
        assert signals.latest(session).revision == 2
    data = csv_data(rows[:5])
    run(4)
    status = client.get(API + '/status').json()
    assert status['snapshot']['revision'] == 2
    assert next(s for s in status['sources'] if s['source_key'] == 'csl')['state'] == 'retry'
    data = original
    run(5)
    assert client.get(API + '/events').json()['total'] == 6
    with Session(engine) as session:
        assert session.get(PolicySnapshot, 3).sha256 == session.get(PolicySnapshot, 1).sha256
    version = client.get(API + '/status').json()['snapshot']
    service._artifact_path(tmp_path, version['sha256']).write_bytes(b'corrupt')
    assert client.get(PAGE + '/snapshots/3').status_code == 409
    with pytest.raises(ValueError, match='完整性'):
        signals.prepare(engine, tmp_path, csv_data(revised))


def test_bis_exact_issuer_number_date_and_rule(monkeypatch):
    src = SOURCES['bis']
    item = dict(
        title='Final Rule',
        publication_date='2026-12-10',
        document_number='2026-25027',
        agencies=[{'slug': 'industry-and-security-bureau'}],
    )

    def entries():
        return fetch.catalogue_entries(
            src, src.index, 'application/json', json.dumps({'results': [item]}).encode()
        )

    assert entries()[0].url == US
    item['agencies'] = []
    with pytest.raises(ValueError):
        entries()
    for url in (
        US.replace('www.govinfo.gov', 'www.federalregister.gov'),
        US.replace('www.govinfo.gov', 'govinfo.gov.evil.net'),
        US.replace('https://', 'http://'),
        US.replace('2026-25027.htm', '../2026-25027.htm'),
        CSL_URL,
    ):
        with pytest.raises(ValueError):
            notice_source(url)
    with pytest.raises(ValueError):
        MONITORS['csl'].checked(CSL_URL + '?other=1')
    raw = """<html><pre>[Federal Register Volume 91, Number 236 (Thursday, December 10, 2026)]
[FR Doc No: 2026-25027]

DEPARTMENT OF COMMERCE

Bureau of Industry and Security

15 CFR Parts 730

Export Administration Regulations

AGENCY: Bureau of Industry and Security, Commerce.

ACTION: Final rule.

SUMMARY: Test material for a rule notice, full text as supplied.

DATES: This rule is effective December 8, 2026.
</pre></html>""".encode()
    data = raw
    monkeypatch.setattr(fetch, 'safe_fetch', lambda url, **kw: (url, 'text/html', data))
    cap = fetch.read_notice(src, US)
    assert (cap.published_at, cap.effective_on, cap.notice_number) == (
        '2026-12-10',
        '2026-12-08',
        'FR 2026-25027',
    )
    assert cap.title == 'Export Administration Regulations'
    data = raw.replace(b'Final rule', b'Proposed rule')
    assert fetch.read_notice(src, US).effective_on == ''
    for change in [
        (b'2026-25027', b'2026-99999'),
        (b'December 10', b'December 11'),
        (b'Bureau of Industry', b'Other'),
    ]:
        data = raw.replace(*change)
        with pytest.raises(ValueError):
            fetch.read_notice(src, US)


def test_chinese_tax_initial_and_followup(policy_database, tmp_path, monkeypatch, request):
    from news2douyin.storage.db import make_engine, create_schema

    engine = make_engine(policy_database)
    request.addfinalizer(engine.dispose)
    create_schema(engine)
    source = SOURCES['tariff_cn']
    worker = PolicySourceWorker(engine, tmp_path)
    title = '国务院关税税则委员会关于调整有关商品加征关税措施的公告'
    index = f'<a href="./202611/t20261109_4004260.htm">{title}</a>'
    article = f"""<meta name="ArticleTitle" content="{title}"><meta name="PubDate" content="2026-11-09">
    <article><p>税委会公告2026年第6号</p><p>自2026年11月10日13时01分起，继续暂停实施有关措施。</p>
    <p>国务院关税税则委员会</p><p>2026年11月9日</p></article>"""
    monkeypatch.setattr(
        fetch,
        'safe_fetch',
        lambda url, **kw: (url, 'text/html', (index if url == source.index else article).encode()),
    )
    service.queue_scan(engine, source.key)
    assert worker.step(NOW)
    assert PolicySourceWorker(engine, tmp_path).step(NOW)
    with Session(engine) as session:
        first = session.exec(select(PolicySignal)).one()
        assert session.exec(select(FlowObservation)).one().mode == 'history'
        assert (first.source, first.topic, first.action) == ('tariff_cn', 'tariff', 'initial')
        assert (first.published, first.effective) == ('2026-11-09', '2026-11-10')
    service.queue_notice(engine, MF)
    assert worker.step(NOW)
    article = article.replace('有关措施', '部分措施')
    service.queue_notice(engine, MF)
    assert worker.step(NOW + timedelta(days=1))
    with Session(engine) as session:
        rows = session.exec(select(PolicySignal).order_by(PolicySignal.observed_at)).all()
        assert [r.action for r in rows] == ['initial', 'revision']
        assert rows[1].previous_ref == rows[0].current_ref
        assert (
            session.exec(select(FlowObservation).where(FlowObservation.version == rows[1].current_ref))
            .one()
            .mode
            == 'live'
        )
        assert service.get_evidence(session, rows[0].current_ref)['notice_number'] == '税委会公告2026年第6号'


def test_realistic_mirror_types_and_title_prefix(monkeypatch):
    mirror = 'https://www.chinaport.gov.cn/policy/document/index.html?catalogId=100&contentId=200'
    obj = {
        'source': '海关总署',
        'contentId': 200,
        'title': '海关总署公告2026年第1号',
        'articleContent': '关于某产品进口检疫要求的公告。有关产品的进口要求依据正式公告执行。',
    }
    monkeypatch.setattr(
        fetch,
        'safe_fetch',
        lambda url, **kw: (url, 'text/html;charset=utf-8', json.dumps(dict(status='1', data=obj)).encode()),
    )
    assert fetch.read_notice(SOURCES['gacc'], mirror).origin == 'official_republication'
    obj['contentId'] = '300'
    with pytest.raises(ValueError, match='编号'):
        fetch.read_notice(SOURCES['gacc'], mirror)
    cap = '商务部等8部门关于印发《数字贸易重点领域指导目录》的通知'
    text = '【发布文号】商服贸函〔2026〕600号\n有关部门印发本目录，请相关单位贯彻执行。'
    assert cap in fetch._notice_title(SOURCES['mofcom'], fetch.Reader(''), text, cap)[0]


def test_dashboard_queue_schedules_and_filters(tmp_path, monkeypatch):
    app = create_app(db_url=f'sqlite:///{tmp_path}/site.db', storage_root=str(tmp_path))
    client = TestClient(app)
    assert client.get('/radar/world').text.count('href="' + PAGE + '"') >= 1
    assert client.get(PAGE + '?start=&end=').status_code == 200
    for bad in ['source=x', 'action=disable', 'start=2026-12-31&end=2026-12-01', 'page=0', 'q=%00']:
        assert client.get(API + '/events?' + bad).status_code == 422
    assert client.post(PAGE + '/scan', data={'source': 'unknown'}).status_code == 400
    assert (
        client.post(
            PAGE + '/scan', data={'source': 'all'}, headers={'Origin': 'https://other.test'}
        ).status_code
        == 403
    )
    assert (
        client.post('/admin/sources/policy/csl', data={'mode': 'on', 'interval_minutes': 1440}).status_code
        == 200
    )
    for _ in range(2):
        assert client.post(PAGE + '/scan', data={'source': 'all'}, follow_redirects=False).status_code == 303
    with Session(app.state.engine) as s:
        jobs = s.exec(select(PolicySourceJob)).all()
        assert len(jobs) == 5 and {j.source_key for j in jobs} == set(MONITORS)
        assert service.schedule_settings(s, 'csl')['enabled']

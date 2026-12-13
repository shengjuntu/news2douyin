from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.policy_goods.models import PolicyGoodsRelation
from news2douyin.policy_sources import fetch
from news2douyin.policy_sources.models import PolicySourceDocument
from news2douyin.server import policy_sources
from news2douyin.server.app import create_app
from news2douyin.trade_needs.models import TradeResearchMatter

PAGE = '/workbench/policy-evidence'
NOTICE = 'https://www.mofcom.gov.cn/zwgk/zcfb/art/2025/art_sample.html'
TEXT = '海关商品编号850152。适用于额定功率大于750W且不超过75kW的设备。<script>TEST_TEXT</script>'
NOW = datetime(2025, 11, 3, 10, tzinfo=timezone.utc)


def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_POLICY_SOURCES_AUTO', '0')
    app = create_app(db_url=f'sqlite:///{tmp_path}/ui.db', storage_root=str(tmp_path/'runs'))
    return app, TestClient(app)


def archive(app, client, monkeypatch, caption='商务部2025年测试公告', text=TEXT):
    data = f'<html><article>{text}</article></html>'.encode()
    monkeypatch.setattr(fetch, 'read_notice', lambda *_: fetch.Capture(
        NOTICE, caption, text, 'text/html', data, '2025-11-02', '2025-11-01',
        '2026-01-01', '测试第2号',
    ))
    result = client.post(PAGE+'/queue', data={'url': NOTICE}, follow_redirects=False)
    assert result.status_code == 303
    assert app.state.policy_source_worker.step(NOW)
    with Session(app.state.engine) as session:
        row = session.exec(select(PolicySourceDocument)).one()
        return row.latest_version_id, data


def test_attachment_reparse_uses_archived_bytes_and_preserves_failed_version(tmp_path, monkeypatch):
    from datetime import timedelta
    from news2douyin.policy_sources import service
    from news2douyin.trade_discovery import ingress

    app, client = app_client(tmp_path, monkeypatch)
    worker = app.state.policy_source_worker
    attachment = 'https://www.mofcom.gov.cn/attach/test.pdf'
    raw = b'%PDF-fixture for controlled text extraction'
    text = '出口许可证的适用商品包括下列物项。'
    monkeypatch.setattr(fetch, 'read_notice', lambda *_: fetch.Capture(
        NOTICE, '商务部公告', TEXT, 'text/html', TEXT.encode(),
        attachments=(fetch.Entry(attachment, '出口商品目录'),)))
    monkeypatch.setattr(fetch, '_fetch', lambda *_args, **_kwargs: (attachment, 'application/pdf', raw))
    monkeypatch.setattr(fetch, '_pdf', lambda data: ('', '待安装 PDF 解析组件'))
    service.queue_notice(app.state.engine, NOTICE)
    assert worker.step(NOW) and worker.step(NOW)
    with Session(app.state.engine) as session:
        doc = session.exec(select(PolicySourceDocument).where(PolicySourceDocument.kind == 'attachment')).one()
        doc_id, first_id = doc.key, doc.latest_version_id
        assert [item.kind for item in map(ingress.snapshot, ingress.after(session))] == ['policy_notice']
    route = PAGE + '/versions/' + first_id
    assert '用归档原件重新解析' in client.get(route).text
    def no_network(*args, **kwargs):
        raise AssertionError('local repair attempted a network request')

    def extract(data):
        assert data == raw
        return text, ''

    monkeypatch.setattr(fetch, '_fetch', no_network)
    monkeypatch.setattr(fetch, '_pdf', extract)
    def retry():
        return client.post(route+'/reparse', follow_redirects=False)
    assert retry().status_code == retry().status_code == 303
    assert '已排队解析归档原件' in client.get(route).text
    assert worker.step(NOW + timedelta(days=1))
    assert not worker.step(NOW + timedelta(days=1))
    with Session(app.state.engine) as session:
        new, old = service.list_versions(session, doc_id, brief=False)
        assert old['id'] == first_id and not old['body'] and old['extraction_error']
        assert old['fetched_at'] < new['fetched_at']
        assert new['sha256'] == old['sha256'] == sha256(raw).hexdigest()
        assert new['revision'] == 2 and new['body'] == text
        assert new['parent_version_id'] == old['parent_version_id']
        created = [item for item in map(ingress.snapshot, ingress.after(session)) if item.kind == 'policy_attachment']
        assert len(created) == 1 and created[0].version == new['id']
        assert created[0].observed_at == '2025-11-04T10:00:00Z'
    assert retry().headers['location'] == PAGE+'/versions/'+new['id']+'#text-heading'
    assert not worker.step()
    assert text in client.get(PAGE+'/versions/'+new['id']).text
    assert '查看附件最新版本' in client.get(route).text
    assert client.get(route+'/download').content == raw


def test_policy_archive_bound_files_reviews_and_stable_matter(tmp_path, monkeypatch):
    app, client = app_client(tmp_path, monkeypatch)
    sources = client.get(PAGE)
    assert sources.status_code == 200 and '商务部' in sources.text and '海关总署' in sources.text
    assert '定时采集已关闭' in sources.text
    assert client.post(PAGE+'/queue', data={'url': 'http://127.0.0.1/private'}).status_code == 400
    assert client.post(PAGE+'/queue', headers={'Origin': 'https://different.example'},
                       data={'url': NOTICE}).status_code == 403
    version, data = archive(app, client, monkeypatch)
    route = PAGE+'/versions/'+version
    rendered = client.get(route)
    assert rendered.status_code == 200
    assert '&lt;script&gt;TEST_TEXT&lt;/script&gt;' in rendered.text
    assert sha256(data).hexdigest() in rendered.text
    downloaded = client.get(route+'/download')
    assert downloaded.content == data
    assert downloaded.headers['content-disposition'].startswith('attachment')
    assert downloaded.headers['content-type'] == 'application/octet-stream'
    assert downloaded.headers['x-content-type-options'] == 'nosniff'

    assert client.post(route+'/candidates', data={'code': '850152'}, follow_redirects=False).status_code == 303
    with Session(app.state.engine) as session:
        candidate = session.exec(select(PolicyGoodsRelation)).one()
        assert candidate.source_version_id == version
        assert candidate.proposed_code == '850152'
        relation_id = candidate.id
    review = PAGE+'/relations/'+relation_id+'/review'
    assert client.post(review, data={'decision':'confirm', 'expected_revision':1, 'taxonomy':'H6',
                                    'code':'850153', 'note':'税号替换无效'}).status_code == 400
    result = client.post(review, data={'decision':'confirm', 'expected_revision':1,
                                      'taxonomy':'H6', 'note':'逐字核对原文'}, follow_redirects=False)
    assert result.status_code == 303
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_VIEW_PUBLIC_URL', 'https://trade.example.org/portal/')
    display = client.get(result.headers['location'])
    assert 'https://trade.example.org/portal/tariffs/?hs_code=850152' in display.text
    assert '已核对政策原文，目录待核' in display.text and '逐字核对原文' in display.text
    assert client.post(review, data={'decision':'reject', 'expected_revision':1, 'note':'过期审核'}).status_code == 409

    first_matter = client.post(route+'/matter', follow_redirects=False)
    assert first_matter.status_code == 303
    matter_key = parse_qs(urlsplit(first_matter.headers['location']).query)['matter'][0]
    with Session(app.state.engine) as session:
        case = session.get(TradeResearchMatter, matter_key)
        assert case.source_url == NOTICE
        case.note = '编辑者独立研究说明'
        session.commit()
    second_version, _ = archive(app, client, monkeypatch, text=TEXT.replace('750W', '800W'))
    assert second_version != version
    assert client.post(PAGE+'/versions/'+second_version+'/matter',
                       follow_redirects=False).headers['location'] == first_matter.headers['location']
    with Session(app.state.engine) as session:
        assert session.get(TradeResearchMatter, matter_key).note == '编辑者独立研究说明'
    assert client.get(route+'/download').content == data
    assert '历史版本（2）' in client.get(route).text


def test_exact_taxonomy_reference_and_technical_candidate(tmp_path, monkeypatch):
    app, client = app_client(tmp_path, monkeypatch)
    version, _ = archive(app, client, monkeypatch)
    route = PAGE+'/versions/'+version
    statement = '适用于额定功率大于750W且不超过75kW的设备。'
    result = client.post(route+'/relations', follow_redirects=False,
                         data={'relation_type':'use', 'concept':'指定功率段用途', 'excerpt':statement})
    assert result.status_code == 303
    with Session(app.state.engine) as session:
        candidate = session.exec(select(PolicyGoodsRelation)).one()
        assert candidate.proposed_code == ''
        relation_id = candidate.id
    path = PAGE+'/relations/'+relation_id+'/review'
    base = {'decision':'confirm', 'expected_revision':1, 'note':'对照设备用途和完整目录条目',
            'taxonomy':'H6', 'code':'850152', 'verify_catalogue':'true'}
    monkeypatch.setattr(policy_sources, 'trade_view_settings', lambda: ('http://trade.local', 'read-only'))
    calls = []

    def proof(*args, **kwargs):
        calls.append((args,kwargs))
        return {'contract_version':1, 'scheme':'HS', 'edition':'H6', 'edition_year':2022,
                'code':'850152', 'status':'exact', 'reference':{
                    'description':'测试目录条目', 'source_url':'https://example.com/reference/H6.json', 'sha256':'a'*64}}

    monkeypatch.setattr(policy_sources, 'trade_view_get', proof)
    denied = client.post(path, data={**base, 'code':'850153'})
    assert denied.status_code == 502
    assert client.post(path, data=base, follow_redirects=False).status_code == 303
    assert calls[-1][1]['params'] == {'edition':'H6', 'code':'850152'}
    with Session(app.state.engine) as session:
        row = session.get(PolicyGoodsRelation, relation_id)
        assert row.catalogue_sha256 == 'a'*64
        assert row.verification_state == 'official_catalogue'
        assert row.excerpt == statement


def test_trade_policy_tariff_entry_uses_public_url_only(tmp_path,monkeypatch):
    _,client=app_client(tmp_path,monkeypatch)
    monkeypatch.delenv('NEWS2DOUYIN_TRADE_VIEW_PUBLIC_URL',raising=False)
    page='/radar/trade-policy'
    assert '连接关税历史' in client.get(page).text
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_VIEW_PUBLIC_URL','https://tv.test/edge/')
    text=client.get(page).text
    assert 'href="https://tv.test/edge/tariffs/"' in text
    monkeypatch.setenv('NEWS2DOUYIN_TRADE_VIEW_PUBLIC_URL','https://tv.test/edge/?key=private')
    assert 'key=private' not in client.get(page).text

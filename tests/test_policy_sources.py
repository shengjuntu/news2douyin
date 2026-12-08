from datetime import datetime, timezone
from hashlib import sha256

import pytest
from sqlmodel import Session, select

from news2douyin.geoeconomics.models import PolicyDocument
from news2douyin.policy_sources import fetch, service
from news2douyin.policy_sources.registry import MIRROR_HOST, SOURCES, notice_source
from news2douyin.policy_sources.runtime import PolicySourceWorker
from news2douyin.storage.db import create_schema, make_engine


NOTICE = 'https://www.mofcom.gov.cn/zcfb/dwmygl/art/2025/art_abc123.html'
ATTACHMENT = 'https://www.mofcom.gov.cn/attach/table.txt'
MIRROR_NOTICE = f'https://{MIRROR_HOST}/policy/document/index.html?catalogId=10&contentId=20'
FROM_CLOCK = datetime(2026, 12, 1, tzinfo=timezone.utc)


def notice_html(body, ornament=''):
    return f'''<title>商务部 海关总署公告2025年第88号 商品目录</title>
        <meta name="PubDate" content="2025-12-31">
        <nav>{ornament}</nav>
        <article><p>【发文日期】2025年12月30日</p>
        <p>{body}本公告自2026年1月1日起执行。</p>
        <a href="{ATTACHMENT}">正式商品表</a>
        <a href="https://example.com/bad.pdf">外站资料</a></article>'''.encode()


def test_registry_accepts_explicit_announcement_and_approved_attachment_gateway():
    source, url = notice_source(NOTICE + '#part')
    assert (source.key, url) == ('mofcom', NOTICE)
    gateway = ('https://wms.mofcom.gov.cn/api-gateway/jpaas-web-server/front/document/download'
               '?fileName=%E7%9B%AE%E5%BD%95.pdf&fileUrl=opaque%2Babc%3D')
    assert source.checked(gateway, kind='attachment') == gateway
    assert source.attachment_name(gateway) == '目录.pdf'
    for url in (NOTICE.replace('https:', 'http:'), NOTICE.replace('.gov.cn', '.gov.cn.example'),
                NOTICE.replace('/2025/', '/%2E%2E/2025/'), MIRROR_NOTICE + '&catalogId=30'):
        with pytest.raises(ValueError):
            notice_source(url)
    with pytest.raises(ValueError):
        source.checked(gateway.replace('opaque%2Babc%3D', 'https%3A%2F%2Fexample.com'), kind='attachment')


def test_mirror_demands_gacc_source_and_retains_republication(monkeypatch):
    caption = '海关总署公告2026年第162号 化妆品申报'
    raw = dict(status='1', data=dict(title=caption, source='海关总署-海关法规', publishDate='2026-11-24',
               articleContent=('<article><p>本公告自2026年12月1日起施行。申报应填报化妆品信息。</p>'
                               '<p>海关总署</p><p>2026年11月23日</p><p>公告下载链接：</p>'
                               '<p><a href="/eportal/attachDir/customs/公告.pdf">公告.pdf</a></p></article>')))
    def get(url, **options):
        import json
        assert '/cepportalserver/cms/content/detail?catalogId=10&contentId=20' in url
        assert options['url_validator'](url) == url
        return url, 'application/json', json.dumps(raw).encode()
    monkeypatch.setattr(fetch, 'safe_fetch', get)
    result = fetch.read_notice(SOURCES['gacc'], MIRROR_NOTICE)
    assert (result.url, result.origin, result.notice_number) == (
        MIRROR_NOTICE, 'official_republication', '海关总署公告2026年第162号')
    assert (result.published_at, result.issued_on, result.effective_on) == (
        '2026-11-24', '2026-11-23', '2026-12-01')
    raw['data']['source'] = '其他转载'
    with pytest.raises(ValueError, match='未标明海关总署来源'):
        fetch.read_notice(SOURCES['gacc'], MIRROR_NOTICE)


def test_worker_archives_versioned_notice_separately_from_attachment(tmp_path, monkeypatch):
    monkeypatch.delenv('NEWS2DOUYIN_POLICY_SOURCES_AUTO', raising=False)
    listing = SOURCES['mofcom'].index_url
    original = notice_html('现公布2026年公开商品目录。')
    text_table = '海关商品编号\t商品名称\n8426200000\t塔式起重机'.encode()
    fixtures = {listing: ('text/html', f'<a href="{NOTICE}">商务部公告 商品目录</a>'.encode()),
                NOTICE: ('text/html', original), ATTACHMENT: ('text/plain', text_table)}
    def get(url, **options):
        assert options['url_validator'](url) == url
        mime, data = fixtures[url]
        return url, mime, data
    monkeypatch.setattr(fetch, 'safe_fetch', get)
    engine = make_engine(f'sqlite:///{tmp_path}/store.db')
    create_schema(engine)
    worker = PolicySourceWorker(engine, tmp_path)
    service.queue_scan(engine, 'mofcom')
    assert worker.step(FROM_CLOCK)
    assert worker.step(FROM_CLOCK)
    assert worker.step(FROM_CLOCK)
    assert not worker.step(FROM_CLOCK)
    with Session(engine) as session:
        doc, = service.list_documents(session)
        first = service.get_evidence(session, doc['latest_version_id'])
        attachment, = service.list_artifacts(session, first['id'])
        table = service.get_evidence(session, attachment['latest_version_id'])
        assert first['sha256'] == sha256(original).hexdigest()
        assert (first['published_at'], first['issued_on'], first['effective_on']) == (
            '2025-12-31', '2025-12-30', '2026-01-01')
        from news2douyin.flow.models import FlowObservation
        observations = session.exec(select(FlowObservation)).all()
        assert {(item.kind, item.evidence_ref, item.subject_id) for item in observations} == {
            ('policy_notice', first['id'], doc['id']), ('policy_attachment', table['id'], doc['id'])}
        assert table['notice_id'] == doc['id']
        assert table['parent_version_id'] == first['id']
        assert service.read_artifact(tmp_path, table)[0].read_bytes() == text_table
        assert session.get(PolicyDocument, first['policy_document_key']).provider == 'mofcom'
        status = service.source_status(session)[0]
        assert (status['state'], status['found'], status['last_success']) == (
            'ready', 1, FROM_CLOCK.isoformat())
    fixtures[NOTICE] = ('text/html', notice_html('现公布2026年公开商品目录。', '刷新页眉'))
    service.queue_notice(engine, NOTICE)
    assert worker.step(FROM_CLOCK)
    assert len(list((tmp_path / 'policy-sources' / 'objects').glob('*/*'))) == 2
    for raw in (notice_html('修订2026年公开商品目录。'), original):
        fixtures[NOTICE] = ('text/html', raw)
        service.queue_notice(engine, NOTICE)
        assert worker.step(FROM_CLOCK)
    with Session(engine) as session:
        versions = service.list_versions(session, doc['id'])
        assert [row['revision'] for row in versions] == [3, 2, 1]
        assert versions[0]['sha256'] == versions[2]['sha256']
        assert versions[0]['id'] != versions[2]['id']
        assert service.read_artifact(tmp_path, first)[0].read_bytes() == original


def test_reacquiring_same_attachment_promotes_only_readable_improvements(tmp_path):
    from dataclasses import replace
    from datetime import timedelta
    from news2douyin.policy_sources.models import PolicySourceVersion
    from news2douyin.trade_discovery import ingress

    engine = make_engine(f'sqlite:///{tmp_path}/attachment.db')
    create_schema(engine)
    source = SOURCES['mofcom']
    raw = b'original'
    failed = fetch.Capture(ATTACHMENT, '出口公告附件', '', 'text/plain', raw, extraction_error='解析失败')
    partial = replace(failed, body='部分可读', extraction_error=fetch.TRUNCATED_TEXT)
    complete = replace(failed, body='完整正文', extraction_error='')
    with Session(engine) as session:
        job = service._queue(session, source, 'attachment', ATTACHMENT, FROM_CLOCK)
        session.flush()
        service.commit_capture(session, job, failed, tmp_path, source, FROM_CLOCK)
        session.flush()
        first, = service.list_versions(session, job.document_id)
        # 0.83.0 used only the file fingerprint for all parsed states.
        session.get(PolicySourceVersion, first['id']).semantic_hash = first['sha256']
        for days, capture in enumerate((partial, partial, complete, failed, partial, complete), 1):
            service.commit_capture(session, job, capture, tmp_path, source, FROM_CLOCK + timedelta(days=days))
            session.flush()
        session.commit()
        versions = service.list_versions(session, job.document_id, brief=False)
        assert [entry['body'] for entry in versions] == ['完整正文', '部分可读', '']
        assert versions[-1]['id'] == first['id']
        assert len({entry['sha256'] for entry in versions}) == 1
        entries = [ingress.snapshot(row) for row in ingress.after(session)]
        assert [entry.version for entry in entries] == [versions[1]['id'], versions[0]['id']]
        assert entries[0].body == '部分可读'
    engine.dispose()

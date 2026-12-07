from hashlib import sha256

import pytest
from sqlmodel import Session

from news2douyin.desk.models import Watch
from news2douyin.policy_sources.models import PolicySourceDocument, PolicySourceVersion
from news2douyin.storage.db import create_schema, make_engine
from news2douyin.trade_needs import service as needs
from news2douyin.trade_review import service

from test_postgres_integration import postgres_url  # noqa: F401


@pytest.fixture(params=['sqlite','postgres'])
def database(request, tmp_path):
    url = (f'sqlite:///{tmp_path}/test.sqlite' if request.param == 'sqlite'
           else request.getfixturevalue('postgres_url'))
    engine = make_engine(url)
    create_schema(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def test_metadata_and_shared_links_use_one_frozen_packet(database, monkeypatch):
    first = '2026-06-01T01:00:00+00:00'
    later = '2026-06-08T08:00:00+00:00'
    monkeypatch.setattr(needs, '_stamp', lambda: first)
    with Session(database) as session:
        needs.save_matter(session, 'case:shared', '原事项', source_url='https://example.org/original', note='当时的问题')
        session.add(Watch(key='focus-test', name='出口观察', kind='事件', scope='贸易'))
        session.commit()
        service.set_focus(session, 'case:shared', 'focus-test')
        session.commit()
        assert service.focuses_for(session, 'case:shared') == [{'id':'focus-test', 'name':'出口观察'}]
        assert [row.key for row in service.matters_for_focus(session, 'focus-test')] == ['case:shared']
        assert service.build_packet(session, 'case:shared', as_of=first) is None

        frozen = service.build_packet(session, 'case:shared', as_of='2026-06-02T00:00:00+00:00')
        service.pin_packet(session, frozen)
        session.commit()
        monkeypatch.setattr(needs, '_stamp', lambda: later)
        needs.save_matter(session, 'case:shared', '改标题', source_url='https://example.org/updated', note='后来的说明')
        session.commit()

        same = service.build_packet(session, 'case:shared', as_of='2026-06-03T00:00:00+00:00')
        assert same['snapshot_id'] == frozen['snapshot_id']
        assert same['matter']['title'] == '原事项'
        assert same['evidence'][0]['url'].endswith('original')
        assert service.pinned_packet(session, 'case:shared', frozen['snapshot_id']) == frozen
        assert service.pinned_packet(session, 'case:wrong', frozen['snapshot_id']) is None
        assert service.build_packet(session, 'case:shared', as_of='2026-06-09T00:00:00+00:00')['matter']['title'] == '改标题'
        service.set_focus(session, 'case:shared', 'focus-test', active=False)
        session.commit()
        assert not service.matters_for_focus(session, 'focus-test')


def test_archive_revision_at_cutoff_is_only_available_after_it(database, monkeypatch):
    doc_id, old, correction = '1'*64, '2'*64, '3'*64
    matter_id = 'policy:' + sha256(doc_id.encode()).hexdigest()[:40]
    url = 'https://www.mofcom.gov.cn/art/notice'
    monkeypatch.setattr(needs, '_stamp', lambda: '2026-06-01T01:00:00+00:00')
    with Session(database) as session:
        needs.save_matter(session, matter_id, '公告', source_url=url)
        session.add(PolicySourceDocument(key=doc_id, source_key='mofcom', kind='notice',
                     url=url, notice_id=doc_id, latest_version_id=correction))
        session.flush()
        for revision, version, clock in ((1, old, '2026-06-02T12:00:00+00:00'),
                (2, correction, '2026-06-03T12:00:00+00:00')):
            session.add(PolicySourceVersion(key=version, document_id=doc_id, revision=revision,
                semantic_hash=version, sha256=version, url=url, title='公告', body='内容',
                mime='text/html', filename='notice.html', size_bytes=25, fetched_at=clock, origin='official'))
        session.commit()
        boundary = service.build_packet(session, matter_id, as_of='2026-06-03T12:00:00+00:00')
        latest = service.build_packet(session, matter_id, as_of='2026-06-03T12:00:00.000001+00:00')
        assert [row['version'] for row in boundary['evidence']] == [old]
        assert [row['version'] for row in latest['evidence']] == [correction]
        assert boundary['snapshot_id'] != latest['snapshot_id']

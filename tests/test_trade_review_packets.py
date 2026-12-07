from hashlib import sha256

import pytest
from sqlmodel import Session

from news2douyin.desk.models import Watch
from news2douyin.policy_sources.models import PolicySourceDocument, PolicySourceVersion
from news2douyin.storage.db import create_schema, make_engine
from news2douyin.trade_needs import service as needs
from news2douyin.trade_observations import MonthlyQuery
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


def test_weekly_registration_and_edit_follow_exclusive_evidence_cutoff(database, monkeypatch):
    start = '2026-05-31T16:00:00+00:00'
    end = '2026-06-07T16:00:00+00:00'
    following = '2026-06-14T16:00:00+00:00'
    last = '2026-06-21T16:00:00+00:00'
    with Session(database) as session:
        monkeypatch.setattr(needs, '_stamp', lambda: start)
        needs.save_matter(session, 'matter:example', '登记原题', source_url='https://example.org/original')
        session.commit()
        monkeypatch.setattr(needs, '_stamp', lambda: end)
        needs.save_matter(session, 'matter:example', '修正题目', source_url='https://example.org/correction')
        session.commit()
        before, = service.packets_for_week(session, start, end)
        after, = service.packets_for_week(session, end, following)
        assert (before['matter']['title'], before['evidence'][0]['url']) == ('登记原题', 'https://example.org/original')
        assert (after['matter']['title'], after['evidence'][0]['url']) == ('修正题目', 'https://example.org/correction')
        assert service._instant(after['evidence'][0]['observed_at']) == service._instant(end)
        assert after['snapshot_id'] != before['snapshot_id']
        monkeypatch.setattr(needs, '_stamp', lambda: following)
        needs.save_matter(session, 'matter:example', '修正题目', source_url='https://example.org/correction')
        session.commit()
        assert not service.packets_for_week(session, following, last)


def test_weekly_pending_demand_is_cited_once_and_backfill_does_not_compete(database, monkeypatch):
    from news2douyin.export_weekly import edition
    from news2douyin.trade_review.models import TradeMatterFocus

    first = '2026-05-20T00:00:00+00:00'
    start = '2026-05-31T16:00:00+00:00'
    end = '2026-06-07T16:00:00+00:00'
    next_end = '2026-06-14T16:00:00+00:00'
    rice = MonthlyQuery('trade_value', 156, 392, 'X', 'H6', '1006', '202605')
    with Session(database) as session:
        monkeypatch.setattr(needs, '_stamp', lambda: first)
        needs.save_matter(session, 'matter:rice', '稻米', source_url='https://example.org/rice')
        needs.save_matter(session, 'matter:linked', '仅关联焦点')
        session.add(Watch(key='focus-t', name='测试焦点', kind='事件', scope='贸易'))
        session.commit()
        monkeypatch.setattr(needs, '_stamp', lambda: start)
        needs.replace_subscriptions(session, 'manual:rice', 'matter:rice', [rice])
        session.commit()
        monkeypatch.setattr(needs, '_stamp', lambda: '2026-06-05T10:00:00+00:00')
        needs.save_matter(session, 'weekly:migrated', '历史周报迁入')
        needs.replace_subscriptions(session, 'weekly:old-watch', 'weekly:migrated', [rice])
        session.add(TradeMatterFocus(matter_id='matter:linked', focus_id='focus-t', active=True,
                                     linked_at=needs._stamp(), updated_at=needs._stamp()))
        session.commit()
        frozen = edition.compose(session, '2026-06-01', lambda: None)
        assert [row['matter']['id'] for row in frozen['studies']] == ['matter:rice', 'matter:linked']
        assert not frozen['studies'][0]['observations']
        assert '202605 · UN Comtrade · 出口金额（USD） · H6 / HS 1006' in edition.markdown(frozen, 1)
        assert service.packets_for_week(session, start, end, limit=1) == frozen['studies'][:1]
        monkeypatch.setattr(needs, '_stamp', lambda: end)
        needs.replace_subscriptions(session, 'manual:rice', 'matter:rice', [rice])
        session.commit()
        assert not service.packets_for_week(session, end, next_end)

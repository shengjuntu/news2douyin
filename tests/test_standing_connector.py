"""Transactional opt-in, pinned revisions and replay through the scoped Bot API."""
from copy import deepcopy
import json

import pytest
from sqlmodel import Session, select

from news2douyin.desk.focus_lifecycle import remove
from news2douyin.desk.models import Watch, WatchEvent
from news2douyin.desk.service import drain, link_event
from news2douyin.research.config import SettingsStore
from news2douyin.research.rundesk import RemoteError
from news2douyin.standing.connector import bot_path, sync_once
from news2douyin.standing.focus import configure, get_mission, set_enabled
from news2douyin.standing.models import StandingMission, StandingObservation
from news2douyin.storage.db import make_engine, init_db
from news2douyin.storage.models import Article, ArticleEventLink, ArticleVersion, Event
from news2douyin.tasks.control import TaskConflict
from test_postgres_integration import postgres_url


class Host:
    def __init__(self):
        self.calls = []
        self.views = {}
        self.receipts = {}
        self.registered = True
        self.lose_response = False
        self.capabilities = ['proactive-bots-v1', 'proactive-source-checks-v1']
        self.during_send = None

    def request(self, method, path, payload=None):
        self.calls.append((method, path, deepcopy(payload)))
        if path == '/meta':
            return dict(apiVersions=['v1'], capabilities=self.capabilities)
        if path == '/applications/news2douyin/connect':
            self.registered = True
            return dict(application=dict(instanceId='test-i', workspaceId='test-w'),
                        status='connected', message='', managementPath='')
        if not self.registered:
            raise RemoteError('应用尚未登记', status=404, code='application_not_found')
        key = path.split('/')[4]
        if method == 'PUT':
            view = dict(key=key, epoch=payload['epoch'], appId='news2douyin', enabled=payload['enabled'])
            self.views[key] = view
            return view
        if key not in self.views:
            raise RemoteError('无此 Bot', status=404, code='bot_not_found')
        if method == 'POST':
            assert path == bot_path(key) + '/observations'
            assert payload['epoch'] == self.views[key]['epoch']
            for item in payload['items']:
                assert self.receipts.setdefault(item['id'], item) == item
            if self.during_send:
                self.during_send()
            if self.lose_response:
                self.lose_response = False
                raise RemoteError('测试丢失回执', uncertain=True)
        return self.views[key]


def seed(session):
    session.add(Watch(key='focus', name='焦点', scope='absent-keyword', kind='长期事件'))
    session.add(Event(event_key='old', event_title='原有事件'))
    session.add(Event(event_key='new', event_title='出口公告', summary='核对公布范围'))
    session.commit()


def exercise(engine, tmp_path):
    settings = SettingsStore(tmp_path)
    host = Host()
    def sync():
        return sync_once(engine, settings, client_factory=lambda _: host)
    with Session(engine) as s:
        seed(s)
        link_event(s, 'focus', 'old', 'include')
        assert get_mission(s, 'focus') is None and sync() == 0
        configure(s, 'focus', question='后续政策如何变化？')
    assert sync() == 1 and sync() == 0 and not host.receipts
    assert host.calls[-1][2]['seed'] == dict(agenda=[], waitForEvidence=True)
    with Session(engine) as s:
        link_event(s, 'focus', 'new', 'include')
        link_event(s, 'focus', 'new', 'include')
        assert len(s.exec(select(StandingObservation)).all()) == 1
    # Finish the initial focus index before recording a newer revision.
    drain(engine)
    host.lose_response = True
    sync()
    with Session(engine) as s:
        item = s.exec(select(StandingObservation)).one()
        assert item.status == 'pending'
        original_id = item.id
        mission = s.get(StandingMission, 'focus')
        assert mission.last_error and not mission.delivered_at
        mission.next_try = 0
        s.add(mission)
        s.commit()
    # A fresh engine/worker can redeliver the exact same immutable payload.
    restarted = make_engine(engine.url.render_as_string(hide_password=False))
    try:
        assert sync_once(restarted, settings, client_factory=lambda _: host) == 1
    finally:
        restarted.dispose()
    assert list(host.receipts) == [original_id]
    with Session(engine) as s:
        assert get_mission(s, 'focus')['last_event_id'] == 'new'
        art = Article(article_key='a', title='出口公告', url='https://example.org/a')
        s.add(art)
        s.add(ArticleVersion(article_key='a', revision=1, content_hash='hash1', payload_json='{}'))
        s.add(ArticleEventLink(article_key='a', event_key='new'))
        s.commit()
    drain(engine)
    with Session(engine) as s:
        s.add(ArticleVersion(article_key='a', revision=2, content_hash='hash2', payload_json='{}'))
        art = s.exec(select(Article).where(Article.article_key == 'a')).one()
        art.content = '更正日期'
        s.add(art)
        s.commit()
    drain(engine)
    sync()
    with Session(engine) as s:
        items = s.exec(select(StandingObservation)).all()
        assert len(items) == 3 and all(item.status == 'sent' and item.event_key == 'new' for item in items)
        source_items = sorted((item for item in items if item.sources_json != '[]'), key=lambda item: item.observed_at)
        assert source_items[0].observed_at < source_items[1].observed_at
        assert [json.loads(item.sources_json)[0]['revision'] for item in source_items] == [1, 2]
        assert list(host.receipts)[-2:] == [item.id for item in source_items]
        assert all(set(i) == {'id','kind','title','summary','ref','fingerprint','observedAt'}
                   for i in host.receipts.values())
        # A focus deletion fences the old epoch in the very same transaction.
        remove(s, 'focus', 1)
        assert s.get(StandingMission, 'focus').epoch == 2
    sync()
    assert host.views['focus']['enabled'] is False


def test_incremental_capture_restart_and_pause(engine, tmp_path):
    exercise(engine, tmp_path)


def test_postgres_incremental_capture_restart_and_pause(postgres_url, tmp_path):
    engine = make_engine(postgres_url)
    try:
        init_db(engine)
        exercise(engine, tmp_path)
    finally:
        engine.dispose()


def test_config_retry_scope_and_stale_receipts(engine, tmp_path):
    host = Host()
    settings = SettingsStore(tmp_path)
    frozen = dict(source='mofcom', condition='出口管制', due_at='2026-12-12T08:00:00+08:00')
    def sync():
        return sync_once(engine, settings, client_factory=lambda _: host)
    with Session(engine) as s:
        seed(s)
        with pytest.raises(ValueError):
            configure(s, 'focus', question='缺少条件', source='mofcom')
        saved = configure(s, 'focus', question='公告变化？', **frozen)
        assert saved['due_at'] == '2026-12-12T00:00:00Z'
    host.registered = False
    host.capabilities.clear()
    sync()
    with Session(engine) as s:
        m = s.get(StandingMission, 'focus')
        assert m.remote_status == 'error' and '0.77' in m.last_error
        m.next_try = 0
        s.add(m)
        s.commit()
    host.capabilities = ['proactive-bots-v1', 'proactive-source-checks-v1']
    sync()
    assert settings.get()['workspace_id'] == 'test-w'
    assert len([c for c in host.calls if c[1].endswith('/connect')]) == 1
    assert host.calls[-1][2]['seed']['agenda'][0]['watch']['source'] == saved['source']
    with Session(engine) as s:
        report = configure(s, 'focus', question='公告变化？', include_in_export_weekly=True, **frozen)
        assert report['epoch'] == 1 and report['include_in_export_weekly']
        configure(s, 'focus', question='公告变化？', expected_epoch=1)
        with pytest.raises(TaskConflict):
            set_enabled(s, 'focus', False, expected_epoch=1)
        s.rollback()
    sync()
    assert host.calls[-1][2]['adoptSeed'] and host.calls[-1][2]['seed']['agenda'] == []
    with Session(engine) as s:
        link_event(s, 'focus', 'new', 'include')
    def pause_in_flight():
        with Session(engine) as s:
            set_enabled(s, 'focus', False)
    host.during_send = pause_in_flight
    sync()
    with Session(engine) as s:
        mission = get_mission(s, 'focus')
        assert not mission['delivered_at'] and mission['remote_status'] == 'pending'
        link_event(s, 'focus', 'old', 'include')
        set_enabled(s, 'focus', True)
    sync()
    assert sync() == 0
    assert host.views['focus']['epoch'] == 4


def test_accepted_radar_event_withdrawal_and_reinclusion(engine, tmp_path):
    host = Host()
    settings = SettingsStore(tmp_path)
    def sync():
        return sync_once(engine, settings, client_factory=lambda _: host)
    with Session(engine) as s:
        seed(s)
        watch = s.get(Watch, 'focus')
        watch.scope = '出口'
        s.add(watch)
        s.commit()
        configure(s, 'focus', question='关注出口公告的变化')
    sync()
    drain(engine)
    with Session(engine) as s:
        observation = s.exec(select(StandingObservation)).one()
        identity = observation.id
        assert observation.event_key == 'new'
        assert s.get(WatchEvent, ('focus', 'new')).choice == 'auto'
        link_event(s, 'focus', 'new', 'exclude')
    sync()
    assert not host.receipts
    with Session(engine) as s:
        assert s.get(StandingObservation, identity).status == 'withdrawn'
        link_event(s, 'focus', 'new', 'include')
    sync()
    assert list(host.receipts) == [identity]
    assert sync() == 0

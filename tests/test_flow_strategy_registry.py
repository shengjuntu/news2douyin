from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import sys

import pytest
from sqlmodel import Session, SQLModel, select

from news2douyin.digest import selection
from news2douyin.flow import service, strategies
from news2douyin.flow.models import FlowDelivery, FlowFilterVersion, FlowObservation, FlowSubscription
from news2douyin.storage.db import make_engine
from news2douyin.storage.models import NewsWriteLock
from test_postgres_integration import postgres_url  # noqa: F401

SOURCE = """def match(observation, params):
    if params.get("term", "出口") in observation.get("title", ""):
        return True, "标题命中"
    return False, "标题未命中"
"""


@pytest.fixture(params=["sqlite", "postgres"])
def db(tmp_path, request):
    url = (f"sqlite:///{tmp_path / 'strategies.db'}" if request.param == "sqlite"
           else request.getfixturevalue("postgres_url"))
    engine = make_engine(url)
    SQLModel.metadata.create_all(engine, tables=[cls.__table__ for cls in
                                 (FlowFilterVersion, FlowDelivery, FlowObservation, FlowSubscription, NewsWriteLock)])
    yield engine
    engine.dispose()


def observation(subject, title, source='mofcom'):
    return dict(kind='policy_notice', source=source, subject_id=subject, title=title,
                evidence_ref='source:' + subject, version='1')


@pytest.mark.skipif(sys.platform != 'linux', reason='Python predicates run on Linux')
def test_immutable_revisions_require_successful_real_trial(db):
    with Session(db) as session:
        first = strategies.create_draft(session, key='export', label='出口', source=SOURCE)
        assert first.version == 1 and first.state == 'draft'
        assert strategies.create_draft(session, key='export', label='出口', source=SOURCE).version == 1
        assert strategies.trial(session, 'export', 1)['examined'] == 0
        with pytest.raises(ValueError, match='真实归档'):
            strategies.publish_version(session, 'export', 1)
        service.publish_many(session, [observation('A', '出口新规'), observation('B', '例行公告'),
                                       observation('C', '出口会议', 'newsnow')])
        result = strategies.trial(session, 'export', 1, source='mofcom')
        assert result['examined'] == 2 and result['matched'] == 1
        assert {(s['title'], s['matched'], s['reason']) for s in result['samples']} == {
            ('出口新规', True, '标题命中'), ('例行公告', False, '标题未命中')}
        assert not session.exec(select(FlowDelivery)).all()
        assert strategies.publish_version(session, 'export', 1).state == 'published'
        second = strategies.create_draft(session, key='export', label='第二版', source=SOURCE + '\n# 2\n')
        assert second.version == 2 and second.state == 'draft'
        assert strategies.resolve(session, {'key': 'export', 'version': 1}).source == SOURCE
        with pytest.raises(ValueError, match='已发布'):
            strategies.resolve(session, {'key': 'export', 'version': 2})
        session.commit()
    with Session(db) as session:
        assert strategies.publish_version(session, 'export', 1).version == 1
        assert strategies.get_version(session, 'export', 1).sample_count == 2


@pytest.mark.skipif(sys.platform != 'linux', reason='Python predicates run on Linux')
def test_concurrent_identical_uploads_register_one_version(db):
    start = Barrier(2)

    def upload():
        with Session(db) as session:
            start.wait(timeout=10)
            row = strategies.create_draft(session, key='sample', label='样本', source=SOURCE)
            version = row.version
            session.commit()
            return version

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(upload) for _ in range(2)]
        assert [f.result(timeout=10) for f in futures] == [1, 1]


def test_catalog_never_loads_third_party_code_and_tracks_configuration(db, tmp_path, monkeypatch):
    class Plugin:
        name = 'custom'
        def load(self):
            pytest.fail('catalog invoked installed plugin code')

    monkeypatch.setattr(selection, '_plugins', lambda: [Plugin()])
    config = tmp_path / 'selection.toml'
    config.write_text('[selection]\nstrategy="custom"\nlimit=73')
    monkeypatch.setenv(selection.CONFIG_ENV, str(config))
    monkeypatch.setenv('NEWS2DOUYIN_DIGEST_ENABLED', '1')
    with Session(db) as session:
        service.ensure_defaults(session)
        assert strategies.daily_settings() == dict(key='custom', limit=73, enabled=True, error='')
        active = {v['key'] for v in strategies.catalog(session) if v['active']}
        assert active == {'custom', 'trade_signal', 'field_rules'}
        monkeypatch.setenv('NEWS2DOUYIN_DIGEST_ENABLED', '0')
        assert not any(v['active'] for v in strategies.catalog(session) if v['kind'] == 'selection')
        config.write_text('[selection]\nstrategy="not_installed"')
        assert 'unknown' in strategies.daily_settings()['error']
        assert not any(v['active'] for v in strategies.catalog(session) if v['kind'] == 'selection')


@pytest.mark.parametrize('ref', [
    {'key': 'x', 'version': True}, {'key': 'x', 'version': 0}, {'key': 'x', 'version': '1'},
    {'key': 'x', 'version': 1, 'params': {'unbounded': 'a' * 9000}},
    {'key': 'x', 'version': 1, 'params': ['invalid']}, {'key': 'x', 'version': 1, 'path': '/tmp/other.py'},
])
def test_pin_validation(ref):
    with pytest.raises(ValueError):
        strategies.normalize_ref(ref)

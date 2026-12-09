"""The real ingestion and preview entry points must run the same pinned strategy."""
import sys

import pytest
from sqlalchemy import func
from sqlmodel import Session, SQLModel, select

from news2douyin.flow import python_filter, service, strategies
from news2douyin.flow.models import FlowDelivery, FlowObservation
from news2douyin.storage.db import make_engine
from test_flow_routing import observation
from test_postgres_integration import postgres_url  # noqa: F401


pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Python predicates run on Linux')


@pytest.fixture(params=['sqlite', 'postgres'])
def db(tmp_path, request):
    url = f"sqlite:///{tmp_path/'python-flow.db'}" if request.param == 'sqlite' else request.getfixturevalue('postgres_url')
    engine = make_engine(url)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        service.ensure_defaults(session)
        # This is the real archived sample for the initial publication.
        service.publish(session, **observation('sample', kind='article', source='seed', title='seed'))
        session.commit()
    yield engine
    engine.dispose()


def published(session, key, source, params=None):
    draft = strategies.create_draft(session, key=key, label=key, source=source)
    strategies.trial(session, key, draft.version, params=params or {}, source='seed')
    strategies.publish_version(session, key, draft.version)
    return dict(key=key, version=draft.version, params=params or {})


SOURCE = '''def match(observation, params):
    if observation["title"] == "missing field":
        return observation["attributes"]["missing"] == "found", "待核"
    if params["term"] in observation["title"]:
        return True, "标题命中指定词"
    return False, "标题不含指定词"
'''


def test_filters_gate_actual_routes_and_preview(db, monkeypatch):
    with Session(db) as session:
        ref = published(session, 'policy', SOURCE, {'term': '许可'})
        service.save_subscription(session, 'a', label='A', target='trade-inbox', python_filter=ref,
                                  kinds=['policy_notice'], include_history=True)
        service.save_subscription(session, 'b', label='B', target='trade-inbox', python_filter=ref,
                                  kinds=['policy_notice'], include_history=True)
        service.save_subscription(session, 'c', label='C', target='archive', python_filter=ref)
        service.save_subscription(session, 'off', label='OFF', target='paused', enabled=False, python_filter=ref)
        actual = python_filter.evaluate_rows
        batches = []

        def counted(source, rows, params):
            batches.append([row['id'] for row in rows])
            return actual(source, rows, params)

        monkeypatch.setattr(python_filter, 'evaluate_rows', counted)
        items = [observation('1', title='出口许可'), observation('2', title='例行会议'),
                 observation('3', title='出口许可变动', mode='history'), observation('4', title='missing field')]
        assert service.publish_many(session, items) == 4
        assert len(batches) == 1 and len(batches[0]) == 4
        assert service.publish_many(session, items) == 0
        receipts = service.snapshot(session, target='trade-inbox')['recent']
        assert {r['version'] for r in receipts} == {'1', '3'}
        assert all('a · policy v1' in r['reason'] and 'b · policy v1' in r['reason']
                   and '标题命中指定词' in r['reason'] for r in receipts)
        assert [r['version'] for r in service.snapshot(session, target='archive')['recent']] == ['1']
        assert not service.snapshot(session, target='paused')['recent']
        failures = service.filter_failures(session)
        assert {r['subscription_key'] for r in failures} == {'a', 'b', 'c'}
        assert all(r['count'] == 1 and r['version'] == 1 and 'policy' in r['detail'] for r in failures)
        count = session.exec(select(func.count()).select_from(FlowDelivery)).one()
        result = service.preview(session, 'a')
        assert result['matched'] == 2 and result['errors'] == 1
        assert result['unmatched_samples'][0]['version'] == '2'
        assert '标题不含指定词' in result['unmatched_samples'][0]['reason']
        assert result['error_samples'][0]['version'] == '4'
        assert service.filter_failures(session) == failures
        assert session.exec(select(func.count()).select_from(FlowDelivery)).one() == count
        session.commit()


def test_publication_pins_versions_and_filter_failure_does_not_abort_input(db, monkeypatch):
    with Session(db) as session:
        ref = published(session, 'policy', SOURCE, {'term': '稀土'})
        service.save_subscription(session, 'custom', label='自选', target='another', python_filter=ref)
        newer = published(session, 'policy', 'def match(observation, params):\n    return False, "新版"')
        assert newer['version'] == 2
        service.publish(session, **observation('new-1'))
        assert 'policy v1' in service.snapshot(session, target='another')['recent'][0]['reason']
        with pytest.raises(ValueError):
            service.save_subscription(session, 'custom', label='无效引用', python_filter={**newer,'version':23})

        def interrupted(*args):
            raise ValueError('执行器未返回')

        monkeypatch.setattr(python_filter, 'evaluate_rows', interrupted)
        service.publish_many(session, [observation('new-2'), observation('new-3')])
        service.publish(session, **observation('new-4'))
        session.commit()
        trouble = service.filter_failures(session)[0]
        assert trouble['count'] == 3 and '执行器未返回' in trouble['detail']
        assert session.get(FlowObservation, trouble['observation_id']).version == 'new-4'
        assert len(service.snapshot(session, target='another')['recent']) == 1
        assert len(service.snapshot(session, target='external_trade')['recent']) == 4


def test_rejected_notice_cannot_follow_its_attachment(db):
    with Session(db) as session:
        ref = published(session, 'policy', 'def match(observation, params):\n    return observation["title"] != "禁选公告 · 稀土出口管制", "审查公告"')
        service.save_subscription(session, service.DEFAULT_KEY, label='默认',
                                  kinds=['policy_notice', 'policy_attachment'], trade_only=True, python_filter=ref)
        service.publish_many(session, [observation('b', title='禁选公告 · 稀土出口管制', subject_id='no'),
                observation('a', kind='policy_attachment', title='附表', subject_id='no'),
                observation('y', kind='policy_attachment', title='附表', subject_id='yes'),
                observation('z', subject_id='yes')])
        found = service.snapshot(session, target='external_trade')['recent']
        assert {r['version'] for r in found} == {'y', 'z'}
        assert '已跟踪公告' in next(r['reason'] for r in found if r['version'] == 'y')


def test_v085_external_measurements_in_live_trial_and_preview(db):
    import json
    from sqlalchemy import event
    from news2douyin.flow.external import ExternalObservationPayload, ObservationInput, filter_input_batches, record

    def quake(session, revision, magnitude):
        return record(session, ObservationInput.model_validate(dict(
            source='seismic', measurement='earthquake', subject_id='reg:048', version=revision,
            title='震情观测', observed_at='2026-12-09T02:00:00Z', data={'magnitude': magnitude})))

    with Session(db) as session:
        # The 0.85 envelope contains only measurement, the raw data lives in the existing source archive.
        quake(session, '1', 4.9)
        quake(session, '2', 5.7)
        draft = strategies.create_draft(session, key='quakes', label='震级', source=(
            'def match(observation, params):\n'
            '    magnitude = observation["attributes"]["data"]["magnitude"]\n'
            '    return magnitude >= params["minimum"], "震级阈值"'))
        params = {'minimum': 5}
        trial = strategies.trial(session, draft.key, draft.version, source='external.seismic', params=params)
        assert trial['examined'] == 2 and trial['matched'] == 1
        strategies.publish_version(session, draft.key, draft.version)
        service.save_subscription(session, 'quakes', label='震级', target='alerts',
                                  sources=['external.seismic'], python_filter=dict(key='quakes', version=1, params=params))
        quake(session, '3', 5.9)
        quake(session, '4', 3.2)
        session.commit()
        assert [r['version'] for r in service.snapshot(session, target='alerts')['recent']] == ['3']
        audit = service.preview(session, 'quakes')
        assert {x['version'] for x in audit['samples']} == {'2', '3'}
        assert {x['version'] for x in audit['unmatched_samples']} == {'1', '4'}
        assert all('data' not in sample['attributes'] for sample in audit['samples'])
        assert all(json.loads(raw) == {'measurement': 'earthquake'} for raw in session.exec(
            select(FlowObservation.attributes_json).where(FlowObservation.source == 'external.seismic')))
        assert session.exec(select(func.count()).select_from(ExternalObservationPayload)).one() == 4

        fetched = []

        def log_reads(conn, cursor, statement, parameters, context, executemany):
            if 'externalobservationpayload' in statement.lower() and statement.lstrip().lower().startswith('select'):
                fetched.append(statement)

        event.listen(db, 'before_cursor_execute', log_reads)
        try:
            base = audit['samples'][0]
            foreign = {**base, 'source': 'external.unrelated', 'attributes': {'measurement': 'earthquake', 'data': {'magnitude': 10}}}
            ordinary = {**base, 'kind': 'article'}
            readback, = list(filter_input_batches(session, [foreign, ordinary]))
            assert readback[0]['attributes'] == {'measurement': 'earthquake'}
            assert readback[1] == ordinary and not fetched
            service.publish(session, **observation('extra', kind='article'))
            assert not fetched
            extra = [dict(base, id=i, subject_id=f'earthquake:x{i}', evidence_ref='invalid') for i in range(100)]
            batches = list(filter_input_batches(session, [*extra, base]))
            assert len(batches) == 2 and len(fetched) == 1
        finally:
            event.remove(db, 'before_cursor_execute', log_reads)

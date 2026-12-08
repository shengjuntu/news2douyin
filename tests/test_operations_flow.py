from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlmodel import Session

from news2douyin.flow import service as flow
from news2douyin.flow.models import FlowSubscription
from news2douyin.policy_sources import service as policies
from news2douyin.policy_sources.models import PolicySourceJob
from news2douyin.policy_sources.registry import SOURCES
from news2douyin.server.app import create_app


def application(tmp_path):
    return create_app(db_url=f'sqlite:///{tmp_path}/ops.db', storage_root=str(tmp_path/'storage'))


def test_flow_drilldown_dry_run_and_enabled_delivery(tmp_path):
    app = application(tmp_path)
    client = TestClient(app)
    assert '来源与订阅' in client.get('/admin').text
    assert client.get('/admin?view=flow&hours=5').status_code == 422
    for number in range(2):
        with Session(app.state.engine) as session:
            flow.publish(session, source='mofcom', kind='policy_notice', subject_id=str(number), version='1',
                         title='出口许可调整' if number == 1 else '常规研讨会', evidence_ref=f'policy:{number}')
            session.commit()
    assert client.get('/admin/sources').status_code == 200
    fields = {'key': 'watch-example', 'label': '测试跟踪', 'enabled': 'true', 'sources': 'mofcom',
              'kinds': 'policy_notice', 'terms': '许可', 'action': 'preview'}
    preview = client.post('/admin/sources/subscriptions', data=fields)
    assert preview.status_code == 200 and '命中 1 条' in preview.text and '出口许可调整' in preview.text
    with Session(app.state.engine) as session:
        assert not session.get(FlowSubscription, 'watch-example')
    fields['action'] = 'save'
    assert client.post('/admin/sources/subscriptions', data=fields, headers={'origin': 'https://other.invalid'}).status_code == 403
    response = client.post('/admin/sources/subscriptions', data=fields)
    assert response.status_code == 200 and '设置已保存' in response.text
    stale = client.post('/admin/sources/subscriptions', data={**fields, 'label': '旧页面改名'})
    assert stale.status_code == 409
    with Session(app.state.engine) as session:
        assert session.get(FlowSubscription, 'watch-example').enabled
        flow.publish(session, source='mofcom', kind='policy_notice', subject_id='2', version='1',
                     title='再次调整出口许可', evidence_ref='policy:2')
        session.commit()
    page = client.get('/admin?view=flow&hours=1&source=mofcom&target=external_trade')
    assert page.status_code == 200
    assert 'policy:2' in page.text and '再次调整出口许可' in page.text
    assert '常规研讨会' not in page.text and '待处理' in page.text
    empty = client.get('/admin?view=flow&source=unused')
    assert '为 0 条' in empty.text


def test_policy_override_controls_the_existing_queue_and_inherits_on_reset(tmp_path, monkeypatch):
    monkeypatch.delenv('NEWS2DOUYIN_POLICY_SOURCES_AUTO', raising=False)
    app = application(tmp_path)
    client = TestClient(app)
    options = dict(mode='on', interval_minutes=15)
    assert client.post('/admin/sources/policy/mofcom', data=options).status_code == 200
    engine = app.state.engine
    source = SOURCES['mofcom']
    now = datetime.now(timezone.utc)
    with Session(engine) as session:
        s = policies.schedule_settings(session, 'mofcom')
        assert s['enabled'] and s['interval_minutes'] == 15
        assert not policies.schedule_settings(session, 'gacc')['enabled']
        job = policies._queue(session, source, 'index', source.index_url, now)
        job.state = 'ready'
        session.commit()
    class Lease:
        def confirm(self, session):
            pass
    worker = app.state.policy_source_worker
    assert worker._claim(Lease(), now + timedelta(minutes=14)) is None
    job = worker._claim(Lease(), now + timedelta(minutes=16))
    assert job.source_key == 'mofcom'
    assert client.post('/admin/sources/policy/mofcom', data=dict(mode='default', interval_minutes=15)).status_code == 200
    with Session(engine) as session:
        assert not policies.schedule_settings(session, 'mofcom')['enabled']
        assert session.get(PolicySourceJob, job.key).state == 'running'

def test_unavailable_telemetry_and_external_source_identity(tmp_path, monkeypatch):
    from sqlalchemy.exc import OperationalError
    monkeypatch.setenv('NEWS2DOUYIN_OBSERVATION_TOKENS', '{"seismic":"sample-secret-value"}')
    client = TestClient(application(tmp_path))
    response = client.get('/admin/sources')
    assert response.status_code == 200
    assert 'external.seismic' in response.text and 'sample-secret-value' not in response.text

    def unavailable(*_args, **_kwargs):
        raise OperationalError('private-dsn', {}, Exception())

    monkeypatch.setattr(flow, 'snapshot', unavailable)
    response = client.get('/admin?view=flow')
    assert response.status_code == 200 and '资料流量暂时无法读取' in response.text
    assert '为 0 条' not in response.text and 'private-dsn' not in response.text

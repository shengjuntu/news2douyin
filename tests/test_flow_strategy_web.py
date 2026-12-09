"""Regression for registration, authenticated bindings and the two admin views."""
import re

import sys

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.flow import service
from news2douyin.flow.models import FlowDelivery
from news2douyin.server.app import create_app


@pytest.mark.skipif(sys.platform != 'linux', reason='Python predicates run on Linux')
def test_strategy_editor_to_daily_finance(tmp_path, monkeypatch):
    app = create_app(db_url=f'sqlite:///{tmp_path}/flow.db', storage_root=str(tmp_path/'store'))
    client = TestClient(app)
    token = 'secret-for-web-test'
    headers = {'authorization': 'Bearer ' + token}
    src = '''def match(observation, params):
    if params.get("term", "tariff") in observation.get("title", ""):
        return True, "title matched"
    return False, "outside scope"
'''
    upload = dict(files={'file': ('operator.py', src)}, data={'key': 'official', 'label': '公告命中'})
    path = '/admin/strategies/upload'
    monkeypatch.delenv('NEWS2DOUYIN_STRATEGY_ADMIN_TOKEN', raising=False)
    assert client.post(path, **upload).status_code == 503
    monkeypatch.setenv('NEWS2DOUYIN_STRATEGY_ADMIN_TOKEN', token)
    assert client.post(path, headers={**headers, 'origin': 'https://other.invalid'}, **upload).status_code == 403
    assert client.post(path, files={'file': ('big.py', b'x' * 120000)}, headers=headers).status_code == 413
    uploaded = client.post(path, headers=headers, **upload)
    assert uploaded.status_code == 200
    assert '公告命中 · v1' in uploaded.text and '登记为草稿' in uploaded.text
    assert 'official@1' not in client.get('/admin/subscriptions?new=1').text
    base = '/admin/strategies/official/1'
    assert client.post(base + '/publish', headers=headers).status_code == 422
    samples = [dict(title=title, source='mofcom', subject_id=str(i), version='1', kind='article',
                    evidence_ref=f'doc:{i}') for i, title in enumerate(('tariff order', 'ordinary agenda'))]
    with Session(app.state.engine) as s:
        service.publish_many(s, samples)
        s.commit()
    trial = client.post(base + '/trial', data={'source':'mofcom', 'admin_token': token})
    assert trial.status_code == 200
    assert '检查 2 条，命中 1 条' in trial.text and 'title matched' in trial.text and 'outside scope' in trial.text
    assert token not in trial.text
    assert client.post(base + '/publish', headers=headers).status_code == 200
    new = client.get('/admin/subscriptions?new=1&strategy=official&version=1')
    assert 'value="official@1" selected' in new.text
    rule = dict(key='custom-finance', label='关税候选', target='daily_finance', action='save', enabled='true',
                strategy_ref='official@1', params='{"term": "tariff"}')
    assert client.post('/admin/subscriptions', data=rule).status_code == 403
    saved = client.post('/admin/subscriptions', headers=headers, data=rule)
    assert saved.status_code == 200 and '设置已保存' in saved.text
    revision = re.search(r'name="revision" value="([a-f0-9]{64})"', saved.text)[1]
    # Older form posts may omit the binding field; dropping an existing binding requires authorization.
    edit = dict(key='custom-finance', label='改名', revision=revision, action='save', sources='mofcom')
    assert client.post('/admin/sources/subscriptions', data=edit).status_code == 403
    with Session(app.state.engine) as s:
        service.publish(s, **dict(samples[0], version='2'))
        s.commit()
        assert s.exec(select(FlowDelivery).where(FlowDelivery.target=='daily_finance')).one().subscription_key == rule['key']
    assert '按窗口选集' in client.get('/admin/strategies').text
    assert '/admin/subscriptions' in client.get('/admin').text

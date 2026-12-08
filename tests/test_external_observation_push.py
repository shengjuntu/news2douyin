"""Public connector contract: durable raw evidence, isolated identity and revisions."""
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.flow import service
from news2douyin.flow.models import FlowDelivery, FlowObservation
from news2douyin.server.observations import register


def test_source_scoped_revisions_and_replay(engine, monkeypatch):
    app = FastAPI()
    register(app, engine)
    client = TestClient(app)
    url = '/api/v1/observations'
    message = dict(source='seismic', measurement='earthquake', subject_id='region-048',
                   version='1', title='地震监测通报', observed_at='2025-03-08T10:00:00+08:00',
                   published_at='2025-03-08T10:00:00+08:00', data={'magnitude': 4.9})
    headers = {'Authorization': 'Bearer source-A'}
    monkeypatch.delenv('NEWS2DOUYIN_OBSERVATION_TOKENS', raising=False)
    assert client.post(url, json=message).status_code == 503
    monkeypatch.setenv('NEWS2DOUYIN_OBSERVATION_TOKENS', '{"seismic":"source-A","airport":"source-B"}')
    assert client.post(url, json=message).status_code == 401
    assert client.post(url, json={**message, 'source': 'airport'}, headers=headers).status_code == 403
    assert client.post(url, json={**message, 'observed_at': '2025-03-08'}, headers=headers).status_code == 422
    with Session(engine) as session:
        service.save_subscription(session, 'earthquakes', label='震情订阅', target='audit',
                                  kinds=['external_observation'], sources=['external.seismic'])
        session.commit()
    first = client.post(url, json=message, headers=headers)
    assert first.status_code == 201 and first.json()['created']
    key = first.json()['key']
    assert client.get(url + '/' + key, headers=headers).json()['data'] == {'magnitude': 4.9}
    assert client.get(url + '/' + key, headers={'Authorization': 'Bearer source-B'}).status_code == 404
    assert client.post(url, json={**message, 'published_at': '2025-03-08T02:00:00Z'},
                       headers=headers).status_code == 200
    updated = {**message, 'data': {'magnitude': 5.0}}
    assert client.post(url, json=updated, headers=headers).status_code == 409
    assert client.post(url, json={**updated, 'version': '2'}, headers=headers).status_code == 201
    assert client.post(url, json={**message, 'mode': 'history', 'subject_id': 'past'}, headers=headers).status_code == 201
    with Session(engine) as session:
        assert len(session.exec(select(FlowObservation)).all()) == 3
        assert len(session.exec(select(FlowDelivery)).all()) == 2


def test_external_input_is_bounded(engine, monkeypatch):
    app = FastAPI()
    register(app, engine)
    monkeypatch.setenv('NEWS2DOUYIN_OBSERVATION_TOKENS', '{"seismic":"source-A"}')
    with TestClient(app) as client:
        response = client.post('/api/v1/observations', content=b'x' * 65537,
                               headers={'Authorization': 'Bearer source-A'})
        assert response.status_code == 413

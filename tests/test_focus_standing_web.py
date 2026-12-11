import json

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from news2douyin.desk.models import Watch
from news2douyin.policy_sources.registry import SOURCES
from news2douyin.server.app import create_app
from news2douyin.standing.action_models import StandingAction, StandingHostView
from news2douyin.standing.models import StandingMission


@pytest.fixture
def web(tmp_path):
    app = create_app(db_url=f'sqlite:///{tmp_path / "research.db"}', storage_root=str(tmp_path))
    client = TestClient(app)
    try:
        response = client.post('/api/focus', json=dict(name='出口许可证', scope='出口许可', question='焦点过滤问题'))
        assert response.status_code == 201, response.text
        yield client, app.state.engine, response.json()['key']
    finally:
        client.close()
        app.state.engine.dispose()


def form(**overrides):
    fields = dict(question='哪些许可要求已正式生效？', source=SOURCES['mofcom'].index, condition='出口许可',
                  due_local='2030-01-03T09:15:00', expected_epoch=0)
    return {**fields, **overrides}


def test_save_pause_resume_with_manual_watch_preserved(web):
    client, engine, key = web
    api, page = '/api/focus/' + key + '/standing', '/focus/' + key
    initial = client.get(page + '?view=standing')
    assert initial.status_code == 200
    assert 'href="?view=standing" aria-current="page"' in initial.text
    assert 'name="include_in_export_weekly" value="true" checked' not in initial.text
    assert client.get(api).json() == {'mission': None, 'status': {}}

    saved = client.post(page + '/standing', data=form(), follow_redirects=False)
    assert saved.status_code == 303, saved.text
    mission = client.get(api).json()['mission']
    assert mission['enabled'] and not mission['include_in_export_weekly']
    assert mission['due_at'] == '2030-01-03T01:15:00Z'
    html = client.get(saved.headers['location']).text
    assert '哪些许可要求已正式生效？' in html and '暂停持续研究' in html
    assert '尚无事件回执' in html and '尚无研究判断' in html and '尚无核验回执' in html

    assert client.post(page + '/standing/enabled', data=dict(enabled='false', expected_epoch=mission['epoch']),
                       follow_redirects=False).status_code == 303
    paused = client.get(api).json()['mission']
    assert not paused['enabled'] and paused['epoch'] > mission['epoch']
    stale = client.post(page + '/standing', data=form(expected_epoch=mission['epoch']))
    assert stale.status_code == 409 and '恢复持续研究' in stale.text
    assert not client.get(api).json()['mission']['enabled']
    response = client.post(page + '/standing', data=form(expected_epoch=paused['epoch'], include_in_export_weekly='true'))
    assert response.status_code == 200 and 'name="include_in_export_weekly" value="true" checked' in response.text
    updated = client.get(api).json()['mission']
    assert updated['include_in_export_weekly'] and not updated['enabled']
    assert client.put(api + '/enabled', json=dict(enabled=True, expected_epoch=updated['epoch'])).json()['enabled']
    with Session(engine) as session:
        watch = session.get(Watch, key)
        assert watch.question == '焦点过滤问题' and watch.enabled and not watch.auto_research


def test_mission_receipts_checked_at_report_and_revised_due(web):
    client, engine, key = web
    api, page = '/api/focus/' + key + '/standing', '/focus/' + key + '?view=standing'
    payload = dict(question='谁发布了新的公告？', condition='公告', source='gacc', due_at='2030-01-03T01:15:00Z')
    assert client.put(api, json=payload, headers={'Origin': 'https://other.example'}).status_code == 403
    created = client.put(api, json=payload)
    assert created.status_code == 200, created.text
    epoch = created.json()['epoch']
    with Session(engine) as session:
        mission = session.get(StandingMission, key)
        mission.last_event_title, mission.last_event_id = '新的港口公告', 'event_notice'
        mission.delivered_at = '2030-01-02T00:00:00Z'
        session.add(mission)
        session.add(StandingAction(key='pinned-report', mission_key=key, epoch=epoch, action_id='a', kind='investigate',
                                   case_id='case_notice', report_id='report_notice'))
        receipt = dict(checkedAt='2030-01-03T01:15:00Z', source=SOURCES['gacc'].index,
                       outcome='no_change', through='2030-01-03T01:15:00Z', detail='目录样本与上次相同')
        session.add(StandingHostView(mission_key=key, epoch=epoch, judgment='有效期延长至六月。', latest_report_action='pinned-report',
                    judgment_at='2030-01-02T12:00:00Z', next_due_at='2030-01-04T01:15:00Z', check_json=json.dumps(receipt)))
        session.commit()
    html = client.get(page).text
    for item in ('2030-01-02 08:00:00', '新的港口公告', '2030-01-02 20:00:00', '有效期延长至六月。',
                 '2030-01-03 09:15:00', '已核验，未发现变化', '2030-01-04 09:15:00', 'href="/research/case_notice"'):
        assert item in html
    with Session(engine) as session:
        view = session.get(StandingHostView, key)
        view.check_json = json.dumps(dict(checkedAt='2030-01-04T01:15:00Z', outcome='unavailable', detail='来源请求超时'))
        session.add(view)
        session.commit()
    html = client.get(page).text
    assert '本次无法核验' in html and '来源请求超时' in html and '已核验，未发现变化' not in html
    assert '有效期延长至六月。' in html
    paused = client.put(api + '/enabled', json={'enabled': False, 'expected_epoch': epoch})
    assert paused.status_code == 200
    html = client.get(page).text
    assert '恢复持续研究' in html and '有效期延长至六月。' in html and '来源请求超时' in html
    with Session(engine) as session:
        view = session.get(StandingHostView, key)
        view.check_json = json.dumps(dict(checkedAt='2030-01-04T01:15:00Z', outcome='unavailable',
                                          baseline='snapshot-token', evidenceRef='official-page#snapshot'))
        session.add(view)
        session.commit()
    html = client.get(page).text
    assert '已建立基线，待下次比对' in html and '本次无法核验' not in html


def test_invalid_source_and_unavailable_focus(web):
    client, _, key = web
    page, api = '/focus/' + key, '/api/focus/' + key + '/standing'
    failed = client.post(page + '/standing', data=form(source='https://example.com/unapproved'))
    assert failed.status_code == 422 and 'role="alert"' in failed.text
    assert '哪些许可要求已正式生效？' in failed.text
    assert client.get(api).json()['mission'] is None
    assert client.post(page + '/standing', data=form(), headers={'Origin': 'https://other.example'}).status_code == 403
    assert client.get('/api/focus/missing/standing').status_code == 404
    assert client.request('DELETE', '/api/focus/' + key, json={'version': 1}).status_code == 200
    assert client.get(api).status_code == 404


def test_event_only_with_no_official_schedule(web):
    client, _, key = web
    api, page = '/api/focus/' + key + '/standing', '/focus/' + key
    result = client.post(page + '/standing', data={'question': '后续有哪些行动？', 'expected_epoch': 0})
    assert result.status_code == 200, result.text
    assert '未设置官方核验' in result.text
    assert client.get(api).json()['mission']['enabled']
    partial = client.put(api, json={'question': '后续有哪些行动？', 'source': 'mofcom'})
    assert partial.status_code == 422
    mission = client.get(api).json()['mission']
    assert not mission['source'] and not mission['condition'] and not mission['due_at']


def test_saved_official_sample_is_bound_to_its_focus_and_original_check(web, monkeypatch):
    from datetime import datetime, timezone
    from news2douyin.standing import actions, check

    client, engine, key = web
    api = '/api/focus/' + key + '/standing'
    source = 'https://www.mofcom.gov.cn/zcfb/art/2030/art_abc123.html'
    due = '2030-01-03T00:00:00Z'
    mission = client.put(api, json=dict(question='何时开始许可？', source=source, condition='许可', due_at=due)).json()
    watch = dict(source=source, condition='许可')
    published = dict(text='原始公告正文：许可要求七月生效。')
    def read_page(issuer, url, *, exact):
        from types import SimpleNamespace
        return SimpleNamespace(title='商务部公告', body=published['text'])
    monkeypatch.setattr(check.fetch, 'read_notice', read_page)

    def sample(day):
        checked = check.check_watch(watch, due, now=datetime(2030, 1, day, tzinfo=timezone.utc))
        document = checked.pop('checked_document')
        identity = actions.action_key(key, mission['epoch'], str(day))
        with Session(engine) as session:
            session.add(StandingAction(key=identity, mission_key=key, epoch=mission['epoch'], action_id=str(day),
                        kind='observe', state='delivered', evidence_ref=checked['evidenceRef'], checked_at=checked['checkedAt'],
                        checked_document_json=json.dumps(document), result_json=json.dumps({'check': checked})))
            session.merge(StandingHostView(mission_key=key, epoch=mission['epoch'], check_json=json.dumps(checked)))
            session.commit()
        return checked, client.get(api).json()['status']['snapshot_url']

    first, old_url = sample(3)
    assert first['outcome'] == 'unavailable' and first['baseline']
    assert f'href="{old_url}"' in client.get('/focus/' + key + '?view=standing').text
    watch['baseline'] = first['baseline']
    published['text'] = '修订公告正文：许可要求八月生效。'
    second, new_url = sample(4)
    assert second['outcome'] == 'changed' and new_url != old_url
    monkeypatch.setattr(check.fetch, 'read_notice', lambda *a, **k: pytest.fail('opening a frozen sample must not fetch'))
    old, new = client.get(old_url), client.get(new_url)
    assert old.status_code == new.status_code == 200
    assert '原始公告正文' in old.text and '修订公告正文' not in old.text and '修订公告正文' in new.text
    assert '2030-01-03 08:00:00' in old.text and '2030-01-04 08:00:00' in new.text
    other = client.post('/api/focus', json=dict(name='其他焦点', scope='港口')).json()['key']
    assert client.get(old_url.replace('/' + key + '/', '/' + other + '/')).status_code == 404
    assert client.request('DELETE', '/api/focus/' + key, json={'version': 1}).status_code == 200
    assert client.get(old_url).status_code == 404

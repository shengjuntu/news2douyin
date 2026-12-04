import json

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.desk import focus_filter, focus_jobs, service
from news2douyin.desk.focus_models import FocusBackfill, FocusDefinition, FocusLead, FocusLeadAdmission, FocusLeadReplay
from news2douyin.desk.models import Watch, WatchEvent
from news2douyin.server.app import create_app
from news2douyin.storage.models import utc_now_iso
from test_focus_graph_admission import source_engine
from test_postgres_integration import postgres_url


def legacy(session):
    session.add(Watch(key='trump', name='特朗普活动', scope='特朗普', kind='人物', question='谁见了谁？'))
    session.add(WatchEvent(watch='trump', event='existing', relevance=2, first_seen='2020-01-01T00:00:00Z'))
    session.commit()


def lead(key, title, when, decision='pending'):
    return FocusLead(key=key, candidate='gkg:' + key, provider='gkg', watch='trump', scope_version=1,
        url='https://news.example/' + key, title=title, observed_at=when, decision=decision)


def test_edit_legacy_graph_entry_trial_and_forward_save(tmp_path):
    app = create_app(db_url=f'sqlite:///{tmp_path / "filter.db"}', storage_root=tmp_path)
    client = TestClient(app)
    engine = app.state.engine
    try:
        with Session(engine) as s:
            legacy(s)
            s.add_all([lead('a', 'Donald Trump signs a bill', utc_now_iso()),
                       lead('b', 'A bridge reopens', utc_now_iso()),
                       lead('c', 'Trump last year', '2020-01-01T00:00:00Z')])
            s.commit()
        assert 'id="focus-open-filter"' in client.get('/focus/trump').text.split('<nav class="focus-view-tabs"')[0]
        spec = client.get('/api/focus/trump/filter').json()['spec']
        assert spec['name'] == '特朗普活动' and spec['entities'][0]['type'] == 'person'
        assert 'Donald Trump' in spec['entities'][0]['aliases']
        payload = dict(version=1, spec=spec, description=spec['description'])
        result = client.post('/api/focus/trump/filter/preview', json=payload).json()
        assert (result['checked'], result['matched'], result['limited']) == (2, 1, False)
        assert result['examples'][0]['key'] == 'a'
        with Session(engine) as s:
            assert not s.get(FocusDefinition, 'trump') and not s.get(FocusBackfill, 'trump')
            assert s.get(Watch, 'trump').version == 1 and not s.exec(select(FocusLeadAdmission)).all()
        assert client.put('/api/focus/trump/definition', json={**payload, 'prospective':True}).json()['version'] == 2
        with Session(engine) as s:
            assert not s.get(FocusBackfill, 'trump')
            assert focus_jobs.status(s, 'trump')['counts']['core'] == 1
        assert client.post('/api/focus/trump/filter/preview', json=payload).status_code == 409
        assert client.post('/api/focus/trump/filter/replay', json={'version':2}).status_code == 202
    finally:
        client.close()
        engine.dispose()


def test_replay_preserves_evidence_and_uses_a_durable_bounded_cursor(source_engine, monkeypatch):
    engine = source_engine
    monkeypatch.setattr(focus_filter, 'REPLAY_BATCH', 1)
    with Session(engine) as s:
        legacy(s)
        stamp = '2020-01-02T02:00:00Z'
        first = lead('alpha', 'Trump signed the bill', stamp)
        first.recall_json = json.dumps({'source_observation': {'original_title': True, 'published_at': stamp}})
        s.add_all([first, lead('beta','Rain in town',stamp), lead('gamma','Trump tests',stamp,'exclude')])
        s.commit()
        spec = focus_filter.editor(s, 'trump')['spec']
        focus_jobs.update_definition(s, 'trump', 1, spec['description'], spec, prospective=True)
        assert not focus_filter.replay_step(engine)
        assert focus_filter.queue_replay(s, 'trump', 2)['status'] == 'pending'
    assert focus_filter.replay_step(engine)
    with Session(engine) as s:
        assert focus_filter.queue_replay(s, 'trump', 2)['checked'] == 1
    for _ in range(4):
        if not focus_filter.replay_step(engine):
            break
    with Session(engine) as s:
        state = s.get(FocusLeadReplay, 'trump')
        assert (state.status, state.checked, state.matched) == ('complete', 3, 1)
        copy = s.exec(select(FocusLead).where(FocusLead.scope_version == 2)).one()
        assert copy.candidate == 'gkg:alpha'
        assert json.loads(copy.recall_json)['source_observation']['published_at'] == stamp
        assert s.get(FocusLeadAdmission, copy.key).state == 'pending'
        assert focus_filter.queue_replay(s, 'trump', 2)['status'] == 'complete'
        assert not focus_filter.replay_step(engine)


def test_forward_save_preserves_current_visible_decisions_and_skips_superseded(source_engine):
    from news2douyin.desk.focus_models import FocusCandidate
    engine = source_engine
    with Session(engine) as s:
        legacy(s)
        w = s.get(Watch, 'trump')
        spec = focus_filter.legacy_spec(w)
        s.add(FocusDefinition(watch=w.key, description=w.scope, spec_json=spec.model_dump_json(), scope_version=3))
        w.version = 3
        s.add(w)
        for event, version in [('existing', 3), ('obsolete', 1)]:
            s.merge(WatchEvent(watch=w.key, event=event, relevance=2))
            s.add(FocusCandidate(key=event, watch=w.key, event=event, scope_version=version,
                                 event_fingerprint='f', decision='core', status='done'))
        s.commit()
        focus_jobs.update_definition(s, 'trump', 3, w.scope, spec.model_dump(), prospective=True)
        visible = select(WatchEvent.event).where(WatchEvent.watch == 'trump', service.current_membership())
        assert s.exec(visible).all() == ['existing']
        assert not s.get(FocusBackfill, 'trump')
        scope = service.Scope(**s.get(Watch, 'trump').model_dump())
        scope.review_days = 14
        service.save_watch(s, scope, key='trump', expected=4)
        assert s.exec(visible).all() == ['existing']
        assert not s.get(FocusBackfill, 'trump')


def test_replay_invalid_metadata_and_invalid_scope_cannot_starve_another_watch(source_engine):
    engine = source_engine
    at = '2020-01-02T03:00:00Z'
    with Session(engine) as s:
        legacy(s)
        good = focus_filter.editor(s, 'trump')['spec']
        focus_jobs.update_definition(s, 'trump', 1, '特朗普活动', good, prospective=True)
        s.add(Watch(key='a_broken', name='broken', scope='unknown', kind='人物'))
        s.add(FocusDefinition(watch='a_broken', description='watch', spec_json='[]', scope_version=1))
        s.add(lead('valid', 'Trump announced the plan', at))
        for key, raw in [('bad_json','{'), ('bad_route', '[]'), ('bad_provenance','{"source_observation":null}'),
                         ('bad_nested','{"source_observation":{"published_at":[]}}')]:
            row = lead(key, 'Trump announced the plan', at)
            row.recall_json = raw
            s.add(row)
        s.commit()
        focus_filter.queue_replay(s, 'a_broken', 1)
        focus_filter.queue_replay(s, 'trump', 2)
    for _ in range(4):
        focus_jobs.scan_step(engine)
    with Session(engine) as s:
        broken = focus_jobs.status(s,'a_broken')
        assert broken['backfill']['status'] == broken['lead_replay']['status'] == 'failed'
        assert '过滤图' in broken['lead_replay']['error']
        good = focus_jobs.status(s, 'trump')['lead_replay']
        assert (good['status'], good['checked'], good['matched'], good['invalid_sources']) == ('complete',5,1,4)
        assert len(s.exec(select(FocusLeadAdmission)).all()) == 1

import pytest
from sqlmodel import select

from news2douyin.causal import service
from news2douyin.causal.models import CausalAgentNote, CausalNode, CausalProgressRoot
from news2douyin.storage.models import Event
from news2douyin.storage.utils import dumps
from news2douyin.world_radar.index import index_rows
from news2douyin.world_radar.relation_candidates import candidates, import_candidate, progress_seed
from test_postgres_integration import postgres_url
from test_world_radar_developments import radar_db
from test_world_story_index import card


def _seed(session, *, legacy=False):
    event = card('port_closure', local='root', day='2025-04-15')
    index_rows(session, [event, card('gdelt:81', local='', day='2025-04-13')])
    session.add(Event(event_key='root', event_title=event['title']))
    session.commit()
    key = service.create(session, event['title'], '2025-04-15', 'root', automatic=False,
                         queue_local=False, progress_key='' if legacy else 'port_closure')
    root = session.exec(select(CausalNode).where(CausalNode.case_key == key)).one()
    node = CausalNode(key='antecedent', case_key=key, parent_key=root.key, depth=1, text='workers walked out',
                      ref='gdelt:81', published_at='2025-04-13', time_status='earlier', reason='operations were interrupted',
                      sources_json=dumps([{'url': 'https://example.com/wire', 'published_at':'2025-04-13',
                                           'kind':'publisher_preview','quote':'workers walked out','cited_quote':'walked out'}]))
    session.add(node)
    session.add(CausalAgentNote(node_key=node.key, case_key=key, relation='possible_cause'))
    session.commit()
    return key, node


def test_bound_root_and_direct_cited_predecessor(radar_db):
    case, node = _seed(radar_db)
    assert progress_seed(radar_db, 'port_closure')['event_at'] == '2025-04-15'
    assert radar_db.get(CausalProgressRoot, case)
    index_rows(radar_db, [card('other_action', local='root', day='2025-04-15')])
    rows = candidates(radar_db, 'port_closure')
    assert [(r['from_key'], r['to_key'], r['quote']) for r in rows] == [('gdelt:81','port_closure','walked out')]
    imported = import_candidate(radar_db, to_key='port_closure', case_key=case, node_key=node.key)
    assert (imported['state'], imported['from_key'], imported['to_key']) == ('candidate', 'gdelt:81', 'port_closure')
    assert imported['origin_url'] == 'https://example.com/wire' and imported['origin_quote'] == 'walked out'
    assert candidates(radar_db, 'other_action') == []
    node.sources_json = dumps([{'url':'https://wrong.test/','kind':'publisher_preview','quote':'x',
                                'cited_quote':'x','published_at':'2025-04-13'}])
    radar_db.add(node)
    radar_db.commit()
    assert candidates(radar_db, 'port_closure') == []
    with pytest.raises(ValueError):
        import_candidate(radar_db, to_key='port_closure', case_key=case, node_key=node.key)


def test_old_case_requires_unique_action_and_readable_timely_citation(radar_db):
    case, node = _seed(radar_db, legacy=True)
    assert candidates(radar_db, 'port_closure')[0]['case_key'] == case
    note = radar_db.get(CausalAgentNote, node.key)
    note.relation = 'context'
    radar_db.commit()
    assert not candidates(radar_db, 'port_closure')
    note.relation = 'possible_cause'
    radar_db.commit()
    index_rows(radar_db, [card('similar', local='root', day='2025-03-01')])
    assert not candidates(radar_db, 'port_closure')


def test_root_binding_rejects_unrelated_claim(radar_db):
    index_rows(radar_db, [card('gdelt:1', local='', day='2025-04-15')])
    with pytest.raises(ValueError):
        service.create(radar_db, 'different event', '2025-04-15', '', False, progress_key='gdelt:1')
    assert not radar_db.exec(select(CausalProgressRoot)).all()


def test_search_page_binds_selected_official_progress_on_submit(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlmodel import Session
    from news2douyin.server.app import create_app

    monkeypatch.setenv('NEWS2DOUYIN_FALKOR_URL', '')
    monkeypatch.setattr('news2douyin.server.causal._configured', lambda: None)
    app = create_app(db_url='sqlite:///' + str(tmp_path/'case.db'), storage_root=str(tmp_path/'runs'))
    row = card('gdelt:71', local='', day='2025-04-15')
    try:
        with Session(app.state.engine) as session:
            index_rows(session, [row])
            session.commit()
        client = TestClient(app)
        try:
            page = client.get('/radar/causes', params={'progress_key': row['key']})
            assert page.status_code == 200
            assert 'name="progress_key" value="gdelt:71"' in page.text
            assert 'id="causal-runner"' in page.text and '返回议题时间线' in page.text
            created = client.post('/api/causal/investigations', json=dict(
                text=row['title'], progress_key=row['key'], event_at=row['occurred_on'], runner='program'))
            assert created.status_code == 202
            with Session(app.state.engine) as session:
                assert session.get(CausalProgressRoot, created.json()['key']).action_id == progress_seed(session,row['key'])['action_id']
        finally:
            client.close()
    finally:
        app.state.engine.dispose()


def test_shared_action_ref_is_bound_to_the_cited_member(radar_db):
    _, node = _seed(radar_db)
    action = progress_seed(radar_db, 'gdelt:81')['action_id']
    node.ref = 'action:' + action
    from news2douyin.storage.utils import loads
    sources = loads(node.sources_json, [])
    sources[0]['progress_key'] = 'gdelt:81'
    node.sources_json = dumps(sources)
    radar_db.add(node)
    radar_db.commit()
    assert [r['from_key'] for r in candidates(radar_db, 'port_closure')] == ['gdelt:81']

    sources[0]['progress_key'] = 'unrelated-member'
    node.sources_json = dumps(sources)
    radar_db.commit()
    assert not candidates(radar_db, 'port_closure')

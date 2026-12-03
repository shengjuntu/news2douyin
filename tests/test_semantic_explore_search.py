"""Map search reads the complete vector population and binds overlays to the published axes."""
import json
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest
from sqlmodel import Session

from news2douyin.event_embeddings.documents import profile
from news2douyin.intake.official_models import OfficialEvent
from news2douyin.semantic.daily_models import SemanticMapBasis, SemanticMapDay, SemanticMapSnapshot
from news2douyin.semantic.layout import LAYOUT_VERSION, build_layout
from news2douyin.semantic.models import ActionVector, ActionVectorControl
from news2douyin.semantic.search import SemanticSearch, SearchUnavailable
from news2douyin.storage.db import make_engine, create_schema
from test_postgres_integration import postgres_url


DAY = '2025-05-06'
PREVIOUS = '2025-05-05'


class Client:
    model = 'test'
    dimensions = 4
    base_url = 'http://embedding.invalid/v1'

    def __init__(self):
        self.calls = 0

    def resolve_model(self):
        return self.model

    def get_embedding(self, text):
        self.calls += 1
        return [[1., 0., 0., 0.]]


@pytest.fixture(params=['sqlite', 'postgres'])
def case(tmp_path, request):
    url = (request.getfixturevalue('postgres_url') if request.param == 'postgres'
           else 'sqlite:///' + str(tmp_path / 'map-search.db'))
    engine = make_engine(url)
    create_schema(engine)
    client = Client()
    with Session(engine) as session:
        session.add(ActionVectorControl(key='profile', value=profile(client)))
        session.commit()
    yield engine, client, SemanticSearch(engine, lambda: client)
    engine.dispose()


def record(client, key, values, **kw):
    return ActionVector(action_id=key, first_day=kw.pop('first_day', DAY), title=key,
                        state=kw.pop('state', 'ready'), profile=kw.pop('profile', profile(client)),
                        embedding=np.asarray(values, dtype='<f4').tobytes(), **kw)


def find(search, **kw):
    return search.find(start_day=kw.pop('start_day', DAY), end_day=kw.pop('end_day', DAY),
                       map_day=kw.pop('map_day', DAY), **kw)


def test_search_unsampled_point_projects_in_published_basis(case):
    engine, client, search = case
    # Identify a hidden action on a real, full-size daily layout. Point sampling only
    # depends on identity, so making that action a perfect semantic hit keeps it hidden.
    rng = np.random.default_rng(15)
    def build_inputs():
        return [dict(action_id=f'k{i}', title=str(i), day=DAY, progress_key=str(i), story_id='s',
                     vector=rng.uniform(-1, 1, 4).astype('<f4').tobytes()) for i in range(1540)]
    rows = build_inputs()
    visible = {p['action_id'] for p in build_layout(rows, day=DAY, profile=profile(client))['points']}
    target = next(r for r in rows if r['action_id'] not in visible)
    target['vector'] = np.asarray([1, 0, 0, 0], '<f4').tobytes()
    snap = build_layout(rows, day=DAY, profile=profile(client))
    basis = snap.pop('_basis')
    ref = build_layout([target], day=DAY, profile=profile(client), basis=basis)['points'][0]
    with Session(engine) as session:
        session.add_all(record(client, r['action_id'], np.frombuffer(r['vector'], '<f4')) for r in rows)
        session.add(SemanticMapBasis(profile=profile(client), version=LAYOUT_VERSION, basis_json=json.dumps(basis)))
        session.add(SemanticMapDay(day=DAY, revision=4, profile=profile(client), layout_version=LAYOUT_VERSION,
                                   state='building', stable_basis=True))
        session.add(SemanticMapSnapshot(day=DAY, layout_json=json.dumps(snap)))
        session.commit()
    results = find(search, query='交货')
    assert results['scanned'] == len(rows) and results['map_revision'] == 4
    assert results['items'][0]['action_id'] == target['action_id']
    assert results['items'][0]['x'] == ref['x'] and results['items'][0]['y'] == ref['y']
    assert results['projection'] == 'published'


def test_search_caches_query_and_bounds_anchor_day_country_shape(case):
    engine, client, search = case
    with Session(engine) as session:
        session.add_all([
            record(client, 'root', [1, 0, 0, 0], country='pl', first_day=PREVIOUS),
            record(client, 'answer', [2, .1, 0, 0], country='pl', occurred_on='2002-02-01'),
            record(client, 'other', [1, 0, .2, 0], country='us'),
            record(client, 'pending', [], state='pending', country='pl'),
            record(client, 'oldmodel', [1, 0, 0, 0], profile='old', country='pl'),
            record(client, 'invalid', [0,0,0,0], country='pl'),
            record(client, 'independent', [0,0,1,0], country='pl')])
        session.add(SemanticMapDay(day=DAY, revision=2, profile=profile(client),
                                   layout_version=LAYOUT_VERSION, stable_basis=False))
        session.commit()
    with ThreadPoolExecutor(2) as pool:
        same = list(pool.map(lambda _: find(search, query='同一问题'), range(2)))
    assert same[0]['items'] == same[1]['items']
    before = find(search, query='同一问题', start_day=PREVIOUS, end_day=PREVIOUS, map_day=PREVIOUS)
    assert before['items'][0]['action_id'] == 'root' and before['items'][0]['x'] is None
    data = find(search, anchor_id='root', country='PL')
    assert data['scanned'] == 3 and data['usable'] == 2
    assert data['coverage']['pending'] == 2 and data['matched'] == 1
    assert data['items'][0]['action_id'] == 'answer' and data['items'][0]['historical']
    assert data['projection'] == 'provisional' and data['items'][0]['x'] is not None
    assert client.calls == 1
    with pytest.raises(SearchUnavailable):
        find(search, anchor_id='oldmodel')
    with pytest.raises(KeyError):
        find(search, anchor_id='nonexistent')
    with pytest.raises(ValueError):
        find(search, query='x', start_day='2025-04-01')


def test_structured_fighting_cues_distinguish_location_and_actors(case):
    engine, client, search = case
    with Session(engine) as session:
        for n, pair, title, vector in [
                (1, ('ru','ua'), 'Artillery fired', [1,.15,0,0]),
                (2, ('ru','pl'), 'Artillery fired', [1,0,0,0]),
                (3, ('ru','ua'), 'Ceasefire talks', [1,.01,0,0])]:
            session.add(record(client, f'hit-{n}', vector, progress_key=f'gdelt:{n}', country='ua', document=title))
            session.add(OfficialEvent(event_id=str(n), actor1_country_iso2=pair[0], actor2_country_iso2=pair[1],
                                      event_root_code='19', event_date=DAY, feed='events', stamp='', row_index=n))
        session.commit()
    data = find(search, query='俄罗斯和乌克兰有没有直接交火？', limit=1)
    assert data['matched'] == 3 and data['has_more']
    assert data['items'][0]['match_kind'] == 'coded_action' and data['items'][0]['action_id'] == 'hit-1'
    rest = find(search, query='俄罗斯和乌克兰有没有直接交火？', offset=1)
    assert [x['match_kind'] for x in rest['items']] == ['related', 'related']
    assert '尚未对应' in rest['items'][0]['match_note']
    assert '谈判' in rest['items'][1]['match_note']


def test_cached_window_pages_and_anchor_versions(case, monkeypatch):
    from news2douyin.semantic import search as module
    from news2douyin.semantic.vector_inputs import bump_days

    engine, client, search = case
    original = module._neighbors
    calls = []
    def counted(*args):
        calls.append(1)
        return original(*args)
    monkeypatch.setattr(module, '_neighbors', counted)
    with Session(engine) as session:
        session.add_all([record(client, 'anchor', [1,0,0,0], first_day=PREVIOUS),
                         record(client, 'A', [1,0,0,0]), record(client, 'B', [1,0,0,0])])
        session.commit()
    assert find(search, anchor_id='anchor', limit=1)['items'][0]['action_id'] == 'A'
    assert find(search, anchor_id='anchor', limit=1, offset=1)['items'][0]['action_id'] == 'B'
    assert len(calls) == 1
    with Session(engine) as session:
        session.add(record(client, 'C', [0,1,0,0]))
        bump_days(session, [DAY])
        session.commit()
    assert find(search, anchor_id='anchor')['scanned'] == 3
    assert len(calls) == 2
    with Session(engine) as session:
        root = session.get(ActionVector, 'anchor')
        root.input_hash = 'v2'
        root.embedding = np.array([0,1,0,0], '<f4').tobytes()
        session.add(root)
        bump_days(session, [PREVIOUS])
        session.commit()
    assert find(search, anchor_id='anchor')['items'][0]['action_id'] == 'C'
    assert len(calls) == 3

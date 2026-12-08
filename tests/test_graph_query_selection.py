"""The event list and graph must agree even when limits, dates or the graph store change."""
import pytest
from sqlmodel import Session

from news2douyin.desk.graph import GraphMirror
from news2douyin.desk.graph_explorer import explore
from news2douyin.desk.models import RadarEntry
from news2douyin.storage.models import Article, ArticleEventLink, Event
from test_graph_explorer import store
from test_postgres_pipeline import pipeline_falkor


def seed_sql(store):
    with Session(store) as session:
        for i in (1, 2):
            session.add(Event(event_key=f'event{i}', event_title='rail' if i == 1 else 'wind', topic=f'topic{i}'))
        session.add(Article(article_key='source1', title='rail dispatch'))
        session.add(ArticleEventLink(event_key='event1', article_key='source1'))
        session.commit()


def fetch(store, mirror, **kwargs):
    filters = {'period': 'all', **kwargs.pop('filters', {})}
    return explore(store, mirror, scope=kwargs.pop('scope', 'organized'), filters=filters, **kwargs)


def test_scoped_fallback_respects_filters_seed_and_date(store, monkeypatch):
    seed_sql(store)
    monkeypatch.delenv('NEWS2DOUYIN_FALKOR_URL', raising=False)
    graph = GraphMirror()
    one = fetch(store, graph, relation='sources', filters={'topic': 'topic1', 'start': '2026-11-13', 'end':'2026-11-13'})
    assert {node['id'] for node in one['nodes']} == {'Event:event1', 'Article:source1'}
    assert not one['query']['executed'] and one['query']['source_supported']
    assert not fetch(store, graph, seed='event2', filters={'topic': 'topic1'})['nodes']
    assert not fetch(store, graph, relation='related', filters={'topic': 'topic1'})['edges']
    cross = fetch(store, graph, scope='global', seed='event1', relation='related', filters={'topic':'topic1'})
    assert {n['id'] for n in cross['nodes']} == {'Event:event1', 'Event:event2'}
    assert next(n for n in cross['nodes'] if n['id'] == 'Event:event2')['details']['scope']
    unknown = fetch(store, graph, filters={'entity': 'Named Person'}, relation='people')
    assert not unknown['nodes'] and not unknown['query']['source_supported'] and unknown['state'] == 'degraded'


def test_real_typed_paths_scope_and_replayable_parameters(store, pipeline_falkor):
    seed_sql(store)
    g = GraphMirror()
    g.query('active_global', """
        CREATE (:GraphMeta {id:"schema",owner:"test-owner"}),
          (e:Event {id:"event1",title:"Rail"}),(b:Event {id:"event2",title:"Wind"}),
          (a:Article {id:"source1",title:"station"}),(p:Person:Entity {id:"test person",name:"Test Person"}),
          (o:Organization:Entity {id:"company",name:"Company"}),(z:Place {iso:"ke"}),
          (e)-[:HAS_SOURCE]->(a),(a)-[:MENTIONS]->(p),(a)-[:MENTIONS]->(o),
          (e)-[:RELATED_EVENT]->(b),(e)-[:ACTION_AT]->(z),
          (ua:Article {id:"uz",title:"Union dispatch"}),(m:EventMention {id:"m",trigger:"met",quote:"They met",revision:2}),
          (arg:Argument {id:"ar",text:"The Bureau",role:"participant"}),
          (n:Referent {id:"name:organization:the bureau",name:"the bureau",entity_type:"organization",identity_status:"name_candidate"}),
          (b)-[:HAS_SOURCE]->(ua)-[:DESCRIBES]->(m)-[:HAS_ARGUMENT]->(arg)-[:REFERS_TO]->(n)
    """)
    p = fetch(store,g,relation='people', filters={'entity':'Test Person'})
    assert p['backend'] == 'falkordb', p['reason']
    assert 'Person:test person' in {node['id'] for node in p['nodes']}
    assert [(s['parameters'].get('entity')) for s in p['query']['stages'] if '$entity' in s['cypher']] == ['test person'] * 2
    assert 'test person' not in p['query']['cypher'] and p['query']['executed']
    grounded = fetch(store,g,relation='organizations',filters={'entity':'The Bureau'})
    assert {node['id'] for node in grounded['nodes']} == {'Event:event2', 'Article:uz', 'EventMention:m', 'Argument:ar', 'Referent:name:organization:the bureau'}
    assert next(n for n in grounded['nodes'] if n['kind'] == 'EventMention')['details']['revision'] == 2
    assert {edge['kind'] for edge in grounded['edges']} == {'HAS_SOURCE','DESCRIBES','HAS_ARGUMENT','REFERS_TO'}
    assert not fetch(store,g,relation='organizations',filters={'entity':'Test Person'})['nodes']
    assert not fetch(store,g,relation='people',seed='event2',filters={'entity':'Test Person'})['nodes']
    centered = fetch(store,g,relation='people',seed='event1',filters={'entity':'Test Person'})
    assert {'Person:test person','Event:event1'} <= {n['id'] for n in centered['nodes']}
    assert all('$scan' not in s['cypher'] for s in centered['query']['stages'])
    for relation, kinds in [('sources',{'Event','Article'}),('places',{'Event','Place'}),('related',{'Event'})]:
        res = fetch(store,g,relation=relation)
        assert res['backend'] == 'falkordb' and res['state'] == 'ready', (relation,res['reason'])
        assert {node['kind'] for node in res['nodes']} == kinds
    for relation in ('all','related'):
        constrained = fetch(store,g,seed='event1',relation=relation, filters={'topic':'topic1'})
        assert 'Event:event2' not in {n['id'] for n in constrained['nodes']}
        wide = fetch(store,g,scope='global',seed='event1',relation=relation,filters={'topic':'topic1'})
        assert 'Event:event2' in {n['id'] for n in wide['nodes']}, wide


def test_five_thousand_roots_without_full_document_or_graph_reads(store, monkeypatch):
    monkeypatch.delenv('NEWS2DOUYIN_FALKOR_URL', raising=False)
    with Session(store) as session:
        values = [dict(key=f'new-{n}',title='event',seen='2026-11-20T12:00:00Z', priority=1,band='',
                       reason='',evidence='',headings='',material='',sources='[]',geography='{}') for n in range(5002)]
        session.bulk_insert_mappings(RadarEntry,values)
        session.bulk_insert_mappings(Event,[dict(event_key=v['key'],event_title=v['title']) for v in values])
        session.commit()
    data = fetch(store, GraphMirror(), limit=5000)
    assert len(data['nodes']) == 5000 and data['truncated']
    assert not data['query']['executed']
    with pytest.raises(ValueError):
        fetch(store, GraphMirror(), limit=5001)

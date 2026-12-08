"""Parameterized queries for the organized-events graph.

PostgreSQL chooses event roots with the same predicate as the radar list. FalkorDB
expands only those roots. Exact entity lookups begin at the indexed Entity.id;
the name is normalized in the same way as the projection writer.
"""
from sqlalchemy import or_
from sqlmodel import select

from ..extraction.schema import entity_key, referent
from ..knowledge import radar
from ..knowledge.models import GraphRelation
from ..search.dates import date_range
from .models import RadarEntry

RELATIONS = ('all', 'sources', 'people', 'organizations', 'places', 'related')
FILTERS = frozenset(('channel', 'provider', 'band', 'topic', 'country', 'mode', 'q',
                     'period', 'start', 'end', 'entity'))
BATCH = 64
ROOT_QUERY = ('UNWIND $keys AS key MATCH (e:Event {id:key}) '
              'RETURN e.id,e.title,e.seen')
SOURCE_QUERY = (
    'UNWIND $keys AS key CALL { WITH key MATCH (e:Event {id:key})-[r:HAS_SOURCE]->(a:Article) '
    'RETURN e,a,r LIMIT $take } RETURN e.id,id(r),a.id,a.title,a.url,a.domain')
PLACE_QUERY = (
    'UNWIND $keys AS key CALL { WITH key MATCH (e:Event {id:key})-[r:ACTION_AT|IMPACTS]->(p:Place) '
    'RETURN e,p,r LIMIT $take } RETURN e.id,id(r),type(r),p.iso,p.name,r.article,r.revision,r.quote')
RELATED_QUERY = (
    'UNWIND $keys AS key CALL { WITH key MATCH (e:Event {id:key})-[r:RELATED_EVENT]-(b:Event) '
    'RETURN e,r,b LIMIT $take } RETURN e.id,id(r),id(startNode(r))=id(e),'
    'b.id,b.title,b.seen,r.weight,r.evidence')


def _entity_test(relation):
    return {'organizations': 'n:Organization', 'people': 'n:Person',
            'all': '(n:Person OR n:Organization)'}[relation]


def entity_lookup(relation):
    return ('MATCH (n:Entity {id:$entity}) WHERE ' + _entity_test(relation) +
            ' WITH n MATCH (n)<-[:MENTIONS]-(:Article)<-[:HAS_SOURCE]-(e:Event) '
            'WITH e LIMIT $scan WITH e.id AS key, count(*) AS paths RETURN key,paths')


def referent_terms(relation, entity):
    types = {'people': ['person'], 'organizations': ['organization'],
             'all': ['person', 'organization']}[relation]
    name = entity_key(entity)
    ids = ['name:' + kind + ':' + name for kind in types]
    curated = referent('actor', entity)
    if curated and curated.split(':', 1)[0] in types:
        ids.append(curated)
    return dict(types=types, ref_ids=ids)


def referent_lookup():
    return ('UNWIND $ref_ids AS ref MATCH (n:Referent {id:ref}) WHERE n.entity_type IN $types '
            'WITH n MATCH (n)<-[:REFERS_TO]-(:Argument)<-[:HAS_ARGUMENT]-(:EventMention)'
            '<-[:DESCRIBES]-(:Article)<-[:HAS_SOURCE]-(e:Event) '
            'WITH e LIMIT $scan WITH e.id AS key, count(*) AS paths RETURN key,paths')


def paths(relation, exact=False):
    if exact or relation in ('people', 'organizations'):
        predicate = _entity_test(relation) + (' AND n.id=$entity' if exact else '')
        grounded = ('UNWIND $keys AS key CALL { WITH key MATCH (e:Event {id:key})'
                    '-[s:HAS_SOURCE]->(a:Article)-[d:DESCRIBES]->(m:EventMention)'
                    '-[h:HAS_ARGUMENT]->(arg:Argument)-[t:REFERS_TO]->(n:Referent) '
                    'WHERE n.entity_type IN $types' + (' AND n.id IN $ref_ids' if exact else '') +
                    ' RETURN e,s,a,d,m,h,arg,t,n LIMIT $take } RETURN e.id,id(s),a.id,a.title,'
                    'a.url,a.domain,id(d),m.id,m.trigger,m.quote,m.revision,id(h),arg.id,arg.text,'
                    'arg.role,id(t),n.id,n.name,n.entity_type,n.identity_status')
        return (('mentions', 'UNWIND $keys AS key CALL { WITH key MATCH '
                 '(e:Event {id:key})-[s:HAS_SOURCE]->(a:Article)-[r:MENTIONS]->(n:Entity) WHERE ' +
                 predicate + ' RETURN e,s,a,r,n LIMIT $take } '
                 'RETURN e.id,id(s),a.id,a.title,a.url,a.domain,id(r),n.id,n.name,labels(n)'), ('grounded', grounded))
    entries = (('sources', SOURCE_QUERY), ('places', PLACE_QUERY), ('related', RELATED_QUERY))
    return entries if relation == 'all' else tuple(row for row in entries if row[0] == relation)


def cypher_preview(relation, *, entity=False):
    if relation not in RELATIONS:
        raise ValueError('未知关系类型')
    if entity and relation not in ('people', 'organizations', 'all'):
        raise ValueError('实体名称只用于人物或机构关系')
    queries = [entity_lookup(relation), referent_lookup()] if entity else []
    queries.append(ROOT_QUERY)
    if relation == 'all' and not entity:
        # The complete view uses the viewer's bounded typed adjacency templates.
        from .graph_explorer import _neighbor_query
        queries.append(_neighbor_query('HAS_SOURCE|ACTION_AT|IMPACTS', False))
    else:
        queries.extend(query for _, query in paths(relation, entity))
    return '\n\n'.join(queries)


def validate(filters, relation, scope, seed):
    if relation not in RELATIONS or scope not in ('organized', 'global'):
        raise ValueError('未知关系类型或范围')
    if not isinstance(seed, str) or len(seed) > 200:
        raise ValueError('事件编号过长')
    if any(key not in FILTERS or not isinstance(value, str) or len(value) > 200
           for key, value in filters.items()):
        raise ValueError('事件筛选条件无效')
    f = radar.checked(**filters)
    f.pop('view')
    if f.get('mode', 'contains') not in ('contains', 'terms'):
        raise ValueError('未知搜索方式')
    if f.get('entity'):
        if relation not in ('people', 'organizations', 'all'):
            raise ValueError('实体名称只用于人物或机构关系')
        f['entity'] = f['entity'].strip().casefold()
    if f.get('start') or f.get('end'):
        date_range('custom', f.get('start', ''), f.get('end', ''), 'Asia/Shanghai')
        if f['period'] == 'auto':
            f['period'] = 'all'
    return f


def unrestricted(f):
    return (f.get('period') == 'all' and f.get('channel') == f.get('provider') == 'all'
            and not any(f.get(k) for k in ('q', 'topic', 'band', 'country', 'start', 'end', 'entity')))


def event_rows(s, filters, seed, cap, candidates=None):
    f = dict(filters)
    start, end = date_range('custom', f.pop('start', ''), f.pop('end', ''), 'Asia/Shanghai')
    f.pop('entity', None)
    if candidates is not None and not candidates:
        return [], False
    stmt, historic = radar.statement(s, f, columns=(RadarEntry.key, RadarEntry.title, RadarEntry.seen))
    if start:
        stmt = stmt.where(RadarEntry.seen >= start.replace('+00:00', 'Z'))
    if end:
        stmt = stmt.where(RadarEntry.seen < end.replace('+00:00', 'Z'))
    if candidates is not None:
        stmt = stmt.where(RadarEntry.key.in_(candidates))
    if not seed:
        return s.exec(stmt.limit(cap + 1)).all(), historic
    center = s.exec(stmt.where(RadarEntry.key == seed).limit(1)).first()
    if center is None:
        return [], historic
    # Retain exactly one root. Neighbors are separately checked against this same
    # selection; an unrelated item must never replace a missing center.
    return [center], historic


def related_in_scope(s, filters, keys):
    if not keys:
        return set()
    rows, _ = event_rows(s, filters, '', len(keys), keys)
    return {r[0] for r in rows}


def sql_neighbors(s, keys, row_limit):
    return s.exec(select(GraphRelation).where(or_(GraphRelation.source.in_(keys),
                                                   GraphRelation.target.in_(keys)))
                  .order_by(GraphRelation.weight.desc(), GraphRelation.key).limit(row_limit)).all()

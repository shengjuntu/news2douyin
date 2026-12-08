"""One bounded read of the global activity graph for an organized-events selection."""
from collections import Counter
from redis.exceptions import RedisError
from sqlmodel import Session, select

from ..selection.source_content import source_url
from ..storage.models import Article, ArticleEventLink
from . import graph_explorer as viewer
from . import graph_query as plan
from .models import DeskMeta, EventPlace, RadarEntry
from .places import countries

_GRAPH = 'active_global'
_PER_ROOT = 24


class _Trace:
    """Expose the actual read templates and one bounded parameter sample per shape."""
    def __init__(self, budget):
        self.budget = budget
        self.statements = {}

    def __call__(self, graph, statement, **params):
        if statement not in self.statements:
            self.statements[statement] = {
                'parameters': {key: value[:8] if isinstance(value, list) else value for key, value in params.items()},
                'list_lengths': {key: len(value) for key, value in params.items() if isinstance(value, list)},
                'batches': 0,
            }
        self.statements[statement]['batches'] += 1
        return self.budget(graph, statement, **params)


def _event(key, title, seen=''):
    return viewer._node('Event', key, title, viewer._local_url('Event', key), seen=seen)


def _source(key, title, url, domain):
    return viewer._node('Article', key, title, source_url(url) or viewer._local_url('Article', key), domain=domain)


def _add_path(result, root, nodes, edges):
    # A full budget must not create isolated nodes from a half-emitted path.
    need = {node['id'] for node in [root, *nodes] if node['id'] not in result.nodes}
    if len(result.nodes) + len(need) > result.limit:
        result.truncated = True
        return
    for node in [root, *nodes]:
        result.add(node)
    for key, source, target, kind, details in edges:
        result.connect(key, source, target, kind, **details)


def _grounded_path(result, root, source_edge, fields):
    (key, title, url, domain, described, mid, trigger, excerpt, version, has_arg,
     aid, text, role, points, rid, name, entity_type, identity) = fields
    article = _source(key, title, url, domain)
    mention = viewer._node('EventMention', mid, trigger, quote=excerpt, revision=version)
    argument = viewer._node('Argument', aid, text, role=role)
    referent = viewer._node('Referent', rid, name, type=entity_type, identity=identity)
    nodes = [root, article, mention, argument, referent]
    links = [(source_edge, 'HAS_SOURCE'), (described, 'DESCRIBES'), (has_arg, 'HAS_ARGUMENT'), (points, 'REFERS_TO')]
    edges = [('edge:' + str(edge), a['id'], b['id'], kind, {}) for (edge, kind), a, b in zip(links, nodes, nodes[1:])]
    _add_path(result, root, nodes[1:], edges)


def _read_paths(session, read, result, events, relation, entity, filters, scope, seed, family_roots):
    roots = {key: _event(key, title, seen) for key, title, seen in events}
    matched = set()
    for start in range(0, len(events), plan.BATCH):
        keys = [row[0] for row in events[start:start + plan.BATCH]]
        live = read(_GRAPH, plan.ROOT_QUERY, keys=keys)
        live_keys = []
        for key, title, seen in live:
            roots[key] = _event(key, title, seen)
            matched.add(key)
            live_keys.append(key)
        for family, query in plan.paths(relation, bool(entity)):
            if not live_keys:
                continue
            params = dict(keys=live_keys, take=_PER_ROOT + 1)
            if family_roots is not None:
                params['keys'] = [key for key in live_keys if key in family_roots[family]]
                if not params['keys']:
                    continue
            if family == 'grounded':
                terms = plan.referent_terms(relation, entity)
                params['types'] = terms['types']
                if entity:
                    params['ref_ids'] = terms['ref_ids']
            elif entity:
                params['entity'] = entity
            rows = read(_GRAPH, query, **params)
            allowed = set(roots)
            if family == 'related' and (scope == 'global' or seed):
                outside = {row[3] for row in rows} - allowed
                allowed.update(outside if scope == 'global' else plan.related_in_scope(session, filters, outside))
            counts = Counter()
            for e, edge, *fields in rows:
                counts[e] += 1
                if counts[e] > _PER_ROOT:
                    result.truncated = True
                    continue
                root = roots[e]
                r = 'edge:' + str(edge)
                if family in ('sources', 'mentions'):
                    key, title, url, domain = fields[:4]
                    article = _source(key, title, url, domain)
                    nodes = [article]
                    edges = [(r, root['id'], article['id'], 'HAS_SOURCE', {})]
                    if family == 'mentions':
                        rel, identity, name, labels = fields[4:]
                        kind = 'Organization' if relation == 'organizations' or 'Person' not in labels else 'Person'
                        person = viewer._node(kind, identity, name or identity)
                        nodes.append(person)
                        edges.append(('edge:' + str(rel), article['id'], person['id'], 'MENTIONS', {}))
                    _add_path(result, root, nodes, edges)
                elif family == 'grounded':
                    _grounded_path(result, root, edge, fields)
                elif family == 'places':
                    kind, iso, name, article, revision, excerpt = fields
                    place = viewer._node('Place', iso, name or countries().get(iso, iso), code=iso)
                    _add_path(result, root, [place], [(r, root['id'], place['id'], kind,
                              dict(article=article, revision=revision, quote=excerpt))])
                elif family == 'related':
                    direct, key, title, seen, weight, evidence = fields
                    if key not in allowed:
                        continue
                    target = _event(key, title, seen)
                    if key not in roots and scope == 'global':
                        target['details']['scope'] = '扩展关联事件'
                    a, b = (root['id'], target['id']) if direct in (True, 1, 'true') else (target['id'], root['id'])
                    _add_path(result, root, [target], [(r, a, b, 'RELATED_EVENT', dict(weight=weight, evidence=evidence))])
        if len(result.nodes) >= result.limit and start + plan.BATCH < len(events):
            result.truncated = True
            return
    return len(matched) < len(roots)


def _sql_result(session, result, events, relation, filters, scope, seed):
    roots = {key: _event(key, title, seen) for key, title, seen in events}
    keys = list(roots)
    if not keys:
        return
    if relation == 'all':
        viewer._summary_global(session, result, events)
        if not seed and scope != 'global':
            return
        relation = 'related'
    if relation == 'places':
        rows = session.exec(select(EventPlace).where(EventPlace.event.in_(keys)).order_by(EventPlace.key)
                            .limit(result.edge_limit + 1)).all()
        result.truncated |= len(rows) > result.edge_limit
        for row in rows[:result.edge_limit]:
            root = roots[row.event]
            place = viewer._node('Place', row.iso, countries().get(row.iso, row.iso), code=row.iso)
            _add_path(result, root, [place], [(row.key, root['id'], place['id'],
                      'ACTION_AT' if row.role == 'action' else 'IMPACTS',
                      dict(article=row.article, revision=row.revision, quote=row.quote))])
    elif relation == 'sources':
        rows = session.exec(select(ArticleEventLink.event_key, Article.article_key, Article.title,
                                   Article.url, Article.source_domain).join(Article, Article.article_key == ArticleEventLink.article_key)
                            .where(ArticleEventLink.event_key.in_(keys)).order_by(ArticleEventLink.event_key, Article.article_key)
                            .limit(result.edge_limit + 1)).all()
        result.truncated |= len(rows) > result.edge_limit
        for event, key, title, url, domain in rows[:result.edge_limit]:
            root = roots[event]
            article = _source(key, title, url, domain)
            _add_path(result, root, [article], [('source:' + event + '/' + key, root['id'], article['id'], 'HAS_SOURCE', {})])
    elif relation == 'related':
        rows = plan.sql_neighbors(session, keys, result.edge_limit + 1)
        result.truncated |= len(rows) > result.edge_limit
        neighbors = {key for row in rows for key in (row.source, row.target) if key not in roots}
        if neighbors and (seed or scope == 'global'):
            query = select(RadarEntry.key, RadarEntry.title, RadarEntry.seen).where(RadarEntry.key.in_(neighbors))
            if scope == 'global':
                more = session.exec(query).all()
            else:
                more, _ = plan.event_rows(session, filters, '', len(neighbors), neighbors)
            for key, title, seen in more:
                roots[key] = _event(key, title, seen)
                if scope == 'global':
                    roots[key]['details']['scope'] = '扩展关联事件'
        for row in rows[:result.edge_limit]:
            if row.source in roots and row.target in roots:
                a, b = roots[row.source], roots[row.target]
                _add_path(result, a, [b], [(row.key, a['id'], b['id'], 'RELATED_EVENT',
                          dict(weight=row.weight, evidence=row.evidence))])


def explore_selection(engine, mirror, filters, scope, seed, relation, limit):
    filters = plan.validate(filters, relation, scope, seed)
    entity = filters.get('entity', '')
    # Keep room for projected related materials while allowing sparse selections
    # to fill the whole node budget. Typed queries drop roots without a match.
    event_cap = limit
    result = viewer._View(limit)
    history = False
    read = None
    owner = ''
    events = None
    with Session(engine) as session:
        record = session.get(DeskMeta, 'graph_owner')
        owner = record.value if record else ''
        if not entity or seed:
            events, history = plan.event_rows(session, filters, seed, event_cap)
    more = bool(events and len(events) > event_cap)
    reason = 'unconfigured' if not mirror.url else 'pending'
    executed = False
    answered = False
    if mirror.url and owner:
        try:
            timeout = viewer._milliseconds('SOCKET_TIMEOUT_MS', 1000, 100, 6000)
            with mirror.explorer_client(timeout) as client:
                read = _Trace(viewer._ReadBudget(mirror, client))
                graph_owner = read(_GRAPH, viewer._OWNER_QUERY, key='schema')
                if graph_owner and graph_owner[0][0] == owner:
                    executed = True
                    family_roots = None
                    if entity and not seed:
                        probe = min(16000, max(1024, limit * 4))
                        # Count duplicate reports inside a bounded scan. If the bound
                        # is reached, even an empty SQL intersection is only partial.
                        scan = min(32000, probe * 3)
                        lookups = (('mentions', plan.entity_lookup(relation), dict(entity=entity)),
                                   ('grounded', plan.referent_lookup(), plan.referent_terms(relation, entity)))
                        family_roots = {}
                        for family, lookup, params in lookups:
                            candidates = read(_GRAPH, lookup, scan=scan, **params)
                            more |= sum(row[1] for row in candidates) >= scan or len(candidates) > probe
                            family_roots[family] = set(sorted(row[0] for row in candidates)[:probe])
                        # The branches can both attest the same event.
                        identities = family_roots['mentions'] | family_roots['grounded']
                        with Session(engine) as session:
                            events, history = plan.event_rows(session, filters, seed, event_cap, identities)
                    more |= len(events) > event_cap
                    roots = events[:event_cap]
                    if relation == 'all' and not entity:
                        cap = max(1, (limit + 1) // 2)
                        first_keys = [row[0] for row in roots[:cap]]
                        extra = scope == 'global' and not seed and plan.unrestricted(filters)
                        with Session(engine) as session:
                            neighbor_scope = (lambda keys: plan.related_in_scope(session, filters, keys)) if seed and scope == 'organized' else None
                            found = viewer._read_snapshot(_GRAPH, None, first_keys, result, read=read,
                                                          extra_roots=extra, related_scope=neighbor_scope,
                                                          global_neighbors=scope == 'global')
                        room = limit - len(result.nodes)
                        tail_keys = [row[0] for row in roots[cap:cap + room]]
                        for start in range(0, len(tail_keys), plan.BATCH):
                            batch = tail_keys[start:start + plan.BATCH]
                            for key, title, seen in read(_GRAPH, plan.ROOT_QUERY, keys=batch):
                                result.add(_event(key, title, seen))
                        if roots[cap:]:
                            # Extra events are visible but their edges were not traversed.
                            more = True
                        projected = {node['id'][6:] for node in result.nodes.values() if node['kind'] == 'Event'}
                        missing = any(key not in projected for key in first_keys + tail_keys)
                        reason = 'pending' if missing else ''
                        answered = found or not roots
                    else:
                        with Session(engine) as session:
                            missing = _read_paths(session, read, result, roots, relation, entity, filters, scope, seed, family_roots)
                        reason = 'pending' if missing else ''
                        answered = not missing or bool(result.nodes)
                elif graph_owner:
                    reason = 'owner_mismatch'
        except (RedisError, viewer._BudgetSpent) as exc:
            reason = viewer._read_failure(exc)
    if result.nodes or answered:
        viewer._hide_archived_focuses(engine, result)
        backend = 'falkordb'
    else:
        backend = 'sql'
        if not entity and relation not in ('people', 'organizations'):
            with Session(engine) as session:
                _sql_result(session, result, (events or [])[:event_cap], relation, filters, scope, seed)
    result.truncated |= more
    payload = result.payload('global', None, backend, reason)
    if not result.nodes and (reason or more):
        payload['state'] = 'partial' if backend == 'falkordb' else 'degraded'
    queries = {k: v for k, v in (read.statements.items() if read else []) if k != viewer._OWNER_QUERY}
    # Each operator appears once even when many parameter batches ran.
    payload['query'] = dict(filters=filters, relation=relation, scope=scope, seed=seed, historical=history,
                            executed=bool(executed and queries), cypher='\n\n'.join(queries) or plan.cypher_preview(relation, entity=bool(entity)),
                            parameters=next(iter(queries.values()))['parameters'] if queries else {},
                            stages=[dict(cypher=text, **sample) for text, sample in queries.items()],
                            source_supported=not (backend == 'sql' and (entity or relation in ('people', 'organizations'))))
    return payload

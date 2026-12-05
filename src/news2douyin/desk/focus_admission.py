"""Match a saved graph using structured action roles and existing event vectors."""

import json
from math import fsum

from sqlmodel import select

from ..event_embeddings.models import EventEmbeddingJob, EventEmbeddingRecord
from ..event_embeddings.search import unit_vector
from . import intent
from .rules import norm

_ROLE = {'participant': {'actor', 'speaker', 'participant'}, 'actor': {'actor'},
         'speaker': {'speaker'}, 'target': {'target'}}


def _names(node):
    return {norm(name) for name in intent._aliases(node)}


def _has_role(node, arguments, role=None):
    names = _names(node)
    return any(arg['role'] in (role or _ROLE[node.role]) and norm(arg['text']) in names
               for arg in arguments)


def direct(spec, card):
    """Return a citation only for a typed, explicitly recorded participation."""
    nodes = {node.id: node for node in spec.entities}
    for source in intent._evidence_sources(card):
        for action in source['actions']:
            quote = action['quote']
            if len(quote) < 4 or action['status'] in ('uncertain', 'rumored', 'denied', 'hypothetical'):
                continue
            args = action['arguments']
            text = norm(quote)
            if any(intent._word_hit(word, text) for word in spec.exclude):
                continue
            if spec.keywords and not any(intent._word_hit(word, text) for word in spec.keywords):
                continue
            if spec.geography and not any(arg['role'] == 'location' and any(intent._word_hit(place, norm(arg['text']))
                    for place in spec.geography) for arg in args):
                continue
            evidence = intent.Evidence(article=source['article'], revision=source['revision'], quote=quote)
            if (spec.time_start or spec.time_end) and not intent._in_time_window(spec, [source], [evidence]):
                continue
            for node in nodes.values():
                if node.type not in ('person', 'organization') or not _has_role(node, args):
                    continue
                if node.office_scope:
                    day = action.get('date') or ''
                    office = next((office for office in node.office_scope
                        if day and office.start <= day and (not office.end or day <= office.end)), None)
                    if not office or not any(intent._word_hit(term, text) for term in node.office_terms):
                        continue
                    return dict(decision='core', method='graph_rule', evidence=[evidence.model_dump()],
                                reason=f'关联职位「{office.title}」的任内行动命中故事线', questions=[])
                if not node.core:
                    continue
                edges = [edge for edge in spec.relations if node.id in (edge.subject, edge.object)]
                if edges and not any(_relation(edge, nodes, args, text) for edge in edges):
                    continue
                return dict(decision='core', method='graph_rule',
                            reason=f'过滤图核心节点「{node.name}」的行动角色命中',
                            evidence=[evidence.model_dump()], questions=[])
    return None


def _relation(edge, nodes, args, text):
    return (any(intent._word_hit(word, text) for word in edge.keywords or [edge.relation])
            and (not edge.subject or (edge.subject in nodes and _has_role(nodes[edge.subject], args, _ROLE['participant'])))
            and (not edge.object or (edge.object in nodes and _has_role(nodes[edge.object], args, {'target', 'participant'}))))


def semantic(session, spec, event_key):
    seeds = {node.event_key: node for node in spec.entities
             if node.core and node.type == 'event' and node.event_key and node.event_key != event_key}
    if not seeds:
        return None
    rows = {record.event_key: record for record in session.exec(
        select(EventEmbeddingRecord).join(EventEmbeddingJob, EventEmbeddingJob.event_key == EventEmbeddingRecord.event_key)
        .where(EventEmbeddingRecord.event_key.in_([event_key, *seeds]), EventEmbeddingJob.state == 'ready'))}
    event = rows.get(event_key)
    if not event:
        return None
    vector = _vector(event.embedding)
    if not vector:
        return None
    best = None
    for key, node in sorted(seeds.items()):
        record = rows.get(key)
        if not record or record.profile != event.profile:
            continue
        seed = _vector(record.embedding)
        if seed is None or len(seed) != len(vector):
            continue
        score = min(1., fsum(a * b for a, b in zip(seed, vector)))
        if score >= spec.similarity and (best is None or score > best['similarity']):
            best = dict(kind='semantic', seed=key, label=node.name, similarity=round(score, 4),
                        threshold=spec.similarity, profile=event.profile,
                        event_hash=event.content_hash, seed_hash=record.content_hash)
    return best


def _vector(value):
    try:
        return unit_vector(json.loads(value))
    except (ValueError, TypeError, RecursionError):
        return None


def grouped(card):
    """Use one representative for syndicated reports of the same event action."""
    from types import SimpleNamespace
    sources = intent._sources(card)
    fingerprints = set()
    representatives = []
    for source in sources:
        actions = source.get('actions', [])
        claims = frozenset((item.get('kind'), item.get('date'), norm(item.get('quote') or ''))
                           for item in actions if isinstance(item, dict) and item.get('quote'))
        text = norm(source.get('content') or '')
        key = ('actions', claims) if claims else ('report', text or norm(source.get('title') or ''))
        if key in fingerprints:
            continue
        fingerprints.add(key)
        representatives.append(source)
        if len(representatives) == 4:
            break
    return SimpleNamespace(**{**vars(card), 'sources': representatives})


def _official_evidence(spec, row, lead):
    from datetime import date
    try:
        day = date.fromisoformat(row.event_date).isoformat()
    except (TypeError, ValueError):
        return None
    if not row.event_code or (spec.time_start and day < spec.time_start) or (spec.time_end and day > spec.time_end):
        return None
    args = [dict(role=role, text=name) for role, name in (
        ('actor', row.actor1_name), ('target', row.actor2_name), ('location', row.action_place)) if name]
    # Confirm the coded actor also appears in the actual report title.
    title = norm(lead.title)
    nodes = {node.id: node for node in spec.entities}
    text = norm(lead.title + '\n' + lead.excerpt)
    if any(intent._word_hit(word, text) for word in spec.exclude):
        return None
    if spec.keywords and not any(intent._word_hit(word, text) for word in spec.keywords):
        return None
    if spec.geography and not any(intent._word_hit(word, norm(row.action_place))
                                  for word in spec.geography):
        return None
    for node in nodes.values():
        if not node.core or node.type not in ('person', 'organization') or not _has_role(node, args):
            continue
        if not any(intent._word_hit(name, title) for name in _names(node)):
            continue
        edges = [edge for edge in spec.relations if node.id in (edge.subject, edge.object)]
        if edges and not any(_relation(edge, nodes, args, text) for edge in edges):
            continue
        return f'过滤图核心节点「{node.name}」命中 GDELT 行动角色，报道标题包含该对象'
    return None



def source_event_key(candidate):
    from ..extraction.schema import stable_id
    return 'evt_focus_' + stable_id('gdelt', candidate.removeprefix('gdelt:'))


def official_step(engine, *, now=None):
    """Drain a pre-upgrade graph_pending row through the shared adoption gate."""
    from datetime import datetime, timezone
    from sqlmodel import Session
    from .focus_lead_admission import process
    from .focus_models import FocusLead
    with Session(engine) as session:
        key = session.exec(select(FocusLead.key).where(FocusLead.status == 'graph_pending')
                           .order_by(FocusLead.observed_at, FocusLead.key).limit(1)).first()
        return process(session, key, now or datetime.now(timezone.utc)) if key else False


def group_key(spec_version, watch_key, card, profile):
    """Identify conservative same-action groups in the semantic stream.

    A report with multiple distinct actions stays independent. Repeated events
    with different occurrence dates must never share an admission.
    """
    from ..extraction.schema import stable_id
    actions = set()
    for source in intent._evidence_sources(card):
        for action in source['actions']:
            day = action['date'] or ''
            quote = norm(action['quote'])
            people = tuple(sorted({(arg['role'], norm(arg['text'])) for arg in action['arguments']
                                   if arg['role'] in ('actor', 'speaker', 'participant', 'target')}))
            if isinstance(day, str) and len(day) == 10 and people and len(quote) >= 16 and action['kind']:
                actions.add((day, action['kind'], people, quote))
    if len(actions) == 1:
        return 'focus_group_' + stable_id(watch_key, spec_version, profile, json.dumps(sorted(actions), ensure_ascii=False))
    return ''


def existing_group(session, key, watch):
    from .models import DeskMeta, WatchEvent
    if not key:
        return ''
    marker = session.get(DeskMeta, key)
    if not marker:
        return ''
    member = session.get(WatchEvent, (watch, marker.value))
    return marker.value if member and member.choice != 'exclude' else ''

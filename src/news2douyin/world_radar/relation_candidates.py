"""Read model-selected direct antecedents of a specific timeline action."""
from hashlib import sha256

from sqlmodel import select

from ..causal.chronology import excerpt_time, interval
from ..causal.models import CausalAgentNote, CausalInvestigation, CausalNode, CausalProgressRoot
from ..causal.service import program_citation
from ..dedup.normalize import canonicalize_url
from ..selection.source_content import source_url
from ..storage.articles import lock_news
from ..storage.utils import loads
from .models import WorldProgress, WorldStorySource


def _progress(session, key):
    progress = session.get(WorldProgress, key)
    if progress is None:
        raise KeyError('进展已变更，请重新打开议题时间线')
    return progress


def progress_seed(session, key):
    row = _progress(session, key)
    data = loads(row.card_json, {})
    return dict(progress_key=row.key, action_id=row.action_id, story_id=row.story_id, source_kind=data.get('source_kind'),
                text=data['title'], event_key=row.event_key, event_at=data.get('occurred_on') or '')


def _unique_event_action(session, event_key, day=''):
    query = select(WorldProgress.action_id).where(WorldProgress.event_key == event_key)
    if day:
        query = query.where(WorldProgress.day == day)
    ids = session.exec(query.distinct().limit(2)).all()
    return ids[0] if len(ids) == 1 else None


def _root_matches(session, case, target, root):
    binding = session.get(CausalProgressRoot, case.key)
    card = loads(target.card_json, {})
    if root.parent_key or root.event_key != case.event_key or case.event_at != root.occurred_at:
        return False
    if binding:
        return (binding.action_id == target.action_id and root.text == card['title']
                and case.event_key == target.event_key
                and (not card.get('occurred_on') or case.event_at == card['occurred_on']))
    # Older cases identify a whole curated event. Require a single indexed
    # action and matching title/day; never choose one of several developments.
    return bool(target.event_key and case.event_key == target.event_key and card.get('occurred_on')
                and case.event_at == card['occurred_on'] and root.text.split('\n', 1)[0] == card['title']
                and _unique_event_action(session, target.event_key) == target.action_id)


def _earlier(source_time, target):
    stamp = interval(source_time)
    return bool(stamp and stamp[0] < target[0] and stamp[1] <= target[0])


def _child_action(session, node, cited_url, progress_key=None):
    document_id = sha256(canonicalize_url(cited_url).encode()).hexdigest()
    query = (select(WorldProgress).join(WorldStorySource, WorldStorySource.progress_key == WorldProgress.key)
             .where(WorldStorySource.document_id == document_id))
    if node.event_key and node.ref == node.event_key:
        # Text retrieval returns an event ID, not a movement ID. Evidence and
        # date can disambiguate it only when one distinct action is possible.
        exact_day = node.occurred_at if len(node.occurred_at) == 10 else ''
        action = _unique_event_action(session, node.event_key, exact_day)
        if not action:
            return None
        query = query.where(WorldProgress.action_id == action, WorldProgress.event_key == node.event_key)
    elif node.ref.startswith('action:') and not node.event_key:
        action = node.ref.removeprefix('action:')
        query = query.where(WorldProgress.action_id == action)
        if progress_key:
            query = query.where(WorldProgress.key == progress_key)
    elif node.ref.startswith('gdelt:') and not node.event_key:
        query = query.where(WorldProgress.key == node.ref)
    else:
        return None
    return session.exec(query.order_by(WorldProgress.key).limit(1)).first()


def _candidate(session, case, parent, node, target):
    if (node.case_key != case.key or node.parent_key != parent.key or node.depth != 1
            or node.time_status != 'earlier' or not node.reason.strip()):
        return None
    target_time = interval(parent.occurred_at)
    if not target_time:
        return None
    evidence = [item for item in loads(node.sources_json, []) if isinstance(item, dict)]
    source = program_citation(evidence, node.reason)
    if (not source or source.get('kind') == 'local_headline' or not source.get('cited_quote')
            or not _earlier(excerpt_time(source), target_time)
            or interval(node.published_at) != interval(excerpt_time(source))):
        return None
    url = source_url(source.get('url'))
    if not url:
        return None
    earlier = _child_action(session, node, url, source.get('progress_key'))
    if not earlier or earlier.action_id == target.action_id:
        return None
    data = loads(earlier.card_json, {})
    # Require an actual action date for a progression edge. A dated article
    # about an undated event is still available in the investigation itself.
    occurred = data.get('occurred_on')
    if not _earlier(occurred, target_time) or node.occurred_at and interval(node.occurred_at) != interval(occurred):
        return None
    return dict(from_key=earlier.key, from_title=data['title'], to_key=target.key, kind='causes',
                mechanism=node.reason[:2000], case_key=case.key, node_key=node.key,
                source_url=url, quote=source['cited_quote'])


def _case_roots(session, target):
    bound = session.exec(select(CausalProgressRoot.case_key)
                         .join(CausalInvestigation, CausalInvestigation.key == CausalProgressRoot.case_key)
                         .where(CausalProgressRoot.action_id == target.action_id)
                         .order_by(CausalInvestigation.updated_at.desc(), CausalProgressRoot.case_key).limit(24)).all()
    # Read the legacy recency index before filtering. No application-wide scan
    # on the unindexed event_key in installations upgrading from 0.61.
    recent = []
    if target.event_key:
        cases = session.exec(select(CausalInvestigation)
                             .order_by(CausalInvestigation.updated_at.desc()).limit(24)).all()
        recent = [case.key for case in cases if case.event_key == target.event_key]
    keys = list(dict.fromkeys([*bound, *recent]))
    return session.exec(select(CausalInvestigation, CausalNode)
                        .join(CausalNode, CausalNode.case_key == CausalInvestigation.key)
                        .where(CausalInvestigation.key.in_(keys), CausalNode.depth == 0)
                        .order_by(CausalInvestigation.updated_at.desc(), CausalInvestigation.key)).all() if keys else []


def candidates(session, to_key):
    target = _progress(session, to_key)
    parents = {root.key: (case, root) for case, root in _case_roots(session, target)
               if _root_matches(session, case, target, root)}
    if not parents:
        return []
    children = session.exec(select(CausalNode).join(CausalAgentNote, CausalAgentNote.node_key == CausalNode.key)
                            .where(CausalNode.case_key.in_([case.key for case, _ in parents.values()]),
                                   CausalNode.parent_key.in_(list(parents)), CausalNode.depth == 1,
                                   CausalAgentNote.case_key == CausalNode.case_key, CausalNode.time_status == 'earlier',
                                   CausalAgentNote.relation == 'possible_cause')
                            .order_by(CausalNode.score.desc(), CausalNode.key).limit(32)).all()
    found = {}
    for node in children:
        case, root = parents[node.parent_key]
        item = _candidate(session, case, root, node, target)
        if item:
            found.setdefault(item['from_key'], item)
            if len(found) >= 8:
                break
    return list(found.values())


def import_candidate(session, *, to_key, case_key, node_key):
    from .relations import propose

    lock_news(session, 'causal:' + case_key)
    for candidate in candidates(session, to_key):
        if candidate['case_key'] == case_key and candidate['node_key'] == node_key:
            return propose(session, from_key=candidate['from_key'], to_key=to_key, kind='causes',
                           mechanism=candidate['mechanism'], origin='causal_tree', origin_ref=f'{case_key}/{node_key}',
                           origin_url=candidate['source_url'], origin_quote=candidate['quote'])
    raise ValueError('该前因线索已变更，请刷新核对后重试')

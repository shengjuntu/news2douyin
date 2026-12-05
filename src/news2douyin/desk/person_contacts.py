"""Group a watched person's documented interactions by named counterpart."""
from collections import defaultdict
import re

from ..extraction.schema import entity_key
from ..selection.source_content import source_url
from . import intent, rules
from .focus_models import FocusDefinition
from .people_evidence import evidence_from_sources, identity
from .people_graph import MAX_JOINT_PEOPLE
from .people_view import _materials, _source_path

GROUP_LIMIT = 40
_INTERACTION_KINDS = ('meeting', 'signing')
_PARTICIPANT_ROLES = {'actor', 'participant'}


def _names(watch, session):
    """Follow core named people in the current scope, or the legacy watch terms."""
    definition = session.get(FocusDefinition, watch.key)
    spec = None
    if definition and definition.scope_version == watch.version:
        try:
            spec = intent.saved_spec(definition)
        except ValueError:
            pass
    roots = set()
    known = defaultdict(set)
    if spec:
        for entity in spec.entities:
            if entity.type != 'person':
                continue
            aliases = intent._aliases(entity)
            if entity.core:
                roots.update(map(entity_key, aliases))
            else:
                for name in aliases:
                    known[entity_key(name)].add(entity.name)
    else:
        for term in rules.terms(watch.scope):
            roots.update(map(entity_key, [term, *rules.ALIASES.get(term, [])]))
    # Do not resolve an alias shared by multiple configured names.
    names = {alias: next(iter(values)) for alias, values in known.items() if len(values) == 1}
    return roots, names


# A named officeholder in a complete meeting headline can support an
# otherwise untyped role. Neither a capitalized string alone nor a generic
# title licenses a new person candidate.
_OFFICE = r'(?:President|Prime Minister|Chancellor|Governor|Senator|King|Queen|Secretary)'
_WORD = r"[A-Z][a-zÀ-ž’'\\-]+"
_FULL_NAME = rf'{_WORD}(?: {_WORD}){{1,3}}'
_ROOT_NAME = rf'{_WORD}(?: {_WORD}){{0,3}}'
_MEETS = r'(?i:meets?|met|held talks with|holds talks with)'
_HOLDER = rf'(?P<holder>{_OFFICE} (?P<name>{_FULL_NAME}))'
_HEADLINE = re.compile(rf'(?P<root>{_ROOT_NAME}) {_MEETS} {_HOLDER}[.]?')
_REVERSE = re.compile(rf'{_HOLDER} {_MEETS} (?P<root>{_ROOT_NAME})[.]?')


def _named_officeholder(source, action, roots):
    if (action.get('field') != 'title' or action.get('kind') != 'meeting'
            or action.get('status') != 'reported' or not source_url(source.get('url'))
            or source.get('provider') == 'gdelt_web_ngrams'
            or source.get('reconstruction')):
        return None
    title = source.get('title')
    if not isinstance(title, str) or title != action.get('quote'):
        return None
    match = _HEADLINE.fullmatch(title) or _REVERSE.fullmatch(title)
    if match and entity_key(match['root']) in roots:
        return match['name'], match['holder'], match.start('name'), match.end('name')
    return None


def _with_known_people(sources, roots, known):
    """Use configured identities or explicit names in a pinned meeting title."""
    typed_sources = []
    for source in sources:
        actions = []
        for action in source['actions']:
            arguments = action.get('arguments')
            if not isinstance(arguments, list):
                actions.append(action)
                continue
            officeholder = _named_officeholder(source, action, roots)
            typed = []
            for arg in arguments:
                if isinstance(arg, dict) and arg.get('entity_type') in (None, '', 'unknown'):
                    text = arg.get('text')
                    if isinstance(text, str):
                        name = entity_key(text)
                        if name in roots or name in known:
                            arg = dict(arg, entity_type='person')
                        elif officeholder and text in officeholder[:2]:
                            name, _, start, end = officeholder
                            arg = dict(arg, entity_type='person', text=name, field='title',
                                       start=start, end=end, evidence=name)
                typed.append(arg)
            actions.append(dict(action, arguments=typed))
        typed_sources.append(dict(source, actions=actions))
    return typed_sources


def contact_groups(rows, names, *, evidence, known=None, progress=()):
    """Group displayed records where two people participate in one sourced action."""
    roots = {entity_key(name) for name in names}
    records = {row['key']: row for row in rows}
    representative = {variant['key']: row['key'] for row in progress for variant in row.get('variants', [])}
    positions = {key: index for index, key in enumerate(records)}
    people = {item['key']: item for item in evidence['entities'] if item['kind'] == 'Person'}
    links = defaultdict(dict)
    labels = {}
    known = known or {}
    for action in evidence['actions']:
        if action['status'] != 'reported' or action['kind'] not in _INTERACTION_KINDS:
            continue
        participants = {arg['entity_key'] for arg in action['arguments']
                        if arg['role'] in _PARTICIPANT_ROLES and arg['entity_key'] in people}
        if not 2 <= len(participants) <= MAX_JOINT_PEOPLE:
            continue
        central = {key for key in participants if roots.intersection(map(entity_key, people[key]['aliases']))}
        if not central:
            continue
        for counterpart in participants - central:
            person = people[counterpart]
            name = next((known[alias] for text in person['aliases'] if (alias := entity_key(text)) in known), person['name'])
            group_key = identity(name, 'person')['key']
            labels.setdefault(group_key, name)
            for event_key in action['event_keys']:
                record = records.get(event_key)
                if record is None:
                    continue
                distinct = representative.get(event_key, event_key)
                existing = links[group_key].get(distinct)
                # Only the grouping key follows the highlight representative.
                # The displayed record and evidence still identify the same source event.
                if existing is None or (existing['key'] != distinct and
                        (event_key == distinct or positions[event_key] < positions[existing['key']])):
                    links[group_key][distinct] = dict(record, quote=action['quote'][:600],
                                                      source_path=_source_path(action), action_kind=action['kind'])
    ranked = sorted(links, key=lambda key: (-len(links[key]), labels[key].casefold(), key))
    return [dict(key=key, title=labels[key], count=len(links[key]),
                 items=sorted(links[key].values(), key=lambda row: positions[row['key']])) for key in ranked]


def focus_contacts(session, watch, start, end, basis, rows, *, progress=()):
    """Verify current linked article revisions before assembling interactions."""
    roots, known = _names(watch, session)
    if not roots:
        return dict(groups=[], sampled_events=0, truncated=False, empty_reason='请先在过滤图设置核心人物。')
    if not rows:
        return dict(groups=[], sampled_events=0, truncated=False, empty_reason='这个时段没有符合条件的焦点记录。')
    sources, versions, stats = _materials(session, watch.key, start, end, basis=basis,
                                          event_keys=[row['key'] for row in rows])
    typed = _with_known_people(sources, roots, known)
    evidence = evidence_from_sources(typed, versions)
    groups = contact_groups(rows, roots, evidence=evidence, known=known, progress=progress)
    truncated = any((stats['events_truncated'], stats['source_caps'], stats['mentions_truncated'],
                     stats['oversized_sources'], stats['oversized_mentions'], evidence['limits']['truncated'], len(groups) > GROUP_LIMIT))
    message = '已检查的报道里暂无可核对的共同会谈、会晤或签署。'
    if not sources:
        message = '本次未取得已核定版本的报道，暂无可追溯的交往记录。'
    return dict(groups=groups[:GROUP_LIMIT], sampled_events=stats['sampled_events'], truncated=truncated,
                empty_reason='' if groups else message)

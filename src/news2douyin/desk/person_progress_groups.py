"""Within-day grouping for the person progress reading sample."""

from collections import defaultdict
import re
import unicodedata
from urllib.parse import quote

from ..digest.action_groups import ActionSeatIndex
from ..digest.headline_identity import progress_keys
from ..extraction.schema import entity_key
from ..translations.language import describe_language
from .intent import _canonical


_CURRENT_OFFICE = {
    '白宫新闻秘书': 'white house press secretary',
}
_PRIOR_OFFICE = {
    '美国常驻联合国代表': (
        '美国常驻联合国代表', '美国驻联合国大使', 'u.s. ambassador to un',
        'u.s. ambassador to the united nations', 'united states ambassador to the united nations',
    ),
}
_APPOINTEE_NAMES = {
    'michael waltz': ('迈克尔·华尔兹', '迈克尔·沃尔茨', '迈克尔华尔兹', '迈克尔沃尔茨'),
}
_QUALIFIED_SURNAMES = {
    # A prior office disambiguates these names within the matched headline.
    ('美国常驻联合国代表', '华尔兹'): 'michael waltz',
    ('美国常驻联合国代表', '沃尔茨'): 'michael waltz',
}
_NAME_EN = r'[a-z][a-z-]{1,30}(?: [a-z][a-z-]{1,30}){0,3}'
_NAME_ZH = r'[\u3400-\u9fff·・]{2,24}'
_WIRE_CREDIT = re.compile(r'\s*[-—–|]\s*(?:xinhua|新华社|新华网)$')


def _alternatives(values):
    return '|'.join(re.escape(value) for value in sorted(values, key=lambda value: (-len(value), value)))


_PRIOR_ALIASES = {alias: name for name, aliases in _PRIOR_OFFICE.items() for alias in aliases}
_APPOINTEE_ALIASES = {alias: name for name, aliases in _APPOINTEE_NAMES.items() for alias in aliases}
_ENGLISH_OFFICES = {english: office for office, english in _CURRENT_OFFICE.items()}
_ENGLISH_APPOINTMENT = re.compile(
    rf'(?:u\.?s\.? president )?(?P<actor>{_NAME_EN}) (?:says|said|announces|announced) '
    rf'(?P<name>{_NAME_EN})(?:, (?:the )?(?P<previous>{_alternatives(_PRIOR_ALIASES)}),)? '
    rf'will (?:become|serve as) (?:the )?(?P<office>{_alternatives(_ENGLISH_OFFICES)})'
)
_CHINESE_APPOINTMENT = re.compile(
    rf'(?:美国总统)?(?P<actor>{_NAME_ZH}?)宣布'
    rf'(?P<previous>{_alternatives(_PRIOR_ALIASES)})?(?P<name>{_NAME_ZH}?)'
    rf'(?:将)?(?:出任|担任)(?P<office>{_alternatives(_CURRENT_OFFICE)})'
)


def _appointment(title):
    """Comparable positive announcements with a named actor, appointee and office."""
    title = ' '.join(unicodedata.normalize('NFKC', title).casefold().split()).rstrip('.。')
    text = _WIRE_CREDIT.sub('', title)
    if match := _ENGLISH_APPOINTMENT.fullmatch(text):
        name = match['name']
        # In English only a full name qualifies as a cross-language anchor.
        if ' ' in name:
            return _canonical(match['actor']), entity_key(name), _ENGLISH_OFFICES[match['office']]
    if match := _CHINESE_APPOINTMENT.fullmatch(text):
        name = match['name'].replace('・', '·')
        person = _APPOINTEE_ALIASES.get(name) or _QUALIFIED_SURNAMES.get((
            _PRIOR_ALIASES.get(match['previous']), name))
        if person:
            return _canonical(match['actor'].replace('・', '·')), person, match['office']
    return None


def _identities(row):
    yield 'canonical_key', row.get('canonical_key') or row['key']
    if event_id := row.get('official_event_id'):
        yield 'official_event_id', event_id
    if row.get('reconstruction'):
        return
    title = row['title']
    # Use a per-record fallback so generic-role titles salted by URL do not
    # accidentally get the same identity when no source link was projected.
    url = row.get('source_url') or '/events/' + quote(row['key'], safe='')
    if headline := progress_keys(title, url)[1]:
        yield 'headline', headline
    if appointment := _appointment(title):
        yield 'appointment-announcement', appointment


def _can_share(group, row):
    for field in ('official_event_id', 'event_date'):
        value = row.get(field)
        if value and any(member.get(field) and member[field] != value for member in group):
            return False
    return True


def group_progress(rows):
    """Preserve ranked group order and link every grouped sample record.

    Each incoming record is compared with an original anchor. A headline
    admitted as an alternative never supplies a new identity for the group.
    """
    indexes = defaultdict(lambda: defaultdict(list))
    action_indexes = defaultdict(ActionSeatIndex)
    anchors = {}
    groups = []
    seen = set()
    for row in rows:
        day, key = row['day'], row['key']
        if (day, key) in seen:
            continue
        seen.add((day, key))
        identities = tuple(_identities(row))
        index = indexes[day]
        matches = {position for identity in identities for position in index.get(identity, ())}
        actions = action_indexes[day]
        action_card = {**row, 'official_coverage': {'event_id': row.get('official_event_id')},
                       'source_clock': {'event_day': row.get('event_date')}}
        if match := actions.find(action_card):
            matches.add(anchors[day, match[0]])
        eligible = [position for position in matches if _can_share(groups[position], row)]
        if len(eligible) == 1:
            groups[eligible[0]].append(row)
            continue
        position = len(groups)
        groups.append([row])
        anchors[day, key] = position
        for identity in identities:
            index[identity].append(position)
        actions.add(action_card)
    output = []
    for group in groups:
        # Keep the group in the position of its highest-ranked record while
        # linking directly to the record whose Chinese title is displayed.
        representative = next((row for row in group if describe_language(
            row['title'], row.get('language', ''))['code'].split('-')[0] == 'zh'), group[0])
        alternatives = [{field: member[field] for field in ('key', 'title')} for member in group
                        if member is not representative]
        output.append(dict(representative, variants=alternatives, record_count=len(group)))
    return output

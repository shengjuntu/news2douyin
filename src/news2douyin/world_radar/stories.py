"""Group bounded radar readings using explicit identifiers, preserving their evidence."""
import re
from datetime import date

from ..dedup.normalize import canonicalize_url

# Require a named legal identifier. Bare years and shared geographic labels
# are too ambiguous to use as storyline identifiers.
_EU_ACT = re.compile(r'\b(regulation|directive)\s*\(EU\)\s*(\d{4}/\d+)\b', re.I)


# Only unambiguous facility aliases are shared across languages. A facility
# has other activity too, so its name alone never constitutes a storyline.
_FACILITIES = {
    'suez_canal': r'\bSuez Canal\b|苏伊士运河',
    'panama_canal': r'\bPanama Canal\b|巴拿马运河',
    'rotterdam_port': r'\b(?:Port of Rotterdam|Rotterdam Port)\b|鹿特丹港',
    'kerch_bridge': r'\bKerch (?:Strait )?Bridge\b|刻赤(?:海峡)?大桥',
    'escondida_mine': r'\b(?:Mina Escondida|Escondida (?:copper )?mine)\b|埃斯孔迪达铜矿',
}
_REASONS = {
    'labor': r'罢工|\b(?:labou?r (?:strike|dispute)|workers?.{1,15}strike|dockworkers?.{1,15}strike|walkout)\b',
    'grounding': r'搁浅|\b(?:grounding|aground|grounded (?:ship|vessel))\b',
    'drought': r'干旱|\bdrought\b',
    'maintenance': r'检修|维护|\bmaintenance\b',
}
_FACILITIES = {key: re.compile(expr, re.I) for key, expr in _FACILITIES.items()}
_REASONS = {key: re.compile(expr, re.I) for key, expr in _REASONS.items()}
_OPERATION = re.compile(
    r'中断|关闭|停产|停运|停航|复产|重开|恢复|阻塞|限航|'
    r'\b(?:halt(?:s|ed)?|clos(?:e[sd]?|ure)|shuts? down|shutdown|reopen(?:s|ed|ing)?|'
    r'resum(?:e[sd]?|ption)|block(?:s|ed|age)?|disrupt(?:s|ed|ion)?|restrict(?:s|ed|ion)?)\b', re.I)
# Room for alternate reports about the same episode, without joining broad
# wrap-ups about different stories in different clauses of one headline.
_SEPARATE_CLAUSES = re.compile(r'[;；!?！？|…]|\b(?:meanwhile|whereas)\b|与此同时', re.I)
_STORM = re.compile(r'\b((?i:hurricane|typhoon)) ([A-Z][a-z]{2,}(?:-[A-Z][a-z]+)?)\b')
_NON_NAMES = {'center', 'centre', 'season', 'warning', 'watch', 'update', 'forecast', 'response',
              'relief', 'recovery', 'shelter', 'evacuation', 'risk', 'preparedness', 'damage', 'safety'}
_STORM_NEWS = re.compile(r'\b(?:landfall|evacuat\w*|approach\w*|weaken\w*|strengthen\w*|'
                         r'kill(?:s|ed)?|strike[sd]?|hit[s]?|damage\w*|flood\w*)\b', re.I)


def story_key(row):
    """Return one deterministic anchor; absent or competing anchors stay independent."""
    if row.get('event_key'):
        return ('event', row['event_key'])
    title = row['title']
    single = ('event', row['key'])
    if _SEPARATE_CLAUSES.search(title):
        return single
    acts = {(match[1].lower(), match[2]) for match in _EU_ACT.finditer(title)}
    if acts:
        return ('eu_act', *next(iter(acts))) if len(acts) == 1 else single
    if row.get('source_kind') != 'gdelt':
        return single
    try:
        occurred = date.fromisoformat(row.get('occurred_on') or '')
    except ValueError:
        return single
    # A retrospective can mention a namesake storm or a previous incident.
    years = set(re.findall(r'(?<!\d)(?:19|20)\d{2}(?!\d)', title))
    if years - {str(occurred.year)}:
        return single
    storms = {(m[1].lower(), m[2].lower()) for m in _STORM.finditer(title)}
    if storms:
        if len(storms) == 1 and _STORM_NEWS.search(title):
            system, name = next(iter(storms))
            if name not in _NON_NAMES:
                return ('storm', system, name, str(occurred.year))
        return single
    country = row.get('country')
    if not country or not _OPERATION.search(title):
        return single
    facilities = [key for key, pattern in _FACILITIES.items() if pattern.search(title)]
    reasons = [key for key, pattern in _REASONS.items() if pattern.search(title)]
    if len(facilities) == len(reasons) == 1:
        year, week, _ = occurred.isocalendar()
        return ('facility_episode', facilities[0], country.lower(), reasons[0], f'{year}-W{week:02d}')
    return single


def group_stories(rows):
    groups = {}
    for row in rows:
        key = story_key(row)
        groups.setdefault(key, []).append(row)
    result = []
    for key, members in groups.items():
        timeline = sorted(members, key=lambda r: (r['occurred_on'] or r['observed_at'][:10],
                                                  r['observed_at'], r['key']), reverse=True)
        reports = {canonicalize_url(s['url']) for row in members for s in row['sources']}
        result.append(dict(title=timeline[0]['title'], count=len(timeline), reports=len(reports),
                           keys=[row['key'] for row in timeline]))
    return result

"""Suggest selectable storylines from the titles of a focus's visible events."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import re
from unicodedata import normalize


@dataclass(frozen=True)
class Match:
    key: str
    title: str
    terms: tuple[str, ...]


def _patterns(*values):
    return tuple(re.compile(value, re.I) for value in values)


# Prefer specific storylines over broad categories. The title is a browsing
# label, while each member's original title preserves its stage and claims.
_ROLE_CHANGES = _patterns(
    r'任命|提名|履新|接替|担任|出任|辞职|免职|卸任|'
    r'\b(?:appoint\w*|nominat\w*|resign\w*|steps down|stepped down|replaces?|'
    r'takes? over as|will (?:become|serve as)|names? .{1,70} as)\b',
)
_ROLES = (
    ('white-house-press', '白宫新闻秘书人事', _patterns(r'白宫新闻(?:秘书|发言人)|\bWhite House press secretary\b')),
    ('secretary-of-state', '国务卿人事', _patterns(r'国务卿|\bsecretary of state\b')),
    ('treasury-secretary', '财政部长人事', _patterns(r'财政部长|\btreasury secretary\b|\bsecretary of the treasury\b')),
    ('defense-secretary', '国防部长人事', _patterns(r'国防部长|\b(?:defen[cs]e secretary|secretary of defense)\b')),
    ('trade-representative', '贸易代表人事', _patterns(r'贸易代表|\btrade representative\b')),
)
_AIRCREW = _patterns(r'飞行员|战机机组|\b(?:pilots?|aircrew)\b')
_DISASTER = _patterns(r'获救|营救|搜救|坠毁|弹射|失联|\b(?:rescu\w*|eject\w*|crash\w*|missing|lost|downed|shot down)\b')
_TRADE = _patterns(
    r'关税|贸易(?:协定|协议|谈判|休战)|\b(?:tariffs?|trade (?:deals?|agreements?|talks|truce)|customs dut(?:y|ies))\b',
)
_SANCTIONS = _patterns(r'制裁|\bsanction(?:s|ed|ing)?\b')
_DIPLOMACY = _patterns(
    r'停火|和平谈判|和谈|和平协议|外交谈判|\b(?:ceasefire\w*|peace (?:talks|negotiations?|deal\w*)|'
    r'diplomatic (?:talks|negotiations?))\b',
)
_MILITARY = _patterns(
    r'空袭|军事打击|军事行动|军事威胁|军事介入|导弹袭击|\b(?:air\s*strikes?|missile strikes?|'
    r'military (?:action|operation\w*|strike\w*|intervention)|Iran strikes?|strik(?:e[sd]?|ing) (?:on|against))\b',
)
_REGIONS = (
    ('iran', '伊朗', r'伊朗|\bIran(?:ian)?\b'),
    ('ukraine', '乌克兰', r'乌克兰|俄乌|\bUkrain(?:e|ian)\b'),
    ('russia', '俄罗斯', r'俄罗斯|俄乌|\bRussi(?:a|an)\b'),
    ('china', '中国', r'中国|对华|涉华|中美|\bChin(?:a|ese)\b'),
    ('eu', '欧盟', r'欧盟|\b(?:European Union|EU)\b'),
    ('israel', '以色列', r'以色列|\bIsrael(?:i)?\b'),
    ('gaza', '加沙', r'加沙|\bGaza\b'),
    ('canada', '加拿大', r'加拿大|\bCanad(?:a|ian)\b'),
    ('mexico', '墨西哥', r'墨西哥|\bMexic(?:o|an)\b'),
    ('india', '印度', r'印度(?!尼西亚)|\bIndi(?:a|an)\b'),
    ('japan', '日本', r'日本|\bJapan(?:ese)?\b'),
    ('taiwan', '台海', r'台湾|台海|\bTaiwan(?:ese)?\b'),
    ('north-korea', '朝鲜', r'朝鲜|\b(?:North Korea(?:n)?|DPRK)\b'),
    ('south-korea', '韩国', r'韩国|\bSouth Korea(?:n)?\b'),
    ('venezuela', '委内瑞拉', r'委内瑞拉|\bVenezuela(?:n)?\b'),
    ('greenland', '格陵兰', r'格陵兰|\bGreenland\b'),
)
_REGIONS = tuple((key, label, re.compile(expression, re.I)) for key, label, expression in _REGIONS)
_DOMESTIC = (
    ('immigration-judges', '移民法官人事与诉讼', _patterns(r'移民(?:法官|法院)|\bimmigration (?:judges?|courts?)\b')),
    ('deportation', '驱逐与遣返政策', _patterns(r'遣返|驱逐移民|\b(?:deport(?:ations?|ed|ing)|removal orders?)\b')),
    ('clemency', '赦免与减刑', _patterns(r'赦免|特赦|减刑|\b(?:pardons?|pardoned|clemency|commutations?)\b')),
    ('budget', '预算与政府拨款', _patterns(r'政府停摆|拨款法案|预算案|\b(?:government shutdown|'
                                               r'appropriations bill|budget bill|continuing resolution)\b')),
    ('midterm', '中期选举', _patterns(r'中期选举|\bmidterm(?: elections?)?\b')),
    ('state-of-union', '国情咨文', _patterns(r'国情咨文|\bState of the Union\b')),
)
_INSTRUMENTS = (
    ('eo', '行政令', re.compile(r'\bexecutive order\s+(?:(?:no\.?|#)\s*)?(\d{5})\b|第?(\d{5})号行政令', re.I)),
    ('eu-regulation', '欧盟规章', re.compile(r'\bregulation\s*\(EU\)\s*(\d{4}/\d{1,6})\b', re.I)),
    ('eu-directive', '欧盟指令', re.compile(r'\bdirective\s*\(EU\)\s*(\d{4}/\d{1,6})\b', re.I)),
    ('house-bill', '众议院法案 H.R.', re.compile(r'\bH\.\s*R\.\s*(?P<number>\d{1,5})\b', re.I)),
)
_ROUNDUP = re.compile(r'^(?:新闻摘要|新闻速览|要闻(?:速览|回顾)|(?:(?:your )?morning briefing|news roundup)\b)', re.I)
_REGION_NAMES = {('ukraine', 'russia'): '俄乌', ('israel', 'gaza'): '以色列与加沙'}
_QUOTED_NAMES = re.compile(r'"([^"\n]{5,80})"|“([^”\n]{5,80})”|《([^》\n]{4,80})》')
_NAMED_EN = re.compile(
    r'(?:[A-Z][A-Za-z-]+ |(?:of|for|and|the) ){2,8}(?:Act|Bill|Agreement|Accord|Treaty|Plan|Program|Initiative)$')
_NAMED_ZH = re.compile(r'[\u3400-\u9fff]{3,30}(?:法案|协议|协定|条例|条约|计划|方案|倡议)$')
_NAMED_ACTION = _patterns(
    r'签署|通过|批准|宣布|否决|撤回|上诉|实施|生效|叫停|资助|表决|启动|提议|'
    r'\b(?:sign\w*|approv\w*|pass(?:es|ed)?|ratif\w*|fund\w*|implement\w*|launch\w*|'
    r'reject\w*|repeal\w*|propos\w*|vot\w*|challeng\w*|take(?:s)? effect|took effect)\b',
)


def _hits(patterns, title):
    return tuple(match[0] for pattern in patterns if (match := pattern.search(title)))


def _distinguished_regions(title):
    return [(key, label, match[0]) for key, label, pattern in _REGIONS if (match := pattern.search(title))]


def _regional_story(key, label, terms, regions):
    if not regions:
        return Match(key, label, terms)
    ids, labels, cues = zip(*regions)
    place = _REGION_NAMES.get(ids, '与'.join(labels))
    return Match('-'.join((key, *ids)), f'{place} · {label}', (*terms, *cues))


def _story(raw_title):
    title = ' '.join(normalize('NFKC', raw_title).split())
    if not title or _ROUNDUP.search(title):
        return None

    # An incident and the later threat of military action are separate stories.
    if (crew := _hits(_AIRCREW, title)) and (incident := _hits(_DISASTER, title)):
        return _regional_story('aircrew', '飞行员遇险与搜救', (*crew, *incident), _distinguished_regions(title))
    if change := _hits(_ROLE_CHANGES, title):
        matched = [(key, label, cues) for key, label, patterns in _ROLES if (cues := _hits(patterns, title))]
        if len(matched) == 1:
            key, label, cues = matched[0]
            return Match(key, label, (*change, *cues))
    instruments = {(key, number): (name, cue[0]) for key, name, pattern in _INSTRUMENTS
                   for cue in pattern.finditer(title) for number in cue.groups() if number}
    if len(instruments) == 1:
        (key, number), (name, cue) = next(iter(instruments.items()))
        return Match(f'{key}-{number.replace("/", "-")}', f'{name} {number}', (cue,))

    regions = _distinguished_regions(title)
    # A roundup about several theaters is too broad for any single storyline.
    for key, label, patterns, needs_region in (
        ('trade', '关税与贸易谈判', _TRADE, False),
        ('sanctions', '制裁动态', _SANCTIONS, True),
        ('diplomacy', '停火与谈判', _DIPLOMACY, True),
        ('military', '军事行动与警告', _MILITARY, True),
    ):
        if len(regions) <= 2 and (regions or not needs_region) and (terms := _hits(patterns, title)):
            return _regional_story(key, label, terms, regions)
    for key, label, patterns in _DOMESTIC:
        if terms := _hits(patterns, title):
            return Match(key, label, terms)
    return None


def _named_story(raw_title):
    title = normalize('NFKC', raw_title)
    if _ROUNDUP.search(title) or not (actions := _hits(_NAMED_ACTION, title)):
        return None
    names = {name for cue in _QUOTED_NAMES.finditer(title) for name in cue.groups() if name
             and (_NAMED_EN.fullmatch(name) or _NAMED_ZH.fullmatch(name))}
    if len(names) != 1:
        return None
    name = next(iter(names))
    digest = sha256(name.casefold().encode()).hexdigest()[:24]
    return Match('named-' + digest, name, (name, *actions))


def story_groups(rows):
    """Return automatically discovered topics and the original rows that support them.

    Assign each event once. An isolated but distinctive development still
    appears as a selectable group. Unmatched events remain in the time view.
    """
    groups = defaultdict(list)
    seen = set()
    for row in rows:
        if row['key'] not in seen and (match := _story(row['title']) or _named_story(row['title'])):
            groups[match.key].append((row, match))
            seen.add(row['key'])
    result = []
    for key, members in groups.items():
        if key.startswith('named-') and len({row['title'] for row, _ in members}) < 2:
            continue
        members.sort(key=lambda pair: (pair[0]['day'], pair[0].get('seen', ''), pair[0]['key']), reverse=True)
        items = [row for row, _ in members]
        matched = {term.casefold(): term for _, match in reversed(members) for term in match.terms}
        result.append(dict(key='auto-' + key, title=members[0][1].title, items=items, total=len(items),
                           terms=sorted(matched.values(), key=str.casefold)[:8], basis='auto'))
    return sorted(result, key=lambda group: (-len({item['day'] for item in group['items']}), -group['total'], group['key']))

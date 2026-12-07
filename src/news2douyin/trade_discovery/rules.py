"""Evidence-based trade hypotheses. Outputs are questions for review."""
from dataclasses import dataclass
from functools import lru_cache
import re
from urllib.parse import urlsplit

from ..geoeconomics.registry import AGENCIES, country_terms
from .legacy import is_indirect, label_for


VERSION = 'trade_discovery@1'
LEGACY_VERSION = 'export_weekly_channels@1'
DIRECT = re.compile(
    r'关税|反倾销|反补贴|进出口禁令|出口管制|出口许可|进口许可|出口禁令|进口禁令|进口配额|限制.{0,24}(?:进口|出口)|'
    r'(?:禁止|暂停|不再).{0,24}(?:进口|出口)|\btariffs?\b|anti[- ]?dumping|countervailing|'
    r'\b(?:exports?|imports?) (?:controls?|licen[cs](?:es?|ing)|bans?|restrictions?|quotas?|duties)\b|'
    r'\b(?:restrict\w*|prohibit\w*|ban(?:s|ned|ning)?|halt\w*|suspend\w*)\b.{0,32}\b(?:export|import)\w*\b', re.I)
MEASURE_STATUS = re.compile(
    r'公告|公布|发布|明令|决议|决定|禁止|管制|禁令|配额|限制|生效|加征|征收|减免|解除|暂停|核准|许可|立案|'
    r'\b(?:announc\w*|adopt\w*|repeal\w*|enact\w*|impos\w*|rais\w*|apply|applied|introduc\w*|prohibit\w*|'
    r'ban\w*|restrict\w*|licen[cs]\w*|lower\w*|quota\w*|passe[sd]|approv\w*|suspend\w*|effective|investigat\w*|'
    r'formal notice|takes? effect|lift\w*|halt\w*)\b', re.I)
FOREIGN_SUPPLY = re.compile(
    r'(?:限制|停止|暂停|禁止|削减|收紧).{0,28}(?:出口|供应)|出口(?:禁令|管制|配额|许可证|限制)|'
    r'供应中断|暂停生产|停产|\b(?:restrict\w*|prohibit\w*|ban(?:s|ned|ning)?|halt\w*|stop\w*|suspend\w*)\b'
    r'.{0,32}\b(?:exports?|exporting|suppl(?:y|ies)|production)\b|'
    r'\bexport (?:bans?|restrictions?|quotas?|controls?)\b|\b(?:supply disruption|production halt)\b', re.I)
DECLINED = re.compile(
    r'谣言|辟谣|否认|并未|尚未|不会|未决定|不打算|传闻|未实施|并无|没有(?:限制|禁止|暂停|计划)|'
    r'不.{0,4}(?:限制|禁止|暂停)|\b(?:den(?:ied|ies|y)|rumou?r\w*|false|unconfirmed|unlikely)\b|'
    r'\b(?:no|not|never)\b.{0,35}\b(?:ban\w*|restriction\w*|restrict\w*|prohibit\w*|suspend\w*|tariff\w*)\b', re.I)
FOREIGN_REVERSAL = re.compile(r'解除|撤销|撤回|放宽|取消|废止|\b(?:lift\w*|repeal\w*|rescind\w*|ease[sd]?)\b', re.I)
ACTOR_GAP = re.compile(
    r'[\s,，:：的-]*(?:(?:政府|商务部|工业部|海关|当局|方面|政府宣布|食品部|颁布|决定|宣布|发布|公布|正式|已|将|拟|对|自|向|加征|实施|采购|'
    r'government|trade|commerce|ministry|authority|authorities|announc\w*|plan\w*|decid\w*|impos\w*|rais\w*|'
    r'introduc\w*|adopt\w*|apply|will|to|has|of|on|the|by|new|additional)[\s,，:：的-]*)*', re.I)
MARKET_PREFIX = re.compile(r'(?:向|对|输往|销往|出口到|出口至|\bto\b|\bfor\s+the\b|\bdestined for\b)[\s的：:]*$', re.I)
OBJECT_PREFIX = re.compile(r'(?:自|从|来自|针对|原产于|\bfrom\b|\bon\b|\bagainst\b|\binto\b)[\s的：:]*$', re.I)
MARKET_LINK = re.compile(r'[\s,，、]*(?:(?:and|or)|及|和|与|以及)?[\s,，、]*', re.I)
LEADING_SUBJECT = re.compile(r'\s*(?:the\s+)?(?:government of\s+|ministry of trade of\s+)?', re.I)
SUBJECT_NOTICE = re.compile(
    r'\s*(?:政府|海关|商务部|当局)?(?:公布|颁布|宣布|发布|决定)|'
    r'\s*(?:(?:government|ministry)\s+)?(?:announc\w*|decid\w*|adopt\w*)\b', re.I)
SENTENCES = re.compile(r'(?<=[。！？])|(?<=[.!?])\s+(?=[A-Z])|[\r\n]+')
MAX_QUOTE = 600
PIB_HOST = 'pib.gov.in'


@dataclass(frozen=True)
class Proposal:
    mechanism: str
    title: str
    reason: str
    quote: str
    markets: tuple[str, ...]
    gaps: tuple[str, ...]
    actor: str = ''
    product: str = ''


def _word(term):
    escaped = re.escape(term)
    if term.isascii():
        return r'(?<![A-Za-z])' + escaped + r'(?![A-Za-z])'
    return escaped


@lru_cache(maxsize=16)
def _country_pattern(extra):
    aliases = {}
    for key, terms in (*country_terms().items(), *extra):
        for term in terms:
            if term and len(term.strip()) >= 2:
                aliases.setdefault(term.casefold(), set()).add(key)
    aliases = {term: codes.pop() for term, codes in aliases.items() if len(codes) == 1}
    terms = sorted(aliases, key=lambda term: (-len(term), term))
    return re.compile('|'.join(_word(term) for term in terms), re.I), aliases


@lru_cache(maxsize=16)
def _product_pattern(products):
    terms = {alias.casefold() for _, aliases in products for alias in aliases}
    return re.compile('|'.join(_word(term) for term in sorted(terms, key=lambda term: (-len(term), term))),
                      re.I) if terms else None


def _product(quote, settings):
    pattern = _product_pattern(settings.products)
    match = pattern.search(quote) if pattern else None
    return match[0] if match else ''


def _quotes(evidence):
    body = evidence.body[:12000]
    sentences = SENTENCES.split(body)
    if len(body) < len(evidence.body):
        sentences.pop()
    candidates = (evidence.title, *sentences)
    return dict.fromkeys(quote for item in candidates if 8 <= len(quote := item.strip()) <= MAX_QUOTE)


def _agency_actor(quote, url):
    host = (urlsplit(url).hostname or '').lower()
    for agency in AGENCIES:
        if any(host == name or host.endswith('.'+name) for name in agency.hosts) and any(
                quote.casefold().startswith(alias.casefold()) for alias in agency.aliases):
            return agency.state
    if (host == PIB_HOST or host.endswith('.'+PIB_HOST)) and re.match(
            r'(?:the\s+)?(?:centre|central government|government of india)\b', quote, re.I):
        return 'in'
    return ''


def _actor(quote, start, matches, url):
    named_agency = _agency_actor(quote, url)
    if named_agency:
        return named_agency
    for match, code in reversed(matches):
        prefix = quote[max(0, match.start()-24):match.start()]
        gap = quote[match.end():start]
        if (match.end() <= start and len(gap) <= 48 and not MARKET_PREFIX.search(prefix)
                and not OBJECT_PREFIX.search(prefix) and (ACTOR_GAP.fullmatch(gap) or (
                    LEADING_SUBJECT.fullmatch(quote[:match.start()]) and SUBJECT_NOTICE.match(gap)))):
            return code
    return ''


def _market_mentions(quote, matches):
    mentioned = set()
    last = None
    for match, code in matches:
        prefix = quote[max(0, match.start()-24):match.start()]
        if MARKET_PREFIX.search(prefix) or (last and MARKET_LINK.fullmatch(quote[last:match.start()])):
            mentioned.add(code)
            last = match.end()
        else:
            last = None
    return mentioned


def _direct(quote, matches, settings, url):
    action = DIRECT.search(quote)
    if not action or not MEASURE_STATUS.search(quote):
        return None
    countries = {code for _, code in matches}
    actor = _actor(quote, action.start(), matches, url)
    china_shorthand = settings.origin == 'cn' and re.search(r'对华|自华|输华', quote)
    if settings.origin not in countries and actor != settings.origin and not china_shorthand:
        return None
    counterparts = (countries | ({actor} if actor else set())) - {settings.origin}
    markets = tuple(sorted(counterparts.intersection(settings.markets)))
    if counterparts and not markets:
        return None
    product = _product(quote, settings)
    gaps = ['核对政策适用范围、豁免、公告与实际生效日期。']
    if not markets:
        gaps.append('确定受影响的目的市场或政策适用地区。')
    if not product:
        gaps.append('从公告或附件核对适用商品及税目版本。')
    gaps.append('确认口径后再对照可取得的贸易观测。')
    return Proposal('direct_trade_policy', '直接贸易政策影响假设', '同一原文段落出现贸易措施及研究主体。',
                    quote, markets, tuple(gaps), actor, product)


def _third_country(quote, matches, settings, url):
    action = FOREIGN_SUPPLY.search(quote)
    if not action or FOREIGN_REVERSAL.search(quote):
        return None
    actor = _actor(quote, action.start(), matches, url)
    if not actor or actor == settings.origin:
        return None
    named = _market_mentions(quote, matches) - {actor, settings.origin}
    markets = tuple(sorted(named.intersection(settings.markets)))
    if named and not markets:
        return None
    product = _product(quote, settings)
    gaps = ['核对限制的是竞争国实际可供出口的商品和数量。',
            '核对研究主体是否具备可替代产品、产能和供货条件。']
    if not markets:
        gaps.append('核实竞争国和研究主体共同服务的目的市场。')
    else:
        gaps.append('核实所列市场是否为共同市场，并取得同口径进口数据。')
    if not product:
        gaps.append('核实该措施涵盖的商品和匹配税目。')
    return Proposal('third_country_substitution', '第三国供给替代假设',
                    '原文显示其他国家的出口或供应受到限制，可检查是否存在替代机会。',
                    quote, markets, tuple(gaps), actor, product)


MODELS = {'direct_trade_policy': _direct, 'third_country_substitution': _third_country}


def evaluate(evidence, settings):
    if settings.providers and evidence.provider.casefold() not in settings.providers:
        return ()
    pattern, aliases = _country_pattern(settings.aliases)
    chosen = {}
    for quote in _quotes(evidence):
        if DECLINED.search(quote) or quote.endswith(('?', '？')):
            continue
        if not (DIRECT.search(quote) or FOREIGN_SUPPLY.search(quote)):
            continue
        countries = [(match, aliases[match[0].casefold()]) for match in pattern.finditer(quote)]
        for key in settings.models:
            proposal = MODELS[key](quote, countries, settings, evidence.url)
            if not proposal:
                continue
            previous = chosen.get(key)
            if previous is None or (bool(proposal.markets), bool(proposal.product), bool(proposal.actor)) > (
                    bool(previous.markets), bool(previous.product), bool(previous.actor)):
                chosen[key] = proposal
    return tuple(chosen[key] for key in settings.models if key in chosen)


def evaluate_legacy(evidence, settings):
    if settings.providers and evidence.provider.casefold() not in settings.providers:
        return None
    title = evidence.title.strip()
    channel = label_for(title)
    if not channel:
        if evidence.kind != 'policy_action':
            return None
        channel = '国家关系政策变动'
    topic = '旧周报第三国线索' if is_indirect(title, evidence.body) else '旧周报涉华线索'
    return Proposal('legacy_weekly', topic, f'旧周报筛选口径命中：{channel}。', title[:MAX_QUOTE], (),
                    ('按旧周报口径核实适用的商品、市场和出处。',))

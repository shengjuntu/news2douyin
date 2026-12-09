"""Deterministic admission and ranking for the two editorial views."""

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from heapq import nlargest

from ..dedup.normalize import canonicalize_url

LIMIT = 30
VIEWS = {'trade': '国际经贸', 'domestic': '国内财经'}
SOURCES = {
    'mofcom': '商务部贸易救济调查局',
    'cls': '财联社 · NewsNow',
    'wallstreetcn': '华尔街见闻 · NewsNow',
    'gdelt': 'GDELT Events',
    'gkg': 'GDELT GKG',
    'mofcom_policy': '商务部公告',
    'gacc': '海关总署',
    'newsnow': 'NewsNow',
    'worldnewsapi': 'World News API',
    'subscription': '订阅来源',
    'unctad': '联合国贸发会议（UNCTAD）',
    'worldbank': '世界银行',
}


def pattern(expression):
    return re.compile(expression, re.IGNORECASE)


TRADE_POLICY = pattern(r'反倾销|反补贴|贸易救济|保障措施|关税|出口管制|进口禁令|出口禁令|自贸协定|贸易谈判|贸易协定|'
                       r'\btariffs?\b|anti[- ]dumping|countervailing|export controls?|(?:import|export) (?:ban|restriction)|'
                       r'\btrade (?:deal|agreement|talks|dispute)|\bcustoms dut(?:y|ies)\b')
TRADE_DATA = pattern(r'进出口|出口额|进口额|贸易顺差|贸易逆差|贸易数据|外贸数据|\btrade (?:deficit|surplus|data|balance)|'
                     r'\b(?:exports|imports) (?:rose|fell|drop|rise|slump|surge)\b')
SUPPLY = pattern(r'减产|增产|停产|复产|供应中断|运输中断|港口罢工|停航|航运受阻|航线中断|库存(?:上升|下降|减少|增加)|'
                 r'\b(?:port|terminal|pipeline|refinery|mine) (?:closure|shutdown|strike)|'
                 r'\b(?:supply|shipping) disruptions?\b|\b(?:output|production) (?:cuts?|halt|restart)\b')
COMMODITY = pattern(r'原油|石油|天然气|铁矿|煤炭|粮食|小麦|玉米|大豆|食糖|稀土|铜|铝|锂|钢材|航运|'
                    r'\b(?:crude oil|oil|gas|lng|coal|wheat|corn|soybeans?|copper|alumini?um|lithium|'
                    r'rare earths?|grain|shipping|freight|opec)\b')
CHINA = pattern(r'中国|国内|内地|商务部|发改委|财政部|工信部|人民银行|人行|证监会|国务院|国常会|海关总署|国家统计局|'
                r'沪深|A股|上海|深圳|人民币|\b(?:PBOC|CSRC|China|Chinese|Beijing|Shanghai|Shenzhen)\b')
DOMESTIC_POLICY = pattern(r'降准|存款准备金|降息|加息|利率决议|房地产政策|购房政策|专项债|特别国债|'
                          r'信贷政策|行业监管|征求意见|财政刺激|监管新规|印发|发布.{0,8}(?:政策|办法|条例|通知)|'
                          r'\b(?:rate cut|rate hike|reserve requirement|fiscal stimulus|property stimulus)\b')
DOMESTIC_DATA = pattern(r'\b(?:GDP|CPI|PPI|PMI)\b|社会消费品零售|工业增加值|社会融资|固定资产投资|'
                        r'经济增速|官方制造业|商品房销售|就业数据|信贷数据|\b(?:industrial output|retail sales)\b')
COMPANY = pattern(r'业绩预告|财报|净利润|重组|并购|回购计划|停产|复产|扩产|投产|出口订单|'
                  r'\b(?:merger|acquisition|earnings report|profit warning|capacity expansion)\b')
SECTOR = pattern(r'产业链|行业|产能|供应链|汽车|半导体|光伏|电池|房地产|钢铁|能化|银行|大豆|原油|'
                 r'\b(?:supply chain|auto industry|steel industry|semiconductor industry|banking sector)\b')
MARKET_TICK = pattern(r'涨停|跌停|主力资金|盘中异动|两市成交|盘前必读|\bshares? (?:jump|rise|fall)\b')
COMPANY_CUE = pattern(r'公司|集团|股份|证券代码|\d{6}\.(?:SZ|SH)|\b(?:Ltd|Corp|Inc)\b')
TRADE_ANNOUNCEMENT = pattern(r'商务部公告\s*(\d{4})\s*年\s*第\s*(\d+)\s*号')


@dataclass(frozen=True)
class Match:
    score: int
    category: str


def classify(title, excerpt='', *, provider='', country=''):
    # A headline must establish at least one signal. An excerpt can supply
    # commodity, geography or sector context.
    title = unicodedata.normalize('NFKC', title)
    context = title + ' ' + unicodedata.normalize('NFKC', excerpt[:400])
    china = country.casefold() in {'cn', 'chn', 'china'} or bool(CHINA.search(context))
    commodity = COMMODITY.search(context)
    matches = {}
    if provider == 'mofcom':
        matches['trade'] = Match(110, '贸易救济')
    elif TRADE_POLICY.search(title):
        matches['trade'] = Match(90, '贸易政策')
    elif TRADE_DATA.search(title):
        matches['trade'] = Match(78, '贸易数据')
    elif SUPPLY.search(title) and commodity:
        matches['trade'] = Match(83, '商品与供应链')
    if china and DOMESTIC_POLICY.search(title) and (provider != 'mofcom' or DOMESTIC_DATA.search(title)):
        matches['domestic'] = Match(90, '宏观与政策')
    elif china and DOMESTIC_DATA.search(title):
        matches['domestic'] = Match(86, '经济数据')
    elif china and 'trade' in matches and (SECTOR.search(context) or commodity):
        matches['domestic'] = Match(77, '产业与外贸')
    elif (china or provider in {'cls', 'wallstreetcn'} and COMPANY_CUE.search(title)) and COMPANY.search(title):
        matches['domestic'] = Match(72, '产业与公司')
    if MARKET_TICK.search(title) and not (DOMESTIC_POLICY.search(title) or DOMESTIC_DATA.search(title)
                                         or COMPANY.search(title)):
        matches.pop('domestic', None)
    return matches


def _identities(item):
    heading = unicodedata.normalize('NFKC', item['title']).casefold()
    yield 'url', canonicalize_url(item['url']) or item['url']
    title = ' '.join(re.findall(r'[^\W_]+', heading))
    if len(title) >= 12:
        yield 'title', title
    # General media headlines may cite several measures. Merge by official
    # notice number only when the record itself comes from the notice index.
    if item['provider'] == 'mofcom' and (notice := TRADE_ANNOUNCEMENT.search(heading)):
        yield 'notice', notice.groups()


class Shortlist:
    """Bound memory independently per source and view before event deduplication."""

    def __init__(self):
        self.pools = defaultdict(dict)

    def add(self, item, matches):
        url = canonicalize_url(item['url']) or item['url']
        for view, match in matches.items():
            pool = self.pools[view, item['provider']]
            rank = (match.score, item['observed_at'], item['key'])
            previous = pool.get(url)
            if previous is None or rank > previous[0]:
                pool[url] = (rank, item, matches)
            if len(pool) >= LIMIT * 10:
                keep = nlargest(LIMIT * 5, pool, key=lambda key: pool[key][0])
                self.pools[view, item['provider']] = {key: pool[key] for key in keep}

    def finish(self):
        items = {}
        groups, aliases = {}, {}
        for pool in self.pools.values():
            for _, item, matches in nlargest(LIMIT * 5, pool.values(), key=lambda entry: entry[0]):
                items[item['key']] = item, matches
        for key in sorted(items):
            item, _ = items[key]
            identities = tuple(_identities(item))
            related = {aliases[identity] for identity in identities if identity in aliases}
            group = min(related, default=key)
            keys, merged_ids = groups.setdefault(group, (set(), set()))
            for other in sorted(related - {group}):
                other_keys, other_ids = groups.pop(other)
                keys.update(other_keys)
                merged_ids.update(other_ids)
            keys.add(key)
            merged_ids.update(identities)
            for identity in merged_ids:
                aliases[identity] = group

        cards = {}
        order = {view: [] for view in VIEWS}
        for keys, _ in groups.values():
            ordered = sorted(keys, key=lambda k: (
                items[k][0]['provider'] == 'mofcom',
                max(match.score for match in items[k][1].values()),
                items[k][0]['observed_at'], k), reverse=True)
            item = items[ordered[0]][0]
            best = {}
            for key in ordered:
                for view, match in items[key][1].items():
                    if view not in best or match.score > best[view].score:
                        best[view] = match
            for view, match in best.items():
                order[view].append((match.score, item['observed_at'], item['key']))
            cards[item['key']] = dict(item, labels={view: match.category for view, match in best.items()},
                                      sources=[items[k][0] for k in ordered[:5]])
        order = {view: [key for _, _, key in sorted(values, reverse=True)[:LIMIT]]
                 for view, values in order.items()}
        selected = {key for values in order.values() for key in values}
        return {key: cards[key] for key in sorted(selected)}, order

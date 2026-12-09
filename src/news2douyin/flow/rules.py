"""Coarse subscription index followed by exact rule checks on the short candidate list."""
from collections import defaultdict
import re



_SLUG = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}\Z')
DIMENSIONS = {'subjects': 'subject_id', 'sources': 'source', 'kinds': 'kind', 'publishers': 'publisher'}
DEFAULT_TRADE_KINDS = ('policy_notice', 'policy_attachment', 'article', 'newsnow_item', 'gdelt_article', 'trade_observation')

_TRANSPORT = re.compile(
    r'(?:港口|码头|航道|通关).{0,24}(?:封锁|关闭|暂停|停运|罢工|中断)|'
    r'(?:关闭|封锁|暂停).{0,20}(?:港口|码头|航道|通关)|'
    r'\b(?:ports?|shipping lanes?|canals?|border crossings?)\b.{0,32}\b(?:clos(?:es?|ed|ure)|block(?:ed|ade)|strike|disrupt\w*|shut(?:down)?)\b|'
    r'\b(?:closure|blockade|shutdown) of (?:the )?(?:port|canal|shipping lane)\b', re.I)
_POLICY_NOUNS = re.compile(
    r'出口限制|进口限制|关税配额|(?:撤销|实施|加征|降低).{0,15}关税|'
    r'\b(?:anti[- ]?dumping|countervailing) dut(?:y|ies)\b|'
    r'\b(?:import|export) (?:duties|quotas?|ban|restriction|controls?|licen[cs]ing)\b', re.I)


def _trade_signal(item, excerpt):
    from ..trade_discovery.rules import DECLINED, DIRECT, FOREIGN_SUPPLY, MEASURE_STATUS
    # Evaluate each passage on its own: a loose policy term elsewhere in the
    # excerpt should not turn an unrelated headline into an action.
    for passage in (item['title'], *re.split(r'[。！？!?\n]|(?<=\.)\s+', excerpt)):
        passage = passage[:1000]
        if not passage or DECLINED.search(passage):
            continue
        if _TRANSPORT.search(passage):
            return '港口或物流中断'
        if _POLICY_NOUNS.search(passage) or FOREIGN_SUPPLY.search(passage):
            return '具体贸易措施或供给变化'
        if DIRECT.search(passage) and (item['kind'] in ('policy_notice', 'policy_attachment') or
                                       MEASURE_STATUS.search(passage)):
            return '具体贸易政策措施'
    return ''


def slug(value, label):
    if not isinstance(value, str) or not _SLUG.fullmatch(value):
        raise ValueError(f'{label}须为长度不超过 128 的字母、数字或 ._:- 标识')
    return value


def checked_list(items, key):
    if isinstance(items, (str, bytes)) or not isinstance(items, (tuple, list, set)) or len(items) > 100:
        raise ValueError(f'{key} 须为最多 100 项的列表')
    result = []
    for item in items:
        if not isinstance(item, str) or not 1 <= len(item.strip()) <= (1024 if key == 'subjects' else 150):
            raise ValueError(f'{key} 中含无效值')
        item = item.strip()
        if key in ('sources', 'kinds'):
            slug(item, key)
        if item not in result:
            result.append(item)
    return result


def definition(*, kinds=(), sources=(), publishers=(), subjects=(), terms=(), include_history=False, trade_only=False,
               python_filter=None):
    if not isinstance(include_history, bool) or not isinstance(trade_only, bool):
        raise ValueError('历史回放和涉贸筛选须为布尔值')
    rule = dict(kinds=checked_list(kinds, 'kinds'), sources=checked_list(sources, 'sources'),
                publishers=checked_list(publishers, 'publishers'), subjects=checked_list(subjects, 'subjects'),
                terms=checked_list(terms, 'terms'), include_history=include_history, trade_only=trade_only)
    if python_filter is not None:
        from .strategies import normalize_ref
        rule['python_filter'] = normalize_ref(python_filter)
    if not rule.get('python_filter') and not any(rule[key] for key in (*DIMENSIONS, 'terms', 'trade_only')):
        raise ValueError('请选择至少一项订阅条件')
    return rule


def match_fields(rule, item, *, following=False):
    """Return the field-gate reason, ahead of optional Python evaluation."""
    if item['mode'] == 'history' and not rule['include_history']:
        return ''
    reasons = []
    for name, field in DIMENSIONS.items():
        if rule[name]:
            value = item[field]
            if value not in rule[name]:
                return ''
            reasons.append(value)
    excerpt = str(item['attributes'].get('excerpt', ''))[:4000]
    if rule['terms']:
        text = f"{item['title']} {excerpt}".casefold()
        hits = [term for term in rule['terms'] if term.casefold() in text]
        if not hits:
            return ''
        reasons.append('关键词 ' + '、'.join(hits[:3]))
    if rule['trade_only']:
        registered_trade_data = (item['kind'] == 'trade_observation' and item['source'] == 'tradeview'
                                 and bool(item['attributes'].get('matter_id')))
        signal = '已跟踪的贸易统计' if registered_trade_data else _trade_signal(item, excerpt)
        if not signal and following:
            signal = '已跟踪公告的新版本或附件'
        if not signal:
            return ''
        reasons.append(signal)
    return ' · '.join(reasons) or ('Python 过滤' if rule.get('python_filter') else '')


def match(rule, item, *, following=False):
    """Compatibility for callers applying a standalone v1 field rule."""
    if rule.get('python_filter'):
        raise ValueError('含 Python 的订阅请通过订阅路由或试跑接口评估')
    return match_fields(rule, item, following=following)


class RuleIndex:
    def __init__(self, subscriptions):
        self.by_field = defaultdict(lambda: defaultdict(list))
        self.generic = []
        self.trade_rule = None
        for rule in subscriptions:
            if not rule['enabled']:
                continue
            if rule['key'] == 'external_trade' and rule['target'] == 'external_trade':
                self.trade_rule = rule
            # One selective positive dimension is sufficient to shortlist a rule;
            # match() then checks all its fields and content.
            field = next((name for name in DIMENSIONS if rule[name]), None)
            if field:
                for value in rule[field]:
                    self.by_field[DIMENSIONS[field]][value].append(rule)
            else:
                self.generic.append(rule)

    def coarse_matches(self, item, followed):
        candidates = list(self.generic)
        for field, mapping in self.by_field.items():
            candidates.extend(mapping.get(item[field], ()))
        for rule in candidates:
            following = (rule['key'] == 'external_trade' and rule['target'] == 'external_trade'
                         and item['kind'] in ('policy_notice', 'policy_attachment')
                         and (item['source'], item['subject_id']) in followed)
            reason = match_fields(rule, item, following=following)
            if reason:
                yield rule, reason

    def matches(self, item, followed):
        """Compatibility path for indexes containing the original field rules."""
        for rule, reason in self.coarse_matches(item, followed):
            if rule.get('python_filter'):
                raise ValueError('含 Python 的订阅请通过订阅路由或试跑接口评估')
            yield rule, reason

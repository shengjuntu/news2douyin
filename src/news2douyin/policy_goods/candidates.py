"""Preserve printed tariff references and leave technical descriptions unmapped."""
from dataclasses import dataclass
import re


RELATION_TYPES = {
    'covered_good': '明确列示税号',
    'technical_scope': '技术条件',
    'use': '用途',
    'function': '功能',
    'demand': '需求',
    'input': '上游投入',
    'substitute': '替代关系',
}
MAX_CANDIDATES = 300
MAX_BODY = 350_000
MAX_EXCERPT = 720
MAX_TABLE_SPAN = 10_000

_HS_LABEL = (
    r'海关税则(?:号列|号|编码)|税则(?:号列|号|编码)|海关商品(?:编号|编码)|'
    r'HS\s*(?:税号|号列|编号|编码|代码|[Cc]odes?)|商品(?:编号|编码)'
)
_CODE = r'(?:[0-9]{2,4}(?:[.．][0-9]{2}){1,4}|[0-9]{2,10})(?![0-9.．年月日])'
_LABEL = re.compile(_HS_LABEL, re.IGNORECASE)
_AFTER = re.compile(
    rf'(?:{_HS_LABEL})\s*(?:[:：为是包括]|[：:]?\s*(?:目录|清单|如下))?\s*'
    rf'(?:[（(]|[Ee][Xx]\s*)?(?P<code>{_CODE})',
    re.IGNORECASE,
)
_CODE_LIST = re.compile(rf'\s*(?:[、，,；;]|和|及|或)\s*(?:[Ee][Xx]\s*)?(?P<code>{_CODE})')
_TABLE_PREFIX = re.compile(rf'^\s*(?:[0-9]{{1,3}}[\t |]+)?(?P<code>{_CODE})(?=\s|[^0-9A-Za-z]|$)')
_TABLE_SEPARATOR = re.compile(r'\t|\s{2,}|[|｜]')
_TABLE_NAME = re.compile(r'货物名称|商品名称|品名|货名|物项名称|产品名称|description', re.I)
_TABLE_COLUMN = re.compile(r'单位|序号|货物种类|商品类别|数量|unit|no\.', re.I)
_TABLE_STOP = re.compile(r'^\s*(?:[0-9]{1,2}[.．、]\s*)?(?:备注|附注|说明|注[：:]|本公告)')
_GOODS_NAME = re.compile(r'[A-Za-z\u3400-\u9fff]')
_PAGE_MARKER = re.compile(r'第\s+([1-9][0-9]{0,2})\s+页\Z')
_TECHNICAL = (
    ('substitute', re.compile(r'替代品|可替代|可以替代|substitutes? for', re.I)),
    ('input', re.compile(r'原材料|原料|作为.{1,30}投入|投入品|中间品|input materials?', re.I)),
    ('use', re.compile(r'主要用于|适用于|可用于|用作|应用于|用于|used (?:for|in)', re.I)),
    ('function', re.compile(r'主要功能|具备.{1,28}功能|具备.{1,28}能力|designed to', re.I)),
    ('demand', re.compile(r'进口需求|采购需求|市场需求|需求增长|demand for', re.I)),
    ('technical_scope', re.compile(
        r'技术条件|技术指标|技术参数|技术规格|技术要求|标签要求|纯度|含量(?:不|超|低|高|为)|'
        r'不低于|不高于|达到.{0,16}兆|technical (?:conditions|specifications)|purity',
        re.I,
    )),
)
_SENTENCE = re.compile(r'[^。！？!?\n\r\f]+(?:[。！？!?]|$)?')


@dataclass(frozen=True)
class Proposal:
    relation_type: str
    excerpt: str
    start: int
    end: int
    concept: str = ''
    code: str = ''
    basis: str = 'official_text'
    context_excerpt: str = ''
    context_start: int = 0
    context_end: int = 0
    source_page: int | None = None


def _proposal(body, start, end, *, relation_type, code='', basis='official_text', context=None, page=None):
    raw = body[start:end]
    start += len(raw) - len(raw.lstrip())
    excerpt = raw.strip()
    heading, heading_start, heading_end = context or ('', 0, 0)
    return Proposal(relation_type, excerpt, start, start + len(excerpt),
                    excerpt[:240] if not code else '', code, basis,
                    heading, heading_start, heading_end, page)


def _line_span(body, index, tail):
    start = body.rfind('\n', 0, index) + 1
    end = body.find('\n', tail)
    end = len(body) if end < 0 else end
    # Use a bounded verbatim window around the label instead of reconstructing text.
    start = max(start, index - 130)
    end = min(end, start + MAX_EXCERPT)
    return start, end


def _normal_code(raw):
    code = raw.replace('.', '').replace('．', '')
    if len(code) not in (2, 4, 6, 8, 10):
        return ''
    # A list index, decimal value, or Gregorian year is not sufficient as a tariff reference.
    if len(code) <= 4 and len(raw) != len(code):
        return ''
    if len(code) == 4 and '1900' <= code <= '2199':
        return ''
    return code


def _inline_codes(body):
    for match in _AFTER.finditer(body):
        code = _normal_code(match['code'])
        if not code:
            continue
        found = [code]
        tail = match.end()
        while len(found) < MAX_CANDIDATES:
            more = _CODE_LIST.match(body, tail)
            if more is None:
                break
            code = _normal_code(more['code'])
            if not code or more.end() - match.start() > MAX_EXCERPT // 2:
                break
            found.append(code)
            tail = more.end()
        start, end = _line_span(body, match.start(), tail)
        for code in found:
            yield _proposal(body, start, end, relation_type='covered_good', code=code,
                            basis='explicit_tariff_label')


def _table_codes(body):
    """Require a tariff column, a name column and either a delimiter or a third table column."""
    heading, page, pos = None, None, 0
    lines = body.splitlines(keepends=True)
    for index, line in enumerate(lines):
        start = pos
        pos += len(line)
        label = line.strip()
        marker = _PAGE_MARKER.fullmatch(label)
        if marker:
            page, heading = int(marker[1]), None
            continue
        if (_LABEL.search(label) and _TABLE_NAME.search(label)
                and (_TABLE_COLUMN.search(label) or _TABLE_SEPARATOR.search(label))):
            offset = start + len(line) - len(line.lstrip())
            heading = label, offset, offset + len(label)
            continue
        if '\f' in line:
            page, heading = None, None
            continue
        if heading is None or not label:
            continue
        if start - heading[1] > MAX_TABLE_SPAN or _TABLE_STOP.match(label):
            heading = None
            continue
        row = _TABLE_PREFIX.search(label)
        if row:
            code = _normal_code(row['code'])
            if len(code) not in (6, 8, 10):
                continue
            end = pos
            name = label[row.end():].strip(' |｜:：')
            if not name and index + 1 < len(lines):
                continuation = lines[index + 1]
                if not ('\f' in continuation or _TABLE_PREFIX.search(continuation)
                        or _TABLE_STOP.match(continuation) or _LABEL.search(continuation)):
                    name = continuation
                    end += len(continuation)
            if _GOODS_NAME.search(name):
                yield _proposal(body, start, min(end, start + MAX_EXCERPT),
                                relation_type='covered_good', code=code,
                                basis='explicit_tariff_table', context=heading, page=page)


def proposals(body: str, *, code=''):
    """Find a bounded set of distinct proposals; reviewers decide policy scope."""
    body = body[:MAX_BODY]
    found = []
    code_keys = set()
    for candidates in (_inline_codes(body), _table_codes(body)):
        for candidate in candidates:
            if code:
                if candidate.code == code:
                    return [candidate]
                continue
            if candidate.code in code_keys:
                continue
            code_keys.add(candidate.code)
            found.append(candidate)
            if len(found) >= MAX_CANDIDATES:
                return found
    if code:
        return []
    for match in _SENTENCE.finditer(body):
        for relation_type, matcher in _TECHNICAL:
            cue = matcher.search(match[0])
            if cue:
                start = max(match.start(), match.start() + cue.start() - 120)
                end = min(match.end(), start + MAX_EXCERPT)
                found.append(_proposal(body, start, end, relation_type=relation_type))
                break
        if len(found) >= MAX_CANDIDATES:
            break
    return found

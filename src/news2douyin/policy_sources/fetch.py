"""Bounded capture of official index, announcement and attachment bytes."""
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from io import BytesIO
import json
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit, urlunsplit
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree

from ..research.sources import safe_fetch
from . import official
from .registry import MIRROR_DETAIL, MIRROR_HOST, MIRROR_LIST, mirror_query


MAX_TEXT = 120_000
TRUNCATED_TEXT = '可提取正文超出展示上限，完整附件已保存'
INDEX_LIMIT = 18
ATTACHMENT_LIMIT = 8
_DATE = r'(20[0-9]{2})\s*[-年/]\s*(\d{1,2})\s*[-月/]\s*(\d{1,2})日?'
_BLOCKS = {'div','article','section','p','br','li','h1','h2','h3','h4','tr'}
_SKIP = {'script','style','noscript','nav','footer','header','svg','iframe'}
_VOID = {'meta','input','link','br','img','hr','area','base','col','embed','source','track','wbr','param'}
_CONTENT_CLASSES = {'art-con','trs_editor','trs-edit','article-content','view-con','content-article','article-body'}
_CONTENT_IDS = {'zoom','ucapcontent','articlecontent','artibody'}


@dataclass(frozen=True)
class Entry:
    url: str
    title: str = ''


@dataclass(frozen=True)
class Capture:
    url: str
    title: str
    body: str
    mime: str
    data: bytes
    published_at: str = ''
    issued_on: str = ''
    effective_on: str = ''
    notice_number: str = ''
    origin: str = 'official'
    attachments: tuple[Entry, ...] = ()
    extraction_error: str = ''


def attachment_text_quality(body, warning):
    """Rank results for the same bytes: unreadable, usable excerpt, full text."""
    if not body or not body.strip() or warning and warning != TRUNCATED_TEXT:
        return 0
    return 1 if warning else 2


def compact(value):
    return ' '.join(value.split())


def day(value):
    match = re.search(_DATE, value) if isinstance(value, str) else None
    if match:
        try:
            return date(*(int(part) for part in match.groups())).isoformat()
        except ValueError:
            pass
    return ''


def notice_dates(body, meta):
    issued = re.search(r'(?:发文日期|成文日期)[】〕\]：:\s]*(' + _DATE + r')', body)
    found = re.findall(r'自\s*(' + _DATE + r')\s*(?:起(?:正式)?)?(?:执行|施行|实施|生效)', body)
    mixed = bool(re.search(r'(?:部分自|除.*?外[，,]自|分批实施|自公布之日起|自发布之日起)', body))
    date_values = {day(item[0]) for item in found}
    date_values.discard('')
    signed_body = re.split(r'\n公告下载链接[：:][ \t]*(?:\n|$)', body, maxsplit=1)[0]
    signature = re.search(r'(?:^|\n)(?:中华人民共和国)?(?:商务部\s*)?(?:海关总署)(?:\s+)(?:' + _DATE + r')\s*$', signed_body)
    issuance = day(issued[1]) if issued else day(f'{signature[1]}年{signature[2]}月{signature[3]}日') if signature else ''
    return day(meta), issuance, date_values.pop() if len(date_values) == 1 and not mixed else ''


def decode(mime, data):
    match = re.search(r'charset\s*=\s*["\']?([a-zA-Z0-9_-]+)', mime or '')
    for encoding in (match[1] if match else 'utf-8-sig', 'utf-8-sig', 'gb18030'):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    raise ValueError('无法识别官方资料的文本编码')


class Reader(HTMLParser):
    def __init__(self, html, *, strict_catalogue=False):
        super().__init__(convert_charrefs=True)
        self.strict_catalogue = strict_catalogue
        self.meta, self.stack, self.links, self.mirror = {}, [], [], []
        self.full, self.details, self.headline = [], [], []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        cls = set((attrs.get('class') or '').casefold().split())
        ident = (attrs.get('id') or '').casefold()
        skip, detail, heading = self.stack[-1][1:4] if self.stack else (False,False,False)
        skip = skip or tag in _SKIP
        detail |= tag == 'article' or bool(cls & _CONTENT_CLASSES) or ident in _CONTENT_IDS
        heading |= tag in ('title','h1') or 'art-title' in cls
        link = self.stack[-1][4] if self.stack else None
        mirror = self.stack[-1][5] if self.stack else None
        if tag == 'meta':
            self.meta[(attrs.get('property') or attrs.get('name') or '').casefold()] = attrs.get('content') or ''
        if not skip and 'single-notice' in cls and (attrs.get('data-params') or self.strict_catalogue):
            mirror = [attrs.get('data-params') or '', []]
            self.mirror.append(mirror)
        if (not skip and tag == 'a' and (attrs.get('href') or self.strict_catalogue)
                and not (self.strict_catalogue and mirror is not None)):
            link = [attrs.get('href') or '', attrs.get('title') or '', []]
            self.links.append(link)
        if tag not in _VOID:
            self.stack.append((tag,skip,detail,heading,link,mirror))
        if not skip and tag in _BLOCKS:
            self._text('\n', detail, heading, link, mirror)
        if not skip and tag in {'td','th'}:
            self._text('\t', detail, heading, link, mirror)

    def handle_endtag(self, tag):
        for index in range(len(self.stack)-1, -1, -1):
            frame = self.stack[index]
            if frame[0] != tag:
                continue
            if not frame[1] and tag in (_BLOCKS | {'title'}):
                self._text('\n', *frame[2:])
            del self.stack[index:]
            break

    def handle_data(self, data):
        if self.stack:
            _, skip, detail, heading, link, mirror = self.stack[-1]
            if skip:
                return
        else:
            detail, heading, link, mirror = False, False, None, None
        self._text(data, detail, heading, link, mirror)

    def _text(self, value, detail, heading, link, mirror):
        self.full.append(value)
        if detail:
            self.details.append(value)
        if heading:
            self.headline.append(value)
        if link is not None:
            link[2].append(value)
        if mirror is not None:
            mirror[1].append(value)

    def body(self):
        return '\n'.join(line for line in (compact(s) for s in ''.join(self.details or self.full).splitlines())
                         if line)[:MAX_TEXT]


def _fetch(source, url, kind, *, timeout, exact=False):
    expected = source.checked(url, kind=kind)
    def validator(value):
        checked = source.checked(value, kind=kind)
        if exact and checked != expected:
            raise ValueError('指定核查地址重定向到了其他页面')
        return checked
    if official.use_proxy():
        final, mime, data = official.download(url, timeout=max(timeout, 35), validate=validator)
    else:
        final, mime, data = safe_fetch(validator(url), timeout_seconds=timeout, url_validator=validator)
    return validator(final), mime.casefold(), data


def index(source, *, url=None, strict=False):
    final, mime, data = _fetch(source, url or source.index_url, 'index', timeout=14, exact=strict)
    return catalogue_entries(source, final, mime, data, strict=strict)


def catalogue_entries(source, final, mime, data, *, strict=False):
    """Extract a bounded first page. Standing comparisons require readable candidate entries."""
    if source.key == 'bis':
        return _bis_entries(mime, data)
    if 'html' not in mime:
        raise ValueError('政策目录未返回公开 HTML')
    reader = Reader(decode(mime, data), strict_catalogue=strict)
    links = []
    for url, label, pieces in reader.links:
        links.append((url, compact(label or ''.join(pieces))))
    if urlsplit(final).hostname == MIRROR_HOST:
        for query, pieces in reader.mirror:
            try:
                links.append((f'https://{MIRROR_HOST}{MIRROR_LIST}?{mirror_query(query)}', compact(''.join(pieces))))
            except ValueError:
                if strict and source.is_notice(compact(''.join(pieces))):
                    raise ValueError('目录中有无法核对的公告入口') from None
                continue
    entries = {}
    for url, title in links:
        if not source.is_notice(title) and (not strict or title):
            continue
        try:
            checked = source.checked(url, base=final, kind='notice')
        except ValueError:
            if strict and source.is_notice(title):
                raise ValueError('目录中有无法核对的公告入口') from None
            continue
        if strict and not title:
            raise ValueError('目录中有缺少标题的公告入口')
        if strict and (len(title) > 500 or checked in entries and entries[checked].title != title):
            raise ValueError('目录中的公告标题过长或互相冲突')
        entries.setdefault(checked, Entry(checked, title[:500]))
        if len(entries) >= INDEX_LIMIT:
            break
    if not entries:
        raise ValueError('目录未找到可核对的公告入口')
    return list(entries.values())


def _notice_number(text):
    match = re.search(r'(?:发布文号|发文字号)[】〕\]：:\s]*([^\n]{4,110})', text)
    return compact(match[1]) if match else ''


def _notice_title(source, reader, body, meta_title=''):
    number = _notice_number(body)
    heading = compact(meta_title or reader.meta.get('articletitle') or ''.join(reader.headline))[:530]
    if not number:
        # Some portals put the formal identifier immediately in the headline.
        match = re.match(r'(?:中华人民共和国)?(?:商务部\s*海关总署|海关总署|商务部)公告\s*20\d{2}\s*年\s*第\s*\d+\s*号', heading)
        number = match[0] if match else ''
    recognised = source.is_notice(heading)
    if number and number.replace(' ', '') not in heading.replace(' ', ''):
        heading = (number + ' ' + heading).strip()
    if not (recognised or source.is_notice(heading)) or len(body) < 22:
        raise ValueError('来源页面未呈现可核对的公告正文及标题')
    return heading[:500], number


def _links(source, reader, final):
    result = {}
    rejected = 0
    for url, label, pieces in reader.links:
        title = compact(label or ''.join(pieces))
        try:
            name = source.attachment_name(url)
        except (ValueError, UnicodeError):
            continue
        try:
            checked = source.checked(url, base=final, kind='attachment')
        except (ValueError, UnicodeError):
            rejected += 1
            continue
        result.setdefault(checked, Entry(checked,(title or name)[:500]))
    warning = []
    if len(result) > ATTACHMENT_LIMIT:
        warning.append(f'附件列表仅处理前 {ATTACHMENT_LIMIT} 项')
    if rejected:
        warning.append(f'另有 {rejected} 个附件链接未通过发布机构来源核对')
    return tuple(list(result.values())[:ATTACHMENT_LIMIT]), '；'.join(warning)


def read_notice(source, url, *, exact=False):
    if urlsplit(url).hostname == MIRROR_HOST:
        query = mirror_query(urlsplit(url).query)
        endpoint = urlunsplit(('https', MIRROR_HOST, MIRROR_DETAIL, query, ''))
        final, mime, data = _fetch(source, endpoint, 'mirror', timeout=16, exact=exact)
        # This endpoint sometimes sends a JSON object as text/html. Validate its shape and identity.
        if 'json' not in mime and not ('text/html' in mime and data.lstrip().startswith(b'{')):
            raise ValueError('中国电子口岸未返回公开公告接口数据')
        fields = json.loads(decode(mime, data))
        raw = fields.get('data') if isinstance(fields, dict) and str(fields.get('status')) == '1' else None
        if not isinstance(raw, dict) or '海关总署' not in str(raw.get('source') or ''):
            raise ValueError('转载公告未标明海关总署来源')
        for key, expected in (pair.split('=',1) for pair in query.split('&')):
            if key in raw and str(raw[key]) != expected:
                raise ValueError('电子口岸公告与请求编号不匹配')
        caption = raw.get('title') or ''
        article = raw.get('articleContent')
        if not isinstance(caption, str) or not isinstance(article, str):
            raise ValueError('转载公告正文结构无效')
        reader = Reader(article)
        body = reader.body()
        title, number = _notice_title(source, reader, body, caption)
        publication, issuance, effective = notice_dates(body, raw.get('publishDate') or '')
        attachments, warning = _links(source, reader, url)
        return Capture(url, title, body, 'application/json', data, publication, issuance, effective, number,
                       'official_republication', attachments, warning)
    final, mime, data = _fetch(source, url, 'notice', timeout=16, exact=exact)
    if 'html' not in mime:
        raise ValueError('公告正文未返回预期 HTML')
    reader = Reader(decode(mime, data))
    body = reader.body()
    if source.key == 'bis':
        return _bis_notice(final, mime, data, reader)
    title, number = _notice_title(source, reader, body)
    meta = next((reader.meta.get(key) for key in ('pubdate','article:published_time','datepublished',
                                                  'publishdate','publish_date','date') if reader.meta.get(key)), '')
    publication, issuance, effective = notice_dates(body, meta)
    if source.key == 'tariff_cn':
        match = re.search(r'^(税委会公告\s*20\d{2}年第\d+号)', body)
        number = match[1] if match else number
        signed = re.search(r'国务院关税税则委员会\s*(' + _DATE + r')\s*$', body)
        issuance = day(signed[1]) if signed else issuance
        starts = {day(m[1]) for m in re.finditer(r'自\s*(' + _DATE + r')(?:\s*\d+时(?:\d+分)?)?起',body)}
        if len(starts) == 1 and not re.search('分批|除.+外|部分自|另行', body):
            effective = starts.pop()
        elif len(starts) > 1:
            effective = ''
    attachments, warning = _links(source, reader, final)
    return Capture(final,title,body,'text/html',data,publication,issuance,effective,number,'official',attachments,warning)


def _pdf(data):
    if not data.startswith(b'%PDF-'):
        raise ValueError('附件内容不是有效 PDF')
    try:
        from pypdf import PdfReader
    except ImportError:
        return '', '已归档。安装研究组件后可尝试提取 PDF 文本'
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted or len(reader.pages) > 120:
            return '', '已归档。PDF 受保护或超出 120 页，等待人工核对'
        parts, used = [], 0
        for i, page in enumerate(reader.pages):
            text = (page.extract_text() or '').strip()
            if text:
                line = '第 ' + str(i+1) + ' 页\n' + text[:MAX_TEXT - used]
                parts.append(line)
                used += len(line)
                if used >= MAX_TEXT:
                    return '\n\n'.join(parts)[:MAX_TEXT], TRUNCATED_TEXT
    except Exception:
        return '', '已归档。PDF 文本提取失败，等待人工核对'
    if not parts:
        return '', '已归档。未提取到可引用文本，等待 OCR 或人工核对'
    return '\n\n'.join(parts)[:MAX_TEXT], ''


def _xml(z, name):
    item = z.getinfo(name)
    if item.file_size > 2 * 1024 * 1024:
        raise ValueError('文档文本结构过大')
    with z.open(item) as stream:
        raw = stream.read(item.file_size + 1)
    if len(raw) != item.file_size or re.search(rb'<!\s*(?:DOCTYPE|ENTITY)', raw, re.I) or b'\x00' in raw:
        raise ValueError('文档文本结构不受支持')
    return ElementTree.fromstring(raw)


def _office(data, extension):
    try:
        with ZipFile(BytesIO(data)) as z:
            if len(z.infolist()) > 160 or sum(item.file_size for item in z.infolist()) > 8 * 1024 * 1024:
                raise ValueError('压缩附件超出解析预算')
            if extension == '.docx':
                body = _xml(z, 'word/document.xml')
                lines = [''.join(t.text or '' for t in p.findall('.//{*}t')) for p in body.findall('.//{*}p')]
            else:
                shared = (_xml(z,'xl/sharedStrings.xml').findall('.//{*}si')
                          if 'xl/sharedStrings.xml' in z.namelist() else [])
                strings = [''.join(t.text or '' for t in entry.findall('.//{*}t')) for entry in shared]
                lines = []
                for name in sorted(item for item in z.namelist() if re.fullmatch(r'xl/worksheets/sheet\d+\.xml',item)):
                    lines.append(PurePosixPath(name).stem)
                    for row in _xml(z,name).findall('.//{*}row'):
                        row_values = []
                        for cell in row.findall('./{*}c'):
                            value = cell.findtext('./{*}v') or ''
                            kind = cell.attrib.get('t')
                            if cell.find('./{*}f') is not None:
                                continue
                            if kind == 's':
                                value = strings[int(value)]
                            if kind == 'inlineStr':
                                value = ''.join(t.text or '' for t in cell.findall('.//{*}t'))
                            row_values.append(value)
                        lines.append(' | '.join(row_values))
            body = '\n'.join(lines)
    except (BadZipFile, ValueError, KeyError, IndexError, RuntimeError, ElementTree.ParseError):
        return '', '已归档。Office 文档暂无可核对的文本'
    return body[:MAX_TEXT], TRUNCATED_TEXT if len(body) > MAX_TEXT else ''


def read_attachment(source, url, title):
    final, mime, data = _fetch(source, url, 'attachment', timeout=18)
    return parse_attachment(final, source.attachment_name(final), title, mime, data)


def parse_attachment(url, name, title, mime, data):
    extension = PurePosixPath(name).suffix.lower()
    if not data or ((b'<html' in data[:1600].lower() or b'<!doctype html' in data[:1600].lower()) and extension != '.html'):
        raise ValueError('附件链接返回了网页，未取得原文件')
    if extension == '.pdf':
        body, warning = _pdf(data)
        mime = 'application/pdf'
    elif extension in {'.docx','.xlsx'}:
        body, warning = _office(data, extension)
    elif extension in {'.txt','.csv'}:
        body = decode(mime, data)
        warning = TRUNCATED_TEXT if len(body) > MAX_TEXT else ''
    else:
        body, warning = '', '已归档。该附件格式需下载后人工核对'
    return Capture(url,title or name,body[:MAX_TEXT],mime[:120],data,extraction_error=warning)


def _bis_entries(mime, data):
    if 'json' not in mime:
        raise ValueError('联邦公报目录未返回 JSON')
    payload = json.loads(decode(mime, data))
    results = payload.get('results') if isinstance(payload, dict) else None
    if not isinstance(results, list) or not results:
        raise ValueError('联邦公报未返回 BIS 公告')
    entries = {}
    for item in results:
        if not isinstance(item, dict):
            raise ValueError('联邦公报目录条目无效')
        agencies = item.get('agencies')
        if not isinstance(agencies, list) or not any(
                isinstance(a, dict) and a.get('slug') == 'industry-and-security-bureau' for a in agencies):
            raise ValueError('联邦公报目录无法确认 BIS 发布机构')
        stamp = day(item.get('publication_date'))
        number = item.get('document_number')
        title = item.get('title')
        if (not isinstance(number, str) or not re.fullmatch(r'20\d{2}-\d{4,6}', number)
                or not stamp or not isinstance(title, str) or not title.strip()):
            raise ValueError('联邦公报缺少日期、文号或标题')
        url = f'https://www.govinfo.gov/content/pkg/FR-{stamp}/html/{number}.htm'
        entries.setdefault(url, Entry(url, compact(title)[:500]))
        if len(entries) >= INDEX_LIMIT:
            break
    return list(entries.values())


_MONTHS = 'January February March April May June July August September October November December'.split()


def _us_date(value):
    match = re.fullmatch(r'([A-Za-z]+) (\d{1,2}), (20\d{2})', value)
    if match and match[1] in _MONTHS:
        try:
            return date(int(match[3]), _MONTHS.index(match[1])+1, int(match[2])).isoformat()
        except ValueError:
            pass
    return ''


def _bis_notice(final, mime, data, reader):
    stamp, number = re.search(r'/FR-([0-9-]+)/html/([0-9-]+)\.htm$', final).groups()
    raw = ''.join(reader.full).replace('\x00', ' ').replace('\r','')
    doc = re.search(r'\[FR Doc No:\s*([0-9-]+)\]', raw[:2000])
    pub = re.search(r'\(\w+, (\w+ \d+, 20\d{2})\)', raw[:1000])
    agency = re.search(r'(?im)^\s*(?:U\.S\. )?Bureau of Industry and Security\s*$', raw[:4000])
    if (not doc or doc[1] != number or not pub or _us_date(pub[1]) != stamp or not agency
            or len(raw) < 300):
        raise ValueError('GovInfo 原文无法核对 BIS、日期或公告文号')
    blocks = re.split(r'\n\s*\n',raw[agency.end():].strip())
    title = next((compact(b) for b in blocks if not re.match(
        r'^(?:\d+ CFR |RIN |\[|---|===|Docket |Billing Code|[A-Z]+:)',b.strip(),re.I)), '')
    if not title:
        raise ValueError('BIS 标题缺失')
    body = '\n'.join(compact(b) for b in blocks if b.strip())
    effective = ''
    start = re.search(r'(?im)^DATES:\s*(?:This (?:final |interim final )?rule is )?effective (?:on )?'
                      r'(\w+ \d+, 20\d{2})\.',body)
    if start and not re.search(r'(?im)^ACTION:.*proposed',body):
        effective = _us_date(start[1])
    return Capture(final, title[:500], body[:MAX_TEXT], 'text/html', data, stamp, '', effective,
                   'FR '+number, extraction_error=TRUNCATED_TEXT if len(body)>MAX_TEXT else '')

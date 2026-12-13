"""Official source boundaries and reusable catalogue adapters."""
from dataclasses import dataclass
import os
import re
from pathlib import PurePosixPath
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit, urlunsplit


_ATTACHMENTS = {'.pdf', '.docx', '.xlsx', '.csv', '.txt', '.wps', '.doc', '.xls', '.ofd', '.zip'}
MIRROR_HOST = 'www.chinaport.gov.cn'
MIRROR_LIST = '/policy/document/index.html'
MIRROR_DETAIL = '/cepportalserver/cms/content/detail'
_GATEWAY = '/api-gateway/jpaas-web-server/front/document/download'


@dataclass(frozen=True)
class Source:
    key: str
    label: str
    index: str
    hosts: tuple[str, ...]
    notice_path: str
    title_pattern: str

    @property
    def index_url(self):
        return os.getenv(f'NEWS2DOUYIN_POLICY_{self.key.upper()}_INDEX_URL', '').strip() or self.index

    def checked(self, value, *, base=None, kind='index'):
        if not isinstance(value, str) or len(value) > 3000 or any(ord(ch) < 32 for ch in value) or '\\' in value:
            raise ValueError('政策资料网址无效')
        value = urljoin(base, value.strip()) if base else value.strip()
        parts = urlsplit(value)
        if (parts.scheme != 'https' or parts.hostname not in self.hosts or parts.username is not None
                or parts.password is not None or parts.port not in (None, 443)):
            raise ValueError('政策资料须来自该发布机构批准的 HTTPS 域名')
        decoded = unquote(parts.path)
        if any(ch in decoded for ch in ('\\', '\r', '\n', '\x00')) or any(
                segment in ('.', '..') for segment in decoded.split('/')):
            raise ValueError('政策资料网址路径无效')
        mirror = self.key == 'gacc' and parts.hostname == MIRROR_HOST
        if mirror and kind in ('notice', 'mirror'):
            expected = MIRROR_LIST if kind == 'notice' else MIRROR_DETAIL
            if decoded != expected:
                raise ValueError('仅接受中国电子口岸公开政策公告路径')
            query = mirror_query(parts.query)
            return urlunsplit(('https', MIRROR_HOST, expected, query, ''))
        if kind == 'mirror':
            raise ValueError('仅接受中国电子口岸公开政策公告接口')
        if self.key == 'bis':
            expected = 'www.federalregister.gov' if kind == 'index' else 'www.govinfo.gov'
            if parts.hostname != expected or kind not in ('notice', 'index'):
                raise ValueError('美国公告须来自联邦公报目录或 GovInfo 原件')
        if self.key == 'csl' and (kind != 'index' or value != self.index):
            raise ValueError('CSL 仅接受官方固定数据地址')
        if kind == 'notice' and not re.fullmatch(self.notice_path, decoded, re.I):
            raise ValueError('请输入该发布机构的公告正文网址')
        if kind == 'attachment':
            self.attachment_name(value)
        # Hosts are constrained; retain only business query parameters for attachments.
        query = quote(parts.query, safe='!$&\'()*+,;=:@/?%') if kind in ('attachment', 'index') else ''
        path = quote(parts.path.rstrip('/') if kind == 'notice' else parts.path, safe="/%:@!$&'()*+,;=-._~")
        return urlunsplit(('https', parts.hostname, path or '/', query, ''))

    def attachment_name(self, value):
        parts = urlsplit(value)
        path = unquote(parts.path)
        name = PurePosixPath(path).name
        if path == _GATEWAY:
            fields = parse_qs(parts.query, max_num_fields=24)
            files, tokens = fields.get('fileName', []), fields.get('fileUrl', [])
            if (set(fields) != {'fileName', 'fileUrl'} or len(files) != 1 or len(tokens) != 1
                    or not re.fullmatch(r'[A-Za-z0-9+/=_.%-]{1,1800}',tokens[0])):
                raise ValueError('发布机构附件链接参数无效')
            name = files[0]
        if (not name or len(name) > 255 or any(ch in name for ch in '/\\') or any(ord(ch) < 32 for ch in name)
                or PurePosixPath(name).suffix.lower() not in _ATTACHMENTS):
            raise ValueError('附件路径或文件格式不受支持')
        return name

    def is_notice(self, title):
        return bool(re.search(self.title_pattern, title))


SOURCES = {
    'mofcom': Source(
        'mofcom', '商务部', 'https://www.mofcom.gov.cn/zcfb/index.html',
        ('www.mofcom.gov.cn', 'mofcom.gov.cn', 'wms.mofcom.gov.cn', 'trb.mofcom.gov.cn'),
        r'/(?:zcfb|myjjdc|zwgk)/[a-z0-9_/.-]*(?:/art/20\d{2}/art_[a-z0-9]+\.html|/20\d{2}/[0-9a-z_]+\.s?html)|/(?:zcfb|myjjdc|zwgk)/art/20\d{2}/art_[a-z0-9]+\.html',
        r'^(?:中华人民共和国)?(?:商务部|中国商务部).{0,65}(?:公告|部令|通知)|^(?:中华人民共和国)?海关总署.{0,25}商务部.{0,40}(?:公告|通知)',
    ),
    'gacc': Source(
        'gacc', '海关总署', 'https://www.chinaport.gov.cn/policy/document/index.html',
        ('www.customs.gov.cn', 'customs.gov.cn', 'gdfs.customs.gov.cn', 'online.customs.gov.cn', MIRROR_HOST),
        r'/customs/302249/(?:2480148|302266)(?:/302267)?/\d{5,12}/index\.html',
        r'^(?:中华人民共和国)?海关总署.{0,50}(?:公告|令|通知)|^(?:中华人民共和国)?商务部.{0,25}海关总署.{0,30}公告',
    ),
    'tariff_cn': Source(
        'tariff_cn', '财政部关税司', 'https://gss.mof.gov.cn/gzdt/zhengcefabu/',
        ('gss.mof.gov.cn',),
        r'/gzdt/zhengcefabu/20\d{4}/t20\d{6}_\d{5,10}\.html?',
        r'国务院关税税则委员会|关税|进出口税|进口税|出口税|货物进出口|税则|税率|自贸协定',
    ),
    'bis': Source(
        'bis', '美国 BIS', 'https://www.federalregister.gov/api/v1/documents.json?'
        'conditions%5Bagencies%5D%5B%5D=industry-and-security-bureau&order=newest&per_page=20',
        ('www.federalregister.gov', 'www.govinfo.gov'),
        r'/content/pkg/FR-20\d{2}-\d{2}-\d{2}/html/20\d{2}-\d{4,6}\.htm',
        r'.+',
    ),
}

CSL_URL = 'https://data.trade.gov/downloadable_consolidated_screening_list/v1/consolidated.csv'
CSL_PAGE = 'https://www.trade.gov/consolidated-screening-list'
MONITORS = {**SOURCES, 'csl': Source('csl', '美国综合筛查清单', CSL_URL,
                                    ('data.trade.gov',), r'(?!)', r'(?!)')}


def mirror_query(query):
    fields = parse_qs(query, max_num_fields=3, strict_parsing=True)
    if set(fields) != {'catalogId', 'contentId'} or any(
            len(items) != 1 or not re.fullmatch(r'[0-9]{1,20}', items[0]) for items in fields.values()):
        raise ValueError('官方转载索引参数无效')
    return 'catalogId=' + fields['catalogId'][0] + '&contentId=' + fields['contentId'][0]


def notice_source(url):
    for source in SOURCES.values():
        try:
            return source, source.checked(url, kind='notice')
        except ValueError:
            continue
    raise ValueError('请使用商务部、海关总署、关税司或美国 GovInfo 的公告正文链接')

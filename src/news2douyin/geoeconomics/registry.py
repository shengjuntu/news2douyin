"""Small, extensible directory of issuers. Unregistered issuers remain leads."""
from dataclasses import dataclass
from functools import lru_cache
import re
from urllib.parse import urlsplit

from ..server.countries import directory_context


@dataclass(frozen=True)
class Agency:
    key: str
    state: str
    name: str
    aliases: tuple
    hosts: tuple
    remit: str
    reference: str
    since: str = ''
    until: str = ''


AGENCIES = (
    Agency('mofcom','cn','商务部',('中国商务部','商务部',"China’s Ministry of Commerce","China's Ministry of Commerce",'MOFCOM'),
           ('mofcom.gov.cn',),'贸易政策、贸易救济及许可公告','https://www.mofcom.gov.cn/'),
    Agency('gacc','cn','海关总署',('海关总署','General Administration of Customs of China'),
           ('customs.gov.cn',),'海关执行及联合公告','https://www.customs.gov.cn/'),
    Agency('us-commerce','us','美国商务部',('美国商务部','U.S. Department of Commerce','US Department of Commerce'),
           ('commerce.gov','bis.gov','trade.gov'),'贸易管理及公告','https://www.commerce.gov/'),
    Agency('ustr','us','美国贸易代表办公室',('美国贸易代表办公室','美国贸易代表','U.S. Trade Representative','USTR'),
           ('ustr.gov',),'贸易政策及磋商','https://ustr.gov/'),
    Agency('meti','jp','日本经济产业省',('日本经济产业省','日本经济产业大臣','経済産業省','METI'),
           ('meti.go.jp',),'产业及贸易管理','https://www.meti.go.jp/'),
    Agency('ec','eu','欧盟委员会',('欧盟委员会','European Commission'),
           ('ec.europa.eu','commission.europa.eu'),'欧盟贸易政策','https://commission.europa.eu/'),
)
BY_KEY = {a.key:a for a in AGENCIES}


@lru_cache(maxsize=1)
def country_terms():
    rows = directory_context()['countries']
    terms = {r['a2'].lower(): (r['zh'], r['en']) for r in rows}
    terms.update(cn=('中国','中方','中华人民共和国','China','Chinese'),
                 us=('美国','美方','United States','U.S.'), eu=('欧盟','European Union'),
                 tw=('台湾地区','中国台湾','台湾','Taiwan'))
    return terms


def authority(agency, url, day):
    host = (urlsplit(url).hostname or '').lower()
    return (any(host == h or host.endswith('.'+h) for h in agency.hosts)
            and (not agency.since or agency.since <= day)
            and (not agency.until or day <= agency.until))


def contains(text, term):
    if term.isascii():
        return bool(re.search(r'(?<![a-z])'+re.escape(term)+r'(?![a-z])', text, re.I))
    return term in text

"""Read public institutional indexes. Only their linked metadata is retained."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

from sqlmodel import Session, select

from ..digest.calendar import BEIJING
from ..research.sources import safe_fetch
from ..storage.articles import lock_news
from ..storage.models import utc_now_iso
from .models import FinanceDocument, FinanceFeed

REPORTS = ('unctad', 'worldbank')
DATES = re.compile(r'(?<!\d)(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})(?!\d)')
MONTHS = r'January|February|March|April|May|June|July|August|September|October|November|December'
ISSUE = re.compile(rf'\b(?:{MONTHS})\s+20\d{{2}}\b', re.I)
TRADE_NOTICE = re.compile(r'商务部公告|保障措施执行提示|反倾销调查|反补贴调查')
WB_REPORT = re.compile(r'^Commodity Markets Outlook[\s,:–—-]+', re.I)


@dataclass(frozen=True)
class Feed:
    url: str
    hosts: tuple[str, ...]
    interval: int


FEEDS = {
    'mofcom': Feed('https://trb.mofcom.gov.cn/myjjdc/',
                   ('trb.mofcom.gov.cn', 'www.mofcom.gov.cn'), 3600),
    'unctad': Feed('https://unctad.org/publications', ('unctad.org', 'www.unctad.org'), 86400),
    'worldbank': Feed('https://www.worldbank.org/en/research/commodity-markets',
                      ('www.worldbank.org', 'openknowledge.worldbank.org', 'hdl.handle.net'), 86400),
}


@dataclass(frozen=True)
class Entry:
    title: str
    url: str
    published: str = ''
    edition_label: str = ''


class LinkReader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.anchor = None
        self.in_anchor = False
        self.ignored = None

    def flush(self):
        if self.anchor is not None:
            self.links.append(self.anchor)
        self.anchor = None
        self.in_anchor = False

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style'}:
            self.ignored = tag
        if not self.ignored and tag == 'a':
            self.flush()
            attrs = dict(attrs)
            self.anchor = (attrs.get('href') or '', attrs.get('title') or '', [], [])
            self.in_anchor = True
        elif self.anchor and not self.ignored and tag == 'time':
            self.anchor[3].append(dict(attrs).get('datetime') or '')

    def handle_endtag(self, tag):
        if tag == self.ignored:
            self.ignored = None
        if tag == 'a':
            self.in_anchor = False
        elif tag in {'li', 'td', 'article', 'p'} and not self.in_anchor:
            self.flush()

    def handle_data(self, data):
        if self.anchor and not self.ignored:
            parts = self.anchor[2] if self.in_anchor else self.anchor[3]
            if sum(map(len, parts)) < 1400:
                parts.append(data)


def published_date(raw):
    match = DATES.search(raw)
    if not match:
        return ''
    try:
        return date(*map(int, match.groups())).isoformat()
    except ValueError:
        return ''


def parse(feed, base, html):
    reader = LinkReader()
    reader.feed(html)
    reader.close()
    reader.flush()
    entries = {}
    for href, attr, caption, after in reader.links:
        url = urlsplit(urljoin(base, href))
        if url.scheme != 'https' or url.netloc not in FEEDS[feed].hosts:
            continue
        title = ' '.join(''.join(caption).split()) or ' '.join(attr.split())
        if len(title) < 12:
            continue
        if feed == 'mofcom':
            if not url.path.endswith(('.html', '.shtml')) or not TRADE_NOTICE.search(title):
                continue
        elif feed == 'unctad':
            if not re.fullmatch(r'/publication/global-trade-update-[^/]+/?', url.path):
                continue
            if 'global trade update' not in title.casefold():
                continue
        elif not WB_REPORT.search(title) or not ISSUE.search(title):
            continue
        clean_url = urlunsplit((url.scheme, url.netloc, url.path.rstrip('/'), '', ''))
        published = (published_date(' '.join(after)) or published_date(title)) if feed == 'mofcom' else ''
        # Report listing cards frequently expose only the issue month. Use
        # explicit day precision only if it appears in the report link text.
        if feed in REPORTS:
            published = published_date(title)
        issue = ISSUE.search(title) if feed in REPORTS else None
        entry = Entry(title[:500], clean_url, published, issue.group() if issue else '')
        entries.setdefault(clean_url, entry)
    return list(entries.values())[:80]


def read_index(feed):
    source = FEEDS[feed]
    final, content_type, content = safe_fetch(source.url, timeout_seconds=18)
    if urlsplit(final).netloc not in source.hosts or 'html' not in content_type.casefold():
        raise ValueError('来源未返回预期的公开目录')
    try:
        html = content.decode('utf-8-sig')
    except UnicodeDecodeError:
        html = content.decode('gb18030', errors='replace')
    entries = parse(feed, final, html)
    if not entries:
        raise ValueError('目录未识别到有效条目，请检查来源页面')
    return entries


def _hash(*parts):
    return sha256('\0'.join(parts).encode()).hexdigest()


def record(session, feed, entries, clock):
    today = datetime.fromisoformat(clock.replace('Z', '+00:00')).astimezone(BEIJING).date().isoformat()
    for entry in entries:
        identity = _hash(feed, entry.url)
        key = _hash(identity, entry.title, entry.published, entry.edition_label)
        if session.get(FinanceDocument, key):
            continue
        previous = session.exec(select(FinanceDocument.revision).where(FinanceDocument.identity == identity)
                                .order_by(FinanceDocument.revision.desc()).limit(1)).first() or 0
        # A first import of an old report index must not look like several
        # new editions today. Use the known issue month to suppress that fan-out.
        month = datetime.strptime(entry.edition_label, '%B %Y').strftime('%Y-%m') if entry.edition_label else ''
        edition_day = (today if previous else (entry.published if entry.published <= today else '') or
                       ('' if month and month < today[:7] else today))
        session.add(FinanceDocument(key=key, identity=identity, feed=feed, title=entry.title,
                    url=entry.url, published=entry.published, edition_label=entry.edition_label,
                    observed_at=clock, edition_day=edition_day, revision=previous + 1))


def refresh(engine, feed):
    try:
        entries = read_index(feed)
        failure = ''
    except (ValueError, OSError) as exc:
        entries = []
        failure = str(exc)[:250]
    clock = utc_now_iso()
    with Session(engine) as session:
        lock_news(session, 'finance-feed/' + feed)
        state = session.get(FinanceFeed, feed) or FinanceFeed(key=feed)
        state.checked = clock
        state.error = failure
        if not failure:
            record(session, feed, entries, clock)
            state.last_success = clock
            state.found = len(entries)
        session.add(state)
        session.commit()

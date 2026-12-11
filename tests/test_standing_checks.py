from datetime import datetime, timedelta, timezone
from html import escape
import json

import pytest

from news2douyin.policy_sources import fetch
from news2douyin.policy_sources.registry import MIRROR_DETAIL, MIRROR_HOST, SOURCES
from news2douyin.scheduler.resources import permit
from news2douyin.standing.check import check_watch, validate_watch


NOW = datetime(2026, 12, 11, 12, 0, 0, 15000, tzinfo=timezone.utc)
DUE = (NOW - timedelta(seconds=2)).isoformat()
INDEX = SOURCES['mofcom'].index
GACC = SOURCES['gacc'].index
WATCH = {'source': INDEX, 'condition': '出口管制'}


def notice(i):
    return f'https://www.mofcom.gov.cn/zcfb/dwmygl/art/2026/art_{i}.html'


def listing(*pairs):
    return '<ul>' + ''.join(f'<li><a href="{escape(notice(i))}">商务部公告 {title}</a></li>'
                            for i, title in pairs) + '</ul>'


@pytest.fixture
def official(monkeypatch):
    pages, calls = {}, []
    def get(url, *, timeout_seconds, url_validator):
        assert 0 < timeout_seconds <= 16
        assert url_validator(url) == url
        calls.append(url)
        response = pages[url]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, tuple):
            final, mime, content = response
            return url_validator(final), mime, content.encode()
        return url, 'text/html', response.encode()
    monkeypatch.setattr(fetch, 'safe_fetch', get)
    return pages, calls


def check(baseline=None, *, watch=WATCH, now=NOW, due=DUE):
    watch = dict(watch)
    if baseline is not None:
        watch['baseline'] = baseline
    return check_watch(watch, due, now=now)


def test_first_snapshot_is_an_observation_and_each_comparison_reads_live(official):
    pages, calls = official
    pages[INDEX] = listing((1, '出口管制 旧公告'), (2, '商品进口'))
    first = check()
    assert first['outcome'] == 'unavailable' and first['evidenceRef'] and first['baseline']
    assert '首次' in first['detail'] and 'through' not in first
    same = check(first['baseline'])
    assert (same['outcome'], same['evidenceRef'], same['through']) == (
        'no_change', first['evidenceRef'], NOW.isoformat())
    pages[INDEX] = '<nav>出口管制</nav>' + listing((2, '纺织品进口'), (1, '出口管制 旧公告'))
    reordered = check(same['baseline'])
    assert reordered['outcome'] == 'no_change'
    pages[INDEX] = listing((3, '出口管制 新公告'), (2, '纺织品进口'), (1, '出口管制 旧公告'))
    new = check(reordered['baseline'])
    assert new['outcome'] == 'changed' and new['evidenceRef'] != same['evidenceRef']
    assert '出口管制 新公告' in new['detail']
    doc = new['checked_document']
    assert (doc['evidenceRef'], doc['url']) == (new['evidenceRef'], INDEX)
    assert '商务部公告 出口管制 新公告' in doc['text'] and notice(3) in doc['text']
    assert check(new['baseline'])['outcome'] == 'no_change'
    pages[INDEX] = listing((3, '出口管制 新公告（修订）'), (2, '纺织品进口'))
    assert check(new['baseline'])['outcome'] == 'changed'
    pages[INDEX] = listing((3, '商品申报 复核'), (2, '纺织品进口'))
    removed = check(new['baseline'])
    assert removed['outcome'] == 'changed' and '不再匹配' in removed['detail']
    assert calls == [INDEX] * 7


def test_incomplete_index_and_rolled_window_cannot_confirm_absence(official):
    pages, _ = official
    pages[INDEX] = listing((1, '商品'))
    old = check()['baseline']
    for response in (
        ValueError('读取超时'), (INDEX, 'application/octet-stream', 'Bad response'),
        '<p>请启用 JavaScript</p>', listing((1, '商品')) + '<a>商务部公告 出口管制</a>',
        listing((1, '商品')) + f'<a href="{notice(10)}"></a>',
        listing((1, '商品')) + '<a href="https://else.example/n">商务部公告 出口管制</a>',
        (notice(1), 'text/html', listing((1, '商品'))),
        listing((9, '其他目录项')),
    ):
        pages[INDEX] = response
        result = check(old)
        assert result['outcome'] == 'unavailable' and result['detail']
        assert set(result).isdisjoint({'through', 'baseline', 'evidenceRef', 'checked_document'})
    pages[INDEX] = listing((1, '商品'), (13, '出口管制 新公告'))
    assert check(old)['outcome'] == 'changed'


def test_covers_only_first_eighteen_supported_titles_and_binds_baseline_to_condition(official):
    pages, calls = official
    pages[INDEX] = listing(*[(i, f'进口 {i}') for i in range(18)], (18, '出口管制'))
    seed = check()
    assert 1 < len(seed['baseline']) <= 512 and notice(18) not in seed['checked_document']['text']
    pages[INDEX] += '<a href="https://else.example/ignored">商务部公告 第20项</a>'
    assert check(seed['baseline'])['outcome'] == 'no_change'
    assert len(calls) == 2
    for invalid in (seed['baseline'] + '!', 'corrupt', 'n2d1.A', 'n2d1.' + '9' * 520):
        assert check(invalid)['outcome'] == 'unavailable'
    assert check(seed['baseline'], watch=dict(WATCH, condition='棉花'))['outcome'] == 'unavailable'
    assert check(seed['baseline'], watch=dict(WATCH, source=GACC))['outcome'] == 'unavailable'
    assert check(due=(NOW + timedelta(seconds=1)).isoformat())['outcome'] == 'unavailable'
    assert check(due='2026-12-01')['outcome'] == 'unavailable'
    assert len(calls) == 2


def test_known_match_falling_off_page_and_positive_evidence_with_a_gap(official):
    pages, _ = official
    pages[INDEX] = listing((1, '进口'), (2, '出口管制'))
    baseline = check()['baseline']
    pages[INDEX] = listing((1, '进口'), (3, '进口修订'))
    missing = check(baseline)
    assert missing['outcome'] == 'unavailable' and '起始核验时间' in missing['detail']
    assert 'through' not in missing and 'baseline' not in missing
    pages[INDEX] = listing((3, '出口管制 新公告'))
    positive = check(baseline)
    assert positive['outcome'] == 'changed' and positive['evidenceRef']
    assert 'through' not in positive and '只能确认两次可见快照的差异' in positive['detail']


def test_customs_mirror_catalogue_and_verified_notice(official):
    pages, calls = official
    query = 'catalogId=10&contentId=20'
    url = GACC + '?' + query
    mirror = f'https://{MIRROR_HOST}{MIRROR_DETAIL}?{query}'
    def card(title):
        return f'<a class="single-notice" data-params="{escape(query)}" href="javascript:;">{title}</a>'
    pages[GACC] = card('海关总署公告2026年第5号 商品申报')
    watch = dict(source=GACC, condition='化妆品')
    seed = check(watch=watch)
    assert url in seed['checked_document']['text']
    pages[GACC] = card('海关总署公告2026年第5号 化妆品申报')
    assert check(seed['baseline'], watch=watch)['outcome'] == 'changed'
    pages[GACC] += '<div class="single-notice">海关总署公告2026年第7号</div>'
    assert check(seed['baseline'], watch=watch)['outcome'] == 'unavailable'
    data = dict(title='海关总署公告2026年第5号 商品申报', source='海关总署',
                articleContent='<article>本公告规定商品申报有关材料。请依照公告所附清单填报商品信息。</article>')
    pages[mirror] = (mirror, 'application/json', json.dumps(dict(status=1, data=data)))
    watch['source'] = url
    notice_seed = check(watch=watch)['baseline']
    data['articleContent'] = data['articleContent'].replace('</article>', '<p>化妆品实行新要求。</p></article>')
    pages[mirror] = (mirror, 'application/json', json.dumps(dict(status=1, data=data)))
    result = check(notice_seed, watch=watch)
    assert result['outcome'] == 'changed' and '化妆品实行新要求' in result['checked_document']['text']
    data['source'] = '其他转载'
    pages[mirror] = (mirror, 'application/json', json.dumps(dict(status=1, data=data)))
    assert check(notice_seed, watch=watch)['outcome'] == 'unavailable'
    assert calls == [GACC] * 3 + [mirror] * 3


def test_validate_registered_sources_only_and_literal_criterion():
    assert validate_watch('mofcom', ' ＨＳ   编号 ') == (INDEX, 'HS 编号')
    assert validate_watch('gacc', '公告') == (GACC, '公告')
    assert validate_watch(notice(1), 'a') == (notice(1), 'a')
    for source in ('https://www.mofcom.gov.cn/', 'https://www.example.com/zcfb/index.html',
                   'ftp://www.mofcom.gov.cn/zcfb/index.html'):
        with pytest.raises(ValueError):
            validate_watch(source, '公告')
    for condition in ('  ', 'N\x00', 'A' * 101, 12):
        with pytest.raises(ValueError):
            validate_watch(INDEX, condition)


def test_standing_fetch_obeys_live_acquisition_slots(official, engine):
    pages, calls = official
    pages[INDEX] = listing((1, '出口管制'))
    with permit(engine, 'policy-mofcom') as granted:
        assert granted
        busy = check_watch(WATCH, DUE, now=NOW, engine=engine)
    assert busy['outcome'] == 'unavailable' and '时隙' in busy['detail']
    assert not calls and not {'through', 'baseline', 'evidenceRef'} & busy.keys()
    first = check_watch(WATCH, DUE, now=NOW, engine=engine)
    assert first['baseline'] and calls == [INDEX]

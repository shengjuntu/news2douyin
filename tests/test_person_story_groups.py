from news2douyin.desk.person_story_groups import story_groups


def entry(key, title, day='2026-12-05'):
    return dict(key=key, title=title, day=day, seen=day + 'T08:00:00Z', relevance=2)


def test_groups_distinct_iran_developments_and_preserves_cited_titles():
    rows = [
        entry('air', 'Trump says pilot rescued after F-16 lost near Iran'),
        entry('warn', '“We can finish them off whenever we want”: Trump warns Iran of further military action'),
        entry('wait', 'Trump Says U.S. Could Act Soon or Wait on Renewed Iran Strikes', '2026-12-04'),
        entry('talks', '特朗普表示愿就伊朗停火重启谈判'),
        entry('mention', 'Iran and Trump are among the most searched terms this week'),
    ]
    groups = story_groups(rows)
    assert [group['key'] for group in groups] == ['auto-military-iran', 'auto-aircrew-iran', 'auto-diplomacy-iran']
    assert [row['key'] for row in groups[0]['items']] == ['warn', 'wait']
    assert groups[0]['basis'] == 'auto' and groups[0]['total'] == 2
    assert 'military action' in groups[0]['terms']
    assert groups[0]['items'][1]['title'] == rows[2]['title']


def test_bilingual_institution_and_trade_story_keys_are_stable():
    rows = [
        entry('role-zh', '特朗普宣布美国常驻联合国代表华尔兹出任白宫新闻秘书'),
        entry('role-en', 'Trump says Michael Waltz will become White House press secretary'),
        entry('trade-zh', '特朗普公布对华关税安排'),
        entry('trade-en', 'Trump discusses trade agreement with China', '2026-12-02'),
        entry('tariff-ca', 'Canada responds to tariff announcement'),
        entry('routine', 'White House press secretary briefs reporters about a reception'),
    ]
    actual = {group['key']: group for group in story_groups(rows)}
    assert actual['auto-white-house-press']['total'] == 2
    assert actual['auto-trade-china']['total'] == 2
    assert actual['auto-trade-canada']['total'] == 1
    assert 'routine' not in {row['key'] for group in actual.values() for row in group['items']}
    assert story_groups(rows) == story_groups(reversed(rows))


def test_instrument_identity_keeps_numbers_and_types_distinct():
    rows = [
        entry('sign', 'Executive Order 14194 was signed'),
        entry('court', '法院要求重新审查第14194号行政令', '2026-12-04'),
        entry('different', 'Executive Order 14195 was signed'),
        entry('one', 'Regulation (EU) 2026/345 entered into force'),
        entry('two', 'Directive (EU) 2026/345 entered into force'),
        entry('unrelated', 'More than 14194 residents turned out for the parade'),
    ]
    groups = {group['key']: group for group in story_groups(rows)}
    assert groups['auto-eo-14194']['total'] == 2
    assert groups['auto-eo-14195']['total'] == 1
    assert set(groups) == {'auto-eo-14194', 'auto-eo-14195', 'auto-eu-regulation-2026-345', 'auto-eu-directive-2026-345'}


def test_repeated_named_program_discovers_previously_unknown_storyline():
    rows = [
        entry('approve', 'President approves the “Pacific Resilience Program”'),
        entry('fund', 'Congress funds the “Pacific Resilience Program”', '2026-12-04'),
        entry('mention', 'Reflections on the “Pacific Resilience Program”'),
        entry('distinct', 'The president signs the “Pacific Research Program”'),
        entry('generic', 'A governor votes down “the new plan”'),
    ]
    group, = story_groups(rows)
    assert group['key'].startswith('auto-named-')
    assert group['title'] == 'Pacific Resilience Program'
    assert [row['key'] for row in group['items']] == ['approve', 'fund']

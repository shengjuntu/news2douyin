from news2douyin.desk.person_progress_groups import group_progress


APPOINTMENT_EN = 'Trump says Michael Waltz, U.S. ambassador to UN, will become White House press secretary-Xinhua'
APPOINTMENT_ZH = '特朗普宣布美国常驻联合国代表华尔兹出任白宫新闻秘书'


def item(key, title, day='2026-12-05', **fields):
    return dict(key=key, title=title, day=day, **fields)


def test_bilingual_appointment_preserves_ranking_and_represents_both_records():
    rows = [item('pilot', 'Trump says pilot rescued after F-16 lost near Iran'),
            item('english', APPOINTMENT_EN),
            item('other', 'Trump announces new tax proposal'),
            item('chinese', APPOINTMENT_ZH),
            item('copy', APPOINTMENT_EN)]
    groups = group_progress(rows)
    assert [row['key'] for row in groups] == ['pilot', 'chinese', 'other']
    assert groups[1]['record_count'] == 3
    assert groups[1]['variants'] == [dict(key='english', title=APPOINTMENT_EN),
                                     dict(key='copy', title=APPOINTMENT_EN)]


def test_announcement_keeps_day_stage_name_role_and_polarity_distinct():
    rows = [item('reference', APPOINTMENT_EN),
            item('denial', '特朗普否认美国常驻联合国代表华尔兹将出任白宫新闻秘书'),
            item('sworn-in', '迈克尔·华尔兹宣誓就任白宫新闻秘书'),
            item('possibility', '特朗普称迈克尔·华尔兹可能出任白宫新闻秘书'),
            item('familiar-surname', '特朗普宣布华尔兹出任白宫新闻秘书'),
            item('other-name', 'Trump says Christopher Waltz will become White House press secretary'),
            item('other-role', '特朗普宣布美国常驻联合国代表华尔兹出任白宫幕僚长'),
            item('earlier', APPOINTMENT_ZH, day='2026-12-04')]
    assert len(group_progress(rows)) == len(rows)


def test_existing_headline_identity_and_english_action_grouping():
    first = 'France signs Lisbon trade agreement'
    rows = [item('headline', first + ' - Reuters'),
            item('copy', first + ' - AFP'),
            item('passive', 'Lisbon trade agreement was signed by France'),
            item('other-action', first.replace('signs', 'rejects')),
            item('generic-a', 'President resigns'),
            item('generic-b', 'President resigns')]
    groups = group_progress(rows)
    assert [row['key'] for row in groups] == ['headline', 'other-action', 'generic-a', 'generic-b']
    assert groups[0]['record_count'] == 3


def test_explicit_identity_and_conflicting_event_ids():
    rows = [item('old', 'Does the government have a new plan?', canonical_key='root'),
            item('new', '政府公布新的计划', canonical_key='root', official_event_id='1'),
            item('different', 'Does the government have a new plan?', canonical_key='root', official_event_id='2')]
    groups = group_progress(rows)
    assert [row['key'] for row in groups] == ['new', 'different']
    assert groups[0]['variants'][0]['key'] == 'old'


def test_merged_record_matches_canonical_row_with_implicit_identity():
    rows = [item('target', 'The prime minister made a new proposal', canonical_key=''),
            item('alias', '首相提出新方案', canonical_key='target')]
    group, = group_progress(rows)
    assert group['key'] == 'alias'
    assert group['variants'][0]['key'] == 'target'


def test_same_appointee_and_office_under_different_actor_stay_separate():
    rows = [item('reference', APPOINTMENT_EN),
            item('other-actor', '拜登宣布美国常驻联合国代表华尔兹出任白宫新闻秘书')]
    assert len(group_progress(rows)) == 2

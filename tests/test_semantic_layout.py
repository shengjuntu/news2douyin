import numpy as np
import pytest

from news2douyin.semantic.layout import build_layout


DAY = '2026-11-25'


def action(i, vec, day=DAY, occurred=''):
    return dict(action_id=f'action{i}', day=day, title=f'标题{i}', progress_key=f'progress{i}',
                story_id=f'story{i}', occurred_on=occurred, vector=np.asarray(vec, dtype='<f4').tobytes())


def test_distinct_actions_are_assigned_once_and_noise_survives():
    rows = [action(1, [1, 0, 0]), action(2, [1, 0, 0], '2026-11-24'),
            action(3, [0, 1, 0]), action(4, [0, 1, 0]), action(5, [0, 0, 1], occurred='2020-02-01')]
    m = build_layout(iter(rows), day=DAY, profile='BGE')
    assert m['point_count'] == 5 and m['today_count'] == 4
    assert [(c['count'], c['today_count']) for c in m['clusters']] == [(2, 2), (2, 1)]
    assert m['noise_count'] == 1 and m['provisional'] and '_basis' not in m
    singleton = next(p for p in m['points'] if p['cluster_id'] is None)
    assert singleton['action_id'] == 'action5' and singleton['historical']
    assert m == build_layout(reversed(rows), day=DAY, profile='BGE')


def test_all_rows_participate_when_display_and_reference_are_bounded():
    rng = np.random.default_rng(20)
    centers = np.eye(8)[:3]
    rows = [action(i, centers[i % 3] + rng.normal(0, .02, 8)) for i in range(1633)]
    m = build_layout(rows, day=DAY, profile='p')
    assert len(m['clusters']) == 3 and m['noise_count'] == 0
    assert m['point_count'] == sum(c['count'] for c in m['clusters']) == len(rows)
    assert m['displayed_count'] == 1500 and m['reference_count'] == 512
    assert not m['provisional'] and len(m['_basis']['axes']) == 2
    pos = {p['action_id']: (p['x'], p['y']) for p in m['points']}
    # Reusing a persisted reference keeps positions fixed even for a tiny later window.
    small = build_layout(rows[:18], day='2026-11-26', profile='p', basis=m['_basis'])
    assert not small['provisional'] and '_basis' not in small
    assert all(pos.get(p['action_id'], (p['x'], p['y'])) == (p['x'], p['y']) for p in small['points'])
    assert small['today_count'] == 0 and all(c['today_count'] == 0 for c in small['clusters'])


def test_edge_conditions_and_foreign_dimensions():
    assert build_layout([], day=DAY, profile='p')['point_count'] == 0
    with pytest.raises(ValueError):
        build_layout([action(1, [0, 0])], day=DAY, profile='p')
    with pytest.raises(ValueError):
        build_layout([action(1, [1, 0], '2025-01-01')], day=DAY, profile='p')
    with pytest.raises(ValueError):
        build_layout([action(1, [1, 0])], day=DAY, profile='p', basis={'center':[0], 'axes':[], 'scale':[]})


def test_quiet_day_keeps_its_points_with_a_busy_context():
    rows = [action(i, [1, 1, 0], '2026-11-24') for i in range(4000)]
    rows.extend(action(5000 + i, [0, 0, 1]) for i in range(7))
    snapshot = build_layout(rows, day=DAY, profile='p')
    assert snapshot['displayed_count'] == 1500
    assert len({p['action_id'] for p in snapshot['points']}) == 1500
    assert sum(p['is_today'] for p in snapshot['points']) == snapshot['today_count'] == 7

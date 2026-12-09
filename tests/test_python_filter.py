from pathlib import Path

import pytest

from news2douyin.flow import python_filter as runner


EXAMPLE = (Path(__file__).resolve().parent.parent / 'examples' / 'subscription_filter.py').read_text('utf-8')
ALL = 'def match(observation, params):\n    return True, "所有输入"\n'
linux = pytest.mark.skipif(runner.sys.platform != 'linux', reason='Linux isolated filter worker required')


@linux
def test_example_uses_pinned_parameters_and_returns_one_explanation_per_row():
    runner.validate_source(EXAMPLE)
    results = runner.evaluate(EXAMPLE, [{'title': 'Revised EXPORT QUOTAS'}, {'title': '民生新闻'}],
                              {'terms': ['export quotas']})
    assert results == [(True, '标题含政策词 export quotas'), (False, '标题未提及所选政策词')]


@linux
@pytest.mark.parametrize('source', [
    'import math\n' + ALL,
    'def match(observation, params):\n    return True, str(observation)\n',
    'def match(observation, params):\n    return True, observation.title\n',
    'def match(observation, params):\n    return True, observation.get("title").format()\n',
    'def match(observation, params):\n    observation["title"] = "modified"\n    return True, "test"\n',
    'def match(observation, params):\n    return True\n',
    'def match(observation, params):\n    if observation["title"]:\n        return True, "命中"\n',
    'def match(observation, params):\n    while True:\n        return True, "命中"\n',
])
def test_registration_rejects_out_of_contract_source(source):
    with pytest.raises(ValueError):
        runner.validate_source(source)


@linux
def test_row_errors_do_not_hide_valid_ones_and_strict_call_reports_them():
    source = 'def match(observation, params):\n    return observation["title"].startswith("政策"), "政策测试"\n'
    records = [{'title': '政策发布'}, {}, {'title': '新闻'}]
    results = runner.evaluate_rows(source, records, {})
    assert results[0] == (True, '政策测试')
    assert results[1][0] is None and 'KeyError' in results[1][1]
    assert results[2] == (False, '政策测试')
    with pytest.raises(ValueError, match='KeyError'):
        runner.evaluate(source, records, {})


@linux
def test_missing_params_and_malformed_decisions_do_not_become_negative_matches():
    wrong_decision = 'def match(observation, params):\n    return "yes", "reason"\n'
    decision, message = runner.evaluate_rows(wrong_decision, [{}], {})[0]
    assert decision is None and '返回值' in message
    source = 'def match(observation, params):\n    return True, params["reason"]\n'
    assert runner.evaluate_rows(source, [{}], {'reason': ' '})[0][0] is None


@linux
def test_bounded_chunk_processing_preserves_order_and_result_count(monkeypatch):
    calls = []
    actual = runner._run

    def tracked(prefix, rows):
        calls.append(len(rows))
        assert len(prefix) + sum(map(len, rows)) + max(len(rows) - 1, 0) + 2 <= runner.MAX_BATCH_BYTES
        return actual(prefix, rows)

    monkeypatch.setattr(runner, '_run', tracked)
    rows = [{'title': str(i), 'unused': 'a' * 5000} for i in range(304)]
    source = 'def match(observation, params):\n    return True, observation["title"]\n'
    assert runner.evaluate(source, rows, {}) == [(True, str(i)) for i in range(len(rows))]
    assert len(calls) >= 2 and sum(calls) == len(rows)
    with pytest.raises(ValueError):
        runner.evaluate(ALL, [{'x': ' ' * runner.MAX_BATCH_BYTES}], {})


def test_filter_fails_closed_on_unsupported_platform_and_rejects_large_inputs(monkeypatch):
    monkeypatch.setattr(runner.sys, 'platform', 'win32')
    with pytest.raises(ValueError, match='Linux'):
        runner.validate_source(ALL)
    with pytest.raises(ValueError, match='16 KiB'):
        runner.validate_source(ALL + '#' * runner.MAX_SOURCE_BYTES)
    with pytest.raises(ValueError, match='2000'):
        runner.evaluate(ALL, [{}] * (runner.MAX_ROWS + 1), {})


@linux
def test_loop_and_concatenation_budgets_become_a_row_error():
    items = [{'title': '政策', 'tags': ['出口']}, {'title': 'x' * 40000, 'tags': ['出口']},
             {'title': '政策', 'tags': ['出口'] * 257}]
    source = """def match(observation, params):
    text = observation["title"] + observation["title"]
    for tag in observation["tags"]:
        if tag == "出口":
            return len(text) > 0, "出口"
    return False, "没有出口标签"
"""
    decisions = runner.evaluate_rows(source, items, {})
    assert decisions[0] == (True, '出口')
    assert decisions[1][0] is None and '65536' in decisions[1][1]
    assert decisions[2][0] is None and '256' in decisions[2][1]

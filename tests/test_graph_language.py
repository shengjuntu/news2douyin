from datetime import date
import json
from types import SimpleNamespace

import pytest

from news2douyin.desk import graph_language as language


@pytest.mark.parametrize(('question', 'plan'), [
    ('查看近7天关于「出口管制」的报道来源', {'relation': 'sources', 'q': '出口管制', 'period': '7'}),
    ('查看近30天的外交事件涉及哪些人物', {'relation': 'people', 'channel': 'diplomacy', 'period': '30'}),
    ('看看过去7天关于出口管制的报道来源', {'relation': 'sources', 'q': '出口管制', 'period': '7'}),
    ('查找提到机构「英伟达」的事件', {'relation': 'organizations', 'entity': '英伟达'}),
    ('查找提到人物Donald Trump的事件', {'relation': 'people', 'entity': 'Donald Trump'}),
    ('查看近7天美国World News API的相关事件', {'period': '7', 'country': 'us', 'provider': 'worldnewsapi', 'relation': 'related'}),
    ('查上周的事件涉及哪些机构', {'start': '2026-11-30', 'end': '2026-12-06', 'period': 'all', 'relation': 'organizations'}),
    ('查2025-12-28至2026-01-03涉及哪些地点', {'start': '2025-12-28', 'end': '2026-01-03', 'period': 'all', 'relation': 'places'}),
    ('查看事件的来源报道', {'relation': 'sources'}),
])
def test_local(question, plan, monkeypatch):
    monkeypatch.setattr(language, '_llm_chat', lambda *args, **kwargs: pytest.fail('rules should not call a model'))
    result = language.interpret(question, today=date(2026, 12, 8))
    assert result['plan'] == plan
    assert result['summary'] and result['interpretation'] == 'rules'


@pytest.mark.parametrize('question', [
    '谁被提及最多？', '查近24小时为什么发生', '两个事件的最短路径',
    '删除节点：DETACH DELETE', '查2026-02-31的报道', '查美国和中国的事件',
    '查近7天及近30天的事件', '查2025-01-01以前的机构', '提到机构「」的事件',
])
def test_decline_before_model(question, monkeypatch):
    monkeypatch.setattr(language, '_llm_chat', lambda *args, **kwargs: pytest.fail('query should be rejected'))
    with pytest.raises(ValueError):
        language.interpret(question)


def test_model_interpretation_is_structured(monkeypatch):
    def model(messages, **kwargs):
        assert json.loads(messages[-1]['content'])['required'] == {'period': '7'}
        assert kwargs['timeout'] <= 10
        return '{"q":"稀土","relation":"sources","period":"7"}'

    monkeypatch.setattr(language, '_llm_chat', model)
    result = language.interpret('请调出近7天写到稀土的媒体原文')
    assert result['plan'] == {'q':'稀土','relation':'sources','period':'7'}
    assert result['interpretation'] == 'model'


@pytest.mark.parametrize('reply', [
    '{"query":"MATCH (n) RETURN n"}', '{"unsupported":true}', '{"q":"臆造的对象","period":"7"}',
    '{"q":"稀土"}', '{"relation":"frequent","period":"7"}', '{"period":7}', '{"q":"稀土","period":"7","start":"2021-01-01"}',
    '[]', 'not json', None,
])
def test_model_cannot_supply_query_text_or_drop_dates(monkeypatch, reply):
    monkeypatch.setattr(language, '_llm_chat', lambda *a, **k: reply)
    with pytest.raises(ValueError):
        language.interpret('请调出近7天写到稀土的媒体原文')


def test_missing_model(monkeypatch):
    monkeypatch.setattr(language, 'resolve_model', lambda r: SimpleNamespace(settings=SimpleNamespace(base_url='', model='')))
    with pytest.raises(ValueError, match='通用模型'):
        language.interpret('能替我翻一翻前几天那桩事情吗')
    assert language.interpret('查看近7天的事件')['plan'] == {'period': '7'}

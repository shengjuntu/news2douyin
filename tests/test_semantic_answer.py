"""Explicit local QA must verify selection membership and exact source text."""
import json

import pytest
from sqlmodel import select

from news2douyin.semantic import answer
from news2douyin.semantic.models import ActionVector
from news2douyin.storage.models import ArticleVersion
from news2douyin.world_radar.index import index_rows
from test_causal_model_isolated import completion, Response, wire
from test_world_radar_developments import radar_db
from test_postgres_integration import postgres_url
from test_world_story_index import card


ORIGINAL = 'The port authority denied the claim that the docks had closed.'


@pytest.fixture
def sample(radar_db):
    index_rows(radar_db, [card('closed', raw='checked'), card('decoy', raw='decoy'),
                          card('headline', raw='nosnapshot')])
    for key, body in [('checked', ORIGINAL), ('decoy', 'UNSELECTED other dock closed.')]:
        doc = dict(title=key, url='https://example.com/' + key,
                   published_at='2026-02-07', content=body)
        radar_db.add(ArticleVersion(article_key=key, revision=1, content_hash=key, payload_json=json.dumps(doc)))
    radar_db.commit()
    actions = dict(radar_db.exec(select(ActionVector.progress_key, ActionVector.action_id)).all())
    return radar_db.get_bind(), actions


def model_answer(**kwargs):
    finding = {'text': '港务局否认码头关闭的说法。', 'stance': 'denied', 'citations': [{'id': 'S1', 'quote': ORIGINAL}]}
    return Response(completion({'findings': [dict(finding, **kwargs)]}))


def test_answer_only_sends_selected_body_to_primary_and_cites_version(sample, wire, monkeypatch):
    engine, keys = sample
    monkeypatch.setenv('OPENAI_BASE_URL', 'http://regular.test/v1')
    monkeypatch.setenv('MODEL', 'small-qa')
    monkeypatch.setenv('NEWS2DOUYIN_ATTRIBUTION_BASE_URL', 'https://other.invalid/v1')
    queue, calls, _ = wire
    queue.append(model_answer())
    result = answer.answer_selected(engine, '码头是否关闭？', [keys['closed']])
    assert result['state'] == 'answered' and result['evidence_count'] == 1
    finding, = result['findings']
    cite, = finding['citations']
    assert finding['stance'] == 'denied' and cite['action_id'] == keys['closed']
    assert cite['quote'] == ORIGINAL and cite['revision'] == 1 and cite['path'] == '/articles/checked?revision=1'
    assert cite['url'] == 'https://example.com/checked'
    url, request, _ = calls[0]
    payload = json.loads(request['data'])
    assert url == 'http://regular.test/v1/chat/completions' and payload['model'] == 'small-qa'
    user = payload['messages'][1]['content']
    assert ORIGINAL in user and 'UNSELECTED' not in user and 'https://example.com' not in user


def test_no_excerpt_or_unknown_action_never_calls_model(sample, wire):
    engine, keys = sample
    actual = answer.answer_selected(engine, '停航了吗？', [keys['headline']])
    assert actual['state'] == 'insufficient' and actual['evidence_count'] == 0
    with pytest.raises(KeyError):
        answer.answer_selected(engine, '停航了吗？', ['absent'])
    assert not wire[1]


@pytest.mark.parametrize('changes', [
    {'citations': [{'id': 'S2', 'quote': ORIGINAL}]},
    {'citations': [{'id': 'S1', 'quote': 'Port officials confirmed closure.'}]},
    {'text': '报道写道“已经停航三天”'},
    {'text': 'See https://fake.example'},
])
def test_unmatched_claims_cannot_be_published(changes):
    evidence = {'S1': {'id':'S1', 'excerpt': ORIGINAL, 'action_id':'test'}}
    base = dict(text='港方否认。', stance='denied', citations=[dict(id='S1', quote=ORIGINAL)])
    with pytest.raises(ValueError):
        answer._findings({'findings':[dict(base, **changes)]}, evidence)


def test_model_failure_and_background_only_have_explicit_outcome(sample, wire):
    engine, keys = sample
    wire[0].extend([Response({}, status=503), model_answer(stance='context', text='报道提供港务局的背景。')])
    call = lambda: answer.answer_selected(engine, '两国有何协议？', [keys['closed']])
    assert call()['state'] == 'unavailable'
    outcome = call()
    assert outcome['state'] == 'insufficient' and outcome['findings'][0]['citations']


def test_citation_shows_context_and_retains_a_denial_left_out_of_selected_clause():
    excerpt = 'A claim circulated. ' + ORIGINAL + ' Service continued the following morning.'
    evidence = {'S1': {'id':'S1', 'excerpt':excerpt, 'action_id':'selected'}}
    found, = answer._findings({'findings':[dict(text='码头已经关闭。', stance='reported',
                   citations=[dict(id='S1', quote='the docks had closed')])]}, evidence)
    assert found['stance'] == 'context' and '已经关闭' not in found['text']
    assert found['citations'][0]['quote'] == ORIGINAL
    assert found['citations'][0]['context'] == excerpt

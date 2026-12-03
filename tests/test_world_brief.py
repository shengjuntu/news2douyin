"""Check separate publication, provenance, date filtering and optional model output."""
from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlmodel import Session

from news2douyin.causal import model
from news2douyin.digest.models import DailyDigestIssue
from news2douyin.storage.models import ArticleVersion
from news2douyin.storage.utils import dumps
from news2douyin.world_radar import briefing
from news2douyin.world_radar.index import index_rows
from test_embedding_client import endpoint
from test_postgres_integration import postgres_url
from test_semantic_workflow import run_vectors, semantic_case, source_card


PATH = '/radar/world/brief'


def _archive(session, day, *, key, title, stage, country='cn', occurred=None, pinned=True):
    card = source_card(key, day, occurred=occurred)
    card.update(title=title, stage=stage, country=country, status='reviewed')
    ref = card['sources'][0]
    ref.update(title=title, excerpt=title + '，公告列明周五的服务安排。')
    if pinned:
        ref['path'] = '/articles/' + key + '?revision=1'
        session.add(ArticleVersion(article_key=key, revision=1, content_hash='frozen', payload_json=dumps(
            dict(title=title, url=ref['url'], content=ref['excerpt']))))
    return card


def test_world_brief_roundtrip(semantic_case, monkeypatch):
    app, day, _ = semantic_case
    monkeypatch.setenv('NEWS2DOUYIN_WORLD_BRIEF_AUTO_ENABLED', '0')
    selected = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    older = (date.fromisoformat(day) - timedelta(days=3)).isoformat()
    newer = day
    with Session(app.state.engine) as session:
        cards = [_archive(session, selected, key='main', title='港务局公布恢复货运', stage='恢复或解除'),
                 _archive(session, selected, key='old', title='历史报道不得落入今日重点', stage='已生效', occurred=older),
                 _archive(session, selected, key='planned', title='未来日期的安排', stage='宣布或拟议', occurred=newer),
                 _archive(session, selected, key='lead', title='仅索引中的日本港口线索', stage='暂停或中断', country='jp', pinned=False)]
        index_rows(session, cards)
        session.add(DailyDigestIssue(
            day=selected, status='ready',
            stats_json=dumps({'publication': {'kind': 'closed', 'revision': 1}}),
            items_json=dumps([{'key': 'published', 'title': '已发布的每日精选',
                               'source_kind': 'gkg', 'source_url': 'https://test.example/published'}])))
        session.commit()
    run_vectors(app)

    client = TestClient(app)
    assert '全球态势简报' in client.get('/radar/world', params={'day': selected}).text
    before = client.get('/api/radar/daily', params={'day': selected}).json()
    export_url = f'/api/radar/daily/{selected}/shortlist.md?revision=1'
    digest = client.get(export_url)
    assert digest.status_code == 200 and '已发布的每日精选' in digest.text
    assert '尚未生成' in client.get(PATH, params={'day': selected}).text
    assert client.post(PATH, data={'day': selected}, headers={'origin': 'https://external.example'}).status_code == 403
    response = client.post(PATH, data={'day': selected}, follow_redirects=False)
    assert response.status_code == 303, response.text
    first = response.headers['location']
    assert '已排队' in client.get(first).text
    status = '/api' + PATH + '/status'
    assert client.get(status, params={'day': selected}).json()['state'] == 'queued'
    assert client.get(PATH + '.md', params={'day': selected}).status_code == 404
    assert app.state.world_brief_worker.step()
    assert client.get(status, params={'day': selected}).json()['published_revision'] == 1
    html = client.get(first).text
    assert '港务局公布恢复货运' in html and '归档 r1' in html
    assert '历史报道不得落入今日重点' not in html
    assert '未来日期的安排' not in html
    assert '待核线索' in html and '仅索引中的日本港口线索' in html
    first_md = client.get(PATH + '.md', params={'day': selected, 'revision': 1})
    assert first_md.status_code == 200 and '港务局公布恢复货运' in first_md.text
    assert 'https://test.example/main' in first_md.text
    with Session(app.state.engine) as session:
        edition = briefing.read(session, selected)
        assert edition['embedding_count'] > 0
        assert edition['summary_state'] == 'extractive'
        asia = next(c for c in edition['coverage'] if c['region'] == '亚洲')
        assert (asia['dated'], asia['old'], asia['future']) == (2, 1, 1)
        assert all(c['readable'] for c in edition['highlights'])
        story = edition['highlights'][0]['story_href']
    assert '返回全球态势简报' in client.get(story).text

    monkeypatch.setenv('OPENAI_BASE_URL', 'http://127.0.0.1:9/v1')
    monkeypatch.setenv('MODEL', 'fixture')
    def summarize(settings, prompt, payload, *, tokens):
        source = payload['groups'][0][0]
        return {'findings': [{'text': '据港务局公告，货运已经恢复。', 'stance': 'attributed',
                              'citations': [{'id': source['id'], 'quote': source['excerpt']}]}]}
    monkeypatch.setattr(model, '_chat', summarize)
    assert client.post(PATH, data={'day': selected, 'use_model': 'true'}, follow_redirects=False).status_code == 303
    assert client.get(PATH + '.md', params={'day': selected}).content == first_md.content
    assert app.state.world_brief_worker.step()
    second = client.get(first)
    assert second.status_code == 200
    assert '据港务局公告，货运已经恢复。' in second.text
    assert '第 2 版' in second.text
    assert client.get(PATH + '.md', params={'day': selected, 'revision': 1}).content == first_md.content
    assert client.get('/api/radar/daily', params={'day': selected}).json() == before
    assert client.get(export_url).content == digest.content

    def bad_summary(*args, **kwargs):
        return {'findings': [{'text': '证据中没有的内容', 'stance': 'reported',
                              'citations': [{'id': 'S1', 'quote': '这段文字完全不在公告里'}]}]}
    monkeypatch.setattr(model, '_chat', bad_summary)
    assert client.post(PATH, data={'day': selected, 'use_model': 'true'}, follow_redirects=False).status_code == 303
    assert app.state.world_brief_worker.step()
    fallback = client.get(first)
    assert fallback.status_code == 200 and '模型摘要不可用' in fallback.text
    assert '证据中没有的内容' not in fallback.text and '归档 r1' in fallback.text


def test_semantic_diversity_preserves_a_new_stage():
    base = dict(action_id='a', story_id='shared', stage='暂停或中断', priority=8,
                region='亚洲', category='transport')
    double = {**base, 'action_id': 'b'}
    update = {**base, 'action_id': 'c', 'stage': '恢复或解除'}
    vectors = {key: briefing.np.array([1., 0.]) for key in ('a', 'b', 'c')}
    assert briefing._gain(update, [base], vectors) > briefing._gain(double, [base], vectors)

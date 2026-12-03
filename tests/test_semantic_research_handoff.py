from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from sqlmodel import Session, select

from news2douyin.digest.calendar import BEIJING
from news2douyin.research import semantic_dispatch, service
from news2douyin.research.models import ResearchCase, ResearchRun
from news2douyin.research.runtime import ResearchRuntime
from news2douyin.research.config import SettingsStore
from news2douyin.storage.articles import record_version
from news2douyin.storage.db import init_db, make_engine
from news2douyin.storage.models import Article
from news2douyin.world_radar.index import index_rows
from news2douyin.world_radar.models import WorldProgress
from test_postgres_integration import postgres_url
from test_research import FakeRunDesk, research, rpc, value
from test_semantic_workflow import source_card


@pytest.fixture(params=['sqlite','postgres'])
def selection(request, tmp_path):
    url = request.getfixturevalue('postgres_url') if request.param == 'postgres' else f'sqlite:///{tmp_path}/s.db'
    engine = make_engine(url)
    init_db(engine)
    service.initialize(engine)
    settings = SettingsStore(tmp_path)
    fake = FakeRunDesk()
    runtime = ResearchRuntime(engine, settings, client_factory=lambda _: fake)
    day = datetime.now(BEIJING).date().isoformat()
    with Session(engine) as s:
        card = source_card('port-2', day)
        article = Article(article_key='port-notice', title='港务局通告', url='https://port.example/notice',
            content='港务局周四发布公告，自午夜起恢复通航。', raw_json='{"content_kind":"text"}')
        s.add(article)
        s.flush()
        record_version(s, article)
        card['sources'].append(dict(url=article.url, path='/articles/port-notice?revision=1',
            title=article.title, excerpt=article.content))
        index_rows(s, [card])
        key = s.exec(select(WorldProgress.action_id)).one()
        s.commit()
    yield engine, runtime, fake, dict(query='哪些船舶已经恢复通航？', action_ids=[key], anchor_id=key,
                                      start_day=day, end_day=day, request_id='map-request-1')
    engine.dispose()


def test_handoff_keeps_frozen_material_and_reuses_final_or_unconfigured_case(selection):
    engine, runtime, fake, args = selection
    first = semantic_dispatch.start(engine, runtime, **args)
    assert first['status'] == 'draft' and first['error'] and not fake.calls
    with Session(engine) as s:
        detail = service.detail(s, first['case_id'])
        context = detail['strategy']['semantic_selection']
        assert context['action_ids'] == args['action_ids'] and context['query'] == args['query']
        assert (context['start_day'],context['end_day']) == (args['start_day'],args['end_day'])
        assert context['items'][0]['progress_key'] == 'port-2'
        cited = next(item for item in detail['sources'] if item['kind'] == 'semantic_excerpt')
        assert cited['provenance']['revision'] == 1
        assert any(item['kind'] == 'search_snippet' for item in detail['sources'])
        assert {item['source_id'] for item in detail['sources']} == {
            source['source_id'] for source in context['items'][0]['sources']}
        # Retain the originally examined version on retry.
        article = s.exec(select(Article).where(Article.article_key == 'port-notice')).one()
        article.content = '后续调整'
        record_version(s, article)
        s.commit()
    runtime.settings.write({**runtime.settings.get(), 'instance_id':'instance-research',
                            'workspace_id':'workspace-research', 'runtime_mode':'local'})
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: semantic_dispatch.start(engine, runtime, **args), range(2)))
    assert len({reply['run_id'] for reply in replies}) == 1
    run_id = replies[0]['run_id']
    assert run_id and replies[0]['case_id'] == first['case_id']
    assert not fake.calls  # Enqueue is durable. Only the standard research worker dispatches.
    with Session(engine) as s:
        row = s.get(ResearchRun, run_id)
        row.status = 'completed'
        s.add(row)
        s.commit()
    reopened = semantic_dispatch.start(engine, runtime, **{**args, 'request_id': 'new-click-2'})
    assert reopened['status'] == 'completed' and reopened['run_id'] == run_id
    assert reopened['path'] == '/research/' + first['case_id']
    with Session(engine) as s:
        assert len(s.exec(select(ResearchRun)).all()) == len(s.exec(select(ResearchCase)).all()) == 1


def test_unknown_or_changed_selection_does_not_reuse_wrong_case(selection):
    engine, runtime, _, args = selection
    with pytest.raises(KeyError):
        semantic_dispatch.start(engine, runtime, **{**args,'action_ids':['unknown']})
    with Session(engine) as s:
        assert s.exec(select(ResearchCase)).first() is None
    a = semantic_dispatch.start(engine,runtime,**args)
    b = semantic_dispatch.start(engine,runtime,**{**args,'query':'新的问题'})
    assert a['case_id'] != b['case_id']
    c = semantic_dispatch.start(engine,runtime,**args,search_query='港口交通')
    assert c['case_id'] not in {a['case_id'], b['case_id']}


def test_full_selection_reaches_rundesk_and_mcp(research):
    app, client, fake = research
    assert client.post('/api/research/setup').status_code == 200
    day = datetime.now(BEIJING).date().isoformat()
    with Session(app.state.engine) as session:
        cards = []
        for action in range(8):
            card = source_card(f'port-{action}', day)
            card['sources'] = [dict(url=f'https://port.example/{action}/{j}', title=f'通告 {action}-{j}',
                                     excerpt=f'待查的航运消息 {action}-{j}') for j in range(9)]
            cards.append(card)
        index_rows(session, cards)
        keys = list(session.exec(select(WorldProgress.action_id)))
        session.commit()
    args = dict(query='比较这些港口的运输安排', action_ids=keys, start_day=day, end_day=day,
                request_id='map-selection-http', anchor_id=keys[0], search_query='船舶通行受限')
    result = semantic_dispatch.start(app.state.engine, app.state.research, **args)
    app.state.research.dispatch(result['run_id'])
    turns = [body['text'] for _, path, body, _ in fake.calls if path.endswith('/turns')]
    assert len(turns) == 1 and args['query'] in turns[0] and args['search_query'] in turns[0]
    assert len(turns[0]) < 6000
    run = {'run_id': result['run_id']}
    packet = value(rpc(research, 'research_get_case', run))
    assert packet['strategy']['semantic_selection']['search_query'] == args['search_query']
    selected = packet['strategy']['semantic_selection']['items']
    assert len(selected) == 8 and len(packet['sources']) == 64
    for item in selected:
        assert item['action_id'] in turns[0] and item['sources_more'] and len(item['sources']) == 8
        assert all(ref['source_id'] in turns[0] for ref in item['sources'])
    last_source = selected[-1]['sources'][-1]['source_id']
    page = value(rpc(research, 'research_read_source', dict(run, source_id=last_source)))
    assert page['kind'] == 'search_snippet' and page['paragraphs'][0]['text'].startswith('待查的航运消息')
    invalid = rpc(research, 'research_save_claim', dict(run, text='已恢复通航', kind='fact', evidence=[
        dict(source_id=last_source, paragraph_id='P1', quote=page['paragraphs'][0]['text'])]))
    assert invalid['isError']

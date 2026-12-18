"""Rendering contracts for the small natural-language topic entry."""
import json
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader, select_autoescape


TEMPLATES = Path(__file__).parents[1] / 'src/news2douyin/server/templates'


def render(**values):
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(['html']))
    env.filters['urlencode'] = lambda value: value
    env.filters['local_ts'] = lambda value, _zone: value[:10]
    context = dict(w=None, data={}, watches=[], counts={}, presets=[], seed='', seed_title='',
        indexing=0, graph_error='', graph_enabled=False, knowledge={'state':'unconfigured'},
        active='focus', intent_definition=None, tracking={}, changes=[], items=[], offset=0,
        total=0, reviews=[], branches=[], tags={}, order='recent', branch='', timeline=[],
        excluded=[], candidate_dates=[], action_labels={}, points=[], point_history=[],
        point_material={}, questions=[], summaries=[], content_tasks=[], paging='', back='/focus',
        focus_script_version='0123456789abcdef')
    context.update(values)
    return env.get_template('desk_focus.html').render(**context)


def test_new_topic_default_is_description_and_manual_editor_starts_closed():
    page = render()
    assert '<h1>我的专题</h1>' in page and '新建专题' in page
    assert 'id="topic-description"' in page and 'id="topic-generate"' in page
    assert 'id="topic-preview" hidden' in page
    assert 'id="desk-editor" class="card focus-manual"' in page
    assert 'id="desk-editor" class="card focus-manual" open' not in page
    assert page.count('data-topic-example=') == 4
    assert 'src="/research-assets/focus.js?v=0123456789abcdef" defer' in page
    assert 'maxlength="4000"' in page


def test_existing_topic_retains_material_timeline_research_and_escaped_description():
    watch = SimpleNamespace(key='w_example',name='军援变化',kind='长期事件',scope='主题',dimensions='',
        exclude='',question='历史背景？',enabled=True,auto_research=False,review_days=7,
        next_review='',version=1)
    description = '</textarea><script>bad()</script>'
    context = dict(w=watch,data=vars(watch),watches=[watch],intent_definition={
        'description':description,'spec':{'name':'军援变化','entities':[],'relations':[]},'method':'model'})
    page = render(**context)
    assert '/workbench/new?watch=w_example' in page and '新建研究项目' in page and '查看相关知识' in page
    assert description not in page
    assert '&lt;/textarea&gt;&lt;script&gt;bad()&lt;/script&gt;' in page
    assert 'id="focus-form"' not in page  # One source of truth for natural-language scopes.
    assert 'id="focus-options"' in page and 'id="focus-tracking"' in page
    assert 'id="tracking-refresh" hidden' in page
    assert '近期进展与来源' in page and 'name="day"' in page
    assert '事件时间线' not in page and '连接 Agent' in page
    assert '暂无匹配材料' in page and '删除焦点' in page
    archive = render(focus_view='archive', **context)
    assert '事件时间线' in archive and '长期问题与深度研究' in archive and '研究档案' in archive
    assert 'id="topic-edit-graph"' in archive and '/mcp/focus' in archive
    assert 'summary-run' not in archive


def test_config_round_trips_model_text_without_script_termination():
    value = '</script><img src=x onerror=alert(1)>'
    page = render(intent_definition={'description':value,'spec':{'name':value},'method':'rules'})
    config = page.split('<script id="focus-config" type="application/json">',1)[1].split('</script>',1)[0]
    payload = json.loads(config)
    assert payload['definition']['spec']['name'] == value
    assert '</script>' not in config



def test_materials_keep_reasons_in_closed_details_in_both_modes():
    watch = SimpleNamespace(key='w_example',name='军援变化', kind='长期事件', question='援助历史？',
        enabled=True, auto_research=False, next_review='', version=1, review_days=7, scope='军援',
        dimensions='', exclude='')
    event = SimpleNamespace(key='e_example', title='公开声明', seen='2026-11-19T14:00:00Z',
        evidence='旧证据标签', band='旧全局级别')
    context = dict(w=watch, data=vars(watch), items=[(event, '人工关联')], tags={event.key:'军援'})
    definition = {'description':'军援变化','spec':{'name':watch.name},'method':'model'}
    for value in (None, definition):
        page = render(intent_definition=value, **context)
        card = page.split('<article class="desk-pane">',1)[1].split('</article>',1)[0]
        visible, evidence = card.split('<details class="focus-decision"',1)
        assert '公开声明' in visible and '2026-11-19</time>' in visible
        assert '人工关联' not in visible and '<summary>查看收录依据</summary>' in evidence
        assert '人工关联' in evidence and ' open' not in evidence.split('>',1)[0]
        assert '旧证据标签' not in card and '旧全局级别' not in card
        assert 'data-check=' not in card and 'data-hide="e_example"' in card


def test_focus_page_filters_adopted_events_by_either_calendar_basis(tmp_path):
    from fastapi.testclient import TestClient
    from sqlmodel import Session

    from news2douyin.desk.models import RadarEntry, Watch, WatchEvent
    from news2douyin.server.app import create_app
    from news2douyin.storage.models import Event, EventMoment

    app = create_app(db_url=f'sqlite:///{tmp_path / "desk.db"}', storage_root=str(tmp_path))
    try:
        with Session(app.state.engine) as session:
            session.add(Watch(key='w_example', name='交通运行', kind='长期事件', scope='公交'))
            for key, title, seen in (
                ('bus', '恢复巴士路线', '2026-11-18T16:10:00Z'),
                ('train', '更改列车时刻', '2026-11-18T15:10:00Z'),
            ):
                session.add(Event(event_key=key, event_title=title))
                session.add(RadarEntry(key=key, title=title, seen=seen, priority=1, band='', reason='',
                    evidence='', headings='', material='', sources='[]', geography='[]'))
                session.add(WatchEvent(watch='w_example', event=key, choice='include', branch='交通'))
            session.add(EventMoment(moment_key='bus-1', event_key='bus', title='恢复巴士路线',
                time_kind='occurred', date_start='2026-11-17', reviewed=True))
            session.add(EventMoment(moment_key='train-1', event_key='train', title='更改列车时刻',
                time_kind='occurred', date_start='2026-11-17', reviewed=False))
            session.commit()
        client = TestClient(app)  # Exclude workers that refresh the fixture's index timestamps.
        try:
            url = '/focus/w_example'
            observed = client.get(url, params={'day':'2026-11-19', 'branch':'交通'})
            occurred = client.get(url, params={'day':'2026-11-17', 'date_basis':'occurred'})
            for response in (observed, occurred):
                assert response.status_code == 200
                assert '恢复巴士路线' in response.text and '更改列车时刻' not in response.text
            assert '最近收录 2026-11-19 00:10' in observed.text
            assert client.get(url, params={'day':'2026-02-31'}).status_code == 422
            assert '更改列车时刻' in client.get(url).text
        finally:
            client.close()
    finally:
        app.state.engine.dispose()

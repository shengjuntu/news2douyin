from contextlib import closing
from sqlalchemy import inspect
from sqlmodel import Session, select

from news2douyin.research.models import ResearchCase, ResearchRun, ResearchSource
from news2douyin.storage.models import Article
from news2douyin.workbench import service as work
from test_content_foundation import report_fixture
from test_postgres_integration import postgres_url
from test_research import research


def check_lifecycle(app, client):
    selection = client.post('/api/workbench', json=dict(request_id='archive-workbench', title='原始选题', articles=['seed'])).json()
    key = selection['key']
    report_fixture(app, key)
    case_id = 'case_fixture'
    base = '/api/research/cases/' + case_id

    def change(action, version, **kwargs):
        return client.post(base + '/archive', json=dict(action=action, version=version), **kwargs)

    selection_page = client.get('/workbench').text
    assert '研究工作台' in selection_page and '原始选题' in selection_page
    assert all('view=' + stage not in selection_page for stage in ('creation', 'works', 'history'))
    active_page = '/workbench?view=research'
    trash_page = '/workbench?view=trash'
    assert 'Aid research' in client.get(active_page).text
    assert 'Aid research' not in client.get(trash_page).text
    assert 'id="archive-research"' in client.get('/research/' + case_id).text
    assert change('purge', 0).status_code == 409
    assert change('archive', 0, headers={'Origin': 'https://foreign.example'}).status_code == 403
    with Session(app.state.engine) as session:
        run = ResearchRun(run_id='run_fixture', case_id=case_id, status='queued')
        session.add(run)
        session.commit()
    assert change('archive', 0).status_code == 409
    with Session(app.state.engine) as session:
        run = session.get(ResearchRun, 'run_fixture')
        run.status = 'succeeded'
        session.add(run)
        session.commit()
    report_url = base + '/reports/report_fixture/download'
    original = client.get(report_url)
    assert original.status_code == 200
    assert change('archive', 0).json()['version'] == 1
    assert 'Aid research' not in client.get(active_page).text
    assert 'Aid research' in client.get(trash_page).text
    assert client.get('/research/' + case_id, follow_redirects=False).headers['location'] == trash_page
    assert client.get('/api/workbench/' + key).json()['cases'] == []
    assert client.post(base + '/start', json={}).status_code == 409
    assert change('restore', 0).status_code == 409
    assert change('restore', 1).json()['version'] == 2
    assert client.get(report_url).content == original.content
    assert 'Aid research' in client.get(active_page).text
    assert change('archive', 2).json()['version'] == 3
    assert change('purge', 1).status_code == 409
    assert change('purge', 3).status_code == 200
    assert 'Aid research' not in client.get(trash_page).text
    assert client.get(base).status_code == client.get(report_url).status_code == 404
    assert client.get('/workbench/' + key + '/selection').status_code == 200
    assert client.get('/api/workbench/' + key).json()['sources'] == selection['sources']
    with Session(app.state.engine) as session:
        assert session.get(ResearchCase, case_id) is None
        assert session.get(ResearchRun, 'run_fixture') is None
        assert session.get(ResearchSource, 'source_1') is None
        topic = work.require(session, key)[1]
        assert session.exec(select(Article).where(Article.article_key == 'seed')).first() is not None
        assert topic.title == '原始选题'
        assert client.post('/api/research/cases/' + topic.case_id + '/archive',
                           json={'action': 'archive', 'version': 0}).status_code == 409


def test_research_archive_recovery_and_purge(research):
    app, client, _ = research
    check_lifecycle(app, client)


def test_research_archive_postgres_upgrade(postgres_url, tmp_path):
    from fastapi.testclient import TestClient
    from news2douyin.research.models import ResearchCaseTrash
    from news2douyin.server.app import create_app

    app = create_app(db_url=postgres_url, storage_root=str(tmp_path / 'runs'))
    table = ResearchCaseTrash.__table__
    table.drop(app.state.engine)
    assert not inspect(app.state.engine).has_table(table.name)
    app.state.engine.dispose()
    app = create_app(db_url=postgres_url, storage_root=str(tmp_path / 'runs'))
    assert inspect(app.state.engine).has_table(table.name)
    with closing(TestClient(app)) as client:
        with Session(app.state.engine) as session:
            session.add(Article(article_key='seed', title='A saved report'))
            session.commit()
        check_lifecycle(app, client)
    app.state.engine.dispose()

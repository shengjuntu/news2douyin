from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

from news2douyin.desk.focus_models import FocusLeadAdmission
from news2douyin.digest.models import DailyDigestIssue
from news2douyin.intake.models import FeedState
from news2douyin.server import operations
from news2douyin.server.app import create_app


def application(tmp_path):
    return create_app(db_url=f'sqlite:///{tmp_path}/ops.db', storage_root=str(tmp_path/'storage'))


def test_local_snapshot_has_bounded_queries_distinct_output_and_heartbeat(tmp_path, monkeypatch):
    app = application(tmp_path)
    from news2douyin.llm import settings
    monkeypatch.setattr(settings, 'probe_endpoint', lambda **kwargs: (_ for _ in ()).throw(AssertionError('network')))
    app.state.desk.focus_scan_pulse.begin()
    app.state.desk.focus_scan_pulse.finish(False)
    with Session(app.state.engine) as db:
        db.merge(FeedState(key='gkg_english', latest_available='20261204080000', last_complete='20261204073000',
                         next_batch='20261204074500'))
        db.add(DailyDigestIssue(day='2026-12-04', status='ready', generated_at='2026-12-04T08:01:00Z',
                                items_json='DO_NOT_LOAD_PAYLOAD'))
        db.add(FocusLeadAdmission(lead='l1', watch='demo', state='admitted', scope_version=1,
                                  observed_at='2026-12-04T07:00:00Z', updated='2026-12-04T08:20:00Z'))
        db.commit()
    statements = []
    event.listen(app.state.engine, 'before_cursor_execute', lambda c, cur, stmt, p, ctx, many: statements.append(stmt.lower()))
    client = TestClient(app)
    response = client.get('/api/admin/operations')
    assert response.status_code == 200
    groups = response.json()['groups']
    assert not any(g['unavailable'] for g in groups)
    rows = {r['key']: r for g in groups for r in g['rows']}
    assert {'digest_worker', 'causal', 'finance_worker', 'focus_admission_loop', 'history_archive', 'focus_history_loop'} <= rows.keys()
    assert rows['focus_lead_loop']['heartbeat'] and rows['focus_lead_loop']['output'] == ''
    assert rows['focus_admission_loop']['output'] == '2026-12-04T08:20:00Z'
    assert rows['focus_admission_loop']['url'] == '/focus/demo/updates'
    assert rows['digest_worker']['output'] == '2026-12-04T08:01:00Z'
    english = rows['intake']['streams'][0]
    assert len(rows['intake']['streams']) == 6
    assert english['lag_minutes'] == 30
    assert all(field not in ' '.join(statements) for field in
               ('items_json', ' from article ', ' from event ', 'focuseventgraph.snapshot', 'actionvector.embedding'))
    count = len(statements)
    page = client.get('/admin')
    assert page.status_code == 200 and '后台运行概览' in page.text
    assert '候选报道扫描' in page.text and 'DO_NOT_LOAD_PAYLOAD' not in page.text
    assert len(statements) == count


def test_partial_telemetry_preserves_other_sections(tmp_path, monkeypatch):
    app = application(tmp_path)

    def failure(*_args):
        raise OperationalError('secret-in-sql', {}, Exception('password=never-show'))

    monkeypatch.setattr(operations, '_focus', failure)
    response = TestClient(app).get('/api/admin/operations')
    assert response.status_code == 200 and 'never-show' not in response.text and 'secret-in-sql' not in response.text
    groups = response.json()['groups']
    assert [g['key'] for g in groups if g['unavailable']] == ['focus']
    assert len(groups) == 5

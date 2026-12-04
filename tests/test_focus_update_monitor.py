from datetime import timedelta
import json

from fastapi.testclient import TestClient
from sqlalchemy import event as sql_event
from sqlmodel import Session

from news2douyin.candidates import service as candidates
from news2douyin.desk import focus_leads, focus_monitor, focus_previews
from news2douyin.desk.models import Watch
from news2douyin.intake.fetch_diagnostics import IntakeFetchDiagnostic
from news2douyin.intake.models import FeedState
from news2douyin.intake.projection import IntakeProjectionCounter
from news2douyin.selection.source_models import SourcePreview, SourcePreviewJob
from news2douyin.server.app import create_app
from news2douyin.storage.articles import identity_key
from test_focus_leads import ARRIVED, cursor
from test_focus_preview_refresh import _add_event
from sql_readonly_audit import is_read_only_execution

STAMP = focus_leads._timestamp


def test_scan_separates_no_anchor_rule_rejection_and_new_lead(engine, tmp_path):
    with Session(engine) as session:
        watches = [
            Watch(key='track', name='关税', kind='长期事件', scope='tariff'),
            Watch(key='limited', name='航空关税', kind='长期事件', scope='tariff', dimensions='aviation'),
            Watch(key='unrelated', name='火山', kind='长期事件', scope='volcano'),
        ]
        session.add_all(watches)
        cursor(session, watches)
        candidates.record_reports(session, [dict(url='https://wire.example/tariff', title='New tariff announced',
            content='The tariff takes effect on Tuesday.')], provider='worldnewsapi', batch='report',
            observed_at=STAMP(ARRIVED))
        session.commit()
    assert focus_leads.scan_step(engine, tmp_path, now=ARRIVED + timedelta(minutes=1))
    with Session(engine) as session:
        scan = focus_monitor.read_meta(session, focus_monitor.SCAN)
    assert scan['counts']['collected_emitted'] == scan['counts']['evaluated'] == 1
    assert scan['focus']['track']['inserted'] == 1
    assert scan['focus']['limited']['anchors'] == 1
    assert scan['focus']['limited']['matched'] == 0
    assert scan['focus']['unrelated']['anchors'] == 0
    assert focus_leads.scan_step(engine, tmp_path, now=ARRIVED + timedelta(minutes=2))
    with Session(engine) as session:
        state = focus_monitor.read_meta(session, focus_monitor.SCAN)['focus']['track']
        assert state['matched'] == 1 and state['inserted'] == 0
        assert state['last_inserted_at'] == scan['at']
    for offset in (3, 4):
        assert focus_leads.scan_step(engine, tmp_path, now=ARRIVED + timedelta(minutes=offset))
    with Session(engine) as session:
        scan = focus_monitor.read_meta(session, focus_monitor.SCAN)
    assert scan['counts']['collected_emitted'] == 0
    assert scan['last_input_counts']['collected_emitted'] == 1
    assert scan['focus']['track']['last_input']['matched'] == 1


def test_diagnostics_show_receiving_preview_linking_and_focus_distinctly(tmp_path):
    app = create_app(db_url=f'sqlite:///{tmp_path / "focus-status.db"}', storage_root=tmp_path)
    engine = app.state.engine
    at = STAMP(ARRIVED)
    feed = 'events_english'
    linked, unlinked = 'https://wire.example/tariffs', 'https://wire.example/other-tariffs'
    with Session(engine) as session:
        session.add(Watch(key='track', name='关税', kind='长期事件', scope='tariff'))
        _add_event(session, source=linked)
        for url in (linked, unlinked):
            session.add(SourcePreview(key=identity_key({'url': url}), source_url=url,
                title='New tariff announced', excerpt='Details follow.', fetched_at=at))
        session.add(SourcePreviewJob(key='failed-preview', source_url='https://wire.example/private',
            state='unavailable', error='HTTP 403 unexpected secret string', error_kind='http_error', updated_at=at))
        feedstate = session.get(FeedState, feed) or FeedState(key=feed)
        feedstate.latest_available = '20261119060000'
        feedstate.last_complete = '20261119054500'
        session.add(feedstate)
        session.add(IntakeFetchDiagnostic(feed=feed, detail_json=json.dumps(
            dict(status='failed', phase='archive', error_kind='rate_limited', http_status=429,
                 request_url='https://example.com/?secret=token', attempted_at=at))))
        session.add(IntakeProjectionCounter(key=feed, last_chunk_json=json.dumps(dict(
            stamp='20220223043000', at=at, priority='history', latest_processed_stamp='20261119053000',
            latest_completed_stamp='20261119051500'))))
        session.add(IntakeProjectionCounter(key='gkg_english', last_chunk_json=json.dumps(
            dict(stamp='20261119050000', at=at))))
        session.commit()
    assert focus_previews.step(engine, now=ARRIVED + timedelta(minutes=10))
    pulse = app.state.desk.focus_preview_pulse
    pulse.begin()
    pulse.phase('build_indexes')
    pulse.fail(RuntimeError('must not expose this message'))
    statements = []

    def sql(_connection, _cursor, statement, parameters, context, _executemany):
        statements.append(is_read_only_execution(statement, context))

    sql_event.listen(engine, 'before_cursor_execute', sql)
    try:
        client = TestClient(app)
        response = client.get('/api/focus/track/updates')
        assert response.status_code == 200 and 'no-store' in response.headers['cache-control']
        assert all(secret not in response.text for secret in ('unexpected secret', 'secret=token', 'must not expose'))
        data = response.json()
        assert data['focus']['latest_lead'] == at
        assert data['focus']['latest_event'] is None
        preview = data['preview']
        assert preview['counts']['previews'] == 2
        assert preview['counts']['linked_preview'] == preview['counts']['unlinked_preview'] == 1
        assert preview['focus']['inserted'] == 1
        assert preview['worker']['phase'] == 'build_indexes'
        assert preview['worker']['error'] == 'RuntimeError'
        result = next(row for row in data['intake']['feeds'] if row['feed'] == feed)
        assert result['fetch']['http_status'] == 429
        assert result['archived'] == '20261119054500' and result['projection']['stamp'] == '20220223043000'
        assert result['projection']['latest_processed_stamp'] == '20261119053000'
        assert result['projection']['latest_completed_stamp'] == '20261119051500'
        legacy = next(row for row in data['intake']['feeds'] if row['feed'] == 'gkg_english')
        assert legacy['projection']['stamp'] == '20261119050000' and legacy['projection']['latest_processed_stamp'] == ''
        assert data['source_preview']['latest_failure']['http_status'] == 403
        page = client.get('/focus/track/updates')
        assert page.status_code == 200
        assert '2026-11-19 13:45' in page.text and '未关联 1 条' in page.text and 'HTTP 403' in page.text
        assert '已推进的最新批次' in page.text and '2026-11-19 13:30' in page.text
        assert '本轮处理' in page.text and '2022-02-23 12:30' in page.text and ' · 历史补档' in page.text
        assert '更新诊断' in client.get('/focus/track?view=leads').text
        assert client.get('/api/focus/missing/updates').status_code == 404
        assert statements and all(statements)
        client.close()
    finally:
        sql_event.remove(engine, 'before_cursor_execute', sql)
        engine.dispose()

"""The export edition only takes evidence actually returned by an opted-in mission."""
import json

from sqlmodel import Session

from news2douyin.desk.models import Watch
from news2douyin.desk.service import automatic_reviews_enabled
from news2douyin.export_weekly.research_events import weekly_findings
from news2douyin.research.models import ResearchReport, ResearchRun, ResearchSource
from news2douyin.standing.action_models import StandingAction
from news2douyin.standing.models import StandingMission
from test_export_weekly import desk, postgres_url  # noqa: F401


def test_research_receipt_is_scoped_by_mission_source_and_publication_cutoff(desk):
    app, _ = desk
    first, cutoff = '2026-12-05T10:00:00Z', '2026-12-12T10:00:00Z'
    with Session(app.state.engine) as session:
        watch = Watch(key='watch-export', name='出口观察', kind='议题', scope='出口', auto_research=True)
        mission = StandingMission(key=watch.key, question='管制清单的修订何时生效？',
                                 source='mofcom', condition='出口', due_at=first)
        session.add(watch)
        session.add(mission)
        session.commit()
        assert not automatic_reviews_enabled(session, watch)
        run = ResearchRun(run_id='rr-1', case_id='rc-1', status='completed', finished_at=first)
        source = ResearchSource(source_id='source-1', case_id=run.case_id, title='许可通知',
                                url='https://example.com/notice', kind='official_watch_snapshot',
                                content_hash='notice-version', paragraphs_json='[]')
        report = ResearchReport(report_id='report-1', case_id=run.case_id, run_id=run.run_id, version=1,
                                title='许可变动', sections_json='[{"body":"未确认的市场推测"}]',
                                gaps_json='["清单生效日期待核"]', completeness='partial',
                                created_at=first, content_hash='report-version')
        cited = dict(report_id=report.report_id, source_id=source.source_id, paragraph_id='p1',
                     quote='商品纳入出口许可证管理')
        action = StandingAction(key='action-1', mission_key=watch.key, epoch=1, action_id='host-action',
                                kind='investigate', state='delivered', case_id=run.case_id, run_id=run.run_id,
                                report_id=report.report_id, updated_at=first,
                                result_json=json.dumps(dict(judgment='许可通知已经公布', evidence=[cited])))
        session.add_all([run, source, report, action])
        session.commit()
        assert not weekly_findings(session, first, cutoff)
        mission.include_in_export_weekly = True
        session.add(mission)
        session.commit()
        finding, = weekly_findings(session, first, cutoff)
        assert finding['summary'] == '许可通知已经公布'
        assert finding['gaps'] == ['清单生效日期待核']
        assert finding['references'][0]['version'] == 'notice-version'
        assert finding['references'][0]['paragraph_id'] == 'p1'
        assert finding['references'][0]['quote'] == cited['quote']
        action.updated_at = cutoff
        session.add(action)
        session.commit()
        assert not weekly_findings(session, first, cutoff)
        assert weekly_findings(session, cutoff, '2026-12-19T10:00:00Z')
        action.result_json = '{}'
        mission.enabled = False
        session.add_all([action, mission])
        session.commit()
        assert not weekly_findings(session, cutoff, '2026-12-19T10:00:00Z')
        assert automatic_reviews_enabled(session, watch)

"""Normal intake → local research → remote acknowledgement → weekly output."""
import hashlib

from sqlmodel import Session, select

from news2douyin.export_weekly.research_events import TradeEventResearch, TradeResearchEventWorker, weekly_findings
from news2douyin.flow import service as flow
from news2douyin.flow.models import FlowDelivery, FlowObservation
from news2douyin.research.models import ResearchRun, ResearchReport
from news2douyin.trade_review import observations
from test_research import research  # noqa: F401
from test_postgres_integration import postgres_url  # noqa: F401
from test_trade_review_observations import amount, at, bind, ledger_db, payload  # noqa: F401


def publish(engine, **overrides):
    data = dict(kind='policy_notice', source='mofcom', subject_id='notice-123', version='v1',
                title='商务部发布出口管制公告', evidence_ref='gov:v1', url='https://example.com/notice')
    with Session(engine) as session:
        flow.ensure_defaults(session)
        obs = flow.publish(session, **{**data, **overrides})
        session.commit()
        return obs.id


def state(engine):
    with Session(engine) as session:
        return [(d.state, d.received_at) for d in session.exec(select(FlowDelivery).order_by(FlowDelivery.id))]


def test_repeated_delivery_resume_and_weekly_report(research):
    app, client, fake = research
    engine = app.state.engine
    worker = TradeResearchEventWorker(engine, app.state.research)
    assert publish(engine) == publish(engine)
    worker.step(10)
    assert state(engine) == [('waiting_configuration', '')] and not fake.calls
    assert client.post('/api/research/setup').is_success
    worker.step(100)
    assert state(engine) == [('queued', '')]
    with Session(engine) as s:
        item = s.exec(select(TradeEventResearch)).one()
        case_id, run_id = item.case_id, item.run_id
        assert item.matter_id == 'policy:' + hashlib.sha256(b'notice-123').hexdigest()[:40]
    app.state.research.dispatch(run_id)
    worker.step(125)
    assert state(engine)[0][0] == 'accepted' and state(engine)[0][1]
    publish(engine, kind='policy_attachment', title='附件一：适用目录', version='v2', evidence_ref='gov:v2')
    worker.step(126)
    assert state(engine)[1][0] == 'queued'
    # Existing MCP writes a saved, explicitly partial report and RunDesk ends the turn.
    with Session(engine) as s:
        run = s.get(ResearchRun, run_id)
        s.add(ResearchReport(report_id='report_test', case_id=case_id, run_id=run_id, version=1,
            title='关税跟踪', sections_json='[{"body":"等待适用范围","claim_ids":[]}]', gaps_json='["待查清单"]',
            completeness='partial', content_hash='x'))
        fake.sessions[run.session_id]['status'] = 'idle'
        s.commit()
    app.state.research.sync(run_id)
    worker.step(150)
    worker.step(152)
    worker.step(170)
    with Session(engine) as s:
        jobs = s.exec(select(TradeEventResearch).order_by(TradeEventResearch.delivery_id)).all()
        assert [j.case_id for j in jobs] == [case_id, case_id]
        assert s.get(ResearchRun, jobs[1].run_id)
        assert len(s.exec(select(ResearchRun)).all()) == 2
        findings = weekly_findings(s, '2000-01-01T00:00:00Z', '2100-01-01T00:00:00Z')
        assert len(findings) == 1
        assert findings[0]['report_id'] == 'report_test' and findings[0]['gaps'] == ['待查清单']
        assert findings[0]['references'][0]['evidence_ref'] == 'gov:v1'


def test_syndication_dedup_without_losing_changed_evidence(research):
    app, *_ = research
    engine = app.state.engine
    title = 'EU announces new trade restrictions on imported industrial bearings'
    for i, excerpt in enumerate(['first announcement', 'first announcement', 'manufacturer confirms sales fell']):
        publish(engine, kind='article', source='worldnewsapi', subject_id=str(i), version=str(i),
                title=title, url=f'https://publisher{i}.example.com/item', attributes={'excerpt': excerpt})
    worker = TradeResearchEventWorker(engine)
    worker.step(10)
    with Session(engine) as s:
        jobs = s.exec(select(TradeEventResearch).order_by(TradeEventResearch.delivery_id)).all()
        assert len(jobs) == 2 and jobs[0].matter_id == jobs[1].matter_id
    assert state(engine)[1][0] == 'skipped'


def test_registered_series_routes_changes_and_retractions_only(ledger_db, monkeypatch):
    engine = ledger_db
    query = amount('202604')
    need = bind(engine, monkeypatch, 'matter-a', query)
    bind(engine, monkeypatch, 'matter-b', query)
    with Session(engine) as s:
        flow.ensure_defaults(s)
        for day, value in [(2, None), (3, 0), (4, 0), (5, None)]:
            observations.record(s, None, need, payload(query, value), observed_at=at(day))
        s.commit()
        routed = s.exec(select(FlowObservation).where(FlowObservation.source == 'tradeview')).all()
        assert len(routed) == 4 and {o.version for o in routed} == {'2', '3'}
        assert len(s.exec(select(FlowDelivery)).all()) == 4


def test_agent_enrollment_is_scoped_to_active_matter_and_cited_hs(research):
    from news2douyin.research import service as svc
    from news2douyin.research.models import ResearchCase
    from news2douyin.trade_needs.models import TradeSubscription
    from test_research import rpc, setup_case, value

    app, client, _ = research
    engine = app.state.engine
    # A normal, active research case cannot manufacture its own trade-study enrollment.
    unrelated, normal_run = setup_case(research)
    args = dict(query=amount('202604').params(), paragraph_id='P1', quote='进口电机 HS 850152', source_id='wrong')
    rejected = rpc(research, 'research_follow_trade_series', dict(args, run_id=normal_run['run_id']))
    assert rejected['isError'] and '外贸订阅' in str(rejected)

    publish(engine)
    worker = TradeResearchEventWorker(engine, app.state.research)
    worker.step(10)
    with Session(engine) as s:
        item = s.exec(select(TradeEventResearch)).one()
        run_id = item.run_id
        case = s.get(ResearchCase, item.case_id)
        source = svc.add_source(s, case, title='税则原文', url='https://example.com/tariff', kind='policy_excerpt',
                                text=args['quote'], provenance={'sha256': 'x' * 64})
        args.update(source_id=source.source_id, run_id=run_id)
        s.commit()
    app.state.research.dispatch(run_id)
    bad = rpc(research, 'research_follow_trade_series', dict(args, query=amount('202604').params() | {'cmd_code':'850153'}))
    assert bad['isError'] and 'HS' in str(bad)
    result = value(rpc(research, 'research_follow_trade_series', args))
    assert result['state'] == 'registered' and result['query'] == amount('202604').params()
    assert result == value(rpc(research, 'research_follow_trade_series', args))
    with Session(engine) as s:
        assert len(s.exec(select(TradeSubscription)).all()) == 1
        observations.record(s, result['matter_id'], result['need_id'], payload(amount('202604'), 0), observed_at=at(2))
        s.commit()
    worker.step(12)
    with Session(engine) as s:
        jobs = s.exec(select(TradeEventResearch).order_by(TradeEventResearch.delivery_id)).all()
        assert len(jobs) == 2 and jobs[0].case_id == jobs[1].case_id


def test_external_measurement_details_are_a_lead(research):
    import json
    from news2douyin.flow import external
    from news2douyin.research.models import ResearchSource

    app, client, _ = research
    assert client.post('/api/research/setup').is_success
    engine = app.state.engine
    with Session(engine) as s:
        flow.save_subscription(s, 'port-water', label='港口水位告警', kinds=['external_observation'], sources=['external.hydro'])
        external.record(s, external.ObservationInput(source='hydro', subject_id='wharf-12', measurement='gauge',
            title='港口站水位', version='1', observed_at=at(2), data={'value': 9.31, 'unit': 'm'}))
        s.commit()
    assert TradeResearchEventWorker(engine, app.state.research).step(1)
    with Session(engine) as s:
        source = s.exec(select(ResearchSource)).one()
        assert source.kind == 'search_snippet' and '9.31' in source.paragraphs_json
        assert json.loads(source.provenance_json)['requires_original_text']


def test_concurrent_instances_claim_one_run(ledger_db, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from news2douyin.research.config import SettingsStore
    from news2douyin.research.runtime import ResearchRuntime
    from news2douyin.research import service as svc

    svc.initialize(ledger_db)
    settings = SettingsStore(tmp_path)
    settings.write({**settings.get(), 'instance_id': 'test-instance', 'workspace_id': 'test-workspace'})
    runtime = ResearchRuntime(ledger_db, settings)
    barrier = Barrier(2)
    publish(ledger_db)

    def consume():
        barrier.wait()
        return TradeResearchEventWorker(ledger_db, runtime).step(100)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(consume) for _ in range(2)]
        assert any([result.result() for result in results])
    with Session(ledger_db) as session:
        assert len(session.exec(select(TradeEventResearch)).all()) == 1
        assert len(session.exec(select(ResearchRun)).all()) == 1

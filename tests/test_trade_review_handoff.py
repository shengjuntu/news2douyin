from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

from sqlmodel import Session, select

from news2douyin.research.models import ResearchRun
from news2douyin.research.service import digest
from news2douyin.trade_review import handoff, service
from news2douyin.trade_needs.models import TradeResearchMatter
from test_research import research, rpc, value  # noqa: F401


def snapshot(amount=0, *, revision=1):
    packet = dict(
        matter=dict(id='study:exports/a', title='出口税目复核', source_url='https://policy.example/notice',
                    note='', created_at='2020-01-01T00:00:00Z'),
        as_of='2022-10-07T00:00:00Z',
        evidence=[dict(id='notice', label='政策原文', kind='policy_notice', url='https://policy.example/notice',
                       quote='政策自九月起生效。', observed_at='2022-09-20T00:00:00Z', version='notice-v2',
                       sha256='b'*64, source_path='/workbench/policy-evidence/versions/notice-v2'),
                  dict(id='report', label='市场线索', kind='source_report', url='https://wire.example/lead',
                       quote='同类产品可能填补供应缺口。', observed_at='2022-09-21T00:00:00Z', version='report-v1',
                       sha256='c'*64, source_path='')],
        hypotheses=[],
        observations=[
            dict(need_id='jan', version=revision, observed_at='2022-10-01T00:00:01Z', fingerprint='n'*64,
                 payload=dict(value=amount, unit='USD', coverage=dict(local='verified', record='present'),
                              evidence=dict(revision='monthly-'+str(revision), files=[dict(file_id='original-file')]),
                              query=dict(period='202209', metric='trade_value', reporter_code=156, partner_code=842,
                                         flow_code='X', classification_code='H6', cmd_code='850152',
                                         source='un_comtrade'))),
            dict(need_id='feb', version=revision, observed_at='2022-10-01T00:00:01Z', fingerprint='z'*64,
                 payload=dict(value=None, coverage=dict(local='missing', record='unknown'), evidence={}))],
        comparisons=dict(status='descriptive', yoy=[], season=[], markets=[], note='待补同比'),
        gaps=['还需两期可比数据。'],
    )
    return dict(packet, snapshot_id=digest({k: v for k, v in packet.items() if k != 'as_of'}))


def _seed_matter(engine, packet):
    matter = packet['matter']
    with Session(engine) as session:
        session.add(TradeResearchMatter(key=matter['id'], title=matter['title'], source_url=matter['source_url'],
                                         created_at=matter['created_at'], updated_at=matter['created_at']))
        session.commit()


def test_trade_review_draft_reuses_pinned_evidence_without_contacting_rundesk(research):
    app, _, fake = research
    packet = snapshot()
    _seed_matter(app.state.engine, packet)
    runtime = app.state.research
    first = handoff.open_case(app.state.engine, runtime, packet, launch=True)
    assert first['status'] == 'draft'
    assert '连接 RunDesk' in first['error']
    later = dict(packet, as_of='2022-10-08T00:00:00Z')
    assert handoff.open_case(app.state.engine, runtime, later)['case_id'] == first['case_id']
    with Session(app.state.engine) as session:
        assert session.exec(select(ResearchRun)).all() == []
        assert service.pinned_packet(session, packet['matter']['id'], packet['snapshot_id']) == packet
        link, = handoff.case_links(session, packet['matter']['id'])
        assert link['path'].endswith('matter=study%3Aexports%2Fa&snapshot='+packet['snapshot_id'])
    assert fake.calls == []


def test_trade_study_reuses_run_and_keeps_pinned_statistics_citable(research):
    app, client, fake = research
    assert client.post('/api/research/setup').status_code == 200
    runtime = app.state.research
    packet = snapshot()
    _seed_matter(app.state.engine, packet)
    barrier = Barrier(2)

    def open_same_snapshot():
        barrier.wait(timeout=5)
        return handoff.open_case(app.state.engine, runtime, packet, launch=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(open_same_snapshot) for _ in range(2)]
        first, again = [call.result(timeout=10) for call in pending]
    assert again['run_id'] == first['run_id'] and again['case_id'] == first['case_id']
    run = dict(run_id=first['run_id'])
    runtime.dispatch(first['run_id'])
    with Session(app.state.engine) as session:
        assert session.get(ResearchRun, first['run_id']).status == 'running'
    assert len(fake.sessions) == 1
    turn, = [body for method, path, body, _ in fake.calls if method == 'POST' and path.endswith('/turns')]
    assert packet['snapshot_id'] in turn['text']

    data = value(rpc(research, 'research_get_case', run))
    binding = data['strategy']['trade_review']
    assert binding['matter_id'] == packet['matter']['id'] and binding['snapshot_id'] == packet['snapshot_id']
    index, = binding['packet_sources']
    original, = binding['observation_sources']
    reading = value(rpc(research, 'research_read_source', dict(run, source_id=original)))
    assert reading['provenance']['files'] == [dict(file_id='original-file')]
    assert reading['paragraphs'][0]['text'].endswith('0 USD')
    assert not rpc(research, 'research_save_claim', dict(run, text='九月的观测金额为零', kind='fact',
        evidence=[dict(source_id=original, paragraph_id='P1', quote='0 USD')]))['isError']
    whole = value(rpc(research, 'research_read_source', dict(run, source_id=index)))
    assert json.loads(''.join(p['text'] for p in whole['paragraphs'])) == packet
    assert rpc(research, 'research_save_claim', dict(run, text='等待数据或假设属于已验证事实', kind='fact',
        evidence=[dict(source_id=index, paragraph_id='P1', quote='descriptive')]))['isError']

    revised = handoff.open_case(app.state.engine, runtime, snapshot(25, revision=2))
    assert revised['case_id'] != first['case_id']
    assert revised['snapshot_id'] != first['snapshot_id'] and revised['status'] == 'draft'
    old = value(rpc(research, 'research_read_source', dict(run, source_id=original)))
    assert old['paragraphs'][0]['text'].endswith('0 USD')

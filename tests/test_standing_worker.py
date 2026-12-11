"""Exercise the ordinary research runtime and MCP with a replayable host transport."""
import copy
import json

import pytest
from sqlmodel import Session, select

from news2douyin.research.models import ResearchCase, ResearchRun, ResearchSource
from news2douyin.research.rundesk import RemoteError
from news2douyin.standing import actions, connector
from news2douyin.standing.action_models import StandingAction
from news2douyin.standing.models import StandingMission, StandingObservation
from news2douyin.standing.runtime import StandingWorker
from test_research import research, rpc, value  # noqa: F401


DUE = '2026-01-01T00:00:00Z'
SOURCE = 'https://official.example/notices'
REF = SOURCE + '#record-1'
QUESTION = '该目录是否新增了机电出口公告？'


class Host:
    def __init__(self, model, action):
        self.model, self.action = model, action
        self.history, self.results, self.posts = [], {}, []
        self.lose_ack, self.judgment = False, ''

    def view(self):
        decision = self.action['kind'] if self.action else 'wait'
        return copy.deepcopy(dict(appId='news2douyin', key='watch-test', epoch=1, enabled=True, judgment=self.judgment,
                    action=self.action, lastDecision=decision, updatedAt=DUE, history=self.history, agenda=[]))

    def request(self, method, path, payload=None, **kwargs):
        if '/bots/watch-test' not in path:
            return self.model.request(method, path, payload, **kwargs)
        if path.endswith('/step'):
            assert payload == {'epoch': 1}
            return self.view()
        assert path.endswith('/results')
        self.posts.append(copy.deepcopy(payload))
        identity = payload['actionId']
        if identity in self.results:
            assert self.results[identity] == payload
            return self.view()
        assert self.action['id'] == identity
        self.results[identity] = copy.deepcopy(payload)
        check = payload.get('check', {})
        if payload.get('changed'):
            self.judgment = payload['judgment']
        self.history.insert(0, dict(epoch=1, actionId=identity, at=DUE, **payload_to_record(payload)))
        self.action = None
        if check.get('outcome') == 'changed':
            self.action = dict(epoch=1, id='investigate-1', kind='investigate', reason='source_changed',
                               question=QUESTION, check=check, dueAt=DUE, materials=[dict(id='change-1',
                               title='新增机电出口公告', summary='来源核对发现变化', ref=check['evidenceRef'])])
        if self.lose_ack:
            self.lose_ack = False
            raise RemoteError('lost acknowledgement', uncertain=True)
        return self.view()


def payload_to_record(payload):
    return {k: v for k, v in payload.items() if k in ('check', 'changed', 'judgment', 'error')}


def install(research, monkeypatch, sample, *, action=None):
    app, client, model = research
    assert client.post('/api/research/setup').is_success
    watch = dict(source=SOURCE, condition='机电', baseline='prior')
    action = action or dict(epoch=1, id='observe-1', kind='observe', reason='due',
                            question=QUESTION, watch=watch, dueAt=DUE, materials=[])
    host = Host(model, action)
    app.state.research.client_factory = lambda _: host
    monkeypatch.setattr(connector, 'sync_once', lambda *a, **kw: 0)
    with Session(app.state.engine) as s:
        s.add(StandingMission(key='watch-test', question=QUESTION, source=SOURCE, condition='机电',
                              due_at=DUE, remote_status='synced'))
        s.commit()
    return app, host, StandingWorker(app.state.engine, app.state.research, checker=sample)


def test_due_change_without_push_starts_research_and_replays_exact_cited_result(research, monkeypatch):
    checks = []
    def sample(watch, due):
        checks.append((watch, due))
        return dict(source=SOURCE, outcome='changed', checkedAt=DUE, through=DUE, baseline='next', evidenceRef=REF,
                    checked_document=dict(url=SOURCE, title='官方公告目录', text='机电出口公告：新清单对外发布。', evidenceRef=REF))
    app, host, worker = install(research, monkeypatch, sample)
    host.lose_ack = True
    worker.tick()
    with Session(app.state.engine) as s:
        obs = s.exec(select(StandingAction)).one()
        assert obs.state == 'ready' and obs.evidence_ref == REF and obs.checked_at == DUE
        assert obs.checked_document_json and 'checked_document' not in json.loads(obs.result_json)['check']
        assert not s.exec(select(StandingObservation)).all()
    worker = StandingWorker(app.state.engine, app.state.research, checker=sample)
    worker.tick()
    worker.tick()
    worker.tick()
    assert len(checks) == 1
    with Session(app.state.engine) as s:
        row = s.exec(select(StandingAction).where(StandingAction.kind == 'investigate')).one()
        case_id, run_id = row.case_id, row.run_id
        source = s.exec(select(ResearchSource).where(ResearchSource.kind == 'official_watch_snapshot')).one()
        assert source.case_id == case_id and json.loads(source.provenance_json)['evidence_ref'] == REF
        source_id = source.source_id
        assert len(s.exec(select(ResearchRun)).all()) == len(s.exec(select(ResearchCase)).all()) == 1
    app.state.research.dispatch(run_id)
    claim = value(rpc(research, 'research_save_claim', dict(run_id=run_id, text='官方目录列出了机电出口新清单。',
             evidence=[dict(source_id=source_id, paragraph_id='P1', quote='机电出口公告：新清单')], kind='fact')))
    report = value(rpc(research, 'research_save_report', dict(run_id=run_id, title=QUESTION,
                   sections=[dict(heading='核查结果', body='目录已刊登公告。', claim_ids=[claim['claim_id']])],
                   gaps=['下游交付影响仍待核实。'], completeness='partial')))
    host.model.sessions['session-1']['status'] = 'completed'
    app.state.research.sync(run_id)
    host.lose_ack = True
    worker.tick()
    worker = StandingWorker(app.state.engine, app.state.research, checker=sample)
    worker.tick()
    worker.tick()
    assert host.posts[-2] == host.posts[-1]
    evidence = host.posts[-1]['evidence'][0]
    assert evidence['report_id'] == report['report_id'] and evidence['url'] == SOURCE
    assert evidence['paragraph_id'] == 'P1' and evidence['quote'] == '机电出口公告：新清单'
    assert len(host.model.sessions) == 1
    with Session(app.state.engine) as s:
        states = s.exec(select(StandingAction.state)).all()
        assert states == ['delivered', 'delivered']
        view = actions.latest_status(s, 'watch-test', 1)
        assert view['report_id'] == report['report_id'] and view['judgment'] == host.judgment
        assert view['check']['outcome'] == 'changed' and view['decision'] == 'wait'


@pytest.mark.parametrize('outcome', ['no_change', 'unavailable'])
def test_no_change_and_unavailable_are_separate_receipts_without_a_run(research, monkeypatch, outcome):
    result = dict(source=SOURCE, outcome=outcome, checkedAt=DUE)
    if outcome == 'no_change':
        result.update(through=DUE, evidenceRef=REF, baseline='prior')
    app, host, worker = install(research, monkeypatch, lambda w, due: result)
    worker.tick()
    worker.tick()
    assert host.results['observe-1']['check'] == result
    with Session(app.state.engine) as s:
        assert not s.exec(select(ResearchRun)).all()
        assert actions.latest_status(s, 'watch-test', 1)['check']['outcome'] == outcome


def test_pause_during_source_read_fences_late_result(research, monkeypatch):
    def pause(watch, due):
        with Session(app.state.engine) as s:
            mission = s.get(StandingMission, 'watch-test')
            mission.enabled, mission.epoch, mission.remote_status = False, 2, 'pending'
            s.add(mission)
            s.commit()
        return dict(source=SOURCE, outcome='changed', checkedAt=DUE, evidenceRef=REF)
    app, host, worker = install(research, monkeypatch, pause)
    worker.tick()
    worker.tick()
    assert not host.posts
    with Session(app.state.engine) as s:
        assert s.exec(select(StandingAction.state)).one() == 'superseded'


def test_uncited_report_is_an_error_and_never_becomes_a_judgment(research, monkeypatch):
    action = dict(epoch=1, id='investigate-2', kind='investigate', reason='evidence', question=QUESTION, materials=[])
    app, host, worker = install(research, monkeypatch, None, action=action)
    worker.tick()
    with Session(app.state.engine) as s:
        run_id = s.exec(select(ResearchRun.run_id)).one()
    app.state.research.dispatch(run_id)
    value(rpc(research, 'research_save_report', dict(run_id=run_id, title='没有证据',
          sections=[dict(heading='待核对', body='猜测发生变化。', claim_ids=[])], gaps=['原文缺失'], completeness='partial')))
    host.model.sessions['session-1']['status'] = 'completed'
    app.state.research.sync(run_id)
    worker.tick()
    assert 'error' in host.posts[-1] and 'judgment' not in host.posts[-1]
    with Session(app.state.engine) as s:
        row = s.exec(select(StandingAction)).one()
        assert row.state == 'failed' and not row.report_id


def test_concurrent_event_investigations_pin_revision_and_pause_fences_mcp(research, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from news2douyin.desk.models import Watch
    from news2douyin.standing.focus import set_enabled
    from news2douyin.storage.articles import record_version
    from news2douyin.storage.models import Article

    material = dict(id='obs-original', ref='/events/topic-1', title='事件已更新', summary='更新摘要')
    action = dict(epoch=1, id='investigate-event', kind='investigate', reason='evidence',
                  question=QUESTION, materials=[material])
    app, host, worker = install(research, monkeypatch, None, action=action)
    with Session(app.state.engine) as s:
        s.add(Watch(key='watch-test', name='watch-test', kind='custom', scope='机电'))
        doc = s.exec(select(Article).where(Article.article_key == 'seed')).one()
        doc.content = '此处是本次事件收到时的原文。'
        s.add(doc)
        assert record_version(s, doc)
        s.flush()
        s.add(StandingObservation(id='obs-original', mission_key='watch-test', epoch=1, event_key='topic-1',
              fingerprint='f1', title=material['title'], summary=material['summary'], ref=material['ref'],
              sources_json=json.dumps([dict(article_key='seed', revision=1, url=doc.url)]), status='sent'))
        doc.content = '此后修订的文字。'
        s.add(doc)
        assert record_version(s, doc)
        s.commit()
    second = StandingWorker(app.state.engine, app.state.research)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda w: w.tick(), (worker, second))) == [1, 1]
    with Session(app.state.engine) as s:
        run_id = s.exec(select(ResearchRun.run_id)).one()
        assert len(s.exec(select(ResearchCase)).all()) == 1
        source = s.exec(select(ResearchSource).where(ResearchSource.kind == 'news_snapshot')).one()
        assert '本次事件收到时' in source.paragraphs_json and '此后修订' not in source.paragraphs_json
        assert json.loads(source.provenance_json)['article_version'] == 1
    app.state.research.dispatch(run_id)
    with Session(app.state.engine) as s:
        set_enabled(s, 'watch-test', False, expected_epoch=1)
        assert s.get(ResearchRun, run_id).status == 'stopping'
        assert s.exec(select(StandingAction.state)).one() == 'superseded'
    result = rpc(research, 'research_save_report', dict(run_id=run_id, title='过期回传',
                 sections=[dict(heading='结论', body='来迟的结果', claim_ids=[])], gaps=[], completeness='partial'))
    assert result['isError'] and not host.posts
    app.state.research.sync(run_id)
    with Session(app.state.engine) as s:
        assert s.get(ResearchRun, run_id).status == 'paused'

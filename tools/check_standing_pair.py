"""Opt-in local paired acceptance for an installed News2douyin and a RunDesk binary.

Set QA_HOST_BIN to the candidate executable and run this file with News2douyin
and its dev extra installed. Starts a non-demo host on a random loopback port;
all data lives in one temporary directory. Only official response bytes, one
lost acknowledgement and model execution are fixtures. Uses real application
credentials, focus routes, outbox, agenda, worker, MCP and evidence receipts.
"""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from news2douyin.export_weekly import edition
from news2douyin.desk.models import Watch
from news2douyin.desk.service import drain, link_event
from news2douyin.research.models import ResearchRun, ResearchSource
from news2douyin.research.rundesk import RemoteError, RunDeskClient
from news2douyin.server.app import create_app
from news2douyin.standing import connector
from news2douyin.standing.action_models import StandingAction
from news2douyin.standing.models import StandingObservation
from news2douyin.storage.models import Article, ArticleEventLink, ArticleVersion, Event


INDEX = 'https://www.mofcom.gov.cn/zcfb/index.html'
CONDITION = '关税'
QUESTION = '该目录是否新增关税公告？'


def stamp(seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).replace(microsecond=0).isoformat()


class Host:
    def __init__(self, binary, root):
        self.binary, self.root = binary, root
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.address = '127.0.0.1:' + str(sock.getsockname()[1])
        self.url = 'http://' + self.address
        self.admin_token = secrets.token_urlsafe(32)
        self.admin = RunDeskClient(dict(rundesk_url=self.url, rundesk_token=self.admin_token))
        self.proc = None

    def start(self):
        # Ignore deployment-specific credentials, model and bot-policy settings.
        env = {k:v for k,v in os.environ.items() if not k.startswith(('RUNDESK_', 'CODEX_', 'OPENAI_'))}
        env.update(HOME=str(self.root), XDG_CONFIG_HOME=str(self.root/'config'), RUNDESK_TOKEN=self.admin_token)
        with (self.root/'host.log').open('a') as log:
            self.proc = subprocess.Popen([str(self.binary), '--listen', self.address,
                '--data', str(self.root/'host')], cwd=self.root, stdout=log, stderr=subprocess.STDOUT, env=env)
        for _ in range(200):
            if self.proc.poll() is not None:
                break
            try:
                meta = self.admin.request('GET', '/meta')
            except RemoteError:
                time.sleep(.05)
                continue
            assert 'proactive-source-checks-v1' in meta['capabilities'], meta
            return
        raise RuntimeError((self.root/'host.log').read_text())

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def connect(self):
        prefix = '/applications/news2douyin'
        app = self.admin.request('POST', prefix+'/connect', dict(name='News2douyin',
            installationId='qa-standing', entryUrl='http://127.0.0.1:18080'))['application']
        token = self.admin.request('POST', prefix+'/keys', dict(name='paired-qa',
            scopes=['read','run'], workspaceIds=[app['workspaceId']]))['token']
        return dict(rundesk_url=self.url, rundesk_token=token, runtime_mode='local',
                    instance_id=app['instanceId'], workspace_id=app['workspaceId'])


def open_news(root):
    return create_app(db_url=f'sqlite:///{root}/news.db', storage_root=str(root/'runs'))


def configure(app, key, due=None, *, weekly=False):
    with Session(app.state.engine) as session:
        session.add(Watch(key=key, name=key, kind='事件', scope='出口', question=QUESTION))
        session.commit()
    # Use the admin UI's public API without starting unrelated background jobs.
    client = TestClient(app)
    try:
        mission = dict(question=QUESTION, expected_epoch=0, include_in_export_weekly=weekly)
        if due is not None:
            mission.update(source='mofcom', condition=CONDITION, due_at=due)
        response = client.put(f'/api/focus/{key}/standing', json=mission)
        assert response.status_code == 200, response.text
    finally:
        client.close()


def catalogue(labels):
    def fetch(url, *, timeout_seconds, url_validator):
        assert url == url_validator(url) == INDEX
        links = [f'<a href="https://www.mofcom.gov.cn/zcfb/dwmygl/art/2026/art_{number}.html">'
                 f'商务部公告2026年第{number}号 {label}</a>' for number,label in labels]
        return url, 'text/html', ('<article>' + ''.join(links) + '</article>').encode()
    return fetch


def mcp(app, name, **arguments):
    client = TestClient(app)
    try:
        result = client.post('/mcp/research', headers={'Authorization': 'Bearer ' +
            app.state.research_settings.get()['mcp_token']}, json=dict(jsonrpc='2.0', id=1,
            method='tools/call', params=dict(name=name, arguments=arguments)))
        assert result.status_code == 200, result.text
        value = result.json()['result']
        assert not value['isError'], value
        return json.loads(value['content'][0]['text'])
    finally:
        client.close()


def fixture_report(app, run_id, source_id):
    # The model lifecycle and report wording are controlled here. All evidence
    # validation, report persistence and host delivery use their production paths.
    with Session(app.state.engine) as session:
        run = session.get(ResearchRun, run_id)
        assert run.status == 'queued', run
        run.status = 'running'
        session.add(run)
        session.commit()
    quote = '商务部公告2026年第2号 关税新增目录'
    claim = mcp(app, 'research_save_claim', run_id=run_id, kind='fact', text=quote,
                evidence=[dict(source_id=source_id, paragraph_id='P1', quote=quote)])
    report = mcp(app, 'research_save_report', run_id=run_id, title=QUESTION,
        sections=[dict(heading='核查', body=quote, claim_ids=[claim['claim_id']])],
        gaps=['实施细节待查。'], completeness='partial')
    with Session(app.state.engine) as session:
        run = session.get(ResearchRun, run_id)
        run.status = 'partial'
        session.add(run)
        session.commit()
    return report['report_id']


def verify_weekly_report(app, report_id, source_id):
    now = datetime.now(timezone.utc)
    week = edition.monday(now.astimezone(edition.BEIJING).date())
    if edition.saturday_close(week.isoformat()) <= now:
        week += timedelta(weeks=1)
    with Session(app.state.engine) as session:
        window = edition.edition_window(session, week.isoformat())
        issue = edition.compose(session, week.isoformat(), lambda: None, window=window)
    finding, = issue['findings']
    assert finding['report_id'] == report_id
    assert any(ref['evidence_ref'] == source_id and ref['quote'] for ref in finding['references'])
    body = edition.markdown(issue, 1)
    assert finding['summary'] in body and '实施细节待查' in body


def run(root, host):
    host.start()
    config = host.connect()
    client = RunDeskClient(config)
    app = open_news(root)
    settings = app.state.research_settings
    settings.write({**settings.get(), **config})
    path = connector.bot_path
    due = stamp(-300)
    configure(app, 'first-sample', due)
    connector.sync_once(app.state.engine, settings)
    host.stop()
    host.start()
    # Read the action already reserved by the restarted host before News polls.
    for _ in range(100):
        reserved = client.request('GET', path('first-sample')).get('action')
        if reserved:
            break
        time.sleep(.05)
    assert reserved and reserved['kind'] == 'observe', reserved
    initial = [(1,'关税旧目录')]
    with patch('news2douyin.policy_sources.fetch.safe_fetch', side_effect=catalogue(initial)) as network:
        app.state.standing_worker.tick()
    first = client.request('GET', path('first-sample'))['history'][0]['check']
    assert first['outcome'] == 'unavailable' and first['baseline'] and network.call_count == 1, first

    # Restore two independent due missions from this genuine prior sample via
    # the supported seed API. This avoids advancing deployment or machine clocks.
    def resume(key):
        configure(app, key, due, weekly=(key == 'changed'))
        client.request('PUT', path(key), dict(mission=QUESTION, epoch=1, enabled=True,
            seed=dict(agenda=[dict(question=QUESTION, dueAt=due, watch=dict(source=INDEX,
                condition=CONDITION, baseline=first['baseline']))])))
        connector.sync_once(app.state.engine, settings)

    resume('unchanged')
    with patch('news2douyin.policy_sources.fetch.safe_fetch', side_effect=catalogue(initial)) as network:
        app.state.standing_worker.tick()
    unchanged = client.request('GET', path('unchanged'))
    assert network.call_count == 1 and unchanged['history'][0]['check']['outcome'] == 'no_change'
    assert unchanged['action'] is None
    resume('changed')
    lost = []

    class DropChangedReply(RunDeskClient):
        def request(self, method, url, payload=None, **kwargs):
            value = super().request(method, url, payload, **kwargs)
            if url == path('changed')+'/results' and not lost:
                lost.append(payload)
                raise RemoteError('simulated lost HTTP acknowledgement', uncertain=True)
            return value

    app.state.research.client_factory = DropChangedReply
    with patch('news2douyin.policy_sources.fetch.safe_fetch',
               side_effect=catalogue([(2,'关税新增目录'), *initial])) as network:
        app.state.standing_worker.tick()
    assert network.call_count == 1, network.call_count
    changed = client.request('GET', path('changed'))
    assert lost and changed['action']['reason'] == 'source_changed'
    investigative_id = changed['action']['id']
    with Session(app.state.engine) as session:
        observe = session.exec(select(StandingAction).where(StandingAction.mission_key=='changed')).one()
        assert observe.state == 'ready' and json.loads(observe.result_json) == lost[0]
    # Restart the host process and reopen the News database/settings. A stalled
    # delivery must use its frozen receipt without reading the source again.
    host.stop()
    app.state.engine.dispose()
    host.start()
    app = open_news(root)
    with patch('news2douyin.policy_sources.fetch.safe_fetch', side_effect=AssertionError('unexpected source reread')):
        app.state.standing_worker.tick()
        app.state.standing_worker.tick()
    with Session(app.state.engine) as session:
        binding = session.exec(select(StandingAction).where(StandingAction.action_id==investigative_id)).one()
        run_id = binding.run_id
        source = session.exec(select(ResearchSource).where(ResearchSource.case_id==binding.case_id,
            ResearchSource.kind=='official_watch_snapshot')).one()
        source_id = source.source_id
        assert json.loads(source.provenance_json)['evidence_ref'] == lost[0]['check']['evidenceRef']
    report_id = fixture_report(app, run_id, source_id)
    app.state.standing_worker.tick()
    final = client.request('GET', path('changed'))
    assert len(final['history']) == 2 and final['notify'] and final['evidence'][0]['report_id'] == report_id, final
    assert final['evidence'][0]['source_id'] == source_id
    verify_weekly_report(app, report_id, source_id)
    print('PASS returned judgment and its cited source included in the Saturday export edition')
    print('PASS autonomous due check, baseline, negative and positive results, restart, frozen replay, MCP report and evidence')

    configure(app, 'focus-push')
    connector.sync_once(app.state.engine, app.state.research_settings)
    dormant = client.request('POST', path('focus-push')+'/step', {'epoch':1})
    assert dormant['action'] is None and not dormant['agenda']
    with Session(app.state.engine) as session:
        session.add_all([Event(event_key='matched', event_title='关税公告 fixture'),
                         Event(event_key='unrelated', event_title='unrelated fixture')])
        session.commit()
        link_event(session, 'focus-push', 'matched', 'include')
        link_event(session, 'focus-push', 'matched', 'include')
    drain(app.state.engine)
    # Successive revisions enter the same production outbox before the next
    # delivery. The host should choose the latest revision of this single event.
    for revision in (1, 2):
        with Session(app.state.engine) as session:
            article = session.exec(select(Article).where(Article.article_key == 'report')).first()
            if article is None:
                article = Article(article_key='report', title='Fixture report', url='https://example.org/report')
                session.add(ArticleEventLink(article_key='report', event_key='matched'))
            article.content = f'Confirmed fixture revision {revision}.'
            session.add(article)
            session.add(ArticleVersion(article_key='report', revision=revision, content_hash=f'fixture-{revision}',
                payload_json=json.dumps({'title': article.title, 'content': article.content, 'url': article.url})))
            session.commit()
        drain(app.state.engine)
    assert connector.sync_once(app.state.engine, app.state.research_settings) == 1
    assert connector.sync_once(app.state.engine, app.state.research_settings) == 0
    view = client.request('POST', path('focus-push')+'/step', {'epoch':1})
    with Session(app.state.engine) as session:
        items = session.exec(select(StandingObservation).where(StandingObservation.mission_key=='focus-push')).all()
        assert len(items) == 3 and all(item.status == 'sent' and item.event_key == 'matched' for item in items)
        by_revision = {source['revision']: item for item in items for source in json.loads(item.sources_json)}
        assert set(by_revision) == {1, 2}
        assert by_revision[1].observed_at < by_revision[2].observed_at
        assert [material['id'] for material in view['action']['materials']] == [by_revision[2].id], view['action']
    app.state.engine.dispose()
    print('PASS focus event acceptance, durable outbox, duplicate suppression and latest revision selection')


def main():
    raw = os.getenv('QA_HOST_BIN')
    if not raw or not Path(raw).is_file():
        raise SystemExit('Set QA_HOST_BIN to the path of the RunDesk 0.77+ executable.')
    with TemporaryDirectory(prefix='standing-pair-') as temp:
        root = Path(temp)
        host = Host(Path(raw).resolve(), root)
        env = {k: v for k, v in os.environ.items() if not k.startswith('NEWS2DOUYIN_')}
        env.update(NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
        with patch.dict(os.environ, env, clear=True):
            try:
                run(root, host)
            finally:
                host.stop()


if __name__ == '__main__':
    main()

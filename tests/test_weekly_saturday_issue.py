from sqlmodel import Session

from news2douyin.candidates.models import SourceReport
from news2douyin.export_weekly import edition, runtime
from news2douyin.export_weekly.models import ExportWeekEdition
from news2douyin.storage.utils import dumps
from test_export_weekly import PAGE, clock, desk, postgres_url  # noqa: F401


def test_saturday_cutoff_edit_retry_and_evidence(desk):
    app, client = desk
    week, following = '2024-12-02', '2024-12-09'
    with Session(app.state.engine) as session:
        for i, seen in enumerate(['2024-12-07T09:59:59Z', '2024-12-07T10:00:00Z']):
            session.add(SourceReport(key=f'wire-{i}', provider='wire', batch='', row_index=i,
                url=f'https://wire.example/strike-{i}', title=f'Port strike delays exports at port {i}',
                observed_at=seen))
        session.commit()
    for key, when in ((week, '2024-12-07T10:00'), (following, '2024-12-14T10:00')):
        runtime.request_week(app.state.engine, key)
        assert app.state.export_weekly_worker.step(clock(when))
    def data(key):
        return client.get(PAGE + '/download', params=dict(week=key, revision=1, evidence=True)).json()
    assert [i['url'] for i in data(week)['items']] == ['https://wire.example/strike-0']
    assert [i['url'] for i in data(following)['items']] == ['https://wire.example/strike-1']
    assert data(week)['cutoff'] == data(following)['from'] == '2024-12-07T10:00:00Z'
    assert 'strike-1' in client.get(PAGE).text
    form = dict(week=week, revision=1, body='## 周日复核\n\n只确认港口通告，货量仍待核实。')
    assert client.post(PAGE + '/edit', data=form, follow_redirects=False).status_code == 303
    assert client.post(PAGE + '/edit', data={**form, 'body': '过期编辑'}).status_code == 409
    assert client.post(PAGE + '/generate', data={'week': week}).status_code == 409
    # A background rebuild already in flight must also preserve the editor's draft.
    runtime.request_week(app.state.engine, week)
    assert app.state.export_weekly_worker.step(clock('2024-12-15T12:00'))
    assert form['body'] in client.get(PAGE + '/download', params=dict(week=week, revision=2)).text
    assert form['body'] not in client.get(PAGE + '/download', params=dict(week=week, revision=1)).text
    assert '只确认港口通告' in client.get(PAGE, params=dict(week=week)).text
    assert 'https://wire.example/strike-0' in client.get(PAGE + '/references',
                                                          params=dict(week=week, revision=2, q='strike')).text


def test_first_saturday_after_legacy_week_has_no_overlap(desk):
    app, _ = desk
    with Session(app.state.engine) as session:
        session.add(ExportWeekEdition(week='2024-11-25', revision=1,
            published='2024-12-02T00:00:00Z', payload=dumps(dict(week='2024-11-25', end='2024-12-01',
            items=[], updates=[], waiting=[], policy_days=0))))
        session.commit()
        start, end = edition.edition_window(session, '2024-12-02')
        assert (start, end) == (clock('2024-12-01T16:00'), clock('2024-12-07T10:00'))
        assert edition.edition_window(session, '2024-11-25') == edition.bounds('2024-11-25')


def test_reference_search_lists_actual_recent_receipt_without_created_issue(desk):
    from news2douyin.flow import service as flow

    app, client = desk
    with Session(app.state.engine) as session:
        flow.ensure_defaults(session)
        flow.publish(session, kind='policy_notice', source='mofcom', publisher='商务部', subject_id='notice93',
                     version='r3', evidence_ref='r3', title='商务部发布新出口管制公告',
                     url='https://www.mofcom.gov.cn/example')
        session.commit()
    match = client.get(PAGE + '/references', params={'q': '管制'})
    assert match.status_code == 200 and '商务部发布新出口管制公告' in match.text
    # A webhook may supply a policy pointer without a locally archived version.
    assert '/workbench/policy-evidence/versions/r3' not in match.text
    from news2douyin.policy_sources.models import PolicySourceDocument, PolicySourceVersion
    with Session(app.state.engine) as session:
        session.add(PolicySourceDocument(key='n3', source_key='mofcom', kind='notice',
                    notice_id='n3', url='https://www.mofcom.gov.cn/example'))
        session.flush()
        session.add(PolicySourceVersion(key='r3', document_id='n3', revision=1, title='出口管制',
                    semantic_hash='sha', sha256='sha', body='公告', url='https://www.mofcom.gov.cn/example',
                    mime='text/html', filename='', size_bytes=6, fetched_at='2024-12-01T10:00:00Z', origin='direct'))
        session.commit()
    assert '/workbench/policy-evidence/versions/r3' in client.get(PAGE + '/references',
                                                                  params={'q': '管制'}).text
    assert '商务部发布新出口管制公告' not in client.get(PAGE + '/references', params={'q': '从未命中'}).text

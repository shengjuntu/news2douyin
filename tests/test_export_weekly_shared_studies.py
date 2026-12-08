from datetime import datetime
from urllib.parse import parse_qs, urlsplit

from test_export_weekly import PAGE, clock, desk, postgres_url  # noqa: F401


def test_manually_requested_statistic_enters_one_week_before_its_first_reading(desk, monkeypatch):
    from news2douyin.trade_needs import service

    app, client = desk
    monkeypatch.setattr(service, '_stamp', lambda: '2023-08-31T03:00:00+00:00')
    response = client.post('/workbench/trade-needs', data=dict(
        title='核实对日稻米出口', note='等待贸易统计',
        source_url='https://example.org/policy', market='jp', hs='1006',
        classification='H6', month='2023-08', flow='X'), follow_redirects=False)
    assert response.status_code == 303
    matter, = parse_qs(urlsplit(response.headers['location']).query)['matter']

    def generate_and_download(week, at):
        assert client.post(PAGE + '/generate', data={'week': week}, follow_redirects=False).status_code == 303
        assert app.state.export_weekly_worker.step(clock(at))
        params = dict(week=week, revision=1, evidence=True)
        response = client.get(PAGE + '/download', params=params)
        assert response.status_code == 200
        return response

    week = '2023-08-28'
    frozen = generate_and_download(week, '2023-09-04T03:00')
    pending, = frozen.json()['studies']
    assert pending['matter']['id'] == matter
    assert pending['observations'] == []
    assert pending['evidence'][0]['url'] == 'https://example.org/policy'
    assert any('202308 · UN Comtrade · 出口金额（USD）' in gap for gap in pending['gaps'])
    following = generate_and_download('2023-09-04', '2023-09-11T03:00')
    assert 'studies' not in following.json()
    assert client.get(PAGE + '/download', params=dict(week=week, revision=1, evidence=True)).content == frozen.content


def packet(value, cutoff):
    return dict(
        matter={'id': 'source:shared-rice', 'title': '稻米贸易研究'},
        snapshot_id=f'snapshot-{value}', as_of=cutoff,
        evidence=[{'id': 'official-1', 'label': '出口政策原文', 'url': 'https://example.test/policy',
                   'quote': '公布出口政策。'}],
        hypotheses=[{'title': '第三国供应替代', 'reason': '需核实共同目的市场。'}],
        observations=[
            dict(need_id='need', version=1 if value == 0 else 2, observed_at=cutoff, fingerprint='observation',
                 payload={'query': dict(period='202308', metric='trade_value', source='un_comtrade',
                                        currency='USD', flow_code='X', classification_code='H6', cmd_code='1006',
                                        reporter_code=156, partner_code=392), 'value': value, 'unit': 'USD'})
        ],
        comparisons=dict(status='descriptive', note='仅作描述性观察。', yoy=[], season=[], markets=[]),
        gaps=['核对供货能力。'],
    )


def test_weekly_study_link_and_handoff_use_the_frozen_observation(desk, monkeypatch):
    from news2douyin.trade_review import handoff, service

    app, client = desk
    worker = app.state.export_weekly_worker
    first_week, next_week = '2023-08-28', '2023-09-04'
    vintages = [(clock('2023-09-01T00:00'), 0)]
    requested = []

    def packets_for_week(session, start, end):
        requested.append((start, end))
        rows = [reading for reading in vintages if start <= reading[0] < end]
        return [packet(rows[-1][1], end.isoformat())] if rows else []

    monkeypatch.setattr(service, 'packets_for_week', packets_for_week)

    def generate(week, now):
        assert client.post(PAGE + '/generate', data={'week': week}, follow_redirects=False).status_code == 303
        assert worker.step(clock(now))

    def download(week, evidence=False):
        response = client.get(PAGE + '/download', params={'week': week, 'revision': 1, 'evidence': evidence})
        assert response.status_code == 200
        return response

    generate(first_week, '2023-09-04T02:00')
    old_evidence = download(first_week, evidence=True)
    old_markdown = download(first_week).content
    frozen = old_evidence.json()['studies'][0]
    assert frozen['observations'][0]['payload']['value'] == 0
    assert '0.00 美元' in old_markdown.decode()
    assert datetime.fromisoformat(frozen['as_of']) == requested[-1][1]
    page = client.get(PAGE + '/references', params={'week': first_week, 'revision': 1})
    assert 'matter=source%3Ashared-rice&amp;week=2023-08-28&amp;revision=1' in page.text

    vintages.append((clock('2023-09-08T00:00'), 175))
    generate(next_week, '2023-09-11T02:00')
    new_evidence = download(next_week, evidence=True).json()
    assert new_evidence['studies'][0]['observations'][0]['payload']['value'] == 175
    assert download(first_week, evidence=True).content == old_evidence.content
    assert download(first_week).content == old_markdown

    def open_case(engine, runtime, received):
        assert received == frozen
        return {'case_id': 'frozen-weekly-case'}

    monkeypatch.setattr(handoff, 'open_case', open_case)
    response = client.post(PAGE + '/research', data={'week': first_week, 'revision': 1,
                           'item': 'source:shared-rice'}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers['location'] == '/research/frozen-weekly-case'

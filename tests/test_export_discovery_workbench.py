from types import SimpleNamespace

from fastapi.testclient import TestClient

from news2douyin.server import export_discovery as ui
from news2douyin.server.app import create_app
from news2douyin.trade_needs.service import save_matter


def test_discovery_workbench_evidence_reviews_and_mode_comparison(tmp_path, monkeypatch):
    app = create_app(db_url=f'sqlite:///{tmp_path}/workbench.db', storage_root=str(tmp_path/'runs'))
    evidence = dict(kind='policy_attachment', version='sample-archive', title='已保存的政策原件',
                    record='original', url='javascript:alert(1)', provider='mofcom',
                    published_at='2025-02-11', effective_on='2025-04-01', observed_at='2025-02-12T03:00:00Z')
    details = dict(id='candidate-abcd', mechanism='third_country_substitution', evidence=evidence,
                   title='<script>TEST_TITLE</script>', reason='货源变化待核', quote='附件所列原文',
                   state='candidate', revision=1, selected=True, matter_id='', markets=['country:in', 'eu'],
                   actor='country:gb', product='测试货物', gaps=['核实中国供给能力'], model_version='1.0',
                   config_revision='qa', decisions=[])
    shadow = {**details, 'id': 'legacy-abcd', 'selected': False, 'mechanism': 'legacy_weekly'}
    acknowledged = []
    comparison = {'evidence': evidence, 'status': 'both', 'new': [details], 'legacy': [shadow]}
    def dashboard(session, settings, *, view, offset):
        return dict(rows=[details] if view == 'active' else [], total=1, counts={'candidate': 1},
                    comparisons=[comparison] if view == 'compare' else [],
                    cursor={'new': {'seq': 7, 'updated_at': ''}},
                    replays=[dict(start_day='2025-02-07', end_day='2025-02-10', processed=3, state='done', error='')])
    def review(session, candidate_id, settings, *, decision, note, expected_revision):
        if candidate_id != details['id']:
            raise LookupError(candidate_id)
        if expected_revision != details['revision']:
            raise ui.service.ReviewConflict('版本已更新')
        save_matter(session, 'policy:sample', '测试研究事项')
        details.update(state='accepted', revision=2, matter_id='policy:sample',
                       decisions=[dict(decision=decision, note=note, at='2025-02-13T03:00:00Z', revision=2)])
    def load_detail(session, candidate_id, settings):
        return {details['id']: details, shadow['id']: shadow}.get(candidate_id)
    def queue_replay(session, settings, start, end):
        acknowledged.append((start, end))

    monkeypatch.setattr(ui.config, 'load_settings', lambda: ui.config.settings_from_mapping({'mode': 'shadow', 'revision': 'qa'}))
    monkeypatch.setattr(ui.service, 'dashboard', dashboard)
    monkeypatch.setattr(ui.service, 'details', load_detail)
    monkeypatch.setattr(ui.service, 'review', review)
    monkeypatch.setattr(ui.service, 'queue_replay', queue_replay)
    app.state.trade_discovery_worker = SimpleNamespace(wake=lambda: acknowledged.append('wake'))
    client = TestClient(app)

    workbench = client.get('/workbench').text
    assert '/workbench/export-weekly' in workbench and ui.PAGE not in workbench
    assert ui.PAGE in client.get('/workbench/export-weekly/references').text
    home = client.get(ui.PAGE)
    assert home.status_code == 200 and '新旧模型并行对照' in home.text
    assert '待核市场 印度、欧盟' in home.text and '扫描位置 7' in home.text
    assert '已扫描 3 条' in home.text and '&lt;script&gt;TEST_TITLE&lt;/script&gt;' in home.text
    assert '<script>TEST_TITLE</script>' not in home.text
    both = client.get(ui.PAGE, params={'view': 'compare'})
    assert '两种方案均发现' in both.text and 'candidate=legacy-abcd' in both.text
    prior = client.get(ui.PAGE, params={'view': 'compare', 'candidate': shadow['id']})
    assert 'value="accept"' not in prior.text and 'value="dismiss"' in prior.text

    result = client.get(ui.PAGE, params={'candidate': details['id']})
    assert result.status_code == 200
    assert '查看归档版本' in result.text and '/workbench/policy-evidence/versions/sample-archive' in result.text
    assert 'javascript:alert(1)' not in result.text
    assert '附件所列原文' in result.text and '核实中国供给能力' in result.text
    assert client.get(ui.PAGE, params={'candidate': 'unknown'}).status_code == 404
    form = dict(decision='accept', expected_revision=1, note='逐字核对附件')
    path = f"{ui.PAGE}/{details['id']}/decision"
    assert client.post(path, data=form, headers={'Origin': 'https://outside.example'}).status_code == 403
    accepted = client.post(path, data=form, follow_redirects=False)
    assert accepted.status_code == 303
    rendered = client.get(accepted.headers['location'])
    assert '打开贸易研究事项' in rendered.text and '逐字核对附件' in rendered.text
    assert client.post(path, data=form).status_code == 409

    queued = client.post(ui.PAGE+'/replay', data={'start': '2025-02-07', 'end': '2025-02-10'}, follow_redirects=False)
    assert queued.status_code == 303 and queued.headers['location'].endswith('#scans')
    assert acknowledged == [('2025-02-07', '2025-02-10'), 'wake']
    assert client.post(ui.PAGE+'/replay', data={'start': 'invalid', 'end': '2025-02-10'}).status_code == 422

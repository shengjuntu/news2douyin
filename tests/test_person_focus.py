from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from news2douyin.desk import focus_admission, intent, person_focus
from news2douyin.desk.focus_models import FocusDefinition
from news2douyin.desk.models import RadarEntry, Watch, WatchEvent
from news2douyin.server.app import create_app
from test_postgres_integration import postgres_url


@pytest.mark.parametrize('database', ['sqlite', 'postgres'])
def test_person_page_template_time_and_story(tmp_path, monkeypatch, request, database):
    monkeypatch.setenv('NEWS2DOUYIN_FALKOR_URL', '')
    url = request.getfixturevalue("postgres_url") if database == "postgres" else f'sqlite:///{tmp_path / "person.db"}'
    app = create_app(db_url=url, storage_root=str(tmp_path))
    key = 'w_' + 'a' * 32
    with Session(app.state.engine) as db:
        db.add(Watch(key=key, name='特朗普活动', kind='人物', scope='特朗普'))
        for i, title in enumerate(('关税谈判取得进展', '访问博物馆', '国会预算讨论')):
            db.add(RadarEntry(key=f'e{i}', title=title, seen='2026-12-03T16:15:00Z', priority=0,
                band='', reason='', evidence='', headings=title, material='', sources='[]', geography='[]'))
            db.add(WatchEvent(watch=key, event=f'e{i}', choice='exclude' if i == 2 else 'include'))
        db.commit()
    profile = person_focus.us_template()
    profile.tenures.append(person_focus.Tenure(office='treasury', name='Jane Miller',
                                              start=date(2026, 1, 1), end=date(2026, 12, 4)))
    profile.milestones.append(person_focus.Milestone(title='国情咨文', day=date(2026, 12, 4)))
    with TestClient(app) as client:
        url = f'/api/focus/{key}/person-profile?version=1'
        response = client.put(url, json=profile.model_dump(mode='json'))
        assert response.status_code == 200, response.text
        assert response.json()['expanded'] == 1
        assert client.put(url, json=profile.model_dump(mode='json')).status_code == 409
        url = f'/focus/{key}?view=person&anchor=2026-12-04&story=1'
        for period in ('day', 'week'):
            page = client.get(url + '&period=' + period)
            assert page.status_code == 200
            assert '关税谈判取得进展' in page.text and '国情咨文 · 计划' in page.text
            assert '访问博物馆' not in page.text and '国会预算讨论' not in page.text
        assert client.get(f'/focus/{key}?view=person&anchor=2026-12-04&period=day&date_basis=occurred').status_code == 200
        assert client.get('/research-assets/focus-person.js').status_code == 200
    with Session(app.state.engine) as db:
        spec = intent.saved_spec(db.get(FocusDefinition, key))
        def decide(day, quote):
            source = dict(key='material', revision=1, title=quote, content=quote, actions=[
                dict(article='material', revision=1, status='reported', quote=quote, date=day, arguments=[dict(role='actor', text='Jane Miller')])])
            return focus_admission.direct(spec, SimpleNamespace(sources=[source]))
        assert decide('2026-12-04', 'Jane Miller signed a tariff agreement.')
        assert decide('2026-12-05', 'Jane Miller signed a tariff agreement.') is None
        assert decide('', 'Jane Miller signed a tariff agreement.') is None
        assert decide('2026-12-04', 'Jane Miller visited a museum.') is None
        assert db.get(WatchEvent, (key, 'e0')).choice == 'include'


def test_office_distance_rejects_disconnected_cycle():
    profile = person_focus.us_template()
    profile.offices[1].parent = profile.offices[1].id
    with pytest.raises(ValueError, match='成环'):
        person_focus.distances(profile)


def test_related_office_lead_reaches_focus_only_with_eligible_action(tmp_path, monkeypatch):
    from news2douyin.desk import focus_lead_admission
    from news2douyin.desk.focus_models import FocusLeadAdmission
    from test_focus_lead_admission import AT, NOW, lead

    monkeypatch.setenv('NEWS2DOUYIN_GKG_AUTO_EVENTS', '0')
    engine = create_app(db_url=f'sqlite:///{tmp_path / "admit.db"}', storage_root=str(tmp_path)).state.engine
    profile = person_focus.us_template()
    profile.tenures.append(person_focus.Tenure(office='treasury', name='Jane Miller',
        start=date(2026, 1, 1), end=date(2026, 12, 3)))
    parent = 'treasury'
    for level in range(2, 5):
        office = str(level)
        profile.offices.append(person_focus.Office(id=office, title='顾问', institution='财政部', parent=parent))
        parent = office
    profile.tenures.append(person_focus.Tenure(office='4', name='John Miller', start=date(2026, 1, 1)))
    with Session(engine) as db:
        db.add(Watch(key='trump', name='特朗普活动', kind='人物', scope='特朗普'))
        db.commit()
        assert person_focus.save_profile(db, 'trump', 1, profile)['expanded'] == 1
        for key, text in (
            ('eligible', 'Jane Miller signs the tariff agreement on 2026-12-03'),
            ('expired', 'Jane Miller signs the tariff agreement on 2026-12-04'),
            ('unrelated', 'Jane Miller signs the museum agreement on 2026-12-03'),
            ('distant', 'John Miller signs the tariff agreement on 2026-12-03'),
        ):
            item = lead(key, text, observed=AT)
            item.scope_version = 2
            db.add(item)
        db.commit()
    assert focus_lead_admission.step(engine, now=NOW)
    with Session(engine) as db:
        assert db.get(FocusLeadAdmission, 'eligible').state == 'admitted'
        for key in ('expired', 'unrelated', 'distant'):
            assert db.get(FocusLeadAdmission, key).state == 'held'


def test_person_summary_compresses_a_busy_day_and_offers_unconfigured_stories(tmp_path):
    app = create_app(db_url=f'sqlite:///{tmp_path / "progress.db"}', storage_root=str(tmp_path))
    key = 'w_' + 'c' * 32
    action_titles = (
        (100, '特朗普宣布美国常驻联合国代表华尔兹出任白宫新闻秘书'),
        (99, 'Trump says Michael Waltz, U.S. ambassador to UN, will become White House press secretary-Xinhua'),
        (98, 'Trump imposes new tariffs on Canadian lumber'),
        (97, 'Trump signs trade agreement with Canada'),
        (96, 'Trump meets President Jane Miller'),
        (95, 'Trump visits Detroit'),
    )
    with Session(app.state.engine) as db:
        db.add(Watch(key=key, name='特朗普活动', kind='人物', scope='特朗普'))
        titles = list(action_titles) + [(0, '特朗普日程跟进 ' + str(i)) for i in range(486)]
        for i, (relevance, title) in enumerate(titles):
            db.add(RadarEntry(key=f'progress{i:04}', title=title, seen='2026-12-05T05:15:00Z', priority=0,
                band='', reason='', evidence='', headings=title, material='', sources='[]', geography='[]'))
            db.add(WatchEvent(watch=key, event=f'progress{i:04}', choice='include', relevance=relevance))
        db.commit()
    with TestClient(app) as client:
        page = f'/focus/{key}?view=person&anchor=2026-12-05&period=day'
        timeline_page = client.get(page)
        assert timeline_page.status_code == 200
        assert '5 项代表进展' in timeline_page.text and '492 条收录记录' in timeline_page.text
        assert '同组 2 条记录' in timeline_page.text
        assert 'Trump visits Detroit' in timeline_page.text
        stories_page = client.get(page + '&dimension=stories')
        assert stories_page.status_code == 200
        assert '选择故事线' in stories_page.text and '140 条记录（共 492 条）' in stories_page.text
        from re import search
        match = search(r'<option value="(auto-[^"]+)">[^<]*(?:关税|贸易)[^<]*</option>', stories_page.text)
        assert match
        selected = client.get(page + '&dimension=stories&group=' + match[1])
        assert selected.status_code == 200 and '返回故事线列表' in selected.text
        assert 'Detroit' not in selected.text
        people = client.get(page + '&dimension=people')
        assert people.status_code == 200 and '按交往人物' in people.text
        assert 'Jane Miller' not in people.text  # headline only, no pinned source

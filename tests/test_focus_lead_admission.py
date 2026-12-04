"""Regression coverage for the break between a live lead and a focus event."""
from datetime import datetime, timezone
import json

import pytest
from sqlmodel import Session, select

from news2douyin.candidates import service as candidates
from news2douyin.desk import focus_leads, focus_lead_admission as admission, service
from news2douyin.desk.focus_models import FocusCandidate, FocusLead, FocusLeadAdmission
from news2douyin.desk.models import DeskMeta, Watch, WatchEvent
from news2douyin.digest.candidate_pool import Candidate
from news2douyin.server.app import create_app
from news2douyin.server.focus_updates import snapshot
from news2douyin.storage.models import ArticleEventLink, Event, EventState
from test_focus_graph_admission import source_engine
from test_postgres_integration import postgres_url

NOW = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
AT = '2026-12-04T05:59:00Z'


def person(key='trump'):
    return Watch(key=key, name='活动'+key, kind='人物', scope='特朗普')


def lead(key, title, *, watch='trump', source='gkg', observed=AT, **kwargs):
    return FocusLead(key=key, watch=watch, scope_version=1, candidate=source+':'+key, provider=source,
        observed_at=observed, title=title, url='https://wire.example/'+key, **kwargs)


def drain(engine):
    for _ in range(20):
        if not admission.step(engine, now=NOW):
            break
    else:
        pytest.fail('admission did not reach idle')
    service.drain(engine)


def test_legacy_focus_adopts_sourced_actions_with_auto_events_off(source_engine, monkeypatch):
    engine = source_engine
    monkeypatch.setenv('NEWS2DOUYIN_GKG_AUTO_EVENTS', '0')
    action = 'Donald Trump signs the trade agreement on 2026-12-03'
    with Session(engine) as s:
        s.add_all([person(), person('policy'),
            lead('first', action), lead('syndicated', action, source='newsnow'),
            lead('cross', action, watch='policy'), lead('weak', 'Markets debate the impact of Donald Trump'),
            lead('negated', 'Donald Trump will sign the pact'), lead('condition', 'If Donald Trump signs the agreement'),
            lead('unknown', 'Trump meets the prime minister', source='gdelt'),
            lead('rebuilt', action, source='gdelt', recall_json='{"source_observation":{"reconstructed":true}}'),
            lead('old', action, observed='2026-11-01T00:00:00Z')])
        s.commit()
    drain(engine)
    with Session(engine) as s:
        event = s.exec(select(Event)).one()
        assert len(s.exec(select(WatchEvent)).all()) == 2
        assert len(s.exec(select(ArticleEventLink)).all()) == 3
        assert s.get(FocusLeadAdmission, 'old') is None
        for key in ('weak','negated','condition','unknown','rebuilt'):
            assert s.get(FocusLeadAdmission, key).state == 'held'
        for key in ('first','cross','syndicated'):
            assert s.get(FocusLeadAdmission, key).event == event.event_key
        assert service.focus_entries(s,'trump',0)[0] == 1
        state = s.get(EventState, event.event_key)
        assert {ref['occurred_on'] for ref in json.loads(state.source_notes_json).values()} == {'2026-12-03'}
        admitted_key = event.event_key
        prior = s.get(WatchEvent, ('trump', admitted_key))
        prior.choice = 'exclude'
        s.add(prior)
        later = lead('repeat', action)
        s.add(later)
        admission.enqueue_lead(s, later)
        s.commit()
    drain(engine)
    with Session(engine) as s:
        assert s.get(WatchEvent, ('trump',admitted_key)).choice == 'exclude'
        assert s.get(FocusLeadAdmission, 'repeat').state == 'excluded'
        assert len(s.exec(select(ArticleEventLink)).all()) == 3


def test_actual_report_flows_through_independent_focus_clock(tmp_path, monkeypatch):
    app = create_app(db_url=f'sqlite:///{tmp_path / "app.db"}', storage_root=tmp_path)
    engine = app.state.engine
    monkeypatch.setenv('NEWS2DOUYIN_GKG_AUTO_EVENTS','0')
    with Session(engine) as s:
        s.add(person())
        s.add(DeskMeta(key=focus_leads.CURSOR, value=json.dumps(dict(
            through='2026-12-04T05:57:00Z', versions=[['trump',1]]))))
        candidates.record_reports(s,[dict(title='Donald Trump meets the prime minister',
            content='Officials confirmed that the two agreed to resume talks.', url='https://source.example/politics/meeting',
            language='en', published_at='2026-12-04T05:20:00Z')],
            provider='worldnewsapi',batch='poll',observed_at=AT)
        s.commit()
    assert focus_leads.scan_step(engine,tmp_path,now=NOW)
    with Session(engine) as s:
        assert s.exec(select(FocusLeadAdmission)).one().state == 'pending'
        assert not s.exec(select(Event)).all()
    drain(engine)
    with Session(engine) as s:
        event = s.exec(select(Event)).one()
        task = s.exec(select(FocusLeadAdmission)).one()
        assert task.event == event.event_key
        assert s.exec(select(FocusCandidate)).one().method == 'graph_report'
        assert service.focus_entries(s,'trump',0)[0] == 1
        output = snapshot(s, s.get(Watch,'trump'), app.state)
        assert output['admission']['last_event'] == event.event_key
        assert output['admission']['sample_counts'] == {'admitted':1}
        note = next(iter(json.loads(s.get(EventState,event.event_key).source_notes_json).values()))
        # Neither the publication date nor ingestion date is an occurrence date.
        assert note['occurred_on'] == '' and note['observed_at'] == AT


def test_single_official_article_can_cover_two_codes_without_fabricating_a_link(engine):
    from news2douyin.intake.official_models import OfficialEvent
    w = person()
    matcher = focus_leads._Matcher([(w,None)])
    with Session(engine) as s:
        s.add(w)
        for i in (1,2):
            key = str(i)
            s.add(OfficialEvent(event_id=key, event_date='2026-12-03', last_seen=AT,
                actor1_name='PRESIDENT', event_code='010', feed='events_english', stamp='20261204054500', row_index=i))
            row, = focus_leads._recalled(matcher, Candidate(key='gdelt:'+key, source_kind='gdelt', observed_at=AT,
                title='Donald Trump signs new legislation', source_url='https://publisher.example/daily',
                actors=('PRESIDENT',)))
            s.add(row)
            admission.enqueue_lead(s,row)
        s.commit()
    drain(engine)
    with Session(engine) as s:
        event = s.exec(select(Event)).one()
        assert len(s.exec(select(FocusLead)).all()) == 2
        note, = json.loads(s.get(EventState,event.event_key).source_notes_json).values()
        assert 'official_event_id' not in note and note['attribution'] == 'report'


def test_malformed_material_does_not_block_other_items(engine):
    with Session(engine) as s:
        s.add(person())
        s.add(lead('broken', 'Donald Trump signs the agreement', recall_json='[]'))
        s.add(lead('good', 'Donald Trump meets the prime minister', source='newsnow'))
        s.commit()
    drain(engine)
    with Session(engine) as s:
        assert s.get(FocusLeadAdmission, 'broken').state == 'held'
        assert '格式' in s.get(FocusLeadAdmission, 'broken').reason
        assert s.get(FocusLeadAdmission, 'good').state == 'admitted'
        assert len(s.exec(select(Event)).all()) == 1


def test_direct_official_rule_keeps_working_after_twelve_admissions(engine):
    from news2douyin.intake.official_models import OfficialEvent
    with Session(engine) as s:
        s.add(person())
        for count in range(13):
            ident = str(10000 + count)
            s.add(OfficialEvent(event_id=ident, event_date='2026-12-04', last_seen=AT,
                actor1_name='Donald Trump', event_code='010', feed='events_english', stamp='20261204054500', row_index=count+1))
            source = lead(ident, 'Trump announces policy '+str(count), source='gdelt', status='graph_pending')
            s.add(source)
            admission.enqueue_lead(s, source)
        s.commit()
    drain(engine)
    with Session(engine) as s:
        assert len(s.exec(select(FocusCandidate).where(FocusCandidate.method == 'graph_official')).all()) == 13

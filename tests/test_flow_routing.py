from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import func
from sqlmodel import Session, SQLModel, select

from news2douyin.flow import service
from news2douyin.flow.models import FlowDelivery, FlowObservation, FlowSubscription
from news2douyin.storage.db import make_engine
from test_postgres_integration import postgres_url  # noqa: F401


@pytest.fixture(params=['sqlite', 'postgres'])
def db(tmp_path, request):
    url = f"sqlite:///{tmp_path/'flow.db'}" if request.param == 'sqlite' else request.getfixturevalue('postgres_url')
    engine = make_engine(url)
    SQLModel.metadata.create_all(engine, tables=[FlowSubscription.__table__, FlowObservation.__table__, FlowDelivery.__table__])
    with Session(engine) as session:
        service.ensure_defaults(session)
        session.commit()
    yield engine
    engine.dispose()


def observation(version='1', **updates):
    return dict(dict(kind='policy_notice', source='mofcom', subject_id='2025-11', version=version,
                     title='商务部公告：稀土出口管制', publisher='商务部', evidence_ref='policy-version:1',
                     url='https://www.mofcom.gov.cn/example', observed_at='2025-05-01T10:00:00+08:00'), **updates)


def test_one_receipt_per_target_version_and_rollback(db):
    with Session(db) as session:
        service.save_subscription(session, 'official-watch', label='同一研究的窄范围订阅',
                                  subjects=['2025-11'], sources=['mofcom'], terms=['稀土'])
        service.save_subscription(session, 'secondary', label='第二个订阅者', target='research_archive',
                                  kinds=['policy_notice'], publishers=['商务部'])
        assert service.publish_many(session, [observation(), observation(), observation('2')]) == 2
        service.publish(session, **observation('2'))
        assert session.exec(select(func.count()).select_from(FlowDelivery)).one() == 4
        session.commit()
        receipts = session.exec(select(FlowDelivery).where(FlowDelivery.target == 'external_trade')).all()
        assert 'official-watch' in receipts[0].reason and 'external_trade' in receipts[0].reason
        service.set_delivery_state(session, receipts[0].id, state='accepted', detail='remote:turn-1')
        session.commit()
        first = service.snapshot(session, limit=1, target='external_trade')
        assert first['has_more'] and sum(x['count'] for x in first['edges']) == 2
        second = service.snapshot(session, limit=1, offset=1, target='external_trade')
        assert not second['has_more'] and second['recent'][0]['id'] != first['recent'][0]['id']
        service.publish(session, **observation('3'))
        session.rollback()
        assert session.exec(select(func.count()).select_from(FlowObservation)).one() == 2
        assert session.exec(select(func.count()).select_from(FlowDelivery)).one() == 4


def test_history_noise_and_dry_run(db):
    with Session(db) as session:
        service.publish_many(session, [observation('1', mode='history'),
                             observation('2', title='商务部举行普通会议'),
                             observation('3', kind='gdelt_batch', title='一批出口管制新闻')])
        assert session.exec(select(FlowDelivery)).first() is None
        result = service.preview(session, '', rule=dict(sources=['mofcom'], terms=['管制'], include_history=True))
        assert result['matched'] == 2 and result['total_examined'] == 3 and not result['truncated']
        assert session.exec(select(FlowDelivery)).first() is None
        service.save_subscription(session, service.DEFAULT_KEY, label='暂停', enabled=False, kinds=['policy_notice'])
        service.ensure_defaults(session)
        assert not service.subscriptions(session)[0]['enabled']
        session.commit()
        service.publish(session, **observation('4'))
        assert session.exec(select(FlowDelivery)).first() is None
        assert service.snapshot(session, source='mofcom')['recent'][0]['state'] == ''


def test_structured_data_followup_and_validation(db):
    with Session(db) as session:
        service.save_subscription(session, 'quake-watch', label='震级修订', kinds=['quake_revision'],
                                  subjects=['quake-123'], target='regional_watch')
        service.publish(session, **observation(kind='quake_revision', source='usgs', subject_id='quake-123',
                       title='修订观测', url='javascript:alert(1)', attributes={'magnitude': 6.1}))
        service.publish(session, **observation(kind='trade_observation', source='tradeview', title='月度数据',
                                               attributes={'matter_id':'study-1'}))
        snap = service.snapshot(session)
        assert {edge['target'] for edge in snap['edges']} == {'regional_watch','external_trade'}
        quake = next(row for row in snap['recent'] if row['source'] == 'usgs')
        assert quake['url'] == '' and quake['attributes']['magnitude'] == 6.1
        assert quake['observed_at'] == '2025-05-01T02:00:00.000000Z'
        for change in (dict(kind='not a type'), dict(mode='pretend'), dict(attributes={'body':'x'*40000})):
            with pytest.raises(ValueError):
                service.publish(session, **observation('bad', **change))
        with pytest.raises(ValueError):
            service.save_subscription(session, 'everything', label='无条件规则')


def test_concurrent_sources_retry_same_version(db):
    begin = Barrier(2)

    def publish_once():
        with Session(db) as session:
            begin.wait(timeout=5)
            item = service.publish(session, **observation())
            session.commit()
            return item.id

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [pool.submit(publish_once) for _ in range(2)]
        assert a.result(timeout=10) == b.result(timeout=10)
    with Session(db) as session:
        assert session.exec(select(func.count()).select_from(FlowDelivery)).one() == 1


def test_already_tracked_notice_reopens_for_unlabelled_attachment(db):
    with Session(db) as session:
        appendix = observation('a', kind='policy_attachment', title='附表及勘误')
        # An unrelated notice with similar filenames must not wake the research case.
        service.publish(session, **dict(appendix, subject_id='unrelated'))
        service.publish_many(session, [appendix, observation('b')])
        service.publish(session, **dict(appendix, version='c'))
        found = service.snapshot(session, target='external_trade')['recent']
        assert len(found) == 3 and {row['version'] for row in found} == {'a','b','c'}
        assert '已跟踪公告' in next(row['reason'] for row in found if row['version'] == 'c')
        service.save_subscription(session, service.DEFAULT_KEY, label='暂停', enabled=False, kinds=['policy_notice'])
        service.publish(session, **dict(appendix, version='last'))
        assert len(service.snapshot(session, target='external_trade')['recent']) == 3


def test_metrics_distinguish_logical_batches_from_raw_rows(db):
    with Session(db) as session:
        for i in range(2):
            service.publish(session, **observation(str(i), kind='gdelt_batch', source='gdelt',
                                                   attributes={'rows': 500, 'valid_rows': 486}))
        service.publish(session, **observation('empty', source='newsnow', kind='article'))
        counts = service.snapshot(session)['sources']
        assert counts[0] == dict(source='gdelt', kind='gdelt_batch', count=2, raw_rows=1000, valid_rows=972)
        assert counts[1]['raw_rows'] is None


def test_default_research_uses_actionable_changes_not_generic_finance_terms(db):
    with Session(db) as session:
        headlines = {
            'stocks': 'US stocks trade sideways on Friday',
            'events': 'The local port hosts a charity fair',
            'opinion': 'How trade shapes the future',
            'policy': 'India imposes export restrictions on industrial pumps',
            'shipping': 'Major export port closed after flooding',
            'noise': 'Officials denied reports of new export bans',
        }
        service.publish_many(session, [observation(key, kind='newsnow_item', source='newsnow', title=title)
                                        for key, title in headlines.items()])
        rows = service.snapshot(session, target='external_trade')['recent']
        assert {r['version'] for r in rows} == {'policy', 'shipping'}
        assert service.snapshot(session)['sources'][0]['count'] == len(headlines)
        broad = service.preview(session, '', rule=dict(sources=['newsnow'], terms=['trade']))
        assert broad['matched'] == 2

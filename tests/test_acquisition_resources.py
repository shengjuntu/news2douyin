from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from time import time

import pytest
from sqlmodel import Session, select

from news2douyin.intake import service as intake
from news2douyin.intake.models import FeedState
from news2douyin.policy_sources import fetch as policy_fetch, service as policies
from news2douyin.policy_sources.models import PolicySourceJob
from news2douyin.policy_sources.runtime import PolicySourceWorker
from news2douyin.scheduler.resources import AcquisitionResource, permit, resource_snapshot
from news2douyin.storage.db import init_db, make_engine
from test_postgres_integration import postgres_url
from news2douyin.storage.models import CollectJob, CollectProfile, ScheduleOccurrence, TaskRecord
from news2douyin.tasks.control import TaskConflict
from news2douyin.tasks.service import TaskService


@pytest.fixture(params=['sqlite', 'postgres'])
def arbiter_engine(request):
    if request.param == 'sqlite':
        yield request.getfixturevalue('engine')
        return
    database = make_engine(request.getfixturevalue('postgres_url'))
    init_db(database)
    try:
        yield database
    finally:
        database.dispose()


def test_independent_lanes_and_stale_owner(arbiter_engine, monkeypatch):
    engine = arbiter_engine
    monkeypatch.setenv('NEWS2DOUYIN_ACQUISITION_LIVE_SLOTS', '1')
    with permit(engine, 'worldnewsapi') as a, permit(engine, 'gdelt-history') as b, permit(engine, 'newsnow') as c:
        assert a and b and c
        with permit(engine, 'worldnewsapi') as same, permit(engine, 'gdelt-live') as live:
            assert not same and not live
        with permit(engine, 'gdelt-repair') as historical:
            assert not historical
        with Session(engine) as s:
            rows = {r['source']: r for r in resource_snapshot(s)}
            assert rows['gdelt-live']['state'] == rows['gdelt-repair']['state'] == 'waiting'
            assert rows['worldnewsapi']['deferrals'] == 1
    # An abandoned worker's slot is recovered without administrative intervention.
    with Session(engine) as s:
        row = s.get(AcquisitionResource, 'worldnewsapi')
        row.owner, row.active_until = 'abandoned', time() - 10
        s.commit()
    with permit(engine, 'worldnewsapi') as granted:
        assert granted


def test_concurrent_competing_workers_admit_once(arbiter_engine):
    engine = arbiter_engine
    barrier, occupied, release = Barrier(3), Event(), Event()
    def compete():
        barrier.wait(timeout=5)
        with permit(engine, 'newsnow') as granted:
            if granted:
                occupied.set()
                assert release.wait(5)
            else:
                release.set()
            return granted
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(compete) for _ in range(2)]
        barrier.wait(timeout=5)
        assert occupied.wait(5)
        assert sorted(f.result() for f in futures) == [False, True]


def test_busy_live_budget_preserves_intake_and_policy_jobs(engine, tmp_path, monkeypatch):
    monkeypatch.setenv('NEWS2DOUYIN_ACQUISITION_LIVE_SLOTS', '1')
    monkeypatch.setenv('NEWS2DOUYIN_POLICY_SOURCES_AUTO', '0')
    monkeypatch.setattr(policy_fetch, 'index', lambda _: pytest.fail('must wait for the budget'))
    monkeypatch.setattr(intake, 'discover', lambda _: pytest.fail('must wait for the budget'))
    with Session(engine) as s:
        s.merge(FeedState(key='gkg_english', enabled=True))
        s.commit()
    policies.queue_scan(engine, 'mofcom')
    with permit(engine, 'worldnewsapi'):
        assert not PolicySourceWorker(engine, tmp_path).step()
        assert not intake.step(engine, tmp_path, feed='gkg_english')
    with Session(engine) as s:
        job = s.exec(select(PolicySourceJob)).one()
        assert job.state == 'queued' and job.attempts == 0
        feed = s.get(FeedState, 'gkg_english')
        assert feed.lease == '' and feed.attempts == 0


@pytest.mark.parametrize('manual_first', [True, False])
def test_manual_and_cron_share_exact_queued_fetch(arbiter_engine, manual_first):
    engine = arbiter_engine
    with Session(engine) as s:
        s.add(CollectProfile(name='world', provider='worldnewsapi'))
        job = CollectJob(name='world-source', profile_name='world', cron_expr='* * * * *', timezone='UTC')
        s.add(job)
        s.commit()
        schedule = dict(job_id=job.id, occurrence_key='world:once', scheduled_at='2026-10-10T12:00:00Z')
    tasks = TaskService(engine)
    day = dict(date_str='2026-10-10', timezone='UTC')
    manual = lambda: tasks.submit('world', day, idempotency_key='same-request')
    cron = lambda: tasks.submit('world', scheduled=schedule)
    first, second = (manual(), cron()) if manual_first else (cron(), manual())
    assert first['task_id'] == second['task_id']
    assert manual()['task_id'] == cron()['task_id'] == first['task_id']
    with pytest.raises(TaskConflict):
        tasks.submit('world', {**day, 'language': 'fr'}, idempotency_key='same-request')
    tasks.cancel(first['task_id'])
    with Session(engine) as s:
        assert s.exec(select(TaskRecord)).one().status == 'cancelled'
        assert s.get(ScheduleOccurrence, schedule['occurrence_key']).status == 'cancelled'
    # A new manual refresh after termination creates a fresh observation.
    assert tasks.submit('world', day)['task_id'] != first['task_id']


def test_database_projection_waits_with_cursor_intact(arbiter_engine, tmp_path):
    from news2douyin.intake.models import IntakeBatch
    from news2douyin.intake.projection import project_step
    from test_intake_projection import archive, line

    engine = arbiter_engine
    storage = tmp_path / 'lake'
    # Idle polling allocates no permit.
    assert not project_step(engine, storage)
    with Session(engine) as s:
        assert not s.get(AcquisitionResource, 'gdelt-projection')
    stamp = '20261104120000'
    key = archive(engine, storage, [line(stamp, 1, 'Export news')], stamp)
    with permit(engine, 'newsnow-projection'):
        assert not project_step(engine, storage)
        with Session(engine) as s:
            batch = s.get(IntakeBatch, key)
            assert batch.projected_offset == 0 and batch.state == 'archived'
            assert s.get(AcquisitionResource, 'gdelt-projection').reason == '等待数据库投影时隙'
    assert project_step(engine, storage)
    with Session(engine) as s:
        assert s.get(IntakeBatch, key).projected_offset == 1


def test_world_quota_returns_single_worker_to_other_jobs(engine, tmp_path, monkeypatch):
    from news2douyin.tasks.worker import TaskWorker
    from news2douyin.storage.models import RunRecord

    monkeypatch.setenv('NEWS2DOUYIN_WORLDNEWS_MIN_INTERVAL_SECONDS', '600')
    with Session(engine) as s:
        s.add(CollectProfile(name='quota', provider='worldnewsapi'))
        s.add(CollectProfile(name='independent', provider='mock'))
        s.commit()
    tasks = TaskService(engine)
    one = tasks.submit('quota')
    two = tasks.submit('independent')
    with permit(engine, 'worldnewsapi'):
        pass
    worker = TaskWorker(engine, tmp_path)
    worker.execute(tasks.claim())
    waiting = tasks.get(one['task_id'])
    assert (waiting['status'], waiting['stage'], waiting['attempts']) == ('queued', 'waiting_resource', 0)
    with Session(engine) as s:
        assert not s.exec(select(RunRecord)).first()
    assert tasks.claim().task_id == two['task_id']
    assert tasks.claim() is None

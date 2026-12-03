"""The automatic schedule and manual queue share publications safely."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlmodel import Session

from news2douyin.world_radar import brief_runtime as runtime, briefing
from test_embedding_client import endpoint
from test_postgres_integration import postgres_url
from test_semantic_workflow import semantic_case


DAY = '2025-04-03'
DUE = datetime(2025, 4, 3, 23, 0, tzinfo=timezone.utc)
BEFORE = DUE - timedelta(minutes=1)


def fake_edition(indexed):
    return dict(indexed=indexed, highlights=[], coverage=[], overview=[], leads=[],
                embedding_count=0, pool_size=0, summary_state='extractive')


def test_latest_due_and_manual_share_one_worker(semantic_case, monkeypatch):
    app, _, _ = semantic_case
    worker = app.state.world_brief_worker
    monkeypatch.setenv('NEWS2DOUYIN_WORLD_BRIEF_AUTO_ENABLED', '1')
    monkeypatch.setenv('NEWS2DOUYIN_WORLD_BRIEF_TIME', '07:00')
    monkeypatch.setenv('NEWS2DOUYIN_WORLD_BRIEF_AUTO_USE_MODEL', '0')
    assert runtime._scheduled_day(BEFORE) == '2025-04-02'
    assert runtime._scheduled_day(DUE) == DAY

    seen = []
    def prepare(engine, date, *, use_model=False):
        seen.append((date, use_model))
        return fake_edition(1)
    monkeypatch.setattr(briefing, 'prepare', prepare)
    assert worker.step(BEFORE)
    assert worker.step(DUE)
    assert not worker.step(DUE)
    assert seen == [('2025-04-02', False), (DAY, False)]
    view = TestClient(app)
    assert DAY in view.get('/radar/world/brief').text

    runtime.request(app.state.engine, DAY, use_model=True, now=DUE)
    assert worker.step(DUE)
    assert not worker.step(DUE)
    with Session(app.state.engine) as session:
        assert briefing.read(session, DAY)['revision'] == 2
        assert runtime.job_view(session, DAY)['published_revision'] == 2
    assert seen[-1] == (DAY, True)


def test_lease_recovery_and_stale_publication(semantic_case, monkeypatch):
    app, _, _ = semantic_case
    engine = app.state.engine
    monkeypatch.setenv('NEWS2DOUYIN_WORLD_BRIEF_AUTO_ENABLED', '0')
    runtime.request(engine, DAY, use_model=False, now=DUE)
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: runtime._claim(engine, DUE), range(2)))
    (_, token, _) = next(c for c in claims if c)
    assert claims.count(None) == 1
    resumed = DUE + timedelta(seconds=runtime.LEASE + 1)
    _, replacement_token, _ = runtime._claim(engine, resumed)
    assert token != replacement_token
    runtime._finish(engine, DAY, token, DUE, resumed, fake_edition(999))
    with Session(engine) as session:
        assert briefing.read(session, DAY) is None
    runtime._finish(engine, DAY, replacement_token, resumed, resumed, fake_edition(7))
    with Session(engine) as session:
        assert briefing.read(session, DAY)['indexed'] == 7


def test_empty_automatic_edition_has_bounded_retries(semantic_case, monkeypatch):
    app, _, _ = semantic_case
    worker = app.state.world_brief_worker
    monkeypatch.setenv('NEWS2DOUYIN_WORLD_BRIEF_AUTO_ENABLED', '1')
    monkeypatch.setenv('NEWS2DOUYIN_WORLD_BRIEF_TIME', '07:00')
    monkeypatch.setattr(briefing, 'prepare', lambda *args, **kw: fake_edition(0))
    first, second = runtime.RETRY_SECONDS
    assert worker.step(DUE)
    assert not worker.step(DUE)
    with Session(app.state.engine) as session:
        assert briefing.read(session, DAY) is None
        assert '等待' in runtime.job_view(session, DAY)['error']
    assert worker.step(DUE + timedelta(seconds=first))
    assert worker.step(DUE + timedelta(seconds=first + second))
    with Session(app.state.engine) as session:
        assert briefing.read(session, DAY)['indexed'] == 0
        assert runtime.job_view(session, DAY)['state'] == 'ready'
    assert not worker.step(DUE + timedelta(seconds=first + second))

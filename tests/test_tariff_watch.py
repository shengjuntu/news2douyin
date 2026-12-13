"""Offline checks for baselines, revised data, evidence and editorial handoff."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_postgres_integration import postgres_url  # noqa: F401
from test_trade_policy import policy_database  # noqa: F401

from news2douyin.server.app import create_app
from news2douyin.server.tariff_watch import API, PAGE
from news2douyin.storage.models import Article
from news2douyin.tariff_watch import runtime
from news2douyin.tariff_watch.detect import compare
from news2douyin.tariff_watch.models import TariffWatch
from news2douyin.trade_needs.models import TradeResearchMatter

NOW = datetime(2026, 12, 13, 3, tzinfo=timezone.utc)
ARGS = {"reporter": "CHN", "partner": "NZL", "product": "大豆", "hs": "120190"}
ROUTE = PAGE + "/watch/156-554-120190"


def act(day="2026-12-12", before=3, after=0, delta=-3, **extra):
    return dict(
        {
            "effective": day,
            "before": before,
            "after": after,
            "delta": delta,
            "line": 3,
            "edition": "H6",
            "measure": "测试措施",
            "reference": "https://example.org/tariff",
        },
        **extra,
    )


def year(y, r, kind="MFN", edition="H6"):
    return {"year": y, "rate": r, "edition": edition, "kind": kind}


def snap(annual=(), actions=(), release="2026-12-13"):
    return {
        "wits_error": "",
        "annual": list(annual),
        "actions": list(actions),
        "wits": {"sha": "a" * 64, "batch": 1, "url": "https://example.org/wits"},
        "wto": {
            "sha": "b" * 64,
            "batch": 2,
            "member": "sheet",
            "filename": "example.csv",
            "release": release,
        }
        if actions
        else {},
    }


def test_compare_source_boundaries():
    today = NOW.date()
    state, items, _ = compare(
        {}, snap([year(2023, 2), year(2024, 1), year(2025, 0)], [act()]), today, 0
    )
    assert len(items) == 2 and all(i["historical"] for i in items)
    assert items[-1]["after"] == 0
    # Empty feed cannot erase the remembered series, no alert from identical re-release.
    state, items, _ = compare(state, snap(), today, 0)
    assert not items
    state, items, _ = compare(
        state, snap([year(2025, 0), year(2026, 2)], [act(line=15)]), today, 0
    )
    assert [i["kind"] for i in items] == ["annual"] and not items[0]["historical"]
    state, items, _ = compare(
        state, snap([year(2026, 3)], [act(after=1, delta=-2)]), today, 0
    )
    assert [i["kind"] for i in items] == ["wto_revision", "wits_revision"]
    assert items[-1]["before"] == 2 and items[-1]["from_year"] == 2026
    with pytest.raises(ValueError):
        compare(state, snap(actions=[act()], release="2026-12-01"), today, 0)


def test_no_bridging_gaps_missing_rates_editions_or_methods():
    for series in [
        [year(2022, 1), year(2024, 2)],
        [year(2025, 0), year(2026, None)],
        [year(2024, 0), year(2025, 3, kind="PREF")],
        [year(2025, 1), year(2026, 2, edition="H5")],
    ]:
        assert compare({}, snap(series), NOW.date(), 0)[1] == []
    state, items, skip = compare(
        {},
        snap(actions=[act(after=1), act("2025-01-01", before=None, delta=None)]),
        NOW.date(),
        0,
    )
    assert not items and skip == 2
    assert not compare(
        state, snap(actions=[act(), act(after=1, delta=-2)]), NOW.date(), 0
    )[1]
    assert not compare(state, snap(actions=[act()]), NOW.date(), 4)[1]
    assert (
        compare(state, snap(actions=[act(delta=None)]), NOW.date(), 3)[1][0]["delta"]
        == -3
    )


def test_durable_editor_flow(tmp_path, monkeypatch, policy_database):  # noqa: F811
    monkeypatch.setenv("NEWS2DOUYIN_TRADE_VIEW_BASE_URL", "http://inside.example:7000")
    monkeypatch.setenv(
        "NEWS2DOUYIN_TRADE_VIEW_PUBLIC_URL", "https://outside.example/edge"
    )
    monkeypatch.setenv("NEWS2DOUYIN_TRADE_VIEW_API_KEY", "test-hidden-key")
    app = create_app(db_url=policy_database, storage_root=str(tmp_path))
    c = TestClient(app)
    worker = app.state.tariff_worker
    sample = snap([year(2023, 2), year(2024, 1)])

    def fake(w, item=None):
        if item:
            return {"trade": {"reason": "无记录"}, "companies": []}
        return sample

    monkeypatch.setattr(runtime, "fetch", fake)
    with Session(app.state.engine) as s:
        s.add(
            Article(
                article_key="qa", title="大豆样例报道", url="https://example.org/report"
            )
        )
        s.add(
            Article(article_key="qa2", title="大豆错误链接", url="javascript:alert(1)")
        )
        s.commit()
    assert (
        c.post(
            PAGE + "/watch", data=ARGS, headers={"Origin": "https://elsewhere.invalid"}
        ).status_code
        == 403
    )
    assert c.post(PAGE + "/watch", data=ARGS | {"partner": "156"}).status_code == 422
    assert c.post(PAGE + "/watch", data=ARGS).status_code == 200
    assert worker.step(NOW) and worker.step(NOW)
    assert not worker.step(NOW)
    assert c.get(API).json()["counts"] == {"all": 1, "history": 1}
    assert "大豆样例报道" in c.get(PAGE + "?tab=history").text
    assert "javascript:alert" not in c.get(PAGE + "?tab=history").text
    sample = snap(actions=[act()])
    assert c.post(ROUTE, data={"action": "check"}).status_code == 200
    assert worker.step(NOW) and worker.step(NOW)
    a = c.get(API).json()["ideas"][0]
    assert a["e"]["after"] == 0 and not a["pending"]
    page = c.get(PAGE).text
    assert (
        "outside.example/edge/tariffs/" in page
        and "inside.example" not in page
        and "test-hidden-key" not in page
    )
    assert "1 条待研判" in c.get("/radar/trade-policy").text
    assert "batch=2" in a["url"] and "partner=554" in a["url"]
    assert (
        worker.step(NOW + timedelta(hours=7))
        and c.get(API).json()["counts"]["all"] == 2
    )
    link = PAGE + "/idea/" + a["key"]
    for action, status in [("read", "read"), ("restore", "new")]:
        assert c.post(link, data={"action": action}).status_code == 200
        assert c.get(API + "?tab=" + status).json()["ideas"][0]["key"] == a["key"]
    for _ in range(2):
        reply = c.post(link, data={"action": "select"})
        assert reply.status_code == 200 and "trade-needs" in str(reply.url)
    with Session(app.state.engine) as s:
        rows = s.exec(select(TradeResearchMatter)).all()
        assert len(rows) == 1 and "批次 2" in rows[0].note
    c.post(ROUTE, data={"action": "pause"})
    assert not worker.step(NOW + timedelta(days=1))
    c.post(ROUTE, data={"action": "resume"})

    def broken(*a):
        raise TimeoutError("confidential")

    monkeypatch.setattr(runtime, "fetch", broken)
    assert worker.step(NOW + timedelta(days=1))
    with Session(app.state.engine) as s:
        w = s.get(TariffWatch, "156-554-120190")
        assert (
            w.error and "confidential" not in w.error and json.loads(w.state)["actions"]
        )
        assert w.due == (NOW + timedelta(days=1, minutes=30)).timestamp()


def test_no_implicit_server_connection(tmp_path, monkeypatch):
    monkeypatch.delenv("NEWS2DOUYIN_TRADE_VIEW_BASE_URL", raising=False)
    monkeypatch.setenv("NEWS2DOUYIN_TRADE_VIEW_PUBLIC_URL", "https://outside.example")
    app = create_app(db_url=f"sqlite:///{tmp_path}/qa.db", storage_root=str(tmp_path))
    c = TestClient(app)
    assert "尚未连接" in c.post(PAGE + "/watch", data=ARGS).text
    assert not app.state.tariff_worker.step(NOW)
    assert not c.get(API).json()["configured"]


def test_curated_revisions_and_backfill_do_not_promote_older_dates(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NEWS2DOUYIN_TRADE_VIEW_BASE_URL", "http://inside.example")
    app = create_app(
        db_url=f"sqlite:///{tmp_path}/changes.db", storage_root=str(tmp_path)
    )
    client = TestClient(app)
    worker = app.state.tariff_worker
    sample = snap()
    monkeypatch.setattr(runtime, "fetch", lambda w, item=None: sample)
    assert client.post(PAGE + "/watch", data=ARGS).status_code == 200 and worker.step(
        NOW
    )
    sample = snap(actions=[act("2015-01-01"), act()])
    assert worker.step(NOW + timedelta(hours=7))
    x = client.get(API).json()
    assert x["counts"] == {"history": 1, "new": 1, "all": 2}
    first = x["ideas"][0]
    assert first["e"]["date"] == "2026-12-12"
    sample = snap(actions=[act(after=5, delta=2)])
    assert worker.step(NOW + timedelta(hours=14))
    x = client.get(API).json()
    assert x["counts"] == {"history": 2, "new": 1, "all": 3}
    second = x["ideas"][0]
    assert second["kind"] == "wto_revision" and second["e"]["previous"]["after"] == 0
    past = client.get(PAGE + "?tab=history")
    assert "此版本已被修订" in past.text
    assert (
        client.post(
            PAGE + "/idea/" + first["key"], data={"action": "select"}
        ).status_code
        == 409
    )
    assert "修订前记录" in client.get(PAGE).text


def test_partial_data_failure_and_pausing_while_checking(tmp_path, monkeypatch):
    monkeypatch.setenv("NEWS2DOUYIN_TRADE_VIEW_BASE_URL", "http://inside.example")
    app = create_app(
        db_url=f"sqlite:///{tmp_path}/partial.db", storage_root=str(tmp_path)
    )
    c = TestClient(app)
    w = app.state.tariff_worker
    sample = snap([year(2025, 0)])
    monkeypatch.setattr(runtime, "fetch", lambda *a: sample)
    assert c.post(PAGE + "/watch", data=ARGS).status_code == 200 and w.step(NOW)
    sample = snap(actions=[act()]) | {"wits_error": "upstream unavailable"}
    assert w.step(NOW + timedelta(hours=7))
    assert c.get(API).json()["counts"]["new"] == 1
    with Session(app.state.engine) as s:
        stored = s.get(TariffWatch, "156-554-120190")
        assert "2025" in json.loads(stored.state)["years"] and stored.error

    def pause(*args):
        c.post(ROUTE, data={"action": "pause"})
        return snap(actions=[act("2026-12-13")])

    monkeypatch.setattr(runtime, "fetch", pause)
    assert w.step(NOW + timedelta(hours=8))
    saved = c.get(API).json()
    assert not saved["watches"][0]["enabled"] and saved["counts"]["all"] == 1

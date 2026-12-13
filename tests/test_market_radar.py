import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_postgres_integration import postgres_url  # noqa: F401
from test_trade_policy import policy_database  # noqa: F401

from news2douyin.server import market_radar as radar
from news2douyin.server.app import create_app
from news2douyin.tariff_watch.models import MarketReview
from news2douyin.trade_needs.models import TradeResearchMatter

PAGE = radar.PAGE
ID = "a" * 64
ROW = {
    "hs": "010121",
    "day": "2023",
    "reporter": "392",
    "partner": "000",
    "edition": "H6",
    "before": 3,
    "after": 0,
    "delta": -3,
    "lines": [3, 2],
    "name": "<img src=x onerror=alert(1)>",
    "topic": "活动物",
}
GROUP = {
    "id": ID,
    "source": "WITS",
    "day": "2023",
    "reporter": "392",
    "topics": ["活动物"],
    "sample": ROW,
    "direction": -1,
    "first": "2026-12-13T00:00:00+00:00",
    "lines_changed": 1,
    "size": 1,
    "partners": 1,
    "peak": 3,
}


def reply(suffix="", query=None, payload=None):
    if payload:
        return {}
    if suffix:
        return {
            "group": GROUP,
            "items": [ROW],
            "evidence": {
                "sha": ["x", "y"],
                "urls": [
                    "https://wits.worldbank.org/a",
                    "https://wits.worldbank.org/b",
                ],
            },
            "total": 1,
        }
    return {
        "plan": {
            "status": "done",
            "mode": "custom",
            "period": 0,
            "codes": ["392"],
            "year": 2023,
            "done": 3,
            "states": {"392": "ok"},
            "total": 3,
            "failed": {},
            "missing": [],
        },
        "coverage": {
            "392": {"year": 2023, "comparable": 15, "changes": 1, "unmatched": 0}
        },
        "items": [GROUP],
        "total": 1,
    }


def test_market_flow(policy_database, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(radar, "exchange", reply)
    app = create_app(db_url=policy_database, storage_root=str(tmp_path))
    c = TestClient(app)
    assert "全市场发现" in c.get("/radar/trade-policy").text
    p = c.get(PAGE)
    assert p.status_code == 200 and "日本" in p.text and "2023" in p.text
    path = PAGE + "/" + ID
    detail = c.get(path)
    assert "3 → 2" in detail.text and "<img src=x" not in detail.text
    assert "hs=010121" in detail.text and "reporter=392" in detail.text
    assert (
        "392 · 日本" in c.get(radar.WATCH + "?hs=010121&reporter=392&partner=000").text
    )
    assert (
        c.post(
            path,
            data={"action": "read"},
            headers={"Origin": "https://elsewhere.example"},
        ).status_code
        == 403
    )
    assert "撤销已阅" in c.post(path, data={"action": "read"}).text
    assert "标为已阅" in c.post(path, data={"action": "restore"}).text
    for _ in range(2):
        r = c.post(path, data={"action": "select"})
        assert r.status_code == 200 and "trade-needs" in str(r.url)
    assert "打开研究事项" in c.get(PAGE).text
    with Session(app.state.engine) as s:
        matters = s.exec(select(TradeResearchMatter)).all()
        assert len(matters) == 1 and "010121" in matters[0].note
        assert s.get(MarketReview, ID).evidence


def test_server_only_configuration_and_start(tmp_path, monkeypatch):
    monkeypatch.delenv("NEWS2DOUYIN_TRADE_VIEW_BASE_URL", raising=False)
    monkeypatch.setenv("NEWS2DOUYIN_TRADE_VIEW_API_KEY", "private-key")
    app = create_app(db_url=f"sqlite:///{tmp_path}/m.db", storage_root=str(tmp_path))
    c = TestClient(app)
    p = c.get(PAGE)
    assert "NEWS2DOUYIN_TRADE_VIEW_BASE_URL" in p.text and "private-key" not in p.text
    calls = []

    def capture(*args, **kwargs):
        calls.append(kwargs)
        return reply(*args, **kwargs)

    monkeypatch.setattr(radar, "exchange", capture)
    url = PAGE + "/plan"
    c.post(url, data={"action": "start", "mode": "custom", "codes": "XYZ"})
    assert not calls
    c.post(
        url,
        data={
            "action": "start",
            "mode": "custom",
            "codes": "CHN,392",
            "period": 7,
            "year": 2023,
        },
    )
    assert calls[0]["payload"]["codes"] == ["156", "392"]
    assert c.get(PAGE + "?source=WITS&hs=0101&minimum=0.2").status_code == 200
    assert calls[-1]["query"]["hs"] == "0101"
    assert c.get(PAGE + "?hs=123").status_code == 422
    assert c.get(PAGE + "/bad").status_code == 404


def test_server_denies_redirect_and_auth_leaks(monkeypatch):
    monkeypatch.setenv(
        "NEWS2DOUYIN_TRADE_VIEW_BASE_URL", "https://internal.invalid/proxy"
    )
    monkeypatch.setenv("NEWS2DOUYIN_TRADE_VIEW_API_KEY", "private-key")

    def request(s, method, url, **kw):
        assert url == "https://internal.invalid/proxy/api/v1/tariffs/discovery"
        assert not kw["allow_redirects"] and not s.trust_env
        assert kw["headers"]["X-API-Key"] == "private-key"
        out = radar.requests.Response()
        out.status_code = 302
        out._content_consumed = True
        return out

    monkeypatch.setattr(radar.requests.Session, "request", request)
    with pytest.raises(radar.HTTPException) as ex:
        radar.exchange()
    assert "private-key" not in str(ex.value)


def test_shortlist_roundup():
    from datetime import date

    items = []
    for n, day, hs in [
        ("1", "2026-12-14", "010110"),
        ("2", "2026-12-13", "010121"),
        ("3", "2023-01-01", "110111"),
        ("4", "2026-12-15", "230123"),
        ("5", "2026-12-09", "680412"),
        ("6", "2026-12-13", "530100"),
    ]:
        items.append(
            GROUP
            | {
                "id": n * 64,
                "source": "WTO",
                "day": day,
                "sample": ROW | {"hs": hs},
                "previous_run": n == "6",
            }
        )
    out = radar.shortlist(items, {"4" * 64}, date(2026, 12, 13))
    assert [x["id"] for x in out] == ["2" * 64, "5" * 64, "3" * 64]

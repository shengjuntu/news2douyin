"""No network, no external packages or production credentials."""

from concurrent.futures import ThreadPoolExecutor
import json
import secrets

from fastapi.testclient import TestClient
import pytest
from tools.check_knowledge_probe import vietnam
from news2douyin.server import wiki_probe as kp, wiki_budget, wiki_dispatch_remote as rd


class Probe:
    def __init__(self, client):
        self.binding = client.binding
        self.port = client.port
        self.error = ""
        self.state = "running"
        self.started = 0
        self.stopped = 0
        self.lost = False
        self.reject = False
        self.scopes = [
            dict(id="vn-example", nodes=4, suffix="vn", partial=True, rid="test")
        ]
        self.job = {}
        self.calls = []

    def call(self, tool, **a):
        self.calls.append(tool)
        if tool == "status":
            return dict(
                version="0.10.0",
                api="v1",
                scopes=self.scopes,
                models=[],
                allow_network=True,
            )
        if tool == "research_start":
            self.started += 1
            if self.reject:
                raise kp.Rejected("拒绝")
            self.job = dict(
                a,
                id=secrets.token_hex(10),
                models=a["models_selected"],
                stage="查找依据",
                revision=1,
                stats=dict(read=1, total=1, reviewed=0, with_body=0),
                goals=[],
                replay=False,
            )
            if self.lost:
                raise kp.RemoteError("未确认")
            return dict(id=self.job["id"])
        if tool == "research_list":
            return dict(items=[self.job])
        if tool == "research_get":
            return dict(self.job, status=self.state)
        if tool == "research_stop":
            self.stopped += 1
            return {}
        if tool == "preview":
            return dict(
                source_id=self.job["id"],
                title=self.job["question"],
                kind="research",
                revision=1,
                problem="",
                digest="correct",
                report=dict(summary="未取得正式条文", unresolved="仍待补证"),
                entries=[],
                gaps=["仍待补证"],
                sample=True,
            )
        raise AssertionError(tool)


@pytest.fixture
def setup(tmp_path):
    app, q = vietnam(tmp_path, secrets.token_hex(20), 8765)
    app.state.wiki_probe = stub = Probe(app.state.wiki_probe)
    s = app.state.wiki_dispatch
    p = wiki_budget.saved_plan(s.core, kp.jobs.goals.local_day().isoformat())
    data = dict(
        scope="vn-example",
        token=p["token"],
        revision=p["revision"],
        day=p["day"],
        confirmed=True,
    )
    with TestClient(app) as c:
        yield c, s, stub, kp.ROOT + "/question/" + str(q), data


def start(c, url, data):
    r = c.post(url, data=data, follow_redirects=False)
    assert r.status_code == 303, r.text[-600:]
    return r.headers["location"]


def test_readonly_and_guards(setup):
    c, s, p, url, data = setup
    assert "补充研究" in c.get("/wiki/discovery").text
    assert p.calls == []
    page = c.get(url)
    assert "开始研究" in page.text and page.headers["referrer-policy"] == "same-origin"
    assert p.calls == ["status"]
    assert (
        c.post(url, data=data, headers={"Origin": "https://example.org"}).status_code
        == 403
    )
    for value in [
        {"confirmed": False},
        {"revision": 999},
        {"token": "old"},
        {"scope": "other"},
        {"online": True},
        {"model": 0},
    ]:
        assert c.post(url, data={**data, **value}).status_code == 409
    s.config.limit = 1
    assert c.post(url, data=data).status_code == 409
    p.scopes = []
    assert c.post(url, data=data).status_code == 409
    assert p.started == 0
    assert not s.board()["approved"]


def test_lost_receipt_exact_match_and_late_result(setup):
    c, s, p, url, data = setup
    p.lost = True
    run = start(c, url, data)
    key = run.split("/")[-1]
    assert "待核对" in c.get(run).text
    assert start(c, url, data) == run and p.started == 1
    sync = dict(action="sync", attempt=1)
    old = p.job["question"]
    p.job["question"] = "其他题目"
    assert c.post(run, data=sync).status_code == 409
    p.job["question"] = old
    assert c.post(run, data=sync).status_code == 200
    assert kp.lookup(s, key)[0]["remote"] == p.job["id"]
    p.job["country"] = "us"
    assert c.post(run, data=sync).status_code == 409
    p.job["country"] = "vn"
    assert c.post(run, data=dict(action="stop", attempt=1)).status_code == 200
    assert p.stopped == 1
    p.state = "done"
    assert c.post(run, data=sync).status_code == 200
    assert kp.lookup(s, key)[0]["state"] == "canceled"
    assert (
        c.post(
            run, data=dict(action="submit", attempt=1, fingerprint="correct")
        ).status_code
        == 409
    )


def test_double_click_and_report_integrity(setup):
    c, s, p, url, data = setup
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(lambda _: start(c, url, data), range(2))
    assert a == b and p.started == 1
    key = a.split("/")[-1]
    j, _ = kp.lookup(s, key)
    assert s.board()["spent"] == j["cost"]
    assert key in c.get("/wiki/discovery").text
    p.state = "done"
    assert c.post(a, data=dict(action="sync", attempt=1)).status_code == 200
    j, _ = kp.lookup(s, key)
    with pytest.raises(ValueError, match="演练"):
        kp.preview(p, dict(j, mode="live"))
    with pytest.raises(ValueError, match="原 KnowledgeProbe"):
        kp.fb.receive(s, key, 1, kp.Report(summary="无", unresolved="无"))
    post = dict(action="submit", attempt=1, fingerprint="wrong")
    assert c.post(a, data=post).status_code == 409
    post["fingerprint"] = "correct"
    assert c.post(a, data=post).status_code == 200
    assert c.post(a, data=post).status_code == 200
    assert kp.fb.queue(s, state="pending")["total"] == 1
    assert key in c.get("/wiki/todo").text


def test_retry_only_failed_and_attempt_check(setup):
    c, s, p, url, data = setup
    p.reject = True
    run = start(c, url, data)
    j, _ = kp.lookup(s, run.split("/")[-1])
    assert j["state"] == "failed"
    p.reject = False
    repeat = dict(data, retry=j["id"], previous=1)
    assert start(c, url, repeat) == run
    assert c.post(url, data=repeat).status_code == 409
    assert c.post(run, data=dict(action="sync", attempt=1)).status_code == 409
    assert s.board()["spent"] == 2 * j["cost"]


def test_approval_and_disabled_service(setup):
    c, s, p, url, data = setup
    s.config.mode = "live"
    s.config.operator = secrets.token_hex(20)
    r = c.post(url, data=data)
    assert r.status_code == 403 and s.config.operator not in r.text and not p.started
    assert "子图" in c.get(url).text
    assert kp.Client(rd.Config({}), {}).error
    assert kp.Client(s.config, dict(NEWS2DOUYIN_KP_AGENT_TOKEN=s.config.operator)).error

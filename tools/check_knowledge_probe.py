"""Isolated Vietnam exercise. Use a trusted checkout of KnowledgeProbe 0.10.0."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from threading import Thread, BoundedSemaphore
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]


def vietnam(root, token, port):
    from tools import wiki_inbox_preview as preview
    from news2douyin.server import wiki_dispatch_remote as rd, wiki_goals as goals
    from news2douyin.server import wiki_probe as kp, wiki_framework as fw, wiki_budget

    cfg = rd.Config(
        {rd.PREFIX + "MODE": "sandbox", rd.PREFIX + "TOKEN": secrets.token_hex(20)}
    )
    app = preview.build(root, dict(config=cfg))
    app.state.wiki_feedback_sandbox = True
    app.state.wiki_probe = kp.Client(
        cfg, {"NEWS2DOUYIN_KP_PORT": str(port), "NEWS2DOUYIN_KP_AGENT_TOKEN": token}
    )
    app.state.wiki_inbox.scan()
    core = app.state.wiki_core
    for title, body in [
        ("越南工贸部", "越南政府机构演练资料，职责条文有待核对。参见 [[越南]]。"),
        ("越南", "演练用国家概览。"),
    ]:
        from news2douyin.server import wiki_pages

        wiki_pages.store(root, title + ".md", "# " + title + "\n\n" + body, "")
    app.state.wiki_inbox.scan()
    rule = dict(
        scope="focus", domain="政府机构", subjects="越南", priority=5, target=1, days=90
    )
    goals.commit(core, goals.preview(core, **rule)["token"], **rule)
    fw.apply_templates(core, "越南", ["gov-agencies"], 1, 5)
    data = wiki_budget.preview(core)
    wiki_budget.commit(core, data["token"], data["revision"])
    item = next(r for r in data["rows"] if r["question_id"])
    return app, item["question_id"]


@contextmanager
def local_probe(root, token):
    from connect.http import handle
    from connect.tools import Catalog
    from sources.registry import Registry
    from monitor.engine import Monitor
    from research.jobs import Tasks

    registry = Registry(root, {})
    tasks = Tasks(registry)
    catalog = Catalog(tasks, Monitor(registry), "0.10.0", {"KP_AGENT_TOKEN": token})
    guard = BoundedSemaphore(2)
    ui = secrets.token_hex(32)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            return handle(
                self, catalog, "127.0.0.1:" + str(server.server_port), ui, guard
            )

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield tasks, server.server_port
        finally:
            server.shutdown()
            thread.join(5)


def exercise(root):
    from fastapi.testclient import TestClient
    from news2douyin.server import (
        wiki_probe as kp,
        wiki_budget,
        wiki_feedback_review as review,
    )

    token = secrets.token_hex(24)
    with local_probe(root / "kp", token) as (tasks, port):
        app, qid = vietnam(root / "news", token, port)
        svc = app.state.wiki_dispatch
        with TestClient(app) as c:
            plan = wiki_budget.saved_plan(
                svc.core, kp.jobs.goals.local_day().isoformat()
            )
            url = kp.ROOT + "/question/" + str(qid)
            assert "vn-example" in c.get(url).text
            assert not tasks.history()
            payload = dict(
                day=plan["day"],
                token=plan["token"],
                revision=plan["revision"],
                scope="vn-example",
                sites=6,
                confirmed=True,
            )
            response = c.post(url, data=payload, follow_redirects=False)
            assert response.status_code == 303, response.text[-900:]
            run = response.headers["location"]
            key = run.rsplit("/", 1)[1]
            assert (
                c.post(url, data=payload, follow_redirects=False).headers["location"]
                == run
            )
            assert len(tasks.history()) == 1
            job = tasks.history()[0]
            for _ in range(180):
                j = tasks.get(job["id"])
                if j["status"] != "running":
                    break
                time.sleep(0.25)
            assert j["status"] == "done", j.get("stage")
            r = c.post(run, data={"attempt": 1, "action": "sync"})
            assert r.status_code == 200 and "送审预览" in r.text, r.text[-1400:]
            assert token not in r.text
            g = j["goals"][0]
            pairs = [e for e in g["body"] if not e["kind"].startswith("table")]
            assert pairs, [(e["kind"], e["id"]) for e in g["body"]]
            chosen = next(
                (
                    e
                    for e in pairs
                    if "moit.gov.vn" in e["url"] and e["kind"] == "paragraph"
                ),
                pairs[0],
            )
            tasks.decide(
                j["id"],
                g["id"],
                "accepted",
                [chosen["id"]],
                "演练核对记录，需复核正式职责条文。",
                j["revision"],
            )
            bound, _ = kp.lookup(svc, key)
            preview = kp.preview(app.state.wiki_probe, bound)
            assert preview["sample"] and preview["report"], (
                preview["problem"],
                chosen["kind"],
            )
            post = dict(action="submit", attempt=1, fingerprint=preview["digest"])
            for _ in range(2):
                r = c.post(run, data=post)
                assert r.status_code == 200 and "研究摘要" in r.text, r.text[-600:]
            assert key in c.get("/wiki/todo").text
            d = review.detail(svc, key)
            assert d["q"].id == qid and d["f"].state == "pending"
            assert not d["f"].version
            r = c.post(
                "/wiki/feedback/" + key,
                data=dict(
                    action="post",
                    token=d["token"],
                    selected=[0],
                    level=1,
                    note="演练过账验证，原文仍需核对。",
                    ack=True,
                ),
            )
            d = review.detail(svc, key)
            assert r.status_code == 200 and d["f"].state == "posted", (
                r.status_code,
                r.text[-500:],
            )
            # Attach the script tables only in the temporary integration database.
            from news2douyin.storage.db import init_db
            from news2douyin.video.workbench import script_detail
            from sqlmodel import Session

            app.state.engine = svc.core.engine
            init_db(svc.core.engine)
            path = "/wiki/feedback/" + key + "/draft"
            assert (
                c.post(
                    path,
                    data={"token": d["token"]},
                    headers={"Origin": "https://example.org"},
                ).status_code
                == 403
            )
            targets = [
                c.post(path, data={"token": d["token"]}, follow_redirects=False)
                for _ in range(2)
            ]
            assert all(r.status_code == 303 for r in targets), targets[0].text[:300]
            assert targets[0].headers["location"] == targets[1].headers["location"]
            with Session(svc.core.engine) as s:
                script = script_detail(s, targets[0].headers["location"].split("/")[-1])
                assert "越南" in script["document"]["title"]
                assert (
                    script["document"]["segments"][0]["text"] == d["items"][0]["value"]
                )
                assert script["document"]["segments"][0]["kind"] == "analysis"
                assert script["sources"][0]["excerpt"] == d["items"][0]["quote"]
            r = c.post(
                "/wiki/feedback/" + key,
                data=dict(action="withdraw", token=d["token"], note="演练后撤回。"),
            )
            assert (
                r.status_code == 200
                and review.detail(svc, key)["f"].state == "withdrawn"
            )
            print(
                json.dumps(
                    dict(
                        country="vn",
                        tasks=len(tasks.history()),
                        sites=j["stats"]["read"],
                        refs=len(preview["entries"]),
                        review="pending -> posted -> draft -> withdrawn",
                        offline=True,
                    )
                )
            )


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(
            "python tools/check_knowledge_probe.py /path/to/knowledge-probe-v0.10.0"
        )
    for k in list(os.environ):
        if k.startswith(("NEWS2DOUYIN_", "KP_")):
            os.environ.pop(k)
    sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
    with TemporaryDirectory() as tmp:
        exercise(Path(tmp))

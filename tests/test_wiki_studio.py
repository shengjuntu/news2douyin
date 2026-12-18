"""Check the exact boundary between human decisions and the script editor."""

from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlmodel import Session, select
from news2douyin.server import (
    wiki_feedback_review as review,
    wiki_feedback as fb,
    wiki_studio,
)
from news2douyin.video import workbench as wb
from news2douyin.storage.models import ScriptPackage
from news2douyin.storage.db import init_db
from test_wiki93 import client
from test_trade_policy import policy_database
from test_postgres_integration import postgres_url
from test_wiki_feedback import finish, report, post, SAMPLE


def test_script_only_adopted_evidence(client):
    svc, key, _ = finish(client)
    init_db(svc.core.engine)
    guess = dict(SAMPLE, kind="inference", predicate="全年预测", value="130")
    refused = dict(
        SAMPLE,
        predicate="未经采纳",
        value="禁止写入",
        quote="禁止写入",
        url="https://example.org/rejected",
    )
    second = dict(SAMPLE, url="https://example.net/statement", source="另一份材料")
    fb.receive(
        svc,
        key,
        1,
        report(SAMPLE, refused, guess, second, unresolved="还缺下一季度的统计"),
    )
    old = review.detail(svc, key)["token"]
    with pytest.raises(ValueError):
        wiki_studio.draft(svc, key, old)
    post(svc, key, selected=[0, 2, 3])
    with pytest.raises(ValueError):
        wiki_studio.draft(svc, key, old)
    token = review.detail(svc, key)["token"]
    with ThreadPoolExecutor(2) as pool:
        a, b = list(pool.map(lambda _: wiki_studio.draft(svc, key, token), range(2)))
    assert a == b
    with Session(svc.core.engine) as s:
        assert len(s.exec(select(ScriptPackage)).all()) == 1
        data = wb.script_detail(s, a)
        assert "禁止写入" not in str(data)
        assert data["editorial"]["gaps"][0] == "还缺下一季度的统计"
        assert "还缺" not in data["document"]["script_text"]
        assert data["sources"][0]["excerpt"] == SAMPLE["quote"]
        assert data["sources"][0]["url"] == SAMPLE["url"]
        assert data["sources"][1]["is_duplicate"]
        assert len(data["document"]["segments"]) == 2 and len(data["sources"]) == 3
        assert data["document"]["segments"][0]["evidence_ids"] == ["E1", "E3"]
        assert data["document"]["segments"][1]["kind"] == "analysis"
        data["document"]["segments"][1]["kind"] = "fact"
        with pytest.raises(ValueError, match="事实段"):
            wb._validate_sources(data["document"], data["sources"], data["editorial"])
    review.decide(svc, key, token, "withdraw", "需更正原文。")
    with pytest.raises(ValueError):
        wiki_studio.draft(svc, key, token)
    with Session(svc.core.engine) as s:
        assert wb.script_detail(s, a)["sources"][0]["excerpt"] == SAMPLE["quote"]


def test_pg_approved_script_and_studio(policy_database, tmp_path):
    from fastapi.testclient import TestClient
    from news2douyin.server.app import create_app

    app = create_app(db_url=policy_database, storage_root=str(tmp_path))
    try:
        with TestClient(app) as c:
            app.state.wiki_inbox.scan()
            svc, key, _ = finish(c)
            fb.receive(svc, key, 1, report(SAMPLE, unresolved="下一年度数据尚未披露"))
            post(svc, key)
            token = review.detail(svc, key)["token"]
            package = wiki_studio.draft(svc, key, token)
            page = c.get("/scripts/" + package)
            assert page.status_code == 200 and "下一年度数据尚未披露" in page.text
            assert SAMPLE["quote"] in page.text and SAMPLE["url"] in page.text
            assert "/scripts/" + package in c.get("/studio").text
            assert c.get("/wiki/discovery").status_code == 200
    finally:
        app.state.engine.dispose()

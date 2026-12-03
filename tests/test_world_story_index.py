from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlmodel import Session, select
from news2douyin.world_radar.index import index_rows, list_stories, remove_event, remove_rows, story_detail
from news2douyin.world_radar.models import WorldStorySource
from test_postgres_integration import postgres_url
from test_world_radar_developments import radar_db


def card(key, *, day="2026-11-25", raw="wire", revision=1, local="port", kind="transport", hour=6):
    url = "https://example.com/" + raw
    path = "/articles/" + raw + "?revision=" + str(revision)
    return dict(key=key, event_key=local, occurred_on=day, observed_at=f"2026-11-25T{hour:02}:00:00Z",
                title="Port progress " + key, country="tr", category=kind, categories=[kind, "industry"],
                source_kind="local" if local else "gdelt",
                sources=[dict(url=url, path=path, title="Wire", excerpt="Pinned evidence")])


def page(session, **kw):
    return list_stories(session, start_day="2026-11-25", end_day="2026-11-25", **kw)


def test_cross_window_counts_retry_revision_and_cleanup(radar_db):
    a = card("plan", day="2026-11-23")
    b = card("close")
    c = card("unrelated", local="other", hour=4)
    assert index_rows(radar_db, [a, b, c]) == 3
    assert index_rows(radar_db, [b, c, a]) == 0
    baseline = page(radar_db)
    assert baseline["total"] == 2 and baseline["items"][0]["title"] == b["title"]
    sid = baseline["items"][0]["id"]
    assert page(radar_db, country="de", category="industry")["total"] == 0
    assert page(radar_db, country="tr", category="industry", limit=1, offset=1)["items"][0]["title"] == c["title"]
    assert story_detail(radar_db, sid, limit=1, offset=1)["items"][0]["key"] == "plan"
    assert index_rows(radar_db, [card("close", kind="disaster", revision=2)]) == 1
    updated = story_detail(radar_db, sid)["items"]
    assert updated[0]["sources"][0]["path"].endswith("revision=2")
    assert updated[1]["sources"][0]["path"].endswith("revision=1")
    assert [row["title"] for row in page(radar_db, category="transport")["items"]] == [c["title"]]
    assert remove_event(radar_db, "port", keep_keys=["close"]) == 1
    assert story_detail(radar_db, sid)["total"] == 1
    assert remove_rows(radar_db, ["close", "missing"]) == 1
    assert story_detail(radar_db, sid) is None
    assert len(radar_db.exec(select(WorldStorySource)).all()) == 1


def test_official_duplicates_across_pages_keep_all_evidence(radar_db):
    a = dict(card("gdelt:1", local="", raw="first"), action_signature="same")
    b = dict(card("gdelt:2", local="", raw="second"), action_signature="same")
    index_rows(radar_db, [a])
    before = page(radar_db)["items"][0]
    index_rows(radar_db, [b])
    after = page(radar_db)["items"][0]
    assert before["id"] == after["id"] and after["count"] == 1 and after["reports"] == 2
    assert len(story_detail(radar_db, before["id"])["items"][0]["sources"]) == 2
    remove_rows(radar_db, [a["key"]])
    assert page(radar_db)["items"][0]["reports"] == 1


def test_two_workers_replace_evidence_as_one_transaction(radar_db):
    engine = radar_db.get_bind()
    gate = Barrier(2)

    def submit(revision):
        with Session(engine) as session:
            gate.wait(timeout=5)
            index_rows(session, [card("close", revision=revision)])
            session.commit()

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(submit, [1, 2]))
    result = page(radar_db)
    assert result["total"] == 1
    item = result["items"][0]
    assert item["reports"] == 1 and item["count"] == 1
    assert len(item["latest"]["sources"]) == 1
    assert item["latest"]["sources"][0]["path"].endswith(("revision=1", "revision=2"))


def test_source_cap_preserves_report_count_and_pinned_versions(radar_db):
    row = card("many")
    source = row["sources"][0]
    row["sources"] += [
        dict(source, path=f"/articles/wire?revision={i}") for i in range(2, 22)
    ]
    index_rows(radar_db, [row])
    item = page(radar_db)["items"][0]
    assert item["reports"] == 1
    assert len(item["latest"]["sources"]) == 16
    assert item["latest"]["sources_truncated"] is True

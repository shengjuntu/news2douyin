"""Turn one reviewed return into a versioned script without another model call."""

from hashlib import sha256
import json
import shutil
from urllib.parse import urlsplit
from sqlmodel import Session, select
from ..storage.models import ScriptPackage, utc_now_iso
from ..video import workbench as wb
from . import wiki_dispatch as jobs, wiki_feedback as fb, wiki_feedback_review as review


def freeze(j, f, c):
    # Never use the summary as narration. It can contain rejected findings.
    audit = json.loads(f.audit)
    accepted = next(
        (a["selected"] for a in reversed(audit) if a["action"] == "post"), []
    )
    if not accepted or any(c["items"][i]["issue"] for i in accepted):
        raise ValueError("采纳记录或引文失效，请重新核对。")
    gaps = list(
        dict.fromkeys(
            x.strip()
            for x in (f.notice, json.loads(f.payload)["report"]["unresolved"])
            if x.strip()
        )
    )
    if len(accepted) < len(c["items"]):
        gaps.append("原报告另有未采纳的材料，未写入口播。")
    title = (
        j["title"] if j["subject"] in j["title"] else f"{j['subject']} · {j['title']}"
    )
    title = title[:300]
    claims = {}
    sources, parts, moments = [], [], []
    seen = set()
    stamp = utc_now_iso()
    for index in accepted:
        item = c["items"][index]
        n = len(parts) + 1
        eid, mkey = f"E{len(sources) + 1}", f"claim-{n}"
        kind = "analysis" if item["kind"] == "inference" else "fact"
        place = item["position"] or f"Wiki 版本 #{item['version']}"
        origin = item["url"] or f"/wiki/version/{item['version']}"
        group = origin.split("#", 1)[0]
        context = " · ".join(
            dict.fromkeys([item["entity"], item["qualifier"], item["scope"]])
        )
        # A KnowledgeProbe decision is already a sentence. Its scope and the
        # transport label belong in the citation, not in the narration.
        text = (
            item["value"]
            if item["qualifier"] == "KnowledgeProbe 复核"
            and item["predicate"] == "核对结论"
            else f"{context}，{item['predicate']}为{item['value']}"
        ).strip()
        sources.append(
            dict(
                article_key=f"wiki_{f.version}_{index}",
                evidence_id=eid,
                title=item["source"] or urlsplit(origin).hostname or place,
                url=item["url"],
                wiki_version=item["version"],
                position=place,
                source_domain=urlsplit(origin).hostname or "Wiki",
                article_revision=None,
                article_content_hash=sha256(item["quote"].encode()).hexdigest(),
                published_at="",
                retrieved_at=stamp,
                excerpt=item["quote"],
                excerpts=[item["quote"]],
                independence_group=group,
                is_duplicate=group in seen,
                provenance=dict(
                    job=j["id"],
                    question=f.question_id,
                    review=f.review_id,
                    version=f.version,
                    finding=index,
                    source=origin,
                    position=place,
                    reason=item["reason"],
                    scope=item["scope"],
                    start=item["start"],
                ),
            )
        )
        seen.add(group)
        claim = (item["group"], item["pair"])
        if claim in claims:
            i = claims[claim]
            parts[i]["evidence_ids"].append(eid)
            moments[i]["evidence_ids"].append(eid)
            continue
        claims[claim] = len(parts)
        moments.append(
            dict(
                moment_key=mkey,
                kind=kind,
                reviewed=True,
                title=item["predicate"],
                description=item["reason"],
                evidence_ids=[eid],
                time_kind="unknown",
                time_note=item["scope"],
                date_start="",
                date_end="",
                certainty="unknown",
            )
        )
        parts.append(
            dict(
                segment_key=f"p{n}",
                kind=kind,
                text=text,
                moment_keys=[mkey],
                evidence_ids=[eid],
            )
        )
    doc = wb.ScriptDocument(
        title=title,
        script_text=wb.segment_narration(parts),
        segments=parts,
        notes="仅带入本次采纳的主张，发布前请核对证据版本并改写口播。",
        source_keys=[x["article_key"] for x in sources],
    )
    evidence = dict(
        schema_version=1,
        origin="wiki_feedback",
        sources=sources,
        moments=moments,
        event_key="",
        event_version=None,
        snapshot_at=stamp,
    )
    editorial = dict(
        event_key="",
        event_title=title,
        sources=sources,
        evidence=evidence,
        gaps=gaps,
        wiki_job=j["id"],
        wiki_version=f.version,
        wiki_review=f.review_id,
        image_candidates=[],
        generation=dict(mode="wiki_feedback", label="已采纳的研究成果 · 待编辑"),
    )
    return doc.model_dump(), editorial


def draft(service, key, token):
    core = service.core
    folder = None
    try:
        # Use the same transaction as posting/withdrawal, including the script write.
        with jobs._write(core) as conn:
            j = fb.scope(service, conn, key)
            f = fb.current(conn, j)
            if not f or f.state != "posted":
                raise ValueError("请先采纳仍有效的研究证据。")
            c = review.comparison(
                core, conn, j, f, core.research_index.read(connection=conn)
            )
            if (
                c["token"] != token
                or not c["status"].get("confirmed")
                or c["latest"] != f.review_id
                or c["error"]
            ):
                raise ValueError("依据或问题已变化，请返回原问题复核。")
            identity = f"{j['operation']}/{f.review_id}/{f.version}"
            pkg = "pkg_wiki_" + sha256(identity.encode()).hexdigest()[:24]
            with Session(bind=conn, join_transaction_mode="rollback_only") as session:
                if (
                    session.exec(
                        select(ScriptPackage.id).where(ScriptPackage.package_key == pkg)
                    ).first()
                    is None
                ):
                    doc, meta = freeze(j, f, c)
                    package = ScriptPackage(
                        package_key=pkg,
                        event_key="",
                        profile_name="wiki_feedback",
                        output_dir=str(core.home / "packages" / pkg),
                        script_text=doc["script_text"],
                    )
                    folder = wb.initialize_script(session, package, meta, document=doc)
                    session.commit()
        return pkg
    except Exception:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
        raise

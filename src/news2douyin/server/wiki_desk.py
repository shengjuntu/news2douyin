"""Read-only views of existing knowledge. No scheduling or external calls."""

from sqlalchemy import select

from . import wiki_claims as claims, wiki_goals as goals, wiki_dispatch as jobs
from .wiki_framework import Q
from ..storage.wiki_schema import feedback as F


def overview(core, service):
    snap = core.research_index.read()
    with core.engine.connect() as conn:
        topics = list(
            conn.scalars(select(Q.c.subject).distinct().order_by(Q.c.subject).limit(12))
        )
        focus = [
            r["label"]
            for r in goals.latest(conn)
            if r["active"] and r["scope"] == "focus"
        ]
        conflicts = [g for g in claims.groups(conn, snap) if g["state"] == "conflict"]
        research = (
            conn.execute(
                select(
                    jobs.J.c.title,
                    jobs.J.c.subject,
                    jobs.J.c.id,
                    jobs.J.c.updated,
                    jobs.J.c.state,
                )
                .outerjoin(F, F.c.operation == jobs.J.c.operation)
                .where(
                    jobs.J.c.mode == service.config.mode,
                    jobs.J.c.operation.like("kp-%"),
                    F.c.job.is_(None),
                    jobs.J.c.state.in_(
                        jobs.ACTIVE | {"completed", "failed", "interrupted"}
                    ),
                )
                .order_by(jobs.J.c.updated.desc())
                .limit(5)
            )
            .mappings()
            .all()
        )
        results = (
            conn.execute(
                select(
                    jobs.J.c.title,
                    jobs.J.c.id,
                    jobs.J.c.subject,
                    jobs.J.c.domain,
                    F.c.created,
                    F.c.state,
                )
                .join(F, F.c.operation == jobs.J.c.operation)
                .where(
                    jobs.J.c.mode == service.config.mode,
                    F.c.state.in_(["pending", "posted", "gap"]),
                )
                .order_by(F.c.created.desc())
                .limit(6)
            )
            .mappings()
            .all()
        )
    names = list(dict.fromkeys(focus + topics))[:8]
    leads = []
    if names:
        with core.engine.connect() as conn:
            qs = (
                conn.execute(
                    select(Q.c.id, Q.c.version, Q.c.subject, Q.c.title).where(
                        Q.c.subject.in_(names)
                    )
                )
                .mappings()
                .all()
            )
            matched, _ = signals(conn, qs) if qs else ({}, False)
        leads = sorted(
            [
                dict(
                    subject=q.subject,
                    title=q.title,
                    hit=next(iter(matched[q.id].values())),
                )
                for q in qs
                if q.id in matched
            ],
            key=lambda r: r["hit"]["day"],
            reverse=True,
        )[:4]
    return dict(
        subjects=names,
        results=results,
        research=research,
        states=jobs.STATES,
        leads=leads,
        conflicts=len(conflicts),
    )


def signals(conn, questions):
    """Collapse repeat hits by stable group key, only on the current question version."""
    from collections import defaultdict
    from datetime import timedelta
    import json
    from ..storage.wiki_schema import daily_item as I
    from .wiki_framework import url

    recent = defaultdict(dict)
    today = goals.local_day()
    stmt = (
        select(I.c.id, I.c.day, I.c.key, I.c.payload)
        .where(
            I.c.closed == 0,
            I.c.route == "matched",
            I.c.day.between((today - timedelta(days=6)).isoformat(), today.isoformat()),
        )
        .order_by(I.c.day.desc(), I.c.id.desc())
        .limit(2001)
    )
    by_id = {q["id"]: q["version"] for q in questions}
    for n, row in enumerate(conn.execute(stmt)):
        if n == 2000:
            return recent, True
        data = json.loads(row.payload)
        for hit in data["hits"]:
            if by_id.get(hit["id"]) == hit["version"]:
                recent[hit["id"]].setdefault(
                    row.key,
                    dict(
                        title=data["title"],
                        day=row.day,
                        href=url(
                            "/wiki/daily", day=row.day, route="matched", locate=row.id
                        ),
                    ),
                )
    return recent, False


def country(core, subject):
    from . import wiki_framework as fw
    from .wiki_index import norm

    board = goals.board(core)
    focus = [
        r["label"] for r in board["rules"] if r["active"] and r["scope"] == "focus"
    ]
    names = list(dict.fromkeys(focus + sorted(board["current"].values())))
    if not subject:
        subject = next(iter(names), "")
    key = norm(subject)
    rows = []
    if subject and key not in board["subjects"]:
        return dict(
            unknown=True,
            subjects=board["subjects"].values(),
            subject=subject,
            names=names,
            rows=[],
        )
    subject = board["subjects"].get(key, subject)
    qs = (
        [
            q
            for q in fw.questions(core, core.research_index.read())
            if norm(q["subject"]) == key
        ]
        if subject
        else []
    )
    with core.engine.connect() as conn:
        recent, truncated = signals(conn, qs) if qs else ({}, False)
    for domain in board["domains"] if subject else []:
        cell = board["cells"].get((key, domain)) or goals.blank(subject, domain)
        items = [q for q in qs if q["domain"] == domain]
        for q in items:
            q["hits"] = list(recent.get(q["id"], {}).values())
        rows.append(
            dict(
                cell=cell,
                questions=items,
                confirmed=sum(bool(q["confirmed"]) for q in items),
                hits=sum(bool(q["hits"]) for q in items),
            )
        )
    return dict(
        unknown=False,
        subjects=board["subjects"].values(),
        subject=subject,
        names=names,
        rows=rows,
        truncated=truncated,
    )


def register(app, core, render):
    from fastapi import Query
    from .wiki_framework import url

    def show(name, **context):
        response = render("wiki_" + name + ".html", active="wiki", url=url, **context)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.get("/wiki/countries", include_in_schema=False)
    def countries(subject: str = Query("", max_length=80)):
        return show("countries", labels=goals.LABELS, **country(core, subject.strip()))

    @app.get("/wiki/discovery", include_in_schema=False)
    def discovery(subject: str = Query("", max_length=80), start: int = Query(0, ge=0)):
        return show(
            "discovery",
            subject=subject,
            **discover(app.state.wiki_dispatch, subject, start),
        )

    @app.get("/wiki/todo", include_in_schema=False)
    def todo():
        from .wiki_feedback import queue

        service = app.state.wiki_dispatch
        snap = core.research_index.read()
        with core.engine.connect() as conn:
            groups = claims.groups(conn, snap)
        conflicts = [g for g in groups if g["state"] == "conflict"]
        pending = [g for g in groups if g["state"] == "pending"]
        return show(
            "todo",
            changes=core.pending(),
            conflicts=conflicts,
            pending=pending,
            reports=queue(service, state="pending", limit=10),
        )


def discover(service, subject="", start=0):
    from . import wiki_framework as fw
    from .wiki_index import norm

    core = service.core
    questions = fw.questions(core, core.research_index.read())
    try:
        plan = jobs.budget.saved_plan(core, goals.local_day().isoformat())
    except LookupError:
        plan = {}
    scheduled = {
        item["question_id"]: item
        for item in plan.get("items", [])
        if item["question_id"]
    }
    with core.engine.connect() as conn:
        recent, truncated = signals(conn, questions)
        running = (
            conn.execute(
                select(jobs.J)
                .where(
                    jobs.J.c.mode == service.config.mode,
                    jobs.J.c.state.in_(jobs.ACTIVE),
                )
                .order_by(jobs.J.c.updated.desc())
            )
            .mappings()
            .all()
        )
    from .wiki_feedback import spec

    active = {spec(r)["question_id"]: r for r in running}
    rows = []
    for q in questions:
        if subject and norm(subject) not in norm(q["subject"]):
            continue
        i = q["id"]
        job = active.get(i)
        planned = scheduled.get(i)
        if planned and planned["version"] != q["version"]:
            planned = None
        hits = list(recent.get(i, {}).values())
        gap = q["gap"] > 0 and q["state"] == "active"
        if job or planned or hits or gap:
            rows.append(dict(q, run=job, planned=planned, hits=hits, need=gap))
    rows.sort(
        key=lambda x: (
            not x["run"],
            not x["hits"],
            not x["planned"],
            -x["priority"],
            x["id"],
        )
    )
    if start >= len(rows):
        start = 0
    return dict(
        rows=rows[start : start + 25],
        start=start,
        total=len(rows),
        truncated=truncated,
        states=jobs.STATES,
        scheduled=len(plan.get("items", [])),
    )

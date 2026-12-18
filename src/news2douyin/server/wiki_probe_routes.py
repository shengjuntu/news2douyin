"""Server-side forms. Browsing is read-only and never starts a paid operation."""

import json
from fastapi import Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import wiki_probe as kp
from .wiki_review import local
from .wiki_daily_sources import safe_url


def register(app, render):
    service = app.state.wiki_dispatch
    cfg = service.config
    # Local preview deliberately ignores the host's real connection settings.
    app.state.wiki_probe = kp.Client(cfg, None if hasattr(app.state, "engine") else {})

    def show(status=200, **ctx):
        r = render(
            "wiki_probe.html",
            active="wiki",
            mode=cfg.mode,
            base=kp.ROOT,
            states=kp.jobs.STATES,
            active_states=kp.jobs.ACTIVE,
            safe_url=safe_url,
            **ctx,
        )
        r.status_code = status
        r.headers["Cache-Control"] = "private, no-store"
        r.headers["Referrer-Policy"] = "same-origin"
        return r

    def protect(fn, *args):
        try:
            return fn(*args)
        except KeyError as exc:
            raise HTTPException(404, "没有对应的问题或派发记录。") from exc
        except PermissionError as exc:
            return show(403, failure=str(exc))
        except (ValueError, FileExistsError, kp.RemoteError) as exc:
            return show(409, failure=str(exc))

    def setup(qid):
        client = app.state.wiki_probe
        q = kp.question(service.core, qid)
        previous = kp.prior(service, q)
        try:
            plan = kp.jobs.budget.saved_plan(
                service.core, kp.jobs.goals.local_day().isoformat()
            )
        except LookupError:
            plan = {}
        item = next((r for r in plan.get("items", []) if r["question_id"] == qid), None)
        current = next(
            (
                r
                for r in previous
                if r["state"] in kp.jobs.ACTIVE
                or r["day"] == kp.jobs.goals.local_day().isoformat()
            ),
            None,
        )
        error = client.error
        profile = {}
        retry = None
        with service.core.engine.connect() as conn:
            spent, active = kp.jobs._usage(
                conn, cfg.mode, kp.jobs.goals.local_day().isoformat()
            )
        remain = max(0, min(cfg.limit, plan.get("params", {}).get("budget", 0)) - spent)
        if not error:
            if current:
                if (
                    current["state"] in kp.jobs.RETRY
                    and current["attempt"] < cfg.attempts
                    and not current["stop"]
                    and current["revision"] == plan.get("revision")
                ):
                    retry = current
                else:
                    error = "已有本题的在途或当日记录，请查看原任务。"
            if not error:
                if not item or item["version"] != q["version"]:
                    error = (
                        "请先为这个领域设置目标，并在联合预算中保存包含本题的今日计划。"
                    )
                elif remain < item["cost"]:
                    error = f"本题需 {item['cost']} 点，今日剩余 {remain} 点。"
                elif active >= cfg.parallel:
                    error = "在途任务已达上限，请先核对任务状态。"
                else:
                    try:
                        profile = kp.profile(client, kp.country(q["subject"]), cfg.mode)
                    except (ValueError, kp.RemoteError) as exc:
                        error = str(exc)
        return show(
            q=q,
            item=item,
            plan=plan,
            previous=previous,
            error=error,
            profile=profile,
            retry=retry,
            remaining=remain,
        )

    @app.get(kp.ROOT + "/question/{qid}", include_in_schema=False)
    def form(qid: int):
        return protect(setup, qid)

    def launch(operator, confirmed, *params):
        cfg.authorize(operator)
        if not confirmed:
            raise ValueError("请先确认本次研究范围及费用。")
        key = kp.begin(service, app.state.wiki_probe, *params)
        return RedirectResponse(kp.ROOT + "/run/" + key, 303)

    @app.post(kp.ROOT + "/question/{qid}", include_in_schema=False)
    def start(
        request: Request,
        qid: int,
        day: str = Form(..., max_length=10),
        revision: int = Form(..., ge=1),
        token: str = Form(..., max_length=64),
        scope: str = Form(..., max_length=100),
        sites: int = Form(3, ge=1, le=8),
        online: bool = Form(False),
        model: int = Form(-1, ge=-1, le=10000),
        seed: str = Form("", max_length=253),
        retry: str = Form("", max_length=32),
        previous: int = Form(0, ge=0, le=5),
        operator: str = Form("", max_length=512),
        confirmed: bool = Form(False),
    ):
        local(request)
        return protect(
            launch,
            operator,
            confirmed,
            qid,
            day,
            revision,
            token,
            scope,
            sites,
            online,
            model,
            seed,
            retry,
            previous,
        )

    def detail(key):
        j, f = kp.lookup(service, key)
        client = app.state.wiki_probe
        data = json.loads(j["payload"])
        progress = data["progress"]
        preview = None
        error = client.error
        live = ""
        if not error and j["state"] in kp.jobs.ACTIVE | {"completed"} and not f:
            try:
                if j["state"] == "completed":
                    preview = kp.preview(client, j)
                elif j["remote"]:
                    job = kp.remote(client, j)
                    progress = kp.progress(job)
                    live = kp.STATES[job["status"]]
            except (kp.RemoteError, ValueError) as exc:
                error = str(exc)
        return show(
            j=j,
            spec=data["spec"],
            params=data["request"],
            progress=progress,
            f=f,
            preview=preview,
            error=error,
            live=live,
            port=client.port,
        )

    @app.get(kp.ROOT + "/run/{key}", include_in_schema=False)
    def run(key: str):
        return protect(detail, key)

    def update(operator, key, attempt, action, fingerprint):
        cfg.authorize(operator)
        client = app.state.wiki_probe
        if action == "submit":
            r = kp.submit(service, client, key, attempt, fingerprint)
            return RedirectResponse(r["url"], 303)
        if action not in ("sync", "stop"):
            raise ValueError("没有这个研究操作。")
        kp.sync(service, client, key, attempt, stop=action == "stop")
        return RedirectResponse(kp.ROOT + "/run/" + key, 303)

    @app.post(kp.ROOT + "/run/{key}", include_in_schema=False)
    def change(
        request: Request,
        key: str,
        attempt: int = Form(..., ge=1, le=5),
        action: str = Form(..., max_length=12),
        fingerprint: str = Form("", max_length=64),
        operator: str = Form("", max_length=512),
    ):
        local(request)
        return protect(update, operator, key, attempt, action, fingerprint)

    @app.get(kp.ROOT + "/run/{key}/progress", include_in_schema=False)
    def poll(key: str):
        from fastapi.responses import JSONResponse

        try:
            j, _ = kp.lookup(service, key)
            if j["state"] not in kp.jobs.ACTIVE or not j["remote"]:
                raise ValueError
            job = kp.remote(app.state.wiki_probe, j)
            return JSONResponse(
                dict(
                    stage=job["stage"],
                    state=job["status"],
                    read=job["stats"]["read"],
                    label=kp.jobs.STATES[kp.STATES[job["status"]]],
                ),
                headers={"Cache-Control": "no-store"},
            )
        except (KeyError, ValueError, kp.RemoteError):
            raise HTTPException(409, "请手动刷新核对。") from None

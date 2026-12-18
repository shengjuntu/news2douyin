"""A separate transport for KnowledgeProbe. Reuse the joint plan, locks and attempt ledger."""

import http.client
import json
import os
import re
from uuid import uuid4

from sqlalchemy import insert, select

from . import wiki_dispatch as jobs, wiki_feedback as fb, wiki_framework as fw
from .countries import directory_context
from .wiki_core import now, encode
from .wiki_claims import digest
from .wiki_feedback_remote import Report

ROOT = "/wiki/probe"
ID = re.compile("[0-9a-f]{20}")
STATES = {
    "running": "running",
    "done": "completed",
    "failed": "failed",
    "stopped": "canceled",
    "detached": "interrupted",
}


class RemoteError(Exception):
    """No credentials, response body, user text or client headers in UI errors."""


class Rejected(RemoteError):
    """The server explicitly refused the start before creating a task."""


class Client:
    def __init__(self, cfg, env=None):
        env = os.environ if env is None else env
        port = env.get("NEWS2DOUYIN_KP_PORT", "8765")
        self.token = env.get("NEWS2DOUYIN_KP_AGENT_TOKEN", "")
        self.error = ""
        self.port = 0
        if cfg.mode == "off":
            self.error = cfg.error or "派发未开启。请先配置研究派发与网页审批。"
        elif not re.fullmatch("[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            self.error = "KnowledgeProbe 本机端口无效。"
        elif not re.fullmatch("[!-~]{24,256}", self.token) or self.token in (
            cfg.operator,
            cfg.controller,
            cfg.target["rundesk_token"],
        ):
            self.error = "请为 KnowledgeProbe 配置独立的 Agent 令牌。"
        else:
            self.port = int(port)
        self.binding = digest(["KnowledgeProbe", cfg.mode, self.port, self.token])

    def call(self, tool, **args):
        if self.error:
            raise RemoteError(self.error)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            conn.request(
                "POST",
                "/api/v1/kp_" + tool,
                body=encode(args).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + self.token,
                },
            )
            res = conn.getresponse()
            if res.status in (400, 401, 403, 404, 409, 422, 429):
                message = {
                    401: "Agent 令牌无效。",
                    403: "请检查 Agent 令牌与联网、模型权限。",
                    429: "服务繁忙，稍后再试。",
                    404: "接口或任务不存在，请检查端口与版本。",
                }
                raise Rejected(
                    message.get(
                        res.status, "请求被拒绝。请检查是否有在途任务、子图与参数。"
                    )
                )
            if res.status != 200:
                raise RemoteError("服务响应异常，未确认受理。")
            body = res.read(8 * 1024 * 1024 + 1)
            if len(body) > 8 * 1024 * 1024:
                raise RemoteError("研究回执过大，请在 KnowledgeProbe 核对。")
            obj = json.loads(body)
            if not isinstance(obj, dict) or not isinstance(obj.get("data"), dict):
                raise ValueError
            return obj["data"]
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise RemoteError("没有收到可靠回执。请检查本机服务与端口。") from None
        finally:
            conn.close()


def country(name):
    return next(
        (
            r["a2"].lower()
            for r in directory_context()["countries"]
            if name in (r["zh"], r["a2"], r["en"], r["a3"])
        ),
        "",
    )


def profile(client, code, mode):
    if not code:
        raise ValueError("未匹配到国家代码，请先核对研究对象名称。")
    info = client.call("status")
    if info.get("api") != "v1":
        raise RemoteError("需要 KnowledgeProbe API v1。")
    suffix = "uk" if code == "gb" else code
    scopes = [
        s
        for s in info.get("scopes", [])
        if s.get("nodes")
        and s["suffix"].lower().split(".")[-1] == suffix
        and (s["id"] != "vn-example" or mode == "sandbox")
    ]
    if not scopes:
        raise ValueError(
            "没有该国可用的 Web Graph 子图。请在 KnowledgeProbe 导入该国子图。正式研究排除演练子图。"
        )
    return dict(
        scopes=scopes,
        models=info.get("models", [])
        if mode == "live" and info.get("allow_models")
        else [],
        network=bool(mode == "live" and info.get("allow_network")),
        version=info["version"],
    )


def question(core, qid):
    q = next(
        (q for q in fw.questions(core, core.research_index.read()) if q["id"] == qid),
        None,
    )
    if not q:
        raise KeyError
    return q


def prior(service, q):
    j = jobs.J
    with service.core.engine.connect() as conn:
        rows = conn.execute(
            select(j)
            .where(
                j.c.mode == service.config.mode,
                j.c.operation.like("kp-%"),
                j.c.subject == q["subject"],
                j.c.domain == q["domain"],
            )
            .order_by(j.c.updated.desc())
        ).mappings()
        return [
            dict(jobs._public(r), href=ROOT + "/run/" + r.id)
            for r in rows
            if fb.spec(r)["question_id"] == q["id"]
        ][:12]


def _prepare(q, request, item, operation):
    if (
        item["question_id"] != q["id"]
        or q["version"] != item["version"]
        or any(q[k] != item[k] for k in ("title", "domain", "subject"))
    ):
        raise ValueError("问题已修改，请重新保存今日联合计划。")
    spec = {
        k: item[k]
        for k in (
            "subject",
            "domain",
            "title",
            "question_id",
            "version",
            "slot",
            "target",
            "reasons",
        )
    }
    # v0.10 has no idempotency field. Tag each attempt so that a lost acknowledgement
    # can be recovered by exact match without sending a second start.
    text = " ".join(f"{q['subject']} · {q['domain']} · {q['title']}".split())
    text += f" 〔核对号 {operation}〕"
    return dict(spec=spec, request=dict(request, question=text), progress={})


def begin(
    service,
    client,
    qid,
    day,
    revision,
    token,
    scope,
    sites,
    online,
    model,
    seed,
    retry="",
    previous=0,
):
    cfg = service.config
    if client.error:
        raise ValueError(client.error)
    q = question(service.core, qid)
    code = country(q["subject"])
    profile_data = profile(client, code, cfg.mode)
    if scope not in {s["id"] for s in profile_data["scopes"]}:
        raise ValueError("子图与国家不符。")
    if online and not profile_data["network"]:
        raise ValueError("未获准联网。")
    if model != -1 and model not in {m["index"] for m in profile_data["models"]}:
        raise ValueError("该模型未获准调用。")
    if not 1 <= sites <= 8:
        raise ValueError("站点上限必须在 1 到 8 之间。")
    seed = seed.strip().lower()
    if seed and (
        not seed.endswith("." + ("uk" if code == "gb" else code))
        or not re.fullmatch(
            r"(?=.{3,253}$)(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,}", seed
        )
    ):
        raise ValueError("起点应填所选国家子图中的完整主机名，不含协议或路径。")
    request = dict(
        scope=scope,
        country=code,
        online=online,
        budget=sites,
        seed=seed,
        models_selected=[] if model == -1 else [model],
    )

    def prepare(item, operation):
        return _prepare(q, request, item, operation)

    with jobs._write(service.core) as conn:
        plan = jobs._plan(service.core, conn, day, revision, token)
        item = next((r for r in plan["items"] if r["question_id"] == qid), None)
        if not item:
            raise ValueError("本题尚未入选今日联合计划。")
        if retry:
            j = jobs._find(conn, cfg.mode, retry)
            if (
                j["binding"] != client.binding
                or j["state"] not in jobs.RETRY
                or j["stop"]
                or j["attempt"] != previous
                or j["item"] != item["key"]
                or j["day"] != day
                or j["plan"] != token
                or j["revision"] != revision
            ):
                raise ValueError("仅可重试原计划中已明确失败或中断的本次研究。")
        else:
            existing = (
                conn.execute(
                    select(jobs.J).where(
                        jobs.J.c.mode == cfg.mode,
                        jobs.J.c.item == item["key"],
                        jobs.J.c.day == day,
                        jobs.J.c.attempt > 0,
                    )
                )
                .mappings()
                .first()
            )
            if (
                existing
                and existing.operation.startswith("kp-")
                and fb.spec(existing)["question_id"] == qid
            ):
                return existing.id
            if conn.scalar(
                select(jobs.J.c.id).where(
                    jobs.J.c.mode == cfg.mode,
                    jobs.J.c.item == item["key"],
                    jobs.J.c.day == day,
                    jobs.J.c.plan == token,
                    jobs.J.c.state == "ready",
                )
            ):
                raise ValueError("本题已批准给 RunDesk，请先撤销原批准。")
            j = dict(
                id=uuid4().hex,
                day=day,
                revision=revision,
                plan=token,
                item=item["key"],
                mode=cfg.mode,
                position=item["order"],
                lane=item["lane"],
                binding=client.binding,
                state="ready",
                attempt=0,
                operation="",
                payload="",
                remote="",
                session="",
                run="",
                stop=0,
                lease="",
                until="",
                updated=now(),
                note="批准交由 KnowledgeProbe 补查。",
                **{k: item[k] for k in ("subject", "domain", "title", "cost")},
            )
            conn.execute(insert(jobs.J).values(**j))
            jobs._log(conn, j)
        changes = service._reserve(conn, j, None, prepare=prepare)
        j = jobs._change(conn, j, **changes)
    # Only this transaction's winner ever issues the start.
    try:
        result = client.call("research_start", **json.loads(j["payload"])["request"])
        rid = result.get("id")
        if not isinstance(rid, str) or not ID.fullmatch(rid):
            raise RemoteError("远端未返回有效编号。")
        changes = dict(remote=rid, state="running", note="已受理，等待核对进展。")
    except Rejected as exc:
        changes = dict(state="failed", note=str(exc))
    except RemoteError as exc:
        changes = dict(state="uncertain", note=str(exc) + " 请按原编号核对，切勿重发。")
    with jobs._write(service.core) as conn:
        current = jobs._find(conn, cfg.mode, j["id"])
        if current["operation"] == j["operation"] and current["state"] == "sending":
            jobs._change(conn, current, **changes)
    return j["id"]


def lookup(service, key):
    with service.core.engine.connect() as conn:
        j = jobs._find(conn, service.config.mode, key)
        if not j["operation"].startswith("kp-"):
            raise KeyError
        return j, fb.current(conn, j)


def remote(client, j):
    if j["binding"] != client.binding or client.error:
        raise ValueError("连接或凭据已变更，无法核对原任务。")
    request = json.loads(j["payload"])["request"]
    rid = j["remote"]
    if not rid:
        candidates = client.call("research_list", limit=100)["items"]
        matches = [r["id"] for r in candidates if r["question"] == request["question"]]
        if len(matches) != 1 or not ID.fullmatch(matches[0]):
            raise RemoteError(
                "最近 100 条记录中没有唯一匹配。请在原服务核对，系统不会重复启动。"
            )
        rid = matches[0]
    job = client.call("research_get", id=rid, view="full")
    if (
        job.get("id") != rid
        or job.get("replay") is not False
        or job.get("models") != request["models_selected"]
        or job.get("status") not in STATES
        or any(
            job.get(k) != request[k]
            for k in ("country", "question", "scope", "online", "budget", "seed")
        )
    ):
        raise RemoteError("研究编号、题目或范围不一致，已阻止回传。")
    return job


def progress(job):
    return dict(
        stage=job["stage"],
        stats=job["stats"],
        reason=job.get("reason") or job.get("stop_code", ""),
        warnings=job.get("warnings", [])[:6],
        revision=job["revision"],
        goals=[
            dict(
                text=g["text"],
                refs=[
                    dict(
                        title=e.get("title", ""),
                        url=e.get("url", ""),
                        quote=e["text"][:500],
                        origin=e.get("origin", ""),
                    )
                    for e in g.get("body", [])[:8]
                ],
            )
            for g in job["goals"][:6]
        ],
    )


def sync(service, client, key, attempt, stop=False):
    j, _ = lookup(service, key)
    if j["attempt"] != attempt:
        raise ValueError("尝试号已变化，请刷新。")
    if j["state"] in jobs.DONE and j["state"] != "completed":
        return
    job = remote(client, j)
    status = STATES[job["status"]]
    if stop:
        if j["state"] not in jobs.ACTIVE:
            raise ValueError("研究已结束。")
        with jobs._write(service.core) as conn:
            row = jobs._find(conn, j["mode"], key)
            if row["operation"] != j["operation"] or row["state"] not in jobs.ACTIVE:
                raise ValueError("任务状态已变化，请刷新。")
            jobs._change(
                conn,
                row,
                stop=1,
                state="stopping",
                remote=job["id"],
                note="取消请求已登记。",
            )
        if status == "running":
            client.call("research_stop", id=job["id"])
            status = "stopping"
    with jobs._write(service.core) as conn:
        row = jobs._find(conn, j["mode"], key)
        data = json.loads(row["payload"])
        if row["operation"] != j["operation"] or row["state"] in jobs.DONE - {
            "completed"
        }:
            return
        if (row["state"] == "completed" and status != "completed") or data[
            "progress"
        ].get("revision", -1) > job["revision"]:
            return
        if row["stop"]:
            status = "canceled" if status in jobs.DONE else "stopping"
        data["progress"] = progress(job)
        jobs._change(
            conn,
            row,
            state=status,
            remote=job["id"],
            payload=encode(data),
            note="已取消，迟到成果不进入待审。"
            if status == "canceled"
            else job["stage"][:250],
        )


def preview(client, j):
    if j["state"] != "completed" or j["stop"]:
        raise ValueError("仅可核对已完成且未取消的任务。")
    job = remote(client, j)
    data = client.call("preview", kind="research", source_id=j["remote"])
    if (
        job["status"] != "done"
        or data["source_id"] != j["remote"]
        or data["kind"] != "research"
        or data["title"] != job["question"]
        or data["revision"] != job["revision"]
    ):
        raise ValueError("研究或核对记录已变化，请刷新。")
    if j["mode"] != "sandbox" and (
        data.get("sample") is not False
        or any(e.get("sample") is not False for e in data["entries"])
    ):
        raise ValueError("演练或存档样本不能进入正式研究成果。")
    return data


def submit(service, client, key, attempt, fingerprint):
    j, existing = lookup(service, key)
    if attempt != j["attempt"]:
        raise ValueError("尝试号已变化，请刷新。")
    if existing:
        return fb.brief(existing)
    data = preview(client, j)
    if not data.get("report") or data.get("problem") or data["digest"] != fingerprint:
        raise ValueError("报告尚未核对或内容已变化，请重新预览。")
    try:
        report = Report.model_validate(data["report"])
    except ValueError:
        raise ValueError(
            "报告格式不符合要求，请回到 KnowledgeProbe 调整引文。"
        ) from None
    return fb.receive(
        service, key, attempt, report, origin="KnowledgeProbe", probe_id=j["remote"]
    )

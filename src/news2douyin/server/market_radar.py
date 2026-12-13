"""Whole-market tariff discovery: administrative requests originate on this server."""

import json
import re
from datetime import date, datetime, timezone
from typing import Literal
from urllib.parse import urlencode

import requests
from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlmodel import Session, select

from ..storage.articles import lock_news
from ..tariff_watch.models import MarketReview
from ..tariff_watch.runtime import MARKETS, ZONE, name, settings
from ..trade_needs import service
from ..trade_needs.models import TradeResearchMatter
from .product_pages import trade_view_public_url
from .research import same_origin
from .tariff_watch import PAGE as WATCH
from .tariff_watch import area

PAGE = "/radar/trade-policy/discovery"
ENDPOINT = "/api/v1/tariffs/discovery"
MODES = {
    "local": "仅本地 WTO–IMF",
    "common": "12 个常用市场 + WTO",
    "all": "全部报告方 + WTO",
    "custom": "指定市场 + WTO",
}
STATES = {
    "paused": "已暂停",
    "idle": "尚未开始",
    "running": "检查中",
    "scheduled": "已定时",
    "done": "本轮完成",
}
PERIODS = {0: "仅此一次", 1: "每天", 7: "每周", 30: "每 30 天"}
TASKS = {"wto": "WTO 导入表", "products": "商品目录"}
REPORTERS = {k: v[1] for k, v in MARKETS.items() if v[2]}


def exchange(suffix="", query=None, payload=None):
    target = settings()
    if not target:
        raise HTTPException(
            503, "请在服务端设置 NEWS2DOUYIN_TRADE_VIEW_BASE_URL 并重启。"
        )
    base, key = target
    try:
        with requests.Session() as client:
            client.trust_env = False
            with client.request(
                "GET" if payload is None else "POST",
                base + ENDPOINT + suffix,
                params=query,
                json=payload,
                headers={"X-API-Key": key} if key else {},
                timeout=(3, 12),
                allow_redirects=False,
                stream=True,
            ) as res:
                if res.status_code in (401, 403):
                    raise HTTPException(
                        502, "TradeView 拒绝访问，请核对服务器访问密钥或内网设置。"
                    )
                if res.status_code == 404:
                    raise HTTPException(
                        502, "未找到全市场接口，请检查服务地址和 TradeView 版本。"
                    )
                if res.status_code == 422:
                    raise HTTPException(
                        409, "范围或任务状态已改变，请检查输入并刷新页面。"
                    )
                if res.status_code != 200:
                    raise HTTPException(502, "TradeView 暂时无法查询，请稍后重试。")
                data = bytearray()
                for chunk in res.iter_content(32768):
                    data.extend(chunk)
                    if len(data) > 4 * 1024**2:
                        raise ValueError
        result = json.loads(data)
        if result["ok"] is not True or not isinstance(result["data"], dict):
            raise ValueError
        body = result["data"]
        if payload is None and (
            body.get("version") != 1 or not isinstance(body.get("items"), list)
        ):
            raise ValueError
        return body
    except (
        requests.RequestException,
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
    ) as exc:
        raise HTTPException(
            502, "无法读取全市场数据，请检查 TradeView 连接和服务版本。"
        ) from exc


def title(x):
    market = name(x["reporter"])
    what = "、".join(x["topics"][:2])
    if x["source"] == "WITS":
        if x["lines_changed"]:
            return f"{market}的{what}平均税率变了，是税率调整，还是统计范围变了？"
        return f"{market}的{what}平均税率{'上升' if x['direction'] > 0 else '下降'}，哪些商品值得追查？"
    if x["direction"] > 0:
        return f"{market}上调{what}相关税率，进口商能把新增成本转给谁？"
    return f"{market}下调{what}相关税率，哪家供应商更有机会拿到订单？"


def track(r):
    # Leave product text editable. A chapter label is not the legal HS6 description.
    return (
        WATCH
        + "?"
        + urlencode({"hs": r["hs"], "reporter": r["reporter"], "partner": r["partner"]})
        + "#new"
    )


def history(r):
    base = trade_view_public_url()
    if not base:
        return ""
    q = {
        "reporter": r["reporter"],
        "partner": r["partner"],
        "hs_code": r["hs"],
        "year": r["day"][:4],
    }
    if r.get("batch"):
        q["batch"] = r["batch"]
    return base + "/tariffs/?" + urlencode(q)


def safe_id(key):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise HTTPException(404, "找不到对应记录")


def stamp(t):
    return datetime.fromtimestamp(t, ZONE).strftime("%m-%d %H:%M") if t else ""


def shortlist(candidates, known, today):
    """Prefer dated actions nearby, then recent evidence. Vary markets and chapters."""
    unique = {
        x["id"]: x
        for x in candidates
        if x["id"] not in known and not x.get("previous_run")
    }

    def score(x):
        if x["source"] == "WTO":
            days = (date.fromisoformat(x["day"]) - today).days
            if -30 <= days <= 90:
                return (0, abs(days), -x["peak"])
            if days > 90:
                return (2, days, -x["peak"])
            return (1, -days, -x["peak"])
        return (1, (today - date(int(x["day"]), 1, 1)).days, -x["peak"])

    out = []
    for item in sorted(unique.values(), key=score):
        if not re.fullmatch("[0-9a-f]{64}", item["id"]):
            continue
        category = (item["reporter"], item["sample"]["hs"][:2])
        if category in [row["scope"] for row in out]:
            continue
        out.append(
            {
                "id": item["id"],
                "title": title(item),
                "scope": category,
                "label": item["source"]
                + " · "
                + item["day"]
                + (
                    " 年度比较"
                    if item["source"] == "WITS"
                    else " 待实施"
                    if item["day"] > today.isoformat()
                    else " 实施记录"
                ),
            }
        )
        if len(out) == 3:
            break
    return out


def register(app, engine, render):
    def view(**kw):
        return render(
            "market_radar.html",
            active="radar",
            path=PAGE,
            watch_path=WATCH,
            terms=MODES,
            states=STATES,
            periods=PERIODS,
            markets=REPORTERS,
            tasknames=TASKS,
            title_for=title,
            name_for=name,
            to_watch=track,
            to_history=history,
            stamp=stamp,
            today=datetime.now(ZONE).date().isoformat(),
            **kw,
        )

    @app.get("/api/v1/trade-policy/market-picks", include_in_schema=False)
    def picks():
        if not settings():
            return {"items": []}
        try:
            current = exchange(query={"order": "recent"})
            if not current["items"]:
                return {"items": []}
            candidates = list(current["items"])
            if current["coverage"].get("wto", {}).get("changes", 0):
                scheduled = exchange(query={"order": "soon"})
                candidates.extend(scheduled["items"])
        except HTTPException:
            return {"items": [], "offline": True}
        with Session(engine) as s:
            known = set(
                s.exec(
                    select(MarketReview.key).where(
                        MarketReview.key.in_([x["id"] for x in candidates])
                    )
                )
            )
        return {"items": shortlist(candidates, known, datetime.now(ZONE).date())}

    @app.get(PAGE, include_in_schema=False)
    def dashboard(
        source: Literal["all", "WITS", "WTO"] = "all",
        reporter: str = Query("", max_length=80),
        hs: str = Query("", pattern=r"^(?:[0-9]{2}){0,3}$"),
        direction: int = Query(0, ge=-1, le=1),
        minimum: float = Query(0, ge=0, le=1e9, allow_inf_nan=False),
        china: bool = False,
        order: Literal["recent", "delta", "size", "soon"] = "recent",
        page: int = Query(1, ge=1, le=100000),
    ):
        r = area(reporter)
        if r and not re.fullmatch("[A-Z0-9]{3}", r):
            return view(error="请从进口方列表中选取，或使用三位代码。")
        filters = {
            "source": source,
            "reporter": r,
            "hs": hs,
            "direction": direction,
            "minimum": minimum,
            "china": china,
            "order": order,
            "page": page,
        }
        try:
            data = exchange(query=filters)
        except HTTPException as exc:
            return view(error=exc.detail)
        with Session(engine) as s:
            keys = [x["id"] for x in data["items"]]
            decisions = (
                {
                    x.key: x.matter
                    for x in s.exec(
                        select(MarketReview).where(MarketReview.key.in_(keys))
                    )
                }
                if keys
                else {}
            )

        def page_url(n):
            return PAGE + "?" + urlencode(dict(filters, page=n)) + "#feed"

        coverage = data["coverage"]
        current = [
            k for k in coverage if k != "wto" and data["plan"]["states"].get(k) == "ok"
        ]
        comparable = sum(coverage[k].get("comparable", 0) for k in current)
        return view(
            data=data,
            p=data["plan"],
            q=filters,
            decisions=decisions,
            page_url=page_url,
            comparable=comparable,
            completed=len(current),
        )

    @app.post(PAGE + "/plan", include_in_schema=False)
    def configure(
        request: Request,
        action: Literal["start", "pause", "resume", "retry"] = Form(...),
        mode: Literal["all", "local", "custom", "common"] = Form("local"),
        year: int = Form(0, ge=0, le=2099),
        period: int = Form(0),
        codes: str = Form("", max_length=1300),
    ):
        same_origin(request)
        selected = (
            [area(v) for v in re.split(r"[\s,，;；]+", codes.strip()) if v]
            if mode == "custom"
            else []
        )
        if action == "start" and (
            (
                mode == "custom"
                and (not selected or any(c not in REPORTERS for c in selected))
            )
            or (year and not 1990 <= year <= datetime.now(ZONE).year)
            or period not in PERIODS
        ):
            return view(
                error="请选择有效的报告方、检查周期和截止年。自选市场支持三位数字或 ISO3，用逗号分隔。"
            )
        try:
            exchange(
                payload={
                    "action": action,
                    "mode": mode,
                    "codes": selected,
                    "year": year,
                    "period": period,
                }
            )
        except HTTPException as exc:
            return view(error=exc.detail)
        return RedirectResponse(PAGE, 303)

    @app.get(PAGE + "/{key}", include_in_schema=False)
    def detail(
        key: str,
        page: int = Query(1, ge=1, le=100000),
        hs: str = Query("", pattern="^[0-9]{0,6}$"),
    ):
        safe_id(key)
        try:
            data = exchange("/" + key, query={"page": page, "hs": hs})
            if data["group"]["id"] != key:
                raise HTTPException(409, "来源记录不一致，请刷新。")
        except HTTPException as exc:
            return view(error=exc.detail)
        with Session(engine) as s:
            decision = s.get(MarketReview, key)
            matter = decision.matter if decision else ""
        return view(detail=data, g=data["group"], page=page, hs=hs, matter=matter)

    @app.post(PAGE + "/{key}", include_in_schema=False)
    def decide(
        request: Request,
        key: str,
        action: Literal["read", "restore", "select"] = Form(...),
    ):
        same_origin(request)
        safe_id(key)
        data = exchange("/" + key) if action != "restore" else None
        if data and data["group"]["id"] != key:
            raise HTTPException(409, "来源记录不一致，请刷新。")
        redirect = PAGE + "#feed"
        with Session(engine) as s:
            lock_news(s, "market-review/" + key)
            decision = s.get(MarketReview, key)
            if action == "restore":
                if decision and not decision.matter:
                    s.delete(decision)
            else:
                if not decision:
                    decision = MarketReview(
                        key=key, decided=datetime.now(timezone.utc).isoformat()
                    )
                if action == "select":
                    group = data["group"]
                    r = data["items"][0]
                    m = "market:" + key
                    if not s.get(TradeResearchMatter, m):
                        info = data["evidence"]
                        proof = (
                            " / ".join(info["sha"])
                            if group["source"] == "WITS"
                            else f"第 {r['batch']} 批，第 {r['line']} 行 · {r['sha']}"
                        )
                        notes = f"{group['source']} · {group['day']} · 该组有 {group['size']} 个 HS6。代表商品 {r['hs']} · {r['edition']} · 伙伴 {r['partner']} · 变化 {r['delta']:+.5g} 个百分点。"
                        if group["source"] == "WITS":
                            notes += f"年度简单平均值，税目数 {r['lines'][0]} 到 {r['lines'][1]}，不能据此判定政策调整。"
                        notes += " 来源 " + proof
                        source = (
                            info["urls"][-1]
                            if group["source"] == "WITS"
                            else history(r)
                        )
                        service.save_matter(
                            s, m, title(group)[:240], source_url=source, note=notes
                        )
                    decision.matter = m
                    decision.evidence = json.dumps(
                        {"group": group, "evidence": data["evidence"], "sample": r},
                        ensure_ascii=False,
                    )
                    redirect = "/workbench/trade-needs?" + urlencode({"matter": m})
                s.add(decision)
            s.commit()
        return RedirectResponse(redirect, 303)

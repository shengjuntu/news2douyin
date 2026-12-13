"""Tariff leads are private to this workspace until an editor creates a matter."""

import json
from datetime import datetime
from typing import Literal
from urllib.parse import urlencode

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import defer
from sqlmodel import Session, select

from ..selection.source_content import source_url
from ..storage.articles import lock_news
from ..tariff_watch.models import TariffIdea, TariffWatch
from ..tariff_watch.runtime import LOCK, MARKETS, ZONE, market, name, settings
from ..trade_needs import service
from ..trade_needs.models import TradeResearchMatter
from .product_pages import trade_view_public_url
from .research import same_origin

PAGE = "/radar/trade-policy/tariffs"
API = "/api/v1/trade-policy/tariffs"
KINDS = {
    "action": "实施记录",
    "annual": "年度均值变化",
    "wto_revision": "实施记录修订",
    "wits_revision": "年度数据修订",
}
TABS = {
    "new": "待研判",
    "history": "历史复盘",
    "selected": "已立项",
    "read": "已阅",
    "all": "全部",
}
INTERVALS = {60: "每小时", 360: "每 6 小时", 720: "每 12 小时", 1440: "每天"}
ISO = {row[0]: code for code, row in MARKETS.items()} | {"WLD": "000", "EUU": "918"}


def area(text):
    v = text.split("·")[0].strip().upper()
    return ISO.get(v, v)


def counts(s):
    d = {
        k: n
        for k, n in s.exec(
            select(TariffIdea.status, func.count()).group_by(TariffIdea.status)
        )
    }
    return {**d, "all": sum(d.values())}


def link(w, e=None):
    base = trade_view_public_url()
    if not base:
        return ""
    q = {"reporter": w.reporter, "partner": w.partner, "hs_code": w.hs}
    if e:
        q["year"] = e["date"][:4]
        if e["source"] == "WTO–IMF":
            q["batch"] = e["meta"]["batch"]
    return base + "/tariffs/?" + urlencode(q)


def describe(w):
    return {
        "key": w.key,
        "hs": w.hs,
        "product": w.product,
        "reporter": w.reporter,
        "partner": w.partner,
        "market": market(w),
        "threshold": w.threshold,
        "interval": w.interval,
        "local": w.local,
        "enabled": w.enabled,
        "checked": w.checked,
        "last_success": w.last_success,
        "error": w.error,
        "status": w.status,
        "running": w.running,
        "due": datetime.fromtimestamp(w.due, ZONE).strftime("%m-%d %H:%M")
        if w.due
        else "",
        "url": link(w),
    }


def describe_idea(i, w, today):
    e = json.loads(i.evidence)
    return {
        "key": i.key,
        "story": i.story,
        "superseded_by": i.superseded_by,
        "found": i.found,
        "status": i.status,
        "kind": i.kind,
        "product": i.product,
        "e": e,
        "c": json.loads(i.context),
        "pending": i.enrich_due >= 0,
        "matter": i.matter,
        "market": market(w),
        "watch": w.key,
        "hs": w.hs,
        "url": link(w, e),
        "future": len(i.day) == 10 and i.day > today,
        "source_url": source_url(e["meta"].get("url") or e.get("reference", "")),
    }


def listing(engine, tab, page, watch):
    if tab not in TABS:
        raise HTTPException(422, "请选择有效栏目")
    today = datetime.now(ZONE).date().isoformat()
    with Session(engine) as s:
        watches = {
            w.key: w
            for w in s.exec(
                select(TariffWatch)
                .options(defer(TariffWatch.state))
                .order_by(TariffWatch.key)
            )
        }
        if watch and watch not in watches:
            raise HTTPException(404, "未找到监测任务")
        q = select(TariffIdea)
        if tab != "all":
            q = q.where(TariffIdea.status == tab)
        if watch:
            q = q.where(TariffIdea.watch == watch)
        rows = s.exec(
            q.order_by(TariffIdea.found.desc(), TariffIdea.day.desc(), TariffIdea.key)
            .offset((page - 1) * 15)
            .limit(16)
        ).all()
        return {
            "tab": tab,
            "page": page,
            "watch": watch,
            "more": len(rows) > 15,
            "counts": counts(s),
            "watches": [describe(w) for w in watches.values()],
            "configured": bool(settings()),
            "ideas": [describe_idea(i, watches[i.watch], today) for i in rows[:15]],
        }


def register(app, engine, render):
    @app.get(API)
    def feed(
        tab: str = "new",
        page: int = Query(1, ge=1, le=100000),
        watch: str = Query("", max_length=20),
    ):
        return listing(engine, tab, page, watch)

    @app.get(PAGE, include_in_schema=False)
    def dashboard(
        tab: str = "new",
        page: int = Query(1, ge=1, le=100000),
        watch: str = Query("", max_length=20),
        hs: str = Query("", pattern="^([0-9]{6})?$"),
        product: str = Query("", max_length=60),
        edit: str = Query("", max_length=20),
        reporter: str = Query("156", pattern="^[A-Za-z0-9]{3}$"),
        partner: str = Query("000", pattern="^[A-Za-z0-9]{3}$"),
        queued: bool = False,
    ):
        data = listing(engine, tab, page, watch)
        editing = next((w for w in data["watches"] if w["key"] == edit), None)
        return render(
            "tariff_watch.html",
            active="radar",
            path=PAGE,
            api=API,
            tabs=TABS,
            kinds=KINDS,
            intervals=INTERVALS,
            markets=MARKETS,
            area_name=name,
            hs=hs,
            product=product,
            editing=editing,
            default_reporter=reporter,
            default_partner=partner,
            queued=queued,
            public=trade_view_public_url(),
            **data,
        )

    @app.post(PAGE + "/watch", include_in_schema=False)
    def add(
        request: Request,
        product: str = Form(min_length=2, max_length=60),
        hs: str = Form(pattern="^[0-9]{6}$"),
        reporter: str = Form(max_length=160),
        partner: str = Form(max_length=160),
        interval: int = Form(360),
        threshold: float = Form(0, ge=0, le=1000, allow_inf_nan=False),
        local: bool = Form(False),
    ):
        same_origin(request)
        r, p = area(reporter), area(partner)
        product = product.strip()
        if (
            len(product) < 2
            or hs.startswith("00")
            or r == p
            or r not in MARKETS
            or (p != "000" and p not in MARKETS)
            or interval not in INTERVALS
            or (not local and (not MARKETS[r][2] or (p != "000" and not MARKETS[p][3])))
        ):
            raise HTTPException(
                422,
                "请检查商品名称、HS6、进口方及伙伴。仅查本地库可选择无 WITS 报告的市场。",
            )
        key = f"{r}-{p}-{hs}"
        with Session(engine) as s:
            lock_news(s, LOCK)
            w = s.get(TariffWatch, key) or TariffWatch(
                key=key, reporter=r, partner=p, hs=hs, product=product
            )
            w.interval, w.threshold, w.local, w.product = (
                interval,
                threshold,
                local,
                product,
            )
            w.enabled, w.running, w.force, w.due = True, False, False, 0
            w.revision += 1
            s.add(w)
            s.commit()
        app.state.tariff_worker.wake()
        return RedirectResponse(PAGE + "?queued=1", 303)

    @app.post(PAGE + "/watch/{key}", include_in_schema=False)
    def control(
        request: Request,
        key: str,
        action: Literal["pause", "resume", "check"] = Form(...),
    ):
        same_origin(request)
        with Session(engine) as s:
            lock_news(s, LOCK)
            w = s.get(TariffWatch, key)
            if not w:
                raise HTTPException(404, "监测不存在")
            if action == "check" and (not w.enabled or w.running):
                raise HTTPException(409, "请恢复监测或等待当前任务完成。")
            w.revision += 1
            w.enabled, w.running, w.force, w.due = (
                action != "pause",
                False,
                action == "check",
                0,
            )
            s.add(w)
            s.commit()
        app.state.tariff_worker.wake()
        return RedirectResponse(PAGE + ("" if action == "pause" else "?queued=1"), 303)

    @app.post(PAGE + "/idea/{key}", include_in_schema=False)
    def decide(
        request: Request,
        key: str,
        action: Literal["read", "restore", "select", "refresh"] = Form(...),
    ):
        same_origin(request)
        with Session(engine) as s:
            lock_news(s, LOCK)
            i = s.get(TariffIdea, key)
            if not i:
                raise HTTPException(404, "选题不存在")
            w = s.get(TariffWatch, i.watch)
            e = json.loads(i.evidence)
            redirect = PAGE + "?tab=" + i.status
            if i.superseded_by and action != "refresh":
                raise HTTPException(409, "记录已修订，请先查看新版。")
            if action == "select":
                m = "tariff:" + i.key
                if not s.get(TradeResearchMatter, m):
                    desc = f"{e['source']} · {e['date']} · HS {w.hs} · {market(w)} · {KINDS[i.kind]} · {e['delta']:+g} 个百分点"
                    reason = f"来源 SHA256 {e['meta']['sha']}"
                    if "line" in e:
                        reason += f" · 批次 {e['meta']['batch']} · 第 {e['line']} 行"
                    else:
                        reason += f" · {e['edition']} · {e['measure']}"
                    note = f"{desc}。{reason}。核对原产地、具体税目和生效条件。企业、新闻仅作线索。"
                    service.save_matter(
                        s,
                        m,
                        i.story,
                        source_url=link(w, e) or source_url(e["meta"].get("url", "")),
                        note=note,
                    )
                i.status, i.matter = "selected", m
                redirect = "/workbench/trade-needs?" + urlencode({"matter": m})
            elif action == "refresh":
                i.enrich_due, i.attempts = 0, 0
            elif not i.matter:
                i.status = (
                    "read"
                    if action == "read"
                    else "history"
                    if e["historical"]
                    else "new"
                )
            s.add(i)
            s.commit()
        if action == "refresh":
            app.state.tariff_worker.wake()
        return RedirectResponse(redirect, 303)

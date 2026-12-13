"""Durable monitoring and evidence enrichment. Never hold a connection across HTTP."""

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
from sqlalchemy import desc
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from ..desk.leases import LeaseLost, acquire
from ..policy_goods.models import PolicyGoodsRelation
from ..selection.source_content import source_url
from ..storage.articles import lock_news
from ..storage.models import Article
from .detect import compare, fingerprint, pack, slot, story
from .models import TariffIdea, TariffWatch

MARKETS = json.loads(
    (Path(__file__).resolve().parents[1] / "server/data/wits_markets.json").read_text(
        encoding="utf-8"
    )
)
LOCK = "tariff-watches"
LEASE = "tariff-monitor"
ZONE = ZoneInfo("Asia/Shanghai")
LOG = logging.getLogger(__name__)


def name(code):
    return "000 基准" if code == "000" else MARKETS.get(code, [code, code])[1]


def market(w):
    return (
        name(w.reporter) + "进口 · 基准 000"
        if w.partner == "000"
        else name(w.partner) + " → " + name(w.reporter)
    )


def settings():
    base = os.getenv("NEWS2DOUYIN_TRADE_VIEW_BASE_URL", "").strip().rstrip("/")
    if not source_url(base) or any(c in base for c in ("?", "#", chr(92))):
        return None
    if not urlsplit(base).hostname:
        return None
    return base, os.getenv("NEWS2DOUYIN_TRADE_VIEW_API_KEY", "").strip()


class ConnectionProblem(Exception):
    pass


def fetch(w, item=None):
    target = settings()
    if not target:
        raise ConnectionProblem("请先配置 TradeView 服务地址。")
    base, key = target
    monitor = item is None
    if monitor:
        params = {
            "json": {
                "reporter": w.reporter,
                "partner": w.partner,
                "hs_code": w.hs,
                "mode": "local" if w.local else "force" if w.force else "auto",
            }
        }
    else:
        day = item["date"]
        params = {
            "params": {
                "reporter": w.reporter,
                "hs_code": w.hs,
                "product": item["product"],
                "edition": item["edition"],
                "day": day + "-01-01" if len(day) == 4 else day,
            }
        }
    path = "/api/v1/tariffs/" + ("monitor" if monitor else "context")
    with requests.Session() as client:
        client.trust_env = False
        with client.request(
            "POST" if monitor else "GET",
            base + path,
            **params,
            headers={"X-API-Key": key} if key else {},
            allow_redirects=False,
            stream=True,
            timeout=(5, 125 if monitor else 45),
        ) as res:
            if res.status_code in (401, 403):
                raise ConnectionProblem(
                    "TradeView 拒绝访问，请检查服务密钥或内网访问设置。"
                )
            if res.status_code == 404:
                raise ConnectionProblem("未找到接口，请检查服务地址和 TradeView 版本。")
            if res.status_code == 422:
                raise ConnectionProblem(
                    "TradeView 无法核对该组数据，请检查编码或导入批次。"
                )
            if res.status_code != 200:
                raise ConnectionProblem(
                    f"TradeView 返回 HTTP {res.status_code}，未覆盖基线。"
                )
            body = bytearray()
            for chunk in res.iter_content(65536):
                body.extend(chunk)
                if len(body) > 12 * 1024**2:
                    raise ConnectionProblem("返回数据过大，已停止处理。")
    envelope = json.loads(body)
    data = envelope["data"]
    if (
        envelope["ok"] is not True
        or data["version"] != 1
        or data["reporter"] != w.reporter
        or data["hs_code"] != w.hs
        or (monitor and data["partner"] != w.partner)
    ):
        raise ConnectionProblem("TradeView 返回的版本、商品或经济体不匹配。")
    if monitor:
        if not isinstance(data["annual"], list) or not isinstance(
            data["actions"], list
        ):
            raise ValueError("invalid snapshot")
    elif not isinstance(data.get("trade"), dict) or not isinstance(
        data.get("companies"), list
    ):
        raise ValueError("invalid context")
    return data


def domestic(engine, hs, product):
    # Search a bounded, recent window using the existing primary key index.
    titles = (
        select(Article.id, Article.title, Article.published_at, Article.url)
        .order_by(Article.id.desc())
        .limit(20000)
        .subquery()
    )
    with Session(engine) as s:
        news = []
        seen = set()
        for title, day, url in s.exec(
            select(titles.c.title, titles.c.published_at, titles.c.url)
            .where(titles.c.title.contains(product, autoescape=True))
            .order_by(titles.c.id.desc())
            .limit(30)
        ):
            if source_url(url) and url not in seen:
                news.append({"title": title[:220], "day": day[:10], "url": url})
                seen.add(url)
            if len(news) == 5:
                break
        t = PolicyGoodsRelation
        notices = [
            {
                "title": x.source_title[:240],
                "version": x.source_version_id,
                "excerpt": x.excerpt[:240],
            }
            for x in s.exec(
                select(t)
                .where(t.reviewed_code == hs, t.status == "confirmed")
                .order_by(t.updated_at.desc())
                .limit(5)
            )
        ]
    return {"news": news, "notices": notices}


def _error(exc):
    if isinstance(exc, ConnectionProblem):
        return str(exc)
    if isinstance(exc, requests.RequestException):
        return "无法连接 TradeView 或请求超时，请检查服务状态。"
    return "数据格式或来源版本异常，已保留原有记录。"


class TariffWorker:
    def __init__(self, engine):
        self.engine = engine
        self.signal, self.closed = Event(), Event()
        self.thread = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.closed.clear()
        self.thread = Thread(target=self._run, name=LEASE, daemon=True)
        self.thread.start()

    def stop(self):
        self.closed.set()
        self.signal.set()
        if self.thread:
            self.thread.join(timeout=2)

    def wake(self):
        self.signal.set()

    def _run(self):
        while not self.closed.is_set():
            self.signal.clear()
            try:
                active = self.step()
            except LeaseLost:
                active = False
            except Exception:
                LOG.exception("Tariff worker pass failed")
                active = False
            self.signal.wait(1 if active else 30)

    def step(self, now=None):
        if self.closed.is_set() or not settings():
            return False
        now = now or datetime.now(timezone.utc)
        stamp = now.isoformat(timespec="seconds")
        due = now.timestamp()
        # An idle installation should not compete with news collection for writes.
        with Session(self.engine) as s:
            if (
                not s.exec(
                    select(TariffWatch.key)
                    .where(TariffWatch.enabled.is_(True), TariffWatch.due <= due)
                    .limit(1)
                ).first()
                and not s.exec(
                    select(TariffIdea.key)
                    .where(TariffIdea.enrich_due >= 0, TariffIdea.enrich_due <= due)
                    .limit(1)
                ).first()
            ):
                return False
        with acquire(self.engine, LEASE, seconds=195) as lease:
            if not lease:
                return False
            with Session(self.engine, expire_on_commit=False) as s:
                lock_news(s, LOCK, "lease/" + LEASE)
                lease.confirm(s)
                w = s.exec(
                    select(TariffWatch)
                    .where(TariffWatch.enabled.is_(True), TariffWatch.due <= due)
                    .order_by(TariffWatch.due, TariffWatch.key)
                    .limit(1)
                ).first()
                if w:
                    w.running = True
                    s.add(w)
                    idea = None
                else:
                    idea = s.exec(
                        select(TariffIdea)
                        .where(TariffIdea.enrich_due >= 0, TariffIdea.enrich_due <= due)
                        .order_by(
                            TariffIdea.enrich_due,
                            desc(TariffIdea.found),
                            desc(TariffIdea.day),
                        )
                        .limit(1)
                    ).first()
                    if not idea:
                        return False
                    w = s.get(TariffWatch, idea.watch)
                s.commit()
            if idea:
                self.enrich(lease, w, idea, due)
                return True
            error = ""
            try:
                data = fetch(w)
                state, items, skipped = compare(
                    json.loads(w.state), data, now.astimezone(ZONE).date(), w.threshold
                )
                encoded = pack(state)
                note = f"WITS {len(data['annual'])} 年 · WTO {len(data['actions'])} 行"
                if skipped:
                    note += f" · {skipped} 条口径不清，未生成选题"
                if data["wits_error"]:
                    note += " · WITS 未更新"
            except (
                ValueError,
                TypeError,
                AttributeError,
                KeyError,
                ConnectionProblem,
                OSError,
                SQLAlchemyError,
                OverflowError,
                requests.RequestException,
            ) as exc:
                error = _error(exc)
            if self.closed.is_set():
                return False
            with Session(self.engine) as s:
                lock_news(s, LOCK, "lease/" + LEASE)
                lease.confirm(s)
                live = s.get(TariffWatch, w.key)
                if live is None or live.revision != w.revision:
                    return True
                live.running, live.force, live.checked = False, False, stamp
                if not error:
                    live.last_success, live.state, live.status = stamp, encoded, note
                    if data["wits_error"]:
                        error = "WITS 暂不可用，已保留上次有效年度数据并单独检查 WTO。"
                    for item in items:
                        key = fingerprint(w.key, item)
                        if s.get(TariffIdea, key) is not None:
                            continue
                        item["product"] = w.product
                        group = slot(w.key, item)
                        if item["kind"].endswith("revision"):
                            for prior in s.exec(
                                select(TariffIdea).where(
                                    TariffIdea.slot == group,
                                    TariffIdea.superseded_by == "",
                                )
                            ):
                                prior.superseded_by = key
                                if prior.status == "new":
                                    prior.status = "history"
                                s.add(prior)
                        s.add(
                            TariffIdea(
                                key=key,
                                watch=w.key,
                                found=stamp,
                                product=w.product,
                                status="history" if item["historical"] else "new",
                                kind=item["kind"],
                                day=item["date"],
                                slot=group,
                                story=story(
                                    w.product,
                                    name(w.reporter),
                                    name(w.partner) if w.partner != "000" else "",
                                    item,
                                ),
                                evidence=pack(item),
                            )
                        )
                live.error = error
                live.due = due + (min(w.interval, 30) if error else w.interval) * 60
                s.add(live)
                s.commit()
            return True

    def enrich(self, lease, w, idea, due):
        result = {}
        try:
            result.update(domestic(self.engine, w.hs, idea.product))
            result.update(fetch(w, json.loads(idea.evidence)))
            pack(result)
        except (
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            ConnectionProblem,
            OSError,
            SQLAlchemyError,
            OverflowError,
            requests.RequestException,
        ) as exc:
            result["error"] = _error(exc)
        if self.closed.is_set():
            return
        with Session(self.engine) as s:
            lock_news(s, LOCK, "lease/" + LEASE)
            lease.confirm(s)
            current = s.get(TariffIdea, idea.key)
            if not current or current.enrich_due != idea.enrich_due:
                return
            current.attempts += 1
            current.enrich_due = (
                due + 300 * current.attempts
                if result.get("error") and current.attempts < 3
                else -1
            )
            current.context = pack(
                {**json.loads(current.context), "error": "", **result}
            )
            s.add(current)
            s.commit()

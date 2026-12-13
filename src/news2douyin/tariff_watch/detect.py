"""Compare like with like, keep the original values and never infer a repeal."""

import hashlib
import json
import math
import re
from datetime import date, timedelta


def pack(x):
    return json.dumps(
        x, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def identity(x):
    return hashlib.sha256(pack(x).encode()).hexdigest()


def number(v):
    if v is None:
        return None
    if type(v) not in (int, float) or not math.isfinite(v) or abs(v) > 1e9:
        raise ValueError("invalid rate")
    return float(v) or 0.0


def annual_changes(old, snap, today):
    # Blank observations cannot remove a previous snapshot. A comparison
    # still requires both endpoints to be present in the current response.
    history = old.get("years", {})
    series = {}
    provenance = old.get("year_meta", {})
    for row in snap["annual"]:
        year = row["year"]
        rate = number(row["rate"])
        if (
            type(year) != int
            or not 1900 <= year <= 2099
            or row["kind"] not in ("MFN", "PREF")
            or not re.fullmatch(r"H[0-9]{1,2}", row["edition"])
            or year in series
        ):
            raise ValueError("invalid WITS observation")
        if rate is not None:
            series[year] = {
                "year": year,
                "rate": rate,
                "edition": row["edition"],
                "kind": row["kind"],
            }
    out = []
    for y, b in sorted(series.items()):
        prior = history.get(str(y))
        a = series.get(y - 1)
        if prior:
            if prior == b:
                continue
            a = prior
            kind = "wits_revision"
        else:
            if not a or a["rate"] == b["rate"]:
                continue
            kind = "annual"
        if (a["kind"], a["edition"]) != (b["kind"], b["edition"]):
            continue
        historical = (
            not history
            or y < today.year - 1
            or (not prior and y <= max(map(int, history)))
        )
        out.append(
            {
                "source": "WITS",
                "kind": kind,
                "date": str(y),
                "edition": b["edition"],
                "measure": b["kind"],
                "before": a["rate"],
                "after": b["rate"],
                "delta": round(b["rate"] - a["rate"], 8),
                "from_year": a["year"],
                "meta": snap["wits"],
                "prior_meta": provenance.get(str(y), {}),
                "historical": historical,
            }
        )
    if series:
        old["years"] = {**history, **{str(y): v for y, v in series.items()}}
        old["year_meta"] = {**provenance, **{str(y): snap["wits"] for y in series}}
    return out


def action_changes(old, snap, today):
    meta = snap["wto"]
    if meta:
        date.fromisoformat(meta["release"])
        if meta["release"] < old.get("release", ""):
            raise ValueError("earlier release")
        old["release"] = meta["release"]
    # Slot identity excludes batch, ordering and source text formatting.
    # Multiple rates sharing one slot are ambiguous and require human review.
    previous = old.get("actions", {})
    dates = {}
    slots = {}
    alerts = []
    skipped = 0
    for row in snap["actions"]:
        day = date.fromisoformat(row["effective"])
        if not meta or not 1900 <= day.year <= 2099:
            raise ValueError("invalid WTO release")
        key = identity(
            [day.isoformat(), row["measure"].strip(), row["edition"].strip()]
        )
        dates[key] = day
        a, b, d = [number(row[k]) for k in ("before", "after", "delta")]
        if a is not None and b is not None:
            calculated = round(b - a, 8)
            if d is None:
                d = calculated
            elif abs(d - calculated) > 1e-6:
                skipped += 1
                continue
        slots.setdefault(key, {})[(a, b, d)] = row
    current = {}
    for key, versions in slots.items():
        if len(versions) != 1:
            skipped += 1
            continue
        (((a, b, d), row),) = versions.items()
        day = dates[key]
        signature = identity([a, b, d])
        prior = previous.get(key, {})
        current[key] = {
            "signature": signature,
            "before": a,
            "after": b,
            "delta": d,
            "batch": meta["batch"],
            "line": row["line"],
            "sha": meta["sha"],
            "serial": prior.get("serial", 0),
        }
        if prior.get("signature") == signature:
            continue
        revision = key in previous
        current[key]["serial"] += 1
        if d is None:
            skipped += 1
            continue
        if d == 0 and not revision:
            continue
        historical = "actions" not in old or day < today - timedelta(days=30)
        alerts.append(
            {
                "source": "WTO–IMF",
                "kind": "wto_revision" if revision else "action",
                "date": day.isoformat(),
                "edition": row["edition"],
                "measure": row["measure"],
                "before": a,
                "after": b,
                "delta": d,
                "reference": row["reference"],
                "previous": prior,
                "serial": current[key]["serial"],
                "line": row["line"],
                "meta": meta,
                "historical": historical,
            }
        )
    old["actions"] = {**previous, **current}
    return alerts, skipped


def compare(state, snap, today, threshold):
    state = dict(state)
    wits = [] if snap["wits_error"] else annual_changes(state, snap, today)
    actions, skipped = action_changes(state, snap, today)
    alerts = []
    for candidates in (actions, wits):
        # Keep one retrospective per source per check. Do not flood the inbox on setup.
        older = []
        for item in candidates:
            if abs(item["delta"]) < threshold and not item["kind"].endswith("revision"):
                continue
            if item["historical"] and not item["kind"].endswith("revision"):
                older.append(item)
            else:
                alerts.append(item)
        if older:
            alerts.append(max(older, key=lambda x: (x["date"], abs(x["delta"]))))
    return state, alerts, skipped


def fingerprint(watch, event):
    return identity(
        [
            watch,
            *[
                event.get(k)
                for k in (
                    "source",
                    "kind",
                    "date",
                    "edition",
                    "measure",
                    "from_year",
                    "serial",
                    "before",
                    "after",
                    "delta",
                )
            ],
        ]
    )


def slot(watch, item):
    return identity(
        [
            watch,
            item["source"],
            item["date"],
            item["edition"].strip(),
            item["measure"].strip(),
        ]
    )


def story(product, reporter, origin, item):
    route = (
        f"{reporter}从{origin}进口{product}" if origin else f"{reporter}进口{product}"
    )
    if item["kind"].endswith("revision"):
        return f"{route}的税率记录有修订，原始文件改了什么？"
    if item["kind"] == "annual":
        return f"{route}的平均税率变了，原因是政策调整，还是税目构成变化？"
    change = "上调" if item["delta"] > 0 else "下调"
    move = f"税率{change} {abs(item['delta']):g} 个百分点"
    if item["before"] is not None and item["after"] is not None:
        move = f"税率从 {item['before']:g}% 调至 {item['after']:g}%"
    if item["delta"] > 0:
        return f"{route}，{move}。你会换供应商，还是找原供应商压价？"
    return f"{route}，{move}。省下的钱会留给进口商，还是让给客户？"

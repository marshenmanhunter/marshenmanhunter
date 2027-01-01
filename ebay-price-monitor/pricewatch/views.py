"""Views: regroup a watch's saved listings by title words, with no API call.

A view is a list of groups, each with title words. A listing belongs to the first group with any
of its words in the title ("5600" matches "DDR5-5600" but not "56000"). Numbers for "now" come
from each search's last scan. The daily lines are rebuilt from saved prices: a listing counts on
every day between its first and last sighting, at the price it had that day.
"""

from __future__ import annotations

from datetime import date, datetime

from .listing import _has_word
from .stats import percentile

OTHER = "Other"
MIN_PER_DAY = 3  # a group's daily median needs this many listings


def classify(title: str | None, view: dict) -> str | None:
    t = (title or "").lower()
    for g in view["groups"]:
        if any(_has_word(t, w) for w in g["words"]):
            return g["name"]
    return None


def find(item, name: str | None) -> dict | None:
    return next((v for v in item.views if v["name"] == name), None) if name else None


def current(store, keys: list[str]) -> list:
    """Clean listings in each search's last good scan, one row per eBay listing, cheapest first."""
    rows, seen = [], set()
    for k in keys:
        last = store.conn.execute(
            "SELECT ts FROM runs WHERE item_key=? AND error IS NULL ORDER BY id DESC LIMIT 1", (k,)).fetchone()
        if not last:
            continue
        for r in store.conn.execute(
                "SELECT * FROM listings WHERE item_key=? AND gone_at IS NULL AND COALESCE(status,'clean')='clean'"
                " AND last_seen=?", (k, last["ts"])):
            if r["item_id"] not in seen:
                seen.add(r["item_id"])
                rows.append(r)
    rows.sort(key=lambda r: r["last_total"] or 0)
    return rows


def _day(ts: str) -> date:
    return datetime.fromisoformat(ts).date()


def _series(store, keys: list[str], view: dict, since: date | None, today: date) -> dict[str, list]:
    q = ",".join("?" * len(keys))
    listings, seen = [], set()
    for r in store.conn.execute(
            f"SELECT item_key, item_id, title, first_seen, last_seen, first_total FROM listings"
            f" WHERE item_key IN ({q}) AND COALESCE(status,'clean')='clean'", keys):
        g = classify(r["title"], view)
        if g is None or r["item_id"] in seen:
            continue
        last = min(_day(r["last_seen"]), today)
        if since and last < since:
            continue
        seen.add(r["item_id"])
        listings.append((r, g, last))
    points: dict[tuple, list] = {}
    for p in store.conn.execute(
            f"SELECT item_key, item_id, ts, total FROM price_history WHERE item_key IN ({q}) ORDER BY ts", keys):
        points.setdefault((p["item_key"], p["item_id"]), []).append((_day(p["ts"]), p["total"]))
    by_day: dict[str, dict[date, list]] = {g["name"]: {} for g in view["groups"]}
    for r, g, last in listings:
        first = _day(r["first_seen"])
        pts = points.get((r["item_key"], r["item_id"]), [])
        price, i = r["first_total"], 0
        d = first
        while d <= last:
            while i < len(pts) and pts[i][0] <= d:
                price = pts[i][1]
                i += 1
            if (since is None or d >= since) and price is not None:
                by_day[g].setdefault(d, []).append(price)
            d = date.fromordinal(d.toordinal() + 1)
    return {g: [[d.isoformat(), percentile(sorted(v), 0.5)] for d, v in sorted(days.items()) if len(v) >= MIN_PER_DAY]
            for g, days in by_day.items()}


def compute(store, keys: list[str], view: dict, since: date | None, today: date) -> dict:
    """One view: per group its median, lowest price and listings now, plus a daily median line."""
    now = current(store, keys)
    totals: dict[str, list] = {g["name"]: [] for g in view["groups"]}
    other = 0
    for r in now:
        g = classify(r["title"], view)
        if g is None:
            other += 1
        elif r["last_total"] is not None:
            totals[g].append(r["last_total"])
    series = _series(store, keys, view, since, today) if keys else {}
    rows = []
    for g in view["groups"]:
        vals = sorted(totals[g["name"]])
        rows.append({"name": g["name"], "words": g["words"], "listings": len(vals),
                     "median": percentile(vals, 0.5) if vals else None, "lowest": vals[0] if vals else None,
                     "series": series.get(g["name"], [])})
    return {"name": view["name"], "rows": rows, "other": other, "total": len(now)}

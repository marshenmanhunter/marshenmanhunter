"""The daily API budget.

Every scan fetches all the pages its search needs. Only when all watches together would pass
the daily limit does pricewatch limit pages, and then the biggest searches first: one page
limit for everyone, set as high as the budget allows, so small searches keep every page.

A live check backs this up: when today's real count is close to the limit, a scan fetches
only the pages that are left.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

PAGE_SIZE = 200
MAX_PAGES = 50  # eBay returns at most 10,000 listings per search
DAILY_LIMIT = 5000  # Browse API default for a new key
HISTORY_RUNS = 10  # how many recent scans set a search's size and its other calls


@dataclass
class Entry:
    key: str
    name: str
    scans_per_day: float
    need_pages: int  # pages to fetch every listing
    other_per_day: float  # stock checks, option lookups and the like


@dataclass
class Plan:
    cap: int | None  # pages per scan for every search, None when nothing is limited
    needed: int  # calls a day with every page of every search
    planned: int  # calls a day with the cap
    limit: int = DAILY_LIMIT
    limited: list[Entry] = field(default_factory=list)


def pages_for(total: int) -> int:
    return max(1, min(MAX_PAGES, math.ceil((total or 0) / PAGE_SIZE)))


def search_calls(need: int, cap: int | None) -> int:
    """Calls one scan makes for its search: its pages, plus the cheapest page when it stops short."""
    if cap is None or need <= cap:
        return need
    return cap + 1


def _cost(entries: list[Entry], cap: int | None) -> float:
    return sum(e.other_per_day + search_calls(e.need_pages, cap) * e.scans_per_day for e in entries)


def plan(entries: list[Entry], limit: int = DAILY_LIMIT) -> Plan:
    needed = _cost(entries, None)
    if needed <= limit or not entries:
        return Plan(None, round(needed), round(needed), limit)
    cap = 1
    for c in range(max(e.need_pages for e in entries) - 1, 0, -1):
        if _cost(entries, c) <= limit:
            cap = c
            break
    return Plan(cap, round(needed), round(_cost(entries, cap)), limit,
                [e for e in entries if e.need_pages > cap])


def live_cap(used_today: int, limit: int = DAILY_LIMIT) -> int | None:
    """Pages a scan may still fetch today, keeping one call for the cheapest page. None: no limit yet."""
    left = limit - used_today
    if left > MAX_PAGES + 1:
        return None
    return max(1, left - 1)


def used_today(store) -> int:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    row = store.conn.execute("SELECT COALESCE(SUM(api_calls),0) AS n FROM runs WHERE ts >= ?", (today,)).fetchone()
    return int(row["n"])


def entry(store, key: str, name: str, scans_per_day: float) -> Entry:
    """A search's size and other calls, from its recent scans. A new search counts as 1 page."""
    rows = store.conn.execute(
        "SELECT total_available, fetched, complete, api_calls, search_calls FROM runs WHERE item_key=? AND error IS NULL"
        " AND total_available IS NOT NULL ORDER BY id DESC LIMIT ?", (key, HISTORY_RUNS)).fetchall()
    if not rows:
        return Entry(key, name, scans_per_day, 1, 0.0)
    need = pages_for(rows[0]["total_available"])
    other = []
    for r in rows:
        if r["api_calls"] is None:
            continue
        if r["search_calls"] is not None:
            pages = r["search_calls"]
        else:  # scans from before search calls were recorded
            pages = pages_for(r["total_available"]) if r["complete"] else math.ceil((r["fetched"] or 0) / PAGE_SIZE) + 1
        other.append(max(0, r["api_calls"] - pages))
    return Entry(key, name, scans_per_day, need, (sum(other) / len(other) if other else 0.0) * scans_per_day)

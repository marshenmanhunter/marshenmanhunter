"""SQLite history.

Tables:
  runs           one row per scan of one item: counts, asking and likely-sold stats, warnings
  listings       every listing ever seen for an item, its latest state, and why it left
  price_history  a listing's price each time it changed
  candidates     outliers found in each scan
  alert_log      every alert pushed, forever
  alerts         dedupe state: last alerted price per listing
  events         item edits, renames, archives, search changes
  watch_items    the items you watch, managed from the web page (settings as JSON)
  item_meta      latest settings of every item, so a deleted item can be restored
  model_discovery  per watch with tracked models: eBay's breakdown by item detail, and new models found

No seller usernames or buyer data are stored. Only item ID, title, URL, image, condition,
seller feedback numbers and price.

Older databases upgrade in place on open: new columns and tables are added, nothing is lost.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Iterable

from .listing import Listing
from .stats import Summary

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_key TEXT NOT NULL,
    ts TEXT NOT NULL,
    total_available INTEGER,
    sample_size INTEGER,
    complete INTEGER,
    median REAL, p10 REAL, p25 REAL, p75 REAL, p90 REAL,
    min REAL, max REAL, mad REAL
);
CREATE INDEX IF NOT EXISTS idx_runs_item_ts ON runs(item_key, ts);

CREATE TABLE IF NOT EXISTS listings (
    item_key TEXT NOT NULL,
    item_id TEXT NOT NULL,
    title TEXT,
    url TEXT,
    condition TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    first_total REAL,
    last_total REAL,
    gone_at TEXT,
    PRIMARY KEY (item_key, item_id)
);
CREATE INDEX IF NOT EXISTS idx_listings_gone ON listings(item_key, gone_at);

CREATE TABLE IF NOT EXISTS alerts (
    item_key TEXT NOT NULL,
    item_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    total REAL NOT NULL,
    ts TEXT NOT NULL,
    PRIMARY KEY (item_key, item_id, kind)
);

CREATE TABLE IF NOT EXISTS price_history (
    item_key TEXT NOT NULL,
    item_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    total REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_price_history ON price_history(item_key, item_id, ts);

CREATE TABLE IF NOT EXISTS candidates (
    run_id INTEGER NOT NULL,
    item_key TEXT NOT NULL,
    item_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    total REAL NOT NULL,
    pct_below REAL,
    z REAL,
    baseline REAL,
    baseline_label TEXT,
    flags TEXT,
    alerted INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_candidates_run ON candidates(run_id);
CREATE INDEX IF NOT EXISTS idx_candidates_item ON candidates(item_key, run_id);

CREATE TABLE IF NOT EXISTS alert_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    item_key TEXT NOT NULL,
    item_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    total REAL NOT NULL,
    pct_below REAL,
    baseline REAL,
    baseline_label TEXT,
    title TEXT,
    url TEXT
);
CREATE INDEX IF NOT EXISTS idx_alert_log_ts ON alert_log(ts);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    item_key TEXT,
    kind TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_item ON events(item_key, ts);

CREATE TABLE IF NOT EXISTS watch_items (
    item_key TEXT PRIMARY KEY,
    position INTEGER NOT NULL,
    settings TEXT NOT NULL,
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stock_cache (
    lookup_id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    info TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS variation_cache (
    group_id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    shown_total REAL,
    variants TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_discovery (
    watch_key TEXT PRIMARY KEY,
    ok_ts TEXT,
    tried_ts TEXT NOT NULL,
    data TEXT,
    known TEXT NOT NULL DEFAULT '[]',
    new_models TEXT NOT NULL DEFAULT '[]',
    error TEXT
);

CREATE TABLE IF NOT EXISTS item_meta (
    item_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    settings TEXT NOT NULL,
    updated TEXT NOT NULL
);
"""

# Columns added after the first release. Old databases get them on open.
NEW_COLUMNS = {
    "runs": [
        ("fetched", "INTEGER"),
        ("kept", "INTEGER"),
        ("excluded", "INTEGER"),
        ("gone_now", "INTEGER"),
        ("sold_n", "INTEGER"),
        ("sold_median", "REAL"),
        ("sold_p25", "REAL"),
        ("sold_p75", "REAL"),
        ("baseline_label", "TEXT"),
        ("learning", "INTEGER"),
        ("outliers", "INTEGER"),
        ("new_alerts", "INTEGER"),
        ("api_calls", "INTEGER"),
        ("duration_s", "REAL"),
        ("warnings", "TEXT"),
        ("excluded_reasons", "TEXT"),
        ("search_sig", "TEXT"),
        ("error", "TEXT"),
        ("search_calls", "INTEGER"),  # pages fetched, plus the cheapest page when the search stopped short
    ],
    "listings": [
        ("price", "REAL"),
        ("shipping", "REAL"),
        ("image_url", "TEXT"),
        ("buying_options", "TEXT"),
        ("seller_score", "INTEGER"),
        ("seller_pct", "REAL"),
        ("min_total", "REAL"),
        ("status", "TEXT DEFAULT 'clean'"),
        ("exclude_reason", "TEXT"),
        ("gone_reason", "TEXT"),
    ],
}

# Why a listing left tracking. NULL means it vanished from a complete scan: likely sold.
GONE_SEARCH_CHANGED = "search changed"
GONE_FILTERED = "now filtered out"

# Re-alert on a listing we already flagged only when its price drops by at least this share.
REALERT_DROP = 0.03

ITEM_TABLES = ("runs", "listings", "alerts", "price_history", "candidates", "alert_log", "events", "item_meta")


def read_watch_items(path: str) -> list[dict] | None:
    """Items saved from the web page, or None when there are none. Read-only: never creates the file."""
    import os

    if not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
        try:
            rows = conn.execute("SELECT settings FROM watch_items ORDER BY position, created").fetchall()
        finally:
            conn.close()
    except sqlite3.DatabaseError:  # no such table yet, or not a database
        return None
    return [json.loads(r[0]) for r in rows] or None


def _iso(ts: datetime) -> str:
    return ts.isoformat()


class Store:
    def __init__(self, path: str):
        # check_same_thread=False: the web server opens one Store per request thread.
        self.conn = sqlite3.connect(path, timeout=15, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        try:
            # WAL lets the web page read while a scan writes. Some network filesystems refuse it.
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        for table, cols in NEW_COLUMNS.items():
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols:
                if name not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # --- writes -------------------------------------------------------------

    def record_run(
        self,
        item_key: str,
        ts: datetime,
        total_available: int,
        sample_size: int,
        complete: bool,
        s: Summary | None,
        **extra: Any,
    ) -> int:
        """Insert one scan. extra holds any NEW_COLUMNS value; lists and dicts are stored as JSON."""
        vals = (s.median, s.p10, s.p25, s.p75, s.p90, s.min, s.max, s.mad) if s else (None,) * 8
        cols = ["item_key", "ts", "total_available", "sample_size", "complete",
                "median", "p10", "p25", "p75", "p90", "min", "max", "mad"]
        args: list[Any] = [item_key, _iso(ts), total_available, sample_size, int(complete), *vals]
        allowed = {c for c, _ in NEW_COLUMNS["runs"]}
        for k, v in extra.items():
            if k not in allowed:
                raise ValueError(f"unknown run column {k}")
            cols.append(k)
            args.append(json.dumps(v) if isinstance(v, (list, dict)) else v)
        cur = self.conn.execute(
            f"INSERT INTO runs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", args
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def record_error(self, item_key: str, ts: datetime, message: str, api_calls: int | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs (item_key, ts, error, api_calls) VALUES (?,?,?,?)",
            (item_key, _iso(ts), message[:2000], api_calls),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def upsert_excluded(self, item_key: str, rejected: list[tuple[Listing, str]], ts: datetime) -> None:
        """Remember filtered-out listings and why, so the web page can show what your filters catch.
        They never count toward stats or likely-sold."""
        now = _iso(ts)
        self.conn.executemany(
            """
            INSERT INTO listings (item_key, item_id, title, url, condition, first_seen, last_seen,
                                  first_total, last_total, price, shipping, image_url, status, exclude_reason)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'excluded',?)
            ON CONFLICT(item_key, item_id) DO UPDATE SET
                title=excluded.title, url=excluded.url, last_seen=excluded.last_seen,
                last_total=excluded.last_total, price=excluded.price, shipping=excluded.shipping,
                image_url=excluded.image_url, status='excluded', exclude_reason=excluded.exclude_reason
            """,
            [
                (item_key, l.item_id, l.title, l.url, l.condition, now, now, l.total, l.total,
                 l.price, l.shipping, l.image_url, reason)
                for l, reason in rejected
            ],
        )
        self.conn.commit()

    def upsert_listings(self, item_key: str, listings: Iterable[Listing], ts: datetime) -> int:
        """Store clean listings. Logs a price point for new listings and price changes.
        Returns how many listings changed price since the last scan."""
        listings = list(listings)
        now = _iso(ts)
        prev = {
            r["item_id"]: r["last_total"]
            for r in self.conn.execute(
                "SELECT item_id, last_total FROM listings WHERE item_key=?", (item_key,)
            )
        }
        changed = 0
        points = []
        for l in listings:
            old = prev.get(l.item_id)
            if old is None or abs(old - l.total) >= 0.005:
                points.append((item_key, l.item_id, now, l.total))
                if old is not None:
                    changed += 1
        self.conn.executemany(
            """
            INSERT INTO listings (item_key, item_id, title, url, condition, first_seen, last_seen,
                                  first_total, last_total, gone_at, price, shipping, image_url,
                                  buying_options, seller_score, seller_pct, min_total, status,
                                  exclude_reason, gone_reason)
            VALUES (?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,?,'clean',NULL,NULL)
            ON CONFLICT(item_key, item_id) DO UPDATE SET
                title=excluded.title, url=excluded.url, condition=excluded.condition,
                last_seen=excluded.last_seen, last_total=excluded.last_total, gone_at=NULL,
                price=excluded.price, shipping=excluded.shipping, image_url=excluded.image_url,
                buying_options=excluded.buying_options, seller_score=excluded.seller_score,
                seller_pct=excluded.seller_pct, status='clean', exclude_reason=NULL, gone_reason=NULL,
                min_total=MIN(COALESCE(listings.min_total, excluded.last_total), excluded.last_total)
            """,
            [
                (item_key, l.item_id, l.title, l.url, l.condition, now, now, l.total, l.total,
                 l.price, l.shipping, l.image_url, ",".join(l.buying_options),
                 l.seller_score, l.seller_pct, l.total)
                for l in listings
            ],
        )
        self.conn.executemany(
            "INSERT INTO price_history (item_key, item_id, ts, total) VALUES (?,?,?,?)", points
        )
        self.conn.commit()
        return changed

    def mark_gone(self, item_key: str, seen_ids: set[str], ts: datetime, reason: str | None = None) -> int:
        """Mark tracked listings missing from a complete scan as gone. Returns how many.
        reason=None means likely sold. Any other reason keeps them out of the sold baseline."""
        rows = self.conn.execute(
            "SELECT item_id FROM listings WHERE item_key=? AND gone_at IS NULL AND COALESCE(status,'clean')='clean'",
            (item_key,),
        ).fetchall()
        gone = [(_iso(ts), reason, item_key, r["item_id"]) for r in rows if r["item_id"] not in seen_ids]
        self.conn.executemany(
            "UPDATE listings SET gone_at=?, gone_reason=? WHERE item_key=? AND item_id=?", gone
        )
        self.conn.commit()
        return len(gone)

    def mark_filtered(self, item_key: str, rejected: list[tuple[Listing, str]], ts: datetime) -> int:
        """Tracked listings that the current filters now reject stop counting toward likely-sold.
        Without this, a listing you just excluded (say an XM4 in an XM5 search) would count as
        a sale when it later vanishes."""
        ids = {l.item_id: r for l, r in rejected}
        if not ids:
            return 0
        rows = self.conn.execute(
            "SELECT item_id FROM listings WHERE item_key=? AND gone_at IS NULL AND COALESCE(status,'clean')='clean'",
            (item_key,),
        ).fetchall()
        hit = [(_iso(ts), GONE_FILTERED, ids[r["item_id"]], item_key, r["item_id"])
               for r in rows if r["item_id"] in ids]
        self.conn.executemany(
            "UPDATE listings SET gone_at=?, gone_reason=?, exclude_reason=? WHERE item_key=? AND item_id=?", hit
        )
        self.conn.commit()
        return len(hit)

    def stock_cache_get(self, ids: list[str], fresh_after: datetime) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            q = "SELECT lookup_id, ts, info FROM stock_cache WHERE lookup_id IN (%s)" % ",".join("?" * len(chunk))
            for r in self.conn.execute(q, chunk):
                try:
                    if datetime.fromisoformat(r["ts"]) >= fresh_after:
                        out[r["lookup_id"]] = json.loads(r["info"])
                except (TypeError, ValueError):
                    pass
        return out

    def stock_cache_put(self, info: dict[str, dict], ts: datetime) -> None:
        now = _iso(ts)
        self.conn.executemany(
            "INSERT INTO stock_cache (lookup_id, ts, info) VALUES (?,?,?) "
            "ON CONFLICT(lookup_id) DO UPDATE SET ts=excluded.ts, info=excluded.info",
            [(k, now, json.dumps(v)) for k, v in info.items()])
        self.conn.execute("DELETE FROM stock_cache WHERE ts < ?", (_iso(ts - timedelta(days=2)),))
        self.conn.commit()

    def variation_cache_get(self, group_id: str) -> dict | None:
        r = self.conn.execute("SELECT ts, shown_total, variants FROM variation_cache WHERE group_id=?", (group_id,)).fetchone()
        if not r:
            return None
        try:
            return {"ts": datetime.fromisoformat(r["ts"]), "shown_total": r["shown_total"], "variants": json.loads(r["variants"])}
        except (TypeError, ValueError):
            return None

    def variation_cache_put(self, group_id: str, ts: datetime, shown_total: float, variants: list) -> None:
        from .variations import dumps

        self.conn.execute(
            "INSERT INTO variation_cache (group_id, ts, shown_total, variants) VALUES (?,?,?,?) "
            "ON CONFLICT(group_id) DO UPDATE SET ts=excluded.ts, shown_total=excluded.shown_total, variants=excluded.variants",
            (group_id, _iso(ts), shown_total, dumps(variants)))
        self.conn.execute("DELETE FROM variation_cache WHERE ts < ?", (_iso(ts - timedelta(days=3)),))
        self.conn.commit()

    def record_candidates(self, run_id: int, item_key: str, cands: list, alerted_ids: set[str]) -> None:
        self.conn.executemany(
            "INSERT INTO candidates (run_id, item_key, item_id, kind, total, pct_below, z, baseline,"
            " baseline_label, flags, alerted) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (run_id, item_key, c.listing.item_id, c.kind, c.listing.total, c.pct_below, c.z,
                 c.baseline, c.baseline_label, json.dumps(c.flags), int(c.listing.item_id in alerted_ids))
                for c in cands
            ],
        )
        self.conn.commit()

    def should_alert(self, item_key: str, item_id: str, kind: str, total: float, ts: datetime) -> bool:
        """True for a new alert or a further price drop. Records the alert when True."""
        row = self.conn.execute(
            "SELECT total FROM alerts WHERE item_key=? AND item_id=? AND kind=?",
            (item_key, item_id, kind),
        ).fetchone()
        if row and total > row["total"] * (1 - REALERT_DROP):
            return False
        self.conn.execute(
            "INSERT OR REPLACE INTO alerts (item_key, item_id, kind, total, ts) VALUES (?,?,?,?,?)",
            (item_key, item_id, kind, total, _iso(ts)),
        )
        self.conn.commit()
        return True

    def forget_alert(self, item_key: str, item_id: str, kind: str) -> None:
        """The push reached nobody. Drop the "already alerted" mark so the next scan tries again."""
        self.conn.execute("DELETE FROM alerts WHERE item_key=? AND item_id=? AND kind=?", (item_key, item_id, kind))
        self.conn.commit()

    def log_alert(self, item_key: str, cand, ts: datetime) -> None:
        l = cand.listing
        last = self.conn.execute(
            "SELECT total FROM alert_log WHERE item_key=? AND item_id=? AND kind=? ORDER BY id DESC LIMIT 1",
            (item_key, l.item_id, cand.kind),
        ).fetchone()
        if last and last["total"] == l.total:
            return  # a repeat of a push that failed: already in the log
        self.conn.execute(
            "INSERT INTO alert_log (ts, item_key, item_id, kind, total, pct_below, baseline, baseline_label, title, url)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (_iso(ts), item_key, l.item_id, cand.kind, l.total, cand.pct_below, cand.baseline,
             cand.baseline_label, l.title, l.url),
        )
        self.conn.commit()

    def add_event(self, item_key: str | None, kind: str, message: str, ts: datetime) -> None:
        self.conn.execute(
            "INSERT INTO events (ts, item_key, kind, message) VALUES (?,?,?,?)",
            (_iso(ts), item_key, kind, message),
        )
        self.conn.commit()

    def save_item_meta(self, item_key: str, name: str, settings: dict, ts: datetime) -> None:
        self.conn.execute(
            "INSERT INTO item_meta (item_key, name, settings, updated) VALUES (?,?,?,?)"
            " ON CONFLICT(item_key) DO UPDATE SET name=excluded.name, settings=excluded.settings,"
            " updated=excluded.updated",
            (item_key, name, json.dumps(settings), _iso(ts)),
        )
        self.conn.commit()

    def move_history(self, old_key: str, new_key: str) -> None:
        """Rename or merge: every row of old_key now belongs to new_key."""
        if old_key == new_key:
            return
        for table in ITEM_TABLES:
            if table in ("listings", "alerts", "item_meta"):
                # Primary keys include item_key. On a clash the row new_key already has stays.
                self.conn.execute(f"UPDATE OR IGNORE {table} SET item_key=? WHERE item_key=?", (new_key, old_key))
                self.conn.execute(f"DELETE FROM {table} WHERE item_key=?", (old_key,))
            else:
                self.conn.execute(f"UPDATE {table} SET item_key=? WHERE item_key=?", (new_key, old_key))
        self.conn.commit()

    def delete_history(self, item_key: str) -> None:
        for table in ITEM_TABLES:
            self.conn.execute(f"DELETE FROM {table} WHERE item_key=?", (item_key,))
        self.conn.commit()

    # --- watched items (web-managed) ----------------------------------------

    def watch_items(self) -> list[tuple[str, dict]]:
        rows = self.conn.execute("SELECT item_key, settings FROM watch_items ORDER BY position, created").fetchall()
        return [(r["item_key"], json.loads(r["settings"])) for r in rows]

    def put_watch_item(self, key: str, settings: dict, ts: datetime, old_key: str | None = None) -> None:
        now = _iso(ts)
        if old_key and old_key != key:
            self.conn.execute("UPDATE watch_items SET item_key=? WHERE item_key=?", (key, old_key))
        pos = self.conn.execute("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM watch_items").fetchone()["p"]
        self.conn.execute(
            "INSERT INTO watch_items (item_key, position, settings, created, updated) VALUES (?,?,?,?,?)"
            " ON CONFLICT(item_key) DO UPDATE SET settings=excluded.settings, updated=excluded.updated",
            (key, pos, json.dumps(settings), now, now),
        )
        self.conn.commit()

    def delete_watch_item(self, key: str) -> None:
        self.conn.execute("DELETE FROM watch_items WHERE item_key=?", (key,))
        self.conn.commit()

    # --- model discovery ------------------------------------------------------

    def discovery_get(self, watch_key: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM model_discovery WHERE watch_key=?", (watch_key,)).fetchone()
        if not r:
            return None
        return {"ok_ts": datetime.fromisoformat(r["ok_ts"]) if r["ok_ts"] else None,
                "tried_ts": datetime.fromisoformat(r["tried_ts"]),
                "data": json.loads(r["data"]) if r["data"] else None,
                "known": json.loads(r["known"] or "[]"), "new_models": json.loads(r["new_models"] or "[]"),
                "error": r["error"]}

    def discovery_put(self, watch_key: str, ts: datetime, data: dict, known: list, new_models: list) -> None:
        self.conn.execute(
            "INSERT INTO model_discovery (watch_key, ok_ts, tried_ts, data, known, new_models, error)"
            " VALUES (?,?,?,?,?,?,NULL) ON CONFLICT(watch_key) DO UPDATE SET ok_ts=excluded.ok_ts,"
            " tried_ts=excluded.tried_ts, data=excluded.data, known=excluded.known,"
            " new_models=excluded.new_models, error=NULL",
            (watch_key, _iso(ts), _iso(ts), json.dumps(data), json.dumps(known), json.dumps(new_models)))
        self.conn.commit()

    def discovery_failed(self, watch_key: str, ts: datetime, error: str) -> None:
        """Keep the last good breakdown; remember the failure and when it happened."""
        self.conn.execute(
            "INSERT INTO model_discovery (watch_key, tried_ts, error) VALUES (?,?,?)"
            " ON CONFLICT(watch_key) DO UPDATE SET tried_ts=excluded.tried_ts, error=excluded.error",
            (watch_key, _iso(ts), error[:500]))
        self.conn.commit()

    # --- reads --------------------------------------------------------------

    def gone_totals(self, item_key: str, since: datetime) -> list[float]:
        rows = self.conn.execute(
            "SELECT last_total FROM listings WHERE item_key=? AND gone_at >= ? AND gone_reason IS NULL",
            (item_key, _iso(since)),
        ).fetchall()
        return [r["last_total"] for r in rows if r["last_total"] is not None]

    def runs(self, item_key: str, since: datetime | None = None) -> list[sqlite3.Row]:
        q = "SELECT * FROM runs WHERE item_key=?"
        args: list = [item_key]
        if since:
            q += " AND ts >= ?"
            args.append(_iso(since))
        return self.conn.execute(q + " ORDER BY ts", args).fetchall()

    def last_search_sig(self, item_key: str) -> str | None:
        row = self.conn.execute(
            "SELECT search_sig FROM runs WHERE item_key=? AND search_sig IS NOT NULL ORDER BY id DESC LIMIT 1",
            (item_key,),
        ).fetchone()
        return row["search_sig"] if row else None

    def cheapest_active(self, item_key: str, limit: int = 3) -> list[sqlite3.Row]:
        last = self.conn.execute(
            "SELECT MAX(last_seen) AS ts FROM listings WHERE item_key=?", (item_key,)
        ).fetchone()["ts"]
        if not last:
            return []
        return self.conn.execute(
            "SELECT * FROM listings WHERE item_key=? AND gone_at IS NULL AND last_seen=?"
            " AND COALESCE(status,'clean')='clean' ORDER BY last_total LIMIT ?",
            (item_key, last, limit),
        ).fetchall()

    def item_keys_with_history(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT item_key FROM runs UNION SELECT item_key FROM item_meta"
        ).fetchall()
        return sorted(r["item_key"] for r in rows)

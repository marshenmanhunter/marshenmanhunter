"""The pricewatch web page: a small JSON API plus one static page, on Python's built-in server.

Runs inside `serve` on its own thread. Every request opens its own database connection.
No outside requests: the page, its charts and its styles all come from this server.

Safety:
- optional password (Settings), checked with a signed cookie
- every change needs the X-Pricewatch header, which a page on another site cannot send
  without the browser asking this server first (and it never says yes), so other sites
  cannot make changes through your browser
- keys are never sent to the browser, only masked
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import math
import mimetypes
import os
import re
import secrets
import threading
import time
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlparse

from . import __version__, budget, configedit, models, notify, variations, verify, views
from .config import MARKETPLACE_CURRENCY, AppConfig, ConfigError, build_item, credential_problems, load_config, mask
from .ebay import EbayAuthError, EbayClient, EbayError
from .listing import ListingFilter, normalize, reason_key
from .stats import daily_medians, pct_change, summarize
from .service import DAILY_CALL_LIMIT

BUDGET_WARN = 4000  # warn before saving when all watches together would pass this many calls a day
TEST_PAGES = 3  # a test search fetches a sample; scans fetch every page
BIG_WATCH = DAILY_CALL_LIMIT // 5  # Test search warns when one watch would use a fifth of the day's calls
from .store import Store

STATIC = Path(__file__).resolve().parent / "web"
SESSION_DAYS = 30
# Set PRICEWATCH_HTTPS=1 when people reach the page over https (a reverse proxy). The login cookie then
# never travels over plain http, so plain http logins stop working.
COOKIE_SECURE = "; Secure" if os.environ.get("PRICEWATCH_HTTPS", "").lower() in ("1", "true", "yes") else ""
LOGIN_FREE_TRIES = 5  # wrong passwords from one address before it has to wait
LOGIN_WAIT_MAX = 900  # seconds; the wait starts at 30 and doubles
EBAY_SITES = {
    "EBAY_US": "www.ebay.com", "EBAY_GB": "www.ebay.co.uk", "EBAY_DE": "www.ebay.de", "EBAY_CA": "www.ebay.ca",
    "EBAY_AU": "www.ebay.com.au", "EBAY_FR": "www.ebay.fr", "EBAY_IT": "www.ebay.it", "EBAY_ES": "www.ebay.es",
    "EBAY_IE": "www.ebay.ie", "EBAY_NL": "www.ebay.nl",
}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _row(r) -> dict:
    d = dict(r)
    for k in ("warnings", "excluded_reasons", "flags"):
        if k in d and isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class LoginGuard:
    """Slows password guessing. Counts per address, so a guesser never locks anyone else out."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fails: dict[str, tuple[int, float]] = {}  # address -> (wrong tries, blocked until)

    def check(self, addr: str, verify) -> bool:
        """Run verify() unless this address has to wait. One check at a time, so parallel requests
        cannot slip past the count or tie up the CPU."""
        with self.lock:
            now = time.monotonic()
            count, until = self.fails.get(addr, (0, 0.0))
            if now < until:
                raise ApiError(429, f"too many wrong passwords. Try again in {math.ceil(until - now)} seconds")
            if verify():
                self.fails.pop(addr, None)
                return True
            count += 1
            over = count - LOGIN_FREE_TRIES
            wait = min(LOGIN_WAIT_MAX, 30 * 2 ** min(over, 10)) if over >= 0 else 0
            if len(self.fails) >= 1000 and addr not in self.fails:
                self.fails.pop(next(iter(self.fails)))
            self.fails[addr] = (count, now + wait)
            return False


class App:
    def __init__(self, svc):
        self.svc = svc
        self.logins = LoginGuard()
        self.data_dir: Path = svc.data_dir
        self.config_path: Path = svc.config_path
        secret_file = self.data_dir / ".web_secret"
        if not secret_file.exists():
            secret_file.write_text(secrets.token_hex(32))
            try:
                secret_file.chmod(0o600)
            except OSError:
                pass
        self.secret = secret_file.read_text().strip().encode()

    # --- helpers ---------------------------------------------------------------

    def cfg(self, required: bool = True) -> AppConfig | None:
        try:
            return load_config(self.config_path)
        except ConfigError as exc:
            if required:
                raise ApiError(409, f"config.yaml has a problem: {exc}") from None
            return None

    def store(self, cfg: AppConfig | None) -> Store:
        return Store(cfg.database if cfg else str(self.data_dir / "pricewatch.db"))

    def defaults(self, cfg: AppConfig | None) -> dict:
        return cfg.defaults if cfg else {}

    # --- auth ------------------------------------------------------------------

    def password_set(self, cfg: AppConfig | None) -> bool:
        return bool(cfg and (cfg.web_password or cfg.web_password_hash))

    def make_cookie(self) -> str:
        exp = str(int(time.time()) + SESSION_DAYS * 86400)
        sig = hmac.new(self.secret, exp.encode(), hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def cookie_ok(self, value: str | None) -> bool:
        if not value or "." not in value:
            return False
        exp, sig = value.split(".", 1)
        good = hmac.new(self.secret, exp.encode(), hashlib.sha256).hexdigest()
        # Bytes, because compare_digest raises on a str with non-ASCII characters.
        return hmac.compare_digest(sig.encode(), good.encode()) and exp.isdigit() and int(exp) > time.time()

    # --- read endpoints ----------------------------------------------------------

    def state(self) -> dict:
        svc = self.svc
        cfg = self.cfg(required=False)
        out: dict[str, Any] = {
            "version": __version__,
            "now": time.time(),
            "phase": svc.phase,
            "current_item": svc.current_item,
            "problem": svc.problem,
            "problem_kind": svc.problem_kind,
            "setup_ok": svc.setup_ok,
            "next_full_at": svc.next_full_at,
            "last_full_end": svc.last_full_end,
            "interval": svc.interval_minutes(),
            "call_limit": DAILY_CALL_LIMIT,
            "update": svc.updater.status() if svc.updater else None,
            "items": [],
            "archived": 0,
            "config_error": None,
            "currency": cfg.currency if cfg else "USD",
            "marketplace": cfg.marketplace if cfg else "EBAY_US",
            "has_keys": bool(cfg and cfg.client_id and cfg.client_secret),
            "password_set": self.password_set(cfg),
        }
        if cfg is None:
            try:
                load_config(self.config_path)
            except ConfigError as exc:
                out["config_error"] = str(exc)
        store = self.store(cfg)
        try:
            today = _today_utc()
            row = store.conn.execute(
                "SELECT COALESCE(SUM(api_calls),0) AS n FROM runs WHERE ts >= ?", (today,)
            ).fetchone()
            out["calls_today"] = int(row["n"]) + svc.extra_calls.get(today, 0)
            plan = svc.budget_plan(cfg, store) if cfg else budget.plan([])
            out["budget"] = {"cap": plan.cap, "needed": plan.needed, "planned": plan.planned, "limit": plan.limit,
                             "limited": [{"key": e.key, "name": e.name, "pages": e.need_pages} for e in plan.limited]}
            since = datetime.now(timezone.utc) - timedelta(days=30)
            for item in (cfg.items if cfg else []):
                last = store.conn.execute(
                    "SELECT * FROM runs WHERE item_key=? ORDER BY id DESC LIMIT 1", (item.key,)
                ).fetchone()
                last_ok = store.conn.execute(
                    "SELECT * FROM runs WHERE item_key=? AND error IS NULL ORDER BY id DESC LIMIT 1", (item.key,)
                ).fetchone()
                runs = store.runs(item.key, since=since)
                series = daily_medians([(r["ts"], r["median"]) for r in runs])
                sold_series = daily_medians([(r["ts"], r["sold_median"]) for r in runs
                                             if "sold_median" in r.keys() and r["sold_n"] and r["sold_n"] >= item.sold_min_sample])
                cheap = store.cheapest_active(item.key, limit=1)
                alerts = store.conn.execute(
                    "SELECT COUNT(*) AS n FROM alert_log WHERE item_key=? AND ts >= ?", (item.key, since.isoformat())
                ).fetchone()["n"]
                out["items"].append({
                    "key": item.key,
                    "name": item.name,
                    "query": item.query,
                    "enabled": item.enabled,
                    "every": item.scan_every_minutes,
                    "next_scan_at": svc.next_due(item) if item.enabled else None,
                    "baseline": item.baseline,
                    "sold_min_sample": item.sold_min_sample,
                    "last": _row(last_ok) if last_ok else None,
                    "last_error": last["error"] if last and last["error"] else None,
                    "last_error_ts": last["ts"] if last and last["error"] else None,
                    "spark": [[d.isoformat(), v] for d, v in series],
                    "sold_spark": [[d.isoformat(), v] for d, v in sold_series],
                    "change_7d": pct_change(series, 7),
                    "change_1d": pct_change(series, 1),
                    "cheapest": _row(cheap[0]) if cheap else None,
                    "alerts_30d": alerts,
                    "outlier_count": last_ok["outliers"] if last_ok and "outliers" in last_ok.keys() else None,
                    "models": self._model_rows(store, item, since) if models.tracking(item) else None,
                })
            out["calls_est_day"] = plan.planned
            current = {i.key for i in (cfg.items if cfg else [])}
            out["archived"] = len(self._archived_keys(store, current))
        finally:
            store.close()
        return out

    @staticmethod
    def _archived_keys(store, current: set[str]) -> list[str]:
        """Items with history you no longer watch. A tracked model's history ("watch--model") belongs to
        its watch and is listed, restored and deleted with it."""
        keys = store.item_keys_with_history()
        parents = current | set(keys)
        return [k for k in keys if k not in current and not ("--" in k and k.split("--", 1)[0] in parents)]

    def _watch_calls_per_day(self, store, item) -> float:
        """API calls a day for a saved watch with every page fetched, from its recent scans (each
        model's, for a watch with tracked models)."""
        per_day = 86400 / self.svc.item_interval(item)
        subs = models.sub_items(item) if models.tracking(item) else [item]
        total = 0.0
        for sub in subs:  # every page of every search, as the budget planner counts it
            e = budget.entry(store, sub.key, sub.name, per_day)
            total += e.other_per_day + e.need_pages * e.scans_per_day
        if models.tracking(item):
            total += 1  # the daily breakdown
        return total

    def _model_rows(self, store, item, since) -> list[dict]:
        """Per tracked model: daily median line, median, lowest price, listings and deals now."""
        out = []
        for sub, m in zip(models.sub_items(item), item.models):
            runs = store.runs(sub.key, since=since)
            last = store.conn.execute(
                "SELECT * FROM runs WHERE item_key=? AND error IS NULL ORDER BY id DESC LIMIT 1", (sub.key,)).fetchone()
            err = store.conn.execute("SELECT error, ts FROM runs WHERE item_key=? ORDER BY id DESC LIMIT 1", (sub.key,)).fetchone()
            deals = store.conn.execute("SELECT COUNT(*) AS n FROM candidates WHERE run_id=? AND kind='deal'",
                                       (last["id"],)).fetchone()["n"] if last else 0
            series = daily_medians([(r["ts"], r["median"]) for r in runs if not r["error"]])
            out.append({
                "key": sub.key, "name": m["name"], "values": m.get("values") or [], "words": m.get("words"),
                "median": last["median"] if last else None, "lowest": last["min"] if last else None,
                "listings": last["sample_size"] if last else 0, "deals": deals,
                "learning": bool(last["learning"]) if last and last["learning"] is not None else False,
                "last_ts": last["ts"] if last else None,
                "error": err["error"] if err and err["error"] else None,
                # what the last scan of this model warned about (only part fetched, too few listings)
                "warnings": [w for w in (_row(last).get("warnings") or []) if not w.startswith("learning")] if last else [],
                "series": [[d.isoformat(), v] for d, v in series],
            })
        return out

    @staticmethod
    def _search_keys(item) -> list[str]:
        return [s.key for s in models.sub_items(item)] if models.tracking(item) else [item.key]

    def _views(self, store, item, since) -> list[dict]:
        if item is None or not item.views:
            return []
        keys = self._search_keys(item)
        today = datetime.now(timezone.utc).date()
        return [views.compute(store, keys, v, since.date() if since else None, today) for v in item.views]

    def cheapest(self, key: str, model: str | None, view: str | None, group: str | None, limit: int = 25) -> dict:
        """The cheapest listings now, all or one model's or one view group's."""
        cfg = self.cfg()
        item = next((i for i in cfg.items if i.key == key), None)
        if item is None:
            raise ApiError(404, "no such item")
        keys = self._search_keys(item)
        names = {s.key: s.model_name for s in models.sub_items(item)} if models.tracking(item) else {}
        if model:
            if model not in keys:
                raise ApiError(404, "no such model")
            keys = [model]
        v = views.find(item, view)
        if view and v is None:
            raise ApiError(404, "no such view")
        store = self.store(cfg)
        try:
            out = []
            for r in views.current(store, keys):
                g = views.classify(r["title"], v) if v else None
                if v and group and (g or views.OTHER) != group:
                    continue
                row = _row(r)
                row["model"] = names.get(r["item_key"])
                row["group"] = g
                out.append(row)
                if len(out) >= limit:
                    break
        finally:
            store.close()
        return {"listings": out}

    def item_detail(self, key: str, days: int | None) -> dict:
        cfg = self.cfg()
        item = next((i for i in cfg.items if i.key == key), None)
        store = self.store(cfg)
        try:
            settings = dict(store.watch_items()).get(key)
            meta = store.conn.execute("SELECT * FROM item_meta WHERE item_key=?", (key,)).fetchone()
            if item is None and meta is None and not store.runs(key):
                raise ApiError(404, "no such item")
            name = item.name if item else (meta["name"] if meta else key)
            since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
            watched = item is not None
            if item is None and meta is not None:  # an archived watch with tracked models keeps its model view
                try:
                    old = build_item(configedit.item_defaults(cfg.defaults), {
                        k: v for k, v in json.loads(meta["settings"]).items()
                        if k in configedit.ITEM_FIELDS - configedit.INTERNAL_FIELDS})
                    item = old if models.tracking(old) else None
                except (TypeError, ValueError):
                    item = None
            if item is not None and models.tracking(item):
                rows = self._model_rows(store, item, since)
                out = self._model_watch_detail(store, cfg, item, settings, meta, rows,
                                               models.discovery_state(store, item), since)
                out["views"] = self._views(store, item, since) if watched else []
                if not watched:
                    out.update(watched=False, enabled=False, next_scan_at=None, new_models=[])
                return out
            item = item if watched else None
            runs = [_row(r) for r in store.runs(key, since=since)]
            last_ok = store.conn.execute(
                "SELECT * FROM runs WHERE item_key=? AND error IS NULL ORDER BY id DESC LIMIT 1", (key,)
            ).fetchone()
            latest_ts = last_ok["ts"] if last_ok else None
            outliers = []
            if last_ok:
                outliers = [_row(r) for r in store.conn.execute(
                    "SELECT c.*, l.title, l.url, l.image_url, l.condition, l.price, l.shipping, l.seller_score,"
                    " l.seller_pct, l.first_seen, l.first_total FROM candidates c"
                    " LEFT JOIN listings l ON l.item_key=c.item_key AND l.item_id=c.item_id"
                    " WHERE c.run_id=? ORDER BY c.pct_below DESC", (last_ok["id"],))]
            cheapest = [_row(r) for r in store.conn.execute(
                "SELECT * FROM listings WHERE item_key=? AND gone_at IS NULL AND COALESCE(status,'clean')='clean'"
                " AND last_seen=? ORDER BY last_total LIMIT 25", (key, latest_ts))] if latest_ts else []
            sold = [_row(r) for r in store.conn.execute(
                "SELECT * FROM listings WHERE item_key=? AND gone_at IS NOT NULL AND gone_reason IS NULL"
                " ORDER BY gone_at DESC LIMIT 40", (key,))]
            excluded = [_row(r) for r in store.conn.execute(
                "SELECT * FROM listings WHERE item_key=? AND status='excluded' AND last_seen=?"
                " ORDER BY last_total LIMIT 150", (key, latest_ts))] if latest_ts else []
            drops = [_row(r) for r in store.conn.execute(
                "SELECT * FROM listings WHERE item_key=? AND gone_at IS NULL AND COALESCE(status,'clean')='clean'"
                " AND last_seen=? AND first_total > last_total ORDER BY (first_total - last_total) / first_total DESC"
                " LIMIT 15", (key, latest_ts))] if latest_ts else []
            events = [_row(r) for r in store.conn.execute(
                "SELECT * FROM events WHERE item_key=? ORDER BY ts DESC LIMIT 100", (key,))]
            alerts = [_row(r) for r in store.conn.execute(
                "SELECT * FROM alert_log WHERE item_key=? ORDER BY ts DESC LIMIT 100", (key,))]
            total_runs = store.conn.execute("SELECT COUNT(*) AS n, MIN(ts) AS first FROM runs WHERE item_key=?",
                                            (key,)).fetchone()
            view_rows = self._views(store, item, since)
        finally:
            store.close()
        site = EBAY_SITES.get(cfg.marketplace, "www.ebay.com")
        src = settings or (json.loads(meta["settings"]) if meta else {"name": name, "query": key})
        try:
            form = configedit.form_values(cfg.defaults, src)
        except (TypeError, ValueError):
            form = None
        return {
            "key": key,
            "name": name,
            "watched": item is not None,
            "enabled": item.enabled if item else False,
            "every": item.scan_every_minutes if item else None,
            "default_every": self.svc.interval_minutes(),
            "next_scan_at": self.svc.next_due(item) if item and item.enabled else None,
            "settings": src,
            "form": form,
            "sold_window_days": item.sold_window_days if item else 14,
            "sold_min_sample": item.sold_min_sample if item else 8,
            "baseline": item.baseline if item else "auto",
            "ebay_url": f"https://{site}/sch/i.html?_nkw={quote_plus(src.get('query', ''))}",
            "runs": runs,
            "run_count": total_runs["n"],
            "first_scan": total_runs["first"],
            "outliers": outliers,
            "cheapest": cheapest,
            "sold": sold,
            "excluded": excluded,
            "drops": drops,
            "events": events,
            "alerts": alerts,
            "currency": cfg.currency,
            "views": view_rows,
        }

    def _model_watch_detail(self, store, cfg, item, settings, meta, model_rows, discovery, since) -> dict:
        """A watch with tracked models: the usual page, with each tab's rows taken from every model
        (each row says which model), plus one line and one table row per model."""
        keys = [m["key"] for m in model_rows]
        names = {m["key"]: m["name"] for m in model_rows}
        q = ",".join("?" * len(keys))
        lasts = {}
        for k in keys:
            r = store.conn.execute("SELECT * FROM runs WHERE item_key=? AND error IS NULL ORDER BY id DESC LIMIT 1", (k,)).fetchone()
            if r:
                lasts[k] = r

        def tagged(rows):
            out = [_row(r) for r in rows]
            for r in out:
                r["model"] = names.get(r.get("item_key"))
            return out

        outliers, cheapest, excluded, drops = [], [], [], []
        for k, last in lasts.items():
            outliers += tagged(store.conn.execute(
                "SELECT c.*, l.title, l.url, l.image_url, l.condition, l.price, l.shipping, l.seller_score,"
                " l.seller_pct, l.first_seen, l.first_total FROM candidates c"
                " LEFT JOIN listings l ON l.item_key=c.item_key AND l.item_id=c.item_id"
                " WHERE c.run_id=? ORDER BY c.pct_below DESC", (last["id"],)))
            cheapest += tagged(store.conn.execute(
                "SELECT * FROM listings WHERE item_key=? AND gone_at IS NULL AND COALESCE(status,'clean')='clean'"
                " AND last_seen=? ORDER BY last_total LIMIT 25", (k, last["ts"])))
            excluded += tagged(store.conn.execute(
                "SELECT * FROM listings WHERE item_key=? AND status='excluded' AND last_seen=?"
                " ORDER BY last_total LIMIT 150", (k, last["ts"])))
            drops += tagged(store.conn.execute(
                "SELECT * FROM listings WHERE item_key=? AND gone_at IS NULL AND COALESCE(status,'clean')='clean'"
                " AND last_seen=? AND first_total > last_total ORDER BY (first_total - last_total) / first_total DESC"
                " LIMIT 15", (k, last["ts"])))
        sold = tagged(store.conn.execute(
            f"SELECT * FROM listings WHERE item_key IN ({q}) AND gone_at IS NOT NULL AND gone_reason IS NULL"
            " ORDER BY gone_at DESC LIMIT 40", keys)) if keys else []
        events = [_row(r) for r in store.conn.execute(
            f"SELECT * FROM events WHERE item_key IN (?{',?' * len(keys)}) ORDER BY ts DESC LIMIT 100", [item.key] + keys)]
        alerts = tagged(store.conn.execute(
            f"SELECT * FROM alert_log WHERE item_key IN ({q}) ORDER BY ts DESC LIMIT 100", keys)) if keys else []
        runs = []
        for k in keys:
            for r in store.runs(k, since=since):
                row = _row(r)
                row["model"] = names[k]
                runs.append(row)
        runs.sort(key=lambda r: r["ts"])
        total_runs = store.conn.execute(
            f"SELECT COUNT(DISTINCT ts) AS n, MIN(ts) AS first FROM runs WHERE item_key IN ({q})", keys).fetchone()
        site = EBAY_SITES.get(cfg.marketplace, "www.ebay.com")
        src = settings or (json.loads(meta["settings"]) if meta else {"name": item.name, "query": item.query})
        try:
            form = configedit.form_values(cfg.defaults, src)
        except (TypeError, ValueError):
            form = None
        outliers.sort(key=lambda r: -(r.get("pct_below") or 0))
        cheapest.sort(key=lambda r: r.get("last_total") or 0)
        if models.by_title(item):
            discovery = None  # a breakdown left from item-detail models says nothing about title words
        cl = (discovery or {}).get("checklist") or {}
        return {
            "key": item.key, "name": item.name, "watched": True, "enabled": item.enabled,
            "every": item.scan_every_minutes, "default_every": self.svc.interval_minutes(),
            "next_scan_at": self.svc.next_due(item) if item.enabled else None,
            "settings": src, "form": form,
            "sold_window_days": item.sold_window_days, "sold_min_sample": item.sold_min_sample,
            "baseline": item.baseline,
            "ebay_url": f"https://{site}/sch/i.html?_nkw={quote_plus(src.get('query', ''))}",
            "runs": runs, "run_count": total_runs["n"], "first_scan": total_runs["first"],
            "outliers": outliers, "cheapest": cheapest[:25], "sold": sold, "excluded": excluded,
            "drops": sorted(drops, key=lambda r: (r["last_total"] - r["first_total"]) / r["first_total"])[:15],
            "events": events, "alerts": alerts, "currency": cfg.currency,
            "models": model_rows, "model_aspect": item.model_aspect, "model_by": item.model_by,
            "models_left_out": cl.get("left_out"),
            "new_models": (discovery or {}).get("new_models") or [],
            "discovery_error": (discovery or {}).get("error"),
            "discovery_ts": (discovery or {}).get("ok_ts"),
        }

    def listing_detail(self, key: str, item_id: str) -> dict:
        cfg = self.cfg()
        store = self.store(cfg)
        try:
            row = store.conn.execute("SELECT * FROM listings WHERE item_key=? AND item_id=?", (key, item_id)).fetchone()
            if not row:
                raise ApiError(404, "no such listing")
            hist = [_row(r) for r in store.conn.execute(
                "SELECT ts, total FROM price_history WHERE item_key=? AND item_id=? ORDER BY ts", (key, item_id))]
        finally:
            store.close()
        return {"listing": _row(row), "history": hist}

    def alerts(self) -> dict:
        cfg = self.cfg(required=False)
        store = self.store(cfg)
        try:
            names = {k: s.get("name", k) for k, s in store.watch_items()}
            names.update({r["item_key"]: r["name"] for r in store.conn.execute("SELECT item_key, name FROM item_meta")
                          if r["item_key"] not in names})
            rows = [_row(r) for r in store.conn.execute("SELECT * FROM alert_log ORDER BY ts DESC LIMIT 300")]
        finally:
            store.close()
        for r in rows:
            r["item_name"] = names.get(r["item_key"], r["item_key"])
        return {"alerts": rows, "currency": cfg.currency if cfg else "USD"}

    def archived(self) -> dict:
        cfg = self.cfg(required=False)
        store = self.store(cfg)
        out = []
        try:
            current = {i.key for i in (cfg.items if cfg else [])}
            for key in self._archived_keys(store, current):
                meta = store.conn.execute("SELECT * FROM item_meta WHERE item_key=?", (key,)).fetchone()
                stats = store.conn.execute(
                    "SELECT COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last FROM runs WHERE item_key=?", (key,)
                ).fetchone()
                last = store.conn.execute(
                    "SELECT median FROM runs WHERE item_key=? AND median IS NOT NULL ORDER BY id DESC LIMIT 1", (key,)
                ).fetchone()
                out.append({
                    "key": key,
                    "name": meta["name"] if meta else key,
                    "query": json.loads(meta["settings"]).get("query") if meta else None,
                    "restorable": meta is not None and "--" not in key,  # a model's history restores with its watch
                    "runs": stats["n"], "first": stats["first"], "last": stats["last"],
                    "last_median": last["median"] if last else None,
                })
        finally:
            store.close()
        return {"archived": out, "items": [{"key": i.key, "name": i.name} for i in (cfg.items if cfg else [])]}

    def settings(self) -> dict:
        cfg = self.cfg(required=False)
        raw_every = self.svc.every
        if cfg is None:
            return {"config_error": self.state()["config_error"], "marketplaces": list(MARKETPLACE_CURRENCY)}
        return {
            "marketplace": cfg.marketplace,
            "marketplaces": list(MARKETPLACE_CURRENCY),
            "client_id": mask(cfg.client_id),
            "client_id_source": cfg.client_id_source,
            "client_secret": mask(cfg.client_secret),
            "client_secret_source": cfg.client_secret_source,
            "key_problems": credential_problems(cfg),
            "keys_from_env": "environment" in cfg.client_id_source or "environment" in cfg.client_secret_source,
            "ship_to_country": cfg.ship_to_country or "",
            "ship_to_zip": cfg.ship_to_zip or "",
            "ntfy_topic": cfg.ntfy_topic or "",
            "ntfy_server": cfg.ntfy_server,
            "ntfy_app_link": self.ntfy_links(cfg)[0],
            "ntfy_web_link": self.ntfy_links(cfg)[1],
            "ntfy_from_env": bool(os.environ.get("PRICEWATCH_NTFY_TOPIC")),
            "notify_problems": cfg.notify_problems,
            "notify_suspicious": bool(cfg.defaults.get("notify_suspicious", False)),
            "auto_update": cfg.auto_update,
            "discord": mask(cfg.discord_webhook) if cfg.discord_webhook else "",
            "scan_every_minutes": cfg.scan_every_minutes,
            "default_every": raw_every,
            "password_set": self.password_set(cfg),
            "password_from_env": bool(cfg.web_password and not cfg.web_password_hash),
            "defaults": configedit.effective_defaults(cfg.defaults),
            "config_path": str(self.config_path),
            "database": cfg.database,
            "items_source": cfg.items_source,
        }

    def log_tail(self, lines: int) -> dict:
        path = self.data_dir / "pricewatch.log"
        try:
            with open(path, "rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 400_000))
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            text = ""
        return {"lines": text.splitlines()[-lines:]}

    def export_csv(self, key: str) -> bytes:
        cfg = self.cfg()
        store = self.store(cfg)
        try:
            rows = store.runs(key)
        finally:
            store.close()
        buf = io.StringIO()
        w = csv.writer(buf)
        cols = ["ts", "total_available", "fetched", "kept", "excluded", "sample_size", "complete", "median", "p10",
                "p25", "p75", "p90", "min", "max", "sold_n", "sold_median", "sold_p25", "sold_p75", "gone_now",
                "outliers", "new_alerts", "api_calls", "error"]
        w.writerow(cols)
        for r in rows:
            w.writerow([r[c] if c in r.keys() else "" for c in cols])
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    # --- write endpoints -------------------------------------------------------------

    def save_item(self, key: str | None, body: dict) -> dict:
        cfg = self.cfg()
        store = self.store(cfg)
        try:
            before = dict(store.watch_items()).get(key) if key else None
            new_key, settings = configedit.save_item(store, cfg.defaults, key, body.get("values") or {})
        except KeyError:
            raise ApiError(404, "no such item") from None
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        finally:
            store.close()
        if settings.get("enabled", True) and settings != before:
            self.svc.request_scan([new_key])
        return {"key": new_key, "settings": settings}

    def set_enabled(self, key: str, enabled: bool) -> dict:
        cfg = self.cfg()
        store = self.store(cfg)
        try:
            configedit.set_enabled(store, key, enabled)
        except KeyError:
            raise ApiError(404, "no such item") from None
        finally:
            store.close()
        if enabled:
            self.svc.request_scan([key])
        return {"ok": True}

    def remove_item(self, key: str) -> dict:
        cfg = self.cfg()
        store = self.store(cfg)
        try:
            configedit.remove_item(store, key)
        except KeyError:
            raise ApiError(404, "no such item") from None
        finally:
            store.close()
        return {"ok": True}

    def restore(self, key: str) -> dict:
        cfg = self.cfg()
        store = self.store(cfg)
        try:
            meta = store.conn.execute("SELECT * FROM item_meta WHERE item_key=?", (key,)).fetchone()
            if not meta:
                raise ApiError(404, "no saved settings for this item. Add it again with the same name to reattach its history.")
            settings = json.loads(meta["settings"])
            try:
                new_key = configedit.restore_item(store, cfg.defaults, settings)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None
        finally:
            store.close()
        self.svc.request_scan([new_key])
        return {"key": new_key}

    def merge(self, key: str, into: str) -> dict:
        cfg = self.cfg()
        if into not in {i.key for i in cfg.items}:
            raise ApiError(400, "pick an item you watch")
        store = self.store(cfg)
        try:
            old_name = key
            meta = store.conn.execute("SELECT name FROM item_meta WHERE item_key=?", (key,)).fetchone()
            if meta:
                old_name = meta["name"]
            store.move_history(key, into)
            # keep the watched item's own settings snapshot
            item = next(i for i in cfg.items if i.key == into)
            now = datetime.now(timezone.utc).replace(microsecond=0)
            store.save_item_meta(into, item.name, asdict(item), now)
            store.add_event(into, "merge", f"history of '{old_name}' merged in", now)
        finally:
            store.close()
        return {"ok": True}

    def delete_history(self, key: str, body: dict) -> dict:
        cfg = self.cfg()
        if key in {i.key for i in cfg.items}:
            raise ApiError(400, "stop watching the item first")
        if body.get("confirm") != key:
            raise ApiError(400, "confirmation missing")
        store = self.store(cfg)
        try:
            store.delete_history(key)
            for k in store.item_keys_with_history():  # a tracked watch's models go with it
                if k.startswith(key + "--"):
                    store.delete_history(k)
        finally:
            store.close()
        return {"ok": True}

    def save_settings(self, body: dict) -> dict:
        allowed = {"client_id", "client_secret", "marketplace", "ship_to_zip", "ship_to_country", "ntfy_topic",
                   "ntfy_server", "notify_problems", "auto_update",
                   "discord_webhook", "scan_every_minutes", "web_password", "defaults"}
        if "ntfy_topic" in body and body["ntfy_topic"] and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(body["ntfy_topic"]).strip()):
            raise ApiError(400, "A topic uses only letters, numbers, - and _ (no spaces), up to 64 characters.")
        s = {k: v for k, v in body.items() if k in allowed}
        if s.get("marketplace") and str(s["marketplace"]).upper() not in MARKETPLACE_CURRENCY:
            raise ApiError(400, "unknown marketplace")
        if s.get("defaults"):
            try:
                cleaned = {}
                for k, v in s["defaults"].items():
                    if k in configedit.LIST_FIELDS:
                        cleaned[k] = [str(x).strip() for x in (v if isinstance(v, list) else str(v).split(",")) if str(x).strip()]
                        if k == "condition_ids":
                            cleaned[k] = [int(x) for x in cleaned[k]]
                    else:
                        cleaned[k] = configedit._coerce(k, v)
                build_item({k: v for k, v in cleaned.items()}, {"name": "x", "query": "x"})
                s["defaults"] = cleaned
            except (TypeError, ValueError) as exc:
                raise ApiError(400, str(exc)) from None
        if not self.config_path.exists():
            self.svc.ensure_config()
        try:
            configedit.save_settings(self.config_path, s)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        return {"ok": True}

    def check_keys(self) -> dict:
        cfg = self.cfg()
        probs = credential_problems(cfg)
        if not (cfg.client_id and cfg.client_secret):
            return {"ok": False, "message": "No keys yet. Paste your App ID and Cert ID above and save.", "problems": probs}
        try:
            EbayClient(cfg).token()
        except EbayAuthError:
            return {"ok": False, "message": "eBay rejected these keys (invalid_client).", "problems": probs,
                    "help": [
                        "Production keyset still disabled: on developer.ebay.com > Application Keys, complete the "
                        "Marketplace Account Deletion step (the exemption option fits this tool).",
                        "Wrong value: client_id is the App ID, client_secret is the Cert ID. The Dev ID goes nowhere.",
                        "Sandbox keys: copy from the Production column.",
                        "Brand-new keyset: wait a few minutes.",
                    ]}
        except (EbayError, OSError) as exc:
            return {"ok": False, "message": f"Could not reach eBay: {exc}", "problems": probs}
        return {"ok": True, "message": "eBay accepted your keys.", "problems": probs}

    @staticmethod
    def ntfy_links(cfg: AppConfig) -> tuple[str, str]:
        """(link that subscribes the Android app, web page of the topic). Empty without a topic."""
        if not cfg.ntfy_topic:
            return "", ""
        server = cfg.ntfy_server.rstrip("/")
        host = server.split("://", 1)[-1]
        insecure = "&secure=false" if server.startswith("http://") else ""
        return f"ntfy://{host}/{cfg.ntfy_topic}?display=pricewatch{insecure}", f"{server}/{cfg.ntfy_topic}"

    def ntfy_qr(self) -> bytes:
        import io

        import segno

        cfg = self.cfg()
        link = self.ntfy_links(cfg)[0]
        if not link:
            raise ApiError(404, "no topic yet")
        buf = io.BytesIO()
        segno.make(link, error="m").save(buf, kind="svg", scale=6, border=2, dark="#000000", light="#ffffff",
                                          xmldecl=False, svgns=True, title="Scan to subscribe in the ntfy app")
        return buf.getvalue()

    def update_check(self) -> dict:
        if not self.svc.updater:
            raise ApiError(400, "updates work only when pricewatch runs as the NAS app")
        return self.svc.updater.check()

    def update_install(self) -> dict:
        from .updater import UpdateError

        if not self.svc.updater:
            raise ApiError(400, "updates work only when pricewatch runs as the NAS app")
        try:
            self.svc.updater.install()
        except UpdateError as exc:
            raise ApiError(400, str(exc)) from None
        return {"ok": True, "message": "Updating. The page comes back in about a minute."}

    def test_notify(self) -> dict:
        cfg = self.cfg()
        if not (cfg.ntfy_topic or cfg.discord_webhook):
            raise ApiError(400, "Set an ntfy topic or a Discord webhook first, and save.")
        errors = notify.send_test(cfg)
        if errors:
            return {"ok": False, "message": "; ".join(errors)}
        return {"ok": True, "message": "Test alert sent. Check your phone."}

    def _calls_per_day(self, item, pages_needed: int, complete: bool, groups: int, batch: bool = True) -> int:
        scans = 86400 / self.svc.item_interval(item)
        search = (min(pages_needed, item.max_pages) + (0 if complete else 1)) * scans
        # each multi-option listing is looked up again after CACHE_HOURS, or sooner if its price moves
        options = groups * min(scans, 24 / variations.CACHE_HOURS) if item.check_variations else 0
        # the cheap end is checked in batches of 20, each result reused for STOCK_CACHE_HOURS;
        # new listings between checks add a call now and then
        checks = 0
        if item.check_stock or item.check_variations:
            if batch:
                per_round = math.ceil(verify.MAX_PER_SCAN / 20)
                checks = per_round * min(scans, 24 / verify.STOCK_CACHE_HOURS) + scans * 0.5
            else:  # one listing per call
                checks = verify.SINGLE_MAX_PER_SCAN * min(scans, 24 / verify.SINGLE_CACHE_HOURS) + scans * 2
        return round(search + options + checks)

    def _form_item(self, cfg, body: dict):
        try:
            settings = configedit.clean_values(cfg.defaults, body.get("values") or {})
            return build_item(configedit.item_defaults(cfg.defaults), settings)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, str(exc)) from None

    def models_discover(self, body: dict) -> dict:
        """The "Track models" button: eBay's breakdown of this search by item detail, for the checklist."""
        cfg = self.cfg()
        if not (cfg.client_id and cfg.client_secret):
            raise ApiError(400, "Add your eBay keys in Settings first.")
        item = self._form_item(cfg, body)
        client = EbayClient(cfg)
        try:
            d = models.discover(item, client, item.model_category_id if item.model_aspect else None)
        except EbayAuthError:
            raise ApiError(400, "eBay rejected your keys. Check them in Settings.") from None
        except (EbayError, OSError) as exc:
            raise ApiError(502, f"eBay breakdown failed: {exc}") from None
        finally:
            self.svc.add_calls(client.calls)
        aspect = body.get("aspect") or item.model_aspect
        if aspect and aspect not in {a["name"] for a in d["aspects"]}:
            aspect = None
        out = models.checklist(d, aspect)
        out["calls"] = client.calls
        return out

    def models_count(self, body: dict) -> dict:
        """Listings per title-word model: one 1-listing search each, with the watch's filters."""
        cfg = self.cfg()
        if not (cfg.client_id and cfg.client_secret):
            raise ApiError(400, "Add your eBay keys in Settings first.")
        item = self._form_item(cfg, body)
        client = EbayClient(cfg)
        try:
            rows = self._title_counts(item, client)
        except EbayAuthError:
            raise ApiError(400, "eBay rejected your keys. Check them in Settings.") from None
        except (EbayError, OSError) as exc:
            raise ApiError(502, f"eBay search failed: {exc}") from None
        finally:
            self.svc.add_calls(client.calls)
        return {"models": rows, "calls": client.calls}

    @staticmethod
    def _title_counts(item, client) -> list[dict]:
        return [{"name": m["name"], "words": m["words"], "listings": client.count(sub)}
                for sub, m in zip(models.sub_items(item), item.models)]

    def models_estimate(self, body: dict) -> dict:
        """Calls a day as you tick models, from the counts the breakdown already returned. No eBay call."""
        cfg = self.cfg()
        item = self._form_item(cfg, body)
        if not models.tracking(item):
            return {"models": [], "calls_per_day": 0, "calls_all_watches": None, "budget_warning": False}
        counts = body.get("counts") or {}
        cl = {"values": [{"value": str(k), "count": int(v or 0)} for k, v in counts.items()]}
        store = self.store(cfg)
        try:
            rows, per_day = self._model_estimate(store, item, cl, EbayClient(cfg).stock_batch)
            others = sum(self._watch_calls_per_day(store, i) for i in cfg.items if i.enabled and i.key != item.key)
        finally:
            store.close()
        return {"models": rows, "calls_per_day": per_day, "calls_all_watches": round(others + per_day),
                "budget_warning": others + per_day > BUDGET_WARN, "budget_limit": BUDGET_WARN,
                "call_limit": DAILY_CALL_LIMIT}

    def _model_estimate(self, store, item, checklist: dict, batch: bool) -> tuple[list[dict], int]:
        """Calls a day with these models ticked, from eBay's listing counts per value."""
        counts = {v["value"]: v["count"] for v in checklist.get("values") or []}
        title = models.by_title(item)  # counts by model name, from /api/models/count
        rows, total = [], 0.0 if models.by_title(item) else 1.0  # the daily breakdown, by item detail only
        for sub, m in zip(models.sub_items(item), item.models):
            n = counts.get(m["name"], 0) if title else sum(counts.get(v, 0) for v in m["values"])
            pages = max(1, math.ceil(n / 200))
            calls = self._calls_per_day(sub, pages, pages <= sub.max_pages, 0, batch)
            rows.append({"name": m["name"], "values": m.get("values") or [], "words": m.get("words"),
                         "listings": n, "calls_per_day": calls})
            total += calls
        return rows, round(total)

    def test_search(self, body: dict) -> dict:
        cfg = self.cfg()
        if not (cfg.client_id and cfg.client_secret):
            raise ApiError(400, "Add your eBay keys in Settings first.")
        item = self._form_item(cfg, body)
        client = EbayClient(cfg)
        try:  # a sample, plus eBay's counts of every matching listing by category and condition
            result = client.search(replace(item, max_pages=TEST_PAGES), refinements=True)
        except EbayAuthError:
            raise ApiError(400, "eBay rejected your keys. Check them in Settings.") from None
        except (EbayError, OSError) as exc:
            raise ApiError(502, f"eBay search failed: {exc}") from None
        finally:
            self.svc.add_calls(client.calls)
        main_ids = {raw.get("itemId") for raw in result.main}
        seen, raws = {}, {}
        for raw in result.main + result.extra:
            l = normalize(raw, include_shipping=item.include_shipping)
            if l and l.item_id not in seen:
                seen[l.item_id] = l
                raws[l.item_id] = raw
        flt = ListingFilter(item.require_words, item.all_excludes(), cfg.currency, item.min_price, item.max_price)
        groups = sum(1 for l in seen.values() if l.is_variation_group)
        store = self.store(cfg)
        before = client.calls
        now = datetime.now(timezone.utc)
        check = SimpleNamespace(kept=[], excluded=[], verified=set(), stock={}, priced_by_option=0,
                                option_lookups=0, unbuyable=0, warnings=[])
        try:  # same lookups (and cache) as a scan, capped so a preview stays cheap
            if item.check_variations and groups:
                variations.resolve(seen, raws, flt, client, store, now, item.include_shipping, max_lookups=15)
            for l in seen.values():
                r = flt.reject_reason(l)
                (check.excluded.append((l, r)) if r else check.kept.append(l))
            verify.run(check, client, store, item, flt, now)  # sold-out listings and hidden options
            verify.dedupe(check)
        finally:
            store.close()
            self.svc.add_calls(client.calls - before)
        kept, excluded = check.kept, check.excluded
        sample = [l for l in kept if l.item_id in main_ids]
        s = summarize([l.total for l in sample])
        reasons: dict[str, int] = {}
        for _, r in excluded:
            reasons[reason_key(r)] = reasons.get(reason_key(r), 0) + 1
        pages_needed = budget.pages_for(result.total)

        def li(l, reason=None):
            d = {"title": l.title, "total": l.total, "url": l.url, "image_url": l.image_url, "condition": l.condition,
                 "option": l.variant_label}
            if reason:
                d["reason"] = reason
            return d

        out_models: dict[str, Any] = {}
        if models.tracking(item) and models.by_title(item):  # listings per model and the cost, before saving
            store = self.store(cfg)
            before = client.calls
            try:
                counted = self._title_counts(item, client)
                rows, per_day = self._model_estimate(
                    store, item, {"values": [{"value": r["name"], "count": r["listings"]} for r in counted]}, client.stock_batch)
                others = sum(self._watch_calls_per_day(store, i) for i in cfg.items if i.enabled and i.key != item.key)
                out_models.update(models=rows, calls_per_day=per_day, calls_all_watches=round(others + per_day),
                                  budget_warning=others + per_day > BUDGET_WARN, budget_limit=BUDGET_WARN,
                                  call_limit=DAILY_CALL_LIMIT)
            except (EbayError, OSError) as exc:
                out_models["checklist_error"] = f"eBay search failed while counting models: {exc}"
            finally:
                store.close()
                self.svc.add_calls(client.calls - before)
        elif item.track_models and not models.by_title(item):  # the checklist and the cost with models ticked
            store = self.store(cfg)
            before = client.calls
            try:
                d = models.discover(item, client, item.model_category_id if item.model_aspect else None)
                cl = models.checklist(d, item.model_aspect if item.model_aspect in {a["name"] for a in d["aspects"]} else None)
                out_models["checklist"] = cl
                if models.tracking(item):
                    rows, per_day = self._model_estimate(store, item, cl, client.stock_batch)
                    others = sum(self._watch_calls_per_day(store, i) for i in cfg.items
                                 if i.enabled and i.key != item.key)
                    out_models.update(models=rows, calls_per_day=per_day, calls_all_watches=round(others + per_day),
                                      budget_warning=others + per_day > BUDGET_WARN, budget_limit=BUDGET_WARN,
                                      call_limit=DAILY_CALL_LIMIT)
            except (EbayError, OSError) as exc:
                out_models["checklist_error"] = f"eBay breakdown failed: {exc}"
            finally:
                store.close()
                self.svc.add_calls(client.calls - before)
        return {**{
            "total": result.total,
            "fetched": len(seen),
            "complete": result.complete,
            "kept": len(kept),
            "sample": len(sample),
            "excluded": len(excluded),
            "reasons": sorted(reasons.items(), key=lambda x: -x[1]),
            "summary": asdict(s) if s else None,
            "cheapest": [li(l) for l in sorted(kept, key=lambda l: l.total)[:12]],
            "excluded_examples": [li(l, r) for l, r in sorted(excluded, key=lambda x: x[0].total)[:15]],
            "calls": client.calls,
            "option_groups": sum(1 for l in kept if l.variant_id) + sum(
                1 for _, r in excluded if r.startswith(("no option matches", "multi-option", "every option"))),
            "priced_by_option": sum(1 for l in kept if l.variant_id),
            "unbuyable": check.unbuyable,
            "check_warnings": check.warnings,
            "pages_needed": pages_needed,
            "min_sample": item.min_sample,
            "currency": cfg.currency,
        }, **self._size_report(cfg, item, result, pages_needed, groups + check.priced_by_option, client.stock_batch,
                               s, [l.total for l in sample]), **out_models}

    def _size_report(self, cfg, item, result, pages_needed, groups, batch, s, prices) -> dict:
        """What every scan of this search costs with every page fetched, whether the daily budget
        would limit it, and where its listings come from, so you know what to filter out."""
        per_day = self._calls_per_day(item, pages_needed, result.total <= budget.MAX_PAGES * budget.PAGE_SIZE,
                                      groups, batch)
        scans = 86400 / self.svc.item_interval(item)
        store = self.store(cfg)
        try:
            others = [budget.entry(store, sub.key, sub.name, 86400 / self.svc.item_interval(i))
                      for i in cfg.items if i.enabled and i.key != item.key
                      for sub in (models.sub_items(i) if models.tracking(i) else [i])]
        finally:
            store.close()
        this = budget.Entry(item.key, item.name, scans, pages_needed, max(0.0, per_day - pages_needed * scans))
        plan = budget.plan(others + [this], DAILY_CALL_LIMIT)
        capped = plan.cap is not None and pages_needed > plan.cap
        too_big = result.total > budget.MAX_PAGES * budget.PAGE_SIZE
        too_many = too_big or capped or per_day > BIG_WATCH
        cats, conds, hints = filter_hints(item, result.refinement or {}, result.total, s, prices, cfg.currency)
        if too_many and not models.tracking(item):
            hints.append("Or tick Track models: each model then gets its own, smaller search.")
        return {
            "calls_per_day": per_day,
            "calls_all_watches": plan.needed,
            "call_limit": DAILY_CALL_LIMIT,
            "too_many": too_many,
            "too_big": too_big,
            "budget_cap": plan.cap if capped else None,
            "categories": cats, "conditions": conds, "hints": hints,
        }


def filter_hints(item, ref: dict, total: int, s, prices: list[float], currency: str) -> tuple[list, list, list]:
    """Where a search's listings come from, from eBay's counts of every matching listing, and
    plain hints on what to filter out. Returns (categories, conditions, hints)."""
    cats = sorted(({"id": str(c.get("categoryId")), "name": c.get("categoryName") or str(c.get("categoryId")),
                    "count": int(c.get("matchCount") or 0)} for c in ref.get("categoryDistributions") or []),
                  key=lambda c: -c["count"])
    conds = sorted(({"id": str(c.get("conditionId")), "name": c.get("condition") or str(c.get("conditionId")),
                     "count": int(c.get("matchCount") or 0)} for c in ref.get("conditionDistributions") or []),
                   key=lambda c: -c["count"])
    hints = []
    if len(cats) > 1 and not item.category_id:
        top = cats[0]
        rest = max(0, total - top["count"])
        if rest >= max(20, total * 0.05):
            biggest = ", ".join(f"{c['name']} ({c['count']:,})" for c in cats[1:4])
            hints.append(f"{rest:,} listings sit outside {top['name']}, mostly {biggest}. Set eBay category ID "
                         f"{top['id']} under Advanced to keep only {top['name']}.")
    if len(conds) > 1 and not item.condition_ids:
        listed = ", ".join(f"{c['name']} ({c['count']:,})" for c in conds[:5])
        hints.append(f"No condition is ticked, so every condition counts: {listed}. Tick only the ones you want. "
                     "New and used sell at different prices, so they work best as separate watches.")
    if s and prices:
        low, high = s.median * 0.4, s.median * 2.5
        n_low = sum(1 for p in prices if p < low)
        n_high = sum(1 for p in prices if p > high)
        if item.min_price is None and n_low >= max(3, len(prices) * 0.05):
            hints.append(f"{n_low} of the {len(prices)} listings in this test cost under {notify.money(low, currency)}, "
                         f"less than 40% of the median. That is usually parts, boxes or accessories. "
                         f"Set a lowest price near {notify.money(low, currency)}.")
        if item.max_price is None and n_high >= max(3, len(prices) * 0.05):
            hints.append(f"{n_high} of the {len(prices)} listings in this test cost over {notify.money(high, currency)}, "
                         f"2.5 times the median. That is usually bundles or whole systems. "
                         f"Set a highest price near {notify.money(high, currency)}.")
    return cats, conds, hints


ROUTES: list[tuple[str, re.Pattern, str]] = []


def route(method: str, pattern: str):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn.__name__))
        return fn
    return deco


class Handler(BaseHTTPRequestHandler):
    app: App
    server_version = "pricewatch"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep docker logs for scans, not page loads
        pass

    # --- plumbing ----------------------------------------------------------------

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' https: data:; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        if "Cache-Control" not in (extra or {}):
            self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data: Any, extra: dict | None = None) -> None:
        self._send(status, json.dumps(data, default=str).encode(), "application/json; charset=utf-8", extra)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ApiError(413, "request too large")
        raw = self.rfile.read(n) if n else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise ApiError(400, "bad JSON") from None
        if not isinstance(data, dict):
            raise ApiError(400, "bad JSON")
        return data

    def _cookie(self, name: str) -> str | None:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def _authed(self, cfg) -> bool:
        return not self.app.password_set(cfg) or self.app.cookie_ok(self._cookie("pw_session"))

    def _static(self, path: str) -> None:
        name = "index.html" if path in ("/", "/index.html") else path[len("/static/"):]
        f = (STATIC / name).resolve()
        if STATIC.resolve() not in f.parents or not f.is_file():
            self._json(404, {"error": "not found"})
            return
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        body = f.read_bytes()
        tag = '"' + hashlib.sha256(body).hexdigest()[:20] + '"'
        # no-cache: the browser keeps a copy but asks each time, so an update shows at once
        head = {"ETag": tag, "Cache-Control": "no-cache"}
        if self.headers.get("If-None-Match") == tag:
            self._send(304, b"", ctype, head)
        else:
            self._send(200, body, ctype, head)

    def _dispatch(self, method: str) -> None:
        url = urlparse(self.path)
        path = url.path
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if method in ("GET", "HEAD") and (path in ("/", "/index.html") or path.startswith("/static/")):
                self._static(path)
                return
            if not path.startswith("/api/"):
                self._json(404, {"error": "not found"})
                return
            if method not in ("GET", "HEAD") and self.headers.get("X-Pricewatch") != "1":
                raise ApiError(403, "missing X-Pricewatch header")
            cfg = self.app.cfg(required=False)
            if path == "/api/login" and method == "POST":
                body = self._body()
                ok = self.app.logins.check(self.client_address[0], lambda: configedit.check_password(
                    str(body.get("password") or ""),
                    cfg.web_password_hash if cfg else None,
                    cfg.web_password if cfg else None))
                if not ok:
                    time.sleep(1)
                    raise ApiError(401, "wrong password")
                self._json(200, {"ok": True}, {
                    "Set-Cookie": f"pw_session={self.app.make_cookie()}; Path=/; HttpOnly; SameSite=Strict{COOKIE_SECURE}; Max-Age={SESSION_DAYS * 86400}"})
                return
            if path == "/api/logout" and method == "POST":
                self._json(200, {"ok": True}, {"Set-Cookie": "pw_session=; Path=/; Max-Age=0"})
                return
            if not self._authed(cfg):
                raise ApiError(401, "login required")
            for m, rx, fn in ROUTES:
                if m == method or (m == "GET" and method == "HEAD"):
                    match = rx.match(path)
                    if match:
                        getattr(self, fn)(q, *match.groups())
                        return
            raise ApiError(404, "not found")
        except ApiError as exc:
            self._json(exc.status, {"error": exc.message})
        except Exception as exc:  # report, never crash the server thread
            print(f"web error on {method} {path}: {type(exc).__name__}: {exc}")
            self._json(500, {"error": "something went wrong. The log has the details"})

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    # --- routes --------------------------------------------------------------------

    @route("GET", r"/api/state")
    def r_state(self, q):
        self._json(200, self.app.state())

    @route("GET", r"/api/items/([a-z0-9-]+)")
    def r_item(self, q, key):
        days = q.get("days")
        self._json(200, self.app.item_detail(key, int(days) if days and days.isdigit() else None))

    @route("GET", r"/api/items/([a-z0-9-]+)/cheapest")
    def r_cheapest(self, q, key):
        self._json(200, self.app.cheapest(key, q.get("model"), q.get("view"), q.get("group")))

    @route("GET", r"/api/items/([a-z0-9-]+)/listings/([^/]+)")
    def r_listing(self, q, key, item_id):
        self._json(200, self.app.listing_detail(key, item_id))

    @route("GET", r"/api/items/([a-z0-9-]+)/export\.csv")
    def r_export(self, q, key):
        self._send(200, self.app.export_csv(key), "text/csv; charset=utf-8",
                   {"Content-Disposition": f'attachment; filename="pricewatch-{key}.csv"'})

    @route("GET", r"/api/alerts")
    def r_alerts(self, q):
        self._json(200, self.app.alerts())

    @route("GET", r"/api/archived")
    def r_archived(self, q):
        self._json(200, self.app.archived())

    @route("GET", r"/api/settings")
    def r_settings(self, q):
        self._json(200, self.app.settings())

    @route("GET", r"/api/log")
    def r_log(self, q):
        n = q.get("lines", "400")
        self._json(200, self.app.log_tail(min(5000, int(n) if n.isdigit() else 400)))

    @route("POST", r"/api/items")
    def r_create(self, q):
        self._json(200, self.app.save_item(None, self._body()))

    @route("PUT", r"/api/items/([a-z0-9-]+)")
    def r_update(self, q, key):
        self._json(200, self.app.save_item(key, self._body()))

    @route("POST", r"/api/items/([a-z0-9-]+)/enabled")
    def r_enabled(self, q, key):
        self._json(200, self.app.set_enabled(key, bool(self._body().get("enabled"))))

    @route("POST", r"/api/items/([a-z0-9-]+)/scan")
    def r_scan_item(self, q, key):
        self.app.svc.request_scan([key])
        self._json(200, {"ok": True})

    @route("DELETE", r"/api/items/([a-z0-9-]+)")
    def r_delete(self, q, key):
        self._json(200, self.app.remove_item(key))

    @route("POST", r"/api/scan")
    def r_scan(self, q):
        self.app.svc.request_scan(None)
        self._json(200, {"ok": True})

    @route("POST", r"/api/archived/([a-z0-9-]+)/restore")
    def r_restore(self, q, key):
        self._json(200, self.app.restore(key))

    @route("POST", r"/api/archived/([a-z0-9-]+)/merge")
    def r_merge(self, q, key):
        self._json(200, self.app.merge(key, str(self._body().get("into") or "")))

    @route("DELETE", r"/api/archived/([a-z0-9-]+)")
    def r_purge(self, q, key):
        self._json(200, self.app.delete_history(key, self._body()))

    @route("POST", r"/api/settings")
    def r_save_settings(self, q):
        self._json(200, self.app.save_settings(self._body()))

    @route("POST", r"/api/check-keys")
    def r_check(self, q):
        self._json(200, self.app.check_keys())

    @route("GET", r"/api/ntfy-qr\.svg")
    def r_ntfy_qr(self, q):
        self._send(200, self.app.ntfy_qr(), "image/svg+xml")

    @route("POST", r"/api/update/check")
    def r_update_check(self, q):
        self._json(200, self.app.update_check())

    @route("POST", r"/api/update/install")
    def r_update_install(self, q):
        self._json(200, self.app.update_install())

    @route("POST", r"/api/test-notify")
    def r_test_notify(self, q):
        self._json(200, self.app.test_notify())

    @route("POST", r"/api/models/discover")
    def r_models_discover(self, q):
        self._json(200, self.app.models_discover(self._body()))

    @route("POST", r"/api/models/count")
    def r_models_count(self, q):
        self._json(200, self.app.models_count(self._body()))

    @route("POST", r"/api/models/estimate")
    def r_models_estimate(self, q):
        self._json(200, self.app.models_estimate(self._body()))

    @route("POST", r"/api/test-search")
    def r_test_search(self, q):
        self._json(200, self.app.test_search(self._body()))


class QuietServer(ThreadingHTTPServer):
    """A browser closing a connection early (a closed tab, a phone going to sleep) is normal, not an
    error: skip the traceback for it. Real errors still print."""

    def handle_error(self, request, client_address):
        import sys

        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def make_server(svc, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": App(svc)})
    server = QuietServer((host, port), handler)
    server.daemon_threads = True
    return server


def start_web(svc, host: str, port: int) -> str:
    server = make_server(svc, host, port)
    threading.Thread(target=server.serve_forever, name="pricewatch-web", daemon=True).start()
    shown = "localhost" if host in ("0.0.0.0", "127.0.0.1", "::") else host
    return f"http://{shown}:{port}"

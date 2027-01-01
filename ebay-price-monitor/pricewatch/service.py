"""Long-running mode for a NAS or server (Docker, ZimaOS, Unraid, a Raspberry Pi).

Unlike `loop`, `serve` never exits on a setup problem. It:
- creates config.yaml from the example on first start, then waits for keys
- runs the web page (default port 8399) for adding, editing and pausing items
- moves the items list from config.yaml into the database once, so the web page owns it
- re-reads config.yaml before every scan, and rescans as soon as the keys or defaults change
- scans a new or edited item right away, without rescanning everything
- gives each item its own schedule: the global interval, or the item's own "scan every"
- keeps going through bad keys, network errors and eBay outages, logging each problem once
- writes everything to the screen (docker logs) and to pricewatch.log in the data folder,
  rotating the log at 5 MB so it never fills the disk
- stops cleanly when Docker sends SIGTERM
"""

from __future__ import annotations

import io
import os
import shutil
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from dataclasses import replace

from . import budget, models, notify
from .config import AppConfig, ConfigError, credential_problems, load_config
from .ebay import AUTH_HELP, EbayAuthError, EbayClient, EbayError
from .report import format_scan
from .store import Store

LOG_MAX_BYTES = 5 * 1024 * 1024
SETUP_RETRY_SECONDS = 30  # config missing or incomplete: cheap local check
SCAN_RETRY_SECONDS = 900  # an item whose scan failed: sooner than a long schedule, never faster than its own
AUTH_RETRY_SECONDS = 300  # keys rejected: be polite to eBay's login server
POLL_SECONDS = 1  # how often a wait checks config.yaml for edits and for a stop request
DAILY_CALL_LIMIT = 5000  # eBay Browse API default

EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "config.example.yaml"
GLOBAL_KEYS = ("ebay", "defaults", "database")  # a change here rescans every item


class TeeLog(io.TextIOBase):
    """Write to a stream and to a log file, rotating the file when it grows too big."""

    def __init__(self, path: Path, stream, max_bytes: int = LOG_MAX_BYTES):
        self.path = path
        self.stream = stream
        self.max_bytes = max_bytes
        self.lock = threading.Lock()
        self.fh = open(path, "a", encoding="utf-8")

    def write(self, s: str) -> int:
        with self.lock:
            if self.stream is not None:
                self.stream.write(s)
                self.stream.flush()
            self.fh.write(s)
            self.fh.flush()
        return len(s)

    def flush(self) -> None:
        with self.lock:
            if self.stream is not None:
                self.stream.flush()
            if not self.fh.closed:
                self.fh.flush()

    def rotate_if_needed(self) -> None:
        try:
            if self.path.stat().st_size <= self.max_bytes:
                return
        except OSError:
            return
        with self.lock:
            self.fh.close()
            os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            self.fh = open(self.path, "a", encoding="utf-8")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _read_raw(path: Path) -> dict | None:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


class Service:
    def __init__(self, data_dir: Path, every_minutes: int, no_notify: bool = False):
        self.data_dir = data_dir
        self.config_path = data_dir / "config.yaml"
        self.every = every_minutes  # --every / PRICEWATCH_EVERY. scan_every_minutes in config wins.
        self.no_notify = no_notify
        self.last_status: str | None = None
        self.stopping = False
        self.web_url: str | None = None

        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.pending: set[str] = set()
        self.pending_all = False
        self.snapshot: dict | None = None  # config.yaml as parsed at the last scan
        self.watch_mtime: float | None = None

        # State the web page shows.
        self.cfg: AppConfig | None = None
        self.setup_ok = False
        self.problem: str | None = None  # current setup problem, plain words
        self.problem_kind: str | None = None  # config, no_keys, bad_keys, network or scans: what code checks
        self.failing: dict[str, str] = {}  # item key -> error of its last scan, until one works
        self.phase = "starting"
        self.current_item: str | None = None
        self.last_full_end: float | None = None
        self.next_full_at: float | None = None
        self.started = time.time()
        self.extra_calls: dict[str, int] = {}  # test searches, by UTC date
        self.last_scanned: dict[str, float] = {}  # item key -> time.time() of its last scan
        self.updater = None  # set by serve()
        self._problem_since: float | None = None
        self._alerted_problem: str | None = None
        self._alerted_at = 0.0
        self._seeded = False

    # --- messages -------------------------------------------------------------

    def status(self, msg: str) -> None:
        """Print a setup message once, not on every retry."""
        if msg != self.last_status:
            print(f"[{_stamp()}] {msg}")
            self.last_status = msg

    def interval_minutes(self) -> int:
        if self.cfg and self.cfg.scan_every_minutes:
            return self.cfg.scan_every_minutes
        return self.every

    def item_interval(self, item) -> int:
        """Seconds between scans of this item."""
        return (item.scan_every_minutes or self.interval_minutes()) * 60

    def next_due(self, item) -> float:
        wait = self.item_interval(item)
        if item.key in self.failing:
            wait = min(wait, SCAN_RETRY_SECONDS)
        return self.last_scanned.get(item.key, 0.0) + wait

    def seconds_to_next(self, cfg: AppConfig | None = None) -> int:
        cfg = cfg or self.cfg
        items = [i for i in (cfg.items if cfg else []) if i.enabled]
        if not items:
            return self.interval_minutes() * 60
        return max(1, round(min(self.next_due(i) for i in items) - time.time()))

    def _seed(self, cfg: AppConfig) -> None:
        """After a restart, pick up each item's schedule from its last scan in the database."""
        if self._seeded:
            return
        self._seeded = True
        store = Store(cfg.database)
        try:
            for r in store.conn.execute("SELECT item_key, MAX(ts) AS ts FROM runs GROUP BY item_key"):
                try:
                    self.last_scanned.setdefault(r["item_key"], datetime.fromisoformat(r["ts"]).timestamp())
                except (TypeError, ValueError):
                    pass
        finally:
            store.close()

    def set_problem(self, kind: str | None, text: str | None = None) -> None:
        self.problem_kind, self.problem = kind, text

    def _check_failing(self, cfg: AppConfig) -> None:
        """Scanning counts as broken only when every active item fails, not when one of them does."""
        active = {i.key for i in cfg.items if i.enabled}
        self.failing = {k: v for k, v in self.failing.items() if k in active}
        if active and len(self.failing) == len(active):
            self.set_problem("scans", f"scans are failing: {list(self.failing.values())[-1]}")

    def problem_alert(self) -> None:
        """Phone alert when scanning breaks for a while, and again when it works again."""
        p, now = self.problem, time.time()
        if not p or self.problem_kind == "no_keys":  # not set up yet is not "broken"
            self._problem_since = None
            if self._alerted_problem and not p:
                if self._send_problem("pricewatch is back to normal", "Scanning works again.", ["white_check_mark"]):
                    self._alerted_problem = None
            return
        if self._problem_since is None:
            self._problem_since = now
        grace = 1800 if self.problem_kind in ("network", "scans") else 0  # ride out short eBay hiccups
        if now - self._problem_since < grace:
            return
        if p != self._alerted_problem or now - self._alerted_at > 12 * 3600:
            if self._send_problem("pricewatch needs attention",
                                  f"{p}. Scanning is paused until this is fixed. Open the pricewatch page for details.",
                                  ["warning"]):
                self._alerted_problem, self._alerted_at = p, now

    def _send_problem(self, title: str, body: str, tags: list[str]) -> bool:
        """False when the message reached no channel, so the caller tries again after the next scan."""
        cfg = self.cfg
        if self.no_notify or not cfg or not cfg.notify_problems or not (cfg.ntfy_topic or cfg.discord_webhook):
            return True
        errors = notify.send_message(cfg, title, body, tags, 4)
        for err in errors:
            print(f"notify error: {err}")
        return len(errors) < bool(cfg.ntfy_topic) + bool(cfg.discord_webhook)

    def budget_plan(self, cfg, store) -> budget.Plan:
        """Pages per scan for every search, so all enabled watches fit the daily call limit."""
        entries = []
        for item in cfg.items:
            if not item.enabled:
                continue
            per_day = 86400 / self.item_interval(item)
            subs = models.sub_items(item) if models.tracking(item) else [item]
            for sub in subs:
                entries.append(budget.entry(store, sub.key, sub.name, per_day))
        return budget.plan(entries, DAILY_CALL_LIMIT)

    def add_calls(self, n: int) -> None:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self.lock:
            self.extra_calls[day] = self.extra_calls.get(day, 0) + n

    # --- requests from the web page ----------------------------------------------

    def request_scan(self, keys: list[str] | None = None) -> None:
        """Scan these items (or all, when None) as soon as the current scan ends."""
        with self.lock:
            if keys is None:
                self.pending_all = True
            else:
                self.pending.update(keys)
        self.wake.set()

    def _take_pending(self) -> tuple[bool, set[str]]:
        with self.lock:
            all_, keys = self.pending_all, set(self.pending)
            self.pending_all, self.pending = False, set()
        return all_, keys

    # --- setup ----------------------------------------------------------------

    def ensure_config(self) -> bool:
        if self.config_path.exists():
            return True
        if EXAMPLE_CONFIG.exists():
            shutil.copyfile(EXAMPLE_CONFIG, self.config_path)
            self.status(
                f"created {self.config_path} from the example. Add your eBay keys on the web page "
                "(Settings) or in that file. Scanning starts as soon as you save them."
            )
        else:
            self.status(f"no config at {self.config_path}. Copy config.example.yaml there and edit it.")
        return False

    def load(self) -> AppConfig | None:
        """Load config.yaml (moving its items into the database the first time). None on a problem."""
        self.watch_mtime = _mtime(self.config_path)
        try:
            cfg = load_config(self.config_path)
            if cfg.items_source == "config.yaml" and cfg.yaml_item_count:
                from .configedit import import_yaml_items

                store = Store(cfg.database)
                try:
                    n = import_yaml_items(self.config_path, store)
                finally:
                    store.close()
                if n:
                    print(f"[{_stamp()}] moved {n} item(s) from config.yaml to the web page. Manage them there from now on.")
                self.watch_mtime = _mtime(self.config_path)
                cfg = load_config(self.config_path)
        except ConfigError as exc:  # load_config reports bad YAML or settings this way
            self.set_problem("config", f"config problem: {exc}")
            self.status(f"config problem: {exc}. Fix {self.config_path.name} and save it.")
            return None
        self.snapshot = _read_raw(self.config_path)
        self.cfg = cfg
        self._seed(cfg)
        return cfg

    # --- one scan ---------------------------------------------------------------

    def scan_once(self, keys: set[str] | None = None, due: bool = False) -> int:
        """Scan every enabled item (keys None), or `keys` plus, with due=True, every item whose
        schedule says it is time. Returns seconds until the next item is due."""
        if not self.ensure_config():
            self.set_problem("no_keys", "waiting for eBay keys")
            return SETUP_RETRY_SECONDS
        cfg = self.load()
        if cfg is None:
            self.setup_ok = False
            return SETUP_RETRY_SECONDS

        hints = "".join(f"\n  ! {p}" for p in credential_problems(cfg))
        if not (cfg.client_id and cfg.client_secret):
            self.setup_ok = False
            self.set_problem("no_keys", "waiting for eBay keys")
            self.status(f"waiting for eBay keys: add client_id and client_secret under ebay: in config.yaml, or on the web page.{hints}")
            return SETUP_RETRY_SECONDS
        try:
            client = EbayClient(cfg)
            client.token()
        except EbayAuthError:
            self.setup_ok = False
            self.set_problem("bad_keys", "eBay rejected your keys (invalid_client)")
            self.status(f"{AUTH_HELP}{hints}\nRetrying every {AUTH_RETRY_SECONDS // 60} minutes, or right away when you save new keys.")
            return AUTH_RETRY_SECONDS
        except (EbayError, OSError) as exc:  # eBay outage, DNS failure, no internet
            self.setup_ok = False
            self.set_problem("network", f"could not reach eBay: {exc}")
            self.status(f"could not reach eBay: {exc}. Retrying in {AUTH_RETRY_SECONDS // 60} minutes.")
            return AUTH_RETRY_SECONDS

        self.setup_ok = True
        self.set_problem(None)
        self._check_failing(cfg)
        self.last_status = None  # setup is fine; future setup problems print again
        now_t = time.time()
        if keys is None:
            todo = [i for i in cfg.items if i.enabled]
        else:
            todo = [i for i in cfg.items if i.key in keys or (due and i.enabled and now_t >= self.next_due(i))]
        if not todo:
            if not cfg.items:
                self.status("no items to watch yet. Add one on the web page.")
            return self.seconds_to_next(cfg)

        self.phase = "scanning"
        store = Store(cfg.database)
        try:
            plan = self.budget_plan(cfg, store)
            for item in todo:
                if self.stopping:
                    break
                self.current_item = item.name
                self.last_scanned[item.key] = time.time()
                now = datetime.now(timezone.utc).replace(microsecond=0)
                before = client.calls
                # every page, unless all watches together would pass the daily limit, or today's
                # real count is close to it
                day = now.strftime("%Y-%m-%d")
                caps = [c for c in (plan.cap, budget.live_cap(budget.used_today(store) + self.extra_calls.get(day, 0),
                                                               DAILY_CALL_LIMIT)) if c]
                if caps:
                    item = replace(item, max_pages=min(caps))
                try:
                    scans = models.scan_any(item, client, store, now, cfg.currency, cfg.marketplace)
                except (EbayError, OSError) as exc:
                    print(f"== {item.name} ==\nerror: {exc}\n")
                    store.record_error(item.key, now, str(exc), client.calls - before)
                    self.failing[item.key] = str(exc)
                    continue
                failed = [sc.error for sc in scans if sc.error]
                if failed and len(failed) == len(scans):
                    self.failing[item.key] = failed[0]
                else:
                    self.failing.pop(item.key, None)
                for sc in scans:  # one per tracked model, or just the item
                    if sc.rep is None:
                        print(f"== {sc.item.name} ==\nerror: {sc.error}\n")
                        continue
                    rep = sc.rep
                    print(format_scan(rep, cfg.currency))
                    if rep.new_alerts and not self.no_notify:
                        errors, undelivered = notify.send(cfg, sc.item, rep.new_alerts)
                        for err in errors:
                            print(f"notify error: {err}")
                        for c in undelivered:
                            store.forget_alert(sc.item.key, c.listing.item_id, c.kind)
                        if undelivered:
                            print(f"{len(undelivered)} alert(s) reached nobody. The next scan sends them again.")
                    print()
        finally:
            store.close()
            self.current_item = None
            self.phase = "idle"
        self.set_problem(None)
        self._check_failing(cfg)
        wait = self.seconds_to_next(cfg)
        names = "every item" if len(todo) == len([i for i in cfg.items if i.enabled]) else ", ".join(i.name for i in todo)
        print(f"[{_stamp()}] scan done: {names}. eBay API calls: {client.calls}. Next scan in {max(1, round(wait / 60))} min.\n")
        return wait

    # --- config changes ---------------------------------------------------------

    def on_config_changed(self) -> None:
        """config.yaml changed on disk. Rescan only what the change affects."""
        new = _read_raw(self.config_path)
        old = self.snapshot
        if old is None or new is None or not self.setup_ok:
            print(f"[{_stamp()}] config.yaml changed, scanning now.")
            self.last_status = None
            self.request_scan(None)
            return
        self.snapshot = new
        if any(old.get(k) != new.get(k) for k in GLOBAL_KEYS) or old.get("items") != new.get("items"):
            print(f"[{_stamp()}] config.yaml changed, scanning now.")
            self.request_scan(None)
            return
        if old.get("scan_every_minutes") != new.get("scan_every_minutes"):
            try:
                self.cfg = load_config(self.config_path)
            except ConfigError as exc:
                self.status(f"config problem: {exc}")
                return
            print(f"[{_stamp()}] scan interval is now {self.interval_minutes()} min.")
            self.wake.set()
            return
        try:
            self.cfg = load_config(self.config_path)  # alert or password settings: no scan needed
        except ConfigError as exc:
            self.status(f"config problem: {exc}")

    # --- waiting ----------------------------------------------------------------

    def wait_until(self, deadline: float) -> None:
        """Sleep until `deadline` (time.time()), a scan request, a config edit, or a stop."""
        if self.watch_mtime is None:
            self.watch_mtime = _mtime(self.config_path)
        while not self.stopping and time.time() < deadline:
            if self.wake.wait(min(POLL_SECONDS, max(0.0, deadline - time.time()))):
                self.wake.clear()
                return
            m = _mtime(self.config_path)
            if m != self.watch_mtime:
                self.watch_mtime = m
                self.on_config_changed()

    def wait(self, seconds: float) -> None:
        self.wait_until(time.time() + seconds)

    def run_forever(self, log: TeeLog | None = None) -> int:
        where = f" Web page: {self.web_url}" if self.web_url else ""
        print(f"[{_stamp()}] pricewatch service started. Data folder: {self.data_dir}. Scans every {self.every} min.{where}")
        self.next_full_at = time.time()
        while not self.stopping:
            if log is not None:
                log.rotate_if_needed()
            all_, keys = self._take_pending()
            try:
                if all_:
                    delay = self.scan_once(None)
                else:
                    delay = self.scan_once(keys, due=True)
                if self.setup_ok and all_:
                    self.last_full_end = time.time()
            except Exception as exc:  # never let one bad scan kill the service
                self.phase = "idle"
                self.current_item = None
                print(f"[{_stamp()}] unexpected error: {type(exc).__name__}: {exc}. Retrying in 5 minutes.")
                delay = AUTH_RETRY_SECONDS
            self.next_full_at = time.time() + delay
            self.phase = "idle" if self.setup_ok else "waiting for setup"
            self.problem_alert()
            self.wait_until(self.next_full_at)
        print(f"[{_stamp()}] stopped.")
        return 0


def serve(data_dir: str, every_minutes: int, no_notify: bool = False,
          host: str = "127.0.0.1", port: int | None = 8399) -> int:
    path = Path(data_dir).resolve()
    path.mkdir(parents=True, exist_ok=True)
    log = TeeLog(path / "pricewatch.log", sys.__stdout__)
    sys.stdout = sys.stderr = log

    svc = Service(path, every_minutes, no_notify=no_notify)
    if port:
        from .web import start_web

        try:
            svc.web_url = start_web(svc, host, port)
        except OSError as exc:
            print(f"[{_stamp()}] web page could not start on port {port}: {exc}. "
                  "Another app is probably using that port. Set PRICEWATCH_WEB_PORT to a free one. "
                  "Scanning continues without the web page.")

    from . import updater

    svc.updater = updater.start(svc)

    def _stop(signum, frame):  # PID 1 in a container ignores SIGTERM unless handled
        svc.stopping = True
        svc.wake.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    return svc.run_forever(log)

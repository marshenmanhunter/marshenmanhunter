"""Long-running mode for a NAS or server (Docker, ZimaOS, Unraid, a Raspberry Pi).

Unlike `loop`, `serve` never exits on a setup problem. It:
- creates config.yaml from the example on first start, then waits for you to fill it in
- re-reads config.yaml before every scan, and scans right away when the file changes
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
import time
from datetime import datetime, timezone
from pathlib import Path

from . import notify
from .config import credential_problems, load_config
from .ebay import AUTH_HELP, EbayAuthError, EbayClient, EbayError
from .monitor import run_item
from .report import format_scan
from .store import Store

LOG_MAX_BYTES = 5 * 1024 * 1024
SETUP_RETRY_SECONDS = 30  # config missing or incomplete: cheap local check
AUTH_RETRY_SECONDS = 300  # keys rejected: be polite to eBay's login server
POLL_SECONDS = 1  # how often a wait checks config.yaml for edits and for a stop request

EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "config.example.yaml"


class TeeLog(io.TextIOBase):
    """Write to a stream and to a log file, rotating the file when it grows too big."""

    def __init__(self, path: Path, stream, max_bytes: int = LOG_MAX_BYTES):
        self.path = path
        self.stream = stream
        self.max_bytes = max_bytes
        self.fh = open(path, "a", encoding="utf-8")

    def write(self, s: str) -> int:
        if self.stream is not None:
            self.stream.write(s)
            self.stream.flush()
        self.fh.write(s)
        self.fh.flush()
        return len(s)

    def flush(self) -> None:
        if self.stream is not None:
            self.stream.flush()
        self.fh.flush()

    def rotate_if_needed(self) -> None:
        try:
            if self.path.stat().st_size <= self.max_bytes:
                return
        except OSError:
            return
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


class Service:
    def __init__(self, data_dir: Path, every_minutes: int, no_notify: bool = False):
        self.data_dir = data_dir
        self.config_path = data_dir / "config.yaml"
        self.every = every_minutes
        self.no_notify = no_notify
        self.last_status: str | None = None
        self.stopping = False

    # --- messages -------------------------------------------------------------

    def status(self, msg: str) -> None:
        """Print a setup message once, not on every retry."""
        if msg != self.last_status:
            print(f"[{_stamp()}] {msg}")
            self.last_status = msg

    # --- setup ----------------------------------------------------------------

    def ensure_config(self) -> bool:
        if self.config_path.exists():
            return True
        if EXAMPLE_CONFIG.exists():
            shutil.copyfile(EXAMPLE_CONFIG, self.config_path)
            self.status(
                f"created {self.config_path} from the example. Edit it: add your eBay keys "
                "and the items to watch. Scanning starts as soon as you save it."
            )
        else:
            self.status(f"no config at {self.config_path}. Copy config.example.yaml there and edit it.")
        return False

    # --- one scan ---------------------------------------------------------------

    def scan_once(self) -> int:
        """Run every item once. Returns seconds to wait before the next attempt."""
        if not self.ensure_config():
            return SETUP_RETRY_SECONDS
        try:
            cfg = load_config(self.config_path)
        except SystemExit as exc:  # load_config reports bad YAML or settings this way
            self.status(f"config problem: {exc}. Fix {self.config_path.name} and save it.")
            return SETUP_RETRY_SECONDS

        hints = "".join(f"\n  ! {p}" for p in credential_problems(cfg))
        if not (cfg.client_id and cfg.client_secret):
            self.status(f"waiting for eBay keys: add client_id and client_secret under ebay: in config.yaml.{hints}")
            return SETUP_RETRY_SECONDS
        try:
            client = EbayClient(cfg)
            client.token()
        except EbayAuthError:
            self.status(f"{AUTH_HELP}{hints}\nRetrying every {AUTH_RETRY_SECONDS // 60} minutes, or right away when you save config.yaml.")
            return AUTH_RETRY_SECONDS
        except (EbayError, OSError) as exc:  # eBay outage, DNS failure, no internet
            self.status(f"could not reach eBay: {exc}. Retrying in {AUTH_RETRY_SECONDS // 60} minutes.")
            return AUTH_RETRY_SECONDS

        self.last_status = None  # setup is fine; future setup problems print again
        store = Store(cfg.database)
        try:
            for item in cfg.items:
                if self.stopping:
                    break
                try:
                    rep = run_item(item, client, store, datetime.now(timezone.utc).replace(microsecond=0), cfg.currency)
                except (EbayError, OSError) as exc:
                    print(f"== {item.name} ==\nerror: {exc}\n")
                    continue
                print(format_scan(rep, cfg.currency))
                if rep.new_alerts and not self.no_notify:
                    for err in notify.send(cfg, item, rep.new_alerts):
                        print(f"notify error: {err}")
                print()
        finally:
            store.close()
        print(f"[{_stamp()}] scan done. eBay API calls: {client.calls}. Next scan in {self.every} min.\n")
        return self.every * 60

    # --- waiting ----------------------------------------------------------------

    def wait(self, seconds: float) -> None:
        """Sleep, but wake early when config.yaml changes or Docker asks us to stop."""
        start_mtime = _mtime(self.config_path)
        deadline = time.monotonic() + seconds
        while not self.stopping and time.monotonic() < deadline:
            time.sleep(min(POLL_SECONDS, max(0.0, deadline - time.monotonic())))
            if _mtime(self.config_path) != start_mtime:
                print(f"[{_stamp()}] config.yaml changed, scanning now.")
                self.last_status = None
                return

    def run_forever(self, log: TeeLog | None = None) -> int:
        print(f"[{_stamp()}] pricewatch service started. Data folder: {self.data_dir}. Scans every {self.every} min.")
        while not self.stopping:
            if log is not None:
                log.rotate_if_needed()
            try:
                delay = self.scan_once()
            except Exception as exc:  # never let one bad scan kill the service
                print(f"[{_stamp()}] unexpected error: {type(exc).__name__}: {exc}. Retrying in 5 minutes.")
                delay = AUTH_RETRY_SECONDS
            self.wait(delay)
        print(f"[{_stamp()}] stopped.")
        return 0


def serve(data_dir: str, every_minutes: int, no_notify: bool = False) -> int:
    path = Path(data_dir)
    path.mkdir(parents=True, exist_ok=True)
    log = TeeLog(path / "pricewatch.log", sys.__stdout__)
    sys.stdout = sys.stderr = log

    svc = Service(path, every_minutes, no_notify=no_notify)

    def _stop(signum, frame):  # PID 1 in a container ignores SIGTERM unless handled
        svc.stopping = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    return svc.run_forever(log)

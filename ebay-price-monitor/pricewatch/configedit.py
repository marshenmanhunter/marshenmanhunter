"""Changes made from the web page.

Watched items live in the database (watch_items table), so adding or removing one never
touches config.yaml. Settings (eBay keys, alerts, scan interval, password) stay in
config.yaml, and are written here without losing your comments or layout. Every config
write keeps the previous file as config.yaml.bak and replaces the file in one step, so a
crash mid-write never leaves a half-written config.
"""

from __future__ import annotations

import re

import hashlib
import os
import secrets
import threading
from dataclasses import asdict, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from .config import ITEM_FIELDS, ItemConfig, build_item, slugify

LOCK = threading.RLock()
LIST_FIELDS = {"buying_options", "condition_ids", "require_words", "exclude_words"}
FLOAT_FIELDS = {"min_price", "max_price", "deal_pct", "deal_min_z", "suspicious_pct", "min_seller_pct"}
INT_FIELDS = {"max_pages", "min_sample", "min_seller_score", "sold_window_days", "sold_min_sample", "scan_every_minutes"}
BOOL_FIELDS = {"enabled", "use_builtin_excludes", "include_shipping", "notify_suspicious", "check_stock", "check_variations",
               "track_models"}
INTERNAL_FIELDS = {"model_of", "model_name", "aspect_filter"}  # set by the scanner on per-model copies only
LABELS = {
    "query": "search", "min_price": "lowest price", "max_price": "highest price", "max_pages": "pages to fetch",
    "deal_pct": "deal threshold", "deal_min_z": "deal strength", "suspicious_pct": "too-good-to-be-true threshold",
    "min_seller_pct": "minimum seller rating", "min_sample": "minimum listings for stats",
    "min_seller_score": "minimum seller feedback", "sold_window_days": "sold window",
    "sold_min_sample": "sales needed before alerting", "condition_ids": "condition",
    "buying_options": "listing type", "scan_every_minutes": "scan every (minutes)", "require_words": "must contain", "exclude_words": "exclude",
}
DATACLASS_DEFAULTS = {
    f.name: (f.default_factory() if callable(f.default_factory) else f.default)  # type: ignore[misc]
    for f in fields(ItemConfig)
    if f.name not in ("name", "query")
}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


# --- YAML round trip -------------------------------------------------------------

def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def load_doc(path: Path) -> CommentedMap:
    with open(path, encoding="utf-8-sig") as fh:
        doc = _yaml().load(fh)
    return doc if isinstance(doc, CommentedMap) else CommentedMap()


def save_doc(path: Path, doc: CommentedMap) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        _yaml().dump(doc, fh)
    if path.exists():
        path.with_name(path.name + ".bak").write_bytes(path.read_bytes())
        try:
            os.chmod(tmp, path.stat().st_mode & 0o777)
        except OSError:
            pass
    os.replace(tmp, path)


def _flow(values: list) -> CommentedSeq:
    seq = CommentedSeq(values)
    seq.fa.set_flow_style()
    return seq


def _section(doc: CommentedMap, name: str) -> CommentedMap:
    sec = doc.get(name)
    if not isinstance(sec, CommentedMap):
        sec = CommentedMap()
        doc[name] = sec
    return sec


def _plain(v: Any) -> Any:
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    return v


# --- items -------------------------------------------------------------------------

def item_defaults(defaults: dict | None) -> dict[str, Any]:
    """The config's defaults: section, limited to item settings."""
    return {k: _plain(v) for k, v in (defaults or {}).items() if k in ITEM_FIELDS}


def effective_defaults(defaults: dict | None) -> dict[str, Any]:
    """Built-in defaults overlaid with the config's defaults: section."""
    out = dict(DATACLASS_DEFAULTS)
    out.update(item_defaults(defaults))
    return out


def form_values(defaults: dict | None, raw: dict) -> dict[str, Any]:
    """What the edit form shows: effective values, but only the item's own exclude words."""
    d = item_defaults(defaults)
    vals = asdict(build_item(d, _plain(dict(raw))))
    vals["exclude_words"] = [str(w) for w in raw.get("exclude_words") or []]
    vals["default_exclude_words"] = [str(w) for w in d.get("exclude_words") or []]
    return vals


def _coerce(k: str, v: Any) -> Any:
    if v is None or (isinstance(v, str) and v.strip() == ""):
        return None
    label = LABELS.get(k, k)
    if k in FLOAT_FIELDS:
        try:
            f = float(str(v).replace("$", "").replace(",", "").replace("%", "").strip())
        except ValueError:
            raise ValueError(f"{label} must be a number, got {v!r}") from None
        return int(f) if f.is_integer() and k in ("min_price", "max_price") else f
    if k in INT_FIELDS:
        try:
            return int(float(str(v).strip()))
        except ValueError:
            raise ValueError(f"{label} must be a whole number, got {v!r}") from None
    if k in BOOL_FIELDS:
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return bool(v)
    return str(v).strip() if isinstance(v, str) else v


def clean_values(defaults: dict | None, values: dict[str, Any]) -> dict[str, Any]:
    """Turn submitted form values into the smallest item entry: name, query, and only the
    settings that differ from the defaults. Raises ValueError with a readable message."""
    values = {k: v for k, v in values.items() if k != "max_pages"}  # no longer a setting: scans fetch every page
    unknown = (set(values) - ITEM_FIELDS - {"default_exclude_words"}) | (set(values) & INTERNAL_FIELDS)
    if unknown:
        raise ValueError(f"unknown setting(s): {', '.join(sorted(unknown))}")
    name = " ".join(str(values.get("name") or "").split())
    query = " ".join(str(values.get("query") or "").split())
    if not name or not query:
        raise ValueError("an item needs a name and a search")
    if not slugify(name):
        raise ValueError("the name needs at least one letter or number")
    out: dict[str, Any] = {"name": name, "query": query}
    eff = effective_defaults(defaults)
    for k, v in values.items():
        if k in ("name", "query", "default_exclude_words"):
            continue
        if k in LIST_FIELDS:
            if isinstance(v, str):
                v = v.split(",")
            v = [str(x).strip() for x in (v or []) if str(x).strip()]
            if k == "condition_ids":
                try:
                    v = sorted({int(x) for x in v})
                except ValueError:
                    raise ValueError("condition IDs must be numbers") from None
            elif k == "buying_options":
                v = [x.upper() for x in v]
            if k == "exclude_words":
                if v:
                    out[k] = v
            elif sorted(map(str, v)) != sorted(map(str, eff.get(k) or [])):
                out[k] = v if v else (None if k == "condition_ids" else [])
            continue
        v = _coerce(k, v)
        if v != eff.get(k):
            out[k] = v
    out = {k: v for k, v in out.items() if not (v is None and eff.get(k) is None)}
    if out.get("buying_options") == []:
        raise ValueError("pick at least one listing type (Buy It Now or Auction)")
    try:
        build_item(item_defaults(defaults), dict(out))
    except (TypeError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    return out


def _describe_changes(old: dict, new: dict) -> list[str]:
    out = []
    for k in sorted(set(old) | set(new)):
        if k == "name" or old.get(k) == new.get(k):
            continue
        a, b = old.get(k, "default"), new.get(k, "default")
        out.append(f"{LABELS.get(k, k.replace('_', ' '))}: {a} -> {b}")
    return out


def save_item(store, defaults: dict | None, old_key: str | None, values: dict[str, Any]) -> tuple[str, dict]:
    """Create (old_key None) or update an item in the database. A rename carries the item's
    history over. Returns (new key, saved settings)."""
    with LOCK:
        new = clean_values(defaults, values)
        new_key = slugify(new["name"])
        current = dict(store.watch_items())
        if old_key is not None and old_key not in current:
            raise KeyError(old_key)
        if new_key in current and new_key != old_key:
            raise ValueError(f"an item named '{current[new_key].get('name')}' already exists")
        now = _now()
        if old_key and old_key != new_key:
            store.move_history(old_key, new_key)
            for m in current[old_key].get("models") or []:  # each tracked model's history follows the watch
                store.move_history(f"{old_key}--{slugify(m.get('name', ''))}", f"{new_key}--{slugify(m.get('name', ''))}")
            store.add_event(new_key, "rename", f"renamed from '{current[old_key].get('name')}' to '{new['name']}'", now)
        if old_key:
            # a renamed model (same values, new name) keeps its history
            def ident(m):  # a model is its values (item detail) or its words (title)
                return tuple(sorted(m.get("values") or m.get("words") or []))
            before = {ident(m): m.get("name", "") for m in current[old_key].get("models") or []}
            for m in new.get("models") or []:
                was = before.get(ident(m))
                if was and slugify(was) != slugify(m["name"]):
                    store.move_history(f"{new_key}--{slugify(was)}", f"{new_key}--{slugify(m['name'])}")
        if old_key is None:
            store.add_event(new_key, "created", f"started watching '{new['query']}'", now)
        else:
            changes = _describe_changes(current[old_key], new)
            if changes:
                store.add_event(new_key, "edit", "; ".join(changes), now)
        store.put_watch_item(new_key, new, now, old_key=old_key)
        return new_key, new


def set_enabled(store, key: str, enabled: bool) -> dict:
    with LOCK:
        current = dict(store.watch_items())
        if key not in current:
            raise KeyError(key)
        settings = dict(current[key])
        if enabled:
            settings.pop("enabled", None)
        else:
            settings["enabled"] = False
        now = _now()
        store.put_watch_item(key, settings, now)
        store.add_event(key, "resumed" if enabled else "paused", "scanning resumed" if enabled else "paused", now)
        return settings


def remove_item(store, key: str) -> None:
    """Stop watching. History stays in the database and shows under Archived."""
    with LOCK:
        current = dict(store.watch_items())
        if key not in current:
            raise KeyError(key)
        now = _now()
        store.save_item_meta(key, current[key].get("name", key), current[key], now)
        store.delete_watch_item(key)
        store.add_event(key, "archived", "stopped watching. History kept.", now)


def restore_item(store, defaults: dict | None, settings: dict[str, Any]) -> str:
    """Put an archived item back, from its saved settings."""
    values = {k: v for k, v in settings.items() if k in ITEM_FIELDS - INTERNAL_FIELDS}
    eff = effective_defaults(defaults)
    for k in LIST_FIELDS - {"exclude_words"}:
        values.setdefault(k, eff.get(k))
    values.pop("enabled", None)
    key, _ = save_item(store, defaults, None, values)
    store.add_event(key, "restored", "restored from archive", _now())
    return key


def import_yaml_items(path: Path, store) -> int:
    """Move the items list from config.yaml into the database, once, so the web page owns it.
    config.yaml keeps everything else. Returns how many items moved."""
    with LOCK:
        if store.watch_items():
            return 0
        doc = load_doc(path)
        lst = doc.get("items")
        if not isinstance(lst, list) or not lst:
            return 0
        now = _now()
        n = 0
        for raw in lst:
            if isinstance(raw, dict) and raw.get("name"):
                key = slugify(str(raw["name"]))
                store.put_watch_item(key, _plain(dict(raw)), now)
                store.add_event(key, "imported", "moved from config.yaml to the web page", now)
                n += 1
        del doc["items"]
        save_doc(path, doc)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(
                "\n# The items you watch now live in the pricewatch web page (saved in pricewatch.db).\n"
                "# Add, edit, pause and remove them there. The old list is in config.yaml.bak.\n"
            )
        return n


# --- settings ------------------------------------------------------------------

def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()
    return f"pbkdf2${salt}${digest}"


def check_password(password: str, stored_hash: str | None, stored_plain: str | None) -> bool:
    if stored_hash and stored_hash.startswith("pbkdf2$"):
        _, salt, _ = stored_hash.split("$", 2)
        return secrets.compare_digest(hash_password(password, salt), stored_hash)
    if stored_plain:
        return secrets.compare_digest(password.encode(), str(stored_plain).encode())
    return False


def save_settings(path: Path, s: dict[str, Any]) -> None:
    """Apply settings from the web page. Only keys present in s change.
    An empty string clears a value. Secrets left as None stay as they are."""
    with LOCK:
        doc = load_doc(path)
        ebay = _section(doc, "ebay")
        for k in ("client_id", "client_secret"):
            if s.get(k):
                ebay[k] = str(s[k]).strip()
        if s.get("marketplace"):
            ebay["marketplace"] = str(s["marketplace"]).strip().upper()
        if "ship_to_zip" in s or "ship_to_country" in s:
            zip_ = str(s.get("ship_to_zip") or "").strip()
            country = str(s.get("ship_to_country") or "").strip().upper()
            if zip_ or country:
                st = CommentedMap()
                st["country"] = country or "US"
                if zip_:
                    st["zip"] = zip_
                st.fa.set_flow_style()
                ebay["ship_to"] = st
            else:
                ebay.pop("ship_to", None)
        notify = _section(doc, "notify")
        if "ntfy_topic" in s:
            notify["ntfy_topic"] = str(s["ntfy_topic"] or "").strip()
        if s.get("discord_webhook") is not None:
            notify["discord_webhook"] = str(s["discord_webhook"]).strip()
        if "ntfy_server" in s:
            server = str(s["ntfy_server"] or "").strip().rstrip("/")
            if server and not re.match(r"^https?://[^\s/]+", server):
                raise ValueError("the ntfy server must start with https://")
            if server and server != "https://ntfy.sh":
                notify["ntfy_server"] = server
            else:
                notify.pop("ntfy_server", None)
        if "notify_problems" in s:
            notify["problem_alerts"] = bool(s["notify_problems"])
        if "auto_update" in s:
            _section(doc, "updates")["auto"] = bool(s["auto_update"])
        if "scan_every_minutes" in s:
            v = s["scan_every_minutes"]
            if v in (None, ""):
                doc.pop("scan_every_minutes", None)
            else:
                v = int(v)
                if v < 1:
                    raise ValueError("scan interval must be at least 1 minute")
                doc["scan_every_minutes"] = v
        if "web_password" in s:
            web = _section(doc, "web")
            web.pop("password", None)
            if s["web_password"]:
                web["password_hash"] = hash_password(str(s["web_password"]))
            else:
                web.pop("password_hash", None)
            if not web:
                doc.pop("web", None)
        if isinstance(s.get("defaults"), dict):
            d = _section(doc, "defaults")
            for k, v in s["defaults"].items():
                if k not in DATACLASS_DEFAULTS or k == "enabled":
                    raise ValueError(f"unknown default {k}")
                d[k] = _flow(v) if isinstance(v, list) else v
        save_doc(path, doc)

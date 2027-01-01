"""Config loading. One YAML file lists your credentials, alert channels and watched items."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

# Title phrases that almost always mean "not the real item" or "not a working item".
# Matched case-insensitively on word boundaries. "as is" also matches "as-is" and "AS IS".
BUILTIN_EXCLUDES = [
    "for parts",
    "parts only",
    "not working",
    "doesnt work",
    "does not work",
    "no power",
    "broken",
    "cracked",
    "damaged",
    "faulty",
    "defective",
    "for repair",
    "needs repair",
    "as is",
    "untested",
    "read description",
    "please read",
    "box only",
    "empty box",
    "case only",
    "manual only",
    "shell only",
    "housing only",
    "replacement",
    "icloud locked",
    "activation locked",
    "bad esn",
    "blacklisted",
    "photo of",
    "picture of",
    "lot of",
]

MARKETPLACE_CURRENCY = {
    "EBAY_US": "USD",
    "EBAY_CA": "CAD",
    "EBAY_GB": "GBP",
    "EBAY_AU": "AUD",
    "EBAY_DE": "EUR",
    "EBAY_FR": "EUR",
    "EBAY_IT": "EUR",
    "EBAY_ES": "EUR",
    "EBAY_IE": "EUR",
    "EBAY_NL": "EUR",
}

BASELINES = ("auto", "asking")


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class ConfigError(Exception):
    """config.yaml has a problem. The message is plain words, ready to show."""


@dataclass
class ItemConfig:
    name: str
    query: str
    enabled: bool = True  # false = paused: kept with its history, not scanned
    scan_every_minutes: int | None = None  # None = the global interval
    # eBay search filters
    buying_options: list[str] = field(default_factory=lambda: ["FIXED_PRICE"])
    condition_ids: list[int] | None = None
    category_id: str | None = None
    min_price: float | None = None
    max_price: float | None = None
    item_location_country: str | None = None
    max_pages: int = 50  # every page (eBay stops at 10,000 listings). The daily budget lowers it per scan.
    # Title filters
    require_words: list[str] = field(default_factory=list)
    exclude_words: list[str] = field(default_factory=list)
    use_builtin_excludes: bool = True
    # Price math
    include_shipping: bool = True
    min_sample: int = 10
    # Deal rules
    deal_pct: float = 0.20
    deal_min_z: float = 2.0
    suspicious_pct: float = 0.55
    min_seller_score: int = 5
    min_seller_pct: float = 95.0
    baseline: str = "auto"
    sold_window_days: int = 14
    sold_min_sample: int = 8
    notify_suspicious: bool = False
    check_stock: bool = True  # look up stock of deal candidates and skip sold-out ones (1 API call per 20)
    check_variations: bool = True  # price multi-option listings by the matching option (1 API call each, cached)
    # Model tracking: split one search into models by an eBay item detail (aspect), each judged on its own
    track_models: bool = False
    model_aspect: str | None = None  # e.g. "Chipset/GPU Model"
    model_category_id: str | None = None  # the category the aspect belongs to (aspect_filter needs it)
    # "detail": models are values of an eBay item detail, {"name", "values"}.
    # "title": models are title words, {"name", "words"}, for categories where sellers leave details empty.
    model_by: str = "detail"
    models: list[dict] = field(default_factory=list)
    # ways to regroup saved listings on the watch page, by title words: no API call, no alerts
    # [{"name": "Speed", "groups": [{"name": "5600", "words": ["5600", "44800"]}]}], any word matches
    views: list[dict] = field(default_factory=list)
    # Set only on the per-model copies the scanner builds. Never saved.
    model_of: str | None = None  # the watch's name
    model_name: str | None = None
    aspect_filter: str | None = None

    @property
    def key(self) -> str:
        if self.model_of:  # "--" never appears in a slug, so model keys cannot clash with watch keys
            return f"{slugify(self.model_of)}--{slugify(self.model_name or '')}"
        return slugify(self.name)

    def search_signature(self, marketplace: str = "") -> str:
        """Settings that change which listings eBay returns. When this changes between scans,
        listings that stop matching are dropped without counting as sold."""
        parts = [
            marketplace,
            " ".join(self.query.lower().split()),
            ",".join(sorted(self.buying_options or [])),
            ",".join(str(c) for c in sorted(self.condition_ids or [])),
            self.category_id or "",
            "" if self.min_price is None else f"{self.min_price:g}",
            "" if self.max_price is None else f"{self.max_price:g}",
            self.item_location_country or "",
        ]
        if self.aspect_filter:  # per-model searches only: plain watches keep their signature
            parts.append(self.aspect_filter)
        return "|".join(parts)

    def all_excludes(self) -> list[str]:
        base = BUILTIN_EXCLUDES if self.use_builtin_excludes else []
        return list(base) + list(self.exclude_words)

    def validate(self) -> None:
        if not self.name or not self.query:
            raise ValueError("every item needs a 'name' and a 'query'")
        if self.baseline not in BASELINES:
            raise ValueError(f"{self.name}: baseline must be one of {BASELINES}")
        if not 0 < self.deal_pct < 1:
            raise ValueError(f"{self.name}: deal_pct must be between 0 and 1 (0.20 means 20% below)")
        if self.suspicious_pct <= self.deal_pct:
            raise ValueError(f"{self.name}: suspicious_pct must be larger than deal_pct")
        if self.max_pages < 1:
            raise ValueError(f"{self.name}: max_pages must be at least 1")
        if self.scan_every_minutes is not None and self.scan_every_minutes < 1:
            raise ValueError(f"{self.name}: scan_every_minutes must be at least 1")
        view_names = set()
        for v in self.views:
            vname = str((v or {}).get("name") or "").strip()
            groups = (v or {}).get("groups") or []
            if not vname or not groups:
                raise ValueError(f"{self.name}: every view needs a name and at least one group")
            if vname.lower() in view_names:
                raise ValueError(f"{self.name}: two views are named {vname!r}")
            view_names.add(vname.lower())
            gnames = [str(g.get("name") or "").strip().lower() for g in groups]
            if not all(gnames) or len(set(gnames)) < len(gnames):
                raise ValueError(f"{self.name}: every group in view {vname!r} needs its own name")
        if self.model_by not in ("detail", "title"):
            raise ValueError(f"{self.name}: models are split by 'detail' or 'title', not {self.model_by!r}")
        if self.track_models and self.models:
            by_title = self.model_by == "title"
            if not by_title and (not self.model_aspect or not self.model_category_id):
                raise ValueError(f"{self.name}: tracked models need the item detail and category they come from")
            names = set()
            for m in self.models:
                name = str((m or {}).get("name") or "").strip()
                values = [str(v) for v in (m or {}).get("words" if by_title else "values") or [] if str(v).strip()]
                if not name or not values:
                    raise ValueError(f"{self.name}: every tracked model needs a name and at least one "
                                     f"{'title word' if by_title else 'value'}")
                if not slugify(name) or slugify(name) in names:
                    raise ValueError(f"{self.name}: model names must be different from each other: '{name}'")
                names.add(slugify(name))


ITEM_FIELDS = {f.name for f in fields(ItemConfig)}
MERGED_LIST_FIELDS = {"exclude_words"}


def _words(raw) -> list[str]:
    """Lowercase words from a list or a comma-separated string."""
    raw = raw or []
    if isinstance(raw, str):
        raw = raw.split(",")
    return [" ".join(str(w).lower().split()) for w in raw if str(w).strip()]


def build_item(defaults: dict[str, Any], raw: dict[str, Any]) -> ItemConfig:
    unknown = set(raw) - ITEM_FIELDS
    unknown |= set(defaults) - ITEM_FIELDS
    if unknown:
        raise ValueError(f"unknown setting(s): {', '.join(sorted(unknown))}")
    merged = dict(defaults)
    for k, v in raw.items():
        if k in MERGED_LIST_FIELDS:
            merged[k] = list(defaults.get(k) or []) + list(v or [])
        else:
            merged[k] = v
    # YAML turns bare numbers like 512 into ints. Titles are text, so coerce.
    for k in ("require_words", "exclude_words"):
        merged[k] = [str(w) for w in merged.get(k) or []]
    if merged.get("condition_ids"):
        merged["condition_ids"] = [int(c) for c in merged["condition_ids"]]
    if merged.get("buying_options"):
        merged["buying_options"] = [str(b).upper() for b in merged["buying_options"]]
    if merged.get("scan_every_minutes") in ("", None):
        merged.pop("scan_every_minutes", None)
    else:
        merged["scan_every_minutes"] = int(merged["scan_every_minutes"])
    if merged.get("category_id") in ("", None):
        merged.pop("category_id", None)
    if merged.get("category_id") is not None:
        merged["category_id"] = str(merged["category_id"])
    for k in ("model_aspect", "model_category_id"):
        if merged.get(k) in ("", None):
            merged.pop(k, None)
        else:
            merged[k] = str(merged[k])
    if merged.get("views"):
        merged["views"] = [{"name": " ".join(str(v.get("name") or "").split()),
                            "groups": [{"name": " ".join(str(g.get("name") or "").split()),
                                        "words": _words(g.get("words")) or [" ".join(str(g.get("name") or "").lower().split())]}
                                       for g in v.get("groups") or [] if isinstance(g, dict)]}
                           for v in merged["views"] if isinstance(v, dict)]
    if merged.get("models"):
        title = merged.get("model_by") == "title"
        out = []
        for m in merged["models"]:
            if not isinstance(m, dict):
                continue
            name = " ".join(str(m.get("name") or "").split())
            if title:  # the name's words by default
                out.append({"name": name, "words": _words(m.get("words")) or name.lower().split()})
            else:
                out.append({"name": name, "values": [str(v) for v in m.get("values") or [] if str(v).strip()]})
        merged["models"] = out
    item = ItemConfig(**merged)
    item.validate()
    return item


@dataclass
class AppConfig:
    items: list[ItemConfig]
    items_source: str = "config.yaml"  # or "web page" once items are managed there
    yaml_item_count: int = 0
    defaults: dict = field(default_factory=dict)
    database: str = "pricewatch.db"
    marketplace: str = "EBAY_US"
    client_id: str | None = None
    client_secret: str | None = None
    client_id_source: str = "not set"
    client_secret_source: str = "not set"
    env_overrides_file: bool = False
    sandbox: bool = False
    ship_to_country: str | None = None
    ship_to_zip: str | None = None
    ntfy_topic: str | None = None
    ntfy_server: str = "https://ntfy.sh"
    discord_webhook: str | None = None
    notify_problems: bool = True  # phone alert when scanning breaks (keys rejected, eBay unreachable)
    auto_update: bool = False  # install new versions without asking (needs Docker access)
    scan_every_minutes: int | None = None  # None = use --every / PRICEWATCH_EVERY
    web_password: str | None = None
    web_password_hash: str | None = None

    @property
    def currency(self) -> str:
        return MARKETPLACE_CURRENCY.get(self.marketplace, "USD")

    def find_items(self, name: str | None) -> list[ItemConfig]:
        if not name:
            return self.items
        wanted = slugify(name)
        found = [i for i in self.items if i.key == wanted or wanted in i.key]
        if not found:
            raise ConfigError(f"no item matches '{name}'. Items: {', '.join(i.name for i in self.items)}")
        return found


def load_config(path: str | Path) -> AppConfig:
    path = Path(path)
    if not path.exists():
        raise ConfigError(
            f"config file not found: {path}\n"
            "Copy config.example.yaml to config.yaml and edit it."
        )
    # utf-8-sig: Windows defaults to a legacy encoding, and some editors add a BOM.
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark else ""
        raise ConfigError(
            f"{path.name} is not valid YAML{where}: {getattr(exc, 'problem', exc)}. "
            "Check that lines under a section start with the same number of spaces, and use spaces, not tabs."
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name} should start with sections like 'ebay:' and 'items:'")
    ebay = data.get("ebay") or {}
    notify = data.get("notify") or {}
    defaults = data.get("defaults") or {}
    raw_items = data.get("items") or []
    if not isinstance(raw_items, list):
        raise ConfigError("'items:' should be a list. Start each item with '- name:'")
    web = data.get("web") or {}
    every = data.get("scan_every_minutes")
    if every not in (None, ""):
        try:
            every = int(every)
        except (TypeError, ValueError):
            raise ConfigError(f"scan_every_minutes must be a whole number, got {every!r}") from None
        if every < 1:
            raise ConfigError("scan_every_minutes must be at least 1")
    else:
        every = None

    db = Path(data.get("database") or "pricewatch.db")
    if not db.is_absolute():
        db = path.parent / db
    from .store import read_watch_items

    web_items = read_watch_items(str(db))
    yaml_item_count = len(raw_items)
    items_source = "web page" if web_items else "config.yaml"
    items = []
    # max_pages is no longer a setting: scans fetch every page unless the daily API budget says otherwise
    defaults = {k: v for k, v in defaults.items() if k != "max_pages"}
    for raw in web_items or raw_items:
        if not isinstance(raw, dict):
            raise ConfigError("each item under 'items:' should start with '- name:'")
        raw = {k: v for k, v in raw.items() if k != "max_pages"}
        try:
            items.append(build_item(defaults, raw))
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"bad item {raw.get('name', raw)!r} (from {items_source}): {exc}") from exc

    keys = [i.key for i in items]
    dupes = {k for k in keys if keys.count(k) > 1}
    if dupes:
        raise ConfigError(f"item names must be unique, duplicates: {', '.join(dupes)}")

    ship_to = ebay.get("ship_to") or {}
    cid, cid_src = _credential("EBAY_CLIENT_ID", ebay.get("client_id"))
    sec, sec_src = _credential("EBAY_CLIENT_SECRET", ebay.get("client_secret"))
    file_has_keys = bool(ebay.get("client_id") or ebay.get("client_secret"))
    return AppConfig(
        items=items,
        items_source=items_source,
        yaml_item_count=yaml_item_count,
        defaults=dict(defaults),
        database=str(db),
        marketplace=ebay.get("marketplace", "EBAY_US"),
        client_id=cid,
        client_secret=sec,
        client_id_source=cid_src,
        client_secret_source=sec_src,
        env_overrides_file=file_has_keys and "environment" in (cid_src + sec_src),
        sandbox=bool(ebay.get("sandbox", False)),
        ship_to_country=ship_to.get("country"),
        ship_to_zip=str(ship_to["zip"]) if ship_to.get("zip") else None,
        ntfy_topic=os.environ.get("PRICEWATCH_NTFY_TOPIC") or notify.get("ntfy_topic") or None,
        ntfy_server=notify.get("ntfy_server", "https://ntfy.sh").rstrip("/"),
        discord_webhook=os.environ.get("PRICEWATCH_DISCORD_WEBHOOK") or notify.get("discord_webhook") or None,
        notify_problems=bool(notify.get("problem_alerts", True)),
        auto_update=bool((data.get("updates") or {}).get("auto", False)),
        scan_every_minutes=every,
        web_password=os.environ.get("PRICEWATCH_WEB_PASSWORD") or (str(web["password"]) if web.get("password") else None),
        web_password_hash=web.get("password_hash") or None,
    )


def _credential(env_name: str, file_value) -> tuple[str | None, str]:
    """Environment variable wins over config.yaml. Returns (value, where it came from)."""
    env = os.environ.get(env_name)
    if env:
        return env, f"environment variable {env_name}"
    if file_value not in (None, ""):
        return str(file_value), "config.yaml"
    return None, "not set"


PLACEHOLDER_MARKERS = ("xxxxxxxx", "YourApp")
QUOTE_CHARS = "\"'\u201c\u201d\u2018\u2019"


def mask(value: str | None) -> str:
    if not value:
        return "(empty)"
    if len(value) <= 10:
        return f"({len(value)} characters)"
    return f"{value[:4]}...{value[-4:]} ({len(value)} characters)"


def credential_problems(cfg: AppConfig) -> list[str]:
    """Likely reasons eBay would reject these keys, found without calling eBay."""
    cid, sec = cfg.client_id or "", cfg.client_secret or ""
    probs = []
    if cfg.env_overrides_file:
        probs.append(
            "EBAY_CLIENT_ID / EBAY_CLIENT_SECRET are set in this terminal and override config.yaml. "
            "Open a new terminal window, or run: unset EBAY_CLIENT_ID EBAY_CLIENT_SECRET"
        )
    for label, v in (("client_id", cid), ("client_secret", sec)):
        if not v:
            probs.append(f"{label} is empty.")
            continue
        if any(m in v for m in PLACEHOLDER_MARKERS):
            probs.append(f"{label} is still the example placeholder. Paste your real key.")
        if any(c in v for c in QUOTE_CHARS) or any(c.isspace() for c in v):
            probs.append(f"{label} contains quotes or spaces. Paste the bare key with nothing around it.")
    if cid and cid == sec:
        probs.append("client_id and client_secret are identical. They are two different keys.")
    if not cfg.sandbox and cid and sec:
        if "-SBX-" in cid.upper() or sec.upper().startswith("SBX-"):
            probs.append(
                "these look like Sandbox keys (SBX). Sandbox keys only work on eBay's test site. "
                "Copy the keys from the Production column instead."
            )
        else:
            if "-PRD-" not in cid.upper():
                probs.append("client_id should be the App ID (Client ID). Production App IDs contain -PRD-.")
            if not sec.upper().startswith("PRD-"):
                probs.append(
                    "client_secret should be the Cert ID (Client Secret). Production Cert IDs start with PRD-. "
                    "A common mix-up is pasting the Dev ID here."
                )
    return probs

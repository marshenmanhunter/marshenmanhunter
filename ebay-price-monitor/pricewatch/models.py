"""Model tracking: one watch, one search, a checklist of models, each judged on its own.

eBay's search can break its results down by an item detail (an "aspect", like Chipset/GPU Model
or Brand), with a listing count per value (fieldgroups=ASPECT_REFINEMENTS). You tick the values
that are models you care about. Each scan then runs one search per ticked model, narrowed with
aspect_filter, and each model gets its own median, alerts, sold tracking and line on the chart.

A ticked model scans as its own internal item (key "<watch>--<model>"), so everything that works
for a watch works per model: stock checks, multi-option pricing, filters, likely-sold tracking.
A watch with no ticked models never comes here and scans exactly as before.

Nothing here knows about any category: GPUs, 3D printers or shoes all work the same way.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .config import ItemConfig
from .ebay import EbayError, SearchResult
from .listing import _has_word
from .monitor import ItemReport, run_item

# Values that say "no real value" and never make a model
IGNORED_VALUES = {"does not apply", "unbranded", "n/a", "na", "not applicable", "not specified", "unknown"}
MULTI_MODEL = "matches more than one model"
LOW_COVERAGE = 0.5  # an item detail that leaves out more than half the listings gets a warning
NEW_MODEL_MIN = 5  # listings a new value needs before it is shown as "new model found"
DISCOVERY_EVERY = timedelta(hours=24)
DISCOVERY_RETRY = timedelta(hours=1)  # after a failed discovery


@dataclass
class ModelScan:
    item: ItemConfig  # the per-model item: name "Watch / Model"
    rep: ItemReport | None
    error: str | None = None


def tracking(item: ItemConfig) -> bool:
    """True for a watch that scans per model. Switched on with nothing ticked scans the old way."""
    return bool(item.track_models and item.models and not item.model_of)


# --- discovery ----------------------------------------------------------------

def _real(values: list[dict]) -> list[dict]:
    return [v for v in values if v["value"].strip().lower() not in IGNORED_VALUES and v["value"].strip()]


def parse_discovery(resp: dict) -> dict:
    """eBay's response -> {"total", "category_id", "aspects": [{"name", "values": [{"value", "count"}]}]}."""
    ref = resp.get("refinement") or {}
    aspects = []
    for a in ref.get("aspectDistributions") or []:
        name = a.get("localizedAspectName")
        if not name:
            continue
        values = [{"value": str(v.get("localizedAspectValue")), "count": int(v.get("matchCount") or 0)}
                  for v in a.get("aspectValueDistributions") or [] if v.get("localizedAspectValue") is not None]
        aspects.append({"name": name, "values": sorted(values, key=lambda v: -v["count"])})
    return {"total": int(resp.get("total") or 0), "category_id": ref.get("dominantCategoryId"), "aspects": aspects}


def _splits(aspects: list[dict]) -> list[dict]:
    """Aspects that can split the listings (2+ real values), most listings covered first."""
    out = []
    for a in aspects:
        real = _real(a["values"])
        if len(real) >= 2:
            out.append({"name": a["name"], "covered": sum(v["count"] for v in real), "values": len(real)})
    return sorted(out, key=lambda a: (-a["covered"], a["name"]))


def pick_aspect(aspects: list[dict]) -> str | None:
    """The aspect that covers the most listings with at least 2 real values."""
    s = _splits(aspects)
    return s[0]["name"] if s else None


def checklist(d: dict, aspect: str | None = None) -> dict:
    """What the page shows: the picked aspect, the others to switch to, each value with its count,
    and how many listings have no usable value for the aspect (not tracked)."""
    aspect = aspect or pick_aspect(d["aspects"])
    values = []
    for a in d["aspects"]:
        if a["name"] == aspect:
            values = _real(a["values"])
    covered = sum(v["count"] for v in values)
    splits = _splits(d["aspects"])
    names = {a["name"] for a in splits}
    left_out = max(0, d["total"] - covered)
    return {"aspect": aspect, "aspects": splits, "values": values, "total": d["total"],
            "left_out": left_out, "category_id": d["category_id"],
            # sellers left this detail empty on most listings: title words split them better
            "low_coverage": d["total"] > 0 and left_out > d["total"] * LOW_COVERAGE,
            # every aspect's values, so switching aspect on the page needs no new eBay call
            "by_aspect": {a["name"]: _real(a["values"]) for a in d["aspects"] if a["name"] in names}}


def discover(watch: ItemConfig, source, category_id: str | None = None) -> dict:
    """One breakdown search inside the category. Without a known category, a first call finds the
    dominant one and a second counts inside it, so the counts match what aspect_filter returns."""
    cat = category_id or watch.category_id
    if cat:
        d = parse_discovery(source.discover(watch, cat))
        d["category_id"] = cat
        return d
    first = parse_discovery(source.discover(watch, None))
    dom = first["category_id"]
    if not dom:
        return first
    d = parse_discovery(source.discover(watch, dom))
    d["category_id"] = dom
    return d


def save_discovery(store, watch: ItemConfig, d: dict, now: datetime) -> None:
    """Store a breakdown. Values of the watch's aspect never seen before, with NEW_MODEL_MIN+
    listings, become "new model found". The first breakdown for an aspect finds nothing new."""
    prev = store.discovery_get(watch.key)
    aspect = watch.model_aspect or pick_aspect(d["aspects"])
    now_values = checklist(d, aspect)["values"]
    known_prev = (prev or {}).get("known") or {}
    first = not isinstance(known_prev, dict) or known_prev.get("aspect") != aspect
    known = set() if first else set(known_prev.get("values") or [])
    found = [] if first else [v for v in (prev.get("new_models") or [])]
    have = {f["value"] for f in found}
    for v in now_values:
        if not first and v["value"] not in known and v["count"] >= NEW_MODEL_MIN and v["value"] not in have:
            found.append(dict(v))
    known |= {v["value"] for v in now_values}
    store.discovery_put(watch.key, now, d, {"aspect": aspect, "values": sorted(known)}, found)


def discovery_state(store, watch: ItemConfig) -> dict | None:
    rec = store.discovery_get(watch.key)
    if not rec:
        return None
    ticked = {v for m in watch.models for v in m.get("values") or []}
    return {
        "checklist": checklist(rec["data"], watch.model_aspect) if rec["data"] else None,
        "new_models": [v for v in rec["new_models"] if v["value"] not in ticked],
        "error": rec["error"],
        "ok_ts": rec["ok_ts"].isoformat() if rec["ok_ts"] else None,
        "tried_ts": rec["tried_ts"].isoformat(),
    }


def discovery_due(store, watch: ItemConfig, now: datetime) -> bool:
    rec = store.discovery_get(watch.key)
    if not rec:
        return True
    if rec["error"] or not rec["ok_ts"]:
        return now - rec["tried_ts"] >= DISCOVERY_RETRY
    return now - rec["ok_ts"] >= DISCOVERY_EVERY


# --- scanning -----------------------------------------------------------------

def aspect_filter(category_id: str, aspect: str, values: list[str]) -> str:
    """eBay's syntax: categoryId:<id>,<aspect>:{v1|v2}. A pipe inside a value is escaped."""
    return f"categoryId:{category_id},{aspect}:{{{'|'.join(v.replace('|', chr(92) + '|') for v in values)}}}"


def by_title(watch: ItemConfig) -> bool:
    return watch.model_by == "title"


def sub_items(watch: ItemConfig) -> list[ItemConfig]:
    """One internal item per ticked model, with the watch's price cap, condition and filters.
    By item detail: the watch's search inside the detail's category, narrowed to the model's values.
    By title words: a search for the model's words in the watch's category, every word required."""
    out = []
    for m in watch.models:
        common = dict(name=f"{watch.name} / {m['name']}", model_of=watch.name, model_name=m["name"],
                      track_models=False, models=[])
        if by_title(watch):
            out.append(replace(watch, **common, query=" ".join(m["words"]),
                               require_words=list(watch.require_words) + [w for w in m["words"] if w not in watch.require_words]))
        else:
            out.append(replace(watch, **common, category_id=watch.model_category_id,
                               aspect_filter=aspect_filter(watch.model_category_id or "", watch.model_aspect or "", m["values"])))
    return out


def _owners(watch: ItemConfig, results: dict, subs: list[ItemConfig]) -> dict[str, dict[str, str]]:
    """Listings more than one model's search returned: {sub key: {item_id: reason}}.
    By title words the most specific model keeps it ("4080 super" over "4080"), when its title has
    that model's words. Otherwise, and always by item detail, every model filters it out."""
    found: dict[str, list[ItemConfig]] = {}
    titles: dict[str, str] = {}
    for sub in subs:
        if sub.key not in results:
            continue
        r = results[sub.key][0]
        for raw in r.main + r.extra:
            iid = raw.get("itemId")
            if iid and sub not in found.setdefault(iid, []):
                found[iid].append(sub)
                titles[iid] = str(raw.get("title") or "").lower()
    words = {sub.key: set(m["words"]) for sub, m in zip(subs, watch.models)} if by_title(watch) else {}
    out: dict[str, dict[str, str]] = {}
    for iid, subs_in in found.items():
        if len(subs_in) < 2:
            continue
        owner = None
        if words:
            fits = [s for s in subs_in if all(_has_word(titles[iid], w) for w in words[s.key])] or subs_in
            top = [s for s in fits if all(words[o.key] <= words[s.key] for o in fits)]
            if len(top) == 1:
                owner = top[0]
        for s in subs_in:
            if s is owner:
                continue
            out.setdefault(s.key, {})[iid] = f"belongs to model '{owner.model_name}'" if owner else MULTI_MODEL
    return out


class _Prefetched:
    """The source as run_item sees it: the search already ran, everything else passes through."""

    def __init__(self, inner, result: SearchResult, calls: int):
        self._inner = inner
        self._result = result
        self.prefetch_calls = calls

    def search(self, item):
        return self._result

    def __getattr__(self, name):
        return getattr(self._inner, name)


def scan_watch(watch: ItemConfig, source, store, now: datetime, currency: str, marketplace: str = "") -> list[ModelScan]:
    """One scan of a watch with ticked models. A failed breakdown or model search never stops
    the rest: the breakdown keeps its last good result, and each model stands alone."""
    calls0 = getattr(source, "calls", 0)
    note = None
    if not by_title(watch) and hasattr(source, "discover") and discovery_due(store, watch, now):
        try:
            save_discovery(store, watch, discover(watch, source, watch.model_category_id), now)
        except Exception as exc:  # optional: the ticked models scan either way
            store.discovery_failed(watch.key, now, str(exc))
            note = f"model breakdown failed, scanning the last known models: {exc}"
    extra_calls = getattr(source, "calls", 0) - calls0

    subs = sub_items(watch)
    results: dict[str, tuple[SearchResult, int]] = {}
    out: dict[str, ModelScan] = {}
    for sub in subs:
        before = getattr(source, "calls", 0)
        try:
            results[sub.key] = (source.search(sub), getattr(source, "calls", 0) - before)
        except (EbayError, OSError) as exc:
            store.record_error(sub.key, now, str(exc), getattr(source, "calls", 0) - before)
            out[sub.key] = ModelScan(sub, None, str(exc))

    forced = _owners(watch, results, subs)

    for sub in subs:
        if sub.key not in results:
            continue
        result, calls = results[sub.key]
        calls += extra_calls  # the breakdown counts once, on the first model scanned
        extra_calls = 0
        try:
            rep = run_item(sub, _Prefetched(source, result, calls), store, now, currency, marketplace,
                           force_reasons=forced.get(sub.key, {}))
        except (EbayError, OSError) as exc:
            store.record_error(sub.key, now, str(exc))
            out[sub.key] = ModelScan(sub, None, str(exc))
            continue
        if note:
            rep.warnings.append(note)
        out[sub.key] = ModelScan(sub, rep)
    return [out[s.key] for s in subs]


def scan_any(item: ItemConfig, source, store, now: datetime, currency: str, marketplace: str = "") -> list[ModelScan]:
    """Scan a watch: per model when it tracks models, otherwise exactly as before."""
    if tracking(item):
        return scan_watch(item, source, store, now, currency, marketplace)
    return [ModelScan(item, run_item(item, source, store, now, currency, marketplace))]

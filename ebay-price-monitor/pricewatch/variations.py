"""Price multi-option listings by the option you want.

eBay search shows one price for a listing with options (storage, color, size): the cheapest option's.
That price says nothing about the option you watch. Here each such listing gets its options looked
up (eBay's getItemsByItemGroup, 1 API call), and the cheapest in-stock option that passes your
filters becomes the listing's price. The listing keeps its id, so its history stays one line.
Lookups are reused for a few hours, and redone early when the price search shows changes.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

from .listing import Listing, ListingFilter, normalize

CACHE_HOURS = 6
MAX_LOOKUPS = 30  # new lookups per item per scan; the rest wait for the next scan

SOLD_OUT = {"OUT_OF_STOCK"}


def group_id(raw: dict) -> str | None:
    href = raw.get("itemGroupHref") or ""
    if href:
        gid = (parse_qs(urlparse(href).query).get("item_group_id") or [None])[0]
        if gid:
            return gid
    m = re.match(r"v1\|(\d+)\|", raw.get("itemId") or "")
    return m.group(1) if m else None


def _aspects(raw: dict) -> dict[str, str]:
    return {a.get("name", ""): str(a.get("value", "")) for a in raw.get("localizedAspects") or [] if a.get("name")}


def _sold_out(raw: dict) -> bool:
    est = raw.get("estimatedAvailabilities") or []
    statuses = {e.get("estimatedAvailabilityStatus") for e in est} - {None}
    qtys = [e["estimatedAvailableQuantity"] for e in est if isinstance(e.get("estimatedAvailableQuantity"), int)]
    return bool(statuses and statuses <= SOLD_OUT) or bool(qtys and max(qtys) <= 0)


def option_labels(variants: list[dict]) -> list[str]:
    """'Storage: 512GB, Color: White' per variant, using only the aspects that differ between options."""
    asp = [_aspects(v) for v in variants]
    names: list[str] = []
    for a in asp:
        for n in a:
            if n not in names:
                names.append(n)
    differing = [n for n in names if len({a.get(n) for a in asp}) > 1]
    return [", ".join(f"{n}: {a[n]}" for n in differing if n in a) for a in asp]


def pick(group: Listing, variants: list[dict], flt: ListingFilter, include_shipping: bool) -> tuple[Listing | None, str]:
    """(the listing priced as its best matching option, note). None when no option fits."""
    labels = option_labels(variants)  # what differs, for titles
    details = [", ".join(f"{n}: {v}" for n, v in _aspects(raw).items()) for raw in variants]  # everything
    titles = [str(raw.get("title") or "") for raw in variants]
    if not any(labels) and len(set(titles)) > 1:  # no details, but each option has its own title
        labels, details = titles, titles
    if len(variants) == 1:  # nothing to tell apart: the one option's details are all its own
        labels = details
    every = " | ".join(l for l in labels if l)  # what tells the options apart, for filters
    if len(variants) > 1 and not any(labels):
        # options with no details that differ: picking one would just pick the cheapest
        return None, "multi-option listing whose options eBay does not describe"
    best: Listing | None = None
    sold_out = 0
    for raw, label, detail in zip(variants, labels, details):
        v = normalize(raw, include_shipping=include_shipping)
        if v is None:
            continue
        if _sold_out(raw):
            sold_out += 1
            continue
        if v.shipping is None and group.shipping is not None:  # some lookups omit shipping
            total = v.price + group.shipping if include_shipping else v.price
            v = replace(v, shipping=group.shipping, total=round(total, 2))
        title = f"{group.title} [{label}]" if label else group.title
        cand = replace(v, item_id=group.item_id, title=title, url=v.url or group.url,
                       image_url=v.image_url or group.image_url,
                       seller_score=v.seller_score if v.seller_score is not None else group.seller_score,
                       seller_pct=v.seller_pct if v.seller_pct is not None else group.seller_pct,
                       condition=v.condition or group.condition, is_variation_group=False,
                       variant_id=v.item_id, variant_label=label, variant_aspects=detail, variant_options=every)
        if flt.reject_reason(cand):
            continue
        if best is None or cand.total < best.total:
            best = cand
    if best:
        return best, ""
    if variants and sold_out == len(variants):
        return None, "every option is sold out"
    shown = ", ".join(l for l in labels[:4] if l) or (details[0] if details else "") or "no option details"
    more = f" and {len(labels) - 4} more" if len(labels) > 4 else ""
    return None, f"no option matches your filters (options: {shown}{more})"


def lookup(gid: str, shown_total: float, source, store, now: datetime) -> tuple[list[dict], bool]:
    """A group's options, from the cache when fresh. Returns (options, whether eBay was called).
    A failed lookup is remembered for an hour (as no options) so a gone listing does not cost a
    call every scan. Raises on failure."""
    cached = store.variation_cache_get(gid)
    if cached and cached["ts"] >= now - timedelta(hours=CACHE_HOURS) and (
            not cached["variants"] or abs((cached["shown_total"] or 0) - shown_total) < 0.005):
        return cached["variants"], False
    try:
        variants = source.variations(gid)
    except Exception:
        store.variation_cache_put(gid, now - timedelta(hours=CACHE_HOURS - 1), shown_total, [])
        raise
    store.variation_cache_put(gid, now, shown_total, variants)
    return variants, True


def resolve(seen: dict[str, Listing], raws: dict[str, dict], flt: ListingFilter, source, store, now: datetime,
            include_shipping: bool, max_lookups: int = MAX_LOOKUPS) -> int:
    """Replace each multi-option listing in `seen` with its best matching option, in place.
    Listings that stay unresolved get a note saying why. Returns how many lookups hit eBay."""
    lookups = 0
    for iid, group in list(seen.items()):
        if not group.is_variation_group:
            continue
        gid = group_id(raws.get(iid) or {})
        if not gid:
            seen[iid] = replace(group, group_note="multi-option listing without a group id")
            continue
        cached = store.variation_cache_get(gid)
        if lookups >= max_lookups and not cached:
            seen[iid] = replace(group, group_note=f"multi-option listing, options not looked up yet ({max_lookups} per scan)")
            continue
        try:
            variants, fetched = lookup(gid, group.total, source, store, now)
        except Exception as exc:  # one failed lookup must not stop the scan
            lookups += 1
            seen[iid] = replace(group, group_note=f"multi-option listing, option lookup failed: {exc}"[:200])
            continue
        lookups += int(fetched)
        if not variants:
            seen[iid] = replace(group, group_note="multi-option listing, eBay returned no options")
            continue
        best, note = pick(group, variants, flt, include_shipping)
        seen[iid] = best if best else replace(group, group_note=note)
    return lookups


def dumps(variants: list[dict]) -> str:
    """Keep only the fields pricing needs, so the cache stays small."""
    keep = ("itemId", "title", "price", "shippingOptions", "localizedAspects", "estimatedAvailabilities",
            "condition", "conditionId", "itemWebUrl", "image", "seller", "buyingOptions")
    return json.dumps([{k: v[k] for k in keep if k in v} for v in variants])

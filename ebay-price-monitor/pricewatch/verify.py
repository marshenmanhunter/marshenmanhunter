"""Check the listings that matter against eBay itself, not only against search results.

Search results are a summary. They can show a sold-out listing, a listing that already ended, or
one option of a multi-option listing (often the cheapest) without saying it belongs to a group.
Those land at the cheap end of the list, which is exactly where deals and the price stats look.

So before any stats, the cheapest listings and everything well below the median get looked up
with eBay's item lookup (20 per API call). Sold-out and ended listings move to the filtered list.
Listings that turn out to be one option of a group get priced at the option you watch, or move
to the filtered list when no option fits. Results are reused for STOCK_CACHE_HOURS.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from .listing import Listing, ListingFilter
from .stats import percentile

CHEAPEST = 20  # always verify this many of the cheapest clean listings
BELOW_MEDIAN = 0.10  # and everything at least this far below the median of clean listings
MAX_PER_SCAN = 80  # listings verified per item per scan (4 API calls when nothing is cached)
STOCK_CACHE_HOURS = 2
# Keys without the batch permission check one listing per call, so check fewer and reuse longer
SINGLE_MAX_PER_SCAN = 25
SINGLE_CACHE_HOURS = 6


def _batch(source) -> bool:
    return getattr(source, "stock_batch", True)

OUT_OF_STOCK = "out of stock"
ENDED = "listing ended"


def lookup_id(listing: Listing) -> str:
    """The id whose stock counts: the chosen option's for a multi-option listing."""
    return listing.variant_id or listing.item_id


def legacy_id(item_id: str) -> str | None:
    m = re.match(r"v1\|(\d+)\|", item_id or "")
    return m.group(1) if m else None


def targets(kept: list[Listing], done: set[str]) -> list[Listing]:
    """Listings worth verifying that are not verified yet, cheapest first."""
    ordered = sorted(kept, key=lambda l: l.total)
    if not ordered:
        return []
    line = percentile([l.total for l in ordered], 0.5) * (1 - BELOW_MEDIAN)
    want = ordered[:CHEAPEST] + [l for l in ordered[CHEAPEST:] if l.total <= line]
    return [l for l in want if l.item_id not in done]


DUPLICATE = "same option as another listing in these results"


def dedupe(rep) -> None:
    """Search can return one multi-option listing twice (as the group and as one of its options).
    Once both are priced by the same option they are one listing: keep the first, so it counts once
    in the stats and alerts once."""
    seen: set[str] = set()
    kept, dupes = [], []
    for l in rep.kept:
        key = lookup_id(l)
        if key in seen:
            dupes.append((l, DUPLICATE))
        else:
            seen.add(key)
            kept.append(l)
    if dupes:
        rep.kept = kept
        rep.excluded.extend(dupes)


def run(rep, source, store, item, flt: ListingFilter, now: datetime) -> None:
    """Verify in rounds: removing a sold-out listing brings the next cheapest into view."""
    if not hasattr(source, "availability") or not (item.check_stock or item.check_variations):
        return
    for _ in range(4):
        room = (MAX_PER_SCAN if _batch(source) else SINGLE_MAX_PER_SCAN) - len(rep.verified)
        todo = targets(rep.kept, rep.verified)[:max(0, room)]
        if not todo or not check(rep, source, store, item, flt, now, todo):
            break


def check(rep, source, store, item, flt: ListingFilter, now: datetime, todo: list[Listing]) -> bool:
    """Verify `todo`. Returns False when the lookup failed (stop trying this scan)."""
    by_id = {lookup_id(l): l for l in todo}
    hours = STOCK_CACHE_HOURS if _batch(source) else SINGLE_CACHE_HOURS
    info = store.stock_cache_get(list(by_id), now - timedelta(hours=hours))
    need = [k for k in by_id if k not in info]
    ok = True
    if need:
        try:
            fresh = source.availability(need)
        except Exception as exc:  # never let a failed check block the scan or a real deal
            rep.warnings.append(f"stock check failed, cheap listings were not verified: {exc}"[:300])
            fresh, ok = {}, False
        if ok:
            got = {k: fresh[k] for k in need if k in fresh}  # ids left out were not checked
            store.stock_cache_put(got, now)
            info.update(got)
    replace_at = {l.item_id: i for i, l in enumerate(rep.kept)}
    drop: dict[str, str] = {}
    for key, listing in by_id.items():
        rep.verified.add(listing.item_id)
        i = info.get(key)
        if i is None:  # lookup failed
            continue
        if item.check_stock and i.get("ended"):
            drop[listing.item_id] = ENDED
        elif item.check_stock and i.get("status") == "OUT_OF_STOCK":
            drop[listing.item_id] = OUT_OF_STOCK
        elif item.check_variations and not listing.variant_id and (i.get("group_id") or i.get("missing")):
            # one option of a group in disguise, or a group eBay will not describe as one item
            gid = i.get("group_id") or legacy_id(listing.item_id)
            new, note = _as_group(listing, gid, source, store, flt, item, now, rep, missing=bool(i.get("missing")))
            if new is not None:
                rep.kept[replace_at[listing.item_id]] = new
                rep.priced_by_option += 1
                rep.verified.add(new.item_id)
            elif note:
                drop[listing.item_id] = note
        elif i.get("status") == "LIMITED_STOCK" and i.get("qty"):
            rep.stock[listing.item_id] = i
    if drop:
        pairs = [(l, drop[l.item_id]) for l in rep.kept if l.item_id in drop]
        rep.kept = [l for l in rep.kept if l.item_id not in drop]
        rep.excluded.extend(pairs)
        rep.unbuyable += sum(1 for _, r in pairs if r in (OUT_OF_STOCK, ENDED))
    return ok


LOOKUP_FAILED = "multi-option listing, option lookup failed"


def _as_group(listing: Listing, gid: str | None, source, store, flt, item, now, rep,
              missing: bool = False) -> tuple[Listing | None, str]:
    """(priced listing, "") when it is a group with a matching option; (None, note) when it is a group
    without one, or its options could not be read; (None, "") when eBay says it is a plain listing.

    `missing` means eBay had no single-item record for the id. Such an id is only buyable as part
    of a group, so no options, or only one, means we cannot tell what its price buys: reject it."""
    from . import variations

    if not gid or not hasattr(source, "variations"):
        return None, ""
    try:
        variants, fetched = variations.lookup(gid, listing.total, source, store, now)
    except Exception:
        rep.option_lookups += 1
        return None, LOOKUP_FAILED
    rep.option_lookups += int(fetched)
    if not variants:
        # nothing back, or a failure remembered from an earlier scan: the shown price stays unexplained
        return None, LOOKUP_FAILED
    if missing and len(variants) < 2:
        return None, LOOKUP_FAILED
    if len(variants) == 1 and variants[0].get("itemId") == listing.item_id:
        return None, ""  # a plain listing: eBay's only "option" is the listing itself
    best, note = variations.pick(listing, variants, flt, item.include_shipping)
    return (best, "") if best else (None, note)

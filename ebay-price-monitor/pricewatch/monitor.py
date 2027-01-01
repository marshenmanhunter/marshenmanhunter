"""One scan of one item: fetch, clean, measure, store, and flag outliers."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from .config import ItemConfig
from .ebay import SearchResult
from .listing import Listing, ListingFilter, normalize, reason_key
from .stats import Summary, robust_z, summarize
from . import budget, variations, verify
from .store import GONE_SEARCH_CHANGED, Store


STOCK_CHECK_MAX = 40  # deal candidates checked per scan: at most 2 extra API calls

OUT_OF_STOCK = "out of stock"
ENDED = "listing ended"


class Source(Protocol):
    def search(self, item: ItemConfig) -> SearchResult: ...


@dataclass
class Candidate:
    listing: Listing
    kind: str  # "deal" or "suspicious"
    pct_below: float
    z: float
    baseline: float
    baseline_label: str
    flags: list[str] = field(default_factory=list)


@dataclass
class ItemReport:
    item: ItemConfig
    ts: datetime
    total_available: int = 0
    fetched: int = 0
    complete: bool = True
    asking: Summary | None = None
    sold: Summary | None = None
    baseline_label: str | None = None
    learning: bool = False  # True while alerts wait for enough likely-sold data
    kept: list[Listing] = field(default_factory=list)
    excluded: list[tuple[Listing, str]] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    new_alerts: list[Candidate] = field(default_factory=list)
    gone_now: int = 0
    price_changes: int = 0
    filtered_now: int = 0
    search_changed: bool = False
    api_calls: int | None = None
    duration_s: float = 0.0
    run_id: int | None = None
    unbuyable: int = 0  # cheap listings skipped because they are sold out or ended
    option_lookups: int = 0  # multi-option listings looked up on eBay this scan
    priced_by_option: int = 0  # multi-option listings priced by the option you want
    verified: set = field(default_factory=set)  # listings checked against eBay this scan
    stock: dict = field(default_factory=dict)  # item_id -> stock info for low-stock listings
    warnings: list[str] = field(default_factory=list)


def choose_baseline(
    item: ItemConfig, asking: Summary | None, sold: Summary | None
) -> tuple[Summary | None, str, bool]:
    """Pick the price outliers are measured against. Returns (summary, label, alerts_allowed).

    Asking prices run high because overpriced listings sit unsold and pile up. So by default
    alerts wait for the likely-sold baseline. baseline: asking skips the wait.
    """
    if item.baseline == "asking":
        return asking, "asking median", asking is not None
    if sold is not None and sold.n >= item.sold_min_sample:
        return sold, "likely-sold median", True
    return asking, "asking median", False


def classify(listing: Listing, base: Summary, label: str, item: ItemConfig) -> Candidate | None:
    if base.median <= 0:
        return None
    pct = 1 - listing.total / base.median
    if pct < item.deal_pct:
        return None
    z = robust_z(listing.total, base)
    if z < item.deal_min_z:
        return None

    warn = []
    if pct >= item.suspicious_pct:
        warn.append(f"{pct:.0%} below market is too good to be true")
    if listing.seller_score is not None and listing.seller_score < item.min_seller_score:
        warn.append(f"seller has {listing.seller_score} feedback")
    if listing.seller_pct is not None and listing.seller_pct < item.min_seller_pct:
        warn.append(f"seller positive feedback {listing.seller_pct:g}%")
    if "FIXED_PRICE" not in listing.buying_options and "AUCTION" in listing.buying_options:
        warn.append("auction: current bid, final price will be higher")
    kind = "suspicious" if warn else "deal"

    flags = list(warn)
    if item.include_shipping and listing.shipping is None:
        flags.append("shipping not included (calculated at checkout)")
    return Candidate(listing, kind, pct, z, base.median, label, flags)


def _drop_unbuyable(rep: "ItemReport", source, store: Store, item: ItemConfig, now: datetime) -> None:
    """Search can return sold-out listings. Check stock on deal candidates and move the ones you
    cannot buy to the filtered list, so they never alert and never count as sales."""
    for c in rep.candidates:  # stock already known from verification
        info = rep.stock.get(c.listing.item_id)
        if info and info.get("qty"):
            c.flags.append(f"only {info['qty']} left")
    todo = [c for c in rep.candidates[:STOCK_CHECK_MAX] if c.listing.item_id not in rep.verified]
    if not todo:
        return
    lookup = {c.listing.variant_id or c.listing.item_id: c.listing.item_id for c in todo}
    ids = list(lookup.values())
    try:
        found = source.availability(list(lookup))
        stock = {lookup.get(k, k): v for k, v in found.items()}  # a chosen option's stock counts for its listing
    except Exception as exc:  # a failed check must never block a real deal alert
        rep.warnings.append(f"stock check failed, deals were not checked for stock: {exc}")
        return
    bad: dict[str, str] = {}
    for iid in ids:
        info = stock.get(iid)
        if not info:
            continue
        if info.get("ended"):
            bad[iid] = ENDED
        elif info.get("status") == "OUT_OF_STOCK":
            bad[iid] = OUT_OF_STOCK
    for c in todo:
        info = stock.get(c.listing.item_id) or {}
        if c.listing.item_id not in bad and info.get("status") == "LIMITED_STOCK" and info.get("qty"):
            c.flags.append(f"only {info['qty']} left")
    if not bad:
        return
    pairs = [(c.listing, bad[c.listing.item_id]) for c in rep.candidates if c.listing.item_id in bad]
    rep.candidates = [c for c in rep.candidates if c.listing.item_id not in bad]
    rep.kept = [l for l in rep.kept if l.item_id not in bad]
    rep.excluded.extend(pairs)
    rep.unbuyable += len(pairs)
    store.mark_filtered(item.key, pairs, now)  # a sold-out listing that later vanishes is not a sale we saw
    store.upsert_excluded(item.key, pairs, now)
    rep.warnings.append(f"skipped {len(pairs)} cheap listing(s) that are sold out or ended.")


def run_item(
    item: ItemConfig, source: Source, store: Store, now: datetime, currency: str, marketplace: str = "",
    force_reasons: dict[str, str] | None = None,
) -> ItemReport:
    """`force_reasons` filters listings out before the usual checks: {item_id: reason}. Model
    tracking uses it for listings that more than one model returned."""
    started = time.monotonic()
    calls_before = getattr(source, "calls", None)
    force_reasons = force_reasons or {}
    rep = ItemReport(item=item, ts=now)
    result = source.search(item)
    rep.total_available = result.total
    rep.complete = result.complete

    main_ids = {raw.get("itemId") for raw in result.main}
    seen: dict[str, Listing] = {}
    raws: dict[str, dict] = {}
    for raw in result.main + result.extra:
        listing = normalize(raw, include_shipping=item.include_shipping)
        if listing and listing.item_id not in seen:
            seen[listing.item_id] = listing
            raws[listing.item_id] = raw
    rep.fetched = len(seen)

    flt = ListingFilter(item.require_words, item.all_excludes(), currency, item.min_price, item.max_price)
    if item.check_variations and hasattr(source, "variations"):
        forced = {iid: seen.pop(iid) for iid in list(seen) if iid in force_reasons}  # no lookups for these
        rep.option_lookups = variations.resolve(seen, raws, flt, source, store, now, item.include_shipping)
        seen.update(forced)
        rep.priced_by_option = sum(1 for l in seen.values() if l.variant_id)
    for listing in seen.values():
        reason = force_reasons.get(listing.item_id) or flt.reject_reason(listing)
        if reason:
            rep.excluded.append((listing, reason))
        else:
            rep.kept.append(listing)

    # the cheap end of search results hides sold-out listings and options in disguise: check them
    verify.run(rep, source, store, item, flt, now)
    verify.dedupe(rep)

    sample = [l for l in rep.kept if l.item_id in main_ids]
    if len(sample) >= item.min_sample:
        rep.asking = summarize([l.total for l in sample])
    else:
        rep.warnings.append(
            f"only {len(sample)} clean listings (min_sample={item.min_sample}). "
            "Stats skipped. Loosen filters or broaden the query."
        )
    if not result.complete:
        if result.total > budget.MAX_PAGES * budget.PAGE_SIZE:
            why = "eBay returns at most 10,000 listings per search"
        else:
            why = (f"the daily API budget limits this search to {item.max_pages} "
                   f"{'page' if item.max_pages == 1 else 'pages'} a scan")
        rep.warnings.append(
            f"{result.total} listings match but only {len(main_ids)} were fetched: {why}. "
            "Stats use a sample and sold tracking is paused. Test search (Edit) shows what to filter out."
        )

    sig = item.search_signature(marketplace)
    prev_sig = store.last_search_sig(item.key)
    rep.search_changed = prev_sig is not None and prev_sig != sig

    rep.price_changes = store.upsert_listings(item.key, sample, now)
    rep.filtered_now = store.mark_filtered(item.key, rep.excluded, now)
    store.upsert_excluded(item.key, rep.excluded, now)
    if rep.search_changed:
        dropped = store.mark_gone(item.key, main_ids, now, reason=GONE_SEARCH_CHANGED)
        msg = (f"search settings changed. {dropped} tracked listings no longer match and were "
               "dropped without counting as sold.")
        rep.warnings.append(msg)
        store.add_event(item.key, "search_changed", msg, now)
    elif result.complete:
        rep.gone_now = store.mark_gone(item.key, main_ids, now)

    sold_prices = store.gone_totals(item.key, since=now - timedelta(days=item.sold_window_days))
    rep.sold = summarize(sold_prices)

    base, label, alerts_ok = choose_baseline(item, rep.asking, rep.sold)
    if base is not None:
        rep.baseline_label = label
        rep.learning = not alerts_ok
        if rep.learning:
            n = rep.sold.n if rep.sold else 0
            rep.warnings.append(
                f"learning: likely-sold baseline has {n}/{item.sold_min_sample} listings. "
                "Outliers below are shown but not alerted. Set baseline: asking to alert now."
            )
        for listing in rep.kept:
            cand = classify(listing, base, label, item)
            if cand:
                rep.candidates.append(cand)
        rep.candidates.sort(key=lambda c: c.pct_below, reverse=True)
        if rep.candidates and item.check_stock and hasattr(source, "availability"):
            _drop_unbuyable(rep, source, store, item, now)
        if alerts_ok:
            for cand in rep.candidates:
                if store.should_alert(item.key, cand.listing.item_id, cand.kind, cand.listing.total, now):
                    rep.new_alerts.append(cand)

    if calls_before is not None:  # plus the search itself when it ran before this (model tracking)
        rep.api_calls = getattr(source, "calls", 0) - calls_before + getattr(source, "prefetch_calls", 0)
    rep.duration_s = round(time.monotonic() - started, 2)
    s = rep.sold
    reasons: dict[str, int] = {}
    for _, r in rep.excluded:
        reasons[reason_key(r)] = reasons.get(reason_key(r), 0) + 1
    rep.run_id = store.record_run(
        item.key, now, result.total, len(sample), result.complete, rep.asking,
        fetched=rep.fetched, kept=len(rep.kept), excluded=len(rep.excluded), gone_now=rep.gone_now,
        sold_n=s.n if s else 0, sold_median=s.median if s else None,
        sold_p25=s.p25 if s else None, sold_p75=s.p75 if s else None,
        baseline_label=rep.baseline_label, learning=int(rep.learning),
        outliers=len(rep.candidates), new_alerts=len(rep.new_alerts), api_calls=rep.api_calls,
        duration_s=rep.duration_s, warnings=rep.warnings, excluded_reasons=reasons, search_sig=sig,
        search_calls=result.calls,
    )
    alerted = {c.listing.item_id for c in rep.new_alerts}
    store.record_candidates(rep.run_id, item.key, rep.candidates, alerted)
    for cand in rep.new_alerts:
        store.log_alert(item.key, cand, now)
    store.save_item_meta(item.key, item.name, asdict(item), now)
    return rep

"""Turn raw eBay Browse API item summaries into clean Listing objects and filter out junk."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

FOR_PARTS_CONDITION_ID = 7000
SIZE_WORD = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-z]{0,4})$")  # 512, 1tb, 256 gb, 6.5in


BYTE_UNITS = {"kb", "mb", "gb", "tb"}


def _has_word(text: str, word: str) -> bool:
    """Is `word` in `text`? Sizes match whole: "32gb" matches "32GB=2x16GB" and "32 GB", not "132GB"
    or "8GB"; "512" matches "512GB", not "5120"."""
    m = SIZE_WORD.match(word.strip())
    if m:
        num, unit = m.groups()
        tail = rf"\s*{re.escape(unit)}(?![a-z])" if unit else r"(?![\d.])"
        return re.search(rf"(?<![\d.]){re.escape(num)}{tail}", text) is not None
    return word in text or word.replace(" ", "") in text.replace(" ", "")


def _picks_option(word: str, labels: str) -> bool:
    """Does `word` choose between options? Yes when an option names it, or when it is a size and
    the options differ by sizes of that unit (so "512gb" picks even when the 512GB option is gone)."""
    if _has_word(labels, word):
        return True
    m = SIZE_WORD.match(word.strip())
    if not m:
        return False
    unit = m.group(2)
    if unit:
        units = "(?:kb|mb|gb|tb)" if unit in BYTE_UNITS else re.escape(unit)  # "1tb" vs options in GB
        return re.search(rf"\d\s*{units}(?![a-z])", labels) is not None
    return re.search(r"\d", labels) is not None


@dataclass
class Listing:
    item_id: str
    title: str
    url: str
    price: float
    shipping: float | None
    total: float
    currency: str
    condition: str = ""
    condition_id: int | None = None
    buying_options: list[str] = field(default_factory=list)
    seller_score: int | None = None
    seller_pct: float | None = None
    is_variation_group: bool = False
    image_url: str | None = None
    variant_id: str | None = None  # the option this price comes from, for multi-option listings
    variant_label: str | None = None  # e.g. "Storage: 512GB, Color: White"
    variant_aspects: str | None = None  # all details of the chosen option ("Brand: Valve, Storage: 512GB, ...")
    variant_options: str | None = None  # what differs, for every option ("Storage: 64GB | Storage: 512GB")
    group_note: str | None = None  # why a multi-option listing could not be priced


def _money(obj: Any) -> float | None:
    if not isinstance(obj, dict) or obj.get("value") in (None, ""):
        return None
    try:
        return float(obj["value"])
    except (TypeError, ValueError):
        return None


def _int(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _float(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def normalize(raw: dict[str, Any], include_shipping: bool = True) -> Listing | None:
    """Return a Listing, or None when the summary has no usable price."""
    item_id = raw.get("itemId")
    price_obj = raw.get("price") or raw.get("currentBidPrice")
    price = _money(price_obj)
    if not item_id or price is None:
        return None

    costs = [
        c
        for c in (_money(opt.get("shippingCost")) for opt in raw.get("shippingOptions") or [])
        if c is not None
    ]
    shipping = min(costs) if costs else None
    total = price + (shipping or 0.0) if include_shipping else price

    seller = raw.get("seller") or {}
    image = (raw.get("image") or {}).get("imageUrl") or next(
        (t.get("imageUrl") for t in raw.get("thumbnailImages") or [] if t.get("imageUrl")), None
    )
    return Listing(
        item_id=item_id,
        title=raw.get("title", ""),
        url=raw.get("itemWebUrl", ""),
        price=price,
        shipping=shipping,
        total=round(total, 2),
        currency=(price_obj or {}).get("currency", ""),
        condition=raw.get("condition", ""),
        condition_id=_int(raw.get("conditionId")),
        buying_options=list(raw.get("buyingOptions") or []),
        seller_score=_int(seller.get("feedbackScore")),
        seller_pct=_float(seller.get("feedbackPercentage")),
        # A group marker, or an id that names one option ("v1|<listing>|<option>", option not 0)
        is_variation_group=bool(raw.get("itemGroupType") or raw.get("itemGroupHref") or _is_option_id(item_id)),
        image_url=image,
    )


def reason_key(reason: str) -> str:
    """Group reasons for counting: 'no option matches your filters (options: ...)' counts as one kind."""
    if reason.startswith("multi-option listing, option lookup failed"):
        return "multi-option listing, option lookup failed"
    return reason.split(" (options:", 1)[0]


def _is_option_id(item_id: str) -> bool:
    parts = (item_id or "").split("|")
    return len(parts) == 3 and parts[2] not in ("", "0")


def _clean(text: str) -> str:
    return text.lower().replace("'", "").replace("’", "")


def _phrase_regex(phrase: str) -> re.Pattern[str]:
    parts = [re.escape(p) for p in _clean(phrase).split()]
    return re.compile(r"(?<![a-z0-9])" + r"[\s\-_/]+".join(parts) + r"(?![a-z0-9])")


class ListingFilter:
    """Decides which listings count as the real item. Returns a reason string for rejects."""

    def __init__(
        self,
        require_words: list[str],
        exclude_words: list[str],
        currency: str,
        min_price: float | None = None,
        max_price: float | None = None,
    ):
        self.require = [_clean(w) for w in require_words]
        self.exclude = [(w, _phrase_regex(w)) for w in exclude_words]
        self.currency = currency
        self.min_price = min_price
        self.max_price = max_price

    def reject_reason(self, listing: Listing, option_label: str | None = None, all_options: str | None = None) -> str | None:
        """For one option of a multi-option listing, pass its label and every option's labels. A
        required or excluded word that names an option (say "512" or "1TB") is then checked against
        that option alone, since the listing title often names every option."""
        if listing.currency and self.currency and listing.currency != self.currency:
            return f"currency {listing.currency}"
        if listing.condition_id == FOR_PARTS_CONDITION_ID:
            return "condition: for parts"
        if listing.is_variation_group:
            return listing.group_note or "multi-option listing (shown price is the cheapest option)"
        title = _clean(listing.title)
        # For one option of a multi-option listing: `labels` holds what differs between the options
        # ("Capacity: 8GB | Capacity: 16GB | Capacity: 32GB"), `own` this option's part of it, and
        # `own_all` every detail of this option, shared ones included.
        labels = _clean(all_options if all_options is not None else (listing.variant_options or ""))
        own = _clean(option_label if option_label is not None else (listing.variant_label or ""))
        own_all = _clean(listing.variant_aspects or "")
        for word in self.require:
            # A word that picks between options must be in this option's own part. Details every
            # option shares often list every size ("Capacity: 8GB 16GB 32GB"), so they cannot count.
            if labels and _picks_option(word, labels):
                if not _has_word(own, word):
                    return f"option is not '{word}'"
            elif word not in title and not (own_all and _has_word(own_all, word)):
                return f"missing '{word}'"
        for word, rx in self.exclude:
            if labels and (rx.search(labels) or _picks_option(_clean(word), labels)):
                if rx.search(own) or rx.search(own.replace(" ", "")):
                    return f"option is '{word}'"
            elif rx.search(title):
                return f"title has '{word}'"
        if self.min_price is not None and listing.total < self.min_price:
            return f"below min_price {self.min_price}"
        if self.max_price is not None and listing.total > self.max_price:
            return f"above max_price {self.max_price}"
        return None

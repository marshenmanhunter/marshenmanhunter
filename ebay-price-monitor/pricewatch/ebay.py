"""Minimal client for the official eBay Browse API (active listings only)."""

from __future__ import annotations

import base64
import time
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import requests

from .config import AppConfig, ItemConfig

PAGE_SIZE = 200  # Browse API maximum
MAX_OFFSET = 9_800  # Browse API caps offset + limit at 10,000
REFINEMENT_GROUPS = "MATCHING_ITEMS,CATEGORY_REFINEMENTS,CONDITION_REFINEMENTS,BUYING_OPTION_REFINEMENTS"
SCOPE = "https://api.ebay.com/oauth/api_scope"
SINGLE_LOOKUP_LIMIT = 25  # one-at-a-time stock lookups per call to availability()
# Keys that eBay refused the batch item lookup for (it needs the buy.item.bulk permission, which new
# keys lack). Remembered while the app runs so each scan does not waste a call finding out again.
_BULK_DENIED: set[str] = set()
RETRY_STATUS = {429, 500, 502, 503, 504}


class EbayError(RuntimeError):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


class EbayAuthError(EbayError):
    pass


AUTH_HELP = """eBay rejected your keys (invalid_client). The usual causes, most common first:
  1. Production keyset still disabled. eBay switches it on only after the Marketplace
     Account Deletion step. On developer.ebay.com > Application Keys, look for a notice
     beside your Production keyset and complete it (the exemption option fits this tool).
  2. Wrong value pasted. client_id = App ID (Client ID). client_secret = Cert ID
     (Client Secret). The Dev ID goes nowhere.
  3. Sandbox keys. Copy from the Production column, not Sandbox.
  4. A brand-new or just-enabled keyset. Wait a few minutes and try again."""
CHECK_HINT = 'Run "python -m pricewatch check" to see which keys this tool read and where from.'


@dataclass
class SearchResult:
    total: int
    main: list[dict[str, Any]]  # unbiased sample, used for price stats
    extra: list[dict[str, Any]] = field(default_factory=list)  # cheapest-first page, deal hunting only
    complete: bool = True  # True when `main` holds every matching listing
    calls: int | None = None  # API calls the search made
    refinement: dict[str, Any] | None = None  # eBay's counts by category and condition, when asked for


class EbayClient:
    def __init__(self, cfg: AppConfig, session: requests.Session | None = None):
        if not cfg.client_id or not cfg.client_secret:
            raise EbayError(
                "missing eBay credentials. Set EBAY_CLIENT_ID and EBAY_CLIENT_SECRET,"
                " or ebay.client_id / ebay.client_secret in config.yaml."
            )
        host = "api.sandbox.ebay.com" if cfg.sandbox else "api.ebay.com"
        self.token_url = f"https://{host}/identity/v1/oauth2/token"
        self.search_url = f"https://{host}/buy/browse/v1/item_summary/search"
        self.items_url = f"https://{host}/buy/browse/v1/item/"
        self.cfg = cfg
        self.session = session or requests.Session()
        self._token: str | None = None
        self._token_expiry = 0.0
        self.calls = 0

    # --- auth ---------------------------------------------------------------

    def token(self) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        basic = base64.b64encode(f"{self.cfg.client_id}:{self.cfg.client_secret}".encode()).decode()
        resp = self.session.post(
            self.token_url,
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "client_credentials", "scope": SCOPE},
            timeout=30,
        )
        if resp.status_code == 401 and "invalid_client" in resp.text:
            raise EbayAuthError(f"{AUTH_HELP}\n{CHECK_HINT}")
        if resp.status_code != 200:
            raise EbayError(f"token request failed ({resp.status_code}): {resp.text[:300]}")
        body = resp.json()
        self._token = body["access_token"]
        self._token_expiry = time.time() + int(body.get("expires_in", 7200))
        return self._token

    # --- search -------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.token()}",
            "X-EBAY-C-MARKETPLACE-ID": self.cfg.marketplace,
            "Accept": "application/json",
        }
        if self.cfg.ship_to_country:
            loc = f"country={self.cfg.ship_to_country}"
            if self.cfg.ship_to_zip:
                loc += f",zip={self.cfg.ship_to_zip}"
            h["X-EBAY-C-ENDUSERCTX"] = "contextualLocation=" + quote(loc, safe="")
        return h

    def filter_string(self, item: ItemConfig) -> str:
        parts = []
        if item.buying_options:
            parts.append("buyingOptions:{" + "|".join(item.buying_options) + "}")
        if item.condition_ids:
            parts.append("conditionIds:{" + "|".join(str(c) for c in item.condition_ids) + "}")
        if item.min_price is not None or item.max_price is not None:
            lo = "" if item.min_price is None else f"{item.min_price:g}"
            hi = "" if item.max_price is None else f"{item.max_price:g}"
            parts.append(f"price:[{lo}..{hi}]")
            parts.append(f"priceCurrency:{self.cfg.currency}")
        if item.item_location_country:
            parts.append(f"itemLocationCountry:{item.item_location_country}")
        return ",".join(parts)

    def search_page(self, item: ItemConfig, offset: int = 0, sort: str | None = None,
                    fieldgroups: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"q": item.query, "limit": PAGE_SIZE, "offset": offset}
        if fieldgroups:
            params["fieldgroups"] = fieldgroups
        flt = self.filter_string(item)
        if flt:
            params["filter"] = flt
        if item.category_id:
            params["category_ids"] = str(item.category_id)
        if item.aspect_filter:  # one model of a watch; eBay needs category_ids to match its categoryId
            params["aspect_filter"] = item.aspect_filter
        if sort:
            params["sort"] = sort

        return self._get(self.search_url, params, f"search for '{item.query}'")

    def count(self, item: ItemConfig) -> int:
        """How many listings match this item's search and filters. 1 small API call."""
        params: dict[str, Any] = {"q": item.query, "limit": 1}
        flt = self.filter_string(item)
        if flt:
            params["filter"] = flt
        if item.category_id:
            params["category_ids"] = str(item.category_id)
        if item.aspect_filter:
            params["aspect_filter"] = item.aspect_filter
        return int(self._get(self.search_url, params, f"count for '{item.query}'").get("total") or 0)

    def discover(self, item: ItemConfig, category_id: str | None = None) -> dict[str, Any]:
        """eBay's breakdown of a search by item detail: refinement.dominantCategoryId and
        refinement.aspectDistributions (each value with its listing count). 1 API call."""
        params: dict[str, Any] = {"q": item.query, "limit": 1, "fieldgroups": "MATCHING_ITEMS,ASPECT_REFINEMENTS"}
        flt = self.filter_string(item)
        if flt:
            params["filter"] = flt
        if category_id:
            params["category_ids"] = str(category_id)
        return self._get(self.search_url, params, f"model breakdown for '{item.query}'")

    def _get(self, url: str, params: dict[str, Any], what: str) -> dict[str, Any]:
        for attempt in range(4):
            resp = self.session.get(url, headers=self._headers(), params=params, timeout=30)
            self.calls += 1
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 401 and attempt == 0:
                self._token = None  # expired token, refresh once
                continue
            if resp.status_code in RETRY_STATUS and attempt < 3:
                time.sleep(2 ** (attempt + 1))
                continue
            raise EbayError(f"{what} failed ({resp.status_code}): {resp.text[:300]}", resp.status_code)
        raise EbayError(f"{what} failed after retries")

    def variations(self, group_id: str) -> list[dict[str, Any]]:
        """Every option of a multi-option listing, each with its own price, stock and aspects. 1 API call."""
        data = self._get(self.items_url + "get_items_by_item_group", {"item_group_id": group_id}, "option lookup")
        return data.get("items") or []

    @property
    def stock_batch(self) -> bool:
        """False once eBay has refused these keys the batch lookup; stock is then checked one by one."""
        return self.cfg.client_id not in _BULK_DENIED

    def _items(self, batch: list[str]) -> list[dict[str, Any]]:
        """Look up a batch. If eBay refuses the whole batch over one bad id (an ended listing, or
        the parent of a multi-option listing), split it to find the bad ones and skip only those."""
        try:
            return self._get(self.items_url, {"item_ids": ",".join(batch)}, "stock check").get("items") or []
        except EbayError as exc:
            if exc.status == 403:
                raise
            if exc.status not in (400, 404) or len(batch) == 1:
                if exc.status in (400, 404):
                    return []  # this id has no single-item record; the caller checks for options
                raise
        half = len(batch) // 2
        return self._items(batch[:half]) + self._items(batch[half:])

    def _item(self, item_id: str) -> dict[str, Any] | None:
        """One listing, with the standard permission every key has. None when eBay has no
        single-item record for it (the parent of a multi-option listing, or a removed listing)."""
        try:
            return self._get(self.items_url + quote(item_id, safe=""), {}, "stock check")
        except EbayError as exc:
            if exc.status in (400, 404):
                return None
            raise

    def availability(self, item_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Stock for listings: {item_id: {"status", "qty", "ended", "group_id"}}, or {"missing": True}
        for an id eBay has no single-item record for. Ids left out were not checked.

        Search results can include sold-out listings. eBay's item lookup reports stock as
        IN_STOCK, LIMITED_STOCK or OUT_OF_STOCK, and names the group when the id is one option of a
        multi-option listing. The batch lookup (20 per call) needs a permission new keys lack; when
        eBay refuses it, listings are checked one per call, at most SINGLE_LOOKUP_LIMIT at a time."""
        out: dict[str, dict[str, Any]] = {}
        now = time.time()
        items: list[dict[str, Any]] = []
        asked: list[str] = []
        i = 0
        while self.stock_batch and i < len(item_ids):
            batch = item_ids[i:i + 20]
            try:
                items.extend(self._items(batch))
            except EbayError as exc:
                if exc.status != 403:
                    raise
                _BULK_DENIED.add(self.cfg.client_id)
                break
            asked.extend(batch)
            i += 20
        for iid in item_ids[i:i + SINGLE_LOOKUP_LIMIT] if not self.stock_batch else []:
            it = self._item(iid)
            asked.append(iid)
            if it:
                items.append(it)
        for it in items:
            est = it.get("estimatedAvailabilities") or []
            statuses = {e.get("estimatedAvailabilityStatus") for e in est} - {None}
            qtys = [e["estimatedAvailableQuantity"] for e in est if isinstance(e.get("estimatedAvailableQuantity"), int)]
            ended = False
            end = it.get("itemEndDate")
            if end:
                try:
                    ended = datetime.fromisoformat(end.replace("Z", "+00:00")).timestamp() < now
                except ValueError:
                    pass
            status = "OUT_OF_STOCK" if (statuses and statuses <= {"OUT_OF_STOCK"}) or (qtys and max(qtys) <= 0) else \
                ("LIMITED_STOCK" if "LIMITED_STOCK" in statuses else ("IN_STOCK" if statuses else None))
            group = (it.get("primaryItemGroup") or {}).get("itemGroupId")
            if not group and it.get("itemGroupHref"):
                group = (parse_qs(urlparse(it["itemGroupHref"]).query).get("item_group_id") or [None])[0]
            out[it.get("itemId")] = {"status": status, "qty": max(qtys) if qtys else None, "ended": ended,
                                     "group_id": group}
        for iid in asked:
            out.setdefault(iid, {"missing": True})
        return out

    def search(self, item: ItemConfig, refinements: bool = False) -> SearchResult:
        """Fetch up to item.max_pages pages. With refinements, the first page also brings eBay's
        counts of every matching listing by category, condition and listing type, at no extra call."""
        main: dict[str, dict[str, Any]] = {}
        total = 0
        calls = 0
        refinement = None
        for page in range(item.max_pages):
            offset = page * PAGE_SIZE
            if offset > MAX_OFFSET:
                break
            data = self.search_page(item, offset=offset, fieldgroups=REFINEMENT_GROUPS if refinements and page == 0 else None)
            calls += 1
            if page == 0:
                refinement = data.get("refinement")
            total = int(data.get("total", 0))
            batch = data.get("itemSummaries") or []
            for raw in batch:
                main.setdefault(raw["itemId"], raw)
            if len(batch) < PAGE_SIZE or offset + PAGE_SIZE >= total:
                break

        complete = len(main) >= total
        extra: list[dict[str, Any]] = []
        if not complete:
            # The default sort is a sample. Pull the cheapest page too so no low price slips by.
            extra = self.search_page(item, sort="price").get("itemSummaries") or []
            calls += 1
        return SearchResult(total=total, main=list(main.values()), extra=extra, complete=complete,
                            calls=calls, refinement=refinement if refinements else None)

"""eBay via the official Browse API (free developer keys).

Why the API rather than scraping: it is sanctioned, stable, and lets us ask
for exactly "newly listed, located in the UK" in one call.
"""
from __future__ import annotations

import time
from datetime import datetime

import requests

from ..models import Listing, SiteError
from .base import Site

TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
SCOPE = "https://api.ebay.com/oauth/api_scope"


class EbaySite(Site):
    def __init__(self, name, cfg, state_dir=None):
        super().__init__(name, cfg, state_dir)
        self.token_url = cfg.get("token_url", TOKEN_URL)
        self.search_url = cfg.get("api_url", SEARCH_URL)
        self.marketplace = cfg.get("marketplace", "EBAY_GB")
        self.countries = [str(c).upper() for c in (cfg.get("item_location_countries") or ["GB"])]
        self.buying = cfg.get("buying_options") or ["FIXED_PRICE", "AUCTION"]
        self.limit = int(cfg.get("results_per_query", 50))
        self._token = None
        self._token_expiry = 0.0
        self._http = requests.Session()

    def calls_per_poll(self, n_queries: int) -> int:
        return n_queries * len(self.countries)

    def _get_token(self) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        r = self._http.post(
            self.token_url, auth=(self.cfg["client_id"], self.cfg["client_secret"]),
            data={"grant_type": "client_credentials", "scope": SCOPE}, timeout=20)
        if r.status_code != 200:
            raise SiteError(
                f"eBay refused the API keys (HTTP {r.status_code}). Check EBAY_CLIENT_ID / "
                f"EBAY_CLIENT_SECRET are the *Production* keys and the keyset is enabled. {r.text[:200]}")
        data = r.json()
        self._token = data["access_token"]
        self._token_expiry = time.time() + int(data.get("expires_in", 7200))
        return self._token

    def search(self, query: str) -> list[Listing]:
        out: list[Listing] = []
        for country in self.countries:
            # Without the buyingOptions filter the API returns fixed-price items only.
            filters = [f"itemLocationCountry:{country}",
                       "buyingOptions:{" + "|".join(self.buying) + "}"]
            params = {"q": query, "sort": "newlyListed", "limit": self.limit,
                      "filter": ",".join(filters)}
            if self.cfg.get("category_ids"):
                params["category_ids"] = str(self.cfg["category_ids"])
            r = self._http.get(
                self.search_url, params=params, timeout=25,
                headers={"Authorization": f"Bearer {self._get_token()}",
                         "X-EBAY-C-MARKETPLACE-ID": self.marketplace})
            if r.status_code == 401:
                self._token = None
            if r.status_code != 200:
                raise SiteError(f"eBay search failed (HTTP {r.status_code}): {r.text[:200]}")
            for it in r.json().get("itemSummaries") or []:
                out.append(self._to_listing(it, query))
        return out

    def _to_listing(self, it: dict, query: str) -> Listing:
        price = it.get("price") or it.get("currentBidPrice") or {}
        image = (it.get("image") or {}).get("imageUrl")
        if not image and it.get("thumbnailImages"):
            image = it["thumbnailImages"][0].get("imageUrl")
        listed = None
        if it.get("itemCreationDate"):
            try:
                listed = datetime.fromisoformat(it["itemCreationDate"].replace("Z", "+00:00"))
            except ValueError:
                pass
        seller = it.get("seller") or {}
        extra = {}
        if it.get("condition"):
            extra["Condition"] = it["condition"]
        options = it.get("buyingOptions") or []
        if options:
            extra["Format"] = ", ".join(o.replace("_", " ").title() for o in options)
        if seller.get("username"):
            fb = seller.get("feedbackPercentage")
            extra["Seller"] = seller["username"] + (f" ({fb}%)" if fb else "")
        loc = it.get("itemLocation") or {}
        if loc.get("country"):
            extra["Location"] = loc["country"]
        url = (it.get("itemWebUrl") or "").split("?")[0]
        return Listing(
            site=self.name, item_id=str(it.get("legacyItemId") or it.get("itemId")),
            title=it.get("title", ""), url=url,
            price=float(price["value"]) if price.get("value") else None,
            currency=price.get("currency"), image=image, listed_at=listed,
            query=query, extra=extra)

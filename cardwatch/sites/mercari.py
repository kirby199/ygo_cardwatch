"""Mercari Japan.

Mercari has no public developer API. Its website calls
api.mercari.jp/v2/entities:search and signs every request with a "DPoP" token:
a short JWT signed with a key pair the browser generates for itself. No account
or login is involved, so we do the same thing here. Because it is unofficial it
can change without notice - the watcher alerts you if it starts failing.
"""
from __future__ import annotations

import base64
import json
import time
import uuid
from datetime import datetime, timezone

import requests
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from ..models import Listing, SiteError
from .base import USER_AGENT, Site

API_URL = "https://api.mercari.jp/v2/entities:search"
CONDITIONS = {1: "New / unused", 2: "Like new", 3: "No noticeable damage",
              4: "Some scratches / marks", 5: "Scratched / marked", 6: "Poor"}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_dpop(url: str, method: str, key: ec.EllipticCurvePrivateKey, device_uuid: str) -> str:
    pub = key.public_key().public_numbers()
    header = {"typ": "dpop+jwt", "alg": "ES256",
              "jwk": {"crv": "P-256", "kty": "EC",
                      "x": _b64(pub.x.to_bytes(32, "big")), "y": _b64(pub.y.to_bytes(32, "big"))}}
    payload = {"iat": int(time.time()), "jti": str(uuid.uuid4()),
               "htu": url, "htm": method, "uuid": device_uuid}
    signing_input = (_b64(json.dumps(header, separators=(",", ":")).encode()) + "." +
                     _b64(json.dumps(payload, separators=(",", ":")).encode()))
    r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    return signing_input + "." + _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


class MercariSite(Site):
    def __init__(self, name, cfg, state_dir=None):
        super().__init__(name, cfg, state_dir)
        self.api_url = cfg.get("api_url", API_URL)
        self.page_size = int(cfg.get("results_per_query", 60))
        self.buy_link = cfg.get("buy_link")          # e.g. https://buyee.jp/mercari/item/{id}
        self._key = ec.generate_private_key(ec.SECP256R1())
        self._uuid = str(uuid.uuid4())
        self._http = requests.Session()

    def _body(self, query: str) -> dict:
        return {
            "userId": "", "pageSize": self.page_size, "pageToken": "",
            "searchSessionId": uuid.uuid4().hex, "source": "BaseSerp",
            "indexRouting": "INDEX_ROUTING_UNSPECIFIED", "thumbnailTypes": [],
            "config": {"responseToggles": ["QUERY_SUGGESTION_WEB_1"]},
            "searchCondition": {
                "keyword": query, "excludeKeyword": "",
                "sort": "SORT_CREATED_TIME", "order": "ORDER_DESC",
                "status": ["STATUS_ON_SALE"], "sizeId": [], "categoryId": [], "brandId": [],
                "sellerId": [], "priceMin": 0, "priceMax": 0, "itemConditionId": [],
                "shippingPayerId": [], "shippingFromArea": [], "shippingMethod": [],
                "colorId": [], "hasCoupon": False, "attributes": [], "itemTypes": [],
                "skuIds": [], "shopIds": [], "excludeShippingMethodIds": [],
            },
            "defaultDatasets": ["DATASET_TYPE_MERCARI", "DATASET_TYPE_BEYOND"],   # private sellers + Mercari Shops
            "serviceFrom": "suruga", "withItemBrand": True, "withItemSize": False,
            "withItemPromotions": True, "withItemSizes": True, "withShopname": False,
            "useDynamicAttribute": True, "withSuggestedItems": False,
            "withOfferPricePromotion": True, "withProductSuggest": False,
            "withParentProducts": False, "withProductArticles": False,
            "withSearchConditionId": False, "withAuction": True,
            "laplaceDeviceUuid": uuid.uuid4().hex,
        }

    def search(self, query: str) -> list[Listing]:
        headers = {"DPoP": make_dpop(self.api_url, "POST", self._key, self._uuid),
                   "X-Platform": "web", "User-Agent": USER_AGENT,
                   "Accept": "application/json, text/plain, */*",
                   "Accept-Language": "ja", "Content-Type": "application/json"}
        r = self._http.post(self.api_url, json=self._body(query), headers=headers, timeout=25)
        if r.status_code != 200:
            hint = " (403 usually means this network/IP is blocked by Mercari)" if r.status_code == 403 else ""
            raise SiteError(f"Mercari search failed, HTTP {r.status_code}{hint}: {r.text[:160]}")
        return [self._to_listing(it, query) for it in (r.json().get("items") or []) if it.get("id")]

    def _to_listing(self, it: dict, query: str) -> Listing:
        item_id = str(it["id"])
        is_shop = it.get("itemType") == "ITEM_TYPE_BEYOND"
        url = (f"https://jp.mercari.com/shops/product/{item_id}" if is_shop
               else f"https://jp.mercari.com/item/{item_id}")
        buy = self.buy_link.format(id=item_id) if self.buy_link and not is_shop else None
        listed = None
        try:
            if it.get("created"):
                listed = datetime.fromtimestamp(int(it["created"]), tz=timezone.utc)
        except (ValueError, TypeError):
            pass
        try:
            price = float(it.get("price"))
        except (ValueError, TypeError):
            price = None
        if price is not None and price >= 9_999_999:     # Mercari's "no price" placeholder
            price = None
        extra = {}
        try:
            cond = CONDITIONS.get(int(it.get("itemConditionId") or 0))
            if cond:
                extra["Condition"] = cond
        except (ValueError, TypeError):
            pass
        if is_shop:
            extra["Seller type"] = "Mercari Shops (business)"
        thumbs = it.get("thumbnails") or []
        return Listing(site=self.name, item_id=item_id, title=it.get("name", ""), url=url,
                       price=price, currency="JPY", image=thumbs[0] if thumbs else None,
                       listed_at=listed, buy_url=buy, query=query, extra=extra)

"""Currency conversion, only used to show "≈ £x" and apply price_gbp limits."""
from __future__ import annotations

import json
import logging
from typing import Optional

import requests

log = logging.getLogger("cardwatch.fx")
SYMBOLS = {"GBP": "£", "JPY": "¥", "USD": "$", "EUR": "€", "SGD": "S$", "HKD": "HK$", "MYR": "RM"}


class Fx:
    def __init__(self, settings: dict, store=None):
        # rates are "pounds per 1 unit of currency"
        self.rates = {"GBP": 1.0, **{k.upper(): float(v) for k, v in (settings.get("fx_rates") or {}).items()}}
        if settings.get("fx_auto_update", True) and store is not None:
            self._refresh(store)

    def _refresh(self, store) -> None:
        cached = store.get("fx", max_age_s=12 * 3600)
        if cached:
            self.rates.update(json.loads(cached))
            return
        try:
            r = requests.get("https://open.er-api.com/v6/latest/GBP", timeout=10)
            r.raise_for_status()
            per_gbp = r.json()["rates"]
            live = {cur: 1.0 / v for cur, v in per_gbp.items() if v}
            self.rates.update(live)
            store.put("fx", json.dumps({k: live[k] for k in live if k in SYMBOLS or k in self.rates}))
        except Exception as e:      # never let a rates hiccup stop alerts
            log.debug("fx refresh failed, using rates from config: %s", e)

    def to_gbp(self, amount: Optional[float], currency: Optional[str]) -> Optional[float]:
        if amount is None or not currency:
            return None
        rate = self.rates.get(currency.upper())
        return amount * rate if rate else None

    def describe(self, amount: Optional[float], currency: Optional[str]) -> str:
        if amount is None:
            return "price not shown"
        cur = (currency or "").upper()
        sym = SYMBOLS.get(cur, cur + " ")
        text = f"{sym}{amount:,.0f}" if cur == "JPY" or amount == int(amount) else f"{sym}{amount:,.2f}"
        if cur and cur != "GBP":
            gbp = self.to_gbp(amount, cur)
            if gbp is not None:
                text += f" (≈ £{gbp:,.0f})"
        return text

"""The loop that ties everything together:

    for each site that is due:
        for each query of each search using that site:
            fetch newest listings -> drop ones we've seen -> filter -> notify -> remember
"""
from __future__ import annotations

import logging
import random
import time
from typing import Optional

from . import sites as site_registry
from .config import Config
from .fx import Fx
from .models import Listing, SiteError
from .notify import Notifier
from .store import Store

log = logging.getLogger("cardwatch")


class Engine:
    def __init__(self, cfg: Config, store: Store, notifier: Notifier, fx: Fx,
                 sites: Optional[dict] = None, private_logs: bool = False, sleep=time.sleep):
        self.cfg = cfg
        self.store = store
        self.notifier = notifier
        self.fx = fx
        self.private_logs = private_logs
        self._sleep = sleep
        self.sites = sites if sites is not None else {
            name: site_registry.build(name, sc, cfg.state_dir) for name, sc in cfg.sites.items()}

    # ---- helpers -------------------------------------------------------------
    def queries_for(self, site_name: str) -> list[str]:
        lang = self.sites[site_name].language
        seen, out = set(), []
        for s in self.cfg.searches_for(site_name):
            for q in s.queries_for(lang):
                if q not in seen:
                    seen.add(q)
                    out.append(q)
        return out

    def match(self, site_name: str, listing: Listing):
        """Which searches (for this site) does the listing pass?

        Returns (label, priority, reason). label is None when nothing matched;
        when several searches match, their names are joined and the highest
        priority wins.
        """
        gbp = self.fx.to_gbp(listing.price, listing.currency)
        reason = "no search uses this site"
        hits = []
        for s in self.cfg.searches_for(site_name):
            ok, _matched, why = s.filter.check(listing.title, gbp)
            if ok:
                hits.append(s)
            else:
                reason = why
        if not hits:
            return None, "normal", reason
        rank = {"high": 0, "normal": 1, "low": 2}
        priority = min((s.priority for s in hits), key=lambda p: rank.get(p, 1))
        return " + ".join(s.name for s in hits), priority, ""

    def _title(self, l: Listing) -> str:
        return f"[{l.item_id}]" if self.private_logs else l.title[:70]

    def due(self, site_name: str) -> bool:
        last = self.store.get(f"last_run:{site_name}")
        return not last or time.time() - float(last) >= self.sites[site_name].every_seconds - 20

    # ---- one site ---------------------------------------------------------------
    def run_site(self, name: str) -> dict:
        site = self.sites[name]
        stats = {"fetched": 0, "new": 0, "sent": 0, "error": None}
        queries = self.queries_for(name)
        self.store.put(f"last_run:{name}", str(time.time()))
        if not queries:
            return stats
        max_age = self.cfg.settings.get("max_listing_age_hours")
        notify_first = bool(self.cfg.settings.get("notify_on_first_run"))

        # anything that matched earlier but couldn't be delivered
        for listing, search_name in self.store.pending(name):
            _label, prio, _why = self.match(name, listing)
            if self.notifier.send(listing, search_name, site.label, prio):
                self.store.set_status(name, listing.item_id, "sent")
                stats["sent"] += 1

        try:
            for i, q in enumerate(queries):
                if i:
                    self._sleep(site.gap_seconds + random.uniform(0, 1))
                listings = site.search(q)
                stats["fetched"] += len(listings)
                first_time = not self.store.is_bootstrapped(name, q)
                for l in listings:
                    if not l.item_id or self.store.known(name, l.item_id):
                        continue
                    stats["new"] += 1
                    label, priority, _why = self.match(name, l)
                    age = l.age_hours()
                    if (first_time and not notify_first) or label is None \
                            or (max_age and age is not None and age > float(max_age)):
                        self.store.add(l, "seen")
                        continue
                    ok = self.notifier.send(l, label, site.label, priority)
                    self.store.add(l, "sent" if ok else "pending", label, keep_payload=not ok)
                    stats["sent"] += int(ok)
                    log.info("MATCH %s | %s | %s | %s", site.label, label,
                             self.fx.describe(l.price, l.currency), self._title(l))
                if first_time:
                    self.store.mark_bootstrapped(name, q)
                    log.info("%s: first run of this query - remembered %d existing listings silently",
                             site.label, len(listings))
            if site.zero_is_error and stats["fetched"] == 0:
                raise SiteError(f"0 listings found across {len(queries)} queries - the page layout "
                                f"may have changed, or this network is being blocked")
        except Exception as e:
            stats["error"] = str(e)
            fails = self.store.health_fail(name, str(e))
            log.warning("%s failed (%d in a row): %s", site.label, fails, e)
            if fails == int(self.cfg.settings.get("failures_before_alert", 5)):
                self.notifier.send_text(
                    f"⚠️ CardWatch: {site.label} has failed {fails} checks in a row, so you are "
                    f"NOT getting alerts from it.\nLast error: {str(e)[:300]}\n"
                    f"Other sites are unaffected.")
                self.store.health_mark_alerted(name)
            return stats

        if self.store.health_ok(name):
            self.notifier.send_text(f"✅ CardWatch: {site.label} is working again.")
        log.info("%s: %d listings read, %d new, %d alerts", site.label,
                 stats["fetched"], stats["new"], stats["sent"])
        return stats

    # ---- all sites ----------------------------------------------------------------
    def run_due(self, force: bool = False) -> dict:
        results = {}
        for name in self.sites:
            if force or self.due(name):
                results[name] = self.run_site(name)
        self.store.prune(int(self.cfg.settings.get("keep_history_days", 120)))
        return results

    def seconds_until_next(self) -> float:
        waits = []
        for name, site in self.sites.items():
            last = self.store.get(f"last_run:{name}")
            waits.append(0 if not last else max(0.0, float(last) + site.every_seconds - time.time()))
        return min(waits) if waits else 60.0

    def close(self) -> None:
        for s in self.sites.values():
            try:
                s.close()
            except Exception:
                pass

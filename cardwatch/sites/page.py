"""Generic "search results page" adapter - works for most marketplaces.

How it finds listings without knowing a site's HTML: every listing on a
results page links to its own item page, and item URLs follow a stable pattern
(e.g. /paypayfleamarket/item/z123...). So we

  1. collect every link whose address matches `item_link_pattern`,
  2. walk up from that link to the biggest box that still belongs to that one
     item (its "card"),
  3. read the title, price and picture out of the card.

CSS class names change often; item URL patterns almost never do. If a site
needs more precision you can still give explicit CSS `selectors:` in config.

`fetch: http` uses a plain request (fast, light). `fetch: browser` drives a
real Chromium through Playwright for sites that only render with JavaScript.
"""
from __future__ import annotations

import atexit
import logging
import re
import time
from pathlib import Path
from typing import Optional
from urllib.parse import quote, quote_plus, urljoin

import requests
from bs4 import BeautifulSoup

from ..models import Listing, SiteError
from .base import USER_AGENT, Site

log = logging.getLogger("cardwatch.page")

_NUM = r"(\d[\d,]*(?:\.\d{1,2})?)"
PRICE_PATTERNS = {
    "JPY": [r"[¥￥]\s*" + _NUM, _NUM + r"\s*円", r"JPY\s*" + _NUM, _NUM + r"\s*(?:yen|JPY)\b"],
    "GBP": [r"£\s*" + _NUM, r"GBP\s*" + _NUM],
    "SGD": [r"(?<![A-Za-z])S\$\s*" + _NUM, r"SGD\s*" + _NUM],   # lookbehind: don't read "US$" as S$
    "HKD": [r"HK\$\s*" + _NUM],
    "MYR": [r"RM\s*" + _NUM],
    "EUR": [r"€\s*" + _NUM, _NUM + r"\s*€"],
    "USD": [r"US\s?\$\s*" + _NUM, r"(?<![A-Za-z])\$\s*" + _NUM],
}
_ANY_PRICE = re.compile("|".join(p for ps in PRICE_PATTERNS.values() for p in ps), re.I)


def parse_price(text: str, currency_hint: Optional[str] = None):
    """Returns (amount, currency) or (None, None). Prefers the site's own currency."""
    order = ([currency_hint.upper()] if currency_hint else []) + \
            [c for c in PRICE_PATTERNS if not currency_hint or c != currency_hint.upper()]
    for cur in order:
        for pat in PRICE_PATTERNS.get(cur, []):
            m = re.search(pat, text, re.I)
            if m:
                try:
                    return float(m.group(1).replace(",", "")), cur
                except ValueError:
                    continue
    return None, None


def _img_url(img) -> Optional[str]:
    for attr in ("data-src", "data-original", "data-lazy-src", "data-lazy", "src"):
        v = (img.get(attr) or "").strip()
        if v and not v.startswith("data:") and not re.search(r"(spacer|blank|loading|placeholder)", v, re.I):
            return v
    srcset = (img.get("srcset") or img.get("data-srcset") or "").strip()
    return srcset.split(",")[0].split()[0] if srcset else None


def extract_listings(html: str, base_url: str, site_name: str, cfg: dict, query: str = "") -> list[Listing]:
    soup = BeautifulSoup(html, "lxml")
    pattern = re.compile(cfg["item_link_pattern"])
    currency = cfg.get("currency")
    selectors = cfg.get("selectors") or {}
    buy_link = cfg.get("buy_link")

    # 1. every link that points at an item page, grouped by item id
    link_id: dict[int, str] = {}
    first_anchor: dict[str, object] = {}
    urls: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        full = urljoin(base_url, a["href"])
        m = pattern.search(full)
        if not m:
            continue
        item_id = m.group(1) if m.groups() else m.group(0)
        link_id[id(a)] = item_id
        if item_id not in first_anchor:
            first_anchor[item_id] = a
            urls[item_id] = full.split("#")[0]

    card_ids = {id(t) for t in soup.select(selectors["card"])} if selectors.get("card") else set()
    out: list[Listing] = []
    for item_id, anchor in first_anchor.items():
        # 2. climb to the largest ancestor that contains links to this item only
        card = anchor
        node = anchor
        while node.parent is not None and node.parent.name not in ("body", "html", "[document]"):
            parent = node.parent
            ids = {link_id[id(x)] for x in parent.find_all("a", href=True) if id(x) in link_id}
            if len(ids) > 1:
                break
            card = node = parent
        if card_ids:
            card = anchor.find_parent(lambda t: id(t) in card_ids) or card

        # 3. read the card
        text = card.get_text(" ", strip=True)
        price_src = text
        if selectors.get("price"):
            el = card.select_one(selectors["price"])
            price_src = el.get_text(" ", strip=True) if el else text
        price, cur = parse_price(price_src, currency)

        title = None
        if selectors.get("title"):
            el = card.select_one(selectors["title"])
            title = el.get_text(" ", strip=True) if el else None
        if not title:
            candidates = [img.get("alt", "") for img in card.find_all("img")]
            candidates += [card.get(k, "") for k in ("title", "aria-label")]
            candidates += [anchor.get(k, "") for k in ("title", "aria-label")]
            candidates += list(card.stripped_strings)
            candidates = [c.strip() for c in candidates if c and len(c.strip()) >= 4
                          and len(_ANY_PRICE.sub("", c).strip(" ()~-/,.")) >= 4]
            title = max(candidates, key=len) if candidates else ""
        title = re.sub(r"\s+", " ", title)[:300]

        image = None
        img = card.select_one(selectors["image"]) if selectors.get("image") else card.find("img")
        if img is not None:
            src = _img_url(img)
            image = urljoin(base_url, src) if src else None

        out.append(Listing(site=site_name, item_id=item_id, title=title, url=urls[item_id],
                           price=price, currency=cur or currency, image=image,
                           buy_url=buy_link.format(id=item_id) if buy_link else None,
                           query=query))
    return out


class _Browser:
    """One shared Chromium, kept open between polls (starting it is the slow part)."""
    _instances: dict = {}

    @classmethod
    def get(cls, profile_dir: Path, channel: Optional[str], headless: bool) -> "_Browser":
        key = (str(profile_dir), channel, headless)
        if key not in cls._instances:
            cls._instances[key] = cls(profile_dir, channel, headless)
        return cls._instances[key]

    def __init__(self, profile_dir: Path, channel: Optional[str], headless: bool):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            raise SiteError("This site uses 'fetch: browser', which needs Playwright: "
                            "pip install playwright && playwright install chromium") from e
        profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        self._ctx = self._pw.chromium.launch_persistent_context(
            str(profile_dir), channel=channel or None, headless=headless,
            viewport={"width": 1366, "height": 900})
        atexit.register(self.close)

    def html(self, url: str, link_pattern: str, wait_ms: int) -> str:
        page = self._ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            try:        # wait until at least one item link has been rendered
                page.wait_for_function(
                    "p => [...document.links].some(a => new RegExp(p).test(a.href))",
                    arg=link_pattern, timeout=15_000)
            except Exception:
                pass
            page.mouse.wheel(0, 3000)           # nudge lazy-loaded images
            page.wait_for_timeout(wait_ms)
            return page.content()
        finally:
            page.close()

    def close(self) -> None:
        try:
            self._ctx.close()
            self._pw.stop()
        except Exception:
            pass
        type(self)._instances = {k: v for k, v in self._instances.items() if v is not self}


class PageSite(Site):
    zero_is_error = True

    def __init__(self, name, cfg, state_dir=None):
        super().__init__(name, cfg, state_dir)
        self.fetch_mode = cfg.get("fetch", "http")
        if self.fetch_mode not in ("http", "browser"):
            raise SiteError(f"sites.{name}.fetch must be 'http' or 'browser'")
        self.gap_seconds = float(cfg.get("gap_seconds", 4))
        self._http = requests.Session()
        self._http.headers.update({
            "User-Agent": cfg.get("user_agent", USER_AGENT),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": cfg.get("accept_language", "ja,en-GB;q=0.8,en;q=0.7"),
        })

    def url_for(self, query: str) -> str:
        enc = quote_plus(query) if self.cfg.get("query_encoding") == "plus" else quote(query, safe="")
        return self.cfg["search_url"].replace("{query}", enc)

    def fetch(self, url: str) -> str:
        if self.fetch_mode == "browser":
            browser = _Browser.get(Path(self.state_dir or ".") / "browser-profile",
                                   self.cfg.get("browser_channel"), bool(self.cfg.get("headless", True)))
            return browser.html(url, self.cfg["item_link_pattern"], int(self.cfg.get("wait_ms", 1500)))
        r = self._http.get(url, timeout=30)
        if r.status_code in (401, 403, 429, 503):
            raise SiteError(f"{self.label} refused the request (HTTP {r.status_code}) - it is probably "
                            f"blocking automated access from this network. Try 'fetch: browser', or "
                            f"run from a home connection.")
        if r.status_code != 200:
            raise SiteError(f"{self.label} returned HTTP {r.status_code} for {url}")
        if not r.encoding or r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        return r.text

    def search(self, query: str) -> list[Listing]:
        url = self.url_for(query)
        html = self.fetch(url)
        listings = extract_listings(html, url, self.name, self.cfg, query)
        if not listings:
            self._dump(html)
        return listings

    def _dump(self, html: str) -> None:
        """Keep the last empty page so a layout change / block page can be inspected."""
        if not self.state_dir:
            return
        try:
            d = Path(self.state_dir) / "debug"
            d.mkdir(parents=True, exist_ok=True)
            (d / f"{self.name}-last-empty.html").write_text(html, encoding="utf-8")
        except OSError:
            pass

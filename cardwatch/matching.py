"""Title and price filtering.

Why this exists: a marketplace search for "yugioh ultimate rare" returns plenty of
things you don't want (modern reprints, proxies, sleeves). Each search in
config.yaml therefore has a second, stricter filter that runs on our side.

Text is normalised before comparing (NFKC + casefold) so that full-width
Japanese characters and upper/lower case never cause a miss.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Optional


def norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold()


class Term:
    """One thing to look for in a title.

    "ultimate"        -> plain "contains" match
    "re:-AE\\d{3}"    -> regular expression
    token mode        -> whole-code match, so SOD matches "SOD-EN006" but not "episode"
    """

    def __init__(self, raw: str, mode: str = "contains"):
        self.raw = str(raw)
        self._rx = None
        self._needle = None
        if self.raw.startswith("re:"):
            try:
                self._rx = re.compile(self.raw[3:], re.IGNORECASE)
            except re.error as e:
                raise ValueError(f"Bad regular expression {self.raw!r}: {e}") from e
        elif mode == "token":
            self._rx = re.compile(r"(?<![0-9a-z])" + re.escape(norm(self.raw)) + r"(?![0-9a-z])")
        else:
            self._needle = norm(self.raw)

    def hit(self, normalised_text: str) -> bool:
        if self._rx is not None:
            return bool(self._rx.search(normalised_text))
        return bool(self._needle) and self._needle in normalised_text


class Group:
    """A set of alternatives - satisfied when ANY one term hits."""

    def __init__(self, terms: Iterable[Term]):
        self.terms = list(terms)

    def find(self, normalised_text: str) -> Optional[str]:
        for t in self.terms:
            if t.hit(normalised_text):
                return t.raw
        return None


def build_group(spec, term_lists: dict) -> Group:
    """spec is a string, an "@list_name" reference, or a list mixing both."""
    items = spec if isinstance(spec, list) else [spec]
    terms: list[Term] = []
    for item in items:
        item = str(item)
        if item.startswith("@"):
            name = item[1:]
            if name not in term_lists:
                raise ValueError(f"term list '@{name}' is used but not defined under term_lists")
            tl = term_lists[name]
            if isinstance(tl, dict):
                mode = tl.get("match", "contains")
                if mode not in ("contains", "token"):
                    raise ValueError(f"term list '{name}': match must be 'contains' or 'token'")
                raw_terms = tl.get("terms") or []
            else:
                mode, raw_terms = "contains", tl or []
            terms.extend(Term(t, mode) for t in raw_terms)
        else:
            terms.append(Term(item))
    return Group(terms)


class Filter:
    """Compiled form of one search's rules."""

    def __init__(self, must: list[Group], must_not: Group,
                 price_min: Optional[float], price_max: Optional[float]):
        self.must = must
        self.must_not = must_not
        self.price_min = price_min
        self.price_max = price_max

    def check(self, title: str, price_gbp: Optional[float]):
        """Returns (ok, matched_terms, reason_if_rejected)."""
        text = norm(title)
        bad = self.must_not.find(text)
        if bad:
            return False, [], f"excluded word '{bad}'"
        matched = []
        for i, group in enumerate(self.must, 1):
            hit = group.find(text)
            if not hit:
                return False, [], f"missing required term (rule {i})"
            matched.append(hit)
        if price_gbp is not None:
            if self.price_min is not None and price_gbp < self.price_min:
                return False, [], f"below min price (≈£{price_gbp:.0f})"
            if self.price_max is not None and price_gbp > self.price_max:
                return False, [], f"above max price (≈£{price_gbp:.0f})"
        return True, matched, ""

"""Loads config.yaml (+ secrets from .env / environment) and checks it for mistakes.

Design choice: secrets never live in config.yaml. The YAML refers to them as
${NAME}; the value comes from a local .env file or, on GitHub Actions, from
repository secrets. That is what makes it safe to keep config.yaml in a repo.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

from .matching import Filter, Group, build_group


class ConfigError(Exception):
    pass


_ENV = re.compile(r"\$\{([A-Za-z0-9_]+)\}")
SITE_TYPES = ("ebay", "mercari", "page")


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        if value:
            os.environ.setdefault(key.strip(), value)


def _expand(node):
    """Replace ${NAME} with the environment value ('' when unset)."""
    if isinstance(node, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), ""), node)
    if isinstance(node, dict):
        return {k: _expand(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_expand(v) for v in node]
    return node


def unset_vars(node) -> list[str]:
    """Names of ${VARS} referenced inside node that have no value."""
    out = []
    if isinstance(node, str):
        out += [m for m in _ENV.findall(node) if not os.environ.get(m)]
    elif isinstance(node, dict):
        for v in node.values():
            out += unset_vars(v)
    elif isinstance(node, list):
        for v in node:
            out += unset_vars(v)
    return out


@dataclass
class Search:
    name: str
    enabled: bool
    priority: str
    sites: list[str]
    queries: dict[str, list[str]]
    filter: Filter

    def queries_for(self, language: str) -> list[str]:
        return self.queries.get(language, [])


@dataclass
class Config:
    settings: dict
    notifications: dict
    searches: list[Search]
    sites: dict[str, dict]           # only enabled sites, secrets expanded
    state_dir: Path
    problems: list[str] = field(default_factory=list)   # non-fatal warnings

    def searches_for(self, site: str) -> list[Search]:
        return [s for s in self.searches if s.enabled and site in s.sites]


DEFAULT_SETTINGS = {
    "notify_on_first_run": False,
    "max_listing_age_hours": 24,
    "failures_before_alert": 5,
    "fx_auto_update": True,
    "fx_rates": {},
    "keep_history_days": 120,
}


def load(path: Optional[str] = None, state_dir: Optional[str] = None) -> Config:
    base = Path(path or os.environ.get("CARDWATCH_CONFIG_FILE", "config.yaml")).resolve()
    load_env_file(base.parent / ".env")

    inline = os.environ.get("CARDWATCH_CONFIG")       # private-config mode (see README)
    try:
        if inline and inline.strip():
            raw = yaml.safe_load(inline)
        else:
            if not base.exists():
                raise ConfigError(f"Can't find {base}. Run from the cardwatch folder.")
            raw = yaml.safe_load(base.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigError(f"config.yaml isn't valid YAML (usually an indentation slip):\n{e}") from e
    if not isinstance(raw, dict):
        raise ConfigError("config.yaml is empty or not a mapping.")

    settings = {**DEFAULT_SETTINGS, **(raw.get("settings") or {})}
    term_lists = raw.get("term_lists") or {}
    problems: list[str] = []

    # ---- sites -------------------------------------------------------------
    raw_sites = raw.get("sites") or {}
    sites: dict[str, dict] = {}
    for name, sc in raw_sites.items():
        if not isinstance(sc, dict):
            raise ConfigError(f"sites.{name} must be a block of settings.")
        if not sc.get("enabled", True):
            continue
        if sc.get("type") not in SITE_TYPES:
            raise ConfigError(f"sites.{name}.type must be one of {SITE_TYPES}.")
        missing = unset_vars(sc)
        if missing:
            # Not fatal: e.g. eBay keys can take a day to be approved, and the
            # other sites should keep running in the meantime.
            problems.append(
                f"Site '{name}' is SKIPPED because {', '.join(sorted(set(missing)))} is not set. "
                f"Add it to GitHub secrets (or .env), or set enabled: false for this site.")
            continue
        sc = _expand(sc)
        sc.setdefault("language", "en")
        sc.setdefault("every_seconds", 300)
        if sc["type"] == "page":
            for key in ("search_url", "item_link_pattern"):
                if not sc.get(key):
                    raise ConfigError(f"sites.{name} needs '{key}'.")
            if "{query}" not in sc["search_url"]:
                raise ConfigError(f"sites.{name}.search_url must contain {{query}} where the keywords go.")
            try:
                re.compile(sc["item_link_pattern"])
            except re.error as e:
                raise ConfigError(f"sites.{name}.item_link_pattern is not a valid pattern: {e}") from e
        sites[name] = sc

    # ---- searches ----------------------------------------------------------
    searches: list[Search] = []
    for i, s in enumerate(raw.get("searches") or [], 1):
        name = s.get("name") or f"Search {i}"
        try:
            must_spec = s.get("title_must_contain") or []
            if not isinstance(must_spec, list):
                must_spec = [must_spec]
            must = [build_group(g, term_lists) for g in must_spec]
            must_not = build_group(s.get("title_must_not_contain") or [], term_lists)
        except ValueError as e:
            raise ConfigError(f"Search '{name}': {e}") from e
        price = s.get("price_gbp") or {}
        queries = s.get("queries") or {}
        if isinstance(queries, list):          # shorthand: a plain list means English
            queries = {"en": queries}
        queries = {str(k): [str(q) for q in (v or [])] for k, v in queries.items()}
        wanted = [str(x) for x in (s.get("sites") or [])]
        for site in wanted:
            if site not in raw_sites:
                raise ConfigError(f"Search '{name}' lists site '{site}', which isn't defined under sites:.")
        active = [x for x in wanted if x in sites]
        enabled = bool(s.get("enabled", True))
        if enabled:
            for site in active:
                lang = sites[site]["language"]
                if not queries.get(lang):
                    problems.append(
                        f"Search '{name}' uses site '{site}' but has no '{lang}' queries, "
                        f"so that site is skipped for it.")
        searches.append(Search(
            name=name, enabled=enabled, priority=str(s.get("priority", "normal")),
            sites=active, queries=queries,
            filter=Filter(must, must_not, price.get("min"), price.get("max")),
        ))
    if not any(s.enabled for s in searches):
        raise ConfigError("No enabled searches in config.yaml.")
    if not sites:
        raise ConfigError("No enabled sites in config.yaml.")

    # ---- notifications -----------------------------------------------------
    notifications = {}
    for name, nc in (raw.get("notifications") or {}).items():
        if not isinstance(nc, dict) or not nc.get("enabled", False):
            continue
        missing = unset_vars(nc)
        if missing:
            raise ConfigError(
                f"Notification channel '{name}' is enabled but {', '.join(sorted(set(missing)))} "
                f"is not set in .env / GitHub secrets.")
        notifications[name] = _expand(nc)
    if not notifications:
        problems.append("No notification channel is enabled - matches will only be logged.")

    sd = Path(state_dir or os.environ.get("CARDWATCH_STATE_DIR") or (base.parent / "state"))
    sd.mkdir(parents=True, exist_ok=True)
    return Config(settings, notifications, searches, sites, sd, problems)

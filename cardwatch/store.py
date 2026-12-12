"""The watcher's memory (one small SQLite file in state/).

The key idea: every listing we have ever *seen* is remembered, whether or not
it matched. "New" therefore means "never seen before", which is what stops
old listings flooding you when you loosen a filter or add a search.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Optional

from .models import Listing

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
  site TEXT, item_id TEXT, first_seen REAL, status TEXT, search TEXT,
  title TEXT, price REAL, currency TEXT, url TEXT, payload TEXT,
  PRIMARY KEY(site, item_id));
CREATE TABLE IF NOT EXISTS bootstrap(site TEXT, query TEXT, at REAL, PRIMARY KEY(site, query));
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT, at REAL);
CREATE TABLE IF NOT EXISTS health(site TEXT PRIMARY KEY, fails INTEGER, alerted INTEGER,
  last_error TEXT, last_ok REAL);
"""


class Store:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(str(path))
        self.db.executescript(SCHEMA)
        self.db.commit()

    # -- listings -------------------------------------------------------------
    def known(self, site: str, item_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM items WHERE site=? AND item_id=?",
                               (site, item_id)).fetchone() is not None

    def add(self, l: Listing, status: str, search: str = "", keep_payload: bool = False) -> None:
        payload = json.dumps({"listing": l.to_json(), "search": search}) if keep_payload else None
        self.db.execute(
            "INSERT OR REPLACE INTO items VALUES(?,?,?,?,?,?,?,?,?,?)",
            (l.site, l.item_id, time.time(), status, search, l.title[:300], l.price,
             l.currency, l.url, payload))
        self.db.commit()

    def pending(self, site: str, max_age_s: float = 6 * 3600) -> list[tuple[Listing, str]]:
        rows = self.db.execute(
            "SELECT payload FROM items WHERE site=? AND status='pending' AND first_seen>?",
            (site, time.time() - max_age_s)).fetchall()
        out = []
        for (p,) in rows:
            if p:
                d = json.loads(p)
                out.append((Listing.from_json(d["listing"]), d["search"]))
        return out

    def set_status(self, site: str, item_id: str, status: str) -> None:
        self.db.execute("UPDATE items SET status=?, payload=NULL WHERE site=? AND item_id=?",
                        (status, site, item_id))
        self.db.commit()

    def recent_sent(self, limit: int = 15):
        return self.db.execute(
            "SELECT first_seen, site, search, title, price, currency, url FROM items "
            "WHERE status='sent' ORDER BY first_seen DESC LIMIT ?", (limit,)).fetchall()

    def counts(self):
        return dict(self.db.execute("SELECT status, COUNT(*) FROM items GROUP BY status").fetchall())

    def prune(self, days: int) -> None:
        self.db.execute("DELETE FROM items WHERE first_seen<?", (time.time() - days * 86400,))
        self.db.commit()

    # -- first-run tracking ------------------------------------------------------
    def is_bootstrapped(self, site: str, query: str) -> bool:
        return self.db.execute("SELECT 1 FROM bootstrap WHERE site=? AND query=?",
                               (site, query)).fetchone() is not None

    def mark_bootstrapped(self, site: str, query: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO bootstrap VALUES(?,?,?)", (site, query, time.time()))
        self.db.commit()

    # -- small key/value cache (fx rates, last-run times) -------------------------
    def get(self, key: str, max_age_s: Optional[float] = None) -> Optional[str]:
        row = self.db.execute("SELECT value, at FROM kv WHERE key=?", (key,)).fetchone()
        if not row or (max_age_s is not None and time.time() - row[1] > max_age_s):
            return None
        return row[0]

    def put(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?,?)", (key, value, time.time()))
        self.db.commit()

    # -- site health ---------------------------------------------------------------
    def health_fail(self, site: str, error: str) -> int:
        row = self.db.execute("SELECT fails FROM health WHERE site=?", (site,)).fetchone()
        fails = (row[0] if row else 0) + 1
        self.db.execute(
            "INSERT INTO health(site,fails,alerted,last_error,last_ok) VALUES(?,?,0,?,NULL) "
            "ON CONFLICT(site) DO UPDATE SET fails=?, last_error=?", (site, fails, error[:500], fails, error[:500]))
        self.db.commit()
        return fails

    def health_ok(self, site: str) -> bool:
        """Records success. Returns True if the site had been reported as broken."""
        row = self.db.execute("SELECT alerted FROM health WHERE site=?", (site,)).fetchone()
        was_alerted = bool(row and row[0])
        self.db.execute(
            "INSERT INTO health(site,fails,alerted,last_error,last_ok) VALUES(?,0,0,NULL,?) "
            "ON CONFLICT(site) DO UPDATE SET fails=0, alerted=0, last_ok=?", (site, time.time(), time.time()))
        self.db.commit()
        return was_alerted

    def health_mark_alerted(self, site: str) -> None:
        self.db.execute("UPDATE health SET alerted=1 WHERE site=?", (site,))
        self.db.commit()

    def health_rows(self):
        return self.db.execute("SELECT site, fails, alerted, last_error, last_ok FROM health").fetchall()

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Optional


class SiteError(Exception):
    """A site could not be read (blocked, layout changed, bad credentials...)."""


@dataclass
class Listing:
    site: str                 # key from config.yaml, e.g. "mercari_jp"
    item_id: str              # the site's own id - this is what de-duplication uses
    title: str
    url: str                  # the original listing
    price: Optional[float] = None
    currency: Optional[str] = None
    image: Optional[str] = None
    listed_at: Optional[datetime] = None   # timezone-aware UTC when the site tells us
    buy_url: Optional[str] = None          # e.g. the Buyee page for a Mercari item
    query: str = ""
    extra: dict = field(default_factory=dict)   # condition, seller, location, ...

    def to_json(self) -> dict:
        d = asdict(self)
        d["listed_at"] = self.listed_at.isoformat() if self.listed_at else None
        return d

    @classmethod
    def from_json(cls, d: dict) -> "Listing":
        d = dict(d)
        if d.get("listed_at"):
            d["listed_at"] = datetime.fromisoformat(d["listed_at"])
        return cls(**d)

    def age_hours(self) -> Optional[float]:
        if not self.listed_at:
            return None
        return (datetime.now(timezone.utc) - self.listed_at).total_seconds() / 3600

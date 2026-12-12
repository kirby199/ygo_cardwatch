from __future__ import annotations

from ..models import Listing

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class Site:
    #: when True, "every query returned nothing" is treated as a failure
    #: (for scraped pages that almost always means blocked / layout changed)
    zero_is_error = False

    def __init__(self, name: str, cfg: dict, state_dir=None):
        self.name = name
        self.cfg = cfg
        self.state_dir = state_dir
        self.language = cfg.get("language", "en")
        self.label = cfg.get("label", name)
        self.every_seconds = int(cfg.get("every_seconds", 300))
        self.gap_seconds = float(cfg.get("gap_seconds", 1.5))
        if "zero_results_is_error" in cfg:
            self.zero_is_error = bool(cfg["zero_results_is_error"])

    def search(self, query: str) -> list[Listing]:
        raise NotImplementedError

    def calls_per_poll(self, n_queries: int) -> int:
        return n_queries

    def close(self) -> None:
        pass

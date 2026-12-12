"""Site adapters. Each one turns "a search query" into a list of Listing objects.

There are three kinds, chosen by `type:` in config.yaml:
  ebay     - eBay's official Browse API
  mercari  - Mercari Japan's own search endpoint (the one its website calls)
  page     - any marketplace search page; finds listings by their link pattern
"""
from .ebay import EbaySite
from .mercari import MercariSite
from .page import PageSite

TYPES = {"ebay": EbaySite, "mercari": MercariSite, "page": PageSite}


def build(name: str, cfg: dict, state_dir):
    return TYPES[cfg["type"]](name, cfg, state_dir)

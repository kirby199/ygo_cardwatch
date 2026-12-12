import base64
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from cardwatch import config as config_mod
from cardwatch.cli import main
from cardwatch.engine import Engine
from cardwatch.fx import Fx
from cardwatch.matching import Filter, build_group
from cardwatch.notify import Notifier
from cardwatch.sites.mercari import make_dpop
from cardwatch.sites.page import extract_listings, parse_price
from cardwatch.store import Store

ROOT = Path(__file__).resolve().parent.parent
SECRETS = {"EBAY_CLIENT_ID": "id", "EBAY_CLIENT_SECRET": "secret",
           "TELEGRAM_BOT_TOKEN": "TESTTOKEN", "TELEGRAM_CHAT_ID": "42"}


# ───────────────────────── matching ─────────────────────────
LISTS = {"sets": {"match": "token", "terms": ["SOD", "CRV", "SOI"]}, "junk": ["proxy", "オリカ"]}


def flt(must, must_not=(), lo=None, hi=None):
    return Filter([build_group(g, LISTS) for g in must], build_group(list(must_not), LISTS), lo, hi)


def test_must_and_must_not():
    f = flt([["ultimate", "utr"], "@sets"], ["@junk"])
    assert f.check("Cyber Dragon CRV-EN015 Ultimate Rare 1st", None)[0]
    assert not f.check("Cyber Dragon Ultimate Rare", None)[0]                # no vintage set code
    assert not f.check("Cyber Dragon CRV-EN015 Ultimate PROXY", None)[0]     # junk word
    assert not f.check("Episode 5 ultimate rare", None)[0]                   # "sod" inside "episode" must not count


def test_japanese_and_fullwidth_and_regex():
    f = flt([["レリーフ", "アルティメット"]], ["@junk"])
    assert f.check("遊戯王 サイバー・ドラゴン レリーフ 美品", None)[0]
    assert not f.check("遊戯王 レリーフ オリカ", None)[0]
    f2 = flt([["asian english", r"re:-ae\d{3}"]])
    assert f2.check("Dark Magician Girl ＳＯＤ-ＡＥ０１０ ultimate", None)[0]   # full-width text still matches
    assert f2.check("ASIAN ENGLISH blue-eyes", None)[0]


def test_price_limits():
    f = flt([["ultimate"]], lo=20, hi=500)
    assert not f.check("ultimate", 5)[0]
    assert f.check("ultimate", 120)[0]
    assert not f.check("ultimate", 900)[0]
    assert f.check("ultimate", None)[0]          # unknown price is never a reason to hide a listing


# ───────────────────────── page parsing ─────────────────────────
def test_parse_price():
    assert parse_price("12,000 円 (US$ 81.20)", "JPY") == (12000.0, "JPY")
    assert parse_price("¥3,500", "JPY") == (3500.0, "JPY")
    assert parse_price("£120.00", "GBP") == (120.0, "GBP")
    assert parse_price("S$45", "SGD") == (45.0, "SGD")
    assert parse_price("US$ 81.20 only", None) == (81.2, "USD")
    assert parse_price("no price here", "JPY") == (None, None)


def test_extract_card_layout(world):
    from conftest import FLEA_CARD, FLEA_HTML
    items = [dict(id="z111", title="遊戯王 サイバー・ドラゴン レリーフ CRV-JP015", price="12,000"),
             dict(id="z222", title="遊戯王 アジア版 青眼の白龍", price="88,000")]
    html = FLEA_HTML.format(cards="".join(FLEA_CARD.format(**i) for i in items))
    cfg = {"item_link_pattern": r"/paypayfleamarket/item/([A-Za-z0-9_-]+)", "currency": "JPY",
           "buy_link": "https://buyee.jp/paypayfleamarket/item/{id}"}
    got = extract_listings(html, "https://buyee.jp/paypayfleamarket/search?keyword=x", "flea", cfg)
    assert [g.item_id for g in got] == ["z111", "z222"]
    a = got[0]
    assert a.title == items[0]["title"]
    assert (a.price, a.currency) == (12000.0, "JPY")
    assert a.image == "https://img.example/z111.jpg"            # lazy-load placeholder skipped
    assert a.url.startswith("https://buyee.jp/paypayfleamarket/item/z111")
    assert a.buy_url == "https://buyee.jp/paypayfleamarket/item/z111"


def test_extract_anchor_is_the_card():
    html = """<div class="feed"><a href="/items/1001-a"><img src="//cdn.x/1.jpg"><p>£12.00</p><p>Blue-Eyes SOD ultimate rare</p></a>
              <a href="/items/1002-b"><img srcset="https://cdn.x/2.jpg 1x, https://cdn.x/2b.jpg 2x"><span>Dark Magician Girl</span><span>£300</span></a></div>"""
    got = extract_listings(html, "https://www.vinted.co.uk/catalog?x=1", "v", {"item_link_pattern": r"/items/(\d+)", "currency": "GBP"})
    assert [(g.item_id, g.title, g.price) for g in got] == [
        ("1001", "Blue-Eyes SOD ultimate rare", 12.0), ("1002", "Dark Magician Girl", 300.0)]
    assert got[0].image == "https://cdn.x/1.jpg" and got[1].image == "https://cdn.x/2.jpg"


def test_extract_explicit_selectors():
    html = """<div class="row"><a href="/p/x-123456/">open</a><h3 class="t">Real title</h3>
              <em>A much longer piece of seller blurb that is not the title at all</em><b class="pr">S$45</b></div>
              <div class="row"><a href="/p/y-654321/">open</a><h3 class="t">Other</h3><b class="pr">S$9</b></div>"""
    cfg = {"item_link_pattern": r"/p/[^/?#]*?-(\d{6,})/?", "currency": "SGD",
           "selectors": {"card": "div.row", "title": ".t", "price": ".pr"}}
    got = extract_listings(html, "https://www.carousell.sg/search/x", "c", cfg)
    assert [(g.item_id, g.title, g.price) for g in got] == [("123456", "Real title", 45.0), ("654321", "Other", 9.0)]


# ───────────────────────── Mercari request signing ─────────────────────────
def test_dpop_is_a_valid_es256_jwt():
    key = ec.generate_private_key(ec.SECP256R1())
    token = make_dpop("https://api.mercari.jp/v2/entities:search", "POST", key, "uuid-1")
    h, p, s = token.split(".")
    pad = lambda x: base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))
    header, payload, sig = json.loads(pad(h)), json.loads(pad(p)), pad(s)
    assert header["typ"] == "dpop+jwt" and header["alg"] == "ES256" and header["jwk"]["crv"] == "P-256"
    assert payload["htu"].endswith("entities:search") and payload["htm"] == "POST" and payload["uuid"] == "uuid-1"
    x, y = (int.from_bytes(pad(header["jwk"][k]), "big") for k in ("x", "y"))
    pub = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    der = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
    pub.verify(der, f"{h}.{p}".encode(), ec.ECDSA(hashes.SHA256()))     # raises if the signature is wrong


# ───────────────────────── end-to-end against the fake internet ─────────────────────────
def ebay_item(i, title, price="150.00", minutes_ago=2):
    made = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {"itemId": f"v1|{i}|0", "legacyItemId": str(i), "title": title,
            "price": {"value": price, "currency": "GBP"}, "image": {"imageUrl": f"https://i.ebayimg.com/{i}.jpg"},
            "itemWebUrl": f"https://www.ebay.co.uk/itm/{i}?hash=abc", "itemCreationDate": made,
            "buyingOptions": ["FIXED_PRICE"], "condition": "Used",
            "seller": {"username": "duelist", "feedbackPercentage": "99.8"}, "itemLocation": {"country": "GB"}}


def mercari_item(i, name, price=12000, minutes_ago=1):
    return {"id": f"m{i}", "name": name, "price": str(price), "status": "ITEM_STATUS_ON_SALE",
            "created": str(int(time.time()) - minutes_ago * 60), "thumbnails": [f"https://static.mercdn.net/{i}.jpg"],
            "itemType": "ITEM_TYPE_MERCARI", "itemConditionId": "2"}


@pytest.fixture()
def project(tmp_path, world, monkeypatch):
    """The real shipped config.yaml, re-pointed at the fake internet."""
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CARDWATCH_CONFIG", raising=False)
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    cfg["sites"]["ebay_uk"].update(token_url=world.base + "/identity/v1/oauth2/token",
                                   api_url=world.base + "/buy/browse/v1/item_summary/search", gap_seconds=0)
    cfg["sites"]["mercari_jp"].update(api_url=world.base + "/v2/entities:search", gap_seconds=0)
    cfg["sites"]["jdirect_fleamarket"].update(      # shipped switched off; the tests exercise it anyway
        enabled=True, search_url=world.base + "/paypayfleamarket/search?keyword={query}&status=on_sale", gap_seconds=0)
    for s in cfg["searches"]:                       # likewise the Japanese-print search
        s["enabled"] = True
    cfg["notifications"]["telegram"]["api_base"] = world.base
    cfg["notifications"]["ntfy"] = {"enabled": True, "server": world.base + "/ntfy", "topic": "t"}
    cfg["notifications"]["discord"] = {"enabled": True, "webhook_url": world.base + "/discord"}
    cfg["settings"]["fx_auto_update"] = False
    cfg["settings"]["failures_before_alert"] = 2
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    return path


def engine_for(path):
    cfg = config_mod.load(str(path))
    store = Store(cfg.state_dir / "cardwatch.db")
    fx = Fx(cfg.settings, None)
    return Engine(cfg, store, Notifier(cfg.notifications, fx), fx, sleep=lambda s: None), store


def test_shipped_config_is_valid(monkeypatch):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CARDWATCH_CONFIG", raising=False)
    cfg = config_mod.load(str(ROOT / "config.yaml"), state_dir="/tmp/cw-test-state")
    assert set(cfg.sites) == {"ebay_uk", "mercari_jp"}          # the sites that run out of the box
    assert [s.name for s in cfg.searches if not s.enabled] == ["Vintage Ultimate Rare (Japanese print レリーフ)"]
    assert len(cfg.searches) == 7 and "telegram" in cfg.notifications
    assert cfg.problems == []                                    # no search is silently missing its queries


def shipped_engine(monkeypatch, tmp_path, enable_sites=()):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CARDWATCH_CONFIG", raising=False)
    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    for name in enable_sites:
        raw["sites"][name]["enabled"] = True
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    cfg = config_mod.load(str(path))
    fx = Fx({"fx_auto_update": False, "fx_rates": {"JPY": 0.005}}, None)
    return Engine(cfg, None, Notifier({}, fx), fx)


def label(engine, site, title, price, currency):
    from cardwatch.models import Listing
    return engine.match(site, Listing(site=site, item_id="x", title=title, url="u", price=price, currency=currency))[0]


def test_the_four_wanted_categories_with_the_shipped_rules(monkeypatch, tmp_path):
    """Realistic titles run through the exact rules in config.yaml."""
    e = shipped_engine(monkeypatch, tmp_path, enable_sites=["jdirect_fleamarket"])
    uk = lambda t, p=150: label(e, "ebay_uk", t, p, "GBP")
    jp = lambda t, p=40000: label(e, "mercari_jp", t, p, "JPY")

    # 1. vintage Ultimate Rares
    assert uk("Yu-Gi-Oh! Cyber Dragon CRV-EN015 Ultimate Rare 1st Edition NM") == "Vintage Ultimate Rare (English print)"
    assert uk("Yugioh Dark Magician Girl RDS UTR unlimited") == "Vintage Ultimate Rare (English print)"
    assert uk("Yugioh Ultimate Rare OTS Tournament Pack 24 modern") is None            # no vintage set code
    assert uk("Cyber Dragon CRV-EN015 Ultimate Rare", 4) is None                         # under the price floor
    assert jp("遊戯王 英語版 レリーフ サイバー・エンド・ドラゴン CRV-EN036 1st") == "Vintage Ultimate Rare (English print, Japanese sites)"
    assert jp("遊戯王 混沌帝龍 レリーフ 美品") is None           # Japanese-print search ships switched off

    # 2. Asian English, with ultimates flagged
    assert uk("Blue-Eyes White Dragon Asian English LOB-AE001 unlimited") == "Asian English (vintage)"
    both = jp("遊戯王 アジア版 サイバー・ドラゴン レリーフ CRV-AE015")
    assert "Asian English (vintage)" in both and "★ Asian English ULTIMATE RARE" in both
    assert e.match("mercari_jp", __import__("cardwatch.models", fromlist=["Listing"]).Listing(
        site="mercari_jp", item_id="x", title="遊戯王 アジア版 レリーフ", url="u", price=40000, currency="JPY"))[1] == "high"
    assert jp("遊戯王 アジア版 25th クオシク ブラック・マジシャン") is None                 # modern release
    assert uk("Yugioh DUNE-AE001 Asian English secret rare") is None                     # modern set code
    assert jp("遊戯王 アジア版 オリカ 青眼") is None                                       # custom/fake

    # 3. sealed Asian-English product
    assert uk("Yugioh Asian English Magician's Force Booster Box SEALED MFC") == \
        "Asian English (vintage) + Sealed Asian English product"
    assert jp("遊戯王 アジア版 未開封 BOX 混沌を制す者", 300000) == "Asian English (vintage) + Sealed Asian English product"
    assert uk("Yugioh Asian English empty box only") is None

    # 4. LOB 1st Edition ultra rares
    lob = "LOB 1st Edition Ultra Rare"
    assert uk("Yu-Gi-Oh! Blue-Eyes White Dragon LOB-001 1st Edition PSA 8", 4000) == lob
    assert uk("Exodia the Forbidden One LOB-124 1st edition", 900) == lob
    assert uk("LOB-E005 Dark Magician first edition European", 700) == lob
    assert uk("Legend of Blue Eyes White Dragon 1st Edition Monster Reborn", 300) == lob
    assert uk("Mystical Elf LOB-062 1st Edition super rare", 60) is None                 # not an ultra rare
    assert uk("Blue-Eyes White Dragon LOB-001 Unlimited", 400) is None                   # not 1st Edition
    assert uk("Blue-Eyes White Dragon LOB-EN001 25th Anniversary 1st", 30) is None       # modern reprint
    assert uk("Blue-Eyes White Dragon SDK-001 1st Edition", 300) is None                 # wrong set


def test_missing_secret_is_explained(monkeypatch, tmp_path):
    for k in SECRETS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("CARDWATCH_CONFIG", raising=False)
    (tmp_path / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(config_mod.ConfigError, match="TELEGRAM_BOT_TOKEN"):      # no way to reach you = stop
        config_mod.load(str(tmp_path / "config.yaml"))
    # eBay keys not approved yet: eBay is skipped with a warning, everything else still runs
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    cfg = config_mod.load(str(tmp_path / "config.yaml"))
    assert set(cfg.sites) == {"mercari_jp"}
    assert any("ebay_uk" in p and "EBAY_CLIENT_ID" in p for p in cfg.problems)


def test_full_cycle(project, world):
    world.ebay_items = [ebay_item(1, "Yugioh Cyber Dragon CRV-EN015 Ultimate Rare"),
                        ebay_item(2, "Yugioh modern OTS ultimate rare")]
    world.mercari_items = [mercari_item(1, "遊戯王 サイバー・ドラゴン レリーフ")]
    world.flea_items = [dict(id="z1", title="遊戯王 レリーフ まとめ", price="20,000")]
    engine, store = engine_for(project)

    # Pass 1 - first ever run: everything already listed is remembered silently.
    engine.run_due(force=True)
    assert world.sent == []
    assert store.counts() == {"seen": 4}

    # eBay request was shaped correctly: UK marketplace, UK-located, newest first, auctions included.
    kind, q, headers = next(c for c in world.calls if c[0] == "ebay")
    assert q["sort"] == ["newlyListed"] and "itemLocationCountry:GB" in q["filter"][0]
    assert "buyingOptions:{FIXED_PRICE|AUCTION}" in q["filter"][0]
    assert headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" and headers["Authorization"] == "Bearer tok123"
    # Mercari request: newest first, on sale only, signed.
    kind, body, headers = next(c for c in world.calls if c[0] == "mercari")
    assert body["searchCondition"]["sort"] == "SORT_CREATED_TIME" and body["searchCondition"]["status"] == ["STATUS_ON_SALE"]
    assert headers.get("DPoP", "").count(".") == 2

    # Pass 2 - new listings appear on every site.
    world.ebay_items = [ebay_item(3, "Dark Magician Girl SOD-AE010 Asian English Ultimate Rare", "400.00"),   # match
                        ebay_item(4, "Elemental Hero ultimate rare SOI-EN001 PROXY"),                         # junk
                        ebay_item(5, "Yugioh ultimate rare tournament pack 2025"),                            # not vintage
                        ebay_item(6, "Jinzo ultimate rare TLM old listing", minutes_ago=60 * 48)] + world.ebay_items  # too old
    world.mercari_items = [mercari_item(2, "遊戯王 混沌帝龍 レリーフ 美品", 45000),      # match
                           mercari_item(3, "遊戯王 レリーフ ノーマル", 300),             # under the price floor
                           mercari_item(4, "遊戯王 レリーフ オリカ", 9000)] + world.mercari_items   # junk
    world.flea_items = [dict(id="z2", title="遊戯王 アジア版 ブラック・マジシャン・ガール レリーフ", price="150,000")] + world.flea_items
    engine.run_due(force=True)

    photos = [s for s in world.sent if s[0] == "telegram" and s[1] == "sendPhoto"]
    assert len(photos) == 3, world.sent
    joined = " ".join(p[2] for p in photos)
    assert "i.ebayimg.com%2F3.jpg" in joined or "i.ebayimg.com/3.jpg" in joined          # picture included
    assert "buyee.jp%2Fmercari%2Fitem%2Fm2" in joined or "buyee.jp/mercari/item/m2" in joined   # buy link
    ntfy = [s[2] for s in world.sent if s[0] == "ntfy"]
    assert len(ntfy) == 3 and all("attach" in n and n["click"] for n in ntfy)
    assert any("混沌帝龍" in n["title"] and "45,000" in n["message"] and "£" in n["message"] for n in ntfy)
    assert len([s for s in world.sent if s[0] == "discord"]) == 3
    assert store.counts()["sent"] == 3

    # Pass 3 - nothing new: no repeats.
    world.sent.clear()
    engine.run_due(force=True)
    assert world.sent == []
    assert world.token_requests == 1          # the eBay token is reused, not re-requested every call


def test_new_filter_does_not_flood(project, world):
    """Loosening a filter later must not re-announce listings that were already seen."""
    world.ebay_items = [ebay_item(10, "Yugioh ultimate rare with no set code")]
    world.flea_items = [dict(id="z1", title="遊戯王 レリーフ", price="9,000")]
    engine, store = engine_for(project)
    engine.run_due(force=True)
    cfg = yaml.safe_load(project.read_text(encoding="utf-8"))
    cfg["searches"][0]["title_must_contain"] = [["ultimate"]]
    project.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    engine, store = engine_for(project)
    engine.run_due(force=True)
    assert world.sent == []
    world.ebay_items.insert(0, ebay_item(11, "Yugioh ultimate rare brand new listing"))
    engine.run_due(force=True)
    assert len([s for s in world.sent if s[0] == "ntfy"]) == 1


def test_failed_delivery_is_retried(project, world):
    cfg = yaml.safe_load(project.read_text(encoding="utf-8"))
    cfg["notifications"]["ntfy"]["enabled"] = cfg["notifications"]["discord"]["enabled"] = False
    project.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    engine, store = engine_for(project)
    engine.run_due(force=True)
    world.fail.add("telegram")
    world.mercari_items = [mercari_item(7, "遊戯王 レリーフ 初期", 30000)]
    engine.run_due(force=True)
    assert world.sent == [] and store.counts().get("pending") == 1
    world.fail.clear()
    engine.run_due(force=True)
    assert len(world.sent) == 1 and store.counts().get("sent") == 1 and "pending" not in store.counts()


def test_broken_site_alerts_once_then_recovers(project, world):
    world.flea_items = [dict(id="z1", title="遊戯王 レリーフ", price="9,000")]
    engine, store = engine_for(project)
    engine.run_due(force=True)
    world.fail.add("flea")
    for _ in range(4):
        engine.run_due(force=True)
    texts = [s for s in world.sent if s[0] == "telegram" and s[1] == "sendMessage"]
    assert len(texts) == 1 and "JDirect" in texts[0][2]            # one warning, not one per failure
    world.fail.clear()
    engine.run_due(force=True)
    texts = [s for s in world.sent if s[0] == "telegram" and s[1] == "sendMessage"]
    assert len(texts) == 2                                           # "working again"


def test_empty_page_counts_as_failure(project, world):
    engine, store = engine_for(project)       # flea_items is empty -> a page with zero listings
    stats = engine.run_site("jdirect_fleamarket")
    assert "0 listings" in stats["error"]
    assert (engine.cfg.state_dir / "debug" / "jdirect_fleamarket-last-empty.html").exists()


def test_cli_once_and_private_logs(project, world, monkeypatch, capsys, caplog):
    monkeypatch.setenv("CARDWATCH_PRIVATE_LOGS", "1")
    with pytest.raises(SystemExit) as e:
        main(["--config", str(project), "once"])
    assert e.value.code == 0
    world.mercari_items = [mercari_item(9, "遊戯王 秘密のカード レリーフ", 50000)]
    with caplog.at_level("INFO"), pytest.raises(SystemExit):
        main(["--config", str(project), "once", "--force"])
    assert any(s[0] == "telegram" for s in world.sent)
    assert "秘密のカード" not in caplog.text and "[m9]" in caplog.text       # titles stay out of public logs


def test_config_from_environment(project, world, monkeypatch, tmp_path):
    """Private-config mode: the YAML comes from the CARDWATCH_CONFIG secret instead of the file."""
    monkeypatch.setenv("CARDWATCH_CONFIG", project.read_text(encoding="utf-8"))
    (tmp_path / "elsewhere").mkdir()
    cfg = config_mod.load(str(tmp_path / "elsewhere" / "config.yaml"))
    assert "mercari_jp" in cfg.sites


def test_browser_fetch_renders_javascript(world, tmp_path):
    pytest.importorskip("playwright")
    from cardwatch.sites.page import PageSite
    site = PageSite("vinted_uk", {"type": "page", "fetch": "browser", "browser_channel": "chrome", "currency": "GBP",
                                  "search_url": world.base + "/catalog?search_text={query}",
                                  "item_link_pattern": r"/items/(\d+)", "wait_ms": 200}, tmp_path)
    try:
        got = site.search("ultimate rare")
    finally:
        site.close()
    assert [(g.item_id, g.price) for g in got] == [("555001", 120.0), ("555002", 3.5)]
    assert got[0].title == "Cyber Dragon CRV-EN015 Ultimate Rare"


def test_check_status_and_needs_browser_commands(project, world, capsys):
    world.ebay_items = [ebay_item(1, "Yugioh Cyber Dragon CRV-EN015 Ultimate Rare"), ebay_item(2, "Yugioh ultimate rare OTS")]
    world.mercari_items = [mercari_item(1, "遊戯王 サイバー・ドラゴン レリーフ", 45000)]
    world.flea_items = [dict(id="z1", title="遊戯王 レリーフ まとめ", price="20,000")]
    with pytest.raises(SystemExit) as e:
        main(["--config", str(project), "check", "--limit", "3"])
    out = capsys.readouterr().out
    assert e.value.code == 0 and world.sent == []                      # dry run: nothing sent
    assert "ALERT [Vintage Ultimate Rare (English print)]" in out and "skip: missing required term" in out
    assert not (project.parent / "state" / "cardwatch.db").exists()    # ...and nothing remembered
    print(out)
    with pytest.raises(SystemExit) as e:
        main(["--config", str(project), "needs-browser"])
    assert e.value.code == 1
    with pytest.raises(SystemExit):
        main(["--config", str(project), "once"])
    with pytest.raises(SystemExit) as e:
        main(["--config", str(project), "status"])
    assert e.value.code == 0 and "Site health" in capsys.readouterr().out

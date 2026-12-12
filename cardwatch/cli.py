"""Command line entry point.

  python run.py check            dry run: show what each site returns and what would alert
  python run.py test-notify      send a sample alert to your phone
  python run.py once             one pass over every site that is due (used by GitHub Actions / cron)
  python run.py run              keep running forever (Raspberry Pi / server / your own computer)
  python run.py status           what has been sent, and which sites are healthy
  python run.py telegram-chat-id helper for Telegram setup
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

from . import sites as site_registry
from .config import ConfigError, load, load_env_file
from .engine import Engine
from .fx import Fx
from .models import Listing
from .notify import Notifier
from .store import Store

log = logging.getLogger("cardwatch")


def _private_logs() -> bool:
    return os.environ.get("CARDWATCH_PRIVATE_LOGS", "").lower() in ("1", "true", "yes")


def _build(config_path, with_store=True):
    cfg = load(config_path)
    for p in cfg.problems:
        log.warning(p)
    store = Store(cfg.state_dir / "cardwatch.db") if with_store else None
    fx = Fx(cfg.settings, store)
    notifier = Notifier(cfg.notifications, fx)
    return cfg, store, fx, notifier


def cmd_once(args) -> int:
    cfg, store, fx, notifier = _build(args.config)
    engine = Engine(cfg, store, notifier, fx, private_logs=_private_logs())
    try:
        for i in range(args.passes):
            if i:
                time.sleep(args.gap)
            engine.run_due(force=args.force)
    finally:
        engine.close()
    return 0


def cmd_run(args) -> int:
    """Run forever. config.yaml is re-read whenever you save it - no restart needed."""
    path = Path(args.config or "config.yaml")
    engine, mtime = None, None
    log.info("CardWatch running. Ctrl+C to stop.")
    try:
        while True:
            current = path.stat().st_mtime if path.exists() else None
            if engine is None or current != mtime:
                try:
                    cfg, store, fx, notifier = _build(args.config)
                    if engine:
                        engine.close()
                        log.info("config.yaml changed - reloaded")
                    engine, mtime = Engine(cfg, store, notifier, fx, private_logs=_private_logs()), current
                except ConfigError as e:
                    log.error("config.yaml problem (still running with the previous version): %s", e)
                    mtime = current
                    if engine is None:
                        return 2
            engine.run_due()
            time.sleep(min(max(engine.seconds_until_next(), 5), 30))
    except KeyboardInterrupt:
        log.info("stopped")
    finally:
        if engine:
            engine.close()
    return 0


def cmd_check(args) -> int:
    cfg, _store, fx, notifier = _build(args.config, with_store=False)
    engine = Engine(cfg, None, notifier, fx)      # store is never touched in check mode
    print(f"\nNotification channels: {', '.join(cfg.notifications) or 'none enabled'}")
    wanted = args.sites or list(engine.sites)
    worst = 0
    for name in wanted:
        if name not in engine.sites:
            print(f"\n✗ {name}: not an enabled site in config.yaml")
            worst = 1
            continue
        site = engine.sites[name]
        queries = engine.queries_for(name)
        print(f"\n=== {site.label}  (every {site.every_seconds}s, {len(queries)} queries) ===")
        if site.cfg["type"] == "ebay" and queries:
            per_day = site.calls_per_poll(len(queries)) * 86400 // max(site.every_seconds, 300)
            print(f"    up to ~{per_day:,} eBay API calls/day at a 5-minute schedule "
                  f"(your daily limit is shown in the eBay developer dashboard)")
        for q in queries:
            try:
                listings = site.search(q)
            except Exception as e:
                print(f"  ✗ \"{q}\": {e}")
                worst = 1
                continue
            hits = [(l, engine.match(name, l)) for l in listings]
            n_match = sum(1 for _, (label, _p, _w) in hits if label)
            flag = "✓" if listings else "✗"
            print(f"  {flag} \"{q}\": {len(listings)} listings read, {n_match} would alert")
            if not listings:
                worst = 1
                if site.cfg["type"] == "page":
                    print(f"      saved the page to state/debug/{name}-last-empty.html - open it to see "
                          f"whether it is a block page or a changed layout")
            for l, (label, _p, why) in hits[: args.limit]:
                tag = f"ALERT [{label}]" if label else f"skip: {why}"
                pic = "📷" if l.image else "no-photo"
                print(f"      {fx.describe(l.price, l.currency):>22}  {pic}  {l.title[:60]}  → {tag}")
            time.sleep(1)
    engine.close()
    print("\nNothing was sent and nothing was remembered (dry run).")
    return worst


def cmd_test_notify(args) -> int:
    cfg, _store, fx, notifier = _build(args.config, with_store=False)
    if not notifier.channels:
        print("No notification channel is enabled in config.yaml.")
        return 1
    sample = Listing(
        site="test", item_id="test-1", title="TEST · Cyber Dragon CRV-EN015 Ultimate Rare 1st Edition",
        url="https://www.ebay.co.uk/", price=12000, currency="JPY",
        image="https://upload.wikimedia.org/wikipedia/commons/thumb/4/47/PNG_transparency_demonstration_1.png/280px-PNG_transparency_demonstration_1.png",
        listed_at=datetime.now().astimezone(), buy_url="https://buyee.jp/",
        extra={"Condition": "Like new"})
    ok = notifier.send(sample, "Test search", "CardWatch test", "high")
    print("Sent - check your phone." if ok else "Every channel failed - see the warnings above.")
    return 0 if ok else 1


def cmd_status(args) -> int:
    cfg, store, fx, _n = _build(args.config)
    print("Listings remembered:", store.counts() or "none yet")
    print("\nSite health:")
    for site, fails, alerted, err, last_ok in store.health_rows():
        when = datetime.fromtimestamp(last_ok).strftime("%d %b %H:%M") if last_ok else "never"
        print(f"  {site:22} {'OK' if not fails else f'FAILING x{fails}'}   last OK: {when}"
              + (f"   {err[:90]}" if fails and err else ""))
    print("\nLatest alerts:")
    for ts, site, search, title, price, cur, url in store.recent_sent():
        print(f"  {datetime.fromtimestamp(ts):%d %b %H:%M}  {site:18} {fx.describe(price, cur):>20}  {title[:50]}\n      {url}")
    return 0


def cmd_telegram_chat_id(args) -> int:
    load_env_file(Path(args.config or "config.yaml").resolve().parent / ".env")
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        print("Set TELEGRAM_BOT_TOKEN in .env first.")
        return 1
    data = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20).json()
    chats = {}
    for u in data.get("result", []):
        chat = (u.get("message") or u.get("channel_post") or {}).get("chat")
        if chat:
            chats[chat["id"]] = chat.get("title") or chat.get("first_name") or chat.get("username")
    if not chats:
        print("No messages found. Open your bot in Telegram, send it any message, then run this again.")
        return 1
    for cid, who in chats.items():
        print(f"TELEGRAM_CHAT_ID={cid}    ({who})")
    return 0


def cmd_needs_browser(args) -> int:
    """Exit 0 if any enabled site uses fetch: browser (lets CI skip installing Chromium)."""
    cfg = load(args.config)
    return 0 if any(s.get("fetch") == "browser" for s in cfg.sites.values()) else 1


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="cardwatch", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="path to config.yaml (default: ./config.yaml)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run")
    p = sub.add_parser("once")
    p.add_argument("--passes", type=int, default=1, help="check this many times in one go")
    p.add_argument("--gap", type=int, default=120, help="seconds between passes")
    p.add_argument("--force", action="store_true", help="ignore each site's every_seconds")
    p = sub.add_parser("check")
    p.add_argument("sites", nargs="*")
    p.add_argument("--limit", type=int, default=8, help="listings to print per query")
    sub.add_parser("test-notify")
    sub.add_parser("status")
    sub.add_parser("telegram-chat-id")
    sub.add_parser("needs-browser")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    commands = {"run": cmd_run, "once": cmd_once, "check": cmd_check, "test-notify": cmd_test_notify,
                "status": cmd_status, "telegram-chat-id": cmd_telegram_chat_id,
                "needs-browser": cmd_needs_browser, None: cmd_run}
    try:
        sys.exit(commands[args.cmd](args))
    except ConfigError as e:
        print(f"\nConfig problem: {e}\n", file=sys.stderr)
        sys.exit(2)

"""Sends alerts to your phone. Any mix of Telegram / ntfy / email / Discord.

A listing counts as "delivered" if at least one channel accepted it. If every
channel fails the watcher keeps it as pending and retries on the next pass,
so a brief outage doesn't silently swallow an alert.
"""
from __future__ import annotations

import html
import logging
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Optional

import requests

from .fx import Fx
from .models import Listing

log = logging.getLogger("cardwatch.notify")


def _ago(dt: Optional[datetime]) -> Optional[str]:
    if not dt:
        return None
    mins = max(0, int((datetime.now(timezone.utc) - dt).total_seconds() // 60))
    if mins < 1:
        return "just now"
    if mins < 90:
        return f"{mins} min ago"
    return f"{mins // 60} h ago"


class Message:
    """One alert, rendered once and reused by every channel."""

    def __init__(self, listing: Listing, search_name: str, site_label: str, fx: Fx,
                 priority: str = "normal"):
        self.l = listing
        self.search = search_name
        self.site = site_label
        self.priority = priority
        self.price = fx.describe(listing.price, listing.currency)
        details = []
        ago = _ago(listing.listed_at)
        if ago:
            details.append(f"Listed {ago}")
        details += [f"{k}: {v}" for k, v in listing.extra.items()]
        self.details = " · ".join(details)
        self.links = []
        if listing.buy_url:
            self.links.append(("Buy via proxy", listing.buy_url))
        self.links.append(("Open listing", listing.url))
        self.primary_url = listing.buy_url or listing.url

    def plain(self) -> str:
        lines = [self.l.title, self.price, f"{self.site} · {self.search}"]
        if self.details:
            lines.append(self.details)
        lines += [f"{name}: {url}" for name, url in self.links]
        return "\n".join(lines)

    def telegram_html(self) -> str:
        e = html.escape
        lines = [f"<b>{e(self.l.title[:400])}</b>", f"💷 <b>{e(self.price)}</b>",
                 f"🏷 {e(self.site)} · {e(self.search)}"]
        if self.details:
            lines.append(f"ℹ️ {e(self.details)}")
        lines.append(" · ".join(f'<a href="{e(url, quote=True)}">{e(name)}</a>' for name, url in self.links))
        return "\n".join(lines)


class Telegram:
    name = "telegram"

    def __init__(self, cfg: dict):
        self.base = f"{cfg.get('api_base', 'https://api.telegram.org')}/bot{cfg['bot_token']}"
        self.chat_id = str(cfg["chat_id"])

    def _call(self, method: str, **kw) -> None:
        r = requests.post(f"{self.base}/{method}", timeout=30, **kw)
        if r.status_code != 200 or not r.json().get("ok"):
            err = RuntimeError(f"Telegram {method} -> HTTP {r.status_code} {r.text[:200]}")
            err.status = r.status_code
            raise err

    def send(self, m: Message) -> None:
        caption = m.telegram_html()
        common = {"chat_id": self.chat_id, "parse_mode": "HTML",
                  "disable_notification": m.priority == "low"}
        if m.l.image:
            try:        # let Telegram fetch the picture itself
                self._call("sendPhoto", data={**common, "photo": m.l.image, "caption": caption[:1024]})
                return
            except Exception as e:
                if getattr(e, "status", None) != 400:
                    raise           # Telegram itself is unreachable - retrying with an upload won't help
                try:    # HTTP 400 = Telegram couldn't fetch that picture: download and upload it ourselves
                    img = requests.get(m.l.image, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
                    img.raise_for_status()
                    self._call("sendPhoto", data={**common, "caption": caption[:1024]},
                               files={"photo": ("card.jpg", img.content)})
                    return
                except Exception:
                    log.debug("telegram photo failed; sending text only")
        self._call("sendMessage", data={**common, "text": caption[:4096]})

    def send_text(self, text: str) -> None:
        self._call("sendMessage", data={"chat_id": self.chat_id, "text": text[:4096]})


class Ntfy:
    name = "ntfy"

    def __init__(self, cfg: dict):
        self.server = cfg.get("server", "https://ntfy.sh").rstrip("/")
        self.topic = cfg["topic"]
        self.headers = {"Authorization": f"Bearer {cfg['token']}"} if cfg.get("token") else {}

    def _post(self, body: dict) -> None:
        # JSON publishing (rather than headers) so Japanese titles survive intact
        r = requests.post(self.server, json={"topic": self.topic, **body}, headers=self.headers, timeout=20)
        if r.status_code != 200:
            raise RuntimeError(f"ntfy -> HTTP {r.status_code} {r.text[:200]}")

    def send(self, m: Message) -> None:
        body = {"title": m.l.title[:200],
                "message": "\n".join(x for x in [m.price, f"{m.site} · {m.search}", m.details] if x),
                "click": m.primary_url, "tags": ["flower_playing_cards"],
                "priority": {"high": 5, "low": 2}.get(m.priority, 4),
                "actions": [{"action": "view", "label": name, "url": url} for name, url in m.links[:3]]}
        if m.l.image:
            body["attach"] = m.l.image
        self._post(body)

    def send_text(self, text: str) -> None:
        self._post({"title": "CardWatch", "message": text})


class Email:
    name = "email"

    def __init__(self, cfg: dict):
        self.cfg = cfg

    def _send(self, subject: str, text: str, html_body: Optional[str] = None) -> None:
        c = self.cfg
        msg = EmailMessage()
        msg["Subject"] = subject[:180]
        msg["From"] = c.get("from") or c["username"]
        msg["To"] = c["to"]
        msg.set_content(text)
        if html_body:
            msg.add_alternative(html_body, subtype="html")
        port = int(c.get("smtp_port", 465))
        host = c.get("smtp_host", "smtp.gmail.com")
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.starttls()
        with server:
            server.login(c["username"], c["password"])
            server.send_message(msg)

    def send(self, m: Message) -> None:
        e = html.escape
        img = f'<p><img src="{e(m.l.image, quote=True)}" style="max-width:360px;border-radius:8px"></p>' if m.l.image else ""
        links = " &nbsp;|&nbsp; ".join(f'<a href="{e(u, quote=True)}">{e(n)}</a>' for n, u in m.links)
        body = (f'<div style="font-family:-apple-system,Segoe UI,sans-serif;font-size:15px">'
                f"<h3 style='margin:0 0 6px'>{e(m.l.title)}</h3>"
                f"<p style='font-size:20px;margin:0 0 6px'><b>{e(m.price)}</b></p>"
                f"<p style='color:#555;margin:0 0 6px'>{e(m.site)} · {e(m.search)}<br>{e(m.details)}</p>"
                f"{img}<p>{links}</p></div>")
        self._send(f"[CardWatch] {m.price} · {m.l.title}", m.plain(), body)

    def send_text(self, text: str) -> None:
        self._send("[CardWatch] status", text)


class Discord:
    name = "discord"

    def __init__(self, cfg: dict):
        self.url = cfg["webhook_url"]

    def _post(self, body: dict) -> None:
        r = requests.post(self.url, json=body, timeout=20)
        if r.status_code not in (200, 204):
            raise RuntimeError(f"Discord -> HTTP {r.status_code} {r.text[:200]}")

    def send(self, m: Message) -> None:
        embed = {"title": m.l.title[:250], "url": m.primary_url,
                 "description": "\n".join(x for x in [f"**{m.price}**", f"{m.site} · {m.search}", m.details,
                                                     " · ".join(f"[{n}]({u})" for n, u in m.links)] if x)}
        if m.l.image:
            embed["image"] = {"url": m.l.image}
        self._post({"embeds": [embed]})

    def send_text(self, text: str) -> None:
        self._post({"content": text[:1900]})


CHANNELS = {"telegram": Telegram, "ntfy": Ntfy, "email": Email, "discord": Discord}


class Notifier:
    def __init__(self, notifications: dict, fx: Fx):
        self.fx = fx
        self.channels = []
        self._secrets = []
        for name, cfg in notifications.items():
            if name not in CHANNELS:
                raise ValueError(f"Unknown notification channel '{name}' (use: {', '.join(CHANNELS)})")
            self.channels.append(CHANNELS[name](cfg))
            self._secrets += [str(cfg[k]) for k in ("bot_token", "webhook_url", "password", "topic", "token")
                              if cfg.get(k)]

    def _safe(self, error) -> str:
        """Error text with secrets removed (network errors like to quote full URLs)."""
        text = str(error)
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text[:300]

    def send(self, listing: Listing, search_name: str, site_label: str, priority: str = "normal") -> bool:
        if not self.channels:
            return True         # nothing configured: logging is the delivery
        msg = Message(listing, search_name, site_label, self.fx, priority)
        delivered = False
        for ch in self.channels:
            try:
                ch.send(msg)
                delivered = True
            except Exception as e:
                log.warning("%s notification failed: %s", ch.name, self._safe(e))
        return delivered

    def send_text(self, text: str) -> bool:
        delivered = False
        for ch in self.channels:
            try:
                ch.send_text(text)
                delivered = True
            except Exception as e:
                log.warning("%s status message failed: %s", ch.name, self._safe(e))
        return delivered

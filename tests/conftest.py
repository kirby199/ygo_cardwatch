"""A tiny fake internet: eBay, Mercari, a Buyee-like page, Telegram, ntfy and Discord
all served from localhost so the whole pipeline can be exercised offline."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

FLEA_HTML = """<html><body><header><a href="/paypayfleamarket/">home</a></header>
<ul class="item-lists">{cards}</ul>
<footer><a href="/help">help</a></footer></body></html>"""
FLEA_CARD = """<li class="itemCard"><div class="itemCard__item">
 <a href="/paypayfleamarket/item/{id}?conversionType=search"><div class="g-thumbnail">
   <img class="lazyLoadV2" src="/img/loading-spacer.gif" data-src="https://img.example/{id}.jpg" alt="{title}"></div></a>
 <div class="itemCard__itemInfo"><div class="itemCard__itemName"><a href="/paypayfleamarket/item/{id}">{title}</a></div>
 <div class="g-priceDetails"><span class="g-price">{price} 円</span><span class="g-priceFx">(US$ 81.20)</span></div></div>
</div></li>"""
JS_PAGE = """<html><body><div id="feed"></div><script>
setTimeout(() => { document.getElementById('feed').innerHTML =
 '<div class="grid"><a href="/items/555001-cyber-dragon" title="Cyber Dragon CRV-EN015 Ultimate Rare"><img src="https://img.example/v1.jpg"><p>£120.00</p><p>Cyber Dragon CRV-EN015 Ultimate Rare</p></a>' +
 '<a href="/items/555002-sleeves"><img src="https://img.example/v2.jpg"><p>£3.50</p><p>Yugioh sleeves x50 ultimate rare style</p></a></div>'; }, 300);
</script></body></html>"""


class World:
    def __init__(self):
        self.ebay_items, self.mercari_items, self.flea_items = [], [], []
        self.calls, self.sent = [], []
        self.fail = set()          # names of services that should return HTTP 500/403
        self.token_requests = 0


def make_handler(world: World):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _html(self, text, code=200):
            body = text.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/buy/browse/v1/item_summary/search":
                world.calls.append(("ebay", q, dict(self.headers)))
                if "ebay" in world.fail:
                    return self._json({"errors": [{"message": "boom"}]}, 500)
                return self._json({"itemSummaries": world.ebay_items})
            if u.path == "/paypayfleamarket/search":
                world.calls.append(("flea", q, dict(self.headers)))
                if "flea" in world.fail:
                    return self._html("<html><body>Access denied</body></html>", 403)
                cards = "".join(FLEA_CARD.format(**i) for i in world.flea_items)
                return self._html(FLEA_HTML.format(cards=cards))
            if u.path == "/catalog":
                return self._html(JS_PAGE)
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            u = urlparse(self.path)
            if u.path == "/identity/v1/oauth2/token":
                world.token_requests += 1
                return self._json({"access_token": "tok123", "expires_in": 7200})
            if u.path == "/v2/entities:search":
                world.calls.append(("mercari", json.loads(raw), dict(self.headers)))
                if "mercari" in world.fail:
                    return self._json({"message": "forbidden"}, 403)
                return self._json({"items": world.mercari_items, "meta": {"nextPageToken": ""}})
            if u.path.startswith("/botTESTTOKEN/"):
                if "telegram" in world.fail:
                    return self._json({"ok": False}, 500)
                world.sent.append(("telegram", u.path.rsplit("/", 1)[1], raw.decode("utf-8", "replace")))
                return self._json({"ok": True})
            if u.path == "/ntfy":
                world.sent.append(("ntfy", "publish", json.loads(raw)))
                return self._json({"id": "x"})
            if u.path == "/discord":
                world.sent.append(("discord", "webhook", json.loads(raw)))
                self.send_response(204)
                self.end_headers()
                return
            self._json({"error": "not found"}, 404)
    return H


@pytest.fixture()
def world():
    w = World()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(w))
    w.base = f"http://127.0.0.1:{srv.server_address[1]}"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield w
    srv.shutdown()

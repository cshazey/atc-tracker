"""The ATC Ops web app: live map, aircraft of interest, radio, alerts,
restricted areas — installable on a phone's home screen, with push
notifications.

Served from memory by the standard library's HTTP server. No web framework:
this project runs on requests and stdlib, and one app does not justify one.

Security posture, because this is the one component that listens on a socket:

  * Bound to 127.0.0.1 by default; ADSB_WEB_BIND=tailscale adds this host's
    Tailnet address and nothing else.
  * ADSB_WEB_TOKEN is a shared secret. Opening the app once with ?token=…
    swaps it for a signed session cookie (HttpOnly, SameSite=Lax) and
    redirects to a clean URL, so the token does not sit in the address bar,
    history or a screenshot. Sessions are HMACs keyed off the token, so
    changing ADSB_WEB_TOKEN signs every device out.
  * The installed home-screen app has its own cookie jar on iPhone, so the
    web manifest's start_url carries a session (not the token) — only when
    the manifest is fetched by an already signed-in browser.
  * No filesystem serving: a fixed whitelist of routes maps to files read
    once from web/ at startup. There is no path-traversal surface.
  * The only state-changing routes are four POSTs under api/push/, for
    subscribing this device to notifications. They need a session, a JSON
    body under 16 KB, and a same-origin Origin header — a cross-site form
    can do none of those.
  * Unknown paths 404. Strict CSP, no framing, no referrer.

ADSB_WEB_BIND takes a literal address, or the word "tailscale". The latter is
the setting worth using: it listens on this host's 100.x Tailnet address AND on
loopback, and on nothing else — reachable from your other devices, invisible to
whatever network the machine happens to be plugged into. 0.0.0.0 still works if
you want it, with a warning at startup.

HTTPS (needed for the home-screen app's notifications) comes from Tailscale:
`tailscale serve --bg --https=8443 http://127.0.0.1:8099` — see the README.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import socket
import struct
import subprocess
import threading
import time
import zlib
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import activity
import config

_WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
_ASSETS = {
    # route -> (file in web/, content type)
    "app.js": ("app.js", "text/javascript; charset=utf-8"),
    "app.css": ("app.css", "text/css; charset=utf-8"),
    "sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    # Self-hosted type (SIL Open Font License), the same faces as Vector.
    "bricolage-grotesque-latin.woff2": ("fonts/bricolage-grotesque-latin.woff2", "font/woff2"),
    "plus-jakarta-sans-latin.woff2": ("fonts/plus-jakarta-sans-latin.woff2", "font/woff2"),
    "jetbrains-mono-latin.woff2": ("fonts/jetbrains-mono-latin.woff2", "font/woff2"),
}
_FONTS = {k for k, (_, ctype) in _ASSETS.items() if ctype == "font/woff2"}
_asset_cache: dict = {}
_asset_lock = threading.Lock()

_COOKIE = "atc_session"
_MAX_BODY = 16 * 1024

_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://unpkg.com; "
    "style-src 'self' 'unsafe-inline' https://unpkg.com; "
    "img-src 'self' data: blob: https://server.arcgisonline.com https://unpkg.com; "
    "connect-src 'self'; worker-src 'self'; manifest-src 'self'; "
    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)


def _read_asset(name: str) -> bytes:
    with _asset_lock:
        if name not in _asset_cache:
            try:
                with open(os.path.join(_WEB_DIR, name), "rb") as fh:
                    _asset_cache[name] = fh.read()
            except OSError:
                _asset_cache[name] = b""
        return _asset_cache[name]


def _asset_version() -> str:
    if "_v" not in _asset_cache:
        h = hashlib.sha1()
        for name in ("index.html", "app.js", "app.css"):
            h.update(_read_asset(name))
        _asset_cache["_v"] = h.hexdigest()[:10]
    return _asset_cache["_v"]


def _render_page() -> bytes:
    return (
        _read_asset("index.html").decode("utf-8")
        .replace("__LAT__", f"{config.ADSB_HOME_LAT}")
        .replace("__LON__", f"{config.ADSB_HOME_LON}")
        .replace("__ICAO__", config.ADSB_HOME_ICAO)
        .replace("__MARKERV__", _marker_version())
        .replace("__ASSETV__", _asset_version())
    ).encode("utf-8")


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def _session_key() -> bytes:
    return hashlib.sha256(("atc-web-session:" + config.ADSB_WEB_TOKEN).encode()).digest()


def make_session(now: float = None) -> str:
    exp = int((now or time.time()) + config.WEB_SESSION_DAYS * 86400)
    sig = hmac.new(_session_key(), f"v1.{exp}".encode(), hashlib.sha256).hexdigest()[:40]
    return f"v1.{exp}.{sig}"


def check_session(token: str, now: float = None) -> bool:
    try:
        ver, exp, sig = (token or "").split(".")
        if ver != "v1" or int(exp) < (now or time.time()):
            return False
    except ValueError:
        return False
    want = hmac.new(_session_key(), f"v1.{exp}".encode(), hashlib.sha256).hexdigest()[:40]
    return hmac.compare_digest(want, sig)


# ---------------------------------------------------------------------------
# Icons (drawn here, so there are no binary files to keep in the repo)
# ---------------------------------------------------------------------------

_ICON_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
<rect width="64" height="64" rx="10" fill="#050607"/>
<g fill="none" stroke="#edeff2" stroke-width="2"><circle cx="32" cy="32" r="24"/>
<circle cx="32" cy="32" r="15" opacity=".45"/><circle cx="32" cy="32" r="6" opacity=".3"/></g>
<path d="M32 32 L52 18 A24 24 0 0 1 56 32 Z" fill="#edeff2" opacity=".18"/>
<circle cx="44" cy="22" r="3.6" fill="#ffae00"/></svg>"""


def _png(size: int) -> bytes:
    """The same radar icon as a PNG (iOS wants PNG for the home screen)."""
    import math
    bg, ring, blip = (5, 6, 7), (237, 239, 242), (255, 174, 0)
    c = size / 2.0
    rows = []
    rings = ((0.375 * size, 1.0), (0.234 * size, 0.45), (0.094 * size, 0.3))
    lw = max(1.0, size * 0.034)
    bx, by, br = size * 0.6875, size * 0.34375, size * 0.066
    corner = size * 0.22
    sweep_a, sweep_b = math.atan2(-14, 20), 0.0      # wedge from 35° above E to E
    for y in range(size):
        row = bytearray(b"\x00")
        for x in range(size):
            px, py = x + 0.5, y + 0.5
            # rounded-square mask
            dx = max(corner - px, 0, px - (size - corner))
            dy = max(corner - py, 0, py - (size - corner))
            outside = (dx * dx + dy * dy) ** 0.5 - corner
            alpha = max(0.0, min(1.0, 0.5 - outside))
            r, g, b = bg
            d = ((px - c) ** 2 + (py - c) ** 2) ** 0.5
            ang = math.atan2(py - c, px - c)
            if d < 0.375 * size and sweep_a <= ang <= sweep_b:
                r, g, b = (int(r + (ring[0] - r) * 0.18), int(g + (ring[1] - g) * 0.18),
                           int(b + (ring[2] - b) * 0.18))
            for rad, op in rings:
                k = max(0.0, min(1.0, lw / 2 + 0.5 - abs(d - rad))) * op
                if k:
                    r, g, b = (int(r + (ring[0] - r) * k), int(g + (ring[1] - g) * k),
                               int(b + (ring[2] - b) * k))
            kb = max(0.0, min(1.0, br + 0.5 - ((px - bx) ** 2 + (py - by) ** 2) ** 0.5))
            if kb:
                r, g, b = (int(r + (blip[0] - r) * kb), int(g + (blip[1] - g) * kb),
                           int(b + (blip[2] - b) * kb))
            row += bytes((r, g, b, int(255 * alpha)))
        rows.append(bytes(row))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack(
            "!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


def _icon(size: int) -> bytes:
    key = f"png{size}"
    with _asset_lock:
        if key not in _asset_cache:
            _asset_cache[key] = _png(size)
        return _asset_cache[key]


def _manifest(session: str = "") -> bytes:
    start = f"./?s={session}" if session else "./"
    return json.dumps({
        "name": f"ATC Ops — {config.ADSB_HOME_ICAO}",
        "short_name": "ATC Ops",
        "description": "Live ATC radio, military aircraft and restricted areas",
        "id": "./",
        "start_url": start,
        "scope": "./",
        "display": "standalone",
        "background_color": "#050607",
        "theme_color": "#050607",
        "icons": [
            {"src": "icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            {"src": "icon.svg", "sizes": "any", "type": "image/svg+xml"},
        ],
    }).encode("utf-8")


_marker_cache: dict = {}


def _marker_shapes() -> bytes:
    """The aircraft silhouette table, read once and held.

    Shapes are tar1090's (GPL-2.0-or-later) so the map draws the same
    silhouettes as globe.adsbexchange.com — see the notice inside the file.
    A missing file is not fatal: the page falls back to a generic glyph.
    """
    if "body" not in _marker_cache:
        try:
            with open(config.ADSB_MARKER_SHAPES_FILE, "rb") as fh:
                _marker_cache["body"] = fh.read()
        except OSError:
            _marker_cache["body"] = (
                b'{"shapes":{},"typeDesignators":{},"categories":{},"default":["unknown",1]}'
            )
    return _marker_cache["body"]


def _marker_version() -> str:
    """Short fingerprint of the shape table, used to bust the browser cache.

    The table is ~110 KB and never changes while the process runs, so it is
    worth caching hard in the browser. But editing the file and getting the old
    copy back for the next 24 hours is a genuinely confusing failure, so the
    page requests it with ?v=<fingerprint> and a changed file changes the URL.
    """
    if "version" not in _marker_cache:
        _marker_cache["version"] = hashlib.sha1(_marker_shapes()).hexdigest()[:12]
    return _marker_cache["version"]


_FORBIDDEN_PAGE = b"""<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ATC Ops</title><body style="background:#050607;color:#edeff2;font:15px -apple-system,sans-serif;padding:24px">
<h3>Signed out</h3><p>Open ATC Ops with the link the tracker posts in <b>#commands</b> when it
starts (it ends in <code>?token=&hellip;</code>). This device then stays signed in.</p></body>"""

# Paths anyone may fetch: static, and nothing in them is private.
_PUBLIC = {"manifest.webmanifest", "sw.js", "app.js", "app.css", "icon.svg",
           "icon-192.png", "icon-512.png", "apple-touch-icon.png", "favicon.ico"} | _FONTS


class _Handler(BaseHTTPRequestHandler):
    poller = None
    notes_provider = None
    ra_provider = None
    timeline_provider = None
    push = None                      # _PushBridge or None
    server_version = "atc-tracker"
    sys_version = ""

    # -- plumbing ---------------------------------------------------------

    def log_message(self, fmt, *args):
        pass  # the TUI owns the terminal; access logs would trash it

    def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store",
              extra: dict = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("Cache-Control", cache)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload, code: int = 200) -> None:
        self._send(code, json.dumps(payload).encode("utf-8"), "application/json")

    def _cookie_session(self) -> str:
        raw = self.headers.get("Cookie") or ""
        try:
            jar = SimpleCookie()
            jar.load(raw)
            return jar[_COOKIE].value if _COOKIE in jar else ""
        except Exception:
            return ""

    def _secure(self) -> bool:
        return (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" or \
            (config.WEB_PUBLIC_URL or "").startswith("https://")

    def _set_cookie_header(self) -> str:
        flags = f"Path=/; Max-Age={int(config.WEB_SESSION_DAYS * 86400)}; HttpOnly; SameSite=Lax"
        if self._secure():
            flags += "; Secure"
        return f"{_COOKIE}={make_session()}; {flags}"

    def _auth(self, query) -> tuple:
        """(authorised, came_with_url_credential)."""
        if not config.ADSB_WEB_TOKEN:
            return True, False
        token = (query.get("token") or [""])[0]
        if token and hmac.compare_digest(token, config.ADSB_WEB_TOKEN):
            return True, True
        sess = (query.get("s") or [""])[0]
        if sess and check_session(sess):
            return True, True
        return check_session(self._cookie_session()), False

    def _route(self) -> tuple:
        parsed = urlparse(self.path)
        # Relative to wherever the app is mounted: "/", or "/atc/" behind a
        # path-routing proxy. Only the last segment(s) name a route.
        path = parsed.path
        route = path.rstrip("/").rsplit("/api/", 1)
        if len(route) == 2:
            name = "api/" + route[1]
        else:
            name = "" if path.endswith("/") else path.rsplit("/", 1)[-1]
        return name, parse_qs(parsed.query)

    # -- GET ----------------------------------------------------------------

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        name, query = self._route()
        if name in _PUBLIC:
            return self._public(name)
        ok, via_url = self._auth(query)
        if not ok:
            if name.startswith("api/"):
                return self._json({"error": "forbidden"}, 403)
            return self._send(403, _FORBIDDEN_PAGE, "text/html; charset=utf-8")

        if name in ("", "index.html"):
            if via_url and config.ADSB_WEB_TOKEN:
                # Swap the URL credential for a cookie and drop it from the
                # address bar (and so from history and screenshots).
                self.send_response(303)
                self.send_header("Location", "./")
                self.send_header("Set-Cookie", self._set_cookie_header())
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            return self._send(200, _render_page(), "text/html; charset=utf-8")

        handler = {
            "api/aircraft": lambda: self._json(self._board()),
            "api/markers": self._markers,
            "api/events": lambda: self._json(self._events()),
            "api/zones": lambda: self._json(self._zones()),
            "api/watch": lambda: self._json(self._watch()),
            "api/notes": lambda: self._json(self._notes(query)),
            "api/stations": lambda: self._json(self._stations()),
            "api/ra": lambda: self._json(self._ra()),
            "api/activity": lambda: self._json(self._activity(query)),
            "api/timeline": lambda: self._json(self._timeline(query)),
            "api/push/config": lambda: self._json(self._push_config()),
            "api/health": lambda: self._json(
                self.poller.health() if self.poller else {"error": "not running"}),
        }.get(name)
        if handler is None:
            return self._send(404, b"Not found\n", "text/plain; charset=utf-8")
        handler()

    def _public(self, name: str) -> None:
        if name == "manifest.webmanifest":
            # The session goes into start_url only for a browser that is
            # already signed in — see the module docstring.
            ok, _ = self._auth({})
            session = make_session() if (ok and config.ADSB_WEB_TOKEN) else ""
            return self._send(200, _manifest(session), "application/manifest+json")
        if name in _ASSETS:
            fname, ctype = _ASSETS[name]
            # The page asks for app.js/app.css with ?v=<hash>, so they may be
            # cached hard; the service worker must always be revalidated.
            cache = ("no-cache" if name == "sw.js" else
                     "public, max-age=31536000, immutable" if name in _FONTS else
                     "public, max-age=86400")
            return self._send(200, _read_asset(fname), ctype, cache=cache)
        if name in ("icon.svg", "favicon.ico"):
            return self._send(200, _ICON_SVG, "image/svg+xml", cache="public, max-age=86400")
        size = {"icon-192.png": 192, "icon-512.png": 512, "apple-touch-icon.png": 180}[name]
        return self._send(200, _icon(size), "image/png", cache="public, max-age=86400")

    def _markers(self) -> None:
        # Static for the process lifetime and ~100 KB, so let the browser
        # keep it rather than re-sending it on every reload.
        self._send(200, _marker_shapes(), "application/json", cache="public, max-age=86400")

    # -- POST (push subscriptions only) -------------------------------------

    def do_POST(self):
        name, query = self._route()
        ok, _ = self._auth(query)
        if not ok:
            return self._json({"error": "forbidden"}, 403)
        if not self._same_origin():
            return self._json({"error": "cross-origin request refused"}, 403)
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            return self._json({"error": "expected application/json"}, 415)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > _MAX_BODY:
            return self._json({"error": "body too large"}, 413)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json({"error": "bad JSON"}, 400)

        push = self.push
        if name.startswith("api/push/") and (push is None or not push.enabled):
            return self._json({"error": "push notifications are not available"}, 503)
        try:
            if name == "api/push/subscribe":
                item = push.store.add(body.get("subscription") or {},
                                      body.get("categories") or None,
                                      label=str(body.get("label") or ""))
                return self._json({"ok": True, "categories": item["categories"]})
            if name == "api/push/unsubscribe":
                return self._json({"ok": push.store.remove(str(body.get("endpoint") or ""))})
            if name == "api/push/status":
                item = push.store.get(str(body.get("endpoint") or ""))
                return self._json({"subscribed": bool(item),
                                   "categories": item["categories"] if item else []})
            if name == "api/push/test":
                endpoint = str(body.get("endpoint") or "")
                if not push.store.get(endpoint):
                    return self._json({"error": "this device is not subscribed"}, 404)
                push.notifier.notify("test", "ATC Ops notifications are working",
                                     "You'll be told about the categories you picked.",
                                     tag="atc-test", only=endpoint)
                return self._json({"ok": True})
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        return self._json({"error": "not found"}, 404)

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            # Browsers always send Origin on a cross-site POST; its absence
            # means a same-origin or non-browser client.
            return True
        netloc = urlparse(origin).netloc.lower()
        allowed = {(self.headers.get("Host") or "").lower(),
                   (self.headers.get("X-Forwarded-Host") or "").lower()}
        if config.WEB_PUBLIC_URL:
            allowed.add(urlparse(config.WEB_PUBLIC_URL).netloc.lower())
        allowed.discard("")
        return netloc in allowed

    def _reject(self):
        self.send_response(405)
        self.send_header("Allow", "GET, HEAD, POST")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _reject

    # -- data -------------------------------------------------------------

    def _board(self) -> dict:
        if self.poller is None:
            return {"all": [], "military": [], "flagged": [], "zones": [], "zoned": [],
                    "tracks": 0, "source": "-"}
        board = self.poller.snapshot_board()
        return {
            "at": board["at"],
            "all": board["all"],
            "military": board["military"],
            "flagged": board.get("flagged", []),
            "zones": board["zones"],
            "zoned": board["zoned"],
            "tracks": board["tracks"],
            "source": board["source"],
        }

    def _zones(self) -> list:
        if self.poller is None:
            return []
        zs = self.poller.zones
        return [dict(z.as_dict(), enabled=zs.is_enabled(z)) for z in zs.all()]

    def _watch(self) -> list:
        """Zone events, emergencies and flagged radio callsigns, newest first."""
        if self.poller is None or self.poller.store is None:
            return []
        store = self.poller.store
        names = self.poller.zone_names()
        items = [
            {
                "at": e["at"], "kind": e["kind"], "hex": e["hex"],
                "title": f"{e['ident'] or e['hex'].upper()}"
                + (f" · {names.get(e['zone'], e['zone'])}" if e.get("zone") else ""),
                "detail": e["detail"],
            }
            for e in store.recent_events(80)
            if e["kind"] in ("zone_enter", "zone_exit", "zone_predict", "emergency")
        ]
        items += [
            {
                "at": m["at"], "kind": "radio", "hex": m["hex"],
                "title": f"{m['callsign']} on {m['icao']}"
                + (f" → {m['ident']}" if m["ident"] else ""),
                "detail": m["text"][:160],
            }
            for m in store.recent_mentions(80)
            if m["flagged"]
        ]
        items.sort(key=lambda x: -x["at"])
        return items[:40]

    def _events(self) -> list:
        if self.poller is None or self.poller.store is None:
            return []
        return self.poller.store.recent_events(50)

    @staticmethod
    def _stations() -> list:
        """The monitored radio positions, labelled once here for every view:
        ICAO plus facility ("YBBN TWR") and the position's full name."""
        return [{"icao": st["icao"], "code": st.get("code") or st["icao"],
                 "name": st.get("name") or st["icao"]} for st in config.STREAMS]

    def _notes(self, query) -> list:
        """Recent ATC transcripts, newest first."""
        if self.notes_provider is None:
            return []
        try:
            limit = int((query.get("limit") or [config.ADSB_WEB_NOTES])[0])
        except ValueError:
            limit = config.ADSB_WEB_NOTES
        try:
            return self.notes_provider(max(1, min(limit, 400)))
        except Exception:
            return []

    def _ra(self) -> dict:
        if self.ra_provider is None:
            return {"enabled": False}
        try:
            return self.ra_provider()
        except Exception as exc:
            return {"enabled": False, "error": str(exc)[:200]}

    def _activity(self, query) -> list:
        try:
            after = int((query.get("after") or ["0"])[0])
        except ValueError:
            after = 0
        if after <= 0:
            return activity.FEED.recent(80)[::-1]      # oldest first, like since()
        return activity.FEED.since(after)

    def _timeline(self, query) -> dict:
        hex_ = ((query.get("hex") or [""])[0]).strip().lower()
        if not re.fullmatch(r"~?[0-9a-f]{6}", hex_):
            return {"items": []}
        items = []
        if self.timeline_provider is not None:
            try:
                items = self.timeline_provider(hex_) or []
            except Exception:
                items = []
        if not items and self.poller is not None and self.poller.store is not None:
            icons = {"zone_enter": "🎯", "zone_exit": "↗️", "zone_predict": "⏱️",
                     "inbound": "🛬", "departure": "🛫", "landed": "🛬", "emergency": "🚨",
                     "appeared": "📡", "disappeared": "🔇", "position": "📍"}
            names = self.poller.zone_names()
            since = time.time() - 6 * 3600
            for e in self.poller.store.recent_events(30, hex_):
                if e["at"] < since:
                    continue
                zone = names.get(e.get("zone"), e.get("zone") or "")
                text = e["kind"].replace("_", " ") + (f" {zone}" if zone else "")
                items.append({"at": e["at"], "icon": icons.get(e["kind"], "•"),
                              "text": f"{text} · {e['detail']}"[:160]})
            for m in self.poller.store.recent_mentions(200):
                if m.get("hex") == hex_ and m["at"] >= since:
                    items.append({"at": m["at"], "icon": "📻",
                                  "text": f"heard on {m['icao']}: “{m['text'][:90]}”"})
            items.sort(key=lambda i: i["at"])
        return {"items": items[-20:]}

    def _push_config(self) -> dict:
        import webpush
        push = self.push
        out = {"enabled": bool(push and push.enabled), "categories": webpush.CATEGORIES,
               "defaults": list(webpush.DEFAULT_CATEGORIES), "publicKey": "", "reason": ""}
        if push is None or not push.enabled:
            out["reason"] = (push.reason if push is not None else "") or \
                "Push notifications are switched off on the tracker."
            return out
        out["publicKey"] = push.vapid.public_key
        return out


class _PushBridge:
    """What the handler needs from webpush, built once by serve()."""

    def __init__(self, store=None, notifier=None, vapid=None, enabled=False, reason=""):
        self.store, self.notifier, self.vapid = store, notifier, vapid
        self.enabled, self.reason = enabled, reason


def tailscale_ip() -> str:
    """This host's Tailscale address, or "" if it has none.

    Tailscale hands out addresses from the 100.64.0.0/10 CGNAT range, so
    scanning the interface list is more reliable than shelling out to the
    `tailscale` binary — which lives in three different places on macOS
    depending on whether it came from the App Store, Homebrew, or the
    standalone package.
    """
    try:
        out = subprocess.run(
            ["ifconfig"], capture_output=True, text=True, timeout=5
        ).stdout
    except Exception:
        return ""
    for m in re.finditer(r"inet (100\.(\d+)\.\d+\.\d+)", out):
        second = int(m.group(2))
        if 64 <= second <= 127:          # 100.64/10, not 100.0/8 generally
            return m.group(1)
    return ""


def resolve_bind() -> tuple:
    """Turn ADSB_WEB_BIND into (address, note).

    Supports the literal "tailscale", which resolves to this host's Tailscale
    address. That is the setting worth wanting: reachable from your other
    devices, invisible to the coffee-shop wifi. See bind_addresses(), which
    pairs it with loopback. Falls back to loopback rather than to 0.0.0.0 if
    Tailscale is not up, because silently binding to every interface is not a
    reasonable thing to do on someone's behalf.
    """
    want = (config.ADSB_WEB_BIND or "").strip()
    if want.lower() not in ("tailscale", "ts"):
        return want or "127.0.0.1", ""
    ip = tailscale_ip()
    if ip:
        return ip, "reachable on your Tailnet and on this machine — not on the local network"
    return "127.0.0.1", "Tailscale not detected — bound to loopback instead"


def access_urls(bound: str) -> list:
    """Every URL this dashboard can actually be reached on."""
    port = config.ADSB_WEB_PORT
    token = f"?token={config.ADSB_WEB_TOKEN}" if config.ADSB_WEB_TOKEN else ""
    urls = []
    if bound in ("0.0.0.0", "::", ""):
        urls.append(f"http://localhost:{port}/{token}")
        ts = tailscale_ip()
        if ts:
            urls.append(f"http://{ts}:{port}/{token}   (Tailscale)")
        try:
            lan = socket.gethostbyname(socket.gethostname())
            if lan and not lan.startswith("127."):
                urls.append(f"http://{lan}:{port}/{token}   (LAN)")
        except Exception:
            pass
    elif bound.startswith("100."):
        urls.append(f"http://{bound}:{port}/{token}   (Tailscale)")
    elif bound.startswith("127."):
        urls.append(f"http://localhost:{port}/{token}")
    else:
        urls.append(f"http://{bound}:{port}/{token}")
    return urls


def bind_addresses() -> tuple:
    """Every address to listen on, plus a note. Usually one; two for Tailscale.

    Binding to the Tailscale address alone is the safe choice, but it also
    means the machine running the tracker cannot open the map on localhost —
    which is exactly where you are when you are looking at the terminal. So
    "tailscale" listens on both the Tailnet address and loopback, and on
    nothing else. 0.0.0.0 remains available for anyone who wants it.
    """
    bind, note = resolve_bind()
    if bind.startswith("100.") and 64 <= int(bind.split(".")[1]) <= 127:
        return ("127.0.0.1", bind), note
    return (bind,), note


def make_handler(poller, notes_provider=None, ra_provider=None, timeline_provider=None,
                 push=None):
    """A request handler class bound to this tracker's data sources."""
    attrs = {"poller": poller, "push": push}
    # staticmethod so each attribute stays a plain callable rather than
    # binding `self` when accessed through the handler instance.
    for name, fn in (("notes_provider", notes_provider), ("ra_provider", ra_provider),
                     ("timeline_provider", timeline_provider)):
        if fn is not None:
            attrs[name] = staticmethod(fn)
    return type("_BoundHandler", (_Handler,), attrs)


def serve(poller, stop_event=None, on_log=None, notes_provider=None,
          ra_provider=None, timeline_provider=None, push=None) -> None:
    """Run the web app until stop_event is set. Intended as a thread body.

    push is a _PushBridge (see make_push_bridge) or None.
    """
    handler = make_handler(poller, notes_provider, ra_provider, timeline_provider, push)
    addresses, note = bind_addresses()

    servers = []
    for addr in addresses:
        try:
            httpd = ThreadingHTTPServer((addr, config.ADSB_WEB_PORT), handler)
            httpd.daemon_threads = True
            servers.append((addr, httpd))
        except OSError as exc:
            if on_log:
                on_log(f"Web app could not listen on {addr}:{config.ADSB_WEB_PORT}: {exc}", True)
    if not servers:
        return

    if on_log:
        if config.WEB_PUBLIC_URL:
            token = f"?token={config.ADSB_WEB_TOKEN}" if config.ADSB_WEB_TOKEN else ""
            on_log(f"ATC Ops web app  →  {config.WEB_PUBLIC_URL.rstrip('/')}/{token}   (HTTPS)")
        for addr, _ in servers:
            for url in access_urls(addr):
                on_log(f"ATC Ops web app  →  {url}")
        if note:
            on_log(f"ATC Ops web app  {note}")
        if any(a in ("0.0.0.0", "::") for a, _ in servers):
            on_log("The web app is bound to every interface. Set ADSB_WEB_BIND=tailscale "
                   "to restrict it to your Tailnet plus loopback.", True)
        if not config.ADSB_WEB_TOKEN and any(not a.startswith("127.") for a, _ in servers):
            on_log("The web app has no ADSB_WEB_TOKEN set — anyone who can reach "
                   "the port can view it.", True)
        if not config.WEB_PUBLIC_URL:
            on_log("Phone notifications need HTTPS: run `tailscale serve --bg --https=8443 "
                   f"http://127.0.0.1:{config.ADSB_WEB_PORT}` and set WEB_PUBLIC_URL "
                   "(see README → Web app).")

    if stop_event is not None:
        threading.Thread(
            target=lambda: (stop_event.wait(), [s.shutdown() for _, s in servers]),
            daemon=True,
            name="adsb-web-stop",
        ).start()

    # Each listener needs its own serve_forever; run all but the last on their
    # own threads and keep this one for the last so serve() still blocks.
    for addr, httpd in servers[:-1]:
        threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.5},
            daemon=True,
            name=f"adsb-web-{addr}",
        ).start()
    try:
        servers[-1][1].serve_forever(poll_interval=0.5)
    finally:
        for _, httpd in servers:
            httpd.server_close()


def make_push_bridge(on_log=None):
    """Build the push pieces from config. Never raises; returns a _PushBridge."""
    try:
        import webpush
    except Exception as exc:                       # pragma: no cover
        return _PushBridge(reason=f"webpush unavailable: {exc}")
    if not config.WEBPUSH_ENABLED:
        return _PushBridge(reason="Push notifications are switched off (WEBPUSH_ENABLED=0).")
    if not webpush.AVAILABLE:
        return _PushBridge(reason="The tracker is missing the `cryptography` package "
                                  "(pip install -r requirements.txt).")
    try:
        vapid = webpush.Vapid(config.WEBPUSH_VAPID_FILE)
        store = webpush.PushStore(config.WEBPUSH_SUBS_FILE)
        notifier = webpush.PushNotifier(store, vapid, config.WEBPUSH_SUBJECT,
                                        on_log=on_log, per_minute=config.WEBPUSH_MAX_PER_MIN)
        notifier.start()
    except Exception as exc:
        if on_log:
            on_log(f"Web push disabled: {exc}", True)
        return _PushBridge(reason=f"Push set-up failed: {exc}")
    return _PushBridge(store=store, notifier=notifier, vapid=vapid, enabled=True)

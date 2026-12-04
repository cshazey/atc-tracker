"""Offline checks for adsb_web.py: sign-in, sessions, routes, CSRF guards.

Starts the real handler on a random loopback port with a fake poller.

    python3 test_web.py
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

import config

config.ADSB_WEB_TOKEN = "s3cret-test-token"
config.WEB_PUBLIC_URL = ""

import adsb_web as A  # noqa: E402
import webpush  # noqa: E402

failures: list = []


def check(label: str, got, want) -> None:
    if got == want:
        print(f"  ok    {label}")
    else:
        print(f"  FAIL  {label}\n          got  {got!r}\n          want {want!r}")
        failures.append(label)


class FakeStore:
    def recent_events(self, limit=20, hex_=""):
        return [{"at": 1e10, "kind": "zone_enter", "hex": "7c5c42", "ident": "SIC",
                 "zone": "gc", "detail": "FL050"}]

    def recent_mentions(self, limit=20, callsign=""):
        return []


class FakePoller:
    store = FakeStore()
    zones = None

    def snapshot_board(self):
        row = {"hex": "7c5c42", "flight": "SIC", "lat": -28.0, "lon": 153.5, "in_zone": False}
        return {"at": 1.0, "all": [row], "military": [], "flagged": [row], "zones": [],
                "zoned": [], "tracks": 1, "source": "adsb.fi"}

    def zone_names(self):
        return {"gc": "Gold Coast CTR"}

    def health(self):
        return {"ok": True}


tmp = tempfile.mkdtemp()
push = A._PushBridge(reason="off")
if webpush.AVAILABLE:
    store = webpush.PushStore(os.path.join(tmp, "subs.json"))
    vapid = webpush.Vapid(os.path.join(tmp, "vapid.pem"))
    sent = []

    class FakeNotifier:
        def notify(self, *a, **kw):
            sent.append((a, kw))

    push = A._PushBridge(store=store, notifier=FakeNotifier(), vapid=vapid, enabled=True)

handler = A.make_handler(
    FakePoller(), notes_provider=lambda n: [{"text": "hello"}] * min(n, 3),
    ra_provider=lambda: {"enabled": True, "state": "today"},
    timeline_provider=lambda h: [{"at": 1, "icon": "x", "text": "first tracked"}] if h == "7c5c42" else [],
    push=push,
)
httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
PORT = httpd.server_address[1]
HOST = f"127.0.0.1:{PORT}"


def req(method, path, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, data


print("Sign-in")
st, h, _ = req("GET", "/")
check("no credentials → 403", st, 403)
st, h, _ = req("GET", "/api/aircraft")
check("API without credentials → 403", st, 403)
st, h, _ = req("GET", "/?token=wrong")
check("wrong token → 403", st, 403)
st, h, _ = req("GET", f"/?token={config.ADSB_WEB_TOKEN}")
check("right token → redirect", st, 303)
check("…to a clean URL", h.get("location"), "./")
cookie = h.get("set-cookie", "")
check("cookie is HttpOnly + SameSite", "HttpOnly" in cookie and "SameSite=Lax" in cookie, True)
check("cookie not Secure over plain http", "Secure" in cookie, False)
session = cookie.split(";")[0].split("=", 1)[1]
check("cookie holds a session, not the token", config.ADSB_WEB_TOKEN in cookie, False)
st, h, body = req("GET", "/", {"Cookie": f"atc_session={session}"})
check("cookie opens the app", st, 200)
check("page rendered with placeholders filled", b"__ASSETV__" not in body and b"ATC Ops" in body, True)
check("CSP set", "frame-ancestors 'none'" in h.get("content-security-policy", ""), True)
st, _, _ = req("GET", "/", {"Cookie": "atc_session=v1.9999999999.deadbeef"})
check("forged session → 403", st, 403)
st, _, _ = req("GET", "/", {"Cookie": f"atc_session={A.make_session(now=1)}"})
check("expired session → 403", st, 403)
st, h, _ = req("GET", f"/?s={session}")
check("?s= session (home-screen start_url) → redirect + cookie", (st, "atc_session=" in h.get("set-cookie", "")),
      (303, True))
st, h, _ = req("GET", f"/?token={config.ADSB_WEB_TOKEN}", {"X-Forwarded-Proto": "https"})
check("cookie Secure behind HTTPS proxy", "Secure" in h.get("set-cookie", ""), True)

print("Public assets")
for path, ctype in (("/app.js", "text/javascript"), ("/app.css", "text/css"), ("/sw.js", "text/javascript"),
                    ("/icon-192.png", "image/png"), ("/apple-touch-icon.png", "image/png"),
                    ("/icon.svg", "image/svg+xml")):
    st, h, body = req("GET", path)
    check(f"{path} served", (st, h.get("content-type", "").split(";")[0], len(body) > 50), (200, ctype, True))
for font in ("bricolage-grotesque-latin", "plus-jakarta-sans-latin", "jetbrains-mono-latin"):
    st, h, body = req("GET", f"/{font}.woff2")
    check(f"{font} served as a font", (st, h.get("content-type"), body[:4]), (200, "font/woff2", b"wOF2"))
check("fonts cached hard", "immutable" in (h.get("cache-control") or ""), True)
st, h, body = req("GET", "/icon-512.png")
check("PNG signature", body[:8], b"\x89PNG\r\n\x1a\n")
st, h, body = req("GET", "/sw.js")
check("sw.js always revalidated", h.get("cache-control"), "no-cache")
st, h, body = req("GET", "/manifest.webmanifest")
m = json.loads(body)
check("anonymous manifest has no session", m["start_url"], "./")
st, h, body = req("GET", "/manifest.webmanifest", {"Cookie": f"atc_session={session}"})
m = json.loads(body)
check("signed-in manifest carries a session",
      m["start_url"].startswith("./?s=v1.") and A.check_session(m["start_url"][5:]), True)
check("manifest standalone", m["display"], "standalone")
st, _, _ = req("GET", "/../config.py")
check("no file serving", st, 403)
st, _, _ = req("GET", "/web/index.html", {"Cookie": f"atc_session={session}"})
check("index.html via other path is the page, not a file read", st, 200)
st, _, _ = req("GET", "/api/nope", {"Cookie": f"atc_session={session}"})
check("unknown API → 404", st, 404)

print("API")
auth = {"Cookie": f"atc_session={session}"}
st, _, body = req("GET", "/api/aircraft", auth)
check("aircraft includes flagged", json.loads(body)["flagged"][0]["hex"], "7c5c42")
st, _, body = req("GET", "/api/notes?limit=9999", auth)
check("notes provider called (capped)", len(json.loads(body)), 3)
st, _, body = req("GET", "/api/stations", auth)
check("stations labelled ICAO + facility", {x["icao"]: x["code"] for x in json.loads(body)},
      {"YBCG": "YBCG CTR", "YBCG_TWR": "YBCG TWR", "YSPT": "YSPT CTAF", "YBBN": "YBBN TWR"})
check("stations need sign-in", req("GET", "/api/stations")[0], 403)
st, _, body = req("GET", "/api/ra", auth)
check("ra provider", json.loads(body)["state"], "today")
st, _, body = req("GET", "/api/timeline?hex=7c5c42", auth)
check("timeline from cards", json.loads(body)["items"][0]["text"], "first tracked")
st, _, body = req("GET", "/api/timeline?hex=abcdef", auth)
check("timeline falls back to stored events", json.loads(body)["items"][0]["icon"], "🎯")
st, _, body = req("GET", "/api/timeline?hex=../../x", auth)
check("timeline rejects junk hex", json.loads(body), {"items": []})
import activity  # noqa: E402
activity.publish("military", "\U0001f6e1 \U0001f4c5 SIC first seen", "11:30 \u2192 13:45", level=1, hex_="7c5c42")
st, _, body = req("GET", "/api/activity?after=0", auth)
items = json.loads(body)
check("activity feed (emoji stripped for the app and push)", items[-1]["title"], "SIC first seen")
check("…arrows in text survive", items[-1]["body"], "11:30 \u2192 13:45")
st, _, body = req("GET", f"/api/activity?after={items[-1]['id']}", auth)
check("activity since", json.loads(body), [])
st, _, body = req("GET", "/api/push/config", auth)
cfg = json.loads(body)
check("push config", (cfg["enabled"], len(cfg["publicKey"]) > 80) if webpush.AVAILABLE else True,
      (True, True) if webpush.AVAILABLE else True)

print("POST guards")
sub_body = json.dumps({"subscription": {"endpoint": "https://web.push.apple.com/abc", "keys": {
    "p256dh": "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
    "auth": "BTBZMqHH6r4Tts7J_aSIgg"}}, "categories": ["military"]})
jh = dict(auth, **{"Content-Type": "application/json"})
st, _, _ = req("POST", "/api/push/subscribe", {"Content-Type": "application/json"}, sub_body)
check("POST without session → 403", st, 403)
st, _, _ = req("POST", "/api/push/subscribe", dict(jh, Origin="https://evil.example"), sub_body)
check("cross-origin POST → 403", st, 403)
st, _, _ = req("POST", "/api/push/subscribe", dict(auth, **{"Content-Type": "text/plain"}), sub_body)
check("form-style content type → 415", st, 415)
st, _, _ = req("POST", "/api/push/subscribe", dict(jh, **{"Content-Length": "999999"}), "{}")
check("oversized body → 413", st, 413)
st, _, _ = req("POST", "/api/push/subscribe", jh, "not json")
check("bad JSON → 400", st, 400)
if webpush.AVAILABLE:
    st, _, body = req("POST", "/api/push/subscribe", dict(jh, Origin=f"http://{HOST}"), sub_body)
    check("same-origin subscribe", (st, json.loads(body).get("categories")), (200, ["military"]))
    ep = json.dumps({"endpoint": "https://web.push.apple.com/abc"})
    st, _, body = req("POST", "/api/push/status", jh, ep)
    check("status", json.loads(body)["subscribed"], True)
    st, _, body = req("POST", "/api/push/test", jh, ep)
    check("test send targets this device only", (st, sent[-1][1].get("only")), (200, "https://web.push.apple.com/abc"))
    st, _, body = req("POST", "/api/push/subscribe", jh, json.dumps({"subscription": {
        "endpoint": "https://attacker.example/x", "keys": {}}}))
    check("arbitrary endpoint refused", st, 400)
    st, _, body = req("POST", "/api/push/unsubscribe", jh, ep)
    check("unsubscribe", json.loads(body)["ok"], True)
st, _, _ = req("DELETE", "/api/push/subscribe", jh)
check("other methods → 405", st, 405)

httpd.shutdown()
print()
if failures:
    print(f"FAILED — {len(failures)} check(s)")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("✅ all web app checks passed")

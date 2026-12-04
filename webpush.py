"""Web Push notifications to the installed web app (phone home screen).

Standard Web Push — RFC 8030 delivery, RFC 8291 message encryption
(aes128gcm), RFC 8292 VAPID — implemented on `cryptography` alone. The usual
library (pywebpush) drags in aiohttp and friends; the whole protocol is ~100
lines, and test_webpush.py checks it byte-for-byte against RFC 8291's own
worked example.

How it fits together:

  * The browser (iOS 16.4+ once the app is added to the home screen, or any
    desktop browser) subscribes with our VAPID public key and posts the
    subscription to /api/push/subscribe. The page must be served over HTTPS
    for that — see "Web app" in the README (Tailscale serve does it).
  * Subscriptions live in data/push_subscriptions.json with the categories
    each device wants. The file is git-ignored: an endpoint plus its keys is
    enough to send that device a notification.
  * activity.publish() calls notify(); a worker thread encrypts and POSTs to
    each subscribed push service, dropping subscriptions the service says
    are gone (404/410).

Nothing here ever blocks a caller: notify() only enqueues.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import struct
import threading
import time
from typing import Callable, Optional
from urllib.parse import urlparse

import requests

try:  # optional: the tracker runs fine without push
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    AVAILABLE = True
except Exception:  # pragma: no cover - depends on the environment
    AVAILABLE = False

CATEGORIES = {
    "emergency": "Emergencies — MAYDAY / PAN, 7700/7600/7500 squawks",
    "military": "Military aircraft — first seen, zone entries, callsigns on radio",
    "restricted": "Evans Head / restricted areas — NOTAM published, reminders, active, ended",
    "airspace": "Other flagged aircraft entering watched airspace (police, rescue, warbirds)",
    "radio": "Interest-tier radio calls (keywords)",
}
DEFAULT_CATEGORIES = ("emergency", "military", "restricted")
MAX_SUBSCRIPTIONS = 25
_RECORD_SIZE = 4096


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    text = (text or "").strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ---------------------------------------------------------------------------
# RFC 8291 message encryption
# ---------------------------------------------------------------------------

def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def _raw_public(key) -> bytes:
    return key.public_bytes(serialization.Encoding.X962,
                            serialization.PublicFormat.UncompressedPoint)


def encrypt(payload: bytes, p256dh: str, auth: str, salt: Optional[bytes] = None,
            server_key=None) -> bytes:
    """aes128gcm body for one push message (single record).

    `salt` and `server_key` exist for the RFC test vector; leave them out.
    """
    ua_public = b64u_decode(p256dh)
    auth_secret = b64u_decode(auth)
    if len(ua_public) != 65 or len(auth_secret) < 16:
        raise ValueError("bad subscription keys")
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    as_key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_public = _raw_public(as_key.public_key())
    shared = as_key.exchange(ec.ECDH(), ua_key)
    salt = salt or os.urandom(16)

    ikm = _hkdf(auth_secret, shared, b"WebPush: info\x00" + ua_public + as_public, 32)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    if len(payload) > _RECORD_SIZE - 17 - 86:
        raise ValueError("payload too large for one record")
    # 0x02 = padding delimiter of the last (only) record.
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + struct.pack("!I", _RECORD_SIZE) + bytes([len(as_public)]) + as_public
    return header + ciphertext


# ---------------------------------------------------------------------------
# RFC 8292 VAPID
# ---------------------------------------------------------------------------

class Vapid:
    """The server's signing key. Generated once, kept in a git-ignored file."""

    def __init__(self, path: str):
        self.path = path
        self._key = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._key is not None:
                return self._key
            try:
                with open(self.path, "rb") as fh:
                    self._key = serialization.load_pem_private_key(fh.read(), password=None)
            except (OSError, ValueError):
                self._key = ec.generate_private_key(ec.SECP256R1())
                pem = self._key.private_bytes(
                    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "wb") as fh:
                    fh.write(pem)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            return self._key

    @property
    def public_key(self) -> str:
        """applicationServerKey for PushManager.subscribe(), base64url."""
        return b64u(_raw_public(self._load().public_key()))

    def header(self, endpoint: str, subject: str, ttl: int = 12 * 3600) -> str:
        parsed = urlparse(endpoint)
        claims = {"aud": f"{parsed.scheme}://{parsed.netloc}",
                  "exp": int(time.time()) + ttl, "sub": subject}
        head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        body = b64u(json.dumps(claims, separators=(",", ":")).encode())
        signing_input = f"{head}.{body}".encode("ascii")
        der = self._load().sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        sig = b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return f"vapid t={head}.{body}.{sig}, k={self.public_key}"


# ---------------------------------------------------------------------------
# Subscriptions
# ---------------------------------------------------------------------------

# The tracker POSTs to whatever endpoint a browser registers, so only the
# real push services are accepted — a subscription cannot point it at an
# arbitrary host (or at something on the Tailnet).
_PUSH_HOST_SUFFIXES = (
    "push.apple.com",                     # Safari / iOS home-screen apps
    "fcm.googleapis.com",                 # Chrome, Edge, Android
    "push.services.mozilla.com",          # Firefox
    "notify.windows.com",                 # legacy Edge
)


def _valid_endpoint(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    return (p.scheme == "https" and len(url) < 1024 and p.port in (None, 443)
            and any(host == s or host.endswith("." + s) for s in _PUSH_HOST_SUFFIXES))


class PushStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._subs: dict = {}
        try:
            with open(path, encoding="utf-8") as fh:
                for item in json.load(fh).get("subscriptions", []):
                    if _valid_endpoint(item.get("endpoint", "")):
                        self._subs[item["endpoint"]] = item
        except (OSError, ValueError, AttributeError):
            pass

    def _save_locked(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"subscriptions": list(self._subs.values())}, fh, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def add(self, sub: dict, categories=None, label: str = "") -> dict:
        endpoint = str(sub.get("endpoint", ""))
        keys = sub.get("keys") or {}
        p256dh, auth = str(keys.get("p256dh", "")), str(keys.get("auth", ""))
        if not _valid_endpoint(endpoint):
            raise ValueError("endpoint must be an https URL")
        try:
            if len(b64u_decode(p256dh)) != 65 or len(b64u_decode(auth)) < 16:
                raise ValueError
        except Exception:
            raise ValueError("bad subscription keys") from None
        cats = [c for c in (categories or DEFAULT_CATEGORIES) if c in CATEGORIES]
        with self._lock:
            if endpoint not in self._subs and len(self._subs) >= MAX_SUBSCRIPTIONS:
                raise ValueError("too many subscribed devices")
            item = {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth},
                    "categories": cats, "label": label[:60],
                    "created": self._subs.get(endpoint, {}).get("created", time.time())}
            self._subs[endpoint] = item
            self._save_locked()
            return dict(item)

    def remove(self, endpoint: str) -> bool:
        with self._lock:
            if self._subs.pop(endpoint, None) is None:
                return False
            self._save_locked()
            return True

    def get(self, endpoint: str) -> Optional[dict]:
        with self._lock:
            item = self._subs.get(endpoint)
            return dict(item) if item else None

    def all(self) -> list:
        with self._lock:
            return [dict(v) for v in self._subs.values()]

    def __len__(self) -> int:
        with self._lock:
            return len(self._subs)


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

class PushNotifier:
    """Queue + worker that fans one notification out to subscribed devices."""

    def __init__(self, store: PushStore, vapid: Vapid, subject: str,
                 on_log: Optional[Callable[[str, bool], None]] = None,
                 post: Optional[Callable] = None, per_minute: int = 30):
        self.store = store
        self.vapid = vapid
        self.subject = subject
        self._on_log = on_log
        self._post = post or (lambda url, **kw: requests.post(url, **kw))
        self._queue: queue.Queue = queue.Queue(maxsize=200)
        self._stop = threading.Event()
        self._per_minute = per_minute
        self._sent_times: list = []
        self.sent = 0
        self.failed = 0
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._worker, daemon=True, name="webpush")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _log(self, msg: str, warn: bool = False) -> None:
        if self._on_log:
            try:
                self._on_log(msg, warn)
            except Exception:
                pass

    def notify(self, category: str, title: str, body: str = "", url: str = "",
               tag: str = "", urgent: bool = False, only: Optional[str] = None) -> None:
        """Enqueue; never blocks. `only` targets one endpoint (test sends)."""
        if not AVAILABLE:
            return
        msg = {"category": category, "title": title[:120], "body": body[:400],
               "url": url, "tag": tag[:64], "urgent": bool(urgent), "only": only,
               "ts": time.time()}
        try:
            self._queue.put_nowait(msg)
        except queue.Full:
            self._log("Web push queue full — dropping a notification", True)

    def _rate_ok(self, urgent: bool) -> bool:
        now = time.time()
        self._sent_times = [t for t in self._sent_times if now - t < 60]
        if urgent or len(self._sent_times) < self._per_minute:
            self._sent_times.append(now)
            return True
        return False

    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                msg = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.deliver(msg)
            except Exception as exc:  # never let the worker die
                self._log(f"Web push failed: {exc}", True)

    def deliver(self, msg: dict) -> int:
        """Send one message now; returns how many devices accepted it."""
        if not self._rate_ok(msg.get("urgent", False)):
            return 0
        payload = json.dumps({k: msg.get(k) for k in ("title", "body", "url", "tag", "category", "ts", "urgent")},
                             separators=(",", ":")).encode("utf-8")
        ok = 0
        for sub in self.store.all():
            if msg.get("only") and sub["endpoint"] != msg["only"]:
                continue
            if not msg.get("only") and msg["category"] not in sub.get("categories", ()):
                continue
            try:
                body = encrypt(payload, sub["keys"]["p256dh"], sub["keys"]["auth"])
                headers = {
                    "Authorization": self.vapid.header(sub["endpoint"], self.subject),
                    "Content-Encoding": "aes128gcm",
                    "Content-Type": "application/octet-stream",
                    "TTL": "3600" if msg.get("urgent") else "900",
                    "Urgency": "high" if msg.get("urgent") else "normal",
                }
                if msg.get("tag"):
                    # Collapses an older undelivered message with the same tag.
                    headers["Topic"] = "".join(c for c in msg["tag"] if c.isalnum())[:32] or "atc"
                resp = self._post(sub["endpoint"], data=body, headers=headers, timeout=10)
                code = getattr(resp, "status_code", 0)
                if code in (404, 410):
                    self.store.remove(sub["endpoint"])
                    self._log("Web push: a device unsubscribed (removed)")
                elif 200 <= code < 300:
                    ok += 1
                else:
                    self.failed += 1
                    self._log(f"Web push HTTP {code}: {getattr(resp, 'text', '')[:160]}", True)
            except Exception as exc:
                self.failed += 1
                self._log(f"Web push error: {exc}", True)
        self.sent += ok
        return ok

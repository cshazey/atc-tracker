"""Offline checks for webpush.py: RFC 8291 encryption, VAPID, subscriptions.

    python3 test_webpush.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile

import webpush as W

failures: list = []


def check(label: str, got, want) -> None:
    if got == want:
        print(f"  ok    {label}")
    else:
        print(f"  FAIL  {label}\n          got  {got!r}\n          want {want!r}")
        failures.append(label)


if not W.AVAILABLE:
    print("cryptography is not installed — pip install -r requirements.txt")
    sys.exit(1)

from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature  # noqa: E402

print("RFC 8291 Appendix A test vector")
as_private = int.from_bytes(W.b64u_decode("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big")
server_key = ec.derive_private_key(as_private, ec.SECP256R1())
body = W.encrypt(
    b"When I grow up, I want to be a watermelon",
    "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
    "BTBZMqHH6r4Tts7J_aSIgg",
    salt=W.b64u_decode("DGv6ra1nlYgDCS1FRnbzlw"),
    server_key=server_key,
)
check("ciphertext matches the RFC byte for byte", W.b64u(body),
      "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vC"
      "YLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXL"
      "WyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")

ua_key = ec.generate_private_key(ec.SECP256R1())
ua_pub = W.b64u(W._raw_public(ua_key.public_key()))
auth = W.b64u(os.urandom(16))
check("fresh salt per message", W.encrypt(b"x", ua_pub, auth)[:16] != W.encrypt(b"x", ua_pub, auth)[:16], True)
try:
    W.encrypt(b"x" * 5000, ua_pub, auth)
    check("oversized payload refused", False, True)
except ValueError:
    check("oversized payload refused", True, True)

tmp = tempfile.mkdtemp()

print("VAPID")
vapid = W.Vapid(os.path.join(tmp, "vapid.pem"))
pub = vapid.public_key
check("public key is a raw P-256 point", len(W.b64u_decode(pub)), 65)
check("key file is private", oct(os.stat(vapid.path).st_mode & 0o777), "0o600")
check("key survives a restart", W.Vapid(vapid.path).public_key, pub)
hdr = vapid.header("https://web.push.apple.com/abc", "mailto:x@example.com")
check("header shape", hdr.startswith("vapid t=") and hdr.endswith(f", k={pub}"), True)
jwt = hdr[len("vapid t="):].split(",")[0]
head, claims, sig = jwt.split(".")
claims = json.loads(W.b64u_decode(claims))
check("aud is the push service origin", claims["aud"], "https://web.push.apple.com")
check("sub", claims["sub"], "mailto:x@example.com")
raw = W.b64u_decode(sig)
pubkey = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), W.b64u_decode(pub))
try:
    pubkey.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                  f"{head}.{jwt.split('.')[1]}".encode(), ec.ECDSA(hashes.SHA256()))
    check("ES256 signature verifies", True, True)
except Exception as exc:
    check("ES256 signature verifies", repr(exc), True)

print("Subscription store")
store = W.PushStore(os.path.join(tmp, "subs.json"))
apple = {"endpoint": "https://web.push.apple.com/QGx", "keys": {"p256dh": ua_pub, "auth": auth}}


def refused(sub, label):
    try:
        store.add(sub)
        check(label, "accepted", "refused")
    except ValueError:
        check(label, "refused", "refused")


refused({"endpoint": "http://web.push.apple.com/x", "keys": apple["keys"]}, "plain http refused")
refused({"endpoint": "https://evil.example.com/x", "keys": apple["keys"]}, "non-push host refused")
refused({"endpoint": "https://web.push.apple.com.evil.com/x", "keys": apple["keys"]}, "suffix trick refused")
refused({"endpoint": "https://100.64.0.1/x", "keys": apple["keys"]}, "Tailnet address refused")
refused({"endpoint": apple["endpoint"], "keys": {"p256dh": "AAAA", "auth": auth}}, "bad key refused")
item = store.add(apple, ["military", "bogus"], label="iPhone")
check("unknown categories dropped", item["categories"], ["military"])
check("defaults when none chosen", store.add(apple)["categories"], list(W.DEFAULT_CATEGORIES))
check("re-subscribe replaces, not duplicates", len(store), 1)
check("store file is private", oct(os.stat(store.path).st_mode & 0o777), "0o600")
check("persists", len(W.PushStore(store.path)), 1)
store.add({"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": apple["keys"]}, ["radio"])

print("Delivery")
posted = []


class Resp:
    def __init__(self, code):
        self.status_code, self.text = code, ""


codes = {}


def fake_post(url, data=None, headers=None, timeout=None):
    posted.append((url, headers))
    return Resp(codes.get(url, 201))


n = W.PushNotifier(store, vapid, "mailto:x@example.com", post=fake_post, per_minute=2)
check("category filter: emergency reaches the iPhone default set",
      n.deliver({"category": "emergency", "title": "t", "body": "", "url": "", "tag": "", "ts": 0}), 1)
check("…and only the iPhone", [u for u, _ in posted], [apple["endpoint"]])
check("aes128gcm header", posted[-1][1]["Content-Encoding"], "aes128gcm")
posted.clear()
check("radio reaches only the Chrome device",
      n.deliver({"category": "radio", "title": "t", "body": "", "url": "", "tag": "", "ts": 0}), 1)
check("rate limit holds back the third in a minute",
      n.deliver({"category": "radio", "title": "t", "body": "", "url": "", "tag": "", "ts": 0}), 0)
check("urgent ignores the rate limit",
      n.deliver({"category": "emergency", "title": "t", "body": "", "url": "", "tag": "e-7c", "ts": 0,
                 "urgent": True}), 1)
check("urgent is sent high priority", posted[-1][1]["Urgency"], "high")
check("tag becomes a Topic", posted[-1][1]["Topic"], "e7c")
check("test send bypasses categories",
      n.deliver({"category": "test", "title": "t", "body": "", "url": "", "tag": "", "ts": 0,
                 "only": apple["endpoint"], "urgent": True}), 1)
codes[apple["endpoint"]] = 410
n.deliver({"category": "emergency", "title": "t", "body": "", "url": "", "tag": "", "ts": 0, "urgent": True})
check("410 Gone removes the subscription", store.get(apple["endpoint"]), None)

print()
if failures:
    print(f"FAILED — {len(failures)} check(s)")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("✅ all web push checks passed")

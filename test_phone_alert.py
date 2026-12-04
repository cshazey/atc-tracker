#!/usr/bin/env python3
"""Tests for phone_alert.py (Pushover / ntfy alarms). No network: posts are captured.

Run:  venv/bin/python test_phone_alert.py
"""

import sys

import phone_alert as P

failures: list = []


def check(label, got, want):
    if got != want:
        failures.append(label)
        print(f"  FAIL  {label}: got {got!r}, want {want!r}")
    else:
        print(f"  ok    {label}")


class Resp:
    def __init__(self, code=200, body=None):
        self.status_code = code
        self._body = body or {"status": 1}

    def json(self):
        return self._body


sent = []


def fake_post(url, **kw):
    sent.append((url, kw))
    return Resp()


def alerter(**kw):
    base = dict(pushover_token="app", pushover_user="usr", post=fake_post,
                public_url="https://mac.example.ts.net:8443", on_log=lambda *a: None)
    base.update(kw)
    return P.PhoneAlerter(**base)


item = lambda cat, level=1, **kw: dict({"category": cat, "level": level, "title": "T",  # noqa: E731
                                         "body": "B", "url": "", "at": 1000.0}, **kw)

print("\nConfiguration")
check("nothing configured is off", P.PhoneAlerter().enabled, False)
check("Pushover needs both keys", P.PhoneAlerter(pushover_token="a").enabled, False)
check("Pushover on", alerter().services(), ["Pushover"])
check("ntfy needs a topic", P.PhoneAlerter(ntfy_url="https://ntfy.sh").enabled, False)
check("ntfy on", P.PhoneAlerter(ntfy_url="https://ntfy.sh/atc-abc").services(), ["ntfy"])

print("\nWhat rings")
a = alerter()
check("military rings", a.level_for(item("military"), now=0), P.ALARM)
check("emergency rings", a.level_for(item("emergency", 2), now=0), P.ALARM)
check("restricted area going active rings", a.level_for(item("restricted", 2), now=0), P.ALARM)
check("NOTAM published is high, not alarm", a.level_for(item("restricted", 1), now=0), P.HIGH)
check("airspace not sent by default", a.level_for(item("airspace"), now=0), None)
check("radio not sent by default", a.level_for(item("radio"), now=0), None)
check("informational never sent", a.level_for(item("military", 0), now=0), None)

print("\nAlarm cap")
a = alerter(alarm_per_hour=2)
levels = [a.level_for(item("military"), now=t) for t in (0, 10, 20)]
check("third alarm in an hour drops to high", levels, [P.ALARM, P.ALARM, P.HIGH])
check("emergencies ignore the cap", a.level_for(item("emergency", 2), now=30), P.ALARM)
check("cap resets after an hour", a.level_for(item("military"), now=3700), P.ALARM)

print("\nPushover message")
sent.clear()
a = alerter()
check("delivered", a.deliver(item("military", url="./#hex=7cf9a1"), P.ALARM), ["Pushover"])
url, kw = sent[0]
d = kw["data"]
check("endpoint", url, P.PUSHOVER_API)
check("emergency priority", d["priority"], 2)
check("repeats every minute", d["retry"], 60)
check("for half an hour", d["expire"], 1800)
check("siren", d["sound"], "siren")
check("link made absolute", d["url"], "https://mac.example.ts.net:8443/#hex=7cf9a1")
check("timestamp", d["timestamp"], 1000)
sent.clear()
a.deliver(item("restricted"), P.HIGH)
d = sent[0][1]["data"]
check("high priority", d["priority"], 1)
check("high has no retry", "retry" in d, False)
check("Pushover limits respected", (P.PhoneAlerter(retry_sec=5, expire_sec=99999).retry_sec,
                                    P.PhoneAlerter(retry_sec=5, expire_sec=99999).expire_sec), (30, 10800))

print("\nntfy message")
sent.clear()
n = P.PhoneAlerter(ntfy_url="https://ntfy.sh/atc-abc", ntfy_token="tk", post=fake_post,
                   public_url="https://x.example")
check("delivered", n.deliver(item("military", title="CARBINE heard on YBCG CTR · Brisbane Centre"), P.ALARM), ["ntfy"])
url, kw = sent[0]
check("posts JSON to the server root", url, "https://ntfy.sh")
check("topic", kw["json"]["topic"], "atc-abc")
check("max priority", kw["json"]["priority"], 5)
check("unicode title kept (JSON, not a header)", kw["json"]["title"], "CARBINE heard on YBCG CTR · Brisbane Centre")
check("auth", kw["headers"], {"Authorization": "Bearer tk"})
sent.clear()
P.PhoneAlerter(ntfy_url="https://push.example/ntfy/atc", post=fake_post).deliver(item("emergency"), P.HIGH)
check("self-hosted path prefix", (sent[0][0], sent[0][1]["json"]["topic"], sent[0][1]["json"]["priority"]),
      ("https://push.example/ntfy", "atc", 4))

print("\nFailures are reported, not raised")
logs = []
bad = P.PhoneAlerter(pushover_token="a", pushover_user="b",
                     post=lambda *a, **k: Resp(400, {"errors": ["user key is invalid"]}),
                     on_log=lambda m, w=False: logs.append(m))
check("nothing accepted", bad.deliver(item("military"), P.ALARM), [])
check("reason logged", logs, ["Pushover refused a phone alert: HTTP 400 user key is invalid"])

print("\nListener queues only what should be sent")
q = alerter()
q.listener(item("radio"))
q.listener(item("military"))
check("one queued", q._queue.qsize(), 1)

print()
if failures:
    print(f"❌ {len(failures)} failure(s)")
    sys.exit(1)
print("✅ all phone alert checks passed")

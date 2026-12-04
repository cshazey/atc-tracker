"""Offline smoke test of the ops picture inside atc_tracker.py.

Flies a simulated L-39 (as VH-SIC did on 4 Dec 2026) south towards YBCG and
back out again, and checks the Discord live card that follows it: one card,
edited in place, a timeline that records inbound → outbound, a bump (re-post
and delete) only when there is news and the card has been buried. Also checks
the restricted-area schedule embeds, the web snapshot and the push bridge.
Discord HTTP is replaced by fakes; nothing touches the network.

    python3 test_live_cards.py
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone

import config

config.DISCORD_ENABLED = True
config.ADSB_LIVE_CARDS_ENABLED = True
config.ADSB_CARD_BUMP = True
config.ADSB_CARD_BUMP_MIN_SEC = 0
config.WEB_PUBLIC_URL = "https://ops.example.ts.net:8443"

import activity  # noqa: E402
import adsb_source as S  # noqa: E402
import adsb_tracker as T  # noqa: E402
import atc_tracker as AT  # noqa: E402
import restricted_area as RA  # noqa: E402

failures: list = []


def check(label: str, got, want) -> None:
    if got == want:
        print(f"  ok    {label}")
    else:
        print(f"  FAIL  {label}\n          got  {got!r}\n          want {want!r}")
        failures.append(label)


# --- fake Discord --------------------------------------------------------
posted, edits, deletes = [], [], []
channel_tail = {"id": ""}


def fake_post(channel_id, embed=None, content=None, **kw):
    mid = f"m{len(posted) + 1}"
    posted.append((mid, embed))
    channel_tail["id"] = mid
    return mid


def fake_enqueue(channel_id, embed=None, message_id=None, delete=False, **kw):
    (deletes if delete else edits).append((message_id, embed))


AT._post_discord = fake_post
AT._enqueue_discord = fake_enqueue
AT._channel_last_message_id = lambda channel_id: channel_tail["id"]
AT._discord_outbox = None

poller = T.AdsbPoller(store=False)
poller.source = None
cards = AT._AdsbLiveCards()


def l39(lat, track, gs=300, alt=3000):
    return S.AircraftReport(hex="7c5c42", ident="SIC", reg="VH-SIC", typ="L39", dbflags=1,
                            lat=lat, lon=153.45, alt_ft=alt, gs_kt=gs, track_deg=track,
                            source="test", received_at=0.0)


print("Live card follows one sortie")
t0 = 2_000_000.0
lat = -27.55
step = 300 * 30 / 3600 / 60          # degrees of latitude per 30 s at 300 kt
for i in range(8):                   # southbound, inbound to YBCG
    poller.poll_once([l39(lat, 180)], t0 + i * 30)
    cards.sync(poller.snapshot_board(), "chan")
    lat -= step
check("one card opened", len(posted), 1)
check("…titled with the callsign", "SIC" in (posted[0][1].get("title") or ""), True)
card = next(iter(cards._cards.values()))
check("card edited in place as it moves", len(edits) > 0, True)
check("status is inbound", card["status"], "inbound")
texts = [t for _, _, t in card["timeline"]]
check("timeline: first tracked", texts[0].startswith("first tracked"), True)
check("timeline: now inbound", any(t.startswith("now inbound") for t in texts), True)
check("no bump while the card is already the newest message", deletes, [])

channel_tail["id"] = "someone-else"      # other traffic buries the card
for i in range(8, 16):               # turns round, northbound
    poller.poll_once([l39(lat, 0)], t0 + i * 30)
    cards.sync(poller.snapshot_board(), "chan")
    lat += step
texts = [t for _, _, t in card["timeline"]]
check("timeline: now outbound", any(t.startswith("now outbound") for t in texts), True)
check("buried card with news is re-posted", len(posted), 2)
check("…and the old copy deleted", [d[0] for d in deletes], ["m1"])
check("card now points at the new message", card["message_id"], "m2")
emb = posted[-1][1]
fields = {f["name"]: f["value"] for f in emb.get("fields", [])}
blob = (emb.get("description") or "") + " ".join(fields.values()) + " ".join(fields)
check("embed carries a plain-English position", "off" in blob or "over" in blob, True)
check("embed links the web app", "ops.example.ts.net:8443/#hex=7c5c42" in blob, True)

tl = cards.timeline_for("7c5c42")
check("web timeline available", [i["text"][:12] for i in tl][:1], ["first tracked"[:12]])

AT._adsb_live_cards = cards
cards.note("7c5c42", "📻", "heard on YBCG_TWR: “SIC inbound”", news=True)
check("card timeline served to the web app", AT._card_timeline("7c5c42")[-1]["text"].startswith("heard"), True)
for i in range(16, 18):
    poller.poll_once([], t0 + i * 30)
    cards.sync(poller.snapshot_board(), "chan")
texts = [t for _, _, t in card["timeline"]]
check("radio note folded onto the card", any(t.startswith("heard on") for t in texts), True)

print("Station labels")
check("ICAO plus facility, then the name", AT._stn("YBBN", "Brisbane Tower"), "YBBN TWR · Brisbane Tower")
check("Gold Coast tower is not shown as a raw id", AT._stn("YBCG_TWR"), "YBCG TWR")
check("an unknown station falls back to its id", AT._stn("YAMB"), "YAMB")

print("Restricted-area schedule")
now = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
period = RA.RaPeriod(start=now + timedelta(hours=1, minutes=30),
                     end=now + timedelta(hours=3, minutes=45), notam="C1306/26")
head, embed = AT._ra_schedule_embed(RA.EV_SCHEDULED, ["R638A", "R638B"], period, None, now)
check("headline has no Discord timestamp markup", "<t:" in head, False)
check("embed title has no timestamp markup either", "<t:" in (embed.get("title") or ""), False)
check("description has a live countdown", "<t:" in (embed.get("description") or ""), True)
check("names the areas", "R638A" in head + (embed.get("title") or "") + (embed.get("description") or ""), True)
head, embed = AT._ra_schedule_embed(RA.EV_CANCELLED, ["R638A"], period, None, now)
check("cancellation renders", bool(head), True)

snap = AT._ra_snapshot()
check("web RA snapshot is a dict with a state", isinstance(snap, dict) and "enabled" in snap, True)


class FakeCache:
    pass


real_now = datetime.now(timezone.utc)
later = RA.RaPeriod(start=real_now + timedelta(hours=1), end=real_now + timedelta(hours=3),
                    notam="C1306/26", lower="SFC", upper="FL150")
cache = FakeCache()
cache.result = {a: RA.RaStatus(area=a, type="NOTAM", periods=(later,) if a.startswith("R638") else ())
                for a in ("R609", "R638A", "R638B", "R638C")}
cache.fetched_at = real_now
saved = (config.RA_WATCH_ENABLED, list(config.RA_WATCH), AT._ra_cache, dict(AT._ra_watches))
config.RA_WATCH_ENABLED, config.RA_WATCH = True, ["R609", "R638A", "R638B", "R638C"]
AT._ra_cache, AT._ra_watches = cache, {}
snap = AT._ra_snapshot()
check("NOTAM later today → state 'today' (or 'upcoming' near midnight)", snap["state"] in ("today", "upcoming"), True)
check("headline names the Evans Head areas", "R638" in snap["headline"], True)
check("one grouped window", len(snap["windows"]), 1)
check("window carries the NOTAM", snap["windows"][0]["notams"][:1], ["C1306/26"])
check("area rows for all four", [r["area"] for r in snap["areas"]], ["R609", "R638A", "R638B", "R638C"])
cache.result = {a: RA.RaStatus(area=a, type="NOTAM", periods=(RA.RaPeriod(
    start=real_now - timedelta(minutes=5), end=real_now + timedelta(hours=2), notam="C1306/26"),))
    for a in ("R638A", "R638B", "R638C")}
snap = AT._ra_snapshot()
check("inside the window → active with an end time", (snap["state"], "until" in snap["headline"]), ("active", True))
sent_ra = []
AT._enqueue_discord = lambda channel_id, **kw: sent_ra.append((channel_id, kw))
saved_tg, AT._post_telegram = AT._post_telegram, (lambda msg: None)
saved_ch = dict(config.RA_DISCORD_CHANNELS)
config.RA_DISCORD_CHANNELS.update({a: "ra-chan" for a in ("R638A", "R638B", "R638C")})
saved_alerts, AT.DISCORD_ALERTS_CHANNEL_ID = AT.DISCORD_ALERTS_CHANNEL_ID, "alerts-chan"
events = [RA.ScheduleEvent(kind=RA.EV_SCHEDULED, area=a, period=later) for a in ("R638A", "R638B", "R638C")] \
    if "area" in RA.ScheduleEvent.__dataclass_fields__ else []
if events:
    before = len(activity.FEED.recent(300))
    AT._ra_post_schedule(events)
    ra_posts = [kw for ch, kw in sent_ra if ch == "ra-chan" and kw.get("content")]
    check("three areas on one window → one @here post", len(ra_posts), 1)
    check("…pinging @here", ra_posts[0]["content"].startswith("@here"), True)
    check("mirrored to #alerts without a ping",
          [kw.get("content") for ch, kw in sent_ra if ch == "alerts-chan"], [None])
    check("published to the activity feed", len(activity.FEED.recent(300)) - before, 1)
else:
    print("  skip  (ScheduleEvent has a different shape)")
AT._enqueue_discord, AT._post_telegram, AT.DISCORD_ALERTS_CHANNEL_ID = fake_enqueue, saved_tg, saved_alerts
config.RA_DISCORD_CHANNELS.clear()
config.RA_DISCORD_CHANNELS.update(saved_ch)
config.RA_WATCH_ENABLED, config.RA_WATCH, AT._ra_cache, watches = saved
AT._ra_watches.clear()
AT._ra_watches.update(watches)

print("Push bridge")
got = []


class N:
    def notify(self, *a, **kw):
        got.append((a, kw))


listener = AT._push_listener(N())
listener({"category": "radio", "title": "x", "body": "", "level": 0, "hex": "", "url": ""})
check("informational items never push", got, [])
listener({"category": "military", "title": "SIC", "body": "", "level": 1, "hex": "7c5c42", "url": ""})
check("notable item pushes with a deep link", got[-1][1]["url"], "https://ops.example.ts.net:8443/#hex=7c5c42")
listener({"category": "emergency", "title": "7700", "body": "", "level": 2, "hex": "", "url": ""})
check("urgent flag", got[-1][1]["urgent"], True)
config.WEB_PUBLIC_URL = ""
listener({"category": "military", "title": "SIC", "body": "", "level": 1, "hex": "7c5c42", "url": ""})
check("relative deep link without WEB_PUBLIC_URL", got[-1][1]["url"], "./#hex=7c5c42")

print()
if failures:
    print(f"FAILED — {len(failures)} check(s)")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("✅ all live-card checks passed")

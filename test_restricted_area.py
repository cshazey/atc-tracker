"""Offline checks for the NAIPS restricted-area watch (restricted_area.py).

Same hand-rolled shape as the other test_*.py files: no pytest, no network.
The XML below is trimmed from real restricted-area-status responses
(2 Nov 2026): R609 deactivated, R625A active on a NOTAM, R654A with two
periods.

    python3 test_restricted_area.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, time as dtime, timedelta, timezone

import restricted_area as R

failures: list = []


def check(label: str, got, want) -> None:
    if got == want:
        print(f"  ok    {label}")
    else:
        print(f"  FAIL  {label}\n          got  {got!r}\n          want {want!r}")
        failures.append(label)


def section(name: str) -> None:
    print(f"\n{name}")


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


R609_XML = """<?xml version='1.0' encoding='UTF-8'?><S:Envelope xmlns:S="http://schemas.xmlsoap.org/soap/envelope/"><S:Body><restricted-area-status-rsp xmlns="http://www.airservicesaustralia.com/naips/xsd" status="SUCCESS"><period><from>2026-11-02T05:38:31</from><till>2026-11-03T05:38:31</till></period><group><status id="R609-YBBB-R"><type>NOTAM</type><hours>NOTAM</hours><limits/><authority>RDA</authority><activity>MILITARY FLYING</activity><cdr-code>3</cdr-code><complete>true</complete></status></group></restricted-area-status-rsp></S:Body></S:Envelope>"""

GROUP_XML = """<?xml version='1.0' encoding='UTF-8'?><S:Envelope xmlns:S="http://schemas.xmlsoap.org/soap/envelope/"><S:Body><restricted-area-status-rsp xmlns="http://www.airservicesaustralia.com/naips/xsd" status="SUCCESS"><period><from>2026-11-02T05:38:31</from><till>2026-11-03T05:38:31</till></period><group area="40">
<status id="R625A-YBBB-R"><type>NOTAM</type><hours>NOTAM</hours><authority>RDA</authority><activity>MILITARY FLYING</activity><cdr-code>1</cdr-code><complete>true</complete><period><period><from>2026-11-01T22:00:42</from><till>2026-11-02T13:00:42</till></period><notam-id><loc><id>AMX</id><fir>YBBB</fir><type>R</type></loc><number><series-id>C</series-id><number>4384</number><year>2026</year></number></notam-id><limits><lower type="AMSL"><value>1500</value></lower><upper type="AMSL"><value>8500</value></upper></limits><comment>RR CA </comment></period></status>
<status id="R654A-YBBB-R"><type>NOTAM</type><hours>NOTAM</hours><authority>RDOK</authority><activity>MILITARY FLYING</activity><cdr-code>2</cdr-code><complete>true</complete><period><period><from>2026-11-02T23:30:31</from><till>2026-11-03T13:30:31</till></period><notam-id><loc><id>OKX</id><fir>YBBB</fir><type>R</type></loc><number><series-id>C</series-id><number>484</number><year>2026</year></number></notam-id><limits><lower type="SFC"/><upper type="FL"><value>220</value></upper></limits><comment>RR CA </comment></period><period><period><from>2026-11-01T23:30:31</from><till>2026-11-02T13:30:31</till></period><notam-id><loc><id>OKX</id><fir>YBBB</fir><type>R</type></loc><number><series-id>C</series-id><number>484</number><year>2026</year></number></notam-id><limits><lower type="SFC"/><upper type="AMSL"><value>6500</value></upper></limits></period></status>
</group></restricted-area-status-rsp></S:Body></S:Envelope>"""

INVALID_XML = """<?xml version='1.0' encoding='UTF-8'?><S:Envelope xmlns:S="http://schemas.xmlsoap.org/soap/envelope/"><S:Body><restricted-area-status-rsp xmlns="http://www.airservicesaustralia.com/naips/xsd" status="INVALID"><info>Restricted area R601A is unknown
</info></restricted-area-status-rsp></S:Body></S:Envelope>"""

NOW = utc(2026, 11, 2, 5, 40)   # 15:40 AEST

# ---------------------------------------------------------------------------
section("Parsing real NAIPS responses")
r609 = R.parse_response(R609_XML)["R609"]
check("R609 parsed under its short name", r609.area, "R609")
check("R609 type NOTAM", r609.type, "NOTAM")
check("R609 activity", r609.activity, "MILITARY FLYING")
check("R609 with no periods is deactivated (website: green)", r609.is_active(NOW), False)
check("R609 limits default to NOTAM", r609.limits(), "NOTAM – NOTAM")

grp = R.parse_response(GROUP_XML)
r625 = grp["R625A"]
check("R625A active inside its NOTAM period", r625.is_active(NOW), True)
cur = r625.active_period(NOW)
check("R625A period end is UTC", cur.end, utc(2026, 11, 2, 13, 0, 42))
check("R625A NOTAM id", cur.notam, "C4384/26")
check("R625A limits", r625.limits(cur), "1500 ft – 8500 ft")
check("R625A inactive after the period", r625.is_active(utc(2026, 11, 2, 13, 1)), False)

r654 = grp["R654A"]
check("R654A periods sorted by start", [p.start.day for p in r654.periods], [1, 2])
check("R654A FL upper limit", r654.periods[1].upper, "FL220")
check("R654A SFC lower limit", r654.periods[1].lower, "SFC")
check("R654A next period found", r654.next_period(NOW).start, utc(2026, 11, 2, 23, 30, 31))

try:
    R.parse_response(INVALID_XML)
    check("INVALID status raises", False, True)
except R.NaipsError as exc:
    check("INVALID status raises with NAIPS's reason", "R601A is unknown" in str(exc), True)

h24 = R.RaStatus(area="R999", type="H24")
check("H24 area is active as published", h24.is_active(NOW), True)

# ---------------------------------------------------------------------------
section("Request building and credential hygiene")
body = R.build_request(["R609"], "ABC123", "secretpw1").decode()
check("duration precedes restricted-area (XSD order)",
      body.index("<duration>") < body.index("<restricted-area>"), True)
check("24 h duration", "<duration>PT24H</duration>" in body, True)
check("scrub removes password and user",
      R._scrub("bad ABC123 secretpw1", "ABC123", "secretpw1"), "bad *** ***")
check("symbol in password rejected locally",
      R.validation_error("ABC123", "pass word!") is not None, True)
check("valid creds pass", R.validation_error("ABC123", "secretpw1"), None)

# ---------------------------------------------------------------------------
section("Watch loop")


class FakeNaips:
    def __init__(self):
        self.periods: tuple = ()
        self.fail = False
        self.calls = 0

    def __call__(self) -> R.RaStatus:
        self.calls += 1
        if self.fail:
            raise R.NaipsError("NAIPS unreachable: timeout")
        return R.RaStatus(area="R609", type="NOTAM", activity="MILITARY FLYING",
                          periods=self.periods)


def make_watch(state_path: str = ""):
    naips = FakeNaips()
    events: list = []
    errors: list = []
    watch = R.RestrictedAreaWatch(
        "R609", fetch=naips,
        on_event=lambda kind, st, now, info: events.append(kind),
        on_error=errors.append,
        window=(dtime(7, 0), dtime(19, 0)),
        idle_interval=1800, active_interval=900,
        state_path=state_path,
    )
    return watch, naips, events, errors


# 09:00 AEST = 23:00 UTC the day before.
t0 = utc(2026, 11, 1, 23, 0)
watch, naips, events, errors = make_watch()
delay = watch.step(t0)
check("first check while deactivated: no alert", events, [])
check("idle interval is 30 min", delay, 1800)

naips.periods = (R.RaPeriod(start=t0 + timedelta(minutes=10), end=t0 + timedelta(hours=3)),)
delay = watch.step(t0 + timedelta(minutes=5))
check("wakes just after a NOTAM'd start rather than a full interval", delay, 360)

t1 = t0 + timedelta(minutes=11)
delay = watch.step(t1)
check("activation alerts once", events, [R.EV_ACTIVATED])
check("active interval is 15 min", delay, 900)
watch.step(t1 + timedelta(minutes=15))
check("still active: no repeat alert", events, [R.EV_ACTIVATED])

# Released early: NAIPS drops the period.
naips.periods = ()
watch.step(t1 + timedelta(minutes=30))
check("deactivation alerts", events, [R.EV_ACTIVATED, R.EV_DEACTIVATED])
watch.step(t1 + timedelta(minutes=60))
check("stays quiet once deactivated", len(events), 2)

section("Watch hours")
watch, naips, events, errors = make_watch()
night = utc(2026, 11, 2, 12, 0)          # 22:00 AEST
calls = naips.calls
delay = watch.step(night)
check("no NAIPS call outside 07:00-19:00", naips.calls, calls)
check("sleep is capped at an hour", delay, 3600)
early = utc(2026, 11, 2, 20, 30)          # 06:30 AEST
check("06:30 sleeps until 07:00", watch.step(early), 1800)

# Active into the evening: one 'still active' note at close, then silence.
watch, naips, events, errors = make_watch()
afternoon = utc(2026, 11, 2, 8, 0)        # 18:00 AEST
naips.periods = (R.RaPeriod(start=afternoon - timedelta(hours=1), end=afternoon + timedelta(hours=5)),)
delay = watch.step(afternoon)
check("an active check near close wakes at 19:00", delay, 15 * 60)  # 15 min < 60 min to close
watch.step(utc(2026, 11, 2, 9, 0, 30))    # 19:00:30 AEST
check("window close while active posts a note", events, [R.EV_ACTIVATED, R.EV_WINDOW_CLOSED])
watch.step(utc(2026, 11, 2, 10, 0))
check("window-close note sent once", events.count(R.EV_WINDOW_CLOSED), 1)

section("Errors")
watch, naips, events, errors = make_watch()
naips.fail = True
delay = watch.step(t0)
check("NAIPS failure retries in 5 min", delay, 300)
watch.step(t0 + timedelta(minutes=5))
check("a brief outage is not reported", errors, [])
watch.step(t0 + timedelta(minutes=10))
watch.step(t0 + timedelta(minutes=15))
check("failure reported once per outage", len(errors), 1)
naips.fail = False
watch.step(t0 + timedelta(minutes=20))
check("recovery reported with an empty message", errors[-1], "")

watch, naips, events, errors = make_watch()
naips.fail = True
watch.step(t0)
watch.step(t0 + timedelta(minutes=5))
naips.fail = False
watch.step(t0 + timedelta(minutes=10))
check("a blip that recovers stays silent", errors, [])

section("Fetch retries")
_real_post = R._http_post
_attempts: list = []
_slept: list = []
CREDS = ("ABC123", "secretpw1")


class _Resp:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text


import requests as _rq


def _flaky_post(*a, **kw):
    _attempts.append(1)
    if len(_attempts) < 3:
        raise _rq.ConnectionError("Failed to resolve 'www.airservicesaustralia.com' ([Errno 8] nodename nor servname provided)")
    return _Resp(403, "boom")

R._http_post = _flaky_post
try:
    try:
        R.fetch_status(["R609"], credentials=CREDS, sleep=_slept.append)
    except R.NaipsError as exc:
        check("retries a DNS blip then reaches NAIPS", str(exc).startswith("NAIPS HTTP 403"), True)
    check("two retries before success", (len(_attempts), _slept), (3, [2.0, 5.0]))

    def _dead_post(*a, **kw):
        raise _rq.ConnectionError("HTTPSConnectionPool(...): Max retries exceeded (Caused by NameResolutionError(\"Failed to resolve 'www.airservicesaustralia.com'\"))")
    R._http_post = _dead_post
    _slept.clear()
    try:
        R.fetch_status(["R609"], credentials=CREDS, sleep=_slept.append)
        check("persistent DNS failure raises", False, True)
    except R.NaipsError as exc:
        check("persistent DNS failure gives a short message", "DNS lookup" in str(exc) and "HTTPSConnectionPool" not in str(exc), True)
    check("gives up after the retry schedule", _slept, [2.0, 5.0, 10.0])

    # 502 from the load balancer, then a truncated body, then the real answer.
    seq = [_Resp(502, "<html>Bad Gateway</html>"), _Resp(200, R609_XML[:120]), _Resp(200, R609_XML)]
    R._http_post = lambda *a, **kw: seq.pop(0)
    _slept.clear()
    got = R.fetch_status(["R609"], credentials=CREDS, sleep=_slept.append)
    check("502 and a truncated body are both retried", (list(got), _slept), (["R609"], [2.0, 5.0]))

    seq = [_Resp(401, "nope")]
    R._http_post = lambda *a, **kw: seq.pop(0)
    try:
        R.fetch_status(["R609"], credentials=CREDS, sleep=_slept.append)
    except R.NaipsError as exc:
        check("a 4xx is not retried", "HTTP 401" in str(exc) and not seq, True)

    # Password echoed back in an error must not leak.
    R._http_post = lambda *a, **kw: _Resp(400, "bad requestor ABC123 password secretpw1")
    try:
        R.fetch_status(["R609"], credentials=CREDS, sleep=lambda s: None)
    except R.NaipsError as exc:
        check("errors are scrubbed", "secretpw1" not in str(exc) and "ABC123" not in str(exc), True)

    # Batching: one request for up to five areas, an unknown area dropped.
    bodies: list = []
    MULTI = R609_XML.replace('<status id="R609-YBBB-R">',
        '<status id="R638A-YBBB-R"><type>NOTAM</type></status><status id="R638B-YBBB-R"><type>NOTAM</type></status><status id="R609-YBBB-R">')

    def _batch_post(url, data, headers, timeout):
        bodies.append(data.decode())
        if "R601A" in data.decode():
            return _Resp(200, INVALID_XML)
        return _Resp(200, MULTI)
    R._http_post = _batch_post
    got = R.fetch_status(["R609", "r638a", "R638B", "R609"], credentials=CREDS, sleep=lambda s: None)
    check("one request for several areas", len(bodies), 1)
    check("areas de-duplicated and upper-cased", bodies[0].count("<restricted-area>"), 3)
    check("every area parsed", sorted(got), ["R609", "R638A", "R638B"])
    bodies.clear()
    got = R.fetch_status(["R609", "R601A"], credentials=CREDS, sleep=lambda s: None)
    check("unknown area dropped, the rest still answered", ("R609" in got, "R601A" in got, len(bodies)), (True, False, 2))
    bodies.clear()
    R.fetch_status([f"R{n}" for n in range(600, 607)], credentials=CREDS, sleep=lambda s: None)
    check("more than five areas split across requests", [b.count("<restricted-area>") for b in bodies], [5, 2])
    check("lookahead hours sent", "<duration>PT72H</duration>" in R.build_request(["R609"], *CREDS, hours=72).decode(), True)
finally:
    R._http_post = _real_post

section("Shared status cache")
calls: list = []
clock = [0.0]


def _cache_fetch(areas):
    calls.append(list(areas))
    if clock[0] >= 500:
        raise R.NaipsError("NAIPS unreachable: request timed out")
    return {a: R.RaStatus(area=a, type="NOTAM") for a in areas if a != "R638C"}


cache = R.StatusCache(["R609", "R638A", "R638C"], fetch=_cache_fetch, clock=lambda: clock[0])
cache.area("R609", max_age=90)
clock[0] = 30
cache.area("R638A", max_age=90)
check("watches inside max_age share one fetch", len(calls), 1)
check("the fetch asks for every area at once", calls[0], ["R609", "R638A", "R638C"])
clock[0] = 200
cache.area("R609", max_age=90)
check("a stale cache fetches again", len(calls), 2)
try:
    cache.area("R638C")
    check("missing area raises", False, True)
except R.NaipsError as exc:
    check("missing area raises a clear error", "no status for R638C" in str(exc), True)
clock[0] = 500
try:
    cache.get(max_age=0)
except R.NaipsError:
    pass
check("last good result kept through a failure", (sorted(cache.result), bool(cache.last_error)), (["R609", "R638A"], True))

section("Namespace-agnostic parsing")
bare = R609_XML.replace(' xmlns="http://www.airservicesaustralia.com/naips/xsd"', "")
check("an unqualified response still parses", list(R.parse_response(bare)), ["R609"])
zulu = GROUP_XML.replace("2026-11-01T22:00:42", "2026-11-01T22:00:42Z")
check("a Z suffix on times is accepted", R.parse_response(zulu)["R625A"].periods[0].start, utc(2026, 11, 1, 22, 0, 42))

section("Restart does not re-alert")
with tempfile.TemporaryDirectory() as tmp:
    path = os.path.join(tmp, "ra_state.json")
    watch, naips, events, errors = make_watch(path)
    naips.periods = (R.RaPeriod(start=t0 - timedelta(hours=1), end=t0 + timedelta(hours=3)),)
    watch.step(t0)
    check("first run alerts an area that is already active", events, [R.EV_ACTIVATED])
    watch2, naips2, events2, _ = make_watch(path)
    naips2.periods = naips.periods
    watch2.step(t0 + timedelta(minutes=15))
    check("restart while still active stays quiet", events2, [])
    naips2.periods = ()
    watch2.step(t0 + timedelta(minutes=30))
    check("restarted watch still reports deactivation", events2, [R.EV_DEACTIVATED])

section("Window parsing")
check("default window", R.parse_window("07:00-19:00"), (dtime(7, 0), dtime(19, 0)))
check("garbage falls back to 07-19", R.parse_window("nonsense"), (dtime(7, 0), dtime(19, 0)))

section("NOTAM schedule — knowing it is coming")
UTC = timezone.utc
# 4 Dec 2026, the real case that prompted this: R638A/B/C NOTAM'd for
# 01:30-03:45Z (11:30-13:45 AEST), first seen at 00:40Z (10:40 AEST).
p_a = R.RaPeriod(start=datetime(2026, 12, 4, 1, 30, tzinfo=UTC),
                 end=datetime(2026, 12, 4, 3, 45, tzinfo=UTC), notam="C1306/26",
                 lower="1000 ft", upper="8000 ft")
p_b = R.RaPeriod(start=datetime(2026, 12, 4, 1, 30, tzinfo=UTC),
                 end=datetime(2026, 12, 4, 3, 45, tzinfo=UTC), notam="C1307/26",
                 lower="SFC", upper="8000 ft")
p_c = R.RaPeriod(start=datetime(2026, 12, 4, 1, 30, 25, tzinfo=UTC),
                 end=datetime(2026, 12, 4, 3, 45, 25, tzinfo=UTC), notam="C1311/26",
                 lower="8000 ft", upper="FL160")


def statuses(**periods):
    return {a: R.RaStatus(area=a, type="NOTAM", periods=tuple(ps)) for a, ps in periods.items()}


with tempfile.TemporaryDirectory() as tmp:
    path = os.path.join(tmp, "sched.json")
    sch = R.NotamSchedule(reminder_min=30, state_path=path)
    t = datetime(2026, 12, 4, 0, 40, tzinfo=UTC)
    evs = sch.update(statuses(R609=[], R638A=[p_a], R638B=[p_b], R638C=[p_c]), t)
    check("new NOTAM'd periods are announced", [e.kind for e in evs], [R.EV_SCHEDULED] * 3)
    grouped = R.group_schedule_events(evs)
    check("R638A/B/C with one window group into one message",
          [(k, a) for k, a, _p, _prev in grouped], [(R.EV_SCHEDULED, ["R638A", "R638B", "R638C"])])
    check("same fetch again says nothing",
          sch.update(statuses(R609=[], R638A=[p_a], R638B=[p_b], R638C=[p_c]), t + timedelta(minutes=5)),
          [])
    check("no reminder 45 min out", sch.tick(datetime(2026, 12, 4, 0, 45, tzinfo=UTC)), [])
    rem = sch.tick(datetime(2026, 12, 4, 1, 1, tzinfo=UTC))
    check("reminder 29 min before start", [e.kind for e in rem], [R.EV_REMINDER] * 3)
    check("reminder only once", sch.tick(datetime(2026, 12, 4, 1, 5, tzinfo=UTC)), [])

    # Restart: state survives, nothing is re-announced.
    sch2 = R.NotamSchedule(reminder_min=30, state_path=path)
    check("restart does not re-announce",
          sch2.update(statuses(R609=[], R638A=[p_a], R638B=[p_b], R638C=[p_c]),
                      datetime(2026, 12, 4, 1, 10, tzinfo=UTC)), [])

    # Time change on one NOTAM.
    p_a2 = R.RaPeriod(start=p_a.start, end=datetime(2026, 12, 4, 5, 0, tzinfo=UTC),
                      notam="C1306/26", lower="1000 ft", upper="8000 ft")
    ch = sch2.update(statuses(R609=[], R638A=[p_a2], R638B=[p_b], R638C=[p_c]),
                     datetime(2026, 12, 4, 1, 12, tzinfo=UTC))
    check("extended end time reported as changed", [(e.kind, e.area) for e in ch],
          [(R.EV_CHANGED, "R638A")])
    check("changed carries the old period", ch[0].previous.end, p_a.end)

    # Cancelled before it started.
    cx = sch2.update(statuses(R609=[], R638A=[p_a2], R638B=[], R638C=[p_c]),
                     datetime(2026, 12, 4, 1, 15, tzinfo=UTC))
    check("vanished before start = cancelled", [(e.kind, e.area) for e in cx],
          [(R.EV_CANCELLED, "R638B")])
    # Gone once running is the watch's business, not a cancellation.
    gone = sch2.update(statuses(R609=[], R638A=[], R638C=[p_c]),
                       datetime(2026, 12, 4, 2, 0, tzinfo=UTC))
    check("vanished while active is not a cancellation", gone, [])
    check("a period still listed stays known", "R638C|C1311/26" in sch2.known, True)
    # A fetch that lacks an area entirely (NAIPS dropped it) cancels nothing.
    check("an area missing from the fetch is not a cancellation",
          sch2.update(statuses(R609=[]), datetime(2026, 12, 4, 2, 5, tzinfo=UTC)), [])
    check("...and its period is kept", "R638C|C1311/26" in sch2.known, True)

with tempfile.TemporaryDirectory() as tmp:
    sch = R.NotamSchedule(reminder_min=30, state_path=os.path.join(tmp, "s.json"))
    tomorrow = R.RaPeriod(start=datetime(2026, 12, 4, 23, 0, tzinfo=UTC),    # 09:00 AEST 5 Dec
                          end=datetime(2026, 12, 5, 2, 0, tzinfo=UTC), notam="C1400/26")
    first = sch.update(statuses(R609=[tomorrow]), datetime(2026, 12, 4, 5, 0, tzinfo=UTC))
    check("tomorrow's NOTAM announced the day before", [e.kind for e in first], [R.EV_SCHEDULED])
    check("no recap the same day it was announced",
          sch.tick(datetime(2026, 12, 4, 8, 0, tzinfo=UTC)), [])
    check("no recap before 07:00 on the day",
          sch.tick(datetime(2026, 12, 4, 20, 30, tzinfo=UTC)), [])                # 06:30 AEST
    recap = sch.tick(datetime(2026, 12, 4, 21, 5, tzinfo=UTC))                    # 07:05 AEST
    check("morning-of recap at 07:00", [e.kind for e in recap], [R.EV_TODAY])
    check("recap only once", sch.tick(datetime(2026, 12, 4, 21, 30, tzinfo=UTC)), [])
    soon = R.RaPeriod(start=datetime(2026, 12, 5, 4, 10, tzinfo=UTC),
                      end=datetime(2026, 12, 5, 5, 0, tzinfo=UTC), notam="C1401/26")
    first_soon = sch.update(statuses(R609=[tomorrow, soon]), datetime(2026, 12, 5, 3, 50, tzinfo=UTC))
    check("first seen 20 min out: announced", [e.kind for e in first_soon], [R.EV_SCHEDULED])
    check("...and not reminded on top", sch.tick(datetime(2026, 12, 5, 3, 51, tzinfo=UTC)), [])

section("Status cache result hook")
got_results = []
cache = R.StatusCache(["R609"], fetch=lambda a: {"R609": R.RaStatus(area="R609", type="NOTAM")},
                      on_result=got_results.append)
cache.get(max_age=60)
cache.get(max_age=60)
check("hook fires on a fresh fetch, not a cache hit", len(got_results), 1)
bad = R.StatusCache(["R609"], fetch=lambda a: {"R609": R.RaStatus(area="R609", type="NOTAM")},
                    on_result=lambda r: 1 / 0)
check("a failing hook does not fail the fetch", "R609" in bad.get(max_age=60), True)

print()
if failures:
    print(f"❌ {len(failures)} check(s) failed:")
    for name in failures:
        print(f"   - {name}")
    sys.exit(1)
print("✅ all restricted-area checks passed")

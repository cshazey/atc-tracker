"""Restricted-area activity from NAIPS — are R609 / R638A-C (Evans Head) hot?

Uses the documented `restricted-area-status` operation of Airservices' NAIPS
SOAP briefing service, the same data behind the website's "Restricted Area
Briefing" (https://www.airservicesaustralia.com/naips/Fua) — not a scrape of
that page. The WSDL is public at

    https://www.airservicesaustralia.com/naips/briefing-service?wsdl

Auth is per request: `requestor` and `password` ride as XML attributes on the
request element, so nothing here may ever log a request body. Everything that
leaves this module goes through _scrub().

How NAIPS reports state, per the XSD and live responses:

  * `type` is NOTAM, H24, HJ or Other. A NOTAM-type area (R609 is one) is
    inactive unless a NOTAM activates it.
  * Each `period` is a NOTAM'd window in which the area is *not* in its
    default state, with its own vertical limits. For a NOTAM-type area that
    means active. No periods = deactivated — the website's green cell.
  * Times are UTC with no zone suffix.

Every watched area is fetched in one batched request (NAIPS takes five per
request) through StatusCache, so the R609 and R638A/B/C watches cost one
round trip between them, and /ra or "status" answered moments after a check
costs none.

The watch loop (RestrictedAreaWatch) is kept free of Discord so the tests can
drive it with a fake clock and a fake fetch.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Callable, Optional
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import requests

ENDPOINT = "https://www.airservicesaustralia.com/naips/briefing-service"
NS = "http://www.airservicesaustralia.com/naips/xsd"
SOAP_NS = "http://schemas.xmlsoap.org/soap/envelope/"
SOURCE = "atc-tracker"

# NAIPS rejects the whole request with a bare INVALID if either credential
# fails its schema. Checking locally turns that into something actionable.
_ACCOUNT_RE = re.compile(r"[A-Z0-9][A-Z0-9_.\-]{0,19}")
_PASSWORD_RE = re.compile(r"[a-zA-Z0-9]{7,20}")


class NaipsError(RuntimeError):
    pass


class NaipsStatusError(NaipsError):
    """NAIPS answered, but with a status other than SUCCESS."""

    def __init__(self, status: str, detail: str):
        self.status = status.upper()
        self.detail = detail.strip()
        super().__init__(f"NAIPS status {self.status}: {self.detail or 'no detail'}")

    def unknown_areas(self) -> list[str]:
        """Areas NAIPS said it doesn't know ("Restricted area R601A is unknown")."""
        return [a.upper() for a in re.findall(r"area\s+(\S+?)\s+is\s+unknown", self.detail, re.I)]


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RaPeriod:
    start: datetime          # UTC
    end: datetime            # UTC
    notam: str = ""          # "C43/26"
    lower: str = ""          # "SFC", "1500 ft", "FL220"; blank = default limits
    upper: str = ""
    comment: str = ""

    def covers(self, now: datetime) -> bool:
        return self.start <= now < self.end


@dataclass(frozen=True)
class RaStatus:
    area: str                # "R609"
    type: str                # NOTAM | H24 | HJ | Other
    activity: str = ""
    authority: str = ""
    hours: str = ""
    lower: str = ""          # default limits, often blank for NOTAM-type areas
    upper: str = ""
    periods: tuple = ()

    def active_period(self, now: datetime) -> Optional[RaPeriod]:
        return next((p for p in self.periods if p.covers(now)), None)

    def is_active(self, now: datetime) -> bool:
        # H24 is active as published (the website's yellow cell) whether or
        # not a NOTAM amends it. Everything else is active only inside a
        # NOTAM'd period — the only state R609 ever has.
        return self.type == "H24" or self.active_period(now) is not None

    def next_period(self, now: datetime) -> Optional[RaPeriod]:
        upcoming = [p for p in self.periods if p.start > now]
        return min(upcoming, key=lambda p: p.start) if upcoming else None

    def limits(self, period: Optional[RaPeriod] = None) -> str:
        lower = (period.lower if period and period.lower else self.lower) or "NOTAM"
        upper = (period.upper if period and period.upper else self.upper) or "NOTAM"
        return f"{lower} – {upper}"


# ---------------------------------------------------------------------------
# NAIPS request / response
# ---------------------------------------------------------------------------

def credentials_from_env() -> Optional[tuple[str, str]]:
    user = (os.environ.get("NAIPS_USERNAME", "") or os.environ.get("NAIPS_USER_ID", "")).strip()
    secret = os.environ.get("NAIPS_PASSWORD", "").strip()
    if not (user and secret):
        return None
    # Account ids are uppercase in NAIPS and the schema rejects anything else.
    return user.upper(), secret


def validation_error(user: str, secret: str) -> Optional[str]:
    """Why NAIPS would reject these, in words — never including the values."""
    if not _ACCOUNT_RE.fullmatch(user):
        return "NAIPS_USERNAME must be 1-20 characters of A-Z, 0-9, _ . or -"
    if not _PASSWORD_RE.fullmatch(secret):
        return ("NAIPS_PASSWORD must be 7-20 letters and digits only — the SOAP "
                "service rejects symbols even if the website accepted them")
    return None


def _scrub(text: str, user: str, secret: str) -> str:
    for value in (secret, user):
        if value:
            text = text.replace(value, "***")
    return text


def _escape(value: str) -> str:
    return (value.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def build_request(areas: list[str], user: str, secret: str, hours: int = 24) -> bytes:
    # Element order matters: the BriefingRequest base (duration) precedes the
    # extension's choice (restricted-area), and NAIPS validates against the XSD.
    items = "".join(f"<restricted-area>{_escape(a)}</restricted-area>" for a in areas[:5])
    body = (
        f'<restricted-area-status-rqs xmlns="{NS}" source="{SOURCE}"'
        f' requestor="{_escape(user)}" password="{_escape(secret)}">'
        f"<duration>PT{int(hours)}H</duration>{items}</restricted-area-status-rqs>"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<soap:Envelope xmlns:soap="{SOAP_NS}"><soap:Body>{body}</soap:Body></soap:Envelope>'
    ).encode("utf-8")


def _tag(element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _child(element, name: str):
    # Match on local name so a namespace prefix change on NAIPS's side (or an
    # unqualified element) doesn't silently turn every area "deactivated".
    if element is None:
        return None
    return next((c for c in element if _tag(c) == name), None)


def _children(element, name: str) -> list:
    return [c for c in element if _tag(c) == name] if element is not None else []


def _text(element, name: str) -> str:
    found = _child(element, name)
    return (found.text or "").strip() if found is not None else ""


def _utc(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _altitude(element) -> str:
    if element is None:
        return ""
    kind = (element.get("type") or "").upper()
    value = _text(element, "value")
    if kind in ("SFC", "UNL", "GND"):
        return kind
    if kind == "FL":
        return f"FL{int(value):03d}" if value.isdigit() else (f"FL{value}" if value else "FL")
    if value:
        return f"{value} ft" + (" AGL" if kind == "AGL" else "")
    return kind


def _notam_id(element) -> str:
    number = _child(element, "number")
    if number is None:
        return ""
    series = _text(number, "series-id")
    num = _text(number, "number")
    year = _text(number, "year")
    return f"{series}{num}/{year[-2:]}" if num else ""


def _area_name(full_id: str) -> str:
    # NAIPS answers with "R609-YBBB-R" (area, FIR, type); callers asked for "R609".
    return full_id.split("-", 1)[0].upper()


def parse_response(xml_text: str) -> dict[str, RaStatus]:
    """Parse a restricted-area-status response into {area: RaStatus}."""
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        raise NaipsError(f"NAIPS returned unparseable XML: {exc}") from None

    fault = next((e for e in root.iter() if _tag(e) == "Fault"), None)
    if fault is not None:
        reason = next((e.text for e in fault.iter() if _tag(e) in ("faultstring", "Text") and e.text), None)
        raise NaipsError(f"NAIPS fault: {(reason or 'unspecified').strip()}")

    rsp = next((e for e in root.iter() if _tag(e) == "restricted-area-status-rsp"), None)
    if rsp is None:
        raise NaipsError("NAIPS response had no restricted-area-status-rsp")
    status = (rsp.get("status") or "").upper()
    if status != "SUCCESS":
        detail = _text(rsp, "info") or "no detail"
        raise NaipsStatusError(status or "?", detail)

    out: dict[str, RaStatus] = {}
    for group in _children(rsp, "group"):
        for st in _children(group, "status"):
            limits = _child(st, "limits")
            periods = []
            for p in _children(st, "period"):
                window = _child(p, "period")
                start, end = _utc(_text(window, "from")), _utc(_text(window, "till"))
                if start is None or end is None:
                    continue
                plim = _child(p, "limits")
                periods.append(RaPeriod(
                    start=start, end=end,
                    notam=_notam_id(_child(p, "notam-id")),
                    lower=_altitude(_child(plim, "lower")),
                    upper=_altitude(_child(plim, "upper")),
                    comment=_text(p, "comment"),
                ))
            name = _area_name(st.get("id", ""))
            if not name:
                continue
            out[name] = RaStatus(
                area=name,
                type=_text(st, "type") or "Other",
                activity=_text(st, "activity"),
                authority=_text(st, "authority"),
                hours=_text(st, "hours"),
                lower=_altitude(_child(limits, "lower")),
                upper=_altitude(_child(limits, "upper")),
                periods=tuple(sorted(periods, key=lambda x: x.start)),
            )
    return out


def _short_error(exc: Exception) -> str:
    """Boil urllib3's nested retry message down to the part a human needs."""
    text = str(exc)
    if "NameResolutionError" in text or "Failed to resolve" in text:
        return "DNS lookup for www.airservicesaustralia.com failed (network/DNS outage on this host)"
    if isinstance(exc, requests.Timeout):
        return "request timed out"
    if "RemoteDisconnected" in text or "Connection reset" in text or "ConnectionResetError" in text:
        return "connection dropped by NAIPS"
    m = re.search(r"Caused by (\w+)\(", text)
    return m.group(1) if m else text[:200]


# One pooled session: keep-alive saves a TLS handshake per check and the
# handshake is where most of the flaky resets used to land.
_session_lock = threading.Lock()
_session: Optional[requests.Session] = None


def _http_post(url: str, data: bytes, headers: dict, timeout) -> requests.Response:
    global _session
    with _session_lock:
        if _session is None:
            _session = requests.Session()
        session = _session
    try:
        return session.post(url, data=data, headers=headers, timeout=timeout)
    except (requests.ConnectionError, requests.Timeout):
        # A pooled socket NAIPS already closed fails like this; drop the pool
        # so the retry opens a fresh connection.
        with _session_lock:
            if _session is session:
                _session = None
        session.close()
        raise


# Upstream statuses worth another go. NAIPS sits behind a load balancer that
# answers 502/503/504 for a few seconds at a time.
_RETRY_HTTP = {429, 500, 502, 503, 504}
# NAIPS statuses that describe a fault in our request — retrying can't help.
_FINAL_STATUSES = {"INVALID", "UNAUTHORISED", "UNAUTHORIZED", "DENIED", "AUTHENTICATION"}

MAX_AREAS_PER_REQUEST = 5


def _fetch_chunk(areas: list[str], user: str, secret: str, hours: int,
                 timeout, retry_delays: tuple[float, ...],
                 sleep: Callable[[float], None]) -> dict[str, RaStatus]:
    body = build_request(areas, user, secret, hours)
    last_error = "unknown error"
    for attempt in range(len(retry_delays) + 1):
        retry = False
        try:
            # requests verifies TLS against certifi. Never disable that here —
            # the request body carries the NAIPS password.
            resp = _http_post(
                ENDPOINT,
                data=body,
                headers={"Content-Type": "text/xml; charset=utf-8",
                         "SOAPAction": "restricted-area-status"},
                timeout=timeout,
            )
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_error = f"NAIPS unreachable: {_short_error(exc)}"
            retry = True
        except requests.RequestException as exc:
            raise NaipsError(_scrub(f"NAIPS unreachable: {exc}", user, secret)) from None
        else:
            text = resp.text or ""
            if resp.status_code != 200 and "Envelope" not in text[:500]:
                last_error = f"NAIPS HTTP {resp.status_code}: {text[:300]}"
                retry = resp.status_code in _RETRY_HTTP
                if not retry:
                    raise NaipsError(_scrub(last_error, user, secret))
            else:
                try:
                    return parse_response(text)
                except NaipsStatusError as exc:
                    if exc.status in _FINAL_STATUSES or exc.unknown_areas():
                        raise NaipsStatusError(exc.status, _scrub(exc.detail, user, secret)) from None
                    last_error = str(exc)
                    retry = True
                except NaipsError as exc:
                    # Truncated or garbled body — almost always a dropped
                    # connection mid-response. Ask again.
                    last_error = str(exc)
                    retry = True
        if retry and attempt < len(retry_delays):
            sleep(retry_delays[attempt])
            continue
        break
    raise NaipsError(_scrub(last_error, user, secret))


def fetch_status(
    areas: list[str],
    credentials: Optional[tuple[str, str]] = None,
    timeout=(10.0, 30.0),
    retry_delays: tuple[float, ...] = (2.0, 5.0, 10.0),
    sleep: Callable[[float], None] = time.sleep,
    hours: int = 24,
) -> dict[str, RaStatus]:
    """Ask NAIPS for the next `hours` of status for any number of areas.

    Areas go five to a request (the NAIPS limit). Connection failures, 5xx
    answers and garbled bodies are retried after each of `retry_delays`.
    An area NAIPS doesn't know is dropped and the rest re-asked, so one typo
    in RA_WATCH can't blind the whole watch; it is simply absent from the
    result. Raises NaipsError with a scrubbed message on anything else that
    survives the retries.
    """
    credentials = credentials or credentials_from_env()
    if credentials is None:
        raise NaipsError("NAIPS credentials not configured (NAIPS_USERNAME / NAIPS_PASSWORD)")
    user, secret = credentials
    invalid = validation_error(user, secret)
    if invalid:
        raise NaipsError(invalid)

    wanted: list[str] = []
    for a in areas:
        a = a.strip().upper()
        if a and a not in wanted:
            wanted.append(a)
    out: dict[str, RaStatus] = {}
    for i in range(0, len(wanted), MAX_AREAS_PER_REQUEST):
        chunk = wanted[i:i + MAX_AREAS_PER_REQUEST]
        while chunk:
            try:
                out.update(_fetch_chunk(chunk, user, secret, hours, timeout, retry_delays, sleep))
                break
            except NaipsStatusError as exc:
                unknown = [a for a in exc.unknown_areas() if a in chunk]
                if not unknown:
                    raise
                chunk = [a for a in chunk if a not in unknown]
    return out


class StatusCache:
    """One batched NAIPS fetch shared by every watch and command.

    ``get(max_age)`` returns the last result if it is younger than
    ``max_age`` seconds, otherwise fetches every area at once. Concurrent
    callers wait for the one fetch in flight instead of each starting their
    own. The last good result is kept through failures so a status command
    can still say what NAIPS showed last.
    """

    def __init__(self, areas: list[str], fetch: Optional[Callable[[list[str]], dict]] = None,
                 clock: Callable[[], float] = time.monotonic,
                 on_result: Optional[Callable[[dict], None]] = None):
        self.areas = [a.upper() for a in areas]
        self._fetch = fetch or (lambda a: fetch_status(a))
        # Called with every fresh result (not cache hits), outside nothing
        # that matters: a failing listener must not fail the fetch.
        self.on_result = on_result
        self._clock = clock
        self._lock = threading.Lock()
        self.result: dict[str, RaStatus] = {}
        self.fetched_at: Optional[datetime] = None
        self._fetched_mono: Optional[float] = None
        self.last_error = ""

    def age(self) -> Optional[float]:
        return None if self._fetched_mono is None else self._clock() - self._fetched_mono

    def get(self, max_age: float = 60.0) -> dict[str, RaStatus]:
        with self._lock:
            age = self.age()
            if age is not None and age < max_age:
                return self.result
            try:
                result = self._fetch(self.areas)
            except Exception as exc:
                self.last_error = str(exc)
                raise
            self.result = result
            self.fetched_at = datetime.now(timezone.utc)
            self._fetched_mono = self._clock()
            self.last_error = ""
        if self.on_result is not None:
            try:
                self.on_result(result)
            except Exception:
                pass
        return result

    def area(self, area: str, max_age: float = 60.0) -> RaStatus:
        result = self.get(max_age)
        status = result.get(area.upper())
        if status is None:
            raise NaipsError(f"NAIPS returned no status for {area.upper()}")
        return status


# ---------------------------------------------------------------------------
# Watch loop
# ---------------------------------------------------------------------------

def parse_window(spec: str) -> tuple[dtime, dtime]:
    """"07:00-19:00" -> (07:00, 19:00). Falls back to 07-19 on garbage."""
    try:
        a, b = spec.split("-")
        start = dtime(*(int(x) for x in a.strip().split(":")))
        end = dtime(*(int(x) for x in b.strip().split(":")))
        if start < end:
            return start, end
    except (ValueError, TypeError):
        pass
    return dtime(7, 0), dtime(19, 0)


# Event kinds handed to on_event.
EV_ACTIVATED = "activated"
EV_DEACTIVATED = "deactivated"
EV_WINDOW_CLOSED = "window_closed"   # watch hours ended while still active


class RestrictedAreaWatch:
    """Polls one restricted area inside the daily watch window.

    Idle it checks every ``idle_interval`` seconds. Once it sees the area go
    active it tightens to ``active_interval`` (15 min) until it sees it
    deactivate. It also wakes just after any scheduled start or end it already
    knows about from the NOTAM, so a transition is reported within a minute or
    so of the published time rather than up to a full interval late.

    Last-known state is persisted so a restart does not re-announce an
    activation that was already alerted.
    """

    def __init__(
        self,
        area: str,
        fetch: Callable[[], RaStatus],
        on_event: Callable[[str, RaStatus, datetime, dict], None],
        on_status: Callable[[RaStatus, bool, datetime, datetime], None] = lambda *a: None,
        on_error: Callable[[str], None] = lambda msg: None,
        tz: str = "Australia/Brisbane",
        window: tuple[dtime, dtime] = (dtime(7, 0), dtime(19, 0)),
        idle_interval: float = 1800.0,
        active_interval: float = 900.0,
        error_retry: float = 300.0,
        error_threshold: int = 3,
        state_path: str = "",
    ):
        self.area = area.upper()
        self._fetch = fetch
        self._on_event = on_event
        self._on_status = on_status
        self._on_error = on_error
        self._tz = ZoneInfo(tz)
        self.window = window
        self.idle_interval = idle_interval
        self.active_interval = active_interval
        self.error_retry = error_retry
        self.error_threshold = max(1, error_threshold)
        self._error_count = 0
        self._state_path = state_path
        self._lock = threading.Lock()
        self.last_status: Optional[RaStatus] = None
        self.last_checked: Optional[datetime] = None
        self.last_error: str = ""
        self._error_reported = False
        self.active: Optional[bool] = None
        self.active_since: Optional[datetime] = None
        self._window_close_sent = ""
        self._load_state()

    # -- persistence -------------------------------------------------------

    def _load_state(self) -> None:
        if not self._state_path:
            return
        try:
            with open(self._state_path) as fh:
                data = json.load(fh).get(self.area, {})
        except (OSError, ValueError):
            return
        self.active = data.get("active")
        since = data.get("active_since")
        self.active_since = datetime.fromisoformat(since) if since else None
        self._window_close_sent = data.get("window_close_sent", "")

    def _save_state(self) -> None:
        if not self._state_path:
            return
        try:
            try:
                with open(self._state_path) as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                data = {}
            data[self.area] = {
                "active": self.active,
                "active_since": self.active_since.isoformat() if self.active_since else None,
                "window_close_sent": self._window_close_sent,
            }
            tmp = f"{self._state_path}.tmp"
            with open(tmp, "w") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, self._state_path)
        except OSError:
            pass

    # -- scheduling --------------------------------------------------------

    def in_window(self, now: datetime) -> bool:
        local = now.astimezone(self._tz).time()
        return self.window[0] <= local < self.window[1]

    def _next_window_start(self, now: datetime) -> datetime:
        local = now.astimezone(self._tz)
        start = local.replace(hour=self.window[0].hour, minute=self.window[0].minute,
                              second=0, microsecond=0)
        if start <= local:
            start += timedelta(days=1)
        return start.astimezone(timezone.utc)

    def _window_end(self, now: datetime) -> datetime:
        local = now.astimezone(self._tz)
        end = local.replace(hour=self.window[1].hour, minute=self.window[1].minute,
                            second=0, microsecond=0)
        return end.astimezone(timezone.utc)

    def _next_check_delay(self, status: RaStatus, active: bool, now: datetime) -> float:
        delay = self.active_interval if active else self.idle_interval
        # Wake shortly after the next boundary NAIPS already told us about.
        boundaries = []
        current = status.active_period(now)
        if current:
            boundaries.append(current.end)
        upcoming = status.next_period(now)
        if upcoming:
            boundaries.append(upcoming.start)
        for b in boundaries:
            seconds = (b - now).total_seconds() + 60
            if 0 < seconds < delay:
                delay = seconds
        # Don't sleep past the end of the watch window; the close is an event.
        until_close = (self._window_end(now) - now).total_seconds() + 1
        if 0 < until_close < delay:
            delay = until_close
        return max(60.0, delay)

    # -- one tick ----------------------------------------------------------

    def check_now(self, now: Optional[datetime] = None) -> RaStatus:
        """Fetch without touching alert state — for the /ra command."""
        status = self._fetch()
        with self._lock:
            self.last_status = status
            self.last_checked = now or datetime.now(timezone.utc)
        return status

    def step(self, now: Optional[datetime] = None) -> float:
        """Run one check if due; return seconds until the next one."""
        now = now or datetime.now(timezone.utc)

        if not self.in_window(now):
            today = now.astimezone(self._tz).strftime("%Y-%m-%d")
            if (self.active and self.last_status is not None
                    and now.astimezone(self._tz).time() >= self.window[1]
                    and self._window_close_sent != today):
                self._window_close_sent = today
                self._save_state()
                self._on_event(EV_WINDOW_CLOSED, self.last_status, now,
                               {"since": self.active_since})
            wait = (self._next_window_start(now) - now).total_seconds()
            # Cap the sleep so a suspended laptop or DST edge self-corrects.
            return max(60.0, min(wait, 3600.0))

        try:
            status = self._fetch()
        except Exception as exc:
            self.last_error = str(exc)
            self._error_count += 1
            # Brief outages are absorbed silently; only a failure that
            # persists across `error_threshold` checks is worth a message.
            if not self._error_reported and self._error_count >= self.error_threshold:
                self._error_reported = True
                self._on_error(self.last_error)
            return self.error_retry
        if self._error_reported:
            self._on_error("")   # recovered
        self._error_reported = False
        self._error_count = 0
        self.last_error = ""

        active = status.is_active(now)
        with self._lock:
            previous = self.active
            self.last_status = status
            self.last_checked = now

        if active and previous is not True:
            self.active = True
            self.active_since = now
            self._save_state()
            self._on_event(EV_ACTIVATED, status, now, {"since": now})
        elif not active and previous is True:
            since = self.active_since
            self.active = False
            self.active_since = None
            self._save_state()
            self._on_event(EV_DEACTIVATED, status, now, {"since": since})
        elif previous is None:
            self.active = active
            self._save_state()

        delay = self._next_check_delay(status, active, now)
        self._on_status(status, active, now, now + timedelta(seconds=delay))
        return delay

    def run(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                delay = self.step()
            except Exception as exc:   # never let the thread die
                self._on_error(f"watch loop error: {exc}")
                delay = self.error_retry
            if stop_event.wait(delay):
                return


# ---------------------------------------------------------------------------
# NOTAM schedule: knowing an activation is coming, not just that it started
#
# The watch above reports a transition when it happens. That is too late to be
# useful on its own: a NOTAM activating R638A/B/C for 11:30-13:45 is usually
# published the day before, and until 11:30 the board said "All deactivated".
# NotamSchedule watches the *periods* NAIPS returns and says, in order:
#
#   scheduled  a new NOTAM'd period has appeared (published / first seen)
#   changed    a known period's times or limits moved
#   cancelled  a known period vanished before it started
#   today      morning-of recap for a period first announced on an earlier day
#   reminder   it starts within `reminder_min`
#
# Activation and deactivation stay with RestrictedAreaWatch. This is driven by
# whatever fetch already happens (StatusCache.on_result) plus a cheap minute
# tick for the time-based ones, so it costs no extra NAIPS traffic.
# ---------------------------------------------------------------------------

EV_SCHEDULED = "scheduled"
EV_CHANGED = "changed"
EV_CANCELLED = "cancelled"
EV_TODAY = "today"
EV_REMINDER = "reminder"


@dataclass
class ScheduleEvent:
    kind: str
    area: str
    period: RaPeriod
    previous: Optional[RaPeriod] = None


def _period_key(area: str, p: RaPeriod) -> str:
    # The NOTAM number identifies a period across a time change; a period
    # without one is identified by its start.
    return f"{area}|{p.notam or p.start.strftime('%Y-%m-%dT%H:%M')}"


def _minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def _p_to_json(p: RaPeriod) -> dict:
    return {"start": p.start.isoformat(), "end": p.end.isoformat(), "notam": p.notam,
            "lower": p.lower, "upper": p.upper, "comment": p.comment}


def _p_from_json(d: dict) -> Optional[RaPeriod]:
    try:
        return RaPeriod(start=datetime.fromisoformat(d["start"]),
                        end=datetime.fromisoformat(d["end"]),
                        notam=d.get("notam", ""), lower=d.get("lower", ""),
                        upper=d.get("upper", ""), comment=d.get("comment", ""))
    except (KeyError, ValueError, TypeError):
        return None


class NotamSchedule:
    """Tracks NOTAM'd periods across fetches and reports what changed.

    Persisted, so a restart neither re-announces nor forgets what it has
    already said. On the very first run (no state file) every upcoming period
    is announced — that is the moment you most want to be told.
    """

    def __init__(self, tz: str = "Australia/Brisbane", reminder_min: float = 30.0,
                 brief_time: dtime = dtime(7, 0), state_path: str = ""):
        self._tz = ZoneInfo(tz)
        self.reminder_sec = max(0.0, reminder_min * 60.0)
        self.brief_time = brief_time
        self._state_path = state_path
        self._lock = threading.Lock()
        # key -> {"area", "period": RaPeriod, "announced_day", "reminded", "today_sent"}
        self.known: dict = {}
        self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if not self._state_path:
            return
        try:
            with open(self._state_path) as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            return
        for key, item in (raw.get("periods") or {}).items():
            p = _p_from_json(item.get("period") or {})
            if p is None:
                continue
            self.known[key] = {
                "area": item.get("area", key.split("|", 1)[0]), "period": p,
                "announced_day": item.get("announced_day", ""),
                "reminded": bool(item.get("reminded")),
                "today_sent": item.get("today_sent", ""),
            }

    def _save(self) -> None:
        if not self._state_path:
            return
        data = {"periods": {
            k: {"area": v["area"], "period": _p_to_json(v["period"]),
                "announced_day": v["announced_day"], "reminded": v["reminded"],
                "today_sent": v["today_sent"]}
            for k, v in self.known.items()
        }}
        try:
            tmp = f"{self._state_path}.tmp"
            with open(tmp, "w") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, self._state_path)
        except OSError:
            pass

    def _day(self, dt: datetime) -> str:
        return dt.astimezone(self._tz).strftime("%Y-%m-%d")

    # -- fetch-driven ------------------------------------------------------

    def update(self, statuses: dict, now: Optional[datetime] = None) -> list:
        """Fold one fetch's result in; return ScheduleEvents (not yet ticked)."""
        now = now or datetime.now(timezone.utc)
        events: list = []
        today = self._day(now)
        with self._lock:
            seen: set = set()
            for area, status in statuses.items():
                if status is None:
                    continue
                for p in status.periods:
                    if p.end <= now:
                        continue
                    key = _period_key(area, p)
                    seen.add(key)
                    old = self.known.get(key)
                    if old is None:
                        # First seen inside the reminder lead: the "scheduled"
                        # message already says how soon, so no second ping.
                        soon = p.start - now <= timedelta(seconds=self.reminder_sec)
                        self.known[key] = {"area": area, "period": p, "announced_day": today,
                                           "reminded": soon, "today_sent": ""}
                        # A period already running is the watch's activation
                        # alert, not news about a schedule.
                        if p.start > now:
                            events.append(ScheduleEvent(EV_SCHEDULED, area, p))
                        continue
                    prev = old["period"]
                    moved = (_minute(prev.start) != _minute(p.start)
                             or _minute(prev.end) != _minute(p.end))
                    limits = (prev.lower, prev.upper) != (p.lower, p.upper)
                    old["period"] = p
                    if moved or limits:
                        if moved and p.start > now:
                            # New start time: the reminder is owed again.
                            old["reminded"] = p.start - now <= timedelta(seconds=self.reminder_sec)
                        events.append(ScheduleEvent(EV_CHANGED, area, p, prev))
            for key, item in list(self.known.items()):
                p = item["period"]
                if p.end <= now - timedelta(days=1):
                    del self.known[key]
                    continue
                if key in seen or item["area"] not in statuses:
                    continue
                # Gone from NAIPS. Before it started that is a cancellation;
                # once running, the watch reports the (early) deactivation.
                del self.known[key]
                if p.start > now:
                    events.append(ScheduleEvent(EV_CANCELLED, item["area"], p))
            self._save()
        return events

    # -- clock-driven ------------------------------------------------------

    def tick(self, now: Optional[datetime] = None) -> list:
        """Reminders and the morning-of recap. Call every minute or so."""
        now = now or datetime.now(timezone.utc)
        events: list = []
        today = self._day(now)
        local = now.astimezone(self._tz)
        brief_due = local.time() >= self.brief_time
        dirty = False
        with self._lock:
            for item in self.known.values():
                p = item["period"]
                if p.end <= now:
                    continue
                if p.start > now:
                    lead = (p.start - now).total_seconds()
                    if not item["reminded"] and self.reminder_sec and lead <= self.reminder_sec:
                        item["reminded"] = True
                        dirty = True
                        events.append(ScheduleEvent(EV_REMINDER, item["area"], p))
                        # A reminder this close makes the recap redundant.
                        item["today_sent"] = today
                        continue
                if (brief_due and self._day(p.start) == today
                        and item["announced_day"] != today and item["today_sent"] != today
                        and p.start > now):
                    item["today_sent"] = today
                    dirty = True
                    events.append(ScheduleEvent(EV_TODAY, item["area"], p))
            if dirty:
                self._save()
        return events

    # -- queries -----------------------------------------------------------

    def upcoming(self, now: Optional[datetime] = None) -> list:
        """[(area, RaPeriod)] not yet ended, soonest first."""
        now = now or datetime.now(timezone.utc)
        with self._lock:
            rows = [(v["area"], v["period"]) for v in self.known.values() if v["period"].end > now]
        return sorted(rows, key=lambda x: (x[1].start, x[0]))


def group_schedule_events(events: list) -> list:
    """Merge events that differ only by area (R638A/B/C share one NOTAM'd
    window) into [(kind, [areas], period, previous)], in input order."""
    out: list = []
    index: dict = {}
    for ev in events:
        key = (ev.kind, _minute(ev.period.start), _minute(ev.period.end))
        if key in index:
            out[index[key]][1].append(ev.area)
        else:
            index[key] = len(out)
            out.append((ev.kind, [ev.area], ev.period, ev.previous))
    return out

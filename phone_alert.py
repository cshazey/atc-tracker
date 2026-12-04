"""Loud phone alerts: Pushover (iPhone and Android) and ntfy (best on Android).

Web push and Telegram arrive as ordinary notifications, which a silenced phone
or a Focus mode swallows. Missing a fast-jet formation going past because the
phone was face down is the failure this module exists for.

Two levels, chosen per activity item (see activity.py):

  alarm   Pushover emergency priority (2): repeats every PUSHOVER_RETRY_SEC
          until you acknowledge it, with a siren. With Critical Alerts turned
          on in the Pushover app it sounds through the mute switch and Focus.
          ntfy priority 5 (max).
          Used for emergencies, anything urgent, and the categories in
          PHONE_ALARM_CATEGORIES (military by default).
  high    Pushover high priority (1): ignores Pushover's quiet hours and
          always makes a sound. ntfy priority 4.
          Used for the rest of PHONE_ALERT_CATEGORIES.

At most PHONE_ALARM_MAX_PER_HOUR alarms an hour; past that they go out as
"high", so a busy afternoon at Amberley cannot leave the phone wailing.

Nothing here blocks the caller: the listener only enqueues.

    python3 phone_alert.py test     send a test alarm to every configured service
"""

from __future__ import annotations

import queue
import sys
import threading
import time
from typing import Callable, Optional
from urllib.parse import urlparse

import requests

import config

ALARM = "alarm"
HIGH = "high"

PUSHOVER_API = "https://api.pushover.net/1/messages.json"

# activity.py levels, repeated here so this module does not import the tracker.
_LEVEL_NOTABLE = 1
_LEVEL_URGENT = 2


def _csv(text: str) -> frozenset:
    return frozenset(p.strip().lower() for p in (text or "").split(",") if p.strip())


class PhoneAlerter:
    def __init__(
        self,
        pushover_token: str = "",
        pushover_user: str = "",
        ntfy_url: str = "",
        ntfy_token: str = "",
        categories: str = "emergency,military,restricted",
        alarm_categories: str = "emergency,military",
        alarm_per_hour: int = 6,
        retry_sec: int = 60,
        expire_sec: int = 1800,
        alarm_sound: str = "siren",
        public_url: str = "",
        on_log: Optional[Callable[..., None]] = None,
        post: Optional[Callable[..., requests.Response]] = None,
    ):
        self.pushover_token = (pushover_token or "").strip()
        self.pushover_user = (pushover_user or "").strip()
        self.ntfy_url = (ntfy_url or "").strip().rstrip("/")
        self.ntfy_token = (ntfy_token or "").strip()
        self.categories = _csv(categories)
        self.alarm_categories = _csv(alarm_categories)
        self.alarm_per_hour = max(0, int(alarm_per_hour))
        # Pushover's limits: retry at least 30 s, expire at most 3 hours.
        self.retry_sec = max(30, int(retry_sec))
        self.expire_sec = min(10800, max(self.retry_sec, int(expire_sec)))
        self.alarm_sound = alarm_sound or "siren"
        self.public_url = (public_url or "").rstrip("/")
        self._on_log = on_log
        self._post = post or requests.post
        self._queue: queue.Queue = queue.Queue(maxsize=200)
        self._alarm_times: list = []
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    # -- configuration -----------------------------------------------------

    @property
    def pushover_enabled(self) -> bool:
        return bool(self.pushover_token and self.pushover_user)

    @property
    def ntfy_enabled(self) -> bool:
        parsed = urlparse(self.ntfy_url)
        return bool(parsed.scheme in ("http", "https") and parsed.netloc
                    and parsed.path.strip("/"))

    @property
    def enabled(self) -> bool:
        return self.pushover_enabled or self.ntfy_enabled

    def services(self) -> list:
        return [n for n, on in (("Pushover", self.pushover_enabled),
                                ("ntfy", self.ntfy_enabled)) if on]

    # -- deciding ----------------------------------------------------------

    def level_for(self, item: dict, now: Optional[float] = None) -> Optional[str]:
        """ALARM, HIGH or None (not sent) for one activity item."""
        category = (item.get("category") or "").lower()
        level = int(item.get("level", 0))
        if level < _LEVEL_NOTABLE:
            return None
        if category != "test" and category not in self.categories:
            return None
        wants_alarm = (level >= _LEVEL_URGENT or category in self.alarm_categories
                       or category == "test")
        if not wants_alarm:
            return HIGH
        now = time.time() if now is None else now
        with self._lock:
            self._alarm_times = [t for t in self._alarm_times if now - t < 3600]
            if len(self._alarm_times) >= self.alarm_per_hour and category != "emergency":
                return HIGH
            self._alarm_times.append(now)
        return ALARM

    def _link(self, url: str) -> str:
        url = url or ""
        if url.startswith(("http://", "https://")):
            return url
        if not self.public_url:
            return ""
        return f"{self.public_url}/{url.lstrip('./')}" if url else f"{self.public_url}/"

    # -- sending -----------------------------------------------------------

    def listener(self, item: dict) -> None:
        """activity.FEED subscriber."""
        level = self.level_for(item)
        if level is None:
            return
        self.enqueue(item, level)

    def enqueue(self, item: dict, level: str) -> None:
        try:
            self._queue.put_nowait((dict(item), level))
        except queue.Full:
            self._log("Phone alert queue full — dropping one", True)

    def start(self) -> None:
        if self._thread is None and self.enabled:
            self._thread = threading.Thread(target=self._worker, daemon=True, name="phone-alert")
            self._thread.start()

    def _worker(self) -> None:
        while True:
            item, level = self._queue.get()
            try:
                self.deliver(item, level)
            except Exception as exc:  # never let one bad send kill the thread
                self._log(f"Phone alert failed: {exc}", True)

    def deliver(self, item: dict, level: str) -> list:
        """Send one item to every configured service. Returns the ones that took it."""
        title = (item.get("title") or "ATC Ops")[:250]
        body = (item.get("body") or title)[:1000]
        link = self._link(item.get("url") or "")
        ok = []
        if self.pushover_enabled and self._send_pushover(title, body, link, level, item.get("at")):
            ok.append("Pushover")
        if self.ntfy_enabled and self._send_ntfy(title, body, link, level, item.get("category", "")):
            ok.append("ntfy")
        return ok

    def _send_pushover(self, title: str, body: str, link: str, level: str,
                       at: Optional[float]) -> bool:
        data = {
            "token": self.pushover_token,
            "user": self.pushover_user,
            "title": title,
            "message": body,
            "priority": 2 if level == ALARM else 1,
        }
        if level == ALARM:
            data.update(retry=self.retry_sec, expire=self.expire_sec, sound=self.alarm_sound)
        if link:
            data.update(url=link, url_title="Open ATC Ops")
        if at:
            data["timestamp"] = int(at)
        return self._ok("Pushover", self._post(PUSHOVER_API, data=data, timeout=15))

    def _send_ntfy(self, title: str, body: str, link: str, level: str, category: str) -> bool:
        parsed = urlparse(self.ntfy_url)
        server = f"{parsed.scheme}://{parsed.netloc}"
        prefix, _, topic = parsed.path.strip("/").rpartition("/")
        if prefix:
            server += "/" + prefix
        payload = {"topic": topic, "title": title, "message": body,
                   "priority": 5 if level == ALARM else 4,
                   "tags": [t for t in ("rotating_light" if level == ALARM else "", category) if t]}
        if link:
            payload["click"] = link
        headers = {"Authorization": f"Bearer {self.ntfy_token}"} if self.ntfy_token else {}
        return self._ok("ntfy", self._post(server, json=payload, headers=headers, timeout=15))

    def _ok(self, name: str, resp) -> bool:
        if 200 <= resp.status_code < 300:
            return True
        detail = ""
        try:
            detail = "; ".join(resp.json().get("errors") or []) or resp.json().get("error", "")
        except Exception:
            pass
        self._log(f"{name} refused a phone alert: HTTP {resp.status_code} {detail}".strip(), True)
        return False

    def _log(self, msg: str, warn: bool = False) -> None:
        if self._on_log is not None:
            try:
                self._on_log(msg, warn)
                return
            except Exception:
                pass
        print(msg, file=sys.stderr)


def from_config(on_log: Optional[Callable[..., None]] = None) -> PhoneAlerter:
    return PhoneAlerter(
        pushover_token=config.PUSHOVER_APP_TOKEN,
        pushover_user=config.PUSHOVER_USER_KEY,
        ntfy_url=config.NTFY_URL,
        ntfy_token=config.NTFY_TOKEN,
        categories=config.PHONE_ALERT_CATEGORIES,
        alarm_categories=config.PHONE_ALARM_CATEGORIES,
        alarm_per_hour=int(config.PHONE_ALARM_MAX_PER_HOUR),
        retry_sec=int(config.PUSHOVER_RETRY_SEC),
        expire_sec=int(config.PUSHOVER_EXPIRE_SEC),
        alarm_sound=config.PUSHOVER_ALARM_SOUND,
        public_url=config.WEB_PUBLIC_URL,
        on_log=on_log,
    )


def _main(argv: list) -> int:
    alerter = from_config()
    if not alerter.enabled:
        print("No phone alert service configured. Set PUSHOVER_APP_TOKEN and "
              "PUSHOVER_USER_KEY (or NTFY_URL) in .env.")
        return 1
    if argv[1:2] != ["test"]:
        print(__doc__)
        return 2
    item = {"category": "test", "level": _LEVEL_URGENT, "at": time.time(),
            "title": "ATC Ops test alarm",
            "body": "This is what a military callsign or an emergency will sound like. "
                    "Acknowledge it to stop the repeats.", "url": ""}
    sent = alerter.deliver(item, ALARM)
    print(f"Test alarm sent via {', '.join(sent)}" if sent else "Test alarm was not accepted")
    return 0 if sent else 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv))

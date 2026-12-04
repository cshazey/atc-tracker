"""One feed of everything worth a human's attention.

Discord, the web app and phone push used to each decide separately what was
notable. Now the tracker publishes notable things here once — an emergency,
a military aircraft turning up, a NOTAM being published, a military callsign
on frequency — and each output takes what it wants:

  * the web app's Alerts tab reads recent() / since()
  * web push (webpush.py) is a listener, filtered per device by category

Categories match webpush.CATEGORIES: emergency, military, restricted,
airspace, radio. Levels: 2 urgent (emergencies, an area going active),
1 notable, 0 informational.

In memory only (the last ~300 items); Discord and the SQLite store remain the
permanent record.
"""

from __future__ import annotations

import collections
import itertools
import re
import threading
import time
from typing import Callable, Optional

# Emoji suit Discord; the web app and phone notifications use their own
# icons and colour code, so feed text is stored without them.
_PICTO = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF"
                    "\u23E9-\u23FA\uFE0F\u200D\u20E3]")


def plain(text: str) -> str:
    """Text without emoji, tidied: "🛡 📅 R638 …" -> "R638 …"."""
    text = _PICTO.sub("", text or "")
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"^[\s·—-]+", "", text).strip()


LEVEL_INFO = 0
LEVEL_NOTABLE = 1
LEVEL_URGENT = 2


class ActivityFeed:
    def __init__(self, maxlen: int = 300):
        self._items: collections.deque = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._listeners: list = []
        # Same (category, dedupe key) inside this window is dropped, so a
        # flapping source cannot spam every output at once.
        self._recent_keys: dict = {}

    def subscribe(self, fn: Callable[[dict], None]) -> None:
        with self._lock:
            self._listeners.append(fn)

    def publish(self, category: str, title: str, body: str = "", level: int = LEVEL_NOTABLE,
                hex_: str = "", url: str = "", key: str = "", dedupe_sec: float = 0.0,
                at: Optional[float] = None) -> Optional[dict]:
        now = at or time.time()
        with self._lock:
            if key and dedupe_sec:
                last = self._recent_keys.get((category, key))
                if last is not None and now - last < dedupe_sec:
                    return None
                self._recent_keys[(category, key)] = now
                if len(self._recent_keys) > 2000:
                    cutoff = now - 3600
                    self._recent_keys = {k: v for k, v in self._recent_keys.items() if v > cutoff}
            item = {"id": next(self._ids), "at": now, "category": category,
                    "title": plain(title), "body": plain(body), "level": int(level),
                    "hex": hex_, "url": url}
            self._items.append(item)
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(dict(item))
            except Exception:
                pass
        return item

    def recent(self, limit: int = 60) -> list:
        with self._lock:
            return list(self._items)[-limit:][::-1]

    def since(self, after_id: int, limit: int = 100) -> list:
        with self._lock:
            return [dict(i) for i in self._items if i["id"] > after_id][-limit:]


FEED = ActivityFeed()


def publish(*args, **kwargs) -> Optional[dict]:
    return FEED.publish(*args, **kwargs)

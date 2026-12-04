#!/usr/bin/env python3
"""
ATC Tracker — multi-station live speech-to-text transcription.
Streams MP3 audio from LiveATC.net, detects transmissions via VAD, transcribes
them with a pluggable local backend (Whisper or Parakeet — see
transcription.py), highlights configurable keywords, records each transmission
to disk, and forwards everything to Discord and Telegram.

Controls:
  1/2/3/… — toggle individual stations on/off
  K       — toggle keyword highlighting on/off
  T       — toggle Telegram forwarding
  P       — pause/resume transcription
  Q / Ctrl+C — quit
"""

import argparse
import collections
import functools
import html
import json
import os
import queue
import random
import re
import shutil
import sys
import threading
import time
import wave
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import miniaudio
import numpy as np
from scipy.signal import butter, sosfilt
import requests
from curl_cffi import requests as cffi_requests
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

import adsb_classify
import adsb_store
import adsb_tracker
import adsb_web
import airspace
import config
import geo
import military_callsigns
import phone_alert
import radio_intel
import restricted_area
import transcription
import transcript_fixes
import activity
import geo_context
from transcript_log import TranscriptLog
from config import (
    ATC_CORRECTIONS,
    AUDIO_PREPROCESSING,
    DISCORD_ALERTS_CHANNEL_ID,
    DISCORD_COMMANDS_CHANNEL_ID,
    KEYWORDS,
    KEYWORDS_EMERGENCY,
    KEYWORDS_INTEREST,
    MAX_COMPRESSION_RATIO,
    MAX_NO_SPEECH_PROB,
    MAX_TRANSMISSION_SEC,
    MIN_AVG_LOGPROB,
    PROMPT_ECHO_MAX_OVERLAP,
    RECONNECT_DELAY_SEC,
    RECONNECT_MAX_DELAY_SEC,
    REPEAT_NGRAM_MAX_WORDS,
    REPEAT_NGRAM_THRESHOLD,
    STREAMS,
    STREAM_IMPERSONATE,
    STREAM_STALL_TIMEOUT_SEC,
    VAD_ADAPTIVE,
    VAD_CHUNK_FRAMES,
    VAD_NOISE_FLOOR_MULT,
    VAD_NOISE_WINDOW_FRAMES,
    VAD_PREROLL_SEC,
    VAD_RMS_THRESHOLD,
    VAD_SAMPLE_RATE,
    VAD_SILENCE_HANGOVER,
    WEAK_AVG_LOGPROB,
    WHISPER_MODEL,
)

_AEST = ZoneInfo("Australia/Brisbane")


def _now_ts() -> str:
    utc = datetime.now(timezone.utc)
    aest = utc.astimezone(_AEST)
    return f"{aest.strftime('%H:%M:%S')} AEST / {utc.strftime('%H:%M:%S')}Z"


def _now_iso() -> str:
    """ISO8601 UTC timestamp for Discord's native embed timestamp field."""
    return datetime.now(timezone.utc).isoformat()


class _TranscriptFeed:
    """Thread-safe ring of the most recent ATC transcripts, for the web map.

    The dashboard shows the latest radio calls beside the traffic picture, so
    you can see what is being *said* next to what is being *tracked*. This is a
    read-through of what already goes to Discord — nothing is transcribed twice
    and no audio is retained here, only the text.
    """

    def __init__(self, maxlen: int):
        self._items: collections.deque = collections.deque(maxlen=max(1, maxlen))
        self._lock = threading.Lock()

    def add(self, item: dict) -> None:
        with self._lock:
            self._items.append(item)

    def recent(self, limit: int = 40) -> list:
        with self._lock:
            items = list(self._items)
        items.reverse()
        return items[: max(0, limit)]


# Deeper than the map sidebar needs: the web app's Radio tab scrolls back.
_transcript_feed = _TranscriptFeed(max(config.ADSB_WEB_NOTES, 400))


def _backfill_transcript_feed(log_dir: Path, per_station: int = 120) -> int:
    """Seed the feed from the tail of each station's CSV, so the web app's
    Radio tab isn't empty for the first minutes after a restart."""
    import csv
    rows = []
    for path in sorted((log_dir / "transcripts").glob("*.csv")):
        try:
            with open(path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 96 * 1024))
                tail = fh.read().decode("utf-8", errors="replace")
            with open(path, newline="", encoding="utf-8") as fh:
                header = next(csv.reader(fh), None)
            if not header:
                continue
            body = tail.split("\n", 1)[1] if size > 96 * 1024 else tail.split("\n", 1)[-1]
            reader = csv.DictReader(StringIO(body), fieldnames=header)
            for row in list(reader)[-per_station:]:
                try:
                    at = datetime.fromisoformat(row["received_at_utc"]).timestamp()
                except (KeyError, ValueError, TypeError):
                    continue
                text = row.get("text") or ""
                rows.append({
                    "at": at,
                    "ts": datetime.fromtimestamp(at, _AEST).strftime("%H:%M:%S"),
                    "icao": row.get("station_id", ""), "station": row.get("station_name", ""),
                    "text": text, "tier": _keyword_tier(text), "military": [],
                    "callsigns": [], "backfill": True,
                })
        except OSError:
            continue
    rows.sort(key=lambda r: r["at"])
    for r in rows[-_transcript_feed._items.maxlen:]:
        _transcript_feed.add(r)
    return len(rows)


def recent_transcripts(limit: int = 40) -> list:
    """Newest-first ATC transcripts for the web dashboard's `/api/notes`."""
    return _transcript_feed.recent(limit)


# ---------------------------------------------------------------------------
# Shared runtime state
# ---------------------------------------------------------------------------

class RuntimeConfig:
    """Persist runtime changes that should survive restarts."""

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()
        self._stream_urls: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception:
            return
        stream_urls = data.get("stream_urls", {})
        if isinstance(stream_urls, dict):
            self._stream_urls = {
                str(k).upper(): str(v)
                for k, v in stream_urls.items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }

    def _save_locked(self) -> None:
        data = {"stream_urls": dict(sorted(self._stream_urls.items()))}
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(self._path)

    def stream_overrides(self) -> dict[str, str]:
        with self._lock:
            return dict(self._stream_urls)

    def set_stream_url(self, icao: str, url: str) -> None:
        with self._lock:
            self._stream_urls[icao.upper()] = url
            self._save_locked()

    def reset_stream_url(self, icao: str) -> bool:
        with self._lock:
            existed = icao.upper() in self._stream_urls
            self._stream_urls.pop(icao.upper(), None)
            self._save_locked()
            return existed


class StationHealth:
    """Per-station liveness counters, surfaced by /health."""

    __slots__ = ("last_audio_at", "last_tx_at", "reconnects", "dropped", "connected", "active_url")

    def __init__(self):
        self.last_audio_at: Optional[float] = None
        self.last_tx_at: Optional[float] = None
        self.reconnects = 0
        self.dropped = 0
        self.connected = False
        self.active_url = ""


class SharedState:
    def __init__(self, keywords_enabled: bool, runtime_config: RuntimeConfig):
        self.keywords_enabled = keywords_enabled
        self.paused = False
        self.recording_enabled = config.RECORDING_ENABLED
        self.military_enabled = config.MILITARY_DETECTION_ENABLED
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self.station_enabled: dict = {}
        self.display: Optional["LiveDisplay"] = None
        self._runtime_config = runtime_config
        self._default_stream_urls = {s["icao"]: s["url"] for s in STREAMS}
        self._stream_urls = dict(self._default_stream_urls)
        self._stream_versions = {s["icao"]: 0 for s in STREAMS}
        self.health = {s["icao"]: StationHealth() for s in STREAMS}
        self._vad_thresholds = {
            s["icao"]: s.get("vad_threshold", VAD_RMS_THRESHOLD) for s in STREAMS
        }
        for icao, url in runtime_config.stream_overrides().items():
            if icao in self._stream_urls:
                self._stream_urls[icao] = url

    def toggle_keywords(self) -> bool:
        with self._lock:
            self.keywords_enabled = not self.keywords_enabled
            return self.keywords_enabled

    def set_keywords(self, enabled: bool) -> None:
        with self._lock:
            self.keywords_enabled = enabled

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self.paused = paused

    def set_recording(self, enabled: bool) -> None:
        with self._lock:
            self.recording_enabled = enabled

    def set_military(self, enabled: bool) -> None:
        with self._lock:
            self.military_enabled = enabled

    def get_vad_threshold(self, icao: str) -> float:
        with self._lock:
            return self._vad_thresholds.get(icao, VAD_RMS_THRESHOLD)

    def set_vad_threshold(self, icao: str, value: float) -> None:
        with self._lock:
            self._vad_thresholds[icao.upper()] = value

    def toggle_pause(self) -> bool:
        with self._lock:
            self.paused = not self.paused
            return self.paused

    def toggle_station(self, icao: str) -> bool:
        with self._lock:
            self.station_enabled[icao] = not self.station_enabled.get(icao, True)
            return self.station_enabled[icao]

    def is_enabled(self, icao: str) -> bool:
        return self.station_enabled.get(icao, True)

    def get_stream_url(self, icao: str) -> str:
        with self._lock:
            return self._stream_urls.get(icao, self._default_stream_urls.get(icao, ""))

    def get_default_stream_url(self, icao: str) -> str:
        return self._default_stream_urls.get(icao, "")

    def get_stream_url_snapshot(self, icao: str) -> tuple[str, int]:
        with self._lock:
            return (
                self._stream_urls.get(icao, self._default_stream_urls.get(icao, "")),
                self._stream_versions.get(icao, 0),
            )

    def get_stream_url_version(self, icao: str) -> int:
        with self._lock:
            return self._stream_versions.get(icao, 0)

    def set_stream_url(self, icao: str, url: str) -> bool:
        icao = icao.upper()
        with self._lock:
            if self._stream_urls.get(icao) == url:
                return False
            self._stream_urls[icao] = url
            self._stream_versions[icao] = self._stream_versions.get(icao, 0) + 1
        self._runtime_config.set_stream_url(icao, url)
        return True

    def reset_stream_url(self, icao: str) -> bool:
        icao = icao.upper()
        default_url = self._default_stream_urls.get(icao, "")
        with self._lock:
            changed = self._stream_urls.get(icao) != default_url
            self._stream_urls[icao] = default_url
            if changed:
                self._stream_versions[icao] = self._stream_versions.get(icao, 0) + 1
        persisted = self._runtime_config.reset_stream_url(icao)
        return changed or persisted

    def bump_stream_url_version(self, icao: str) -> None:
        """Signals the station's stream loop to drop its connection and redial.
        The loop already watches this counter to pick up /seturl changes."""
        icao = icao.upper()
        with self._lock:
            self._stream_versions[icao] = self._stream_versions.get(icao, 0) + 1

    def has_stream_override(self, icao: str) -> bool:
        with self._lock:
            return self._stream_urls.get(icao) != self._default_stream_urls.get(icao)


def _valid_stream_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _format_stream_url_line(state: SharedState, station: dict) -> str:
    icao = station["icao"]
    suffix = " (override)" if state.has_stream_override(icao) else " (default)"
    return f"{icao} {station['name']}: <code>{html.escape(state.get_stream_url(icao))}</code>{suffix}"


# ---------------------------------------------------------------------------
# Live terminal UI
# ---------------------------------------------------------------------------

class LiveDisplay:
    """Renders the TUI at ~10 fps from a dedicated thread.

    Uses Rich only for formatting (Panel/Text/color); cursor control is done
    directly with ANSI sequences so it works regardless of how the process
    was launched. All worker threads call .log() and the render thread owns
    stdout exclusively while active.
    """

    # header: top-border + 3 info lines + 2 separators + N station lines + controls + bottom-border
    _HEADER_LINES = 8  # base count excluding stations

    def __init__(self, model: str, state: SharedState, console: Console):
        self._model = model
        self._state = state
        self._console = console
        self._lines: collections.deque = collections.deque(maxlen=500)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._prev_height = 0
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="render"
        )

    # ── Public API (thread-safe) ────────────────────────────────────────────

    def log(self, line: Text) -> None:
        with self._lock:
            self._lines.append(line)

    def refresh(self) -> None:
        pass  # render loop picks up changes on next tick

    # ── Context manager ─────────────────────────────────────────────────────

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *args):
        self._stop.set()
        self._thread.join(timeout=2)

    # ── Render loop ─────────────────────────────────────────────────────────

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._draw()
            time.sleep(0.1)

    def _draw(self) -> None:
        cols, rows = shutil.get_terminal_size((80, 24))
        header_size = self._HEADER_LINES + len(STREAMS)
        log_visible = max(3, rows - header_size - 4)

        # Render panels into a string buffer using Rich for colour/borders
        buf = StringIO()
        tmp = Console(
            file=buf, width=cols,
            force_terminal=True, force_interactive=True,
            highlight=False, no_color=False,
        )
        tmp.print(Panel(
            self._build_header(),
            title="[bold cyan]ATC Tracker[/bold cyan]",
            border_style="cyan",
        ))
        header_height = len(buf.getvalue().splitlines())

        with self._lock:
            visible = list(self._lines)[-log_visible:]

        if visible:
            log_text = Text()
            for i, line in enumerate(visible):
                log_text.append_text(line)
                if i < len(visible) - 1:
                    log_text.append("\n")
        else:
            log_text = Text("  waiting for transmissions...", style="dim")

        tmp.print(Panel(
            log_text,
            title="[dim]Transmissions[/dim]",
            border_style="dim",
        ))

        lines = buf.getvalue().splitlines()
        # The frame must never be taller than the terminal. log_visible counts
        # log *entries*, but a long entry wraps onto several lines inside the
        # panel; if the frame overflows, its top scrolls into scrollback, the
        # cursor-up below can't reach it, and every redraw leaves another copy
        # of the header behind. Drop the oldest log lines (just under the log
        # panel's top border) until it fits, keeping both panels' borders.
        max_height = max(1, rows - 1)
        overflow = len(lines) - max_height
        if overflow > 0:
            log_body_start = header_height + 1
            log_body_len = len(lines) - log_body_start - 1  # minus bottom border
            drop = min(overflow, max(0, log_body_len - 1))
            del lines[log_body_start:log_body_start + drop]
            if len(lines) > max_height:  # terminal shorter than the header itself
                lines = lines[:max_height]
        height = len(lines)

        # Build one output string: cursor-up, then overwrite each line
        out: list = []
        if self._prev_height > 0:
            out.append(f"\033[{self._prev_height}A\r")
        for line in lines:
            out.append(f"\r\033[2K{line}\n")
        # Clear leftover lines if render shrank
        for _ in range(max(0, self._prev_height - height)):
            out.append("\r\033[2K\n")

        sys.stdout.write("".join(out))
        sys.stdout.flush()
        self._prev_height = height

    # ── Header ──────────────────────────────────────────────────────────────

    def _build_header(self) -> Text:
        h = Text()

        h.append("  Model   : ", style="dim")
        h.append(self._model + "\n", style="cyan")

        h.append("  Keywords: ", style="dim")
        kw = self._state.keywords_enabled
        h.append("ON   " if kw else "OFF  ", style="green" if kw else "yellow")
        h.append("  Telegram: ", style="dim")
        if not config.TELEGRAM_ENABLED:
            h.append("OFF", style="yellow")
            h.append("  (not configured)", style="dim")
        elif _telegram_active:
            h.append("ON", style="green")
            h.append(f"  →  {config.TELEGRAM_CHAT_ID}  (/help for commands)", style="dim")
        else:
            h.append("OFF", style="yellow")
            h.append("  (press T to enable)", style="dim")
        if self._state.paused:
            h.append("  ⏸ PAUSED", style="bold red")
        h.append("\n")

        h.append("  Discord : ", style="dim")
        if config.DISCORD_ENABLED:
            h.append("ON", style="green")
            h.append("  (see #commands for commands)", style="dim")
        else:
            h.append("OFF", style="yellow")
        h.append("\n")

        h.append("  " + "─" * 50 + "\n", style="dim cyan")

        for i, s in enumerate(STREAMS, 1):
            enabled = self._state.is_enabled(s["icao"])
            h.append(f"  [{i}] {s['icao']}  {s['name']:<16}  ")
            h.append("ON   \n" if enabled else "MUTED\n",
                     style="green" if enabled else "red")

        h.append("  " + "─" * 50 + "\n", style="dim cyan")
        h.append("  [K] keywords   [T] telegram   [P] pause/resume   [Q] quit", style="dim")

        return h


# Module-level display reference used by _post_telegram (set in main).
_display_ref: Optional[LiveDisplay] = None

# Runtime toggle for Telegram sending — off by default even when credentials
# are configured. Toggle with the "T" key. Gates _post_telegram only; Discord
# and the terminal/log file are unaffected.
_telegram_active: bool = False

# Set in main(); read by /health so the command handler doesn't need them
# threaded through every call site.
_transcriber_ref: Optional["Transcriber"] = None
_backend_name: str = config.STT_BACKEND


# ---------------------------------------------------------------------------
# HTTP stream source for miniaudio
# ---------------------------------------------------------------------------

class LiveATCSource(miniaudio.StreamableSource):
    _BUFFER_MAX = 65536

    def __init__(self, url: str, headers: dict, stall_timeout: float = STREAM_STALL_TIMEOUT_SEC):
        self._deque: collections.deque = collections.deque()
        self._deque_bytes = 0
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._error: Optional[Exception] = None
        self._stall_timeout = stall_timeout
        self.last_data_at: Optional[float] = None
        self.resolved_url = url
        self._thread = threading.Thread(target=self._fetch, args=(url, headers), daemon=True)
        self._thread.start()

    def _fetch(self, url: str, headers: dict):
        resp = None
        try:
            # curl_cffi, not requests: LiveATC's edges (s1-bos etc.) fingerprint
            # the TLS handshake and reset any connection that doesn't look like
            # a real browser. Python's OpenSSL handshake is reset every time,
            # whatever headers it sends; impersonate="chrome" makes the
            # handshake (and UA / sec-ch-ua headers) match Chrome.
            #
            # allow_redirects is the point of using d.liveatc.net: it 302s to
            # whichever edge currently serves the mount.
            resp = cffi_requests.get(
                url, headers=headers, stream=True, timeout=30,
                allow_redirects=True, impersonate=STREAM_IMPERSONATE,
            )
            resp.raise_for_status()
            self.resolved_url = resp.url
            content_type = (resp.headers.get("content-type") or "").lower()
            if content_type.startswith("text/"):
                # A Cloudflare challenge or error page. Without this check
                # miniaudio only says "failed to init decoder (-203)".
                raise IOError(
                    f"LiveATC sent a web page ({content_type}), not audio — "
                    "likely a bot challenge or a dead mount"
                )
            for chunk in resp.iter_content(chunk_size=4096):
                if self._stop.is_set():
                    return
                if not chunk:
                    continue
                with self._cond:
                    self.last_data_at = time.monotonic()
                    self._deque.append(chunk)
                    self._deque_bytes += len(chunk)
                    while self._deque_bytes > self._BUFFER_MAX and self._deque:
                        dropped = self._deque.popleft()
                        self._deque_bytes -= len(dropped)
                    self._cond.notify_all()
            raise IOError("stream ended")
        except Exception as exc:
            with self._cond:
                self._error = exc
                self._cond.notify_all()
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

    def wait_ready(self, timeout: float) -> None:
        """Block until the first audio arrives; raise the real fetch error if not.

        miniaudio reads the stream header inside stream_any(), and any exception
        from read() there is swallowed into an opaque "failed to init decoder
        (-203)". Waiting here first means a reset, 403 or challenge page is
        reported as itself.
        """
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self._deque and self._error is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise IOError(f"no audio within {timeout:.0f}s of connecting")
                self._cond.wait(timeout=min(remaining, 1.0))
            if not self._deque and self._error is not None:
                raise IOError(f"Stream fetch error: {self._error}") from self._error

    def read(self, num_bytes: int) -> bytes:
        result = bytearray()
        while len(result) < num_bytes:
            with self._cond:
                # The stall check has to live here, not in the consumer loop: a
                # LiveATC edge that holds the socket open but stops sending
                # parks this thread in the wait() below, so the consumer never
                # gets another iteration in which to notice.
                waiting_since = time.monotonic()
                while not self._deque and not self._stop.is_set() and self._error is None:
                    self._cond.wait(timeout=1.0)
                    idle_since = self.last_data_at or waiting_since
                    if time.monotonic() - idle_since > self._stall_timeout:
                        raise IOError(
                            f"stream stalled — no audio for {self._stall_timeout}s"
                        )
                # Drain whatever arrived before the error: audio already in the
                # buffer is still good, and discarding it truncates the final
                # transmission of every disconnect.
                if self._error is not None and not self._deque:
                    if result:
                        break  # hand back the tail, raise on the next read
                    raise IOError(f"Stream fetch error: {self._error}") from self._error
                if self._stop.is_set() and not self._deque:
                    break
                while self._deque and len(result) < num_bytes:
                    chunk = self._deque.popleft()
                    self._deque_bytes -= len(chunk)
                    need = num_bytes - len(result)
                    if len(chunk) <= need:
                        result.extend(chunk)
                    else:
                        result.extend(chunk[:need])
                        leftover = chunk[need:]
                        self._deque.appendleft(leftover)
                        self._deque_bytes += len(leftover)
                # Return as soon as anything is in hand. miniaudio asks for 64 KB
                # per read, and LiveATC sends ~2 KB/s, so waiting to fill the
                # request held every decode back by about a minute. A short read
                # is fine; only an empty one means end of stream.
                if result:
                    break
        return bytes(result)

    def close(self):
        self._stop.set()
        with self._cond:
            self._cond.notify_all()


# ---------------------------------------------------------------------------
# Voice Activity Detection
# ---------------------------------------------------------------------------

class VoiceActivityDetector:
    """RMS gate with an adaptive noise floor.

    The configured threshold is a floor, not a ceiling: if a feed turns hissy
    mid-event its own noise would otherwise sit above the gate and hold it
    permanently open, turning the whole stream into one endless "transmission".
    Tracking a rolling low percentile of recent frames and requiring speech to
    sit a multiple above it keeps the gate honest on a degraded feed.
    """

    def __init__(self, threshold: float = VAD_RMS_THRESHOLD, adaptive: bool = VAD_ADAPTIVE):
        self.threshold = threshold
        self.adaptive = adaptive
        self._recent: collections.deque = collections.deque(maxlen=VAD_NOISE_WINDOW_FRAMES)
        self._floor = 0.0
        self._since_recompute = 0

    def set_base_threshold(self, threshold: float) -> None:
        self.threshold = threshold

    @property
    def effective_threshold(self) -> float:
        if not self.adaptive:
            return self.threshold
        return max(self.threshold, self._floor * VAD_NOISE_FLOOR_MULT)

    def is_speech(self, chunk: np.ndarray) -> bool:
        rms = float(np.sqrt(np.mean(chunk ** 2)))
        speech = rms > self.effective_threshold
        if self.adaptive and not speech:
            # Only non-speech frames inform the noise floor, so a long
            # transmission cannot drag the floor up after itself.
            self._recent.append(rms)
            self._since_recompute += 1
            if self._since_recompute >= 100 and len(self._recent) >= 50:
                self._floor = float(np.percentile(np.fromiter(self._recent, dtype=np.float32), 20))
                self._since_recompute = 0
        return speech


class AudioPreprocessor:
    """Bandpass filter (300–3400 Hz) + squelch click trim + amplitude normalisation for VHF radio audio."""

    _SR = VAD_SAMPLE_RATE
    # VHF squelch opens/closes with a brief noise click; trim those edges before Whisper sees the audio.
    _LEAD_SAMPLES = int(_SR * 0.080)   # 80 ms — squelch open click
    _TAIL_SAMPLES = int(_SR * 0.050)   # 50 ms — squelch close click

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self._sos = butter(4, [300 / 8000.0, 3400 / 8000.0], btype='bandpass', output='sos')

    def process(self, audio: np.ndarray, preroll_samples: int = 0) -> np.ndarray:
        """`preroll_samples` is how much of `audio` precedes the VAD trigger.

        The lead trim is only allowed to eat into that pre-roll. Without a
        pre-roll to spend it would take 80 ms off the start of the transmission
        itself, which is where the callsign lives.
        """
        if not self.enabled or len(audio) == 0:
            return audio
        filtered = sosfilt(self._sos, audio).astype(np.float32)
        lead = min(self._LEAD_SAMPLES, max(0, preroll_samples))
        trim = lead + self._TAIL_SAMPLES
        if len(filtered) > trim:
            filtered = filtered[lead: len(filtered) - self._TAIL_SAMPLES]
        peak = float(np.percentile(np.abs(filtered), 95))
        if peak > 1e-6:
            filtered = (filtered * (0.7 / peak)).clip(-1.0, 1.0).astype(np.float32)
        return filtered


_preprocessor = AudioPreprocessor(enabled=AUDIO_PREPROCESSING)


# ---------------------------------------------------------------------------
# Transmission audio buffer
# ---------------------------------------------------------------------------

class TransmissionBuffer:
    """Accumulates a transmission, with a rolling pre-roll of the audio just
    before it started. VHF speech begins at the same instant the gate opens,
    so without a pre-roll the first syllable of the callsign is already gone by
    the time VAD has decided this is speech."""

    def __init__(self, sample_rate: int = VAD_SAMPLE_RATE, preroll_sec: float = VAD_PREROLL_SEC):
        self._chunks: list = []
        self._sample_rate = sample_rate
        preroll_chunks = max(1, int((preroll_sec * sample_rate) / VAD_CHUNK_FRAMES))
        self._preroll: collections.deque = collections.deque(maxlen=preroll_chunks)
        self._preroll_samples = 0

    def observe_silence(self, chunk: np.ndarray):
        """Feed a non-speech chunk into the pre-roll ring (dropped once the
        transmission ends, kept as lead-in when one starts)."""
        if not self._chunks:
            self._preroll.append(chunk)

    def append(self, chunk: np.ndarray):
        if not self._chunks and self._preroll:
            self._chunks.extend(self._preroll)
            self._preroll_samples = sum(len(c) for c in self._preroll)
            self._preroll.clear()
        self._chunks.append(chunk)

    def flush(self) -> tuple[np.ndarray, int]:
        """Returns (audio, preroll_samples)."""
        if not self._chunks:
            return np.array([], dtype=np.float32), 0
        audio = np.concatenate(self._chunks)
        preroll = self._preroll_samples
        self._chunks = []
        self._preroll_samples = 0
        return audio, preroll

    @property
    def duration_seconds(self) -> float:
        return sum(len(c) for c in self._chunks) / self._sample_rate


# ---------------------------------------------------------------------------
# Transcriber thread
# ---------------------------------------------------------------------------

class Transcriber:
    _MIN_DURATION = 0.7
    # 95th-percentile amplitude of the RAW audio; below this the clip is squelch
    # noise that tripped VAD rather than speech. Sits just above the 0.003 RMS
    # gate so it rejects only marginal trips.
    _MIN_PEAK = 0.005

    def __init__(
        self,
        backend: transcription.TranscriptionBackend,
        state: SharedState,
        log_file: Optional[Path] = None,
        recordings_dir: Optional[Path] = None,
        transcript_log: Optional[TranscriptLog] = None,
    ):
        self._backend = backend
        self._state = state
        self._log_file = log_file
        self._recordings_dir = recordings_dir
        self._transcript_log = transcript_log
        self._queue: queue.Queue = queue.Queue(maxsize=24)
        self._recent: dict = {}  # icao -> (text, monotonic_time) for dedup
        self._prompts = {s["icao"]: s.get("prompt", "") for s in STREAMS}
        self.gated = 0      # transmissions rejected by the quality gate
        self._thread = threading.Thread(target=self._worker, daemon=True, name="transcriber")
        self._thread.start()

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    def submit(
        self,
        audio: np.ndarray,
        raw_audio: np.ndarray,
        duration: float,
        icao: str,
        station_name: str,
        ts: str,
        ts_iso: str,
    ) -> bool:
        if duration < self._MIN_DURATION:
            return False
        # Checked against the raw audio, not the processed audio: the
        # preprocessor normalises the 95th percentile to 0.7, so this test
        # would never fire on its output.
        if len(raw_audio) and float(np.percentile(np.abs(raw_audio), 95)) < self._MIN_PEAK:
            return False
        try:
            self._queue.put_nowait((audio, raw_audio, duration, icao, station_name, ts, ts_iso))
            return True
        except queue.Full:
            self._state.health[icao].dropped += 1
            self._tui_log(Text(f"⚠ [{icao}] Transcriber busy — dropping TX", style="yellow"))
            return False

    def _tui_log(self, line: Text) -> None:
        if self._state.display:
            self._state.display.log(line)

    def _worker(self):
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                break
            audio, raw_audio, duration, icao, station_name, ts, ts_iso = item
            try:
                segments = self._backend.transcribe(audio, prompt=self._prompts.get(icao, ""))
                text = _apply_quality_gate(segments)
                if text:
                    self._log(text, icao, station_name, ts, ts_iso, duration, raw_audio)
                elif segments:
                    self.gated += 1
            except Exception as exc:
                msg = str(exc)
                if "401" in msg or "authentication" in msg.lower() or "username or password" in msg.lower():
                    self._tui_log(Text(
                        "⚠ HuggingFace auth failed — check HUGGINGFACE_TOKEN in .env",
                        style="red",
                    ))
                else:
                    self._tui_log(Text(f"⚠ Transcription error [{icao}]: {exc}", style="red"))
            finally:
                self._queue.task_done()

    def _save_recording(self, raw_audio: np.ndarray, icao: str) -> Optional[Path]:
        """Writes the pre-preprocessing audio, so recordings stay a faithful
        source for re-transcription and for bench_stt.py."""
        if not self._recordings_dir or not self._state.recording_enabled or not len(raw_audio):
            return None
        try:
            now = datetime.now(timezone.utc).astimezone(_AEST)
            day_dir = self._recordings_dir / now.strftime("%Y-%m-%d")
            day_dir.mkdir(parents=True, exist_ok=True)
            path = day_dir / f"{icao}_{now.strftime('%H%M%S')}.wav"
            pcm = (np.clip(raw_audio, -1.0, 1.0) * 32767).astype(np.int16)
            with wave.open(str(path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(VAD_SAMPLE_RATE)
                wf.writeframes(pcm.tobytes())
            return path
        except Exception as exc:
            self._tui_log(Text(f"⚠ Recording failed [{icao}]: {exc}", style="dim yellow"))
            return None

    def _log(
        self,
        text: str,
        icao: str,
        station_name: str,
        ts: str,
        ts_iso: str,
        duration: float = 0.0,
        raw_audio: Optional[np.ndarray] = None,
    ):
        raw_text = text
        text = _apply_atc_corrections(text)
        if _is_hallucination(text, prompt=self._prompts.get(icao, "")):
            self.gated += 1
            return
        # Persist before outbound delivery, enrichment and Discord deduplication.
        # Separate real transmissions with identical words still matter when
        # studying phrase frequency; they each get a row in the local CSV.
        if self._transcript_log is not None:
            try:
                self._transcript_log.append(
                    received_at=ts_iso, station_id=icao, station_name=station_name,
                    duration=duration, backend=self._backend.name,
                    raw_text=raw_text, text=text,
                )
            except Exception as exc:
                self._tui_log(Text(f"⚠ Transcript CSV failed [{icao}]: {exc}", style="bold red"))
        now = time.monotonic()
        prev_text, prev_time = self._recent.get(icao, ("", 0.0))
        if text == prev_text and now - prev_time < 20.0:
            return
        self._recent[icao] = (text, now)
        self._state.health[icao].last_tx_at = time.time()

        recording = self._save_recording(raw_audio if raw_audio is not None else np.array([]), icao)
        rec_name = recording.name if recording and config.KEEP_RECORDINGS else ""
        try:
            military = _military_matches(text, self._state)
            highlight = KEYWORDS + [m.matched_text for m in military]

            dur_str = f"({duration:.1f}s) " if duration > 0 else ""
            line = Text()
            line.append(f"[{ts}] {icao} {station_name:<16} {dur_str}│ ", style="bold green")
            line.append_text(_highlight_keywords(text, highlight, enabled=self._state.keywords_enabled))
            self._tui_log(line)
            if military:
                self._tui_log(Text(
                    f"{'':>{len(ts) + 2}} \U0001f6e9 {_military_summary(military)}",
                    style="bold magenta" if any(m.strong for m in military) else "dim magenta",
                ))

            tier = _keyword_tier(text)
            if any(m.strong for m in military):
                tier = max(tier, TIER_INTEREST)
            _send_telegram(text, ts, icao, station_name, tier, military)
            _send_discord(text, ts, ts_iso, icao, station_name, tier, rec_name, military)
            mentions = _process_radio_intel(
                text, icao, station_name, ts, ts_iso, tier, military, recording, self._state,
            )
            if not self._state.paused:
                _send_military_radio(text, icao, station_name, ts_iso, rec_name, military, mentions)
                try:
                    _publish_radio_activity(text, icao, station_name, tier, military)
                except Exception:
                    pass
            if mentions:
                self._tui_log(Text(
                    f"{'':>{len(ts) + 2}} \U0001f4fb " + " · ".join(
                        m.callsign.canonical + (f" → {m.track.label()}" if m.track is not None else "")
                        for m in mentions
                    ),
                    style="cyan",
                ))
            _transcript_feed.add({
                "at": time.time(),
                "ts": ts,
                "icao": icao,
                "station": station_name,
                "text": text,
                "tier": tier,
                "military": [m.label for m in military if m.strong],
                "callsigns": [
                    {
                        "callsign": m.callsign.canonical,
                        "kind": m.callsign.kind,
                        "hex": m.track.hex if m.track is not None else "",
                    }
                    for m in mentions
                ],
            })
            if self._log_file:
                try:
                    with open(self._log_file, "a", encoding="utf-8") as f:
                        f.write(f"{ts} | {icao} | {station_name} | {text} | {rec_name}\n")
                except Exception:
                    pass
        finally:
            # Once transcribed (and any Discord attachment read into memory) the
            # audio has served its purpose — drop it so recordings/ never grows.
            if recording is not None and not config.KEEP_RECORDINGS:
                try:
                    recording.unlink(missing_ok=True)
                except OSError:
                    pass

    def shutdown(self):
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout=10)


# ---------------------------------------------------------------------------
# Hallucination filter
# ---------------------------------------------------------------------------

# Matches any 1–4 char sequence repeated 8+ times (e.g. "9.9.9.9.9.9.9.9.9")
_REPETITION_RE = re.compile(r'(.{1,4})\1{7,}')

# Short filler phrases Whisper emits on silence/noise. Whisper's training data
# was full of subtitle files, so it falls back to sign-off lines when there is
# nothing to hear.
_WHISPER_FILLERS = frozenset({
    "you", ".", "", "thank you", "thanks", "thanks for watching",
    "thank you for watching", "bye", "bye bye", "okay", "ok", "yeah",
    "please subscribe", "subtitles by the amara.org community", "the end",
})

_WORD_RE = re.compile(r"[a-z0-9]+")


def _normalise_words(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def _has_repeated_ngram(
    words: list[str],
    max_n: int = REPEAT_NGRAM_MAX_WORDS,
    threshold: int = REPEAT_NGRAM_THRESHOLD,
) -> bool:
    """True if any 1..max_n word phrase repeats back-to-back `threshold` times.

    The old character-level filter only caught 1–4 character loops, so real
    failures like "North Carolina, " x70 and "turning base, " x12 went straight
    through to Discord — 8.5% of the historical log lines.
    """
    n_words = len(words)
    for n in range(1, max_n + 1):
        if n * threshold > n_words:
            break
        for i in range(n_words - n * threshold + 1):
            phrase = words[i:i + n]
            if all(words[i + k * n: i + (k + 1) * n] == phrase for k in range(1, threshold)):
                return True
    return False


def _ngrams(words: list[str], n: int = 5) -> set:
    if len(words) < n:
        return {tuple(words)} if words else set()
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def _is_prompt_echo(text: str, prompt: str) -> bool:
    """True when the output is mostly the station's own prompt read back.

    Whisper reproduces its initial_prompt verbatim on low-content audio, and
    does so at high confidence (an observed echo scored avg_logprob -0.152), so
    no confidence threshold catches this — it has to be compared to the prompt.
    """
    if not prompt:
        return False
    words = _normalise_words(text)
    if len(words) < 5:
        return False
    text_grams = _ngrams(words)
    if not text_grams:
        return False
    overlap = len(text_grams & _prompt_grams(prompt)) / len(text_grams)
    return overlap > PROMPT_ECHO_MAX_OVERLAP


@functools.lru_cache(maxsize=32)
def _prompt_grams(prompt: str) -> frozenset:
    return frozenset(_ngrams(_normalise_words(prompt)))


def _is_hallucination(text: str, prompt: str = "") -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if _REPETITION_RE.search(stripped):
        return True
    if stripped.rstrip(".!?").lower() in _WHISPER_FILLERS:
        return True
    words = _normalise_words(stripped)
    if not words:
        return True
    if _has_repeated_ngram(words):
        return True
    if _is_prompt_echo(stripped, prompt):
        return True
    return False


def _apply_quality_gate(segments: list) -> str:
    """Drops segments the model itself flagged as low quality, then joins.

    mlx-whisper computes avg_logprob / no_speech_prob / compression_ratio but
    never rejects on them: compression_ratio_threshold only triggers a retry at
    a higher temperature, and the last result is kept regardless. A prompt-echo
    loop was measured at compression_ratio 14.54 against a sane ceiling of 2.4,
    so the rejection has to happen here.
    """
    kept: list[str] = []
    for seg in segments:
        text = (seg.text or "").strip()
        if not text:
            continue
        if seg.compression_ratio is not None and seg.compression_ratio > MAX_COMPRESSION_RATIO:
            continue
        if seg.avg_logprob is not None and seg.avg_logprob < MIN_AVG_LOGPROB:
            continue
        if (
            seg.no_speech_prob is not None
            and seg.no_speech_prob > MAX_NO_SPEECH_PROB
            and seg.avg_logprob is not None
            and seg.avg_logprob < WEAK_AVG_LOGPROB
        ):
            continue
        kept.append(text)
    return " ".join(kept).strip()


# ---------------------------------------------------------------------------
# Keyword helpers
# ---------------------------------------------------------------------------

@functools.lru_cache(maxsize=256)
def _kw_pattern(kw: str) -> re.Pattern:
    return re.compile(r"\b" + re.escape(kw) + r"\b", re.IGNORECASE)


@functools.lru_cache(maxsize=8)
def _kw_union(keywords: tuple) -> re.Pattern:
    alternatives = "|".join(re.escape(kw) for kw in sorted(keywords, key=len, reverse=True))
    return re.compile(r"\b(?:" + alternatives + r")\b", re.IGNORECASE)


def _has_keywords(text: str, keywords: list) -> bool:
    return bool(keywords) and _kw_union(tuple(keywords)).search(text) is not None


def _matched_keywords(text: str, keywords: list) -> list[str]:
    return [kw for kw in keywords if _kw_pattern(kw).search(text)]


# Alert tiers. EMERGENCY pings @here; INTEREST posts to #alerts silently;
# NONE goes only to the station's own channel.
TIER_NONE = 0
TIER_INTEREST = 1
TIER_EMERGENCY = 2


def _keyword_tier(text: str) -> int:
    if _has_keywords(text, KEYWORDS_EMERGENCY):
        return TIER_EMERGENCY
    if _has_keywords(text, KEYWORDS_INTEREST):
        return TIER_INTEREST
    return TIER_NONE


# ---------------------------------------------------------------------------
# Military callsign detection (see military_callsigns.py)
#
# A strong hit — an exact callsign, or a misheard one corroborated by a flight
# number and military context — raises the transmission to TIER_INTEREST even
# when no keyword fired. A weak hit is annotated on the station's own message
# but never escalated: the registry holds 400+ words and Whisper mangles enough
# of them that alerting on every near-miss would bury the real ones.
# ---------------------------------------------------------------------------

def _military_matches(text: str, state: Optional[SharedState] = None) -> list:
    if state is not None and not state.military_enabled:
        return []
    return military_callsigns.detect(text)


def _military_summary(matches: list, strong_only: bool = False) -> str:
    picked = [m for m in matches if m.strong or not strong_only]
    return " · ".join(m.describe() for m in picked)


_ATC_CORRECTIONS = [(re.compile(p, re.IGNORECASE), r) for p, r in ATC_CORRECTIONS]


def _apply_atc_corrections(text: str) -> str:
    for pattern, replacement in _ATC_CORRECTIONS:
        text = pattern.sub(replacement, text)
    if config.TRANSCRIPT_FIXES_ENABLED:
        # Context-aware phonetic-alphabet and place-name repairs for the
        # Australian accent ("Yankee Kelo Whiskey", "Corpus Point").
        try:
            text = transcript_fixes.apply(text)
        except Exception:
            pass
    return text


def _highlight_keywords(text: str, keywords: list, enabled: bool) -> Text:
    if not enabled:
        return Text(text)

    spans: list = []
    for kw in keywords:
        for m in _kw_pattern(kw).finditer(text):
            spans.append((m.start(), m.end()))

    if not spans:
        return Text(text)

    spans.sort()
    merged: list = []
    for s, e in spans:
        if merged and s < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))

    result = Text()
    pos = 0
    for s, e in merged:
        if pos < s:
            result.append(text[pos:s])
        result.append(text[s:e], style="bold bright_red")
        pos = e
    if pos < len(text):
        result.append(text[pos:])
    return result


# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------

# One pooled session for Discord and Telegram: keep-alive skips a TLS handshake
# on every post.
_http = requests.Session()

# Telegram is sent from its own thread so a slow API never stalls the
# transcriber or the ADS-B poller, which both used to block on it.
_telegram_queue: queue.Queue = queue.Queue(maxsize=100)
_telegram_thread: Optional[threading.Thread] = None
_telegram_thread_lock = threading.Lock()


def _telegram_worker() -> None:
    while True:
        message = _telegram_queue.get()
        try:
            _send_telegram_now(message)
        finally:
            _telegram_queue.task_done()


def _post_telegram(message: str) -> None:
    global _telegram_thread
    if not config.TELEGRAM_ENABLED or not _telegram_active:
        return
    with _telegram_thread_lock:
        if _telegram_thread is None:
            _telegram_thread = threading.Thread(
                target=_telegram_worker, daemon=True, name="telegram-outbox"
            )
            _telegram_thread.start()
    try:
        _telegram_queue.put_nowait(message)
    except queue.Full:
        if _display_ref is not None:
            _display_ref.log(Text("⚠ Telegram outbox full, dropping message", style="dim yellow"))


def _send_telegram_now(message: str) -> None:
    try:
        _http.post(
            f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": config.TELEGRAM_CHAT_ID,
                "text": message,
                "parse_mode": "HTML",
            },
            timeout=10,
        )
    except Exception as exc:
        if _display_ref is not None:
            _display_ref.log(Text(f"⚠ Telegram send failed: {exc}", style="dim yellow"))


def _send_telegram(
    text: str,
    ts: str,
    icao: str,
    station_name: str,
    tier: int,
    military: Optional[list] = None,
) -> None:
    label = _stn(icao, station_name)
    if tier == TIER_EMERGENCY:
        header = f"\U0001f6a8 <b>[EMERGENCY]</b> {label}"
    elif tier == TIER_INTEREST:
        header = f"\U0001f534 <b>[ALERT]</b> {label}"
    else:
        header = f"\U0001f4fb {label}"
    body = f"{header}\n<code>[{ts}]</code> {html.escape(text)}"
    if military:
        body += f"\n\U0001f6e9 <b>{html.escape(_military_summary(military))}</b>"
    _post_telegram(body)


def _send_startup_notification(state: SharedState) -> None:
    ts = _now_ts()
    lines = [f"\U0001f7e2 <b>ATC Tracker started</b>  <code>[{ts}]</code>", ""]
    for s in STREAMS:
        enabled = state.is_enabled(s["icao"])
        icon = "✅" if enabled else "\U0001f507"
        lines.append(f"{icon} {s['icao']} {s['name']}")
    _post_telegram("\n".join(lines))


# ---------------------------------------------------------------------------
# Discord helpers (dual-send alongside Telegram — see DISCORD.md)
# ---------------------------------------------------------------------------

_DISCORD_API = "https://discord.com/api/v10"


class DiscordOutbox:
    """Background sender so Discord can never stall an audio or decode thread.

    Everything the tracker sends goes through here. A connect/disconnect used to
    do up to three blocking HTTP calls from inside _stream_loop, during which
    LiveATCSource silently discards the oldest buffered MP3 bytes and corrupts
    the decoder.
    """

    def __init__(self, maxsize: int = 200):
        self._queue: queue.Queue = queue.Queue(maxsize=maxsize)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._worker, daemon=True, name="discord-outbox")
        self._thread.start()

    def submit(
        self,
        channel_id: str,
        content: Optional[str] = None,
        embed: Optional[dict] = None,
        priority: bool = False,
        message_id: Optional[str] = None,
        allowed_mentions: Optional[dict] = None,
        file: Optional[tuple] = None,
        delete: bool = False,
    ) -> None:
        if not config.DISCORD_ENABLED or not channel_id:
            return
        item = (
            channel_id, content, dict(embed) if embed else None, message_id,
            allowed_mentions, file, delete,
        )
        try:
            self._queue.put_nowait(item)
            return
        except queue.Full:
            if priority:
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                    self._queue.put_nowait(item)
                    return
                except Exception:
                    pass
            if _display_ref is not None:
                _display_ref.log(Text("⚠ Discord outbox full — dropping transcript post", style="dim yellow"))

    @property
    def depth(self) -> int:
        return self._queue.qsize()

    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                self._queue.task_done()
                break
            channel_id, content, embed, message_id, allowed_mentions, file, delete = item
            try:
                if delete and message_id:
                    _delete_discord(channel_id, message_id)
                elif message_id:
                    _edit_discord(channel_id, message_id, content=content, embed=embed)
                else:
                    _post_discord(
                        channel_id, content=content, embed=embed,
                        allowed_mentions=allowed_mentions, file=file,
                    )
            finally:
                self._queue.task_done()
            # Discord allows ~5 messages / 5s per channel; a small gap keeps a
            # busy feed from spending its time in 429 retries.
            self._stop.wait(0.25)

    def shutdown(self) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout=5)


_discord_outbox: Optional[DiscordOutbox] = None
# Set in main(). Module-level so _handle_command can reach it, the same way it
# reaches _transcriber_ref and _discord_outbox.
_adsb_poller: Optional["adsb_tracker.AdsbPoller"] = None


def _stn(icao: str, station_name: str = "") -> str:
    """How a radio position is named to people: ICAO plus facility, then its
    full name ("YBCG TWR · Gold Coast Tower"). A bare id such as "YBCG"
    read as the Gold Coast aerodrome when the feed is Brisbane Centre."""
    code = next((s.get("code") for s in config.STREAMS if s["icao"] == icao), "") or icao.replace("_", " ")
    return f"{code} · {station_name}" if station_name else code


def _discord_channel_for(icao: str) -> str:
    for s in STREAMS:
        if s["icao"] == icao:
            return s.get("discord_channel_id", "")
    return ""


def _discord_payload(
    content: Optional[str],
    embed: Optional[dict],
    allowed_mentions: Optional[dict] = None,
) -> dict:
    payload: dict = {}
    if content:
        payload["content"] = content[:2000]
    if embed:
        embed["title"] = embed.get("title", "")[:256]
        if embed.get("description"):
            embed["description"] = embed["description"][:4096]
        payload["embeds"] = [embed]
    if payload:
        # Explicit by default: without this an embed containing "@everyone" in
        # transcribed audio could ping the server.
        payload["allowed_mentions"] = allowed_mentions or {"parse": []}
    return payload


def _discord_request(
    method: str, url: str, payload: dict, what: str, file: Optional[tuple] = None,
) -> Optional[dict]:
    headers = {"Authorization": f"Bot {config.DISCORD_BOT_TOKEN}"}

    def send():
        if file is None:
            return _http.request(method, url, json=payload, headers=headers, timeout=10)
        name, data, ctype = file
        return _http.request(
            method, url, headers=headers, timeout=30,
            data={"payload_json": json.dumps(payload)},
            files={"files[0]": (name, data, ctype)},
        )

    try:
        resp = send()
        if resp.status_code == 429:
            retry_after = 1.0
            try:
                retry_after = float(resp.json().get("retry_after", 1.0))
            except Exception:
                pass
            time.sleep(min(retry_after, 5.0) + 0.05)
            resp = send()
        if resp.status_code >= 400:
            if _display_ref is not None:
                _display_ref.log(Text(
                    f"⚠ Discord {what} failed: HTTP {resp.status_code} {resp.text[:200]}",
                    style="dim yellow",
                ))
            return None
        return resp.json()
    except Exception as exc:
        if _display_ref is not None:
            _display_ref.log(Text(f"⚠ Discord {what} failed: {exc}", style="dim yellow"))
        return None


def _post_discord(
    channel_id: str,
    content: Optional[str] = None,
    embed: Optional[dict] = None,
    allowed_mentions: Optional[dict] = None,
    file: Optional[tuple] = None,
) -> Optional[str]:
    """`file` is (filename, bytes, content_type), held in memory so the source
    recording can be deleted as soon as it has been transcribed."""
    if not config.DISCORD_ENABLED or not channel_id:
        return None
    payload = _discord_payload(content, embed, allowed_mentions)
    if not payload:
        return None
    if file is not None:
        payload["attachments"] = [{"id": 0, "filename": file[0]}]
    data = _discord_request(
        "POST", f"{_DISCORD_API}/channels/{channel_id}/messages", payload,
        f"send [{channel_id}]", file=file,
    )
    return (data or {}).get("id")


def _edit_discord(
    channel_id: str,
    message_id: str,
    content: Optional[str] = None,
    embed: Optional[dict] = None,
) -> bool:
    if not config.DISCORD_ENABLED or not channel_id or not message_id:
        return False
    payload = _discord_payload(content, embed)
    if not payload:
        return False
    data = _discord_request(
        "PATCH", f"{_DISCORD_API}/channels/{channel_id}/messages/{message_id}", payload,
        f"edit [{channel_id}]",
    )
    return data is not None


def _delete_discord(channel_id: str, message_id: str) -> bool:
    """Delete one of our own messages (a bot never needs Manage Messages for that)."""
    if not config.DISCORD_ENABLED or not channel_id or not message_id:
        return False
    headers = {"Authorization": f"Bot {config.DISCORD_BOT_TOKEN}"}
    url = f"{_DISCORD_API}/channels/{channel_id}/messages/{message_id}"
    try:
        resp = _http.request("DELETE", url, headers=headers, timeout=10)
        if resp.status_code == 429:
            try:
                time.sleep(min(float(resp.json().get("retry_after", 1.0)), 5.0) + 0.05)
            except Exception:
                time.sleep(1.0)
            resp = _http.request("DELETE", url, headers=headers, timeout=10)
        # 404: already gone, which is what we wanted.
        return resp.status_code in (200, 204, 404)
    except Exception as exc:
        if _display_ref is not None:
            _display_ref.log(Text(f"⚠ Discord delete failed: {exc}", style="dim yellow"))
        return False


def _channel_last_message_id(channel_id: str) -> str:
    """Id of the newest message in a channel, from the channel object.

    One cheap GET; how a live card knows whether it has been buried under
    newer messages and should be re-posted at the bottom.
    """
    if not config.DISCORD_ENABLED or not channel_id:
        return ""
    headers = {"Authorization": f"Bot {config.DISCORD_BOT_TOKEN}"}
    try:
        resp = _http.get(f"{_DISCORD_API}/channels/{channel_id}", headers=headers, timeout=10)
        if resp.status_code != 200:
            return ""
        return str(resp.json().get("last_message_id") or "")
    except Exception:
        return ""


def _enqueue_discord(
    channel_id: str,
    content: Optional[str] = None,
    embed: Optional[dict] = None,
    priority: bool = False,
    message_id: Optional[str] = None,
    allowed_mentions: Optional[dict] = None,
    file: Optional[tuple] = None,
    delete: bool = False,
) -> None:
    if _discord_outbox is not None:
        _discord_outbox.submit(
            channel_id, content=content, embed=embed, priority=priority,
            message_id=message_id, allowed_mentions=allowed_mentions,
            file=file, delete=delete,
        )
    elif delete and message_id:
        _delete_discord(channel_id, message_id)
    elif message_id:
        _edit_discord(channel_id, message_id, content=content, embed=embed)
    else:
        _post_discord(
            channel_id, content=content, embed=embed,
            allowed_mentions=allowed_mentions, file=file,
        )


def _pin_discord(channel_id: str, message_id: str) -> None:
    if not config.DISCORD_ENABLED or not channel_id or not message_id:
        return
    headers = {"Authorization": f"Bot {config.DISCORD_BOT_TOKEN}"}
    try:
        resp = _http.put(
            f"{_DISCORD_API}/channels/{channel_id}/pins/{message_id}",
            headers=headers, timeout=10,
        )
        if resp.status_code >= 400 and _display_ref is not None:
            _display_ref.log(Text(
                f"⚠ Discord pin failed [{channel_id}]: HTTP {resp.status_code} {resp.text[:200]}",
                style="dim yellow",
            ))
    except Exception as exc:
        if _display_ref is not None:
            _display_ref.log(Text(f"⚠ Discord pin failed: {exc}", style="dim yellow"))


_TIER_COLOR = {
    TIER_NONE: 0x2ECC71,        # green
    TIER_INTEREST: 0xE67E22,    # orange
    TIER_EMERGENCY: 0xE74C3C,   # red
}


def _send_discord(
    text: str,
    ts: str,
    ts_iso: str,
    icao: str,
    station_name: str,
    tier: int,
    recording: str = "",
    military: Optional[list] = None,
) -> None:
    if tier == TIER_EMERGENCY:
        title = f"\U0001f6a8 {_stn(icao, station_name)}"
    elif tier == TIER_INTEREST:
        title = f"\U0001f534 {_stn(icao, station_name)}"
    else:
        title = f"\U0001f4fb {_stn(icao, station_name)}"
    # "timestamp" drives Discord's own localized clock display in the embed —
    # set to when the transmission was received (ts_iso), not when this POST
    # happens, since transcription can lag behind receipt by several seconds.
    footer = f"{ts} · {recording}" if recording else ts
    embed = {
        "title": title,
        "description": text,
        "color": _TIER_COLOR[tier],
        "footer": {"text": footer},
        "timestamp": ts_iso,
    }
    if military:
        strong = [m for m in military if m.strong]
        embed["fields"] = [{
            "name": "\U0001f6e9 Military callsign" if strong else "\U0001f6e9 Possible military callsign",
            "value": _military_summary(military)[:1000],
            "inline": False,
        }]
    channel_id = _discord_channel_for(icao)
    if channel_id:
        _enqueue_discord(channel_id, embed=dict(embed))
    if tier == TIER_NONE or not DISCORD_ALERTS_CHANNEL_ID:
        return

    alert_embed = dict(embed)
    if tier == TIER_EMERGENCY:
        matched = ", ".join(_matched_keywords(text, KEYWORDS_EMERGENCY)) or "emergency"
        alert_embed["title"] = f"\U0001f6a8 EMERGENCY — {_stn(icao, station_name)}"
        _enqueue_discord(
            DISCORD_ALERTS_CHANNEL_ID,
            content=f"@here **{matched.upper()}** on {_stn(icao, station_name)}",
            embed=alert_embed,
            priority=True,
            allowed_mentions={"parse": ["everyone"]},
        )
    else:
        labels = _matched_keywords(text, KEYWORDS_INTEREST)
        labels += [m.label for m in (military or []) if m.strong]
        matched = ", ".join(dict.fromkeys(labels))
        alert_embed["title"] = f"\U0001f534 {matched or 'ALERT'} — {_stn(icao, station_name)}"
        _enqueue_discord(DISCORD_ALERTS_CHANNEL_ID, embed=alert_embed, priority=True)


def _send_discord_startup(state: SharedState, backend_name: str = "") -> None:
    lines = ["\U0001f7e2 **ATC Tracker started**", ""]
    for s in STREAMS:
        icon = "✅" if state.is_enabled(s["icao"]) else "\U0001f507"
        lines.append(f"{icon} {s['icao']} {s['name']}")
    if backend_name:
        lines.append(f"\nSTT backend: `{backend_name}`")
    lines.append("Send `/help` for commands.")
    _enqueue_discord(DISCORD_COMMANDS_CHANNEL_ID, content="\n".join(lines))


def _html_to_discord_md(html_text: str) -> str:
    """Convert the small HTML subset Telegram replies use into Discord markdown."""
    out = html_text.replace("<b>", "**").replace("</b>", "**")
    out = out.replace("<code>", "`").replace("</code>", "`")
    # <pre> carries the aircraft tables, which only line up in a monospaced
    # block. Telegram renders the tag directly; Discord needs a fence.
    out = out.replace("<pre>", "```\n").replace("</pre>", "\n```")
    return html.unescape(out)


def _discord_respond(msg: str) -> None:
    _post_discord(DISCORD_COMMANDS_CHANNEL_ID, content=_html_to_discord_md(msg))


def _broadcast_station_status(station: dict, enabled: bool) -> None:
    if not config.DISCORD_ENABLED:
        return
    channel_id = station.get("discord_channel_id", "")
    if not channel_id:
        return
    icon = "✅" if enabled else "\U0001f507"
    label = "Active" if enabled else "Muted"
    embed = {
        "title": f"{icon} {station['icao']} {station['name']} — {label}",
        "color": 0x2ECC71 if enabled else 0x95A5A6,
        "footer": {"text": _now_ts()},
    }
    _enqueue_discord(channel_id, embed=embed)


def _broadcast_pause_status(paused: bool) -> None:
    if not config.DISCORD_ENABLED:
        return
    icon = "⏸" if paused else "▶️"
    label = "Paused" if paused else "Resumed"
    detail = "Transcription & forwarding stopped" if paused else "Transcription active"
    embed = {
        "title": f"{icon} ATC Tracker {label}",
        "description": detail,
        "color": 0xF1C40F if paused else 0x2ECC71,
        "footer": {"text": _now_ts()},
    }
    for s in STREAMS:
        channel_id = s.get("discord_channel_id", "")
        if channel_id:
            _enqueue_discord(channel_id, embed=dict(embed))


# One long-lived status message per station channel, created and pinned once at
# startup then edited in place. The previous design posted and pinned a fresh
# message on every connect/disconnect, which spams the channel and walks into
# Discord's hard cap of 50 pins per channel over a long event.
_stream_status_message: dict = {}  # channel_id -> message_id


_STATUS_TITLE_MARKER = "— Connected"
_STATUS_TITLE_MARKERS = (_STATUS_TITLE_MARKER, "— Disconnected", "— Starting…")


def _find_existing_status_message(
    channel_id: str, markers: tuple = _STATUS_TITLE_MARKERS
) -> Optional[str]:
    """Looks for a status message this bot already pinned in the channel.

    Reusing it across restarts matters: creating a fresh one every startup would
    still march towards Discord's 50-pin ceiling over a weekend of restarts,
    just more slowly than the old post-per-transition behaviour did.

    ``markers`` selects which kind of pinned message to match, so the ADS-B
    board can reuse the same discovery logic without colliding with the
    per-station stream status.
    """
    headers = {"Authorization": f"Bot {config.DISCORD_BOT_TOKEN}"}
    for path in ("pins/messages", "pins"):
        try:
            resp = requests.get(f"{_DISCORD_API}/channels/{channel_id}/{path}",
                                headers=headers, timeout=10)
            if resp.status_code != 200:
                continue
            data = resp.json()
            items = data if isinstance(data, list) else data.get("items", [])
            for item in items:
                msg = item.get("message", item) if isinstance(item, dict) else {}
                if not msg.get("author", {}).get("bot"):
                    continue
                for embed in msg.get("embeds", []):
                    title = embed.get("title") or ""
                    if any(marker in title for marker in markers):
                        return msg.get("id")
            return None
        except Exception:
            continue
    return None


def _init_stream_status_messages(state: SharedState) -> None:
    """Establishes the per-station pinned status message, reusing the one from a
    previous run when there is one. Runs at startup on the main thread, where
    blocking on HTTP is harmless."""
    if not config.DISCORD_ENABLED:
        return
    for station in STREAMS:
        channel_id = station.get("discord_channel_id", "")
        if not channel_id:
            continue
        embed = {
            "title": f"⚪ {station['icao']} {station['name']} — Starting…",
            "color": 0x95A5A6,
            "footer": {"text": _now_ts()},
        }
        existing = _find_existing_status_message(channel_id)
        if existing and _edit_discord(channel_id, existing, embed=embed):
            _stream_status_message[channel_id] = existing
            continue
        message_id = _post_discord(channel_id, embed=embed)
        if message_id:
            _stream_status_message[channel_id] = message_id
            _pin_discord(channel_id, message_id)


def _broadcast_stream_status(station: dict, connected: bool, detail: str = "") -> None:
    """Updates the station's pinned status message. Called on state transitions
    only (not on every reconnect attempt), so a persistently down feed does not
    generate traffic while it retries."""
    if not config.DISCORD_ENABLED:
        return
    channel_id = station.get("discord_channel_id", "")
    if not channel_id:
        return
    if connected:
        embed = {
            "title": f"\U0001f7e2 {station['icao']} {station['name']} — Connected",
            "color": 0x2ECC71,
            "footer": {"text": _now_ts()},
        }
    else:
        embed = {
            "title": f"\U0001f534 {station['icao']} {station['name']} — Disconnected",
            "description": f"{detail[:200]}\nReconnecting…" if detail else "Reconnecting…",
            "color": 0xE74C3C,
            "footer": {"text": _now_ts()},
        }
    message_id = _stream_status_message.get(channel_id)
    if message_id:
        _enqueue_discord(channel_id, embed=embed, message_id=message_id)
    else:
        # No pinned message (startup failed or Discord came up late) — fall back
        # to a normal post rather than losing the status entirely.
        _enqueue_discord(channel_id, embed=embed)


# ---------------------------------------------------------------------------
# Live ADS-B tracking → Discord
#
# The poller in adsb_tracker knows nothing about Discord; it hands TrackEvents
# to the callback wired up in main(). Everything that turns one of those into a
# message lives here, alongside the transcript formatters it shares conventions
# with (_TIER_COLOR, _now_ts, _now_iso, the outbox).
#
# adsb.fi's terms require attribution. It goes in the board description as a
# real link (Discord does not render links in footers) and in every event
# embed's footer, so it cannot be lost by editing one of them out.
# ---------------------------------------------------------------------------

_ADSB_ATTRIBUTION = "Data: [adsb.fi](https://adsb.fi) · [globe](https://globe.adsbexchange.com/)"

_adsb_board_message: dict = {}  # channel_id -> message_id
_ADSB_BOARD_MARKERS = ("Military & notable", "Military & display", "Gold Coast air picture")

_ADSB_EVENT_ICON = {
    adsb_tracker.EV_APPEARED: "\U0001f4e1",       # satellite antenna
    adsb_tracker.EV_DISAPPEARED: "\U0001f4f4",    # phone off
    adsb_tracker.EV_ZONE_ENTER: "\U0001f3af",     # target
    adsb_tracker.EV_ZONE_EXIT: "↗️",
    adsb_tracker.EV_ZONE_PREDICT: "⏱️",
    adsb_tracker.EV_DEPARTURE: "\U0001f6eb",
    adsb_tracker.EV_INBOUND: "\U0001f6ec",
    adsb_tracker.EV_LANDED: "\U0001f6ec",
    adsb_tracker.EV_EMERGENCY: "\U0001f6a8",
    adsb_tracker.EV_POSITION: "\U0001f6e9️",
}


def _heard_text(heard: Optional[dict]) -> str:
    """'YBCG_TWR 2 min ago: “Wolf two one, cleared…”'."""
    if not heard:
        return ""
    mins = max(0, int((time.time() - heard.get("at", 0)) // 60))
    when = "just now" if mins == 0 else f"{mins} min ago"
    quote = (heard.get("text") or "")[:200]
    return f"{heard.get('icao', '?')} {when}: “{quote}”"


def _adsb_event_embed(ev) -> dict:
    track = ev.track
    icon = _ADSB_EVENT_ICON.get(ev.kind, "✈️")
    lines = []
    if track.classification.title:
        lines.append(f"**{track.classification.title}**")
    if ev.detail:
        lines.append(ev.detail)
    lines.append(f"[Track on globe.adsbexchange.com]({track.globe_url()})")

    embed = {
        "title": f"{icon} {ev.headline}"[:256],
        "description": "\n".join(lines),
        "color": _TIER_COLOR[ev.tier],
        "footer": {"text": f"{_now_ts()} · {track.hex.upper()} · data adsb.fi"},
        "timestamp": _now_iso(),
    }
    fields = []
    if ev.zone_name:
        fields.append({"name": "Zone", "value": ev.zone_name, "inline": True})
    if track.reg:
        fields.append({"name": "Registration", "value": track.reg, "inline": True})
    if track.typ:
        fields.append({"name": "Type", "value": track.typ, "inline": True})
    if track.squawk:
        fields.append({"name": "Squawk", "value": track.squawk, "inline": True})
    heard = _heard_text(track.heard())
    if heard:
        fields.append({"name": "\U0001f4fb Last heard", "value": heard[:1024], "inline": False})
    reasons = track.classification.reason_text()
    if reasons:
        # Why this was flagged. Shown on every alert on purpose: a bad
        # classifier rule is then obvious from the message itself rather than
        # something you have to go digging in the code to work out.
        fields.append({"name": "Matched on", "value": reasons[:1024], "inline": False})
    if fields:
        embed["fields"] = fields[:7]
    return embed


def _adsb_channels_for(ev) -> list:
    """Which channels this event belongs in."""
    if ev.kind in adsb_tracker.ZONE_EVENTS:
        return [config.DISCORD_CHANNEL_AIRSPACE] if config.DISCORD_CHANNEL_AIRSPACE else []
    channels = []
    if ev.military or ev.track.classification.interesting:
        if config.DISCORD_CHANNEL_MILITARY:
            channels.append(config.DISCORD_CHANNEL_MILITARY)
    elif config.DISCORD_CHANNEL_FLIGHTS:
        channels.append(config.DISCORD_CHANNEL_FLIGHTS)
    # Aerodrome movements belong in the flights channel even for military
    # aircraft — that is the channel someone watches to see what is using YBCG.
    if ev.kind in (
        adsb_tracker.EV_DEPARTURE,
        adsb_tracker.EV_INBOUND,
        adsb_tracker.EV_LANDED,
    ) and config.DISCORD_CHANNEL_FLIGHTS:
        if config.DISCORD_CHANNEL_FLIGHTS not in channels:
            channels.append(config.DISCORD_CHANNEL_FLIGHTS)
    return channels


# Timeline wording for events folded into an aircraft's live card, and
# which of them are news (worth re-posting the card at the bottom).
_CARD_EVENT_TEXT = {
    adsb_tracker.EV_ZONE_ENTER: ("\U0001f3af", "entered {zone}", True),
    adsb_tracker.EV_ZONE_EXIT: ("↗️", "left {zone}", False),
    adsb_tracker.EV_ZONE_PREDICT: ("⏱️", "heading for {zone}", False),
    adsb_tracker.EV_INBOUND: ("\U0001f6ec", "inbound to {home}", True),
    adsb_tracker.EV_DEPARTURE: ("\U0001f6eb", "departed {home}", True),
    adsb_tracker.EV_LANDED: ("\U0001f6ec", "landed {home}", True),
    adsb_tracker.EV_EMERGENCY: ("\U0001f6a8", "{headline}", True),
    adsb_tracker.EV_DISAPPEARED: ("\U0001f507", "signal lost", False),
}


def _card_note_for_event(ev) -> bool:
    """Fold an event into its aircraft's live card. True if a card holds it."""
    if _adsb_live_cards is None or ev.kind not in _CARD_EVENT_TEXT:
        return False
    icon, template, news = _CARD_EVENT_TEXT[ev.kind]
    text = template.format(zone=ev.zone_name or ev.zone_id or "zone",
                           home=config.ADSB_HOME_ICAO, headline=ev.headline)
    where = _ctx(ev.track.as_dict()).get("where") if ev.track.lat is not None else ""
    if ev.kind == adsb_tracker.EV_ZONE_PREDICT and ev.eta_sec:
        text += f" (~{max(1, round(ev.eta_sec / 60))} min)"
    elif where:
        text += f" · {where}"
    return _adsb_live_cards.note(ev.hex, icon, text, at=ev.at, news=news)


def _publish_adsb_activity(ev) -> None:
    """The notable subset of ADS-B events, for the web app and phone push."""
    t = ev.track
    try:
        where = _ctx(t.as_dict()).get("where") or t.position_text()
    except Exception:
        where = t.position_text()
    name = t.label()
    typ = t.descr or t.typ or "aircraft"
    mil = t.classification.military or ev.military
    cat = "military" if mil else "airspace"
    if ev.tier >= TIER_EMERGENCY:
        activity.publish("emergency", f"\U0001f6a8 {ev.headline}", ev.detail or where,
                         level=activity.LEVEL_URGENT, hex_=t.hex, url=_web_link(t.hex),
                         key=f"{t.hex}:emg", dedupe_sec=300)
    elif ev.kind == adsb_tracker.EV_APPEARED and t.classification.interesting:
        activity.publish(cat, f"\U0001f4e1 {name} ({typ}) in range", where,
                         level=activity.LEVEL_NOTABLE, hex_=t.hex, url=_web_link(t.hex),
                         key=f"{t.hex}:appeared", dedupe_sec=1800)
    elif ev.kind == adsb_tracker.EV_ZONE_ENTER and ev.tier >= TIER_INTEREST:
        activity.publish(cat, f"\U0001f3af {name} entered {ev.zone_name}", f"{typ} · {where}",
                         level=activity.LEVEL_NOTABLE, hex_=t.hex, url=_web_link(t.hex),
                         key=f"{t.hex}:zone", dedupe_sec=config.AIRSPACE_FOLD_COOLDOWN_SEC)
    elif ev.kind in (adsb_tracker.EV_INBOUND, adsb_tracker.EV_DEPARTURE) and mil:
        verb = "inbound to" if ev.kind == adsb_tracker.EV_INBOUND else "departed"
        activity.publish("military", f"✈️ {name} {verb} {config.ADSB_HOME_ICAO}",
                         f"{typ} · {ev.detail}", level=activity.LEVEL_NOTABLE, hex_=t.hex,
                         url=_web_link(t.hex), key=f"{t.hex}:{ev.kind}", dedupe_sec=900)
    elif ev.kind == adsb_tracker.EV_DISAPPEARED and t.classification.interesting:
        activity.publish(cat, f"\U0001f507 {name} out of range", ev.detail,
                         level=activity.LEVEL_INFO, hex_=t.hex)


def _send_adsb_event(ev, state: SharedState) -> None:
    """Route one TrackEvent to Discord (and Telegram for the loud ones)."""
    if state.paused:
        return
    embed = _adsb_event_embed(ev)
    emergency = ev.tier >= TIER_EMERGENCY

    try:
        _publish_adsb_activity(ev)
    except Exception:
        pass

    # The live-card view already carries these — a fresh post per poll is
    # exactly the position spam we are getting rid of, so route them to the
    # cards only. Emergencies, zone events and aerodrome movements are discrete
    # and still worth their own message.
    cards_on = config.DISCORD_ENABLED and config.ADSB_LIVE_CARDS_ENABLED
    card_covered = ev.kind in (
        adsb_tracker.EV_APPEARED,
        adsb_tracker.EV_POSITION,
        adsb_tracker.EV_DISAPPEARED,
    )
    # Everything that happens to an aircraft with a live card is written onto
    # that card's timeline. With ADSB_CARD_ABSORB_EVENTS (the default) the
    # card is then the only #mil-tracker message about it: one sortie, one
    # message, re-posted at the bottom when there is news.
    on_card = cards_on and _card_note_for_event(ev)
    fold = on_card and config.ADSB_CARD_ABSORB_EVENTS and not emergency
    # Records the time even when this entry is posted anyway (no card yet), so
    # the sortie's *next* zone entry folds rather than alerting again.
    zone_alert_due = (
        ev.kind == adsb_tracker.EV_ZONE_ENTER
        and (_adsb_live_cards is None or _adsb_live_cards.airspace_alert_due(ev.hex, ev.at))
    )

    if not (cards_on and card_covered):
        for channel_id in _adsb_channels_for(ev):
            if fold:
                if channel_id == config.DISCORD_CHANNEL_MILITARY:
                    continue          # the card carries it
                if ev.kind in adsb_tracker.ZONE_EVENTS and not zone_alert_due:
                    continue          # first entry alerts; the rest is timeline
            _enqueue_discord(channel_id, embed=dict(embed), priority=emergency)

    if emergency and config.DISCORD_ALERTS_CHANNEL_ID:
        _enqueue_discord(
            config.DISCORD_ALERTS_CHANNEL_ID,
            content=f"@here **{ev.headline}**",
            embed=dict(embed),
            priority=True,
            allowed_mentions={"parse": ["everyone"]},
        )

    # Telegram mirrors only the things worth a phone buzz. A transponder drop
    # over water flaps, so it is deliberately not one of them.
    if config.TELEGRAM_ENABLED and (
        emergency
        or (ev.kind == adsb_tracker.EV_ZONE_ENTER and ev.tier >= TIER_INTEREST and not fold)
        or (ev.military and ev.kind == adsb_tracker.EV_APPEARED)
    ):
        detail = f"\n{html.escape(ev.detail)}" if ev.detail else ""
        _post_telegram(f"<b>{html.escape(ev.headline)}</b>{detail}")

    if _display_ref is not None:
        style = "bold red" if emergency else ("bold cyan" if ev.military else "dim cyan")
        _display_ref.log(Text(f"✈ {ev.headline}", style=style))


def _render_adsb_board(board: dict) -> str:
    """The monospaced table body for the pinned board."""
    rows = board.get("military") or []
    if not rows:
        return "```\nNothing military or unusual in range.\n```"
    lines = [f"{'CALLSIGN':10} {'TYPE':5} {'ALT':>7} {'GS':>4} {'DIST':>5} {'BRG':>4}  NOTE"]
    for r in rows[: config.ADSB_BOARD_MAX_ROWS]:
        alt = "grnd" if r["on_ground"] else (
            format(r["alt_ft"], ",") if r["alt_ft"] is not None else "?"
        )
        gs = f"{r['gs_kt']:.0f}" if r["gs_kt"] else "?"
        dist = f"{r['dist_nm']:.0f}" if r["dist_nm"] is not None else "?"
        brg = geo.compass_point(r["bearing"]) if r["bearing"] is not None else "?"
        note = []
        if r["zone_names"]:
            note.append("IN " + "/".join(r["zone_names"]))
        note.append(r["title"] or ("military" if r["military"] else "probable military"))
        name = (r["ident"] or r["reg"] or r["hex"].upper())[:10]
        lines.append(
            f"{name:10} {(r['type'] or '?')[:5]:5} {alt:>7} {gs:>4} "
            f"{dist:>5} {brg:>4}  {' · '.join(note)[:44]}"
        )
    extra = len(rows) - config.ADSB_BOARD_MAX_ROWS
    if extra > 0:
        lines.append(f"… and {extra} more")
    return "```\n" + "\n".join(lines) + "\n```"


def _adsb_board_embed(board: dict) -> dict:
    rows = board.get("military") or []
    zoned = [r for r in rows if r.get("in_zone")]
    summary = (
        f"{len(rows)} tracked · {len(zoned)} inside a watched zone · "
        f"{board.get('tracks', 0)} aircraft in range · source {board.get('source', '?')}"
    )
    return {
        "title": "\U0001f396️ Military & notable — Gold Coast",
        "description": f"{_render_adsb_board(board)}\n{summary}\n{_ADSB_ATTRIBUTION}",
        "color": 0xE67E22 if rows else 0x2ECC71,
        "footer": {"text": _now_ts()},
        "timestamp": _now_iso(),
    }


_CARD_COLOURS = {
    "zone": 0xE74C3C,
    "mil": 0xE67E22,
    "prob": 0x95A5A6,
    "lost": 0x596273,
}


def _card_position_line(row: dict) -> str:
    bits = []
    if row.get("on_ground"):
        bits.append("on the ground")
    elif row.get("alt_ft") is not None:
        bits.append(f"{row['alt_ft']:,} ft")
    if row.get("gs_kt"):
        bits.append(f"{row['gs_kt']:.0f} kt")
    if row.get("dist_nm") is not None and row.get("bearing") is not None:
        bits.append(
            f"{row['dist_nm']:.0f} nm {geo.compass_point(row['bearing'])} "
            f"of {config.ADSB_HOME_ICAO}"
        )
    if row.get("track_deg") is not None:
        bits.append(f"hdg {row['track_deg']:.0f}°")
    return " · ".join(bits)


def _member_label(row: dict) -> str:
    return row.get("ident") or row.get("reg") or row.get("hex", "").upper()


class _AdsbLiveCards:
    """One living Discord message per aircraft (or formation) of interest.

    The card is the whole story of one sortie in one place:

      * where it is in plain English ("2 nm off Surfers Paradise"), how high,
        how fast, which way, and whether it is inbound or outbound;
      * where it will be in three minutes on its present track;
      * a timeline of what it has done — zone entries and exits, inbound and
        departure calls, a change from inbound to outbound, being heard on
        the radio — instead of a separate message per event;
      * links to the live web map and globe.adsbexchange.com.

    It is edited in place as the aircraft moves (edits never notify), and
    when something genuinely new happens — a timeline entry marked as news —
    and the card has been buried under newer messages, it is re-posted at
    the bottom of the channel and the old copy deleted. So the channel always
    reads: finished sorties above (greyed, "no longer in range"), live ones at
    the bottom, and a new message (i.e. a phone notification) only when
    there is news.

    sync() runs on the poll thread from the board snapshot; note() can be
    called from the transcriber thread too, hence the lock.
    """

    TIMELINE_SHOWN = 6

    def __init__(self):
        self._cards: dict = {}
        self._lock = threading.RLock()
        # Events for aircraft that have no card yet (the card is opened on the
        # next board refresh); folded in when it is.
        self._pending: dict = {}
        # Per-aircraft cooldown for the separate #airspace-watch zone alert.
        self._airspace_alerted: dict = {}
        # Thread-safe hand-off from note() to sync(), and the set of aircraft
        # that currently have a card (replaced wholesale, so reads need no lock).
        self._inbox: collections.deque = collections.deque(maxlen=500)
        self._hex_index: frozenset = frozenset()

    # -- timeline ---------------------------------------------------------

    def _card_for(self, hex_: str):
        for card in self._cards.values():
            if not card["retired"] and hex_ in card["hexes"]:
                return card
        return None

    def has_card(self, hex_: str) -> bool:
        return hex_ in self._hex_index

    def timeline_for(self, hex_: str) -> list:
        """The card timeline for the web app, oldest first.

        Read without the lock — sync() holds it across Discord HTTP calls and
        a web request must not wait on that — so a concurrent change just
        means a retry; a slightly stale copy is fine for display.
        """
        for _ in range(3):
            try:
                cards = [c for c in list(self._cards.values()) if hex_ in c["hexes"]]
                live = [c for c in cards if not c["retired"]]
                card = (live or cards[-1:] or [None])[0]
                entries = list(card["timeline"]) if card else []
                entries += list(self._pending.get(hex_, ()))
                # Notes queued since the last board refresh, not yet folded in.
                entries += [e for h, e, _ in list(self._inbox) if h == hex_]
                break
            except RuntimeError:
                continue
        else:
            return []
        entries.sort(key=lambda e: e[0])
        return [{"at": at, "icon": icon, "text": text} for at, icon, text in entries]

    def note(self, hex_: str, icon: str, text: str, at: Optional[float] = None,
             news: bool = False) -> bool:
        """Queue a timeline line for the aircraft's card. True if a card holds it.

        Never blocks: sync() holds the lock across Discord HTTP calls, and this
        is called from the transcriber thread too. The line lands on the card
        at the next board refresh (≤ ADSB_BOARD_REFRESH_SEC).
        """
        self._inbox.append((hex_, (at or time.time(), icon, text), news))
        return hex_ in self._hex_index

    def _apply_note(self, hex_: str, entry: tuple, news: bool) -> None:
        card = self._card_for(hex_)
        if card is None:
            q = self._pending.setdefault(hex_, collections.deque(maxlen=8))
            if not q or q[-1][1:] != entry[1:]:
                q.append(entry)
            if len(self._pending) > 200:
                for k in list(self._pending)[:50]:
                    self._pending.pop(k, None)
            return
        if not card["timeline"] or card["timeline"][-1][1:] != entry[1:]:
            card["timeline"].append(entry)
            card["timeline"] = collections.deque(
                sorted(card["timeline"], key=lambda e: e[0]), maxlen=12)
        if news:
            card["news"] = True

    def airspace_alert_due(self, hex_: str, now: float) -> bool:
        """First zone entry of a sortie goes to #airspace-watch; the rest fold."""
        with self._lock:
            last = self._airspace_alerted.get(hex_)
            if last is not None and now - last < config.AIRSPACE_FOLD_COOLDOWN_SEC:
                return False
            self._airspace_alerted[hex_] = now
            return True

    # -- the board-driven loop ---------------------------------------------

    def sync(self, board: dict, channel_id: str) -> None:
        if not (config.DISCORD_ENABLED and config.ADSB_LIVE_CARDS_ENABLED and channel_id):
            return
        with self._lock:
            self._sync(board, channel_id)

    def _sync(self, board: dict, channel_id: str) -> None:
        now = time.time()
        while self._inbox:
            try:
                hex_, entry, news = self._inbox.popleft()
            except IndexError:
                break
            self._apply_note(hex_, entry, news)
        rows = board.get("military") or []
        radius = config.ADSB_FORMATION_RADIUS_NM if config.ADSB_FORMATION_ENABLED else 0.0
        groups = adsb_tracker.group_formations(
            rows,
            radius_nm=radius,
            alt_band_ft=config.ADSB_FORMATION_ALT_BAND_FT,
            min_size=config.ADSB_FORMATION_MIN,
        )
        busy = _discord_outbox is not None and _discord_outbox.depth > 40

        matched = set()
        # New cards and bumps are blocking POSTs (to capture the message id),
        # so cap them per pass — a mass launch then spreads over a few board
        # cycles instead of stalling the poll thread.
        budget = {"posts": 4}
        last_id = {"value": None}

        def channel_last() -> str:
            if last_id["value"] is None:
                last_id["value"] = _channel_last_message_id(channel_id)
            return last_id["value"]

        for g in groups:
            key = self._match(g, matched)
            matched.add(key)
            card = self._cards.get(key)
            if card is None:
                active = sum(1 for c in self._cards.values() if not c["retired"])
                if active >= config.ADSB_LIVE_CARDS_MAX or budget["posts"] <= 0:
                    continue
                card = self._new_card(g, channel_id, now)
                body, embed = self._embed(card, g, now, lost=False)
                message_id = _post_discord(channel_id, embed=embed)
                if not message_id:
                    continue
                budget["posts"] -= 1
                card.update(message_id=message_id, body=body, bumped_at=now)
                self._cards[key] = card
                last_id["value"] = message_id
                continue

            relit = card["lost"]
            card.update(hexes=set(g["hexes"]), group=g, seen=now, lost=False)
            if relit:
                card["timeline"].append((now, "\U0001f4e1", "back in range"))
                card["news"] = True
            self._absorb_pending(card)
            self._track_status(card, g, now)
            body, embed = self._embed(card, g, now, lost=False)

            if (card["news"] and not busy and budget["posts"] > 0
                    and now - card["bumped_at"] >= config.ADSB_CARD_BUMP_MIN_SEC):
                card["news"] = False
                last = channel_last()
                if config.ADSB_CARD_BUMP and last and last != card["message_id"]:
                    new_id = _post_discord(channel_id, embed=embed)
                    if new_id:
                        budget["posts"] -= 1
                        _enqueue_discord(channel_id, message_id=card["message_id"], delete=True)
                        card.update(message_id=new_id, body=body, bumped_at=now, updated=now)
                        last_id["value"] = new_id
                        continue
            if body != card["body"] and not busy:
                card.update(body=body, updated=now)
                _enqueue_discord(channel_id, embed=embed, message_id=card["message_id"])
        self._retire_absent(matched, now)
        self._hex_index = frozenset(
            h for c in self._cards.values() if not c["retired"] for h in c["hexes"]
        )

    def _new_card(self, group: dict, channel_id: str, now: float) -> dict:
        card = {
            "message_id": "", "channel": channel_id, "body": "",
            "hexes": set(group["hexes"]), "group": group, "created": now,
            "updated": now, "seen": now, "lost": False, "lost_at": 0.0,
            "retired": False, "timeline": collections.deque(maxlen=12),
            "news": False, "bumped_at": now,
            "status": "", "status_pending": "", "status_count": 0,
        }
        card["timeline"].append((now, "\U0001f4e1", "first tracked · " + (
            _ctx(group["members"][0]).get("where") or "position unknown")))
        self._absorb_pending(card)
        return card

    def _absorb_pending(self, card: dict) -> None:
        moved = []
        for hex_ in card["hexes"]:
            moved += list(self._pending.pop(hex_, ()))
        if moved:
            merged = sorted(list(card["timeline"]) + moved, key=lambda e: e[0])
            card["timeline"].clear()
            card["timeline"].extend(merged)

    def _track_status(self, card: dict, group: dict, now: float) -> None:
        """Timeline the moment a sortie turns inbound / outbound / lands.

        Needs the same answer on two board refreshes in a row, so a jet
        orbiting at constant range doesn't flip-flop on the card.
        """
        if group["formation"] and group["size"] >= 2:
            return
        ctx = _ctx(group["members"][0])
        st = ctx.get("status") or ""
        if not st or st == card["status"]:
            card["status_pending"], card["status_count"] = "", 0
            return
        if st == card["status_pending"]:
            card["status_count"] += 1
        else:
            card["status_pending"], card["status_count"] = st, 1
        if card["status_count"] < 2:
            return
        first = not card["status"]
        card["status"] = st
        card["status_pending"], card["status_count"] = "", 0
        if first and st == "crossing":
            return
        label = geo_context.STATUS_LABEL.get(st, st).lower()
        where = ctx.get("where") or ""
        card["timeline"].append((now, "\U0001f9ed", f"now {label}" + (f" · {where}" if where else "")))
        if st in ("inbound", "outbound", "ground"):
            card["news"] = True

    def _match(self, group: dict, taken: set) -> str:
        """Reuse the card sharing the most aircraft with this group.

        Keying on membership keeps a card stable as aircraft join or leave a
        formation; only a group that shares nothing with any live card opens a
        new one.
        """
        hexes = set(group["hexes"])
        best_key, best = None, 0
        for key, card in self._cards.items():
            if key in taken or card["retired"]:
                continue
            overlap = len(hexes & card["hexes"])
            if overlap > best:
                best, best_key = overlap, key
        if best_key is not None:
            return best_key
        base = group["key"] or (min(hexes) if hexes else "card")
        key, n = base, 1
        # A retired card keeps its key (and its message) — a later sortie by
        # the same aircraft gets a fresh card rather than resurrecting it.
        while key in self._cards:
            n += 1
            key = f"{base}#{n}"
        return key

    def _retire_absent(self, matched: set, now: float) -> None:
        for key, card in list(self._cards.items()):
            if key in matched or card["retired"]:
                continue
            if not card["lost"]:
                card["timeline"].append((now, "\U0001f507", "out of range"))
                body, embed = self._embed(card, card["group"], now, lost=True)
                if body != card["body"]:
                    card["body"] = body
                    _enqueue_discord(card["channel"], embed=embed, message_id=card["message_id"])
                card.update(lost=True, lost_at=now)
            elif now - card["lost_at"] >= config.ADSB_CARD_RETIRE_SEC:
                card["retired"] = True
        # Keep memory bounded over a long run.
        retired = [k for k, c in self._cards.items() if c["retired"]]
        for k in retired[:-50]:
            self._cards.pop(k, None)

    # -- rendering ----------------------------------------------------------

    def _embed(self, card: dict, group: dict, now: float, lost: bool) -> tuple:
        formation = group["formation"] and group["size"] >= 2
        icon = "\U0001f507" if lost else ("\U0001f3af" if group["in_zone"] else "\U0001f4e1")
        label, typ, members = group["label"], group["family"] or "?", group["members"]
        lead = members[0]
        ctx = _ctx(lead)

        if formation:
            head = f"{icon} {label} formation · {group['size']}× {typ}"
        else:
            subtype = lead.get("desc") or lead.get("type") or ""
            head = f"{icon} {label}" + (f" — {subtype}" if subtype else "")
        if lost:
            head += " · last seen"

        lines = []
        if group["title"]:
            lines.append(f"**{group['title']}**")
        if formation:
            summary = [f"{group['size']} aircraft"]
            if group["alt_min"] is not None and group["alt_max"] is not None:
                summary.append(
                    f"{group['alt_min']:,} ft" if group["alt_min"] == group["alt_max"]
                    else f"{group['alt_min']:,}–{group['alt_max']:,} ft"
                )
            if ctx.get("where"):
                summary.append(ctx["where"])
            lines.append(("\U0001f4cd " if not lost else "") + " · ".join(summary))
            for m in members[:8]:
                mctx = _ctx(m)
                bits = [b for b in (mctx.get("alt"), mctx.get("where_short")) if b]
                lines.append(f"• **{_member_label(m)}** — {' · '.join(bits) or _card_position_line(m) or '?'}")
            if group["size"] > 8:
                lines.append(f"…and {group['size'] - 8} more")
        else:
            where = ctx.get("where") or _card_position_line(lead)
            alt = ctx.get("alt") or ""
            pos = " · ".join(b for b in (f"**{where}**" if where else "", alt) if b)
            if pos:
                lines.append(("\U0001f4cd " if not lost else "Last position: ") + pos)
            if ctx.get("motion") and not lost:
                lines.append(f"↗️ {ctx['motion']}")
            if ctx.get("status_text") and not lost:
                lines.append(f"\U0001f9ed {ctx['status_text']}")
            if ctx.get("next") and not lost:
                lines.append(f"⏩ {ctx['next']}")
        if group.get("zone_names") and not lost:
            lines.append("\U0001f6e1️ In " + ", ".join(group["zone_names"]))
        heard = next((m.get("heard") for m in members if m.get("heard")), None)
        if heard and not lost:
            lines.append(f"\U0001f4fb {_heard_text(heard)}")
        if lost:
            when = datetime.fromtimestamp(card.get("seen") or now, _AEST).strftime("%H:%M")
            lines.append(f"_No longer in range — last tracked ~{when}._")

        timeline = list(card["timeline"])[-self.TIMELINE_SHOWN:]
        if timeline:
            lines.append("")
            lines.append("**Timeline**")
            for at, ticon, text in timeline:
                hhmm = datetime.fromtimestamp(at, _AEST).strftime("%H:%M")
                lines.append(f"`{hhmm}` {ticon} {text}"[:180])

        links = []
        web = _web_link(lead.get("hex", ""))
        if web:
            links.append(f"[Live map]({web})")
        if lead.get("url"):
            links.append(f"[globe.adsbexchange.com]({lead['url']})")
        if links:
            lines.append("")
            lines.append(" · ".join(links))

        colour = (
            _CARD_COLOURS["lost"] if lost
            else _CARD_COLOURS["zone"] if group["in_zone"]
            else _CARD_COLOURS["mil"] if group["military"]
            else _CARD_COLOURS["prob"]
        )
        age = max(0, int(now - (lead.get("last_seen") or now)))
        footer = f"updated {_now_ts()}"
        if not lost:
            footer += f" · last contact {age}s ago"
        embed = {
            "title": head[:256],
            "description": "\n".join(lines)[:4096],
            "color": colour,
            "footer": {"text": f"{footer} · data adsb.fi"},
            "timestamp": _now_iso(),
        }
        fields = []
        if formation:
            fields.append({"name": "Aircraft", "value": str(group["size"]), "inline": True})
            fields.append({"name": "Type", "value": typ, "inline": True})
        else:
            if lead.get("reg"):
                fields.append({"name": "Registration", "value": lead["reg"], "inline": True})
            if lead.get("type"):
                fields.append({"name": "Type", "value": lead["type"], "inline": True})
            if lead.get("squawk"):
                fields.append({"name": "Squawk", "value": lead["squawk"], "inline": True})
        reasons = lead.get("reasons")
        if reasons:
            fields.append({"name": "Matched on", "value": reasons[:1024], "inline": False})
        if fields:
            embed["fields"] = fields[:6]

        # Change-detection key: what a reader would see, minus the footer clock
        # (so an unmoved aircraft is not re-edited every single poll).
        return head + "|" + "\n".join(lines), embed


def _ctx(row: dict) -> dict:
    """The plain-English position block for a board row (see geo_context)."""
    ctx = row.get("ctx")
    if ctx:
        return ctx
    try:
        return geo_context.summarise(row)
    except Exception:
        return {}


def _web_link(hex_: str = "", relative: bool = False) -> str:
    """Deep link into the web app for one aircraft, when its URL is known.

    relative=True gives a link the app's service worker resolves against its
    own scope (for push notifications), so it works without WEB_PUBLIC_URL.
    """
    base = (config.WEB_PUBLIC_URL or "").rstrip("/")
    if not base:
        if relative:
            return f"./#hex={hex_}" if hex_ else "./"
        return ""
    return f"{base}/#hex={hex_}" if hex_ else f"{base}/"


_adsb_live_cards: Optional["_AdsbLiveCards"] = None
_adsb_board_last: dict = {}


def _broadcast_adsb_board(board: dict) -> None:
    """Edit the pinned board in place, but only when something actually changed.

    Two guards keep this cheap. First, an unchanged render is not re-sent at
    all, so a quiet night costs zero Discord traffic. Second, board refreshes
    go in at normal priority and are skipped outright when the outbox is
    backing up — there will be another refresh in 30 seconds, whereas a dropped
    event is gone for good.
    """
    if not config.DISCORD_ENABLED:
        return
    channel_id = config.DISCORD_CHANNEL_MILITARY or config.DISCORD_CHANNEL_FLIGHTS
    if not channel_id:
        return

    # Live cards manage their own change detection and backpressure, so refresh
    # them before the board's own guards below can early-return.
    if _adsb_live_cards is not None:
        try:
            _adsb_live_cards.sync(board, channel_id)
        except Exception as exc:
            if _display_ref is not None:
                _display_ref.log(Text(f"⚠ ADS-B live cards failed: {exc}", style="dim yellow"))

    if _discord_outbox is not None and _discord_outbox.depth > 50:
        return

    body = _render_adsb_board(board)
    if _adsb_board_last.get(channel_id) == body:
        return
    _adsb_board_last[channel_id] = body

    embed = _adsb_board_embed(board)
    message_id = _adsb_board_message.get(channel_id)
    if message_id:
        _enqueue_discord(channel_id, embed=embed, message_id=message_id)
    else:
        _enqueue_discord(channel_id, embed=embed)


def _card_timeline(hex_: str) -> list:
    """Card timeline entries for the web app's aircraft detail view."""
    if _adsb_live_cards is None:
        return []
    try:
        return _adsb_live_cards.timeline_for(hex_)
    except Exception:
        return []


def _push_listener(notifier):
    """activity.FEED listener: forward notable items to phone push.

    Each device filters by category inside the notifier. Informational items
    (level 0) stay in the web app's Alerts tab and never buzz a phone.
    """
    def listener(item: dict) -> None:
        if item.get("level", 0) < activity.LEVEL_NOTABLE:
            return
        notifier.notify(
            item["category"], item["title"], item.get("body", ""),
            url=item.get("url") or _web_link(item.get("hex", ""), relative=True),
            tag=(f"{item['category']}-{item['hex']}" if item.get("hex") else ""),
            urgent=(item.get("level", 0) >= activity.LEVEL_URGENT
                    or item["category"] in _ALARM_CATEGORIES),
        )
    return listener


# Categories that ring as an alarm on the phone (Pushover / ntfy), and are sent
# to the web app as urgent so the notification stays on screen.
_ALARM_CATEGORIES = {c.strip().lower() for c in config.PHONE_ALARM_CATEGORIES.split(",") if c.strip()}


def _announce_map_urls() -> None:
    """Post the live map's reachable addresses to #commands on startup.

    The Tailscale address is the useful one and is only knowable at runtime —
    it depends on which machine this is and whether Tailscale is up — so it
    goes out with every start rather than being written down anywhere.
    """
    addresses, note = adsb_web.bind_addresses()
    urls = [u for addr in addresses for u in adsb_web.access_urls(addr)]
    if not urls:
        return
    lines = [f"[{u.split()[0]}]({u.split()[0]})" + (f" — {' '.join(u.split()[1:])}"
             if len(u.split()) > 1 else "") for u in urls]
    body = "\n".join(lines)
    if note:
        body += f"\n\n*{note}*"
    if not config.ADSB_WEB_TOKEN and any(not a.startswith("127.") for a in addresses):
        body += "\n\n⚠️ No `ADSB_WEB_TOKEN` set — anyone who can reach the port can view it."
    _enqueue_discord(
        DISCORD_COMMANDS_CHANNEL_ID,
        embed={
            "title": "\U0001f5fa️ Live aircraft map is up",
            "description": body,
            "color": 0x3498DB,
            "footer": {"text": _now_ts()},
        },
    )
    if _display_ref is not None:
        for u in urls:
            _display_ref.log(Text(f"🗺  map  →  {u}", style="bold cyan"))


def _init_adsb_board_messages(state: SharedState) -> None:
    """Create or adopt the pinned ADS-B board. Main thread, startup only."""
    if not (config.DISCORD_ENABLED and config.ADSB_ENABLED):
        return
    channel_id = config.DISCORD_CHANNEL_MILITARY or config.DISCORD_CHANNEL_FLIGHTS
    if not channel_id:
        return
    embed = {
        "title": "\U0001f396️ Military & notable — Gold Coast",
        "description": f"Starting up…\n{_ADSB_ATTRIBUTION}",
        "color": 0x95A5A6,
        "footer": {"text": _now_ts()},
    }
    existing = _find_existing_status_message(channel_id, _ADSB_BOARD_MARKERS)
    if existing and _edit_discord(channel_id, existing, embed=embed):
        _adsb_board_message[channel_id] = existing
        return
    message_id = _post_discord(channel_id, embed=embed)
    if message_id:
        _adsb_board_message[channel_id] = message_id
        _pin_discord(channel_id, message_id)


# ---------------------------------------------------------------------------
# #airspace-watch: radio callsign flags, the zone board and the daily digest
#
# Zone events arrive through _send_adsb_event like every other TrackEvent.
# What lives here is the radio side (radio_intel), which joins a callsign heard
# on frequency to the aircraft it belongs to, plus the two pinned/periodic
# views of the same picture.
# ---------------------------------------------------------------------------

_radio_cooldown = radio_intel.FlagCooldown(config.RADIO_FLAG_COOLDOWN_SEC)
_radio_store_ref: Optional[adsb_store.AdsbStore] = None

_KIND_ICON = {
    radio_intel.KIND_MILITARY: "\U0001f396️",
    radio_intel.KIND_SPECIAL: "\U0001f691",
    radio_intel.KIND_AIRLINE: "✈️",
    radio_intel.KIND_REGISTRATION: "\U0001f6e9️",
}
_KIND_LABEL = {
    radio_intel.KIND_MILITARY: "Military callsign",
    radio_intel.KIND_SPECIAL: "Emergency services",
    radio_intel.KIND_AIRLINE: "Airline",
    radio_intel.KIND_REGISTRATION: "Registration",
}
_ROLE_SHORT = {
    "emergency": "EMRG", "watch": "WATCH", "military": "MIL", "probable": "PROB",
    "special": "SPEC", "notable": "NOTE", "anon_fast": "ANON",
}


def _radio_store() -> adsb_store.AdsbStore:
    """The poller's store when tracking is on; a standalone one otherwise."""
    global _radio_store_ref
    if _adsb_poller is not None and _adsb_poller.store is not None:
        return _adsb_poller.store
    if _radio_store_ref is None:
        _radio_store_ref = adsb_store.AdsbStore()
    return _radio_store_ref


def _zone_names() -> dict:
    if _adsb_poller is not None:
        return _adsb_poller.zone_names()
    return {z.id: z.name for z in airspace.ZoneSet().all()}


def _process_radio_intel(
    text: str,
    icao: str,
    station_name: str,
    ts: str,
    ts_iso: str,
    tier: int,
    military: list,
    recording: Optional[Path],
    state: SharedState,
) -> list:
    """Extract callsigns, attach them to tracks, log them, flag what matters."""
    if not config.RADIO_INTEL_ENABLED:
        return []
    poller = _adsb_poller
    try:
        mentions = radio_intel.analyse(text, icao, poller, military)
    except Exception as exc:
        if _display_ref is not None:
            _display_ref.log(Text(f"⚠ Radio callsign analysis failed: {exc}", style="dim yellow"))
        return []
    store = _radio_store()
    now = time.time()
    store.log_transmission(now, icao, tier)
    rec_name = recording.name if recording and config.KEEP_RECORDINGS else ""
    flagged = []
    for m in mentions:
        if m.track is not None and poller is not None:
            poller.note_heard(m.track.hex, {
                "at": now, "icao": icao, "station": station_name, "text": text[:300],
                "callsign": m.callsign.canonical, "recording": rec_name,
            })
            if _adsb_live_cards is not None and (
                m.track.classification.interesting or m.roles
            ):
                quote = text if len(text) <= 90 else text[:88] + "…"
                _adsb_live_cards.note(
                    m.track.hex, "\U0001f4fb", f"heard on {_stn(icao)}: “{quote}”", at=now, news=True,
                )
        flag = radio_intel.should_flag(m, tier) and (
            tier >= TIER_EMERGENCY
            or _radio_cooldown.ready((m.callsign.canonical, icao), now)
        )
        if flag:
            flagged.append(m)
        store.log_mention({
            "at": now, "icao": icao, "callsign": m.callsign.canonical,
            "kind": m.callsign.kind,
            "hex": m.track.hex if m.track is not None else "",
            "ident": m.track.label() if m.track is not None else "",
            "flagged": flag, "text": text, "recording": rec_name,
        })
    if flagged and not state.paused:
        _send_radio_flag(
            flagged, text, icao, station_name, ts, ts_iso, tier,
            str(recording) if recording else "",
        )
    return mentions


def _mention_field(m, zone_names: dict) -> dict:
    cs = m.callsign
    head = _KIND_LABEL[cs.kind]
    if cs.detail:
        head += f" — {cs.detail}"
    if cs.kind == radio_intel.KIND_MILITARY and not cs.strong:
        head += " (possible)"
    lines = [head]
    t = m.track
    if t is not None:
        ident = f"**{t.label()}** · {t.typ or '?'}"
        if t.reg and t.reg != t.label():
            ident += f" · {t.reg}"
        lines.append(f"Tracked: {ident}")
        pos = t.position_text()
        if pos:
            lines.append(pos)
        if m.zones:
            lines.append("\U0001f6e1️ In " + ", ".join(zone_names.get(z, z) for z in m.zones))
        if m.roles:
            lines.append(adsb_tracker.roles_label(m.roles))
        lines.append(f"[Track on globe]({t.globe_url()})")
    else:
        lines.append("_No matching ADS-B track in range_")
    return {
        "name": f"{_KIND_ICON[cs.kind]} {cs.canonical}"[:256],
        "value": "\n".join(lines)[:1024],
        "inline": False,
    }


def _send_radio_flag(
    flagged: list,
    text: str,
    icao: str,
    station_name: str,
    ts: str,
    ts_iso: str,
    tier: int,
    recording_path: str,
) -> None:
    channel_id = config.DISCORD_CHANNEL_AIRSPACE
    if _display_ref is not None:
        _display_ref.log(Text(
            f"\U0001f6e1 Flagged {', '.join(m.callsign.canonical for m in flagged)} on {_stn(icao)}",
            style="bold magenta",
        ))
    if not (config.DISCORD_ENABLED and channel_id):
        return
    # #airspace-watch falling back to #alerts already carries an alert-tier
    # transcript; only repeat it there when correlation adds something.
    if (
        channel_id == DISCORD_ALERTS_CHANNEL_ID
        and tier > TIER_NONE
        and not any(m.track is not None for m in flagged)
    ):
        return

    roles = set().union(*(m.roles for m in flagged))
    kinds = {m.callsign.kind for m in flagged}
    if tier >= TIER_EMERGENCY or "emergency" in roles:
        colour = _TIER_COLOR[TIER_EMERGENCY]
    elif radio_intel.KIND_MILITARY in kinds or "military" in roles:
        colour = 0xE67E22
    elif radio_intel.KIND_SPECIAL in kinds or "special" in roles:
        colour = 0x3498DB
    else:
        colour = 0x9B59B6
    names = _zone_names()
    rec_name = Path(recording_path).name if recording_path and config.KEEP_RECORDINGS else ""
    embed = {
        "title": (
            f"\U0001f4fb {', '.join(m.callsign.canonical for m in flagged)} — "
            + _stn(icao, station_name)
        )[:256],
        "description": f"> {text}",
        "color": colour,
        "fields": [_mention_field(m, names) for m in flagged[:6]],
        "footer": {"text": f"{ts} · {rec_name}" if rec_name else ts},
        "timestamp": ts_iso,
    }
    # Read the audio now: the recording is deleted once _log returns, long
    # before the outbox gets round to posting.
    attach = None
    if config.RADIO_ATTACH_AUDIO and recording_path:
        try:
            path = Path(recording_path)
            if path.stat().st_size <= config.RADIO_ATTACH_MAX_BYTES:
                attach = (path.name, path.read_bytes(), "audio/wav")
        except OSError:
            attach = None
    _enqueue_discord(channel_id, embed=embed, priority=tier > TIER_NONE, file=attach)


_mil_radio_cooldown = radio_intel.FlagCooldown(config.MILITARY_RADIO_COOLDOWN_SEC)


def _send_military_radio(
    text: str,
    icao: str,
    station_name: str,
    ts_iso: str,
    rec_name: str,
    military: list,
    mentions: list,
    now: Optional[float] = None,
) -> list:
    """Post strong military callsign hits from the radio to #mil-tracker.

    #mil-tracker is otherwise ADS-B only, and plenty of ADF traffic (a Growler
    working Brisbane Centre, say) never shows up there with a usable ident. With
    this the channel can be the one left unmuted. Returns the matches posted.
    """
    channel_id = config.DISCORD_CHANNEL_MILITARY
    if not (config.MILITARY_RADIO_TO_MIL_CHANNEL and config.DISCORD_ENABLED and channel_id):
        return []
    now = time.time() if now is None else now
    fresh = [
        m for m in military
        if m.strong and _mil_radio_cooldown.ready((m.label.upper(),), now)
    ]
    if not fresh:
        return []

    names = _zone_names() if any(mt.track is not None for mt in mentions or []) else {}
    fields = []
    for m in fresh[:6]:
        lines = [" — ".join(b for b in (m.aircraft, m.squadron) if b) or "Unlisted type"]
        if m.kind != "exact":
            lines.append(f"Heard “{m.matched_text}” ({m.kind} {m.confidence:.2f})")
        squashed = m.callsign.replace(" ", "")
        mention = next((
            mt for mt in mentions or []
            if mt.callsign.kind == radio_intel.KIND_MILITARY
            and mt.callsign.canonical.startswith(squashed)
            and mt.track is not None
        ), None)
        if mention is not None:
            lines.append(_mention_field(mention, names)["value"].split("\n", 1)[-1])
        fields.append({"name": f"\U0001f396️ {m.label}"[:256], "value": "\n".join(lines)[:1024], "inline": False})

    embed = {
        "title": f"\U0001f4fb {', '.join(m.label for m in fresh)} heard on {_stn(icao, station_name)}"[:256],
        "description": f"> {text}"[:4000],
        "color": 0xE67E22,
        "fields": fields,
        "footer": {"text": f"Radio · {rec_name}" if rec_name else "Radio"},
        "timestamp": ts_iso,
    }
    _enqueue_discord(channel_id, embed=embed, priority=True)
    return fresh


def _publish_radio_activity(text: str, icao: str, station_name: str, tier: int,
                            military: list) -> None:
    """Radio calls worth a glance on the phone: emergencies, strong military
    callsigns, and (opt-in per device) interest-tier keyword hits."""
    quote = text if len(text) <= 300 else text[:298] + "…"
    strong = [m for m in military or [] if m.strong]
    if tier >= TIER_EMERGENCY:
        matched = ", ".join(_matched_keywords(text, KEYWORDS_EMERGENCY)) or "Emergency"
        activity.publish("emergency", f"\U0001f6a8 {matched.upper()} on {_stn(icao, station_name)}",
                         quote, level=activity.LEVEL_URGENT, url=_web_link(),
                         key=f"{icao}:{text[:60]}", dedupe_sec=60)
    elif strong:
        labels = ", ".join(dict.fromkeys(m.label for m in strong))
        detail = " · ".join(b for b in (strong[0].aircraft, strong[0].squadron) if b)
        activity.publish("military", f"\U0001f4fb {labels} heard on {_stn(icao)}",
                         (f"{detail}\n" if detail else "") + quote,
                         level=activity.LEVEL_NOTABLE, url=_web_link(),
                         key=labels.upper(), dedupe_sec=config.MILITARY_RADIO_COOLDOWN_SEC)
    elif tier >= TIER_INTEREST:
        labels = ", ".join(_matched_keywords(text, KEYWORDS_INTEREST)) or "Interest"
        activity.publish("radio", f"\U0001f534 {labels} on {_stn(icao, station_name)}", quote,
                         level=activity.LEVEL_NOTABLE, url=_web_link(),
                         key=f"{icao}:{text[:60]}", dedupe_sec=120)


# --- pinned zone board ------------------------------------------------------

_airspace_board_message: dict = {}
_airspace_board_last: dict = {}
_AIRSPACE_BOARD_MARKERS = ("Airspace watch",)


def _render_airspace_board(board: dict) -> str:
    out = []
    for z in board.get("zones") or []:
        occ, inc = z["occupants"], z["incoming"]
        out.append(f"**{z['name']}** · {z['alt']} · {z['count']} aircraft")
        if not occ and not inc:
            out.append("_clear_")
            continue
        rows = []
        for r in occ[:6]:
            alt = "grnd" if r["on_ground"] else (
                format(r["alt_ft"], ",") if r["alt_ft"] is not None else "?"
            )
            name = (r["ident"] or r["reg"] or r["hex"].upper())[:9]
            tags = " ".join(_ROLE_SHORT.get(x, x) for x in r["roles"])
            heard = " \U0001f4fb" if r.get("heard") else ""
            rows.append(f"{name:9} {(r['type'] or '?')[:5]:5} {alt:>7}  {tags}{heard}")
        if len(occ) > 6:
            rows.append(f"… and {len(occ) - 6} more")
        if rows:
            out.append("```\n" + "\n".join(rows) + "\n```")
        for i in inc[:3]:
            eta = max(1, round((i["eta_sec"] or 0) / 60))
            out.append(f"↘ inbound **{i['label']}** ~{eta} min")
    return "\n".join(out) or "_No zones enabled._"


def _airspace_board_embed(body: str, starting: bool = False) -> dict:
    return {
        "title": "\U0001f6e1️ Airspace watch — Gold Coast",
        "description": (
            f"{'Starting up…' if starting else body}"[:3800]
            + f"\n\n{_ADSB_ATTRIBUTION}"
        ),
        "color": 0x95A5A6 if starting else 0x3498DB,
        "footer": {"text": f"updated {_now_ts()} · shapes approximate, not for navigation"},
        "timestamp": _now_iso(),
    }


def _init_airspace_board() -> None:
    """Create or adopt the pinned zone board. Main thread, startup only."""
    channel_id = config.DISCORD_CHANNEL_AIRSPACE
    if not (config.DISCORD_ENABLED and config.ADSB_ENABLED and channel_id):
        return
    embed = _airspace_board_embed("", starting=True)
    existing = _find_existing_status_message(channel_id, _AIRSPACE_BOARD_MARKERS)
    if existing and _edit_discord(channel_id, existing, embed=embed):
        _airspace_board_message[channel_id] = existing
        return
    message_id = _post_discord(channel_id, embed=embed)
    if message_id:
        _airspace_board_message[channel_id] = message_id
        _pin_discord(channel_id, message_id)


def _broadcast_airspace_board(board: dict) -> None:
    channel_id = config.DISCORD_CHANNEL_AIRSPACE
    if not (config.DISCORD_ENABLED and channel_id):
        return
    if _discord_outbox is not None and _discord_outbox.depth > 50:
        return
    body = _render_airspace_board(board)
    if _airspace_board_last.get(channel_id) == body:
        return
    _airspace_board_last[channel_id] = body
    embed = _airspace_board_embed(body)
    message_id = _airspace_board_message.get(channel_id)
    if message_id:
        _enqueue_discord(channel_id, embed=embed, message_id=message_id)
    else:
        _enqueue_discord(channel_id, embed=embed)


def _on_adsb_board(board: dict) -> None:
    _broadcast_adsb_board(board)
    try:
        _broadcast_airspace_board(board)
    except Exception as exc:
        if _display_ref is not None:
            _display_ref.log(Text(f"⚠ Airspace board failed: {exc}", style="dim yellow"))


# --- daily digest -----------------------------------------------------------

def _digest_embed(since: float, until: float) -> dict:
    d = _radio_store().digest(since, until)
    names = _zone_names()
    local = datetime.fromtimestamp(until, ZoneInfo(config.TIMEZONE))
    fields = []

    mil = d["military"]
    labels = [f"{m['ident'] or m['reg'] or m['hex'].upper()} ({m['typ'] or '?'})" for m in mil]
    value = f"**{len(mil)}** seen"
    if labels:
        value += "\n" + ", ".join(labels[:15]) + (f" … +{len(labels) - 15}" if len(labels) > 15 else "")
    fields.append({"name": "\U0001f396️ Military aircraft", "value": value[:1024], "inline": False})

    zones = sorted(d["zones"].items(), key=lambda kv: -kv[1])
    fields.append({
        "name": "\U0001f6e1️ Flagged zone entries",
        "value": "\n".join(f"{names.get(z, z or '?')}: **{n}**" for z, n in zones) or "None",
        "inline": True,
    })
    fields.append({
        "name": "\U0001f4fb Most-heard callsigns",
        "value": "\n".join(f"`{cs}` ×{n}" for cs, _kind, n in d["callsigns"]) or "None",
        "inline": True,
    })
    stations = sorted(d["stations"].items(), key=lambda kv: -kv[1]["total"])
    fields.append({
        "name": "\U0001f399️ Radio traffic",
        "value": "\n".join(
            f"{icao}: **{s['total']}** tx · busiest {s['busiest_hour']:02d}:00"
            for icao, s in stations if s["busiest_hour"] is not None
        ) or "No transmissions logged",
        "inline": False,
    })
    ev = d["events"]
    fields.append({
        "name": "\U0001f6a8 Alerts",
        "value": (
            f"Emergency squawks: **{ev.get('emergency', 0)}** · "
            f"radio emergency calls: **{d['radio_emergencies']}**\n"
            f"Radio callsign flags: **{d['flagged_mentions']}** · "
            f"predicted entries: **{ev.get('zone_predict', 0)}**\n"
            f"Transponders on: {ev.get('appeared', 0)} · off/lost: {ev.get('disappeared', 0)} · "
            f"{config.ADSB_HOME_ICAO} departures {ev.get('departure', 0)} / "
            f"landings {ev.get('landed', 0)}"
        ),
        "inline": False,
    })
    return {
        "title": f"\U0001f5de️ Daily airspace digest — {local.strftime('%a %d %b')}",
        "description": f"The 24 hours to {local.strftime('%H:%M')}.",
        "color": 0x1ABC9C,
        "fields": fields,
        "footer": {"text": "ADS-B data adsb.fi · radio via LiveATC"},
        "timestamp": _now_iso(),
    }


def _post_digest(channel_id: str = "") -> bool:
    channel_id = channel_id or config.DISCORD_CHANNEL_AIRSPACE
    if not (config.DISCORD_ENABLED and channel_id):
        return False
    now = time.time()
    _enqueue_discord(channel_id, embed=_digest_embed(now - 86400, now))
    return True


def _digest_due(now_local: datetime, spec: str, last_sent: str) -> bool:
    """Has today's DIGEST_TIME passed without a digest going out?"""
    try:
        hh, mm = (int(x) for x in spec.split(":"))
    except ValueError:
        return False
    if (now_local.hour, now_local.minute) < (hh, mm):
        return False
    return last_sent != now_local.strftime("%Y-%m-%d")


def _digest_loop(state: SharedState) -> None:
    tz = ZoneInfo(config.TIMEZONE)
    while not state.stop_event.wait(30):
        try:
            store = _radio_store()
            now_local = datetime.now(tz)
            if not _digest_due(now_local, config.DIGEST_TIME, store.get_meta("digest_last")):
                continue
            # Marked first, so a Discord failure cannot turn into a retry loop.
            store.set_meta("digest_last", now_local.strftime("%Y-%m-%d"))
            _post_digest()
            store.prune(config.RECORDING_RETENTION_DAYS)
        except Exception as exc:
            if _display_ref is not None:
                _display_ref.log(Text(f"⚠ Daily digest failed: {exc}", style="dim yellow"))


# --- restricted-area watch (NAIPS) -----------------------------------------
#
# Every watched area (R609 + R638A/B/C by default) is fetched in one NAIPS
# request through a shared StatusCache. Areas that share a Discord channel
# share one pinned board, and transitions seen in the same check go out as one
# @here message, so R638A/B/C activating together is one ping, not three.

_RA_BOARD_MARKER = "Restricted area status"
_ra_watches: dict = {}            # area -> restricted_area.RestrictedAreaWatch
_ra_cache: Optional["restricted_area.StatusCache"] = None
_ra_board_message: dict = {}      # channel id -> pinned message id
_ra_board_last: dict = {}         # channel id -> last rendered description
_ra_next_check: dict = {}         # area -> datetime of its next scheduled check
_ra_area_error: dict = {}         # area -> last error text ("" when healthy)
_ra_board_lock = threading.Lock()
_ra_pending: list = []            # (area, kind, status, now, info) awaiting flush
_ra_pending_lock = threading.Lock()
_ra_flush_timer: Optional[threading.Timer] = None
_ra_failing: set = set()          # areas whose watch currently reports an outage
_ra_failing_lock = threading.Lock()
_RA_COALESCE_SEC = 4.0
_ra_schedule: Optional["restricted_area.NotamSchedule"] = None


def _ra_label(area: str) -> str:
    name = config.RA_LABELS.get(area, "")
    return f"{area} {name}".strip()


def _ra_short(area: str) -> str:
    """'R638A (RA2)' — the area with its conditional status, when known."""
    cond = config.RA_CONDITIONAL.get(area)
    return f"{area} ({cond})" if cond else area


def _ra_compact(areas) -> str:
    """['R609','R638A','R638B','R638C'] -> 'R609, R638A/B/C'."""
    out: list = []
    for area in areas:
        m = re.match(r"(R\d+)([A-Z])$", area)
        prev = re.match(r"(R\d+)[A-Z](/[A-Z])*$", out[-1]) if out else None
        if m and prev and prev.group(1) == m.group(1):
            out[-1] += "/" + m.group(2)
        else:
            out.append(area)
    return ", ".join(out)


def _ra_group_name(areas) -> str:
    labels = {config.RA_LABELS.get(a, "") for a in areas}
    if labels and all("Evans Head" in l for l in labels):
        return f"Evans Head ({_ra_compact(areas)})"
    return _ra_compact(areas)


def _ra_channel_areas() -> dict:
    """{channel id: [areas]} in RA_WATCH order."""
    out: dict = {}
    for area in config.RA_WATCH:
        channel_id = config.RA_DISCORD_CHANNELS.get(area)
        if channel_id:
            out.setdefault(channel_id, []).append(area)
    return out


def _ra_local(dt: Optional[datetime], with_date: bool = False) -> str:
    if dt is None:
        return "?"
    local = dt.astimezone(_AEST)
    return local.strftime("%a %d %b %H:%M" if with_date else "%H:%M")


def _ra_period_line(status, period) -> str:
    notam = f" · NOTAM {period.notam}" if period.notam else ""
    return (f"{_ra_local(period.start, True)} → {_ra_local(period.end, True)}"
            f" · {status.limits(period)}{notam}")


def _ra_area_lines(area: str, status, now: datetime, upcoming_max: int = 2,
                   bold=lambda t: f"**{t}**") -> list:
    """One area's state as a few lines. `bold` picks Markdown or HTML."""
    if status is None:
        return [f"⚪ {bold(_ra_short(area))} — no status from NAIPS yet"]
    active = status.is_active(now)
    current = status.active_period(now)
    if active:
        head = f"\U0001f534 {bold(_ra_short(area))} — {bold('ACTIVE')}"
        if current:
            head += f" until {_ra_local(current.end, True)} · {status.limits(current)}"
            if current.notam:
                head += f" · NOTAM {current.notam}"
        elif status.type == "H24":
            head += " (H24, as published)"
    else:
        head = f"\U0001f7e2 {bold(_ra_short(area))} — deactivated"
    lines = [head]
    for p in [p for p in status.periods if p.start > now][:upcoming_max]:
        lines.append(f"    next: {_ra_period_line(status, p)}")
    return lines


def _discord_ts(dt: datetime, style: str = "t") -> str:
    """Discord's <t:…> markup: rendered in the reader's own time zone, and
    style R ("in 45 minutes") counts down live without us re-editing."""
    return f"<t:{int(dt.timestamp())}:{style}>"


def _ra_windows(areas, statuses: dict, now: datetime) -> list:
    """Upcoming NOTAM'd windows, areas sharing one window merged, soonest first:
    [{'start', 'end', 'areas': [...], 'periods': {area: RaPeriod}}]."""
    out: dict = {}
    for area in areas:
        st = statuses.get(area)
        if st is None:
            continue
        for p in st.periods:
            if p.start <= now:
                continue
            key = (p.start.replace(second=0, microsecond=0), p.end.replace(second=0, microsecond=0))
            w = out.setdefault(key, {"start": p.start, "end": p.end, "areas": [], "periods": {}})
            w["areas"].append(area)
            w["periods"][area] = p
    return [out[k] for k in sorted(out)]


def _ra_level(areas, statuses: dict, now: datetime) -> dict:
    """{'active': [areas], 'today': [windows starting later today], 'upcoming': [windows]}."""
    active = [a for a in areas if statuses.get(a) is not None and statuses[a].is_active(now)]
    windows = _ra_windows(areas, statuses, now)
    today = now.astimezone(_AEST).date()
    return {
        "active": active,
        "today": [w for w in windows if w["start"].astimezone(_AEST).date() == today],
        "upcoming": windows,
    }


def _ra_board_embed(areas: list, statuses: dict, checked: Optional[datetime] = None,
                    next_check: Optional[datetime] = None, error: str = "") -> dict:
    title = f"\U0001f6e1️ {_RA_BOARD_MARKER} — {_ra_group_name(areas)}"
    if not any(statuses.get(a) for a in areas):
        return {"title": title, "description": error or "Starting up…",
                "color": 0x95A5A6, "footer": {"text": f"updated {_now_ts()}"}}
    now = checked or datetime.now(timezone.utc)
    active = [a for a in areas if statuses.get(a) is not None and statuses[a].is_active(now)]
    lines = []
    level = _ra_level(areas, statuses, now)
    if active:
        lines.append(f"\U0001f534 **{_ra_compact(active)} ACTIVE**")
    elif level["today"]:
        # The case that used to read "All deactivated" right up to the start.
        nxt = level["today"][0]
        lines.append(f"\U0001f7e0 **{_ra_compact(nxt['areas'])} ACTIVE TODAY "
                     f"{_ra_local(nxt['start'])}–{_ra_local(nxt['end'])}** · starts {_discord_ts(nxt['start'], 'R')}")
    elif level["upcoming"]:
        nxt = level["upcoming"][0]
        lines.append(f"\U0001f7e2 **Deactivated now** · next: **{_ra_compact(nxt['areas'])}** "
                     f"{_ra_local(nxt['start'], True)}–{_ra_local(nxt['end'])} ({_discord_ts(nxt['start'], 'R')})")
    else:
        lines.append("\U0001f7e2 **All deactivated**")
    lines.append("")
    for area in areas:
        lines += _ra_area_lines(area, statuses.get(area), now)
    if not any(p.start > now for a in areas if statuses.get(a) for p in statuses[a].periods) and not active:
        lines.append(f"\nNo activation NOTAM'd in the next {config.RA_LOOKAHEAD_HOURS} h.")
    if error:
        lines.append(f"\n⚠ Last check failed: {error[:200]}")
    lines.append("\nType `status` here for a fresh check.")
    footer = f"checked {_ra_local(checked)}"
    if next_check:
        footer += f" · next {_ra_local(next_check)}"
    footer += f" · watch {config.RA_WATCH_HOURS} · source NAIPS"
    return {
        "title": title,
        "description": "\n".join(lines)[:3800],
        "color": 0xE74C3C if active else (0xE67E22 if level["today"] else 0x2ECC71),
        "footer": {"text": footer},
        "timestamp": _now_iso(),
    }


def _init_ra_boards() -> None:
    """Create or adopt each channel's pinned status board. Main thread, startup only."""
    if not config.RA_WATCH_ENABLED:
        return
    for channel_id, areas in _ra_channel_areas().items():
        embed = _ra_board_embed(areas, {})
        # Matches the older one-board-per-area titles too, so the R609 board
        # pinned by earlier versions is taken over rather than orphaned.
        existing = _find_existing_status_message(channel_id, (_RA_BOARD_MARKER,))
        if existing and _edit_discord(channel_id, existing, embed=embed):
            _ra_board_message[channel_id] = existing
            continue
        message_id = _post_discord(channel_id, embed=embed)
        if message_id:
            _ra_board_message[channel_id] = message_id
            _pin_discord(channel_id, message_id)


def _ra_render_board(channel_id: str) -> None:
    areas = _ra_channel_areas().get(channel_id, [])
    if not areas:
        return
    statuses = {}
    checked = None
    for area in areas:
        watch = _ra_watches.get(area)
        if watch is not None and watch.last_status is not None:
            statuses[area] = watch.last_status
            if watch.last_checked and (checked is None or watch.last_checked > checked):
                checked = watch.last_checked
    nexts = [_ra_next_check[a] for a in areas if _ra_next_check.get(a)]
    errors = [_ra_area_error[a] for a in areas if _ra_area_error.get(a)]
    embed = _ra_board_embed(areas, statuses, checked, min(nexts) if nexts else None,
                            errors[0] if errors else "")
    key = embed["description"]
    message_id = _ra_board_message.get(channel_id)
    if message_id:
        _enqueue_discord(channel_id, embed=embed, message_id=message_id)
    elif _ra_board_last.get(channel_id) != key:
        _enqueue_discord(channel_id, embed=embed)
    _ra_board_last[channel_id] = key


def _ra_update_board(area: str, status, active: bool, checked, next_check, error: str = "") -> None:
    channel_id = config.RA_DISCORD_CHANNELS.get(area)
    if not channel_id:
        return
    with _ra_board_lock:
        if next_check is not None:
            _ra_next_check[area] = next_check
        _ra_area_error[area] = error
        _ra_render_board(channel_id)


def _ra_event(area: str, kind: str, status, now: datetime, info: dict) -> None:
    """Queue a transition; everything seen within a few seconds goes out together."""
    global _ra_flush_timer
    with _ra_pending_lock:
        _ra_pending.append((area, kind, status, now, info))
        if _ra_flush_timer is None:
            _ra_flush_timer = threading.Timer(_RA_COALESCE_SEC, _ra_flush_events)
            _ra_flush_timer.daemon = True
            _ra_flush_timer.start()


def _ra_flush_events() -> None:
    global _ra_flush_timer
    with _ra_pending_lock:
        pending = list(_ra_pending)
        _ra_pending.clear()
        _ra_flush_timer = None
    if not pending:
        return
    by_channel: dict = {}
    for item in pending:
        by_channel.setdefault(config.RA_DISCORD_CHANNELS.get(item[0], ""), []).append(item)
    for channel_id, items in by_channel.items():
        try:
            _ra_post_events(channel_id, items)
        except Exception as exc:
            if _display_ref is not None:
                _display_ref.log(Text(f"⚠ Restricted-area alert failed: {exc}", style="dim yellow"))


def _ra_post_events(channel_id: str, items: list) -> None:
    """Activation / deactivation alerts. Both ping @here in the area's channel
    and are mirrored, unpinged, to #alerts."""
    interval = int(config.RA_ACTIVE_INTERVAL_MIN)
    by_kind: dict = {}
    for area, kind, status, now, info in items:
        by_kind.setdefault(kind, []).append((area, status, now, info))

    heads, desc, fields = [], [], []
    acts = by_kind.get(restricted_area.EV_ACTIVATED, [])
    deacts = by_kind.get(restricted_area.EV_DEACTIVATED, [])
    closes = by_kind.get(restricted_area.EV_WINDOW_CLOSED, [])
    if acts:
        names = [a for a, *_ in acts]
        heads.append(f"\U0001f534 {_ra_compact(names)} ACTIVE")
        desc.append(f"**{_ra_compact(names)}** now **ACTIVE** per NAIPS.")
        for area, status, now, info in acts:
            current = status.active_period(now)
            bits = []
            if current:
                bits.append(f"until {_ra_local(current.end, True)}")
                bits.append(status.limits(current))
                if current.notam:
                    bits.append(f"NOTAM {current.notam}")
            fields.append({"name": f"\U0001f534 {_ra_short(area)}",
                           "value": " · ".join(bits) or "active", "inline": False})
        desc.append(f"Re-checking every {interval} min until deactivated.")
    if deacts:
        names = [a for a, *_ in deacts]
        heads.append(f"\U0001f7e2 {_ra_compact(names)} DEACTIVATED")
        desc.append(f"**{_ra_compact(names)}** now **deactivated** per NAIPS.")
        for area, status, now, info in deacts:
            bits = []
            since = info.get("since")
            if since:
                mins = int((now - since).total_seconds() // 60)
                bits.append(f"active since {_ra_local(since, True)} ({mins // 60} h {mins % 60:02d} m)")
            upcoming = status.next_period(now)
            if upcoming:
                bits.append(f"next {_ra_period_line(status, upcoming)}")
            fields.append({"name": f"\U0001f7e2 {_ra_short(area)}",
                           "value": " · ".join(bits) or "deactivated", "inline": False})
    if closes:
        names = [a for a, *_ in closes]
        heads.append(f"\U0001f319 {_ra_compact(names)} still active")
        desc.append(f"Watch hours ({config.RA_WATCH_HOURS}) are over and **{_ra_compact(names)}** "
                    "still active. Checks resume tomorrow morning.")
        for area, status, now, info in closes:
            current = status.active_period(now)
            if current:
                fields.append({"name": f"\U0001f319 {_ra_short(area)}",
                               "value": f"NOTAM'd until {_ra_local(current.end, True)}", "inline": False})

    headline = " · ".join(heads)
    important = bool(acts or deacts)
    areas = [i[0] for i in items]
    color = 0xE74C3C if acts else (0x2ECC71 if deacts else 0xE67E22)
    embed = {
        "title": f"{headline} — {_ra_group_name(areas)}"[:250],
        "description": "\n".join(desc),
        "color": color,
        "fields": fields[:25],
        "footer": {"text": f"{_now_ts()} · source NAIPS restricted area briefing"},
        "timestamp": _now_iso(),
    }
    if channel_id:
        _enqueue_discord(
            channel_id,
            content=f"@here **{headline}**" if important else None,
            embed=dict(embed),
            priority=True,
            allowed_mentions={"parse": ["everyone"]} if important else None,
        )
    if DISCORD_ALERTS_CHANNEL_ID and DISCORD_ALERTS_CHANNEL_ID != channel_id:
        _enqueue_discord(DISCORD_ALERTS_CHANNEL_ID, embed=dict(embed), priority=important)
    detail = " ".join(desc + [f"{f['name']}: {f['value']}" for f in fields])
    _post_telegram(f"<b>{html.escape(headline)}</b>\n{html.escape(detail)}")
    try:
        activity.publish(
            "restricted", f"\U0001f6e1 {headline} — {_ra_group_name(areas)}",
            "\n".join(f"{f['name']}: {f['value']}" for f in fields)[:400],
            level=activity.LEVEL_URGENT if acts else activity.LEVEL_NOTABLE,
            url=_web_link(), key=headline, dedupe_sec=120,
        )
    except Exception:
        pass
    if _display_ref is not None:
        _display_ref.log(Text(f"\U0001f6e1 {headline}", style="bold red" if acts else "bold green"))


_RA_SCHEDULE_HEAD = {
    restricted_area.EV_SCHEDULED: ("\U0001f4c5", "NOTAM published"),
    restricted_area.EV_CHANGED: ("✏️", "NOTAM changed"),
    restricted_area.EV_CANCELLED: ("❎", "NOTAM cancelled"),
    restricted_area.EV_TODAY: ("☀️", "Active today"),
    restricted_area.EV_REMINDER: ("⏰", "Going active soon"),
}


def _ra_schedule_embed(kind: str, areas: list, period, previous, now: datetime) -> tuple:
    """(plain headline, embed) for one grouped schedule event.

    The headline is plain text (embed titles, message content and Telegram
    don't render Discord's <t:…> markup); the description carries the live
    countdown.
    """
    icon, what = _RA_SCHEDULE_HEAD[kind]
    names = _ra_compact(areas)
    window = f"{_ra_local(period.start, True)} → {_ra_local(period.end)}"
    hhmm = f"{_ra_local(period.start)}–{_ra_local(period.end)}"
    when = _discord_ts(period.start, "R")
    mins = max(0, round((period.start - now).total_seconds() / 60))
    if kind == restricted_area.EV_CANCELLED:
        headline = f"{icon} {names} activation {window} cancelled"
        desc = f"The NOTAM'd activation **{window}** is no longer listed by NAIPS."
    elif kind == restricted_area.EV_CHANGED:
        headline = f"{icon} {names} NOTAM changed — now {window}"
        was = (f"{_ra_local(previous.start, True)} → {_ra_local(previous.end)}"
               if previous is not None else "?")
        desc = f"Now **ACTIVE {window}** (was {was}) · starts {when}."
    elif kind == restricted_area.EV_REMINDER:
        headline = f"{icon} {names} goes ACTIVE in {mins} min ({hhmm})"
        desc = f"**{names}** active **{window}** — starts {when}."
    elif kind == restricted_area.EV_TODAY:
        headline = f"{icon} {names} ACTIVE today {hhmm}"
        desc = f"**{names}** active **{window}** — starts {when}."
    else:
        headline = f"{icon} {names} will be ACTIVE {window}"
        desc = f"New NOTAM: **{names}** active **{window}** — starts {when}."
    fields = []
    for area in areas:
        watch = _ra_watches.get(area)
        st = watch.last_status if watch is not None else None
        limits = (f"{period.lower or '?'} – {period.upper or '?'}"
                  if (period.lower or period.upper) else (st.limits() if st else ""))
        notam = f" · NOTAM {period.notam}" if period.notam else ""
        fields.append({"name": _ra_short(area), "value": f"{limits}{notam}" or "—", "inline": True})
    embed = {
        "title": f"{headline} — {_ra_group_name(areas)}"[:250],
        "description": desc,
        "color": 0xE74C3C if kind == restricted_area.EV_REMINDER
        else 0x95A5A6 if kind == restricted_area.EV_CANCELLED else 0xE67E22,
        "fields": fields[:25],
        "footer": {"text": f"{_now_ts()} · {what} · source NAIPS"},
        "timestamp": _now_iso(),
    }
    return headline, embed


def _ra_post_schedule(events: list) -> None:
    """Post NOTAM schedule news (published / changed / cancelled / today /
    reminder), merged so R638A/B/C on one window is one message."""
    if not events:
        return
    now = datetime.now(timezone.utc)
    for kind, areas, period, previous in restricted_area.group_schedule_events(events):
        by_channel: dict = {}
        for a in areas:
            by_channel.setdefault(config.RA_DISCORD_CHANNELS.get(a, ""), []).append(a)
        for channel_id, chan_areas in by_channel.items():
            plain, embed = _ra_schedule_embed(kind, chan_areas, period, previous, now)
            ping = config.RA_SCHEDULE_PING and kind != restricted_area.EV_CANCELLED
            if channel_id:
                _enqueue_discord(
                    channel_id, content=f"@here **{plain}**" if ping else None,
                    embed=dict(embed), priority=True,
                    allowed_mentions={"parse": ["everyone"]} if ping else None,
                )
            if DISCORD_ALERTS_CHANNEL_ID and DISCORD_ALERTS_CHANNEL_ID != channel_id:
                _enqueue_discord(DISCORD_ALERTS_CHANNEL_ID, embed=dict(embed), priority=True)
            _post_telegram(f"<b>{html.escape(plain)}</b>")
            activity.publish(
                "restricted", f"\U0001f6e1 {plain}",
                f"{_ra_group_name(chan_areas)} · {_ra_local(period.start, True)} → "
                f"{_ra_local(period.end)}" + (f" · NOTAM {period.notam}" if period.notam else ""),
                level=activity.LEVEL_NOTABLE, url=_web_link(),
                key=f"{kind}:{plain}", dedupe_sec=300,
            )
            if _display_ref is not None:
                _display_ref.log(Text(f"\U0001f6e1 {plain}", style="bold yellow"))
    # The board's headline depends on the schedule too.
    for channel_id in _ra_channel_areas():
        with _ra_board_lock:
            _ra_render_board(channel_id)


def _ra_on_result(result: dict) -> None:
    """StatusCache hook: every fresh NAIPS answer updates the schedule."""
    if _ra_schedule is None:
        return
    try:
        _ra_post_schedule(_ra_schedule.update(result))
    except Exception as exc:
        if _display_ref is not None:
            _display_ref.log(Text(f"⚠ NOTAM schedule update failed: {exc}", style="dim yellow"))


def _ra_schedule_loop(state: SharedState) -> None:
    """Minute tick for the time-based schedule news (reminders, morning recap)."""
    while not state.stop_event.wait(60):
        if _ra_schedule is None:
            continue
        try:
            _ra_post_schedule(_ra_schedule.tick())
        except Exception as exc:
            if _display_ref is not None:
                _display_ref.log(Text(f"⚠ NOTAM schedule tick failed: {exc}", style="dim yellow"))


def _ra_error(area: str, message: str) -> None:
    """One message per outage across all areas (they share one NAIPS fetch),
    and one when the last of them recovers."""
    watch = _ra_watches.get(area)
    with _ra_failing_lock:
        was_failing = bool(_ra_failing)
        if message:
            _ra_failing.add(area)
        else:
            _ra_failing.discard(area)
        now_failing = bool(_ra_failing)
    if message:
        if not was_failing:
            if _display_ref is not None:
                _display_ref.log(Text(f"⚠ NAIPS: {message}", style="dim yellow"))
            _enqueue_discord(DISCORD_COMMANDS_CHANNEL_ID,
                             content=f"⚠️ NAIPS restricted-area check failing: {message[:300]}")
        if watch is not None and watch.last_status is not None:
            _ra_update_board(area, watch.last_status, bool(watch.active),
                             watch.last_checked, None, message)
    else:
        if watch is not None and watch.last_status is not None:
            _ra_update_board(area, watch.last_status, bool(watch.active),
                             watch.last_checked, None, "")
        if was_failing and not now_failing:
            if _display_ref is not None:
                _display_ref.log(Text("✅ NAIPS reachable again", style="dim green"))
            _enqueue_discord(DISCORD_COMMANDS_CHANNEL_ID,
                             content="✅ NAIPS restricted-area check reachable again")


def _ra_get_cache() -> "restricted_area.StatusCache":
    global _ra_cache
    if _ra_cache is None:
        hours = config.RA_LOOKAHEAD_HOURS
        _ra_cache = restricted_area.StatusCache(
            list(config.RA_WATCH),
            fetch=lambda areas: restricted_area.fetch_status(areas, hours=hours),
            on_result=_ra_on_result,
        )
    return _ra_cache


def _start_ra_watches(state: SharedState) -> None:
    global _ra_schedule
    window = restricted_area.parse_window(config.RA_WATCH_HOURS)
    os.makedirs(os.path.dirname(config.RA_STATE_FILE), exist_ok=True)
    if config.RA_SCHEDULE_ENABLED:
        _ra_schedule = restricted_area.NotamSchedule(
            tz=config.TIMEZONE, reminder_min=config.RA_REMINDER_MIN,
            brief_time=window[0], state_path=config.RA_SCHEDULE_FILE,
        )
        threading.Thread(target=_ra_schedule_loop, args=(state,), daemon=True,
                         name="ra-schedule").start()
    cache = _ra_get_cache()
    for area in config.RA_WATCH:
        watch = restricted_area.RestrictedAreaWatch(
            area,
            # Watches waking within 90 s of each other share one NAIPS request.
            fetch=lambda area=area: cache.area(area, max_age=90),
            on_event=lambda kind, st, now, info, area=area: _ra_event(area, kind, st, now, info),
            on_status=lambda st, active, now, nxt, area=area: _ra_update_board(area, st, active, now, nxt),
            on_error=lambda msg, area=area: _ra_error(area, msg),
            tz=config.TIMEZONE,
            window=window,
            idle_interval=config.RA_IDLE_INTERVAL_MIN * 60,
            active_interval=config.RA_ACTIVE_INTERVAL_MIN * 60,
            state_path=config.RA_STATE_FILE,
        )
        _ra_watches[area] = watch
        threading.Thread(
            target=watch.run, args=(state.stop_event,), daemon=True, name=f"ra-{area}"
        ).start()


def _ra_command_text(arg: str = "") -> str:
    """Status of every watched area (or the ones named), in the HTML subset
    both transports take. Reuses a check from the last 2 minutes; if NAIPS
    is down it falls back to the last good result and says how old it is."""
    if not config.NAIPS_CONFIGURED:
        return "⚠ NAIPS not configured — set <code>NAIPS_USERNAME</code> and <code>NAIPS_PASSWORD</code>."
    asked = [a.upper() for a in re.split(r"[\s,]+", arg.strip()) if a]
    watched = list(config.RA_WATCH)
    areas = asked or watched
    cache = _ra_get_cache()
    stale_note = ""
    try:
        if all(a in watched for a in areas):
            result = cache.get(max_age=120)
            checked = cache.fetched_at
        else:
            result = restricted_area.fetch_status(areas, hours=config.RA_LOOKAHEAD_HOURS)
            checked = datetime.now(timezone.utc)
    except restricted_area.NaipsError as exc:
        if cache.result and all(a in cache.result for a in areas):
            result, checked = cache.result, cache.fetched_at
            stale_note = (f"⚠ NAIPS unreachable just now ({html.escape(str(exc)[:150])}) — "
                          f"showing the check from {_ra_local(checked)}")
        else:
            return f"⚠ NAIPS: {html.escape(str(exc))}"
    now = datetime.now(timezone.utc)
    active = [a for a in areas if result.get(a) is not None and result[a].is_active(now)]
    title = _ra_group_name(areas)
    summary = (f"\U0001f534 <b>{html.escape(_ra_compact(active))} ACTIVE</b>" if active
               else "\U0001f7e2 <b>All deactivated</b>")
    lines = [f"\U0001f6e1 <b>Restricted areas — {html.escape(title)}</b>",
             f"{summary} · checked {_ra_local(checked)}"]
    if stale_note:
        lines.append(stale_note)
    for area in areas:
        for line in _ra_area_lines(area, result.get(area), now, upcoming_max=3,
                                   bold=lambda t: f"<b>{html.escape(t)}</b>"):
            lines.append(line)
    if not active and not any(p.start > now for a in areas if result.get(a) for p in result[a].periods):
        lines.append(f"No activation NOTAM'd in the next {config.RA_LOOKAHEAD_HOURS} h.")
    if _ra_watches and any(a in _ra_watches for a in areas):
        lines.append(f"<i>watching {config.RA_WATCH_HOURS} · "
                     f"{int(config.RA_IDLE_INTERVAL_MIN)} min idle / "
                     f"{int(config.RA_ACTIVE_INTERVAL_MIN)} min while active</i>")
    return "\n".join(lines)


def _ra_snapshot() -> dict:
    """Restricted-area picture for the web app's banner and panel."""
    if not config.RA_WATCH_ENABLED:
        return {"enabled": False}
    statuses, checked = {}, None
    for area in config.RA_WATCH:
        watch = _ra_watches.get(area)
        if watch is not None and watch.last_status is not None:
            statuses[area] = watch.last_status
            if watch.last_checked and (checked is None or watch.last_checked > checked):
                checked = watch.last_checked
    if not statuses and _ra_cache is not None and _ra_cache.result:
        statuses, checked = dict(_ra_cache.result), _ra_cache.fetched_at
    now = datetime.now(timezone.utc)
    areas = list(config.RA_WATCH)
    level = _ra_level(areas, statuses, now)

    def win(w):
        return {"areas": w["areas"], "name": _ra_group_name(w["areas"]),
                "start": w["start"].timestamp(), "end": w["end"].timestamp(),
                "start_text": _ra_local(w["start"], True), "end_text": _ra_local(w["end"]),
                "notams": [p.notam for p in w["periods"].values() if p.notam],
                "limits": {a: (f"{p.lower} – {p.upper}" if (p.lower or p.upper) else "")
                           for a, p in w["periods"].items()}}

    rows = []
    for area in areas:
        st = statuses.get(area)
        row = {"area": area, "label": config.RA_LABELS.get(area, ""),
               "conditional": config.RA_CONDITIONAL.get(area, ""), "known": st is not None,
               "active": bool(st and st.is_active(now)), "until": None, "limits": "", "notam": ""}
        if st is not None:
            cur = st.active_period(now)
            if cur:
                row.update(until=cur.end.timestamp(), limits=st.limits(cur), notam=cur.notam)
            else:
                row["limits"] = st.limits()
        rows.append(row)
    if level["active"]:
        state = "active"
        cur = [r for r in rows if r["active"]]
        until = min((r["until"] for r in cur if r["until"]), default=None)
        headline = f"{_ra_compact(level['active'])} ACTIVE" + (
            f" until {datetime.fromtimestamp(until, _AEST).strftime('%H:%M')}" if until else "")
    elif level["today"]:
        state = "today"
        w = level["today"][0]
        headline = (f"{_ra_compact(w['areas'])} ACTIVE TODAY "
                    f"{_ra_local(w['start'])}–{_ra_local(w['end'])}")
    elif level["upcoming"]:
        state = "upcoming"
        w = level["upcoming"][0]
        headline = (f"Deactivated · next {_ra_compact(w['areas'])} "
                    f"{_ra_local(w['start'], True)}–{_ra_local(w['end'])}")
    elif statuses:
        state, headline = "clear", "All deactivated"
    else:
        state, headline = "unknown", "Waiting for NAIPS"
    return {
        "enabled": True, "state": state, "headline": headline,
        "group": _ra_group_name(areas), "areas": rows,
        "windows": [win(w) for w in level["upcoming"][:6]],
        "checked": checked.timestamp() if checked else None,
        "watch_hours": config.RA_WATCH_HOURS,
        "zone": "evans_head",
    }


_RA_STATUS_WORDS = {"status", "ra", "ra status", "restricted", "restricted areas",
                    "evans", "evans head", "r609", "r638"}


def _is_ra_status_request(text: str) -> bool:
    """Bare 'status' (no slash) and friends — what people type in the channel."""
    if text.strip().startswith("/"):
        return False   # /status is the station board; slash commands go to _handle_command
    t = re.sub(r"[^a-z0-9 ]", "", text.strip().lower()).strip()
    return t in _RA_STATUS_WORDS


# ---------------------------------------------------------------------------
# Telegram command listener (bidirectional control)
# ---------------------------------------------------------------------------

def _resolve_station(arg: str) -> Optional[dict]:
    arg = arg.strip().upper()
    if arg.isdigit():
        idx = int(arg) - 1
        if 0 <= idx < len(STREAMS):
            return STREAMS[idx]
        return None
    for s in STREAMS:
        if s["icao"] == arg:
            return s
    return None


def _adsb_rows_text(rows: list, empty: str) -> str:
    """Rows as a <pre> table. Shared by /air, /mil and /zone.

    Responses are written in the same HTML subset the Telegram handler uses;
    _html_to_discord_md converts for Discord, so one implementation serves
    both transports.
    """
    if not rows:
        return empty
    lines = [f"{'CALLSIGN':9} {'TYPE':5} {'ALT':>6} {'GS':>4} {'DIST':>5} BRG"]
    for r in rows:
        alt = "grnd" if r["on_ground"] else (
            format(r["alt_ft"], ",") if r["alt_ft"] is not None else "?"
        )
        gs = f"{r['gs_kt']:.0f}" if r["gs_kt"] else "?"
        dist = f"{r['dist_nm']:.0f}" if r["dist_nm"] is not None else "?"
        brg = geo.compass_point(r["bearing"]) if r["bearing"] is not None else "?"
        name = (r["ident"] or r["reg"] or r["hex"].upper())[:9]
        lines.append(
            f"{name:9} {(r['type'] or '?')[:5]:5} {alt:>6} {gs:>4} {dist:>5} {brg}"
        )
    return "<pre>" + html.escape("\n".join(lines)) + "</pre>"


def _handle_adsb_command(
    cmd: str,
    arg: str,
    respond: Callable[[str], None],
    tui: Callable[..., None],
    source: str,
    rest: str = "",
) -> None:
    """/air /mil /zones /zone /predict /track /adsb /watch /unwatch."""
    poller = _adsb_poller
    if poller is None:
        respond(
            "\U0001f6e9 ADS-B tracking is not running.\n"
            "Set <code>DISCORD_CHANNEL_AIRSPACE</code>, <code>DISCORD_CHANNEL_MILITARY</code> "
            "and/or <code>DISCORD_CHANNEL_FLIGHTS</code> in <code>.env</code>, "
            "or check you did not start with <code>--no-adsb</code>."
        )
        return

    arg_l = arg.strip().lower()

    if cmd in ("zones", "box") or (cmd == "zone" and not arg):
        board = poller.snapshot_board()
        summary = {z["id"]: z for z in board["zones"]}
        lines = ["\U0001f6e1 <b>Airspace zones</b> (approximate, not for navigation)"]
        for z in poller.zones.all():
            on = poller.zones.is_enabled(z)
            s = summary.get(z.id)
            line = (
                f"{'✅' if on else '⛔'} <code>{z.id}</code> {html.escape(z.name)} · {z.alt_text()}"
            )
            if s is not None:
                line += f" · {s['count']} aircraft, {len(s['occupants'])} flagged"
                for r in s["occupants"][:4]:
                    name = r["ident"] or r["reg"] or r["hex"].upper()
                    line += f"\n   • {html.escape(name)} ({html.escape(adsb_tracker.roles_label(r['roles']))})"
                for i in s["incoming"][:3]:
                    line += (
                        f"\n   ↘ {html.escape(i['label'])} inbound "
                        f"~{max(1, round((i['eta_sec'] or 0) / 60))} min"
                    )
            else:
                line += " (off)"
            lines.append(line)
        if poller.zones.error:
            lines.append(f"⚠ <code>{html.escape(poller.zones.error)}</code>")
        lines.append(
            f"Predicted-entry alerts: <b>{'ON' if poller.predict_enabled else 'OFF'}</b>\n"
            "<code>/zone &lt;id&gt;</code> · <code>/zone on|off &lt;id&gt;</code>"
        )
        respond("\n".join(lines))
        return

    if cmd == "zone":
        if arg_l in ("on", "off"):
            zone = poller.zones.find(rest)
            if zone is None or not poller.set_zone_enabled(zone.id, arg_l == "on"):
                respond(f"⚠ Unknown zone <code>{html.escape(rest)}</code> — see <code>/zones</code>")
                return
            respond(f"\U0001f6e1 {html.escape(zone.name)}: <b>{arg_l.upper()}</b>")
            tui(f"{source} → zone {zone.id} {arg_l.upper()}")
            return
        zone = poller.zones.find(" ".join(b for b in (arg, rest) if b))
        if zone is None:
            respond(f"⚠ Unknown zone <code>{html.escape(arg)}</code> — see <code>/zones</code>")
            return
        rows = poller.snapshot(zone=zone.id, airborne_only=False)
        respond(
            f"\U0001f6e1 <b>{html.escape(zone.name)}</b> · {zone.alt_text()}\n"
            + _adsb_rows_text(rows, "Nothing inside right now.")
        )
        return

    if cmd == "predict":
        if arg_l in ("on", "off"):
            poller.predict_enabled = arg_l == "on"
            tui(f"{source} → predicted-entry alerts {arg_l.upper()}")
        respond(
            f"⏱ Predicted-entry alerts: <b>{'ON' if poller.predict_enabled else 'OFF'}</b> "
            f"(horizon {config.AIRSPACE_PREDICT_MIN:.0f} min)"
        )
        return

    if cmd == "adsb":
        if arg_l in ("on", "off"):
            poller.set_enabled(arg_l == "on")
            respond(f"\U0001f4e1 ADS-B tracking: <b>{arg_l.upper()}</b>")
            tui(f"{source} → ADS-B tracking {arg_l.upper()}")
            return
        h = poller.health()
        age = time.time() - h["last_poll_at"] if h["last_poll_at"] else None
        lines = [
            "\U0001f4e1 <b>ADS-B tracking</b>",
            f"State: <b>{'ON' if h['enabled'] else 'OFF'}</b> · source <code>{h['source']}</code>",
            f"Last poll: {f'{age:.0f}s ago' if age is not None else 'never'} ({h['polls']} polls)",
            f"Tracking: {h['tracks']} aircraft · {h['military']} military · "
            f"{h['in_zone']} flagged in zones ({h['zones']} zones active)",
            f"Events sent: {h['events']} · rate-limited away: {h['suppressed']}",
            f"Requests: {h['requests']} · failures: {h['failures']} · 429s: {h['rate_limited']}",
        ]
        if h["last_error"]:
            lines.append(f"Last error: <code>{html.escape(h['last_error'])}</code>")
        if h["watch"]:
            lines.append(f"Watchlist: <code>{html.escape(', '.join(h['watch']))}</code>")
        if poller.store is not None:
            s = poller.store.stats()
            if "error" not in s:
                lines.append(
                    f"Seen all-time: {s['sightings']} aircraft ({s['military_seen']} military)"
                )
        lines.append("Data from adsb.fi — https://adsb.fi")
        respond("\n".join(lines))
        return

    if cmd in ("watch", "unwatch"):
        if not arg:
            respond(f"Usage: <code>/{cmd} &lt;hex|callsign&gt;</code>")
            return
        if cmd == "watch":
            ok = poller.add_watch(arg)
            respond(
                f"\U0001f440 Watching <code>{html.escape(arg.upper())}</code>"
                if ok else f"Already watching <code>{html.escape(arg.upper())}</code>"
            )
        else:
            ok = poller.remove_watch(arg)
            respond(
                f"Stopped watching <code>{html.escape(arg.upper())}</code>"
                if ok else f"<code>{html.escape(arg.upper())}</code> was not on the watchlist"
            )
        tui(f"{source} → {cmd} {arg.upper()}")
        return

    if cmd == "track":
        if not arg:
            respond("Usage: <code>/track &lt;hex|callsign|registration&gt;</code>")
            return
        found = poller.find(arg)
        if not found:
            # Not in range — ask the feed directly. This goes through the same
            # rate limiter as the poller, so it cannot burst the API.
            reports = (
                poller.source.by_hex(arg) if len(arg) == 6 and _is_hexish(arg)
                else poller.source.by_callsign(arg) or poller.source.by_registration(arg)
            )
            if not reports:
                respond(
                    f"\U0001f50d No aircraft matching <code>{html.escape(arg.upper())}</code> "
                    "is transmitting right now."
                )
                return
            r = reports[0]
            cls = adsb_classify.classify(r)
            respond(
                f"\U0001f50d <b>{html.escape(r.label())}</b> — outside the tracked area\n"
                f"{html.escape(r.reg or '')} {html.escape(r.descr or r.typ or '')}\n"
                f"{r.lat:.3f}, {r.lon:.3f} · {r.alt_ft or '?'} ft\n"
                f"{html.escape(cls.reason_text()) if cls.signals else ''}\n"
                f"https://globe.adsbexchange.com/?icao={r.hex}"
            )
            return
        t = found[0]
        cls = t.classification
        names = poller.zone_names()
        lines = [
            f"\U0001f50d <b>{html.escape(t.label())}</b>",
            html.escape(cls.title or t.descr or t.typ or "unidentified"),
            html.escape(t.position_text()),
            f"State: {t.state} · phase: {t.phase}",
        ]
        if t.zones:
            lines.append(
                "\U0001f6e1 In <b>" + html.escape(", ".join(names.get(z, z) for z in sorted(t.zones))) + "</b>"
            )
        roles = t.roles()
        if roles:
            lines.append(f"Roles: {html.escape(adsb_tracker.roles_label(roles))}")
        heard = _heard_text(t.heard())
        if heard:
            lines.append(f"\U0001f4fb Last heard {html.escape(heard)}")
        if t.squawk:
            lines.append(f"Squawk: <code>{t.squawk}</code>")
        if cls.signals:
            lines.append(
                f"Classified {cls.confidence:.0%}: {html.escape(cls.reason_text())}"
            )
        if poller.store is not None:
            recent = poller.store.recent_events(5, t.hex)
            if recent:
                lines.append("Recent:")
                for e in recent:
                    when = datetime.fromtimestamp(e["at"], _AEST).strftime("%H:%M")
                    lines.append(f"  {when} {e['kind']}")
        lines.append(t.globe_url())
        respond("\n".join(lines))
        return

    if cmd == "mil":
        rows = poller.snapshot(military_only=True, airborne_only=False)
        respond(
            "\U0001f396 <b>Military &amp; probable military aircraft</b>\n"
            + _adsb_rows_text(rows, "Nothing military or unusual in range.")
        )
        return

    # /air
    rows = poller.snapshot(airborne_only=True, limit=25)
    respond(
        f"✈️ <b>Airborne within {config.ADSB_RADIUS_NM:.0f} nm of "
        f"{config.ADSB_HOME_ICAO}</b>\n"
        + _adsb_rows_text(rows, "Nothing airborne in range.")
    )


def _is_hexish(text: str) -> bool:
    try:
        int(text, 16)
        return True
    except ValueError:
        return False


def _handle_command(
    text: str,
    state: SharedState,
    respond: Callable[[str], None],
    source: str = "Telegram",
) -> None:
    if _is_ra_status_request(text):
        respond(_ra_command_text())
        return
    if not text.startswith("/"):
        return
    parts = text.split(None, 2)
    cmd = parts[0].lower().lstrip("/")
    arg = parts[1] if len(parts) > 1 else ""
    arg_l = arg.lower()
    rest = parts[2].strip() if len(parts) > 2 else ""

    def tui(msg: str, style: str = "dim cyan") -> None:
        if state.display:
            state.display.log(Text(msg, style=style))

    if cmd == "help":
        respond(
            "\U0001f4e1 <b>ATC Tracker commands</b>\n\n"
            "/status — show all station states\n"
            "/health — connection & queue diagnostics\n"
            "/mute 1  or  /mute YBCG — mute a station\n"
            "/unmute 1  or  /unmute YBCG — unmute a station\n"
            "/mute all — mute every station\n"
            "/unmute all — unmute every station\n"
            "/url YBCG — show a station stream URL\n"
            "/urls — show all stream URLs\n"
            "/seturl YBCG https://... — update a stream URL\n"
            "/reseturl YBCG — restore the default stream URL\n"
            "/reconnect YBCG — force a station to reconnect\n"
            "/vad YBCG 0.003 — show or set a station's VAD threshold\n"
            "/record on|off — toggle transmission audio recording\n"
            "/keywords on|off — toggle keyword highlighting\n"
            "/military — military callsign registry status\n"
            "/military on|off — toggle military callsign detection\n"
            "/military refresh — re-scrape the callsign list now\n"
            "/military FALCON — look a callsign up\n"
            "\n<b>Live ADS-B tracking</b>\n"
            "/air — what is airborne in range now\n"
            "/mil — military &amp; probable military aircraft only\n"
            "/track VH-SIC — detail on one aircraft (hex, callsign or rego)\n"
            "/watch 7CF839 — always alert on this aircraft\n"
            "/unwatch 7CF839 — stop watching it\n"
            "/adsb — ADS-B poller health\n"
            "/adsb on|off — toggle ADS-B tracking\n"
            "\n<b>Airspace watch</b>\n"
            "/zones — every zone, who is in it, who is inbound\n"
            "/zone ybcg_ctr — aircraft inside one zone\n"
            "/zone on|off evans_head — enable or disable a zone\n"
            "/predict on|off — predicted-entry alerts\n"
            "/heard QFA412 — recent radio mentions of a callsign\n"
            "/digest — post the daily digest now\n"
            "\n<b>Restricted areas (NAIPS)</b>\n"
            "status — R609 + R638A/B/C (Evans Head) status now\n"
            "/ra — same as status\n"
            "/ra R625A — any restricted area's status\n\n"
            "/pause — suspend all transcription & forwarding\n"
            "/resume — restart transcription & forwarding\n"
            "/help — this message"
        )

    elif cmd == "health":
        now = time.time()

        def ago(when: Optional[float]) -> str:
            return "never" if not when else f"{now - when:.0f}s ago"

        lines = ["\U0001fa7a <b>Health</b>"]
        for s in STREAMS:
            h = state.health[s["icao"]]
            icon = "\U0001f7e2" if h.connected else "\U0001f534"
            lines.append(
                f"{icon} <b>{s['icao']}</b> audio {ago(h.last_audio_at)} · "
                f"last TX {ago(h.last_tx_at)} · reconnects {h.reconnects} · dropped {h.dropped}"
            )
            if h.active_url:
                lines.append(f"   <code>{html.escape(h.active_url)}</code>")
        if _transcriber_ref is not None:
            lines.append(
                f"\nTranscriber queue: <b>{_transcriber_ref.queue_depth}</b> · "
                f"gated (hallucination/low quality): <b>{_transcriber_ref.gated}</b>"
            )
        if _discord_outbox is not None:
            lines.append(f"Discord outbox: <b>{_discord_outbox.depth}</b>")
        lines.append(f"Recording: <b>{'ON' if state.recording_enabled else 'OFF'}</b>")
        lines.append(f"STT backend: <b>{_backend_name}</b>")
        mil = military_callsigns.get_registry().stats()
        lines.append(
            f"Military callsigns: <b>{mil['count']}</b> "
            f"({'on' if state.military_enabled else 'off'}, "
            f"scraped {mil['last_success_at']})"
        )
        if _adsb_poller is not None:
            a = _adsb_poller.health()
            age = time.time() - a["last_poll_at"] if a["last_poll_at"] else None
            lines.append(
                f"ADS-B: <b>{a['tracks']}</b> tracked "
                f"({a['military']} military, {a['in_zone']} flagged in zones) · "
                f"polled {f'{age:.0f}s ago' if age is not None else 'never'} · "
                f"{a['source']}"
                + (f" · {a['suppressed']} alerts rate-limited" if a["suppressed"] else "")
            )
        respond("\n".join(lines))

    elif cmd == "status":
        lines = ["\U0001f4e1 <b>Station status</b>"]
        for i, s in enumerate(STREAMS, 1):
            icon = "✅" if state.is_enabled(s["icao"]) else "\U0001f507"
            override = " override" if state.has_stream_override(s["icao"]) else ""
            lines.append(f"{icon} [{i}] {s['icao']} {s['name']}{override}")
        kw = "ON" if state.keywords_enabled else "OFF"
        lines.append(f"\nKeywords: <b>{kw}</b>")
        paused_str = "⏸ Paused" if state.paused else "▶ Running"
        lines.append(f"Status: <b>{paused_str}</b>")
        lines.append("\nStream URLs:")
        for s in STREAMS:
            lines.append(_format_stream_url_line(state, s))
        respond("\n".join(lines))

    elif cmd in ("mute", "unmute"):
        want_enabled = cmd == "unmute"
        label = "active" if want_enabled else "muted"
        icon = "✅" if want_enabled else "\U0001f507"
        if arg_l == "all":
            for s in STREAMS:
                state.station_enabled[s["icao"]] = want_enabled
                _broadcast_station_status(s, want_enabled)
            respond(f"{icon} All stations {label}")
            tui(f"{source} → all stations {label}")
            if state.display:
                state.display.refresh()
        else:
            station = _resolve_station(arg)
            if station is None:
                respond(
                    f"⚠ Unknown station: <code>{arg}</code>\n"
                    f"Use a number (1–{len(STREAMS)}) or ICAO code."
                )
                return
            state.station_enabled[station["icao"]] = want_enabled
            _broadcast_station_status(station, want_enabled)
            respond(f"{icon} {station['icao']} {station['name']} — {label}")
            tui(f"{source} → {station['icao']} {label}")
            if state.display:
                state.display.refresh()

    elif cmd in ("url", "streamurl"):
        station = _resolve_station(arg)
        if station is None:
            respond(
                f"Usage: /url <code>YBCG</code>\n"
                f"Use a number (1–{len(STREAMS)}) or ICAO code."
            )
            return
        respond(_format_stream_url_line(state, station))

    elif cmd in ("urls", "streamurls"):
        lines = ["\U0001f517 <b>Stream URLs</b>"]
        for s in STREAMS:
            lines.append(_format_stream_url_line(state, s))
        respond("\n".join(lines))

    elif cmd in ("seturl", "stream"):
        station = _resolve_station(arg)
        if station is None or not rest:
            respond(
                f"Usage: /seturl <code>YBCG</code> <code>https://...</code>\n"
                f"Use a number (1–{len(STREAMS)}) or ICAO code."
            )
            return
        if not _valid_stream_url(rest):
            respond("⚠ Stream URL must start with <code>http://</code> or <code>https://</code> and include a host.")
            return
        changed = state.set_stream_url(station["icao"], rest)
        respond(
            f"\U0001f517 {station['icao']} {station['name']} stream URL "
            f"{'updated' if changed else 'already set'}.\n"
            f"<code>{html.escape(rest)}</code>"
        )
        tui(f"{source} → {station['icao']} stream URL updated; reconnecting")

    elif cmd in ("reseturl", "resetstream"):
        station = _resolve_station(arg)
        if station is None:
            respond(
                f"Usage: /reseturl <code>YBCG</code>\n"
                f"Use a number (1–{len(STREAMS)}) or ICAO code."
            )
            return
        changed = state.reset_stream_url(station["icao"])
        default_url = state.get_default_stream_url(station["icao"])
        respond(
            f"\U0001f504 {station['icao']} {station['name']} stream URL "
            f"{'restored to default' if changed else 'is already default'}.\n"
            f"<code>{html.escape(default_url)}</code>"
        )
        if changed:
            tui(f"{source} → {station['icao']} stream URL reset; reconnecting")

    elif cmd == "reconnect":
        station = _resolve_station(arg)
        if station is None:
            respond(
                f"Usage: /reconnect <code>YBCG</code>\n"
                f"Use a number (1–{len(STREAMS)}) or ICAO code."
            )
            return
        # Bumping the URL version is what the stream loop watches, so setting
        # the URL to its current value is enough to make it cycle.
        state.bump_stream_url_version(station["icao"])
        respond(f"\U0001f504 {station['icao']} {station['name']} — reconnecting")
        tui(f"{source} → {station['icao']} forced reconnect")

    elif cmd == "vad":
        station = _resolve_station(arg)
        if station is None:
            respond(
                f"Usage: /vad <code>YBCG</code> or /vad <code>YBCG 0.004</code>\n"
                f"Use a number (1–{len(STREAMS)}) or ICAO code."
            )
            return
        icao = station["icao"]
        if not rest:
            respond(f"\U0001f39a {icao} VAD threshold: <b>{state.get_vad_threshold(icao):.5f}</b>")
            return
        try:
            value = float(rest)
        except ValueError:
            respond(f"⚠ <code>{html.escape(rest)}</code> is not a number.")
            return
        if not 0.0 < value < 1.0:
            respond("⚠ VAD threshold must be between 0 and 1 (typical range 0.001–0.02).")
            return
        state.set_vad_threshold(icao, value)
        respond(f"\U0001f39a {icao} VAD threshold set to <b>{value:.5f}</b>")
        tui(f"{source} → {icao} VAD threshold {value:.5f}")

    elif cmd == "record":
        if arg_l in ("on", "off"):
            want = arg_l == "on"
            state.set_recording(want)
            respond(f"\U0001f3a4 Recording: <b>{'ON' if want else 'OFF'}</b>")
            tui(f"{source} → recording {'ON' if want else 'OFF'}")
        else:
            respond(
                f"Usage: /record on  or  /record off\n"
                f"Currently: <b>{'ON' if state.recording_enabled else 'OFF'}</b>"
            )

    elif cmd == "keywords":
        if arg_l in ("on", "off"):
            want = arg_l == "on"
            state.set_keywords(want)
            kw_label = "ON" if want else "OFF"
            respond(f"\U0001f50d Keywords: <b>{kw_label}</b>")
            tui(f"{source} → Keywords {kw_label}")
            if state.display:
                state.display.refresh()
        else:
            respond("Usage: /keywords on  or  /keywords off")

    # "mil" deliberately NOT in this tuple — it now means "what military is
    # airborne right now", which during an event gets asked constantly, whereas
    # "look up a callsign in the register" does not. /military is unchanged.
    elif cmd in ("military", "callsign", "callsigns"):
        if arg_l in ("on", "off"):
            want = arg_l == "on"
            state.set_military(want)
            respond(f"\U0001f6e9 Military callsign detection: <b>{'ON' if want else 'OFF'}</b>")
            tui(f"{source} → military detection {'ON' if want else 'OFF'}")
        elif arg_l == "refresh":
            respond("\U0001f6e9 Refreshing the callsign list…")
            result = military_callsigns.get_registry().refresh(force=True)
            respond(("✅ " if result.ok else "⚠ ") + html.escape(result.message))
            tui(f"{source} → callsign refresh: {result.message}")
        elif arg:
            record = military_callsigns.get_registry().lookup(arg)
            if record is None:
                respond(f"\U0001f6e9 <code>{html.escape(arg.upper())}</code> is not in the registry")
            else:
                respond(
                    f"\U0001f6e9 <b>{html.escape(record.callsign)}</b>\n"
                    f"{html.escape(record.describe())}"
                    + (f"\nOps freq: <code>{html.escape(record.ops_freq)}</code>" if record.ops_freq else "")
                    + ("\n<i>confirmed</i>" if record.confirmed else "")
                )
        else:
            stats = military_callsigns.get_registry().stats()
            lines = [
                "\U0001f6e9 <b>Military callsign registry</b>",
                f"Detection: <b>{'ON' if state.military_enabled else 'OFF'}</b>",
                f"Callsigns: <b>{stats['count']}</b>",
                f"Last scrape: {stats['last_success_at']}",
            ]
            if stats["last_error"]:
                lines.append(f"Last error: <code>{html.escape(stats['last_error'])}</code>")
            lines.append(f"Source: {html.escape(stats['source'])}")
            lines.append("\n/military on|off · /military refresh · /military FALCON")
            respond("\n".join(lines))

    elif cmd in ("air", "mil", "box", "zones", "zone", "predict", "track", "adsb", "watch", "unwatch"):
        _handle_adsb_command(cmd, arg, respond, tui, source, rest)

    elif cmd == "heard":
        rows = _radio_store().recent_mentions(12, arg.strip())
        if not rows:
            respond(
                f"\U0001f4fb No radio mentions of <code>{html.escape(arg.upper())}</code> yet."
                if arg else "\U0001f4fb No radio callsigns logged yet."
            )
            return
        lines = [f"\U0001f4fb <b>Heard on the radio</b>{' — ' + html.escape(arg.upper()) if arg else ''}"]
        for r in rows:
            when = datetime.fromtimestamp(r["at"], _AEST).strftime("%d/%m %H:%M")
            match = f" → {html.escape(r['ident'])}" if r["ident"] else ""
            flag = " \U0001f6a9" if r["flagged"] else ""
            lines.append(
                f"<code>{when}</code> {r['icao']} <b>{html.escape(r['callsign'])}</b>{match}{flag}\n"
                f"   {html.escape(r['text'][:120])}"
            )
        respond("\n".join(lines))

    elif cmd in ("ra", "r609", "r638"):
        if cmd == "r609":
            arg = "R609"
        elif cmd == "r638":
            arg = " ".join(a for a in config.RA_WATCH if a.startswith("R638")) or "R638A R638B R638C"
        else:
            arg = " ".join(parts[1:])
        respond(_ra_command_text(arg))

    elif cmd == "digest":
        if _post_digest():
            respond("\U0001f5de Digest posted to the airspace channel.")
        else:
            respond("⚠ No airspace channel configured (<code>DISCORD_CHANNEL_AIRSPACE</code>).")

    elif cmd in ("pause", "resume"):
        want_paused = cmd == "pause"
        state.set_paused(want_paused)
        icon = "⏸" if want_paused else "▶️"
        label = "paused" if want_paused else "resumed"
        detail = "transcription & forwarding stopped" if want_paused else "transcription active"
        _broadcast_pause_status(want_paused)
        respond(f"{icon} ATC Tracker <b>{label}</b> — {detail}")
        tui(f"{source} → {label}", style="bold yellow" if want_paused else "bold green")
        if state.display:
            state.display.refresh()

    else:
        respond(f"Unknown command: <code>/{cmd}</code>\nSend /help for a list.")


def _telegram_command_listener(state: SharedState) -> None:
    offset = 0
    base = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}"

    while not state.stop_event.is_set():
        if not _telegram_active:
            # Disabled — don't touch the network at all until re-enabled.
            state.stop_event.wait(2)
            continue
        try:
            resp = requests.get(
                f"{base}/getUpdates",
                params={"offset": offset, "timeout": 30},
                timeout=35,
            )
            data = resp.json()
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                msg = update.get("message", {})
                chat_id = str(msg.get("chat", {}).get("id", ""))
                if chat_id != str(config.TELEGRAM_CHAT_ID):
                    continue
                text = (msg.get("text") or "").strip()
                _handle_command(text, state, respond=_post_telegram, source="Telegram")
        except Exception as exc:
            if not state.stop_event.is_set():
                if state.display:
                    state.display.log(Text(f"⚠ Telegram poll error: {exc}", style="dim yellow"))
                time.sleep(RECONNECT_DELAY_SEC)


def _discord_command_listener(state: SharedState, channel_id: Optional[str] = None,
                              ra_only: bool = False) -> None:
    """Polls a channel for commands. #commands takes every command; a
    restricted-area channel (ra_only) answers only 'status' and /ra there."""
    channel_id = channel_id or DISCORD_COMMANDS_CHANNEL_ID
    if channel_id == DISCORD_COMMANDS_CHANNEL_ID:
        respond = _discord_respond
    else:
        def respond(msg: str, channel_id=channel_id) -> None:
            _post_discord(channel_id, content=_html_to_discord_md(msg))
    headers = {"Authorization": f"Bot {config.DISCORD_BOT_TOKEN}"}
    base_url = f"{_DISCORD_API}/channels/{channel_id}/messages"
    healthy = True
    error_count = 0

    # Seed last_id from the newest existing message so old command history
    # in #commands isn't replayed on startup.
    last_id: Optional[str] = None
    seed_failed = False
    try:
        resp = requests.get(base_url, params={"limit": 1}, headers=headers, timeout=10)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code} {resp.text[:200]}")
        msgs = resp.json()
        if isinstance(msgs, list) and msgs:
            last_id = msgs[0]["id"]
    except Exception:
        seed_failed = True

    while not state.stop_event.is_set():
        try:
            params = {"limit": 50}
            if last_id:
                params["after"] = last_id
            resp = requests.get(base_url, params=params, headers=headers, timeout=15)
            if resp.status_code == 429:
                retry_after = 1.0
                try:
                    retry_after = float(resp.json().get("retry_after", 1.0))
                except Exception:
                    pass
                state.stop_event.wait(min(retry_after, 10.0) + 0.05)
                continue
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code} {resp.text[:200]}")
            if not healthy and state.display:
                state.display.log(Text("✓ Discord command polling recovered", style="dim green"))
            healthy = True
            error_count = 0
            msgs = resp.json()
            if isinstance(msgs, list) and msgs:
                ordered = sorted(msgs, key=lambda m: int(m["id"]))
                for msg in ordered:
                    last_id = msg["id"]
                    if seed_failed:
                        # First cycle after a failed seed: capture last_id but
                        # skip processing to avoid replaying old history.
                        continue
                    if msg.get("author", {}).get("bot"):
                        continue
                    # One message may hold several commands, one per line.
                    for line in (msg.get("content") or "").splitlines():
                        line = line.strip()
                        if ra_only:
                            low = line.lower()
                            if _is_ra_status_request(line) or low in ("/status", "/ra") or low.startswith("/ra "):
                                arg = line.split(None, 1)[1] if low.startswith("/ra ") else ""
                                respond(_ra_command_text(arg))
                        elif line.startswith("/") or _is_ra_status_request(line):
                            _handle_command(line, state, respond=respond, source="Discord")
                seed_failed = False
        except Exception as exc:
            if not state.stop_event.is_set():
                error_count += 1
                delay = min(60.0, 2.5 * (2 ** min(error_count - 1, 5)))
                if healthy and state.display:
                    state.display.log(Text(
                        f"⚠ Discord command polling unavailable: {exc}. Retrying with backoff.",
                        style="dim yellow",
                    ))
                elif error_count in (3, 6) and state.display:
                    state.display.log(Text(
                        f"⚠ Discord command polling still unavailable; next retry in {delay:.0f}s",
                        style="dim yellow",
                    ))
                healthy = False
                state.stop_event.wait(delay)
                continue
        state.stop_event.wait(2.5)


# ---------------------------------------------------------------------------
# Keyboard listener
# ---------------------------------------------------------------------------

def _keyboard_listener(state: SharedState) -> None:
    try:
        import termios
        import tty as tty_mod

        with open("/dev/tty", "r") as tty_fh:
            old = termios.tcgetattr(tty_fh)
            try:
                tty_mod.setraw(tty_fh.fileno())
                while not state.stop_event.is_set():
                    ch = tty_fh.read(1)
                    if ch.lower() == "k":
                        state.toggle_keywords()
                        if state.display:
                            state.display.refresh()
                    elif ch.lower() == "t":
                        global _telegram_active
                        _telegram_active = not _telegram_active
                        if state.display:
                            ts = _now_ts()
                            msg = "📨 Telegram ENABLED" if _telegram_active else "📨 Telegram DISABLED"
                            style = "bold green" if _telegram_active else "bold yellow"
                            state.display.log(Text(f"[{ts}] {msg}", style=style))
                            state.display.refresh()
                    elif ch.lower() == "p":
                        paused = state.toggle_pause()
                        _broadcast_pause_status(paused)
                        if state.display:
                            ts = _now_ts()
                            msg = "⏸ PAUSED — transcription & Telegram stopped" if paused else "▶ RESUMED — transcription active"
                            style = "bold yellow" if paused else "bold green"
                            state.display.log(Text(f"[{ts}] {msg}", style=style))
                            state.display.refresh()
                    elif ch.isdigit() and ch != "0":
                        idx = int(ch) - 1
                        if idx < len(STREAMS):
                            enabled = state.toggle_station(STREAMS[idx]["icao"])
                            _broadcast_station_status(STREAMS[idx], enabled)
                            if state.display:
                                state.display.refresh()
                    elif ch in ("\x03", "\x04", "q", "Q"):
                        state.stop_event.set()
                        break
            finally:
                termios.tcsetattr(tty_fh, termios.TCSADRAIN, old)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Per-station stream loop (runs in its own thread)
# ---------------------------------------------------------------------------

def _candidate_urls(stream_cfg: dict, state: SharedState, attempt: int) -> str:
    """Rotates through the redirector then the known edge hosts.

    A user-set /seturl or STREAM_URL_<ICAO> override is never second-guessed —
    if someone pinned a URL, that is the URL we use.
    """
    icao = stream_cfg["icao"]
    url = state.get_stream_url(icao)
    if state.has_stream_override(icao):
        return url
    ladder = [url] + [u for u in stream_cfg.get("fallback_urls", []) if u != url]
    chosen = ladder[attempt % len(ladder)]
    if chosen != url:
        # Hitting an edge directly needs the same cache-buster the redirector
        # and the site's player add; without it the edge holds the socket open
        # and sends nothing.
        sep = "&" if "?" in chosen else "?"
        chosen = f"{chosen}{sep}nocache={datetime.now(timezone.utc):%Y%m%d%H%M%S}{random.randint(10000, 99999)}"
    return chosen


def _stream_loop(stream_cfg: dict, transcriber: Transcriber, state: SharedState) -> None:
    icao = stream_cfg["icao"]
    station_name = stream_cfg["name"]
    headers = stream_cfg["headers"]
    health = state.health[icao]

    def tui_log(line: Text) -> None:
        if state.display:
            state.display.log(line)

    def flush_tx(buf: TransmissionBuffer) -> None:
        raw, preroll = buf.flush()
        if not len(raw):
            return
        audio = _preprocessor.process(raw, preroll_samples=preroll)
        if state.is_enabled(icao) and not state.paused:
            transcriber.submit(
                audio, raw, len(audio) / VAD_SAMPLE_RATE,
                icao, station_name, _now_ts(), _now_iso(),
            )

    was_connected = False
    failures = 0

    while not state.stop_event.is_set():
        source: Optional[LiveATCSource] = None
        try:
            url_version = state.get_stream_url_version(icao)
            url = _candidate_urls(stream_cfg, state, failures)
            source = LiveATCSource(url, headers)
            source.wait_ready(30)

            pcm_gen = miniaudio.stream_any(
                source,
                source_format=miniaudio.FileFormat.MP3,
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=1,
                sample_rate=VAD_SAMPLE_RATE,
                frames_to_read=VAD_CHUNK_FRAMES,
            )

            vad = VoiceActivityDetector(threshold=state.get_vad_threshold(icao))
            buf = TransmissionBuffer()
            in_tx = False
            silent_samples = 0
            last_threshold_check = 0.0

            ts = _now_ts()
            line = Text()
            line.append(f"[{ts}] {icao} {station_name:<16}  ", style="bold green")
            line.append(f"│ Connected  {source.resolved_url}", style="green")
            tui_log(line)
            health.connected = True
            health.active_url = source.resolved_url
            if not was_connected:
                _broadcast_stream_status(stream_cfg, connected=True)
                was_connected = True
            failures = 0

            url_changed = False
            for raw_chunk in pcm_gen:
                if state.stop_event.is_set():
                    break
                if state.get_stream_url_version(icao) != url_version:
                    url_changed = True
                    tui_log(Text(f"↻ {icao}: stream URL changed — reconnecting", style="cyan"))
                    break

                now = time.monotonic()
                # (A stalled feed is detected inside LiveATCSource.read, which is
                # where the blocking actually happens.)
                if now - last_threshold_check > 1.0:
                    vad.set_base_threshold(state.get_vad_threshold(icao))
                    last_threshold_check = now

                health.last_audio_at = time.time()
                chunk = np.frombuffer(bytes(raw_chunk), dtype=np.int16).astype(np.float32) / 32768.0

                if vad.is_speech(chunk):
                    in_tx = True
                    silent_samples = 0
                    buf.append(chunk)
                    if buf.duration_seconds > MAX_TRANSMISSION_SEC:
                        flush_tx(buf)
                else:
                    if in_tx:
                        buf.append(chunk)
                        # Measured in audio, not wall-clock. miniaudio delivers
                        # decoded chunks in bursts out of its buffer, so seconds
                        # of silent audio can arrive within milliseconds of real
                        # time — a wall-clock hangover simply never fires during
                        # a burst, and consecutive radio calls get glued into one
                        # transmission.
                        silent_samples += len(chunk)
                        if silent_samples >= VAD_SILENCE_HANGOVER * VAD_SAMPLE_RATE:
                            flush_tx(buf)
                            in_tx = False
                            silent_samples = 0
                    else:
                        buf.observe_silence(chunk)

            if url_changed:
                was_connected = False
                failures = 0

        except Exception as exc:
            if not state.stop_event.is_set():
                failures += 1
                health.connected = False
                health.reconnects += 1
                # Exponential backoff with jitter, so three feeds that all lose
                # their edge at once don't retry in lockstep forever.
                delay = min(
                    RECONNECT_MAX_DELAY_SEC,
                    RECONNECT_DELAY_SEC * (2 ** min(failures - 1, 4)),
                )
                delay += random.uniform(0, delay * 0.25)
                tui_log(Text(f"⚠ {icao}: {exc}", style="red"))
                tui_log(Text(f"  Reconnecting in {delay:.0f}s…", style="dim"))
                if was_connected:
                    _broadcast_stream_status(stream_cfg, connected=False, detail=str(exc))
                    was_connected = False
                state.stop_event.wait(delay)
        finally:
            if source:
                source.close()


# ---------------------------------------------------------------------------
# Model download check
# ---------------------------------------------------------------------------

def _check_prompt_lengths(console: Console) -> None:
    """Whisper silently truncates an oversized prompt to its tail. A single
    shared 232-token prompt once got cut down to its Southport section, so every
    station was conditioned on Southport phraseology and echoed it into
    transcripts. This is the check that would have caught it."""
    try:
        from mlx_whisper.tokenizer import get_tokenizer
        tokenizer = get_tokenizer(multilingual=True, language="en", task="transcribe")
    except Exception:
        return  # tokenizer unavailable (e.g. parakeet-only run) — skip silently
    for s in STREAMS:
        prompt = s.get("prompt", "")
        if not prompt:
            continue
        n = len(tokenizer.encoding.encode(" " + prompt.strip()))
        if n > config.MAX_PROMPT_TOKENS:
            console.print(
                f"[red]⚠ {s['icao']} prompt is {n} tokens (max {config.MAX_PROMPT_TOKENS}).\n"
                "  Whisper keeps only the tail of an oversized prompt and will echo it "
                "into transcripts. Shorten it in config.py.[/red]"
            )


def _preflight_streams(state: SharedState, console: Console) -> list[str]:
    """Checks every feed before the UI takes over the terminal, so a dead
    station is obvious at launch rather than halfway through the show."""
    results: list[str] = []
    console.print("[dim]Checking streams...[/dim]")
    for s in STREAMS:
        icao = s["icao"]
        url = state.get_stream_url(icao)
        resp = None
        try:
            # Same client as LiveATCSource: plain requests gets a 403 from the
            # redirector and a reset from the edges (TLS fingerprinting).
            resp = cffi_requests.get(
                url, headers=s["headers"], stream=True, timeout=12,
                allow_redirects=True, impersonate=STREAM_IMPERSONATE,
            )
            name = resp.headers.get("icy-name", "")
            if resp.status_code == 200:
                console.print(
                    f"[green]  ✓ {icao} {s['name']} — {name or 'live'}[/green] "
                    f"[dim]{resp.url}[/dim]"
                )
                results.append(f"✅ {icao} {s['name']} — {name or 'live'}")
            else:
                console.print(f"[red]  ✗ {icao} {s['name']} — HTTP {resp.status_code}[/red]")
                results.append(f"❌ {icao} {s['name']} — HTTP {resp.status_code}")
        except Exception as exc:
            console.print(f"[red]  ✗ {icao} {s['name']} — {exc}[/red]")
            results.append(f"❌ {icao} {s['name']} — {str(exc)[:80]}")
        finally:
            if resp is not None:
                resp.close()
    return results


def _prune_recordings(recordings_dir: Path, retention_days: int, console: Console) -> None:
    """Drops day folders older than retention_days. With KEEP_RECORDINGS off,
    clears everything — leftovers from a crash or from before the switch."""
    if not recordings_dir.exists():
        return
    if config.KEEP_RECORDINGS:
        if retention_days <= 0:
            return
        cutoff = (datetime.now(timezone.utc).astimezone(_AEST) - timedelta(days=retention_days)).date()
    else:
        cutoff = date.max
    removed = 0
    for day_dir in recordings_dir.iterdir():
        if not day_dir.is_dir():
            continue
        try:
            day = datetime.strptime(day_dir.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if day < cutoff:
            for f in day_dir.iterdir():
                f.unlink(missing_ok=True)
                removed += 1
            day_dir.rmdir()
    if removed:
        console.print(f"[dim]Pruned {removed} old recordings[/dim]")


# ---------------------------------------------------------------------------
# Calibrate mode
# ---------------------------------------------------------------------------

def _calibrate(console: Console, stream_cfg: dict) -> None:
    icao = stream_cfg["icao"]
    threshold = stream_cfg.get("vad_threshold", VAD_RMS_THRESHOLD)
    console.print(
        f"[cyan]Calibrate — {icao} {stream_cfg['name']} — printing live RMS for 15s.\n"
        f"Silence ≈ 0.000; transmissions spike above {threshold}. Ctrl+C to stop.[/cyan]"
    )
    source = LiveATCSource(stream_cfg["url"], stream_cfg["headers"])
    pcm_gen = miniaudio.stream_any(
        source,
        source_format=miniaudio.FileFormat.MP3,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=VAD_SAMPLE_RATE,
        frames_to_read=VAD_CHUNK_FRAMES,
    )
    deadline = time.monotonic() + 15
    try:
        for raw_chunk in pcm_gen:
            chunk = np.frombuffer(bytes(raw_chunk), dtype=np.int16).astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(chunk ** 2)))
            bar = "█" * min(60, int(rms * 5000))
            flag = " ← TX" if rms > threshold else ""
            console.print(f"RMS {rms:.5f}  {bar}{flag}", highlight=False)
            if time.monotonic() > deadline:
                break
    except KeyboardInterrupt:
        pass
    finally:
        source.close()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="ATC Tracker — multi-station live speech-to-text transcription"
    )
    parser.add_argument("--model", default=None, metavar="REPO",
                        help="Model repo (defaults to the backend's own default)")
    parser.add_argument("--stt", default=None, choices=["whisper", "parakeet"],
                        help="Speech-to-text backend (default from STT_BACKEND, else whisper)")
    parser.add_argument("--no-keywords", action="store_true",
                        help="Start with keyword highlighting disabled")
    parser.add_argument("--no-recording", action="store_true",
                        help="Do not save transmission audio to recordings/")
    parser.add_argument("--stations", nargs="+", metavar="ICAO",
                        help="Start only these stations, e.g. --stations YBCG YSPT")
    parser.add_argument("--calibrate", default=None, metavar="ICAO",
                        help="Calibrate VAD for a station, e.g. --calibrate YBCG")
    parser.add_argument("--no-military", action="store_true",
                        help="Disable military callsign detection")
    parser.add_argument("--no-adsb", action="store_true",
                        help="Disable live ADS-B aircraft tracking")
    parser.add_argument("--refresh-callsigns", action="store_true",
                        help="Re-scrape the military callsign list and exit")
    args = parser.parse_args()

    console = Console()

    if args.refresh_callsigns:
        result = military_callsigns.get_registry().refresh(force=True)
        console.print(("[green]✅ " if result.ok else "[red]⚠ ") + result.message)
        return

    if args.calibrate:
        icao = args.calibrate.upper()
        matches = [s for s in STREAMS if s["icao"] == icao]
        if not matches:
            console.print(f"[red]Unknown ICAO '{icao}'. Available: {[s['icao'] for s in STREAMS]}[/red]")
            return
        _calibrate(console, matches[0])
        return

    global _backend_name
    _backend_name = args.stt or config.STT_BACKEND
    try:
        backend = transcription.build_backend(_backend_name, args.model)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        return
    model = args.model or (
        WHISPER_MODEL if _backend_name == "whisper" else config.PARAKEET_MODEL
    )

    runtime_config = RuntimeConfig(Path(__file__).parent / "runtime_config.json")
    state = SharedState(keywords_enabled=not args.no_keywords, runtime_config=runtime_config)
    if args.no_military:
        state.set_military(False)

    requested = {s.upper() for s in args.stations} if args.stations else None
    for s in STREAMS:
        state.station_enabled[s["icao"]] = (
            True if requested is None else s["icao"] in requested
        )

    # Pre-display setup (output via console.print is fine here — Live not started yet)
    if config.HUGGINGFACE_TOKEN:
        try:
            from huggingface_hub import login as hf_login
            hf_login(token=config.HUGGINGFACE_TOKEN, add_to_git_credential=False)
        except Exception as exc:
            console.print(f"[yellow]HuggingFace login warning: {exc}[/yellow]")
    else:
        console.print(
            "[yellow]⚠ HUGGINGFACE_TOKEN not set — model download may fail.\n"
            "  Add your token to .env (see .env.example for instructions).[/yellow]"
        )

    _check_prompt_lengths(console)
    backend.ensure_ready(log=lambda msg: console.print(f"[dim]{msg}[/dim]"))

    if args.no_recording:
        state.set_recording(False)

    preflight = _preflight_streams(state, console)

    log_dir = Path(__file__).parent / "logs"
    log_dir.mkdir(exist_ok=True)
    try:
        _backfill_transcript_feed(log_dir)
    except Exception:
        pass  # a cosmetic warm start for the web app's Radio tab, never fatal
    log_file = log_dir / f"atc_{datetime.now(timezone.utc).astimezone(_AEST).strftime('%Y-%m-%d')}.log"

    recordings_dir = Path(__file__).parent / "recordings"
    if state.recording_enabled:
        recordings_dir.mkdir(exist_ok=True)
    _prune_recordings(recordings_dir, config.RECORDING_RETENTION_DAYS, console)

    global _display_ref
    display = LiveDisplay(f"{model}  [{_backend_name}]", state, console)
    state.display = display
    _display_ref = display

    # Blocking HTTP, so it runs before the render loop starts — but after
    # _display_ref is set, so a permissions failure is reported rather than
    # silently swallowed.
    _init_stream_status_messages(state)
    if not args.no_adsb:
        _init_adsb_board_messages(state)
        _init_airspace_board()
    _init_ra_boards()

    with display:
        global _discord_outbox, _transcriber_ref, _adsb_poller, _adsb_live_cards
        if config.DISCORD_ENABLED:
            _discord_outbox = DiscordOutbox()
            if config.ADSB_LIVE_CARDS_ENABLED and not args.no_adsb:
                _adsb_live_cards = _AdsbLiveCards()

        kb_thread = threading.Thread(
            target=_keyboard_listener, args=(state,), daemon=True, name="keyboard"
        )
        kb_thread.start()

        phone = phone_alert.from_config(on_log=lambda msg, warn=False: display.log(
            Text(msg, style="dim yellow" if warn else "dim cyan")))
        if phone.enabled:
            phone.start()
            activity.FEED.subscribe(phone.listener)
            display.log(Text(f"Phone alarms on via {', '.join(phone.services())}", style="dim cyan"))

        if state.military_enabled:
            military_callsigns.start_auto_refresh(
                stop_event=state.stop_event,
                on_result=lambda r: display.log(Text(
                    f"\U0001f6e9 Callsign registry: {r.message}",
                    style="dim cyan" if r.ok else "dim yellow",
                )),
            )

        transcriber = Transcriber(
            backend, state, log_file=log_file, recordings_dir=recordings_dir,
            transcript_log=TranscriptLog(log_dir / "transcripts", config.TIMEZONE),
        )
        _transcriber_ref = transcriber

        for stream_cfg in STREAMS:
            t = threading.Thread(
                target=_stream_loop,
                args=(stream_cfg, transcriber, state),
                daemon=True,
                name=f"stream-{stream_cfg['icao']}",
            )
            t.start()
            time.sleep(0.5)

        if config.TELEGRAM_ENABLED:
            tg_cmd_thread = threading.Thread(
                target=_telegram_command_listener,
                args=(state,),
                daemon=True,
                name="telegram-cmd",
            )
            tg_cmd_thread.start()

        if config.DISCORD_ENABLED:
            dc_cmd_thread = threading.Thread(
                target=_discord_command_listener,
                args=(state,),
                daemon=True,
                name="discord-cmd",
            )
            dc_cmd_thread.start()
            if config.RA_WATCH_ENABLED:
                # Listen in each restricted-area channel too, so "status"
                # typed there is answered there.
                for ra_channel in _ra_channel_areas():
                    if ra_channel and ra_channel != DISCORD_COMMANDS_CHANNEL_ID:
                        threading.Thread(
                            target=_discord_command_listener,
                            args=(state, ra_channel, True),
                            daemon=True,
                            name=f"discord-ra-{ra_channel[-4:]}",
                        ).start()

        # Must start AFTER _discord_outbox exists: without it, _enqueue_discord
        # falls through to a blocking HTTP post on the calling thread, and the
        # calling thread here is the poll loop.
        if config.ADSB_ENABLED and not args.no_adsb:
            _adsb_poller = adsb_tracker.AdsbPoller(
                stop_event=state.stop_event,
                on_event=lambda ev: _send_adsb_event(ev, state),
                on_board=_on_adsb_board,
                on_log=lambda msg, warn=False: display.log(
                    Text(msg, style="dim yellow" if warn else "dim cyan")
                ),
            )
            # With live cards driving Discord, the per-poll position events are
            # redundant — the cards already show current position — so stop the
            # state machine minting them at all.
            _adsb_poller.emit_position_events = _adsb_live_cards is None
            threading.Thread(
                target=_adsb_poller.run, daemon=True, name="adsb-poll"
            ).start()

            if config.ADSB_WEB_ENABLED:
                web_log = lambda msg, warn=False: display.log(  # noqa: E731
                    Text(msg, style="dim yellow" if warn else "dim cyan"))
                push = adsb_web.make_push_bridge(on_log=web_log)
                if push.enabled:
                    activity.FEED.subscribe(_push_listener(push.notifier))
                threading.Thread(
                    target=adsb_web.serve,
                    args=(_adsb_poller, state.stop_event),
                    kwargs={
                        "notes_provider": recent_transcripts,
                        "ra_provider": _ra_snapshot,
                        "timeline_provider": _card_timeline,
                        "push": push,
                        "on_log": web_log,
                    },
                    daemon=True,
                    name="adsb-web",
                ).start()
                _announce_map_urls()

        if config.RA_WATCH_ENABLED:
            _start_ra_watches(state)

        if config.DISCORD_ENABLED and config.DIGEST_TIME:
            threading.Thread(
                target=_digest_loop, args=(state,), daemon=True, name="digest"
            ).start()

        _send_startup_notification(state)
        if config.DISCORD_ENABLED:
            _send_discord_startup(state, backend_name=_backend_name)
            failed = [line for line in preflight if line.startswith("❌")]
            if failed:
                _enqueue_discord(
                    DISCORD_COMMANDS_CHANNEL_ID,
                    content="⚠️ **Stream preflight**\n" + "\n".join(preflight),
                )

        try:
            state.stop_event.wait()
        except KeyboardInterrupt:
            state.stop_event.set()
        finally:
            if _adsb_poller is not None:
                _adsb_poller.shutdown()
                _adsb_poller = None
            transcriber.shutdown()
            if _discord_outbox is not None:
                _discord_outbox.shutdown()
                _discord_outbox = None

    console.print("[dim]Done.[/dim]")


if __name__ == "__main__":
    main()

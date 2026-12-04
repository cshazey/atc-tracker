"""Plain-English position and movement for an aircraft.

"-27.998, 153.452, track 182" means nothing at a glance on a phone. "1 nm off
Surfers Paradise, heading S, inbound to YBCG 9 nm, ETA 3 min" is the thing
you actually want to read. Everything here turns a board row (Track.as_dict)
into that.

Landmarks and the open-ocean coastline live in data/landmarks.json, re-read
when the file changes, so a missing place can be added without a restart.
The shapes are approximations for situational awareness, not navigation.

Pure functions of their inputs (plus that one data file): no network, no
clock reads unless a `now` is not passed, so the tests can pin them down.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from typing import Optional

import config
import geo

LANDMARKS_FILE = os.environ.get(
    "LANDMARKS_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "landmarks.json"),
)

# Closing speed (kt) towards / away from home before calling it inbound or
# outbound. Below this a track is crossing, orbiting or holding.
_MOVING_KT = 40.0
# Vertical rate (fpm) below which an aircraft is "level".
_LEVEL_FPM = 300

_lock = threading.Lock()
_cache: dict = {"mtime": None, "landmarks": (), "coast": ()}


@dataclass(frozen=True)
class Landmark:
    name: str
    lat: float
    lon: float
    coastal: bool = False
    weight: float = 1.0


def _load() -> tuple:
    """(landmarks, coastline), reloaded when the file's mtime changes."""
    try:
        mtime = os.path.getmtime(LANDMARKS_FILE)
    except OSError:
        mtime = None
    with _lock:
        if mtime == _cache["mtime"] and _cache["landmarks"]:
            return _cache["landmarks"], _cache["coast"]
        landmarks, coast = (), ()
        try:
            with open(LANDMARKS_FILE, encoding="utf-8") as fh:
                raw = json.load(fh)
            landmarks = tuple(
                Landmark(
                    name=str(item["name"]), lat=float(item["lat"]), lon=float(item["lon"]),
                    coastal=bool(item.get("coastal")), weight=float(item.get("weight") or 1.0),
                )
                for item in raw.get("landmarks", [])
                if "name" in item and "lat" in item and "lon" in item
            )
            coast = tuple(
                (float(p[0]), float(p[1])) for p in raw.get("coastline", []) if len(p) == 2
            )
            # North to south, i.e. latitude descending, for the interpolation.
            coast = tuple(sorted(coast, key=lambda p: -p[0]))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        _cache.update(mtime=mtime, landmarks=landmarks, coast=coast)
        return landmarks, coast


def coast_lon(lat: float) -> Optional[float]:
    """Longitude of the open-ocean shoreline at this latitude, if known."""
    _, coast = _load()
    if len(coast) < 2:
        return None
    if lat > coast[0][0] or lat < coast[-1][0]:
        return None
    for (la1, lo1), (la2, lo2) in zip(coast, coast[1:]):
        if la1 >= lat >= la2:
            if la1 == la2:
                return max(lo1, lo2)
            f = (la1 - lat) / (la1 - la2)
            return lo1 + f * (lo2 - lo1)
    return None


def offshore_nm(lat: float, lon: float) -> Optional[float]:
    """How far east of the shoreline (nm), 0 if over land, None if unknown."""
    c = coast_lon(lat)
    if c is None:
        return None
    return max(0.0, (lon - c) * geo.nm_per_deg_lon(lat))


def _nearest(lat: float, lon: float, coastal_only: bool = False):
    landmarks, _ = _load()
    best, best_score, best_d = None, None, None
    for lm in landmarks:
        if coastal_only and not lm.coastal:
            continue
        d = geo.haversine_nm(lm.lat, lm.lon, lat, lon)
        if coastal_only:
            # Offshore, people say "2 nm off Surfers": the beach the aircraft
            # is abeam of, not whichever is nearest as the crow flies.
            score = abs(lat - lm.lat) * 60.0 / max(lm.weight, 0.1) + 0.15 * d
        else:
            # Weight favours a well-known place over a hamlet at similar
            # range, but never one much further away.
            score = d / max(lm.weight, 0.1)
        if best_score is None or score < best_score:
            best, best_score, best_d = lm, score, d
    return best, best_d


def describe(lat: Optional[float], lon: Optional[float]) -> dict:
    """{'text', 'short', 'landmark', 'dist_nm', 'bearing', 'offshore_nm'}.

    `text` reads naturally in a sentence ("2 nm off Surfers Paradise",
    "over Nerang", "6 nm SW of Beaudesert"); `short` is for a table cell.
    """
    empty = {"text": "", "short": "", "landmark": "", "dist_nm": None,
             "bearing": None, "offshore_nm": None}
    if lat is None or lon is None:
        return empty
    off = offshore_nm(lat, lon)
    over_water = off is not None and off >= 0.5
    lm, d = _nearest(lat, lon, coastal_only=over_water)
    if lm is None:
        lm, d = _nearest(lat, lon)
    if lm is None:
        return dict(empty, offshore_nm=off)
    brg = geo.bearing_deg(lm.lat, lm.lon, lat, lon)
    cp = geo.compass_point(brg)
    if over_water:
        abeam = abs(lat - lm.lat) * 60.0 <= 2.5
        if not abeam:
            text = f"{d:.0f} nm {cp} of {lm.name}, over water"
            short = f"{d:.0f}nm {cp} {lm.name}"
        elif off < 1.0:
            text = f"just off {lm.name}"
            short = f"off {lm.name}"
        else:
            text = f"{off:.0f} nm off {lm.name}"
            short = f"{off:.0f}nm off {lm.name}"
    elif d < 1.2:
        text = f"over {lm.name}"
        short = lm.name
    else:
        text = f"{d:.0f} nm {cp} of {lm.name}"
        short = f"{d:.0f}nm {cp} {lm.name}"
    return {"text": text, "short": short, "landmark": lm.name, "dist_nm": d,
            "bearing": brg, "offshore_nm": off}


def project(lat: float, lon: float, track_deg: float, gs_kt: float, minutes: float) -> tuple:
    """Dead-reckoned position after `minutes` along a straight track."""
    return geo.destination_point(lat, lon, track_deg, gs_kt * minutes / 60.0)


def vertical(baro_rate) -> tuple:
    """('climbing'|'descending'|'level'|'', arrow)."""
    if baro_rate is None:
        return "", ""
    if baro_rate >= _LEVEL_FPM:
        return "climbing", "↑"
    if baro_rate <= -_LEVEL_FPM:
        return "descending", "↓"
    return "level", "→"


def status(row: dict) -> str:
    """Movement relative to home: inbound / outbound / crossing / ground / ''."""
    if row.get("on_ground"):
        return "ground"
    gs = row.get("gs_kt")
    if gs is not None and gs < 30:
        return "slow"
    closing = row.get("closing_kt")
    if closing is None:
        return ""
    if closing >= _MOVING_KT:
        return "inbound"
    if closing <= -_MOVING_KT:
        return "outbound"
    return "crossing"


STATUS_LABEL = {
    "ground": "On the ground",
    "slow": "Slow / hovering",
    "inbound": "Inbound",
    "outbound": "Outbound",
    "crossing": "Crossing / manoeuvring",
}


def summarise(row: dict, home_icao: str = "", lookahead_min: float = 3.0) -> dict:
    """Everything a card or dashboard needs to say where an aircraft is.

    Returns:
      where     "2 nm off Surfers Paradise"
      where_short
      alt       "1,050 ft ↓" / "on the ground"
      motion    "240 kt · heading S (182°) · descending"
      status    inbound / outbound / crossing / ground / slow / ''
      status_text "Inbound to YBCG · 9 nm NNW · closing 230 kt · ETA ~3 min"
      next      "in 3 min: ~off Coolangatta" ('' when not moving or unknown)
      next_where
    """
    home_icao = home_icao or config.ADSB_HOME_ICAO
    lat, lon = row.get("lat"), row.get("lon")
    where = describe(lat, lon)
    vword, arrow = vertical(row.get("baro_rate"))

    if row.get("on_ground"):
        alt = "on the ground"
    elif row.get("alt_ft") is not None:
        alt = f"{row['alt_ft']:,} ft" + (f" {arrow}" if arrow and arrow != "→" else "")
    else:
        alt = ""

    motion = []
    gs = row.get("gs_kt")
    if gs:
        motion.append(f"{gs:.0f} kt")
    trk = row.get("track_deg")
    if trk is not None and (gs or 0) >= 30:
        motion.append(f"heading {geo.compass_point(trk)} ({trk:.0f}°)")
    if vword and vword != "level" and not row.get("on_ground"):
        rate = abs(int(row.get("baro_rate") or 0))
        motion.append(f"{vword} {rate:,} fpm")

    st = status(row)
    status_bits = []
    dist, brg = row.get("dist_nm"), row.get("bearing")
    if st in ("inbound", "outbound"):
        status_bits.append(f"{STATUS_LABEL[st]} {'to' if st == 'inbound' else 'from'} {home_icao}")
    elif st:
        status_bits.append(STATUS_LABEL[st])
    if dist is not None and brg is not None:
        of_home = "" if st in ("inbound", "outbound") else f" of {home_icao}"
        status_bits.append(f"{dist:.0f} nm {geo.compass_point(brg)}{of_home}")
    closing = row.get("closing_kt")
    if st == "inbound" and closing:
        status_bits.append(f"closing {closing:.0f} kt")
        eta = row.get("eta_sec")
        if eta:
            status_bits.append(f"ETA ~{max(1, round(eta / 60))} min")

    nxt, nxt_where = "", ""
    if (lat is not None and lon is not None and trk is not None
            and gs and gs >= 60 and not row.get("on_ground")):
        plat, plon = project(lat, lon, trk, gs, lookahead_min)
        p = describe(plat, plon)
        if p["text"] and p["landmark"] != where["landmark"]:
            nxt_where = p["text"]
            nxt = f"in {lookahead_min:.0f} min: ~{p['text']}"

    return {
        "where": where["text"],
        "where_short": where["short"],
        "offshore_nm": where["offshore_nm"],
        "alt": alt,
        "motion": " · ".join(motion),
        "status": st,
        "status_text": " · ".join(status_bits),
        "next": nxt,
        "next_where": nxt_where,
    }

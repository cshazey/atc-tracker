"""Offline checks for geo_context.py (plain-English aircraft positions).

    python3 test_geo_context.py
"""

from __future__ import annotations

import sys

import geo_context as G

failures: list = []


def check(label: str, got, want) -> None:
    if got == want:
        print(f"  ok    {label}")
    else:
        print(f"  FAIL  {label}\n          got  {got!r}\n          want {want!r}")
        failures.append(label)


print("Where is it?")
check("beach-front", G.describe(-28.00, 153.45)["text"], "just off Surfers Paradise")
check("offshore names the beach it is abeam of", G.describe(-28.00, 153.55)["text"], "6 nm off Surfers Paradise")
check("well offshore of Byron", G.describe(-28.64, 153.85)["text"], "11 nm off Byron Bay")
check("inland town", G.describe(-28.00, 153.33)["text"], "over Nerang")
check("hinterland", G.describe(-27.95, 153.20)["text"], "over Mount Tamborine")
check("airport", G.describe(-28.16, 153.51)["text"], "over Gold Coast Airport")
check("no position", G.describe(None, None)["text"], "")
off = G.offshore_nm(-28.00, 153.55)
check("offshore distance positive at sea", off is not None and off > 4, True)
check("onshore is not offshore", (G.offshore_nm(-28.0, 153.33) or 0) <= 0, True)

print("Inbound / outbound")
base = {"lat": -27.9, "lon": 153.45, "alt_ft": 3000, "gs_kt": 300, "track_deg": 180,
        "baro_rate": -800, "on_ground": False, "dist_nm": 10.0, "bearing": 340.0}
check("closing fast → inbound", G.status(dict(base, closing_kt=230)), "inbound")
check("opening fast → outbound", G.status(dict(base, closing_kt=-200)), "outbound")
check("small closing → crossing", G.status(dict(base, closing_kt=5)), "crossing")
check("ground", G.status({"on_ground": True}), "ground")
check("hovering helicopter", G.status(dict(base, gs_kt=10, closing_kt=0)), "slow")

s = G.summarise(dict(base, closing_kt=230, eta_sec=180), home_icao="YBCG")
check("status text reads naturally", s["status_text"],
      "Inbound to YBCG · 10 nm NNW · closing 230 kt · ETA ~3 min")
check("altitude with trend arrow", s["alt"].startswith("3,000 ft"), True)
check("motion", s["motion"].startswith("300 kt · heading S (180°) · descending 800 fpm"), True)
check("three-minute projection", s["next"].startswith("in 3 min"), True)
s = G.summarise(dict(base, closing_kt=-200), home_icao="YBCG")
check("outbound text has no 'of YBCG' repeat", s["status_text"], "Outbound from YBCG · 10 nm NNW")
s = G.summarise(dict(base, closing_kt=0), home_icao="YBCG")
check("crossing says where relative to home", s["status_text"], "Crossing / manoeuvring · 10 nm NNW of YBCG")

lat, lon = G.project(-28.0, 153.5, 180, 300, 3)
check("project 300 kt south for 3 min ≈ 15 nm", round((-28.0 - lat) * 60), 15)

print()
if failures:
    print(f"FAILED — {len(failures)} check(s)")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("✅ all geo-context checks passed")

"""Offline checks for transcript_fixes.py (Australian-accent repairs).

Every "got" below is a real line from this tracker's logs. The point of the
negative cases is that the fixes only fire inside a callsign run: English
words that happen to look like a misheard letter must survive untouched.

    python3 test_transcript_fixes.py
"""

from __future__ import annotations

import sys

import transcript_fixes as F

failures: list = []


def check(label: str, got, want) -> None:
    if got == want:
        print(f"  ok    {label}")
    else:
        print(f"  FAIL  {label}\n          got  {got!r}\n          want {want!r}")
        failures.append(label)


print("Phonetic alphabet — repaired inside callsign runs")
check("Kelo -> Kilo", F.apply("Yankee Kelo Whiskey, clear visual approach"),
      "Yankee Kilo Whiskey, clear visual approach")
check("Killo after comma", F.apply("Yankee, Killo with the tower"),
      "Yankee, Kilo with the tower")
check("Julia -> Juliet", F.apply("Victor Julia Charlie, check"), "Victor Juliet Charlie, check")
check("Tanger -> Tango", F.apply("this is Tanger Victor Juliet"), "this is Tango Victor Juliet")
check("Papar + Golt", F.apply("Brisbane Centre, Kilo, Golt, Papar."),
      "Brisbane Centre, Kilo, Golf, Papa.")
check("Foxhot", F.apply("Tango Foxhot Whiskey two thousand"), "Tango Foxtrot Whiskey two thousand")
check("two misheard in a row", F.apply("Yankee Kelo Julia Whiskey"), "Yankee Kilo Juliet Whiskey")
check("Gold before a letter is Golf", F.apply("Gold Whiskey Tango, assigned heading"),
      "Golf Whiskey Tango, assigned heading")
check("X-rays plural", F.apply("Sierra Whiskey X-rays at five hundred"),
      "Sierra Whiskey X-ray at five hundred")

print("\nPhonetic alphabet — left alone outside callsigns")
check("Gold Coast untouched", F.apply("contact Gold Coast Tower one one eight decimal seven"),
      "contact Gold Coast Tower one one eight decimal seven")
check("Yankee Gold Coast untouched", F.apply("Yankee, Gold Coast Tower"),
      "Yankee, Gold Coast Tower")
check("weak word needs both sides", F.apply("Alpha data link is down"), "Alpha data link is down")
check("weak word with both sides", F.apply("Yankee data Charlie, squawk"), "Yankee Delta Charlie, squawk")
check("vector to final untouched", F.apply("expect vectors to final, Victor heading"),
      "expect vectors to final, Victor heading")
check("sentence break stops a run", F.apply("cleared to land Kilo. Julia said hello"),
      "cleared to land Kilo. Julia said hello")
check("make stays make", F.apply("I'll make uniform"), "I'll make uniform")
check("plain sentence untouched", F.apply("Thank you, good day"), "Thank you, good day")
check("empty", F.apply(""), "")

print("\nPlace names")
check("Corpus Point", F.apply("approaching Corpus Point, one thousand"),
      "approaching Porpoise Point, one thousand")
check("Purpose Point", F.apply("over Purpose Point"), "over Porpoise Point")
check("Archfield", F.apply("Swing 8340 at Archfield"), "Swing 8340 at Archerfield")
check("Seawell grass", F.apply("airborne over the Seawell grass"),
      "airborne over the Seaworld grass")
check("Seawall grass", F.apply("airborne over Seawall grass at 500"),
      "airborne over Seaworld grass at 500")
check("seawall alone untouched", F.apply("along the seawall"), "along the seawall")
check("Gulf Coast -> Gold Coast", F.apply("Gulf Coast one thousand five hundred"),
      "Gold Coast one thousand five hundred")
check("Alpha, Gulf Coast is not Golf", F.apply("Alpha, Gulf Coast three"),
      "Alpha, Gold Coast three")
check("Jumping Pin", F.apply("abeam Jumping Pin"), "abeam Jumpinpin")
check("camera left alone", F.apply("follow the camera"), "follow the camera")

print()
if failures:
    print(f"FAILED — {len(failures)} check(s)")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("✅ all transcript-fix checks passed")

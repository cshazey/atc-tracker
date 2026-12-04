"""Context-aware fixes for the ways Whisper mishears Australian ATC.

ATC_CORRECTIONS in config.py are blunt regexes. These are not: a misheard
phonetic-alphabet word is only repaired when it sits next to another
phonetic-alphabet word, because that is the one context where "Kelo",
"Julia" or "Gulf" can only have meant Kilo, Juliet and Golf.

Every variant below was observed in this tracker's own transcript logs
(Oct-Dec 2026, ~40k calls) — "Yankee Kelo Whiskey", "Victor Julia Charlie",
"Tanger Victor Juliet", "Kilo, Golt, Papar". The Australian vowel shifts are
consistent ("Kilo" → kelo/kila/kielo, "Tango" → tanger/tanga), which is
exactly why a small, evidence-based table works better than fuzzy matching:
fuzzy matching would also turn "make" into Mike and "car" into Oscar.

Two strengths of variant:

  STRONG — not English words ("kelo", "foxrot", "papar"). One phonetic
           neighbour is enough.
  WEAK   — real English words ("data", "vector", "victory"). They need a
           phonetic word on BOTH sides, so "data link" and "vector to final"
           are never touched while "Yankee data Charlie" is.

"Gold" is its own case: it is a strong variant of Golf except in
"Gold Coast", which is the most common place name on these feeds.

Place names are fixed by a separate table of whole-phrase patterns, again
taken from real mishearings ("Corpus Point" → Porpoise Point, 79 times).

raw_text in the transcript CSV keeps Whisper's own output, so nothing here
is destructive: a bad rule can be found and backed out against the logs.
"""

from __future__ import annotations

import re

NATO = {
    "alpha": "Alpha", "alfa": "Alpha", "bravo": "Bravo", "charlie": "Charlie",
    "delta": "Delta", "echo": "Echo", "foxtrot": "Foxtrot", "golf": "Golf",
    "hotel": "Hotel", "india": "India", "juliet": "Juliet", "juliett": "Juliet",
    "kilo": "Kilo", "lima": "Lima", "mike": "Mike", "november": "November",
    "oscar": "Oscar", "papa": "Papa", "quebec": "Quebec", "romeo": "Romeo",
    "sierra": "Sierra", "tango": "Tango", "uniform": "Uniform", "victor": "Victor",
    "whiskey": "Whiskey", "whisky": "Whiskey", "x-ray": "X-ray", "xray": "X-ray",
    "yankee": "Yankee", "zulu": "Zulu",
}

# Not English words: one phonetic neighbour is enough.
STRONG = {
    # Kilo
    "kelo": "Kilo", "kila": "Kilo", "kielo": "Kilo", "killo": "Kilo", "kello": "Kilo",
    "keelo": "Kilo", "gilo": "Kilo", "cilo": "Kilo", "hilo": "Kilo", "kylo": "Kilo",
    # Juliet
    "julia": "Juliet", "julie": "Juliet", "julian": "Juliet", "julius": "Juliet",
    "julio": "Juliet", "juliette": "Juliet",
    # Tango
    "tanger": "Tango", "sango": "Tango", "tanga": "Tango", "dango": "Tango",
    "tingo": "Tango", "tangoe": "Tango",
    # Foxtrot
    "foxhot": "Foxtrot", "foxrot": "Foxtrot", "foxtrop": "Foxtrot", "foxtrott": "Foxtrot",
    # Lima
    "luma": "Lima", "lema": "Lima", "nima": "Lima", "leema": "Lima",
    # Zulu
    "zula": "Zulu", "dulu": "Zulu", "zoolu": "Zulu",
    # Papa
    "papar": "Papa", "papua": "Papa", "pappa": "Papa",
    # Romeo
    "rameo": "Romeo", "romio": "Romeo",
    # Uniform
    "unifor": "Uniform", "uniforne": "Uniform", "uniforme": "Uniform",
    # Charlie / Echo / Sierra / Delta / India / Golf / X-ray / Yankee / Oscar
    "charly": "Charlie", "charley": "Charlie", "ecco": "Echo", "eko": "Echo",
    "sera": "Sierra", "siera": "Sierra", "dolda": "Delta", "indy": "India",
    "gulf": "Golf", "golt": "Golf", "x-rays": "X-ray", "xrays": "X-ray",
    "yankees": "Yankee", "yanky": "Yankee", "oscars": "Oscar", "whiskeys": "Whiskey",
}

# English words: need a phonetic word on both sides.
WEAK = {
    "data": "Delta", "vector": "Victor", "victory": "Victor", "doctor": "Victor",
    "tangle": "Tango", "limo": "Lima", "lama": "Lima", "uniformed": "Uniform",
    "charlie's": "Charlie", "indian": "India", "kill": "Kilo", "total": "Hotel",
}

_TOKEN = re.compile(r"[A-Za-z][A-Za-z'\-]*")


def _phonetic(word: str) -> bool:
    return word.lower() in NATO


def fix_phonetic(text: str) -> str:
    """Repair misheard phonetic-alphabet words inside callsign runs."""
    if not text:
        return text
    tokens = list(_TOKEN.finditer(text))
    if len(tokens) < 2:
        return text
    words = [m.group(0) for m in tokens]
    lower = [w.lower() for w in words]
    # Two passes, so a run like "Kelo Julia Whiskey" (two misheard words in a
    # row) is repaired from the anchor outwards.
    fixed = list(words)
    known = [_phonetic(w) for w in lower]
    for _ in range(2):
        changed = False
        for i, w in enumerate(lower):
            if known[i]:
                continue
            left = i > 0 and known[i - 1]
            right = i + 1 < len(lower) and known[i + 1]
            # Only adjacent if nothing but spaces/commas/hyphens separate them,
            # so a sentence break ("…Kilo. Data link…") stays a break.
            if left and not _joined(text, tokens[i - 1], tokens[i]):
                left = False
            if right and not _joined(text, tokens[i], tokens[i + 1]):
                right = False
            repl = None
            if w == "gold":
                nxt = lower[i + 1] if i + 1 < len(lower) else ""
                if nxt != "coast" and (left or right):
                    repl = "Golf"
            elif w in STRONG and (left or right):
                repl = STRONG[w]
            elif w in WEAK and left and right:
                repl = WEAK[w]
            if repl:
                fixed[i] = repl
                known[i] = True
                changed = True
        if not changed:
            break
    if fixed == words:
        return text
    out, last = [], 0
    for m, new in zip(tokens, fixed):
        out.append(text[last:m.start()])
        out.append(new if new != m.group(0) else m.group(0))
        last = m.end()
    out.append(text[last:])
    return "".join(out)


def _joined(text: str, a, b) -> bool:
    gap = text[a.end():b.start()]
    return len(gap) <= 3 and not any(c in gap for c in ".?!;:")


# Whole-phrase place-name repairs. Each pattern is case-insensitive and
# anchored on word boundaries. Keep them specific — "camera" is often
# Coomera but just as often a camera, so it is not here.
PLACES = [
    # 164 "Gulf Coast" against 12,491 "Gold Coast" in the logs.
    (r"\b(?:gulf|golf|goal|cold)\s+coast\b", "Gold Coast"),
    (r"\b(?:corpus|porpus|torpus|porpois|portbors|torbots|porpoises|portus|purpose)\s+point\b",
     "Porpoise Point"),
    (r"\barch(?:ery)?field\b", "Archerfield"),
    (r"\bjumping\s+pin\b", "Jumpinpin"),
    (r"\b(?:seawell|sea\s+well|seaworth|seawood|sea\s+word)\b", "Seaworld"),
    (r"\b(?:seawall|seaward)(?=,?\s+(?:grass|craft|helicopter|helipad))", "Seaworld"),
    (r"\bnarang\b", "Nerang"),
    (r"\btambourine\b", "Tamborine"),
    (r"\bsanctuary\s+code\b", "Sanctuary Cove"),
    (r"\b(?:brompton|bromleton)\b", "Bromelton"),
    (r"\bhasting\s+point\b", "Hastings Point"),
    (r"\b(?:stradbrook|stradrope)\b", "Stradbroke"),
    (r"\bcoolangata\b", "Coolangatta"),
    (r"\bcurrimbin\b", "Currumbin"),
    (r"\bkingscliffe\b", "Kingscliff"),
    (r"\bevan'?s\s+heads\b", "Evans Head"),
]
_PLACES = [(re.compile(p, re.IGNORECASE), r) for p, r in PLACES]


def fix_places(text: str) -> str:
    for pattern, repl in _PLACES:
        text = pattern.sub(repl, text)
    return text


def apply(text: str) -> str:
    """All context-aware fixes, in order. Safe on empty input."""
    if not text:
        return text
    # Places first, so "Gulf Coast" becomes Gold Coast before the phonetic
    # pass could read "Gulf" as Golf.
    return fix_phonetic(fix_places(text))

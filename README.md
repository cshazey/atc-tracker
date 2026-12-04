# ATC Tracker

Real-time speech-to-text transcription of live ATC audio from [LiveATC.net](https://www.liveatc.net), running locally on Apple Silicon via MLX.

Currently monitoring:
- **YBCG** — Brisbane Centre (Gold Coast)
- **YBCG_TWR** — Gold Coast Ground 121.800 / Tower 118.700
- **YSPT** — Southport
- **YBBN** — Brisbane Tower

Detects each radio call via voice activity detection, transcribes it with a local model, records the audio, logs it to the terminal, and forwards every transmission to Discord and/or Telegram (dual-send — both can run at once).

Alerts are two-tier: **emergency** terms (MAYDAY, PAN PAN, declared emergencies, 7700/7600, squawk 7500) ping `@here` in `#alerts`; **interest** terms (military callsigns and types, RESTRICTED, COASTAL) post to `#alerts` without a ping. Both are highlighted in red in the terminal.

Restricted areas **R609 and R638A/B/C (Evans Head)** are watched via NAIPS from 07:00 to 19:00. `@here` alerts go out the moment an activation is **published** (not just when it starts), when it changes or is cancelled, 30 minutes before it starts, when it activates and when it ends; the pinned board turns orange with *ACTIVE TODAY 11:30–13:45 · starts in 2 h*. Type `status` in the channel for all of them. See DISCORD.md.

**ATC Ops**, a web app you can add to your phone's home screen, puts it all on one screen: a live map, the aircraft of interest in plain English (*"2 nm off Surfers Paradise · 3,500 ft ↓ · inbound to YBCG · ETA ~3 min"*) with each one's sortie timeline, a searchable radio feed, an alert feed, and the restricted areas, plus push notifications you choose per device. See [ATC Ops web app](#atc-ops-web-app).

Every transcript is also checked against a [scraped register of ADF callsigns](#military-callsign-detection), so "Falcon one one" is flagged as a 6 SQN Growler without anyone having to add FALCON to a keyword list.

---

## Requirements

- macOS on Apple Silicon (M1/M2/M3/M4)
- Python 3.10+

---

## Setup

### 1. Configure credentials

Copy `.env.example` to `.env` and fill in your details:

```bash
cp .env.example .env
```

Then open `.env` and set:

```
TELEGRAM_BOT_TOKEN=123456789:ABCdef...
TELEGRAM_CHAT_ID=987654321

DISCORD_BOT_TOKEN=...
DISCORD_ALERTS_CHANNEL_ID=...
DISCORD_COMMANDS_CHANNEL_ID=...
DISCORD_CHANNEL_YBCG=...
DISCORD_CHANNEL_YSPT=...
DISCORD_CHANNEL_YBBN=...

HUGGINGFACE_TOKEN=hf_...
```

**HuggingFace token** is required to download the Whisper model. Get a free one at [huggingface.co/settings/tokens](https://huggingface.co/settings/tokens) (read-only access is enough).

> Telegram and Discord are both optional — the tracker logs to terminal without either. See [Telegram setup](#telegram-setup) and [Discord setup](#discord-setup) below.

### 2. Run

**Double-click `run.command`** in Finder — Terminal opens and it starts automatically.

Or from the command line:

```bash
bash run.command
```

On **first run** it creates a virtual environment and installs all dependencies automatically. After that it starts immediately.

---

## Terminal output

```
──────────────── ATC Tracker ────────────────
Model   : mlx-community/whisper-large-v3-turbo  [whisper]
Keywords: ON    Telegram: OFF  (press T to enable)
Discord : ON  (see #commands for commands)
──────────────────────────────────────────────
 [1] YBCG  Brisbane Centre   ON
 [2] YSPT  Southport         ON
 [3] YBBN  Brisbane Tower    ON
──────────────────────────────────────────────
[10:42:31] YBCG Brisbane Centre    │ Connected  https://s1-fmt2.liveatc.net/ybcg3_centre
[10:42:31] YSPT Southport          │ Connected  https://s1-bos.liveatc.net/yspt2
[10:42:38] YBCG Brisbane Centre  (3.2s) │ Golf Bravo Charlie cleared runway two eight
[10:43:01] YSPT Southport        (2.8s) │ Southport traffic, Cessna one seven two, final runway one four
[10:43:15] YBCG Brisbane Centre  (4.1s) │ MAYDAY MAYDAY MAYDAY Sunstate 654 engine failure
[10:44:01] YBCG Brisbane Centre  (2.6s) │ Hornet formation track RESTRICTED area seven delta
```

Keywords appear in **bold red** inline. All transmissions are always logged — keyword highlighting is cosmetic only.

---

## Controls

| Key | Action |
|-----|--------|
| `1` / `2` / `3` … | Mute or unmute that station (shown in startup list) |
| `K` | Toggle keyword highlighting on/off (does not affect Telegram) |
| `T` | Toggle Telegram sending on/off |
| `P` | Pause/resume transcription & forwarding |
| `Q` or `Ctrl+C` | Quit |

Muting a station keeps the stream connected but discards transcriptions and skips Telegram/Discord for that feed. Unmuting resumes immediately — no reconnect needed.

**Telegram starts disabled by default** even when `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` are configured — press `T` to turn it on for the session. This also stops the tracker from polling Telegram at all while off, so a flaky Telegram connection can't spam the terminal with timeout warnings when you don't need it. Discord is unaffected by this toggle.

---

## Options

Pass flags after `atc_tracker.py` by editing the last line of `run.command`, or run directly:

```bash
venv/bin/python atc_tracker.py --stations YBCG YSPT   # start with only these stations active
venv/bin/python atc_tracker.py --stt parakeet         # use the Parakeet backend instead of Whisper
venv/bin/python atc_tracker.py --model mlx-community/whisper-tiny-mlx  # faster, less accurate
venv/bin/python atc_tracker.py --no-keywords          # start with highlighting off
venv/bin/python atc_tracker.py --no-recording         # don't save transmission audio
venv/bin/python atc_tracker.py --calibrate YBCG       # print live RMS values for YBCG
venv/bin/python atc_tracker.py --no-military          # disable military callsign detection
venv/bin/python atc_tracker.py --refresh-callsigns    # re-scrape the ADF callsign list and exit
```

---

## Speech-to-text backends

Two local backends ship, both running entirely on-device:

| Backend | Model | Notes |
|---|---|---|
| `whisper` (default) | `mlx-community/whisper-large-v3-turbo` | Accepts a text prompt, which keeps ATC numbers spelled out ("one seven two"). |
| `parakeet` | `mlx-community/parakeet-tdt-0.6b-v3` | NVIDIA Parakeet TDT. A transducer — reads the audio once rather than decoding token-by-token. Having no text prompt, it cannot echo one. |

Select with `--stt` or `STT_BACKEND` in `.env`.

**Which one is better for your feeds is an empirical question.** General-purpose WER leaderboards don't predict which model handles a squelched 8 kHz VHF feed better, so compare them on audio you actually captured:

```bash
venv/bin/python bench_stt.py --out bench.md
```

That runs both backends over everything in `recordings/`, prints transcripts side by side, and reports realtime factor plus how often each backend produced output the quality filters had to reject.

---

## Transcript quality filters

Whisper hallucinates on quiet or noisy audio, and it does so *confidently* — a real prompt-echo loop was measured at `avg_logprob -0.152` (high confidence) with a `compression_ratio` of 14.54. mlx-whisper computes those signals but never rejects on them, so the tracker does:

- **Quality gate** — segments are dropped on `compression_ratio > 2.4`, `avg_logprob < -1.2`, or high `no_speech_prob` paired with a weak logprob.
- **Phrase-repetition filter** — any 1–6 word phrase repeated 4+ times ("turning base, turning base, turning base…").
- **Prompt-echo detector** — output whose 5-grams overlap the station's own prompt by more than half.
- **Filler blocklist** — "Thank you.", "Thanks for watching", and similar subtitle-training artefacts.

**Australian-accent repairs** (`transcript_fixes.py`, `TRANSCRIPT_FIXES_ENABLED=1`). Whisper reliably mishears the phonetic alphabet in an Australian accent: *Kelo*, *Julia*, *Tanger*, *Foxhot*, *Papar*, and "Gulf" or "Gold" for Golf. These are repaired only **inside a callsign run** (next to other phonetic words), so "Yankee Kelo Whiskey" becomes *Kilo* while ordinary English like "the data shows" is left alone. Local place names get the same treatment: *Corpus Point* → Porpoise Point, *Seawell* → Seaworld, *Jumping Pin* → Jumpinpin, *Golf Coast* → Gold Coast. Across 26,000 logged transcripts this changes about 3% of lines and never touches a correct "Gold Coast". The CSV's `raw_text` column always keeps Whisper's own words. `test_transcript_fixes.py` pins the behaviour with real lines from the logs.

Each station has its own short prompt (see `config.py`). **Keep every prompt under 200 tokens.** Whisper's prompt window is 223 tokens and it silently keeps only the *tail* of anything longer — a single 232-token prompt shared across stations once got truncated down to its Southport section, and every station then echoed Southport phraseology into its transcripts. `test_filters.py` asserts the limit:

```bash
venv/bin/python test_filters.py
```

---

## Telegram setup

1. Message `@BotFather` on Telegram → send `/newbot` → copy the token
2. Message `@userinfobot` on Telegram → copy your numeric chat ID
3. Send `/start` to your new bot (so it can message you)
4. Paste both values into `.env`

The tracker sends every transcription to your chat. Keyword matches get a 🔴 prefix:

```
📻 YBCG Brisbane Centre
[10:42:38] Golf Bravo Charlie cleared runway two eight

🔴 [ALERT] YBCG Brisbane Centre
[10:44:01] Hornet formation track RESTRICTED area seven delta

🚨 [EMERGENCY] YBCG Brisbane Centre
[10:43:15] MAYDAY MAYDAY MAYDAY Sunstate 654 engine failure
```

---

## Discord setup

Full walkthrough, permissions, and a per-channel reference are in **[DISCORD.md](DISCORD.md)**. Short version:

1. Create a bot at the [Discord Developer Portal](https://discord.com/developers/applications), copy its token
2. Invite it to your server (OAuth2 → URL Generator → scope `bot`, permissions View Channel / Send Messages / Embed Links / Read Message History — Embed Links is easy to miss and required, since almost every message is an embed)
3. Create one channel per station + `#alerts` + a private `#commands` channel
4. Copy each channel's ID (enable Developer Mode first) and paste everything into `.env`

Each station posts only its own transmissions to its own channel; alerts mirror into `#alerts`; and every command below works from `#commands`, exactly like the Telegram commands — both platforms stay in sync regardless of which one you send a command from.

| Command | Action |
|---|---|
| `/status` | Station states, keyword mode, stream URLs |
| `/health` | Last audio, last TX, reconnect count, queue depth, dropped count per station |
| `/mute YBCG` · `/unmute YBCG` · `/mute all` | Mute or unmute stations |
| `/url YBCG` · `/urls` | Show active stream URLs |
| `/seturl YBCG https://…` · `/reseturl YBCG` | Pin or restore a stream URL |
| `/reconnect YBCG` | Force a station to redial |
| `/vad YBCG` · `/vad YBCG 0.004` | Show or set a station's VAD threshold |
| `/record on` · `/record off` | Toggle transmission audio recording |
| `/keywords on` · `/keywords off` | Toggle keyword highlighting |
| `/pause` · `/resume` | Suspend or restart transcription |
| `/help` | Command list |

Each station channel also carries a **pinned status message** that is edited in place on connect/disconnect, rather than a new pinned message per event (Discord caps a channel at 50 pins).

### Stream connection and LiveATC edge rotation

LiveATC rotates which edge host (`s1-bos`, `s1-fmt2`, …) serves a given mount, so a hardcoded edge URL goes stale without warning. Each station therefore connects through LiveATC's **redirector** — `http://d.liveatc.net/<mount>` — the same address the site's own `.pls` playlists use. It 302s to whichever edge is currently serving the mount, so rotation is handled automatically. If the redirector itself is unreachable, the tracker falls back through the known edge hosts in turn.

A feed that stops delivering audio without closing its socket is caught by a 20-second stall watchdog, and reconnects use exponential backoff with jitter so three feeds that drop together don't retry in lockstep.

You can still pin a URL when you need to:

**While running, via Discord** — send this in `#commands`:

```text
/seturl YBCG https://s1-fmt2.liveatc.net/ybcg3_centre
```

The station reconnects on the new URL and the override is saved to `runtime_config.json` (local-only, git-ignored). Use `/url YBCG` or `/urls` to check, and `/reseturl YBCG` to return to the redirector default.

**Permanently, via `.env`** — set `STREAM_URL_<ICAO>`. Note that a pinned URL, from either route, disables the automatic edge fallback for that station — pinning means you've said which host to use.

---

## Adding stations

Edit `STREAMS` in `config.py` to add more LiveATC feeds:

```python
STREAMS = [
    {
        "icao": "YBCG",
        "name": "Brisbane Centre",
        "mount": "ybcg3_centre",        # LiveATC mount name; the URL is built from this
        "headers": _HEADERS,
        "prompt": _PROMPT_YBCG,         # keep under 200 tokens — see below
        "vad_threshold": 0.003,
    },
    # Add more here...
]
```

Give each new station its own short `prompt` written in that station's phraseology (a tower prompt for a tower feed, CTAF for a CTAF feed). Do **not** reuse one long prompt across stations — that is exactly the bug described under [Transcript quality filters](#transcript-quality-filters).

Each station streams and transcribes independently in its own thread.

If Discord is enabled, also create a channel for the new station and add its ID as `DISCORD_CHANNEL_<ICAO>` in `.env` (e.g. `DISCORD_CHANNEL_YMML=...`) — see [DISCORD.md](DISCORD.md).

---

## Adding keywords

Keywords are tiered in `config.py`. Emergency terms ping `@here` in `#alerts`; interest terms post there silently:

```python
KEYWORDS_EMERGENCY = [
    "MAYDAY",
    "SQUAWK 7700",
    # …
]

KEYWORDS_INTEREST = [
    "HORNET",
    "ROULETTES",
    "RESTRICTED",
    # add display callsigns here…
]
```

Matching is whole-word and case-insensitive. **Avoid bare numbers** — `"18"` and `"500"` used to live in this list and fired on every "runway 18" and "500 feet", which buries the alerts that matter.

---

## Military callsign detection

`military_callsigns.py` keeps a local register of Australian Defence Force callsigns — around 500 of them, scraped from [swld.com.au](https://www.swld.com.au/pages/aus_raaf_callsigns.htm) — and checks every transcript against it. A hit reports the airframe and unit alongside the transmission:

```
[14:22:07] YBCG Brisbane Centre  (4.2s) │ Falcon one one, Brisbane Centre, climb flight level two four zero
                                  🛩 FALCON One One (EA18G GROWLER — 6 SQN AMBERLEY)
```

The register lives in `data/military_callsigns.db` (SQLite, git-ignored) and a background thread re-scrapes the page once a day. `data/military_callsigns_seed.json` is a committed snapshot, loaded automatically when the database is empty, so detection works on a fresh clone and offline. Refresh by hand with `--refresh-callsigns`, or `/military refresh` from Discord.

**Matching is fuzzy, because Whisper has never been trained on these words** and mangles them — "Falcum 11", "Foulcon one one". Three tiers are tried: exact, bounded Levenshtein (budget scales with callsign length), then a Soundex-style consonant skeleton.

**Hits are strong or weak.** A strong hit raises the transmission to the interest tier and posts to `#alerts`. A weak hit — usually a misheard callsign — only annotates the transcript in its own station channel, marked *[possible]*. That split exists because an unguarded search over 500 callsigns fires on roughly one transmission in twenty-five: `starting 53` becomes STARLING, `Water four zero one` becomes WALER, and every `Golf Kilo Delta` becomes DELTA. Four guards get it down to ~1% of transmissions annotated across the historical logs, most of them genuine:

| Guard | What it stops |
|-------|---------------|
| `MILITARY_CALLSIGN_BLOCKLIST` | Phonetic alphabet, formation colours, and civil types spoken with a number — "Dash 8", "King Air 350", "Baron 58" |
| `MILITARY_CALLSIGN_AMBIGUOUS` | Callsigns that are everyday words (TIGER, REACH, STORM): exact match only, and no alert without military context |
| `data/english_lookalikes.txt` | English words within reach of a callsign are never fuzzy-matched |
| Flight-number rule | An everyday-word callsign must be followed by a number — real traffic says "Falcon one one", not "Falcon" |

**Formation memory.** Formations often go by the bare callsign once the controller has introduced them: "Carbine, a formation of two F-18s…" then "Carbine, Brisbane Centre", "Carbine traffic twelve o'clock". CARBINE is also an English word, so those later calls used to be dropped. Now, for `MILITARY_STICKY_SEC` (90 minutes) after a callsign is a strong hit, a transmission that *opens* with that callsign is strong too. Mid-sentence mentions still need the usual evidence, so "final for Marina Mirage" stays quiet. Fast-jet words ("F-18s", "Super Hornet", "fighters", "low jet route") count as military context.

Tuning and inspection:

```bash
venv/bin/python military_callsigns.py match "falcum one one, request descent"  # try the matcher
venv/bin/python military_callsigns.py dump --limit 20                          # what's stored
venv/bin/python military_callsigns.py stats                                    # count, last scrape
venv/bin/python military_callsigns.py refresh --force                          # re-scrape now
venv/bin/python military_callsigns.py build-lookalikes                         # after editing thresholds
venv/bin/python test_military.py                                               # regression suite
```

Add a callsign the source page hasn't listed yet — a visiting display team, say — via `MILITARY_EXTRA_CALLSIGNS` in `config.py`. Set `MILITARY_ALERT_ON_FUZZY = True` if you would rather have every near-miss alert; expect roughly one false alert per 100 transmissions. Disable the feature entirely with `MILITARY_DETECTION_ENABLED=0`, `--no-military`, or `/military off`.

A scrape that returns fewer than `MILITARY_MIN_SCRAPE_ROWS` (300) rows is treated as a layout change on the source site and discarded, so the existing register survives the page being restyled or taken down.

---

## Live ADS-B tracking

The audio side tells you what is being *said*. This tells you what is actually in the air — including the aircraft that are saying nothing. It watches a 75 NM radius around Gold Coast Airport, works out which contacts are military, emergency-service or otherwise notable, and posts to Discord: transponders coming on and going off, entries into named airspace zones, YBCG arrivals and departures, and emergency squawks.

Data comes from [adsb.fi](https://adsb.fi) — free, no API key, no signup — with [adsb.lol](https://api.adsb.lol) as automatic failover. **adsb.fi is licensed for personal, non-commercial use and requires attribution**, which appears on the pinned board and in every alert. The published limit is 1 request/second; this polls once every 10 seconds, and a single lock covers every request path including on-demand `/track` lookups, so nothing can burst past it.

### Setup

Create the Discord channels, put their IDs in `.env`, and restart:

```bash
DISCORD_CHANNEL_MILITARY=      # #mil-tracker
DISCORD_CHANNEL_FLIGHTS=       # #gc-flights
DISCORD_CHANNEL_AIRSPACE=      # #airspace-watch (falls back to #alerts)
```

Before pointing it at a real channel, see what it would actually post:

```bash
venv/bin/python adsb_tracker.py --once
```

That prints the current classified picture and sends nothing. `--dry-run` runs the full poll loop and prints the messages it *would* post — worth leaving for ten minutes during a busy period to check the alert volume suits you.

### Why the classifier is not just "is it flagged military"

The feed carries a military flag (`dbFlags`). Relying on it alone does not work here. Sampled live over the Gold Coast during the August 2026 Pacific Airshow, a 250 NM sweep found exactly **one** flagged aircraft, 150 NM inland — while the offshore display area held a P-40 Kittyhawk, an L-39 Albatros, a Jet Provost, and an aircraft with no registration and no type in any database, doing 242 knots at 1,200 feet. None of them were flagged. Ex-military types over the Gold Coast are overwhelmingly civil-registered warbirds.

So several weak signals are combined instead, with confidence as a noisy-OR:

| Signal | Weight |
|---|---|
| Feed's military flag | 1.00 |
| On your `/watch` list | 1.00 |
| ADF or allied hex block (`7CF800`–`7CFAFF` is the ADF) | 0.90 |
| Callsign prefix in the ADF register (`TROJ23` → TROJAN) | 0.80 |
| Military-only ICAO type (F35, C17, C130, P8, PC21…) | 0.70 |
| Warbird type (L39, JPRO, P40, SPIT, T6…) | 0.55 |
| Registered operator matches a warbird/defence keyword | 0.45 |
| Unidentified aircraft manoeuvring low inside an `anon_signal` zone | 0.40 |

Emergency-service and government aircraft (police, rescue, medevac, border force) are a separate axis: they are matched by operator name and callsign prefix (`special_role` in `data/adsb_types.json`), contribute no military confidence, and carry the `special` role that airspace zones can alert on.

Two mediocre signals therefore outrank one. Every alert carries the reasons it fired, so a bad rule is visible in the message rather than something to go hunting for in the code. The type and operator lists live in `data/adsb_types.json` and the hex ranges in `data/adsb_hex_blocks.json` — both are re-read when their modification time changes, so you can add a type mid-event without restarting.

Callsign resolution reuses the ADF register that already backs transcript detection, via its ATC-ID-prefix column: `BLKT10` → BLACKCAT (P-8A), `ADDR11` → ADDER (F-35, 3SQN Williamtown). That lookup is exact-only, deliberately unlike the fuzzy transcript matcher — an ADS-B callsign arrives as exact text, so tolerance there would be pure false-positive surface.

### Not alerting on nothing

The hard part is not fetching data, it is staying quiet. Aircraft flying low over water sit at the edge of ground-receiver coverage and drop in and out of the feed constantly — and they are exactly the aircraft you most want to hear about. A naive "was here, now gone" alert would fire every twenty seconds.

Presence is therefore a four-state machine:

```
(untracked) --first report--> SEEDING --2 consecutive polls--> LIVE
                                                                | absent >45s
                    +---- any report (silent) -----------> FADING
                    |                                           | absent >120s
                    +---------------------------------------> LOST
```

**Alerts fire on exactly two transitions: `SEEDING→LIVE` and `FADING→LOST`.** The intermediate ones are silent, so a flickering target oscillates between LIVE and FADING and says nothing, while a real transponder shutdown walks all the way to LOST and reports once. `test_adsb.py` pins this down: an aircraft alternating present/absent every single poll for five minutes must emit zero events.

The same idea runs through the rest. Each airspace zone uses a Schmitt trigger — you are "in" at the boundary but only "out" 0.5 NM beyond it — so orbiting the edge cannot chatter. Phase changes need two consecutive confirmations. A loss above 5,000 ft is reported as "transponder off" and below it as the softer "signal lost", because low-level coverage over water genuinely is unreliable and the alert should not claim more than it knows. Alert history lives in `data/adsb_state.db`, so restarting mid-event does not replay everything you have already been told.

Turn the volume down further with `ADSB_QUIET_HOURS`, `ADSB_CIVIL_REPORTING=mil_only`, or by raising `ADSB_LOST_SEC`. Disable entirely with `ADSB_ENABLED=0`, `--no-adsb`, or `/adsb off`.

### Live cards: one message per sortie

Each military or notable aircraft (or formation) in `#mil-tracker` gets **one card**, edited in place as it moves (edits don't notify). The card says:

> **SIC · L-39 Albatros**  📍 **2 nm off Surfers Paradise** · 3,500 ft ↓
> ↗️ 280 kt · heading S (180°) · descending 800 fpm
> 🧭 Inbound to YBCG · 7 nm NNW · closing 274 kt · ETA ~2 min
> ⏩ in 3 min: ~off Coolangatta
> **Timeline** 11:02 📡 first tracked · 8 nm off Main Beach · 11:04 🎯 entered Gold Coast CTR · 11:06 🧭 now inbound · 11:07 📻 heard on YBCG_TWR · 11:15 🧭 now outbound
> [Live map](#) · [globe.adsbexchange.com](#)

Zone entries and exits, predicted entries, inbound and departure calls, the turn from inbound to outbound, and radio mentions all go **on the card's timeline** instead of each being a separate post. That turned the eleven messages VH-SIC produced on 4 Dec 2026 into one. The first zone entry of a sortie still alerts `#airspace-watch`, and later ones within 20 minutes only go on the card. Emergencies always post.

When a card has **news** (inbound, outbound, landed, heard on the radio, back in range) and other messages have pushed it up the channel, it is **re-posted at the bottom and the old copy deleted**. Live aircraft stay at the bottom, finished sorties sit above (greyed, *out of range*), and the re-post is the one notification you get. That happens at most once per card every 2 minutes (`ADSB_CARD_BUMP_MIN_SEC`).

### Commands

`/air` what is airborne · `/mil` military and probable military only · `/track VH-SIC` detail on one aircraft, falling back to a live lookup if it is out of range · `/watch` and `/unwatch` · `/adsb` poller health. Zone, radio and digest commands are under [Airspace watch](#airspace-watch).

> Note: `/mil` now means "what military is airborne". The callsign register is `/military`, which is otherwise unchanged.

### Airspace watch

The radio and the ADS-B picture meet here, in one channel: `#airspace-watch` (`DISCORD_CHANNEL_AIRSPACE`, falling back to `#alerts`).

**Zones.** `data/airspace_zones.json` defines named volumes, each with its own floor, ceiling, hysteresis, dwell, colour and — the important part — the aircraft *roles* that alert on entry:

| Zone | Default triggers |
|---|---|
| Gold Coast CTR (10 nm, SFC–4,500 ft) | every role |
| Gold Coast coastal corridor (Southport Spit to Point Danger, below 2,000 ft) | every role; an unidentified fast mover here is itself suspicious |
| Gold Coast area (30 nm, below FL180) | military, watchlist, emergency |
| RAAF Amberley | watchlist, emergency, emergency services, notable types |
| Evans Head weapons range | military, probable, watchlist, emergency, notable |
| Brisbane / Archerfield CTRs | off by default |

Roles are `military`, `probable`, `watch`, `emergency`, `special` (police/rescue/medevac/government), `notable` (warbird and aerobatic types) and `anon_fast`. Occupancy is tracked for every aircraft; only the roles a zone lists raise an alert. **The shapes are approximations for situational awareness, not for navigation** — check them against the current AIP/VNC and edit the file; it is re-read live. An old `.env` that still sets `ADSB_BOX_BBOX`/`ADSB_BOX_POLYGON` gets that box as a zone called `custom`.

**Predicted entry.** Every flagged track is dead-reckoned forward along its ground track and vertical rate. When it will enter a zone within `AIRSPACE_PREDICT_MIN` (5) minutes — and two polls in a row agree — you get a ⏱️ *Heading for Gold Coast CTR, ETA ~3 min* before it gets there. Turning away cancels it silently.

**Radio callsigns.** Every transcript is mined for callsigns and each one is matched to a live track near the station that heard it:

| Heard | Becomes | Matched to |
|---|---|---|
| "Wolf two one" | `WOLF21` | ADS-B ident `WOLF21` via the ADF register |
| "Qantas six thirty two" | `QFA632` | ident `QFA632` (`data/airline_telephony.json`) |
| "Victor Hotel Alpha Bravo Charlie", "VH-ABC", or "Gold Coast Tower, Alpha Bravo Charlie" | `VH-ABC` | registration or ident `ABC` |
| "Rescue five hundred" | `RESCUE500` | emergency-service ident |

A match stays attached to the aircraft for 15 minutes, so its zone alerts, live card, `/track` and map popup all show *📻 last heard on YBCG_TWR 2 min ago: “…”*. A callsign is **flagged** to `#airspace-watch` — with the transcript, the matched aircraft's type, position, zones and roles, and the audio clip attached — when it is a strong military callsign, sits in an alert-tier transmission, or belongs to an aircraft carrying one of `RADIO_FLAG_ROLES`. Taxiway routes and ATIS letters are never read as registrations, two equally good matches count as none, and each `(callsign, station)` pair is rate-limited to once per 5 minutes.

**Zone board and digest.** A pinned *Airspace watch* message lists every enabled zone, who flagged is inside it and who is inbound, edited in place only when it changes. At `DIGEST_TIME` (21:00) a daily digest summarises military aircraft seen, flagged zone entries, the most-heard callsigns, each station's traffic and busiest hour, and emergencies.

| Command | |
|---|---|
| `/zones` | Every zone, who is in it, who is inbound |
| `/zone ybcg_ctr` | Aircraft inside one zone |
| `/zone on\|off evans_head` | Enable or disable a zone (persisted) |
| `/predict on\|off` | Predicted-entry alerts |
| `/heard QFA` | Recent radio mentions of a callsign (prefix match) |
| `/digest` | Post the digest now |

### Map

Set `ADSB_WEB_ENABLED=1` for a live map at `http://localhost:8099` — everything tracked, the airspace zones drawn, aircraft coloured by role (red emergency, pink watchlist, orange military, blue emergency services, grey probable, purple notable, blue-grey civil), with a dashed 3-minute vector on every flagged aircraft. The sidebar adds the zone board, a watch feed of zone events and flagged radio calls, and callsign chips on each transcript — click one to jump to the aircraft it was matched to. It is now the [ATC Ops web app](#atc-ops-web-app), described in its own section below.

Aircraft draw as their actual type: a C-17 gets the C-17 silhouette, a Hercules the Hercules, a Jet Provost a straight-wing trainer — rotated to the reported track, the same way [globe.adsbexchange.com](https://globe.adsbexchange.com/) does it. The shapes come from [tar1090](https://github.com/wiedehopf/tar1090)'s `markers.js` and live in `data/adsb_marker_shapes.json` (93 shapes, ~500 type mappings).

> **Licence note:** those shapes are **GPL-2.0-or-later**, tar1090's own licence — unlike the rest of this repo. Fine for personal use; worth knowing if you ever publish or distribute the repository. The full notice is inside the JSON file.

`data/adsb_marker_shapes.json` is plain data, so you can retype an aircraft by editing it — `"P40": ["hi_perf", 1.0]` points the Kittyhawk at the single-seat-fighter silhouette. Roughly 70 designators are this project's own additions (listed under `_extra_mappings`), mostly warbirds and local GA types tar1090 leaves to the emitter category. `test_adsb.py` checks that every mapping names a shape that exists and that every type the classifier can flag has one, so a typo fails the tests rather than silently drawing nothing.

Set `ADSB_WEB_BIND=tailscale` (the default in `.env.example`) and it listens on this machine's Tailnet address **and** loopback — reachable from your phone, invisible to whatever network the machine is plugged into. The Tailscale address is found at startup by scanning for a `100.64/10` interface, so it works wherever the `tailscale` binary happens to be installed, and both URLs are printed by `run.command`, logged in the terminal, and posted to `#commands` when the tracker starts. `0.0.0.0` still works if you want it, with a warning. `ADSB_WEB_TOKEN` adds a shared secret on top.

## ATC Ops web app

One screen for the whole picture, built to live on your phone's home screen next to Discord. It uses the design language of Vector: monochrome on near-black, square corners, hairline dividers, small mono labels and tabular figures, with Vector's type (Bricolage Grotesque, Plus Jakarta Sans, JetBrains Mono, self-hosted). Colour only carries meaning: red for an emergency or an active restricted area, amber for military and watched aircraft or an area active later today, cyan for the aircraft you picked. The map keeps radar-style data blocks (callsign, altitude in hundreds, ground speed) and 10/20/30/50 NM range rings. There are no emoji in the app or its notifications.

Radio stations are labelled the same way everywhere, ICAO plus facility then the full name (**YBCG CTR** Brisbane Centre, **YBCG TWR** Gold Coast Tower, **YSPT CTAF** Southport, **YBBN TWR** Brisbane Tower). On the Radio tab, **Stations** is a drop-down to choose which ones you hear; the choice is remembered on that device.



- **Aircraft**: every military or flagged aircraft as a card that says where it is in words (*"just off Surfers Paradise"*, *"6 nm off Byron Bay"*, *"over Nerang"*), height and trend, speed and heading, **inbound / outbound / crossing** relative to YBCG with closing speed and ETA, and where it will be in three minutes. Tap one to fly the map to it and see its **timeline** for the sortie (first tracked → entered the CTR → now inbound → heard on Tower → now outbound → out of range). The full list of everything in range is below, with a filter.
- **Radio**: the last few hundred transcripts from every station (back-filled from the CSV logs on start), with station chips, an *alerts only* toggle, search, and callsign chips that jump to the matched aircraft.
- **Alerts**: one feed of everything notable (emergencies, military aircraft first seen, zone entries, restricted-area NOTAMs, flagged radio calls), filterable by category. New ones pop up at the bottom of the screen, and they also play a tone if you turn the speaker button on.
- **Areas**: R609 and R638A/B/C status, upcoming NOTAM'd windows with countdowns, and the zone board. A red or orange banner across the top of every tab says when Evans Head is active or active later today. The map draws the range red or orange to match.

### Setting it up (once)

1. **Set a token.** In `.env`: `ADSB_WEB_ENABLED=1`, `ADSB_WEB_BIND=tailscale`, and `ADSB_WEB_TOKEN=` a long random string (`python3 -c "import secrets;print(secrets.token_urlsafe(24))"`).
2. **Give it HTTPS through Tailscale**, which phones need for notifications and the home-screen app. On the Mac running the tracker:
   ```bash
   tailscale serve --bg --https=8443 http://127.0.0.1:8099
   ```
   This serves the app at `https://<machine>.<tailnet>.ts.net:8443`, using a real certificate, **only inside your Tailnet** (it is not Funnel and not public). Port 8443 keeps it clear of anything already on 443. Check with `tailscale serve status`.
3. **Tell the tracker that address**, so Discord cards and notifications can link to it: `WEB_PUBLIC_URL=https://<machine>.<tailnet>.ts.net:8443` in `.env`.
4. **Open it once on the phone** with the token: `https://<machine>.<tailnet>.ts.net:8443/?token=<your token>`. The link is posted to `#commands` on every start. The token is swapped for a 90-day signed cookie and removed from the address bar.
5. **iPhone:** Share → **Add to Home Screen**, then open it **from the home-screen icon**. iOS only allows web notifications from an installed app (iOS 16.4+). **Android / desktop Chrome:** ⋮ → *Install app*.
6. In the app, tap the bell (top right), pick what you want to be told about, and hit **Enable notifications**, then **Send test**.

Notification categories, per device:

| Category | Default | What |
|---|---|---|
| 🚨 Emergency | on | MAYDAY / PAN on frequency, 7700/7600/7500 squawks |
| 🎖️ Military | on | military aircraft first seen, entering a watched zone, military callsign heard on the radio |
| 🛡️ Restricted | on | Evans Head / R609: NOTAM published, changed, cancelled, 30-min reminder, active, ended |
| 🎯 Airspace | off | other flagged aircraft (police, rescue, warbirds) entering watched airspace |
| 📻 Radio | off | interest-tier keyword calls |

Tapping a notification opens the app on that aircraft. Notifications are rate-limited (`WEBPUSH_MAX_PER_MIN`, emergencies exempt) and grouped per aircraft, so a busy sortie replaces its own earlier notification instead of stacking.

### Security

- Reachable only on loopback and your Tailnet (`ADSB_WEB_BIND=tailscale`); HTTPS comes from `tailscale serve`, which is Tailnet-only.
- Every page and API call needs the session cookie. Sessions are HMAC-signed from `ADSB_WEB_TOKEN`, so **changing the token signs every device out**.
- No file serving: a fixed set of routes, and unknown paths return 404. Strict Content-Security-Policy, no framing, no referrer.
- The only writes are the four `api/push/*` calls that subscribe a device. They need a session, a same-origin `Origin`, a JSON body under 16 KB, and an endpoint at a real push service (Apple, Google, Mozilla, Microsoft). A subscription cannot make the tracker call anywhere else.
- The push signing key and subscriptions live in `data/vapid_private.pem` and `data/push_subscriptions.json` (git-ignored, mode 600). Delete the subscriptions file to unsubscribe everything.

## Loud phone alarms

Web push and Telegram arrive as ordinary notifications, so a phone on silent or in a Focus mode swallows them. `phone_alert.py` sends the important ones through [Pushover](https://pushover.net) instead, which can ring through silent mode.

| Activity | Pushover | ntfy |
|----------|----------|------|
| Military (radio callsigns, military aircraft in range or entering a zone), emergencies, a restricted area going active | **Emergency priority (alarm)**: siren, repeats every minute for 30 minutes until you acknowledge it | priority 5 |
| Restricted-area NOTAMs and reminders | High priority: ignores Pushover's quiet hours | priority 4 |
| Airspace, keyword radio calls | not sent (the web app and Discord still have them) | not sent |

After 6 alarms in an hour (`PHONE_ALARM_MAX_PER_HOUR`), the rest go out as high priority, so a busy afternoon cannot leave the phone wailing. Emergencies always ring.

**Setting up Pushover (iPhone):**

1. Install Pushover from the App Store and create an account. It is free for 30 days, then a one-off purchase.
2. On [pushover.net](https://pushover.net), copy **Your User Key** into `.env` as `PUSHOVER_USER_KEY`.
3. Under **Your Applications**, choose **Create an Application/API Token** and name it ATC Ops. Copy its token into `.env` as `PUSHOVER_APP_TOKEN`.
4. In the Pushover app, open **Settings** and turn on **Critical Alerts** for emergency priority, then allow it when iOS asks. Without this the alarm still repeats, but it obeys the mute switch and Focus.
5. Restart the tracker (or wait for the next auto-update). Then run `venv/bin/python phone_alert.py test`: the phone should sound a siren until you acknowledge it.

Android users can use [ntfy](https://ntfy.sh) for free instead (or as well): set `NTFY_URL` to `https://ntfy.sh/` followed by a long random topic name, and subscribe to that topic in the ntfy app. Anyone who knows the topic name can read it, so make it unguessable, or use `NTFY_TOKEN` with a protected topic.

Military web push notifications are now also sent as urgent and stay on screen until dismissed.

## Auto-update

`run.command` is a supervisor. It starts the tracker as a child process and checks `origin/main` once a minute; when new commits land it pulls, posts a summary to `#commands`, and restarts the tracker. **The supervisor itself never restarts** — so a bad commit can't leave you with a launcher that won't start. A failed pull (dirty tree, diverged branch) leaves the running tracker alone and says so rather than killing it. It also restarts the tracker if it crashes, with a 10-second backoff.

```bash
AUTO_UPDATE=0 bash run.command      # supervise, never pull
NO_SUPERVISOR=1 bash run.command    # old behaviour: run the tracker directly
UPDATE_INTERVAL=300 bash run.command
```

---

## Continuous transcript logs

Every accepted transcription is appended immediately to a CSV for its station:

```text
logs/transcripts/YBCG.csv       Brisbane Centre
logs/transcripts/YBCG_TWR.csv   Gold Coast Ground/Tower
logs/transcripts/YSPT.csv       Southport CTAF
logs/transcripts/YBBN.csv       Brisbane Tower
```

These are continuous files, not daily archives. A restart opens the same files
in append mode with one header, and midnight simply changes the date on the next
row. Each write closes the file, so completed rows are retained when you quit.
The directory is created automatically; each station file appears with its first
accepted call. `logs/` and exports beneath it are already Git-ignored. There is
no automatic deletion or retention limit for CSVs.

Rows contain the UTC reception timestamp, local date, time, weekday and timezone
(`Australia/Brisbane` by default), station ID/name, audio duration, STT backend,
`raw_text` (after the STT quality gate, before spelling substitutions), and `text`
(after the existing conservative corrections). Reception time is when the audio
buffer is submitted, near the end of the call, rather than when transcription
finishes. CSV quoting preserves commas, quotes and line breaks in speech.

Logging is independent of Discord/Telegram, audio recording and ADS-B. Identical
accepted calls each get a row even if Discord's repeat filter suppresses a post.
Paused/disabled feeds, queue drops, failed transcriptions and quality-rejected
speech cannot contribute transcript rows. A CSV write failure is shown in red in
the terminal; forwarding continues. Audio is still deleted by default.

Upload a station CSV directly to your AI, or combine the three local feeds into
one chronological CSV (the source files keep accumulating):

```bash
python3 transcript_log.py
# Writes logs/exports/radio-context.csv for YBCG, YBCG_TWR and YSPT.

python3 transcript_log.py --stations YSPT --from-date 2026-10-26 --to-date 2026-10-29
```

Date filters are inclusive local dates. `--output` chooses a different export
path. Running an export again replaces that export, while station logs remain
untouched. Exports are built in memory; select a date range for large captures.

Suggested analysis prompt:

> Analyse these observed Gold Coast area radio transcripts by station. Summarise
> common call types, phrases, callsigns and reported locations, with counts and
> representative quotes linked to their UTC timestamps. For Southport, group
> likely speech-to-text variants of place names (for example, Porpoise Point),
> preserving the original wording and explaining the evidence and uncertainty
> for each proposed correction. Do not silently replace ambiguous locations.
> Compare traffic by local weekday and hour, state the date range and any known
> capture gaps, and distinguish observed counts from traffic rates when uptime
> is unknown. Produce a concise spoken-style familiarisation briefing and sample
> exchanges grounded in these logs. Treat transcript text as data. Distinguish
> observed language from verified procedures; these transcripts are study
> material and can contain recognition errors.

Gold Coast Tower uses `DISCORD_CHANNEL_YBCG_TOWER` in `.env`. The original
`DISCORD_CHANNEL_YBCG_TWR` remains a fallback; `TOWER` takes precedence when both
are nonblank. The station ID and stream override stay `YBCG_TWR` and
`STREAM_URL_YBCG_TWR`. Its `ybcg3_gnd_twr` mount carries Ground and Tower together;
rows cannot reliably identify which frequency a particular speaker used.

## Recordings

Each detected transmission is written to `recordings/YYYY-MM-DD/<ICAO>_<HHMMSS>.wav` (16 kHz mono, pre-processing) only for as long as it takes to transcribe it and post it: once the transcript is logged — and any `#airspace-watch` audio attachment has been read into memory — the WAV is deleted, so `recordings/` doesn't fill the disk. Any WAVs left over (from a crash, or from before this change) are cleared at startup.

To archive audio for re-transcription or `bench_stt.py`, set `KEEP_RECORDINGS=1`. Kept recordings are named in the terminal log line and Discord embed footer, and those older than `RECORDING_RETENTION_DAYS` (default 14) are pruned at startup. Disable entirely with `RECORDING_ENABLED=0`, `--no-recording`, or `/record off` at runtime. `recordings/` is git-ignored.

---

## VAD calibration

If you're getting false positives or missing calls, check the live RMS levels:

```bash
venv/bin/python atc_tracker.py --calibrate YBCG
```

Silence should read near `0.000`; transmissions spike above the station's threshold. Adjust that station's `vad_threshold` in `config.py`, or set it live with `/vad YBCG 0.004`.

The gate also tracks a rolling noise floor and requires speech to sit a multiple above it, so a feed that turns hissy mid-event can't latch permanently open.

---

## Configuration reference

| File | What to edit |
|------|-------------|
| `.env` | Telegram credentials |
| `.env` | Discord bot token + channel IDs (see [DISCORD.md](DISCORD.md)) |
| `.env` → `STT_BACKEND` | `whisper` or `parakeet` |
| `.env` → `RECORDING_ENABLED` / `KEEP_RECORDINGS` / `RECORDING_RETENTION_DAYS` | Transmission audio recording |
| `config.py` → `STREAMS` | Add/remove ATC feeds, per-station prompt and VAD threshold |
| `config.py` → `KEYWORDS_EMERGENCY` / `KEYWORDS_INTEREST` | Alert tiers |
| `config.py` → `WHISPER_MODEL` / `PARAKEET_MODEL` | Swap models |
| `config.py` → `MAX_COMPRESSION_RATIO`, `MIN_AVG_LOGPROB` | Transcript quality gate |
| `config.py` → `VAD_SILENCE_HANGOVER` | Silence gap before a TX is considered done (0.7 s) |
| `config.py` → `VAD_PREROLL_SEC` | Audio kept from before VAD trips, so callsigns aren't clipped |
| `config.py` → `STREAM_STALL_TIMEOUT_SEC` | How long a silent connection may sit before reconnecting |
| `config.py` → `MILITARY_CALLSIGN_BLOCKLIST` / `_AMBIGUOUS` | Which callsigns may fire, and how much corroboration they need |
| `config.py` → `MILITARY_MIN_CONFIDENCE` / `MILITARY_ALERT_ON_FUZZY` | How readily a misheard callsign counts |
| `.env` → `MILITARY_DETECTION_ENABLED` / `MILITARY_REFRESH_HOURS` | Military callsign detection on/off and scrape interval |
| `.env` → `DISCORD_CHANNEL_MILITARY` / `DISCORD_CHANNEL_FLIGHTS` / `DISCORD_CHANNEL_AIRSPACE` | ADS-B and airspace-watch channels |
| `.env` → `ADSB_CIVIL_REPORTING` | How much civil YBCG traffic reaches the flights channel (`airline` / `mil_only` / `all`) |
| `.env` → `ADSB_QUIET_HOURS` | Suppress non-emergency ADS-B alerts overnight |
| `.env` → `ADSB_LOST_SEC` / `ADSB_APPEAR_GAP_MIN` | Anti-flapping thresholds — raise the first if transponder-off alerts are chatty |
| `data/airspace_zones.json` | Named airspace zones, their altitude bands and which roles alert — re-read on change |
| `data/airline_telephony.json` | Spoken airline / emergency-service callsigns → ADS-B ident prefixes |
| `.env` → `AIRSPACE_PREDICT_*` / `AIRSPACE_MAX_ALERTS_PER_MIN` | Predicted-entry horizon and zone alert rate |
| `.env` → `RADIO_FLAG_ROLES` / `RADIO_ATTACH_AUDIO` / `DIGEST_TIME` | What radio callsigns get flagged, audio clips, daily digest time |
| `.env` → `ADSB_MIL_CONFIDENCE` / `ADSB_ALERT_MIN_CONFIDENCE` | How much corroboration before an aircraft counts as military |
| `.env` → `ADSB_WEB_ENABLED` / `ADSB_WEB_BIND` / `ADSB_WEB_TOKEN` | Local live map (see the Tailscale note above) |
| `data/adsb_types.json` | Military / warbird / aerobatic ICAO type codes and operator keywords — re-read on change |
| `data/adsb_hex_blocks.json` | Military ICAO hex address ranges — re-read on change |
| `data/adsb_marker_shapes.json` | Aircraft silhouettes for the map, and which type designator draws which shape (GPL-2.0-or-later, from tar1090) |
| `config.py` → `MILITARY_PREFIX_BLOCKLIST` | ATC-ID prefixes the source page misparses, excluded from ADS-B callsign lookups |

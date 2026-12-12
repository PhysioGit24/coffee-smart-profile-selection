# Specification — Gaggiuino Profile Advisor

Status: **Phase 1 implemented and in daily use**, extended with a coffee library,
photo scanning, machine push (rename + parameter adjustment), and shot capture.
The Bayesian-optimization loop remains future
work. This document is the reference for scope, behaviour, data model, and the
contract with the machine.

For *how* it is built — component and flow diagrams, concurrency, storage/identity,
failure modes and design trade-offs — see [`DESIGN.md`](DESIGN.md).

---

## 1. Problem & intent

Choosing a brewing profile for a new bag of coffee is guesswork: match roast level to
a rough mental model ("dark → Classic, light → Blooming") and iterate by taste. It's
slow to reach a sensible starting point and the reasoning is never captured or reused.

This tool turns a coffee's parameters into a concrete, explained profile
recommendation, lets you push it to the machine correctly labelled and tuned, and
records what you actually brewed — so the next decision is informed by real results
rather than memory.

**Design tenets:** deterministic and offline at recommendation time; every output
carries a rationale; plain JSON on disk, no database; minimal dependencies; and every
machine write is safe-by-default (dry run, bounds-checked, confirmed).

---

## 2. Users & environment

- Single user, single machine, local network. No multi-user, cloud sync, or accounts.
- Target hardware: Gaggia Classic + Gaggiuino Gen 3 (STM32U585 core, ESP32-S3
  touchscreen), REST API reachable at `gaggiuino.local` (mDNS) or a LAN IP.
- **No SD card** is assumed present, so the machine does not persist shot history;
  the tool captures shots itself (see §7).
- Runs on the user's own computer (Linux). The web server can bind localhost or the
  LAN; the browser client also runs on phones on the same network.

---

## 3. Features (implemented)

### 3.0 Shot diagnosis (`diagnose.py`) — Phase 2
Input: a captured shot plus the profile it ran on. Output: **one** primary change with
its evidence, and an optional secondary.

- Flow is reconstructed as `dW/dt` from predictive weight — this firmware sends no
  flow field — and compared against the ml/s the profile commands.
- Fast/slow is judged on that flow, not on elapsed time: a profile's phase durations
  are ceilings, not expectations.
- Channeling (a flow spike with a simultaneous pressure sag) **never** yields a grind
  recommendation; it is a distribution problem and grinding finer makes it worse.
- Taste words mined from the shot's notes decide direction where the curve can't:
  sour+fast → finer, bitter+slow → coarser, sour+slow → channeling. With no taste
  signal it stays on flow and says so.
- **Sour *and* bitter together is channeling**, whatever the clock says — parts of
  the puck are under-extracted and parts over-extracted at once. Raising the
  temperature there trades one defect for the other; the verdict is distribution.
- **Astringency is not bitterness.** It is tactile — polyphenols, excess fines,
  staleness — and wants coarser and fresher, not cooler. It has its own descriptor
  bucket, tested before `bitter`.
- Two descriptors return **no** grind advice on purpose, because the cause isn't
  extraction: `flat`/`dull`/`baked` points at water alkalinity or the roast, and
  `papery`/`cardboard` at a stale bag (cross-checked against days off roast).
- **Blends qualify the channeling verdict.** Beans of differing density cannot be
  evenly extracted by any one profile, so sour-and-bitter on a blend may be
  intrinsic rather than a prep error, and the verdict says so.
- After two consecutive "finer" verdicts it stops advising finer (Cameron et al. 2020:
  past the yield peak, finer extracts *less*).
- Shots carry optional `rating` (1–5), `notes`, `grindSetting` and the stored
  `diagnosis`. A shot rated ≤ 2 is skipped by the Stage-0 history fast path.

### 3.1 Recommendation engine (`engine.py`)
Deterministic pipeline, no ML:

1. **Stage 0 — history fast-path.** If a plausible shot (12–90 s, and carrying no
   capture-layer `anomalies`) has been logged for this bean, the profile it ran on
   is the recommendation, with high confidence.
   Looked up by the recommendation id and by the bean's date-independent library slug.
   Full parameters are still computed and returned.
2. **Stage 1 — roast level → base temp/ratio.** Light 94 °C / 1:2.75 through dark
   91 °C / 1:2.
2b. **Stage 1b — calibration.** Where enough of your own shots agree, the base for
   this roast level shifts before any other modifier stacks on it (§3.7). Bounded,
   gated, and skippable; the hard clamp below still has the last word.
3. **Stage 2 — ordered modifiers:** freshness (shifts the intent toward a longer soak
   when too fresh and drops confidence; drops temp when stale), process (temp/ratio
   offsets; an unstated process changes nothing), altitude (±temp), roaster's suggested
   ratio (adopt/flag). Temperature is hard-clamped to 88–96 °C and rounded to 0.5 °C.
   No modifier changes the profile choice directly.
4. **Stage 3 — brew intent → scored profile.** `shape.describe()` measures every
   profile from its phases alone (bloom seconds, gentle-start seconds, peak pressure,
   decline, responsive exits, authored yield/temperature, safety);
   `matching.brew_intent()` turns the coffee into the shape of shot it wants; every
   profile is scored 0–100 against it. Best score wins, next two become alternatives
   explained by how they differ. Unsafe profiles (outside 85–98 °C / 12 bar / 10 ml/s)
   and filter brewers (≥100 g authored yield) are excluded, not ranked low.
5. **Stage 4 — the other extreme.** A light or medium-light roast gets a second
   intent, `turbo` (no bloom, no gentle start, 6 bar, a wider ratio), ranked
   separately and offered as a guaranteed alternative with its own ratio and grind
   instruction. The two branches are never ranked against each other — they score
   against different targets — so classic always supplies the recommendation.
   Dark roasts get no turbo branch: the shape strips them to flat and hollow.

A **generated** profile is built from the same brew intent every time
(`generate.py`), measured by the same `shape.describe` and scored by the same
`matching.score`, and returned beside the recommendation as an opt-in second tab —
never in place of it. Each phase carries the reason it exists. It reaches the
machine only through the ordinary push path, after a `self_check` stricter than the
push-time bounds check (10 bar, 8 ml/s, 15–120 s, every phase timed).

Output validates against `recommendation.schema.json`: recommended profile
(name + source), suggested temperature / dose / yield / ratio, `grindDirection`,
`confidence` (high/medium/low), a plain-English `rationale`, and up to two `alternatives`
(e.g. a Filter option for aromatic light coffees). Brewing logic: `domain-knowledge.md`.

### 3.2 Coffee library (`store.py`)
Every searched coffee is saved as one JSON per bean under `data/coffees/`, keyed by a
Unicode-safe slug of name (+ roaster). Stores the **bean identity** (name, roaster,
origin, altitude, variety, process, roast level, notes) and deliberately omits the
per-bag roast date — freshness is re-entered each time. Lookup understands
`"<name> by <roaster>"`. CLI `coffees` and the web "Saved coffees" picker browse and
delete.

### 3.3 Photo / screenshot scanning (`vision.py`)
Reads a bag photo or product-page screenshot into the form via a vision LLM, provider
switchable by environment (Anthropic or OpenAI; auto-detected from the key present).
Returns only the fields it can read, normalized (process/roast level canonicalized,
units stripped from altitude). Fill-and-review — never auto-recommends. Requires the
user's own API key; the image is sent to the chosen provider.

### 3.4 Machine push (`machine.py`)
Pushing imports the profile's original firmware JSON (preserved at sync under
`data/profiles/_raw/`) with:
- **name** overridden to the coffee (`Coffee · Roaster`, truncated to a firmware-safe
  length),
- the **recommendation baked in**: `waterTemperature` ← suggested temp,
  `globalStopConditions.weight` ← suggested yield, `recipe` ← dose / yield / ratio.
  Phase (pressure/flow) shape is never rewritten.

It then, via raw HTTP: deletes any existing same-named profile (replace), `POST`s the
import, resolves the new id, and selects it. Bounds are checked on both the normalized
profile and the final overridden values.

Pushing the same bean again **overwrites** the profile when only the dial-in
settings changed (temperature, yield, dose) and creates a **v2** when the shot
itself changed (pre-infusion, pressure, phases) — see DESIGN §9.21. The confirm
modal says which it is doing and what differs, and an "On the machine" panel
lists each family with the difference between its versions, since the machine
itself keeps only a flat list of names. `recommend profiles` prints the same;
`recommend profiles --dedupe` tidies leftovers and deletes nothing without
`--apply`.

### 3.5 Shot capture (`capture.py`, `shots.py`)
A background watcher (started by the web server) polls `GET /api/system/status`,
detects a brew (an explicit brew flag if present, else pressure/flow thresholds with
hysteresis), and records the trace (t, pressure, flow, temperature, weight) plus
summary (duration, peak pressure, yield). Schema-tolerant: maps candidate field names
and logs the real ones on first contact. Shots are filed per bean (or `_unassigned`)
and feed Stage 0.

The brew switch **starts** a shot but does not end it: it is a toggle, so it stays on
after stop-on-weight finishes the pour and stays on when you walk away. The end is
derived from flow activity instead — see DESIGN §5 for the state machine — and the
flat tail between the pump stopping and the switch being flipped is trimmed off
before the shot is saved. Each shot records how it ended (`endedOn`) and how much
tail was cut (`trimmedSamples`). Tunable per run with `recommend capture
--idle-timeout / --max-shot / --activity-arm`.

A shot's `anomalies` list means "this record is not to be trusted", and only a
truncated shot or one that spent time over the pressure ceiling qualifies —
`shots.blocking_anomalies` is the one place that decides. Ending with the brew
switch still up is information, not a fault: the tail is trimmed, so the record
is clean.

### 3.6 Interfaces (`cli.py`, `web.py`)
CLI (`recommend …`) and a self-contained local web page (no external assets,
dark, English only; coffee names may be in any language). The web UI covers
recommend, saved-coffee load/manage, photo scan, gated push with diff preview, and a
Brewing panel (live machine status, active coffee, recent shots, assign).

---

### 3.6b Profile comparison (`preview.py`)
Pick a saved bean and see the whole library graded against it, best fit first.
Each card carries the curve the profile **commands** (drawn from its phases, with
every early-exit condition annotated), the one-line shape description, the
strengths and weaknesses the scorer already produced, and — where you have pulled
that shot on that bean — what it actually did. Profiles that are excluded are
listed with the reason rather than hidden.

Every card leads with **what it will taste like instead** — each profile
described as a difference from one reference profile (the best fit by default,
or any other you pick), with the measured difference each claim rests on.
Comparative only: absolute claims about a cup are out, because a curve cannot
taste anything (DESIGN §9.24). Below a threshold on each axis nothing is claimed.

It grades through the same `engine.recipe_for` the recommendation uses, so the
two cannot drift apart, and it identifies "the same shot" with
`machine.structural_key`, so a profile pushed under a bean's name is recognised as
the library profile it came from. It predicts nothing about the shot itself — see
DESIGN §9.23.

### 3.6c Roast measurement (`roast.py`, `colorimetry.py`)
Photograph levelled grounds with a neutral reference card in frame and get a
continuous roast score, a named bucket from very light to very dark, and a
confidence. Measured in CIE L\*a\*b\*: median L\* is the primary metric, with the
a\*/b\* orange-brown axes, the L\* spread as a roast-evenness indicator, and the
specular fraction as a surface-oil proxy.

**The card is mandatory.** It is what makes two photos comparable, so a frame
without one — or with a blown-out one — is refused rather than scored (DESIGN
§9.25). Scoring is anchored to reference samples captured to
`docs/capture-protocol.md`; before any exist, a shipped default scale is used and
every reading says so. Web images can be stored but are `trusted: false` and
never scored. Grounds and beans are recorded separately and never compared.

Readings link to a coffee (`roastReadingId`, an optional added property) and to
individual shots (through the existing `shots.annotate_shot`) — additive only,
with no existing field or record layout changed. CLI: `recommend roast`.
Classical throughout: no model, no download, no network at measurement time.
Reading a real photo needs the optional `[roast]` extra; the colorimetry itself
needs nothing.

### 3.6d Overriding the recommendation (`prefs.py`, engine Stage 2c)
Three ways to disagree with the numbers, all landing on one step: editable
temperature / dose / yield in the push modal (one-off, plus a "remember this for
this bean" tick), values pinned to a coffee record, and standing offsets in
Settings. The most specific instruction wins per field, and a pinned bean ignores
the standing offset. Overrides are obeyed and never learned from — a standing
offset stands the learned one down rather than adding to it (DESIGN §9.27–9.28).
Every override appears in the rationale, and the 88–96 °C clamp still binds and
says when it did. CLI: `recommend prefs`, and `--temp/--ratio/--dose` on `ask`
and `coffee`.

### 3.7 Coefficient calibration (`calibrate.py`)
Six numbers that shipped as estimates read off somebody else's machine, narrowed
by the shots you have logged and liked. **No model is fitted**: `coefficients()`
computes summary statistics over the shot log, recomputed from scratch on every
call, so the same log always yields the same numbers.

| Coefficient | From | Min n | Clamp |
|---|---|---|---|
| `FALLBACK_FAST_SECONDS` / `FALLBACK_SLOW_SECONDS` | extraction times of shots you rated 4+ | 8 | ±40 % |
| `FLOW_FAST` / `FLOW_UNDERSHOOT` | measured flow ÷ the flow the profile commanded | 8 | ±40 % |
| per-roast base temperature | ratings above vs below the median temperature | 6 per level | ±1.5 °C |
| per-roast base ratio | the same split on yield | 6 per level | ±0.30 |
| grinder step ↔ flow slope | grind setting vs measured flow | 6 | reported only, changes nothing |

Below the minimum the shipped value stands untouched. Every value comes back with
its evidence — shots counted, what they showed, which limit stopped it — and is
shown that way in the CLI (`recommend calibrate --show`) and in Settings.
`data/state/calibration.json` is an audit trail, never a source of values; only
`enabled` in it is authoritative, so `--reset` means "go back to the shipped
numbers and stay there", not "forget" (they would be recomputed at once).

---

## 4. Non-goals (Phase 1)

- **No learned *model*.** With few coffees and little outcome data, a rule-based
  mapping is more honest than a model dressed up to look smarter than its data. The
  GP/Bayesian loop is a separate later project that *consumes* this tool's output.
  What is in scope, and was authorised explicitly, is **bounded, inspectable
  coefficient calibration** (§3.7): plain statistics over the shot log, clamped near
  their shipped values, gated on sample count, shown with their evidence and
  switchable off. No surrogate, no acquisition function, no per-bean state.
- **No deep learning, anywhere.** Roast measurement is classical colorimetry: no
  model, no downloaded weights, no network call at measurement time. A model
  would also be the wrong tool — the problem is a calibration one, not a
  recognition one.
- **No auto-push.** Recommending and applying are distinct; applying is always explicit.
- **No settings control.** Never writes temperature setpoints, PID, scales, boiler, or
  display settings — profiles only.
- **No multi-user / cloud / native mobile app.**

---

## 5. Data model

| File | Schema | Notes |
|---|---|---|
| `data/coffees/<slug>.json` | `coffee.schema.json` (superset; roast date optional for stored beans) | Bean identity; one per coffee. |
| `data/profiles/{stock,community}/<name>.json` | `profile.schema.json` | Normalized, for the recommender. |
| `data/profiles/_raw/<source>/<name>.json` | firmware format | Original JSON, for faithful push. |
| `data/shots/<coffeeId>.json` | — | `{coffeeId, shots:[{timestamp, profileName, profileSource, durationSeconds, finalWeightGrams, peakPressureBar, trace}]}`. |
| `data/state/active_coffee.json` | — | Which coffee the next shot is tagged to. |

Synced and personal data is git-ignored, `data/coffees/` included. The
committed worked example lives outside the library, at
`docs/examples/coffee-yunnan-geisha.json`, so it is documentation rather than
a bean in your list.

---

## 6. Machine API contract

Endpoints the tool relies on (Gaggiuino REST API):

| Method | Path | Used for |
|---|---|---|
| `GET` | `/api/system/status` | Live telemetry for shot capture. |
| `GET` | `/api/profiles/all` | List profiles (find by name; resolve ids). |
| `GET` | `/api/profile/<id>` | Full profile (mock/tests; optional). |
| `POST` | `/api/profile` | Import a profile (push). |
| `POST` | `/api/profile-select/<id>` | Select a profile. |
| `DELETE` | `/api/profile-select/<id>` | Delete a profile (replace step). |
| `GET` | `/api/profile` | Legacy stock-list path used by sync fallback. |

**Unconfirmed against live hardware** (inferred from docs; verify on first real run):
the exact `/api/system/status` field names, the profile **id** key, and whether
`POST /api/profile` returns the new id. The client is defensive (candidate keys,
list-or-`{profiles:[…]}`, id-from-response-or-relist) and the mock in `tests/`
encodes these assumptions so a mismatch is a small, isolated fix.

---

## 7. Safety model

1. **Dry run by default** — recommendation never contacts the machine; push needs
   explicit `--apply` / a two-step confirm showing the exact profile + diff.
2. **Bounds check** — reject profiles outside 85–98 °C, 0–12 bar, 0–10 ml/s, on both
   the normalized profile and the final overridden values.
3. **Profiles only** — import/select/delete profiles; never any other machine setting.
4. **Reads are read-only** — capture polls `GET` only.
5. **LAN exposure is opt-in** — localhost by default; `./launch` binds `0.0.0.0` and
   that also exposes the push endpoint to the LAN (documented).

---

## 8. Configuration

| Env var | Purpose | Default |
|---|---|---|
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | Vision provider credential (photo scan). | — |
| `GAGGIUINO_VISION_PROVIDER` | `anthropic` \| `openai`. | auto from key |
| `GAGGIUINO_VISION_MODEL` | Override the vision model id. | Haiku / gpt-4o-mini |
| `GAGGIUINO_PORT` | Port for `./launch`. | 8765 |

CLI flags: `--host` / `--machine-host` (resolves flag > `$GAGGIUINO_MACHINE_HOST` >
`data/state/machine.json` > `gaggiuino.local`; set it with `recommend probe --save`), `--port`,
`--data-dir`, `--apply`, `--verbose`.

---

## 9. Acceptance criteria (Phase 1 — met)

- [x] `coffee.schema.json` validates the example Yunnan Geisha file unmodified.
- [x] Sync pulls community (GitHub) and stock (machine) into `data/profiles/`,
      normalized to `profile.schema.json`, and preserves raw firmware JSON.
- [x] `recommend coffee <file>` / `ask` returns a recommendation validating against
      `recommendation.schema.json`.
- [x] Washed, medium-light, high-altitude, fresh → a blooming-shaped profile; dark → an easing-off profile at
      a lower temperature.
- [x] Dry-run push prints the exact diff without contacting the machine; `--apply`
      confirms first.
- [x] Out-of-bounds values (incl. after baking in the recommendation) are blocked.
- [x] Push imports under the coffee's name with the recommended temp/yield/recipe,
      replacing a prior same-named profile.
- [x] Shots are captured live (no SD card) and feed the history fast-path.
- [x] Push + capture pass an automated test suite against a mock machine.

---

## 10. Future work

### Phase 3 — per-bean optimization (separate project)
A Gaussian-Process / Bayesian-optimization loop that learns a bean's ideal profile
over rated shots. This tool is its cold-start prior, not part of it — keep this one
rule-based and fast.

---

## 11. Open questions

- Real firmware name-length limit for profiles (current cap is conservative at 25).
- Exact `/api/system/status` schema and the brew-active signal (confirm live; the
  watcher logs discovered fields on first contact).
- ~~Whether grind feedback should write a running "current grind" back onto the bean, or
  stay stateless per shot.~~ **Resolved:** `grindSetting` is an optional field on each
  shot. Given, advice can be numeric and the per-bean history is real; left blank,
  advice stays directional. The history is also what the Cameron guard reads.
- Thresholds in `diagnose.py` are calibrated against synthetic traces only — there is
  almost no real trace data yet. Expect to tune them.

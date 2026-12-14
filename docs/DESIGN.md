# System Design — Gaggiuino Profile Advisor

Companion to [`SPEC.md`](SPEC.md). The spec says *what* the system does and why;
this document says *how* it is built: components, flows, concurrency, storage,
failure behaviour, and the decisions behind them.

---

## 1. Context

A single-user tool running on the user's own computer, talking to one espresso
machine on the LAN plus two optional external services.

```mermaid
flowchart LR
    User([User])
    Browser[Browser<br/>laptop or phone]
    subgraph Host["User's computer"]
        CLI[CLI<br/>recommend]
        Web[Web server<br/>+ capture thread]
        Disk[(data/ JSON<br/>on disk)]
    end
    Machine[Gaggiuino<br/>REST API]
    GitHub[(GitHub<br/>community profiles)]
    Vision[Vision API<br/>Anthropic / OpenAI]

    User --> CLI
    User --> Browser --> Web
    CLI --> Disk
    Web --> Disk
    CLI -->|sync / push| Machine
    Web -->|poll status, push| Machine
    CLI -->|git clone| GitHub
    Web -->|photo scan| Vision
```

**Trust boundaries.** The machine is on the local network and unauthenticated — any
LAN device that can reach the web server can also trigger a push (an accepted,
documented trade-off; see §8). Other websites open in a browser on the LAN can't: every
POST is checked for its origin and host (`web.refusal`). The vision API is the only place user content leaves
the network, and only when the user explicitly scans a photo.

---

## 2. Process & deployment model

| Process | Lifetime | Notes |
|---|---|---|
| `recommend <cmd>` (CLI) | One-shot | Reads/writes `data/`; exits. |
| `recommend serve` (web) | Long-running | `ThreadingHTTPServer`; **owns the capture thread**. Started by `./launch` (LAN-bound, detached) or `./serve` (foreground, localhost). |
| capture watcher | Daemon thread inside `serve` | Polls the machine; writes shot records. Dies with the server. |
| `recommend capture` | Long-running, foreground | The same watcher standalone, for debugging/manual sessions. |

There is no daemon or scheduler: shots are only captured while the web server runs.
That is a deliberate simplification — it was built with no SD card, so nothing is lost
that wasn't already unrecoverable, and the user's launcher keeps the server up.

---

## 3. Module architecture

Three layers. Dependencies run downwards, with one known loop: `diagnose` asks
`calibrate` for its thresholds, and `calibrate` reads shots through `diagnose`.

```mermaid
flowchart TD
    subgraph Interfaces
        cli[cli.py]
        web[web.py]
    end
    subgraph Domain
        engine[engine.py<br/>recommendation]
        shape[shape.py + matching.py<br/>profile shape & scoring]
        machine[machine.py<br/>machine writes]
        capture[capture.py<br/>shot watcher]
        diagnose[diagnose.py<br/>shot → next change]
        generate[generate.py<br/>profile construction]
        preview[preview.py<br/>commanded curve & comparison]
        taste[taste.py<br/>shape difference → flavour]
        roast[roast.py<br/>roast level from a photo]
        colorimetry[colorimetry.py<br/>sRGB ↔ CIE L*a*b*]
        prefs[prefs.py<br/>your standing offsets]
        calibrate[calibrate.py<br/>coefficients from the log]
        sync[sync.py<br/>library sync]
        vision[vision.py<br/>photo → fields]
    end
    subgraph Storage & util
        store[store.py<br/>coffee library]
        shots[shots.py<br/>shot records]
        ci[coffee_input.py<br/>input shaping]
        val[validation.py<br/>schema + bounds]
    end

    cli --> engine & machine & sync & store & shots & ci & val & calibrate
    web --> engine & machine & capture & diagnose & vision & store & shots & ci & calibrate & preview
    engine --> store & shape & generate & calibrate
    machine --> sync & val
    capture --> shots
    diagnose --> shape & calibrate
    generate --> shape
    preview --> shape & matching & engine & machine & shots & taste
    matching --> taste
    roast --> colorimetry & shots & store
    engine --> prefs
    calibrate --> diagnose & shots & store
    sync --> val
    store --> ci
    vision --> ci
```

| Module | Responsibility | Deliberately *not* responsible for |
|---|---|---|
| `engine.py` | Pure recommendation logic: coffee → recommendation. | I/O to the machine; user interaction. |
| `machine.py` | All machine **writes** (import/select/delete) + bounds gate. | Deciding *what* to push. |
| `capture.py` | Detecting and assembling a shot from live telemetry. | Interpreting the shot (that's `diagnose.py`). |
| `diagnose.py` | Reading a finished shot into one next change. | Capturing it, or storing the verdict. |
| `generate.py` | Building a profile from a brew intent, and self-checking it. | Pushing it, or deciding it beats the library's. |
| `preview.py` | The curve a profile commands, and the library graded against one bean. | Predicting the shot. |
| `taste.py` | Turning a *difference* in shape into a claim about flavour. | Absolute claims about a cup. |
| `roast.py` | Measuring roast level from a photo: card detection, L*a*b*, scoring. | Opening files, and any claim without a reference card. |
| `colorimetry.py` | sRGB ↔ CIE L*a*b*, and the white-balance correction. | Pixels, images, I/O of any kind. |
| `prefs.py` | Your standing temperature and ratio offsets. | Learning anything, ever. |
| `calibrate.py` | Summary statistics over the shot log, with their evidence. | Fitting anything, or storing a value it did not derive. |
| `sync.py` | Fetching + normalizing the profile libraries (both directions). | Choosing profiles. |
| `vision.py` | Image → normalized form fields. | Recommending. |
| `store.py` / `shots.py` | JSON persistence + identity. | Business rules. |
| `coffee_input.py` | Parsing loose human input into a coffee dict. | Persistence. |
| `validation.py` | JSON-schema validation + safety bounds. | Anything domain-specific. |

`engine.py` imports `store` lazily inside a function purely to keep the dependency
one-directional and import-time light.

---

## 4. Core flows

### 4.1 Recommendation

```mermaid
sequenceDiagram
    participant U as User (CLI/web)
    participant CI as coffee_input
    participant S as store
    participant E as engine
    participant Sh as shape + matching
    U->>CI: raw fields (name, roast, date…)
    CI->>CI: parse process / DD-MM date / altitude
    CI-->>U: coffee dict
    U->>S: save_coffee (library)
    U->>E: recommend(coffee, profiles, data_dir)
    E->>E: Stage 1 roast → base temp/ratio
    E->>E: Stage 2 freshness → process → altitude → roaster ratio
    E->>E: clamp 88–96 °C, round 0.5 → dose/yield
    E->>Sh: brew_intent(coffee, temp, yield, freshness, altitude)
    Sh->>Sh: describe() every profile from its phases alone
    Sh-->>E: ranked profiles + per-profile strengths/weaknesses
    E->>E: Stage 0 — a sane logged shot for this bean overrides the pick
    E-->>U: profile + params + rationale + two explained alternatives
```

Stage 2 is an ordered pipeline of small pure functions threading
`(temp, ratio, notes)`. No modifier changes the profile choice directly — they
shape the *brew intent*, and the intent is scored against every profile's
measured shape. That indirection is what makes the output explainable and what
keeps the recommendation the best profile actually in the library rather than a
name that may not be there.

Stage 3 lives in two modules: `shape.py` reduces a profile to what it does
(bloom seconds, gentle-start seconds, peak pressure, decline, responsive exits,
authored yield/temperature, safety), and `matching.py` scores those features
against the intent on a 0–100 scale. Unsafe profiles and 300 g filter brewers
are excluded rather than ranked low.

### 4.2 Library sync

Two sources, one normalization, **two outputs per profile**:

```mermaid
flowchart LR
    GH[GitHub community branch<br/>sparse git clone] --> N[normalize_profile]
    M[Machine GET /api/profile] --> N
    N --> V{validate +<br/>bounds check}
    V -->|pass| Norm[data/profiles/&lt;source&gt;/<br/>normalized — for the recommender]
    V -->|pass| Raw[data/profiles/_raw/&lt;source&gt;/<br/>original firmware JSON — for pushing]
    V -->|fail| Skip[log + skip]
```

Keeping the **raw firmware JSON** is the key decision here (§9.3): the normalized
shape is lossy, so a profile can only be pushed back faithfully from the original.

### 4.3 Push (import under the coffee's name, with the recommendation baked in)

```mermaid
sequenceDiagram
    participant U as User
    participant W as web/cli
    participant Mc as machine.py
    participant G as Gaggiuino
    U->>W: Push (dry run by default)
    W->>Mc: prepare_push(source, name, bean, params)
    Mc->>Mc: build the final body, bounds-check it, replace or new version?
    Mc-->>W: final profile + bounds + describe_push()
    W-->>U: preview: new name, temp/yield/recipe diff, bounds
    U->>W: explicit confirm
    W->>Mc: push_prepared(prepared)
    Mc->>Mc: bounds(normalized) + bounds(every number in the final body)
    Mc->>G: POST /api/profile  (name + params applied)
    Mc->>G: POST /api/profile-select/{newId}
    Mc->>G: DELETE /api/profile-select/{id}  (what it replaces)
    Mc->>Mc: keep a copy in profiles/pushed/
    Mc-->>U: "Imported and selected 'Coffee · Roaster' [temp 93→94.5 °C · yield 36→54 g]"
```

Overrides touch only `waterTemperature`, `globalStopConditions.weight`, and `recipe`.
**Phase arrays are never rewritten** — the profile's pressure/flow *shape* is what
makes it that profile, and the engine has no opinion on it.

### 4.4 Shot capture

```mermaid
sequenceDiagram
    participant W as Watcher thread
    participant G as Gaggiuino
    participant S as shots.py
    loop 1 Hz idle / 4 Hz active
        W->>G: GET /api/system/status
        G-->>W: raw status
        W->>W: _normalize_sample (candidate keys + keep raw)
        W->>W: state machine (§5)
    end
    W->>S: save_shot(coffeeId | _unassigned, trace + summary)
    Note over S: feeds engine Stage 0 next time
```

### 4.5 Photo scan

Browser downscales to ≤1600 px JPEG (cost + latency) → `POST /api/extract` →
`vision.py` builds a strict JSON-only prompt → provider → tolerant JSON extraction →
normalization (canonical process/roast level, units stripped) → fields fill the form
for **user review**. Never auto-recommends.

---

## 5. Shot-detection state machine

Lives in `capture.ShotDetector`, which has no HTTP, no threads and no clock of its
own — it is fed one normalized sample and the time to treat as "now", so
`tests/test_poller.py` drives the whole thing from synthetic streams and a
two-minute stuck switch tests in microseconds. `Watcher` supplies real samples.

The brew switch is a reliable **start** signal and an unreliable **end** one, so the
two edges are not symmetric:

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Idle: not brewing
    Idle --> Recording: brewing for<br/>START_SAMPLES (2) polls
    Recording --> Recording: accumulate;<br/>refresh last_activity on flow
    Recording --> Idle: (a) switch off for<br/>END_GRACE (1.5 s) — no trim
    Recording --> Idle: (b) IDLE_TIMEOUT_S (5 s) with no flow,<br/>once armed — trim to last_activity
    Recording --> Idle: (c) MAX_SHOT_S (120 s) elapsed<br/>— trim to last_activity
```

`brewing` = the explicit flag when present, else `pressure ≥ 1.0 bar or flow ≥ 0.5 ml/s`.
Activity = derived weight flow > 0.2 g/s **or** pump flow > 0.3 ml/s; the weight
derivative is a slope across a 1 s window, because predictive weight at 10 Hz is
mostly noise sample-to-sample. Ending via (b) or (c) **trims** the trace back to
`last_activity`, and duration is computed from the trimmed data — so the flat tail
between the pump stopping and somebody flipping the switch never reaches disk.
Every end logs which condition fired and how many samples it cut.

On finalize, shots shorter than `MIN_SHOT_SECONDS` (5 s) are discarded as flushes.
Yield is the **peak** weight, not the last sample — weight only accrues during
extraction, and a post-shot idle frame reads 0 (a bug the mock-based tests caught).

**The arming guard.** (b) alone would truncate a shot at every pump-off bloom —
seven community profiles soak for 30 s or more, Extractamundo Dos! for 40 s, and a
bloom is *defined* by having no flow and no weight gain. So (b) stays disabled until
`ACTIVITY_ARM_G` (5 g) has reached the cup: during pre-infusion the puck absorbs the
water and almost nothing drips, so the shot is still under the threshold when the
bloom starts and only (a) or (c) can end it. A machine that reports no weight at all
never arms (b) — intended, not a gap; it falls through to (a) and (c).

**Weight arbitrates activity, not pump flow.** Activity is derived weight flow
> 0.2 g/s whenever the machine reports a weight at all, and pump flow > 0.3 ml/s
only as the fallback for a machine that doesn't. If water is really moving through
the puck the cup gets heavier, so a commanded flow with no weight behind it is not
evidence of anything.

That is measured, not assumed. In the real 2026-09-07 shot the websocket kept
pushing frames after the pour finished, repeating `pumpFlow` 2.985 and
`shotWeight` 49.5 — bit-identical — for 60 seconds. The frames were *fresh*, so
`WS_STALE_SECONDS` never caught them, and trusting flow would have held the shot
open for the whole dead tail. Repetition alone can't identify it either: a profile
holding a flat commanded flow legitimately reports the same float for over three
seconds. The disagreement between the two feeds is what gives it away. Replaying
that trace, the rule turns a 90.7 s record with a 60 s tail into an accurate
31.2 s / 49.5 g shot — which also brings it back inside the Stage-0 window.

**A left-on switch is not a fault.** Only `truncated` (the cap) and `overPressure`
go in a shot's `anomalies`. Ending with the brew switch still up used to go there
too, back when it meant five minutes of flat tail glued to a 30-second shot; now
the tail is trimmed before saving, so the record is clean and stop-on-weight
leaving the switch engaged is simply how this machine ends a shot. How a shot
closed is recorded as `endedOn` (`switchOff` / `flowIdle` / `maxDuration`) plus
`trimmedSamples` — `flowIdle` can only fire while the brew flag reads true, so it
says the switch was left on without making the shot untrustworthy.

**A wedge is not a shot.** With the switch stuck on and no flow at all, (c) fires and
the trace trims back to its start, so `MIN_SHOT_SECONDS` rejects it rather than filing
minutes of pressure and zero grams as a shot. The fault is not lost: the over-pressure
watch reports it live in `_warnings`, and the discard logs at warning level when the
trace spent real time above the ceiling.

**Schema tolerance.** `_normalize_sample` maps several candidate key names per metric
*and* retains the raw dict; the first successful poll logs the real field names. This
is deliberate: the live `/api/system/status` schema is undocumented (§10).

---

## 6. Concurrency & shared state

- `ThreadingHTTPServer` → one thread per request; handlers are short and mostly
  file-I/O bound.
- One **daemon** watcher thread. It never raises out of its loop: every poll is
  wrapped, and a failure marks the machine offline and backs off.
- Watcher ↔ HTTP handlers share only a small snapshot (`online`, `capturing`,
  latest sample, last shot) guarded by a `threading.Lock`. `GET /api/machine` reads a
  copy; no handler mutates watcher state.
- **Active coffee is passed via a file**, not shared memory: handlers write
  `data/state/active_coffee.json`, the watcher reads it at shot start. This keeps the
  CLI, the web server, and a standalone `recommend capture` consistent without IPC.
- Every read-change-write of the shot log holds `jsonfile.lock`, across threads and
  across a `recommend` command run beside the server. Files are replaced in one step,
  so a crash leaves the old one whole. Coffee records are replaced the same way but
  not locked: one person edits them, and the last save wins.
- A shot that can't be saved stays in the watcher's memory, is retried every 30 s,
  and shows as a warning on the page.

---

## 7. Storage & identity

Plain JSON on disk; no database (§9.1).

```
data/
  coffees/<bean-slug>.json          bean identity (no roast date — that's per bag)
  profiles/{stock,community}/       normalized, for the recommender
  profiles/generated/               built for a bean by generate.py
  profiles/pushed/                  what was last sent under each name (what a shot ran on)
  profiles/_raw/<source>/           firmware JSON for each of the above, for pushing
  shots/<coffeeId>.json             {coffeeId, shots:[…]}  (+ _unassigned.json)
  state/active_coffee.json          which coffee the next shot belongs to
```

**Two identities exist and this matters:**

| Id | Shape | Used by |
|---|---|---|
| Bean slug | `slugify(name + roaster)`, date-independent | Coffee library, shot files, active coffee |
| Recommendation id | `slug(name)-<date>` | A single recommendation's `coffeeId` |

Shots are filed under the **bean slug** so a coffee's history survives new bags.
`engine._shot_lookup_ids` therefore checks both ids, and the history fast-path only
fires when the logged shot actually names a profile. Slugs are Unicode-safe, so Hebrew
and CJK names round-trip (`\w` is Unicode-aware in Python 3).

---

## 8. Safety architecture

Defence in depth, because this drives a mains-voltage boiler:

| Layer | Mechanism |
|---|---|
| Default posture | Recommending never contacts the machine. Push needs `--apply` / a two-step confirm. |
| Visibility | The confirm shows the exact profile JSON *and* the before→after diff. |
| Bounds (input) | Sync validates + bounds-checks; malformed profiles are skipped, not stored. |
| Bounds (output) | `push_profile` checks the **final firmware body**, the JSON that is sent: temperatures (overall and per phase), where each ramp starts and ends, pressure limits, skipped phases, dose and weight. The normalized copy leaves some of those out, so checking it alone is not enough. |
| Blast radius | Only profile import/select/delete. Never setpoints, PID, boiler, scales, display. |
| Reads | Capture is `GET`-only. |
| Network | Localhost by default; `./launch` opts into LAN exposure (documented trade-off). |

Two bounds ranges exist on purpose: `validation.py` holds the **hard safety** range
(85–98 °C), while `engine.py` clamps its own *suggestions* to a tighter sane band
(88–96 °C). The outer gate stays authoritative for anything pushed.

---

## 9. Key decisions & trade-offs

**9.1 JSON files, no database.** Data is small (dozens of coffees, hundreds of shots),
single-user, and benefits from being diffable and hand-editable. Cost: no queries or
transactions — accepted; revisit if shot volume grows into the thousands.

**9.2 Rule-based, not ML.** With few coffees and almost no outcome data, a model would
be dressed-up guessing. Rules are explainable, which *is* the product (the rationale).
The learned system is a separate future project that consumes this one's output.

**9.3 Preserve the raw firmware JSON.** Normalization is lossy (phase target objects,
curves, stop conditions). Round-tripping normalized → firmware would be a fragile
inverse mapping. Keeping the original means push only overrides named fields. Cost: a
second copy per profile, and a re-sync is required before pushing.

**9.4 Capture live instead of reading machine history.** No SD card ⇒ `/api/shots/*`
doesn't persist. Polling live telemetry is SD-independent and gives control over
sampling. Cost: shots are only recorded while the server runs, and fidelity is bounded
by the poll rate (~4 Hz). Confirmed on firmware `15a737d`: `/api/shots`,
`/api/shot/{id}` and `/api/history` all 404, so there is no history to read even
if we wanted it — nothing can be backfilled after the fact. That firmware also
sends no flow field, so traces carry pressure/temperature/weight only.

**9.4a The machine address is configuration, not a constant.** `gaggiuino.local`
is mDNS and doesn't resolve on hosts without an mDNS resolver, which is how the
listener spent its whole life silently disconnected. The address now resolves
flag > `$GAGGIUINO_MACHINE_HOST` > `data/state/machine.json` > `gaggiuino.local`,
is settable from the web UI, and `capture.Watcher` reports *why* it can't connect
rather than only that it isn't connected — an unreachable machine and an idle one
must never look the same.

**9.4b Mains power is switched, machine settings are not.** The "Start machine"
button controls the Tuya smart plug the machine is plugged into — upstream mains
only. The `CLAUDE.md` exclusion on temperature setpoints, PID and other
safety-relevant machine settings is untouched; once power is applied the
Gaggiuino firmware is still the only thing controlling the boiler.

The safeguard lives in `power.PowerGuard`, not in the UI: power cuts after 45
minutes with no deliberate activity. The subtlety is what counts as activity —
the page polls `/api/machine` every 2 seconds, so that endpoint deliberately
does **not** call `touch()`. If it did, an open browser tab would keep a boiler
energised indefinitely, which is the exact failure the timeout exists to
prevent. Only real actions defer it: powering on, a recommendation, a push,
setting the active coffee, assigning a shot.

The guard never switches anything on shutdown — restarting the service after a
code change must not kill a live session — and on startup it adopts a plug
that's already on rather than touching it.

Local keys are credentials: `data/state/power.json` is owner-only and
gitignored, `PowerGuard.snapshot()` is redacted by construction, and tinytuya's
wizard output (`devices.json` and friends) is gitignored too.

**9.5 A local server, not a hosted page.** The UI needs the local profile library, the
LAN machine, and the Python engine. A hosted artifact could do none of those.

**9.6 Fill-and-review for photo scan.** Vision misreads (especially roast level, which
drives everything). The user reviews before recommending. Cost: one extra click.

**9.7 Provider-switchable vision via raw HTTP.** Two small request builders instead of
two SDKs keeps dependencies at `httpx` + `jsonschema`.

**9.8 Replace-on-push.** One profile per coffee keeps the machine list clean; the cost
is a delete call, which sits behind the same confirm.


**9.12 The UI is built around the shot, not the coffee.** The page had grown by
accretion — recommender form, brewing card, power, shots, diagnosis, then tabs on
top — and led with a nine-field form used about once a week. The daily loop is
pull → taste → change one thing, so that is the home screen and the recommender
sits behind a button. Recent shots collapse to one line each. Setup moved behind
a settings sheet.

Two implementation notes that matter. The status poll runs every 2 s and used to
re-render the shot list wholesale, which would wipe a half-typed tasting note now
that rating is the primary interaction; `renderShots` therefore re-renders only
when the data actually changed and never while a field inside has focus. And the
verdict's action button is driven by `diagnosis.suggested`, which `diagnose.py`
emits **only** for recipe changes — `web.py` and `cli.py` must persist that key
when they store a verdict, or the button silently disappears (it did, once;
there's a test).

Single dark palette rather than light/dark tokens: committing to one look is what
makes it read as designed. English only — the i18n indirection and the RTL
machinery went with Hebrew, but `dir="auto"` stays wherever coffee names render.

**9.11 Embed the machine's own UI rather than rebuild it.** The Gaggiuino serves
a React SPA with live graphs, its profile list and its settings, maintained
upstream and shipped with the firmware. Our page frames it in a third tab instead
of reimplementing any of it: the features arrive for free and stay correct across
firmware updates, and a plain iframe (no proxying, no asset rewriting) means an
upstream change can't break us. It loads lazily — the bundle is ~471 KB — and
falls back to our own "can't reach the machine" message when the watcher reports
it offline.

The boundary this preserves is worth stating plainly. `CLAUDE.md` forbids **this
tool** writing temperature setpoints, PID, scales or boiler config, and it still
doesn't: framing the vendor's page is the user driving the vendor's app, exactly
as if they'd typed its address. Every HTTP call our code makes to the machine is
a `GET`, with the single exception of `machine.push_profile`, and
`test_nothing_writes_to_the_machine_outside_push_profile` walks the source and
fails the suite if that ever stops being true. `machine.ws_listen` is covered by
a companion test asserting it sends only the websocket handshake and nothing
after it.

**9.9 Flow is reconstructed, not measured.** Firmware `15a737d` sends no flow
field, and every grind heuristic is written in terms of flow. But its predictive
weight *is* derived from pump flow, so `diagnose.derive_flow` differentiates the
weight curve back into g/s and compares it against the ml/s a profile commands
(1 ml water ≈ 1 g). Differentiation amplifies noise, which is why capture was
moved to 10 Hz: at the old 3 Hz a one-second event was three points.

That 3 Hz was self-inflicted, in three ways now fixed — `_fetch` opened a fresh
TCP connection per poll (27 ms vs 1.6 ms reusing one); `_run` waited a full
interval *after* the request rather than subtracting time already spent; and the
cadence was chosen at the top of the loop from stale state, so the iteration that
started a shot still waited a full idle second, putting a 1 s hole exactly where
the pressure ramp lives. Each shot now records the rate it actually achieved
(`sampleRateHz`), because the ESP32's real ceiling is still unmeasured.

**9.10 Diagnosis names one change.** Dialling in is sequential: change three
things at once and the next shot can't say which mattered. Two guards are
load-bearing — channeling never produces a grind recommendation (it's
distribution, and finer makes it worse), and after two consecutive "finer"
verdicts the advice switches away from the grinder entirely, because past the
yield peak finer grinds extract *less* (Cameron et al. 2020). A curve also can't
taste anything, so direction comes from taste words mined out of the shot's
notes; absent those, the verdict stays on flow and says so rather than guessing.

**9.13 The websocket enriches REST; REST stays the authority.** `/api/system/
status` reports a flat `weight: 0.000000` for the whole of a real shot and has
no flow field, yet the machine's own UI graphs both live — so the numbers exist,
on `/ws`, whose protocol is unpublished. Rather than move capture onto an
undocumented socket wholesale, `_WsFeed` listens in the background and overlays
whatever fields it recognises onto each REST sample. Shot *detection* — start,
end, `brewSwitchState`, the plateau and duration guards — never touches it.

The asymmetry is the point. A `/ws` that is silent, slow, renamed by a firmware
update, or malformed leaves the sample byte-for-byte as it was, and capture keeps
working exactly as it did before; a test pins that. What is gained is that the
moment the socket does carry weight and flow, every shot records them with no
further change. Each shot stores a `source` block naming the feed behind each
number and one raw frame of each, so the next surprise is answerable from a
stored file rather than by burning another shot to find out.

**9.14 A yield you can type outranks one the machine estimates.** The websocket
may not deliver, and dialling in without a yield is dialling in blind — no ratio,
no average flow, and a diagnosis reduced to guessing from elapsed time. The
shot-feedback row therefore takes a yield in grams beside the grind setting, and
`diagnose.summarize` prefers it over anything measured. A scale on the drip tray
is better ground truth than a prediction anyway; this is the floor under the
whole feature, not a fallback.

**9.15 Zero is not a measurement.** A column of nothing but `0.0` is a sensor
that never reported. Reported as a number it becomes a 0.0 g yield the app
states as fact, and a flat line drawn along the chart's axis that looks like
data. `_ShotBuilder._peak` returns `None` for such a column and
`downsample_trace` omits it, so the app says "I don't know" where it doesn't.

**9.16 The machine's selected profile beats the recommended one.** `_start_meta`
used to file a shot under the profile the app suggested. They agree until the
touchscreen is touched, and then the shot is labelled with a profile it never
ran on — and diagnosed against that profile's commanded flow, which is worse
than not diagnosing it. The live `profileName` wins; the recommendation is the
fallback for a machine that reports no name; and the shot-feedback row carries a
picker so a wrong guess is one click to correct, which re-runs the diagnosis.
Resolution is by *name* across both local libraries (`machine.resolve_profile`),
because a shot's source is `"machine"`, which is not a library.
**9.17 Turbo is a second archetype, not a second set of weights.** A light
roast wants one extreme or the other — a long gentle soak, or coarse and fast —
and `_ARCHETYPE_INTENT` now holds both. What blocked turbo was not the scoring
weights but `shape.describe`: `neverPressurized` fired below
`WORKING_PRESSURE_BAR = 6.5`, so a deliberate 6-bar shot was classified as
filter coffee and scored 0 on peak pressure. `matching.score` keys the peak
branch on the new `ESPRESSO_FLOOR_BAR = 3.0` instead — below that a profile
genuinely isn't espresso (`Filter 2.1` at 1 bar, the `F3.0` brewers at none),
and above it the ordinary distance function applies.

The two branches are **not** ranked against each other. They score against
different intents, so the branch with the easier target always produces the
bigger number and "take the global best" would be meaningless. Classic always
supplies the recommendation; the turbo winner is a *forced alternative*, using
the guaranteed-slot pattern `_build_alternatives` already had for filter-style
profiles, and it carries its own ratio and its own grind instruction because it
is a different shot, not a variation on the same one.

**9.18 A generated profile reaches the machine through the existing push path,
or not at all.** `generate.py` is the only module that writes phase data no
human reviewed, which makes a second write path the thing most worth refusing.
So `sync.denormalize_profile` inverts `normalize_profile`, a generated profile
is written to `data/profiles/generated/` (and `_raw/generated/`), and pushing it
is the ordinary load-by-name path: same `bounds_check`, same diff preview, same
explicit confirmation. Persisting it is not a convenience — without it, a shot
pulled on a generated profile can't be resolved back to its commanded flow and
`diagnose` silently drops to elapsed-time guesswork.

`generate.self_check` is deliberately stricter than `validation.bounds_check`,
because nobody read these phases: 10 bar rather than 12, 8 ml/s rather than 10,
a positive duration on every phase, a total between 15 and 120 s, and a reject
if `shape.describe` reports anything unsafe. And the generated profile never
displaces the recommendation — it sits in a second tab beside it, scored by the
same code so the two can be compared honestly.

**9.19 Calibration is bounded statistics, and the boundary is the point.**
CLAUDE.md keeps the Gaussian-process loop out of this project. Calibration was
authorised separately and stays clear of it by construction: `coefficients()`
fits no model, holds no per-bean state, and is recomputed from the shot log on
every call, so the same log always yields the same numbers. Each value is
clamped to a stated distance from the one that ships, gated behind a minimum
sample count, and returned with the evidence for it — how many shots, what they
showed, which limit stopped it.

`data/state/calibration.json` is an audit trail, never a source of values; the
only authoritative thing in it is `enabled`. "Reset" therefore cannot mean
forgetting the numbers, since they would be recomputed immediately — it means
going back to the shipped values and staying there. The engine's own 88–96 °C
clamp and `shape.SAFE_*` sit above all of it and are never calibrated. The
temperature and ratio offsets are the weakest part and are treated that way: a
rating confounds grind, bean and mood with whatever is being measured, so they
move half a degree at a time and stop at 1.5 °C however much data agrees.

**9.20 One definition of "don't trust this shot".** `shots.blocking_anomalies`
is the single place that answers it, and `diagnose`, `engine._usable_shot` and
`calibrate._observations` all ask through it rather than reading
`shot["anomalies"]` themselves — three copies of that check would drift, and a
shot that gets diagnosed but is silently dropped from calibration is the kind of
inconsistency nobody notices for months.

Filtering there rather than at write time is deliberate: it repairs records
already on disk. The refactor that introduced tail-trimming left a real shot
(2026-09-07, 49.5 g in 90.7 s) flagged `switchLeftOn` and therefore undiagnosable,
written under the old rules. Making the *reader* decide what still counts as a
fault recovers it with no migration, and keeps the door open for the next flag
that turns out to have outlived its reason.

**9.21 A setting overwrites; a shot gets a version.** Pushing the same bean at a
different temperature used to leave another profile behind, and the machine keeps
a flat list of names with no history — so two entries called `yirgecshef · Olle`,
identical but for 93°C vs 92°C, were indistinguishable a month later. A push now
compares `structural_key` (the phases, and only the phases) against the family
already on the machine: an exact match is the same shot with new settings and
overwrites it, anything else takes the next version number and both stay. The
line is not invented — `build_push_body` already writes exactly temperature,
yield and dose and documents that it never touches phase data, so "what a push
can change" and "what makes it the same profile" are the same list. Returning to
an earlier shape matches that version rather than inventing an ever-higher one.

Comparing phases directly is safe because they round-trip the firmware unchanged:
the stored `_raw` copy of a pushed profile is byte-identical to what
`GET /api/profile/<id>` returns.

**9.22 Import, select, then delete — in that order.** The firmware refuses to
delete the profile that is currently *selected*, and after a previous push that is
precisely the profile being replaced. The old code deleted first, ignored the
answer, and imported regardless, so the refusal was invisible and a duplicate
appeared instead. Selecting the new copy frees the old one; nothing is removed
until its replacement is safely on the machine, which also removes the
delete-first hazard where a failed import would have left no copy at all.

The delete moved into `delete_profile`, the second and last sanctioned writer
(dry-run unless `confirm=True`), so there is one place that checks whether the
machine obeyed and one place the read-only guard has to allow. A delete that
still fails is now reported in the push result rather than swallowed.

The mock is the reason this reached hardware: it allowed deleting the selected
profile, so replace-on-push passed every test while failing on the machine. It
now models the refusal, and `test_repushing_the_same_shot_overwrites_instead_of_accumulating`
fails against the old ordering.

**9.23 The comparison screen draws what is *commanded*, never what will happen.**
`preview.commanded_curve` reads the phase list and plots the pressure and flow
the machine will ask for. It does not model the puck, because resistance, grind
and channelling are precisely what the rest of the tool refuses to guess at — and
a number presented as a prediction gets believed. The distinction is visible in
the data it reads: Blooming espresso's opening phase is `time: 20000` but also
`pressureAbove: 7` and `waterPumpedInPhase: 65`, and its last phase carries
`time: 0`. So phase lengths are drawn as the ceilings they are, every early exit
is annotated, an open-ended tail is labelled, and the only measured numbers on a
card come from the shot log and are marked as history.

Three reuses keep the screen from becoming a second opinion. It grades through
`engine.recipe_for` — extracted from `recommend` for this — so the screen and the
engine target the same bean. It renders through the existing `shotChart` at a
second size rather than a second renderer, so a profile and a real shot are drawn
by one piece of code. And it identifies "the same shot" with
`machine.structural_key`, the same relation the push path uses to choose between
overwriting and versioning.

That last one earned its keep immediately: your pushed `yirgecshef · Olle` and
`Londinium` have byte-identical phases and differ only in the yield and
temperature baked in at push time. Comparing descriptions missed the pair;
comparing phases catches it, which is why a shot logged under the pushed name
attaches to both cards. They are cross-referenced rather than merged — the pushed
name was chosen on purpose and hiding it would lose that.

Points are spent only where the curve bends: a hold and a linear ramp are two
points each, and only an ease is sampled. Sampling everything at a fixed rate
made one bean's payload 238KB of mostly redundant numbers, against 52KB now.

**9.24 Taste claims are comparative, or they are not made.** The comparison
screen exists to answer "if the recommendation is Blooming espresso, what will
IUIUIU taste like instead?" — and the first version answered a different
question, showing curves and fit scores, which is mechanism rather than
consequence.

`docs/domain-knowledge.md` rules out the absolute form: a curve cannot taste
anything, since a sour slow shot and a bitter slow shot have identical traces.
What survives that is the delta. Hold the bean, grind and dose still, and the
*direction* a shape change moves the cup is documented physics — declining
pressure against a flat 9 bar, peak pressure against clarity, an even soak
against a sharp edge, flow-limited against espresso, authored yield against
concentration. `taste.py` is the single place those claims live, each carrying
the measured difference it rests on so the reader can see what it is made of, and
the screen states that grind moves the cup further than any of them.

Two rules keep it from drifting into horoscopes. Every claim must **reverse**
when the two profiles are swapped — a claim that reads the same both ways is an
opinion about one profile, not a comparison — and there is a test that swaps
every axis and checks it. And below a threshold on each axis nothing is said at
all; near-identical profiles get "much the same cup, grind will matter more than
the choice between them", which is the honest answer.

`matching.differentiator` keeps the phrasing that carries *advice* ("try it if
the shot tastes flat"), because that belongs with a recommendation; the neutral
flavour vocabulary moved to `taste.py` so there is one copy of it.

**9.25 Roast measurement is colorimetry, not classification, and refuses rather
than degrades.** Roast level is the engine's master variable (`_STAGE1` keys
temperature and ratio off it) and until now it was a word typed off a bag label.
Measuring it needs one thing understood: a light roast under tungsten
photographs darker than a dark roast in daylight, so comparing raw pixels across
frames yields confident numbers that mean nothing. Every frame therefore carries
a neutral card of known lightness — it is under the same light as the coffee, so
whatever it comes out is the illuminant, and dividing that out is the whole
mechanism.

No card, no number. `measure` raises, in the same spirit as `_ShotBuilder._peak`
returning `None` for a sensor that never reported. The refusals are: no card
found, the "card" covering most of the frame, nothing clearly brighter than
everything else, and — the one that matters most — **a clipped card**. That last
is specific to the white card the user chose: at L*≈96 it sits just under full
scale, and under warm light its red channel blows before anything else does
(measured: 1.03x full scale at nominal exposure). A clipped card still *looks*
like a good card while its true brightness is unknowable, so it is the one
failure that would be invisible. Hence the protocol's −0.3 to −0.7 EV.

The test that matters is illuminant invariance: one synthetic surface under six
illuminants spanning 1.7 stops must agree within 1.0 L*. It comes back at 0.31.
A control test pins that uncorrected pixels of the same frames disagree by more
than a roast bucket, so the gate cannot pass as a no-op.

Two structural choices carry their weight. The measurement core never opens a
file — it works on a plain pixel buffer, so the entire pipeline is exercised on
synthetic images in-test and the suite keeps needing no dependencies at all;
Pillow is an optional extra used only by `load_image`. And medians are used
throughout rather than means, so chaff, debris and oil highlights cannot drag the
number: a separate `specularFraction` reports the sheen instead, which is a real
dark-roast signal that lightness alone misses.

**9.26 Web images are quarantined, permanently.** Labelled images imported from
the web are stored `trusted: false` and never reach `score`. Two independent
reasons, either fatal alone: their lighting is unknown, so an un-normalised L* is
not on the same scale as a measured one and would corrupt the anchor with numbers
that are not measurements; and their labels are one roaster's opinion, in a
domain where roasters demonstrably disagree — this project exists partly because
a bag sold as light roast has medium-brown beans. `load_references` carries that
reasoning in its docstring, addressed to whoever later wants to promote them.

**9.27 You can overrule the engine, and the most specific instruction wins.**
Three tiers, all landing on the same Stage 2c step in `engine.recipe_for`, applied
after every modifier and before the hard clamp:

| Tier | Form | Where it lives |
|---|---|---|
| One-off | absolute | the push modal's editable fields, or `--temp/--ratio/--dose` |
| Per bean | absolute | `preferredTemperatureC` / `preferredRatio` / `preferredDoseGrams` on the coffee record |
| Standing | offset | `data/state/preferences.json` |

Per field, independently: a bean's pinned temperature ignores the standing
offset — "this bag runs at 93" means 93, not 93 minus your global degree — while
its unpinned ratio still takes it. A one-off takes the same route as a pinned
value, written onto the in-memory coffee and never saved, so a one-off and a
preference are the same instruction with different lifetimes rather than two
code paths that could disagree.

Deliberately not folded into `_apply_roaster_ratio`: that weighs the *roaster's*
opinion and may decline it when it disagrees by more than 0.5. Yours is not an
opinion to be weighed.

**The clamp still binds, and says so.** An override outside 88–96 °C is held at
the limit *with a note naming the number you asked for*. A safety limit that
silently rewrites your input is worse than one that refuses, because you would
never learn it happened. `machine.push_profile`'s 85–98 °C check on the final
body is unchanged and still the last line.

**9.28 A standing offset replaces the learned one rather than stacking.**
`calibrate.py` moves the same lever from your rated shots. Applying both counts
one preference twice by two routes: you set −1 °C, you rate the resulting shots
well, calibration learns −1 °C from those ratings, and the total drifts to −2 °C
with nothing on screen explaining it. So for a field with a standing manual
offset, the learned offset for that field stands down and both the rationale and
the Settings panel say so — per field, so a temperature preference does not
silence what your shots say about ratio.

The converse holds too: preferences never feed `calibrate`, which reads the shot
log and nothing else. An override is an instruction; the rating you give the
resulting shot remains the only feedback signal. A test asserts `coefficients()`
is byte-identical with and without preferences set.

Found while testing: `_parse_ratio("1:0")` returned `0.0` rather than `None`, so
a typed "1:0" would have produced a zero-gram yield — blocked at push time by the
bounds check, but it should never have been recommended. The parser now rejects
non-positive ratios, which hardens every caller, since all of them ultimately
take a ratio someone typed.

---

## 10. Failure modes & degradation

| Condition | Behaviour |
|---|---|
| Machine offline | Watcher marks offline, backs off, keeps looping; UI shows "machine offline"; push returns a readable error. Recommending is unaffected. |
| Profile never synced | Push returns `needs_sync` and the confirm button is disabled, with a re-sync hint. |
| Out-of-bounds profile | `blocked` — nothing sent. |
| No vision API key | `/api/extract` returns a clear 400; the rest of the app is unaffected. |
| Malformed community profile | Skipped at sync with a warning; never stored. |
| Machine status schema differs | Metrics fall back to candidate keys; raw keys are logged and stored so nothing is lost. |
| No active coffee set | Shot saved as `_unassigned`, assignable later. |
| Corrupt JSON on disk | Readers catch and skip rather than crash. A damaged shot file is renamed `*.damaged-N` before a new one is started, never overwritten. |
| Machine lost mid-shot | After 10 s without a reading the shot ends at its last one, flagged `truncated`. |
| Shot can't be saved | Kept in memory, retried every 30 s, shown as a warning. |

---

## 11. Unverified assumptions (highest-risk area)

The machine has never been reachable from the development environment, so the
following are **inferred from documentation** and encoded in `tests/mock_gaggiuino.py`:

- the field names in `GET /api/system/status` and whether a brew flag exists;
- the profile **id** key in `/api/profiles/all` (`id` / `profileId` are both handled);
- whether `POST /api/profile` returns the new id (there is a re-list fallback);
- `POST|DELETE /api/profile-select/<id>` as select/delete;
- the firmware's maximum profile-name length (capped conservatively at 25 chars).

The client is written defensively around each. When the real machine is first used,
a mismatch should be a small change in the client *and* the mock — and the existing
tests then re-verify the whole mechanism.

---

## 12. Testing strategy

| Layer | Approach |
|---|---|
| Roast colorimetry | `tests/test_roast.py` — synthetic frames rendered in L\*a\*b\* and pushed through simulated illuminants. Gate: illuminant invariance. No camera, no image library. |
| Shot detection | `tests/test_poller.py` — `ShotDetector` driven by synthetic status streams: normal shot, dead tail, 32 s bloom, stuck switch, missing fields. No network, no threads, no wall clock. |
| Pure logic | `tests/test_offline.py` — name building, param bake-in, safety guards, sample normalization, trace summary, store round-trips. No network. |
| Machine interaction | `tests/test_integration.py` — the **real** push and capture code driven against `tests/mock_gaggiuino.py`, asserting the machine's resulting state (named, selected, params applied, replaced) and a recorded shot. |
| Manual | Run the mock and point the app at it (`--machine-host 127.0.0.1:9876`), `POST /_sim/brew`. |

The mock is the executable form of §11: it encodes our assumptions so they can be
challenged in one place. Runner: `python tests/run_all.py` (no pytest required).

---

## 13. Extension points

- **Phase 2 — grind feedback.** Everything it needs now exists: the programmed profile
  (what the shot *should* do) and the captured trace (what it did). It slots in as a
  new pure module consuming `shots.list_shots` + the profile, mirroring `engine.py`'s
  shape: pure function, explained output. No changes to capture or storage expected.
- **Phase 3 — per-bean optimization.** A separate project; this system is its
  cold-start prior and its data source (shot traces keyed by bean).
- **New machine parameters.** Add to `build_push_body` overrides + the final bounds
  check; the confirm diff picks them up automatically.
- **New recommendation signals.** Add an `_apply_*` pure function into the Stage 2
  chain; it composes without touching the rest.

---

## 14. Limits & tuning

| Knob | Value | Where |
|---|---|---|
| Idle / active poll | 1 Hz / 4 Hz | `capture.Watcher` |
| Brew thresholds | 1.0 bar, 0.5 ml/s, 2 samples, 1.5 s grace, 5 s min | `capture.py` |
| Shot-end activity | 0.2 g/s weight flow, 0.3 ml/s pump flow, 1 s slope window | `capture.py` |
| Shot-end timers | 5 s idle timeout (armed at 5 g), 120 s cap | `capture.py` |
| Safety bounds | 85–98 °C, 0–12 bar, 0–10 ml/s | `validation.py` |
| Suggestion clamp | 88–96 °C | `engine.py` |
| Generated-profile limits | 10 bar, 8 ml/s, 15–120 s total | `generate.py` |
| Calibration clamps | ±40 % (diagnosis), ±1.5 °C, ±0.30 ratio | `calibrate.py` |
| Calibration minimums | 8 shots (diagnosis), 6 per roast level | `calibrate.py` |
| Roast card detection | ≥1.5% of frame, ≤60%, ≥20 L* brighter, ≤2% clipped | `roast.py` |
| Roast working size | 512px long edge, clip flags carried through | `roast.py` |
| Standing preference | ±3 °C, ±1.0 ratio | `prefs.py` |
| Profile name cap | 35 chars (version suffix reserved inside it) | `machine.py` |
| Max request body | 12 MB | `web.py` |
| HTTP timeouts | 1.5 s status, 8 s push, 60 s vision | `capture` / `machine` / `vision` |

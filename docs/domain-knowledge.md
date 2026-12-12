# Domain knowledge — brewing logic and profile mechanics

This is the reasoning the recommendation engine should encode. It's
first-principles espresso extraction theory, applied to Gaggiuino's
phase-based profile model.

## The one variable that matters most: solubility

Roast level is the dominant driver, because it determines how readily the
coffee gives up its solubles:

- **Light roasts** are dense and structurally intact. They resist water,
  hold onto solubles, and are prone to channeling if the puck isn't
  saturated evenly first.
- **Dark roasts** are porous and give up solubles fast. They over-extract
  easily and turn ashy/bitter above roughly 93°C.

Every other coffee attribute below is a secondary adjustment on top of
this primary axis.

## Roast level → temperature and ratio (starting point, not gospel)

| Roast level | Temp | Ratio | Notes |
|---|---|---|---|
| Light | 94°C | 1:2.75 | Dense and hard to extract; wants heat, a wide ratio and a long gentle start. |
| Medium-light | 93.5°C | 1:2.5 | Still fairly dense, still rewards even saturation. |
| Medium | 93°C | 1:2.5 | The most forgiving place to start a new bag. |
| Medium-dark | 92°C | 1:2.25 | Porous, extracts fast; wants a shot that eases off at the end. |
| Dark / 80-20 blends | 91°C | 1:2 | Heat above ~93°C turns dark roasts ashy, robusta especially. |

Evidence for each number is in [research-sources.md](research-sources.md).

## How a profile is actually chosen

The engine does **not** map a roast level to a profile *name*. Names lie: the
community library has profiles whose behaviour has nothing to do with what
they're called, and any name-based mapping degrades silently the moment the
named profile isn't synced.

Instead, `shape.py` measures what each profile in the library actually does:

- **bloom seconds** — the longest quiet non-first phase (pump off, or under
  2 bar / 0.35 ml/s) that something louder follows
- **gentle start seconds** — time before the shot first reaches working
  pressure (6.5 bar)
- **peak pressure** — the highest pressure it reaches, whether it targets that
  pressure or exits a flow phase on it
- **decline / eases off** — peak minus finishing pressure, or a flow-controlled
  tail after a real peak
- **responsive exits** — phases that advance on measured pressure/flow rather
  than the clock
- **authored yield and temperature** — what the profile's author built it for
- **safety** — anything outside 85–98°C, 12 bar or 10 ml/s

`matching.py` turns the coffee into a *brew intent* — how long a bloom it wants,
how much low pressure before the ramp, how hard a peak, whether the shot should
ease off — and scores every profile against it on a 0–100 scale. The best score
wins; the next two become alternatives, each explained by the single biggest way
it differs from the pick. Profiles that are unsafe, or that are written to brew
300 g of filter coffee, are excluded outright rather than merely ranked low.

Component weights: bloom 22, gentle start 18, peak pressure 15, authored yield
15, easing off 10, responsiveness 10, authored temperature 10, plus ±4 for a
roast word in the profile's name. They're hand-set, not fitted — argue with them
in `matching.py`.

## Secondary adjustments

- **Process (washed / natural / honey / anaerobic):** the weakest-evidenced
  input, so it moves temperature by at most 1°C and the ratio by 0.25. Naturals
  and anaerobics are more porous and more soluble and go boozy when pushed hot,
  so they come down 1°C. Washed coffees are cleaner and more acid-forward and
  take a slightly wider ratio. **An unstated process changes nothing** — the
  engine never assumes washed and never claims a process the bag didn't state.
- **Days off roast:** freshness windows are per roast level, because darker
  roasts are more porous and finish degassing sooner (dark/medium-dark 5–90
  days, medium 8–60, light/medium-light 12–45). Under the window, the coffee is
  still gassy: the intent asks for a longer bloom and a longer gentle start, and
  confidence drops to low — but freshness **never overrides** the profile
  choice, it only shifts what shape is wanted. Over the window, temperature
  drops 1°C and the intent prefers a shot that eases off.
- **Altitude:** a rough density proxy. 1500m+ adds 0.5°C and asks for a longer
  gentle start; ≤1200m trims 0.5°C. It reinforces the roast level rather than
  acting as an independent signal.
- **Dose vs. bag's suggested ratio:** if the roaster's own bag specifies a
  ratio, treat it as a strong prior — roasters know their own beans. The engine
  adopts it verbatim when it's within 0.5 of the roast-level recommendation, and
  otherwise keeps its own but says the bag's is worth a try.
- **A logged shot beats all of it.** If this bean has a captured shot that looks
  sane (12–90 s), the profile it ran on is the recommendation. A 6-second gusher
  is a record of something going wrong, not a result to repeat, so it's ignored.

## Gaggiuino profile structure (what the engine is choosing between)

A profile is: a name, a target temperature, and an ordered list of phases.
Each phase has:

- **type**: `pressure` or `flow` — this choice is the phase's whole
  personality
- **target**: numeric value (bar or ml/s depending on type)
- **duration**: seconds (optional if an exitCondition is used instead)
- **transition**: `instant`, `linear`, or `ease` — how it moves from the
  previous phase's value
- **exitCondition**: what ends the phase — elapsed time, or a
  pressure/flow/weight threshold being crossed

A shot also has a top-level target weight, used for stop-on-weight
(requires predictive, hardware, or BLE scales to be enabled — otherwise
the shot runs until manually stopped or a phase time limit expires).

### Family shapes, in phase terms

These are vocabulary for talking about profiles, not categories the engine sorts
into — it scores the measured features above instead. Several library profiles
sit between two of these.

- **Classic 9-bar**: quick ramp to 9 bar, hold to weight target. No true
  preinfusion phase.
- **Blooming**: low-pressure phase → pump-off soak phase (zero target,
  timed) → ramp to full pressure.
- **Londinium/lever**: fast, hard initial pressure spike ("water hammer"),
  then a declining-pressure phase tapering to roughly 4–6 bar.
- **Filter-style**: single low-pressure, flow-limited phase, long
  duration, high yield ratio.
- **Turbo**: high flow target, low pressure ceiling, short duration.
- **Adaptive**: phases keyed to exitCondition thresholds (pressure/flow
  reached) rather than fixed time — self-adjusts to how the puck is
  actually behaving.

## Grind diagnosis (Phase 2 — implemented in `diagnose.py`)

Compare what the shot *did* against what the profile was *programmed* to do, and
name the single next change.

**The flow problem, and the way round it.** These heuristics are written in terms
of flow, and this firmware has no flow sensor — `/api/system/status` sends
pressure, temperature and weight only. But predictive weight is itself the
firmware's estimate derived from pump flow, so **`dW/dt` reconstructs the flow
curve** in g/s, directly comparable to the ml/s a profile commands (1 ml of
water ≈ 1 g). Differentiating amplifies noise, which is why sample rate matters:
capture runs at 10 Hz during a shot, not the 3 Hz it managed before.

The signals:

- **Actual flow well below what the profile commands, pressure pinned at its
  peak** → too fine, the puck is choking it.
- **Target yield reached early and pressure never approached the programmed
  peak** → too coarse, water ran straight through.
- **A flow spike with a simultaneous pressure sag** → channeling. Water found a
  crack: it runs faster *and* drops the bed's resistance, so the two move
  opposite ways together. This is a distribution/tamp problem — **never
  recommend a grind change from it**, and grinding finer usually makes it worse.
- **On-time and on-yield but the cup is off** → the grinder isn't the lever any
  more; temperature and ratio are.

Judge fast/slow on **flow against the commanded flow, not on total time**. A
profile's phase durations are ceilings, not expectations — Blooming espresso's
sum to 55 s, but its first phase exits on pressure and its soak exits on weight,
so a healthy shot finishes in about half that. Judging on the sum calls every
good shot "fast".

**A curve cannot taste anything.** Pressure and weight say how a shot *flowed*,
never how it *tasted*, and the two diverge exactly where it matters: a slow shot
that tastes sour is channeling, a slow shot that tastes bitter is too fine —
identical traces, opposite advice. Taste words are therefore mined from the
shot's free-text notes (sour / bitter / thin / good). With no taste signal the
diagnosis stays on flow and says so rather than guessing.

**One change at a time.** Dialling in is sequential: alter three things at once
and the next shot cannot tell you which one mattered. The output names a primary
change with its evidence, and a secondary only when the primary isn't grind.

**What the shot is judged against.** Two bases were wrong until the first
properly-measured shot (2026-09-06) exposed them, and both failed the same way —
by counting something the *profile author* chose against the *grinder*.

- **Commanded flow** was "the last flow-controlled phase". On a profile that
  fills at 9 ml/s, blooms, then extracts on pressure (9 bar easing to 3), that
  reads the preinfusion fill as the command and compares water going in against
  coffee coming out. A 1.2 g/s extraction was called "it choked". The rule now
  skips past the last bloom and looks at the last phase that controls anything:
  flow-controlled means there is a commanded flow, pressure-controlled means
  there isn't one and the verdict falls back to the clock. Across the current
  library that returns `None` for the lever-style profiles (Londinium, the Leva
  family, IUIUIU Classic, Stock 9/12 Bar) and a real target for the rest.
- **The clock fallback** used total duration. A profile that soaks for 10 s makes
  every shot on it 10 s longer, so a 46 s shot tripped the 45 s "too slow" line
  and was told to grind coarser. It now uses time since first drop
  (`extractionSeconds`), falling back to the total only when nothing ever
  dripped — which is its own kind of answer.

**The Cameron guard.** Extraction yield versus grind has a *peak*
([research-sources.md](research-sources.md), Cameron et al. 2020) — past it,
finer grinds channel and extract *less*. After two consecutive "grind finer"
verdicts that didn't work, the advice switches to dose and puck prep, because
more of the same cannot help.

## Known API surface

Confirmed against the real machine on firmware `15a737d` with
`recommend probe` — re-run it after a firmware update rather than trusting
this list.

- `GET /` → **the machine's own web UI** (a React SPA, "Gaggiuino web management
  page"). **Gotcha:** the ESP32 stores only a pre-gzipped `index.html.gz` and
  returns `404 Not found` unless the request carries `Accept-Encoding: gzip`. A
  plain `curl` therefore looks like there is no UI at all — which fooled a probe
  in this project until a browser-shaped request proved otherwise. Assets live at
  `/assets/index-*.js` (~471 KB) and `/assets/index-*.css`. No `X-Frame-Options`
  and no CSP, so the page can be embedded in an iframe.
- `GET /ws` → **websocket** (`101 Switching Protocols`), and the answer to
  where weight and flow live. **Protobuf over binary frames** — which is why an
  earlier probe reported an idle socket: the listener yielded only *text*
  frames, and this machine sends none at all. Decoded 2026-09-06 from the
  machine's own JS bundle (`/assets/index-*.js`, ~470 KB gzipped), since the
  ESP32 firmware source is not public. Re-derive it the same way after a
  firmware update; `recommend wsprobe` now prints decoded fields.

  Every frame is an envelope:

  ```protobuf
  message WebSocketMessageDto { string action = 1; bytes data = 2; }
  ```

  Measured idle: ~6.5 frames/s across all actions, of which `d_sensor_snap` is
  ~3.3/s. Two actions carry what REST does not:

  - **`d_sensor_snap` → `SensorStateSnapshotDto`**, pushed continuously. All
    floats: `4 temperature`, `5 waterTemperature`, `6 pressure`, `7 pumpFlow`,
    `8 weightFlow`, `9 weight`; bools `1 brewActive`, `2 steamActive`,
    `12 brewSwitchActive`; `10 waterLevel` uint32.
  - **`d_shot_snap` → `ShotSnapshotDto`**, pushed during a shot, and it carries
    the profile's *commanded* targets alongside what was achieved:
    `1 timeInShot`, `2 pressure`, `3 pumpFlow`, `4 weightFlow`, `5 temperature`,
    `6 shotWeight`, `7 waterPumped`, `8 targetTemperature`, `9 targetPumpFlow`,
    `10 targetPressure`, `11 phaseIndex`. **Every field is a uint32 of tenths** —
    multiply by 0.1, except `timeInShot`, which is ×100 to give milliseconds.

  Other actions seen idle and deliberately not decoded: `d_sys_state`,
  `d_esp_mem`, `d_act_prof`, `d_settings`, `d_prof_dict`, `d_shot_hist_index`,
  `d_service_log`.

  **Proto3 omits a field whose value is zero.** A missing `weight` means zero
  right now, not a missing sensor — so `_WsFeed` merges frames rather than
  replacing its state.

  `advisor.wsproto` decodes this with a hand-rolled varint reader (stdlib-first;
  it is ~100 lines and nothing in it can construct a frame to send).
  `capture._WsFeed` overlays what it decodes onto each REST sample, and **REST
  stays the authority for whether a shot is happening** (`brewSwitchState`), so
  a silent or changed `/ws` degrades to REST-only capture rather than breaking
  it.

- `GET /api/health` → `{"status":"ok"}`
- `GET /api/system/status` — live telemetry. **Returns a single-element JSON
  list of string values**, not an object of numbers:

  ```json
  [{"upTime":"176","profileId":"1","profileName":"IUIUIU Classic",
    "targetTemperature":"93.000000","temperature":"91.982773",
    "pressure":"0.408282","waterLevel":"100","weight":"0.000000",
    "brewSwitchState":false,"steamSwitchState":false}]
  ```

  Those ten keys are the whole surface. **There is no flow field**, so shot
  traces carry pressure/temperature/weight only. Brew detection uses
  `brewSwitchState`; `steamSwitchState` must be excluded or every steam cycle
  logs as a shot.
- `GET /api/settings` — boiler/system/LED settings. Note **`momentarySwitches:
  false`**: the brew switch is a *toggle*, so `brewSwitchState` stays `true`
  until it is physically flipped back. A shot can therefore never end on its
  own, which is why `capture.py` also caps duration and watches for a weight
  plateau.
- `GET /api/settings/scales` — `{"hwScalesEnabled": false, "btScalesEnabled":
  false, "forcePredictive": true}` on this machine: weight is **predictive**,
  estimated from flow, with no physical scales.

  **Corrected 2026-09-06.** This document previously said predictive weight
  rises during a real extraction. It does — *on the touchscreen*. It does **not**
  appear on `/api/system/status`, whose `weight` field reads a flat
  `"0.000000"` from the first sample to the last. Three recorded shots make the
  point: 429, 608 and 717 consecutive samples, every one of them non-null and
  every one of them exactly zero, across a 44 s, a 114 s and a 244 s shot. The
  2026-09-05 reading was attributed to a blocked puck; it wasn't. **REST
  `weight` is not the predictive shot weight.**

  Two consequences. Predictive yield has to come from somewhere else — it is on
  `/ws`, as `SensorStateSnapshotDto.weight` and `ShotSnapshotDto.shotWeight`
  (see below) — or be typed in by hand, which the shot-feedback row now allows.
  And a column of nothing but zeros must never be reported as a measurement of
  zero: `capture._ShotBuilder._peak` returns `None` for one, and
  `diagnose.downsample_trace` omits it from the plot rather than drawing a flat
  line along the axis.

  The stop-on-weight target that `machine.build_push_body` writes into
  `globalStopConditions.weight` is unaffected — the firmware acts on it
  internally — so keep writing it.

  The consequence for shot capture is subtler: **weight cannot rise while the
  pump is off**, and a bloom is exactly that. Seven library profiles soak for
  30 s or more — Blooming espresso (30 s), which the engine picks for every
  light roast, and Extractamundo Dos! at 40 s. So `capture.WEIGHT_PLATEAU_SECONDS`
  must stay comfortably above the longest soak (it is 60 s) or the
  weight-plateau rule ends a light-roast shot mid-bloom.
- `GET /api/profiles/all` — profiles on the machine, `[{"id":1,"name":...,
  "selected":"true"}]`. Integer `id`; `selected` is the **string** `"true"`;
  names of at least 35 characters are accepted. This is the list `machine.
  list_profiles` reads for the per-shot profile picker, cached to
  `data/state/machine_profiles.json` so it answers with the machine off.
- **There is no `GET /api/profile`.** `sync.sync_stock` used it, got nothing,
  and reported success — which is why `data/profiles/stock/` sat empty. The
  summaries come from `/api/profiles/all` and each full profile from
  `/api/profiles/<id>`.
- `GET /api/shots/latest` → `[{"lastShotId":0}]` — the SD card holds no shot
  history on this machine, so there is nothing to fall back on when live capture
  misses something.
- `POST /api/profile` — push a profile (see `CLAUDE.md` safety section first)
- `POST|DELETE /api/profile-select/<id>` — select / remove
- **No shot-history endpoints exist.** `/api/shots`, `/api/shot/{id}`,
  `/api/history` all 404 on this firmware, which is why shots are captured live
  from `/api/system/status` (see `DESIGN.md` §9.4) and why nothing can be
  backfilled after the fact.
- Settings endpoints exist for scales, boiler, display, etc. — out of
  scope for this tool, don't touch them.

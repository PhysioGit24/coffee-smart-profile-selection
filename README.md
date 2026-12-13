# ☕ Gaggiuino Profile Advisor

<p align="center">
  <strong>Tells you which espresso profile to use for a new bag of coffee, and why. After the shot, it names the one thing to change next.</strong>
</p>

<p align="center">
  <img src="docs/images/demo.gif" width="280" alt="Entering a coffee, getting a recommended profile with the reasons, confirming the push, watching the shot live, then rating it and getting one change to make next.">
  <br>
  <em>From a bag of coffee to one thing to change next. Demo coffee, simulated machine.</em>
</p>

**The problem.** A [Gaggiuino](https://gaggiuino.com/) makes a home espresso machine
programmable, with dozens of brewing profiles to choose from. It doesn't say which one
suits a new bag, or what to change after a bad shot.

**Who it's for.** Gaggiuino owners who buy different coffees and want a sensible first
shot. So far it has had one real user, me, on one machine.

**Why it matters.** The usual answer is trial and error. Each failed try costs a dose of
good coffee, and the reasoning is forgotten by the next bag.

**[Read the case study](docs/case-study.md)** · **[Install it](#start-here)**

## Decisions and trade-offs

- **Runs at home, not hosted.** A server on the internet can't reach a machine on a home
  network, and recording shots needs a program that is always on. The real problem was a
  hard install, so it now starts with one Docker command.
- **Fixed rules, not an ML model.** There was almost no data on which shots turned out
  well, so a trained model would have been guessing. Rules can be explained, and the
  explanation is the product.
- **A person confirms every profile it sends.** Recommending and acting are separate
  steps, so nothing is sent automatically.
- **Profiles only, never the machine's own settings.** A bug in a coffee tool should not
  be able to change how a boiler is controlled.

The [case study](docs/case-study.md) has the full reasoning, and the bug that taught me
the most.

## Security

The app controls a machine with a boiler, and its web page has no login: being on the
home network is the permission. The main risks are handled like this:

- **Other websites can't send it commands.** A review before publishing found that a
  malicious page open in my browser could have done that. Now every POST goes through
  [`web.refusal()`](src/advisor/web.py), which rejects cross-site requests.
- **DNS rebinding is blocked.** A site can point its own domain at a device on your
  network to look local. The same check refuses any host name that isn't a local one,
  unless you list it yourself. [A test](tests/test_integration.py) covers both attacks.
- **Sending a profile takes a confirmation.** The default is a dry run that shows what
  would change.
- **Unsafe values are refused.** A profile outside 85–98 °C, 0–12 bar or 0–10 ml/s is
  blocked, and the final temperature and weight are checked again just before sending.

What this doesn't cover: anyone already on your network can use the app. Keep it at home
and don't forward its port. More under [Safety](#safety).

## Success metrics

**Not measured yet.** I don't know whether the recommendations beat picking a profile by
habit. These two numbers would show it:

| Metric | What it would show | Current value |
|---|---|---|
| Share of recommended profiles brewed without changing the profile or its settings | Whether the recommendation is trusted as it stands | `TODO(Eshed): not measured yet` |
| Average rating (1–5) of the first shot on each new bag | Whether the starting point is a good one | `TODO(Eshed): not measured yet` |

Both need more rated shots. Of the 48 recorded when the case study was written, 8 had a
rating.

---

## About the app

Recommend the right [Gaggiuino](https://gaggiuino.com/) espresso **profile** for a
bag of coffee — from the roast level, process, origin, altitude and freshness — and
explain *why*, not just hand you a name. Then, on request, push that profile to the
machine **named after the coffee and adjusted to the recommendation**, and record
every shot you pull so the tool learns what actually worked.

Built for a Gaggia Classic running a Gaggiuino Gen 3 build (STM32U585 + ESP32-S3),
reachable over the LAN at `gaggiuino.local`. Pure Python, plain-JSON data, no
database, minimal dependencies.

> ⚠️ **This drives a mains-voltage machine with a boiler.** Every write path is
> bounds-checked, defaults to a dry run, and requires an explicit confirmation. It
> recommends and pushes *profiles only* — it never touches temperature setpoints,
> PID tuning, or any other safety-relevant setting. Read [Safety](#safety) before
> pointing it at a real machine. Unofficial; not affiliated with the Gaggiuino project.

---

## What it does

- **Recommends a profile** for a coffee with a plain-English rationale — roast level
  is the dominant signal; process, freshness, altitude and the roaster's own ratio
  are ordered adjustments on top. Deterministic and offline; no ML.
- **Suggests parameters** — brew temperature, dose, yield and ratio — stated
  explicitly even when they differ from the base profile's defaults.
- **Remembers your coffees.** Every search is saved to a local library; type a name
  (e.g. `serrano levado by tsuk`) and it reloads everything — you just re-enter the
  roast date.
- **Reads the bag from a photo.** Upload a bag photo or a screenshot and a vision
  model fills the form for you to review (optional; needs your own API key).
- **Pushes to the machine, done right.** Imports the profile **named after the
  coffee** (`Coffee · Roaster`) with the recommended temperature / yield / recipe
  baked in, replacing any previous same-named profile — behind a confirm + bounds
  check.
- **Records your shots.** It captures the *actual* brew trace (pressure / flow /
  temperature / weight) live during the shot, tagged to the coffee and profile. No
  memory card needed.
- **Diagnoses a shot.** Rate it, add a word on the taste, and it names the one thing
  to change next.
- **Web UI + CLI**, in English, reachable from any device on your network. Coffee
  names can be in any language.

---

## Start here

You run this on a computer at home that stays on, such as a mini PC, a NAS or a
Raspberry Pi. It can't run on GitHub or in the cloud, because it has to reach the
machine on your network.

1. **Install [Docker](https://docs.docker.com/get-started/get-docker/)** and git.
2. **Get the app and start it:**

   ```bash
   git clone https://github.com/PhysioGit24/coffee-smart-profile-selection.git
   cd coffee-smart-profile-selection
   docker compose up -d
   ```

3. **Open http://localhost:8765**, or `http://<that-computer's-ip>:8765` from your
   phone. Profiles are fetched by themselves in the first minute.
4. **Connect your machine:** tap ⚙ and enter its IP address, which your router
   shows. `gaggiuino.local` doesn't work from inside Docker. No machine?
   Recommendations still work without one.

It keeps running and comes back after a reboot, as long as Docker starts with the
computer. Not in Israel? Set your time zone, or shots get the wrong time: copy
`.env.example` to `.env`, edit it, and run `docker compose up -d` again. The same file
takes the API key for reading a bag from a photo.

| To | Run |
|---|---|
| Update | `git pull && docker compose up -d --build` |
| See what it's doing | `docker compose logs -f` |
| Use a command from this README | `docker compose exec app recommend shots` |
| Back up your coffees and shots | `docker compose cp app:/app/data ./backup` |
| Stop it (keeps your data) | `docker compose down` |

There is no login, so keep it on your home network and don't forward its port. It has
been used on one machine so far (Gaggia Classic, Gen 3, firmware `15a737d`); run
`docker compose exec app recommend probe` to check yours. The [smart
plug](#starting-the-machine-smart-plug) is easier to set up with the install below.

## Install without Docker

Requires **Python 3.11+** and `git`.

```bash
git clone https://github.com/PhysioGit24/coffee-smart-profile-selection.git gaggiuino-profile-advisor
cd gaggiuino-profile-advisor
python3 -m venv .venv && .venv/bin/pip install -e .

# Pull the profile library (community from GitHub; stock from your machine if online)
.venv/bin/recommend sync            # or: .venv/bin/recommend sync --skip-stock

# Get a recommendation, interactively
.venv/bin/recommend ask             # or just: ./run
```

### The web UI

```bash
./serve                             # http://127.0.0.1:8765  (localhost only)
```

Or make it reachable from your phone / other devices and launchable with one click:

```bash
./launch                            # starts it LAN-bound (0.0.0.0:8765) + opens your browser
```

`./launch` is idempotent (won't start a second copy) and is what the bundled desktop
launcher (`~/.local/share/applications/gaggiuino-advisor.desktop`) runs. Reach it from
another device at `http://<this-machine-ip>:8765`.

---

## Running it 24/7 without Docker

Shots are only captured while the server is running, so for the shot listener to
be any use it needs to be up all the time — not just while a terminal is open.

```bash
scripts/install-service.sh --machine-host <machine-ip>
```

That installs a **systemd user service** (`gaggiuino-advisor.service`) that
starts at boot, restarts if it crashes, and keeps retrying through a network
outage. It also enables *lingering* for your user, which is what lets a user
service run without anyone logged in — without it the server stops at logout and
never starts at boot.

```bash
systemctl --user status gaggiuino-advisor      # is it up?
journalctl --user -u gaggiuino-advisor -f      # live log: shots, connection errors
systemctl --user restart gaggiuino-advisor     # after a code change
scripts/install-service.sh --uninstall         # remove it
```

A user service does **not** inherit your shell environment, so an
`ANTHROPIC_API_KEY` exported from `~/.bashrc` will not reach it. Put keys in
`~/.config/gaggiuino-advisor.env` instead (`KEY=value`, one per line); the unit
reads that file if it exists.

Once the service is installed, `./launch` and the app-menu icon start it through
systemd rather than spawning a second copy.

### Shot capture

Shots are captured live from the machine's telemetry, so the server has to be
running when you pull one. (With a memory card in the machine there may be a second
chance: see [Recording shots](#recording-shots).) **Set the active
coffee in the Brewing card before you pull**, or the shot is filed as unassigned
(you can reassign it afterwards).

The brew switch is a toggle (`momentarySwitches: false`), so leaving it up holds
`brewSwitchState` true and a shot would otherwise never end. So a shot ends on
whichever comes first: the switch going off, 5 seconds with nothing more landing in
the cup, or a 2-minute cap. The flat tail after the pour is trimmed off, and no new
shot starts until the switch is flipped back. The 5-second rule only applies once
more than 5 g has been poured, because a bloom is also a long stretch of nothing:
Blooming espresso soaks for 30 s. Shots that hit the cap or spent too long over
12 bar are stored with an `anomalies` flag, shown in the shot list, and the
recommender declines to learn from them.

It also watches, read-only, for pressure sustained above 12 bar and for a brew
switch left on, and says so in the Brewing card. It never writes to the machine.

**Where the numbers come from.** Pressure and temperature come from
`GET /api/system/status`. Weight and flow do not: that endpoint has no flow
field at all and reports a flat `weight: 0.000000` for the whole of a real shot.
They come off the machine's `/ws` websocket, which turns out to speak **protobuf
over binary frames** — decoded from the machine's own JS bundle and documented in
[`docs/domain-knowledge.md`](docs/domain-knowledge.md); `recommend wsprobe`
prints it live. The listener holds that socket open read-only and overlays
`weight`, `pumpFlow` and the profile's commanded targets onto each sample. REST
still decides whether a shot is happening, so if `/ws` changes under a firmware
update, capture degrades to REST-only rather than breaking. Every shot records a
`source` block naming the feed behind each number, and **you can always type the
yield yourself** in the shot-feedback row, which is what makes a diagnosis
possible either way.

**Times are Jerusalem time**, not the host's. Set `GPA_TZ` to brew somewhere
else. Shots recorded before this carried the host's UTC clock; restamp them once
with `python3 scripts/migrate_shot_times.py --dry-run` (then without).

### Diagnosing a shot

After a shot, rate it in the Brewing card (or from the CLI) and the tool says what
to change next — **one thing at a time**, because changing three at once makes the
next shot undiagnosable.

The newest shot sits at the top with its controls open until you've diagnosed it
and decided whether to push the change. Press the push button, or **"Not this
time"**, and it collapses into a one-liner in the list below — so the top of the
page is only ever the shot still waiting on a decision. "Reopen this one" brings
it back.

The curve has two Y axes, because the numbers aren't comparable: pressure and
flow share the left one (bar and g/s land in the same range on this machine),
weight gets the right one in grams, and time runs along the bottom in seconds.
Commanded pressure and flow are drawn dashed behind the measured ones, so you
can see where the puck disagreed with the profile.

Beside the rating there are three fields worth filling in: **notes** (the taste
words are what give the verdict its direction), **grind**, and **yield in grams**
— on a machine with no working scale feed, the yield you weighed is the only
yield there is. There is also a **profile picker**, defaulting to the profile the
machine actually had selected when the shot ran; correct it there if you were
playing with profiles, and the diagnosis re-runs against the right one.

```bash
.venv/bin/recommend diagnose --rate 2 --notes "sour and thin" --grind 12
```

```
Measured    : 50g in 13.9s, first drop 2.2s, 4.27 g/s, peak 4 bar
→ Grind one step finer.   (high confidence)
    · 50g out in 13.9s, first drop at 2.2s, averaging 4.27 g/s. The profile commands 2 ml/s.
    · Pressure only reached 4 bar against the profile's 7 — the puck barely resisted.
    · Sour on a fast shot is under-extraction, which agrees with the timing.
```

How it works, and its limits:

- **Flow is reconstructed, not measured.** This firmware sends no flow field, but its
  predictive weight is derived from pump flow, so the weight curve is differentiated
  back into g/s and compared against the ml/s the profile commands. Capture runs at
  10 Hz for this reason — differentiating noise needs the samples.
- **Fast/slow is judged on flow, not the clock.** A profile's phase durations are
  ceilings, not expectations.
- **Channeling never gets a grind recommendation.** A flow spike with a simultaneous
  pressure sag means water found a crack — that's distribution, and grinding finer
  makes it worse.
- **A curve can't taste anything.** Sour-and-slow means channeling; bitter-and-slow
  means too fine — same trace, opposite advice. So taste words are read out of your
  notes. Without them it reports flow and says it can't go further.
- **It stops flogging the grinder.** After two consecutive "finer" verdicts that
  didn't work it switches to dose and puck prep, because past the yield peak finer
  grinds extract *less*, not more.

Thresholds are calibrated against synthetic traces so far — expect to tune them once
there are real shots behind them.

### Starting the machine (smart plug)

If the machine is on a Tuya/SmartLife smart plug, the Brewing card gets a
**Start machine** button, with the temperature climbing toward the set point
while it heats. It switches the **wall socket only** — never a machine setting.

**Is your plug actually Tuya?** Own-brand and no-name plugs are very often
white-labelled Tuya hardware — the giveaway is that they pair with **SmartLife**
or **Tuya Smart**, which are Tuya's own apps. Check without any account:

```bash
.venv/bin/recommend power discover
```

It listens passively for the broadcasts Tuya devices send on the LAN and prints
what it finds, with device IDs when a crypto backend is installed. Nothing shows
up? Then it genuinely isn't Tuya, and a plug with a native local API (Shelly,
Tasmota, ESPHome) is the better buy.

```bash
.venv/bin/pip install -e ".[power]"     # adds tinytuya
python -m tinytuya wizard               # one-time; needs a free iot.tuya.com
                                        # account linked to your SmartLife login
.venv/bin/recommend power setup         # pick which plug is the machine
.venv/bin/recommend power identify      # confirm by switching it on and watching
.venv/bin/recommend power on|off|status
```

The wizard writes `devices.json` containing **local keys** — those are
credentials. It's gitignored, and `power setup` copies what it needs into
`data/state/power.json` (owner-only, also gitignored). Neither the API nor the
CLI ever prints a key.

**Power cuts automatically after 45 minutes with no activity.** The browser's
2-second status poll deliberately doesn't count — otherwise an open tab would
keep a boiler energised indefinitely. Pulling a shot, asking for a
recommendation, pushing a profile or switching the plug all reset the clock.
This is the one thing the phone app doesn't give you.

The buttons are one click each way by choice, and there is no login, so anyone on
your network can press them — same as the existing push button. Other *websites*
can't: see [Safety](#safety).

## The web UI

Built around the daily loop — pull a shot, it isn't 5/5, change one thing —
rather than around the coffee form you fill in once a week. Dark, English only.

| View | What it's for |
|---|---|
| **Shot** (home) | Machine state and power, the live readout while pulling, the last shot with its rating and verdict, earlier shots as one-liners that expand. |
| **Coffee** | The profile recommender, behind a button at the bottom — a weekly errand, not the front page. Bag scanning lives here. |
| **Machine** | The Gaggiuino's own page, full screen. |

The three big numbers — seconds, bar, grams — are live during a shot and hold the
last shot's values when idle, so the same slot always means the same thing.

Rate a shot, add a note like "sour and thin", and the verdict appears underneath.
**Grind advice is text; recipe changes get a button.** "Grind one step finer" is
something you do at the grinder, so there's nothing to press. "Raise the
temperature 1°C" is something the app can push — that gets a `93° → 94°` button
which opens the usual preview-and-confirm. The asymmetry is deliberate and
tested; a push button on a grind verdict would be theatre.

Machine address and smart-plug status live behind the ⚙ — set once, not daily
furniture.

The interface is English only. Coffee *names* can still be Hebrew (or anything
else) — inputs and rendered names keep `dir="auto"`.

## CLI reference

`recommend <command>` (installed by `pip install -e .`):

| Command | What it does |
|---|---|
| `sync` | Pull the profile library: community (GitHub `community` branch) + stock (your machine). `--skip-stock` / `--skip-community`. |
| `ask` | Interactive prompts → recommendation. Reuses saved coffees by name. `--apply` to push. |
| `coffee <file>` | Recommend for a coffee JSON file (validated against the schema). `--apply` to push. |
| `photo <image>` | Read a bag photo / screenshot into a recommendation (needs a vision API key). |
| `serve` | Launch the web UI. `--host` / `--port` / `--machine-host`. |
| `coffees` | List your saved coffee library; `--delete "<name-or-id>"`. |
| `capture` | Foreground shot watcher (records brews); prints the machine's live status fields. |
| `shots` | List recorded shots; `--coffee <id>`. |
| `import-shots` | List the shots on the machine's memory card and mark the ones not recorded here. `--apply` saves those. |
| `probe` | Dump the machine's live API contract and weight source (read-only). `--save` remembers the address. |
| `power` | Switch the machine's mains power via its smart plug: `status` / `on` / `off` / `setup` / `identify` / `discover`. |
| `diagnose` | Read a captured shot and say what to change next. `--rate N --notes "..." --grind X`. |
| `profiles` | List the profiles on the machine, grouped by bean. `--dedupe` finds duplicates; add `--apply` to delete them. |
| `prefs` | Your standing temperature / ratio offsets, applied to every recommendation. |
| `calibrate` | Show what your own rated shots have adjusted, with the evidence. `--reset` / `--enable`. |
| `roast` | Measure roast level from a photo with a reference card in frame. Needs `pip install -e ".[roast]"`; see [`docs/capture-protocol.md`](docs/capture-protocol.md). |
| `wsprobe` | Dump the machine's websocket feed (read-only, sends nothing). |

Global: `--verbose`.

**Finding your machine.** The address resolves in this order: the `--host` /
`--machine-host` flag, then `$GAGGIUINO_MACHINE_HOST`, then the address saved in
`data/state/machine.json`, then `gaggiuino.local`. That default is an mDNS name,
and plenty of Linux boxes have no mDNS resolver (no `avahi-daemon`, no
`mdns4_minimal` in `/etc/nsswitch.conf`) — on those it will never resolve and the
shot listener will never connect. Find the machine's IP on your router or the
Gaggiuino touchscreen, then:

```bash
recommend probe --host <machine-ip> --save
```

`probe` is GET-only. It prints the live status payload, checks every field the
shot listener needs, and flags anything the code assumes that your firmware
doesn't send — run it after a firmware update. The web UI has the same address
field in the Brewing card, and says why it can't connect when it can't.

---

## How the recommendation works

Roast level sets a base temperature and ratio; a fixed sequence of modifiers
adjusts them:

1. **Roast level** — light 94°C / 1:2.75 down to dark 91°C / 1:2.
2. **Freshness** — under the per-roast rest window the coffee is still gassy, so the
   match leans toward a longer soak and confidence drops; past it, temperature falls
   1°C and the match prefers a shot that eases off.
3. **Process** — naturals/anaerobics run a touch cooler; washed pushes the ratio
   wider. An unstated process changes nothing.
4. **Altitude** — high-grown beans nudge temperature up; low-grown down.
5. **Roaster's ratio** — adopted when close, flagged when it disagrees.

Then it picks the profile. It does **not** look for a profile by name. Every profile
in your library is measured for what it actually does — how long it blooms, how long
it stays under pressure, how hard it peaks, whether it eases off at the end, whether
its phases advance on measured pressure/flow or on the clock, what yield and
temperature its author built it for — and scored 0–100 against what this coffee
needs. The best score wins; the next two are offered as alternatives, each explained
by the one biggest way it differs. Unsafe profiles and ones written to brew 300 g of
filter coffee are excluded outright.

A shot you've logged for the coffee short-circuits all of this: your own result beats
any rule — unless the shot itself went wrong (a 6-second gusher isn't a result worth
repeating).

The brewing logic behind this lives in [`docs/domain-knowledge.md`](docs/domain-knowledge.md),
the espresso-science sources it rests on in [`docs/research-sources.md`](docs/research-sources.md),
and the full behaviour and phasing in [`docs/SPEC.md`](docs/SPEC.md).

---

## Reading a bag from a photo (optional)

The photo/scan feature calls a vision model at runtime, so it needs **your own API
key**. It auto-detects the provider from whichever key is set:

```bash
export ANTHROPIC_API_KEY=...        # uses Claude (default model: Haiku)
# or
export OPENAI_API_KEY=...           # uses GPT (default: gpt-4o-mini)
# optional overrides:
export GAGGIUINO_VISION_PROVIDER=anthropic|openai
export GAGGIUINO_VISION_MODEL=<model-id>
```

The image is downscaled in the browser before upload and sent to the chosen provider
to be read; extracted values fill the form for you to review before recommending.

---

## Recording shots

No memory card required: while the web UI is running it polls the machine's live telemetry and, when
it detects a brew, records the whole trace. Set the **active coffee** in the UI (or
press *"I'm brewing this"* on a recommendation) and the next shot is tagged to it;
brews with nothing set are saved as *unassigned* to tag later. This feeds the
recommender's history fast-path — a good shot becomes next time's recommendation.

The yield is read from the pour itself, so the cup's weight before the tare and the
cup being lifted off don't count.

With a memory card in the machine, `recommend import-shots` lists the shots saved on
it and marks the ones live capture missed. It only lists them until you pass
`--apply`, which saves the missing ones as *unassigned*. This is written against the
API of firmware `c929939` and hasn't been confirmed on a real machine yet.

---

## Data & schemas

All data is plain JSON on disk under `data/`, validated against `schema/`:

- [`schema/coffee.schema.json`](schema/coffee.schema.json) — a coffee bag's parameters
- [`schema/profile.schema.json`](schema/profile.schema.json) — the normalized profile shape
- [`schema/recommendation.schema.json`](schema/recommendation.schema.json) — the engine's output

```
data/
  coffees/     your saved coffee library (one JSON per bean) — entirely yours,
               git-ignored; the worked example lives in docs/examples/
  profiles/
    community/ synced from the Gaggiuino community branch
    stock/     pulled from your machine
    _raw/      original firmware JSON, kept so a profile can be pushed back faithfully
  shots/       recorded shot traces, one file per coffee (+ _unassigned)
  state/       active-coffee selection, machine address, cached profile list
```

Profiles come from **your machine** (stock) and the Gaggiuino **community** branch —
see [`docs/data-sources.md`](docs/data-sources.md). Synced/personal data is
git-ignored; run `recommend sync` to populate it.

---

## Safety

This tool talks to a real espresso machine. The guardrails, in order of importance:

- **Dry run by default.** A recommendation never contacts the machine. Pushing
  requires an explicit `--apply` (CLI) or a two-step confirm dialog (web) that shows
  the exact profile and the before→after diff first.
- **Bounds-checked.** Any profile outside ~85–98 °C / 0–12 bar / 0–10 ml/s is
  rejected, not pushed — including the *final* values after the recommendation is
  baked in. A malformed community profile is a realistic failure mode, not a hypothetical.
- **Profiles only.** The tool imports/selects/deletes espresso *profiles*. It never
  writes temperature setpoints, PID, or any other machine setting.
- **Commands only from the app itself.** There is no login, so anyone on your network
  can use the UI. Requests that come from another website are refused, so a page open
  in your browser can't push a profile or switch the machine on. If you reach the app
  by a public-looking name (a VPN or your own domain), list it in `GPA_ALLOWED_HOSTS`,
  comma-separated. Don't expose the port to the internet.
- **Reading is read-only.** Shot capture only polls `GET` endpoints; it never writes.

---

## Testing

The push and capture mechanisms can be exercised end-to-end **without a real
machine** (and with zero mains risk) against a bundled mock:

```bash
.venv/bin/recommend sync --skip-stock                   # once: the tests read community profiles
.venv/bin/python tests/run_all.py                       # everything
.venv/bin/python tests/mock_gaggiuino.py --port 9876    # a fake machine to poke by hand
```

See [`tests/README.md`](tests/README.md). (`pytest tests/` also works if installed.)

---

## Architecture

Small, single-purpose modules under `src/advisor/`:

| Module | Responsibility |
|---|---|
| `engine.py` | Rule-based recommendation pipeline (roast → modifiers → brew intent → scored profile). |
| `shape.py` | Measures what a profile actually does, from its phases alone. |
| `matching.py` | Builds the coffee's brew intent and scores the whole library against it. |
| `coffee_input.py` | Shared input shaping (process/date/altitude parsing, `build_coffee`). |
| `store.py` | The coffee library (save / find / list / delete beans). |
| `sync.py` | Pull + normalize the stock and community profile libraries. |
| `machine.py` | Machine writes — bounds check, import-under-coffee-name + params, select, replace. |
| `capture.py` | Background shot watcher — detect a brew, assemble the trace. |
| `pour.py` | Finds the pour in a weight curve, ignoring the cup, the tare and the lift-off. |
| `card.py` | Reads the shots saved on the machine's memory card. |
| `diagnose.py` | Read a finished shot into one next change (grind / recipe / prep). |
| `power.py` | Smart-plug mains control + the idle auto-off guard. |
| `calibrate.py`, `prefs.py` | Small bounded adjustments: learned from your rated shots, or set by you. |
| `generate.py`, `preview.py` | Builds a profile to fit a bean; draws what a profile commands. |
| `roast.py`, `colorimetry.py` | Roast level measured from a photo. |
| `shots.py` | Shot records + active-coffee state. |
| `vision.py` | Photo → form fields via a switchable Anthropic/OpenAI vision model. |
| `web.py` | Local web server + the single-page UI (English). |
| `cli.py` | The `recommend` command. |
| `validation.py` | JSON-schema validation + the safety bounds check. |

Dependencies: `jsonschema`, `httpx` (see `pyproject.toml`). `gaggiuino_api` is an
optional extra; the tool works without it via raw HTTP.

For the full picture — context and module diagrams, the core data flows, the
shot-detection state machine, concurrency, storage/identity, the safety architecture,
and the design trade-offs — see **[`docs/DESIGN.md`](docs/DESIGN.md)**.

---

## Roadmap

- **Now:** profile recommendation, library, photo scan, renamed/adjusted push, shot
  capture, and shot diagnosis.
- **Next:** confirm the memory-card import on a real machine, then run it automatically.
- **Later:** a separate Bayesian-optimization loop that consumes this tool's output as
  a cold-start prior and learns each bean's ideal profile from rated shots.

See [`docs/SPEC.md`](docs/SPEC.md) for the full phasing and acceptance criteria.

## License

[MIT](LICENSE) — use it, change it, redistribute it; no warranty. Note that this
drives a mains-voltage appliance: the "as is, without warranty" clause is meant
literally. Espresso profiles synced from the Gaggiuino community repository are not
covered by this license and remain under their original terms.

## Acknowledgements

Built on the [Gaggiuino](https://github.com/Zer0-bit/gaggiuino) project and its
community profile library.

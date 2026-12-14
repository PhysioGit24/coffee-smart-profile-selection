# Gaggiuino Profile Advisor — CLAUDE.md

## What this project is

A tool that takes a coffee bag's parameters (roast level, process, origin,
altitude, roast date, etc.) and recommends the best Gaggiuino brewing
profile for it, with a plain-English rationale. Profiles come from two
libraries: the ones loaded on the user's own machine ("stock") and the
Gaggiuino community repo. On top of that it can push the chosen profile to
the machine (behind a confirm), capture every shot live, and diagnose a shot
into "change one thing next" (Phase 2, `diagnose.py`).

Interfaces: the `recommend` CLI and a local web UI (`recommend serve`), both
backed by the same `engine.recommend()`.

User-facing docs: `README.md`. Scope and phasing: `docs/SPEC.md`.
Architecture: `docs/DESIGN.md`. Brewing logic: `docs/domain-knowledge.md`
(sources in `docs/research-sources.md`). Where profiles come from:
`docs/data-sources.md`.

## Install

Python 3.11+ and `git` (sync clones the community branch).

```bash
python3 -m venv .venv
.venv/bin/pip install -e .              # core: jsonschema + httpx
.venv/bin/pip install -e ".[power]"     # optional: tinytuya smart-plug control
.venv/bin/pip install -e ".[gaggiuino]" # optional: gaggiuino_api wrapper
```

The `run`, `serve` and `launch` scripts assume the venv is at `.venv/`.

## Run

```bash
.venv/bin/recommend sync --skip-stock   # community profiles only (no machine needed)
.venv/bin/recommend sync                # + stock profiles from the machine
.venv/bin/recommend coffee docs/examples/coffee-yunnan-geisha.json   # dry run
.venv/bin/recommend ask                 # interactive (same as ./run)
./serve                                 # web UI on http://127.0.0.1:8765
./launch                                # web UI LAN-bound on 0.0.0.0:8765 + opens browser
.venv/bin/recommend --help              # all subcommands
```

`--apply` is what makes `coffee` / `ask` push to the machine; without it they
only print. 24/7 operation is a systemd user service installed by
`scripts/install-service.sh` (see README "Running it 24/7 without Docker"); for
everyone else it is `docker compose up -d` (`Dockerfile`, `compose.yaml`), where
`data/` is a named volume. `serve` fetches an empty profile library by itself.

Machine address resolution: `--host` / `--machine-host` flag, then
`$GAGGIUINO_MACHINE_HOST`, then `data/state/machine.json`, then
`gaggiuino.local` (mDNS, which often doesn't resolve on Linux;
`recommend probe --host <ip> --save` fixes that).

Other env vars: `GPA_ALLOWED_HOSTS` (extra names the web UI may be reached by),
`GPA_TZ` (shot timestamps; default `Asia/Jerusalem`),
`ANTHROPIC_API_KEY` / `OPENAI_API_KEY`, `GAGGIUINO_VISION_PROVIDER`,
`GAGGIUINO_VISION_MODEL` (bag-photo reading only). The systemd service reads
keys from `~/.config/gaggiuino-advisor.env`, not the shell.

## Test

```bash
.venv/bin/recommend sync --skip-stock   # REQUIRED first: tests read data/profiles/community/*.json
.venv/bin/python tests/run_all.py       # the whole suite
.venv/bin/python tests/test_engine.py   # any single file runs on its own
```

- No pytest dependency. Tests are plain `test_*` functions, and each file has
  a `_run()` that `run_all.py` calls; `pytest tests/` also works if installed.
- On a fresh clone the suite fails with `FileNotFoundError ...
  Blooming_espresso.json` until the community sync has run.
- `test_integration.py` drives the real code against `tests/mock_gaggiuino.py`,
  a fake machine on localhost. **Never point tests at the real machine.** A
  "Can't reach the machine at 127.0.0.1:9" line in the output is an expected
  negative test, not a failure.
- To poke at it by hand: `.venv/bin/python tests/mock_gaggiuino.py --port 9876`,
  then `recommend serve --machine-host 127.0.0.1:9876` and
  `curl -X POST http://127.0.0.1:9876/_sim/brew`. See `tests/README.md`.

## Layout

```
src/advisor/        the package (entry point: cli.py:main → `recommend`)
  engine.py         rule-based recommender (roast → base, then modifiers, then matching)
  shape.py          measures what a profile actually does from its phases (never its name)
  matching.py       scores every library profile 0–100 against what the coffee needs
  diagnose.py       Phase 2: captured shot + rating/notes → one next change
  pour.py           which part of a weight curve is coffee landing in the cup
  card.py           read-only import of shots from the machine's memory card
  calibrate.py      bounded constants learned from rated shots (see the exception below)
  generate.py       builds a profile for a bean, offered beside the library's
  machine.py        the ONLY machine write path (profile push); bounds-checked
  capture.py        background shot watcher (REST status poll + /ws overlay)
  wsproto.py        decoder for the machine's /ws protobuf frames
  power.py          Tuya smart-plug on/off (wall socket only)
  sync.py           stock + community profile sync and normalization
  web.py            local web UI server (single self-contained page, no build step)
  jsonfile.py       atomic writes and the shot-log lock; use it for anything under data/
  store.py, shots.py, coffee_input.py, validation.py, vision.py, clock.py
schema/             JSON Schemas: coffee, profile, recommendation
data/               all runtime data, plain JSON; almost all of it git-ignored
  coffees/          user's saved bean library (personal; never commit)
  profiles/         community/, stock/, generated/, pushed/ (what was last sent under
                    each name), _raw/ (firmware JSON for each, for faithful push)
  shots/ state/     captured shots; active coffee, machine address, power.json
docs/               SPEC, DESIGN, domain knowledge, sources; examples/ holds the
                    worked coffee (kept out of data/coffees/ so it doesn't show
                    up as one of the user's beans)
tests/              run_all.py, test_*.py, mock_gaggiuino.py
scripts/            install-service.sh, sync_profiles.sh (wrapper for `recommend sync`),
                    migrate_shot_times.py (one-off)
run, serve, launch  shell shortcuts around .venv/bin/recommend
```

## Hardware / environment context

- Machine: Gaggia Classic, custom-wired to a Gaggiuino CoffeeHat PCB v4.0
  (Gen 3, STM32U585 core), ESP32-S3 touchscreen, WiFi-connected.
- REST API is unauthenticated on the LAN. Raw `httpx` is what the code uses;
  `gaggiuino_api` is an optional extra. Profile import is a raw
  `POST /api/profile`. Writing shots is unsupported upstream on purpose; don't
  attempt it.
- Shots come from `capture.py`, so the server has to be running when they are
  pulled. A memory card was added in Dec 2026; `card.py` can import from it but
  is not yet confirmed on the real machine. The weight is a Bluetooth scale's
  raw reading: it includes the cup and the tare, so use `pour.py`, never the
  highest value. Pressure/temperature come
  from `GET /api/system/status`; weight and flow only from the `/ws` websocket
  (protobuf, see `wsproto.py` and `docs/domain-knowledge.md`). REST stays the
  source of truth for "is a shot happening", so a `/ws` change degrades
  capture instead of breaking it.

## ⚠️ Safety — read before writing any code that talks to the real machine

This is a mains-voltage device with a boiler and a heating element. During
this build it has already run uncontrolled once, when a hung core kept the
SSR line latched with no working temperature readout. Treat every write
path with real caution:

- **Never auto-push a profile to the live machine without an explicit
  confirmation step.** Print the diff, ask, then push.
- **Bounds-check before pushing.** Check the final firmware JSON
  (`validation.bounds_check_raw`), not only the normalized copy, which leaves
  values out. Both interfaces push through `machine.prepare_push` and
  `push_prepared`; don't add a second route. Reject or flag any profile/temperature
  outside a sane range (roughly 85–98°C, 0–12 bar, 0–10 ml/s) rather than
  trusting an upstream file blindly — a malformed or hand-edited community
  profile is a realistic failure mode, not a hypothetical one.
- **Default to a dry-run mode.** Print "here's what I'd send" without sending
  it, until the user passes `--apply` (CLI) or confirms in the UI.
- **This tool recommends and pushes profiles. It does not touch
  temperature setpoints, PID tuning, or any other safety-relevant machine
  setting.** Keep that out of scope even if it looks like an easy
  extension later. (The smart plug switches the wall socket only, and
  auto-cuts after 45 min idle; the browser's status poll must not count as
  activity.)
- Read-only tools (`probe`, `wsprobe`, `capture`, `import-shots`) must stay GET-only / send
  nothing.
- The web server has no login. Every POST goes through `web.refusal()`, which
  rejects requests from other websites; don't add a command on GET.
- Develop and test write paths against `tests/mock_gaggiuino.py`, never the
  real machine.

## Relationship to the separate Bayesian-optimization project

A Gaussian Process / Bayesian-optimization loop that learns an individual
bean's ideal profile from rated shots is a **separate project**. This tool is
upstream of it: it picks a sensible starting point for a bean with no shot
history. Don't merge the two. Keep this one rule-based, deterministic and
fast; the GP loop is a future *consumer* of this output (its cold-start
prior).

**One exception, authorised explicitly (Sept 2026): `calibrate.py`.** It
narrows six shipped constants — the four diagnosis fast/slow thresholds and
a per-roast temperature and ratio offset — toward what the user's own rated
shots say. It is *not* the GP loop and must not grow into one: no surrogate
model, no acquisition function, no per-bean state, nothing that can't be
read off a table. `coefficients()` is a pure function of the shot log,
recomputed on every call; every value is clamped near its shipped default,
gated on a minimum sample count, returned with its evidence, and switchable
off. The engine's 88–96 °C clamp and the machine safety bounds sit above all
of it and are never calibrated. See `docs/SPEC.md` §3.7 and
`docs/DESIGN.md` §9.19.

Two other things were authorised at the same time and are likewise in scope:
a second *turbo* archetype for light roasts (DESIGN §9.17), and machine-
**generated** profiles offered beside the library's, never in place of one,
and reaching the machine only through the existing confirm-and-push path
(DESIGN §9.18).

## Conventions

- Python 3.11+, stdlib + `httpx` + `jsonschema`. Keep dependencies minimal;
  anything else goes behind an optional extra in `pyproject.toml`.
- All data is plain JSON on disk, validated against `schema/`. No database.
  If you change a data shape, change the schema and keep old files readable.
- Every recommendation (and every diagnosis) carries a plain-English "why".
  A bare profile name is not the product.
- Matching is by measured profile behaviour (`shape.py`), not by profile
  name; names are only a tie-breaker.
- Diagnosis changes one thing at a time. Channeling never gets a grind
  verdict. Grind advice is text; only recipe changes the app can actually
  push get a push button.
- Module docstrings explain the *why* and the decisions behind the code;
  keep them current when behaviour changes. Tests pin engine constants and
  safety bounds, so update tests deliberately, not to make them pass.
- Web UI: dark, English only, shot-first; coffee names keep `dir="auto"`.
  No frontend framework or build step.
- Times shown to the user are Jerusalem time via `clock.py`, never the
  host's UTC clock.
- Never commit personal data (`data/coffees/`, `data/shots/`, `data/state/`)
  or tinytuya output (`devices.json` etc. contain smart-plug local keys);
  `.gitignore` covers them.

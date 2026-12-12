# Testing the machine mechanisms

The push (import + rename + parameter bake-in + select + replace) and shot-capture
mechanisms can be tested **without the real Gaggiuino** — no mains-voltage risk —
using a mock machine that implements the REST endpoints the tool talks to.

## Run the automated suite

```bash
.venv/bin/python tests/run_all.py        # offline + integration
# or individually:
.venv/bin/python tests/test_offline.py       # pure logic, no network
.venv/bin/python tests/test_integration.py   # real code driven against the mock
```

(They're also plain `test_*` functions, so `pytest tests/` works if pytest is installed.)

- **test_offline.py** — name building, `build_push_body` (params baked in, phase
  shape preserved), push safety guards (bounds / needs-sync / final-value bounds),
  sample normalization, shot-trace summary, and the shot store/reassign.
- **test_integration.py** — starts the mock, then: pushes a profile and asserts the
  machine ends up with one profile named for the coffee, selected, carrying the
  recommended temperature/weight/recipe, and that a second push *replaces* it; and
  drives a simulated brew and asserts a shot is recorded with its trace.

## Poke it by hand (drive the real app against the mock)

```bash
# terminal 1 — the fake machine
.venv/bin/python tests/mock_gaggiuino.py --port 9876

# terminal 2 — point the tool at it
.venv/bin/recommend serve --machine-host 127.0.0.1:9876    # web UI: push profiles at the mock
.venv/bin/recommend capture --host 127.0.0.1:9876          # watch for shots

# simulate a shot on the mock (while capture/serve is running):
curl -X POST http://127.0.0.1:9876/_sim/brew
curl http://127.0.0.1:9876/_sim/state       # inspect stored profiles + which is selected
```

The mock (`mock_gaggiuino.py`) implements `GET /api/system/status`,
`GET /api/profiles/all`, `GET /api/profile/<id>`, `POST /api/profile`,
`POST|DELETE /api/profile-select/<id>`, `GET /api/health`, plus `POST /_sim/brew`
and `GET /_sim/state` for testing. It mirrors the assumptions we made about the real
firmware — so when you first hit the real machine, any mismatch (id field name,
select path, status field names) is a small, isolated fix here and in the client.
```

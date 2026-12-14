"""Integration tests — the real push and capture code driven against the mock
Gaggiuino (tests/mock_gaggiuino.py). No real machine, no mains risk.

Run directly (`python tests/test_integration.py`) or under pytest.
"""

import json
import pathlib
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

import httpx  # noqa: E402

import mock_gaggiuino  # noqa: E402
from datetime import timedelta  # noqa: E402

from advisor import capture, clock, machine, shots  # noqa: E402

ROOT = HERE.parent
BLOOMING_RAW = ROOT / "data" / "profiles" / "_raw" / "community" / "Blooming_espresso.json"


def test_push_imports_renamed_and_param_adjusted_then_replaces():
    _httpd, host = mock_gaggiuino.start_in_thread()
    raw = json.loads(BLOOMING_RAW.read_text())
    normalized = {"name": "Blooming espresso", "temperature": 93,
                  "phases": [{"type": "flow", "target": 4, "transition": "instant"}]}
    params = {"temperature": 94.5, "doseGrams": 18, "yieldGrams": 54}

    res = machine.push_profile(host, "community", normalized, raw, "Ky Kebero · Tsuk", params)
    assert res["status"] == "pushed", res

    state = httpx.get(f"http://{host}/_sim/state").json()
    named = [p for p in state["profiles"] if p["name"] == "Ky Kebero · Tsuk"]
    assert len(named) == 1, f"expected one profile named for the coffee, got {state['profiles']}"
    assert state["selected_id"] == named[0]["id"], "pushed profile should be selected"

    # the stored body carries the baked-in recommendation
    body = httpx.get(f"http://{host}/api/profile/{named[0]['id']}").json()
    assert body["waterTemperature"] == 94.5
    assert body["globalStopConditions"]["weight"] == 54
    assert body["recipe"]["coffeeIn"] == 18 and body["recipe"]["ratio"] == 3.0

    # pushing again REPLACES (one profile of that name remains)
    machine.push_profile(host, "community", normalized, raw, "Ky Kebero · Tsuk", params)
    state2 = httpx.get(f"http://{host}/_sim/state").json()
    assert sum(1 for p in state2["profiles"] if p["name"] == "Ky Kebero · Tsuk") == 1


def test_repushing_the_same_shot_overwrites_instead_of_accumulating():
    """The bug this fixes, reproduced against a mock that now behaves like the
    firmware: it refuses to delete the *selected* profile.

    On the real machine that refusal was swallowed, so every temperature tweak
    left another profile behind — two called "yirgecshef · Olle", identical
    phases, 93°C and 92°C, no way to tell which was which. Pushing must import,
    select the new copy (which frees the old one), then delete the old one.
    """
    _httpd, host = mock_gaggiuino.start_in_thread()
    raw = json.loads(BLOOMING_RAW.read_text())
    normalized = {"name": "Blooming espresso", "temperature": 93,
                  "phases": [{"type": "flow", "target": 4, "transition": "instant"}]}

    for temp in (94.0, 93.0, 92.0):
        res = machine.push_profile(host, "community", normalized, raw, "Ky Kebero · Tsuk",
                                   {"temperature": temp, "doseGrams": 18, "yieldGrams": 54})
        assert res["status"] == "pushed", res
        assert "WARNING" not in res["message"], res["message"]

    state = httpx.get(f"http://{host}/_sim/state").json()
    named = [p for p in state["profiles"] if p["name"] == "Ky Kebero · Tsuk"]
    assert len(named) == 1, f"three pushes left {len(named)} profiles: {state['profiles']}"
    assert state["selected_id"] == named[0]["id"], "the surviving copy should be selected"
    body = httpx.get(f"http://{host}/api/profile/{named[0]['id']}").json()
    assert body["waterTemperature"] == 92.0, "the last push should be the one that survived"


def test_a_failed_delete_is_reported_rather_than_swallowed():
    """A silent failure here is what let duplicates build up unnoticed."""
    _httpd, host = mock_gaggiuino.start_in_thread()
    raw = json.loads(BLOOMING_RAW.read_text())
    normalized = {"name": "B", "temperature": 93,
                  "phases": [{"type": "flow", "target": 4, "transition": "instant"}]}

    machine.push_profile(host, "community", normalized, raw, "Dupe Bean", {"temperature": 94.0})
    # Point the replace at a profile id that doesn't exist: the delete must fail
    # loudly, and the message must tell the user what to do about it.
    res = machine.push_profile(host, "community", normalized, raw, "Dupe Bean",
                               {"temperature": 93.0}, replace_ids=[9999])
    assert res["status"] == "pushed"
    assert "WARNING" in res["message"] and "dedupe" in res["message"], res["message"]

    # And delete_profile itself reports the firmware's refusal in plain terms.
    state = httpx.get(f"http://{host}/_sim/state").json()
    refused = machine.delete_profile(host, state["selected_id"], confirm=True)
    assert refused["status"] == "error", refused
    assert "select another one first" in refused["message"], refused["message"]


def test_a_structural_change_becomes_a_new_version():
    """Same bean, different shot: both stay on the machine, the newer one named
    v2, and the difference is stated rather than left to memory."""
    _httpd, host = mock_gaggiuino.start_in_thread()
    raw = json.loads(BLOOMING_RAW.read_text())
    normalized = {"name": "B", "temperature": 93,
                  "phases": [{"type": "flow", "target": 4, "transition": "instant"}]}
    machine.push_profile(host, "community", normalized, raw, "Two Shot Bean",
                         {"temperature": 94.0, "yieldGrams": 54})

    same, _ = machine.build_push_body(raw, "Two Shot Bean", {"temperature": 92.0})
    plan = machine.plan_push(host, "Two Shot Bean", same)
    assert plan["action"] == "replace", plan
    assert plan["name"] == "Two Shot Bean"
    assert plan["diff"]["params"] and not plan["diff"]["structural"], plan["diff"]

    # A profile with different phases is a different shot.
    other = json.loads(BLOOMING_RAW.read_text())
    other["phases"] = other["phases"][:2]
    changed, _ = machine.build_push_body(other, "Two Shot Bean", {"temperature": 94.0})
    plan2 = machine.plan_push(host, "Two Shot Bean", changed)
    assert plan2["action"] == "newVersion", plan2
    assert plan2["name"] == "Two Shot Bean v2", plan2
    assert plan2["diff"]["structural"], plan2["diff"]

    # Push it, then confirm going *back* to the first shape reuses v1 rather
    # than inventing a v3.
    machine.push_profile(host, "community", normalized, other, plan2["name"],
                         {"temperature": 94.0}, replace_ids=plan2["replaceIds"])
    back = machine.plan_push(host, "Two Shot Bean", same)
    assert back["action"] == "replace" and back["name"] == "Two Shot Bean", back

    state = httpx.get(f"http://{host}/_sim/state").json()
    names = sorted(p["name"] for p in state["profiles"] if p["name"].startswith("Two Shot Bean"))
    assert names == ["Two Shot Bean", "Two Shot Bean v2"], names


def test_a_generated_profile_pushes_through_the_same_path_as_any_other():
    """A generated profile has no preserved firmware original, so one is built
    from it. The point of doing that rather than adding a second push path is
    that the safety-critical code — bounds check, name override, replace, select
    — has one caller shape and is exercised identically here."""
    import tempfile

    from advisor import generate, matching

    _httpd, host = mock_gaggiuino.start_in_thread()
    intent = matching.brew_intent({}, "light", 94.0, 49.5, 20, 12, 45)
    built = generate.build(intent, 94.0, 49.5, "Ky Kebero · Tsuk")

    with tempfile.TemporaryDirectory() as tmp:
        data_dir = pathlib.Path(tmp)
        saved = machine.save_generated_profile(data_dir, built["profile"])
        assert saved == "Ky Kebero · Tsuk"

        # It is now an ordinary library profile: findable by name, in both forms.
        normalized = machine.load_profile_file(data_dir, "generated", saved)
        raw = machine.load_raw_profile(data_dir, "generated", saved)
        assert normalized == built["profile"]
        assert raw is not None
        # ...and resolvable without being told which library it is in, which is
        # what lets a shot pulled on it still be diagnosed weeks later.
        assert machine.resolve_profile(data_dir, "machine", saved) == built["profile"]
        assert machine.profile_source_of(data_dir, saved) == "generated"

        res = machine.push_profile(host, "generated", normalized, raw, saved,
                                   {"temperature": 94.0, "doseGrams": 18, "yieldGrams": 49.5})
        assert res["status"] == "pushed", res

    state = httpx.get(f"http://{host}/_sim/state").json()
    named = [p for p in state["profiles"] if p["name"] == "Ky Kebero · Tsuk"]
    assert len(named) == 1, state["profiles"]
    body = httpx.get(f"http://{host}/api/profile/{named[0]['id']}").json()
    assert body["waterTemperature"] == 94.0
    assert body["globalStopConditions"]["weight"] == 49.5
    # The phases the preview showed are the phases the machine received.
    assert [p["type"] for p in body["phases"]] == ["FLOW", "FLOW", "PRESSURE", "PRESSURE"]
    assert body["phases"][2]["target"]["end"] == 9.0


def test_a_profile_outside_the_safety_bounds_is_never_generated():
    """The generator can only be as safe as its own gate, so the gate is checked
    against the real engine rather than a synthetic intent: every roast level,
    every archetype, fresh and stale, must produce something that passes."""
    from advisor import engine, generate

    profiles = engine.load_profiles(ROOT / "data")
    for roast in ("light", "medium-light", "medium", "medium-dark", "dark"):
        for roast_date in (None, str(clock.today() - timedelta(days=2)),
                           str(clock.today() - timedelta(days=200))):
            coffee = {"id": "t", "name": "T", "roastLevel": roast}
            if roast_date:
                coffee["roastDate"] = roast_date
            g = engine.recommend(coffee, profiles, None).get("generated")
            assert g, (roast, roast_date)
            generate.self_check(g["profile"])   # raises if it drifted out of range


def test_capture_records_a_simulated_shot():
    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.set_active_coffee(data_dir, "ky-kebero-tsuk", "Ky Kebero · Tsuk", "Blooming espresso", "community")

    # speed the detector up for the test
    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.4, 1

    w = capture.Watcher(data_dir, host, idle_interval=0.1, active_interval=0.1)
    w.start()
    httpx.post(f"http://{host}/_sim/brew")   # arm the simulated shot
    # let the watcher walk the brew script and finalize the shot
    deadline = time.time() + 6
    recs = []
    while time.time() < deadline:
        recs = shots.list_shots(data_dir, "ky-kebero-tsuk")
        if recs:
            break
        time.sleep(0.2)
    w.stop()

    assert recs, "no shot was recorded from the simulated brew"
    s = recs[0]
    assert s["profileName"] == "Blooming espresso"
    assert s["peakPressureBar"] and s["peakPressureBar"] >= 8.0
    assert s["finalWeightGrams"] and s["finalWeightGrams"] >= 40
    assert s["trace"]["pressure"], "trace should carry the pressure curve"
    assert s["trace"]["weight"], "trace should carry the weight curve"
    # This firmware sends no flow field, so the column is present but empty —
    # a missing metric, not a broken sensor.
    assert all(v is None for v in s["trace"]["flow"]), "firmware 15a737d reports no flow"


def test_capture_samples_fast_and_evenly():
    """Diagnosis differentiates the weight curve to recover flow, so sample rate
    is the limit on how well a shot can be read. Two self-inflicted problems used
    to cap it at 3 Hz: a fresh TCP connection per poll, and waiting a full
    interval *after* the request. A third put a 1s hole at the shot start, where
    the pressure ramp lives, by choosing the cadence before reading the sample."""
    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.set_active_coffee(data_dir, "rate-test", "Rate", "Blooming espresso", "community")
    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.5, 1

    w = capture.Watcher(data_dir, host)          # default cadence, not a test override
    w.start()
    httpx.post(f"http://{host}/_sim/brew")
    deadline = time.time() + 10
    recs = []
    while time.time() < deadline:
        recs = shots.list_shots(data_dir, "rate-test")
        if recs:
            break
        time.sleep(0.2)
    w.stop()

    assert recs, "no shot captured"
    s = recs[0]
    assert s["sampleRateHz"] and s["sampleRateHz"] >= 6.0, f"only {s['sampleRateHz']} Hz"

    t = s["trace"]["t"]
    gaps = [t[i + 1] - t[i] for i in range(len(t) - 1)]
    # No idle-cadence hole anywhere, least of all at the start.
    assert max(gaps) < 0.5, f"a {max(gaps):.2f}s gap in the trace"


def test_steaming_is_not_recorded_as_a_shot():
    """Steam pressure clears the brew threshold; only steamSwitchState rules it out."""
    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.set_active_coffee(data_dir, "ky-kebero-tsuk", "Ky Kebero · Tsuk", "Blooming espresso", "community")
    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.4, 1

    w = capture.Watcher(data_dir, host, idle_interval=0.1, active_interval=0.1)
    w.start()
    httpx.post(f"http://{host}/_sim/steam")
    time.sleep(3)
    w.stop()
    assert shots.list_shots(data_dir, "ky-kebero-tsuk") == [], "a steam cycle was logged as a shot"


def test_stuck_brew_switch_is_capped_and_not_filed_as_a_phantom_shot():
    """The 2026-09-05 failure: the switch is a toggle, so brewSwitchState never
    cleared, the shot never finalized, and every later shot was blocked.

    The cap still fires. What changed is what happens next: with no flow and no
    weight there was no extraction, so the trace trims back to its start and
    MIN_SHOT_SECONDS rejects it rather than filing four minutes of 13 bar and
    zero grams as a shot. The fault itself is not lost — the over-pressure watch
    reports it live, which is the instrument that matters here.
    """
    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.set_active_coffee(data_dir, "ky-kebero-tsuk", "Ky Kebero · Tsuk", "Blooming espresso", "community")
    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.4, 1
    capture.MAX_SHOT_S, capture.OVER_PRESSURE_GRACE = 2.0, 0.5

    w = capture.Watcher(data_dir, host, idle_interval=0.1, active_interval=0.1)
    w.start()
    httpx.post(f"http://{host}/_sim/stuck")
    time.sleep(6)
    snap = w.snapshot()
    w.stop()

    # No phantom shot, and — the actual 2026-09-05 bug — not wedged either:
    # the loop finalized and went back to idle instead of accumulating forever.
    assert shots.list_shots(data_dir, "ky-kebero-tsuk") == [], "a no-flow wedge was filed as a shot"
    assert snap["capturing"] is False, "the capture loop never finalized"

    # The 13 bar is still reported, which is the whole point of watching.
    kinds = {x["kind"] for x in snap["warnings"]}
    assert "overPressure" in kinds, snap["warnings"]


def test_a_dead_tail_is_ended_and_trimmed_with_the_switch_left_on():
    """A shot that finishes while the switch is still up closes seconds after
    the water stops, and the flat tail never reaches disk."""
    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    shots.set_active_coffee(data_dir, "ky-kebero-tsuk", "Ky Kebero · Tsuk", "Blooming espresso", "community")
    capture.MIN_SHOT_SECONDS, capture.END_GRACE, capture.START_SAMPLES = 0.3, 0.4, 1
    capture.MAX_SHOT_S, capture.IDLE_TIMEOUT_S = 60.0, 1.5

    w = capture.Watcher(data_dir, host, idle_interval=0.1, active_interval=0.1)
    w.start()
    httpx.post(f"http://{host}/_sim/plateau")
    deadline = time.time() + 12
    recs = []
    while time.time() < deadline:
        recs = shots.list_shots(data_dir, "ky-kebero-tsuk")
        if recs:
            break
        time.sleep(0.2)
    w.stop()

    assert recs, "flow stopping should have ended the shot"
    s = recs[0]
    # Ended on the dead tail, well before the cap.
    assert s["durationSeconds"] < capture.MAX_SHOT_S / 2, s["durationSeconds"]
    assert s["finalWeightGrams"] and s["finalWeightGrams"] >= 30
    # The record is clean: the tail was trimmed, so there is nothing wrong with
    # it. How it ended is recorded as information, not as a fault.
    assert not s.get("anomalies"), s.get("anomalies")
    assert s["endedOn"] == capture.END_FLOW_IDLE, s["endedOn"]
    assert s["trimmedSamples"] > 0, "the flat tail should have been trimmed"


def test_watcher_reports_why_it_cannot_connect():
    """An unreachable machine must say so, not just read as offline."""
    data_dir = pathlib.Path(tempfile.mkdtemp())
    w = capture.Watcher(data_dir, "127.0.0.1:9", idle_interval=0.1)  # discard port
    w.start()
    time.sleep(1.5)
    snap = w.snapshot()
    w.stop()
    assert snap["online"] is False
    assert snap["host"] == "127.0.0.1:9"
    assert snap["lastError"], "offline with no reason is the bug this fixes"


def _card_shot(shot_id, when, pour_to=37.0, seconds=30):
    """A memory-card shot: integers scaled by ten, opening on an un-tared cup."""
    n = seconds * 2
    weight = [2501] * 6 + [round(10 * pour_to * i / (n - 7)) for i in range(n - 6)]
    flat = lambda v: [v] * n  # noqa: E731
    return {
        "id": shot_id, "timestamp": int(when.timestamp()), "duration": seconds * 10,
        "profile": {"id": 1, "name": "IUIUIU Classic"},
        "datapoints": {
            "timeInShot": [i * 5 for i in range(n)], "pressure": flat(90), "pumpFlow": flat(23),
            "weightFlow": flat(15), "temperature": flat(925), "shotWeight": weight,
            "waterPumped": flat(0), "targetTemperature": flat(930),
            "targetPumpFlow": flat(0), "targetPressure": flat(90),
        },
    }


def test_the_memory_card_fills_in_only_what_live_capture_missed():
    from datetime import datetime, timedelta

    from advisor import card, clock

    capture.MIN_SHOT_SECONDS = 5.0      # other tests here lower it
    httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    seen = datetime(2026, 12, 5, 15, 17, 15, tzinfo=clock.LOCAL)
    shots.save_shot(data_dir, "olle", {"timestamp": seen.isoformat(), "durationSeconds": 28.4,
                                       "finalWeightGrams": 41.1})
    httpd.state.card = {
        1: _card_shot(1, datetime(1970, 1, 2, tzinfo=clock.LOCAL)),
        3: _card_shot(3, seen - timedelta(seconds=30)),       # the recorded one, stamped at its start
        4: _card_shot(4, seen + timedelta(seconds=75)),       # pulled right after, missed
        5: _card_shot(5, seen + timedelta(hours=1), seconds=3),
    }

    found = card.scan(host, data_dir)
    assert {f["id"]: f["status"] for f in found} == {5: "short", 4: "new", 3: "have", 1: "undated"}
    assert len(shots.list_shots(data_dir)) == 1, "looking must not save"

    assert card.save_new(data_dir, found) == 1
    (got,) = shots.list_shots(data_dir, shots.UNASSIGNED)
    assert got["machineShotId"] == 4 and got["durationSeconds"] == 30.0
    assert got["finalWeightGrams"] == 37.0 and got["peakPressureBar"] == 9.0
    assert got["targetTemperatureC"] == 93.0 and got["trace"]["t"][-1] == 29.5

    # Running it again finds nothing new.
    assert card.save_new(data_dir, card.scan(host, data_dir)) == 0


def test_firmware_without_shot_history_is_reported_not_guessed_at():
    from advisor import card

    httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    assert card.scan(host, data_dir) == []          # an empty card is not an error
    httpd.state.card = {1: {"id": 1, "unexpected": True}}
    try:
        card.scan(host, data_dir)
    except card.CardError:
        return
    raise AssertionError("an unknown format was accepted")


def test_another_website_cannot_give_the_app_commands():
    """Any page open in a browser on this network can POST here. With no login,
    where the request came from is the only thing separating it from you."""
    import threading
    from http.server import ThreadingHTTPServer

    from advisor import web

    data_dir = pathlib.Path(tempfile.mkdtemp())
    handler = type("H", (web._Handler,), {"data_dir": data_dir, "machine_host": "127.0.0.1:9"})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    here = f"127.0.0.1:{httpd.server_address[1]}"

    def post(**headers):
        shots.set_active_coffee(data_dir, "mine", "Mine")
        # text/plain is what a hostile page uses: it needs no CORS preflight.
        r = httpx.post(f"http://{here}/api/active-coffee", content='{"coffeeId": "theirs"}',
                       headers={"Content-Type": "text/plain",
                                **{k.replace("_", "-"): v for k, v in headers.items()}})
        changed = (shots.get_active_coffee(data_dir) or {}).get("coffeeId") != "mine"
        assert changed == (r.status_code != 403), (headers, r.status_code, changed)
        return r.status_code

    try:
        assert post(Origin="https://evil.example") == 403
        assert post(Origin="null") == 403
        assert post(Origin="http://127.0.0.1:1") == 403, "another port is another site"
        assert post(Sec_Fetch_Site="cross-site") == 403
        # DNS rebinding: the site's own domain, pointed at this box.
        assert post(Host="evil.example:8765", Origin="http://evil.example:8765") == 403

        assert post(Origin=f"http://{here}", Sec_Fetch_Site="same-origin") == 200
        for name in ("slimbox:8765", "box.local:8765", "192.0.2.5:8765", "[::1]:8765"):
            assert post(Host=name, Origin=f"http://{name}") == 200, name
        assert post() == 200, "curl and scripts still work"
        assert httpx.get(f"http://{here}/").headers["X-Frame-Options"] == "DENY"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_new_install_fetches_its_own_profiles_once():
    from advisor import sync

    _httpd, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    calls = []

    def fake(folder):
        calls.append(folder.name)
        if len(calls) == 1:
            raise OSError("no internet yet")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "A.json").write_text("{}")
        return 1

    real = sync.sync_community, sync.sync_stock
    sync.sync_community, sync.sync_stock = fake, lambda h, folder: fake(folder)
    try:
        # Offline at first, and the machine is off: nothing raised, nothing ready.
        assert sync.fill_missing(data_dir, None) == {"community": False, "stock": False}
        assert sync.fill_missing(data_dir, None) == {"community": True, "stock": False}
        # The machine is switched on later.
        assert sync.fill_missing(data_dir, host) == {"community": True, "stock": True}
        # Once there, a library is left alone.
        before = len(calls)
        assert sync.fill_missing(data_dir, host) == {"community": True, "stock": True}
        assert len(calls) == before
    finally:
        sync.sync_community, sync.sync_stock = real


def test_pushing_from_the_web_page_end_to_end():
    """Edit a number, read the preview, confirm, and look at what arrived."""
    import threading
    from http.server import ThreadingHTTPServer

    from advisor import sync, web

    _mock, host = mock_gaggiuino.start_in_thread()
    data_dir = pathlib.Path(tempfile.mkdtemp())
    raw = json.loads(BLOOMING_RAW.read_text())
    folder = data_dir / "profiles" / "community"
    folder.mkdir(parents=True)
    assert sync._write_profile(sync.normalize_profile(raw, "community"), folder, "community", raw=raw)

    handler = type("H", (web._Handler,), {"data_dir": data_dir, "machine_host": host})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def post(path, **body):
        r = httpx.post(f"http://127.0.0.1:{httpd.server_address[1]}{path}", json=body)
        return r.status_code, r.json()

    def on_machine():
        return [p for p in httpx.get(f"http://{host}/_sim/state").json()["profiles"]
                if p["name"].startswith("Guji")]

    bean = {"name": "Guji", "roaster": "Tsuk", "roastLevel": "light"}
    push = {"name": raw["name"], "source": "community", "coffeeName": "Guji", "coffeeRoaster": "Tsuk",
            "temperature": 90, "doseGrams": 18, "yieldGrams": 45}
    try:
        _, rec = post("/api/recommend", **bean)
        saved = rec["savedCoffeeId"]

        _, preview = post("/api/apply", **push)
        assert preview["profile"]["temperature"] == 90, "the preview shows the number you typed"
        assert preview["profile"]["targetWeightGrams"] == 45 and not on_machine()
        _, refused = post("/api/apply", **{**push, "temperature": 120})
        assert refused["boundsOk"] is False

        _, done = post("/api/apply", **push, rememberFor=saved, confirm=True)
        assert done["status"] == "pushed" and done["remembered"]["temperature"] == 90
        (arrived,) = on_machine()
        body = httpx.get(f"http://{host}/api/profile/{arrived['id']}").json()
        assert body["waterTemperature"] == 90 and body["phases"] == raw["phases"]

        # What was pushed is what a later shot is judged against, not the
        # generated profile that carries the same name.
        kept = machine.resolve_profile(data_dir, "machine", "Guji · Tsuk")
        assert kept["source"] == "pushed"
        assert machine.load_raw_profile(data_dir, "pushed", "Guji · Tsuk")["phases"] == raw["phases"]

        # The pinned numbers come back, and the profile from a logged shot can
        # itself be pushed again although the shot calls its source "machine".
        shots.save_shot(data_dir, saved, {"timestamp": "2026-12-01T09:00:00+02:00",
                                          "profileName": "Guji · Tsuk", "profileSource": "machine",
                                          "durationSeconds": 30})
        _, again = post("/api/recommend", **bean)
        rec = again["recommendation"]
        assert rec["suggestedTemperatureC"] == 90
        from advisor.validation import validate_recommendation
        validate_recommendation(rec)
        ref = rec["recommendedProfile"]
        status, done = post("/api/apply", **{**push, "name": ref["name"], "source": ref["source"],
                                             "temperature": 91}, confirm=True)
        assert status == 200 and done["status"] == "pushed", done
        assert len(on_machine()) == 1, "same shot, so it replaced the old one"
        # A correction sends one number and leaves the rest alone.
        _, done = post("/api/apply", name=ref["name"], source="machine", coffeeName="Guji",
                       coffeeRoaster="Tsuk", temperature=92, confirm=True)
        assert done["status"] == "pushed"
        (arrived,) = on_machine()
        body = httpx.get(f"http://{host}/api/profile/{arrived['id']}").json()
        assert body["waterTemperature"] == 92 and body["globalStopConditions"]["weight"] == 45
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_a_dropped_connection_mid_frame_does_not_spin():
    import socket
    import threading

    srv = socket.create_server(("127.0.0.1", 0))

    def serve():
        import base64
        import hashlib
        conn, _ = srv.accept()
        req = conn.recv(4096).decode()
        key = req.split("Sec-WebSocket-Key: ")[1].split("\r\n")[0]
        ok = base64.b64encode(hashlib.sha1((key + machine._WS_GUID).encode()).digest()).decode()
        # One whole 200-byte frame, then a header cut off in its length field.
        conn.sendall(f"HTTP/1.1 101 x\r\nSec-WebSocket-Accept: {ok}\r\n\r\n".encode()
                     + b"\x82\x7e\x00\xc8" + b"a" * 200 + b"\x82\x7e")
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    out = []
    t = threading.Thread(target=lambda: out.extend(
        machine.ws_listen(f"127.0.0.1:{srv.getsockname()[1]}", seconds=30)), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "still reading a closed connection"
    assert [len(p) for _, _, p in out] == [200]


def test_a_push_deletes_only_what_the_preview_named():
    """Previewed while the machine was off, confirmed once it was on."""
    from advisor import sync

    httpd, host = mock_gaggiuino.start_in_thread()
    httpd.state.add_profile({"name": "Bean", "waterTemperature": 93, "phases": []})
    data_dir = pathlib.Path(tempfile.mkdtemp())
    raw = json.loads(BLOOMING_RAW.read_text())
    folder = data_dir / "profiles" / "community"
    folder.mkdir(parents=True)
    sync._write_profile(sync.normalize_profile(raw, "community"), folder, "community", raw=raw)
    prepared = machine.prepare_push("127.0.0.1:9", data_dir, "community", raw["name"], "Bean",
                                    {"yieldGrams": 45})
    assert "Replaces" not in machine.describe_push(prepared)
    assert machine.push_prepared({**prepared, "host": host})["status"] == "pushed"
    assert sum(p["name"] == "Bean" for p in httpd.state.profiles) == 2, "nobody agreed to a delete"


def _run():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL  {fn.__name__}: {exc}")
    print(f"\n{len(fns) - failed}/{len(fns)} integration tests passed.")
    return failed == 0


if __name__ == "__main__":
    sys.exit(0 if _run() else 1)

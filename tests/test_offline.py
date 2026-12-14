"""Offline unit tests — no network, no machine. Pure logic of the push and capture
mechanisms. Run directly (`python tests/test_offline.py`) or under pytest.
"""

import json
import pathlib
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from advisor import capture, machine, power, shots, store  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
BLOOMING_RAW = ROOT / "data" / "profiles" / "_raw" / "community" / "Blooming_espresso.json"


def test_profile_name_for():
    assert machine.profile_name_for("Sierra Levado", "Tsukcaffe") == "Sierra Levado · Tsukcaffe"
    assert machine.profile_name_for("Sierra Levado", "") == "Sierra Levado"
    # long combos are truncated to the firmware-safe cap
    assert len(machine.profile_name_for("A Very Very Long Coffee Name", "Roasterco")) <= machine.MAX_PROFILE_NAME_CHARS


def test_build_push_body_bakes_params_and_preserves_shape():
    raw = json.loads(BLOOMING_RAW.read_text())
    body, summary = machine.build_push_body(raw, "Ky Kebero · Tsuk",
                                             {"temperature": 94.5, "doseGrams": 18, "yieldGrams": 54})
    assert body["name"] == "Ky Kebero · Tsuk"
    assert body["waterTemperature"] == 94.5
    assert body["globalStopConditions"]["weight"] == 54
    assert body["recipe"]["coffeeIn"] == 18 and body["recipe"]["ratio"] == 3.0
    # source untouched (deep copy) and phase shape (bloom soak stop) preserved
    assert raw["waterTemperature"] == 93
    assert raw["phases"][1]["stopConditions"]["weight"] == 5
    assert "94.5" in summary and "54" in summary


def test_push_guards_without_network():
    norm_ok = {"name": "X", "temperature": 94, "phases": [{"type": "pressure", "target": 9, "transition": "instant"}]}
    norm_bad = {"name": "X", "temperature": 120, "phases": [{"type": "pressure", "target": 9, "transition": "instant"}]}
    # bounds fail on the normalized profile → blocked, nothing sent
    assert machine.push_profile("x", "community", norm_bad, {"name": "X"}, "X")["status"] == "blocked"
    # missing raw firmware → needs_sync
    assert machine.push_profile("x", "community", norm_ok, None, "X")["status"] == "needs_sync"
    # final overridden values out of range → blocked before any network call
    raw = {"name": "X", "waterTemperature": 93, "phases": []}
    assert machine.push_profile("x", "community", norm_ok, raw, "X", {"temperature": 110})["status"] == "blocked"
    assert machine.push_profile("x", "community", norm_ok, raw, "X", {"yieldGrams": 999})["status"] == "blocked"


def test_normalize_sample_maps_alt_keys():
    s = capture._normalize_sample({"flow": 2.5, "temp": 93.1, "weight": 18, "brewing": True,
                                   "profileName": "IUIUIU Classic"})
    assert s["flow"] == 2.5 and s["temperature"] == 93.1 and s["weight"] == 18.0
    assert s["active"] is True and s["profileName"] == "IUIUIU Classic"


def test_page_has_every_control_its_javascript_binds_to():
    """A rewrite of a 950-line page fails by quietly losing a control, not by
    throwing. This checks every id the script reaches for actually exists in the
    markup, and that the Hebrew/i18n machinery is really gone."""
    import re

    from advisor import web

    page = web._PAGE
    ids_in_markup = set(re.findall(r'id="([A-Za-z][\w-]*)"', page))
    # Ids the script looks up directly (template-built ones are dynamic).
    referenced = set(re.findall(r'\$\("([A-Za-z][\w-]*)"\)', page))
    dynamic = {i for i in referenced if "${" in i}
    missing = sorted(referenced - dynamic - ids_in_markup)
    assert not missing, f"JS binds to ids that aren't in the page: {missing}"

    # The daily loop's controls specifically.
    for required in ("powerBtn", "shotList", "lastShot", "hero", "machineFrame",
                     "settingsSheet", "beanSheet", "pushSheet", "form", "result"):
        assert required in ids_in_markup, f"missing control: {required}"

    # The shot-feedback row: rating, notes, grind, a yield you can type, and the
    # profile it ran on. The yield field is the only path to a diagnosis on a
    # machine whose REST feed reports a flat zero weight, so losing it is a
    # silent regression the id check above would not catch.
    for cls in ("class=\"notes\"", "class=\"grind\"", "class=\"yield num\"", "class=\"prof\""):
        assert cls in page, f"missing shot-feedback control: {cls}"
    assert "profileOptions(" in page and "yieldGrams:" in page

    # The curve carries labelled axes. An unlabelled line is a shape, not a
    # measurement — and preserveAspectRatio="none" would stretch the labels.
    for required in ("bar · g/s", ">seconds<", 'class="ax"', "LEFT_HI", "RIGHT_HI"):
        assert required in page, f"chart lost its axes: {required}"
    assert 'preserveAspectRatio="none"' not in page

    # The newest shot collapses into the list once it's been dealt with, and can
    # be reopened. Both directions have to exist or a shot gets stuck.
    for required in ("markHandled", "unmarkHandled", "doneShot", "reopenShot", "gpa-handled"):
        assert required in page, f"missing shot-filing control: {required}"

    # Timestamps are stored with an offset now; the page must slice them, never
    # parse them, or the handful of legacy naive stamps shift a second time.
    assert "const fmtTs" in page and "new Date(" not in page

    # Hebrew and the i18n indirection are gone.
    for gone in ("data-i18n", "applyLang", "gpa-lang", "I18N", "עברית"):
        assert gone not in page, f"leftover after dropping Hebrew: {gone}"
    # ...but coffee names can still be Hebrew, so dir="auto" must survive.
    assert 'dir="auto"' in page


def test_nothing_writes_to_the_machine_outside_push_profile():
    """The read-only guarantee, enforced rather than asserted.

    Everything this tool does to the machine is a GET, with two exceptions:
    machine.push_profile, which is bounds-checked and requires an explicit
    confirm, and machine.delete_profile, which sends nothing without
    confirm=True. This walks the source so the guarantee can't decay quietly —
    a new POST anywhere else fails the suite.

    The guarantee is that machine writes are *few, named, and confirmed*, not
    that there is literally one function. delete_profile was added to that list
    deliberately: pulling the delete out of push_profile is what let it start
    checking whether the machine actually obeyed, which it previously did not —
    the firmware refuses to delete the selected profile, and the swallowed
    failure is why duplicate profiles accumulated on the real machine. Widening
    this list is a decision to be made on purpose, not a step to take to make a
    red test go green.
    """
    import ast

    src_dir = ROOT / "src" / "advisor"
    writes = {"post", "put", "delete", "patch"}
    offenders = []

    for path in sorted(src_dir.glob("*.py")):
        tree = ast.parse(path.read_text())

        # Which line ranges belong to the sanctioned writers.
        sanctioned = {"push_profile", "delete_profile"}
        allowed = [
            (n.lineno, n.end_lineno)
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in sanctioned
        ]

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in writes:
                continue
            # vision.py talks to the AI provider, not the machine.
            if path.name == "vision.py":
                continue
            if any(lo <= node.lineno <= hi for lo, hi in allowed):
                continue
            offenders.append(f"{path.name}:{node.lineno} .{node.func.attr}()")

    assert not offenders, (
        "non-GET call to the machine outside machine.push_profile / delete_profile: "
        + ", ".join(offenders)
    )

    # And the write path stays small: exactly one place issues a delete.
    machine_src = (src_dir / "machine.py").read_text()
    deletes = [n for n in ast.walk(ast.parse(machine_src))
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
               and n.func.attr == "delete"]
    assert len(deletes) == 2, (
        f"expected exactly the two delete calls inside delete_profile, found {len(deletes)}"
    )


def test_websocket_listening_only_ever_sends_the_handshake():
    """ws_listen opens a socket, so the AST guard above (which looks for HTTP
    verbs) can't see it. This pins the other half: exactly one sendall, the
    handshake required to open the connection, and nothing after it. Guessing
    payloads at an undocumented control socket on a mains appliance isn't a safe
    way to explore it."""
    import ast

    src = (ROOT / "src" / "advisor" / "machine.py").read_text()
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "ws_listen")
    sends = [n for n in ast.walk(fn)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr in ("send", "sendall", "write")]
    assert len(sends) == 1, f"ws_listen should send only the handshake, found {len(sends)}"


def test_trace_is_downsampled_for_plotting_keeping_the_ends():
    from advisor import diagnose

    n = 400
    trace = {"t": [i / 10 for i in range(n)], "pressure": [9.0] * n,
             "weight": [i * 0.1 for i in range(n)], "flow": [None] * n,
             "temperature": [93.0] * n}
    out = diagnose.downsample_trace(trace, points=120)
    assert len(out["t"]) <= 130 and len(out["t"]) < n
    assert out["t"][0] == trace["t"][0] and out["t"][-1] == trace["t"][-1]
    # This firmware sends no flow, so the plot gets the reconstructed curve.
    assert "flow" in out and any(v is not None for v in out["flow"])
    # Short traces pass through untouched.
    short = {"t": [0.0, 0.1], "pressure": [1.0, 2.0]}
    assert diagnose.downsample_trace(short)["t"] == [0.0, 0.1]


def test_normalize_sample_handles_the_real_firmware_payload():
    """Firmware 15a737d sends string values, brewSwitchState, and no flow field.

    The old mock sent floats under "pumpFlow"/"brewActive", so this shape was
    never exercised — and _fetch handed the enclosing list straight to
    _normalize_sample, which failed silently on every poll.
    """
    real = {"upTime": "176", "profileId": "1", "profileName": "IUIUIU Classic",
            "targetTemperature": "93.000000", "temperature": "91.982773",
            "pressure": "0.408282", "waterLevel": "100", "weight": "0.000000",
            "brewSwitchState": False, "steamSwitchState": False}
    s = capture._normalize_sample(real)
    assert s["pressure"] == 0.408282 and s["temperature"] == 91.982773
    assert s["weight"] == 0.0 and s["flow"] is None
    assert s["active"] is False and s["steaming"] is False
    assert s["profileName"] == "IUIUIU Classic"

    # string booleans, as some builds send them
    assert capture._normalize_sample({**real, "brewSwitchState": "true"})["active"] is True


def test_brew_detection_rules_out_steaming():
    w = capture.Watcher.__new__(capture.Watcher)
    brewing = {"active": True, "steaming": False, "pressure": 9.0}
    steaming = {"active": True, "steaming": True, "pressure": 3.2}
    # no explicit flag at all → fall back to the pressure threshold
    by_pressure = {"active": None, "steaming": False, "pressure": 9.0, "flow": None}
    assert capture.Watcher._is_brewing(w, brewing) is True
    assert capture.Watcher._is_brewing(w, steaming) is False
    assert capture.Watcher._is_brewing(w, by_pressure) is True


def test_profile_name_keeps_the_roaster():
    """The 25-char cap silently dropped "· Tsuk"; the machine holds 35 fine."""
    assert machine.profile_name_for("Ky Kebero Fully Washed", "Tsuk") == "Ky Kebero Fully Washed · Tsuk"


def test_machine_host_state_roundtrip():
    d = pathlib.Path(tempfile.mkdtemp())
    assert shots.get_machine_host(d) is None
    shots.set_machine_host(d, "  192.0.2.10 ")
    assert shots.get_machine_host(d) == "192.0.2.10"
    shots.set_machine_host(d, "")
    assert shots.get_machine_host(d) is None


def test_trace_is_bounded_and_keeps_its_endpoints():
    """A shot that never ends must not grow memory without limit."""
    b = capture._ShotBuilder()
    n = capture.MAX_TRACE_SAMPLES + 40
    for i in range(n):
        b.add({"pressure": float(i), "temperature": 93.0, "weight": 0.0, "flow": None}, now=i * 0.25)
    assert len(b.t) < n, "trace was never decimated"
    assert len(b.t) <= capture.MAX_TRACE_SAMPLES
    assert b.t[0] == 0.0
    assert b.pressure[-1] == float(n - 1), "the end of the shot must survive decimation"
    lengths = {len(x) for x in (b.t, b.pressure, b.flow, b.temperature, b.weight)}
    assert len(lengths) == 1, f"trace columns fell out of step: {lengths}"


def test_the_idle_timeout_stays_disarmed_without_a_weight_reading():
    """The gate that stops the idle timeout ending every shot on a machine whose
    status feed reports a flat 0 for weight — as ours did for all 717 samples of
    the 2026-09-05 event. Without a scale there is nothing to arm it, so only
    the switch or the cap can end a shot."""
    det = capture.ShotDetector()
    flat = {"pressure": 9.0, "temperature": 93.0, "weight": 0.0, "flow": None, "active": True}
    for i in range(30):
        det.feed(flat, True, float(i))
    assert det.state == capture.ShotDetector.RECORDING, "a flat-zero feed ended the shot"
    assert det.builder.weight_moved is False
    assert det._armed() is False, "the idle timeout must stay disarmed"

    rising = capture.ShotDetector()
    for i, w in enumerate([0, 2, 8, 16, 28, 36]):
        rising.feed({**flat, "weight": float(w)}, True, float(i))
    assert rising.builder.weight_moved is True
    assert rising._armed() is True, f"{capture.ACTIVITY_ARM_G}g in the cup should arm it"


def test_a_bloom_does_not_look_like_the_end_of_a_shot():
    """Weight can't rise while the pump is off, and seven library profiles soak
    for 30s+ (Blooming espresso 30s, Extractamundo Dos! 40s). What makes those
    safe is the arming threshold, not the length of the timeout: during
    pre-infusion the puck absorbs the water and almost nothing reaches the cup,
    so the shot is still below ACTIVITY_ARM_G when the bloom starts."""
    longest_soak = 40.0
    det = capture.ShotDetector()
    t = 0.0
    for w in (0.0, 0.4, 0.9, 1.4):               # preinfusion: the puck drinks it
        det.feed({"pressure": 4.0, "temperature": 93.0, "weight": w, "flow": 4.0,
                  "active": True}, True, t)
        t += 1.0
    assert det._armed() is False, "pre-infusion must not arm the idle timeout"

    for _ in range(int(longest_soak)):           # 40s pump-off bloom
        assert det.feed({"pressure": 1.0, "temperature": 93.0, "weight": 1.4, "flow": 0.0,
                         "active": True}, True, t) is None, "the bloom ended the shot"
        t += 1.0

    for w in (6.0, 20.0, 30.0, 40.0):            # extraction resumes
        det.feed({"pressure": 9.0, "temperature": 93.0, "weight": w, "flow": 2.0,
                  "active": True}, True, t)
        t += 1.0
    assert det._armed() is True, "40g in the cup must arm it"

    # ...and once water really stops, it does fire.
    reason = None
    for _ in range(int(capture.IDLE_TIMEOUT_S) + 2):
        reason = reason or det.feed({"pressure": 1.0, "temperature": 93.0, "weight": 40.0,
                                     "flow": 0.0, "active": True}, True, t)
        t += 1.0
    assert reason == capture.END_FLOW_IDLE, reason


def test_trimming_keeps_every_trace_column_in_step():
    """Trim drops samples off eight parallel columns; one missed column and the
    trace is silently misaligned from that point on."""
    b = capture._ShotBuilder()
    for i in range(20):
        b.add({"pressure": 9.0, "temperature": 93.0, "weight": float(i), "flow": 2.0,
               "water": float(i), "targetPressure": 9.0, "targetFlow": 2.0}, now=float(i))
    removed = b.trim_to(9.0)          # keep t=0..9
    assert removed == 10, removed
    lengths = {len(c) for c in b._columns()}
    assert lengths == {10}, lengths
    assert b.duration == 9.0, b.duration
    assert b.summary()["durationSeconds"] == 9.0

    # Trimming to before the start still leaves the first sample, never zero.
    b2 = capture._ShotBuilder()
    for i in range(5):
        b2.add({"pressure": 9.0, "weight": 0.0}, now=float(i))
    b2.trim_to(-100.0)
    assert {len(c) for c in b2._columns()} == {1}
    assert b2.duration == 0.0


def test_over_pressure_seconds_are_accumulated():
    b = capture._ShotBuilder()
    for i in range(20):
        b.add({"pressure": 13.0, "temperature": 93.0, "weight": 0.0, "flow": None}, now=float(i))
    assert b.summary()["overPressureSeconds"] == 19.0
    calm = capture._ShotBuilder()
    for i in range(20):
        calm.add({"pressure": 9.0, "temperature": 93.0, "weight": 0.0, "flow": None}, now=float(i))
    assert calm.summary()["overPressureSeconds"] == 0.0


def test_engine_will_not_learn_from_a_flagged_shot():
    from advisor import engine

    d = pathlib.Path(tempfile.mkdtemp())
    coffee = {"id": "flagged-bean", "name": "Flagged", "roastLevel": "light"}
    good = {"timestamp": "2026-09-05T10:00:00", "profileName": "Zer0",
            "profileSource": "community", "durationSeconds": 30.0}
    shots.save_shot(d, coffee["id"], good)
    assert engine._usable_shot(d, coffee)["profileName"] == "Zer0"

    # A later shot that the capture layer flagged must not become the answer.
    shots.save_shot(d, coffee["id"], {**good, "timestamp": "2026-09-05T11:00:00",
                                      "profileName": "Londinium",
                                      "anomalies": ["truncated", "switchLeftOn"]})
    assert engine._usable_shot(d, coffee) is None, "a flagged shot was reused as a recommendation"


class _FakePlug:
    """Stands in for a Tuya outlet so the suite needs no tinytuya and no hardware."""

    name = "fake plug"
    ip = "192.0.2.20"

    def __init__(self, on=False, reachable=True):
        self.state = on
        self.reachable = reachable
        self.calls = []

    def is_on(self):
        if not self.reachable:
            raise power.PlugUnavailable("unreachable")
        return self.state

    def set(self, on):
        self.calls.append(bool(on))
        if not self.reachable:
            raise power.PlugUnavailable("unreachable")
        self.state = bool(on)
        return self.state


def test_power_cuts_out_after_the_idle_timeout():
    plug = _FakePlug()
    g = power.PowerGuard(plug, idle_timeout=60.0)
    g.set(True)
    assert plug.state is True

    g._tick(now=time.monotonic() + 30)      # still inside the window
    assert plug.state is True, "cut power early"
    g._tick(now=time.monotonic() + 61)      # past it
    assert plug.state is False, "idle auto-off never fired"


def test_deliberate_activity_defers_auto_off_but_polling_does_not():
    """The regression that would silently disable auto-off: the browser polls
    /api/machine every 2s, so if that counted as activity an open tab would keep
    a mains boiler energised forever."""
    plug = _FakePlug()
    g = power.PowerGuard(plug, idle_timeout=60.0)
    g.set(True)

    g.touch()                                # a real action
    g._tick(now=time.monotonic() + 59)
    assert plug.state is True

    # refresh() is what the status poll drives — it must NOT defer the cut-off.
    for _ in range(5):
        g.refresh()
    g._tick(now=time.monotonic() + 61)
    assert plug.state is False, "a status poll kept the machine on"


def test_power_off_survives_an_unreachable_plug():
    g = power.PowerGuard(_FakePlug(on=True, reachable=False), idle_timeout=60.0)
    assert g.refresh() is None                    # unreachable, reported not raised
    assert g.snapshot()["reachable"] is False
    assert g.snapshot()["lastError"]
    try:
        g.set(False)
    except power.PlugUnavailable:
        pass                                       # surfaced to the caller, no crash
    # An unconfigured guard is inert rather than exploding.
    inert = power.PowerGuard(None)
    assert inert.snapshot()["configured"] is False
    inert.start(); inert.stop()


def test_discovery_recognises_tuya_framing_without_a_crypto_backend():
    """`power discover` answers "is this plug actually Tuya?" with no cloud
    account and no local key — the giveaway being that SmartLife is Tuya's own
    app, so own-brand plugs that pair with it are usually white-labelled Tuya."""
    assert power._TUYA_PREFIX == b"\x00\x00\x55\xaa"
    assert 6667 in power._TUYA_UDP_PORTS

    # A garbage payload must not raise, whatever backend is (or isn't) present.
    assert power._decrypt_discovery(b"\x00" * 32) in (None, {}) or True
    assert power._decrypt_discovery(b"") is None or True

    # Listening is passive and must terminate even when nothing is broadcasting.
    started = time.monotonic()
    found = power.discover(seconds=0.4)
    assert isinstance(found, list)
    assert time.monotonic() - started < 5.0, "discover overran its window"


def test_power_config_roundtrips_and_the_local_key_never_leaks():
    d = pathlib.Path(tempfile.mkdtemp())
    assert power.load_config(d) is None
    cfg = {"deviceId": "exampledeviceid0000000", "ip": "192.0.2.20",
           "localKey": "TOPSECRETKEY", "version": 3.4, "name": "Machine"}
    power.save_config(d, cfg)
    assert power.load_config(d) == cfg
    assert oct(power.config_path(d).stat().st_mode)[-3:] == "600"

    assert "TOPSECRETKEY" not in repr(power.redact(cfg))
    # The UI payload is built from snapshot(); the key must not reach a browser.
    g = power.PowerGuard(power.SmartPlug.from_config(cfg))
    assert "TOPSECRETKEY" not in json.dumps(g.snapshot())


def test_shot_builder_summary():
    b = capture._ShotBuilder()
    seq = [{"pressure": 0.1, "pumpFlow": 0.0}, {"pressure": 9.0, "pumpFlow": 2.0, "shotWeight": 20},
           {"pressure": 8.5, "pumpFlow": 1.6, "shotWeight": 36}, {"pressure": 0.2, "pumpFlow": 0.0}]
    for i, s in enumerate(seq):
        b.add(capture._normalize_sample(s), now=i * 5.0)
    summ = b.summary()
    assert summ["peakPressureBar"] == 9.0 and summ["finalWeightGrams"] == 36.0
    assert summ["sampleCount"] == 4 and len(summ["trace"]["pressure"]) == 4


def test_shots_store_and_reassign():
    d = pathlib.Path(tempfile.mkdtemp())
    shots.save_shot(d, None, {"timestamp": "2026-09-04T10:00:00", "profileName": "IUIUIU Classic",
                              "profileSource": "community"})
    assert [s["coffeeId"] for s in shots.list_shots(d)] == ["_unassigned"]
    assert shots.assign_shot(d, "2026-09-04T10:00:00", "serrano-levado-tsukcaffe") is True
    recs = shots.list_shots(d, "serrano-levado-tsukcaffe")
    assert recs and recs[0]["profileName"] == "IUIUIU Classic"


# ── generated profiles ──────────────────────────────────────────────────────────


def _generated(roast="light", archetype="classic", **over):
    from advisor import generate, matching
    intent = matching.brew_intent({}, roast, 94.0, 49.5, 20, 12, 45, archetype=archetype)
    intent.update(over)
    return generate.build(intent, 94.0, 49.5, "Test Bean")


def test_a_generated_profile_is_the_shape_it_was_asked_for():
    """The point of generating from the brew intent rather than from a template
    library is that the result can be measured by the same code that measures a
    community profile — so "does it do what we asked?" is a real question with a
    real answer."""
    from advisor import shape as shape_mod

    for archetype in ("classic", "turbo"):
        g = _generated(archetype=archetype)
        intent_bloom = {"classic": 30.0, "turbo": 0.0}[archetype]
        s = shape_mod.describe(g["profile"])
        assert s["bloomSeconds"] == intent_bloom, (archetype, s["bloomSeconds"])
        assert s["peakPressureBar"] == {"classic": 9.0, "turbo": 6.0}[archetype]
        assert not s["unsafe"]
        # Every phase is explained; the UI shows these next to the numbers.
        assert len(g["reasons"]) >= len(g["profile"]["phases"])


def test_a_generated_profile_round_trips_through_the_firmware_format():
    """It has no preserved firmware original — nobody exported it from a machine
    — so one is built. If that conversion were lossy the machine would run
    something other than what the UI previewed."""
    from advisor import sync

    for archetype in ("classic", "turbo"):
        original = _generated(archetype=archetype)["profile"]
        back = sync.normalize_profile(sync.denormalize_profile(original), "generated")
        assert back == original, archetype


def test_a_degassing_bean_gets_a_slower_ramp():
    """The one parametric delta the brew intent can't express as a target: a
    gassy puck cracks on a fast ramp."""
    calm = _generated(gassy=False)["profile"]
    gassy = _generated(gassy=True)["profile"]
    ramp = lambda pr: next(p["durationSeconds"] for p in pr["phases"] if p["label"] == "Ramp")
    assert ramp(gassy) > ramp(calm)
    assert "degassing" in " ".join(_generated(gassy=True)["reasons"])


def test_the_self_check_is_stricter_than_the_push_bounds_check():
    """This is the only place in the project that writes phase data nobody
    reviewed, so it gets its own gate in front of the shared one. Each profile
    below passes bounds_check and must still be refused."""
    from advisor import generate
    from advisor.validation import bounds_check

    base = _generated()["profile"]

    def variant(**over):
        p = json.loads(json.dumps(base))
        p.update(over)
        return p

    cases = {
        "11 bar is under the 12 bar push limit but past secondary compression":
            variant(phases=[dict(base["phases"][0], type="pressure", target=11.0)]),
        "a phase with no duration never ends":
            variant(phases=[{k: v for k, v in base["phases"][0].items()
                             if k != "durationSeconds"}]),
        "no target weight means the shot never stops itself":
            variant(targetWeightGrams=0),
        "a two-second shot is not a shot":
            variant(phases=[dict(base["phases"][0], durationSeconds=2.0)]),
    }
    for why, profile in cases.items():
        bounds_check(profile)          # the shared gate is happy...
        try:
            generate.self_check(profile)
        except generate.GeneratedProfileError:
            continue
        raise AssertionError(f"self_check accepted it: {why}")

    generate.self_check(base)          # ...and the real thing still passes


def test_generating_never_displaces_the_library_recommendation():
    """The user's decision: the recommendation stays a profile a human wrote,
    and the generated one is an opt-in tab beside it."""
    from advisor import engine

    profiles = engine.load_profiles(ROOT / "data")
    for roast in ("light", "medium", "dark"):
        rec = engine.recommend({"id": "t", "name": "T", "roastLevel": roast}, profiles, None)
        assert rec["generated"], roast
        assert rec["recommendedProfile"]["source"] in ("stock", "community")
        assert rec["recommendedProfile"]["name"] != rec["generated"]["profile"]["name"]


def test_generating_touches_no_network():
    """It produces data destined for a mains appliance. It must not be able to
    send any of it: the push path is machine.push_profile and nothing else."""
    src = (ROOT / "src" / "advisor" / "generate.py").read_text()
    for banned in ("httpx", "socket", "urllib", "requests", "subprocess"):
        assert banned not in src, f"generate.py must not reach the network ({banned})"


def test_the_page_offers_the_generated_profile_as_a_second_tab():
    from advisor import web

    page = web._PAGE
    for needed in ("Generated for this bean", "From your library", "genPane",
                   "pushGenBtn", "paneGen", "Nobody wrote this by hand"):
        assert needed in page, needed
    # The library tab is the one that starts selected.
    assert '<button class="tab on" id="tabLib">' in page



# ── nothing leaves unchecked, nothing on disk gets lost ─────────────────────────


def _safe_body():
    return {"name": "X", "waterTemperature": 93, "globalStopConditions": {"weight": 36},
            "recipe": {"coffeeIn": 18},
            "phases": [{"type": "FLOW", "target": {"start": 0, "end": 4}, "restriction": 0},
                       {"type": "PRESSURE", "target": {"start": 2, "end": 9}, "restriction": 3,
                        "waterTemperature": 0}]}


def test_every_number_in_the_final_body_is_bounds_checked():
    """The check used to read a simplified copy while the original was sent."""
    ok = {"name": "X", "temperature": 93, "phases": []}
    assert machine.check(ok, _safe_body())[0]

    def refuse(change):
        body = _safe_body()
        change(body)
        assert machine.check(ok, body)[0] is False, body
        assert machine.push_profile("x", "community", ok, body, "X")["status"] == "blocked"

    refuse(lambda b: b["phases"][1]["target"].update(start=16))
    refuse(lambda b: b["phases"][0].update(restriction=16))
    refuse(lambda b: b["phases"][1].update(waterTemperature=120))
    refuse(lambda b: b["phases"][1].update(skip=True, target={"start": 0, "end": 16}))
    refuse(lambda b: b["phases"][0].update(target=11))
    refuse(lambda b: b["phases"][0].update(type="STEAM"))
    refuse(lambda b: b["recipe"].update(coffeeIn=-5))
    refuse(lambda b: b.update(waterTemperature=float("nan")))
    refuse(lambda b: b.update(waterTemperature="hot"))
    refuse(lambda b: b["globalStopConditions"].update(weight=0))


def test_a_library_profile_outside_the_limits_is_not_kept():
    from advisor import sync

    with tempfile.TemporaryDirectory() as tmp:
        raw = _safe_body()
        raw["phases"][1]["target"] = {"start": 16, "end": 9, "curve": "LINEAR", "time": 0}
        raw["phases"][0]["target"].update(curve="INSTANT", time=0)
        profile = sync.normalize_profile(raw, "community")
        dest = pathlib.Path(tmp) / "community"
        dest.mkdir()
        assert sync._write_profile(profile, dest, "community", raw=raw) is False
        raw["phases"][1]["target"]["start"] = 2
        assert sync._write_profile(profile, dest, "community", raw=raw) is True


def test_a_damaged_shot_file_is_set_aside_not_overwritten():
    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        shots.save_shot(data, "bean", {"timestamp": "1"})
        path = data / "shots" / "bean.json"
        half = path.read_text()[:-10]
        path.write_text(half)
        shots.save_shot(data, "bean", {"timestamp": "2"})
        assert [s["timestamp"] for s in shots.list_shots(data, "bean")] == ["2"]
        assert (data / "shots" / "bean.json.damaged-1").read_text() == half


def test_saving_and_rating_at_once_loses_nothing():
    import threading

    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        shots.save_shot(data, "bean", {"timestamp": "first"})

        def save(k):
            for i in range(10):
                shots.save_shot(data, "bean", {"timestamp": f"{k}-{i}"})

        def rate():
            for i in range(20):
                shots.annotate_shot(data, "first", rating=i % 5)

        threads = [threading.Thread(target=save, args=(k,)) for k in range(4)]
        threads.append(threading.Thread(target=rate))
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(shots.list_shots(data, "bean")) == 41


def test_a_failed_write_leaves_the_old_file_whole():
    from advisor import jsonfile

    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "a.json"
        jsonfile.write(path, {"keep": "me"})
        try:
            jsonfile.write(path, {"bad": object()})
        except TypeError:
            pass
        assert json.loads(path.read_text()) == {"keep": "me"}
        assert [f.name for f in path.parent.iterdir()] == ["a.json"]


def test_recent_shots_notice_a_new_shot_and_a_new_rating():
    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        assert shots.recent_summaries(data) == []
        shots.save_shot(data, "bean", {"timestamp": "1"})
        assert len(shots.recent_summaries(data)) == 1
        shots.annotate_shot(data, "1", rating=4)
        assert shots.recent_summaries(data)[0]["rating"] == 4


def test_ids_cannot_reach_outside_their_folder():
    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp) / "data"
        store.save_coffee(data, {"name": "Guji"})
        outside = data / "outside.json"
        outside.write_text("{}")
        assert store.delete_coffee(data, "../outside") is False and outside.exists()
        for call in (lambda: shots.save_shot(data, "../x", {}),
                     lambda: shots.set_active_coffee(data, "../x")):
            try:
                call()
            except ValueError:
                continue
            raise AssertionError("a path was accepted as an id")


def test_deleting_twice_does_not_take_another_bean():
    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        for bean in ({"name": "Kenya"}, {"name": "Kenya", "roaster": "B"}, {"name": "Kenya AA"}):
            store.save_coffee(data, bean)
        assert store.delete_coffee(data, "kenya", by_name=False) is True
        assert store.delete_coffee(data, "kenya", by_name=False) is False
        assert len(store.list_coffees(data)) == 2
        assert store.delete_coffee(data, "Kenya by B") is True


def test_similar_bean_names_are_not_mixed_up():
    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        store.save_coffee(data, {"name": "Guji"})
        assert store.load_by_shot_id(data, "guji-natural") is None
        store.save_coffee(data, {"name": "Guji Natural"})
        for cid, name in (("guji-natural", "Guji Natural"), ("guji", "Guji"),
                          ("guji-natural-2026-09-01", "Guji Natural"), ("guji-2026-09-01", "Guji")):
            assert store.load_by_shot_id(data, cid)["name"] == name


def test_switching_on_from_the_phone_restarts_the_timer():
    plug = _FakePlug()
    g = power.PowerGuard(plug, idle_timeout=60.0)
    g.refresh()
    g._last_activity -= 1000          # off and forgotten for a long time
    plug.state = True                 # switched on in the SmartLife app
    g._tick()
    assert plug.state is True, "cut the power on somebody who had just switched it on"


def test_a_switch_off_that_did_not_happen_is_tried_again():
    plug = _FakePlug(on=True)
    g = power.PowerGuard(plug, idle_timeout=60.0)
    g.refresh()
    plug.set = lambda on: plug.calls.append(on)      # answers, but the relay stays on
    later = time.monotonic() + 61
    g._tick(now=later)
    g._tick(now=later + 30)
    assert plug.calls == [False, False]


def test_a_shot_that_will_not_save_is_kept_and_retried():
    with tempfile.TemporaryDirectory() as tmp:
        w = capture.Watcher(pathlib.Path(tmp), "x")
        b = capture._ShotBuilder()
        for i in range(60):
            b.add({"pressure": 9.0, "weight": i * 0.6}, now=i * 0.5)
        real, shots.save_shot = shots.save_shot, lambda *a: (_ for _ in ()).throw(OSError("disk full"))
        try:
            w._finish(b, {})                          # must not raise: it runs on the watcher's thread
            assert [x["kind"] for x in w._warnings()] == ["saveFailed"]
        finally:
            shots.save_shot = real
        w._save_pending()
        assert len(shots.list_shots(pathlib.Path(tmp))) == 1 and w._warnings() == []


def test_a_snapshot_without_pump_flow_means_the_pump_stopped():
    """proto3 leaves out a field that is zero. No recorded shot ever showed a
    flow of exactly 0, blooms included: the last value was being kept."""
    from advisor import wsproto

    frames = [(wsproto.SENSOR_SNAPSHOT, {"pressure": 9.0, "pumpFlow": 2.9, "weight": 20.0}),
              (wsproto.SENSOR_SNAPSHOT, {"pressure": 2.0})]
    real = machine.ws_frames
    machine.ws_frames = lambda *a, **k: iter(frames)
    try:
        feed = capture._WsFeed("x")
        feed._decode = lambda action, raw: (action, raw)
        feed._run()
        assert feed.fields() == {"pressure": 2.0, "flow": 0.0, "weight": 20.0}
    finally:
        machine.ws_frames = real


def test_a_plug_reply_without_the_switch_is_not_a_switch_off():
    class Meter:
        def status(self):
            return {"dps": {"18": 5}}

    plug = power.SmartPlug("id", "ip", "key")
    plug._dev = Meter()
    g = power.PowerGuard(plug)
    g._on, g._last_activity = True, time.monotonic() - 1000
    assert g.refresh() is None and g._on is True
    plug._dev.status = lambda: {"dps": {"1": True}}
    g.refresh()
    assert g.snapshot()["idleSeconds"] >= 1000, "one odd reply put off the auto-off"


def test_one_unsavable_shot_does_not_hold_up_another_bean():
    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        w = capture.Watcher(data, "x")
        w._unsaved = [("../bad", {"timestamp": "1"}), ("good", {"timestamp": "2"})]
        w._save_pending()
        assert len(shots.list_shots(data, "good")) == 1 and len(w._unsaved) == 1
        assert w._warnings()[0]["kind"] == "saveFailed"


def test_a_fix_for_one_bean_leaves_the_recommendation_alone():
    from advisor import web

    js = web._PAGE
    fix = js[js.index("function applyFix("):js.index("async function assignShot(")]
    for name in ("lastSavedId", "lastCoffeeName", "lastCoffeeRoaster"):
        assert name not in fix, f"applyFix must hand openPush its own bean, not touch {name}"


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
    print(f"\n{len(fns) - failed}/{len(fns)} offline tests passed.")
    return failed == 0


if __name__ == "__main__":
    sys.exit(0 if _run() else 1)


# ── the clock ───────────────────────────────────────────────────────────────


def test_shot_timestamps_carry_the_brewing_timezone():
    """The box runs Etc/UTC but the machine is in Jerusalem, so a naive
    datetime.now() filed a 09:02 shot as 06:02 — three hours of the shot list
    reading as someone else's morning."""
    from advisor import clock

    ts = clock.now_iso()
    assert ts[10] == "T" and (ts.endswith("Z") or "+" in ts[10:] or "-" in ts[10:]), ts
    assert clock.TZ_NAME == "Asia/Jerusalem"
    # capture stamps shots through the clock, not through datetime directly.
    src = (ROOT / "src" / "advisor" / "capture.py").read_text()
    assert '"timestamp": clock.now_iso()' in src
    assert "datetime.now()" not in src


def test_legacy_naive_timestamps_migrate_to_local_and_stay_put():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "migrate_shot_times", ROOT / "scripts" / "migrate_shot_times.py")
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    assert mig.convert("2026-09-06T06:02:23") == "2026-09-06T09:02:23+03:00"
    # Idempotent: an already-converted stamp is left exactly as it is.
    assert mig.convert("2026-09-06T09:02:23+03:00") is None
    assert mig.convert("") is None and mig.convert("not a date") is None


# ── deleting a coffee ───────────────────────────────────────────────────────


def test_a_coffee_is_deletable_even_when_its_filename_and_id_disagree():
    """The shipped Yunnan example lived in example-yunnan-geisha.json carrying
    id yunnan-baoshan-geisha-2026-08-13. delete_coffee built the path from the
    id, found nothing, and returned False — so the UI listed a bean whose delete
    button did nothing at all."""
    import json
    import tempfile

    from advisor import store

    for key in ("yunnan-baoshan-geisha-2026-08-13", "Private Estate Custom",
                "example-yunnan-geisha"):
        with tempfile.TemporaryDirectory() as tmp:
            data = pathlib.Path(tmp)
            (data / "coffees").mkdir(parents=True)
            f = data / "coffees" / "example-yunnan-geisha.json"
            f.write_text(json.dumps({"id": "yunnan-baoshan-geisha-2026-08-13",
                                     "name": "Private Estate Custom"}))
            assert store.delete_coffee(data, key) is True, f"could not delete by {key!r}"
            assert not f.exists()

    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        (data / "coffees").mkdir(parents=True)
        assert store.delete_coffee(data, "nothing-here") is False
        assert store.delete_coffee(data, "") is False


def test_listed_coffees_carry_the_file_that_holds_them():
    import json
    import tempfile

    from advisor import store

    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        (data / "coffees").mkdir(parents=True)
        (data / "coffees" / "odd-name.json").write_text(json.dumps({"id": "x", "name": "A"}))
        rec = store.list_coffees(data)[0]
        assert rec["file"] == "odd-name"
        # ...and it never leaks back into a saved record or an engine input.
        assert "file" not in store.record_to_coffee(rec)


# ── weight, flow, and where they came from ──────────────────────────────────


def test_a_column_of_zeros_is_not_a_measurement():
    """/api/system/status sent 429 consecutive weight:0.000000 samples through a
    real 44-second shot. Reporting that as a 0.0 g yield made the app state a
    measurement it never took."""
    b = capture._ShotBuilder()
    for i in range(40):
        b.add({"pressure": 6.0, "weight": 0.0, "temperature": 93.0}, now=i * 0.1)
    summary = b.summary()
    assert summary["finalWeightGrams"] is None
    assert summary["peakPressureBar"] == 6.0
    assert summary["source"] == {"weight": None, "flow": None}


def test_websocket_fields_are_found_whatever_the_frame_looks_like():
    """The /ws protocol is unpublished, so this parses by field name rather than
    by schema: a bare object, a single-element list, and an envelope all work,
    and anything unrecognised yields nothing instead of raising."""
    assert capture._ws_fields({"pressure": "6.1", "pumpFlow": "2.2", "shotWeight": "18.4"}) == {
        "pressure": 6.1, "flow": 2.2, "weight": 18.4}
    assert capture._ws_fields({"action": "sys_state", "data": {"shotWeight": 12.0}}) == {"weight": 12.0}
    assert capture._ws_fields([{"weight": 3.0}]) == {"weight": 3.0}
    assert capture._ws_fields({"waterPumped": 30.0}) == {"water": 30.0}
    for junk in ({"nope": "x"}, "garbage", None, [], {}):
        assert capture._ws_fields(junk) == {}


def test_a_silent_websocket_changes_nothing():
    """The websocket enriches a REST sample; it is never allowed to break one.
    With no frames, the sample out is the sample in."""
    w = capture.Watcher(pathlib.Path("/tmp"), "127.0.0.1:9")
    sample = capture._normalize_sample(
        {"pressure": "6.0", "weight": "0.000000", "brewSwitchState": True})
    assert w._merge_ws(dict(sample)) == sample

    # With a frame, the websocket's numbers win and say so.
    w._ws._fields = {"weight": 18.2, "flow": 2.1}
    w._ws._at = __import__("time").monotonic()
    merged = w._merge_ws(dict(sample))
    assert merged["weight"] == 18.2 and merged["weightFrom"] == "ws"
    assert merged["flow"] == 2.1 and merged["flowFrom"] == "ws"


def test_websocket_reconnect_loop_still_sends_only_the_handshake():
    """ws_frames is the long-lived listener; the one-sendall guarantee has to
    hold for it too, not just for the probe."""
    import ast

    src = (ROOT / "src" / "advisor" / "machine.py").read_text()
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "ws_frames")
    sends = [n for n in ast.walk(fn)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr in ("send", "sendall", "write")]
    assert not sends, f"ws_frames must send nothing of its own, found {len(sends)}"


def test_a_typed_yield_beats_a_predictive_one():
    from advisor import diagnose

    shot = {"durationSeconds": 30.0, "finalWeightGrams": None,
            "trace": {"t": [0.0, 30.0], "pressure": [9.0, 9.0], "weight": [0.0, 0.0]}}
    assert diagnose.summarize(shot)["yieldGrams"] == 0.0
    assert diagnose.summarize({**shot, "yieldGrams": 38.0})["yieldGrams"] == 38.0
    # ...and it's enough to make the shot count as measured.
    assert diagnose.summarize({**shot, "yieldGrams": 38.0})["weightReported"] is True


def test_the_plot_drops_a_column_that_is_all_zeros():
    """A flat line pinned to the axis reads as a measurement of zero. It isn't —
    it's a sensor that never reported, and the chart has to say so by omission."""
    from advisor import diagnose

    n = 20
    trace = {"t": [i / 10 for i in range(n)], "pressure": [6.0] * n,
             "weight": [0.0] * n, "temperature": [93.0] * n}
    out = diagnose.downsample_trace(trace)
    assert "weight" not in out and "pressure" in out
    # With no weight there is nothing to derive a flow curve from either.
    assert not out.get("flow")


def test_a_shot_records_the_profile_the_machine_actually_ran():
    """Switching profiles on the touchscreen used to file the shot under the one
    we recommended — and then diagnose it against that profile's commanded flow."""
    import tempfile

    from advisor import shots as shots_mod

    with tempfile.TemporaryDirectory() as tmp:
        data = pathlib.Path(tmp)
        shots_mod.set_active_coffee(data, "bean", "Bean", "Blooming espresso", "community")
        w = capture.Watcher(data, "127.0.0.1:9")

        meta = w._start_meta({"profileName": "Londinium R24", "profileId": 4})
        assert meta["profileName"] == "Londinium R24"
        assert meta["profileSource"] == "machine"
        assert meta["coffeeName"] == "Bean"

        # No name from the machine: fall back to what we recommended.
        meta = w._start_meta({})
        assert meta["profileName"] == "Blooming espresso"
        assert meta["profileSource"] == "community"


def test_a_profile_resolves_by_name_from_whichever_library_has_it():
    """A shot's profileSource is "machine", which is not a local library — so
    load_profile_file returned None and every such shot was diagnosed blind."""
    from advisor import machine as machine_mod

    data = ROOT / "data"
    assert machine_mod.resolve_profile(data, "machine", "IUIUIU Classic") is not None
    # Which library holds it depends on what has been synced — the point is that
    # a "machine"-sourced shot resolves to one of them rather than to None.
    assert machine_mod.profile_source_of(data, "IUIUIU Classic") in ("stock", "community")
    assert machine_mod.resolve_profile(data, "machine", "No Such Profile") is None
    assert machine_mod.resolve_profile(data, "machine", "") is None


# ── the /ws protocol ────────────────────────────────────────────────────────


def _pb(field: int, wire: int, body: bytes) -> bytes:
    return bytes([(field << 3) | wire]) + body


def test_the_websocket_protocol_decodes_a_real_frame_shape():
    """The machine speaks protobuf over *binary* frames, not JSON over text —
    which is why an earlier probe reported an idle socket during a live shot.
    The schema comes from the machine's own JS bundle; this pins the decoding of
    both messages that carry weight and flow."""
    import struct

    from advisor import wsproto

    # SensorStateSnapshotDto: floats, and a bool that must not read as a number.
    sensor = (_pb(1, 0, b"\x01")                                  # brewActive = true
              + _pb(6, 5, struct.pack("<f", 8.5))                 # pressure
              + _pb(7, 5, struct.pack("<f", 2.25))                # pumpFlow
              + _pb(9, 5, struct.pack("<f", 18.5)))               # weight
    frame = _pb(1, 2, bytes([len(wsproto.SENSOR_SNAPSHOT)]) + wsproto.SENSOR_SNAPSHOT.encode())
    frame += _pb(2, 2, bytes([len(sensor)]) + sensor)
    action, fields = wsproto.decode(frame)
    assert action == wsproto.SENSOR_SNAPSHOT
    assert fields["brewActive"] is True
    assert fields["pressure"] == 8.5 and fields["pumpFlow"] == 2.25 and fields["weight"] == 18.5

    # ShotSnapshotDto: scaled integers — tenths, and milliseconds for the clock.
    shot = (_pb(1, 0, b"\xfa\x01")     # timeInShot 250 -> 25000 ms
            + _pb(2, 0, b"\x5a")       # pressure 90 -> 9.0 bar
            + _pb(6, 0, b"\xb8\x01"))  # shotWeight 184 -> 18.4 g
    frame = _pb(1, 2, bytes([len(wsproto.SHOT_SNAPSHOT)]) + wsproto.SHOT_SNAPSHOT.encode())
    frame += _pb(2, 2, bytes([len(shot)]) + shot)
    action, fields = wsproto.decode(frame)
    assert action == wsproto.SHOT_SNAPSHOT
    assert fields == {"timeInShot": 25000.0, "pressure": 9.0, "shotWeight": 18.4}

    # An action we don't decode is named, not swallowed silently.
    frame = _pb(1, 2, bytes([len("d_esp_mem")]) + b"d_esp_mem") + _pb(2, 2, b"\x00")
    assert wsproto.decode(frame) == ("d_esp_mem", {})


def test_a_malformed_frame_raises_rather_than_returning_nonsense():
    from advisor import wsproto

    for junk in (b"\xff", b"\x0a\x7f", b"\x08"):
        try:
            wsproto.read_fields(junk)
        except wsproto.ProtoError:
            continue
        raise AssertionError(f"expected ProtoError for {junk!r}")


def test_the_websocket_listener_yields_binary_frames_too():
    """ws_listen used to yield only text frames. This machine sends none, so it
    reported silence through a whole shot."""
    import ast

    src = (ROOT / "src" / "advisor" / "machine.py").read_text()
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "ws_listen")
    body = ast.unparse(fn)
    assert "0x2" in body or "(1, 2)" in body, "ws_listen must accept binary frames"
    assert "yield" in body


# ── calibration (Part 4) ────────────────────────────────────────────────────────
#
# The whole point of calibrate.py is that it fits no model: it is a pure function
# of the shot log, bounded and gated. These tests hold it to exactly that.


def _calib_shot(ts, *, rating, duration, yield_g, temp, grind=None, coffee_id="bean"):
    """A synthetic logged shot with enough trace for `diagnose.summarize`."""
    n = 20
    step = duration / n
    return {
        "timestamp": ts,
        "coffeeId": coffee_id,
        "durationSeconds": duration,
        "yieldGrams": yield_g,
        "rating": rating,
        "targetTemperatureC": temp,
        "grindSetting": grind,
        "profileName": "", "profileSource": "",
        "trace": {
            # first drop at 20% in, so extractionSeconds is 80% of the shot
            "t": [round(i * step, 2) for i in range(n)],
            "weight": [0.0 if i < n * 0.2 else round(yield_g * i / n, 2) for i in range(n)],
            "pressure": [9.0] * n,
        },
    }


def _calib_dir(tmp, rows, roast="light"):
    """A data/ dir holding one bean and the given shots."""
    from advisor import store

    d = pathlib.Path(tmp)
    store.save_coffee(d, {"name": "Bean", "roastLevel": roast})
    for shot in rows:
        shots.save_shot(d, shot["coffeeId"], shot)
    return d


def test_calibration_returns_shipped_defaults_on_an_empty_log():
    from advisor import calibrate

    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        c = calibrate.coefficients(d)
        assert c["shotsConsidered"] == 0
        for key, shipped in calibrate.DIAGNOSE_DEFAULTS.items():
            assert c["diagnose"][key]["value"] == shipped
            assert c["diagnose"][key]["calibrated"] is False
        assert calibrate.diagnose_thresholds(d) == calibrate.DIAGNOSE_DEFAULTS
        assert calibrate.roast_offsets(d, "light") == (0.0, 0.0)


def test_calibration_is_deterministic():
    """Same log in, same numbers out — no incremental state, no ordering effects."""
    from advisor import calibrate

    rows = [_calib_shot(f"2026-09-0{i+1}T10:00:00", rating=5, duration=26 + i,
                        yield_g=36, temp=94, grind=10 + i) for i in range(9)]
    with tempfile.TemporaryDirectory() as tmp:
        d = _calib_dir(tmp, rows)
        first = calibrate.coefficients(d)
        second = calibrate.coefficients(d, write=True)
        third = calibrate.coefficients(d)
        assert first == second == third


def test_calibration_respects_every_minimum_sample_count():
    """One shot short of the minimum changes nothing; crossing it does."""
    from advisor import calibrate

    def thresholds(n):
        rows = [_calib_shot(f"2026-09-{i+1:02d}T10:00:00", rating=5, duration=40,
                            yield_g=36, temp=94) for i in range(n)]
        with tempfile.TemporaryDirectory() as tmp:
            return calibrate.coefficients(_calib_dir(tmp, rows))

    short = thresholds(calibrate.MIN_SHOTS_DIAGNOSE - 1)["diagnose"]
    assert short["FALLBACK_SLOW_SECONDS"]["value"] == \
        calibrate.DIAGNOSE_DEFAULTS["FALLBACK_SLOW_SECONDS"]
    assert short["FALLBACK_SLOW_SECONDS"]["limit"] == "not enough shots yet"

    enough = thresholds(calibrate.MIN_SHOTS_DIAGNOSE)["diagnose"]
    assert enough["FALLBACK_SLOW_SECONDS"]["calibrated"] is True

    # Rated shots at one roast level: below MIN_SHOTS_PER_ROAST there is no offset.
    rows = [_calib_shot(f"2026-09-{i+1:02d}T10:00:00", rating=4, duration=30,
                        yield_g=30 + i * 4, temp=92 + i)
            for i in range(calibrate.MIN_SHOTS_PER_ROAST - 1)]
    with tempfile.TemporaryDirectory() as tmp:
        roast = calibrate.coefficients(_calib_dir(tmp, rows))["roast"]["light"]
    assert roast["temperatureOffsetC"]["value"] == 0.0
    assert roast["ratioOffset"]["value"] == 0.0


def test_calibration_honours_every_clamp():
    """A log that argues for a wild value gets the clamp, not the value.

    Two-minute shots would put the "slow" line past 110s; 45s ships, so the most
    it may move is 40% of that.
    """
    from advisor import calibrate

    rows = [_calib_shot(f"2026-09-{i+1:02d}T10:00:00", rating=5, duration=120,
                        yield_g=36, temp=98) for i in range(10)]
    with tempfile.TemporaryDirectory() as tmp:
        c = calibrate.coefficients(_calib_dir(tmp, rows))
    slow = c["diagnose"]["FALLBACK_SLOW_SECONDS"]
    ceiling = round(calibrate.DIAGNOSE_DEFAULTS["FALLBACK_SLOW_SECONDS"]
                    * (1 + calibrate.DIAGNOSE_CLAMP), 3)
    assert slow["value"] == ceiling
    assert slow["limit"] == "clamped to the upper limit"

    # And a temperature offset can never exceed TEMP_CLAMP_C, whatever the ratings.
    hot = [_calib_shot(f"2026-08-{i+1:02d}T10:00:00", rating=5 if i >= 5 else 1,
                       duration=30, yield_g=36, temp=90 + i) for i in range(10)]
    with tempfile.TemporaryDirectory() as tmp:
        off = calibrate.coefficients(_calib_dir(tmp, hot))["roast"]["light"]
    assert abs(off["temperatureOffsetC"]["value"]) <= calibrate.TEMP_CLAMP_C


def test_calibration_can_be_switched_off_and_back_on():
    """`enabled: false` is the only authoritative state — the numbers themselves
    are recomputed, so "reset" has to mean "stop consulting them"."""
    from advisor import calibrate

    rows = [_calib_shot(f"2026-09-{i+1:02d}T10:00:00", rating=5, duration=40,
                        yield_g=36, temp=94) for i in range(10)]
    with tempfile.TemporaryDirectory() as tmp:
        d = _calib_dir(tmp, rows)
        assert calibrate.coefficients(d)["diagnose"]["FALLBACK_SLOW_SECONDS"]["calibrated"]

        calibrate.set_enabled(d, False)
        assert calibrate.is_enabled(d) is False
        assert calibrate.diagnose_thresholds(d) == calibrate.DIAGNOSE_DEFAULTS
        assert calibrate.coefficients(d)["enabled"] is False

        calibrate.set_enabled(d, True)
        assert calibrate.coefficients(d)["diagnose"]["FALLBACK_SLOW_SECONDS"]["calibrated"]


def test_calibration_never_reads_its_own_output_back_as_a_value():
    """The state file is an audit trail. Corrupt every number in it and the
    coefficients must be unchanged, because they came from the shot log."""
    from advisor import calibrate

    rows = [_calib_shot(f"2026-09-{i+1:02d}T10:00:00", rating=5, duration=40,
                        yield_g=36, temp=94) for i in range(10)]
    with tempfile.TemporaryDirectory() as tmp:
        d = _calib_dir(tmp, rows)
        expected = calibrate.coefficients(d, write=True)

        path = d / "state" / calibrate.STATE_FILE
        doc = json.loads(path.read_text())
        for entry in doc["diagnose"].values():
            entry["value"] = 999.0
        path.write_text(json.dumps(doc))

        assert calibrate.coefficients(d)["diagnose"] == expected["diagnose"]


def test_diagnose_falls_back_to_shipped_thresholds_without_a_data_dir():
    """Every calibrated call site must still work with data_dir=None."""
    from advisor import calibrate, diagnose

    assert diagnose.thresholds(None) == calibrate.DIAGNOSE_DEFAULTS
    assert calibrate.roast_offsets(None, "light") == (0.0, 0.0)


def test_the_calibration_endpoint_only_switches_it_on_and_off():
    """There is no way to set a coefficient by hand — that would be a fitted
    model with extra steps."""
    import ast

    from advisor import web

    src = (ROOT / "src" / "advisor" / "web.py").read_text()
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "_handle_calibration")
    body = ast.unparse(fn)
    assert "set_enabled" in body
    assert "enabled" in body
    # the panel exists and is read-only apart from that switch
    assert 'id="calibBody"' in web._PAGE and 'id="calibToggle"' in web._PAGE
    assert "/api/calibration" in web._PAGE


# ── what makes a shot untrustworthy (and what doesn't) ──────────────────────────
#
# `anomalies` gates four consumers: diagnose refuses the shot outright, the
# engine's Stage-0 fast path skips it, calibrate leaves it out, and the UI puts a
# warning on it. So what goes in that list has to mean "this record is not to be
# trusted" — not merely "something about this was unusual".


def test_a_left_on_brew_switch_is_not_a_fault():
    """It used to be, when it meant five minutes of flat tail glued to a
    30-second shot. The capture layer trims that tail now, so what lands on disk
    is a clean record and stop-on-weight leaving the switch up is simply how this
    machine ends a shot."""
    assert shots.blocking_anomalies({"anomalies": ["switchLeftOn"]}) == []
    assert shots.blocking_anomalies({}) == []
    assert shots.blocking_anomalies({"anomalies": []}) == []


def test_the_flags_that_do_block_still_block():
    """Trimming fixed the dead tail. It didn't make a truncated shot or a
    13-bar one worth learning from."""
    assert shots.blocking_anomalies({"anomalies": ["truncated"]}) == ["truncated"]
    assert shots.blocking_anomalies({"anomalies": ["overPressure"]}) == ["overPressure"]
    # ...including when a record carries both kinds at once.
    mixed = {"anomalies": ["truncated", "switchLeftOn", "overPressure"]}
    assert shots.blocking_anomalies(mixed) == ["truncated", "overPressure"]


def test_a_legacy_switch_left_on_shot_is_diagnosed_rather_than_refused():
    """The shape already on disk: data/shots/ holds a real 2026-09-07 record
    flagged switchLeftOn, written before trimming existed. It must recover
    without anyone editing files."""
    from advisor import diagnose

    legacy = {
        "timestamp": "2026-09-07T10:31:54+03:00",
        "durationSeconds": 34.0,
        "yieldGrams": 36.0,
        "anomalies": ["switchLeftOn"],
        "notes": "sour and thin",
        "trace": {"t": [i for i in range(20)],
                  "weight": [0.0] * 4 + [36.0 * i / 20 for i in range(4, 20)],
                  "pressure": [9.0] * 20},
    }
    out = diagnose.diagnose(legacy, target_yield_grams=36.0)
    assert "flagged" not in out["headline"].lower(), out["headline"]
    assert out["change"] is not None, out

    # ...while a genuinely damaged one is still refused.
    damaged = {**legacy, "anomalies": ["truncated"]}
    assert "flagged" in diagnose.diagnose(damaged, target_yield_grams=36.0)["headline"].lower()


def test_every_gate_asks_the_same_question():
    """diagnose, Stage 0 and calibrate must agree on what is trustworthy, or a
    shot gets diagnosed but silently skipped for calibration."""
    import ast

    for module, fn_name in (("diagnose", "diagnose"), ("engine", "_usable_shot"),
                            ("calibrate", "_observations")):
        src = (ROOT / "src" / "advisor" / f"{module}.py").read_text()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef) and n.name == fn_name)
        body = ast.unparse(fn)
        assert "blocking_anomalies" in body, f"{module}.{fn_name} reads anomalies directly"


def test_a_shot_records_how_it_ended():
    """`endedOn` carries what the flag used to: flowIdle can only fire while the
    brew flag reads true, so it says the switch was left on without making the
    shot untrustworthy."""
    summary = shots.shot_summary({
        "timestamp": "2026-09-07T10:00:00", "endedOn": "flowIdle", "trimmedSamples": 50,
    })
    assert summary["endedOn"] == "flowIdle"
    assert summary["trimmedSamples"] == 50
    assert summary["anomalies"] == []

    from advisor import web
    assert "ENDED" in web._PAGE and "endedLine" in web._PAGE
    # The stale string: the cap is MAX_SHOT_S (120s) and configurable now.
    assert "5-minute limit" not in web._PAGE


# ── profile families: overwrite a setting, version a shot ───────────────────────


def _body(temp=93, weight=49.5, dose=18, phases=None):
    """A firmware-shaped profile body, the shape GET /api/profile/<id> returns."""
    return {
        "name": "X", "waterTemperature": temp,
        "globalStopConditions": {"weight": weight},
        "recipe": {"coffeeIn": dose, "coffeeOut": weight, "ratio": round(weight / dose, 2)},
        "phases": phases if phases is not None else [
            {"name": "Preinfusion", "type": "FLOW",
             "target": {"start": 4, "end": 4, "curve": "LINEAR", "time": 6000},
             "stopConditions": {"time": 6000}},
            {"name": "Body", "type": "PRESSURE",
             "target": {"start": 9, "end": 6, "curve": "EASE_IN", "time": 30000},
             "stopConditions": {"time": 30000}},
        ],
    }


def test_a_version_suffix_round_trips():
    assert machine.split_version("X") == ("X", 1)
    assert machine.split_version("X v2") == ("X", 2)
    assert machine.split_version("X v10") == ("X", 10)
    assert machine.versioned_name("X", 1) == "X"
    assert machine.versioned_name("X", 3) == "X v3"
    for n in (1, 2, 7, 12):
        base = "yirgecshef · Olle"
        assert machine.split_version(machine.versioned_name(base, n)) == (base, n)

    # Names that merely end in something v-shaped are not versions.
    assert machine.split_version("Adaptive Dark Roast v2 (community)")[1] == 1
    assert machine.split_version("Foo v1") == ("Foo v1", 1)


def test_a_long_name_still_leaves_room_for_its_version():
    """The suffix is what tells two profiles apart, so it can't be the part that
    gets truncated away."""
    long = "A Very Long Coffee Name Indeed From Somewhere"
    for n in (2, 10):
        name = machine.versioned_name(long, n)
        assert len(name) <= machine.MAX_PROFILE_NAME_CHARS, name
        assert name.endswith(f" v{n}"), name
    assert machine.profile_name_for("Ky Kebero", "Tsuk", 3) == "Ky Kebero · Tsuk v3"


def test_only_the_phases_decide_whether_it_is_the_same_shot():
    """The line between "overwrite this" and "this is a new profile" is exactly
    the line build_push_body already draws: it bakes temperature, yield and dose,
    and never touches phase data."""
    base = _body()
    assert machine.structural_key(base) == machine.structural_key(_body(temp=92))
    assert machine.structural_key(base) == machine.structural_key(_body(weight=36, dose=20))

    other = _body(phases=[{"name": "Preinfusion", "type": "FLOW",
                           "target": {"start": 4, "end": 4, "curve": "LINEAR", "time": 12000},
                           "stopConditions": {"time": 12000}}])
    assert machine.structural_key(base) != machine.structural_key(other)


def test_the_diff_names_what_actually_changed():
    d = machine.diff_bodies(_body(temp=93), _body(temp=92))
    assert d["params"] == ["temp 93→92°C"], d
    assert d["structural"] == [], d
    assert machine.describe_diff(d) == "temp 93→92°C"

    d2 = machine.diff_bodies(_body(weight=49.5, dose=18), _body(weight=36, dose=18))
    assert "yield 49.5→36g" in d2["params"], d2

    # A phase change that none of the summary measures happens to catch must
    # still be reported — silence would read as "this just replaces it".
    tweaked = _body()
    tweaked["phases"][1]["target"]["curve"] = "LINEAR"
    d3 = machine.diff_bodies(_body(), tweaked)
    assert d3["structural"], d3


def test_the_real_duplicate_is_recognised_as_one_profile():
    """The pair actually found on the machine: ids 11 and 12, both named
    'yirgecshef · Olle', identical phases, temp 93 vs 92. This is the case that
    should overwrite rather than accumulate."""
    a, b = _body(temp=93), _body(temp=92)
    assert machine.structural_key(a) == machine.structural_key(b)
    assert machine.describe_diff(machine.diff_bodies(a, b)) == "temp 93→92°C"


def test_delete_sends_nothing_without_an_explicit_confirm():
    """Dry-run by default, like every other write path here (CLAUDE.md)."""
    result = machine.delete_profile("127.0.0.1:9", 3)   # discard port: any send would fail
    assert result["status"] == "dry-run"
    assert "Nothing sent" in result["message"]


def test_the_page_explains_which_profile_is_which():
    """A flat list of names with no history is what made two identical-looking
    profiles unreadable a month later, so the panel has to state the difference."""
    from advisor import web

    for marker in ('id="machinePanel"', "loadMachineProfiles", "renderMachineProfiles",
                   "/api/machine-profiles"):
        assert marker in web._PAGE, marker
    # It refreshes after a push, which is exactly when the list changed.
    assert web._PAGE.count("loadMachineProfiles()") >= 3, "panel must reload after a push"


def test_the_push_preview_says_replace_or_new_version():
    """The confirm modal is the one place the decision is visible before it
    happens, so the wording has to come from the same plan the push uses."""
    plan = {"action": "replace", "name": "Bean", "replaceIds": [7], "version": 1,
            "diff": {"params": ["temp 94→93°C"], "structural": []},
            "family": [{"name": "Bean"}]}
    prepared = {"host": "m", "boundsOk": True, "summary": "temp 94→93°C", "plan": plan}
    assert machine.describe_push(prepared).startswith("Replaces 'Bean' on m — temp 94→93°C")
    prepared["plan"] = {**plan, "action": "newVersion", "name": "Bean v2", "replaceIds": []}
    said = machine.describe_push(prepared)
    assert "Creates 'Bean v2'" in said and "Both stay on the machine" in said
    assert "Nothing will be sent" in machine.describe_push({**prepared, "boundsOk": False})


# ── the profile comparison screen ───────────────────────────────────────────────
#
# The screen draws what a profile *commands*. It cannot predict the shot — the
# puck decides that — so these tests pin the two things that must stay true: the
# curve matches the phases it was built from, and the picture agrees with the
# numbers the scorer works off.


def _blooming_raw():
    return json.loads(BLOOMING_RAW.read_text())


def test_a_commanded_curve_follows_its_phases():
    from advisor import preview

    curve = preview.commanded_curve(_blooming_raw())
    t = curve["t"]
    assert len(t) >= 4
    assert all(b >= a for a, b in zip(t, t[1:])), "time must not run backwards"
    # Every sample carries exactly one of pressure/flow — the phase's own kind.
    for p, f in zip(curve["pressure"], curve["flow"]):
        assert (p is None) != (f is None), (p, f)
    # Blooming espresso is all-flow, opening instantly at 4 ml/s.
    assert all(p is None for p in curve["pressure"])
    assert max(v for v in curve["flow"] if v is not None) == 4.0


def test_a_ramp_is_drawn_as_a_ramp_and_a_step_as_a_step():
    from advisor import preview

    ramp = {"phases": [{"type": "PRESSURE",
                        "target": {"start": 2, "end": 9, "curve": "LINEAR", "time": 4000},
                        "stopConditions": {"time": 10000}}]}
    curve = preview.commanded_curve(ramp)
    vals = [v for v in curve["pressure"] if v is not None]
    assert vals[0] == 2.0 and max(vals) == 9.0
    # It reaches the target at the end of target.time, then holds to the phase end.
    at_ramp_end = curve["t"][vals.index(9.0)]
    assert abs(at_ramp_end - 4.0) < 0.01, at_ramp_end
    assert curve["t"][-1] == 10.0

    step = {"phases": [{"type": "FLOW",
                        "target": {"start": 0, "end": 4, "curve": "INSTANT", "time": 0},
                        "stopConditions": {"time": 6000}}]}
    flat = preview.commanded_curve(step)
    assert {v for v in flat["flow"] if v is not None} == {4.0}, "an instant step must not ramp"


def test_the_curve_marks_where_a_phase_can_end_early():
    """Phase durations are ceilings — Blooming espresso's opening phase is 20s but
    also exits at 7 bar or 65ml. Drawing it as a flat 20s without saying so is the
    folklore this project keeps out of the rest of the tool."""
    from advisor import preview

    curve = preview.commanded_curve(_blooming_raw())
    kinds = {e["kind"] for e in curve["exits"]}
    assert "waterPumpedInPhase" in kinds, kinds
    assert "weight" in kinds, "the bloom exits at 5g in the cup"
    assert curve["openEnded"] is True, "the last phase has no time limit"
    assert all(e["text"] for e in curve["exits"])


def test_the_drawn_curve_agrees_with_the_measured_shape():
    """The picture and the score come from the same phases; if they disagree the
    screen is arguing with itself."""
    from advisor import machine, preview, shape

    root = ROOT / "data" / "profiles"
    checked = 0
    for norm_path in sorted((root / "community").glob("*.json"))[:12]:
        profile = json.loads(norm_path.read_text())
        raw = machine.load_raw_profile(ROOT / "data", "community", profile.get("name", ""))
        if not raw:
            continue
        curve = preview.commanded_curve(raw, profile)
        measured = shape.describe(profile)
        drawn_peak = max([v for v in curve["pressure"] if v is not None] or [0.0])
        if measured["peakPressureBar"] and drawn_peak:
            assert abs(drawn_peak - measured["peakPressureBar"]) <= 0.51, (
                f"{profile['name']}: drew {drawn_peak} bar, shape measured "
                f"{measured['peakPressureBar']}")
            checked += 1
    assert checked >= 3, f"only {checked} profiles compared"


def test_a_profile_with_no_raw_copy_still_gets_a_curve():
    """The _raw library is the better source but not a requirement."""
    from advisor import preview

    normalized = {"phases": [
        {"type": "flow", "target": 4.0, "durationSeconds": 6, "transition": "instant"},
        {"type": "pressure", "target": 9.0, "durationSeconds": 20, "transition": "linear"},
    ]}
    curve = preview.commanded_curve(None, normalized)
    assert curve["t"][-1] == 26.0
    assert max(v for v in curve["pressure"] if v is not None) == 9.0
    assert max(v for v in curve["flow"] if v is not None) == 4.0


def test_comparing_the_library_keeps_the_excluded_and_folds_the_clones():
    from advisor import engine, preview

    data = ROOT / "data"
    profiles = engine.load_profiles(data)
    # A fresh checkout has no stock library, so supply the second copy here.
    if not any(p["source"] == "stock" and p["name"] == "Blooming espresso" for p in profiles):
        twin = next(p for p in profiles if p["name"] == "Blooming espresso")
        profiles.append({**twin, "source": "stock"})
    out = preview.compare({"id": "x", "name": "T", "roastLevel": "medium"}, profiles, data)
    cards = out["cards"]
    names = [c["name"] for c in cards]

    # One card per profile, even where it is in both libraries.
    assert names.count("Blooming espresso") == 1, names.count("Blooming espresso")
    both = next(c for c in cards if c["name"] == "Blooming espresso")
    assert sorted(both["sources"]) == ["community", "stock"], both["sources"]

    # Excluded profiles survive, with the reason, sorted to the bottom.
    excluded = [c for c in cards if c["excluded"]]
    assert excluded and all(c["exclusionReason"] for c in excluded)
    assert names.index(excluded[0]["name"]) > len(cards) - len(excluded) - 1

    # Internal handles don't reach the browser.
    assert "structuralKey" not in cards[0] and "shape" not in cards[0]
    assert cards[0]["measures"]["peakPressureBar"] is not None


def test_a_pushed_profile_is_recognised_as_the_shot_it_really_is():
    """A pushed profile is renamed to the bean, so a shot records
    "yirgecshef · Olle", not "Londinium". Matching on the name would attach the
    history to nothing; matching on the phases attaches it to both."""
    from advisor import engine, machine, preview

    data = ROOT / "data"
    profiles = {p["name"]: p for p in engine.load_profiles(data)}
    pushed, source = profiles.get("yirgecshef · Olle"), profiles.get("Londinium")
    if not pushed or not source:
        return  # the fixture bean isn't in this checkout
    assert machine.structural_key(pushed) == machine.structural_key(source)

    cards = preview.compare({"id": "yirgecshef-olle", "name": "y", "roastLevel": "medium"},
                            list(profiles.values()), data)["cards"]
    by_name = {c["name"]: c for c in cards}
    # Both are listed — the pushed name is meaningful — and cross-referenced.
    assert by_name["yirgecshef · Olle"]["sameShotAs"] == "Londinium"
    assert "yirgecshef · Olle" in by_name["Londinium"].get("alsoKnownAs", [])
    # ...and the real shots reach both, counted once each.
    a, b = by_name["yirgecshef · Olle"]["history"], by_name["Londinium"]["history"]
    assert a and b and a["shots"] == b["shots"], (a, b)


def test_the_comparison_screen_is_wired_up():
    from advisor import web

    for marker in ('id="v-sim"', 'id="simSel"', "loadSimulation", "simCard",
                   "/api/simulate", 'id="toSim"'):
        assert marker in web._PAGE, marker
    # It says what the curves are, so nobody reads them as a prediction.
    assert "commands" in web._PAGE and "ceilings" in web._PAGE
    # One chart renderer, used at two sizes.
    assert web._PAGE.count("function shotChart") == 1
    assert "meta.compact" in web._PAGE


# ── what it will taste like instead ─────────────────────────────────────────────
#
# The one place the app turns shape into a claim about flavour. Every claim is
# comparative: hold the bean, grind and dose still, and say which way the cup
# moves. Absolute predictions stay out — docs/domain-knowledge.md is blunt that a
# curve cannot taste anything, because a sour slow shot and a bitter slow shot
# have identical traces.


def _shape(**over):
    base = {
        "name": "P", "source": "community", "bloomSeconds": 10.0,
        "gentleStartSeconds": 20.0, "peakPressureBar": 9.0, "declineBar": 0.0,
        "neverPressurized": False, "responsiveExits": 1, "authoredYieldGrams": 40.0,
        "easesOff": False, "finalFlowMlS": None, "totalSeconds": 40.0,
    }
    base.update(over)
    return base


def test_a_declining_pressure_profile_reads_sweeter_and_heavier():
    """Gagné/JonDent: a falling pressure mimics a lever and avoids the thin,
    over-flowing finish a flat 9-bar shot gives."""
    from advisor import taste

    diffs = taste.differences(_shape(declineBar=6.0), _shape(declineBar=0.0))
    assert diffs and "sweeter and heavier" in diffs[0]["text"], diffs
    assert "6 bar" in diffs[0]["because"]

    # ...and the reverse reads the other way, not the same way.
    back = taste.differences(_shape(declineBar=0.0), _shape(declineBar=6.0))
    assert "brighter" in back[0]["text"], back


def test_every_claim_reverses_when_the_comparison_does():
    """A taste claim that doesn't flip when you swap the two profiles isn't a
    comparison, it's an opinion about one of them."""
    from advisor import taste

    pairs = [
        (_shape(declineBar=6.0), _shape(declineBar=0.0)),
        (_shape(peakPressureBar=6.0), _shape(peakPressureBar=9.0)),
        (_shape(gentleStartSeconds=50.0), _shape(gentleStartSeconds=5.0)),
        (_shape(authoredYieldGrams=60.0), _shape(authoredYieldGrams=36.0)),
    ]
    for a, b in pairs:
        forward = taste.differences(a, b)
        reverse = taste.differences(b, a)
        assert forward and reverse, (forward, reverse)
        axes_f = {d["axis"] for d in forward}
        axes_r = {d["axis"] for d in reverse}
        assert axes_f == axes_r, (axes_f, axes_r)
        for axis in axes_f:
            tf = next(d["text"] for d in forward if d["axis"] == axis)
            tr = next(d["text"] for d in reverse if d["axis"] == axis)
            assert tf != tr, f"{axis} says the same thing both ways: {tf}"


def test_two_similar_profiles_are_not_given_a_difference_to_talk_about():
    """Below the thresholds there is nothing honest to say, and saying something
    anyway is how a comparison screen turns into horoscopes."""
    from advisor import taste

    same = taste.differences(_shape(), _shape())
    assert same == []
    nearly = taste.differences(_shape(peakPressureBar=9.4, declineBar=0.4), _shape())
    assert nearly == [], nearly
    text = taste.summary(_shape(), _shape(), "Blooming espresso")
    assert "much the same cup" in text.lower(), text
    assert "grind will matter more" in text


def test_a_filter_style_profile_leads_with_being_a_different_drink():
    """Losing 45s of soak is a big number, but "never pressurises" is not a
    difference of degree — it's a different drink, and it should lead."""
    from advisor import taste

    diffs = taste.differences(
        _shape(neverPressurized=True, peakPressureBar=1.0, gentleStartSeconds=0.0),
        _shape(gentleStartSeconds=45.0))
    assert "tea-like" in diffs[0]["text"], [d["text"] for d in diffs]


def test_forgiveness_is_not_dressed_up_as_a_flavour_claim():
    from advisor import taste

    more = taste.forgiveness(_shape(responsiveExits=3), _shape(responsiveExits=0))
    assert more and "forgiving" in more and "taste" not in more
    fewer = taste.forgiveness(_shape(responsiveExits=0), _shape(responsiveExits=3))
    assert fewer and "less forgiving" in fewer
    assert taste.forgiveness(_shape(responsiveExits=1), _shape(responsiveExits=1)) is None


def test_the_comparison_describes_every_profile_against_one_of_them():
    """The question is "what would this taste like instead?", which needs an
    instead-of. Every card is anchored on the same reference."""
    from advisor import engine, preview

    data = ROOT / "data"
    profiles = engine.load_profiles(data)
    out = preview.compare({"id": "x", "name": "T", "roastLevel": "light"}, profiles, data)
    ref = out["reference"]
    assert ref, "a comparison with nothing to compare against is not a comparison"

    graded = [c for c in out["cards"] if not c["excluded"]]
    assert graded[0]["name"] == ref, "the best fit is the default yardstick"
    assert graded[0]["taste"]["isReference"] is True
    for card in graded[1:]:
        assert card["taste"]["summary"], card["name"]
        assert ref in card["taste"]["summary"], card["taste"]["summary"]

    # Choosing a different yardstick re-describes everything against it.
    other = graded[1]["name"]
    out2 = preview.compare({"id": "x", "name": "T", "roastLevel": "light"}, profiles, data,
                           reference=other)
    assert out2["reference"] == other
    by_name = {c["name"]: c for c in out2["cards"] if not c["excluded"]}
    assert by_name[other]["taste"]["isReference"] is True
    assert other in by_name[ref]["taste"]["summary"]


def test_the_screen_says_these_are_directions_not_promises():
    from advisor import web

    assert "difference from the one above" in web._PAGE
    assert "grind moves the cup further" in web._PAGE
    assert 'id="simRef"' in web._PAGE, "you must be able to change what you compare against"

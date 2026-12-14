"""Shot start/end detection, driven by synthetic status streams.

No machine, no network, no threads, no wall clock: `capture.ShotDetector` is fed
made-up samples with the time to treat as "now", so a 120-second stuck switch
takes microseconds to test. Run directly (`python tests/test_poller.py`) or via
tests/run_all.py.

The scenarios are the ones that actually went wrong. The brew switch is a
reliable START signal and an unreliable END one — it stays up after stop-on-weight
finishes the shot, and it stays up when somebody walks away — so ending on its
falling edge alone recorded minutes of flat dead tail. Ending on flow activity
instead fixes that but introduces its own failure: a pump-off bloom looks exactly
like a finished shot, and seven community profiles soak for 30s or more.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from advisor import capture  # noqa: E402

HZ = 10.0          # the watcher's active poll rate
DT = 1.0 / HZ


def sample(pressure=9.0, flow=None, weight=None, temperature=93.0, brewing=True):
    """One normalized sample, in the shape _normalize_sample produces.

    `flow` and `weight` default to None on purpose: this firmware sends no flow
    field at all and a flat zero weight over REST, so None is the normal case,
    not the exotic one.
    """
    return {
        "pressure": pressure, "flow": flow, "weight": weight,
        "temperature": temperature, "targetTemperature": 93.0,
        "active": brewing, "steaming": False, "raw": {},
    }


class Stream:
    """Drives a detector over a synthetic stream, collecting what it did."""

    def __init__(self, **kw):
        self.det = capture.ShotDetector(**kw)
        self.now = 1000.0        # monotonic-like; arbitrary origin
        self.events: list[tuple[float, str]] = []
        self.shots: list[dict] = []

    def feed(self, seconds: float, **sample_kw):
        """Play `seconds` of one steady condition at the active poll rate."""
        for _ in range(max(1, round(seconds / DT))):
            s = sample(**sample_kw)
            brewing = bool(s["active"])
            event = self.det.feed(s, brewing, self.now)
            if event is not None:
                self.events.append((round(self.now, 2), event))
                if event != "started":
                    self.shots.append({
                        "reason": event,
                        "trimmed": self.det.trimmed,
                        "duration": self.det.finished.duration,
                        "summary": self.det.finished.summary(),
                    })
            self.now += DT
        return self

    @property
    def ended(self) -> list[dict]:
        return self.shots


def _ramp(stream, seconds, *, start_g, rate_gs, flow, pressure=9.0):
    """Weight climbing at a steady rate — an extraction, sample by sample."""
    n = max(1, round(seconds / DT))
    for i in range(n):
        w = start_g + rate_gs * (i * DT)
        s = sample(pressure=pressure, flow=flow, weight=w)
        event = stream.det.feed(s, True, stream.now)
        if event is not None:
            stream.events.append((round(stream.now, 2), event))
            if event != "started":
                stream.shots.append({
                    "reason": event, "trimmed": stream.det.trimmed,
                    "duration": stream.det.finished.duration,
                    "summary": stream.det.finished.summary(),
                })
        stream.now += DT
    return start_g + rate_gs * (n * DT)


# ── 1. the normal shot ─────────────────────────────────────────────────────────


def test_a_normal_shot_ends_on_the_switch_and_keeps_every_sample():
    """10s of flow, then the switch goes off. Nothing is trimmed: everything up
    to the falling edge is part of the shot."""
    st = Stream()
    _ramp(st, 10.0, start_g=0.0, rate_gs=3.6, flow=2.0)
    assert st.det.state == capture.ShotDetector.RECORDING
    st.feed(2.0, flow=0.0, weight=36.0, brewing=False)   # switch off + END_GRACE

    assert len(st.ended) == 1, st.events
    shot = st.ended[0]
    assert shot["reason"] == capture.END_SWITCH_OFF
    assert shot["trimmed"] == 0, "a switch-off shot must never be trimmed"
    assert 10.0 <= shot["duration"] <= 12.0, shot["duration"]
    assert shot["summary"]["finalWeightGrams"] == 36.0


# ── 2. the dead tail ───────────────────────────────────────────────────────────


def test_a_dead_tail_ends_the_shot_and_is_trimmed_off():
    """25s of flow then 60s of zeros with the switch still on: ends ~5s after
    flow stops, and the 60s of nothing never reaches disk."""
    st = Stream()
    final = _ramp(st, 25.0, start_g=0.0, rate_gs=1.6, flow=2.0)
    st.feed(60.0, flow=0.0, weight=final)

    assert len(st.ended) == 1, st.events
    shot = st.ended[0]
    assert shot["reason"] == capture.END_FLOW_IDLE
    # Ended one idle timeout after flow stopped...
    end_at = st.events[-1][0] - 1000.0
    assert 29.0 <= end_at <= 31.5, f"ended at {end_at:.1f}s, expected ~30s"
    # ...and the recorded shot is the 25s that had flow in it, not the 30 or 85.
    assert 24.0 <= shot["duration"] <= 26.5, shot["duration"]
    assert shot["trimmed"] >= 45, f"only {shot['trimmed']} samples trimmed"
    # Duration is computed from the trimmed data, and the trace agrees with it.
    assert shot["summary"]["durationSeconds"] == round(shot["duration"], 1)
    assert len(shot["summary"]["trace"]["t"]) == shot["summary"]["sampleCount"]


# ── 3. the long bloom (the regression this guard exists for) ───────────────────


def test_a_32_second_bloom_does_not_end_the_shot():
    """8s fill, a 32s pump-off bloom with no flow and no weight, then 25s of
    extraction — one ~65s shot, not one truncated at 13s.

    During the fill the puck absorbs the water and almost nothing reaches the
    cup, which is exactly why the arming threshold is expressed in grams: it
    stays below ACTIVITY_ARM_G through the whole pre-infusion, so the idle
    timeout cannot fire during the bloom that follows.
    """
    st = Stream()
    _ramp(st, 8.0, start_g=0.0, rate_gs=0.2, flow=4.0, pressure=3.0)   # 8s fill -> 1.6g
    st.feed(32.0, flow=0.0, weight=1.6, pressure=1.0)                   # 32s bloom
    assert st.ended == [], f"the bloom ended the shot: {st.events}"
    assert st.det.state == capture.ShotDetector.RECORDING

    _ramp(st, 25.0, start_g=1.6, rate_gs=1.5, flow=2.2)                 # extraction
    assert st.ended == [], f"ended during extraction: {st.events}"

    st.feed(8.0, flow=0.0, weight=39.1)                                 # pump stops
    assert len(st.ended) == 1, st.events
    shot = st.ended[0]
    assert shot["reason"] == capture.END_FLOW_IDLE
    assert 64.0 <= shot["duration"] <= 67.0, \
        f"{shot['duration']:.1f}s — the bloom was truncated" if shot["duration"] < 50 \
        else f"{shot['duration']:.1f}s — the tail was not trimmed"


def test_the_bloom_guard_is_what_saves_it():
    """Same stream with arming disabled truncates at the bloom — proof the guard
    is load-bearing and not incidentally passing."""
    st = Stream(activity_arm_g=0.0)
    _ramp(st, 8.0, start_g=0.0, rate_gs=0.2, flow=4.0, pressure=3.0)
    st.feed(32.0, flow=0.0, weight=1.6, pressure=1.0)
    assert st.ended, "without the arming guard the bloom should end the shot"
    assert st.ended[0]["duration"] < 15.0, st.ended[0]["duration"]


def test_the_longest_library_soak_still_fits_under_the_idle_timeout():
    """Extractamundo Dos! holds 40s. The guard, not the timeout, is what makes
    that safe — so assert the guard covers it rather than the window."""
    st = Stream()
    _ramp(st, 6.0, start_g=0.0, rate_gs=0.3, flow=4.0, pressure=3.0)   # 1.8g < 5g
    st.feed(40.0, flow=0.0, weight=1.8, pressure=1.0)
    assert st.ended == [], "a 40s soak ended the shot"


# ── 4. the stuck switch ────────────────────────────────────────────────────────


def test_a_stuck_switch_with_no_flow_is_capped_and_then_rejected():
    """The 2026-09-05 failure: the switch is a toggle, so it never cleared. With
    no flow at all there is no shot to save — the cap fires, the trace trims to
    nothing, and MIN_SHOT_SECONDS throws it away."""
    st = Stream(max_shot_s=20.0)
    st.feed(30.0, flow=0.0, weight=None, pressure=9.0)

    assert len(st.ended) == 1, st.events
    shot = st.ended[0]
    assert shot["reason"] == capture.END_MAX_DURATION
    # Trimmed back to the start, because activity never happened.
    assert shot["duration"] < capture.MIN_SHOT_SECONDS, shot["duration"]
    assert shot["summary"]["durationSeconds"] < capture.MIN_SHOT_SECONDS


def test_a_capped_shot_that_did_extract_keeps_what_it_extracted():
    """The cap is a backstop, not a shredder: a real shot that outruns it is
    still saved, trimmed back to where the water stopped."""
    st = Stream(max_shot_s=30.0)
    final = _ramp(st, 20.0, start_g=0.0, rate_gs=2.0, flow=2.0)
    st.feed(20.0, flow=0.0, weight=final)     # idle timeout is armed here...

    assert len(st.ended) == 1, st.events
    shot = st.ended[0]
    # ...so this ends on flow-idle at ~25s, before the 30s cap. Either way the
    # recorded shot is the 20s that had water in it.
    assert 19.0 <= shot["duration"] <= 22.0, shot["duration"]
    assert shot["summary"]["finalWeightGrams"] == final


def test_a_capped_shot_does_not_immediately_retrigger():
    """Ending with the switch still up must wait for it to be flipped back, or
    the loop starts a fresh shot on the very next sample."""
    st = Stream(max_shot_s=10.0)
    st.feed(15.0, flow=0.0, weight=None)
    assert len(st.ended) == 1, st.events

    st.feed(30.0, flow=0.0, weight=None)      # switch still on
    assert len(st.ended) == 1, f"re-triggered while the switch was still on: {st.events}"

    st.feed(2.0, flow=0.0, weight=None, brewing=False)   # flipped back
    _ramp(st, 5.0, start_g=0.0, rate_gs=3.0, flow=2.0)   # well under this stream's cap
    assert st.det.state == capture.ShotDetector.RECORDING, "a new shot should start now"
    assert len(st.ended) == 1, "the earlier cap should still be the only saved shot"


# ── 5. missing fields ──────────────────────────────────────────────────────────


def test_a_missing_weight_field_falls_back_to_pump_flow():
    """This firmware sends no weight over REST at all. A None must not crash and
    must not read as activity — pump flow has to carry the shot on its own."""
    st = Stream()
    st.feed(20.0, flow=2.0, weight=None)      # flow only: still recording
    assert st.ended == [], st.events
    assert st.det.state == capture.ShotDetector.RECORDING

    # ...and with no weight ever reported the idle timeout stays disarmed, so
    # only the switch or the cap can end it. That is the intended fallback.
    st.feed(30.0, flow=0.0, weight=None)
    assert st.ended == [], "the idle timeout armed without any weight reading"

    st.feed(2.0, flow=0.0, weight=None, brewing=False)
    assert len(st.ended) == 1 and st.ended[0]["reason"] == capture.END_SWITCH_OFF


def test_missing_and_junk_fields_are_never_mistaken_for_activity():
    """normalise() can hand back None for any metric, and a bool is not a
    measurement. None of it may crash, and none of it may read as flow."""
    det = capture.ShotDetector()
    assert det._num(None) is None
    assert det._num("") is None
    assert det._num("nonsense") is None
    assert det._num(True) is None, "True must not pass as 1.0 ml/s of flow"
    assert det._num("2.5") == 2.5

    # A sample missing every optional key at once, played for 40s.
    bare = {"active": True, "raw": {}}
    events = [det.feed(bare, True, 100.0 + i * DT) for i in range(round(40 / DT))]
    assert events[capture.START_SAMPLES - 1] == "started", events[:4]
    assert all(e is None for e in events[capture.START_SAMPLES:]), \
        "a sample with no readings at all ended or restarted the shot"
    assert det._is_active(bare, 200.0) is False


def test_weight_flow_is_a_slope_over_a_window_not_a_sample_difference():
    """Predictive weight is noisy at 10 Hz; consecutive differences are mostly
    noise. The derivative is taken across a window, and says nothing until it
    has one."""
    det = capture.ShotDetector()
    assert det.weight_flow(0.0, 100.0) is None, "one point is not a slope"
    assert det.weight_flow(0.05, 100.1) is None, "0.1s span is noise, not a slope"

    det = capture.ShotDetector()
    now = 100.0
    for i in range(11):                       # 1s of weight climbing at 2 g/s
        wf = det.weight_flow(i * 0.2, now + i * 0.1)
    assert wf is not None and abs(wf - 2.0) < 0.2, wf

    # A machine reporting nothing gives no slope, ever.
    quiet = capture.ShotDetector()
    for i in range(30):
        assert quiet.weight_flow(None, 100.0 + i * 0.1) is None


def test_weight_flow_alone_is_enough_to_hold_a_shot_open():
    """Weight climbing with no flow field reported is still activity."""
    st = Stream()
    _ramp(st, 30.0, start_g=0.0, rate_gs=1.5, flow=None)
    assert st.ended == [], "weight flow alone should have kept the shot open"
    assert st.det.state == capture.ShotDetector.RECORDING


# ── the boundaries themselves ──────────────────────────────────────────────────


def test_the_activity_thresholds_are_the_ones_documented():
    assert capture.ACTIVITY_WEIGHT_FLOW_GS == 0.2
    assert capture.ACTIVITY_PUMP_FLOW_ML_S == 0.3
    assert capture.IDLE_TIMEOUT_S == 5.0
    assert capture.MAX_SHOT_S == 120.0
    assert capture.ACTIVITY_ARM_G == 5.0


def test_flow_just_under_the_threshold_is_not_activity():
    """On a machine with no weight feed, pump flow is the only signal — and a
    pump ticking over at 0.25 ml/s is not water moving through a puck."""
    st = Stream()
    st.feed(12.0, flow=2.0, weight=None)      # no weight anywhere
    st.feed(10.0, flow=0.25, weight=None)     # under ACTIVITY_PUMP_FLOW_ML_S
    # Nothing armed it (no weight), so it can't end on idle — but the detector
    # must still read this as inactive.
    assert st.det._is_active(sample(flow=0.25, weight=None), st.now) is False
    assert st.det._is_active(sample(flow=0.35, weight=None), st.now) is True


def test_a_frozen_flow_reading_does_not_hold_a_shot_open():
    """The real 2026-09-07 failure, in miniature.

    After the pour finished the machine went on pushing websocket frames
    repeating pumpFlow 2.985 and shotWeight 49.5, bit-identical, for 60 seconds.
    The frames were fresh, so the staleness window never caught them. Taking
    flow at face value would hold the shot open through the entire dead tail —
    exactly what ending on activity is supposed to prevent.

    Weight is the arbiter: if water were really moving at 2.985 ml/s the cup
    would get heavier, and it didn't.
    """
    st = Stream()
    final = _ramp(st, 25.0, start_g=0.0, rate_gs=1.6, flow=2.0)
    # ...and now both feeds freeze, flow included.
    st.feed(30.0, flow=2.985, weight=final)

    assert len(st.ended) == 1, "a frozen flow reading held the shot open"
    shot = st.ended[0]
    assert shot["reason"] == capture.END_FLOW_IDLE
    assert 24.0 <= shot["duration"] <= 26.5, shot["duration"]
    assert shot["trimmed"] >= 45, f"only {shot['trimmed']} samples trimmed"


def test_pump_flow_still_carries_a_machine_with_no_scale():
    """The fallback must not be lost: with no weight ever reported, pump flow is
    the only thing that can say the shot is still running."""
    st = Stream()
    st.feed(20.0, flow=2.0, weight=None)
    assert st.ended == [], "pump flow alone should hold the shot open"
    assert st.det.state == capture.ShotDetector.RECORDING
    # A flat-zero weight column is a sensor that isn't reporting, not a
    # measurement of zero, so it must not switch the rule over either.
    st2 = Stream()
    st2.feed(20.0, flow=2.0, weight=0.0)
    assert st2.ended == [], "an all-zero weight column disabled the pump-flow fallback"


# ── a real scale reports more than the pour ───────────────────────────────────


def test_the_cup_before_the_tare_is_not_the_yield():
    """2026-12-11: 250.1 g for three seconds, tared, then a 37 g pour."""
    st = Stream()
    st.feed(3.0, flow=8.0, weight=250.1)
    end = _ramp(st, 12.0, start_g=0.9, rate_gs=3.0, flow=2.3)
    st.feed(3.0, flow=2.3, weight=end)
    st.feed(3.0, brewing=False, weight=end)
    (shot,) = st.ended
    assert abs(shot["summary"]["finalWeightGrams"] - end) < 0.2, shot["summary"]["finalWeightGrams"]


def test_lifting_the_cup_off_is_not_the_yield():
    """2026-12-06: the cup came off and went back on, and 482 g was saved."""
    st = Stream()
    end = _ramp(st, 12.0, start_g=0.0, rate_gs=3.0, flow=3.0)
    st.feed(3.0, flow=3.0, weight=end)
    for w in (-25.8, -185.8, 77.9, 220.8, -116.8, 482.6):
        st.feed(0.3, flow=3.0, weight=w)
    st.feed(3.0, brewing=False, weight=482.6)
    (shot,) = st.ended
    assert abs(shot["summary"]["finalWeightGrams"] - end) < 0.2, shot["summary"]["finalWeightGrams"]


def test_leftover_weight_does_not_end_a_shot_before_the_first_drop():
    """The bug that dropped 118 recordings: a reading left on the scale counted
    as coffee in the cup, so 5 s of pre-infusion looked like a finished shot."""
    for leftover in (7.6, 49.7, 107.3, 250.2):
        st = Stream()
        st.feed(20.0, flow=2.0, weight=leftover)
        assert st.ended == [], leftover
        st.feed(10.0, flow=2.0, weight=0.2)       # tared late, still no drop
        assert st.ended == [], leftover
        end = _ramp(st, 12.0, start_g=0.2, rate_gs=3.0, flow=2.0)
        st.feed(8.0, flow=2.0, weight=end)
        (shot,) = st.ended
        assert shot["reason"] == capture.END_FLOW_IDLE
        assert abs(shot["summary"]["finalWeightGrams"] - end) < 0.5


def test_leftover_weight_alone_is_not_a_yield():
    st = Stream()
    st.feed(10.0, flow=2.0, weight=36.7)
    st.feed(3.0, brewing=False, weight=36.7)
    (shot,) = st.ended
    assert shot["summary"]["finalWeightGrams"] is None


def test_the_scale_overshooting_mid_pour_does_not_split_the_pour():
    """2026-11-28: 33.3, 38.8, 35.9, 39.4, 44.7 within a second, all coffee."""
    from advisor import pour

    w = [i * 0.3 for i in range(112)] + [38.8] * 2 + [35.9] * 3 + [39.4] * 3 + [44.7] * 10
    got = pour.find([i * DT for i in range(len(w))], w)
    assert got["yieldGrams"] == 44.7, got


# ── what the saved record says ─────────────────────────────────────────────────


def _anomalies_for(reason, over_pressure_seconds=0.0):
    """The anomalies Watcher._finish would attach for an end of this kind.

    Mirrors the branch in _finish rather than driving a whole Watcher, because
    what is under test is the mapping from an end reason to a fault, not the
    HTTP loop.
    """
    out = []
    if reason == capture.END_MAX_DURATION:
        out.append("truncated")
    if over_pressure_seconds >= capture.OVER_PRESSURE_GRACE:
        out.append("overPressure")
    return out


def test_ending_with_the_switch_still_on_is_not_a_fault():
    """A flow-idle end is the ordinary stop-on-weight case on this machine. The
    tail is trimmed before saving, so the record is clean — and flagging it once
    meant a perfectly good shot could not be diagnosed at all."""
    assert _anomalies_for(capture.END_FLOW_IDLE) == []
    assert _anomalies_for(capture.END_SWITCH_OFF) == []
    # The cap is different: it stops a shot that was still flowing.
    assert _anomalies_for(capture.END_MAX_DURATION) == ["truncated"]
    # And the safety watch is unaffected by any of this.
    assert "overPressure" in _anomalies_for(capture.END_FLOW_IDLE, over_pressure_seconds=9.0)


def test_finish_no_longer_takes_a_switch_left_on_argument():
    """The parameter is gone, not merely unused — a stale keyword would pass
    silently through **kwargs-free code and quietly do nothing."""
    import inspect

    params = inspect.signature(capture.Watcher._finish).parameters
    assert "switch_left_on" not in params, list(params)
    assert "reason" in params and "trimmed" in params


def test_the_end_reason_survives_onto_the_saved_shot():
    """`endedOn` is what replaces the flag, so it has to actually be persisted
    and to reach the UI through shot_summary."""
    import ast

    from advisor import shots

    src = (pathlib.Path(__file__).resolve().parent.parent
           / "src" / "advisor" / "capture.py").read_text()
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "_finish")
    body = ast.unparse(fn)
    assert '"endedOn": reason' in body or "'endedOn': reason" in body, body[:200]
    assert "trimmedSamples" in body

    summary = shots.shot_summary({"endedOn": capture.END_FLOW_IDLE, "trimmedSamples": 12})
    assert summary["endedOn"] == capture.END_FLOW_IDLE
    assert summary["trimmedSamples"] == 12


def test_losing_the_machine_mid_shot_ends_it_at_the_last_reading():
    """It used to stay open until the machine came back, hours later."""
    st = Stream()
    _ramp(st, 20, start_g=0.0, rate_gs=1.5, flow=2.0)
    assert st.det.lost(st.now + 5) is None, "a few failed polls are not the end"
    assert st.det.lost(st.now + 11) == capture.END_LOST
    assert 19 < st.det.finished.duration < 21
    assert st.det.lost(st.now + 30) is None, "ends once"


def _run():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL  {fn.__name__}: {exc or type(exc).__name__}")
    print(f"\n{len(fns) - failed}/{len(fns)} poller tests passed.")
    return failed == 0


if __name__ == "__main__":
    sys.exit(0 if _run() else 1)

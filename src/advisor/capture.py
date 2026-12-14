"""Background shot-capture watcher.

Polls the machine's live telemetry (`GET /api/system/status`) and records each
brew as a shot with its actual pressure/flow/temperature/weight trace. This is the
SD-card-free path: the machine can't persist history without an SD card, so we
assemble the trace ourselves from live samples. Read-only on the machine — GET
polling only, never a write.

The status JSON schema isn't officially published, so `_normalize_sample` maps
metrics via candidate key names and keeps the raw dict; the first successful poll
logs the real field names so they can be confirmed against a live machine.

Confirmed against firmware 15a737d, which returns a **single-element list** of
**string** values:

    [{"upTime":"176","profileId":"1","profileName":"IUIUIU Classic",
      "targetTemperature":"93.000000","temperature":"91.982773",
      "pressure":"0.408282","waterLevel":"100","weight":"0.000000",
      "brewSwitchState":false,"steamSwitchState":false}]

Two things follow. There is **no flow field** on this firmware, so shot traces
carry pressure/temperature/weight and a column of Nones for flow — the key
lookup is kept for builds that do report it. And the brew flag is
`brewSwitchState`, alongside a `steamSwitchState` that must never be recorded
as a shot. Re-run `recommend probe` after a firmware update to re-check all of
this.
"""

import json
import logging
import threading
import time
from datetime import datetime
from typing import Any

import httpx

from advisor import clock, pour, shots, wsproto

log = logging.getLogger(__name__)

# Brew-detection thresholds (used only when the status has no explicit brew flag).
PRESSURE_ON = 1.0     # bar
FLOW_ON = 0.5         # ml/s
START_SAMPLES = 2     # consecutive "brewing" samples before a shot is considered started
END_GRACE = 1.5       # seconds below threshold before a shot is considered ended
MIN_SHOT_SECONDS = 5.0  # shorter than this = flush/blip, discarded

# ── ending a shot ──────────────────────────────────────────────────────────────
#
# The brew switch is a reliable START signal and an unreliable END one. It is a
# toggle on this machine (`momentarySwitches: false`), so it holds
# brewSwitchState true until somebody flips it back: stop-on-weight ends the
# shot with the switch still up, and walking away leaves it up for minutes.
# Ending on the falling edge alone therefore records long flat dead tails, and
# on 2026-09-05 it meant the loop never finalized at all — it never saved, grew
# its trace forever, and blocked every later shot.
#
# So the end is derived from flow activity instead, with the switch kept as the
# start gate. A shot ends on whichever comes first:
#
#   (a) the brew flag goes false (still the common case, and never trimmed);
#   (b) IDLE_TIMEOUT_S with no flow — the dead tail, trimmed off;
#   (c) MAX_SHOT_S elapsed — the stuck-switch backstop, also trimmed.

# "Water is still moving." Weight flow is derived (this firmware sends none) and
# is the better signal when a scale is reporting; pump flow covers the rest.
ACTIVITY_WEIGHT_FLOW_GS = 0.2    # g/s
ACTIVITY_PUMP_FLOW_ML_S = 0.3    # ml/s
# Derivative window for weight flow. Predictive weight is noisy at 10 Hz, so the
# slope is taken across a window rather than between consecutive samples.
WEIGHT_FLOW_WINDOW_S = 1.0
WEIGHT_FLOW_MIN_SPAN_S = 0.3     # too short a span is noise, not a slope

IDLE_TIMEOUT_S = 5.0             # (b) no activity for this long ends the shot

# (c) the stuck-switch backstop, measured on the shot's age rather than its
# recorded duration. It is now a genuine backstop rather than the main exit:
# (b) closes an ordinary shot within seconds of the pump stopping, so this only
# fires when nothing else could.
#
# 120s clears every espresso in the library by a wide margin, but five profiles
# are authored longer than it — Stock - 9 Bar and Stock - 12 Bar at 300s, the
# F3.0 filter brewers at 185-255s. Their phase durations are ceilings that
# usually exit early, so most runs finish well inside the cap; a full-length one
# would be capped and flagged `truncated`. If you brew those, raise it:
#   recommend capture --max-shot 320
MAX_SHOT_S = 120.0

# The guard that makes (b) safe. A pump-off bloom has no flow and no weight gain
# by definition, and seven community profiles soak for 30s or more — Blooming
# espresso, which the engine picks for every light roast, holds 30s and
# Extractamundo Dos! holds 40s. A bare idle timeout cuts every one of them off
# mid-bloom. So (b) stays disabled until real liquid has reached the cup: below
# this much weight the shot is still in pre-infusion and only (a) or (c) can end
# it. A machine that reports no weight at all never arms (b), which is the
# intended behaviour rather than a gap — it falls through to (a) and (c).
ACTIVITY_ARM_G = 5.0

WEIGHT_PLATEAU_EPSILON = 0.3  # grams; below this counts as "not rising"

# Why each shot ended, for the log line and the saved anomalies.
END_SWITCH_OFF = "switchOff"
END_FLOW_IDLE = "flowIdle"
END_MAX_DURATION = "maxDuration"
END_LOST = "connectionLost"

# No reading for this long mid-shot and the shot is over as far as anyone can
# tell: the machine was switched off or left the network. Waiting for it to come
# back glued hours of nothing onto a 20-second shot. Long enough to ride out a
# few failed polls, which are 2-3.5 s apart.
LOST_AFTER_S = 10.0
# Read-only safety watch. 12 bar is the ceiling in CLAUDE.md; a real shot peaks
# under it, and a blocked/deadheaded pump sits above it.
OVER_PRESSURE_BAR = 12.0
OVER_PRESSURE_GRACE = 5.0     # sustained, not a transient spike
# Cap the trace so a wedged shot can't grow memory without bound.
MAX_TRACE_SAMPLES = 2400      # ~4 min at 10 Hz, then decimate
SAVE_RETRY_S = 30.0           # between attempts to write a shot that wouldn't save

# Sampling. Diagnosis differentiates the weight curve to recover flow (the
# firmware sends none), and differentiating amplifies noise, so sample rate is
# the limiting factor on how well a shot can be read. The events that matter —
# the pressure ramp, a channeling spike — last a second or less.
#
# The old 0.25s default measured 3 Hz, not 4, for two reasons now fixed: every
# poll opened a fresh TCP connection (17x more expensive than reusing one), and
# the loop waited a full interval *after* the request instead of subtracting the
# time already spent. Keep-alive also means less work for the ESP32 per sample,
# not more.
IDLE_INTERVAL = 1.0           # nothing to watch closely when it isn't brewing
ACTIVE_INTERVAL = 0.1         # 10 Hz during a shot
MIN_ACTIVE_INTERVAL = 0.05    # floor — never hammer the machine harder than this
# If polls start failing mid-shot the machine is struggling; ease off rather than
# lose the trace entirely.
BACKOFF_INTERVAL = 0.25
BACKOFF_AFTER_ERRORS = 3

_PRESSURE_KEYS = ("pressure",)
_FLOW_KEYS = ("pumpFlow", "flow", "flowRate")  # absent from REST on 15a737d — see docstring
_TEMP_KEYS = ("temperature", "temp")
_TARGET_TEMP_KEYS = ("targetTemperature", "targetTemp")
_WEIGHT_KEYS = ("shotWeight", "weight", "weightGrams")
# Total water the pump has moved. 1 ml of water ≈ 1 g, so it stands in for yield
# when the firmware reports no shot weight at all.
_WATER_KEYS = ("waterPumped", "waterPumpedMl")
_TARGET_PRESSURE_KEYS = ("targetPressure",)
_TARGET_FLOW_KEYS = ("targetPumpFlow", "targetFlow")
_TIME_KEYS = ("timeInShot", "shotTime", "time")
_ACTIVE_KEYS = ("brewSwitchState", "brewActive", "brewing", "active")
_STEAM_KEYS = ("steamSwitchState", "steaming")
_PNAME_KEYS = ("profileName", "activeProfileName")
_PID_KEYS = ("profileId", "activeProfileId", "profile")


def _first_num(raw: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        v = raw.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return None


def _bool_flag(raw: dict[str, Any], keys: tuple[str, ...]) -> bool | None:
    """First key holding a real boolean, or a "true"/"false" string."""
    for k in keys:
        v = raw.get(k)
        if isinstance(v, bool):
            return v
        if isinstance(v, str) and v.strip().lower() in ("true", "false"):
            return v.strip().lower() == "true"
    return None


def _normalize_sample(raw: dict[str, Any]) -> dict[str, Any]:
    """Map a raw status dict to known metrics; keep the raw dict alongside."""
    active = _bool_flag(raw, _ACTIVE_KEYS)
    steaming = _bool_flag(raw, _STEAM_KEYS)
    pname = next((str(raw[k]) for k in _PNAME_KEYS if raw.get(k)), None)
    pid = next((raw[k] for k in _PID_KEYS if raw.get(k) is not None), None)
    return {
        "pressure": _first_num(raw, _PRESSURE_KEYS),
        "flow": _first_num(raw, _FLOW_KEYS),
        "temperature": _first_num(raw, _TEMP_KEYS),
        # The set point, so the UI can show heating progress rather than a bare number.
        "targetTemperature": _first_num(raw, _TARGET_TEMP_KEYS),
        "weight": _first_num(raw, _WEIGHT_KEYS),
        "time": _first_num(raw, _TIME_KEYS),
        "active": active,
        "steaming": steaming,
        "profileName": pname,
        "profileId": pid,
        "raw": raw,
    }


# ── the websocket feed ─────────────────────────────────────────────────────────
#
# /api/system/status reports a flat weight of 0.000000 on this machine and has no
# flow field at all, yet the machine's own web UI graphs both live. It gets them
# from /ws — protobuf over *binary* websocket frames, decoded in advisor.wsproto
# from the machine's own JS bundle. Two message types carry what's missing:
# d_sensor_snap (pushed continuously, ~3.4 Hz idle) and d_shot_snap (pushed
# during a shot, with the profile's commanded targets alongside).
#
# REST remains the authority for whether a shot is happening. This only enriches.

WS_STALE_SECONDS = 2.0   # older than this and the frame is ignored

# Websocket field name -> the name a sample uses. d_shot_snap's shotWeight and
# d_sensor_snap's weight are the same predictive number; whichever arrived last
# wins, and during a shot that is the shot feed.
_WS_FIELD_MAP = {
    "pressure": "pressure",
    "temperature": "temperature",
    "targetTemperature": "targetTemperature",
    "pumpFlow": "flow",
    "flow": "flow",
    "weight": "weight",
    "shotWeight": "weight",
    "waterPumped": "water",
    "targetPressure": "targetPressure",
    "targetPumpFlow": "targetFlow",
    "targetFlow": "targetFlow",
}


def _ws_fields(obj: Any) -> dict[str, float]:
    """Normalize one decoded frame's fields into sample keys.

    Takes what wsproto.decode returns (and, harmlessly, a JSON object of the same
    shape). Anything non-numeric, or a name we don't know, is dropped rather than
    guessed at.
    """
    if isinstance(obj, list):
        obj = next((o for o in obj if isinstance(o, dict)), None)
    if not isinstance(obj, dict):
        return {}

    out: dict[str, float] = {}
    for key, value in obj.items():
        name = _WS_FIELD_MAP.get(key)
        if name is None or isinstance(value, bool):
            continue
        try:
            out[name] = float(value)
        except (TypeError, ValueError):
            continue
    if out:
        return out

    # An envelope we don't recognise — look one level down before giving up.
    for value in obj.values():
        if isinstance(value, (dict, list)):
            nested = _ws_fields(value)
            if nested:
                return nested
    return {}


class _WsFeed:
    """Background listener holding the most recent frame's metrics.

    Strictly read-only: machine.ws_frames sends the websocket handshake and
    nothing else, and a test pins that.
    """

    def __init__(self, host: str) -> None:
        self.host = host
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._fields: dict[str, float] = {}
        self._at: float | None = None
        self.frames = 0
        self.first_frame: str | None = None
        self.actions: set[str] = set()
        self._logged_live = False
        self._logged_unknown: set[str] = set()
        self._last_error: str | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="gaggiuino-ws", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def fields(self, now: float | None = None) -> dict[str, float]:
        """The latest metrics, or {} if the feed is silent or stale."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if self._at is None or now - self._at > WS_STALE_SECONDS:
                return {}
            return dict(self._fields)

    def _on_error(self, exc: Exception) -> None:
        reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        if reason != self._last_error:
            self._last_error = reason
            log.info("Websocket feed unavailable (%s) — falling back to REST polling.", reason)

    def _decode(self, opcode: int, payload: bytes) -> tuple[str, dict[str, Any]]:
        """(action, raw fields) for one frame, whichever encoding it arrives in."""
        if opcode == 0x2:
            return wsproto.decode(payload)
        try:
            return "text", json.loads(payload.decode("utf-8", "replace"))
        except ValueError:
            return "text", {}

    def _run(self) -> None:
        from advisor import machine

        for opcode, payload in machine.ws_frames(self.host, self._stop, on_error=self._on_error):
            self.frames += 1
            try:
                action, raw = self._decode(opcode, payload)
            except Exception as exc:            # a wire-format surprise, not a reason to die
                if "decode" not in self._logged_unknown:
                    self._logged_unknown.add("decode")
                    log.info("Couldn't decode a websocket frame (%s) — ignoring it.", exc)
                continue
            self.actions.add(action)

            fields = _ws_fields(raw)
            if not fields:
                # Actions we don't decode are normal (settings, wifi, logs). Name
                # them once so a firmware change shows up as a name, not silence.
                if action not in self._logged_unknown:
                    self._logged_unknown.add(action)
                    log.debug("Websocket action %s carries nothing we read.", action)
                continue
            if self.first_frame is None:
                self.first_frame = f"{action}: {raw}"[:2000]
            if not self._logged_live:
                self._logged_live = True
                log.info("Websocket feed live (%s) — fields: %s", action, sorted(fields))
            with self._lock:
                # Merge rather than replace: d_sensor_snap and d_shot_snap each
                # carry part of the picture. But both carry pump flow, and proto3
                # omits a field that is zero, so once flow has been seen, a
                # snapshot without it says the pump stopped. Keeping the last
                # value drew 3 ml/s through blooms and dead tails.
                # Weight is left alone: with no scale one of the two feeds never
                # has it, and zeroing it there would look like the cup lifting off.
                if action in (wsproto.SENSOR_SNAPSHOT, wsproto.SHOT_SNAPSHOT) and "flow" in self._fields:
                    fields.setdefault("flow", 0.0)
                self._fields.update(fields)
                self._at = time.monotonic()


class _ShotBuilder:
    """Accumulates samples during a shot and produces a trace + summary."""

    def __init__(self) -> None:
        self._t0: float | None = None
        self.t: list[float] = []
        self.pressure: list[float | None] = []
        self.flow: list[float | None] = []
        self.temperature: list[float | None] = []
        self.weight: list[float | None] = []
        # Only ever populated from the websocket — REST has none of these.
        self.water: list[float | None] = []
        self.target_pressure: list[float | None] = []
        self.target_flow: list[float | None] = []
        self.raw_keys: set[str] = set()
        # Where each number came from, recorded on the shot so a later "why is
        # there no weight?" is answerable from the file instead of another shot.
        self.weight_source: str | None = None
        self.flow_source: str | None = None
        self.raw_sample: dict[str, Any] | None = None
        self.raw_ws_frame: str | None = None
        # weight_moved stays False on a machine whose status feed never reports
        # weight; ShotDetector uses the same fact to leave the idle timeout
        # disarmed rather than let it end every shot after a few seconds.
        self.weight_moved = False
        self._weight_peak: float | None = None
        # What has actually landed in the cup, as opposed to what the scale
        # reads: the rise since the last jump. See `pour`.
        self.poured = 0.0
        self.weight_jumped = False
        self._pour_floor: float | None = None
        self._last_weight: tuple[float, float] | None = None
        self.over_pressure_seconds = 0.0
        self.last_at: float | None = None      # when the latest sample arrived
        # The setpoint the shot ran at, so a diagnosis can say "93 -> 94" rather
        # than just "raise the temperature".
        self.target_temperature: float | None = None

    def _columns(self) -> tuple[list[Any], ...]:
        """Every parallel trace column. Anything that appends per sample belongs
        here, or trimming and decimation will pull the columns out of step."""
        return (self.t, self.pressure, self.flow, self.temperature, self.weight,
                self.water, self.target_pressure, self.target_flow)

    def add(self, s: dict[str, Any], now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if self._t0 is None:
            self._t0 = now
        self.t.append(round(now - self._t0, 3))
        self.pressure.append(s.get("pressure"))
        self.flow.append(s.get("flow"))
        self.temperature.append(s.get("temperature"))
        self.weight.append(s.get("weight"))
        self.water.append(s.get("water"))
        self.target_pressure.append(s.get("targetPressure"))
        self.target_flow.append(s.get("targetFlow"))
        if isinstance(s.get("raw"), dict):
            self.raw_keys.update(s["raw"].keys())
            if self.raw_sample is None:
                self.raw_sample = dict(s["raw"])
        if self.raw_ws_frame is None and s.get("rawWsFrame"):
            self.raw_ws_frame = s["rawWsFrame"]
        # First non-trivial value wins; "ws" only when the websocket actually
        # supplied it, so a shot says plainly which feed produced its numbers.
        if self.weight_source is None and s.get("weight"):
            self.weight_source = s.get("weightFrom") or "rest"
        if self.flow_source is None and s.get("flow") is not None:
            self.flow_source = s.get("flowFrom") or "rest"

        # Accumulate time spent over the safe pressure ceiling.
        pressure = s.get("pressure")
        if pressure is not None and pressure > OVER_PRESSURE_BAR and self.last_at is not None:
            self.over_pressure_seconds += now - self.last_at
        self.last_at = now

        target = s.get("targetTemperature")
        if target:
            self.target_temperature = target

        weight = s.get("weight")
        if weight is not None:
            if self._weight_peak is None or weight > self._weight_peak + WEIGHT_PLATEAU_EPSILON:
                self._weight_peak = weight
                if weight > WEIGHT_PLATEAU_EPSILON:
                    self.weight_moved = True
            self._track_pour(float(weight), now)

        if len(self.t) > MAX_TRACE_SAMPLES:
            self._decimate()

    def _track_pour(self, weight: float, now: float) -> None:
        """Keep `poured` up to date. Never falls, so a tare or the cup being
        lifted off can't un-pour a shot."""
        last = self._last_weight
        self.weight_jumped = last is not None and pour.is_jump(last[1], weight, now - last[0])
        self._last_weight = (now, weight)
        if self._pour_floor is None or self.weight_jumped:
            self._pour_floor = weight
        self._pour_floor = min(self._pour_floor, weight)
        self.poured = max(self.poured, weight - self._pour_floor)

    def _decimate(self) -> None:
        """Halve the sample rate in place, keeping the first and last points.

        Preserves the curve's shape while bounding memory — a shot that never
        ends would otherwise append five values per poll forever.
        """
        for arr in self._columns():
            if not arr:
                continue
            thinned = arr[::2]
            # arr[::2] lands on the final element only when the length is odd;
            # otherwise re-add it so the shot's true endpoint survives.
            if len(arr) % 2 == 0:
                thinned.append(arr[-1])
            arr[:] = thinned

    def elapsed(self, now: float | None = None) -> float:
        """Wall time since the first sample — the shot's real age.

        Distinct from `duration`, which measures the *recorded* span and so
        shrinks when the tail is trimmed. The stuck-switch backstop has to run
        on age, or trimming would keep resetting the clock it is watching.
        """
        if self._t0 is None:
            return 0.0
        now = time.monotonic() if now is None else now
        return now - self._t0

    def trim_to(self, cutoff: float) -> int:
        """Drop every sample recorded after monotonic time `cutoff`.

        This is how the flat tail after the pump stops never reaches disk: the
        shot really ended when water stopped moving, so the seconds spent
        waiting for somebody to flip the switch are not part of it. Returns how
        many samples were removed. Always leaves at least the first sample, so a
        shot that never had any activity trims to nothing and is then rejected
        by MIN_SHOT_SECONDS rather than saved as a zero-length trace.
        """
        if self._t0 is None or not self.t:
            return 0
        cutoff_rel = cutoff - self._t0
        keep = max(1, sum(1 for t in self.t if t <= cutoff_rel))
        removed = len(self.t) - keep
        if removed <= 0:
            return 0
        for arr in self._columns():
            del arr[keep:]
        return removed

    def sample_rate_hz(self) -> float | None:
        """Samples per second actually achieved across the shot."""
        d = self.duration
        return round(len(self.t) / d, 1) if d > 0 and len(self.t) > 1 else None

    @property
    def duration(self) -> float:
        return (self.t[-1] - self.t[0]) if len(self.t) >= 2 else 0.0

    @staticmethod
    def _peak(arr: list[float | None]) -> float | None:
        """Highest reading, or None if the column carries no reading at all.

        A column of nothing but 0.0 is a sensor that isn't reporting, not a
        measurement of zero — this machine's REST `weight` field sent 429
        consecutive 0.000000 samples through a real 44-second shot. Returning
        0.0 for that made the app claim a yield of zero grams; returning None
        makes it say it doesn't know, which is true and which the UI can act on.
        """
        vals = [v for v in arr if v is not None]
        if not vals or all(v == 0 for v in vals):
            return None
        return max(vals)

    def summary(self) -> dict[str, Any]:
        # Not the highest reading and not the last one: a scale also reports the
        # cup before the tare and the cup being lifted off. See `pour`.
        poured = pour.find(self.t, self.weight)
        weight_peak = poured["yieldGrams"] if poured else None
        water_peak = self._peak(self.water)
        weight_source = self.weight_source
        if self._peak(self.weight) is None and water_peak is not None:
            # No shot weight anywhere, but the pump counted its water. 1 ml ≈ 1 g.
            weight_peak, weight_source = water_peak, "waterPumped"
        return {
            "durationSeconds": round(self.duration, 1),
            "finalWeightGrams": weight_peak,
            "peakPressureBar": self._peak(self.pressure),
            "overPressureSeconds": round(self.over_pressure_seconds, 1),
            # What we actually achieved, not what we asked for. Diagnosis quality
            # depends on it and the ESP32's real ceiling is unmeasured.
            "sampleRateHz": self.sample_rate_hz(),
            "weightReported": self.weight_moved,
            "targetTemperatureC": self.target_temperature,
            "sampleCount": len(self.t),
            "source": {"weight": weight_source, "flow": self.flow_source},
            "trace": {
                "t": self.t,
                "pressure": self.pressure,
                "flow": self.flow,
                "temperature": self.temperature,
                "weight": self.weight,
                "water": self.water,
                "targetPressure": self.target_pressure,
                "targetFlow": self.target_flow,
            },
            "rawStatusKeys": sorted(self.raw_keys),
            # One sample of each feed, verbatim. Cheap, and it means the next
            # "where did the weight go?" is answerable from the stored shot.
            "rawSample": self.raw_sample,
            "rawWsFrame": self.raw_ws_frame,
        }


class ShotDetector:
    """When a shot starts, when it ends, and where its real end was.

    Deliberately free of HTTP, threads and the wall clock: it is fed one
    normalized sample at a time with the time to treat as "now", so the whole
    state machine can be driven from a synthetic status stream in a unit test.
    `Watcher` supplies real samples and a real clock; `tests/test_poller.py`
    supplies made-up ones. Both get the same logic.

    Two states. IDLE waits for the brew flag; RECORDING accumulates into a
    `_ShotBuilder` and watches for the three end conditions described at the top
    of this module.

    `feed()` returns None while nothing changes, "started" on the rising edge,
    or one of the END_* reasons. On an end the finished builder is at
    `.finished` (already trimmed) with `.trimmed` samples removed and
    `.end_reason` set; the caller saves it and the detector is already back in
    IDLE, ready for the next shot.
    """

    IDLE = "idle"
    RECORDING = "recording"

    def __init__(
        self,
        idle_timeout_s: float | None = None,
        max_shot_s: float | None = None,
        activity_arm_g: float | None = None,
    ) -> None:
        # None means "whatever the module constant currently says", so the CLI
        # flags and the existing tests that patch the module both keep working.
        self._idle_timeout_s = idle_timeout_s
        self._max_shot_s = max_shot_s
        self._activity_arm_g = activity_arm_g

        self.state = self.IDLE
        self.builder: _ShotBuilder | None = None
        self.finished: _ShotBuilder | None = None
        self.trimmed = 0
        self.end_reason: str | None = None
        self.last_activity: float | None = None

        self._above_count = 0
        self._below_since: float | None = None
        self._weight_window: list[tuple[float, float]] = []
        # After a shot ends with the switch still up, wait for it to be flipped
        # back before starting another — otherwise the loop re-triggers on the
        # very next sample and cuts a new shot short every MAX_SHOT_S.
        self._awaiting_switch_off = False

    # ── tunables, read late so tests can patch the module ──────────────────

    @property
    def idle_timeout_s(self) -> float:
        return IDLE_TIMEOUT_S if self._idle_timeout_s is None else self._idle_timeout_s

    @property
    def max_shot_s(self) -> float:
        return MAX_SHOT_S if self._max_shot_s is None else self._max_shot_s

    @property
    def activity_arm_g(self) -> float:
        return ACTIVITY_ARM_G if self._activity_arm_g is None else self._activity_arm_g

    # ── activity ───────────────────────────────────────────────────────────

    @staticmethod
    def _num(value: Any) -> float | None:
        """A real number, or None. Guards against a missing key, an explicit
        null, and the bool that `True` would otherwise pass off as 1.0."""
        if value is None or isinstance(value, bool):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def weight_flow(self, weight: float | None, now: float) -> float | None:
        """Weight flow in g/s, derived — no firmware here reports it.

        Taken as a slope across WEIGHT_FLOW_WINDOW_S rather than between
        consecutive samples: predictive weight is noisy, and at 10 Hz a
        sample-to-sample difference is mostly that noise. Returns None until
        there is enough of a window to have an opinion, and on a machine that
        reports no weight it returns None forever — which is what makes the
        pump-flow fallback the only signal there.
        """
        if weight is not None:
            self._weight_window.append((now, weight))
        cutoff = now - WEIGHT_FLOW_WINDOW_S
        self._weight_window = [(t, w) for t, w in self._weight_window if t >= cutoff]
        if len(self._weight_window) < 2:
            return None
        (t0, w0), (t1, w1) = self._weight_window[0], self._weight_window[-1]
        span = t1 - t0
        if span < WEIGHT_FLOW_MIN_SPAN_S:
            return None
        return (w1 - w0) / span

    def _is_active(self, s: dict[str, Any], now: float) -> bool:
        """Is water still moving?

        Weight decides whenever the machine is reporting it, and pump flow only
        stands in when it isn't. That is not a preference, it is physics: if
        water is really moving through the puck the cup gets heavier, so a
        commanded flow with no weight behind it is not evidence of anything.

        Measured on this machine, which is why the rule is written this way. In
        the real 2026-09-07 shot the websocket went on pushing frames after the
        pour finished, repeating `pumpFlow` 2.985 and `shotWeight` 49.5 for a
        bit-identical 60 seconds. The frames were fresh, so WS_STALE_SECONDS
        never caught them; taking flow at face value would have held the shot
        open for the whole dead tail and defeated the point of ending on
        activity at all. Freezing is not distinguishable from a steady rate by
        repetition alone either — a profile holding a flat commanded flow
        legitimately reports the same float for over three seconds. The
        contradiction between the two feeds is what gives it away.

        A machine with no weight feed keeps the pump-flow fallback and is
        unaffected; it also never arms the idle timeout, so it ends on the
        switch or the cap as before.
        """
        if self.builder is not None and self.builder.weight_jumped:
            # A tare, or the cup being moved. Neither is flow, and a slope taken
            # across it would look like a torrent.
            self._weight_window = []
        wf = self.weight_flow(self._num(s.get("weight")), now)
        if self.builder is not None and self.builder.weight_moved:
            return wf is not None and wf > ACTIVITY_WEIGHT_FLOW_GS
        pf = self._num(s.get("flow"))
        return pf is not None and pf > ACTIVITY_PUMP_FLOW_ML_S

    def _armed(self) -> bool:
        """Has enough liquid reached the cup for the idle timeout to be trusted?

        Until it has, the shot may still be in a pump-off bloom, where no flow
        and no weight gain are exactly what the profile asked for.

        Measured on what was poured, not on what the scale reads. The reading
        starts at whatever the last shot or an un-tared cup left there, and
        arming on that ended shots 5 s in, before the first drop, and threw
        them away as too short: 118 recordings between September and December.
        """
        return self.builder is not None and self.builder.poured > self.activity_arm_g

    # ── the state machine ──────────────────────────────────────────────────

    def feed(self, s: dict[str, Any], brewing: bool, now: float) -> str | None:
        if self.state == self.IDLE:
            return self._feed_idle(s, brewing, now)
        return self._feed_recording(s, brewing, now)

    def _feed_idle(self, s: dict[str, Any], brewing: bool, now: float) -> str | None:
        if not brewing:
            self._awaiting_switch_off = False
            self._above_count = 0
            return None
        if self._awaiting_switch_off:
            self._above_count = 0
            return None

        self._above_count += 1
        if self._above_count < START_SAMPLES:
            return None

        self.state = self.RECORDING
        self.builder = _ShotBuilder()
        self.builder.add(s, now)
        self._below_since = None
        self._weight_window = []
        self.last_activity = now      # the shot is active by definition at t=0
        self._is_active(s, now)       # seed the weight window
        return "started"

    def _feed_recording(self, s: dict[str, Any], brewing: bool, now: float) -> str | None:
        assert self.builder is not None
        self.builder.add(s, now)
        if self._is_active(s, now):
            self.last_activity = now

        # (a) the switch went off. The user ended the shot; nothing is trimmed,
        # because everything up to the falling edge is part of it.
        if not brewing:
            if self._below_since is None:
                self._below_since = now
            elif now - self._below_since >= END_GRACE:
                return self._end(END_SWITCH_OFF, now, trim=False)
            return None
        self._below_since = None

        # (b) water stopped moving. Only once real liquid has been produced —
        # see ACTIVITY_ARM_G.
        idle_for = now - (self.last_activity if self.last_activity is not None else now)
        if self._armed() and idle_for > self.idle_timeout_s:
            return self._end(END_FLOW_IDLE, now, trim=True)

        # (c) backstop. Runs on the shot's age, not its recorded duration.
        if self.builder.elapsed(now) > self.max_shot_s:
            return self._end(END_MAX_DURATION, now, trim=True)

        return None

    def lost(self, now: float) -> str | None:
        """Call when a poll failed. Ends the shot at its last reading once the
        machine has been gone for LOST_AFTER_S."""
        b = self.builder
        if b is None or b.last_at is None or now - b.last_at < LOST_AFTER_S:
            return None
        return self._end(END_LOST, now, trim=False)

    def _end(self, reason: str, now: float, trim: bool) -> str:
        builder = self.builder
        assert builder is not None
        cutoff = self.last_activity if self.last_activity is not None else now
        self.trimmed = builder.trim_to(cutoff) if trim else 0
        self.finished = builder
        self.end_reason = reason
        self.builder = None
        self.state = self.IDLE
        self._below_since = None
        self._above_count = 0
        self._weight_window = []
        # Ending while the switch is still up must not immediately re-trigger.
        self._awaiting_switch_off = reason != END_SWITCH_OFF
        return reason


class Watcher:
    """Polls the machine and records shots. Runs as a daemon thread."""

    def __init__(self, data_dir, host: str, idle_interval: float = IDLE_INTERVAL,
                 active_interval: float = ACTIVE_INTERVAL,
                 idle_timeout_s: float | None = None,
                 max_shot_s: float | None = None,
                 activity_arm_g: float | None = None, on_shot=None) -> None:
        self.data_dir = data_dir
        self._on_shot = on_shot or (lambda: None)   # called as a shot starts and ends
        self._meta: dict[str, Any] | None = None
        # Finished shots that couldn't be written, with the coffee each is for.
        self._unsaved: list[tuple[str | None, dict[str, Any]]] = []
        self._save_error: str | None = None
        self._save_retry_at = 0.0
        self.host = host
        self.idle_interval = idle_interval
        self.active_interval = max(MIN_ACTIVE_INTERVAL, active_interval)
        self.detector = ShotDetector(idle_timeout_s, max_shot_s, activity_arm_g)
        self._client: "httpx.Client | None" = None
        self._ws = _WsFeed(host)
        self._consecutive_errors = 0
        self._backed_off = False
        self._lock = threading.Lock()
        self._online = False
        self._latest: dict[str, Any] | None = None
        self._capturing = False
        self._last_shot: dict[str, Any] | None = None
        self._logged_keys = False
        self._last_error: str | None = None
        # Live-shot state, for the UI.
        self._shot_started_at: float | None = None
        self._shot_peak_bar: float | None = None
        # Safety watches (read-only) and the post-truncation latch.
        self._over_pressure_since: float | None = None
        self._over_pressure_warned = False
        self._brewing_since: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._ws.start()
        self._thread = threading.Thread(target=self._run, name="gaggiuino-capture", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._ws.stop()
        self._close_http()

    def set_host(self, host: str) -> None:
        """Repoint at a different address; the polling loop picks it up next tick."""
        self._close_http()  # the pooled connection points at the old host
        self._ws.stop()
        self._ws = _WsFeed(host)
        self._ws.start()
        with self._lock:
            self.host = host
            self._online = False
            self._last_error = None
            self._logged_keys = False

    # ── UI-facing snapshot ──────────────────────────────────────────────────
    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            latest = self._latest
            online, capturing, last_shot = self._online, self._capturing, self._last_shot
            last_error = self._last_error
            started_at, peak_bar = self._shot_started_at, self._shot_peak_bar
        status = None
        if latest:
            # Only report metrics this machine actually sends — a permanently
            # blank "flow" column reads as a broken sensor, not a missing field.
            status = {
                k: latest.get(k)
                for k in ("pressure", "flow", "temperature", "targetTemperature",
                          "weight", "water", "time")
                if latest.get(k) is not None
            }
        return {
            "online": online,
            "capturing": capturing,
            "host": self.host,
            "lastError": last_error,
            "warnings": self._warnings(now),
            "shotElapsedSeconds": round(now - started_at, 1) if started_at else None,
            "shotPeakPressureBar": round(peak_bar, 2) if peak_bar else None,
            "shotProfileName": (latest or {}).get("profileName") if capturing else None,
            "status": status,
            "activeCoffee": shots.get_active_coffee(self.data_dir),
            "lastShot": last_shot,
        }

    # ── polling loop ────────────────────────────────────────────────────────
    def _http(self) -> "httpx.Client":
        """One keep-alive connection for the life of the watcher.

        A new connection per poll costs a TCP handshake every sample — 27ms vs
        1.6ms measured on loopback, and worse over WiFi. Rebuilt by set_host().
        """
        if self._client is None:
            self._client = httpx.Client(timeout=1.5)
        return self._client

    def _close_http(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    def _fetch(self) -> dict[str, Any]:
        resp = self._http().get(f"http://{self.host}/api/system/status")
        resp.raise_for_status()
        data = resp.json()
        # Firmware 15a737d wraps the single status frame in a list. Unwrap it
        # rather than handing a list to _normalize_sample, which would raise an
        # AttributeError that the polling loop can only report as "offline".
        if isinstance(data, list):
            if not data:
                raise ValueError("/api/system/status returned an empty list")
            data = data[0]
        if not isinstance(data, dict):
            raise ValueError(
                f"/api/system/status returned {type(data).__name__}, expected an object or a list of one"
            )
        return data

    def _merge_ws(self, s: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        """Overlay the websocket's metrics on a REST sample.

        The websocket wins for anything it reports, because it is the feed the
        machine's own UI graphs — REST carries no flow at all and a flat zero
        weight. Everything else (brewSwitchState above all) still comes from
        REST, so a silent, slow or malformed /ws changes nothing: the sample
        that comes out is byte-for-byte the one that went in.
        """
        fields = self._ws.fields(now)
        if not fields:
            return s
        for key in ("flow", "weight", "water", "pressure", "temperature",
                    "targetTemperature", "targetPressure", "targetFlow"):
            if fields.get(key) is not None:
                s[key] = fields[key]
        if fields.get("weight") is not None:
            s["weightFrom"] = "ws"
        if fields.get("flow") is not None:
            s["flowFrom"] = "ws"
        if self._ws.first_frame:
            s["rawWsFrame"] = self._ws.first_frame
        return s

    def _is_brewing(self, s: dict[str, Any]) -> bool:
        # Steaming pushes pressure well past the brew threshold, so it has to be
        # ruled out before anything else or every steam cycle logs as a shot.
        if s.get("steaming"):
            return False
        if s.get("active") is not None:
            return bool(s["active"])
        return (s.get("pressure") or 0) >= PRESSURE_ON or (s.get("flow") or 0) >= FLOW_ON

    def _start_meta(self, s: dict[str, Any]) -> dict[str, Any]:
        """Who and what this shot is: the active coffee, and the profile that
        actually ran.

        The machine's own `profileName` wins over the one we recommended. They
        are the same until you touch the touchscreen, and the moment you do, the
        recommended name is a lie — the shot would be filed under a profile it
        never ran on, and then diagnosed against that profile's commanded flow.
        The recommendation is the fallback, for a machine that reports no name.
        """
        active = shots.get_active_coffee(self.data_dir) or {}
        machine_name = (s.get("profileName") or "").strip()
        return {
            "coffeeId": active.get("coffeeId") or None,
            "coffeeName": active.get("coffeeName") or "",
            "profileName": machine_name or active.get("profileName") or "",
            "profileSource": "machine" if machine_name else (active.get("profileSource") or ""),
            "machineProfileId": s.get("profileId"),
        }

    def _finish(
        self,
        builder: _ShotBuilder,
        meta: dict[str, Any],
        truncated: bool = False,
        reason: str = END_SWITCH_OFF,
        trimmed: int = 0,
    ) -> None:
        summ = builder.summary()
        # Duration comes from the trimmed trace, so a shot that was all dead
        # tail is measured as the nothing it was and rejected here. A wedged
        # switch with no flow at all lands in exactly this branch: there was no
        # extraction, so there is no shot to file.
        if summ["durationSeconds"] < MIN_SHOT_SECONDS:
            # ...but it may still have been a fault worth seeing. The
            # over-pressure watch reports it live either way (`_warnings`);
            # this makes sure it also survives in the log rather than being
            # discarded as a short flush.
            if builder.over_pressure_seconds >= OVER_PRESSURE_GRACE:
                log.warning(
                    "Discarded a %.1fs non-shot that spent %.0fs above %.0f bar — the brew "
                    "switch was on with no flow. Check the machine.",
                    summ["durationSeconds"], builder.over_pressure_seconds, OVER_PRESSURE_BAR,
                )
            else:
                log.info("Discarding short shot (%.1fs, ended on %s%s)",
                         summ["durationSeconds"], reason,
                         f", {trimmed} trailing samples trimmed" if trimmed else "")
            return

        # Anomalies are recorded on the shot rather than being reasons to drop it:
        # the trace is still a true record of what the machine did, and the engine
        # declines to learn from a flagged shot (see shots.blocking_anomalies).
        #
        # Ending with the brew switch still up is NOT one of them. It used to be,
        # back when it meant the record really was damaged — five minutes of flat
        # tail glued to the end of a 30-second shot. Now the tail is trimmed
        # before the shot is saved, so what lands on disk is clean, and
        # stop-on-weight leaving the switch engaged is simply how this machine
        # ends a shot. Flagging it punished the accurate record and left the
        # sloppier one (switched off late, tail included) unflagged. How the shot
        # ended is recorded below as `endedOn` instead, which says the same thing
        # without making the shot untrustworthy.
        anomalies = []
        if truncated:
            anomalies.append("truncated")
        if builder.over_pressure_seconds >= OVER_PRESSURE_GRACE:
            anomalies.append("overPressure")

        shot = {
            "timestamp": clock.now_iso(),
            "coffeeName": meta.get("coffeeName", ""),
            "profileName": (meta.get("profileName") or None),
            "profileSource": (meta.get("profileSource") or "unknown"),
            "machineProfileId": meta.get("machineProfileId"),
            # Which of the three end conditions fired, and what it cost. A
            # `flowIdle` end means the switch was still up: that condition can
            # only fire while the brew flag reads true.
            "endedOn": reason,
            "trimmedSamples": trimmed,
            **summ,
        }
        if anomalies:
            shot["anomalies"] = anomalies
        self._unsaved.append((meta.get("coffeeId"), shot))
        self._save_pending()
        log_at = log.warning if anomalies else log.info
        log_at(
            "Shot for %s (%.1fs, peak %.1f bar, final %s g, %s Hz) — ended on %s%s%s",
            meta.get("coffeeId") or shots.UNASSIGNED, summ["durationSeconds"], summ.get("peakPressureBar") or 0.0,
            summ.get("finalWeightGrams"), summ.get("sampleRateHz"), reason,
            f", trimmed {trimmed} trailing sample(s)" if trimmed else "",
            f" — FLAGGED: {', '.join(anomalies)}" if anomalies else "",
        )

    def _save_pending(self) -> None:
        """Write finished shots to disk, keeping any that fail for another go.

        A full disk must not cost the shot, nor the thread that records the next.
        """
        waiting, self._unsaved = self._unsaved, []
        for coffee_id, shot in waiting:
            try:
                cid = shots.save_shot(self.data_dir, coffee_id, shot)
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                if reason != self._save_error:
                    log.error("Couldn't save a shot (%s) — keeping it and trying again.", reason)
                self._save_error = reason
                self._save_retry_at = time.monotonic() + SAVE_RETRY_S
                self._unsaved.append((coffee_id, shot))    # one bad file mustn't hold up the rest
                continue
            with self._lock:
                self._last_shot = shots.shot_summary({**shot, "coffeeId": cid})
        if not self._unsaved:
            self._save_error = None

    def _run(self) -> None:
        while not self._stop.is_set():
            cycle_started = time.monotonic()
            # Retried whether or not the machine is still on.
            if self._unsaved and self.detector.builder is None and cycle_started >= self._save_retry_at:
                self._save_pending()
            try:
                raw = self._fetch()
            except Exception as exc:
                # Say why, once per distinct reason. A silently-offline watcher
                # is indistinguishable from a machine that's simply switched
                # off, and that cost this project every shot it should have
                # recorded before firmware 15a737d was probed.
                reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                if reason != self._last_error:
                    log.warning("Can't reach the machine at %s — %s", self.host, reason)
                with self._lock:
                    self._online = False
                    self._last_error = reason
                # Mid-shot failures mean the machine is struggling to serve us.
                # Ease off rather than keep pushing and lose the trace entirely.
                self._consecutive_errors += 1
                if (self.detector.builder is not None and not self._backed_off
                        and self._consecutive_errors >= BACKOFF_AFTER_ERRORS):
                    self._backed_off = True
                    log.warning(
                        "Polling errors during a shot — backing off from %.2fs to %.2fs.",
                        self.active_interval, BACKOFF_INTERVAL,
                    )
                event = self.detector.lost(time.monotonic())
                if event is not None:
                    self._shot_ended(event)
                    # Nothing is known about the switch or the pressure any more.
                    self._brewing_since = self._over_pressure_since = None
                self._close_http()  # a broken pooled connection is worse than none
                self._stop.wait(max(self.idle_interval, 2.0))
                continue

            self._consecutive_errors = 0
            s = self._merge_ws(_normalize_sample(raw))
            if self._last_error is not None:
                log.info("Connected to the machine at %s.", self.host)
            with self._lock:
                self._online = True
                self._last_error = None
                self._latest = s
            if not self._logged_keys:
                self._logged_keys = True
                log.info("Gaggiuino /api/system/status fields: %s", sorted(raw.keys()))

            brewing = self._is_brewing(s)
            now = time.monotonic()
            self._track_watches(s, brewing, now)

            event = self.detector.feed(s, brewing, now)

            if event == "started":
                # The profile the machine says is loaded, captured at the rising
                # edge — see _start_meta for why it beats the recommended one.
                self._meta = self._start_meta(s)
                with self._lock:
                    self._capturing = True
                    self._shot_started_at = now
                self._on_shot()
                log.info("Shot started (coffee: %s)", (self._meta.get("coffeeName") or "unassigned"))
            elif event is not None:
                self._shot_ended(event)
            elif self.detector.builder is not None:
                with self._lock:
                    self._shot_peak_bar = _ShotBuilder._peak(self.detector.builder.pressure)

            # Choose the cadence from what this sample just told us, not from
            # stale state at the top of the loop — otherwise the very iteration
            # that starts a shot still waits a full idle second, putting a 1s
            # hole exactly where the pressure ramp is.
            if self.detector.builder is not None and self._backed_off:
                interval = BACKOFF_INTERVAL
            elif self.detector.builder is not None or brewing:
                interval = self.active_interval
            else:
                interval = self.idle_interval

            # Fixed-rate scheduling: the request has already consumed part of the
            # period, so wait only the remainder. Waiting a full interval *after*
            # the fetch is what turned a configured 0.25s into a measured 0.33s.
            self._stop.wait(max(0.0, interval - (time.monotonic() - cycle_started)))

    def _shot_ended(self, event: str) -> None:
        self._log_end(event, self.detector)
        self._finish(
            self.detector.finished or _ShotBuilder(), self._meta or {},
            truncated=event in (END_MAX_DURATION, END_LOST),
            reason=event, trimmed=self.detector.trimmed,
        )
        self._meta = None
        self._backed_off = False
        with self._lock:
            self._capturing = False
            self._shot_started_at = None
            self._shot_peak_bar = None
        self._on_shot()

    @staticmethod
    def _log_end(reason: str, det: "ShotDetector") -> None:
        """Say which of the three conditions ended the shot, and what it cost."""
        b = det.finished
        trimmed = f" Trimmed {det.trimmed} trailing sample(s)." if det.trimmed else ""
        if reason == END_FLOW_IDLE:
            log.info(
                "Shot ended on %.0fs without flow, with the brew switch still on (%.1fg in "
                "the cup).%s", det.idle_timeout_s, (b and b.poured) or 0.0, trimmed,
            )
        elif reason == END_MAX_DURATION:
            log.warning(
                "Shot ran past the %.0fs cap without ending — saving what was captured. The "
                "brew switch on this machine is a toggle; check it is switched off.%s",
                det.max_shot_s, trimmed,
            )

        elif reason == END_LOST:
            log.warning("Lost the machine mid-shot — saving what was captured.")

    def _track_watches(self, s: dict[str, Any], brewing: bool, now: float) -> None:
        """Read-only safety watches: sustained over-pressure and a stuck switch.

        Observational only — nothing here touches the machine. This build has
        already run uncontrolled once (see CLAUDE.md), so a watcher that can see
        13 bar for four minutes and say nothing is a wasted instrument.
        """
        pressure = s.get("pressure")
        if pressure is not None and pressure > OVER_PRESSURE_BAR:
            if self._over_pressure_since is None:
                self._over_pressure_since = now
            elif not self._over_pressure_warned and now - self._over_pressure_since >= OVER_PRESSURE_GRACE:
                self._over_pressure_warned = True
                log.warning(
                    "Pressure has been above %.0f bar for %.0fs (now %.1f bar) — check the machine.",
                    OVER_PRESSURE_BAR, now - self._over_pressure_since, pressure,
                )
        else:
            self._over_pressure_since = None
            self._over_pressure_warned = False

        if brewing:
            if self._brewing_since is None:
                self._brewing_since = now
        else:
            self._brewing_since = None

    def _warnings(self, now: float | None = None) -> list[dict[str, Any]]:
        """UI-facing warnings derived from the watches above."""
        now = time.monotonic() if now is None else now
        out: list[dict[str, Any]] = []
        latest = self._latest or {}
        if self._over_pressure_since is not None and now - self._over_pressure_since >= OVER_PRESSURE_GRACE:
            out.append({
                "level": "bad",
                "kind": "overPressure",
                "text": (
                    f"Pressure has been above {OVER_PRESSURE_BAR:g} bar for "
                    f"{now - self._over_pressure_since:.0f}s (now {latest.get('pressure') or 0:.1f} bar)."
                ),
            })
        if self._unsaved:
            out.append({
                "level": "bad",
                "kind": "saveFailed",
                "text": (f"{len(self._unsaved)} shot(s) couldn't be saved ({self._save_error}). "
                         "Still trying; they are lost if the app restarts first."),
            })
        if self._brewing_since is not None and now - self._brewing_since >= MAX_SHOT_S:
            out.append({
                "level": "warn",
                "kind": "switchLeftOn",
                "text": (
                    f"The brew switch has read ON for {(now - self._brewing_since) / 60:.0f} min. "
                    "It's a toggle on this machine, so it stays on until you flip it back."
                ),
            })
        return out


def run_foreground(data_dir, host: str, idle_timeout_s: float | None = None,
                   max_shot_s: float | None = None,
                   activity_arm_g: float | None = None) -> None:
    """Run the watcher in the calling thread (for `recommend capture` / debugging)."""
    w = Watcher(data_dir, host, idle_timeout_s=idle_timeout_s, max_shot_s=max_shot_s,
                activity_arm_g=activity_arm_g)
    print(f"Watching {host} for shots — pull a shot on the machine. Ctrl-C to stop.")
    try:
        w._run()
    except KeyboardInterrupt:
        print("\nStopping.")

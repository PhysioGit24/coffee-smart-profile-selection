"""Move a handful of named constants toward what your own shots actually say.

Every threshold in `diagnose.py` and every base figure in `engine.py` started as
a number read off a blog or a paper written about somebody else's machine, grinder
and water. Some are well founded; the four fast/slow thresholds are, in the
comment that ships with them, guesses. This narrows them using the shots you
have logged and liked.

**It fits no model.** There is no surrogate, no acquisition function, no
per-bean state, nothing that cannot be read off a table. `coefficients()`
computes plain summary statistics over the shot log and returns them, recomputed
from scratch on every call — the same log always yields the same numbers. That
boundary is deliberate: the Gaussian-process loop that learns an individual
bean's ideal profile is a separate project (see CLAUDE.md), and this must not
grow into it.

Three properties keep it honest:

  **Bounded.** Each coefficient is clamped to a stated distance from the value
  that ships, so a run of bad shots or a mis-typed rating cannot drag the engine
  somewhere you can't reason about. The engine's own hard clamp (88-96 °C) and
  the machine safety bounds sit above all of this and are never calibrated.

  **Gated.** Below a minimum number of shots, the shipped default stands
  untouched. Two shots are an anecdote.

  **Inspectable and reversible.** Every value comes back with the evidence
  behind it — how many shots, what they showed, what it would have been, and
  which limit stopped it — and `enabled: false` in the state file turns the
  whole thing off.

The temperature and ratio offsets are the weakest thing here and are treated
that way. A rating confounds grind, bean, mood and temperature, so those move in
half-degree steps and stop at 1.5 °C no matter how much data agrees.
"""

import json
import pathlib
from typing import Any

# Shipped defaults, and the clamp each one may move within. Kept here rather
# than imported from diagnose so that this module can be read on its own and so
# a change to a default is visibly a change to a calibrated quantity.
DIAGNOSE_DEFAULTS: dict[str, float] = {
    "FALLBACK_FAST_SECONDS": 20.0,
    "FALLBACK_SLOW_SECONDS": 45.0,
    "FLOW_FAST": 1.5,
    "FLOW_UNDERSHOOT": 0.6,
}
DIAGNOSE_CLAMP = 0.40           # +/- 40% of the shipped value
MIN_SHOTS_DIAGNOSE = 8

TEMP_STEP_C = 0.5
TEMP_CLAMP_C = 1.5
RATIO_STEP = 0.15
RATIO_CLAMP = 0.30
MIN_SHOTS_PER_ROAST = 6
MIN_PER_SIDE = 2                # a comparison needs both sides to exist
RATING_GAP_STEPS = (0.5, 1.5, 2.5)   # rating points that buy 1, 2, 3 steps

MIN_SHOTS_GRINDER = 6
GOOD_RATING = 4                 # "I would pull this again"

# Enough history to be representative without rereading years of traces.
MAX_SHOTS_CONSIDERED = 200

STATE_FILE = "calibration.json"


# ── helpers ─────────────────────────────────────────────────────────────────────


def _percentile(values: list[float], q: float) -> float:
    """Linear-interpolated percentile of an unsorted list. q in [0, 1]."""
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _clamped(value: float, default: float, fraction: float) -> tuple[float, str | None]:
    """Pull `value` inside +/-fraction of `default`. Returns (value, which_limit)."""
    low, high = default * (1 - fraction), default * (1 + fraction)
    if value < low:
        return round(low, 3), "clamped to the lower limit"
    if value > high:
        return round(high, 3), "clamped to the upper limit"
    return round(value, 3), None


def _entry(default: float, value: float | None, n: int, minimum: int,
           observed: str, limit: str | None = None) -> dict[str, Any]:
    """One coefficient plus the evidence for it, in the shape the UI renders."""
    used = default if (value is None or n < minimum) else value
    return {
        "value": round(used, 3),
        "default": default,
        "shots": n,
        "minimumShots": minimum,
        "observed": observed,
        "limit": ("not enough shots yet" if n < minimum else limit),
        "calibrated": bool(value is not None and n >= minimum and used != default),
    }


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


# ── the shot log, reduced to numbers ────────────────────────────────────────────


def _facts_for(data_dir: pathlib.Path, shot: dict[str, Any]) -> dict[str, Any] | None:
    """`diagnose.summarize` for one stored shot, or None if it can't be read."""
    from advisor import diagnose, machine

    try:
        profile = machine.resolve_profile(
            data_dir, shot.get("profileSource") or "", shot.get("profileName") or ""
        )
        return diagnose.summarize(shot, profile)
    except Exception:
        return None


def _observations(data_dir: pathlib.Path) -> list[dict[str, Any]]:
    """One row per usable logged shot: its facts, its rating, and its bean."""
    from advisor import shots as shots_mod
    from advisor import store

    rows = []
    for shot in shots_mod.list_shots(data_dir)[:MAX_SHOTS_CONSIDERED]:
        if shots_mod.blocking_anomalies(shot):
            continue
        facts = _facts_for(data_dir, shot)
        if not facts or not facts.get("weightReported"):
            continue
        coffee = store.load_by_shot_id(data_dir, shot.get("coffeeId")) or {}
        rating = shot.get("rating")
        rows.append({
            "facts": facts,
            "rating": float(rating) if isinstance(rating, (int, float)) else None,
            "roast": coffee.get("roastLevel"),
            "temperature": shot.get("targetTemperatureC"),
            "grind": _as_float(shot.get("grindSetting")),
        })
    return rows


def _as_float(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


# ── the coefficients ────────────────────────────────────────────────────────────


def _diagnose_thresholds(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Where *your* good shots sit, rather than where the literature's do."""
    good = [r for r in rows if r["rating"] is not None and r["rating"] >= GOOD_RATING]

    times = [r["facts"]["extractionSeconds"] for r in good
             if r["facts"].get("extractionSeconds")]
    ratios = [r["facts"]["avgFlowGs"] / r["facts"]["commandedFlowMlS"]
              for r in good
              if r["facts"].get("avgFlowGs") and r["facts"].get("commandedFlowMlS")]

    out: dict[str, Any] = {}

    if times:
        fast, fast_limit = _clamped(_percentile(times, 0.10) * 0.85,
                                    DIAGNOSE_DEFAULTS["FALLBACK_FAST_SECONDS"], DIAGNOSE_CLAMP)
        slow, slow_limit = _clamped(_percentile(times, 0.90) * 1.15,
                                    DIAGNOSE_DEFAULTS["FALLBACK_SLOW_SECONDS"], DIAGNOSE_CLAMP)
    else:
        fast = slow = None
        fast_limit = slow_limit = None
    seen = f"shots you rated {GOOD_RATING}+ extracted in " + (
        f"{min(times):.0f}-{max(times):.0f}s" if times else "no measurable time yet")
    out["FALLBACK_FAST_SECONDS"] = _entry(
        DIAGNOSE_DEFAULTS["FALLBACK_FAST_SECONDS"], fast, len(times),
        MIN_SHOTS_DIAGNOSE, seen, fast_limit)
    out["FALLBACK_SLOW_SECONDS"] = _entry(
        DIAGNOSE_DEFAULTS["FALLBACK_SLOW_SECONDS"], slow, len(times),
        MIN_SHOTS_DIAGNOSE, seen, slow_limit)

    if ratios:
        high, high_limit = _clamped(_percentile(ratios, 0.90) * 1.15,
                                    DIAGNOSE_DEFAULTS["FLOW_FAST"], DIAGNOSE_CLAMP)
        low, low_limit = _clamped(_percentile(ratios, 0.10) * 0.85,
                                  DIAGNOSE_DEFAULTS["FLOW_UNDERSHOOT"], DIAGNOSE_CLAMP)
    else:
        high = low = None
        high_limit = low_limit = None
    seen = (f"shots you rated {GOOD_RATING}+ ran at {min(ratios):.2f}-{max(ratios):.2f}x the flow "
            f"their profile commanded" if ratios else
            "no good shot has run on a profile that commands a flow yet")
    out["FLOW_FAST"] = _entry(DIAGNOSE_DEFAULTS["FLOW_FAST"], high, len(ratios),
                              MIN_SHOTS_DIAGNOSE, seen, high_limit)
    out["FLOW_UNDERSHOOT"] = _entry(DIAGNOSE_DEFAULTS["FLOW_UNDERSHOOT"], low, len(ratios),
                                    MIN_SHOTS_DIAGNOSE, seen, low_limit)
    return out


def _split_by_rating(rows: list[dict[str, Any]], key) -> tuple[float | None, int, str]:
    """Do you rate shots above the median `key` higher than those below it?

    Returns (signed step count, usable shots, a sentence describing what was
    seen). A step is one nudge in that direction; the caller decides how big a
    step is. Deliberately coarse: a rating confounds grind, bean and mood with
    whatever is being measured, so this can only ever say "probably up",
    "probably down", or "can't tell".
    """
    usable = [(key(r), r["rating"]) for r in rows
              if r["rating"] is not None and key(r) is not None]
    if len(usable) < MIN_SHOTS_PER_ROAST:
        return None, len(usable), "not enough rated shots at this roast level yet"

    values = sorted(v for v, _ in usable)
    midpoint = _percentile(values, 0.5)
    above = [rating for v, rating in usable if v > midpoint]
    below = [rating for v, rating in usable if v <= midpoint]
    if len(above) < MIN_PER_SIDE or len(below) < MIN_PER_SIDE:
        return None, len(usable), "your shots are all on one side of the midpoint"

    gap = _mean(above) - _mean(below)
    steps = sum(1 for threshold in RATING_GAP_STEPS if abs(gap) >= threshold)
    direction = "higher" if gap > 0 else "lower"
    seen = (f"{len(above)} shots above the midpoint averaged {_mean(above):.1f}/5 against "
            f"{_mean(below):.1f}/5 for the {len(below)} below — you rate the {direction} side "
            + ("better" if steps else "about the same"))
    return (steps if gap > 0 else -steps), len(usable), seen


def _roast_offsets(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-roast-level nudges to the base temperature and ratio.

    The weakest thing in this module, and the reason for the small steps and the
    hard clamp. A rating is not a measurement of temperature; it is a
    measurement of the whole shot.
    """
    out: dict[str, Any] = {}
    levels = {r["roast"] for r in rows if r["roast"]}
    for level in sorted(levels):
        mine = [r for r in rows if r["roast"] == level]
        t_steps, t_n, t_seen = _split_by_rating(mine, lambda r: r["temperature"])
        y_steps, y_n, y_seen = _split_by_rating(mine, lambda r: r["facts"].get("yieldGrams"))
        temp = None if t_steps is None else max(-TEMP_CLAMP_C, min(TEMP_CLAMP_C,
                                                                  t_steps * TEMP_STEP_C))
        ratio = None if y_steps is None else max(-RATIO_CLAMP, min(RATIO_CLAMP,
                                                                   y_steps * RATIO_STEP))
        out[level] = {
            "temperatureOffsetC": _entry(0.0, temp, t_n, MIN_SHOTS_PER_ROAST, t_seen,
                                         "clamped" if temp in (-TEMP_CLAMP_C, TEMP_CLAMP_C) else None),
            "ratioOffset": _entry(0.0, ratio, y_n, MIN_SHOTS_PER_ROAST, y_seen,
                                  "clamped" if ratio in (-RATIO_CLAMP, RATIO_CLAMP) else None),
        }
    return out


def _grinder(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """How much one step on your grinder moves flow. Reported, never applied.

    Nothing consumes this: it changes no verdict and no recommendation. It is
    the single most useful number to know while dialling in and the tool has
    been collecting the data for it all along without ever saying so.
    """
    pairs = [(r["grind"], r["facts"]["avgFlowGs"]) for r in rows
             if r["grind"] is not None and r["facts"].get("avgFlowGs")]
    if len(pairs) < MIN_SHOTS_GRINDER or len({g for g, _ in pairs}) < 2:
        return {"slopeGsPerStep": None, "shots": len(pairs),
                "minimumShots": MIN_SHOTS_GRINDER,
                "observed": "needs shots logged at more than one grind setting"}
    gx, fy = [g for g, _ in pairs], [f for _, f in pairs]
    mx, my = _mean(gx), _mean(fy)
    denom = sum((g - mx) ** 2 for g in gx)
    slope = sum((g - mx) * (f - my) for g, f in pairs) / denom if denom else 0.0
    return {
        "slopeGsPerStep": round(slope, 3),
        "shots": len(pairs),
        "minimumShots": MIN_SHOTS_GRINDER,
        "observed": (f"across {len(pairs)} shots, one step coarser moved flow by about "
                     f"{slope:+.2f} g/s"),
    }


# ── entry points ────────────────────────────────────────────────────────────────


def _state_path(data_dir: pathlib.Path) -> pathlib.Path:
    return data_dir / "state" / STATE_FILE


def is_enabled(data_dir: pathlib.Path | None) -> bool:
    """False only if the state file explicitly says so. Absent means on."""
    if data_dir is None:
        return False
    path = _state_path(data_dir)
    if not path.exists():
        return True
    try:
        return json.loads(path.read_text()).get("enabled", True) is not False
    except Exception:
        return True


def set_enabled(data_dir: pathlib.Path, enabled: bool) -> None:
    """Turn calibration on or off. The only piece of authoritative state here.

    "Reset" cannot mean forgetting the shots — the coefficients are a pure
    function of the log, so they would come straight back. It means going back
    to the shipped numbers and staying there.
    """
    path = _state_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text())
        except Exception:
            pass
    existing["enabled"] = bool(enabled)
    path.write_text(json.dumps(existing, ensure_ascii=False, indent=2))


def defaults() -> dict[str, Any]:
    """What the tool ships with: every coefficient at its published value."""
    seen = "calibration is off"
    return {
        "enabled": False,
        "shotsConsidered": 0,
        "diagnose": {k: _entry(v, None, 0, MIN_SHOTS_DIAGNOSE, seen)
                     for k, v in DIAGNOSE_DEFAULTS.items()},
        "roast": {},
        "grinder": {"slopeGsPerStep": None, "shots": 0,
                    "minimumShots": MIN_SHOTS_GRINDER, "observed": seen},
    }


def coefficients(data_dir: pathlib.Path | None, write: bool = False) -> dict[str, Any]:
    """Every calibrated value, with the evidence behind it.

    Pure: recomputed from the shot log on each call, with no incremental state,
    so the same log always produces the same answer. `write` saves a copy to
    data/state/calibration.json as an audit trail — that file is never read back
    as a source of values, only for the `enabled` flag.
    """
    if not is_enabled(data_dir):
        return defaults()

    rows = _observations(data_dir)
    result = {
        "enabled": True,
        "shotsConsidered": len(rows),
        "diagnose": _diagnose_thresholds(rows),
        "roast": _roast_offsets(rows),
        "grinder": _grinder(rows),
    }
    if write:
        from advisor import clock

        path = _state_path(data_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**result, "computedAt": clock.now_iso()},
                                   ensure_ascii=False, indent=2))
    return result


def diagnose_thresholds(data_dir: pathlib.Path | None) -> dict[str, float]:
    """Just the four numbers `diagnose` needs, defaults when uncalibrated."""
    if not is_enabled(data_dir):
        return dict(DIAGNOSE_DEFAULTS)
    computed = coefficients(data_dir)["diagnose"]
    return {k: computed[k]["value"] for k in DIAGNOSE_DEFAULTS}


def roast_offsets(data_dir: pathlib.Path | None, roast: str) -> tuple[float, float]:
    """(temperature offset °C, ratio offset) for one roast level. (0, 0) if none."""
    if not is_enabled(data_dir):
        return 0.0, 0.0
    level = coefficients(data_dir)["roast"].get(roast)
    if not level:
        return 0.0, 0.0
    return level["temperatureOffsetC"]["value"], level["ratioOffset"]["value"]

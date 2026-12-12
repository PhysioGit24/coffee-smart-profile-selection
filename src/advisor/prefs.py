"""Standing preferences — your own thumb on the scale, applied to every bean.

Two numbers: a temperature offset and a ratio offset. "Run everything a degree
cooler than you say" is a real and reasonable position, and until now the only
way to hold it was to edit the profile on the machine's touchscreen, outside
everything this tool knows about.

**These are instructions, not evidence.** `calibrate.py` next door learns per-roast
temperature and ratio offsets from your *rated shots*; this module learns nothing
and never will. The distinction matters because they are the same lever: if a
standing offset also fed the learner, one preference would be counted twice by
two routes — you set -1 C, you rate the resulting shots well, calibration learns
-1 C from those ratings, and the total drifts to -2 C with nothing on screen
explaining where it came from. So where a standing offset exists for a field, the
learned offset for that field is set aside (see `engine._apply_calibration`) and
the UI says so. The rating you give a shot stays the only feedback signal.

Bounded for the same reason every other number here is: a mistyped -10 would
otherwise silently ruin every recommendation, and the engine's 88-96 C clamp
would hide it by quietly flattening every roast level onto the floor.
"""

import json
import pathlib
from typing import Any

# Room to express a real preference, not enough to rewrite the roast-level logic.
# At +/-3 C the five roast levels still sit in their documented order; beyond it
# a "light" and a "dark" recommendation would cross over.
MAX_TEMPERATURE_OFFSET_C = 3.0
# +/-1.0 spans about a whole style: 1:2 ristretto-ish to 1:3 long.
MAX_RATIO_OFFSET = 1.0

STATE_FILE = "preferences.json"

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "temperatureOffsetC": 0.0,
    "ratioOffset": 0.0,
}


def _path(data_dir: pathlib.Path) -> pathlib.Path:
    return data_dir / "state" / STATE_FILE


def _clamp(value: float, limit: float) -> float:
    return max(-limit, min(limit, value))


def load(data_dir: pathlib.Path | None) -> dict[str, Any]:
    """Current standing preferences, clamped. Defaults when unset or unreadable."""
    if data_dir is None:
        return dict(DEFAULTS)
    path = _path(data_dir)
    if not path.exists():
        return dict(DEFAULTS)
    try:
        stored = json.loads(path.read_text())
    except Exception:
        return dict(DEFAULTS)
    return {
        "enabled": stored.get("enabled", True) is not False,
        # Clamped on read as well as on write: a hand-edited file is a realistic
        # failure mode, and this one silently biases every future shot.
        "temperatureOffsetC": _clamp(_num(stored.get("temperatureOffsetC")),
                                     MAX_TEMPERATURE_OFFSET_C),
        "ratioOffset": _clamp(_num(stored.get("ratioOffset")), MAX_RATIO_OFFSET),
    }


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def save(data_dir: pathlib.Path, **fields: Any) -> dict[str, Any]:
    """Update the named fields, leaving the rest alone. Returns what is now set."""
    current = load(data_dir)
    for key in ("enabled", "temperatureOffsetC", "ratioOffset"):
        if key in fields and fields[key] is not None:
            current[key] = fields[key]
    current["temperatureOffsetC"] = _clamp(_num(current["temperatureOffsetC"]),
                                           MAX_TEMPERATURE_OFFSET_C)
    current["ratioOffset"] = _clamp(_num(current["ratioOffset"]), MAX_RATIO_OFFSET)
    current["enabled"] = bool(current["enabled"])

    path = _path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current, ensure_ascii=False, indent=2))
    return current


def reset(data_dir: pathlib.Path) -> dict[str, Any]:
    """Back to no thumb on the scale at all."""
    return save(data_dir, enabled=True, temperatureOffsetC=0.0, ratioOffset=0.0)


def active(data_dir: pathlib.Path | None) -> dict[str, float]:
    """The offsets actually in force — zeros when switched off or unset."""
    current = load(data_dir)
    if not current["enabled"]:
        return {"temperatureOffsetC": 0.0, "ratioOffset": 0.0}
    return {"temperatureOffsetC": current["temperatureOffsetC"],
            "ratioOffset": current["ratioOffset"]}


def describe(data_dir: pathlib.Path | None) -> str:
    """One line for a CLI or a panel."""
    now = active(data_dir)
    bits = []
    if now["temperatureOffsetC"]:
        bits.append(f"{now['temperatureOffsetC']:+g}°C")
    if now["ratioOffset"]:
        bits.append(f"{now['ratioOffset']:+g} on the ratio")
    if not bits:
        return "No standing preferences — recommendations come through unmodified."
    return "Every recommendation is shifted by " + " and ".join(bits) + "."

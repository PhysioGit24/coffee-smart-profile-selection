import json
import pathlib
from typing import Any

import jsonschema

SCHEMA_DIR = pathlib.Path(__file__).resolve().parent.parent.parent / "schema"

# Tighter safety bounds for pushing to the machine (profile.schema.json allows a wider
# range intentionally — see the note in that file).
TEMP_MIN = 85.0
TEMP_MAX = 98.0
PRESSURE_MAX = 12.0
FLOW_MAX = 10.0
DOSE_MIN = 5.0
DOSE_MAX = 40.0
WEIGHT_MAX = 150.0   # what a push may ask for


class BoundsError(ValueError):
    pass


def _load_schema(name: str) -> dict:
    return json.loads((SCHEMA_DIR / name).read_text())


_schemas: dict[str, dict] = {}


def _schema(name: str) -> dict:
    if name not in _schemas:
        _schemas[name] = _load_schema(name)
    return _schemas[name]


def validate_coffee(data: dict[str, Any]) -> None:
    jsonschema.validate(data, _schema("coffee.schema.json"))


def validate_profile(data: dict[str, Any]) -> None:
    jsonschema.validate(data, _schema("profile.schema.json"))


def validate_recommendation(data: dict[str, Any]) -> None:
    jsonschema.validate(data, _schema("recommendation.schema.json"))


def bounds_check(profile: dict[str, Any]) -> None:
    """Raise BoundsError if the profile has values outside safe machine ranges."""
    name = profile.get("name", "?")
    temp = profile.get("temperature")
    if temp is not None and not (TEMP_MIN <= temp <= TEMP_MAX):
        raise BoundsError(
            f"Profile '{name}' temperature {temp}°C is outside safe range "
            f"{TEMP_MIN}–{TEMP_MAX}°C"
        )
    for phase in profile.get("phases", []):
        target = phase.get("target", 0)
        ptype = phase.get("type")
        if ptype == "pressure" and target > PRESSURE_MAX:
            raise BoundsError(
                f"Profile '{name}' pressure phase target {target} bar exceeds "
                f"maximum {PRESSURE_MAX} bar"
            )
        if ptype == "flow" and target > FLOW_MAX:
            raise BoundsError(
                f"Profile '{name}' flow phase target {target} ml/s exceeds "
                f"maximum {FLOW_MAX} ml/s"
            )


def within(what: str, value: Any, low: float, high: float, unit: str,
            zero_is_unset: bool = False) -> None:
    """Raise unless `value` is a number from low to high. NaN is in no range."""
    if value is None:
        return
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise BoundsError(f"{what} is {value!r}, which isn't a number") from None
    if zero_is_unset and number == 0:
        return
    if not (low <= number <= high):
        raise BoundsError(f"{what} {number:g}{unit} is outside {low:g}–{high:g}{unit}")


def bounds_check_raw(body: dict[str, Any]) -> None:
    """The same limits, on the firmware JSON that actually goes to the machine.

    `bounds_check` reads our simplified copy, which leaves out where a ramp
    starts, the limit a phase runs under, per-phase temperatures and any phase
    marked skip. All of those are in the body, so all of them are checked here.

    Not limited here: a flow limit on a pressure phase (0 already means "none",
    so a high one commands nothing), per-phase stop conditions, which can only
    end a phase, and the target weight, which a push replaces (see
    `machine.check`) and a filter profile is right to set at 300 g.
    """
    name = body.get("name", "?")
    temp = body.get("waterTemperature")
    within(f"Profile '{name}' temperature", temp, TEMP_MIN, TEMP_MAX, "°C")
    within(f"Profile '{name}' dose", (body.get("recipe") or {}).get("coffeeIn"),
            DOSE_MIN, DOSE_MAX, "g", zero_is_unset=True)

    for i, phase in enumerate(body.get("phases") or [], start=1):
        what = f"Profile '{name}' phase {i}"
        kind = str(phase.get("type", "PRESSURE")).upper()
        if kind in ("PRESSURE", "0"):
            high, unit = PRESSURE_MAX, " bar"
        elif kind in ("FLOW", "1"):
            high, unit = FLOW_MAX, " ml/s"
            within(f"{what} pressure limit", phase.get("restriction"), 0, PRESSURE_MAX, " bar")
        else:
            raise BoundsError(f"{what} has type {phase.get('type')!r}, which isn't one we know")
        target = phase.get("target")
        if isinstance(target, dict):
            within(f"{what} start", target.get("start"), 0, high, unit)
            within(f"{what} target", target.get("end"), 0, high, unit)
        else:
            within(f"{what} target", target, 0, high, unit)
        within(f"{what} temperature", phase.get("waterTemperature"),
                TEMP_MIN, TEMP_MAX, "°C", zero_is_unset=True)

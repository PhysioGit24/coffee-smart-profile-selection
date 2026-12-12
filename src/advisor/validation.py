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

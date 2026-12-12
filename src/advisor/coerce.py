"""Small value-coercion helpers shared across modules."""

from typing import Any


def num(value: Any, default: float = 0.0) -> float:
    """``float(value)``, or ``default`` when it isn't numeric.

    Firmware status values arrive as strings, so this is used wherever a
    reading might be a string, None or junk.
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return default

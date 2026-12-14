"""Shared input-shaping: turn loose user input (CLI prompts or web form fields)
into a coffee dict for engine.recommend().

Kept separate from cli.py so the interactive prompt and the web server normalize
input identically — one source of truth for process matching, DD-MM date parsing,
altitude parsing, and id/slug construction.
"""

import re
from datetime import datetime

from advisor import clock

VALID_ROAST_LEVELS = ["light", "medium-light", "medium", "medium-dark", "dark"]
VALID_PROCESSES = ["washed", "natural", "honey", "anaerobic", "other"]


def match_process(raw: str) -> str | None:
    """Prefix-match loose process input: 'nat' → 'natural', 'wash' → 'washed'."""
    raw = (raw or "").strip().lower()
    if not raw:
        return None
    for p in VALID_PROCESSES:
        if p.startswith(raw) or raw.startswith(p):
            return p
    return None


def parse_roast_date(raw: str) -> str | None:
    """Parse a DD-MM (or DD/MM) roast date into an ISO date string.

    The year is inferred: current year, or the previous year if that date would
    be in the future. Returns None if the input is empty or unparseable.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    parts = re.split(r"[-/]", raw)
    if len(parts) != 2:
        return None
    try:
        dd, mm = int(parts[0]), int(parts[1])
        today = clock.now()
        candidate = datetime(today.year, mm, dd, tzinfo=clock.LOCAL)
        if candidate.date() > today.date():
            candidate = datetime(today.year - 1, mm, dd, tzinfo=clock.LOCAL)
        return candidate.strftime("%Y-%m-%d")
    except ValueError:
        return None


def parse_altitude(raw: str) -> dict | None:
    """Parse '1800' or '1500-1800' into {'min': .., 'max': ..}. None if unparseable."""
    raw = (raw or "").strip()
    if not raw:
        return None
    parts = re.split(r"[-–]", raw)
    try:
        if len(parts) == 2:
            return {"min": float(parts[0]), "max": float(parts[1])}
        v = float(parts[0])
        return {"min": v, "max": v}
    except ValueError:
        return None


def slugify(text: str) -> str:
    """Unicode-safe slug: lowercase, non-word runs → '-'. Empty for empty input.

    `\\w` is Unicode-aware in Python 3, so Hebrew/accented letters are preserved.
    """
    return re.sub(r"[^\w]+", "-", (text or "").lower()).strip("-")


def parse_percent(text) -> float | None:
    """A percentage typed into a form: "30", "30%", "" -> 30.0, 30.0, None."""
    raw = str(text or "").strip().rstrip("%").strip()
    if not raw:
        return None
    try:
        return max(0.0, min(100.0, float(raw)))
    except ValueError:
        return None


def build_coffee(
    *,
    roast_level: str,
    name: str = "",
    roaster: str = "",
    area: str = "",
    altitude: dict | None = None,
    variety: str = "",
    process: str | None = None,
    roast_date: str | None = None,
    notes: str = "",
    is_blend: bool = False,
    robusta_percent: float | None = None,
) -> dict:
    """Assemble a coffee dict from already-normalized parts.

    `roast_level` is required and must be one of VALID_ROAST_LEVELS.
    `altitude` is a {min,max} dict (or None); `roast_date` is an ISO string (or None);
    `process` is a canonical value (or None). Optional string fields are included only
    when non-empty. Raises ValueError on a missing/invalid roast level.
    """
    roast_level = (roast_level or "").strip().lower()
    if roast_level not in VALID_ROAST_LEVELS:
        raise ValueError(
            f"roastLevel is required and must be one of {', '.join(VALID_ROAST_LEVELS)}"
        )

    name = (name or "").strip()
    date_tag = roast_date or clock.date_tag()

    coffee: dict = {"roastLevel": roast_level, "id": f"{slugify(name) or 'coffee'}-{date_tag}"}

    if name:
        coffee["name"] = name
    if roaster and roaster.strip():
        coffee["roaster"] = roaster.strip()
    if area and area.strip():
        coffee["origin"] = {"region": area.strip()}
    if altitude:
        coffee["altitudeMeters"] = altitude
    if variety and variety.strip():
        coffee["variety"] = variety.strip()
    if process:
        coffee["process"] = process
    if roast_date:
        coffee["roastDate"] = roast_date
    if notes and notes.strip():
        coffee["flavorNotes"] = [n.strip() for n in notes.split(",") if n.strip()]
    # Both are written only when set, so an unstated bean behaves exactly as it
    # did before these existed.
    if is_blend:
        coffee["isBlend"] = True
    if robusta_percent:
        coffee["robustaPercent"] = max(0.0, min(100.0, float(robusta_percent)))

    return coffee


def is_plain_id(value) -> bool:
    """Can this name a file in its own folder, and nothing outside it?"""
    return (isinstance(value, str) and bool(value) and not value.startswith(".")
            and not set(value) & set("/\\\0"))


def safe_filename(name: str) -> str:
    """A profile or record name as a filesystem-safe ``.json`` filename."""
    return re.sub(r"[^\w\-. ]", "_", name).strip().replace(" ", "_") + ".json"

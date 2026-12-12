"""Profile library sync: stock (from machine) and community (from GitHub)."""

import json
import logging
import pathlib
import re
import subprocess
import tempfile
from typing import Any

import httpx

from advisor.validation import BoundsError, bounds_check, validate_profile

log = logging.getLogger(__name__)

# Curve/transition string mapping from firmware uppercase to schema values.
_CURVE_MAP = {
    "INSTANT": "instant",
    "LINEAR": "linear",
    "EASE_IN": "ease",
    "EASE_OUT": "ease",
    "EASE_IN_OUT": "ease",
    "EASE": "ease",
    # Legacy integer mappings (older firmware exports)
    0: "instant",
    1: "linear",
    2: "ease",
}

_PHASE_TYPE_MAP = {
    "PRESSURE": "pressure",
    "FLOW": "flow",
    # Legacy integer mappings
    0: "pressure",
    1: "flow",
}


def _norm_type(v: Any) -> str:
    if isinstance(v, str):
        return _PHASE_TYPE_MAP.get(v.upper(), "pressure")
    return _PHASE_TYPE_MAP.get(v, "pressure")


def _norm_curve(v: Any) -> str:
    if isinstance(v, str):
        return _CURVE_MAP.get(v.upper(), "linear")
    return _CURVE_MAP.get(v, "linear")


# The inverse of _CURVE_MAP / _PHASE_TYPE_MAP. "ease" round-trips as EASE_IN:
# the firmware has three ease curves and normalize_profile collapses all of them
# to one, so this picks the one the community profiles actually use.
_CURVE_OUT = {"instant": "INSTANT", "linear": "LINEAR", "ease": "EASE_IN"}
_PHASE_TYPE_OUT = {"pressure": "PRESSURE", "flow": "FLOW"}
_EXIT_OUT = {"pressure": "pressureAbove", "flow": "flowAbove", "weight": "weight"}

_EMPTY_STOPS = {
    "time": 0, "pressureAbove": 0, "pressureBelow": 0,
    "flowAbove": 0, "flowBelow": 0, "weight": 0, "waterPumpedInPhase": 0,
}


def denormalize_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Turn a schema-shaped profile back into firmware JSON, ready to POST.

    The inverse of `normalize_profile`, and the only reason a profile this
    project *generates* can be pushed at all: `machine.push_profile` sends the
    preserved firmware original, which a generated profile does not have. Making
    one here rather than adding a second push path means the generated profile
    goes through exactly the same bounds check, dry-run preview and explicit
    confirmation as every other profile — the safety-critical code has one
    caller shape, not two.

    Round-trips: `normalize_profile(denormalize_profile(p), p["source"]) == p`
    for anything this project produces.
    """
    phases = []
    for p in profile.get("phases", []):
        seconds = float(p.get("durationSeconds") or 0.0)
        transition = p.get("transition", "instant")
        stops = dict(_EMPTY_STOPS)
        stops["time"] = int(round(seconds * 1000))
        exit_cond = p.get("exitCondition") or {}
        key = _EXIT_OUT.get(exit_cond.get("type"))
        if key and exit_cond.get("value") is not None:
            stops[key] = float(exit_cond["value"])
        phases.append({
            "name": p.get("label", ""),
            "type": _PHASE_TYPE_OUT.get(p.get("type"), "PRESSURE"),
            "target": {
                "start": 0,
                "end": float(p.get("target", 0)),
                "curve": _CURVE_OUT.get(transition, "LINEAR"),
                # A ramp curve needs a duration to ramp over; an instant one
                # must not have any, or the firmware eases into it regardless.
                "time": 0 if transition == "instant" else int(round(seconds * 1000)),
            },
            "restriction": 0,
            "stopConditions": stops,
            "skip": False,
            "waterTemperature": 0,
        })

    return {
        "name": profile.get("name", "Generated"),
        "phases": phases,
        "globalStopConditions": {
            "time": 0,
            "weight": float(profile.get("targetWeightGrams") or 0),
            "waterPumped": 0,
        },
        "waterTemperature": float(profile.get("temperature", 93.0)),
        "recipe": {"coffeeIn": 0, "coffeeOut": 0, "ratio": 0},
    }


def normalize_profile(raw: dict[str, Any], source: str) -> dict[str, Any]:
    """Convert raw Gaggiuino firmware JSON to schema/profile.schema.json shape.

    Handles the current community branch format where:
      - temperature lives in 'waterTemperature'
      - phase target is an object {start, end, curve, time}
      - stop conditions live in phase['stopConditions'] with ms durations
    Also handles the older legacy format with scalar targets and integer enums.
    """
    # Temperature: current firmware uses 'waterTemperature', older used 'temperature'
    temp_raw = raw.get("waterTemperature") or raw.get("temperature", 93.0)
    temperature = float(temp_raw)

    phases = []
    for p in raw.get("phases", []):
        if p.get("skip", False):
            continue

        # target can be a scalar (legacy) or an object {start, end, curve, time}
        target_raw = p.get("target", 0)
        if isinstance(target_raw, dict):
            target_val = float(target_raw.get("end", 0))
            transition = _norm_curve(target_raw.get("curve", "LINEAR"))
            # target.time is the ramp duration in ms (0 = instant)
            ramp_ms = target_raw.get("time", 0)
        else:
            target_val = float(target_raw)
            transition = _norm_curve(p.get("transition", p.get("curve", "LINEAR")))
            ramp_ms = 0

        phase: dict[str, Any] = {
            "type": _norm_type(p.get("type", "PRESSURE")),
            "target": target_val,
            "transition": transition,
        }

        # Phase label
        label = p.get("name") or p.get("label")
        if label:
            phase["label"] = label

        # Duration: current firmware uses stopConditions.time (ms), legacy uses seconds/durationSeconds
        stop = p.get("stopConditions") or {}
        stop_ms = stop.get("time", 0) or p.get("seconds", 0) or p.get("durationSeconds", 0)
        if stop_ms and float(stop_ms) > 0:
            # Distinguish ms (>= 100 if in ms) from seconds by magnitude heuristic:
            # firmware community profiles use ms; if value looks like seconds already, keep it
            duration_s = float(stop_ms) / 1000 if float(stop_ms) >= 100 else float(stop_ms)
            phase["durationSeconds"] = round(duration_s, 1)

        # Exit conditions: pick the most specific non-zero stop condition
        exit_condition = None
        if isinstance(stop, dict):
            if stop.get("weight", 0) > 0:
                exit_condition = {"type": "weight", "value": float(stop["weight"])}
            elif stop.get("pressureAbove", 0) > 0:
                exit_condition = {"type": "pressure", "value": float(stop["pressureAbove"])}
            elif stop.get("flowAbove", 0) > 0:
                exit_condition = {"type": "flow", "value": float(stop["flowAbove"])}
        # Legacy exitTrigger / exitCondition fields
        if exit_condition is None:
            exit_raw = p.get("exitCondition") or p.get("exitTrigger")
            if isinstance(exit_raw, dict) and exit_raw.get("type", -1) != -1:
                _EXIT_TYPE = {0: "time", 1: "pressure", 2: "flow", 3: "weight"}
                ec_type = _EXIT_TYPE.get(exit_raw.get("type"), "time")
                ec_val = exit_raw.get("value")
                if ec_val is not None:
                    exit_condition = {"type": ec_type, "value": float(ec_val)}
        if exit_condition:
            phase["exitCondition"] = exit_condition

        phases.append(phase)

    normalized: dict[str, Any] = {
        "name": raw.get("name", "Unknown"),
        "temperature": temperature,
        "phases": phases,
        "source": source,
    }

    # Target weight from various field names
    global_stop = raw.get("globalStopConditions") or {}
    weight = (
        raw.get("targetWeightGrams")
        or raw.get("waterDose")
        or global_stop.get("weight")
    )
    if weight and float(weight) > 0:
        normalized["targetWeightGrams"] = float(weight)

    return normalized


def _safe_filename(name: str) -> str:
    return re.sub(r"[^\w\-. ]", "_", name).strip().replace(" ", "_") + ".json"


def _write_profile(
    profile: dict, dest_dir: pathlib.Path, source_label: str, raw: dict | None = None
) -> bool:
    """Validate, bounds-check, and write a profile. Returns True on success.

    When `raw` (the original firmware-format JSON) is given, it is also written to a
    parallel store data/profiles/_raw/<source>/<name>.json so the profile can later
    be pushed back to the machine faithfully (only its name overridden).
    """
    name = profile.get("name", "?")
    try:
        validate_profile(profile)
        bounds_check(profile)
    except Exception as exc:
        # First line only: jsonschema follows it with the whole schema.
        log.warning("Skipping %s profile '%s': %s", source_label, name, str(exc).split("\n")[0])
        return False
    fname = _safe_filename(name)
    (dest_dir / fname).write_text(json.dumps(profile, indent=2))
    if raw is not None:
        raw_dir = dest_dir.parent / "_raw" / source_label
        raw_dir.mkdir(parents=True, exist_ok=True)
        (raw_dir / fname).write_text(json.dumps(raw, ensure_ascii=False, indent=2))
    return True


def _fetch_stock_profiles(host: str) -> list[dict]:
    """Every profile on the machine, in full. Read-only: GETs only.

    `/api/profiles/all` returns summaries ({"id", "name", "selected"}); the
    profile bodies come one at a time from `/api/profile/<id>` — singular, and
    confirmed against firmware 15a737d, where the plural `/api/profiles/<id>`
    404s. If a body can't be fetched, the summary is kept so at least the name
    is known.
    """
    base = f"http://{host}"
    with httpx.Client(base_url=base, timeout=10) as client:
        resp = client.get("/api/profiles/all")
        resp.raise_for_status()
        data = resp.json()
        summaries = data if isinstance(data, list) else data.get("profiles", data.get("items", []))
        summaries = [p for p in summaries if isinstance(p, dict)]

        full: list[dict] = []
        for summary in summaries:
            pid = summary.get("id", summary.get("profileId"))
            if pid is None:
                continue
            try:
                r = client.get(f"/api/profile/{pid}")
                r.raise_for_status()
                body = r.json()
            except Exception as exc:
                log.info("Couldn't fetch profile %s in full (%s) — keeping the summary.", pid, exc)
                full.append(summary)
                continue
            if isinstance(body, list):
                body = next((b for b in body if isinstance(b, dict)), None)
            if isinstance(body, dict) and body.get("phases"):
                full.append(body)
            else:
                full.append(summary)
        log.info("Fetched %d stock profiles from %s", len(full), base)
        return full


def sync_stock(host: str, stock_dir: pathlib.Path) -> int:
    """Pull profiles from the live machine and write to stock_dir. Returns count saved."""
    stock_dir.mkdir(parents=True, exist_ok=True)
    raw_profiles: list[dict] = []

    try:
        from gaggiuino_api import GaggiuinoAPI  # type: ignore[import]
        api = GaggiuinoAPI(host=host)
        raw_profiles = api.get_profiles()
        log.info("Fetched %d stock profiles via gaggiuino_api", len(raw_profiles))
    except ImportError:
        # Firmware 15a737d has no GET /api/profile — that path is POST-only, for
        # import — which is why this quietly saved nothing and data/profiles/stock/
        # stayed empty. The list lives at /api/profiles/all and carries only
        # id/name/selected, so each full profile has to be fetched by id.
        raw_profiles = _fetch_stock_profiles(host)

    saved = 0
    for raw in raw_profiles:
        profile = normalize_profile(raw, "stock")
        raw_fw = {k: v for k, v in raw.items() if k not in ("id", "profileId")}
        if _write_profile(profile, stock_dir, "stock", raw=raw_fw):
            saved += 1
    return saved


def sync_community(community_dir: pathlib.Path) -> int:
    """Clone the community branch and normalize profiles into community_dir. Returns count saved."""
    community_dir.mkdir(parents=True, exist_ok=True)
    repo_url = "https://github.com/Zer0-bit/gaggiuino.git"
    saved = 0

    with tempfile.TemporaryDirectory(prefix="gaggiuino-community-") as tmp:
        tmp_path = pathlib.Path(tmp)
        log.info("Cloning community branch from %s ...", repo_url)
        subprocess.run(
            ["git", "clone", "--branch", "community", "--depth", "1", "--filter=blob:none",
             "--sparse", repo_url, str(tmp_path)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "sparse-checkout", "set", "profiles"],
            check=True,
            capture_output=True,
            cwd=tmp_path,
        )
        profiles_src = tmp_path / "profiles"
        if not profiles_src.exists():
            log.warning("No profiles/ directory found in community branch")
            return 0
        for json_file in sorted(profiles_src.glob("*.json")):
            try:
                raw = json.loads(json_file.read_text())
            except json.JSONDecodeError as exc:
                log.warning("Skipping malformed JSON %s: %s", json_file.name, exc)
                continue
            # Strip any internal firmware ID to avoid import collisions (see docs/data-sources.md)
            raw.pop("id", None)
            raw.pop("profileId", None)
            profile = normalize_profile(raw, "community")
            if _write_profile(profile, community_dir, "community", raw=raw):
                saved += 1

    return saved


# ── first start ─────────────────────────────────────────────────────────────────

COMMUNITY_RETRY_S = 300.0


def fill_missing(data_dir: pathlib.Path, machine_host: str | None,
                 skip_community: bool = False) -> dict[str, bool]:
    """Fetch whichever half of the library is empty, so a new install can
    recommend something without anyone running `recommend sync`.

    A half that has profiles in it is never touched: refreshing is still a
    deliberate act. `machine_host` is None while the machine is unreachable.
    Returns {"community": ready, "stock": ready}. Failures are logged, not
    raised; the caller tries again later.
    """
    ready = {}
    for source in ("community", "stock"):
        folder = data_dir / "profiles" / source
        if any(folder.glob("*.json")):
            ready[source] = True
            continue
        ready[source] = False
        if source == "community" and skip_community or source == "stock" and not machine_host:
            continue
        try:
            n = sync_community(folder) if source == "community" else sync_stock(machine_host, folder)
        except Exception as exc:
            log.warning("Couldn't fetch the %s profiles yet: %s", source, exc)
            continue
        log.info("First start: fetched %d %s profile(s).", n, source)
        # Even when none were usable: asking again would get the same answer.
        ready[source] = True
    return ready

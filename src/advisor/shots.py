"""Shot records + active-coffee state — plain JSON on disk.

Captured shots live in data/shots/<coffeeId>.json in the exact shape the engine's
Stage-0 history fast path already reads (`engine._load_latest_shot`): a top-level
{coffeeId, shots:[...]} where each shot carries timestamp/profileName/profileSource.
We add the actual brew trace and a few summary numbers on top. Shots recorded with
no active coffee land under the "_unassigned" id and can be reassigned later.
"""

import json
import logging
import pathlib
from typing import Any

from advisor import jsonfile
from advisor.coffee_input import is_plain_id

log = logging.getLogger(__name__)

UNASSIGNED = "_unassigned"


def _shots_dir(data_dir: pathlib.Path) -> pathlib.Path:
    d = data_dir / "shots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _shots_path(data_dir: pathlib.Path, coffee_id: str) -> pathlib.Path:
    if not is_plain_id(coffee_id):
        raise ValueError(f"'{coffee_id}' isn't a coffee id")
    return _shots_dir(data_dir) / f"{coffee_id}.json"


def _read_file(path: pathlib.Path) -> dict[str, Any]:
    """The file's record, or {} when there is none or it can't be understood."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _read_for_update(path: pathlib.Path) -> dict[str, Any]:
    """Like `_read_file`, for a caller about to write the answer back.

    A damaged file is moved aside first: treating it as empty would replace a
    coffee's whole history with one shot. A file that merely can't be read right
    now raises, for the same reason.
    """
    if not path.exists():
        return {}
    text = path.read_bytes()
    try:
        doc = json.loads(text)
        if isinstance(doc, dict) and isinstance(doc.get("shots", []), list):
            return doc
    except ValueError:
        pass
    n = 1
    while (aside := path.with_name(f"{path.name}.damaged-{n}")).exists():
        n += 1
    path.rename(aside)
    log.error("%s couldn't be read, so it was kept as %s and a new file started.",
              path.name, aside.name)
    return {}


def save_shot(data_dir: pathlib.Path, coffee_id: str | None, shot: dict[str, Any]) -> str:
    """Append a shot record to its coffee's file. Returns the coffee id it was filed under."""
    cid = coffee_id or UNASSIGNED
    path = _shots_path(data_dir, cid)
    with jsonfile.lock(path.parent):
        doc = _read_for_update(path)
        doc.setdefault("coffeeId", cid)
        doc.setdefault("shots", []).append(shot)
        jsonfile.write(path, doc)
    return cid


def list_shots(data_dir: pathlib.Path, coffee_id: str | None = None) -> list[dict[str, Any]]:
    """Return shot records. For one coffee, that coffee's shots; otherwise all shots
    across every file, each tagged with its coffeeId, newest first."""
    d = data_dir / "shots"
    if not d.exists():
        return []
    out: list[dict[str, Any]] = []
    files = [_shots_path(data_dir, coffee_id)] if coffee_id else sorted(d.glob("*.json"))
    for f in files:
        doc = _read_file(f)
        cid = doc.get("coffeeId", f.stem)
        for s in doc.get("shots", []):
            rec = dict(s)
            rec.setdefault("coffeeId", cid)
            out.append(rec)
    out.sort(key=lambda s: s.get("timestamp", ""), reverse=True)
    return out


_recent: tuple[Any, list[dict[str, Any]]] | None = None


def recent_summaries(data_dir: pathlib.Path, limit: int = 10) -> list[dict[str, Any]]:
    """The newest shots, summarised. Rereads the log only when a file changed:
    the page asks every two seconds and each shot carries its full trace."""
    global _recent
    stats = [(str(f), f.stat()) for f in sorted((data_dir / "shots").glob("*.json"))]
    key = (limit, str(data_dir), [(f, s.st_mtime_ns, s.st_size, s.st_ino) for f, s in stats])
    cached = _recent
    if cached is None or cached[0] != key:
        cached = _recent = (key, [shot_summary(s) for s in list_shots(data_dir)[:limit]])
    return cached[1]


def assign_shot(data_dir: pathlib.Path, timestamp: str, to_coffee_id: str) -> bool:
    """Move a shot (matched by timestamp) out of _unassigned onto a real coffee."""
    if not timestamp or not to_coffee_id:
        return False
    src = _shots_path(data_dir, UNASSIGNED)
    if to_coffee_id == UNASSIGNED:
        return False
    with jsonfile.lock(src.parent):
        doc = _read_file(src)
        shots = doc.get("shots", [])
        idx = next((i for i, s in enumerate(shots) if s.get("timestamp") == timestamp), None)
        if idx is None:
            return False
        shot = shots.pop(idx)
        shot["coffeeId"] = to_coffee_id
        # Saved in its new place before it leaves the old one, so a failure in
        # between leaves the shot twice rather than nowhere.
        save_shot(data_dir, to_coffee_id, shot)
        jsonfile.write(src, doc)
    return True


def annotate_shot(data_dir: pathlib.Path, timestamp: str, **fields: Any) -> dict[str, Any] | None:
    """Attach rating / notes / grindSetting / diagnosis to a stored shot.

    Searches every coffee's file, since the caller generally knows the timestamp
    but not which bean it was filed under. Returns the updated record, or None.
    """
    if not timestamp:
        return None
    d = data_dir / "shots"
    if not d.exists():
        return None
    with jsonfile.lock(d):
        for f in sorted(d.glob("*.json")):
            doc = _read_file(f)
            for shot in doc.get("shots", []):
                if shot.get("timestamp") != timestamp:
                    continue
                for key, value in fields.items():
                    if value is None:
                        shot.pop(key, None)   # explicit None clears
                    else:
                        shot[key] = value
                jsonfile.write(f, doc)
                out = dict(shot)
                out.setdefault("coffeeId", doc.get("coffeeId", f.stem))
                return out
    return None


# Flags that describe how a shot ended rather than something going wrong with
# it. `switchLeftOn` is here for records written before the capture layer
# started trimming dead tails: back then a left-on switch really did mean a
# damaged trace, and now it doesn't, so the flag must stop blocking without
# anyone having to edit files on disk.
_INFORMATIONAL_ANOMALIES = frozenset({"switchLeftOn"})


def blocking_anomalies(shot: dict[str, Any]) -> list[str]:
    """The flags that make this shot unfit to learn from.

    The single place that answers "is this record trustworthy?" — `diagnose`,
    the engine's Stage-0 fast path and `calibrate` all ask through here, so
    there is one definition rather than three copies of `shot["anomalies"]`
    that can drift apart.
    """
    return [a for a in (shot.get("anomalies") or []) if a not in _INFORMATIONAL_ANOMALIES]


def shot_summary(shot: dict[str, Any]) -> dict[str, Any]:
    """Compact view of a shot for lists/UI (no full trace arrays)."""
    return {
        "coffeeId": shot.get("coffeeId"),
        "timestamp": shot.get("timestamp"),
        "coffeeName": shot.get("coffeeName"),
        "profileName": shot.get("profileName"),
        "profileSource": shot.get("profileSource"),
        "durationSeconds": shot.get("durationSeconds"),
        "finalWeightGrams": shot.get("finalWeightGrams"),
        "peakPressureBar": shot.get("peakPressureBar"),
        "sampleRateHz": shot.get("sampleRateHz"),
        "targetTemperatureC": shot.get("targetTemperatureC"),
        "rating": shot.get("rating"),
        "notes": shot.get("notes"),
        "grindSetting": shot.get("grindSetting"),
        # What you weighed in the cup, when you weighed it — the machine's own
        # yield is predictive at best and absent at worst.
        "yieldGrams": shot.get("yieldGrams"),
        # Which feed each number came from ("ws" / "rest" / "waterPumped").
        "source": shot.get("source"),
        "diagnosis": shot.get("diagnosis"),
        # Why a shot looked wrong (truncated / overPressure) — the list is
        # where anyone will actually look for it.
        "anomalies": shot.get("anomalies") or [],
        # How it ended (switchOff / flowIdle / maxDuration) and how much flat
        # tail was cut before saving. Information, not a fault.
        "endedOn": shot.get("endedOn"),
        "trimmedSamples": shot.get("trimmedSamples"),
        # A measured roast reading, if one was linked to this shot. Set through
        # annotate_shot like every other added field, so the record layout is
        # untouched and an unlinked shot simply has None here.
        "roastReadingId": shot.get("roastReadingId"),
    }


# ── active coffee state ─────────────────────────────────────────────────────────


def _state_dir(data_dir: pathlib.Path) -> pathlib.Path:
    d = data_dir / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _state_path(data_dir: pathlib.Path) -> pathlib.Path:
    return _state_dir(data_dir) / "active_coffee.json"


def set_active_coffee(
    data_dir: pathlib.Path,
    coffee_id: str | None,
    coffee_name: str = "",
    profile_name: str = "",
    profile_source: str = "",
) -> dict[str, Any]:
    if coffee_id and not is_plain_id(coffee_id):
        raise ValueError(f"'{coffee_id}' isn't a coffee id")
    state = {
        "coffeeId": coffee_id or "",
        "coffeeName": coffee_name or "",
        "profileName": profile_name or "",
        "profileSource": profile_source or "",
    }
    jsonfile.write(_state_path(data_dir), state)
    return state


def get_active_coffee(data_dir: pathlib.Path) -> dict[str, Any] | None:
    path = data_dir / "state" / "active_coffee.json"
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text())
    except Exception:
        return None
    return state if is_plain_id(state.get("coffeeId")) else None


# ── machine address ─────────────────────────────────────────────────────────────
#
# `gaggiuino.local` is mDNS, and mDNS is not resolvable on every box (it needs
# avahi-daemon, or mdns4_minimal in nsswitch.conf), so the address has
# to be overridable without editing code or the launcher. Lives under
# data/state/, which is gitignored — a LAN address stays out of the repo.


def set_machine_host(data_dir: pathlib.Path, host: str) -> str:
    host = (host or "").strip()
    jsonfile.write(_state_dir(data_dir) / "machine.json", {"host": host})
    return host


def get_machine_host(data_dir: pathlib.Path) -> str | None:
    """The saved machine address, or None if none has been set."""
    path = data_dir / "state" / "machine.json"
    if not path.exists():
        return None
    try:
        return (json.loads(path.read_text()).get("host") or "").strip() or None
    except Exception:
        return None

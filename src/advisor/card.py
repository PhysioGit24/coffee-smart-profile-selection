"""Shots the machine saved to its own memory card. Read-only: GET and nothing else.

Firmware with a card in it keeps every shot, whether or not this app was
watching, so the card can fill in what live capture missed.

    GET /api/shots/latest  -> [{"lastShotId": 42}]
    GET /api/shots/<id>    -> {id, timestamp, duration, datapoints, profile}

`timestamp` is epoch seconds. `duration` and every datapoint are integers scaled
by ten. That shape is the one ALERTua/gaggiuino_api reads from firmware c929939
and newer, and the machine's own page on firmware 11a5ca1 reads the same fields
from the same address. No real shot has been imported yet: on 2026-12-12 the
machine counted 40 saved shots and answered 404 for every one of them, so nothing
here runs unless you ask for it.

The count is therefore not proof that the shots can be read, and scan() says so
instead of reporting an empty card.
"""

import pathlib
from datetime import datetime
from typing import Any

import httpx

from advisor import capture, clock, pour, shots

SOURCE = "memoryCard"
TIMEOUT_S = 10.0
# Deleted shots leave holes in the ids; this many in a row is the end.
MAX_GAP = 5
# Whether the card stamps a shot's start or its end isn't documented, and live
# capture stamps the end, so "the same shot" allows for either plus clock drift.
MATCH_SLACK_S = 60.0
# A machine that never got the time reports 1970. Such a shot can't be placed.
EARLIEST = datetime(2025, 1, 1, tzinfo=clock.LOCAL).timestamp()

_COLUMNS = {
    "t": "timeInShot", "pressure": "pressure", "flow": "pumpFlow",
    "temperature": "temperature", "weight": "shotWeight", "water": "waterPumped",
    "targetPressure": "targetPressure", "targetFlow": "targetPumpFlow",
}


class CardError(Exception):
    """The machine answered, but not with shot history."""


def _get(client: httpx.Client, host: str, path: str) -> Any:
    """The decoded answer, or None for a 404."""
    r = client.get(f"http://{host}/api/shots/{path}")
    if r.status_code == 404:
        return None
    r.raise_for_status()
    data = r.json()
    if isinstance(data, list):
        data = data[0] if data else None
    return data


def latest_id(client: httpx.Client, host: str) -> int:
    data = _get(client, host, "latest")
    if not isinstance(data, dict) or "lastShotId" not in data:
        raise CardError("this firmware has no shot history at /api/shots/latest")
    return int(data["lastShotId"])


def to_shot(raw: dict[str, Any]) -> dict[str, Any]:
    """A card shot in the shape live capture saves."""
    points = raw.get("datapoints") or {}
    trace = {name: [None if v is None else v / 10 for v in points.get(key) or []]
             for name, key in _COLUMNS.items()}
    t = trace["t"]
    poured = pour.find(t, trace["weight"])
    duration = float(raw["duration"]) / 10
    profile = raw.get("profile") or {}
    over = sum(b - a for a, b, p in zip(t, t[1:], trace["pressure"][1:])
               if p is not None and p > capture.OVER_PRESSURE_BAR)
    target = [v for v in points.get("targetTemperature") or [] if v]
    shot = {
        "timestamp": datetime.fromtimestamp(int(raw["timestamp"]), clock.LOCAL)
                             .isoformat(timespec="seconds"),
        "coffeeName": "",
        "profileName": profile.get("name") or None,
        "profileSource": "machine",
        "machineProfileId": profile.get("id"),
        "machineShotId": int(raw["id"]),
        "recordedBy": SOURCE,
        "durationSeconds": round(duration, 1),
        "finalWeightGrams": poured["yieldGrams"] if poured else None,
        "peakPressureBar": capture._ShotBuilder._peak(trace["pressure"]),
        "overPressureSeconds": round(over, 1),
        "sampleRateHz": round(len(t) / duration, 1) if duration > 0 and len(t) > 1 else None,
        "weightReported": poured is not None,
        "targetTemperatureC": target[-1] / 10 if target else None,
        "sampleCount": len(t),
        "source": {"weight": SOURCE, "flow": SOURCE},
        "trace": trace,
    }
    if over >= capture.OVER_PRESSURE_GRACE:
        shot["anomalies"] = ["overPressure"]
    return shot


def _epoch(shot: dict[str, Any]) -> float | None:
    try:
        return datetime.fromisoformat(shot["timestamp"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def match_recorded(
    card_shots: list[dict[str, Any]], recorded: list[dict[str, Any]]
) -> dict[int, dict[str, Any]]:
    """{index of a card shot: the record live capture already has of it}.

    One record answers for one card shot, closest pairs first. Two shots pulled
    a minute apart are both near the same record, and without that rule the one
    live capture missed would pass for recorded.
    """
    pairs = []
    for i, shot in enumerate(card_shots):
        at = _epoch(shot)
        for j, rec in enumerate(recorded):
            when = _epoch(rec)
            if at is None or when is None:
                continue
            slack = MATCH_SLACK_S + max(shot["durationSeconds"], rec.get("durationSeconds") or 0)
            if abs(when - at) <= slack:
                pairs.append((abs(when - at), i, j))
    out: dict[int, dict[str, Any]] = {}
    used: set[int] = set()
    for _, i, j in sorted(pairs):
        if i not in out and j not in used:
            out[i] = recorded[j]
            used.add(j)
    return out


def scan(host: str, data_dir: pathlib.Path, limit: int = 50) -> list[dict[str, Any]]:
    """The newest `limit` card shots, each {"id", "status", "shot", "recorded"}.

    status: "new", "have" (already recorded), "short" (a flush) or "undated".
    """
    found: list[dict[str, Any]] = []
    with httpx.Client(timeout=TIMEOUT_S) as client:
        newest = latest_id(client, host)
        shot_id, gap = newest, 0
        while shot_id > 0 and len(found) < limit and gap < MAX_GAP:
            raw = _get(client, host, str(shot_id))
            if raw is None:
                gap += 1
            else:
                gap = 0
                try:
                    shot = to_shot(raw)
                    status = "new"
                    if int(raw["timestamp"]) < EARLIEST:
                        status = "undated"
                    elif shot["durationSeconds"] < capture.MIN_SHOT_SECONDS:
                        status = "short"
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    raise CardError(f"shot {shot_id} isn't in the expected format ({exc!r})") from exc
                found.append({"id": shot_id, "status": status, "shot": shot, "recorded": None})
            shot_id -= 1
    if newest > 0 and not found:
        raise CardError(
            f"the machine counts {newest} saved shots but couldn't open the newest ones. "
            "Check the card is in and formatted as FAT32, then restart the machine")

    matches = match_recorded([f["shot"] for f in found], shots.list_shots(data_dir))
    for i, rec in matches.items():
        found[i]["recorded"] = rec
        if found[i]["status"] == "new":
            found[i]["status"] = "have"
    return found


def save_new(data_dir: pathlib.Path, found: list[dict[str, Any]]) -> int:
    """File the new ones, oldest first. They go in unassigned: the card doesn't
    know which bean was in the basket, and a guess would teach the wrong coffee."""
    new = [f["shot"] for f in reversed(found) if f["status"] == "new"]
    for shot in new:
        shots.save_shot(data_dir, None, shot)
    return len(new)

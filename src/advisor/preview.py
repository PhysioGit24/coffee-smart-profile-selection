"""What a profile would *command*, drawn as a curve, and the whole library
compared against one bean.

The honest boundary, and the reason this module is called preview rather than
simulate: it cannot tell you what the puck will do. Resistance, grind and
channelling are exactly what the rest of this tool refuses to guess at — see
`diagnose.py` on why elapsed time is not a substitute for a measurement. What it
can draw truthfully is what the machine will *try* to do, straight out of the
phase list.

That distinction is not pedantic, it is visible in the data. Blooming espresso's
first phase is `time: 20000` but also `pressureAbove: 7` and
`waterPumpedInPhase: 65`, so it ends on whichever arrives first, and its last
phase carries `time: 0`, meaning it runs until the shot's global stop. Phase
durations are ceilings, as `shape.py` has said all along. So the curve is drawn
to those ceilings and every early exit is marked, rather than implying a shot of
a known length.

Everything else here is assembly: `matching.score` already grades every profile
against a brew intent and hands back plain-English strengths and weaknesses,
`shape.summarize` already writes the one-line description, and
`machine.structural_key` already says when two entries pull the same shot — the
same relation the push path uses to decide whether to overwrite a profile or
version it. Grading uses `engine.recipe_for`, so the screen and the
recommendation are answering the same question about the bean.
"""

from typing import Any

from advisor import matching
from advisor import shape as shape_mod
from advisor import taste

# Only curved ramps need sampling. A hold is two points and a linear ramp is two
# points — drawing a straight line between them is exact, not an approximation —
# so points are spent only where the value actually bends. Sampling everything at
# a fixed rate made the payload for one bean 238KB of mostly redundant numbers.
EASE_SAMPLES = 8
# A phase with no time limit runs until the shot's global stop condition, which
# depends on the puck. Draw a short tail and say so instead of inventing a length.
OPEN_TAIL_SECONDS = 10.0
# Guard against a hand-edited profile with an absurd phase length.
MAX_CURVE_SECONDS = 300.0

_EXIT_LABELS = {
    "pressureAbove": ("bar", "pressure reaches"),
    "pressureBelow": ("bar", "pressure falls to"),
    "flowAbove": ("ml/s", "flow reaches"),
    "flowBelow": ("ml/s", "flow falls to"),
    "weight": ("g", "the cup reaches"),
    "waterPumpedInPhase": ("ml", "it has pumped"),
}


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _ease(fraction: float, curve: str) -> float:
    """Where a ramp has got to, `fraction` of the way through it."""
    f = max(0.0, min(1.0, fraction))
    curve = (curve or "LINEAR").upper()
    if curve == "INSTANT":
        return 1.0
    if curve == "EASE_IN":
        return f * f
    if curve == "EASE_OUT":
        return 1.0 - (1.0 - f) * (1.0 - f)
    return f


def _raw_phases(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Firmware phases as (kind, start, end, curve, ramp_s, hold_s, exits).

    The raw body is preferred over the normalized one because it keeps
    `target: {start, end, curve, time}` — normalization keeps only the end value
    (sync.normalize_profile), so a ramp drawn from it is a step.
    """
    out = []
    for p in raw.get("phases") or []:
        if p.get("skip"):
            continue
        target = p.get("target")
        if isinstance(target, dict):
            start, end = _num(target.get("start")), _num(target.get("end"))
            curve, ramp_s = target.get("curve", "LINEAR"), _num(target.get("time")) / 1000.0
        else:
            start, end, curve, ramp_s = _num(target), _num(target), "INSTANT", 0.0
        stop = p.get("stopConditions") or {}
        hold_s = _num(stop.get("time")) / 1000.0
        exits = [(k, _num(stop.get(k))) for k in _EXIT_LABELS if _num(stop.get(k)) > 0]
        out.append({
            "kind": "flow" if str(p.get("type", "")).upper() == "FLOW" else "pressure",
            "start": start, "end": end, "curve": curve,
            "ramp": ramp_s, "hold": hold_s, "exits": exits,
            "label": (p.get("name") or "").strip(),
        })
    return out


def _normalized_phases(profile: dict[str, Any]) -> list[dict[str, Any]]:
    """The same, from a normalized profile — the fallback when no _raw copy exists.

    Only the end value survives normalization, so each phase is drawn as ramping
    from wherever the previous one left off. Less faithful, never wrong about the
    values it does have.
    """
    out, previous = [], 0.0
    for p in profile.get("phases") or []:
        end = _num(p.get("target"))
        transition = str(p.get("transition", "linear")).upper()
        curve = {"INSTANT": "INSTANT", "EASE": "EASE_IN"}.get(transition, "LINEAR")
        hold = _num(p.get("durationSeconds"))
        cond = p.get("exitCondition") or {}
        exits = []
        if cond.get("type") in ("pressure", "flow", "weight") and _num(cond.get("value")) > 0:
            key = {"pressure": "pressureAbove", "flow": "flowAbove", "weight": "weight"}[cond["type"]]
            exits = [(key, _num(cond["value"]))]
        out.append({
            "kind": "flow" if p.get("type") == "flow" else "pressure",
            "start": previous, "end": end, "curve": curve,
            # Normalization folds the ramp into the phase duration, so treat the
            # whole phase as the ramp unless it is an instant step.
            "ramp": 0.0 if curve == "INSTANT" else hold,
            "hold": hold, "exits": exits, "label": (p.get("label") or "").strip(),
        })
        previous = end
    return out


def commanded_curve(raw: dict[str, Any] | None,
                    normalized: dict[str, Any] | None = None) -> dict[str, Any]:
    """The pressure and flow a profile commands over time.

    Returns the same trace shape a recorded shot uses — {"t", "pressure", "flow"}
    — so the app draws a profile and a real shot with one renderer, plus `exits`
    (the points where a phase may end early) and `openEnded` (the last phase runs
    until the shot's global stop).
    """
    phases = _raw_phases(raw) if raw else []
    if not phases and normalized:
        phases = _normalized_phases(normalized)

    t_vals: list[float] = []
    pressure: list[float | None] = []
    flow: list[float | None] = []
    exits: list[dict[str, Any]] = []
    open_ended = False

    now = 0.0
    for i, ph in enumerate(phases):
        length = ph["hold"]
        if length <= 0:
            # No time limit: this phase ends on its stop conditions, or on the
            # shot's. Draw enough of it to show the level it holds.
            length = OPEN_TAIL_SECONDS
            if i == len(phases) - 1:
                open_ended = True
        length = min(length, MAX_CURVE_SECONDS)
        ramp = min(ph["ramp"], length)

        def emit(offset: float, value: float) -> None:
            t_vals.append(round(now + offset, 2))
            pressure.append(round(value, 3) if ph["kind"] == "pressure" else None)
            flow.append(round(value, 3) if ph["kind"] == "flow" else None)

        curve = str(ph["curve"]).upper()
        if ramp <= 0 or curve == "INSTANT" or ph["start"] == ph["end"]:
            emit(0.0, ph["end"])                       # a step, then hold
        elif curve == "LINEAR":
            emit(0.0, ph["start"])                     # a straight line needs
            emit(ramp, ph["end"])                      # only its two ends
        else:
            for k in range(EASE_SAMPLES + 1):          # an ease has to be drawn
                f = k / EASE_SAMPLES
                emit(ramp * f, ph["start"] + (ph["end"] - ph["start"]) * _ease(f, curve))
        if length > ramp:
            emit(length, ph["end"])                    # hold to the end of the phase

        for key, value in ph["exits"]:
            unit, verb = _EXIT_LABELS[key]
            exits.append({
                "seconds": round(now + length, 2),
                "atSeconds": round(now, 2),
                "kind": key,
                "value": value,
                "text": f"may end early once {verb} {value:g}{unit}",
            })
        now += length
        if now >= MAX_CURVE_SECONDS:
            break

    return {
        "t": t_vals,
        "pressure": pressure,
        "flow": flow,
        "exits": exits,
        "openEnded": open_ended,
        "totalSeconds": round(now, 1),
        "phaseCount": len(phases),
    }


# ── the whole library, against one bean ─────────────────────────────────────────


def _shot_history(data_dir, coffee_id: str | None, profiles: list[dict[str, Any]]) -> dict[str, list]:
    """Logged shots per profile, matched by the *shape* they ran, not the name.

    A pushed profile is renamed to the bean, so a shot records
    "yirgecshef · Olle" rather than "Londinium" and a name match would find
    nothing. Resolving the shot's profile and comparing `machine.structural_key`
    attaches it to whichever library entry pulls the same shot — which is what
    the name was standing in for.
    """
    from advisor import machine, shots as shots_mod

    if data_dir is None or not coffee_id:
        return {}

    # Names, not profiles: a profile in both libraries appears twice, and
    # counting its shots twice would inflate the history on its card.
    by_key: dict[str, set[str]] = {}
    for profile in profiles:
        by_key.setdefault(machine.structural_key(profile), set()).add(profile.get("name", ""))

    out: dict[str, list] = {}
    for shot in shots_mod.list_shots(data_dir, coffee_id):
        if shots_mod.blocking_anomalies(shot):
            continue
        ran = machine.resolve_profile(data_dir, shot.get("profileSource") or "",
                                      shot.get("profileName") or "")
        if not ran:
            continue
        for name in by_key.get(machine.structural_key(ran), set()):
            out.setdefault(name, []).append(shot)
    return out


def _history_summary(shots_for_profile: list[dict[str, Any]]) -> dict[str, Any] | None:
    """What actually happened, for the card. Newest shot, plus a count."""
    if not shots_for_profile:
        return None
    latest = shots_for_profile[0]          # list_shots returns newest first
    rated = [s["rating"] for s in shots_for_profile
             if isinstance(s.get("rating"), (int, float))]
    return {
        "shots": len(shots_for_profile),
        "durationSeconds": latest.get("durationSeconds"),
        "yieldGrams": latest.get("yieldGrams") or latest.get("finalWeightGrams"),
        "rating": latest.get("rating"),
        "bestRating": max(rated) if rated else None,
        "timestamp": latest.get("timestamp"),
    }


def compare(coffee: dict[str, Any], profiles: list[dict[str, Any]], data_dir=None,
            intent: dict[str, Any] | None = None,
            raw_lookup=None, reference: str | None = None) -> dict[str, Any]:
    """Every profile in the library, graded against one bean.

    Unlike `matching.rank`, excluded profiles are kept — on a comparison screen
    "why is this one not an option" is worth as much as the ranking. Exact clones
    are folded into one card naming both libraries, because the library carries
    several (Blooming espresso and IUIUIU Classic are each in stock *and*
    community with identical phases) and listing them twice is noise.
    """
    from advisor import engine, machine

    if intent is None:
        # The same target the recommendation is built from — see engine.recipe_for.
        intent = engine.recipe_for(coffee, data_dir)["intent"]

    history = _shot_history(data_dir, coffee.get("id"), profiles)

    cards: list[dict[str, Any]] = []
    for profile in profiles:
        profile_shape = shape_mod.describe(profile)
        graded = matching.score(profile_shape, intent)
        name = profile.get("name", "?")
        key = machine.structural_key(profile)
        raw = raw_lookup(profile) if raw_lookup else None

        card = {
            "name": name,
            "sources": [profile_shape["source"]],
            "score": graded["score"],
            "excluded": graded["excluded"],
            "exclusionReason": graded["exclusionReason"],
            "strengths": graded["strengths"],
            "weaknesses": graded["weaknesses"],
            "summary": shape_mod.summarize(profile_shape),
            "shape": profile_shape,          # dropped before the response; see below
            "structuralKey": key,
            "measures": {k: profile_shape[k] for k in (
                "bloomSeconds", "gentleStartSeconds", "peakPressureBar", "declineBar",
                "totalSeconds", "responsiveExits", "authoredYieldGrams")},
            "curve": commanded_curve(raw, profile),
            "history": _history_summary(history.get(name, [])),
        }

        # The same profile in both libraries is one profile, not two options.
        same_name = next((c for c in cards if c["name"] == name), None)
        if same_name is not None:
            for source in card["sources"]:
                if source not in same_name["sources"]:
                    same_name["sources"].append(source)
            if card["history"] and not same_name["history"]:
                same_name["history"] = card["history"]
            continue

        # A *differently named* profile that pulls the same shot is not merged
        # away — you pushed it under that name on purpose, and hiding it would
        # lose that. It is cross-referenced instead, which is the useful half:
        # "yirgecshef · Olle" is Londinium's shape, and knowing that explains why
        # the two score alike and share a shot history.
        # Identity is `structural_key` — the phases and nothing else. Comparing
        # the description instead would have missed this pair: the pushed profile
        # and Londinium have byte-identical phases and differ only in the yield
        # and temperature baked in at push time, which are settings, not the shot.
        twin = next((c for c in cards
                     if not c["excluded"] and not card["excluded"]
                     and c["structuralKey"] == key), None)
        if twin is not None:
            card["sameShotAs"] = twin["name"]
            twin.setdefault("alsoKnownAs", []).append(name)
        cards.append(card)

    cards.sort(key=lambda c: (c["excluded"], -c["score"], c["name"]))

    # The whole point of a comparison is "what would this taste like instead?",
    # which is only answerable against something. Everything is described
    # relative to one profile — the best fit by default, or whichever one you are
    # actually brewing.
    usable = [c for c in cards if not c["excluded"]]
    base = next((c for c in usable if c["name"] == reference), None) or (usable[0] if usable else None)
    if base is not None:
        for card in cards:
            if card["excluded"] or card["name"] == base["name"]:
                continue
            card["taste"] = {
                "summary": taste.summary(card["shape"], base["shape"], base["name"]),
                "differences": taste.differences(card["shape"], base["shape"]),
                "forgiveness": taste.forgiveness(card["shape"], base["shape"]),
            }
        base["taste"] = {"summary": "", "differences": [], "forgiveness": None, "isReference": True}

    for card in cards:
        # Internal handles: the browser gets `measures` and `summary` instead.
        card.pop("structuralKey", None)
        card.pop("shape", None)
    return {
        "intent": intent,
        "cards": cards,
        "reference": base["name"] if base else None,
    }

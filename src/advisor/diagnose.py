"""Phase 2 — read a captured shot and say what to change next.

Input: a shot record from `capture.py` plus the profile it ran on. Output: one
primary change (usually the grinder), the evidence for it, and an optional
secondary. Deterministic rules, no learned model — per CLAUDE.md the GP loop is
a separate project that would *consume* this history, not live here.

Two constraints shape everything below.

**There is no flow sensor.** Firmware 15a737d reports pressure, temperature and
weight only, while every heuristic in docs/domain-knowledge.md is written in
terms of flow. But predictive weight is itself the firmware's estimate derived
from pump flow, so `dW/dt` reconstructs the flow curve in g/s — directly
comparable to the ml/s a profile commands, since 1 ml of water ≈ 1 g.

**A curve cannot taste anything.** Pressure and weight say how a shot *flowed*,
never how it *tasted*, and the two diverge exactly where it matters: a slow shot
that tastes sour is channeling, a slow shot that tastes bitter is too fine.
Identical traces, opposite advice. So taste words are mined from the shot's
notes; with none, the diagnosis stays on flow and says so rather than guessing.

Thresholds are named constants with the reasoning attached. There is very little
real trace data yet, so expect to tune them — the tests pin behaviour against
synthetic traces, not these numbers.
"""

import re
from typing import Any

from advisor import pour
from advisor import shape as shape_mod
from advisor import shots as shots_mod

# Weight at which we call it "first drop". Predictive weight jitters around zero
# before anything reaches the cup.
FIRST_DROP_GRAMS = 0.5
# Fast/slow is judged on FLOW against what the profile commands, not on total
# time. A profile's phase durations are ceilings, not expectations — Blooming
# espresso's sum to 55s but its first phase exits on pressure and its soak exits
# on weight, so a healthy shot finishes in half that. Judging on the sum called
# every good shot "fast".
FLOW_FAST = 1.5               # x commanded: water is running through
FLOW_UNDERSHOOT = 0.6         # x commanded: the puck is choking it
# Fallback envelope for pressure-controlled profiles that command no flow.
FALLBACK_FAST_SECONDS = 20.0
FALLBACK_SLOW_SECONDS = 45.0
# Pressure never getting this close to the programmed peak means water is running
# straight through.
PRESSURE_SHORTFALL_BAR = 2.0
# Channeling: a flow spike against its own local trend while pressure sags.
CHANNEL_FLOW_SPIKE = 1.6      # x the running median
CHANNEL_PRESSURE_SAG = 0.8    # bar below the running median
# Per Cameron et al. 2020 (docs/research-sources.md) extraction yield vs grind
# has a peak — past it, finer grinds channel and extract *less*. Stop advising
# "finer" once it has clearly been tried this many times without working.
MAX_CONSECUTIVE_FINER = 2

# The four numbers above are the ones with the least evidence behind them, and
# `calibrate` can narrow them using shots you have actually rated. Everything
# here keeps working with no data_dir and no shot log — that path returns
# exactly these constants.
def thresholds(data_dir=None) -> dict[str, float]:
    """The fast/slow thresholds to judge a shot by: yours if known, else ours."""
    shipped = {
        "FALLBACK_FAST_SECONDS": FALLBACK_FAST_SECONDS,
        "FALLBACK_SLOW_SECONDS": FALLBACK_SLOW_SECONDS,
        "FLOW_FAST": FLOW_FAST,
        "FLOW_UNDERSHOOT": FLOW_UNDERSHOOT,
    }
    if data_dir is None:
        return shipped
    from advisor import calibrate     # imported here: calibrate reads summarize()

    try:
        return calibrate.diagnose_thresholds(data_dir)
    except Exception:
        return shipped


# Taste words, mined from free-text notes. Whole words, give or take an ending
# ("sourness", "thinner"), so "nothing" isn't thin and "started" isn't tart.
# Deliberately small: these are the words that change which way the grinder moves.
_TASTE_HINTS: dict[str, tuple[str, ...]] = {
    "sour": ("sour", "acidic", "sharp", "tart", "lemony", "vinegar", "vinegary", "salty",
             "under[- ]?extract"),
    "bitter": ("bitter", "ashy", "burnt", "harsh", "over[- ]?extract",
               "bittersweet", "bitter-sweet"),
    # Astringency is a *tactile* drying, not a taste, and it comes from
    # polyphenols, excess fines and stale lipids rather than from too much
    # extraction. It used to live in "bitter", which sent an on-time astringent
    # shot to recipe_cooler; the correction is usually coarser and fresher.
    "astringent": ("astringent", "drying", "mouth-drying", "dry finish", "chalky"),
    "thin": ("thin", "watery", "weak", "hollow", "empty"),
    # Neither of the next two is an extraction fault, so both *stop* advice
    # rather than redirecting it. Flat/dull is water alkalinity buffering the
    # acids, or a baked roast; papery is oxidised coffee. No grind move reaches
    # either.
    "flat": ("flat", "dull", "baked", "muted", "lifeless"),
    "stale": ("papery", "cardboard", "stale", "faded", "oxidised", "oxidized"),
    "good": ("balanced", "sweet", "great", "lovely", "delicious", "spot on", "perfect"),
}


_ENDING = r"(?:ness|ish|er|est|ed|ion|ly|y|ner|ter)?"
_FILLER = r"(?:(?:so|too|very|really|that|as|overly|particularly|any|at all|a|bit|the|quite|all)\s+)*"
# "not bitter", "wasn't too sour", "no bitterness", and the second half of
# "not sour or bitter". Not "not sour but bitter", which does mean bitter.
_NEGATED = (r"(?:(?:\b(?:not|no|never|without|nor|neither|hardly|cannot|isnt|wasnt|doesnt|didnt)|\w+n['’]t)\s+" + _FILLER
            + r"(?:\w+\s+(?:or|nor)\s+" + _FILLER + r")?)?")
_TASTE_RES = {label: re.compile(rf"({_NEGATED})\b(?:{'|'.join(words)}){_ENDING}\b")
              for label, words in _TASTE_HINTS.items()}


def _nums(seq) -> list[float]:
    return [v for v in (seq or []) if isinstance(v, (int, float))]


def _days_off_roast(coffee: dict[str, Any]) -> int | None:
    """Days between the bag's roast date and today, or None if it isn't known."""
    from datetime import date

    from advisor import clock

    raw = (coffee or {}).get("roastDate")
    if not raw:
        return None
    try:
        return (clock.today() - date.fromisoformat(str(raw))).days
    except ValueError:
        return None


def taste_from_notes(notes: str | None) -> set[str]:
    """Taste descriptors found in free text. Empty set means 'no taste signal'."""
    if not notes:
        return set()
    text = re.sub(r"\s+", " ", str(notes).lower())
    return {label for label, pattern in _TASTE_RES.items()
            if any(not m.group(1) for m in pattern.finditer(text))}


def derive_flow(trace: dict[str, Any], smooth: int = 5) -> list[float | None]:
    """Reconstruct output flow (g/s) by differentiating the weight curve.

    The firmware sends no flow, but its predictive weight is derived from pump
    flow, so this recovers it. Differentiating amplifies noise, hence the
    centred moving average — and hence why sample rate matters so much.
    """
    t = trace.get("t") or []
    w = trace.get("weight") or []
    if len(t) < 2 or len(w) != len(t):
        return []

    raw: list[float | None] = [None]
    for i in range(1, len(t)):
        dt = t[i] - t[i - 1]
        if dt <= 0 or w[i] is None or w[i - 1] is None:
            raw.append(None)
        else:
            raw.append(max(0.0, (w[i] - w[i - 1]) / dt))  # weight never truly falls

    if smooth <= 1:
        return raw
    out: list[float | None] = []
    half = smooth // 2
    for i in range(len(raw)):
        window = _nums(raw[max(0, i - half): i + half + 1])
        out.append(sum(window) / len(window) if window else None)
    return out


def _commanded_flow(profile: dict[str, Any] | None) -> float | None:
    """The flow rate the profile asks for during extraction, in ml/s, or None
    when the body of the shot is pressure-controlled and flow is an outcome
    rather than an instruction.

    Taking "the last flow phase" is not enough, and got this wrong on the first
    real shot it saw. "yirgecshef · Olle" opens with a 9 ml/s fill, blooms, then
    runs the whole extraction on pressure (9 bar easing to 3). The old rule read
    that 9 ml/s fill as the commanded flow and judged a perfectly normal 1.2 g/s
    extraction as "it choked" — comparing water going in during preinfusion
    against coffee coming out during extraction.

    So: skip everything up to and including the last bloom, then look at the last
    phase that controls anything. Flow-controlled means there is a commanded
    flow; pressure-controlled means there isn't one, and the verdict falls back
    to timing, which is honest.
    """
    if not profile:
        return None
    phases = profile.get("phases") or []

    def target(p) -> float:
        try:
            return float(p.get("target") or 0)
        except (TypeError, ValueError):
            return 0.0

    # A bloom is a flow phase commanding (almost) nothing — the pump is off.
    last_bloom = max(
        (i for i, p in enumerate(phases) if p.get("type") == "flow" and target(p) <= 0.3),
        default=-1,
    )
    body = [p for p in phases[last_bloom + 1:] if p.get("type") in ("flow", "pressure")]
    if not body or body[-1].get("type") != "flow":
        return None
    return target(body[-1]) or None


def summarize(shot: dict[str, Any], profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """The measurable facts of one shot, before any judgement."""
    trace = pour.clean_trace(shot.get("trace") or {})
    t = trace.get("t") or []
    weight = trace.get("weight") or []
    pressure = trace.get("pressure") or []

    first_drop = None
    for i, w in enumerate(weight):
        if isinstance(w, (int, float)) and w >= FIRST_DROP_GRAMS:
            first_drop = t[i] if i < len(t) else None
            break

    duration = shot.get("durationSeconds") or (t[-1] - t[0] if len(t) > 1 else 0.0)
    # A yield you typed off the drip-tray scale beats anything predictive, and on
    # this machine it is often the only yield there is.
    yield_g = (shot.get("yieldGrams")
               or shot.get("finalWeightGrams")
               or (max(_nums(weight)) if _nums(weight) else 0.0))
    extraction = (duration - first_drop) if first_drop is not None else None

    flow = derive_flow(trace)
    flow_vals = _nums(flow)
    # Average over the extraction only — preinfusion drags a whole-shot mean down.
    avg_flow = (yield_g / extraction) if (extraction and extraction > 0 and yield_g) else None

    programmed = shape_mod.describe(profile) if profile else None

    return {
        "durationSeconds": round(duration, 1),
        "firstDropSeconds": round(first_drop, 1) if first_drop is not None else None,
        "extractionSeconds": round(extraction, 1) if extraction else None,
        "yieldGrams": round(yield_g, 1) if yield_g else 0.0,
        "avgFlowGs": round(avg_flow, 2) if avg_flow else None,
        "peakFlowGs": round(max(flow_vals), 2) if flow_vals else None,
        "peakPressureBar": shot.get("peakPressureBar")
        or (round(max(_nums(pressure)), 2) if _nums(pressure) else None),
        "sampleRateHz": shot.get("sampleRateHz"),
        "weightReported": bool(yield_g and yield_g > FIRST_DROP_GRAMS),
        "channeling": _detect_channeling(flow, pressure),
        "commandedFlowMlS": _commanded_flow(profile),
        "programmedPeakBar": programmed["peakPressureBar"] if programmed else None,
        "programmedSeconds": programmed["totalSeconds"] if programmed else None,
        "authoredYieldGrams": programmed["authoredYieldGrams"] if programmed else None,
    }


def _detect_channeling(flow: list[float | None], pressure: list[Any]) -> bool:
    """A flow spike against its own trend while pressure sags at the same moment.

    Water finding a crack runs faster *and* drops the bed's resistance, so the
    two move opposite ways together. Either alone is normal profile behaviour.
    """
    fv, pv = flow or [], pressure or []
    n = min(len(fv), len(pv))
    if n < 12:
        return False
    for i in range(6, n):
        f_hist = _nums(fv[max(0, i - 8): i])
        p_hist = _nums(pv[max(0, i - 8): i])
        if len(f_hist) < 4 or len(p_hist) < 4:
            continue
        f_med = sorted(f_hist)[len(f_hist) // 2]
        p_med = sorted(p_hist)[len(p_hist) // 2]
        f_now, p_now = fv[i], pv[i]
        if f_now is None or not isinstance(p_now, (int, float)) or f_med <= 0.2:
            continue
        if f_now > f_med * CHANNEL_FLOW_SPIKE and p_now < p_med - CHANNEL_PRESSURE_SAG:
            return True
    return False


def _finer_streak(history: list[dict[str, Any]]) -> int:
    """How many recent shots in a row were already told to go finer."""
    streak = 0
    for shot in history:
        verdict = (shot.get("diagnosis") or {}).get("change")
        if verdict == "grind_finer":
            streak += 1
        elif verdict:
            break
    return streak


def diagnose(
    shot: dict[str, Any],
    profile: dict[str, Any] | None = None,
    target_yield_grams: float | None = None,
    history: list[dict[str, Any]] | None = None,
    coffee: dict[str, Any] | None = None,
    data_dir=None,
) -> dict[str, Any]:
    """One primary change, its evidence, and an optional secondary.

    Deliberately names a single change. Dialling in is sequential: alter three
    things at once and the next shot can't tell you which one mattered.

    `coffee` is the bean record, when the caller has it. It is only ever used to
    qualify a verdict — a blend cannot be evenly extracted by any one profile,
    and a bag two months old explains an astringency the grinder can't fix.
    """
    facts = summarize(shot, profile)
    taste = taste_from_notes(shot.get("notes"))
    history = history or []
    coffee = coffee or {}
    target = target_yield_grams or facts["authoredYieldGrams"]
    days = _days_off_roast(coffee)
    th = thresholds(data_dir)

    def result(change, headline, evidence, secondary=None, confidence="medium"):
        out = {
            "change": change,
            "headline": headline,
            "evidence": evidence,
            "secondary": secondary,
            "confidence": confidence,
            "facts": facts,
            "taste": sorted(taste),
        }
        # Concrete parameters, but ONLY where the app can actually act. A grind
        # change is something you do at the grinder — offering a push button for
        # it would be theatre, and would invite pushing when the real fix is
        # mechanical. See _suggested_params.
        suggested = _suggested_params(change, shot, facts)
        if suggested:
            out["suggested"] = suggested
        return out

    blocking = shots_mod.blocking_anomalies(shot)
    if blocking:
        return result(
            None,
            "This shot was flagged, so there's nothing reliable to learn from it.",
            [f"Capture flagged it: {', '.join(blocking)}."],
            confidence="low",
        )

    if not facts["weightReported"]:
        return result(
            None,
            "No weight was recorded, so the shot can't be diagnosed.",
            ["Predictive weight never rose above "
             f"{FIRST_DROP_GRAMS:g}g — nothing reached the cup, or the puck was blocked."],
            confidence="low",
        )

    # Beans that are simply finished. Nothing downstream of the roaster reaches
    # this, so it stops rather than sending you to the grinder.
    if "stale" in taste:
        ev = ["Papery or cardboard notes are oxidised coffee, not an extraction fault."]
        if days is not None:
            ev.append(f"This bag is {days} days off roast.")
        return result(
            None,
            "That's the beans, not the shot — no grind change will bring them back.",
            ev,
            secondary="Grinding a little finer and brewing hotter claws some of it back, "
                      "but the ceiling is the bag.",
            confidence="medium",
        )

    # Channeling first: it mimics both "too fine" and "too coarse" depending on
    # where you look, and no grind change fixes it. domain-knowledge.md is
    # explicit that this must not produce a grind recommendation.
    #
    # Sour *and* bitter together is the strongest taste-only signature there is:
    # part of the puck over-extracted while the rest under-extracted, which is
    # what uneven flow does. It matters because the grinder cannot fix it in
    # either direction — finer cures the sour and worsens the bitter, coarser
    # does the reverse — so a shot tasting both used to fall through to the
    # on-time branch and get told to raise the temperature.
    split = {"sour", "bitter"} <= taste
    if facts["channeling"] or split or ("sour" in taste and _is_slow(facts, target, th)):
        if facts["channeling"]:
            why = "flow spiked while pressure sagged at the same moment"
        elif split:
            why = ("it tasted sour and bitter at once — one part of the puck over-extracted "
                   "while the rest barely extracted at all")
        else:
            why = ("it ran slow but still tasted sour, which is the signature of water "
                   "finding a channel rather than a grind that's too fine")
        ev = [f"Mid-shot {why}." if facts["channeling"] else f"This shot: {why}.",
              "Water found a path through the puck instead of soaking it evenly — "
              "grinding finer usually makes that worse."]
        # A blend of differing densities cannot be evenly extracted by any single
        # profile, so the same split can be the bag rather than your puck prep.
        if split and coffee.get("isBlend"):
            ev.append(
                "This is a blend, though: components of different density and roast dial in "
                "at different grinds, so some of that split may be the bag rather than the puck."
            )
        return result(
            "distribution",
            "Fix distribution before touching the grinder.",
            ev,
            secondary="Redistribute (WDT), level, and tamp flat. Keep the grind where it is.",
            confidence="high" if facts["channeling"] else "medium",
        )

    fast, slow = _is_fast(facts, target, th), _is_slow(facts, target, th)

    if fast:
        streak = _finer_streak(history)
        if streak >= MAX_CONSECUTIVE_FINER:
            return result(
                "dose_or_prep",
                f"Stop going finer — that's {streak} shots in a row and it isn't working.",
                [_timing_line(facts, target),
                 "Past a point, finer grinds channel and extract less rather than more "
                 "(Cameron et al. 2020), so more of the same will keep failing."],
                secondary="Try a gram more dose, or focus on distribution and tamp.",
                confidence="high",
            )
        ev = [_timing_line(facts, target)]
        if facts["programmedPeakBar"] and facts["peakPressureBar"] and \
                facts["peakPressureBar"] < facts["programmedPeakBar"] - PRESSURE_SHORTFALL_BAR:
            ev.append(f"Pressure only reached {facts['peakPressureBar']:g} bar against the "
                      f"profile's {facts['programmedPeakBar']:g} — the puck barely resisted.")
        if "sour" in taste:
            ev.append("Sour on a fast shot is under-extraction, which agrees with the timing.")
        return result("grind_finer", "Grind one step finer.", ev,
                      secondary=None, confidence="high" if "sour" in taste else "medium")

    if slow:
        ev = [_timing_line(facts, target)]
        if facts["commandedFlowMlS"] and facts["avgFlowGs"] and \
                facts["avgFlowGs"] < facts["commandedFlowMlS"] * th["FLOW_UNDERSHOOT"]:
            ev.append(f"Flow averaged {facts['avgFlowGs']:g} g/s against the "
                      f"{facts['commandedFlowMlS']:g} ml/s the profile asks for — it choked.")
        if "bitter" in taste:
            ev.append("Bitter on a slow shot is over-extraction, which agrees with the timing.")
        return result("grind_coarser", "Grind one step coarser.", ev,
                      confidence="high" if "bitter" in taste else "medium")

    # On time and on yield: the grinder isn't the lever any more.

    # Astringency is the exception to that, and the reason it has its own bucket.
    # It is a drying mouthfeel from polyphenols and excess fines, not an
    # over-extracted taste, so the fix runs the opposite way to bitterness:
    # coarser (fewer fines) and fresher, never cooler.
    if "astringent" in taste:
        ev = [_timing_line(facts, target),
              "Astringency is a drying mouthfeel rather than a taste — it comes from fines "
              "and oxidised lipids, so dropping the temperature won't touch it."]
        if days is not None and days > 45:
            ev.append(f"At {days} days off roast, some of this is the bag rather than the grind.")
        return result(
            "grind_coarser",
            "Coarser, not cooler — that's astringency, not bitterness.",
            ev,
            secondary="Fewer fines is the goal: coarsen a step and check the grinder isn't "
                      "producing dust at this setting.",
        )

    # Flat/dull with nothing else wrong is not extraction at all. Saying so is
    # more useful than sending you round the grinder again.
    if "flat" in taste and not (taste & {"sour", "bitter", "thin"}):
        return result(
            None,
            "Timing and extraction look right, so a flat cup points away from the shot.",
            [_timing_line(facts, target),
             "Dull and flat at a sensible flow rate is usually water — high alkalinity "
             "buffers the acids and takes the top off the cup — or a baked roast. "
             "Neither is reachable from the grinder."],
            secondary="Worth trying bottled low-alkalinity water for one shot as a test.",
            confidence="low",
        )

    if "sour" in taste:
        return result(
            "recipe_hotter",
            "Timing is good — raise the temperature 1°C instead.",
            [_timing_line(facts, target),
             "Still sour at a sensible flow rate, so it's extraction temperature, not grind."],
            secondary="If it's still sour next time, widen the ratio a little.",
        )
    if "bitter" in taste:
        return result(
            "recipe_cooler",
            "Timing is good — drop the temperature 1°C instead.",
            [_timing_line(facts, target),
             "Bitter at a sensible flow rate points at temperature, not grind."],
            secondary="A shorter ratio would also pull it back.",
        )
    if "thin" in taste:
        return result(
            "recipe_shorter",
            "Timing is good — try a shorter ratio for more body.",
            [_timing_line(facts, target), "Thin without being sour usually means too much water."],
        )

    if not taste:
        return result(
            None,
            "Flow looks right. Add a tasting note and I can say more.",
            [_timing_line(facts, target),
             "The trace can only show how it flowed — sour versus bitter is the part "
             "that decides which way to move, and it has to come from you."],
            confidence="low",
        )
    return result(None, "This one landed — keep everything where it is.",
                  [_timing_line(facts, target)], confidence="high")


def _clock(facts: dict[str, Any]) -> float:
    """How long the puck was actually extracting, for the timing fallbacks.

    Total duration is the wrong yardstick, and for the same reason the old
    _commanded_flow was: it includes preinfusion and a bloom the *profile author*
    chose. "yirgecshef · Olle" soaks for 10 s, so a 46 s shot on it is a 36 s
    shot with a bloom in front — and judging it past a 45 s "too slow" line
    blamed the grinder for a decision the profile made.

    Falls back to total duration when nothing ever dripped, which is its own kind
    of answer.
    """
    return facts.get("extractionSeconds") or facts["durationSeconds"]


def _is_fast(facts: dict[str, Any], target: float | None, th: dict | None = None) -> bool:
    th = th or thresholds()
    commanded, actual = facts["commandedFlowMlS"], facts["avgFlowGs"]
    if commanded and actual:
        return actual > commanded * th["FLOW_FAST"]
    # Pressure-controlled profile: fall back to the clock.
    return bool(actual and _clock(facts) < th["FALLBACK_FAST_SECONDS"]
                and (not target or facts["yieldGrams"] >= target * 0.9))


def _is_slow(facts: dict[str, Any], target: float | None, th: dict | None = None) -> bool:
    th = th or thresholds()
    commanded, actual = facts["commandedFlowMlS"], facts["avgFlowGs"]
    if commanded and actual and actual < commanded * th["FLOW_UNDERSHOOT"]:
        return True
    # Never reached the target at all, however long it ran.
    if target and facts["yieldGrams"] < target * 0.7 and facts["durationSeconds"] > 25:
        return True
    return bool(not commanded and _clock(facts) > th["FALLBACK_SLOW_SECONDS"])


def _timing_line(facts: dict[str, Any], target: float | None) -> str:
    bits = [f"{facts['yieldGrams']:g}g out in {facts['durationSeconds']:g}s"]
    if facts["firstDropSeconds"] is not None:
        bits.append(f"first drop at {facts['firstDropSeconds']:g}s")
    # Say the basis out loud when it differs from the total, because it is what
    # the fast/slow judgement is actually made against.
    if facts["extractionSeconds"] and facts["extractionSeconds"] != facts["durationSeconds"]:
        bits.append(f"{facts['extractionSeconds']:g}s of that extracting")
    if facts["avgFlowGs"]:
        bits.append(f"averaging {facts['avgFlowGs']:g} g/s")
    line = ", ".join(bits) + "."
    if target:
        line += f" Target was {target:g}g."
    if facts.get("commandedFlowMlS"):
        line += f" The profile commands {facts['commandedFlowMlS']:g} ml/s."
    return line


def downsample_trace(trace: dict[str, Any], points: int = 120) -> dict[str, Any]:
    """Thin a stored trace for plotting, keeping the endpoints.

    A 10 Hz shot is hundreds of samples; a chart a few hundred pixels wide can't
    show them, and sending them all bloats the response for no gain.
    """
    trace = pour.clean_trace(trace)
    t = trace.get("t") or []
    if len(t) <= points:
        keep = list(range(len(t)))
    else:
        step = (len(t) - 1) / (points - 1)
        keep = sorted({int(round(i * step)) for i in range(points)} | {0, len(t) - 1})
    out: dict[str, Any] = {}
    for key in ("t", "pressure", "weight", "flow", "temperature", "water",
                "targetPressure", "targetFlow"):
        col = trace.get(key) or []
        # A column of nothing but zeros is a sensor that isn't reporting. Sending
        # it draws a flat line along the axis and hides that fact.
        if any(v is not None for v in col) and any(v for v in col) or key == "t":
            out[key] = [col[i] if i < len(col) else None for i in keep]
    # Flow is reconstructed rather than sent by this firmware — plot it too.
    if "flow" not in out:
        full = derive_flow(trace)
        if any(v for v in full):
            out["flow"] = [full[i] if i < len(full) else None for i in keep]
            out["flowDerived"] = True
    return out


# Verdicts the app can push a profile for. Everything else — grind changes,
# distribution, dose — is yours to do at the machine, and gets no button.
ACTIONABLE_CHANGES = ("recipe_hotter", "recipe_cooler", "recipe_shorter")
TEMPERATURE_STEP_C = 1.0
SHORTER_RATIO_FACTOR = 0.9


def _suggested_params(change: str | None, shot: dict[str, Any],
                      facts: dict[str, Any]) -> dict[str, Any] | None:
    """Concrete parameters for an actionable verdict, or None.

    Returns the shape /api/apply already accepts, so the push flow (dry-run
    preview, bounds check, explicit confirm) is reused untouched.
    """
    if change not in ACTIONABLE_CHANGES:
        return None

    if change in ("recipe_hotter", "recipe_cooler"):
        current = shot.get("targetTemperatureC")
        if not current:
            return None  # setpoint unknown — say what to do, don't guess a number
        step = TEMPERATURE_STEP_C if change == "recipe_hotter" else -TEMPERATURE_STEP_C
        target = round((current + step) * 2) / 2
        if not (shape_mod.SAFE_TEMP_C[0] <= target <= shape_mod.SAFE_TEMP_C[1]):
            return None
        return {"temperature": target, "from": {"temperature": current}}

    # recipe_shorter: pull the same dose to less water.
    yield_g = facts.get("yieldGrams")
    if not yield_g:
        return None
    return {
        "yieldGrams": round(yield_g * SHORTER_RATIO_FACTOR, 1),
        "from": {"yieldGrams": yield_g},
    }

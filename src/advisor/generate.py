"""Synthesise a profile for a bean, instead of picking the closest one owned.

The library is 39 profiles written by other people for other coffees, and for
some beans the closest fit is still not close. The clearest case is the one the
turbo branch exposed: there is exactly one profile in the whole library that
runs coarse and fast (Zer0), and it commits to no preinfusion at all. Between
"soak for 30 s" and "don't soak" there is nothing.

So: build the profile the brew intent actually describes. Everything here is
driven by `matching.brew_intent`, the same object the library is scored
against, which means a generated profile can be measured by `shape.describe`
and scored by `matching.score` exactly like a library one — no special case,
and the two are directly comparable.

**This is the one place in the project that writes phase data nobody reviewed.**
Every profile that reaches the machine from anywhere else was authored by a
person and merely renamed and re-parameterised. So `self_check` runs on
everything this module produces and is deliberately stricter than the push-time
`validation.bounds_check` it sits in front of: 10 bar rather than 12 (past
roughly 10 the puck's cellulose deforms and blocks its own pores — flow craters
and the shot stalls), 8 ml/s rather than 10, and structural requirements that
bounds_check has no opinion about, like "every phase must be able to end".

Pushing reuses `machine.push_profile` unchanged, via `sync.denormalize_profile`.
There is no second path to the machine.
"""

from typing import Any

from advisor import shape as shape_mod

# ── Stricter-than-push limits, applied to everything this module emits ──────────

MAX_PRESSURE_BAR = 10.0     # secondary puck compression; bounds_check allows 12
MAX_FLOW_ML_S = 8.0         # bounds_check allows 10
MIN_TOTAL_SECONDS = 15.0
MAX_TOTAL_SECONDS = 120.0
MIN_YIELD_GRAMS = 15.0
MAX_YIELD_GRAMS = 80.0

# Shape constants, all with a reason.
PREINFUSION_FLOW_ML_S = 4.0     # fast enough to fill the basket, gentle on the bed
PREINFUSION_EXIT_BAR = 4.0      # "the puck is wet through" — the responsive exit
RAMP_SECONDS = 5.0              # to working pressure
GASSY_RAMP_SECONDS = 8.0        # a degassing puck channels on a fast ramp
RAMP_FLOW_CEILING_ML_S = 3.0    # stop ramping if flow runs away (cf. Adaptive)
BODY_SECONDS = 40.0             # a ceiling, not an expectation: weight stops it
TURBO_FILL_FLOW_ML_S = 5.0
TURBO_FILL_SECONDS = 12.0
TURBO_BODY_FLOW_ML_S = 3.5
TURBO_SETTLE_FLOW_ML_S = 1.0
TURBO_SETTLE_SECONDS = 8.0
DECLINE_BAR = 3.0               # how far pressure falls through the body


class GeneratedProfileError(ValueError):
    """A generated profile failed its own self-check. Never sent anywhere."""


def _phase(kind: str, target: float, *, label: str, seconds: float | None = None,
           transition: str = "instant", exit_type: str | None = None,
           exit_value: float | None = None) -> dict[str, Any]:
    phase: dict[str, Any] = {
        "type": kind, "target": round(float(target), 2),
        "transition": transition, "label": label,
    }
    if seconds is not None:
        phase["durationSeconds"] = round(float(seconds), 1)
    if exit_type is not None and exit_value is not None:
        phase["exitCondition"] = {"type": exit_type, "value": round(float(exit_value), 2)}
    return phase


def _classic(intent: dict[str, Any]) -> tuple[list[dict], list[str]]:
    """Preinfusion → bloom → ramp → declining body.

    The durations come straight out of the intent, so the generated profile
    lands on the bloom and gentle-start figures the library was scored against.
    """
    bloom = float(intent["bloomSeconds"])
    gentle = float(intent["gentleStartSeconds"])
    peak = float(intent["peakPressureBar"])
    gassy = bool(intent.get("gassy"))
    # The gentle start is everything before pressure builds, and the bloom is
    # part of it — so the fill gets whatever is left over.
    fill = max(4.0, gentle - bloom)
    ramp = GASSY_RAMP_SECONDS if gassy else RAMP_SECONDS
    end_pressure = max(shape_mod.WORKING_PRESSURE_BAR - 2.0, peak - DECLINE_BAR)

    phases = [
        _phase("flow", PREINFUSION_FLOW_ML_S, label="Preinfusion", seconds=fill,
               transition="linear", exit_type="pressure", exit_value=PREINFUSION_EXIT_BAR),
    ]
    reasons = [
        f"Fill the basket at {PREINFUSION_FLOW_ML_S:g} ml/s for up to {fill:g}s, or until the "
        f"puck resists at {PREINFUSION_EXIT_BAR:g} bar — whichever comes first. Ending on measured "
        f"pressure rather than the clock is what makes the shot forgive a grind you haven't "
        f"dialled in.",
    ]
    if bloom > 0:
        phases.append(_phase("flow", 0.0, label="Bloom", seconds=bloom))
        reasons.append(
            f"Pump off for {bloom:g}s. The bed keeps absorbing water at no pressure, which is the "
            f"cheapest defence there is against channeling in a dense puck."
        )
    phases.append(
        _phase("pressure", peak, label="Ramp", seconds=ramp, transition="linear",
               exit_type="flow", exit_value=RAMP_FLOW_CEILING_ML_S)
    )
    reasons.append(
        f"Ramp to {peak:g} bar over {ramp:g}s"
        + (" — stretched out because this bean is still degassing and a fast ramp "
           "cracks a gassy puck." if gassy else ".")
        + f" It cuts the ramp short if flow passes {RAMP_FLOW_CEILING_ML_S:g} ml/s, which means "
          f"water is already running through."
    )
    phases.append(
        _phase("pressure", end_pressure, label="Body", seconds=BODY_SECONDS, transition="ease")
    )
    reasons.append(
        f"Ease from {peak:g} down to {end_pressure:g} bar through the extraction. Puck resistance "
        f"falls as solubles leave, so holding full pressure would speed the shot up exactly when "
        f"the bitter, woody compounds start coming out."
    )
    return phases, reasons


def _turbo(intent: dict[str, Any]) -> tuple[list[dict], list[str]]:
    """Fast fill → brief settle → high flow to the target. No soak at all."""
    peak = float(intent["peakPressureBar"])
    phases = [
        _phase("flow", TURBO_FILL_FLOW_ML_S, label="Fill", seconds=TURBO_FILL_SECONDS,
               transition="ease", exit_type="pressure", exit_value=peak),
        _phase("flow", TURBO_SETTLE_FLOW_ML_S, label="Settle", seconds=TURBO_SETTLE_SECONDS,
               transition="ease"),
        _phase("flow", TURBO_BODY_FLOW_ML_S, label="Body", seconds=BODY_SECONDS,
               transition="ease"),
    ]
    reasons = [
        f"Straight in at {TURBO_FILL_FLOW_ML_S:g} ml/s until the bed pushes back at {peak:g} bar. "
        f"No soak: on a coarse grind there are few fines to clog and little to gain from waiting.",
        f"Drop to {TURBO_SETTLE_FLOW_ML_S:g} ml/s for {TURBO_SETTLE_SECONDS:g}s to let the bed "
        f"settle without letting pressure spike.",
        f"Then {TURBO_BODY_FLOW_ML_S:g} ml/s to the target weight. Controlling flow rather than "
        f"pressure keeps the shot short and even; the cost is body, which is the trade turbo makes.",
    ]
    return phases, reasons


_BUILDERS = {"classic": _classic, "turbo": _turbo}


def build(intent: dict[str, Any], temperature_c: float, yield_grams: float,
          name: str) -> dict[str, Any]:
    """A profile aimed at `intent`, plus a plain-English reason per phase.

    Returns {"profile", "reasons", "archetype"}. `temperature_c` must be the
    engine's already-clamped recommendation — nothing here computes a
    temperature, so there is only one place that decides how hot the machine
    gets. Raises GeneratedProfileError if the result fails its own check.
    """
    archetype = intent.get("archetype", "classic")
    builder = _BUILDERS.get(archetype)
    if builder is None:
        raise GeneratedProfileError(f"no template for archetype {archetype!r}")

    phases, reasons = builder(intent)
    profile = {
        "name": name,
        "temperature": round(float(temperature_c), 1),
        "targetWeightGrams": round(float(yield_grams), 1),
        "phases": phases,
        "source": "generated",
    }
    reasons.append(
        f"Stop at {profile['targetWeightGrams']:g}g in the cup at {profile['temperature']:g}°C — "
        f"the same figures as the recommendation above, from the same rules."
    )
    self_check(profile)
    return {"profile": profile, "reasons": reasons, "archetype": archetype}


def self_check(profile: dict[str, Any]) -> None:
    """Raise GeneratedProfileError unless this profile is safe and coherent.

    Stricter than validation.bounds_check on purpose, and checks things it has
    no opinion about — a phase with no way to end is not out of bounds, it just
    never stops.
    """
    name = profile.get("name", "?")

    def bad(msg: str):
        raise GeneratedProfileError(f"generated profile '{name}': {msg}")

    temp = profile.get("temperature")
    if not isinstance(temp, (int, float)) or not (
            shape_mod.SAFE_TEMP_C[0] <= temp <= shape_mod.SAFE_TEMP_C[1]):
        bad(f"temperature {temp} is outside {shape_mod.SAFE_TEMP_C[0]:g}–"
            f"{shape_mod.SAFE_TEMP_C[1]:g}°C")

    weight = profile.get("targetWeightGrams")
    if not isinstance(weight, (int, float)) or not (MIN_YIELD_GRAMS <= weight <= MAX_YIELD_GRAMS):
        bad(f"target weight {weight} is outside {MIN_YIELD_GRAMS:g}–{MAX_YIELD_GRAMS:g}g. "
            "A generated profile must always stop itself on weight")

    phases = profile.get("phases") or []
    if not phases:
        bad("has no phases")

    total = 0.0
    for i, phase in enumerate(phases, start=1):
        kind, target = phase.get("type"), phase.get("target")
        if kind not in ("pressure", "flow"):
            bad(f"phase {i} has type {kind!r}")
        if not isinstance(target, (int, float)) or target < 0:
            bad(f"phase {i} has target {target!r}")
        if kind == "pressure" and target > MAX_PRESSURE_BAR:
            bad(f"phase {i} commands {target:g} bar; past {MAX_PRESSURE_BAR:g} the puck "
                "compresses hard enough to block its own pores")
        if kind == "flow" and target > MAX_FLOW_ML_S:
            bad(f"phase {i} commands {target:g} ml/s, over the {MAX_FLOW_ML_S:g} ml/s ceiling")
        seconds = phase.get("durationSeconds")
        if not isinstance(seconds, (int, float)) or seconds <= 0:
            bad(f"phase {i} has no duration, so nothing would end it")
        total += float(seconds)

    if not (MIN_TOTAL_SECONDS <= total <= MAX_TOTAL_SECONDS):
        bad(f"phases total {total:g}s, outside {MIN_TOTAL_SECONDS:g}–{MAX_TOTAL_SECONDS:g}s")

    # Last line of defence: the same gate that keeps an out-of-range community
    # profile from ever being recommended.
    unsafe = shape_mod.describe(profile)["unsafe"]
    if unsafe:
        bad("shape check found " + " and ".join(unsafe))

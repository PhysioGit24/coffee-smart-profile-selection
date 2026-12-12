"""Read a profile's actual phase data and describe what it does.

No names, no keywords: everything here comes from the phase list itself, so a
profile called "Phiynic v1.1" is understood as well as one called "Blooming
espresso". `engine.py` scores coffees against these features instead of mapping
a roast level to a hardcoded profile name.

Terms, in the sense used throughout:
  gentle start  seconds spent below working pressure before the shot ramps up
  bloom         a non-first phase with the pump off (or nearly), then more flow
  decline       peak pressure minus the pressure the shot finishes at
  responsive    phases that advance on measured pressure/flow, not the clock

Why these are the features worth extracting is in docs/research-sources.md
(Gagné on flow vs pressure control; pre-infusion and channeling; Cameron et
al. 2020 on reproducibility).
"""

from typing import Any

# Pressure at which extraction is properly under way. Everything before the
# first phase that commands this is the gentle start.
WORKING_PRESSURE_BAR = 6.5
# ...but a shot can be a real espresso well below that. Turbo and Slayer-style
# profiles cap at 6 bar deliberately, and lever shots decay to 5. Only below
# this floor is a profile doing something else entirely — Filter 2.1 at 1 bar,
# the F3.0 brewers at none. Kept separate from WORKING_PRESSURE_BAR because the
# two answer different questions: "has the shot started?" and "is this an
# espresso at all?".
ESPRESSO_FLOOR_BAR = 3.0
# A phase this quiet is a bloom, not a slow pour. Split by type: 2 bar of
# pressure and 0.35 ml/s of flow are both "the puck is just sitting there".
BLOOM_PRESSURE_BAR = 2.0
BLOOM_FLOW_ML_S = 0.35
# Longer than this and it isn't a bloom, it's the extraction (cf. Filter 2.1,
# which holds 0.2 ml/s for 90 s — that's the shot, not a soak).
BLOOM_MAX_SECONDS = 60.0
# Above this authored yield a profile is brewing filter coffee, not espresso.
BREWER_YIELD_GRAMS = 100.0

# Machine limits from CLAUDE.md. A profile outside these is never recommended,
# not merely blocked at push time.
SAFE_TEMP_C = (85.0, 98.0)
SAFE_PRESSURE_BAR = 12.0
SAFE_FLOW_ML_S = 10.0


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _pressure_reached(phase: dict[str, Any]) -> float | None:
    """The pressure this phase reaches, whether it targets it or exits on it.

    A flow phase that ends "once pressure hits 7 bar" says as much about the
    shot's shape as a phase that commands 7 bar outright.
    """
    if phase.get("type") == "pressure":
        return _num(phase.get("target"))
    exit_cond = phase.get("exitCondition") or {}
    if exit_cond.get("type") == "pressure":
        return _num(exit_cond.get("value"))
    return None


def _is_bloom(phase: dict[str, Any]) -> bool:
    target = _num(phase.get("target"), 99.0)
    limit = BLOOM_PRESSURE_BAR if phase.get("type") == "pressure" else BLOOM_FLOW_ML_S
    return target <= limit


def describe(profile: dict[str, Any]) -> dict[str, Any]:
    """Return the measurable shape of one normalized profile."""
    phases = profile.get("phases") or []

    # Bloom: the longest quiet non-first phase that something louder follows.
    bloom_seconds = 0.0
    for i, phase in enumerate(phases[1:-1], start=1):
        if not _is_bloom(phase):
            continue
        duration = _num(phase.get("durationSeconds"))
        if duration and duration <= BLOOM_MAX_SECONDS and duration > bloom_seconds:
            bloom_seconds = duration

    # Pressures actually reached, in shot order.
    pressures = [p for p in (_pressure_reached(ph) for ph in phases) if p is not None]
    peak_pressure = max(pressures) if pressures else 0.0
    never_pressurized = peak_pressure < WORKING_PRESSURE_BAR

    # Gentle start: run the shot until it first reaches working pressure. The
    # one wrinkle is a profile like Blooming espresso, whose opening phase ends
    # *on* a pressure trigger and then cuts the pump — the bloom that follows is
    # still part of the gentle start, so it gets counted before we stop.
    gentle_seconds = 0.0
    trailing_bloom = False
    for i, phase in enumerate(phases):
        if phase.get("type") == "pressure" and _num(phase.get("target")) >= WORKING_PRESSURE_BAR:
            break  # this phase is the ramp itself, not part of the gentle start
        gentle_seconds += _num(phase.get("durationSeconds"))
        if trailing_bloom:
            break
        reached = _pressure_reached(phase)
        if reached is not None and reached >= WORKING_PRESSURE_BAR:
            following = phases[i + 1] if i + 1 < len(phases) else None
            if following is not None and _is_bloom(following):
                trailing_bloom = True
                continue
            break
    if never_pressurized:
        gentle_seconds = 0.0  # nothing here to be gentle relative to

    # How the shot finishes: last committed pressure, and whether it ends
    # flow-controlled (which lets pressure fall as the puck degrades).
    end_pressure = None
    for phase in reversed(phases):
        if phase.get("type") == "pressure":
            end_pressure = _num(phase.get("target"))
            break
    final_flow = _num(phases[-1].get("target")) if phases and phases[-1].get("type") == "flow" else None

    decline = 0.0
    if end_pressure is not None and len(pressures) >= 2:
        decline = max(0.0, peak_pressure - end_pressure)
    # A flow-controlled tail after a real pressure peak eases off just as surely
    # as a stepped-down pressure phase does.
    eases_off = decline >= 1.5 or (final_flow is not None and not never_pressurized)

    responsive_exits = sum(
        1 for ph in phases if (ph.get("exitCondition") or {}).get("type") in ("pressure", "flow")
    )
    weight_exits = sum(
        1 for ph in phases if (ph.get("exitCondition") or {}).get("type") == "weight"
    )

    yield_grams = _num(profile.get("targetWeightGrams"), 0.0) or None
    temperature = _num(profile.get("temperature"), 0.0)

    # Safety gate — mirrors the push-time bounds check, so an out-of-range
    # community profile can never be recommended either.
    unsafe = []
    if not (SAFE_TEMP_C[0] <= temperature <= SAFE_TEMP_C[1]):
        unsafe.append(f"authored at {temperature:g}°C")
    for phase in phases:
        target = _num(phase.get("target"))
        if phase.get("type") == "pressure" and target > SAFE_PRESSURE_BAR:
            unsafe.append(f"a {target:g} bar phase")
        if phase.get("type") == "flow" and target > SAFE_FLOW_ML_S:
            unsafe.append(f"a {target:g} ml/s phase")

    return {
        "name": profile.get("name", "?"),
        "source": profile.get("source", "stock"),
        "phaseCount": len(phases),
        "bloomSeconds": bloom_seconds,
        "gentleStartSeconds": gentle_seconds,
        "peakPressureBar": peak_pressure,
        "endPressureBar": end_pressure,
        "declineBar": decline,
        "easesOff": eases_off,
        "finalFlowMlS": final_flow,
        "neverPressurized": never_pressurized,
        "responsiveExits": responsive_exits,
        "weightExits": weight_exits,
        "totalSeconds": sum(_num(ph.get("durationSeconds")) for ph in phases),
        "authoredYieldGrams": yield_grams,
        "authoredTemperatureC": temperature,
        "isBrewer": bool(yield_grams and yield_grams >= BREWER_YIELD_GRAMS),
        "unsafe": unsafe,
    }


def summarize(shape: dict[str, Any]) -> str:
    """One plain sentence describing what this profile does, for the UI."""
    bits: list[str] = []
    if shape["gentleStartSeconds"]:
        bits.append(f"about {shape['gentleStartSeconds']:g}s of low-pressure start")
    if shape["bloomSeconds"]:
        bits.append(f"a {shape['bloomSeconds']:g}s bloom")
    if shape["neverPressurized"]:
        bits.append("no real pressure at all — it stays flow-limited throughout")
    elif shape["peakPressureBar"]:
        bits.append(f"a {shape['peakPressureBar']:g} bar peak")
    if shape["declineBar"] >= 1.5:
        bits.append(f"pressure falling {shape['declineBar']:g} bar to the finish")
    elif shape["finalFlowMlS"] is not None and not shape["neverPressurized"]:
        bits.append(f"a flow-controlled finish at {shape['finalFlowMlS']:g} ml/s")
    if shape["responsiveExits"]:
        bits.append("phases that advance on measured pressure or flow")
    if shape["authoredYieldGrams"]:
        bits.append(f"and it was written for {shape['authoredYieldGrams']:g}g out")
    if not bits:
        return "A single flat phase with no preinfusion or shaping."
    text = bits[0][0].upper() + bits[0][1:]
    return text + (", " + ", ".join(bits[1:]) if len(bits) > 1 else "") + "."

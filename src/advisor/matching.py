"""Score every profile in the library against what a coffee needs.

The old engine mapped a roast level to a family name, then hunted the library
for a profile with that name. If it wasn't there, the recommendation quietly
degraded. This module does the opposite: it builds a *brew intent* — the shape
of shot this coffee wants — and scores all 29 profiles on the shape they
actually have (see `shape.py`), so the answer is always the best profile the
user really owns, and the runner-up can be explained by how it differs.

Still deterministic and rule-based, per CLAUDE.md. No learning, no fitting; the
weights below are hand-set from docs/research-sources.md and are meant to be
read and argued with.
"""

from typing import Any

from advisor import shape as shape_mod

# ── What each roast level wants from a profile's shape ──────────────────────────
#
# bloom / gentle: dense, hard-to-wet pucks channel, and a low-pressure soak is
# the cheapest defence (pre-infusion sources). Porous dark roasts don't need it
# and it only adds extraction time.
# peak: dark roasts give up solubles fast and get harsh at full pressure.

_ARCHETYPE_INTENT: dict[str, dict[str, dict[str, float]]] = {
    "classic": {
        "light":        {"bloom": 30.0, "gentle": 45.0, "peak": 9.0},
        "medium-light": {"bloom": 25.0, "gentle": 40.0, "peak": 9.0},
        "medium":       {"bloom": 15.0, "gentle": 30.0, "peak": 9.0},
        "medium-dark":  {"bloom":  8.0, "gentle": 20.0, "peak": 8.0},
        "dark":         {"bloom":  0.0, "gentle": 10.0, "peak": 7.5},
    },
    # The other extreme, and only for the roasts it suits. A light roast is the
    # one that fails in the middle ground: it either wants a long soak to wet a
    # dense puck evenly, or a coarse grind run fast at low pressure so there are
    # few fines to clog and little mechanical stress to channel. Cameron et al.
    # 2020 is the reproducibility argument (coarser, shorter, less dose), Smrke
    # et al. 2024 the flavour one (a fast shot keeps volatiles a long contact
    # time degrades). Dark roasts are excluded on purpose — porous and already
    # soluble, they strip to flat and hollow this way.
    "turbo": {
        "light":        {"bloom": 0.0, "gentle": 0.0, "peak": 6.0},
        "medium-light": {"bloom": 0.0, "gentle": 0.0, "peak": 6.0},
    },
}

# Turbo runs wider to make up the extraction it gives away in contact time.
TURBO_RATIO_OFFSET = 0.25


def archetypes_for(roast: str) -> tuple[str, ...]:
    """Which shot shapes are worth scoring for this roast level, classic first."""
    return tuple(a for a in ("classic", "turbo") if roast in _ARCHETYPE_INTENT[a])

# Component weights, summing to 100. Bloom and gentle start carry the most
# because they are the features most strongly tied to even extraction; the
# profile's own authored temperature carries least, since we override it.
_WEIGHTS = {
    "bloom": 22.0,
    "gentle": 18.0,
    "peak": 15.0,
    "yield": 15.0,
    "easeOff": 10.0,
    "responsive": 10.0,
    "temperature": 10.0,
}

# Flavour-note fragments that suggest a delicate, aromatic cup worth a long,
# low-pressure, high-yield shot. Matched as substrings so "white floral" and
# "green tea" land, which exact-set matching missed.
_AROMATIC_HINTS = (
    "floral", "jasmine", "bergamot", "tea", "citrus", "lemon", "lime",
    "stone fruit", "stonefruit", "peach", "apricot", "delicate", "elegant",
)

# Roast words in a profile's name. Author intent the phases can't express, so
# it only nudges.
_NAME_ROAST_HINTS = {
    "light roast": ("light", "medium-light"),
    "dark roast": ("dark", "medium-dark"),
}
_NAME_HINT_POINTS = 4.0


def _fit(actual: float, wanted: float, tolerance: float) -> float:
    """1.0 when actual == wanted, falling linearly to 0 at `tolerance` away."""
    return max(0.0, 1.0 - abs(actual - wanted) / tolerance)


def is_aromatic(coffee: dict[str, Any]) -> bool:
    text = " ".join(str(n) for n in coffee.get("flavorNotes", [])).lower()
    return any(hint in text for hint in _AROMATIC_HINTS)


def brew_intent(
    coffee: dict[str, Any],
    roast: str,
    temperature_c: float,
    yield_grams: float,
    days_off_roast: int | None,
    too_fresh_below: int,
    stale_above: int,
    archetype: str = "classic",
) -> dict[str, Any]:
    """The shape of shot this coffee wants, before any profile is looked at."""
    base = _ARCHETYPE_INTENT[archetype][roast]
    intent = {
        "bloomSeconds": base["bloom"],
        "gentleStartSeconds": base["gentle"],
        "peakPressureBar": base["peak"],
        "temperatureC": temperature_c,
        "yieldGrams": yield_grams,
        "wantsEaseOff": roast in ("medium-dark", "dark"),
        # Nothing has been pulled on this bean yet, so a profile that advances
        # on what it measures beats one that trusts the clock.
        "wantsResponsive": True,
        "wantsFilterStyle": roast in ("light", "medium-light") and is_aromatic(coffee),
        "roastLevel": roast,
        "archetype": archetype,
        # Still degassing. Nothing in the scoring uses this — a profile's phases
        # can't tell you how gassy your bean is — but a *generated* profile can
        # stretch its ramp, so the fact belongs on the intent rather than being
        # recomputed from the roast date somewhere else.
        "gassy": days_off_roast is not None and days_off_roast < too_fresh_below,
    }

    if archetype == "turbo":
        # None of the modifiers below apply. Turbo's whole premise is being the
        # far end of the range, and nudging it toward the middle for freshness
        # or altitude gives back exactly what it was picked for. A shot this
        # short has no harsh tail to ease off from either, and the filter-style
        # alternative belongs to the classic branch.
        intent["wantsEaseOff"] = False
        intent["wantsFilterStyle"] = False
        return intent

    if days_off_roast is not None:
        if days_off_roast < too_fresh_below:
            # Still gassy: more time at low pressure before the ramp.
            intent["bloomSeconds"] += 10.0
            intent["gentleStartSeconds"] += 10.0
        elif days_off_roast > stale_above:
            intent["peakPressureBar"] -= 0.5
            intent["wantsEaseOff"] = True

    altitude = coffee.get("altitudeMeters")
    if isinstance(altitude, dict):
        low, high = altitude.get("min"), altitude.get("max")
        if low is not None and low >= 1500:
            intent["bloomSeconds"] += 5.0
            intent["gentleStartSeconds"] += 5.0
        elif high is not None and high <= 1200:
            intent["bloomSeconds"] = max(0.0, intent["bloomSeconds"] - 5.0)

    return intent


def _name_hint(name: str, roast: str) -> float:
    lower = name.lower()
    for phrase, roasts in _NAME_ROAST_HINTS.items():
        if phrase in lower:
            return _NAME_HINT_POINTS if roast in roasts else -_NAME_HINT_POINTS
    return 0.0


def score(profile_shape: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
    """Score one profile shape 0–100 against a brew intent.

    Returns {score, excluded, exclusionReason, fits, strengths, weaknesses}.
    `strengths`/`weaknesses` are plain phrases the rationale can quote directly.
    """
    name = profile_shape["name"]

    # Hard exclusions first — these are never "a worse option", they're wrong.
    if profile_shape["unsafe"]:
        return _excluded(name, "it has " + " and ".join(profile_shape["unsafe"])
                         + ", outside the machine's safe range")
    if profile_shape["isBrewer"] and intent["yieldGrams"] < shape_mod.BREWER_YIELD_GRAMS:
        return _excluded(
            name,
            f"it's written to brew {profile_shape['authoredYieldGrams']:g}g — that's filter "
            "coffee in a portafilter, not an espresso",
        )

    fits: dict[str, float] = {}
    strengths: list[str] = []
    weaknesses: list[str] = []

    # Bloom.
    want_bloom = intent["bloomSeconds"]
    got_bloom = profile_shape["bloomSeconds"]
    fits["bloom"] = _fit(got_bloom, want_bloom, 30.0)
    if want_bloom >= 15 and got_bloom >= want_bloom * 0.7:
        strengths.append(f"it blooms the puck for {got_bloom:g}s before pressure builds")
    elif want_bloom >= 15 and got_bloom < 5:
        weaknesses.append("it has no real bloom, which this coffee wants")
    elif want_bloom <= 5 and got_bloom >= 20:
        weaknesses.append(f"it sits on a {got_bloom:g}s bloom this roast doesn't need")

    # Gentle start.
    want_gentle = intent["gentleStartSeconds"]
    got_gentle = profile_shape["gentleStartSeconds"]
    fits["gentle"] = _fit(got_gentle, want_gentle, 40.0)
    if want_gentle >= 30 and got_gentle >= want_gentle * 0.7:
        strengths.append(f"it spends about {got_gentle:g}s at low pressure first, which keeps a dense puck from channeling")
    elif want_gentle <= 15 and got_gentle <= 15:
        strengths.append("it gets to pressure quickly rather than soaking a porous puck")

    # Peak pressure.
    want_peak = intent["peakPressureBar"]
    got_peak = profile_shape["peakPressureBar"]
    # Below the espresso floor a profile isn't making espresso at all, and no
    # target pressure is meaningful. Above it, ordinary distance-to-target
    # applies — including at 6 bar, which used to be lumped in with filter
    # brewing because `neverPressurized` starts at 6.5. That put every
    # low-pressure espresso (Zer0, Leva 6) on a hard zero for this component and
    # made a turbo shot literally unrecommendable.
    if got_peak < shape_mod.ESPRESSO_FLOOR_BAR:
        fits["peak"] = 0.85 if intent["wantsFilterStyle"] else 0.0
        if intent["wantsFilterStyle"]:
            strengths.append("it stays flow-limited and never really pressurises, which suits an aromatic, delicate cup")
        else:
            weaknesses.append("it never reaches espresso pressure")
    else:
        fits["peak"] = _fit(got_peak, want_peak, 4.0)
        if abs(got_peak - want_peak) <= 1.0:
            strengths.append(f"it peaks at {got_peak:g} bar, about where this roast wants to be")
        elif got_peak > want_peak + 1.5:
            weaknesses.append(f"{got_peak:g} bar is harder than this roast needs")
        elif profile_shape["neverPressurized"]:
            weaknesses.append(
                f"it tops out at {got_peak:g} bar, well under normal espresso pressure"
            )

    # Authored yield vs the yield we're recommending.
    want_yield = intent["yieldGrams"]
    got_yield = profile_shape["authoredYieldGrams"]
    if got_yield is None:
        fits["yield"] = 0.6  # no opinion authored; neither a plus nor a minus
    else:
        fits["yield"] = _fit(got_yield, want_yield, max(20.0, want_yield * 0.5))
        if abs(got_yield - want_yield) <= 6:
            strengths.append(f"it already targets {got_yield:g}g out, close to the {want_yield:g}g here")
        elif got_yield < want_yield * 0.55:
            weaknesses.append(f"it's built around a much shorter {got_yield:g}g shot")

    # Easing off toward the finish.
    if intent["wantsEaseOff"]:
        fits["easeOff"] = 1.0 if profile_shape["easesOff"] else 0.0
        if profile_shape["easesOff"]:
            detail = (
                f"pressure drops {profile_shape['declineBar']:g} bar toward the end"
                if profile_shape["declineBar"] >= 1.5
                else f"it finishes flow-controlled at {profile_shape['finalFlowMlS']:g} ml/s"
            )
            strengths.append(f"{detail}, which keeps the tail of the shot off the harsh end")
        else:
            weaknesses.append("it holds full pressure to the end, which can pull bitterness from a porous roast")
    elif profile_shape["declineBar"] >= 4.0:
        # A big lever-style decline this coffee didn't ask for: sweeter and
        # heavier, but it costs the brightness a lighter roast is picked for.
        fits["easeOff"] = 0.25
        weaknesses.append(
            f"pressure falls {profile_shape['declineBar']:g} bar through the shot, which trades "
            "brightness for body"
        )
    else:
        fits["easeOff"] = 0.6

    # Responsive phases (advance on measured pressure/flow, not the clock).
    responsive = profile_shape["responsiveExits"]
    fits["responsive"] = min(1.0, responsive / 2.0) if intent["wantsResponsive"] else 0.5
    if responsive >= 1 and intent["wantsResponsive"]:
        strengths.append("its phases advance on measured pressure and flow, so it forgives a grind you haven't dialled in yet")

    # The profile's own authored temperature, as a signal of what it was for.
    fits["temperature"] = _fit(profile_shape["authoredTemperatureC"], intent["temperatureC"], 6.0)

    total = sum(_WEIGHTS[k] * v for k, v in fits.items())
    total += _name_hint(name, intent["roastLevel"])
    total = max(0.0, min(100.0, total))

    return {
        "name": name,
        "source": profile_shape["source"],
        "score": round(total, 1),
        "excluded": False,
        "exclusionReason": None,
        "fits": fits,
        "strengths": strengths,
        "weaknesses": weaknesses,
    }


def _excluded(name: str, reason: str) -> dict[str, Any]:
    return {
        "name": name,
        "source": "",
        "score": 0.0,
        "excluded": True,
        "exclusionReason": reason,
        "fits": {},
        "strengths": [],
        "weaknesses": [reason],
    }


# Stock lives on the machine already, so a stock/community tie can be selected
# on the touchscreen instead of pushed. Nothing else distinguishes them.
_SOURCE_ORDER = {"stock": 0, "community": 1}


def rank(profiles: list[dict[str, Any]], intent: dict[str, Any]) -> list[dict[str, Any]]:
    """Score every profile and return them best-first, excluded ones dropped.

    Ties break on name, then on source, so the same library always yields the
    same answer. Name alone was not enough: several profiles (Zer0, Adaptive,
    Blooming espresso, IUIUIU Classic) exist in both libraries under identical
    names with identical phases, so a tie fell through to the input order and
    the same coffee could be handed a "stock" or a "community" answer depending
    on how the directory happened to be walked.
    """
    scored = []
    for profile in profiles:
        profile_shape = shape_mod.describe(profile)
        result = score(profile_shape, intent)
        if result["excluded"]:
            continue
        result["shape"] = profile_shape
        scored.append(result)
    scored.sort(key=lambda r: (-r["score"], r["name"], _SOURCE_ORDER.get(r["source"], 9)))
    return scored


def differentiator(alternative: dict[str, Any], winner: dict[str, Any]) -> str:
    """One plain phrase for how a runner-up differs from the chosen profile.

    The taste half of this now lives in `taste.py`, so the claims the app makes
    about flavour are written down once. What stays here is the phrasing that
    also carries *advice* — "try it if the shot tastes flat" — which belongs with
    the recommendation rather than with a neutral comparison.
    """
    alt, win = alternative["shape"], winner["shape"]

    if alt["bloomSeconds"] - win["bloomSeconds"] >= 8:
        return f"A longer {alt['bloomSeconds']:g}s bloom — worth trying if the shot still runs fast or tastes sharp."
    if win["bloomSeconds"] - alt["bloomSeconds"] >= 8:
        return f"Much less soaking ({alt['bloomSeconds']:g}s vs {win['bloomSeconds']:g}s) — try it if the recommended shot tastes flat or over-extracted."
    if alt["declineBar"] - win["declineBar"] >= 1.5:
        return f"Pressure falls {alt['declineBar']:g} bar through the shot instead of holding — sweeter and heavier, less bright."
    if win["declineBar"] - alt["declineBar"] >= 1.5:
        return "Holds its pressure instead of tapering off — brighter and more acidic, with less of the syrupy finish."
    if alt["peakPressureBar"] - win["peakPressureBar"] >= 1.5:
        return f"Runs harder at {alt['peakPressureBar']:g} bar — more body and crema, less clarity."
    if win["peakPressureBar"] - alt["peakPressureBar"] >= 1.5:
        return f"Gentler at {alt['peakPressureBar']:g} bar — lighter body, more aromatics."
    if alt["neverPressurized"] and not win["neverPressurized"]:
        return "Never really pressurises — a long, tea-like, filter-style cup rather than an espresso."
    if alt["responsiveExits"] > win["responsiveExits"]:
        return "Reads the puck at more points in the shot, so it's the more forgiving of the two while you dial in."
    if alt["authoredYieldGrams"] and win["authoredYieldGrams"]:
        if alt["authoredYieldGrams"] > win["authoredYieldGrams"] + 5:
            return f"Written for a longer {alt['authoredYieldGrams']:g}g shot — more extraction, lighter body."
        if alt["authoredYieldGrams"] < win["authoredYieldGrams"] - 5:
            return f"Written for a shorter {alt['authoredYieldGrams']:g}g shot — more concentrated."
    return shape_mod.summarize(alt)


def near_duplicate(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """True when two profiles are the same shot in all but name.

    The community library carries several near-clones (IUIUIU Classic and its
    [ZA] variant, Adaptive Dark Roast v1 and v2). Offering both as "the two
    alternatives" wastes the slots.
    """
    sa, sb = a["shape"], b["shape"]
    if sa["neverPressurized"] != sb["neverPressurized"]:
        return False
    return (
        abs(sa["bloomSeconds"] - sb["bloomSeconds"]) <= 8
        and abs(sa["gentleStartSeconds"] - sb["gentleStartSeconds"]) <= 12
        and abs(sa["peakPressureBar"] - sb["peakPressureBar"]) <= 1.0
        and abs(sa["declineBar"] - sb["declineBar"]) <= 1.5
    )

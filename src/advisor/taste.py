"""How one profile's cup differs from another's, in words about taste.

The point of comparing profiles is not the curve, it is the answer to "what will
this one taste like instead?". This module holds the only place in the codebase
that turns a difference in *shape* into a claim about *flavour*, so those claims
can be sourced, bounded and changed in one place.

**What can honestly be said, and what cannot.** `docs/domain-knowledge.md` is
blunt that a curve cannot taste anything: a slow shot that tastes sour is
channelling and a slow shot that tastes bitter is ground too fine, and the traces
are identical. That rules out predicting a cup in the absolute — nothing here
will ever tell you a shot tastes of blueberry, or guess a number for extraction.

What survives that is the *comparison*. Holding the bean, the grind and the dose
still, a shot that decays from 9 bar to 3 extracts differently from one that
holds 9 bar flat, and the direction of that difference is documented physics
rather than folklore (see docs/research-sources.md):

  decline / lever taper   Gagné and JonDent: pressure = flow x puck resistance,
                          so a falling pressure mimics a lever and avoids the
                          thin, over-flowing finish a flat 9-bar shot gives.
                          Sweeter and heavier; less bright.
  peak pressure           Higher pressure drives more emulsified oils and fines
                          into the cup: more body and crema, less clarity.
  pre-infusion / bloom    Wetting the bed evenly before the ramp reduces
                          channelling, so more of the puck contributes: sweeter
                          and cleaner, less of the sharp edge an uneven shot has.
                          Flagged **disputed** in research-sources.md — the
                          direction is agreed, the mechanism is not.
  flow-limited (no real   Low pressure and a long contact time reads closer to
  pressure)               filter: aromatic and tea-like, little body or crema.
  brew ratio              Barista Hustle: a wider ratio buys extraction and
                          costs body; a shorter one concentrates without
                          extracting more.
  responsive exits        Not a flavour claim at all — it says the shot adjusts
                          to the puck, so the cup is less sensitive to a grind
                          you have not dialled in.

Every phrase here is therefore comparative and directional, and the caller is
expected to say so. Grind and dose move the cup further than any of this, which
is why `preview` prints the caveat next to the words.
"""

from typing import Any

# Below these, a difference in shape is not worth a sentence about flavour.
MIN_DECLINE_BAR = 1.5
MIN_PEAK_BAR = 1.0
MIN_BLOOM_SECONDS = 8.0
MIN_GENTLE_SECONDS = 12.0
MIN_YIELD_GRAMS = 6.0


def _n(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def differences(candidate: dict[str, Any], reference: dict[str, Any]) -> list[dict[str, str]]:
    """How `candidate`'s cup differs from `reference`'s, strongest first.

    Both arguments are `shape.describe` results. Returns entries of
    {axis, text, because} — `text` is the taste claim, `because` is the measured
    difference it rests on, so the reader can see what the claim is made of.
    """
    out: list[tuple[float, dict[str, str]]] = []

    def add(weight: float, axis: str, text: str, because: str) -> None:
        out.append((weight, {"axis": axis, "text": text, "because": because}))

    # Pressure profile through the shot — the biggest single lever on body.
    d_decline = _n(candidate["declineBar"]) - _n(reference["declineBar"])
    if d_decline >= MIN_DECLINE_BAR:
        add(abs(d_decline), "decline",
            "sweeter and heavier, with a rounder finish and less of the sharp top end",
            f"pressure falls {_n(candidate['declineBar']):g} bar through the shot "
            f"against {_n(reference['declineBar']):g}")
    elif -d_decline >= MIN_DECLINE_BAR:
        add(abs(d_decline), "decline",
            "brighter and more acidic, with a thinner, cleaner finish",
            f"it holds its pressure instead of tapering "
            f"({_n(candidate['declineBar']):g} bar of decline against "
            f"{_n(reference['declineBar']):g})")

    # Peak pressure — body and crema against clarity.
    d_peak = _n(candidate["peakPressureBar"]) - _n(reference["peakPressureBar"])
    if candidate["neverPressurized"] and not reference["neverPressurized"]:
        # Ranked above every difference of degree: this is not a firmer or softer
        # espresso, it is a different drink, and that should lead.
        add(25.0, "peak",
            "much lighter and more tea-like — aromatic and delicate, with little body or crema",
            f"it never really pressurises ({_n(candidate['peakPressureBar']):g} bar)")
    elif d_peak >= MIN_PEAK_BAR:
        add(abs(d_peak), "peak",
            "fuller-bodied with more crema, at some cost to clarity",
            f"{_n(candidate['peakPressureBar']):g} bar against "
            f"{_n(reference['peakPressureBar']):g}")
    elif -d_peak >= MIN_PEAK_BAR:
        add(abs(d_peak), "peak",
            "lighter in body and more aromatic, with the origin character further forward",
            f"{_n(candidate['peakPressureBar']):g} bar against "
            f"{_n(reference['peakPressureBar']):g}")

    # Bloom and pre-infusion — evenness, and so sweetness against edge.
    d_bloom = _n(candidate["bloomSeconds"]) - _n(reference["bloomSeconds"])
    d_gentle = _n(candidate["gentleStartSeconds"]) - _n(reference["gentleStartSeconds"])
    soak = d_bloom if abs(d_bloom) >= abs(d_gentle) else d_gentle
    floor = MIN_BLOOM_SECONDS if abs(d_bloom) >= abs(d_gentle) else MIN_GENTLE_SECONDS
    if soak >= floor:
        add(abs(soak) / 4.0, "soak",
            "sweeter and more even, with less of the harshness an unevenly wetted puck gives",
            f"{_n(candidate['bloomSeconds']):g}s bloom and "
            f"{_n(candidate['gentleStartSeconds']):g}s of gentle start, against "
            f"{_n(reference['bloomSeconds']):g}s and {_n(reference['gentleStartSeconds']):g}s")
    elif -soak >= floor:
        add(abs(soak) / 4.0, "soak",
            "sharper and more immediate, and more exposed to channelling if the puck isn't even",
            f"it goes in far sooner — {_n(candidate['gentleStartSeconds']):g}s of gentle start "
            f"against {_n(reference['gentleStartSeconds']):g}s")

    # The yield each was written around — concentration against extraction.
    cy, ry = candidate["authoredYieldGrams"], reference["authoredYieldGrams"]
    if cy and ry and abs(cy - ry) >= MIN_YIELD_GRAMS:
        if cy > ry:
            add(abs(cy - ry) / 10.0, "yield",
                "longer and more extracted as written — more clarity, less concentration",
                f"written for {cy:g}g out against {ry:g}g")
        else:
            add(abs(cy - ry) / 10.0, "yield",
                "shorter and more concentrated as written — heavier, less extracted",
                f"written for {cy:g}g out against {ry:g}g")

    out.sort(key=lambda pair: -pair[0])
    return [entry for _, entry in out]


def forgiveness(candidate: dict[str, Any], reference: dict[str, Any]) -> str | None:
    """Not a flavour claim: whether the shot adjusts to a grind you haven't nailed."""
    c, r = candidate["responsiveExits"], reference["responsiveExits"]
    if c >= r + 1 and c >= 1:
        return ("It reads the puck at more points in the shot, so it is the more forgiving "
                "of the two while you're still dialling in.")
    if r >= c + 1 and r >= 1:
        return ("It runs more to the clock than to the puck, so it is less forgiving of a "
                "grind that isn't dialled in yet.")
    return None


def summary(candidate: dict[str, Any], reference: dict[str, Any],
            reference_name: str) -> str:
    """One sentence: what this profile does to the cup, against the reference."""
    diffs = differences(candidate, reference)
    if not diffs:
        return (f"Much the same cup as {reference_name} — the two shots are close enough "
                "in shape that grind will matter more than the choice between them.")
    claims = [d["text"] for d in diffs[:2]]
    joined = claims[0] if len(claims) == 1 else f"{claims[0]}, and {claims[1]}"
    return f"Against {reference_name}: expect {joined}."


def one_phrase(candidate: dict[str, Any], reference: dict[str, Any]) -> str | None:
    """The single strongest difference, for callers with one line to spend."""
    diffs = differences(candidate, reference)
    return diffs[0]["text"] if diffs else None

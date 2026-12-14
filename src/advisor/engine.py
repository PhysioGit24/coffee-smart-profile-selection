"""Rule-based recommendation engine — Algorithm v3.

Deterministic, no learning (see CLAUDE.md: the Bayesian loop is a separate
project that consumes this one's output). Four stages:

  0. If this bean has a logged shot that looks sane, reuse the profile it was
     pulled on — your own result beats any rule.
  1. Roast level sets a base temperature and brew ratio.
  2. Freshness, process, altitude and the roaster's own suggestion adjust them.
  3. The coffee's *brew intent* — how long a bloom it wants, how much low
     pressure before the ramp, how hard a peak, whether the shot should ease
     off at the end — is scored against the measured shape of every profile in
     the library (`shape.py`, `matching.py`). The best-scoring profile wins and
     the next two become alternatives, each explained by how it differs.

v2 mapped a roast level to a family *name* and then hunted the library for a
profile called that. It picked wrong whenever a profile's name didn't match its
behaviour, and degraded silently when the named profile wasn't synced. Nothing
here looks at a profile's name except as a tie-breaking hint.

Density and solubility remain the through-line: dense pucks (light, high-grown,
fresh) resist water and want a bloom; porous ones (dark, stale) give up
solubles fast and want less heat, less pressure and a shorter ratio. Sources
for every number are in docs/research-sources.md.
"""

import json
import pathlib
from datetime import date
from typing import Any

from advisor import calibrate, clock, generate, matching, prefs
from advisor import shape as shape_mod
from advisor import shots as shots_mod

# ── Stage 1: roast level → base temperature and ratio ───────────────────────────

_STAGE1: dict[str, dict] = {
    "light":        {"temp": 94.0, "ratio": "1:2.75"},
    "medium-light": {"temp": 93.5, "ratio": "1:2.5"},
    "medium":       {"temp": 93.0, "ratio": "1:2.5"},
    "medium-dark":  {"temp": 92.0, "ratio": "1:2.25"},
    "dark":         {"temp": 91.0, "ratio": "1:2"},
}

# Hard clamp applied after every modifier — nothing leaves this window.
TEMP_HARD_MIN = 88.0
TEMP_HARD_MAX = 96.0

DEFAULT_DOSE_GRAMS = 18.0

# What the roast level implies, in cup terms. Deliberately says nothing about
# which profile will be picked — that's decided by scoring, further down.
_ROAST_RATIONALE: dict[str, str] = {
    "light": (
        "Light roasts are dense and resist water, holding onto solubles and channeling easily, "
        "so they want the top of the temperature range, a wide ratio and a long, gentle start."
    ),
    "medium-light": (
        "Medium-light roasts are still fairly dense and reward even saturation — warm, a fairly "
        "wide ratio, and a decent soak before pressure builds."
    ),
    "medium": (
        "Medium roasts give up solubles readily and are the most forgiving place to start a new "
        "bag — middle of the temperature range, a 1:2.5 ratio, a short bloom."
    ),
    "medium-dark": (
        "Medium-dark roasts are porous and extract fast, so they want less heat, a shorter ratio "
        "and a shot that eases off toward the end rather than holding full pressure."
    ),
    "dark": (
        "Dark roasts are porous and over-extract quickly, turning ashy above ~93°C. Low "
        "temperature, a short 1:2 ratio and gentler pressure keep the cup sweet."
    ),
}

# ── Stage 2 modifier tables ─────────────────────────────────────────────────────

# Freshness windows per roast level: (too_fresh_below_days, stale_above_days).
# Darker roasts are more porous, finish degassing sooner and go stale sooner;
# lighter roasts hold CO2 longer and want a longer rest.
_FRESHNESS: dict[str, tuple[int, int]] = {
    "dark":         (5,  90),
    "medium-dark":  (5,  90),
    "medium":       (8,  60),
    "medium-light": (12, 45),
    "light":        (12, 45),
}

# Process → ratio multiplier shift. Washed is acid-forward → push the ratio wider.
_PROCESS_RATIO_OFFSET: dict[str, float] = {
    "washed": 0.25,
    "natural": 0.25,
    "anaerobic": 0.25,
    "honey": 0.0,
    "other": 0.0,
}

# Process → temperature offset (°C). Fermentation-forward coffees are more
# porous and more soluble, and go boozy/medicinal when pushed hot.
_PROCESS_TEMP_OFFSET: dict[str, float] = {
    "natural": -1.0,
    "anaerobic": -1.0,
    "washed": 0.0,
    "honey": -0.5,
    "other": 0.0,
}

# Confidence thresholds on the winning profile's score (0-100). A strong fit is
# "high" on its own; a decent fit that also clearly beats the alternatives is
# too. Near-ties are common and don't by themselves mean low confidence — the
# community library holds several profiles that do nearly the same thing.
_CONFIDENCE_STRONG_SCORE = 75.0
_CONFIDENCE_HIGH_SCORE = 68.0
_CONFIDENCE_HIGH_MARGIN = 6.0
_CONFIDENCE_MEDIUM_SCORE = 55.0

# A shot outside this envelope isn't a result worth reusing.
_PLAUSIBLE_SHOT_SECONDS = (12.0, 90.0)


# ── Library loading ─────────────────────────────────────────────────────────────


def load_profiles(data_dir: pathlib.Path) -> list[dict[str, Any]]:
    """Load all .json profiles from data_dir/profiles/{stock,community}/."""
    profiles = []
    for source in ("stock", "community"):
        d = data_dir / "profiles" / source
        if not d.exists():
            continue
        for f in sorted(d.glob("*.json")):
            try:
                profiles.append(json.loads(f.read_text()))
            except Exception:
                pass
    return profiles


# ── Ratio helpers ───────────────────────────────────────────────────────────────


def _parse_ratio(ratio_str: str) -> float | None:
    """'1:2.5' → 2.5, or None if it isn't a usable ratio.

    Non-positive is None, not a number. "1:0" parses arithmetically to 0.0, which
    would sail through as a real ratio and produce a zero-gram yield — blocked at
    push time by the bounds check, but it should never be recommended in the
    first place. Every caller here takes ratios that ultimately came from a
    person typing.
    """
    try:
        parts = ratio_str.strip().split(":")
        value = float(parts[1]) / float(parts[0])
    except Exception:
        return None
    return value if value > 0 else None


def _format_ratio(multiplier: float) -> str:
    """2.75 → '1:2.75' (trimmed)."""
    m = round(multiplier * 100) / 100
    text = f"{m:.2f}".rstrip("0").rstrip(".")
    return f"1:{text}"


# ── Stage 0: shot history fast path ─────────────────────────────────────────────


def _shot_lookup_ids(coffee: dict[str, Any]) -> list[str]:
    """Ids to look for shots under: the recommendation-time id and the bean slug."""
    from advisor.store import record_slug

    ids = [coffee["id"]]
    if coffee.get("name"):
        slug = record_slug(coffee["name"], coffee.get("roaster", ""))
        if slug not in ids:
            ids.append(slug)
    return ids


def _load_latest_shot(data_dir: pathlib.Path, coffee_id: str) -> dict[str, Any] | None:
    """Return the most recent logged shot for this coffee, or None."""
    path = data_dir / "shots" / f"{coffee_id}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except Exception:
        return None
    shots = data.get("shots") or []
    if not shots:
        return None
    return max(shots, key=lambda s: s.get("timestamp", ""))


def _usable_shot(data_dir: pathlib.Path | None, coffee: dict[str, Any]) -> dict[str, Any] | None:
    """The latest logged shot for this bean, if it's worth repeating.

    A shot that gushed in 9 seconds or stalled for two minutes is a record of
    something going wrong, not a recommendation — the scorer does better. Same
    for anything the capture layer flagged: a truncated shot, or one that spent
    time over the pressure ceiling, is a record of a mishap, and repeating its
    profile would be learning the wrong lesson from it. A shot that merely ended
    with the brew switch still up is not one — see shots.blocking_anomalies. Same for a shot you rated 1 or 2 — the point of the
    fast path is to repeat what worked, not merely what happened last.
    """
    if data_dir is None:
        return None
    for cid in _shot_lookup_ids(coffee):
        shot = _load_latest_shot(data_dir, cid)
        if not shot or not shot.get("profileName"):
            continue
        if shots_mod.blocking_anomalies(shot):
            continue
        rating = shot.get("rating")
        if isinstance(rating, (int, float)) and rating <= 2:
            continue  # you didn't like it; don't hand it back as the answer
        duration = shot.get("durationSeconds")
        low, high = _PLAUSIBLE_SHOT_SECONDS
        if isinstance(duration, (int, float)) and not (low <= duration <= high):
            continue
        return shot
    return None


def _library_source(data_dir: pathlib.Path, shot: dict[str, Any]) -> str:
    """Which local library holds the profile a shot ran on. The shot itself says
    "machine", which nothing can be loaded or pushed from."""
    from advisor import machine

    source, name = shot.get("profileSource") or "", shot["profileName"]
    if machine.load_profile_file(data_dir, source, name) is not None:
        return source
    return machine.profile_source_of(data_dir, name) or "machine"


def _history_note(shot: dict[str, Any]) -> str:
    """Plain sentence describing the shot we're reusing."""
    when = shot.get("timestamp", "a previous session")
    detail = []
    if shot.get("durationSeconds"):
        detail.append(f"{shot['durationSeconds']:g}s")
    if shot.get("finalWeightGrams"):
        detail.append(f"{shot['finalWeightGrams']:g}g out")
    if shot.get("peakPressureBar"):
        detail.append(f"peaking at {shot['peakPressureBar']:.1f} bar")
    tail = f" ({', '.join(detail)})" if detail else ""
    return (
        f"You've already pulled this coffee on '{shot['profileName']}' — {when}{tail}. "
        "Sticking with what you actually ran beats a rule-based guess, so that's the "
        "recommendation; the parameters below are still the engine's."
    )


# ── Stage 2 modifier passes ─────────────────────────────────────────────────────


def _days_off_roast(coffee: dict[str, Any]) -> int | None:
    roast_date_str = coffee.get("roastDate")
    if not roast_date_str:
        return None
    try:
        return (clock.today() - date.fromisoformat(roast_date_str)).days
    except ValueError:
        return None


def _apply_freshness(roast: str, days: int | None, notes: list[str]) -> None:
    """Freshness only explains itself here — the shape it implies is handled by
    the brew intent, so it no longer overrides the profile choice."""
    if days is None:
        return
    too_fresh, stale = _FRESHNESS[roast]
    if days < too_fresh:
        notes.append(
            f"It's only {days} day(s) off roast and still degassing hard, so the match leans "
            f"toward a longer soak to cope with a gassy puck. Expect some channeling regardless — "
            f"it'll settle down around {too_fresh}+ days."
        )
    elif days > stale:
        notes.append(
            f"At {days} days off roast it's past its peak, so temperature comes down 1°C and the "
            f"match prefers a shot that eases off at the end. Expect muted brightness."
        )


def _apply_calibration(data_dir, roast: str, temp: float, ratio_str: str,
                       notes: list[str]) -> tuple[float, str]:
    """Nudge the roast-level base by what this user's own ratings suggest."""
    try:
        temp_offset, ratio_offset = calibrate.roast_offsets(data_dir, roast)
    except Exception:
        return temp, ratio_str      # never let calibration break a recommendation

    # A standing manual offset and the learned one are the same lever, and
    # applying both counts one preference twice: you set -1°C, you rate the
    # resulting shots well, calibration learns -1°C from those ratings, and the
    # total quietly becomes -2°C. Where you have stated a preference for a field,
    # yours is the instruction and the learned figure stands down. Per field, so
    # a temperature preference doesn't silence what your shots say about ratio.
    standing = prefs.active(data_dir)
    set_aside = []
    if standing["temperatureOffsetC"] and temp_offset:
        set_aside.append(f"temperature ({temp_offset:+g}°C)")
        temp_offset = 0.0
    if standing["ratioOffset"] and ratio_offset:
        set_aside.append(f"ratio ({ratio_offset:+g})")
        ratio_offset = 0.0
    if set_aside:
        notes.append(
            f"You've set a standing preference, so what your {roast} shots suggested for "
            f"{' and '.join(set_aside)} is set aside rather than added on top of it."
        )

    if not temp_offset and not ratio_offset:
        return temp, ratio_str

    moved = []
    if temp_offset:
        temp += temp_offset
        moved.append(f"temperature {temp_offset:+g}°C")
    if ratio_offset:
        mult = _parse_ratio(ratio_str)
        if mult is not None:
            ratio_str = _format_ratio(mult + ratio_offset)
            moved.append(f"the ratio out to {ratio_str}")
    if moved:
        notes.append(
            f"Your own {roast} shots move {' and '.join(moved)} from the starting point — "
            f"you've rated that side higher. It's a nudge, not a measurement: a rating covers "
            f"the whole shot, so this is capped and moves in small steps."
        )
    return temp, ratio_str


def _apply_overrides(coffee: dict[str, Any], data_dir, temp: float, ratio_str: str,
                     notes: list[str]) -> tuple[float, str]:
    """Stage 2c — what *you* said, applied after everything the engine worked out.

    The most specific instruction wins outright, per field. A value pinned to the
    bean replaces the computed one and ignores your standing offset: "this bag
    runs at 93" means 93, not 93 minus your global degree. A standing offset
    applies only where the bean pins nothing. Temperature and ratio are decided
    independently, so pinning one leaves the other on the ordinary path.

    Deliberately not folded into `_apply_roaster_ratio`: that weighs the
    *roaster's* opinion and may decline it. Yours is not an opinion to be weighed.
    The engine's hard clamp below still binds, and says so when it bites.
    """
    standing = prefs.active(data_dir)

    pinned_temp = coffee.get("preferredTemperatureC")
    if isinstance(pinned_temp, (int, float)):
        notes.append(f"You've set this bean to {float(pinned_temp):g}°C, so that's what it "
                     f"gets rather than the {temp:g}°C the roast level suggests.")
        temp = float(pinned_temp)
    elif standing["temperatureOffsetC"]:
        temp += standing["temperatureOffsetC"]
        notes.append(f"Your standing preference shifts every recommendation "
                     f"{standing['temperatureOffsetC']:+g}°C, so this one is {temp:g}°C.")

    pinned_ratio = coffee.get("preferredRatio")
    parsed = _parse_ratio(pinned_ratio) if pinned_ratio else None
    if parsed is not None:
        notes.append(f"You've set this bean to {pinned_ratio}, so that's the ratio, not the "
                     f"{ratio_str} the roast level suggests.")
        ratio_str = _format_ratio(parsed)
    elif standing["ratioOffset"]:
        mult = _parse_ratio(ratio_str)
        if mult is not None:
            ratio_str = _format_ratio(mult + standing["ratioOffset"])
            notes.append(f"Your standing preference shifts the ratio "
                         f"{standing['ratioOffset']:+g}, so this one is {ratio_str}.")
    return temp, ratio_str


def _apply_process(coffee: dict[str, Any], temp: float, ratio_str: str, notes: list[str]) -> tuple[float, str]:
    """Process is the weakest-evidenced input, so an unstated process changes nothing."""
    process = coffee.get("process")
    if not process:
        return temp, ratio_str

    temp += _PROCESS_TEMP_OFFSET.get(process, 0.0)
    mult = _parse_ratio(ratio_str)
    offset = _PROCESS_RATIO_OFFSET.get(process, 0.0)
    if mult is not None and offset:
        ratio_str = _format_ratio(mult + offset)

    if process in ("natural", "anaerobic"):
        notes.append(
            f"The {process} process leaves the bean more porous and more soluble, so temperature "
            f"drops 1°C and the ratio widens a little — pushed hot it goes boozy rather than fruity."
        )
    elif process == "honey":
        notes.append("Honey process sits between washed and natural, so temperature comes down half a degree.")
    elif process == "washed":
        notes.append(
            "Washed coffees are cleaner and more acid-forward, so the ratio is pushed a touch "
            "wider to let that brightness read through."
        )
    return temp, ratio_str


# Robusta carries far more chlorogenic acid than arabica, so it reaches
# bitterness and astringency sooner and wants less extraction energy. The
# proposal's figure is -1 to -2 °C per 20 % robusta; we take the gentle end.
ROBUSTA_TEMP_PER_20PC = -1.0


def _apply_robusta(coffee: dict[str, Any], temp: float, notes: list[str]) -> float:
    """Trim temperature for a robusta fraction. Absent or zero changes nothing."""
    pct = coffee.get("robustaPercent")
    if not isinstance(pct, (int, float)) or pct <= 0:
        return temp
    pct = min(100.0, float(pct))
    temp += ROBUSTA_TEMP_PER_20PC * (pct / 20.0)
    notes.append(
        f"At {pct:g}% robusta it carries much more chlorogenic acid than a pure arabica, "
        f"so it turns bitter and drying sooner — temperature comes down accordingly."
    )
    return temp


def _apply_altitude(coffee: dict[str, Any], temp: float, notes: list[str]) -> float:
    alt = coffee.get("altitudeMeters")
    if not isinstance(alt, dict):
        return temp
    lo, hi = alt.get("min"), alt.get("max")
    if lo is not None and lo >= 1500:
        temp += 0.5
        notes.append(
            "High-grown (1500m+) beans are denser and extract more evenly but more slowly — "
            "temperature goes up 0.5°C and the match wants a longer gentle start."
        )
    elif hi is not None and hi <= 1200:
        temp -= 0.5
        notes.append("Lower-grown (≤1200m) beans are softer and extract more easily — trimming temperature 0.5°C.")
    return temp


def _apply_roaster_ratio(coffee: dict[str, Any], ratio_str: str, notes: list[str]) -> str:
    suggested = coffee.get("roasterSuggestedRatio")
    if not suggested:
        return ratio_str
    their_mult = _parse_ratio(suggested)
    our_mult = _parse_ratio(ratio_str)
    if their_mult is None or our_mult is None:
        return ratio_str
    if abs(their_mult - our_mult) <= 0.5:
        notes.append(f"Adopting the roaster's own suggested ratio ({suggested}) — it agrees with the recommendation.")
        return suggested
    notes.append(
        f"The roaster suggests {suggested}, which differs notably from the roast-level "
        f"recommendation ({ratio_str}); keeping {ratio_str}, but the bag's ratio is worth a try."
    )
    return ratio_str


# ── Grind direction ─────────────────────────────────────────────────────────────


# Origins and varieties whose particle behaviour is different enough to change
# where you start on the grinder. Only claims strong enough to act on live here
# — Rao's fines observation on Ethiopian heirloom is the load-bearing one, and
# everything else in the literature's origin lists is flavour description
# rather than an extraction property.
_ORIGIN_GRIND_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("ethiopia", "yirgacheffe", "yirgechefe", "yirgecheffe", "sidamo", "sidama",
         "guji", "heirloom", "harrar", "limu"),
        " Ethiopian heirloom lots throw noticeably more fines than their size suggests, "
        "which clog the bed and channel — start a step coarser than you think it wants.",
    ),
    (
        ("pacamara", "maragogype", "maragogipe"),
        " Pacamara-type beans are large and grind unevenly, so distribution matters more "
        "here than the exact setting.",
    ),
)


def _origin_grind_hint(coffee: dict[str, Any]) -> str:
    """A grind caveat tied to where the bean is from, or "" for most coffees."""
    origin = coffee.get("origin") or {}
    text = " ".join(str(v) for v in (
        origin.get("country", ""), origin.get("region", ""),
        coffee.get("variety", ""), coffee.get("name", ""),
    )).lower()
    for needles, hint in _ORIGIN_GRIND_HINTS:
        if any(n in text for n in needles):
            return hint
    return ""


def _grind_direction(profile_shape: dict[str, Any] | None, roast: str,
                     coffee: dict[str, Any] | None = None) -> str:
    """A hint tied to the profile actually chosen, not to a family label.

    Never says "just go finer": past the peak of the yield-vs-grind curve, finer
    grinds channel and extract *less* (Cameron et al. 2020), so the fallback
    advice on a choked or sour shot is to coarsen.
    """
    origin_hint = _origin_grind_hint(coffee or {})

    if profile_shape is None:
        return "Start at your usual espresso baseline." + origin_hint

    if profile_shape["neverPressurized"]:
        base = ("Notably coarser than your espresso baseline — this profile stays at low pressure "
                "for a long time and will stall on an espresso grind.")
    elif profile_shape["responsiveExits"] >= 1:
        base = ("Start at your baseline; this profile advances on measured pressure and flow, so "
                "it will absorb a grind that isn't quite right and show you which way to move.")
    elif profile_shape["bloomSeconds"] >= 20:
        base = ("At or slightly finer than your baseline — the bloom gives the water time to get "
                "through a tighter puck.")
    else:
        base = "At or near your current baseline."

    if roast in ("light", "medium-light"):
        base += (" If it runs sour or chokes, coarsen before you go finer — past a point, finer "
                 "grinds channel and extract less, not more.")
    return base + origin_hint


# ── The turbo branch ────────────────────────────────────────────────────────────


def _turbo_branch(
    coffee: dict[str, Any],
    profiles: list[dict[str, Any]],
    roast: str,
    temp: float,
    dose: float,
    ratio_str: str,
    days: int | None,
    too_fresh: int,
    stale: int,
) -> dict[str, Any] | None:
    """The best coarse-and-fast profile for this coffee, or None.

    A light roast is the roast that fails in the middle: it wants either a long
    soak that wets a dense puck evenly, or a coarse grind run fast at low
    pressure, where there are few fines to clog and little mechanical stress to
    channel. Scoring only the first meant the second could never be offered, so
    the engine's answer for every light roast was a variation on one idea.

    This is deliberately an *alternative* and never the recommendation. The two
    branches score against different targets, so their numbers are not
    comparable — the branch with the easier intent to satisfy would always
    produce the bigger one, which says nothing about the coffee.
    """
    if "turbo" not in matching.archetypes_for(roast):
        return None
    # A gassy puck run coarse and fast is a gusher. Turbo needs a settled bean.
    if days is not None and days < too_fresh:
        return None

    multiplier = (_parse_ratio(ratio_str) or 2.5) + matching.TURBO_RATIO_OFFSET
    turbo_ratio = _format_ratio(multiplier)
    turbo_yield = round(dose * multiplier, 1)
    intent = matching.brew_intent(
        coffee, roast, temp, turbo_yield, days, too_fresh, stale, archetype="turbo"
    )
    ranked = matching.rank(profiles, intent)
    if not ranked:
        return None
    return {
        "candidate": ranked[0],
        "ratio": turbo_ratio,
        "yieldGrams": turbo_yield,
        "why": (
            f"The other extreme: coarse, fast and capped around "
            f"{ranked[0]['shape']['peakPressureBar']:g} bar instead of soaking the puck. "
            f"Fewer fines to clog the bed and less pressure to channel it, at the cost of "
            f"body. Run it at {turbo_ratio} ({turbo_yield:g}g out) and go two or three steps "
            f"coarser than the recommendation above — on your usual grind it will just choke."
        ),
    }


# ── Main entry point ─────────────────────────────────────────────────────────────


def recipe_for(
    coffee: dict[str, Any],
    data_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Stages 1, 1b and 2: what this coffee wants, before any profile is looked at.

    Split out of `recommend` so the comparison screen (`preview.compare`) grades
    the library against exactly the same target the recommendation is built from.
    Two copies of this pipeline would drift, and then the screen would quietly be
    answering a different question from the engine.

    Returns the brew intent plus the numbers that produced it and the notes
    explaining them.
    """
    roast = coffee["roastLevel"]
    cfg = _STAGE1[roast]
    temp, ratio_str = cfg["temp"], cfg["ratio"]
    notes: list[str] = []

    # Stage 1b: your own shots, where there are enough of them to say anything.
    # This shifts the *base* for this roast level before every other modifier
    # stacks on top, and the hard clamp below still has the last word. See
    # calibrate.py for why the steps are this small.
    temp, ratio_str = _apply_calibration(data_dir, roast, temp, ratio_str, notes)

    # Stage 2: modifiers.
    days = _days_off_roast(coffee)
    too_fresh, stale = _FRESHNESS[roast]
    _apply_freshness(roast, days, notes)
    if days is not None and days > stale:
        temp -= 1.0
    temp, ratio_str = _apply_process(coffee, temp, ratio_str, notes)
    temp = _apply_robusta(coffee, temp, notes)
    temp = _apply_altitude(coffee, temp, notes)
    ratio_str = _apply_roaster_ratio(coffee, ratio_str, notes)

    # Stage 2c: your own overrides, last, so they beat everything the engine
    # worked out — and still before the clamp, which keeps the final word.
    temp, ratio_str = _apply_overrides(coffee, data_dir, temp, ratio_str, notes)

    asked = temp
    temp = round(max(TEMP_HARD_MIN, min(TEMP_HARD_MAX, temp)) * 2) / 2
    if not (TEMP_HARD_MIN <= asked <= TEMP_HARD_MAX):
        # Clamped, and said out loud. A safety limit that silently rewrites your
        # number is worse than one that refuses, because you'd never know.
        notes.append(
            f"{asked:g}°C is outside the {TEMP_HARD_MIN:g}–{TEMP_HARD_MAX:g}°C range this tool "
            f"will recommend, so it's been held at {temp:g}°C. Set it on the machine itself if "
            "you really mean it."
        )
    # Yours beats the roaster's, which beats the default.
    dose = (coffee.get("preferredDoseGrams")
            or coffee.get("roasterSuggestedDoseGrams") or DEFAULT_DOSE_GRAMS)
    ratio_multiplier = _parse_ratio(ratio_str) or 2.5
    yield_grams = round(dose * ratio_multiplier, 1)

    return {
        "roast": roast, "temperatureC": temp, "ratio": ratio_str,
        "doseGrams": dose, "yieldGrams": yield_grams,
        "days": days, "tooFresh": too_fresh, "stale": stale, "notes": notes,
        "intent": matching.brew_intent(coffee, roast, temp, yield_grams,
                                       days, too_fresh, stale),
    }


def recommend(
    coffee: dict[str, Any],
    profiles: list[dict[str, Any]],
    data_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Return a recommendation dict matching schema/recommendation.schema.json."""
    recipe = recipe_for(coffee, data_dir)
    roast, notes = recipe["roast"], recipe["notes"]
    temp, ratio_str = recipe["temperatureC"], recipe["ratio"]
    dose, yield_grams = recipe["doseGrams"], recipe["yieldGrams"]
    days, too_fresh, stale = recipe["days"], recipe["tooFresh"], recipe["stale"]

    # Stage 3: score the whole library against what this coffee wants.
    intent = recipe["intent"]
    ranked = matching.rank(profiles, intent)
    turbo = _turbo_branch(coffee, profiles, roast, temp, dose, ratio_str, days, too_fresh, stale)

    winner = ranked[0] if ranked else None
    # Built before the rationale so the "these two are close" line can name a
    # profile the reader will actually see in the list below it.
    alternatives, close_call = (
        _build_alternatives(ranked, winner["name"], intent, turbo) if winner else ([], None)
    )
    # Margin is measured against the best alternative actually offered, not
    # against a near-clone of the winner that got filtered out of the list.
    runner_up = next((r for r in ranked if r["name"] == close_call), None)
    margin = (winner["score"] - runner_up["score"]) if (winner and runner_up) else 100.0

    # Stage 0: a real logged shot outranks the scorer.
    shot = _usable_shot(data_dir, coffee)

    parts = [_ROAST_RATIONALE[roast]]
    parts.extend(notes)

    if shot:
        confidence = "high"
        rec_profile = {"name": shot["profileName"], "source": _library_source(data_dir, shot)}
        chosen_shape = next((r["shape"] for r in ranked if r["name"] == shot["profileName"]), None)
        parts.insert(0, _history_note(shot))
    elif winner is None:
        confidence = "low"
        chosen_shape = None
        rec_profile = {"name": "No suitable profile in the library", "source": "stock"}
        parts.append(
            "Nothing in the profile library scored as usable for this coffee — run `recommend sync` "
            "to pull the community profiles. The parameters below still apply to whatever you pick."
        )
    else:
        chosen_shape = winner["shape"]
        rec_profile = {"name": winner["name"], "source": winner["source"]}
        if winner["score"] >= _CONFIDENCE_STRONG_SCORE or (
            winner["score"] >= _CONFIDENCE_HIGH_SCORE and margin >= _CONFIDENCE_HIGH_MARGIN
        ):
            confidence = "high"
        elif winner["score"] >= _CONFIDENCE_MEDIUM_SCORE:
            confidence = "medium"
        else:
            confidence = "low"

        reasons = winner["strengths"][:3]
        if reasons:
            joined = reasons[0] if len(reasons) == 1 else ", ".join(reasons[:-1]) + ", and " + reasons[-1]
            parts.append(f"'{winner['name']}' is the closest fit in your library because {joined}.")
        else:
            parts.append(
                f"'{winner['name']}' is the closest fit in your library, though nothing about its "
                f"shape is a strong match — {shape_mod.summarize(winner['shape']).lower()}"
            )
        if winner["weaknesses"]:
            parts.append("The catch: " + winner["weaknesses"][0] + ".")
        if close_call and margin < _CONFIDENCE_HIGH_MARGIN:
            parts.append(
                f"'{close_call}' scored almost identically, so either is a reasonable first shot."
            )

    # Freshness caps confidence regardless of how well a profile scored — the
    # puck itself is the unreliable part.
    if days is not None and days < too_fresh:
        confidence = "low"
    elif days is not None and days > stale and confidence == "high":
        confidence = "medium"

    # Name the other extreme in the prose, not only in the alternatives list —
    # it is the one suggestion that also changes the grind and the ratio, so it
    # needs more than a line in a list to be understood.
    if turbo is not None and turbo["candidate"]["name"] != rec_profile["name"]:
        parts.append(
            f"A {roast} roast is the one that fails in the middle ground, so '{turbo['candidate']['name']}' "
            f"is offered below as the opposite approach — coarse and fast at low pressure instead of "
            f"long and gentle. It needs its own grind and ratio; it isn't a drop-in swap."
        )

    parts.append(f"Suggested parameters: {temp}°C, {dose}g in / {yield_grams}g out ({ratio_str}).")

    result: dict[str, Any] = {
        "coffeeId": coffee["id"],
        "recommendedProfile": rec_profile,
        "suggestedTemperatureC": temp,
        "suggestedDoseGrams": dose,
        "suggestedYieldGrams": yield_grams,
        "suggestedRatio": ratio_str,
        "grindDirection": _grind_direction(chosen_shape, roast, coffee),
        "confidence": confidence,
        "rationale": " ".join(parts),
    }

    if shot:
        # The reused profile displaced the scorer's pick, so re-rank around it.
        alternatives, _ = _build_alternatives(ranked, rec_profile["name"], intent, turbo)
    if alternatives:
        result["alternatives"] = alternatives

    # The profile the intent actually describes, built rather than found. Always
    # offered alongside the library pick, never instead of it — see
    # generate.py. Scored against the same intent so the two numbers mean the
    # same thing and can be put side by side honestly.
    generated = _generated_option(coffee, intent, temp, yield_grams, winner)
    if generated:
        result["generated"] = generated
    return result


def _generated_option(
    coffee: dict[str, Any],
    intent: dict[str, Any],
    temp: float,
    yield_grams: float,
    winner: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """A profile synthesised for this coffee, or None if one can't be built.

    Failure is not an error: a bean with an unusual enough intent can produce
    phases that don't pass generate.self_check, and the right answer then is to
    say nothing rather than to offer something unchecked. The library
    recommendation is unaffected either way.
    """
    from advisor.machine import profile_name_for

    name = profile_name_for(coffee.get("name", ""), coffee.get("roaster", "")) or "Generated"
    try:
        built = generate.build(intent, temp, yield_grams, name)
    except generate.GeneratedProfileError:
        return None

    scored = matching.score(shape_mod.describe(built["profile"]), intent)
    built["score"] = scored["score"]
    built["libraryScore"] = winner["score"] if winner else None
    built["libraryName"] = winner["name"] if winner else None
    return built


def _build_alternatives(
    ranked: list[dict[str, Any]], chosen_name: str, intent: dict[str, Any],
    turbo: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Up to two alternatives, each explained by how it differs from the pick.

    Two of them get a guaranteed slot rather than having to out-score the
    espresso profiles, because both are genuinely different things to try and
    the scoring can't rank them fairly against the pick: a filter-style profile
    for an aromatic light roast, and the turbo branch's winner, which was scored
    against a different intent entirely.
    """
    winner = next((r for r in ranked if r["name"] == chosen_name), None) or (ranked[0] if ranked else None)
    if winner is None:
        return [], None
    alternatives: list[dict[str, Any]] = []
    picked: list[dict[str, Any]] = [winner]
    close_call: str | None = None
    used_reasons: set[str] = set()

    # The other extreme first: it is the alternative most likely to be new.
    if turbo is not None and turbo["candidate"]["name"] != winner["name"]:
        alternatives.append({
            "name": turbo["candidate"]["name"],
            "source": turbo["candidate"]["source"],
            "why": turbo["why"],
        })
        picked.append(turbo["candidate"])

    if intent.get("wantsFilterStyle") and not winner["shape"]["neverPressurized"]:
        filter_style = next(
            (r for r in ranked if r["shape"]["neverPressurized"] and not r["shape"]["isBrewer"]),
            None,
        )
        if filter_style is not None:
            picked.append(filter_style)
            alternatives.append(
                {
                    "name": filter_style["name"],
                    "source": filter_style["source"],
                    "why": (
                        "Never really pressurises — a long, flow-limited, tea-like shot at a wide "
                        "ratio. Worth a try on an aromatic coffee like this one, where clarity "
                        "matters more than crema."
                    ),
                }
            )

    for candidate in ranked:
        if len(alternatives) >= 2:
            break
        if candidate["name"] == winner["name"]:
            continue
        if matching.near_duplicate(candidate, winner):
            continue
        if any(matching.near_duplicate(candidate, prior) for prior in picked):
            continue
        picked.append(candidate)
        # Two near-identical runners-up would otherwise get the same sentence;
        # fall back to describing the second one on its own terms.
        why = matching.differentiator(candidate, winner)
        if why in used_reasons:
            why = shape_mod.summarize(candidate["shape"])
        used_reasons.add(why)
        if close_call is None:
            close_call = candidate["name"]
        alternatives.append({"name": candidate["name"], "source": candidate["source"], "why": why})
    return alternatives, close_call

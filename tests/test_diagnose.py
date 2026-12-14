"""Phase 2 diagnosis tests — synthetic traces, no machine and no real shots.

Each trace is built to exhibit one pattern. The assertions pin *behaviour* (which
change gets recommended, and what must never be recommended), not the specific
thresholds, so retuning a constant against real shots won't cascade into failures.
"""

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from advisor import diagnose  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
BLOOMING = json.loads((ROOT / "data" / "profiles" / "community" / "Blooming_espresso.json").read_text())
HZ = 10.0


def _shot(points, **extra):
    """points: [(pressure, weight)] sampled at 10 Hz."""
    t = [i / HZ for i in range(len(points))]
    trace = {
        "t": t,
        "pressure": [p for p, _ in points],
        "weight": [w for _, w in points],
        "flow": [None] * len(points),          # this firmware sends none
        "temperature": [93.0] * len(points),
    }
    return {
        "durationSeconds": round(t[-1], 1),
        "finalWeightGrams": max(w for _, w in points),
        "peakPressureBar": max(p for p, _ in points),
        "sampleRateHz": HZ,
        "trace": trace,
        **extra,
    }


def _gusher():   # 50g in 14s, pressure never builds
    return _shot([(min(4.0, 0.15 * i), max(0.0, (i - 20) * 0.42)) for i in range(140)])


def _choked():   # 55s, only ~19g out, pressure pinned at 9 bar
    return _shot([(9.0 if i > 40 else i * 0.22, max(0.0, (i - 120) * 0.045)) for i in range(550)])


def _on_target():  # 47g in 32s at ~2 g/s, which is what Blooming espresso commands
    return _shot([(min(7.0, 0.175 * i), max(0.0, (i - 90) * 0.205)) for i in range(320)])


def _channeling():
    """A flow spike with a simultaneous pressure sag — water found a crack."""
    pts = []
    w = 0.0
    for i in range(320):
        p = min(7.0, 0.175 * i)
        rate = 0.205
        if 150 <= i < 170:          # the channel opens
            rate, p = 0.75, p - 2.0
        w += rate if i > 90 else 0.0
        pts.append((p, w))
    return _shot(pts)


# ── flow reconstruction ─────────────────────────────────────────────────────────


def test_flow_is_reconstructed_from_the_weight_curve():
    """The firmware sends no flow; predictive weight differentiates back into it."""
    t = [i / HZ for i in range(50)]
    trace = {"t": t, "weight": [i / HZ * 2.0 for i in range(50)]}  # exactly 2 g/s
    flow = diagnose.derive_flow(trace)
    mid = [f for f in flow[10:-10] if f is not None]
    assert mid, "no flow recovered"
    assert all(abs(f - 2.0) < 0.05 for f in mid), f"expected ~2 g/s, got {mid[:5]}"


def test_flow_handles_a_trace_with_no_weight():
    assert diagnose.derive_flow({"t": [0, 1], "weight": [None, None]}) == [None, None]
    assert diagnose.derive_flow({}) == []


# ── taste extraction ────────────────────────────────────────────────────────────


def test_taste_words_are_mined_from_free_text():
    assert "sour" in diagnose.taste_from_notes("a bit sour and thin")
    assert "thin" in diagnose.taste_from_notes("a bit sour and thin")
    assert "bitter" in diagnose.taste_from_notes("Harsh, ashy finish")
    assert diagnose.taste_from_notes("tastes like coffee") == set()
    assert diagnose.taste_from_notes(None) == set()


# ── the verdicts ────────────────────────────────────────────────────────────────


def test_a_gusher_says_grind_finer():
    d = diagnose.diagnose(_gusher(), BLOOMING, target_yield_grams=45.0)
    assert d["change"] == "grind_finer", d["headline"]
    assert d["evidence"]


def test_a_choked_shot_says_grind_coarser():
    d = diagnose.diagnose(_choked(), BLOOMING, target_yield_grams=45.0)
    assert d["change"] == "grind_coarser", d["headline"]


def test_an_on_target_shot_is_left_alone():
    d = diagnose.diagnose(_on_target(), BLOOMING, target_yield_grams=45.0)
    assert d["change"] is None, d["headline"]


def test_channeling_never_recommends_a_grind_change():
    """domain-knowledge.md is explicit: this is distribution, not grind, and
    grinding finer makes it worse."""
    d = diagnose.diagnose(_channeling(), BLOOMING, target_yield_grams=45.0)
    assert d["change"] == "distribution", d["headline"]
    assert "grind" not in (d["change"] or "")

    # Slow *and* sour is the same story even without a detectable spike.
    slow_sour = diagnose.diagnose(_choked(), BLOOMING, target_yield_grams=45.0)
    assert slow_sour["change"] == "grind_coarser"      # bitter/no-taste path
    slow_sour = diagnose.diagnose({**_choked(), "notes": "really sour"}, BLOOMING,
                                  target_yield_grams=45.0)
    assert slow_sour["change"] == "distribution", slow_sour["headline"]


def test_taste_steers_the_recipe_when_timing_is_already_right():
    on_target = _on_target()
    hot = diagnose.diagnose({**on_target, "notes": "sour"}, BLOOMING, target_yield_grams=45.0)
    assert hot["change"] == "recipe_hotter"
    cool = diagnose.diagnose({**on_target, "notes": "bitter"}, BLOOMING, target_yield_grams=45.0)
    assert cool["change"] == "recipe_cooler"


def test_without_taste_notes_it_says_so_instead_of_guessing():
    d = diagnose.diagnose(_on_target(), BLOOMING, target_yield_grams=45.0)
    assert d["change"] is None
    assert "note" in d["headline"].lower()
    assert d["confidence"] == "low"


def test_the_cameron_guard_stops_a_third_consecutive_finer():
    """Extraction yield vs grind has a peak (Cameron et al. 2020) — past it,
    finer grinds channel and extract less, so repeating the advice can't work."""
    history = [{"diagnosis": {"change": "grind_finer"}}, {"diagnosis": {"change": "grind_finer"}}]
    d = diagnose.diagnose(_gusher(), BLOOMING, target_yield_grams=45.0, history=history)
    assert d["change"] == "dose_or_prep", d["headline"]
    assert any("Cameron" in e or "extract less" in e for e in d["evidence"])

    # One prior "finer" is still fine to repeat.
    d1 = diagnose.diagnose(_gusher(), BLOOMING, target_yield_grams=45.0,
                           history=[{"diagnosis": {"change": "grind_finer"}}])
    assert d1["change"] == "grind_finer"


def test_a_shot_with_no_weight_is_not_diagnosed():
    dead = _shot([(9.0, 0.0)] * 200)
    d = diagnose.diagnose(dead, BLOOMING, target_yield_grams=45.0)
    assert d["change"] is None
    assert d["confidence"] == "low"


def test_a_flagged_shot_is_not_diagnosed():
    d = diagnose.diagnose({**_gusher(), "anomalies": ["truncated"]}, BLOOMING)
    assert d["change"] is None
    assert "flagged" in d["headline"].lower()


def test_only_recipe_verdicts_get_pushable_parameters():
    """The asymmetry the UI depends on: a temperature or ratio change is
    something the app can push, a grind change is something you do at the
    grinder. A push button on 'grind finer' would be theatre."""
    on_target = _on_target()
    on_target["targetTemperatureC"] = 93.0

    hot = diagnose.diagnose({**on_target, "notes": "sour"}, BLOOMING, target_yield_grams=45.0)
    assert hot["change"] == "recipe_hotter"
    assert hot["suggested"]["temperature"] == 94.0
    assert hot["suggested"]["from"]["temperature"] == 93.0

    cool = diagnose.diagnose({**on_target, "notes": "bitter"}, BLOOMING, target_yield_grams=45.0)
    assert cool["suggested"]["temperature"] == 92.0

    thin = diagnose.diagnose({**on_target, "notes": "thin"}, BLOOMING, target_yield_grams=45.0)
    assert thin["change"] == "recipe_shorter" and thin["suggested"]["yieldGrams"] < thin["facts"]["yieldGrams"]

    # Nothing pushable for the mechanical fixes.
    for shot, note in ((_gusher(), "sour"), (_choked(), "bitter"), (_channeling(), None)):
        d = diagnose.diagnose({**shot, "targetTemperatureC": 93.0, "notes": note},
                              BLOOMING, target_yield_grams=45.0)
        assert "suggested" not in d, f"{d['change']} must not offer a push"

    # Unknown setpoint -> say what to do, don't invent a number.
    no_setpoint = diagnose.diagnose({**_on_target(), "notes": "sour"}, BLOOMING, target_yield_grams=45.0)
    assert no_setpoint["change"] == "recipe_hotter" and "suggested" not in no_setpoint


def test_the_stored_verdict_keeps_its_pushable_parameters():
    """web/cli persist the diagnosis onto the shot; dropping `suggested` there
    silently removes the push button, which is how it broke the first time."""
    import ast

    for name in ("web.py", "cli.py"):
        src = (ROOT / "src" / "advisor" / name).read_text()
        assert '"suggested"' in src, f"{name} does not persist suggested"


# ── taste that the grinder cannot fix ───────────────────────────────────────────


def test_sour_and_bitter_together_is_channeling_not_a_recipe_change():
    """The single most valuable diagnostic rule in the literature, and the one
    this used to get backwards: part of the puck over-extracted while the rest
    barely extracted. No grind move fixes it — finer cures the sour and worsens
    the bitter, coarser does the reverse — and *raising the temperature*, which
    is what the on-time branch used to do (it tested "sour" first), makes the
    bitter half worse for nothing."""
    shot = _on_target()
    shot["notes"] = "sour and bitter at the same time, weirdly"
    d = diagnose.diagnose(shot, BLOOMING)
    assert d["change"] == "distribution", d["change"]
    assert d["change"] != "recipe_hotter"
    assert "sour and bitter" in " ".join(d["evidence"]).lower()

    # ...and it must not need the trace to agree: this shot has no flow spike.
    assert diagnose.summarize(shot, BLOOMING)["channeling"] is False


def test_a_blend_gets_the_split_qualified_rather_than_blamed_on_prep():
    """Components of different density dial in at different grinds, so a blend
    can taste split with nothing wrong with the puck. Same verdict, honest
    caveat."""
    shot = _on_target()
    shot["notes"] = "sour and bitter"
    plain = diagnose.diagnose(shot, BLOOMING, coffee={"name": "Single"})
    blend = diagnose.diagnose(shot, BLOOMING, coffee={"name": "House", "isBlend": True})
    assert plain["change"] == blend["change"] == "distribution"
    assert not any("blend" in e.lower() for e in plain["evidence"])
    assert any("blend" in e.lower() for e in blend["evidence"])


def test_astringency_asks_for_coarser_not_cooler():
    """Astringency is a drying mouthfeel from fines and oxidised lipids, not an
    over-extracted taste. It used to be a synonym for "bitter", which sent an
    on-time astringent shot to recipe_cooler — the one move that cannot help."""
    shot = _on_target()
    shot["notes"] = "really astringent, dries my mouth out"
    d = diagnose.diagnose(shot, BLOOMING)
    assert d["change"] == "grind_coarser", d["change"]
    assert d["change"] != "recipe_cooler"

    # An astringent *slow* shot was already told to coarsen; that must not change.
    slow = _choked()
    slow["notes"] = "astringent"
    assert diagnose.diagnose(slow, BLOOMING)["change"] == "grind_coarser"

    # And plain bitterness still means cooler, so the split didn't swallow it.
    bitter = _on_target()
    bitter["notes"] = "bitter"
    assert diagnose.diagnose(bitter, BLOOMING)["change"] == "recipe_cooler"


def test_flat_and_papery_stop_the_advice_instead_of_redirecting_it():
    """Neither is an extraction fault: flat is water alkalinity or a baked
    roast, papery is oxidised coffee. Sending you to the grinder for either
    wastes a bag."""
    flat = _on_target()
    flat["notes"] = "flat and dull, no life to it"
    d = diagnose.diagnose(flat, BLOOMING)
    assert d["change"] is None
    assert "water" in " ".join(d["evidence"]).lower()

    stale = _on_target()
    stale["notes"] = "papery, tastes like cardboard"
    d = diagnose.diagnose(stale, BLOOMING, coffee={"roastDate": "2020-01-01"})
    assert d["change"] is None
    assert any("off roast" in e for e in d["evidence"])


def test_astringent_is_no_longer_a_synonym_for_bitter():
    assert diagnose.taste_from_notes("astringent") == {"astringent"}
    assert diagnose.taste_from_notes("bitter") == {"bitter"}
    assert diagnose.taste_from_notes("papery") == {"stale"}
    assert diagnose.taste_from_notes("flat") == {"flat"}


def test_taste_words_are_whole_words_and_not_denied_ones():
    read = diagnose.taste_from_notes
    assert read("Nothing wrong, lovely") == {"good"}
    assert read("started well") == set()
    for denied in ("not bitter", "not so bitter", "wasn't too bitter", "wasn’t bitter",
                   "no bitterness", "not sour or bitter", "not at all bitter"):
        assert read(denied) == set(), denied
    assert read("not sour but bitter") == {"bitter"}
    assert read("burnt bitter") == {"bitter"}
    assert read("not bitter at first, then bitter") == {"bitter"}
    assert read("under-extracted") == read("underextracted") == {"sour"}
    assert read("thinner, some sourness") == {"thin", "sour"}


def _run():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL  {fn.__name__}: {exc}")
    print(f"\n{len(fns) - failed}/{len(fns)} diagnose tests passed.")
    return failed == 0


if __name__ == "__main__":
    sys.exit(0 if _run() else 1)


def test_a_preinfusion_fill_is_not_the_commanded_extraction_flow():
    """The first real shot this tool ever measured was judged "it choked" because
    the profile opens with a 9 ml/s fill, blooms, and then runs the whole
    extraction on pressure. Taking "the last flow phase" read that fill as the
    command and compared water going in during preinfusion against coffee coming
    out during extraction."""
    pressure_body = {"phases": [
        {"type": "flow", "target": 9.0},      # preinfusion fill
        {"type": "flow", "target": 0.0},      # bloom
        {"type": "pressure", "target": 9.0},
        {"type": "pressure", "target": 3.0},  # the body: pressure-controlled
    ]}
    assert diagnose._commanded_flow(pressure_body) is None

    flow_body = {"phases": [
        {"type": "flow", "target": 9.0},
        {"type": "flow", "target": 0.0},      # bloom
        {"type": "pressure", "target": 9.0},  # a ramp...
        {"type": "flow", "target": 2.0},      # ...into a flow-controlled body
    ]}
    assert diagnose._commanded_flow(flow_body) == 2.0

    assert diagnose._commanded_flow(None) is None
    assert diagnose._commanded_flow({"phases": []}) is None


def test_timing_is_judged_on_the_extraction_not_the_bloom():
    """A profile that soaks for 10 s makes every shot on it 10 s longer. Judging
    the total against a 45 s "too slow" line blames the grinder for a decision
    the profile author made."""
    n = 60
    trace = {"t": [i for i in range(n)],
             "pressure": [9.0] * n,
             "weight": [0.0] * 5 + [(i - 5) * 1.2 for i in range(5, n)]}
    shot = {"durationSeconds": 46.0, "yieldGrams": 49.9, "finalWeightGrams": 49.9,
            "trace": trace}
    facts = diagnose.summarize(shot)
    assert facts["extractionSeconds"] and facts["extractionSeconds"] < facts["durationSeconds"]
    # 46 s total is past the 45 s line; the 41-odd seconds that mattered are not.
    assert diagnose._is_slow(facts, None) is False
    assert diagnose._clock(facts) == facts["extractionSeconds"]

    # Nothing ever dripped: fall back to the total, which is its own answer.
    assert diagnose._clock({"extractionSeconds": None, "durationSeconds": 46.0}) == 46.0

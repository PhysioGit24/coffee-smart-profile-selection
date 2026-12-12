"""Roast-level colorimetry, driven by synthetic images built in-test.

No camera, no image library, no files: every test renders a pixel buffer
directly, so the whole measurement pipeline runs anywhere the rest of the suite
does. Run directly (`python tests/test_roast.py`) or via tests/run_all.py.

**The gate is `test_the_same_coffee_measures_the_same_under_any_light`.** It is
the reason this module exists rather than an image classifier: one surface,
rendered under tungsten, daylight, shade, dim and bright, must come back with the
same normalised L*. If that fails, every number the module produces is a
confident fiction and nothing else here is worth reading.
"""

import math
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from advisor import colorimetry as C  # noqa: E402
from advisor import roast  # noqa: E402

# Illuminant *colours* as linear per-channel gains, plus how much headroom the
# photographer left — the fraction of full scale the card's brightest channel
# lands on. Exposure is derived from that rather than given directly, because
# what matters is the photographer following the protocol, not the lamp.
#
# This is not incidental. A white card sits at L*~96, and under tungsten its red
# channel reaches 1.03x full scale at nominal exposure — it clips before anything
# else in the frame does. That is exactly why the protocol says -0.3 to -0.7 EV,
# and why a clipped card is refused rather than measured.
ILLUMINANTS = {
    "tungsten":    ((1.35, 1.00, 0.62), 0.90),   # warm indoor
    "daylight":    ((1.00, 1.00, 1.00), 0.92),   # the reference case
    "shade":       ((0.86, 0.97, 1.28), 0.88),   # cool and blue
    "dim":         ((1.05, 1.00, 0.95), 0.55),   # well under-exposed
    "bright":      ((1.02, 1.00, 0.98), 0.93),   # right up against the ceiling
    "fluorescent": ((1.12, 1.06, 0.88), 0.80),   # green-ish cast
}


def _exposure_for(colour, headroom, card_lstar=96.0):
    """The exposure a photographer shooting to the protocol would have used:
    enough to be bright, not so much that the card blows."""
    card_linear = C.xyz_to_linear(C.lab_to_xyz((card_lstar, 0.0, 0.0)))
    brightest = max(v * g for v, g in zip(card_linear, colour))
    return headroom / brightest


def _render(coffee_lstar, illuminant, *, card_lstar=96.0, width=120, height=90,
            texture=2.0, coffee_ab=(9.0, 14.0), specular=0.0, card=True,
            seed=1234):
    """A synthetic frame: a card strip on the left, a bed of grounds on the right.

    Built in L*a*b* so the *scene* is defined in absolute terms, then pushed
    through the illuminant into 8-bit sRGB — which is what a camera hands you and
    what the module has to undo.
    """
    colour, headroom = illuminant
    r_gain, g_gain, b_gain = colour
    exposure = _exposure_for(colour, headroom, card_lstar)
    rng = seed
    pixels = []
    card_x = int(width * 0.30)

    for y in range(height):
        for x in range(width):
            rng = (1103515245 * rng + 12345) % (1 << 31)
            jitter = ((rng >> 16) % 1000) / 1000.0 - 0.5

            if card and x < card_x:
                lab = (card_lstar + jitter * 0.4, 0.0, 0.0)
            else:
                lstar = coffee_lstar + jitter * texture
                rng = (1103515245 * rng + 12345) % (1 << 31)
                if specular and ((rng >> 16) % 1000) / 1000.0 < specular:
                    lstar = coffee_lstar + 28.0      # an oil highlight
                lab = (lstar, coffee_ab[0], coffee_ab[1])

            linear = C.xyz_to_linear(C.lab_to_xyz(lab))
            lit = (linear[0] * r_gain * exposure,
                   linear[1] * g_gain * exposure,
                   linear[2] * b_gain * exposure)
            pixels.append(C.linear_to_rgb8(lit))

    return roast.Image(width, height, pixels)


# ── the gate ───────────────────────────────────────────────────────────────────


def test_the_same_coffee_measures_the_same_under_any_light():
    """One surface, six illuminants, one answer.

    This is the whole premise. A light roast under tungsten photographs darker
    than a dark roast in daylight, so if normalisation doesn't hold, comparing
    two photos is meaningless and every other number here is theatre.
    """
    readings = {}
    for name, illuminant in ILLUMINANTS.items():
        image = _render(coffee_lstar=30.0, illuminant=illuminant)
        readings[name] = roast.measure(image)["medianLStar"]

    spread = max(readings.values()) - min(readings.values())
    assert spread <= 1.0, (
        f"normalised L* varies by {spread:.2f} across illuminants — the white "
        f"balance is not holding: {readings}"
    )
    # ...and it must land on the truth, not merely agree with itself.
    for name, value in readings.items():
        assert abs(value - 30.0) <= 1.5, f"{name} measured L*={value:.2f}, scene was 30.0"


def test_uncorrected_pixels_really_would_disagree():
    """The control for the gate, so it can't pass as a no-op.

    Note how strong the test conditions already are: these frames were all
    exposed to put the card near full scale, which is itself a partial
    correction. Even so the raw numbers disagree by more than the width of a
    roast bucket — about 3.7 L* — so reading them straight would misname a roast
    by a level or two. With a photographer who *didn't* expose to the card it is
    far worse.
    """
    raw = []
    for illuminant in ILLUMINANTS.values():
        image = _render(coffee_lstar=30.0, illuminant=illuminant)
        work = roast.downsample(image)
        card = roast.find_card(work)
        coffee = roast.find_coffee(work, card)
        # Straight sRGB L*, no normalisation.
        raw.append(roast._median([C.rgb8_to_lab(work.pixels[i])[0] for i in coffee]))

    bucket_width_lstar = (roast.DEFAULT_LIGHT_LSTAR - roast.DEFAULT_DARK_LSTAR) / len(roast.BUCKETS)
    spread = max(raw) - min(raw)
    assert spread > bucket_width_lstar, (
        f"raw spread {spread:.1f} is under one bucket ({bucket_width_lstar:.1f} L*), "
        f"so this control proves nothing: {raw}")

    # And the corrected numbers must be dramatically tighter than the raw ones.
    corrected = [roast.measure(_render(30.0, i))["medianLStar"] for i in ILLUMINANTS.values()]
    assert (max(corrected) - min(corrected)) < spread / 5.0, (raw, corrected)


# ── ordering, refusals, robustness ─────────────────────────────────────────────


def test_a_light_to_dark_series_scores_monotonically():
    scores, lstars = [], []
    for lstar in (42.0, 37.0, 32.0, 27.0, 22.0, 18.0):
        reading = roast.read(_render(lstar, ILLUMINANTS["tungsten"]))
        lstars.append(reading["medianLStar"])
        scores.append(reading["score"])
    assert all(b < a for a, b in zip(lstars, lstars[1:])), lstars
    assert all(b < a for a, b in zip(scores, scores[1:])), scores
    assert scores[0] > 80 and scores[-1] < 20, scores


def test_buckets_run_light_to_dark_in_order():
    buckets = [roast.bucket_for(s) for s in (2, 20, 38, 52, 68, 85, 98)]
    assert buckets == list(roast.BUCKETS), buckets
    assert roast.roast_level_for("very light") == "light"
    assert roast.roast_level_for("very dark") == "dark"
    from advisor.coffee_input import VALID_ROAST_LEVELS
    for bucket in roast.BUCKETS:
        assert roast.roast_level_for(bucket) in VALID_ROAST_LEVELS


def test_a_frame_with_no_card_is_refused_not_scored():
    """The rule the whole design rests on: no card, no number."""
    image = _render(30.0, ILLUMINANTS["daylight"], card=False)
    try:
        roast.measure(image)
    except roast.RoastError as exc:
        assert "card" in str(exc).lower(), exc
        return
    raise AssertionError("a frame with no reference card was scored anyway")


def test_a_blown_out_card_is_refused_too():
    """A clipped card still looks like a card while its real brightness is
    unknowable — the exposure anchor is gone and the failure is invisible. This
    is the hazard of a white card specifically, so it must be caught."""
    image = _render(30.0, ((1.0, 1.0, 1.0), 1.6))   # blown past full scale
    try:
        roast.measure(image)
    except roast.RoastError as exc:
        assert "blown" in str(exc).lower() or "clipped" in str(exc).lower(), exc
        assert "EV" in str(exc), "the error should say how to fix it"
        return
    raise AssertionError("a clipped reference card was accepted")


def test_heavy_specular_highlights_do_not_move_the_median():
    """Oil sheen is a real dark-roast signal, but it must be reported as its own
    number rather than dragging the lightness up."""
    matte = roast.measure(_render(26.0, ILLUMINANTS["daylight"], specular=0.0))
    oily = roast.measure(_render(26.0, ILLUMINANTS["daylight"], specular=0.22))

    assert abs(oily["medianLStar"] - matte["medianLStar"]) <= 1.0, (
        f"highlights moved the median: {matte['medianLStar']} -> {oily['medianLStar']}")
    assert oily["specularFraction"] > 0.10, oily["specularFraction"]
    assert matte["specularFraction"] < 0.02, matte["specularFraction"]


def test_an_uneven_bed_is_reported_as_uneven():
    even = roast.measure(_render(30.0, ILLUMINANTS["daylight"], texture=1.0))
    patchy = roast.measure(_render(30.0, ILLUMINANTS["daylight"], texture=30.0))
    assert patchy["lStarIqr"] > even["lStarIqr"] * 2, (even["lStarIqr"], patchy["lStarIqr"])
    assert roast.score(patchy)["confidence"] < roast.score(even)["confidence"]


def test_the_orange_brown_axis_is_measured():
    reading = roast.measure(_render(30.0, ILLUMINANTS["shade"], coffee_ab=(9.0, 14.0)))
    assert abs(reading["medianAStar"] - 9.0) <= 2.0, reading["medianAStar"]
    assert abs(reading["medianBStar"] - 14.0) <= 2.0, reading["medianBStar"]


# ── confidence and references ──────────────────────────────────────────────────


def _reference(lstar, score_value, sample_type="grounds", trusted=True):
    return {"medianLStar": lstar, "score": score_value,
            "sampleType": sample_type, "trusted": trusted}


def test_without_references_it_still_scores_but_says_it_is_uncalibrated():
    reading = roast.read(_render(30.0, ILLUMINANTS["daylight"]))
    assert reading["calibrated"] is False
    assert reading["confidence"] <= 0.45, reading["confidence"]
    assert any("no reference" in n for n in reading["confidenceNotes"]), reading


def test_a_sample_outside_the_reference_range_is_flagged_low_confidence():
    refs = [_reference(28.0, 40.0), _reference(32.0, 60.0), _reference(36.0, 80.0)]
    inside = roast.score({"medianLStar": 30.0, "sampleType": "grounds",
                          "card": {"marginal": False}, "coffeeAreaFraction": 0.5,
                          "lStarIqr": 3.0}, refs)
    outside = roast.score({"medianLStar": 12.0, "sampleType": "grounds",
                           "card": {"marginal": False}, "coffeeAreaFraction": 0.5,
                           "lStarIqr": 3.0}, refs)
    assert inside["calibrated"] and outside["calibrated"]
    assert outside["confidence"] < inside["confidence"], (inside, outside)
    assert any("outside the range" in n for n in outside["confidenceNotes"]), outside


def test_a_marginal_card_costs_confidence():
    good = {"medianLStar": 30.0, "sampleType": "grounds", "card": {"marginal": False},
            "coffeeAreaFraction": 0.5, "lStarIqr": 3.0}
    poor = {**good, "card": {"marginal": True}}
    refs = [_reference(28.0, 40.0), _reference(32.0, 60.0), _reference(36.0, 80.0)]
    assert roast.score(poor, refs)["confidence"] < roast.score(good, refs)["confidence"]
    assert any("card" in n for n in roast.score(poor, refs)["confidenceNotes"])


def test_references_of_the_other_sample_type_are_never_used():
    """Grounds and beans are not the same measurement. Beans give specular
    highlights, inter-bean shadows and random orientation; a bean L* and a
    grounds L* are different quantities that happen to share a unit."""
    grounds_refs = [_reference(28.0, 40.0), _reference(32.0, 60.0), _reference(36.0, 80.0)]
    beans = {"medianLStar": 30.0, "sampleType": "beans", "card": {"marginal": False},
             "coffeeAreaFraction": 0.5, "lStarIqr": 3.0}
    result = roast.score(beans, grounds_refs)
    assert result["referencesUsed"] == 0, result
    assert result["calibrated"] is False


def test_untrusted_web_images_never_reach_the_score():
    """Their lighting is unknown and their labels are one roaster's opinion — a
    bag labelled light roast can have medium-brown beans. They are an ordering
    check, never an anchor."""
    trusted = [_reference(28.0, 40.0), _reference(32.0, 60.0), _reference(36.0, 80.0)]
    liars = [_reference(28.0, 95.0, trusted=False), _reference(32.0, 5.0, trusted=False)]
    sample = {"medianLStar": 30.0, "sampleType": "grounds", "card": {"marginal": False},
              "coffeeAreaFraction": 0.5, "lStarIqr": 3.0}
    assert roast.score(sample, trusted) == roast.score(sample, trusted + liars)


def test_stored_untrusted_records_are_marked_and_kept_apart():
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        roast.save_reference(d, {"label": "mine", "medianLStar": 30.0, "score": 50.0,
                                 "sampleType": "grounds"})
        roast.save_untrusted(d, {"label": "off the web", "medianLStar": 30.0,
                                 "score": 99.0, "sampleType": "grounds"})
        refs = roast.load_references(d)
        assert len(refs) == 1 and refs[0]["label"] == "mine"
        assert all(r["trusted"] for r in refs)
        untrusted = roast.list_untrusted(d)
        assert len(untrusted) == 1 and untrusted[0]["trusted"] is False
        assert untrusted[0]["excludedFromScoring"]


# ── the colour maths underneath ────────────────────────────────────────────────


def test_lab_hits_its_known_anchors():
    # Not exact equality: the published sRGB luminance row sums to 1.0000001, so
    # pure white lands on 100.0000039. A ten-thousandth of a unit is far below
    # both perceptual and 8-bit resolution.
    assert abs(C.rgb8_to_lab((255, 255, 255))[0] - 100.0) < 1e-4
    assert abs(C.rgb8_to_lab((128, 128, 128))[0] - 53.585) < 0.01
    assert C.rgb8_to_lab((0, 0, 0))[0] == 0.0
    for grey in ((255, 255, 255), (128, 128, 128), (32, 32, 32)):
        lab = C.rgb8_to_lab(grey)
        # Not exactly zero: the sRGB matrix rows don't sum to the white point to
        # the last bit. A thousandth of a unit is far below anything visible.
        assert abs(lab[1]) < 1e-3 and abs(lab[2]) < 1e-3, lab
    assert C.lab_to_rgb8((96.0, 0.0, 0.0)) == (243, 243, 243)


def test_srgb_and_lab_round_trip():
    for pixel in ((0, 0, 0), (255, 255, 255), (128, 64, 32), (10, 200, 90), (243, 243, 243)):
        back = C.lab_to_rgb8(C.rgb8_to_lab(pixel))
        assert max(abs(a - b) for a, b in zip(pixel, back)) <= 1, (pixel, back)


def test_white_balance_neutralises_a_cast():
    lit = tuple(v * g for v, g in zip(C.rgb8_to_linear((243, 243, 243)), (1.35, 1.0, 0.62)))
    gains = C.white_balance_gains(lit)  # type: ignore[arg-type]
    corrected = tuple(v * g for v, g in zip(lit, gains))
    lab = C.linear_to_lab(corrected)  # type: ignore[arg-type]
    assert C.chroma(lab) < 0.5, lab

    exposure = C.exposure_gain(lit, gains, 96.0)  # type: ignore[arg-type]
    anchored = C.linear_to_lab(tuple(v * g * exposure for v, g in zip(lit, gains)))  # type: ignore[arg-type]
    assert abs(anchored[0] - 96.0) < 0.1, anchored


def test_a_black_or_green_free_card_is_rejected_rather_than_dividing_by_zero():
    for bad in ((0.0, 0.0, 0.0), (0.4, 0.0, 0.4)):
        try:
            gains = C.white_balance_gains(bad)
            C.exposure_gain(bad, gains, 96.0)
        except ValueError:
            continue
        raise AssertionError(f"{bad} should not be usable as a reference card")


def test_load_image_without_pillow_says_how_to_fix_it():
    """The decode is the only part that needs a library, and its absence must
    read as an instruction rather than an ImportError traceback."""
    import ast

    src = (pathlib.Path(__file__).resolve().parent.parent
           / "src" / "advisor" / "roast.py").read_text()
    fn = next(n for n in ast.walk(ast.parse(src))
              if isinstance(n, ast.FunctionDef) and n.name == "load_image")
    body = ast.unparse(fn)
    assert "RoastError" in body and "[roast]" in body, body[:400]
    # ...and nothing else in the module imports it, so measurement stays pure.
    assert src.count("from PIL import") == 1


def test_measurement_touches_no_network():
    import ast

    banned = {"httpx", "urllib", "socket", "requests",
              "torch", "tensorflow", "cv2", "sklearn", "onnxruntime"}
    for module in ("roast.py", "colorimetry.py"):
        src = (pathlib.Path(__file__).resolve().parent.parent
               / "src" / "advisor" / module).read_text()
        tree = ast.parse(src)
        # Imports, not substrings: the docstrings legitimately name httpx when
        # explaining what the core install is allowed to depend on.
        imported = {(n.module or "").split(".")[0]
                    for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        imported |= {a.name.split(".")[0]
                     for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not (banned & imported), f"{module} imports {banned & imported}"


def _run():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    # The gate first: if illuminant invariance fails, nothing else means anything.
    fns.sort(key=lambda f: f.__name__ != "test_the_same_coffee_measures_the_same_under_any_light")
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception as exc:
            failed += 1
            print(f"  FAIL  {fn.__name__}: {exc or type(exc).__name__}")
    print(f"\n{len(fns) - failed}/{len(fns)} roast tests passed.")
    return failed == 0


if __name__ == "__main__":
    sys.exit(0 if _run() else 1)

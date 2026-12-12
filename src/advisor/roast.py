"""Measure how dark a roast is, from a photograph, by colorimetry.

Roast level is the engine's master variable — `engine._STAGE1` keys temperature
and ratio off it — and until now it has been a word typed off a bag label by a
roaster who may mean something else by "light". This measures it instead.

**This is colorimetry, not image classification, and the difference governs
everything below.** A light roast under tungsten photographs darker than a dark
roast in daylight. Any method that compares raw pixels between frames shot under
different light produces confident numbers that mean nothing, which is worse than
no numbers. So every measurement frame must carry a neutral card of known
lightness: it is photographed under the same light as the coffee, so whatever
colour and brightness it comes out is the illuminant, and dividing that out is
what makes two photos comparable. No card, no score — `measure` raises rather
than degrading to an estimate, the same way `_ShotBuilder._peak` returns None for
a sensor that never reported instead of calling it zero.

The card is also the one part that can fail invisibly. A white balance card sits
at L*~96, just under clipping, and a clipped card still *looks* like a good card
while its true brightness is unknowable — the exposure anchor is destroyed and
every number downstream is wrong with no outward sign. That is refused too.

Everything here is classical and offline: no model, no download, no network. The
module never opens a file either; it works on a plain pixel buffer so the whole
pipeline can be exercised on synthetic images in-test, with the real decoding
(Pillow, an optional extra) confined to `load_image`.
"""

import json
import pathlib
from typing import Any

from advisor import colorimetry as C

# ── capture and detection thresholds ───────────────────────────────────────────

# Work at this size. Detection and medians are unaffected by throwing away
# resolution, and it keeps a 12MP phone photo to about a second of pure Python.
WORK_EDGE_PX = 512

# The card is the brightest large uniform thing in a frame shot to the protocol.
# Deliberately not "the most neutral thing": under a strong cast a *white* card
# photographs orange, so absolute chroma cannot identify it. Brightness can.
CARD_BRIGHT_PERCENTILE = 0.85
CARD_MIN_AREA_FRACTION = 0.015      # smaller than this and it is a highlight, not a card
CARD_MAX_AREA_FRACTION = 0.60       # larger and the "card" is the whole frame
CARD_MIN_CONTRAST_LSTAR = 20.0      # it must clearly outshine the coffee
CARD_FLAT_LSTAR_SD = 6.0            # a card is uniform; above this it is marginal
CARD_CLIP_FRACTION = 0.02           # any more clipped than this and the anchor is gone
CLIP_CHANNEL_VALUE = 250            # 8-bit value at which a channel is called blown

# The coffee is what is left, once it is clearly darker than the card.
COFFEE_MIN_AREA_FRACTION = 0.05
COFFEE_DARKER_BY_LSTAR = 15.0

# Oil sheen: matte grounds sit in a narrow band, a highlight is far above it.
SPECULAR_ABOVE_MEDIAN_LSTAR = 20.0

# The card that ships as the default. A white balance card is L*~96 (sRGB 243).
DEFAULT_CARD_LSTAR = 96.0

# ── the uncalibrated fallback scale ────────────────────────────────────────────
#
# Used only until the user has captured references of their own, and always
# reported with "calibrated": false and a reduced confidence. It exists so the
# tool is useful on the first photo; it is not an anchor, and the numbers either
# side are a documented starting point rather than a measured truth.
DEFAULT_LIGHT_LSTAR = 42.0          # scores 100
DEFAULT_DARK_LSTAR = 16.0           # scores 0

BUCKETS = ("very dark", "dark", "medium-dark", "medium",
           "medium-light", "light", "very light")
# The five the rest of the project speaks (coffee_input.VALID_ROAST_LEVELS), so a
# reading can fill in a coffee record without inventing a second vocabulary.
_BUCKET_TO_ROAST_LEVEL = {
    "very dark": "dark", "dark": "dark", "medium-dark": "medium-dark",
    "medium": "medium", "medium-light": "medium-light",
    "light": "light", "very light": "light",
}

# A printed roast colour card is marked in Agtron Gourmet numbers, which run
# roughly 95 (very light) to 25 (very dark) — same direction as the score here.
# Photographing one patch at a time and passing its printed number anchors the
# scale to a published one instead of to relative captures.
AGTRON_LIGHT = 95.0
AGTRON_DARK = 25.0


def score_from_agtron(agtron: float) -> float:
    """A printed Agtron Gourmet number as a 0-100 score."""
    span = AGTRON_LIGHT - AGTRON_DARK
    return max(0.0, min(100.0, (float(agtron) - AGTRON_DARK) / span * 100.0))


SAMPLE_TYPES = ("grounds", "beans")

MIN_REFERENCES_FOR_FULL_CONFIDENCE = 3


class RoastError(ValueError):
    """A frame that cannot be measured. Always says what to do about it."""


# ── images ─────────────────────────────────────────────────────────────────────


class Image:
    """A plain RGB buffer. No file, no library, no colour management.

    `clipped` marks output pixels where any *source* pixel had a blown channel.
    Downsampling averages clipping away, so it has to be carried along or the
    check for a blown card silently passes on every large photo.
    """

    __slots__ = ("width", "height", "pixels", "clipped")

    def __init__(self, width: int, height: int, pixels: list[tuple[int, int, int]],
                 clipped: list[bool] | None = None) -> None:
        if width <= 0 or height <= 0 or len(pixels) != width * height:
            raise ValueError(f"{width}x{height} does not describe {len(pixels)} pixels")
        self.width, self.height, self.pixels = width, height, pixels
        self.clipped = clipped if clipped is not None else [
            any(c >= CLIP_CHANNEL_VALUE for c in p) for p in pixels]

    def __len__(self) -> int:
        return len(self.pixels)


def downsample(image: Image, max_edge: int = WORK_EDGE_PX) -> Image:
    """Box-average down to `max_edge` on the long side, preserving clip flags."""
    factor = max(1, int(max(image.width, image.height) / max_edge))
    if factor == 1:
        return image
    w, h = max(1, image.width // factor), max(1, image.height // factor)
    pixels: list[tuple[int, int, int]] = []
    clipped: list[bool] = []
    for y in range(h):
        for x in range(w):
            r = g = b = 0
            blown = False
            count = 0
            for dy in range(factor):
                row = (y * factor + dy) * image.width
                for dx in range(factor):
                    idx = row + x * factor + dx
                    if idx >= len(image.pixels):
                        continue
                    px = image.pixels[idx]
                    r += px[0]; g += px[1]; b += px[2]
                    blown = blown or image.clipped[idx]
                    count += 1
            count = count or 1
            pixels.append((r // count, g // count, b // count))
            clipped.append(blown)
    return Image(w, h, pixels, clipped)


def load_image(path) -> Image:
    """Decode a real photo. The only part of this module that needs a library.

    Kept at the edge on purpose: the measurement itself is pure, so the whole
    pipeline is testable on synthetic buffers and the core install stays
    httpx + jsonschema as CLAUDE.md requires.
    """
    try:
        from PIL import Image as PilImage
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise RoastError(
            "Reading photos needs Pillow, which isn't installed. "
            "Install it with:  pip install -e '.[roast]'"
        ) from exc

    with PilImage.open(path) as img:
        rgb = img.convert("RGB")
        return Image(rgb.width, rgb.height, list(rgb.getdata()))


# ── region finding ─────────────────────────────────────────────────────────────


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _median(values: list[float]) -> float:
    return _percentile(values, 0.5)


def _stdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return (sum((v - mean) ** 2 for v in values) / (len(values) - 1)) ** 0.5


def _largest_blob(width: int, height: int, keep: list[bool]) -> list[int]:
    """Indices of the largest 4-connected run of True. Iterative flood fill."""
    seen = [False] * len(keep)
    best: list[int] = []
    for start in range(len(keep)):
        if not keep[start] or seen[start]:
            continue
        stack, blob = [start], []
        seen[start] = True
        while stack:
            idx = stack.pop()
            blob.append(idx)
            x, y = idx % width, idx // width
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if 0 <= nx < width and 0 <= ny < height:
                    n = ny * width + nx
                    if keep[n] and not seen[n]:
                        seen[n] = True
                        stack.append(n)
        if len(blob) > len(best):
            best = blob
    return best


def find_card(image: Image) -> dict[str, Any]:
    """Locate the reference card, or raise saying why it couldn't be.

    Refuses rather than guesses in every failure mode, because a wrong card is
    not a slightly worse measurement — it is a confidently wrong one.
    """
    lstars = [C.rgb8_to_lab(p)[0] for p in image.pixels]
    total = len(lstars)
    threshold = max(_percentile(lstars, CARD_BRIGHT_PERCENTILE), 0.6 * max(lstars))
    blob = _largest_blob(image.width, image.height, [l >= threshold for l in lstars])

    area = len(blob) / total if total else 0.0
    if area < CARD_MIN_AREA_FRACTION:
        raise RoastError(
            "No reference card found in the frame. Every measurement needs a "
            "neutral card in shot — without one the lighting can't be divided "
            "out and any number would be meaningless."
        )
    if area > CARD_MAX_AREA_FRACTION:
        raise RoastError(
            "No reference card found — the brightest region covers most of the "
            "frame, so there is nothing to tell the card from the background. "
            "Photograph the grounds with the card beside them, both in shot."
        )

    in_card = set(blob)
    card_lstars = [lstars[i] for i in blob]
    rest = [lstars[i] for i in range(total) if i not in in_card]
    card_median = _median(card_lstars)
    if rest and card_median - _median(rest) < CARD_MIN_CONTRAST_LSTAR:
        raise RoastError(
            "No reference card found — nothing in the frame is clearly brighter "
            "than everything else. Check the card is in shot and lit the same "
            "way as the coffee."
        )

    clipped = sum(1 for i in blob if image.clipped[i]) / len(blob)
    if clipped > CARD_CLIP_FRACTION:
        raise RoastError(
            f"The reference card is blown out ({clipped * 100:.0f}% of it is "
            "clipped), so its true brightness is unknowable and the exposure "
            "can't be anchored. Re-shoot about half a stop darker (-0.5 EV)."
        )

    mean_linear = [0.0, 0.0, 0.0]
    for i in blob:
        linear = C.rgb8_to_linear(image.pixels[i])
        for c in range(3):
            mean_linear[c] += linear[c]
    mean_linear = [c / len(blob) for c in mean_linear]

    spread = _stdev(card_lstars)
    return {
        "indices": blob,
        "areaFraction": area,
        "medianLStar": card_median,
        "lStarSd": spread,
        "clippedFraction": clipped,
        "meanLinear": tuple(mean_linear),
        # Not a failure, but the card is doing its job less well than it should:
        # a shadow across it, or a fold, spreads its lightness.
        "marginal": spread > CARD_FLAT_LSTAR_SD or area < CARD_MIN_AREA_FRACTION * 2,
    }


def find_coffee(image: Image, card: dict[str, Any]) -> list[int]:
    """The coffee area: the largest region clearly darker than the card."""
    in_card = set(card["indices"])
    ceiling = card["medianLStar"] - COFFEE_DARKER_BY_LSTAR
    keep = [i not in in_card and C.rgb8_to_lab(image.pixels[i])[0] <= ceiling
            for i in range(len(image.pixels))]
    blob = _largest_blob(image.width, image.height, keep)
    if len(blob) / len(image.pixels) < COFFEE_MIN_AREA_FRACTION:
        raise RoastError(
            "Found the card but not enough coffee. Fill more of the frame with "
            "an even, levelled bed of grounds."
        )
    return blob


# ── measurement ────────────────────────────────────────────────────────────────


def measure(image: Image, sample_type: str = "grounds",
            card_lstar: float = DEFAULT_CARD_LSTAR) -> dict[str, Any]:
    """Measure one frame. Raises RoastError if it cannot be measured honestly."""
    if sample_type not in SAMPLE_TYPES:
        raise RoastError(f"sample type must be one of {', '.join(SAMPLE_TYPES)}")

    work = downsample(image)
    card = find_card(work)
    coffee = find_coffee(work, card)

    gains = C.white_balance_gains(card["meanLinear"])
    exposure = C.exposure_gain(card["meanLinear"], gains, card_lstar)

    labs = [C.normalized_lab(work.pixels[i], gains, exposure) for i in coffee]
    lstars = [lab[0] for lab in labs]
    median_l = _median(lstars)

    # Median, not mean, throughout: a stray chaff fleck or a highlight should not
    # move the number, and on a surface this uniform the median is the surface.
    specular = sum(1 for l in lstars if l > median_l + SPECULAR_ABOVE_MEDIAN_LSTAR)

    return {
        "sampleType": sample_type,
        "medianLStar": round(median_l, 2),
        "medianAStar": round(_median([lab[1] for lab in labs]), 2),
        "medianBStar": round(_median([lab[2] for lab in labs]), 2),
        # Spread of lightness across the bed: an unevenly roasted batch, or
        # unevenly ground one, reads wider than a uniform bed.
        "lStarIqr": round(_percentile(lstars, 0.75) - _percentile(lstars, 0.25), 2),
        # Surface oil. A real dark-roast signal that median lightness misses —
        # an oily dark roast and a dry one can share an L*.
        "specularFraction": round(specular / len(lstars), 4),
        "card": {
            "areaFraction": round(card["areaFraction"], 4),
            "lStarSd": round(card["lStarSd"], 2),
            "clippedFraction": round(card["clippedFraction"], 4),
            "assumedLStar": card_lstar,
            "marginal": card["marginal"],
        },
        "coffeeAreaFraction": round(len(coffee) / len(work.pixels), 4),
        "pixelsMeasured": len(coffee),
    }


# ── scoring ────────────────────────────────────────────────────────────────────


def _interpolate(lstar: float, points: list[tuple[float, float]]) -> tuple[float, bool]:
    """Piecewise-linear over (L*, score), sorted. Returns (score, extrapolated)."""
    if len(points) == 1:
        return points[0][1], True
    if lstar <= points[0][0]:
        return points[0][1], lstar < points[0][0]
    if lstar >= points[-1][0]:
        return points[-1][1], lstar > points[-1][0]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 <= lstar <= x1:
            span = x1 - x0
            return (y0 if span == 0 else y0 + (y1 - y0) * (lstar - x0) / span), False
    return points[-1][1], True


def _default_score(lstar: float) -> float:
    span = DEFAULT_LIGHT_LSTAR - DEFAULT_DARK_LSTAR
    return max(0.0, min(100.0, (lstar - DEFAULT_DARK_LSTAR) / span * 100.0))


def bucket_for(score: float) -> str:
    """Score to a named bucket, very dark through very light."""
    index = min(len(BUCKETS) - 1, max(0, int(score / (100.0 / len(BUCKETS)))))
    return BUCKETS[index]


def roast_level_for(bucket: str) -> str:
    """The bucket in the project's own five-level vocabulary."""
    return _BUCKET_TO_ROAST_LEVEL.get(bucket, "medium")


def score(measurement: dict[str, Any],
          references: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Turn a measurement into a score, a bucket and an honest confidence.

    Confidence is a product of named penalties, and each one that fires is
    reported, so a low number always explains itself rather than being a mood.
    """
    references = [r for r in (references or [])
                  if r.get("trusted") and r.get("sampleType") == measurement["sampleType"]
                  and isinstance(r.get("medianLStar"), (int, float))
                  and isinstance(r.get("score"), (int, float))]

    lstar = measurement["medianLStar"]
    notes: list[str] = []
    confidence = 1.0
    extrapolated = False

    if references:
        points = sorted((float(r["medianLStar"]), float(r["score"])) for r in references)
        value, extrapolated = _interpolate(lstar, points)
        calibrated = True
        if len(references) < MIN_REFERENCES_FOR_FULL_CONFIDENCE:
            confidence *= 0.55 + 0.15 * len(references)
            notes.append(f"only {len(references)} reference sample(s) of this type")
    else:
        value = _default_score(lstar)
        calibrated = False
        confidence *= 0.4
        notes.append("no reference samples yet — scored on the shipped default scale, "
                     "which fixes the ordering but not the absolute level")

    if extrapolated:
        confidence *= 0.6
        notes.append("this sample is outside the range your references cover, "
                     "so its score is an extrapolation")
    if measurement["card"]["marginal"]:
        confidence *= 0.7
        notes.append("the reference card is small or unevenly lit, which weakens "
                     "the correction everything else rests on")
    if measurement["coffeeAreaFraction"] < 0.15:
        confidence *= 0.8
        notes.append("only a small part of the frame is coffee")
    if measurement["lStarIqr"] > 12.0:
        confidence *= 0.85
        notes.append(f"the bed is uneven (L* spread {measurement['lStarIqr']:g}), so a "
                     "single number describes it less well")

    value = max(0.0, min(100.0, value))
    name = bucket_for(value)
    return {
        "score": round(value, 1),
        "bucket": name,
        "roastLevel": roast_level_for(name),
        "calibrated": calibrated,
        "confidence": round(max(0.05, min(1.0, confidence)), 2),
        "confidenceNotes": notes,
        "referencesUsed": len(references),
    }


def read(image: Image, sample_type: str = "grounds",
         card_lstar: float = DEFAULT_CARD_LSTAR,
         references: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Measure and score in one step — what the CLI and the web handler call."""
    measurement = measure(image, sample_type, card_lstar)
    return {**measurement, **score(measurement, references)}


# ── storage ────────────────────────────────────────────────────────────────────
#
# Readings and references are plain JSON on disk under data/roast/, like every
# other record in this project (CLAUDE.md: no database for v1).


def _dir(data_dir: pathlib.Path, kind: str) -> pathlib.Path:
    d = data_dir / "roast" / kind
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))


def _read_all(data_dir: pathlib.Path, kind: str) -> list[dict[str, Any]]:
    d = data_dir / "roast" / kind
    out = []
    for f in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            out.append(json.loads(f.read_text()))
        except Exception:
            continue
    return out


def save_reading(data_dir: pathlib.Path, reading: dict[str, Any]) -> str:
    """Store a measurement and return its id."""
    from advisor import clock
    from advisor.sync import _safe_filename

    reading = dict(reading)
    reading.setdefault("measuredAt", clock.now_iso())
    reading["id"] = reading.get("id") or _safe_filename(
        f"{reading['measuredAt']}-{reading['sampleType']}").removesuffix(".json")
    _write(_dir(data_dir, "readings") / f"{reading['id']}.json", reading)
    return reading["id"]


def list_readings(data_dir: pathlib.Path) -> list[dict[str, Any]]:
    return sorted(_read_all(data_dir, "readings"),
                  key=lambda r: r.get("measuredAt", ""), reverse=True)


def save_reference(data_dir: pathlib.Path, reference: dict[str, Any]) -> str:
    """Store a trusted reference sample — one you captured to the protocol."""
    from advisor import clock
    from advisor.sync import _safe_filename

    reference = dict(reference)
    reference["trusted"] = True
    reference.setdefault("measuredAt", clock.now_iso())
    reference["id"] = reference.get("id") or _safe_filename(
        f"{reference.get('label') or reference['measuredAt']}").removesuffix(".json")
    _write(_dir(data_dir, "references") / f"{reference['id']}.json", reference)
    return reference["id"]


def load_references(data_dir: pathlib.Path | None) -> list[dict[str, Any]]:
    """The trusted reference set — and *only* that set.

    Untrusted imports are deliberately not read here. They live under
    data/roast/untrusted/ and never reach `score`. Two independent reasons, both
    fatal on their own:

      Their lighting is unknown. A photo off the web has no reference card in
      it, so it cannot be normalised, and an un-normalised L* is not on the same
      scale as a measured one. Mixing them would corrupt the anchor with numbers
      that are not measurements at all.

      Their labels are unreliable. Roasters disagree about what "light roast"
      means — this project exists partly because a bag labelled light roast has
      beans that look medium brown. A label is one roaster's opinion, not a
      reading.

    They are useful only as a rough check that the ordering looks sane. If you
    are reading this because you want to promote them into scoring: don't. Add
    your own captures instead — that is what `--reference` is for.
    """
    if data_dir is None:
        return []
    return [r for r in _read_all(data_dir, "references") if r.get("trusted")]


def save_untrusted(data_dir: pathlib.Path, record: dict[str, Any]) -> str:
    """Store a labelled image from the web. Never used for scoring — see above."""
    from advisor import clock
    from advisor.sync import _safe_filename

    record = dict(record)
    record["trusted"] = False
    record["excludedFromScoring"] = "unknown lighting, and the label is a roaster's opinion"
    record.setdefault("addedAt", clock.now_iso())
    record["id"] = record.get("id") or _safe_filename(
        record.get("label") or record["addedAt"]).removesuffix(".json")
    _write(_dir(data_dir, "untrusted") / f"{record['id']}.json", record)
    return record["id"]


def list_untrusted(data_dir: pathlib.Path) -> list[dict[str, Any]]:
    return _read_all(data_dir, "untrusted")

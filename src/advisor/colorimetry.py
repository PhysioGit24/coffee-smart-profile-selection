"""sRGB to CIE L*a*b*, and the white-balance step that makes photos comparable.

Pure arithmetic — no I/O, no dependencies, no image decoding. That split is the
point: the colour science can be checked exactly, in-test, without a camera or a
library, and `roast.py` layers pixels on top of it.

Two photos of the same grounds under different light are different numbers. A
light roast under tungsten measures darker than a dark roast in daylight, so
comparing raw pixels across frames produces confident nonsense. The fix is
classical and exact: put a neutral card of known lightness in the frame, use it
to estimate the illuminant, and divide it out before measuring anything. That is
`white_balance_gains` plus `exposure_gain` below, and it is the whole reason a
number from one photo can be set beside a number from another.

Constants are written out rather than imported so they can be read and checked:

  sRGB companding      IEC 61966-2-1 — linear below 0.04045, else
                       ((c + 0.055) / 1.055) ** 2.4
  RGB -> XYZ           the sRGB matrix under D65
  XYZ -> L*a*b*        CIE 15, with the CIE 1976 white point D65 and the
                       standard epsilon/kappa piecewise form
"""

from typing import Any

# sRGB primaries under D65 (IEC 61966-2-1). Rows are X, Y, Z.
_RGB_TO_XYZ = (
    (0.4124564, 0.3575761, 0.1804375),
    (0.2126729, 0.7151522, 0.0721750),
    (0.0193339, 0.1191920, 0.9503041),
)
_XYZ_TO_RGB = (
    (3.2404542, -1.5371385, -0.4985314),
    (-0.9692660, 1.8760108, 0.0415560),
    (0.0556434, -0.2040259, 1.0572252),
)

# D65 white, normalised to Y = 1.
D65 = (0.95047, 1.00000, 1.08883)

# CIE 15 piecewise constants: (6/29)**3 and (29/3)**3 / 100.
_EPSILON = 216.0 / 24389.0
_KAPPA = 24389.0 / 27.0

_SRGB_LINEAR_CUTOFF = 0.04045
_SRGB_GAMMA_CUTOFF = 0.0031308


def srgb_to_linear(channel: float) -> float:
    """One 0-1 sRGB channel to linear light."""
    if channel <= _SRGB_LINEAR_CUTOFF:
        return channel / 12.92
    return ((channel + 0.055) / 1.055) ** 2.4


def linear_to_srgb(value: float) -> float:
    """The inverse. Clamped, because a normalised value can leave the gamut."""
    value = max(0.0, min(1.0, value))
    if value <= _SRGB_GAMMA_CUTOFF:
        return value * 12.92
    return 1.055 * (value ** (1.0 / 2.4)) - 0.055


def rgb8_to_linear(pixel: tuple[int, int, int]) -> tuple[float, float, float]:
    """An 8-bit sRGB pixel to linear RGB in 0-1."""
    return (srgb_to_linear(pixel[0] / 255.0),
            srgb_to_linear(pixel[1] / 255.0),
            srgb_to_linear(pixel[2] / 255.0))


def linear_to_rgb8(linear: tuple[float, float, float]) -> tuple[int, int, int]:
    """Back to 8-bit sRGB, rounded and clamped."""
    return tuple(max(0, min(255, int(round(linear_to_srgb(c) * 255.0))))
                 for c in linear)  # type: ignore[return-value]


def linear_to_xyz(linear: tuple[float, float, float]) -> tuple[float, float, float]:
    return tuple(sum(row[i] * linear[i] for i in range(3)) for row in _RGB_TO_XYZ)  # type: ignore[return-value]


def xyz_to_linear(xyz: tuple[float, float, float]) -> tuple[float, float, float]:
    return tuple(sum(row[i] * xyz[i] for i in range(3)) for row in _XYZ_TO_RGB)  # type: ignore[return-value]


def _f(t: float) -> float:
    return t ** (1.0 / 3.0) if t > _EPSILON else (_KAPPA * t + 16.0) / 116.0


def _f_inv(t: float) -> float:
    cubed = t ** 3
    return cubed if cubed > _EPSILON else (116.0 * t - 16.0) / _KAPPA


def xyz_to_lab(xyz: tuple[float, float, float],
               white: tuple[float, float, float] = D65) -> tuple[float, float, float]:
    fx, fy, fz = (_f(xyz[i] / white[i]) for i in range(3))
    return (116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz))


def lab_to_xyz(lab: tuple[float, float, float],
               white: tuple[float, float, float] = D65) -> tuple[float, float, float]:
    fy = (lab[0] + 16.0) / 116.0
    fx = fy + lab[1] / 500.0
    fz = fy - lab[2] / 200.0
    return tuple(_f_inv(f) * w for f, w in zip((fx, fy, fz), white))  # type: ignore[return-value]


def linear_to_lab(linear: tuple[float, float, float]) -> tuple[float, float, float]:
    return xyz_to_lab(linear_to_xyz(linear))


def rgb8_to_lab(pixel: tuple[int, int, int]) -> tuple[float, float, float]:
    return linear_to_lab(rgb8_to_linear(pixel))


def lab_to_rgb8(lab: tuple[float, float, float]) -> tuple[int, int, int]:
    return linear_to_rgb8(xyz_to_linear(lab_to_xyz(lab)))


def luminance(linear: tuple[float, float, float]) -> float:
    """Relative luminance Y — the middle row of the sRGB matrix."""
    row = _RGB_TO_XYZ[1]
    return row[0] * linear[0] + row[1] * linear[1] + row[2] * linear[2]


def lstar_to_y(lstar: float) -> float:
    """The relative luminance a given L* corresponds to (Y of D65 = 1)."""
    return _f_inv((lstar + 16.0) / 116.0)


# ── the correction itself ──────────────────────────────────────────────────────


def white_balance_gains(card_linear: tuple[float, float, float]) -> tuple[float, float, float]:
    """Per-channel gains that make the reference card neutral (von Kries).

    The card is known to be achromatic, so whatever colour it photographs is the
    illuminant. Scaling R and B to meet G divides that out. Green is the anchor
    because it carries most of the luminance and is the least noisy channel.
    """
    r, g, b = card_linear
    if g <= 0.0:
        raise ValueError("reference card has no green signal to balance against")
    return (g / r if r > 0.0 else 1.0, 1.0, g / b if b > 0.0 else 1.0)


def exposure_gain(card_linear: tuple[float, float, float],
                  gains: tuple[float, float, float],
                  card_lstar: float) -> float:
    """The single factor that puts the balanced card at its known lightness.

    White balance fixes the *colour* of the light; this fixes its *amount*. Both
    are needed: two photos under the same lamp at different exposures still
    disagree until the card is pinned to the L* it actually is.
    """
    balanced = tuple(c * gain for c, gain in zip(card_linear, gains))
    y = luminance(balanced)  # type: ignore[arg-type]
    if y <= 0.0:
        raise ValueError("reference card is black; it cannot anchor an exposure")
    return lstar_to_y(card_lstar) / y


def normalize(pixel: tuple[int, int, int], gains: tuple[float, float, float],
              exposure: float) -> tuple[float, float, float]:
    """One 8-bit pixel to illuminant-corrected linear RGB."""
    linear = rgb8_to_linear(pixel)
    return (linear[0] * gains[0] * exposure,
            linear[1] * gains[1] * exposure,
            linear[2] * gains[2] * exposure)


def normalized_lab(pixel: tuple[int, int, int], gains: tuple[float, float, float],
                   exposure: float) -> tuple[float, float, float]:
    """The measurement: a pixel's L*a*b* after the card has been divided out.

    Deliberately not clamped to the sRGB gamut on the way through. Clamping here
    would quietly compress exactly the highlights and shadows the correction is
    trying to move, and L*a*b* is perfectly well defined outside it.
    """
    return linear_to_lab(normalize(pixel, gains, exposure))


def chroma(lab: tuple[float, float, float]) -> float:
    """Distance from the neutral axis — how far from grey a colour is."""
    return (lab[1] ** 2 + lab[2] ** 2) ** 0.5


def describe(lab: tuple[float, float, float]) -> dict[str, Any]:
    return {"lStar": round(lab[0], 2), "aStar": round(lab[1], 2),
            "bStar": round(lab[2], 2), "chroma": round(chroma(lab), 2)}

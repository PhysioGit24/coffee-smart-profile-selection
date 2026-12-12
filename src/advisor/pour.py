"""Which part of a weight trace is coffee landing in the cup.

A real scale reports everything that happens on it, not just the pour. On this
machine a trace can open with the cup's own weight (250.1 g for three seconds,
until the machine tares), and end with the cup being lifted off (-107 g) or put
back (411 g). Taking the highest reading as the yield filed a 37 g shot as 250 g.

Coffee arrives gradually, and none of those other events do. So the trace is cut
wherever the weight jumps, and the piece that gained the most is the pour.
"""

from typing import Any

# A rise bigger than RISE_G + RISE_RATE_GS * dt is not coffee. The Bluetooth
# scale updates about three times a second and overshoots on each pulse, so real
# pours step by up to 5.5 g between samples. The rate term keeps a gap in the
# samples from turning an ordinary pour into a jump.
RISE_G = 6.0
RISE_RATE_GS = 8.0
# Coffee never leaves the cup; the same overshoot settles back by up to 3 g.
FALL_G = 4.0
# A yield has to have been held this long, so a knock on the cup isn't one.
HOLD_S = 0.4
# Less gained than this and nothing was poured: the reading was left over.
MIN_GAIN_G = 1.0
# The scale glitching for a moment and returning to the same level is one pour.
GLITCH_S = 1.5
GLITCH_G = 3.0


def is_jump(before: float, after: float, dt: float) -> bool:
    """Did the weight change faster than coffee can pour?"""
    step = after - before
    return step < -FALL_G or step > RISE_G + RISE_RATE_GS * max(dt, 0.0)


def _segments(pts: list[tuple[int, float, float]]) -> list[list[tuple[int, float, float]]]:
    segs = [[pts[0]]]
    for a, b in zip(pts, pts[1:]):
        if is_jump(a[2], b[2], b[1] - a[1]):
            segs.append([])
        segs[-1].append(b)
    # Rejoin across a brief glitch, dropping the glitch itself.
    out: list[list[tuple[int, float, float]]] = []
    i = 0
    while i < len(segs):
        seg = list(segs[i])
        j = i + 1
        while j < len(segs) and segs[j][0][1] - seg[-1][1] <= GLITCH_S:
            if j > i + 1 and abs(segs[j][0][2] - seg[-1][2]) <= GLITCH_G:
                seg += segs[j]
                i = j
            j += 1
        out.append(seg)
        i += 1
    return out


def find(t: list[float], weight: list[Any]) -> dict[str, Any] | None:
    """{"start", "end", "yieldGrams"} — sample indexes and the weight reached.

    None when nothing was poured as far as the scale can tell, which is not the
    same as a yield of zero.
    """
    pts = [(i, t[i], float(w)) for i, w in enumerate(weight[:len(t)])
           if isinstance(w, (int, float)) and not isinstance(w, bool)]
    if not pts:
        return None

    best = None
    for seg in _segments(pts):
        floor = min(w for _, _, w in seg)
        last = seg[-1][0]
        top = None
        for i, at, w in seg:
            # Looks past the end of the segment on purpose: a reading followed
            # at once by the cup coming off was the lift starting.
            held = min([w] + [w2 for i2, t2, w2 in pts if i < i2 and t2 <= at + HOLD_S])
            if top is None or held > top:
                top = held
        gain = top - floor
        if gain >= MIN_GAIN_G and (best is None or gain > best[0]):
            # Start at the lowest point, so a slow settle isn't part of it.
            start = next(i for i, _, w in seg if w == floor)
            best = (gain, start, last, top)
    if best is None:
        return None
    return {"start": best[1], "end": best[2], "yieldGrams": round(best[3], 1)}


def clean(t: list[float], weight: list[Any]) -> list[Any]:
    """The weight column with everything that wasn't the pour blanked out.

    Returned unchanged when no pour is found: there is nothing to separate.
    """
    p = find(t, weight)
    if p is None:
        return list(weight)
    return [w if p["start"] <= i <= p["end"] else None for i, w in enumerate(weight)]


def clean_trace(trace: dict[str, Any]) -> dict[str, Any]:
    """A shot's trace with its weight column cleaned. The stored one is untouched."""
    t, weight = trace.get("t") or [], trace.get("weight") or []
    if not t or not weight:
        return trace
    return {**trace, "weight": clean(t, weight)}

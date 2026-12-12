# Capture protocol for roast measurement

Follow this the same way every time. The measurement is a comparison between the
coffee and a reference card photographed under the same light — so consistency of
*procedure* is what makes two readings comparable, more than any setting on the
camera.

If the card can't be found, or is blown out, `recommend roast` refuses and tells
you why. That is deliberate: a wrong number here is worse than no number, because
it would look exactly like a right one.

## What you need

- **A white balance card** (L\*≈96). Any neutral white card sold for photography.
  Keep the same one; don't swap between cards mid-series.
  Using an 18% grey card instead? Pass `--card-lstar 50`.
- **A shallow dish** for the grounds.
- **A phone camera** with exposure compensation.

## The shot

1. **Grind, don't use whole beans.** Beans give specular highlights, shadows
   between them, and random orientation — three sources of variation that have
   nothing to do with roast. Grounds present a flat, uniform surface. The tool
   records which type a sample is and never compares one to the other.
2. **Level the bed.** Fill the dish and draw a straight edge across the top.
   A sloped or heaped surface shades itself and reads darker on one side; the
   `L* spread` figure in the output will tell you if you got it wrong.
3. **Put the card in the same plane as the grounds**, beside the dish, both flat
   on the table. If the card is tilted relative to the coffee it catches a
   different amount of light and the correction it anchors is wrong.
4. **Diffuse indirect light. No flash, no direct sun.** A window with the sun off
   it, or a room light bounced off a ceiling. Hard light throws sharp shadows and
   specular highlights that a median can survive but a small sample cannot.
5. **Camera perpendicular to the surface**, looking straight down. An angle picks
   up gloss.
6. **Fill the frame**: card on one side, grounds on the other, little else. The
   card should be at least a twentieth of the frame, the coffee at least a fifth.
7. **Pull the exposure down: −0.3 to −0.7 EV.** This is the one non-obvious step
   and it matters most. A white card sits just under full scale, and under warm
   indoor light its red channel reaches full scale *before* anything else in the
   frame does. A clipped card has no knowable brightness, so the reading is
   refused. Half a stop down costs nothing and prevents it.
8. **Don't edit the photo.** No filters, no auto-enhance, no HDR merge. The tool
   needs the camera's own rendering; anything that has already "corrected" the
   colour has destroyed the thing being measured.

## Building your reference set

Scoring is anchored to samples you capture yourself. Until you have some, the
tool uses a shipped default scale — it gets the *ordering* right but not the
absolute level, and it says so on every reading (`confidence 0.40`,
"uncalibrated").

```bash
recommend roast light-bag.png  --reference --label "Light bag"  --agtron 88
recommend roast medium-bag.png --reference --label "Medium bag" --agtron 60
recommend roast dark-bag.png   --reference --label "Dark bag"   --agtron 38
```

Three spread across the range is enough to stop the confidence penalty. More,
and more evenly spread, is better — a sample outside the range your references
cover is scored by extrapolation and flagged as such.

**With a printed roast colour card**, photograph one patch at a time with your
white card in shot, and pass that patch's printed number as `--agtron`. That
anchors your scale to a published one rather than to your own relative captures.

## Web images

You can store labelled images from the web:

```bash
recommend roast downloaded.jpg --untrusted --label "roaster X light"
```

They are **never used for scoring**, and that isn't a limitation to be worked
around later. Two independent reasons, either one fatal:

- **Their lighting is unknown.** No reference card in the frame means no
  normalisation, and an un-normalised L\* isn't on the same scale as a measured
  one. Mixing them would corrupt the anchor with numbers that aren't
  measurements.
- **Their labels are opinions.** Roasters disagree about what "light roast"
  means — this project exists partly because a bag sold as light roast has beans
  that look medium brown.

They are a rough check that the ordering looks sane. Nothing more.

## Reading the output

```
  Roast        : medium-dark  (39/100)
  Confidence   : 1.00
  Measured     : L* 29.13  a* 8.92  b* 13.98
  Evenness     : L* spread 1.08 across the bed
  Surface oil  : 0.0% of the area is sheen
  Reference    : card 30.0% of frame, assumed L* 96
```

- **L\*** is the number that matters — lightness, 0 (black) to 100 (white).
  Roasted coffee grounds run roughly 42 (very light) to 16 (very dark).
- **a\*/b\*** are the orange-brown axes. They shift with roast but far less than
  L\*, and are recorded for correlation rather than used for scoring.
- **Evenness** is the spread of L\* across the bed. A high number means either an
  unevenly roasted batch or, more often, a badly levelled sample — check step 2
  before believing it about the coffee.
- **Surface oil** is the share of the area bright enough to be sheen rather than
  matte. Oil migration is a real dark-roast signal that lightness alone misses:
  an oily dark roast and a dry one can share an L\*.
- **Confidence** drops, with the reason printed, when there are few references,
  when your sample falls outside their range, when the card is small or unevenly
  lit, or when the bed is uneven.

## Linking a reading to your shots

```bash
recommend roast grounds.png --save --coffee yirgecshef-olle \
                                   --shot 2026-09-08T10:42:54+03:00
```

Both links are additive — one optional field on the coffee record, one added
field on the shot. Nothing existing is changed, and an unlinked shot is exactly
as it was.

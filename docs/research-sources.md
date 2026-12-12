# Sources behind the recommendation logic

Everything the engine encodes traces back to something here. Where a source is a
blog or a vendor guide rather than a peer-reviewed paper, it says so — the point
is to be honest about what's measured and what's craft consensus.

## Extraction physics and reproducibility

**Cameron, Morisco, Hofstetter, Uman, Wilkinson, Kennedy, Fontenot, Lee, Hendon
& Foster (2020), "Systematically Improving Espresso: Insights from Mathematical
Modeling and Experiment", *Matter* 2(3):631–648.**
DOI [10.1016/j.matt.2019.12.019](https://doi.org/10.1016/j.matt.2019.12.019) ·
[Cell (full text)](https://www.cell.com/matter/fulltext/S2590-2385(19)30410-2) ·
[OSTI record](https://www.osti.gov/pages/biblio/1973594) ·
[author PDF](https://pages.uoregon.edu/chendon/publications/2020/74.%20Matter,%20Espresso%20extraction.pdf)

The load-bearing result: extraction yield versus grind setting has a **peak**, not
a monotonic climb. Grind past that peak and yield *falls*, because flow through the
bed stops being homogeneous — water channels. Their homogeneous-flow model predicts
the opposite, and the gap between model and measurement is the evidence for
channeling. Their reproducibility advice is counterintuitive: **use less coffee,
grind coarser, shorten the shot.**

What we take from it: fine-and-slow is not a safe default for a coffee we've never
pulled. On a cold start we bias toward profiles that limit flow and toward wider
ratios rather than tighter ones, and the grind hint never says "just go finer."

## Flow control, pressure profiling, and what "adaptive" actually means

**Jonathan Gagné, "An Espresso Profile that Adapts to your Grind Size", *Coffee ad
Astra*, 31 Dec 2020.**
<https://coffeeadastra.com/2020/12/31/an-espresso-profile-that-adapts-to-your-grind-size/>

The origin of the profile shape the Gaggiuino community calls *Adaptive*. Structure
he describes: a flow preinfusion (~3.5 mL/s) exiting on a pressure threshold, a
short pressure hold (~8.6 bar), then a cascade of descending flow steps (3.5 → 1.0
mL/s in 0.1 steps) each exiting just below its own target, so the machine falls
through the ladder until it lands on the flow rate the puck actually supports.
The physics behind it: flow goes roughly as the **square root** of pressure drop,
so under pressure control a small grind change swings flow hard — a bed twice as
resistant needs four times the pressure. Controlling flow instead makes the shot
tolerant of a grind that isn't dialled in.

**Gagné, *Coffee ad Astra* (espresso archive) and *The Physics of Espresso*.**
<https://coffeeadastra.com/category/espresso/> ·
<https://coffeeadastra.com/questions-answers/>

Darcy's law is the wrong model for a puck: under pressure it compacts, fines migrate,
pores shrink. Practical consequences we use — puck resistance rises through the shot,
so a constant-pressure machine speeds up and dilutes the tail; higher-altitude beans
are denser and extract more evenly.

**JonDent, "Adaptive profile — pressure vs flow" (2024).**
<https://djjondent.blogspot.com/2024/07/adaptive-profile-pressure-vs-flow.html>

A Gaggiuino-specific walk-through of the same idea: *pressure = flow × puck
resistance*, so holding flow steady while pressure falls mimics a lever's natural
decline and avoids the thin, over-flowing finish a flat 9-bar shot gives.

## Pre-infusion and channeling — **disputed**

Craft consensus rather than published work, and consistent across vendors:
[Clive Coffee](https://clivecoffee.com/blogs/learn/what-is-pre-infusion) ·
[Flair Espresso](https://flairespresso.com/blogs/news/the-complete-guide-espresso-pre-infusion-techniques) ·
[Whole Latte Love](https://www.wholelattelove.com/blogs/reviews/comparing-pre-infusion-on-home-espresso-machines)

Wetting the bed at low pressure before ramping produces visibly fewer channeling
events. Dense light roasts benefit most and are usually given the longest soak;
5–8 s is a common light-roast starting point, longer for a full pump-off bloom.
This is why the engine wants a real soak for light and fresh coffees and close to
none for dark ones.

**The mechanism is contested, and this section used to state it as settled.** It
is worth being precise about which half is which:

- *For.* Gagné's puck-resistance work and the vendor consensus above both report
  fewer visible channeling events after a low-pressure soak, and the observation
  is consistent across machines and operators.
- *Against.* Poroelastic modelling of the puck — Under pressure: poroelastic
  regulation of flow in espresso brewing, [arXiv 2512.21528](https://arxiv.org/abs/2512.21528) —
  argues that a slow wetting front can *drive* preferential paths rather than
  suppress them: the bed swells unevenly as it wets, and the parts that wet first
  compact first. On that account the observed benefit comes from the gentler
  ramp that follows a soak, not from the soak itself.

Both accounts predict the same thing for a fresh, dense light roast — go in
slowly — which is what the engine encodes. They diverge on whether a *long* soak
is better than a *short* one, and nothing here justifies pushing that number
around, so it doesn't.

## Bitterness, astringency, and fines

**Smrke, Eiermann & Yeretzian (2024), "The role of fines in espresso extraction
dynamics", *Scientific Reports* 14:5612.**
DOI [10.1038/s41598-024-55831-x](https://doi.org/10.1038/s41598-024-55831-x) ·
[Nature (full text)](https://www.nature.com/articles/s41598-024-55831-x)

Espresso grounds have a bimodal particle size distribution, and at the *same*
median grind size different grinders produce a different share of fines
(< 100 µm). That share, not the median, largely sets bed permeability and so the
flow rate. Practical consequence we rely on: two grinders on "the same number"
are not the same grind, which is why the tool calibrates a grinder-step ↔ flow
slope from the user's own shots rather than shipping one, and why the origin hint
for fines-heavy lots (Ethiopian heirloom) is about fines rather than density.

**Frank, Blumberg, Kunert, Zehentbauer & Hofmann (2007), "Structure Determination
and Sensory Analysis of Bitter-Tasting 4-Vinylcatechol Oligomers and Their
Identification in Roasted Coffee", *J. Agric. Food Chem.* 55(5):1945–1954.**
DOI [10.1021/jf0632280](https://doi.org/10.1021/jf0632280)

The chemistry behind "bitter" changing character with roast: chlorogenic acid
**lactones** carry the bitterness of a light-to-medium roast, while their
degradation products — **phenylindanes** and related vinylcatechol oligomers —
dominate in a dark roast and read as harsher and more lingering. Hofmann's group's
parallel work on wine identifies astringency as a separate, *tactile* percept
driven by polyphenol–protein interaction, not a taste at all.

**Lee, Huang, Liu, Liou, Hou & Hsu (2023), "Influence of Flow Rate, Particle Size,
and Temperature on Espresso Extraction Kinetics", *Foods* 12(15):2871.**
DOI [10.3390/foods12152871](https://doi.org/10.3390/foods12152871)

Flow rate, grind and temperature each move extraction kinetics independently —
support for treating them as separate levers rather than collapsing them into a
single "stronger/weaker" axis, which is what the diagnosis spine does.

What we take from all three: *bitter* and *astringent* are not the same defect and
do not have the same fix. Astringency is tactile — polyphenols, excess fines,
staleness — and answers to coarser and fresher, where over-extraction bitterness
answers to cooler or shorter. `diagnose.py` keeps them in separate descriptor
buckets and tests astringency first, because the older code folded "dry finish"
into `bitter` and so told people to drop the temperature on a shot that wanted a
coarser grind.

> **Attribution note.** A research synthesis this project was checked against
> cited *Foods* 12:2871 as a Schmieder/Hofmann sensory paper. It isn't — that
> volume and article number are the Lee et al. extraction-kinetics paper above,
> and the lactone/phenylindane claim traces to Frank & Hofmann's 2007 work. The
> claim survives; the citation didn't.

## Roast level and brew temperature

[Seattle Coffee Gear](https://www.seattlecoffeegear.com/blogs/learning-center/working-with-light-roast-espresso) ·
[Clive Coffee](https://clivecoffee.com/blogs/learn/how-to-brew-dark-medium-and-light-roast-coffees) ·
[Coffee Chronicler](https://coffeechronicler.com/espresso-brewing-temperature/) ·
peer-reviewed background on roast level × brew temperature:
[Physicochemical Characteristics of Hot and Cold Brew Coffee (PMC7404565)](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC7404565/)

Higher brew temperature raises extraction yield. Light roasts keep a denser, less
porous cell structure and resist extraction, so they take the top of the range
(~94–95 °C); dark roasts are porous, give up solubles fast, and turn ashy up there,
so they take the bottom (~91 °C). That is the roast → temperature spine of the
engine.

## Brew ratio

[Barista Hustle — A Fixed TDS](https://www.baristahustle.com/lesson/acm-4-01-a-fixed-tds/) ·
[The TDS Valley](https://www.baristahustle.com/lesson/acm-3-07-the-tds-valley/) ·
[Coffee control chart](https://www.baristahustle.com/towards-a-common-coffee-control-chart/)

1:2 is the modern default and lands in the 18–22 % extraction band with espresso-range
TDS (roughly 8–12 %). Going wider (1:2.5–1:3) buys extraction time and yield at the
cost of body — which is what a hard-to-extract light roast wants. Ristretto is
under-extraction with more concentration, not more extraction.

## Degassing and rest

[Clive Coffee](https://clivecoffee.com/blogs/learn/is-your-coffee-too-fresh) ·
[Berto](https://berto-online.com/coffee-resting/) ·
[Monastery Coffee](https://monastery.coffee/blogs/news/how-long-after-roasting-is-coffee-best)

Dark roasts are more porous and finish degassing in roughly 3–7 days; light roasts
hold gas longer and typically peak around 7–12 days. Excess CO₂ in an espresso puck
drives pressure spikes, erratic flow and channeling. This sets the per-roast-level
freshness windows, and is why "too fresh" pushes the engine toward a longer soak
rather than toward a different temperature.

## Processing method

[1Zpresso guide to anaerobic coffee](https://1zpresso.coffee/a-guide-to-anaerobic-coffee/) ·
[Nordic Brew Lab](https://nordicbrewlab.com/blogs/coffee-school/anaerobic-coffee-processing-carbonic-maceration) ·
[Torque Coffee](https://torque.coffee/blogs/brew-guides/a-gentle-dive-into-the-science-of-anaerobic-coffee-processing)

Fermentation-forward coffees (natural, anaerobic) are more porous and more soluble,
so they extract faster and go boozy/medicinal when pushed — the common advice is a
lower brew temperature (≈88–92 °C) and often a wider ratio. Washed coffees are
cleaner and more acid-forward and take a slightly wider ratio to let that read.
Weakest-evidenced part of the model, so it moves temperature by 1 °C at most, and
the engine now says nothing about process when the bag doesn't state one.

## Gaggiuino profile library

[Zer0-bit/gaggiuino, `community` branch, `profiles/`](https://github.com/Zer0-bit/gaggiuino/tree/community/profiles) ·
[Profresso — Gaggiuino](https://profresso.com/machines/gaggiuino/)

The 29 profiles the matcher scores. *Blooming espresso* is a flow preinfusion into a
pump-off soak; *Adaptive* variants advance on measured pressure/flow; *Filter 2.1*
is a long low-flow brew in a portafilter; *Leva*/*Londinium* are declining-pressure
lever simulations; the *F3.0* profiles target 300 g and are filter brewers, not
espresso.

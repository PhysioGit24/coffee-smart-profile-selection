# Roadmap

What comes next, roughly in order. Each item is written so it can be opened as an issue.
The sources are [`SPEC.md`](SPEC.md), the open points in [`CLAUDE.md`](../CLAUDE.md) and
the [case study](case-study.md).

## Now

### 1. Confirm the memory-card import on the real machine
`recommend import-shots` can copy shots saved on the machine's memory card, but no real shot has been imported yet: on the first try the machine counted its saved shots and couldn't open any.
Done when a real shot is imported and its weight, times and curve match the live recording.

### 2. Find out why shots don't get rated
Of 48 recorded shots, 8 have a rating, and the diagnosis and any quality measure depend on ratings.
Learn whether rating is too much work or just badly timed before changing it or building more on top.

### 3. Measure whether the recommendations are good
Nobody knows yet whether a recommended profile beats one picked by habit.
Track how often a profile is brewed unchanged and how first shots on a new bag are rated. Needs item 2.

## Next

### 4. Import from the memory card automatically
Shots are lost when the app isn't running while they are pulled, and the card could fill those gaps.
Run the import in the background without creating duplicates. Needs item 1.

### 5. Tune the diagnosis on real shots
The fast, slow and channeling thresholds in `diagnose.py` were set using simulated curves.
Check them against recorded shots with ratings, and write down the evidence for each change.

### 6. Close the spec's open questions about the machine
`SPEC.md` still calls the status fields and the name limit open, though real use has since answered most of it (see `domain-knowledge.md`).
Update the spec, and find the true limit on profile names: 35 characters works, and longer is untested.

## Later

### 7. Learn the best profile for each bean, as a separate project
A Bayesian-optimization loop could learn from rated shots, using this tool's recommendation as its starting point.
It stays out of this repository, so this tool stays rule-based and explainable. Needs far more rated shots.

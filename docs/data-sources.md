# Data sources

## "Stock" profiles

Source of truth: **the profiles currently loaded on the user's own
machine**, not a firmware source-code path. Pull live via
`GET /api/profile` (or `gaggiuino_api`'s `get_profiles()` / per-profile
`export`). At last check this machine had at least: IUIUIU Classic, Zer0,
Londinium, Adaptive, Blooming espresso, Filter 2.1 — but confirm against
the live `/api/profile` response rather than hardcoding this list; it may
extend further and the user may have added or renamed profiles since.

## "Community" profiles

Source: `https://github.com/Zer0-bit/gaggiuino/tree/community/profiles`
(the `community` branch). GitHub's web UI blocks automated scraping of
the tree view, so don't try to fetch that URL directly in a script.
Instead:

```bash
git clone --branch community --depth 1 https://github.com/Zer0-bit/gaggiuino.git tmp-community
cp tmp-community/profiles/*.json data/profiles/community/
rm -rf tmp-community
```

or use the GitHub REST/contents API if a git clone isn't convenient in the
runtime environment.

## Normalization

Both sources should end up validating against `schema/profile.schema.json`.
Community exports from firmware builds older than 31 March 2025 may carry
an internal profile ID that can collide with an existing one on import —
strip/regenerate IDs when normalizing; don't push a community profile's
raw ID as-is.

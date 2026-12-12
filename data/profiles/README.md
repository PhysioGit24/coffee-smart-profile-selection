# Profile library

Both subfolders start empty. They're populated by `scripts/sync_profiles.sh`
(currently a stub — see that file and `docs/data-sources.md`):

- `stock/` — profiles pulled live from the user's own machine via
  `GET /api/profile`
- `community/` — profiles copied from the `community` branch of
  `https://github.com/Zer0-bit/gaggiuino`, `profiles/` folder

Every file in either folder should validate against
`../../schema/profile.schema.json` after normalization. Don't hand-edit
files in these folders — re-run the sync instead, so they stay a faithful
mirror of their source.

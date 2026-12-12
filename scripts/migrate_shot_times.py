#!/usr/bin/env python3
"""One-time: restamp naive shot timestamps as local (Jerusalem) time.

Shots recorded before advisor.clock existed were stamped with a naive
`datetime.now()` on a box whose timezone is Etc/UTC — so a 09:02 shot reads
06:02. Those stamps are therefore exactly UTC, and can be converted rather than
guessed at.

Idempotent: a timestamp that already carries an offset is left alone. Run with
--dry-run first; it prints every change it would make.

    python3 scripts/migrate_shot_times.py --dry-run
    python3 scripts/migrate_shot_times.py
"""

import argparse
import json
import pathlib
import sys
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from advisor import clock  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _has_offset(ts: str) -> bool:
    """True if the ISO string already carries a timezone."""
    return ts.endswith("Z") or ("+" in ts[10:]) or ("-" in ts[10:])


def convert(ts: str) -> str | None:
    """Naive-UTC ISO string -> local ISO string with offset. None if unchanged."""
    if not ts or _has_offset(ts):
        return None
    try:
        naive = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return (naive.replace(tzinfo=timezone.utc)
                 .astimezone(clock.LOCAL)
                 .isoformat(timespec="seconds"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    shots_dir = pathlib.Path(args.data_dir) / "shots"
    if not shots_dir.exists():
        print(f"No shots directory at {shots_dir} — nothing to do.")
        return 0

    changed_files = 0
    changed_shots = 0
    for f in sorted(shots_dir.glob("*.json")):
        try:
            doc = json.loads(f.read_text())
        except Exception as exc:
            print(f"! {f.name}: unreadable ({exc}) — skipped")
            continue
        dirty = False
        for shot in doc.get("shots", []):
            new = convert(shot.get("timestamp", ""))
            if new is None:
                continue
            print(f"  {f.name}: {shot['timestamp']} -> {new}")
            shot["timestamp"] = new
            dirty = True
            changed_shots += 1
        if dirty:
            changed_files += 1
            if not args.dry_run:
                f.write_text(json.dumps(doc, ensure_ascii=False, indent=2))

    verb = "would restamp" if args.dry_run else "restamped"
    print(f"{verb} {changed_shots} shot(s) across {changed_files} file(s) "
          f"into {clock.TZ_NAME}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

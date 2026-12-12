#!/usr/bin/env python3
"""One-time: correct yields that were saved as the highest weight on the scale.

Shots recorded before advisor.pour existed stored the peak reading, which could
be the cup before the tare or the cup being lifted off. The full weight curve is
on disk, so the real yield is read back from it. Only `finalWeightGrams` is
touched; a shot whose curve shows no pour is left alone and listed.

Idempotent. Files are copied to --backup-dir before the first write.

    python3 scripts/fix_yields.py --dry-run
    python3 scripts/fix_yields.py
"""

import argparse
import json
import pathlib
import shutil
import sys
from datetime import datetime

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

from advisor import pour  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOLERANCE_G = 0.2


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--backup-dir", default=None, help="Default: <data-dir>/backups/shots-<time>")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    data = pathlib.Path(args.data_dir)
    backup = pathlib.Path(args.backup_dir) if args.backup_dir else (
        data / "backups" / f"shots-{datetime.now():%Y%m%d-%H%M%S}")
    changed = 0
    for f in sorted((data / "shots").glob("*.json")):
        doc = json.loads(f.read_text())
        dirty = False
        for shot in doc.get("shots", []):
            saved = shot.get("finalWeightGrams")
            trace = shot.get("trace") or {}
            got = pour.find(trace.get("t") or [], trace.get("weight") or [])
            if got is None:
                if saved:
                    print(f"  {shot['timestamp']}: {saved:.1f} g left alone, no pour in the curve")
                continue
            if saved is not None and abs(saved - got["yieldGrams"]) <= TOLERANCE_G:
                continue
            print(f"  {shot['timestamp']}: {saved} -> {got['yieldGrams']} g")
            shot["finalWeightGrams"] = got["yieldGrams"]
            dirty = True
            changed += 1
        if dirty and not args.dry_run:
            backup.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, backup / f.name)
            f.write_text(json.dumps(doc, ensure_ascii=False, indent=2))
    print(f"{'would correct' if args.dry_run else 'corrected'} {changed} shot(s)"
          + ("" if args.dry_run or not changed else f"; originals in {backup}"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

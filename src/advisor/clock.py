"""Local wall-clock time.

This machine's OS timezone is `Etc/UTC` (it's a headless box), but the espresso
machine it watches is in Jerusalem and so is the person reading the shot list. A
naive `datetime.now()` therefore stamped shots three hours early — a 09:02 shot
was filed as 06:02, which makes "this morning's shots" unreadable.

Everything that stamps a user-visible time goes through here. Offset-aware ISO
strings ("2026-09-06T09:02:23+03:00") are what get written, so a stored shot
carries its own timezone and survives the box being moved or the tz being
changed. Override with GPA_TZ for anyone brewing somewhere else.
"""

import os
import zoneinfo
from datetime import date, datetime

TZ_NAME = os.environ.get("GPA_TZ", "Asia/Jerusalem")

try:
    LOCAL = zoneinfo.ZoneInfo(TZ_NAME)
except Exception:  # bad GPA_TZ, or no tzdata on the box
    LOCAL = zoneinfo.ZoneInfo("UTC")


def now() -> datetime:
    """Timezone-aware 'now' in the brewing timezone."""
    return datetime.now(LOCAL)


def now_iso() -> str:
    """Second-resolution ISO timestamp with offset: 2026-09-06T09:02:23+03:00."""
    return now().isoformat(timespec="seconds")


def today() -> date:
    """Local calendar date — not the box's UTC date, which rolls over 3h early."""
    return now().date()


def date_tag() -> str:
    """YYYY-MM-DD in local time, for ids and filenames."""
    return now().strftime("%Y-%m-%d")

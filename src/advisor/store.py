"""Coffee library — a plain-JSON-on-disk store of beans the user has searched.

One file per bean under data/coffees/, keyed by a slug of name (+ roaster). We
store the bean's *identity* (the stable attributes) and deliberately drop the
per-bag roast date, since freshness changes every time you buy the bag — the
caller re-asks the roast date on reuse. Stays within the project's "plain JSON,
no database" convention (CLAUDE.md).
"""

import json
import pathlib
import re
from datetime import datetime
from typing import Any

from advisor import clock, jsonfile
from advisor.coffee_input import is_plain_id, slugify

# Shots pulled with no active coffee are filed here (mirrors shots.UNASSIGNED,
# duplicated to keep store.py free of a circular import).
UNASSIGNED_ID = "_unassigned"

# Fields that belong to a specific bag/session, not the bean — never stored.
# "file" is the filename list_coffees attaches for addressing; it is derived,
# so writing it back into the record would let it go stale.
_TRANSIENT = {"roastDate", "id", "file"}

# What you, or the roaster, fixed for this bean. The engine reads all of them.
PINNED_FIELDS = ("preferredTemperatureC", "preferredRatio", "preferredDoseGrams",
                 "roasterSuggestedRatio", "roasterSuggestedDoseGrams")


def _dir(data_dir: pathlib.Path) -> pathlib.Path:
    d = data_dir / "coffees"
    d.mkdir(parents=True, exist_ok=True)
    return d


def record_slug(name: str, roaster: str = "") -> str:
    """Filename/id slug for a bean — name plus roaster so two roasters' same-named
    beans don't collide."""
    base = f"{name} {roaster}".strip() if roaster else (name or "")
    return slugify(base) or "coffee"


def _norm(text: str) -> str:
    """Normalize a name/query for matching: lowercase, collapse whitespace."""
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def save_coffee(data_dir: pathlib.Path, coffee: dict[str, Any]) -> pathlib.Path | None:
    """Persist a bean record. No-op (returns None) when the coffee has no name.

    Merges over any existing record for the same slug so details accumulate across
    searches (e.g. altitude added on a later visit).
    """
    name = (coffee.get("name") or "").strip()
    if not name:
        return None

    roaster = (coffee.get("roaster") or "").strip()
    slug = record_slug(name, roaster)

    record = {k: v for k, v in coffee.items() if k not in _TRANSIENT}
    record["id"] = slug

    path = _dir(data_dir) / f"{slug}.json"
    if path.exists():
        try:
            existing = json.loads(path.read_text())
            existing.update(record)  # new values win, old extra fields survive
            record = existing
        except Exception:
            pass
    record["savedAt"] = clock.now_iso()

    jsonfile.write(path, record)
    return path


def list_coffees(data_dir: pathlib.Path) -> list[dict[str, Any]]:
    """All saved bean records, sorted by name."""
    out = []
    d = data_dir / "coffees"
    if not d.exists():
        return out
    for f in d.glob("*.json"):
        try:
            rec = json.loads(f.read_text())
        except Exception:
            continue
        # The filename is the only handle guaranteed to address this record: a
        # record's own `id` can disagree with the file it lives in (a
        # hand-authored example, a file renamed by hand), and then deleting by
        # id silently does nothing.
        rec["file"] = f.stem
        out.append(rec)
    out.sort(key=lambda r: _norm(r.get("name", "")))
    return out


def find_coffee(data_dir: pathlib.Path, query: str) -> dict[str, Any] | None:
    """Look up a saved bean by a free-text query.

    Understands "<name> by <roaster>", and falls back to exact-id, then
    exact-name, then substring matches. Returns the record or None.
    """
    query = (query or "").strip()
    if not query:
        return None

    records = list_coffees(data_dir)
    if not records:
        return None

    # "serrano levado by tsukcaffe" → name + roaster
    q_name, q_roaster = query, ""
    m = re.split(r"\s+by\s+", query, maxsplit=1, flags=re.IGNORECASE)
    if len(m) == 2:
        q_name, q_roaster = m[0], m[1]

    nq, nqn, nqr = _norm(query), _norm(q_name), _norm(q_roaster)
    q_slug = record_slug(q_name, q_roaster)

    # 1. exact slug/id
    for r in records:
        if r.get("id") == q_slug:
            return r
    # 2. exact name (optionally matching roaster too)
    for r in records:
        if _norm(r.get("name", "")) == nqn:
            if not nqr or _norm(r.get("roaster", "")) == nqr:
                return r
    # 3. substring on name, or on "name by roaster"
    for r in records:
        name = _norm(r.get("name", ""))
        combo = _norm(f"{r.get('name','')} by {r.get('roaster','')}")
        if nq and (nq in name or name in nq or nq in combo):
            return r
    return None


def load_by_shot_id(data_dir: pathlib.Path, coffee_id: str | None) -> dict[str, Any] | None:
    """The bean record a shot was filed under, or None.

    A shot's `coffeeId` is the recommendation-time id, which carries a date tag
    ("ky-kebero-tsuk-2026-09-01") while the stored record's id is the bare slug.
    Match both, so a diagnosis can see whether the bag is a blend or two months
    old without the caller having to know which form it got. Only a date may
    follow the slug: "guji-natural" is its own bean, not a bag of "guji".
    """
    cid = (coffee_id or "").strip()
    if not cid or cid == UNASSIGNED_ID:
        return None
    bare = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", cid)
    by_id = {rec.get("id") or rec.get("file"): rec for rec in list_coffees(data_dir)}
    return by_id.get(cid) or by_id.get(bare)


def delete_coffee(data_dir: pathlib.Path, id_or_name: str, by_name: bool = True) -> bool:
    """Delete a saved bean by its filename, its record id, or its name.

    Only an exact match, and only when one bean matches. A near miss means the
    bean is already gone, and taking the next closest would delete another one.
    `by_name=False` is for a caller that holds the filename.

    Deliberately does NOT assume filename == id. They can disagree — the shipped
    Yunnan example lived in `example-yunnan-geisha.json` carrying
    `id: yunnan-baoshan-geisha-2026-08-13` — and the old code built the path from
    the id, so the UI listed a bean it could never delete and the button read as
    broken. The file on disk is the thing being removed, so the file on disk is
    what we search.
    """
    key = (id_or_name or "").strip()
    if not key:
        return False
    d = data_dir / "coffees"
    if not d.exists():
        return False

    if is_plain_id(key) and (path := d / f"{key}.json").exists():
        path.unlink()
        return True
    if not by_name:
        return False

    nkey = _norm(key)
    matches = [rec["file"] for rec in list_coffees(data_dir)
               if nkey in (_norm(rec.get("id", "")), _norm(rec.get("name", "")),
                           _norm(f"{rec.get('name', '')} by {rec.get('roaster', '')}"))]
    if len(matches) != 1:
        return False
    (d / f"{matches[0]}.json").unlink()
    return True


def record_to_coffee(record: dict[str, Any], roast_date: str | None = None) -> dict[str, Any]:
    """Turn a stored bean record into a coffee dict for engine.recommend().

    Reattaches a fresh roast date (if given) and a date-tagged id; drops store-only
    bookkeeping fields.
    """
    coffee = {k: v for k, v in record.items() if k not in {"savedAt", "file"}}
    name = coffee.get("name", "")
    roaster = coffee.get("roaster", "")
    date_tag = roast_date or clock.date_tag()
    coffee["id"] = f"{record_slug(name, roaster)}-{date_tag}"
    if roast_date:
        coffee["roastDate"] = roast_date
    else:
        coffee.pop("roastDate", None)
    return coffee

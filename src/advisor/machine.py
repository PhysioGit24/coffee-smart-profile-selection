"""Machine write paths — pushing a recommended profile to the live Gaggiuino.

Safety (see CLAUDE.md): every push is bounds-checked first, and callers must
obtain an explicit confirmation before invoking `push_profile`. This module only
imports/selects/deletes espresso profiles — never temperature setpoints, PID, or
any other machine setting.

Pushing imports the profile's original firmware JSON (preserved by sync under
data/profiles/_raw/) with its `name` overridden to the coffee's name, then selects
it. Uses raw httpx — no gaggiuino_api dependency.
"""

import copy
import json
import logging
import pathlib
import re

import httpx

from advisor import jsonfile, validation
from advisor.coffee_input import safe_filename
from advisor.validation import BoundsError, bounds_check, bounds_check_raw

log = logging.getLogger(__name__)

# Firmware profile names are short, but not as short as this was guessing: the
# machine (firmware 15a737d) happily holds "Adaptive Light Roast v3 (community)"
# at 35 chars. 25 was silently dropping the roaster from names like
# "Ky Kebero Fully Washed · Tsuk" (29). Re-check with `recommend probe`, which
# reports the longest name actually on the device.
MAX_PROFILE_NAME_CHARS = 35

_TIMEOUT = 8.0


def profile_name_for(name: str, roaster: str = "", version: int = 1) -> str:
    """Build the machine profile name for a coffee: 'Name · Roaster' (name only if
    no roaster), truncated to a firmware-safe length.

    `version` > 1 appends " v2", " v3"..., and the base is trimmed first so the
    suffix always fits — a bean name long enough to fill the field would otherwise
    lose the very part that distinguishes the versions.
    """
    name = (name or "").strip()
    roaster = (roaster or "").strip()
    full = f"{name} · {roaster}" if (name and roaster) else name
    return versioned_name(full, version)


# ── profile families: one bean, one or more shapes ──────────────────────────────
#
# A push either overwrites the profile it is a new *setting* of, or becomes a new
# version because it is a different *shot*. Everything below decides which, and
# says in words what changed — both because the machine holds a flat list of
# names with no history, and because "which of these two is which?" is otherwise
# unanswerable a month later.

_VERSION_RE = re.compile(r"^(?P<base>.*?)\s+v(?P<n>\d+)$", re.IGNORECASE)


def split_version(name: str) -> tuple[str, int]:
    """'X v2' → ('X', 2); 'X' → ('X', 1). The inverse of versioned_name."""
    text = (name or "").strip()
    m = _VERSION_RE.match(text)
    if not m:
        return text, 1
    n = int(m.group("n"))
    base = m.group("base").strip()
    # "v0"/"v1" aren't versions anyone writes on purpose, and a profile actually
    # called "Foo v1" should keep that as its name rather than become "Foo".
    return (base, n) if (base and n >= 2) else (text, 1)


def versioned_name(base: str, version: int = 1) -> str:
    """('X', 2) → 'X v2', trimmed so the whole thing fits the firmware's field."""
    base = (base or "").strip()
    if version is None or version <= 1:
        return base[:MAX_PROFILE_NAME_CHARS].rstrip(" ·") if len(base) > MAX_PROFILE_NAME_CHARS else base
    suffix = f" v{int(version)}"
    room = MAX_PROFILE_NAME_CHARS - len(suffix)
    return base[:room].rstrip(" ·") + suffix


def structural_key(body: dict) -> str:
    """Identity of the *shot* a profile pulls, ignoring what can be dialled in.

    Only the phases: their types, targets, curves and stop conditions. Temperature,
    yield and dose are settings you change on the same profile; a different
    pre-infusion or a different pressure is a different profile. That split is not
    invented here — `build_push_body` already writes exactly the former and
    documents that it never touches the latter.

    Safe to compare directly because phases round-trip the firmware unchanged:
    the stored _raw copy of a pushed profile is byte-identical to what
    GET /api/profile/<id> gives back.
    """
    return json.dumps(body.get("phases") or [], sort_keys=True, ensure_ascii=False)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _shape_of(body: dict) -> dict | None:
    """`shape.describe` for a firmware-format body, or None if it can't be read."""
    from advisor import shape as shape_mod
    from advisor.sync import normalize_profile

    try:
        return shape_mod.describe(normalize_profile(copy.deepcopy(body), "stock"))
    except Exception:
        return None


# What separates one version of a shot from another, in the order a person would
# notice it. Each entry is (shape key, unit, minimum change worth mentioning, label).
_SHAPE_DIFFS = (
    ("gentleStartSeconds", "s", 2.0, "pre-infusion"),
    ("bloomSeconds", "s", 2.0, "bloom"),
    ("peakPressureBar", " bar", 0.5, "peak"),
    ("declineBar", " bar", 0.5, "pressure drop"),
    ("totalSeconds", "s", 5.0, "length"),
)


def diff_bodies(old: dict, new: dict) -> dict:
    """What changed between two firmware bodies, split the way a push decides.

    `params` are the dial-in settings a push bakes in — temperature, yield, dose.
    `structural` is everything that makes it a different shot. The split matters
    because the first kind overwrites the profile and the second earns a new
    version.
    """
    params: list[str] = []
    structural: list[str] = []

    ot, nt = _num(old.get("waterTemperature")), _num(new.get("waterTemperature"))
    if ot is not None and nt is not None and ot != nt:
        params.append(f"temp {_fmt(ot)}→{_fmt(nt)}°C")

    ow = _num((old.get("globalStopConditions") or {}).get("weight"))
    nw = _num((new.get("globalStopConditions") or {}).get("weight"))
    if ow is not None and nw is not None and ow != nw:
        params.append(f"yield {_fmt(ow)}→{_fmt(nw)}g")

    od = _num((old.get("recipe") or {}).get("coffeeIn"))
    nd = _num((new.get("recipe") or {}).get("coffeeIn"))
    if od is not None and nd is not None and od != nd:
        params.append(f"dose {_fmt(od)}→{_fmt(nd)}g")

    orr = _num((old.get("recipe") or {}).get("ratio"))
    nr = _num((new.get("recipe") or {}).get("ratio"))
    if orr is not None and nr is not None and orr != nr:
        params.append(f"ratio 1:{_fmt(orr)}→1:{_fmt(nr)}")

    if structural_key(old) != structural_key(new):
        so, sn = _shape_of(old), _shape_of(new)
        if so and sn:
            for key, unit, floor, label in _SHAPE_DIFFS:
                a, b = _num(so.get(key)) or 0.0, _num(sn.get(key)) or 0.0
                if abs(b - a) >= floor:
                    structural.append(f"{label} {_fmt(a)}{unit}→{_fmt(b)}{unit}")
            if so["phaseCount"] != sn["phaseCount"]:
                structural.append(f"{so['phaseCount']}→{sn['phaseCount']} phases")
        if not structural:
            # The phases differ in a way none of the summary measures captured —
            # a curve shape, a stop condition. Say so rather than claim nothing
            # changed, which would read as "this replaces it" and be wrong.
            structural.append("different phase settings")
    return {"params": params, "structural": structural}


def describe_diff(diff: dict) -> str:
    """One line for a UI or a log. Empty string when nothing changed."""
    return " · ".join(diff.get("structural", []) + diff.get("params", []))


def fetch_profile_body(host: str, profile_id, client: "httpx.Client | None" = None) -> dict | None:
    """One profile's full firmware body from the machine. Read-only.

    `/api/profiles/all` carries only id/name/selected, so the phases that decide
    replace-vs-new-version have to be fetched per profile — the same singular
    `/api/profile/<id>` route sync.py already uses.
    """
    try:
        if client is not None:
            resp = client.get(f"/api/profile/{profile_id}")
        else:
            with httpx.Client(timeout=_TIMEOUT) as c:
                resp = c.get(f"http://{host}/api/profile/{profile_id}")
        resp.raise_for_status()
        body = resp.json()
        if isinstance(body, list):
            body = body[0] if body else None
        return body if isinstance(body, dict) else None
    except Exception:
        return None


def family_on_machine(host: str, base_name: str, data_dir: pathlib.Path | None = None) -> list[dict]:
    """Every version of `base_name` on the machine, oldest version first.

    Each entry: {"id", "name", "version", "selected", "body"}. `body` is None when
    the machine wouldn't give it up, which downgrades the comparison rather than
    failing the push.
    """
    base = split_version(base_name)[0]
    out = []
    for p in list_profiles(host, data_dir):
        pbase, version = split_version(p["name"])
        if pbase != base:
            continue
        out.append({
            "id": p["id"],
            "name": p["name"],
            "version": version,
            "selected": p.get("selected", False),
            "body": fetch_profile_body(host, p["id"]),
        })
    out.sort(key=lambda e: e["version"])
    return out


def plan_push(host: str, base_name: str, body: dict,
              data_dir: pathlib.Path | None = None) -> dict:
    """Decide whether this push overwrites a profile or becomes a new version.

    A profile with the *same phases* is the same shot with different settings, so
    it is overwritten in place — that is what stops a bag accumulating five
    near-identical entries when you move the temperature a degree at a time. Phases
    that differ make it a different shot, so it takes the next version number and
    both stay on the machine.

    Returning to an earlier shape matches that version and overwrites it, rather
    than inventing an ever-higher number for a shot you already have.

    Returns {"action": "create"|"replace"|"newVersion", "name", "replaceIds",
    "version", "diff", "family"}. Never writes anything.
    """
    base = split_version(base_name)[0]
    family = family_on_machine(host, base, data_dir)
    key = structural_key(body)

    matches = [e for e in family
               if e["body"] is not None and structural_key(e["body"]) == key]
    if matches:
        # Every copy of this shot is superseded, not just the first one found. If
        # duplicates already exist — as they did before the delete was fixed — a
        # re-push tidies them up instead of stepping around them. Diff against the
        # copy actually selected, since that is the shot being pulled today.
        target = next((e for e in matches if e["selected"]), matches[0])
        return {
            "action": "replace",
            "name": target["name"],
            "replaceIds": [e["id"] for e in matches],
            "version": target["version"],
            "diff": diff_bodies(target["body"], body),
            "family": family,
        }

    if not family:
        return {"action": "create", "name": versioned_name(base, 1), "replaceIds": [],
                "version": 1, "diff": {"params": [], "structural": []}, "family": family}

    version = max(e["version"] for e in family) + 1
    previous = family[-1]
    return {
        "action": "newVersion",
        "name": versioned_name(base, version),
        "replaceIds": [],
        "version": version,
        "diff": diff_bodies(previous["body"], body) if previous["body"] else
                {"params": [], "structural": ["a different shot"]},
        "family": family,
    }


# Where a profile can come from, in the order a bare name is looked up.
# "pushed" is what this app last sent to the machine under that name. It comes
# first because a push renames the profile after the bean, and the profile
# generated for a bean carries the bean's name too: without a copy of what was
# sent, a shot would be judged against one that never ran.
# "generated" is this project's own output, written to disk by
# save_generated_profile so that pushing it, and later diagnosing a shot pulled
# on it, both go through the ordinary by-name lookup instead of a parallel path.
PROFILE_SOURCES = ("pushed", "stock", "community", "generated")


def load_profile_file(data_dir: pathlib.Path, source: str, name: str) -> dict | None:
    """Load a synced (normalized) profile from data/profiles/<source>/ by its name."""
    if source not in PROFILE_SOURCES:
        return None
    path = data_dir / "profiles" / source / safe_filename(name)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def resolve_profile(data_dir: pathlib.Path, source: str, name: str) -> dict | None:
    """Find a normalized profile by name, whichever library it happens to be in.

    A shot records the profile the *machine* had selected, so its source is
    "machine" — which load_profile_file rejects, returning None and quietly
    dropping the diagnosis back to elapsed-time guesswork. The profile's *name*
    is the real handle: "IUIUIU Classic" is on the machine and also in the
    community library. Try the named source first, then the other one.
    """
    if not (name or "").strip():
        return None
    order = [source] if source in PROFILE_SOURCES else []
    order += [s for s in PROFILE_SOURCES if s not in order]
    for src in order:
        profile = load_profile_file(data_dir, src, name)
        if profile is not None:
            return profile
    return None


def profile_source_of(data_dir: pathlib.Path, name: str) -> str | None:
    """Which local library holds `name`, or None if none does."""
    for src in PROFILE_SOURCES:
        if load_profile_file(data_dir, src, name) is not None:
            return src
    return None


def save_generated_profile(data_dir: pathlib.Path, profile: dict) -> str | None:
    """Write a generated profile to the library so it can be pushed and re-read.

    Both forms are written: the normalized one under data/profiles/generated/,
    and its firmware equivalent under _raw/generated/. That is what lets
    `_handle_apply` push it through exactly the same code path as a community
    profile — load by name, bounds-check, preview, confirm — and what lets a
    shot pulled on it still resolve to a profile weeks later, so `diagnose` can
    read its commanded flow instead of falling back to guessing from the clock.

    Returns the profile name, or None if it has none.
    """
    from advisor.sync import denormalize_profile

    name = (profile.get("name") or "").strip()
    if not name:
        return None
    _save_both(data_dir, "generated", name, profile, denormalize_profile(profile))
    return name


def _save_both(data_dir: pathlib.Path, source: str, name: str, normalized: dict, raw: dict) -> None:
    folder = data_dir / "profiles"
    jsonfile.write(folder / source / safe_filename(name), normalized)
    jsonfile.write(folder / "_raw" / source / safe_filename(name), raw)


def load_raw_profile(data_dir: pathlib.Path, source: str, name: str) -> dict | None:
    """Load the preserved firmware-format profile (for pushing), or None if not synced."""
    if source not in PROFILE_SOURCES:
        return None
    path = data_dir / "profiles" / "_raw" / source / safe_filename(name)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def list_profiles(host: str, data_dir: pathlib.Path | None = None) -> list[dict]:
    """The profiles currently on the machine: [{"id": 1, "name": ..., "selected": bool}].

    Read-only (`GET /api/profiles/all`). Cached under data/state/ so the picker
    still has something to show while the machine is switched off — which is most
    of the day.
    """
    cache = (data_dir / "state" / "machine_profiles.json") if data_dir else None
    try:
        with httpx.Client(timeout=_TIMEOUT) as client:
            raw = _profiles_list(client.get(f"http://{host}/api/profiles/all").json())
    except Exception:
        if cache and cache.exists():
            try:
                return json.loads(cache.read_text())
            except Exception:
                pass
        return []

    out = []
    for p in raw:
        name = str(p.get("name", "")).strip()
        if not name:
            continue
        selected = p.get("selected")
        out.append({
            "id": _profile_id(p),
            "name": name,
            # The firmware sends "true"/"false" as strings.
            "selected": str(selected).strip().lower() == "true" if selected is not None else False,
        })
    if cache and out:
        jsonfile.write(cache, out)
    return out


def check(profile: dict, body: dict | None = None) -> tuple[bool, str]:
    """Run the safety bounds check. Returns (ok, message).

    `body` is the firmware JSON about to be sent. Pass it whenever there is one:
    the normalized profile leaves out some of what the machine will act on.
    """
    try:
        bounds_check(profile)
        if body is not None:
            bounds_check_raw(body)
            # Fine in a library, where the push fills it in; not in what is sent.
            weight = (body.get("globalStopConditions") or {}).get("weight")
            validation.within("target weight", weight, 0, validation.WEIGHT_MAX, "g")
            if weight is not None and float(weight) == 0:
                raise BoundsError("there is no target weight to stop the shot at")
        return True, "Within safe bounds (85–98°C, 0–12 bar, 0–10 ml/s)."
    except BoundsError as exc:
        return False, f"BLOCKED — {exc}"


def _profiles_list(data: object) -> list[dict]:
    """Normalize a /api/profiles/all response into a list of profile dicts."""
    if isinstance(data, list):
        return [p for p in data if isinstance(p, dict)]
    if isinstance(data, dict):
        for key in ("profiles", "items", "data"):
            if isinstance(data.get(key), list):
                return [p for p in data[key] if isinstance(p, dict)]
    return []


def _profile_id(p: dict):
    for k in ("id", "profileId", "_id"):
        if p.get(k) is not None:
            return p[k]
    return None


def _fmt(v) -> str:
    """Trim a number for display: 94.5 → '94.5', 54.0 → '54'."""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v)


def build_push_body(raw: dict, new_name: str, params: dict | None = None) -> tuple[dict, str]:
    """Return (firmware body, human summary) for a push: `raw` with its name set to
    `new_name` and the engine's recommended parameters baked in.

    `params` may contain `temperature`, `doseGrams`, `yieldGrams` — each applied only
    when present. Phase data (pressure/flow curves, per-phase stops) is never touched.
    """
    body = copy.deepcopy(raw)
    body["name"] = new_name
    body.pop("id", None)
    body.pop("profileId", None)

    params = params or {}
    changes: list[str] = []

    temp = params.get("temperature")
    if temp is not None:
        old = raw.get("waterTemperature")
        body["waterTemperature"] = temp
        changes.append(f"temp {_fmt(old)}→{_fmt(temp)}°C" if old is not None else f"temp {_fmt(temp)}°C")

    yld = params.get("yieldGrams")
    if yld is not None:
        gsc = body.setdefault("globalStopConditions", {})
        old = gsc.get("weight")
        gsc["weight"] = yld
        changes.append(f"yield {_fmt(old)}→{_fmt(yld)}g" if old else f"yield {_fmt(yld)}g")

    dose = params.get("doseGrams")
    if dose is not None or yld is not None:
        recipe = body.setdefault("recipe", {})
        if dose is not None:
            recipe["coffeeIn"] = dose
        if yld is not None:
            recipe["coffeeOut"] = yld
        if dose:
            recipe["ratio"] = round(yld / dose, 2) if yld else recipe.get("ratio")
        if dose is not None and yld is not None:
            changes.append(f"{_fmt(dose)}g in (1:{_fmt(round(yld / dose, 2)) if dose else '?'})")
        elif dose is not None:
            changes.append(f"{_fmt(dose)}g in")

    summary = " · ".join(changes) if changes else "no parameter changes"
    return body, summary


def delete_profile(host: str, profile_id, confirm: bool = False,
                   client: "httpx.Client | None" = None) -> dict:
    """Remove one profile from the machine by id. Dry-run unless `confirm`.

    The second and last write path in this module (see the read-only guard in
    tests/test_offline.py). Split out of push_profile so that both replacing a
    profile and tidying duplicates go through one place that actually checks
    whether the machine did what it was asked.

    **The firmware refuses to delete the currently selected profile**, and that
    refusal is why duplicates piled up: the old code fired this and ignored the
    answer, so a failed delete looked exactly like a successful one and the
    import went ahead regardless. Select something else first — push_profile
    selects the replacement before deleting what it replaces.

    Returns {"status": "deleted"|"dry-run"|"error", "message": ...}.
    """
    if not confirm:
        return {"status": "dry-run",
                "message": f"Would delete profile {profile_id} on {host}. Nothing sent."}
    try:
        if client is not None:
            resp = client.delete(f"/api/profile-select/{profile_id}")
        else:
            with httpx.Client(timeout=_TIMEOUT) as c:
                resp = c.delete(f"http://{host}/api/profile-select/{profile_id}")
        if not resp.is_success:
            return {"status": "error",
                    "message": (f"The machine refused to delete profile {profile_id} "
                                f"(HTTP {resp.status_code}). If it is the selected "
                                "profile, select another one first.")}
        return {"status": "deleted", "message": f"Deleted profile {profile_id}."}
    except Exception as exc:
        return {"status": "error", "message": f"Couldn't delete profile {profile_id}: {exc}"}


def prepare_push(
    host: str,
    data_dir: pathlib.Path,
    source: str,
    name: str,
    bean_name: str = "",
    params: dict | None = None,
) -> dict | None:
    """Everything a person needs to see before saying yes. Sends nothing.

    The web page and the command line both confirm against this and then hand it
    to `push_prepared`, so what is shown, what is checked and what is sent are
    the same thing. None if no local library holds the profile.

    `profile` is the final version, with the numbers in `params` already in it.
    """
    from advisor.sync import normalize_profile

    if load_profile_file(data_dir, source, name) is None:
        # A shot remembers its profile as "machine", which is not a library.
        source = profile_source_of(data_dir, name) or ""
    profile = load_profile_file(data_dir, source, name)
    if profile is None:
        return None
    raw = load_raw_profile(data_dir, source, name)
    prepared = {"host": host, "dataDir": data_dir, "source": source, "raw": raw,
                "params": params, "libraryProfile": profile, "profile": profile,
                "newName": bean_name or name, "summary": "", "plan": None}
    if raw is None:
        prepared["boundsOk"], prepared["bounds"] = check(profile)
        return prepared

    body, prepared["summary"] = build_push_body(raw, bean_name or name, params)
    prepared["boundsOk"], prepared["bounds"] = check(profile, body)
    if not prepared["boundsOk"]:
        return prepared
    try:
        plan = plan_push(host, bean_name or name, body, data_dir)
    except Exception:       # a machine we can't compare with must not block the preview
        log.exception("couldn't plan the push")
        plan = {"action": "create", "name": bean_name or name, "replaceIds": [],
                "version": 1, "diff": {"params": [], "structural": []}, "family": []}
    prepared["plan"], prepared["newName"] = plan, plan["name"]
    prepared["profile"] = {**normalize_profile(body, source), "name": plan["name"]}
    return prepared


def describe_push(prepared: dict) -> str:
    """What saying yes will do, in a sentence or two."""
    host, summary, plan = prepared["host"], prepared["summary"], prepared["plan"]
    if not prepared["boundsOk"]:
        return "Nothing will be sent."
    if plan is None:
        return (f"Can't push yet — the firmware version of '{prepared['libraryProfile']['name']}' "
                "isn't stored locally. Run `recommend sync` (re-sync) first.")
    changed = summary != "no parameter changes"
    diff = describe_diff(plan["diff"])
    if plan["action"] == "replace":
        will = (f"Replaces '{plan['name']}' on {host} — " + (diff or "no measurable change")
                + ". Same shot, new settings, so it overwrites rather than "
                  "leaving you two profiles with the same name.")
    elif plan["action"] == "newVersion":
        will = (f"Creates '{plan['name']}' on {host} — a different "
                f"shot from '{plan['family'][-1]['name']}'" + (f" ({diff})" if diff else "")
                + ". Both stay on the machine.")
    else:
        will = (f"Import to {host} as '{plan['name']}'" + (f" — {summary}" if changed else "")
                + " and select it.")
    # Always state the numbers actually being baked in. The replace/newVersion
    # wording describes the *shot*, and on its own it would leave a temperature
    # you just typed unconfirmed anywhere on screen.
    return will + (f" Sending {summary}." if changed else "")


def push_prepared(prepared: dict) -> dict:
    """Send what `prepare_push` described. Caller must have confirmed."""
    if not prepared["boundsOk"]:
        return {"status": "blocked", "message": prepared["bounds"]}
    plan, name = prepared["plan"], prepared["newName"]
    result = push_profile(
        prepared["host"], prepared["source"], prepared["libraryProfile"], prepared["raw"],
        name, prepared["params"],
        # Only what was shown. Left to look for itself, push_profile would delete
        # a profile of this name that an offline preview couldn't see.
        replace=bool(plan and plan["replaceIds"]),
        replace_ids=plan["replaceIds"] if plan else None)
    if plan:
        result.update(action=plan["action"], name=name)
    if result["status"] == "pushed":
        body, _ = build_push_body(prepared["raw"], name, prepared["params"])
        try:
            _save_both(prepared["dataDir"], "pushed", name,
                       {**prepared["profile"], "source": "pushed"}, body)
        except OSError as exc:     # it is on the machine either way; say both
            result["message"] += f" (Couldn't keep a local copy: {exc})"
    return result


def push_profile(
    host: str,
    source: str,
    normalized: dict,
    raw: dict | None,
    new_name: str,
    params: dict | None = None,
    replace: bool = True,
    replace_ids=None,
) -> dict:
    """Import a profile under `new_name`, with the recommended `params` baked in, and
    select it. Caller must have confirmed.

    Returns {"status": ..., "message": ...}:
      - "pushed"      imported and selected on the machine
      - "needs_sync"  the firmware JSON isn't available locally (run `recommend sync`)
      - "blocked"     failed a safety bounds check, nothing sent
      - "error"       an attempt was made and the machine rejected it / was unreachable
    """
    ok, msg = check(normalized)
    if not ok:
        return {"status": "blocked", "message": msg}

    if raw is None:
        return {
            "status": "needs_sync",
            "message": (
                f"The firmware version of '{normalized.get('name', '?')}' isn't stored "
                "locally yet. Run `recommend sync` (re-sync) to enable pushing."
            ),
        }

    body, summary = build_push_body(raw, new_name, params)

    # Bounds-check the FINAL body, every number in it, before sending anything.
    ok, msg = check(normalized, body)
    if not ok:
        return {"status": "blocked", "message": msg}

    base = f"http://{host}"
    try:
        with httpx.Client(base_url=base, timeout=_TIMEOUT) as client:
            # Note the order: import, select, *then* delete what this replaces.
            #
            # Deleting first looks tidier and is wrong twice. The firmware will
            # not delete the profile that is currently selected — and after a
            # previous push, that is exactly the profile being replaced — so the
            # delete failed and the import added a duplicate under the same name.
            # And had the import then failed, a delete-first order would have
            # left the machine with no copy at all. Selecting the new one frees
            # the old one for deletion, and nothing is removed until its
            # replacement is safely on the machine.
            stale_ids = []
            if replace:
                if replace_ids:
                    stale_ids = list(replace_ids)
                else:
                    try:
                        existing = _profiles_list(client.get("/api/profiles/all").json())
                        stale_ids = [
                            _profile_id(p) for p in existing
                            if str(p.get("name", "")).strip() == new_name
                            and _profile_id(p) is not None
                        ]
                    except Exception:
                        stale_ids = []  # listing is best-effort; the import still proceeds

            resp = client.post("/api/profile", json=body)
            resp.raise_for_status()

            # Resolve the new profile's id: from the response, else by re-reading the list.
            new_id = None
            try:
                rj = resp.json()
                new_id = _profile_id(rj) if isinstance(rj, dict) else None
            except Exception:
                pass
            if new_id is None:
                matches = [p for p in _profiles_list(client.get("/api/profiles/all").json())
                           if str(p.get("name", "")).strip() == new_name]
                if matches:
                    new_id = _profile_id(matches[-1])

            selected = False
            if new_id is not None:
                sel = client.post(f"/api/profile-select/{new_id}")
                selected = sel.is_success

            # Now that the replacement is selected, the old copy is deletable.
            deleted, failed = 0, []
            for pid in stale_ids:
                if pid == new_id:
                    continue
                result = delete_profile(host, pid, confirm=True, client=client)
                if result["status"] == "deleted":
                    deleted += 1
                else:
                    failed.append(str(pid))

        note = " (replaced the previous one)" if deleted else ""
        detail = f" [{summary}]" if summary and summary != "no parameter changes" else ""
        warn = ""
        if failed:
            # Say it. A silently failed delete is how two profiles ended up with
            # the same name and no way to tell them apart.
            warn = (f" WARNING: couldn't remove the older copy (id {', '.join(failed)}), "
                    f"so '{new_name}' now appears twice — delete it on the touchscreen, "
                    "or run `recommend profiles --dedupe`.")
        if selected:
            return {"status": "pushed",
                    "message": f"Imported and selected '{new_name}' on {host}{note}.{detail}{warn}"}
        return {
            "status": "pushed",
            "message": (
                f"Imported '{new_name}' on {host}{note}.{detail} Couldn't auto-select it — "
                f"select it on the machine touchscreen.{warn}"
            ),
        }
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:200] if exc.response is not None else str(exc)
        return {"status": "error", "message": f"Machine rejected the import ({exc.response.status_code}): {detail}"}
    except httpx.HTTPError as exc:
        return {"status": "error", "message": f"Could not reach {host}: {exc}"}


# ── websocket listening (read-only) ─────────────────────────────────────────────
#
# The machine exposes a websocket at /ws that stays silent while idle and appears
# to push during a shot. Its protocol isn't published — the firmware source isn't
# in the public repo — so it has to be learned by watching a real shot.
#
# Strictly listen-only: after the standard handshake this sends nothing. Poking an
# undocumented control socket on a mains appliance with guessed payloads is not a
# safe way to explore it.

WS_PATH = "/ws"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def ws_listen(host: str, seconds: float = 60.0, path: str = WS_PATH,
              recv_timeout: float = 0.0):
    """Yield (elapsed, opcode, payload) for each data frame the machine pushes.

    `opcode` is 0x1 for text and 0x2 for binary; `payload` is raw bytes either
    way. Binary matters: this machine speaks protobuf over /ws and sends no text
    frames at all, so an earlier version of this function — which yielded only
    text — reported an idle socket during a live shot. See advisor.wsproto.

    `recv_timeout` bounds how long a single recv() blocks; 0 means "until the
    deadline". A long-running listener wants a small value so it notices a dead
    connection and can be shut down promptly, while `recommend wsprobe` wants
    the default. A timeout is not an error: the socket is simply idle, which is
    what /ws does between shots.

    Raises RuntimeError if the handshake is refused.
    """
    import base64
    import hashlib
    import os
    import socket
    import time

    hostname, _, port = host.partition(":")
    port = int(port or 80)
    key = base64.b64encode(os.urandom(16)).decode()
    request = (
        f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    )
    expected = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()

    sock = socket.create_connection((hostname, port), timeout=8)
    started = time.monotonic()
    try:
        sock.sendall(request.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("connection closed during the handshake")
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        text = head.decode("latin-1")
        if "101" not in text.split("\r\n")[0]:
            raise RuntimeError(f"handshake refused: {text.splitlines()[0]}")
        if expected not in text:
            raise RuntimeError("handshake accept key did not match")

        data, deadline = rest, started + seconds

        def _fill(size: int) -> bool:
            """Read until `data` holds `size` bytes. False: closed, or out of time."""
            nonlocal data
            while len(data) < size:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                sock.settimeout(max(0.1, min(recv_timeout, left) if recv_timeout else left))
                try:
                    chunk = sock.recv(16384)
                except TimeoutError:
                    continue          # idle, or paused mid-frame: not a failure
                except OSError:
                    return False
                if not chunk:
                    return False
                data += chunk
            return True

        while time.monotonic() < deadline:
            if not _fill(2):
                return
            opcode, length, offset = data[0] & 0x0F, data[1] & 0x7F, 2
            extra = {126: 2, 127: 8}.get(length, 0)
            if extra:
                offset += extra
                if not _fill(offset):
                    return
                length = int.from_bytes(data[2:offset], "big")
            if not _fill(offset + length):
                return
            payload, data = data[offset:offset + length], data[offset + length:]
            if opcode == 0x8:      # close
                return
            if opcode in (0x1, 0x2):   # text, binary
                yield time.monotonic() - started, opcode, payload
    finally:
        sock.close()


# How long one listening session runs before it is torn down and reopened. Long
# enough that a shot is never split across a reconnect, short enough that a
# half-dead socket the OS hasn't noticed gets replaced within the hour.
WS_SESSION_SECONDS = 900.0
WS_RECONNECT_SECONDS = 5.0
# The machine is switched off most of the day. Back off rather than knock on a
# closed door every five seconds for hours.
WS_RECONNECT_MAX_SECONDS = 60.0
WS_RECV_TIMEOUT = 1.0


def ws_frames(host: str, stop_event, path: str = WS_PATH, on_error=None):
    """Yield (opcode, payload) frames from the machine forever, reconnecting until stopped.

    A thin loop over ws_listen — deliberately, so the "exactly one sendall"
    guarantee lives in one place and one test pins it. `stop_event` is anything
    with .is_set() and .wait(); `on_error` (if given) is called with each
    connection failure so a caller can log it once rather than per attempt.
    """
    delay = WS_RECONNECT_SECONDS
    while not stop_event.is_set():
        try:
            for _elapsed, opcode, payload in ws_listen(
                    host, seconds=WS_SESSION_SECONDS, path=path,
                    recv_timeout=WS_RECV_TIMEOUT):
                if stop_event.is_set():
                    return
                delay = WS_RECONNECT_SECONDS   # a frame arrived: the machine is up
                yield opcode, payload
        except Exception as exc:      # refused, unreachable, mid-session reset
            if on_error is not None:
                on_error(exc)
            delay = min(delay * 2, WS_RECONNECT_MAX_SECONDS)
        if stop_event.is_set():
            return
        stop_event.wait(delay)

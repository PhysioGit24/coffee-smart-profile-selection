"""CLI entry point: `recommend sync`, `recommend ask`, and `recommend coffee <path>`."""

import argparse
import json
import logging
import os
import pathlib
import sys
from datetime import datetime

from advisor import (calibrate, coffee_input, diagnose, engine, machine, power, prefs,
                    shots, store, sync, wsproto)
from advisor import capture as capture_mod
from advisor.coffee_input import VALID_PROCESSES, VALID_ROAST_LEVELS, match_process
from advisor.validation import BoundsError, validate_coffee, validate_recommendation

# Default data directory: two levels up from src/advisor/ → project root / data
_DEFAULT_DATA_DIR = pathlib.Path(__file__).resolve().parent.parent.parent / "data"
_DEFAULT_HOST = "gaggiuino.local"
_HOST_ENV_VAR = "GAGGIUINO_MACHINE_HOST"


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(format="%(levelname)s: %(message)s", level=level)


def _num(value) -> float:
    """Firmware status values arrive as strings; coerce, defaulting to 0."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _resolve_machine_host(args: argparse.Namespace) -> None:
    """Fill in the machine address: flag > env > saved state > gaggiuino.local.

    `gaggiuino.local` is mDNS and doesn't resolve everywhere (many Linux boxes have no
    avahi-daemon), so the saved address in data/state/machine.json is what makes
    the machine reachable at all. Set it with `recommend probe --save`.
    """
    attr = "machine_host" if hasattr(args, "machine_host") else "host"
    if not hasattr(args, attr):
        return
    if getattr(args, attr):
        return  # explicit flag wins
    saved = None
    if hasattr(args, "data_dir"):
        saved = shots.get_machine_host(pathlib.Path(args.data_dir))
    setattr(args, attr, os.environ.get(_HOST_ENV_VAR) or saved or _DEFAULT_HOST)


# ── sync ──────────────────────────────────────────────────────────────────────


def cmd_sync(args: argparse.Namespace) -> None:
    data_dir = pathlib.Path(args.data_dir)

    if not args.skip_stock:
        print(f"Syncing stock profiles from {args.host} ...")
        try:
            n = sync.sync_stock(args.host, data_dir / "profiles" / "stock")
            print(f"  {n} stock profile(s) saved.")
        except Exception as exc:
            print(f"  ERROR pulling stock profiles: {exc}", file=sys.stderr)
            print("  Is the machine online? Try --skip-stock to sync community only.", file=sys.stderr)

    if not args.skip_community:
        print("Syncing community profiles from GitHub ...")
        try:
            n = sync.sync_community(data_dir / "profiles" / "community")
            print(f"  {n} community profile(s) saved.")
        except Exception as exc:
            print(f"  ERROR syncing community profiles: {exc}", file=sys.stderr)


# ── ask (interactive) ─────────────────────────────────────────────────────────

def _ask(label: str, hint: str = "", required: bool = False) -> str:
    suffix = f"  ({hint})" if hint else ""
    prompt = f"  {label}{suffix}: "
    while True:
        value = input(prompt).strip()
        if value or not required:
            return value
        print(f"  ✗ {label} is required.")


def _roast_date_prompt() -> str | None:
    """Prompt for an optional DD-MM roast date; returns ISO string or None."""
    while True:
        raw = _ask("Roast date              ", "optional, DD-MM  e.g. 13-08")
        if not raw:
            return None
        parsed = coffee_input.parse_roast_date(raw)
        if parsed:
            print(f"  → interpreted as {datetime.fromisoformat(parsed).strftime('%-d %b %Y')}")
            return parsed
        print(f"  ✗ Date '{raw}' is not in DD-MM format (e.g. 13-08).")


def _prompt_coffee(data_dir: pathlib.Path) -> dict:
    """Interactively collect coffee details and return a dict for engine.recommend()."""
    print()
    print("── What coffee are you using? " + "─" * 42)
    print()

    name = _ask("Name / description      ", "optional — or a saved name to reuse")

    # Library fast path: reuse a previously-saved bean, re-asking only the roast date.
    if name:
        saved = store.find_coffee(data_dir, name)
        if saved:
            print(f"\n  ✓ Found saved coffee: {saved.get('name', '?')}"
                  + (f"  ·  {saved['roaster']}" if saved.get("roaster") else ""))
            bits = []
            if saved.get("roastLevel"):
                bits.append(saved["roastLevel"])
            if saved.get("process"):
                bits.append(saved["process"])
            if saved.get("origin", {}).get("region"):
                bits.append(saved["origin"]["region"])
            if bits:
                print(f"    {'  ·  '.join(bits)}")
            use = _ask("  Use these saved details? [Y/n]", "").strip().lower()
            if use in ("", "y", "yes"):
                print()
                roast_date = _roast_date_prompt()
                print()
                return store.record_to_coffee(saved, roast_date)
            print("  OK — entering fresh details.\n")

    roaster = _ask("Roaster                 ", "optional, e.g. Tsukcaffe")
    area = _ask("Origin / area           ", "optional, e.g. Yirgacheffe, Ethiopia")
    altitude_raw = _ask("Altitude (m)            ", "optional, e.g. 1800 or 1500-1800")
    variety = _ask("Variety / coffee type   ", "optional, e.g. Geisha, Bourbon")

    # Process — partial match accepted
    process_str = None
    while True:
        raw = _ask("Process                 ", "washed / natural / honey / anaerobic / other")
        if not raw:
            break
        matched = match_process(raw)
        if matched:
            process_str = matched
            if matched != raw.strip().lower():
                print(f"  → interpreted as '{matched}'")
            break
        print(f"  ✗ Unrecognised process '{raw}'. Valid: {', '.join(VALID_PROCESSES)}")

    # Roast level — required, re-prompt on invalid
    roast_level = ""
    while True:
        raw = _ask(
            "Roast level             ",
            "REQUIRED — light / medium-light / medium / medium-dark / dark",
            required=True,
        )
        if raw.lower() in VALID_ROAST_LEVELS:
            roast_level = raw.lower()
            break
        print(f"  ✗ '{raw}' is not valid. Choose: {', '.join(VALID_ROAST_LEVELS)}")

    # Roast date — optional, DD-MM format (year inferred)
    roast_date = _roast_date_prompt()

    notes = _ask("Tasting notes           ", "optional, e.g. floral, honey, lemon")

    print()

    return coffee_input.build_coffee(
        roast_level=roast_level,
        name=name,
        roaster=roaster,
        area=area,
        altitude=coffee_input.parse_altitude(altitude_raw),
        variety=variety,
        process=process_str,
        roast_date=roast_date,
        notes=notes,
    )


def cmd_ask(args: argparse.Namespace) -> None:
    data_dir = pathlib.Path(args.data_dir)
    coffee_data = _prompt_coffee(data_dir)

    saved_path = store.save_coffee(data_dir, coffee_data)
    if saved_path:
        print(f"(saved to your coffee library — reuse it next time by name)\n")

    profiles = engine.load_profiles(data_dir)
    if not profiles:
        print("Warning: no profiles loaded. Run `recommend sync` first.", file=sys.stderr)

    rec = engine.recommend(_one_off_overrides(coffee_data, args), profiles, data_dir)
    _print_recommendation(rec)

    if not args.apply:
        print("DRY RUN — not sending to machine. Pass --apply to push the profile.")
        return

    _handle_apply(rec, args.host, data_dir, coffee_data)


# ── coffee ────────────────────────────────────────────────────────────────────


_CONFIDENCE_LABELS = {
    "high": "high  (clean match — see rationale)",
    "low": "low  (caveats apply — see rationale)",
}


def _print_recommendation(rec: dict) -> None:
    profile = rec["recommendedProfile"]
    conf = rec.get("confidence", "unknown")
    print(f"\nRecommended profile : {profile['name']}  [{profile['source']}]")
    print(f"Confidence          : {_CONFIDENCE_LABELS.get(conf, conf)}")
    print(f"Temperature         : {rec.get('suggestedTemperatureC', '?')}°C")
    dose = rec.get("suggestedDoseGrams")
    yld = rec.get("suggestedYieldGrams")
    ratio = rec.get("suggestedRatio")
    if dose and yld and ratio:
        print(f"Dose / yield        : {dose}g in / {yld}g out  ({ratio})")
    grind = rec.get("grindDirection")
    if grind:
        print(f"Grind               : {grind}")
    print(f"\nRationale:\n  {rec['rationale']}")
    alts = rec.get("alternatives", [])
    if alts:
        print("\nAlternatives:")
        for a in alts:
            why = a.get("why", "")
            # Wrap long why text at ~72 chars with consistent indent
            words = why.split()
            lines: list[str] = []
            current = ""
            for word in words:
                if len(current) + len(word) + 1 > 72:
                    lines.append(current)
                    current = word
                else:
                    current = f"{current} {word}".strip()
            if current:
                lines.append(current)
            indent = "      "
            wrapped = f"\n{indent}".join(lines)
            print(f"  • {a['name']}  [{a.get('source', '?')}]")
            print(f"    → {wrapped}")
    print()


def _handle_apply(rec: dict, host: str, data_dir: pathlib.Path, coffee: dict | None = None) -> None:
    profile_ref = rec["recommendedProfile"]
    source = profile_ref["source"]
    name = profile_ref["name"]

    profile = machine.load_profile_file(data_dir, source, name)
    if profile is None:
        print(f"Profile '{name}' ({source}) not found in the synced library. Run `recommend sync`.", file=sys.stderr)
        return

    ok, bmsg = machine.check(profile)
    if not ok:
        print(bmsg, file=sys.stderr)
        return

    raw = machine.load_raw_profile(data_dir, source, name)
    if raw is None:
        print(
            f"Can't push '{name}' yet — its firmware version isn't stored locally. "
            "Run `recommend sync` (re-sync) first.",
            file=sys.stderr,
        )
        return

    coffee = coffee or {}
    new_name = machine.profile_name_for(coffee.get("name", ""), coffee.get("roaster", "")) or name
    params = {
        "temperature": rec.get("suggestedTemperatureC"),
        "doseGrams": rec.get("suggestedDoseGrams"),
        "yieldGrams": rec.get("suggestedYieldGrams"),
    }
    _, summary = machine.build_push_body(raw, new_name, params)

    print(f"About to import '{new_name}' to {host} (replaces any existing profile of that name) and select it.")
    if summary != "no parameter changes":
        print(f"Adjustments: {summary}")
    print(f"Bounds: {bmsg}")
    if input("Confirm push? [y/N] ").strip().lower() != "y":
        print("Aborted.")
        return

    result = machine.push_profile(host, source, profile, raw, new_name, params)
    print(result["message"])


def cmd_serve(args: argparse.Namespace) -> None:
    from advisor import web

    web.serve(args.host, args.port, pathlib.Path(args.data_dir), args.machine_host)


def cmd_coffees(args: argparse.Namespace) -> None:
    data_dir = pathlib.Path(args.data_dir)

    if args.delete:
        if store.delete_coffee(data_dir, args.delete):
            print(f"Deleted '{args.delete}' from your coffee library.")
        else:
            print(f"No saved coffee matched '{args.delete}'.", file=sys.stderr)
            sys.exit(1)
        return

    coffees = store.list_coffees(data_dir)
    if not coffees:
        print("Your coffee library is empty. Run `recommend ask` to add one.")
        return

    print(f"Saved coffees ({len(coffees)}):\n")
    for c in coffees:
        header = c.get("name", "?")
        if c.get("roaster"):
            header += f"  ·  {c['roaster']}"
        bits = [c.get("roastLevel", "?"), c.get("process", "")]
        region = c.get("origin", {}).get("region")
        if region:
            bits.append(region)
        detail = "  ·  ".join(b for b in bits if b)
        print(f"  • {header}")
        print(f"      {detail}")
        print(f"      id: {c.get('id', '?')}")


def cmd_capture(args: argparse.Namespace) -> None:
    from advisor import capture

    logging.getLogger().setLevel(logging.INFO)  # show shot start/end/save events
    capture.run_foreground(pathlib.Path(args.data_dir), args.host,
                           idle_timeout_s=args.idle_timeout,
                           max_shot_s=args.max_shot,
                           activity_arm_g=args.activity_arm)


def cmd_shots(args: argparse.Namespace) -> None:
    data_dir = pathlib.Path(args.data_dir)
    recs = shots.list_shots(data_dir, args.coffee)
    if not recs:
        print("No shots recorded yet. Start `recommend serve` (or `recommend capture`) and pull a shot.")
        return
    print(f"Recorded shots ({len(recs)}):\n")
    for s in recs:
        who = s.get("coffeeName") or s.get("coffeeId") or "?"
        prof = s.get("profileName") or "—"
        print(f"  • {s.get('timestamp', '?')}  —  {who}")
        print(
            f"      profile: {prof} [{s.get('profileSource', '?')}]  ·  "
            f"{s.get('durationSeconds', '?')}s  ·  {s.get('finalWeightGrams', '?')}g out  ·  "
            f"peak {s.get('peakPressureBar', '?')} bar"
        )


def cmd_import_shots(args: argparse.Namespace) -> None:
    """Compare the machine's memory card with what's recorded; --apply saves the gaps."""
    import httpx

    from advisor import card

    data_dir = pathlib.Path(args.data_dir)
    try:
        found = card.scan(args.host, data_dir, args.limit)
    except card.CardError as exc:
        print(f"Can't read the memory card: {exc}.", file=sys.stderr)
        sys.exit(1)
    except (httpx.HTTPError, ValueError) as exc:
        print(f"Can't read shots from {args.host}: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
    if not found:
        print("The machine has no saved shots. Check that the memory card is in and pull a shot.")
        return

    def grams(value):
        return "no weight" if value is None else f"{value:.1f}g"

    label = {"new": "NEW", "have": "already recorded", "short": "too short, skipped",
             "undated": "no valid date, skipped"}
    for f in found:
        s = f["shot"]
        line = (f"  #{f['id']}  {s['timestamp']}  {s['profileName'] or '?'}  "
                f"{s['durationSeconds']}s  {grams(s['finalWeightGrams'])}  [{label[f['status']]}")
        if f["recorded"]:
            line += f": {grams(f['recorded'].get('finalWeightGrams'))}"
        print(line + "]")
    new = sum(f["status"] == "new" for f in found)
    if args.apply:
        print(f"\nSaved {card.save_new(data_dir, found)} shot(s) as unassigned.")
    else:
        print(f"\nDRY RUN: {new} new shot(s). Pass --apply to save them.")


def cmd_photo(args: argparse.Namespace) -> None:
    import base64
    import mimetypes

    from advisor import vision

    path = pathlib.Path(args.photo)
    if not path.exists():
        print(f"Error: photo not found: {args.photo}", file=sys.stderr)
        sys.exit(1)

    media_type = mimetypes.guess_type(str(path))[0] or "image/jpeg"
    image_b64 = base64.b64encode(path.read_bytes()).decode("ascii")

    print(f"Reading {path.name} ...")
    try:
        fields = vision.extract_coffee_from_image(image_b64, media_type)
    except (RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    if not fields:
        print("Nothing legible found in the image.")
        return

    print("\nRead from photo:")
    for k, v in fields.items():
        print(f"  {k:11s}: {v}")
    print()

    if "roastLevel" not in fields:
        print(
            "No roast level could be read (it drives the whole recommendation).\n"
            "Run `recommend ask` and fill it in — the other fields you can copy from above."
        )
        return

    data_dir = pathlib.Path(args.data_dir)
    coffee = coffee_input.build_coffee(
        roast_level=fields["roastLevel"],
        name=fields.get("name", ""),
        roaster=fields.get("roaster", ""),
        area=fields.get("area", ""),
        altitude=coffee_input.parse_altitude(fields.get("altitude", "")),
        variety=fields.get("variety", ""),
        process=coffee_input.match_process(fields.get("process", "")),
        roast_date=coffee_input.parse_roast_date(fields.get("roastDate", "")),
        notes=fields.get("notes", ""),
    )
    store.save_coffee(data_dir, coffee)

    profiles = engine.load_profiles(data_dir)
    if not profiles:
        print("Warning: no profiles loaded. Run `recommend sync` first.", file=sys.stderr)
    rec = engine.recommend(_one_off_overrides(coffee, args), profiles, data_dir)
    _print_recommendation(rec)

    if not args.apply:
        print("DRY RUN — not sending to machine. Pass --apply to push the profile.")
        return
    _handle_apply(rec, args.host, data_dir, coffee)


def cmd_coffee(args: argparse.Namespace) -> None:
    coffee_path = pathlib.Path(args.coffee)
    if not coffee_path.exists():
        print(f"Error: coffee file not found: {args.coffee}", file=sys.stderr)
        sys.exit(1)

    try:
        coffee_data = json.loads(coffee_path.read_text())
    except json.JSONDecodeError as exc:
        print(f"Error: invalid JSON in {args.coffee}: {exc}", file=sys.stderr)
        sys.exit(1)

    try:
        validate_coffee(coffee_data)
    except Exception as exc:
        print(f"Error: coffee file failed schema validation: {exc}", file=sys.stderr)
        sys.exit(1)

    data_dir = pathlib.Path(args.data_dir)
    profiles = engine.load_profiles(data_dir)
    if not profiles:
        print(
            "Warning: no profiles loaded. Run `recommend sync` first.",
            file=sys.stderr,
        )

    rec = engine.recommend(_one_off_overrides(coffee_data, args), profiles, data_dir)

    try:
        validate_recommendation(rec)
    except Exception as exc:
        # This shouldn't happen — it's a bug in our engine
        print(f"Internal error: recommendation failed validation: {exc}", file=sys.stderr)
        sys.exit(1)

    _print_recommendation(rec)

    if not args.apply:
        print("DRY RUN — not sending to machine. Pass --apply to push the profile.")
        return

    _handle_apply(rec, args.host, data_dir, coffee_data)


# ── probe ─────────────────────────────────────────────────────────────────────


def cmd_probe(args: argparse.Namespace) -> None:
    """Dump the machine's live API contract. Read-only — GETs only, never writes.

    Every "confirm against the live machine" caveat in this codebase exists
    because the status/profile payload shapes were inferred from a wrapper's
    README. This is the command that checks them, and the one to re-run after a
    firmware update.
    """
    import httpx

    from advisor import capture

    host = args.host
    print(f"Probing {host} — read-only, no writes.\n")

    def get(path: str):
        try:
            resp = httpx.get(f"http://{host}{path}", timeout=4.0)
            return resp.status_code, (resp.json() if resp.status_code == 200 else resp.text[:120])
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    code, health = get("/api/health")
    print(f"  /api/health         {code}  {health}")

    code, status = get("/api/system/status")
    print(f"  /api/system/status  {code}")
    if code != 200:
        print(f"\n  Cannot read status: {status}")
        if host == _DEFAULT_HOST:
            print(f"  {host} is an mDNS name. If this box has no mDNS resolver, pass the")
            print("  machine's IP instead:  recommend probe --host <machine-ip> --save")
        raise SystemExit(1)

    wrapped = isinstance(status, list)
    frame = (status[0] if status else {}) if wrapped else status
    print(f"      shape: {'list of ' + str(len(status)) + ' frame(s)' if wrapped else 'object'}")
    print(f"      raw:   {json.dumps(frame)[:220]}")
    print(f"      fields: {sorted(frame.keys())}")

    print("\n  What the shot listener needs:")
    checks = [
        ("pressure", capture._PRESSURE_KEYS),
        ("flow", capture._FLOW_KEYS),
        ("temperature", capture._TEMP_KEYS),
        ("weight", capture._WEIGHT_KEYS),
        ("brew flag", capture._ACTIVE_KEYS),
        ("steam flag", capture._STEAM_KEYS),
        ("profile name", capture._PNAME_KEYS),
    ]
    for label, keys in checks:
        found = next((k for k in keys if k in frame), None)
        if found:
            print(f"      {label:<13} OK       via {found!r} = {frame[found]!r}")
        else:
            print(f"      {label:<13} MISSING  (looked for {', '.join(keys)})")

    sample = capture._normalize_sample(frame)
    print(f"\n      normalized: { {k: v for k, v in sample.items() if k != 'raw'} }")

    # Where weight comes from. Predictive is a normal configuration, not a
    # fault; what matters is whether the live field actually reads non-zero,
    # because stop-on-weight targets and recorded yields both depend on it.
    code, scales = get("/api/settings/scales")
    print(f"\n  /api/settings/scales {code}")
    if code == 200 and isinstance(scales, dict):
        if scales.get("hwScalesEnabled"):
            source = "hardware scales"
        elif scales.get("btScalesEnabled"):
            source = "Bluetooth scales"
        elif scales.get("forcePredictive"):
            source = "predictive (estimated from flow — no physical scales)"
        else:
            source = "none configured"
        print(f"      weight source: {source}")
        live_weight = _num(frame.get("weight"))
        if live_weight:
            print(f"      live weight reads {live_weight:g}g — yields and stop-on-weight will work")
        else:
            print("      live weight reads 0 right now. That's expected at idle; check it again")
            print("      during a shot. If it stays 0 while coffee is flowing, recorded yields")
            print("      will be 0 and stop-on-weight targets won't be actionable.")

    code, profiles = get("/api/profiles/all")
    print(f"\n  /api/profiles/all   {code}")
    if code == 200 and isinstance(profiles, list) and profiles:
        keys = sorted(profiles[0].keys())
        longest = max(profiles, key=lambda p: len(str(p.get("name", ""))))
        print(f"      {len(profiles)} profiles, keys {keys}")
        print(f"      id key present: {'id' in keys}")
        print(f"      longest name:   {len(str(longest.get('name')))} chars  {longest.get('name')!r}")
        if len(str(longest.get("name"))) > machine.MAX_PROFILE_NAME_CHARS:
            print(
                f"      NOTE: machine.MAX_PROFILE_NAME_CHARS is {machine.MAX_PROFILE_NAME_CHARS}, "
                f"but the machine holds a longer name than that — the cap is too tight."
            )

    if args.save:
        shots.set_machine_host(pathlib.Path(args.data_dir), host)
        print(f"\n  Saved {host} as this machine's address (data/state/machine.json).")
    else:
        print(f"\n  Pass --save to remember {host} as this machine's address.")


# ── power (smart plug) ────────────────────────────────────────────────────────


def _wizard_devices(path: pathlib.Path) -> list[dict]:
    """Read the devices.json that `python -m tinytuya wizard` writes."""
    try:
        data = json.loads(path.read_text())
    except Exception as exc:
        raise SystemExit(f"Could not read {path}: {exc}")
    if not isinstance(data, list):
        raise SystemExit(f"{path} is not the wizard's device list.")
    return [d for d in data if d.get("id") and d.get("key")]


def cmd_power(args: argparse.Namespace) -> None:
    """Switch the machine's mains power via its Tuya/SmartLife plug.

    Only the wall socket — never a machine setting. See src/advisor/power.py.
    """
    data_dir = pathlib.Path(args.data_dir)

    if args.action == "discover":
        print("Listening for Tuya devices announcing themselves on the LAN "
              f"({args.seconds:g}s, passive — nothing is sent) ...\n")
        devices = power.discover(args.seconds)
        if not devices:
            print("  None found.\n")
            print("  If your plug pairs with the SmartLife or Tuya Smart app it should")
            print("  appear here — those are Tuya's own apps, and plenty of own-brand")
            print("  plugs are white-labelled Tuya hardware. If nothing shows up, it")
            print("  genuinely isn't Tuya, and a plug with a local HTTP API (Shelly,")
            print("  Tasmota, ESPHome) is the way to go instead.")
            return
        for d in devices:
            extra = ""
            if d.get("deviceId"):
                extra = f"  id={d['deviceId']}  protocol={d.get('version','?')}"
            print(f"  {d['ip']:<16}{extra}")
        if not any(d.get("deviceId") for d in devices):
            print("\n  (Install the power extra to decode device IDs: pip install -e \".[power]\")")
        print(f"\n  {len(devices)} Tuya-protocol device(s). These speak Tuya's local protocol")
        print("  whatever brand is on the case. To control one you still need its local")
        print("  key — see `recommend power setup`.")
        return

    if args.action == "setup":
        src = pathlib.Path(args.devices or "devices.json")
        if not src.exists():
            print(f"No {src} found. Run the one-time wizard first:\n"
                  f"    .venv/bin/pip install -e \".[power]\"\n"
                  f"    python -m tinytuya wizard\n"
                  f"then point at the file it writes:  recommend power setup --devices <path>",
                  file=sys.stderr)
            raise SystemExit(1)
        devices = _wizard_devices(src)
        if not devices:
            raise SystemExit(f"No devices with local keys in {src}.")
        print(f"Devices found in {src}:\n")
        for i, d in enumerate(devices, 1):
            # Never print the key.
            print(f"  {i}. {d.get('name','(unnamed)')}  id={d['id']}  ip={d.get('ip','?')}"
                  f"  ver={d.get('version','3.3')}")
        choice = input("\nWhich one powers the espresso machine? [number]: ").strip()
        try:
            dev = devices[int(choice) - 1]
        except (ValueError, IndexError):
            raise SystemExit("Cancelled — nothing saved.")
        cfg = {
            "deviceId": dev["id"],
            "ip": dev.get("ip", ""),
            "localKey": dev["key"],
            "version": float(dev.get("version", 3.4) or 3.4),
            "name": dev.get("name") or "machine plug",
            "switchDp": "1",
        }
        path = power.save_config(data_dir, cfg)
        print(f"\nSaved to {path} (owner-only; the local key stays out of git).")
        print(f"Configured: {cfg['name']} at {cfg['ip']}")
        return

    guard = power.build_guard(data_dir)
    if not guard.snapshot()["configured"]:
        print("No smart plug configured. Run `recommend power setup` first.", file=sys.stderr)
        raise SystemExit(1)

    if args.action == "identify":
        _power_identify(guard, args.host)
        return

    try:
        if args.action == "on":
            guard.set(True)
            print("Machine powered ON.")
        elif args.action == "off":
            guard.set(False)
            print("Machine powered OFF.")
        else:  # status
            state = guard.refresh()
            snap = guard.snapshot()
            label = "on" if state else ("off" if state is False else "unknown")
            print(f"{snap['name']}: {label}")
            if snap["lastError"]:
                print(f"  last error: {snap['lastError']}")
    except power.PlugUnavailable as exc:
        print(f"Plug error: {exc}", file=sys.stderr)
        raise SystemExit(1)


def _power_identify(guard: "power.PowerGuard", machine_host: str) -> None:
    """Switch the configured plug on and watch for the machine to appear.

    Answers "which of these plugs is the espresso machine?" without guessing.
    Read-only against the Gaggiuino — it only polls /api/health.
    """
    import time

    import httpx

    print(f"Switching the plug on and watching {machine_host} for up to 90s ...")
    try:
        guard.set(True)
    except power.PlugUnavailable as exc:
        print(f"Plug error: {exc}", file=sys.stderr)
        raise SystemExit(1)
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            if httpx.get(f"http://{machine_host}/api/health", timeout=2.0).status_code == 200:
                print(f"\n✓ The machine came up at {machine_host} — this is the right plug.")
                return
        except Exception:
            pass
        print(".", end="", flush=True)
        time.sleep(3)
    print(f"\n✗ {machine_host} never answered. Either this is the wrong plug, the machine "
          f"needs longer, or its address has changed (check `recommend probe`).")


# ── diagnose (Phase 2) ────────────────────────────────────────────────────────


def cmd_diagnose(args: argparse.Namespace) -> None:
    """Read a captured shot and say what to change next."""
    data_dir = pathlib.Path(args.data_dir)
    records = shots.list_shots(data_dir, args.coffee)
    if not records:
        print("No shots recorded yet." if not args.coffee
              else f"No shots recorded for '{args.coffee}'.", file=sys.stderr)
        raise SystemExit(1)

    if args.shot:
        shot = next((s for s in records if s.get("timestamp") == args.shot), None)
        if shot is None:
            print(f"No shot with timestamp '{args.shot}'.", file=sys.stderr)
            raise SystemExit(1)
    else:
        shot = records[0]

    # Attach anything given on the command line before diagnosing.
    updates = {}
    if args.rate is not None:
        updates["rating"] = args.rate
    if args.notes is not None:
        updates["notes"] = args.notes
    if args.grind is not None:
        updates["grindSetting"] = args.grind
    if getattr(args, "yield_grams", None) is not None:
        updates["yieldGrams"] = args.yield_grams
    if getattr(args, "profile", None):
        updates["profileName"] = args.profile
        updates["profileSource"] = machine.profile_source_of(data_dir, args.profile) or "machine"
    if updates:
        shot = shots.annotate_shot(data_dir, shot["timestamp"], **updates) or {**shot, **updates}

    # By name, from whichever library has it — a shot pulled on the machine's own
    # selection is sourced "machine", which is not a local library.
    profile = machine.resolve_profile(
        data_dir, shot.get("profileSource") or "", shot.get("profileName") or ""
    )

    # Earlier shots on the same bean, newest first — the Cameron guard reads this.
    history = [s for s in records
               if s.get("coffeeId") == shot.get("coffeeId") and s.get("timestamp") < shot.get("timestamp", "")]

    coffee = store.load_by_shot_id(data_dir, shot.get("coffeeId"))
    result = diagnose.diagnose(shot, profile, history=history, coffee=coffee,
                               data_dir=data_dir)
    facts = result["facts"]

    print()
    print(f"Shot        : {shot.get('timestamp')}  ·  {shot.get('coffeeName') or shot.get('coffeeId')}")
    print(f"Profile     : {shot.get('profileName') or '—'}"
          + ("" if profile else "   (not in the synced library — comparing on timing only)"))
    line = f"Measured    : {facts['yieldGrams']:g}g in {facts['durationSeconds']:g}s"
    if facts["firstDropSeconds"] is not None:
        line += f", first drop {facts['firstDropSeconds']:g}s"
    if facts["avgFlowGs"]:
        line += f", {facts['avgFlowGs']:g} g/s"
    if facts["peakPressureBar"]:
        line += f", peak {facts['peakPressureBar']:g} bar"
    print(line)
    if facts["sampleRateHz"]:
        print(f"Sampled at  : {facts['sampleRateHz']:g} Hz")
    if shot.get("rating"):
        print(f"Rated       : {shot['rating']}/5" + (f"  ·  \"{shot['notes']}\"" if shot.get("notes") else ""))
    if shot.get("grindSetting"):
        print(f"Grind       : {shot['grindSetting']}")

    print()
    print(f"→ {result['headline']}   ({result['confidence']} confidence)")
    for line in result["evidence"]:
        print(f"    · {line}")
    if result.get("secondary"):
        print(f"\n  Then, if that isn't enough: {result['secondary']}")
    print()

    # Persist the verdict so the next diagnosis can see what was already advised
    # (the Cameron guard counts consecutive "finer" calls).
    stored = {
        "change": result["change"],
        "headline": result["headline"],
        "confidence": result["confidence"],
    }
    if result.get("suggested"):
        stored["suggested"] = result["suggested"]
    shots.annotate_shot(data_dir, shot["timestamp"], diagnosis=stored)


def _one_off_overrides(coffee: dict, args: argparse.Namespace) -> dict:
    """Apply --temp / --ratio / --dose to this run only.

    A one-off and a saved preference are the same instruction with a different
    lifetime, so they take the same route: the values are written onto the
    in-memory coffee and Stage 2c honours them exactly as it would a pinned bean.
    Nothing is written to disk, so the next run starts from the recommendation.
    """
    if getattr(args, "temp", None) is not None:
        coffee["preferredTemperatureC"] = args.temp
    if getattr(args, "ratio", None):
        if engine._parse_ratio(args.ratio) is None:
            print(f"Error: '{args.ratio}' isn't a ratio — write it as 1:2.5.", file=sys.stderr)
            sys.exit(1)
        coffee["preferredRatio"] = args.ratio
    if getattr(args, "dose", None) is not None:
        coffee["preferredDoseGrams"] = args.dose
    return coffee


# ── prefs (your standing thumb on the scale) ──────────────────────────────────


def cmd_prefs(args: argparse.Namespace) -> None:
    """Show or set the offsets applied to every recommendation.

    These are instructions, not evidence: nothing here feeds `calibrate`, which
    learns from rated shots. Where you set an offset, the learned one for that
    field stands down rather than stacking — see prefs.py.
    """
    data_dir = pathlib.Path(args.data_dir)

    if args.reset:
        prefs.reset(data_dir)
        print("\nStanding preferences cleared. Recommendations come through unmodified.\n")
        return

    changed = {}
    if args.temp_offset is not None:
        changed["temperatureOffsetC"] = args.temp_offset
    if args.ratio_offset is not None:
        changed["ratioOffset"] = args.ratio_offset
    if args.off:
        changed["enabled"] = False
    if args.on:
        changed["enabled"] = True
    if changed:
        prefs.save(data_dir, **changed)

    current = prefs.load(data_dir)
    print()
    print(f"  Temperature  : {current['temperatureOffsetC']:+g}°C on every recommendation")
    print(f"  Ratio        : {current['ratioOffset']:+g}")
    print(f"  Applied      : {'yes' if current['enabled'] else 'no (switched off)'}")
    print(f"\n  {prefs.describe(data_dir)}")
    print(f"  Clamped to ±{prefs.MAX_TEMPERATURE_OFFSET_C:g}°C and "
          f"±{prefs.MAX_RATIO_OFFSET:g}; the engine's "
          f"{engine.TEMP_HARD_MIN:g}–{engine.TEMP_HARD_MAX:g}°C limit still applies on top.")
    print("  A value pinned to a specific bean beats this — see `recommend ask --temp`.\n")


# ── roast (measure how dark a roast is, from a photo) ─────────────────────────


def _print_reading(reading: dict) -> None:
    card = reading["card"]
    print()
    print(f"  Roast        : {reading['bucket']}  ({reading['score']:.0f}/100)")
    print(f"  Confidence   : {reading['confidence']:.2f}"
          + ("" if reading["calibrated"] else "   — uncalibrated, no references yet"))
    for note in reading["confidenceNotes"]:
        print(f"      · {note}")
    print(f"  Measured     : L* {reading['medianLStar']:.2f}  "
          f"a* {reading['medianAStar']:.2f}  b* {reading['medianBStar']:.2f}")
    print(f"  Evenness     : L* spread {reading['lStarIqr']:.2f} across the bed")
    print(f"  Surface oil  : {reading['specularFraction'] * 100:.1f}% of the area is sheen")
    print(f"  Reference    : card {card['areaFraction'] * 100:.1f}% of frame, "
          f"assumed L* {card['assumedLStar']:g}"
          + ("  (marginal)" if card["marginal"] else ""))
    print(f"  Sample       : {reading['sampleType']}, {reading['pixelsMeasured']} px measured")
    print()


def cmd_roast(args: argparse.Namespace) -> None:
    """Measure roast level from a photo, by colorimetry.

    Every frame must contain the reference card. Without it the lighting can't
    be divided out and any number would be meaningless, so the command refuses
    rather than guessing — see roast.py.
    """
    from advisor import roast, shots as shots_mod, store as store_mod

    data_dir = pathlib.Path(args.data_dir)

    if args.list:
        readings = roast.list_readings(data_dir)
        references = roast.load_references(data_dir)
        untrusted = roast.list_untrusted(data_dir)
        print(f"\n{len(references)} trusted reference(s), {len(readings)} reading(s), "
              f"{len(untrusted)} untrusted import(s) (never scored).\n")
        for r in references:
            print(f"  ref   {r.get('label', r['id']):<28} L* {r.get('medianLStar', 0):6.2f}"
                  f"  score {r.get('score', 0):5.1f}  [{r.get('sampleType', '?')}]")
        for r in readings[:20]:
            print(f"  read  {r.get('measuredAt', '')[:19]:<28} L* {r.get('medianLStar', 0):6.2f}"
                  f"  score {r.get('score', 0):5.1f}  {r.get('bucket', '')}")
        print()
        return

    if not args.image:
        print("Give a photo to measure, or --list. See docs/capture-protocol.md.",
              file=sys.stderr)
        sys.exit(1)

    path = pathlib.Path(args.image)
    if not path.exists():
        print(f"Error: photo not found: {args.image}", file=sys.stderr)
        sys.exit(1)

    try:
        image = roast.load_image(path)
        references = roast.load_references(data_dir)
        reading = roast.read(image, args.type, args.card_lstar, references)
    except roast.RoastError as exc:
        # A refusal, not a crash: the message says what to change and re-shoot.
        print(f"\nCan't measure this photo.\n  {exc}\n", file=sys.stderr)
        sys.exit(1)

    reading["sourceImage"] = str(path)
    _print_reading(reading)

    if args.reference:
        if args.agtron is not None:
            reading["score"] = roast.score_from_agtron(args.agtron)
            reading["agtron"] = args.agtron
            reading["bucket"] = roast.bucket_for(reading["score"])
            print(f"  Anchored to a printed Agtron {args.agtron:g} → score "
                  f"{reading['score']:.1f} ({reading['bucket']}).")
        reading["label"] = args.label or path.stem
        ref_id = roast.save_reference(data_dir, reading)
        print(f"  Saved as trusted reference '{ref_id}'.\n")
        return

    if args.untrusted:
        reading["label"] = args.label or path.stem
        uid = roast.save_untrusted(data_dir, reading)
        print(f"  Stored as an UNTRUSTED import '{uid}'. It will never be used for "
              "scoring — its lighting is unknown and its label is one roaster's "
              "opinion. Sanity check on ordering only.\n")
        return

    if not args.save:
        print("  Not saved. Re-run with --save to keep it.\n")
        return

    reading_id = roast.save_reading(data_dir, reading)
    print(f"  Saved reading '{reading_id}'.")

    # Both links are additive: one optional property on the coffee record, and
    # one added field on the shot through the existing annotate_shot path.
    if args.coffee:
        record = store_mod.load_by_shot_id(data_dir, args.coffee)
        if record is None:
            print(f"  (no saved coffee '{args.coffee}' — reading kept unlinked)")
        else:
            record["roastReadingId"] = reading_id
            store_mod.save_coffee(data_dir, record)
            print(f"  Linked to coffee '{record.get('id')}'.")
    if args.shot:
        updated = shots_mod.annotate_shot(data_dir, args.shot, roastReadingId=reading_id)
        print(f"  Linked to shot {args.shot}." if updated
              else f"  (no shot at {args.shot} — reading kept unlinked)")
    print()


# ── profiles (what's on the machine, and tidying duplicates) ──────────────────


def _families(host: str, data_dir: pathlib.Path) -> dict:
    """Machine profiles grouped by base name, newest version last."""
    fams: dict[str, list[dict]] = {}
    for p in machine.list_profiles(host, data_dir):
        base, version = machine.split_version(p["name"])
        fams.setdefault(base, []).append({**p, "version": version})
    for members in fams.values():
        members.sort(key=lambda m: (m["version"], m["id"]))
    return dict(sorted(fams.items()))


def cmd_profiles(args: argparse.Namespace) -> None:
    """List what's on the machine, grouped into families, and optionally tidy it.

    The machine holds a flat list of names and no history, so two profiles for
    the same bean are indistinguishable once you've forgotten which was which.
    This prints what separates them.
    """
    data_dir = pathlib.Path(args.data_dir)
    fams = _families(args.host, data_dir)
    if not fams:
        print(f"No profiles read from {args.host}. Is the machine on?")
        return

    dupes = {base: m for base, m in fams.items()
             if len({x["name"] for x in m}) < len(m)}

    if not args.dedupe:
        print()
        for base, members in fams.items():
            print(f"  {base}")
            previous = None
            for m in members:
                mark = " ← selected" if m["selected"] else ""
                body = machine.fetch_profile_body(args.host, m["id"])
                line = f"      id {m['id']:<3} {m['name']}{mark}"
                print(line)
                if previous is not None and body is not None and previous[1] is not None:
                    diff = machine.describe_diff(machine.diff_bodies(previous[1], body))
                    print(f"          vs {previous[0]}: {diff or 'no measurable difference'}")
                previous = (m["name"], body)
        print()
        if dupes:
            names = ", ".join(sorted({x["name"] for m in dupes.values() for x in m}))
            print(f"Duplicate names: {names}")
            print("Tidy them with:  recommend profiles --dedupe\n")
        return

    # ── dedupe ────────────────────────────────────────────────────────────────
    if not dupes:
        print("\nNothing to tidy — no two profiles share a name.\n")
        return

    plan: list[tuple[dict, dict]] = []   # (keep, drop)
    for members in dupes.values():
        by_name: dict[str, list[dict]] = {}
        for m in members:
            by_name.setdefault(m["name"], []).append(m)
        for name, same in by_name.items():
            if len(same) < 2:
                continue
            # Keep the one you're actually using; failing that, the newest. The
            # firmware won't delete a selected profile anyway, so this is both
            # the safe choice and the only workable one.
            keep = next((m for m in same if m["selected"]), max(same, key=lambda m: m["id"]))
            for m in same:
                if m["id"] != keep["id"]:
                    plan.append((keep, m))

    print()
    for keep, drop in plan:
        body_k = machine.fetch_profile_body(args.host, keep["id"])
        body_d = machine.fetch_profile_body(args.host, drop["id"])
        why = ""
        if body_k is not None and body_d is not None:
            why = machine.describe_diff(machine.diff_bodies(body_d, body_k)) or "identical"
        print(f"  '{drop['name']}': keep id {keep['id']}"
              + (" (selected)" if keep["selected"] else " (newest)")
              + f", delete id {drop['id']}")
        if why:
            print(f"      the one being kept differs by: {why}")
    print()

    if not args.apply:
        print(f"Dry run — nothing sent. Re-run with --apply to delete "
              f"{len(plan)} profile(s).\n")
        return

    for _keep, drop in plan:
        result = machine.delete_profile(args.host, drop["id"], confirm=True)
        print(f"  {result['message']}")
    print()


# ── calibrate (inspect and switch the learned coefficients) ───────────────────


def _calib_line(label: str, entry: dict) -> None:
    """One coefficient, its value, and why it is that value."""
    value, default = entry["value"], entry["default"]
    mark = "*" if entry["calibrated"] else " "
    shifted = f"{value:g}" + ("" if value == default else f"   (ships at {default:g})")
    print(f"  {mark} {label:<24} {shifted}")
    print(f"      {entry['shots']}/{entry['minimumShots']} shots · {entry['observed']}")
    if entry.get("limit"):
        print(f"      {entry['limit']}")


def cmd_calibrate(args: argparse.Namespace) -> None:
    """Show every calibrated coefficient with its evidence, or switch calibration off.

    Nothing here is fitted or remembered: the numbers are summary statistics over
    the shot log, recomputed on every call. `--reset` therefore cannot mean
    forgetting them — it means going back to the shipped values and staying
    there until `--enable`.
    """
    data_dir = pathlib.Path(args.data_dir)

    if args.reset:
        calibrate.set_enabled(data_dir, False)
        print("Calibration off. Every threshold is back to the value the tool ships with.")
        print("Turn it back on with:  recommend calibrate --enable")
        return
    if args.enable:
        calibrate.set_enabled(data_dir, True)
        print("Calibration on.\n")

    coeffs = calibrate.coefficients(data_dir, write=True)

    print()
    if not coeffs["enabled"]:
        print("Calibration is OFF — these are the shipped values.")
        print("Turn it on with:  recommend calibrate --enable\n")
    else:
        print(f"Calibrated from {coeffs['shotsConsidered']} usable shot(s). "
              "A * marks a value your own shots have moved.\n")

    print("Diagnosis thresholds")
    for key in ("FALLBACK_FAST_SECONDS", "FALLBACK_SLOW_SECONDS", "FLOW_FAST", "FLOW_UNDERSHOOT"):
        _calib_line(key, coeffs["diagnose"][key])

    print("\nRecommendation, per roast level")
    if not coeffs["roast"]:
        print("  (no rated shots filed against a coffee yet)")
    for level in sorted(coeffs["roast"]):
        print(f"  {level}")
        _calib_line("temperature offset °C", coeffs["roast"][level]["temperatureOffsetC"])
        _calib_line("ratio offset", coeffs["roast"][level]["ratioOffset"])

    g = coeffs["grinder"]
    print("\nYour grinder (reported only — this changes no advice)")
    if g["slopeGsPerStep"] is None:
        print(f"    {g['shots']}/{g['minimumShots']} shots · {g['observed']}")
    else:
        print(f"    {g['slopeGsPerStep']:+g} g/s per step · {g['observed']}")

    print(f"\nWritten to {calibrate._state_path(data_dir)} as an audit trail.")
    print("Every value is clamped near its shipped default; the engine's own "
          "88-96°C limit sits above all of it.\n")


# ── wsprobe (read-only websocket discovery) ───────────────────────────────────


def cmd_wsprobe(args: argparse.Namespace) -> None:
    """Dump what the machine pushes over its websocket. Listen-only.

    The protocol is protobuf over binary frames (see advisor.wsproto, decoded
    from the machine's own JS bundle), so this prints decoded fields rather than
    raw bytes. Re-run it after a firmware update: an action that starts arriving
    with no fields, or a field that stops appearing, shows up here first. This
    sends nothing after the handshake.
    """
    print(f"Listening to ws://{args.host}{machine.WS_PATH} for {args.seconds:g}s — "
          f"read-only, nothing is sent.")
    print("Pull a shot to see d_shot_snap; d_sensor_snap arrives continuously.\n")
    n, kinds, samples = 0, {}, {}
    try:
        for elapsed, opcode, payload in machine.ws_listen(args.host, args.seconds,
                                                          recv_timeout=1.0):
            n += 1
            if opcode == 0x2:
                try:
                    action, fields = wsproto.decode(payload)
                except ValueError as exc:
                    action, fields = f"<undecodable: {exc}>", {}
            else:
                action, fields = "<text frame>", {}
                try:
                    fields = json.loads(payload.decode("utf-8", "replace"))
                except ValueError:
                    fields = {"raw": payload[:200].decode("utf-8", "replace")}
            kinds[action] = kinds.get(action, 0) + 1
            if fields and action not in samples:
                samples[action] = fields
            if n <= args.show:
                print(f"[{elapsed:7.2f}s] {action}  {fields if fields else '(not decoded)'}"[:400])
            elif n == args.show + 1:
                print("... (further frames counted but not printed; --show to raise)")
    except RuntimeError as exc:
        print(f"\nWebsocket error: {exc}", file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        pass

    print(f"\n{n} frame(s) in {args.seconds:g}s"
          + (f"  ->  {n / args.seconds:.1f} Hz" if n else ""))
    for action, count in sorted(kinds.items(), key=lambda kv: -kv[1]):
        print(f"  {count:>5}  {action}")
    print()
    for action, fields in samples.items():
        print(f"  {action}: {fields}")
    if not n:
        print("  Nothing pushed at all — the machine is unreachable or the socket was\n"
              "  refused. It normally pushes d_sensor_snap continuously, shot or no shot.")


# ── entry point ───────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="recommend",
        description="Gaggiuino profile advisor — recommend and push espresso profiles.",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Show debug output")

    sub = parser.add_subparsers(dest="command", required=True)

    # sync subcommand
    p_sync = sub.add_parser("sync", help="Sync profile library from machine and GitHub")
    p_sync.add_argument("--host", default=None, help="Machine hostname or IP")
    p_sync.add_argument("--skip-stock", action="store_true", help="Skip pulling stock profiles from machine")
    p_sync.add_argument("--skip-community", action="store_true", help="Skip cloning community profiles")
    p_sync.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # ask subcommand
    p_ask = sub.add_parser("ask", help="Answer a few questions and get an instant recommendation")
    p_ask.add_argument("--host", default=None, help="Machine hostname or IP (for --apply)")
    p_ask.add_argument("--apply", action="store_true", help="Push the recommended profile to the machine")
    p_ask.add_argument("--temp", type=float, default=None, metavar="C",
                         help="Use this temperature instead of the recommended one (one-off)")
    p_ask.add_argument("--ratio", default=None, metavar="1:X",
                         help="Use this ratio instead of the recommended one (one-off)")
    p_ask.add_argument("--dose", type=float, default=None, metavar="G",
                         help="Use this dose instead of the default (one-off)")
    p_ask.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # serve subcommand
    p_serve = sub.add_parser("serve", help="Launch the local web UI in your browser")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind address (default localhost)")
    p_serve.add_argument("--port", type=int, default=8765, help="Port (default 8765)")
    p_serve.add_argument("--machine-host", default=None, help="Machine hostname or IP (for push and shot capture)")
    p_serve.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # capture subcommand — foreground shot watcher (debug / manual)
    p_capture = sub.add_parser("capture", help="Watch the machine and record shots (foreground)")
    p_capture.add_argument("--host", default=None, help="Machine hostname or IP")
    p_capture.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")
    p_capture.add_argument("--idle-timeout", type=float, default=None, metavar="S",
                           help="End a shot after this many seconds with no flow, once "
                                f"{capture_mod.ACTIVITY_ARM_G:g}g is in the cup "
                                f"(default {capture_mod.IDLE_TIMEOUT_S:g})")
    p_capture.add_argument("--max-shot", type=float, default=None, metavar="S",
                           help="Stuck-switch backstop: cap a shot at this many seconds "
                                f"(default {capture_mod.MAX_SHOT_S:g}). Raise it above 300 "
                                "if you brew the F3.0 filter profiles.")
    p_capture.add_argument("--activity-arm", type=float, default=None, metavar="G",
                           help="Grams in the cup before the idle timeout is trusted; below "
                                "it a pump-off bloom can't be mistaken for the end "
                                f"(default {capture_mod.ACTIVITY_ARM_G:g})")

    # shots subcommand — list recorded shots
    p_shots = sub.add_parser("shots", help="List recorded shots")
    p_shots.add_argument("--coffee", help="Filter to one coffee id")
    p_shots.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # import-shots subcommand — fill gaps from the machine's memory card
    p_imp = sub.add_parser("import-shots", help="Import shots from the machine's memory card")
    p_imp.add_argument("--host", default=None, help="Machine hostname or IP")
    p_imp.add_argument("--limit", type=int, default=50, help="How many of the newest shots to check")
    p_imp.add_argument("--apply", action="store_true", help="Save the new shots (default: only list them)")
    p_imp.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # photo subcommand — read a bag/screenshot into a recommendation
    p_photo = sub.add_parser("photo", help="Read a coffee bag/screenshot image and recommend")
    p_photo.add_argument("photo", help="Path to an image file (bag photo or screenshot)")
    p_photo.add_argument("--host", default=None, help="Machine hostname or IP (for --apply)")
    p_photo.add_argument("--apply", action="store_true", help="Push the recommended profile to the machine")
    p_photo.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # coffees subcommand — browse/delete the saved coffee library
    p_coffees = sub.add_parser("coffees", help="List or delete saved coffees in your library")
    p_coffees.add_argument("--delete", metavar="NAME_OR_ID", help="Delete a saved coffee by name or id")
    p_coffees.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # coffee subcommand
    p_coffee = sub.add_parser("coffee", help="Recommend a profile for a coffee JSON file")
    p_coffee.add_argument("coffee", help="Path to coffee JSON file")
    p_coffee.add_argument("--host", default=None, help="Machine hostname or IP (for --apply)")
    p_coffee.add_argument(
        "--apply",
        action="store_true",
        help="Push the recommended profile to the machine (requires confirmation)",
    )
    p_coffee.add_argument("--temp", type=float, default=None, metavar="C",
                         help="Use this temperature instead of the recommended one (one-off)")
    p_coffee.add_argument("--ratio", default=None, metavar="1:X",
                         help="Use this ratio instead of the recommended one (one-off)")
    p_coffee.add_argument("--dose", type=float, default=None, metavar="G",
                         help="Use this dose instead of the default (one-off)")
    p_coffee.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # probe subcommand
    p_probe = sub.add_parser("probe", help="Dump the machine's live API contract (read-only)")
    p_probe.add_argument("--host", default=None, help="Machine hostname or IP")
    p_probe.add_argument("--save", action="store_true", help="Remember this address for future runs")
    p_probe.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # power subcommand
    p_power = sub.add_parser("power", help="Switch the machine's mains power (smart plug)")
    p_power.add_argument("action", nargs="?", default="status",
                         choices=["status", "on", "off", "setup", "identify", "discover"],
                         help="status (default), on, off, setup, identify, discover")
    p_power.add_argument("--seconds", type=float, default=12.0,
                         help="How long to listen during discover (default 12)")
    p_power.add_argument("--devices", help="Path to tinytuya's devices.json (for setup)")
    p_power.add_argument("--host", default=None, help="Machine hostname or IP (for identify)")
    p_power.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # diagnose subcommand
    p_diag = sub.add_parser("diagnose", help="Diagnose a captured shot into the next change")
    p_diag.add_argument("--coffee", help="Coffee id (default: across all shots)")
    p_diag.add_argument("--shot", help="Shot timestamp (default: the latest)")
    p_diag.add_argument("--rate", type=int, choices=[1, 2, 3, 4, 5], help="Rate the shot 1-5")
    p_diag.add_argument("--notes", help="Tasting notes, e.g. \"sour and thin\"")
    p_diag.add_argument("--grind", help="Grinder setting used for this shot")
    p_diag.add_argument("--yield", dest="yield_grams", type=float, metavar="G",
                        help="What the cup actually weighed, in grams. This machine's "
                             "telemetry reports no shot weight, so without it the "
                             "diagnosis has no yield to work from.")
    p_diag.add_argument("--profile", help="The profile this shot really ran on, if it "
                                          "wasn't the one recorded")
    p_diag.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # prefs subcommand
    p_prefs = sub.add_parser("prefs",
                             help="Standing offsets applied to every recommendation")
    p_prefs.add_argument("--temp-offset", type=float, default=None, metavar="C",
                         help=f"Shift every recommended temperature, e.g. -1")
    p_prefs.add_argument("--ratio-offset", type=float, default=None, metavar="R",
                         help="Shift every recommended ratio, e.g. 0.25 for a wider shot")
    p_prefs.add_argument("--off", action="store_true", help="Stop applying them")
    p_prefs.add_argument("--on", action="store_true", help="Apply them again")
    p_prefs.add_argument("--reset", action="store_true", help="Back to no offsets at all")
    p_prefs.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # roast subcommand
    p_roast = sub.add_parser("roast",
                             help="Measure roast level from a photo (needs a reference "
                                  "card in frame — see docs/capture-protocol.md)")
    p_roast.add_argument("image", nargs="?", help="Photo of levelled grounds with the card in shot")
    p_roast.add_argument("--type", default="grounds", choices=["grounds", "beans"],
                         help="What was photographed. Grounds are the supported path: "
                              "beans give specular highlights, inter-bean shadows and "
                              "random orientation. Never compared across types.")
    p_roast.add_argument("--card-lstar", type=float, default=96.0, metavar="L",
                         help="Lightness of your reference card (default 96, a white "
                              "balance card; an 18%% grey card is about 50)")
    p_roast.add_argument("--save", action="store_true", help="Keep this reading")
    p_roast.add_argument("--coffee", help="Link the reading to a saved coffee id")
    p_roast.add_argument("--shot", help="Link the reading to a shot timestamp")
    p_roast.add_argument("--reference", action="store_true",
                         help="Store as a trusted reference sample, captured to the protocol")
    p_roast.add_argument("--agtron", type=float, default=None, metavar="N",
                         help="With --reference: the printed Agtron number of this patch, "
                              "anchoring the scale to a published one")
    p_roast.add_argument("--untrusted", action="store_true",
                         help="Store a labelled web image. Never used for scoring.")
    p_roast.add_argument("--label", help="Name for a reference or untrusted sample")
    p_roast.add_argument("--list", action="store_true", help="List references and readings")
    p_roast.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # profiles subcommand
    p_prof = sub.add_parser("profiles",
                            help="List the profiles on the machine, grouped by bean, "
                                 "with what separates each version")
    p_prof.add_argument("--host", default=None, help="Machine hostname or IP")
    p_prof.add_argument("--dedupe", action="store_true",
                        help="Find profiles sharing a name and show which copy would go")
    p_prof.add_argument("--apply", action="store_true",
                        help="With --dedupe, actually delete them (keeps the selected copy)")
    p_prof.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # calibrate subcommand
    p_cal = sub.add_parser("calibrate",
                           help="Show the coefficients your own shots have moved, or reset them")
    p_cal.add_argument("--show", action="store_true",
                       help="Print every coefficient with its evidence (the default)")
    p_cal.add_argument("--reset", action="store_true",
                       help="Go back to the shipped values and stay there")
    p_cal.add_argument("--enable", action="store_true", help="Turn calibration back on")
    p_cal.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    # wsprobe subcommand
    p_ws = sub.add_parser("wsprobe", help="Dump the machine's websocket feed (read-only)")
    p_ws.add_argument("--host", default=None, help="Machine hostname or IP")
    p_ws.add_argument("--seconds", type=float, default=60.0, help="How long to listen")
    p_ws.add_argument("--show", type=int, default=20, help="How many frames to print in full")
    p_ws.add_argument("--data-dir", default=str(_DEFAULT_DATA_DIR), help="Path to data/ directory")

    args = parser.parse_args()
    _setup_logging(args.verbose)
    _resolve_machine_host(args)

    if args.command == "sync":
        cmd_sync(args)
    elif args.command == "ask":
        cmd_ask(args)
    elif args.command == "serve":
        cmd_serve(args)
    elif args.command == "coffees":
        cmd_coffees(args)
    elif args.command == "capture":
        cmd_capture(args)
    elif args.command == "shots":
        cmd_shots(args)
    elif args.command == "import-shots":
        cmd_import_shots(args)
    elif args.command == "photo":
        cmd_photo(args)
    elif args.command == "probe":
        cmd_probe(args)
    elif args.command == "power":
        cmd_power(args)
    elif args.command == "diagnose":
        cmd_diagnose(args)
    elif args.command == "prefs":
        cmd_prefs(args)
    elif args.command == "roast":
        cmd_roast(args)
    elif args.command == "profiles":
        cmd_profiles(args)
    elif args.command == "calibrate":
        cmd_calibrate(args)
    elif args.command == "wsprobe":
        cmd_wsprobe(args)
    elif args.command == "coffee":
        cmd_coffee(args)

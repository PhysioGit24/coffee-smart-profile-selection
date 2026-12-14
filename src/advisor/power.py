"""Mains power control for the machine, via a Tuya/SmartLife smart plug.

Scope, deliberately narrow: this switches the **wall socket the machine is
plugged into**. It does not touch temperature setpoints, PID, or any machine
setting — that exclusion in CLAUDE.md stands. The Gaggiuino's own firmware is
still the only thing controlling the boiler once power is applied.

Because it energises a mains boiler, the one safeguard that matters is here
rather than in the UI: `PowerGuard` cuts power after a period with no deliberate
activity. The phone app has no such thing and will leave a machine hot all day.

The plugs speak Tuya protocol 3.4, which needs a per-device *local key* obtained
once from a Tuya IoT Platform account linked to the SmartLife login (see
`recommend power setup`). That key is a credential: it lives in
`data/state/power.json`, which is gitignored, and is never logged, printed, or
returned over the API.

`tinytuya` is an optional extra (`pip install -e ".[power]"`) and is imported
lazily, so nothing here is required for the rest of the tool to work.
"""

import json
import logging
import pathlib
import threading
import time
from typing import Any

from advisor import jsonfile

log = logging.getLogger(__name__)

# Cut power after this long with no deliberate activity. The UI polls
# /api/machine every 2s; that polling must never count as activity or the
# timeout would never fire — see PowerGuard.touch().
IDLE_TIMEOUT_SECONDS = 45 * 60
_CHECK_INTERVAL = 30.0

_CONFIG_NAME = "power.json"
# Keys that must never leave this module.
_SECRET_KEYS = ("localKey", "local_key")


class PlugUnavailable(RuntimeError):
    """The plug could not be reached or tinytuya isn't installed."""


# ── configuration ───────────────────────────────────────────────────────────────


def config_path(data_dir: pathlib.Path) -> pathlib.Path:
    return data_dir / "state" / _CONFIG_NAME


def load_config(data_dir: pathlib.Path) -> dict[str, Any] | None:
    path = config_path(data_dir)
    if not path.exists():
        return None
    try:
        cfg = json.loads(path.read_text())
    except Exception:
        return None
    return cfg if cfg.get("deviceId") and cfg.get("localKey") else None


def save_config(data_dir: pathlib.Path, cfg: dict[str, Any]) -> pathlib.Path:
    path = config_path(data_dir)
    jsonfile.write(path, cfg)
    # The file holds a device credential; keep it owner-only.
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path


def redact(cfg: dict[str, Any]) -> dict[str, Any]:
    """A copy safe to log or send to a browser."""
    return {k: v for k, v in cfg.items() if k not in _SECRET_KEYS}


# ── the plug ────────────────────────────────────────────────────────────────────


class SmartPlug:
    """Minimal on/off control of one Tuya outlet over the LAN."""

    def __init__(self, device_id: str, ip: str, local_key: str, version: float = 3.4,
                 name: str = "", switch_dp: str = "1") -> None:
        self.device_id = device_id
        self.ip = ip
        self._local_key = local_key
        self.version = version
        self.name = name or "machine plug"
        self.switch_dp = switch_dp
        self._dev = None
        self._lock = threading.Lock()

    def _device(self):
        """Build the tinytuya device on first use, so the import stays optional."""
        if self._dev is None:
            try:
                import tinytuya
            except ImportError as exc:  # pragma: no cover - depends on install
                raise PlugUnavailable(
                    "tinytuya is not installed — run: pip install -e \".[power]\""
                ) from exc
            dev = tinytuya.OutletDevice(self.device_id, self.ip, self._local_key)
            dev.set_version(float(self.version))
            dev.set_socketTimeout(5)
            self._dev = dev
        return self._dev

    def _status(self) -> dict[str, Any]:
        with self._lock:
            data = self._device().status()
        if not isinstance(data, dict) or "Error" in data or "dps" not in data:
            raise PlugUnavailable(str((data or {}).get("Error", "no response from plug")))
        return data

    def is_on(self) -> bool:
        dps = self._status().get("dps", {})
        # Some replies carry only the power meter. That isn't "off": reading it so
        # would make the next reply look like a switch-on and restart the timer.
        state = dps.get(self.switch_dp, dps.get("1"))
        if state is None:
            raise PlugUnavailable("the plug answered without its on/off state")
        return bool(state)

    def set(self, on: bool) -> bool:
        """Switch the plug and return the state it reports afterwards."""
        with self._lock:
            dev = self._device()
            result = dev.set_status(bool(on), self.switch_dp)
        if isinstance(result, dict) and "Error" in result:
            raise PlugUnavailable(str(result["Error"]))
        return bool(on)

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> "SmartPlug":
        return cls(
            device_id=cfg["deviceId"],
            ip=cfg.get("ip", ""),
            local_key=cfg["localKey"],
            version=float(cfg.get("version", 3.4)),
            name=cfg.get("name", ""),
            switch_dp=str(cfg.get("switchDp", "1")),
        )


# ── the idle guard ──────────────────────────────────────────────────────────────


class PowerGuard:
    """Owns the plug and cuts power after `idle_timeout` with no real activity.

    Deliberate actions call `touch()`. The browser's 2-second status poll
    deliberately does **not** — if it did, an open tab would hold a mains boiler
    on indefinitely, which is precisely the failure this is here to prevent.
    """

    def __init__(self, plug: SmartPlug | None, idle_timeout: float = IDLE_TIMEOUT_SECONDS,
                 check_interval: float = _CHECK_INTERVAL) -> None:
        self.plug = plug
        self.idle_timeout = idle_timeout
        self.check_interval = check_interval
        self._lock = threading.Lock()
        self._last_activity = time.monotonic()
        self._on: bool | None = None
        self._reachable = plug is not None
        self._last_error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self.plug is None:
            return
        self._thread = threading.Thread(target=self._run, name="power-guard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        # Deliberately does NOT switch the plug off: a service restart after a
        # code change must not kill a live brewing session.
        self._stop.set()

    # -- actions -----------------------------------------------------------
    def touch(self) -> None:
        """Record deliberate activity, deferring the auto-off."""
        with self._lock:
            self._last_activity = time.monotonic()

    def set(self, on: bool) -> bool:
        if self.plug is None:
            raise PlugUnavailable("No smart plug configured — run `recommend power setup`.")
        state = self.plug.set(on)
        with self._lock:
            self._on = state
            self._reachable = True
            self._last_error = None
            self._last_activity = time.monotonic()
        log.info("Machine power %s (%s)", "ON" if state else "OFF", self.plug.name)
        return state

    def refresh(self) -> bool | None:
        """Poll the plug's current state. Returns None when unknown."""
        if self.plug is None:
            return None
        try:
            state = self.plug.is_on()
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            with self._lock:
                self._reachable = False
                if reason != self._last_error:
                    log.warning("Can't reach the smart plug at %s — %s", self.plug.ip, reason)
                self._last_error = reason
            return None
        with self._lock:
            if state and not self._on:
                # Already on at startup, or switched on from the phone app or at
                # the wall. Either way somebody just wanted it on.
                self._last_activity = time.monotonic()
                log.info("Machine is powered on; starting the idle timer.")
            self._on = state
            self._reachable = True
            self._last_error = None
        return state

    # -- reporting ---------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """UI-facing state. Never includes the local key."""
        with self._lock:
            on, reachable, last_error = self._on, self._reachable, self._last_error
            idle_for = time.monotonic() - self._last_activity
        return {
            "configured": self.plug is not None,
            "name": self.plug.name if self.plug else None,
            "on": on,
            "reachable": reachable,
            "lastError": last_error,
            "idleSeconds": round(idle_for) if on else None,
            "idleOffInSeconds": max(0, round(self.idle_timeout - idle_for)) if on else None,
            "idleTimeoutSeconds": self.idle_timeout,
        }

    # -- loop --------------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:  # never let the guard thread die
                log.exception("power guard tick failed")
            self._stop.wait(self.check_interval)

    def _tick(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        state = self.refresh()
        if not state:
            return
        with self._lock:
            idle_for = now - self._last_activity
        if idle_for >= self.idle_timeout:
            log.warning(
                "No activity for %.0f min — switching the machine off.", idle_for / 60,
            )
            try:
                self.plug.set(False)  # type: ignore[union-attr]
                # Ask, don't assume: believing a switch-off that didn't happen
                # would make the next check look like somebody switching it on,
                # and leave a boiler hot for another full timeout.
                self.refresh()
            except Exception as exc:
                log.error("Auto-off failed: %s", exc)


# ── discovery ───────────────────────────────────────────────────────────────────
#
# Tuya devices broadcast themselves on the LAN every few seconds. This answers
# "is my plug actually Tuya?" with no cloud account and no local key — useful
# because plenty of cheap own-brand plugs are white-labelled Tuya hardware, and
# the box never says so. SmartLife is Tuya's own app, which is the giveaway.

_TUYA_PREFIX = b"\x00\x00\x55\xaa"
_TUYA_UDP_PORTS = (6666, 6667)
# The key Tuya uses for the broadcast payload; public and identical on every
# device, so decrypting a discovery packet reveals nothing secret.
_UDP_KEY_SEED = b"yGAdlopoPVldABfn"


def _aes_ecb_decrypt(key: bytes, payload: bytes) -> bytes | None:
    """AES-ECB via whichever backend is installed.

    tinytuya pulls in one of these but not a predictable one, so try each rather
    than hard-depending on a package the user may not have.
    """
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        return dec.update(payload) + dec.finalize()
    except ImportError:
        pass
    try:
        from Crypto.Cipher import AES  # pycryptodome

        return AES.new(key, AES.MODE_ECB).decrypt(payload)
    except ImportError:
        return None


def _decrypt_discovery(payload: bytes) -> dict[str, Any] | None:
    """Decode a broadcast payload, if a crypto backend is available."""
    import hashlib

    try:
        out = _aes_ecb_decrypt(hashlib.md5(_UDP_KEY_SEED).digest(), payload)
        if out is None:
            return None
        if out and out[-1] <= 16:
            out = out[: -out[-1]]
        return json.loads(out.decode("utf-8", "replace"))
    except Exception:
        return None


def discover(seconds: float = 12.0) -> list[dict[str, Any]]:
    """Listen for Tuya devices announcing themselves. Passive; sends nothing.

    Returns one entry per device: always `ip`, plus `deviceId`/`version` when a
    crypto backend is installed to decode the payload.
    """
    import select
    import socket

    socks = []
    for port in _TUYA_UDP_PORTS:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", port))
            s.setblocking(False)
            socks.append(s)
        except OSError as exc:
            log.debug("Can't listen on UDP %s: %s", port, exc)
    if not socks:
        return []

    found: dict[str, dict[str, Any]] = {}
    deadline = time.monotonic() + seconds
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select(socks, [], [], min(1.0, max(0.0, deadline - time.monotonic())))
            for s in ready:
                try:
                    data, addr = s.recvfrom(4096)
                except OSError:
                    continue
                if not data.startswith(_TUYA_PREFIX):
                    continue  # not Tuya framing
                entry = found.setdefault(addr[0], {"ip": addr[0]})
                if "deviceId" not in entry:
                    js = _decrypt_discovery(data[20:-8]) or {}
                    if js.get("gwId"):
                        entry["deviceId"] = js["gwId"]
                        entry["version"] = js.get("version")
                        entry["productKey"] = js.get("productKey")
    finally:
        for s in socks:
            s.close()
    return sorted(found.values(), key=lambda d: d["ip"])


def build_guard(data_dir: pathlib.Path, idle_timeout: float = IDLE_TIMEOUT_SECONDS) -> PowerGuard:
    """A guard from saved config, or an inert one when no plug is set up."""
    cfg = load_config(data_dir)
    if not cfg:
        return PowerGuard(None, idle_timeout=idle_timeout)
    return PowerGuard(SmartPlug.from_config(cfg), idle_timeout=idle_timeout)

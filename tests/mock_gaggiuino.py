"""A mock Gaggiuino machine — implements the REST endpoints this tool talks to,
so the push and shot-capture mechanisms can be exercised end-to-end with no real
machine (and no mains-voltage risk).

Run standalone:
    python tests/mock_gaggiuino.py --port 9876
then point the tool at it, e.g.:
    .venv/bin/recommend serve --machine-host 127.0.0.1:9876
    .venv/bin/recommend capture --host 127.0.0.1:9876

Or embed in a test with start_in_thread(). Extra `/_sim/*` endpoints drive a
simulated brew and expose state for assertions.
"""

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Status frames in the shape firmware 15a737d actually serves: a single-element
# LIST of STRING values, with brewSwitchState/steamSwitchState and NO flow field.
# The mock used to serve a dict of floats with a "pumpFlow" key and a
# "brewActive" flag — none of which the firmware sends — so the capture tests
# passed against a payload that could never occur and hid the real bug.


def _frame(pressure, temperature, weight, brewing=False, steaming=False):
    """One status frame, string-valued like the firmware's."""
    return {
        "upTime": "120",
        "profileId": "1",
        "profileName": "Blooming espresso",
        "targetTemperature": "93.000000",
        "temperature": f"{temperature:.6f}",
        "pressure": f"{pressure:.6f}",
        "waterLevel": "100",
        "weight": f"{weight:.6f}",
        "brewSwitchState": brewing,
        "steamSwitchState": steaming,
    }


_IDLE = _frame(0.1, 93.0, 0.0)

# A scripted brew: rising pressure with accumulating weight, then back to idle.
# Weight climbs a few grams a frame, as a scale sees it: a bigger step is a cup
# being moved, and the app ignores those.
_BREW = [
    _frame(p, 93.0, float(g), brewing=True)
    for g, p in zip(range(0, 55, 3), [2.0, 6.0] + [9.0] * 13 + [8.5, 8.0, 7.0, 6.0])
]

# Steaming looks like a brew by pressure alone; it must never be recorded.
_STEAM = [_frame(3.2, 140.0, 0.0, steaming=True) for _ in range(6)]

# The brew switch is a toggle on real hardware, so it can stay on indefinitely
# after the shot is over. Reproduces the 2026-09-05 wedge: pressure pinned above
# the safe ceiling, weight never moving, brew flag never clearing.
_STUCK = [_frame(13.0, 93.0, 0.0, brewing=True) for _ in range(400)]

# A shot that finishes normally but with the switch left on: weight climbs, then
# plateaus while brewSwitchState stays true.
_PLATEAU = (
    [_frame(min(2.0 + i, 9.0), 93.0, i * 3.0, brewing=True) for i in range(12)]
    + [_frame(6.0, 93.0, 36.0, brewing=True) for _ in range(400)]
)


class MockState:
    def __init__(self):
        self.lock = threading.Lock()
        self.next_id = 1
        self.profiles = []           # full stored bodies, each with an "id"
        self.selected_id = None
        self.script = [dict(_IDLE)]  # status frames served by /api/system/status
        self.script_i = 0
        self.card = {}               # shot id -> the /api/shots/<id> answer
        # seed a couple of on-machine profiles
        self.add_profile({"name": "Blooming espresso", "waterTemperature": 93})
        self.add_profile({"name": "IUIUIU Classic", "waterTemperature": 92})

    def add_profile(self, body):
        p = dict(body)
        p["id"] = self.next_id
        self.next_id += 1
        self.profiles.append(p)
        return p

    def next_status(self):
        frame = self.script[min(self.script_i, len(self.script) - 1)]
        self.script_i += 1
        return frame

    def arm_brew(self):
        self.script = [dict(_IDLE)] + [dict(f) for f in _BREW] + [dict(_IDLE) for _ in range(6)]
        self.script_i = 0

    def arm_steam(self):
        self.script = [dict(_IDLE)] + [dict(f) for f in _STEAM] + [dict(_IDLE) for _ in range(6)]
        self.script_i = 0

    def arm_stuck(self):
        """Brew flag never clears — the last frame repeats forever."""
        self.script = [dict(_IDLE)] + [dict(f) for f in _STUCK]
        self.script_i = 0

    def arm_plateau(self):
        """Weight rises, then goes flat with the switch still on."""
        self.script = [dict(_IDLE)] + [dict(f) for f in _PLATEAU]
        self.script_i = 0


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass  # quiet

    @property
    def st(self) -> MockState:
        return self.server.state  # type: ignore[attr-defined]

    def _json(self, obj, status=200):
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

    def do_GET(self):
        with self.st.lock:
            if self.path == "/api/health":
                self._json({"status": "ok"})
            elif self.path == "/api/system/status":
                self._json([self.st.next_status()])  # firmware wraps it in a list
            elif self.path == "/api/profiles/all":
                # The firmware sends `selected` as the string "true"/"false", not
                # a bool. list_profiles parses it that way; the mock has to send
                # it that way or the parsing is never exercised.
                self._json([{"id": p["id"], "name": p["name"],
                             "selected": "true" if p["id"] == self.st.selected_id else "false"}
                            for p in self.st.profiles])
            elif self.path.startswith("/api/profile/"):
                pid = int(self.path.rsplit("/", 1)[-1])
                p = next((x for x in self.st.profiles if x["id"] == pid), None)
                self._json(p or {}, status=200 if p else 404)
            elif self.path == "/api/shots/latest":
                self._json([{"lastShotId": max(self.st.card, default=0)}])
            elif self.path.startswith("/api/shots/"):
                shot = self.st.card.get(int(self.path.rsplit("/", 1)[-1]))
                self._json(shot or {"error": "not found"}, status=200 if shot else 404)
            elif self.path == "/_sim/state":
                self._json({"selected_id": self.st.selected_id,
                            "profiles": [{"id": p["id"], "name": p["name"]} for p in self.st.profiles]})
            else:
                self._json({"error": "not found"}, status=404)

    def do_POST(self):
        with self.st.lock:
            if self.path == "/api/profile":
                p = self.st.add_profile(self._body())
                self._json({"id": p["id"], "name": p["name"]})
            elif self.path.startswith("/api/profile-select/"):
                pid = int(self.path.rsplit("/", 1)[-1])
                self.st.selected_id = pid
                self._json({"status": "selected", "id": pid})
            elif self.path == "/_sim/brew":
                self.st.arm_brew()
                self._json({"armed": True})
            elif self.path == "/_sim/steam":
                self.st.arm_steam()
                self._json({"armed": True})
            elif self.path == "/_sim/stuck":
                self.st.arm_stuck()
                self._json({"armed": True})
            elif self.path == "/_sim/plateau":
                self.st.arm_plateau()
                self._json({"armed": True})
            else:
                self._json({"error": "not found"}, status=404)

    def do_DELETE(self):
        with self.st.lock:
            if self.path.startswith("/api/profile-select/"):
                pid = int(self.path.rsplit("/", 1)[-1])
                # The real firmware will not delete the profile that is currently
                # selected. The mock used to allow it, so replace-on-push passed
                # every test here and silently failed on the machine — leaving two
                # profiles called "yirgecshef · Olle" differing only in temperature.
                # Modelling the refusal is what makes that class of bug testable.
                if self.st.selected_id == pid:
                    self._json({"error": "cannot delete the selected profile"}, status=409)
                    return
                before = len(self.st.profiles)
                self.st.profiles = [p for p in self.st.profiles if p["id"] != pid]
                if len(self.st.profiles) == before:
                    self._json({"error": "no such profile"}, status=404)
                    return
                self._json({"deleted": pid})
            else:
                self._json({"error": "not found"}, status=404)


def start_in_thread(port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    """Start the mock on a background thread. Returns (server, host) where host is
    '127.0.0.1:<port>' suitable for the tool's --host / --machine-host."""
    httpd = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    httpd.state = MockState()  # type: ignore[attr-defined]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"127.0.0.1:{httpd.server_address[1]}"


def main():
    ap = argparse.ArgumentParser(description="Mock Gaggiuino machine")
    ap.add_argument("--port", type=int, default=9876)
    args = ap.parse_args()
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), _Handler)
    httpd.state = MockState()  # type: ignore[attr-defined]
    print(f"Mock Gaggiuino on http://127.0.0.1:{args.port}  (point the tool at 127.0.0.1:{args.port})")
    print("POST /_sim/brew to simulate a shot; GET /_sim/state to inspect. Ctrl-C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

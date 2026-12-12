"""The machine's /ws protocol: protobuf over binary websocket frames.

Decoded from the machine's own web bundle (`/assets/index-*.js`) on 2026-09-06,
because the ESP32 firmware source is not public. This is why an earlier probe saw
"nothing": the listener only yielded *text* frames, and every frame here is
binary.

Each frame is a WebSocketMessageDto:

    message WebSocketMessageDto { string action = 1; bytes data = 2; }

`action` names what `data` holds. Two of them carry what this tool is missing —
weight and flow, neither of which exists on `GET /api/system/status`:

    d_sensor_snap -> SensorStateSnapshotDto   (pushed continuously)
        1  brewActive        bool
        2  steamActive       bool
        4  temperature       float
        5  waterTemperature  float
        6  pressure          float
        7  pumpFlow          float
        8  weightFlow        float
        9  weight            float
        10 waterLevel        uint32
        12 brewSwitchActive  bool

    d_shot_snap -> ShotSnapshotDto            (pushed during a shot)
        every field a uint32, scaled on arrival — x100 for timeInShot (it is
        milliseconds), x0.1 for everything else:
        1 timeInShot  2 pressure  3 pumpFlow  4 weightFlow  5 temperature
        6 shotWeight  7 waterPumped  8 targetTemperature  9 targetPumpFlow
        10 targetPressure  11 phaseIndex

Only these two are decoded; every other action is reported by name and ignored.
Reading is all this does — nothing here can construct a frame to send.

Hand-rolled rather than pulling in protobuf: it is a hundred lines of varint, the
project's convention is stdlib-first, and a wire-format surprise should surface
as a skipped field rather than an import error at 6am.
"""

import struct
from typing import Any

SENSOR_SNAPSHOT = "d_sensor_snap"
SHOT_SNAPSHOT = "d_shot_snap"

# field number -> name, for the two messages worth decoding
_SENSOR_FIELDS = {
    1: "brewActive", 2: "steamActive", 3: "hotWaterSwitchState",
    4: "temperature", 5: "waterTemperature", 6: "pressure",
    7: "pumpFlow", 8: "weightFlow", 9: "weight", 10: "waterLevel",
    12: "brewSwitchActive",
}
_SENSOR_BOOLS = {"brewActive", "steamActive", "hotWaterSwitchState", "brewSwitchActive"}

_SHOT_FIELDS = {
    1: "timeInShot", 2: "pressure", 3: "pumpFlow", 4: "weightFlow",
    5: "temperature", 6: "shotWeight", 7: "waterPumped",
    8: "targetTemperature", 9: "targetPumpFlow", 10: "targetPressure",
    11: "phaseIndex",
}
# The firmware sends tenths as integers; the web UI multiplies on arrival.
_SHOT_SCALE = 0.1
_SHOT_TIME_SCALE = 100.0    # -> milliseconds
_SHOT_UNSCALED = {"phaseIndex"}


class ProtoError(ValueError):
    """A frame that isn't valid protobuf, or ran off the end of the buffer."""


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if i >= len(buf):
            raise ProtoError("truncated varint")
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, i
        shift += 7
        if shift > 63:
            raise ProtoError("varint too long")


def read_fields(buf: bytes) -> dict[int, Any]:
    """Parse one protobuf message into {field_number: value}.

    Values come back as int (varint), float (fixed32/64), or bytes
    (length-delimited) — the caller knows the schema and interprets them. Later
    occurrences of a repeated field win, which is what proto3 scalars do anyway.
    """
    out: dict[int, Any] = {}
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 0x07
        if wire == 0:
            out[field], i = _varint(buf, i)
        elif wire == 1:
            if i + 8 > len(buf):
                raise ProtoError("truncated fixed64")
            out[field] = struct.unpack_from("<d", buf, i)[0]
            i += 8
        elif wire == 2:
            length, i = _varint(buf, i)
            if i + length > len(buf):
                raise ProtoError("truncated length-delimited field")
            out[field] = buf[i:i + length]
            i += length
        elif wire == 5:
            if i + 4 > len(buf):
                raise ProtoError("truncated fixed32")
            out[field] = struct.unpack_from("<f", buf, i)[0]
            i += 4
        else:
            raise ProtoError(f"unsupported wire type {wire}")
    return out


def decode_envelope(payload: bytes) -> tuple[str, bytes]:
    """(action, data) from a WebSocketMessageDto frame."""
    fields = read_fields(payload)
    action = fields.get(1, b"")
    if isinstance(action, bytes):
        action = action.decode("utf-8", "replace")
    else:
        action = str(action)
    data = fields.get(2, b"")
    return action, data if isinstance(data, bytes) else b""


def _named(raw: dict[int, Any], names: dict[int, str]) -> dict[str, Any]:
    return {names[num]: value for num, value in raw.items() if num in names}


def decode_sensor_snapshot(data: bytes) -> dict[str, Any]:
    out = _named(read_fields(data), _SENSOR_FIELDS)
    for key in _SENSOR_BOOLS & out.keys():
        out[key] = bool(out[key])
    return {k: v for k, v in out.items() if isinstance(v, (int, float, bool))}


def decode_shot_snapshot(data: bytes) -> dict[str, Any]:
    out = {}
    for name, value in _named(read_fields(data), _SHOT_FIELDS).items():
        if not isinstance(value, (int, float)):
            continue
        if name in _SHOT_UNSCALED:
            out[name] = value
        elif name == "timeInShot":
            out[name] = value * _SHOT_TIME_SCALE
        else:
            out[name] = round(value * _SHOT_SCALE, 3)
    return out


def decode(payload: bytes) -> tuple[str, dict[str, Any]]:
    """One binary frame -> (action, decoded fields).

    Fields are {} for an action this doesn't decode — the action name is still
    returned, so an unhandled message type shows up by name in the log rather
    than as silence.
    """
    action, data = decode_envelope(payload)
    if action == SENSOR_SNAPSHOT:
        return action, decode_sensor_snapshot(data)
    if action == SHOT_SNAPSHOT:
        return action, decode_shot_snapshot(data)
    return action, {}

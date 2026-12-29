"""Setting the scale's clock: hello, then MIoT action 13.1, as the Xiaomi app does after connecting.

The scale loses its clock when the batteries are changed. It then stops broadcasting weigh-ins and
gives the ones it stores a wrong time. The clock can only be set together with a user profile.

Message layout from https://gist.github.com/jaydeethree/5a379b912b8a0d530e7577c53eade7b7 (firmware
2.1.1_0057) and https://github.com/faraga1/xiaomi-scale-s200-ble (the same exchange on the S200).
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass

from .miot import OP_ACTION, TYPE_STRING, TYPE_UINT8, TYPE_UINT32

SIID_SYNC = 13
AIID_SYNC = 1
OP_HELLO = 0xF0
TYPE_BOOL = 0x0
TYPE_UINT16 = 0x3

MAX_MESSAGE = 0xFF  # longer messages are untested
DEFAULT_ACCOUNT_ID = "1234567890"  # any non-zero number is accepted


@dataclass(frozen=True)
class ClockProfile:
    """The user profile that has to go along with the time."""

    uid: int  # profile slot on the scale
    male: bool
    age: int
    height_cm: int
    weight_kg: float  # the scale recognises people by this


def build_hello(tid: int) -> bytes:
    return struct.pack("<HHB", 0x2 << 12 | 5, tid, OP_HELLO)


def _param(piid: int, type_: int, raw: bytes) -> bytes:
    return struct.pack("<HH", piid, type_ << 12 | len(raw)) + raw


def build_sync(tid: int, timestamp: int, profile: ClockProfile, account_id: str | None = None) -> bytes:
    """Build the action that sets the clock (UTC Unix time) and the user profile."""
    user = {
        "uid": profile.uid, "ut": 1, "age": profile.age, "sex": int(profile.male), "hi": profile.height_cm,
        "wt": round(profile.weight_kg * 10), "time": 0,
    }
    data = {
        "mid": account_id or DEFAULT_ACCOUNT_ID, "uid": profile.uid, "uc": 1, "ow": 1, "hash": "0" * 32, "ud": [user],
    }
    params = [
        _param(1, TYPE_UINT16, struct.pack("<H", 0xA7)),  # meaning unknown, as sent by the app
        _param(2, TYPE_UINT8, b"\x01"),
        _param(4, TYPE_UINT32, struct.pack("<I", timestamp)),
        _param(3, TYPE_BOOL, b"\x00"),
        _param(5, TYPE_STRING, json.dumps(data, separators=(",", ":")).encode()),
    ]
    # The action number is one byte here. miot.build_action writes two, which only works for an
    # action without required parameters: the scale reads the second byte as "0 parameters".
    body = bytes([OP_ACTION, SIID_SYNC, AIID_SYNC, len(params)]) + b"".join(params)
    total = 4 + len(body)
    if total > MAX_MESSAGE:
        raise ValueError(f"clock message too long: {total} bytes")
    return struct.pack("<HH", 0x2 << 12 | total, tid) + body

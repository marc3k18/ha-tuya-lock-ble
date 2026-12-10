"""Data points of Tuya Bluetooth door locks (category ``ms``).

Remote unlock uses a one time code:

1. ``remote_no_pd_setkey`` (DP 60) stores an 8 digit code on the lock for one use, valid for
   a few minutes: ``valid (1) | member (2) | start (4) | end (4) | uses (2) | code (8)``.
   ``valid`` must be 1: with 0 the lock stores the code but answers "password error" to DP 61.
2. ``remote_no_dp_key`` (DP 61) then asks to unlock with that code:
   ``action (1) | member (2) | code (8) | source (2)``.
   The lock answers on DP 61 with ``status (1) | member (2)``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import secrets
import struct
import time

from .protocol import DataPoint, DpType

DP_BATTERY = 8
DP_UNLOCK_FINGERPRINT = 12
DP_UNLOCK_PASSWORD = 13
DP_UNLOCK_DYNAMIC = 14
DP_UNLOCK_CARD = 15
DP_UNLOCK_BLE = 19
DP_ALARM = 21
DP_BEEP_VOLUME = 31
DP_AUTO_LOCK = 33
DP_LOCK_MOTOR_STATE = 47
DP_UNLOCK_TEMPORARY = 55
DP_REMOTE_SET_KEY = 60
DP_REMOTE_KEY = 61
DP_UNLOCK_PHONE_REMOTE = 62

# Unlock records: data point -> method name used in translations.
UNLOCK_METHODS: dict[int, str] = {
    DP_UNLOCK_FINGERPRINT: "fingerprint",
    DP_UNLOCK_PASSWORD: "password",
    DP_UNLOCK_DYNAMIC: "dynamic_password",
    DP_UNLOCK_CARD: "card",
    DP_UNLOCK_BLE: "bluetooth",
    DP_UNLOCK_TEMPORARY: "temporary_password",
    DP_UNLOCK_PHONE_REMOTE: "remote",
}

ALARMS = ["wrong_finger", "wrong_password", "low_battery"]
ALARM_LOW_BATTERY = "low_battery"
BEEP_VOLUMES = ["mute", "low", "normal", "high"]

ACTION_LOCK = 0x00
ACTION_UNLOCK = 0x01
SOURCE_APP = 0x0001
REMOTE_MEMBER = 7
CODE_VALIDITY_S = 300


class RemoteResult(IntEnum):
    """Status byte of the DP 61 reply."""

    SUCCESS = 0
    FAILED = 1
    PASSWORD_ERROR = 2
    TIMEOUT = 3
    OUT_OF_HOURS = 4
    WRONG_CODE = 5
    DOUBLE_LOCKED = 6


@dataclass(frozen=True, slots=True)
class RemoteReply:
    """Decoded DP 61 reply."""

    result: int
    member: int

    @property
    def ok(self) -> bool:
        """True when the lock accepted the command."""
        return self.result == RemoteResult.SUCCESS


def new_code() -> str:
    """A random 8 digit one time code."""
    return f"{secrets.randbelow(100_000_000):08d}"


def set_key_point(code: str, now: float | None = None, member: int = REMOTE_MEMBER) -> DataPoint:
    """DP 60: store ``code`` for a single use, valid a few minutes around ``now``."""
    _check_code(code)
    now = int(time.time() if now is None else now)
    raw = (
        struct.pack(">BH", 1, member)
        + struct.pack(">II", now - CODE_VALIDITY_S, now + CODE_VALIDITY_S)
        + struct.pack(">H", 1)
        + code.encode("ascii")
    )
    return DataPoint(DP_REMOTE_SET_KEY, DpType.RAW, raw)


def remote_key_point(code: str, unlock: bool = True, member: int = REMOTE_MEMBER) -> DataPoint:
    """DP 61: lock or unlock with a code stored by :func:`set_key_point`."""
    _check_code(code)
    raw = (
        struct.pack(">BH", ACTION_UNLOCK if unlock else ACTION_LOCK, member)
        + code.encode("ascii")
        + struct.pack(">H", SOURCE_APP)
    )
    return DataPoint(DP_REMOTE_KEY, DpType.RAW, raw)


def parse_remote_reply(raw: bytes) -> RemoteReply | None:
    """Decode the lock answer on DP 61, None if it is not a reply."""
    if len(raw) != 3:
        return None
    return RemoteReply(raw[0], int.from_bytes(raw[1:3], "big"))


def _check_code(code: str) -> None:
    if len(code) != 8 or not code.isdigit():
        raise ValueError("code must be 8 digits")


def bool_point(dp_id: int, value: bool) -> DataPoint:
    """A boolean data point to write."""
    return DataPoint(dp_id, DpType.BOOL, b"\x01" if value else b"\x00")


def enum_point(dp_id: int, index: int) -> DataPoint:
    """An enum data point to write."""
    return DataPoint(dp_id, DpType.ENUM, bytes([index]))

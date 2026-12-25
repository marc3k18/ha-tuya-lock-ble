"""Tuya Bluetooth LE protocol: framing, encryption and data points.

Pure functions only, no I/O, so everything here is unit tested.

Protocol summary (Tuya BLE v3 and v4, the version is read from the device info reply):

* A message is ``sn (4) | ack_sn (4) | code (2) | length (2) | data | crc16 (2)``, big endian.
* It is zero padded to 16 bytes and encrypted with AES-128-CBC.
  The packet is ``security flag (1) | IV (16) | ciphertext``.
* Security flag 4 uses ``MD5(login_key)``, flag 5 the session key ``MD5(login_key + srand)``.
  ``login_key`` is the first 6 characters of the Tuya local key, ``srand`` comes from the
  device info reply of each connection.
* Packets are cut in 20 byte fragments. Each fragment starts with its index as a varint.
  The first one also carries the packet length as a varint and ``protocol_version << 4``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import hashlib
import os
import struct
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

SERVICE_UUID_V4 = "0000fd50-0000-1000-8000-00805f9b34fb"
SERVICE_UUID_V3 = "0000a201-0000-1000-8000-00805f9b34fb"
# Older firmware (service A201) uses the 2B1x characteristics, newer (FD50) the 07D0 ones.
CHAR_WRITE_V3 = "00002b11-0000-1000-8000-00805f9b34fb"
CHAR_NOTIFY_V3 = "00002b10-0000-1000-8000-00805f9b34fb"
CHAR_WRITE_V4 = "00000001-0000-1001-8001-00805f9b07d0"
CHAR_NOTIFY_V4 = "00000002-0000-1001-8001-00805f9b07d0"
CHARACTERISTICS = ((CHAR_WRITE_V3, CHAR_NOTIFY_V3), (CHAR_WRITE_V4, CHAR_NOTIFY_V4))
MANUFACTURER_ID = 0x07D0

FRAGMENT_SIZE = 20


class Code(IntEnum):
    """Message codes. Codes from the device have the high bit set."""

    DEVICE_INFO = 0x0000
    PAIR = 0x0001
    DPS_V3 = 0x0002
    DEVICE_STATUS = 0x0003
    DPS_V4 = 0x0027
    RECEIVE_DP = 0x8001
    RECEIVE_TIME_DP = 0x8003
    RECEIVE_SIGN_DP = 0x8004
    RECEIVE_SIGN_TIME_DP = 0x8005
    RECEIVE_DP_V4 = 0x8006
    RECEIVE_TIME_DP_V4 = 0x8007
    TIME_MS = 0x8011
    TIME_STRUCT = 0x8012


class DpType(IntEnum):
    """Data point value types."""

    RAW = 0
    BOOL = 1
    VALUE = 2
    STRING = 3
    ENUM = 4
    BITMAP = 5


class Security(IntEnum):
    """Security flags, each one selects a key."""

    NONE = 0
    LOGIN = 4
    SESSION = 5


class PairResult(IntEnum):
    """First byte of the pair reply."""

    OK = 0
    FAILED = 1
    ALREADY_BOUND = 2


class ProtocolError(Exception):
    """A frame could not be decoded."""


class UnencryptedError(ProtocolError):
    """A frame was not encrypted, so its sender is unknown."""


@dataclass(frozen=True, slots=True)
class Frame:
    """A decrypted message."""

    security: int
    sn: int
    ack_sn: int
    code: int
    data: bytes


@dataclass(frozen=True, slots=True)
class DataPoint:
    """One data point value."""

    dp_id: int
    dp_type: DpType
    raw: bytes

    @property
    def value(self) -> bool | int | str | bytes:
        """Return the value as a Python type."""
        if self.dp_type == DpType.BOOL:
            return bool(self.raw and self.raw[0])
        if self.dp_type in (DpType.VALUE, DpType.ENUM, DpType.BITMAP):
            return int.from_bytes(self.raw, "big", signed=self.dp_type == DpType.VALUE)
        if self.dp_type == DpType.STRING:
            return self.raw.decode("utf-8", errors="replace")
        return self.raw


@dataclass(frozen=True, slots=True)
class DeviceInfo:
    """Fields of the device info reply."""

    device_version: str
    protocol_version: int
    protocol_version_str: str
    hardware_version: str
    is_bound: bool
    srand: bytes


# ---------------------------------------------------------------- primitives


def crc16(data: bytes) -> int:
    """CRC-16/MODBUS, as used by Tuya."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def varint_encode(value: int) -> bytes:
    """Encode an unsigned integer as a little endian base 128 varint."""
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def varint_decode(data: bytes, pos: int = 0) -> tuple[int, int]:
    """Decode a varint at ``pos``. Return the value and the next position."""
    result = 0
    shift = 0
    while pos < len(data) and shift < 35:
        byte = data[pos]
        result |= (byte & 0x7F) << shift
        pos += 1
        if not byte & 0x80:
            return result, pos
        shift += 7
    raise ProtocolError("truncated varint")


def login_key(local_key: str) -> bytes:
    """The 6 byte login key derived from the Tuya local key."""
    return local_key[:6].encode()


def session_key(local_key: str, srand: bytes) -> bytes:
    """The AES key of security flag 5."""
    return hashlib.md5(login_key(local_key) + srand).digest()


def keys_for(local_key: str, srand: bytes | None = None) -> dict[int, bytes]:
    """All the keys usable with a local key, by security flag."""
    keys: dict[int, bytes] = {Security.LOGIN: hashlib.md5(login_key(local_key)).digest()}
    if srand is not None:
        keys[Security.SESSION] = session_key(local_key, srand)
    return keys


def advertised_uuid(service_data: dict[str, bytes], manufacturer_data: dict[int, bytes]) -> str | None:
    """Decrypt the device UUID carried by a Tuya advertisement, None if there is none."""
    manufacturer = manufacturer_data.get(MANUFACTURER_ID, b"")
    for service in (SERVICE_UUID_V3, SERVICE_UUID_V4):
        data = service_data.get(service)
        if data and data[0] == 0 and len(data) > 1 and len(manufacturer) >= 22:
            key = hashlib.md5(data[1:]).digest()
            decryptor = Cipher(algorithms.AES(key), modes.CBC(key)).decryptor()
            raw = decryptor.update(manufacturer[6:22]) + decryptor.finalize()
            return raw.decode("ascii", errors="replace")
    return None


def is_tuya_advertisement(service_data: dict[str, bytes], manufacturer_data: dict[int, bytes]) -> bool:
    """True when the advertisement comes from a Tuya Bluetooth device."""
    return MANUFACTURER_ID in manufacturer_data and any(
        service in service_data for service in (SERVICE_UUID_V3, SERVICE_UUID_V4)
    )


# ---------------------------------------------------------------- framing


def encode_frame(
    sn: int,
    ack_sn: int,
    code: int,
    data: bytes,
    security: int,
    *,
    key: bytes | None,
    iv: bytes | None = None,
) -> bytes:
    """Build one packet (before fragmentation)."""
    body = struct.pack(">IIHH", sn, ack_sn, code, len(data)) + data
    body += struct.pack(">H", crc16(body))
    if security == Security.NONE:
        return bytes([security]) + body
    if key is None:
        raise ProtocolError(f"no key for security flag {security}")
    body += b"\x00" * (-len(body) % 16)
    iv = iv or os.urandom(16)
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return bytes([security]) + iv + encryptor.update(body) + encryptor.finalize()


def decode_frame(packet: bytes, keys: dict[int, bytes]) -> Frame:
    """Decrypt and check one reassembled packet."""
    if not packet:
        raise ProtocolError("empty packet")
    security = packet[0]
    if security == Security.NONE:
        # Anyone in range can send these: only a peer that knows the key is trusted.
        raise UnencryptedError("message not encrypted")
    key = keys.get(security)
    if key is None:
        raise ProtocolError(f"no key for security flag {security}")
    iv, cipher = packet[1:17], packet[17:]
    if len(iv) != 16 or not cipher or len(cipher) % 16:
        raise ProtocolError("bad ciphertext length")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    body = decryptor.update(cipher) + decryptor.finalize()
    if len(body) < 14:
        raise ProtocolError("frame too short")
    sn, ack_sn, code, length = struct.unpack(">IIHH", body[:12])
    if 12 + length + 2 > len(body):
        raise ProtocolError("frame length out of range")
    expected = struct.unpack(">H", body[12 + length : 14 + length])[0]
    if crc16(body[: 12 + length]) != expected:
        raise ProtocolError("bad crc")
    return Frame(security, sn, ack_sn, code, body[12 : 12 + length])


def fragment(packet: bytes, protocol_version: int, size: int = FRAGMENT_SIZE) -> list[bytes]:
    """Cut a packet in write sized fragments."""
    fragments: list[bytes] = []
    pos = 0
    index = 0
    while pos < len(packet) or index == 0:
        header = varint_encode(index)
        if index == 0:
            header += varint_encode(len(packet)) + bytes([(protocol_version & 0x0F) << 4])
        chunk = packet[pos : pos + size - len(header)]
        fragments.append(header + chunk)
        pos += len(chunk)
        index += 1
    return fragments


class Reassembler:
    """Collect notification fragments until a packet is complete."""

    def __init__(self) -> None:
        """Start empty."""
        self._buffer = bytearray()
        self._expected = 0
        self._next_index = 0

    def reset(self) -> None:
        """Drop any partial packet."""
        self._buffer.clear()
        self._expected = 0
        self._next_index = 0

    def feed(self, fragment_data: bytes) -> bytes | None:
        """Add a fragment. Return the packet once complete."""
        index, pos = varint_decode(fragment_data)
        if index == 0:
            self.reset()
            self._expected, pos = varint_decode(fragment_data, pos)
            pos += 1  # protocol version byte
        elif index != self._next_index:
            self.reset()
            raise ProtocolError(f"fragment {index} out of order")
        self._buffer += fragment_data[pos:]
        self._next_index = index + 1
        if len(self._buffer) >= self._expected:
            packet = bytes(self._buffer[: self._expected])
            self.reset()
            return packet
        return None


# ---------------------------------------------------------------- payloads


def parse_device_info(data: bytes) -> DeviceInfo:
    """Parse the device info reply."""
    if len(data) < 14:
        raise ProtocolError("device info too short")
    return DeviceInfo(
        device_version=f"{data[0]}.{data[1]}",
        protocol_version=data[2],
        protocol_version_str=f"{data[2]}.{data[3]}",
        hardware_version=f"{data[12]}.{data[13]}",
        is_bound=data[5] != 0,
        srand=bytes(data[6:12]),
    )


def pair_payload(uuid: str, local_key: str, device_id: str) -> bytes:
    """Payload of the pair request: uuid, login key and device id, 44 bytes."""
    data = uuid.encode()[:16] + login_key(local_key) + device_id.encode()[:22]
    return (data + b"\x00" * 44)[:44]


def time_ms_payload(now: float | None = None, utc_offset_s: int | None = None) -> bytes:
    """Reply to a millisecond time request: 13 ASCII digits and the offset in 0.01 h."""
    now = time.time() if now is None else now
    offset = _utc_offset(now) if utc_offset_s is None else utc_offset_s
    return str(int(now * 1000)).encode() + struct.pack(">h", offset // 36)


def time_struct_payload(now: float | None = None, utc_offset_s: int | None = None) -> bytes:
    """Reply to a structured time request (local time)."""
    now = time.time() if now is None else now
    offset = _utc_offset(now) if utc_offset_s is None else utc_offset_s
    t = time.gmtime(now + offset)
    return struct.pack(
        ">BBBBBBBh",
        t.tm_year % 100,
        t.tm_mon,
        t.tm_mday,
        t.tm_hour,
        t.tm_min,
        t.tm_sec,
        t.tm_wday,
        offset // 36,
    )


def _utc_offset(now: float) -> int:
    local = time.localtime(now)
    return int(local.tm_gmtoff)


def encode_dps(points: list[DataPoint], protocol_version: int) -> tuple[int, bytes]:
    """Encode data points to write. Return the message code and payload."""
    if protocol_version >= 4:
        data = bytearray(b"\x00\x00\x00\x00\x00")
        for dp in points:
            data += struct.pack(">BBH", dp.dp_id, dp.dp_type, len(dp.raw)) + dp.raw
        return Code.DPS_V4, bytes(data)
    data = bytearray()
    for dp in points:
        if len(dp.raw) > 255:
            raise ProtocolError("value too long for protocol v3")
        data += struct.pack(">BBB", dp.dp_id, dp.dp_type, len(dp.raw)) + dp.raw
    return Code.DPS_V3, bytes(data)


def decode_dps(code: int, data: bytes) -> list[DataPoint]:
    """Decode the data points of a report from the device."""
    if code in (Code.RECEIVE_DP_V4, Code.RECEIVE_TIME_DP_V4):
        return _decode_v4(code, data)
    if code in (Code.RECEIVE_DP, Code.RECEIVE_SIGN_DP):
        offset = 3 if code == Code.RECEIVE_SIGN_DP else 0
        return _decode_v3(data[offset:])
    if code in (Code.RECEIVE_TIME_DP, Code.RECEIVE_SIGN_TIME_DP):
        offset = 3 if code == Code.RECEIVE_SIGN_TIME_DP else 0
        body = data[offset:]
        if not body:
            return []
        time_len = 13 if body[0] == 0 else 4
        return _decode_v3(body[1 + time_len :])
    return []


def report_time(code: int, data: bytes) -> float | None:
    """When the lock says a timed report happened (Unix seconds), or None for an untimed report."""
    if code in (Code.RECEIVE_TIME_DP, Code.RECEIVE_SIGN_TIME_DP):
        block = data[3:] if code == Code.RECEIVE_SIGN_TIME_DP else data
    elif code == Code.RECEIVE_TIME_DP_V4:
        block = data[6:]
    else:
        return None
    if not block:
        return None
    if block[0] == 0:
        digits = block[1:14]
        if len(digits) != 13 or not digits.isdigit():
            return None
        return int(digits) / 1000
    if len(block) < 5:
        return None
    return float(struct.unpack(">I", block[1:5])[0])


def report_ack(code: int, data: bytes) -> bytes | None:
    """Payload acknowledging a report, or None when no reply is expected."""
    if code in (Code.RECEIVE_SIGN_DP, Code.RECEIVE_SIGN_TIME_DP) and len(data) >= 3:
        return data[:3] + b"\x00"
    if code in (Code.RECEIVE_DP, Code.RECEIVE_TIME_DP):
        return b""
    return None


def _decode_v3(data: bytes) -> list[DataPoint]:
    points: list[DataPoint] = []
    pos = 0
    while pos + 3 <= len(data):
        dp_id, dp_type, length = data[pos], data[pos + 1], data[pos + 2]
        end = pos + 3 + length
        if end > len(data):
            raise ProtocolError("data point truncated")
        points.append(DataPoint(dp_id, _dp_type(dp_type), bytes(data[pos + 3 : end])))
        pos = end
    return points


def _decode_v4(code: int, data: bytes) -> list[DataPoint]:
    # sn (4), flags (1), reserved (1), then for time reports a time block, then
    # data points with a 2 byte id and a 2 byte length.
    pos = 6
    if code == Code.RECEIVE_TIME_DP_V4:
        if len(data) <= pos:
            return []
        pos += 1 + (13 if data[pos] == 0 else 4)
    points: list[DataPoint] = []
    while pos + 5 <= len(data):
        dp_id = struct.unpack(">H", data[pos : pos + 2])[0]
        dp_type = data[pos + 2]
        length = struct.unpack(">H", data[pos + 3 : pos + 5])[0]
        start = pos + 5
        end = start + length
        if end > len(data):
            raise ProtocolError("data point truncated")
        points.append(DataPoint(dp_id, _dp_type(dp_type), bytes(data[start:end])))
        pos = end
    return points


def _dp_type(value: int) -> DpType:
    try:
        return DpType(value)
    except ValueError as err:
        raise ProtocolError(f"unknown data point type {value}") from err

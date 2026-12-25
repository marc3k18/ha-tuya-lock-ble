"""Tests for the Tuya BLE protocol helpers."""

from __future__ import annotations

import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import pytest

from custom_components.tuya_lock_ble import lock_protocol as lp, protocol as p

LOCAL_KEY = "abcdefghijklmnop"
SRAND = bytes.fromhex("010203040506")


def test_crc16_modbus_check_value() -> None:
    assert p.crc16(b"123456789") == 0x4B37


@pytest.mark.parametrize("value", [0, 1, 127, 128, 300, 16384, 2**21])
def test_varint_round_trip(value: int) -> None:
    encoded = p.varint_encode(value)
    assert p.varint_decode(encoded) == (value, len(encoded))


def test_varint_truncated() -> None:
    with pytest.raises(p.ProtocolError):
        p.varint_decode(b"\x80")


def test_keys() -> None:
    keys = p.keys_for(LOCAL_KEY, SRAND)
    assert p.login_key(LOCAL_KEY) == b"abcdef"
    assert len(keys[p.Security.LOGIN]) == 16
    assert keys[p.Security.SESSION] == p.session_key(LOCAL_KEY, SRAND)
    assert p.Security.SESSION not in p.keys_for(LOCAL_KEY)


@pytest.mark.parametrize("security", [p.Security.LOGIN, p.Security.SESSION])
def test_frame_round_trip(security: int) -> None:
    keys = p.keys_for(LOCAL_KEY, SRAND)
    packet = p.encode_frame(7, 3, p.Code.PAIR, b"hello", security, key=keys[security])
    assert packet[0] == security
    assert (len(packet) - 17) % 16 == 0
    frame = p.decode_frame(packet, keys)
    assert frame == p.Frame(security, 7, 3, p.Code.PAIR, b"hello")


def _encrypted(body: bytes, key: bytes) -> bytes:
    """A packet with any body, even a broken one."""
    encryptor = Cipher(algorithms.AES(key), modes.CBC(bytes(16))).encryptor()
    body += bytes(-len(body) % 16)
    return bytes([p.Security.SESSION]) + bytes(16) + encryptor.update(body) + encryptor.finalize()


def test_frame_unencrypted_refused() -> None:
    packet = p.encode_frame(1, 0, p.Code.DEVICE_INFO, b"", p.Security.NONE, key=None)
    with pytest.raises(p.UnencryptedError):
        p.decode_frame(packet, p.keys_for(LOCAL_KEY, SRAND))


def test_frame_errors() -> None:
    keys = p.keys_for(LOCAL_KEY, SRAND)
    with pytest.raises(p.ProtocolError):
        p.encode_frame(1, 0, 0, b"", p.Security.SESSION, key=None)
    with pytest.raises(p.ProtocolError):
        p.decode_frame(b"", keys)
    with pytest.raises(p.ProtocolError):
        p.decode_frame(b"\x09" + b"\x00" * 32, keys)
    with pytest.raises(p.ProtocolError):
        p.decode_frame(b"\x05" + b"\x00" * 20, keys)
    with pytest.raises(p.ProtocolError):
        p.decode_frame(b"\x00" + b"\x00" * 5, keys)
    key = keys[p.Security.SESSION]
    good = bytearray(p.encode_frame(1, 0, 0, b"x", p.Security.NONE, key=None)[1:])
    good[-1] ^= 0xFF
    with pytest.raises(p.ProtocolError, match="crc"):
        p.decode_frame(_encrypted(bytes(good), key), keys)
    long = struct.pack(">IIHH", 1, 0, 0, 50) + b"\x00\x00"
    with pytest.raises(p.ProtocolError, match="length"):
        p.decode_frame(_encrypted(long, key), keys)


@pytest.mark.parametrize("size", [1, 18, 19, 40, 100, 300])
def test_fragment_reassemble(size: int) -> None:
    packet = bytes(range(256)) * 2
    packet = packet[:size]
    fragments = p.fragment(packet, 3)
    assert all(len(f) <= p.FRAGMENT_SIZE for f in fragments)
    assert fragments[0][len(p.varint_encode(0)) + len(p.varint_encode(size))] == 0x30
    reassembler = p.Reassembler()
    results = [reassembler.feed(f) for f in fragments]
    assert results[-1] == packet
    assert all(r is None for r in results[:-1])


def test_reassemble_out_of_order() -> None:
    fragments = p.fragment(bytes(60), 4)
    reassembler = p.Reassembler()
    reassembler.feed(fragments[0])
    with pytest.raises(p.ProtocolError):
        reassembler.feed(fragments[2])


def test_device_info() -> None:
    data = bytes([1, 2, 3, 0, 0, 1]) + SRAND + bytes([4, 5]) + bytes(32)
    info = p.parse_device_info(data)
    assert info.device_version == "1.2"
    assert info.protocol_version == 3
    assert info.protocol_version_str == "3.0"
    assert info.hardware_version == "4.5"
    assert info.is_bound
    assert info.srand == SRAND
    with pytest.raises(p.ProtocolError):
        p.parse_device_info(b"\x00")


def test_pair_payload() -> None:
    payload = p.pair_payload("uuid0123456789ab", LOCAL_KEY, "eb1a84l1azsfq9yn")
    assert len(payload) == 44
    assert payload.startswith(b"uuid0123456789ababcdefeb1a84l1azsfq9yn")
    assert payload.endswith(b"\x00" * 6)


def test_time_payloads() -> None:
    now = 1_765_000_000.5
    ms = p.time_ms_payload(now, -5 * 3600)
    assert ms[:13] == b"1765000000500"
    assert struct.unpack(">h", ms[13:])[0] == -500
    st = p.time_struct_payload(now, -5 * 3600)
    year, month, *_rest, tz = struct.unpack(">BBBBBBBh", st)
    assert (year, month, tz) == (25, 12, -500)
    assert len(p.time_ms_payload()) == 15
    assert len(p.time_struct_payload()) == 9


def test_encode_dps_v3_and_v4() -> None:
    points = [lp.bool_point(33, True), lp.enum_point(31, 2)]
    code, data = p.encode_dps(points, 3)
    assert code == p.Code.DPS_V3
    assert data == bytes([33, 1, 1, 1, 31, 4, 1, 2])
    code, data = p.encode_dps(points, 4)
    assert code == p.Code.DPS_V4
    assert data == bytes(5) + bytes([33, 1, 0, 1, 1, 31, 4, 0, 1, 2])
    with pytest.raises(p.ProtocolError):
        p.encode_dps([p.DataPoint(1, p.DpType.RAW, bytes(300))], 3)


def test_decode_dps_v3() -> None:
    data = bytes([8, 2, 4, 0, 0, 0, 33, 33, 1, 1, 1, 21, 4, 1, 2, 64, 3, 2]) + b"hi"
    points = p.decode_dps(p.Code.RECEIVE_DP, data)
    assert [(d.dp_id, d.value) for d in points] == [(8, 33), (33, True), (21, 2), (64, "hi")]
    signed = p.decode_dps(p.Code.RECEIVE_SIGN_DP, b"\x00\x05\x00" + bytes([33, 1, 1, 0]))
    assert signed[0].value is False


def test_decode_dps_v3_time() -> None:
    dp = bytes([19, 2, 4, 0, 0, 0, 1])
    ms = p.decode_dps(p.Code.RECEIVE_TIME_DP, b"\x00" + b"1765000000000" + dp)
    assert ms[0].value == 1
    sec = p.decode_dps(p.Code.RECEIVE_SIGN_TIME_DP, b"\x00\x01\x00" + b"\x01" + bytes(4) + dp)
    assert sec[0].dp_id == 19
    assert p.decode_dps(p.Code.RECEIVE_TIME_DP, b"") == []


def test_report_time() -> None:
    dp = bytes([12, 2, 4, 0, 0, 0, 100])
    assert p.report_time(p.Code.RECEIVE_TIME_DP, b"\x00" + b"1765000000500" + dp) == 1765000000.5
    seconds = b"\x01" + (1765000000).to_bytes(4, "big")
    assert p.report_time(p.Code.RECEIVE_SIGN_TIME_DP, b"\x00\x01\x00" + seconds + dp) == 1765000000
    assert p.report_time(p.Code.RECEIVE_TIME_DP_V4, bytes([0, 0, 0, 1, 0, 0]) + seconds) == 1765000000
    assert p.report_time(p.Code.RECEIVE_DP, dp) is None
    assert p.report_time(p.Code.RECEIVE_TIME_DP, b"") is None
    assert p.report_time(p.Code.RECEIVE_TIME_DP, b"\x00abc") is None
    assert p.report_time(p.Code.RECEIVE_TIME_DP, b"\x01\x00") is None


def test_decode_dps_v4() -> None:
    header = bytes([0, 0, 0, 1, 0, 0])
    dp = struct.pack(">HBH", 8, 2, 4) + (33).to_bytes(4, "big")
    assert p.decode_dps(p.Code.RECEIVE_DP_V4, header + dp)[0].value == 33
    timed = header + b"\x01" + bytes(4) + dp
    assert p.decode_dps(p.Code.RECEIVE_TIME_DP_V4, timed)[0].dp_id == 8
    assert p.decode_dps(p.Code.RECEIVE_TIME_DP_V4, header) == []


def test_decode_dps_errors_and_unknown() -> None:
    with pytest.raises(p.ProtocolError):
        p.decode_dps(p.Code.RECEIVE_DP, bytes([8, 2, 9, 0]))
    with pytest.raises(p.ProtocolError):
        p.decode_dps(p.Code.RECEIVE_DP, bytes([8, 9, 0]))
    with pytest.raises(p.ProtocolError):
        p.decode_dps(p.Code.RECEIVE_DP_V4, bytes(6) + struct.pack(">HBH", 8, 2, 9) + b"\x00")
    assert p.decode_dps(p.Code.PAIR, b"\x00") == []


def test_data_point_values() -> None:
    assert p.DataPoint(1, p.DpType.RAW, b"\x01").value == b"\x01"
    assert p.DataPoint(1, p.DpType.VALUE, b"\xff\xff\xff\xff").value == -1
    assert p.DataPoint(1, p.DpType.BITMAP, b"\x01\x00").value == 256


def test_report_ack() -> None:
    assert p.report_ack(p.Code.RECEIVE_DP, b"") == b""
    assert p.report_ack(p.Code.RECEIVE_SIGN_DP, b"\x00\x05\x01\x08") == b"\x00\x05\x01\x00"
    assert p.report_ack(p.Code.RECEIVE_DP_V4, b"") is None


def test_remote_unlock_points() -> None:
    set_key = lp.set_key_point("12345678", now=1000)
    assert set_key.dp_id == lp.DP_REMOTE_SET_KEY
    assert set_key.raw == bytes([1, 0, 7]) + struct.pack(">IIH", 700, 1300, 1) + b"12345678"
    unlock = lp.remote_key_point("12345678")
    assert unlock.raw == bytes([1, 0, 7]) + b"12345678" + bytes([0, 1])
    lock = lp.remote_key_point("12345678", unlock=False)
    assert lock.raw[0] == 0
    with pytest.raises(ValueError):
        lp.remote_key_point("1234")
    assert len(lp.new_code()) == 8
    assert len(lp.set_key_point(lp.new_code()).raw) == 21


def test_remote_reply() -> None:
    reply = lp.parse_remote_reply(bytes([0, 0, 7]))
    assert reply is not None
    assert reply.ok
    assert reply.member == 7
    assert not lp.parse_remote_reply(bytes([5, 0, 7])).ok
    assert lp.parse_remote_reply(b"\x00") is None


def test_advertisement() -> None:
    from .conftest import UUID, _advertisement  # noqa: PLC0415

    service_data, manufacturer_data = _advertisement()
    assert p.is_tuya_advertisement(service_data, manufacturer_data)
    assert p.advertised_uuid(service_data, manufacturer_data) == UUID
    assert p.advertised_uuid({}, manufacturer_data) is None
    assert not p.is_tuya_advertisement({}, manufacturer_data)

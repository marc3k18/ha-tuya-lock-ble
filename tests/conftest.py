"""Shared fixtures: a fake Tuya lock that speaks the Bluetooth protocol."""

from __future__ import annotations

from collections.abc import Callable, Generator
from unittest.mock import AsyncMock, MagicMock, patch

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import HomeAssistant
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tuya_lock_ble import lock_protocol as lp, protocol as p
from custom_components.tuya_lock_ble.const import (
    CONF_DEVICE_ID,
    CONF_LOCAL_KEY,
    CONF_MODEL,
    CONF_PRODUCT_ID,
    CONF_UUID,
    DOMAIN,
)

ADDRESS = "DC:23:51:AB:12:34"
DEVICE_ID = "eb1a84l1azsfq9yn"
UUID = "uuid0123456789ab"
LOCAL_KEY = "abcdefghijklmnop"
PRODUCT_ID = "2cpoglg6"
SRAND = bytes.fromhex("0a0b0c0d0e0f")
PRODUCT_RAW = b"product-raw-key"


def _advertisement(uuid: str = UUID) -> tuple[dict[str, bytes], dict[int, bytes]]:
    """Service and manufacturer data of a Tuya lock advertising ``uuid``."""
    import hashlib  # noqa: PLC0415

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: PLC0415

    key = hashlib.md5(PRODUCT_RAW).digest()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key)).encryptor()
    encrypted = encryptor.update(uuid.encode()[:16]) + encryptor.finalize()
    return (
        {p.SERVICE_UUID_V3: b"\x00" + PRODUCT_RAW},
        {p.MANUFACTURER_ID: bytes(6) + encrypted},
    )


def make_info(
    address: str = ADDRESS, *, tuya: bool = True, connectable: bool = True, rssi: int = -60
) -> BluetoothServiceInfoBleak:
    """A Bluetooth discovery of the lock (or of another device)."""
    service_data, manufacturer_data = _advertisement() if tuya else ({}, {0x004C: b"\x01"})
    adv = AdvertisementData(
        local_name="TY",
        manufacturer_data=manufacturer_data,
        service_data=service_data,
        service_uuids=[],
        tx_power=None,
        rssi=rssi,
        platform_data=(),
    )
    return BluetoothServiceInfoBleak(
        name="TY",
        address=address,
        rssi=rssi,
        manufacturer_data=manufacturer_data,
        service_data=service_data,
        service_uuids=[],
        source="local",
        device=BLEDevice(address, "TY", None),
        advertisement=adv,
        connectable=connectable,
        time=0,
        tx_power=None,
    )


LOCK_INFO = make_info()


class FakeLock:
    """Bleak client double that answers like the lock (protocol v3)."""

    def __init__(self) -> None:
        """Start with a lock reporting battery 80, beep normal, automatic lock on."""
        self.is_connected = True
        self.version = 3
        self.keys = p.keys_for(LOCAL_KEY)
        self.session_keys = p.keys_for(LOCAL_KEY, SRAND)
        self.reassembler = p.Reassembler()
        self.notify: Callable[[object, bytearray], None] | None = None
        self.sn = 100
        self.status = [
            lp.DataPoint(lp.DP_BATTERY, p.DpType.VALUE, (80).to_bytes(4, "big")),
            lp.DataPoint(lp.DP_BEEP_VOLUME, p.DpType.ENUM, b"\x02"),
            lp.bool_point(lp.DP_AUTO_LOCK, True),
        ]
        self.pair_result = p.PairResult.OK
        self.answer_device_info = True
        self.ignore_logins = 0
        self.ignore_pairs = 0
        self.connect_error: Exception | None = None
        self.connect_kwargs: list[dict] = []
        self.answer_pair = True
        self.answer_status = True
        self.answer_writes = True
        self.write_result = 0
        self.remote_result: int | None = 0
        self.cancel_passage_after_unlock = True
        self.written: list[p.DataPoint] = []
        self.replies: list[p.Frame] = []
        char_write = MagicMock(uuid=p.CHAR_WRITE_V3)
        char_notify = MagicMock(uuid=p.CHAR_NOTIFY_V3)
        self.services = [MagicMock(characteristics=[char_write, char_notify])]
        self.disconnect = AsyncMock(side_effect=self._disconnect)
        self.disconnected_callback: Callable[[object], None] | None = None

    async def _disconnect(self) -> None:
        was_connected = self.is_connected
        self.is_connected = False
        if was_connected and self.disconnected_callback is not None:
            self.disconnected_callback(self)

    async def start_notify(self, _char: str, callback: Callable[[object, bytearray], None]) -> None:
        """Remember where to send notifications."""
        self.notify = callback

    def send(self, code: int, data: bytes, ack_sn: int = 0, security: int = p.Security.SESSION) -> None:
        """Send one message to Home Assistant."""
        assert self.notify is not None
        self.sn += 1
        keys = self.keys if security == p.Security.LOGIN else self.session_keys
        packet = p.encode_frame(self.sn, ack_sn, code, data, security, key=keys[security])
        for fragment in p.fragment(packet, self.version):
            self.notify(None, bytearray(fragment))

    def report(self, points: list[p.DataPoint], code: int = p.Code.RECEIVE_DP) -> None:
        """Report data points (protocol v3)."""
        data = b"".join(bytes([dp.dp_id, dp.dp_type, len(dp.raw)]) + dp.raw for dp in points)
        if code == p.Code.RECEIVE_SIGN_DP:
            data = b"\x00\x01\x00" + data
        self.send(code, data)

    async def write_gatt_char(self, _char: str, data: bytes, response: bool = False) -> None:
        """Decode what Home Assistant writes and answer it."""
        packet = self.reassembler.feed(bytes(data))
        if packet is None:
            return
        frame = p.decode_frame(packet, self.session_keys if packet[0] == 5 else self.keys)
        if frame.ack_sn:
            self.replies.append(frame)
            return
        if frame.code == p.Code.DEVICE_INFO:
            if self.ignore_logins:
                self.ignore_logins -= 1
            elif self.answer_device_info:
                info = bytes([1, 0, 3, 0, 0, 1]) + SRAND + bytes([1, 0]) + bytes(32)
                self.send(p.Code.DEVICE_INFO, info, frame.sn, p.Security.LOGIN)
        elif frame.code == p.Code.PAIR:
            if self.ignore_pairs:
                self.ignore_pairs -= 1
            elif self.answer_pair:
                self.send(p.Code.PAIR, bytes([self.pair_result]), frame.sn)
        elif frame.code == p.Code.DEVICE_STATUS:
            if self.answer_status:
                self.send(p.Code.DEVICE_STATUS, b"\x00", frame.sn)
                self.report(self.status)
        elif frame.code == p.Code.DPS_V3:
            self._handle_write(frame)

    def _handle_write(self, frame: p.Frame) -> None:
        points = p.decode_dps(p.Code.RECEIVE_DP, frame.data)
        self.written.extend(points)
        if not self.answer_writes:
            return
        self.send(p.Code.DPS_V3, bytes([self.write_result]), frame.sn)
        if self.write_result:
            return
        for dp in points:
            if dp.dp_id == lp.DP_REMOTE_KEY and self.remote_result is not None:
                self.report([lp.DataPoint(lp.DP_REMOTE_KEY, p.DpType.RAW, bytes([self.remote_result, 0, 7]))])
                if dp.raw[0] == lp.ACTION_UNLOCK and self.cancel_passage_after_unlock:
                    self.report([lp.bool_point(lp.DP_AUTO_LOCK, True)])
            elif dp.dp_id == lp.DP_AUTO_LOCK:
                self.report([dp])

    def written_ids(self) -> list[int]:
        """Data point ids written so far."""
        return [dp.dp_id for dp in self.written]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable custom integrations."""


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """The config entry of the lock."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Front door",
        unique_id=ADDRESS,
        data={
            CONF_ADDRESS: ADDRESS,
            CONF_DEVICE_ID: DEVICE_ID,
            CONF_UUID: UUID,
            CONF_LOCAL_KEY: LOCAL_KEY,
            CONF_PRODUCT_ID: PRODUCT_ID,
            CONF_MODEL: "N1",
            CONF_NAME: "Front door",
        },
    )


@pytest.fixture
def fake_lock() -> Generator[FakeLock]:
    """Patch the Bluetooth connection with a fake lock."""
    lock = FakeLock()

    async def connect(_cls, _device, _name, disconnected_callback, **kwargs):
        lock.connect_kwargs.append(kwargs)
        if lock.connect_error is not None:
            raise lock.connect_error
        lock.reassembler.reset()
        lock.is_connected = True
        lock.disconnected_callback = disconnected_callback
        return lock

    with (
        patch("custom_components.tuya_lock_ble.device.establish_connection", side_effect=connect),
        patch("custom_components.tuya_lock_ble.device.close_stale_connections_by_address") as close_stale,
        patch("custom_components.tuya_lock_ble.device.LOGIN_RETRY_DELAY", 0),
        patch(
            "custom_components.tuya_lock_ble.device.bluetooth.async_ble_device_from_address",
            return_value=LOCK_INFO.device,
        ),
        patch("custom_components.tuya_lock_ble.device.RESPONSE_TIMEOUT", 0.05),
        patch("custom_components.tuya_lock_ble.device.REMOTE_TIMEOUT", 0.05),
        patch("custom_components.tuya_lock_ble.device.PASSAGE_SETTLE_TIMEOUT", 0.05),
        patch("custom_components.tuya_lock_ble.device.PASSAGE_SETTLE_DELAY", 0),
    ):
        lock.close_stale = close_stale
        yield lock


@pytest.fixture
def bluetooth_callbacks() -> Generator[dict[str, Callable]]:
    """Capture the advertisement and unavailable callbacks."""
    captured: dict[str, Callable] = {}

    def register(_hass, callback, _matcher, _mode):
        captured["advertisement"] = callback
        return lambda: None

    def track(_hass, callback, _address, connectable):
        captured["unavailable"] = callback
        return lambda: None

    with (
        patch("custom_components.tuya_lock_ble.bluetooth.async_register_callback", side_effect=register),
        patch("custom_components.tuya_lock_ble.bluetooth.async_track_unavailable", side_effect=track),
    ):
        yield captured


@pytest.fixture
async def setup_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> MockConfigEntry:
    """Set up the lock and let it be heard once (first status read)."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done()
    return mock_config_entry

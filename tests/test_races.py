"""Things that happen at the same time, and messages from someone who does not have the keys."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from itertools import pairwise
from unittest.mock import patch

from bleak.exc import BleakError
from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN, LockState
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_LOCK,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    SERVICE_UNLOCK,
    STATE_OFF,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.tuya_lock_ble import lock_protocol as lp, protocol as p
from custom_components.tuya_lock_ble.const import STATUS_WINDOW
from custom_components.tuya_lock_ble.device import TuyaLockDevice, TuyaLockError

from .conftest import LOCK_INFO, FakeLock

DEVICE = "custom_components.tuya_lock_ble.device"
LOCK = "lock.front_door"
SWITCH = "switch.front_door_always_open"
LAST_UNLOCK = "sensor.front_door_last_unlock"

CANCELLED = lp.bool_point(lp.DP_AUTO_LOCK, True)


async def _call(hass: HomeAssistant, domain: str, service: str, entity_id: str) -> None:
    await hass.services.async_call(domain, service, {ATTR_ENTITY_ID: entity_id}, blocking=True)


# ---------------------------------------------------------------- always open


@pytest.mark.parametrize(
    ("domain", "service", "entity_id"),
    [(SWITCH_DOMAIN, SERVICE_TURN_OFF, SWITCH), (LOCK_DOMAIN, SERVICE_LOCK, LOCK)],
)
async def test_request_to_lock_wins_over_the_guard(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    fake_lock: FakeLock,
    domain: str,
    service: str,
    entity_id: str,
) -> None:
    """The lock cancels the mode, and the user asks to lock before it is turned on again."""
    with patch(f"{DEVICE}.PASSAGE_SETTLE_DELAY", 0.05):
        await _call(hass, SWITCH_DOMAIN, SERVICE_TURN_ON, SWITCH)
        fake_lock.report([CANCELLED])
        await _call(hass, domain, service, entity_id)
        await asyncio.sleep(0.15)
    await hass.async_block_till_done()
    assert fake_lock.written[-1] == lp.bool_point(lp.DP_AUTO_LOCK, True)
    assert hass.states.get(LOCK).state == LockState.LOCKED
    assert hass.states.get(SWITCH).state == STATE_OFF


async def test_request_to_lock_while_the_mode_starts(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """Lock is asked between the unlock and the moment automatic locking is turned off."""
    with patch(f"{DEVICE}.PASSAGE_SETTLE_DELAY", 0.1):
        starting = hass.async_create_task(_call(hass, SWITCH_DOMAIN, SERVICE_TURN_ON, SWITCH))
        await asyncio.sleep(0.05)
        assert lp.DP_REMOTE_KEY in fake_lock.written_ids()
        await _call(hass, LOCK_DOMAIN, SERVICE_LOCK, LOCK)
        await starting
    assert [dp for dp in fake_lock.written if dp.dp_id == lp.DP_AUTO_LOCK] == [CANCELLED]
    assert hass.states.get(LOCK).state == LockState.LOCKED
    assert hass.states.get(SWITCH).state == STATE_OFF

    # The next lock request is an ordinary one.
    await _call(hass, LOCK_DOMAIN, SERVICE_LOCK, LOCK)
    assert fake_lock.written[-1].dp_id == lp.DP_REMOTE_KEY


async def test_door_opened_by_hand_during_the_guard_delay(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """The unlock at the door is reported after the lock cancelled the mode."""
    device: TuyaLockDevice = setup_entry.runtime_data
    with patch(f"{DEVICE}.PASSAGE_SETTLE_DELAY", 0.05):
        await _call(hass, SWITCH_DOMAIN, SERVICE_TURN_ON, SWITCH)
        fake_lock.report([CANCELLED])
        device._last_record = dt_util.utcnow() + timedelta(seconds=5)
        await asyncio.sleep(0.15)
    assert fake_lock.written_ids().count(lp.DP_AUTO_LOCK) == 1
    assert hass.states.get(SWITCH).state == STATE_OFF


# ---------------------------------------------------------------- state not known yet


async def test_unknown_until_the_first_read(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> None:
    fake_lock.connect_error = BleakError("busy")
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(LOCK).state == STATE_UNKNOWN


async def test_unknown_until_the_always_open_mode_is_read(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> None:
    """The battery comes first, the always open mode about one second later."""
    fake_lock.status = fake_lock.status[:1]
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.front_door_battery").state == "80"
    assert hass.states.get(LOCK).state == STATE_UNKNOWN

    fake_lock.report([lp.bool_point(lp.DP_AUTO_LOCK, False)])
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == LockState.UNLOCKED


async def test_lock_that_never_reports_the_always_open_mode(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> None:
    fake_lock.status = fake_lock.status[:1]
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(LOCK).state == STATE_UNKNOWN
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=STATUS_WINDOW + 1))
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == LockState.LOCKED


# ---------------------------------------------------------------- no keys, no trust


def _send_plain(fake_lock: FakeLock, code: int, data: bytes, ack_sn: int = 0) -> None:
    packet = p.encode_frame(500 + ack_sn, ack_sn, code, data, p.Security.NONE, key=None)
    for fragment in p.fragment(packet, 3):
        fake_lock.notify(None, bytearray(fragment))


async def test_unencrypted_report_ignored(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    fake_lock: FakeLock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=STATUS_WINDOW + 1))
    for _ in range(2):
        _send_plain(
            fake_lock,
            p.Code.RECEIVE_DP,
            bytes([lp.DP_UNLOCK_FINGERPRINT, p.DpType.VALUE, 4]) + (1).to_bytes(4, "big"),
        )
    await hass.async_block_till_done()
    assert hass.states.get(LAST_UNLOCK).state == STATE_UNKNOWN
    warnings = [r for r in caplog.records if "it was not encrypted" in r.message]
    assert len(warnings) == 1


async def test_impostor_cannot_log_in(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """A device that answers everything in clear does not pass for the lock."""
    device: TuyaLockDevice = setup_entry.runtime_data
    await device.async_disconnect()
    info = bytes([1, 0, 3, 0, 0, 1]) + bytes(6) + bytes([1, 0]) + bytes(32)

    async def write(_char: str, data: bytes, response: bool = False) -> None:
        if p.varint_decode(bytes(data))[0] == 0:
            _send_plain(fake_lock, p.Code.DEVICE_INFO, info, 1)

    fake_lock.write_gatt_char = write
    with pytest.raises(TuyaLockError):
        await device.async_connect()
    assert not device.connected


# ---------------------------------------------------------------- connection shared by two tasks


async def test_idle_disconnect_waits_for_the_command(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    write = fake_lock.write_gatt_char
    fired = False

    async def slow_write(char: str, data: bytes, response: bool = False) -> None:
        nonlocal fired
        if not fired:
            fired = True
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=21))
            await asyncio.sleep(0.01)
        if not fake_lock.is_connected:
            raise BleakError("not connected")
        await write(char, data, response)

    fake_lock.write_gatt_char = slow_write
    await _call(hass, LOCK_DOMAIN, SERVICE_UNLOCK, LOCK)
    assert setup_entry.runtime_data.connected
    # It disconnects once the command is over.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=21))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not setup_entry.runtime_data.connected


async def test_idle_disconnect_after_a_failed_command(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.write_result = 1
    with pytest.raises(HomeAssistantError):
        await _call(hass, LOCK_DOMAIN, SERVICE_UNLOCK, LOCK)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=21))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not setup_entry.runtime_data.connected


async def test_acknowledgement_does_not_split_a_command(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """A report arrives while a command is being written, one fragment at a time."""
    write = fake_lock.write_gatt_char
    order: list[int] = []

    async def slow_write(char: str, data: bytes, response: bool = False) -> None:
        order.append(p.varint_decode(bytes(data))[0])
        if len(order) == 1:
            fake_lock.report([lp.DataPoint(lp.DP_BATTERY, p.DpType.VALUE, (70).to_bytes(4, "big"))])
        await asyncio.sleep(0.001)
        await write(char, data, response)

    fake_lock.write_gatt_char = slow_write
    await _call(hass, LOCK_DOMAIN, SERVICE_UNLOCK, LOCK)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert max(order) > 0
    # Fragment numbers follow each other: a new message only starts after a whole one.
    assert all(number in (0, previous + 1) for previous, number in pairwise(order))

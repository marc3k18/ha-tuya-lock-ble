"""Entities, commands and lock reports."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN, LockState
from homeassistant.components.select import DOMAIN as SELECT_DOMAIN, SERVICE_SELECT_OPTION
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_OPTION,
    EVENT_HOMEASSISTANT_STOP,
    SERVICE_LOCK,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    SERVICE_UNLOCK,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.tuya_lock_ble import lock_protocol as lp, protocol as p
from custom_components.tuya_lock_ble.const import CONF_KEEP_CONNECTED, CONF_RELOCK_DELAY
from custom_components.tuya_lock_ble.diagnostics import async_get_config_entry_diagnostics

from .conftest import LOCK_INFO, FakeLock

LOCK = "lock.front_door"
SWITCH = "switch.front_door_always_open"
VOLUME = "select.front_door_beep_volume"
BATTERY = "sensor.front_door_battery"
LAST_UNLOCK = "sensor.front_door_last_unlock"
ALARM = "sensor.front_door_alarm"
CONNECTED = "binary_sensor.front_door_connected"


def _value(dp_id: int, value: int) -> p.DataPoint:
    return p.DataPoint(dp_id, p.DpType.VALUE, value.to_bytes(4, "big"))


async def _idle(hass: HomeAssistant) -> None:
    """Let the idle disconnect run."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=60))
    await hass.async_block_till_done()


async def test_first_read_after_startup(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    assert hass.states.get(BATTERY).state == "80"
    assert hass.states.get(VOLUME).state == "normal"
    assert hass.states.get(SWITCH).state == STATE_OFF
    assert hass.states.get(LOCK).state == LockState.LOCKED
    assert hass.states.get(CONNECTED).state == STATE_ON
    assert hass.states.get(LAST_UNLOCK).state == STATE_UNKNOWN
    device = setup_entry.runtime_data
    assert device.firmware == "1.0"
    assert device.protocol_version == "3.0"
    await _idle(hass)
    assert hass.states.get(CONNECTED).state == STATE_OFF
    fake_lock.disconnect.assert_awaited()


async def test_unavailable_until_heard(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> None:
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == STATE_UNAVAILABLE
    assert hass.states.get(CONNECTED).state == STATE_OFF
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == LockState.LOCKED
    await _idle(hass)
    bluetooth_callbacks["unavailable"](LOCK_INFO)
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == STATE_UNAVAILABLE
    # A new advertisement after the first read does not reconnect.
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done()
    assert hass.states.get(CONNECTED).state == STATE_OFF


async def test_reports_from_the_lock(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock, freezer: FrozenDateTimeFactory
) -> None:
    freezer.tick(10)  # after the status read
    fake_lock.report([_value(lp.DP_UNLOCK_FINGERPRINT, 2)])
    await hass.async_block_till_done()
    assert hass.states.get(LAST_UNLOCK).state == "fingerprint"
    assert hass.states.get(LAST_UNLOCK).attributes["user"] == 2
    assert hass.states.get(LOCK).state == LockState.UNLOCKED
    assert hass.states.get(LOCK).attributes["changed_by"] == "fingerprint #2"
    assert setup_entry.runtime_data.last_unlock_time is not None
    freezer.tick(5)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == LockState.LOCKED

    fake_lock.report(
        [
            p.DataPoint(lp.DP_ALARM, p.DpType.ENUM, b"\x02"),
            p.DataPoint(lp.DP_BEEP_VOLUME, p.DpType.ENUM, b"\x00"),
            _value(lp.DP_BATTERY, 250),
            p.DataPoint(99, p.DpType.STRING, b"ignored"),
        ],
        code=p.Code.RECEIVE_SIGN_DP,
    )
    await hass.async_block_till_done()
    assert hass.states.get(ALARM).state == "low_battery"
    assert hass.states.get(VOLUME).state == "mute"
    assert hass.states.get(BATTERY).state == "80"
    assert fake_lock.replies[-1].code == p.Code.RECEIVE_SIGN_DP
    assert fake_lock.replies[-1].data == b"\x00\x01\x00\x00"

    fake_lock.report([p.DataPoint(lp.DP_ALARM, p.DpType.ENUM, b"\x07")])
    await hass.async_block_till_done()
    assert hass.states.get(ALARM).state == "none"
    await _idle(hass)


async def test_last_unlock_in_the_status_is_not_a_new_unlock(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Every refresh the lock repeats its last unlock with the status: no unlock each time."""
    mock_restore_cache(
        hass, [State(LAST_UNLOCK, "fingerprint", {"user": 100, "time": "2026-12-07T09:05:55+00:00"})]
    )
    fake_lock.status.append(_value(lp.DP_UNLOCK_FINGERPRINT, 100))
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done()
    assert hass.states.get(CONNECTED).state == STATE_ON
    assert hass.states.get(LOCK).state == LockState.LOCKED
    assert hass.states.get(LAST_UNLOCK).attributes["time"] == "2026-12-07T09:05:55+00:00"
    await _idle(hass)

    # The periodic refresh: same record again, still nothing new.
    freezer.tick(timedelta(hours=6))
    mock_config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(CONNECTED).state == STATE_ON
    assert hass.states.get(LOCK).state == LockState.LOCKED
    assert hass.states.get(LAST_UNLOCK).attributes["time"] == "2026-12-07T09:05:55+00:00"
    await _idle(hass)

    # Another user in the status is shown, without a time and without unlocking.
    fake_lock.status[-1] = _value(lp.DP_UNLOCK_FINGERPRINT, 3)
    freezer.tick(timedelta(hours=6))
    mock_config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(LAST_UNLOCK).attributes["user"] == 3
    assert hass.states.get(LAST_UNLOCK).attributes["time"] is None
    assert hass.states.get(LOCK).state == LockState.LOCKED

    # Once the status is read, an untimed record is a real unlock.
    freezer.tick(10)
    fake_lock.report([_value(lp.DP_UNLOCK_FINGERPRINT, 3)])
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == LockState.UNLOCKED
    assert hass.states.get(LAST_UNLOCK).attributes["time"] is not None
    await _idle(hass)


async def test_timed_unlock_record(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock, freezer: FrozenDateTimeFactory
) -> None:
    """A timed record keeps the lock's time, and the same record sent again is ignored."""
    freezer.tick(10)
    when = dt_util.utcnow() - timedelta(minutes=5)
    record = b"\x00" + str(int(when.timestamp() * 1000)).encode() + bytes([12, 2, 4, 0, 0, 0, 7])
    fake_lock.send(p.Code.RECEIVE_TIME_DP, record)
    await hass.async_block_till_done()
    assert hass.states.get(LAST_UNLOCK).attributes["user"] == 7
    assert dt_util.parse_datetime(hass.states.get(LAST_UNLOCK).attributes["time"]) == when.replace(
        microsecond=when.microsecond // 1000 * 1000
    )
    # Five minutes old: the lock relocked long ago.
    assert hass.states.get(LOCK).state == LockState.LOCKED
    seen = setup_entry.runtime_data.last_unlock_time
    freezer.tick(60)
    fake_lock.send(p.Code.RECEIVE_TIME_DP, record)
    await hass.async_block_till_done()
    assert setup_entry.runtime_data.last_unlock_time == seen
    await _idle(hass)


async def test_time_requests_and_bad_frames(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.send(p.Code.TIME_MS, b"")
    fake_lock.send(p.Code.TIME_STRUCT, b"")
    await hass.async_block_till_done()
    codes = [frame.code for frame in fake_lock.replies]
    assert p.Code.TIME_MS in codes
    assert p.Code.TIME_STRUCT in codes
    assert len(next(f for f in fake_lock.replies if f.code == p.Code.TIME_MS).data) == 15
    # Garbage, a report that cannot be decoded and an unknown code are ignored.
    fake_lock.notify(None, bytearray(b"\x00\x05\x00\x05\x00\x00\x00\x00"))
    fake_lock.send(p.Code.RECEIVE_DP, bytes([8, 2, 9, 0]))
    fake_lock.send(0x80FF, b"")
    await hass.async_block_till_done()
    assert hass.states.get(BATTERY).state == "80"
    await _idle(hass)


async def test_unlock_from_home_assistant(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock, freezer: FrozenDateTimeFactory
) -> None:
    await _idle(hass)
    await hass.services.async_call(LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert fake_lock.written_ids() == [lp.DP_REMOTE_SET_KEY, lp.DP_REMOTE_KEY]
    set_key, unlock = fake_lock.written
    assert set_key.raw[0] == 1
    assert set_key.raw[-8:] == unlock.raw[3:11]
    assert hass.states.get(LOCK).state == LockState.UNLOCKED
    assert hass.states.get(LAST_UNLOCK).state == "home_assistant"
    assert hass.states.get(LOCK).attributes["changed_by"] == "home_assistant"
    freezer.tick(5)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == LockState.LOCKED
    await _idle(hass)


async def test_fingerprint_echo_after_remote_unlock(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock, freezer: FrozenDateTimeFactory
) -> None:
    await hass.services.async_call(LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    fake_lock.report([_value(lp.DP_UNLOCK_PHONE_REMOTE, 0)])
    freezer.tick(3)
    fake_lock.report([_value(lp.DP_UNLOCK_FINGERPRINT, 1)])
    await hass.async_block_till_done()
    assert hass.states.get(LAST_UNLOCK).state == "home_assistant"
    # A real fingerprint later is kept.
    freezer.tick(30)
    fake_lock.report([_value(lp.DP_UNLOCK_FINGERPRINT, 1)])
    await hass.async_block_till_done()
    assert hass.states.get(LAST_UNLOCK).state == "fingerprint"
    await _idle(hass)


async def test_lock_from_home_assistant(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert fake_lock.written[-1].raw[0] == lp.ACTION_LOCK
    assert hass.states.get(LOCK).state == LockState.LOCKED
    await _idle(hass)


@pytest.mark.parametrize(
    ("setting", "value", "message"),
    [
        ("remote_result", lp.RemoteResult.PASSWORD_ERROR, "password_error"),
        ("remote_result", 42, "42"),
        ("remote_result", None, "did not confirm"),
        ("write_result", 1, r"refused the command \(1\)"),
        ("answer_writes", False, "no answer"),
    ],
)
async def test_unlock_refused(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    fake_lock: FakeLock,
    setting: str,
    value: object,
    message: str,
) -> None:
    setattr(fake_lock, setting, value)
    with pytest.raises(HomeAssistantError, match=message):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert hass.states.get(LOCK).state == LockState.LOCKED
    await _idle(hass)


async def test_command_when_lock_is_out_of_reach(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    await _idle(hass)
    with (
        patch(
            "custom_components.tuya_lock_ble.device.bluetooth.async_ble_device_from_address",
            return_value=None,
        ),
        pytest.raises(HomeAssistantError, match="lock not found"),
    ):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)


async def test_always_open(hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock) -> None:
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: SWITCH}, blocking=True)
    assert fake_lock.written_ids() == [lp.DP_REMOTE_SET_KEY, lp.DP_REMOTE_KEY, lp.DP_AUTO_LOCK]
    assert fake_lock.written[-1].value is False
    assert hass.states.get(SWITCH).state == STATE_ON
    assert hass.states.get(LOCK).state == LockState.UNLOCKED

    # The lock cancels the mode late after our own unlock: it is turned on again, twice at most.
    for _ in range(3):
        fake_lock.report([lp.bool_point(lp.DP_AUTO_LOCK, True)])
        await asyncio.sleep(0.02)  # it is turned on again in a background task
        await hass.async_block_till_done()
    assert fake_lock.written_ids().count(lp.DP_AUTO_LOCK) == 3
    assert hass.states.get(SWITCH).state == STATE_OFF

    # Locking ends the mode.
    fake_lock.report([lp.bool_point(lp.DP_AUTO_LOCK, False)])
    await hass.async_block_till_done()
    await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert fake_lock.written[-1] == lp.bool_point(lp.DP_AUTO_LOCK, True)
    assert hass.states.get(SWITCH).state == STATE_OFF
    assert hass.states.get(LOCK).state == LockState.LOCKED
    await _idle(hass)


async def test_always_open_cancelled_at_the_door(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock, freezer: FrozenDateTimeFactory
) -> None:
    freezer.tick(10)  # after the status read
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: SWITCH}, blocking=True)
    freezer.tick(2)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    fake_lock.report([_value(lp.DP_UNLOCK_PASSWORD, 1), lp.bool_point(lp.DP_AUTO_LOCK, True)])
    await hass.async_block_till_done()
    assert fake_lock.written_ids().count(lp.DP_AUTO_LOCK) == 1
    assert hass.states.get(SWITCH).state == STATE_OFF
    assert hass.states.get(LOCK).attributes["changed_by"] == "password #1"
    await _idle(hass)


async def test_always_open_guard_expires(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock, freezer: FrozenDateTimeFactory
) -> None:
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: SWITCH}, blocking=True)
    freezer.tick(timedelta(minutes=5))
    fake_lock.report([lp.bool_point(lp.DP_AUTO_LOCK, True)])
    await hass.async_block_till_done()
    assert fake_lock.written_ids().count(lp.DP_AUTO_LOCK) == 1
    await _idle(hass)


async def test_always_open_restore_fails(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: SWITCH}, blocking=True)
    fake_lock.write_result = 1
    fake_lock.report([lp.bool_point(lp.DP_AUTO_LOCK, True)])
    await hass.async_block_till_done()
    assert hass.states.get(SWITCH).state == STATE_OFF
    await _idle(hass)


async def test_switch_off_and_errors(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: SWITCH}, blocking=True)
    assert fake_lock.written == [lp.bool_point(lp.DP_AUTO_LOCK, True)]
    fake_lock.write_result = 1
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: SWITCH}, blocking=True
        )
    await _idle(hass)


async def test_always_open_without_report(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.cancel_passage_after_unlock = False
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: SWITCH}, blocking=True)
    assert hass.states.get(SWITCH).state == STATE_ON
    await _idle(hass)


async def test_beep_volume(hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock) -> None:
    await hass.services.async_call(
        SELECT_DOMAIN, SERVICE_SELECT_OPTION, {ATTR_ENTITY_ID: VOLUME, ATTR_OPTION: "high"}, blocking=True
    )
    assert fake_lock.written == [lp.enum_point(lp.DP_BEEP_VOLUME, 3)]
    assert hass.states.get(VOLUME).state == "high"
    fake_lock.write_result = 1
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            SELECT_DOMAIN, SERVICE_SELECT_OPTION, {ATTR_ENTITY_ID: VOLUME, ATTR_OPTION: "low"}, blocking=True
        )
    await _idle(hass)


async def test_disconnected_by_the_lock(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.is_connected = False
    fake_lock.disconnected_callback(fake_lock)
    await hass.async_block_till_done()
    assert hass.states.get(CONNECTED).state == STATE_OFF


async def test_keep_connected_and_refresh(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> None:
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={CONF_KEEP_CONNECTED: True, CONF_RELOCK_DELAY: 5}
    )
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done()
    await _idle(hass)
    assert hass.states.get(CONNECTED).state == STATE_ON

    # Lost: the next advertisement reconnects.
    fake_lock.is_connected = False
    fake_lock.disconnected_callback(fake_lock)
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done()
    assert hass.states.get(CONNECTED).state == STATE_ON

    # Periodic refresh while connected does nothing, then reads again once disconnected.
    fake_lock.is_connected = False
    fake_lock.disconnected_callback(fake_lock)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=7))
    await hass.async_block_till_done()
    assert hass.states.get(CONNECTED).state == STATE_ON

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert hass.states.get(CONNECTED).state == STATE_OFF


async def test_options_reload_and_unload(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    hass.config_entries.async_update_entry(setup_entry, options={CONF_KEEP_CONNECTED: False})
    await hass.async_block_till_done()
    assert setup_entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(setup_entry.entry_id)
    assert setup_entry.state is ConfigEntryState.NOT_LOADED


async def test_diagnostics(hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock) -> None:
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diagnostics["entry"]["local_key"] == "**REDACTED**"
    assert diagnostics["entry"]["uuid"] == "**REDACTED**"
    assert diagnostics["lock"]["battery"] == 80
    assert diagnostics["lock"]["passage_mode"] is False
    await _idle(hass)


async def test_event_sensors_restored_after_restart(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> None:
    mock_restore_cache(
        hass,
        [
            State(ALARM, "low_battery"),
            State(LAST_UNLOCK, "fingerprint", {"user": 100, "time": "2026-12-07T09:05:55+00:00"}),
        ],
    )
    fake_lock.status[0] = _value(lp.DP_BATTERY, 30)  # low batteries
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done()
    assert hass.states.get(ALARM).state == "low_battery"
    assert hass.states.get(LAST_UNLOCK).state == "fingerprint"
    assert hass.states.get(LAST_UNLOCK).attributes["user"] == 100
    assert hass.states.get(LAST_UNLOCK).attributes["time"] == "2026-12-07T09:05:55+00:00"
    # A new report from the lock wins over the restored value.
    fake_lock.report([p.DataPoint(lp.DP_ALARM, p.DpType.ENUM, b"\x00")])
    await hass.async_block_till_done()
    assert hass.states.get(ALARM).state == "wrong_finger"
    # A wrong finger is a moment: the low battery it hid comes back a minute later.
    await _idle(hass)
    assert hass.states.get(ALARM).state == "low_battery"
    # Two wrong codes in a row: still low battery once they are over.
    fake_lock.report([p.DataPoint(lp.DP_ALARM, p.DpType.ENUM, b"\x01")])
    fake_lock.report([p.DataPoint(lp.DP_ALARM, p.DpType.ENUM, b"\x00")])
    await hass.async_block_till_done()
    assert hass.states.get(ALARM).state == "wrong_finger"
    await _idle(hass)
    assert hass.states.get(ALARM).state == "low_battery"
    # New batteries: low battery is over, and a wrong finger afterwards goes back to none.
    fake_lock.report([_value(lp.DP_BATTERY, 100)])
    await hass.async_block_till_done()
    assert hass.states.get(ALARM).state == "none"
    fake_lock.report([p.DataPoint(lp.DP_ALARM, p.DpType.ENUM, b"\x00")])
    await hass.async_block_till_done()
    await _idle(hass)
    assert hass.states.get(ALARM).state == "none"


async def test_wrong_finger_without_low_battery(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.report([p.DataPoint(lp.DP_ALARM, p.DpType.ENUM, b"\x00")])
    await hass.async_block_till_done()
    assert hass.states.get(ALARM).state == "wrong_finger"
    await _idle(hass)
    assert hass.states.get(ALARM).state == "none"


async def test_late_live_record_still_unlocks(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock, freezer: FrozenDateTimeFactory
) -> None:
    """A live record that arrives a few seconds late (lock time in whole seconds) still shows unlocked."""
    freezer.tick(10)
    when = dt_util.utcnow() - timedelta(seconds=4)
    record = b"\x00" + str(int(when.timestamp() * 1000)).encode() + bytes([12, 2, 4, 0, 0, 0, 7])
    fake_lock.send(p.Code.RECEIVE_TIME_DP, record)
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == LockState.UNLOCKED
    assert hass.states.get(LAST_UNLOCK).attributes["user"] == 7
    freezer.tick(5)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == LockState.LOCKED
    await _idle(hass)


async def test_unknown_values_not_restored(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> None:
    mock_restore_cache(hass, [State(ALARM, "wrong_finger"), State(LAST_UNLOCK, "fingerprint", {"user": "x"})])
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done()
    # No alarm is "none", never unknown; a past wrong finger is not brought back.
    assert hass.states.get(ALARM).state == "none"
    assert hass.states.get(LAST_UNLOCK).attributes["user"] is None
    assert hass.states.get(LAST_UNLOCK).attributes["time"] is None
    await _idle(hass)

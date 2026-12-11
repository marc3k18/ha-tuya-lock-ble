"""Connection stability: stale links, login retry, background recovery and commands sent again."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from unittest.mock import patch

from bleak.exc import BleakError
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN
from homeassistant.components.select import DOMAIN as SELECT_DOMAIN, SERVICE_SELECT_OPTION
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_OPTION,
    SERVICE_LOCK,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    SERVICE_UNLOCK,
    STATE_OFF,
    STATE_ON,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.tuya_lock_ble import diagnostics, lock_protocol as lp
from custom_components.tuya_lock_ble.device import PendingCommand, TuyaLockDevice, TuyaLockError
from custom_components.tuya_lock_ble.diagnostics import async_get_config_entry_diagnostics

from .conftest import LOCK_INFO, FakeLock

LOCK = "lock.front_door"
SWITCH = "switch.front_door_always_open"
VOLUME = "select.front_door_beep_volume"
CONNECTED = "binary_sensor.front_door_connected"


@pytest.fixture
def frozen(freezer: FrozenDateTimeFactory) -> FrozenDateTimeFactory:
    """Freeze time before the lock is set up (list it first), so every timer follows the frozen clock."""
    return freezer


async def _later(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _idle(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Let the idle disconnect run (shorter than the first recovery delay)."""
    await _later(hass, freezer, 21)
    assert hass.states.get(CONNECTED).state == STATE_OFF


async def _idle_real(hass: HomeAssistant) -> None:
    """Idle disconnect without freezing time (login timeouts need a running clock)."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=21))
    await hass.async_block_till_done()


def _remote_actions(fake_lock: FakeLock) -> list[int]:
    return [dp.raw[0] for dp in fake_lock.written if dp.dp_id == lp.DP_REMOTE_KEY]


async def test_stale_link_closed_before_connecting(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    fake_lock.close_stale.assert_awaited_with("DC:23:51:AB:12:34")
    # The first connection makes every attempt of bleak-retry-connector.
    assert "max_attempts" not in fake_lock.connect_kwargs[0]


async def test_stale_link_close_failure_is_ignored(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    await _idle(hass, frozen)
    fake_lock.close_stale.side_effect = BleakError("dbus")
    await hass.services.async_call(LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert _remote_actions(fake_lock) == [lp.ACTION_UNLOCK]


@pytest.mark.parametrize("setting", ["ignore_logins", "ignore_pairs"])
async def test_login_retried_once(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    fake_lock: FakeLock,
    setting: str,
) -> None:
    await _idle_real(hass)
    fake_lock.connect_kwargs.clear()
    setattr(fake_lock, setting, 1)
    await hass.services.async_call(LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert len(fake_lock.connect_kwargs) == 2
    assert _remote_actions(fake_lock) == [lp.ACTION_UNLOCK]
    assert setup_entry.runtime_data.connection_ok is True


async def test_login_unanswered_twice(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    await _idle_real(hass)
    fake_lock.connect_kwargs.clear()
    fake_lock.ignore_pairs = 2
    with pytest.raises(HomeAssistantError, match="no answer to the login"):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert len(fake_lock.connect_kwargs) == 2
    device: TuyaLockDevice = setup_entry.runtime_data
    assert device.connection_ok is False
    assert device.recovery_scheduled
    # An unlock is never sent again later.
    assert device.pending is None


async def test_failed_lock_sent_again(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("out of slots")
    with pytest.raises(HomeAssistantError, match="sent again"):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert device.pending is not None
    assert device.pending.label == "lock"
    diag = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diag["recovery"]["pending_command"] == "lock"
    assert diag["recovery"]["scheduled"] is True
    assert diag["recovery"]["next_delay"] == 15
    assert diag["connection"]["connection_ok"] is False
    assert "out of slots" in diag["connection"]["last_error"]

    # Still failing: one short attempt each time, with a growing delay.
    fake_lock.connect_kwargs.clear()
    await _later(hass, frozen, 15)
    assert len(fake_lock.connect_kwargs) == 1
    assert fake_lock.connect_kwargs[0]["max_attempts"] == 1
    assert device.next_recovery_delay == 30
    assert device.pending is not None

    # It answers again: the lock command goes out and the state is updated.
    fake_lock.connect_error = None
    await _later(hass, frozen, 30)
    assert _remote_actions(fake_lock) == [lp.ACTION_LOCK]
    assert device.pending is None
    assert device.connection_ok is True
    assert not device.recovery_scheduled
    assert hass.states.get(CONNECTED).state == STATE_ON


async def test_backoff_reaches_five_minutes(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("no answer")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert device.pending is None
    for delay in (15, 30, 60, 120, 300, 300):
        assert device.next_recovery_delay == delay
        await _later(hass, frozen, delay)
    assert device.next_recovery_delay == 300
    # The periodic refresh leaves it to the recovery.
    fake_lock.connect_kwargs.clear()
    device.async_refresh()
    await hass.async_block_till_done()
    assert fake_lock.connect_kwargs == []

    # Answers again: a plain connection reads the status, then the link is closed.
    fake_lock.connect_error = None
    await _later(hass, frozen, 300)
    assert device.connection_ok is True
    assert device.next_recovery_delay == 15
    assert _remote_actions(fake_lock) == []
    await _idle(hass, frozen)
    assert hass.states.get(CONNECTED).state == STATE_OFF


async def test_recovery_waits_for_the_lock_to_come_back(
    frozen: FrozenDateTimeFactory,
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("gone")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            SELECT_DOMAIN, SERVICE_SELECT_OPTION, {ATTR_ENTITY_ID: VOLUME, ATTR_OPTION: "low"}, blocking=True
        )
    bluetooth_callbacks["unavailable"](LOCK_INFO)
    await hass.async_block_till_done()
    fake_lock.connect_kwargs.clear()
    await _later(hass, frozen, 15)
    assert fake_lock.connect_kwargs == []
    assert not device.recovery_scheduled
    assert device.pending is not None

    # Back in range: one attempt a few seconds later, and advertisements alone do not reconnect.
    fake_lock.connect_error = None
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done()
    assert fake_lock.connect_kwargs == []
    await _later(hass, frozen, 5)
    assert len(fake_lock.connect_kwargs) == 1
    assert device.beep_volume == "low"
    assert device.pending is None


async def test_pending_too_old_is_dropped(
    frozen: FrozenDateTimeFactory,
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("gone")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    bluetooth_callbacks["unavailable"](LOCK_INFO)
    await _later(hass, frozen, 2 * 3600)
    fake_lock.connect_error = None
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await _later(hass, frozen, 5)
    assert _remote_actions(fake_lock) == []
    assert device.pending is None
    assert device.connection_ok is True


async def test_new_command_cancels_pending(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("busy")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert device.pending is not None
    fake_lock.connect_error = None
    await hass.services.async_call(LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert device.pending is None
    assert not device.recovery_scheduled
    await _later(hass, frozen, 15)
    assert _remote_actions(fake_lock) == [lp.ACTION_UNLOCK]


async def test_always_open_only_turning_off_is_sent_again(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("busy")
    with pytest.raises(HomeAssistantError, match="did not accept"):
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: SWITCH}, blocking=True
        )
    assert device.pending is None
    with pytest.raises(HomeAssistantError, match="sent again"):
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: SWITCH}, blocking=True
        )
    assert device.pending is not None
    assert device.pending.label == "always_open_off"


async def test_refused_command_is_not_sent_again(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    fake_lock.write_result = 1
    with pytest.raises(HomeAssistantError, match="refused"):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert device.pending is None
    assert not device.recovery_scheduled
    assert device.connection_ok is True


async def test_replay_refused_by_the_lock(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("busy")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    fake_lock.connect_error = None
    fake_lock.write_result = 1
    await _later(hass, frozen, 15)
    assert device.pending is None
    assert device.connection_ok is True
    assert not device.recovery_scheduled


async def test_rejected_credentials_stop_recovery(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("busy")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    fake_lock.connect_error = None
    fake_lock.pair_result = 5
    await _later(hass, frozen, 15)
    assert device.pending is None
    assert not device.recovery_scheduled
    assert "rejected the login" in device.last_error


async def test_first_read_failure_starts_recovery(
    frozen: FrozenDateTimeFactory,
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_lock: FakeLock,
    bluetooth_callbacks: dict[str, Callable],
) -> None:
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    fake_lock.connect_error = BleakError("busy")
    bluetooth_callbacks["advertisement"](LOCK_INFO, None)
    await hass.async_block_till_done()
    device: TuyaLockDevice = mock_config_entry.runtime_data
    assert device.connection_ok is False
    assert device.recovery_scheduled
    fake_lock.connect_error = None
    await _later(hass, frozen, 15)
    assert device.battery == 80
    assert device.connection_ok is True


async def test_pending_sent_when_the_lock_answers_otherwise(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("busy")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    fake_lock.connect_error = None
    # Another connection succeeds before the backoff: the waiting command goes out right away.
    device._mark_answering()
    await _later(hass, frozen, 0)
    assert _remote_actions(fake_lock) == [lp.ACTION_LOCK]
    assert device.pending is None


async def test_shutdown_stops_recovery(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("busy")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert await hass.config_entries.async_unload(setup_entry.entry_id)
    assert device.pending is None
    assert not device.recovery_scheduled
    device._schedule_recovery()
    assert not device.recovery_scheduled
    await device._async_recover()


async def test_reachability_in_diagnostics(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    with patch.object(
        diagnostics.bluetooth, "async_address_reachability_diagnostics", return_value="no free slot"
    ):
        diag = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diag["reachability"] == "no free slot"
    with patch.object(
        diagnostics.bluetooth, "async_address_reachability_diagnostics", side_effect=RuntimeError("boom")
    ):
        diag = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diag["reachability"] == "unavailable: boom"
    with patch.object(diagnostics.bluetooth, "async_address_reachability_diagnostics", None):
        diag = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diag["reachability"] is None
    await _idle(hass, frozen)


async def test_no_connection_after_unload(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """An attempt still running when the entry unloads does not open a new connection."""
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    assert await hass.config_entries.async_unload(setup_entry.entry_id)
    fake_lock.connect_kwargs.clear()
    with pytest.raises(TuyaLockError, match="stopping"):
        await device.async_connect()
    assert fake_lock.connect_kwargs == []


async def test_replay_failing_after_a_newer_command_is_dropped(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """A waiting lock command that fails again is not kept once the user sent something newer."""
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("busy")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_LOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    pending = device.pending
    assert pending is not None

    async def replay_while_user_unlocks() -> None:
        device.pending = None  # the user taps unlock while the replay runs
        await pending.run()

    device.pending = type(pending)(pending.label, replay_while_user_unlocks, pending.when)
    await _later(hass, frozen, 15)
    assert device.pending is None


async def test_command_failing_during_recovery_is_scheduled(
    frozen: FrozenDateTimeFactory, hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """A user command that fails while a background attempt runs is sent once that attempt succeeds."""
    device: TuyaLockDevice = setup_entry.runtime_data
    await _idle(hass, frozen)
    fake_lock.connect_error = BleakError("busy")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: LOCK}, blocking=True)
    assert device.connection_ok is False
    assert device.recovery_scheduled

    connect = device.async_connect

    async def connect_while_a_lock_fails() -> None:
        # The user's lock command fails while this background attempt runs.
        device.pending = PendingCommand("lock", lambda: device._async_remote(False), dt_util.utcnow())
        fake_lock.connect_error = None
        await connect()

    with patch.object(device, "async_connect", side_effect=connect_while_a_lock_fails):
        await _later(hass, frozen, 15)
    assert device.connection_ok is True
    assert device.recovery_scheduled
    await _later(hass, frozen, 0)
    assert _remote_actions(fake_lock) == [lp.ACTION_LOCK]
    assert device.pending is None


async def test_recovery_runs_while_connected(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """A connected lock stops advertising: a waiting command is still sent."""
    device: TuyaLockDevice = setup_entry.runtime_data
    device.keep_connected = True
    device._schedule_idle()
    assert device.connected
    device.async_handle_unavailable()
    fake_lock.answer_writes = False
    with pytest.raises(HomeAssistantError, match="sent again"):
        await hass.services.async_call(
            SELECT_DOMAIN, SERVICE_SELECT_OPTION, {ATTR_ENTITY_ID: VOLUME, ATTR_OPTION: "low"}, blocking=True
        )
    assert device.connected
    fake_lock.answer_writes = True
    fake_lock.written.clear()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=16))
    await hass.async_block_till_done()
    assert [dp.dp_id for dp in fake_lock.written] == [lp.DP_BEEP_VOLUME]
    assert device.pending is None
    await device.async_disconnect()

"""The lock refuses its keys: Home Assistant asks for the new ones."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tuya_lock_ble import protocol as p
from custom_components.tuya_lock_ble.const import (
    CONF_DEVICE_ID,
    CONF_LOCAL_KEY,
    CONF_USER_CODE,
    CONF_UUID,
    UNANSWERED_KEY_LIMIT,
)
from custom_components.tuya_lock_ble.device import TuyaLockDevice, TuyaLockLoginTimeout

from .conftest import DEVICE_ID, PRODUCT_ID, SRAND, UUID, FakeLock

NEW_KEY = "ponmlkjihgfedcba"


def _reauth_flows(hass: HomeAssistant) -> list[dict]:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"]["source"] == SOURCE_REAUTH
    ]


async def _refuse(hass: HomeAssistant, entry: MockConfigEntry, fake_lock: FakeLock) -> dict:
    """The lock rejects the login at the periodic refresh."""
    device: TuyaLockDevice = entry.runtime_data
    await device.async_disconnect()
    fake_lock.pair_result = 5
    device.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    (flow,) = _reauth_flows(hass)
    assert flow["step_id"] == "reauth_confirm"
    assert flow["context"]["title_placeholders"] == {"name": "Front door"}
    return flow


def _change_key(fake_lock: FakeLock) -> None:
    fake_lock.pair_result = p.PairResult.OK
    fake_lock.keys = p.keys_for(NEW_KEY)
    fake_lock.session_keys = p.keys_for(NEW_KEY, SRAND)


async def test_refresh_goes_on_after_a_refusal(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """The next refresh tries again, and a lock that answers ends the request for keys."""
    await _refuse(hass, setup_entry, fake_lock)
    device: TuyaLockDevice = setup_entry.runtime_data
    device.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(_reauth_flows(hass)) == 1

    fake_lock.pair_result = p.PairResult.OK
    device.async_refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert device.connected
    assert not _reauth_flows(hass)


async def test_unanswered_logins_ask_for_keys(
    hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock
) -> None:
    """A changed local key looks like a lock that does not answer."""
    device: TuyaLockDevice = setup_entry.runtime_data
    for _ in range(UNANSWERED_KEY_LIMIT - 1):
        device._failed(TuyaLockLoginTimeout("no answer"))
    await hass.async_block_till_done()
    assert not _reauth_flows(hass)
    device._failed(TuyaLockLoginTimeout("no answer"))
    await hass.async_block_till_done()
    assert len(_reauth_flows(hass)) == 1


async def test_reauth_manual(hass: HomeAssistant, setup_entry: MockConfigEntry, fake_lock: FakeLock) -> None:
    flow = await _refuse(hass, setup_entry, fake_lock)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"next_step_id": "manual"})
    assert result["step_id"] == "manual"
    defaults = {str(key): key.default() for key in result["data_schema"].schema if key != CONF_LOCAL_KEY}
    assert defaults == {CONF_DEVICE_ID: DEVICE_ID, CONF_UUID: UUID}

    # A lock does not answer a login made with a wrong key.
    fake_lock.answer_device_info = False
    _change_key(fake_lock)
    keys = {**defaults, CONF_LOCAL_KEY: NEW_KEY}
    old_data = dict(setup_entry.data)
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], keys)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "connect"
    assert result["errors"] == {"base": "invalid_auth"}
    assert dict(setup_entry.data) == old_data
    assert setup_entry.state is ConfigEntryState.LOADED

    fake_lock.answer_device_info = True
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert dict(setup_entry.data) == {**old_data, CONF_LOCAL_KEY: NEW_KEY}
    assert setup_entry.state is ConfigEntryState.LOADED


async def test_reauth_cloud(
    hass: HomeAssistant,
    setup_entry: MockConfigEntry,
    fake_lock: FakeLock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    flow = await _refuse(hass, setup_entry, fake_lock)
    old_device = setup_entry.runtime_data
    _change_key(fake_lock)
    login = MagicMock()
    login.qr_code.return_value = {"success": True, "result": {"qrcode": "token123"}}
    token = dict.fromkeys(("t", "uid", "expire_time", "access_token", "refresh_token", "terminal_id"), "x")
    login.login_result.return_value = (True, {**token, "endpoint": "https://example.invalid"})
    device = SimpleNamespace(
        id="new-id", uuid=UUID, local_key=NEW_KEY, product_id=PRODUCT_ID, product_name="N1", name="Renamed"
    )
    with (
        patch("tuya_sharing.LoginControl", return_value=login),
        patch("tuya_sharing.Manager", return_value=MagicMock(device_map={"x": device})),
    ):
        await hass.config_entries.flow.async_configure(flow["flow_id"], {"next_step_id": "cloud"})
        await hass.config_entries.flow.async_configure(flow["flow_id"], {CONF_USER_CODE: "abc"})
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert setup_entry.data[CONF_LOCAL_KEY] == NEW_KEY
    assert setup_entry.data[CONF_DEVICE_ID] == "new-id"
    assert setup_entry.data[CONF_NAME] == "Front door"
    assert setup_entry.title == "Front door"
    # The lock runs with the new keys.
    assert setup_entry.state is ConfigEntryState.LOADED
    assert setup_entry.runtime_data is not old_device
    await setup_entry.runtime_data.async_connect()
    assert setup_entry.runtime_data.connected
    assert "Detected that" not in caplog.text

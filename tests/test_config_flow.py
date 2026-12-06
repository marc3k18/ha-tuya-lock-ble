"""Config flow and options flow."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_USER
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tuya_lock_ble.const import (
    CONF_DEVICE_ID,
    CONF_KEEP_CONNECTED,
    CONF_LOCAL_KEY,
    CONF_MODEL,
    CONF_PRODUCT_ID,
    CONF_RELOCK_DELAY,
    CONF_USER_CODE,
    CONF_UUID,
    DOMAIN,
)

from .conftest import ADDRESS, DEVICE_ID, LOCAL_KEY, LOCK_INFO, PRODUCT_ID, UUID, FakeLock, make_info

MANUAL = {CONF_DEVICE_ID: DEVICE_ID, CONF_UUID: f" {UUID} ", CONF_LOCAL_KEY: LOCAL_KEY}


@pytest.fixture(autouse=True)
def no_setup():
    """Do not set up the entry created by the flow."""
    with patch("custom_components.tuya_lock_ble.async_setup_entry", return_value=True):
        yield


async def _bluetooth_flow(hass: HomeAssistant) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=LOCK_INFO
    )
    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "keys"
    return result


async def test_bluetooth_manual_keys(hass: HomeAssistant, fake_lock: FakeLock) -> None:
    result = await _bluetooth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "manual"})
    assert result["step_id"] == "manual"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], MANUAL)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Tuya lock 1234"
    assert result["data"] == {
        CONF_ADDRESS: ADDRESS,
        CONF_DEVICE_ID: DEVICE_ID,
        CONF_UUID: UUID,
        CONF_LOCAL_KEY: LOCAL_KEY,
    }
    assert result["result"].unique_id == ADDRESS
    fake_lock.disconnect.assert_awaited()


async def test_bluetooth_not_tuya_and_already_configured(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=make_info(tuya=False)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"
    MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=LOCK_INFO
    )
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("setting", "value", "error"),
    [
        ("answer_device_info", False, "invalid_auth"),
        ("pair_result", 1, "invalid_auth"),
        ("answer_pair", False, "cannot_connect"),
    ],
)
async def test_connect_errors_then_retry(
    hass: HomeAssistant, fake_lock: FakeLock, setting: str, value: object, error: str
) -> None:
    result = await _bluetooth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "manual"})
    setattr(fake_lock, setting, value)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], MANUAL)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "connect"
    assert result["errors"] == {"base": error}
    fake_lock.answer_device_info = fake_lock.answer_pair = True
    fake_lock.pair_result = 0
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_connect_cannot_reach_and_unknown(hass: HomeAssistant, fake_lock: FakeLock) -> None:
    result = await _bluetooth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "manual"})
    with patch(
        "custom_components.tuya_lock_ble.device.bluetooth.async_ble_device_from_address", return_value=None
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], MANUAL)
    assert result["errors"] == {"base": "cannot_connect"}
    with patch(
        "custom_components.tuya_lock_ble.device.TuyaLockDevice.async_connect", side_effect=RuntimeError
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "unknown"}


async def test_user_step(hass: HomeAssistant, fake_lock: FakeLock) -> None:
    other = make_info("11:22:33:44:55:66", tuya=False)
    with patch(
        "custom_components.tuya_lock_ble.config_flow.async_discovered_service_info",
        return_value=[LOCK_INFO, other],
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ADDRESS: ADDRESS})
    assert result["step_id"] == "keys"


async def test_user_step_nothing_found(hass: HomeAssistant) -> None:
    with patch("custom_components.tuya_lock_ble.config_flow.async_discovered_service_info", return_value=[]):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


def _cloud_device(uuid: str = UUID, local_key: str = LOCAL_KEY) -> SimpleNamespace:
    return SimpleNamespace(
        id=DEVICE_ID,
        uuid=uuid,
        local_key=local_key,
        product_id=PRODUCT_ID,
        product_name="N1",
        name="Front door",
    )


@pytest.fixture
def tuya_cloud():
    """Fake tuya_sharing login and device list."""
    login = MagicMock()
    login.qr_code.return_value = {"success": True, "result": {"qrcode": "token123"}}
    login.login_result.return_value = (
        True,
        {
            "t": 1,
            "uid": "u",
            "expire_time": 7200,
            "access_token": "a",
            "refresh_token": "r",
            "terminal_id": "term",
            "endpoint": "https://example.invalid",
        },
    )
    manager = MagicMock()
    manager.device_map = {"x": _cloud_device("other-uuid"), "y": _cloud_device()}
    with (
        patch("tuya_sharing.LoginControl", return_value=login),
        patch("tuya_sharing.Manager", return_value=manager) as manager_class,
    ):
        yield SimpleNamespace(login=login, manager=manager, manager_class=manager_class)


async def test_cloud_keys(hass: HomeAssistant, fake_lock: FakeLock, tuya_cloud: SimpleNamespace) -> None:
    result = await _bluetooth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "cloud"})
    assert result["step_id"] == "cloud"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_USER_CODE: " abc "})
    assert result["step_id"] == "scan"
    tuya_cloud.login.qr_code.assert_called_once()
    assert tuya_cloud.login.qr_code.call_args.args[2] == "abc"

    tuya_cloud.login.login_result.return_value = (False, {})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "scan_not_done"}

    tuya_cloud.login.login_result.return_value = (
        True,
        {
            "t": 1,
            "uid": "u",
            "expire_time": 7200,
            "access_token": "a",
            "refresh_token": "r",
            "terminal_id": "term",
            "endpoint": "https://example.invalid",
        },
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Front door"
    assert result["data"] == {
        CONF_ADDRESS: ADDRESS,
        CONF_DEVICE_ID: DEVICE_ID,
        CONF_UUID: UUID,
        CONF_LOCAL_KEY: LOCAL_KEY,
        CONF_PRODUCT_ID: PRODUCT_ID,
        CONF_MODEL: "N1",
        CONF_NAME: "Front door",
    }
    listener = tuya_cloud.manager_class.call_args.args[5]
    listener.update_token({})


async def test_cloud_errors(hass: HomeAssistant, tuya_cloud: SimpleNamespace) -> None:
    result = await _bluetooth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "cloud"})
    tuya_cloud.login.qr_code.return_value = {"success": False, "msg": "bad code"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_USER_CODE: "abc"})
    assert result["errors"] == {"base": "login_error"}
    tuya_cloud.login.qr_code.return_value = {"success": True, "result": {"qrcode": "token123"}}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_USER_CODE: "abc"})
    tuya_cloud.manager.device_map = {"x": _cloud_device("other-uuid")}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "lock_not_in_account"}


async def test_options(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=ADDRESS)
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_KEEP_CONNECTED: True, CONF_RELOCK_DELAY: 5}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_KEEP_CONNECTED: True, CONF_RELOCK_DELAY: 5}

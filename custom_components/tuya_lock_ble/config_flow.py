"""Config flow: Bluetooth discovery, then the lock keys from the Tuya cloud (QR code) or typed by hand."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from homeassistant.components.bluetooth import BluetoothServiceInfoBleak, async_discovered_service_info
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    QrCodeSelector,
    QrCodeSelectorConfig,
    QrErrorCorrectionLevel,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import probatio

from .const import (
    CONF_DEVICE_ID,
    CONF_KEEP_CONNECTED,
    CONF_LOCAL_KEY,
    CONF_MODEL,
    CONF_PRODUCT_ID,
    CONF_RELOCK_DELAY,
    CONF_USER_CODE,
    CONF_UUID,
    DEFAULT_KEEP_CONNECTED,
    DEFAULT_RELOCK_DELAY,
    DOMAIN,
    TUYA_CLIENT_ID,
    TUYA_SCHEMA,
)
from .device import TuyaLockAuthError, TuyaLockDevice, TuyaLockError
from .protocol import advertised_uuid, is_tuya_advertisement

_LOGGER = logging.getLogger(__name__)

SECRET = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _is_tuya(info: BluetoothServiceInfoBleak) -> bool:
    return info.connectable and is_tuya_advertisement(info.service_data, info.manufacturer_data)


def _title(info: BluetoothServiceInfoBleak) -> str:
    return f"Tuya lock {info.address[-5:].replace(':', '')}"


class TuyaLockConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add a Tuya Bluetooth lock."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._info: BluetoothServiceInfoBleak | None = None
        self._discovered: dict[str, BluetoothServiceInfoBleak] = {}
        self._user_code: str | None = None
        self._qr_token: str | None = None
        self._keys: dict[str, str] | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> TuyaLockOptionsFlow:
        """Options: connection mode and relock delay."""
        return TuyaLockOptionsFlow()

    # ------------------------------------------------------------ pick the lock

    async def async_step_bluetooth(self, discovery_info: BluetoothServiceInfoBleak) -> ConfigFlowResult:
        """A Tuya Bluetooth device was discovered."""
        if not _is_tuya(discovery_info):
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(discovery_info.address.upper())
        self._abort_if_unique_id_configured()
        self._info = discovery_info
        self.context["title_placeholders"] = {"name": _title(discovery_info)}
        return await self.async_step_keys()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a nearby Tuya Bluetooth device."""
        if user_input is not None:
            self._info = self._discovered[user_input[CONF_ADDRESS]]
            await self.async_set_unique_id(self._info.address.upper(), raise_on_progress=False)
            self._abort_if_unique_id_configured()
            return await self.async_step_keys()
        current = self._async_current_ids(include_ignore=False)
        for info in async_discovered_service_info(self.hass):
            if info.address.upper() not in current and _is_tuya(info):
                self._discovered[info.address.upper()] = info
        if not self._discovered:
            return self.async_abort(reason="no_devices_found")
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ADDRESS): probatio.In(
                        {
                            address: f"{info.name or 'Tuya'} ({address}, {info.rssi} dBm)"
                            for address, info in self._discovered.items()
                        }
                    )
                }
            ),
        )

    async def async_step_keys(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose how to get the lock keys."""
        return self.async_show_menu(step_id="keys", menu_options=["cloud", "manual"])

    # ------------------------------------------------------------ the lock refused its keys

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The keys no longer work, for example after the lock was added again in the app."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose how to get the new keys."""
        return self.async_show_menu(step_id="reauth_confirm", menu_options=["cloud", "manual"])

    async def _async_connect_reauth(self, keys: dict[str, str]) -> ConfigFlowResult:
        """Log in once with the new keys, then store them."""
        entry = self._get_reauth_entry()
        # The lock accepts one connection at a time: stop using it with the old keys first.
        if entry.state is ConfigEntryState.LOADED:
            await self.hass.config_entries.async_unload(entry.entry_id)
        try:
            errors = await self._async_check_keys(entry.data[CONF_ADDRESS], keys)
            if errors:
                return self.async_show_form(step_id="connect", data_schema=probatio.Schema({}), errors=errors)
            # Keep the name the lock already has.
            new = {key: value for key, value in keys.items() if key != CONF_NAME}
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, **new})
            return self.async_abort(reason="reauth_successful")
        finally:
            # Not a reload: Home Assistant ends this flow on a reload.
            if entry.state is ConfigEntryState.NOT_LOADED:
                await self.hass.config_entries.async_setup(entry.entry_id)

    # ------------------------------------------------------------ keys from the cloud

    async def async_step_cloud(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the Smart Life user code and show the QR code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            from tuya_sharing import LoginControl  # noqa: PLC0415 (heavy, only for this step)

            self._user_code = user_input[CONF_USER_CODE].strip()
            response = await self.hass.async_add_executor_job(
                LoginControl().qr_code, TUYA_CLIENT_ID, TUYA_SCHEMA, self._user_code
            )
            if response.get("success"):
                self._qr_token = response["result"]["qrcode"]
                return await self.async_step_scan()
            _LOGGER.debug("QR code request failed: %s", response.get("msg"))
            errors["base"] = "login_error"
        return self.async_show_form(
            step_id="cloud",
            data_schema=probatio.Schema({probatio.Required(CONF_USER_CODE): str}),
            errors=errors,
        )

    async def async_step_scan(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Wait for the QR code scan, then read the lock keys."""
        errors: dict[str, str] = {}
        if user_input is not None:
            keys, error = await self._async_cloud_keys()
            if keys is not None:
                self._keys = keys
                return await self.async_step_connect()
            errors["base"] = error
        return self.async_show_form(
            step_id="scan",
            data_schema=probatio.Schema(
                {
                    probatio.Optional("qr"): QrCodeSelector(
                        QrCodeSelectorConfig(
                            data=f"tuyaSmart--qrLogin?token={self._qr_token}",
                            scale=5,
                            error_correction_level=QrErrorCorrectionLevel.QUARTILE,
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def _async_cloud_keys(self) -> tuple[dict[str, str] | None, str]:
        from tuya_sharing import LoginControl, Manager, SharingTokenListener  # noqa: PLC0415

        class _Tokens(SharingTokenListener):  # type: ignore[misc]  # the SDK has no type hints
            def update_token(self, token_info: dict[str, Any]) -> None:
                """Tokens are used once, nothing to store."""

        assert self._user_code is not None and self._qr_token is not None
        ok, info = await self.hass.async_add_executor_job(
            LoginControl().login_result, self._qr_token, TUYA_CLIENT_ID, self._user_code
        )
        if not ok:
            return None, "scan_not_done"
        token = {key: info[key] for key in ("t", "uid", "expire_time", "access_token", "refresh_token")}
        manager = Manager(
            TUYA_CLIENT_ID, self._user_code, info["terminal_id"], info["endpoint"], token, _Tokens()
        )
        await self.hass.async_add_executor_job(manager.update_device_cache)
        if self.source == SOURCE_REAUTH:
            wanted = self._get_reauth_entry().data[CONF_UUID]
        else:
            assert self._info is not None
            wanted = advertised_uuid(self._info.service_data, self._info.manufacturer_data)
        for device in manager.device_map.values():
            if wanted and device.uuid == wanted and getattr(device, "local_key", ""):
                return {
                    CONF_DEVICE_ID: device.id,
                    CONF_UUID: device.uuid,
                    CONF_LOCAL_KEY: device.local_key,
                    CONF_PRODUCT_ID: device.product_id,
                    CONF_MODEL: device.product_name,
                    CONF_NAME: device.name,
                }, ""
        return None, "lock_not_in_account"

    # ------------------------------------------------------------ keys typed by hand

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Type the device ID, UUID and local key."""
        if user_input is not None:
            self._keys = {key: str(value).strip() for key, value in user_input.items()}
            return await self.async_step_connect()
        known = self._get_reauth_entry().data if self.source == SOURCE_REAUTH else {}
        device_id = known.get(CONF_DEVICE_ID, probatio.UNDEFINED)
        uuid = known.get(CONF_UUID, probatio.UNDEFINED)
        return self.async_show_form(
            step_id="manual",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_DEVICE_ID, default=device_id): str,
                    probatio.Required(CONF_UUID, default=uuid): str,
                    probatio.Required(CONF_LOCAL_KEY): SECRET,
                }
            ),
        )

    # ------------------------------------------------------------ check and create

    async def async_step_connect(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Log in once with the keys, then create the entry. Retry on demand."""
        assert self._keys is not None
        keys = self._keys
        if self.source == SOURCE_REAUTH:
            return await self._async_connect_reauth(keys)
        assert self._info is not None
        address = self._info.address.upper()
        errors = await self._async_check_keys(address, keys)
        if not errors:
            title = keys.get(CONF_NAME) or _title(self._info)
            return self.async_create_entry(title=title, data={CONF_ADDRESS: address, **keys})
        return self.async_show_form(step_id="connect", data_schema=probatio.Schema({}), errors=errors)

    async def _async_check_keys(self, address: str, keys: dict[str, str]) -> dict[str, str]:
        """Log in once. Return the form errors, empty when the keys work."""
        device = TuyaLockDevice(
            self.hass, address, keys[CONF_DEVICE_ID], keys[CONF_UUID], keys[CONF_LOCAL_KEY]
        )
        try:
            await device.async_verify()
        except TuyaLockAuthError:
            return {"base": "invalid_auth"}
        except TuyaLockError:
            return {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error")
            return {"base": "unknown"}
        return {}


class TuyaLockOptionsFlow(OptionsFlow):
    """Connection mode and relock delay."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        options = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_KEEP_CONNECTED, default=options.get(CONF_KEEP_CONNECTED, DEFAULT_KEEP_CONNECTED)
                    ): bool,
                    probatio.Required(
                        CONF_RELOCK_DELAY, default=options.get(CONF_RELOCK_DELAY, DEFAULT_RELOCK_DELAY)
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1, max=120, step=1, unit_of_measurement="s", mode=NumberSelectorMode.BOX
                        )
                    ),
                }
            ),
        )

"""Base entity for Tuya Lock Bluetooth."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import CONF_MODEL, CONF_PRODUCT_ID, DOMAIN, MANUFACTURER
from .device import TuyaLockDevice, TuyaLockError


def command_error(device: TuyaLockDevice, err: TuyaLockError) -> HomeAssistantError:
    """Error shown to the user. Says so when the command will be sent again once the lock answers."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="command_pending" if device.pending is not None else "command_failed",
        translation_placeholders={"error": str(err)},
    )


class TuyaLockEntity(Entity):
    """Entity bound to one lock and refreshed by its listeners."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, device: TuyaLockDevice, entry: ConfigEntry, key: str) -> None:
        """Initialize the entity and its device."""
        self._device = device
        self._attr_unique_id = f"{device.address}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.address)},
            connections={(CONNECTION_BLUETOOTH, device.address)},
            manufacturer=MANUFACTURER,
            model=entry.data.get(CONF_MODEL),
            model_id=entry.data.get(CONF_PRODUCT_ID),
            name=entry.data.get(CONF_NAME) or entry.title,
            sw_version=device.firmware,
        )

    @property
    def available(self) -> bool:
        """Available while the lock is heard or connected."""
        return self._device.available

    async def async_added_to_hass(self) -> None:
        """Follow updates from the lock."""
        await super().async_added_to_hass()
        self.async_on_remove(self._device.async_add_listener(self.async_write_ha_state))

"""Connection binary sensor."""

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TuyaLockConfigEntry
from .entity import TuyaLockEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: TuyaLockConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the connection sensor."""
    async_add_entities([TuyaLockConnected(entry.runtime_data, entry, "connected")])


class TuyaLockConnected(TuyaLockEntity, BinarySensorEntity):
    """On while Home Assistant holds a logged in connection to the lock."""

    _attr_translation_key = "connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        """Always available: off means not connected."""
        return True

    @property
    def is_on(self) -> bool:
        """True while connected."""
        return self._device.connected

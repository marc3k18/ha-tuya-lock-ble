"""Beep volume select."""

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TuyaLockConfigEntry
from .const import DOMAIN
from .device import TuyaLockError
from .entity import TuyaLockEntity
from .lock_protocol import BEEP_VOLUMES

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: TuyaLockConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the beep volume select."""
    async_add_entities([TuyaLockBeepVolume(entry.runtime_data, entry, "beep_volume")])


class TuyaLockBeepVolume(TuyaLockEntity, SelectEntity):
    """Keypad beep volume."""

    _attr_translation_key = "beep_volume"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = BEEP_VOLUMES

    @property
    def current_option(self) -> str | None:
        """Current volume, as last reported by the lock."""
        return self._device.beep_volume

    async def async_select_option(self, option: str) -> None:
        """Change the volume."""
        try:
            await self._device.async_set_beep_volume(option)
        except TuyaLockError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

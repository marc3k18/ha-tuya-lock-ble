"""Always open (passage mode) switch."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TuyaLockConfigEntry
from .const import DOMAIN
from .device import TuyaLockError
from .entity import TuyaLockEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: TuyaLockConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the always open switch."""
    async_add_entities([TuyaLockPassageMode(entry.runtime_data, entry, "passage_mode")])


class TuyaLockPassageMode(TuyaLockEntity, SwitchEntity):
    """Keep the door open until turned off or until someone unlocks with a finger or code."""

    _attr_translation_key = "passage_mode"

    @property
    def is_on(self) -> bool | None:
        """Current mode, as last reported by the lock."""
        return self._device.passage_mode

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Unlock and keep the door open."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Lock again after the next use."""
        await self._async_set(False)

    async def _async_set(self, enabled: bool) -> None:
        try:
            await self._device.async_set_passage_mode(enabled)
        except TuyaLockError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

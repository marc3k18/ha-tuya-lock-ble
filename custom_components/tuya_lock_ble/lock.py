"""Lock entity."""

from collections.abc import Coroutine
from typing import Any

from homeassistant.components.lock import LockEntity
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
    """Add the lock entity."""
    async_add_entities([TuyaLock(entry.runtime_data, entry, "lock")])


class TuyaLock(TuyaLockEntity, LockEntity):
    """The door lock. The state is assumed: the lock locks itself again after an unlock."""

    _attr_name = None
    _attr_assumed_state = True

    @property
    def is_locked(self) -> bool:
        """Locked unless an unlock happened less than the relock delay ago."""
        return self._device.is_locked

    @property
    def changed_by(self) -> str | None:
        """How the last unlock happened, with the user number when known."""
        method = self._device.last_unlock_method
        if method is None:
            return None
        user = self._device.last_unlock_user
        return method if user is None else f"{method} #{user}"

    async def async_unlock(self, **kwargs: Any) -> None:
        """Unlock with a one time code."""
        await self._async_run(self._device.async_remote(unlock=True))

    async def async_lock(self, **kwargs: Any) -> None:
        """End the always open mode, or lock with a one time code."""
        if self._device.passage_mode:
            await self._async_run(self._device.async_set_passage_mode(False))
        else:
            await self._async_run(self._device.async_remote(unlock=False))

    async def _async_run(self, command: Coroutine[Any, Any, None]) -> None:
        try:
            await command
        except TuyaLockError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

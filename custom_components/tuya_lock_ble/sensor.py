"""Sensors: battery, last unlock, alarm and signal."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, SIGNAL_STRENGTH_DECIBELS_MILLIWATT, EntityCategory
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import TuyaLockConfigEntry
from .const import ALARM_NONE, LAST_UNLOCK_HOME_ASSISTANT
from .device import TuyaLockDevice
from .entity import TuyaLockEntity
from .lock_protocol import ALARM_LOW_BATTERY, ALARMS, UNLOCK_METHODS

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class TuyaLockSensorDescription(SensorEntityDescription):
    """Sensor reading one value of the lock."""

    value: Callable[[TuyaLockDevice], Any]
    attributes: Callable[[TuyaLockDevice], dict[str, Any]] | None = None
    # The lock reports this value only when it changes (an event, not in the status):
    # put the last known value back after a restart.
    restore: Callable[[TuyaLockDevice, State], None] | None = None


def _last_unlock_attributes(device: TuyaLockDevice) -> dict[str, Any]:
    time: datetime | None = device.last_unlock_time
    return {"user": device.last_unlock_user, "time": time.isoformat() if time else None}


def _restore_last_unlock(device: TuyaLockDevice, state: State) -> None:
    if device.last_unlock_method is not None or state.state not in [
        *UNLOCK_METHODS.values(),
        LAST_UNLOCK_HOME_ASSISTANT,
    ]:
        return
    device.last_unlock_method = state.state
    user = state.attributes.get("user")
    device.last_unlock_user = user if isinstance(user, int) else None
    time = state.attributes.get("time")
    device.last_unlock_time = dt_util.parse_datetime(time) if isinstance(time, str) else None


def _restore_alarm(device: TuyaLockDevice, state: State) -> None:
    # Only low battery lasts; a wrong finger or code was a moment.
    if device.alarm is None and state.state == ALARM_LOW_BATTERY:
        device.alarm = state.state


SENSORS = (
    TuyaLockSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda device: device.battery,
    ),
    TuyaLockSensorDescription(
        key="last_unlock",
        translation_key="last_unlock",
        device_class=SensorDeviceClass.ENUM,
        options=[*UNLOCK_METHODS.values(), LAST_UNLOCK_HOME_ASSISTANT],
        value=lambda device: device.last_unlock_method,
        attributes=_last_unlock_attributes,
        restore=_restore_last_unlock,
    ),
    TuyaLockSensorDescription(
        key="alarm",
        translation_key="alarm",
        device_class=SensorDeviceClass.ENUM,
        options=[ALARM_NONE, *ALARMS],
        value=lambda device: device.alarm if device.alarm in ALARMS else ALARM_NONE,
        restore=_restore_alarm,
    ),
    TuyaLockSensorDescription(
        key="signal",
        translation_key="signal",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda device: device.rssi,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: TuyaLockConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sensors."""
    async_add_entities(TuyaLockSensor(entry.runtime_data, entry, description) for description in SENSORS)


class TuyaLockSensor(TuyaLockEntity, RestoreSensor):
    """One sensor of the lock."""

    entity_description: TuyaLockSensorDescription

    def __init__(
        self, device: TuyaLockDevice, entry: TuyaLockConfigEntry, description: TuyaLockSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(device, entry, description.key)
        self.entity_description = description

    async def async_added_to_hass(self) -> None:
        """Put back the last value of event sensors (the lock does not repeat them)."""
        await super().async_added_to_hass()
        restore = self.entity_description.restore
        if restore is not None and (state := await self.async_get_last_state()) is not None:
            restore(self._device, state)

    @property
    def native_value(self) -> Any:
        """Current value."""
        return self.entity_description.value(self._device)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Extra attributes, for the last unlock."""
        if self.entity_description.attributes is None:
            return None
        return self.entity_description.attributes(self._device)

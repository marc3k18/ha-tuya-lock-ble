"""Diagnostics, with the credentials redacted."""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import TuyaLockConfigEntry
from .const import CONF_DEVICE_ID, CONF_LOCAL_KEY, CONF_UUID

TO_REDACT = {CONF_LOCAL_KEY, CONF_UUID, CONF_DEVICE_ID}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: TuyaLockConfigEntry
) -> dict[str, Any]:
    """Return the entry and the lock state."""
    device = entry.runtime_data
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "options": dict(entry.options),
        "lock": {
            "connected": device.connected,
            "seen": device.seen,
            "rssi": device.rssi,
            "firmware": device.firmware,
            "protocol_version": device.protocol_version,
            "battery": device.battery,
            "alarm": device.alarm,
            "beep_volume": device.beep_volume,
            "auto_lock": device.auto_lock,
            "passage_mode": device.passage_mode,
            "last_unlock_method": device.last_unlock_method,
            "last_unlock_user": device.last_unlock_user,
            "is_locked": device.is_locked,
        },
    }

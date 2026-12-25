"""Tuya Lock Bluetooth: local control of Tuya door locks."""

from datetime import datetime, timedelta

from homeassistant.components import bluetooth
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    CONF_DEVICE_ID,
    CONF_KEEP_CONNECTED,
    CONF_LOCAL_KEY,
    CONF_RELOCK_DELAY,
    CONF_UUID,
    DEFAULT_KEEP_CONNECTED,
    DEFAULT_RELOCK_DELAY,
    REFRESH_INTERVAL,
)
from .device import TuyaLockDevice

PLATFORMS = [Platform.BINARY_SENSOR, Platform.LOCK, Platform.SELECT, Platform.SENSOR, Platform.SWITCH]

type TuyaLockConfigEntry = ConfigEntry[TuyaLockDevice]


async def async_setup_entry(hass: HomeAssistant, entry: TuyaLockConfigEntry) -> bool:
    """Set up one lock. The lock may be asleep: entities stay unavailable until it is heard."""
    device = TuyaLockDevice(
        hass,
        entry.data[CONF_ADDRESS],
        entry.data[CONF_DEVICE_ID],
        entry.data[CONF_UUID],
        entry.data[CONF_LOCAL_KEY],
        keep_connected=entry.options.get(CONF_KEEP_CONNECTED, DEFAULT_KEEP_CONNECTED),
        relock_delay=entry.options.get(CONF_RELOCK_DELAY, DEFAULT_RELOCK_DELAY),
    )
    entry.runtime_data = device

    @callback
    def _async_keys_checked(accepted: bool) -> None:
        if not accepted:
            entry.async_start_reauth(hass)
            return
        # The keys work after all: stop asking for new ones.
        for flow in list(entry.async_get_active_flows(hass, {SOURCE_REAUTH})):
            hass.config_entries.flow.async_abort(flow["flow_id"])

    device.on_keys_checked = _async_keys_checked

    @callback
    def _async_advertisement(
        info: bluetooth.BluetoothServiceInfoBleak, _change: bluetooth.BluetoothChange
    ) -> None:
        device.async_handle_advertisement(info)

    @callback
    def _async_unavailable(_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        device.async_handle_unavailable()

    @callback
    def _async_tick(_now: datetime) -> None:
        device.async_refresh()

    async def _async_stop(_event: Event) -> None:
        await device.async_shutdown()

    entry.async_on_unload(
        bluetooth.async_register_callback(
            hass,
            _async_advertisement,
            bluetooth.BluetoothCallbackMatcher(address=device.address, connectable=True),
            bluetooth.BluetoothScanningMode.ACTIVE,
        )
    )
    entry.async_on_unload(
        bluetooth.async_track_unavailable(hass, _async_unavailable, device.address, connectable=True)
    )
    entry.async_on_unload(async_track_time_interval(hass, _async_tick, timedelta(seconds=REFRESH_INTERVAL)))
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop))
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_updated(hass: HomeAssistant, entry: TuyaLockConfigEntry) -> None:
    """Apply new options by reloading the entry."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: TuyaLockConfigEntry) -> bool:
    """Unload the lock and close its connection."""
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.async_shutdown()
    return unloaded

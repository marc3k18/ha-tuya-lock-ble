"""Bluetooth connection to one Tuya lock: login, commands and reports."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any

from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    close_stale_connections_by_address,
    establish_connection,
)
from homeassistant.components import bluetooth
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from . import lock_protocol as lp, protocol as p
from .const import (
    ALARM_CLEAR_DELAY,
    BATTERY_REPLACED,
    DOMAIN,
    IDLE_DISCONNECT,
    LAST_UNLOCK_HOME_ASSISTANT,
    LIVE_RECORD_WINDOW,
    LOGIN_RETRY_DELAY,
    PASSAGE_GUARD,
    PASSAGE_MAX_RETRIES,
    PASSAGE_SETTLE_DELAY,
    PASSAGE_SETTLE_TIMEOUT,
    PENDING_MAX_AGE,
    RECOVERY_CONNECT_ATTEMPTS,
    RECOVERY_DELAYS,
    RECOVERY_ON_RETURN,
    REMOTE_ECHO_WINDOW,
    REMOTE_TIMEOUT,
    RESPONSE_TIMEOUT,
    STATUS_WINDOW,
    UNANSWERED_KEY_LIMIT,
)

_LOGGER = logging.getLogger(__name__)


class TuyaLockError(Exception):
    """The lock could not be reached or refused a command."""


class TuyaLockAuthError(TuyaLockError):
    """The lock rejected the credentials."""


class TuyaLockNoAnswer(TuyaLockError):
    """The lock accepted the connection but did not answer the login."""


class TuyaLockLoginTimeout(TuyaLockAuthError, TuyaLockNoAnswer):
    """No answer to the login key: a wrong local key, or a lock that ignored the login."""


class TuyaLockRefused(TuyaLockError):
    """The lock answered and refused the command: sending it again would not help."""


def _adapter_lock(hass: HomeAssistant) -> asyncio.Lock:
    """One connection attempt at a time across locks, so they do not crowd the adapter."""
    domain_data: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    lock: asyncio.Lock = domain_data.setdefault("connect_lock", asyncio.Lock())
    return lock


@dataclass(frozen=True)
class PendingCommand:
    """A command that failed because the lock did not answer. Sent again once it answers."""

    label: str
    run: Callable[[], Awaitable[None]]
    when: datetime


class TuyaLockDevice:
    """One lock. Keeps the state reported by the lock and sends commands."""

    def __init__(  # noqa: PLR0915 (one field per piece of lock state)
        self,
        hass: HomeAssistant,
        address: str,
        device_id: str,
        uuid: str,
        local_key: str,
        *,
        keep_connected: bool = True,
        relock_delay: float = 3,
    ) -> None:
        """Initialize the lock."""
        self.hass = hass
        self.address = address.upper()
        self._device_id = device_id
        self._uuid = uuid
        self._local_key = local_key
        self.keep_connected = keep_connected
        self.relock_delay = relock_delay

        self.battery: int | None = None
        self.alarm: str | None = None
        self.beep_volume: str | None = None
        self.auto_lock: bool | None = None
        self.last_unlock_method: str | None = None
        self.last_unlock_user: int | None = None
        self.last_unlock_time: datetime | None = None
        self.rssi: int | None = None
        self.firmware: str | None = None
        self.protocol_version: str | None = None
        self.seen = False
        self._unlocked_until: datetime | None = None

        self._client: BleakClientWithServiceCache | None = None
        self._write_char: str | None = None
        self._version = 3
        self._keys = p.keys_for(local_key)
        self._sn = 1
        self._reassembler = p.Reassembler()
        self._pending: dict[int, asyncio.Future[p.Frame]] = {}
        self._remote_reply: asyncio.Future[lp.RemoteReply] | None = None
        self._auto_lock_reported = asyncio.Event()
        self._passage_guard_until: datetime | None = None
        self._passage_retries = 0
        # Changes on every request to lock, open or end the always open mode: older work stops.
        self._passage_request = 0
        self._passage_starting = False
        self._last_record: datetime | None = None
        self._remote_unlocked_at: datetime | None = None
        self._status_until: datetime | None = None
        self._connect_lock = asyncio.Lock()
        self._command_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._command_running = False
        self._unencrypted_logged = False
        self._listeners: list[Callable[[], None]] = []
        self._cancel_idle: CALLBACK_TYPE | None = None
        self._cancel_relock: CALLBACK_TYPE | None = None
        self._cancel_alarm: CALLBACK_TYPE | None = None
        self._cancel_status: CALLBACK_TYPE | None = None
        self._status_read = False
        self._low_battery = False
        self._connect_task: asyncio.Task[None] | None = None
        self._closing = False

        # Recovery of a lock that stopped answering while it still advertises.
        self.connection_ok: bool | None = None
        self.last_error: str | None = None
        self.last_error_time: datetime | None = None
        self.pending: PendingCommand | None = None
        self._recovery_step = 0
        self._cancel_recovery: CALLBACK_TYPE | None = None
        self._recovering = False
        self._closed = False
        # Called with False when the lock refuses the keys (so the user can give the new
        # ones), and with True when it answers again.
        self.on_keys_checked: Callable[[bool], None] | None = None
        self._unanswered_keys = 0

    # ------------------------------------------------------------ state

    @property
    def connected(self) -> bool:
        """True while a logged in connection is open."""
        return self._client is not None and self._client.is_connected

    @property
    def available(self) -> bool:
        """True when the lock was heard recently or is connected."""
        return self.connected or self.seen

    @property
    def passage_mode(self) -> bool | None:
        """Always open mode. The lock reports it as automatic lock turned off.

        Any verified unlock (finger, code, remote) turns it off again on the lock.
        """
        return None if self.auto_lock is None else not self.auto_lock

    @property
    def is_locked(self) -> bool | None:
        """Unlocked in always open mode, and for ``relock_delay`` seconds after an unlock.

        None until the lock said whether the always open mode is on: the door may be open.
        """
        if self.passage_mode:
            return False
        if self._unlocked_until is not None and dt_util.utcnow() < self._unlocked_until:
            return False
        return True if self._status_read else None

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` on every change. Return a function that removes it."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    # ------------------------------------------------------------ Bluetooth events

    @callback
    def async_handle_advertisement(self, info: bluetooth.BluetoothServiceInfoBleak) -> None:
        """The lock advertises: it is free (no phone connected) and in range."""
        returned = not self.seen
        changed = returned or self.rssi != info.rssi
        self.seen = True
        self.rssi = info.rssi
        if self.connection_ok is False or self.pending is not None:
            # The lock failed: the recovery schedule reconnects, not every advertisement.
            if returned and not self._recovering:
                # Back in range: try again soon instead of waiting for the backoff.
                _LOGGER.debug("%s: advertising again, recovery in %s s", self.address, RECOVERY_ON_RETURN)
                self._recovery_step = 0
                self._schedule_recovery(RECOVERY_ON_RETURN)
        else:
            first_read = self.battery is None and self.auto_lock is None
            if (self.keep_connected or first_read) and not self.connected and not self._connecting:
                self._start_connect()
        if changed:
            self._notify()

    @callback
    def async_handle_unavailable(self) -> None:
        """The lock was not heard for a while."""
        self.seen = False
        self._notify()

    @property
    def _connecting(self) -> bool:
        return self._connect_task is not None and not self._connect_task.done()

    @callback
    def _start_connect(self) -> None:
        self._connect_task = self.hass.async_create_background_task(
            self._async_connect_quietly(), f"tuya_lock_ble connect {self.address}"
        )

    async def _async_connect_quietly(self) -> None:
        try:
            await self.async_connect()
        except TuyaLockError as err:
            _LOGGER.debug("%s: connection failed: %s", self.address, err)
            self._failed(err)
        else:
            self._mark_answering()

    @callback
    def async_refresh(self) -> None:
        """Periodic refresh: connect long enough to read the status."""
        if self.connection_ok is False and (self.recovery_scheduled or self._recovering):
            return  # the recovery schedule is already trying
        if not self.connected and not self._connecting:
            self._start_connect()

    # ------------------------------------------------------------ connection

    async def async_connect(self) -> None:
        """Connect, log in and ask for the status."""
        async with self._connect_lock:
            if self._closed:
                raise TuyaLockError("the integration is stopping")
            if self.connected:
                return
            self._closing = False
            try:
                await self._async_open()
            except TuyaLockNoAnswer as err:
                # Some locks ignore a login now and then; a fresh connection gets an answer.
                _LOGGER.debug("%s: %s, connecting once more", self.address, err)
                await asyncio.sleep(LOGIN_RETRY_DELAY)
                await self._async_open()
        self._schedule_idle()
        self._notify()

    async def _async_open(self) -> None:
        """One connection and login. The client is dropped if the login fails."""
        ble_device = bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
        if ble_device is None:
            raise TuyaLockError("lock not found, close the phone app and touch the keypad")
        # Background attempts stay short so they never hold the adapter for long.
        attempts: dict[str, Any] = {"max_attempts": RECOVERY_CONNECT_ATTEMPTS} if self._recovering else {}
        async with _adapter_lock(self.hass):
            # The adapter sometimes keeps a dead link to the lock, which then refuses new connections.
            try:
                await close_stale_connections_by_address(self.address)
            except Exception:
                _LOGGER.debug("%s: could not close stale connections", self.address, exc_info=True)
            # No timeout around this call: each attempt has its own, and the next ones must run.
            try:
                client = await establish_connection(
                    BleakClientWithServiceCache,
                    ble_device,
                    self.address,
                    self._on_disconnect,
                    ble_device_callback=lambda: (
                        bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
                        or ble_device
                    ),
                    **attempts,
                )
            except (BleakError, TimeoutError) as err:
                raise TuyaLockError(f"cannot connect: {err}") from err
            try:
                await self._async_login(client)
            except BaseException:
                await self._async_drop(client)
                raise

    async def _async_login(self, client: BleakClientWithServiceCache) -> None:
        found = {str(char.uuid).lower() for service in client.services for char in service.characteristics}
        pair = next(((w, n) for w, n in p.CHARACTERISTICS if w in found and n in found), None)
        if pair is None:
            raise TuyaLockError("not a Tuya Bluetooth device")
        self._client = client
        self._write_char = pair[0]
        self._write_lock = asyncio.Lock()
        self._sn = 1
        self._reassembler.reset()
        self._keys = p.keys_for(self._local_key)
        try:
            await client.start_notify(pair[1], self._on_notify)
            info = p.parse_device_info((await self._request(p.Code.DEVICE_INFO, b"", p.Security.LOGIN)).data)
        except (BleakError, p.ProtocolError) as err:
            raise TuyaLockError(f"device info failed: {err}") from err
        except TimeoutError as err:
            raise TuyaLockLoginTimeout("no answer to the login key, check the local key") from err
        self._version = info.protocol_version
        self.firmware = info.device_version
        self.protocol_version = info.protocol_version_str
        self._keys = p.keys_for(self._local_key, info.srand)
        payload = p.pair_payload(self._uuid, self._local_key, self._device_id)
        try:
            reply = await self._request(p.Code.PAIR, payload, p.Security.SESSION)
        except TimeoutError as err:
            raise TuyaLockNoAnswer("no answer to the login") from err
        except BleakError as err:
            raise TuyaLockError(f"login failed: {err}") from err
        if not reply.data or reply.data[0] not in (p.PairResult.OK, p.PairResult.ALREADY_BOUND):
            raise TuyaLockAuthError("the lock rejected the login, check the UUID and device ID")
        _LOGGER.debug(
            "%s: logged in, firmware %s, protocol %s", self.address, self.firmware, self.protocol_version
        )
        self._status_until = dt_util.utcnow() + timedelta(seconds=STATUS_WINDOW)
        try:
            await self._request(p.Code.DEVICE_STATUS, b"", p.Security.SESSION)
        except (BleakError, TimeoutError) as err:
            _LOGGER.debug("%s: status request failed: %s", self.address, err)
        else:
            if not self._status_read and self._cancel_status is None:
                self._cancel_status = async_call_later(self.hass, STATUS_WINDOW, self._status_complete)

    @callback
    def _status_complete(self, _now: datetime) -> None:
        """The status was read without the always open mode: this lock does not report it."""
        self._cancel_status = None
        self._status_read = True
        self._notify()

    async def async_verify(self) -> None:
        """Log in once and disconnect (config flow check)."""
        try:
            await self.async_connect()
        finally:
            await self.async_disconnect()

    async def async_disconnect(self) -> None:
        """Close the connection."""
        self._closing = True
        self._cancel_timer("_cancel_idle")
        self._cancel_timer("_cancel_status")
        if self._client is not None:
            await self._async_drop(self._client)

    async def async_shutdown(self) -> None:
        """Stop everything (unload or Home Assistant stop)."""
        self._closed = True
        self._stop_recovery()
        self._cancel_timer("_cancel_relock")
        self._cancel_timer("_cancel_alarm")
        if self._connect_task is not None:
            self._connect_task.cancel()
        await self.async_disconnect()

    async def _async_drop(self, client: BleakClientWithServiceCache) -> None:
        self._client = None
        try:
            await client.disconnect()
        except BleakError as err:
            _LOGGER.debug("%s: disconnect failed: %s", self.address, err)

    @callback
    def _on_disconnect(self, _client: BleakClientWithServiceCache) -> None:
        self._client = None
        self._cancel_timer("_cancel_status")
        for future in self._pending.values():
            if not future.done():
                future.set_exception(TuyaLockError("disconnected"))
        self._pending.clear()
        if not self._closing:
            _LOGGER.debug("%s: disconnected by the lock", self.address)
        self._notify()

    @callback
    def _schedule_idle(self) -> None:
        self._cancel_timer("_cancel_idle")
        if not self.keep_connected and not self._command_running and self.connected:
            self._cancel_idle = async_call_later(self.hass, IDLE_DISCONNECT, self._idle_timeout)

    @callback
    def _idle_timeout(self, _now: datetime) -> None:
        self._cancel_idle = None
        self.hass.async_create_background_task(self.async_disconnect(), "tuya_lock_ble idle disconnect")

    def _cancel_timer(self, name: str) -> None:
        cancel = getattr(self, name)
        if cancel is not None:
            cancel()
            setattr(self, name, None)

    # ------------------------------------------------------------ messages

    async def _send(self, code: int, data: bytes, security: int, ack_sn: int = 0) -> int:
        client = self._client
        if client is None or self._write_char is None:
            raise TuyaLockError("not connected")
        write_char = self._write_char
        sn = self._sn
        self._sn += 1
        packet = p.encode_frame(sn, ack_sn, code, data, security, key=self._keys.get(security))
        # One whole message at a time: the lock cannot sort out mixed fragments.
        async with self._write_lock:
            for fragment in p.fragment(packet, self._version):
                await client.write_gatt_char(write_char, fragment, response=False)
        return sn

    async def _request(self, code: int, data: bytes, security: int) -> p.Frame:
        future: asyncio.Future[p.Frame] = self.hass.loop.create_future()
        sn = self._sn
        self._pending[sn] = future
        try:
            await self._send(code, data, security)
            return await asyncio.wait_for(future, RESPONSE_TIMEOUT)
        finally:
            self._pending.pop(sn, None)

    @callback
    def _on_notify(self, _sender: object, data: bytearray) -> None:
        try:
            packet = self._reassembler.feed(bytes(data))
            if packet is None:
                return
            frame = p.decode_frame(packet, self._keys)
        except p.UnencryptedError:
            if not self._unencrypted_logged:
                self._unencrypted_logged = True
                _LOGGER.warning("%s: message ignored, it was not encrypted", self.address)
            return
        except p.ProtocolError as err:
            _LOGGER.debug("%s: bad frame: %s", self.address, err)
            return
        future = self._pending.get(frame.ack_sn) if frame.ack_sn else None
        if future is not None and not future.done():
            future.set_result(frame)
            return
        self._handle_frame(frame)

    @callback
    def _handle_frame(self, frame: p.Frame) -> None:
        if frame.code == p.Code.TIME_MS:
            self._reply(frame, p.time_ms_payload())
            return
        if frame.code == p.Code.TIME_STRUCT:
            self._reply(frame, p.time_struct_payload())
            return
        try:
            points = p.decode_dps(frame.code, frame.data)
        except p.ProtocolError as err:
            _LOGGER.debug("%s: bad report 0x%04x: %s", self.address, frame.code, err)
            return
        ack = p.report_ack(frame.code, frame.data)
        if ack is not None:
            self._reply(frame, ack)
        if points:
            seconds = p.report_time(frame.code, frame.data)
            when = dt_util.utc_from_timestamp(seconds) if seconds is not None else None
            self._apply(points, when, frame.code)
        self._schedule_idle()

    @callback
    def _reply(self, frame: p.Frame, data: bytes) -> None:
        async def _send_reply() -> None:
            try:
                await self._send(frame.code, data, p.Security.SESSION, frame.sn)
            except (BleakError, TuyaLockError) as err:
                _LOGGER.debug("%s: reply failed: %s", self.address, err)

        self.hass.async_create_background_task(_send_reply(), "tuya_lock_ble reply")

    @callback
    def _apply(self, points: list[p.DataPoint], when: datetime | None = None, code: int = 0) -> None:
        for dp in points:
            _LOGGER.debug("%s: DP %s = %s", self.address, dp.dp_id, dp.value)
            value = dp.value
            if dp.dp_id == lp.DP_BATTERY and isinstance(value, int) and 0 <= value <= 100:
                self.battery = value
                if value >= BATTERY_REPLACED:
                    self._battery_replaced()
            elif dp.dp_id == lp.DP_ALARM and isinstance(value, int):
                self._alarm_report(value)
            elif dp.dp_id == lp.DP_BEEP_VOLUME and isinstance(value, int) and value < len(lp.BEEP_VOLUMES):
                self.beep_volume = lp.BEEP_VOLUMES[value]
            elif dp.dp_id == lp.DP_AUTO_LOCK:
                self.auto_lock = bool(value)
                self._status_read = True
                self._cancel_timer("_cancel_status")
                self._auto_lock_reported.set()
                if self.auto_lock:
                    self._check_passage_guard()
            elif dp.dp_id in lp.UNLOCK_METHODS and isinstance(value, int):
                self._unlock_record(dp.dp_id, value, when, code)
            elif dp.dp_id == lp.DP_REMOTE_KEY and isinstance(value, bytes):
                reply = lp.parse_remote_reply(value)
                if reply and self._remote_reply and not self._remote_reply.done():
                    self._remote_reply.set_result(reply)
        self._notify()

    @callback
    def _unlock_record(self, dp_id: int, user: int, when: datetime | None, code: int) -> None:
        _LOGGER.debug("%s: unlock record 0x%04x, time %s", self.address, code, when)
        if self._is_remote_echo(dp_id):
            _LOGGER.debug("%s: unlock record right after our unlock, ignored", self.address)
        elif self._is_old_record(when):
            _LOGGER.debug("%s: unlock record already known, ignored", self.address)
        elif when is None and self._in_status_reply():
            self._status_unlock(lp.UNLOCK_METHODS[dp_id], user)
        else:
            self._unlocked(lp.UNLOCK_METHODS[dp_id], user, when)

    def _in_status_reply(self) -> bool:
        return self._status_until is not None and dt_util.utcnow() <= self._status_until

    def _is_old_record(self, when: datetime | None) -> bool:
        """True for a timed record that is not newer than the last unlock we know."""
        known = self.last_unlock_time
        return when is not None and known is not None and when <= known

    @callback
    def _status_unlock(self, method: str, user: int | None) -> None:
        """The last unlock the lock remembers, read with the status: not a new unlock.

        A different method or user is shown, without a time since the lock does not give one.
        """
        if method == self.last_unlock_method and user == self.last_unlock_user:
            _LOGGER.debug("%s: last unlock in the status, already known", self.address)
            return
        _LOGGER.debug("%s: last unlock in the status is %s #%s", self.address, method, user)
        self.last_unlock_method = method
        self.last_unlock_user = user
        self.last_unlock_time = None

    def _is_remote_echo(self, dp_id: int) -> bool:
        """True for the record the lock adds right after our remote unlock (fingerprint or remote)."""
        unlocked_at = self._remote_unlocked_at
        return (
            dp_id in (lp.DP_UNLOCK_FINGERPRINT, lp.DP_UNLOCK_PHONE_REMOTE)
            and unlocked_at is not None
            and dt_util.utcnow() - unlocked_at < timedelta(seconds=REMOTE_ECHO_WINDOW)
        )

    @callback
    def _check_passage_guard(self) -> None:
        """The lock sometimes cancels the always open mode late after our own unlock.

        Within a short window after turning the mode on, put it back unless a person
        unlocked at the door (finger, code), which is a real cancel.
        """
        guard = self._passage_guard_until
        if guard is None or dt_util.utcnow() > guard or self._passage_retries >= PASSAGE_MAX_RETRIES:
            return
        if self._opened_at_the_door(guard):
            self._passage_guard_until = None
            return
        self._passage_retries += 1
        request = self._passage_request
        _LOGGER.debug("%s: always open cancelled by the lock, turning it on again", self.address)

        async def _again() -> None:
            await asyncio.sleep(PASSAGE_SETTLE_DELAY)
            try:
                async with self._async_command_session():
                    # A lock request or a person at the door came in meanwhile: leave the door locked.
                    if request != self._passage_request or self._opened_at_the_door(guard):
                        _LOGGER.debug("%s: always open no longer wanted", self.address)
                        return
                    await self._async_write([lp.bool_point(lp.DP_AUTO_LOCK, False)])
                    self.auto_lock = False
                self._notify()
            except TuyaLockError as err:
                _LOGGER.debug("%s: could not restore always open: %s", self.address, err)

        self.hass.async_create_background_task(_again(), "tuya_lock_ble passage guard")

    def _opened_at_the_door(self, guard: datetime) -> bool:
        """True when a person unlocked at the door since the always open mode was turned on."""
        started = guard - timedelta(seconds=PASSAGE_GUARD)
        return self._last_record is not None and self._last_record > started + timedelta(seconds=1)

    @callback
    def _unlocked(self, method: str, user: int | None, when: datetime | None = None) -> None:
        now = dt_util.utcnow()
        if method != LAST_UNLOCK_HOME_ASSISTANT:
            self._last_record = now
        self.last_unlock_method = method
        self.last_unlock_user = user
        # A timed record keeps the lock's own time; a record from the future is taken as now.
        self.last_unlock_time = min(when, now) if when is not None else now
        if now - self.last_unlock_time > timedelta(seconds=LIVE_RECORD_WINDOW):
            return  # an old record (read after a reconnection): the lock relocked long ago
        # Counted from now: the lock's own time is in whole seconds and may lag a little.
        self._unlocked_until = now + timedelta(seconds=self.relock_delay)
        self._cancel_timer("_cancel_relock")
        self._cancel_relock = async_call_later(self.hass, self.relock_delay + 0.1, self._relocked)

    @callback
    def _alarm_report(self, value: int) -> None:
        """Low battery lasts; a wrong finger or code shows for a moment, then the alarm before it."""
        if self.alarm == lp.ALARM_LOW_BATTERY:  # also when restored after a restart
            self._low_battery = True
        self.alarm = lp.ALARMS[value] if value < len(lp.ALARMS) else str(value)
        self._cancel_timer("_cancel_alarm")
        if self.alarm == lp.ALARM_LOW_BATTERY:
            self._low_battery = True
        else:
            self._cancel_alarm = async_call_later(self.hass, ALARM_CLEAR_DELAY, self._alarm_over)

    @callback
    def _battery_replaced(self) -> None:
        """The battery is high again: the low battery alarm is over."""
        self._low_battery = False
        if self.alarm == lp.ALARM_LOW_BATTERY:
            _LOGGER.debug("%s: battery at %s %%, low battery cleared", self.address, self.battery)
            self.alarm = None

    @callback
    def _alarm_over(self, _now: datetime) -> None:
        """A wrong finger or code is over: back to no alarm, or to low battery if it was shown."""
        self._cancel_alarm = None
        self.alarm = lp.ALARM_LOW_BATTERY if self._low_battery else None
        self._notify()

    @callback
    def _relocked(self, _now: datetime) -> None:
        self._cancel_relock = None
        self._notify()

    # ------------------------------------------------------------ commands

    async def _async_write(self, points: list[p.DataPoint]) -> None:
        code, data = p.encode_dps(points, self._version)
        try:
            reply = await self._request(code, data, p.Security.SESSION)
        except TimeoutError as err:
            raise TuyaLockError("no answer from the lock") from err
        except BleakError as err:
            raise TuyaLockError(f"write failed: {err}") from err
        if reply.data and reply.data[0] != 0:
            raise TuyaLockRefused(f"the lock refused the command ({reply.data[0]})")

    @asynccontextmanager
    async def _async_command_session(self) -> AsyncIterator[None]:
        """One command at a time, connected. The idle disconnect waits until it is over."""
        async with self._command_lock:
            self._command_running = True
            self._cancel_timer("_cancel_idle")
            try:
                await self.async_connect()
                yield
            finally:
                self._command_running = False
                self._schedule_idle()

    async def _async_command(self, points: list[p.DataPoint]) -> None:
        async with self._async_command_session():
            await self._async_write(points)

    async def async_lock(self) -> None:
        """End the always open mode if it is on or starting, else lock with a one time code."""
        guard = self._passage_guard_until
        guarded = guard is not None and dt_util.utcnow() <= guard
        if self.passage_mode or self._passage_starting or guarded:
            await self.async_set_passage_mode(False)
        else:
            await self.async_remote(unlock=False)

    async def async_remote(self, unlock: bool = True) -> None:
        """Unlock (or lock) with a one time code. A failed lock is sent again later, never an unlock."""
        await self._async_user_command(
            "unlock" if unlock else "lock", lambda: self._async_remote(unlock), replay=not unlock
        )

    async def async_set_passage_mode(self, enabled: bool) -> None:
        """Keep the door open (or end it). Only ending it is sent again later."""
        self._passage_request += 1
        self._passage_guard_until = None
        self._passage_starting = False
        request = self._passage_request
        await self._async_user_command(
            "always_open_on" if enabled else "always_open_off",
            lambda: self._async_start_passage_mode(request) if enabled else self._async_end_passage_mode(),
            replay=not enabled,
        )

    async def async_set_beep_volume(self, volume: str) -> None:
        """Set the keypad beep volume."""
        await self._async_user_command(
            f"beep_volume {volume}", lambda: self._async_set_beep_volume(volume), replay=True
        )

    async def _async_remote(self, unlock: bool) -> None:
        async with self._async_command_session():
            code = lp.new_code()
            await self._async_write([lp.set_key_point(code)])
            self._remote_reply = self.hass.loop.create_future()
            try:
                await self._async_write([lp.remote_key_point(code, unlock=unlock)])
                reply = await asyncio.wait_for(self._remote_reply, REMOTE_TIMEOUT)
            except TimeoutError as err:
                raise TuyaLockError("the lock did not confirm the command") from err
            finally:
                self._remote_reply = None
            if not reply.ok:
                try:
                    reason = lp.RemoteResult(reply.result).name.lower()
                except ValueError:
                    reason = str(reply.result)
                raise TuyaLockRefused(f"the lock refused the command: {reason}")
            if unlock:
                self._remote_unlocked_at = dt_util.utcnow()
                self._unlocked(LAST_UNLOCK_HOME_ASSISTANT, None)
            else:
                self._unlocked_until = None
            self._notify()

    async def _async_start_passage_mode(self, request: int) -> None:
        """Keep the door open, unless a newer request to lock arrives meanwhile.

        The lock cancels the mode on every verified unlock, so we unlock first and only
        then turn automatic locking off.
        """
        self._passage_starting = True
        try:
            self._auto_lock_reported.clear()
            await self._async_remote(unlock=True)
            # The lock cancels the mode a moment after the unlock and reports it.
            # Writing before that report would be undone, so wait for it.
            try:
                await asyncio.wait_for(self._auto_lock_reported.wait(), PASSAGE_SETTLE_TIMEOUT)
            except TimeoutError:
                _LOGGER.debug("%s: no automatic lock report after the unlock", self.address)
            await asyncio.sleep(PASSAGE_SETTLE_DELAY)
            async with self._async_command_session():
                if request != self._passage_request:
                    _LOGGER.debug("%s: always open replaced by a newer request", self.address)
                    return
                await self._async_write([lp.bool_point(lp.DP_AUTO_LOCK, False)])
                self.auto_lock = False
                self._status_read = True
                if request == self._passage_request:
                    self._passage_retries = 0
                    self._passage_guard_until = dt_util.utcnow() + timedelta(seconds=PASSAGE_GUARD)
        finally:
            if request == self._passage_request:
                self._passage_starting = False
        self._notify()

    async def _async_end_passage_mode(self) -> None:
        """Turn automatic locking on again."""
        await self._async_command([lp.bool_point(lp.DP_AUTO_LOCK, True)])
        self.auto_lock = True
        self._status_read = True
        self._unlocked_until = None
        self._notify()

    async def _async_set_beep_volume(self, volume: str) -> None:
        await self._async_command([lp.enum_point(lp.DP_BEEP_VOLUME, lp.BEEP_VOLUMES.index(volume))])
        self.beep_volume = volume
        self._notify()

    # ------------------------------------------------------------ recovery

    @property
    def recovery_scheduled(self) -> bool:
        """True while a background attempt is waiting to run."""
        return self._cancel_recovery is not None

    @property
    def recovering(self) -> bool:
        """True while a background attempt runs."""
        return self._recovering

    @property
    def next_recovery_delay(self) -> int:
        """Delay before the next background attempt, in seconds."""
        return RECOVERY_DELAYS[min(self._recovery_step, len(RECOVERY_DELAYS) - 1)]

    async def _async_user_command(
        self, label: str, run: Callable[[], Awaitable[None]], *, replay: bool
    ) -> None:
        """Run a command asked by the user. Any new command cancels the one waiting to be sent again."""
        self.pending = None
        try:
            await run()
        except TuyaLockError as err:
            if self._failed(err) and replay:
                _LOGGER.debug("%s: %s will be sent again once the lock answers", self.address, label)
                self.pending = PendingCommand(label, run, dt_util.utcnow())
            self._notify()
            raise
        self._mark_answering()

    @callback
    def _failed(self, err: TuyaLockError) -> bool:
        """Record a failure. Return True when the lock did not answer (worth trying again later)."""
        self.last_error = str(err)
        self.last_error_time = dt_util.utcnow()
        if isinstance(err, TuyaLockRefused):
            return False
        if isinstance(err, TuyaLockAuthError) and not isinstance(err, TuyaLockNoAnswer):
            # The lock rejected the credentials: trying again changes nothing.
            self.connection_ok = False
            self._stop_recovery()
            self._keys_checked(False)
            return False
        self.connection_ok = False
        if isinstance(err, TuyaLockLoginTimeout):
            # A changed local key looks like this too, but so does a lock that is asleep.
            self._unanswered_keys += 1
            if self._unanswered_keys == UNANSWERED_KEY_LIMIT:
                self._keys_checked(False)
        if not self._recovering and self._cancel_recovery is None:
            self._schedule_recovery()
        return True

    def _keys_checked(self, accepted: bool) -> None:
        if self.on_keys_checked is not None:
            self.on_keys_checked(accepted)

    @callback
    def _mark_answering(self) -> None:
        self._unanswered_keys = 0
        self._keys_checked(True)
        if self.connection_ok is False:
            _LOGGER.info("%s: the lock answers again", self.address)
        self.connection_ok = True
        self._recovery_step = 0
        if self.pending is not None and not self._recovering:
            # It answers again: send the waiting command now.
            self._schedule_recovery(0)
        elif self.pending is None:
            self._cancel_timer("_cancel_recovery")

    @callback
    def _schedule_recovery(self, delay: float | None = None) -> None:
        if self._closed:
            return
        self._cancel_timer("_cancel_recovery")
        delay = self.next_recovery_delay if delay is None else delay
        _LOGGER.debug("%s: next background attempt in %s s", self.address, delay)
        self._cancel_recovery = async_call_later(
            self.hass, delay, HassJob(self._async_recover, cancel_on_shutdown=True)
        )

    @callback
    def _stop_recovery(self) -> None:
        self._cancel_timer("_cancel_recovery")
        self._recovery_step = 0
        self.pending = None

    def _current_pending(self) -> PendingCommand | None:
        """The command waiting to be sent again. It stays there until it goes out or is replaced."""
        pending = self.pending
        if pending is not None and dt_util.utcnow() - pending.when > timedelta(seconds=PENDING_MAX_AGE):
            _LOGGER.debug("%s: %s is too old to be sent again, dropped", self.address, pending.label)
            self.pending = None
            return None
        return pending

    def _done_with(self, pending: PendingCommand | None) -> None:
        """Clear the command that went out, unless a newer user command already replaced it."""
        if pending is not None and self.pending is pending:
            self.pending = None

    async def _async_recover(self, _now: datetime | None = None) -> None:
        """One short attempt: send the waiting command again, or just connect and read the status."""
        self._cancel_recovery = None
        if self._closed or not self.available:
            # Out of range or asleep: its next advertisement starts a new attempt.
            return
        pending = self._current_pending()
        if self.connection_ok is not False and pending is None:
            return
        self._recovering = True
        try:
            if pending is not None:
                _LOGGER.debug("%s: sending %s again", self.address, pending.label)
                await pending.run()
            else:
                await self.async_connect()
        except TuyaLockError as err:
            _LOGGER.debug("%s: background attempt failed: %s", self.address, err)
            if self._failed(err):
                self._recovery_step += 1
                self._schedule_recovery()
            else:
                self._done_with(pending)
                if isinstance(err, TuyaLockRefused):
                    self._mark_answering()
        else:
            self._done_with(pending)
            self._mark_answering()
        finally:
            self._recovering = False
            if self.pending is not None and not self.recovery_scheduled:
                # A user command failed while this attempt ran: it was not scheduled then.
                self._schedule_recovery(0 if self.connection_ok else None)
            self._notify()

# Tuya Lock Bluetooth for Home Assistant

[![Validate](https://github.com/marc3k18/ha-tuya-lock-ble/actions/workflows/validate.yml/badge.svg)](https://github.com/marc3k18/ha-tuya-lock-ble/actions/workflows/validate.yml)
[![HACS](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz)

Local Bluetooth control of **Tuya door locks** (Smart Life / Tuya Smart apps, category `ms`)
from Home Assistant. No gateway and no cloud polling: Home Assistant talks to the lock directly,
through a local Bluetooth adapter or an
[ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy.html) with active
connections.

The cloud is used once, during setup, to read the lock's local key. After that every command and
every status update goes over Bluetooth.

This is an independent community project. It is not affiliated with, endorsed by or supported by
Tuya.

## Supported hardware

| Lock | Product ID | Protocol | Status |
| --- | --- | --- | --- |
| Applock N1 fingerprint lever lock | `2cpoglg6` | Tuya BLE v3 | Tested |

Other Tuya Bluetooth locks that use the same data points (remote unlock with DP 60 and 61) should
work too. Reports are welcome in the issues, with the diagnostics file attached.

## Features

| Entity | What it does |
| --- | --- |
| Lock | Unlock from Home Assistant with a one time code. The lock locks itself again after a few seconds, so the state is assumed: unlocked for the relock delay, then locked. Unknown until the first status read. Lock ends the always open mode. |
| Always open (switch) | The door stays unlocked until you turn it off, or until someone unlocks at the door with a finger or a code (the lock cancels the mode itself on every verified unlock). |
| Battery | Battery level reported by the lock. |
| Last unlock | How the door was last unlocked: fingerprint, password, dynamic password, card, Bluetooth, temporary password, remote or Home Assistant, with the user number and time as attributes. |
| Alarm | None, wrong fingerprint, wrong password or low battery. A wrong fingerprint or password goes back to none after a minute, or back to low battery if the battery was low. Low battery stays, also across restarts, until the lock reports a battery of 50 % or more (new batteries). |
| Beep volume (select) | Keypad beep volume: mute, low, normal, high. |
| Connected | On while Home Assistant holds a Bluetooth connection to the lock (diagnostic). |
| Signal strength | RSSI of the lock (diagnostic, disabled by default). |

Diagnostics are available from the device page, with the keys redacted.

## Installation

### HACS

1. In HACS, open the menu, choose **Custom repositories**, add
   `https://github.com/marc3k18/ha-tuya-lock-ble` with the type **Integration**.
2. Search for **Tuya Lock Bluetooth** and download it.
3. Restart Home Assistant.

### Manual

Copy `custom_components/tuya_lock_ble` into the `custom_components` folder of your Home Assistant
configuration and restart.

## Setup

1. **Close the Smart Life or Tuya app on your phone.** The lock accepts one Bluetooth connection at
   a time and stops advertising while the phone is connected.
2. Touch the lock keypad to wake it. Home Assistant discovers it (**Settings, Devices and
   services**), or add it by hand with **Add integration, Tuya Lock Bluetooth**.
3. Choose how to get the lock keys:
   - **From the Smart Life or Tuya account (QR code).** In the app, open **Me, Settings, Account
     and Security** and copy the **User Code**. Home Assistant shows a QR code: scan it with the
     app and confirm. The account is used once to read the keys and is not kept.
   - **By hand.** Type the device ID, UUID and local key, for example from the Tuya IoT platform or
     `tinytuya`.
4. Home Assistant logs in to the lock once to check the keys, then creates the device.

## Options

| Option | Default | Description |
| --- | --- | --- |
| Stay connected | Off | Off: Home Assistant connects when it sends a command, reads the status after a restart and every 6 hours, then disconnects after 20 seconds. On: it stays connected, so unlocks done at the door are seen right away, at the cost of battery life, and the phone app cannot connect meanwhile. |
| Relock delay | 3 s | Seconds the lock takes to lock itself again after an unlock. |

## Good to know

- With **Stay connected** off, unlocks done at the door (finger, code) are reported the next time
  Home Assistant connects.
- **Always open:** to turn the mode on, Home Assistant first unlocks the door, waits for the lock to
  settle, then turns automatic locking off. You hear the lock unlock, relock and unlock again.
  Some locks cancel the mode a few seconds after a remote unlock: Home Assistant turns it on again
  (twice at most within 30 seconds) unless someone unlocked at the door, or you asked to lock or to
  end the mode, in the meantime.
- **When the lock refuses its keys** (they change when the lock is added again in the app), Home
  Assistant asks for the new ones: read them again with a QR code or type them. The same request
  appears after 5 logins in a row without an answer, and goes away if the lock answers again.
- Messages that are not encrypted with the lock's keys are ignored.
- Keep the Smart Life app closed when you are not using it, or Home Assistant cannot reach the
  lock. Codes and fingerprints are still added in the app.
- **When the lock does not answer:**
  - Before each connection, Home Assistant closes any dead link the Bluetooth adapter kept to the
    lock (it would refuse new connections), and a lock that connects but ignores the login gets a
    second try one second later.
  - While the lock still advertises, Home Assistant tries again on its own after 15 s, 30 s, 1 min,
    2 min, then every 5 min, and a few seconds after the lock comes back in range. Each try is one
    short connection attempt, so the adapter stays free for other devices.
  - A failed **lock**, **always open off** or **beep volume** command is sent again as soon as the
    lock answers, if it is less than one hour old. Any new command replaces it. A failed **unlock**
    or **always open on** is never sent again later: the door must not open by itself.
  - The diagnostics download shows the retry state, the waiting command and Home Assistant's own
    explanation of why the lock may be unreachable.

## Development

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest --cov=custom_components/tuya_lock_ble
```

The tests run against a fake lock that speaks the Tuya Bluetooth protocol (login, encrypted
frames, fragments, data point reports).

## Acknowledgements

The Tuya Bluetooth protocol was documented by the community. Thanks to
[PlusPlus-ua/ha_tuya_ble](https://github.com/PlusPlus-ua/ha_tuya_ble) and
[tkhadimullin/tuya_ble_lock](https://github.com/tkhadimullin/tuya_ble_lock) (MIT).

## License

[MIT](LICENSE)

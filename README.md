# Tuya Lock Bluetooth for Home Assistant

Local Bluetooth control of **Tuya door locks** (Smart Life / Tuya Smart apps, category `ms`)
from Home Assistant. No gateway, no cloud polling: Home Assistant talks to the lock directly.

> **Work in progress.** The protocol layer is done and tested. The Home Assistant integration is
> being written and tested against real hardware. Do not install yet.

This is an independent community project. It is not affiliated with, endorsed by or supported by
Tuya.

## Supported hardware

| Lock | Product ID | Unlock method | Status |
| --- | --- | --- | --- |
| N1 fingerprint lock | `2cpoglg6` | One time remote code (DP 60 and 61) | In progress |

## How it works

The cloud is used once, during setup, to read the lock's local key. After that every command
and every status update goes over Bluetooth, through a local adapter or an
[ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy.html) with active
connections.

## Planned features

- Lock entity: remote unlock, the lock locks itself again (auto lock).
- Battery level, alarms (wrong finger, wrong password, low battery).
- Who unlocked and how: fingerprint, password, temporary password, Bluetooth, remote.
- Auto lock switch and beep volume select.

## Acknowledgements

The Tuya Bluetooth protocol was documented by the community. Thanks to
[PlusPlus-ua/ha_tuya_ble](https://github.com/PlusPlus-ua/ha_tuya_ble) and
[tkhadimullin/tuya_ble_lock](https://github.com/tkhadimullin/tuya_ble_lock) (MIT).

## License

[MIT](LICENSE)

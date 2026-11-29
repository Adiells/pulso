# teste-watch

Tooling for the WearPro `c63C2` (Realtek RTL8762) smartwatch: BLE control,
watch-face generation, and host-side daemon utilities.

## Layout

| Path        | Purpose                                            |
| ----------- | -------------------------------------------------- |
| `watchctl/` | Host CLI, BLE transport, protocol and configuration |
| `watchface/`| Watch-face rendering helpers                        |
| `tools/`    | Ad-hoc developer scripts                            |
| `systemd/`   | systemd unit files for the host daemon              |
| `tests/`    | Test suite (`pytest`)                               |

## Development

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
pytest
```

`python-gobject` (`gi`), `dbus` and BlueZ are expected to come from the OS
(Manjaro/Arch packages), not from pip.

## Hardware

| Field      | Value               |
| ---------- | ------------------- |
| BLE MAC    | `D9:7A:7B:CD:A0:10` |
| Classic MAC| `12:A2:00:49:0D:AF` |
| Name       | `Smart Watch`       |
| Model      | `c63C2`             |
| Firmware   | `1.21.97`           |
| IC type    | `0x09`              |

GATT layout lives in `watchctl/config.py`.

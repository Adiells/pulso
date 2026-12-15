# teste-watch

Linux BLE control daemon (`watchd`), CLI (`watchctl`), Pomodoro timer, and custom dynamic watchface compiler/DFU flasher for the **WearPro `c63C2` (Realtek RTL8762D)** smartwatch.

> **For AI coding agents & contributors:** Read [`AGENTS.md`](AGENTS.md) first for architecture, safety invariants, and reverse-engineering references.

---

## Features

- **Persistent Event-Driven BLE Daemon (`watchd`)**: Runs as a `systemd --user` service over BlueZ D-Bus (`GLib`/`Gio`) with automatic reconnect, clock sync, and battery monitoring.
- **Unified CLI (`watchctl`)**:
  - `watchctl status` — connection state, RSSI, battery, last time sync, and Pomodoro state
  - `watchctl notify "<title>" "<message>" [--app-type INT]` — push UTF-16LE notifications (`app_type=0x02` clean icon by default)
  - `watchctl run -- <command...>` — run any shell command, preserve its exit code/stdio, and notify the watch when it finishes
  - `watchctl find [--off]` — trigger Find Watch alert
  - `watchctl pomodoro start|stop|status` — host-managed Pomodoro timer with watch notifications
  - `watchctl sync-time` / `watchctl pause` / `watchctl resume`
- **100% Custom Dynamic Watchfaces from Linux (`image_id = 0x2799`)**:
  - Full WearPro `AA BB CC DD` + `AA 55` RGB565-BE raw/RLE sprite compiler
  - Verified Realtek RTL8762D AES-256-ECB OTA transport crypto and cracked `auth.image_hash` (`SHA-256` at `0x0174..0x0193`)
  - **Pure-digital `240×284` Arch-Manjaro Tech Dashboard** (`HH:MM`, blinking `:`, `:SS`, `DD/MM`, weekday, live battery `%`, `BPM`, `PASSOS`) with 4 accent palettes (`cyan`, `manjaro`, `amber`, `mono`)
  - Strict anti-brick DFU uploader (`0x2799`-only allowlist, `ic_type == 0x09`, battery `>= 30%`, mandatory `0x03` validation gate before `0x04` activation, safe `dry_run=True` default)

---

## Hardware Profile

| Field | Verified Value |
| --- | --- |
| Model / Device Name | WearPro `c63C2` / `Smart Watch` |
| SoC / IC Type | Realtek RTL8762D (`SBee2`, `ic_type = 0x09`) |
| BLE MAC / Classic MAC | `D9:7A:7B:CD:A0:10` / `12:A2:00:49:0D:AF` |
| Tested Firmwares | `1.21.97`, `1.23.97` |
| Display / Preview | `240 × 284` px / `168 × 200` px |
| Flash Layout | Single-bank (`0x0FF0`, no fallback) — **only slot `0x2799` is ever written** |

---

## Installation (Manjaro / Arch Linux)

System packages required for BlueZ D-Bus (`gi`/`GLib`) and image rendering:

```sh
sudo pacman -S bluez python-gobject python-pillow python-cryptography
```

Install the package in editable mode (exposing `watchctl` and `watchd`):

```sh
pip install --user --no-build-isolation -e .
```

Enable and start the user daemon:

```sh
mkdir -p ~/.config/systemd/user
cp systemd/watchd.service ~/.config/systemd/user/watchd.service
systemctl --user daemon-reload
systemctl --user enable --now watchd.service
watchctl status
```

---

## Custom Watchfaces (`0x2799`)

### Render Offline Previews (No Bluetooth)

```sh
python3 -m watchface.digital --accent cyan --locale pt \
    --composite-out preview_out/digital_tech_dashboard_composite.png \
    --out preview_out/digital_tech_dashboard_240x284.bin
```

Available accents: `cyan`, `manjaro`, `amber`, `mono`. Available locales: `pt` (`SEG..DOM`), `en` (`MON..SUN`).

### Safe Dry-Run & Live Flash

```sh
# Dry-run (zero BLE writes, verifies header, auth_hash, and DFU framing):
python3 -m watchface.bluez_dfu --digital --accent cyan --locale pt

# Guarded live upload (auto-pauses watchd, validates 0x03 before 0x04, resumes watchd):
python3 -m watchface.bluez_dfu --digital --accent cyan --locale pt --pause-watchd --live
```

### Widget-ID Probing

To inspect unmapped firmware `element_type` IDs safely inside slot `0x2799`:

```sh
python3 -m tools.probe_widgets --set 1 --out preview_out/widget_probe_240x284.bin
```

---

## Repository Layout

| Path | Purpose |
| --- | --- |
| `AGENTS.md` | Concise technical guide & safety invariants for AI agents and contributors |
| `watchctl/` | `watchd` BlueZ daemon, WearPro `c1a1`/`c1a2` protocol, Pomodoro engine, `watchctl` CLI |
| `watchface/` | `0x2799` packer/codec, safe Realtek DFU uploader, BlueZ DFU transport, digital & dynamic watchface builders |
| `tools/` | `btsnoop_hci.log` decoder, BLE protocol probe, visual widget-ID probe |
| `systemd/` | `watchd.service` systemd user unit |
| `docs/` | Reverse-engineering specs ([`protocol_findings.md`](docs/protocol_findings.md), [`watchface_format.md`](docs/watchface_format.md)) |
| `tests/` | Offline unit test suite (`unittest`, 236 tests) |

---

## Testing

All unit tests run 100% offline with zero Bluetooth access:

```sh
python3 -m unittest discover -s tests
```

---

## Technical Documentation

- [`AGENTS.md`](AGENTS.md) — Agent-optimized context, safety rules, and cheat sheet
- [`docs/protocol_findings.md`](docs/protocol_findings.md) — Verified GATT map, `c1a1`/`c1a2` CRC-8 framing, notifications, and Realtek DFU wire trace
- [`docs/watchface_format.md`](docs/watchface_format.md) — Realtek 1024B header, cracked `auth.image_hash`, `AA BB CC DD` container, `AA 55` RLE codec, and live-verified widget ID table

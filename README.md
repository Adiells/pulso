<p align="center">
  <img src="docs/media/pulso-banner.png" alt="Pulso — Linux BLE Companion & Watchface Studio" width="840">
</p>

<h1 align="center">Pulso</h1>

<p align="center">
  <em>Native Linux BLE daemon, CLI, GNOME tray indicator, and GTK4/Libadwaita Watchface Studio for the WearPro c63C2 (Realtek RTL8762D) smartwatch.</em>
</p>

<p align="center">
  <a href="#quick-start--installation">Install</a> ·
  <a href="#features">Features</a> ·
  <a href="#watchface-studio">Watchface Studio</a> ·
  <a href="#anti-brick-hardware-safety">Hardware Safety</a> ·
  <a href="CONTRIBUTING.md">Contributing</a> ·
  <a href="LICENSE">MIT License</a>
</p>

<p align="center">
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+"></a>
  <a href="https://gtk.org/"><img src="https://img.shields.io/badge/GTK4-Libadwaita-4A86CF?logo=gnome&logoColor=white" alt="GTK4 + Libadwaita"></a>
  <a href="https://www.bluez.org/"><img src="https://img.shields.io/badge/BLE-Linux%20BlueZ-000000?logo=linux&logoColor=white" alt="Linux BlueZ BLE"></a>
  <a href="#testing"><img src="https://img.shields.io/badge/Tests-391%2B-brightgreen" alt="391+ offline tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow" alt="MIT License"></a>
</p>

---

`teste-watch` is a complete, hardware-verified toolkit for the **WearPro `c63C2`** smartwatch: a persistent BLE daemon (`watchd`), a thin CLI (`watchctl`), a native **GTK4 + Libadwaita** desktop app branded **Pulso** (`watchgui`), a GNOME top-bar indicator (`watchgui-tray`), and a custom `240×284` watchface compiler with a guarded Realtek OTA flasher.

> **Pulso = `watchgui` v2.** The app is branded *Pulso* in the UI; every command-line and system name (`watchctl`, `watchd`, `watchgui`, `watchgui-tray`, `APP_ID`) is unchanged and fully backward-compatible.

> **For AI coding agents & contributors:** read [`AGENTS.md`](AGENTS.md) first — it holds the architecture, the reverse-engineering cheat sheet, and the anti-brick safety invariants.

<p align="center">
  <img src="docs/media/presets-showcase.png" alt="Pulso built-in 240x284 watchface presets" width="840">
</p>

---

## Features

- **Desktop App — Pulso (`watchgui`)**: a native GNOME-style GTK4 + Libadwaita application (no Electron, no Qt) with a live Dashboard, the Watchface Studio, a Tools/History audit view, and Gemini Preferences (`Ctrl+,`).
- **GNOME Top-Bar Indicator (`watchgui-tray`)**: a pure-Python `Gio.DBus` `StatusNotifierItem` showing connection, battery and Pomodoro state — **zero GTK3, zero `AppIndicator3`**.
- **Background BLE Daemon (`watchd`)**: a `systemd --user` BlueZ D-Bus client (`GLib`/`Gio`) with auto-reconnect, clock sync, battery monitoring, JSON-line Unix-socket IPC, and a host-side Pomodoro engine.
- **CLI (`watchctl`)**: `status`, `notify`, `find`, `sync-time`, `pause`/`resume`, Pomodoro control, and `watchctl run -- <command>` — run any command, preserve its exit code/stdio, and get a notification on your wrist when it finishes.
- **Creative Watchface Studio**: 5 built-in presets, custom photo wallpapers, a visual widget editor with live validation, a Gemini AI Studio (blueprint JSON + native wallpaper generation) plus an **AI External Prompt Crafter** and a **zero-API-key web prompt fallback**.

See [Watchface Studio](#watchface-studio) for the full breakdown.

---

## Quick Start & Installation

### 1. System dependencies

**Arch / Manjaro**

```sh
sudo pacman -S bluez python-gobject python-pillow python-cryptography python-httpx gtk4 libadwaita
```

**Ubuntu / Debian**

```sh
sudo apt install bluez python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 \
    python3-pil python3-cryptography python3-httpx
```

**Fedora**

```sh
sudo dnf install bluez python3-gobject python3-pillow python3-cryptography \
    python3-httpx gtk4 libadwaita
```

> `python-httpx` is imported by `watchgui/ai_designer.py` (Gemini AI Studio) — install it system-wide or `pip install httpx`. `libsecret` is optional: without a usable GNOME Keyring the Gemini API key falls back to `~/.config/watchgui/secrets.json` with mode `0600`.

### 2. Install Pulso (editable)

```sh
pip install --user --no-build-isolation -e .
```

This exposes the four entry points: `watchctl`, `watchd`, `watchgui`, `watchgui-tray`.

### 3. Enable the user services

```sh
mkdir -p ~/.config/systemd/user
cp systemd/watchd.service systemd/watchgui-tray.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now watchd.service watchgui-tray.service
watchctl status
```

### 4. Desktop entry & icon

```sh
install -Dm644 desktop/watchgui.desktop ~/.local/share/applications/watchgui.desktop
install -Dm644 watchgui/assets/watchgui.svg \
    ~/.local/share/icons/hicolor/scalable/apps/watchgui.svg
update-desktop-database ~/.local/share/applications 2>/dev/null || true

# Optional: make GNOME actually display StatusNotifierItems
gnome-extensions enable appindicatorsupport@rgcjonas.gmail.com
```

Launch with `watchgui` (app) or `watchgui-tray` (indicator; `watchgui-tray --once` prints a dry diagnostic).

---

## CLI & Studio Examples

```sh
# Watch status: connection, RSSI, battery, last sync, Pomodoro state
watchctl status

# Push a notification (app_type=0x02 clean icon by default)
watchctl notify "Build" "All tests passed"

# Run any command and get notified on the watch when it finishes
watchctl run -- python3 -m unittest discover -s tests

# Pomodoro timer with watch notifications
watchctl pomodoro start --work 25 --break 5 --cycles 4
watchctl pomodoro status
watchctl pomodoro stop

# Find my watch / sync the watch clock / pause the daemon
watchctl find
watchctl sync-time
watchctl pause && watchctl resume
```

Watchface tooling (fully offline — no Bluetooth required):

```sh
# Render a 240x284 preview PNG + .bin from the pure-digital tech dashboard
python3 -m watchface.digital --accent cyan --locale pt \
    --composite-out preview_out/dashboard_composite.png \
    --out preview_out/dashboard_240x284.bin

# Dry-run DFU verification (zero BLE writes, full anti-brick audit)
python3 -m watchface.bluez_dfu --digital --accent cyan --locale pt

# Guarded live flash (auto-pauses watchd, validates 0x03 before 0x04, resumes watchd)
python3 -m watchface.bluez_dfu --digital --accent cyan --locale pt --pause-watchd --live

# Discover unknown firmware element_type IDs safely inside slot 0x2799
python3 -m tools.probe_widgets --set 1 --out preview_out/widget_probe_240x284.bin
```

---

## Watchface Studio

The Studio compiles every design through `watchface.blueprint.compile_blueprint()` and re-audits it with `validate_package(..., raise_on_unsafe=True)` before anything is previewed or flashed.

- **Gallery & Presets** — 5 built-in presets (`arch_digital`, `stacked_giant`, `manjaro_tty`, `ultra_minimal`, `photo_hud`) plus your saved designs in `~/.config/watchgui/designs/` (save / duplicate / delete / import / export JSON).
- **Visual Editor & Photo** — background modes (`solid` / `gradient` / `grid` / `image`), custom photo wallpapers (auto `240×284` centre-crop + adjustable darken), accent palettes, and a per-widget inspector (position, size, font, weight, colour, colon style, locale) with live `validate_blueprint()` feedback.
- **Gemini AI Studio** (optional API key) — Blueprint JSON generation/refinement with a validate-and-repair loop, native `240×284` wallpaper generation, and an **AI External Prompt Crafter** that emits a ready-to-paste English prompt for any external model.
- **Zero-API-key web prompt fallback** — copy the generated prompt → paste it into Gemini/Claude/ChatGPT on the web → paste the JSON blueprint back into the Studio. No key ever leaves your machine unless you ask for it.
- **AMOLED bezel preview** — real blinking-`:` simulation (1 s, exactly like the hardware), simulation sliders for time/battery/BPM/steps, `.bin`/PNG export, and guarded DFU upload.

The Studio never talks to Bluetooth itself: previews and packaging are pure-Python and headless, and uploads run through the same `RealtekDFUUploader` used by the CLI.

---

## Anti-Brick Hardware Safety

> [!CAUTION]
> The WearPro `c63C2` (Realtek RTL8762D) flash layout is **single-bank with NO fallback** (`image_indicator = 0x0FF0`). Overwriting any system bank (`0x2791` SecureBoot, `0x2792` RomPatch, `0x2793` App, `0x279A` UpperStack) with an incompatible binary causes an **irreversible BLE brick** that requires case disassembly and UART/SWD soldering to recover. Never flash third-party RTL8762D system firmware from another device.

> [!IMPORTANT]
> Every code path in this repository enforces these invariants — they must never be weakened:
>
> 1. Strict **`image_id == 0x2799` ONLY** allowlist (Realtek `AppData6` / custom watchface resource slot); every other image ID raises `UnsafeImageError`.
> 2. Strict **`ic_type == 0x09` ONLY** (RTL8762D / `SBee2`), checked in both the 1024-byte header and the live `d0ff/fff1` pre-flight read.
> 3. Battery floor **`>= 30%`** verified live via `180f/2a19` before entering OTA mode.
> 4. Package bounds `1,088 <= len(pkg) <= 1,048,576`, `len(pkg) == 1024 + payload_len`, 4-byte payload alignment.
> 5. The **`0x03` validation gate must return `10 03 01` before `0x04`** (activate & reset) is ever sent.
> 6. `RealtekDFUUploader.upload()` defaults to **`dry_run=True`** (zero BLE writes); live writes require `dry_run=False, confirm_image_id=0x2799`.
> 7. Always pause `watchd` before a live DFU (`watchctl pause`, or `--pause-watchd`) and resume it in a `finally` block.

See [`SECURITY.md`](SECURITY.md) for the full hardware safety and API-key security policy.

---

## Hardware Profile

| Field | Verified Value |
| --- | --- |
| Model / Device Name | WearPro `c63C2` / `Smart Watch` |
| SoC / IC Type | Realtek RTL8762D (`SBee2`, `ic_type = 0x09`) |
| BLE MAC / Classic MAC | `D9:7A:7B:CD:A0:10` / `12:A2:00:49:0D:AF` |
| Tested Firmwares | `1.21.97`, `1.23.97` (`RomPatch 0x580ef000`) |
| Display / Preview | `240 × 284` px / `168 × 200` px |
| Flash Layout | Single-bank (`0x0FF0`, no fallback) — **only slot `0x2799` is ever written** |
| Host Stack | Manjaro Linux, Python 3.11+, GTK4 + Libadwaita, BlueZ D-Bus |

---

## Repository Layout

| Path | Purpose |
| --- | --- |
| [`AGENTS.md`](AGENTS.md) | Agent-optimized context, safety invariants, and protocol cheat sheet |
| `watchctl/` | `watchd` BlueZ daemon, WearPro `c1a1`/`c1a2` protocol, Pomodoro engine, `watchctl` CLI |
| `watchface/` | `0x2799` packer/codec, safe Realtek DFU uploader, BlueZ DFU transport, watchface builders, declarative `blueprint.py` compiler |
| `watchgui/` | GTK4 + Libadwaita **Pulso** app, headless Studio model, design gallery, Gemini AI designer, secrets store, SNI tray |
| `desktop/`, `systemd/` | Desktop entry and `watchd` / `watchgui-tray` user units |
| `tools/` | `btsnoop_hci.log` decoder, BLE protocol probe, visual widget-ID probe |
| `docs/` | Reverse-engineering specs and rendered media |
| `tests/` | Offline unit test suite (391 tests, zero Bluetooth) |

---

## Testing

All unit tests run **100% offline** with zero Bluetooth access (mocked transports only — `bleak` and `pytest` are not required):

```sh
python3 -m unittest discover -s tests
```

---

## Architecture & Documentation

- [`AGENTS.md`](AGENTS.md) — architecture, non-negotiable anti-brick rules, protocol cheat sheet
- [`docs/protocol_findings.md`](docs/protocol_findings.md) — verified GATT map, `c1a1`/`c1a2` CRC-8 framing, notification `app_type`, Realtek DFU wire trace
- [`docs/watchface_format.md`](docs/watchface_format.md) — Realtek 1024B header, cracked `auth.image_hash`, `AA BB CC DD` container, `AA 55` RLE codec, verified widget ID table, declarative `WatchfaceBlueprint` schema
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — development setup, test conventions, preset submissions, PR guidelines
- [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) — Contributor Covenant v2.1
- [`SECURITY.md`](SECURITY.md) — private vulnerability reporting, Gemini API key guarantees, hardware anti-brick policy

---

## License & Contributing

Released under the [MIT License](LICENSE) — Copyright (c) 2026 Adiel / Pulso Contributors.

Contributions welcome: read [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md) before opening a pull request, and report anything sensitive through [SECURITY.md](SECURITY.md) instead of a public issue.

# teste-watch

Linux BLE control daemon (`watchd`), CLI (`watchctl`), native GTK4 desktop app **Pulso** (`watchgui`) with a GNOME top-bar indicator (`watchgui-tray`), Pomodoro timer, and custom dynamic watchface compiler/DFU flasher for the **WearPro `c63C2` (Realtek RTL8762D)** smartwatch.

> **Pulso = `watchgui` v2.** The app is branded *Pulso* in the UI; every command-line and system name (`watchctl`, `watchd`, `watchgui`, `watchgui-tray`, `APP_ID`) is unchanged and fully backward-compatible.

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
  - **Declarative `WatchfaceBlueprint` JSON** (`schema_version = 1`) compiled by [`watchface/blueprint.py`](watchface/blueprint.py) with geometry/overlap validation and custom photo backgrounds
  - Strict anti-brick DFU uploader (`0x2799`-only allowlist, `ic_type == 0x09`, battery `>= 30%`, mandatory `0x03` validation gate before `0x04` activation, safe `dry_run=True` default)
- **Native Desktop App + GNOME Top-Bar Indicator (`watchgui` / `watchgui-tray`)**:
  - GTK4 + Libadwaita app with a Dashboard, a Watchface Studio (`240×284` live preview, safe `0x2799` uploader), a Tools/History view and Gemini Preferences
  - Pure Python `Gio.DBus` `StatusNotifierItem` tray indicator — works with GNOME's `appindicatorsupport` extension, with zero GTK3

### Pulso (`watchgui` v2) Highlights

- **Upgraded Dashboard** — circular battery and Pomodoro rings (`RingGauge`, colour-coded by charge/state) plus one-tap **quick notification chips** (`Build OK`, `Pausa`, `Água`) with a selectable notification icon (`0x02` default, `0x07` WhatsApp, `0x00`, `0x01`).
- **Creative Watchface Studio** — three modes:
  - **Gallery & Presets**: 5 built-in presets (`arch_digital`, `stacked_giant`, `manjaro_tty`, `ultra_minimal`, `photo_hud`) plus your own saved designs in `~/.config/watchgui/designs/` (save / duplicate / delete / import / export JSON).
  - **Visual Editor & Photo**: custom photo wallpaper import (auto `240×284` centre-crop + adjustable darken overlay), background modes, accent palettes, and a per-widget inspector (position, size, font, colour, locale) with live `validate_blueprint()` feedback.
  - **Live preview**: AMOLED bezel frame with a real **blinking `:` simulation** (1 s toggle like the hardware), simulation sliders for time/battery/BPM/steps, and `.bin`/PNG export plus guarded DFU upload.
- **Optional Gemini AI Studio** (key configured in **Preferences → GNOME Keyring**, never logged or committed):
  - Direct **Blueprint JSON** generation and refinement with `gemini-2.5-flash` / `gemini-2.5-pro`, with an automatic validate-and-repair loop.
  - Native **`240×284` wallpaper generation** with `gemini-2.5-flash-image` / `gemini-3.1-flash-image` / `gemini-3-pro-image`.
  - **Zero-cost English Web Prompt Builders** — no API key needed: copy the generated prompt → paste it into Gemini/Claude/ChatGPT on the web → paste the JSON blueprint back into the Studio.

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

System packages required for BlueZ D-Bus (`gi`/`GLib`), image rendering, and the Gemini AI Studio HTTP client:

```sh
sudo pacman -S bluez python-gobject python-pillow python-cryptography python-httpx gtk4 libadwaita
```

> `python-httpx` is imported by `watchgui/ai_designer.py`, so it is required to launch `watchgui` (and to run the AI-designer tests). `libsecret` is optional: without a usable GNOME Keyring the Gemini API key falls back to `~/.config/watchgui/secrets.json` with mode `0600`.

Install the package in editable mode (exposing `watchctl`, `watchd`, `watchgui` and `watchgui-tray`):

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

## Desktop App & GNOME Top-Bar Indicator (`watchgui`)

### `watchgui` — native GTK4 + Libadwaita app (Pulso)

A native GNOME-style application (GTK4 + Libadwaita, no Electron, no Qt), branded **Pulso**, that drives `watchd` over the same Unix socket as the CLI:

- **Dashboard** — live connection state, RSSI, last time sync, a **circular battery ring** (cyan > 50 %, amber 30–50 %, red < 30 %) and a **Pomodoro ring** (work/break/paused colours), Pomodoro controls, plus quick actions (notify, find watch, sync time, pause/resume) and **quick notification chips** (`Build OK`, `Pausa`, `Água`) with a notification-icon selector (`0x02` / `0x07` / `0x00` / `0x01`).
- **Watchface Studio** — three switchable modes:
  - *Gallery & Presets* — the 5 built-in blueprint presets (`arch_digital`, `stacked_giant`, `manjaro_tty`, `ultra_minimal`, `photo_hud`) and your saved designs from `~/.config/watchgui/designs/`, with save / duplicate / delete / import / export.
  - *Visual Editor & Photo* — background mode (`solid` / `gradient` / `grid` / `image`), **custom photo import** (auto `240×284` crop + darken overlay), accent palettes, and a per-widget inspector (position, size, font weight/size, colour, colon style, locale) validated live by `validate_blueprint()`.
  - *Gemini AI Studio* — in-app Blueprint JSON generation/refinement and `240×284` wallpaper generation (optional API key), or the key-free English **Web Prompt Builder** (copy prompt → chat with Gemini/Claude/ChatGPT → paste the JSON back).
  - The **AMOLED bezel preview** shows the design at `240×284` with a real **blinking `:` simulation** and simulation sliders for time/battery/BPM/steps; the compiled `.bin` is cached until the design actually changes. Export both artifacts, or upload through the guarded Realtek DFU path.
- **Tools / History** — package audit details (`validate_package` result, size, alignment, `auth.image_hash`), watchd service status/restart, and a log of past builds and flashes.
- **Preferences (`Ctrl+,`)** — Gemini API key and model selection (`gemini-2.5-flash`/`gemini-2.5-pro` for blueprints, `gemini-2.5-flash-image`/`gemini-3.1-flash-image`/`gemini-3-pro-image` for wallpapers). The key is stored in **GNOME Keyring** (libsecret) with a `0600` local-file fallback, and is never logged, echoed or pre-filled.

The Studio never talks to Bluetooth itself: previews and packaging are pure-Python and headless, and uploads run through the same `RealtekDFUUploader` used by the CLI (`dry_run=True` by default, `0x2799`-only, battery ≥ 30%, `0x03` validation before `0x04`, `watchd` auto-paused and resumed).

```sh
watchgui
```

### `watchgui-tray` — GNOME top-bar indicator

A lightweight indicator that lives in the GNOME top bar and shows connection, battery, and Pomodoro state at a glance:

- Implemented with a **pure Python `Gio.DBus` `StatusNotifierItem`** (`org.kde.StatusNotifierItem` + `com.canonical.dbusmenu`) — **no GTK3 and no `AppIndicator3`/`libappindicator`**.
- Compatible with the standard GNOME `appindicatorsupport@rgcjonas.gmail.com` extension.
- Icon is rendered on the fly with Pillow (cyan = connected, amber = paused or battery < 20 %, gray = offline, red dot = Pomodoro running).
- Menu: status header, start/stop Pomodoro, sync time, find watch, open the Studio, quit.

```sh
watchgui-tray                 # run the indicator
watchgui-tray --once          # dry diagnostic: print label, tooltip and menu, then exit
watchgui-tray --poll-interval 5
```

### Install the desktop entry, icon and tray service

```sh
# Desktop entry (menu entry "WatchCtl", launches `watchgui`)
install -Dm644 desktop/watchgui.desktop ~/.local/share/applications/watchgui.desktop

# Application icon referenced by `Icon=watchgui`
install -Dm644 watchgui/assets/watchgui.svg \
    ~/.local/share/icons/hicolor/scalable/apps/watchgui.svg
gtk-update-icon-cache ~/.local/share/icons/hicolor 2>/dev/null || true
update-desktop-database ~/.local/share/applications 2>/dev/null || true

# Start the indicator automatically with the graphical session
mkdir -p ~/.config/systemd/user
cp systemd/watchgui-tray.service ~/.config/systemd/user/watchgui-tray.service
systemctl --user daemon-reload
systemctl --user enable --now watchgui-tray.service

# Optional: make GNOME actually display StatusNotifierItems
gnome-extensions enable appindicatorsupport@rgcjonas.gmail.com
```

Verify with `systemctl --user status watchgui-tray.service` and `watchgui-tray --once`.

---

## Custom Watchfaces (`0x2799`)

### Declarative Blueprint JSON (`WatchfaceBlueprint`)

Besides the hand-coded palettes below, a watchface can be described as plain JSON (`schema_version = 1`: background mode, decorative shapes, and 1..14 live widget roles) and compiled by `watchface.blueprint.compile_blueprint()` into a verified `0x2799` package. Layout rules (`240×284` bounds, strict `#RRGGBB` colours, **zero** widget overlap) are enforced before anything is compiled, and every package is re-audited with `validate_package(..., raise_on_unsafe=True)`. See [`docs/watchface_format.md`](docs/watchface_format.md) Section 7 for the schema.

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
| `watchface/` | `0x2799` packer/codec, safe Realtek DFU uploader, BlueZ DFU transport, digital & dynamic watchface builders, and the declarative `blueprint.py` compiler |
| `watchgui/` | GTK4 + Libadwaita **Pulso** app (`app.py`, `views/`, `studio_model.py`, `design_gallery.py`, `ai_designer.py`, `secrets_store.py`, `dfu_worker.py`, `client.py`), the pure `Gio.DBus` SNI tray (`tray.py`), CSS and SVG icon |
| `desktop/` | `watchgui.desktop` entry for application menus |
| `tools/` | `btsnoop_hci.log` decoder, BLE protocol probe, visual widget-ID probe |
| `systemd/` | `watchd.service` and `watchgui-tray.service` user units |
| `docs/` | Reverse-engineering specs ([`protocol_findings.md`](docs/protocol_findings.md), [`watchface_format.md`](docs/watchface_format.md)) |
| `tests/` | Offline unit test suite (`unittest`, 379+ tests) |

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
- [`docs/watchface_format.md`](docs/watchface_format.md) — Realtek 1024B header, cracked `auth.image_hash`, `AA BB CC DD` container, `AA 55` RLE codec, live-verified widget ID table, and the declarative `WatchfaceBlueprint` JSON format

# AGENTS.md — Engineering & Reverse-Engineering Context (`teste-watch`)

This repository is a complete, hardware-verified Linux BLE control daemon (`watchd`), CLI (`watchctl`), GTK4 desktop app (`watchgui`, display-branded **Pulso**), GNOME top-bar indicator (`watchgui-tray`), and custom watchface compiler/DFU flasher for the **WearPro `c63C2` (Realtek RTL8762D / `ic_type = 0x09`)** smartwatch.

Read this file first before modifying code, running tests, or interacting with Bluetooth hardware.

---

## 1. Non-Negotiable Anti-Brick Safety Rules

> **CRITICAL HARDWARE FACT:** The `c63C2` flash layout is **SINGLE-BANK with NO fallback** (`d0ff/fff1` reports `image_indicator = 0x0FF0`, confirmed both live and by cross-checking `once-human/bsw051-open-firmware`). Overwriting any system bank (`0x2791` SecureBoot, `0x2792` RomPatch, `0x2793` App, `0x279A` UpperStack) with an incompatible binary causes an **irreversible BLE brick** (requiring case disassembly and UART/SWD soldering).

Every agent and script **MUST** preserve these invariants:

1. **Strict `image_id == 0x2799` ONLY allowlist** (Realtek `AppData6` / custom watchface resource slot). All firmware/bootloader/patch/app IDs must remain hard-blocked with `UnsafeImageError` in both `watchface/packer.py` and `watchface/uploader.py`.
2. **Strict `ic_type == 0x09` ONLY** (Realtek RTL8762D / SBee2). Verified in both the 1024-byte image header and live `d0ff/fff1` pre-flight read.
3. **Battery floor `>= 30%`** verified live via `180f/2a19` before entering OTA mode (`d0ff/ffd1 = 0x01`).
4. **Package size bounds:** `1,088 <= len(pkg) <= 1,048,576` bytes, `len(pkg) == 1024 + payload_len`, and **4-byte payload alignment** (required by Realtek flash writes to avoid `LENGTH_ERROR 0x07`).
5. **Mandatory `0x03` validation gate before `0x04` activation:** DFU cmd `0x04` (Activate Image & Reset) must NEVER be sent unless cmd `0x03 99 27` returns notification `10 03 01` (`status == 0x01`).
6. **Safe-by-default `dry_run=True`:** `RealtekDFUUploader.upload()` defaults to `dry_run=True` (zero BLE writes). Live writes require explicit `dry_run=False, confirm_image_id=0x2799`.
7. **Always pause `watchd` before DFU:** `watchd` holds an active BlueZ connection to `D9:7A:7B:CD:A0:10`. Run `watchctl pause` (or pass `--pause-watchd` to `watchface.bluez_dfu`) before live DFU and `watchctl resume` in `finally`.
8. **Never flash third-party RTL8762D system firmwares** (e.g., `once-human/bsw051-open-firmware` targets Fire-Boltt BSW051 `368×448` QSPI + `CHSC5816` touch, completely incompatible with `c63C2`'s `240×284` hardware).

---

## 2. Target Hardware & Environment

| Property | Verified Value |
| --- | --- |
| Watch Model / Name | WearPro `c63C2` / `Smart Watch` |
| SoC / IC Type | Realtek **RTL8762D** (`SBee2`, `ic_type = 0x09`) |
| BLE MAC / Classic MAC | `D9:7A:7B:CD:A0:10` / `12:A2:00:49:0D:AF` |
| Tested Firmwares | `1.21.97`, `1.23.97` (`RomPatch 0x580ef000`) |
| Display / Preview Resolution | **`240 × 284`** px / **`168 × 200`** px |
| Flash Bank Mode | **Single-bank (`0x0FF0`, no rollback)** |
| Host OS / Python | Manjaro Linux (Arch), Python 3.14, system `gi` (`GLib`/`Gio`), `Pillow`, `cryptography` |
| Desktop GUI Stack | **GTK4 + Libadwaita** (`gtk4`, `libadwaita`) for `watchgui`; **pure `Gio.DBus`** SNI for `watchgui-tray` (GNOME needs only `gnome-shell-extension-appindicator`). **No GTK3, no AppIndicator3** |
| Test Runner | **`python3 -m unittest discover -s tests`** (`pytest` and `bleak` are NOT required) |

---

## 3. Repository Architecture

| Path | Responsibility |
| --- | --- |
| `watchctl/config.py` | Hardware MACs, GATT service/characteristic UUIDs, socket/Pomodoro defaults |
| `watchctl/protocol.py` | Pure WearPro `c1a1`/`c1a2` framing (`0x55 0x20`/`0x30`, CRC-8 `poly=0x1D` ref `0xB8` `init=0xFF`), handshake, time sync, battery, find-watch, notifications (`DEFAULT_NOTIFY_APP_TYPE = 0x02`) |
| `watchctl/ble.py` | Persistent event-driven BlueZ D-Bus GATT client (`GLib`/`Gio`), auto-reconnect, write queue |
| `watchctl/pomodoro.py` | Pure-Python Pomodoro timer state machine |
| `watchctl/daemon.py` | `watchd` systemd user daemon (Unix JSON-line socket `$XDG_RUNTIME_DIR/watchd.sock` + BLE + Pomodoro) |
| `watchctl/cli.py` | `watchctl` thin CLI client (`status`, `notify`, `find`, `run`, `pomodoro`, `sync-time`, `pause`, `resume`) |
| `watchface/packer.py` | Realtek 1024B header builder, **`compute_realtek_image_hash()`**, AES-256-ECB per-ATT-packet crypto, `rtk_dfu_buffer_crc16`, DFU chunking, WearPro `AA BB CC DD` + `AA 55` RGB565-BE raw/RLE codec, `validate_package()` |
| `watchface/uploader.py` | Offline-testable Realtek DFU state machine with anti-brick guardrails and `0x04` immediate-reset tolerance |
| `watchface/bluez_dfu.py` | Live BlueZ D-Bus `DFUTransport` (`BeeTgt` bootloader discovery, `--digital`, `--accent`, `--pause-watchd`, `--live`) |
| `watchface/digital.py` | **Option A — Pure-digital `240×284` Arch-Manjaro Tech Dashboard** (`HH:MM`, blinking `:`, `:SS`, `DD/MM`, weekday, battery `%`, `BPM`, `PASSOS`; palettes: `cyan`, `manjaro`, `amber`, `mono`) |
| `watchface/dynamic.py` | Dynamic analog+tech `240×284` builder + `render_dynamic_composite()` offline layer compositor |
| `watchface/design.py` | Shared typography (`load_font`), theme, chamfered geometry, and static preview renderer |
| `watchface/blueprint.py` | Declarative `WatchfaceBlueprint` JSON compiler (`schema_version = 1`): frozen `BackgroundSpec` / `ShapeSpec` / `WidgetSpec`, `validate_blueprint()` (roles, strict `#RRGGBB` colours, `1..14` widgets, `240×284` bounds, **zero** widget overlap), `render_blueprint_background()` incl. **custom photo background** (`background.type = "image"` → `image_path` + `image_darken` 240×284 centre-crop), and `compile_blueprint()` → audited `0x2799` package (raises `BlueprintValidationError`) |
| `watchgui/app.py` | `watchgui` entry point: **Pulso** native GTK4 + Libadwaita application (`Adw.Application`, `Gtk.ApplicationWindow`, `APP_NAME = "Pulso"`) hosting the Dashboard, Watchface Studio, and Tools/History views plus Preferences (`Ctrl+,`); `APP_ID` stays `io.github.teste_watch.watchgui` |
| `watchgui/client.py` | `WatchdClient` — asynchronous JSON-line IPC client for `$XDG_RUNTIME_DIR/watchd.sock` (thread pool, callbacks re-dispatched via `GLib.idle_add`); the GUI's **only** path to the daemon |
| `watchgui/studio_model.py` | Headless Watchface Studio model: validated `StudioConfig`, LRU build cache, `0x2799` compile + `validate_package()` audit for both palette styles and declarative blueprints (`build_blueprint()`, `render_blueprint_preview_only()`, `render_thumbnail()`), `240×284` composite and `168×200` selector previews, export helpers. **No `gi`/GTK, no Bluetooth** |
| `watchgui/design_gallery.py` | Stdlib-only blueprint library: 5 built-in presets (`arch_digital`, `stacked_giant`, `manjaro_tty`, `ultra_minimal`, `photo_hud`), schema + geometry validation (`check_preset_geometry`, `validate_blueprint`) and the local saved-design gallery `DesignGallery` (`~/.config/watchgui/designs/*.json`, atomic `os.replace` writes, import/export/duplicate). No Pillow, no `gi`, no Bluetooth |
| `watchgui/secrets_store.py` | `SecretStore` — Gemini API key in **GNOME Keyring** (`gi.repository.Secret` / libsecret) with a permission-restricted `~/.config/watchgui/secrets.json` (`0600`, dir `0700`) fallback, plus non-secret prefs (`blueprint_model`, `image_model`, `poll_interval_s` → `~/.config/watchgui/prefs.json`) |
| `watchgui/ai_designer.py` | `GeminiWatchfaceDesigner` — `httpx` Gemini REST client (`:generateContent`, key sent only as `X-Goog-Api-Key`) for Blueprint JSON generation/refinement (`gemini-2.5-flash` / `gemini-2.5-pro`) and native image generation (`gemini-2.5-flash-image` / `gemini-3.1-flash-image` / `gemini-3-pro-image`), with a one-round auto-repair validation loop and sanitized `AIDesignerError`; also the **2 key-free English Web Prompt Builders** (`build_web_blueprint_prompt`, `build_web_image_prompt`) |
| `watchgui/views/preferences.py` | `PreferencesDialog` / `present_preferences()` — `Adw.PreferencesDialog` (fallback `Adw.PreferencesWindow`) for the Gemini API key and model selection; the key is never logged, echoed or pre-filled, and keyring/network work runs in worker threads |
| `watchgui/dfu_worker.py` | Threaded, guarded DFU runner (`DFUWorker`, `DFUProgressEvent`, `DFUJobResult`) wrapping `RealtekDFUUploader`; defaults to `dry_run=True` and optionally pauses/resumes `watchd` around the upload |
| `watchgui/tray.py` | `watchgui-tray` — pure `Gio.DBus` `org.kde.StatusNotifierItem` + `com.canonical.dbusmenu` indicator (no GTK3, no AppIndicator3); Pillow-rendered ARGB32 pixmap icon, `--once` diagnostic mode |
| `watchgui/views/{dashboard,studio,tools,preferences}.py` | GTK4 view modules: Dashboard (circular battery/Pomodoro `RingGauge`s, quick notification chips), Watchface Studio (Gallery & Presets / Visual Editor & Photo / Gemini AI Studio modes, AMOLED bezel preview with blinking-`:` simulation + guarded DFU), Tools/History, and the Gemini Preferences dialog |
| `watchgui/style.css` / `watchgui/assets/watchgui.svg` | Libadwaita CSS overrides and the application/tray SVG icon |
| `desktop/watchgui.desktop` | Desktop entry (`Exec=watchgui`, `Icon=watchgui`, `StartupWMClass=io.github.teste_watch.watchgui`) |
| `systemd/watchgui-tray.service` | User unit for the top-bar indicator (`python3 -m watchgui.tray`, `WantedBy=graphical-session.target`) |
| `tools/parse_btsnoop.py` | Zero-dependency Android `btsnoop_hci.log` -> HCI/L2CAP/ATT decoder |
| `tools/probe_protocol.py` | Interactive BLE protocol probe utility |
| `tools/probe_widgets.py` | Safe `0x2799` visual widget-ID grid generator used to discover unknown `element_type` IDs on hardware |
| `systemd/watchd.service` | User systemd unit (`~/.config/systemd/user/watchd.service`) |
| `docs/protocol_findings.md` | Complete BLE GATT map, `c1a1`/`c1a2` CRC-8 spec, notification `app_type`, and Realtek DFU wire trace |
| `docs/watchface_format.md` | Complete Realtek 1024B header, `auth.image_hash`, `AA BB CC DD` container, `AA 55` RLE, verified widget ID table, and the declarative `WatchfaceBlueprint` JSON schema (§7) |
| `tests/` | 379+ deterministic offline unit tests (never touch Bluetooth or hardware) |

> **Pulso (`watchgui` v2) branding vs. backward compatibility:** the desktop app's display brand is **Pulso** (`APP_NAME = "Pulso"` in `watchgui/app.py`, visible in the window titlebar/wordmark). Everything command-line and system-facing remains **100% backward-compatible** and must not be renamed: the `watchctl`, `watchd`, `watchgui`, `watchgui-tray` entry points, `APP_ID = io.github.teste_watch.watchgui`, the `watchd.service` / `watchgui-tray.service` unit names, `desktop/watchgui.desktop`, and the `$XDG_RUNTIME_DIR/watchd.sock` JSON-line IPC contract.

---

## 4. Hard-Won Protocol & Binary Discoveries (Cheat Sheet)

Full specs live in [`docs/protocol_findings.md`](docs/protocol_findings.md) and [`docs/watchface_format.md`](docs/watchface_format.md). Key facts that save hours of re-discovery:

### 4.1 WearPro Control Channel (`c1a1` / `c1a2`)
- Normal operation uses service `c3e6c1a0-e966-1000-8000-be99c223df6a`: TX on `c1a1` (`write-without-response`), RX on `c1a2` (`notify`). `01ff` (`ff02`/`ff03`) is unused.
- **L1 Frame:** `55 <dir:20|30> <l2_len:u16be> 00 <crc8> <seq:u16be> <L2>`
- **CRC-8:** `poly=0x1D` (reflected `0xB8`), `init=0xFF`, `xorout=0x00`, LSB-first over L2 bytes.
- **Notifications (`06/60`):** `<app_type:u8><utf16le_no_nul>`, max 67 chars (single ATT packet under MTU 247). Live-tested icon IDs: **`0x02`** = clean generic message icon (current default), `0x07` = WhatsApp.

### 4.2 Realtek RTL8762D OTA / DFU (`d0ff` -> `BeeTgt` `6287`)
- Entering OTA (`d0ff/ffd1 = 0x01`) reboots the watch into **`BeeTgt`** (advertising service `6287` under a **different BLE MAC**; `BlueZDFUTransport` removes stale `BeeTgt` BlueZ cache entries and scans fresh for live `BeeTgt` / `6287`).
- **OTA Transport Encryption:** **AES-256-ECB** with the Realtek Bee2 SDK default key:
  `4e46f8c5092b29e29a971a0cd1f610fb1f6763df807a7e70960d4cd3118e601a`
  Applied **per ATT packet** on complete 16-byte blocks only (`(len(pkt) // 16) * 16`); trailing remainder bytes are sent plaintext.
- **DFU Buffers:** Buffer 0 carries image offsets `0x000C..0x07FF` (`2,036 B`), subsequent buffers `2,048 B`, split into `<= 240 B` ATT Write Commands on `6387`. Buffer check (`0x0a`) is 16-bit big-endian word XOR over post-AES wire bytes.
- **CRACKED `auth.image_hash` (`0x0174..0x0193`, 32 bytes):**
  ```python
  auth_hash = hashlib.sha256(img[0x000C:0x0074] + img[0x0194:]).digest()
  ```
  Skips `0x0000..0x000B` (12B `T_IMG_CTRL_HEADER_FORMAT`) and `0x0074..0x0193` (288B `image_signature[256] + image_hash[32]`), while **including** `0x0064..0x0073` (16B `image_mac`) and `0x0194..end`. Leave `crc16 = 0x0000` (`crc16 != 0` modes with XOR-16 and `btxfcs` were all rejected with `0x05` on `0x03`).
- **Cmd `0x04` (Activate & Reset) quirk:** The RTL8762D bootloader resets **immediately** upon receiving `0x04` before returning an ATT Write Response `0x13`. BlueZ may surface `ATT error: 0x0e` / disconnect — `watchface/uploader.py` explicitly treats an immediate disconnect on `0x04` (after `0x03 == 0x01`) as successful activation.

### 4.3 Hardware-Verified WearPro `AA BB CC DD` Widget `element_type` Table (`fw 1.23.97`)
- Container header: `AA BB CC DD` (Big-Endian 64B header + `N × 64B` descriptors + `AA 55` RGB565-BE raw/RLE sprite blobs). `0x0000` is color-key transparent on overlay sprites (use `#080808` / `0x0841` for opaque black on overlays).
- Reuse sprite blobs across widgets via `shared_blob_index` to keep packages small (`~40–60 KB`).
- Confirmed IDs (capture + live `tools/probe_widgets.py` on `fw 1.23.97`):
  - `0x01`: Static background / icon / overlay (1 frame, RLE)
  - `0x04`: Live battery percentage `0..100` (10 frames `0..9`, 2–3 digits)
  - `0x05` / `0x08` / `0x0B`: Analog Hour / Minute / Second hands (1 frame, **RAW**, `extra1=(pivot_x, pivot_y)`)
  - `0x06` / `0x07`: Digital Hour Tens (`H1`) / Units (`H2`) (10 frames `0..9`, single digit each)
  - `0x09` / `0x0A`: Digital Minute Tens (`M1`) / Units (`M2`) (10 frames `0..9`, single digit each)
  - `0x0C` / `0x0D`: Digital Second Tens (`S1`) / Units (`S2`) (10 frames `0..9`, updates every 10s / 1s)
  - `0x0E`: Blinking time separator `:` (2 frames `[lit, blank]`, blinks every 1s)
  - `0x10`: Weekday `SEG..DOM` / `MON..SUN` (7 frames; requires `extra1=data_offset`, `extra2=total_sprite_h << 16`)
  - `0x12`: Month `01..12` (10 frames `0..9`, 2 digits)
  - `0x14`: Day of month `01..31` (10 frames `0..9`, 2 digits)
  - `0x15`: Heart rate `BPM` (11 frames `0..9,-`, up to 3 digits)
  - `0x16`: Steps (11 frames `0..9,-`, up to 5 digits)
  - `0x1B`: Watch selector preview thumbnail (`168 × 200`, 1 frame, RLE)

---

## 5. Common Developer & Agent Workflows

```bash
# 1. Run full offline test suite (379+ tests, <30s, zero Bluetooth)
python3 -m unittest discover -s tests

# 2. Check live watch status / send notification / wrap long command
watchctl status
watchctl notify "Build" "All tests passed"
watchctl run -- python3 -m unittest discover -s tests

# 3. Render digital watchface preview PNG offline (cyan | manjaro | amber | mono)
python3 -m watchface.digital --accent cyan --locale pt \
    --composite-out preview_out/digital_tech_dashboard_composite.png \
    --out preview_out/digital_tech_dashboard_240x284.bin

# 4. Dry-run DFU verification (zero BLE writes)
python3 -m watchface.bluez_dfu --digital --accent cyan --locale pt

# 5. Guarded live DFU flash (auto-pauses and resumes watchd)
python3 -m watchface.bluez_dfu --digital --accent cyan --locale pt --pause-watchd --live

# 6. Desktop app (GTK4 + Libadwaita) and GNOME top-bar indicator
watchgui
watchgui-tray
watchgui-tray --once        # dry diagnostic: print label, tooltip & menu, then exit

# 7. Install desktop entry, icon and tray user unit
install -Dm644 desktop/watchgui.desktop ~/.local/share/applications/watchgui.desktop
install -Dm644 watchgui/assets/watchgui.svg ~/.local/share/icons/hicolor/scalable/apps/watchgui.svg
mkdir -p ~/.config/systemd/user
cp systemd/watchgui-tray.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now watchgui-tray.service
```

### GUI Architecture Notes (`watchgui` / `watchgui-tray`)
- **GTK4 + Libadwaita only.** `watchgui/app.py` is an `Adw.Application`; views under `watchgui/views/` use Libadwaita widgets and `watchgui/style.css`. There is **no GTK3**, no `libappindicator`, and no `AppIndicator3` anywhere in the tree — do not reintroduce them.
- **The tray is pure `Gio.DBus`.** `watchgui/tray.py` exports `org.kde.StatusNotifierItem` at `/StatusNotifierItem` plus `com.canonical.dbusmenu` at `/MenuBar`, owns `org.kde.StatusNotifierItem-<pid>-1`, and registers with `org.kde.StatusNotifierWatcher`. On GNOME this needs only the `appindicatorsupport@rgcjonas.gmail.com` extension (Shell ≥ 45 + `gnome-shell-extension-appindicator`). Icons are rendered with Pillow into SNI ARGB32 pixmaps, so no icon theme is required.
- **Single BLE owner.** Both GUI processes talk to the watch **only** through `watchgui/client.py` → `watchd` Unix socket. They never import `watchctl.ble` or open BlueZ; `watchd` stays the sole GATT client.
- **Studio boundary.** `watchgui/studio_model.py` is headless (no `gi`) and is the canonical compile path for both palette styles and declarative blueprints (`build_blueprint()` → `watchface.blueprint.compile_blueprint()`). UI code consumes `StudioBuildResult`; the direct-compile fallback in `watchgui/views/studio.py` still re-audits every package with `validate_package(..., raise_on_unsafe=True)`, so the anti-brick audit can never be bypassed.
- **Gemini API key security.** The optional Gemini AI Studio key lives only in `watchgui/secrets_store.SecretStore` (GNOME Keyring first, `0600` local-file fallback) and is transmitted exclusively as the `X-Goog-Api-Key` request header by `watchgui/ai_designer.py`. **Never log, print, echo, or commit the key**: `PreferencesDialog` never pre-fills or displays it (persisted keys show as "saved" only), `redact_secret()` masks it in any surfaced text, and `AIDesignerError` messages are sanitized before they leave the client.
- **DFU stays guarded.** Uploads go through `watchgui/dfu_worker.DFUWorker` → `RealtekDFUUploader` with `dry_run=True` by default; live flashing still requires the explicit `0x2799` confirmation, and the worker pauses/resumes `watchd` via `WatchdClient`. Section 1 rules apply unchanged to the GUI.

### Working Conventions for Agents
- Keep all unit tests 100% offline (mock `DFUTransport` / D-Bus; never open Bluetooth sockets in `tests/`).
- GUI/tray tests (`tests/test_watchgui_backend.py`, `tests/test_watchgui_tray.py`, `tests/test_studio_model.py`, `tests/test_design_gallery.py`, `tests/test_blueprint.py`, `tests/test_ai_designer.py`, `tests/test_watchgui_ui.py`) must import `watchgui.*` headlessly: no `gi`, no `Gtk`, no session bus (only `test_watchgui_ui.py` may probe `gi` behind an `ImportError` guard). Test the pure helpers (`format_tray_summary`, `render_sni_icon_pixmap`, `build_menu_items`, `dispatch_menu_action`, `StudioConfig`/`WatchfaceStudioModel`, `DesignGallery`/presets, `validate_blueprint`, `GeminiWatchfaceDesigner` with an `httpx.MockTransport`, `DFUWorker` with a fake transport) instead of widgets.
- Whenever adding a new watchface layout, verify:
  1. `validate_package(pkg, raise_on_unsafe=True)` returns `valid=True, warnings=()`
  2. `len(pkg) % 4 == 0`
  3. Zero bounding-box overlap across all widgets on `240×284`
  4. Visually inspect the rendered `render_dynamic_composite(pkg)` PNG before live flashing.
- Keep `docs/protocol_findings.md`, `docs/watchface_format.md`, and this `AGENTS.md` updated in English whenever new protocol commands, widget IDs, or firmware findings are verified.

<p align="center">
  <img src="docs/media/pulso-banner.png" alt="Pulso — Linux BLE Companion &amp; Watchface Studio" width="840">
</p>

<p align="center">
  <em>A native Linux companion, GNOME top-bar indicator, CLI, and Watchface Studio for the WearPro c63C2 smartwatch.</em>
</p>

<p align="center">
  <a href="#features">Features</a> ·
  <a href="#watchface-studio">Watchface Studio</a> ·
  <a href="#install">Install</a> ·
  <a href="#hardware-safety">Hardware Safety</a> ·
  <a href="CONTRIBUTING.md">Contributing</a> ·
  <a href="LICENSE">MIT License</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Linux-BlueZ-00E5FF?style=flat-square&logo=linux&logoColor=0B1117&labelColor=111827" alt="Linux · BlueZ">
  <img src="https://img.shields.io/badge/UI-GTK4%20%C2%B7%20Libadwaita-4A86CF?style=flat-square&logo=gnome&logoColor=white&labelColor=111827" alt="GTK4 · Libadwaita">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white&labelColor=111827" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Tests-393%2B%20passing-10B981?style=flat-square&labelColor=111827" alt="Tests 393+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square&labelColor=111827" alt="MIT License"></a>
</p>

<p align="center">
  <img src="docs/media/pulso-demo.gif" alt="Pulso live demo: Watchface Studio, AI Blueprint JSON, and guarded 0x2799 DFU flash" width="820">
</p>

---

## Why Pulso

**Pulso** brings full, local-first Linux control to the WearPro `c63C2` (Realtek RTL8762D) smartwatch directly over BlueZ — no Android phone, no proprietary companion app, and no cloud account required. A persistent background BLE daemon (`watchd`) pairs seamlessly with a native GTK4 + Libadwaita desktop app (`pulso`), a pure D-Bus GNOME top-bar indicator (`pulso-tray`), and a scriptable terminal client (`watchctl`). Keep focus with wrist-synced Pomodoro sessions and desktop command notifications that buzz your watch when long builds or test suites finish. When you want to customize the screen, the built-in Watchface Studio compiles, validates, previews, and safely flashes custom `240×284` AMOLED watchfaces straight over Bluetooth.

---

## Features

### Live Dashboard
- **Circular Telemetry Rings:** Real-time battery level and Pomodoro countdown rings alongside live BLE connection status.
- **Quick Notification Chips:** Dispatch test alerts or custom messages straight to the watch display in one click.
- **Instant Watch Actions:** Sync system clock and trigger Find Watch directly from the desktop window.

### GNOME Top-Bar Indicator (`pulso-tray`)
- **Pure D-Bus `StatusNotifierItem`:** Built directly on `Gio.DBus` (`org.kde.StatusNotifierItem` + `com.canonical.dbusmenu`) with Pillow-rendered icons — no GTK3 or legacy AppIndicator3 libraries required.
- **Glanceable Status & Quick Menu:** Shows live battery and Pomodoro state in the GNOME top panel with quick controls to start/stop Pomodoro, sync time, locate your watch, or launch Pulso.

### CLI & Command Wrapper (`watchctl`)
- **Thin Socket Client:** Talks to `watchd` over `$XDG_RUNTIME_DIR/watchd.sock` so your scripts and terminal workflows share one reliable BLE connection.
- **Wrist Alerts for Long Commands:** Wrap any build, migration, or test command with `watchctl run -- <command>` to vibrate your wrist with duration and pass/fail status when it finishes — transparently preserving exit codes and standard I/O.
- **Full Scriptability:** Control `status`, `notify`, `pomodoro`, `sync-time`, `find`, `pause`, and `resume` with human-readable or `--json` output.

---

## Watchface Studio

<p align="center">
  <img src="docs/media/presets-showcase.png" alt="Pulso built-in 240x284 watchface presets" width="840">
</p>

Pulso includes a complete `240×284` AMOLED watchface authoring suite powered by a declarative JSON schema (`WatchfaceBlueprint`) and an audited Realtek `0x2799` binary compiler.

- **5 Built-In Presets & Local JSON Gallery:** Start from five hardware-verified presets (*Arch Cyan Tech Dashboard*, *Stacked Cyber Giant*, *Manjaro Terminal HUD*, *Ultra-Minimal AMOLED*, and *Photo + Digital HUD*). Save, duplicate, and share designs with 1-click **Import / Export `.json`**.
- **Visual Editor & Custom Photo Backgrounds:** Position live hardware widgets (time, blinking `:`, seconds, date, weekday, battery, BPM, steps) and geometric cards with an AMOLED bezel preview, blinking-colon simulation, and real-time `240×284` bounds & zero-overlap checks. Drop in any PNG/JPG photo for automatic `240×284` center-crop with an adjustable darken overlay so live digits remain razor-sharp.
- **AI Watchface Studio:**
  - **In-App Gemini Generation & Refinement:** Describe a watchface or tweak an existing design in plain language to generate validated `WatchfaceBlueprint` JSON (with automatic schema repair) or custom `240×284` AMOLED background artwork. Your optional Gemini API key is stored securely in **GNOME Keyring** (with a `0600` local fallback) and sent exclusively via `X-Goog-Api-Key`.
  - **Key-Free External AI Prompts:** Prefer **Claude**, **ChatGPT**, or **Gemini Web**? Pulso's built-in English prompt builders generate schema-exact blueprint and safe-zone artwork prompts you can copy into any AI chat and import back as `.json` in 1 click.

---

## Install

### 1. System Packages

Pulso uses system GTK4, Libadwaita, PyGObject, and BlueZ packages alongside standard Python libraries.

<details open>
<summary><strong>Arch / Manjaro</strong></summary>

```bash
sudo pacman -S --needed bluez bluez-utils gtk4 libadwaita python-gobject \
  python-pillow python-cryptography python-httpx libsecret \
  gnome-shell-extension-appindicator
```

</details>

<details>
<summary><strong>Ubuntu / Debian</strong></summary>

```bash
sudo apt update && sudo apt install -y bluez libgtk-4-1 libadwaita-1-0 \
  gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-secret-1 python3-gi python3-pil \
  python3-cryptography python3-httpx gnome-shell-extension-appindicator
```

</details>

<details>
<summary><strong>Fedora</strong></summary>

```bash
sudo dnf install -y bluez gtk4 libadwaita libsecret python3-gobject \
  python3-pillow python3-cryptography python3-httpx \
  gnome-shell-extension-appindicator
```

</details>

### 2. Install Pulso

```bash
git clone <repository-url> pulso
cd pulso
pip install --no-build-isolation -e .
```

### 3. Enable Background Daemon, Top-Bar Indicator & Launcher

Start the persistent BLE daemon (`watchd`) as a user service:

```bash
mkdir -p ~/.config/systemd/user
cp systemd/watchd.service ~/.config/systemd/user/
# Adjust WorkingDirectory / ExecStart if needed, then enable:
systemctl --user daemon-reload
systemctl --user enable --now watchd.service
```

Launch **Pulso** and its top-bar indicator directly:

```bash
pulso                  # Open the Pulso GTK4 desktop app
pulso-tray             # Run the GNOME top-bar indicator
pulso-tray --once      # Dry diagnostic: print status summary & menu, then exit
```

Optional desktop launcher (`~/.local/share/applications/pulso.desktop`) and `pulso-tray` autostart unit:

```bash
mkdir -p ~/.local/share/applications
cat <<'EOF' > ~/.local/share/applications/pulso.desktop
[Desktop Entry]
Name=Pulso
Comment=Linux BLE companion and Watchface Studio for WearPro c63C2
Exec=pulso
Terminal=false
Type=Application
Categories=Utility;Settings;GTK;
EOF

cat <<'EOF' > ~/.config/systemd/user/pulso-tray.service
[Unit]
Description=Pulso GNOME Top-Bar Indicator
PartOf=graphical-session.target
After=graphical-session.target watchd.service

[Service]
Type=simple
ExecStart=%h/.local/bin/pulso-tray
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now pulso-tray.service
```

### CLI Cheat Sheet

```bash
# Watch status, clock sync, and Find Watch
watchctl status
watchctl sync-time
watchctl find

# Send a custom notification to your wrist
watchctl notify "Deploy" "Production rollout succeeded"

# Wrap any long-running command (preserves exit code & stdio)
watchctl run -- python3 -m unittest discover -s tests

# Pomodoro focus sessions
watchctl pomodoro start --work 25 --break 5 --cycles 4
watchctl pomodoro status
watchctl pomodoro stop

# Pause / resume watchd BLE ownership manually
watchctl pause
watchctl resume

# Dry-run & guarded live watchface DFU from the terminal
python3 -m watchface.bluez_dfu --digital --accent cyan --locale pt
python3 -m watchface.bluez_dfu --digital --accent cyan --locale pt --pause-watchd --live
```

---

## Hardware Safety

> [!CAUTION]
> **Single-Bank Flash (`0x0FF0`) — No Rollback:** The WearPro `c63C2` (Realtek RTL8762D) uses a single-bank flash layout with no fallback image. Flashing an incompatible binary to any system bank (`0x2791` SecureBoot, `0x2792` RomPatch, `0x2793` App, `0x279A` UpperStack) will **permanently brick BLE**, requiring case disassembly and hardware SWD/UART recovery. Never flash third-party RTL8762D system firmwares.

Pulso enforces strict anti-brick guardrails in both the Watchface Studio DFU worker and the standalone DFU uploader:

| Safety Invariant | Enforced Rule |
| --- | --- |
| **Strict Slot Allowlist** | **`image_id == 0x2799` ONLY** (custom watchface resource slot). All firmware, bootloader, patch, and app IDs raise `UnsafeImageError`. |
| **SoC Verification** | **`ic_type == 0x09` ONLY** (Realtek RTL8762D), verified in both the 1024-byte package header and live GATT pre-flight. |
| **Battery Floor** | Live battery level must be **`>= 30%`** via GATT Battery Service (`180f/2a19`) before entering OTA mode. |
| **Validation Gate** | DFU activation (`0x04`) is **never** sent unless bootloader validation (`0x03 99 27`) returns `status == 0x01`. |
| **Package Integrity** | Enforces `1,088 B <= size <= 1 MiB`, 4-byte payload alignment, and verified SHA-256 `auth.image_hash`. |
| **Safe by Default** | Uploads default to **`dry_run=True`** (zero BLE writes); live flashing requires explicit `0x2799` confirmation and automatically pauses/resumes `watchd`. |

---

## Documentation & Community

| Document | Description |
| --- | --- |
| [Protocol Findings](docs/protocol_findings.md) | Complete BLE GATT map, `c1a1`/`c1a2` CRC-8 framing, notifications, and Realtek DFU wire trace |
| [Watchface Format](docs/watchface_format.md) | Realtek 1024B header, `auth.image_hash`, `AA BB CC DD` / `AA 55` RLE codec, widget IDs, and `WatchfaceBlueprint` schema |
| [Engineering Guide](AGENTS.md) | Architecture map, anti-brick invariants, and developer workflows |
| [Contributing](CONTRIBUTING.md) | Pull request workflow, offline testing guidelines, and coding standards |
| [Code of Conduct](CODE_OF_CONDUCT.md) | Community expectations and enforcement |
| [Security Policy](SECURITY.md) | Reporting vulnerabilities and hardware safety advisories |
| [MIT License](LICENSE) | Licensing terms |

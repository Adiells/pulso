# Contributing to Pulso

Thanks for your interest in Pulso (`watchctl` / `watchgui`) — the native Linux
BLE companion and Watchface Studio for the WearPro `c63C2` (Realtek RTL8762D).

By participating you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).

> [!IMPORTANT]
> This project touches a **single-bank flash with no fallback**. Every
> contribution must preserve the anti-brick invariants described in
> [SECURITY.md](SECURITY.md) and in section 1 of
> [`AGENTS.md`](AGENTS.md). Pull requests that weaken them will be rejected.

---

## 1. Development setup

```sh
git clone git@github.com:Adiells/watchctl.git
cd watchctl
```

System dependencies (pick your distro — full detail in the
[README](README.md#quick-start--installation)):

```sh
# Arch / Manjaro
sudo pacman -S bluez python-gobject python-pillow python-cryptography python-httpx gtk4 libadwaita

# Ubuntu / Debian
sudo apt install bluez python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 \
    python3-pil python3-cryptography python3-httpx

# Fedora
sudo dnf install bluez python3-gobject python3-pillow python3-cryptography \
    python3-httpx gtk4 libadwaita
```

Install the package in editable mode (exposes `watchctl`, `watchd`, `watchgui`,
`watchgui-tray`):

```sh
pip install --user --no-build-isolation -e .
```

Run the daemon while developing:

```sh
systemctl --user enable --now watchd.service
watchctl status
```

No hardware on your desk? That is fine — the entire test suite and the
Watchface Studio are offline by design.

---

## 2. Running the tests

```sh
python3 -m unittest discover -s tests
```

Requirements for every test you add:

- **100% offline.** Never open a Bluetooth socket, never call BlueZ, never
  touch the real `$XDG_RUNTIME_DIR/watchd.sock`. Mock `DFUTransport` and
  `WatchdClient`, or use a fake transport object.
- **Headless.** `watchgui.*` tests must import without `gi`, without `Gtk`,
  and without a session bus. Only `tests/test_watchgui_ui.py` may probe `gi`,
  and only behind an `ImportError` guard.
- **Pure helpers, not widgets.** Test the pure surfaces: `format_tray_summary`,
  `render_sni_icon_pixmap`, `build_menu_items`, `dispatch_menu_action`,
  `StudioConfig` / `WatchfaceStudioModel`, `DesignGallery` / presets,
  `validate_blueprint`, `GeminiWatchfaceDesigner` (with an
  `httpx.MockTransport`), `DFUWorker` (with a fake transport).
- **Deterministic.** No sleeps on wall-clock time, no network, no temp files
  left behind (use `tempfile` / `designs_dir=` overrides).

`pytest` and `bleak` are **not** required by the suite; keep it that way.

---

## 3. Anti-Brick Safety Rules (non-negotiable)

The `c63C2` flash is **single-bank (`0x0FF0`) with no fallback**: writing an
incompatible binary over a system bank bricks the watch irreversibly (UART/SWD
soldering required to recover).

Never weaken these invariants in `watchface/packer.py`, `watchface/uploader.py`,
`watchface/bluez_dfu.py`, or `watchgui/dfu_worker.py`:

1. **`image_id == 0x2799` ONLY** — all other image IDs must keep raising
   `UnsafeImageError`.
2. **`ic_type == 0x09` ONLY** — verified in the 1024-byte header *and* the live
   `d0ff/fff1` pre-flight read.
3. **Battery `>= 30%`** verified live via `180f/2a19` before OTA mode
   (`d0ff/ffd1 = 0x01`).
4. **Package bounds** `1,088 <= len(pkg) <= 1,048,576`, `len(pkg) == 1024 +
   payload_len`, and 4-byte payload alignment.
5. **`0x03` gate before `0x04`** — activation is sent only after
   `0x03 99 27` returns `10 03 01`.
6. **Safe default** — `RealtekDFUUploader.upload()` stays `dry_run=True`;
   live writes need `dry_run=False, confirm_image_id=0x2799`.
7. **`watchd` ownership** — always pause the daemon before a live DFU and
   resume it in a `finally` block.
8. **Never flash third-party RTL8762D system firmwares** from other devices.

Any new test that covers these paths must stay offline (mock the transport).

---

## 4. Submitting a new watchface preset

1. Add your preset dictionary to `BUILTIN_PRESETS` in
   [`watchgui/design_gallery.py`](watchgui/design_gallery.py) (and to
   `BUILTIN_PRESET_ORDER` if it should appear in the gallery).
2. Respect the schema: `schema_version = 1`, strict `#RRGGBB` colours, at most
   14 widgets, every widget bbox fully inside `240×284`, and **zero** widget
   overlap. `check_preset_geometry()` and `validate_blueprint()` must return no
   errors.
3. Add/extend a case in `tests/test_design_gallery.py` asserting your preset
   validates and compiles.
4. Verify the compiled package offline:

   ```sh
   python3 - <<'PY'
   from watchface.blueprint import WatchfaceBlueprint, compile_blueprint
   from watchface.dynamic import render_dynamic_composite
   from watchface.packer import validate_package
   from watchgui.design_gallery import get_builtin_preset

   pkg = compile_blueprint(WatchfaceBlueprint.from_dict(get_builtin_preset("my_preset")))
   print(validate_package(pkg, raise_on_unsafe=True))
   render_dynamic_composite(pkg).save("preview_out/my_preset.png")
   PY
   ```

5. Confirm, by eye, that the rendered `render_dynamic_composite()` PNG looks
   right before anyone flashes it, and include the preview in your PR
   description.
6. Never ship a preset that overlaps widgets, exceeds `240×284`, or requires a
   non-`0x2799` image ID.

---

## 5. Documentation

Keep the docs in sync with the code — this project is heavily read by humans
*and* agents:

- [`AGENTS.md`](AGENTS.md) — architecture, safety invariants, cheat sheet
- [`docs/protocol_findings.md`](docs/protocol_findings.md) — new verified GATT
  commands, CRC framing, notification `app_type`, DFU wire traces
- [`docs/watchface_format.md`](docs/watchface_format.md) — header layout,
  verified widget `element_type` IDs, blueprint schema
- [`README.md`](README.md) — user-facing features and quick start

New protocol commands, widget IDs, or firmware findings must be **verified on
hardware** before they are documented as fact.

---

## 6. Pull request guidelines

- **One change per PR.** Keep diffs focused; unrelated refactors go elsewhere.
- **Title style:** `feat(watchgui): …`, `fix(watchctl): …`, `docs: …`,
  `test(watchface): …`.
- **Fill out the PR template checklist.** Every box must be true (or the PR is
  not ready).
- **Never commit secrets.** No Gemini API keys, no `.secrets.json`, no personal
  `~/.config/watchgui/` files. Keys live in the GNOME Keyring / a `0600` file
  on the user's machine only.
- **Never commit generated binaries by accident.** Preview `.bin`/`.png`
  artifacts belong in `preview_out/` (git-ignored) or `docs/media/` when they
  are intentionally shipped documentation assets.
- **Tests must pass before review:**

  ```sh
  python3 -m unittest discover -s tests
  ```

- **Update docs** for anything user-visible (new CLI flag, new preset, new
  safety behaviour).

### Good first contributions

- New validated watchface presets (see section 4)
- Additional offline tests for `watchface/blueprint.py` or `watchctl/pomodoro.py`
- Documentation and translation improvements
- Tray/CLI ergonomics and output formatting

Questions? Open a `feature_request`-style discussion issue, or read
[`AGENTS.md`](AGENTS.md) first — it answers most of them.

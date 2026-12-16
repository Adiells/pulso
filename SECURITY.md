# Security Policy

## Supported versions

| Version / branch | Supported |
| --- | --- |
| `main` (latest) | ✅ |
| Older commits / forks | ❌ — please update before reporting |

Pulso is a bleeding-edge reverse-engineering project with no tagged releases
yet: security fixes land on `main` only.

---

## 1. Reporting a vulnerability

**Please do not open a public issue for a security problem.**

1. Report it privately through GitHub's
   [private vulnerability reporting](https://github.com/Adiells/watchctl/security/advisories/new)
   (preferred), or contact the maintainer through the contact channels on the
   [maintainer's GitHub profile](https://github.com/Adiells) if advisory
   reporting is unavailable.
2. Include: affected file/commit, reproduction steps, impact, and whether the
   issue is already public.
3. You should receive an acknowledgement within **7 days**. A fix or
   mitigation plan follows once the issue is reproduced.
4. Please allow reasonable time for a fix before any public disclosure; we are
   happy to coordinate a disclosure date with you.

### What is in scope

- Bypasses of the Realtek DFU guardrails (`0x2799` allowlist, `ic_type`
  checks, battery floor, `0x03` → `0x04` gating) that could brick hardware
- Gemini API key disclosure (log/echo/commit leakage) or insecure storage
- `$XDG_RUNTIME_DIR/watchd.sock` IPC issues (unauthenticated commands, local
  privilege/DoS problems for the user session)
- Path traversal, unsafe deserialization, or command injection in blueprint
  import/export, photo import, and `watchctl run --`

### What is out of scope

- Denial of service against the watch itself (BLE jamming, RF range)
- Issues that require a physically compromised host or root on the host
- Third-party RTL8762D firmwares flashed by hand with other tools
- Missing hardening on a development machine used only for offline previews

---

## 2. Gemini API key security guarantees

The optional Gemini AI Studio key is treated as a secret at every layer:

- **Storage**: GNOME Keyring via `gi.repository.Secret` (libsecret) first; a
  permission-restricted local fallback (`~/.config/watchgui/secrets.json`,
  file mode `0600`, directory `0700`) only when no keyring is available
  (`watchgui/secrets_store.py`).
- **Transport**: sent **only** as the `X-Goog-Api-Key` HTTP request header by
  `watchgui/ai_designer.py` to `generativelanguage.googleapis.com` over TLS.
  It is never placed in a URL, a prompt, a blueprint, or a log line.
- **Never logged, echoed, or pre-filled**: `PreferencesDialog` never displays
  an existing key (persisted keys surface as "saved" only), `redact_secret()`
  masks it in any surfaced text, and `AIDesignerError` messages are sanitized
  before they leave the client.
- **Never committed**: no key material belongs in the repository, in issue
  templates, in exported blueprint JSON, or in `docs/media/`. If you find a
  key committed anywhere, treat it as compromised, revoke it at Google AI
  Studio, and report it privately here.
- **Optional by design**: the whole Studio (presets, visual editor, photo
  wallpapers, export, DFU) works with **no API key at all**; the key-free web
  prompt fallback never transmits anything by itself.

---

## 3. Hardware anti-brick invariants

The WearPro `c63C2` (Realtek RTL8762D, `ic_type = 0x09`) has a **single-bank
flash layout with no fallback** (`image_indicator = 0x0FF0`). Overwriting a
system bank (`0x2791` SecureBoot, `0x2792` RomPatch, `0x2793` App, `0x279A`
UpperStack) with an incompatible binary produces an **irreversible BLE brick**
(case disassembly + UART/SWD soldering to recover).

These are security invariants of this project, not suggestions:

1. Strict **`image_id == 0x2799` only**; every other image ID raises
   `UnsafeImageError` in `watchface/packer.py` and `watchface/uploader.py`.
2. Strict **`ic_type == 0x09` only**, checked in the 1024-byte header and in
   the live `d0ff/fff1` pre-flight read.
3. Battery floor **`>= 30%`** verified live via `180f/2a19` before OTA entry.
4. Package size/alignment bounds (`1,088 <= len(pkg) <= 1,048,576`,
   `len(pkg) == 1024 + payload_len`, 4-byte payload alignment).
5. The **`0x03` validation gate** (`10 03 01`) must pass before `0x04`
   (activate & reset) is ever sent.
6. `RealtekDFUUploader.upload()` defaults to **`dry_run=True`**; live writes
   require `dry_run=False, confirm_image_id=0x2799`.
7. `watchd` is paused and resumed around every live DFU.

Any pull request that relaxes one of these rules — even "temporarily", even
behind a flag — is a security regression and will be rejected. See
[`AGENTS.md`](AGENTS.md) §1 for the full rationale and hardware evidence.

---

## 4. Safe defaults worth keeping

- All 391+ unit tests are offline; nothing in `tests/` opens Bluetooth.
- The GUI and tray never import `watchctl.ble`: `watchd` stays the single BLE
  owner, so a compromised UI cannot bypass the daemon's guards.
- Notifications are truncated to `DEFAULT_NOTIFY_MAX_CHARS = 67` so each one fits a single ATT packet (MTU 247) under any firmware.
- Exported blueprint JSON is validated (`validate_blueprint`) and every
  compiled package is re-audited (`validate_package(..., raise_on_unsafe=True)`).

Thank you for helping keep Pulso — and the watches of everyone who uses it —
safe.

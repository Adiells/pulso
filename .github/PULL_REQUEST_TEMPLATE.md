## Summary

<!-- What does this PR change, and why? Link the issue it closes (Closes #NN). -->

## Type of change

- [ ] Bug fix (`fix(...)`)
- [ ] New feature (`feat(...)`)
- [ ] Watchface preset / visual asset
- [ ] Documentation only (`docs: ...`)
- [ ] Tests only (`test: ...`)

## Checklist

- [ ] `python3 -m unittest discover -s tests` passes with **0 failures**
- [ ] Tests stay **100% offline** — no Bluetooth sockets, no BlueZ calls, no
      session bus, no real `watchd.sock` (mock transports / D-Bus)
- [ ] No `gi` / `Gtk` imports in headless `watchgui.*` tests (only
      `tests/test_watchgui_ui.py`, behind an `ImportError` guard)
- [ ] **Anti-brick invariants preserved**: `image_id == 0x2799` only,
      `ic_type == 0x09` only, battery `>= 30%`, `0x03` gate before `0x04`,
      `dry_run=True` default — nothing weakened, no new flash path
- [ ] No secrets committed (Gemini API keys, `secrets.json`, keyring dumps)
- [ ] Docs updated where needed (`README.md`, `AGENTS.md`,
      `docs/protocol_findings.md`, `docs/watchface_format.md`)
- [ ] New/changed behaviour covered by tests, and preview PNGs attached for
      any watchface change

## Hardware verification (DFU / protocol changes only)

<!-- Fill in, or write N/A. Battery level, firmware version, dry-run + live results. -->

- Firmware / battery:
- Dry-run result:
- Live flash result (if any):

## Screenshots / previews

<!-- GUI changes and watchface renders: before/after images. -->

---
name: Bug report
about: Report a crash, wrong behaviour, or hardware-safety problem in watchctl / watchd / watchgui / watchgui-tray
title: ''
labels: bug
assignees: ''
---

## Describe the bug

A clear and concise description of what is wrong.

## Environment

- OS / distro & version:
- Python version (`python3 --version`):
- Install method (`pip install -e .`, distro package, git checkout):
- Pulso component: `watchctl` / `watchd` / `watchgui` / `watchgui-tray` / `watchface` CLI
- Commit or tag (`git rev-parse --short HEAD`):

## Watch hardware (if relevant)

- Model / firmware version:
- BLE MAC (optional):

## Steps to reproduce

1.
2.
3.

## Expected behaviour

## Actual behaviour

## Logs / output

```text
paste `systemctl --user status watchd.service`, `watchgui-tray --once`,
`watchctl status --json`, stack traces, or journalctl output here
(remove MAC addresses and any API keys first)
```

## Anti-brick safety check

- [ ] This report does **not** involve flashing a non-`0x2799` image
- [ ] If it concerns a DFU failure: battery was `>= 30%` and `watchd` was paused
- [ ] I have read the safety rules in [SECURITY.md](../../SECURITY.md)

## Additional context

Screenshots, preview PNGs, or anything else that helps.

---
name: Feature request
about: Suggest an improvement to the CLI, the daemon, the tray, or the Watchface Studio
title: ''
labels: enhancement
assignees: ''
---

## Problem

What is painful or missing today?

## Proposed solution

What would you like to happen? Be as specific as you can (CLI flags, UI
locations, data shown, defaults).

## Alternatives considered

Other approaches you thought about, and why they fall short.

## Design / affected area

- [ ] `watchctl` CLI
- [ ] `watchd` daemon / BLE protocol
- [ ] `watchgui-tray` top-bar indicator
- [ ] `watchgui` (Pulso) — Dashboard
- [ ] `watchgui` — Watchface Studio (presets / editor / AI Studio)
- [ ] `watchface` compiler / packer / DFU
- [ ] Documentation

## Hardware safety impact

Does this change anything about what gets written to the watch?

- [ ] No — nothing about the DFU path changes
- [ ] Yes — describe how the `0x2799` / `ic_type == 0x09` / battery `>= 30%` /
      `0x03`-before-`0x04` invariants are preserved here:

## Additional context

Mock-ups, screenshots, links to similar features in other tools.

---
name: Watchface preset
about: Propose a new built-in 240x284 watchface preset for the Studio gallery
title: 'preset: '
labels: watchface
assignees: ''
---

## Preset identity

- **Slug** (`arch_digital`-style, lowercase snake_case):
- **Display name** (shown under the card in the gallery):
- **One-line description**:

## Concept

What is the aesthetic / story of this face? (e.g. "brutalist monospace terminal
for the Arch crowd", "amber aviation instrument cluster")

## Layout

- **Background**: `solid` / `gradient` / `grid` / `image` (+ colours):
- **Accent palette**:
- **Widgets** (role, x, y, w, h, font size, colour) — max 14, zero overlap:

| Role | x | y | w | h | Font | Colour |
| --- | --- | --- | --- | --- | --- | --- |
| | | | | | | |

## Preview

Attach the offline render (no Bluetooth needed):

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

- [ ] `validate_blueprint()` returns no errors
- [ ] `check_preset_geometry()` passes (all bboxes inside `240×284`)
- [ ] Zero widget bounding-box overlaps
- [ ] `validate_package(..., raise_on_unsafe=True)` → `valid=True`, `warnings=()`
- [ ] `len(pkg) % 4 == 0`
- [ ] I visually inspected `render_dynamic_composite(pkg)`

## Safety

- [ ] The preset compiles to `image_id == 0x2799` only and needs no DFU
      changes ([SECURITY.md](../../SECURITY.md))
- [ ] I read the preset submission guide in
      [CONTRIBUTING.md](../../CONTRIBUTING.md#4-submitting-a-new-watchface-preset)

## Additional context

Colour swatches, references, or notes about fonts.

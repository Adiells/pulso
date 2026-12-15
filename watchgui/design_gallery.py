"""Built-in blueprint presets and a local saved-design gallery.

This module is the pure-Python, headless "design library" behind the Watchface
Studio gallery view. It is deliberately **stdlib-only** (no ``Pillow``,
``gi``/``Gtk``, BlueZ or Bluetooth) and knows nothing about
:mod:`watchface.packer`, so it can be imported by the GUI, by tests and by
scripts alike.

It owns two things:

* :data:`BUILTIN_PRESETS` — five hand-crafted, non-overlapping ``240x284``
  blueprint dictionaries (Arch Cyan Tech Dashboard, Stacked Cyber Giant,
  Manjaro Terminal HUD, Ultra-Minimal AMOLED and Photo + Digital HUD), all
  expressed in the exact JSON schema consumed by
  ``watchface.blueprint.WatchfaceBlueprint.from_dict`` in Wave 2.
* :class:`DesignGallery` — CRUD over user-saved JSON designs stored in
  ``~/.config/watchgui/designs`` (overridable via ``designs_dir`` so tests
  never touch the real home directory).

Schema (``schema_version = 1``)::

    {
      "schema_version": 1,
      "name": "...", "description": "...",
      "background": {"type": "solid|gradient|grid|image", ...},
      "shapes":   [{"kind": "line|rect|rounded_rect|chamfer_card|circle|"
                             "ruler|led_bar|text|icon", ...}],
      "widgets":  [{"role": "hour_tens|...|steps", "x": 0, "y": 0,
                    "w": 10, "h": 16, ...}],
    }

Layout invariants enforced by :func:`check_preset_geometry` and
:func:`validate_blueprint` (and re-checked for every built-in preset by
``tests/test_design_gallery.py``):

* at most ``MAX_WIDGETS`` (14) widgets,
* every widget packed ``bbox`` fully inside ``0..WATCH_WIDTH`` x
  ``0..WATCH_HEIGHT``,
* **zero** axis-aligned bounding-box overlap between any two widgets,
* every colour a strict ``#RRGGBB`` hex string.

:func:`make_photo_blueprint` turns the ``photo_hud`` preset into a concrete
design bound to a user photo (``background.image_path`` +
``background.image_darken``), and :func:`to_watchface_blueprint` is the lazy
Wave 2 bridge into ``watchface.blueprint.WatchfaceBlueprint.from_dict``.

Widget ``bbox`` widths honour the hardware reality of multi-digit WearPro
elements (see ``docs/watchface_format.md``): ``day``/``month`` render two
digits, ``battery``/``heart_rate`` up to three and ``steps`` up to five, so the
blueprint ``w`` is a *per-digit* width multiplied by
:data:`WIDGET_BBOX_MULTIPLIERS`.

Nothing in this module touches Bluetooth or talks to hardware.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unicodedata
from copy import deepcopy
from pathlib import Path
from typing import Any

__all__ = [
    "BACKGROUND_TYPES",
    "BUILTIN_PRESETS",
    "BUILTIN_PRESET_ORDER",
    "COLON_STYLES",
    "DEFAULT_DESIGNS_DIR",
    "FONT_WEIGHTS",
    "MAX_WIDGETS",
    "SCHEMA_VERSION",
    "SHAPE_KINDS",
    "WATCH_HEIGHT",
    "WATCH_WIDTH",
    "WIDGET_BBOX_MULTIPLIERS",
    "WIDGET_ROLES",
    "DesignGallery",
    "check_preset_geometry",
    "default_background",
    "default_blueprint",
    "default_shape",
    "default_widget",
    "get_builtin_preset",
    "make_photo_blueprint",
    "slugify",
    "to_watchface_blueprint",
    "validate_blueprint",
    "widget_bbox",
]

# --- Schema constants -------------------------------------------------------

SCHEMA_VERSION: int = 1

WATCH_WIDTH: int = 240
WATCH_HEIGHT: int = 284

MAX_WIDGETS: int = 14

BACKGROUND_TYPES: tuple[str, ...] = ("solid", "gradient", "grid", "image")

SHAPE_KINDS: tuple[str, ...] = (
    "line",
    "rect",
    "rounded_rect",
    "chamfer_card",
    "circle",
    "ruler",
    "led_bar",
    "text",
    "icon",
)

WIDGET_ROLES: tuple[str, ...] = (
    "hour_tens",
    "hour_units",
    "minute_tens",
    "minute_units",
    "colon_blink",
    "second_tens",
    "second_units",
    "battery",
    "weekday",
    "day",
    "month",
    "heart_rate",
    "steps",
)

#: How many digits a hardware element spans; a widget's visual width is
#: ``w * multiplier``. Mirrors the verified WearPro ``element_type`` table.
WIDGET_BBOX_MULTIPLIERS: dict[str, int] = {
    "day": 2,
    "month": 2,
    "battery": 3,
    "heart_rate": 3,
    "steps": 5,
}

#: Font weights supported by :func:`watchface.design.load_font`.
FONT_WEIGHTS: tuple[str, ...] = ("light", "regular", "medium", "bold")

#: Default colon style for a blinking separator widget.
COLON_STYLES: tuple[str, ...] = ("square", "round", "dots")

DEFAULT_DESIGNS_DIR: Path = Path.home() / ".config" / "watchgui" / "designs"

_BACKGROUND_KEYS: tuple[str, ...] = (
    "type",
    "color_top",
    "color_bottom",
    "grid_color",
    "grid_step",
    "image_path",
    "image_darken",
    "brackets_color",
)

_SHAPE_KEYS: tuple[str, ...] = (
    "kind",
    "x0",
    "y0",
    "x1",
    "y1",
    "color",
    "fill",
    "border",
    "width",
    "radius",
    "chamfer",
    "text",
    "font_size",
    "font_weight",
    "icon_name",
    "segments",
    "lit_segments",
)

_WIDGET_KEYS: tuple[str, ...] = (
    "role",
    "x",
    "y",
    "w",
    "h",
    "font_size",
    "font_weight",
    "color",
    "outline_color",
    "fill_color",
    "colon_style",
    "locale",
)

_BLUEPRINT_KEYS: tuple[str, ...] = (
    "schema_version",
    "name",
    "description",
    "background",
    "shapes",
    "widgets",
)

_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_SLUG_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def _is_hex(value: Any) -> bool:
    """Return ``True`` for a strict ``#RRGGBB`` colour string."""
    return isinstance(value, str) and _HEX_RE.match(value) is not None


def _is_int(value: Any) -> bool:
    """Return ``True`` for real integers (``bool`` is rejected)."""
    return isinstance(value, int) and not isinstance(value, bool)


# --- Schema factories -------------------------------------------------------


def default_background() -> dict[str, Any]:
    """Return a fresh schema-complete ``solid`` (AMOLED black) background."""
    return {
        "type": "solid",
        "color_top": "#000000",
        "color_bottom": "#000000",
        "grid_color": "#0D1A22",
        "grid_step": 16,
        "image_path": None,
        "image_darken": 0.45,
        "brackets_color": "#0096A8",
    }


def default_shape(kind: str = "line", **overrides: Any) -> dict[str, Any]:
    """Return a fresh schema-complete shape descriptor of ``kind``."""
    shape: dict[str, Any] = {
        "kind": kind,
        "x0": 0,
        "y0": 0,
        "x1": 0,
        "y1": 0,
        "color": "#00E5FF",
        "fill": None,
        "border": None,
        "width": 1,
        "radius": 6,
        "chamfer": 8,
        "text": "",
        "font_size": 10,
        "font_weight": "bold",
        "icon_name": "",
        "segments": 10,
        "lit_segments": 0,
    }
    shape.update(overrides)
    return shape


def default_widget(role: str = "hour_tens", **overrides: Any) -> dict[str, Any]:
    """Return a fresh schema-complete widget descriptor for ``role``."""
    widget: dict[str, Any] = {
        "role": role,
        "x": 0,
        "y": 0,
        "w": 10,
        "h": 16,
        "font_size": 14,
        "font_weight": "bold",
        "color": "#F4F8FF",
        "outline_color": None,
        "fill_color": None,
        "colon_style": "square",
        "locale": "pt",
    }
    widget.update(overrides)
    return widget


def default_blueprint(
    name: str = "Untitled",
    description: str = "",
) -> dict[str, Any]:
    """Return a fresh, empty (but schema-valid) blueprint dictionary."""
    return {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "description": description,
        "background": default_background(),
        "shapes": [],
        "widgets": [],
    }


def widget_bbox(widget: dict[str, Any]) -> tuple[int, int, int, int]:
    """Return the packed ``(x0, y0, x1, y1)`` box of one widget.

    The width is ``w * WIDGET_BBOX_MULTIPLIERS[role]`` so multi-digit hardware
    elements reserve the full space they actually paint. Unknown roles (and
    non-dict widgets) fall back to a 1x multiplier.
    """
    if not isinstance(widget, dict):
        return (0, 0, 0, 0)
    role = widget.get("role")
    mult = WIDGET_BBOX_MULTIPLIERS.get(role, 1) if isinstance(role, str) else 1
    x = widget.get("x", 0)
    y = widget.get("y", 0)
    w = widget.get("w", 0)
    h = widget.get("h", 0)
    if not all(_is_int(v) for v in (x, y, w, h)):
        return (0, 0, 0, 0)
    return (x, y, x + mult * w, y + h)


# --- Validation -------------------------------------------------------------


def check_preset_geometry(bp_dict: dict) -> list[str]:
    """Return a list of geometry errors for ``bp_dict`` (``[]`` when valid).

    Checks, in order:

    1. at most :data:`MAX_WIDGETS` widgets,
    2. every widget is a dict with a known ``role``, positive integer
       ``x/y/w/h``, strict ``#RRGGBB`` colours, a recognised font weight and a
       recognised colon style,
    3. every packed bounding box lies fully inside ``240x284``,
    4. no two packed bounding boxes overlap (touching edges are allowed).

    The function never raises and never mutates its input.
    """
    errors: list[str] = []

    if not isinstance(bp_dict, dict):
        return [f"blueprint must be a dict, got {type(bp_dict).__name__}"]

    widgets = bp_dict.get("widgets")
    if not isinstance(widgets, list):
        return ["blueprint['widgets'] must be a list"]

    if len(widgets) > MAX_WIDGETS:
        errors.append(
            f"too many widgets: {len(widgets)} > MAX_WIDGETS ({MAX_WIDGETS})"
        )

    boxes: list[tuple[int, tuple[int, int, int, int], str]] = []
    for idx, widget in enumerate(widgets):
        if not isinstance(widget, dict):
            errors.append(f"widget[{idx}] must be a dict, got {type(widget).__name__}")
            continue

        role = widget.get("role")
        if role not in WIDGET_ROLES:
            errors.append(f"widget[{idx}] has unknown role {role!r}")
            continue

        label = f"widget[{idx}] ({role})"

        coords = [widget.get(key) for key in ("x", "y", "w", "h")]
        if not all(_is_int(value) for value in coords):
            errors.append(f"{label} requires integer x/y/w/h, got {coords!r}")
            continue

        x, y, w, h = coords
        if w <= 0 or h <= 0:
            errors.append(f"{label} requires positive w and h, got w={w} h={h}")
            continue

        if not _is_hex(widget.get("color")):
            errors.append(f"{label} has invalid color {widget.get('color')!r}")
        for key in ("outline_color", "fill_color"):
            value = widget.get(key)
            if value is not None and not _is_hex(value):
                errors.append(f"{label} has invalid {key} {value!r}")

        weight = widget.get("font_weight")
        if weight not in FONT_WEIGHTS:
            errors.append(f"{label} has invalid font_weight {weight!r}")

        font_size = widget.get("font_size")
        if not _is_int(font_size) or font_size <= 0:
            errors.append(f"{label} has invalid font_size {font_size!r}")

        if widget.get("colon_style") not in COLON_STYLES:
            errors.append(
                f"{label} has invalid colon_style {widget.get('colon_style')!r}"
            )

        x0, y0, x1, y1 = widget_bbox(widget)
        if x0 < 0 or y0 < 0 or x1 > WATCH_WIDTH or y1 > WATCH_HEIGHT:
            errors.append(
                f"{label} bbox ({x0},{y0})..({x1},{y1}) is outside "
                f"0..{WATCH_WIDTH} x 0..{WATCH_HEIGHT}"
            )
            continue
        boxes.append((idx, (x0, y0, x1, y1), role))

    for i in range(len(boxes)):
        idx_a, box_a, role_a = boxes[i]
        for j in range(i + 1, len(boxes)):
            idx_b, box_b, role_b = boxes[j]
            ax0, ay0, ax1, ay1 = box_a
            bx0, by0, bx1, by1 = box_b
            if ax0 < bx1 and bx0 < ax1 and ay0 < by1 and by0 < ay1:
                errors.append(
                    f"widget[{idx_a}] ({role_a}) {box_a} overlaps "
                    f"widget[{idx_b}] ({role_b}) {box_b}"
                )

    return errors


def validate_blueprint(bp_dict: dict) -> list[str]:
    """Return every schema *and* geometry error for ``bp_dict``.

    This is the dict-level contract Wave 2's
    ``WatchfaceBlueprint.from_dict`` can rely on. It never raises, never
    mutates its input and returns ``[]`` for a valid blueprint.
    """
    if not isinstance(bp_dict, dict):
        return [f"blueprint must be a dict, got {type(bp_dict).__name__}"]

    errors: list[str] = []

    for key in _BLUEPRINT_KEYS:
        if key not in bp_dict:
            errors.append(f"blueprint is missing required key {key!r}")

    version = bp_dict.get("schema_version")
    if version != SCHEMA_VERSION:
        errors.append(
            f"unsupported schema_version {version!r}; expected {SCHEMA_VERSION}"
        )

    name = bp_dict.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append("blueprint['name'] must be a non-empty string")

    description = bp_dict.get("description")
    if not isinstance(description, str):
        errors.append("blueprint['description'] must be a string")

    # -- background ---------------------------------------------------------
    background = bp_dict.get("background")
    if not isinstance(background, dict):
        errors.append("blueprint['background'] must be a dict")
    else:
        for key in _BACKGROUND_KEYS:
            if key not in background:
                errors.append(f"background is missing required key {key!r}")

        bg_type = background.get("type")
        if bg_type not in BACKGROUND_TYPES:
            errors.append(
                f"background['type'] {bg_type!r} not in {list(BACKGROUND_TYPES)}"
            )

        for key in ("color_top", "color_bottom", "grid_color", "brackets_color"):
            if not _is_hex(background.get(key)):
                errors.append(f"background[{key!r}] is not a #RRGGBB colour")

        grid_step = background.get("grid_step")
        if not _is_int(grid_step) or grid_step <= 0:
            errors.append(f"background['grid_step'] must be a positive int")

        image_path = background.get("image_path")
        if image_path is not None and not isinstance(image_path, str):
            errors.append("background['image_path'] must be None or a string")

        darken = background.get("image_darken")
        if (
            not isinstance(darken, (int, float))
            or isinstance(darken, bool)
            or not 0.0 <= float(darken) <= 1.0
        ):
            errors.append("background['image_darken'] must be a float in 0.0..1.0")

    # -- shapes -------------------------------------------------------------
    shapes = bp_dict.get("shapes")
    if not isinstance(shapes, list):
        errors.append("blueprint['shapes'] must be a list")
    else:
        for idx, shape in enumerate(shapes):
            if not isinstance(shape, dict):
                errors.append(f"shape[{idx}] must be a dict")
                continue
            for key in _SHAPE_KEYS:
                if key not in shape:
                    errors.append(f"shape[{idx}] is missing required key {key!r}")
            kind = shape.get("kind")
            if kind not in SHAPE_KINDS:
                errors.append(f"shape[{idx}] has unknown kind {kind!r}")
            if not all(_is_int(shape.get(key)) for key in ("x0", "y0", "x1", "y1")):
                errors.append(f"shape[{idx}] requires integer x0/y0/x1/y1")
            if not _is_hex(shape.get("color")):
                errors.append(f"shape[{idx}] has invalid color {shape.get('color')!r}")
            for key in ("fill", "border"):
                value = shape.get(key)
                if value is not None and not _is_hex(value):
                    errors.append(f"shape[{idx}] has invalid {key} {value!r}")
            if not _is_int(shape.get("width")) or shape.get("width") < 1:
                errors.append(f"shape[{idx}] requires width >= 1")
            if not isinstance(shape.get("text"), str):
                errors.append(f"shape[{idx}] requires string text")
            if shape.get("font_weight") not in FONT_WEIGHTS:
                errors.append(
                    f"shape[{idx}] has invalid font_weight {shape.get('font_weight')!r}"
                )

    # -- widgets ------------------------------------------------------------
    widgets = bp_dict.get("widgets")
    if isinstance(widgets, list):
        for idx, widget in enumerate(widgets):
            if not isinstance(widget, dict):
                errors.append(f"widget[{idx}] must be a dict")
                continue
            for key in _WIDGET_KEYS:
                if key not in widget:
                    errors.append(f"widget[{idx}] is missing required key {key!r}")
            if not isinstance(widget.get("locale"), str):
                errors.append(f"widget[{idx}] requires string locale")

    errors.extend(check_preset_geometry(bp_dict))
    return errors


# --- Built-in presets -------------------------------------------------------

CYAN = "#00E5FF"
CYAN_DARK = "#0096A8"
EMERALD = "#35BF5C"
EMERALD_DARK = "#1A7638"
ICE_WHITE = "#F4F8FF"
WHITE = "#FFFFFF"
SLATE = "#8B95A5"
CARD_LINE = "#0D1A22"


def _digital_preset(
    name: str,
    description: str,
    background: dict[str, Any],
    shapes: list[dict[str, Any]],
    widgets: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble a blueprint dict from already-built parts."""
    return {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "description": description,
        "background": background,
        "shapes": shapes,
        "widgets": widgets,
    }


# 1. ---------------------------------------------------------------- arch_digital
_ARCH_SHAPES: list[dict[str, Any]] = [
    # Supersampled corner brackets (top-left / top-right).
    default_shape("line", x0=14, y0=14, x1=40, y1=14, color=CYAN_DARK, width=2),
    default_shape("line", x0=14, y0=14, x1=14, y1=40, color=CYAN_DARK, width=2),
    default_shape("line", x0=226, y0=14, x1=200, y1=14, color=CYAN_DARK, width=2),
    default_shape("line", x0=226, y0=14, x1=226, y1=40, color=CYAN_DARK, width=2),
    # Status dot + 24H badge.
    default_shape("circle", x0=14, y0=8, x1=20, y1=14, color=CYAN, fill=CYAN),
    default_shape(
        "text", x0=194, y0=10, x1=226, y1=26,
        color=SLATE, text="24H", font_size=10, font_weight="bold",
    ),
    # Hairline divider under the top bar.
    default_shape("line", x0=16, y0=42, x1=224, y1=42, color=CARD_LINE, width=1),
    # Seconds ruler with 3 lit ticks.
    default_shape(
        "ruler", x0=16, y0=123, x1=224, y1=132,
        color=CARD_LINE, segments=12, lit_segments=3,
    ),
    # Left BAT card + 10-segment LED track.
    default_shape(
        "chamfer_card", x0=16, y0=148, x1=112, y1=262,
        border=CARD_LINE, chamfer=8, width=1,
    ),
    default_shape(
        "led_bar", x0=20, y0=240, x1=108, y1=248,
        color=CYAN_DARK, segments=10, lit_segments=7,
    ),
    default_shape(
        "text", x0=25, y0=158, x1=72, y1=172,
        color=CYAN, text="BAT", font_size=9, font_weight="bold",
    ),
    default_shape(
        "text", x0=25, y0=244, x1=100, y1=258,
        color=CYAN_DARK, text="POWER", font_size=8, font_weight="bold",
    ),
    default_shape(
        "text", x0=83, y0=186, x1=100, y1=204,
        color=SLATE, text="%", font_size=15, font_weight="medium",
    ),
    # Right split STEPS / BPM card.
    default_shape(
        "chamfer_card", x0=120, y0=148, x1=224, y1=262,
        border=CARD_LINE, chamfer=8, width=1,
    ),
    default_shape("line", x0=120, y0=205, x1=224, y1=205, color=CARD_LINE, width=1),
    default_shape(
        "text", x0=129, y0=158, x1=186, y1=172,
        color=CYAN, text="STEPS", font_size=9, font_weight="bold",
    ),
    default_shape(
        "text", x0=129, y0=212, x1=175, y1=226,
        color=CYAN, text="BPM", font_size=9, font_weight="bold",
    ),
    default_shape(
        "text", x0=178, y0=234, x1=208, y1=248,
        color=SLATE, text="/min", font_size=10, font_weight="medium",
    ),
]

_ARCH_WIDGETS: list[dict[str, Any]] = [
    default_widget("weekday", x=24, y=20, w=28, h=14, font_size=12, color=ICE_WHITE, locale="pt"),
    default_widget("day", x=60, y=20, w=9, h=14, font_size=12, color=SLATE),
    default_widget("month", x=86, y=20, w=9, h=14, font_size=12, color=SLATE),
    default_widget("hour_tens", x=17, y=50, w=44, h=68, font_size=73, color=ICE_WHITE),
    default_widget("hour_units", x=61, y=50, w=44, h=68, font_size=73, color=ICE_WHITE),
    default_widget(
        "colon_blink", x=108, y=50, w=24, h=68,
        font_size=73, color=CYAN, colon_style="square",
    ),
    default_widget("minute_tens", x=135, y=50, w=44, h=68, font_size=73, color=ICE_WHITE),
    default_widget("minute_units", x=179, y=50, w=44, h=68, font_size=73, color=ICE_WHITE),
    default_widget("second_tens", x=203, y=121, w=10, h=17, font_size=16, color=CYAN),
    default_widget("second_units", x=214, y=121, w=10, h=17, font_size=16, color=CYAN),
    default_widget("battery", x=24, y=183, w=19, h=30, font_size=30, color=ICE_WHITE),
    default_widget("steps", x=128, y=177, w=15, h=24, font_size=24, color=WHITE),
    default_widget("heart_rate", x=128, y=234, w=15, h=24, font_size=24, color=WHITE),
]

# 2. ------------------------------------------------------------- stacked_giant
_STACKED_SHAPES: list[dict[str, Any]] = [
    default_shape("line", x0=14, y0=14, x1=40, y1=14, color=CYAN_DARK, width=2),
    default_shape("line", x0=14, y0=14, x1=14, y1=40, color=CYAN_DARK, width=2),
    default_shape(
        "text", x0=16, y0=16, x1=78, y1=30,
        color=CYAN_DARK, text="CYBER", font_size=9, font_weight="bold",
    ),
    default_shape("line", x0=20, y0=40, x1=220, y1=40, color=CARD_LINE, width=1),
    default_shape("line", x0=20, y0=214, x1=220, y1=214, color=CARD_LINE, width=1),
    default_shape(
        "rounded_rect", x0=16, y0=214, x1=224, y1=258,
        border=CARD_LINE, radius=10, width=1,
    ),
    default_shape(
        "text", x0=70, y0=226, x1=100, y1=240,
        color=CYAN, text="BPM", font_size=9, font_weight="bold",
    ),
    default_shape(
        "text", x0=176, y0=226, x1=222, y1=240,
        color=CYAN, text="STEPS", font_size=9, font_weight="bold",
    ),
    default_shape(
        "led_bar", x0=20, y0=250, x1=220, y1=254,
        color=CYAN_DARK, segments=20, lit_segments=13,
    ),
]

_STACKED_WIDGETS: list[dict[str, Any]] = [
    default_widget("weekday", x=20, y=10, w=28, h=16, font_size=12, color=SLATE, locale="pt"),
    default_widget("battery", x=150, y=10, w=14, h=22, font_size=22, color=ICE_WHITE),
    default_widget("hour_tens", x=45, y=46, w=70, h=80, font_size=84, color=ICE_WHITE),
    default_widget("hour_units", x=125, y=46, w=70, h=80, font_size=84, color=ICE_WHITE),
    default_widget("minute_tens", x=45, y=130, w=70, h=80, font_size=84, color=CYAN),
    default_widget("minute_units", x=125, y=130, w=70, h=80, font_size=84, color=CYAN),
    default_widget("heart_rate", x=24, y=222, w=14, h=26, font_size=26, color=ICE_WHITE),
    default_widget("steps", x=100, y=222, w=14, h=26, font_size=26, color=WHITE),
]

# 3. --------------------------------------------------------------- manjaro_tty
_TTY_BACKGROUND: dict[str, Any] = {
    "type": "grid",
    "color_top": "#000000",
    "color_bottom": "#000000",
    "grid_color": "#0E2416",
    "grid_step": 16,
    "image_path": None,
    "image_darken": 0.45,
    "brackets_color": EMERALD,
}

_TTY_SHAPES: list[dict[str, Any]] = [
    default_shape(
        "text", x0=16, y0=12, x1=170, y1=30,
        color=EMERALD, text="[pulso@arch ~]$", font_size=11, font_weight="bold",
    ),
    default_shape("line", x0=14, y0=14, x1=14, y1=40, color=EMERALD_DARK, width=2),
    default_shape("line", x0=226, y0=14, x1=226, y1=40, color=EMERALD_DARK, width=2),
    default_shape("line", x0=16, y0=42, x1=224, y1=42, color=EMERALD_DARK, width=1),
    default_shape("line", x0=16, y0=182, x1=224, y1=182, color=EMERALD_DARK, width=1),
    default_shape(
        "text", x0=16, y0=186, x1=60, y1=196,
        color=EMERALD_DARK, text="DATE", font_size=8, font_weight="bold",
    ),
    default_shape(
        "text", x0=98, y0=186, x1=142, y1=196,
        color=EMERALD_DARK, text="BAT", font_size=8, font_weight="bold",
    ),
    default_shape(
        "text", x0=150, y0=186, x1=194, y1=196,
        color=EMERALD_DARK, text="BPM", font_size=8, font_weight="bold",
    ),
    default_shape(
        "text", x0=16, y0=222, x1=78, y1=232,
        color=EMERALD_DARK, text="PASSOS", font_size=8, font_weight="bold",
    ),
    default_shape(
        "ruler", x0=16, y0=250, x1=224, y1=258,
        color=EMERALD_DARK, segments=16, lit_segments=9,
    ),
]

_TTY_WIDGETS: list[dict[str, Any]] = [
    default_widget("hour_tens", x=24, y=54, w=40, h=64, font_size=64, color=ICE_WHITE),
    default_widget("hour_units", x=64, y=54, w=40, h=64, font_size=64, color=ICE_WHITE),
    default_widget(
        "colon_blink", x=106, y=54, w=20, h=64,
        font_size=64, color=EMERALD, colon_style="square",
    ),
    default_widget("minute_tens", x=128, y=54, w=40, h=64, font_size=64, color=ICE_WHITE),
    default_widget("minute_units", x=168, y=54, w=40, h=64, font_size=64, color=ICE_WHITE),
    default_widget("second_tens", x=212, y=100, w=10, h=18, font_size=16, color=EMERALD),
    default_widget("second_units", x=222, y=100, w=10, h=18, font_size=16, color=EMERALD),
    default_widget("day", x=18, y=196, w=12, h=24, font_size=22, color=EMERALD),
    default_widget("month", x=52, y=196, w=12, h=24, font_size=22, color=EMERALD),
    default_widget("battery", x=100, y=196, w=14, h=24, font_size=22, color=ICE_WHITE),
    default_widget("heart_rate", x=152, y=196, w=14, h=24, font_size=22, color=ICE_WHITE),
    default_widget("steps", x=18, y=232, w=12, h=24, font_size=22, color=WHITE),
]

# 4. ------------------------------------------------------------ ultra_minimal
_ULTRA_SHAPES: list[dict[str, Any]] = []  # zero borders, zero cards, pure AMOLED

_ULTRA_WIDGETS: list[dict[str, Any]] = [
    default_widget("weekday", x=106, y=46, w=28, h=16, font_size=12, font_weight="regular", color=SLATE, locale="pt"),
    default_widget("day", x=106, y=68, w=6, h=14, font_size=12, font_weight="regular", color=SLATE),
    default_widget("month", x=122, y=68, w=6, h=14, font_size=12, font_weight="regular", color=SLATE),
    default_widget("hour_tens", x=33, y=104, w=38, h=58, font_size=58, font_weight="medium", color=ICE_WHITE),
    default_widget("hour_units", x=71, y=104, w=38, h=58, font_size=58, font_weight="medium", color=ICE_WHITE),
    default_widget(
        "colon_blink", x=111, y=104, w=18, h=58,
        font_size=58, font_weight="medium", color=ICE_WHITE, colon_style="square",
    ),
    default_widget("minute_tens", x=131, y=104, w=38, h=58, font_size=58, font_weight="medium", color=ICE_WHITE),
    default_widget("minute_units", x=169, y=104, w=38, h=58, font_size=58, font_weight="medium", color=ICE_WHITE),
    default_widget("battery", x=72, y=186, w=12, h=20, font_size=18, font_weight="regular", color=SLATE),
    default_widget("steps", x=118, y=186, w=10, h=20, font_size=18, font_weight="regular", color=SLATE),
]

# 5. ----------------------------------------------------------------- photo_hud
_PHOTO_BACKGROUND: dict[str, Any] = {
    "type": "gradient",
    "color_top": "#1B2733",
    "color_bottom": "#05080A",
    "grid_color": "#12222B",
    "grid_step": 16,
    "image_path": None,  # drop any user PNG/JPG here (make_photo_blueprint())
    "image_darken": 0.50,
    "brackets_color": CYAN,
}

_PHOTO_SHAPES: list[dict[str, Any]] = [
    # Corner brackets keep the HUD readable over bright photos.
    default_shape("line", x0=12, y0=12, x1=44, y1=12, color=CYAN, width=2),
    default_shape("line", x0=12, y0=12, x1=12, y1=44, color=CYAN, width=2),
    default_shape("line", x0=228, y0=12, x1=196, y1=12, color=CYAN, width=2),
    default_shape("line", x0=228, y0=12, x1=228, y1=44, color=CYAN, width=2),
    default_shape("circle", x0=210, y0=22, x1=218, y1=30, color="#E5484D", fill="#E5484D"),
    # Compact glass pill behind the metrics.
    default_shape(
        "rounded_rect", x0=24, y0=196, x1=216, y1=252,
        color="#1A2A2E", fill="#0A0F12", border="#1A2A2E", radius=16, width=1,
    ),
    default_shape(
        "text", x0=34, y0=200, x1=76, y1=210,
        color=CYAN, text="BAT", font_size=7, font_weight="bold",
    ),
    default_shape(
        "text", x0=82, y0=200, x1=132, y1=210,
        color=CYAN, text="PASSOS", font_size=7, font_weight="bold",
    ),
    default_shape(
        "text", x0=144, y0=200, x1=184, y1=210,
        color=CYAN, text="BPM", font_size=7, font_weight="bold",
    ),
]

_PHOTO_WIDGETS: list[dict[str, Any]] = [
    default_widget("hour_tens", x=27, y=64, w=40, h=68, font_size=68, color=WHITE),
    default_widget("hour_units", x=67, y=64, w=40, h=68, font_size=68, color=WHITE),
    default_widget(
        "colon_blink", x=109, y=64, w=22, h=68,
        font_size=68, color=CYAN, colon_style="square",
    ),
    default_widget("minute_tens", x=133, y=64, w=40, h=68, font_size=68, color=WHITE),
    default_widget("minute_units", x=173, y=64, w=40, h=68, font_size=68, color=WHITE),
    default_widget("battery", x=34, y=210, w=12, h=22, font_size=20, color=WHITE),
    default_widget("steps", x=82, y=210, w=10, h=22, font_size=20, color=WHITE),
    default_widget("heart_rate", x=144, y=210, w=12, h=22, font_size=20, color=WHITE),
]


#: Ordered built-in presets, keyed by stable gallery slug.
BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    "arch_digital": _digital_preset(
        "Arch Cyan Tech Dashboard",
        "Pure AMOLED cyan dashboard: weekday + DD/MM top bar, giant HH:MM, "
        "blinking cyan colon, floating :SS, BAT card and split STEPS/BPM card.",
        default_background(),
        _ARCH_SHAPES,
        _ARCH_WIDGETS,
    ),
    "stacked_giant": _digital_preset(
        "Stacked Cyber Giant",
        "Massive stacked white HH above electric-cyan MM, with a compact "
        "weekday/battery header and a heart-rate/steps telemetry footer.",
        {
            **default_background(),
            "brackets_color": CYAN,
        },
        _STACKED_SHAPES,
        _STACKED_WIDGETS,
    ),
    "manjaro_tty": _digital_preset(
        "Manjaro Terminal HUD",
        "Grid-black terminal HUD with an emerald [pulso@arch ~]$ prompt, crisp "
        "tabular HH:MM, :SS and a bottom telemetry strip (date, battery, BPM, steps).",
        _TTY_BACKGROUND,
        _TTY_SHAPES,
        _TTY_WIDGETS,
    ),
    "ultra_minimal": _digital_preset(
        "Ultra-Minimal AMOLED",
        "Zero borders and zero cards: centered weekday + DD/MM, a clean "
        "medium-weight HH:MM and subtle battery/steps readings on pure black.",
        default_background(),
        _ULTRA_SHAPES,
        _ULTRA_WIDGETS,
    ),
    "photo_hud": _digital_preset(
        "Photo + Digital HUD",
        "Photo-ready gradient HUD: drop any PNG/JPG into image_path "
        "(image_darken 0.50) behind high-contrast HH:MM and a glass metric pill.",
        _PHOTO_BACKGROUND,
        _PHOTO_SHAPES,
        _PHOTO_WIDGETS,
    ),
}

#: Stable display order for the gallery view.
BUILTIN_PRESET_ORDER: tuple[str, ...] = tuple(BUILTIN_PRESETS)


def get_builtin_preset(slug: str) -> dict[str, Any]:
    """Return a deep copy of one built-in preset (``KeyError`` if unknown)."""
    return deepcopy(BUILTIN_PRESETS[slug])


def make_photo_blueprint(
    image_path: str | Path | None = None,
    *,
    name: str = "My Photo HUD",
    image_darken: float = 0.50,
    accent: str = CYAN,
) -> dict[str, Any]:
    """Return the ``photo_hud`` preset bound to a concrete photo file.

    ``image_path`` may be ``None`` (the untouched template) and is always
    stored as a plain string so the blueprint stays JSON-serialisable for Wave
    2's :class:`WatchfaceBlueprint`.
    """
    bp = get_builtin_preset("photo_hud")
    bp["name"] = name
    bp["background"]["image_path"] = None if image_path is None else str(image_path)
    bp["background"]["image_darken"] = float(image_darken)
    bp["background"]["brackets_color"] = accent
    return bp


# --- Gallery ----------------------------------------------------------------


def slugify(name: str) -> str:
    """Return a filesystem-safe, ASCII-only slug for a design name.

    Accents are stripped (``"Dísplay Ñ" -> "display-n"``), everything that is
    not ``[a-z0-9]`` collapses to a single ``-``, and the result is truncated
    to 64 characters. An empty or symbol-only name yields ``""`` (callers must
    reject it).
    """
    if not isinstance(name, str):
        raise TypeError(f"name must be a string, got {type(name).__name__}")
    text = unicodedata.normalize("NFKD", name)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = _SLUG_SPLIT_RE.sub("-", text.strip().lower()).strip("-")
    return text[:64].strip("-")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Serialise ``payload`` as pretty JSON and atomically replace ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class DesignGallery:
    """Saved-design store backed by one JSON file per design.

    ``designs_dir`` defaults to ``~/.config/watchgui/designs``; pass a
    temporary directory in tests so the real home config is never touched.
    Filenames are slugs (``my-design.json``) and every write goes through a
    temp file + :func:`os.replace` so an interrupted save can never corrupt an
    existing design.
    """

    def __init__(self, designs_dir: Path | None = None) -> None:
        if designs_dir is None:
            self.designs_dir = DEFAULT_DESIGNS_DIR
        else:
            self.designs_dir = Path(designs_dir).expanduser()

    # -- built-ins ---------------------------------------------------------
    def list_builtin(self) -> list[dict[str, Any]]:
        """Return deep copies of the five built-in presets, in display order."""
        return [get_builtin_preset(slug) for slug in BUILTIN_PRESET_ORDER]

    # -- store helpers -----------------------------------------------------
    def _path_for(self, slug: str) -> Path:
        if not isinstance(slug, str) or _SLUG_RE.match(slug) is None:
            raise ValueError(f"invalid design slug {slug!r}")
        return self.designs_dir / f"{slug}.json"

    def _existing_slugs(self) -> list[str]:
        if not self.designs_dir.is_dir():
            return []
        slugs: list[str] = []
        for path in self.designs_dir.glob("*.json"):
            slug = path.stem
            if _SLUG_RE.match(slug) is not None:
                slugs.append(slug)
        return sorted(slugs)

    # -- CRUD --------------------------------------------------------------
    def list_saved(self) -> list[tuple[str, dict[str, Any]]]:
        """Return ``(slug, blueprint)`` pairs sorted by slug.

        Unreadable / non-JSON / non-object files are skipped rather than
        crashing the gallery view.
        """
        saved: list[tuple[str, dict[str, Any]]] = []
        for slug in self._existing_slugs():
            try:
                payload = json.loads(self._path_for(slug).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(payload, dict):
                saved.append((slug, payload))
        return saved

    def save(self, name: str, bp_dict: dict) -> tuple[str, Path]:
        """Validate and atomically store ``bp_dict`` under ``name``.

        Returns ``(slug, path)``. Raises :class:`ValueError` when the name has
        no usable characters or when the blueprint fails
        :func:`validate_blueprint`. An existing design with the same slug is
        replaced, and the stored ``name`` field always matches ``name``.
        """
        if not isinstance(bp_dict, dict):
            raise TypeError(f"bp_dict must be a dict, got {type(bp_dict).__name__}")

        slug = slugify(name)
        if not slug:
            raise ValueError(f"design name {name!r} produces an empty slug")

        payload = deepcopy(bp_dict)
        payload["name"] = name.strip()

        errors = validate_blueprint(payload)
        if errors:
            raise ValueError(
                f"refusing to save invalid blueprint {payload['name']!r}: "
                + "; ".join(errors)
            )

        path = self._path_for(slug)
        _atomic_write_json(path, payload)
        return slug, path

    def load(self, slug: str) -> dict[str, Any]:
        """Load one saved design by slug.

        Raises :class:`FileNotFoundError` when it does not exist and
        :class:`ValueError` when the stored JSON is not a schema-valid
        blueprint.
        """
        path = self._path_for(slug)
        if not path.is_file():
            raise FileNotFoundError(f"no saved design {slug!r} in {self.designs_dir}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"saved design {slug!r} is not valid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"saved design {slug!r} is not a JSON object")
        errors = validate_blueprint(payload)
        if errors:
            raise ValueError(
                f"saved design {slug!r} is invalid: " + "; ".join(errors)
            )
        return payload

    def delete(self, slug: str) -> bool:
        """Delete a saved design; ``False`` when it did not exist."""
        path = self._path_for(slug)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True

    def duplicate(self, slug: str, new_name: str) -> tuple[str, Path]:
        """Copy a saved design to ``new_name`` and return ``(slug, path)``."""
        payload = deepcopy(self.load(slug))
        return self.save(new_name, payload)

    # -- file interchange --------------------------------------------------
    def export_json(self, bp_dict: dict, path: Path | str) -> Path:
        """Validate ``bp_dict`` and atomically write it as JSON to ``path``."""
        if not isinstance(bp_dict, dict):
            raise TypeError(f"bp_dict must be a dict, got {type(bp_dict).__name__}")
        errors = validate_blueprint(bp_dict)
        if errors:
            raise ValueError("refusing to export invalid blueprint: " + "; ".join(errors))
        target = Path(path).expanduser()
        _atomic_write_json(target, deepcopy(bp_dict))
        return target

    def import_json(self, path: Path | str) -> dict[str, Any]:
        """Read and validate a blueprint JSON file.

        Raises :class:`FileNotFoundError` when missing and :class:`ValueError`
        for malformed JSON or schema violations.
        """
        source = Path(path).expanduser()
        if not source.is_file():
            raise FileNotFoundError(f"blueprint JSON not found: {source}")
        try:
            payload = json.loads(source.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"{source} is not valid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"{source} does not contain a JSON object")
        errors = validate_blueprint(payload)
        if errors:
            raise ValueError(f"{source} is not a valid blueprint: " + "; ".join(errors))
        return payload


def to_watchface_blueprint(bp_dict: dict) -> Any:
    """Bridge a validated dict to Wave 2's ``WatchfaceBlueprint`` (lazy import).

    Kept import-lazy so this module (and its tests) work standalone in Wave 1,
    before ``watchface/blueprint.py`` exists, and bind automatically in Wave 2.
    """
    errors = validate_blueprint(bp_dict)
    if errors:
        raise ValueError("invalid blueprint: " + "; ".join(errors))
    from watchface.blueprint import WatchfaceBlueprint  # noqa: PLC0415 (optional)

    return WatchfaceBlueprint.from_dict(deepcopy(bp_dict))

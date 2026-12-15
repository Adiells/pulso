"""Real dynamic WearPro ``c63C2`` Arch-Manjaro Cyan Tech Dashboard builder.

Compiles the approved ``240x284`` Arch-Manjaro Cyan Tech Dashboard aesthetic
(from :mod:`watchface.design`) into a real multi-element WearPro
``AA BB CC DD`` watchface binary (``image_id = 0x2799``, ``ic_type = 0x09``)
using strictly hardware-verified element types from
``docs/watchface_format.md`` (Section 4.3):

* ``ELEM_STATIC (0x01)`` — ``240x284`` RLE AMOLED background with cyan tech
  brackets, top bar chrome, radial dial tick ring, and chamfered ``BPM`` /
  ``STEPS`` telemetry cards leaving clean ``#000000`` boxes for dynamic
  widgets.
* ``ELEM_DATE_SMALL (0x12)`` — 10-frame (``0..9``) RLE digit sheet for month.
* ``ELEM_WEEKDAY (0x10)`` — 7-frame (``SEG..DOM`` or ``MON..SUN``) RLE sheet
  with ``extra1 = data_offset`` and ``extra2 = (sprite_height << 16)``.
* ``ELEM_DIGITS_LARGE (0x14)`` — 10-frame (``0..9``) giant tech digit sheet
  rendered inside the center dial.
* ``ELEM_HEART_RATE (0x15)`` and ``ELEM_STEPS (0x16)`` — shared 11-frame
  (``0..9``, ``-``) RLE digit sheet (deduplicated via ``shared_blob_index``).
* ``ELEM_HOUR_HAND (0x05)`` and ``ELEM_MINUTE_HAND (0x08)`` — RAW uncompressed
  RGB565-BE rotating hands around ``pivot = (120, 126)`` (with amber/cyan tech
  accents) plus a ``14x14`` RLE center hub (``0x01``) using opaque near-black
  ``#080808`` (``RGB565 = 0x0841``) for the center pin so it masks the hands
  while ``#000000`` (``0x0000``) stays color-key transparent.
* ``ELEM_PREVIEW (0x1B)`` — crisp ``168x200`` RLE preview thumbnail composited
  directly from the packed dynamic layers at a sample timestamp
  (default ``2026-11-29 18:42``, ``85%``, ``72 bpm``, ``6420 steps``).

Also provides :func:`render_dynamic_composite`, which unpacks any ``0x2799``
package via :func:`watchface.packer.unpack_watchface_payload` and composites
all layers into a ``240x284`` PIL ``Image`` for offline pixel verification.

Nothing in this module touches Bluetooth or talks to hardware.
"""

from __future__ import annotations

import argparse
import math
import struct
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from PIL import Image, ImageDraw

from watchface.design import (
    DEFAULT_THEME,
    WatchfaceTheme,
    _cap_height,
    _chamfer_pts,
    _draw_spaced,
    _Shapes,
    _spaced_width,
    load_font,
)
from watchface.packer import (
    ALLOWED_IC_TYPE,
    ALLOWED_IMAGE_ID,
    ELEM_BATTERY,
    ELEM_COLON_BLINK,
    ELEM_DATE_SMALL,
    ELEM_DIGITS_LARGE,
    ELEM_HEART_RATE,
    ELEM_HOUR_HAND,
    ELEM_HOUR_TENS,
    ELEM_HOUR_UNITS,
    ELEM_MINUTE_HAND,
    ELEM_MINUTE_TENS,
    ELEM_MINUTE_UNITS,
    ELEM_PREVIEW,
    ELEM_SECOND_HAND,
    ELEM_SECOND_TENS,
    ELEM_SECOND_UNITS,
    ELEM_STATIC,
    ELEM_STEPS,
    ELEM_WEEKDAY,
    PREVIEW_HEIGHT,
    PREVIEW_WIDTH,
    REALTEK_HEADER_SIZE,
    WATCH_HEIGHT,
    WATCH_WIDTH,
    WATCHFACE_DESC_SIZE,
    WATCHFACE_HEADER_SIZE,
    WATCHFACE_MAGIC,
    InvalidPackageError,
    WatchfaceElement,
    image_to_rgb565_be,
    pack_watchface_image,
    rgb565_be_to_image,
    unpack_watchface_payload,
)

__all__ = [
    "AMBER",
    "CYAN",
    "DEFAULT_SAMPLE_BATTERY",
    "DEFAULT_SAMPLE_DT",
    "DEFAULT_SAMPLE_HR",
    "DEFAULT_SAMPLE_STEPS",
    "DIAL_CENTER",
    "DIM_CYAN",
    "OPAQUE_NEAR_BLACK",
    "WEEKDAY_LABELS_EN",
    "WEEKDAY_LABELS_PT",
    "WHITE",
    "DynamicDashboardConfig",
    "build_dynamic_elements",
    "build_dynamic_tech_dashboard",
    "describe_package_elements",
    "render_center_hub_sprite",
    "render_dashboard_background",
    "render_digit_sheet",
    "render_dynamic_composite",
    "render_hour_hand_sprite",
    "render_minute_hand_sprite",
    "render_preview_thumbnail",
    "render_weekday_sheet",
]

RGB = tuple[int, int, int]

# Core Arch-Manjaro Cyan Tech Dashboard palette
BLACK: RGB = (0, 0, 0)  # #000000 AMOLED black & overlay color-key transparent
OPAQUE_NEAR_BLACK: RGB = (8, 8, 8)  # #080808 -> RGB565 0x0841 (non-zero opaque dark)
CYAN: RGB = (0, 229, 255)  # #00E5FF electric cyan
DIM_CYAN: RGB = (0, 122, 140)  # #007A8C dim cyan (brackets, minor ticks, chrome)
DEEP_CYAN: RGB = (0, 44, 54)  # #002C36 subtle filled core for giant outlined digits
AMBER: RGB = (255, 179, 0)  # #FFB300 amber accent (hour hand & pulse highlight)
WHITE: RGB = (255, 255, 255)  # #FFFFFF crisp white
ICE_WHITE: RGB = (244, 248, 255)  # #F4F8FF ice white (from design.py)
GRAPHITE: RGB = (30, 34, 42)  # #1E222A hairline borders & dividers
SLATE: RGB = (139, 149, 165)  # #8B95A5 micro tags & units

# Exact verified WearPro weekday frame ordering (index 0 = Monday .. 6 = Sunday)
WEEKDAY_LABELS_PT: tuple[str, ...] = ("SEG", "TER", "QUA", "QUI", "SEX", "SAB", "DOM")
WEEKDAY_LABELS_EN: tuple[str, ...] = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")

# Verified layout geometry on the 240x284 display (zero overlap across all widgets)
DIAL_CENTER: tuple[int, int] = (120, 126)

# Top bar dynamic widget slots (y = 19..35)
WEEKDAY_POS: tuple[int, int] = (30, 19)
WEEKDAY_SIZE: tuple[int, int] = (30, 16)  # 7 frames -> 30x112
DATE_POS: tuple[int, int] = (74, 19)
DATE_DIGIT_SIZE: tuple[int, int] = (11, 16)  # 10 frames -> 11x160 (2 digits: 22x16)

# Center hero giant digits (inside radius 68px inner dial circle; corners at 61.2px)
LARGE_DIGIT_SIZE: tuple[int, int] = (48, 76)  # 10 frames -> 48x760 (2 digits: 96x76)
LARGE_DIGIT_POS: tuple[int, int] = (
    DIAL_CENTER[0] - LARGE_DIGIT_SIZE[0],
    DIAL_CENTER[1] - LARGE_DIGIT_SIZE[1] // 2,
)  # (72, 88)

# Bottom chamfered telemetry cards (y = 208..270)
LEFT_CARD: tuple[int, int, int, int] = (16, 208, 116, 270)  # width 100, center x=66
RIGHT_CARD: tuple[int, int, int, int] = (124, 208, 224, 270)  # width 100, center x=174

# Shared 11-frame telemetry digit sheet (0..9, '-') used by 0x15 (HR) and 0x16 (Steps)
METRIC_DIGIT_SIZE: tuple[int, int] = (14, 22)  # 11 frames -> 14x242
HR_POS: tuple[int, int] = (45, 241)  # 3-digit box [45..87], centered in LEFT_CARD (66)
STEPS_POS: tuple[int, int] = (139, 241)  # 5-digit box [139..209], centered in RIGHT_CARD (174)

# Analog hands (12 o'clock pointing sprites, rotated around DIAL_CENTER)
HOUR_HAND_SIZE: tuple[int, int] = (10, 60)  # 52px tip + 8px tail
HOUR_HAND_TIP_LEN: int = 52
HOUR_HAND_POS: tuple[int, int] = (
    DIAL_CENTER[0] - HOUR_HAND_SIZE[0] // 2,
    DIAL_CENTER[1] - HOUR_HAND_TIP_LEN,
)  # (115, 74)

MINUTE_HAND_SIZE: tuple[int, int] = (8, 82)  # 68px tip + 14px tail
MINUTE_HAND_TIP_LEN: int = 68
MINUTE_HAND_POS: tuple[int, int] = (
    DIAL_CENTER[0] - MINUTE_HAND_SIZE[0] // 2,
    DIAL_CENTER[1] - MINUTE_HAND_TIP_LEN,
)  # (116, 58)

HUB_SIZE: int = 14
HUB_POS: tuple[int, int] = (
    DIAL_CENTER[0] - HUB_SIZE // 2,
    DIAL_CENTER[1] - HUB_SIZE // 2,
)  # (113, 119)

# Default sample preview values
DEFAULT_SAMPLE_DT: datetime = datetime(2026, 11, 29, 18, 42, 0)
DEFAULT_SAMPLE_BATTERY: int = 85
DEFAULT_SAMPLE_HR: int = 72
DEFAULT_SAMPLE_STEPS: int = 6420

_ELEMENT_TYPE_NAMES: dict[int, str] = {
    ELEM_STATIC: "STATIC",
    ELEM_BATTERY: "BATTERY",
    ELEM_HOUR_HAND: "HOUR_HAND",
    ELEM_HOUR_TENS: "HOUR_TENS",
    ELEM_HOUR_UNITS: "HOUR_UNITS",
    ELEM_MINUTE_HAND: "MINUTE_HAND",
    ELEM_MINUTE_TENS: "MINUTE_TENS",
    ELEM_MINUTE_UNITS: "MINUTE_UNITS",
    ELEM_SECOND_HAND: "SECOND_HAND",
    ELEM_SECOND_TENS: "SECOND_TENS",
    ELEM_SECOND_UNITS: "SECOND_UNITS",
    ELEM_COLON_BLINK: "COLON_BLINK",
    ELEM_WEEKDAY: "WEEKDAY",
    ELEM_DATE_SMALL: "MONTH",
    ELEM_DIGITS_LARGE: "DAY",
    ELEM_HEART_RATE: "HEART_RATE",
    ELEM_STEPS: "STEPS",
    ELEM_PREVIEW: "PREVIEW",
}


@dataclass(frozen=True)
class DynamicDashboardConfig:
    """Configuration for building the dynamic Arch-Manjaro Cyan Tech Dashboard."""

    width: int = WATCH_WIDTH
    height: int = WATCH_HEIGHT
    theme: WatchfaceTheme = field(default_factory=lambda: DEFAULT_THEME)
    weekday_locale: str = "pt"  # "pt" (SEG..DOM) or "en" (MON..SUN)
    weekday_labels: tuple[str, ...] | None = None
    include_analog_hands: bool = True
    tag: str = "24H"
    sample_dt: datetime = DEFAULT_SAMPLE_DT
    sample_hr: int = DEFAULT_SAMPLE_HR
    sample_steps: int = DEFAULT_SAMPLE_STEPS
    sample_battery: int = DEFAULT_SAMPLE_BATTERY
    compress: bool = True
    crc16: int = 0
    auth_hash: bytes | None = None

    def resolved_weekday_labels(self) -> tuple[str, ...]:
        if self.weekday_labels is not None:
            if len(self.weekday_labels) != 7:
                raise ValueError(
                    f"weekday_labels must have exactly 7 entries, got {len(self.weekday_labels)}"
                )
            return tuple(self.weekday_labels)
        loc = self.weekday_locale.lower()
        if loc in ("pt", "pt-br", "pt_br"):
            return WEEKDAY_LABELS_PT
        if loc in ("en", "en-us", "en_us"):
            return WEEKDAY_LABELS_EN
        raise ValueError(f"unsupported weekday_locale {self.weekday_locale!r} (use 'pt' or 'en')")


# ---------------------------------------------------------------------------
# Background & Sprite Builders
# ---------------------------------------------------------------------------


def render_dashboard_background(config: DynamicDashboardConfig | None = None) -> Image.Image:
    """Render the static ``240x284`` AMOLED tech-dashboard background layer.

    Uses pure ``#000000`` everywhere dynamic widgets will render so overlay
    sprites with ``0x0000`` color-key transparency blend cleanly with zero
    halos or overlaps.
    """
    cfg = config or DynamicDashboardConfig()
    if (cfg.width, cfg.height) != (WATCH_WIDTH, WATCH_HEIGHT):
        raise ValueError(
            f"dynamic dashboard requires exact c63C2 panel {WATCH_WIDTH}x{WATCH_HEIGHT}, "
            f"got {cfg.width}x{cfg.height}"
        )

    w, h = cfg.width, cfg.height
    sh = _Shapes(w, h, BLACK)

    # 1. Corner L-brackets (inset 6px so outer 0..5px bezel stays pure #000000)
    inset, arm, thick = 6, 12, 2
    for cx, sxn in ((inset, 1), (w - inset, -1)):
        for cy, syn in ((inset, 1), (h - inset, -1)):
            hx0, hx1 = sorted((cx, cx + sxn * arm))
            vy0, vy1 = sorted((cy, cy + syn * arm))
            ty0, ty1 = sorted((cy, cy + syn * thick))
            tx0, tx1 = sorted((cx, cx + sxn * thick))
            sh.rect(hx0, ty0, hx1, ty1, DIM_CYAN)
            sh.rect(tx0, vy0, tx1, vy1, DIM_CYAN)

    # 2. Top status bar: cyan status dot, date separator slash, [24H] tag chip, divider
    sh.ellipse(20.5, 27.0, 2.8, CYAN)
    # Crisp slash between weekday (x=30..60) and month (x=74..96)
    sh.line([(64.5, 32.5), (69.5, 21.5)], 1.4, DIM_CYAN)

    # Right tag chip [24H]
    tag_font = load_font("bold", 10)
    tag_w = round(_spaced_width(tag_font, cfg.tag, 1.0)) + 12
    tag_h = 16
    tx1 = w - 16
    tx0 = tx1 - tag_w
    ty0 = 19
    ty1 = ty0 + tag_h
    sh.rect(tx0, ty0, tx1, ty1, GRAPHITE)
    sh.rect(tx0 + 1, ty0 + 1, tx1 - 1, ty1 - 1, BLACK)

    # Top hairline divider with dim-cyan end caps
    sh.rect(16, 43, w - 16, 44, GRAPHITE)
    sh.rect(16, 43, 28, 44, DIM_CYAN)
    sh.rect(w - 28, 43, w - 16, 44, DIM_CYAN)

    # 3. Center circular tech dial ring & radial ticks centered at DIAL_CENTER (120, 126)
    dcx, dcy = DIAL_CENTER
    ring_r = 76.5
    ring_pts = [
        (dcx + ring_r * math.cos(math.radians(a)), dcy + ring_r * math.sin(math.radians(a)))
        for a in range(0, 361, 3)
    ]
    sh.line(ring_pts, 1.0, GRAPHITE)

    # 12 radial hour ticks (cardinals in electric cyan, others in dim cyan)
    for idx in range(12):
        ang = math.radians(idx * 30 - 90)
        ca, sa = math.cos(ang), math.sin(ang)
        is_cardinal = idx % 3 == 0
        r_in = 68.5 if is_cardinal else 71.5
        r_out = 76.0
        sh.line(
            [(dcx + r_in * ca, dcy + r_in * sa), (dcx + r_out * ca, dcy + r_out * sa)],
            2.0 if is_cardinal else 1.3,
            CYAN if is_cardinal else DIM_CYAN,
        )

    # Subtle side HUD calibration reticles outside the dial (x=16..34 and x=206..224)
    for side_x0, side_x1 in ((18, 34), (206, 222)):
        sh.rect(side_x0, dcy - 0.5, side_x1, dcy + 0.5, DIM_CYAN)
    for side_x0, side_x1 in ((22, 32), (208, 218)):
        sh.rect(side_x0, dcy - 10, side_x1, dcy - 9, GRAPHITE)
        sh.rect(side_x0, dcy + 9, side_x1, dcy + 10, GRAPHITE)

    # Subtle corner reticle ticks flanking the dial frame
    for rx, rdir in ((46, 1), (194, -1)):
        for ry, vdir in ((52, 1), (200, -1)):
            hx0, hx1 = sorted((rx, rx + rdir * 6))
            vy0, vy1 = sorted((ry, ry + vdir * 6))
            sh.rect(hx0, ry, hx1, ry + 1, GRAPHITE)
            sh.rect(rx, vy0, rx + 1, vy1, GRAPHITE)

    # 4. Bottom chamfered telemetry cards (LEFT_CARD = BPM, RIGHT_CARD = STEPS)
    chamfer = 7.0
    hr = 1.0
    for x0, y0, x1, y1 in (LEFT_CARD, RIGHT_CARD):
        sh.poly(_chamfer_pts(x0, y0, x1, y1, chamfer), GRAPHITE)
        inner_c = chamfer + math.sqrt(2) * hr - 2 * hr
        sh.poly(_chamfer_pts(x0 + hr, y0 + hr, x1 - hr, y1 - hr, inner_c), BLACK)
        # Subtle cyan accent bar on top edge
        sh.rect(x0 + chamfer + 2, y0, x0 + chamfer + 20, y0 + 1.2, DIM_CYAN)
        # Internal header/value hairline divider
        sh.rect(x0 + 8, y0 + 25, x1 - 8, y0 + 26, GRAPHITE)

    # Vector ECG pulse icon on LEFT_CARD header (right-aligned, x=87..107, y=216..227)
    lx0, ly0, lx1, _ly1 = LEFT_CARD
    gw, gh = 19.0, 9.0
    gx0 = lx1 - 9 - gw
    gmid = ly0 + 13.5
    ecg_pts = [
        (0.00, 0.00),
        (0.22, 0.00),
        (0.34, -0.45),
        (0.50, 0.55),
        (0.64, -0.95),
        (0.78, 0.00),
        (1.00, 0.00),
    ]
    sh.line([(gx0 + px * gw, gmid + py * gh) for px, py in ecg_pts], 1.4, CYAN)
    # Tiny amber peak accent dot on ECG apex
    sh.ellipse(gx0 + 0.64 * gw, gmid - 0.95 * gh, 1.2, AMBER)

    # Vector ascending step-bars icon on RIGHT_CARD header (right-aligned)
    rx0, ry0, rx1, _ry1 = RIGHT_CARD
    bar_w, bar_gap = 3.2, 1.8
    bx_right = rx1 - 9
    bar_base = ry0 + 18.0
    bar_max_h = 9.5
    for j, frac in enumerate((0.45, 0.72, 1.0)):
        bx1 = bx_right - (2 - j) * (bar_w + bar_gap)
        sh.rect(bx1 - bar_w, bar_base - bar_max_h * frac, bx1, bar_base, CYAN)

    img = sh.finish()
    draw = ImageDraw.Draw(img)

    # Crisp static micro labels
    f_tag = load_font("bold", 10)
    tw = _spaced_width(f_tag, cfg.tag, 1.0)
    tcap = _cap_height(f_tag)
    _draw_spaced(draw, (tx0 + tx1) / 2 - tw / 2, (ty0 + ty1) / 2 + tcap / 2, cfg.tag, f_tag, SLATE, 1.0)

    f_label = load_font("bold", 10)
    label_y = ly0 + 18
    _draw_spaced(draw, lx0 + 9, label_y, "BPM", f_label, CYAN, 1.0)
    _draw_spaced(draw, rx0 + 9, label_y, "STEPS", f_label, CYAN, 1.0)

    return img


def render_digit_sheet(
    frame_w: int,
    frame_h: int,
    font_size: int,
    color: RGB,
    *,
    include_dash: bool = False,
    fill_color: RGB | None = None,
    stroke_width: int = 0,
) -> Image.Image:
    """Render a vertical 10-frame (``0..9``) or 11-frame (``0..9``, ``-``) sprite sheet.

    Background is pure ``#000000`` (``RGB565 = 0x0000`` color-key transparent).
    When ``stroke_width > 0``, draws crisp outlined tech numerals with
    ``color`` as the stroke and ``fill_color`` (default ``#000000``) inside.
    """
    glyphs = "0123456789-" if include_dash else "0123456789"
    sheet = Image.new("RGB", (frame_w, frame_h * len(glyphs)), BLACK)
    draw = ImageDraw.Draw(sheet)
    font = load_font("bold", font_size)

    for idx, ch in enumerate(glyphs):
        y_top = idx * frame_h
        if ch == "-":
            # Clean centered horizontal dash bar (crisp at small telemetry sizes)
            bar_w = max(4, round(frame_w * 0.56))
            bar_h = max(2, round(frame_h * 0.12))
            bx0 = (frame_w - bar_w) // 2
            by0 = y_top + (frame_h - bar_h) // 2
            draw.rectangle((bx0, by0, bx0 + bar_w - 1, by0 + bar_h - 1), fill=color)
            continue

        bbox = font.getbbox(ch, anchor="lt", stroke_width=stroke_width)
        gw = bbox[2] - bbox[0]
        gh = bbox[3] - bbox[1]
        tx = (frame_w - gw) // 2 - bbox[0]
        ty = y_top + (frame_h - gh) // 2 - bbox[1]

        if stroke_width > 0:
            inner = fill_color if fill_color is not None else BLACK
            draw.text(
                (tx, ty),
                ch,
                font=font,
                fill=inner,
                anchor="lt",
                stroke_width=stroke_width,
                stroke_fill=color,
            )
        else:
            draw.text((tx, ty), ch, font=font, fill=color, anchor="lt")

    return sheet


def render_weekday_sheet(
    frame_w: int,
    frame_h: int,
    labels: Sequence[str] = WEEKDAY_LABELS_PT,
    *,
    font_size: int = 13,
    color: RGB = WHITE,
) -> Image.Image:
    """Render a vertical 7-frame weekday sprite sheet on ``#000000``."""
    if len(labels) != 7:
        raise ValueError(f"weekday sheet requires exactly 7 frames, got {len(labels)}")
    sheet = Image.new("RGB", (frame_w, frame_h * 7), BLACK)
    draw = ImageDraw.Draw(sheet)
    font = load_font("bold", font_size)

    for idx, label in enumerate(labels):
        y_top = idx * frame_h
        bbox = font.getbbox(label, anchor="lt")
        gw = bbox[2] - bbox[0]
        gh = bbox[3] - bbox[1]
        tx = max(0, (frame_w - gw) // 2) - bbox[0]
        ty = y_top + (frame_h - gh) // 2 - bbox[1]
        draw.text((tx, ty), label, font=font, fill=color, anchor="lt")

    return sheet


def render_hour_hand_sprite(
    width: int = HOUR_HAND_SIZE[0],
    height: int = HOUR_HAND_SIZE[1],
    tip_len: int = HOUR_HAND_TIP_LEN,
) -> Image.Image:
    """Render 12-o'clock-pointing hour hand (white body + amber core bar)."""
    sh = _Shapes(width, height, BLACK)
    cx = width / 2.0
    # Outer white chamfered/rounded tech bar
    sh.rrect(1.0, 1.0, width - 1.0, height - 1.0, (width - 2.0) / 2.0, WHITE)
    # Amber luminous inner core along the upper blade (above pivot)
    core_w = max(2.0, width - 5.0)
    core_x0 = cx - core_w / 2.0
    sh.rrect(core_x0, 5.0, core_x0 + core_w, max(12.0, tip_len - 10.0), core_w / 2.0, AMBER)
    return sh.finish()


def render_minute_hand_sprite(
    width: int = MINUTE_HAND_SIZE[0],
    height: int = MINUTE_HAND_SIZE[1],
    tip_len: int = MINUTE_HAND_TIP_LEN,
) -> Image.Image:
    """Render 12-o'clock-pointing minute hand (crisp white + cyan spine)."""
    sh = _Shapes(width, height, BLACK)
    cx = width / 2.0
    # Crisp slender white needle
    sh.rrect(1.0, 1.0, width - 1.0, height - 1.0, (width - 2.0) / 2.0, ICE_WHITE)
    # Electric cyan precision spine along upper blade
    spine_w = max(2.0, width - 5.0)
    sx0 = cx - spine_w / 2.0
    sh.rrect(sx0, 4.0, sx0 + spine_w, max(14.0, tip_len - 10.0), spine_w / 2.0, CYAN)
    return sh.finish()


def render_center_hub_sprite(size: int = HUB_SIZE) -> Image.Image:
    """Render the ``14x14`` center hand pivot hub.

    Outer corners stay ``#000000`` (color-key transparent), while the inner
    center pin uses :data:`OPAQUE_NEAR_BLACK` (``#080808``, RGB565 ``0x0841``)
    so it cleanly occludes the rotated hands underneath.
    """
    sh = _Shapes(size, size, BLACK)
    c = size / 2.0
    sh.ellipse(c, c, c - 0.8, CYAN)
    sh.ellipse(c, c, c - 2.4, WHITE)
    sh.ellipse(c, c, max(1.8, c - 4.4), OPAQUE_NEAR_BLACK)
    return sh.finish()


def render_preview_thumbnail(
    composite_240x284: Image.Image,
    *,
    width: int = PREVIEW_WIDTH,
    height: int = PREVIEW_HEIGHT,
) -> Image.Image:
    """Downscale a ``240x284`` composite to a crisp ``168x200`` bezel preview."""
    base = composite_240x284.convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
    # Apply subtle rounded watch bezel silhouette (radius=12 clears corner L-brackets)
    radius = 12
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width - 1, height - 1), radius=radius, fill=255)
    out = Image.new("RGB", (width, height), BLACK)
    out.paste(base, (0, 0), mask)
    ImageDraw.Draw(out).rounded_rectangle(
        (0, 0, width - 1, height - 1),
        radius=radius,
        outline=GRAPHITE,
        width=1,
    )
    return out


# ---------------------------------------------------------------------------
# Color-key Blitting & Offline Composite Renderer
# ---------------------------------------------------------------------------


def _crop_frame(element: WatchfaceElement, frame_idx: int) -> tuple[Image.Image, Image.Image]:
    """Return ``(rgb_image, colorkey_mask)`` for a single frame of ``element``.

    Every pixel whose RGB565 value is ``0x0000`` gets alpha ``0`` (transparent);
    all non-zero RGB565 pixels get alpha ``255`` (opaque).
    """
    idx = max(0, min(element.frame_count - 1, frame_idx))
    w, h = element.width, element.height
    frame_bytes = w * h * 2
    start = idx * frame_bytes
    chunk = element.rgb565_be[start : start + frame_bytes]

    rgb = bytearray(w * h * 3)
    alpha = bytearray(w * h)
    j = 0
    a = 0
    for i in range(0, frame_bytes, 2):
        val = (chunk[i] << 8) | chunk[i + 1]
        if val != 0:
            rgb[j] = ((val >> 11) & 0x1F) * 255 // 31
            rgb[j + 1] = ((val >> 5) & 0x3F) * 255 // 63
            rgb[j + 2] = (val & 0x1F) * 255 // 31
            alpha[a] = 255
        j += 3
        a += 1

    return (
        Image.frombytes("RGB", (w, h), bytes(rgb)),
        Image.frombytes("L", (w, h), bytes(alpha)),
    )


def _blit_colorkey(canvas: Image.Image, element: WatchfaceElement, frame_idx: int, x: int, y: int) -> None:
    rgb, mask = _crop_frame(element, frame_idx)
    canvas.paste(rgb, (x, y), mask)


def _blit_rotated_hand(
    canvas: Image.Image,
    element: WatchfaceElement,
    angle_deg_cw: float,
) -> None:
    """Rotate a 12-o'clock-pointing hand sprite clockwise around its pivot."""
    rgb, mask = _crop_frame(element, 0)
    rgba = rgb.convert("RGBA")
    rgba.putalpha(mask)

    pivot_x, pivot_y = element.pivot or (
        element.x + element.width // 2,
        element.y + element.height // 2,
    )
    # Place the hand at its native 12 o'clock position on a full-size transparent layer
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    layer.paste(rgba, (element.x, element.y))

    # PIL Image.rotate rotates counter-clockwise, so negate clockwise angle
    rotated = layer.rotate(
        -angle_deg_cw,
        resample=Image.Resampling.BICUBIC,
        center=(pivot_x, pivot_y),
    )
    canvas.paste(rotated, (0, 0), rotated)


def _blit_digit_string(
    canvas: Image.Image,
    element: WatchfaceElement,
    text: str,
    *,
    slot_digits: int | None = None,
) -> None:
    """Blit a string of digits (and optional ``'-'`` at frame 10) for a digit element."""
    if not text:
        return
    if slot_digits is not None and len(text) < slot_digits:
        # Matches verified WearPro hardware centering inside multi-digit HR/Steps slots
        x_start = element.x + ((slot_digits - len(text)) * element.width) // 2
    else:
        x_start = element.x

    for i, ch in enumerate(text):
        if ch == "-" and element.frame_count >= 11:
            frame_idx = 10
        elif "0" <= ch <= "9":
            frame_idx = ord(ch) - ord("0")
        else:
            continue
        _blit_colorkey(canvas, element, frame_idx, x_start + i * element.width, element.y)


def _composite_elements(
    elements: Sequence[WatchfaceElement],
    *,
    dt: datetime,
    hr: int | None,
    steps: int | None,
    battery_percent: int = DEFAULT_SAMPLE_BATTERY,
    width: int = WATCH_WIDTH,
    height: int = WATCH_HEIGHT,
) -> Image.Image:
    """Composite a sequence of :class:`WatchfaceElement` into a ``240x284`` RGB image."""
    canvas = Image.new("RGB", (width, height), BLACK)

    for idx, elem in enumerate(elements):
        etype = elem.element_type
        if etype == ELEM_PREVIEW:
            continue

        if etype == ELEM_STATIC:
            if idx == 0 and elem.x == 0 and elem.y == 0 and elem.width == width and elem.height == height:
                bg = rgb565_be_to_image(elem.width, elem.height, elem.rgb565_be)
                canvas.paste(bg, (0, 0))
            else:
                _blit_colorkey(canvas, elem, 0, elem.x, elem.y)
        elif etype == ELEM_BATTERY:
            bat_str = str(max(0, min(100, int(battery_percent))))
            _blit_digit_string(canvas, elem, bat_str)
        elif etype == ELEM_HOUR_TENS:
            _blit_colorkey(canvas, elem, (dt.hour // 10) % elem.frame_count, elem.x, elem.y)
        elif etype == ELEM_HOUR_UNITS:
            _blit_colorkey(canvas, elem, (dt.hour % 10) % elem.frame_count, elem.x, elem.y)
        elif etype == ELEM_MINUTE_TENS:
            _blit_colorkey(canvas, elem, (dt.minute // 10) % elem.frame_count, elem.x, elem.y)
        elif etype == ELEM_MINUTE_UNITS:
            _blit_colorkey(canvas, elem, (dt.minute % 10) % elem.frame_count, elem.x, elem.y)
        elif etype == ELEM_SECOND_TENS:
            _blit_colorkey(canvas, elem, (dt.second // 10) % elem.frame_count, elem.x, elem.y)
        elif etype == ELEM_SECOND_UNITS:
            _blit_colorkey(canvas, elem, (dt.second % 10) % elem.frame_count, elem.x, elem.y)
        elif etype == ELEM_COLON_BLINK:
            _blit_colorkey(canvas, elem, 0, elem.x, elem.y)
        elif etype == ELEM_DATE_SMALL:
            _blit_digit_string(canvas, elem, f"{dt.month:02d}")
        elif etype == ELEM_WEEKDAY:
            _blit_colorkey(canvas, elem, dt.weekday() % elem.frame_count, elem.x, elem.y)
        elif etype == ELEM_DIGITS_LARGE:
            _blit_digit_string(canvas, elem, f"{dt.day:02d}")
        elif etype == ELEM_HEART_RATE:
            hr_str = "--" if hr is None else str(max(0, min(999, int(hr))))
            _blit_digit_string(canvas, elem, hr_str, slot_digits=3)
        elif etype == ELEM_STEPS:
            steps_str = "--" if steps is None else str(max(0, min(99999, int(steps))))
            _blit_digit_string(canvas, elem, steps_str, slot_digits=5)
        elif etype == ELEM_HOUR_HAND:
            hour_angle = ((dt.hour % 12) + dt.minute / 60.0 + dt.second / 3600.0) * 30.0
            _blit_rotated_hand(canvas, elem, hour_angle)
        elif etype == ELEM_MINUTE_HAND:
            minute_angle = (dt.minute + dt.second / 60.0) * 6.0
            _blit_rotated_hand(canvas, elem, minute_angle)
        else:
            # Unknown overlay type: blit frame 0 with color-key transparency
            _blit_colorkey(canvas, elem, 0, elem.x, elem.y)

    return canvas


def render_dynamic_composite(
    pkg_bytes: bytes,
    *,
    dt: datetime | None = None,
    hr: int | None = DEFAULT_SAMPLE_HR,
    steps: int | None = DEFAULT_SAMPLE_STEPS,
    battery_percent: int = DEFAULT_SAMPLE_BATTERY,
) -> Image.Image:
    """Unpack a packed ``0x2799`` watchface binary and composite all dynamic layers.

    Accepts either a full Realtek ``0x2799`` image (1024-byte header +
    ``AA BB CC DD`` payload) or a raw ``AA BB CC DD`` container payload.
    """
    sample_dt = dt or DEFAULT_SAMPLE_DT

    raw = bytes(pkg_bytes)
    if len(raw) >= 4 and raw[:4] == WATCHFACE_MAGIC:
        payload = raw
    elif len(raw) >= REALTEK_HEADER_SIZE + 4 and raw[REALTEK_HEADER_SIZE : REALTEK_HEADER_SIZE + 4] == WATCHFACE_MAGIC:
        payload = raw[REALTEK_HEADER_SIZE:]
    else:
        raise InvalidPackageError(
            "input is neither a Realtek 0x2799 watchface image nor a raw AA BB CC DD payload"
        )

    parsed = unpack_watchface_payload(payload)
    return _composite_elements(
        parsed.elements,
        dt=sample_dt,
        hr=hr,
        steps=steps,
        battery_percent=battery_percent,
        width=WATCH_WIDTH,
        height=WATCH_HEIGHT,
    )


# ---------------------------------------------------------------------------
# Dynamic Watchface Package Compiler
# ---------------------------------------------------------------------------


def build_dynamic_elements(config: DynamicDashboardConfig | None = None) -> list[WatchfaceElement]:
    """Build the ordered :class:`WatchfaceElement` list for the dynamic dashboard."""
    cfg = config or DynamicDashboardConfig()
    labels = cfg.resolved_weekday_labels()

    elements: list[WatchfaceElement] = []

    # 0. Full-screen static AMOLED tech background (240x284, RLE)
    bg_img = render_dashboard_background(cfg)
    bg_w, bg_h, bg_px = image_to_rgb565_be(bg_img)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_STATIC,
            x=0,
            y=0,
            width=bg_w,
            height=bg_h,
            rgb565_be=bg_px,
            frame_count=1,
            compress=cfg.compress,
        )
    )

    # 1. Small 2-digit date/month (0x12, 10 frames 0..9, RLE)
    date_sheet = render_digit_sheet(
        DATE_DIGIT_SIZE[0],
        DATE_DIGIT_SIZE[1],
        font_size=14,
        color=CYAN,
        include_dash=False,
    )
    _, _, date_px = image_to_rgb565_be(date_sheet)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_DATE_SMALL,
            x=DATE_POS[0],
            y=DATE_POS[1],
            width=DATE_DIGIT_SIZE[0],
            height=DATE_DIGIT_SIZE[1],
            rgb565_be=date_px,
            frame_count=10,
            compress=cfg.compress,
        )
    )

    # 2. Weekday 7-frame sprite sheet (0x10, RLE; packer emits extra1=off, extra2=tot_h<<16)
    wd_sheet = render_weekday_sheet(
        WEEKDAY_SIZE[0],
        WEEKDAY_SIZE[1],
        labels=labels,
        font_size=13,
        color=WHITE,
    )
    _, _, wd_px = image_to_rgb565_be(wd_sheet)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_WEEKDAY,
            x=WEEKDAY_POS[0],
            y=WEEKDAY_POS[1],
            width=WEEKDAY_SIZE[0],
            height=WEEKDAY_SIZE[1],
            rgb565_be=wd_px,
            frame_count=7,
            compress=cfg.compress,
        )
    )

    # 3. Giant center tech digits (0x14, 10 frames 0..9, RLE)
    # Outlined electric cyan with deep-cyan core when analog hands sit on top so
    # both the giant day numerals and crisp white/amber hands read effortlessly.
    if cfg.include_analog_hands:
        large_sheet = render_digit_sheet(
            LARGE_DIGIT_SIZE[0],
            LARGE_DIGIT_SIZE[1],
            font_size=68,
            color=CYAN,
            fill_color=DEEP_CYAN,
            stroke_width=2,
        )
    else:
        large_sheet = render_digit_sheet(
            LARGE_DIGIT_SIZE[0],
            LARGE_DIGIT_SIZE[1],
            font_size=68,
            color=ICE_WHITE,
        )
    _, _, large_px = image_to_rgb565_be(large_sheet)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_DIGITS_LARGE,
            x=LARGE_DIGIT_POS[0],
            y=LARGE_DIGIT_POS[1],
            width=LARGE_DIGIT_SIZE[0],
            height=LARGE_DIGIT_SIZE[1],
            rgb565_be=large_px,
            frame_count=10,
            compress=cfg.compress,
        )
    )

    # 4 & 5. Heart rate (0x15) and Steps (0x16) sharing a single 11-frame (0..9, '-') RLE blob
    metric_sheet = render_digit_sheet(
        METRIC_DIGIT_SIZE[0],
        METRIC_DIGIT_SIZE[1],
        font_size=19,
        color=WHITE,
        include_dash=True,
    )
    _, _, metric_px = image_to_rgb565_be(metric_sheet)
    hr_index = len(elements)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_HEART_RATE,
            x=HR_POS[0],
            y=HR_POS[1],
            width=METRIC_DIGIT_SIZE[0],
            height=METRIC_DIGIT_SIZE[1],
            rgb565_be=metric_px,
            frame_count=11,
            compress=cfg.compress,
        )
    )
    elements.append(
        WatchfaceElement(
            element_type=ELEM_STEPS,
            x=STEPS_POS[0],
            y=STEPS_POS[1],
            width=METRIC_DIGIT_SIZE[0],
            height=METRIC_DIGIT_SIZE[1],
            rgb565_be=metric_px,
            frame_count=11,
            compress=cfg.compress,
            shared_blob_index=hr_index,
        )
    )

    # 6, 7, 8. Optional (default True) rotating analog hands (RAW) + center hub (RLE)
    if cfg.include_analog_hands:
        hour_img = render_hour_hand_sprite()
        hw, hh, hour_px = image_to_rgb565_be(hour_img)
        elements.append(
            WatchfaceElement(
                element_type=ELEM_HOUR_HAND,
                x=HOUR_HAND_POS[0],
                y=HOUR_HAND_POS[1],
                width=hw,
                height=hh,
                rgb565_be=hour_px,
                frame_count=1,
                compress=False,  # Mandatory RAW RGB565 for affine hand rotation
                pivot=DIAL_CENTER,
            )
        )

        min_img = render_minute_hand_sprite()
        mw, mh, min_px = image_to_rgb565_be(min_img)
        elements.append(
            WatchfaceElement(
                element_type=ELEM_MINUTE_HAND,
                x=MINUTE_HAND_POS[0],
                y=MINUTE_HAND_POS[1],
                width=mw,
                height=mh,
                rgb565_be=min_px,
                frame_count=1,
                compress=False,  # Mandatory RAW RGB565 for affine hand rotation
                pivot=DIAL_CENTER,
            )
        )

        hub_img = render_center_hub_sprite()
        hub_w, hub_h, hub_px = image_to_rgb565_be(hub_img)
        elements.append(
            WatchfaceElement(
                element_type=ELEM_STATIC,
                x=HUB_POS[0],
                y=HUB_POS[1],
                width=hub_w,
                height=hub_h,
                rgb565_be=hub_px,
                frame_count=1,
                compress=cfg.compress,
            )
        )

    # Final element: 168x200 preview thumbnail composited from the exact dynamic layers
    composite = _composite_elements(
        elements,
        dt=cfg.sample_dt,
        hr=cfg.sample_hr,
        steps=cfg.sample_steps,
        width=cfg.width,
        height=cfg.height,
    )
    preview_img = render_preview_thumbnail(composite, width=PREVIEW_WIDTH, height=PREVIEW_HEIGHT)
    pv_w, pv_h, pv_px = image_to_rgb565_be(preview_img)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_PREVIEW,
            x=0,
            y=0,
            width=pv_w,
            height=pv_h,
            rgb565_be=pv_px,
            frame_count=1,
            compress=cfg.compress,
        )
    )

    return elements


def build_dynamic_tech_dashboard(
    config: DynamicDashboardConfig | None = None,
    **overrides: Any,
) -> bytes:
    """Compile the dynamic Arch-Manjaro Cyan Tech Dashboard into a ``0x2799`` binary.

    Returns a complete 4-byte-aligned Realtek RTL8762D image (1024-byte header
    with ``ic_type = 0x09``, ``image_id = 0x2799`` + WearPro ``AA BB CC DD``
    dynamic container payload).
    """
    if config is not None and overrides:
        base_kwargs = {
            "width": config.width,
            "height": config.height,
            "theme": config.theme,
            "weekday_locale": config.weekday_locale,
            "weekday_labels": config.weekday_labels,
            "include_analog_hands": config.include_analog_hands,
            "tag": config.tag,
            "sample_dt": config.sample_dt,
            "sample_hr": config.sample_hr,
            "sample_steps": config.sample_steps,
            "sample_battery": config.sample_battery,
            "compress": config.compress,
            "crc16": config.crc16,
            "auth_hash": config.auth_hash,
        }
        base_kwargs.update(overrides)
        cfg = DynamicDashboardConfig(**base_kwargs)
    elif config is not None:
        cfg = config
    else:
        cfg = DynamicDashboardConfig(**overrides)

    elements = build_dynamic_elements(cfg)
    return pack_watchface_image(
        elements,
        ic_type=ALLOWED_IC_TYPE,
        image_id=ALLOWED_IMAGE_ID,
        crc16=cfg.crc16,
        auth_hash=cfg.auth_hash,
    )


def describe_package_elements(pkg_bytes: bytes) -> list[dict[str, Any]]:
    """Return a structured descriptor + blob summary for every element in ``pkg_bytes``."""
    raw = bytes(pkg_bytes)
    payload = raw if raw[:4] == WATCHFACE_MAGIC else raw[REALTEK_HEADER_SIZE:]
    parsed = unpack_watchface_payload(payload)
    data_base = WATCHFACE_HEADER_SIZE + parsed.element_count * WATCHFACE_DESC_SIZE

    rows: list[dict[str, Any]] = []
    for idx, elem in enumerate(parsed.elements):
        desc_off = WATCHFACE_HEADER_SIZE + idx * WATCHFACE_DESC_SIZE
        off1, off2, extra1, extra2 = struct.unpack_from(">4I", payload, desc_off + 12)
        blob_size = struct.unpack_from("<I", payload, data_base + off1 + 8)[0]
        rows.append(
            {
                "index": idx,
                "type": elem.element_type,
                "type_name": _ELEMENT_TYPE_NAMES.get(elem.element_type, f"0x{elem.element_type:02X}"),
                "x": elem.x,
                "y": elem.y,
                "width": elem.width,
                "height": elem.height,
                "frame_count": elem.frame_count,
                "sprite_height": elem.sprite_height,
                "compress": elem.compress,
                "data_offset": off1,
                "data_offset_dup": off2,
                "extra1": extra1,
                "extra2": extra2,
                "pivot": elem.pivot,
                "shared_blob_index": elem.shared_blob_index,
                "blob_size": blob_size,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Offline CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m watchface.dynamic",
        description="Build and composite the dynamic 240x284 Arch-Manjaro Cyan Tech Dashboard.",
    )
    parser.add_argument("--out", type=Path, default=None, help="Output 0x2799 .bin path")
    parser.add_argument("--composite-out", type=Path, default=None, help="Output 240x284 composite PNG")
    parser.add_argument("--preview-out", type=Path, default=None, help="Output 168x200 preview PNG")
    parser.add_argument("--locale", choices=("pt", "en"), default="pt")
    parser.add_argument("--no-hands", action="store_true", help="Omit rotating analog hands")
    parser.add_argument("--time", default=None, help="Sample ISO datetime (default 2026-11-29T18:42:00)")
    parser.add_argument("--hr", type=int, default=DEFAULT_SAMPLE_HR)
    parser.add_argument("--steps", type=int, default=DEFAULT_SAMPLE_STEPS)
    args = parser.parse_args(argv)

    dt = datetime.fromisoformat(args.time) if args.time else DEFAULT_SAMPLE_DT
    cfg = DynamicDashboardConfig(
        weekday_locale=args.locale,
        include_analog_hands=not args.no_hands,
        sample_dt=dt,
        sample_hr=args.hr,
        sample_steps=args.steps,
    )
    pkg = build_dynamic_tech_dashboard(cfg)
    print(f"Built dynamic 0x2799 watchface: {len(pkg):,} bytes ({len(pkg) / 1024:.1f} KB)")
    for row in describe_package_elements(pkg):
        shared = f"shared=#{row['shared_blob_index']}" if row["shared_blob_index"] is not None else f"{row['blob_size']}B"
        mode = "RLE" if row["compress"] else "RAW"
        print(
            f"  [{row['index']:2d}] 0x{row['type']:02X} {row['type_name']:12s} "
            f"pos=({row['x']:3d},{row['y']:3d}) frame={row['width']:3d}x{row['height']:3d} "
            f"x{row['frame_count']:2d} {mode} off=0x{row['data_offset']:05x} {shared}"
        )

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_bytes(pkg)
        print(f"Wrote binary: {args.out}")

    if args.composite_out is not None:
        args.composite_out.parent.mkdir(parents=True, exist_ok=True)
        comp = render_dynamic_composite(pkg, dt=dt, hr=args.hr, steps=args.steps)
        comp.save(args.composite_out)
        print(f"Wrote composite: {args.composite_out}")

    if args.preview_out is not None:
        args.preview_out.parent.mkdir(parents=True, exist_ok=True)
        parsed = unpack_watchface_payload(pkg[REALTEK_HEADER_SIZE:])
        pv = next(e for e in parsed.elements if e.element_type == ELEM_PREVIEW)
        rgb565_be_to_image(pv.width, pv.height, pv.rgb565_be).save(args.preview_out)
        print(f"Wrote preview: {args.preview_out}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

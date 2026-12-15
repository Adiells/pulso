"""Pure-digital Arch-Manjaro Cyan Tech Dashboard watchface builder (Option A).

Compiles a 100% digital ``240x284`` watchface (ZERO analog hands!) for the
WearPro ``c63C2`` (Realtek RTL8762D, ``ic_type = 0x09``, ``image_id = 0x2799``)
using every digital widget ID confirmed live on ``fw 1.23.97``:

* ``0x01`` — Pure AMOLED ``#000000`` tech chrome background with cyan brackets,
  top bar, seconds calibration ruler, and chamfered ``BPM`` / ``PASSOS`` cards.
* ``0x10`` — Live weekday (``SEG..DOM`` PT-BR or ``MON..SUN`` EN, 7 frames).
* ``0x14`` + ``0x12`` — Live ``DD/MM`` date (sharing one 10-frame cyan digit blob).
* ``0x04`` — Live battery percentage ``0..100`` (10-frame ice-white digit blob).
* ``0x06``, ``0x07``, ``0x09``, ``0x0A`` — Giant ``HH`` / ``MM`` hero digits
  (``44x78`` px each, sharing ONE 10-frame RLE blob via ``shared_blob_index``).
* ``0x0E`` — Blinking electric-cyan ``:`` separator (``16x78`` px, 2 frames).
* ``0x0C`` + ``0x0D`` — Live ``SS`` seconds digits (``14x20`` px, sharing ONE
  10-frame cyan RLE blob).
* ``0x15`` + ``0x16`` — Live heart rate (``BPM``) & steps (``PASSOS``), sharing
  ONE 11-frame (``0..9``, ``-``) RLE blob.
* ``0x1B`` — Crisp ``168x200`` preview thumbnail composited directly from the
  packed digital layers.

Nothing in this module touches Bluetooth or talks to hardware.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from watchface.design import _chamfer_pts, load_font
from watchface.dynamic import (
    AMBER,
    BLACK,
    CYAN,
    DEFAULT_SAMPLE_BATTERY,
    DEFAULT_SAMPLE_HR,
    DEFAULT_SAMPLE_STEPS,
    DIM_CYAN,
    GRAPHITE,
    ICE_WHITE,
    SLATE,
    WEEKDAY_LABELS_EN,
    WEEKDAY_LABELS_PT,
    WHITE,
    _composite_elements,
    describe_package_elements,
    render_digit_sheet,
    render_dynamic_composite,
    render_preview_thumbnail,
    render_weekday_sheet,
)
from watchface.packer import (
    ALLOWED_IC_TYPE,
    ALLOWED_IMAGE_ID,
    ELEM_BATTERY,
    ELEM_COLON_BLINK,
    ELEM_DAY,
    ELEM_HEART_RATE,
    ELEM_HOUR_TENS,
    ELEM_HOUR_UNITS,
    ELEM_MINUTE_TENS,
    ELEM_MINUTE_UNITS,
    ELEM_MONTH,
    ELEM_PREVIEW,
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
    WatchfaceElement,
    image_to_rgb565_be,
    pack_watchface_image,
    rgb565_be_to_image,
    unpack_watchface_payload,
)

__all__ = [
    "ACCENT_PALETTES",
    "DEFAULT_DIGITAL_SAMPLE_DT",
    "DigitalDashboardConfig",
    "build_digital_elements",
    "build_digital_tech_dashboard",
    "render_colon_sheet",
    "render_digital_background",
]

RGB = tuple[int, int, int]

ACCENT_PALETTES: dict[str, tuple[RGB, RGB]] = {
    "cyan": ((0, 229, 255), (0, 122, 140)),
    "manjaro": ((53, 191, 92), (24, 102, 48)),
    "amber": ((255, 179, 0), (140, 96, 0)),
    "mono": ((244, 248, 255), (120, 130, 145)),
}

CARD_FILL: RGB = (6, 9, 15)  # #06090F subtle dark card fill (non-zero opaque)
DEFAULT_DIGITAL_SAMPLE_DT: datetime = datetime(2026, 12, 15, 23, 57, 42)

# Verified non-overlapping geometry on 240x284 AMOLED display:
# Top status bar (y = 14..38)
WD_POS: tuple[int, int] = (26, 18)
WD_SIZE: tuple[int, int] = (30, 16)
DAY_POS: tuple[int, int] = (61, 18)
SLASH_X: int = 84
MONTH_POS: tuple[int, int] = (92, 18)
SMALL_DIGIT_SIZE: tuple[int, int] = (11, 16)
BAT_POS: tuple[int, int] = (174, 18)
BAT_PCT_X: int = 209

# Hero digital HH:MM (y = 62..140; total width 212px, symmetric 14px margins)
HERO_W: int = 44
HERO_H: int = 78
HERO_Y: int = 62
H1_POS: tuple[int, int] = (14, HERO_Y)
H2_POS: tuple[int, int] = (62, HERO_Y)
COLON_W: int = 16
COLON_POS: tuple[int, int] = (112, HERO_Y)
M1_POS: tuple[int, int] = (134, HERO_Y)
M2_POS: tuple[int, int] = (182, HERO_Y)

# Seconds calibration bar + live :SS badge (y = 154..184)
SEC_W: int = 14
SEC_H: int = 20
SEC_Y: int = 159
S1_POS: tuple[int, int] = (188, SEC_Y)
S2_POS: tuple[int, int] = (204, SEC_Y)

# Bottom chamfered telemetry cards (y = 196..268)
LEFT_CARD: tuple[int, int, int, int] = (14, 196, 116, 268)
RIGHT_CARD: tuple[int, int, int, int] = (124, 196, 226, 268)
METRIC_SIZE: tuple[int, int] = (14, 22)
HR_POS: tuple[int, int] = (44, 232)
STEPS_POS: tuple[int, int] = (140, 232)


@dataclass(frozen=True)
class DigitalDashboardConfig:
    """Configuration for the pure-digital Arch-Manjaro Tech Dashboard (Option A)."""

    width: int = WATCH_WIDTH
    height: int = WATCH_HEIGHT
    accent: str = "cyan"
    weekday_locale: str = "pt"
    weekday_labels: tuple[str, ...] | None = None
    include_seconds: bool = True
    sample_dt: datetime = DEFAULT_DIGITAL_SAMPLE_DT
    sample_hr: int = DEFAULT_SAMPLE_HR
    sample_steps: int = DEFAULT_SAMPLE_STEPS
    sample_battery: int = DEFAULT_SAMPLE_BATTERY
    compress: bool = True
    crc16: int = 0
    auth_hash: bytes | None = None

    def resolved_colors(self) -> tuple[RGB, RGB]:
        key = self.accent.lower()
        if key not in ACCENT_PALETTES:
            raise ValueError(
                f"unknown accent {self.accent!r}; choose from {sorted(ACCENT_PALETTES)}"
            )
        return ACCENT_PALETTES[key]

    def resolved_weekday_labels(self) -> tuple[str, ...]:
        if self.weekday_labels is not None:
            if len(self.weekday_labels) != 7:
                raise ValueError(
                    f"weekday_labels must have 7 entries, got {len(self.weekday_labels)}"
                )
            return tuple(self.weekday_labels)
        loc = self.weekday_locale.lower()
        if loc in ("pt", "pt-br", "pt_br"):
            return WEEKDAY_LABELS_PT
        if loc in ("en", "en-us", "en_us"):
            return WEEKDAY_LABELS_EN
        raise ValueError(f"unsupported weekday_locale {self.weekday_locale!r}")


def _draw_corner_brackets(draw: ImageDraw.ImageDraw, w: int, h: int, color: RGB) -> None:
    """Draw inset Arch-Manjaro tech corner brackets leaving outer 6px pure black."""
    m = 6
    arm = 14
    t = 2
    # Top-left
    draw.rectangle([m, m, m + arm, m + t - 1], fill=color)
    draw.rectangle([m, m, m + t - 1, m + arm], fill=color)
    # Top-right
    draw.rectangle([w - 1 - m - arm, m, w - 1 - m, m + t - 1], fill=color)
    draw.rectangle([w - 1 - m - t + 1, m, w - 1 - m, m + arm], fill=color)
    # Bottom-left
    draw.rectangle([m, h - 1 - m - t + 1, m + arm, h - 1 - m], fill=color)
    draw.rectangle([m, h - 1 - m - arm, m + t - 1, h - 1 - m], fill=color)
    # Bottom-right
    draw.rectangle([w - 1 - m - arm, h - 1 - m - t + 1, w - 1 - m, h - 1 - m], fill=color)
    draw.rectangle([w - 1 - m - t + 1, h - 1 - m - arm, w - 1 - m, h - 1 - m], fill=color)


def _draw_mini_battery_icon(draw: ImageDraw.ImageDraw, x: int, y: int, accent: RGB) -> None:
    """Draw a tiny crisp battery outline + charge fill bar."""
    draw.rectangle([x, y + 2, x + 13, y + 11], outline=accent, width=1)
    draw.rectangle([x + 14, y + 4, x + 15, y + 9], fill=accent)
    draw.rectangle([x + 2, y + 4, x + 10, y + 9], fill=accent)


def _draw_heart_icon(draw: ImageDraw.ImageDraw, cx: int, cy: int, color: RGB) -> None:
    """Draw a crisp small geometric heart icon for the BPM card."""
    draw.ellipse([cx - 6, cy - 5, cx, cy + 1], fill=color)
    draw.ellipse([cx, cy - 5, cx + 6, cy + 1], fill=color)
    draw.polygon([(cx - 6, cy - 1), (cx + 6, cy - 1), (cx, cy + 6)], fill=color)


def _draw_steps_bars_icon(draw: ImageDraw.ImageDraw, x: int, y: int, color: RGB) -> None:
    """Draw 3 ascending activity bars for the Steps card."""
    draw.rectangle([x, y + 6, x + 2, y + 11], fill=color)
    draw.rectangle([x + 4, y + 3, x + 6, y + 11], fill=color)
    draw.rectangle([x + 8, y, x + 10, y + 11], fill=color)


def render_colon_sheet(
    width: int = COLON_W,
    height: int = HERO_H,
    *,
    color: RGB = CYAN,
) -> Image.Image:
    """Render a 2-frame blinking colon sprite sheet (frame 0 = lit dots, frame 1 = blank)."""
    sheet = Image.new("RGB", (width, height * 2), BLACK)
    draw = ImageDraw.Draw(sheet)
    cx = width // 2
    dot = 5  # 10x10 chamfered tech squares for crisp AMOLED contrast
    for cy in (int(height * 0.34), int(height * 0.66)):
        draw.rounded_rectangle(
            [cx - dot, cy - dot, cx + dot, cy + dot],
            radius=2,
            fill=color,
        )
    return sheet


def render_digital_background(config: DigitalDashboardConfig | None = None) -> Image.Image:
    """Render the static ``240x284`` pure-digital AMOLED tech-dashboard canvas."""
    cfg = config or DigitalDashboardConfig()
    if (cfg.width, cfg.height) != (WATCH_WIDTH, WATCH_HEIGHT):
        raise ValueError(
            f"digital dashboard requires {WATCH_WIDTH}x{WATCH_HEIGHT}, got {cfg.width}x{cfg.height}"
        )

    accent, dim_accent = cfg.resolved_colors()
    w, h = cfg.width, cfg.height
    img = Image.new("RGB", (w, h), BLACK)
    draw = ImageDraw.Draw(img)

    # 1. Corner brackets (outer 6px remains pure AMOLED #000000)
    _draw_corner_brackets(draw, w, h, dim_accent)

    # 2. Top status bar chrome: live dot, DD/MM slash, mini battery + '%'
    draw.ellipse([16, 23, 21, 28], fill=accent)
    slash_font = load_font("bold", 14)
    draw.text((SLASH_X, 17), "/", font=slash_font, fill=dim_accent)
    _draw_mini_battery_icon(draw, 154, 19, accent)
    pct_font = load_font("bold", 13)
    draw.text((BAT_PCT_X, 19), "%", font=pct_font, fill=dim_accent)

    # Hairline divider under top bar
    draw.line([(14, 44), (w - 14, 44)], fill=GRAPHITE, width=1)
    draw.line([(14, 44), (34, 44)], fill=accent, width=1)
    draw.line([(w - 34, 44), (w - 14, 44)], fill=accent, width=1)

    # 3. Seconds calibration ruler + chamfered seconds badge (y = 154..184)
    ruler_y_top = 163
    ruler_y_bot = 175
    ruler_x0 = 16
    ruler_x1 = 162 if cfg.include_seconds else (w - 16)
    draw.line([(ruler_x0, ruler_y_bot), (ruler_x1, ruler_y_bot)], fill=GRAPHITE, width=1)
    for idx, x in enumerate(range(ruler_x0, ruler_x1 + 1, 6)):
        if idx % 5 == 0:
            draw.line([(x, ruler_y_top), (x, ruler_y_bot)], fill=dim_accent, width=1)
        else:
            draw.line([(x, ruler_y_top + 5), (x, ruler_y_bot)], fill=GRAPHITE, width=1)
    # Bright cyan accent ticks at left edge of ruler
    draw.rectangle([ruler_x0, ruler_y_top, ruler_x0 + 2, ruler_y_bot], fill=accent)

    if cfg.include_seconds:
        sec_box = _chamfer_pts(170, 154, 226, 184, 5)
        draw.polygon(sec_box, fill=CARD_FILL, outline=GRAPHITE)
        sec_colon_font = load_font("bold", 16)
        draw.text((176, 159), ":", font=sec_colon_font, fill=dim_accent)

    # 4. Bottom chamfered telemetry cards (BPM + PASSOS)
    label_font = load_font("bold", 10)
    is_pt = cfg.weekday_locale.lower().startswith("pt")
    steps_label = "PASSOS" if is_pt else "STEPS"

    # Left card: BPM
    lx0, ly0, lx1, ly1 = LEFT_CARD
    draw.polygon(_chamfer_pts(lx0, ly0, lx1, ly1, 7), fill=CARD_FILL, outline=GRAPHITE)
    draw.line([(lx0 + 7, ly0), (lx0 + 28, ly0)], fill=accent, width=1)
    _draw_heart_icon(draw, lx0 + 18, ly0 + 14, AMBER)
    draw.text((lx0 + 30, ly0 + 9), "BPM", font=label_font, fill=SLATE)

    # Right card: PASSOS / STEPS
    rx0, ry0, rx1, ry1 = RIGHT_CARD
    draw.polygon(_chamfer_pts(rx0, ry0, rx1, ry1, 7), fill=CARD_FILL, outline=GRAPHITE)
    draw.line([(rx1 - 28, ry0), (rx1 - 7, ry0)], fill=accent, width=1)
    _draw_steps_bars_icon(draw, rx0 + 12, ry0 + 9, accent)
    draw.text((rx0 + 28, ry0 + 9), steps_label, font=label_font, fill=SLATE)

    return img


def build_digital_elements(
    config: DigitalDashboardConfig | None = None,
) -> list[WatchfaceElement]:
    """Build all WearPro elements for the pure-digital Tech Dashboard (Option A)."""
    cfg = config or DigitalDashboardConfig()
    accent, _dim_accent = cfg.resolved_colors()
    labels = cfg.resolved_weekday_labels()

    elements: list[WatchfaceElement] = []

    # 0. Static AMOLED background (240x284, RLE)
    bg_img = render_digital_background(cfg)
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

    # 1. Weekday (0x10, 7 frames)
    wd_sheet = render_weekday_sheet(
        WD_SIZE[0],
        WD_SIZE[1],
        labels=labels,
        font_size=13,
        color=WHITE,
    )
    _, _, wd_px = image_to_rgb565_be(wd_sheet)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_WEEKDAY,
            x=WD_POS[0],
            y=WD_POS[1],
            width=WD_SIZE[0],
            height=WD_SIZE[1],
            rgb565_be=wd_px,
            frame_count=7,
            compress=cfg.compress,
        )
    )

    # 2 & 3. Date DD/MM (0x14 Day + 0x12 Month sharing one 10-frame cyan digit blob)
    small_cyan_sheet = render_digit_sheet(
        SMALL_DIGIT_SIZE[0],
        SMALL_DIGIT_SIZE[1],
        font_size=14,
        color=accent,
        include_dash=False,
    )
    _, _, small_cyan_px = image_to_rgb565_be(small_cyan_sheet)
    day_idx = len(elements)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_DAY,
            x=DAY_POS[0],
            y=DAY_POS[1],
            width=SMALL_DIGIT_SIZE[0],
            height=SMALL_DIGIT_SIZE[1],
            rgb565_be=small_cyan_px,
            frame_count=10,
            compress=cfg.compress,
        )
    )
    elements.append(
        WatchfaceElement(
            element_type=ELEM_MONTH,
            x=MONTH_POS[0],
            y=MONTH_POS[1],
            width=SMALL_DIGIT_SIZE[0],
            height=SMALL_DIGIT_SIZE[1],
            rgb565_be=small_cyan_px,
            frame_count=10,
            compress=cfg.compress,
            shared_blob_index=day_idx,
        )
    )

    # 4. Battery % (0x04, 10-frame ice-white digit blob)
    bat_sheet = render_digit_sheet(
        SMALL_DIGIT_SIZE[0],
        SMALL_DIGIT_SIZE[1],
        font_size=14,
        color=ICE_WHITE,
        include_dash=False,
    )
    _, _, bat_px = image_to_rgb565_be(bat_sheet)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_BATTERY,
            x=BAT_POS[0],
            y=BAT_POS[1],
            width=SMALL_DIGIT_SIZE[0],
            height=SMALL_DIGIT_SIZE[1],
            rgb565_be=bat_px,
            frame_count=10,
            compress=cfg.compress,
        )
    )

    # 5, 6, 7, 8. Hero digital clock H1, H2, M1, M2 sharing ONE 44x78x10 RLE blob!
    hero_sheet = render_digit_sheet(
        HERO_W,
        HERO_H,
        font_size=68,
        color=ICE_WHITE,
        include_dash=False,
    )
    _, _, hero_px = image_to_rgb565_be(hero_sheet)
    h1_idx = len(elements)
    for etype, pos, shared in (
        (ELEM_HOUR_TENS, H1_POS, None),
        (ELEM_HOUR_UNITS, H2_POS, h1_idx),
        (ELEM_MINUTE_TENS, M1_POS, h1_idx),
        (ELEM_MINUTE_UNITS, M2_POS, h1_idx),
    ):
        elements.append(
            WatchfaceElement(
                element_type=etype,
                x=pos[0],
                y=pos[1],
                width=HERO_W,
                height=HERO_H,
                rgb565_be=hero_px,
                frame_count=10,
                compress=cfg.compress,
                shared_blob_index=shared,
            )
        )

    # 9. Blinking electric-cyan ':' separator (0x0E, 2 frames)
    colon_sheet = render_colon_sheet(COLON_W, HERO_H, color=accent)
    _, _, colon_px = image_to_rgb565_be(colon_sheet)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_COLON_BLINK,
            x=COLON_POS[0],
            y=COLON_POS[1],
            width=COLON_W,
            height=HERO_H,
            rgb565_be=colon_px,
            frame_count=2,
            compress=cfg.compress,
        )
    )

    # 10 & 11. Live seconds S1, S2 (0x0C, 0x0D) sharing one cyan RLE blob
    if cfg.include_seconds:
        sec_sheet = render_digit_sheet(
            SEC_W,
            SEC_H,
            font_size=18,
            color=accent,
            include_dash=False,
        )
        _, _, sec_px = image_to_rgb565_be(sec_sheet)
        s1_idx = len(elements)
        elements.append(
            WatchfaceElement(
                element_type=ELEM_SECOND_TENS,
                x=S1_POS[0],
                y=S1_POS[1],
                width=SEC_W,
                height=SEC_H,
                rgb565_be=sec_px,
                frame_count=10,
                compress=cfg.compress,
            )
        )
        elements.append(
            WatchfaceElement(
                element_type=ELEM_SECOND_UNITS,
                x=S2_POS[0],
                y=S2_POS[1],
                width=SEC_W,
                height=SEC_H,
                rgb565_be=sec_px,
                frame_count=10,
                compress=cfg.compress,
                shared_blob_index=s1_idx,
            )
        )

    # 12 & 13. Heart rate (0x15) & Steps (0x16) sharing one 11-frame (0..9, '-') RLE blob
    metric_sheet = render_digit_sheet(
        METRIC_SIZE[0],
        METRIC_SIZE[1],
        font_size=19,
        color=WHITE,
        include_dash=True,
    )
    _, _, metric_px = image_to_rgb565_be(metric_sheet)
    hr_idx = len(elements)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_HEART_RATE,
            x=HR_POS[0],
            y=HR_POS[1],
            width=METRIC_SIZE[0],
            height=METRIC_SIZE[1],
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
            width=METRIC_SIZE[0],
            height=METRIC_SIZE[1],
            rgb565_be=metric_px,
            frame_count=11,
            compress=cfg.compress,
            shared_blob_index=hr_idx,
        )
    )

    # Final element: 168x200 selector preview thumbnail composited from exact layers
    composite = _composite_elements(
        elements,
        dt=cfg.sample_dt,
        hr=cfg.sample_hr,
        steps=cfg.sample_steps,
        battery_percent=cfg.sample_battery,
        width=cfg.width,
        height=cfg.height,
    )
    pv_img = render_preview_thumbnail(composite, width=PREVIEW_WIDTH, height=PREVIEW_HEIGHT)
    pv_w, pv_h, pv_px = image_to_rgb565_be(pv_img)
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


def build_digital_tech_dashboard(
    config: DigitalDashboardConfig | None = None,
    **overrides: Any,
) -> bytes:
    """Compile the pure-digital Option A watchface into a verified ``0x2799`` binary."""
    if config is not None and overrides:
        kwargs = {
            "width": config.width,
            "height": config.height,
            "accent": config.accent,
            "weekday_locale": config.weekday_locale,
            "weekday_labels": config.weekday_labels,
            "include_seconds": config.include_seconds,
            "sample_dt": config.sample_dt,
            "sample_hr": config.sample_hr,
            "sample_steps": config.sample_steps,
            "sample_battery": config.sample_battery,
            "compress": config.compress,
            "crc16": config.crc16,
            "auth_hash": config.auth_hash,
        }
        kwargs.update(overrides)
        cfg = DigitalDashboardConfig(**kwargs)
    elif config is not None:
        cfg = config
    else:
        cfg = DigitalDashboardConfig(**overrides)

    elements = build_digital_elements(cfg)
    return pack_watchface_image(
        elements,
        ic_type=ALLOWED_IC_TYPE,
        image_id=ALLOWED_IMAGE_ID,
        crc16=cfg.crc16,
        auth_hash=cfg.auth_hash,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m watchface.digital",
        description="Build the pure-digital 240x284 Arch-Manjaro Tech Dashboard (Option A).",
    )
    parser.add_argument("--out", type=Path, default=None, help="Output 0x2799 .bin path")
    parser.add_argument("--composite-out", type=Path, default=None, help="Output 240x284 composite PNG")
    parser.add_argument("--preview-out", type=Path, default=None, help="Output 168x200 preview PNG")
    parser.add_argument(
        "--accent",
        choices=tuple(sorted(ACCENT_PALETTES)),
        default="cyan",
        help="Accent palette (default: cyan)",
    )
    parser.add_argument("--locale", choices=("pt", "en"), default="pt")
    parser.add_argument("--no-seconds", action="store_true", help="Omit live :SS badge")
    parser.add_argument("--time", default=None, help="Sample ISO datetime")
    parser.add_argument("--battery", type=int, default=DEFAULT_SAMPLE_BATTERY)
    parser.add_argument("--hr", type=int, default=DEFAULT_SAMPLE_HR)
    parser.add_argument("--steps", type=int, default=DEFAULT_SAMPLE_STEPS)
    args = parser.parse_args(argv)

    dt = datetime.fromisoformat(args.time) if args.time else DEFAULT_DIGITAL_SAMPLE_DT
    cfg = DigitalDashboardConfig(
        accent=args.accent,
        weekday_locale=args.locale,
        include_seconds=not args.no_seconds,
        sample_dt=dt,
        sample_battery=args.battery,
        sample_hr=args.hr,
        sample_steps=args.steps,
    )
    pkg = build_digital_tech_dashboard(cfg)
    print(f"Built digital 0x2799 watchface: {len(pkg):,} bytes ({len(pkg) / 1024:.1f} KB)")
    for row in describe_package_elements(pkg):
        shared = (
            f"shared=#{row['shared_blob_index']}"
            if row["shared_blob_index"] is not None
            else f"{row['blob_size']}B"
        )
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
        comp = render_dynamic_composite(
            pkg,
            dt=dt,
            hr=args.hr,
            steps=args.steps,
            battery_percent=args.battery,
        )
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
    raise SystemExit(main())

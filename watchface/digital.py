"""Pure-digital Arch-Manjaro Cyan Tech Dashboard watchface builder (Option A).

Reproduces the exact ``240x284`` Arch-Manjaro Tech Dashboard design from
:mod:`watchface.design` (supersampled corner brackets, top bar with ``[24H]``
chip, massive tabular ``HH:MM`` with dotted-zero JetBrains Mono and blinking
cyan colon, seconds ruler + floating ``:SS``, left chamfered ``BAT`` card, and
right split chamfered ``STEPS`` / ``BPM`` card with bars & ECG pulse glyphs)
using 100% hardware-verified live WearPro ``AA BB CC DD`` digital widgets
(``image_id = 0x2799``, ``ic_type = 0x09``, ZERO analog hands):

* ``0x01`` — Supersampled ``240x284`` AMOLED ``#000000`` chrome background.
* ``0x10`` — Live weekday (``SEG..DOM`` PT-BR or ``MON..SUN`` EN, 7 frames).
* ``0x14`` + ``0x12`` — Live ``DD/MM`` date in cool slate (shared 10-frame blob).
* ``0x06``, ``0x07``, ``0x09``, ``0x0A`` — Giant ``HH`` / ``MM`` hero digits
  (``44x68`` px, ``font_size=73``, sharing ONE 10-frame RLE blob).
* ``0x0E`` — Blinking electric-cyan ``:`` separator (``24x68`` px, 2 frames).
* ``0x0C`` + ``0x0D`` — Live floating cyan ``:SS`` seconds (shared 10-frame blob).
* ``0x04`` — Live battery percentage ``0..100`` inside left ``BAT`` card.
* ``0x16`` + ``0x15`` — Live ``STEPS`` and ``BPM`` inside right split card
  (sharing ONE 11-frame ``0..9``, ``-`` RLE blob).
* ``0x1B`` — Crisp ``168x200`` selector preview thumbnail.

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

from watchface.design import (
    DEFAULT_THEME,
    WatchfaceSpec,
    WatchfaceTheme,
    _cap_height,
    _draw_spaced,
    _Shapes,
    _spaced_width,
    _static_shapes,
    layout as design_layout,
    load_font,
)
from watchface.dynamic import (
    BLACK,
    CYAN,
    DEFAULT_SAMPLE_BATTERY,
    DEFAULT_SAMPLE_HR,
    DEFAULT_SAMPLE_STEPS,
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
    "cyan": ((0, 229, 255), (0, 150, 168)),
    "manjaro": ((53, 191, 92), (26, 118, 56)),
    "amber": ((255, 179, 0), (168, 112, 0)),
    "mono": ((244, 248, 255), (139, 149, 165)),
}

DEFAULT_DIGITAL_SAMPLE_DT: datetime = datetime(2026, 12, 15, 9, 5, 12)

# Verified pixel-exact non-overlapping geometry derived from watchface.design.layout(240, 284):
# Top bar (y = 19..35, divider at y = 42)
WD_POS: tuple[int, int] = (27, 20)
WD_SIZE: tuple[int, int] = (28, 14)
DAY_POS: tuple[int, int] = (60, 20)
SLASH_X: int = 79
MONTH_POS: tuple[int, int] = (86, 20)
DATE_DIGIT_SIZE: tuple[int, int] = (9, 14)

# Hero digital HH:MM (exact design.py scale: font_size=73, centered on 240px)
HERO_W: int = 44
HERO_H: int = 68
HERO_Y: int = 50
H1_POS: tuple[int, int] = (17, HERO_Y)
H2_POS: tuple[int, int] = (61, HERO_Y)
COLON_W: int = 24
COLON_POS: tuple[int, int] = (108, HERO_Y)
M1_POS: tuple[int, int] = (135, HERO_Y)
M2_POS: tuple[int, int] = (179, HERO_Y)

# Seconds ruler (y = 123..132) + floating cyan :SS (right-aligned to margin=16 -> x=224)
SEC_W: int = 10
SEC_H: int = 17
SEC_Y: int = 121
SEC_COLON_X: int = 193
S1_POS: tuple[int, int] = (203, SEC_Y)
S2_POS: tuple[int, int] = (214, SEC_Y)

# Left BAT card (16, 148, 112, 262): big live battery percentage + '%'
BAT_DIGIT_SIZE: tuple[int, int] = (19, 30)
BAT_POS: tuple[int, int] = (24, 183)  # 3 digits max: [24..81]
BAT_PCT_X: int = 83

# Right split STEPS / BPM card (120, 148, 224, 262; divider at y = 205)
METRIC_SIZE: tuple[int, int] = (15, 24)
STEPS_POS: tuple[int, int] = (128, 177)  # 5 digits max: [128..203]
HR_POS: tuple[int, int] = (128, 234)  # 3 digits max: [128..173]
BPM_UNIT_X: int = 178


@dataclass(frozen=True)
class DigitalDashboardConfig:
    """Configuration for the pure-digital Arch-Manjaro Tech Dashboard (Option A)."""

    width: int = WATCH_WIDTH
    height: int = WATCH_HEIGHT
    accent: str = "cyan"
    weekday_locale: str = "pt"
    weekday_labels: tuple[str, ...] | None = None
    tag: str = "24H"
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

    def resolved_theme(self) -> WatchfaceTheme:
        accent, bracket = self.resolved_colors()
        return WatchfaceTheme(
            background=DEFAULT_THEME.background,
            card=DEFAULT_THEME.card,
            border=DEFAULT_THEME.border,
            accent=accent,
            bracket=bracket,
            hours=DEFAULT_THEME.hours,
            minutes=DEFAULT_THEME.minutes,
            separator=accent,
            date=DEFAULT_THEME.date,
            battery_text=DEFAULT_THEME.battery_text,
            battery_track=DEFAULT_THEME.battery_track,
            battery_ok=accent,
            battery_high=DEFAULT_THEME.battery_high,
            battery_low=DEFAULT_THEME.battery_low,
            battery_critical=DEFAULT_THEME.battery_critical,
        )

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


def render_colon_sheet(
    width: int = COLON_W,
    height: int = HERO_H,
    *,
    color: RGB = CYAN,
) -> Image.Image:
    """Render a 2-frame blinking square-dot colon matching :mod:`watchface.design`."""
    sheet = Image.new("RGB", (width, height * 2), BLACK)
    draw = ImageDraw.Draw(sheet)
    cx = width // 2
    q = 8  # matches design.py round(73 * 0.105) = 8px crisp square dots
    for frac in (0.31, 0.69):
        cy = int(height * frac)
        x0 = cx - q // 2
        y0 = cy - q // 2
        draw.rectangle([x0, y0, x0 + q - 1, y0 + q - 1], fill=color)
    return sheet


def render_digital_background(config: DigitalDashboardConfig | None = None) -> Image.Image:
    """Render the exact ``240x284`` supersampled tech-dashboard chrome from :mod:`watchface.design`."""
    cfg = config or DigitalDashboardConfig()
    if (cfg.width, cfg.height) != (WATCH_WIDTH, WATCH_HEIGHT):
        raise ValueError(
            f"digital dashboard requires {WATCH_WIDTH}x{WATCH_HEIGHT}, got {cfg.width}x{cfg.height}"
        )

    th = cfg.resolved_theme()
    spec = WatchfaceSpec(theme=th, width=cfg.width, height=cfg.height, tag=cfg.tag)
    lay = design_layout(cfg.width, cfg.height, spec)

    # 1. Exact supersampled vector chrome from watchface.design:
    # corner brackets, status dot, [24H] box, hairline divider, seconds ruler track+ticks,
    # left BAT chamfered card + 10-segment LED track, right STEPS/BPM split card + 3-bar & ECG glyphs
    sh = _Shapes(cfg.width, cfg.height, th.background)
    _static_shapes(sh, lay, spec)

    # Subtle accent highlight on the leading 3 ticks of the seconds rail (tech visual anchor)
    rx0, rx1 = lay.ruler_x0, lay.ruler_x1
    lead_x = rx0 + round((rx1 - rx0) * 0.22)
    sh.rect(rx0, lay.ruler_y0, lead_x, lay.ruler_y1, th.accent)
    for k in range(3):
        x = rx0 + round(k * (rx1 - rx0 - lay.hair) / 12)
        h = round((6 if k % 3 == 0 else 4) * lay.scale)
        sh.rect(x, lay.ruler_y0 - h - lay.hair, x + lay.hair, lay.ruler_y0 - lay.hair, th.accent)

    img = sh.finish()
    draw = ImageDraw.Draw(img)

    # 2. Static typography matching design.py pixel-for-pixel
    # Top bar: '/' separator between DD and MM + [24H] badge
    f_date = load_font("bold", lay.date_font_size)
    draw.text((SLASH_X, lay.date_baseline_y), "/", font=f_date, fill=th.date, anchor="ls")

    f_tag = load_font("bold", 10)
    tx0, ty0, tx1, ty1 = lay.tag_box
    tw = _spaced_width(f_tag, cfg.tag, 1.0)
    tag_cap = _cap_height(f_tag)
    _draw_spaced(
        draw,
        (tx0 + tx1 - tw) / 2,
        round((ty0 + ty1 + tag_cap) / 2),
        cfg.tag,
        f_tag,
        th.date,
        1.0,
    )

    # Floating cyan ':' before :SS seconds
    if cfg.include_seconds:
        f_sec = load_font("bold", lay.sec_font_size)
        draw.text((SEC_COLON_X, lay.sec_baseline_y - 1), ":", font=f_sec, fill=th.accent, anchor="ls")

    # Card micro-labels (BAT, STEPS, BPM) + units ('%', '/min', 'POWER')
    f_label = load_font("bold", lay.label_font_size)
    pad = 9
    bx0 = lay.bat_card[0] + pad
    ix0 = lay.io_card[0] + pad

    _draw_spaced(draw, bx0, lay.steps_label_y, "BAT", f_label, th.accent, 1.4)
    _draw_spaced(draw, ix0, lay.steps_label_y, "STEPS", f_label, th.accent, 1.4)
    _draw_spaced(draw, ix0, lay.bpm_label_y, "BPM", f_label, th.accent, 1.4)

    f_pct = load_font("medium", 15)
    draw.text((BAT_PCT_X, lay.pct_baseline_y), "%", font=f_pct, fill=th.date, anchor="ls")

    f_status = load_font("bold", 9)
    _draw_spaced(draw, bx0, lay.status_baseline_y, "POWER", f_status, th.bracket, 1.3)

    f_unit = load_font("medium", 10)
    draw.text((BPM_UNIT_X, lay.bpm_value_y), "/min", font=f_unit, fill=th.date, anchor="ls")

    return img


def build_digital_elements(
    config: DigitalDashboardConfig | None = None,
) -> list[WatchfaceElement]:
    """Build all 15 WearPro elements for the pure-digital Tech Dashboard (Option A)."""
    cfg = config or DigitalDashboardConfig()
    th = cfg.resolved_theme()
    labels = cfg.resolved_weekday_labels()

    elements: list[WatchfaceElement] = []

    # 0. Full-screen static supersampled AMOLED background (240x284, RLE)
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

    # 1. Weekday (0x10, 7 frames, ice white)
    wd_sheet = render_weekday_sheet(
        WD_SIZE[0],
        WD_SIZE[1],
        labels=labels,
        font_size=12,
        color=ICE_WHITE,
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

    # 2 & 3. Date DD/MM (0x14 Day + 0x12 Month sharing one cool-slate 10-frame blob)
    date_sheet = render_digit_sheet(
        DATE_DIGIT_SIZE[0],
        DATE_DIGIT_SIZE[1],
        font_size=12,
        color=SLATE,
        include_dash=False,
    )
    _, _, date_px = image_to_rgb565_be(date_sheet)
    day_idx = len(elements)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_DAY,
            x=DAY_POS[0],
            y=DAY_POS[1],
            width=DATE_DIGIT_SIZE[0],
            height=DATE_DIGIT_SIZE[1],
            rgb565_be=date_px,
            frame_count=10,
            compress=cfg.compress,
        )
    )
    elements.append(
        WatchfaceElement(
            element_type=ELEM_MONTH,
            x=MONTH_POS[0],
            y=MONTH_POS[1],
            width=DATE_DIGIT_SIZE[0],
            height=DATE_DIGIT_SIZE[1],
            rgb565_be=date_px,
            frame_count=10,
            compress=cfg.compress,
            shared_blob_index=day_idx,
        )
    )

    # 4, 5, 6, 7. Hero digital HH:MM digits (0x06, 0x07, 0x09, 0x0A sharing ONE RLE blob!)
    hero_sheet = render_digit_sheet(
        HERO_W,
        HERO_H,
        font_size=73,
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

    # 8. Blinking square-dot accent ':' separator (0x0E, 2 frames)
    colon_sheet = render_colon_sheet(COLON_W, HERO_H, color=th.separator)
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

    # 9 & 10. Floating accent :SS seconds (0x0C, 0x0D sharing one 10-frame blob)
    if cfg.include_seconds:
        sec_sheet = render_digit_sheet(
            SEC_W,
            SEC_H,
            font_size=16,
            color=th.accent,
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

    # 11. Live Battery % inside left BAT card (0x04, big 19x30 ice-white digits)
    bat_sheet = render_digit_sheet(
        BAT_DIGIT_SIZE[0],
        BAT_DIGIT_SIZE[1],
        font_size=30,
        color=ICE_WHITE,
        include_dash=False,
    )
    _, _, bat_px = image_to_rgb565_be(bat_sheet)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_BATTERY,
            x=BAT_POS[0],
            y=BAT_POS[1],
            width=BAT_DIGIT_SIZE[0],
            height=BAT_DIGIT_SIZE[1],
            rgb565_be=bat_px,
            frame_count=10,
            compress=cfg.compress,
        )
    )

    # 12 & 13. Live STEPS (0x16) & BPM (0x15) inside right split card (shared 11-frame blob)
    metric_sheet = render_digit_sheet(
        METRIC_SIZE[0],
        METRIC_SIZE[1],
        font_size=24,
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

    # 14. 168x200 watch selector preview thumbnail composited from exact layers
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
            "tag": config.tag,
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
    parser.add_argument("--tag", default="24H", help="Top-right badge text (default: 24H)")
    parser.add_argument("--no-seconds", action="store_true", help="Omit live :SS seconds")
    parser.add_argument("--time", default=None, help="Sample ISO datetime")
    parser.add_argument("--battery", type=int, default=DEFAULT_SAMPLE_BATTERY)
    parser.add_argument("--hr", type=int, default=DEFAULT_SAMPLE_HR)
    parser.add_argument("--steps", type=int, default=DEFAULT_SAMPLE_STEPS)
    args = parser.parse_args(argv)

    dt = datetime.fromisoformat(args.time) if args.time else DEFAULT_DIGITAL_SAMPLE_DT
    cfg = DigitalDashboardConfig(
        accent=args.accent,
        weekday_locale=args.locale,
        tag=args.tag,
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

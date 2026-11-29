"""Minimalist dark watchface design (Phase 3, W7).

Pure-black background, large high-contrast ``HH:MM`` time, compact muted date
and a discreet battery readout (percentage + ultra-thin pill bar).

Everything is resolution agnostic: all geometry is expressed as fractions of
the canvas (see :class:`WatchfaceSpec`) so any rectangular/square panel such as
``240x280``, ``240x284``, ``320x385``, ``360x360`` or ``390x450`` works.

Public API (consumed by ``watchface/packer.py``)::

    WatchfaceTheme, WatchfaceSpec, DEFAULT_THEME, DEFAULT_WIDTH, DEFAULT_HEIGHT
    render_preview(dt, battery_percent, *, width=240, height=280, charging=False)
    render_background(width=240, height=280)
    render_digit_sprites(font_size, color)
    to_rgb565(image, *, big_endian=True)
    battery_color(percent, charging, theme=DEFAULT_THEME)
    layout(width, height, spec=...)

CLI::

    python3 -m watchface.design --width 240 --height 280 --out preview_out/preview_240x280.png
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

__all__ = [
    "DEFAULT_HEIGHT",
    "DEFAULT_THEME",
    "DEFAULT_WIDTH",
    "WatchfaceSpec",
    "WatchfaceTheme",
    "battery_color",
    "layout",
    "render_background",
    "render_digit_sprites",
    "render_preview",
    "to_rgb565",
]

DEFAULT_WIDTH = 240
DEFAULT_HEIGHT = 284

RGB = tuple[int, int, int]

# --------------------------------------------------------------------------- #
# Fonts
# --------------------------------------------------------------------------- #

# Weight name -> ordered candidate paths. First existing path wins.
_FONT_CANDIDATES: dict[str, list[str]] = {
    "bold": [
        "/usr/share/fonts/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ],
    "regular": [
        "/usr/share/fonts/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ],
    "light": [
        "/usr/share/fonts/noto/NotoSans-Light.ttf",
        "/usr/share/fonts/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
    ],
    "medium": [
        "/usr/share/fonts/noto/NotoSans-Medium.ttf",
        "/usr/share/fonts/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
    ],
}

_font_cache: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def load_font(weight: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a font of the given weight, falling back cleanly if none exists."""
    size = max(6, int(size))
    key = (weight, size)
    cached = _font_cache.get(key)
    if cached is not None:
        return cached
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont | None = None
    for path in _FONT_CANDIDATES.get(weight, _FONT_CANDIDATES["regular"]):
        if Path(path).is_file():
            try:
                font = ImageFont.truetype(path, size)
                break
            except OSError:
                continue
    if font is None:
        try:
            font = ImageFont.truetype("DejaVuSans.ttf", size)  # Pillow search path
        except OSError:
            font = ImageFont.load_default(size)  # Pillow >= 10.1 scalable default
    _font_cache[key] = font
    return font


def selected_fonts() -> dict[str, str]:
    """Report which font file each weight resolves to (for diagnostics)."""
    out: dict[str, str] = {}
    for weight, paths in _FONT_CANDIDATES.items():
        out[weight] = next((p for p in paths if Path(p).is_file()), "<PIL default>")
    return out


# --------------------------------------------------------------------------- #
# Theme / spec
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class WatchfaceTheme:
    """Colour palette. All colours are 8-bit RGB tuples."""

    background: RGB = (0, 0, 0)
    hours: RGB = (255, 255, 255)  # pure white, bold
    minutes: RGB = (245, 245, 247)  # crisp off-white, lighter weight
    separator: RGB = (255, 159, 10)  # subtle amber accent dots
    date: RGB = (154, 154, 162)  # #9A9AA2 muted neutral gray
    battery_text: RGB = (154, 154, 162)
    battery_track: RGB = (38, 38, 42)  # barely-visible empty track
    battery_ok: RGB = (154, 154, 162)  # neutral, discreet (21..79 %, unplugged)
    battery_high: RGB = (52, 199, 89)  # soft green (>= 80 % or charging)
    battery_low: RGB = (255, 159, 10)  # amber (< 20 %)
    battery_critical: RGB = (255, 69, 58)  # red (< 10 %)
    low_threshold: int = 20
    critical_threshold: int = 10
    high_threshold: int = 80


@dataclass(frozen=True)
class WatchfaceSpec:
    """Layout proportions, as fractions of canvas width/height.

    Tuned on 240x280 and scaled by ``min(width/240, height/280)`` for stroke
    sizes so every resolution keeps the same visual proportions.
    """

    theme: WatchfaceTheme = field(default_factory=WatchfaceTheme)
    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    time_max_width_frac: float = 0.86  # HH:MM never wider than this
    time_max_height_frac: float = 0.26  # glyph cap height limit
    time_center_y_frac: float = 0.45
    date_gap_frac: float = 0.085  # of height, between time block and date
    date_size_frac: float = 0.060  # of height
    battery_y_frac: float = 0.865  # of height, vertical centre of the row
    battery_text_size_frac: float = 0.048
    battery_bar_width_frac: float = 0.36  # of width
    battery_bar_height_frac: float = 0.011  # of height (ultra thin)
    battery_gap_frac: float = 0.030  # of width, between text and bar
    minutes_weight: str = "regular"
    hours_weight: str = "bold"
    separator: bool = True
    uppercase_date: bool = True


DEFAULT_THEME = WatchfaceTheme()

_WEEKDAYS_PT = ["SEG", "TER", "QUA", "QUI", "SEX", "SÁB", "DOM"]
_MONTHS_PT = ["JAN", "FEV", "MAR", "ABR", "MAI", "JUN", "JUL", "AGO", "SET", "OUT", "NOV", "DEZ"]


def format_date(dt: datetime) -> str:
    """Compact pt-BR date, e.g. ``DOM 29 NOV`` (locale independent)."""
    return f"{_WEEKDAYS_PT[dt.weekday()]} {dt.day:02d} {_MONTHS_PT[dt.month - 1]}"


def battery_color(percent: int, charging: bool, theme: WatchfaceTheme = DEFAULT_THEME) -> RGB:
    """Accent colour for the battery pill: red < 10, amber < 20, green when high/charging."""
    p = max(0, min(100, int(percent)))
    if charging:
        return theme.battery_high
    if p < theme.critical_threshold:
        return theme.battery_critical
    if p < theme.low_threshold:
        return theme.battery_low
    if p >= theme.high_threshold:
        return theme.battery_high
    return theme.battery_ok


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _check_size(width: int, height: int) -> None:
    if width < 64 or height < 64:
        raise ValueError(f"resolution too small: {width}x{height} (min 64x64)")


def _text_bbox(font, text: str) -> tuple[int, int, int, int]:
    return font.getbbox(text, anchor="ls")  # relative to baseline origin


def _ink_width(font, text: str) -> int:
    l, _t, r, _b = _text_bbox(font, text)
    return r - l


def _fit_font_size(weight_a: str, weight_b: str, max_w: int, max_h: int, sep_w_frac: float) -> int:
    """Largest size where 'HH' (weight_a) + sep + 'MM' (weight_b) fits max_w and cap-height fits max_h."""
    lo, hi = 12, 600
    best = lo
    while lo <= hi:
        mid = (lo + hi) // 2
        fa, fb = load_font(weight_a, mid), load_font(weight_b, mid)
        # tabular worst case: widest pair of digits
        wa = max(_ink_width(fa, d * 2) for d in "0123456789")
        wb = max(_ink_width(fb, d * 2) for d in "0123456789")
        total = wa + wb + int(mid * sep_w_frac)
        cap_h = -fa.getbbox("0123456789", anchor="ls")[1]
        if total <= max_w and cap_h <= max_h:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best


@dataclass(frozen=True)
class Layout:
    """Resolved pixel geometry for one canvas size."""

    width: int
    height: int
    time_font_size: int
    time_baseline_y: int
    date_font_size: int
    date_baseline_y: int
    battery_font_size: int
    battery_center_y: int
    bar_width: int
    bar_height: int
    scale: float


def layout(width: int, height: int, spec: WatchfaceSpec | None = None) -> Layout:
    """Compute pixel geometry for ``width`` x ``height``."""
    _check_size(width, height)
    spec = spec or WatchfaceSpec()
    scale = min(width / DEFAULT_WIDTH, height / DEFAULT_HEIGHT)

    sep_frac = 0.34 if spec.separator else 0.10
    max_w = int(width * spec.time_max_width_frac)
    max_h = int(height * spec.time_max_height_frac)
    t_size = _fit_font_size(spec.hours_weight, spec.minutes_weight, max_w, max_h, sep_frac)

    f_time = load_font(spec.hours_weight, t_size)
    digit_top = f_time.getbbox("0123456789", anchor="ls")[1]  # negative
    cap_h = -digit_top

    d_size = max(9, round(height * spec.date_size_frac))
    f_date = load_font("medium", d_size)
    date_cap = -f_date.getbbox("0123456789", anchor="ls")[1]

    gap = round(height * spec.date_gap_frac)
    block_h = cap_h + gap + date_cap
    block_top = round(height * spec.time_center_y_frac - block_h / 2)
    time_baseline = block_top + cap_h
    date_baseline = time_baseline + gap + date_cap

    b_size = max(8, round(height * spec.battery_text_size_frac))
    bar_h = max(2, round(height * spec.battery_bar_height_frac))
    bar_w = round(width * spec.battery_bar_width_frac)
    return Layout(
        width=width,
        height=height,
        time_font_size=t_size,
        time_baseline_y=time_baseline,
        date_font_size=d_size,
        date_baseline_y=date_baseline,
        battery_font_size=b_size,
        battery_center_y=round(height * spec.battery_y_frac),
        bar_width=bar_w,
        bar_height=bar_h,
        scale=scale,
    )


def _draw_pill(img: Image.Image, box: tuple[float, float, float, float], color: RGB) -> None:
    """Draw an anti-aliased pill (fully rounded rect) onto ``img`` (supersampled mask)."""
    ss = 8
    x0, y0, x1, y1 = box
    pad = 2
    ox, oy = int(x0) - pad, int(y0) - pad
    w = int(x1) - ox + pad + 1
    h = int(y1) - oy + pad + 1
    mask = Image.new("L", (w * ss, h * ss), 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle(
        ((x0 - ox) * ss, (y0 - oy) * ss, (x1 - ox) * ss - 1, (y1 - oy) * ss - 1),
        radius=(y1 - y0) * ss / 2,
        fill=255,
    )
    mask = mask.resize((w, h), Image.LANCZOS)
    img.paste(Image.new("RGB", (w, h), color), (ox, oy), mask)


def _draw_dot(img: Image.Image, cx: float, cy: float, r: float, color: RGB) -> None:
    ss = 8
    pad = 2
    ox, oy = int(cx - r) - pad, int(cy - r) - pad
    size = int(2 * r) + 2 * pad + 2
    mask = Image.new("L", (size * ss, size * ss), 0)
    ImageDraw.Draw(mask).ellipse(
        ((cx - r - ox) * ss, (cy - r - oy) * ss, (cx + r - ox) * ss, (cy + r - oy) * ss), fill=255
    )
    mask = mask.resize((size, size), Image.LANCZOS)
    img.paste(Image.new("RGB", (size, size), color), (ox, oy), mask)


# --------------------------------------------------------------------------- #
# Public rendering API
# --------------------------------------------------------------------------- #


def render_background(width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT) -> Image.Image:
    """Pure ``#000000`` RGB background (for custom-dial background + overlay mode)."""
    _check_size(width, height)
    return Image.new("RGB", (width, height), DEFAULT_THEME.background)


def render_digit_sprites(font_size: int, color: RGB = (255, 255, 255)) -> dict[str, Image.Image]:
    """Return ``'0'..'9'`` and ``':'`` sprites on ``#000000``.

    All digit sprites share the same size (tabular cell, glyph centred) and the
    same height as ``':'`` so they can be packed side-by-side in a dial atlas.
    Sprites are RGB with a pure black background.
    """
    font = load_font("bold", font_size)
    top = font.getbbox("0123456789", anchor="ls")[1]  # negative: ascent of digits
    cap_h = -top
    pad = max(1, font_size // 24)
    cell_h = cap_h + 2 * pad
    ink = {d: _text_bbox(font, d) for d in "0123456789"}
    cell_w = max(b[2] - b[0] for b in ink.values()) + 2 * pad
    sprites: dict[str, Image.Image] = {}
    for ch in "0123456789":
        img = Image.new("RGB", (cell_w, cell_h), (0, 0, 0))
        l, _t, r, _b = ink[ch]
        x = (cell_w - (r - l)) // 2 - l
        ImageDraw.Draw(img).text((x, pad + cap_h), ch, font=font, fill=color, anchor="ls")
        sprites[ch] = img
    # colon: two round dots, same cell height
    colon_w = max(4, round(cell_w * 0.45))
    img = Image.new("RGB", (colon_w, cell_h), (0, 0, 0))
    r = max(1.5, font_size * 0.062)
    cx = colon_w / 2
    for frac in (0.30, 0.70):
        _draw_dot(img, cx, pad + cap_h * frac, r, color)
    sprites[":"] = img
    return sprites


def render_preview(
    dt: datetime,
    battery_percent: int,
    *,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    charging: bool = False,
    spec: WatchfaceSpec | None = None,
) -> Image.Image:
    """Render the full minimalist watchface as an RGB image."""
    _check_size(width, height)
    spec = spec or WatchfaceSpec(width=width, height=height)
    theme = spec.theme
    lay = layout(width, height, spec)
    pct = max(0, min(100, int(battery_percent)))

    img = Image.new("RGB", (width, height), theme.background)
    draw = ImageDraw.Draw(img)
    cx = width / 2

    # ---- Time: HH (bold) + dots + MM (light) ------------------------------
    f_h = load_font(spec.hours_weight, lay.time_font_size)
    f_m = load_font(spec.minutes_weight, lay.time_font_size)
    hh, mm = f"{dt.hour:02d}", f"{dt.minute:02d}"
    hl, _, hr, _ = _text_bbox(f_h, hh)
    ml, _, mr, _ = _text_bbox(f_m, mm)
    wh, wm = hr - hl, mr - ml
    sep_gap = round(lay.time_font_size * (0.17 if spec.separator else 0.10))
    dot_r = max(1.5, lay.time_font_size * 0.045)
    dot_w = round(dot_r * 2) if spec.separator else 0
    total = wh + sep_gap * 2 + dot_w + wm
    x0 = cx - total / 2
    base = lay.time_baseline_y
    draw.text((x0 - hl, base), hh, font=f_h, fill=theme.hours, anchor="ls")
    sep_cx = x0 + wh + sep_gap + dot_w / 2
    if spec.separator:
        cap_h = -f_h.getbbox("0123456789", anchor="ls")[1]
        for frac in (0.31, 0.69):
            _draw_dot(img, sep_cx, base - cap_h * (1 - frac), dot_r, theme.separator)
    mx = x0 + wh + sep_gap * 2 + dot_w
    draw.text((mx - ml, base), mm, font=f_m, fill=theme.minutes, anchor="ls")

    # ---- Date -------------------------------------------------------------
    f_d = load_font("medium", lay.date_font_size)
    date_txt = format_date(dt)
    if not spec.uppercase_date:
        date_txt = date_txt.title()
    dl, _, dr, _ = _text_bbox(f_d, date_txt)
    # slight letter-spacing look via plain text; centre on ink bounds
    draw.text(
        (cx - (dr - dl) / 2 - dl, lay.date_baseline_y),
        date_txt,
        font=f_d,
        fill=theme.date,
        anchor="ls",
    )

    # ---- Battery: "85%" + ultra-thin pill ----------------------------------
    f_b = load_font("medium", lay.battery_font_size)
    pct_txt = f"{pct}%"
    bl, bt, br, bb = f_b.getbbox(pct_txt, anchor="ls")
    tw = br - bl
    gap = round(width * spec.battery_gap_frac)
    row_w = tw + gap + lay.bar_width
    rx = cx - row_w / 2
    cy = lay.battery_center_y
    digit_cap = -f_b.getbbox("0123456789", anchor="ls")[1]
    draw.text(
        (rx - bl, cy + digit_cap / 2),
        pct_txt,
        font=f_b,
        fill=theme.battery_text,
        anchor="ls",
    )
    bx0 = rx + tw + gap
    bx1 = bx0 + lay.bar_width
    by0 = cy - lay.bar_height / 2
    by1 = by0 + lay.bar_height
    _draw_pill(img, (bx0, by0, bx1, by1), theme.battery_track)
    fill_w = max(lay.bar_height, lay.bar_width * pct / 100) if pct > 0 else 0
    if fill_w:
        _draw_pill(
            img,
            (bx0, by0, bx0 + fill_w, by1),
            battery_color(pct, charging, theme),
        )
    return img


def to_rgb565(image: Image.Image, *, big_endian: bool = True) -> bytes:
    """Convert an image to packed RGB565 bytes (2 bytes/pixel, row-major).

    ``big_endian=True`` emits the high byte first (``RRRRRGGG GGGBBBBB``).
    """
    rgb = image.convert("RGB").tobytes()
    out = bytearray(len(rgb) // 3 * 2)
    j = 0
    for i in range(0, len(rgb), 3):
        v = ((rgb[i] & 0xF8) << 8) | ((rgb[i + 1] & 0xFC) << 3) | (rgb[i + 2] >> 3)
        if big_endian:
            out[j] = v >> 8
            out[j + 1] = v & 0xFF
        else:
            out[j] = v & 0xFF
            out[j + 1] = v >> 8
        j += 2
    return bytes(out)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m watchface.design", description=__doc__.split("\n")[0])
    p.add_argument("--width", type=int, default=DEFAULT_WIDTH)
    p.add_argument("--height", type=int, default=DEFAULT_HEIGHT)
    p.add_argument("--out", type=Path, default=None, help="output PNG (default preview_out/preview_WxH.png)")
    p.add_argument("--time", default=None, help="ISO datetime (default: now), e.g. 2026-11-29T18:06")
    p.add_argument("--battery", type=int, default=85)
    p.add_argument("--charging", action="store_true")
    args = p.parse_args(argv)

    dt = datetime.fromisoformat(args.time) if args.time else datetime.now()
    out = args.out or Path("preview_out") / f"preview_{args.width}x{args.height}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    img = render_preview(dt, args.battery, width=args.width, height=args.height, charging=args.charging)
    img.save(out)
    print(f"wrote {out} ({args.width}x{args.height})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

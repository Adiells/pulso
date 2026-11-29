"""Arch-Manjaro "Tech Dashboard" watchface design (Phase 3, W7b).

Pure-black canvas, electric-cyan micro labels, graphite hairlines and a
monospace/tabular type system. Tuned on the verified ``240x284`` panel but
fully resolution scalable (all geometry is derived from the canvas size).

Layout (reference 240x284)::

    ┌ ┐   corner brackets (inset 6 px, outer edge pixels stay #000000)
     ● DOM 29/11                [24H]   top bar + hairline divider
     ──────────────────────────────
              18:42                     hero HH:MM (cyan colon)
      ▕▍▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏▏    :35   seconds ruler + badge
     ┌───────────┐ ┌────────────┐
     │BAT      ϟ │ │STEPS   ▂▄▆ │       telemetry cards (chamfered)
     │85%        │ │6,420       │
     │▮▮▮▮▮▮▮▮▯▯ │ │────────────│
     │GOOD       │ │BPM     ∿   │
     └───────────┘ │72 /min     │
                   └────────────┘

Public API (consumed by ``watchface/packer.py``)::

    WatchfaceTheme, WatchfaceSpec, DEFAULT_THEME, DEFAULT_WIDTH, DEFAULT_HEIGHT
    render_preview(dt, battery_percent, *, width=240, height=284, charging=False,
                   steps=6420, bpm=72)
    render_background(width=240, height=284, include_chrome=False)
    render_digit_sprites(font_size, color)
    to_rgb565(image, *, big_endian=True)
    battery_color(percent, charging, theme=DEFAULT_THEME)
    layout(width, height, spec=...)

CLI::

    python3 -m watchface.design --out preview_out/tech_dashboard_240x284.png
"""

from __future__ import annotations

import argparse
import math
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
# Fonts (monospace / technical first, clean fallback to Noto Sans / DejaVu)
# --------------------------------------------------------------------------- #

_TTF = "/usr/share/fonts/TTF"
_NOTO = "/usr/share/fonts/noto"
_DEB = "/usr/share/fonts/truetype"


def _mono_chain(jb: str, fira: str, plex: str, hack: str, noto_mono: str, dejavu: str, noto: str) -> list[str]:
    """Ordered candidates: JetBrainsMono > FiraCode > IBMPlexMono > Hack > NotoSansMono > DejaVuSansMono > NotoSans."""
    return [
        f"{_TTF}/JetBrainsMonoNerdFontMono-{jb}.ttf",
        f"{_TTF}/JetBrainsMonoNerdFont-{jb}.ttf",
        f"{_TTF}/JetBrainsMono-{jb}.ttf",
        f"/usr/share/fonts/jetbrains-mono/JetBrainsMono-{jb}.ttf",
        f"{_TTF}/FiraCode-{fira}.ttf",
        f"{_TTF}/FiraCodeNerdFontMono-{fira}.ttf",
        f"{_TTF}/IBMPlexMono-{plex}.ttf",
        f"/usr/share/fonts/ibm-plex/IBMPlexMono-{plex}.ttf",
        f"{_TTF}/HackNerdFontMono-{hack}.ttf",
        f"{_TTF}/Hack-{hack}.ttf",
        f"{_NOTO}/NotoSansMono-{noto_mono}.ttf",
        f"{_TTF}/DejaVuSansMono{dejavu}.ttf",
        f"{_DEB}/dejavu/DejaVuSansMono{dejavu}.ttf",
        f"{_NOTO}/NotoSans-{noto}.ttf",
        f"{_TTF}/DejaVuSans{dejavu}.ttf",
        f"{_DEB}/dejavu/DejaVuSans{dejavu}.ttf",
        "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
    ]


# Weight name -> ordered candidate paths. First existing path wins.
_FONT_CANDIDATES: dict[str, list[str]] = {
    "bold": _mono_chain("Bold", "Bold", "Bold", "Bold", "Bold", "-Bold", "Bold"),
    "medium": _mono_chain("Medium", "Medium", "Medium", "Regular", "Medium", "", "Medium"),
    "regular": _mono_chain("Regular", "Regular", "Regular", "Regular", "Regular", "", "Regular"),
    "light": _mono_chain("Light", "Light", "Light", "Regular", "Light", "", "Light"),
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
            font = ImageFont.truetype("DejaVuSansMono.ttf", size)  # Pillow search path
        except OSError:
            try:
                font = ImageFont.truetype("DejaVuSans.ttf", size)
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

    background: RGB = (0, 0, 0)  # #000000 (melts into the bezel)
    card: RGB = (6, 9, 15)  # #06090F ultra-subtle card fill
    border: RGB = (30, 34, 42)  # #1E222A graphite hairlines / borders
    accent: RGB = (0, 229, 255)  # #00E5FF electric cyan
    bracket: RGB = (0, 150, 168)  # muted cyan corner ticks
    hours: RGB = (244, 248, 255)  # #F4F8FF ice white
    minutes: RGB = (244, 248, 255)
    separator: RGB = (0, 229, 255)  # cyan colon
    date: RGB = (139, 149, 165)  # #8B95A5 cool slate (secondary text / units)
    battery_text: RGB = (244, 248, 255)
    battery_track: RGB = (30, 34, 42)  # unlit LED segments
    battery_ok: RGB = (0, 229, 255)  # electric cyan (normal)
    battery_high: RGB = (0, 230, 118)  # #00E676 emerald (>= 80 % or charging)
    battery_low: RGB = (255, 176, 0)  # #FFB000 amber (< 20 %)
    battery_critical: RGB = (255, 59, 92)  # #FF3B5C alert red (< 10 %)
    low_threshold: int = 20
    critical_threshold: int = 10
    high_threshold: int = 80


@dataclass(frozen=True)
class WatchfaceSpec:
    """Layout knobs. Geometry itself is derived from the canvas (reference 240x284)."""

    theme: WatchfaceTheme = field(default_factory=WatchfaceTheme)
    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    time_max_width_frac: float = 0.86  # HH:MM never wider than this fraction of width
    minutes_weight: str = "bold"
    hours_weight: str = "bold"
    separator: bool = True
    uppercase_date: bool = True
    tag: str = "24H"  # top-right tech tag ("24H", "BLE", ...)
    led_segments: int = 10
    brackets: bool = True


DEFAULT_THEME = WatchfaceTheme()

_WEEKDAYS_PT = ["SEG", "TER", "QUA", "QUI", "SEX", "SÁB", "DOM"]
_MONTHS_PT = ["JAN", "FEV", "MAR", "ABR", "MAI", "JUN", "JUL", "AGO", "SET", "OUT", "NOV", "DEZ"]


def format_date(dt: datetime) -> str:
    """Compact pt-BR date, e.g. ``DOM 29 NOV`` (locale independent)."""
    return f"{_WEEKDAYS_PT[dt.weekday()]} {dt.day:02d} {_MONTHS_PT[dt.month - 1]}"


def format_date_short(dt: datetime) -> tuple[str, str]:
    """``("DOM", "29/11")`` for the top bar."""
    return _WEEKDAYS_PT[dt.weekday()], f"{dt.day:02d}/{dt.month:02d}"


def battery_color(percent: int, charging: bool, theme: WatchfaceTheme = DEFAULT_THEME) -> RGB:
    """Accent colour for the battery: red < 10, amber < 20, emerald when high/charging, else cyan."""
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


def _battery_status(pct: int, charging: bool, theme: WatchfaceTheme) -> str:
    if charging:
        return "CHARGING"
    if pct < theme.critical_threshold:
        return "CRITICAL"
    if pct < theme.low_threshold:
        return "LOW"
    if pct >= theme.high_threshold:
        return "GOOD"
    return "NORMAL"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

_SS = 4  # supersampling factor for anti-aliased vector shapes


def _check_size(width: int, height: int) -> None:
    if width < 64 or height < 64:
        raise ValueError(f"resolution too small: {width}x{height} (min 64x64)")


def _text_bbox(font, text: str) -> tuple[int, int, int, int]:
    return font.getbbox(text, anchor="ls")  # relative to baseline origin


def _cap_height(font) -> int:
    return -font.getbbox("0123456789", anchor="ls")[1]


def _advance(font) -> float:
    """Tabular cell width (monospace advance of a digit)."""
    return max(font.getlength(d) for d in "0123456789")


def _fit_time_size(weight: str, max_w: int, max_h: int) -> int:
    """Largest size where ``HH:MM`` (4 digit cells + colon cell) fits ``max_w`` / ``max_h``."""
    lo, hi = 12, 400
    best = lo
    while lo <= hi:
        mid = (lo + hi) // 2
        f = load_font(weight, mid)
        total = 4 * _advance(f) + _colon_cell(mid)
        if total <= max_w and _cap_height(f) <= max_h:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    return best


def _colon_cell(size: float) -> float:
    return size * 0.42


def _fit_size(weight: str, text: str, max_w: float, size: int, spacing: float = 0.0) -> int:
    while size > 6 and _spaced_width(load_font(weight, size), text, spacing) > max_w:
        size -= 1
    return size


def _spaced_width(font, text: str, spacing: float) -> float:
    if not text:
        return 0.0
    return sum(font.getlength(c) for c in text) + spacing * (len(text) - 1)


def _draw_spaced(draw: ImageDraw.ImageDraw, x: float, y: float, text: str, font, fill: RGB, spacing: float = 0.0) -> float:
    """Draw ``text`` on baseline ``y`` char-by-char with extra letter spacing. Returns end x."""
    for ch in text:
        draw.text((round(x), y), ch, font=font, fill=fill, anchor="ls")
        x += font.getlength(ch) + spacing
    return x - spacing


class _Shapes:
    """Supersampled vector layer (coordinates in output pixels, floats allowed)."""

    def __init__(self, width: int, height: int, bg: RGB):
        self.w, self.h = width, height
        self.img = Image.new("RGB", (width * _SS, height * _SS), bg)
        self.d = ImageDraw.Draw(self.img)

    def rect(self, x0: float, y0: float, x1: float, y1: float, fill: RGB) -> None:
        """Filled rect covering [x0, x1) x [y0, y1)."""
        self.d.rectangle((x0 * _SS, y0 * _SS, x1 * _SS - 1, y1 * _SS - 1), fill=fill)

    def rrect(self, x0: float, y0: float, x1: float, y1: float, r: float, fill: RGB) -> None:
        self.d.rounded_rectangle((x0 * _SS, y0 * _SS, x1 * _SS - 1, y1 * _SS - 1), radius=r * _SS, fill=fill)

    def poly(self, pts: list[tuple[float, float]], fill: RGB) -> None:
        self.d.polygon([(x * _SS, y * _SS) for x, y in pts], fill=fill)

    def line(self, pts: list[tuple[float, float]], width: float, fill: RGB) -> None:
        self.d.line([(x * _SS, y * _SS) for x, y in pts], fill=fill, width=max(1, round(width * _SS)), joint="curve")

    def ellipse(self, cx: float, cy: float, r: float, fill: RGB) -> None:
        self.d.ellipse(((cx - r) * _SS, (cy - r) * _SS, (cx + r) * _SS - 1, (cy + r) * _SS - 1), fill=fill)

    def finish(self) -> Image.Image:
        return self.img.resize((self.w, self.h), Image.BOX)


def _chamfer_pts(x0: float, y0: float, x1: float, y1: float, c: float) -> list[tuple[float, float]]:
    """Rect polygon with 45° cuts on the top-left and bottom-right corners."""
    return [(x0 + c, y0), (x1, y0), (x1, y1 - c), (x1 - c, y1), (x0, y1), (x0, y0 + c)]


# --------------------------------------------------------------------------- #
# Geometry
# --------------------------------------------------------------------------- #

Box = tuple[int, int, int, int]


@dataclass(frozen=True)
class Layout:
    """Resolved pixel geometry for one canvas size."""

    width: int
    height: int
    scale: float
    hair: int  # hairline thickness in px
    # time
    time_font_size: int
    time_baseline_y: int
    time_x0: float
    time_cell_w: float
    time_colon_w: float
    # top bar
    date_font_size: int
    date_baseline_y: int
    divider_y: int
    margin: int
    tag_box: Box
    # seconds ruler
    ruler_x0: int
    ruler_x1: int
    ruler_y0: int  # track top
    ruler_y1: int  # track bottom (exclusive)
    sec_font_size: int
    sec_baseline_y: int
    # cards
    bat_card: Box
    io_card: Box
    chamfer: float
    label_font_size: int
    # battery card
    battery_font_size: int
    battery_center_y: int  # legacy: centre of the percentage text
    bar_width: int  # LED bar total width
    bar_height: int  # LED bar height
    bar_y: int  # LED bar top
    pct_baseline_y: int
    status_baseline_y: int
    # steps / bpm card
    value_font_size: int
    steps_label_y: int
    steps_value_y: int
    bpm_label_y: int
    bpm_value_y: int
    io_divider_y: int
    bracket_inset: int
    bracket_arm: int


def layout(width: int, height: int, spec: WatchfaceSpec | None = None) -> Layout:
    """Compute pixel geometry for ``width`` x ``height`` (reference 240x284)."""
    _check_size(width, height)
    spec = spec or WatchfaceSpec()
    sx, sy = width / DEFAULT_WIDTH, height / DEFAULT_HEIGHT
    s = min(sx, sy)

    def X(v: float) -> int:
        return round(v * sx)

    def Y(v: float) -> int:
        return round(v * sy)

    def K(v: float) -> int:
        return max(1, round(v * s))

    hair = K(1)
    margin = X(16)

    # --- hero time ---------------------------------------------------------
    t_size = _fit_time_size(spec.hours_weight, int(width * spec.time_max_width_frac), round(60 * sy))
    f_time = load_font(spec.hours_weight, t_size)
    cell = _advance(f_time)
    colon_w = _colon_cell(t_size)
    total = 4 * cell + colon_w
    time_x0 = (width - total) / 2
    cap = _cap_height(f_time)
    time_baseline = Y(58) + cap

    # --- top bar -----------------------------------------------------------
    d_size = K(12)
    f_date = load_font("bold", d_size)
    date_cap = _cap_height(f_date)
    bar_cy = Y(27)
    date_baseline = bar_cy + date_cap // 2 + 1
    divider_y = Y(42)

    tag_font = load_font("bold", K(10))
    tag_w = round(_spaced_width(tag_font, spec.tag, 1 * s)) + 2 * K(5) + 2 * hair
    tag_h = K(16)
    tag_box = (width - margin - tag_w, bar_cy - tag_h // 2, width - margin, bar_cy - tag_h // 2 + tag_h)

    # --- seconds ruler -----------------------------------------------------
    sec_size = K(16)
    f_sec = load_font("bold", sec_size)
    sec_w = math.ceil(3 * _advance(f_sec))
    ruler_x0 = margin
    ruler_x1 = width - margin - sec_w - K(12)
    ruler_cy = Y(130)
    ruler_h = K(3)
    ruler_y0 = ruler_cy - ruler_h // 2
    ruler_y1 = ruler_y0 + ruler_h
    sec_baseline = ruler_cy + _cap_height(f_sec) // 2

    # --- cards -------------------------------------------------------------
    gap = X(8)
    card_top, card_bot = Y(148), Y(262)
    inner_w = width - 2 * margin - gap
    left_w = round(inner_w * 96 / 200)
    bat_card = (margin, card_top, margin + left_w, card_bot)
    io_card = (margin + left_w + gap, card_top, width - margin, card_bot)
    chamfer = 8 * s
    label_size = K(10)
    f_label = load_font("bold", label_size)
    label_cap = _cap_height(f_label)
    pad = X(9)
    ch = card_bot - card_top

    # battery card
    b_size = K(30)
    f_b = load_font("bold", b_size)
    b_cap = _cap_height(f_b)
    label_y = card_top + round(ch * 0.15) + label_cap // 2
    pct_baseline = card_top + round(ch * 0.46) + b_cap // 2
    bar_w = left_w - 2 * pad
    bar_h = K(12)
    bar_y = card_top + round(ch * 0.66)
    status_baseline = card_bot - round(ch * 0.115)

    # steps / bpm card
    v_size = K(24)
    f_v = load_font("bold", v_size)
    v_cap = _cap_height(f_v)
    row_h = ch / 2
    io_div = card_top + round(row_h)
    steps_label = label_y
    steps_value = card_top + round(row_h * 0.50) + v_cap + round(row_h * 0.08)
    steps_value = card_top + round(ch * 0.355) + v_cap // 2 + K(2)
    bpm_label = steps_label + round(row_h)
    bpm_value = steps_value + round(row_h)

    return Layout(
        width=width,
        height=height,
        scale=s,
        hair=hair,
        time_font_size=t_size,
        time_baseline_y=time_baseline,
        time_x0=time_x0,
        time_cell_w=cell,
        time_colon_w=colon_w,
        date_font_size=d_size,
        date_baseline_y=date_baseline,
        divider_y=divider_y,
        margin=margin,
        tag_box=tag_box,
        ruler_x0=ruler_x0,
        ruler_x1=ruler_x1,
        ruler_y0=ruler_y0,
        ruler_y1=ruler_y1,
        sec_font_size=sec_size,
        sec_baseline_y=sec_baseline,
        bat_card=bat_card,
        io_card=io_card,
        chamfer=chamfer,
        label_font_size=label_size,
        battery_font_size=b_size,
        battery_center_y=pct_baseline - b_cap // 2,
        bar_width=bar_w,
        bar_height=bar_h,
        bar_y=bar_y,
        pct_baseline_y=pct_baseline,
        status_baseline_y=status_baseline,
        value_font_size=v_size,
        steps_label_y=steps_label,
        steps_value_y=steps_value,
        bpm_label_y=bpm_label,
        bpm_value_y=bpm_value,
        io_divider_y=io_div,
        bracket_inset=X(6),
        bracket_arm=X(12),
    )


# --------------------------------------------------------------------------- #
# Drawing passes
# --------------------------------------------------------------------------- #


def _led_lit(pct: int, segments: int) -> int:
    if pct <= 0:
        return 0
    return max(1, min(segments, int(pct * segments / 100 + 0.5)))


def _seg_x(lay: Layout, x0: float, i: int, n: int) -> tuple[float, float]:
    g = 2 * lay.scale
    w = (lay.bar_width - g * (n - 1)) / n
    a = x0 + i * (w + g)
    return a, a + w


def _static_shapes(sh: _Shapes, lay: Layout, spec: WatchfaceSpec) -> None:
    th = spec.theme
    hr = lay.hair
    W, H = lay.width, lay.height

    # corner brackets (L-shaped ticks)
    if spec.brackets:
        i, a, t = lay.bracket_inset, lay.bracket_arm, max(1, round(1.5 * lay.scale))
        for (cx, sxn) in ((i, 1), (W - i, -1)):
            for (cy, syn) in ((i, 1), (H - i, -1)):
                hx0, hx1 = sorted((cx, cx + sxn * a))
                vy0, vy1 = sorted((cy, cy + syn * a))
                ty0, ty1 = sorted((cy, cy + syn * t))
                tx0, tx1 = sorted((cx, cx + sxn * t))
                sh.rect(hx0, ty0, hx1, ty1, th.bracket)
                sh.rect(tx0, vy0, tx1, vy1, th.bracket)

    # top bar: status dot, tag chip, divider
    dot_r = 2.6 * lay.scale
    dot_cy = lay.date_baseline_y - _cap_height(load_font("bold", lay.date_font_size)) / 2
    sh.ellipse(lay.margin + dot_r + 1, dot_cy, dot_r, th.accent)
    tx0, ty0, tx1, ty1 = lay.tag_box
    sh.rect(tx0, ty0, tx1, ty1, th.border)
    sh.rect(tx0 + hr, ty0 + hr, tx1 - hr, ty1 - hr, th.background)
    sh.rect(lay.margin, lay.divider_y, W - lay.margin, lay.divider_y + hr, th.border)

    # seconds ruler track + (inactive) ticks
    rx0, rx1 = lay.ruler_x0, lay.ruler_x1
    sh.rect(rx0, lay.ruler_y0, rx1, lay.ruler_y1, th.border)
    for k in range(13):
        x = rx0 + round(k * (rx1 - rx0 - hr) / 12)
        tall = k % 3 == 0
        h = round((6 if tall else 4) * lay.scale)
        sh.rect(x, lay.ruler_y0 - h - hr, x + hr, lay.ruler_y0 - hr, th.border)

    # cards
    for (x0, y0, x1, y1) in (lay.bat_card, lay.io_card):
        sh.poly(_chamfer_pts(x0, y0, x1, y1, lay.chamfer), th.border)
        c = lay.chamfer + math.sqrt(2) * hr - 2 * hr
        sh.poly(_chamfer_pts(x0 + hr, y0 + hr, x1 - hr, y1 - hr, c), th.card)

    # LED track (unlit segments)
    bx0 = lay.bat_card[0] + round(9 * lay.width / DEFAULT_WIDTH)
    n = spec.led_segments
    for i in range(n):
        a, b = _seg_x(lay, bx0, i, n)
        sh.rrect(a, lay.bar_y, b, lay.bar_y + lay.bar_height, 1.2 * lay.scale, th.battery_track)

    # steps / bpm: internal divider + glyphs
    ix0, iy0, ix1, iy1 = lay.io_card
    pad = round(9 * lay.width / DEFAULT_WIDTH)
    sh.rect(ix0 + pad, lay.io_divider_y, ix1 - pad, lay.io_divider_y + hr, th.border)
    s = lay.scale
    label_cap = _cap_height(load_font("bold", lay.label_font_size))
    # steps glyph: 3 ascending bars, right aligned on the label row
    bar_w, bar_gap = 3 * s, 1.6 * s
    gx1 = ix1 - pad
    base = lay.steps_label_y
    for j, h in enumerate((0.45, 0.72, 1.0)):
        bx1 = gx1 - (2 - j) * (bar_w + bar_gap)
        sh.rect(bx1 - bar_w, base - label_cap * h - 0.0, bx1, base, th.accent)
    # pulse glyph (ECG line)
    gw, gh = 16 * s, 8 * s
    gx0 = ix1 - pad - gw
    mid = lay.bpm_label_y - label_cap / 2
    pts = [(0, 0), (0.22, 0), (0.34, -0.45), (0.5, 0.55), (0.64, -0.95), (0.78, 0.0), (1.0, 0.0)]
    sh.line([(gx0 + px * gw, mid + py * gh) for px, py in pts], max(1.0, 1.3 * s), th.accent)


def _dynamic_shapes(sh: _Shapes, lay: Layout, spec: WatchfaceSpec, dt: datetime, pct: int, charging: bool) -> None:
    th = spec.theme
    hr = lay.hair
    color = battery_color(pct, charging, th)

    # colon (two crisp squares in the colon cell)
    if spec.separator:
        size = lay.time_font_size
        q = max(2, round(size * 0.105))
        cx = lay.time_x0 + 2 * lay.time_cell_w + lay.time_colon_w / 2
        cap = _cap_height(load_font(spec.hours_weight, size))
        for frac in (0.30, 0.70):
            cy = lay.time_baseline_y - cap * (1 - frac)
            x0, y0 = round(cx - q / 2), round(cy - q / 2)
            sh.rect(x0, y0, x0 + q, y0 + q, th.separator)

    # seconds progress: fill + active ticks
    sec = dt.second
    rx0, rx1 = lay.ruler_x0, lay.ruler_x1
    fill_x = rx0 + round((rx1 - rx0) * (sec + 1) / 60)
    sh.rect(rx0, lay.ruler_y0, fill_x, lay.ruler_y1, th.accent)
    for k in range(13):
        if k * 5 <= sec:
            x = rx0 + round(k * (rx1 - rx0 - hr) / 12)
            h = round((6 if k % 3 == 0 else 4) * lay.scale)
            sh.rect(x, lay.ruler_y0 - h - hr, x + hr, lay.ruler_y0 - hr, th.accent)

    # LED battery segments
    bx0 = lay.bat_card[0] + round(9 * lay.width / DEFAULT_WIDTH)
    n = spec.led_segments
    for i in range(_led_lit(pct, n)):
        a, b = _seg_x(lay, bx0, i, n)
        sh.rrect(a, lay.bar_y, b, lay.bar_y + lay.bar_height, 1.2 * lay.scale, color)

    # charging bolt next to the BAT label
    if charging:
        s = lay.scale
        f_label = load_font("bold", lay.label_font_size)
        lx = lay.bat_card[0] + round(9 * lay.width / DEFAULT_WIDTH)
        bx = lx + _spaced_width(f_label, "BAT", 1 * s) + 6 * s
        cap = _cap_height(f_label)
        top = lay.steps_label_y - cap - 0.5 * s
        sc = (cap + s) / 10.0
        pts = [(3.6, 0), (0, 5.6), (2.7, 5.6), (1.9, 10), (6.0, 4.0), (3.2, 4.0)]
        sh.poly([(bx + px * sc, top + py * sc) for px, py in pts], th.battery_high)


def _static_text(draw: ImageDraw.ImageDraw, lay: Layout, spec: WatchfaceSpec) -> None:
    th = spec.theme
    s = lay.scale
    f_label = load_font("bold", lay.label_font_size)
    pad = round(9 * lay.width / DEFAULT_WIDTH)
    sp = 1.0 * s
    _draw_spaced(draw, lay.bat_card[0] + pad, lay.steps_label_y, "BAT", f_label, th.accent, sp)
    _draw_spaced(draw, lay.io_card[0] + pad, lay.steps_label_y, "STEPS", f_label, th.accent, sp)
    _draw_spaced(draw, lay.io_card[0] + pad, lay.bpm_label_y, "BPM", f_label, th.accent, sp)

    # top-right tag text, centred in the chip
    tx0, ty0, tx1, ty1 = lay.tag_box
    f_tag = load_font("bold", max(8, round(10 * s)))
    w = _spaced_width(f_tag, spec.tag, sp)
    cap = _cap_height(f_tag)
    _draw_spaced(draw, (tx0 + tx1) / 2 - w / 2, (ty0 + ty1) / 2 + cap / 2, spec.tag, f_tag, th.date, sp)


def _dynamic_text(
    draw: ImageDraw.ImageDraw,
    lay: Layout,
    spec: WatchfaceSpec,
    dt: datetime,
    pct: int,
    charging: bool,
    steps: int,
    bpm: int,
) -> None:
    th = spec.theme
    s = lay.scale
    W = lay.width

    # ---- top bar: weekday (white) + dd/mm (slate) ---------------------------
    f_d = load_font("bold", lay.date_font_size)
    wd, dm = format_date_short(dt)
    if not spec.uppercase_date:
        wd, dm = wd.title(), dm
    x = lay.margin + 2.6 * s * 2 + 2 + round(6 * s)
    sp = 0.6 * s
    x = _draw_spaced(draw, x, lay.date_baseline_y, wd, f_d, th.hours, sp)
    _draw_spaced(draw, x + f_d.getlength(" ") + sp, lay.date_baseline_y, dm, f_d, th.date, sp)

    # ---- hero HH:MM ---------------------------------------------------------
    f_t = load_font(spec.hours_weight, lay.time_font_size)
    f_m = load_font(spec.minutes_weight, lay.time_font_size)
    hh, mm = f"{dt.hour:02d}", f"{dt.minute:02d}"
    x0 = lay.time_x0
    cw = lay.time_cell_w
    base = lay.time_baseline_y
    for i, ch in enumerate(hh):
        draw.text((round(x0 + i * cw), base), ch, font=f_t, fill=th.hours, anchor="ls")
    mx = x0 + 2 * cw + lay.time_colon_w
    for i, ch in enumerate(mm):
        draw.text((round(mx + i * cw), base), ch, font=f_m, fill=th.minutes, anchor="ls")

    # ---- seconds badge --------------------------------------------------------
    f_s = load_font("bold", lay.sec_font_size)
    txt = f":{dt.second:02d}"
    draw.text((W - lay.margin, lay.sec_baseline_y), txt, font=f_s, fill=th.separator, anchor="rs")

    # ---- battery card ------------------------------------------------------------
    pad = round(9 * W / DEFAULT_WIDTH)
    bx = lay.bat_card[0] + pad
    f_b = load_font("bold", lay.battery_font_size)
    num = str(pct)
    draw.text((bx, lay.pct_baseline_y), num, font=f_b, fill=th.battery_text, anchor="ls")
    pw = f_b.getlength(num)
    f_pct = load_font("bold", max(8, round(lay.battery_font_size * 0.55)))
    draw.text((round(bx + pw + 2 * s), lay.pct_baseline_y), "%", font=f_pct, fill=th.date, anchor="ls")
    f_st = load_font("bold", max(8, round(9 * s)))
    status = _battery_status(pct, charging, th)
    st_color = th.date if status in ("NORMAL", "GOOD") else battery_color(pct, charging, th)
    _draw_spaced(draw, bx, lay.status_baseline_y, status, f_st, st_color, 0.8 * s)

    # ---- steps / bpm values -----------------------------------------------------------
    ix0, _iy0, ix1, _iy1 = lay.io_card
    vx = ix0 + pad
    max_w = ix1 - ix0 - 2 * pad
    steps_txt = f"{max(0, int(steps)):,}"
    v_size = _fit_size("bold", steps_txt, max_w, lay.value_font_size)
    draw.text((vx, lay.steps_value_y), steps_txt, font=load_font("bold", v_size), fill=th.hours, anchor="ls")

    bpm_txt = str(max(0, int(bpm)))
    f_v = load_font("bold", lay.value_font_size)
    draw.text((vx, lay.bpm_value_y), bpm_txt, font=f_v, fill=th.hours, anchor="ls")
    unit_x = vx + f_v.getlength(bpm_txt) + 4 * s
    draw.text((round(unit_x), lay.bpm_value_y), "/min", font=f_st, fill=th.date, anchor="ls")


def _compose(
    width: int,
    height: int,
    spec: WatchfaceSpec,
    *,
    chrome: bool,
    dynamic: bool,
    dt: datetime | None = None,
    pct: int = 0,
    charging: bool = False,
    steps: int = 0,
    bpm: int = 0,
) -> Image.Image:
    lay = layout(width, height, spec)
    sh = _Shapes(width, height, spec.theme.background)
    if chrome:
        _static_shapes(sh, lay, spec)
    if dynamic and dt is not None:
        _dynamic_shapes(sh, lay, spec, dt, pct, charging)
    img = sh.finish()
    draw = ImageDraw.Draw(img)
    if chrome:
        _static_text(draw, lay, spec)
    if dynamic and dt is not None:
        _dynamic_text(draw, lay, spec, dt, pct, charging, steps, bpm)
    return img


# --------------------------------------------------------------------------- #
# Public rendering API
# --------------------------------------------------------------------------- #


def render_background(
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    include_chrome: bool = False,
    spec: WatchfaceSpec | None = None,
) -> Image.Image:
    """Static background.

    ``include_chrome=False``: pure ``#000000``. ``True``: static dashboard frame
    (brackets, top bar dot/tag/divider, ruler track, cards, labels, glyphs, LED
    track) ready for dynamic sprite overlay.
    """
    _check_size(width, height)
    if not include_chrome:
        return Image.new("RGB", (width, height), DEFAULT_THEME.background)
    spec = spec or WatchfaceSpec(width=width, height=height)
    return _compose(width, height, spec, chrome=True, dynamic=False)


def render_digit_sprites(
    font_size: int, color: RGB = (244, 248, 255), colon_color: RGB | None = None
) -> dict[str, Image.Image]:
    """Return ``'0'..'9'`` and ``':'`` sprites on ``#000000``.

    All digit sprites share the same size (tabular cell, glyph centred) and the
    same height as ``':'`` so they can be packed side-by-side in a dial atlas.
    Sprites are RGB with a pure black background. The colon uses ``colon_color``
    (default: electric cyan accent).
    """
    colon_color = colon_color or DEFAULT_THEME.accent
    font = load_font("bold", font_size)
    cap_h = _cap_height(font)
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
    # colon: two crisp squares, same cell height
    colon_w = max(4, round(cell_w * 0.45))
    img = Image.new("RGB", (colon_w, cell_h), (0, 0, 0))
    d = ImageDraw.Draw(img)
    q = max(2, round(font_size * 0.105))
    x0 = (colon_w - q) // 2
    for frac in (0.30, 0.70):
        y0 = round(pad + cap_h * frac - q / 2)
        d.rectangle((x0, y0, x0 + q - 1, y0 + q - 1), fill=colon_color)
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
    steps: int = 6420,
    bpm: int = 72,
) -> Image.Image:
    """Render the full tech-dashboard watchface as an RGB image."""
    _check_size(width, height)
    spec = spec or WatchfaceSpec(width=width, height=height)
    pct = max(0, min(100, int(battery_percent)))
    return _compose(
        width, height, spec, chrome=True, dynamic=True, dt=dt, pct=pct, charging=charging, steps=steps, bpm=bpm
    )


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
    p.add_argument("--time", default=None, help="ISO datetime (default: now), e.g. 2026-11-29T18:42:35")
    p.add_argument("--battery", type=int, default=85)
    p.add_argument("--charging", action="store_true")
    p.add_argument("--steps", type=int, default=6420)
    p.add_argument("--bpm", type=int, default=72)
    args = p.parse_args(argv)

    dt = datetime.fromisoformat(args.time) if args.time else datetime.now()
    out = args.out or Path("preview_out") / f"preview_{args.width}x{args.height}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    img = render_preview(
        dt,
        args.battery,
        width=args.width,
        height=args.height,
        charging=args.charging,
        steps=args.steps,
        bpm=args.bpm,
    )
    img.save(out)
    print(f"wrote {out} ({args.width}x{args.height})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

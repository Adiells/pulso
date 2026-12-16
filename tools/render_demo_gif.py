#!/usr/bin/env python3
"""Generate the Pulso product-launch animated demo GIF (``docs/media/pulso-demo.gif``).

Renders a sleek, 800x450 16:9 product showcase inspired by modern hardware/CLI
launch demos (Apple / Linear / FlowCTL aesthetic) using **real compiled
``240x284`` ``0x2799`` watchface binaries** from this repository:

* Compiles all five built-in presets from :mod:`watchgui.design_gallery`
  (``arch_digital``, ``stacked_giant``, ``manjaro_tty``, ``ultra_minimal``,
  ``photo_hud``) through :func:`watchface.blueprint.compile_blueprint` and
  renders live ticking seconds + blinking ``:`` frames via
  :func:`watchface.dynamic.render_dynamic_composite`.
* Composites them inside a 2x-supersampled metallic smartwatch bezel with a
  ridged crown, side button, AMOLED curved corners, and subtle glass sheen.
* Pairs the watch with a 3-scene animated Pulso desktop UI showcase:
    1. Live Watchface Studio & Presets + circular Battery & Pomodoro rings
    2. Gemini AI Watchface Generation (``WatchfaceBlueprint`` JSON + audit pill)
    3. Guarded Anti-Brick DFU Flash (``RTL8762D 0x09`` / ``0x2799`` slot)
* Loops seamlessly back to Scene 1 and quantizes cleanly to stay sharp and
  well under 2.5 MB for GitHub README embedding.

Usage::

    python3 tools/render_demo_gif.py
    python3 tools/render_demo_gif.py --keyframes-dir /tmp
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from watchface.blueprint import compile_blueprint
from watchface.design import load_font as load_watchface_font
from watchface.dynamic import render_dynamic_composite
from watchface.packer import (
    ELEM_COLON_BLINK,
    ELEM_STATIC,
    REALTEK_HEADER_SIZE,
    WATCHFACE_MAGIC,
    rgb565_be_to_image,
    unpack_watchface_payload,
    validate_package,
)
from watchgui.design_gallery import (
    BUILTIN_PRESETS,
    BUILTIN_PRESET_ORDER,
    to_watchface_blueprint,
)

# ---------------------------------------------------------------------------
# Canvas, Timing & Palette Tokens
# ---------------------------------------------------------------------------

WIDTH = 800
HEIGHT = 450
FPS = 15
FRAME_DURATION_MS = 70  # GIF centisecond-aligned (~14.3 fps; 144 frames = 10.08s)
N_FRAMES = 144  # 48 frames per scene (3 seamless acts)
SCENE_FRAMES = N_FRAMES // 3

# Base sample timestamp (Tuesday, 15 Dec 2026, 18:42:10)
BASE_DT = datetime(2026, 12, 15, 18, 42, 10)
SAMPLE_BATTERY = 90
SAMPLE_HR = 72
SAMPLE_STEPS = 6420

# Core palette (deep matte obsidian + electric cyan + emerald)
BG_OBSIDIAN = (9, 12, 17)         # #090C11
GRID_DOT = (19, 26, 36)           # #131A24
CARD_BG = (15, 21, 30)            # #0F151E
CARD_BG_INNER = (10, 15, 23)      # #0A0F17
CARD_BORDER = (30, 41, 56)        # #1E2938
CARD_BORDER_SUBTLE = (23, 32, 45) # #17202D
CYAN = (34, 211, 238)             # #22D3EE
CYAN_BRIGHT = (0, 229, 255)       # #00E5FF
CYAN_DIM = (14, 116, 144)         # #0E7490
CYAN_TINT = (16, 43, 54)          # #102B36
EMERALD = (53, 191, 92)           # #35BF5C
EMERALD_BRIGHT = (110, 231, 183)  # #6EE7B7
EMERALD_TINT = (11, 38, 26)       # #0B261A
AMBER = (251, 191, 36)            # #FBBF24
TEXT_PRIMARY = (248, 250, 252)    # #F8FAFC
TEXT_SECONDARY = (148, 163, 184)  # #94A3B8
TEXT_MUTED = (90, 104, 124)       # #5A687C

# Watch stage geometry (Left Panel: x = 0..336)
WATCH_CX = 172
WATCH_CY = 224
SCREEN_W = 210
SCREEN_H = 248
SCREEN_X0 = WATCH_CX - SCREEN_W // 2  # 67
SCREEN_Y0 = WATCH_CY - SCREEN_H // 2  # 100
SCREEN_RADIUS = 34

# Right Panel geometry (x = 344..776, width = 432)
RP_X0 = 344
RP_X1 = 776
RP_W = RP_X1 - RP_X0

# Preset display metadata
PRESET_META: dict[str, tuple[str, tuple[int, int, int]]] = {
    "arch_digital": ("Arch Digital", CYAN_BRIGHT),
    "stacked_giant": ("Stacked Giant", (56, 189, 248)),
    "manjaro_tty": ("Manjaro TTY", EMERALD),
    "ultra_minimal": ("Ultra Minimal", TEXT_PRIMARY),
    "photo_hud": ("Photo HUD", (96, 165, 250)),
}

# ---------------------------------------------------------------------------
# Typography (Noto Sans + JetBrains Mono with graceful fallbacks)
# ---------------------------------------------------------------------------

_SANS_CANDIDATES: dict[str, list[str]] = {
    "regular": [
        "/usr/share/fonts/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
    ],
    "medium": [
        "/usr/share/fonts/noto/NotoSans-Medium.ttf",
        "/usr/share/fonts/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
    ],
    "semibold": [
        "/usr/share/fonts/noto/NotoSans-SemiBold.ttf",
        "/usr/share/fonts/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    ],
    "bold": [
        "/usr/share/fonts/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/liberation/LiberationSans-Bold.ttf",
    ],
    "extrabold": [
        "/usr/share/fonts/noto/NotoSans-ExtraBold.ttf",
        "/usr/share/fonts/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    ],
}

_MONO_CANDIDATES: dict[str, list[str]] = {
    "regular": [
        "/usr/share/fonts/TTF/JetBrainsMonoNerdFontMono-Regular.ttf",
        "/usr/share/fonts/TTF/JetBrainsMonoNerdFont-Regular.ttf",
        "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
    ],
    "medium": [
        "/usr/share/fonts/TTF/JetBrainsMonoNerdFontMono-Medium.ttf",
        "/usr/share/fonts/TTF/JetBrainsMonoNerdFont-Medium.ttf",
        "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
    ],
    "semibold": [
        "/usr/share/fonts/TTF/JetBrainsMonoNerdFontMono-SemiBold.ttf",
        "/usr/share/fonts/TTF/JetBrainsMonoNerdFontMono-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSansMono-Bold.ttf",
    ],
    "bold": [
        "/usr/share/fonts/TTF/JetBrainsMonoNerdFontMono-Bold.ttf",
        "/usr/share/fonts/TTF/JetBrainsMonoNerdFont-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSansMono-Bold.ttf",
    ],
}

_FONT_CACHE: dict[tuple[str, str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def load_ui_font(family: str, weight: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = (family, weight, size)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    table = _SANS_CANDIDATES if family == "sans" else _MONO_CANDIDATES
    for path in table.get(weight, table["regular"]):
        if Path(path).is_file():
            try:
                font = ImageFont.truetype(path, size)
                _FONT_CACHE[key] = font
                return font
            except OSError:
                continue
    fallback = load_watchface_font("bold" if "bold" in weight else "regular", size)
    _FONT_CACHE[key] = fallback
    return fallback


# ---------------------------------------------------------------------------
# Easing & Color Helpers
# ---------------------------------------------------------------------------


def clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def ease_out_cubic(t: float) -> float:
    t = clamp(t)
    return 1.0 - (1.0 - t) ** 3


def ease_in_out_cubic(t: float) -> float:
    t = clamp(t)
    return 4.0 * t * t * t if t < 0.5 else 1.0 - ((-2.0 * t + 2.0) ** 3) / 2.0


def ease_out_back(t: float) -> float:
    t = clamp(t)
    c1 = 1.45
    c3 = c1 + 1.0
    return 1.0 + c3 * ((t - 1.0) ** 3) + c1 * ((t - 1.0) ** 2)


def lerp_color(
    a: tuple[int, int, int],
    b: tuple[int, int, int],
    t: float,
) -> tuple[int, int, int]:
    t = clamp(t)
    return (
        int(round(a[0] + (b[0] - a[0]) * t)),
        int(round(a[1] + (b[1] - a[1]) * t)),
        int(round(a[2] + (b[2] - a[2]) * t)),
    )


def rgba(rgb: tuple[int, int, int], alpha: int) -> tuple[int, int, int, int]:
    return (rgb[0], rgb[1], rgb[2], max(0, min(255, int(alpha))))


def draw_tracked_text(
    draw: ImageDraw.ImageDraw,
    pos: tuple[float, float],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: Any,
    tracking: float = 0.0,
) -> float:
    x, y = pos
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill)
        x += draw.textlength(ch, font=font) + tracking
    return x


def draw_centered_text(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: Any,
) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((cx - tw / 2.0 - bbox[0], cy - th / 2.0 - bbox[1]), text, font=font, fill=fill)


# ---------------------------------------------------------------------------
# Real Compiled Watchface Cache (with Blinking Colon Simulation)
# ---------------------------------------------------------------------------


class CompiledWatchfaceDeck:
    """Compiles all 5 built-in presets into real audited ``0x2799`` binaries
    and renders cached ``210x248`` frames with live ticking seconds and
    alternating even/odd blinking colons.
    """

    def __init__(self) -> None:
        self.packages: dict[str, bytes] = {}
        self.size_kb: dict[str, float] = {}
        self.buffer_counts: dict[str, int] = {}
        self._colon_boxes: dict[str, list[tuple[int, int, int, int]]] = {}
        self._bg_images: dict[str, Image.Image] = {}
        self._frame_cache: dict[tuple[str, int], Image.Image] = {}

        for slug in BUILTIN_PRESET_ORDER:
            bp = to_watchface_blueprint(BUILTIN_PRESETS[slug])
            pkg = compile_blueprint(bp)
            report = validate_package(pkg, raise_on_unsafe=True)
            if not report.valid or report.warnings:
                raise RuntimeError(f"preset {slug!r} failed package audit: {report}")
            self.packages[slug] = pkg
            self.size_kb[slug] = len(pkg) / 1024.0
            self.buffer_counts[slug] = report.buffer_count

            payload = pkg if pkg[:4] == WATCHFACE_MAGIC else pkg[REALTEK_HEADER_SIZE:]
            parsed = unpack_watchface_payload(payload)
            bg = next(
                (
                    rgb565_be_to_image(el.width, el.height, el.rgb565_be)
                    for el in parsed.elements
                    if el.element_type == ELEM_STATIC and (el.width, el.height) == (240, 284)
                ),
                None,
            )
            if bg is not None:
                self._bg_images[slug] = bg
            self._colon_boxes[slug] = [
                (el.x, el.y, el.x + el.width, el.y + el.height)
                for el in parsed.elements
                if el.element_type == ELEM_COLON_BLINK
            ]

    def render_screen(self, slug: str, sec_offset: int) -> Image.Image:
        key = (slug, sec_offset)
        cached = self._frame_cache.get(key)
        if cached is not None:
            return cached

        dt = BASE_DT + timedelta(seconds=sec_offset)
        comp = render_dynamic_composite(
            self.packages[slug],
            dt=dt,
            hr=SAMPLE_HR,
            steps=SAMPLE_STEPS,
            battery_percent=SAMPLE_BATTERY,
        )
        # Blink colon on odd seconds by restoring static background behind colon box
        if dt.second % 2 == 1 and slug in self._bg_images:
            bg = self._bg_images[slug]
            for box in self._colon_boxes.get(slug, ()):
                comp.paste(bg.crop(box), (box[0], box[1]))

        scaled = comp.resize((SCREEN_W, SCREEN_H), Image.Resampling.LANCZOS)
        self._frame_cache[key] = scaled
        return scaled


# ---------------------------------------------------------------------------
# Pre-Rendered Static Layers (Backgrounds, Bezel, Header)
# ---------------------------------------------------------------------------


def build_background(glow_rgb: tuple[int, int, int]) -> Image.Image:
    """Render 800x450 deep matte obsidian background with subtle dot-grid and
    soft radial ambient glow behind the smartwatch.
    """
    img = Image.new("RGB", (WIDTH, HEIGHT), BG_OBSIDIAN)

    # Soft radial ambient glow (rendered at 1/4 res and smoothly upscaled for speed & smoothness)
    gw, gh = WIDTH // 4, HEIGHT // 4
    glow_small = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
    px = glow_small.load()
    cx_s = WATCH_CX / 4.0
    cy_s = WATCH_CY / 4.0
    rx_s = 190.0 / 4.0
    ry_s = 215.0 / 4.0
    for y in range(gh):
        dy = (y - cy_s) / ry_s
        dy2 = dy * dy
        for x in range(gw):
            dx = (x - cx_s) / rx_s
            d2 = dx * dx + dy2
            if d2 < 4.5:
                a = int(52.0 * math.exp(-0.55 * d2))
                if a > 0:
                    px[x, y] = (glow_rgb[0], glow_rgb[1], glow_rgb[2], a)
    glow_layer = glow_small.resize((WIDTH, HEIGHT), Image.Resampling.BICUBIC)
    img = Image.alpha_composite(img.convert("RGBA"), glow_layer)

    # Subtle secondary right-top ambient highlight
    glow2_small = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
    px2 = glow2_small.load()
    cx2, cy2 = 650.0 / 4.0, 50.0 / 4.0
    for y in range(gh):
        dy = (y - cy2) / 55.0
        for x in range(gw):
            dx = (x - cx2) / 70.0
            d2 = dx * dx + dy * dy
            if d2 < 4.0:
                a = int(18.0 * math.exp(-0.65 * d2))
                if a > 0:
                    px2[x, y] = (glow_rgb[0], glow_rgb[1], glow_rgb[2], a)
    img = Image.alpha_composite(img, glow2_small.resize((WIDTH, HEIGHT), Image.Resampling.BICUBIC))

    # Crisp technical dot grid (#131A24)
    draw = ImageDraw.Draw(img)
    step = 20
    for y in range(10, HEIGHT, step):
        for x in range(10, WIDTH, step):
            draw.rectangle((x, y, x + 1, y + 1), fill=rgba(GRID_DOT, 210))

    # Subtle vertical separator between left hardware stage and right Pulso UI
    draw.line((326, 26, 326, HEIGHT - 26), fill=rgba((28, 38, 52), 110), width=1)

    # Top-left hardware spec micro pill above watch
    pill_text = "WEARPRO c63C2 · 240×284"
    f_micro = load_ui_font("mono", "medium", 9)
    tb = draw.textbbox((0, 0), pill_text, font=f_micro)
    pw = (tb[2] - tb[0]) + 22
    ph = 20
    px0 = WATCH_CX - pw // 2
    py0 = 20
    draw.rounded_rectangle(
        (px0, py0, px0 + pw, py0 + ph),
        radius=10,
        fill=rgba((14, 20, 29), 220),
        outline=rgba((34, 47, 66), 190),
        width=1,
    )
    draw_centered_text(draw, WATCH_CX, py0 + ph / 2.0, pill_text, f_micro, TEXT_SECONDARY)

    return img.convert("RGB")


def build_watch_bezel_assets() -> tuple[Image.Image, Image.Image, Image.Image, Image.Image]:
    """Return ``(bezel_underlay, screen_mask, glass_sheen, dfu_ring_overlay)`` at 800x450.

    All curved chassis geometry is rendered at 2x supersampling and downsampled
    with LANCZOS for razor-sharp anti-aliasing.
    """
    ss = 2
    bw, bh = WIDTH * ss, HEIGHT * ss

    # --- 1. Underlay: soft drop shadow + subtle fluoroelastomer strap stubs + metallic chassis
    under = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))

    sx0 = SCREEN_X0 * ss
    sy0 = SCREEN_Y0 * ss
    sx1 = (SCREEN_X0 + SCREEN_W) * ss
    sy1 = (SCREEN_Y0 + SCREEN_H) * ss
    outer_pad = 14 * ss
    ox0, oy0, ox1, oy1 = sx0 - outer_pad, sy0 - outer_pad, sx1 + outer_pad, sy1 + outer_pad
    outer_r = (SCREEN_RADIUS + 13) * ss

    # Drop shadow
    shadow = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle(
        (ox0 + 4 * ss, oy0 + 10 * ss, ox1 + 4 * ss, oy1 + 14 * ss),
        radius=outer_r,
        fill=(0, 0, 0, 175),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=14 * ss))
    under = Image.alpha_composite(under, shadow)

    # Top & bottom watch strap stubs fading smoothly into the obsidian backdrop
    strap_w = 132 * ss
    strap_x0 = WATCH_CX * ss - strap_w // 2
    strap_x1 = strap_x0 + strap_w
    strap_h = 34 * ss
    for direction in (-1, 1):
        strap = Image.new("RGBA", (strap_w, strap_h), (0, 0, 0, 0))
        sp = strap.load()
        for y in range(strap_h):
            # Fade out away from bezel
            frac = (y / float(strap_h - 1)) if direction == -1 else (1.0 - y / float(strap_h - 1))
            alpha = int(215 * (frac ** 1.45))
            for x in range(strap_w):
                # Subtle horizontal cylindrical shading across strap width
                nx = (x / float(strap_w - 1)) * 2.0 - 1.0
                shade = max(0.0, 1.0 - 0.45 * nx * nx)
                r = int(22 * shade + 5)
                g = int(28 * shade + 7)
                b = int(38 * shade + 10)
                if abs(nx) > 0.94:
                    r, g, b = min(255, r + 14), min(255, g + 18), min(255, b + 24)
                sp[x, y] = (r, g, b, alpha)
        sy_pos = (oy0 - strap_h + 6 * ss) if direction == -1 else (oy1 - 6 * ss)
        under.alpha_composite(strap, (strap_x0, sy_pos))

    # Metallic Digital Crown (right side, ridged knurling)
    ud = ImageDraw.Draw(under)
    crown_x0 = ox1 - 2 * ss
    crown_x1 = ox1 + 9 * ss
    crown_y0 = sy0 + 48 * ss
    crown_y1 = sy0 + 96 * ss
    ud.rounded_rectangle(
        (crown_x0, crown_y0, crown_x1, crown_y1),
        radius=4 * ss,
        fill=(58, 67, 82, 255),
        outline=(24, 30, 39, 255),
        width=ss,
    )
    # Specular highlight & ridges on crown
    for ry in range(crown_y0 + 5 * ss, crown_y1 - 4 * ss, 4 * ss):
        ud.line((crown_x0 + 3 * ss, ry, crown_x1 - 2 * ss, ry), fill=(112, 126, 148, 220), width=ss)
        ud.line((crown_x0 + 3 * ss, ry + ss, crown_x1 - 2 * ss, ry + ss), fill=(26, 32, 42, 220), width=ss)

    # Flush Metallic Side Button (below crown)
    btn_x0 = ox1 - 2 * ss
    btn_x1 = ox1 + 6 * ss
    btn_y0 = sy0 + 124 * ss
    btn_y1 = sy0 + 170 * ss
    ud.rounded_rectangle(
        (btn_x0, btn_y0, btn_x1, btn_y1),
        radius=3 * ss,
        fill=(50, 58, 72, 255),
        outline=(22, 28, 36, 255),
        width=ss,
    )
    ud.line((btn_x1 - 2 * ss, btn_y0 + 5 * ss, btn_x1 - 2 * ss, btn_y1 - 5 * ss), fill=(104, 118, 138, 180), width=ss)

    # Outer aluminum bezel with smooth diagonal metallic gradient
    bezel_w = ox1 - ox0
    bezel_h = oy1 - oy0
    metal = Image.new("RGBA", (bezel_w, bezel_h), (0, 0, 0, 0))
    mp = metal.load()
    c_hi = (78, 90, 108)
    c_mid = (28, 35, 45)      # #1C232D
    c_dark = (14, 18, 25)
    c_bounce = (52, 62, 78)
    for y in range(bezel_h):
        yf = y / float(bezel_h - 1)
        for x in range(bezel_w):
            xf = x / float(bezel_w - 1)
            diag = 0.55 * xf + 0.45 * yf
            if diag < 0.35:
                col = lerp_color(c_hi, c_mid, diag / 0.35)
            elif diag < 0.72:
                col = lerp_color(c_mid, c_dark, (diag - 0.35) / 0.37)
            else:
                col = lerp_color(c_dark, c_bounce, (diag - 0.72) / 0.28)
            mp[x, y] = (col[0], col[1], col[2], 255)

    bezel_mask = Image.new("L", (bezel_w, bezel_h), 0)
    ImageDraw.Draw(bezel_mask).rounded_rectangle(
        (0, 0, bezel_w - 1, bezel_h - 1), radius=outer_r, fill=255
    )
    metal.putalpha(bezel_mask)
    under.alpha_composite(metal, (ox0, oy0))

    # Crisp outer specular rim & recessed matte-black glass lip
    ud.rounded_rectangle(
        (ox0, oy0, ox1 - 1, oy1 - 1),
        radius=outer_r,
        outline=(110, 126, 148, 145),
        width=ss,
    )
    lip_pad = 9 * ss
    ud.rounded_rectangle(
        (sx0 - lip_pad, sy0 - lip_pad, sx1 + lip_pad, sy1 + lip_pad),
        radius=(SCREEN_RADIUS + 8) * ss,
        fill=(6, 8, 11, 255),
        outline=(54, 64, 80, 110),
        width=ss,
    )
    # Pure #000000 inner screen backing
    ud.rounded_rectangle(
        (sx0 - 2 * ss, sy0 - 2 * ss, sx1 + 2 * ss, sy1 + 2 * ss),
        radius=(SCREEN_RADIUS + 1) * ss,
        fill=(0, 0, 0, 255),
    )

    bezel_underlay = under.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)

    # --- 2. Screen rounded-corner alpha mask (SCREEN_W x SCREEN_H)
    mask_2x = Image.new("L", (SCREEN_W * ss, SCREEN_H * ss), 0)
    ImageDraw.Draw(mask_2x).rounded_rectangle(
        (0, 0, SCREEN_W * ss - 1, SCREEN_H * ss - 1),
        radius=SCREEN_RADIUS * ss,
        fill=255,
    )
    screen_mask = mask_2x.resize((SCREEN_W, SCREEN_H), Image.Resampling.LANCZOS)

    # --- 3. Subtle diagonal AMOLED curved-glass sheen overlay (SCREEN_W x SCREEN_H)
    sheen = Image.new("RGBA", (SCREEN_W * ss, SCREEN_H * ss), (0, 0, 0, 0))
    shd = ImageDraw.Draw(sheen)
    shd.polygon(
        [
            (0, 0),
            (int(SCREEN_W * ss * 0.62), 0),
            (0, int(SCREEN_H * ss * 0.42)),
        ],
        fill=(255, 255, 255, 13),
    )
    # Crisp 1px inner screen rim highlight
    shd.rounded_rectangle(
        (0, 0, SCREEN_W * ss - 1, SCREEN_H * ss - 1),
        radius=SCREEN_RADIUS * ss,
        outline=(255, 255, 255, 28),
        width=ss,
    )
    sheen_small = sheen.resize((SCREEN_W, SCREEN_H), Image.Resampling.LANCZOS)
    # Clip sheen to screen_mask
    sheen_alpha = ImageChops.multiply(sheen_small.split()[3], screen_mask)
    sheen_small.putalpha(sheen_alpha)

    # --- 4. Glowing bezel ring used during Scene 3 DFU transfer/activation
    ring = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring)
    rd.rounded_rectangle(
        (ox0 - 2 * ss, oy0 - 2 * ss, ox1 + 2 * ss, oy1 + 2 * ss),
        radius=outer_r + 2 * ss,
        outline=(34, 211, 238, 220),
        width=3 * ss,
    )
    ring = ring.filter(ImageFilter.GaussianBlur(radius=3 * ss))
    rd2 = ImageDraw.Draw(ring)
    rd2.rounded_rectangle(
        (ox0 - 1 * ss, oy0 - 1 * ss, ox1 + 1 * ss, oy1 + 1 * ss),
        radius=outer_r + 1 * ss,
        outline=(110, 231, 183, 210),
        width=int(1.5 * ss),
    )
    dfu_ring = ring.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)

    return bezel_underlay, screen_mask, sheen_small, dfu_ring


def build_header_layer() -> Image.Image:
    """Pre-render the always-visible Pulso top header bar on the right panel."""
    layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # Glowing cyan brand dot
    dot_cx, dot_cy = RP_X0 + 10, 42
    d.ellipse((dot_cx - 9, dot_cy - 9, dot_cx + 9, dot_cy + 9), fill=rgba(CYAN, 40))
    d.ellipse((dot_cx - 5, dot_cy - 5, dot_cx + 5, dot_cy + 5), fill=rgba(CYAN_BRIGHT, 255))

    # "PULSO" wordmark
    f_brand = load_ui_font("sans", "extrabold", 20)
    end_x = draw_tracked_text(d, (RP_X0 + 25, 29), "PULSO", f_brand, TEXT_PRIMARY, tracking=2.4)

    # Tiny "v2" accent pill
    vx0 = int(end_x) + 6
    d.rounded_rectangle(
        (vx0, 33, vx0 + 26, 50),
        radius=6,
        fill=rgba(CYAN_TINT, 240),
        outline=rgba(CYAN, 120),
        width=1,
    )
    f_v2 = load_ui_font("mono", "bold", 10)
    draw_centered_text(d, vx0 + 13, 41.5, "v2", f_v2, CYAN)

    # Right live connection status pill: "● Connected · 90% · -56 dBm"
    pill_str = "Connected · 90% · -56 dBm"
    f_pill = load_ui_font("mono", "medium", 11)
    tb = d.textbbox((0, 0), pill_str, font=f_pill)
    tw = tb[2] - tb[0]
    pw = tw + 30
    ph = 26
    px1 = RP_X1
    px0 = px1 - pw
    py0 = 29
    d.rounded_rectangle(
        (px0, py0, px1, py0 + ph),
        radius=13,
        fill=rgba((14, 24, 34), 240),
        outline=rgba((32, 54, 70), 220),
        width=1,
    )
    # Glowing emerald dot inside pill
    pdot_x = px0 + 13
    pdot_y = py0 + ph // 2
    d.ellipse((pdot_x - 5, pdot_y - 5, pdot_x + 5, pdot_y + 5), fill=rgba(EMERALD, 65))
    d.ellipse((pdot_x - 3, pdot_y - 3, pdot_x + 3, pdot_y + 3), fill=rgba(EMERALD, 255))
    d.text((px0 + 22, py0 + 6), pill_str, font=f_pill, fill=(215, 232, 245, 255))

    # Hairline divider under header
    d.line((RP_X0, 68, RP_X1, 68), fill=rgba(CARD_BORDER_SUBTLE, 255), width=1)

    return layer


# ---------------------------------------------------------------------------
# Reusable Crisp Vector Widgets (2x Supersampled Rings & Step Bar)
# ---------------------------------------------------------------------------


def render_ring_gauge(
    size: int,
    fraction: float,
    color_start: tuple[int, int, int],
    color_end: tuple[int, int, int],
    value_text: str,
    sub_text: str,
    *,
    value_font_size: int = 21,
) -> Image.Image:
    """Render a 2x-supersampled circular ring gauge with smooth round caps."""
    ss = 2
    s = size * ss
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    cx = cy = s / 2.0
    radius = (size * 0.41) * ss
    stroke = 8 * ss
    half_stroke = stroke / 2.0

    # Background track ring
    bbox = (cx - radius, cy - radius, cx + radius, cy + radius)
    d.arc(bbox, start=0, end=360, fill=(26, 36, 51, 255), width=stroke)

    frac = clamp(fraction)
    if frac > 0.004:
        sweep_deg = 360.0 * frac
        steps = max(24, int(sweep_deg / 3.0))
        start_rad = -math.pi / 2.0
        for i in range(steps):
            t0 = i / float(steps)
            t1 = (i + 1) / float(steps)
            a0 = start_rad + (sweep_deg * t0) * math.pi / 180.0
            a1 = start_rad + (sweep_deg * t1) * math.pi / 180.0
            x0, y0 = cx + radius * math.cos(a0), cy + radius * math.sin(a0)
            x1, y1 = cx + radius * math.cos(a1), cy + radius * math.sin(a1)
            col = lerp_color(color_start, color_end, (t0 + t1) * 0.5)
            d.line((x0, y0, x1, y1), fill=rgba(col, 255), width=stroke)
            # Small joint circle to keep stroke seamless
            if i % 2 == 0:
                d.ellipse(
                    (x0 - half_stroke, y0 - half_stroke, x0 + half_stroke, y0 + half_stroke),
                    fill=rgba(col, 255),
                )
        # Clean rounded start & end caps
        for angle, col in (
            (start_rad, color_start),
            (start_rad + sweep_deg * math.pi / 180.0, color_end),
        ):
            ex = cx + radius * math.cos(angle)
            ey = cy + radius * math.sin(angle)
            d.ellipse(
                (ex - half_stroke, ey - half_stroke, ex + half_stroke, ey + half_stroke),
                fill=rgba(col, 255),
            )

    out = img.resize((size, size), Image.Resampling.LANCZOS)
    od = ImageDraw.Draw(out)
    f_val = load_ui_font("mono", "bold", value_font_size)
    f_sub = load_ui_font("sans", "medium", 10)
    draw_centered_text(od, size / 2.0, size / 2.0 - 7, value_text, f_val, TEXT_PRIMARY)
    draw_centered_text(od, size / 2.0, size / 2.0 + 13, sub_text, f_sub, TEXT_SECONDARY)
    return out


def draw_scene_tabs(draw: ImageDraw.ImageDraw, scene_idx: int, scene_progress: float) -> None:
    """Draw the 3-act scene progress indicator bar directly under the header."""
    tabs = [
        ("01", "Studio & Telemetry"),
        ("02", "AI Blueprint"),
        ("03", "Safe DFU"),
    ]
    tab_w = (RP_W - 16) // 3
    y0 = 78
    f_num = load_ui_font("mono", "bold", 10)
    f_lbl = load_ui_font("sans", "semibold", 11)

    for idx, (num, label) in enumerate(tabs):
        tx0 = RP_X0 + idx * (tab_w + 8)
        tx1 = tx0 + tab_w
        active = idx == scene_idx
        accent = EMERALD if (idx == 2 and scene_progress > 0.55) else CYAN

        num_col = accent if active else TEXT_MUTED
        lbl_col = TEXT_PRIMARY if active else TEXT_MUTED

        draw.text((tx0, y0), num, font=f_num, fill=num_col)
        draw.text((tx0 + 18, y0 - 1), label, font=f_lbl, fill=lbl_col)

        # Track line
        bar_y = y0 + 19
        draw.rounded_rectangle((tx0, bar_y, tx1, bar_y + 2), radius=1, fill=CARD_BORDER_SUBTLE)
        if active:
            fill_w = max(8, int((tx1 - tx0) * clamp(scene_progress)))
            draw.rounded_rectangle((tx0, bar_y, tx0 + fill_w, bar_y + 2), radius=1, fill=accent)
        elif idx < scene_idx:
            draw.rounded_rectangle((tx0, bar_y, tx1, bar_y + 2), radius=1, fill=rgba(CYAN_DIM, 160))


# ---------------------------------------------------------------------------
# Scene Renderers (Right Panel Stage: y = 112..426)
# ---------------------------------------------------------------------------


def render_scene_1(local_f: int) -> Image.Image:
    """Scene 1 (0..47): Live Watchface Studio Presets + Battery & Pomodoro Rings."""
    layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # Which preset is highlighted in Scene 1
    if local_f < 16:
        active_slug = "arch_digital"
    elif local_f < 32:
        active_slug = "stacked_giant"
    else:
        active_slug = "manjaro_tty"

    # --- Card A: Preset Selector Pills (y = 112..236)
    cx0, cy0, cx1, cy1 = RP_X0, 112, RP_X1, 236
    d.rounded_rectangle(
        (cx0, cy0, cx1, cy1),
        radius=14,
        fill=rgba(CARD_BG, 240),
        outline=rgba(CARD_BORDER, 220),
        width=1,
    )
    f_cap = load_ui_font("mono", "semibold", 10)
    d.text((cx0 + 16, cy0 + 12), "WATCHFACE STUDIO · BUILT-IN PRESETS", font=f_cap, fill=TEXT_SECONDARY)
    d.text((cx1 - 74, cy0 + 12), "5 PRESETS", font=f_cap, fill=CYAN)

    # Two rows of clean selector pills: 3 top, 2 bottom
    row1 = ["arch_digital", "stacked_giant", "manjaro_tty"]
    row2 = ["ultra_minimal", "photo_hud"]
    f_pill = load_ui_font("sans", "semibold", 12)
    f_pill_dim = load_ui_font("sans", "medium", 12)

    pill_h = 34
    gap = 10
    inner_w = (cx1 - cx0) - 32
    w1 = (inner_w - 2 * gap) // 3
    for i, slug in enumerate(row1):
        px0 = cx0 + 16 + i * (w1 + gap)
        py0 = cy0 + 38
        px1 = px0 + w1
        py1 = py0 + pill_h
        label, dot_col = PRESET_META[slug]
        is_sel = slug == active_slug
        if is_sel:
            accent = EMERALD if slug == "manjaro_tty" else CYAN
            fill_bg = EMERALD_TINT if slug == "manjaro_tty" else CYAN_TINT
            d.rounded_rectangle((px0, py0, px1, py1), radius=10, fill=rgba(fill_bg, 255), outline=rgba(accent, 255), width=2)
        else:
            d.rounded_rectangle((px0, py0, px1, py1), radius=10, fill=rgba(CARD_BG_INNER, 230), outline=rgba(CARD_BORDER, 180), width=1)
        d.ellipse((px0 + 10, py0 + 13, px0 + 18, py0 + 21), fill=dot_col)
        d.text((px0 + 24, py0 + 9), label, font=f_pill if is_sel else f_pill_dim, fill=TEXT_PRIMARY if is_sel else TEXT_SECONDARY)

    w2 = (inner_w - gap) // 2
    for i, slug in enumerate(row2):
        px0 = cx0 + 16 + i * (w2 + gap)
        py0 = cy0 + 80
        px1 = px0 + w2
        py1 = py0 + pill_h
        label, dot_col = PRESET_META[slug]
        d.rounded_rectangle((px0, py0, px1, py1), radius=10, fill=rgba(CARD_BG_INNER, 210), outline=rgba(CARD_BORDER, 160), width=1)
        d.ellipse((px0 + 12, py0 + 13, px0 + 20, py0 + 21), fill=dot_col)
        d.text((px0 + 28, py0 + 9), label, font=f_pill_dim, fill=TEXT_SECONDARY)
        tag = "AMOLED" if slug == "ultra_minimal" else "PHOTO"
        f_tag = load_ui_font("mono", "medium", 9)
        d.text((px1 - 46, py0 + 11), tag, font=f_tag, fill=TEXT_MUTED)

    # --- Card B: Side-by-side Live Circular Gauges (y = 250..426)
    g_y0, g_y1 = 250, 426
    g_gap = 14
    g_w = (RP_W - g_gap) // 2

    # Animate cubic ease-out fills over the first ~26 frames
    fill_t = ease_out_cubic(local_f / 26.0)
    bat_frac = 0.90 * fill_t
    bat_val = int(round(90 * fill_t))

    # Pomodoro ticks down live from 24:59 -> 24:57 during Scene 1 (24:58 settled)
    pomo_elapsed_s = min(2, local_f // 18)
    pomo_rem_s = 25 * 60 - 1 - pomo_elapsed_s
    pomo_mm, pomo_ss = divmod(pomo_rem_s, 60)
    pomo_frac = (pomo_rem_s / float(25 * 60)) * fill_t

    # Left Gauge Card: Battery (90%)
    bx0, bx1 = RP_X0, RP_X0 + g_w
    d.rounded_rectangle((bx0, g_y0, bx1, g_y1), radius=14, fill=rgba(CARD_BG, 240), outline=rgba(CARD_BORDER, 220), width=1)
    d.text((bx0 + 16, g_y0 + 12), "BATTERY", font=f_cap, fill=TEXT_SECONDARY)
    d.text((bx1 - 68, g_y0 + 12), "BLE GATT", font=f_cap, fill=EMERALD)

    bat_ring = render_ring_gauge(
        118,
        bat_frac,
        CYAN,
        EMERALD,
        f"{bat_val}%",
        "~5d left",
        value_font_size=22,
    )
    layer.alpha_composite(bat_ring, (bx0 + (g_w - 118) // 2, g_y0 + 38))

    # Right Gauge Card: Pomodoro (24:58)
    px0, px1 = bx1 + g_gap, RP_X1
    d.rounded_rectangle((px0, g_y0, px1, g_y1), radius=14, fill=rgba(CARD_BG, 240), outline=rgba(CARD_BORDER, 220), width=1)
    d.text((px0 + 16, g_y0 + 12), "POMODORO", font=f_cap, fill=TEXT_SECONDARY)
    d.text((px1 - 50, g_y0 + 12), "FOCUS", font=f_cap, fill=CYAN)

    pomo_ring = render_ring_gauge(
        118,
        pomo_frac,
        (14, 165, 233),
        CYAN_BRIGHT,
        f"{pomo_mm:02d}:{pomo_ss:02d}",
        "Focus #1",
        value_font_size=20,
    )
    layer.alpha_composite(pomo_ring, (px0 + (g_w - 118) // 2, g_y0 + 38))

    return layer


def render_scene_2(local_f: int, arch_kb: float) -> Image.Image:
    """Scene 2 (48..95): AI Watchface Generation (WatchfaceBlueprint JSON + Audit)."""
    layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    f_cap = load_ui_font("mono", "semibold", 10)
    f_prompt = load_ui_font("sans", "medium", 13)
    f_code = load_ui_font("mono", "regular", 11)
    f_code_b = load_ui_font("mono", "bold", 11)

    # --- 1. Prompt Card (y = 112..186)
    d.rounded_rectangle((RP_X0, 112, RP_X1, 186), radius=14, fill=rgba(CARD_BG, 242), outline=rgba(CARD_BORDER, 220), width=1)
    # Crisp vector 4-point sparkle icon (avoids font-missing Unicode tofu)
    scx, scy = RP_X0 + 20, 129
    d.polygon(
        [
            (scx, scy - 6),
            (scx + 2, scy - 2),
            (scx + 6, scy),
            (scx + 2, scy + 2),
            (scx, scy + 6),
            (scx - 2, scy + 2),
            (scx - 6, scy),
            (scx - 2, scy - 2),
        ],
        fill=CYAN_BRIGHT,
    )
    d.text((RP_X0 + 31, 123), "GEMINI AI STUDIO · PROMPT", font=f_cap, fill=CYAN)
    # Model badge
    d.rounded_rectangle((RP_X1 - 122, 120, RP_X1 - 14, 138), radius=6, fill=rgba(CYAN_TINT, 210), outline=rgba(CYAN, 95), width=1)
    draw_centered_text(d, RP_X1 - 68, 129, "gemini-2.5-flash", load_ui_font("mono", "medium", 9), CYAN)

    # Prompt text input box
    d.rounded_rectangle((RP_X0 + 14, 144, RP_X1 - 14, 176), radius=8, fill=rgba(CARD_BG_INNER, 255), outline=rgba((36, 56, 76), 220), width=1)
    prompt_full = "Retro cyan terminal · huge time + steps"
    typed_n = int(round(clamp((local_f - 1) / 18.0) * len(prompt_full)))
    typed_str = prompt_full[:typed_n]
    d.text((RP_X0 + 24, 152), typed_str, font=f_prompt, fill=TEXT_PRIMARY)

    # Blinking cyan caret
    if typed_n < len(prompt_full) or (local_f % 8) < 4:
        caret_x = RP_X0 + 25 + d.textlength(typed_str, font=f_prompt)
        d.rectangle((caret_x, 151, caret_x + 2, 169), fill=CYAN_BRIGHT)

    # --- 2. Compact Syntax-Highlighted Blueprint JSON Card (y = 196..364)
    jx0, jy0, jx1, jy1 = RP_X0, 196, RP_X1, 364
    d.rounded_rectangle((jx0, jy0, jx1, jy1), radius=14, fill=rgba(CARD_BG_INNER, 248), outline=rgba(CARD_BORDER, 230), width=1)
    # Code editor top header bar
    d.rounded_rectangle((jx0 + 1, jy0 + 1, jx1 - 1, jy0 + 26), radius=13, fill=rgba((18, 26, 38), 255))
    d.rectangle((jx0 + 1, jy0 + 14, jx1 - 1, jy0 + 26), fill=rgba((18, 26, 38), 255))
    d.line((jx0 + 1, jy0 + 26, jx1 - 1, jy0 + 26), fill=rgba(CARD_BORDER_SUBTLE, 255), width=1)
    for idx, dot_c in enumerate(((239, 68, 68), (245, 158, 11), (34, 197, 94))):
        dx = jx0 + 16 + idx * 12
        d.ellipse((dx - 3, jy0 + 10, dx + 3, jy0 + 16), fill=rgba(dot_c, 190))
    d.text((jx0 + 56, jy0 + 7), "watchface_blueprint.json", font=load_ui_font("mono", "medium", 10), fill=TEXT_SECONDARY)
    d.text((jx1 - 102, jy0 + 7), "WatchfaceBlueprint", font=load_ui_font("mono", "medium", 9), fill=TEXT_MUTED)

    # Syntax-colored tokens per line
    C_PUN = (110, 128, 152)
    C_KEY = (125, 211, 252)
    C_STR = (110, 231, 183)
    C_NUM = (251, 191, 36)

    code_lines: list[list[tuple[str, tuple[int, int, int]]]] = [
        [("{", C_PUN)],
        [('  "schema_version"', C_KEY), (": ", C_PUN), ("1", C_NUM), (",", C_PUN)],
        [('  "background"', C_KEY), (": { ", C_PUN), ('"type"', C_KEY), (": ", C_PUN), ('"grid"', C_STR), (", ", C_PUN), ('"step"', C_KEY), (": ", C_PUN), ("16", C_NUM), (" },", C_PUN)],
        [('  "widgets"', C_KEY), (": [", C_PUN)],
        [('    { ', C_PUN), ('"role"', C_KEY), (": ", C_PUN), ('"hour_tens"', C_STR), (", ", C_PUN), ('"x"', C_KEY), (": ", C_PUN), ("17", C_NUM), (", ", C_PUN), ('"y"', C_KEY), (": ", C_PUN), ("50", C_NUM), (",", C_PUN)],
        [('      "font_size"', C_KEY), (": ", C_PUN), ("73", C_NUM), (", ", C_PUN), ('"color"', C_KEY), (": ", C_PUN), ('"#00E5FF"', C_STR), (" },", C_PUN)],
        [('    { ', C_PUN), ('"role"', C_KEY), (": ", C_PUN), ('"steps"', C_STR), (", ", C_PUN), ('"x"', C_KEY), (": ", C_PUN), ("128", C_NUM), (", ", C_PUN), ('"w"', C_KEY), (": ", C_PUN), ("15", C_NUM), (" }", C_PUN)],
        [("  ]", C_PUN), (" }", C_PUN)],
    ]

    for li, tokens in enumerate(code_lines):
        line_t = ease_out_cubic((local_f - (8 + li * 2.0)) / 6.0)
        if line_t <= 0.01:
            continue
        alpha = int(255 * line_t)
        ly = jy0 + 34 + li * 16 + int(round((1.0 - line_t) * 4))
        lx = jx0 + 16
        for text_seg, col in tokens:
            d.text((lx, ly), text_seg, font=f_code, fill=rgba(col, alpha))
            lx += d.textlength(text_seg, font=f_code)
            # Inline cyan color swatch right after "#00E5FF"
            if text_seg == '"#00E5FF"':
                sw_x = int(lx) + 5
                d.rounded_rectangle((sw_x, ly + 2, sw_x + 10, ly + 12), radius=2, fill=rgba(CYAN_BRIGHT, alpha), outline=rgba(TEXT_PRIMARY, int(alpha * 0.6)), width=1)
                lx += 16

    # --- 3. Green Audit Pill popping in (y = 376..424)
    audit_t = ease_out_back((local_f - 24) / 9.0) if local_f >= 24 else 0.0
    if audit_t > 0.01:
        a_alpha = int(255 * clamp((local_f - 24) / 6.0))
        y_off = int(round((1.0 - min(1.0, audit_t)) * 10))
        ay0, ay1 = 376 + y_off, 422 + y_off
        # Subtle outer emerald glow
        d.rounded_rectangle((RP_X0 - 1, ay0 - 1, RP_X1 + 1, ay1 + 1), radius=13, outline=rgba(EMERALD, int(a_alpha * 0.35)), width=2)
        d.rounded_rectangle(
            (RP_X0, ay0, RP_X1, ay1),
            radius=12,
            fill=rgba(EMERALD_TINT, a_alpha),
            outline=rgba(EMERALD, a_alpha),
            width=1,
        )
        # Checkmark badge
        ccx, ccy = RP_X0 + 24, (ay0 + ay1) // 2
        d.ellipse((ccx - 10, ccy - 10, ccx + 10, ccy + 10), fill=rgba(EMERALD, a_alpha))
        d.line([(ccx - 4, ccy), (ccx - 1, ccy + 3), (ccx + 5, ccy - 4)], fill=rgba((6, 24, 15), a_alpha), width=2)

        audit_text = f"0x2799 · {arch_kb:.1f} KB · 0 overlaps · VALID"
        d.text((RP_X0 + 44, ay0 + 15), audit_text, font=f_code_b, fill=rgba(EMERALD_BRIGHT, a_alpha))

    return layer


def render_scene_3(local_f: int, buffer_count: int) -> Image.Image:
    """Scene 3 (96..143): Guarded Anti-Brick DFU Flash (RTL8762D 0x09 / 0x2799)."""
    layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    f_title = load_ui_font("sans", "bold", 14)
    f_cap = load_ui_font("mono", "semibold", 10)
    f_mono = load_ui_font("mono", "medium", 11)
    f_mono_b = load_ui_font("mono", "bold", 11)
    f_pct = load_ui_font("mono", "bold", 19)

    # Progress smoothly fills 0% -> 100% across frames 5..24 of Scene 3
    prog = ease_in_out_cubic((local_f - 5) / 19.0)
    pct = int(round(prog * 100))
    buf_now = max(0, min(buffer_count, int(round(prog * buffer_count))))
    is_validated = local_f >= 25
    is_activated = local_f >= 27

    # --- 1. Main DFU Card (y = 112..350)
    cx0, cy0, cx1, cy1 = RP_X0, 112, RP_X1, 350
    d.rounded_rectangle((cx0, cy0, cx1, cy1), radius=14, fill=rgba(CARD_BG, 244), outline=rgba(CARD_BORDER, 225), width=1)

    # Header
    d.text((cx0 + 16, cy0 + 14), "Safe DFU Flash · RTL8762D (0x09)", font=f_title, fill=TEXT_PRIMARY)
    d.rounded_rectangle((cx1 - 110, cy0 + 14, cx1 - 14, cy0 + 34), radius=7, fill=rgba(CYAN_TINT, 240), outline=rgba(CYAN, 150), width=1)
    draw_centered_text(d, cx1 - 62, cy0 + 24, "0x2799 ONLY", load_ui_font("mono", "bold", 9), CYAN)

    # Pre-flight anti-brick safety pills (y = 158..190)
    checks = [
        ("✓ IC 0x09", 1),
        ("✓ BAT 90% ≥ 30%", 3),
        ("✓ watchd paused", 5),
    ]
    cw = (RP_W - 32 - 16) // 3
    for i, (label, start_f) in enumerate(checks):
        px0 = cx0 + 16 + i * (cw + 8)
        px1 = px0 + cw
        py0, py1 = cy0 + 46, cy0 + 76
        ready = local_f >= start_f
        bg = EMERALD_TINT if ready else CARD_BG_INNER
        bd = EMERALD if ready else CARD_BORDER
        fg = EMERALD_BRIGHT if ready else TEXT_MUTED
        d.rounded_rectangle((px0, py0, px1, py1), radius=8, fill=rgba(bg, 235), outline=rgba(bd, 175), width=1)
        draw_centered_text(d, (px0 + px1) / 2.0, (py0 + py1) / 2.0, label, load_ui_font("mono", "medium", 10), fg)

    # Progress section (y = 204..284)
    status_lbl = "Transfer complete · AppData6" if pct >= 100 else "Streaming AppData6 (0x2799)..."
    d.text((cx0 + 16, cy0 + 96), status_lbl, font=load_ui_font("sans", "medium", 12), fill=TEXT_SECONDARY)
    pct_str = f"{pct:3d}%"
    pct_col = EMERALD_BRIGHT if pct >= 100 else CYAN_BRIGHT
    pw = d.textlength(pct_str, font=f_pct)
    d.text((cx1 - 16 - pw, cy0 + 90), pct_str, font=f_pct, fill=pct_col)

    # Sleek rounded progress bar with cyan->emerald gradient
    bx0, by0, bx1, by1 = cx0 + 16, cy0 + 122, cx1 - 16, cy0 + 138
    d.rounded_rectangle((bx0, by0, bx1, by1), radius=8, fill=rgba((19, 28, 40), 255), outline=rgba(CARD_BORDER, 200), width=1)
    bar_w = int(round((bx1 - bx0 - 2) * prog))
    if bar_w >= 6:
        # Horizontal gradient fill inside clipped mask
        grad = Image.new("RGBA", (bar_w, by1 - by0 - 2), (0, 0, 0, 0))
        gp = grad.load()
        gh = by1 - by0 - 2
        for x in range(bar_w):
            t = x / float(max(1, bx1 - bx0 - 2))
            c = lerp_color(CYAN_BRIGHT, EMERALD, t)
            for y in range(gh):
                gp[x, y] = (c[0], c[1], c[2], 255)
        gmask = Image.new("L", (bar_w, gh), 0)
        ImageDraw.Draw(gmask).rounded_rectangle((0, 0, bar_w - 1, gh - 1), radius=7, fill=255)
        grad.putalpha(gmask)
        layer.alpha_composite(grad, (bx0 + 1, by0 + 1))
        # Subtle bright specular tip while transferring
        if pct < 100:
            tip_x = bx0 + 1 + bar_w - 4
            d.ellipse((tip_x - 3, by0 + 2, tip_x + 3, by1 - 2), fill=rgba(TEXT_PRIMARY, 200))

    # Live AES/CRC telemetry line
    crc_status = "CRC16 OK" if buf_now > 0 else "READY"
    telem = f"AES-256-ECB · {buf_now:02d}/{buffer_count:02d} buffers · {crc_status}"
    d.text((cx0 + 16, cy0 + 148), telem, font=f_mono, fill=TEXT_PRIMARY if pct >= 100 else TEXT_SECONDARY)

    # DFU State Machine Pipeline Steps (y = 294..332)
    d.line((cx0 + 16, cy0 + 174, cx1 - 16, cy0 + 174), fill=rgba(CARD_BORDER_SUBTLE, 255), width=1)
    steps = [
        ("0x0a Buffers", pct >= 100),
        ("0x03 Validate", is_validated),
        ("0x04 Activate", is_activated),
    ]
    sw = (RP_W - 32 - 24) // 3
    for i, (s_lbl, done) in enumerate(steps):
        sx0 = cx0 + 16 + i * (sw + 12)
        sx1 = sx0 + sw
        sy0, sy1 = cy0 + 188, cy0 + 220
        bg = EMERALD_TINT if done else CARD_BG_INNER
        bd = EMERALD if done else CARD_BORDER
        fg = EMERALD_BRIGHT if done else TEXT_MUTED
        prefix = "✓ " if done else "• "
        d.rounded_rectangle((sx0, sy0, sx1, sy1), radius=8, fill=rgba(bg, 240), outline=rgba(bd, 200), width=1)
        draw_centered_text(d, (sx0 + sx1) / 2.0, (sy0 + sy1) / 2.0, prefix + s_lbl, load_ui_font("mono", "semibold", 10), fg)
        if i < 2:
            draw_centered_text(d, sx1 + 6, (sy0 + sy1) / 2.0, "›", f_cap, TEXT_MUTED)

    # --- 2. Final Glowing Emerald Confirmation Badge (y = 362..426)
    if is_activated:
        badge_t = ease_out_back((local_f - 27) / 6.0)
        b_alpha = int(255 * clamp((local_f - 27) / 4.0))
        y_off = int(round((1.0 - min(1.0, badge_t)) * 10))
        ay0, ay1 = 362 + y_off, 424 + y_off

        # Outer emerald glow
        d.rounded_rectangle((RP_X0 - 2, ay0 - 2, RP_X1 + 2, ay1 + 2), radius=15, outline=rgba(EMERALD, int(b_alpha * 0.40)), width=3)
        d.rounded_rectangle(
            (RP_X0, ay0, RP_X1, ay1),
            radius=13,
            fill=rgba((10, 41, 28), b_alpha),
            outline=rgba(EMERALD, b_alpha),
            width=2,
        )

        # Glowing check circle
        ccx, ccy = RP_X0 + 28, (ay0 + ay1) // 2
        d.ellipse((ccx - 13, ccy - 13, ccx + 13, ccy + 13), fill=rgba(EMERALD, b_alpha))
        d.line([(ccx - 5, ccy), (ccx - 1, ccy + 4), (ccx + 6, ccy - 5)], fill=rgba((5, 22, 14), b_alpha), width=2)

        d.text(
            (RP_X0 + 50, ay0 + 13),
            "0x03 Validated · 0x04 Activated on Watch!",
            font=load_ui_font("sans", "bold", 13),
            fill=rgba((236, 253, 245), b_alpha),
        )
        d.text(
            (RP_X0 + 50, ay0 + 35),
            "watchd resumed · Single-bank flash protected",
            font=load_ui_font("mono", "medium", 10),
            fill=rgba(EMERALD_BRIGHT, int(b_alpha * 0.92)),
        )
    else:
        # Subtle standby safety note before activation completes
        d.rounded_rectangle(
            (RP_X0, 364, RP_X1, 422),
            radius=13,
            fill=rgba((12, 18, 27), 220),
            outline=rgba(CARD_BORDER_SUBTLE, 200),
            width=1,
        )
        d.text(
            (RP_X0 + 16, 376),
            "ANTI-BRICK GUARD ACTIVE",
            font=f_cap,
            fill=CYAN,
        )
        d.text(
            (RP_X0 + 16, 396),
            "0x04 Activate blocked until 0x03 returns 10 03 01",
            font=load_ui_font("mono", "regular", 10),
            fill=TEXT_SECONDARY,
        )

    return layer


# ---------------------------------------------------------------------------
# Watch Screen Choreography (Real Presets + Crossfade/Slide Transitions)
# ---------------------------------------------------------------------------


def compose_watch_screen(
    deck: CompiledWatchfaceDeck,
    frame_idx: int,
) -> tuple[Image.Image, str, float, float]:
    """Return ``(screen_rgb_210x248, caption_name, emerald_glow_mix, dfu_pulse)``."""
    sec_offset = int((frame_idx * FRAME_DURATION_MS) / 1000.0)

    # Preset timeline across 144 frames (all 5 real compiled presets + seamless loop to arch_digital)
    # Transitions: (start_frame, end_frame, from_slug, to_slug, mode)
    transitions = [
        (14, 19, "arch_digital", "stacked_giant", "slide"),
        (30, 35, "stacked_giant", "manjaro_tty", "slide"),
        (46, 51, "manjaro_tty", "ultra_minimal", "fade"),
        (68, 73, "ultra_minimal", "photo_hud", "fade"),
        (121, 127, "photo_hud", "arch_digital", "flash"),
    ]

    active_slug = "arch_digital"
    screen: Image.Image | None = None

    for t0, t1, slug_a, slug_b, mode in transitions:
        if t0 <= frame_idx < t1:
            t = ease_in_out_cubic((frame_idx - t0) / float(t1 - t0))
            im_a = deck.render_screen(slug_a, sec_offset)
            im_b = deck.render_screen(slug_b, sec_offset)
            if mode == "slide":
                dx = int(round(t * SCREEN_W))
                comp = Image.new("RGB", (SCREEN_W, SCREEN_H), (0, 0, 0))
                comp.paste(im_a, (-dx, 0))
                comp.paste(im_b, (SCREEN_W - dx, 0))
                # Soft blend during slide for extra silkiness
                screen = Image.blend(comp, Image.blend(im_a, im_b, t), 0.25)
            elif mode == "flash":
                blended = Image.blend(im_a, im_b, t)
                # Subtle cyan/emerald activation pulse peaking in the middle
                pulse = math.sin(t * math.pi)
                glow = Image.new("RGB", (SCREEN_W, SCREEN_H), (22, 110, 105))
                screen = Image.blend(blended, glow, pulse * 0.35)
            else:
                screen = Image.blend(im_a, im_b, t)
            active_slug = slug_b if t >= 0.5 else slug_a
            break

    if screen is None:
        if frame_idx < 14:
            active_slug = "arch_digital"
        elif frame_idx < 30:
            active_slug = "stacked_giant"
        elif frame_idx < 46:
            active_slug = "manjaro_tty"
        elif frame_idx < 68:
            active_slug = "ultra_minimal"
        elif frame_idx < 121:
            active_slug = "photo_hud"
        else:
            active_slug = "arch_digital"
        screen = deck.render_screen(active_slug, sec_offset)

    # Ambient emerald glow mix (for Manjaro TTY and DFU activation!)
    emerald_mix = 0.0
    if 30 <= frame_idx < 51:
        if frame_idx < 35:
            emerald_mix = (frame_idx - 30) / 5.0
        elif frame_idx >= 46:
            emerald_mix = 1.0 - (frame_idx - 46) / 5.0
        else:
            emerald_mix = 1.0
    elif frame_idx >= 122:
        if frame_idx < 128:
            emerald_mix = (frame_idx - 122) / 6.0
        elif frame_idx >= 138:
            emerald_mix = 1.0 - (frame_idx - 138) / 6.0
        else:
            emerald_mix = 1.0

    # Bezel DFU ring pulse during transfer & activation (Scene 3)
    dfu_pulse = 0.0
    if 102 <= frame_idx <= 137:
        if frame_idx < 124:
            dfu_pulse = 0.25 + 0.25 * math.sin((frame_idx - 102) * 0.45)
        elif frame_idx < 131:
            dfu_pulse = 0.90
        else:
            dfu_pulse = 0.90 * (1.0 - (frame_idx - 131) / 6.0)

    caption = f"{BUILTIN_PRESETS[active_slug]['name']} · 0x2799"
    return screen, caption, clamp(emerald_mix), clamp(dfu_pulse)


# ---------------------------------------------------------------------------
# Full Frame Compositor & GIF Quantizer
# ---------------------------------------------------------------------------


def alpha_scale(img: Image.Image, opacity: float) -> Image.Image:
    if opacity >= 0.999:
        return img
    out = img.copy()
    a = out.split()[3].point(lambda v: int(v * opacity))
    out.putalpha(a)
    return out


def render_all_frames(deck: CompiledWatchfaceDeck) -> list[Image.Image]:
    bg_cyan = build_background(CYAN)
    bg_emerald = build_background(EMERALD)
    bezel_under, screen_mask, glass_sheen, dfu_ring = build_watch_bezel_assets()
    header_layer = build_header_layer()

    arch_kb = deck.size_kb["arch_digital"]
    arch_bufs = deck.buffer_counts["arch_digital"]
    f_caption = load_ui_font("mono", "medium", 10)

    frames: list[Image.Image] = []

    for f in range(N_FRAMES):
        screen_rgb, watch_caption, emerald_mix, dfu_pulse = compose_watch_screen(deck, f)

        # 1. Background (smooth cyan <-> emerald ambient radial glow)
        if emerald_mix <= 0.005:
            canvas = bg_cyan.copy().convert("RGBA")
        elif emerald_mix >= 0.995:
            canvas = bg_emerald.copy().convert("RGBA")
        else:
            canvas = Image.blend(bg_cyan, bg_emerald, emerald_mix).convert("RGBA")

        # 2. Smartwatch metallic bezel + real compiled watchface screen + glass sheen
        canvas.alpha_composite(bezel_under)
        if dfu_pulse > 0.01:
            canvas.alpha_composite(alpha_scale(dfu_ring, dfu_pulse))

        screen_rgba = screen_rgb.convert("RGBA")
        screen_rgba.putalpha(screen_mask)
        canvas.alpha_composite(screen_rgba, (SCREEN_X0, SCREEN_Y0))
        canvas.alpha_composite(glass_sheen, (SCREEN_X0, SCREEN_Y0))

        # Subtle dynamic watchface caption below bezel
        cd = ImageDraw.Draw(canvas)
        draw_centered_text(cd, WATCH_CX, 418, watch_caption, f_caption, TEXT_SECONDARY)

        # 3. Persistent top header bar + 3-act scene indicator tabs
        canvas.alpha_composite(header_layer)
        scene_idx = f // SCENE_FRAMES
        local_f = f % SCENE_FRAMES
        draw_scene_tabs(cd, scene_idx, (local_f + 1) / float(SCENE_FRAMES))

        # 4. Right panel animated stage with smooth cross-fade + subtle vertical slide
        # Seamless loop: Scene 3 fades out on last 4 frames, Scene 1 fades in on first 4 frames
        fade_frames = 4
        if local_f < fade_frames:
            opacity = ease_out_cubic((local_f + 1) / float(fade_frames))
            y_slide = int(round((1.0 - opacity) * 8))
        elif local_f >= SCENE_FRAMES - fade_frames:
            opacity = ease_out_cubic((SCENE_FRAMES - local_f) / float(fade_frames + 1))
            y_slide = -int(round((1.0 - opacity) * 6))
        else:
            opacity = 1.0
            y_slide = 0

        if scene_idx == 0:
            stage = render_scene_1(local_f)
        elif scene_idx == 1:
            stage = render_scene_2(local_f, arch_kb)
        else:
            stage = render_scene_3(local_f, arch_bufs)

        if opacity < 0.999:
            stage = alpha_scale(stage, opacity)
        canvas.alpha_composite(stage, (0, y_slide))

        frames.append(canvas.convert("RGB"))

    return frames


def quantize_with_global_palette(frames: list[Image.Image]) -> list[Image.Image]:
    """Build a crisp shared 256-color palette across all scenes and quantize
    with zero temporal dither flicker so dark UI surfaces stay razor-sharp and
    GIF delta compression stays compact (< 2.5 MB).

    Appends a dedicated accent swatch strip to the quantization montage so
    small high-chroma UI accents (amber JSON numbers, red status dots,
    sky-blue keys, and the cyan-to-emerald gradient bar) are never starved by
    the large dark obsidian canvas.
    """
    sample_indices = [4, 18, 36, 56, 76, 86, 108, 120, 128]
    sample_indices = [i for i in sample_indices if i < len(frames)]

    # Accent swatch strip guarantees palette coverage for small vivid elements
    swatch_h = 120
    swatches: list[tuple[int, int, int]] = [
        CYAN_BRIGHT,
        CYAN,
        (56, 189, 248),
        (96, 165, 250),
        (125, 211, 252),
        EMERALD,
        EMERALD_BRIGHT,
        (34, 197, 94),
        AMBER,
        (245, 158, 11),
        (239, 68, 68),
        (229, 72, 77),
        TEXT_PRIMARY,
        TEXT_SECONDARY,
        TEXT_MUTED,
        BG_OBSIDIAN,
        CARD_BG,
        CARD_BORDER,
        CYAN_TINT,
        EMERALD_TINT,
    ]
    # Include a smooth 16-step cyan -> emerald ramp for progress bar & battery ring
    for i in range(16):
        swatches.append(lerp_color(CYAN_BRIGHT, EMERALD, i / 15.0))

    montage = Image.new("RGB", (WIDTH, HEIGHT * len(sample_indices) + swatch_h))
    for idx, fi in enumerate(sample_indices):
        montage.paste(frames[fi], (0, idx * HEIGHT))

    md = ImageDraw.Draw(montage)
    y_sw = HEIGHT * len(sample_indices)
    sw_w = max(1, WIDTH // len(swatches))
    for i, col in enumerate(swatches):
        x0 = i * sw_w
        x1 = WIDTH if i == len(swatches) - 1 else (i + 1) * sw_w
        md.rectangle((x0, y_sw, x1, y_sw + swatch_h), fill=col)

    master_palette = montage.quantize(
        colors=256,
        method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.NONE,
    )
    return [
        frame.quantize(palette=master_palette, dither=Image.Dither.NONE)
        for frame in frames
    ]


def save_demo_gif(frames: list[Image.Image], out_path: Path) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    palettized = quantize_with_global_palette(frames)
    palettized[0].save(
        out_path,
        save_all=True,
        append_images=palettized[1:],
        duration=FRAME_DURATION_MS,
        loop=0,
        optimize=True,
        disposal=1,
    )
    return out_path.stat().st_size


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render the Pulso product-launch animated demo GIF (docs/media/pulso-demo.gif)."
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "docs" / "media" / "pulso-demo.gif",
        help="Destination GIF path (default: docs/media/pulso-demo.gif)",
    )
    parser.add_argument(
        "--keyframes-dir",
        type=Path,
        default=None,
        help="Optional directory to write 3 inspection PNG keyframes (demo_kf_{1,2,3}.png)",
    )
    args = parser.parse_args(argv)

    t0 = time.monotonic()
    deck = CompiledWatchfaceDeck()
    frames = render_all_frames(deck)
    size_bytes = save_demo_gif(frames, args.out)

    if args.keyframes_dir is not None:
        args.keyframes_dir.mkdir(parents=True, exist_ok=True)
        # Representative settled keyframes from Scene 1, Scene 2, and Scene 3
        # (Scene 2 & 3 chosen on even seconds so the blinking cyan ':' is lit)
        keyframe_indices = (24, 86, 128)
        for num, fi in enumerate(keyframe_indices, start=1):
            frames[fi].save(args.keyframes_dir / f"demo_kf_{num}.png")

    elapsed = time.monotonic() - t0
    print(
        f"Wrote {args.out} ({WIDTH}x{HEIGHT}, {len(frames)} frames, "
        f"{size_bytes / 1024.0:.1f} KB / {size_bytes / (1024.0 * 1024.0):.2f} MB) in {elapsed:.2f}s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Build a safe 0x2799 visual widget-ID probe watchface for WearPro c63C2.

Places a 2-column labeled grid of candidate ``element_type`` IDs on a pure
``#000000`` ``240x284`` canvas, all sharing a single 12-frame (``0..9``,
``-``, ``:``) RLE digit sprite sheet via ``shared_blob_index``.

Every generated package strictly obeys the anti-brick ``ic_type=0x09`` /
``image_id=0x2799`` allowlist and embeds a verified RTL8762D ``auth.image_hash``.

Usage::

    python3 -m tools.probe_widgets --out preview_out/widget_probe_240x284.bin
    python3 -m tools.probe_widgets --set 2 --out preview_out/widget_probe2_240x284.bin
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Sequence

from PIL import Image, ImageDraw

from watchface.design import load_font
from watchface.packer import (
    ELEM_PREVIEW,
    ELEM_STATIC,
    PREVIEW_HEIGHT,
    PREVIEW_WIDTH,
    WATCH_HEIGHT,
    WATCH_WIDTH,
    WatchfaceElement,
    image_to_rgb565_be,
    pack_watchface_image,
    validate_package,
)

# Set 1: all 14 unmapped gaps between 0x02 and 0x13 (total 16 elements w/ bg+preview)
PROBE_SET_1: tuple[int, ...] = (
    0x02,
    0x03,
    0x04,
    0x06,
    0x07,
    0x09,
    0x0A,
    0x0B,
    0x0C,
    0x0D,
    0x0E,
    0x0F,
    0x11,
    0x13,
)

# Set 2: higher unmapped gaps 0x17..0x26 (excluding 0x1B preview)
PROBE_SET_2: tuple[int, ...] = (
    0x17,
    0x18,
    0x19,
    0x1A,
    0x1C,
    0x1D,
    0x1E,
    0x1F,
    0x20,
    0x21,
    0x22,
    0x23,
    0x24,
    0x25,
)

DIGIT_W = 10
DIGIT_H = 16
GLYPHS = "0123456789-:"


def _render_probe_digit_sheet() -> bytes:
    """Render a 12-frame (0..9, '-', ':') 10x16 crisp white sprite sheet."""
    sheet = Image.new("RGB", (DIGIT_W, DIGIT_H * len(GLYPHS)), (0, 0, 0))
    draw = ImageDraw.Draw(sheet)
    font = load_font("bold", 14)
    for idx, ch in enumerate(GLYPHS):
        y0 = idx * DIGIT_H
        bbox = draw.textbbox((0, 0), ch, font=font)
        gw = bbox[2] - bbox[0]
        gh = bbox[3] - bbox[1]
        tx = (DIGIT_W - gw) // 2 - bbox[0]
        ty = y0 + (DIGIT_H - gh) // 2 - bbox[1]
        draw.text((tx, ty), ch, font=font, fill=(244, 248, 255))
    _, _, rgb565 = image_to_rgb565_be(sheet)
    return rgb565


def build_widget_probe_package(
    candidate_ids: Sequence[int] = PROBE_SET_1,
    *,
    title: str | None = None,
) -> tuple[bytes, Image.Image]:
    """Build a safe ``0x2799`` widget-probe binary and its reference background PNG."""
    ids = tuple(candidate_ids)
    if not (1 <= len(ids) <= 14):
        raise ValueError(f"candidate_ids must have 1..14 items, got {len(ids)}")

    bg = Image.new("RGB", (WATCH_WIDTH, WATCH_HEIGHT), (0, 0, 0))
    draw = ImageDraw.Draw(bg)
    hdr_font = load_font("bold", 12)
    lbl_font = load_font("bold", 13)

    label_title = title or f"PROBE {ids[0]:02X}..{ids[-1]:02X}"
    draw.text((12, 4), label_title, font=hdr_font, fill=(0, 229, 255))
    draw.line([(8, 20), (WATCH_WIDTH - 8, 20)], fill=(0, 122, 140), width=1)
    draw.line([(120, 22), (120, WATCH_HEIGHT - 8)], fill=(30, 34, 42), width=1)

    _, _, bg_px = image_to_rgb565_be(bg)
    digit_px = _render_probe_digit_sheet()

    elements: list[WatchfaceElement] = [
        WatchfaceElement(
            element_type=ELEM_STATIC,
            x=0,
            y=0,
            width=WATCH_WIDTH,
            height=WATCH_HEIGHT,
            rgb565_be=bg_px,
            frame_count=1,
            compress=True,
        )
    ]

    first_widget_idx = 1
    for i, elem_id in enumerate(ids):
        row = i // 2
        col = i % 2
        cell_x = 8 if col == 0 else 126
        cell_y = 28 + row * 35
        draw.text((cell_x, cell_y + 2), f"{elem_id:02X}", font=lbl_font, fill=(0, 229, 255))
        draw.rectangle(
            [cell_x + 22, cell_y, cell_x + 108, cell_y + DIGIT_H + 4],
            outline=(30, 34, 42),
            width=1,
        )

        widget_x = cell_x + 25
        widget_y = cell_y + 2
        if i == 0:
            elements.append(
                WatchfaceElement(
                    element_type=elem_id,
                    x=widget_x,
                    y=widget_y,
                    width=DIGIT_W,
                    height=DIGIT_H,
                    rgb565_be=digit_px,
                    frame_count=len(GLYPHS),
                    compress=True,
                )
            )
        else:
            elements.append(
                WatchfaceElement(
                    element_type=elem_id,
                    x=widget_x,
                    y=widget_y,
                    width=DIGIT_W,
                    height=DIGIT_H,
                    rgb565_be=b"",
                    frame_count=len(GLYPHS),
                    compress=True,
                    shared_blob_index=first_widget_idx,
                )
            )

    # Re-encode background after drawing all cell labels & borders
    _, _, bg_px = image_to_rgb565_be(bg)
    elements[0] = WatchfaceElement(
        element_type=ELEM_STATIC,
        x=0,
        y=0,
        width=WATCH_WIDTH,
        height=WATCH_HEIGHT,
        rgb565_be=bg_px,
        frame_count=1,
        compress=True,
    )

    preview = bg.resize((PREVIEW_WIDTH, PREVIEW_HEIGHT), Image.Resampling.LANCZOS)
    _, _, prev_px = image_to_rgb565_be(preview)
    elements.append(
        WatchfaceElement(
            element_type=ELEM_PREVIEW,
            x=0,
            y=0,
            width=PREVIEW_WIDTH,
            height=PREVIEW_HEIGHT,
            rgb565_be=prev_px,
            frame_count=1,
            compress=True,
        )
    )

    pkg = pack_watchface_image(elements)
    audit = validate_package(pkg, raise_on_unsafe=True)
    if not audit.valid or audit.warnings:
        raise RuntimeError(
            f"probe package failed audit: errors={audit.errors} warnings={audit.warnings}"
        )
    return pkg, bg


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build 0x2799 widget-ID probe watchface")
    parser.add_argument("--set", type=int, choices=(1, 2), default=1, help="Probe ID set (1 or 2)")
    parser.add_argument("--out", type=Path, required=True, help="Output .bin path")
    parser.add_argument("--png", type=Path, default=None, help="Optional reference .png path")
    args = parser.parse_args(argv)

    ids = PROBE_SET_1 if args.set == 1 else PROBE_SET_2
    pkg, bg = build_widget_probe_package(ids)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(pkg)
    if args.png is not None:
        args.png.parent.mkdir(parents=True, exist_ok=True)
        bg.save(args.png)

    audit = validate_package(pkg)
    print(
        f"Built probe set {args.set} ({', '.join(f'0x{x:02x}' for x in ids)}): "
        f"{args.out} ({len(pkg)} B, {audit.buffer_count} buffers, hash={audit.auth_hash_hex[:16]}...)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

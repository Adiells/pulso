"""Offline unit tests for ``watchface.dynamic`` (Arch-Manjaro Cyan Tech Dashboard).

100% offline and deterministic: no Bluetooth adapter, D-Bus, or watch hardware
is ever touched.

Run with::

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import struct
import unittest
from datetime import datetime
from pathlib import Path

from PIL import Image

from watchface.dynamic import (
    DATE_DIGIT_SIZE,
    DATE_POS,
    DEFAULT_SAMPLE_DT,
    DIAL_CENTER,
    HR_POS,
    HUB_SIZE,
    LARGE_DIGIT_POS,
    LARGE_DIGIT_SIZE,
    METRIC_DIGIT_SIZE,
    OPAQUE_NEAR_BLACK,
    STEPS_POS,
    WEEKDAY_LABELS_EN,
    WEEKDAY_POS,
    WEEKDAY_SIZE,
    DynamicDashboardConfig,
    build_dynamic_tech_dashboard,
    describe_package_elements,
    render_center_hub_sprite,
    render_dashboard_background,
    render_dynamic_composite,
)
from watchface.packer import (
    ALLOWED_IC_TYPE,
    ALLOWED_IMAGE_ID,
    CTRL_HEADER_SIZE,
    ELEM_DATE_SMALL,
    ELEM_DIGITS_LARGE,
    ELEM_HEART_RATE,
    ELEM_HOUR_HAND,
    ELEM_MINUTE_HAND,
    ELEM_PREVIEW,
    ELEM_STATIC,
    ELEM_STEPS,
    ELEM_WEEKDAY,
    PREVIEW_HEIGHT,
    PREVIEW_WIDTH,
    REALTEK_HEADER_SIZE,
    REALTEK_SDK_DEFAULT_OTA_KEY,
    WATCH_HEIGHT,
    WATCH_WIDTH,
    WATCHFACE_DESC_SIZE,
    WATCHFACE_HEADER_SIZE,
    InvalidPackageError,
    chunk_for_dfu,
    rgb565_be_to_image,
    rgb888_to_rgb565,
    unpack_watchface_payload,
    validate_package,
)
from watchface.uploader import RealtekDFUUploader

CAPTURED_DECRYPTED_PATH = Path("/tmp/wearpro_btsnoop/captured_watchface_decrypted.bin")


def _non_black_pixel_count(img: Image.Image) -> int:
    raw = img.convert("RGB").tobytes()
    return sum(1 for i in range(0, len(raw), 3) if raw[i] or raw[i + 1] or raw[i + 2])


class TestDynamicTechDashboardBuilder(unittest.TestCase):
    """Verify binary structure, descriptor metadata, and round-trip integrity."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.pkg = build_dynamic_tech_dashboard()
        cls.payload = cls.pkg[REALTEK_HEADER_SIZE:]
        cls.parsed = unpack_watchface_payload(cls.payload)
        cls.summary = describe_package_elements(cls.pkg)

    def test_valid_0x2799_package_alignment_and_flash_budget(self) -> None:
        audit = validate_package(self.pkg, raise_on_unsafe=True)
        self.assertTrue(audit.valid, f"unexpected audit errors: {audit.errors}")
        self.assertEqual(audit.ic_type, ALLOWED_IC_TYPE)
        self.assertEqual(audit.image_id, ALLOWED_IMAGE_ID)
        self.assertTrue(audit.has_watchface_magic)
        self.assertEqual(audit.total_size, len(self.pkg))
        self.assertEqual(len(self.pkg) % 4, 0, "package must be 4-byte aligned")
        self.assertLess(
            len(self.pkg),
            120 * 1024,
            f"package size {len(self.pkg)} exceeds 120 KB budget",
        )
        self.assertEqual(audit.element_count, 10)

    def test_round_trip_recovers_all_expected_elements_and_dimensions(self) -> None:
        elems = self.parsed.elements
        self.assertEqual(len(elems), 10)

        by_type: dict[int, list] = {}
        for el in elems:
            by_type.setdefault(el.element_type, []).append(el)

        # Background (240x284 RLE) + center hub (14x14 RLE)
        self.assertEqual(len(by_type[ELEM_STATIC]), 2)
        bg_el, hub_el = by_type[ELEM_STATIC]
        self.assertEqual((bg_el.x, bg_el.y, bg_el.width, bg_el.height), (0, 0, WATCH_WIDTH, WATCH_HEIGHT))
        self.assertTrue(bg_el.compress)
        self.assertEqual((hub_el.width, hub_el.height, hub_el.frame_count), (HUB_SIZE, HUB_SIZE, 1))
        self.assertTrue(hub_el.compress)

        # Small date digits (0x12): 10 frames 0..9
        date_el = by_type[ELEM_DATE_SMALL][0]
        self.assertEqual((date_el.x, date_el.y), DATE_POS)
        self.assertEqual((date_el.width, date_el.height), DATE_DIGIT_SIZE)
        self.assertEqual(date_el.frame_count, 10)
        self.assertEqual(date_el.sprite_height, DATE_DIGIT_SIZE[1] * 10)
        self.assertTrue(date_el.compress)

        # Weekday (0x10): 7 frames
        wd_el = by_type[ELEM_WEEKDAY][0]
        self.assertEqual((wd_el.x, wd_el.y), WEEKDAY_POS)
        self.assertEqual((wd_el.width, wd_el.height), WEEKDAY_SIZE)
        self.assertEqual(wd_el.frame_count, 7)
        self.assertEqual(wd_el.sprite_height, WEEKDAY_SIZE[1] * 7)
        self.assertTrue(wd_el.compress)

        # Giant digits (0x14): 10 frames 0..9
        large_el = by_type[ELEM_DIGITS_LARGE][0]
        self.assertEqual((large_el.x, large_el.y), LARGE_DIGIT_POS)
        self.assertEqual((large_el.width, large_el.height), LARGE_DIGIT_SIZE)
        self.assertEqual(large_el.frame_count, 10)
        self.assertEqual(large_el.sprite_height, LARGE_DIGIT_SIZE[1] * 10)
        self.assertTrue(large_el.compress)

        # Heart rate (0x15) & Steps (0x16): 11 frames (0..9, '-')
        hr_el = by_type[ELEM_HEART_RATE][0]
        steps_el = by_type[ELEM_STEPS][0]
        self.assertEqual((hr_el.x, hr_el.y), HR_POS)
        self.assertEqual((steps_el.x, steps_el.y), STEPS_POS)
        for m_el in (hr_el, steps_el):
            self.assertEqual((m_el.width, m_el.height), METRIC_DIGIT_SIZE)
            self.assertEqual(m_el.frame_count, 11)
            self.assertEqual(m_el.sprite_height, METRIC_DIGIT_SIZE[1] * 11)
            self.assertTrue(m_el.compress)

        # Analog hands (0x05, 0x08): RAW RGB565 with exact pivot
        hour_el = by_type[ELEM_HOUR_HAND][0]
        min_el = by_type[ELEM_MINUTE_HAND][0]
        self.assertFalse(hour_el.compress)
        self.assertFalse(min_el.compress)
        self.assertEqual(hour_el.pivot, DIAL_CENTER)
        self.assertEqual(min_el.pivot, DIAL_CENTER)

        # Preview thumbnail (0x1B): 168x200 RLE
        pv_el = by_type[ELEM_PREVIEW][0]
        self.assertEqual((pv_el.x, pv_el.y, pv_el.width, pv_el.height), (0, 0, PREVIEW_WIDTH, PREVIEW_HEIGHT))
        self.assertEqual(pv_el.frame_count, 1)
        self.assertTrue(pv_el.compress)
        pv_img = rgb565_be_to_image(pv_el.width, pv_el.height, pv_el.rgb565_be)
        self.assertGreater(_non_black_pixel_count(pv_img), 1500)

    def test_weekday_descriptor_extra1_and_extra2_match_wearpro_spec(self) -> None:
        wd_row = next(r for r in self.summary if r["type"] == ELEM_WEEKDAY)
        desc_off = WATCHFACE_HEADER_SIZE + wd_row["index"] * WATCHFACE_DESC_SIZE
        off1, off2, extra1, extra2 = struct.unpack_from(">4I", self.payload, desc_off + 12)

        self.assertEqual(off1, off2)
        self.assertEqual(extra1, off1, "0x10 extra1 must duplicate data_offset")
        expected_extra2 = (WEEKDAY_SIZE[1] * 7) << 16
        self.assertEqual(extra2, expected_extra2, "0x10 extra2 must be (total_sprite_height << 16)")
        self.assertEqual(wd_row["extra1"], off1)
        self.assertEqual(wd_row["extra2"], expected_extra2)

    def test_heart_rate_and_steps_share_deduplicated_font_blob(self) -> None:
        hr_row = next(r for r in self.summary if r["type"] == ELEM_HEART_RATE)
        steps_row = next(r for r in self.summary if r["type"] == ELEM_STEPS)

        self.assertIsNone(hr_row["shared_blob_index"])
        self.assertEqual(steps_row["shared_blob_index"], hr_row["index"])
        self.assertEqual(steps_row["data_offset"], hr_row["data_offset"])

        hr_el = self.parsed.elements[hr_row["index"]]
        steps_el = self.parsed.elements[steps_row["index"]]
        self.assertEqual(steps_el.shared_blob_index, hr_row["index"])
        self.assertEqual(hr_el.rgb565_be, steps_el.rgb565_be)

    def test_background_leaves_clean_black_boxes_for_dynamic_widgets(self) -> None:
        bg = render_dashboard_background()
        self.assertEqual(bg.size, (WATCH_WIDTH, WATCH_HEIGHT))
        # Outer bezel corners remain pure #000000 AMOLED black
        for corner in ((0, 0), (WATCH_WIDTH - 1, 0), (0, WATCH_HEIGHT - 1), (WATCH_WIDTH - 1, WATCH_HEIGHT - 1)):
            self.assertEqual(bg.getpixel(corner), (0, 0, 0))

        # Every dynamic widget box must sit on pure #000000 pixels
        dynamic_boxes = [
            ("weekday", WEEKDAY_POS[0], WEEKDAY_POS[1], WEEKDAY_SIZE[0], WEEKDAY_SIZE[1]),
            ("date", DATE_POS[0], DATE_POS[1], DATE_DIGIT_SIZE[0] * 2, DATE_DIGIT_SIZE[1]),
            ("large_digits", LARGE_DIGIT_POS[0], LARGE_DIGIT_POS[1], LARGE_DIGIT_SIZE[0] * 2, LARGE_DIGIT_SIZE[1]),
            ("hr", HR_POS[0], HR_POS[1], METRIC_DIGIT_SIZE[0] * 3, METRIC_DIGIT_SIZE[1]),
            ("steps", STEPS_POS[0], STEPS_POS[1], METRIC_DIGIT_SIZE[0] * 5, METRIC_DIGIT_SIZE[1]),
        ]
        for name, x0, y0, w, h in dynamic_boxes:
            crop = bg.crop((x0, y0, x0 + w, y0 + h))
            self.assertEqual(
                _non_black_pixel_count(crop),
                0,
                f"background has non-black pixels inside dynamic {name} box ({x0},{y0},{w}x{h})",
            )

    def test_center_hub_uses_colorkey_corners_and_opaque_near_black_pin(self) -> None:
        hub = render_center_hub_sprite()
        self.assertEqual(hub.size, (HUB_SIZE, HUB_SIZE))
        # Corners stay #000000 (0x0000 transparent color-key)
        self.assertEqual(rgb888_to_rgb565(*hub.getpixel((0, 0))), 0x0000)
        # Center pin is opaque near-black (#080808 -> 0x0841 != 0x0000)
        center_rgb = hub.getpixel((HUB_SIZE // 2, HUB_SIZE // 2))
        self.assertEqual(center_rgb, OPAQUE_NEAR_BLACK)
        self.assertNotEqual(rgb888_to_rgb565(*center_rgb), 0x0000)

    def test_config_variants_en_locale_and_no_hands(self) -> None:
        en_pkg = build_dynamic_tech_dashboard(
            DynamicDashboardConfig(weekday_locale="en", include_analog_hands=False)
        )
        audit = validate_package(en_pkg, raise_on_unsafe=True)
        self.assertTrue(audit.valid)
        self.assertEqual(len(en_pkg) % 4, 0)
        self.assertLess(len(en_pkg), 120 * 1024)

        parsed_en = unpack_watchface_payload(en_pkg[REALTEK_HEADER_SIZE:])
        types = [e.element_type for e in parsed_en.elements]
        self.assertEqual(len(types), 7)
        self.assertNotIn(ELEM_HOUR_HAND, types)
        self.assertNotIn(ELEM_MINUTE_HAND, types)
        self.assertIn(ELEM_WEEKDAY, types)
        self.assertIn(ELEM_PREVIEW, types)

        # Direct keyword override + validation error paths
        custom_pkg = build_dynamic_tech_dashboard(weekday_labels=WEEKDAY_LABELS_EN)
        self.assertTrue(validate_package(custom_pkg).valid)

        with self.assertRaises(ValueError):
            DynamicDashboardConfig(weekday_locale="fr").resolved_weekday_labels()
        with self.assertRaises(ValueError):
            DynamicDashboardConfig(weekday_labels=("A", "B")).resolved_weekday_labels()


class TestDynamicCompositeAndDryRunDFU(unittest.TestCase):
    """Verify composite verification renderer and anti-brick dry-run DFU."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.pkg = build_dynamic_tech_dashboard()

    def test_render_dynamic_composite_produces_valid_240x284_rgb_image(self) -> None:
        img = render_dynamic_composite(
            self.pkg,
            dt=DEFAULT_SAMPLE_DT,
            hr=72,
            steps=6420,
            battery_percent=85,
        )
        self.assertEqual(img.mode, "RGB")
        self.assertEqual(img.size, (WATCH_WIDTH, WATCH_HEIGHT))
        self.assertGreater(_non_black_pixel_count(img), 3000)
        # Outer corner bezel stays pure #000000
        self.assertEqual(img.getpixel((0, 0)), (0, 0, 0))

        # Raw AA BB CC DD payload input also works identically
        raw_comp = render_dynamic_composite(
            self.pkg[REALTEK_HEADER_SIZE:],
            dt=DEFAULT_SAMPLE_DT,
            hr=72,
            steps=6420,
        )
        self.assertEqual(raw_comp.tobytes(), img.tobytes())

    def test_render_dynamic_composite_changes_with_time_hr_and_steps(self) -> None:
        img_a = render_dynamic_composite(
            self.pkg, dt=datetime(2026, 11, 29, 18, 42), hr=72, steps=6420
        )
        img_b = render_dynamic_composite(
            self.pkg, dt=datetime(2026, 12, 8, 10, 10), hr=185, steps=99999
        )
        img_dash = render_dynamic_composite(
            self.pkg, dt=datetime(2026, 1, 1, 0, 0), hr=None, steps=None
        )
        self.assertNotEqual(img_a.tobytes(), img_b.tobytes())
        self.assertNotEqual(img_a.tobytes(), img_dash.tobytes())
        self.assertGreater(_non_black_pixel_count(img_dash), 2000)

        # Reject invalid payload bytes
        with self.assertRaises(InvalidPackageError):
            render_dynamic_composite(b"NOT_A_WATCHFACE")

    def test_anti_brick_dfu_dry_run_and_chunking_pass(self) -> None:
        uploader = RealtekDFUUploader()
        result = uploader.upload(self.pkg, dry_run=True)
        self.assertTrue(result.dry_run)
        self.assertTrue(result.preflight.passed)
        self.assertTrue(result.preflight.package_audit.valid)
        self.assertEqual(result.image_id, ALLOWED_IMAGE_ID)
        self.assertEqual(result.ic_type, ALLOWED_IC_TYPE)
        self.assertEqual(result.ble_writes_performed, 0)
        self.assertFalse(result.activated)
        self.assertGreater(len(result.steps), 0)
        self.assertEqual(result.total_size, len(self.pkg))

        # Encrypted DFU chunking round-trips length cleanly
        start_blk, chunks = chunk_for_dfu(
            self.pkg, aes_key=REALTEK_SDK_DEFAULT_OTA_KEY, encrypt=True
        )
        self.assertEqual(len(start_blk), 16)
        self.assertEqual(sum(c.length for c in chunks), len(self.pkg) - CTRL_HEADER_SIZE)
        self.assertEqual(result.buffer_count, len(chunks))

    @unittest.skipUnless(
        CAPTURED_DECRYPTED_PATH.is_file(),
        "captured_watchface_decrypted.bin not present on host",
    )
    def test_render_dynamic_composite_handles_captured_wearpro_binary(self) -> None:
        captured = CAPTURED_DECRYPTED_PATH.read_bytes()
        img = render_dynamic_composite(
            captured, dt=datetime(2026, 6, 29, 10, 10), hr=92, steps=8844
        )
        self.assertEqual(img.mode, "RGB")
        self.assertEqual(img.size, (WATCH_WIDTH, WATCH_HEIGHT))
        self.assertGreater(_non_black_pixel_count(img), 4000)


if __name__ == "__main__":
    unittest.main()

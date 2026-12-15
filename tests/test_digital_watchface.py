"""Offline unit tests for Option A pure-digital Tech Dashboard and widget probe."""

from __future__ import annotations

import unittest
from datetime import datetime

from tools.probe_widgets import PROBE_SET_1, PROBE_SET_2, build_widget_probe_package
from watchface.digital import (
    ACCENT_PALETTES,
    DigitalDashboardConfig,
    build_digital_tech_dashboard,
)
from watchface.dynamic import render_dynamic_composite
from watchface.packer import (
    ALLOWED_IC_TYPE,
    ALLOWED_IMAGE_ID,
    ELEM_BATTERY,
    ELEM_COLON_BLINK,
    ELEM_DAY,
    ELEM_HEART_RATE,
    ELEM_HOUR_HAND,
    ELEM_HOUR_TENS,
    ELEM_HOUR_UNITS,
    ELEM_MINUTE_HAND,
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
    REALTEK_SDK_DEFAULT_OTA_KEY,
    WATCH_HEIGHT,
    WATCH_WIDTH,
    compute_realtek_image_hash,
    unpack_watchface_payload,
    validate_package,
)
from watchface.uploader import RealtekDFUUploader


class TestDigitalTechDashboard(unittest.TestCase):
    """Verify Option A pure-digital 240x284 watchface structure, safety, and geometry."""

    def test_default_digital_dashboard_is_valid_hash_verified_and_has_no_hands(self) -> None:
        pkg = build_digital_tech_dashboard()
        audit = validate_package(pkg, raise_on_unsafe=True)

        self.assertTrue(audit.valid, f"audit errors: {audit.errors}")
        self.assertEqual(audit.warnings, ())
        self.assertEqual(audit.ic_type, ALLOWED_IC_TYPE)
        self.assertEqual(audit.image_id, ALLOWED_IMAGE_ID)
        self.assertTrue(audit.auth_hash_present)
        self.assertEqual(audit.auth_hash_hex, compute_realtek_image_hash(pkg).hex())
        self.assertEqual(len(pkg) % 4, 0)
        self.assertLess(len(pkg), 80 * 1024)

        parsed = unpack_watchface_payload(pkg[REALTEK_HEADER_SIZE:])
        types = [e.element_type for e in parsed.elements]
        self.assertNotIn(ELEM_HOUR_HAND, types)
        self.assertNotIn(ELEM_MINUTE_HAND, types)
        for required in (
            ELEM_STATIC,
            ELEM_WEEKDAY,
            ELEM_DAY,
            ELEM_MONTH,
            ELEM_BATTERY,
            ELEM_HOUR_TENS,
            ELEM_HOUR_UNITS,
            ELEM_MINUTE_TENS,
            ELEM_MINUTE_UNITS,
            ELEM_COLON_BLINK,
            ELEM_SECOND_TENS,
            ELEM_SECOND_UNITS,
            ELEM_HEART_RATE,
            ELEM_STEPS,
            ELEM_PREVIEW,
        ):
            self.assertIn(required, types)

    def test_shared_blob_deduplication_and_non_overlapping_widgets(self) -> None:
        pkg = build_digital_tech_dashboard()
        parsed = unpack_watchface_payload(pkg[REALTEK_HEADER_SIZE:])

        by_type = {e.element_type: (idx, e) for idx, e in enumerate(parsed.elements)}

        # H2, M1, M2 share H1's hero digit blob
        h1_idx = by_type[ELEM_HOUR_TENS][0]
        self.assertEqual(by_type[ELEM_HOUR_UNITS][1].shared_blob_index, h1_idx)
        self.assertEqual(by_type[ELEM_MINUTE_TENS][1].shared_blob_index, h1_idx)
        self.assertEqual(by_type[ELEM_MINUTE_UNITS][1].shared_blob_index, h1_idx)

        # Month shares Day's small cyan digit blob; S2 shares S1; Steps shares HR
        self.assertEqual(by_type[ELEM_MONTH][1].shared_blob_index, by_type[ELEM_DAY][0])
        self.assertEqual(
            by_type[ELEM_SECOND_UNITS][1].shared_blob_index, by_type[ELEM_SECOND_TENS][0]
        )
        self.assertEqual(by_type[ELEM_STEPS][1].shared_blob_index, by_type[ELEM_HEART_RATE][0])

        # Preview is exact 168x200
        pv = by_type[ELEM_PREVIEW][1]
        self.assertEqual((pv.width, pv.height), (PREVIEW_WIDTH, PREVIEW_HEIGHT))

        # Verify zero overlap across all dynamic widget bounding boxes
        multi_digits = {
            ELEM_DAY: 2,
            ELEM_MONTH: 2,
            ELEM_BATTERY: 3,
            ELEM_HEART_RATE: 3,
            ELEM_STEPS: 5,
        }
        boxes: list[tuple[int, int, int, int, int]] = []
        for e in parsed.elements:
            if e.element_type in (ELEM_STATIC, ELEM_PREVIEW):
                continue
            w = e.width * multi_digits.get(e.element_type, 1)
            x0, y0, x1, y1 = e.x, e.y, e.x + w, e.y + e.height
            self.assertGreaterEqual(x0, 0)
            self.assertGreaterEqual(y0, 0)
            self.assertLessEqual(x1, WATCH_WIDTH)
            self.assertLessEqual(y1, WATCH_HEIGHT)
            boxes.append((e.element_type, x0, y0, x1, y1))

        for i in range(len(boxes)):
            t1, ax0, ay0, ax1, ay1 = boxes[i]
            for j in range(i + 1, len(boxes)):
                t2, bx0, by0, bx1, by1 = boxes[j]
                overlaps = ax0 < bx1 and ax1 > bx0 and ay0 < by1 and ay1 > by0
                self.assertFalse(
                    overlaps,
                    f"widgets 0x{t1:02x} {(ax0, ay0, ax1, ay1)} and 0x{t2:02x} {(bx0, by0, bx1, by1)} overlap",
                )

    def test_all_accents_locales_no_seconds_and_dry_run_uploader(self) -> None:
        uploader = RealtekDFUUploader()
        for accent in ACCENT_PALETTES:
            pkg = build_digital_tech_dashboard(
                DigitalDashboardConfig(accent=accent, weekday_locale="en", include_seconds=False)
            )
            audit = validate_package(pkg, raise_on_unsafe=True)
            self.assertTrue(audit.valid)
            self.assertEqual(audit.warnings, ())
            res = uploader.upload(pkg, aes_key=REALTEK_SDK_DEFAULT_OTA_KEY, dry_run=True)
            self.assertTrue(res.dry_run)
            self.assertEqual(res.ble_writes_performed, 0)
            self.assertEqual(res.image_id, ALLOWED_IMAGE_ID)

    def test_composite_renderer_reflects_time_and_battery_changes(self) -> None:
        pkg = build_digital_tech_dashboard()
        img1 = render_dynamic_composite(
            pkg, dt=datetime(2026, 12, 15, 8, 15, 10), hr=68, steps=1200, battery_percent=95
        )
        img2 = render_dynamic_composite(
            pkg, dt=datetime(2026, 12, 15, 21, 49, 55), hr=112, steps=9876, battery_percent=40
        )
        self.assertEqual(img1.size, (WATCH_WIDTH, WATCH_HEIGHT))
        self.assertNotEqual(img1.tobytes(), img2.tobytes())

    def test_widget_probe_sets_are_valid_safe_packages(self) -> None:
        for probe_ids in (PROBE_SET_1, PROBE_SET_2):
            pkg, bg = build_widget_probe_package(probe_ids)
            audit = validate_package(pkg, raise_on_unsafe=True)
            self.assertTrue(audit.valid)
            self.assertEqual(audit.warnings, ())
            self.assertEqual(bg.size, (WATCH_WIDTH, WATCH_HEIGHT))


if __name__ == "__main__":
    unittest.main()

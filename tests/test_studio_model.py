"""Offline unit tests for the headless Watchface Studio model.

Covers :mod:`watchgui.studio_model` end to end: config validation/sanitization,
``0x2799`` compilation for both styles, package audit invariants, PNG geometry,
the build/preview caches, simulation-only preview re-rendering, and exports.

These tests never touch Bluetooth, BlueZ, GTK or hardware.
"""

from __future__ import annotations

import io
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageChops

from watchface.digital import ACCENT_PALETTES
from watchface.packer import (
    ALLOWED_IC_TYPE,
    ALLOWED_IMAGE_ID,
    ELEM_HEART_RATE,
    ELEM_HOUR_HAND,
    ELEM_HOUR_TENS,
    ELEM_MINUTE_HAND,
    ELEM_PREVIEW,
    ELEM_SECOND_TENS,
    ELEM_SECOND_UNITS,
    MAX_PACKAGE_SIZE,
    MIN_PACKAGE_SIZE,
    PREVIEW_HEIGHT,
    PREVIEW_WIDTH,
    REALTEK_HEADER_SIZE,
    WATCH_HEIGHT,
    WATCH_WIDTH,
    compute_realtek_image_hash,
    unpack_watchface_payload,
)
from watchgui.studio_model import (
    AVAILABLE_ACCENTS,
    AVAILABLE_LOCALES,
    AVAILABLE_STYLES,
    DEFAULT_TAG,
    MAX_TAG_LENGTH,
    PNG_SIGNATURE,
    STYLE_DIGITAL,
    STYLE_DYNAMIC_ANALOG,
    StudioBuildResult,
    StudioConfig,
    WatchfaceStudioModel,
    sanitize_tag,
)

# A shared model + memo keeps the suite fast: each distinct config compiles once.
_SHARED_MODEL = WatchfaceStudioModel()
_RESULT_MEMO: dict[StudioConfig, StudioBuildResult] = {}


def build_cached(config: StudioConfig) -> StudioBuildResult:
    """Build ``config`` once per test session and reuse the immutable result."""
    if config not in _RESULT_MEMO:
        _RESULT_MEMO[config] = _SHARED_MODEL.build(config)
    return _RESULT_MEMO[config]


def decode_png(data: bytes) -> Image.Image:
    """Fully decode PNG bytes into an independent RGB image."""
    with Image.open(io.BytesIO(data)) as img:
        img.load()
        return img.convert("RGB")


class StudioModelAssertions(unittest.TestCase):
    """Shared assertions for a compiled :class:`StudioBuildResult`."""

    def assert_valid_build(self, result: StudioBuildResult, config: StudioConfig) -> None:
        self.assertIsInstance(result, StudioBuildResult)
        self.assertEqual(result.config, config)

        audit = result.audit
        self.assertTrue(audit.valid, f"audit errors: {audit.errors}")
        self.assertEqual(audit.warnings, ())
        self.assertEqual(audit.ic_type, ALLOWED_IC_TYPE)
        self.assertEqual(audit.image_id, ALLOWED_IMAGE_ID)
        self.assertTrue(audit.auth_hash_present)
        self.assertEqual(audit.auth_hash_hex, compute_realtek_image_hash(result.package).hex())

        # Anti-brick package invariants from AGENTS.md
        self.assertEqual(len(result.package) % 4, 0)
        self.assertGreaterEqual(len(result.package), MIN_PACKAGE_SIZE)
        self.assertLessEqual(len(result.package), MAX_PACKAGE_SIZE)
        self.assertEqual(result.size_bytes, len(result.package))
        self.assertEqual(result.buffer_count, audit.buffer_count)
        self.assertGreater(result.buffer_count, 0)
        self.assertGreater(result.element_count, 0)
        self.assertGreaterEqual(len(result.package), REALTEK_HEADER_SIZE + 64)

        # 240x284 composite PNG
        self.assertTrue(result.composite_png.startswith(PNG_SIGNATURE))
        composite = decode_png(result.composite_png)
        self.assertEqual(composite.size, (WATCH_WIDTH, WATCH_HEIGHT))
        self.assertEqual(composite.mode, "RGB")

        # 168x200 packed 0x1B selector preview PNG
        self.assertTrue(result.preview_png.startswith(PNG_SIGNATURE))
        preview = decode_png(result.preview_png)
        self.assertEqual(preview.size, (PREVIEW_WIDTH, PREVIEW_HEIGHT))
        self.assertEqual(preview.mode, "RGB")

        # Summary line: "0x2799 · 66.2 KB · 34 buffers · SHA-256 OK"
        self.assertRegex(
            result.summary_line,
            r"^0x2799 · \d+\.\d KB · \d+ buffers · SHA-256 OK$",
        )


class TestStudioConstants(unittest.TestCase):
    """Public constants the UI binds to must stay stable."""

    def test_style_constants(self) -> None:
        self.assertEqual(STYLE_DIGITAL, "digital")
        self.assertEqual(STYLE_DYNAMIC_ANALOG, "dynamic_analog")
        self.assertEqual(AVAILABLE_STYLES, (STYLE_DIGITAL, STYLE_DYNAMIC_ANALOG))

    def test_accent_and_locale_constants(self) -> None:
        self.assertEqual(AVAILABLE_ACCENTS, ("amber", "cyan", "manjaro", "mono"))
        self.assertEqual(tuple(sorted(ACCENT_PALETTES)), AVAILABLE_ACCENTS)
        self.assertEqual(AVAILABLE_LOCALES, ("pt", "en"))

    def test_png_signature(self) -> None:
        self.assertEqual(PNG_SIGNATURE, b"\x89PNG\r\n\x1a\n")
        self.assertEqual(MAX_TAG_LENGTH, 6)
        self.assertEqual(DEFAULT_TAG, "24H")


class TestStudioConfig(StudioModelAssertions):
    """Frozen settings dataclass: sanitization, clamping, validation."""

    def test_defaults(self) -> None:
        cfg = StudioConfig()
        self.assertEqual(cfg.style, STYLE_DIGITAL)
        self.assertEqual(cfg.accent, "cyan")
        self.assertEqual(cfg.locale, "pt")
        self.assertEqual(cfg.tag, "24H")
        self.assertTrue(cfg.include_seconds)
        self.assertEqual(cfg.sample_hour, 9)
        self.assertEqual(cfg.sample_minute, 5)
        self.assertEqual(cfg.sample_second, 12)
        self.assertEqual(cfg.sample_day, 15)
        self.assertEqual(cfg.sample_month, 12)
        self.assertEqual(cfg.sample_weekday_year, 2026)
        self.assertEqual(cfg.sample_battery, 85)
        self.assertEqual(cfg.sample_hr, 72)
        self.assertEqual(cfg.sample_steps, 6420)
        self.assertEqual(cfg.sample_datetime(), datetime(2026, 12, 15, 9, 5, 12))

    def test_tag_sanitization(self) -> None:
        self.assertEqual(StudioConfig(tag="  gym  ").tag, "GYM")
        self.assertEqual(StudioConfig(tag="toolongtag").tag, "TOOLON")
        self.assertEqual(StudioConfig(tag="24H").tag, "24H")
        self.assertEqual(StudioConfig(tag="").tag, DEFAULT_TAG)
        self.assertEqual(StudioConfig(tag="   ").tag, DEFAULT_TAG)
        self.assertEqual(StudioConfig(tag="??!").tag, DEFAULT_TAG)
        self.assertEqual(sanitize_tag(None), DEFAULT_TAG)
        self.assertEqual(sanitize_tag("a-b_c"), "ABC")
        self.assertEqual(len(sanitize_tag("ABCDEFGHI")), MAX_TAG_LENGTH)

    def test_numeric_clamping(self) -> None:
        low = StudioConfig(
            sample_hour=-5,
            sample_minute=-1,
            sample_second=-1,
            sample_day=-3,
            sample_month=0,
            sample_weekday_year=-4,
            sample_battery=-10,
            sample_hr=-2,
            sample_steps=-100,
        )
        self.assertEqual(
            (
                low.sample_hour,
                low.sample_minute,
                low.sample_second,
                low.sample_day,
                low.sample_month,
                low.sample_weekday_year,
                low.sample_battery,
                low.sample_hr,
                low.sample_steps,
            ),
            (0, 0, 0, 1, 1, 1, 0, 0, 0),
        )

        high = StudioConfig(
            sample_hour=99,
            sample_minute=99,
            sample_second=99,
            sample_day=99,
            sample_month=13,
            sample_weekday_year=12000,
            sample_battery=250,
            sample_hr=999,
            sample_steps=10**9,
        )
        self.assertEqual(
            (
                high.sample_hour,
                high.sample_minute,
                high.sample_second,
                high.sample_day,
                high.sample_month,
                high.sample_weekday_year,
                high.sample_battery,
                high.sample_hr,
                high.sample_steps,
            ),
            (23, 59, 59, 31, 12, 9999, 100, 250, 99999),
        )

    def test_sample_datetime_clamps_day_to_valid_month_days(self) -> None:
        feb = StudioConfig(sample_month=2, sample_day=31, sample_weekday_year=2026)
        self.assertEqual(feb.sample_datetime().day, 28)
        leap = StudioConfig(sample_month=2, sample_day=31, sample_weekday_year=2028)
        self.assertEqual(leap.sample_datetime().day, 29)
        apr = StudioConfig(sample_month=4, sample_day=31)
        self.assertEqual(apr.sample_datetime(), datetime(2026, 4, 30, 9, 5, 12))

    def test_invalid_style_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StudioConfig(style="analog_only")
        with self.assertRaises(ValueError):
            StudioConfig(style="")

    def test_invalid_accent_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StudioConfig(accent="neon")
        with self.assertRaises(ValueError):
            StudioConfig(accent="")

    def test_invalid_locale_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StudioConfig(locale="fr")
        self.assertEqual(StudioConfig(locale="PT-BR").locale, "pt")
        self.assertEqual(StudioConfig(locale="EN_us").locale, "en")
        self.assertEqual(StudioConfig(style="Dynamic_Analog").style, STYLE_DYNAMIC_ANALOG)
        self.assertEqual(StudioConfig(accent="Manjaro").accent, "manjaro")

    def test_config_is_frozen_and_hashable(self) -> None:
        cfg = StudioConfig()
        with self.assertRaises(FrozenInstanceError):
            cfg.accent = "amber"  # type: ignore[misc]
        self.assertEqual(hash(cfg), hash(StudioConfig()))
        self.assertNotEqual(cfg, StudioConfig(accent="amber"))
        self.assertFalse(StudioConfig(include_seconds=0).include_seconds)


class TestDigitalBuilds(StudioModelAssertions):
    """STYLE_DIGITAL compilation across accents, locales, tags and seconds."""

    def test_all_accents_and_locales(self) -> None:
        packages: dict[str, bytes] = {}
        for accent in AVAILABLE_ACCENTS:
            for locale in AVAILABLE_LOCALES:
                with self.subTest(accent=accent, locale=locale):
                    cfg = StudioConfig(accent=accent, locale=locale)
                    result = build_cached(cfg)
                    self.assert_valid_build(result, cfg)

                    parsed = unpack_watchface_payload(result.package[REALTEK_HEADER_SIZE:])
                    types = [e.element_type for e in parsed.elements]
                    self.assertEqual(types[-1], ELEM_PREVIEW)
                    self.assertEqual(types.count(ELEM_PREVIEW), 1)
                    self.assertIn(ELEM_HOUR_TENS, types)
                    self.assertIn(ELEM_HEART_RATE, types)
                    self.assertNotIn(ELEM_HOUR_HAND, types)
                    self.assertNotIn(ELEM_MINUTE_HAND, types)
                    self.assertEqual(result.element_count, len(types))

                    packages[f"{accent}/{locale}"] = result.package

        for accent in AVAILABLE_ACCENTS:
            self.assertNotEqual(
                packages[f"{accent}/pt"],
                packages[f"{accent}/en"],
                "pt and en weekday sheets must produce different packages",
            )
        cyan = decode_png(build_cached(StudioConfig(accent="cyan")).composite_png)
        mono = decode_png(build_cached(StudioConfig(accent="mono")).composite_png)
        self.assertIsNotNone(ImageChops.difference(cyan, mono).getbbox())

    def test_custom_tag_changes_package(self) -> None:
        default = build_cached(StudioConfig())
        tagged_cfg = StudioConfig(tag="  gym  ")
        tagged = build_cached(tagged_cfg)
        self.assertEqual(tagged.config.tag, "GYM")
        self.assert_valid_build(tagged, tagged_cfg)
        self.assertNotEqual(default.package, tagged.package)

    def test_include_seconds_false_omits_seconds_widgets(self) -> None:
        cfg = StudioConfig(include_seconds=False)
        result = build_cached(cfg)
        self.assert_valid_build(result, cfg)

        parsed = unpack_watchface_payload(result.package[REALTEK_HEADER_SIZE:])
        types = [e.element_type for e in parsed.elements]
        self.assertNotIn(ELEM_SECOND_TENS, types)
        self.assertNotIn(ELEM_SECOND_UNITS, types)

        with_seconds = build_cached(StudioConfig(include_seconds=True))
        with_seconds_elements = unpack_watchface_payload(
            with_seconds.package[REALTEK_HEADER_SIZE:]
        ).elements
        self.assertIn(ELEM_SECOND_TENS, [e.element_type for e in with_seconds_elements])
        self.assertNotEqual(result.package, with_seconds.package)

    def test_weekday_year_and_samples_flow_into_composite(self) -> None:
        base = build_cached(StudioConfig())
        sunday = build_cached(
            StudioConfig(sample_day=20, sample_month=12, sample_weekday_year=2026)
        )
        self.assertIsNotNone(
            ImageChops.difference(
                decode_png(base.composite_png), decode_png(sunday.composite_png)
            ).getbbox()
        )
        self.assertEqual(sunday.config.sample_datetime(), datetime(2026, 12, 20, 9, 5, 12))


class TestDynamicAnalogBuilds(StudioModelAssertions):
    """STYLE_DYNAMIC_ANALOG compilation and audit invariants."""

    def test_dynamic_analog_build(self) -> None:
        cfg = StudioConfig(style=STYLE_DYNAMIC_ANALOG)
        result = build_cached(cfg)
        self.assert_valid_build(result, cfg)

        parsed = unpack_watchface_payload(result.package[REALTEK_HEADER_SIZE:])
        types = [e.element_type for e in parsed.elements]
        self.assertIn(ELEM_HOUR_HAND, types)
        self.assertIn(ELEM_MINUTE_HAND, types)
        self.assertEqual(types[-1], ELEM_PREVIEW)
        self.assertEqual(result.element_count, len(types))

    def test_dynamic_analog_english_locale(self) -> None:
        pt = build_cached(StudioConfig(style=STYLE_DYNAMIC_ANALOG, locale="pt"))
        en_cfg = StudioConfig(style=STYLE_DYNAMIC_ANALOG, locale="en")
        en = build_cached(en_cfg)
        self.assert_valid_build(en, en_cfg)
        self.assertNotEqual(pt.package, en.package)


class TestBuildCache(unittest.TestCase):
    """Cache identity, counters, eviction and clearing."""

    def test_cache_hit_returns_identical_result(self) -> None:
        model = WatchfaceStudioModel()
        cfg = StudioConfig(tag="cache")
        first = model.build(cfg)
        second = model.build(StudioConfig(tag="cache"))
        self.assertIs(first, second)
        info = model.cache_info()
        self.assertEqual(info["cache_hits"], 1)
        self.assertEqual(info["cache_misses"], 1)
        self.assertEqual(info["cache_size"], 1)

        model.build(StudioConfig(tag="cache", accent="amber"))
        info = model.cache_info()
        self.assertEqual(info["cache_misses"], 2)
        self.assertEqual(info["cache_size"], 2)

    def test_cache_lru_eviction(self) -> None:
        model = WatchfaceStudioModel(cache_size=1)
        model.build(StudioConfig(tag="AAA"))
        model.build(StudioConfig(tag="BBB"))
        model.build(StudioConfig(tag="AAA"))
        info = model.cache_info()
        self.assertEqual(info["cache_misses"], 3)
        self.assertEqual(info["cache_hits"], 0)
        self.assertEqual(info["cache_size"], 1)

    def test_clear_cache_forces_rebuild(self) -> None:
        model = WatchfaceStudioModel()
        cfg = StudioConfig(tag="clear")
        first = model.build(cfg)
        model.clear_cache()
        second = model.build(cfg)
        self.assertIsNot(first, second)
        self.assertEqual(second.package, first.package)
        self.assertEqual(model.cache_info()["cache_size"], 1)


class TestPreviewOnly(StudioModelAssertions):
    """Simulation-slider re-compositing without recompiling the .bin."""

    def test_preview_only_matches_full_build(self) -> None:
        cfg = StudioConfig()
        result = build_cached(cfg)
        preview = _SHARED_MODEL.render_preview_only(cfg, result.package)
        self.assertEqual(preview, result.composite_png)
        self.assertEqual(decode_png(preview).size, (WATCH_WIDTH, WATCH_HEIGHT))
        self.assertTrue(preview.startswith(PNG_SIGNATURE))

    def test_preview_only_reacts_to_simulation_values(self) -> None:
        model = WatchfaceStudioModel()
        base_cfg = StudioConfig()
        result = model.build(base_cfg)
        base_png = model.render_preview_only(base_cfg, result.package)
        base_img = decode_png(base_png)

        variants = {
            "hour": StudioConfig(sample_hour=21),
            "battery": StudioConfig(sample_battery=20),
            "hr": StudioConfig(sample_hr=150),
            "steps": StudioConfig(sample_steps=12345),
            "minute": StudioConfig(sample_minute=47),
        }
        for name, cfg in variants.items():
            with self.subTest(field=name):
                png = model.render_preview_only(cfg, result.package)
                self.assertTrue(png.startswith(PNG_SIGNATURE))
                img = decode_png(png)
                self.assertEqual(img.size, (WATCH_WIDTH, WATCH_HEIGHT))
                self.assertIsNotNone(
                    ImageChops.difference(base_img, img).getbbox(),
                    f"changing sample_{name} must change composite pixels",
                )

        # The package itself is never touched by preview re-rendering.
        self.assertEqual(model.build(base_cfg), result)
        self.assertEqual(model.cache_info()["cache_hits"], 1)
        self.assertEqual(model.cache_info()["cache_misses"], 1)

    def test_preview_only_cache_hits(self) -> None:
        cfg = StudioConfig()
        result = build_cached(cfg)
        before = _SHARED_MODEL.cache_info()["preview_cache_hits"]
        first = _SHARED_MODEL.render_preview_only(cfg, result.package)
        after_first = _SHARED_MODEL.cache_info()["preview_cache_hits"]
        second = _SHARED_MODEL.render_preview_only(cfg, result.package)
        after_second = _SHARED_MODEL.cache_info()["preview_cache_hits"]
        self.assertIs(first, second)
        self.assertGreaterEqual(after_first - before, 0)
        self.assertEqual(after_second - after_first, 1)

    def test_preview_only_dynamic_analog(self) -> None:
        cfg = StudioConfig(style=STYLE_DYNAMIC_ANALOG)
        result = build_cached(cfg)
        early = _SHARED_MODEL.render_preview_only(cfg, result.package)
        # Analog hour hand is 12-hour periodic, so move the minute hand instead.
        late_cfg = StudioConfig(style=STYLE_DYNAMIC_ANALOG, sample_minute=47)
        late = _SHARED_MODEL.render_preview_only(late_cfg, result.package)
        self.assertEqual(decode_png(early).size, (WATCH_WIDTH, WATCH_HEIGHT))
        self.assertIsNotNone(ImageChops.difference(decode_png(early), decode_png(late)).getbbox())

    def test_preview_only_rejects_empty_package(self) -> None:
        with self.assertRaises(ValueError):
            _SHARED_MODEL.render_preview_only(StudioConfig(), b"")


class TestExports(StudioModelAssertions):
    """Binary and PNG export to disk."""

    def test_exports_write_exact_bytes(self) -> None:
        cfg = StudioConfig()
        result = build_cached(cfg)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_path = _SHARED_MODEL.export_binary(result, root / "face.bin")
            png_path = _SHARED_MODEL.export_preview_png(result, root / "preview.png")

            self.assertIsInstance(bin_path, Path)
            self.assertIsInstance(png_path, Path)
            self.assertTrue(bin_path.is_file())
            self.assertTrue(png_path.is_file())
            self.assertEqual(bin_path.read_bytes(), result.package)
            self.assertEqual(png_path.read_bytes(), result.preview_png)

            exported_png = decode_png(png_path.read_bytes())
            self.assertEqual(exported_png.size, (PREVIEW_WIDTH, PREVIEW_HEIGHT))

            nested = _SHARED_MODEL.export_binary(result, root / "a" / "b" / "face.bin")
            self.assertEqual(nested.read_bytes(), result.package)
            self.assertTrue(nested.parent.is_dir())

    def test_exports_accept_string_paths(self) -> None:
        result = build_cached(StudioConfig(style=STYLE_DYNAMIC_ANALOG, tag="ui"))
        with tempfile.TemporaryDirectory() as tmp:
            bin_path = _SHARED_MODEL.export_binary(result, str(Path(tmp) / "dyn.bin"))
            png_path = _SHARED_MODEL.export_preview_png(result, str(Path(tmp) / "dyn.png"))
            self.assertEqual(bin_path.read_bytes(), result.package)
            self.assertEqual(
                decode_png(png_path.read_bytes()).size, (PREVIEW_WIDTH, PREVIEW_HEIGHT)
            )


if __name__ == "__main__":
    unittest.main()

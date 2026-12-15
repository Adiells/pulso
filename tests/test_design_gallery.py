"""Offline unit tests for the built-in blueprint presets and design gallery.

Covers :mod:`watchgui.design_gallery` end to end:

* every one of the five built-in ``240x284`` presets validates against the
  Wave 2 ``WatchfaceBlueprint`` schema, packs at most 14 widgets, stays inside
  the display and has **zero** bounding-box overlap (recomputed independently
  from the module's own helper),
* the preset-specific design intent (AMOLED black, stacked HH/MM bands,
  Manjaro prompt, zero-shape ultra-minimal, gradient photo HUD),
* :class:`DesignGallery` CRUD in a :class:`tempfile.TemporaryDirectory`
  (``save``/``list_saved``/``load``/``duplicate``/``delete`` plus
  ``export_json``/``import_json``), slug safety, atomic writes and error paths.

These tests never touch Bluetooth, BlueZ, GTK, Pillow or hardware, and never
write to the real ``~/.config/watchgui`` directory.
"""

from __future__ import annotations

import importlib.util
import json
import re
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from watchgui.design_gallery import (
    BACKGROUND_TYPES,
    BUILTIN_PRESET_ORDER,
    BUILTIN_PRESETS,
    DEFAULT_DESIGNS_DIR,
    FONT_WEIGHTS,
    MAX_WIDGETS,
    SCHEMA_VERSION,
    SHAPE_KINDS,
    WATCH_HEIGHT,
    WATCH_WIDTH,
    WIDGET_BBOX_MULTIPLIERS,
    WIDGET_ROLES,
    DesignGallery,
    check_preset_geometry,
    default_blueprint,
    default_shape,
    default_widget,
    get_builtin_preset,
    make_photo_blueprint,
    slugify,
    to_watchface_blueprint,
    validate_blueprint,
    widget_bbox,
)

# Independent copies of the schema contract, deliberately duplicated here so a
# regression in the module constants cannot silently weaken the tests.
SCHEMA_BLUEPRINT_KEYS = {"schema_version", "name", "description", "background", "shapes", "widgets"}
SCHEMA_BACKGROUND_KEYS = {
    "type",
    "color_top",
    "color_bottom",
    "grid_color",
    "grid_step",
    "image_path",
    "image_darken",
    "brackets_color",
}
SCHEMA_SHAPE_KEYS = {
    "kind",
    "x0",
    "y0",
    "x1",
    "y1",
    "color",
    "fill",
    "border",
    "width",
    "radius",
    "chamfer",
    "text",
    "font_size",
    "font_weight",
    "icon_name",
    "segments",
    "lit_segments",
}
SCHEMA_WIDGET_KEYS = {
    "role",
    "x",
    "y",
    "w",
    "h",
    "font_size",
    "font_weight",
    "color",
    "outline_color",
    "fill_color",
    "colon_style",
    "locale",
}
MULTIPLIERS = {"day": 2, "month": 2, "battery": 3, "heart_rate": 3, "steps": 5}
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

TIME_ROLES = ("hour_tens", "hour_units", "minute_tens", "minute_units")
SECOND_ROLES = ("second_tens", "second_units")


def packed_box(widget: dict) -> tuple[int, int, int, int]:
    """Recompute a widget's packed bbox without using the module helper."""
    mult = MULTIPLIERS.get(widget["role"], 1)
    x, y, w, h = widget["x"], widget["y"], widget["w"], widget["h"]
    return (x, y, x + mult * w, y + h)


def boxes_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    return ax0 < bx1 and bx0 < ax1 and ay0 < by1 and by0 < ay1


def invalid_widget(**overrides) -> dict:
    widget = default_widget("hour_tens", x=10, y=10, w=20, h=20)
    widget.update(overrides)
    return widget


class BuiltinPresetSchemaTests(unittest.TestCase):
    """The five presets are complete, valid Wave 2 blueprint dictionaries."""

    def test_registry_has_exactly_five_presets_in_order(self) -> None:
        self.assertEqual(
            tuple(BUILTIN_PRESETS),
            (
                "arch_digital",
                "stacked_giant",
                "manjaro_tty",
                "ultra_minimal",
                "photo_hud",
            ),
        )
        self.assertEqual(len(BUILTIN_PRESETS), 5)
        self.assertEqual(BUILTIN_PRESET_ORDER, tuple(BUILTIN_PRESETS))

    def test_every_preset_passes_full_validation(self) -> None:
        for slug, bp in BUILTIN_PRESETS.items():
            with self.subTest(slug=slug):
                self.assertEqual(validate_blueprint(bp), [], slug)
                self.assertEqual(check_preset_geometry(bp), [], slug)

    def test_every_preset_matches_exact_schema_key_sets(self) -> None:
        for slug, bp in BUILTIN_PRESETS.items():
            with self.subTest(slug=slug):
                self.assertEqual(set(bp), SCHEMA_BLUEPRINT_KEYS)
                self.assertEqual(bp["schema_version"], SCHEMA_VERSION)
                self.assertIsInstance(bp["name"], str)
                self.assertTrue(bp["name"].strip())
                self.assertIsInstance(bp["description"], str)
                self.assertTrue(bp["description"].strip())
                self.assertEqual(set(bp["background"]), SCHEMA_BACKGROUND_KEYS)
                self.assertIn(bp["background"]["type"], BACKGROUND_TYPES)
                self.assertIsInstance(bp["shapes"], list)
                for shape in bp["shapes"]:
                    self.assertEqual(set(shape), SCHEMA_SHAPE_KEYS)
                    self.assertIn(shape["kind"], SHAPE_KINDS)
                for widget in bp["widgets"]:
                    self.assertEqual(set(widget), SCHEMA_WIDGET_KEYS)
                    self.assertIn(widget["role"], WIDGET_ROLES)
                    self.assertIn(widget["font_weight"], FONT_WEIGHTS)

    def test_every_preset_has_at_most_fourteen_widgets(self) -> None:
        for slug, bp in BUILTIN_PRESETS.items():
            with self.subTest(slug=slug):
                self.assertGreater(len(bp["widgets"]), 0)
                self.assertLessEqual(len(bp["widgets"]), MAX_WIDGETS)
                self.assertLessEqual(len(bp["widgets"]), 14)

    def test_every_widget_inside_display_and_non_degenerate(self) -> None:
        for slug, bp in BUILTIN_PRESETS.items():
            for widget in bp["widgets"]:
                with self.subTest(slug=slug, role=widget["role"]):
                    self.assertGreater(widget["w"], 0)
                    self.assertGreater(widget["h"], 0)
                    x0, y0, x1, y1 = packed_box(widget)
                    self.assertGreaterEqual(x0, 0)
                    self.assertGreaterEqual(y0, 0)
                    self.assertLessEqual(x1, WATCH_WIDTH)
                    self.assertLessEqual(y1, WATCH_HEIGHT)
                    self.assertEqual(widget_bbox(widget), (x0, y0, x1, y1))

    def test_every_preset_has_zero_bbox_overlap(self) -> None:
        for slug, bp in BUILTIN_PRESETS.items():
            widgets = bp["widgets"]
            for i in range(len(widgets)):
                for j in range(i + 1, len(widgets)):
                    a, b = widgets[i], widgets[j]
                    with self.subTest(slug=slug, a=a["role"], b=b["role"]):
                        self.assertFalse(
                            boxes_overlap(packed_box(a), packed_box(b)),
                            f"{slug}: {a['role']} {packed_box(a)} overlaps "
                            f"{b['role']} {packed_box(b)}",
                        )

    def test_every_preset_has_unique_roles_and_full_time_digits(self) -> None:
        for slug, bp in BUILTIN_PRESETS.items():
            roles = [widget["role"] for widget in bp["widgets"]]
            with self.subTest(slug=slug):
                self.assertEqual(len(roles), len(set(roles)), roles)
                for role in TIME_ROLES:
                    self.assertIn(role, roles)

    def test_all_colours_are_strict_rrggbb(self) -> None:
        for slug, bp in BUILTIN_PRESETS.items():
            background = bp["background"]
            for key in ("color_top", "color_bottom", "grid_color", "brackets_color"):
                with self.subTest(slug=slug, key=key):
                    self.assertRegex(background[key], HEX_RE)
            for shape in bp["shapes"]:
                with self.subTest(slug=slug, shape=shape["kind"]):
                    self.assertRegex(shape["color"], HEX_RE)
                    for key in ("fill", "border"):
                        if shape[key] is not None:
                            self.assertRegex(shape[key], HEX_RE)
            for widget in bp["widgets"]:
                with self.subTest(slug=slug, role=widget["role"]):
                    self.assertRegex(widget["color"], HEX_RE)
                    for key in ("outline_color", "fill_color"):
                        if widget[key] is not None:
                            self.assertRegex(widget[key], HEX_RE)

    def test_presets_are_independent_deep_copies(self) -> None:
        first = get_builtin_preset("arch_digital")
        first["widgets"][0]["color"] = "#FF0000"
        first["background"]["color_top"] = "#123456"
        first["shapes"].clear()
        self.assertEqual(BUILTIN_PRESETS["arch_digital"]["widgets"][0]["color"], "#F4F8FF")
        self.assertEqual(BUILTIN_PRESETS["arch_digital"]["background"]["color_top"], "#000000")
        self.assertNotEqual(BUILTIN_PRESETS["arch_digital"]["shapes"], [])


class BuiltinPresetDesignTests(unittest.TestCase):
    """Each preset still carries its documented visual identity."""

    def test_arch_digital_is_cyan_amoled_dashboard(self) -> None:
        bp = BUILTIN_PRESETS["arch_digital"]
        self.assertEqual(bp["background"]["type"], "solid")
        self.assertEqual(bp["background"]["color_top"], "#000000")
        self.assertEqual(bp["background"]["color_bottom"], "#000000")
        self.assertEqual(bp["background"]["brackets_color"], "#0096A8")
        roles = {widget["role"] for widget in bp["widgets"]}
        self.assertEqual(
            roles,
            {
                "weekday",
                "day",
                "month",
                "hour_tens",
                "hour_units",
                "minute_tens",
                "minute_units",
                "colon_blink",
                "second_tens",
                "second_units",
                "battery",
                "steps",
                "heart_rate",
            },
        )
        colon = next(w for w in bp["widgets"] if w["role"] == "colon_blink")
        self.assertEqual(colon["color"], "#00E5FF")
        self.assertTrue(any(shape["text"] == "24H" for shape in bp["shapes"]))
        self.assertTrue(any(shape["kind"] == "led_bar" for shape in bp["shapes"]))

    def test_stacked_giant_uses_two_giant_horizontal_bands(self) -> None:
        bp = BUILTIN_PRESETS["stacked_giant"]
        by_role = {widget["role"]: widget for widget in bp["widgets"]}
        self.assertEqual(by_role["hour_tens"]["color"], "#F4F8FF")
        self.assertEqual(by_role["minute_tens"]["color"], "#00E5FF")
        self.assertEqual(len(bp["widgets"]), 8)

        for role in ("hour_tens", "hour_units"):
            x0, y0, x1, y1 = packed_box(by_role[role])
            self.assertGreaterEqual(y0, 40)
            self.assertLessEqual(y1, 130)
            self.assertGreaterEqual(x1 - x0, 60)  # genuinely giant digits
        for role in ("minute_tens", "minute_units"):
            x0, y0, x1, y1 = packed_box(by_role[role])
            self.assertGreaterEqual(y0, 130)
            self.assertLessEqual(y1, 214)
        self.assertLessEqual(
            max(packed_box(by_role[r])[3] for r in ("hour_tens", "hour_units")),
            min(packed_box(by_role[r])[1] for r in ("minute_tens", "minute_units")),
        )

    def test_manjaro_tty_is_grid_terminal_with_prompt_and_telemetry(self) -> None:
        bp = BUILTIN_PRESETS["manjaro_tty"]
        self.assertEqual(bp["background"]["type"], "grid")
        self.assertEqual(bp["background"]["color_top"], "#000000")
        self.assertEqual(bp["background"]["grid_step"], 16)
        self.assertEqual(bp["background"]["brackets_color"], "#35BF5C")
        self.assertTrue(
            any(
                shape["kind"] == "text" and shape["text"] == "[pulso@arch ~]$"
                for shape in bp["shapes"]
            )
        )
        roles = {widget["role"] for widget in bp["widgets"]}
        for role in ("day", "month", "battery", "heart_rate", "steps", *SECOND_ROLES):
            self.assertIn(role, roles)
        battery = next(w for w in bp["widgets"] if w["role"] == "battery")
        steps = next(w for w in bp["widgets"] if w["role"] == "steps")
        self.assertEqual(battery["color"], "#F4F8FF")
        self.assertEqual(steps["color"], "#FFFFFF")

    def test_ultra_minimal_has_no_shapes_or_borders(self) -> None:
        bp = BUILTIN_PRESETS["ultra_minimal"]
        self.assertEqual(bp["shapes"], [])
        self.assertEqual(bp["background"]["type"], "solid")
        self.assertEqual(bp["background"]["color_top"], "#000000")
        self.assertEqual(len(bp["widgets"]), 10)
        weights = {widget["font_weight"] for widget in bp["widgets"]}
        self.assertEqual(weights, {"regular", "medium"})
        by_role = {widget["role"]: widget for widget in bp["widgets"]}
        center = (packed_box(by_role["hour_tens"])[0] + packed_box(by_role["minute_units"])[2]) / 2
        self.assertAlmostEqual(center, WATCH_WIDTH / 2, delta=1)

    def test_photo_hud_is_a_gradient_photo_template(self) -> None:
        bp = BUILTIN_PRESETS["photo_hud"]
        self.assertEqual(bp["background"]["type"], "gradient")
        self.assertIsNone(bp["background"]["image_path"])
        self.assertEqual(bp["background"]["image_darken"], 0.50)
        roles = {widget["role"] for widget in bp["widgets"]}
        self.assertEqual(
            roles,
            {*TIME_ROLES, "colon_blink", "battery", "steps", "heart_rate"},
        )
        # HH:MM sits in the upper-middle third of the display.
        by_role = {widget["role"]: widget for widget in bp["widgets"]}
        self.assertEqual(packed_box(by_role["hour_tens"])[1], 64)
        self.assertEqual(packed_box(by_role["hour_units"])[3], 132)
        # All metrics live in one compact bottom pill.
        for role in ("battery", "steps", "heart_rate"):
            _, y0, _, y1 = packed_box(by_role[role])
            self.assertEqual((y0, y1), (210, 232))

    def test_make_photo_blueprint_binds_an_image_path(self) -> None:
        bp = make_photo_blueprint(Path("/tmp/my-photo.jpg"), name="Trip", image_darken=0.6)
        self.assertEqual(bp["name"], "Trip")
        self.assertEqual(bp["background"]["image_path"], "/tmp/my-photo.jpg")
        self.assertEqual(bp["background"]["image_darken"], 0.6)
        self.assertEqual(validate_blueprint(bp), [])
        self.assertNotEqual(BUILTIN_PRESETS["photo_hud"]["background"]["image_path"], "/tmp/my-photo.jpg")

        template = make_photo_blueprint()
        self.assertIsNone(template["background"]["image_path"])
        self.assertEqual(validate_blueprint(template), [])


class GeometryValidatorTests(unittest.TestCase):
    """``check_preset_geometry`` reports each class of layout bug."""

    def base(self) -> dict:
        return default_blueprint("Tiny", "A test design")

    def test_empty_blueprint_is_geometrically_valid(self) -> None:
        self.assertEqual(check_preset_geometry(self.base()), [])

    def test_rejects_non_dict_blueprint(self) -> None:
        self.assertTrue(check_preset_geometry(None))  # type: ignore[arg-type]

    def test_rejects_too_many_widgets(self) -> None:
        bp = self.base()
        bp["widgets"] = [
            default_widget("hour_tens", x=0, y=i * 18, w=10, h=16)
            for i in range(MAX_WIDGETS + 1)
        ]
        errors = check_preset_geometry(bp)
        self.assertTrue(any("too many widgets" in error for error in errors), errors)

    def test_rejects_unknown_role(self) -> None:
        bp = self.base()
        bp["widgets"] = [invalid_widget(role="moon_phase")]
        self.assertTrue(any("unknown role" in e for e in check_preset_geometry(bp)))

    def test_rejects_out_of_bounds_boxes(self) -> None:
        for widget in (
            invalid_widget(x=-1, y=0, w=10, h=16),
            invalid_widget(x=0, y=-1, w=10, h=16),
            invalid_widget(x=231, y=0, w=10, h=16),
            invalid_widget(x=0, y=270, w=10, h=16),
            invalid_widget(x=200, y=0, w=10, h=16, role="steps"),  # 5x multiplier
        ):
            bp = self.base()
            bp["widgets"] = [widget]
            with self.subTest(widget=widget):
                errors = check_preset_geometry(bp)
                self.assertTrue(any("outside" in error for error in errors), errors)

    def test_rejects_overlapping_boxes(self) -> None:
        bp = self.base()
        bp["widgets"] = [
            default_widget("hour_tens", x=10, y=10, w=20, h=20),
            default_widget("hour_units", x=20, y=20, w=20, h=20),
        ]
        errors = check_preset_geometry(bp)
        self.assertTrue(any("overlaps" in error for error in errors), errors)

    def test_allows_touching_edges(self) -> None:
        bp = self.base()
        bp["widgets"] = [
            default_widget("hour_tens", x=10, y=10, w=20, h=20),
            default_widget("hour_units", x=30, y=10, w=20, h=20),
        ]
        self.assertEqual(check_preset_geometry(bp), [])

    def test_rejects_bad_colours_and_weights(self) -> None:
        bp = self.base()
        bp["widgets"] = [
            default_widget(
                "hour_tens",
                x=(i % 10) * 22,
                y=(i // 10) * 22,
                w=20,
                h=20,
                color=overrides.get("color", "#00E5FF"),
                font_weight=overrides.get("font_weight", "bold"),
                font_size=overrides.get("font_size", 14),
                outline_color=overrides.get("outline_color"),
            )
            for i, overrides in enumerate(
                (
                    {"color": "cyan"},
                    {"color": "#00E5F"},
                    {"outline_color": "nope"},
                    {"font_weight": "ultra"},
                    {"font_size": 0},
                )
            )
        ]
        errors = check_preset_geometry(bp)
        self.assertTrue(any("invalid color" in error for error in errors), errors)
        self.assertTrue(any("outline_color" in error for error in errors), errors)
        self.assertTrue(any("font_weight" in error for error in errors), errors)
        self.assertTrue(any("font_size" in error for error in errors), errors)

    def test_rejects_bad_colon_style(self) -> None:
        bp = self.base()
        bp["widgets"] = [invalid_widget(colon_style="dashed")]
        self.assertTrue(any("colon_style" in e for e in check_preset_geometry(bp)))

        bp["widgets"] = [invalid_widget(colon_style="round")]
        self.assertEqual(check_preset_geometry(bp), [])

    def test_validate_blueprint_catches_schema_problems(self) -> None:
        cases = {
            "schema_version": lambda bp: bp.__setitem__("schema_version", 2),
            "name": lambda bp: bp.__setitem__("name", "  "),
            "description": lambda bp: bp.__setitem__("description", None),
            "background": lambda bp: bp.__setitem__("background", []),
            "widgets": lambda bp: bp.__setitem__("widgets", "nope"),
            "shapes": lambda bp: bp.__setitem__("shapes", {}),
        }
        for key, mutate in cases.items():
            bp = deepcopy(BUILTIN_PRESETS["ultra_minimal"])
            mutate(bp)
            with self.subTest(key=key):
                self.assertTrue(validate_blueprint(bp), key)

    def test_validate_blueprint_checks_background_fields(self) -> None:
        for key, value in (
            ("type", "hologram"),
            ("color_top", "black"),
            ("grid_step", 0),
            ("image_darken", 1.5),
            ("image_path", 42),
        ):
            bp = deepcopy(BUILTIN_PRESETS["photo_hud"])
            bp["background"][key] = value
            with self.subTest(key=key):
                self.assertTrue(validate_blueprint(bp), key)

    def test_validate_blueprint_checks_shape_fields(self) -> None:
        bp = deepcopy(BUILTIN_PRESETS["arch_digital"])
        bp["shapes"].append(default_shape("polygon", x0=0, y0=0, x1=10, y1=10))
        self.assertTrue(validate_blueprint(bp))

        bp = deepcopy(BUILTIN_PRESETS["arch_digital"])
        bp["shapes"][0]["color"] = "teal"
        self.assertTrue(validate_blueprint(bp))

        bp = deepcopy(BUILTIN_PRESETS["arch_digital"])
        bp["shapes"][0]["font_weight"] = "heavy"
        self.assertTrue(validate_blueprint(bp))

        bp = deepcopy(BUILTIN_PRESETS["arch_digital"])
        bp["shapes"][0].pop("radius")
        self.assertTrue(validate_blueprint(bp))

    def test_widget_bbox_multiplier_table(self) -> None:
        self.assertEqual(WIDGET_BBOX_MULTIPLIERS["steps"], 5)
        self.assertEqual(WIDGET_BBOX_MULTIPLIERS["battery"], 3)
        self.assertEqual(WIDGET_BBOX_MULTIPLIERS["heart_rate"], 3)
        self.assertEqual(WIDGET_BBOX_MULTIPLIERS["day"], 2)
        self.assertEqual(WIDGET_BBOX_MULTIPLIERS["month"], 2)
        self.assertEqual(widget_bbox(default_widget("steps", x=0, y=0, w=10, h=10)), (0, 0, 50, 10))
        self.assertEqual(widget_bbox(default_widget("hour_tens", x=5, y=6, w=10, h=11)), (5, 6, 15, 17))


class SlugTests(unittest.TestCase):
    def test_slugify_is_ascii_lowercase_and_safe(self) -> None:
        self.assertEqual(slugify("Arch Cyan Tech Dashboard"), "arch-cyan-tech-dashboard")
        self.assertEqual(slugify("  My   Design!! "), "my-design")
        self.assertEqual(slugify("Dísplay Ñandú"), "display-nandu")
        self.assertEqual(slugify("sm__oth/../etc"), "sm-oth-etc")
        self.assertEqual(slugify("..."), "")
        self.assertEqual(slugify(""), "")
        self.assertLessEqual(len(slugify("x" * 500)), 64)
        self.assertNotIn("/", slugify("a/b"))
        self.assertNotIn("..", slugify("a..b"))

    def test_slugify_rejects_non_strings(self) -> None:
        with self.assertRaises(TypeError):
            slugify(123)  # type: ignore[arg-type]


class DesignGalleryTests(unittest.TestCase):
    """CRUD over a throwaway designs directory."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.designs = self.root / "designs"
        self.gallery = DesignGallery(designs_dir=self.designs)

    # -- construction ------------------------------------------------------
    def test_default_designs_dir_is_user_config(self) -> None:
        self.assertEqual(
            DEFAULT_DESIGNS_DIR,
            Path.home() / ".config" / "watchgui" / "designs",
        )
        self.assertEqual(DesignGallery().designs_dir, DEFAULT_DESIGNS_DIR)
        self.assertFalse(str(DesignGallery().designs_dir).startswith(str(self.root)))

    def test_custom_dir_is_expanded(self) -> None:
        gallery = DesignGallery(designs_dir="~/some-designs")
        self.assertEqual(gallery.designs_dir, Path.home() / "some-designs")

    # -- built-ins ---------------------------------------------------------
    def test_list_builtin_returns_five_deep_copies(self) -> None:
        listed = self.gallery.list_builtin()
        self.assertEqual(len(listed), 5)
        self.assertEqual(
            [bp["name"] for bp in listed],
            [BUILTIN_PRESETS[slug]["name"] for slug in BUILTIN_PRESET_ORDER],
        )
        for bp in listed:
            self.assertEqual(validate_blueprint(bp), [])
        listed[0]["name"] = "mutated"
        listed[0]["widgets"][0]["color"] = "#000000"
        self.assertEqual(self.gallery.list_builtin()[0]["name"], BUILTIN_PRESETS["arch_digital"]["name"])
        self.assertEqual(
            self.gallery.list_builtin()[0]["widgets"][0]["color"],
            BUILTIN_PRESETS["arch_digital"]["widgets"][0]["color"],
        )

    # -- save / list / load ------------------------------------------------
    def test_save_writes_atomic_json_and_returns_slug_and_path(self) -> None:
        bp = get_builtin_preset("ultra_minimal")
        slug, path = self.gallery.save("My Minimal Design", bp)

        self.assertEqual(slug, "my-minimal-design")
        self.assertEqual(path, self.designs / "my-minimal-design.json")
        self.assertTrue(path.is_file())

        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["name"], "My Minimal Design")
        self.assertEqual(payload["schema_version"], SCHEMA_VERSION)
        self.assertEqual(payload["widgets"], bp["widgets"])
        self.assertTrue(path.read_text(encoding="utf-8").endswith("\n"))

        # Atomic write: no temp files linger next to the design.
        leftovers = [p.name for p in self.designs.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_save_does_not_mutate_the_input_blueprint(self) -> None:
        bp = get_builtin_preset("arch_digital")
        original_name = bp["name"]
        self.gallery.save("Renamed", bp)
        self.assertEqual(bp["name"], original_name)

    def test_save_overwrites_same_slug(self) -> None:
        self.gallery.save("Same Name", get_builtin_preset("ultra_minimal"))
        self.gallery.save("Same Name", get_builtin_preset("arch_digital"))
        self.assertEqual(len(self.gallery.list_saved()), 1)
        loaded = self.gallery.load("same-name")
        self.assertEqual(loaded["background"]["brackets_color"], "#0096A8")

    def test_save_is_usable_for_all_builtin_presets(self) -> None:
        for slug in BUILTIN_PRESET_ORDER:
            with self.subTest(slug=slug):
                saved_slug, path = self.gallery.save(
                    f"Preset {slug}", get_builtin_preset(slug)
                )
                self.assertEqual(path.stem, saved_slug)
                self.assertEqual(self.gallery.load(saved_slug)["widgets"], BUILTIN_PRESETS[slug]["widgets"])
        self.assertEqual(len(self.gallery.list_saved()), 5)

    def test_save_rejects_empty_slug(self) -> None:
        with self.assertRaises(ValueError):
            self.gallery.save("!!!", get_builtin_preset("ultra_minimal"))
        with self.assertRaises(ValueError):
            self.gallery.save("   ", get_builtin_preset("ultra_minimal"))

    def test_save_rejects_non_dict(self) -> None:
        with self.assertRaises(TypeError):
            self.gallery.save("Bad", "not a dict")  # type: ignore[arg-type]

    def test_save_rejects_invalid_blueprint(self) -> None:
        bp = get_builtin_preset("ultra_minimal")
        bp["widgets"][0]["x"] = -5
        with self.assertRaises(ValueError) as ctx:
            self.gallery.save("Broken", bp)
        self.assertIn("outside", str(ctx.exception))
        self.assertFalse((self.designs / "broken.json").exists())

    def test_list_saved_is_empty_before_any_save(self) -> None:
        self.assertEqual(self.gallery.list_saved(), [])
        # Listing must not create the directory as a side effect.
        self.assertFalse(self.designs.exists())

    def test_list_saved_is_sorted_and_skips_garbage(self) -> None:
        self.gallery.save("Zulu", get_builtin_preset("ultra_minimal"))
        self.gallery.save("Alpha", get_builtin_preset("photo_hud"))
        self.gallery.save("Mike", get_builtin_preset("manjaro_tty"))

        (self.designs / "corrupt.json").write_text("{not json", encoding="utf-8")
        (self.designs / "array.json").write_text("[]", encoding="utf-8")
        (self.designs / "notes.txt").write_text("ignored", encoding="utf-8")

        saved = self.gallery.list_saved()
        self.assertEqual([slug for slug, _ in saved], ["alpha", "mike", "zulu"])
        for slug, bp in saved:
            self.assertIsInstance(bp, dict)
            self.assertEqual(validate_blueprint(bp), [], slug)

    def test_load_roundtrip(self) -> None:
        bp = make_photo_blueprint("/photos/beach.png", name="Beach")
        slug, _ = self.gallery.save("Beach", bp)
        loaded = self.gallery.load(slug)
        self.assertEqual(loaded, {**bp, "name": "Beach"})

    def test_load_missing_raises_file_not_found(self) -> None:
        with self.assertRaises(FileNotFoundError):
            self.gallery.load("does-not-exist")

    def test_load_rejects_traversal_and_bad_slugs(self) -> None:
        for slug in ("../escape", "a/b", "", "UPPER", "with space", "x" * 65):
            with self.subTest(slug=slug):
                with self.assertRaises(ValueError):
                    self.gallery.load(slug)

    def test_load_rejects_corrupt_or_invalid_files(self) -> None:
        self.designs.mkdir(parents=True)
        (self.designs / "corrupt.json").write_text("{oops", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.gallery.load("corrupt")

        (self.designs / "wrong.json").write_text(
            json.dumps({"schema_version": 1}), encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            self.gallery.load("wrong")

        (self.designs / "list.json").write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.gallery.load("list")

    # -- duplicate / delete ------------------------------------------------
    def test_duplicate_copies_under_new_name(self) -> None:
        self.gallery.save("Original", get_builtin_preset("stacked_giant"))
        new_slug, new_path = self.gallery.duplicate("original", "Copy Two")

        self.assertEqual(new_slug, "copy-two")
        self.assertTrue(new_path.is_file())
        self.assertEqual(sorted(slug for slug, _ in self.gallery.list_saved()), ["copy-two", "original"])
        self.assertEqual(self.gallery.load("copy-two")["name"], "Copy Two")
        self.assertEqual(
            self.gallery.load("copy-two")["widgets"],
            self.gallery.load("original")["widgets"],
        )
        self.assertEqual(self.gallery.load("original")["name"], "Original")

    def test_duplicate_missing_slug_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            self.gallery.duplicate("ghost", "Nope")

    def test_duplicate_with_empty_name_raises(self) -> None:
        self.gallery.save("Original", get_builtin_preset("ultra_minimal"))
        with self.assertRaises(ValueError):
            self.gallery.duplicate("original", "...")

    def test_delete_removes_file_and_reports_missing(self) -> None:
        slug, path = self.gallery.save("Temporary", get_builtin_preset("photo_hud"))
        self.assertTrue(path.is_file())
        self.assertTrue(self.gallery.delete(slug))
        self.assertFalse(path.exists())
        self.assertFalse(self.gallery.delete(slug))
        self.assertEqual(self.gallery.list_saved(), [])

    def test_delete_rejects_bad_slug(self) -> None:
        with self.assertRaises(ValueError):
            self.gallery.delete("../etc/passwd")

    # -- export / import ---------------------------------------------------
    def test_export_then_import_roundtrip(self) -> None:
        bp = get_builtin_preset("manjaro_tty")
        target = self.root / "exports" / "tty.json"
        written = self.gallery.export_json(bp, target)

        self.assertEqual(written, target)
        self.assertTrue(target.is_file())
        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(payload, bp)

        imported = self.gallery.import_json(target)
        self.assertEqual(imported, bp)
        self.assertEqual(validate_blueprint(imported), [])

        # Imported blueprints can be stored straight into the gallery.
        slug, _ = self.gallery.save("Imported TTY", imported)
        self.assertEqual(self.gallery.load(slug)["widgets"], bp["widgets"])

    def test_export_accepts_string_path_and_expands_home(self) -> None:
        target = self.root / "str-path.json"
        written = self.gallery.export_json(get_builtin_preset("ultra_minimal"), str(target))
        self.assertEqual(written, target)
        self.assertTrue(target.is_file())

    def test_export_rejects_invalid_blueprint(self) -> None:
        bp = get_builtin_preset("ultra_minimal")
        bp["schema_version"] = 99
        target = self.root / "bad.json"
        with self.assertRaises(ValueError):
            self.gallery.export_json(bp, target)
        self.assertFalse(target.exists())

    def test_export_rejects_non_dict(self) -> None:
        with self.assertRaises(TypeError):
            self.gallery.export_json("nope", self.root / "x.json")  # type: ignore[arg-type]

    def test_import_rejects_missing_corrupt_and_invalid_files(self) -> None:
        with self.assertRaises(FileNotFoundError):
            self.gallery.import_json(self.root / "missing.json")

        bad_json = self.root / "bad-json.json"
        bad_json.write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.gallery.import_json(bad_json)

        list_json = self.root / "list.json"
        list_json.write_text("[1, 2, 3]", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.gallery.import_json(list_json)

        invalid = self.root / "invalid.json"
        invalid_bp = deepcopy(BUILTIN_PRESETS["arch_digital"])
        invalid_bp["widgets"][0]["role"] = "bogus"
        invalid.write_text(json.dumps(invalid_bp), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.gallery.import_json(invalid)


_HAVE_WATCHFACE_BLUEPRINT = importlib.util.find_spec("watchface.blueprint") is not None


@unittest.skipUnless(
    _HAVE_WATCHFACE_BLUEPRINT,
    "watchface.blueprint (W1) not present yet; verified in Wave 2",
)
class Wave2BlueprintBridgeTests(unittest.TestCase):
    """Presets feed ``WatchfaceBlueprint.from_dict`` once W1 lands."""

    def test_builtin_presets_convert_to_watchface_blueprint(self) -> None:
        from watchface.blueprint import WatchfaceBlueprint  # noqa: PLC0415

        for slug in BUILTIN_PRESET_ORDER:
            with self.subTest(slug=slug):
                bp = get_builtin_preset(slug)
                converted = to_watchface_blueprint(bp)
                self.assertIsInstance(converted, WatchfaceBlueprint)
                self.assertEqual(converted.to_dict()["widgets"], bp["widgets"])

    def test_bridge_rejects_invalid_dict(self) -> None:
        bp = get_builtin_preset("arch_digital")
        bp["widgets"][0]["role"] = "bogus"
        with self.assertRaises(ValueError):
            to_watchface_blueprint(bp)


if __name__ == "__main__":
    unittest.main()

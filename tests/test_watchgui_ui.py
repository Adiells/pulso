"""Offline packaging, stylesheet, and safety checks for the GTK4 GUI."""
from __future__ import annotations

import importlib
import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WATCHGUI = ROOT / "watchgui"


class WatchGuiUiTests(unittest.TestCase):
    def test_gtk4_stylesheet_has_no_parser_errors(self):
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            from gi.repository import Gtk
        except (ImportError, ValueError):
            self.skipTest("GTK4 introspection is unavailable")

        errors = []
        provider = Gtk.CssProvider()
        provider.connect("parsing-error", lambda _provider, section, error: errors.append(str(error)))
        provider.load_from_path(str(WATCHGUI / "style.css"))
        self.assertEqual(errors, [])

    def test_svg_and_desktop_entry_are_well_formed(self):
        root = ET.parse(WATCHGUI / "assets" / "watchgui.svg").getroot()
        self.assertTrue(root.tag.endswith("svg"))

        desktop = (ROOT / "desktop" / "watchgui.desktop").read_text(encoding="utf-8")
        self.assertIn("[Desktop Entry]", desktop)
        self.assertRegex(desktop, r"(?m)^Name=.+$")
        self.assertRegex(desktop, r"(?m)^Exec=watchgui$")
        self.assertRegex(desktop, r"(?m)^Type=Application$")

    def test_backend_imports_and_gtk3_references_absent(self):
        importlib.import_module("watchgui")
        for module in ("watchgui.client", "watchgui.dfu_worker", "watchgui.studio_model", "watchgui.tray"):
            importlib.import_module(module)

        forbidden = re.compile(r"AppIndicator3|Gtk\s+3\.0")
        for path in WATCHGUI.rglob("*"):
            if path.is_file() and path.suffix in {".py", ".css"}:
                self.assertIsNone(forbidden.search(path.read_text(encoding="utf-8")), str(path))

    def test_live_upload_worker_requires_allowlist_confirmation_and_watchd_pause(self):
        source = (WATCHGUI / "dfu_worker.py").read_text(encoding="utf-8")
        self.assertIn("from watchface.packer import ALLOWED_IC_TYPE, ALLOWED_IMAGE_ID", source)
        self.assertIn("confirm_image_id != ALLOWED_IMAGE_ID", source)
        self.assertIn("audit.image_id != ALLOWED_IMAGE_ID", source)
        self.assertIn("if not dry_run and not pause_watchd", source)
        self.assertIn('self._client_action("pause")', source)
        self.assertIn('self._client_action("resume")', source)

    def test_dry_run_upload_is_offline_and_performs_no_ble_writes(self):
        from tests.test_watchface import _make_synthetic_package
        from watchgui.dfu_worker import DFUWorker

        results = []
        worker = DFUWorker(dispatcher=lambda fn, *args: fn(*args))
        thread = worker.start_upload(_make_synthetic_package(), on_complete=results.append)
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].success)
        self.assertTrue(results[0].dry_run)
        self.assertEqual(results[0].ble_writes, 0)

    def test_live_upload_cannot_skip_pause(self):
        from tests.test_watchface import _make_synthetic_package
        from watchgui.dfu_worker import DFUWorker
        from watchface.packer import ALLOWED_IMAGE_ID

        results = []
        worker = DFUWorker(dispatcher=lambda fn, *args: fn(*args))
        thread = worker.start_upload(
            _make_synthetic_package(), dry_run=False,
            confirm_image_id=ALLOWED_IMAGE_ID, pause_watchd=False,
            on_complete=results.append,
        )
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(results[0].success)
        self.assertIn("requires pausing watchd", results[0].error)


if __name__ == "__main__":
    unittest.main()

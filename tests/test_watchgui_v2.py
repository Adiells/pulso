"""Cross-layer offline regression checks for Pulso v2."""
import ast
import io
import tempfile
import unittest
from pathlib import Path

import httpx
from PIL import Image

from watchface.packer import ALLOWED_IC_TYPE, ALLOWED_IMAGE_ID, validate_package
from watchgui.ai_designer import AIDesignerError, DEFAULT_BLUEPRINT_MODEL, GeminiWatchfaceDesigner
from watchgui.design_gallery import BUILTIN_PRESETS, DesignGallery
from watchgui.dfu_worker import DFUWorker
from watchgui.secrets_store import SecretStore
from watchgui.studio_model import WatchfaceStudioModel


class WatchguiV2Tests(unittest.TestCase):
    def test_blueprint_model_to_dfu_dry_run_has_no_ble_writes(self):
        bp = next(iter(BUILTIN_PRESETS.values()))
        built = WatchfaceStudioModel().build_blueprint(bp)
        writes = []
        worker = DFUWorker(transport_factory=lambda: writes.append("created"), dispatcher=lambda fn, *args: fn(*args))
        results = []
        worker.start_upload(built.package, on_complete=results.append).join(10)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].success, results[0].error)
        self.assertTrue(results[0].dry_run)
        self.assertEqual(results[0].ble_writes, 0)
        self.assertEqual(writes, [])
        audit = validate_package(built.package, raise_on_unsafe=True)
        self.assertEqual((audit.image_id, audit.ic_type), (ALLOWED_IMAGE_ID, ALLOWED_IC_TYPE))
        self.assertEqual(len(built.package) % 4, 0)

    def test_all_presets_build_and_render_thumbnails(self):
        model = WatchfaceStudioModel()
        self.assertEqual(len(BUILTIN_PRESETS), 5)
        for name, bp in BUILTIN_PRESETS.items():
            with self.subTest(preset=name):
                result = model.build_blueprint(bp)
                thumb = model.render_thumbnail(bp)
                audit = validate_package(result.package, raise_on_unsafe=True)
                self.assertEqual((audit.image_id, audit.ic_type), (0x2799, 0x09))
                self.assertEqual(len(result.package) % 4, 0)
                with Image.open(io.BytesIO(thumb)) as image:
                    self.assertEqual(image.size, (96, 114))

    def test_model_preview_can_render_both_colon_states(self):
        model = WatchfaceStudioModel()
        package = model.build_blueprint(BUILTIN_PRESETS["arch_digital"]).package
        lit = model.render_blueprint_preview_only(package, show_colon=True)
        blank = model.render_blueprint_preview_only(package, show_colon=False)
        with Image.open(io.BytesIO(lit)) as lit_image, Image.open(io.BytesIO(blank)) as blank_image:
            self.assertEqual(lit_image.size, (240, 284))
            self.assertNotEqual(lit_image.tobytes(), blank_image.tobytes())

    def test_secret_file_permissions_and_errors_do_not_expose_key(self):
        key = "AIza_secret_test_value"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "private"
            store = SecretStore(root, use_keyring=False)
            root.mkdir(mode=0o755)
            root.chmod(0o755)
            self.assertEqual(store.set_gemini_api_key(key), "file")
            self.assertEqual(store._secret_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)
            self.assertNotIn(key, repr(store))
            store._secret_path.write_text("not-json", encoding="utf8")
            with self.assertRaises(RuntimeError) as caught:
                store.get_gemini_api_key()
            self.assertNotIn(key, str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)

    def test_gemini_key_only_in_header_and_http_errors_are_sanitized(self):
        key = "AIza_secret_test_value"
        request_seen = {}

        def handler(request):
            request_seen["url"] = str(request.url)
            request_seen["headers"] = request.headers
            return httpx.Response(403, request=request, json={"error": {"status": "PERMISSION_DENIED", "message": key}})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        designer = GeminiWatchfaceDesigner(client=client)
        with self.assertRaises(AIDesignerError) as caught:
            designer._post(DEFAULT_BLUEPRINT_MODEL, key, [{"role": "user", "parts": [{"text": "test"}]}])
        self.assertIn("X-Goog-Api-Key", request_seen["headers"])
        self.assertEqual(request_seen["headers"]["X-Goog-Api-Key"], key)
        self.assertNotIn(key, request_seen["url"])
        self.assertNotIn(key, str(caught.exception))
        self.assertIn("PERMISSION_DENIED", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        client.close()

        class NoisyClient:
            def post(self, *args, **kwargs):
                raise RuntimeError(f"transport diagnostic: {key}")

        with self.assertRaises(AIDesignerError) as caught:
            GeminiWatchfaceDesigner(client=NoisyClient())._post(
                DEFAULT_BLUEPRINT_MODEL, key, []
            )
        self.assertNotIn(key, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_gtk_css_provider_reports_no_parse_errors(self):
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            from gi.repository import Gtk
        except (ImportError, ValueError) as exc:
            self.skipTest(f"GTK4 unavailable: {exc}")
        provider = Gtk.CssProvider()
        errors = []
        provider.connect("parsing-error", lambda _p, _section, error: errors.append(str(error)))
        provider.load_from_path(str(Path(__file__).parents[1] / "watchgui" / "style.css"))
        self.assertEqual(errors, [])

    def test_live_dfu_and_thread_handoff_wiring(self):
        source = Path(__file__).parents[1] / "watchgui" / "views" / "studio.py"
        tree = ast.parse(source.read_text(encoding="utf8"))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
        attrs = [node.func.attr for node in calls if isinstance(node.func, ast.Attribute)]
        source_text = source.read_text(encoding="utf8")
        self.assertIn('getattr(model, "build_blueprint"', source_text)
        self.assertIn('getattr(model, "render_thumbnail"', source_text)
        self.assertIn(".render_blueprint_preview_only", source_text)
        model_tree = ast.parse((source.parents[1] / "studio_model.py").read_text(encoding="utf8"))
        model_methods = {node.name for cls in model_tree.body if isinstance(cls, ast.ClassDef) for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.assertTrue({"build_blueprint", "render_blueprint_preview_only", "render_thumbnail"} <= model_methods)
        self.assertIn("idle_add", attrs)
        worker_calls = [node for node in calls if isinstance(node.func, ast.Attribute) and node.func.attr == "start_upload"]
        self.assertTrue(any(any(k.arg == "dry_run" and isinstance(k.value, ast.Constant) and k.value.value is False for k in n.keywords) for n in worker_calls))
        self.assertTrue(any(any(k.arg == "confirm_image_id" for k in n.keywords) for n in worker_calls))
        self.assertTrue(any(any(k.arg == "pause_watchd" and isinstance(k.value, ast.Constant) and k.value.value is True for k in n.keywords) for n in worker_calls))
        for filename in ("preferences.py", "dashboard.py"):
            ast.parse((source.parent / filename).read_text(encoding="utf8"))


if __name__ == "__main__":
    unittest.main()

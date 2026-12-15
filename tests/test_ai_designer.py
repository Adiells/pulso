import base64
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from watchgui.ai_designer import (
    AIDesignerError,
    GeminiWatchfaceDesigner,
    build_web_blueprint_prompt,
    build_web_image_prompt,
)
from watchgui.secrets_store import SecretStore


def blueprint(x=0):
    return {"width": 240, "height": 284, "locale": "pt", "widgets": [
        {"type": "time_hour", "x": x, "y": 10, "w": 20, "h": 24},
        {"type": "battery", "x": 100, "y": 10, "w": 10, "h": 12},
    ]}


def json_response(value):
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]})


class SecretStoreTests(unittest.TestCase):
    def test_file_store_permissions_roundtrip_clear_and_preferences(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SecretStore(tmp, use_keyring=False)
            self.assertEqual(store.set_gemini_api_key("secret-value"), "file")
            path = Path(tmp) / "secrets.json"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue(store.has_gemini_api_key())
            self.assertEqual(store.get_gemini_api_key(), "secret-value")
            store.set_preferences({"blueprint_model": "model-x", "poll_interval_s": 9, "ignored": 1})
            self.assertEqual(store.get_preferences(), {"blueprint_model": "model-x", "image_model": "gemini-2.5-flash-image", "poll_interval_s": 9})
            store.clear_gemini_api_key()
            self.assertIsNone(store.get_gemini_api_key())

    def test_secret_write_error_never_discloses_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SecretStore(tmp, use_keyring=False)
            store.config_dir = Path(tmp) / "file-blocked"
            store.config_dir.write_text("not a directory")
            key = "must-not-leak-123"
            with self.assertRaises(RuntimeError) as caught:
                store.set_gemini_api_key(key)
            self.assertNotIn(key, str(caught.exception))


class PromptTests(unittest.TestCase):
    def test_blueprint_prompt_is_english_and_has_schema_and_constraints(self):
        text = build_web_blueprint_prompt("A clean face")
        for phrase in ("240x284", "WatchfaceBlueprint", "2*w", "3*w", "5*w", "at most 14", "zero bounding-box overlap", "ONLY one raw valid JSON"):
            self.assertIn(phrase, text)

    def test_image_prompt_has_safe_zones_and_negative_constraints(self):
        text = build_web_image_prompt("A mountain night", widget_boxes=[("time", 10, 20, 30, 15)])
        for phrase in ("240x284", "#000000", "x=5, y=15, width=40, height=25", "NO text", "NO numbers", "NO clock hands", "NO watch bezel frame", "NO UI elements"):
            self.assertIn(phrase, text)


class GeminiTests(unittest.TestCase):
    KEY = "private-key-for-tests"

    def make_designer(self, handler):
        return GeminiWatchfaceDesigner(client=httpx.Client(transport=httpx.MockTransport(handler)))

    def test_generate_blueprint_success_and_repair(self):
        calls = []
        def handler(request):
            calls.append(request)
            if len(calls) == 1:
                return json_response(blueprint(x=90))
            return json_response(blueprint(x=0))
        designer = self.make_designer(handler)
        result = designer.generate_blueprint("simple", self.KEY)
        self.assertEqual(result, blueprint())
        self.assertEqual(len(calls), 2)
        self.assertIn("overlap", calls[1].read().decode())
        self.assertEqual(calls[0].headers["x-goog-api-key"], self.KEY)

    def test_generate_valid_blueprint_single_request(self):
        designer = self.make_designer(lambda request: json_response(blueprint()))
        self.assertEqual(designer.generate_blueprint("simple", self.KEY), blueprint())

    def test_refine_passes_current_blueprint(self):
        captured = []
        def handler(request):
            captured.append(request.read().decode())
            return json_response(blueprint())
        designer = self.make_designer(handler)
        designer.refine_blueprint(blueprint(), "move time up", self.KEY)
        self.assertIn("Current blueprint JSON:", captured[0])
        self.assertIn("time_hour", captured[0])
        self.assertIn("move time up", captured[0])

    def test_image_bytes_and_sanitized_http_errors(self):
        png = b"\x89PNG\r\n\x1a\nbytes"
        response = {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": base64.b64encode(png).decode()}}]}}]}
        designer = self.make_designer(lambda request: httpx.Response(200, json=response))
        self.assertEqual(designer.generate_background_image("stars", self.KEY), (png, "image/png"))
        for status in (401, 429):
            bad = self.make_designer(lambda request, status=status: httpx.Response(status, text=self.KEY))
            with self.assertRaises(AIDesignerError) as caught:
                bad.generate_background_image("stars", self.KEY)
            self.assertNotIn(self.KEY, str(caught.exception))
            self.assertIn(str(status), str(caught.exception))


if __name__ == "__main__":
    unittest.main()

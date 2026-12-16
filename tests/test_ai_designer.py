import base64
import json
import tempfile
import unittest
from pathlib import Path

import httpx

from watchgui.ai_designer import (
    AIDesignerError,
    AVAILABLE_BLUEPRINT_MODELS,
    AVAILABLE_IMAGE_MODELS,
    DEFAULT_BLUEPRINT_MODEL,
    DEFAULT_IMAGE_MODEL,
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
            self.assertEqual(store.get_preferences(), {"blueprint_model": "model-x", "image_model": DEFAULT_IMAGE_MODEL, "poll_interval_s": 9})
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
        for phrase in ("240x284", "WatchfaceBlueprint", "2*w", "3*w", "5*w", "at most 14", "zero bounding-box overlap", "ONLY one raw valid JSON", "w is ALWAYS the width of ONE SINGLE DIGIT", "NEVER the total width"):
            self.assertIn(phrase, text)
        for phrase in ("schema_version", "hour_tens", "minute_units", "background", "shapes", '"color_top"', '"font_weight"'):
            self.assertIn(phrase, text)
        self.assertEqual(DEFAULT_BLUEPRINT_MODEL, "gemini-3.5-flash-lite")
        self.assertEqual(AVAILABLE_BLUEPRINT_MODELS, ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-flash-latest", "gemini-pro-latest"))
        self.assertEqual(DEFAULT_IMAGE_MODEL, "gemini-3.1-flash-image")
        self.assertEqual(AVAILABLE_IMAGE_MODELS, ("gemini-3.1-flash-image", "gemini-3.1-flash-lite-image", "gemini-3-pro-image", "gemini-nano-banana-3", "gemini-2.5-flash-image"))

    def test_image_prompt_has_safe_zones_and_negative_constraints(self):
        text = build_web_image_prompt("A mountain night", widget_boxes=[("time", 10, 20, 30, 15)])
        for phrase in ("240x284", "#000000", "x=5, y=15, width=40, height=25", "NO text", "NO numbers", "NO clock hands", "NO watch bezel frame", "NO UI elements"):
            self.assertIn(phrase, text)


class GeminiTests(unittest.TestCase):
    KEY = "private-key-for-tests"

    def make_designer(self, handler):
        return GeminiWatchfaceDesigner(client=httpx.Client(transport=httpx.MockTransport(handler)))

    def test_api_key_validation_lists_models_without_key_in_url(self):
        seen = {}
        def handler(request):
            seen["request"] = request
            return httpx.Response(200, json={"models": []})
        designer = self.make_designer(handler)
        self.assertEqual(designer.test_api_key(self.KEY), (True, "API key is valid"))
        request = seen["request"]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, "/v1beta/models")
        self.assertEqual(request.url.params["pageSize"], "1")
        self.assertEqual(request.headers["X-Goog-Api-Key"], self.KEY)
        self.assertNotIn(self.KEY, str(request.url))

    def test_api_key_validation_sanitizes_google_error(self):
        for status, body, code in (
            (400, {"error": {"status": "INVALID_ARGUMENT", "message": f"Invalid key {self.KEY}"}}, "INVALID_ARGUMENT"),
            (403, {"error": {"status": "PERMISSION_DENIED", "message": "Denied"}}, "PERMISSION_DENIED"),
        ):
            designer = self.make_designer(lambda request, status=status, body=body: httpx.Response(status, json=body))
            ok, message = designer.test_api_key(self.KEY)
            self.assertFalse(ok)
            self.assertIn(str(status), message)
            self.assertIn(code, message)
            self.assertNotIn(self.KEY, message)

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
        self.assertIn("w is ALWAYS the width of ONE SINGLE DIGIT", calls[1].read().decode())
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

    def test_craft_external_image_prompt_sends_safe_zones_and_cleans_fences(self):
        seen = {}
        def handler(request):
            seen["request"] = request
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "```text\nA cinematic indigo nebula, fading to pure black at the edges.\n```"}]}}]})
        designer = self.make_designer(handler)
        prompt = designer.craft_external_image_prompt(
            "uma nebulosa roxa", self.KEY, widget_boxes=[("time", 10, 20, 30, 15)]
        )
        request = seen["request"]
        self.assertEqual(request.headers["X-Goog-Api-Key"], self.KEY)
        self.assertNotIn(self.KEY, str(request.url))
        self.assertEqual(prompt, "A cinematic indigo nebula, fading to pure black at the edges.")
        payload = json.loads(request.read())
        meta_prompt = payload["contents"][0]["parts"][0]["text"]
        self.assertIn("x=5, y=15, width=40, height=25", meta_prompt)
        for phrase in ("240×284", "#000000", "outer 8 pixels", "English", "NO text", "NO numbers", "NO clock hands", "UI overlays", "Output ONLY"):
            self.assertIn(phrase, meta_prompt)

    def test_craft_external_image_prompt_rejects_empty_and_redacts_errors(self):
        empty = self.make_designer(lambda request: httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "  ```\n \n```  "}]}}]}))
        with self.assertRaises(AIDesignerError):
            empty.craft_external_image_prompt("stars", self.KEY)
        bad = self.make_designer(lambda request: httpx.Response(403, json={"error": {"message": f"Denied {self.KEY}"}}))
        with self.assertRaises(AIDesignerError) as caught:
            bad.craft_external_image_prompt("stars", self.KEY)
        self.assertNotIn(self.KEY, str(caught.exception))

    def test_craft_external_watchface_prompt_security_and_fences(self):
        seen={}
        def handler(request):
            seen["request"]=request
            return httpx.Response(200,json={"candidates":[{"content":{"parts":[{"text":"  ```text\nCreate a complete JSON face.\n```  "}]}}]})
        prompt=self.make_designer(handler).craft_external_watchface_prompt("noite azul",self.KEY)
        req=seen["request"]
        self.assertEqual(req.headers["X-Goog-Api-Key"],self.KEY)
        self.assertNotIn(self.KEY,str(req.url))
        payload=json.loads(req.read())
        meta=payload["contents"][0]["parts"][0]["text"]
        for phrase in ("WatchfaceBlueprint", "hour_tens", "240×284", "at most 14", "month/day=2*w", "steps=5*w", "zero widget overlap", "ONLY the raw JSON", "w is ALWAYS the width of ONE SINGLE DIGIT", "NEVER the total width", "battery w=14", "day/month w=12"):
            self.assertIn(phrase,meta)
        self.assertEqual(prompt,"Create a complete JSON face.")
        empty=self.make_designer(lambda request: httpx.Response(200,json={"candidates":[{"content":{"parts":[{"text":" ```\n``` "}]}}]}))
        with self.assertRaises(AIDesignerError): empty.craft_external_watchface_prompt("x",self.KEY)
        bad=self.make_designer(lambda request: httpx.Response(403,json={"error":{"message":f"Denied {self.KEY}"}}))
        with self.assertRaises(AIDesignerError) as caught: bad.craft_external_watchface_prompt("x",self.KEY)
        self.assertNotIn(self.KEY,str(caught.exception))


class StudioWiringTests(unittest.TestCase):
    def test_prompt_action_and_import_wiring_exist(self):
        source = Path(__file__).parents[1] / "watchgui" / "views" / "studio.py"
        text = source.read_text(encoding="utf8")
        for phrase in ("craft_external_watchface_prompt", "Craft Watchface Prompt", "self._crafted_prompt_box.set_visible(False)", "AI prompt ready & copied to clipboard!", "Copy Prompt", "Paste JSON", "Import .json…", "self._on_paste_json_clicked", "self._on_import_clicked"):
            self.assertIn(phrase, text)


if __name__ == "__main__":
    unittest.main()

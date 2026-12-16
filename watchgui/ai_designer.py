"""Offline-testable Gemini helpers and English prompts for watchface design."""

from __future__ import annotations

import json
import re
import base64
import binascii
from typing import Any, Callable

import httpx
from watchface.blueprint import BLUEPRINT_SCHEMA_DOC, ROLES, WatchfaceBlueprint, validate_blueprint

DEFAULT_BLUEPRINT_MODEL = "gemini-3.5-flash-lite"
AVAILABLE_BLUEPRINT_MODELS = ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-flash-latest", "gemini-pro-latest")
DEFAULT_IMAGE_MODEL = "gemini-3.1-flash-image"
AVAILABLE_IMAGE_MODELS = ("gemini-3.1-flash-image", "gemini-3.1-flash-lite-image", "gemini-3-pro-image", "gemini-nano-banana-3", "gemini-2.5-flash-image")
_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_MODELS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
_DIGIT_WIDTH_RULE = "CRITICAL: w is ALWAYS the width of ONE SINGLE DIGIT (10..22 px for small metrics like battery/steps/heart_rate/day/month; 34..52 px for big hour/minute digits) — NEVER the total width of the whole field! Example: battery w=14 (expanded 3*14=42px), steps w=14 (expanded 5*14=70px), day/month w=12 (expanded 2*12=24px)."


class AIDesignerError(RuntimeError):
    """A sanitized error from generation, parsing, or blueprint validation."""


def _google_error_reason(response: httpx.Response, api_key: str) -> str:
    try:
        error = response.json().get("error", {})
        if not isinstance(error, dict):
            return ""
        reason = error.get("status") or error.get("message") or ""
        if not isinstance(reason, str):
            return ""
        reason = reason.replace(api_key, "[redacted]") if api_key else reason
        return " ".join(reason.split())[:180]
    except (ValueError, TypeError):
        return ""


def build_web_blueprint_prompt(user_idea: str, *, current_blueprint: dict | None = None, locale: str = "pt") -> str:
    task = "Refine the supplied current_blueprint according to the new idea." if current_blueprint is not None else "Create a new watchface blueprint."
    refine = "\nCurrent blueprint JSON:\n" + json.dumps(current_blueprint, ensure_ascii=False, indent=2) if current_blueprint is not None else ""
    return f"""You are designing a production-ready WearPro c63C2 smartwatch face. {task}
Canvas is exactly 240x284 pixels (portrait). Return ONLY one raw valid JSON object, without Markdown fences or commentary.
Use the actual WatchfaceBlueprint schema below. Set schema_version to 1; include background, shapes, and widgets. Widget role must be one of: {", ".join(ROLES)}. Use locale \"{locale}\" on weekday widgets.
{BLUEPRINT_SCHEMA_DOC}
Exact schema example (all keys and values follow WatchfaceBlueprint.from_dict):
{{"schema_version":1,"name":"Night Grid","description":"","background":{{"type":"grid","color_top":"#050A12","color_bottom":"#050A12","grid_color":"#10202A","grid_step":16,"image_path":null,"image_darken":0.45,"brackets_color":"#0096A8"}},"shapes":[{{"kind":"rounded_rect","x0":12,"y0":18,"x1":228,"y1":70,"color":"#00E5FF","fill":"#08131B","border":"#00E5FF","width":1,"radius":6,"chamfer":8,"text":"","font_size":10,"font_weight":"bold","icon_name":"","segments":10,"lit_segments":0}}],"widgets":[{{"role":"hour_tens","x":55,"y":104,"w":28,"h":42,"font_size":34,"font_weight":"bold","color":"#F4F8FF","outline_color":null,"fill_color":null,"colon_style":"square","locale":"{locale}"}}]}}
Coordinates and sizes are integers in pixels. Use at most 14 widgets. Every widget must fit inside the 240x284 canvas and widgets must have zero bounding-box overlap. Reserve space for live data. {_DIGIT_WIDTH_RULE} Digit width multipliers: day and month each require 2*w; battery and heart_rate each require 3*w; steps requires 5*w. Check full expanded bounds. Keep the design legible on a 240x284 AMOLED display.
User idea: {user_idea.strip()}{refine}"""


def build_web_image_prompt(user_idea: str, *, widget_boxes: list[tuple[str, int, int, int, int]] | None = None) -> str:
    safe = []
    for name, x, y, w, h in widget_boxes or []:
        safe.append(f"{name}: x={max(0, int(x)-5)}, y={max(0, int(y)-5)}, width={int(w)+10}, height={int(h)+10} pixels")
    zones = "\n".join(f"- Keep this area dark and visually quiet for sharp live digits: {box}" for box in safe) or "- Keep the central and lower areas uncluttered with broad dark negative space for live watch data."
    return f"""Create a premium background artwork for a 240x284 portrait AMOLED smartwatch display (aspect ratio 240x284, approximately 6:7). This is artwork only, edge-to-edge, with a pure #000000 outer 8px bezel fade. Preserve these exact dark negative-space safe zones so live digits remain razor-sharp:
{zones}
Idea: {user_idea.strip()}
NO text, NO numbers, NO clock hands, NO watch bezel frame, NO UI elements. High contrast, restrained detail, suitable for an always-on smartwatch background."""


def extract_json_object(text: str) -> dict:
    value = text.strip()
    match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", value, flags=re.IGNORECASE | re.DOTALL)
    if match:
        value = match.group(1).strip()
    try:
        result = json.loads(value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise AIDesignerError("Gemini response was not valid JSON") from None
    if not isinstance(result, dict):
        raise AIDesignerError("Gemini response must be a JSON object")
    return result


def _fallback_validate(bp: dict) -> list[str]:
    widgets = bp.get("widgets") if isinstance(bp, dict) else None
    if isinstance(bp, dict) and ("schema_version" in bp or isinstance(widgets, list) and any(isinstance(item, dict) and "role" in item for item in widgets)):
        try:
            return validate_blueprint(WatchfaceBlueprint.from_dict(bp))
        except Exception:
            return ["Blueprint validation failed"]
    if not isinstance(bp, dict):
        return ["Blueprint must be an object"]
    errors = []
    widgets = bp.get("widgets")
    if bp.get("width") != 240 or bp.get("height") != 284:
        errors.append("canvas width and height must be 240 and 284")
    if not isinstance(widgets, list) or len(widgets) > 14:
        return errors + ["widgets must be a list with at most 14 entries"]
    expanded = []
    factors = {"date_day": 2, "date_month": 2, "battery": 3, "heart_rate": 3, "steps": 5}
    for i, item in enumerate(widgets):
        try:
            x, y, w, h = (int(item[k]) for k in ("x", "y", "w", "h"))
            w *= factors.get(item.get("type"), 1)
        except (TypeError, KeyError, ValueError):
            errors.append(f"widget {i} requires integer x, y, w, h")
            continue
        if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > 240 or y + h > 284:
            errors.append(f"widget {i} lies outside canvas or has non-positive size")
        for ox, oy, ow, oh, j in expanded:
            if x < ox + ow and ox < x + w and y < oy + oh and oy < y + h:
                errors.append(f"widgets {j} and {i} overlap")
        expanded.append((x, y, w, h, i))
    return errors


class GeminiWatchfaceDesigner:
    def __init__(self, *, client: httpx.Client | None = None, timeout: float = 30.0):
        self._client = client
        self._timeout = timeout

    def _post(self, model: str, api_key: str, contents: list[dict], *, generation_config: dict | None = None):
        payload: dict[str, Any] = {"contents": contents}
        if generation_config:
            payload["generationConfig"] = generation_config
        client = self._client or httpx.Client(timeout=self._timeout)
        own_client = self._client is None
        try:
            response = client.post(_ENDPOINT.format(model=model), headers={"X-Goog-Api-Key": api_key, "Content-Type": "application/json"}, json=payload)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            reason = _google_error_reason(exc.response, api_key)
            suffix = f": {reason}" if reason else ""
            raise AIDesignerError(f"Gemini request failed (HTTP {exc.response.status_code}{suffix})") from None
        except (httpx.HTTPError, ValueError):
            raise AIDesignerError("Gemini request failed") from None
        except Exception:
            # Custom transports and platform TLS/proxy layers can raise
            # exceptions outside httpx's hierarchy, sometimes echoing request
            # headers. Never let those details (including the API key) reach
            # the UI or an exception traceback.
            raise AIDesignerError("Gemini request failed") from None
        finally:
            if own_client:
                client.close()

    @staticmethod
    def _text(response: dict) -> str:
        try:
            return "".join(p.get("text", "") for p in response["candidates"][0]["content"]["parts"] if isinstance(p.get("text"), str))
        except (KeyError, IndexError, TypeError):
            raise AIDesignerError("Gemini returned no text content") from None

    def test_api_key(self, api_key: str, model: str | None = None) -> tuple[bool, str]:
        del model  # Key validity is independent of the selected generation model.
        client = self._client or httpx.Client(timeout=self._timeout)
        own_client = self._client is None
        try:
            response = client.get(_MODELS_ENDPOINT, headers={"X-Goog-Api-Key": api_key})
            response.raise_for_status()
            return True, "API key is valid"
        except httpx.HTTPStatusError as exc:
            reason = _google_error_reason(exc.response, api_key)
            suffix = f": {reason}" if reason else ""
            return False, f"Gemini request failed (HTTP {exc.response.status_code}{suffix})"
        except AIDesignerError as exc:
            return False, str(exc)
        except Exception:
            return False, "Gemini request failed"
        finally:
            if own_client:
                client.close()

    def _validated(self, initial: dict, api_key: str, model: str, validator: Callable[[dict], list[str]] | None) -> dict:
        check = validator or _fallback_validate
        try:
            errors = check(initial)
        except Exception:
            raise AIDesignerError("Blueprint validation failed") from None
        if not errors:
            return initial
        safe_errors = [str(error).replace(api_key, "[redacted]") if api_key else str(error) for error in errors]
        repair_prompt = "Repair this WatchfaceBlueprint JSON. Return only the corrected raw JSON. " + _DIGIT_WIDTH_RULE + " Validation errors:\n" + "\n".join(safe_errors) + "\nInvalid JSON:\n" + json.dumps(initial, ensure_ascii=False)
        repaired = extract_json_object(self._text(self._post(model, api_key, [{"role": "user", "parts": [{"text": repair_prompt}]}], generation_config={"responseMimeType": "application/json"})))
        try:
            errors = check(repaired)
        except Exception:
            raise AIDesignerError("Blueprint validation failed after repair") from None
        if errors:
            safe_errors = [str(error).replace(api_key, "[redacted]") if api_key else str(error) for error in errors]
            raise AIDesignerError("Gemini blueprint failed validation after repair: " + "; ".join(safe_errors))
        return repaired

    def generate_blueprint(self, user_idea: str, api_key: str, *, model: str = DEFAULT_BLUEPRINT_MODEL, validator=None, locale: str = "pt") -> dict:
        prompt = build_web_blueprint_prompt(user_idea, locale=locale)
        response = self._post(model, api_key, [{"role": "user", "parts": [{"text": prompt}]}], generation_config={"responseMimeType": "application/json"})
        return self._validated(extract_json_object(self._text(response)), api_key, model, validator)

    def refine_blueprint(self, current_blueprint: dict, instruction: str, api_key: str, *, model: str = DEFAULT_BLUEPRINT_MODEL, validator=None) -> dict:
        prompt = build_web_blueprint_prompt(instruction, current_blueprint=current_blueprint)
        response = self._post(model, api_key, [{"role": "user", "parts": [{"text": prompt}]}], generation_config={"responseMimeType": "application/json"})
        return self._validated(extract_json_object(self._text(response)), api_key, model, validator)

    def generate_background_image(self, user_idea: str, api_key: str, *, widget_boxes=None, model: str = DEFAULT_IMAGE_MODEL) -> tuple[bytes, str]:
        prompt = build_web_image_prompt(user_idea, widget_boxes=widget_boxes)
        response = self._post(model, api_key, [{"role": "user", "parts": [{"text": prompt}]}])
        try:
            parts = response["candidates"][0]["content"]["parts"]
            for part in parts:
                data = part.get("inlineData", part.get("inline_data"))
                if data:
                    raw = base64.b64decode(data["data"], validate=True)
                    mime = data.get("mimeType", data.get("mime_type", "image/png"))
                    if not raw:
                        break
                    return raw, mime
        except (KeyError, IndexError, TypeError, binascii.Error, ValueError):
            pass
        raise AIDesignerError("Gemini returned no valid image data")

    def craft_external_image_prompt(
        self,
        user_idea: str,
        api_key: str,
        *,
        widget_boxes: list[tuple[str, int, int, int, int]] | None = None,
        model: str = DEFAULT_BLUEPRINT_MODEL,
    ) -> str:
        """Ask Gemini to turn a rough idea into a tailored external image prompt."""
        geometry = build_web_image_prompt(user_idea, widget_boxes=widget_boxes)
        meta_prompt = f"""You are an expert AI art prompt engineer. Turn the user's rough idea below (which may be in Portuguese, English, or short keywords) into ONE rich, vivid, copy-paste-ready English image-generation prompt for Gemini Web / Nano Banana, Midjourney, ChatGPT/DALL-E, or Flux.
The artwork is for an exact 240×284 portrait AMOLED smartwatch background (aspect ratio 240:284, approximately 6:7). It must include a pure #000000 fade across the outer 8 pixels and preserve the exact dark negative-space safe zones listed below so live watch digits remain razor-sharp. The image must contain no text, numbers, clock hands, watch bezels, or UI overlays.
Output ONLY the final prompt text, with no Markdown fences, introduction, or outro.

Design constraints and rough idea:
{geometry}"""
        response = self._post(model, api_key, [{"role": "user", "parts": [{"text": meta_prompt}]}])
        result = self._text(response).strip()
        fenced = re.fullmatch(r"```(?:\w+)?\s*(.*?)\s*```", result, flags=re.IGNORECASE | re.DOTALL)
        if fenced:
            result = fenced.group(1).strip()
        if not result:
            raise AIDesignerError("Gemini returned an empty image prompt")
        return result

    def craft_external_watchface_prompt(
        self, user_idea: str, api_key: str, *, current_blueprint: dict | None = None,
        locale: str = "pt", model: str = DEFAULT_BLUEPRINT_MODEL,
    ) -> str:
        example = build_web_blueprint_prompt("example", locale=locale).split("Exact schema example (all keys and values follow WatchfaceBlueprint.from_dict):\n", 1)[1].split("\nCoordinates", 1)[0]
        context = "\nCurrent blueprint to refine:\n" + json.dumps(current_blueprint, ensure_ascii=False) if current_blueprint is not None else ""
        meta_prompt = f"""Act as an expert smartwatch UI architect and prompt engineer. Expand the user's idea, whether Portuguese or English, into ONE complete, copy-paste-ready English prompt for Claude, ChatGPT, or Gemini Web. That prompt must make the external AI output a single raw valid WatchfaceBlueprint JSON file defining the FULL WearPro c63C2 watchface: background, geometric cards/dividers/frames, palette, typography, and non-overlapping live widgets.
Embed this exact schema description: {BLUEPRINT_SCHEMA_DOC}
Canvas is exactly 240×284. Use at most 14 widgets. The only widget role names are: {", ".join(ROLES)}. {_DIGIT_WIDTH_RULE} Digit width multipliers are month/day=2*w, battery/heart_rate=3*w, steps=5*w. Require zero widget overlap, all expanded bounds within canvas, strict #RRGGBB colors, schema_version 1, and only keys from this example schema:
{example}
Tell the external AI to return ONLY the raw JSON object (or a downloadable .json file), with zero commentary or Markdown fences.
User idea: {user_idea.strip()}{context}"""
        response = self._post(model, api_key, [{"role": "user", "parts": [{"text": meta_prompt}]}])
        result = self._text(response).strip()
        fenced = re.fullmatch(r"```(?:\w+)?\s*(.*?)\s*```", result, flags=re.IGNORECASE | re.DOTALL)
        if fenced:
            result = fenced.group(1).strip()
        if not result:
            raise AIDesignerError("Gemini returned an empty watchface prompt")
        return result

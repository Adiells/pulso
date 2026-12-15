"""Local storage for Gemini credentials and non-secret WatchGUI preferences."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any
from watchgui.ai_designer import DEFAULT_BLUEPRINT_MODEL, DEFAULT_IMAGE_MODEL

_SCHEMA_NAME = "org.testewatch.watchgui.gemini"
_SERVICE = "watchgui"
_ACCOUNT = "gemini-api-key"


class SecretStore:
    """Store the Gemini key in GNOME Keyring, with a permission-restricted fallback."""

    def __init__(self, config_dir: str | os.PathLike[str] | None = None, use_keyring: bool = True):
        self.config_dir = Path(config_dir) if config_dir is not None else Path.home() / ".config" / "watchgui"
        self._use_keyring = bool(use_keyring and config_dir is None)
        self._keyring = None

    @property
    def _secret_path(self) -> Path:
        return self.config_dir / "secrets.json"

    @property
    def _prefs_path(self) -> Path:
        return self.config_dir / "prefs.json"

    def _secret_api(self):
        if not self._use_keyring:
            return None
        if self._keyring is False:
            return None
        if self._keyring is None:
            try:
                import gi
                gi.require_version("Secret", "1")
                from gi.repository import Secret

                schema = Secret.Schema.new(
                    _SCHEMA_NAME,
                    Secret.SchemaFlags.NONE,
                    {"service": Secret.SchemaAttributeType.STRING,
                     "account": Secret.SchemaAttributeType.STRING},
                )
                self._keyring = (Secret, schema)
            except Exception:
                self._keyring = False
        return self._keyring if self._keyring is not False else None

    def _read_secret_file(self) -> str | None:
        try:
            value = json.loads(self._secret_path.read_text(encoding="utf-8")).get("gemini_api_key")
            return value if isinstance(value, str) and value else None
        except FileNotFoundError:
            return None
        except Exception as exc:
            raise RuntimeError("Could not read Gemini credentials") from None

    def get_gemini_api_key(self) -> str | None:
        api = self._secret_api()
        if api is not None:
            Secret, schema = api
            try:
                value = Secret.password_lookup_sync(schema, {"service": _SERVICE, "account": _ACCOUNT}, None)
                if value:
                    return value
            except Exception:
                pass
        return self._read_secret_file()

    def _write_json(self, path: Path, value: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # ``mkdir(mode=...)`` does not tighten an existing directory.  The
        # fallback may contain a credential, so keep its containing directory
        # private even when it predates this version of WatchGUI.
        os.chmod(path.parent, 0o700)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp_name, 0o600)
            os.replace(temp_name, path)
            os.chmod(path, 0o600)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def set_gemini_api_key(self, key: str) -> str:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Gemini API key must not be empty")
        api = self._secret_api()
        if api is not None:
            Secret, schema = api
            try:
                ok = Secret.password_store_sync(schema, {"service": _SERVICE, "account": _ACCOUNT},
                                               Secret.COLLECTION_DEFAULT, "Gemini API key", key, None)
                if ok:
                    return "keyring"
            except Exception:
                pass
        try:
            self._write_json(self._secret_path, {"gemini_api_key": key})
        except Exception:
            raise RuntimeError("Could not store Gemini credentials") from None
        return "file"

    def clear_gemini_api_key(self) -> None:
        api = self._secret_api()
        if api is not None:
            Secret, schema = api
            try:
                Secret.password_clear_sync(schema, {"service": _SERVICE, "account": _ACCOUNT}, None)
            except Exception:
                pass
        try:
            self._secret_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            raise RuntimeError("Could not clear Gemini credentials") from None

    def has_gemini_api_key(self) -> bool:
        return self.get_gemini_api_key() is not None

    def get_preferences(self) -> dict[str, Any]:
        defaults: dict[str, Any] = {"blueprint_model": DEFAULT_BLUEPRINT_MODEL, "image_model": DEFAULT_IMAGE_MODEL, "poll_interval_s": 5}
        try:
            stored = json.loads(self._prefs_path.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                defaults.update({k: v for k, v in stored.items() if k in defaults})
        except FileNotFoundError:
            pass
        except Exception:
            raise RuntimeError("Could not read WatchGUI preferences") from None
        return defaults

    def set_preferences(self, prefs: dict[str, Any]) -> None:
        allowed = {"blueprint_model", "image_model", "poll_interval_s"}
        value = {k: v for k, v in prefs.items() if k in allowed}
        try:
            self._write_json(self._prefs_path, value)
        except Exception:
            raise RuntimeError("Could not store WatchGUI preferences") from None

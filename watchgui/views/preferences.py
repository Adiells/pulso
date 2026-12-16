"""Pulso preferences: Gemini API key (keyring-backed) and AI model selection.

The dialog is an :class:`Adw.PreferencesDialog` (Libadwaita >= 1.5) and falls
back to :class:`Adw.PreferencesWindow` on older Libadwaita builds.

Security notes:

* The API key is only ever held inside the :class:`Adw.PasswordEntryRow` while
  the user types it. It is never logged, printed, echoed into a status label
  or pre-filled from storage; persisted keys are shown as "saved" only.
* All keyring / network work (``SecretStore`` reads, ``test_api_key``) runs in
  short-lived daemon threads and results are marshalled back with
  ``GLib.idle_add``.
"""

from __future__ import annotations

import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from watchgui.ai_designer import (
    AVAILABLE_BLUEPRINT_MODELS,
    AVAILABLE_IMAGE_MODELS,
    DEFAULT_BLUEPRINT_MODEL,
    DEFAULT_IMAGE_MODEL,
    GeminiWatchfaceDesigner,
)
from watchgui.secrets_store import SecretStore

__all__ = [
    "PreferencesDialog",
    "describe_secret_backend",
    "present_preferences",
    "redact_secret",
]

#: ``Adw.PreferencesDialog`` on Libadwaita >= 1.5, else the legacy window.
_PrefsBase = getattr(Adw, "PreferencesDialog", Adw.PreferencesWindow)
_IS_DIALOG = hasattr(Adw, "PreferencesDialog")


def redact_secret(text: str, secret: str | None) -> str:
    """Return ``text`` with every occurrence of ``secret`` masked."""
    if secret:
        text = text.replace(secret, "[redacted]")
    return text


def describe_secret_backend(store: SecretStore) -> str:
    """Human-readable storage backend (``"GNOME Keyring"`` or local file).

    Blocking (may import libsecret typelibs): call from a worker thread.
    """
    probe = getattr(store, "_secret_api", None)
    try:
        if callable(probe) and probe() is not None:
            return "GNOME Keyring (libsecret)"
    except Exception:  # noqa: BLE001 - purely informational
        pass
    return f"Local file ({store.config_dir}/secrets.json, mode 0600)"


class PreferencesDialog(_PrefsBase):  # type: ignore[misc, valid-type]
    """Gemini API key + model preferences for Pulso."""

    def __init__(
        self,
        store: SecretStore | None = None,
        *,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._store = store if store is not None else SecretStore()
        self._on_changed = on_changed
        self._busy = False
        self._loading_prefs = True
        self._alive = True

        self.set_title("Preferences")
        if _IS_DIALOG:
            self.set_search_enabled(False)
        else:  # pragma: no cover - legacy Libadwaita path
            self.set_modal(True)
            self.set_default_size(560, 640)
            self.set_search_enabled(False)

        page = Adw.PreferencesPage()
        page.set_title("Gemini")
        page.set_icon_name("applications-science-symbolic")
        page.add(self._build_key_group())
        page.add(self._build_models_group())
        self.add(page)

        self._load_prefs_into_rows()
        self._loading_prefs = False
        self._refresh_key_status()

        self.connect("closed" if _IS_DIALOG else "close-request", self._on_closed)

    # -- construction --------------------------------------------------------

    def _build_key_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Gemini API Key")
        group.set_description(
            "Used for in-app layout and wallpaper generation. "
            "Create a key at aistudio.google.com/apikey."
        )

        self._key_row = Adw.PasswordEntryRow()
        self._key_row.set_title("API key")
        self._key_row.connect("changed", self._on_key_text_changed)
        self._key_row.connect("entry-activated", self._on_save_clicked)
        group.add(self._key_row)

        self._status_row = Adw.ActionRow()
        self._status_row.set_use_markup(False)
        self._status_row.set_title("Status")
        self._status_row.set_subtitle("Checking…")
        self._status_row.set_subtitle_lines(2)
        self._status_pill_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._status_pill_box.set_halign(Gtk.Align.END)
        self._status_pill_box.set_valign(Gtk.Align.CENTER)
        self._status_pill_box.add_css_class("status-pill-off")
        self._status_pill = Gtk.Label(label="…")
        self._status_pill.set_halign(Gtk.Align.CENTER)
        self._status_pill.set_valign(Gtk.Align.CENTER)
        self._status_pill_box.append(self._status_pill)
        self._status_row.add_suffix(self._status_pill_box)
        group.add(self._status_row)

        self._backend_row = Adw.ActionRow()
        self._backend_row.set_use_markup(False)
        self._backend_row.set_title("Storage backend")
        self._backend_row.set_subtitle("Detecting…")
        self._backend_row.set_subtitle_lines(2)
        group.add(self._backend_row)

        buttons = Gtk.FlowBox()
        buttons.set_selection_mode(Gtk.SelectionMode.NONE)
        buttons.set_min_children_per_line(1)
        buttons.set_max_children_per_line(3)
        buttons.set_homogeneous(True)
        buttons.set_column_spacing(8)
        buttons.set_row_spacing(8)
        buttons.set_margin_top(6)
        buttons.set_activate_on_single_click(False)

        self._save_btn = Gtk.Button(label="Save")
        self._save_btn.add_css_class("suggested-action")
        self._save_btn.set_sensitive(False)
        self._save_btn.connect("clicked", self._on_save_clicked)
        buttons.append(self._save_btn)

        self._test_btn = Gtk.Button(label="Test Key")
        self._test_btn.connect("clicked", self._on_test_clicked)
        buttons.append(self._test_btn)

        self._clear_btn = Gtk.Button(label="Clear Key")
        self._clear_btn.add_css_class("destructive-action")
        self._clear_btn.connect("clicked", self._on_clear_clicked)
        buttons.append(self._clear_btn)

        child = buttons.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()

        group.add(buttons)
        return group

    def _build_models_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Models")
        group.set_description("Blueprint JSON and wallpaper generation models")

        self._bp_model_row = Adw.ComboRow()
        self._bp_model_row.set_title("Layout (Blueprint JSON) model")
        self._bp_model_row.set_model(Gtk.StringList.new(list(AVAILABLE_BLUEPRINT_MODELS)))
        self._bp_model_row.connect("notify::selected", self._on_model_changed)
        group.add(self._bp_model_row)

        self._img_model_row = Adw.ComboRow()
        self._img_model_row.set_title("Wallpaper (image) model")
        self._img_model_row.set_model(Gtk.StringList.new(list(AVAILABLE_IMAGE_MODELS)))
        self._img_model_row.connect("notify::selected", self._on_model_changed)
        group.add(self._img_model_row)
        return group

    # -- helpers -------------------------------------------------------------

    def _toast(self, message: str) -> None:
        if not self._alive or not message:
            return
        self.add_toast(Adw.Toast.new(message))

    def _notify_changed(self) -> None:
        if self._on_changed is not None:
            self._on_changed()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._test_btn.set_sensitive(not busy)
        self._clear_btn.set_sensitive(not busy)
        self._save_btn.set_sensitive(not busy and bool(self._key_row.get_text().strip()))

    def _run_async(self, work: Callable[[], Any], done: Callable[[Any, Exception | None], None]) -> None:
        """Run ``work`` in a daemon thread; call ``done`` on the GTK main thread."""

        def _target() -> None:
            try:
                result, error = work(), None
            except Exception as exc:  # noqa: BLE001
                result, error = None, exc

            def _deliver() -> bool:
                if self._alive:
                    done(result, error)
                return False

            GLib.idle_add(_deliver)

        threading.Thread(target=_target, name="pulso-prefs", daemon=True).start()

    def _set_status(self, label: str, subtitle: str, css: str) -> None:
        self._status_pill.set_label(label)
        for cls in ("status-pill-ok", "status-pill-warn", "status-pill-off"):
            self._status_pill_box.remove_css_class(cls)
        self._status_pill_box.add_css_class(css)
        self._status_row.set_subtitle(subtitle)
        self._status_row.set_tooltip_text(subtitle)

    # -- key status ----------------------------------------------------------

    def _refresh_key_status(self) -> None:
        store = self._store

        def _work() -> tuple[bool, str]:
            return store.has_gemini_api_key(), describe_secret_backend(store)

        def _done(result: tuple[bool, str] | None, error: Exception | None) -> None:
            if error is not None or result is None:
                self._set_status("Unknown", "Could not read stored credentials", "status-pill-warn")
                self._backend_row.set_subtitle("Unavailable")
                return
            has_key, backend = result
            if has_key:
                self._set_status("Key saved", "A Gemini API key is stored (hidden)", "status-pill-ok")
            else:
                self._set_status("No key", "Paste a key above and press Save", "status-pill-off")
            self._backend_row.set_subtitle(backend)
            self._backend_row.set_tooltip_text(backend)

        self._run_async(_work, _done)

    def _on_key_text_changed(self, _row: Any) -> None:
        self._save_btn.set_sensitive(not self._busy and bool(self._key_row.get_text().strip()))

    # -- actions -------------------------------------------------------------

    def _on_save_clicked(self, _widget: Any) -> None:
        key = self._key_row.get_text().strip()
        if not key or self._busy:
            return
        store = self._store
        self._set_busy(True)

        def _work() -> str:
            return store.set_gemini_api_key(key)

        def _done(backend: str | None, error: Exception | None) -> None:
            self._set_busy(False)
            if error is not None:
                self._toast(redact_secret(f"Could not save key: {error}", key))
                return
            self._key_row.set_text("")
            where = "GNOME Keyring" if backend == "keyring" else "local file (0600)"
            self._toast(f"Gemini API key saved to {where}")
            self._refresh_key_status()
            self._notify_changed()

        self._run_async(_work, _done)

    def _on_test_clicked(self, _btn: Gtk.Button) -> None:
        typed = self._key_row.get_text().strip()
        if self._busy:
            return
        store = self._store
        model = self._selected(self._bp_model_row, AVAILABLE_BLUEPRINT_MODELS, DEFAULT_BLUEPRINT_MODEL)
        self._set_busy(True)
        self._set_status("Testing…", "Contacting Gemini…", "status-pill-warn")

        def _work() -> tuple[bool, str]:
            key = typed or store.get_gemini_api_key()
            if not key:
                return False, "No API key to test — enter one first"
            ok, message = GeminiWatchfaceDesigner().test_api_key(key, model=model)
            return ok, redact_secret(str(message), key)

        def _done(result: tuple[bool, str] | None, error: Exception | None) -> None:
            self._set_busy(False)
            if error is not None or result is None:
                self._set_status("Error", "Key test failed unexpectedly", "status-pill-warn")
                self._toast("Key test failed")
                return
            ok, message = result
            if ok:
                self._set_status("Valid", message, "status-pill-ok")
            else:
                self._set_status("Invalid", message, "status-pill-warn")
            self._toast(message)

        self._run_async(_work, _done)

    def _on_clear_clicked(self, _btn: Gtk.Button) -> None:
        if self._busy:
            return
        store = self._store
        self._set_busy(True)

        def _done(_res: Any, error: Exception | None) -> None:
            self._set_busy(False)
            if error is not None:
                self._toast(f"Could not clear key: {error}")
                return
            self._key_row.set_text("")
            self._toast("Gemini API key cleared")
            self._refresh_key_status()
            self._notify_changed()

        self._run_async(store.clear_gemini_api_key, _done)

    # -- model preferences ---------------------------------------------------

    @staticmethod
    def _selected(row: Adw.ComboRow, options: tuple[str, ...], default: str) -> str:
        idx = int(row.get_selected())
        return options[idx] if 0 <= idx < len(options) else default

    @staticmethod
    def _index_of(options: tuple[str, ...], value: Any, default: str) -> int:
        target = value if value in options else default
        return options.index(target)

    def _load_prefs_into_rows(self) -> None:
        try:
            prefs = self._store.get_preferences()
        except RuntimeError:
            prefs = {}
        self._bp_model_row.set_selected(
            self._index_of(AVAILABLE_BLUEPRINT_MODELS, prefs.get("blueprint_model"), DEFAULT_BLUEPRINT_MODEL)
        )
        self._img_model_row.set_selected(
            self._index_of(AVAILABLE_IMAGE_MODELS, prefs.get("image_model"), DEFAULT_IMAGE_MODEL)
        )

    def _on_model_changed(self, *_args: Any) -> None:
        if self._loading_prefs:
            return
        try:
            prefs = dict(self._store.get_preferences())
        except RuntimeError:
            prefs = {}
        prefs["blueprint_model"] = self._selected(
            self._bp_model_row, AVAILABLE_BLUEPRINT_MODELS, DEFAULT_BLUEPRINT_MODEL
        )
        prefs["image_model"] = self._selected(
            self._img_model_row, AVAILABLE_IMAGE_MODELS, DEFAULT_IMAGE_MODEL
        )
        try:
            self._store.set_preferences(prefs)
        except RuntimeError as exc:
            self._toast(str(exc))
            return
        self._notify_changed()

    # -- lifecycle -----------------------------------------------------------

    def _on_closed(self, *_args: Any) -> bool:
        self._alive = False
        self._key_row.set_text("")
        return False


def present_preferences(
    parent: Gtk.Widget | None,
    store: SecretStore | None = None,
    *,
    on_changed: Callable[[], None] | None = None,
) -> PreferencesDialog:
    """Create and present the preferences dialog (window on legacy Adwaita)."""
    dialog = PreferencesDialog(store, on_changed=on_changed)
    if _IS_DIALOG:
        dialog.present(parent)
    else:  # pragma: no cover - legacy Libadwaita path
        root = parent.get_root() if parent is not None else None
        if isinstance(root, Gtk.Window):
            dialog.set_transient_for(root)
        dialog.present()
    return dialog

"""Pulso: native GTK4 + Libadwaita desktop companion for WearPro ``c63C2`` (``watchgui``)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from watchgui.client import WatchdClient
from watchgui.dfu_worker import DFUWorker
from watchgui.secrets_store import SecretStore
from watchgui.studio_model import WatchfaceStudioModel
from watchgui.views import DashboardView, StudioView, ToolsView
from watchgui.views.preferences import present_preferences

__all__ = [
    "APP_ID",
    "APP_NAME",
    "VALID_TABS",
    "WatchCtlApp",
    "WatchCtlWindow",
    "main",
]

APP_ID = "io.github.teste_watch.watchgui"
APP_NAME = "Pulso"
VALID_TABS: tuple[str, ...] = ("dashboard", "studio", "tools")
_STYLE_CSS_PATH = Path(__file__).resolve().parent / "style.css"
_POLL_INTERVAL_SECONDS = 2


def _load_css_once() -> None:
    """Attach ``watchgui/style.css`` to the default GDK display when available."""
    display = Gdk.Display.get_default()
    if display is None or not _STYLE_CSS_PATH.is_file():
        return
    provider = Gtk.CssProvider()
    provider.load_from_path(str(_STYLE_CSS_PATH))
    Gtk.StyleContext.add_provider_for_display(
        display,
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )


class WatchCtlWindow(Adw.ApplicationWindow):
    """Primary Libadwaita window hosting Dashboard, Watchface Studio, and Tools."""

    def __init__(
        self,
        application: Adw.Application,
        *,
        initial_tab: str = "dashboard",
        client: WatchdClient | None = None,
        studio_model: WatchfaceStudioModel | None = None,
        dfu_worker: DFUWorker | None = None,
        secret_store: SecretStore | None = None,
    ) -> None:
        super().__init__(application=application)
        self.set_title(APP_NAME)
        self.set_default_size(1100, 780)

        self.secret_store = secret_store if secret_store is not None else SecretStore()
        self.client = client if client is not None else WatchdClient()
        self.studio_model = (
            studio_model if studio_model is not None else WatchfaceStudioModel()
        )
        self.dfu_worker = (
            dfu_worker if dfu_worker is not None else DFUWorker(client=self.client)
        )

        self._poll_source_id: int | None = None
        self._poll_in_flight = False
        self._closed = False

        # ToolbarView + HeaderBar + ViewSwitcher + ToastOverlay + ViewStack
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        self._view_stack = Adw.ViewStack()

        wordmark = Gtk.Label(label=APP_NAME)
        wordmark.add_css_class("pulso-wordmark")
        header.pack_start(wordmark)

        prefs_btn = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
        prefs_btn.set_tooltip_text("Preferences (Ctrl+,)")
        prefs_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Preferences"])
        prefs_btn.connect("clicked", lambda _b: self.open_preferences())
        header.pack_end(prefs_btn)

        self._view_switcher = Adw.ViewSwitcher()
        self._view_switcher.set_stack(self._view_stack)
        self._view_switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(self._view_switcher)
        toolbar_view.add_top_bar(header)

        self._toast_overlay = Adw.ToastOverlay()
        self._toast_overlay.set_child(self._view_stack)
        toolbar_view.set_content(self._toast_overlay)

        # Views
        self.dashboard_view = DashboardView(
            self.client,
            on_toast=self.show_toast,
            on_notify_sent=self._on_notification_sent,
            on_refresh=self.poll_status_now,
        )
        self.studio_view = StudioView(
            self.studio_model,
            self.dfu_worker,
            self.client,
            on_toast=self.show_toast,
            secret_store=self.secret_store,
        )
        self.tools_view = ToolsView(
            self.client,
            on_toast=self.show_toast,
        )

        self._view_stack.add_titled_with_icon(
            self.dashboard_view,
            "dashboard",
            "Dashboard",
            "computer-symbolic",
        )
        self._view_stack.add_titled_with_icon(
            self.studio_view,
            "studio",
            "Studio",
            "applications-graphics-symbolic",
        )
        self._view_stack.add_titled_with_icon(
            self.tools_view,
            "tools",
            "Tools",
            "preferences-system-symbolic",
        )

        self.select_tab(initial_tab)
        self.set_content(toolbar_view)

        self.connect("close-request", self._on_close_request)

        # Start non-blocking 2-second status polling + immediate initial fetch
        self._poll_source_id = GLib.timeout_add_seconds(
            _POLL_INTERVAL_SECONDS,
            self._on_poll_timer,
        )
        GLib.idle_add(self._poll_initial_once)

    # -- Navigation & notifications -----------------------------------------

    def select_tab(self, tab: str) -> None:
        """Switch the active ``Adw.ViewStack`` page if ``tab`` is valid."""
        target = tab.strip().lower()
        if target in VALID_TABS:
            self._view_stack.set_visible_child_name(target)

    def open_preferences(self) -> None:
        """Present the Pulso preferences dialog (Gemini key + models)."""
        present_preferences(
            self,
            self.secret_store,
            on_changed=self.studio_view.refresh_ai_state,
        )

    def show_toast(self, message: str) -> None:
        """Present a transient Libadwaita toast message."""
        if self._closed or not message:
            return
        toast = Adw.Toast.new(message)
        toast.set_timeout(3)
        self._toast_overlay.add_toast(toast)

    def _on_notification_sent(self, record: dict[str, Any]) -> None:
        self.tools_view.add_notification_record(record)

    # -- Periodic status polling --------------------------------------------

    def _poll_initial_once(self) -> bool:
        if not self._closed:
            self.poll_status_now()
        return False

    def _on_poll_timer(self) -> bool:
        if self._closed:
            self._poll_source_id = None
            return False
        self.poll_status_now()
        return True

    def poll_status_now(self) -> None:
        """Request one asynchronous status poll unless DFU or a poll is active."""
        if self._closed or self._poll_in_flight:
            return
        # Skip polling while DFU is running so we never fight watchd pause.
        if self.dfu_worker.is_running:
            return
        self._poll_in_flight = True
        self.client.get_status(self._on_status_polled)

    def _on_status_polled(
        self, result: dict[str, Any] | None, error: Exception | None
    ) -> None:
        self._poll_in_flight = False
        if self._closed:
            return
        if error is not None:
            self.dashboard_view.update_status(
                {
                    "connected": False,
                    "paused": False,
                    "_offline": True,
                    "last_error": str(error),
                }
            )
            return
        if result is not None:
            self.dashboard_view.update_status(result)

    # -- Clean shutdown ------------------------------------------------------

    def _on_close_request(self, _window: Gtk.Window) -> bool:
        self.cleanup()
        return False

    def cleanup(self) -> None:
        """Remove GLib timer sources and shut down background executors."""
        if self._closed:
            return
        self._closed = True
        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = None
        self.dashboard_view.shutdown()
        self.studio_view.shutdown()
        self.tools_view.shutdown()
        self.client.shutdown(wait=False)


class WatchCtlApp(Adw.Application):
    """Libadwaita application entrypoint supporting ``--tab dashboard|studio|tools``."""

    def __init__(self, *, initial_tab: str = "dashboard") -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self._initial_tab = initial_tab if initial_tab in VALID_TABS else "dashboard"
        self._window: WatchCtlWindow | None = None
        self._css_loaded = False

        self.add_main_option(
            "tab",
            ord("t"),
            GLib.OptionFlags.NONE,
            GLib.OptionArg.STRING,
            "Initial tab to display (dashboard, studio, tools)",
            "TAB",
        )

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        GLib.set_application_name(APP_NAME)
        Gtk.Window.set_default_icon_name("watchgui")
        prefs_action = Gio.SimpleAction.new("preferences", None)
        prefs_action.connect("activate", self._on_preferences_action)
        self.add_action(prefs_action)
        self.set_accels_for_action("app.preferences", ["<Control>comma"])
        style_manager = Adw.StyleManager.get_default()
        style_manager.set_color_scheme(Adw.ColorScheme.PREFER_DARK)
        if not self._css_loaded:
            _load_css_once()
            self._css_loaded = True

    def _on_preferences_action(self, _action: Gio.SimpleAction, _param: Any) -> None:
        if self._window is not None:
            self._window.open_preferences()

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        options = command_line.get_options_dict()
        tab_var = options.lookup_value("tab", GLib.VariantType.new("s"))
        if tab_var is not None:
            requested = tab_var.get_string().strip().lower()
            if requested in VALID_TABS:
                self._initial_tab = requested
        self.activate()
        return 0

    def do_activate(self) -> None:
        if self._window is None:
            self._window = WatchCtlWindow(self, initial_tab=self._initial_tab)
        else:
            self._window.select_tab(self._initial_tab)
        self._window.present()

    def do_shutdown(self) -> None:
        if self._window is not None:
            self._window.cleanup()
            self._window = None
        Adw.Application.do_shutdown(self)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="watchgui",
        description="Pulso: native GTK4 + Libadwaita desktop app for WearPro c63C2.",
    )
    parser.add_argument(
        "--tab",
        choices=VALID_TABS,
        default="dashboard",
        help="Initial view tab to display (default: dashboard)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Launch the ``watchgui`` GTK4 + Libadwaita application."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parsed, remaining = _build_arg_parser().parse_known_args(raw_argv)

    app = WatchCtlApp(initial_tab=parsed.tab)
    gtk_argv = [sys.argv[0], "--tab", parsed.tab, *remaining]
    return int(app.run(gtk_argv))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

"""Tools view: notification history, watchd systemd service, and 0x2799 diagnostics."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from watchface.packer import validate_package
from watchgui.client import (
    WatchdClient,
    get_watchd_service_state,
    restart_watchd_service,
)

__all__ = ["ToolsView", "PROBE_OUTPUT_PATH"]

PROBE_OUTPUT_PATH = Path("preview_out/widget_probe_240x284.bin")
_SERVICE_PILL_CLASSES = ("status-pill-ok", "status-pill-warn", "status-pill-off")


class ToolsView(Gtk.ScrolledWindow):
    """Session notification history, systemd ``watchd.service`` controls, and diagnostics."""

    def __init__(
        self,
        client: WatchdClient,
        *,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self._client = client
        self._on_toast = on_toast
        self._executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="watchgui-tools"
        )
        self._destroyed = False
        self._history_records: list[dict[str, Any]] = []

        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.set_vexpand(True)
        self.set_hexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(760)
        clamp.set_tightening_threshold(560)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        root.set_margin_top(18)
        root.set_margin_bottom(24)
        root.set_margin_start(18)
        root.set_margin_end(18)

        root.append(self._build_history_group())
        root.append(self._build_service_group())
        root.append(self._build_diagnostics_group())

        clamp.set_child(root)
        self.set_child(clamp)

        # Refresh live systemd state whenever the Tools tab becomes visible.
        self.connect("map", lambda _w: self.refresh_service_state())

    # -- UI construction -----------------------------------------------------

    def _build_history_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Session Notification History")
        group.set_description("Notifications sent during this session")

        self._clear_history_btn = Gtk.Button(label="Clear")
        self._clear_history_btn.set_valign(Gtk.Align.CENTER)
        self._clear_history_btn.set_sensitive(False)
        self._clear_history_btn.connect("clicked", self._on_clear_history_clicked)
        group.set_header_suffix(self._clear_history_btn)

        self._history_list = Gtk.ListBox()
        self._history_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._history_list.add_css_class("boxed-list")

        self._empty_history_row = Adw.ActionRow()
        self._empty_history_row.set_title("No notifications sent yet")
        self._empty_history_row.set_subtitle(
            "Send a notification from the Dashboard to record it here"
        )
        self._history_list.append(self._empty_history_row)

        group.add(self._history_list)
        return group

    def _build_service_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Systemd Service (watchd.service)")
        group.set_description("Manage the background BLE &amp; Pomodoro user daemon")

        self._service_row = Adw.ActionRow()
        self._service_row.set_use_markup(False)
        self._service_row.set_title("watchd.service")
        self._service_row.set_subtitle("User systemd unit state")
        self._service_row.set_subtitle_lines(2)

        self._service_pill_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._service_pill_box.set_halign(Gtk.Align.END)
        self._service_pill_box.set_valign(Gtk.Align.CENTER)
        self._service_pill_box.add_css_class("status-pill-off")
        self._service_pill = Gtk.Label(label="Checking…")
        self._service_pill.set_halign(Gtk.Align.CENTER)
        self._service_pill.set_valign(Gtk.Align.CENTER)
        self._service_pill_box.append(self._service_pill)
        self._service_row.add_suffix(self._service_pill_box)

        refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_btn.set_valign(Gtk.Align.CENTER)
        refresh_btn.add_css_class("flat")
        refresh_btn.set_tooltip_text("Check watchd.service state")
        refresh_btn.connect("clicked", lambda _b: self.refresh_service_state())
        self._service_row.add_suffix(refresh_btn)

        self._restart_btn = Gtk.Button(label="Restart")
        self._restart_btn.set_tooltip_text("Restart watchd.service user unit")
        self._restart_btn.set_valign(Gtk.Align.CENTER)
        self._restart_btn.connect("clicked", self._on_restart_service_clicked)
        self._service_row.add_suffix(self._restart_btn)

        group.add(self._service_row)
        return group

    def _build_diagnostics_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Diagnostics")
        group.set_description("Offline watchface diagnostic package generators")

        self._probe_row = Adw.ActionRow()
        self._probe_row.set_use_markup(False)
        self._probe_row.set_title("Widget-ID Visual Probe (0x2799)")
        self._probe_row.set_subtitle(
            f"Generate {PROBE_OUTPUT_PATH} to probe WearPro widget IDs safely"
        )
        self._probe_row.set_subtitle_lines(2)

        self._probe_btn = Gtk.Button(label="Build Probe (0x2799)")
        self._probe_btn.set_tooltip_text("Build Widget Probe (0x2799) diagnostic package")
        self._probe_btn.set_valign(Gtk.Align.CENTER)
        self._probe_btn.connect("clicked", self._on_build_probe_clicked)
        self._probe_row.add_suffix(self._probe_btn)

        group.add(self._probe_row)
        return group

    # -- Notification history ------------------------------------------------

    def add_notification_record(self, record: dict[str, Any]) -> None:
        """Prepend a sent notification record with a 1-click Resend action."""
        timestamp = str(record.get("timestamp") or datetime.now().strftime("%H:%M:%S"))
        app_type = int(record.get("app_type", 0x02))
        title = str(record.get("title", ""))
        message = str(record.get("message", ""))

        entry = {
            "timestamp": timestamp,
            "app_type": app_type,
            "title": title,
            "message": message,
        }
        self._history_records.insert(0, entry)

        if self._empty_history_row.get_parent() is not None:
            self._history_list.remove(self._empty_history_row)

        row = Adw.ActionRow()
        row.set_use_markup(False)
        row.set_title(title or "(No title)")
        row.set_title_lines(2)
        subtitle_parts = [timestamp, f"0x{app_type:02X}"]
        if message:
            subtitle_parts.append(message)
        row.set_subtitle(" · ".join(subtitle_parts))
        row.set_subtitle_lines(2)

        resend_btn = Gtk.Button(label="Resend")
        resend_btn.set_valign(Gtk.Align.CENTER)
        resend_btn.connect("clicked", self._on_resend_clicked, entry)
        row.add_suffix(resend_btn)

        self._history_list.prepend(row)
        self._clear_history_btn.set_sensitive(True)

    def _on_resend_clicked(self, btn: Gtk.Button, entry: dict[str, Any]) -> None:
        btn.set_sensitive(False)
        title = entry["title"]
        message = entry["message"]
        app_type = entry["app_type"]

        def _done(result: dict[str, Any] | None, error: Exception | None) -> None:
            btn.set_sensitive(True)
            if error is not None:
                self._toast(f"Resend failed: {error}")
                return
            connected = bool((result or {}).get("connected", False))
            self.add_notification_record(
                {
                    "timestamp": datetime.now().strftime("%H:%M:%S"),
                    "app_type": app_type,
                    "title": title,
                    "message": message,
                }
            )
            if connected:
                self._toast("Notification resent to watch")
            else:
                self._toast("Notification queued (watch disconnected)")

        self._client.send_notify(title, message, app_type=app_type, on_done=_done)

    def _on_clear_history_clicked(self, _btn: Gtk.Button) -> None:
        self._history_records.clear()
        child = self._history_list.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self._history_list.remove(child)
            child = next_child
        self._history_list.append(self._empty_history_row)
        self._clear_history_btn.set_sensitive(False)
        self._toast("Notification history cleared")

    # -- Systemd service management ------------------------------------------

    def refresh_service_state(self) -> None:
        """Query ``systemctl --user is-active watchd.service`` off-thread."""
        if self._destroyed:
            return

        def _worker() -> None:
            state = get_watchd_service_state()
            GLib.idle_add(self._apply_service_state, state)

        self._executor.submit(_worker)

    def _apply_service_state(self, state: str) -> bool:
        if self._destroyed:
            return False
        clean = (state or "unknown").strip()
        lower = clean.lower()
        known_short = {
            "active",
            "inactive",
            "failed",
            "activating",
            "reloading",
            "deactivating",
            "restarting",
            "unknown",
            "checking…",
        }
        if lower in known_short or (len(clean) <= 16 and " " not in clean):
            pill_label = clean
            self._service_pill_box.set_tooltip_text(None)
            self._service_row.set_subtitle("User systemd unit state")
        else:
            pill_label = "unavailable"
            self._service_pill_box.set_tooltip_text(clean)
            self._service_row.set_subtitle(clean)

        self._service_pill.set_label(pill_label)
        for cls in _SERVICE_PILL_CLASSES:
            self._service_pill_box.remove_css_class(cls)

        if lower == "active":
            self._service_pill_box.add_css_class("status-pill-ok")
        elif lower in {"activating", "reloading", "deactivating", "restarting"}:
            self._service_pill_box.add_css_class("status-pill-warn")
        else:
            self._service_pill_box.add_css_class("status-pill-off")
        return False

    def _on_restart_service_clicked(self, _btn: Gtk.Button) -> None:
        if self._destroyed:
            return
        self._restart_btn.set_sensitive(False)
        self._apply_service_state("restarting")

        def _worker() -> None:
            ok = restart_watchd_service()
            state = get_watchd_service_state()
            GLib.idle_add(self._on_restart_service_done, ok, state)

        self._executor.submit(_worker)

    def _on_restart_service_done(self, ok: bool, state: str) -> bool:
        if self._destroyed:
            return False
        self._restart_btn.set_sensitive(True)
        self._apply_service_state(state)
        if ok:
            self._toast(f"watchd.service restarted ({state})")
        else:
            self._toast(f"Failed to restart watchd.service ({state})")
        return False

    # -- Diagnostics: Widget Probe -------------------------------------------

    def _on_build_probe_clicked(self, _btn: Gtk.Button) -> None:
        if self._destroyed:
            return
        self._probe_btn.set_sensitive(False)

        def _worker() -> None:
            try:
                from tools.probe_widgets import build_widget_probe_package

                pkg, _bg = build_widget_probe_package()
                audit = validate_package(pkg, raise_on_unsafe=True)
                out_path = PROBE_OUTPUT_PATH
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(pkg)
                summary = (
                    f"0x{audit.image_id:04X} · {len(pkg) / 1024.0:.1f} KB · "
                    f"{audit.buffer_count} buffers · SHA-256 {audit.auth_hash_hex[:12]}…"
                )
                error: Exception | None = None
            except Exception as exc:
                summary = ""
                error = exc
            GLib.idle_add(self._on_build_probe_done, summary, error)

        self._executor.submit(_worker)

    def _on_build_probe_done(self, summary: str, error: Exception | None) -> bool:
        if self._destroyed:
            return False
        self._probe_btn.set_sensitive(True)
        if error is not None:
            self._toast(f"Probe build failed: {error}")
            return False
        self._probe_row.set_subtitle(f"{PROBE_OUTPUT_PATH} ({summary})")
        self._toast(f"Widget probe built: {summary}")
        return False

    # -- Cleanup -------------------------------------------------------------

    def shutdown(self) -> None:
        """Shut down background tool worker threads."""
        self._destroyed = True
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _toast(self, message: str) -> None:
        if self._on_toast is not None:
            self._on_toast(message)

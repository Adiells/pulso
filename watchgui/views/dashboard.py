"""Dashboard view: live watch status, quick actions, Pomodoro, and notifications."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from watchctl.config import (
    DEFAULT_POMODORO_BREAK_MIN,
    DEFAULT_POMODORO_CYCLES,
    DEFAULT_POMODORO_WORK_MIN,
)
from watchctl.protocol import DEFAULT_NOTIFY_MAX_CHARS
from watchgui.client import WatchdClient

__all__ = ["DashboardView", "NOTIFICATION_ICON_OPTIONS"]

#: ``(label, app_type)`` options exposed in the Quick Notification icon selector.
NOTIFICATION_ICON_OPTIONS: tuple[tuple[str, int], ...] = (
    ("Default Clean (0x02)", 0x02),
    ("WhatsApp (0x07)", 0x07),
    ("Generic (0x00)", 0x00),
    ("Alt (0x01)", 0x01),
)

_STATUS_PILL_CLASSES = ("status-pill-ok", "status-pill-warn", "status-pill-off")


def _format_sync_timestamp(raw: Any) -> str:
    """Format an ISO-8601 timestamp string concisely for the status row."""
    if not raw:
        return "Never"
    text = str(raw).strip()
    try:
        dt = datetime.fromisoformat(text)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text


def _combined_notify_length(title: str, message: str) -> int:
    """Return the wire character count matching ``watchctl.protocol.build_notification``."""
    if title and message:
        return len(f"{title}: {message}")
    return len(title or message)


class DashboardView(Gtk.ScrolledWindow):
    """Main control dashboard connected to ``watchd`` via :class:`WatchdClient`."""

    def __init__(
        self,
        client: WatchdClient,
        *,
        on_toast: Callable[[str], None] | None = None,
        on_notify_sent: Callable[[dict[str, Any]], None] | None = None,
        on_refresh: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._client = client
        self._on_toast = on_toast
        self._on_notify_sent = on_notify_sent
        self._on_refresh = on_refresh

        self._is_paused = False
        self._is_finding = False
        self._updating_find_toggle = False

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

        root.append(self._build_status_group())
        root.append(self._build_quick_actions_group())
        root.append(self._build_pomodoro_group())
        root.append(self._build_notify_group())

        clamp.set_child(root)
        self.set_child(clamp)

    # -- UI construction -----------------------------------------------------

    def _build_status_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Watch Status")
        group.set_description("WearPro c63C2 (RTL8762D) live telemetry via watchd")

        # Connection state row + status pill
        self._conn_row = Adw.ActionRow()
        self._conn_row.set_use_markup(False)
        self._conn_row.set_title("Connection")
        self._conn_row.set_subtitle("Waiting for watchd status…")
        self._status_pill = Gtk.Label(label="Offline")
        self._status_pill.set_valign(Gtk.Align.CENTER)
        self._status_pill.add_css_class("status-pill-off")
        self._conn_row.add_suffix(self._status_pill)
        group.add(self._conn_row)

        # Battery row
        self._battery_row = Adw.ActionRow()
        self._battery_row.set_title("Battery")
        self._battery_row.set_subtitle("Live BLE battery telemetry")
        self._battery_label = Gtk.Label(label="—")
        self._battery_label.set_valign(Gtk.Align.CENTER)
        self._battery_label.add_css_class("mono-value")
        self._battery_row.add_suffix(self._battery_label)
        group.add(self._battery_row)

        # RSSI row
        self._rssi_row = Adw.ActionRow()
        self._rssi_row.set_title("Signal (RSSI)")
        self._rssi_label = Gtk.Label(label="—")
        self._rssi_label.set_valign(Gtk.Align.CENTER)
        self._rssi_label.add_css_class("mono-value")
        self._rssi_row.add_suffix(self._rssi_label)
        group.add(self._rssi_row)

        # Last sync row
        self._sync_row = Adw.ActionRow()
        self._sync_row.set_title("Last Time Sync")
        self._sync_label = Gtk.Label(label="—")
        self._sync_label.set_valign(Gtk.Align.CENTER)
        self._sync_label.add_css_class("mono-value")
        self._sync_row.add_suffix(self._sync_label)
        group.add(self._sync_row)

        return group

    def _build_quick_actions_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Quick Actions")

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.set_homogeneous(True)
        bar.set_margin_top(4)

        self._sync_time_btn = Gtk.Button(label="Sync Time")
        self._sync_time_btn.set_tooltip_text("Synchronize watch clock and timezone")
        self._sync_time_btn.connect("clicked", self._on_sync_time_clicked)
        bar.append(self._sync_time_btn)

        self._find_btn = Gtk.ToggleButton(label="Find Watch")
        self._find_btn.set_tooltip_text("Toggle vibration/alert on the watch")
        self._find_btn.connect("toggled", self._on_find_toggled)
        bar.append(self._find_btn)

        self._pause_btn = Gtk.Button(label="Pause watchd")
        self._pause_btn.set_tooltip_text("Pause or resume watchd BLE auto-reconnect")
        self._pause_btn.connect("clicked", self._on_pause_resume_clicked)
        bar.append(self._pause_btn)

        self._refresh_btn = Gtk.Button(label="Refresh")
        self._refresh_btn.set_tooltip_text("Poll watchd status immediately")
        self._refresh_btn.connect("clicked", self._on_refresh_clicked)
        bar.append(self._refresh_btn)

        group.add(bar)
        return group

    def _build_pomodoro_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Pomodoro Timer")
        group.set_description("Focus intervals with automatic watch notifications")

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("card")
        card.set_margin_bottom(12)
        card.set_margin_top(4)

        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        inner.set_margin_top(16)
        inner.set_margin_bottom(16)
        inner.set_margin_start(16)
        inner.set_margin_end(16)

        self._pomo_countdown = Gtk.Label(label="Idle")
        self._pomo_countdown.set_halign(Gtk.Align.CENTER)
        self._pomo_countdown.add_css_class("pomodoro-timer")
        inner.append(self._pomo_countdown)

        self._pomo_subtitle = Gtk.Label(label="Ready to focus")
        self._pomo_subtitle.set_halign(Gtk.Align.CENTER)
        self._pomo_subtitle.add_css_class("dim-label")
        inner.append(self._pomo_subtitle)

        self._pomo_progress = Gtk.ProgressBar()
        self._pomo_progress.set_fraction(0.0)
        self._pomo_progress.set_margin_top(4)
        self._pomo_progress.set_margin_bottom(4)
        inner.append(self._pomo_progress)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_row.set_halign(Gtk.Align.CENTER)
        btn_row.set_margin_top(4)

        self._pomo_start_btn = Gtk.Button(label="Start")
        self._pomo_start_btn.add_css_class("suggested-action")
        self._pomo_start_btn.add_css_class("pill")
        self._pomo_start_btn.connect("clicked", self._on_pomodoro_start)
        btn_row.append(self._pomo_start_btn)

        self._pomo_stop_btn = Gtk.Button(label="Stop")
        self._pomo_stop_btn.add_css_class("destructive-action")
        self._pomo_stop_btn.add_css_class("pill")
        self._pomo_stop_btn.set_sensitive(False)
        self._pomo_stop_btn.connect("clicked", self._on_pomodoro_stop)
        btn_row.append(self._pomo_stop_btn)

        inner.append(btn_row)
        card.append(inner)
        group.add(card)

        self._pomo_work_row = Adw.SpinRow.new_with_range(1, 120, 1)
        self._pomo_work_row.set_title("Work Duration (min)")
        self._pomo_work_row.set_value(DEFAULT_POMODORO_WORK_MIN)
        group.add(self._pomo_work_row)

        self._pomo_break_row = Adw.SpinRow.new_with_range(0, 60, 1)
        self._pomo_break_row.set_title("Break Duration (min)")
        self._pomo_break_row.set_value(DEFAULT_POMODORO_BREAK_MIN)
        group.add(self._pomo_break_row)

        self._pomo_cycles_row = Adw.SpinRow.new_with_range(1, 12, 1)
        self._pomo_cycles_row.set_title("Cycles")
        self._pomo_cycles_row.set_value(DEFAULT_POMODORO_CYCLES)
        group.add(self._pomo_cycles_row)

        return group

    def _build_notify_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Quick Notification")
        group.set_description(
            f"Push UTF-16LE alerts to watch (single-packet limit: {DEFAULT_NOTIFY_MAX_CHARS} chars)"
        )

        self._notify_title_row = Adw.EntryRow()
        self._notify_title_row.set_title("Title")
        self._notify_title_row.connect("changed", self._on_notify_text_changed)
        self._notify_title_row.connect("entry-activated", self._on_send_notify_clicked)
        group.add(self._notify_title_row)

        self._notify_msg_row = Adw.EntryRow()
        self._notify_msg_row.set_title("Message")
        self._notify_msg_row.connect("changed", self._on_notify_text_changed)
        self._notify_msg_row.connect("entry-activated", self._on_send_notify_clicked)

        self._notify_counter = Gtk.Label(label=f"0/{DEFAULT_NOTIFY_MAX_CHARS} chars")
        self._notify_counter.set_valign(Gtk.Align.CENTER)
        self._notify_counter.add_css_class("mono-value")
        self._notify_counter.add_css_class("dim-label")
        self._notify_msg_row.add_suffix(self._notify_counter)
        group.add(self._notify_msg_row)

        self._notify_icon_row = Adw.ComboRow()
        self._notify_icon_row.set_title("Icon")
        icon_labels = Gtk.StringList.new([label for label, _ in NOTIFICATION_ICON_OPTIONS])
        self._notify_icon_row.set_model(icon_labels)
        self._notify_icon_row.set_selected(0)
        group.add(self._notify_icon_row)

        send_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        send_box.set_halign(Gtk.Align.END)
        send_box.set_margin_top(10)

        self._send_notify_btn = Gtk.Button(label="Send Notification")
        self._send_notify_btn.add_css_class("suggested-action")
        self._send_notify_btn.connect("clicked", self._on_send_notify_clicked)
        send_box.append(self._send_notify_btn)
        group.add(send_box)

        return group

    # -- Status updates (main GTK thread) ------------------------------------

    def update_status(self, status: dict[str, Any]) -> None:
        """Apply a fresh ``watchd`` status snapshot on the GTK main thread."""
        if not isinstance(status, dict):
            return

        offline = bool(status.get("_offline", False))
        connected = bool(status.get("connected", False))
        paused = bool(status.get("paused", False))
        last_error = status.get("last_error")

        self._is_paused = paused

        if offline:
            self._set_status_pill("Offline", "status-pill-off")
            self._conn_row.set_subtitle(
                f"watchd unreachable: {last_error}" if last_error else "watchd unreachable"
            )
        elif paused:
            self._set_status_pill("Paused", "status-pill-warn")
            self._conn_row.set_subtitle("BLE auto-reconnect paused (DFU / yield mode)")
        elif connected:
            self._set_status_pill("Connected", "status-pill-ok")
            mtu = status.get("mtu")
            subtitle = f"BLE GATT ready (MTU {mtu})" if mtu else "BLE GATT ready"
            self._conn_row.set_subtitle(subtitle)
        else:
            self._set_status_pill("Disconnected", "status-pill-off")
            self._conn_row.set_subtitle(
                str(last_error) if last_error else "Waiting for watch connection…"
            )

        self._pause_btn.set_label("Resume watchd" if paused else "Pause watchd")

        # Battery
        battery = status.get("battery_percent")
        charging = status.get("battery_charging")
        if battery is None:
            self._battery_label.set_label("—")
            self._battery_row.set_subtitle("Battery level unavailable")
        else:
            if charging:
                self._battery_label.set_label(f"{int(battery)}% ⚡")
                self._battery_row.set_subtitle("Charging")
            else:
                self._battery_label.set_label(f"{int(battery)}%")
                self._battery_row.set_subtitle("Discharging" if charging is False else "Live BLE battery telemetry")

        # RSSI
        rssi = status.get("rssi")
        self._rssi_label.set_label(f"{int(rssi)} dBm" if rssi is not None else "—")

        # Last sync timestamp
        self._sync_label.set_label(_format_sync_timestamp(status.get("last_sync_at")))

        # Pomodoro state
        pomo = status.get("pomodoro")
        self._update_pomodoro_ui(pomo if isinstance(pomo, dict) else {})

    def _set_status_pill(self, label: str, css_class: str) -> None:
        self._status_pill.set_label(label)
        for cls in _STATUS_PILL_CLASSES:
            self._status_pill.remove_css_class(cls)
        self._status_pill.add_css_class(css_class)

    def _update_pomodoro_ui(self, pomo: dict[str, Any]) -> None:
        active = bool(pomo.get("active", False))
        if not active:
            self._pomo_countdown.set_label("Idle")
            self._pomo_subtitle.set_label("Ready to focus")
            self._pomo_progress.set_fraction(0.0)
            self._pomo_stop_btn.set_sensitive(False)
            return

        remaining = max(0.0, float(pomo.get("remaining_seconds", 0.0)))
        rem_int = int(round(remaining))
        mins, secs = divmod(rem_int, 60)
        self._pomo_countdown.set_label(f"{mins:02d}:{secs:02d}")

        phase = str(pomo.get("phase", "work")).lower()
        cycle = int(pomo.get("cycle", 0))
        total_cycles = int(pomo.get("total_cycles", 0))
        phase_label = "Focus" if phase == "work" else "Break"
        self._pomo_subtitle.set_label(f"{phase_label} · Cycle {cycle}/{total_cycles}")

        total_min = float(
            pomo.get("work_minutes", DEFAULT_POMODORO_WORK_MIN)
            if phase == "work"
            else pomo.get("break_minutes", DEFAULT_POMODORO_BREAK_MIN)
        )
        total_sec = total_min * 60.0
        fraction = (1.0 - remaining / total_sec) if total_sec > 0 else 0.0
        self._pomo_progress.set_fraction(max(0.0, min(1.0, fraction)))
        self._pomo_stop_btn.set_sensitive(True)

    # -- Quick action handlers -----------------------------------------------

    def _toast(self, message: str) -> None:
        if self._on_toast is not None:
            self._on_toast(message)

    def _trigger_refresh(self) -> None:
        if self._on_refresh is not None:
            self._on_refresh()
            return
        self._client.get_status(self._on_direct_status_done)

    def _on_direct_status_done(
        self, result: dict[str, Any] | None, error: Exception | None
    ) -> None:
        if error is not None:
            self.update_status({"_offline": True, "last_error": str(error)})
        elif result is not None:
            self.update_status(result)

    def _on_sync_time_clicked(self, _btn: Gtk.Button) -> None:
        self._sync_time_btn.set_sensitive(False)

        def _done(result: dict[str, Any] | None, error: Exception | None) -> None:
            self._sync_time_btn.set_sensitive(True)
            if error is not None:
                self._toast(f"Sync Time failed: {error}")
                return
            ts = (result or {}).get("timestamp", "")
            connected = bool((result or {}).get("connected", False))
            if connected:
                self._toast(f"Time synced ({ts})" if ts else "Time synced")
            else:
                self._toast("Time sync requested (watch disconnected)")
            self._trigger_refresh()

        self._client.sync_time(on_done=_done)

    def _on_find_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._updating_find_toggle:
            return
        enabled = btn.get_active()
        btn.set_sensitive(False)

        def _done(result: dict[str, Any] | None, error: Exception | None) -> None:
            btn.set_sensitive(True)
            if error is not None:
                self._updating_find_toggle = True
                btn.set_active(not enabled)
                self._updating_find_toggle = False
                self._toast(f"Find Watch failed: {error}")
                return
            self._is_finding = enabled
            btn.set_label("Stop Finding" if enabled else "Find Watch")
            if enabled:
                btn.add_css_class("destructive-action")
            else:
                btn.remove_css_class("destructive-action")
            connected = bool((result or {}).get("connected", False))
            if enabled:
                self._toast("Find Watch started" if connected else "Find Watch queued (watch disconnected)")
            else:
                self._toast("Find Watch stopped")

        self._client.set_find(enabled, on_done=_done)

    def _on_pause_resume_clicked(self, _btn: Gtk.Button) -> None:
        target_resume = self._is_paused
        self._pause_btn.set_sensitive(False)

        def _done(_result: dict[str, Any] | None, error: Exception | None) -> None:
            self._pause_btn.set_sensitive(True)
            if error is not None:
                action = "Resume" if target_resume else "Pause"
                self._toast(f"{action} watchd failed: {error}")
                return
            self._toast("watchd resumed" if target_resume else "watchd paused")
            self._trigger_refresh()

        if target_resume:
            self._client.resume(on_done=_done)
        else:
            self._client.pause(on_done=_done)

    def _on_refresh_clicked(self, _btn: Gtk.Button) -> None:
        self._trigger_refresh()
        self._toast("Refreshing watch status…")

    # -- Pomodoro handlers ---------------------------------------------------

    def _on_pomodoro_start(self, _btn: Gtk.Button) -> None:
        work = int(self._pomo_work_row.get_value())
        brk = int(self._pomo_break_row.get_value())
        cycles = int(self._pomo_cycles_row.get_value())
        self._pomo_start_btn.set_sensitive(False)

        def _done(result: dict[str, Any] | None, error: Exception | None) -> None:
            self._pomo_start_btn.set_sensitive(True)
            if error is not None:
                self._toast(f"Pomodoro start failed: {error}")
                return
            pomo = (result or {}).get("pomodoro")
            if isinstance(pomo, dict):
                self._update_pomodoro_ui(pomo)
            self._toast(f"Pomodoro started ({work}m / {brk}m × {cycles})")

        self._client.pomodoro_start(
            work_minutes=work,
            break_minutes=brk,
            cycles=cycles,
            on_done=_done,
        )

    def _on_pomodoro_stop(self, _btn: Gtk.Button) -> None:
        self._pomo_stop_btn.set_sensitive(False)

        def _done(result: dict[str, Any] | None, error: Exception | None) -> None:
            if error is not None:
                self._pomo_stop_btn.set_sensitive(True)
                self._toast(f"Pomodoro stop failed: {error}")
                return
            pomo = (result or {}).get("pomodoro")
            self._update_pomodoro_ui(pomo if isinstance(pomo, dict) else {})
            self._toast("Pomodoro stopped")

        self._client.pomodoro_stop(on_done=_done)

    # -- Quick Notification handlers -----------------------------------------

    def _on_notify_text_changed(self, _editable: Any) -> None:
        title = self._notify_title_row.get_text().strip()
        message = self._notify_msg_row.get_text().strip()
        length = _combined_notify_length(title, message)
        self._notify_counter.set_label(f"{length}/{DEFAULT_NOTIFY_MAX_CHARS} chars")
        if length > DEFAULT_NOTIFY_MAX_CHARS:
            self._notify_counter.remove_css_class("dim-label")
            self._notify_counter.add_css_class("warning")
        else:
            self._notify_counter.remove_css_class("warning")
            self._notify_counter.add_css_class("dim-label")

    def _selected_app_type(self) -> int:
        idx = int(self._notify_icon_row.get_selected())
        if 0 <= idx < len(NOTIFICATION_ICON_OPTIONS):
            return NOTIFICATION_ICON_OPTIONS[idx][1]
        return NOTIFICATION_ICON_OPTIONS[0][1]

    def _on_send_notify_clicked(self, _widget: Any) -> None:
        title = self._notify_title_row.get_text().strip()
        message = self._notify_msg_row.get_text().strip()
        if not title and not message:
            self._toast("Enter a title or message before sending")
            return

        app_type = self._selected_app_type()
        self._send_notify_btn.set_sensitive(False)

        def _done(result: dict[str, Any] | None, error: Exception | None) -> None:
            self._send_notify_btn.set_sensitive(True)
            if error is not None:
                self._toast(f"Notification failed: {error}")
                return

            record = {
                "timestamp": datetime.now().strftime("%H:%M:%S"),
                "app_type": app_type,
                "title": title,
                "message": message,
            }
            if self._on_notify_sent is not None:
                self._on_notify_sent(record)

            connected = bool((result or {}).get("connected", False))
            if connected:
                self._toast("Notification sent to watch")
            else:
                self._toast("Notification queued (watch disconnected)")

        self._client.send_notify(title, message, app_type=app_type, on_done=_done)

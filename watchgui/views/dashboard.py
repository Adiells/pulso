"""Pulso dashboard: battery gauge, Pomodoro ring, quick actions and notifications."""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango

from watchctl.config import (
    DEFAULT_POMODORO_BREAK_MIN,
    DEFAULT_POMODORO_CYCLES,
    DEFAULT_POMODORO_WORK_MIN,
)
from watchctl.protocol import DEFAULT_NOTIFY_MAX_CHARS
from watchgui.client import WatchdClient

__all__ = [
    "DashboardView",
    "NOTIFICATION_CHIPS",
    "NOTIFICATION_ICON_OPTIONS",
    "RingGauge",
    "battery_ring_color",
    "format_mmss",
]

#: ``(label, app_type)`` options exposed in the Quick Notification icon selector.
NOTIFICATION_ICON_OPTIONS: tuple[tuple[str, int], ...] = (
    ("Default Clean (0x02)", 0x02),
    ("WhatsApp (0x07)", 0x07),
    ("Generic (0x00)", 0x00),
    ("Alt (0x01)", 0x01),
)

#: ``(chip label, title, message)`` quick notification presets.
NOTIFICATION_CHIPS: tuple[tuple[str, str, str], ...] = (
    ("Build OK", "Build", "Concluído com sucesso"),
    ("Pausa", "Pausa", "Hora de descansar os olhos"),
    ("Água", "Água", "Beba um copo d'água"),
)

_STATUS_PILL_CLASSES = ("status-pill-ok", "status-pill-warn", "status-pill-off")

# Ring palette (r, g, b in 0..1)
_RING_OK = (0.05, 0.90, 0.78)  # cyan / emerald
_RING_WARN = (0.98, 0.75, 0.14)  # amber
_RING_LOW = (0.94, 0.27, 0.27)  # red
_RING_POMO_WORK = (0.00, 0.90, 1.00)
_RING_POMO_BREAK = (0.20, 0.83, 0.60)
_RING_POMO_PAUSED = (0.98, 0.75, 0.14)
_RING_IDLE = (0.55, 0.60, 0.68)


def battery_ring_color(percent: float | None) -> tuple[float, float, float]:
    """Return the gauge colour: cyan/emerald > 50 %, amber 30–50 %, red < 30 %."""
    if percent is None:
        return _RING_IDLE
    if percent > 50:
        return _RING_OK
    if percent >= 30:
        return _RING_WARN
    return _RING_LOW


def format_mmss(seconds: float) -> str:
    """Format a duration as ``MM:SS`` (minutes may exceed 59)."""
    total = max(0, int(round(float(seconds))))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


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


class RingGauge(Gtk.DrawingArea):
    """Circular progress ring drawn with Cairo and animated with Libadwaita."""

    def __init__(self, size: int = 168, line_width: float = 12.0) -> None:
        super().__init__()
        self._fraction = 0.0
        self._color: tuple[float, float, float] = _RING_IDLE
        self._line_width = line_width
        self._animation: Adw.TimedAnimation | None = None
        self.set_content_width(size)
        self.set_content_height(size)
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self._draw)

    @property
    def fraction(self) -> float:
        return self._fraction

    @property
    def color(self) -> tuple[float, float, float]:
        return self._color

    def set_color(self, color: tuple[float, float, float]) -> None:
        if color != self._color:
            self._color = color
            self.queue_draw()

    def set_fraction(self, fraction: float, *, animate: bool = True) -> None:
        """Move the arc to ``fraction`` (clamped to 0..1), optionally eased."""
        target = max(0.0, min(1.0, float(fraction)))
        if self._animation is not None:
            self._animation.pause()
            self._animation = None
        if not animate or abs(target - self._fraction) < 0.002 or not self.get_mapped():
            self._fraction = target
            self.queue_draw()
            return

        def _step(value: float) -> None:
            self._fraction = value
            self.queue_draw()

        anim = Adw.TimedAnimation.new(
            self,
            self._fraction,
            target,
            450,
            Adw.CallbackAnimationTarget.new(_step),
        )
        anim.set_easing(Adw.Easing.EASE_OUT_CUBIC)
        self._animation = anim
        anim.play()

    def _draw(self, _area: Gtk.DrawingArea, cr: Any, width: int, height: int) -> None:
        import cairo  # local: pycairo is only needed while drawing

        cx, cy = width / 2.0, height / 2.0
        radius = max(1.0, min(width, height) / 2.0 - self._line_width / 2.0 - 4.0)

        fg = self.get_color()
        cr.set_line_width(self._line_width)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)

        # Track
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.12)
        cr.arc(cx, cy, radius, 0, 2 * math.pi)
        cr.stroke()

        if self._fraction <= 0.0:
            return

        start = -math.pi / 2.0
        end = start + 2 * math.pi * self._fraction
        r, g, b = self._color

        # Soft glow underlay
        cr.set_line_width(self._line_width + 6)
        cr.set_source_rgba(r, g, b, 0.14)
        cr.arc(cx, cy, radius, start, end)
        cr.stroke()

        cr.set_line_width(self._line_width)
        cr.set_source_rgba(r, g, b, 1.0)
        cr.arc(cx, cy, radius, start, end)
        cr.stroke()


def _ring_with_labels(
    ring: RingGauge, primary: Gtk.Label, secondary: Gtk.Label
) -> Gtk.Overlay:
    overlay = Gtk.Overlay()
    overlay.set_halign(Gtk.Align.CENTER)
    overlay.set_child(ring)
    center = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    center.set_halign(Gtk.Align.CENTER)
    center.set_valign(Gtk.Align.CENTER)
    center.append(primary)
    center.append(secondary)
    overlay.add_overlay(center)
    overlay.set_measure_overlay(center, False)
    return overlay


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

        # Pomodoro local state (watchd has no native pause/skip).
        self._pomo_active = False
        self._pomo_phase = "work"
        self._pomo_cycle = 0
        self._pomo_total_cycles = 0
        self._pomo_work_min = float(DEFAULT_POMODORO_WORK_MIN)
        self._pomo_break_min = float(DEFAULT_POMODORO_BREAK_MIN)
        self._pomo_deadline = 0.0
        self._pomo_paused: dict[str, Any] | None = None
        self._pomo_phase_override: str | None = None
        self._pomo_override_total = 0.0
        self._pomo_tick_id: int | None = None
        self._destroyed = False

        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.set_vexpand(True)
        self.set_hexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(860)
        clamp.set_tightening_threshold(600)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        root.set_margin_top(18)
        root.set_margin_bottom(24)
        root.set_margin_start(18)
        root.set_margin_end(18)

        root.append(self._build_hero())
        root.append(self._build_quick_actions_group())
        root.append(self._build_telemetry_group())
        root.append(self._build_pomodoro_settings_group())
        root.append(self._build_notify_group())

        clamp.set_child(root)
        self.set_child(clamp)
        self._update_pomodoro_ui({})

    # -- UI construction -----------------------------------------------------

    def _build_hero(self) -> Gtk.FlowBox:
        flow = Gtk.FlowBox()
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_homogeneous(True)
        flow.set_min_children_per_line(1)
        flow.set_max_children_per_line(2)
        flow.set_column_spacing(18)
        flow.set_row_spacing(18)
        flow.set_activate_on_single_click(False)
        flow.append(self._build_battery_card())
        flow.append(self._build_pomodoro_card())
        child = flow.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()
        return flow

    def _build_battery_card(self) -> Gtk.Box:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("pulso-card")

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label="Battery")
        title.add_css_class("heading")
        title.set_halign(Gtk.Align.START)
        title.set_hexpand(True)
        header.append(title)
        self._status_pill_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._status_pill_box.set_halign(Gtk.Align.END)
        self._status_pill_box.set_valign(Gtk.Align.CENTER)
        self._status_pill_box.add_css_class("status-pill-off")
        self._status_pill = Gtk.Label(label="Offline")
        self._status_pill.set_halign(Gtk.Align.CENTER)
        self._status_pill.set_valign(Gtk.Align.CENTER)
        self._status_pill_box.append(self._status_pill)
        header.append(self._status_pill_box)
        card.append(header)

        self._battery_ring = RingGauge(size=168, line_width=12.0)
        self._battery_percent = Gtk.Label(label="—")
        self._battery_percent.add_css_class("ring-percent")
        self._battery_percent.set_ellipsize(Pango.EllipsizeMode.END)
        self._battery_percent.set_max_width_chars(6)
        self._battery_caption = Gtk.Label(label="WearPro c63C2")
        self._battery_caption.add_css_class("ring-caption")
        self._battery_caption.set_ellipsize(Pango.EllipsizeMode.END)
        self._battery_caption.set_max_width_chars(16)
        self._battery_caption.set_justify(Gtk.Justification.CENTER)
        card.append(_ring_with_labels(self._battery_ring, self._battery_percent, self._battery_caption))

        self._conn_label = Gtk.Label(label="Waiting for watchd status…")
        self._conn_label.add_css_class("dim-label")
        self._conn_label.set_wrap(True)
        self._conn_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._conn_label.set_justify(Gtk.Justification.CENTER)
        self._conn_label.set_max_width_chars(34)
        card.append(self._conn_label)
        return card

    def _build_pomodoro_card(self) -> Gtk.Box:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("pulso-card")

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label="Pomodoro")
        title.add_css_class("heading")
        title.set_halign(Gtk.Align.START)
        title.set_hexpand(True)
        header.append(title)
        self._pomo_badge_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._pomo_badge_box.set_halign(Gtk.Align.END)
        self._pomo_badge_box.set_valign(Gtk.Align.CENTER)
        self._pomo_badge_box.add_css_class("status-pill-off")
        self._pomo_badge = Gtk.Label(label="Idle")
        self._pomo_badge.set_halign(Gtk.Align.CENTER)
        self._pomo_badge.set_valign(Gtk.Align.CENTER)
        self._pomo_badge_box.append(self._pomo_badge)
        header.append(self._pomo_badge_box)
        card.append(header)

        self._pomo_ring = RingGauge(size=168, line_width=12.0)
        self._pomo_countdown = Gtk.Label(label="--:--")
        self._pomo_countdown.add_css_class("ring-percent")
        self._pomo_countdown.set_ellipsize(Pango.EllipsizeMode.END)
        self._pomo_countdown.set_max_width_chars(7)
        self._pomo_subtitle = Gtk.Label(label="Ready to focus")
        self._pomo_subtitle.add_css_class("ring-caption")
        self._pomo_subtitle.set_ellipsize(Pango.EllipsizeMode.END)
        self._pomo_subtitle.set_max_width_chars(16)
        self._pomo_subtitle.set_justify(Gtk.Justification.CENTER)
        card.append(_ring_with_labels(self._pomo_ring, self._pomo_countdown, self._pomo_subtitle))

        btn_row = Gtk.FlowBox()
        btn_row.set_selection_mode(Gtk.SelectionMode.NONE)
        btn_row.set_min_children_per_line(2)
        btn_row.set_max_children_per_line(4)
        btn_row.set_homogeneous(True)
        btn_row.set_column_spacing(8)
        btn_row.set_row_spacing(8)
        btn_row.set_activate_on_single_click(False)

        self._pomo_start_btn = Gtk.Button(label="Start")
        self._pomo_start_btn.add_css_class("suggested-action")
        self._pomo_start_btn.add_css_class("pill")
        self._pomo_start_btn.add_css_class("pomo-btn")
        self._pomo_start_btn.connect("clicked", self._on_pomodoro_start)
        btn_row.append(self._pomo_start_btn)

        self._pomo_pause_btn = Gtk.Button(label="Pause")
        self._pomo_pause_btn.add_css_class("pill")
        self._pomo_pause_btn.add_css_class("pomo-btn")
        self._pomo_pause_btn.set_tooltip_text(
            "Client-side pause: stops the watchd timer and re-arms the remaining time on resume"
        )
        self._pomo_pause_btn.connect("clicked", self._on_pomodoro_pause_resume)
        btn_row.append(self._pomo_pause_btn)

        self._pomo_skip_btn = Gtk.Button(label="Skip")
        self._pomo_skip_btn.add_css_class("pill")
        self._pomo_skip_btn.add_css_class("pomo-btn")
        self._pomo_skip_btn.set_tooltip_text("Skip the current phase and start the next focus cycle")
        self._pomo_skip_btn.connect("clicked", self._on_pomodoro_skip)
        btn_row.append(self._pomo_skip_btn)

        self._pomo_reset_btn = Gtk.Button(label="Reset")
        self._pomo_reset_btn.add_css_class("destructive-action")
        self._pomo_reset_btn.add_css_class("pill")
        self._pomo_reset_btn.add_css_class("pomo-btn")
        self._pomo_reset_btn.connect("clicked", self._on_pomodoro_reset)
        btn_row.append(self._pomo_reset_btn)

        child = btn_row.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()
        card.append(btn_row)
        return card

    def _build_quick_actions_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Quick Actions")

        bar = Gtk.FlowBox()
        bar.set_selection_mode(Gtk.SelectionMode.NONE)
        bar.set_min_children_per_line(2)
        bar.set_max_children_per_line(4)
        bar.set_homogeneous(True)
        bar.set_column_spacing(8)
        bar.set_row_spacing(8)
        bar.set_margin_top(4)
        bar.set_activate_on_single_click(False)

        self._sync_time_btn = Gtk.Button(label="Sync Time")
        self._sync_time_btn.set_tooltip_text("Synchronize watch clock and timezone")
        self._sync_time_btn.connect("clicked", self._on_sync_time_clicked)
        bar.append(self._sync_time_btn)

        self._find_btn = Gtk.ToggleButton(label="Find Watch")
        self._find_btn.set_tooltip_text("Toggle vibration/alert on the watch")
        self._find_btn.connect("toggled", self._on_find_toggled)
        bar.append(self._find_btn)

        self._pause_btn = Gtk.Button(label="Pause BLE")
        self._pause_btn.set_tooltip_text("Pause or resume watchd BLE auto-reconnect")
        self._pause_btn.connect("clicked", self._on_pause_resume_clicked)
        bar.append(self._pause_btn)

        self._refresh_btn = Gtk.Button(label="Refresh")
        self._refresh_btn.set_tooltip_text("Poll watchd status immediately")
        self._refresh_btn.connect("clicked", self._on_refresh_clicked)
        bar.append(self._refresh_btn)

        child = bar.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()

        group.add(bar)
        return group

    def _build_telemetry_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Telemetry")

        self._conn_row = Adw.ActionRow()
        self._conn_row.set_use_markup(False)
        self._conn_row.set_title("Connection")
        self._conn_row.set_subtitle("Waiting for watchd status…")
        group.add(self._conn_row)

        self._battery_row = Adw.ActionRow()
        self._battery_row.set_title("Battery")
        self._battery_row.set_subtitle("Live BLE battery telemetry")
        self._battery_label = Gtk.Label(label="—")
        self._battery_label.set_valign(Gtk.Align.CENTER)
        self._battery_label.add_css_class("mono-value")
        self._battery_row.add_suffix(self._battery_label)
        group.add(self._battery_row)

        self._rssi_row = Adw.ActionRow()
        self._rssi_row.set_title("Signal (RSSI)")
        self._rssi_label = Gtk.Label(label="—")
        self._rssi_label.set_valign(Gtk.Align.CENTER)
        self._rssi_label.add_css_class("mono-value")
        self._rssi_row.add_suffix(self._rssi_label)
        group.add(self._rssi_row)

        self._sync_row = Adw.ActionRow()
        self._sync_row.set_title("Last Time Sync")
        self._sync_label = Gtk.Label(label="—")
        self._sync_label.set_valign(Gtk.Align.CENTER)
        self._sync_label.add_css_class("mono-value")
        self._sync_row.add_suffix(self._sync_label)
        group.add(self._sync_row)
        return group

    def _build_pomodoro_settings_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()

        expander = Adw.ExpanderRow()
        expander.set_title("Pomodoro Settings")
        expander.set_subtitle("Focus / break durations and cycle count")

        self._pomo_work_row = Adw.SpinRow.new_with_range(1, 120, 1)
        self._pomo_work_row.set_title("Work Duration (min)")
        self._pomo_work_row.set_value(DEFAULT_POMODORO_WORK_MIN)
        expander.add_row(self._pomo_work_row)

        self._pomo_break_row = Adw.SpinRow.new_with_range(0, 60, 1)
        self._pomo_break_row.set_title("Break Duration (min)")
        self._pomo_break_row.set_value(DEFAULT_POMODORO_BREAK_MIN)
        expander.add_row(self._pomo_break_row)

        self._pomo_cycles_row = Adw.SpinRow.new_with_range(1, 12, 1)
        self._pomo_cycles_row.set_title("Cycles")
        self._pomo_cycles_row.set_value(DEFAULT_POMODORO_CYCLES)
        expander.add_row(self._pomo_cycles_row)

        group.add(expander)
        return group

    def _build_notify_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        group.set_title("Quick Notification")
        group.set_description(
            f"Push UTF-16LE alerts to watch (single-packet limit: {DEFAULT_NOTIFY_MAX_CHARS} chars)"
        )

        # Preset chips
        chips_box = Gtk.FlowBox()
        chips_box.set_selection_mode(Gtk.SelectionMode.NONE)
        chips_box.set_min_children_per_line(1)
        chips_box.set_max_children_per_line(6)
        chips_box.set_homogeneous(False)
        chips_box.set_column_spacing(8)
        chips_box.set_row_spacing(8)
        chips_box.set_margin_bottom(8)
        chips_box.set_halign(Gtk.Align.START)
        chips_box.set_activate_on_single_click(False)
        for label, title, message in NOTIFICATION_CHIPS:
            chip = Gtk.Button(label=label)
            chip.set_halign(Gtk.Align.START)
            chip.add_css_class("chip")
            chip.add_css_class("pill")
            chip.set_tooltip_text(f"{title}: {message}")
            chip.connect("clicked", self._on_chip_clicked, title, message)
            chips_box.append(chip)
        child = chips_box.get_first_child()
        while child is not None:
            child.set_focusable(False)
            child = child.get_next_sibling()
        group.add(chips_box)

        self._chip_instant_row = Adw.SwitchRow()
        self._chip_instant_row.set_title("Send chips instantly")
        self._chip_instant_row.set_subtitle("Off: chips only pre-fill the Title and Message fields")
        self._chip_instant_row.set_active(True)
        group.add(self._chip_instant_row)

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
        if not isinstance(status, dict) or self._destroyed:
            return

        offline = bool(status.get("_offline", False))
        connected = bool(status.get("connected", False))
        paused = bool(status.get("paused", False))
        last_error = status.get("last_error")

        self._is_paused = paused

        if offline:
            self._set_status_pill("Offline", "status-pill-off")
            detail = f"watchd unreachable: {last_error}" if last_error else "watchd unreachable"
        elif paused:
            self._set_status_pill("Paused", "status-pill-warn")
            detail = "BLE auto-reconnect paused (DFU / yield mode)"
        elif connected:
            self._set_status_pill("Connected", "status-pill-ok")
            mtu = status.get("mtu")
            detail = f"BLE GATT ready (MTU {mtu})" if mtu else "BLE GATT ready"
        else:
            self._set_status_pill("Disconnected", "status-pill-off")
            detail = str(last_error) if last_error else "Waiting for watch connection…"
        self._conn_row.set_subtitle(detail)
        self._conn_label.set_label(detail)

        self._pause_btn.set_label("Resume BLE" if paused else "Pause BLE")

        # Battery
        battery = status.get("battery_percent")
        charging = status.get("battery_charging")
        if battery is None:
            self._battery_label.set_label("—")
            self._battery_row.set_subtitle("Battery level unavailable")
            self._battery_percent.set_label("—")
            self._battery_caption.set_label("No telemetry")
            self._battery_ring.set_color(battery_ring_color(None))
            self._battery_ring.set_fraction(0.0)
        else:
            pct = max(0, min(100, int(battery)))
            suffix = " ⚡" if charging else ""
            self._battery_label.set_label(f"{pct}%{suffix}")
            if charging:
                self._battery_row.set_subtitle("Charging")
                self._battery_caption.set_label("Charging")
            else:
                self._battery_row.set_subtitle(
                    "Discharging" if charging is False else "Live BLE battery telemetry"
                )
                self._battery_caption.set_label("Discharging" if charging is False else "Battery")
            self._battery_percent.set_label(f"{pct}%")
            self._battery_ring.set_color(battery_ring_color(pct))
            self._battery_ring.set_fraction(pct / 100.0)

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
            self._status_pill_box.remove_css_class(cls)
        self._status_pill_box.add_css_class(css_class)

    # -- Pomodoro ring -------------------------------------------------------

    def _set_pomo_badge(self, label: str, css_class: str) -> None:
        self._pomo_badge.set_label(label)
        for cls in _STATUS_PILL_CLASSES:
            self._pomo_badge_box.remove_css_class(cls)
        self._pomo_badge_box.add_css_class(css_class)

    def _update_pomodoro_ui(self, pomo: dict[str, Any]) -> None:
        """Sync the ring/controls from a ``watchd`` pomodoro snapshot."""
        active = bool(pomo.get("active", False))

        if self._pomo_paused is not None and not active:
            self._render_pomodoro_paused()
            return

        if not active:
            self._pomo_active = False
            self._pomo_phase_override = None
            self._stop_pomo_tick()
            self._pomo_countdown.set_label("--:--")
            self._pomo_subtitle.set_label("Ready to focus")
            self._pomo_ring.set_color(_RING_IDLE)
            self._pomo_ring.set_fraction(0.0)
            self._set_pomo_badge("Idle", "status-pill-off")
            self._set_pomo_buttons(idle=True, paused=False)
            return

        # A live session supersedes any local pause snapshot.
        self._pomo_paused = None
        self._pomo_active = True
        remaining = max(0.0, float(pomo.get("remaining_seconds", 0.0)))
        self._pomo_phase = str(pomo.get("phase", "work")).lower()
        self._pomo_cycle = int(pomo.get("cycle", 0))
        self._pomo_total_cycles = int(pomo.get("total_cycles", 0))
        self._pomo_work_min = float(pomo.get("work_minutes", DEFAULT_POMODORO_WORK_MIN))
        self._pomo_break_min = float(pomo.get("break_minutes", DEFAULT_POMODORO_BREAK_MIN))
        self._pomo_deadline = time.monotonic() + remaining
        self._render_pomodoro_active()
        self._start_pomo_tick()

    def _phase_total_seconds(self) -> float:
        if self._pomo_phase_override is not None and self._pomo_override_total > 0:
            return self._pomo_override_total
        minutes = self._pomo_work_min if self._pomo_phase == "work" else self._pomo_break_min
        return minutes * 60.0

    def _render_pomodoro_active(self) -> None:
        remaining = max(0.0, self._pomo_deadline - time.monotonic())
        phase = self._pomo_phase_override or self._pomo_phase
        total = max(self._phase_total_seconds(), remaining)
        fraction = (1.0 - remaining / total) if total > 0 else 0.0
        self._pomo_countdown.set_label(format_mmss(remaining))
        phase_label = "Focus" if phase == "work" else "Break"
        self._pomo_subtitle.set_label(f"{phase_label} · Cycle {self._pomo_cycle}/{self._pomo_total_cycles}")
        self._pomo_ring.set_color(_RING_POMO_WORK if phase == "work" else _RING_POMO_BREAK)
        self._pomo_ring.set_fraction(fraction)
        self._set_pomo_badge(phase_label, "status-pill-ok")
        self._set_pomo_buttons(idle=False, paused=False)

    def _render_pomodoro_paused(self) -> None:
        snap = self._pomo_paused or {}
        remaining = float(snap.get("remaining", 0.0))
        total = max(float(snap.get("total", 0.0)), remaining, 1.0)
        self._stop_pomo_tick()
        self._pomo_countdown.set_label(format_mmss(remaining))
        phase = "Focus" if snap.get("phase") == "work" else "Break"
        self._pomo_subtitle.set_label(f"{phase} · Cycle {snap.get('cycle', 0)}/{snap.get('total_cycles', 0)}")
        self._pomo_ring.set_color(_RING_POMO_PAUSED)
        self._pomo_ring.set_fraction(1.0 - remaining / total)
        self._set_pomo_badge("Paused", "status-pill-warn")
        self._set_pomo_buttons(idle=False, paused=True)

    def _set_pomo_buttons(self, *, idle: bool, paused: bool) -> None:
        self._pomo_start_btn.set_sensitive(idle)
        self._pomo_pause_btn.set_label("Resume" if paused else "Pause")
        self._pomo_pause_btn.set_sensitive(not idle)
        self._pomo_skip_btn.set_sensitive(not idle)
        self._pomo_reset_btn.set_sensitive(not idle)

    def _start_pomo_tick(self) -> None:
        if self._pomo_tick_id is None and not self._destroyed:
            self._pomo_tick_id = GLib.timeout_add_seconds(1, self._on_pomo_tick)

    def _stop_pomo_tick(self) -> None:
        if self._pomo_tick_id is not None:
            GLib.source_remove(self._pomo_tick_id)
            self._pomo_tick_id = None

    def _on_pomo_tick(self) -> bool:
        if self._destroyed or not self._pomo_active:
            self._pomo_tick_id = None
            return False
        self._render_pomodoro_active()
        return True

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
                self._toast(f"{action} BLE failed: {error}")
                return
            self._toast("BLE resumed" if target_resume else "BLE paused")
            self._trigger_refresh()

        if target_resume:
            self._client.resume(on_done=_done)
        else:
            self._client.pause(on_done=_done)

    def _on_refresh_clicked(self, _btn: Gtk.Button) -> None:
        self._trigger_refresh()
        self._toast("Refreshing watch status…")

    # -- Pomodoro handlers ---------------------------------------------------

    def _pomo_settings(self) -> tuple[int, int, int]:
        return (
            int(self._pomo_work_row.get_value()),
            int(self._pomo_break_row.get_value()),
            int(self._pomo_cycles_row.get_value()),
        )

    def _apply_pomodoro_result(self, result: dict[str, Any] | None) -> None:
        pomo = (result or {}).get("pomodoro")
        self._update_pomodoro_ui(pomo if isinstance(pomo, dict) else {})

    def _on_pomodoro_start(self, _btn: Gtk.Button) -> None:
        work, brk, cycles = self._pomo_settings()
        self._pomo_start_btn.set_sensitive(False)
        self._pomo_paused = None
        self._pomo_phase_override = None

        def _done(result: dict[str, Any] | None, error: Exception | None) -> None:
            if error is not None:
                self._pomo_start_btn.set_sensitive(True)
                self._toast(f"Pomodoro start failed: {error}")
                return
            self._apply_pomodoro_result(result)
            self._toast(f"Pomodoro started ({work}m / {brk}m × {cycles})")

        self._client.pomodoro_start(
            work_minutes=work,
            break_minutes=brk,
            cycles=cycles,
            on_done=_done,
        )

    def _on_pomodoro_pause_resume(self, _btn: Gtk.Button) -> None:
        if self._pomo_paused is not None:
            self._resume_pomodoro()
            return
        if not self._pomo_active:
            return
        snapshot = {
            "phase": self._pomo_phase_override or self._pomo_phase,
            "cycle": self._pomo_cycle,
            "total_cycles": self._pomo_total_cycles,
            "remaining": max(0.0, self._pomo_deadline - time.monotonic()),
            "total": self._phase_total_seconds(),
        }
        self._pomo_pause_btn.set_sensitive(False)

        def _done(_result: dict[str, Any] | None, error: Exception | None) -> None:
            if error is not None:
                self._pomo_pause_btn.set_sensitive(True)
                self._toast(f"Pomodoro pause failed: {error}")
                return
            self._pomo_active = False
            self._pomo_paused = snapshot
            self._render_pomodoro_paused()
            self._toast("Pomodoro paused")

        self._client.pomodoro_stop(on_done=_done)

    def _resume_pomodoro(self) -> None:
        snap = self._pomo_paused
        if snap is None:
            return
        remaining_min = max(1.0 / 60.0, float(snap["remaining"]) / 60.0)
        _work, brk, _cycles = self._pomo_settings()
        self._pomo_pause_btn.set_sensitive(False)

        def _done(result: dict[str, Any] | None, error: Exception | None) -> None:
            if error is not None:
                self._pomo_pause_btn.set_sensitive(True)
                self._toast(f"Pomodoro resume failed: {error}")
                return
            self._pomo_paused = None
            self._pomo_phase_override = str(snap.get("phase", "work"))
            self._pomo_override_total = float(snap.get("total", 0.0))
            self._apply_pomodoro_result(result)
            self._pomo_cycle = int(snap.get("cycle", 1))
            self._pomo_total_cycles = int(snap.get("total_cycles", 1))
            self._render_pomodoro_active()
            self._toast("Pomodoro resumed")

        # watchd cannot resume mid-phase: re-arm the remaining time as a one-shot phase.
        self._client.pomodoro_start(
            work_minutes=remaining_min,
            break_minutes=brk,
            cycles=1,
            on_done=_done,
        )

    def _on_pomodoro_skip(self, _btn: Gtk.Button) -> None:
        if self._pomo_paused is not None:
            cycle = int(self._pomo_paused.get("cycle", 0))
            total = int(self._pomo_paused.get("total_cycles", 0))
        else:
            cycle, total = self._pomo_cycle, self._pomo_total_cycles
        left = total - cycle
        work, brk, _cycles = self._pomo_settings()
        self._pomo_skip_btn.set_sensitive(False)
        self._pomo_paused = None
        self._pomo_phase_override = None

        def _done(result: dict[str, Any] | None, error: Exception | None) -> None:
            if error is not None:
                self._pomo_skip_btn.set_sensitive(True)
                self._toast(f"Pomodoro skip failed: {error}")
                return
            self._apply_pomodoro_result(result)
            self._toast("Skipped to next focus cycle" if left >= 1 else "Pomodoro finished")

        if left >= 1:
            self._client.pomodoro_start(
                work_minutes=work, break_minutes=brk, cycles=left, on_done=_done
            )
        else:
            self._client.pomodoro_stop(on_done=_done)

    def _on_pomodoro_reset(self, _btn: Gtk.Button) -> None:
        self._pomo_reset_btn.set_sensitive(False)
        self._pomo_paused = None
        self._pomo_phase_override = None

        def _done(result: dict[str, Any] | None, error: Exception | None) -> None:
            if error is not None:
                self._pomo_reset_btn.set_sensitive(True)
                self._toast(f"Pomodoro reset failed: {error}")
                return
            self._apply_pomodoro_result(result)
            self._toast("Pomodoro reset")

        self._client.pomodoro_stop(on_done=_done)

    # -- Quick Notification handlers -----------------------------------------

    def _on_chip_clicked(self, _btn: Gtk.Button, title: str, message: str) -> None:
        self._notify_title_row.set_text(title)
        self._notify_msg_row.set_text(message)
        if self._chip_instant_row.get_active():
            self._on_send_notify_clicked(None)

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

    # -- Cleanup -------------------------------------------------------------

    def shutdown(self) -> None:
        """Remove the local Pomodoro tick timer."""
        self._destroyed = True
        self._stop_pomo_tick()

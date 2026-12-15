"""GNOME Top-Bar Indicator via pure Gio.DBus StatusNotifierItem + Dbusmenu.

Implements the freedesktop/KDE ``org.kde.StatusNotifierItem`` and
``com.canonical.dbusmenu`` D-Bus interfaces using ``Gio.DBus``, ``GLib.MainLoop``,
and Pillow — without importing GTK3 or AppIndicator3.
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import shutil
import signal
import subprocess
import sys
from typing import Any, Callable

from PIL import Image, ImageDraw

from watchgui.client import WatchdClient

__all__ = [
    "MENU_ID_STATUS",
    "MENU_ID_POMODORO",
    "MENU_ID_SYNC_TIME",
    "MENU_ID_FIND_WATCH",
    "MENU_ID_SEPARATOR",
    "MENU_ID_OPEN_STUDIO",
    "MENU_ID_QUIT",
    "format_tray_summary",
    "render_sni_icon_pixmap",
    "build_menu_items",
    "dispatch_menu_action",
    "WatchTrayIndicator",
    "main",
]

logger = logging.getLogger(__name__)

# Stable Dbusmenu item IDs (0 is reserved for the root container).
MENU_ID_STATUS = 1
MENU_ID_POMODORO = 2
MENU_ID_SYNC_TIME = 3
MENU_ID_FIND_WATCH = 4
MENU_ID_SEPARATOR = 5
MENU_ID_OPEN_STUDIO = 6
MENU_ID_QUIT = 7

# Palette colors (R, G, B, A).
_COLOR_CYAN = (0x00, 0xE5, 0xFF, 0xFF)
_COLOR_AMBER = (0xFF, 0xB3, 0x00, 0xFF)
_COLOR_GRAY = (0x7A, 0x86, 0x9A, 0xFF)
_COLOR_FACE = (0x14, 0x19, 0x23, 0xE8)
_COLOR_POMODORO_DOT = (0xFF, 0x52, 0x52, 0xFF)

_SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="u" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
  </interface>
</node>
"""

_DBUSMENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg name="updatedProps" type="a(ia{sv})"/>
      <arg name="removedProps" type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg name="revision" type="u"/>
      <arg name="parent" type="i"/>
    </signal>
  </interface>
</node>
"""


# ---------------------------------------------------------------------------
# Pure-Python helpers (100% offline, no D-Bus required)
# ---------------------------------------------------------------------------


def _format_mmss(seconds: float | int | None) -> str:
    if seconds is None:
        return "00:00"
    total = max(0, int(math.ceil(float(seconds))))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def _extract_pomodoro(status: dict[str, Any] | None) -> tuple[bool, str, str]:
    """Return ``(active, phase, mmss)`` from a watchd status dict."""
    if not isinstance(status, dict):
        return False, "idle", "00:00"
    pomo = status.get("pomodoro")
    if not isinstance(pomo, dict):
        return False, "idle", "00:00"
    active = bool(pomo.get("active", False))
    phase = str(pomo.get("phase") or "idle")
    mmss = _format_mmss(pomo.get("remaining_seconds"))
    return active, phase, mmss


def format_tray_summary(status: dict[str, Any] | None) -> tuple[str, str]:
    """Return ``(short_label, tooltip_text)`` for the SNI indicator."""
    if status is None:
        return "Offline", "WatchCtl — Daemon offline"

    connected = bool(status.get("connected", False))
    paused = bool(status.get("paused", False))
    battery = status.get("battery_percent")
    charging = bool(status.get("battery_charging", False))
    pomo_active, pomo_phase, pomo_mmss = _extract_pomodoro(status)

    pomo_text = (
        f"Pomodoro {pomo_phase} {pomo_mmss}" if pomo_active else "Pomodoro idle"
    )

    if paused:
        short = f"Paused · {pomo_mmss}" if pomo_active else "Paused"
        return short, f"WatchCtl — Paused · {pomo_text}"

    if not connected:
        short = f"Offline · {pomo_mmss}" if pomo_active else "Offline"
        return short, f"WatchCtl — Disconnected · {pomo_text}"

    if isinstance(battery, int) and not isinstance(battery, bool):
        bat_short = f"{battery}%⚡" if charging else f"{battery}%"
        bat_tip = f"{battery}% (charging)" if charging else f"{battery}%"
    else:
        bat_short = "Connected"
        bat_tip = "Battery --"

    short = f"{bat_short} · {pomo_mmss}" if pomo_active else bat_short
    tooltip = f"WatchCtl — Connected · {bat_tip} · {pomo_text}"
    return short, tooltip


def render_sni_icon_pixmap(
    connected: bool,
    battery_percent: int | None,
    paused: bool = False,
    pomodoro_active: bool = False,
    size: int = 22,
) -> tuple[int, int, bytes]:
    """Render a crisp ``size x size`` watch icon in SNI ARGB32 network byte order."""
    if size <= 0:
        raise ValueError("size must be positive")

    low_battery = (
        isinstance(battery_percent, int)
        and not isinstance(battery_percent, bool)
        and battery_percent < 20
    )

    if paused or low_battery:
        ring_color = _COLOR_AMBER
    elif connected:
        ring_color = _COLOR_CYAN
    else:
        ring_color = _COLOR_GRAY

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = max(1, size // 11)
    ring_w = max(2, size // 8)
    bbox = (pad, pad, size - 1 - pad, size - 1 - pad)

    # Dark circular watch dial interior + colored bezel ring.
    draw.ellipse(bbox, fill=_COLOR_FACE, outline=ring_color, width=ring_w)

    # Minimal watch hands inside the dial for instant recognizability.
    cx = size // 2
    cy = size // 2
    hand_len_v = max(2, size // 4)
    hand_len_h = max(2, size // 5)
    draw.line([(cx, cy), (cx, cy - hand_len_v)], fill=ring_color, width=max(1, size // 14))
    draw.line([(cx, cy), (cx + hand_len_h, cy)], fill=ring_color, width=max(1, size // 14))

    # Optional Pomodoro active accent dot in the top-right corner.
    if pomodoro_active:
        dot_r = max(2, size // 6)
        dot_bbox = (size - 1 - dot_r * 2, 0, size - 1, dot_r * 2)
        draw.ellipse(dot_bbox, fill=_COLOR_POMODORO_DOT)

    rgba = img.tobytes("raw", "RGBA")
    argb = bytearray(len(rgba))
    # Convert RGBA -> ARGB (big-endian network byte order per pixel).
    argb[0::4] = rgba[3::4]
    argb[1::4] = rgba[0::4]
    argb[2::4] = rgba[1::4]
    argb[3::4] = rgba[2::4]
    return size, size, bytes(argb)


def _format_status_header(status: dict[str, Any] | None) -> str:
    if status is None:
        return "Daemon offline"
    if status.get("paused"):
        return "Paused"
    if not status.get("connected"):
        return "Disconnected"

    parts = ["Connected"]
    battery = status.get("battery_percent")
    if isinstance(battery, int) and not isinstance(battery, bool):
        suffix = " (charging)" if status.get("battery_charging") else ""
        parts.append(f"Battery {battery}%{suffix}")
    rssi = status.get("rssi")
    if isinstance(rssi, int) and not isinstance(rssi, bool):
        parts.append(f"{rssi} dBm")
    return " · ".join(parts)


def build_menu_items(status: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Build structured Dbusmenu entries reflecting current ``watchd`` status."""
    pomo_active, pomo_phase, pomo_mmss = _extract_pomodoro(status)
    connected = bool(status and status.get("connected") and not status.get("paused"))

    if pomo_active:
        pomo_label = f"Stop Pomodoro ({pomo_phase} · {pomo_mmss})"
        pomo_action = "pomodoro_stop"
    else:
        pomo_label = "Start Pomodoro (25/5)"
        pomo_action = "pomodoro_start"

    return [
        {
            "id": MENU_ID_STATUS,
            "type": "standard",
            "label": _format_status_header(status),
            "enabled": False,
            "action": None,
        },
        {
            "id": MENU_ID_POMODORO,
            "type": "standard",
            "label": pomo_label,
            "enabled": status is not None,
            "action": pomo_action,
        },
        {
            "id": MENU_ID_SYNC_TIME,
            "type": "standard",
            "label": "Sync Time",
            "enabled": connected,
            "action": "sync_time",
        },
        {
            "id": MENU_ID_FIND_WATCH,
            "type": "standard",
            "label": "Find Watch",
            "enabled": connected,
            "action": "find_watch",
        },
        {
            "id": MENU_ID_SEPARATOR,
            "type": "separator",
            "label": "",
            "enabled": True,
            "action": None,
        },
        {
            "id": MENU_ID_OPEN_STUDIO,
            "type": "standard",
            "label": "Open WatchCtl Studio",
            "enabled": True,
            "action": "open_studio",
        },
        {
            "id": MENU_ID_QUIT,
            "type": "standard",
            "label": "Quit Indicator",
            "enabled": True,
            "action": "quit",
        },
    ]


def _default_launch_studio() -> None:
    exe = shutil.which("watchgui")
    cmd = [exe] if exe else [sys.executable, "-m", "watchgui.app"]
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        logger.warning("Failed to launch WatchCtl Studio: %s", exc)


def dispatch_menu_action(
    item_id: int,
    status: dict[str, Any] | None,
    client: Any,
    *,
    on_open_studio: Callable[[], Any] | None = None,
    on_quit: Callable[[], Any] | None = None,
    on_done: Callable[[Any, Exception | None], Any] | None = None,
) -> str | None:
    """Dispatch a Dbusmenu click on ``item_id`` to ``client`` or callbacks.

    Returns the executed action name, or ``None`` if the item has no action.
    """
    items = {entry["id"]: entry for entry in build_menu_items(status)}
    entry = items.get(item_id)
    if entry is None:
        return None
    action = entry.get("action")
    if not action:
        return None

    if action == "pomodoro_start":
        client.pomodoro_start(on_done=on_done)
    elif action == "pomodoro_stop":
        client.pomodoro_stop(on_done=on_done)
    elif action == "sync_time":
        client.sync_time(on_done=on_done)
    elif action == "find_watch":
        client.set_find(True, on_done=on_done)
    elif action == "open_studio":
        launcher = on_open_studio if on_open_studio is not None else _default_launch_studio
        launcher()
    elif action == "quit":
        if on_quit is not None:
            on_quit()
    else:
        return None
    return action


# ---------------------------------------------------------------------------
# D-Bus SNI + Dbusmenu service (Gio.DBus + GLib.MainLoop)
# ---------------------------------------------------------------------------


class WatchTrayIndicator:
    """Pure Gio.DBus StatusNotifierItem + Dbusmenu indicator for ``watchd``."""

    SNI_PATH = "/StatusNotifierItem"
    MENU_PATH = "/MenuBar"
    WATCHER_NAME = "org.kde.StatusNotifierWatcher"
    WATCHER_PATH = "/StatusNotifierWatcher"
    WATCHER_IFACE = "org.kde.StatusNotifierWatcher"

    def __init__(
        self,
        *,
        client: WatchdClient | None = None,
        socket_path: str | None = None,
        poll_interval_s: float = 3.0,
        on_open_studio: Callable[[], Any] | None = None,
    ) -> None:
        self.client = client if client is not None else WatchdClient(socket_path=socket_path)
        self.poll_interval_s = max(0.5, float(poll_interval_s))
        self._on_open_studio = on_open_studio

        self._bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._status: dict[str, Any] | None = None
        self._menu_revision: int = 1
        self._last_state_key: tuple[Any, ...] | None = None

        self._loop: Any = None
        self._conn: Any = None
        self._name_owner_id: int | None = None
        self._sni_reg_id: int | None = None
        self._menu_reg_id: int | None = None
        self._watcher_sub_id: int | None = None
        self._poll_source_id: int | None = None
        self._signal_source_ids: list[int] = []
        self._registered_with_watcher: bool = False

    # -- State & rendering ---------------------------------------------------

    def _state_key(self, status: dict[str, Any] | None) -> tuple[Any, ...]:
        if status is None:
            return (None,)
        pomo_active, pomo_phase, pomo_mmss = _extract_pomodoro(status)
        return (
            bool(status.get("connected", False)),
            bool(status.get("paused", False)),
            status.get("battery_percent"),
            bool(status.get("battery_charging", False)),
            status.get("rssi"),
            pomo_active,
            pomo_phase,
            pomo_mmss,
        )

    def _current_icon_pixmap(self) -> tuple[int, int, bytes]:
        if self._status is None:
            return render_sni_icon_pixmap(False, None, paused=False, pomodoro_active=False)
        pomo_active, _, _ = _extract_pomodoro(self._status)
        return render_sni_icon_pixmap(
            connected=bool(self._status.get("connected", False)),
            battery_percent=self._status.get("battery_percent"),
            paused=bool(self._status.get("paused", False)),
            pomodoro_active=pomo_active,
        )

    def _update_status(self, new_status: dict[str, Any] | None) -> bool:
        key = self._state_key(new_status)
        if key == self._last_state_key:
            return False
        self._status = new_status
        self._last_state_key = key
        self._menu_revision += 1
        self._emit_sni_updates()
        return True

    # -- Lifecycle -----------------------------------------------------------

    def run(self) -> int:
        """Start the GLib main loop and export the SNI D-Bus service."""
        import gi

        gi.require_version("GLib", "2.0")
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        self._loop = GLib.MainLoop()
        self._conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)

        sni_info = Gio.DBusNodeInfo.new_for_xml(_SNI_XML)
        menu_info = Gio.DBusNodeInfo.new_for_xml(_DBUSMENU_XML)

        self._sni_reg_id = self._conn.register_object(
            self.SNI_PATH,
            sni_info.interfaces[0],
            self._handle_sni_method,
            self._handle_sni_get_property,
            None,
        )
        self._menu_reg_id = self._conn.register_object(
            self.MENU_PATH,
            menu_info.interfaces[0],
            self._handle_menu_method,
            self._handle_menu_get_property,
            None,
        )

        self._name_owner_id = Gio.bus_own_name_on_connection(
            self._conn,
            self._bus_name,
            Gio.BusNameOwnerFlags.NONE,
            self._on_name_acquired,
            self._on_name_lost,
        )

        self._watcher_sub_id = self._conn.signal_subscribe(
            "org.freedesktop.DBus",
            "org.freedesktop.DBus",
            "NameOwnerChanged",
            "/org/freedesktop/DBus",
            self.WATCHER_NAME,
            Gio.DBusSignalFlags.NONE,
            self._on_watcher_owner_changed,
        )

        # Install clean SIGINT / SIGTERM handlers.
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                src_id = GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._on_unix_signal)
                self._signal_source_ids.append(src_id)
            except (AttributeError, ValueError):
                pass

        # Initial poll + periodic polling.
        self._poll_once()
        self._poll_source_id = GLib.timeout_add(
            int(self.poll_interval_s * 1000),
            self._on_poll_timer,
        )

        try:
            self._loop.run()
        finally:
            self._cleanup()
        return 0

    def quit(self) -> None:
        if self._loop is not None and self._loop.is_running():
            self._loop.quit()

    def _on_unix_signal(self) -> bool:
        self.quit()
        return False

    def _cleanup(self) -> None:
        from gi.repository import Gio, GLib

        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = None
        for src_id in self._signal_source_ids:
            GLib.source_remove(src_id)
        self._signal_source_ids.clear()

        if self._conn is not None:
            if self._watcher_sub_id is not None:
                self._conn.signal_unsubscribe(self._watcher_sub_id)
                self._watcher_sub_id = None
            if self._sni_reg_id is not None:
                self._conn.unregister_object(self._sni_reg_id)
                self._sni_reg_id = None
            if self._menu_reg_id is not None:
                self._conn.unregister_object(self._menu_reg_id)
                self._menu_reg_id = None

        if self._name_owner_id is not None:
            Gio.bus_unown_name(self._name_owner_id)
            self._name_owner_id = None

        self.client.shutdown(wait=False)

    # -- Watcher registration ------------------------------------------------

    def _on_name_acquired(self, _conn: Any, _name: str) -> None:
        self._register_with_watcher()

    def _on_name_lost(self, _conn: Any, name: str) -> None:
        logger.warning("Lost D-Bus name %s", name)

    def _on_watcher_owner_changed(
        self,
        _conn: Any,
        _sender: str,
        _path: str,
        _iface: str,
        _signal: str,
        params: Any,
    ) -> None:
        _name, _old_owner, new_owner = params.unpack()
        if new_owner:
            self._registered_with_watcher = False
            self._register_with_watcher()

    def _register_with_watcher(self) -> None:
        if self._conn is None:
            return
        from gi.repository import Gio, GLib

        try:
            self._conn.call_sync(
                self.WATCHER_NAME,
                self.WATCHER_PATH,
                self.WATCHER_IFACE,
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self._bus_name,)),
                None,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            self._registered_with_watcher = True
            logger.info("Registered %s with StatusNotifierWatcher", self._bus_name)
        except Exception as exc:
            self._registered_with_watcher = False
            logger.debug("StatusNotifierWatcher unavailable (will retry): %s", exc)

    # -- Polling -------------------------------------------------------------

    def _on_poll_timer(self) -> bool:
        if not self._registered_with_watcher:
            self._register_with_watcher()
        self._poll_once()
        return True

    def _poll_once(self) -> None:
        self.client.get_status(self._on_status_result)

    def _on_status_result(self, result: dict[str, Any] | None, error: Exception | None) -> bool:
        if error is not None or not isinstance(result, dict):
            self._update_status(None)
        else:
            self._update_status(result)
        return False

    def _on_action_done(self, _result: Any, _error: Exception | None) -> bool:
        self._poll_once()
        return False

    # -- Signal emission -----------------------------------------------------

    def _emit_sni_updates(self) -> None:
        if self._conn is None:
            return
        from gi.repository import GLib

        for sig in ("NewIcon", "NewToolTip"):
            try:
                self._conn.emit_signal(
                    None, self.SNI_PATH, "org.kde.StatusNotifierItem", sig, None
                )
            except Exception:
                pass
        try:
            self._conn.emit_signal(
                None,
                self.SNI_PATH,
                "org.kde.StatusNotifierItem",
                "NewStatus",
                GLib.Variant("(s)", ("Active",)),
            )
        except Exception:
            pass
        try:
            self._conn.emit_signal(
                None,
                self.MENU_PATH,
                "com.canonical.dbusmenu",
                "LayoutUpdated",
                GLib.Variant("(ui)", (self._menu_revision, 0)),
            )
        except Exception:
            pass

    # -- org.kde.StatusNotifierItem handlers ---------------------------------

    def _handle_sni_get_property(
        self, _conn: Any, _sender: str, _path: str, _iface: str, prop_name: str
    ) -> Any:
        from gi.repository import GLib

        if prop_name == "Category":
            return GLib.Variant("s", "Hardware")
        if prop_name == "Id":
            return GLib.Variant("s", "watchgui-tray")
        if prop_name == "Title":
            return GLib.Variant("s", "WatchCtl")
        if prop_name == "Status":
            return GLib.Variant("s", "Active")
        if prop_name == "WindowId":
            return GLib.Variant("u", 0)
        if prop_name == "IconName":
            return GLib.Variant("s", "")
        if prop_name == "IconPixmap":
            w, h, data = self._current_icon_pixmap()
            return GLib.Variant("a(iiay)", [(w, h, data)])
        if prop_name == "ToolTip":
            _short, tooltip = format_tray_summary(self._status)
            return GLib.Variant("(sa(iiay)ss)", ("", [], "WatchCtl", tooltip))
        if prop_name == "Menu":
            return GLib.Variant("o", self.MENU_PATH)
        if prop_name == "ItemIsMenu":
            return GLib.Variant("b", False)
        return None

    def _handle_sni_method(
        self,
        _conn: Any,
        _sender: str,
        _path: str,
        _iface: str,
        method_name: str,
        _params: Any,
        invocation: Any,
    ) -> None:
        if method_name == "Activate":
            launcher = self._on_open_studio or _default_launch_studio
            launcher()
        elif method_name == "SecondaryActivate":
            dispatch_menu_action(
                MENU_ID_POMODORO,
                self._status,
                self.client,
                on_open_studio=self._on_open_studio,
                on_quit=self.quit,
                on_done=self._on_action_done,
            )
        # ContextMenu and Scroll are accepted as no-ops (menu via dbusmenu).
        invocation.return_value(None)

    # -- com.canonical.dbusmenu handlers -------------------------------------

    def _menu_item_props(self, entry: dict[str, Any]) -> dict[str, Any]:
        from gi.repository import GLib

        props: dict[str, Any] = {
            "visible": GLib.Variant("b", True),
            "enabled": GLib.Variant("b", bool(entry.get("enabled", True))),
        }
        if entry.get("type") == "separator":
            props["type"] = GLib.Variant("s", "separator")
        else:
            props["type"] = GLib.Variant("s", "standard")
            props["label"] = GLib.Variant("s", str(entry.get("label", "")))
        return props

    def _build_dbusmenu_layout(self, parent_id: int) -> Any:
        from gi.repository import GLib

        items = build_menu_items(self._status)
        if parent_id == 0:
            children = [
                GLib.Variant("(ia{sv}av)", (entry["id"], self._menu_item_props(entry), []))
                for entry in items
            ]
            root_props = {"children-display": GLib.Variant("s", "submenu")}
            return (0, root_props, children)

        for entry in items:
            if entry["id"] == parent_id:
                return (entry["id"], self._menu_item_props(entry), [])
        return (parent_id, {}, [])

    def _handle_menu_get_property(
        self, _conn: Any, _sender: str, _path: str, _iface: str, prop_name: str
    ) -> Any:
        from gi.repository import GLib

        if prop_name == "Version":
            return GLib.Variant("u", 3)
        if prop_name == "TextDirection":
            return GLib.Variant("s", "ltr")
        if prop_name == "Status":
            return GLib.Variant("s", "normal")
        if prop_name == "IconThemePath":
            return GLib.Variant("as", [])
        return None

    def _handle_menu_method(
        self,
        _conn: Any,
        _sender: str,
        _path: str,
        _iface: str,
        method_name: str,
        params: Any,
        invocation: Any,
    ) -> None:
        from gi.repository import GLib

        if method_name == "GetLayout":
            parent_id, _depth, _prop_names = params.unpack()
            layout = self._build_dbusmenu_layout(int(parent_id))
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self._menu_revision, layout)))
            return

        if method_name == "GetGroupProperties":
            ids, _prop_names = params.unpack()
            items = {e["id"]: e for e in build_menu_items(self._status)}
            result = []
            for item_id in ids:
                entry = items.get(int(item_id))
                if entry is not None:
                    result.append((int(item_id), self._menu_item_props(entry)))
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (result,)))
            return

        if method_name == "GetProperty":
            item_id, prop_name = params.unpack()
            items = {e["id"]: e for e in build_menu_items(self._status)}
            entry = items.get(int(item_id))
            val = self._menu_item_props(entry).get(prop_name) if entry else None
            invocation.return_value(
                GLib.Variant("(v)", (val if val is not None else GLib.Variant("s", ""),))
            )
            return

        if method_name == "Event":
            item_id, event_id, _data, _ts = params.unpack()
            if event_id == "clicked":
                dispatch_menu_action(
                    int(item_id),
                    self._status,
                    self.client,
                    on_open_studio=self._on_open_studio,
                    on_quit=self.quit,
                    on_done=self._on_action_done,
                )
            invocation.return_value(None)
            return

        if method_name == "EventGroup":
            events = params.unpack()[0]
            for item_id, event_id, _data, _ts in events:
                if event_id == "clicked":
                    dispatch_menu_action(
                        int(item_id),
                        self._status,
                        self.client,
                        on_open_studio=self._on_open_studio,
                        on_quit=self.quit,
                        on_done=self._on_action_done,
                    )
            invocation.return_value(GLib.Variant("(ai)", ([],)))
            return

        if method_name == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
            return

        if method_name == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
            return

        invocation.return_value(None)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="watchgui-tray",
        description="GNOME top-bar StatusNotifierItem indicator for watchd.",
    )
    parser.add_argument(
        "--socket",
        default=None,
        help="Path to watchd Unix socket (defaults to $XDG_RUNTIME_DIR/watchd.sock).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=3.0,
        help="Status poll interval in seconds (default: 3.0).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Dry diagnostic mode: query watchd once, print summary & menu, and exit.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    client = WatchdClient(socket_path=args.socket)

    if args.once:
        try:
            status = client.get_status_sync()
        except Exception:
            status = None
        finally:
            client.shutdown(wait=False)

        short, tooltip = format_tray_summary(status)
        print(f"Label:   {short}")
        print(f"Tooltip: {tooltip}")
        print("Menu:")
        for item in build_menu_items(status):
            if item["type"] == "separator":
                print("  ---")
            else:
                state = "" if item["enabled"] else " [disabled]"
                print(f"  [{item['id']}] {item['label']}{state}")
        return 0

    indicator = WatchTrayIndicator(
        client=client,
        poll_interval_s=args.poll_interval,
    )
    return indicator.run()


if __name__ == "__main__":
    raise SystemExit(main())

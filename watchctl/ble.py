"""Event-driven BlueZ D-Bus BLE client for the WearPro ``c63C2`` smartwatch.

Uses ``gi.repository.Gio`` and ``GLib`` directly on the system D-Bus with zero
polling and zero blocking I/O on the main loop.

Safety invariant:
    Writes to Realtek OTA (``d0ff``) and DFU (``6287``) services or
    characteristics are unconditionally rejected with :class:`PermissionError`.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

from watchctl.config import (
    DFU_SERVICE,
    DFU_SERVICE_UUID,
    OTA_SERVICE,
    OTA_SERVICE_UUID,
    WATCH_BLE_MAC,
    short_uuid,
)
from watchctl.protocol import (
    CMD_BATTERY,
    CMD_HANDSHAKE_RESP,
    CMD_TIME_SYNC,
    DEFAULT_NOTIFY_APP_TYPE,
    SequenceGenerator,
    WearProFrame,
    build_battery_query,
    build_find_watch,
    build_handshake,
    build_immediate_alert,
    build_notification,
    build_time_sync,
    decode_frame,
    parse_battery_response,
    parse_handshake_response,
)

__all__ = [
    "RECONNECT_BACKOFF_SECONDS",
    "MIN_WRITE_PACE_MS",
    "DEFAULT_WRITE_PACE_MS",
    "SUBSCRIBED_NOTIFY_SHORTS",
    "FORBIDDEN_WRITE_SERVICE_UUIDS",
    "FORBIDDEN_WRITE_CHAR_SHORTS",
    "is_forbidden_write",
    "GattCharInfo",
    "WatchBLEClient",
]

logger = logging.getLogger(__name__)

BLUEZ_SERVICE = "org.bluez"
OBJECT_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
SERVICE_IFACE = "org.bluez.GattService1"
CHAR_IFACE = "org.bluez.GattCharacteristic1"

#: Exponential reconnect backoff schedule (seconds), capped at 30s.
RECONNECT_BACKOFF_SECONDS: tuple[int, ...] = (2, 4, 8, 15, 30)

#: Minimum inter-write pacing to keep RTL8762 BLE link stable.
MIN_WRITE_PACE_MS = 150
DEFAULT_WRITE_PACE_MS = 180

#: Default LE discovery window when the watch is uncached or unreachable.
DEFAULT_SCAN_WINDOW_S = 8
#: Guard timeout for BlueZ ServicesResolved after Connect succeeds.
DEFAULT_RESOLVE_TIMEOUT_S = 20

#: GATT characteristics subscribed automatically upon connect.
SUBSCRIBED_NOTIFY_SHORTS: tuple[str, ...] = ("c1a2", "c1a3", "2a19")

#: Primary WearPro command write characteristic.
WEARPRO_TX_SHORT = "c1a1"
#: Immediate Alert characteristic.
IMMEDIATE_ALERT_SHORT = "2a06"
#: Bluetooth SIG Battery Level characteristic.
BATTERY_LEVEL_SHORT = "2a19"

#: Strict safety denylist — NEVER write to OTA or DFU services/characteristics.
FORBIDDEN_WRITE_SERVICE_UUIDS = frozenset(
    {
        OTA_SERVICE_UUID.lower(),
        DFU_SERVICE_UUID.lower(),
    }
)
FORBIDDEN_WRITE_CHAR_SHORTS = frozenset(
    {c.short.lower() for c in OTA_SERVICE.characteristics}
    | {c.short.lower() for c in DFU_SERVICE.characteristics}
)


def _unwrap_variant(val: Any) -> Any:
    """Recursively unwrap ``GLib.Variant`` containers into plain Python values."""
    if isinstance(val, GLib.Variant):
        return _unwrap_variant(val.unpack())
    if isinstance(val, dict):
        return {k: _unwrap_variant(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_unwrap_variant(v) for v in val]
    return val


def is_forbidden_write(char_uuid: str, service_uuid: str | None = None) -> bool:
    """Return ``True`` if ``char_uuid`` or ``service_uuid`` belongs to OTA/DFU."""
    cu = char_uuid.strip().lower()
    su = (service_uuid or "").strip().lower()
    if su in FORBIDDEN_WRITE_SERVICE_UUIDS:
        return True
    s = short_uuid(cu) if len(cu) >= 8 else cu
    if s in FORBIDDEN_WRITE_CHAR_SHORTS:
        return True
    if su.startswith("0000d0ff-") or su.startswith("00006287-"):
        return True
    if (
        s.startswith("ffd")
        or s.startswith("ffe")
        or s.startswith("fff")
        or s in ("6387", "6487", "d0ff", "6287")
    ):
        return True
    return False


@dataclass(slots=True)
class GattCharInfo:
    """Resolved BlueZ ``GattCharacteristic1`` metadata."""

    path: str
    uuid: str
    short: str
    service_path: str
    service_uuid: str
    flags: tuple[str, ...]
    mtu: int | None = None
    notifying: bool = False


@dataclass(slots=True)
class _WriteItem:
    char_ref: str
    data: bytes
    write_type: str | None
    label: str
    on_complete: Callable[[bool], None] | None = None


class WatchBLEClient:
    """Persistent, event-driven BlueZ D-Bus BLE client for WearPro ``c63C2``."""

    def __init__(
        self,
        mac: str = WATCH_BLE_MAC,
        *,
        bus: Gio.DBusConnection | None = None,
        write_pace_ms: int = DEFAULT_WRITE_PACE_MS,
        scan_window_s: int = DEFAULT_SCAN_WINDOW_S,
        on_frame: Callable[[WearProFrame], None] | None = None,
    ) -> None:
        self.mac = mac.strip().upper()
        self._bus: Gio.DBusConnection | None = bus
        self._write_pace_ms = max(MIN_WRITE_PACE_MS, int(write_pace_ms))
        self._scan_window_s = max(2, int(scan_window_s))
        self._on_frame_cb = on_frame

        self._seq = SequenceGenerator()

        # Lifecycle state
        self._running = False
        self._paused = False
        self._connecting = False
        self._scanning = False
        self._started_discovery = False
        self._need_scan_before_connect = False
        self._session_initialized = False

        # BlueZ object paths and resolved GATT map
        self._adapter_path: str | None = None
        self._device_path: str | None = None
        self._chars_by_uuid: dict[str, GattCharInfo] = {}
        self._chars_by_short: dict[str, list[GattCharInfo]] = {}
        self._chars_by_path: dict[str, GattCharInfo] = {}
        self._active_notify_paths: set[str] = set()

        # Live device telemetry
        self._connected = False
        self._services_resolved = False
        self._rssi: int | None = None
        self._battery_percent: int | None = None
        self._battery_charging: bool | None = None
        self._mtu: int | None = None
        self._last_sync_at: str | None = None
        self._last_error: str | None = None
        self._device_info: dict[str, Any] | None = None

        # Paced async write queue
        self._write_queue: deque[_WriteItem] = deque()
        self._write_in_flight = False
        self._last_write_done_mono = 0.0

        # GLib source IDs and D-Bus signal subscriptions
        self._signal_sub_ids: list[int] = []
        self._backoff_index = 0
        self._reconnect_source_id: int | None = None
        self._scan_timeout_source_id: int | None = None
        self._resolve_timeout_source_id: int | None = None
        self._write_pace_source_id: int | None = None

    # -- Properties ----------------------------------------------------------

    @property
    def connected(self) -> bool:
        """``True`` when the BLE link is up and GATT services are resolved."""
        return self._connected and self._services_resolved

    @property
    def paused(self) -> bool:
        """``True`` when auto-reconnect is paused to yield the watch."""
        return self._paused

    @property
    def device_info(self) -> dict[str, Any] | None:
        """Decoded ``01/13`` handshake metadata, if received."""
        return dict(self._device_info) if self._device_info is not None else None

    def status_snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of BLE link and watch state."""
        return {
            "connected": self.connected,
            "paused": self._paused,
            "rssi": self._rssi,
            "battery_percent": self._battery_percent,
            "battery_charging": self._battery_charging,
            "mtu": self._mtu,
            "last_sync_at": self._last_sync_at,
            "last_error": self._last_error,
        }

    # -- Public lifecycle controls -------------------------------------------

    def start(self) -> None:
        """Attach to system D-Bus, register signal handlers, and begin connecting."""
        if self._running:
            return
        self._running = True
        self._paused = False
        self._backoff_index = 0

        if self._bus is None:
            self._bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

        self._subscribe_dbus_signals()
        GLib.idle_add(self._begin_connect_cycle)

    def stop(self) -> None:
        """Stop auto-reconnect, release BLE link cleanly, and unsubscribe signals."""
        self._running = False
        self._cancel_all_timers()
        self._write_queue.clear()
        self._write_in_flight = False

        if self._bus is not None:
            if self._started_discovery and self._adapter_path:
                self._stop_discovery_sync()

            for path in list(self._active_notify_paths):
                try:
                    self._bus.call_sync(
                        BLUEZ_SERVICE,
                        path,
                        CHAR_IFACE,
                        "StopNotify",
                        None,
                        None,
                        Gio.DBusCallFlags.NONE,
                        2_000,
                        None,
                    )
                except GLib.Error:
                    pass
            self._active_notify_paths.clear()

            if self._device_path and (self._connected or self._connecting):
                try:
                    self._bus.call_sync(
                        BLUEZ_SERVICE,
                        self._device_path,
                        DEVICE_IFACE,
                        "Disconnect",
                        None,
                        None,
                        Gio.DBusCallFlags.NONE,
                        3_000,
                        None,
                    )
                except GLib.Error as exc:
                    logger.debug("Disconnect during stop ignored: %s", exc.message)

            self._unsubscribe_dbus_signals()

        self._connected = False
        self._services_resolved = False
        self._connecting = False
        self._scanning = False
        self._session_initialized = False
        self._clear_gatt()

    def pause(self) -> None:
        """Disconnect cleanly and suspend auto-reconnect (yields watch to phone)."""
        logger.info("Pausing BLE client for %s", self.mac)
        self._paused = True
        self._cancel_all_timers()
        self._write_queue.clear()
        self._write_in_flight = False

        if self._started_discovery and self._adapter_path:
            self._stop_discovery_async()

        self._stop_notifications_async()

        device_path = self._device_path
        was_active = self._connected or self._connecting
        self._connected = False
        self._services_resolved = False
        self._connecting = False
        self._session_initialized = False
        self._clear_gatt()

        if device_path and was_active and self._bus is not None:
            self._call_async(
                device_path,
                DEVICE_IFACE,
                "Disconnect",
                timeout_ms=5_000,
                callback=self._on_disconnect_finished,
            )

    def resume(self) -> None:
        """Clear paused state and trigger an immediate reconnect attempt."""
        logger.info("Resuming BLE client for %s", self.mac)
        self._paused = False
        self._backoff_index = 0
        self._cancel_timer("_reconnect_source_id")
        if self._running and not self.connected and not self._connecting and not self._scanning:
            GLib.idle_add(self._begin_connect_cycle)

    # -- Public watch commands -----------------------------------------------

    def send_notify(
        self,
        title: str,
        message: str,
        app_type: int = DEFAULT_NOTIFY_APP_TYPE,
    ) -> bool:
        """Enqueue a ``06/60`` push notification to ``c1a1``."""
        frame = build_notification(
            title,
            message,
            app_type=app_type,
            seq=self._seq.next(),
        )
        return self._enqueue_write(
            WEARPRO_TX_SHORT,
            frame,
            write_type="command",
            label="notify(06/60)",
        )

    def send_find(self, enabled: bool = True) -> bool:
        """Enqueue a ``05/50`` Find Watch command to ``c1a1``."""
        frame = build_find_watch(enabled=enabled, seq=self._seq.next())
        return self._enqueue_write(
            WEARPRO_TX_SHORT,
            frame,
            write_type="command",
            label=f"find(05/50,enabled={enabled})",
        )

    def send_alert(self, level: int = 2) -> bool:
        """Enqueue a SIG Immediate Alert (``2a06``) write (level 0/1/2)."""
        payload = build_immediate_alert(level)
        return self._enqueue_write(
            IMMEDIATE_ALERT_SHORT,
            payload,
            write_type="command",
            label=f"alert(2a06,level={level})",
        )

    def sync_time(self, dt: datetime | None = None) -> bool:
        """Enqueue a ``02/20`` time synchronization frame to ``c1a1``."""
        now = dt if dt is not None else datetime.now().astimezone()
        if now.tzinfo is None:
            now = now.astimezone()
        frame = build_time_sync(now, seq=self._seq.next())
        iso_ts = now.isoformat(timespec="seconds")

        def _mark_synced(ok: bool) -> None:
            if ok:
                self._last_sync_at = iso_ts

        return self._enqueue_write(
            WEARPRO_TX_SHORT,
            frame,
            write_type="command",
            label="time_sync(02/20)",
            on_complete=_mark_synced,
        )

    def refresh_battery(self) -> bool:
        """Query battery via ``04/40`` on ``c1a1`` and read SIG ``2a19``."""
        if not self.connected:
            return False
        queued_cmd = self._enqueue_write(
            WEARPRO_TX_SHORT,
            build_battery_query(seq=self._seq.next()),
            write_type="command",
            label="battery(04/40)",
        )
        read_sig = self._read_battery_sig_async()
        return queued_cmd or read_sig

    # -- D-Bus helpers -------------------------------------------------------

    def _call_async(
        self,
        path: str,
        iface: str,
        method: str,
        params: GLib.Variant | None = None,
        reply_type: GLib.VariantType | None = None,
        timeout_ms: int = 15_000,
        callback: Callable[[Any, GLib.Error | None], None] | None = None,
    ) -> None:
        if self._bus is None:
            if callback is not None:
                callback(None, GLib.Error("System D-Bus connection not initialized"))
            return

        def _done(source: Gio.DBusConnection, res: Gio.AsyncResult, _user_data: Any) -> None:
            try:
                variant = source.call_finish(res)
                value = _unwrap_variant(variant) if variant is not None else None
                err = None
            except GLib.Error as exc:
                value = None
                err = exc
            if callback is not None:
                callback(value, err)

        self._bus.call(
            BLUEZ_SERVICE,
            path,
            iface,
            method,
            params,
            reply_type,
            Gio.DBusCallFlags.NONE,
            timeout_ms,
            None,
            _done,
            None,
        )

    def _subscribe_dbus_signals(self) -> None:
        if self._bus is None or self._signal_sub_ids:
            return
        self._signal_sub_ids.append(
            self._bus.signal_subscribe(
                BLUEZ_SERVICE,
                PROPERTIES_IFACE,
                "PropertiesChanged",
                None,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_properties_changed,
            )
        )
        self._signal_sub_ids.append(
            self._bus.signal_subscribe(
                BLUEZ_SERVICE,
                OBJECT_MANAGER_IFACE,
                "InterfacesAdded",
                "/",
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_interfaces_added,
            )
        )
        self._signal_sub_ids.append(
            self._bus.signal_subscribe(
                BLUEZ_SERVICE,
                OBJECT_MANAGER_IFACE,
                "InterfacesRemoved",
                "/",
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_interfaces_removed,
            )
        )

    def _unsubscribe_dbus_signals(self) -> None:
        if self._bus is None:
            self._signal_sub_ids.clear()
            return
        for sub_id in self._signal_sub_ids:
            try:
                self._bus.signal_unsubscribe(sub_id)
            except Exception:
                pass
        self._signal_sub_ids.clear()

    # -- Timer management ----------------------------------------------------

    def _cancel_timer(self, attr: str) -> None:
        source_id = getattr(self, attr)
        if source_id is not None:
            GLib.source_remove(source_id)
            setattr(self, attr, None)

    def _cancel_all_timers(self) -> None:
        self._cancel_timer("_reconnect_source_id")
        self._cancel_timer("_scan_timeout_source_id")
        self._cancel_timer("_resolve_timeout_source_id")
        self._cancel_timer("_write_pace_source_id")

    # -- Connection & LE discovery state machine -----------------------------

    def _schedule_reconnect(self, reason: str | None = None) -> None:
        if reason:
            self._last_error = reason
        if not self._running or self._paused:
            return
        if self.connected or self._connecting or self._scanning:
            return
        if self._reconnect_source_id is not None:
            return

        delay = RECONNECT_BACKOFF_SECONDS[
            min(self._backoff_index, len(RECONNECT_BACKOFF_SECONDS) - 1)
        ]
        self._backoff_index = min(
            self._backoff_index + 1, len(RECONNECT_BACKOFF_SECONDS) - 1
        )
        logger.info(
            "Scheduling reconnect to %s in %ds%s",
            self.mac,
            delay,
            f" ({reason})" if reason else "",
        )
        self._reconnect_source_id = GLib.timeout_add_seconds(
            delay, self._on_reconnect_timeout
        )

    def _on_reconnect_timeout(self) -> bool:
        self._reconnect_source_id = None
        self._begin_connect_cycle()
        return False

    def _begin_connect_cycle(self) -> bool:
        if not self._running or self._paused:
            return False
        if self.connected or self._connecting or self._scanning:
            return False

        self._connecting = True
        self._call_async(
            "/",
            OBJECT_MANAGER_IFACE,
            "GetManagedObjects",
            reply_type=GLib.VariantType("(a{oa{sa{sv}}})"),
            timeout_ms=10_000,
            callback=self._on_managed_objects_for_connect,
        )
        return False

    def _on_managed_objects_for_connect(
        self, result: Any, err: GLib.Error | None
    ) -> None:
        if not self._running or self._paused:
            self._connecting = False
            return
        if err is not None or not result:
            self._connecting = False
            msg = err.message if err is not None else "Empty BlueZ object tree"
            logger.warning("GetManagedObjects failed: %s", msg)
            self._schedule_reconnect(f"BlueZ GetManagedObjects failed: {msg}")
            return

        objects: dict[str, dict[str, dict[str, Any]]] = result[0]
        adapter_path: str | None = None
        device_path: str | None = None
        device_props: dict[str, Any] = {}

        for path, ifaces in objects.items():
            if ADAPTER_IFACE in ifaces and adapter_path is None:
                adapter_path = path
            if DEVICE_IFACE in ifaces:
                addr = str(ifaces[DEVICE_IFACE].get("Address", "")).upper()
                if addr == self.mac:
                    device_path = path
                    device_props = ifaces[DEVICE_IFACE]

        self._adapter_path = adapter_path
        if device_path is None:
            self._connecting = False
            if adapter_path is None:
                logger.warning("No Bluetooth adapter exposed by BlueZ")
                self._schedule_reconnect("No BlueZ adapter found")
                return
            logger.info("Watch %s not cached in BlueZ; starting LE scan", self.mac)
            self._start_le_discovery()
            return

        self._device_path = device_path
        if "RSSI" in device_props:
            self._rssi = int(device_props["RSSI"])
        self._connected = bool(device_props.get("Connected", False))
        self._services_resolved = bool(device_props.get("ServicesResolved", False))

        if self._connected:
            self._connecting = False
            if self._services_resolved:
                logger.info("Watch %s already connected and resolved", self.mac)
                self._populate_gatt_from_objects(objects)
                self._on_ready_session()
            else:
                logger.info("Watch %s connected; awaiting ServicesResolved", self.mac)
                self._arm_resolve_timeout()
            return

        if self._need_scan_before_connect and adapter_path is not None:
            self._connecting = False
            self._need_scan_before_connect = False
            logger.info("Watch %s previously unreachable; running LE discovery", self.mac)
            self._start_le_discovery()
            return

        self._initiate_connect()

    def _start_le_discovery(self) -> None:
        if not self._running or self._paused or self._adapter_path is None:
            return
        if self._scanning:
            return
        self._scanning = True
        self._started_discovery = False

        # Explicitly filter to BLE transport (required on RTL8762 dual-mode watch)
        self._call_async(
            self._adapter_path,
            ADAPTER_IFACE,
            "SetDiscoveryFilter",
            params=GLib.Variant("(a{sv})", ({"Transport": GLib.Variant("s", "le")},)),
            timeout_ms=5_000,
            callback=self._on_discovery_filter_set,
        )

    def _on_discovery_filter_set(self, _res: Any, err: GLib.Error | None) -> None:
        if not self._running or self._paused or not self._scanning:
            self._scanning = False
            return
        if err is not None:
            logger.debug("SetDiscoveryFilter warning: %s", err.message)
        if self._adapter_path is None:
            self._scanning = False
            self._schedule_reconnect("BlueZ adapter disappeared")
            return

        self._call_async(
            self._adapter_path,
            ADAPTER_IFACE,
            "StartDiscovery",
            timeout_ms=5_000,
            callback=self._on_discovery_started,
        )

    def _on_discovery_started(self, _res: Any, err: GLib.Error | None) -> None:
        if not self._running or self._paused or not self._scanning:
            if err is None:
                self._started_discovery = True
                self._stop_discovery_async()
            self._scanning = False
            return

        if err is None:
            self._started_discovery = True
        elif "InProgress" not in err.message:
            logger.warning("StartDiscovery failed: %s", err.message)
            self._scanning = False
            if self._device_path is not None:
                self._connecting = True
                self._initiate_connect()
            else:
                self._schedule_reconnect(f"LE discovery failed: {err.message}")
            return

        self._cancel_timer("_scan_timeout_source_id")
        self._scan_timeout_source_id = GLib.timeout_add_seconds(
            self._scan_window_s, self._on_scan_timeout
        )

    def _on_scan_timeout(self) -> bool:
        self._scan_timeout_source_id = None
        if not self._scanning:
            return False
        self._scanning = False
        self._stop_discovery_async()

        if not self._running or self._paused:
            return False

        if self._device_path is not None:
            logger.debug("LE scan window finished; attempting Connect to %s", self.mac)
            self._connecting = True
            self._initiate_connect()
        else:
            self._schedule_reconnect(f"Device {self.mac} not found during LE scan")
        return False

    def _finish_scan_and_connect(self) -> None:
        if not self._scanning:
            return
        self._scanning = False
        self._cancel_timer("_scan_timeout_source_id")
        self._stop_discovery_async()
        if self._running and not self._paused and not self._connecting and not self.connected:
            self._connecting = True
            self._initiate_connect()

    def _stop_discovery_async(self) -> None:
        if not self._started_discovery or self._adapter_path is None:
            return
        adapter = self._adapter_path
        self._started_discovery = False

        def _after_stop(_res: Any, _err: GLib.Error | None) -> None:
            self._call_async(
                adapter,
                ADAPTER_IFACE,
                "SetDiscoveryFilter",
                params=GLib.Variant("(a{sv})", ({},)),
                timeout_ms=5_000,
            )

        self._call_async(
            adapter,
            ADAPTER_IFACE,
            "StopDiscovery",
            timeout_ms=5_000,
            callback=_after_stop,
        )

    def _stop_discovery_sync(self) -> None:
        if not self._started_discovery or self._adapter_path is None or self._bus is None:
            return
        adapter = self._adapter_path
        self._started_discovery = False
        try:
            self._bus.call_sync(
                BLUEZ_SERVICE,
                adapter,
                ADAPTER_IFACE,
                "StopDiscovery",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                2_000,
                None,
            )
        except GLib.Error:
            pass
        try:
            self._bus.call_sync(
                BLUEZ_SERVICE,
                adapter,
                ADAPTER_IFACE,
                "SetDiscoveryFilter",
                GLib.Variant("(a{sv})", ({},)),
                None,
                Gio.DBusCallFlags.NONE,
                2_000,
                None,
            )
        except GLib.Error:
            pass

    def _initiate_connect(self) -> None:
        if not self._running or self._paused or self._device_path is None:
            self._connecting = False
            return
        logger.info("Connecting to %s (%s)", self.mac, self._device_path)
        self._call_async(
            self._device_path,
            DEVICE_IFACE,
            "Connect",
            timeout_ms=20_000,
            callback=self._on_connect_finished,
        )

    def _on_connect_finished(self, _res: Any, err: GLib.Error | None) -> None:
        self._connecting = False
        if not self._running or self._paused:
            if err is None and self._device_path:
                self._call_async(
                    self._device_path,
                    DEVICE_IFACE,
                    "Disconnect",
                    timeout_ms=5_000,
                )
            return

        if err is not None:
            logger.warning("Connect to %s failed: %s", self.mac, err.message)
            self._need_scan_before_connect = True
            self._schedule_reconnect(f"Connect failed: {err.message}")
            return

        self._connected = True
        self._need_scan_before_connect = False
        self._last_error = None
        logger.info("Connected to %s; checking ServicesResolved", self.mac)

        if self._device_path is None:
            return
        self._call_async(
            self._device_path,
            PROPERTIES_IFACE,
            "GetAll",
            params=GLib.Variant("(s)", (DEVICE_IFACE,)),
            reply_type=GLib.VariantType("(a{sv})"),
            timeout_ms=10_000,
            callback=self._on_device_props_after_connect,
        )

    def _on_device_props_after_connect(
        self, res: Any, err: GLib.Error | None
    ) -> None:
        if not self._running or self._paused or not self._connected:
            return
        if err is None and res:
            props = res[0]
            if "RSSI" in props:
                self._rssi = int(props["RSSI"])
            self._connected = bool(props.get("Connected", self._connected))
            self._services_resolved = bool(props.get("ServicesResolved", False))

        if not self._connected:
            self._schedule_reconnect("Disconnected before ServicesResolved")
            return

        if self._services_resolved:
            self._resolve_gatt_and_init()
        else:
            self._arm_resolve_timeout()

    def _arm_resolve_timeout(self) -> None:
        self._cancel_timer("_resolve_timeout_source_id")
        self._resolve_timeout_source_id = GLib.timeout_add_seconds(
            DEFAULT_RESOLVE_TIMEOUT_S, self._on_resolve_timeout
        )

    def _on_resolve_timeout(self) -> bool:
        self._resolve_timeout_source_id = None
        if self._connected and not self._services_resolved:
            logger.warning("Timed out waiting for ServicesResolved on %s", self.mac)
            self._last_error = "Timed out waiting for ServicesResolved"
            if self._device_path:
                self._call_async(
                    self._device_path,
                    DEVICE_IFACE,
                    "Disconnect",
                    timeout_ms=5_000,
                    callback=self._on_disconnect_finished,
                )
        return False

    def _on_disconnect_finished(self, _res: Any, err: GLib.Error | None) -> None:
        if err is not None:
            logger.debug("Disconnect warning: %s", err.message)

    # -- GATT resolution & session initialization ----------------------------

    def _clear_gatt(self) -> None:
        self._chars_by_uuid.clear()
        self._chars_by_short.clear()
        self._chars_by_path.clear()
        self._active_notify_paths.clear()
        self._mtu = None

    def _resolve_gatt_and_init(self) -> None:
        if self._session_initialized or not self._connected or not self._running or self._paused:
            return
        self._cancel_timer("_resolve_timeout_source_id")
        self._call_async(
            "/",
            OBJECT_MANAGER_IFACE,
            "GetManagedObjects",
            reply_type=GLib.VariantType("(a{oa{sa{sv}}})"),
            timeout_ms=10_000,
            callback=self._on_managed_objects_for_gatt,
        )

    def _on_managed_objects_for_gatt(
        self, res: Any, err: GLib.Error | None
    ) -> None:
        if not self._running or self._paused or not self._connected:
            return
        if err is not None or not res:
            msg = err.message if err is not None else "Empty object tree"
            logger.warning("Failed to resolve GATT objects: %s", msg)
            self._last_error = f"GATT discovery failed: {msg}"
            return
        self._populate_gatt_from_objects(res[0])
        self._on_ready_session()

    def _populate_gatt_from_objects(
        self, objects: dict[str, dict[str, dict[str, Any]]]
    ) -> None:
        if self._device_path is None:
            return
        prefix = self._device_path + "/"
        services_by_path: dict[str, str] = {}
        chars_raw: list[tuple[str, dict[str, Any]]] = []

        for path, ifaces in sorted(objects.items()):
            if not path.startswith(prefix):
                continue
            if SERVICE_IFACE in ifaces:
                services_by_path[path] = str(
                    ifaces[SERVICE_IFACE].get("UUID", "")
                ).lower()
            elif CHAR_IFACE in ifaces:
                chars_raw.append((path, ifaces[CHAR_IFACE]))

        self._chars_by_uuid.clear()
        self._chars_by_short.clear()
        self._chars_by_path.clear()
        self._mtu = None

        for path, props in chars_raw:
            svc_path = str(props.get("Service", ""))
            svc_uuid = services_by_path.get(svc_path, "")
            uuid = str(props.get("UUID", "")).lower()
            s = short_uuid(uuid) if len(uuid) >= 8 else uuid
            mtu_raw = props.get("MTU")
            mtu_val = int(mtu_raw) if mtu_raw is not None else None
            info = GattCharInfo(
                path=path,
                uuid=uuid,
                short=s,
                service_path=svc_path,
                service_uuid=svc_uuid,
                flags=tuple(str(f) for f in props.get("Flags", ())),
                mtu=mtu_val,
                notifying=bool(props.get("Notifying", False)),
            )
            self._chars_by_uuid[uuid] = info
            self._chars_by_short.setdefault(s, []).append(info)
            self._chars_by_path[path] = info
            if s in ("c1a1", "c1a2") and mtu_val is not None:
                self._mtu = mtu_val

        if self._mtu is None:
            for ch in self._chars_by_path.values():
                if ch.mtu is not None:
                    self._mtu = ch.mtu
                    break

        logger.info(
            "Resolved %d GATT characteristics for %s (mtu=%s)",
            len(self._chars_by_path),
            self.mac,
            self._mtu,
        )

    def resolve_char(self, ref: str) -> GattCharInfo | None:
        """Resolve a characteristic by full 128-bit UUID or 16-bit short alias."""
        key = ref.strip().lower()
        if key in self._chars_by_uuid:
            return self._chars_by_uuid[key]
        matches = self._chars_by_short.get(key)
        return matches[0] if matches else None

    def _on_ready_session(self) -> None:
        if self._session_initialized or not self._connected or self._paused:
            return
        self._session_initialized = True
        self._backoff_index = 0
        self._last_error = None

        # Subscribe to c1a2, c1a3, 2a19 first, then read 2a19 and run init sequence.
        targets: list[GattCharInfo] = []
        for short_ref in SUBSCRIBED_NOTIFY_SHORTS:
            ch = self.resolve_char(short_ref)
            if ch is None:
                continue
            if "notify" not in ch.flags and "indicate" not in ch.flags:
                continue
            if ch.notifying:
                self._active_notify_paths.add(ch.path)
            else:
                targets.append(ch)

        if not targets:
            self._run_post_subscribe_init()
            return

        remaining = len(targets)

        def _on_sub_done(ch: GattCharInfo, _res: Any, err: GLib.Error | None) -> None:
            nonlocal remaining
            if err is None:
                ch.notifying = True
                self._active_notify_paths.add(ch.path)
                logger.debug("Subscribed to GATT notify %s (%s)", ch.short, ch.path)
            else:
                logger.warning("StartNotify failed on %s: %s", ch.short, err.message)
            remaining -= 1
            if remaining == 0 and self._connected and self._session_initialized and not self._paused:
                self._run_post_subscribe_init()

        for ch in targets:
            self._call_async(
                ch.path,
                CHAR_IFACE,
                "StartNotify",
                timeout_ms=10_000,
                callback=lambda res, err, c=ch: _on_sub_done(c, res, err),
            )

    def _run_post_subscribe_init(self) -> None:
        # 1. Read standard SIG battery characteristic (2a19)
        self._read_battery_sig_async()

        # 2. Enqueue WearPro init commands: handshake -> time_sync -> battery_query
        self._enqueue_write(
            WEARPRO_TX_SHORT,
            build_handshake(seq=self._seq.next()),
            write_type="command",
            label="handshake(01/12)",
        )
        self.sync_time()
        self._enqueue_write(
            WEARPRO_TX_SHORT,
            build_battery_query(seq=self._seq.next()),
            write_type="command",
            label="battery(04/40)",
        )

    def _read_battery_sig_async(self) -> bool:
        ch = self.resolve_char(BATTERY_LEVEL_SHORT)
        if ch is None or "read" not in ch.flags or not self.connected:
            return False

        def _on_read(res: Any, err: GLib.Error | None) -> None:
            if err is not None:
                logger.debug("Read 2a19 battery failed: %s", err.message)
                return
            if res and len(res[0]) >= 1:
                pct = int(bytes(res[0])[0])
                if 0 <= pct <= 100:
                    self._battery_percent = pct
                    logger.info("Battery (SIG 2a19): %d%%", pct)

        self._call_async(
            ch.path,
            CHAR_IFACE,
            "ReadValue",
            params=GLib.Variant("(a{sv})", ({},)),
            reply_type=GLib.VariantType("(ay)"),
            timeout_ms=10_000,
            callback=_on_read,
        )
        return True

    def _stop_notifications_async(self) -> None:
        for path in list(self._active_notify_paths):
            self._call_async(path, CHAR_IFACE, "StopNotify", timeout_ms=3_000)
        self._active_notify_paths.clear()

    # -- Paced async write queue ---------------------------------------------

    def _enqueue_write(
        self,
        char_ref: str,
        data: bytes,
        *,
        write_type: str | None = None,
        label: str = "",
        on_complete: Callable[[bool], None] | None = None,
    ) -> bool:
        # Enforce safety denylist even before checking connection state.
        ch = self.resolve_char(char_ref)
        if is_forbidden_write(
            ch.uuid if ch is not None else char_ref,
            ch.service_uuid if ch is not None else None,
        ):
            raise PermissionError(
                f"SAFETY BLOCK: Refusing write to forbidden OTA/DFU characteristic '{char_ref}'"
            )

        if not self.connected or ch is None:
            return False

        self._write_queue.append(
            _WriteItem(
                char_ref=ch.uuid,
                data=bytes(data),
                write_type=write_type,
                label=label or ch.short,
                on_complete=on_complete,
            )
        )
        self._pump_write_queue()
        return True

    def _pump_write_queue(self) -> None:
        if (
            self._write_in_flight
            or not self._write_queue
            or not self.connected
            or self._paused
        ):
            return

        if self._last_write_done_mono > 0.0:
            elapsed_ms = (time.monotonic() - self._last_write_done_mono) * 1000.0
            remaining_ms = int(self._write_pace_ms - elapsed_ms)
            if remaining_ms > 0:
                if self._write_pace_source_id is None:
                    self._write_pace_source_id = GLib.timeout_add(
                        remaining_ms, self._on_write_pace_timer
                    )
                return

        item = self._write_queue.popleft()
        ch = self.resolve_char(item.char_ref)
        if ch is None:
            logger.warning("Dropping write %s: characteristic gone", item.label)
            if item.on_complete is not None:
                item.on_complete(False)
            self._pump_write_queue()
            return

        # Second safety check immediately prior to D-Bus WriteValue
        if is_forbidden_write(ch.uuid, ch.service_uuid):
            raise PermissionError(
                f"SAFETY BLOCK: Refusing write to forbidden OTA/DFU characteristic "
                f"{ch.short} ({ch.uuid}) in service {ch.service_uuid}"
            )

        options: dict[str, GLib.Variant] = {}
        if item.write_type is not None:
            options["type"] = GLib.Variant("s", item.write_type)
        elif "write-without-response" in ch.flags:
            options["type"] = GLib.Variant("s", "command")
        elif "write" in ch.flags:
            options["type"] = GLib.Variant("s", "request")

        self._write_in_flight = True
        logger.debug("TX %s -> %s (%dB)", item.label, ch.short, len(item.data))
        self._call_async(
            ch.path,
            CHAR_IFACE,
            "WriteValue",
            params=GLib.Variant("(aya{sv})", (list(item.data), options)),
            timeout_ms=10_000,
            callback=lambda res, err, it=item: self._on_write_finished(it, res, err),
        )

    def _on_write_finished(
        self, item: _WriteItem, _res: Any, err: GLib.Error | None
    ) -> None:
        self._write_in_flight = False
        self._last_write_done_mono = time.monotonic()

        if err is not None:
            logger.warning("WriteValue %s failed: %s", item.label, err.message)
            self._last_error = f"BLE write failed ({item.label}): {err.message}"
            if item.on_complete is not None:
                item.on_complete(False)
        else:
            if item.on_complete is not None:
                item.on_complete(True)

        if self._write_queue and self.connected and not self._paused:
            if self._write_pace_source_id is None:
                self._write_pace_source_id = GLib.timeout_add(
                    self._write_pace_ms, self._on_write_pace_timer
                )

    def _on_write_pace_timer(self) -> bool:
        self._write_pace_source_id = None
        self._pump_write_queue()
        return False

    # -- D-Bus signal handlers -----------------------------------------------

    def _on_interfaces_added(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        _signal_name: str,
        parameters: GLib.Variant,
    ) -> None:
        path, ifaces = _unwrap_variant(parameters)
        if DEVICE_IFACE not in ifaces:
            return
        props = ifaces[DEVICE_IFACE]
        if str(props.get("Address", "")).upper() != self.mac:
            return

        self._device_path = path
        if "RSSI" in props:
            self._rssi = int(props["RSSI"])
        logger.info("Discovered watch %s at %s", self.mac, path)
        if self._scanning:
            self._finish_scan_and_connect()

    def _on_interfaces_removed(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        _signal_name: str,
        parameters: GLib.Variant,
    ) -> None:
        path, ifaces = _unwrap_variant(parameters)
        if path == self._device_path and DEVICE_IFACE in ifaces:
            logger.info("BlueZ removed device object %s", path)
            self._device_path = None
            self._handle_disconnect()

    def _on_properties_changed(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        object_path: str,
        _interface_name: str,
        _signal_name: str,
        parameters: GLib.Variant,
    ) -> None:
        iface, changed, _invalidated = _unwrap_variant(parameters)

        if iface == DEVICE_IFACE and object_path == self._device_path:
            self._handle_device_properties_changed(changed)
        elif iface == CHAR_IFACE and object_path in self._chars_by_path:
            self._handle_char_properties_changed(object_path, changed)

    def _handle_device_properties_changed(self, changed: dict[str, Any]) -> None:
        if "RSSI" in changed:
            self._rssi = int(changed["RSSI"])
            # Device advertised while scanning -> connect right away.
            if self._scanning and not self._connected:
                self._finish_scan_and_connect()

        if "Connected" in changed:
            now_connected = bool(changed["Connected"])
            was_connected = self._connected
            self._connected = now_connected
            if not now_connected:
                if was_connected or self._session_initialized:
                    logger.info("Watch %s disconnected", self.mac)
                self._handle_disconnect()
                return

        if "ServicesResolved" in changed:
            resolved = bool(changed["ServicesResolved"])
            self._services_resolved = resolved
            if resolved and self._connected and not self._session_initialized:
                self._resolve_gatt_and_init()

    def _handle_disconnect(self) -> None:
        self._connected = False
        self._services_resolved = False
        self._session_initialized = False
        self._cancel_timer("_resolve_timeout_source_id")
        self._cancel_timer("_write_pace_source_id")
        self._write_queue.clear()
        self._write_in_flight = False
        self._clear_gatt()
        if self._running and not self._paused:
            self._schedule_reconnect("BLE disconnected")

    def _handle_char_properties_changed(
        self, object_path: str, changed: dict[str, Any]
    ) -> None:
        ch = self._chars_by_path.get(object_path)
        if ch is None:
            return

        if "MTU" in changed:
            ch.mtu = int(changed["MTU"])
            if ch.short in ("c1a1", "c1a2"):
                self._mtu = ch.mtu

        if "Value" not in changed:
            return

        data = bytes(changed["Value"])
        if ch.short == BATTERY_LEVEL_SHORT:
            if len(data) >= 1 and 0 <= data[0] <= 100:
                self._battery_percent = int(data[0])
                logger.info("Battery notify (2a19): %d%%", self._battery_percent)
            return

        if ch.short == "c1a2":
            self._handle_c1a2_payload(data)
        elif ch.short == "c1a3":
            logger.debug("RX c1a3 (%dB): %s", len(data), data.hex())

    def _handle_c1a2_payload(self, data: bytes) -> None:
        try:
            frame = decode_frame(data)
        except ValueError as exc:
            logger.debug("Ignoring invalid c1a2 frame (%s): %s", exc, data.hex())
            return

        logger.debug(
            "RX c1a2 seq=%d cmd=%02x/%02x len=%d",
            frame.seq,
            frame.group,
            frame.subcmd,
            len(frame.value),
        )

        if frame.cmd == CMD_HANDSHAKE_RESP:
            try:
                self._device_info = parse_handshake_response(frame)
                logger.info(
                    "Handshake OK: fw=%s id=0x%04x",
                    self._device_info["firmware_version"],
                    self._device_info["device_id"],
                )
            except ValueError as exc:
                logger.warning("Malformed handshake response: %s", exc)
        elif frame.cmd == CMD_BATTERY:
            try:
                pct, charging = parse_battery_response(frame)
                self._battery_percent = pct
                self._battery_charging = charging
                logger.info("Battery (04/40): %d%% charging=%s", pct, charging)
            except ValueError as exc:
                logger.warning("Malformed battery response: %s", exc)
        elif frame.cmd == CMD_TIME_SYNC:
            if len(frame.value) == 0 or frame.value[0] == 0x00:
                self._last_sync_at = datetime.now().astimezone().isoformat(
                    timespec="seconds"
                )
                logger.debug("Time sync ACK received")

        if self._on_frame_cb is not None:
            try:
                self._on_frame_cb(frame)
            except Exception:
                logger.exception("Unhandled error in on_frame callback")

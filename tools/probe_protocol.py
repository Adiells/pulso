#!/usr/bin/env python3
"""BLE protocol probing and reverse-engineering CLI for WearPro c63C2 (RTL8762).

Uses BlueZ D-Bus (``org.bluez`` on the system bus) directly via PyGObject
(``gi.repository.Gio`` + ``GLib.MainLoop``) — no ``bleak`` or ``bluetoothctl``
required.

SAFETY:
    Writing to Realtek OTA (``0000d0ff-*``) and DFU (``00006287-*``) services
    is unconditionally blocked in :meth:`BlueZWatchClient.write_characteristic`.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# Ensure repo root is importable when invoked as `python3 tools/probe_protocol.py`.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

from watchctl.config import (
    BATTERY_SERVICE,
    DFU_SERVICE,
    DFU_SERVICE_UUID,
    DTS_NOTIFY_SHORT,
    DTS_RW_SHORT,
    DTS_SERVICE,
    DTS_WRITE_SHORT,
    FAST_TRANSFER_SERVICE,
    IMMEDIATE_ALERT_SERVICE,
    OTA_SERVICE,
    OTA_SERVICE_UUID,
    WATCH_BLE_MAC,
    short_uuid,
)

BLUEZ_SERVICE = "org.bluez"
OBJECT_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
SERVICE_IFACE = "org.bluez.GattService1"
CHAR_IFACE = "org.bluez.GattCharacteristic1"
DESC_IFACE = "org.bluez.GattDescriptor1"

# Strict write denylist — NEVER write to OTA or DFU services/characteristics.
FORBIDDEN_WRITE_SERVICE_UUIDS = frozenset({
    OTA_SERVICE_UUID.lower(),
    DFU_SERVICE_UUID.lower(),
})
FORBIDDEN_WRITE_CHAR_SHORTS = frozenset(
    {c.short.lower() for c in OTA_SERVICE.characteristics}
    | {c.short.lower() for c in DFU_SERVICE.characteristics}
)

# Minimum pacing between consecutive GATT writes (RTL8762 stability).
MIN_WRITE_PACE_S = 0.30
DEFAULT_WRITE_PACE_S = 0.45

# Default notification characteristics to monitor.
DEFAULT_NOTIFY_SHORTS = ("ff03", "c1a2", "c1a3", "2a19")

# Safe read-only inspection targets during `dump`.
SAFE_DUMP_READ_SHORTS = (
    "2a19",
    "ff04",
    "ffd1",
    "ffd2",
    "ffd3",
    "ffd4",
    "ffd5",
    "ffd6",
    "ffd7",
    "ffd8",
    "ffe0",
    "fff1",
    "fff2",
    "fff3",
    "c1a1",
    "c1a2",
    "c1a3",
    "fea1",
    "fec9",
)


def fmt_hex(data: bytes | bytearray | list[int]) -> str:
    return " ".join(f"{b:02x}" for b in data)


def fmt_ascii(data: bytes | bytearray | list[int]) -> str:
    raw = bytes(data)
    printable = "".join(chr(b) if 32 <= b < 127 else "." for b in raw)
    return printable


def ts_now() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]


def unwrap_variant(val: Any) -> Any:
    """Recursively unwrap GLib.Variant values into plain Python objects."""
    if isinstance(val, GLib.Variant):
        return unwrap_variant(val.unpack())
    if isinstance(val, dict):
        return {k: unwrap_variant(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [unwrap_variant(v) for v in val]
    return val


def is_forbidden_write(char_uuid: str, service_uuid: str | None = None) -> bool:
    cu = char_uuid.strip().lower()
    su = (service_uuid or "").strip().lower()
    if su in FORBIDDEN_WRITE_SERVICE_UUIDS:
        return True
    s = short_uuid(cu) if len(cu) >= 8 else cu
    if s in FORBIDDEN_WRITE_CHAR_SHORTS:
        return True
    if su.startswith("0000d0ff-") or su.startswith("00006287-"):
        return True
    if s.startswith("ffd") or s.startswith("ffe") or s.startswith("fff") or s in ("6387", "6487"):
        return True
    return False


def crc16_arc(data: bytes) -> int:
    """CRC-16/ARC (IBM, poly 0x8005 reflected 0xA001, init 0x0000)."""
    crc = 0x0000
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if (crc & 1) else (crc >> 1)
    return crc & 0xFFFF


def crc16_ccitt_false(data: bytes) -> int:
    """CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if (crc & 0x8000) else (crc << 1) & 0xFFFF
    return crc & 0xFFFF


def build_realtek_l1_frame(l2_payload: bytes, seq: int = 1, crc_fn: Callable[[bytes], int] = crc16_ccitt_false) -> bytes:
    """Build Realtek BWPS L1 frame (8-byte header + L2 payload)."""
    crc = crc_fn(l2_payload)
    return (
        bytes([0xAB, 0x00])
        + len(l2_payload).to_bytes(2, "big")
        + crc.to_bytes(2, "big")
        + (seq & 0xFFFF).to_bytes(2, "big")
        + l2_payload
    )


# ---------------------------------------------------------------------------
# WearPro frame builders
# ---------------------------------------------------------------------------


def build_wearpro_frame(cmd: int, payload: bytes = b"", direction: int = 0x80) -> bytes:
    """Build standard WearPro / DT NO.1 ``0xAB`` frame.

    Layout: ``AB <len_hi> <len_lo> FF <cmd> <direction> <payload...>``
    where ``len`` is the byte count from ``0xFF`` through the end of payload.
    """
    body = bytes([0xFF, cmd & 0xFF, direction & 0xFF]) + payload
    length = len(body)
    return bytes([0xAB, (length >> 8) & 0xFF, length & 0xFF]) + body


def build_find_watch_frame(enable: bool = True) -> bytes:
    return build_wearpro_frame(0x71, bytes([0x01 if enable else 0x00]))


def build_time_sync_frame(dt: datetime.datetime | None = None) -> bytes:
    now = dt or datetime.datetime.now()
    payload = bytes([
        0x00,
        (now.year >> 8) & 0xFF,
        now.year & 0xFF,
        now.month & 0xFF,
        now.day & 0xFF,
        now.hour & 0xFF,
        now.minute & 0xFF,
        now.second & 0xFF,
    ])
    return build_wearpro_frame(0x93, payload)


def build_notify_frame(
    title: str,
    message: str,
    msg_type: int = 0x03,
    sub_flag: int = 0x02,
    max_bytes: int = 128,
) -> bytes:
    text = f"{title}: {message}" if title and message else (title or message)
    encoded = text.encode("utf-8")[:max_bytes]
    payload = bytes([msg_type & 0xFF, sub_flag & 0xFF]) + encoded
    return build_wearpro_frame(0x72, payload)


def chunk_wearpro_frame(frame: bytes, att_payload_mtu: int = 20) -> list[bytes]:
    """Split a WearPro ``0xAB`` frame across BLE ATT packets if larger than MTU.

    WearPro multi-packet continuation packets are prefixed with a 1-byte
    sequence number ``0x00, 0x01, ...``.
    """
    mtu = max(20, att_payload_mtu)
    if len(frame) <= mtu:
        return [frame]
    chunks = [frame[:mtu]]
    rest = frame[mtu:]
    seq = 0
    while rest:
        take = mtu - 1
        chunks.append(bytes([seq & 0xFF]) + rest[:take])
        rest = rest[take:]
        seq += 1
    return chunks


# ---------------------------------------------------------------------------
# GATT model discovered from BlueZ
# ---------------------------------------------------------------------------


@dataclass
class BlueZGattChar:
    path: str
    uuid: str
    short: str
    service_path: str
    service_uuid: str
    flags: list[str]
    mtu: int | None = None
    notifying: bool = False
    descriptors: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class BlueZGattService:
    path: str
    uuid: str
    short: str
    primary: bool
    characteristics: list[BlueZGattChar] = field(default_factory=list)


@dataclass
class NotifyEvent:
    timestamp: float
    wall_time: str
    char_uuid: str
    char_short: str
    path: str
    data: bytes


# ---------------------------------------------------------------------------
# BlueZ D-Bus Client
# ---------------------------------------------------------------------------


class BlueZWatchClient:
    """Synchronous/event-loop BlueZ D-Bus client for a single BLE device."""

    def __init__(
        self,
        mac: str = WATCH_BLE_MAC,
        pace_s: float = DEFAULT_WRITE_PACE_S,
        timeout_s: float = 20.0,
        verbose: bool = True,
    ) -> None:
        self.mac = mac.upper()
        self.pace_s = max(MIN_WRITE_PACE_S, pace_s)
        self.timeout_s = timeout_s
        self.verbose = verbose

        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self.adapter_path: str | None = None
        self.device_path: str | None = None
        self.connected_by_us = False
        self._last_write_mono = 0.0

        self.services: list[BlueZGattService] = []
        self.chars_by_uuid: dict[str, BlueZGattChar] = {}
        self.chars_by_short: dict[str, list[BlueZGattChar]] = {}
        self.chars_by_path: dict[str, BlueZGattChar] = {}

        self._signal_sub_ids: list[int] = []
        self._active_notify_paths: list[str] = []
        self._notify_events: list[NotifyEvent] = []
        self._notify_callbacks: list[Callable[[NotifyEvent], None]] = []

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"[{ts_now()}] {msg}", flush=True)

    # -- Low-level D-Bus helpers ---------------------------------------------

    def get_managed_objects(self) -> dict[str, dict[str, dict[str, Any]]]:
        res = self.bus.call_sync(
            BLUEZ_SERVICE,
            "/",
            OBJECT_MANAGER_IFACE,
            "GetManagedObjects",
            None,
            GLib.VariantType("(a{oa{sa{sv}}})"),
            Gio.DBusCallFlags.NONE,
            10_000,
            None,
        )
        return unwrap_variant(res)[0]

    def get_properties(self, path: str, iface: str) -> dict[str, Any]:
        res = self.bus.call_sync(
            BLUEZ_SERVICE,
            path,
            PROPERTIES_IFACE,
            "GetAll",
            GLib.Variant("(s)", (iface,)),
            GLib.VariantType("(a{sv})"),
            Gio.DBusCallFlags.NONE,
            10_000,
            None,
        )
        return unwrap_variant(res)[0]

    def call_method(
        self,
        path: str,
        iface: str,
        method: str,
        params: GLib.Variant | None = None,
        reply_type: GLib.VariantType | None = None,
        timeout_ms: int = 15_000,
    ) -> Any:
        res = self.bus.call_sync(
            BLUEZ_SERVICE,
            path,
            iface,
            method,
            params,
            reply_type,
            Gio.DBusCallFlags.NONE,
            timeout_ms,
            None,
        )
        return unwrap_variant(res) if res is not None else None

    def pump_events(self, duration_s: float) -> None:
        """Run GLib main context for ``duration_s`` seconds to receive signals."""
        if duration_s <= 0:
            return
        loop = GLib.MainLoop()
        GLib.timeout_add(int(duration_s * 1000), lambda: (loop.quit(), False)[1])
        loop.run()

    # -- Adapter / Device discovery & connection -----------------------------

    def find_adapter_and_device(self, scan_if_missing: bool = True, scan_s: float = 8.0) -> dict[str, Any]:
        objects = self.get_managed_objects()
        self.adapter_path = None
        self.device_path = None

        for path, ifaces in objects.items():
            if ADAPTER_IFACE in ifaces and self.adapter_path is None:
                self.adapter_path = path
            if DEVICE_IFACE in ifaces:
                addr = str(ifaces[DEVICE_IFACE].get("Address", "")).upper()
                if addr == self.mac:
                    self.device_path = path

        if self.device_path is None and scan_if_missing and self.adapter_path:
            self._log(f"Device {self.mac} not in BlueZ cache; scanning on {self.adapter_path} for up to {scan_s:.1f}s...")
            started_scan = False
            try:
                adapter_props = self.get_properties(self.adapter_path, ADAPTER_IFACE)
                if not adapter_props.get("Discovering", False):
                    try:
                        self.call_method(
                            self.adapter_path,
                            ADAPTER_IFACE,
                            "SetDiscoveryFilter",
                            GLib.Variant("(a{sv})", ({"Transport": GLib.Variant("s", "le")},)),
                            timeout_ms=5_000,
                        )
                    except GLib.Error:
                        pass
                    self.call_method(self.adapter_path, ADAPTER_IFACE, "StartDiscovery", timeout_ms=5_000)
                    started_scan = True
                deadline = time.monotonic() + scan_s
                while time.monotonic() < deadline:
                    self.pump_events(0.5)
                    objects = self.get_managed_objects()
                    for path, ifaces in objects.items():
                        if DEVICE_IFACE in ifaces:
                            if str(ifaces[DEVICE_IFACE].get("Address", "")).upper() == self.mac:
                                self.device_path = path
                                break
                    if self.device_path:
                        break
            finally:
                if started_scan:
                    try:
                        self.call_method(self.adapter_path, ADAPTER_IFACE, "StopDiscovery", timeout_ms=5_000)
                    except GLib.Error:
                        pass
                    try:
                        self.call_method(
                            self.adapter_path,
                            ADAPTER_IFACE,
                            "SetDiscoveryFilter",
                            GLib.Variant("(a{sv})", ({},)),
                            timeout_ms=5_000,
                        )
                    except GLib.Error:
                        pass

        if self.device_path is None:
            raise RuntimeError(
                f"Device {self.mac} not found on BlueZ (adapter={self.adapter_path}). "
                "Ensure Bluetooth is powered on and the watch is awake/in range."
            )

        return self.get_properties(self.device_path, DEVICE_IFACE)

    def print_device_properties(self, props: dict[str, Any]) -> None:
        interesting = (
            "Address",
            "AddressType",
            "Name",
            "Alias",
            "Paired",
            "Bonded",
            "Trusted",
            "Connected",
            "ServicesResolved",
            "RSSI",
            "TxPower",
            "LegacyPairing",
            "Modalias",
        )
        print("=== BlueZ Device1 Properties ===")
        print(f"  ObjectPath      : {self.device_path}")
        for key in interesting:
            if key in props:
                print(f"  {key:16s}: {props[key]}")
        if "UUIDs" in props:
            print(f"  UUIDs ({len(props['UUIDs'])})       :")
            for u in props["UUIDs"]:
                print(f"    - {u}")
        if "ManufacturerData" in props:
            print("  ManufacturerData:")
            for k, v in props["ManufacturerData"].items():
                print(f"    - 0x{int(k):04x}: {fmt_hex(v)}")
        if "ServiceData" in props:
            print("  ServiceData:")
            for k, v in props["ServiceData"].items():
                print(f"    - {k}: {fmt_hex(v)}")

    def connect(self, scan_if_missing: bool = True) -> dict[str, Any]:
        props = self.find_adapter_and_device(scan_if_missing=scan_if_missing)
        assert self.device_path is not None

        if not props.get("Connected", False):
            self._log(f"Connecting to {self.mac} ({self.device_path})...")
            try:
                self.call_method(
                    self.device_path,
                    DEVICE_IFACE,
                    "Connect",
                    timeout_ms=int(self.timeout_s * 1000),
                )
                self.connected_by_us = True
            except GLib.Error as exc:
                props = self.get_properties(self.device_path, DEVICE_IFACE)
                self.print_device_properties(props)
                raise RuntimeError(f"BlueZ Connect() failed: {exc.message}") from exc
        else:
            self._log(f"Already connected to {self.mac} ({self.device_path}).")

        # Wait for ServicesResolved
        deadline = time.monotonic() + self.timeout_s
        while True:
            props = self.get_properties(self.device_path, DEVICE_IFACE)
            if props.get("ServicesResolved", False):
                break
            if not props.get("Connected", False):
                self.print_device_properties(props)
                raise RuntimeError("Device disconnected before ServicesResolved became True.")
            if time.monotonic() >= deadline:
                self.print_device_properties(props)
                raise TimeoutError(f"Timed out waiting for ServicesResolved on {self.mac}.")
            self.pump_events(0.25)

        self.refresh_gatt()
        self._log(
            f"Connected & ServicesResolved: {len(self.services)} services, "
            f"{len(self.chars_by_path)} characteristics."
        )
        return props

    def refresh_gatt(self) -> None:
        assert self.device_path is not None
        objects = self.get_managed_objects()
        prefix = self.device_path + "/"

        services_by_path: dict[str, BlueZGattService] = {}
        chars_raw: list[tuple[str, dict[str, Any]]] = []
        descs_raw: list[tuple[str, dict[str, Any]]] = []

        for path, ifaces in sorted(objects.items()):
            if not path.startswith(prefix):
                continue
            if SERVICE_IFACE in ifaces:
                sp = ifaces[SERVICE_IFACE]
                uuid = str(sp.get("UUID", "")).lower()
                services_by_path[path] = BlueZGattService(
                    path=path,
                    uuid=uuid,
                    short=short_uuid(uuid) if len(uuid) >= 8 else uuid,
                    primary=bool(sp.get("Primary", True)),
                )
            elif CHAR_IFACE in ifaces:
                chars_raw.append((path, ifaces[CHAR_IFACE]))
            elif DESC_IFACE in ifaces:
                descs_raw.append((path, ifaces[DESC_IFACE]))

        self.chars_by_uuid.clear()
        self.chars_by_short.clear()
        self.chars_by_path.clear()

        for path, cp in chars_raw:
            svc_path = str(cp.get("Service", ""))
            svc = services_by_path.get(svc_path)
            svc_uuid = svc.uuid if svc else ""
            uuid = str(cp.get("UUID", "")).lower()
            s = short_uuid(uuid) if len(uuid) >= 8 else uuid
            mtu_val = cp.get("MTU")
            ch = BlueZGattChar(
                path=path,
                uuid=uuid,
                short=s,
                service_path=svc_path,
                service_uuid=svc_uuid,
                flags=[str(f) for f in cp.get("Flags", [])],
                mtu=int(mtu_val) if mtu_val is not None else None,
                notifying=bool(cp.get("Notifying", False)),
            )
            if svc:
                svc.characteristics.append(ch)
            self.chars_by_uuid[uuid] = ch
            self.chars_by_short.setdefault(s, []).append(ch)
            self.chars_by_path[path] = ch

        for path, dp in descs_raw:
            ch_path = str(dp.get("Characteristic", ""))
            ch = self.chars_by_path.get(ch_path)
            if ch:
                ch.descriptors.append({
                    "path": path,
                    "uuid": str(dp.get("UUID", "")).lower(),
                    "flags": [str(f) for f in dp.get("Flags", [])],
                })

        self.services = list(services_by_path.values())

    def resolve_char(self, ref: str) -> BlueZGattChar | None:
        key = ref.strip().lower()
        if key in self.chars_by_uuid:
            return self.chars_by_uuid[key]
        matches = self.chars_by_short.get(key)
        if matches:
            return matches[0]
        return None

    # -- GATT Operations -----------------------------------------------------

    def read_characteristic(self, ref: str) -> bytes:
        ch = self.resolve_char(ref)
        if ch is None:
            raise KeyError(f"Characteristic '{ref}' not found on device.")
        res = self.call_method(
            ch.path,
            CHAR_IFACE,
            "ReadValue",
            GLib.Variant("(a{sv})", ({},)),
            GLib.VariantType("(ay)"),
            timeout_ms=10_000,
        )
        return bytes(res[0])

    def write_characteristic(
        self,
        ref: str,
        data: bytes,
        write_type: str | None = None,
        pace: bool = True,
    ) -> float:
        """Write ``data`` to a GATT characteristic with safety & pacing checks.

        Returns monotonic timestamp immediately after the write completes.
        """
        ch = self.resolve_char(ref)
        if ch is None:
            raise KeyError(f"Characteristic '{ref}' not found on device.")

        if is_forbidden_write(ch.uuid, ch.service_uuid):
            raise PermissionError(
                f"SAFETY BLOCK: Refusing to write to forbidden OTA/DFU characteristic "
                f"{ch.short} ({ch.uuid}) in service {ch.service_uuid}"
            )

        if pace and self._last_write_mono > 0:
            elapsed = time.monotonic() - self._last_write_mono
            if elapsed < self.pace_s:
                self.pump_events(self.pace_s - elapsed)

        options: dict[str, GLib.Variant] = {}
        if write_type is not None:
            options["type"] = GLib.Variant("s", write_type)
        else:
            if "write-without-response" in ch.flags and "write" not in ch.flags:
                options["type"] = GLib.Variant("s", "command")
            elif "write-without-response" in ch.flags:
                options["type"] = GLib.Variant("s", "command")
            elif "write" in ch.flags:
                options["type"] = GLib.Variant("s", "request")

        self.call_method(
            ch.path,
            CHAR_IFACE,
            "WriteValue",
            GLib.Variant("(aya{sv})", (list(data), options)),
            None,
            timeout_ms=10_000,
        )
        self._last_write_mono = time.monotonic()
        return self._last_write_mono

    def write_wearpro_frame(
        self,
        frame: bytes,
        char_ref: str = DTS_WRITE_SHORT,
        write_type: str | None = None,
    ) -> tuple[float, list[bytes]]:
        """Write a WearPro frame (chunking automatically if larger than ATT payload)."""
        ch = self.resolve_char(char_ref)
        if ch is None:
            raise KeyError(f"Characteristic '{char_ref}' not found.")
        # ATT payload is MTU - 3 (default 23 - 3 = 20 if BlueZ doesn't expose MTU)
        att_payload = (ch.mtu - 3) if (ch.mtu and ch.mtu >= 23) else 20
        chunks = chunk_wearpro_frame(frame, att_payload_mtu=att_payload)
        t_write = 0.0
        for idx, chunk in enumerate(chunks):
            # Inter-chunk spacing for multi-packet frames can be small (50ms),
            # while inter-command pacing is full self.pace_s on chunk 0.
            if idx == 0:
                t_write = self.write_characteristic(char_ref, chunk, write_type=write_type, pace=True)
            else:
                self.pump_events(0.06)
                t_write = self.write_characteristic(char_ref, chunk, write_type=write_type, pace=False)
        return t_write, chunks

    # -- Notifications -------------------------------------------------------

    def _on_properties_changed(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        object_path: str,
        _interface_name: str,
        _signal_name: str,
        parameters: GLib.Variant,
    ) -> None:
        iface, changed, _invalidated = unwrap_variant(parameters)
        if iface != CHAR_IFACE:
            return
        if "Value" not in changed:
            return
        ch = self.chars_by_path.get(object_path)
        if ch is None:
            return
        data = bytes(changed["Value"])
        ev = NotifyEvent(
            timestamp=time.monotonic(),
            wall_time=ts_now(),
            char_uuid=ch.uuid,
            char_short=ch.short,
            path=object_path,
            data=data,
        )
        self._notify_events.append(ev)
        for cb in self._notify_callbacks:
            cb(ev)

    def start_notifications(
        self,
        refs: tuple[str, ...] | list[str] = DEFAULT_NOTIFY_SHORTS,
        callback: Callable[[NotifyEvent], None] | None = None,
    ) -> list[str]:
        if callback is not None:
            self._notify_callbacks.append(callback)

        if not self._signal_sub_ids:
            sub_id = self.bus.signal_subscribe(
                BLUEZ_SERVICE,
                PROPERTIES_IFACE,
                "PropertiesChanged",
                None,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_properties_changed,
            )
            self._signal_sub_ids.append(sub_id)

        subscribed: list[str] = []
        for ref in refs:
            ch = self.resolve_char(ref)
            if ch is None:
                self._log(f"  [notify] {ref}: characteristic not present on device (skipping)")
                continue
            if "notify" not in ch.flags and "indicate" not in ch.flags:
                self._log(f"  [notify] {ch.short} ({ch.uuid}): flags={ch.flags} (no notify/indicate, skipping)")
                continue
            try:
                props = self.get_properties(ch.path, CHAR_IFACE)
                if not props.get("Notifying", False):
                    self.call_method(ch.path, CHAR_IFACE, "StartNotify", timeout_ms=10_000)
                if ch.path not in self._active_notify_paths:
                    self._active_notify_paths.append(ch.path)
                subscribed.append(ch.short)
                self._log(f"  [notify] Subscribed to {ch.short} ({ch.uuid}, mtu={ch.mtu}, flags={ch.flags})")
            except GLib.Error as exc:
                self._log(f"  [notify] Failed to subscribe to {ch.short}: {exc.message}")
        return subscribed

    def drain_events(self) -> list[NotifyEvent]:
        events = list(self._notify_events)
        self._notify_events.clear()
        return events

    def stop_notifications(self) -> None:
        for path in list(self._active_notify_paths):
            try:
                self.call_method(path, CHAR_IFACE, "StopNotify", timeout_ms=5_000)
            except GLib.Error:
                pass
        self._active_notify_paths.clear()
        for sub_id in self._signal_sub_ids:
            self.bus.signal_unsubscribe(sub_id)
        self._signal_sub_ids.clear()
        self._notify_callbacks.clear()

    def close(self, keep_connected: bool = False) -> None:
        try:
            self.stop_notifications()
        finally:
            if not keep_connected and self.connected_by_us and self.device_path:
                self._log(f"Disconnecting cleanly from {self.mac}...")
                try:
                    self.call_method(self.device_path, DEVICE_IFACE, "Disconnect", timeout_ms=10_000)
                except GLib.Error as exc:
                    self._log(f"Disconnect warning: {exc.message}")
                self.connected_by_us = False


# ---------------------------------------------------------------------------
# Subcommand implementations
# ---------------------------------------------------------------------------


def cmd_dump(client: BlueZWatchClient, args: argparse.Namespace) -> int:
    props = client.connect()
    client.print_device_properties(props)

    print("\n=== GATT Services & Characteristics ===")
    for svc in client.services:
        safety = " [FORBIDDEN WRITE - READ-ONLY]" if svc.uuid in FORBIDDEN_WRITE_SERVICE_UUIDS else ""
        print(f"\nService {svc.short} ({svc.uuid}) primary={svc.primary}{safety}")
        for ch in svc.characteristics:
            mtu_str = f"mtu={ch.mtu}" if ch.mtu is not None else "mtu=?"
            print(f"  Char {ch.short} ({ch.uuid}) flags={ch.flags} {mtu_str} notifying={ch.notifying}")
            for d in ch.descriptors:
                print(f"    Desc {short_uuid(d['uuid'])} ({d['uuid']}) flags={d['flags']}")

    print("\n=== Safe Readable Characteristics ===")
    read_targets = set(SAFE_DUMP_READ_SHORTS)
    for svc in client.services:
        for ch in svc.characteristics:
            if "read" not in ch.flags:
                continue
            if not args.all_readable and ch.short not in read_targets:
                # Still read standard SIG readables like 2a00..2a29
                if not ch.uuid.endswith("-0000-1000-8000-00805f9b34fb"):
                    continue
            try:
                val = client.read_characteristic(ch.uuid)
                extra = ""
                if ch.short == "2a19" and len(val) >= 1:
                    extra = f" -> {val[0]}%"
                print(
                    f"  {svc.short}/{ch.short} ({ch.uuid}): "
                    f"[{len(val):2d}B] {fmt_hex(val)}  |{fmt_ascii(val)}|{extra}"
                )
            except GLib.Error as exc:
                print(f"  {svc.short}/{ch.short} ({ch.uuid}): READ ERROR: {exc.message}")
            client.pump_events(0.1)
    return 0


def cmd_battery(client: BlueZWatchClient, _args: argparse.Namespace) -> int:
    client.connect()
    raw = client.read_characteristic("2a19")
    if not raw:
        print("Battery characteristic 2a19 returned empty payload.")
        return 1
    pct = raw[0]
    print(f"Battery (2a19): {pct}% (raw: {fmt_hex(raw)})")
    return 0


def cmd_alert(client: BlueZWatchClient, args: argparse.Namespace) -> int:
    client.connect()
    level = int(args.level)
    payload = bytes([level])
    ch = client.resolve_char("2a06")
    if ch is None:
        print("Immediate Alert characteristic 2a06 not found.")
        return 1
    print(f"[{ts_now()}] TX 2a06 (write-without-response): {fmt_hex(payload)} (level={level})")
    client.write_characteristic("2a06", payload, write_type="command", pace=False)
    client.pump_events(args.wait)
    if args.reset and level != 0:
        print(f"[{ts_now()}] TX 2a06 reset: 00")
        client.write_characteristic("2a06", b"\x00", write_type="command", pace=True)
        client.pump_events(0.5)
    return 0


def cmd_listen(client: BlueZWatchClient, args: argparse.Namespace) -> int:
    client.connect()

    def on_event(ev: NotifyEvent) -> None:
        print(
            f"[{ev.wall_time}] RX {ev.char_short} ({len(ev.data):2d}B): "
            f"{fmt_hex(ev.data)}  |{fmt_ascii(ev.data)}|",
            flush=True,
        )

    chars = tuple(args.chars.split(",")) if args.chars else DEFAULT_NOTIFY_SHORTS
    subscribed = client.start_notifications(chars, callback=on_event)
    if not subscribed:
        print("No characteristics subscribed.")
        return 1
    print(f"Listening on {subscribed} for {args.duration:.1f}s (Ctrl+C to stop)...", flush=True)
    try:
        if args.duration <= 0:
            loop = GLib.MainLoop()
            loop.run()
        else:
            client.pump_events(args.duration)
    except KeyboardInterrupt:
        print("\nInterrupted.")
    return 0


def _send_and_collect(
    client: BlueZWatchClient,
    label: str,
    char_ref: str,
    frame: bytes,
    wait_s: float = 1.5,
    write_type: str | None = None,
    use_wearpro_chunking: bool = True,
) -> dict[str, Any]:
    client.drain_events()
    t_tx_wall = ts_now()
    try:
        if use_wearpro_chunking:
            t_tx, chunks = client.write_wearpro_frame(frame, char_ref=char_ref, write_type=write_type)
        else:
            t_tx = client.write_characteristic(char_ref, frame, write_type=write_type, pace=True)
            chunks = [frame]
    except (GLib.Error, KeyError, PermissionError) as exc:
        print(f"[{t_tx_wall}] TX {label} -> {char_ref}: ERROR: {exc}", flush=True)
        return {
            "label": label,
            "char": char_ref,
            "tx_hex": fmt_hex(frame),
            "error": str(exc),
            "rx": [],
        }

    chunk_info = f" ({len(chunks)} chunks)" if len(chunks) > 1 else ""
    print(
        f"[{t_tx_wall}] TX [{label}] -> {char_ref} ({len(frame)}B{chunk_info}): {fmt_hex(frame)}",
        flush=True,
    )
    client.pump_events(wait_s)
    events = client.drain_events()

    rx_records = []
    if not events:
        print(f"             RX: (none within {wait_s:.2f}s)", flush=True)
    else:
        for ev in events:
            latency_ms = (ev.timestamp - t_tx) * 1000.0
            print(
                f"[{ev.wall_time}] RX {ev.char_short} (+{latency_ms:6.1f}ms, {len(ev.data):2d}B): "
                f"{fmt_hex(ev.data)}  |{fmt_ascii(ev.data)}|",
                flush=True,
            )
            rx_records.append({
                "char": ev.char_short,
                "latency_ms": round(latency_ms, 1),
                "hex": fmt_hex(ev.data),
                "ascii": fmt_ascii(ev.data),
                "len": len(ev.data),
            })

    return {
        "label": label,
        "char": char_ref,
        "tx_hex": fmt_hex(frame),
        "chunks": [fmt_hex(c) for c in chunks],
        "rx": rx_records,
    }


def cmd_probe_wearpro(client: BlueZWatchClient, args: argparse.Namespace) -> int:
    client.connect()

    # Subscribe to all candidate notification channels
    notify_list = list(DEFAULT_NOTIFY_SHORTS)
    if args.extra_notify:
        notify_list.extend(args.extra_notify.split(","))
    subscribed = client.start_notifications(notify_list)
    print(f"Subscribed notify channels: {subscribed}", flush=True)

    # Settle briefly and check for any unsolicited notifications after subscribe
    client.pump_events(0.8)
    unsolicited = client.drain_events()
    for ev in unsolicited:
        print(
            f"[{ev.wall_time}] RX (unsolicited) {ev.char_short} ({len(ev.data):2d}B): "
            f"{fmt_hex(ev.data)}  |{fmt_ascii(ev.data)}|",
            flush=True,
        )

    ff02 = client.resolve_char(DTS_WRITE_SHORT)
    if ff02:
        print(f"DTS write char ff02: flags={ff02.flags}, mtu={ff02.mtu}", flush=True)

    now = datetime.datetime.now()
    wait_s = args.wait

    # Stage 1: Standard WearPro 0xAB frames on ff02
    probes: list[tuple[str, str, bytes, str | None]] = [
        # Safe read/query commands first
        ("wearpro_0x91_info_0", DTS_WRITE_SHORT, build_wearpro_frame(0x91, b""), None),
        ("wearpro_0x91_info_1", DTS_WRITE_SHORT, build_wearpro_frame(0x91, b"\x01"), None),
        ("wearpro_0x92_version_0", DTS_WRITE_SHORT, build_wearpro_frame(0x92, b""), None),
        ("wearpro_0x92_version_1", DTS_WRITE_SHORT, build_wearpro_frame(0x92, b"\x01"), None),
        ("wearpro_0x23_devinfo", DTS_WRITE_SHORT, build_wearpro_frame(0x23, b""), None),
        ("wearpro_0x23_devinfo_00", DTS_WRITE_SHORT, build_wearpro_frame(0x23, b"\x00"), None),
        ("wearpro_0x31_query", DTS_WRITE_SHORT, build_wearpro_frame(0x31, b""), None),
        ("wearpro_0x32_query", DTS_WRITE_SHORT, build_wearpro_frame(0x32, b""), None),
        ("wearpro_0x04_query", DTS_WRITE_SHORT, build_wearpro_frame(0x04, b""), None),
        # Functional non-destructive WearPro commands
        ("wearpro_0x93_time_sync", DTS_WRITE_SHORT, build_time_sync_frame(now), None),
        ("wearpro_0x71_find_on", DTS_WRITE_SHORT, build_find_watch_frame(True), None),
        ("wearpro_0x71_find_off", DTS_WRITE_SHORT, build_find_watch_frame(False), None),
        ("wearpro_0x72_notify_sms", DTS_WRITE_SHORT, build_notify_frame("Linux", "OK", msg_type=0x03), None),
    ]

    results: list[dict[str, Any]] = []
    any_ab_reply = False

    print("\n=== Stage 1: WearPro 0xAB Probes on ff02 ===", flush=True)
    for label, char_ref, frame, wtype in probes:
        rec = _send_and_collect(client, label, char_ref, frame, wait_s=wait_s, write_type=wtype)
        results.append(rec)
        if rec.get("rx"):
            any_ab_reply = True

    # If ff02 supports both write and write-without-response and we got no reply with default,
    # try write-with-response ("request") on a safe info query and time sync.
    if not any_ab_reply and ff02 and "write" in ff02.flags and "write-without-response" in ff02.flags:
        print("\n=== Stage 1b: Retry WearPro 0xAB with write-with-response (request) ===", flush=True)
        for label, frame in (
            ("wearpro_0x92_req", build_wearpro_frame(0x92, b"")),
            ("wearpro_0x93_time_req", build_time_sync_frame(now)),
            ("wearpro_0x71_find_req", build_find_watch_frame(True)),
        ):
            rec = _send_and_collect(
                client, label, DTS_WRITE_SHORT, frame, wait_s=wait_s, write_type="request"
            )
            results.append(rec)
            if rec.get("rx"):
                any_ab_reply = True

    # Stage 2: Alternative framings if 0xAB produced no RX replies on ff03/c1a2
    if not any_ab_reply or args.include_alt:
        print("\n=== Stage 2: Alternative Framing Probes (non-destructive) ===", flush=True)
        l2_ver = bytes([0x02, 0x00, 0x04, 0x00, 0x00])
        l2_batt = bytes([0x02, 0x00, 0x21, 0x00, 0x00])
        alt_probes: list[tuple[str, str, bytes]] = [
            # Alternative WearPro length convention (len excludes 0xFF) & direction 0x00
            ("alt_ab_len_excl_ff_92", DTS_WRITE_SHORT, bytes([0xAB, 0x00, 0x02, 0xFF, 0x92, 0x80])),
            ("alt_ab_len_excl_ff_71", DTS_WRITE_SHORT, bytes([0xAB, 0x00, 0x03, 0xFF, 0x71, 0x80, 0x01])),
            ("alt_ab_dir00_92", DTS_WRITE_SHORT, build_wearpro_frame(0x92, b"", direction=0x00)),
            # Realtek BWPS L1/L2 framing (CCITT-FALSE and ARC CRC-16)
            ("alt_rtk_l1_ccitt_ver", DTS_WRITE_SHORT, build_realtek_l1_frame(l2_ver, seq=1, crc_fn=crc16_ccitt_false)),
            ("alt_rtk_l1_arc_batt", DTS_WRITE_SHORT, build_realtek_l1_frame(l2_batt, seq=2, crc_fn=crc16_arc)),
            # 0x5A Realtek / FunDo / FitCloudPro style info queries (read-only)
            ("alt_5a_info_01", DTS_WRITE_SHORT, bytes([0x5A, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])),
            ("alt_5a_ver_02", DTS_WRITE_SHORT, bytes([0x5A, 0x02, 0x00, 0x01, 0x00, 0x00])),
            # Other common read-only query framings (MoYoung/DaFit, FunDo)
            ("alt_fe_info", DTS_WRITE_SHORT, bytes([0xFE, 0xEA, 0x10, 0x05, 0x00])),
            ("alt_cd_info", DTS_WRITE_SHORT, bytes([0xCD, 0x00, 0x05, 0x12, 0x01, 0x01, 0x00, 0x01])),
        ]
        # Safe c1a1 query only if c1a1 is writable and NOT forbidden
        c1a1 = client.resolve_char("c1a1")
        if c1a1 and ("write" in c1a1.flags or "write-without-response" in c1a1.flags):
            alt_probes.append(("alt_c1a1_ab_92", "c1a1", build_wearpro_frame(0x92, b"")))
            alt_probes.append(("alt_c1a1_ab_71", "c1a1", build_find_watch_frame(True)))
            alt_probes.append(("alt_c1a1_5a_01", "c1a1", bytes([0x5A, 0x01, 0x00, 0x00])))
            alt_probes.append(("alt_c1a1_rtk_l1", "c1a1", build_realtek_l1_frame(l2_ver, seq=1, crc_fn=crc16_ccitt_false)))

        for label, char_ref, frame in alt_probes:
            rec = _send_and_collect(
                client, label, char_ref, frame, wait_s=wait_s, use_wearpro_chunking=False
            )
            results.append(rec)

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"\nSaved probe results to {args.json_out}")

    responded = [r["label"] for r in results if r.get("rx")]
    print(f"\n=== Summary: {len(responded)}/{len(results)} probes received RX replies ===", flush=True)
    if responded:
        print("  Responded:", ", ".join(responded))
    return 0


def cmd_sync_time(client: BlueZWatchClient, args: argparse.Namespace) -> int:
    client.connect()
    client.start_notifications(DEFAULT_NOTIFY_SHORTS)
    client.pump_events(0.3)
    dt = datetime.datetime.fromisoformat(args.iso) if args.iso else datetime.datetime.now()
    frame = build_time_sync_frame(dt)
    _send_and_collect(
        client, f"sync-time ({dt.isoformat(timespec='seconds')})", DTS_WRITE_SHORT, frame, wait_s=args.wait
    )
    return 0


def cmd_notify(client: BlueZWatchClient, args: argparse.Namespace) -> int:
    client.connect()
    client.start_notifications(DEFAULT_NOTIFY_SHORTS)
    client.pump_events(0.3)
    msg_type = int(args.type, 0)
    frame = build_notify_frame(args.title, args.message, msg_type=msg_type)
    _send_and_collect(
        client,
        f"notify (type=0x{msg_type:02x})",
        DTS_WRITE_SHORT,
        frame,
        wait_s=args.wait,
    )
    return 0


def cmd_find(client: BlueZWatchClient, args: argparse.Namespace) -> int:
    client.connect()
    client.start_notifications(DEFAULT_NOTIFY_SHORTS)
    client.pump_events(0.3)
    frame = build_find_watch_frame(not args.off)
    _send_and_collect(
        client, f"find ({'off' if args.off else 'on'})", DTS_WRITE_SHORT, frame, wait_s=args.wait
    )
    return 0


def cmd_raw(client: BlueZWatchClient, args: argparse.Namespace) -> int:
    """Send a single custom hex payload to a safe (non-OTA/DFU) characteristic."""
    client.connect()
    client.start_notifications(DEFAULT_NOTIFY_SHORTS)
    client.pump_events(0.3)
    data = bytes.fromhex(args.hex.replace(" ", "").replace(":", ""))
    _send_and_collect(
        client,
        f"raw->{args.char}",
        args.char,
        data,
        wait_s=args.wait,
        write_type=args.write_type,
        use_wearpro_chunking=args.chunk,
    )
    return 0


# ---------------------------------------------------------------------------
# CLI Argument Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="BlueZ D-Bus BLE protocol prober for WearPro c63C2 (RTL8762)."
    )
    p.add_argument("--mac", default=WATCH_BLE_MAC, help=f"Watch BLE MAC (default: {WATCH_BLE_MAC})")
    p.add_argument(
        "--pace",
        type=float,
        default=DEFAULT_WRITE_PACE_S,
        help=f"Minimum seconds between GATT writes (min {MIN_WRITE_PACE_S}, default {DEFAULT_WRITE_PACE_S})",
    )
    p.add_argument("--timeout", type=float, default=20.0, help="Connection/resolve timeout in seconds")
    p.add_argument(
        "--keep-connected",
        action="store_true",
        help="Do not disconnect on exit if this command initiated the connection",
    )

    sub = p.add_subparsers(dest="command", required=True)

    sp_dump = sub.add_parser("dump", help="Enumerate GATT services/chars/flags and read safe values")
    sp_dump.add_argument("--all-readable", action="store_true", help="Read every characteristic with 'read' flag")
    sp_dump.set_defaults(func=cmd_dump)

    sp_batt = sub.add_parser("battery", help="Read battery percentage from 2a19")
    sp_batt.set_defaults(func=cmd_battery)

    sp_alert = sub.add_parser("alert", help="Write Immediate Alert (2a06) to test vibration")
    sp_alert.add_argument("--level", type=int, choices=(0, 1, 2), default=2, help="Alert level (0=none, 1=mild, 2=high)")
    sp_alert.add_argument("--wait", type=float, default=1.5, help="Seconds to wait after writing alert")
    sp_alert.add_argument("--reset", action="store_true", help="Send level 0 after waiting")
    sp_alert.set_defaults(func=cmd_alert)

    sp_listen = sub.add_parser("listen", help="Subscribe and hex-dump notifications")
    sp_listen.add_argument("--duration", type=float, default=15.0, help="Seconds to listen (0 = until Ctrl+C)")
    sp_listen.add_argument("--chars", default="", help="Comma-separated characteristic short UUIDs (default: ff03,c1a2,c1a3,2a19)")
    sp_listen.set_defaults(func=cmd_listen)

    sp_probe = sub.add_parser("probe-wearpro", help="Send non-destructive WearPro candidate frames and log RX")
    sp_probe.add_argument("--wait", type=float, default=1.2, help="Seconds to wait for RX after each frame")
    sp_probe.add_argument("--include-alt", action="store_true", help="Run alternative framing probes even if 0xAB responds")
    sp_probe.add_argument("--extra-notify", default="", help="Extra comma-separated notify short UUIDs")
    sp_probe.add_argument("--json-out", default="", help="Optional path to save JSON TX/RX transcript")
    sp_probe.set_defaults(func=cmd_probe_wearpro)

    sp_time = sub.add_parser("sync-time", help="Send WearPro time sync frame (cmd=0x93)")
    sp_time.add_argument("--iso", default="", help="Optional ISO datetime (default: local now)")
    sp_time.add_argument("--wait", type=float, default=1.5, help="Seconds to wait for RX")
    sp_time.set_defaults(func=cmd_sync_time)

    sp_notif = sub.add_parser("notify", help="Send WearPro notification frame (cmd=0x72)")
    sp_notif.add_argument("title", help="Notification title")
    sp_notif.add_argument("message", help="Notification message body")
    sp_notif.add_argument("--type", default="0x03", help="Message type byte (default: 0x03 SMS)")
    sp_notif.add_argument("--wait", type=float, default=1.5, help="Seconds to wait for RX")
    sp_notif.set_defaults(func=cmd_notify)

    sp_find = sub.add_parser("find", help="Send WearPro Find Watch frame (cmd=0x71)")
    sp_find.add_argument("--off", action="store_true", help="Send payload 0x00 (stop) instead of 0x01")
    sp_find.add_argument("--wait", type=float, default=1.5, help="Seconds to wait for RX")
    sp_find.set_defaults(func=cmd_find)

    sp_raw = sub.add_parser("raw", help="Send raw hex bytes to a safe (non-OTA/DFU) characteristic")
    sp_raw.add_argument("char", help="Target characteristic UUID or short alias (e.g. ff02, ff04, c1a1)")
    sp_raw.add_argument("hex", help="Hex string (spaces/colons allowed)")
    sp_raw.add_argument("--write-type", choices=("command", "request"), default=None)
    sp_raw.add_argument("--chunk", action="store_true", help="Apply WearPro multi-packet chunking")
    sp_raw.add_argument("--wait", type=float, default=1.5, help="Seconds to wait for RX")
    sp_raw.set_defaults(func=cmd_raw)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    client = BlueZWatchClient(
        mac=args.mac,
        pace_s=args.pace,
        timeout_s=args.timeout,
    )
    try:
        return int(args.func(client, args))
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
        return 130
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close(keep_connected=args.keep_connected)


if __name__ == "__main__":
    raise SystemExit(main())

"""BlueZ D-Bus implementation of :class:`watchface.uploader.DFUTransport`.

Bridges :class:`watchface.uploader.RealtekDFUUploader` to the real Manjaro
BlueZ stack over ``gi.repository.Gio`` / ``GLib`` so watchface ``0x2799``
packages can be uploaded directly from Linux.
"""

from __future__ import annotations

import argparse
import collections
import sys
import time
from pathlib import Path
from typing import Callable

from gi.repository import Gio, GLib

from watchctl.config import WATCH_BLE_MAC, short_uuid
from watchface.packer import (
    ALLOWED_IMAGE_ID,
    REALTEK_SDK_DEFAULT_OTA_KEY,
    validate_package,
)
from watchface.uploader import (
    CHAR_DFU_CONTROL,
    CHAR_DFU_DATA,
    DEFAULT_TARGET_MTU,
    DFUTransportError,
    RealtekDFUUploader,
    UploadProgress,
)

BLUEZ_BUS = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
GATT_CHAR_IFACE = "org.bluez.GattCharacteristic1"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
OBJ_MGR_IFACE = "org.freedesktop.DBus.ObjectManager"


class BlueZDFUTransport:
    """Synchronous BlueZ D-Bus GATT transport for :class:`RealtekDFUUploader`."""

    def __init__(
        self,
        mac: str = WATCH_BLE_MAC,
        *,
        data_packet_delay_s: float = 0.012,
    ) -> None:
        self.mac = mac.upper()
        self.data_packet_delay_s = data_packet_delay_s
        self._bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self._adapter_path: str | None = None
        self._device_path: str | None = None
        self._chars: dict[str, str] = {}  # short_uuid -> dbus object path
        self._char_mtus: dict[str, int] = {}
        self._notify_queues: dict[str, collections.deque[bytes]] = {}
        self._notify_callbacks: dict[str, Callable[[bytes], None]] = {}
        self._signal_subs: dict[str, int] = {}

    # ------------------------------------------------------------------
    # Low-level BlueZ D-Bus helpers
    # ------------------------------------------------------------------

    def _get_managed_objects(self) -> dict[str, dict[str, dict[str, object]]]:
        res = self._bus.call_sync(
            BLUEZ_BUS,
            "/",
            OBJ_MGR_IFACE,
            "GetManagedObjects",
            None,
            GLib.VariantType("(a{oa{sa{sv}}})"),
            Gio.DBusCallFlags.NONE,
            10000,
            None,
        )
        return res.unpack()[0]

    def _find_adapter(self) -> str:
        if self._adapter_path:
            return self._adapter_path
        objs = self._get_managed_objects()
        for path, ifaces in objs.items():
            if ADAPTER_IFACE in ifaces:
                self._adapter_path = path
                return path
        raise DFUTransportError("No BlueZ adapter found on system D-Bus")

    def _find_device_path(self) -> str | None:
        objs = self._get_managed_objects()
        for path, ifaces in objs.items():
            dev = ifaces.get(DEVICE_IFACE)
            if dev and str(dev.get("Address", "")).upper() == self.mac:
                return path
        return None

    def _get_prop(self, path: str, iface: str, prop: str):
        res = self._bus.call_sync(
            BLUEZ_BUS,
            path,
            PROPS_IFACE,
            "Get",
            GLib.Variant("(ss)", (iface, prop)),
            GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        return res.unpack()[0]

    def _pump_glib(self, duration_s: float = 0.05) -> None:
        ctx = GLib.MainContext.default()
        deadline = time.monotonic() + duration_s
        while time.monotonic() < deadline:
            if not ctx.iteration(False):
                time.sleep(0.005)

    def _le_scan_for_device(self, timeout_s: float = 12.0) -> str:
        adapter = self._find_adapter()
        try:
            self._bus.call_sync(
                BLUEZ_BUS,
                adapter,
                ADAPTER_IFACE,
                "SetDiscoveryFilter",
                GLib.Variant("(a{sv})", ({"Transport": GLib.Variant("s", "le")},)),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
        except Exception:
            pass
        started = False
        try:
            self._bus.call_sync(
                BLUEZ_BUS,
                adapter,
                ADAPTER_IFACE,
                "StartDiscovery",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
            started = True
        except Exception:
            pass
        try:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                path = self._find_device_path()
                if path:
                    return path
                self._pump_glib(0.2)
            raise DFUTransportError(f"Watch {self.mac} not found during LE scan")
        finally:
            if started:
                try:
                    self._bus.call_sync(
                        BLUEZ_BUS,
                        adapter,
                        ADAPTER_IFACE,
                        "StopDiscovery",
                        None,
                        None,
                        Gio.DBusCallFlags.NONE,
                        5000,
                        None,
                    )
                except Exception:
                    pass

    def _resolve_chars(self) -> None:
        if not self._device_path:
            raise DFUTransportError("Not connected to any device")
        objs = self._get_managed_objects()
        prefix = self._device_path + "/"
        chars: dict[str, str] = {}
        mtus: dict[str, int] = {}
        for path, ifaces in objs.items():
            if not path.startswith(prefix):
                continue
            ch = ifaces.get(GATT_CHAR_IFACE)
            if not ch:
                continue
            uuid = str(ch.get("UUID", "")).lower()
            s = short_uuid(uuid)
            chars[s] = path
            if "MTU" in ch:
                mtus[s] = int(ch["MTU"])
        self._chars = chars
        self._char_mtus = mtus

    def connect(self, timeout_s: float = 20.0) -> None:
        """Connect to the watch and wait for GATT services to resolve."""
        path = self._find_device_path()
        if not path:
            path = self._le_scan_for_device(timeout_s=min(10.0, timeout_s))
        self._device_path = path

        connected = False
        try:
            connected = bool(self._get_prop(path, DEVICE_IFACE, "Connected"))
        except Exception:
            connected = False

        if not connected:
            self._bus.call_sync(
                BLUEZ_BUS,
                path,
                DEVICE_IFACE,
                "Connect",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                int(timeout_s * 1000),
                None,
            )

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if bool(self._get_prop(path, DEVICE_IFACE, "ServicesResolved")):
                self._resolve_chars()
                return
            self._pump_glib(0.15)
        raise DFUTransportError(f"ServicesResolved timeout for {self.mac}")

    def disconnect(self) -> None:
        """Cleanly unsubscribe notifications and disconnect."""
        for char_short in list(self._signal_subs.keys()):
            try:
                self.stop_notify(char_short)
            except Exception:
                pass
        if self._device_path:
            try:
                self._bus.call_sync(
                    BLUEZ_BUS,
                    self._device_path,
                    DEVICE_IFACE,
                    "Disconnect",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    5000,
                    None,
                )
            except Exception:
                pass

    def _char_path(self, char_short: str) -> str:
        key = char_short.lower()
        if key not in self._chars:
            self._resolve_chars()
        if key not in self._chars:
            raise DFUTransportError(
                f"Characteristic '{char_short}' not found (available: {sorted(self._chars)})"
            )
        return self._chars[key]

    # ------------------------------------------------------------------
    # DFUTransport protocol implementation
    # ------------------------------------------------------------------

    def read_char(self, char_short: str) -> bytes:
        path = self._char_path(char_short)
        res = self._bus.call_sync(
            BLUEZ_BUS,
            path,
            GATT_CHAR_IFACE,
            "ReadValue",
            GLib.Variant("(a{sv})", ({},)),
            GLib.VariantType("(ay)"),
            Gio.DBusCallFlags.NONE,
            10000,
            None,
        )
        return bytes(res.unpack()[0])

    def write_char(
        self, char_short: str, data: bytes, *, with_response: bool
    ) -> None:
        path = self._char_path(char_short)
        opts = {"type": GLib.Variant("s", "request" if with_response else "command")}
        self._bus.call_sync(
            BLUEZ_BUS,
            path,
            GATT_CHAR_IFACE,
            "WriteValue",
            GLib.Variant("(aya{sv})", (list(data), opts)),
            None,
            Gio.DBusCallFlags.NONE,
            10000,
            None,
        )
        if not with_response and self.data_packet_delay_s > 0:
            self._pump_glib(self.data_packet_delay_s)

    def start_notify(
        self, char_short: str, callback: Callable[[bytes], None]
    ) -> None:
        key = char_short.lower()
        path = self._char_path(key)
        self._notify_queues.setdefault(key, collections.deque())
        self._notify_callbacks[key] = callback

        def _on_props(_conn, _sender, _obj_path, _iface, _signal, params):
            iface_name, changed, _invalidated = params.unpack()
            if iface_name == GATT_CHAR_IFACE and "Value" in changed:
                val = bytes(changed["Value"])
                self._notify_queues[key].append(val)
                cb = self._notify_callbacks.get(key)
                if cb is not None:
                    cb(val)

        if key in self._signal_subs:
            self._bus.signal_unsubscribe(self._signal_subs.pop(key))
        sub_id = self._bus.signal_subscribe(
            BLUEZ_BUS,
            PROPS_IFACE,
            "PropertiesChanged",
            path,
            None,
            Gio.DBusSignalFlags.NONE,
            _on_props,
        )
        self._signal_subs[key] = sub_id
        self._bus.call_sync(
            BLUEZ_BUS,
            path,
            GATT_CHAR_IFACE,
            "StartNotify",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            10000,
            None,
        )

    def stop_notify(self, char_short: str) -> None:
        key = char_short.lower()
        if key in self._signal_subs:
            self._bus.signal_unsubscribe(self._signal_subs.pop(key))
        self._notify_callbacks.pop(key, None)
        path = self._chars.get(key)
        if path:
            try:
                self._bus.call_sync(
                    BLUEZ_BUS,
                    path,
                    GATT_CHAR_IFACE,
                    "StopNotify",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    5000,
                    None,
                )
            except Exception:
                pass

    def wait_for_notify(self, char_short: str, timeout_s: float = 5.0) -> bytes:
        key = char_short.lower()
        q = self._notify_queues.setdefault(key, collections.deque())
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if q:
                return q.popleft()
            self._pump_glib(0.05)
        raise DFUTransportError(
            f"Timeout ({timeout_s:.1f}s) waiting for notification on '{char_short}'"
        )

    def _remove_stale_dfu_devices(self) -> None:
        adapter = self._find_adapter()
        objs = self._get_managed_objects()
        dfu_uuid = "00006287-3c17-d293-8e48-14fe2e4da212"
        for path, ifaces in objs.items():
            dev = ifaces.get(DEVICE_IFACE)
            if not dev:
                continue
            name = str(dev.get("Name", "") or dev.get("Alias", ""))
            uuids = [str(u).lower() for u in dev.get("UUIDs", [])]
            if name == "BeeTgt" or (dfu_uuid in uuids and str(dev.get("Address", "")).upper() != self.mac):
                try:
                    self._bus.call_sync(
                        BLUEZ_BUS,
                        adapter,
                        ADAPTER_IFACE,
                        "RemoveDevice",
                        GLib.Variant("(o)", (path,)),
                        None,
                        Gio.DBusCallFlags.NONE,
                        5000,
                        None,
                    )
                except Exception:
                    pass

    def _find_dfu_device_path(self) -> str | None:
        """Find a live watch in DFU bootloader mode (BeeTgt / 6287 with active RSSI)."""
        objs = self._get_managed_objects()
        dfu_uuid = "00006287-3c17-d293-8e48-14fe2e4da212"
        for path, ifaces in objs.items():
            dev = ifaces.get(DEVICE_IFACE)
            if not dev:
                continue
            if dev.get("RSSI") is None and not dev.get("Connected"):
                continue
            uuids = [str(u).lower() for u in dev.get("UUIDs", [])]
            name = str(dev.get("Name", "") or dev.get("Alias", ""))
            if name == "BeeTgt" or (dfu_uuid in uuids and len(uuids) <= 3):
                return path
        return None

    def _le_scan_for_dfu_device(self, timeout_s: float = 12.0) -> str:
        adapter = self._find_adapter()
        self._remove_stale_dfu_devices()
        try:
            self._bus.call_sync(
                BLUEZ_BUS,
                adapter,
                ADAPTER_IFACE,
                "SetDiscoveryFilter",
                GLib.Variant("(a{sv})", ({"Transport": GLib.Variant("s", "le")},)),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
        except Exception:
            pass
        started = False
        try:
            self._bus.call_sync(
                BLUEZ_BUS,
                adapter,
                ADAPTER_IFACE,
                "StartDiscovery",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
            started = True
        except Exception:
            pass
        try:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                path = self._find_dfu_device_path()
                if path:
                    return path
                self._pump_glib(0.2)
            raise DFUTransportError("DFU bootloader (BeeTgt / 6287) not found during LE scan")
        finally:
            if started:
                try:
                    self._bus.call_sync(
                        BLUEZ_BUS,
                        adapter,
                        ADAPTER_IFACE,
                        "StopDiscovery",
                        None,
                        None,
                        Gio.DBusCallFlags.NONE,
                        5000,
                        None,
                    )
                except Exception:
                    pass

    def wait_for_dfu_reconnect(self, timeout_s: float = 20.0) -> None:
        """Wait for the watch to reboot into DFU mode (BeeTgt / 6287) and connect."""
        deadline = time.monotonic() + timeout_s
        if self._device_path:
            drop_deadline = min(deadline, time.monotonic() + 5.0)
            while time.monotonic() < drop_deadline:
                try:
                    if not bool(self._get_prop(self._device_path, DEVICE_IFACE, "Connected")):
                        break
                except Exception:
                    break
                self._pump_glib(0.1)

        time.sleep(1.5)
        self._chars.clear()
        self._char_mtus.clear()

        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                remaining = max(3.0, deadline - time.monotonic())
                dfu_path = self._le_scan_for_dfu_device(timeout_s=min(8.0, remaining))
                self._device_path = dfu_path
                connected = False
                try:
                    connected = bool(self._get_prop(dfu_path, DEVICE_IFACE, "Connected"))
                except Exception:
                    connected = False
                if not connected:
                    self._bus.call_sync(
                        BLUEZ_BUS,
                        dfu_path,
                        DEVICE_IFACE,
                        "Connect",
                        None,
                        None,
                        Gio.DBusCallFlags.NONE,
                        int(min(10.0, remaining) * 1000),
                        None,
                    )
                res_deadline = min(deadline, time.monotonic() + 8.0)
                while time.monotonic() < res_deadline:
                    if bool(self._get_prop(dfu_path, DEVICE_IFACE, "ServicesResolved")):
                        self._resolve_chars()
                        break
                    self._pump_glib(0.15)
                if CHAR_DFU_DATA in self._chars and CHAR_DFU_CONTROL in self._chars:
                    return
                last_err = DFUTransportError(
                    f"Connected to {dfu_path}, but DFU chars missing (have {sorted(self._chars)})"
                )
            except Exception as exc:
                last_err = exc
            self._pump_glib(0.5)
        raise DFUTransportError(
            f"Failed to reconnect in DFU mode within {timeout_s:.1f}s: {last_err}"
        )

    def negotiate_mtu(self, target_mtu: int = DEFAULT_TARGET_MTU) -> int:
        self._resolve_chars()
        mtu = self._char_mtus.get(CHAR_DFU_DATA) or self._char_mtus.get(CHAR_DFU_CONTROL)
        if mtu:
            return min(int(mtu), target_mtu)
        return target_mtu


def main(argv: list[str] | None = None) -> int:
    import subprocess

    from watchface.digital import ACCENT_PALETTES, build_digital_tech_dashboard

    parser = argparse.ArgumentParser(
        description="Safe Realtek 0x2799 watchface uploader over BlueZ D-Bus"
    )
    parser.add_argument(
        "package",
        type=Path,
        nargs="?",
        default=None,
        help="Path to 0x2799 watchface .bin (omit if using --digital)",
    )
    parser.add_argument(
        "--digital",
        action="store_true",
        help="Compile Option A pure-digital Tech Dashboard in memory and upload",
    )
    parser.add_argument(
        "--accent",
        choices=tuple(sorted(ACCENT_PALETTES)),
        default="cyan",
        help="Accent palette when using --digital (default: cyan)",
    )
    parser.add_argument(
        "--locale",
        choices=("pt", "en"),
        default="pt",
        help="Weekday locale when using --digital (default: pt)",
    )
    parser.add_argument(
        "--no-seconds",
        action="store_true",
        help="Omit live :SS badge when using --digital",
    )
    parser.add_argument(
        "--pause-watchd",
        action="store_true",
        help="Automatically pause watchd before --live DFU and resume in finally",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Actually write to BLE DFU (default is safe dry-run)",
    )
    parser.add_argument(
        "--mac",
        default=WATCH_BLE_MAC,
        help=f"Watch BLE MAC (default {WATCH_BLE_MAC})",
    )
    args = parser.parse_args(argv)

    if args.digital:
        pkg = build_digital_tech_dashboard(
            accent=args.accent,
            weekday_locale=args.locale,
            include_seconds=not args.no_seconds,
        )
        pkg_label = f"digital:{args.accent}:{args.locale}"
    elif args.package is not None:
        pkg = args.package.read_bytes()
        pkg_label = str(args.package)
    else:
        parser.error("provide a package .bin path or pass --digital")
        return 2

    audit = validate_package(pkg)
    print(
        f"Package: {pkg_label} ({len(pkg)} B) | valid={audit.valid} "
        f"| ic_type=0x{audit.ic_type:02x} | image_id=0x{audit.image_id:04x}"
    )
    for w in audit.warnings:
        print(f"  WARN: {w}")
    if not audit.valid:
        for e in audit.errors:
            print(f"  ERR: {e}", file=sys.stderr)
        return 1

    def _on_progress(p: UploadProgress) -> None:
        pct = (p.bytes_transferred * 100.0 / p.total_bytes) if p.total_bytes else 0.0
        buf_str = (
            f"buf {p.buffer_index + 1}/{p.total_buffers}"
            if p.buffer_index is not None
            else p.step
        )
        print(f"  [{pct:5.1f}%] {buf_str} ({p.bytes_transferred}/{p.total_bytes} B)")

    uploader = RealtekDFUUploader()
    if not args.live:
        res = uploader.upload(
            pkg,
            aes_key=REALTEK_SDK_DEFAULT_OTA_KEY,
            dry_run=True,
            on_progress=_on_progress,
        )
        print(
            f"DRY-RUN OK: buffers={res.buffer_count}, packets={res.packet_count}, "
            f"ble_writes={res.ble_writes_performed}"
        )
        return 0

    paused = False
    if args.pause_watchd:
        subprocess.run([sys.executable, "-m", "watchctl.cli", "pause"], check=False)
        paused = True
        time.sleep(3.5)

    transport = BlueZDFUTransport(mac=args.mac)
    try:
        print(f"Connecting to {args.mac}...")
        transport.connect()
        print("Connected. Starting guarded Realtek 0x2799 DFU upload...")
        live_uploader = RealtekDFUUploader(transport=transport)
        res = live_uploader.upload(
            pkg,
            aes_key=REALTEK_SDK_DEFAULT_OTA_KEY,
            dry_run=False,
            confirm_image_id=ALLOWED_IMAGE_ID,
            on_progress=_on_progress,
        )
        print(
            f"UPLOAD COMPLETE: activated={res.activated}, "
            f"buffers={res.buffer_count}, ble_writes={res.ble_writes_performed}"
        )
        return 0
    finally:
        transport.disconnect()
        if paused:
            time.sleep(2.0)
            subprocess.run([sys.executable, "-m", "watchctl.cli", "resume"], check=False)


if __name__ == "__main__":
    raise SystemExit(main())

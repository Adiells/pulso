"""Hardware and protocol configuration for the WearPro ``c63C2`` smartwatch.

The device identifies itself as a Realtek RTL8762 based WearPro watch.  This
module is intentionally dependency-free: it only exposes typed constants and
the GATT layout discovered on the hardware, so that transport, protocol and
watch-face code can share one source of truth.

Nothing in here talks to the device.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

__all__ = [
    "WATCH_BLE_MAC",
    "WATCH_CLASSIC_MAC",
    "WATCH_NAME",
    "WATCH_MODEL",
    "WATCH_FIRMWARE",
    "WATCH_IC_TYPE",
    "GattCharacteristic",
    "GattService",
    "DTS_SERVICE",
    "FAST_TRANSFER_SERVICE",
    "OTA_SERVICE",
    "DFU_SERVICE",
    "IMMEDIATE_ALERT_SERVICE",
    "BATTERY_SERVICE",
    "WERUN_SERVICE",
    "WATCH_SERVICES",
    "DEFAULT_POMODORO_WORK_MIN",
    "DEFAULT_POMODORO_BREAK_MIN",
    "DEFAULT_POMODORO_CYCLES",
    "short_uuid",
    "find_service",
    "find_characteristic",
    "characteristics_for",
    "all_characteristics",
    "default_socket_path",
]

# ---------------------------------------------------------------------------
# Device identity
# ---------------------------------------------------------------------------

WATCH_BLE_MAC = "D9:7A:7B:CD:A0:10"
WATCH_CLASSIC_MAC = "12:A2:00:49:0D:AF"
WATCH_NAME = "Smart Watch"
WATCH_MODEL = "c63C2"
WATCH_FIRMWARE = "1.21.97"

#: Realtek IC type reported by the device (``0x09`` = RTL8762 family).
WATCH_IC_TYPE = 0x09

# ---------------------------------------------------------------------------
# GATT model
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GattCharacteristic:
    """A single GATT characteristic, addressable by full UUID or 16-bit alias."""

    uuid: str
    short: str
    name: str
    properties: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class GattService:
    """A GATT service together with the characteristics we care about."""

    uuid: str
    short: str
    name: str
    characteristics: tuple[GattCharacteristic, ...] = ()

    def characteristic(self, ref: str) -> GattCharacteristic | None:
        """Return a characteristic of this service by full UUID or short alias."""
        return _match(self.characteristics, ref)


def short_uuid(uuid: str) -> str:
    """Return the 16-bit alias of a 128-bit UUID (bytes 2-3, e.g. ``ff02``).

    Both the Bluetooth base UUID layout (``0000ff02-...``) and the vendor
    layouts used here (``c3e6c1a1-...``) carry the alias in the same place.
    """
    value = _normalize(uuid)
    return value[4:8]


def _normalize(ref: str) -> str:
    return ref.strip().lower().strip("{}")


def _match(items: tuple, ref: str):  # type: ignore[type-arg]
    wanted = _normalize(ref)
    for item in items:
        if wanted in (item.uuid, item.short):
            return item
    return None


# ---------------------------------------------------------------------------
# Primary WearPro / Realtek DTS service
# ---------------------------------------------------------------------------

DTS_SERVICE_UUID = "000001ff-3c17-d293-8e48-14fe2e4da212"

# Verified on live hardware: while the parent service 01ff uses Realtek's
# vendor 128-bit base, its characteristics use the Bluetooth SIG 16-bit base.
DTS_WRITE_UUID = "0000ff02-0000-1000-8000-00805f9b34fb"  # write (request only)
DTS_NOTIFY_UUID = "0000ff03-0000-1000-8000-00805f9b34fb"  # notify
DTS_RW_UUID = "0000ff04-0000-1000-8000-00805f9b34fb"  # read / write

DTS_WRITE_SHORT = "ff02"
DTS_NOTIFY_SHORT = "ff03"
DTS_RW_SHORT = "ff04"

DTS_SERVICE = GattService(
    uuid=DTS_SERVICE_UUID,
    short=short_uuid(DTS_SERVICE_UUID),
    name="WearPro DTS",
    characteristics=(
        GattCharacteristic(
            uuid=DTS_WRITE_UUID,
            short=DTS_WRITE_SHORT,
            name="DTS write",
            properties=("write",),
        ),
        GattCharacteristic(
            uuid=DTS_NOTIFY_UUID,
            short=DTS_NOTIFY_SHORT,
            name="DTS notify",
            properties=("notify",),
        ),
        GattCharacteristic(
            uuid=DTS_RW_UUID,
            short=DTS_RW_SHORT,
            name="DTS read/write",
            properties=("read", "write"),
        ),
    ),
)

# ---------------------------------------------------------------------------
# WearPro command & fast transfer service (c1a0: primary 0x55 0x20 / 0x30 pipe)
# ---------------------------------------------------------------------------

FAST_TRANSFER_SERVICE_UUID = "c3e6c1a0-e966-1000-8000-be99c223df6a"

FAST_TRANSFER_WRITE_UUID = "c3e6c1a1-e966-1000-8000-be99c223df6a"
FAST_TRANSFER_NOTIFY_UUID = "c3e6c1a2-e966-1000-8000-be99c223df6a"
FAST_TRANSFER_NOTIFY2_UUID = "c3e6c1a3-e966-1000-8000-be99c223df6a"

FAST_TRANSFER_CHAR_UUIDS = (
    FAST_TRANSFER_WRITE_UUID,
    FAST_TRANSFER_NOTIFY_UUID,
    FAST_TRANSFER_NOTIFY2_UUID,
)

FAST_TRANSFER_SERVICE = GattService(
    uuid=FAST_TRANSFER_SERVICE_UUID,
    short=short_uuid(FAST_TRANSFER_SERVICE_UUID),
    name="Fast transfer",
    characteristics=(
        GattCharacteristic(
            uuid=FAST_TRANSFER_WRITE_UUID,
            short="c1a1",
            name="Fast transfer c1a1",
            properties=("write-without-response",),
        ),
        GattCharacteristic(
            uuid=FAST_TRANSFER_NOTIFY_UUID,
            short="c1a2",
            name="Fast transfer c1a2",
            properties=("notify",),
        ),
        GattCharacteristic(
            uuid=FAST_TRANSFER_NOTIFY2_UUID,
            short="c1a3",
            name="Fast transfer c1a3",
            properties=("notify",),
        ),
    ),
)

# ---------------------------------------------------------------------------
# Realtek OTA service
# ---------------------------------------------------------------------------

OTA_SERVICE_UUID = "0000d0ff-3c17-d293-8e48-14fe2e4da212"

# Verified on live hardware: ffd6/ffd7 do not exist on c63C2, and all OTA
# characteristics use the Bluetooth SIG 16-bit base UUID.
OTA_CHAR_SHORTS = (
    "ffd1",
    "ffd2",
    "ffd3",
    "ffd4",
    "ffd5",
    "ffd8",
    "ffe0",
    "fff1",
    "fff2",
    "fff3",
)

_OTA_CHAR_PROPERTIES: dict[str, tuple[str, ...]] = {
    "ffd1": ("write-without-response",),
    "ffd2": ("read",),
    "ffd3": ("read",),
    "ffd4": ("read",),
    "ffd5": ("read",),
    "ffd8": ("write-without-response",),
    "ffe0": ("read",),
    "fff1": ("read",),
    "fff2": ("write",),
    "fff3": ("read",),
}

OTA_SERVICE = GattService(
    uuid=OTA_SERVICE_UUID,
    short=short_uuid(OTA_SERVICE_UUID),
    name="Realtek OTA",
    characteristics=tuple(
        GattCharacteristic(
            uuid=f"0000{short}-0000-1000-8000-00805f9b34fb",
            short=short,
            name=f"OTA {short}",
            properties=_OTA_CHAR_PROPERTIES[short],
        )
        for short in OTA_CHAR_SHORTS
    ),
)

# ---------------------------------------------------------------------------
# Realtek DFU service
# ---------------------------------------------------------------------------

DFU_SERVICE_UUID = "00006287-3c17-d293-8e48-14fe2e4da212"

DFU_SERVICE = GattService(
    uuid=DFU_SERVICE_UUID,
    short=short_uuid(DFU_SERVICE_UUID),
    name="Realtek DFU",
    characteristics=(
        # Note: in Realtek DFU mode, 6387 carries bulk image chunks
        # (write-without-response) and 6487 carries control opcodes/ACKs
        # (write + notify). Existing names are preserved for compatibility.
        GattCharacteristic(
            uuid="00006387-3c17-d293-8e48-14fe2e4da212",
            short="6387",
            name="DFU control",
            properties=("write-without-response",),
        ),
        GattCharacteristic(
            uuid="00006487-3c17-d293-8e48-14fe2e4da212",
            short="6487",
            name="DFU data",
            properties=("write", "notify"),
        ),
    ),
)

# ---------------------------------------------------------------------------
# Bluetooth SIG services
# ---------------------------------------------------------------------------

IMMEDIATE_ALERT_SERVICE = GattService(
    uuid="00001802-0000-1000-8000-00805f9b34fb",
    short="1802",
    name="Immediate Alert",
    characteristics=(
        GattCharacteristic(
            uuid="00002a06-0000-1000-8000-00805f9b34fb",
            short="2a06",
            name="Alert Level",
            properties=("write-without-response",),
        ),
    ),
)

BATTERY_SERVICE = GattService(
    uuid="0000180f-0000-1000-8000-00805f9b34fb",
    short="180f",
    name="Battery",
    characteristics=(
        GattCharacteristic(
            uuid="00002a19-0000-1000-8000-00805f9b34fb",
            short="2a19",
            name="Battery Level",
            properties=("read", "notify"),
        ),
    ),
)

WERUN_SERVICE = GattService(
    uuid="0000fee7-0000-1000-8000-00805f9b34fb",
    short="fee7",
    name="WeRun",
    characteristics=(
        GattCharacteristic(
            uuid="0000fea1-0000-1000-8000-00805f9b34fb",
            short="fea1",
            name="WeRun control",
            properties=("read", "notify"),
        ),
        GattCharacteristic(
            uuid="0000fec9-0000-1000-8000-00805f9b34fb",
            short="fec9",
            name="WeRun data",
            properties=("read",),
        ),
    ),
)

#: Every service discovered on the watch, in probing order.
WATCH_SERVICES: tuple[GattService, ...] = (
    DTS_SERVICE,
    FAST_TRANSFER_SERVICE,
    OTA_SERVICE,
    DFU_SERVICE,
    IMMEDIATE_ALERT_SERVICE,
    BATTERY_SERVICE,
    WERUN_SERVICE,
)

# ---------------------------------------------------------------------------
# Lookup helpers (match by full 128-bit UUID or 16-bit suffix)
# ---------------------------------------------------------------------------


def find_service(ref: str) -> GattService | None:
    """Look up a service by full UUID or short alias (e.g. ``ff02``)."""
    return _match(WATCH_SERVICES, ref)


def characteristics_for(ref: str) -> tuple[GattCharacteristic, ...]:
    """Return the characteristics of the service named by ``ref``."""
    service = find_service(ref)
    return service.characteristics if service else ()


def all_characteristics() -> Iterator[GattCharacteristic]:
    """Iterate over every known characteristic across all services."""
    for service in WATCH_SERVICES:
        yield from service.characteristics


def find_characteristic(ref: str) -> GattCharacteristic | None:
    """Look up a characteristic by full UUID or short alias."""
    wanted = _normalize(ref)
    for characteristic in all_characteristics():
        if wanted in (characteristic.uuid, characteristic.short):
            return characteristic
    return None


# ---------------------------------------------------------------------------
# Host defaults
# ---------------------------------------------------------------------------

#: Default Pomodoro timer settings used by the daemon/CLI.
DEFAULT_POMODORO_WORK_MIN = 25
DEFAULT_POMODORO_BREAK_MIN = 5
DEFAULT_POMODORO_CYCLES = 4


def default_socket_path() -> Path:
    """Return the UNIX socket path used to reach the host ``watchd`` daemon.

    Honours ``$XDG_RUNTIME_DIR`` and falls back to ``/run/user/<uid>``.
    """
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir) / "watchd.sock"
    return Path("/run/user") / str(os.getuid()) / "watchd.sock"

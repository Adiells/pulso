"""Safe Realtek RTL8762D DFU watchface uploader for the WearPro ``c63C2``.

Implements the exact 17-step Realtek Bee2 / RTL8762D DFU state machine and
pre-OTA inspection sequence documented in ``docs/protocol_findings.md``
(Section 5), wrapped in non-negotiable anti-brick guardrails:

1. **Image ID allowlist (``0x2799`` ONLY):** Any firmware, bootloader, patch,
   or non-watchface image ID unconditionally raises :class:`UnsafeImageError`.
2. **Pre-flight hardware verification:**
   * ``d0ff/fff1`` must report ``ic_type == 0x09`` (:class:`WrongICTypeError`).
   * ``180f/2a19`` battery level must be ``>= 30%`` (:class:`LowBatteryError`).
   * Package must be non-empty and pass :func:`watchface.packer.validate_package`.
   * If the device requires AES encryption (``ota_mode & 0x02``), a valid
     32-byte ``aes_key`` must be supplied (:class:`MissingOTAKeyError`).
3. **Safe-by-default ``dry_run=True``:** Calling :meth:`RealtekDFUUploader.upload`
   with default arguments performs **zero BLE writes** and returns a complete,
   auditable transfer plan + structured transfer log. Live writes require
   explicit ``dry_run=False, confirm_image_id=0x2799``.
4. **Mandatory ``0x03`` validation gate before ``0x04`` activation:** DFU
   opcode ``0x04`` (Active Image & Reset) is never transmitted unless opcode
   ``0x03`` (Validate FW Image) returns ``10 03 01``.

This module has zero runtime dependency on BlueZ/GLib and never opens a
Bluetooth connection on its own; all I/O flows through an injected
:class:`DFUTransport`.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Callable, Protocol, runtime_checkable

from watchface.packer import (
    ALLOWED_IC_TYPE,
    ALLOWED_IMAGE_ID,
    ATT_DATA_CHUNK_SIZE,
    CTRL_HEADER_SIZE,
    MAX_BUFFER_SIZE,
    REALTEK_SDK_DEFAULT_OTA_KEY,
    START_DFU_HEADER_SIZE,
    DFUBufferChunk,
    ImgCtrlHeader,
    InvalidPackageError,
    MissingOTAKeyError,
    PackageAuditReport,
    UnsafeImageError,
    chunk_for_dfu,
    decrypt_captured_dfu_stream,
    validate_package,
)

__all__ = [
    # Guardrail & protocol constants
    "MIN_BATTERY_PERCENT",
    "EXPECTED_OTA_PROTOCOL_TYPE",
    "DEFAULT_TARGET_MTU",
    "DEFAULT_CONN_INTERVAL_MIN",
    "DEFAULT_CONN_INTERVAL_MAX",
    "DEFAULT_CONN_LATENCY",
    "DEFAULT_CONN_TIMEOUT",
    "DEFAULT_MAX_BUFFER_RETRIES",
    "CHAR_OTA_ENTER",
    "CHAR_OTA_MAC",
    "CHAR_OTA_DEV_INFO",
    "CHAR_OTA_PROTOCOL_TYPE",
    "CHAR_OTA_IMAGE_VERSIONS",
    "CHAR_BATTERY_LEVEL",
    "CHAR_DFU_DATA",
    "CHAR_DFU_CONTROL",
    # DFU opcodes & status codes
    "DFU_OP_START",
    "DFU_OP_RECEIVE_FW",
    "DFU_OP_VALIDATE",
    "DFU_OP_ACTIVATE_RESET",
    "DFU_OP_REPORT_TARGET_INFO",
    "DFU_OP_CONN_PARAMS",
    "DFU_OP_ENABLE_BUFFER_CHECK",
    "DFU_OP_BUFFER_CHECK",
    "DFU_OP_NOTIFY",
    "DFU_STATUS_OK",
    "DFU_STATUS_INVALID_PARAM",
    "DFU_STATUS_OP_FAILED",
    "DFU_STATUS_DATA_SIZE_EXCEEDS",
    "DFU_STATUS_CRC_ERROR",
    "DFU_STATUS_LENGTH_ERROR",
    "DFU_STATUS_FLASH_WRITE_ERROR",
    "DFU_STATUS_FLASH_ERASE_ERROR",
    # Exceptions
    "DFUError",
    "WrongICTypeError",
    "LowBatteryError",
    "DFUTransportError",
    "DFUProtocolError",
    "DFUValidationError",
    # Models & transport protocol
    "OTADeviceInfo",
    "PreFlightReport",
    "TransferLogEntry",
    "UploadProgress",
    "DFUPlanStep",
    "UploadResult",
    "DFUTransport",
    # Parsers & uploader
    "parse_fff1_device_info",
    "parse_battery_level",
    "parse_ota_protocol_type",
    "parse_dfu_notification",
    "build_conn_params_cmd",
    "build_report_target_info_cmd",
    "build_start_dfu_cmd",
    "build_receive_fw_cmd",
    "build_validate_fw_cmd",
    "build_activate_reset_cmd",
    "RealtekDFUUploader",
]

# ---------------------------------------------------------------------------
# Protocol & guardrail constants
# ---------------------------------------------------------------------------

#: Non-negotiable minimum watch battery percentage required before OTA.
MIN_BATTERY_PERCENT: int = 30

#: Realtek OTA protocol type observed on c63C2 ``d0ff/fff3`` (``12 00`` LE).
EXPECTED_OTA_PROTOCOL_TYPE: int = 0x0012

#: Target ATT MTU negotiated in DFU mode (``0x00f7`` = 247B -> 244B ATT payload).
DEFAULT_TARGET_MTU: int = 247

#: Captured DFU connection parameters (cmd ``0x07``): 7.5ms..21.25ms, lat=0, 5s.
DEFAULT_CONN_INTERVAL_MIN: int = 6
DEFAULT_CONN_INTERVAL_MAX: int = 17
DEFAULT_CONN_LATENCY: int = 0
DEFAULT_CONN_TIMEOUT: int = 500  # 0x01f4 = 5.0s (in 10ms units)

DEFAULT_MAX_BUFFER_RETRIES: int = 3

# GATT characteristic short UUIDs (matching watchctl/config.py).
CHAR_OTA_ENTER: str = "ffd1"
CHAR_OTA_MAC: str = "ffd2"
CHAR_OTA_IMAGE_VERSIONS: str = "ffe0"
CHAR_OTA_DEV_INFO: str = "fff1"
CHAR_OTA_PROTOCOL_TYPE: str = "fff3"
CHAR_BATTERY_LEVEL: str = "2a19"
CHAR_DFU_DATA: str = "6387"
CHAR_DFU_CONTROL: str = "6487"

# Realtek DFU control opcodes (sent on 6487).
DFU_OP_START: int = 0x01
DFU_OP_RECEIVE_FW: int = 0x02
DFU_OP_VALIDATE: int = 0x03
DFU_OP_ACTIVATE_RESET: int = 0x04
DFU_OP_REPORT_TARGET_INFO: int = 0x06
DFU_OP_CONN_PARAMS: int = 0x07
DFU_OP_ENABLE_BUFFER_CHECK: int = 0x09
DFU_OP_BUFFER_CHECK: int = 0x0A
DFU_OP_NOTIFY: int = 0x10

# Realtek DFU notification status codes.
DFU_STATUS_OK: int = 0x01
DFU_STATUS_INVALID_PARAM: int = 0x02
DFU_STATUS_OP_FAILED: int = 0x03
DFU_STATUS_DATA_SIZE_EXCEEDS: int = 0x04
DFU_STATUS_CRC_ERROR: int = 0x05
DFU_STATUS_LENGTH_ERROR: int = 0x06
DFU_STATUS_FLASH_WRITE_ERROR: int = 0x07
DFU_STATUS_FLASH_ERASE_ERROR: int = 0x08

_DFU_STATUS_NAMES: dict[int, str] = {
    DFU_STATUS_OK: "OK",
    DFU_STATUS_INVALID_PARAM: "INVALID_PARAM",
    DFU_STATUS_OP_FAILED: "OPERATION_FAILED",
    DFU_STATUS_DATA_SIZE_EXCEEDS: "DATA_SIZE_EXCEEDS_LIMIT",
    DFU_STATUS_CRC_ERROR: "CRC_ERROR",
    DFU_STATUS_LENGTH_ERROR: "LENGTH_ERROR",
    DFU_STATUS_FLASH_WRITE_ERROR: "FLASH_WRITE_ERROR",
    DFU_STATUS_FLASH_ERASE_ERROR: "FLASH_ERASE_ERROR",
}

#: Default simulated c63C2 pre-flight readings used in offline ``dry_run=True``
#: mode when no transport is attached.
DEFAULT_DRY_RUN_FFF1: bytes = bytes.fromhex("09 01 00 07 00 08 00 00 f0 0f 00 00")
DEFAULT_DRY_RUN_FFF3: bytes = bytes.fromhex("12 00")
DEFAULT_DRY_RUN_BATTERY: bytes = bytes([90])


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class DFUError(RuntimeError):
    """Base error for Realtek DFU upload failures."""


class WrongICTypeError(UnsafeImageError):
    """Raised when the connected watch reports ``ic_type != 0x09``."""


class LowBatteryError(DFUError):
    """Raised when watch battery is below ``MIN_BATTERY_PERCENT`` (30%)."""


class DFUTransportError(DFUError):
    """Raised when the BLE transport is missing, disconnected, or times out."""


class DFUProtocolError(DFUError):
    """Raised on malformed or unexpected DFU control responses."""


class DFUValidationError(DFUError):
    """Raised when cmd ``0x03`` (Validate FW Image) fails; ``0x04`` is NOT sent."""


# ---------------------------------------------------------------------------
# Data models & transport interface
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OTADeviceInfo:
    """Decoded Realtek ``d0ff/fff1`` OTA device info characteristic (12 bytes)."""

    ic_type: int
    spec_version: int
    secure_version: int
    ota_mode: int
    max_buffer_size: int
    image_indicator: int
    raw: bytes

    @property
    def buffer_check_enabled(self) -> bool:
        return bool(self.ota_mode & 0x01)

    @property
    def aes_enabled(self) -> bool:
        return bool(self.ota_mode & 0x02)

    @property
    def aes_mode(self) -> int:
        return (self.ota_mode >> 2) & 0x01


@dataclass(frozen=True, slots=True)
class PreFlightReport:
    """Results of Section 5.1 pre-OTA hardware and package safety checks."""

    ic_type: int
    battery_percent: int
    ota_protocol_type: int
    device_info: OTADeviceInfo
    mac_address: str | None
    image_versions_hex: str | None
    package_audit: PackageAuditReport
    passed: bool


@dataclass(frozen=True, slots=True)
class TransferLogEntry:
    """Structured per-buffer transfer log entry."""

    buffer_index: int
    start_offset: int
    end_offset: int
    length: int
    packet_count: int
    crc16: int
    ack_status: int
    ack_offset: int
    attempt: int = 1
    simulated: bool = False

    @property
    def ack_status_name(self) -> str:
        return _DFU_STATUS_NAMES.get(self.ack_status, f"UNKNOWN(0x{self.ack_status:02x})")


@dataclass(frozen=True, slots=True)
class UploadProgress:
    """Progress callback snapshot delivered during dry-run or live DFU."""

    step: str
    buffer_index: int | None
    total_buffers: int
    bytes_transferred: int
    total_bytes: int
    crc16: int | None = None
    ack_status: int | None = None
    dry_run: bool = True

    @property
    def percent(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return min(100.0, 100.0 * self.bytes_transferred / self.total_bytes)


@dataclass(frozen=True, slots=True)
class DFUPlanStep:
    """One recorded step of the 17-step DFU state machine."""

    step_number: int
    name: str
    char: str
    op: str
    payload_hex: str
    executed: bool
    note: str = ""


@dataclass(frozen=True, slots=True)
class UploadResult:
    """Final outcome of :meth:`RealtekDFUUploader.upload` or replay planning."""

    dry_run: bool
    image_id: int
    ic_type: int
    total_size: int
    buffer_count: int
    packet_count: int
    ble_writes_performed: int
    activated: bool
    preflight: PreFlightReport
    start_dfu_block: bytes
    steps: tuple[DFUPlanStep, ...]
    transfer_log: tuple[TransferLogEntry, ...] = field(default_factory=tuple)


@runtime_checkable
class DFUTransport(Protocol):
    """Abstract BLE GATT transport used by :class:`RealtekDFUUploader`.

    Realtek DFU operates across two BLE connections: normal mode (``d0ff`` +
    ``180f``) and DFU bootloader mode (``6287`` exposing ``6387``/``6487``).
    Keeping this protocol abstract guarantees offline tests never touch BlueZ.
    """

    def read_char(self, char_short: str) -> bytes:
        """Read a GATT characteristic by short UUID (e.g. ``'fff1'``, ``'2a19'``)."""
        ...

    def write_char(
        self, char_short: str, data: bytes, *, with_response: bool
    ) -> None:
        """Write to a GATT characteristic (Write Request if ``with_response`` else Command)."""
        ...

    def start_notify(
        self, char_short: str, callback: Callable[[bytes], None]
    ) -> None:
        """Subscribe to GATT notifications on ``char_short``."""
        ...

    def stop_notify(self, char_short: str) -> None:
        """Unsubscribe from GATT notifications on ``char_short``."""
        ...

    def wait_for_notify(self, char_short: str, timeout_s: float = 5.0) -> bytes:
        """Block until the next notification arrives on ``char_short``."""
        ...

    def wait_for_dfu_reconnect(self, timeout_s: float = 15.0) -> None:
        """Wait for the watch to reboot into DFU bootloader exposing ``6287``."""
        ...

    def negotiate_mtu(self, target_mtu: int = DEFAULT_TARGET_MTU) -> int:
        """Negotiate (or query) ATT MTU on the DFU connection and return effective MTU."""
        ...


# ---------------------------------------------------------------------------
# Characteristic & command codecs
# ---------------------------------------------------------------------------


def parse_fff1_device_info(raw: bytes) -> OTADeviceInfo:
    """Parse the 12-byte ``d0ff/fff1`` Realtek OTA device info characteristic.

    Observed c63C2 value: ``09 01 00 07 00 08 00 00 f0 0f 00 00``.
    """
    data = bytes(raw)
    if len(data) < 6:
        raise DFUProtocolError(
            f"d0ff/fff1 response too short: {len(data)} bytes (need >= 6)"
        )
    ic_type = data[0]
    spec_ver = data[1]
    secure_ver = data[2]
    ota_mode = data[3]
    max_buf = struct.unpack_from("<H", data, 4)[0]
    image_indicator = (
        struct.unpack_from("<I", data, 8)[0] if len(data) >= 12 else 0
    )
    return OTADeviceInfo(
        ic_type=ic_type,
        spec_version=spec_ver,
        secure_version=secure_ver,
        ota_mode=ota_mode,
        max_buffer_size=max_buf,
        image_indicator=image_indicator,
        raw=data,
    )


def parse_battery_level(raw: bytes) -> int:
    """Parse the 1-byte Bluetooth SIG ``180f/2a19`` battery percentage."""
    data = bytes(raw)
    if len(data) < 1:
        raise DFUProtocolError("180f/2a19 battery response is empty")
    pct = data[0]
    if not (0 <= pct <= 100):
        raise DFUProtocolError(f"invalid battery percentage: {pct}")
    return pct


def parse_ota_protocol_type(raw: bytes) -> int:
    """Parse the 2-byte ``d0ff/fff3`` OTA protocol type (``0x0012`` LE on c63C2)."""
    data = bytes(raw)
    if len(data) < 2:
        raise DFUProtocolError(
            f"d0ff/fff3 response too short: {len(data)} bytes (need 2)"
        )
    return struct.unpack_from("<H", data, 0)[0]


def parse_dfu_notification(raw: bytes, expected_opcode: int) -> tuple[int, bytes]:
    """Validate and decode a ``6487`` DFU notification ``10 <opcode> <status> [...]``."""
    data = bytes(raw)
    if len(data) < 3:
        raise DFUProtocolError(
            f"DFU notification too short ({len(data)}B): {data.hex(' ')}"
        )
    if data[0] != DFU_OP_NOTIFY:
        raise DFUProtocolError(
            f"unexpected DFU notification prefix 0x{data[0]:02x} (expected 0x10)"
        )
    if data[1] != expected_opcode:
        raise DFUProtocolError(
            f"DFU notification opcode mismatch: got 0x{data[1]:02x}, "
            f"expected 0x{expected_opcode:02x}"
        )
    return data[2], data[3:]


def _enforce_image_id(image_id: int, context: str) -> None:
    if isinstance(image_id, bool) or not isinstance(image_id, int) or image_id != ALLOWED_IMAGE_ID:
        raise UnsafeImageError(
            f"anti-brick violation in {context}: image_id={image_id!r} "
            f"(ONLY watchface slot 0x{ALLOWED_IMAGE_ID:04x} is allowed)"
        )


def build_conn_params_cmd(
    *,
    min_interval: int = DEFAULT_CONN_INTERVAL_MIN,
    max_interval: int = DEFAULT_CONN_INTERVAL_MAX,
    latency: int = DEFAULT_CONN_LATENCY,
    timeout: int = DEFAULT_CONN_TIMEOUT,
) -> bytes:
    """Build DFU cmd ``0x07`` (Update Connection Parameters, 9 bytes)."""
    return bytes([DFU_OP_CONN_PARAMS]) + struct.pack(
        "<HHHH", min_interval, max_interval, latency, timeout
    )


def build_report_target_info_cmd(image_id: int = ALLOWED_IMAGE_ID) -> bytes:
    """Build DFU cmd ``0x06`` (Report Target Image Info, 3 bytes)."""
    _enforce_image_id(image_id, "cmd 0x06 (Report Target Image Info)")
    return bytes([DFU_OP_REPORT_TARGET_INFO]) + struct.pack("<H", image_id)


def build_start_dfu_cmd(start_dfu_block_16b: bytes) -> bytes:
    """Build DFU cmd ``0x01`` (Start DFU, 17 bytes)."""
    if len(start_dfu_block_16b) != START_DFU_HEADER_SIZE:
        raise DFUProtocolError(
            f"Start DFU header block must be {START_DFU_HEADER_SIZE}B, "
            f"got {len(start_dfu_block_16b)}"
        )
    return bytes([DFU_OP_START]) + bytes(start_dfu_block_16b)


def build_receive_fw_cmd(
    image_id: int = ALLOWED_IMAGE_ID,
    start_offset: int = CTRL_HEADER_SIZE,
) -> bytes:
    """Build DFU cmd ``0x02`` (Receive FW Image, 7 bytes)."""
    _enforce_image_id(image_id, "cmd 0x02 (Receive FW Image)")
    if start_offset < CTRL_HEADER_SIZE:
        raise DFUProtocolError(
            f"Receive FW start_offset must be >= {CTRL_HEADER_SIZE}, got {start_offset}"
        )
    return bytes([DFU_OP_RECEIVE_FW]) + struct.pack("<HI", image_id, start_offset)


def build_validate_fw_cmd(image_id: int = ALLOWED_IMAGE_ID) -> bytes:
    """Build DFU cmd ``0x03`` (Validate FW Image, 3 bytes)."""
    _enforce_image_id(image_id, "cmd 0x03 (Validate FW Image)")
    return bytes([DFU_OP_VALIDATE]) + struct.pack("<H", image_id)


def build_activate_reset_cmd() -> bytes:
    """Build DFU cmd ``0x04`` (Active Image & Reset, 1 byte)."""
    return bytes([DFU_OP_ACTIVATE_RESET])


# ---------------------------------------------------------------------------
# Safe Realtek DFU Uploader
# ---------------------------------------------------------------------------


class RealtekDFUUploader:
    """Safe 17-step Realtek Bee2 / RTL8762D watchface DFU uploader.

    ``dry_run=True`` is enforced by default on :meth:`upload`. Even when a
    live :class:`DFUTransport` is supplied, **zero BLE writes** are issued
    unless the caller explicitly passes ``dry_run=False, confirm_image_id=0x2799``
    and every anti-brick pre-flight check passes.
    """

    def __init__(
        self,
        transport: DFUTransport | None = None,
        *,
        min_battery_percent: int = MIN_BATTERY_PERCENT,
        max_buffer_retries: int = DEFAULT_MAX_BUFFER_RETRIES,
        notify_timeout_s: float = 5.0,
        reconnect_timeout_s: float = 15.0,
    ) -> None:
        if min_battery_percent < MIN_BATTERY_PERCENT:
            raise UnsafeImageError(
                f"cannot lower battery safety floor below {MIN_BATTERY_PERCENT}% "
                f"(got {min_battery_percent}%)"
            )
        self._transport = transport
        self._min_battery_percent = min_battery_percent
        self._max_buffer_retries = max(1, int(max_buffer_retries))
        self._notify_timeout_s = float(notify_timeout_s)
        self._reconnect_timeout_s = float(reconnect_timeout_s)

    # -- Pre-flight inspection (Section 5.1) ---------------------------------

    def run_preflight(
        self,
        package: bytes,
        *,
        aes_key: bytes | None = REALTEK_SDK_DEFAULT_OTA_KEY,
        strict_watchface_container: bool = True,
        dry_run: bool = True,
    ) -> PreFlightReport:
        """Execute all pre-OTA hardware and package guardrails.

        When ``self._transport`` is attached, reads ``fff3``, ``2a19``,
        ``fff1``, ``ffd2``, and ``ffe0`` (read-only GATT operations; zero
        writes). When ``self._transport`` is ``None`` and ``dry_run=True``,
        validates against the nominal c63C2 baseline readings.
        """
        # 1. Freeze buffer (anti-TOCTOU) and run package safety/structural audit
        package = bytes(package)
        audit = validate_package(
            package,
            strict_watchface_container=strict_watchface_container,
            raise_on_unsafe=True,
        )
        if not audit.valid:
            raise InvalidPackageError(
                "package failed validation: " + "; ".join(audit.errors)
            )
        _enforce_image_id(audit.image_id, "pre-flight package audit")

        # 2. Hardware telemetry reads (zero writes!)
        if self._transport is not None:
            fff3_raw = self._transport.read_char(CHAR_OTA_PROTOCOL_TYPE)
            bat_raw = self._transport.read_char(CHAR_BATTERY_LEVEL)
            fff1_raw = self._transport.read_char(CHAR_OTA_DEV_INFO)
            try:
                mac_raw = self._transport.read_char(CHAR_OTA_MAC)
                mac_str: str | None = (
                    ":".join(f"{b:02X}" for b in mac_raw[:6]) if len(mac_raw) >= 6 else None
                )
            except Exception:
                mac_str = None
            try:
                ffe0_raw = self._transport.read_char(CHAR_OTA_IMAGE_VERSIONS)
                versions_hex: str | None = ffe0_raw.hex()
            except Exception:
                versions_hex = None
        else:
            if not dry_run:
                raise DFUTransportError(
                    "live DFU upload (dry_run=False) requires a DFUTransport instance"
                )
            fff3_raw = DEFAULT_DRY_RUN_FFF3
            bat_raw = DEFAULT_DRY_RUN_BATTERY
            fff1_raw = DEFAULT_DRY_RUN_FFF1
            mac_str = None
            versions_hex = None

        ota_proto = parse_ota_protocol_type(fff3_raw)
        battery_pct = parse_battery_level(bat_raw)
        dev_info = parse_fff1_device_info(fff1_raw)

        # 3. Hard anti-brick hardware checks
        if dev_info.ic_type != ALLOWED_IC_TYPE:
            raise WrongICTypeError(
                f"connected watch reports ic_type=0x{dev_info.ic_type:02x}; "
                f"refusing DFU (only ic_type=0x{ALLOWED_IC_TYPE:02x} allowed)"
            )
        if battery_pct < self._min_battery_percent:
            raise LowBatteryError(
                f"watch battery {battery_pct}% is below minimum safe threshold "
                f"{self._min_battery_percent}%; charge watch before DFU"
            )
        if dev_info.max_buffer_size <= CTRL_HEADER_SIZE or dev_info.max_buffer_size > 4096:
            raise DFUProtocolError(
                f"unexpected max_buffer_size={dev_info.max_buffer_size} from d0ff/fff1"
            )
        if dev_info.aes_enabled and aes_key is None:
            raise MissingOTAKeyError(
                "watch d0ff/fff1 reports AES enabled (ota_mode bit 1 set), "
                "but aes_key=None was supplied"
            )

        return PreFlightReport(
            ic_type=dev_info.ic_type,
            battery_percent=battery_pct,
            ota_protocol_type=ota_proto,
            device_info=dev_info,
            mac_address=mac_str,
            image_versions_hex=versions_hex,
            package_audit=audit,
            passed=True,
        )

    # -- Main upload entry point (dry_run=True by default) -------------------

    def upload(
        self,
        package: bytes,
        *,
        dry_run: bool = True,
        confirm_image_id: int | None = None,
        aes_key: bytes | None = REALTEK_SDK_DEFAULT_OTA_KEY,
        strict_watchface_container: bool = True,
        on_progress: Callable[[UploadProgress], None] | None = None,
    ) -> UploadResult:
        """Plan (``dry_run=True``) or execute (``dry_run=False``) the 17-step DFU flow.

        Safety contract:
        * Default is ``dry_run=True`` (performs **zero BLE writes**).
        * Setting ``dry_run=False`` additionally requires
          ``confirm_image_id=0x2799`` and a connected :class:`DFUTransport`.
        """
        if not isinstance(dry_run, bool):
            raise UnsafeImageError(f"dry_run must be a bool, got {dry_run!r}")

        # Freeze input bytes once to prevent TOCTOU mutation of bytearray inputs.
        package = bytes(package)

        if not dry_run:
            if (
                isinstance(confirm_image_id, bool)
                or confirm_image_id != ALLOWED_IMAGE_ID
            ):
                raise UnsafeImageError(
                    f"live DFU write blocked: dry_run=False requires explicit "
                    f"confirm_image_id=0x{ALLOWED_IMAGE_ID:04x} (got {confirm_image_id!r})"
                )
            if self._transport is None:
                raise DFUTransportError(
                    "live DFU upload (dry_run=False) requires a DFUTransport instance"
                )

        # Pre-flight validation (read-only even if transport is present)
        preflight = self.run_preflight(
            package,
            aes_key=aes_key,
            strict_watchface_container=strict_watchface_container,
            dry_run=dry_run,
        )
        dev_info = preflight.device_info
        encrypt = dev_info.aes_enabled

        # Build exact encrypted Start DFU header + chunked buffers
        start_dfu_block, chunks = chunk_for_dfu(
            package,
            aes_key=aes_key,
            encrypt=encrypt,
            max_buffer_size=dev_info.max_buffer_size,
            att_chunk_size=ATT_DATA_CHUNK_SIZE,
            strict_watchface_container=strict_watchface_container,
        )

        # Double-check target image_id straight from decrypted/raw header before any write
        ctrl = ImgCtrlHeader.from_bytes(package[:CTRL_HEADER_SIZE])
        _enforce_image_id(ctrl.image_id, "pre-transfer header check")

        if dry_run:
            return self._execute_dry_run(
                preflight=preflight,
                start_dfu_block=start_dfu_block,
                chunks=chunks,
                total_size=len(package),
                on_progress=on_progress,
            )

        return self._execute_live(
            preflight=preflight,
            start_dfu_block=start_dfu_block,
            chunks=chunks,
            total_size=len(package),
            on_progress=on_progress,
        )

    # -- Captured wire-stream replay planner (dry_run ONLY) ------------------

    def plan_captured_stream(
        self,
        encrypted_start_dfu_header: bytes,
        encrypted_data_stream: bytes,
        *,
        aes_key: bytes | None = REALTEK_SDK_DEFAULT_OTA_KEY,
        max_buffer_size: int = MAX_BUFFER_SIZE,
        att_chunk_size: int = ATT_DATA_CHUNK_SIZE,
        on_progress: Callable[[UploadProgress], None] | None = None,
    ) -> UploadResult:
        """Verify and dry-run plan a captured encrypted DFU stream (zero BLE writes).

        Decrypts the captured stream (e.g. ``/tmp/wearpro_btsnoop/captured_watchface_2799.bin``)
        with ``aes_key``, validates ``ic_type == 0x09`` and ``image_id == 0x2799``,
        confirms bit-for-bit wire equivalence, and returns the full 17-step
        dry-run :class:`UploadResult`.
        """
        plaintext_pkg = decrypt_captured_dfu_stream(
            encrypted_start_dfu_header,
            encrypted_data_stream,
            aes_key=aes_key,
            max_buffer_size=max_buffer_size,
            att_chunk_size=att_chunk_size,
        )
        result = self.upload(
            plaintext_pkg,
            dry_run=True,
            aes_key=aes_key,
            strict_watchface_container=True,
            on_progress=on_progress,
        )
        # Verify our re-encrypted wire bytes match the captured stream bit-for-bit!
        rebuilt_start, rebuilt_chunks = chunk_for_dfu(
            plaintext_pkg,
            aes_key=aes_key,
            encrypt=True,
            max_buffer_size=max_buffer_size,
            att_chunk_size=att_chunk_size,
            strict_watchface_container=True,
        )
        if rebuilt_start != bytes(encrypted_start_dfu_header):
            raise InvalidPackageError(
                "re-encrypted Start DFU header differs from captured 0x01 block"
            )
        rebuilt_stream = b"".join(c.wire_bytes for c in rebuilt_chunks)
        if rebuilt_stream != bytes(encrypted_data_stream):
            raise InvalidPackageError(
                "re-encrypted DFU stream differs from captured wire stream"
            )
        return result

    # -- Internal 17-step dry-run planner (ZERO BLE writes) ------------------

    def _execute_dry_run(
        self,
        *,
        preflight: PreFlightReport,
        start_dfu_block: bytes,
        chunks: list[DFUBufferChunk],
        total_size: int,
        on_progress: Callable[[UploadProgress], None] | None,
    ) -> UploadResult:
        dev = preflight.device_info
        steps: list[DFUPlanStep] = []
        transfer_log: list[TransferLogEntry] = []

        # Pre-OTA reboot into DFU (step 0 — planned only)
        steps.append(
            DFUPlanStep(
                step_number=0,
                name="Enter OTA Mode",
                char=CHAR_OTA_ENTER,
                op="write-without-response",
                payload_hex="01",
                executed=False,
                note="dry-run: zero BLE writes performed",
            )
        )
        steps.append(
            DFUPlanStep(
                step_number=1,
                name="Enable DFU Control Notify",
                char=CHAR_DFU_CONTROL,
                op="enable-notify",
                payload_hex="0100",
                executed=False,
            )
        )
        steps.append(
            DFUPlanStep(
                step_number=2,
                name="Negotiate ATT MTU",
                char="att",
                op="mtu-exchange",
                payload_hex=f"{DEFAULT_TARGET_MTU:04x}",
                executed=False,
            )
        )
        steps.append(
            DFUPlanStep(
                step_number=3,
                name="Enable Buffer Check Mode",
                char=CHAR_DFU_CONTROL,
                op="write-request",
                payload_hex=f"{DFU_OP_ENABLE_BUFFER_CHECK:02x}",
                executed=False,
            )
        )
        steps.append(
            DFUPlanStep(
                step_number=4,
                name="Expect ACK 0x09",
                char=CHAR_DFU_CONTROL,
                op="notify-expect",
                payload_hex=(
                    bytes([DFU_OP_NOTIFY, DFU_OP_ENABLE_BUFFER_CHECK, DFU_STATUS_OK])
                    + struct.pack("<HH", dev.max_buffer_size, DEFAULT_TARGET_MTU)
                ).hex(),
                executed=False,
            )
        )
        conn_cmd = build_conn_params_cmd()
        steps.append(
            DFUPlanStep(
                step_number=5,
                name="Update Conn Params",
                char=CHAR_DFU_CONTROL,
                op="write-request",
                payload_hex=conn_cmd.hex(),
                executed=False,
            )
        )
        steps.append(
            DFUPlanStep(
                step_number=6,
                name="Expect ACK 0x07",
                char=CHAR_DFU_CONTROL,
                op="notify-expect",
                payload_hex="100701",
                executed=False,
            )
        )
        info_cmd = build_report_target_info_cmd(ALLOWED_IMAGE_ID)
        steps.append(
            DFUPlanStep(
                step_number=7,
                name="Report Target Image Info",
                char=CHAR_DFU_CONTROL,
                op="write-request",
                payload_hex=info_cmd.hex(),
                executed=False,
            )
        )
        steps.append(
            DFUPlanStep(
                step_number=8,
                name="Expect ACK 0x06",
                char=CHAR_DFU_CONTROL,
                op="notify-expect",
                payload_hex="100601",
                executed=False,
            )
        )
        start_cmd = build_start_dfu_cmd(start_dfu_block)
        steps.append(
            DFUPlanStep(
                step_number=9,
                name="Start DFU",
                char=CHAR_DFU_CONTROL,
                op="write-request",
                payload_hex=start_cmd.hex(),
                executed=False,
            )
        )
        steps.append(
            DFUPlanStep(
                step_number=10,
                name="Expect ACK 0x01",
                char=CHAR_DFU_CONTROL,
                op="notify-expect",
                payload_hex="100101",
                executed=False,
            )
        )
        rx_cmd = build_receive_fw_cmd(ALLOWED_IMAGE_ID, CTRL_HEADER_SIZE)
        steps.append(
            DFUPlanStep(
                step_number=11,
                name="Receive FW Image",
                char=CHAR_DFU_CONTROL,
                op="write-request",
                payload_hex=rx_cmd.hex(),
                executed=False,
            )
        )

        total_packets = sum(len(c.packets) for c in chunks)
        steps.append(
            DFUPlanStep(
                step_number=12,
                name="Stream Image Data Buffers",
                char=CHAR_DFU_DATA,
                op="write-without-response",
                payload_hex="",
                executed=False,
                note=f"{len(chunks)} buffers / {total_packets} ATT packets ({total_size - CTRL_HEADER_SIZE}B)",
            )
        )

        for chunk in chunks:
            entry = TransferLogEntry(
                buffer_index=chunk.index,
                start_offset=chunk.start_offset,
                end_offset=chunk.end_offset,
                length=chunk.length,
                packet_count=len(chunk.packets),
                crc16=chunk.crc16,
                ack_status=DFU_STATUS_OK,
                ack_offset=chunk.end_offset,
                attempt=1,
                simulated=True,
            )
            transfer_log.append(entry)
            if on_progress is not None:
                on_progress(
                    UploadProgress(
                        step="buffer_check",
                        buffer_index=chunk.index,
                        total_buffers=len(chunks),
                        bytes_transferred=chunk.end_offset,
                        total_bytes=total_size,
                        crc16=chunk.crc16,
                        ack_status=DFU_STATUS_OK,
                        dry_run=True,
                    )
                )

        steps.append(
            DFUPlanStep(
                step_number=13,
                name="Buffer Check Commands",
                char=CHAR_DFU_CONTROL,
                op="write-request",
                payload_hex=chunks[-1].buffer_check_cmd.hex() if chunks else "",
                executed=False,
                note=f"{len(chunks)} buffer checks (first={chunks[0].buffer_check_cmd.hex()}, last={chunks[-1].buffer_check_cmd.hex()})",
            )
        )
        steps.append(
            DFUPlanStep(
                step_number=14,
                name="Expect Buffer Check ACKs",
                char=CHAR_DFU_CONTROL,
                op="notify-expect",
                payload_hex=(
                    bytes([DFU_OP_NOTIFY, DFU_OP_BUFFER_CHECK, DFU_STATUS_OK])
                    + struct.pack("<I", total_size)
                ).hex(),
                executed=False,
            )
        )
        val_cmd = build_validate_fw_cmd(ALLOWED_IMAGE_ID)
        steps.append(
            DFUPlanStep(
                step_number=15,
                name="Validate FW Image",
                char=CHAR_DFU_CONTROL,
                op="write-request",
                payload_hex=val_cmd.hex(),
                executed=False,
            )
        )
        steps.append(
            DFUPlanStep(
                step_number=16,
                name="Expect ACK 0x03",
                char=CHAR_DFU_CONTROL,
                op="notify-expect",
                payload_hex="100301",
                executed=False,
            )
        )
        act_cmd = build_activate_reset_cmd()
        steps.append(
            DFUPlanStep(
                step_number=17,
                name="Active Image & Reset",
                char=CHAR_DFU_CONTROL,
                op="write-request",
                payload_hex=act_cmd.hex(),
                executed=False,
                note="dry-run: NOT activated",
            )
        )

        return UploadResult(
            dry_run=True,
            image_id=ALLOWED_IMAGE_ID,
            ic_type=preflight.ic_type,
            total_size=total_size,
            buffer_count=len(chunks),
            packet_count=total_packets,
            ble_writes_performed=0,
            activated=False,
            preflight=preflight,
            start_dfu_block=start_dfu_block,
            steps=tuple(steps),
            transfer_log=tuple(transfer_log),
        )

    # -- Internal 17-step live DFU executor ----------------------------------

    def _execute_live(
        self,
        *,
        preflight: PreFlightReport,
        start_dfu_block: bytes,
        chunks: list[DFUBufferChunk],
        total_size: int,
        on_progress: Callable[[UploadProgress], None] | None,
    ) -> UploadResult:
        transport = self._transport
        assert transport is not None  # guarded in upload()

        steps: list[DFUPlanStep] = []
        transfer_log: list[TransferLogEntry] = []
        writes = 0
        notify_installed = False

        def _ctrl_write_and_expect(
            step_write: int,
            step_ack: int,
            name: str,
            cmd: bytes,
            opcode: int,
        ) -> tuple[int, bytes]:
            nonlocal writes
            transport.write_char(CHAR_DFU_CONTROL, cmd, with_response=True)
            writes += 1
            steps.append(
                DFUPlanStep(
                    step_number=step_write,
                    name=name,
                    char=CHAR_DFU_CONTROL,
                    op="write-request",
                    payload_hex=cmd.hex(),
                    executed=True,
                )
            )
            rsp = transport.wait_for_notify(CHAR_DFU_CONTROL, timeout_s=self._notify_timeout_s)
            status, body = parse_dfu_notification(rsp, opcode)
            steps.append(
                DFUPlanStep(
                    step_number=step_ack,
                    name=f"ACK 0x{opcode:02x}",
                    char=CHAR_DFU_CONTROL,
                    op="notify",
                    payload_hex=rsp.hex(),
                    executed=True,
                    note=_DFU_STATUS_NAMES.get(status, f"0x{status:02x}"),
                )
            )
            return status, body

        try:
            # Section 5.1 Step 6: Enter OTA Mode (write 0x01 to d0ff/ffd1)
            transport.write_char(CHAR_OTA_ENTER, b"\x01", with_response=False)
            writes += 1
            steps.append(
                DFUPlanStep(
                    step_number=0,
                    name="Enter OTA Mode",
                    char=CHAR_OTA_ENTER,
                    op="write-without-response",
                    payload_hex="01",
                    executed=True,
                )
            )
            transport.wait_for_dfu_reconnect(timeout_s=self._reconnect_timeout_s)

            # Step 1: Enable notifications on 6487
            transport.start_notify(CHAR_DFU_CONTROL, lambda _payload: None)
            notify_installed = True
            steps.append(
                DFUPlanStep(
                    step_number=1,
                    name="Enable DFU Control Notify",
                    char=CHAR_DFU_CONTROL,
                    op="enable-notify",
                    payload_hex="0100",
                    executed=True,
                )
            )

            # Step 2: Negotiate ATT MTU
            eff_mtu = transport.negotiate_mtu(DEFAULT_TARGET_MTU)
            min_required_mtu = ATT_DATA_CHUNK_SIZE + 3
            if eff_mtu < min_required_mtu:
                raise DFUProtocolError(
                    f"negotiated ATT MTU {eff_mtu} too small for {ATT_DATA_CHUNK_SIZE}B "
                    f"DFU data chunks (need >= {min_required_mtu})"
                )
            steps.append(
                DFUPlanStep(
                    step_number=2,
                    name="Negotiate ATT MTU",
                    char="att",
                    op="mtu-exchange",
                    payload_hex=f"{eff_mtu:04x}",
                    executed=True,
                )
            )

            # Steps 3–4: Enable Buffer Check Mode (0x09)
            status, body = _ctrl_write_and_expect(
                3, 4, "Enable Buffer Check Mode", bytes([DFU_OP_ENABLE_BUFFER_CHECK]), DFU_OP_ENABLE_BUFFER_CHECK
            )
            if status != DFU_STATUS_OK:
                raise DFUProtocolError(f"DFU cmd 0x09 failed with status 0x{status:02x}")
            if len(body) >= 4:
                ack_buf, _ack_mtu = struct.unpack_from("<HH", body, 0)
                if ack_buf != preflight.device_info.max_buffer_size:
                    raise DFUProtocolError(
                        f"DFU 0x09 max_buf mismatch: got {ack_buf}, "
                        f"expected {preflight.device_info.max_buffer_size}"
                    )

            # Steps 5–6: Update Conn Params (0x07)
            status, _ = _ctrl_write_and_expect(
                5, 6, "Update Conn Params", build_conn_params_cmd(), DFU_OP_CONN_PARAMS
            )
            if status != DFU_STATUS_OK:
                raise DFUProtocolError(f"DFU cmd 0x07 failed with status 0x{status:02x}")

            # Steps 7–8: Report Target Image Info (0x06 99 27)
            status, body = _ctrl_write_and_expect(
                7,
                8,
                "Report Target Image Info",
                build_report_target_info_cmd(ALLOWED_IMAGE_ID),
                DFU_OP_REPORT_TARGET_INFO,
            )
            if status != DFU_STATUS_OK:
                raise DFUProtocolError(f"DFU cmd 0x06 failed with status 0x{status:02x}")
            if len(body) >= 8:
                _orig_ver, resume_offset = struct.unpack_from("<II", body, 0)
                if resume_offset != 0:
                    raise DFUProtocolError(
                        f"unexpected non-zero DFU resume offset 0x{resume_offset:x} from cmd 0x06"
                    )

            # Steps 9–10: Start DFU (0x01 + 16B header block)
            status, _ = _ctrl_write_and_expect(
                9, 10, "Start DFU", build_start_dfu_cmd(start_dfu_block), DFU_OP_START
            )
            if status != DFU_STATUS_OK:
                raise DFUProtocolError(f"DFU cmd 0x01 failed with status 0x{status:02x}")

            # Step 11: Receive FW Image (0x02 99 27 0c 00 00 00)
            rx_cmd = build_receive_fw_cmd(ALLOWED_IMAGE_ID, CTRL_HEADER_SIZE)
            transport.write_char(CHAR_DFU_CONTROL, rx_cmd, with_response=True)
            writes += 1
            steps.append(
                DFUPlanStep(
                    step_number=11,
                    name="Receive FW Image",
                    char=CHAR_DFU_CONTROL,
                    op="write-request",
                    payload_hex=rx_cmd.hex(),
                    executed=True,
                )
            )

            # Steps 12–14: Stream buffers on 6387 and verify each with 0x0a on 6487
            total_packets = 0
            for chunk in chunks:
                acked = False
                for attempt in range(1, self._max_buffer_retries + 1):
                    for pkt in chunk.packets:
                        transport.write_char(CHAR_DFU_DATA, pkt, with_response=False)
                        writes += 1
                        total_packets += 1

                    transport.write_char(
                        CHAR_DFU_CONTROL, chunk.buffer_check_cmd, with_response=True
                    )
                    writes += 1
                    rsp = transport.wait_for_notify(
                        CHAR_DFU_CONTROL, timeout_s=self._notify_timeout_s
                    )
                    b_status, b_body = parse_dfu_notification(rsp, DFU_OP_BUFFER_CHECK)
                    cum_offset = (
                        struct.unpack_from("<I", b_body, 0)[0]
                        if len(b_body) >= 4
                        else -1
                    )
                    transfer_log.append(
                        TransferLogEntry(
                            buffer_index=chunk.index,
                            start_offset=chunk.start_offset,
                            end_offset=chunk.end_offset,
                            length=chunk.length,
                            packet_count=len(chunk.packets),
                            crc16=chunk.crc16,
                            ack_status=b_status,
                            ack_offset=cum_offset,
                            attempt=attempt,
                            simulated=False,
                        )
                    )
                    if on_progress is not None:
                        on_progress(
                            UploadProgress(
                                step="buffer_check",
                                buffer_index=chunk.index,
                                total_buffers=len(chunks),
                                bytes_transferred=cum_offset if b_status == DFU_STATUS_OK else chunk.start_offset,
                                total_bytes=total_size,
                                crc16=chunk.crc16,
                                ack_status=b_status,
                                dry_run=False,
                            )
                        )
                    if b_status == DFU_STATUS_OK:
                        if cum_offset != chunk.end_offset:
                            raise DFUProtocolError(
                                f"buffer {chunk.index} ACK offset mismatch: "
                                f"watch reported 0x{cum_offset:x}, expected 0x{chunk.end_offset:x}"
                            )
                        acked = True
                        break
                    if b_status not in (DFU_STATUS_CRC_ERROR, DFU_STATUS_LENGTH_ERROR):
                        raise DFUProtocolError(
                            f"buffer {chunk.index} rejected with non-retryable "
                            f"status 0x{b_status:02x}"
                        )
                if not acked:
                    raise DFUProtocolError(
                        f"buffer {chunk.index} failed after {self._max_buffer_retries} attempts; "
                        "aborting before 0x03/0x04"
                    )

            steps.append(
                DFUPlanStep(
                    step_number=12,
                    name="Stream Image Data Buffers",
                    char=CHAR_DFU_DATA,
                    op="write-without-response",
                    payload_hex="",
                    executed=True,
                    note=f"{len(chunks)} buffers / {total_packets} ATT packets",
                )
            )
            steps.append(
                DFUPlanStep(
                    step_number=13,
                    name="Buffer Check Commands",
                    char=CHAR_DFU_CONTROL,
                    op="write-request",
                    payload_hex=chunks[-1].buffer_check_cmd.hex() if chunks else "",
                    executed=True,
                )
            )
            steps.append(
                DFUPlanStep(
                    step_number=14,
                    name="Buffer Check ACKs",
                    char=CHAR_DFU_CONTROL,
                    op="notify",
                    payload_hex=(
                        bytes([DFU_OP_NOTIFY, DFU_OP_BUFFER_CHECK, DFU_STATUS_OK])
                        + struct.pack("<I", total_size)
                    ).hex(),
                    executed=True,
                )
            )

            # Steps 15–16: Validate FW Image (0x03 99 27) — MANDATORY GATE BEFORE 0x04!
            val_status, _ = _ctrl_write_and_expect(
                15,
                16,
                "Validate FW Image",
                build_validate_fw_cmd(ALLOWED_IMAGE_ID),
                DFU_OP_VALIDATE,
            )
            if val_status != DFU_STATUS_OK:
                raise DFUValidationError(
                    f"DFU cmd 0x03 validation failed with status 0x{val_status:02x}; "
                    "refusing to send cmd 0x04 (Active Image & Reset)"
                )

            # Step 17: Active Image & Reset (0x04) — ONLY after 0x03 returned 0x01!
            # Realtek RTL8762D immediately resets on receiving 0x04 before
            # sending an ATT Write Response (verified in btsnoop_hci.log and
            # live BlueZ tests, where BlueZ may raise ATT error 0x0e / disconnect).
            act_cmd = build_activate_reset_cmd()
            act_note = ""
            try:
                transport.write_char(CHAR_DFU_CONTROL, act_cmd, with_response=True)
            except Exception as exc:
                act_note = f"device reset immediately on 0x04 ({exc})"
            writes += 1
            steps.append(
                DFUPlanStep(
                    step_number=17,
                    name="Active Image & Reset",
                    char=CHAR_DFU_CONTROL,
                    op="write-request",
                    payload_hex=act_cmd.hex(),
                    executed=True,
                    note=act_note,
                )
            )
            if on_progress is not None:
                on_progress(
                    UploadProgress(
                        step="activated",
                        buffer_index=None,
                        total_buffers=len(chunks),
                        bytes_transferred=total_size,
                        total_bytes=total_size,
                        ack_status=DFU_STATUS_OK,
                        dry_run=False,
                    )
                )

            return UploadResult(
                dry_run=False,
                image_id=ALLOWED_IMAGE_ID,
                ic_type=preflight.ic_type,
                total_size=total_size,
                buffer_count=len(chunks),
                packet_count=total_packets,
                ble_writes_performed=writes,
                activated=True,
                preflight=preflight,
                start_dfu_block=start_dfu_block,
                steps=tuple(steps),
                transfer_log=tuple(transfer_log),
            )
        finally:
            if notify_installed:
                try:
                    transport.stop_notify(CHAR_DFU_CONTROL)
                except Exception:
                    pass

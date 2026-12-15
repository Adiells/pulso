"""WearPro ``c1a1`` / ``c1a2`` BLE wire protocol for the ``c63C2`` smartwatch.

Implements the ``0x55 0x20`` (TX) / ``0x55 0x30`` (RX) command framing and
CRC-8 verified against 137/137 captured Android WearPro frames in
``docs/protocol_findings.md``.

Frame layout::

    Offset  Size  Endian  Field
    0       1     -       magic      : 0x55
    1       1     -       direction  : 0x20 (TX) or 0x30 (RX)
    2..3    2     BE      l2_len     : 5 + len(value)
    4..5    2     BE      checksum   : 0x00, crc8_wearpro(frame[8:])
    6..7    2     BE      seq        : uint16 sequence counter
    8       1     -       group      : command group byte
    9       1     -       reserved   : 0x00
    10      1     -       subcmd     : subcommand byte
    11..12  2     BE      val_len    : len(value)
    13..    N     -       value      : command payload bytes
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

__all__ = [
    "FRAME_MAGIC",
    "DIR_TX",
    "DIR_RX",
    "L1_HEADER_SIZE",
    "L2_HEADER_SIZE",
    "MIN_FRAME_SIZE",
    "ATT_PAYLOAD_MTU",
    "DEFAULT_NOTIFY_APP_TYPE",
    "DEFAULT_NOTIFY_MAX_CHARS",
    "CMD_HANDSHAKE",
    "CMD_HANDSHAKE_RESP",
    "CMD_TIME_SYNC",
    "CMD_BATTERY",
    "CMD_FIND_WATCH",
    "CMD_NOTIFICATION",
    "WearProFrame",
    "SequenceGenerator",
    "crc8_wearpro",
    "encode_frame",
    "decode_frame",
    "build_handshake",
    "build_time_sync",
    "build_battery_query",
    "build_find_watch",
    "build_notification",
    "build_immediate_alert",
    "parse_battery_response",
    "parse_handshake_response",
]

FRAME_MAGIC = 0x55
DIR_TX = 0x20
DIR_RX = 0x30

L1_HEADER_SIZE = 8
L2_HEADER_SIZE = 5
MIN_FRAME_SIZE = L1_HEADER_SIZE + L2_HEADER_SIZE  # 13 bytes

#: Single-packet ATT write payload capacity on c63C2 (ATT MTU 247 - 3 header bytes).
ATT_PAYLOAD_MTU = 244

#: Neutral/generic notification app type selected by live icon test on hardware
#: (0x07 was WhatsApp in the Android capture; 0x02 renders a clean message icon).
DEFAULT_NOTIFY_APP_TYPE = 0x02
#: Default maximum character length matching WearPro capture truncation.
DEFAULT_NOTIFY_MAX_CHARS = 67

CMD_HANDSHAKE = (0x01, 0x12)
CMD_HANDSHAKE_RESP = (0x01, 0x13)
CMD_TIME_SYNC = (0x02, 0x20)
CMD_BATTERY = (0x04, 0x40)
CMD_FIND_WATCH = (0x05, 0x50)
CMD_NOTIFICATION = (0x06, 0x60)

_VALID_DIRECTIONS = (DIR_TX, DIR_RX)
_MAX_VALUE_LEN = 0xFFFF - L2_HEADER_SIZE
_NOTIFY_OVERHEAD_BYTES = MIN_FRAME_SIZE + 1  # L1(8) + L2(5) + app_type(1) = 14


def _validate_uint(name: str, value: int, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if not (minimum <= value <= maximum):
        raise ValueError(f"{name} must be in {minimum}..{maximum}, got {value}")
    return value


def crc8_wearpro(data: bytes) -> int:
    """Compute WearPro CRC-8 over L2 payload bytes.

    Parameters: polynomial ``0x1D`` (reflected ``0xB8``), ``init=0xFF``,
    ``xorout=0x00``.
    """
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xB8 if (crc & 1) else (crc >> 1)
    return crc & 0xFF


@dataclass(frozen=True, slots=True)
class WearProFrame:
    """Decoded WearPro ``c1a1`` / ``c1a2`` protocol frame."""

    direction: int
    seq: int
    group: int
    subcmd: int
    value: bytes
    crc: int

    @property
    def is_tx(self) -> bool:
        return self.direction == DIR_TX

    @property
    def is_rx(self) -> bool:
        return self.direction == DIR_RX

    @property
    def cmd(self) -> tuple[int, int]:
        return (self.group, self.subcmd)


class SequenceGenerator:
    """Monotonic ``uint16`` sequence counter wrapping ``1..65535``."""

    def __init__(self, start: int = 1) -> None:
        self._next = _validate_uint("start", start, 1, 0xFFFF)

    @property
    def current(self) -> int:
        """Return the next value that will be emitted without advancing."""
        return self._next

    def next(self) -> int:
        """Return the next sequence number and advance with 1..65535 wrap."""
        value = self._next
        self._next = 1 if value >= 0xFFFF else value + 1
        return value

    def __call__(self) -> int:
        return self.next()

    def __iter__(self) -> SequenceGenerator:
        return self

    def __next__(self) -> int:
        return self.next()


def encode_frame(
    group: int,
    subcmd: int,
    value: bytes = b"",
    *,
    seq: int = 1,
    direction: int = DIR_TX,
) -> bytes:
    """Encode a WearPro L1+L2 command frame with CRC-8."""
    grp = _validate_uint("group", group, 0, 0xFF)
    sub = _validate_uint("subcmd", subcmd, 0, 0xFF)
    seq_id = _validate_uint("seq", seq, 0, 0xFFFF)
    if isinstance(direction, bool) or direction not in _VALID_DIRECTIONS:
        raise ValueError(
            f"direction must be 0x{DIR_TX:02x} (TX) or 0x{DIR_RX:02x} (RX), got {direction!r}"
        )

    payload = bytes(value)
    if len(payload) > _MAX_VALUE_LEN:
        raise ValueError(
            f"value length {len(payload)} exceeds maximum {_MAX_VALUE_LEN}"
        )

    l2 = (
        bytes((grp, 0x00, sub))
        + len(payload).to_bytes(2, "big")
        + payload
    )
    crc = crc8_wearpro(l2)
    l1 = (
        bytes((FRAME_MAGIC, direction))
        + len(l2).to_bytes(2, "big")
        + bytes((0x00, crc))
        + seq_id.to_bytes(2, "big")
    )
    return l1 + l2


def decode_frame(raw: bytes) -> WearProFrame:
    """Decode and validate a WearPro ``0x55 0x20`` / ``0x55 0x30`` frame.

    Validates magic byte, direction, L1/L2 lengths, checksum high byte, and
    CRC-8 over the L2 payload. Raises :class:`ValueError` on any violation.
    """
    data = bytes(raw)
    if len(data) < MIN_FRAME_SIZE:
        raise ValueError(
            f"Frame too short: got {len(data)} bytes, minimum is {MIN_FRAME_SIZE}"
        )

    magic = data[0]
    if magic != FRAME_MAGIC:
        raise ValueError(
            f"Invalid magic byte: 0x{magic:02x} (expected 0x{FRAME_MAGIC:02x})"
        )

    direction = data[1]
    if direction not in _VALID_DIRECTIONS:
        raise ValueError(
            f"Invalid direction byte: 0x{direction:02x} "
            f"(expected 0x{DIR_TX:02x} or 0x{DIR_RX:02x})"
        )

    l2_len = int.from_bytes(data[2:4], "big")
    if l2_len < L2_HEADER_SIZE:
        raise ValueError(
            f"Invalid L2 length {l2_len}: minimum is {L2_HEADER_SIZE}"
        )
    expected_total = L1_HEADER_SIZE + l2_len
    if len(data) != expected_total:
        raise ValueError(
            f"Frame length mismatch: header declares {expected_total} bytes, "
            f"got {len(data)}"
        )

    if data[4] != 0x00:
        raise ValueError(
            f"Invalid checksum high byte: 0x{data[4]:02x} (expected 0x00)"
        )
    crc_rx = data[5]
    seq = int.from_bytes(data[6:8], "big")

    l2 = data[L1_HEADER_SIZE:]
    crc_calc = crc8_wearpro(l2)
    if crc_rx != crc_calc:
        raise ValueError(
            f"CRC-8 mismatch: received 0x{crc_rx:02x}, calculated 0x{crc_calc:02x}"
        )

    group = l2[0]
    subcmd = l2[2]
    val_len = int.from_bytes(l2[3:5], "big")
    value = l2[L2_HEADER_SIZE:]
    if len(value) != val_len:
        raise ValueError(
            f"Value length mismatch: header declares {val_len} bytes, "
            f"got {len(value)}"
        )

    return WearProFrame(
        direction=direction,
        seq=seq,
        group=group,
        subcmd=subcmd,
        value=value,
        crc=crc_rx,
    )


# ---------------------------------------------------------------------------
# High-level command builders
# ---------------------------------------------------------------------------


def build_handshake(*, seq: int = 1) -> bytes:
    """Build handshake / firmware info request (``01/12``, empty value)."""
    return encode_frame(0x01, 0x12, b"", seq=seq)


def build_time_sync(
    dt: datetime | None = None,
    *,
    is_24h: bool = True,
    tz_quarter_hours: int | None = None,
    seq: int = 1,
) -> bytes:
    """Build time sync command (``02/20``, 10-byte payload).

    Payload layout::

        <YY> <MM> <DD> <HH> <mm> <SS> <fmt> <tz_sign> <tz_h> <tz_m>

    Where ``YY = year - 2000``, ``fmt = 0x00`` (24h) / ``0x01`` (12h), and
    ``tz_sign = 0x00`` (UTC+) / ``0x01`` (UTC-). When ``tz_quarter_hours`` is
    provided, it overrides the timezone offset extracted from ``dt`` (in units
    of 15 minutes, e.g. ``-12`` for UTC-03:00).
    """
    if tz_quarter_hours is not None:
        qh = _validate_uint("tz_quarter_hours", tz_quarter_hours, -96, 96)
        now = dt if dt is not None else datetime.now().astimezone()
        total_minutes = qh * 15
    else:
        now = dt if dt is not None else datetime.now().astimezone()
        if now.tzinfo is None:
            now = now.astimezone()
        offset = now.utcoffset() or timedelta(0)
        total_minutes = int(round(offset.total_seconds() / 60.0))

    if not (2000 <= now.year <= 2255):
        raise ValueError(f"Year {now.year} out of supported range 2000..2255")

    tz_sign = 0x01 if total_minutes < 0 else 0x00
    tz_h, tz_m = divmod(abs(total_minutes), 60)
    fmt = 0x00 if is_24h else 0x01

    payload = bytes(
        (
            now.year - 2000,
            now.month,
            now.day,
            now.hour,
            now.minute,
            now.second,
            fmt,
            tz_sign,
            tz_h,
            tz_m,
        )
    )
    return encode_frame(0x02, 0x20, payload, seq=seq)


def build_battery_query(*, seq: int = 1) -> bytes:
    """Build battery status query (``04/40``, empty value)."""
    return encode_frame(0x04, 0x40, b"", seq=seq)


def build_find_watch(enabled: bool = True, *, seq: int = 1) -> bytes:
    """Build Find Watch command (``05/50``, 1-byte ``0x01``/``0x00``)."""
    payload = bytes((0x01 if enabled else 0x00,))
    return encode_frame(0x05, 0x50, payload, seq=seq)


def _truncate_notification_text(
    text: str, max_chars: int, max_utf16_bytes: int
) -> str:
    """Truncate ``text`` cleanly on code-point boundaries with ``"..."``."""
    if len(text) <= max_chars and len(text.encode("utf-16le")) <= max_utf16_bytes:
        return text

    ellipsis = "..."
    ellipsis_bytes = len(ellipsis.encode("utf-16le"))  # 6 bytes

    if max_chars <= len(ellipsis) or max_utf16_bytes < ellipsis_bytes:
        out: list[str] = []
        used_bytes = 0
        for ch in text[:max_chars]:
            ch_len = len(ch.encode("utf-16le"))
            if used_bytes + ch_len > max_utf16_bytes:
                break
            out.append(ch)
            used_bytes += ch_len
        return "".join(out)

    char_budget = max_chars - len(ellipsis)
    byte_budget = max_utf16_bytes - ellipsis_bytes
    out = []
    used_bytes = 0
    for ch in text[:char_budget]:
        ch_len = len(ch.encode("utf-16le"))
        if used_bytes + ch_len > byte_budget:
            break
        out.append(ch)
        used_bytes += ch_len
    return "".join(out) + ellipsis


def build_notification(
    title: str,
    message: str,
    *,
    app_type: int = DEFAULT_NOTIFY_APP_TYPE,
    max_chars: int = DEFAULT_NOTIFY_MAX_CHARS,
    seq: int = 1,
) -> bytes:
    """Build push notification frame (``06/60``, ``<app_type:u8><utf16le>``).

    Formats ``f"{title}: {message}"`` when both are non-empty, otherwise uses
    whichever is present. Truncates cleanly with ``"..."`` to satisfy both
    ``max_chars`` and the single-packet 244-byte ATT payload MTU without
    splitting UTF-16 surrogate pairs.
    """
    app = _validate_uint("app_type", app_type, 0, 0xFF)
    limit = _validate_uint("max_chars", max_chars, 0, 0xFFFF)

    if title and message:
        text = f"{title}: {message}"
    else:
        text = title or message

    max_utf16_bytes = ATT_PAYLOAD_MTU - _NOTIFY_OVERHEAD_BYTES  # 230 bytes
    text = _truncate_notification_text(text, limit, max_utf16_bytes)
    payload = bytes((app,)) + text.encode("utf-16le")
    return encode_frame(0x06, 0x60, payload, seq=seq)


def build_immediate_alert(level: int = 2) -> bytes:
    """Build Bluetooth SIG Immediate Alert (``2a06``) payload (``0``, ``1``, or ``2``)."""
    lvl = _validate_uint("level", level, 0, 2)
    return bytes((lvl,))


# ---------------------------------------------------------------------------
# Response parsers
# ---------------------------------------------------------------------------


def parse_battery_response(frame: WearProFrame) -> tuple[int, bool]:
    """Parse a ``04/40`` battery response into ``(percent, charging)``."""
    if (frame.group, frame.subcmd) != CMD_BATTERY:
        raise ValueError(
            f"Expected battery response 04/40, got {frame.group:02x}/{frame.subcmd:02x}"
        )
    if len(frame.value) < 2:
        raise ValueError(
            f"Battery response too short: expected >= 2 bytes, got {len(frame.value)}"
        )
    percent = frame.value[0]
    if percent > 100:
        raise ValueError(f"Battery percentage out of range 0..100: {percent}")
    charging = bool(frame.value[1])
    return (percent, charging)


def parse_handshake_response(frame: WearProFrame) -> dict[str, Any]:
    """Parse a ``01/13`` handshake response into raw hex and decoded fields."""
    if (frame.group, frame.subcmd) != CMD_HANDSHAKE_RESP:
        raise ValueError(
            f"Expected handshake response 01/13, got {frame.group:02x}/{frame.subcmd:02x}"
        )
    if len(frame.value) < 7:
        raise ValueError(
            f"Handshake response too short: expected >= 7 bytes, got {len(frame.value)}"
        )

    fw_bytes = (frame.value[0], frame.value[1], frame.value[2])
    capability_flags = int.from_bytes(frame.value[3:5], "little")
    device_id = int.from_bytes(frame.value[5:7], "little")
    result: dict[str, Any] = {
        "raw_hex": frame.value.hex(),
        "firmware_version": f"{fw_bytes[0]}.{fw_bytes[1]}.{fw_bytes[2]}",
        "firmware_bytes": list(fw_bytes),
        "capability_flags": capability_flags,
        "device_id": device_id,
    }
    if len(frame.value) > 7:
        result["extra_hex"] = frame.value[7:].hex()
    return result

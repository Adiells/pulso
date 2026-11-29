#!/usr/bin/env python3
"""Dependency-free parser for Android Bluetooth HCI snoop logs.

The tool understands the RFC 1761 ``btsnoop`` container (the format written by
Android to ``btsnoop_hci.log``) and decodes the HCI ACL -> L2CAP -> ATT layers
needed to reverse-engineer the WearPro ``c63C2`` / RTL8762 GATT protocol.

Typical use::

    python3 tools/parse_btsnoop.py btsnoop_hci.log
    python3 tools/parse_btsnoop.py btsnoop_hci.log --handle 0x0025 --opcodes write,notify
    python3 tools/parse_btsnoop.py btsnoop_hci.log --summary
    python3 tools/parse_btsnoop.py btsnoop_hci.log --json

Nothing here talks to Bluetooth; it only reads a capture file.
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import uuid as uuidlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAGIC = b"btsnoop\0"
HEADER_SIZE = 16
RECORD_HEADER_SIZE = 24

#: RFC 1761 datalink types that carry HCI packets.
DATALINK_H1 = 1001
DATALINK_H4 = 1002

DATALINK_NAMES = {
    DATALINK_H1: "HCI H1 UART",
    DATALINK_H4: "HCI H4 UART",
}

HCI_COMMAND = 0x01
HCI_ACL_DATA = 0x02
HCI_SCO_DATA = 0x03
HCI_EVENT = 0x04
HCI_ISO_DATA = 0x05

L2CAP_CID_ATT = 0x0004

#: ATT opcodes understood by the decoder.
ATT_OPCODE_NAMES = {
    0x01: "Error Response",
    0x02: "MTU Request",
    0x03: "MTU Response",
    0x04: "Find Information Request",
    0x05: "Find Information Response",
    0x06: "Find By Type Value Request",
    0x07: "Find By Type Value Response",
    0x08: "Read By Type Request",
    0x09: "Read By Type Response",
    0x0A: "Read Request",
    0x0B: "Read Response",
    0x0C: "Read Blob Request",
    0x0D: "Read Blob Response",
    0x0E: "Read Multiple Request",
    0x0F: "Read Multiple Response",
    0x10: "Read By Group Type Request",
    0x11: "Read By Group Type Response",
    0x12: "Write Request",
    0x13: "Write Response",
    0x16: "Prepare Write Request",
    0x17: "Prepare Write Response",
    0x18: "Execute Write Request",
    0x19: "Execute Write Response",
    0x1B: "Handle Value Notification",
    0x1D: "Handle Value Indication",
    0x1E: "Handle Value Confirmation",
    0x52: "Write Command",
    0xD2: "Signed Write Command",
}

#: Opcode groups accepted by ``--opcodes``.
ATT_OPCODE_GROUPS: dict[str, set[int]] = {
    "write": {0x12, 0x52, 0xD2},
    "write_req": {0x12},
    "write_request": {0x12},
    "write_cmd": {0x52},
    "write_command": {0x52},
    "notify": {0x1B},
    "notification": {0x1B},
    "indicate": {0x1D},
    "indication": {0x1D},
    "read": {0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F},
    "discovery": {0x08, 0x09, 0x10, 0x11},
    "request": {
        0x02,
        0x04,
        0x06,
        0x08,
        0x0A,
        0x0C,
        0x0E,
        0x10,
        0x12,
        0x16,
        0x18,
        0x52,
        0xD2,
    },
    "response": {
        0x01,
        0x03,
        0x05,
        0x07,
        0x09,
        0x0B,
        0x0D,
        0x0F,
        0x11,
        0x13,
        0x17,
        0x19,
        0x1B,
        0x1D,
        0x1E,
    },
}

#: Names used when ``watchctl.config`` is unavailable (or for SIG attributes it
#: does not list).  The live config is merged on top of these at import time.
_FALLBACK_UUID_NAMES = {
    "2800": "Primary Service",
    "2801": "Secondary Service",
    "2802": "Include",
    "2803": "Characteristic Declaration",
    "2901": "Characteristic User Description",
    "2902": "Client Characteristic Configuration",
    "1802": "Immediate Alert",
    "180f": "Battery",
    "2a06": "Alert Level",
    "2a19": "Battery Level",
    "ff02": "DTS write",
    "ff03": "DTS notify",
    "ff04": "DTS read/write",
    "01ff": "WearPro DTS",
    "c1a0": "Fast transfer",
    "c1a1": "Fast transfer c1a1",
    "c1a2": "Fast transfer c1a2",
    "c1a3": "Fast transfer c1a3",
    "6387": "DFU control",
    "6487": "DFU data",
    "d0ff": "Realtek OTA",
    "fee7": "WeRun",
}


class BtsnoopError(ValueError):
    """Raised when a capture is not a valid, supported btsnoop file."""


# ---------------------------------------------------------------------------
# Known UUID / WearPro annotation
# ---------------------------------------------------------------------------


def _load_known_uuid_names() -> dict[str, str]:
    """Merge ``watchctl.config`` names with the built-in fallback table."""
    names = dict(_FALLBACK_UUID_NAMES)
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    try:
        from watchctl import config  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - config is optional at runtime
        config = None

    if config is not None:
        try:
            for service in config.WATCH_SERVICES:
                names[service.uuid.lower()] = service.name
                names[service.short.lower()] = service.name
                for characteristic in service.characteristics:
                    names[characteristic.uuid.lower()] = characteristic.name
                    names[characteristic.short.lower()] = characteristic.name
        except Exception:  # pragma: no cover - defensive against config drift
            pass
    return names


KNOWN_UUID_NAMES: dict[str, str] = _load_known_uuid_names()


def name_for_uuid(uuid: str | None) -> str | None:
    """Return the human name for a short or 128-bit UUID, if known."""
    if not uuid:
        return None
    key = uuid.strip().lower()
    name = KNOWN_UUID_NAMES.get(key)
    if name:
        return name
    if len(key) == 36:
        return KNOWN_UUID_NAMES.get(key[4:8])
    if len(key) == 8:
        return KNOWN_UUID_NAMES.get(key[4:8])
    return None


def display_uuid(uuid: str | None) -> str:
    """Shorten well-known/base 128-bit UUIDs to their 16-bit alias."""
    if not uuid:
        return ""
    key = uuid.lower()
    if len(key) == 36:
        short = key[4:8]
        if key.endswith("-0000-1000-8000-00805f9b34fb") or name_for_uuid(short):
            return short
    return key


def format_uuid_bytes(raw: bytes) -> str:
    """Format an ATT UUID value (2 or 16 little-endian bytes)."""
    if len(raw) == 2:
        return f"{int.from_bytes(raw, 'little'):04x}"
    if len(raw) == 16:
        return str(uuidlib.UUID(bytes_le=raw))
    return raw.hex()


# ---------------------------------------------------------------------------
# Container model
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BtsnoopHeader:
    """The 16-byte btsnoop file header."""

    version: int
    datalink_type: int

    @property
    def datalink_name(self) -> str:
        return DATALINK_NAMES.get(self.datalink_type, f"unknown ({self.datalink_type})")

    @property
    def is_h4(self) -> bool:
        return self.datalink_type == DATALINK_H4


@dataclass(frozen=True, slots=True)
class BtsnoopRecord:
    """One btsnoop record (24-byte header plus packet bytes)."""

    index: int
    orig_len: int
    incl_len: int
    flags: int
    drops: int
    timestamp_us: int
    data: bytes

    @property
    def is_received(self) -> bool:
        """``True`` for controller -> host (RX); ``False`` for host -> controller."""
        return bool(self.flags & 0x0001)

    @property
    def direction(self) -> str:
        return "RX" if self.is_received else "TX"

    @property
    def is_command_or_event(self) -> bool:
        """RFC 1761 flag bit 1 (used by the H1 datalink type)."""
        return bool(self.flags & 0x0002)

    def hci_packet_type(self, datalink_type: int) -> int | None:
        """Return the HCI packet type for this record, if it can be inferred."""
        if not self.data:
            return None
        if datalink_type == DATALINK_H4:
            return self.data[0]
        if datalink_type == DATALINK_H1:
            if self.is_command_or_event:
                return HCI_EVENT if self.is_received else HCI_COMMAND
            return HCI_ACL_DATA
        return None


@dataclass(slots=True)
class BtsnoopCapture:
    """A parsed btsnoop file: header plus raw records."""

    header: BtsnoopHeader
    records: list[BtsnoopRecord]

    def __len__(self) -> int:
        return len(self.records)


# ---------------------------------------------------------------------------
# Container parsing
# ---------------------------------------------------------------------------


def parse_header(data: bytes) -> BtsnoopHeader:
    """Validate and parse the 16-byte btsnoop file header."""
    if len(data) < HEADER_SIZE:
        raise BtsnoopError(
            f"file too short for a btsnoop header ({len(data)} bytes, need {HEADER_SIZE})"
        )
    if data[:8] != MAGIC:
        raise BtsnoopError("not a btsnoop capture (missing 'btsnoop\\0' magic)")
    version, datalink_type = struct.unpack(">II", data[8:HEADER_SIZE])
    if version != 1:
        raise BtsnoopError(f"unsupported btsnoop version {version} (expected 1)")
    if datalink_type not in (DATALINK_H1, DATALINK_H4):
        raise BtsnoopError(
            f"unsupported btsnoop datalink type {datalink_type} "
            f"(supported: {DATALINK_H1} HCI H1, {DATALINK_H4} HCI H4)"
        )
    return BtsnoopHeader(version=version, datalink_type=datalink_type)


def parse_records(data: bytes, header: BtsnoopHeader) -> list[BtsnoopRecord]:
    """Parse all records following the btsnoop header."""
    records: list[BtsnoopRecord] = []
    offset = HEADER_SIZE
    total = len(data)
    index = 0
    while offset < total:
        if total - offset < RECORD_HEADER_SIZE:
            raise BtsnoopError(
                f"truncated record header at byte {offset} "
                f"({total - offset} bytes left, need {RECORD_HEADER_SIZE})"
            )
        orig_len, incl_len, flags, drops, timestamp_us = struct.unpack(
            ">IIIIQ", data[offset : offset + RECORD_HEADER_SIZE]
        )
        offset += RECORD_HEADER_SIZE
        if incl_len > total - offset:
            raise BtsnoopError(
                f"truncated record {index}: included length {incl_len} "
                f"but only {total - offset} bytes remain"
            )
        payload = data[offset : offset + incl_len]
        offset += incl_len
        records.append(
            BtsnoopRecord(
                index=index,
                orig_len=orig_len,
                incl_len=incl_len,
                flags=flags,
                drops=drops,
                timestamp_us=timestamp_us,
                data=payload,
            )
        )
        index += 1
    return records


def parse_btsnoop(source: bytes | bytearray | memoryview | str | Path) -> BtsnoopCapture:
    """Parse a btsnoop capture from a path or from raw bytes."""
    if isinstance(source, (str, Path)):
        data = Path(source).read_bytes()
    else:
        data = bytes(source)
    header = parse_header(data)
    return BtsnoopCapture(header=header, records=parse_records(data, header))


# ---------------------------------------------------------------------------
# ATT model and decoder
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ServiceRange:
    """A GATT service range discovered with Read By Group Type."""

    start_handle: int
    end_handle: int
    uuid: str

    @property
    def uuid_name(self) -> str | None:
        return name_for_uuid(self.uuid)

    def as_dict(self) -> dict[str, object]:
        return {
            "start": f"0x{self.start_handle:04x}",
            "end": f"0x{self.end_handle:04x}",
            "start_value": self.start_handle,
            "end_value": self.end_handle,
            "uuid": self.uuid,
            "uuid_name": self.uuid_name,
        }


@dataclass(slots=True)
class AttFrame:
    """One decoded ATT PDU."""

    index: int
    record_index: int
    timestamp_us: int
    direction: str
    opcode: int
    opcode_name: str
    payload: bytes
    raw: bytes
    conn_handle: int
    handle: int | None = None
    uuid: str | None = None
    uuid_name: str | None = None
    rel_time_s: float = 0.0
    extra: dict[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "index": self.index,
            "record_index": self.record_index,
            "timestamp_us": self.timestamp_us,
            "rel_time_s": round(self.rel_time_s, 6),
            "direction": self.direction,
            "dir": self.direction,
            "att_op": self.opcode_name,
            "opcode": f"0x{self.opcode:02x}",
            "opcode_value": self.opcode,
            "handle": f"0x{self.handle:04x}" if self.handle is not None else None,
            "handle_value": self.handle,
            "uuid": self.uuid,
            "uuid_name": self.uuid_name,
            "len": len(self.payload),
            "hex_payload": self.payload.hex(),
            "ascii": ascii_preview(self.payload),
            "conn_handle": f"0x{self.conn_handle:04x}",
            "raw_hex": self.raw.hex(),
        }
        if self.extra:
            result["extra"] = dict(self.extra)
        return result


@dataclass(slots=True)
class DecodeResult:
    """ATT frames plus the handle/UUID map learned during the capture."""

    frames: list[AttFrame]
    handle_uuids: dict[int, str]
    services: list[ServiceRange]
    total_records: int
    acl_records: int

    def handle_name(self, handle: int | None) -> str | None:
        if handle is None:
            return None
        return name_for_uuid(self.handle_uuids.get(handle))

    def handle_map_dict(self) -> dict[str, dict[str, object]]:
        return {
            f"0x{handle:04x}": {
                "uuid": uuid,
                "uuid_name": name_for_uuid(uuid),
            }
            for handle, uuid in sorted(self.handle_uuids.items())
        }


@dataclass(slots=True)
class _PendingRequest:
    opcode: int
    uuid: str | None = None
    handle: int | None = None


class AttDecoder:
    """Incrementally turn HCI ACL records into ATT frames."""

    def __init__(self) -> None:
        self.frames: list[AttFrame] = []
        self.handle_uuids: dict[int, str] = {}
        self.services: list[ServiceRange] = []
        self._acl_buffers: dict[tuple[str, int], bytearray] = {}
        self._pending: dict[str, list[_PendingRequest]] = {"TX": [], "RX": []}

    # -- pending request bookkeeping -------------------------------------

    def _push_pending(
        self,
        direction: str,
        opcode: int,
        *,
        uuid: str | None = None,
        handle: int | None = None,
    ) -> None:
        self._pending[direction].append(
            _PendingRequest(opcode=opcode, uuid=uuid, handle=handle)
        )

    def _pop_pending(
        self, direction: str, expected: set[int]
    ) -> _PendingRequest | None:
        other = "RX" if direction == "TX" else "TX"
        for candidate in (direction, other):
            queue = self._pending[candidate]
            for position, request in enumerate(queue):
                if request.opcode in expected:
                    return queue.pop(position)
        return None

    # -- ACL / L2CAP reassembly ------------------------------------------

    def feed(self, record: BtsnoopRecord, header: BtsnoopHeader) -> bool:
        """Feed one btsnoop record; return ``True`` if it carried ACL data."""
        if record.hci_packet_type(header.datalink_type) != HCI_ACL_DATA:
            return False

        data = record.data
        if header.is_h4:
            data = data[1:]
        if len(data) < 4:
            return True

        handle_flags = int.from_bytes(data[0:2], "little")
        conn_handle = handle_flags & 0x0FFF
        packet_boundary = (handle_flags >> 12) & 0x03
        data_len = int.from_bytes(data[2:4], "little")
        fragment = data[4 : 4 + data_len]

        key = (record.direction, conn_handle)
        buffer = self._acl_buffers.get(key)
        if buffer is None:
            buffer = bytearray()
            self._acl_buffers[key] = buffer

        if packet_boundary == 0x01:
            # Continuation fragment of the previous L2CAP packet.
            buffer.extend(fragment)
        else:
            # First fragment (or a complete, non-fragmented packet): start over.
            buffer.clear()
            buffer.extend(fragment)

        while len(buffer) >= 4:
            l2cap_len = int.from_bytes(buffer[0:2], "little")
            cid = int.from_bytes(buffer[2:4], "little")
            total = 4 + l2cap_len
            if len(buffer) < total:
                break
            l2cap_payload = bytes(buffer[4:total])
            del buffer[:total]
            if cid == L2CAP_CID_ATT:
                self._decode_att(record, conn_handle, l2cap_payload)
        return True

    # -- ATT decoding -----------------------------------------------------

    def _decode_att(
        self, record: BtsnoopRecord, conn_handle: int, pdu: bytes
    ) -> None:
        if not pdu:
            return

        opcode = pdu[0]
        direction = record.direction
        opcode_name = ATT_OPCODE_NAMES.get(opcode, f"Unknown (0x{opcode:02x})")
        handle: int | None = None
        uuid: str | None = None
        extra: dict[str, object] = {}
        payload = pdu[1:]

        if opcode in (0x12, 0x52, 0x1B, 0x1D):
            # Write Request / Write Command / Notification / Indication.
            if len(pdu) >= 3:
                handle = int.from_bytes(pdu[1:3], "little")
                payload = pdu[3:]
            if opcode == 0x12:
                self._push_pending(direction, opcode, handle=handle)
        elif opcode == 0x0A:
            # Read Request.
            if len(pdu) >= 3:
                handle = int.from_bytes(pdu[1:3], "little")
                self._push_pending(direction, opcode, handle=handle)
            payload = b""
        elif opcode == 0x13:
            # Write Response has no handle of its own; borrow the request's.
            request = self._pop_pending(direction, {0x12})
            handle = request.handle if request else None
            payload = b""
        elif opcode == 0x0B:
            # Read Response: associate the value with the pending read handle.
            request = self._pop_pending(direction, {0x0A})
            handle = request.handle if request else None
            payload = pdu[1:]
        elif opcode == 0x08:
            # Read By Type Request.
            if len(pdu) >= 5:
                start = int.from_bytes(pdu[1:3], "little")
                end = int.from_bytes(pdu[3:5], "little")
                type_bytes = pdu[5:]
                uuid = format_uuid_bytes(type_bytes)
                handle = start
                extra["end_handle"] = end
                self._push_pending(direction, opcode, uuid=uuid, handle=start)
            payload = pdu[1:]
        elif opcode == 0x10:
            # Read By Group Type Request.
            if len(pdu) >= 5:
                start = int.from_bytes(pdu[1:3], "little")
                end = int.from_bytes(pdu[3:5], "little")
                type_bytes = pdu[5:]
                uuid = format_uuid_bytes(type_bytes)
                handle = start
                extra["end_handle"] = end
                self._push_pending(direction, opcode, uuid=uuid, handle=start)
            payload = pdu[1:]
        elif opcode == 0x09:
            # Read By Type Response: may carry characteristic declarations.
            request = self._pop_pending(direction, {0x08})
            request_uuid = request.uuid if request else None
            self._parse_read_by_type_response(pdu, request_uuid)
            payload = pdu[1:]
        elif opcode == 0x11:
            # Read By Group Type Response: may carry service declarations.
            request = self._pop_pending(direction, {0x10})
            request_uuid = request.uuid if request else None
            self._parse_group_response(pdu, request_uuid)
            payload = pdu[1:]
        elif opcode == 0x01:
            # Error Response: request opcode, handle, error code.
            if len(pdu) >= 5:
                handle = int.from_bytes(pdu[2:4], "little")
                extra["request_opcode"] = f"0x{pdu[1]:02x}"
                extra["error_code"] = f"0x{pdu[4]:02x}"
            payload = pdu[1:]
        else:
            payload = pdu[1:]

        self.frames.append(
            AttFrame(
                index=len(self.frames) + 1,
                record_index=record.index,
                timestamp_us=record.timestamp_us,
                direction=direction,
                opcode=opcode,
                opcode_name=opcode_name,
                payload=payload,
                raw=pdu,
                conn_handle=conn_handle,
                handle=handle,
                uuid=uuid,
                uuid_name=name_for_uuid(uuid),
                extra=extra,
            )
        )

    def _parse_read_by_type_response(
        self, pdu: bytes, request_uuid: str | None
    ) -> None:
        if len(pdu) < 2:
            return
        entry_len = pdu[1]
        if entry_len < 3:
            return

        # Only Read By Type(0x2803) responses carry characteristic declarations.
        # When a capture starts mid-discovery the request may be missing, so a
        # conservative shape check is used as a fallback.
        is_characteristic_decl = request_uuid == "2803"
        if request_uuid is None:
            is_characteristic_decl = entry_len in (7, 21)
        if not is_characteristic_decl:
            return

        for offset in range(2, len(pdu), entry_len):
            entry = pdu[offset : offset + entry_len]
            if len(entry) < entry_len or len(entry) < 5:
                break
            declaration_handle = int.from_bytes(entry[0:2], "little")
            properties = entry[2]
            value_handle = int.from_bytes(entry[3:5], "little")
            if value_handle == 0 or value_handle == declaration_handle:
                continue
            if request_uuid is None and properties == 0:
                continue
            uuid_bytes = entry[5:]
            if len(uuid_bytes) not in (2, 16):
                continue
            self.handle_uuids[value_handle] = format_uuid_bytes(uuid_bytes)

    def _parse_group_response(self, pdu: bytes, request_uuid: str | None) -> None:
        if len(pdu) < 2:
            return
        entry_len = pdu[1]
        if entry_len < 4:
            return
        if request_uuid not in (None, "2800", "2801"):
            return

        for offset in range(2, len(pdu), entry_len):
            entry = pdu[offset : offset + entry_len]
            if len(entry) < entry_len or len(entry) < 4:
                break
            start = int.from_bytes(entry[0:2], "little")
            end = int.from_bytes(entry[2:4], "little")
            uuid_bytes = entry[4:]
            if len(uuid_bytes) not in (2, 16):
                continue
            service_uuid = format_uuid_bytes(uuid_bytes)
            self.services.append(
                ServiceRange(start_handle=start, end_handle=end, uuid=service_uuid)
            )
            self.handle_uuids.setdefault(start, service_uuid)


def decode_att(capture: BtsnoopCapture) -> DecodeResult:
    """Decode every ATT PDU in *capture* and annotate the handle/UUID map."""
    decoder = AttDecoder()
    acl_records = 0
    for record in capture.records:
        if decoder.feed(record, capture.header):
            acl_records += 1

    base_timestamp = capture.records[0].timestamp_us if capture.records else 0
    for frame in decoder.frames:
        frame.rel_time_s = (frame.timestamp_us - base_timestamp) / 1_000_000.0
        if frame.uuid is None and frame.handle is not None:
            frame.uuid = decoder.handle_uuids.get(frame.handle)
        if frame.uuid is not None:
            frame.uuid_name = name_for_uuid(frame.uuid)

    return DecodeResult(
        frames=decoder.frames,
        handle_uuids=decoder.handle_uuids,
        services=decoder.services,
        total_records=len(capture.records),
        acl_records=acl_records,
    )


# ---------------------------------------------------------------------------
# Filtering, summaries and rendering
# ---------------------------------------------------------------------------


def parse_int(value: str) -> int:
    """Parse a handle written as hex (``0x25``, ``25`` or ``0025``)."""
    return int(value.strip(), 16)


def parse_opcodes(spec: str) -> set[int]:
    """Expand a comma-separated opcode spec such as ``write,notify,0x1b``."""
    opcodes: set[int] = set()
    for token in spec.split(","):
        token = token.strip().lower()
        if not token:
            continue
        if token == "all":
            opcodes.update(ATT_OPCODE_NAMES)
        elif token in ATT_OPCODE_GROUPS:
            opcodes.update(ATT_OPCODE_GROUPS[token])
        else:
            try:
                opcodes.add(int(token, 0))
            except ValueError as exc:
                raise ValueError(f"unknown ATT opcode or group: {token}") from exc
    return opcodes


def filter_frames(
    frames: Iterable[AttFrame],
    *,
    handles: set[int] | None = None,
    opcodes: set[int] | None = None,
) -> list[AttFrame]:
    """Return frames matching the optional handle and opcode filters."""
    selected: list[AttFrame] = []
    for frame in frames:
        if handles is not None and (
            frame.handle is None or frame.handle not in handles
        ):
            continue
        if opcodes is not None and frame.opcode not in opcodes:
            continue
        selected.append(frame)
    return selected


def ascii_preview(data: bytes) -> str:
    """Render printable ASCII, replacing everything else with a dot."""
    return "".join(chr(byte) if 32 <= byte < 127 else "." for byte in data)


def build_summary(
    capture: BtsnoopCapture,
    result: DecodeResult,
    frames: Sequence[AttFrame] | None = None,
) -> dict[str, object]:
    """Build the machine-readable summary used by ``--summary`` and ``--json``."""
    selected = list(result.frames if frames is None else frames)
    usage: Counter[int] = Counter()
    tx_usage: Counter[int] = Counter()
    rx_usage: Counter[int] = Counter()
    for frame in selected:
        if frame.handle is None:
            continue
        usage[frame.handle] += 1
        if frame.direction == "TX":
            tx_usage[frame.handle] += 1
        else:
            rx_usage[frame.handle] += 1

    handle_usage: dict[str, dict[str, object]] = {}
    for handle, count in sorted(usage.items()):
        uuid = result.handle_uuids.get(handle)
        handle_usage[f"0x{handle:04x}"] = {
            "count": count,
            "tx": tx_usage[handle],
            "rx": rx_usage[handle],
            "uuid": uuid,
            "uuid_name": name_for_uuid(uuid),
        }

    if capture.records:
        duration = (
            capture.records[-1].timestamp_us - capture.records[0].timestamp_us
        ) / 1_000_000.0
    else:
        duration = 0.0

    return {
        "records": result.total_records,
        "acl_records": result.acl_records,
        "att_frames": len(selected),
        "tx_frames": sum(1 for frame in selected if frame.direction == "TX"),
        "rx_frames": sum(1 for frame in selected if frame.direction == "RX"),
        "duration_s": round(duration, 6),
        "handle_usage": handle_usage,
        "handle_map": result.handle_map_dict(),
        "services": [service.as_dict() for service in result.services],
    }


def capture_to_dict(
    capture: BtsnoopCapture,
    result: DecodeResult,
    frames: Sequence[AttFrame] | None = None,
    path: str | Path | None = None,
) -> dict[str, object]:
    """Build the complete ``--json`` document."""
    selected = list(result.frames if frames is None else frames)
    return {
        "file": str(path) if path is not None else None,
        "header": {
            "version": capture.header.version,
            "datalink_type": capture.header.datalink_type,
            "datalink": capture.header.datalink_name,
            "records": len(capture.records),
        },
        "summary": build_summary(capture, result, selected),
        "handle_map": result.handle_map_dict(),
        "frames": [frame.as_dict() for frame in selected],
    }


def _handle_cell(frame: AttFrame, result: DecodeResult) -> str:
    uuid = frame.uuid
    if uuid is None and frame.handle is not None:
        uuid = result.handle_uuids.get(frame.handle)
    name = frame.uuid_name or name_for_uuid(uuid)

    if frame.handle is None:
        if not uuid:
            return "-"
        label = display_uuid(uuid)
        return f"- ({label}{' ' + name if name else ''})"

    cell = f"0x{frame.handle:04x}"
    if uuid:
        cell += f" {display_uuid(uuid)}"
    if name:
        cell += f" {name}"
    return cell


def _table_rows(
    frames: Sequence[AttFrame], result: DecodeResult
) -> list[list[str]]:
    rows: list[list[str]] = []
    for frame in frames:
        hex_payload = frame.payload.hex()
        if len(hex_payload) > 96:
            hex_payload = hex_payload[:96] + "..."
        rows.append(
            [
                str(frame.index),
                f"{frame.rel_time_s:.6f}",
                frame.direction,
                frame.opcode_name,
                _handle_cell(frame, result),
                str(len(frame.payload)),
                hex_payload,
                ascii_preview(frame.payload[:48]),
            ]
        )
    return rows


def format_table(frames: Sequence[AttFrame], result: DecodeResult) -> str:
    """Render the human-readable frame table."""
    headers = [
        "#",
        "rel_time_s",
        "dir",
        "att_op",
        "handle / uuid",
        "len",
        "hex_payload",
        "ascii",
    ]
    rows = _table_rows(frames, result)
    if not rows:
        return "(no ATT frames matched)"

    widths = [len(header) for header in headers]
    for row in rows:
        for column, value in enumerate(row):
            widths[column] = max(widths[column], len(value))

    def render(row: Sequence[str]) -> str:
        cells = []
        for column, value in enumerate(row):
            if column in (0, 5):
                cells.append(value.rjust(widths[column]))
            else:
                cells.append(value.ljust(widths[column]))
        return "  ".join(cells).rstrip()

    lines = [render(headers), render(["-" * width for width in widths])]
    lines.extend(render(row) for row in rows)
    return "\n".join(lines)


def print_capture_header(
    capture: BtsnoopCapture,
    result: DecodeResult,
    frames: Sequence[AttFrame],
    path: str | Path | None,
) -> None:
    label = str(path) if path is not None else "<memory>"
    print(f"BTSnoop: {label}")
    print(
        f"  version {capture.header.version}  "
        f"datalink {capture.header.datalink_type} "
        f"({capture.header.datalink_name})"
    )
    print(
        f"  records {len(capture.records)}  "
        f"ACL {result.acl_records}  "
        f"ATT frames {len(frames)}"
    )


def print_table(
    capture: BtsnoopCapture,
    result: DecodeResult,
    frames: Sequence[AttFrame],
    path: str | Path | None,
) -> None:
    """Print the capture header and the ATT frame table."""
    print_capture_header(capture, result, frames, path)
    print()
    print(format_table(frames, result))


def print_summary(
    capture: BtsnoopCapture,
    result: DecodeResult,
    frames: Sequence[AttFrame],
    path: str | Path | None,
) -> None:
    """Print record counts, handle usage and the discovered handle -> UUID map."""
    summary = build_summary(capture, result, frames)
    print_capture_header(capture, result, frames, path)
    print(
        f"  TX {summary['tx_frames']}  RX {summary['rx_frames']}  "
        f"duration {summary['duration_s']:.6f} s"
    )
    print()

    usage = summary["handle_usage"]
    print(f"Handle usage ({len(usage)} handles):")
    if usage:
        for handle, info in usage.items():  # type: ignore[union-attr]
            label = info["uuid"] or "?"
            name = info["uuid_name"]
            suffix = f" ({name})" if name else ""
            print(
                f"  {handle}  {display_uuid(label)}{suffix}  "
                f"{info['count']} frames "
                f"(TX {info['tx']}, RX {info['rx']})"
            )
    else:
        print("  (none)")

    handle_map = summary["handle_map"]
    print()
    print(f"Discovered handle -> UUID map ({len(handle_map)} handles):")
    if handle_map:
        for handle, info in handle_map.items():  # type: ignore[union-attr]
            uuid = info["uuid"]
            name = info["uuid_name"]
            suffix = f" ({name})" if name else ""
            print(f"  {handle} -> {display_uuid(uuid)}{suffix}")
    else:
        print("  (no GATT discovery responses in capture)")

    services = summary["services"]
    print()
    print(f"Services ({len(services)}):")
    if services:
        for service in services:  # type: ignore[union-attr]
            name = service["uuid_name"]
            suffix = f" ({name})" if name else ""
            print(
                f"  {service['start']}..{service['end']}  "
                f"{display_uuid(service['uuid'])}{suffix}"
            )
    else:
        print("  (none)")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the ``parse_btsnoop.py`` argument parser."""
    parser = argparse.ArgumentParser(
        prog="parse_btsnoop.py",
        description=(
            "Decode Android btsnoop HCI logs into ATT/GATT frames "
            "(WearPro c63C2 friendly)."
        ),
    )
    parser.add_argument("path", type=Path, help="btsnoop log to parse")
    parser.add_argument(
        "--handle",
        action="append",
        dest="handles",
        metavar="HEX",
        help="only show this attribute handle (repeatable, e.g. --handle 0x0025)",
    )
    parser.add_argument(
        "--opcodes",
        metavar="LIST",
        help=(
            "only show these ATT operations: comma-separated names or numbers "
            "(write, write_req, write_cmd, notify, indicate, read, discovery, "
            "request, response, all, 0x12, ...)"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON instead of the frame table",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="print handle usage counts and the discovered handle -> UUID map",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the parser CLI."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        capture = parse_btsnoop(args.path)
        result = decode_att(capture)
    except (OSError, BtsnoopError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    frames = result.frames
    if args.handles:
        try:
            handles = {parse_int(value) for value in args.handles}
        except ValueError:
            parser.error(f"invalid handle: {args.handles[-1]}")
            return 2
        frames = filter_frames(frames, handles=handles)

    if args.opcodes:
        try:
            opcodes = parse_opcodes(args.opcodes)
        except ValueError as exc:
            parser.error(str(exc))
            return 2
        frames = filter_frames(frames, opcodes=opcodes)

    if args.json:
        document = capture_to_dict(capture, result, frames, args.path)
        print(json.dumps(document, indent=2))
    elif args.summary:
        print_summary(capture, result, frames, args.path)
    else:
        print_table(capture, result, frames, args.path)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


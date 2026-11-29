"""Tests for ``tools/parse_btsnoop.py``.

The tests synthesise real btsnoop containers in memory/temp files, so they do
not need a Bluetooth adapter or a captured log checked into the repository.
They use ``unittest`` only, which also makes them collectable by pytest.
"""

from __future__ import annotations

import io
import json
import struct
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import parse_btsnoop as pb  # noqa: E402

FAST_TRANSFER_C1A1 = "c3e6c1a1-e966-1000-8000-be99c223df6a"


# ---------------------------------------------------------------------------
# btsnoop / HCI / L2CAP / ATT builders
# ---------------------------------------------------------------------------


def _l2cap(payload: bytes, cid: int = 0x0004) -> bytes:
    return struct.pack("<HH", len(payload), cid) + payload


def _handle_flags(handle: int, pb_flag: int = 0x3, bc_flag: int = 0x0) -> int:
    return (
        (handle & 0x0FFF)
        | ((pb_flag & 0x3) << 12)
        | ((bc_flag & 0x3) << 14)
    )


def _acl(
    handle: int,
    l2cap_frame: bytes,
    *,
    pb_flag: int = 0x3,
    bc_flag: int = 0x0,
    hci_type: int = 0x02,
) -> bytes:
    header = struct.pack(
        "<HH", _handle_flags(handle, pb_flag, bc_flag), len(l2cap_frame)
    )
    return bytes([hci_type]) + header + l2cap_frame


def _acl_raw(handle: int, l2cap_frame: bytes, pb_flag: int = 0x3) -> bytes:
    """HCI ACL packet without the H4 packet-type byte (used by datalink 1001)."""
    header = struct.pack("<HH", _handle_flags(handle, pb_flag), len(l2cap_frame))
    return header + l2cap_frame


def _acl_fragment(handle: int, chunk: bytes, pb_flag: int) -> bytes:
    header = struct.pack("<HH", _handle_flags(handle, pb_flag), len(chunk))
    return b"\x02" + header + chunk


def _record(
    packet: bytes,
    *,
    rx: bool = False,
    timestamp_us: int = 0,
    drops: int = 0,
    flags_extra: int = 0,
    orig_len: int | None = None,
    incl_len: int | None = None,
) -> bytes:
    original = len(packet) if orig_len is None else orig_len
    included = len(packet) if incl_len is None else incl_len
    flags = (1 if rx else 0) | flags_extra
    header = struct.pack(">IIIIQ", original, included, flags, drops, timestamp_us)
    return header + packet


def _capture(records: list[bytes], datalink: int = pb.DATALINK_H4) -> bytes:
    return b"btsnoop\0" + struct.pack(">II", 1, datalink) + b"".join(records)


def _read_by_type_req(start: int, end: int, type_uuid: int) -> bytes:
    return bytes([0x08]) + struct.pack("<HH", start, end) + struct.pack(
        "<H", type_uuid
    )


def _read_by_type_resp(entries: list[bytes]) -> bytes:
    fmt = len(entries[0])
    return bytes([0x09, fmt]) + b"".join(entries)


def _char_decl(
    declaration_handle: int, properties: int, value_handle: int, uuid16: int
) -> bytes:
    return (
        struct.pack("<H", declaration_handle)
        + bytes([properties])
        + struct.pack("<H", value_handle)
        + struct.pack("<H", uuid16)
    )


def _char_decl128(
    declaration_handle: int, properties: int, value_handle: int, uuid128: str
) -> bytes:
    return (
        struct.pack("<H", declaration_handle)
        + bytes([properties])
        + struct.pack("<H", value_handle)
        + uuid.UUID(uuid128).bytes_le
    )


def _read_by_group_req(start: int, end: int, type_uuid: int = 0x2800) -> bytes:
    return bytes([0x10]) + struct.pack("<HH", start, end) + struct.pack(
        "<H", type_uuid
    )


def _group_entry(start: int, end: int, uuid16: int) -> bytes:
    return struct.pack("<HH", start, end) + struct.pack("<H", uuid16)


def _group_resp(entries: list[bytes]) -> bytes:
    fmt = len(entries[0])
    return bytes([0x11, fmt]) + b"".join(entries)


def _write_req(handle: int, value: bytes) -> bytes:
    return bytes([0x12]) + struct.pack("<H", handle) + value


def _write_resp() -> bytes:
    return bytes([0x13])


def _write_cmd(handle: int, value: bytes) -> bytes:
    return bytes([0x52]) + struct.pack("<H", handle) + value


def _notify(handle: int, value: bytes) -> bytes:
    return bytes([0x1B]) + struct.pack("<H", handle) + value


def build_sample_capture() -> bytes:
    """A capture with GATT discovery plus WearPro-style write/notify traffic."""
    records: list[bytes] = []
    timestamp = 1_000_000
    step = 10_000

    def add(packet: bytes, *, rx: bool) -> None:
        nonlocal timestamp
        records.append(_record(packet, rx=rx, timestamp_us=timestamp))
        timestamp += step

    # Service discovery: DTS primary service, handles 0x0001..0x0009.
    add(_acl(0x0040, _l2cap(_read_by_group_req(0x0001, 0xFFFF, 0x2800))), rx=False)
    add(
        _acl(
            0x0040,
            _l2cap(_group_resp([_group_entry(0x0001, 0x0009, 0x01FF)])),
        ),
        rx=True,
    )

    # Characteristic discovery for the DTS service (16-bit UUIDs).
    add(_acl(0x0040, _l2cap(_read_by_type_req(0x000A, 0x000F, 0x2803))), rx=False)
    add(
        _acl(
            0x0040,
            _l2cap(
                _read_by_type_resp(
                    [
                        _char_decl(0x000B, 0x0C, 0x0025, 0xFF02),
                        _char_decl(0x000C, 0x10, 0x0026, 0xFF03),
                        _char_decl(0x000D, 0x08, 0x0027, 0xFF04),
                    ]
                )
            ),
        ),
        rx=True,
    )

    # Characteristic discovery with a 128-bit Fast Transfer UUID.
    add(_acl(0x0040, _l2cap(_read_by_type_req(0x0010, 0x0015, 0x2803))), rx=False)
    add(
        _acl(
            0x0040,
            _l2cap(
                _read_by_type_resp(
                    [_char_decl128(0x0011, 0x0C, 0x0028, FAST_TRANSFER_C1A1)]
                )
            ),
        ),
        rx=True,
    )

    # WearPro traffic: 0xAB frames over write, write command and notify.
    add(_acl(0x0040, _l2cap(_write_req(0x0025, b"\xab\x01\x02\x03"))), rx=False)
    add(_acl(0x0040, _l2cap(_write_resp())), rx=True)
    add(_acl(0x0040, _l2cap(_write_cmd(0x0025, b"\xab\x10"))), rx=False)
    add(_acl(0x0040, _l2cap(_notify(0x0026, b"\xab\x20\x30\x40"))), rx=True)
    add(_acl(0x0040, _l2cap(_write_cmd(0x0028, b"\xab\x30"))), rx=False)
    add(_acl(0x0040, _l2cap(_notify(0x0028, b"\xab\x40"))), rx=True)

    return _capture(records)


# ---------------------------------------------------------------------------
# Container tests
# ---------------------------------------------------------------------------


class TestBtsnoopContainer(unittest.TestCase):
    def setUp(self) -> None:
        self.data = build_sample_capture()
        self.capture = pb.parse_btsnoop(self.data)

    def test_header(self) -> None:
        self.assertEqual(self.capture.header.version, 1)
        self.assertEqual(self.capture.header.datalink_type, pb.DATALINK_H4)
        self.assertEqual(self.capture.header.datalink_name, "HCI H4 UART")
        self.assertTrue(self.capture.header.is_h4)
        self.assertEqual(len(self.capture), 12)

    def test_record_fields_and_direction(self) -> None:
        first = self.capture.records[0]
        self.assertEqual(first.index, 0)
        self.assertEqual(first.orig_len, first.incl_len)
        self.assertEqual(first.drops, 0)
        self.assertEqual(first.timestamp_us, 1_000_000)
        self.assertEqual(first.direction, "TX")
        self.assertFalse(first.is_received)
        self.assertEqual(first.hci_packet_type(pb.DATALINK_H4), 0x02)
        self.assertTrue(first.data.startswith(b"\x02"))

        second = self.capture.records[1]
        self.assertEqual(second.direction, "RX")
        self.assertTrue(second.is_received)

    def test_orig_len_incl_len_and_drops_are_preserved(self) -> None:
        packet = _acl(0x0040, _l2cap(_write_cmd(0x0025, b"\xab")))
        data = _capture(
            [_record(packet, orig_len=len(packet) + 50, drops=4, timestamp_us=9)]
        )
        capture = pb.parse_btsnoop(data)
        record = capture.records[0]
        self.assertEqual(record.orig_len, len(packet) + 50)
        self.assertEqual(record.incl_len, len(packet))
        self.assertEqual(record.drops, 4)

    def test_empty_capture(self) -> None:
        capture = pb.parse_btsnoop(_capture([]))
        self.assertEqual(capture.records, [])
        result = pb.decode_att(capture)
        self.assertEqual(result.frames, [])
        self.assertEqual(result.total_records, 0)

    def test_bad_magic_is_rejected(self) -> None:
        with self.assertRaises(pb.BtsnoopError):
            pb.parse_btsnoop(b"not-a-snoop-file")

    def test_unknown_version_is_rejected(self) -> None:
        data = b"btsnoop\0" + struct.pack(">II", 2, pb.DATALINK_H4)
        with self.assertRaises(pb.BtsnoopError):
            pb.parse_btsnoop(data)

    def test_unknown_datalink_is_rejected(self) -> None:
        data = b"btsnoop\0" + struct.pack(">II", 1, 2001)
        with self.assertRaises(pb.BtsnoopError):
            pb.parse_btsnoop(data)

    def test_truncated_record_header_is_rejected(self) -> None:
        data = _capture([]) + b"\x00" * 10
        with self.assertRaises(pb.BtsnoopError):
            pb.parse_btsnoop(data)

    def test_truncated_record_payload_is_rejected(self) -> None:
        data = _capture([]) + struct.pack(">IIIIQ", 10, 10, 0, 0, 0) + b"abc"
        with self.assertRaises(pb.BtsnoopError):
            pb.parse_btsnoop(data)

    def test_h1_datalink_infers_acl_from_flags(self) -> None:
        pdu = _write_cmd(0x0025, b"\xab\x99")
        raw_acl = _acl_raw(0x0040, _l2cap(pdu))
        data = _capture(
            [_record(raw_acl, rx=False, timestamp_us=5)], datalink=pb.DATALINK_H1
        )
        capture = pb.parse_btsnoop(data)
        self.assertEqual(capture.header.datalink_type, pb.DATALINK_H1)
        self.assertEqual(capture.header.datalink_name, "HCI H1 UART")
        self.assertFalse(capture.header.is_h4)
        result = pb.decode_att(capture)
        self.assertEqual(len(result.frames), 1)
        self.assertEqual(result.frames[0].payload, b"\xab\x99")


# ---------------------------------------------------------------------------
# ATT decoding tests
# ---------------------------------------------------------------------------


class TestAttDecoding(unittest.TestCase):
    def setUp(self) -> None:
        self.capture = pb.parse_btsnoop(build_sample_capture())
        self.result = pb.decode_att(self.capture)

    def test_frame_count_and_order(self) -> None:
        self.assertEqual(len(self.result.frames), 12)
        self.assertEqual([frame.index for frame in self.result.frames], list(range(1, 13)))
        self.assertEqual(self.result.total_records, 12)
        self.assertEqual(self.result.acl_records, 12)

    def test_directions(self) -> None:
        directions = [frame.direction for frame in self.result.frames]
        self.assertEqual(directions[0], "TX")
        self.assertEqual(directions[1], "RX")
        self.assertEqual(directions[6], "TX")
        self.assertEqual(directions[7], "RX")

    def test_handle_uuid_map_from_read_by_type(self) -> None:
        handle_uuids = self.result.handle_uuids
        self.assertEqual(handle_uuids[0x0025], "ff02")
        self.assertEqual(handle_uuids[0x0026], "ff03")
        self.assertEqual(handle_uuids[0x0027], "ff04")
        self.assertEqual(handle_uuids[0x0028], FAST_TRANSFER_C1A1)

    def test_service_discovery(self) -> None:
        self.assertEqual(len(self.result.services), 1)
        service = self.result.services[0]
        self.assertEqual(service.start_handle, 0x0001)
        self.assertEqual(service.end_handle, 0x0009)
        self.assertEqual(service.uuid, "01ff")
        self.assertEqual(service.uuid_name, "WearPro DTS")
        self.assertEqual(self.result.handle_uuids[0x0001], "01ff")

    def test_known_uuid_names(self) -> None:
        self.assertEqual(pb.name_for_uuid("ff02"), "DTS write")
        self.assertEqual(pb.name_for_uuid("ff03"), "DTS notify")
        self.assertEqual(pb.name_for_uuid("ff04"), "DTS read/write")
        self.assertEqual(pb.name_for_uuid("c1a2"), "Fast transfer c1a2")
        self.assertEqual(pb.name_for_uuid("c1a3"), "Fast transfer c1a3")
        self.assertEqual(pb.name_for_uuid("2a06"), "Alert Level")
        self.assertEqual(pb.name_for_uuid("2a19"), "Battery Level")
        self.assertEqual(pb.name_for_uuid("6387"), "DFU control")
        self.assertEqual(pb.name_for_uuid("6487"), "DFU data")
        self.assertIsNone(pb.name_for_uuid("dead"))

    def test_write_request_frame(self) -> None:
        frame = next(f for f in self.result.frames if f.opcode == 0x12)
        self.assertEqual(frame.opcode_name, "Write Request")
        self.assertEqual(frame.handle, 0x0025)
        self.assertEqual(frame.uuid, "ff02")
        self.assertEqual(frame.uuid_name, "DTS write")
        self.assertEqual(frame.payload, b"\xab\x01\x02\x03")
        self.assertEqual(frame.payload.hex(), "ab010203")
        self.assertEqual(frame.direction, "TX")

    def test_write_command_frame(self) -> None:
        frames = [f for f in self.result.frames if f.opcode == 0x52]
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0].opcode_name, "Write Command")
        self.assertEqual(frames[0].handle, 0x0025)
        self.assertEqual(frames[0].payload, b"\xab\x10")
        self.assertEqual(frames[1].handle, 0x0028)
        self.assertEqual(frames[1].payload, b"\xab\x30")

    def test_notification_frame(self) -> None:
        frame = next(
            f
            for f in self.result.frames
            if f.opcode == 0x1B and f.handle == 0x0026
        )
        self.assertEqual(frame.opcode_name, "Handle Value Notification")
        self.assertEqual(frame.uuid, "ff03")
        self.assertEqual(frame.uuid_name, "DTS notify")
        self.assertEqual(frame.payload, b"\xab\x20\x30\x40")
        self.assertEqual(frame.direction, "RX")

    def test_write_response_borrows_request_handle(self) -> None:
        frame = next(f for f in self.result.frames if f.opcode == 0x13)
        self.assertEqual(frame.handle, 0x0025)
        self.assertEqual(frame.uuid, "ff02")
        self.assertEqual(frame.payload, b"")

    def test_128bit_uuid_frame_is_annotated(self) -> None:
        frame = next(
            f
            for f in self.result.frames
            if f.opcode == 0x52 and f.handle == 0x0028
        )
        self.assertEqual(frame.uuid, FAST_TRANSFER_C1A1)
        self.assertEqual(frame.uuid_name, "Fast transfer c1a1")

    def test_relative_timestamps(self) -> None:
        self.assertAlmostEqual(self.result.frames[0].rel_time_s, 0.0)
        self.assertAlmostEqual(self.result.frames[1].rel_time_s, 0.01)
        self.assertAlmostEqual(self.result.frames[-1].rel_time_s, 0.11)

    def test_ascii_preview(self) -> None:
        self.assertEqual(pb.ascii_preview(b"\xabAB\x00"), ".AB.")
        self.assertEqual(pb.ascii_preview(b""), "")

    def test_l2cap_reassembly_across_acl_fragments(self) -> None:
        value = bytes(range(20))
        pdu = _write_cmd(0x0025, value)
        l2cap_frame = _l2cap(pdu)
        first, second = l2cap_frame[:7], l2cap_frame[7:]
        records = [
            _record(
                _acl_fragment(0x0040, first, 0x0),
                rx=False,
                timestamp_us=10,
            ),
            _record(
                _acl_fragment(0x0040, second, 0x1),
                rx=False,
                timestamp_us=20,
            ),
        ]
        result = pb.decode_att(pb.parse_btsnoop(_capture(records)))
        self.assertEqual(result.acl_records, 2)
        self.assertEqual(len(result.frames), 1)
        self.assertEqual(result.frames[0].payload, value)

    def test_multiple_l2cap_frames_in_one_acl_packet(self) -> None:
        first = _l2cap(_write_cmd(0x0025, b"\xab\x01"))
        second = _l2cap(_notify(0x0026, b"\xab\x02"))
        record = _record(_acl(0x0040, first + second), rx=False)
        result = pb.decode_att(pb.parse_btsnoop(_capture([record])))
        self.assertEqual(len(result.frames), 2)
        self.assertEqual(result.frames[0].payload, b"\xab\x01")
        self.assertEqual(result.frames[1].payload, b"\xab\x02")

    def test_non_att_l2cap_cid_is_ignored(self) -> None:
        record = _record(_acl(0x0040, _l2cap(b"\x01\x02", cid=0x0006)), rx=False)
        result = pb.decode_att(pb.parse_btsnoop(_capture([record])))
        self.assertEqual(result.frames, [])
        self.assertEqual(result.acl_records, 1)

    def test_non_acl_hci_packet_is_ignored(self) -> None:
        event = b"\x04\x0e\x04\x01\x03\x0c\x00"
        result = pb.decode_att(
            pb.parse_btsnoop(_capture([_record(event, rx=True)]))
        )
        self.assertEqual(result.frames, [])
        self.assertEqual(result.acl_records, 0)

    def test_read_request_response_handle(self) -> None:
        request = bytes([0x0A]) + struct.pack("<H", 0x0025)
        response = bytes([0x0B, 0x64])
        records = [
            _record(_acl(0x0040, _l2cap(request)), rx=False, timestamp_us=1),
            _record(_acl(0x0040, _l2cap(response)), rx=True, timestamp_us=2),
        ]
        result = pb.decode_att(pb.parse_btsnoop(_capture(records)))
        self.assertEqual(len(result.frames), 2)
        self.assertEqual(result.frames[1].opcode, 0x0B)
        self.assertEqual(result.frames[1].handle, 0x0025)
        self.assertEqual(result.frames[1].payload, b"\x64")

    def test_indication_and_unknown_opcode(self) -> None:
        indication = bytes([0x1D]) + struct.pack("<H", 0x0026) + b"\xab\x77"
        unknown = bytes([0xFE, 0x01])
        records = [
            _record(_acl(0x0040, _l2cap(indication)), rx=True),
            _record(_acl(0x0040, _l2cap(unknown)), rx=True),
        ]
        result = pb.decode_att(pb.parse_btsnoop(_capture(records)))
        self.assertEqual(result.frames[0].opcode_name, "Handle Value Indication")
        self.assertEqual(result.frames[0].handle, 0x0026)
        self.assertEqual(result.frames[0].payload, b"\xab\x77")
        self.assertEqual(result.frames[1].opcode, 0xFE)
        self.assertIn("Unknown", result.frames[1].opcode_name)


# ---------------------------------------------------------------------------
# Filtering tests
# ---------------------------------------------------------------------------


class TestFiltering(unittest.TestCase):
    def setUp(self) -> None:
        self.capture = pb.parse_btsnoop(build_sample_capture())
        self.result = pb.decode_att(self.capture)

    def test_filter_by_handle(self) -> None:
        frames = pb.filter_frames(self.result.frames, handles={0x0025})
        self.assertEqual(len(frames), 3)
        self.assertTrue(all(frame.handle == 0x0025 for frame in frames))

    def test_filter_by_write_opcodes(self) -> None:
        opcodes = pb.parse_opcodes("write")
        self.assertEqual(opcodes, {0x12, 0x52, 0xD2})
        frames = pb.filter_frames(self.result.frames, opcodes=opcodes)
        self.assertEqual([frame.opcode for frame in frames], [0x12, 0x52, 0x52])

    def test_filter_write_and_notify(self) -> None:
        opcodes = pb.parse_opcodes("write,notify")
        frames = pb.filter_frames(self.result.frames, opcodes=opcodes)
        self.assertEqual(
            [frame.opcode for frame in frames],
            [0x12, 0x52, 0x1B, 0x52, 0x1B],
        )

    def test_filter_combined(self) -> None:
        frames = pb.filter_frames(
            self.result.frames,
            handles={0x0025},
            opcodes=pb.parse_opcodes("write"),
        )
        self.assertEqual([frame.opcode for frame in frames], [0x12, 0x52])

    def test_filter_hex_opcodes(self) -> None:
        self.assertEqual(pb.parse_opcodes("0x12, 0x1b"), {0x12, 0x1B})
        self.assertEqual(pb.parse_opcodes("18"), {18})
        self.assertEqual(pb.parse_opcodes("all"), set(pb.ATT_OPCODE_NAMES))

    def test_invalid_opcode(self) -> None:
        with self.assertRaises(ValueError):
            pb.parse_opcodes("bogus")

    def test_parse_handle_forms(self) -> None:
        self.assertEqual(pb.parse_int("0x25"), 0x25)
        self.assertEqual(pb.parse_int("0025"), 0x25)
        self.assertEqual(pb.parse_int("25"), 0x25)
        self.assertEqual(pb.parse_int("0X2A"), 0x2A)

    def test_no_matches(self) -> None:
        frames = pb.filter_frames(self.result.frames, handles={0xFFFF})
        self.assertEqual(frames, [])


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


class TestCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tmpdir.name) / "btsnoop_hci.log"
        self.path.write_bytes(build_sample_capture())

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = pb.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_json_output(self) -> None:
        code, out, err = self._run([str(self.path), "--json"])
        self.assertEqual(code, 0, err)
        document = json.loads(out)

        self.assertEqual(document["file"], str(self.path))
        self.assertEqual(document["header"]["version"], 1)
        self.assertEqual(document["header"]["datalink_type"], 1002)
        self.assertEqual(document["header"]["datalink"], "HCI H4 UART")
        self.assertEqual(len(document["frames"]), 12)
        self.assertEqual(document["summary"]["att_frames"], 12)
        self.assertEqual(document["summary"]["records"], 12)
        self.assertEqual(document["handle_map"]["0x0025"]["uuid"], "ff02")
        self.assertEqual(
            document["handle_map"]["0x0025"]["uuid_name"], "DTS write"
        )

        write = next(f for f in document["frames"] if f["opcode"] == "0x12")
        self.assertEqual(write["att_op"], "Write Request")
        self.assertEqual(write["direction"], "TX")
        self.assertEqual(write["handle"], "0x0025")
        self.assertEqual(write["uuid"], "ff02")
        self.assertEqual(write["uuid_name"], "DTS write")
        self.assertEqual(write["hex_payload"], "ab010203")
        self.assertEqual(write["ascii"], "....")

    def test_summary_output(self) -> None:
        code, out, err = self._run([str(self.path), "--summary"])
        self.assertEqual(code, 0, err)
        self.assertIn("Handle usage", out)
        self.assertIn("0x0025", out)
        self.assertIn("ff02", out)
        self.assertIn("DTS write", out)
        self.assertIn("3 frames", out)
        self.assertIn("Discovered handle -> UUID map", out)
        self.assertIn("WearPro DTS", out)
        self.assertIn("Services (1)", out)

    def test_table_output(self) -> None:
        code, out, err = self._run([str(self.path)])
        self.assertEqual(code, 0, err)
        self.assertIn("att_op", out)
        self.assertIn("Write Request", out)
        self.assertIn("Write Command", out)
        self.assertIn("Handle Value Notification", out)
        self.assertIn("0x0025", out)
        self.assertIn("ff02", out)
        self.assertIn("ab010203", out)

    def test_handle_and_opcode_filters(self) -> None:
        code, out, err = self._run(
            [
                str(self.path),
                "--handle",
                "0x0025",
                "--opcodes",
                "write,notify",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        document = json.loads(out)
        self.assertEqual(len(document["frames"]), 2)
        self.assertEqual(
            [frame["opcode"] for frame in document["frames"]],
            ["0x12", "0x52"],
        )

    def test_summary_with_filter(self) -> None:
        code, out, err = self._run(
            [str(self.path), "--handle", "0x0025", "--summary"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("0x0025", out)
        self.assertIn("3 frames", out)
        self.assertIn("Handle usage (1 handles)", out)
        self.assertIn("Discovered handle -> UUID map (5 handles)", out)

    def test_missing_file(self) -> None:
        code, out, err = self._run([str(Path(self.tmpdir.name) / "missing.log")])
        self.assertEqual(code, 1)
        self.assertIn("error:", err)

    def test_bad_file(self) -> None:
        bad = Path(self.tmpdir.name) / "bad.log"
        bad.write_bytes(b"not a btsnoop file")
        code, out, err = self._run([str(bad)])
        self.assertEqual(code, 1)
        self.assertIn("error:", err)

    def test_empty_result_table(self) -> None:
        code, out, err = self._run(
            [str(self.path), "--handle", "0xFFFF"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("no ATT frames matched", out)


if __name__ == "__main__":
    unittest.main()



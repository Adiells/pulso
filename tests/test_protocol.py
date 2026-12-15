"""Phase 2 QA: protocol codec, BLE safety and daemon RPC tests.

Everything here is offline and deterministic:

* Golden byte-for-byte vectors come from real WearPro captures documented in
  ``docs/protocol_findings.md`` (137/137 CRC-8 frames, handshake, time sync,
  battery, notification, find watch).
* BLE denylist checks use :class:`watchctl.ble.WatchBLEClient` without a bus,
  so no BlueZ connection is ever opened.
* Daemon tests run the real :class:`watchctl.daemon.WatchDaemon` JSON-line
  server over a temporary ``AF_UNIX`` socket with a stubbed BLE client, and
  talk to it through :mod:`watchctl.cli`.

Run with::

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import json
import socket
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from gi.repository import GLib

from watchctl import cli
from watchctl.ble import (
    FORBIDDEN_WRITE_CHAR_SHORTS,
    FORBIDDEN_WRITE_SERVICE_UUIDS,
    WatchBLEClient,
    is_forbidden_write,
)
from watchctl.config import DFU_SERVICE_UUID, OTA_SERVICE_UUID
from watchctl.daemon import WatchDaemon
from watchctl.protocol import (
    ATT_PAYLOAD_MTU,
    CMD_BATTERY,
    CMD_FIND_WATCH,
    CMD_HANDSHAKE,
    CMD_HANDSHAKE_RESP,
    CMD_NOTIFICATION,
    CMD_TIME_SYNC,
    DEFAULT_NOTIFY_APP_TYPE,
    DEFAULT_NOTIFY_MAX_CHARS,
    DIR_RX,
    DIR_TX,
    FRAME_MAGIC,
    MIN_FRAME_SIZE,
    SequenceGenerator,
    _truncate_notification_text,
    build_battery_query,
    build_find_watch,
    build_handshake,
    build_immediate_alert,
    build_notification,
    build_time_sync,
    crc8_wearpro,
    decode_frame,
    encode_frame,
    parse_battery_response,
    parse_handshake_response,
)

# ---------------------------------------------------------------------------
# Golden frames captured from real hardware (docs/protocol_findings.md)
# ---------------------------------------------------------------------------

#: 01/12 handshake TX (``seq=1``; the capture retries it with a stable seq).
CAPTURED_HANDSHAKE_TX = bytes.fromhex(
    "55 20 00 05 00 05 00 01 01 00 12 00 00"
)

#: 01/13 handshake RX carrying firmware 1.23.97, flags 0x0004, id 0xee4e.
CAPTURED_HANDSHAKE_RX = bytes.fromhex(
    "55 30 00 0c 00 7d 00 00 01 00 13 00 07 01 17 61 04 00 4e ee"
)

#: 02/20 time sync TX for 2026-11-29 17:25:56 UTC-03:00 (24h), seq 0x0044.
CAPTURED_TIME_SYNC_TX = bytes.fromhex(
    "55 20 00 0f 00 f4 00 44 02 00 20 00 0a 1a 0b 1d 11 19 38 00 01 03 00"
)

#: 02/20 time sync RX ACK (``status=0x00``), seq 0x0044.
CAPTURED_TIME_SYNC_RX = bytes.fromhex(
    "55 30 00 06 00 7b 00 44 02 00 20 00 01 00"
)

#: 04/40 battery query TX, seq 0x005e.
CAPTURED_BATTERY_TX = bytes.fromhex(
    "55 20 00 05 00 b4 00 5e 04 00 40 00 00"
)

#: 04/40 battery RX: 100%, charging=1, seq 0x0076.
CAPTURED_BATTERY_RX_100 = bytes.fromhex(
    "55 30 00 07 00 13 00 76 04 00 40 00 02 64 01"
)

#: 04/40 battery RX: 90%, charging=1, seq 0x005e.
CAPTURED_BATTERY_RX_90 = bytes.fromhex(
    "55 30 00 07 00 29 00 5e 04 00 40 00 02 5a 01"
)

#: Exact WhatsApp notification text from capture #982 (67 UTF-16 code units).
CAPTURED_NOTIFICATION_TEXT = (
    "Carlos : Mano, talvez compense mais, pq aí a gente teria mais do..."
)

#: 06/60 notification TX (app_type=0x07 + 134 UTF-16LE bytes), seq 0x0077.
CAPTURED_NOTIFICATION_TX = bytes.fromhex(
    "55 20 00 8c 00 14 00 77 06 00 60 00 87 07 43 00 61 00 72 00 6c 00 6f 00"
    "73 00 20 00 3a 00 20 00 4d 00 61 00 6e 00 6f 00 2c 00 20 00 74 00 61 00"
    "6c 00 76 00 65 00 7a 00 20 00 63 00 6f 00 6d 00 70 00 65 00 6e 00 73 00"
    "65 00 20 00 6d 00 61 00 69 00 73 00 2c 00 20 00 70 00 71 00 20 00 61 00"
    "ed 00 20 00 61 00 20 00 67 00 65 00 6e 00 74 00 65 00 20 00 74 00 65 00"
    "72 00 69 00 61 00 20 00 6d 00 61 00 69 00 73 00 20 00 64 00 6f 00 2e 00"
    "2e 00 2e 00"
)

#: 06/60 notification RX ACK, seq 0x0077.
CAPTURED_NOTIFICATION_ACK = bytes.fromhex(
    "55 30 00 05 00 2d 00 77 06 00 60 00 00"
)

#: 05/50 Find Watch TX (empty value), seq 0x0063.
CAPTURED_FIND_TX = bytes.fromhex(
    "55 20 00 05 00 40 00 63 05 00 50 00 00"
)

#: 05/50 Find Watch RX echoed ACK, seq 0x0063.
CAPTURED_FIND_RX_ACK = bytes.fromhex(
    "55 30 00 05 00 40 00 63 05 00 50 00 00"
)


def _value(frame: bytes) -> bytes:
    """Return the decoded L2 value payload of a raw frame."""
    return decode_frame(frame).value


def _notification_text(frame: bytes) -> str:
    """Return the UTF-16LE text of a decoded ``06/60`` notification frame."""
    return decode_frame(frame).value[1:].decode("utf-16le")


# ---------------------------------------------------------------------------
# 1a. CRC-8
# ---------------------------------------------------------------------------


class Crc8Tests(unittest.TestCase):
    def test_documented_check_vectors(self) -> None:
        vectors = {
            "01 00 12 00 00": 0x05,
            "04 00 40 00 00": 0xB4,
            "05 00 50 00 00": 0x40,
            "06 00 60 00 00": 0x2D,
            "02 00 20 00 0a 1a 0b 1d 11 19 38 00 01 03 00": 0xF4,
        }
        for hex_l2, expected in vectors.items():
            with self.subTest(l2=hex_l2):
                self.assertEqual(crc8_wearpro(bytes.fromhex(hex_l2)), expected)

    def test_empty_payload_returns_init_value(self) -> None:
        self.assertEqual(crc8_wearpro(b""), 0xFF)

    def test_crc_is_stable_and_byte_oriented(self) -> None:
        self.assertEqual(crc8_wearpro(b"\x00"), crc8_wearpro(b"\x00"))
        self.assertNotEqual(crc8_wearpro(b"\x00"), crc8_wearpro(b"\x01"))


# ---------------------------------------------------------------------------
# 1b. Frame codec golden vectors
# ---------------------------------------------------------------------------


class GoldenFrameCodecTests(unittest.TestCase):
    def test_handshake_tx_golden(self) -> None:
        frame = build_handshake(seq=1)
        self.assertEqual(frame, CAPTURED_HANDSHAKE_TX)

        decoded = decode_frame(frame)
        self.assertEqual(decoded.cmd, CMD_HANDSHAKE)
        self.assertEqual(decoded.seq, 1)
        self.assertEqual(decoded.value, b"")
        self.assertEqual(decoded.crc, 0x05)
        self.assertTrue(decoded.is_tx)
        self.assertFalse(decoded.is_rx)
        self.assertEqual(decoded.direction, DIR_TX)

    def test_handshake_rx_golden_and_parser(self) -> None:
        decoded = decode_frame(CAPTURED_HANDSHAKE_RX)
        self.assertEqual(decoded.cmd, CMD_HANDSHAKE_RESP)
        self.assertEqual(decoded.direction, DIR_RX)
        self.assertTrue(decoded.is_rx)
        self.assertEqual(decoded.crc, 0x7D)
        self.assertEqual(decoded.value, bytes.fromhex("01 17 61 04 00 4e ee"))

        parsed = parse_handshake_response(decoded)
        self.assertEqual(parsed["raw_hex"], "01176104004eee")
        self.assertEqual(parsed["firmware_version"], "1.23.97")
        self.assertEqual(parsed["firmware_bytes"], [1, 23, 97])
        self.assertEqual(parsed["capability_flags"], 0x0004)
        self.assertEqual(parsed["device_id"], 0xEE4E)
        self.assertNotIn("extra_hex", parsed)

    def test_time_sync_tx_golden(self) -> None:
        dt = datetime(
            2026, 11, 29, 17, 25, 56, tzinfo=timezone(timedelta(hours=-3))
        )
        frame = build_time_sync(dt, seq=0x44)
        self.assertEqual(frame, CAPTURED_TIME_SYNC_TX)

        decoded = decode_frame(frame)
        self.assertEqual(decoded.cmd, CMD_TIME_SYNC)
        self.assertEqual(decoded.seq, 0x44)
        self.assertEqual(
            decoded.value,
            bytes.fromhex("1a 0b 1d 11 19 38 00 01 03 00"),
        )
        self.assertEqual(len(decoded.value), 10)

    def test_time_sync_rx_golden(self) -> None:
        decoded = decode_frame(CAPTURED_TIME_SYNC_RX)
        self.assertEqual(decoded.cmd, CMD_TIME_SYNC)
        self.assertEqual(decoded.seq, 0x44)
        self.assertEqual(decoded.value, b"\x00")
        self.assertTrue(decoded.is_rx)

    def test_battery_query_tx_golden(self) -> None:
        frame = build_battery_query(seq=0x5E)
        self.assertEqual(frame, CAPTURED_BATTERY_TX)

        decoded = decode_frame(frame)
        self.assertEqual(decoded.cmd, CMD_BATTERY)
        self.assertEqual(decoded.seq, 0x5E)
        self.assertEqual(decoded.value, b"")

    def test_battery_rx_100_percent_golden(self) -> None:
        decoded = decode_frame(CAPTURED_BATTERY_RX_100)
        self.assertEqual(decoded.cmd, CMD_BATTERY)
        self.assertEqual(decoded.seq, 0x76)
        self.assertEqual(decoded.crc, 0x13)
        self.assertEqual(decoded.value, b"\x64\x01")
        self.assertEqual(parse_battery_response(decoded), (100, True))

    def test_battery_rx_90_percent_golden(self) -> None:
        decoded = decode_frame(CAPTURED_BATTERY_RX_90)
        self.assertEqual(decoded.seq, 0x5E)
        self.assertEqual(decoded.value, b"\x5a\x01")
        self.assertEqual(parse_battery_response(decoded), (90, True))

    def test_notification_tx_golden(self) -> None:
        frame = encode_frame(
            0x06,
            0x60,
            bytes((0x07,))
            + CAPTURED_NOTIFICATION_TEXT.encode("utf-16le"),
            seq=0x77,
        )
        self.assertEqual(frame, CAPTURED_NOTIFICATION_TX)
        self.assertEqual(len(frame), 148)
        self.assertLessEqual(len(frame), ATT_PAYLOAD_MTU)

        decoded = decode_frame(frame)
        self.assertEqual(decoded.cmd, CMD_NOTIFICATION)
        self.assertEqual(decoded.value[0], 0x07)
        self.assertEqual(
            decoded.value[1:].decode("utf-16le"), CAPTURED_NOTIFICATION_TEXT
        )
        self.assertEqual(len(CAPTURED_NOTIFICATION_TEXT), 67)

    def test_notification_ack_golden(self) -> None:
        decoded = decode_frame(CAPTURED_NOTIFICATION_ACK)
        self.assertEqual(decoded.cmd, CMD_NOTIFICATION)
        self.assertEqual(decoded.seq, 0x77)
        self.assertEqual(decoded.value, b"")
        self.assertTrue(decoded.is_rx)

    def test_find_watch_tx_golden_empty_value(self) -> None:
        frame = encode_frame(0x05, 0x50, b"", seq=0x63)
        self.assertEqual(frame, CAPTURED_FIND_TX)

        decoded = decode_frame(frame)
        self.assertEqual(decoded.cmd, CMD_FIND_WATCH)
        self.assertEqual(decoded.value, b"")

    def test_find_watch_rx_ack_golden(self) -> None:
        decoded = decode_frame(CAPTURED_FIND_RX_ACK)
        self.assertEqual(decoded.cmd, CMD_FIND_WATCH)
        self.assertEqual(decoded.seq, 0x63)
        self.assertEqual(decoded.value, b"")
        self.assertTrue(decoded.is_rx)

    def test_find_watch_builder_uses_one_byte_value(self) -> None:
        enabled = decode_frame(build_find_watch(True, seq=1))
        disabled = decode_frame(build_find_watch(False, seq=2))
        self.assertEqual(enabled.cmd, CMD_FIND_WATCH)
        self.assertEqual(enabled.value, b"\x01")
        self.assertEqual(disabled.value, b"\x00")

    def test_encode_frame_header_invariants(self) -> None:
        frame = encode_frame(0x0A, 0xA6, b"\x03", seq=0x1234)
        self.assertEqual(frame[0], FRAME_MAGIC)
        self.assertEqual(frame[1], DIR_TX)
        self.assertEqual(int.from_bytes(frame[2:4], "big"), 6)
        self.assertEqual(frame[4], 0x00)
        self.assertEqual(int.from_bytes(frame[6:8], "big"), 0x1234)
        self.assertEqual(frame[8:], bytes.fromhex("0a 00 a6 00 01 03"))
        self.assertEqual(frame[5], crc8_wearpro(frame[8:]))

    def test_encode_rx_direction(self) -> None:
        frame = encode_frame(0x01, 0x13, b"\x00", seq=9, direction=DIR_RX)
        self.assertEqual(frame[1], DIR_RX)
        self.assertTrue(decode_frame(frame).is_rx)


# ---------------------------------------------------------------------------
# 1c. decode_frame validation / error handling
# ---------------------------------------------------------------------------


class DecodeValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.valid = build_handshake(seq=1)
        self.assertEqual(decode_frame(self.valid).cmd, CMD_HANDSHAKE)

    def test_rejects_bad_magic_byte(self) -> None:
        bad = bytearray(self.valid)
        bad[0] = 0x56
        with self.assertRaisesRegex(ValueError, "magic"):
            decode_frame(bytes(bad))

    def test_rejects_invalid_direction_byte(self) -> None:
        for direction in (0x00, 0x21, 0x31, 0xFF):
            bad = bytearray(self.valid)
            bad[1] = direction
            with self.subTest(direction=direction):
                with self.assertRaisesRegex(ValueError, "direction"):
                    decode_frame(bytes(bad))

    def test_rejects_truncated_frames(self) -> None:
        for cut in (0, 1, 4, MIN_FRAME_SIZE - 1):
            with self.subTest(cut=cut):
                with self.assertRaisesRegex(ValueError, "too short"):
                    decode_frame(self.valid[:cut])

    def test_rejects_declared_length_mismatch(self) -> None:
        bad = bytearray(self.valid)
        bad[2:4] = (len(bad) - 8 + 1).to_bytes(2, "big")
        with self.assertRaisesRegex(ValueError, "length mismatch"):
            decode_frame(bytes(bad))

    def test_rejects_extra_trailing_bytes(self) -> None:
        with self.assertRaisesRegex(ValueError, "length mismatch"):
            decode_frame(self.valid + b"\x00")
        with self.assertRaisesRegex(ValueError, "length mismatch"):
            decode_frame(self.valid + b"\xff" * 10)

    def test_rejects_l2_length_below_header_size(self) -> None:
        bad = bytearray(self.valid)
        bad[2:4] = (4).to_bytes(2, "big")
        with self.assertRaisesRegex(ValueError, "Invalid L2 length"):
            decode_frame(bytes(bad))

    def test_rejects_nonzero_checksum_high_byte(self) -> None:
        bad = bytearray(self.valid)
        bad[4] = 0x01
        with self.assertRaisesRegex(ValueError, "checksum high byte"):
            decode_frame(bytes(bad))

    def test_rejects_corrupted_crc(self) -> None:
        bad = bytearray(self.valid)
        bad[5] ^= 0xFF
        with self.assertRaisesRegex(ValueError, "CRC-8 mismatch"):
            decode_frame(bytes(bad))

    def test_rejects_corrupted_payload_crc(self) -> None:
        bad = bytearray(self.valid)
        bad[-1] ^= 0x01  # payload byte, CRC left untouched
        with self.assertRaisesRegex(ValueError, "CRC-8 mismatch"):
            decode_frame(bytes(bad))

    def test_rejects_value_length_mismatch(self) -> None:
        # 04/40 declares a 3-byte value but carries only one byte; CRC is
        # valid so the value-length check is the one that must fire.
        l2 = bytes.fromhex("04 00 40 00 03") + b"\x01"
        raw = (
            bytes((FRAME_MAGIC, DIR_TX))
            + len(l2).to_bytes(2, "big")
            + bytes((0x00, crc8_wearpro(l2)))
            + b"\x00\x01"
            + l2
        )
        with self.assertRaisesRegex(ValueError, "Value length mismatch"):
            decode_frame(raw)

    def test_accepts_bytes_like_input(self) -> None:
        for raw in (bytearray(self.valid), memoryview(self.valid)):
            with self.subTest(kind=type(raw).__name__):
                self.assertEqual(decode_frame(raw).cmd, CMD_HANDSHAKE)

    def test_encode_rejects_invalid_fields(self) -> None:
        bad_calls = [
            {"group": 0x100},
            {"group": -1},
            {"subcmd": 0x100},
            {"subcmd": -1},
            {"seq": -1},
            {"seq": 0x10000},
            {"direction": 0x21},
            {"direction": True},
            {"group": True},
        ]
        for kwargs in bad_calls:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    encode_frame(**{"group": 1, "subcmd": 1, **kwargs})

    def test_encode_rejects_oversized_value(self) -> None:
        with self.assertRaisesRegex(ValueError, "exceeds maximum"):
            encode_frame(1, 1, b"\x00" * (0xFFFF - 5 + 1))

    def test_encode_accepts_seq_zero(self) -> None:
        self.assertEqual(decode_frame(encode_frame(1, 1, seq=0)).seq, 0)


# ---------------------------------------------------------------------------
# 1d. SequenceGenerator
# ---------------------------------------------------------------------------


class SequenceGeneratorTests(unittest.TestCase):
    def test_default_starts_at_one(self) -> None:
        seq = SequenceGenerator()
        self.assertEqual(seq.current, 1)
        self.assertEqual(seq.next(), 1)
        self.assertEqual(seq.current, 2)

    def test_monotonic_increment(self) -> None:
        seq = SequenceGenerator(start=10)
        values = [seq.next() for _ in range(5)]
        self.assertEqual(values, [10, 11, 12, 13, 14])
        self.assertEqual(seq.current, 15)

    def test_callable_and_iterable(self) -> None:
        seq = SequenceGenerator(start=100)
        self.assertEqual(seq(), 100)
        self.assertEqual([next(seq) for _ in range(3)], [101, 102, 103])

    def test_uint16_wrap_around_skips_zero(self) -> None:
        seq = SequenceGenerator(start=0xFFFE)
        self.assertEqual([seq.next() for _ in range(4)], [0xFFFE, 0xFFFF, 1, 2])

    def test_wrap_from_max_value(self) -> None:
        seq = SequenceGenerator(start=0xFFFF)
        self.assertEqual(seq.next(), 0xFFFF)
        self.assertEqual(seq.next(), 1)
        self.assertEqual(seq.next(), 2)

    def test_rejects_invalid_start_values(self) -> None:
        for bad in (0, -1, 0x10000, True, 1.0, "1", None):
            with self.subTest(start=bad):
                with self.assertRaises(ValueError):
                    SequenceGenerator(start=bad)


# ---------------------------------------------------------------------------
# 1e. Time sync builder
# ---------------------------------------------------------------------------


class TimeSyncTests(unittest.TestCase):
    def _tz_bytes(self, frame: bytes) -> bytes:
        return _value(frame)[7:10]

    def test_golden_payload_matches_capture(self) -> None:
        dt = datetime(
            2026, 11, 29, 17, 25, 56, tzinfo=timezone(timedelta(hours=-3))
        )
        self.assertEqual(build_time_sync(dt, seq=0x44), CAPTURED_TIME_SYNC_TX)

    def test_24h_vs_12h_flag(self) -> None:
        dt = datetime(2026, 11, 29, 17, 25, 56, tzinfo=timezone.utc)
        self.assertEqual(_value(build_time_sync(dt, is_24h=True))[6], 0x00)
        self.assertEqual(_value(build_time_sync(dt, is_24h=False))[6], 0x01)

    def test_timezone_offsets(self) -> None:
        base = datetime(2026, 1, 2, 3, 4, 5)
        cases = {
            timezone.utc: b"\x00\x00\x00",
            timezone(timedelta(hours=5, minutes=30)): b"\x00\x05\x1e",
            timezone(timedelta(hours=-3)): b"\x01\x03\x00",
            timezone(timedelta(hours=-3, minutes=-30)): b"\x01\x03\x1e",
            timezone(timedelta(hours=14)): b"\x00\x0e\x00",
        }
        for tz, expected in cases.items():
            with self.subTest(tz=str(tz)):
                frame = build_time_sync(base.replace(tzinfo=tz))
                self.assertEqual(self._tz_bytes(frame), expected)

    def test_naive_datetime_with_quarter_hour_override(self) -> None:
        naive = datetime(2026, 1, 2, 3, 4, 5)
        value = _value(build_time_sync(naive, tz_quarter_hours=-12))
        self.assertEqual(value[:6], bytes((26, 1, 2, 3, 4, 5)))
        self.assertEqual(value[6], 0x00)
        self.assertEqual(value[7:10], b"\x01\x03\x00")

    def test_quarter_hour_override_wins_over_aware_offset(self) -> None:
        dt = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        self.assertEqual(
            self._tz_bytes(build_time_sync(dt, tz_quarter_hours=32)),
            b"\x00\x08\x00",
        )
        self.assertEqual(
            self._tz_bytes(build_time_sync(dt, tz_quarter_hours=-12)),
            b"\x01\x03\x00",
        )

    def test_year_bounds(self) -> None:
        self.assertEqual(
            _value(build_time_sync(datetime(2000, 1, 1, tzinfo=timezone.utc)))[0],
            0,
        )
        self.assertEqual(
            _value(build_time_sync(datetime(2255, 1, 1, tzinfo=timezone.utc)))[0],
            255,
        )
        for year in (1999, 2256):
            with self.subTest(year=year):
                with self.assertRaisesRegex(ValueError, "Year"):
                    build_time_sync(datetime(year, 1, 1, tzinfo=timezone.utc))

    def test_rejects_invalid_quarter_hour_offsets(self) -> None:
        dt = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for bad in (-97, 97, True, 1.5, "0"):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    build_time_sync(dt, tz_quarter_hours=bad)

    def test_payload_is_always_ten_bytes(self) -> None:
        value = _value(build_time_sync(datetime(2026, 6, 15, 12, 0, 0,
                                               tzinfo=timezone.utc)))
        self.assertEqual(len(value), 10)


# ---------------------------------------------------------------------------
# 1f. Notification truncation and MTU safety
# ---------------------------------------------------------------------------


class NotificationTests(unittest.TestCase):
    def test_title_and_message_format(self) -> None:
        frame = build_notification("Meeting", "Stand-up in 5 minutes", seq=3)
        decoded = decode_frame(frame)
        self.assertEqual(decoded.cmd, CMD_NOTIFICATION)
        self.assertEqual(decoded.value[0], DEFAULT_NOTIFY_APP_TYPE)
        self.assertEqual(
            _notification_text(frame), "Meeting: Stand-up in 5 minutes"
        )

    def test_custom_app_type(self) -> None:
        frame = build_notification("T", "M", app_type=0x03, seq=1)
        self.assertEqual(_value(frame)[0], 0x03)

    def test_title_only_message_only_and_empty(self) -> None:
        self.assertEqual(_notification_text(build_notification("Title", "")), "Title")
        self.assertEqual(
            _notification_text(build_notification("", "Message")), "Message"
        )
        self.assertEqual(_notification_text(build_notification("", "")), "")
        self.assertEqual(
            _value(build_notification("", "")), bytes((DEFAULT_NOTIFY_APP_TYPE,))
        )

    def test_default_truncation_to_67_chars_with_ellipsis(self) -> None:
        title = "Reunião de planejamento"
        message = "x" * 500
        frame = build_notification(title, message)
        text = _notification_text(frame)

        self.assertEqual(len(text), DEFAULT_NOTIFY_MAX_CHARS)
        self.assertTrue(text.endswith("..."))
        self.assertTrue(text.startswith("Reunião de planejamento: "))
        self.assertLessEqual(len(frame), ATT_PAYLOAD_MTU)

    def test_custom_max_chars(self) -> None:
        frame = build_notification("T", "M" * 100, max_chars=20)
        text = _notification_text(frame)
        self.assertEqual(len(text), 20)
        self.assertTrue(text.endswith("..."))
        self.assertTrue(text.startswith("T: M"))

    def test_max_chars_zero_and_small_edges(self) -> None:
        self.assertEqual(_notification_text(build_notification("A", "B", max_chars=0)), "")
        self.assertEqual(
            _notification_text(build_notification("ABCDE", "FGHIJ", max_chars=1)),
            "A",
        )
        self.assertEqual(
            _notification_text(build_notification("ABCDE", "FGHIJ", max_chars=3)),
            "ABC",
        )

    def test_ascii_frame_hits_exact_mtu_limit(self) -> None:
        # 112 ASCII chars + "..." == 115 chars == 230 UTF-16LE bytes == 244-byte ATT payload.
        frame = build_notification("A" * 500, "", max_chars=500)
        text = _notification_text(frame)
        self.assertEqual(len(frame), ATT_PAYLOAD_MTU)
        self.assertEqual(len(text.encode("utf-16le")), ATT_PAYLOAD_MTU - 14)
        self.assertEqual(len(text), 115)
        self.assertTrue(text.endswith("..."))

    def test_title_plus_message_never_exceeds_mtu(self) -> None:
        frame = build_notification("A" * 100, "B" * 100, max_chars=500)
        text = _notification_text(frame)
        self.assertEqual(len(frame), ATT_PAYLOAD_MTU)
        self.assertEqual(len(text.encode("utf-16le")), ATT_PAYLOAD_MTU - 14)
        self.assertEqual(len(text), 115)
        self.assertTrue(text.endswith("..."))

    def test_emoji_truncation_never_splits_surrogate_pairs(self) -> None:
        frame = build_notification("😀" * 300, "🎉" * 300, max_chars=1000)
        value = _value(frame)
        text = value[1:].decode("utf-16le")

        self.assertLessEqual(len(frame), ATT_PAYLOAD_MTU)
        self.assertLessEqual(len(value) - 1, ATT_PAYLOAD_MTU - 14)
        self.assertTrue(text.endswith("..."))
        self.assertEqual(text.encode("utf-16le").decode("utf-16le"), text)
        self.assertLessEqual(set(text), {"😀", "🎉", ":", " ", "."})

    def test_accented_portuguese_text_round_trips(self) -> None:
        expected = "Ação: Notificação concluída — café ☕"
        frame = build_notification("Ação", "Notificação concluída — café ☕")
        self.assertEqual(_notification_text(frame), expected)
        self.assertLessEqual(len(frame), ATT_PAYLOAD_MTU)

    def test_truncation_respects_char_budget(self) -> None:
        for max_chars in (4, 5, 10, 67, 120):
            with self.subTest(max_chars=max_chars):
                text = _notification_text(
                    build_notification("Título", "ç" * 500, max_chars=max_chars)
                )
                self.assertLessEqual(len(text), max_chars)
                self.assertTrue(text.endswith("..."))

    def test_private_truncate_byte_budget_without_ellipsis_room(self) -> None:
        # Budgets < 6 bytes cannot fit the 6-byte UTF-16LE ellipsis; 6 bytes fits "...".
        self.assertEqual(_truncate_notification_text("😀" * 10, 100, 3), "")
        self.assertEqual(_truncate_notification_text("😀" * 10, 100, 5), "😀")
        self.assertEqual(_truncate_notification_text("😀" * 10, 100, 6), "...")
        self.assertEqual(_truncate_notification_text("abc", 100, 230), "abc")

    def test_rejects_invalid_app_type(self) -> None:
        for bad in (-1, 0x100, True, 1.5, "7"):
            with self.subTest(app_type=bad):
                with self.assertRaises(ValueError):
                    build_notification("T", "M", app_type=bad)

    def test_rejects_invalid_max_chars(self) -> None:
        for bad in (-1, 0x10000, True, 1.5, "67"):
            with self.subTest(max_chars=bad):
                with self.assertRaises(ValueError):
                    build_notification("T", "M", max_chars=bad)


# ---------------------------------------------------------------------------
# 1g. Immediate Alert (2a06)
# ---------------------------------------------------------------------------


class ImmediateAlertTests(unittest.TestCase):
    def test_valid_levels(self) -> None:
        self.assertEqual(build_immediate_alert(0), b"\x00")
        self.assertEqual(build_immediate_alert(1), b"\x01")
        self.assertEqual(build_immediate_alert(2), b"\x02")
        self.assertEqual(build_immediate_alert(), b"\x02")

    def test_rejects_invalid_levels(self) -> None:
        for bad in (-1, 3, 0x100, True, 1.0, "2", None):
            with self.subTest(level=bad):
                with self.assertRaises(ValueError):
                    build_immediate_alert(bad)


# ---------------------------------------------------------------------------
# 1h. Response parsers
# ---------------------------------------------------------------------------


class ResponseParserTests(unittest.TestCase):
    def test_battery_rejects_wrong_command(self) -> None:
        frame = decode_frame(build_handshake(seq=1))
        with self.assertRaisesRegex(ValueError, "Expected battery"):
            parse_battery_response(frame)

    def test_battery_rejects_short_value(self) -> None:
        frame = decode_frame(encode_frame(0x04, 0x40, b"\x64"))
        with self.assertRaisesRegex(ValueError, "too short"):
            parse_battery_response(frame)

    def test_battery_rejects_out_of_range_percentage(self) -> None:
        frame = decode_frame(encode_frame(0x04, 0x40, b"\x65\x00"))
        with self.assertRaisesRegex(ValueError, "out of range"):
            parse_battery_response(frame)

    def test_battery_discharging(self) -> None:
        frame = decode_frame(encode_frame(0x04, 0x40, b"\x2a\x00"))
        self.assertEqual(parse_battery_response(frame), (42, False))

    def test_handshake_rejects_wrong_command(self) -> None:
        frame = decode_frame(build_handshake(seq=1))
        with self.assertRaisesRegex(ValueError, "Expected handshake"):
            parse_handshake_response(frame)

    def test_handshake_rejects_short_value(self) -> None:
        frame = decode_frame(encode_frame(0x01, 0x13, b"\x01\x02\x03"))
        with self.assertRaisesRegex(ValueError, "too short"):
            parse_handshake_response(frame)

    def test_handshake_extra_bytes_are_reported(self) -> None:
        frame = decode_frame(
            encode_frame(0x01, 0x13, bytes.fromhex("01 17 61 04 00 4e ee aa bb"))
        )
        self.assertEqual(parse_handshake_response(frame)["extra_hex"], "aabb")


# ---------------------------------------------------------------------------
# 2a. BLE safety denylist
# ---------------------------------------------------------------------------


class BleSafetyDenylistTests(unittest.TestCase):
    OTA_CHAR_FULL = "0000ffd1-0000-1000-8000-00805f9b34fb"
    DFU_CHAR_FULL = "00006387-3c17-d293-8e48-14fe2e4da212"

    def test_denylist_contains_ota_and_dfu_services_and_shorts(self) -> None:
        self.assertIn(OTA_SERVICE_UUID.lower(), FORBIDDEN_WRITE_SERVICE_UUIDS)
        self.assertIn(DFU_SERVICE_UUID.lower(), FORBIDDEN_WRITE_SERVICE_UUIDS)
        for short in ("ffd1", "ffd2", "ffd8", "fff1", "fff2", "6387", "6487"):
            with self.subTest(short=short):
                self.assertIn(short, FORBIDDEN_WRITE_CHAR_SHORTS)
        for short in ("c1a1", "c1a2", "c1a3", "2a06", "2a19"):
            with self.subTest(short=short):
                self.assertNotIn(short, FORBIDDEN_WRITE_CHAR_SHORTS)

    def test_ota_writes_are_forbidden(self) -> None:
        cases = [
            ("d0ff", None),
            ("ffd1", None),
            ("ffd8", None),
            ("fff1", None),
            ("fff2", None),
            (self.OTA_CHAR_FULL, None),
            ("ffd1", OTA_SERVICE_UUID),
            ("c1a1", OTA_SERVICE_UUID),
            (OTA_SERVICE_UUID, None),
        ]
        for char, service in cases:
            with self.subTest(char=char, service=service):
                self.assertTrue(is_forbidden_write(char, service))

    def test_dfu_writes_are_forbidden(self) -> None:
        cases = [
            ("6287", None),
            ("6387", None),
            ("6487", None),
            (self.DFU_CHAR_FULL, None),
            ("6387", DFU_SERVICE_UUID),
            ("c1a1", DFU_SERVICE_UUID),
            (DFU_SERVICE_UUID, None),
        ]
        for char, service in cases:
            with self.subTest(char=char, service=service):
                self.assertTrue(is_forbidden_write(char, service))

    def test_normal_characteristics_are_allowed(self) -> None:
        for char in ("c1a1", "c1a2", "c1a3", "2a06", "2a19", "2a00", "fea1"):
            with self.subTest(char=char):
                self.assertFalse(is_forbidden_write(char))

    def test_client_refuses_ota_writes_without_bluez(self) -> None:
        client = WatchBLEClient()
        for ref in ("d0ff", "ffd1", "ffd8", "fff1", "fff2", self.OTA_CHAR_FULL):
            with self.subTest(ref=ref):
                with self.assertRaisesRegex(PermissionError, "SAFETY BLOCK"):
                    client._enqueue_write(ref, b"\x01")

    def test_client_refuses_dfu_writes_without_bluez(self) -> None:
        client = WatchBLEClient()
        for ref in ("6287", "6387", "6487", self.DFU_CHAR_FULL):
            with self.subTest(ref=ref):
                with self.assertRaisesRegex(PermissionError, "SAFETY BLOCK"):
                    client._enqueue_write(ref, b"\x01")

    def test_client_allows_normal_writes_while_disconnected(self) -> None:
        client = WatchBLEClient()
        self.assertFalse(client.connected)
        self.assertFalse(client._enqueue_write("c1a1", b"\x55"))
        self.assertFalse(client.send_notify("T", "M"))
        self.assertFalse(client.send_find())
        self.assertFalse(client.send_alert(2))
        self.assertFalse(client.sync_time())

    def test_client_alert_rejects_invalid_level(self) -> None:
        client = WatchBLEClient()
        with self.assertRaises(ValueError):
            client.send_alert(3)

    def test_denylist_is_case_and_whitespace_insensitive(self) -> None:
        self.assertTrue(is_forbidden_write(" FFD1 "))
        self.assertTrue(is_forbidden_write("0000FFD1-0000-1000-8000-00805F9B34FB"))
        self.assertTrue(is_forbidden_write("c1a1", OTA_SERVICE_UUID.upper()))


# ---------------------------------------------------------------------------
# 2b. Daemon + CLI round-trip over a temporary Unix socket
# ---------------------------------------------------------------------------


class StubBLEClient:
    """In-memory BLE client recording every command the daemon sends."""

    def __init__(self) -> None:
        self.connected = True
        self.paused = False
        self.calls: list[tuple[Any, ...]] = []

    def start(self) -> None:
        self.calls.append(("start",))

    def stop(self) -> None:
        self.calls.append(("stop",))

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "paused": self.paused,
            "rssi": -52,
            "battery_percent": 80,
            "battery_charging": True,
            "mtu": 247,
            "last_sync_at": None,
            "last_error": None,
        }

    def send_notify(self, title: str, message: str, app_type: int = 7) -> bool:
        self.calls.append(("notify", title, message, app_type))
        return self.connected

    def send_find(self, enabled: bool = True) -> bool:
        self.calls.append(("find", enabled))
        return self.connected

    def send_alert(self, level: int = 2) -> bool:
        self.calls.append(("alert", level))
        return self.connected

    def sync_time(self, dt: datetime | None = None) -> bool:
        self.calls.append(("sync_time", dt))
        return self.connected

    def pause(self) -> None:
        self.paused = True
        self.calls.append(("pause",))

    def resume(self) -> None:
        self.paused = False
        self.calls.append(("resume",))


class DaemonRpcTestBase(unittest.TestCase):
    """Run a real ``WatchDaemon`` GLib loop against a stubbed BLE client."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.socket_path = Path(self._tmp.name) / "watchd.sock"
        self.stub = StubBLEClient()
        self.now = 1_000_000.0
        self.daemon = WatchDaemon(
            socket_path=self.socket_path,
            ble_client=self.stub,
            clock=lambda: self.now,
        )
        self.loop = GLib.MainLoop()
        self._thread_errors: list[BaseException] = []
        self._thread = threading.Thread(target=self._run_daemon, daemon=True)
        self._thread.start()
        self.addCleanup(self._shutdown)
        self._wait_for_socket()

    def _run_daemon(self) -> None:
        try:
            self.daemon._loop = self.loop
            self.daemon.start()
            self.loop.run()
        except BaseException as exc:  # surfaced by _shutdown
            self._thread_errors.append(exc)

    def _wait_for_socket(self) -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self._thread_errors:
                self.fail(f"daemon thread failed: {self._thread_errors[0]!r}")
            if self.socket_path.exists():
                return
            time.sleep(0.005)
        self.fail("watchd socket did not appear within 5s")

    def _shutdown(self) -> None:
        try:
            self.daemon.stop()
        finally:
            if self.loop.is_running():
                self.loop.quit()
            self._thread.join(timeout=5)
        if self._thread_errors:
            raise self._thread_errors[0]

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["--socket", str(self.socket_path), *argv])
        return code, stdout.getvalue(), stderr.getvalue()

    def calls(self, name: str) -> list[tuple[Any, ...]]:
        return [call for call in self.stub.calls if call[0] == name]


class DaemonRpcTests(DaemonRpcTestBase):
    def test_status_round_trip(self) -> None:
        code, out, err = self.run_cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertIn("Connection:  connected", out)
        self.assertIn("-52 dBm", out)
        self.assertIn("80% (charging)", out)
        self.assertIn("Pomodoro:    idle", out)

    def test_status_json_round_trip(self) -> None:
        code, out, err = self.run_cli("status", "--json")
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertTrue(result["connected"])
        self.assertEqual(result["mtu"], 247)
        self.assertEqual(result["pomodoro"]["phase"], "idle")

    def test_notify_round_trip(self) -> None:
        code, out, err = self.run_cli(
            "notify", "Reunião", "Ação em 5 minutos", "--app-type", "3"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Notification queued", out)
        self.assertEqual(
            self.calls("notify"), [("notify", "Reunião", "Ação em 5 minutos", 3)]
        )

    def test_notify_default_app_type(self) -> None:
        code, _, err = self.run_cli("notify", "T", "M")
        self.assertEqual(code, 0, err)
        self.assertEqual(
            self.calls("notify"), [("notify", "T", "M", DEFAULT_NOTIFY_APP_TYPE)]
        )

    def test_sync_time_round_trip(self) -> None:
        code, out, err = self.run_cli("sync-time")
        self.assertEqual(code, 0, err)
        self.assertIn("Time sync queued for", out)

        sync_calls = self.calls("sync_time")
        self.assertEqual(len(sync_calls), 1)
        sent_dt = sync_calls[0][1]
        self.assertIsInstance(sent_dt, datetime)
        self.assertIsNotNone(sent_dt.tzinfo)
        self.assertIn(sent_dt.isoformat(timespec="seconds"), out)

    def test_pause_and_resume_round_trip(self) -> None:
        code, out, err = self.run_cli("pause")
        self.assertEqual(code, 0, err)
        self.assertIn("watchd paused", out)
        self.assertTrue(self.stub.paused)
        self.assertEqual(self.calls("pause"), [("pause",)])

        code, out, err = self.run_cli("status")
        self.assertEqual(code, 0, err)
        self.assertIn("Connection:  paused", out)

        code, out, err = self.run_cli("resume")
        self.assertEqual(code, 0, err)
        self.assertIn("watchd resumed", out)
        self.assertFalse(self.stub.paused)
        self.assertEqual(self.calls("resume"), [("resume",)])

        code, out, err = self.run_cli("status")
        self.assertEqual(code, 0, err)
        self.assertIn("Connection:  connected", out)

    def test_pomodoro_start_status_stop_round_trip(self) -> None:
        code, out, err = self.run_cli(
            "pomodoro", "start", "--work", "25", "--break", "5", "--cycles", "2"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Pomodoro started", out)
        self.assertIn("work · cycle 1/2 · 25:00 remaining", out)

        # The daemon forwards the "started" event to the watch.
        self.assertEqual(
            self.calls("notify"), [("notify", "Pomodoro", "Foco 1/2: 25m", 7)]
        )

        code, out, err = self.run_cli("pomodoro", "status")
        self.assertEqual(code, 0, err)
        self.assertIn("Pomodoro: work · cycle 1/2 · 25:00 remaining", out)

        code, out, err = self.run_cli("pomodoro", "stop")
        self.assertEqual(code, 0, err)
        # The real daemon returns a "stopped" event whose message is printed.
        self.assertIn("Pomodoro parado", out)
        self.assertIn("Pomodoro: idle", out)

        code, out, err = self.run_cli("pomodoro", "status")
        self.assertEqual(code, 0, err)
        self.assertIn("Pomodoro: idle", out)

    def test_pomodoro_json_round_trip(self) -> None:
        code, out, err = self.run_cli(
            "pomodoro", "start", "--work", "10", "--cycles", "1", "--json"
        )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["event"]["kind"], "started")
        self.assertEqual(result["pomodoro"]["work_minutes"], 10.0)
        self.assertEqual(result["pomodoro"]["total_cycles"], 1)
        self.assertEqual(result["pomodoro"]["remaining_seconds"], 600.0)

    def test_find_round_trip(self) -> None:
        code, out, err = self.run_cli("find")
        self.assertEqual(code, 0, err)
        self.assertIn("Find Watch queued", out)
        self.assertEqual(self.calls("find"), [("find", True)])

    def test_unknown_command_returns_daemon_error(self) -> None:
        with self.assertRaisesRegex(cli.WatchdError, "Unknown command"):
            cli.send_request(
                self.socket_path, {"cmd": "does_not_exist", "args": {}}
            )

    def test_invalid_notify_args_return_daemon_error(self) -> None:
        with self.assertRaisesRegex(cli.WatchdError, "must be strings"):
            cli.send_request(
                self.socket_path, {"cmd": "notify", "args": {"title": "T"}}
            )

    def test_malformed_json_line_is_rejected(self) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(str(self.socket_path))
            sock.sendall(b"this is not json\n")
            line = sock.makefile("rb").readline()
        response = json.loads(line)
        self.assertFalse(response["ok"])
        self.assertIn("error", response)

    def test_non_object_request_is_rejected(self) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(str(self.socket_path))
            sock.sendall(b"[1, 2, 3]\n")
            line = sock.makefile("rb").readline()
        response = json.loads(line)
        self.assertFalse(response["ok"])
        self.assertIn("JSON object", response["error"])

    def test_daemon_stop_removes_socket(self) -> None:
        self.daemon.stop()
        self.assertFalse(self.socket_path.exists())
        self.assertIn(("stop",), self.stub.calls)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()

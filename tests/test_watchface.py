"""Phase 3 unit tests for watchface binary packer, codec, and safe DFU uploader.

Everything here is 100% offline and deterministic: no Bluetooth adapter, D-Bus
daemon, or watch hardware is ever touched.

Covers:
* ``rtk_dfu_buffer_crc16`` against synthetic vectors and real captured values
  from ``docs/protocol_findings.md`` (buffer 0 ``0a f4 07 42 7e``, buffer 35
  ``0a 9c 07 cc a7``, and all 36 buffers if ``btsnoop_hci.log`` is present).
* Realtek Bee2 / RTL8762D AES-256-ECB transport encryption, key verification
  oracle, and full bit-for-bit round-trip of ``captured_watchface_2799.bin``.
* WearPro ``AA BB CC DD`` container & ``AA 55`` RGB565-BE raw/RLE sprite codec.
* Exact DFU buffer chunking math (2036B + N*2048B + tail, 240B ATT slices,
  cumulative offsets).
* Non-negotiable anti-brick guardrails: wrong ``image_id``, wrong ``ic_type``,
  low battery (<30%), oversized/empty packages, ``dry_run=True`` zero BLE
  writes, explicit ``confirm_image_id=0x2799`` opt-in, retry on CRC error,
  and mandatory ``0x03`` validation gate blocking ``0x04`` activation.

Run with::

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import struct
import unittest
from pathlib import Path
from typing import Callable

from PIL import Image

from watchface.packer import (
    ALLOWED_IC_TYPE,
    ALLOWED_IMAGE_ID,
    ATT_DATA_CHUNK_SIZE,
    CTRL_HEADER_SIZE,
    DEFAULT_CTRL_FLAG,
    ELEM_HOUR_HAND,
    ELEM_MINUTE_HAND,
    ELEM_PREVIEW,
    ELEM_STATIC,
    FIRST_BUFFER_SIZE,
    MAX_BUFFER_SIZE,
    MAX_PACKAGE_SIZE,
    PREVIEW_HEIGHT,
    PREVIEW_WIDTH,
    REALTEK_HEADER_SIZE,
    REALTEK_SDK_DEFAULT_OTA_KEY,
    WATCH_HEIGHT,
    WATCH_WIDTH,
    ImgCtrlHeader,
    InvalidPackageError,
    MissingOTAKeyError,
    UnsafeImageError,
    WatchfaceElement,
    aes_ecb_decrypt_packet,
    aes_ecb_encrypt_packet,
    build_buffer_check_packet,
    build_ctrl_header,
    build_realtek_header,
    chunk_for_dfu,
    compute_realtek_image_hash,
    decode_rle_row,
    decrypt_captured_dfu_stream,
    encode_rle_row,
    image_to_rgb565_be,
    pack_simple_watchface,
    pack_sprite_blob,
    pack_watchface_image,
    pack_watchface_payload,
    rgb565_be_to_image,
    rgb565_to_rgb888,
    rgb888_to_rgb565,
    rtk_dfu_buffer_crc16,
    unpack_sprite_blob,
    unpack_watchface_payload,
    validate_package,
    verify_ota_aes_key,
)
from watchface.uploader import (
    CHAR_BATTERY_LEVEL,
    CHAR_DFU_CONTROL,
    CHAR_DFU_DATA,
    CHAR_OTA_DEV_INFO,
    CHAR_OTA_ENTER,
    CHAR_OTA_IMAGE_VERSIONS,
    CHAR_OTA_MAC,
    CHAR_OTA_PROTOCOL_TYPE,
    DEFAULT_DRY_RUN_FFF1,
    DEFAULT_DRY_RUN_FFF3,
    DFU_OP_ACTIVATE_RESET,
    DFU_OP_BUFFER_CHECK,
    DFU_OP_CONN_PARAMS,
    DFU_OP_ENABLE_BUFFER_CHECK,
    DFU_OP_NOTIFY,
    DFU_OP_RECEIVE_FW,
    DFU_OP_REPORT_TARGET_INFO,
    DFU_OP_START,
    DFU_OP_VALIDATE,
    DFU_STATUS_CRC_ERROR,
    DFU_STATUS_OK,
    DFU_STATUS_OP_FAILED,
    MIN_BATTERY_PERCENT,
    DFUProtocolError,
    DFUTransportError,
    DFUValidationError,
    LowBatteryError,
    RealtekDFUUploader,
    UploadProgress,
    WrongICTypeError,
    build_activate_reset_cmd,
    build_conn_params_cmd,
    build_receive_fw_cmd,
    build_report_target_info_cmd,
    build_start_dfu_cmd,
    build_validate_fw_cmd,
    parse_battery_level,
    parse_dfu_notification,
    parse_fff1_device_info,
    parse_ota_protocol_type,
)

# ---------------------------------------------------------------------------
# Captured hardware constants from docs/protocol_findings.md
# ---------------------------------------------------------------------------

CAPTURED_BIN_PATH = Path("/tmp/wearpro_btsnoop/captured_watchface_2799.bin")
CAPTURED_BTSNOOP_PATH = Path("/tmp/wearpro_btsnoop/btsnoop_hci.log")

#: Encrypted 16B T_IMG_CTRL_HEADER_FORMAT sent in DFU cmd 0x01.
CAPTURED_START_DFU_CT = bytes.fromhex("66ec9e7191ff20d1effb9315ba2d6477")
#: Decrypted plaintext of CAPTURED_START_DFU_CT.
CAPTURED_START_DFU_PT = bytes.fromhex("09007019992700009c1b010000000000")
#: Repeating 16B ciphertext block (58x in MP header, encrypts 0xFF * 16).
CAPTURED_MP_PAD_CT = bytes.fromhex("bae323206d48f6a2fda714f7708ea793")
#: Captured d0ff/fff1 device info response.
CAPTURED_FFF1 = bytes.fromhex("09 01 00 07 00 08 00 00 f0 0f 00 00")
#: Captured d0ff/ffe0 image version table.
CAPTURED_FFE0 = bytes.fromhex("01 00 00 01 00 20 00 00 00 f0 0e 58 71 11 06 e8")
#: Captured BLE MAC bytes.
CAPTURED_MAC = bytes.fromhex("d9 7a 7b cd a0 10")


def _make_synthetic_package(
    *,
    width: int = 16,
    height: int = 16,
    compress: bool = True,
    ic_type: int = ALLOWED_IC_TYPE,
    image_id: int = ALLOWED_IMAGE_ID,
    crc16: int = 0,
    auth_hash: bytes | None = None,
) -> bytes:
    """Build a small valid watchface package for fast offline unit tests."""
    img = Image.new("RGB", (width, height), (20, 40, 60))
    for x in range(width):
        img.putpixel((x, x % height), (255, 128, 0))
    w, h, px = image_to_rgb565_be(img)
    elem = WatchfaceElement(
        element_type=ELEM_STATIC,
        x=0,
        y=0,
        width=w,
        height=h,
        rgb565_be=px,
        frame_count=1,
        compress=compress,
    )
    payload = pack_watchface_payload([elem])
    if ic_type == ALLOWED_IC_TYPE and image_id == ALLOWED_IMAGE_ID:
        return build_realtek_header(
            payload,
            ic_type=ic_type,
            image_id=image_id,
            crc16=crc16,
            auth_hash=auth_hash,
        ) + payload
    # Build raw tampered header directly when testing guardrail rejection.
    hdr = bytearray(b"\xff" * REALTEK_HEADER_SIZE)
    struct.pack_into("<BBHHHI", hdr, 0, ic_type, 0, DEFAULT_CTRL_FLAG, image_id, crc16, len(payload))
    return bytes(hdr) + payload


# ---------------------------------------------------------------------------
# Stateful offline MockDFUTransport (zero real BLE!)
# ---------------------------------------------------------------------------


class MockDFUTransport:
    """In-memory Realtek DFU watch simulator for offline state-machine tests."""

    def __init__(
        self,
        *,
        fff1: bytes = CAPTURED_FFF1,
        fff3: bytes = DEFAULT_DRY_RUN_FFF3,
        battery_pct: int = 90,
        negotiated_mtu: int = 247,
        validate_status: int = DFU_STATUS_OK,
        fail_crc_once_on_buffer: int | None = None,
        corrupt_ack_offset_on_buffer: int | None = None,
        resume_offset: int = 0,
    ) -> None:
        self.fff1 = fff1
        self.fff3 = fff3
        self.battery_pct = battery_pct
        self.negotiated_mtu = negotiated_mtu
        self.validate_status = validate_status
        self.fail_crc_once_on_buffer = fail_crc_once_on_buffer
        self.corrupt_ack_offset_on_buffer = corrupt_ack_offset_on_buffer
        self.resume_offset = resume_offset

        self.reads: list[str] = []
        self.writes: list[tuple[str, bytes, bool]] = []
        self.reconnected = False
        self.notifying = False
        self._notify_queue: list[bytes] = []
        self._current_buf = bytearray()
        self._cum_offset = 0
        self._buf_index = 0
        self._failed_crc_once_done = False

    def read_char(self, char_short: str) -> bytes:
        self.reads.append(char_short)
        if char_short == CHAR_OTA_DEV_INFO:
            return self.fff1
        if char_short == CHAR_OTA_PROTOCOL_TYPE:
            return self.fff3
        if char_short == CHAR_BATTERY_LEVEL:
            return bytes([self.battery_pct])
        if char_short == CHAR_OTA_MAC:
            return CAPTURED_MAC
        if char_short == CHAR_OTA_IMAGE_VERSIONS:
            return CAPTURED_FFE0
        raise KeyError(f"unexpected char read: {char_short}")

    def write_char(
        self, char_short: str, data: bytes, *, with_response: bool
    ) -> None:
        self.writes.append((char_short, bytes(data), with_response))
        if char_short == CHAR_OTA_ENTER:
            return
        if char_short == CHAR_DFU_DATA:
            self._current_buf.extend(data)
            return
        if char_short != CHAR_DFU_CONTROL:
            raise AssertionError(f"unexpected write char: {char_short}")

        op = data[0]
        if op == DFU_OP_ENABLE_BUFFER_CHECK:
            max_buf = struct.unpack_from("<H", self.fff1, 4)[0]
            self._notify_queue.append(
                bytes([DFU_OP_NOTIFY, op, DFU_STATUS_OK])
                + struct.pack("<HH", max_buf, self.negotiated_mtu)
            )
        elif op == DFU_OP_CONN_PARAMS:
            self._notify_queue.append(bytes([DFU_OP_NOTIFY, op, DFU_STATUS_OK]))
        elif op == DFU_OP_REPORT_TARGET_INFO:
            self._notify_queue.append(
                bytes([DFU_OP_NOTIFY, op, DFU_STATUS_OK])
                + struct.pack("<II", 0x00001000, self.resume_offset)
            )
        elif op == DFU_OP_START:
            self._notify_queue.append(bytes([DFU_OP_NOTIFY, op, DFU_STATUS_OK]))
        elif op == DFU_OP_RECEIVE_FW:
            _img_id, start_off = struct.unpack_from("<HI", data, 1)
            self._cum_offset = start_off
            self._current_buf.clear()
        elif op == DFU_OP_BUFFER_CHECK:
            exp_len, exp_crc = struct.unpack_from("<HH", data, 1)
            actual_len = len(self._current_buf)
            actual_crc = rtk_dfu_buffer_crc16(self._current_buf)
            self._current_buf.clear()

            if (
                self.fail_crc_once_on_buffer == self._buf_index
                and not self._failed_crc_once_done
            ):
                self._failed_crc_once_done = True
                self._notify_queue.append(
                    bytes([DFU_OP_NOTIFY, op, DFU_STATUS_CRC_ERROR])
                    + struct.pack("<I", self._cum_offset)
                )
            elif actual_len != exp_len or actual_crc != exp_crc:
                self._notify_queue.append(
                    bytes([DFU_OP_NOTIFY, op, DFU_STATUS_CRC_ERROR])
                    + struct.pack("<I", self._cum_offset)
                )
            else:
                self._cum_offset += actual_len
                reported_off = (
                    self._cum_offset + 4
                    if self.corrupt_ack_offset_on_buffer == self._buf_index
                    else self._cum_offset
                )
                self._buf_index += 1
                self._notify_queue.append(
                    bytes([DFU_OP_NOTIFY, op, DFU_STATUS_OK])
                    + struct.pack("<I", reported_off)
                )
        elif op == DFU_OP_VALIDATE:
            self._notify_queue.append(
                bytes([DFU_OP_NOTIFY, op, self.validate_status])
            )
        elif op == DFU_OP_ACTIVATE_RESET:
            pass
        else:
            raise AssertionError(f"unexpected DFU opcode 0x{op:02x}")

    def start_notify(
        self, char_short: str, callback: Callable[[bytes], None]
    ) -> None:
        self.notifying = True

    def stop_notify(self, char_short: str) -> None:
        self.notifying = False

    def wait_for_notify(self, char_short: str, timeout_s: float = 5.0) -> bytes:
        if not self._notify_queue:
            raise DFUTransportError("no notification queued in MockDFUTransport")
        return self._notify_queue.pop(0)

    def wait_for_dfu_reconnect(self, timeout_s: float = 15.0) -> None:
        self.reconnected = True

    def negotiate_mtu(self, target_mtu: int = 247) -> int:
        return self.negotiated_mtu


# ---------------------------------------------------------------------------
# 1. CRC-16 & Captured Wire Verification Tests
# ---------------------------------------------------------------------------


class TestRtkDfuBufferCrc16(unittest.TestCase):
    """Verify Realtek DFU word-XOR CRC-16 on synthetic & captured buffers."""

    def test_synthetic_vectors(self) -> None:
        self.assertEqual(rtk_dfu_buffer_crc16(b""), 0x0000)
        self.assertEqual(rtk_dfu_buffer_crc16(b"\xab"), 0xAB00)
        self.assertEqual(rtk_dfu_buffer_crc16(b"\x12\x34"), 0x1234)
        self.assertEqual(rtk_dfu_buffer_crc16(b"\x12\x34\x12\x34"), 0x0000)
        self.assertEqual(rtk_dfu_buffer_crc16(b"\x12\x34\x56\x78"), 0x1234 ^ 0x5678)
        self.assertEqual(
            rtk_dfu_buffer_crc16(b"\x12\x34\x56"), (0x1234 ^ 0x5600) & 0xFFFF
        )
        self.assertEqual(rtk_dfu_buffer_crc16(b"\xff" * 2048), 0x0000)

    def test_build_buffer_check_packet_wire_format(self) -> None:
        # 2 bytes: len=0x0002 -> 02 00, crc=0x1234 -> 34 12
        self.assertEqual(
            build_buffer_check_packet(b"\x12\x34"),
            bytes.fromhex("0a 02 00 34 12"),
        )

    @unittest.skipUnless(
        CAPTURED_BIN_PATH.is_file(),
        "captured_watchface_2799.bin not present on host",
    )
    def test_captured_watchface_buffer_0_and_35_crcs(self) -> None:
        raw = CAPTURED_BIN_PATH.read_bytes()
        self.assertEqual(len(raw), 73616)

        # Buffer 0: bytes [0..2036] -> wire 0a f4 07 42 7e (docs/protocol_findings.md)
        buf0 = raw[0:FIRST_BUFFER_SIZE]
        self.assertEqual(len(buf0), 2036)
        self.assertEqual(rtk_dfu_buffer_crc16(buf0), 0x7E42)
        self.assertEqual(
            build_buffer_check_packet(buf0),
            bytes.fromhex("0a f4 07 42 7e"),
        )

        # Buffer 1: bytes [2036..4084] -> wire 0a 00 08 c8 76
        buf1 = raw[FIRST_BUFFER_SIZE : FIRST_BUFFER_SIZE + MAX_BUFFER_SIZE]
        self.assertEqual(len(buf1), 2048)
        self.assertEqual(rtk_dfu_buffer_crc16(buf1), 0x76C8)
        self.assertEqual(
            build_buffer_check_packet(buf1),
            bytes.fromhex("0a 00 08 c8 76"),
        )

        # Buffer 35 (last): bytes [71668..73616] -> wire 0a 9c 07 cc a7
        buf35 = raw[FIRST_BUFFER_SIZE + 34 * MAX_BUFFER_SIZE :]
        self.assertEqual(len(buf35), 1948)
        self.assertEqual(rtk_dfu_buffer_crc16(buf35), 0xA7CC)
        self.assertEqual(
            build_buffer_check_packet(buf35),
            bytes.fromhex("0a 9c 07 cc a7"),
        )

    @unittest.skipUnless(
        CAPTURED_BIN_PATH.is_file() and CAPTURED_BTSNOOP_PATH.is_file(),
        "captured btsnoop_hci.log / captured_watchface_2799.bin not present",
    )
    def test_all_36_captured_buffer_checks_match_btsnoop(self) -> None:
        from tools.parse_btsnoop import decode_att, parse_btsnoop

        raw = CAPTURED_BIN_PATH.read_bytes()
        decoded = decode_att(parse_btsnoop(CAPTURED_BTSNOOP_PATH))
        captured_checks = [
            f.payload
            for f in decoded.frames
            if f.conn_handle == 0x0004
            and f.handle == 0x0012
            and f.opcode == 0x12
            and len(f.payload) == 5
            and f.payload[0] == 0x0A
        ]
        self.assertEqual(len(captured_checks), 36)

        pos = 0
        for idx, wire_cmd in enumerate(captured_checks):
            limit = FIRST_BUFFER_SIZE if idx == 0 else MAX_BUFFER_SIZE
            buf = raw[pos : pos + limit]
            self.assertEqual(
                build_buffer_check_packet(buf),
                wire_cmd,
                f"mismatch on captured buffer {idx}",
            )
            pos += len(buf)
        self.assertEqual(pos, len(raw))


# ---------------------------------------------------------------------------
# 2. Realtek OTA AES-256-ECB Crypto & Captured Image Round-Trip Tests
# ---------------------------------------------------------------------------


class TestOtaAesCryptoAndCaptureRoundTrip(unittest.TestCase):
    """Verify AES-256-ECB key oracle, partial-block framing, and full capture."""

    def test_key_verification_oracle(self) -> None:
        self.assertTrue(
            verify_ota_aes_key(
                REALTEK_SDK_DEFAULT_OTA_KEY,
                CAPTURED_START_DFU_CT,
                CAPTURED_MP_PAD_CT,
            )
        )
        self.assertFalse(
            verify_ota_aes_key(bytes(32), CAPTURED_START_DFU_CT, CAPTURED_MP_PAD_CT)
        )
        self.assertFalse(
            verify_ota_aes_key(None, CAPTURED_START_DFU_CT, CAPTURED_MP_PAD_CT)
        )
        self.assertFalse(
            verify_ota_aes_key(b"short", CAPTURED_START_DFU_CT, CAPTURED_MP_PAD_CT)
        )

    def test_decrypted_start_dfu_header_and_mp_padding(self) -> None:
        pt_hdr = aes_ecb_decrypt_packet(
            CAPTURED_START_DFU_CT, REALTEK_SDK_DEFAULT_OTA_KEY
        )
        self.assertEqual(pt_hdr, CAPTURED_START_DFU_PT)
        ctrl = ImgCtrlHeader.from_bytes(pt_hdr)
        self.assertEqual(ctrl.ic_type, 0x09)
        self.assertEqual(ctrl.secure_version, 0x00)
        self.assertEqual(ctrl.ctrl_flag, 0x1970)
        self.assertEqual(ctrl.image_id, 0x2799)
        self.assertEqual(ctrl.crc16, 0x0000)
        self.assertEqual(ctrl.payload_len, 72604)
        self.assertEqual(ctrl.total_image_size, 73628)

        pt_pad = aes_ecb_decrypt_packet(
            CAPTURED_MP_PAD_CT, REALTEK_SDK_DEFAULT_OTA_KEY
        )
        self.assertEqual(pt_pad, b"\xff" * 16)

    def test_partial_16b_packet_tail_remains_plaintext(self) -> None:
        # 20 bytes = 16B encrypted + 4B plaintext tail (matches Realtek aes_mode)
        plain = bytes(range(20))
        ct = aes_ecb_encrypt_packet(plain, REALTEK_SDK_DEFAULT_OTA_KEY)
        self.assertEqual(len(ct), 20)
        self.assertNotEqual(ct[:16], plain[:16])
        self.assertEqual(ct[16:], plain[16:])
        self.assertEqual(
            aes_ecb_decrypt_packet(ct, REALTEK_SDK_DEFAULT_OTA_KEY), plain
        )

        # Packets shorter than 16 bytes pass through unmodified
        tiny = b"\x01\x02\x03\x04"
        self.assertEqual(
            aes_ecb_encrypt_packet(tiny, REALTEK_SDK_DEFAULT_OTA_KEY), tiny
        )

    def test_missing_or_invalid_aes_key_raises(self) -> None:
        with self.assertRaises(MissingOTAKeyError):
            aes_ecb_encrypt_packet(bytes(16), None)
        with self.assertRaises(MissingOTAKeyError):
            aes_ecb_decrypt_packet(bytes(16), None)
        with self.assertRaises(MissingOTAKeyError):
            aes_ecb_encrypt_packet(bytes(16), bytes(16))  # AES-128 rejected
        with self.assertRaises(MissingOTAKeyError):
            aes_ecb_encrypt_packet(bytes(16), bytes(31))

    @unittest.skipUnless(
        CAPTURED_BIN_PATH.is_file(),
        "captured_watchface_2799.bin not present on host",
    )
    def test_captured_watchface_full_decrypt_audit_and_bit_exact_repack(self) -> None:
        raw_stream = CAPTURED_BIN_PATH.read_bytes()
        plaintext_img = decrypt_captured_dfu_stream(
            CAPTURED_START_DFU_CT,
            raw_stream,
            aes_key=REALTEK_SDK_DEFAULT_OTA_KEY,
        )
        self.assertEqual(len(plaintext_img), 73628)

        audit = validate_package(plaintext_img, raise_on_unsafe=True)
        self.assertTrue(audit.valid, f"unexpected audit errors: {audit.errors}")
        self.assertEqual(audit.ic_type, 0x09)
        self.assertEqual(audit.image_id, 0x2799)
        self.assertEqual(audit.element_count, 12)
        self.assertTrue(audit.has_watchface_magic)
        self.assertTrue(audit.auth_hash_present)
        self.assertEqual(audit.warnings, ())
        self.assertEqual(
            compute_realtek_image_hash(plaintext_img).hex(),
            "062410b665a9d2a5cee0b95c2c4092889c6bf524c893a95f37645d078a1063c5",
        )
        self.assertEqual(
            compute_realtek_image_hash(plaintext_img).hex(),
            audit.auth_hash_hex,
        )
        self.assertEqual(audit.buffer_count, 36)
        self.assertEqual(audit.packet_count, 324)

        parsed = unpack_watchface_payload(plaintext_img[REALTEK_HEADER_SIZE:])
        self.assertEqual(parsed.element_count, 12)
        # Verify analog hand pivots prove 240x284 center (120, 142)
        hour_elems = [e for e in parsed.elements if e.element_type == ELEM_HOUR_HAND]
        min_elems = [e for e in parsed.elements if e.element_type == ELEM_MINUTE_HAND]
        self.assertEqual(len(hour_elems), 1)
        self.assertEqual(len(min_elems), 1)
        self.assertEqual(hour_elems[0].pivot, (120, 142))
        self.assertEqual(min_elems[0].pivot, (120, 142))
        self.assertFalse(hour_elems[0].compress)
        self.assertFalse(min_elems[0].compress)
        # Verify preview thumbnail is 168x200 RLE
        previews = [e for e in parsed.elements if e.element_type == ELEM_PREVIEW]
        self.assertEqual(len(previews), 1)
        self.assertEqual((previews[0].width, previews[0].height), (PREVIEW_WIDTH, PREVIEW_HEIGHT))
        self.assertTrue(previews[0].compress)
        # Elements 5 and 6 share the same digit font blob
        self.assertEqual(parsed.elements[6].shared_blob_index, 5)

        # Bit-for-bit wire re-encryption verification!
        start_ct, chunks = chunk_for_dfu(
            plaintext_img, aes_key=REALTEK_SDK_DEFAULT_OTA_KEY, encrypt=True
        )
        self.assertEqual(start_ct, CAPTURED_START_DFU_CT)
        self.assertEqual(len(chunks), 36)
        self.assertEqual(b"".join(c.wire_bytes for c in chunks), raw_stream)
        self.assertEqual(chunks[0].crc16, 0x7E42)
        self.assertEqual(chunks[-1].crc16, 0xA7CC)
        self.assertEqual(chunks[-1].end_offset, 73628)


# ---------------------------------------------------------------------------
# 3. RGB565, RLE & Watchface Container Packer Tests
# ---------------------------------------------------------------------------


class TestWatchfacePackerAndCodec(unittest.TestCase):
    """Verify RGB565-BE, RLE row codec, sprite blobs, and container packing."""

    def test_rgb565_conversions(self) -> None:
        self.assertEqual(rgb888_to_rgb565(0, 0, 0), 0x0000)
        self.assertEqual(rgb888_to_rgb565(255, 255, 255), 0xFFFF)
        self.assertEqual(rgb888_to_rgb565(255, 0, 0), 0xF800)
        self.assertEqual(rgb888_to_rgb565(0, 255, 0), 0x07E0)
        self.assertEqual(rgb888_to_rgb565(0, 0, 255), 0x001F)
        # Neutral 50% gray verified from captured hub sprite (0x8410 BE)
        r, g, b = rgb565_to_rgb888(0x8410)
        self.assertTrue(125 <= r <= 135 and 125 <= g <= 135 and 125 <= b <= 135)

    def test_rle_row_round_trip_various_patterns(self) -> None:
        rows = [
            [0x0000],  # 1px
            [0x1234, 0x5678, 0x9ABC],  # all literals
            [0x0000] * 18,  # short repeat (<=31, bit15=0)
            [0x630B] * 118,  # long repeat (>=32, bit15=1)
            [0x0000] * 18 + [0x10A2, 0x4228, 0x5AEA] + [0x630B] * 118 + [0x0000] * 29,
            [0xF800] * 1100,  # exceeds 1023 max single run -> splits cleanly
            [i & 0xFFFF for i in range(240)],  # full-width gradient literals
        ]
        for row in rows:
            enc = encode_rle_row(row)
            dec, end_pos = decode_rle_row(enc, 0, len(row))
            self.assertEqual(dec, row)
            self.assertEqual(end_pos, len(enc))

    def test_sprite_blob_rle_deduplication_and_raw_round_trip(self) -> None:
        # 20x10 image with only 2 distinct scanlines -> strong row deduplication
        row_a = b"".join(struct.pack(">H", 0x0000) for _ in range(20))
        row_b = b"".join(struct.pack(">H", 0xF800) for _ in range(20))
        pixels = (row_a + row_b) * 5

        rle_blob = pack_sprite_blob(20, 10, pixels, compress=True)
        raw_blob = pack_sprite_blob(20, 10, pixels, compress=False)
        self.assertLess(len(rle_blob), len(raw_blob))

        dec_rle = unpack_sprite_blob(rle_blob)
        dec_raw = unpack_sprite_blob(raw_blob)
        self.assertTrue(dec_rle.compressed)
        self.assertFalse(dec_raw.compressed)
        self.assertEqual(dec_rle.rgb565_be, pixels)
        self.assertEqual(dec_raw.rgb565_be, pixels)

    def test_pack_simple_watchface_full_round_trip(self) -> None:
        bg = Image.new("RGB", (WATCH_WIDTH, WATCH_HEIGHT), (8, 12, 24))
        for y in range(40, 100):
            for x in range(60, 180):
                bg.putpixel((x, y), (248, 112, 0))

        pkg = pack_simple_watchface(bg, compress=True)
        audit = validate_package(pkg, raise_on_unsafe=True)
        self.assertTrue(audit.valid, f"unexpected errors: {audit.errors}")
        self.assertEqual(audit.ic_type, ALLOWED_IC_TYPE)
        self.assertEqual(audit.image_id, ALLOWED_IMAGE_ID)
        self.assertEqual(audit.element_count, 2)
        self.assertEqual(audit.total_size, len(pkg))

        parsed = unpack_watchface_payload(pkg[REALTEK_HEADER_SIZE:])
        self.assertEqual(parsed.elements[0].element_type, ELEM_STATIC)
        self.assertEqual((parsed.elements[0].width, parsed.elements[0].height), (WATCH_WIDTH, WATCH_HEIGHT))
        self.assertEqual(parsed.elements[1].element_type, ELEM_PREVIEW)
        self.assertEqual((parsed.elements[1].width, parsed.elements[1].height), (PREVIEW_WIDTH, PREVIEW_HEIGHT))

        # Reconstructed background image matches RGB565-quantized original
        _, _, expected_bg_565 = image_to_rgb565_be(bg)
        self.assertEqual(parsed.elements[0].rgb565_be, expected_bg_565)
        rebuilt_img = rgb565_be_to_image(WATCH_WIDTH, WATCH_HEIGHT, parsed.elements[0].rgb565_be)
        self.assertEqual(rebuilt_img.size, (WATCH_WIDTH, WATCH_HEIGHT))

    def test_invalid_containers_rejected(self) -> None:
        with self.assertRaises(InvalidPackageError):
            pack_watchface_payload([])
        with self.assertRaises(InvalidPackageError):
            unpack_watchface_payload(b"BAD!" + bytes(60))
        with self.assertRaises(InvalidPackageError):
            unpack_sprite_blob(b"\x00\x00" + bytes(14))
        with self.assertRaises(InvalidPackageError):
            pack_simple_watchface(Image.new("RGB", (WATCH_WIDTH + 1, WATCH_HEIGHT)))


# ---------------------------------------------------------------------------
# 4. Buffer Chunking Math Tests
# ---------------------------------------------------------------------------


class TestBufferChunkingMath(unittest.TestCase):
    """Verify exact 2036B + N*2048B + tail chunking and 240B ATT slices."""

    def test_chunking_exact_boundaries(self) -> None:
        # Test small (1 buffer), boundary-crossing (2 buffers), and multi-buffer packages
        for dims in ((16, 16), (48, 48), (120, 120)):
            pkg = _make_synthetic_package(width=dims[0], height=dims[1], compress=False)
            start_blk, chunks = chunk_for_dfu(
                pkg, aes_key=REALTEK_SDK_DEFAULT_OTA_KEY, encrypt=True
            )
            self.assertEqual(len(start_blk), 16)
            stream_len = len(pkg) - CTRL_HEADER_SIZE
            self.assertEqual(sum(c.length for c in chunks), stream_len)

            # Check buffer sizes and contiguous cumulative offsets
            expected_off = CTRL_HEADER_SIZE
            for idx, chunk in enumerate(chunks):
                self.assertEqual(chunk.index, idx)
                self.assertEqual(chunk.start_offset, expected_off)
                max_len = FIRST_BUFFER_SIZE if idx == 0 else MAX_BUFFER_SIZE
                if idx < len(chunks) - 1:
                    self.assertEqual(chunk.length, max_len)
                else:
                    self.assertGreater(chunk.length, 0)
                    self.assertLessEqual(chunk.length, max_len)
                self.assertEqual(chunk.end_offset, expected_off + chunk.length)
                # Every ATT packet <= 240B and concatenates to wire_bytes
                for p_idx, pkt in enumerate(chunk.packets):
                    if p_idx < len(chunk.packets) - 1:
                        self.assertEqual(len(pkt), ATT_DATA_CHUNK_SIZE)
                    else:
                        self.assertGreater(len(pkt), 0)
                        self.assertLessEqual(len(pkt), ATT_DATA_CHUNK_SIZE)
                self.assertEqual(b"".join(chunk.packets), chunk.wire_bytes)
                self.assertEqual(
                    chunk.buffer_check_cmd,
                    build_buffer_check_packet(chunk.wire_bytes),
                )
                expected_off = chunk.end_offset

            self.assertEqual(expected_off, len(pkg))
            # First buffer always reaches 0x0800 when total_size >= 2048
            if len(pkg) >= MAX_BUFFER_SIZE:
                self.assertEqual(chunks[0].length, FIRST_BUFFER_SIZE)
                self.assertEqual(chunks[0].end_offset, MAX_BUFFER_SIZE)

    def test_chunking_encrypt_false_vs_missing_key(self) -> None:
        pkg = _make_synthetic_package(width=32, height=32, compress=False)
        with self.assertRaises(MissingOTAKeyError):
            chunk_for_dfu(pkg, aes_key=None, encrypt=True)

        start_pt, chunks_pt = chunk_for_dfu(pkg, aes_key=None, encrypt=False)
        self.assertEqual(start_pt, pkg[:12] + b"\x00\x00\x00\x00")
        self.assertEqual(b"".join(c.wire_bytes for c in chunks_pt), pkg[12:])


# ---------------------------------------------------------------------------
# 5. Anti-Brick Guardrails & Safe DFU Uploader Tests
# ---------------------------------------------------------------------------


class TestAntiBrickGuardrails(unittest.TestCase):
    """Verify every anti-brick invariant across packer.py and uploader.py."""

    def test_reject_dangerous_image_ids_everywhere(self) -> None:
        dangerous_ids = (
            0x0000,
            0x2790,  # OTA header
            0x2791,  # Secure boot / FSBL
            0x2792,  # ROM patch
            0x2793,  # App image
            0x2794,  # App data 1
            0x2798,  # Adjacent slot
            0x279A,  # Adjacent slot
            0xFFFF,
            True,  # bool must never pass as int
        )
        for bad_id in dangerous_ids:
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(UnsafeImageError):
                    build_ctrl_header(100, image_id=bad_id)  # type: ignore[arg-type]
                with self.assertRaises(UnsafeImageError):
                    ImgCtrlHeader(0x09, 0, DEFAULT_CTRL_FLAG, bad_id, 0, 100).to_bytes()  # type: ignore[arg-type]
                with self.assertRaises(UnsafeImageError):
                    build_realtek_header(b"x" * 64, image_id=bad_id)  # type: ignore[arg-type]
                with self.assertRaises(UnsafeImageError):
                    build_report_target_info_cmd(bad_id)  # type: ignore[arg-type]
                with self.assertRaises(UnsafeImageError):
                    build_receive_fw_cmd(bad_id)  # type: ignore[arg-type]
                with self.assertRaises(UnsafeImageError):
                    build_validate_fw_cmd(bad_id)  # type: ignore[arg-type]

                if isinstance(bad_id, int) and not isinstance(bad_id, bool):
                    bad_pkg = _make_synthetic_package(image_id=bad_id)
                    report = validate_package(bad_pkg, raise_on_unsafe=False)
                    self.assertFalse(report.valid)
                    self.assertTrue(any("unsafe image_id" in e for e in report.errors))
                    with self.assertRaises(UnsafeImageError):
                        validate_package(bad_pkg, raise_on_unsafe=True)
                    with self.assertRaises(UnsafeImageError):
                        chunk_for_dfu(bad_pkg)
                    with self.assertRaises(UnsafeImageError):
                        RealtekDFUUploader().upload(bad_pkg, dry_run=True)

    def test_reject_wrong_ic_type_in_package_and_preflight(self) -> None:
        for bad_ic in (0x00, 0x05, 0x08, 0x0A, 0xFF):
            with self.subTest(bad_ic=bad_ic):
                with self.assertRaises(UnsafeImageError):
                    build_ctrl_header(100, ic_type=bad_ic)

                bad_pkg = _make_synthetic_package(ic_type=bad_ic)
                with self.assertRaises(UnsafeImageError):
                    validate_package(bad_pkg, raise_on_unsafe=True)

                # Valid package against watch reporting wrong ic_type in d0ff/fff1
                good_pkg = _make_synthetic_package()
                bad_fff1 = bytes([bad_ic]) + CAPTURED_FFF1[1:]
                transport = MockDFUTransport(fff1=bad_fff1, battery_pct=90)
                uploader = RealtekDFUUploader(transport)
                with self.assertRaises(WrongICTypeError):
                    uploader.upload(good_pkg, dry_run=True)
                self.assertEqual(transport.writes, [])

    def test_reject_low_battery_and_accept_30_percent_boundary(self) -> None:
        pkg = _make_synthetic_package()

        with self.assertRaises(UnsafeImageError):
            RealtekDFUUploader(min_battery_percent=MIN_BATTERY_PERCENT - 1)

        for low_pct in (0, 10, 29):
            transport = MockDFUTransport(battery_pct=low_pct)
            uploader = RealtekDFUUploader(transport)
            with self.assertRaises(LowBatteryError):
                uploader.upload(pkg, dry_run=True)
            self.assertEqual(transport.writes, [])

        # Exactly 30% passes pre-flight
        ok_transport = MockDFUTransport(battery_pct=30)
        res = RealtekDFUUploader(ok_transport).upload(pkg, dry_run=True)
        self.assertTrue(res.preflight.passed)
        self.assertEqual(res.preflight.battery_percent, 30)
        self.assertEqual(ok_transport.writes, [])

    def test_reject_empty_truncated_and_oversized_packages(self) -> None:
        for bad_pkg in (b"", b"\x09\x00\x70\x19", bytes(100)):
            with self.assertRaises(UnsafeImageError):
                validate_package(bad_pkg, raise_on_unsafe=True)

        # Oversized package (> MAX_PACKAGE_SIZE)
        huge = bytearray(MAX_PACKAGE_SIZE + 16)
        struct.pack_into(
            "<BBHHHI",
            huge,
            0,
            ALLOWED_IC_TYPE,
            0,
            DEFAULT_CTRL_FLAG,
            ALLOWED_IMAGE_ID,
            0,
            len(huge) - REALTEK_HEADER_SIZE,
        )
        with self.assertRaises(UnsafeImageError):
            validate_package(bytes(huge), raise_on_unsafe=True)
        with self.assertRaises(UnsafeImageError):
            RealtekDFUUploader().upload(bytes(huge), dry_run=True)

    def test_dry_run_is_default_and_performs_zero_ble_writes(self) -> None:
        pkg = _make_synthetic_package(width=48, height=48, compress=False)
        transport = MockDFUTransport(battery_pct=85)
        progress_events: list[UploadProgress] = []

        # Note: omitting dry_run MUST default to dry_run=True!
        res = RealtekDFUUploader(transport).upload(
            pkg, on_progress=progress_events.append
        )
        self.assertTrue(res.dry_run)
        self.assertFalse(res.activated)
        self.assertEqual(res.ble_writes_performed, 0)
        self.assertEqual(transport.writes, [])
        self.assertFalse(transport.reconnected)
        self.assertFalse(transport.notifying)
        # Pre-flight read-only checks ran on transport
        self.assertIn(CHAR_OTA_DEV_INFO, transport.reads)
        self.assertIn(CHAR_BATTERY_LEVEL, transport.reads)
        # All 18 plan records (step 0 + steps 1..17) are planned and marked not executed
        self.assertEqual(len(res.steps), 18)
        self.assertTrue(all(not s.executed for s in res.steps))
        self.assertEqual(len(res.transfer_log), res.buffer_count)
        self.assertTrue(all(e.simulated for e in res.transfer_log))
        self.assertEqual(len(progress_events), res.buffer_count)
        self.assertAlmostEqual(progress_events[-1].percent, 100.0)

    def test_live_upload_requires_explicit_confirm_image_id_and_transport(self) -> None:
        pkg = _make_synthetic_package()
        transport = MockDFUTransport(battery_pct=90)
        uploader = RealtekDFUUploader(transport)

        for bad_confirm in (None, 0x2790, 0x0000, True):
            with self.assertRaises(UnsafeImageError):
                uploader.upload(
                    pkg,
                    dry_run=False,
                    confirm_image_id=bad_confirm,  # type: ignore[arg-type]
                )
        self.assertEqual(transport.writes, [])

        # dry_run=False without transport raises DFUTransportError
        with self.assertRaises(DFUTransportError):
            RealtekDFUUploader(None).upload(
                pkg, dry_run=False, confirm_image_id=ALLOWED_IMAGE_ID
            )

    def test_aes_enabled_device_with_missing_key_aborts_before_writes(self) -> None:
        pkg = _make_synthetic_package()
        transport = MockDFUTransport(fff1=CAPTURED_FFF1, battery_pct=90)
        with self.assertRaises(MissingOTAKeyError):
            RealtekDFUUploader(transport).upload(
                pkg,
                dry_run=False,
                confirm_image_id=ALLOWED_IMAGE_ID,
                aes_key=None,
            )
        self.assertEqual(transport.writes, [])


# ---------------------------------------------------------------------------
# 6. Full 17-Step DFU State Machine & Error-Handling Tests (Mocked)
# ---------------------------------------------------------------------------


class TestRealtekDFUStateMachine(unittest.TestCase):
    """Exercise the complete 17-step DFU state machine against MockDFUTransport."""

    def test_full_17_step_live_upload_against_mock_transport(self) -> None:
        pkg = _make_synthetic_package(width=48, height=48, compress=False)
        transport = MockDFUTransport(battery_pct=90)
        progress: list[UploadProgress] = []

        res = RealtekDFUUploader(transport).upload(
            pkg,
            dry_run=False,
            confirm_image_id=ALLOWED_IMAGE_ID,
            aes_key=REALTEK_SDK_DEFAULT_OTA_KEY,
            on_progress=progress.append,
        )
        self.assertFalse(res.dry_run)
        self.assertTrue(res.activated)
        self.assertTrue(transport.reconnected)
        self.assertFalse(transport.notifying)  # cleaned up in finally
        self.assertEqual(res.ble_writes_performed, len(transport.writes))
        self.assertGreater(res.ble_writes_performed, 0)
        self.assertEqual(len(res.transfer_log), res.buffer_count)
        self.assertTrue(all(not e.simulated for e in res.transfer_log))
        self.assertEqual(res.transfer_log[-1].ack_offset, len(pkg))
        self.assertEqual(progress[-1].step, "activated")

        # Verify exact control wire sequence matches docs/protocol_findings.md Section 5.2
        self.assertEqual(transport.writes[0], (CHAR_OTA_ENTER, b"\x01", False))
        ctrl_writes = [
            payload
            for char, payload, with_rsp in transport.writes
            if char == CHAR_DFU_CONTROL and with_rsp
        ]
        self.assertEqual(ctrl_writes[0], bytes([DFU_OP_ENABLE_BUFFER_CHECK]))
        self.assertEqual(ctrl_writes[1], bytes.fromhex("07 06 00 11 00 00 00 f4 01"))
        self.assertEqual(ctrl_writes[2], bytes.fromhex("06 99 27"))
        self.assertEqual(ctrl_writes[3][0], DFU_OP_START)
        self.assertEqual(len(ctrl_writes[3]), 17)
        self.assertEqual(ctrl_writes[4], bytes.fromhex("02 99 27 0c 00 00 00"))
        # Next N control writes are 0x0a buffer checks
        buf_checks = ctrl_writes[5 : 5 + res.buffer_count]
        self.assertTrue(all(len(c) == 5 and c[0] == DFU_OP_BUFFER_CHECK for c in buf_checks))
        # Followed by 0x03 99 27 (Validate) and 0x04 (Activate & Reset)
        self.assertEqual(ctrl_writes[-2], bytes.fromhex("03 99 27"))
        self.assertEqual(ctrl_writes[-1], bytes([DFU_OP_ACTIVATE_RESET]))

    def test_transient_buffer_crc_error_retries_and_succeeds(self) -> None:
        pkg = _make_synthetic_package(width=48, height=48, compress=False)
        transport = MockDFUTransport(battery_pct=90, fail_crc_once_on_buffer=1)

        res = RealtekDFUUploader(transport).upload(
            pkg,
            dry_run=False,
            confirm_image_id=ALLOWED_IMAGE_ID,
            aes_key=REALTEK_SDK_DEFAULT_OTA_KEY,
        )
        self.assertTrue(res.activated)
        # Buffer 1 logged two entries: attempt 1 CRC error, attempt 2 OK
        buf1_entries = [e for e in res.transfer_log if e.buffer_index == 1]
        self.assertEqual(len(buf1_entries), 2)
        self.assertEqual(buf1_entries[0].ack_status, DFU_STATUS_CRC_ERROR)
        self.assertEqual(buf1_entries[0].attempt, 1)
        self.assertEqual(buf1_entries[1].ack_status, DFU_STATUS_OK)
        self.assertEqual(buf1_entries[1].attempt, 2)

    def test_validation_failure_blocks_activate_reset_opcode_04(self) -> None:
        """CRITICAL ANTI-BRICK TEST: if 0x03 fails, 0x04 MUST NEVER BE SENT."""
        pkg = _make_synthetic_package(width=32, height=32, compress=False)
        transport = MockDFUTransport(
            battery_pct=90, validate_status=DFU_STATUS_OP_FAILED
        )

        with self.assertRaises(DFUValidationError):
            RealtekDFUUploader(transport).upload(
                pkg,
                dry_run=False,
                confirm_image_id=ALLOWED_IMAGE_ID,
                aes_key=REALTEK_SDK_DEFAULT_OTA_KEY,
            )

        # Verify cmd 0x03 WAS sent, and cmd 0x04 was NEVER sent!
        ctrl_ops = [
            payload[0]
            for char, payload, _ in transport.writes
            if char == CHAR_DFU_CONTROL
        ]
        self.assertIn(DFU_OP_VALIDATE, ctrl_ops)
        self.assertNotIn(DFU_OP_ACTIVATE_RESET, ctrl_ops)

    def test_ack_offset_mismatch_aborts_before_validate_and_activate(self) -> None:
        pkg = _make_synthetic_package(width=48, height=48, compress=False)
        transport = MockDFUTransport(battery_pct=90, corrupt_ack_offset_on_buffer=0)
        with self.assertRaises(DFUProtocolError):
            RealtekDFUUploader(transport).upload(
                pkg,
                dry_run=False,
                confirm_image_id=ALLOWED_IMAGE_ID,
            )
        ctrl_ops = [
            payload[0]
            for char, payload, _ in transport.writes
            if char == CHAR_DFU_CONTROL
        ]
        self.assertNotIn(DFU_OP_VALIDATE, ctrl_ops)
        self.assertNotIn(DFU_OP_ACTIVATE_RESET, ctrl_ops)

    def test_low_mtu_or_nonzero_resume_offset_aborts_safely(self) -> None:
        pkg = _make_synthetic_package()

        t_mtu = MockDFUTransport(battery_pct=90, negotiated_mtu=23)
        with self.assertRaises(DFUProtocolError):
            RealtekDFUUploader(t_mtu).upload(
                pkg, dry_run=False, confirm_image_id=ALLOWED_IMAGE_ID
            )

        t_res = MockDFUTransport(battery_pct=90, resume_offset=2048)
        with self.assertRaises(DFUProtocolError):
            RealtekDFUUploader(t_res).upload(
                pkg, dry_run=False, confirm_image_id=ALLOWED_IMAGE_ID
            )

    def test_characteristic_and_command_parsers(self) -> None:
        info = parse_fff1_device_info(DEFAULT_DRY_RUN_FFF1)
        self.assertEqual(info.ic_type, 0x09)
        self.assertEqual(info.spec_version, 0x01)
        self.assertEqual(info.ota_mode, 0x07)
        self.assertTrue(info.buffer_check_enabled)
        self.assertTrue(info.aes_enabled)
        self.assertEqual(info.aes_mode, 1)
        self.assertEqual(info.max_buffer_size, 2048)
        self.assertEqual(info.image_indicator, 0x00000FF0)

        self.assertEqual(parse_battery_level(b"\x5a"), 90)
        self.assertEqual(parse_ota_protocol_type(b"\x12\x00"), 0x0012)
        self.assertEqual(
            parse_dfu_notification(bytes.fromhex("10 09 01 00 08 f7 00"), 0x09),
            (0x01, bytes.fromhex("00 08 f7 00")),
        )
        self.assertEqual(
            build_conn_params_cmd(),
            bytes.fromhex("07 06 00 11 00 00 00 f4 01"),
        )
        self.assertEqual(
            build_start_dfu_cmd(CAPTURED_START_DFU_CT),
            bytes([0x01]) + CAPTURED_START_DFU_CT,
        )
        self.assertEqual(build_activate_reset_cmd(), b"\x04")

        with self.assertRaises(DFUProtocolError):
            parse_battery_level(b"\x65")  # > 100%
        with self.assertRaises(DFUProtocolError):
            parse_dfu_notification(b"\x10\x07\x01", expected_opcode=0x09)

    @unittest.skipUnless(
        CAPTURED_BIN_PATH.is_file(),
        "captured_watchface_2799.bin not present on host",
    )
    def test_plan_captured_stream_dry_run_matches_capture(self) -> None:
        raw_stream = CAPTURED_BIN_PATH.read_bytes()
        uploader = RealtekDFUUploader()  # no transport -> pure offline dry-run
        res = uploader.plan_captured_stream(
            CAPTURED_START_DFU_CT,
            raw_stream,
            aes_key=REALTEK_SDK_DEFAULT_OTA_KEY,
        )
        self.assertTrue(res.dry_run)
        self.assertFalse(res.activated)
        self.assertEqual(res.ble_writes_performed, 0)
        self.assertEqual(res.image_id, 0x2799)
        self.assertEqual(res.ic_type, 0x09)
        self.assertEqual(res.total_size, 73628)
        self.assertEqual(res.buffer_count, 36)
        self.assertEqual(res.packet_count, 324)
        self.assertEqual(res.transfer_log[0].length, 2036)
        self.assertEqual(res.transfer_log[0].crc16, 0x7E42)
        self.assertEqual(res.transfer_log[0].end_offset, 0x000800)
        self.assertEqual(res.transfer_log[-1].length, 1948)
        self.assertEqual(res.transfer_log[-1].crc16, 0xA7CC)
        self.assertEqual(res.transfer_log[-1].end_offset, 0x011F9C)

    def test_live_upload_tolerates_immediate_reset_disconnect_on_0x04(self) -> None:
        pkg = _make_synthetic_package()
        transport = MockDFUTransport()
        orig_write = transport.write_char

        def _write_with_reset_on_0x04(
            char_short: str, data: bytes, *, with_response: bool
        ) -> None:
            if char_short == CHAR_DFU_CONTROL and data == b"\x04":
                transport.writes.append((char_short, bytes(data), with_response))
                raise RuntimeError("Operation failed with ATT error: 0x0e")
            orig_write(char_short, data, with_response=with_response)

        transport.write_char = _write_with_reset_on_0x04  # type: ignore[method-assign]
        uploader = RealtekDFUUploader(transport=transport)
        res = uploader.upload(
            pkg,
            aes_key=REALTEK_SDK_DEFAULT_OTA_KEY,
            dry_run=False,
            confirm_image_id=ALLOWED_IMAGE_ID,
        )
        self.assertTrue(res.activated)
        self.assertIn("device reset immediately on 0x04", res.steps[-1].note)


if __name__ == "__main__":
    unittest.main()

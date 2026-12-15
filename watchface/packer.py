"""Realtek RTL8762D / WearPro ``c63C2`` watchface packer, codec, and validator.

Implements the complete binary specification documented in
``docs/watchface_format.md`` and ``docs/protocol_findings.md``:

* Realtek 12-byte ``T_IMG_CTRL_HEADER_FORMAT`` and 1024-byte image header.
* Strict anti-brick allowlist enforcing ``ic_type == 0x09`` and
  ``image_id == 0x2799`` (watchface/custom dial slot ONLY).
* Realtek DFU buffer check checksum (``rtk_dfu_buffer_crc16``, 36/36 capture
  verified) and exact DFU buffer/ATT packet chunking (2036B + N*2048B + tail,
  240B ATT Write Command slices).
* Pluggable AES-256-ECB per-ATT-packet transport encryption (matching the
  captured Realtek Bee2/RTL8762 SDK key by default, with ``MissingOTAKeyError``
  if encryption is required without a valid 32-byte key).
* WearPro ``AA BB CC DD`` watchface container builder/parser and ``AA 55``
  RGB565 Big-Endian raw & row-indexed RLE sprite encoder/decoder.

Nothing in this module touches Bluetooth or talks to hardware.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from typing import Any, Sequence

from watchctl.config import WATCH_IC_TYPE

__all__ = [
    # Safety & format constants
    "ALLOWED_IC_TYPE",
    "ALLOWED_IMAGE_ID",
    "REALTEK_HEADER_SIZE",
    "CTRL_HEADER_SIZE",
    "START_DFU_HEADER_SIZE",
    "DEFAULT_CTRL_FLAG",
    "DEFAULT_HEADER_UUID",
    "DEFAULT_HEADER_VER_WORD",
    "AUTH_HASH_OFFSET",
    "AUTH_HASH_SIZE",
    "WATCHFACE_MAGIC",
    "WATCHFACE_HEADER_SIZE",
    "WATCHFACE_DESC_SIZE",
    "SPRITE_MAGIC",
    "SPRITE_FLAG_RAW",
    "SPRITE_FLAG_RLE",
    "WATCH_WIDTH",
    "WATCH_HEIGHT",
    "PREVIEW_WIDTH",
    "PREVIEW_HEIGHT",
    "MAX_BUFFER_SIZE",
    "FIRST_BUFFER_SIZE",
    "ATT_DATA_CHUNK_SIZE",
    "MIN_PACKAGE_SIZE",
    "MAX_PACKAGE_SIZE",
    "AES_KEY_SIZE",
    "REALTEK_SDK_DEFAULT_OTA_KEY",
    # Element types
    "ELEM_STATIC",
    "ELEM_BATTERY",
    "ELEM_HOUR_HAND",
    "ELEM_HOUR_TENS",
    "ELEM_HOUR_UNITS",
    "ELEM_MINUTE_HAND",
    "ELEM_MINUTE_TENS",
    "ELEM_MINUTE_UNITS",
    "ELEM_SECOND_HAND",
    "ELEM_SECOND_TENS",
    "ELEM_SECOND_UNITS",
    "ELEM_COLON_BLINK",
    "ELEM_WEEKDAY",
    "ELEM_MONTH",
    "ELEM_DATE_SMALL",
    "ELEM_DAY",
    "ELEM_DIGITS_LARGE",
    "ELEM_HEART_RATE",
    "ELEM_STEPS",
    "ELEM_PREVIEW",
    # Exceptions
    "PackerError",
    "UnsafeImageError",
    "MissingOTAKeyError",
    "InvalidPackageError",
    # Data structures
    "ImgCtrlHeader",
    "SpriteBlob",
    "WatchfaceElement",
    "ParsedWatchface",
    "DFUBufferChunk",
    "PackageAuditReport",
    # Checksum & crypto
    "rtk_dfu_buffer_crc16",
    "compute_realtek_image_hash",
    "build_buffer_check_packet",
    "aes_ecb_encrypt_packet",
    "aes_ecb_decrypt_packet",
    "verify_ota_aes_key",
    # Header & RGB565 / RLE / container helpers
    "build_ctrl_header",
    "build_realtek_header",
    "rgb888_to_rgb565",
    "rgb565_to_rgb888",
    "image_to_rgb565_be",
    "rgb565_be_to_image",
    "encode_rle_row",
    "decode_rle_row",
    "pack_sprite_blob",
    "unpack_sprite_blob",
    "pack_watchface_payload",
    "unpack_watchface_payload",
    "pack_watchface_image",
    "pack_simple_watchface",
    # DFU chunking, decryption & validation
    "chunk_for_dfu",
    "decrypt_captured_dfu_stream",
    "validate_package",
]

# ---------------------------------------------------------------------------
# Anti-brick & binary layout constants
# ---------------------------------------------------------------------------

#: Only permitted Realtek IC type (``0x09`` = RTL8762D / Bee2 family).
ALLOWED_IC_TYPE: int = WATCH_IC_TYPE  # 0x09

#: Only permitted Realtek DFU image ID (watchface / custom dial resource slot).
#: All firmware/bootloader/patch/system IDs are unconditionally rejected.
ALLOWED_IMAGE_ID: int = 0x2799

REALTEK_HEADER_SIZE: int = 1024  # 0x0400
CTRL_HEADER_SIZE: int = 12  # 0x0C (T_IMG_CTRL_HEADER_FORMAT)
START_DFU_HEADER_SIZE: int = 16  # 0x10 (12B ctrl_header + 4B zero pad)

#: Observed ``ctrl_flag`` on c63C2 watchface images:
#: xip=0, enc=0, load_when_boot=0, enc_load=0, enc_key_select=7,
#: not_ready=0, not_obsolete=1, integrity_check_en_in_boot=0, bits 11..12=1.
DEFAULT_CTRL_FLAG: int = 0x1970

#: Observed 16-byte UUID at header offset ``0x000C`` (RFC 4122 v1 UUID).
DEFAULT_HEADER_UUID: bytes = bytes.fromhex("1d6a69f12f38ea1182a767370a3ca32e")

#: Observed version/attribute word at header offset ``0x0060``.
DEFAULT_HEADER_VER_WORD: int = 0x60000000

#: Offset and size of ``T_AUTH_HEADER_FORMAT.image_hash`` in the 1024B header.
AUTH_HASH_OFFSET: int = 0x0174
AUTH_HASH_SIZE: int = 32

#: Watchface container layout constants (starting at image offset 0x0400).
WATCHFACE_MAGIC: bytes = b"\xaa\xbb\xcc\xdd"
WATCHFACE_HEADER_SIZE: int = 64
WATCHFACE_DESC_SIZE: int = 64

#: Sprite blob header magic (wire bytes ``AA 55``, u16le ``0x55AA``).
SPRITE_MAGIC: int = 0x55AA
SPRITE_HEADER_SIZE: int = 16
SPRITE_FLAG_RAW: int = 0
SPRITE_FLAG_RLE: int = 1

#: Verified c63C2 display & preview dimensions.
WATCH_WIDTH: int = 240
WATCH_HEIGHT: int = 284
PREVIEW_WIDTH: int = 168
PREVIEW_HEIGHT: int = 200

#: Realtek DFU framing parameters (verified on c63C2, MTU=247, max_buf=2048).
MAX_BUFFER_SIZE: int = 2048
FIRST_BUFFER_SIZE: int = MAX_BUFFER_SIZE - CTRL_HEADER_SIZE  # 2036 (0x07F4)
ATT_DATA_CHUNK_SIZE: int = 240

#: Conservative package size guardrails (anti-brick cap: 1 MiB max).
MIN_PACKAGE_SIZE: int = REALTEK_HEADER_SIZE + WATCHFACE_HEADER_SIZE  # 1088
MAX_PACKAGE_SIZE: int = 1024 * 1024  # 1 MiB

#: AES-256 key length in bytes.
AES_KEY_SIZE: int = 32

#: Realtek Bee2 / RTL8762 SDK default OTA AES-256 key verified against
#: ``/tmp/wearpro_btsnoop/captured_watchface_2799.bin`` (36/36 buffers).
REALTEK_SDK_DEFAULT_OTA_KEY: bytes = bytes.fromhex(
    "4e46f8c5092b29e29a971a0cd1f610fb1f6763df807a7e70960d4cd3118e601a"
)

# Hardware-verified WearPro c63C2 watchface element type IDs (capture + live probe).
ELEM_STATIC: int = 0x01
ELEM_BATTERY: int = 0x04
ELEM_HOUR_HAND: int = 0x05
ELEM_HOUR_TENS: int = 0x06
ELEM_HOUR_UNITS: int = 0x07
ELEM_MINUTE_HAND: int = 0x08
ELEM_MINUTE_TENS: int = 0x09
ELEM_MINUTE_UNITS: int = 0x0A
ELEM_SECOND_HAND: int = 0x0B
ELEM_SECOND_TENS: int = 0x0C
ELEM_SECOND_UNITS: int = 0x0D
ELEM_COLON_BLINK: int = 0x0E
ELEM_WEEKDAY: int = 0x10
ELEM_MONTH: int = 0x12
ELEM_DATE_SMALL: int = ELEM_MONTH  # backward-compatible alias
ELEM_DAY: int = 0x14
ELEM_DIGITS_LARGE: int = ELEM_DAY  # backward-compatible alias
ELEM_HEART_RATE: int = 0x15
ELEM_STEPS: int = 0x16
ELEM_PREVIEW: int = 0x1B

_MAX_RLE_LONG: int = 1023  # 10-bit field (0x03FF)
_MAX_RLE_SHORT: int = 31  # 5-bit field (0x001F)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class PackerError(ValueError):
    """Base error for watchface packing, parsing, and validation failures."""


class UnsafeImageError(PackerError):
    """Raised when an anti-brick safety invariant is violated.

    Examples: ``image_id != 0x2799``, ``ic_type != 0x09``, oversized package,
    or truncated header.
    """


class MissingOTAKeyError(PackerError):
    """Raised when AES-256 transport crypto is requested without a valid key."""


class InvalidPackageError(PackerError):
    """Raised when watchface container, sprite blob, or RLE data is malformed."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _require_uint(name: str, value: int, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PackerError(f"{name} must be an integer, got {type(value).__name__}")
    if not (lo <= value <= hi):
        raise PackerError(f"{name} must be in {lo}..{hi}, got {value}")
    return value


def _require_safe_target(ic_type: int, image_id: int) -> None:
    if isinstance(ic_type, bool) or not isinstance(ic_type, int) or ic_type != ALLOWED_IC_TYPE:
        raise UnsafeImageError(
            f"refusing unsafe ic_type={ic_type!r}: only ic_type=0x{ALLOWED_IC_TYPE:02x} "
            "(RTL8762D) is permitted"
        )
    if isinstance(image_id, bool) or not isinstance(image_id, int) or image_id != ALLOWED_IMAGE_ID:
        raise UnsafeImageError(
            f"refusing unsafe image_id={image_id!r}: only watchface slot "
            f"image_id=0x{ALLOWED_IMAGE_ID:04x} is permitted (firmware/bootloader IDs blocked)"
        )


def _require_aes_key(aes_key: bytes | None) -> bytes:
    if aes_key is None:
        raise MissingOTAKeyError(
            "OTA transport encryption requires a 32-byte AES-256 key; supply "
            "aes_key=REALTEK_SDK_DEFAULT_OTA_KEY or a device-specific 32-byte key"
        )
    if not isinstance(aes_key, (bytes, bytearray, memoryview)):
        raise MissingOTAKeyError(
            f"aes_key must be bytes-like, got {type(aes_key).__name__}"
        )
    key = bytes(aes_key)
    if len(key) != AES_KEY_SIZE:
        raise MissingOTAKeyError(
            f"AES-256 key must be exactly {AES_KEY_SIZE} bytes, got {len(key)}"
        )
    return key


def _make_aes_ecb_cipher(key: bytes):
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:  # pragma: no cover - cryptography installed on host
        raise MissingOTAKeyError(
            "cryptography library is required for AES-256-ECB OTA encryption"
        ) from exc
    return Cipher(algorithms.AES(key), modes.ECB())


# ---------------------------------------------------------------------------
# Checksum & AES-256-ECB transport crypto
# ---------------------------------------------------------------------------


def compute_realtek_image_hash(image: bytes) -> bytes:
    """Compute Realtek RTL8762D (``ic_type=0x09``) ``auth.image_hash`` (SHA-256).

    Hashes the plaintext image excluding:
    * ``0x0000..0x000B`` (12B ``T_IMG_CTRL_HEADER_FORMAT``)
    * ``0x0074..0x0193`` (288B ``image_signature[256]`` + ``image_hash[32]``)

    Verified bit-for-bit against the captured WearPro ``0x2799`` watchface
    (``062410b665a9d2a5cee0b95c2c4092889c6bf524c893a95f37645d078a1063c5``).
    """
    raw = bytes(image)
    if len(raw) < REALTEK_HEADER_SIZE:
        raise InvalidPackageError(
            f"image too short for auth.image_hash: {len(raw)} < {REALTEK_HEADER_SIZE}"
        )
    return hashlib.sha256(raw[0x000C:0x0074] + raw[0x0194:]).digest()


def rtk_dfu_buffer_crc16(buf: bytes) -> int:
    """Compute Realtek DFU buffer check CRC-16 (16-bit BE word XOR).

    Verified against 36/36 captured ``0x0a`` buffer check commands in
    ``docs/protocol_findings.md`` (e.g. buffer 0 ``0x7e42``, buffer 35 ``0xa7cc``).
    """
    data = bytes(buf)
    crc = 0
    for i in range(0, len(data) - 1, 2):
        crc ^= (data[i] << 8) | data[i + 1]
    if len(data) & 1:
        crc ^= data[-1] << 8
    return crc & 0xFFFF


def build_buffer_check_packet(buf: bytes) -> bytes:
    """Build the 5-byte Realtek DFU ``0x0a`` buffer check control command."""
    length = len(buf)
    if length > 0xFFFF:
        raise PackerError(f"DFU buffer too large for uint16 length: {length}")
    return bytes([0x0A]) + struct.pack("<HH", length, rtk_dfu_buffer_crc16(buf))


def aes_ecb_encrypt_packet(data: bytes, aes_key: bytes | None) -> bytes:
    """Encrypt one ATT packet using Realtek Bee2 AES-256-ECB rules.

    Only complete 16-byte blocks are encrypted; any trailing ``len(data) % 16``
    bytes are appended verbatim as plaintext.
    """
    key = _require_aes_key(aes_key)
    raw = bytes(data)
    n16 = (len(raw) // 16) * 16
    if n16 == 0:
        return raw
    enc = _make_aes_ecb_cipher(key).encryptor()
    return enc.update(raw[:n16]) + enc.finalize() + raw[n16:]


def aes_ecb_decrypt_packet(data: bytes, aes_key: bytes | None) -> bytes:
    """Decrypt one ATT packet using Realtek Bee2 AES-256-ECB rules."""
    key = _require_aes_key(aes_key)
    raw = bytes(data)
    n16 = (len(raw) // 16) * 16
    if n16 == 0:
        return raw
    dec = _make_aes_ecb_cipher(key).decryptor()
    return dec.update(raw[:n16]) + dec.finalize() + raw[n16:]


def verify_ota_aes_key(
    aes_key: bytes | None,
    encrypted_start_dfu_header: bytes,
    encrypted_padding_block: bytes | None = None,
) -> bool:
    """Verification oracle testing a candidate 32-byte AES-256 key.

    Confirms the decrypted 16B ``0x01`` Start DFU header has
    ``ic_type == 0x09``, ``image_id == 0x2799``, zero trailing 4B pad, and
    (if provided) that ``encrypted_padding_block`` decrypts to all-``0xFF`` or
    all-``0x00``.
    """
    if len(encrypted_start_dfu_header) != START_DFU_HEADER_SIZE:
        return False
    try:
        pt_hdr = aes_ecb_decrypt_packet(encrypted_start_dfu_header, aes_key)
    except MissingOTAKeyError:
        return False
    if pt_hdr[0] != ALLOWED_IC_TYPE:
        return False
    if struct.unpack_from("<H", pt_hdr, 4)[0] != ALLOWED_IMAGE_ID:
        return False
    if pt_hdr[12:16] != b"\x00\x00\x00\x00":
        return False
    if encrypted_padding_block is not None:
        if len(encrypted_padding_block) != 16:
            return False
        pt_pad = aes_ecb_decrypt_packet(encrypted_padding_block, aes_key)
        if pt_pad not in (b"\xff" * 16, b"\x00" * 16):
            return False
    return True


# ---------------------------------------------------------------------------
# Realtek T_IMG_CTRL_HEADER_FORMAT & 1024B Image Header
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ImgCtrlHeader:
    """12-byte Realtek ``T_IMG_CTRL_HEADER_FORMAT`` structure (``<BBHHHI``)."""

    ic_type: int
    secure_version: int
    ctrl_flag: int
    image_id: int
    crc16: int
    payload_len: int

    @property
    def xip(self) -> bool:
        return bool(self.ctrl_flag & (1 << 0))

    @property
    def enc(self) -> bool:
        return bool(self.ctrl_flag & (1 << 1))

    @property
    def load_when_boot(self) -> bool:
        return bool(self.ctrl_flag & (1 << 2))

    @property
    def enc_load(self) -> bool:
        return bool(self.ctrl_flag & (1 << 3))

    @property
    def enc_key_select(self) -> int:
        return (self.ctrl_flag >> 4) & 0x07

    @property
    def not_ready(self) -> bool:
        return bool(self.ctrl_flag & (1 << 7))

    @property
    def not_obsolete(self) -> bool:
        return bool(self.ctrl_flag & (1 << 8))

    @property
    def integrity_check_en_in_boot(self) -> bool:
        return bool(self.ctrl_flag & (1 << 9))

    @property
    def total_image_size(self) -> int:
        return REALTEK_HEADER_SIZE + self.payload_len

    def to_bytes(self) -> bytes:
        """Pack to 12 bytes, hard-rejecting any unsafe ``ic_type``/``image_id``."""
        _require_safe_target(self.ic_type, self.image_id)
        _require_uint("secure_version", self.secure_version, 0, 0xFF)
        _require_uint("ctrl_flag", self.ctrl_flag, 0, 0xFFFF)
        _require_uint("crc16", self.crc16, 0, 0xFFFF)
        _require_uint("payload_len", self.payload_len, 1, MAX_PACKAGE_SIZE - REALTEK_HEADER_SIZE)
        return struct.pack(
            "<BBHHHI",
            self.ic_type,
            self.secure_version,
            self.ctrl_flag,
            self.image_id,
            self.crc16,
            self.payload_len,
        )

    def to_start_dfu_block(
        self,
        *,
        aes_key: bytes | None = REALTEK_SDK_DEFAULT_OTA_KEY,
        encrypt: bool = True,
    ) -> bytes:
        """Build the 16-byte payload for DFU cmd ``0x01`` (Start DFU)."""
        block = self.to_bytes() + b"\x00\x00\x00\x00"
        if encrypt:
            return aes_ecb_encrypt_packet(block, aes_key)
        return block

    @classmethod
    def from_bytes(cls, data: bytes) -> ImgCtrlHeader:
        """Parse 12-byte ``T_IMG_CTRL_HEADER_FORMAT`` without filtering unsafe IDs.

        Callers that act on the header must still validate ``ic_type`` and
        ``image_id`` (see :func:`validate_package`).
        """
        if len(data) < CTRL_HEADER_SIZE:
            raise InvalidPackageError(
                f"data too short for T_IMG_CTRL_HEADER_FORMAT: {len(data)} < {CTRL_HEADER_SIZE}"
            )
        ic_type, sec_ver, ctrl_flag, img_id, crc16, payload_len = struct.unpack_from(
            "<BBHHHI", data, 0
        )
        return cls(
            ic_type=ic_type,
            secure_version=sec_ver,
            ctrl_flag=ctrl_flag,
            image_id=img_id,
            crc16=crc16,
            payload_len=payload_len,
        )


def build_ctrl_header(
    payload_len: int,
    *,
    ic_type: int = ALLOWED_IC_TYPE,
    image_id: int = ALLOWED_IMAGE_ID,
    secure_version: int = 0,
    ctrl_flag: int = DEFAULT_CTRL_FLAG,
    crc16: int = 0,
) -> ImgCtrlHeader:
    """Construct and safety-validate a 12-byte ``T_IMG_CTRL_HEADER_FORMAT``."""
    _require_safe_target(ic_type, image_id)
    if isinstance(payload_len, bool) or not isinstance(payload_len, int) or payload_len <= 0:
        raise UnsafeImageError(f"payload_len must be a positive integer, got {payload_len!r}")
    if REALTEK_HEADER_SIZE + payload_len > MAX_PACKAGE_SIZE:
        raise UnsafeImageError(
            f"image size {REALTEK_HEADER_SIZE + payload_len} exceeds safety limit "
            f"MAX_PACKAGE_SIZE={MAX_PACKAGE_SIZE}"
        )
    header = ImgCtrlHeader(
        ic_type=ic_type,
        secure_version=secure_version,
        ctrl_flag=ctrl_flag,
        image_id=image_id,
        crc16=crc16,
        payload_len=payload_len,
    )
    # Force full field range validation immediately.
    header.to_bytes()
    return header


def build_realtek_header(
    payload: bytes,
    *,
    ic_type: int = ALLOWED_IC_TYPE,
    image_id: int = ALLOWED_IMAGE_ID,
    secure_version: int = 0,
    ctrl_flag: int = DEFAULT_CTRL_FLAG,
    crc16: int = 0,
    uuid: bytes = DEFAULT_HEADER_UUID,
    ver_word: int = DEFAULT_HEADER_VER_WORD,
    auth_hash: bytes | None = None,
) -> bytes:
    """Build a 1024-byte Realtek RTL8762D image header for ``payload``.

    Enforces ``ic_type == 0x09``, ``image_id == 0x2799``, and package size
    bounds before returning the header bytes.
    """
    if len(uuid) != 16:
        raise PackerError(f"header uuid must be 16 bytes, got {len(uuid)}")
    _require_uint("ver_word", ver_word, 0, 0xFFFFFFFF)
    if auth_hash is not None and len(auth_hash) != AUTH_HASH_SIZE:
        raise PackerError(f"auth_hash must be {AUTH_HASH_SIZE} bytes, got {len(auth_hash)}")

    ctrl = build_ctrl_header(
        len(payload),
        ic_type=ic_type,
        image_id=image_id,
        secure_version=secure_version,
        ctrl_flag=ctrl_flag,
        crc16=crc16,
    )

    header = bytearray(b"\xff" * REALTEK_HEADER_SIZE)
    header[0:CTRL_HEADER_SIZE] = ctrl.to_bytes()
    header[0x000C:0x001C] = uuid
    struct.pack_into("<I", header, 0x0060, ver_word)
    computed_hash = (
        auth_hash
        if auth_hash is not None
        else compute_realtek_image_hash(bytes(header) + bytes(payload))
    )
    header[AUTH_HASH_OFFSET : AUTH_HASH_OFFSET + AUTH_HASH_SIZE] = computed_hash
    return bytes(header)


# ---------------------------------------------------------------------------
# RGB565 Big-Endian conversion & AA 55 RLE/Raw sprite codec
# ---------------------------------------------------------------------------


def rgb888_to_rgb565(r: int, g: int, b: int) -> int:
    """Convert 8-bit RGB channels into a 16-bit RGB565 integer."""
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | ((b & 0xF8) >> 3)


def rgb565_to_rgb888(val: int) -> tuple[int, int, int]:
    """Expand a 16-bit RGB565 integer into 8-bit ``(r, g, b)`` channels."""
    r = ((val >> 11) & 0x1F) * 255 // 31
    g = ((val >> 5) & 0x3F) * 255 // 63
    b = (val & 0x1F) * 255 // 31
    return (r, g, b)


def image_to_rgb565_be(image: Any) -> tuple[int, int, bytes]:
    """Convert a PIL ``Image`` to ``(width, height, rgb565_be_bytes)``."""
    rgb_img = image.convert("RGB")
    width, height = rgb_img.size
    raw_rgb = rgb_img.tobytes()
    out = bytearray(width * height * 2)
    j = 0
    for i in range(0, len(raw_rgb), 3):
        val = ((raw_rgb[i] & 0xF8) << 8) | ((raw_rgb[i + 1] & 0xFC) << 3) | (raw_rgb[i + 2] >> 3)
        out[j] = (val >> 8) & 0xFF
        out[j + 1] = val & 0xFF
        j += 2
    return width, height, bytes(out)


def rgb565_be_to_image(width: int, height: int, data: bytes) -> Any:
    """Convert RGB565 Big-Endian pixel bytes back into a PIL ``RGB`` ``Image``."""
    expected = width * height * 2
    if len(data) != expected:
        raise InvalidPackageError(
            f"RGB565 buffer length mismatch: got {len(data)}, expected {expected} ({width}x{height})"
        )
    from PIL import Image

    rgb = bytearray(width * height * 3)
    j = 0
    for i in range(0, expected, 2):
        val = (data[i] << 8) | data[i + 1]
        rgb[j] = ((val >> 11) & 0x1F) * 255 // 31
        rgb[j + 1] = ((val >> 5) & 0x3F) * 255 // 63
        rgb[j + 2] = (val & 0x1F) * 255 // 31
        j += 3
    return Image.frombytes("RGB", (width, height), bytes(rgb))


def encode_rle_row(row_pixels: Sequence[int]) -> bytes:
    """Encode one scanline of RGB565 integers into WearPro ``AA 55`` RLE.

    Control word (16-bit LE):
    * ``bit 15 == 0``: ``pattern_len = ctrl & 0x3FF``, ``repeat = (ctrl >> 10) & 0x1F``
    * ``bit 15 == 1``: ``repeat = ctrl & 0x3FF``, ``pattern_len = (ctrl >> 10) & 0x1F``
    Followed by ``pattern_len`` RGB565 Big-Endian pixels.
    """
    n = len(row_pixels)
    if n == 0:
        raise InvalidPackageError("cannot RLE-encode an empty scanline")

    out = bytearray()
    i = 0
    lit_buf: list[int] = []

    def _flush_literals() -> None:
        nonlocal lit_buf
        pos = 0
        while pos < len(lit_buf):
            chunk = lit_buf[pos : pos + _MAX_RLE_LONG]
            ctrl = (1 << 10) | len(chunk)  # bit15=0, repeat=1, pat_len=len(chunk)
            out.extend(struct.pack("<H", ctrl))
            for px in chunk:
                out.append((px >> 8) & 0xFF)
                out.append(px & 0xFF)
            pos += len(chunk)
        lit_buf = []

    while i < n:
        # Count consecutive identical pixels starting at i.
        px = row_pixels[i] & 0xFFFF
        run_len = 1
        while i + run_len < n and (row_pixels[i + run_len] & 0xFFFF) == px:
            run_len += 1

        # A repeat run costs 4 bytes (2B ctrl + 2B pixel); worthwhile at >= 3 pixels
        # (2 pixels literal costs 4B without extra split overhead).
        if run_len >= 3:
            _flush_literals()
            rem = run_len
            while rem > 0:
                take = min(rem, _MAX_RLE_LONG)
                if take <= _MAX_RLE_SHORT:
                    ctrl = (take << 10) | 1  # bit15=0, repeat=take, pat_len=1
                else:
                    ctrl = 0x8000 | (1 << 10) | take  # bit15=1, pat_len=1, repeat=take
                out.extend(struct.pack("<H", ctrl))
                out.append((px >> 8) & 0xFF)
                out.append(px & 0xFF)
                rem -= take
            i += run_len
        else:
            for k in range(run_len):
                lit_buf.append(row_pixels[i + k] & 0xFFFF)
            i += run_len

    _flush_literals()
    return bytes(out)


def decode_rle_row(data: bytes, offset: int, width: int) -> tuple[list[int], int]:
    """Decode one ``AA 55`` RLE scanline of ``width`` RGB565 pixels."""
    if width <= 0:
        raise InvalidPackageError(f"invalid scanline width: {width}")
    pixels: list[int] = []
    pos = offset
    total = len(data)
    while len(pixels) < width:
        if pos + 2 > total:
            raise InvalidPackageError(
                f"truncated RLE control word at offset 0x{pos:x} (decoded {len(pixels)}/{width})"
            )
        ctrl = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        if ctrl & 0x8000:
            rep = ctrl & 0x03FF
            pat_len = (ctrl >> 10) & 0x1F
        else:
            pat_len = ctrl & 0x03FF
            rep = (ctrl >> 10) & 0x1F
        if pat_len == 0 or rep == 0:
            raise InvalidPackageError(
                f"invalid RLE control word 0x{ctrl:04x} (pat_len={pat_len}, rep={rep})"
            )
        need = 2 * pat_len
        if pos + need > total:
            raise InvalidPackageError(
                f"truncated RLE pixel data at offset 0x{pos:x} (need {need}B)"
            )
        pat = [(data[pos + 2 * k] << 8) | data[pos + 2 * k + 1] for k in range(pat_len)]
        pos += need
        pixels.extend(pat * rep)
    if len(pixels) != width:
        raise InvalidPackageError(
            f"RLE scanline overran width: decoded {len(pixels)} pixels, expected {width}"
        )
    return pixels, pos


@dataclass(frozen=True, slots=True)
class SpriteBlob:
    """Decoded WearPro ``AA 55`` sprite blob."""

    width: int
    height: int
    compressed: bool
    rgb565_be: bytes
    blob_size: int


def pack_sprite_blob(
    width: int,
    height: int,
    rgb565_be: bytes,
    *,
    compress: bool = True,
) -> bytes:
    """Pack RGB565 Big-Endian pixels into a WearPro ``AA 55`` sprite blob."""
    _require_uint("width", width, 1, 0xFFFF)
    _require_uint("height", height, 1, 0xFFFF)
    expected = width * height * 2
    if len(rgb565_be) != expected:
        raise InvalidPackageError(
            f"sprite pixel length {len(rgb565_be)} != expected {expected} ({width}x{height})"
        )

    if not compress:
        blob_size = SPRITE_HEADER_SIZE + expected
        header = struct.pack(
            "<HHHHII", SPRITE_MAGIC, SPRITE_FLAG_RAW, width, height, blob_size, 0
        )
        return header + bytes(rgb565_be)

    # Row-indexed RLE with identical-row deduplication.
    table_end = SPRITE_HEADER_SIZE + height * 4
    row_offsets: list[int] = []
    encoded_pool = bytearray()
    row_cache: dict[bytes, int] = {}

    row_stride = width * 2
    for y in range(height):
        raw_row = rgb565_be[y * row_stride : (y + 1) * row_stride]
        cached_word_off = row_cache.get(raw_row)
        if cached_word_off is not None:
            row_offsets.append(cached_word_off)
            continue
        row_pixels = [
            (raw_row[2 * x] << 8) | raw_row[2 * x + 1] for x in range(width)
        ]
        enc_row = encode_rle_row(row_pixels)
        byte_off = table_end + len(encoded_pool)
        word_off = byte_off // 2
        row_cache[raw_row] = word_off
        row_offsets.append(word_off)
        encoded_pool.extend(enc_row)

    blob_size = table_end + len(encoded_pool)
    header = struct.pack(
        "<HHHHII", SPRITE_MAGIC, SPRITE_FLAG_RLE, width, height, blob_size, 0
    )
    table = struct.pack(f"<{height}I", *row_offsets)
    return header + table + bytes(encoded_pool)


def unpack_sprite_blob(blob: bytes) -> SpriteBlob:
    """Parse and decode a WearPro ``AA 55`` sprite blob (raw or RLE)."""
    if len(blob) < SPRITE_HEADER_SIZE:
        raise InvalidPackageError(
            f"sprite blob too short: {len(blob)} < {SPRITE_HEADER_SIZE}"
        )
    magic, flags, width, height, blob_size, _rsvd = struct.unpack_from("<HHHHII", blob, 0)
    if magic != SPRITE_MAGIC:
        raise InvalidPackageError(
            f"invalid sprite magic 0x{magic:04x} (expected 0x{SPRITE_MAGIC:04x})"
        )
    if width == 0 or height == 0:
        raise InvalidPackageError(f"invalid sprite dimensions {width}x{height}")
    if blob_size > len(blob) or blob_size < SPRITE_HEADER_SIZE:
        raise InvalidPackageError(
            f"invalid sprite blob_size={blob_size} for available {len(blob)} bytes"
        )
    view = blob[:blob_size]

    if flags == SPRITE_FLAG_RAW:
        expected = SPRITE_HEADER_SIZE + width * height * 2
        if blob_size != expected:
            raise InvalidPackageError(
                f"raw sprite size mismatch: {blob_size} != {expected} ({width}x{height})"
            )
        return SpriteBlob(
            width=width,
            height=height,
            compressed=False,
            rgb565_be=bytes(view[SPRITE_HEADER_SIZE:]),
            blob_size=blob_size,
        )

    if flags == SPRITE_FLAG_RLE:
        table_end = SPRITE_HEADER_SIZE + height * 4
        if table_end > blob_size:
            raise InvalidPackageError(
                f"RLE row offset table ({table_end}B) exceeds blob_size ({blob_size}B)"
            )
        row_offsets = struct.unpack_from(f"<{height}I", view, SPRITE_HEADER_SIZE)
        out = bytearray(width * height * 2)
        out_pos = 0
        for y in range(height):
            byte_off = row_offsets[y] * 2
            if byte_off < table_end or byte_off >= blob_size:
                raise InvalidPackageError(
                    f"RLE row {y} offset 0x{byte_off:x} out of range [0x{table_end:x}, 0x{blob_size:x})"
                )
            row_px, _ = decode_rle_row(view, byte_off, width)
            for px in row_px:
                out[out_pos] = (px >> 8) & 0xFF
                out[out_pos + 1] = px & 0xFF
                out_pos += 2
        return SpriteBlob(
            width=width,
            height=height,
            compressed=True,
            rgb565_be=bytes(out),
            blob_size=blob_size,
        )

    raise InvalidPackageError(f"unsupported sprite compression flags: 0x{flags:04x}")


# ---------------------------------------------------------------------------
# Watchface Container (AA BB CC DD) Builder & Parser
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WatchfaceElement:
    """Single element entry inside a WearPro ``AA BB CC DD`` watchface."""

    element_type: int
    x: int
    y: int
    width: int
    height: int
    rgb565_be: bytes
    frame_count: int = 1
    compress: bool = True
    pivot: tuple[int, int] | None = None
    shared_blob_index: int | None = None

    @property
    def sprite_height(self) -> int:
        return self.height * self.frame_count


@dataclass(frozen=True, slots=True)
class ParsedWatchface:
    """Decoded WearPro ``AA BB CC DD`` watchface payload."""

    element_count: int
    descriptor_size: int
    format_version: int
    elements: tuple[WatchfaceElement, ...]


def pack_watchface_payload(elements: Sequence[WatchfaceElement]) -> bytes:
    """Pack a sequence of :class:`WatchfaceElement` into an ``AA BB CC DD`` payload."""
    if not elements:
        raise InvalidPackageError("watchface must contain at least one element")
    if len(elements) > 0xFFFF:
        raise InvalidPackageError(f"too many elements: {len(elements)}")

    header = bytearray(WATCHFACE_HEADER_SIZE)
    header[0:4] = WATCHFACE_MAGIC
    struct.pack_into(">H", header, 0x04, len(elements))
    struct.pack_into(">H", header, 0x20, WATCHFACE_DESC_SIZE)
    struct.pack_into(">H", header, 0x22, 1)

    blob_offsets: list[int] = []
    blob_pool = bytearray()

    for idx, elem in enumerate(elements):
        _require_uint("element_type", elem.element_type, 0, 0xFFFF)
        _require_uint("x", elem.x, 0, 0xFFFF)
        _require_uint("y", elem.y, 0, 0xFFFF)
        _require_uint("width", elem.width, 1, 0xFFFF)
        _require_uint("height", elem.height, 1, 0xFFFF)
        _require_uint("frame_count", elem.frame_count, 1, 0xFFFF)

        if elem.shared_blob_index is not None:
            if not (0 <= elem.shared_blob_index < idx):
                raise InvalidPackageError(
                    f"element {idx} shared_blob_index={elem.shared_blob_index} must refer "
                    f"to an earlier element (0..{idx - 1})"
                )
            blob_offsets.append(blob_offsets[elem.shared_blob_index])
            continue

        rel_off = len(blob_pool)
        blob = pack_sprite_blob(
            elem.width,
            elem.sprite_height,
            elem.rgb565_be,
            compress=elem.compress,
        )
        blob_offsets.append(rel_off)
        blob_pool.extend(blob)

    desc_table = bytearray()
    for idx, elem in enumerate(elements):
        rec = bytearray(WATCHFACE_DESC_SIZE)
        rel_off = blob_offsets[idx]
        struct.pack_into(
            ">6HII",
            rec,
            0,
            elem.element_type,
            elem.x,
            elem.y,
            elem.width,
            elem.height,
            0,
            rel_off,
            rel_off,
        )
        if elem.pivot is not None:
            px, py = elem.pivot
            _require_uint("pivot_x", px, 0, 0xFFFF)
            _require_uint("pivot_y", py, 0, 0xFFFF)
            struct.pack_into(">HH", rec, 0x14, px, py)
        elif elem.element_type == ELEM_WEEKDAY:
            struct.pack_into(">IH", rec, 0x14, rel_off, elem.sprite_height)
        desc_table.extend(rec)

    return bytes(header) + bytes(desc_table) + bytes(blob_pool)


def unpack_watchface_payload(payload: bytes) -> ParsedWatchface:
    """Parse and decode every element of an ``AA BB CC DD`` watchface payload."""
    if len(payload) < WATCHFACE_HEADER_SIZE:
        raise InvalidPackageError(
            f"watchface payload too short: {len(payload)} < {WATCHFACE_HEADER_SIZE}"
        )
    if payload[0:4] != WATCHFACE_MAGIC:
        raise InvalidPackageError(
            f"invalid watchface magic {payload[0:4].hex()} (expected {WATCHFACE_MAGIC.hex()})"
        )
    elem_count = struct.unpack_from(">H", payload, 0x04)[0]
    desc_size = struct.unpack_from(">H", payload, 0x20)[0]
    fmt_ver = struct.unpack_from(">H", payload, 0x22)[0]
    if elem_count == 0:
        raise InvalidPackageError("watchface element_count is 0")
    if desc_size != WATCHFACE_DESC_SIZE:
        raise InvalidPackageError(
            f"unsupported descriptor_size={desc_size} (expected {WATCHFACE_DESC_SIZE})"
        )

    data_base = WATCHFACE_HEADER_SIZE + elem_count * desc_size
    if data_base > len(payload):
        raise InvalidPackageError(
            f"descriptor table ({data_base}B) exceeds payload size ({len(payload)}B)"
        )

    decoded_cache: dict[int, tuple[int, SpriteBlob]] = {}
    elements: list[WatchfaceElement] = []

    for idx in range(elem_count):
        base = WATCHFACE_HEADER_SIZE + idx * desc_size
        etype, x, y, w, h, _rsvd = struct.unpack_from(">6H", payload, base)
        off1, _off2, extra1, _extra2 = struct.unpack_from(">4I", payload, base + 12)
        abs_off = data_base + off1
        if abs_off >= len(payload):
            raise InvalidPackageError(
                f"element {idx} blob offset 0x{abs_off:x} out of payload bounds (0x{len(payload):x})"
            )

        shared_idx: int | None = None
        if abs_off in decoded_cache:
            shared_idx, sprite = decoded_cache[abs_off]
        else:
            sprite = unpack_sprite_blob(payload[abs_off:])
            decoded_cache[abs_off] = (idx, sprite)

        if w == 0 or h == 0 or sprite.width != w or sprite.height % h != 0:
            raise InvalidPackageError(
                f"element {idx} dimension mismatch: desc={w}x{h}, sprite={sprite.width}x{sprite.height}"
            )
        frame_count = sprite.height // h
        pivot: tuple[int, int] | None = None
        if etype in (ELEM_HOUR_HAND, ELEM_MINUTE_HAND) and extra1 != 0:
            pivot = ((extra1 >> 16) & 0xFFFF, extra1 & 0xFFFF)

        elements.append(
            WatchfaceElement(
                element_type=etype,
                x=x,
                y=y,
                width=w,
                height=h,
                rgb565_be=sprite.rgb565_be,
                frame_count=frame_count,
                compress=sprite.compressed,
                pivot=pivot,
                shared_blob_index=shared_idx,
            )
        )

    return ParsedWatchface(
        element_count=elem_count,
        descriptor_size=desc_size,
        format_version=fmt_ver,
        elements=tuple(elements),
    )


def pack_watchface_image(
    elements: Sequence[WatchfaceElement],
    *,
    ic_type: int = ALLOWED_IC_TYPE,
    image_id: int = ALLOWED_IMAGE_ID,
    secure_version: int = 0,
    ctrl_flag: int = DEFAULT_CTRL_FLAG,
    crc16: int = 0,
    uuid: bytes = DEFAULT_HEADER_UUID,
    ver_word: int = DEFAULT_HEADER_VER_WORD,
    auth_hash: bytes | None = None,
) -> bytes:
    """Pack elements into a complete Realtek 1024B header + ``AA BB CC DD`` image."""
    payload = pack_watchface_payload(elements)
    rem = len(payload) % 4
    if rem:
        payload += b"\x00" * (4 - rem)
    header = build_realtek_header(
        payload,
        ic_type=ic_type,
        image_id=image_id,
        secure_version=secure_version,
        ctrl_flag=ctrl_flag,
        crc16=crc16,
        uuid=uuid,
        ver_word=ver_word,
        auth_hash=auth_hash,
    )
    return header + payload


def pack_simple_watchface(
    background_image: Any,
    preview_image: Any | None = None,
    *,
    compress: bool = True,
    ic_type: int = ALLOWED_IC_TYPE,
    image_id: int = ALLOWED_IMAGE_ID,
    crc16: int = 0,
    auth_hash: bytes | None = None,
) -> bytes:
    """Pack a PIL background image (and optional preview) into a ``0x2799`` image.

    If ``preview_image`` is omitted, a ``168x200`` preview thumbnail is
    automatically downscaled from ``background_image``.
    """
    bg_w, bg_h, bg_rgb565 = image_to_rgb565_be(background_image)
    if bg_w > WATCH_WIDTH or bg_h > WATCH_HEIGHT:
        raise InvalidPackageError(
            f"background image {bg_w}x{bg_h} exceeds c63C2 display {WATCH_WIDTH}x{WATCH_HEIGHT}"
        )

    if preview_image is None:
        from PIL import Image

        prev_img = background_image.convert("RGB").resize(
            (PREVIEW_WIDTH, PREVIEW_HEIGHT), Image.Resampling.LANCZOS
        )
    else:
        prev_img = preview_image

    pv_w, pv_h, pv_rgb565 = image_to_rgb565_be(prev_img)
    elements = [
        WatchfaceElement(
            element_type=ELEM_STATIC,
            x=0,
            y=0,
            width=bg_w,
            height=bg_h,
            rgb565_be=bg_rgb565,
            frame_count=1,
            compress=compress,
        ),
        WatchfaceElement(
            element_type=ELEM_PREVIEW,
            x=0,
            y=0,
            width=pv_w,
            height=pv_h,
            rgb565_be=pv_rgb565,
            frame_count=1,
            compress=compress,
        ),
    ]
    return pack_watchface_image(
        elements,
        ic_type=ic_type,
        image_id=image_id,
        crc16=crc16,
        auth_hash=auth_hash,
    )


# ---------------------------------------------------------------------------
# DFU Buffer Chunking & Capture Decryption
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DFUBufferChunk:
    """One Realtek DFU check buffer ready for ``6387`` + ``6487`` ``0x0a`` transfer."""

    index: int
    start_offset: int
    end_offset: int
    wire_bytes: bytes
    packets: tuple[bytes, ...]
    crc16: int
    buffer_check_cmd: bytes

    @property
    def length(self) -> int:
        return len(self.wire_bytes)


def chunk_for_dfu(
    package: bytes,
    *,
    aes_key: bytes | None = REALTEK_SDK_DEFAULT_OTA_KEY,
    encrypt: bool = True,
    max_buffer_size: int = MAX_BUFFER_SIZE,
    att_chunk_size: int = ATT_DATA_CHUNK_SIZE,
    strict_watchface_container: bool = True,
) -> tuple[bytes, list[DFUBufferChunk]]:
    """Validate ``package`` and produce ``(start_dfu_16b, dfu_buffer_chunks)``.

    Exact Realtek Bee2 buffer geometry:
    * First 12 bytes (``T_IMG_CTRL_HEADER_FORMAT``) go into DFU cmd ``0x01``
      (padded to 16 bytes with zeros and AES-256-ECB encrypted when ``encrypt=True``).
    * Buffer 0 carries ``package[12 : max_buffer_size]`` (``2036`` bytes when
      ``max_buffer_size == 2048``), reaching cumulative offset ``0x000800``.
    * Buffers ``1..N-1`` carry up to ``max_buffer_size`` bytes (``2048`` bytes).
    * Each buffer is sliced into ``att_chunk_size`` (``240``B) ATT packets;
      each packet's 16-byte-aligned prefix is AES-256-ECB encrypted independently.
    * ``rtk_dfu_buffer_crc16`` is computed over the concatenated post-AES wire bytes.
    """
    if max_buffer_size <= CTRL_HEADER_SIZE:
        raise PackerError(
            f"max_buffer_size must exceed {CTRL_HEADER_SIZE}, got {max_buffer_size}"
        )
    if att_chunk_size < 16 or att_chunk_size > 512:
        raise PackerError(f"att_chunk_size must be in 16..512, got {att_chunk_size}")

    report = validate_package(
        package,
        strict_watchface_container=strict_watchface_container,
        raise_on_unsafe=True,
    )
    if not report.valid:
        raise InvalidPackageError(
            "package failed validation: " + "; ".join(report.errors)
        )

    if encrypt:
        _require_aes_key(aes_key)

    ctrl = ImgCtrlHeader.from_bytes(package[:CTRL_HEADER_SIZE])
    start_dfu_block = ctrl.to_start_dfu_block(aes_key=aes_key, encrypt=encrypt)

    chunks: list[DFUBufferChunk] = []
    pos = CTRL_HEADER_SIZE
    total = len(package)
    buf_idx = 0

    while pos < total:
        buf_limit = (max_buffer_size - CTRL_HEADER_SIZE) if buf_idx == 0 else max_buffer_size
        end = min(pos + buf_limit, total)
        plain_buf = package[pos:end]

        pkts: list[bytes] = []
        for off in range(0, len(plain_buf), att_chunk_size):
            raw_pkt = plain_buf[off : off + att_chunk_size]
            wire_pkt = aes_ecb_encrypt_packet(raw_pkt, aes_key) if encrypt else raw_pkt
            pkts.append(wire_pkt)

        wire_buf = b"".join(pkts)
        crc = rtk_dfu_buffer_crc16(wire_buf)
        chunks.append(
            DFUBufferChunk(
                index=buf_idx,
                start_offset=pos,
                end_offset=end,
                wire_bytes=wire_buf,
                packets=tuple(pkts),
                crc16=crc,
                buffer_check_cmd=bytes([0x0A]) + struct.pack("<HH", len(wire_buf), crc),
            )
        )
        pos = end
        buf_idx += 1

    return start_dfu_block, chunks


def decrypt_captured_dfu_stream(
    encrypted_start_dfu_header: bytes,
    encrypted_data_stream: bytes,
    *,
    aes_key: bytes | None = REALTEK_SDK_DEFAULT_OTA_KEY,
    max_buffer_size: int = MAX_BUFFER_SIZE,
    att_chunk_size: int = ATT_DATA_CHUNK_SIZE,
) -> bytes:
    """Reconstruct a plaintext Realtek image from a captured encrypted DFU stream.

    Mirrors the exact per-buffer, per-ATT-packet AES-256-ECB framing observed
    in ``/tmp/wearpro_btsnoop/captured_watchface_2799.bin``.
    """
    if len(encrypted_start_dfu_header) != START_DFU_HEADER_SIZE:
        raise InvalidPackageError(
            f"start_dfu header must be {START_DFU_HEADER_SIZE} bytes, "
            f"got {len(encrypted_start_dfu_header)}"
        )
    key = _require_aes_key(aes_key)
    hdr_pt = aes_ecb_decrypt_packet(encrypted_start_dfu_header, key)
    if hdr_pt[12:16] != b"\x00\x00\x00\x00":
        raise InvalidPackageError(
            f"decrypted Start DFU header tail is non-zero ({hdr_pt[12:16].hex()}); wrong AES key?"
        )

    out = bytearray(hdr_pt[:CTRL_HEADER_SIZE])
    pos = 0
    total = len(encrypted_data_stream)
    buf_idx = 0
    while pos < total:
        buf_limit = (max_buffer_size - CTRL_HEADER_SIZE) if buf_idx == 0 else max_buffer_size
        end = min(pos + buf_limit, total)
        wire_buf = encrypted_data_stream[pos:end]
        for off in range(0, len(wire_buf), att_chunk_size):
            pkt = wire_buf[off : off + att_chunk_size]
            out.extend(aes_ecb_decrypt_packet(pkt, key))
        pos = end
        buf_idx += 1
    return bytes(out)


# ---------------------------------------------------------------------------
# Package Validator & Audit Report
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PackageAuditReport:
    """Structured safety and integrity audit of a Realtek watchface package."""

    valid: bool
    ic_type: int
    image_id: int
    ctrl_flag: int
    crc16: int
    payload_len: int
    total_size: int
    has_watchface_magic: bool
    element_count: int | None
    auth_hash_present: bool
    auth_hash_hex: str
    buffer_count: int
    packet_count: int
    errors: tuple[str, ...]
    warnings: tuple[str, ...]


def validate_package(
    pkg: bytes,
    *,
    strict_watchface_container: bool = True,
    raise_on_unsafe: bool = False,
    max_buffer_size: int = MAX_BUFFER_SIZE,
    att_chunk_size: int = ATT_DATA_CHUNK_SIZE,
) -> PackageAuditReport:
    """Audit a plaintext Realtek watchface image for safety and structural integrity.

    Checks:
    1. Size bounds (``MIN_PACKAGE_SIZE <= len(pkg) <= MAX_PACKAGE_SIZE``).
    2. ``T_IMG_CTRL_HEADER_FORMAT``: ``ic_type == 0x09`` and ``image_id == 0x2799``.
    3. Exact length consistency (``len(pkg) == 1024 + payload_len``).
    4. Watchface container magic ``AA BB CC DD``, descriptor table, and sprite
       blob/RLE decodability (enforced when ``strict_watchface_container=True``).
    5. CRC-16 / auth-hash status reporting.

    When ``raise_on_unsafe=True``, any anti-brick violation (wrong ``ic_type``,
    wrong ``image_id``, empty/oversized package) raises :class:`UnsafeImageError`.
    """
    raw = bytes(pkg)
    total_size = len(raw)
    errors: list[str] = []
    warnings: list[str] = []

    if total_size == 0:
        msg = "package is empty (0 bytes)"
        if raise_on_unsafe:
            raise UnsafeImageError(msg)
        return PackageAuditReport(
            valid=False,
            ic_type=-1,
            image_id=-1,
            ctrl_flag=0,
            crc16=0,
            payload_len=0,
            total_size=0,
            has_watchface_magic=False,
            element_count=None,
            auth_hash_present=False,
            auth_hash_hex="",
            buffer_count=0,
            packet_count=0,
            errors=(msg,),
            warnings=(),
        )

    if total_size < CTRL_HEADER_SIZE:
        msg = f"package too short for control header ({total_size} < {CTRL_HEADER_SIZE})"
        if raise_on_unsafe:
            raise UnsafeImageError(msg)
        return PackageAuditReport(
            valid=False,
            ic_type=-1,
            image_id=-1,
            ctrl_flag=0,
            crc16=0,
            payload_len=0,
            total_size=total_size,
            has_watchface_magic=False,
            element_count=None,
            auth_hash_present=False,
            auth_hash_hex="",
            buffer_count=0,
            packet_count=0,
            errors=(msg,),
            warnings=(),
        )

    ctrl = ImgCtrlHeader.from_bytes(raw)

    # Anti-brick invariant 1: ic_type == 0x09
    if ctrl.ic_type != ALLOWED_IC_TYPE:
        msg = (
            f"unsafe ic_type=0x{ctrl.ic_type:02x} (only 0x{ALLOWED_IC_TYPE:02x} allowed)"
        )
        if raise_on_unsafe:
            raise UnsafeImageError(msg)
        errors.append(msg)

    # Anti-brick invariant 2: image_id == 0x2799 ONLY
    if ctrl.image_id != ALLOWED_IMAGE_ID:
        msg = (
            f"unsafe image_id=0x{ctrl.image_id:04x} (only watchface slot "
            f"0x{ALLOWED_IMAGE_ID:04x} allowed)"
        )
        if raise_on_unsafe:
            raise UnsafeImageError(msg)
        errors.append(msg)

    # Anti-brick invariant 3: size bounds
    if total_size > MAX_PACKAGE_SIZE:
        msg = f"package size {total_size} exceeds MAX_PACKAGE_SIZE={MAX_PACKAGE_SIZE}"
        if raise_on_unsafe:
            raise UnsafeImageError(msg)
        errors.append(msg)

    if total_size < MIN_PACKAGE_SIZE:
        msg = f"package size {total_size} below MIN_PACKAGE_SIZE={MIN_PACKAGE_SIZE}"
        if raise_on_unsafe:
            raise UnsafeImageError(msg)
        errors.append(msg)

    expected_total = REALTEK_HEADER_SIZE + ctrl.payload_len
    if total_size >= REALTEK_HEADER_SIZE and total_size != expected_total:
        errors.append(
            f"total_size ({total_size}) != 1024 + payload_len ({expected_total})"
        )

    if ctrl.xip or ctrl.load_when_boot:
        warnings.append(
            f"unusual ctrl_flag=0x{ctrl.ctrl_flag:04x} for watchface resource "
            f"(xip={ctrl.xip}, load_when_boot={ctrl.load_when_boot})"
        )

    # Auth hash inspection
    auth_hash = (
        raw[AUTH_HASH_OFFSET : AUTH_HASH_OFFSET + AUTH_HASH_SIZE]
        if total_size >= AUTH_HASH_OFFSET + AUTH_HASH_SIZE
        else b""
    )
    auth_hash_present = (
        len(auth_hash) == AUTH_HASH_SIZE
        and auth_hash != b"\xff" * AUTH_HASH_SIZE
        and auth_hash != b"\x00" * AUTH_HASH_SIZE
    )
    if ctrl.crc16 == 0 and not auth_hash_present:
        warnings.append(
            "crc16 == 0 and auth_hash at 0x0174..0x0193 is unset; Realtek DFU "
            "cmd 0x03 validation may require either valid image_hash or non-zero crc16"
        )
    elif auth_hash_present and total_size >= REALTEK_HEADER_SIZE:
        expected_hash = compute_realtek_image_hash(raw)
        if auth_hash != expected_hash:
            warnings.append(
                f"auth_hash mismatch at 0x0174..0x0193: got {auth_hash.hex()}, "
                f"expected {expected_hash.hex()}"
            )

    # Watchface container inspection
    payload = raw[REALTEK_HEADER_SIZE:] if total_size >= REALTEK_HEADER_SIZE else b""
    has_magic = len(payload) >= 4 and payload[:4] == WATCHFACE_MAGIC
    element_count: int | None = None

    if has_magic:
        try:
            parsed = unpack_watchface_payload(payload)
            element_count = parsed.element_count
        except InvalidPackageError as exc:
            errors.append(f"watchface container invalid: {exc}")
    else:
        msg = (
            f"missing watchface container magic {WATCHFACE_MAGIC.hex()} at offset 0x0400"
        )
        if strict_watchface_container:
            errors.append(msg)
        else:
            warnings.append(msg)

    # Compute DFU buffer & packet counts for planning
    stream_len = max(0, total_size - CTRL_HEADER_SIZE)
    buf_count = 0
    pkt_count = 0
    pos = 0
    while pos < stream_len:
        limit = (max_buffer_size - CTRL_HEADER_SIZE) if buf_count == 0 else max_buffer_size
        blen = min(limit, stream_len - pos)
        pkt_count += (blen + att_chunk_size - 1) // att_chunk_size
        pos += blen
        buf_count += 1

    return PackageAuditReport(
        valid=len(errors) == 0,
        ic_type=ctrl.ic_type,
        image_id=ctrl.image_id,
        ctrl_flag=ctrl.ctrl_flag,
        crc16=ctrl.crc16,
        payload_len=ctrl.payload_len,
        total_size=total_size,
        has_watchface_magic=has_magic,
        element_count=element_count,
        auth_hash_present=auth_hash_present,
        auth_hash_hex=auth_hash.hex(),
        buffer_count=buf_count,
        packet_count=pkt_count,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )

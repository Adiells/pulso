# Phase 3 — WearPro `c63C2` / Realtek RTL8762D Watchface Binary Format (`image_id = 0x2799`)

- **Date:** 2026-11-29
- **Target Hardware:** WearPro `c63C2` (`Smart Watch`, Realtek RTL8762D / Bee2 family, `IC_TYPE = 0x09`)
- **Primary Sample:** `/tmp/wearpro_btsnoop/captured_watchface_2799.bin` (73,616B wire stream, `0x0c..0x011f9c`, paired with encrypted 16B `T_IMG_CTRL_HEADER_FORMAT` from `btsnoop_hci.log` DFU cmd `0x01`)
- **Related Spec:** [`docs/protocol_findings.md`](protocol_findings.md) (Section 5: Realtek DFU protocol)

---

## 1. Executive Summary — OTA Encryption Key Cracked & Format Fully Decoded

The Realtek Bee2 / RTL8762D OTA AES-256 transport key was **matched on the first candidate** against both the cmd `0x01` header block and the 58× repeating MP header block:

| Item | Verified Value |
| --- | --- |
| **OTA Transport Cipher** | **AES-256-ECB**, applied **per ATT packet** on complete 16-byte multiples only (`n16 = (len(pkt) // 16) * 16`); trailing `< 16`-byte remainders are sent plaintext |
| **Matched AES-256 Key (32B)** | `4e46f8c5092b29e29a971a0cd1f610fb1f6763df807a7e70960d4cd3118e601a` (Realtek Bee/Bee2 SDK standard default `mSecretkey`, derived from NIST AES KAT vectors) |
| **Decrypted `T_IMG_CTRL_HEADER_FORMAT`** | `09 00 70 19 99 27 00 00 9c 1b 01 00` (+ `00 00 00 00` pad in cmd `0x01`) |
| **Decoded `ic_type` / `image_id`** | `ic_type = 0x09`, `image_id = 0x2799` (watchface / custom dial resource slot) |
| **Total Image Size** | `73,628` bytes (`0x011f9c`) = `1,024`B Realtek image header (`0x0000..0x03FF`) + `72,604`B (`0x011b9c`) watchface payload (`0x0400..0x11F9B`) |
| **Watchface Container Magic** | `AA BB CC DD` at image offset `0x0400` (`pay+0x0000`), Big-Endian 64B header + `N × 64B` element table + contiguous `AA 55` sprite blobs (`0` leftover bytes) |
| **Watch Display Resolution** | **`240 × 284` px** (exact half-dimensions `(120, 142)` in analog hand pivot `0x0078008E` and center-hub placement; `168 × 200` preview at `0.70×` scale with hub at `(83.5, 99.5)`) |
| **Pixel & Compression Format** | **RGB565 Big-Endian (`>H`)**; `0x0000` black color-key transparency on overlays; `flags=0` raw RGB565 (rotatable analog hands) or `flags=1` row-indexed deduplicated RLE (all other sprites & preview) |
| **Round-Trip Verification** | Re-encrypting the decrypted 73,628B image reproduces **100% of wire bytes** (324/324 ATT packets) and **36/36 DFU buffer check CRCs** (`0a f4 07 42 7e` … `0a 9c 07 cc a7`) bit-for-bit |

---

## 2. Realtek OTA Transport Encryption & Verification Oracle

### 2.1 Matched Key & Known-Plaintext Proofs

```text
AES-256 Key (hex): 4e46f8c5092b29e29a971a0cd1f610fb1f6763df807a7e70960d4cd3118e601a
```

1. **DFU cmd `0x01` Start DFU Block (16B):**
   - Ciphertext: `66 ec 9e 71 91 ff 20 d1 ef fb 93 15 ba 2d 64 77`
   - Plaintext:  `09 00 70 19 99 27 00 00 9c 1b 01 00 00 00 00 00`
   - Exact field match: `ic_type = 0x09`, `image_id = 0x2799`, `payload_len = 0x00011b9c` (`72,604` → `72,604 + 1,024 = 73,628 = 0x011f9c`), trailing 4 pad bytes `00 00 00 00`.
2. **MP Header Repeating Padding Block (58× in buffer 0, 114× across file):**
   - Ciphertext: `ba e3 23 20 6d 48 f6 a2 fd a7 14 f7 70 8e a7 93`
   - Plaintext:  `ff ff ff ff ff ff ff ff ff ff ff ff ff ff ff ff` (erased NOR flash padding).

### 2.2 Per-Packet AES-256-ECB Framing Rule

Per `d0ff/fff1` (`ota_mode = 0x0007`: buffer check enabled, AES enabled, AES mode 1) and verified across all 324 ATT Write Commands on `6387`:

- Each DFU check buffer is split into ATT Write Command packets of at most **`240` bytes** (`15 × 16B`, fitting inside the 244B ATT payload of MTU 247).
- For **each ATT packet `pkt`**:
  - The prefix `pkt[: (len(pkt) // 16) * 16]` is encrypted/decrypted with **AES-256-ECB**.
  - Any trailing `len(pkt) % 16` remainder bytes are transmitted **unencrypted (plaintext)**.
- **Buffer-Boundary Alignment Detail:**
  - **Buffer 0** carries image offsets `0x000C..0x07FF` (**`2,036` bytes** = `8 × 240 + 116`):
    - The 9th packet is `116 = 7 × 16 + 4` bytes, leaving image offsets `0x07FC..0x07FF` (`40 02 00 00`, RLE row offset `0x00000240`) plaintext!
  - **Buffers 1..34** carry `2,048` bytes each (`8 × 240 + 128`, all multiples of 16B), starting at image offset `0x0800` (`img_offset % 16 == 0`, `stream_offset % 16 == 4`).
  - **Buffer 35** carries `1,948` bytes (`8 × 240 + 28`):
    - The last packet is `28 = 1 × 16 + 12` bytes, leaving the final 12 bytes (`00 00 02 04 81 e1 aa a1 01 0c 00 00`, final RLE row of the weekday sprite) plaintext!
- **DFU Buffer Check CRC-16 (`0x0a`):** Computed over the **exact post-AES wire bytes** of the buffer using 16-bit big-endian word XOR (`rtk_dfu_buffer_crc16`).

### 2.3 Key Verification Oracle (for Future Devices / Key Rotation)

`watchface/packer.py` keeps the AES key pluggable (`aes_key: bytes | None`, defaulting to `REALTEK_SDK_DEFAULT_OTA_KEY` and raising `MissingOTAKeyError` if `None` is explicitly passed while encryption is required). Any candidate 32-byte key can be verified offline against a captured `0x01` Start DFU block `ct_hdr` and MP padding block `ct_pad`:

```python
pt_hdr = aes256_ecb_decrypt(key, ct_hdr)
pt_pad = aes256_ecb_decrypt(key, ct_pad)
assert pt_hdr[0] == 0x09 and pt_hdr[4:6] == b"\x99\x27" and pt_hdr[12:16] == b"\x00\x00\x00\x00"
assert pt_pad in (b"\xff" * 16, b"\x00" * 16)
```

---

## 3. Realtek 1024-Byte Image Header (`0x0000..0x03FF`)

All multi-byte fields in the Realtek image header are **Little-Endian**. Unused header bytes are `0xFF`.

### 3.1 `T_IMG_CTRL_HEADER_FORMAT` (`0x0000..0x000B`, 12 bytes)

| Offset | Size | Type | Captured Value | Meaning |
| --- | ---: | --- | --- | --- |
| `0x0000` | 1 | `u8` | `0x09` | `ic_type` (`0x09` = RTL8762D / Bee2 family) |
| `0x0001` | 1 | `u8` | `0x00` | `secure_version` |
| `0x0002` | 2 | `u16le` | `0x1970` | `ctrl_flag` (see bitfield below) |
| `0x0004` | 2 | `u16le` | `0x2799` | `image_id` (**`0x2799` ONLY** = custom dial / UI watchface slot) |
| `0x0006` | 2 | `u16le` | `0x0000` | `crc16` (`0` = SHA-256/auth-hash check mode; non-zero = CRC-16 mode) |
| `0x0008` | 4 | `u32le` | `0x00011b9c` | `payload_len` (`72,604` bytes; total image = `1024 + payload_len`) |

**`ctrl_flag = 0x1970` (`0b0001_1001_0111_0000`) Bitfield Breakdown:**

| Bits | Field | Observed | Notes |
| --- | --- | ---: | --- |
| `0` | `xip` | `0` | Data resource, not executed in place |
| `1` | `enc` | `0` | Flash payload stored plaintext (AES is OTA transport-only) |
| `2` | `load_when_boot` | `0` | Not copied to RAM at boot |
| `3` | `enc_load` | `0` | No encrypted load section |
| `4..6` | `enc_key_select` | `7` (`0b111`) | No flash encryption key selected |
| `7` | `not_ready` | `0` | Ready (`0` in image; bootloader stages with `1` during OTA write, clears to `0` on `0x03` validation) |
| `8` | `not_obsolete` | `1` | Active / not obsolete |
| `9` | `integrity_check_en_in_boot` | `0` | Boot-time integrity check disabled |
| `10..15` | `rsvd` / compressed flags | `0b000110` (`bits 11,12 = 1`) | Matches Realtek Bee2/RTL8762D `compressed_not_ready=1, compressed_not_obsolete=1` |

### 3.2 Remaining Non-`0xFF` Fields in `0x000C..0x03FF`

| Offset | Size | Raw Hex / Decoded Value | Field (`T_IMG_HEADER_FORMAT`) |
| --- | ---: | --- | --- |
| `0x000C..0x001B` | 16B | `1d 6a 69 f1 2f 38 ea 11 82 a7 67 37 0a 3c a3 2e` | `uuid[16]` (RFC 4122 v1 UUID `f1696a1d-382f-11ea-82a7-67370a3ca32e`) |
| `0x001C..0x005F` | 68B | `0xFF × 68` | Flash base/load/magic fields (unused for watchface resource) — see Field-Name Reference below |
| `0x0060..0x0063` | 4B | `00 00 00 60` (`0x60000000` LE) | Version / header attribute word |
| `0x0064..0x0173` | 272B | `0xFF × 272` | `T_AUTH_HEADER_FORMAT`: `image_mac[16]` + `image_signature[256]` (unsigned) |
| `0x0174..0x0193` | 32B | `062410b665a9d2a5cee0b95c2c4092889c6bf524c893a95f37645d078a1063c5` | `T_AUTH_HEADER_FORMAT.image_hash[32]` (see Open Audit Item below) |
| `0x0194..0x03FF` | 620B | `0xFF × 620` | `git_ver` / `rsa_pub_key` / reserved padding |

> **VERIFIED — `0x0174..0x0193` `auth.image_hash` Cracked Bit-for-Bit (2026-12-14):**
> The 32-byte `image_hash` at `0x0174..0x0193` is a plain **SHA-256** digest over the decrypted image excluding:
> - `0x0000..0x000B` (12B `T_IMG_CTRL_HEADER_FORMAT`, so flash transitions of `not_ready`/`not_obsolete` do not invalidate the hash)
> - `0x0074..0x0193` (288B `image_signature[256]` + `image_hash[32]`), while keeping `0x000C..0x0073` (104B) and `0x0194..end` (620B header tail + full payload).
>
> ```python
> auth_hash = hashlib.sha256(img[0x000C:0x0074] + img[0x0194:]).digest()
> # Reproduces 062410b665a9d2a5cee0b95c2c4092889c6bf524c893a95f37645d078a1063c5 bit-for-bit!
> ```
> `build_realtek_header()` now computes and embeds `auth_hash` automatically whenever `auth_hash=None`.

> **REFERENCE — Field names for `0x001C..0x005F` (Realtek Bee2 V1.01, Figure 3.4):**
> The public Realtek Bee2 SDK OTA/DFU documentation ("*OTA/DFU*" chapter, Figure 3.4, image-header layout, V1.01) names this 68-byte run as:
>
> | Field | Meaning | Value for `0x2799` watchfaces |
> | --- | --- | --- |
> | `exe_base` | Execution (XIP) base address of the image | `0xFFFFFFFF` (unused — data resource, `xip = 0`) |
> | `load_base` | RAM/flash load destination base address | `0xFFFFFFFF` (unused — `load_when_boot = 0`) |
> | `load_len` | Length of the copy-to-RAM section | `0xFFFFFFFF` (no load section) |
> | `magic_pattern` | `0x96969999`-style validity pattern checked by the bootloader for executable images | `0xFFFFFFFF` (ignored for data resources) |
> | `dec_key` | 16-byte AES key used for *flash* decryption when `enc = 1` | `0xFF × 16` (unused — payload is plaintext on flash; AES is OTA transport only) |
>
> These fields stay all-`0xFF` for `AppData6`/`0x2799` because the resource is never executed in place, never loaded to RAM, and never encrypted at rest — only `uuid`, `git_ver`/version word, `auth.image_hash` and the payload actually matter. If a future firmware requires a non-`0xFF` `magic_pattern`, treat it as a system image and **do not** flash it into `0x2799`.
>
> **Reverse-engineering aid:** the Android WearPro app keeps a local cache of every dial (watchface) it has downloaded at
> `Android/data/com.dtno1.wearpro/files/download/dial/` (internal storage; use `adb shell` or the Files app to reach it, since it is app-private on Android 11+). That directory is a handy source of additional real `0x2799` packages — and of `168 × 200` selector thumbnails — for diffing header fields against this table without touching the watch.


---

## 4. Watchface Container Format (`0x0400..0x11F9B`, 72,604 Bytes)

Immediately following the 1024-byte Realtek header is the WearPro watchface container (`pay = full_img[1024:]`). Every single byte from `pay+0x0000` to `pay+0x11B9C` is accounted for (`0` trailing/unexplained bytes).

### 4.1 Container Header (`pay+0x0000..0x003F`, 64 bytes, Big-Endian)

| Offset | Size | Type | Captured Value | Meaning |
| --- | ---: | --- | --- | --- |
| `0x00` | 4 | bytes | `AA BB CC DD` | Watchface container magic (`0xAABBCCDD`) |
| `0x04` | 2 | `u16be` | `0x000C` (`12`) | `element_count`: number of 64B element descriptors |
| `0x06..0x1F` | 26 | bytes | `0x00 × 26` | Reserved (zero) |
| `0x20` | 2 | `u16be` | `0x0040` (`64`) | `descriptor_size` / table start offset (`64` bytes) |
| `0x22` | 2 | `u16be` | `0x0001` (`1`) | Container format version / RLE support flag |
| `0x24..0x3F` | 28 | bytes | `0x00 × 28` | Reserved (zero) |

### 4.2 Element Descriptor Table (`pay+0x0040..0x0040 + N×64`, Big-Endian)

Each descriptor is **64 bytes (`0x40`)**:

| Offset | Size | Type | Meaning |
| --- | ---: | --- | --- |
| `0x00` | 2 | `u16be` | `element_type` (widget/layer semantic ID) |
| `0x02` | 2 | `u16be` | `x` — top-left X coordinate on `240 × 284` screen |
| `0x04` | 2 | `u16be` | `y` — top-left Y coordinate on `240 × 284` screen |
| `0x06` | 2 | `u16be` | `width` — single frame width in pixels |
| `0x08` | 2 | `u16be` | `height` — single frame height in pixels |
| `0x0A` | 2 | `u16be` | `reserved0` (`0`) |
| `0x0C` | 4 | `u32be` | `data_offset` — byte offset of `AA 55` sprite blob relative to `data_base = pay + 0x40 + element_count * 0x40` |
| `0x10` | 4 | `u32be` | `data_offset_dup` — duplicate of `data_offset` |
| `0x14` | 4 | `u32be` | `extra1` — for analog hands (`0x05`, `0x08`): packed `(pivot_x: u16be, pivot_y: u16be)`; for weekday (`0x10`): 3rd `data_offset` copy; else `0` |
| `0x18` | 4 | `u32be` | `extra2` — for weekday (`0x10`): `(total_sprite_height: u16be) << 16` (`0x005B0000` = `91`); else `0` |
| `0x1C..0x3F` | 36 | bytes | Reserved (zero) |

### 4.3 Decoded Elements in Captured Watchface (All 12 Verified Visually)

`data_base = pay + 0x0340` (`0x40 + 12 × 0x40`). Elements 5 and 6 share the same digit font blob at `data_base + 0x0BCFC`.

| # | `type` | Semantic Role | Pos `(x, y)` | Frame `(w×h)` | Sprite `(w×h)` | Frames | Mode | Blob Offset (rel) | Blob Size | Extra Fields |
| ---: | --- | --- | --- | --- | --- | ---: | --- | --- | ---: | --- |
| 0 | `0x12` | Month/Day 2-digit small (`0..9`) | `(88, 26)` | `11×16` | `11×160` | 10 | RLE | `0x00000` | `3,348B` | — |
| 1 | `0x10` | Weekday (`MON`..`SUN`) | `(125, 28)` | `36×13` | `36×91` | 7 | RLE | `0x1057A` | `4,834B` | `extra1=0x1057a`, `extra2=0x005b0000` |
| 2 | `0x14` | Giant 2-digit number (`0..9`, e.g. `29`) | `(46, 68)` | `71×126` | `71×1260` | 10 | RLE | `0x00D14` | `42,460B` | — |
| 3 | `0x01` | Static icon: orange heart | `(70, 225)` | `16×14` | `16×14` | 1 | RLE | `0x0BBB0` | `332B` | — |
| 4 | `0x01` | Static icon: orange footprints | `(150, 224)` | `15×19` | `15×19` | 1 | RLE | `0x0D252` | `576B` | — |
| 5 | `0x15` | Heart rate digits (`0..9`, `-`) | `(66, 250)` | `8×12` | `8×132` | 11 | RLE | `0x0BCFC` | `2,290B` | — |
| 6 | `0x16` | Step count digits (`0..9`, `-`) | `(136, 250)` | `8×12` | `8×132` | 11 | RLE | `0x0BCFC` | *(shared w/ #5)* | — |
| 7 | `0x01` | Static layer: white clock center hub | `(113, 135)` | `14×14` | `14×14` | 1 | RLE | `0x0BAB0` | `256B` | Center = `(120, 142)` |
| 8 | `0x05` | Analog **Hour Hand** (white + orange bar) | `(114, 65)` | `12×82` | `12×82` | 1 | **RAW** | `0x0B2F0` | `1,984B` | `pivot = (120, 142)` (`0x0078008E`) |
| 9 | `0x08` | Analog **Minute Hand** (solid white) | `(114, 38)` | `12×123` | `12×123` | 1 | **RAW** | `0x0C5EE` | `2,968B` | `pivot = (120, 142)` (`0x0078008E`) |
| 10 | `0x01` | Static layer: clock center pin ring | `(115, 137)` | `10×10` | `10×10` | 1 | RLE | `0x0D186` | `204B` | Center = `(120, 142)` |
| 11 | `0x1B` | **Preview Thumbnail** (watch selector UI) | `(0, 0)` | `168×200` | `168×200` | 1 | RLE | `0x0D492` | `12,520B` | Rounded bezel, hub at `(83.5, 99.5)` |

### 4.3.1 Complete Hardware-Verified Digital & Telemetry Element Type Table (`fw 1.23.97`)

Confirmed live via [`tools/probe_widgets.py`](../tools/probe_widgets.py) on `D9:7A:7B:CD:A0:10`:

| `element_type` | Constant | Role | Frames | Behavior |
| --- | --- | --- | ---: | --- |
| `0x01` | `ELEM_STATIC` | Static background / icon / overlay | 1 | Drawn as-is (`0x0000` transparent on overlays) |
| `0x04` | `ELEM_BATTERY` | Battery percentage (`0..100`) | 10 (`0..9`) | Multi-digit (2–3 digits, e.g. `90`) |
| `0x05` | `ELEM_HOUR_HAND` | Analog Hour Hand | 1 (RAW) | Rotated around `extra1=(pivot_x, pivot_y)` |
| `0x06` | `ELEM_HOUR_TENS` | Digital Hour Tens (`H1`) | 10 (`0..9`) | Single digit (`0..2`) |
| `0x07` | `ELEM_HOUR_UNITS` | Digital Hour Units (`H2`) | 10 (`0..9`) | Single digit (`0..9`) |
| `0x08` | `ELEM_MINUTE_HAND` | Analog Minute Hand | 1 (RAW) | Rotated around `extra1=(pivot_x, pivot_y)` |
| `0x09` | `ELEM_MINUTE_TENS` | Digital Minute Tens (`M1`) | 10 (`0..9`) | Single digit (`0..5`) |
| `0x0A` | `ELEM_MINUTE_UNITS` | Digital Minute Units (`M2`) | 10 (`0..9`) | Single digit (`0..9`) |
| `0x0B` | `ELEM_SECOND_HAND` | Analog Second Hand | 1 (RAW) | Rotated around `extra1=(pivot_x, pivot_y)` |
| `0x0C` | `ELEM_SECOND_TENS` | Digital Second Tens (`S1`) | 10 (`0..9`) | Single digit (`0..5`), updates every 10s |
| `0x0D` | `ELEM_SECOND_UNITS` | Digital Second Units (`S2`) | 10 (`0..9`) | Single digit (`0..9`), updates every 1s |
| `0x0E` | `ELEM_COLON_BLINK` | Blinking time separator (`:`) | 1–2 | Toggles every 1s (frame 0 visible on tick) |
| `0x10` | `ELEM_WEEKDAY` | Weekday (`SEG..DOM` / `MON..SUN`) | 7 | Requires `extra1=data_offset`, `extra2=total_h<<16` |
| `0x12` | `ELEM_MONTH` | Month (`01..12`) | 10 (`0..9`) | 2 digits |
| `0x14` | `ELEM_DAY` | Day of month (`01..31`) | 10 (`0..9`) | 2 digits |
| `0x15` | `ELEM_HEART_RATE` | Heart rate (`BPM`) | 11 (`0..9,-`) | Up to 3 digits |
| `0x16` | `ELEM_STEPS` | Step count | 11 (`0..9,-`) | Up to 5 digits |
| `0x1B` | `ELEM_PREVIEW` | Selector thumbnail | 1 | `168×200` RLE |

### 4.4 Display Resolution Proof (`240 × 284`)

1. Both analog hands (`0x05`, `0x08`) specify exact rotation pivot **`(120, 142)`** (`0x0078, 0x008E`), and both static hub layers (`#7` `14×14` at `(113, 135)`, `#10` `10×10` at `(115, 137)`) center identically on `(120, 142)` → `2 × 120 = 240`, `2 × 142 = 284`.
2. In the `168 × 200` preview thumbnail (`#11`), the exact center of the clock hub sits at `(83.5, 99.5)` — dead center of `168 × 200` (`168 / 240 = 0.7000`, `200 / 284 = 0.7042`).
3. Giant digit pair (`#2`, width `71` each at `x=46`): `46 + 71 + 6 + 71 + 46 = 240` (symmetric 46px margins).

---

## 5. Sprite Blob Format (`AA 55`, RGB565-BE Raw & Row-Indexed RLE)

### 5.1 16-Byte Sprite Header (Little-Endian)

```text
Offset  Size  Type    Field
0x00    2     u16le   magic      : 0x55AA (wire bytes: AA 55)
0x02    2     u16le   flags      : 0 = raw uncompressed RGB565-BE, 1 = row-indexed RLE RGB565-BE
0x04    2     u16le   width      : sprite width in pixels
0x06    2     u16le   height     : total sprite height in pixels (= frame_height * num_frames)
0x08    4     u32le   blob_size  : total size of this blob in bytes (including 16B header)
0x0C    4     u32le   reserved   : 0x00000000
```

### 5.2 Pixel Format — RGB565 Big-Endian (`>H`)

Each pixel is a **big-endian 16-bit RGB565** value: `((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)`, packed as `>H`.
Verified on neutral gray anti-aliasing pixels in the hub sprite (`0x8410` = `R=16, G=32, B=16` = pure 50% gray; `0xD69A` = light gray; `0x528A` = dark gray; `0x0000` = black/transparent).

### 5.3 Raw Mode (`flags == 0`)

- Used for rotated elements (hour & minute hands) where firmware samples arbitrary `(x, y)` coordinates during affine rotation.
- Payload immediately follows the 16B header: `width × height × 2` bytes (`blob_size == 16 + width * height * 2`).

### 5.4 Row-Indexed RLE Mode (`flags == 1`)

- At blob offset `0x10`, an array of **`height` `uint32` little-endian offsets** gives the start of each scanline in **16-bit words** (`byte_offset = row_offset[y] * 2`) relative to the start of the blob (`row_offset[0] == (16 + 4 * height) // 2`).
- Identical scanlines share the same word offset (deduplication), yielding strong compression (e.g. `18.6%` of raw size on the `168×200` preview, `23.7%` on the `71×1260` giant digits).
- Each scanline is a sequence of packets until exactly `width` pixels are decoded. Every packet starts with a **16-bit little-endian control word `ctrl`** followed by `pattern_len` RGB565-BE pixels (`2 * pattern_len` bytes):

```python
if (ctrl & 0x8000) == 0:
    pattern_len = ctrl & 0x03FF          # 1..1023 pixels following ctrl
    repeat_count = (ctrl >> 10) & 0x1F   # 1..31 repetitions
else:
    repeat_count = ctrl & 0x03FF         # 1..1023 repetitions (used for runs >= 32)
    pattern_len = (ctrl >> 10) & 0x1F    # 1..31 pixels following ctrl
# Emit: pattern_pixels * repeat_count
```

Examples from the captured sample:
- `0b 04` (`ctrl = 0x040B`): `bit15=0`, `pattern_len=11`, `repeat=1` → 11 literal pixels.
- `01 48` (`ctrl = 0x4801`): `bit15=0`, `pattern_len=1`, `repeat=18` → 1 pixel (`0x0000`) repeated 18×.
- `76 84` (`ctrl = 0x8476`): `bit15=1`, `pattern_len=1`, `repeat=118` → 1 pixel (`0x630B`) repeated 118×.

---

## 6. Anti-Brick Safety Invariants (W9 Audit Checklist)

Implemented and enforced across [`watchface/packer.py`](../watchface/packer.py) and [`watchface/uploader.py`](../watchface/uploader.py):

1. **Strict `image_id == 0x2799` Allowlist:** Both `packer.py` and `uploader.py` hard-reject every other Realtek image ID (e.g., bootloader/OTA header/patch/app/ROM/system config slots such as `0x2790`–`0x2798`, `0x0000`, `0xFFFF`) with `UnsafeImageError`, checked at pack time, validation time, `confirm_image_id`, and before DFU opcodes `0x06`, `0x01`, `0x02`, and `0x03`.
2. **Strict `ic_type == 0x09` Enforcement:** Verified in both the package header and live `d0ff/fff1` pre-flight read (`WrongICTypeError` on mismatch).
3. **Battery Floor (`>= 30%`):** Pre-flight read of `180f/2a19` must report `30 <= pct <= 100` before entering OTA mode (`d0ff/ffd1`).
4. **Size Bounds:** Enforces `1088 <= total_size <= 1,048,576` bytes and exact `total_size == 1024 + payload_len` match.
5. **Safe-by-Default `dry_run=True` + Explicit Dual Opt-In:** `RealtekDFUUploader.upload()` defaults to `dry_run=True` (performing zero BLE writes). Live writes require explicit `dry_run=False, confirm_image_id=0x2799`.
6. **Mandatory `0x03` Validation Gate Before `0x04` Activation:** Cmd `0x04` (Activate Image & Reset) is **never** sent unless cmd `0x03 99 27` returns `10 03 01` (`status == 0x01`).
7. **Pluggable AES Key With Fail-Closed Guard:** If the target reports AES enabled (`ota_mode & 0x02`) and `aes_key` is `None` or not 32 bytes, `MissingOTAKeyError` aborts before any write occurs.
8. **Offline Test Isolation:** Neither `packer.py` nor `uploader.py` imports BlueZ/GLib or opens any Bluetooth socket; all hardware operations go through an injected `DFUTransport` interface.

---

## 7. Declarative `WatchfaceBlueprint` JSON (schema v1)

[`watchface/blueprint.py`](../watchface/blueprint.py) compiles a plain JSON document — a **blueprint** — into the same audited `0x2799` package the hand-coded builders produce. It is the format behind the Pulso Watchface Studio (presets, saved gallery, photo wallpapers), the `GeminiWatchfaceDesigner` AI output, and `watchgui/design_gallery.py`.

### 7.1 Document Shape

```json
{
  "schema_version": 1,
  "name": "Arch Cyan Tech Dashboard",
  "description": "",
  "background": {
    "type": "solid",
    "color_top": "#000000", "color_bottom": "#000000",
    "grid_color": "#0D1A22", "grid_step": 16,
    "image_path": null, "image_darken": 0.45,
    "brackets_color": "#0096A8"
  },
  "shapes":  [ { "kind": "line", "x0": 14, "y0": 14, "x1": 40, "y1": 14,
                 "color": "#0096A8", "fill": null, "border": null, "width": 2,
                 "radius": 6, "chamfer": 8, "text": "", "font_size": 10,
                 "font_weight": "bold", "icon_name": "", "segments": 10,
                 "lit_segments": 0 } ],
  "widgets": [ { "role": "hour_tens", "x": 17, "y": 50, "w": 44, "h": 68,
                 "font_size": 73, "font_weight": "bold", "color": "#F4F8FF",
                 "outline_color": null, "fill_color": null,
                 "colon_style": "square", "locale": "pt" } ]
}
```

- Round-trips through `WatchfaceBlueprint.from_dict()` / `from_json()` (frozen `BackgroundSpec`, `ShapeSpec`, `WidgetSpec` dataclasses) and `.to_dict()` / `to_json()`.
- The dict-level Studio validator requires **every** key of the example above to be present — build documents with the factories `watchgui.design_gallery.default_blueprint()` / `default_background()` / `default_shape()` / `default_widget()` rather than by hand.
- `schema_version` must be exactly **`1`**; `1..14` widgets are allowed (hard limit enforced by both validators).
- Every colour is a strict `#RRGGBB` string; the optional `outline_color` / `fill_color` fields may be `null`, and `background.brackets_color` may be `null` for `watchface.blueprint.validate_blueprint()` (the dict-level Studio validator requires it to be a `#RRGGBB` value).
- A one-line machine-readable summary lives in `watchface.blueprint.BLUEPRINT_SCHEMA_DOC`.

### 7.2 Background Modes (`background.type`)

| `type` | Rendered by `render_blueprint_background()` |
| --- | --- |
| `solid` | Flat `color_top` fill |
| `gradient` | Vertical `color_top` → `color_bottom` interpolation over all 284 rows |
| `grid` | `color_top` base plus `grid_color` hairlines every `grid_step` px (both axes) |
| `image` | **Custom photo wallpaper**: `image_path` is opened and centre-cropped/covered to exactly `240×284` (`PIL.ImageOps.fit`), then blended toward black by `image_darken` (validated `0..0.9`; the Studio slider caps at `0.85`) |

When `brackets_color` is not `null`, four 12 px corner brackets are drawn over any mode. Decorative `shapes` are rasterised after the background with `kind` in `line`, `rect`, `rounded_rect`, `chamfer_card`, `circle`, `text` (the schema also accepts `ruler`, `led_bar`, `icon`, which `design_gallery` validates but the blueprint background renderer does not yet paint).

### 7.3 Widget Roles (`widgets[].role`)

Each widget carries `role`, integer `x/y/w/h` (pixels, `w` = **per-digit** width), `font_size`, `font_weight` (`light|regular|medium|bold`), `color`, optional `outline_color`/`fill_color`, plus `colon_style` (`square|round`, `colon_blink` only) and `locale` (`pt|en`, `weekday` only).

| Role | `element_type` | Frames | Bbox width |
| --- | --- | ---: | --- |
| `hour_tens` / `hour_units` | `0x06` / `0x07` | 10 (`0..9`) | `w` |
| `minute_tens` / `minute_units` | `0x09` / `0x0A` | 10 (`0..9`) | `w` |
| `second_tens` / `second_units` | `0x0C` / `0x0D` | 10 (`0..9`) | `w` |
| `colon_blink` | `0x0E` | 2 (lit/blank) | `w` |
| `battery` | `0x04` | 10 (`0..9`) | `3 × w` |
| `weekday` | `0x10` | 7 (`SEG..DOM` / `MON..SUN`) | `w` |
| `day` / `month` | `0x14` / `0x12` | 10 (`0..9`) | `2 × w` |
| `heart_rate` | `0x15` | 11 (`0..9,-`) | `3 × w` |
| `steps` | `0x16` | 11 (`0..9,-`) | `5 × w` |

The multipliers mirror the hardware table in §4.3.1: overlap/bounds checks use the **expanded** box `x .. x + mult*w`, `y .. y + h`.

### 7.4 Validation

Two never-raising validators return a list of human-readable errors (`[]` = valid):

- `watchface.blueprint.validate_blueprint(bp)` — object level: schema version, widget count, `#RRGGBB` colours, background type/grid/darken ranges, role/locale/colon-style legality, positive sizes, full `240×284` containment, and **zero axis-aligned bounding-box overlap** between any two widgets (touching edges are allowed).
- `watchgui.design_gallery.validate_blueprint(bp_dict)` — dict level, the contract used by the Studio gallery, saved designs and AI output (`check_preset_geometry()` is the geometry-only subset).

`compile_blueprint()` raises `BlueprintValidationError` (`.errors` tuple) before touching any sprite data when validation fails.

### 7.5 Compilation Pipeline (`compile_blueprint()`)

1. **Validate** — `validate_blueprint(bp)`; any error raises `BlueprintValidationError`.
2. **Background** — `render_blueprint_background(bp)` rasterises the `240×284` RGB background, brackets and shapes.
3. **Static layer** — the background becomes one `ELEM_STATIC` (`0x01`) element encoded as RGB565-BE.
4. **Widgets** — each role is mapped to its `element_type` (§7.3) and rendered into a glyph sheet (`watchface.dynamic.render_digit_sheet` / `render_weekday_sheet`); identical sheets are deduplicated through `shared_blob_index`, `colon_blink` becomes a 2-frame lit/blank sheet, `weekday` uses `pt`/`en` labels.
5. **Selector thumbnail** — a `168×200` `ELEM_PREVIEW` (`0x1B`) element is appended.
6. **Pack** — `watchface.packer.pack_watchface_image(elems, ic_type=0x09, image_id=0x2799)` emits the 1024-byte Realtek header (with the §3 `auth.image_hash`) plus the `AA BB CC DD` payload.
7. **Audit** — `validate_package(pkg, raise_on_unsafe=True)` must return `valid=True` with no warnings, otherwise `compile_blueprint()` raises `ValueError` and no package escapes.

Because compilation funnels through the same allowlist as every other builder, blueprint output inherits all §6 anti-brick invariants: `image_id == 0x2799` only, `ic_type == 0x09`, size bounds, 4-byte payload alignment, and a package that `RealtekDFUUploader` still gates behind `dry_run=True`, battery ≥ 30 %, and the mandatory `0x03` → `0x04` sequence.

`watchgui/studio_model.WatchfaceStudioModel.build_blueprint()` wraps this pipeline with an LRU cache keyed on canonical blueprint JSON + background-photo `(mtime_ns, size)` + sample values, and `render_blueprint_preview_only()` / `render_thumbnail()` re-composite previews from an already-compiled package (including the blinking-`:` simulation) without ever rebuilding the `.bin`.

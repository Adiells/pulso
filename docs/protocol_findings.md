# Phase 1 — BLE Protocol Specification & Reverse-Engineering Findings

- **Date:** 2026-11-29
- **Target Hardware:** WearPro `c63C2` smartwatch (`Smart Watch`, Realtek RTL8762 family, `IC_TYPE=0x09`)
- **BLE MAC:** `D9:7A:7B:CD:A0:10` (Public address)
- **Classic MAC:** `12:A2:00:49:0D:AF` (`Watch AudioA010`)
- **Sources:**
  1. Live BlueZ D-Bus GATT dump & probing via [`tools/probe_protocol.py`](../tools/probe_protocol.py)
  2. Full Android WearPro capture (`/tmp/wearpro_btsnoop/btsnoop_hci.log`, 3,437 HCI records, 990 ATT frames, 437.98 s) decoded via [`tools/parse_btsnoop.py`](../tools/parse_btsnoop.py)

---

## 1. Executive Summary

Plan B (`btsnoop_hci.log`) **completely unlocked** both the WearPro command channel and the Realtek DFU watchface upload sequence:

| Capability | Channel | Protocol / Format | Verification |
| --- | --- | --- | --- |
| Live BLE Connect & GATT Resolve | BlueZ `org.bluez` | Requires LE discovery filter (`Transport="le"`), ATT **MTU = 247** (244B ATT payload) | Verified live |
| Primary Command Channel | `c1a1` (TX, `write-without-response`) / `c1a2` (RX, `notify`) | `0x55 0x20` (TX) / `0x55 0x30` (RX) + **CRC-8** (`poly=0x1D`, reflected `0xB8`, `init=0xFF`, `xorout=0x00`) | **137/137 frames matched (100%)** |
| Handshake / Firmware Info | `c1a1` → `c1a2` | `grp=0x01, sub=0x12` → `grp=0x01, sub=0x13` | Verified in capture (`01 17 61 04 00 4e ee`) |
| Time Sync | `c1a1` → `c1a2` | `grp=0x02, sub=0x20`, 10B (`YY MM DD HH mm SS fmt tz_sign tz_h tz_m`) | Verified in capture (2 sessions) |
| Battery Query | `c1a1` → `c1a2` (and SIG `2a19`) | `grp=0x04, sub=0x40` → `<pct:u8> <charging:u8>`; also `2a19` read (`0x50` = 80%, `0x5a` = 90%) | Verified live (`2a19`) & in capture (`04/40`) |
| Find Watch | `c1a1` → `c1a2` (and SIG `2a06`) | `grp=0x05, sub=0x50` (empty payload, echoed ACK); `2a06` (`0x02`/`0x00`) also accepted | Verified in capture (`05/50`) & live (`2a06`) |
| Push Notification | `c1a1` → `c1a2` | `grp=0x06, sub=0x60`, `<app_type:u8> <utf16le_text>` | Verified in capture (`0x07` WhatsApp, 67 chars / 134B UTF-16LE) |
| Weather & Forecast | `c1a1` → `c1a2` | `0e/e1` (pressure/alt), `03/30` (current), `03/81` (4-day forecast) | Verified in capture |
| Watchface Upload | `d0ff/ffd1` → reboot into `6287` DFU (`6387` data / `6487` ctrl) | Realtek Bee2 OTA/DFU (`image_id=0x2799`, 2048B check buffers, 240B chunks, word-XOR CRC-16, AES-ECB transport encryption enabled) | **36/36 buffer checks matched (100%)**, 73,616B extracted |

**Important:** Normal WearPro operation **never** uses `01ff` (`ff02`/`ff03`). All app-to-watch commands run exclusively over **`c3e6c1a0-e966-1000-8000-be99c223df6a`**: TX on **`c1a1`** (handle `0x0021`, `write-without-response`), RX on **`c1a2`** (handle `0x001e`, `notify`, CCCD `0x001f` = `01 00`).

---

## 2. Exact GATT Map Observed on Hardware (`D9:7A:7B:CD:A0:10`)

### 2.1 Normal Operating Mode (9 Services, 27 Characteristics, MTU = 247)

| Service (short) | Service Full UUID | Normal Handle | Char (short) | Char Full UUID | Flags | Descriptors |
| --- | --- | --- | --- | --- | --- | --- |
| `1801` | `00001801-0000-1000-8000-00805f9b34fb` | `0x0003` | `2a05` | `00002a05-0000-1000-8000-00805f9b34fb` | `indicate` | `2902` |
| `1800` | `00001800-0000-1000-8000-00805f9b34fb` | `0x0007..0x000d` | `2a00`, `2a01`, `2a04`, `2aa6` | Bluetooth SIG base | `read` | — |
| `01ff` (Realtek DTS) | `000001ff-3c17-d293-8e48-14fe2e4da212` | `0x0010` | `ff02` | `0000ff02-0000-1000-8000-00805f9b34fb` | `write` | — |
| `01ff` | `000001ff-3c17-d293-8e48-14fe2e4da212` | `0x0012` | `ff03` | `0000ff03-0000-1000-8000-00805f9b34fb` | `notify` | `2902` |
| `01ff` | `000001ff-3c17-d293-8e48-14fe2e4da212` | `0x0015` | `ff04` | `0000ff04-0000-1000-8000-00805f9b34fb` | `read`, `write` | — |
| `fee7` (WeRun) | `0000fee7-0000-1000-8000-00805f9b34fb` | `0x0018` | `fea1` | `0000fea1-0000-1000-8000-00805f9b34fb` | `read`, `notify` | `2902` |
| `fee7` | `0000fee7-0000-1000-8000-00805f9b34fb` | `0x001b` | `fec9` | `0000fec9-0000-1000-8000-00805f9b34fb` | `read` | — |
| **`c1a0` (WearPro CMD)** | `c3e6c1a0-e966-1000-8000-be99c223df6a` | **`0x001e`** | **`c1a2`** | `c3e6c1a2-e966-1000-8000-be99c223df6a` | **`notify`** | `2902` (`0x001f`) |
| **`c1a0`** | `c3e6c1a0-e966-1000-8000-be99c223df6a` | **`0x0021`** | **`c1a1`** | `c3e6c1a1-e966-1000-8000-be99c223df6a` | **`write-without-response`** | — |
| `c1a0` | `c3e6c1a0-e966-1000-8000-be99c223df6a` | `0x0023` | `c1a3` | `c3e6c1a3-e966-1000-8000-be99c223df6a` | `notify` | `2902` |
| `1802` (Immediate Alert) | `00001802-0000-1000-8000-00805f9b34fb` | `0x0027` | `2a06` | `00002a06-0000-1000-8000-00805f9b34fb` | `write-without-response` | — |
| `d0ff` (Realtek OTA) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `0x002a..0x003c` | `ffd1..ffd5`, `ffd8`, `fff1..fff3`, `ffe0` | Bluetooth SIG base (`0000xxxx-0000-1000-8000-00805f9b34fb`) | `ffd1`/`ffd8`: WNR; `fff2`: W; others: R | — |
| `180f` (Battery) | `0000180f-0000-1000-8000-00805f9b34fb` | `0x003f` | `2a19` | `00002a19-0000-1000-8000-00805f9b34fb` | `read`, `notify` | `2902` |
| `6287` (Realtek DFU) | `00006287-3c17-d293-8e48-14fe2e4da212` | `0x0043`, `0x0045` | `6387`, `6487` | Realtek base (`00006x87-3c17-d293-8e48-14fe2e4da212`) | `6387`: WNR; `6487`: W+N | `2902` |

### 2.2 OTA/DFU Bootloader Mode (`conn=0x0004` after writing `0x01` to `ffd1`)
When the watch enters Realtek OTA/DFU mode, it disconnects and re-advertises with a minimal 3-service GATT table (`1801`, `1800`, and `6287`):
- `0x0010`: `00006387-3c17-d293-8e48-14fe2e4da212` (`write-without-response`, DFU **Data** pipe)
- `0x0012`: `00006487-3c17-d293-8e48-14fe2e4da212` (`write`, `notify`, DFU **Control** pipe; CCCD at `0x0013`)

*(Note: because `0x0010` and `0x0012` overlap the normal-mode handle numbers of `ff02`/`ff03`, parsers with a single global handle table will label OTA-mode DFU frames as `ff02`/`ff03` unless scoped per connection handle.)*

### 2.3 Safe Readable Characteristics Observed Live
| Char | Raw Hex | Decoded |
| --- | --- | --- |
| `1800/2a00` | `53 6d 61 72 74 20 57 61 74 63 68 09 00` | `"Smart Watch\x09\x00"` (name + `0x09` IC type) |
| `01ff/ff04` | `53 6d 61 72 74 20 57 61 74 63 68` | `"Smart Watch"` |
| `fee7/fea1` | `01 00 00 00` | WeRun steps: flags=`0x01`, 0 steps |
| `fee7/fec9` / `d0ff/ffd2` | `d9 7a 7b cd a0 10` | BLE MAC `D9:7A:7B:CD:A0:10` |
| `d0ff/ffd3` | `00 f0 0e 58` | Realtek Patch Version (`0x580ef000` LE) |
| `d0ff/ffd4` | `71 11 06 e8` | Realtek App Version (`0xe8061171` LE) |
| `d0ff/fff1` | `09 01 00 07 00 08 00 00 f0 0f 00 00` | `ic_type=0x09` (RTL8762), `spec_ver=0x01`, `ota_mode=0x0007` (bit 0: buffer check, bit 1: AES enabled, bit 2: AES mode), `max_buf=0x0800` (2048B) |
| `d0ff/ffe0` | `01 00 00 01 00 20 00 00 00 f0 0e 58 71 11 06 e8` | Active bank/image version table (`ffd3` + `ffd4` at bytes 8..15) |
| `d0ff/fff3` | `12 00` | Realtek OTA Protocol Type = `0x0012` |
| `180f/2a19` | `50` (live) / `5a` (btsnoop) | Battery 80% / 90% |

---

## 3. Verified `c1a1` / `c1a2` Command Protocol (`0x55 0x20` / `0x55 0x30`)

### 3.1 Framing Structure (Verified on 137/137 Frames)

Every frame sent on **`c1a1`** (`write-without-response`) and received on **`c1a2`** (`notify`) consists of an **8-byte L1 header** followed by an **L2 TLV command payload**:

```text
Offset  Size  Endian  Field
------  ----  ------  -----------------------------------------------------------
0       1     -       magic       : 0x55 (fixed)
1       1     -       direction   : 0x20 = TX (App -> Watch), 0x30 = RX (Watch -> App)
2..3    2     BE      l2_len      : uint16 = len(frame) - 8 = 5 + val_len
4..5    2     BE      checksum    : 0x00, crc8_wearpro(frame[8:])
6..7    2     BE      seq         : uint16 monotonically incrementing sequence ID (echoed in RX)
------  ----  ------  -----------------------------------------------------------
8       1     -       cmd_group   : Command group byte (e.g. 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x0a, 0x0e, 0x70)
9       1     -       reserved    : 0x00 (version / flags; 0x00 in all 137 frames)
10      1     -       subcmd      : Subcommand byte (e.g. 0x12->0x13, 0x20, 0x40, 0x50, 0x60)
11..12  2     BE      val_len     : uint16 = len(value)
13..    N     -       value       : Command-specific payload bytes (length = val_len)
```

### 3.2 Proven Checksum Formula (`137/137` Frames Matched — 100%)

Bytes `4..5` are `0x00 <crc8>` where `<crc8>` is **CRC-8 reflected with polynomial `0x1D` (reflected `0xB8`), `init = 0xFF`, `xorout = 0x00`** computed strictly over the L2 payload `frame[8:]` (does **not** include the L1 header or `seq`):

```python
def crc8_wearpro(l2_payload: bytes) -> int:
    crc = 0xFF
    for b in l2_payload:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xB8 if (crc & 1) else (crc >> 1)
    return crc & 0xFF
```

Check vectors from capture:
- `01 00 12 00 00` → `0x05` (`00 05`)
- `04 00 40 00 00` → `0xb4` (`00 b4`)
- `05 00 50 00 00` → `0x40` (`00 40`)
- `06 00 60 00 00` → `0x2d` (`00 2d`)
- `02 00 20 00 0a 1a 0b 1d 11 19 38 00 01 03 00` → `0xf4` (`00 f4`)

### 3.3 Connection Initialization Sequence Observed in Capture
1. Negotiate MTU (`247` bytes; watch initiates `MTU Request 0x00f7`).
2. Enable notifications on `c1a2` CCCD (`0x001f` ← `01 00`).
3. Send handshake `01/12` → watch replies `01/13` (firmware/HW info). *(Note: in `conn=0x0002`, before the watch was ready, WearPro retried `01/12` every 3s with the same `seq`.)*
4. Send config/profile/time sync (`02/27`, `02/23`, `02/22`, `02/20`, `02/01`, `02/2e`).
5. Sync health history (`0a/a6`, `0a/a0`), query battery (`04/40`), push weather (`0e/e1`, `03/30`, `03/81`).

---

## 4. Complete Command Catalog (All 15 Observed Commands)

### 4.1 Handshake / Device & Firmware Info (`01/12` → `01/13`)
- **TX (`01/12`, `val_len=0`):**
  ```text
  55 20 00 05 00 05 <seq:u16be> 01 00 12 00 00
  ```
- **RX (`01/13`, `val_len=7`):**
  ```text
  55 30 00 0c 00 7d <seq:u16be> 01 00 13 00 07 01 17 61 04 00 4e ee
  ```
  - `01 17 61`: firmware version bytes (`1.23.97` decimal / `0x01, 0x17, 0x61`)
  - `04 00`: hardware/capability flags (`0x0004` LE)
  - `4e ee`: project/device identifier (`0xee4e` LE)

### 4.2 Time Sync (`02/20`)
- **TX (`02/20`, `val_len=10`):**
  ```text
  55 20 00 0f 00 <crc> <seq:u16be> 02 00 20 00 0a <YY> <MM> <DD> <HH> <mm> <SS> <fmt> <tz_sign> <tz_h> <tz_m>
  ```
  - Example (`2026-11-29 17:25:56 UTC-03:00`):
    - TX: `55 20 00 0f 00 f4 00 44 02 00 20 00 0a 1a 0b 1d 11 19 38 00 01 03 00`
    - RX: `55 30 00 06 00 7b 00 44 02 00 20 00 01 00` (`status=0x00` OK)
  - Field encoding:
    - `YY`: `year - 2000` (`0x1a` = 26 → 2026)
    - `MM`: month `1..12` (`0x0b` = 11)
    - `DD`: day `1..31` (`0x1d` = 29)
    - `HH`: hour `0..23` (`0x11` = 17)
    - `mm`: minute `0..59` (`0x19` = 25)
    - `SS`: second `0..59` (`0x38` = 56)
    - `fmt`: `0x00` (24-hour format; `0x01` = 12-hour)
    - `tz_sign`: `0x00` = UTC+, `0x01` = UTC- (`0x01` for Brazil UTC-3)
    - `tz_h`: absolute timezone offset hours (`0x03` = 3h)
    - `tz_m`: timezone offset minutes (`0x00` = 0m)

### 4.3 Battery Query (`04/40`)
- **TX (`04/40`, `val_len=0`):**
  ```text
  55 20 00 05 00 b4 <seq:u16be> 04 00 40 00 00
  ```
- **RX (`04/40`, `val_len=2`):**
  ```text
  55 30 00 07 00 29 00 5e 04 00 40 00 02 5a 01   # 90%, charging=1
  55 30 00 07 00 13 00 76 04 00 40 00 02 64 01   # 100%, charging=1
  ```
  - Byte 0: battery percentage `0..100` (`0x5a` = 90%, `0x64` = 100%)
  - Byte 1: charging/power status (`0x01` = charging / external power, `0x00` = discharging)

### 4.4 Find Watch (`05/50`)
- **TX (`05/50`, `val_len=0`):**
  ```text
  55 20 00 05 00 40 <seq:u16be> 05 00 50 00 00
  ```
- **RX (`05/50`, `val_len=0` — echoed ACK):**
  ```text
  55 30 00 05 00 40 <seq:u16be> 05 00 50 00 00
  ```
  - Confirmed at `t=37.033s` (`seq=0x0063`, RX latency 710 ms). WearPro did **not** write to `2a06` during this session, though `2a06` (`0x02`/`0x00`) is also exposed by the watch.

### 4.5 Push Notification (`06/60`)
- **TX (`06/60`, `val_len = 1 + len(utf16le_bytes)`):**
  ```text
  55 20 <l2_len:u16be> 00 <crc> <seq:u16be> 06 00 60 <val_len:u16be> <app_type:u8> <text_utf16le...>
  ```
- **RX (`06/60`, `val_len=0` — ACK):**
  ```text
  55 30 00 05 00 2d <seq:u16be> 06 00 60 00 00
  ```
- **Observed live capture (`#982`, `t=235.398s`):**
  - `app_type = 0x07` (WhatsApp)
  - `text = "Carlos : Mano, talvez compense mais, pq aí a gente teria mais do..."` (67 UTF-16 code units = 134 bytes, no NUL terminator; full ATT Write Command = 148 bytes, sent in a **single** BLE packet under MTU 247).
  - Note WearPro truncated the message at **67 characters** with `"..."` (leaving generous margin below the 244B ATT payload limit: `244 - 14 = 230B` = 115 UTF-16LE chars max single-packet).
  - Known/candidate `app_type` values: `0x07` = WhatsApp (confirmed in capture); generic/SMS/other apps typically map to small enum IDs (`0x01`..`0x16` — default to `0x07` or `0x01`/`0x02`/`0x03` as configurable parameter until other apps are captured).

### 4.6 Additional Commands Decoded from Capture

| Group/Sub | Direction | Value Len | Observed Hex Example | Decoded Semantics |
| --- | --- | ---: | --- | --- |
| `02/27` | TX → RX | 4 → 0 | `07 00 3c 00` | Config/interval setting (`u16le=7`, `u16le=60` min) → empty ACK |
| `02/23` | TX → RX | 43 → 0 | `00 23 a8 3a 88 13 00 00 c7 07 01 01 6d 1e ea 00 1a <UTF-16LE "Adiel Emilson">` | User profile: gender(`0`), age(`35`), height(`168` cm), weight(`58` kg), step_goal(`5000` u32le), DOB(`1991-01-01`), user_id(`0x00ea1e6d` u32le), `name_bytes(26)` + UTF-16LE name |
| `02/22` | TX → RX | 4 → 0 | `88 13 00 00` | Daily step goal (`5000` u32le) → empty ACK |
| `02/01` | TX → RX | 2 → 0 | `00 00` | Display/unit/language setting (`00 00`) → empty ACK |
| `02/2e` → `02/2f` | TX → RX | 0 → 74 | `00..00 03 00..00 01 07 00 13 00 7f 00 28 00 00 88 13 00 00 00 01 01` | Read all watch settings/alarms/reminders (74B struct; bytes `67..70` = `5000` step goal, `07 00 13 00 7f` = DND/reminder 07:00–19:00 days mask `0x7f`) |
| `0a/a6` → `0a/ac` | TX → RX | 1 → 12 | TX `03` → RX `00 * 12` | Query today's activity summary (`0x03`) → 12B (steps, distance, calories) |
| `0a/a0` → `0a/a2..a5` | TX → RX | 7 → 0 | TX `<type> <YY MM DD HH mm SS>` (types `01`→`a2`, `02`→`a4`, `03`→`a3`, `04`→`a5`) | Pull historical health data since timestamp (`01`=steps/HR, `02`=sleep, `03`=sport, `04`=SpO2/BP) |
| `0e/e1` | TX → RX | 5 → 0 | `01 9c 27 fb ff` | Atmospheric pressure / altitude calibration (`0x01`, `10140` = 1014.0 hPa u16le, `-5` m i16le) |
| `03/30` | TX → RX | 9 → 0 | `17 21 00 1d 3e 04 36 11 17` | Current weather: min `23°C`, max `33°C`, cond `0x00`, curr `29°C`, humidity `62%`, UV `4`, wind/visibility `54, 17, 23` |
| `03/81` | TX (no RX) | 12 | `17 22 01  18 21 02  18 21 02  18 22 02` | 4-day weather forecast: 4 × `[min_C, max_C, cond_code]` |
| `70/3f` | TX → RX | 19 → 0 | `03` + 6 × `YY MM DD` (`24-10-21`..`24-11-07`) | Cycle/calendar reminder dates (`count/mode=0x03`, 6 dates) |

---

## 5. Realtek DFU Watchface Upload Protocol (`t ≈ 143s..176s`)

### 5.1 Pre-OTA Inspection & Entering OTA Mode (`conn=0x0003`)
1. Read `d0ff/fff3` (`0x003c`) → `12 00` (OTA protocol type `0x0012`).
2. Read `180f/2a19` (`0x003f`) → `5a` (90% battery check before flashing).
3. Read `d0ff/fff1` (`0x0036`) → `09 01 00 07 00 08 00 00 f0 0f 00 00` (IC `0x09`, spec `0x01`, mode `0x0007`, buffer `2048B`).
4. Read `d0ff/ffd2` (`0x002c`) → `d9 7a 7b cd a0 10` (MAC).
5. Read `d0ff/ffe0` (`0x003a`) → `01 00 00 01 00 20 00 00 00 f0 0e 58 71 11 06 e8` (image version table).
6. **Enter OTA mode:** Write Command (`0x52`) to **`d0ff/ffd1`** (`0x002a`): **`01`** (`t=153.226s`).
7. Watch reboots into Realtek DFU bootloader (~2.2s) and reconnects on `conn=0x0004` exposing only `1801`, `1800`, and `6287` (`6387` at `0x0010` = DFU Data WNR, `6487` at `0x0012` = DFU Control W+N, CCCD at `0x0013`).

### 5.2 DFU Handshake, Transfer, Validation & Activation (`conn=0x0004`)

| Step | Time | Handle (UUID) | Op | Payload Hex | Meaning |
| --- | --- | --- | --- | --- | --- |
| 1 | 157.136s | `0x0013` (`2902`) | Write Req | `01 00` | Enable notifications on DFU Control (`6487`) |
| 2 | 157.237s | ATT | MTU Req/Rsp | `00 01` → `f7 00` | Negotiate ATT MTU = **247** (`0x00f7`) |
| 3 | 157.332s | `0x0012` (`6487`) | Write Req | `09` | **Enable Buffer Check Mode** |
| 4 | 157.401s | `0x0012` (`6487`) | Notify | `10 09 01 00 08 f7 00` | ACK `0x09`: `status=0x01` (OK), `max_buf=0x0800` (**2048B**), `mtu=0x00f7` (**247B**) |
| 5 | 157.413s | `0x0012` (`6487`) | Write Req | `07 06 00 11 00 00 00 f4 01` | **Update Conn Params**: `min_int=6` (7.5ms), `max_int=17` (21.25ms), `latency=0`, `timeout=500` (5.0s) |
| 6 | 157.967s | `0x0012` (`6487`) | Notify | `10 07 01` | ACK `0x07`: `status=0x01` (OK) |
| 7 | 167.500s | `0x0012` (`6487`) | Write Req | `06 99 27` | **Report Target Image Info**: `image_id = 0x2799` (LE `99 27` = watchface slot) |
| 8 | 167.552s | `0x0012` (`6487`) | Notify | `10 06 01 00 10 00 00 00 00 00 00` | ACK `0x06`: `status=0x01`, `orig_ver=0x00001000`, `offset=0x00000000` |
| 9 | 167.563s | `0x0012` (`6487`) | Write Req | `01 66 ec 9e 71 91 ff 20 d1 ef fb 93 15 ba 2d 64 77` | **Start DFU**: 16-byte AES-ECB encrypted Realtek `T_IMG_CTRL_HEADER_FORMAT` (12B header + 4B zero pad) |
| 10 | 167.642s | `0x0012` (`6487`) | Notify | `10 01 01` | ACK `0x01`: `status=0x01` (OK) |
| 11 | 167.653s | `0x0012` (`6487`) | Write Req | `02 99 27 0c 00 00 00` | **Receive FW Image**: `image_id=0x2799`, `start_offset=0x0000000c` (**12**) |
| 12 | 167.65..172.47s | `0x0010` (`6387`) | Write Cmd × 324 | 36 buffers of up to **240B** chunks | Buffer 0: `8×240 + 116 = 2036B` (`0x07f4`); Buffers 1–34: `8×240 + 128 = 2048B` (`0x0800`); Buffer 35: `8×240 + 28 = 1948B` (`0x079c`) |
| 13 | after each buf | `0x0012` (`6487`) | Write Req | `0a <len:u16le> <crc:u16le>` | **Buffer Check** (36 total, e.g. `0a f4 07 42 7e`, ..., `0a 9c 07 cc a7`) |
| 14 | after each `0a` | `0x0012` (`6487`) | Notify | `10 0a 01 <offset:u32le>` | ACK `0x0a`: `status=0x01`, cumulative offset advances `0x000800` → ... → **`0x011f9c`** (73,628B) |
| 15 | 172.521s | `0x0012` (`6487`) | Write Req | `03 99 27` | **Validate FW Image**: `image_id=0x2799` |
| 16 | 172.698s | `0x0012` (`6487`) | Notify | `10 03 01` | ACK `0x03`: `status=0x01` (validation OK) |
| 17 | 172.701s | `0x0012` (`6487`) | Write Req | `04` | **Active Image & Reset**: watch reboots back to normal mode (`conn=0x0005` at `t=175.584s`) |

### 5.3 Proven DFU Buffer Check Checksum (`0x0a`, 36/36 Matched — 100%)
Realtek DFU buffer check computes a **16-bit XOR over consecutive big-endian 16-bit words** of the exact wire bytes sent in the buffer (post-AES), packed little-endian into `0x0a`:

```python
def rtk_dfu_buffer_crc16(buf: bytes) -> int:
    crc = 0
    for i in range(0, len(buf) - 1, 2):
        crc ^= int.from_bytes(buf[i : i + 2], "big")
    if len(buf) & 1:
        crc ^= buf[-1] << 8
    return crc & 0xFFFF

# Wire packet: bytes([0x0A]) + struct.pack("<HH", len(buf), rtk_dfu_buffer_crc16(buf))
```

### 5.4 Analysis of Extracted Watchface Binary (`/tmp/wearpro_btsnoop/captured_watchface_2799.bin`)
- **Extracted stream size:** **73,616 bytes** (`0x11f90` bytes streamed on `6387` from offset `0x0c` to `0x011f9c`; total image size including 12-byte `T_IMG_CTRL_HEADER_FORMAT` sent encrypted in cmd `0x01` = **73,628 bytes**).
- **Image ID:** `0x2799` (Realtek Bee2 custom dial / UI resource image ID).
- **Encryption status:** **AES-ECB transport-encrypted** (confirmed by `fff1` `ota_mode = 0x0007` and structural inspection):
  - Shannon entropy of full payload: **7.9860 bits/byte** (`body[512:]`: **7.9885 bits/byte**; `first 512B`: **4.8099 bits/byte**).
  - The 16-byte ciphertext block `ba e3 23 20 6d 48 f6 a2 fd a7 14 f7 70 8e a7 93` repeats **58 times** across the 1024-byte Realtek MP header (`0x0010..0x03e0`, encrypting all-zero or all-`0xFF` padding blocks identically — classic ECB signature).
  - Per Realtek Bee2 `aes_mode`, only complete 16-byte multiples within each packet/buffer are encrypted; trailing `< 16`-byte remainders are sent **plaintext**:
    - Buffer 0 tail (`116 = 7×16 + 4`, bytes `2032..2035`): `40 02 00 00` (`0x00000240` LE = 576)
    - Buffer 35 tail (`28 = 1×16 + 12`, bytes `73604..73615`): `00 00 02 04 81 e1 aa a1 01 0c 00 00`
- **Resolution visibility:** Because the watchface header and pixel payload are AES-ECB encrypted on the wire, exact screen resolution and inner dial format are not directly readable from the ciphertext without the Realtek/WearPro OTA AES key. **Watchface builder work in Wave 3 will need either the watch's OTA AES-256 key (e.g., Realtek SDK default or WearPro APK key) or testing plaintext transfer with `ota_mode` / verifying whether the bootloader accepts only AES-encrypted images.**

---

## 6. `watchctl/config.py` & `tools/probe_protocol.py` Alignment

- [`watchctl/config.py`](../watchctl/config.py) updated to match real hardware:
  - `ff02`/`ff03`/`ff04` and `d0ff` OTA characteristics use Bluetooth SIG 16-bit base UUID (`-0000-1000-8000-00805f9b34fb`).
  - `ff02` properties corrected to `("write",)`.
  - `c1a1` = `("write-without-response",)`, `c1a2`/`c1a3` = `("notify",)`.
  - Removed non-existent `ffd6`/`ffd7` from `OTA_CHAR_SHORTS` and populated exact read/write flags across `OTA_SERVICE`, `DFU_SERVICE`, and `WERUN_SERVICE`.
- [`tools/probe_protocol.py`](../tools/probe_protocol.py) updated so `sync-time`, `notify`, `find`, `battery`, `handshake`, and `probe-wearpro` use the verified `c1a1`/`c1a2` (`0x55 0x20` / `0x55 0x30`) framing with `crc8_wearpro()`.

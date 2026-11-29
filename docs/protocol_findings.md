# Phase 1 — BLE Protocol Probing & Reverse Engineering Findings

- **Date:** 2026-11-29
- **Target Hardware:** WearPro `c63C2` smartwatch (`Smart Watch`, RTL8762 family, `IC_TYPE=0x09`)
- **BLE MAC:** `D9:7A:7B:CD:A0:10` (Public address)
- **Classic MAC (observed in BlueZ cache):** `12:A2:00:49:0D:AF` (`Watch AudioA010`)
- **Host Stack:** Manjaro Linux, BlueZ via system D-Bus (`org.bluez`, adapter `hci0` `58:CD:C9:90:7E:B4`), Python 3.14.10 + PyGObject (`gi.repository.Gio`, `GLib`)
- **Probing Tool:** [`tools/probe_protocol.py`](../tools/probe_protocol.py)

---

## 1. Executive Summary & Phase 1 Exit Verdict

| Capability | Status | Evidence |
| --- | --- | --- |
| Live BLE Discovery & BlueZ D-Bus Connect | **CONFIRMED WORKING** | Requires LE scan filter (`SetDiscoveryFilter({"Transport": "le"})`); resolves 9 services / 27 characteristics in ~5–9s, negotiates **ATT MTU = 247** (244B ATT payload). |
| Battery Read (`2a19`) | **CONFIRMED WORKING** | Read `0x50` → **80%** (`00002a19-0000-1000-8000-00805f9b34fb`, flags `['read', 'notify']`). `PropertiesChanged` notification pipeline also verified live on `2a19`. |
| Immediate Alert (`2a06`) | **TX ACCEPTED (physical confirmation required)** | `WriteValue` (`write-without-response`) `0x02` (high alert) and `0x00` (reset) accepted without error on `00002a06-0000-1000-8000-00805f9b34fb`. Standard SIG `1802` emits no BLE reply. |
| Realtek OTA Read-Only Device Info (`d0ff`) | **CONFIRMED WORKING (READ-ONLY)** | Confirmed `IC_TYPE = 0x09` (RTL8762D/family), BLE MAC, patch version `00 f0 0e 58`, app version `71 11 06 e8`, OTA protocol type `0x0012`. |
| WeRun Step Counter (`fee7/fea1`) | **CONFIRMED READABLE** | `01 00 00 00` (flags `0x01`, 0 steps) + `fec9` = BLE MAC. |
| Proprietary Command Channel (`ff02`/`ff03` & `c1a1`/`c1a2`/`c1a3`) | **UNCONFIRMED — PLAN B REQUIRED** | All ATT writes to `ff02` (`write`) and `c1a1` (`write-without-response`) succeeded at the GATT layer, and `StartNotify` succeeded on `ff03`, `c1a2`, `c1a3`, `2a19`, `fea1`, but **0/57 candidate frames** elicited an RX notification across standard WearPro `0xAB`, Realtek BWPS L1/L2 (multiple CRC-16 variants), `0x5A`, `0xCD`, `0xFE`, `0xBA`, `0xAA`/`0x55`, `0xA5`, `0x68`, and 16B sum8 framings. |
| Screen Resolution / Watchface Metadata | **NOT DISCOVERED VIA BLIND PROBE — PLAN B REQUIRED** | Not exposed in any readable GATT characteristic; requires `btsnoop_hci.log` from the WearPro Android app. |

**Recommendation:** **Invoke Plan B (`btsnoop_hci.log`)** from the WearPro Android app for the proprietary command protocol (`find`, `sync-time`, `notify`, device info, and watchface capability/upload). Basic BLE transport, LE discovery, MTU 247, battery (`2a19`), Immediate Alert (`2a06`), and GATT layout discovery are verified and ready.

---

## 2. BlueZ Discovery & Connection Findings

### 2.1 LE Discovery Filter Requirement
Default BlueZ `StartDiscovery()` without a transport filter spends ~10s on BR/EDR inquiry before scanning BLE, causing short scans to miss `D9:7A:7B:CD:A0:10` when not cached. Calling `SetDiscoveryFilter({"Transport": "le"})` before `StartDiscovery()` discovers the watch in **~1–2 seconds** (`RSSI: -66 dBm`).

### 2.2 Observed `org.bluez.Device1` Properties
- **ObjectPath:** `/org/bluez/hci0/dev_D9_7A_7B_CD_A0_10`
- **Address:** `D9:7A:7B:CD:A0:10` (`AddressType: public`)
- **Name / Alias:** `Smart Watch`
- **Paired / Bonded / Trusted:** `False` / `False` / `False` (unpaired GATT access succeeds without ATT authentication errors)
- **ManufacturerData:** `0x0056: d9 7a 7b cd a0 10` (company ID `0x0056`, payload is the watch BLE MAC)
- **Advertised UUIDs (pre-connect):**
  - `0000c1a0-0000-1000-8000-00805f9b34fb` (short alias for `c3e6c1a0-e966-1000-8000-be99c223df6a`)
  - `0000fee7-0000-1000-8000-00805f9b34fb` (WeRun)
  - `00003802-0000-1000-8000-00805f9b34fb` (vendor advertised UUID; not present as a GATT primary service)
- **Negotiated ATT MTU:** **247 bytes** on all 27 characteristics (244-byte ATT payload; single-packet writes cover up to 244 bytes without link-layer fragmentation).

---

## 3. Exact GATT Map Observed on BlueZ

All 9 GATT services and 27 characteristics resolved live on `D9:7A:7B:CD:A0:10`:

| Service (short) | Service Full UUID | Char (short) | Char Full UUID | Flags | MTU | Descriptors |
| --- | --- | --- | --- | --- | --- | --- |
| `1801` (Generic Attribute) | `00001801-0000-1000-8000-00805f9b34fb` | `2a05` | `00002a05-0000-1000-8000-00805f9b34fb` | `indicate` | 247 | `2902` |
| `1800` (Generic Access) | `00001800-0000-1000-8000-00805f9b34fb` | `2a00` | `00002a00-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `1800` | `00001800-0000-1000-8000-00805f9b34fb` | `2a01` | `00002a01-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `1800` | `00001800-0000-1000-8000-00805f9b34fb` | `2a04` | `00002a04-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `1800` | `00001800-0000-1000-8000-00805f9b34fb` | `2aa6` | `00002aa6-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `01ff` (Realtek DTS / BWPS) | `000001ff-3c17-d293-8e48-14fe2e4da212` | `ff02` | `0000ff02-0000-1000-8000-00805f9b34fb` | `write` | 247 | — |
| `01ff` | `000001ff-3c17-d293-8e48-14fe2e4da212` | `ff03` | `0000ff03-0000-1000-8000-00805f9b34fb` | `notify` | 247 | `2902` |
| `01ff` | `000001ff-3c17-d293-8e48-14fe2e4da212` | `ff04` | `0000ff04-0000-1000-8000-00805f9b34fb` | `read`, `write` | 247 | — |
| `fee7` (WeRun) | `0000fee7-0000-1000-8000-00805f9b34fb` | `fea1` | `0000fea1-0000-1000-8000-00805f9b34fb` | `read`, `notify` | 247 | `2902` |
| `fee7` | `0000fee7-0000-1000-8000-00805f9b34fb` | `fec9` | `0000fec9-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `c1a0` (Fast Transfer / Custom) | `c3e6c1a0-e966-1000-8000-be99c223df6a` | `c1a1` | `c3e6c1a1-e966-1000-8000-be99c223df6a` | `write-without-response` | 247 | — |
| `c1a0` | `c3e6c1a0-e966-1000-8000-be99c223df6a` | `c1a2` | `c3e6c1a2-e966-1000-8000-be99c223df6a` | `notify` | 247 | `2902` |
| `c1a0` | `c3e6c1a0-e966-1000-8000-be99c223df6a` | `c1a3` | `c3e6c1a3-e966-1000-8000-be99c223df6a` | `notify` | 247 | `2902` |
| `1802` (Immediate Alert) | `00001802-0000-1000-8000-00805f9b34fb` | `2a06` | `00002a06-0000-1000-8000-00805f9b34fb` | `write-without-response` | 247 | — |
| `d0ff` (**Realtek OTA — DO NOT WRITE**) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `ffd1` | `0000ffd1-0000-1000-8000-00805f9b34fb` | `write-without-response` | 247 | — |
| `d0ff` (**READ-ONLY**) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `ffd2` | `0000ffd2-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `d0ff` (**READ-ONLY**) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `ffd3` | `0000ffd3-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `d0ff` (**READ-ONLY**) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `ffd4` | `0000ffd4-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `d0ff` (**READ-ONLY**) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `ffd5` | `0000ffd5-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `d0ff` (**DO NOT WRITE**) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `ffd8` | `0000ffd8-0000-1000-8000-00805f9b34fb` | `write-without-response` | 247 | — |
| `d0ff` (**READ-ONLY**) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `fff1` | `0000fff1-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `d0ff` (**DO NOT WRITE**) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `fff2` | `0000fff2-0000-1000-8000-00805f9b34fb` | `write` | 247 | — |
| `d0ff` (**READ-ONLY**) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `ffe0` | `0000ffe0-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `d0ff` (**READ-ONLY**) | `0000d0ff-3c17-d293-8e48-14fe2e4da212` | `fff3` | `0000fff3-0000-1000-8000-00805f9b34fb` | `read` | 247 | — |
| `180f` (Battery) | `0000180f-0000-1000-8000-00805f9b34fb` | `2a19` | `00002a19-0000-1000-8000-00805f9b34fb` | `read`, `notify` | 247 | `2902` |
| `6287` (**Realtek DFU — DO NOT WRITE**) | `00006287-3c17-d293-8e48-14fe2e4da212` | `6387` | `00006387-3c17-d293-8e48-14fe2e4da212` | `write-without-response` | 247 | — |
| `6287` (**DO NOT WRITE**) | `00006287-3c17-d293-8e48-14fe2e4da212` | `6487` | `00006487-3c17-d293-8e48-14fe2e4da212` | `write`, `notify` | 247 | `2902` |

### 3.1 Important Discrepancies vs. `watchctl/config.py`
The future `watchctl` transport/config update should fix these differences discovered on real hardware:
1. **DTS characteristics (`ff02`, `ff03`, `ff04`) use the Bluetooth SIG 16-bit base UUID** (`0000ff0x-0000-1000-8000-00805f9b34fb`), **not** the Realtek vendor base `-3c17-d293-8e48-14fe2e4da212`. Only the parent service `01ff` uses `-3c17-d293-8e48-14fe2e4da212`.
2. **`ff02` flags are `['write']` only** (write-with-response / ATT Write Request), **not** `write-without-response`. Sending `type="command"` to `ff02` would fail or be rejected; `type="request"` is required.
3. **Realtek OTA characteristics (`ffd1..ffd5`, `ffd8`, `ffe0`, `fff1..fff3`) also use the Bluetooth SIG 16-bit base UUID** (`0000xxxx-0000-1000-8000-00805f9b34fb`), and `ffd6`/`ffd7` do not exist on this watch. (DFU characteristics `6387`/`6487` *do* use `-3c17-d293-8e48-14fe2e4da212`.)
4. **`c1a1` is `write-without-response`**, while `c1a2` and `c1a3` are both `notify`.

---

## 4. Safe Readable Characteristic Values (Live Dump)

| Service/Char | Length | Raw Hex | ASCII / Decoded Meaning |
| --- | ---: | --- | --- |
| `1800/2a00` | 13B | `53 6d 61 72 74 20 57 61 74 63 68 09 00` | `"Smart Watch\x09\x00"` (device name + `0x09` IC type trailer) |
| `1800/2a01` | 2B | `42 0c` | Appearance (`0x0c42` LE) |
| `1800/2a04` | 8B | `00 00 00 00 00 00 00 00` | Peripheral Preferred Connection Parameters (unset/zeros) |
| `1800/2aa6` | 1B | `00` | Central Address Resolution (`0` = not supported) |
| `01ff/ff04` | 11B | `53 6d 61 72 74 20 57 61 74 63 68` | `"Smart Watch"` (DTS device name characteristic) |
| `fee7/fea1` | 4B | `01 00 00 00` | WeRun step count: flags=`0x01` (steps present), 24-bit LE steps=`0` |
| `fee7/fec9` | 6B | `d9 7a 7b cd a0 10` | BLE MAC (`D9:7A:7B:CD:A0:10`) |
| `d0ff/ffd2` | 6B | `d9 7a 7b cd a0 10` | Realtek OTA Device MAC (`D9:7A:7B:CD:A0:10`) |
| `d0ff/ffd3` | 4B | `00 f0 0e 58` | Realtek Patch Version (`0x580ef000` LE) |
| `d0ff/ffd4` | 4B | `71 11 06 e8` | Realtek App Version (`0xe8061171` LE) |
| `d0ff/ffd5` | 0B | *(empty)* | Realtek OTA App Data / Secondary Version (empty) |
| `d0ff/fff1` | 12B | `09 01 00 07 00 08 00 00 f0 0f 00 00` | Realtek OTA Device Info: byte 0 = `0x09` (RTL8762D/family IC type), byte 1 = `0x01` (OTA spec v1), buffer/feature flags `00 07 00 08 00 00 f0 0f 00 00` |
| `d0ff/ffe0` | 16B | `01 00 00 01 00 20 00 00 00 f0 0e 58 71 11 06 e8` | Realtek OTA Image Version Table (contains `ffd3` at bytes 8..11 and `ffd4` at bytes 12..15) |
| `d0ff/fff3` | 2B | `12 00` | Realtek OTA Protocol Type (`0x0012` LE) |
| `180f/2a19` | 1B | `50` | **Battery Level = 80%** |

---

## 5. Live Command Probing Transcripts (TX / RX)

### 5.1 Confirmed / GATT-Accepted Standard SIG Operations
- **Battery Read (`2a19`):**
  - `ReadValue()` → `50` (**80%**)
  - Verified D-Bus `PropertiesChanged` signal delivery on `2a19`: received `SIGNAL: 2a19 -> 50`.
- **Immediate Alert (`2a06`, `write-without-response`):**
  - TX high alert: `02` → ATT write succeeded (`[17:10:52.990]`)
  - TX reset (after 1.2s): `00` → ATT write succeeded (`[17:10:54.192]`)
  - RX: *(none — standard SIG `1802` has no notification characteristic; vibration must be observed physically on the wrist).*

### 5.2 Proprietary Protocol Probing (`ff02` & `c1a1`)
All tests ran while actively subscribed (`Notifying=True`) to `ff03`, `c1a2`, `c1a3`, `2a19` (and `fea1` in Sessions 2–3), with >= 400ms write pacing and 0.8–1.2s RX listen windows per frame. **Zero OTA/DFU characteristics were ever written.**

#### Session 1 — Standard WearPro `0xAB` + Basic Alternatives (`probe-wearpro`)
| Label | Char | Write Type | TX Hex | RX |
| --- | --- | --- | --- | --- |
| `wearpro_0x91_info_0` | `ff02` | request | `ab 00 03 ff 91 80` | *(none)* |
| `wearpro_0x91_info_1` | `ff02` | request | `ab 00 04 ff 91 80 01` | *(none)* |
| `wearpro_0x92_version_0` | `ff02` | request | `ab 00 03 ff 92 80` | *(none)* |
| `wearpro_0x92_version_1` | `ff02` | request | `ab 00 04 ff 92 80 01` | *(none)* |
| `wearpro_0x23_devinfo` | `ff02` | request | `ab 00 03 ff 23 80` | *(none)* |
| `wearpro_0x23_devinfo_00` | `ff02` | request | `ab 00 04 ff 23 80 00` | *(none)* |
| `wearpro_0x31_query` | `ff02` | request | `ab 00 03 ff 31 80` | *(none)* |
| `wearpro_0x32_query` | `ff02` | request | `ab 00 03 ff 32 80` | *(none)* |
| `wearpro_0x04_query` | `ff02` | request | `ab 00 03 ff 04 80` | *(none)* |
| `wearpro_0x93_time_sync` | `ff02` | request | `ab 00 0b ff 93 80 00 07 ea 0b 1d 11 0a 39` | *(none)* |
| `wearpro_0x71_find_on` | `ff02` | request | `ab 00 04 ff 71 80 01` | *(none)* |
| `wearpro_0x71_find_off` | `ff02` | request | `ab 00 04 ff 71 80 00` | *(none)* |
| `wearpro_0x72_notify_sms` | `ff02` | request | `ab 00 0e ff 72 80 03 02 4c 69 6e 75 78 3a 20 4f 4b` | *(none)* |
| `alt_ab_len_excl_ff_92` | `ff02` | request | `ab 00 02 ff 92 80` | *(none)* |
| `alt_ab_len_excl_ff_71` | `ff02` | request | `ab 00 03 ff 71 80 01` | *(none)* |
| `alt_5a_info_01` | `ff02` | request | `5a 01 00 00 00 00 00 00` | *(none)* |
| `alt_5a_ver_02` | `ff02` | request | `5a 02 00 01 00 00` | *(none)* |
| `alt_fe_info` | `ff02` | request | `fe ea 10 00 01 00` | *(none)* |
| `alt_c1a1_ab_92` | `c1a1` | command | `ab 00 03 ff 92 80` | *(none)* |
| `alt_c1a1_5a_01` | `c1a1` | command | `5a 01 00 00` | *(none)* |

#### Session 2 — Realtek BWPS L1/L2 (8-byte Header + CRC-16) on Fresh Connection
Tested after clean disconnect/reconnect to rule out parser desynchronization from Session 1:
- **CRC-16 algorithms tested:** ARC (`0xA001`, init `0x0000`, BE & LE), Modbus (`0xA001`, init `0xFFFF`), CCITT-FALSE / Realtek `crc16_compute` (`0x1021`, init `0xFFFF`), XMODEM (`0x1021`, init `0x0000`), Kermit (`0x8408`, init `0x0000`).
- **L2 payloads tested:** `02 00 20 00 00`, `02 00 21 00 00`, `02 00 04 00 00`, `03 00 01 00 00`, `03 00 03 00 01 01`, `07 00 01 00 00`.
- **Example TX frames (`ff02`):**
  - `ab 00 00 05 e4 79 00 01 02 00 21 00 00` (CCITT-FALSE) → *(no RX; no L1 ACK/NACK)*
  - `ab 00 00 05 ca 29 00 02 02 00 21 00 00` (ARC) → *(no RX)*
  - `ab 00 00 05 f5 75 00 03 02 00 21 00 00` (XMODEM) → *(no RX)*
  - `ab 00 00 06 78 3c 00 07 03 00 03 00 01 01` (Login, CCITT-FALSE) → *(no RX)*
  - `ab 00 00 05 41 e8 00 0a 07 00 01 00 00` (Find, CCITT-FALSE) → *(no RX)*
- **Conclusion:** Because standard Realtek Bee2 L1/L2 (`communicate_protocol.c`) replies with an L1 ACK (`AB 10 ...`) or L1 ERR NACK (`AB 30 ...`) on any 8+N byte `0xAB` frame, the total absence of ACK/NACK proves this firmware does **not** run vanilla Realtek Bee2 L1/L2 on `ff02`.

#### Session 3 — WearPro on `c1a1`, Direction `0x00`, and Additional Vendor Framings
Tested on fresh connection across both `c1a1` and `ff02`:
- WearPro `0xAB` on `c1a1`: `0x91`, `0x92`, `0x84`, `0x23`, `0x71` (on/off), `0x93` (time sync), `0x72` (notification) → *(no RX)*
- WearPro `0xAB` on `ff02` with `direction=0x00` and additional commands (`0x84`, `0x21`, `0x51`, `0x9b`) → *(no RX)*
- FunDo (`cd 00 05 12 01 01 00 01`), JL/RDFit (`fe dc ba c0 02 00 01 01 ef`), MoYoung/DaFit (`fe ea 10 05 00`), 16B Colmi/QWatch sum8 (`03 00..00 03`, `04 00..00 04`), `ba 20 ...`, `aa 55 ...`, `55 aa ...`, `a5 00 ...`, `68 01 00 00 69 16` on `ff02` and `c1a1` → *(no RX)*

#### Session 4 — Subcommand Verification (`listen`, `sync-time`, `find`, `notify`)
- `listen --duration 2`: subscribed to `['ff03', 'c1a2', 'c1a3', '2a19']`, 0 unsolicited notifications.
- `sync-time`: TX `ab 00 0b ff 93 80 00 07 ea 0b 1d 11 13 39` → ATT write OK, no RX.
- `find`: TX `ab 00 04 ff 71 80 01` → ATT write OK, no RX.
- `notify "Linux" "OK"`: TX `ab 00 0e ff 72 80 03 02 4c 69 6e 75 78 3a 20 4f 4b` → ATT write OK, no RX.
- Clean disconnect verified on BlueZ.

---

## 6. Why `ff02`/`c1a1` Produced No Replies & Plan B Capture Checklist

Two strong architectural clues from the live GATT dump explain why blind `0xAB` probing did not elicit responses:
1. The watch **advertises `0000c1a0`** (`c3e6c1a0-e966-1000-8000-be99c223df6a`: `c1a1` write-without-response, `c1a2` notify, `c1a3` notify) and `00003802`, rather than `01ff` (`ff02`/`ff03`). Newer WearPro RTL8762D/E firmwares either require a **session bind/auth handshake** (or BLE pairing/encryption) before accepting commands, or use a **custom WearPro framing** on `c1a1`/`c1a2`/`c1a3` (and/or `ff02`/`ff03`) that drops unrecognized packets silently without emitting NAKs.
2. Note that some commands (`alert` on `2a06`, or possibly `find`/`sync-time`/`notify` if silent) have no electronic acknowledgment, so visual/tactile confirmation on the watch or a packet capture is needed.

### Plan B: Capturing `btsnoop_hci.log` from WearPro Android App
To unlock `find`, `sync-time`, `notify`, device info, and watchface capability/upload with 100% certainty:
1. On the Android phone paired with the watch, enable **Developer Options → Enable Bluetooth HCI snoop log** (toggle Bluetooth off/on to start a fresh log).
2. Open **WearPro**, let it connect and complete initial sync (captures handshake, auth/bind, time sync, battery, and device/watchface capability queries).
3. Perform these actions with ~5 seconds between each (note wall-clock timestamps):
   - **Find Watch**
   - **Send a test notification** (e.g., SMS or WhatsApp `"Test 123"`)
   - **Open the Watchface / Dial Market screen** (captures screen resolution, shape, dial slot / max size query)
   - *(Optional)* **Upload 1 custom watchface** (captures `c1a1`/`c1a2`/`c1a3` or `ff02`/`ff03` bulk transfer protocol and header format).
4. Pull the log via `adb bugreport` (extract `FS/data/misc/bluetooth/logs/btsnoop_hci.log` or `btsnoop_hci.cfa`).
5. Filter in Wireshark (`btatt` and `bluetooth.addr == d9:7a:7b:cd:a0:10`) to extract exact handles, framing headers, checksums/encryption, and TX/RX pairs for `ff02`/`ff03` and `c1a1`/`c1a2`/`c1a3`.

# 2.4 GHz Channel Energy Scan

This project is the `bt_soc_blinky_freertos` example (Simplicity SDK 2026.6.2,
EFR32MG24 / BRD4186C) extended with a background scan of energy on all 40 BLE RF
channels. It gives you a "health check" of the 2.4 GHz environment: where Wi-Fi,
Zigbee/Thread and other BLE devices are active. You don't need a connection to
use it.

The blinky part still works: the LED Control and Report Button
characteristics behave as before.

## How it works

### Sharing the radio with Bluetooth (dynamic multiprotocol)

The Bluetooth stack owns the radio, so the scan runs on its **own RAIL handle**
using RAIL **dynamic multiprotocol (DMP)**. The RAIL radio scheduler shares the
radio between the Bluetooth stack and the scan:

- `rail_lib_multiprotocol` replaces the single-protocol RAIL library.
- `sl_rail_util_init` instance `inst0` creates the scan handle. It's
  configured in the `.slcp` (`SL_RAIL_UTIL_INIT_PROTOCOLS_INST0_ENABLE = 1`,
  `SL_RAIL_UTIL_INIT_PROTOCOL_INST0_DEFAULT = SL_RAIL_UTIL_PROTOCOL_BLE_1MBPS`)
  to use the **BLE 1 Mbps PHY**. This means:
  - RAIL channel *k* is at **2402 + 2·k MHz**, the same as BLE RF channel *k*.
  - The receive filter bandwidth is the same as a BLE receiver's, so the energy
    you measure is the energy a BLE link on that channel would see.

### Measuring

For every channel, `channel_scan.c` calls `sl_rail_start_average_rssi()` (a
hardware RSSI average, 128 µs by default) with a `sl_rail_scheduler_info_t`:

| Field | Value | Why |
|---|---|---|
| `priority` | 250 | Lower number = higher priority. The Bluetooth controller uses 0–191 (`config/sl_btctrl_scheduler_priority_config.h`), so the scan **always yields** to advertising, connections and scanning. |
| `slip_time` | 20 ms | How long a measurement may wait for the radio before the scheduler gives up. |
| `transaction_time` | 128 µs | Same as the averaging time. |

The RAIL event callback (`sl_rail_util_on_event`, in interrupt context):

1. On `SL_RAIL_EVENT_RSSI_AVERAGE_DONE`, reads `sl_rail_get_average_rssi()`.
   The result is in quarter-dBm, or `SL_RAIL_RSSI_INVALID` if Bluetooth
   interrupted the measurement.
2. On `SL_RAIL_EVENT_SCHEDULER_STATUS`, treats the sample as failed. This
   happens when the scheduler couldn't fit the measurement in.
3. Calls `sl_rail_yield_radio()` in both cases. DMP requires this after each
   operation.
4. Passes the result, tagged with a sequence number, to the scan task with a
   FreeRTOS task notification.

If neither event arrives within 50 ms, the task aborts with
`sl_rail_idle(SL_RAIL_IDLE_ABORT)` and yields the radio. The sequence number
means a late event can't be mistaken for the next sample.

Failed or preempted samples are **discarded**, not counted as zero. When
Bluetooth is busy you get fewer samples, but the ones you keep are correct.

### Statistics

A report is made of `CHANNEL_SCAN_PASSES_PER_REPORT` (default 20) sweeps over
all 40 channels. For each channel it keeps:

| Statistic | Meaning |
|---|---|
| `min_dbm` | Lowest sample, roughly the noise floor. |
| `avg_dbm` | Mean of the samples (the average of the dBm values). |
| `max_dbm` | Highest sample, the strongest burst seen. |
| `busy_pct` | Percentage of samples above `CHANNEL_SCAN_BUSY_THRESHOLD_DBM` (default −71 dBm, the same default as the Bluetooth AFH component). |

Wi-Fi, Zigbee and Thread traffic comes in **short bursts**, so `busy_pct` and
`max_dbm` say much more than `avg_dbm`. A channel with a low average but a high
busy percentage is still a poor channel.

After each report the task waits `CHANNEL_SCAN_REPORT_INTERVAL_MS`, then starts
the next one. The default is **0**: the scan runs continuously, like a bench
instrument. On the development kit this gives a report about every 0.66 s
(about 1.5 per second), measured with the board advertising and not connected.

Each sample takes about 0.75 ms in total, although the RSSI average itself
lasts only 128 µs. Most of the difference is the radio scheduler switching
between the Bluetooth stack and the scan handle (a dynamic multiprotocol
protocol switch) on every sample. To get more reports per second, lower
`CHANNEL_SCAN_PASSES_PER_REPORT` (10 passes gives about 3 per second).

## Using it

### 1. Serial log (VCOM)

Open the board's virtual COM port (115200 8N1). If `CHANNEL_SCAN_LOG_ENABLE`
is set to 1, the scan prints a table after each report (the values below are
illustrative):

```
Channel energy report (50 passes, busy > -71 dBm):
  RF BLE  MHz   min  avg  max busy
   0  37 2402   -98  -96  -90   0%
   1   0 2404   -98  -97  -91   0%
  ...
   5   4 2412   -96  -78  -52  41%    <- Wi-Fi channel 1
  ...
```

The table is **off by default**. At more than one report per second it would
flood the log and use most of the 115200 baud link. Turn it on when you're
using a plain serial terminal instead of the GUI.

After each report the firmware prints one **machine-readable line**
(`CHANNEL_SCAN_SERIAL_DATA_ENABLE`):

```
CHSCAN,<version>,<passes>,<num_channels>,<min0>,<avg0>,<max0>,<busy0>,...,<min39>,<avg39>,<max39>,<busy39>
```

The values are the same as in the GATT report below, in RF channel order
(currently version 1, 20 passes, 40 channels). The line is built in a buffer
and written in one call, so other log output can't split it. The GUI below
reads it.

### 2. Desktop GUI (`tools/channel_scan_gui`)

A PySide6 tool that graphs the `CHSCAN` lines live:
- the min–max band and average per channel, with Wi-Fi channels 1, 6 and 11
  shaded;
- the busy percentage per channel;
- a waterfall of each channel's highest level over time;
- the device log, and optional CSV recording.

```sh
pip install -r tools/channel_scan_gui/requirements.txt
python3 tools/channel_scan_gui/channel_scan_gui.py --port /dev/cu.usbmodem<serial>
```

See `tools/channel_scan_gui/README.md` for details.

### 3. GATT: Channel Energy Report characteristic

A new primary service, **Channel Scan**, contains one characteristic,
**Channel Energy Report** (Read, Notify). Its 128-bit UUIDs are in
`config/btconf/gatt_configuration.btconf`.

The scan writes the latest report into the characteristic, and also sends a
notification if a client has enabled notifications. The value is 164 bytes,
little-endian:

| Offset | Size | Field |
|---|---|---|
| 0 | 1 | `format_version` (currently 1) |
| 1 | 1 | `num_channels` (40) |
| 2 | 2 | `passes` (uint16) |
| 4 + 4·k | 1 | RF channel *k*: `min_dbm` (int8) |
| 5 + 4·k | 1 | RF channel *k*: `avg_dbm` (int8) |
| 6 + 4·k | 1 | RF channel *k*: `max_dbm` (int8) |
| 7 + 4·k | 1 | RF channel *k*: `busy_pct` (uint8, 0–100) |

- Channels are in **RF order** (*k* = 0..39, 2402 + 2·k MHz). A channel with no
  valid samples reports −128 for min, avg and max.
- **MTU:** the stack truncates a notification to ATT_MTU − 3 bytes. The device's
  default maximum ATT MTU is 247, so a client that negotiates a large MTU (for
  example Simplicity Connect) gets the whole report in one notification. With
  the minimum MTU of 23, read the characteristic instead; GATT long reads
  return all 164 bytes.

The scan **doesn't need a connection**. It starts on the Bluetooth boot event
and keeps running while the device advertises, while it's connected, and
while it's idle.

## Converting RF channels to BLE channel numbers

| RF channel | BLE channel |
|---|---|
| 0 | 37 (advertising) |
| 1–11 | data 0–10 |
| 12 | 38 (advertising) |
| 13–38 | data 11–36 |
| 39 | 39 (advertising) |

`channel_scan_rf_to_ble_channel()` does this conversion.

## Recognising the interference source

| Pattern | Likely source |
|---|---|
| A wide raised block about 20 MHz across (around 10 RF channels), centred near RF 5 / 17 / 30 (2412 / 2437 / 2462 MHz) | Wi-Fi channel 1 / 6 / 11 (other Wi-Fi channels move the block in 5 MHz steps) |
| A narrow spike on one or two RF channels, at 2405 + 5·(n − 11) MHz | IEEE 802.15.4 (Zigbee / Thread) channel *n* |
| A low, even `busy_pct` across all channels | Other BLE devices hopping |

## Acting on the data (optional)

The scan only **reports**; it doesn't change how Bluetooth uses channels. If
you want to act on the results:

- **If this device is a central:** convert the busy RF channels to BLE data
  channel indices and call `sl_bt_gap_set_data_channel_classification()` with a
  5-byte map (bit = 0 means bad). Leave at least 2 channels usable; about 15–20
  is better.
- **Advertising:** `sl_bt_advertiser_set_channel_map()` can drop a consistently
  bad advertising channel (37 / 38 / 39).
- **Alternative:** the `bluetooth_feature_afh` component blocks channels
  automatically. Don't combine it with manual channel classification.

## Configuration

Everything is in `channel_scan_config.h`:

| Define | Default | Notes |
|---|---|---|
| `CHANNEL_SCAN_AVERAGING_TIME_US` | 128 | Longer gives a steadier reading but is more likely to be preempted. |
| `CHANNEL_SCAN_PASSES_PER_REPORT` | 20 | 20 × 40 = 800 samples per report. |
| `CHANNEL_SCAN_REPORT_INTERVAL_MS` | 0 | Idle time between reports; 0 means scan continuously. |
| `CHANNEL_SCAN_BUSY_THRESHOLD_DBM` | −71 | Threshold for `busy_pct`. |
| `CHANNEL_SCAN_RAIL_PRIORITY` | 250 | Keep it above 191 so Bluetooth always wins. |
| `CHANNEL_SCAN_SLIP_TIME_US` | 20000 | |
| `CHANNEL_SCAN_SAMPLE_TIMEOUT_MS` | 50 | Fallback abort. |
| `CHANNEL_SCAN_LOG_ENABLE` | 0 | Table for reading in a serial terminal. |
| `CHANNEL_SCAN_SERIAL_DATA_ENABLE` | 1 | `CHSCAN,...` line for the GUI. |
| `CHANNEL_SCAN_TASK_*` | | FreeRTOS task name, stack (words) and priority. The task is allocated statically. |

## Caveats

- **Absolute accuracy:** RSSI values are typically good to a few dB without a
  per-board RSSI offset calibration. Comparing channels against each other is
  reliable without calibration.
- **Snapshot in time:** one report covers well under a second. Look at several reports before drawing conclusions, because
  Wi-Fi load changes with traffic.
- **Power:** the defaults ignore power. The receiver runs almost all of the
  time that Bluetooth isn't using it, and the UART is busy sending reports.
  See the next section before running this on a battery.
- **Self-interference:** the device can't measure while it's transmitting.
  Those slots are preempted and discarded, so its own BLE traffic doesn't
  appear in the data.

## Low power / battery operation

The defaults are tuned for a smooth-updating bench demo. For a battery-powered
device, change these settings in `channel_scan_config.h` (each one is marked
`LOW POWER` in the code). They're listed with the biggest saving first:

| Setting | Bench default | Battery suggestion | Why |
|---|---|---|---|
| `CHANNEL_SCAN_REPORT_INTERVAL_MS` | 0 | 10000–60000 | The radio is off between reports and the device can sleep in EM2. This is by far the biggest saving. |
| `CHANNEL_SCAN_PASSES_PER_REPORT` | 20 | 5–10 | Less receiver time per report. The busy % gets noisier. |
| `CHANNEL_SCAN_SERIAL_DATA_ENABLE` | 1 | 0 | Don't keep the UART busy if nothing reads it. For production you can also set `SL_BOARD_ENABLE_VCOM = 0` in the `.slcp`. |
| `CHANNEL_SCAN_LOG_ENABLE` | 0 | 0 | |
| `CHANNEL_SCAN_AVERAGING_TIME_US` | 128 | 128 or less | Receiver time is about passes × 40 × (averaging time + overhead). |
| GATT notifications | every report | every Nth report, or only on change | Each notification is sent at the next connection event; see `publish_report()`. |

Rough receiver duty cycle ≈ (passes × 40 × ~0.75 ms) / (scan time + interval).
For example, 10 passes every 30 s is about 0.3 s / 30 s ≈ 1%.

## Files

| File | Purpose |
|---|---|
| `channel_scan.c` / `channel_scan.h` | Scan task, RAIL event handling, statistics, GATT publishing |
| `channel_scan_config.h` | Tunable parameters |
| `app.c` | Forwards Bluetooth events to `channel_scan_on_bt_event()` |
| `app_freertos.c` | Calls `channel_scan_init()` during early init |
| `config/btconf/gatt_configuration.btconf` | Channel Scan service and characteristic |
| `tools/channel_scan_gui/` | PySide6 GUI that graphs the serial output |
| `bt_soc_channel_scan_freertos.slcp` | Adds `rail_lib_multiprotocol`, `sl_rail_util_init` (inst0) and the BLE 1 Mbps PHY setting |

## Building

```sh
cd cmake_gcc
cmake --preset project
cmake --build --preset default_config
```

Or open the project in Simplicity Studio / VS Code.

### Flashing (bootloader required)

A Bluetooth application on Series 2 needs a **bootloader**. The app starts at
0x08020000, and nothing runs on a freshly erased part. Flash a bootloader once,
then the application. The kit used for development was a BRD4186C on a
BRD4002A, flashed with an apploader bootloader generated from the same SDK
(2026.6.2) in the sibling project `../bootloader-apploader-mg24-202662`:

```sh
SDM=~/.silabs/slt/installs/archive/sdm-darwin-arm64/sdm   # Simplicity Device Manager CLI
$SDM adapter list --usb                                   # find the adapter serial number
$SDM adapter flash -a <serial> -f ../bootloader-apploader-mg24-202662/artifact/bootloader-apploader-mg24-202662-crc.s37
$SDM adapter flash -a <serial> -f cmake_gcc/build/base/bt_soc_channel_scan_freertos.s37
```

Simplicity Commander or Simplicity Studio's flash programmer work just as well. If you change the `.slcp`
or the `.btconf`, regenerate the project (Simplicity Studio, or
`slc generate -p bt_soc_channel_scan_freertos.slcp ...`) before building.

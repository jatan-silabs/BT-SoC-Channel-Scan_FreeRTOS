/***************************************************************************//**
 * @file
 * @brief 2.4 GHz channel energy scan configuration.
 *
 * The defaults make the board behave like a bench instrument: it scans
 * continuously and sends several reports per second, so the graphs update
 * smoothly. Power use was not a goal.
 *
 * LOW POWER / BATTERY OPERATION
 * The scan keeps the receiver on for almost all of the radio time that
 * Bluetooth doesn't use, and the serial output keeps the UART busy. For a
 * battery-powered product, change the settings marked "LOW POWER" below.
 * In order of impact:
 *   1. CHANNEL_SCAN_REPORT_INTERVAL_MS: sleep between reports (e.g. 10000-
 *      60000). This has by far the biggest effect. Between reports the radio
 *      is idle and FreeRTOS can let the device enter EM2.
 *   2. CHANNEL_SCAN_PASSES_PER_REPORT: fewer sweeps per report.
 *   3. CHANNEL_SCAN_SERIAL_DATA_ENABLE / CHANNEL_SCAN_LOG_ENABLE: turn off
 *      serial output that nobody is reading. Also consider removing VCOM
 *      altogether (SL_BOARD_ENABLE_VCOM = 0 in the .slcp).
 *   4. CHANNEL_SCAN_AVERAGING_TIME_US: keep it short; receiver on-time is
 *      roughly passes x 40 x averaging time per report.
 * Rough receiver duty cycle per report period:
 *   (passes x 40 x (averaging time + ~100 us overhead)) / (scan time + interval)
 ******************************************************************************/

#ifndef CHANNEL_SCAN_CONFIG_H
#define CHANNEL_SCAN_CONFIG_H

// Number of BLE RF channels scanned (RF channel k = 2402 + 2 * k MHz).
#define CHANNEL_SCAN_NUM_CHANNELS            40u

// Duration of each hardware RSSI average, in microseconds.
// LOW POWER: keep at 128 or lower. Longer averages raise receiver on-time and
// are more likely to be preempted by Bluetooth.
#define CHANNEL_SCAN_AVERAGING_TIME_US       128u

// Number of full sweeps over all channels that make up one report.
// 20 gives several reports per second with steady statistics.
// LOW POWER: 5-10 sweeps cost less per report, but short bursts are more
// likely to be missed. Raise it instead if you want steadier busy %.
#define CHANNEL_SCAN_PASSES_PER_REPORT       20u

// Idle time between the end of one report and the start of the next.
// 0 = scan continuously (bench-instrument mode, smoothest graphs).
// LOW POWER: set to 10000 (10 s) or more. While idle, the radio is off and the
// device can sleep in EM2. This is the most effective power setting.
#define CHANNEL_SCAN_REPORT_INTERVAL_MS      0u

// A sample above this level counts towards the channel's "busy" percentage.
// -71 dBm matches the default threshold used by the Bluetooth AFH component.
#define CHANNEL_SCAN_BUSY_THRESHOLD_DBM      (-71)

// RAIL scheduler priority of each RSSI measurement. Lower number means higher
// priority. Keep this above (numerically) every Bluetooth controller priority
// in sl_btctrl_scheduler_priority_config.h (max 191) so that the scan always
// yields to Bluetooth traffic.
#define CHANNEL_SCAN_RAIL_PRIORITY           250u

// How long a measurement may wait for the radio before the scheduler drops it.
#define CHANNEL_SCAN_SLIP_TIME_US            20000u

// Fallback timeout for a single measurement, in milliseconds.
#define CHANNEL_SCAN_SAMPLE_TIMEOUT_MS       50u

// Print a human-readable per-channel table over VCOM after each report.
// Off by default: at several reports per second the 40-line table would
// flood the log and use most of the 115200 baud link. Turn it on when you're
// using a plain serial terminal instead of the GUI.
// LOW POWER: keep at 0.
#define CHANNEL_SCAN_LOG_ENABLE              0

// Print one machine-readable "CHSCAN,..." line over VCOM after each report.
// This is the input of tools/channel_scan_gui. See CHANNEL_SCAN.md.
// LOW POWER: set to 0 if nothing reads the serial port. The GATT
// characteristic is still updated.
#define CHANNEL_SCAN_SERIAL_DATA_ENABLE      1

// Scan task settings.
#define CHANNEL_SCAN_TASK_NAME               "chscan_task"
#define CHANNEL_SCAN_TASK_STACK_SIZE         384u   // in words
#define CHANNEL_SCAN_TASK_PRIO               20u

#endif // CHANNEL_SCAN_CONFIG_H

/***************************************************************************//**
 * @file
 * @brief 2.4 GHz channel energy scan using a RAIL DMP handle next to the
 *        Bluetooth stack.
 ******************************************************************************/

#ifndef CHANNEL_SCAN_H
#define CHANNEL_SCAN_H

#include <stdint.h>
#include "sl_bt_api.h"
#include "channel_scan_config.h"

// Version of the report layout below.
#define CHANNEL_SCAN_REPORT_FORMAT_VERSION   1u

// Statistics of one RF channel over one report.
typedef struct {
  int8_t  min_dbm;    // Lowest sample: approximate noise floor.
  int8_t  avg_dbm;    // Mean of the samples, in dBm.
  int8_t  max_dbm;    // Highest sample: strongest burst seen.
  uint8_t busy_pct;   // Share of samples above CHANNEL_SCAN_BUSY_THRESHOLD_DBM.
} __attribute__((packed)) channel_scan_channel_stats_t;

// Report published in the Channel Energy Report characteristic.
// All fields are little endian. Channels are in RF order (2402 + 2 * k MHz).
// A channel with no valid samples reports -128 for min/avg/max.
typedef struct {
  uint8_t  format_version;
  uint8_t  num_channels;
  uint16_t passes;           // Sweeps that contributed to this report.
  channel_scan_channel_stats_t channel[CHANNEL_SCAN_NUM_CHANNELS];
} __attribute__((packed)) channel_scan_report_t;

/**************************************************************************//**
 * Create the scan task. Call once during init, before the scheduler starts.
 *****************************************************************************/
void channel_scan_init(void);

/**************************************************************************//**
 * Forward Bluetooth stack events to the scan module. The scan starts on the
 * system boot event.
 *****************************************************************************/
void channel_scan_on_bt_event(sl_bt_msg_t *evt);

/**************************************************************************//**
 * Map an RF channel (0..39) to its BLE channel index (0..36 data, 37..39 adv).
 *****************************************************************************/
uint8_t channel_scan_rf_to_ble_channel(uint8_t rf_channel);

#endif // CHANNEL_SCAN_H

/***************************************************************************//**
 * @file
 * @brief 2.4 GHz channel energy scan using a RAIL DMP handle next to the
 *        Bluetooth stack.
 *
 * The sl_rail_util_init instance "inst0" is configured for the BLE 1 Mbps PHY,
 * so RAIL channel k is 2402 + 2 * k MHz and matches BLE RF channel k. Each
 * sample is a hardware RSSI average scheduled at a lower priority than any
 * Bluetooth operation, so Bluetooth traffic always wins the radio. Samples
 * that get preempted are discarded.
 *
 * Power: with the default configuration (continuous scanning, see
 * channel_scan_config.h) the receiver is on almost all of the time that
 * Bluetooth isn't using it. Every sample ends with sl_rail_yield_radio(), so
 * the RAIL power manager integration lets the device sleep whenever the scan
 * task is idle, but it is only idle for long when
 * CHANNEL_SCAN_REPORT_INTERVAL_MS is non-zero. See the LOW POWER notes in
 * channel_scan_config.h.
 ******************************************************************************/

#include <stdio.h>
#include <string.h>
#include "FreeRTOS.h"
#include "task.h"
#include "sl_rail.h"
#include "sl_rail_util_init.h"
#include "app_assert.h"
#include "app_log.h"
#include "gatt_db.h"
#include "channel_scan.h"

// Task notification value layout: [31] valid, [23:16] sequence, [15:0] RSSI.
#define SAMPLE_VALID_FLAG        0x80000000UL
#define SAMPLE_SEQ_SHIFT         16
#define SAMPLE_SEQ_MASK          0xFFUL
#define SAMPLE_RSSI_MASK         0xFFFFUL

// Running statistics of one channel, RSSI in quarter dBm.
typedef struct {
  int16_t  min_q;
  int16_t  max_q;
  int32_t  sum_q;
  uint16_t valid;
  uint16_t busy;
} channel_acc_t;

static StaticTask_t scan_task_tcb;
static StackType_t  scan_task_stack[CHANNEL_SCAN_TASK_STACK_SIZE];
static TaskHandle_t scan_task_handle = NULL;

static sl_rail_handle_t rail_handle = SL_RAIL_EFR32_HANDLE;
// Sequence number of the measurement in flight, used to drop late events.
static volatile uint8_t sample_seq = 0;
// True while at least one client has notifications enabled.
static volatile bool report_notify_enabled = false;

static channel_acc_t acc[CHANNEL_SCAN_NUM_CHANNELS];
static channel_scan_report_t report;

#if CHANNEL_SCAN_SERIAL_DATA_ENABLE
// "CHSCAN,v,passes,n," + 40 x "-128,-128,-128,100," + CRLF fits easily.
static char serial_line[32 + CHANNEL_SCAN_NUM_CHANNELS * 20];
#endif

static void scan_task(void *p_arg);
static bool measure_channel(uint8_t rf_channel, int16_t *rssi_q);
static void reset_accumulators(void);
static void build_report(uint16_t passes);
static void publish_report(void);
static int8_t quarter_dbm_to_dbm(int32_t value_q);
static void print_serial_report(void);

void channel_scan_init(void)
{
  scan_task_handle = xTaskCreateStatic(scan_task,
                                       CHANNEL_SCAN_TASK_NAME,
                                       CHANNEL_SCAN_TASK_STACK_SIZE,
                                       NULL,
                                       CHANNEL_SCAN_TASK_PRIO,
                                       scan_task_stack,
                                       &scan_task_tcb);
  app_assert(scan_task_handle != NULL, "Channel scan task creation failed.");
}

void channel_scan_on_bt_event(sl_bt_msg_t *evt)
{
  switch (SL_BT_MSG_ID(evt->header)) {
    case sl_bt_evt_system_boot_id:
      // Release the scan task; the radio is ready.
      xTaskNotifyGive(scan_task_handle);
      break;

    case sl_bt_evt_gatt_server_characteristic_status_id:
      if (gattdb_channel_energy_report
          == evt->data.evt_gatt_server_characteristic_status.characteristic
          && evt->data.evt_gatt_server_characteristic_status.status_flags
          == sl_bt_gatt_server_client_config) {
        report_notify_enabled =
          (evt->data.evt_gatt_server_characteristic_status.client_config_flags
           & sl_bt_gatt_notification) != 0;
      }
      break;

    case sl_bt_evt_connection_closed_id:
      report_notify_enabled = false;
      break;

    default:
      break;
  }
}

uint8_t channel_scan_rf_to_ble_channel(uint8_t rf_channel)
{
  if (rf_channel == 0) {
    return 37;
  } else if (rf_channel == 12) {
    return 38;
  } else if (rf_channel == 39) {
    return 39;
  } else if (rf_channel < 12) {
    return rf_channel - 1;
  }
  return rf_channel - 2;
}

/**************************************************************************//**
 * RAIL event callback for the sl_rail_util_init instances (interrupt context).
 *****************************************************************************/
void sl_rail_util_on_event(sl_rail_handle_t handle, sl_rail_events_t events)
{
  uint32_t value = 0;

  if (handle != rail_handle || scan_task_handle == NULL) {
    return;
  }

  if (events & SL_RAIL_EVENT_RSSI_AVERAGE_DONE) {
    int16_t rssi_q = sl_rail_get_average_rssi(handle);
    if (rssi_q != SL_RAIL_RSSI_INVALID) {
      value = SAMPLE_VALID_FLAG | ((uint32_t)(uint16_t)rssi_q & SAMPLE_RSSI_MASK);
    }
  } else if (!(events & SL_RAIL_EVENT_SCHEDULER_STATUS)) {
    return;
  }

  // Both a finished average and a scheduler failure end the operation.
  (void)sl_rail_yield_radio(handle);

  value |= ((uint32_t)sample_seq & SAMPLE_SEQ_MASK) << SAMPLE_SEQ_SHIFT;
  BaseType_t woken = pdFALSE;
  (void)xTaskNotifyFromISR(scan_task_handle, value, eSetValueWithOverwrite, &woken);
  portYIELD_FROM_ISR(woken);
}

static void scan_task(void *p_arg)
{
  (void)p_arg;
  sl_rail_status_t status;

  // Wait for the Bluetooth boot event.
  (void)ulTaskNotifyTake(pdTRUE, portMAX_DELAY);

  rail_handle = sl_rail_util_get_handle(SL_RAIL_UTIL_HANDLE_INST0);
  app_assert(rail_handle != SL_RAIL_EFR32_HANDLE && rail_handle != NULL,
             "RAIL scan handle not initialized.");

  status = sl_rail_config_events(rail_handle,
                                 SL_RAIL_EVENTS_ALL,
                                 SL_RAIL_EVENT_RSSI_AVERAGE_DONE
                                 | SL_RAIL_EVENT_SCHEDULER_STATUS);
  app_assert(status == SL_RAIL_STATUS_NO_ERROR,
             "[E: 0x%04x] Failed to configure RAIL events", (int)status);

  app_log_info("Channel scan started: %u passes x %u channels, %u us per sample." APP_LOG_NL,
               (unsigned)CHANNEL_SCAN_PASSES_PER_REPORT,
               (unsigned)CHANNEL_SCAN_NUM_CHANNELS,
               (unsigned)CHANNEL_SCAN_AVERAGING_TIME_US);

  for (;; ) {
    reset_accumulators();

    for (uint16_t pass = 0; pass < CHANNEL_SCAN_PASSES_PER_REPORT; pass++) {
      for (uint8_t ch = 0; ch < CHANNEL_SCAN_NUM_CHANNELS; ch++) {
        int16_t rssi_q;
        if (!measure_channel(ch, &rssi_q)) {
          continue;
        }
        channel_acc_t *a = &acc[ch];
        if (a->valid == 0 || rssi_q < a->min_q) {
          a->min_q = rssi_q;
        }
        if (a->valid == 0 || rssi_q > a->max_q) {
          a->max_q = rssi_q;
        }
        a->sum_q += rssi_q;
        a->valid++;
        if (rssi_q > CHANNEL_SCAN_BUSY_THRESHOLD_DBM * 4) {
          a->busy++;
        }
      }
    }

    build_report(CHANNEL_SCAN_PASSES_PER_REPORT);
    publish_report();

#if CHANNEL_SCAN_REPORT_INTERVAL_MS > 0
    // LOW POWER: this is where the device sleeps. With a long interval, the
    // FreeRTOS idle task and the power manager can enter EM2 until the next
    // report.
    vTaskDelay(pdMS_TO_TICKS(CHANNEL_SCAN_REPORT_INTERVAL_MS));
#else
    // Continuous (bench-instrument) mode: start the next report right away.
    // The task still blocks on every sample, so lower-priority tasks run.
    taskYIELD();
#endif
  }
}

/**************************************************************************//**
 * Measure one channel. Returns false if the sample was preempted or failed.
 *****************************************************************************/
static bool measure_channel(uint8_t rf_channel, int16_t *rssi_q)
{
  const sl_rail_scheduler_info_t scheduler_info = {
    .priority = CHANNEL_SCAN_RAIL_PRIORITY,
    .slip_time = CHANNEL_SCAN_SLIP_TIME_US,
    .transaction_time = CHANNEL_SCAN_AVERAGING_TIME_US,
  };
  uint32_t value;
  uint8_t seq = ++sample_seq;

  // Drop any stale notification left from a previous sample.
  (void)xTaskNotifyStateClear(NULL);

  sl_rail_status_t status = sl_rail_start_average_rssi(rail_handle,
                                                       rf_channel,
                                                       CHANNEL_SCAN_AVERAGING_TIME_US,
                                                       &scheduler_info);
  if (status != SL_RAIL_STATUS_NO_ERROR) {
    vTaskDelay(1);
    return false;
  }

  TickType_t deadline = xTaskGetTickCount() + pdMS_TO_TICKS(CHANNEL_SCAN_SAMPLE_TIMEOUT_MS);
  for (;; ) {
    TickType_t now = xTaskGetTickCount();
    TickType_t wait = (deadline > now) ? (deadline - now) : 0;
    if (xTaskNotifyWait(0, UINT32_MAX, &value, wait) != pdTRUE) {
      // Neither done nor scheduler event: abort and give the radio back.
      (void)sl_rail_idle(rail_handle, SL_RAIL_IDLE_ABORT, true);
      (void)sl_rail_yield_radio(rail_handle);
      return false;
    }
    if (((value >> SAMPLE_SEQ_SHIFT) & SAMPLE_SEQ_MASK) == seq) {
      break;
    }
  }

  if (!(value & SAMPLE_VALID_FLAG)) {
    return false;
  }
  *rssi_q = (int16_t)(uint16_t)(value & SAMPLE_RSSI_MASK);
  return true;
}

static void reset_accumulators(void)
{
  memset(acc, 0, sizeof(acc));
}

static int8_t quarter_dbm_to_dbm(int32_t value_q)
{
  // Round to nearest, then clamp to int8.
  int32_t dbm = (value_q >= 0) ? ((value_q + 2) / 4) : ((value_q - 2) / 4);
  if (dbm < SL_RAIL_RSSI_INVALID_DBM) {
    dbm = SL_RAIL_RSSI_INVALID_DBM;
  } else if (dbm > INT8_MAX) {
    dbm = INT8_MAX;
  }
  return (int8_t)dbm;
}

static void build_report(uint16_t passes)
{
  report.format_version = CHANNEL_SCAN_REPORT_FORMAT_VERSION;
  report.num_channels = CHANNEL_SCAN_NUM_CHANNELS;
  report.passes = passes;

  for (uint8_t ch = 0; ch < CHANNEL_SCAN_NUM_CHANNELS; ch++) {
    const channel_acc_t *a = &acc[ch];
    channel_scan_channel_stats_t *s = &report.channel[ch];
    if (a->valid == 0) {
      s->min_dbm = SL_RAIL_RSSI_INVALID_DBM;
      s->avg_dbm = SL_RAIL_RSSI_INVALID_DBM;
      s->max_dbm = SL_RAIL_RSSI_INVALID_DBM;
      s->busy_pct = 0;
      continue;
    }
    s->min_dbm = quarter_dbm_to_dbm(a->min_q);
    s->avg_dbm = quarter_dbm_to_dbm(a->sum_q / (int32_t)a->valid);
    s->max_dbm = quarter_dbm_to_dbm(a->max_q);
    s->busy_pct = (uint8_t)(((uint32_t)a->busy * 100u) / a->valid);
  }
}

static void publish_report(void)
{
  sl_status_t sc;

  sc = sl_bt_gatt_server_write_attribute_value(gattdb_channel_energy_report,
                                               0,
                                               sizeof(report),
                                               (const uint8_t *)&report);
  app_log_status_error(sc);

  if (report_notify_enabled) {
    // Truncated to ATT_MTU - 3 by the stack; clients can read the full value.
    // LOW POWER: each notification is sent at the next connection event. At a
    // high report rate, consider notifying only every Nth report, or only when
    // a channel's busy % changes significantly.
    sc = sl_bt_gatt_server_notify_all(gattdb_channel_energy_report,
                                      sizeof(report),
                                      (const uint8_t *)&report);
    app_log_status_error(sc);
  }

  print_serial_report();

#if CHANNEL_SCAN_LOG_ENABLE
  app_log_info("Channel energy report (%u passes, busy > %d dBm):" APP_LOG_NL,
               (unsigned)report.passes, (int)CHANNEL_SCAN_BUSY_THRESHOLD_DBM);
  app_log_info("  RF BLE  MHz   min  avg  max busy" APP_LOG_NL);
  for (uint8_t ch = 0; ch < CHANNEL_SCAN_NUM_CHANNELS; ch++) {
    const channel_scan_channel_stats_t *s = &report.channel[ch];
    app_log_info("  %2u  %2u %4u %5d%5d%5d %3u%%" APP_LOG_NL,
                 (unsigned)ch,
                 (unsigned)channel_scan_rf_to_ble_channel(ch),
                 (unsigned)(2402u + 2u * ch),
                 (int)s->min_dbm, (int)s->avg_dbm, (int)s->max_dbm,
                 (unsigned)s->busy_pct);
  }
#endif
}

/**************************************************************************//**
 * Print the report as one CSV line, built in a buffer and written at once so
 * that other log output can't split it:
 *   CHSCAN,<version>,<passes>,<num_channels>,{<min>,<avg>,<max>,<busy>} x N
 *****************************************************************************/
static void print_serial_report(void)
{
#if CHANNEL_SCAN_SERIAL_DATA_ENABLE
  size_t len = 0;
  int n;

  n = snprintf(serial_line, sizeof(serial_line), "CHSCAN,%u,%u,%u",
               (unsigned)report.format_version,
               (unsigned)report.passes,
               (unsigned)report.num_channels);
  if (n < 0) {
    return;
  }
  len = (size_t)n;

  for (uint8_t ch = 0; ch < CHANNEL_SCAN_NUM_CHANNELS && len < sizeof(serial_line); ch++) {
    const channel_scan_channel_stats_t *s = &report.channel[ch];
    n = snprintf(&serial_line[len], sizeof(serial_line) - len, ",%d,%d,%d,%u",
                 (int)s->min_dbm, (int)s->avg_dbm, (int)s->max_dbm,
                 (unsigned)s->busy_pct);
    if (n < 0) {
      return;
    }
    len += (size_t)n;
  }
  if (len >= sizeof(serial_line)) {
    return;   // Never print a truncated line.
  }

  // At 115200 baud this ~700-byte line takes about 60 ms to send. That limits
  // how many reports per second the serial link can carry.
  // LOW POWER: disable with CHANNEL_SCAN_SERIAL_DATA_ENABLE = 0 when unused.
  app_log_append("\r\n%s\r\n", serial_line);
#endif
}

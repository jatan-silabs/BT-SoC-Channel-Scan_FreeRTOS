# Channel Scan GUI

A PySide6 desktop tool that graphs the 2.4 GHz channel energy reported by the
`bt_soc_channel_scan_freertos` firmware over the kit's virtual COM port.

## Install

```sh
cd tools/channel_scan_gui
python3 -m venv .venv && source .venv/bin/activate   # optional
pip install -r requirements.txt
```

The tool uses only the core PySide6 modules (QtCore / QtGui / QtWidgets), so
a minimal PySide6 install (PySide6-Essentials) is enough. It doesn't need
QtCharts.

## Run

```sh
python3 channel_scan_gui.py                                   # choose the port in the GUI
python3 channel_scan_gui.py --port /dev/cu.usbmodem0004403265481
python3 channel_scan_gui.py --file capture.log                # replay a saved serial log
```

| Option | Default | Meaning |
|---|---|---|
| `--port` | | Serial port to connect to on start-up. |
| `--baud` | 115200 | Must match `SL_IOSTREAM_EUSART_VCOM_BAUDRATE`. |
| `--file` | | Replay a raw serial capture instead of opening a port. |
| `--replay-delay` | 1.0 | Seconds between reports when replaying. |

On macOS, use the `/dev/cu.*` port, not `/dev/tty.*`. The port list hides the
`tty` entries and selects the J-Link / Silicon Labs VCOM automatically.

Only one program can have the port open at a time, so close any serial
terminal (or Simplicity Studio console) before you connect.

## Views

- **Channel energy:** for each RF channel (x axis in MHz):
  - a shaded band from the lowest to the highest sample in the report;
  - a line for the average;
  - a dashed line at the −71 dBm busy threshold.
- **Busy:** the percentage of samples above the threshold. Dark bars are 10%
  or more.
- **Waterfall:** each channel's highest level over the last 300 reports (about 3 minutes at the default rate), newest
  at the top. Bursts that recur, such as a Wi-Fi access point, show up as
  vertical stripes.
- **Device log:** every serial line that isn't a `CHSCAN` report.
- **Status bar:** the three busiest and three quietest channels, labelled
  `RF<k>/BLE<n>`.

**Show Wi-Fi 1/6/11** shades the 20 MHz bands of the three common
non-overlapping Wi-Fi channels. **Record CSV…** saves every report as a row
(`timestamp, passes, rf0_min, rf0_avg, rf0_max, rf0_busy, …`). Hover over a
plot to see a channel's values.

## Serial format

The tool reads only lines that contain `CHSCAN,` and ignores everything else:

```
CHSCAN,<version>,<passes>,<num_channels>,<min0>,<avg0>,<max0>,<busy0>,...,<min39>,<avg39>,<max39>,<busy39>
```

Values are in dBm (−128 means "no valid samples") and busy is in percent. It
accepts version 1 only, and rejects any line whose number of values doesn't
match `num_channels`.

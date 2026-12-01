#!/usr/bin/env python3
"""Live graph of the 2.4 GHz channel energy reported by bt_soc_channel_scan_freertos.

The firmware prints one line per report over the kit's virtual COM port:

    CHSCAN,<version>,<passes>,<num_channels>,{<min>,<avg>,<max>,<busy>} x num_channels

RF channel k is at 2402 + 2 * k MHz. See CHANNEL_SCAN.md in the project root.

Usage:
    python channel_scan_gui.py                     # pick the port in the GUI
    python channel_scan_gui.py --port /dev/cu.usbmodemXXXX
    python channel_scan_gui.py --file capture.log  # replay a saved serial log
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from collections import deque
from dataclasses import dataclass, field

import serial
import serial.tools.list_ports
from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QImage, QPainter, QPen,
                           QPolygonF)
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox,
                               QFileDialog, QHBoxLayout, QLabel, QMainWindow,
                               QPlainTextEdit, QPushButton, QSizePolicy,
                               QSplitter, QStatusBar, QToolTip, QVBoxLayout,
                               QWidget)

SUPPORTED_FORMAT_VERSION = 1
DEFAULT_BAUD = 115200
INVALID_DBM = -128
DBM_FLOOR = -110      # bottom of the dBm axis and the waterfall color scale
DBM_CEIL = -20        # top of the dBm axis and the waterfall color scale
HISTORY_ROWS = 300    # reports kept in the waterfall (~3 min at ~1.5 reports/s)
WATERFALL_ROW_PX = 3  # height of one report in the waterfall, in logical pixels
BUSY_THRESHOLD_DBM = -71

# Wi-Fi channels 1, 6 and 11 (20 MHz wide), the usual non-overlapping set.
WIFI_CHANNELS = {1: 2412, 6: 2437, 11: 2462}


def rf_to_mhz(rf: int) -> int:
    return 2402 + 2 * rf


def rf_to_ble(rf: int) -> int:
    if rf == 0:
        return 37
    if rf == 12:
        return 38
    if rf == 39:
        return 39
    return rf - 1 if rf < 12 else rf - 2


@dataclass
class Report:
    passes: int
    min_dbm: list[int]
    avg_dbm: list[int]
    max_dbm: list[int]
    busy_pct: list[int]
    timestamp: float = field(default_factory=time.time)

    @property
    def num_channels(self) -> int:
        return len(self.avg_dbm)


def parse_report(line: str) -> Report | None:
    """Parse a CHSCAN line. Returns None for anything else or a malformed line."""
    start = line.find("CHSCAN,")
    if start < 0:
        return None
    try:
        fields = [int(v) for v in line[start:].strip().split(",")[1:]]
    except ValueError:
        return None
    if len(fields) < 3 or fields[0] != SUPPORTED_FORMAT_VERSION:
        return None
    passes, n = fields[1], fields[2]
    values = fields[3:]
    if n <= 0 or len(values) != 4 * n:
        return None
    return Report(passes=passes,
                  min_dbm=values[0::4],
                  avg_dbm=values[1::4],
                  max_dbm=values[2::4],
                  busy_pct=values[3::4])


class SerialReader(QObject):
    """Reads lines from a serial port (or a replay file) on a worker thread."""

    report = Signal(object)
    text = Signal(str)
    error = Signal(str)
    finished = Signal()

    def __init__(self, port: str | None, baud: int, replay_file: str | None,
                 replay_delay_s: float = 1.0):
        super().__init__()
        self._port = port
        self._baud = baud
        self._replay_file = replay_file
        self._replay_delay_s = replay_delay_s
        self._running = True

    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        try:
            if self._replay_file:
                self._run_replay()
            else:
                self._run_serial()
        except Exception as exc:  # report every failure to the GUI
            self.error.emit(str(exc))
        self.finished.emit()

    def _handle_line(self, raw: bytes) -> None:
        line = raw.replace(b"\x00", b"").decode("utf-8", errors="replace").strip()
        if not line:
            return
        rep = parse_report(line)
        if rep is not None:
            self.report.emit(rep)
        else:
            self.text.emit(line)

    def _run_serial(self) -> None:
        with serial.Serial(self._port, self._baud, timeout=0.2) as port:
            buf = b""
            while self._running:
                buf += port.read(4096)
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    self._handle_line(raw)

    def _run_replay(self) -> None:
        with open(self._replay_file, "rb") as f:
            for raw in f.read().replace(b"\r", b"\n").split(b"\n"):
                if not self._running:
                    return
                if b"CHSCAN," in raw:
                    self._handle_line(raw)
                    time.sleep(self._replay_delay_s)
                else:
                    self._handle_line(raw)


def heat_color(dbm: float) -> QColor:
    """Map dBm to a dark-blue -> cyan -> yellow -> red scale."""
    if dbm <= INVALID_DBM:
        return QColor(40, 40, 40)
    t = (min(max(dbm, DBM_FLOOR), DBM_CEIL) - DBM_FLOOR) / (DBM_CEIL - DBM_FLOOR)
    stops = [(0.0, (10, 20, 60)), (0.35, (20, 120, 200)), (0.6, (60, 200, 160)),
             (0.8, (240, 220, 60)), (1.0, (230, 40, 30))]
    for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
        if t <= t1:
            u = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
            return QColor(*(int(a + (b - a) * u) for a, b in zip(c0, c1)))
    return QColor(*stops[-1][1])


class ChannelPlot(QWidget):
    """Base for the per-channel plots: axes, Wi-Fi overlay and hover tooltip.

    Drawn with QPainter so that only the core PySide6 modules are needed.
    """

    # Shared with Waterfall so that all three views line up on the MHz axis.
    MARGIN_L, MARGIN_R, MARGIN_T, MARGIN_B = 55, 75, 26, 34

    def __init__(self, title: str, y_min: float, y_max: float, y_step: float,
                 y_label: str) -> None:
        super().__init__()
        self.title = title
        self.y_min, self.y_max, self.y_step, self.y_label = y_min, y_max, y_step, y_label
        self.report: Report | None = None
        self.show_wifi = True
        self.setMouseTracking(True)
        self.setMinimumHeight(150)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    # Plot area and coordinate helpers. X is in MHz: 2401..2481 covers RF 0..39.
    def plot_rect(self) -> QRectF:
        return QRectF(self.MARGIN_L, self.MARGIN_T,
                      max(self.width() - self.MARGIN_L - self.MARGIN_R, 1),
                      max(self.height() - self.MARGIN_T - self.MARGIN_B, 1))

    def x_of(self, mhz: float) -> float:
        r = self.plot_rect()
        return r.left() + (mhz - 2401) / 80 * r.width()

    def y_of(self, v: float) -> float:
        r = self.plot_rect()
        v = min(max(v, self.y_min), self.y_max)
        return r.bottom() - (v - self.y_min) / (self.y_max - self.y_min) * r.height()

    def set_report(self, rep: Report) -> None:
        self.report = rep
        self.update()

    def set_wifi_visible(self, visible: bool) -> None:
        self.show_wifi = visible
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(250, 250, 250))
        r = self.plot_rect()
        p.fillRect(r, QColor(255, 255, 255))
        font = QFont()
        font.setPointSize(8)
        p.setFont(font)

        if self.show_wifi:
            for ch, center in WIFI_CHANNELS.items():
                band = QRectF(self.x_of(center - 10), r.top(),
                              self.x_of(center + 10) - self.x_of(center - 10), r.height())
                p.fillRect(band, QColor(255, 165, 0, 40))
                p.setPen(QColor(200, 120, 0))
                p.drawText(band.adjusted(0, 2, 0, 0),
                           Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                           f"Wi-Fi {ch}")

        # Grid and axis labels.
        grid = QPen(QColor(225, 225, 225))
        v = self.y_min
        while v <= self.y_max + 1e-9:
            y = self.y_of(v)
            p.setPen(grid)
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            p.setPen(QColor(80, 80, 80))
            p.drawText(QRectF(0, y - 8, self.MARGIN_L - 6, 16),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{v:g}")
            v += self.y_step
        for mhz in range(2402, 2482, 10):
            x = self.x_of(mhz)
            p.setPen(grid)
            p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
            p.setPen(QColor(80, 80, 80))
            p.drawText(QRectF(x - 25, r.bottom() + 2, 50, 14),
                       Qt.AlignmentFlag.AlignHCenter, f"{mhz}")
        for rf, ble in ((0, 37), (12, 38), (39, 39)):
            x = self.x_of(rf_to_mhz(rf))
            p.setPen(QColor(120, 60, 160))
            p.drawText(QRectF(x - 20, r.bottom() + 15, 40, 14),
                       Qt.AlignmentFlag.AlignHCenter, f"adv{ble}")
        p.setPen(QColor(80, 80, 80))
        p.drawText(QRectF(r.right() + 6, r.bottom() + 2, 40, 14),
                   Qt.AlignmentFlag.AlignLeft, "MHz")
        p.save()
        p.translate(12, r.center().y())
        p.rotate(-90)
        p.drawText(QRectF(-60, -8, 120, 16), Qt.AlignmentFlag.AlignCenter, self.y_label)
        p.restore()
        bold = QFont(font)
        bold.setBold(True)
        bold.setPointSize(9)
        p.setFont(bold)
        p.setPen(QColor(30, 30, 30))
        p.drawText(QRectF(r.left(), 4, r.width(), 18), Qt.AlignmentFlag.AlignLeft, self.title)
        p.setFont(font)

        p.setClipRect(r)
        if self.report is not None:
            self.draw_data(p, self.report)
        p.setClipping(False)
        p.setPen(QColor(150, 150, 150))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(r)

    def draw_data(self, p: QPainter, rep: Report) -> None:
        raise NotImplementedError

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        rep = self.report
        if rep is None or not self.plot_rect().contains(event.position()):
            QToolTip.hideText()
            return
        r = self.plot_rect()
        mhz = 2401 + (event.position().x() - r.left()) / r.width() * 80
        rf = int(round((mhz - 2402) / 2))
        if 0 <= rf < rep.num_channels:
            QToolTip.showText(
                event.globalPosition().toPoint(),
                f"RF {rf} / BLE {rf_to_ble(rf)} — {rf_to_mhz(rf)} MHz\n"
                f"min {rep.min_dbm[rf]}  avg {rep.avg_dbm[rf]}  max {rep.max_dbm[rf]} dBm\n"
                f"busy {rep.busy_pct[rf]} %", self)


class EnergyPlot(ChannelPlot):
    """Min-max band and average line per channel, plus the busy threshold."""

    def __init__(self) -> None:
        super().__init__("Channel energy: min–max band, average line (dBm)",
                         DBM_FLOOR, DBM_CEIL, 10, "dBm")

    def draw_data(self, p: QPainter, rep: Report) -> None:
        def val(v: int) -> float:
            return v if v > INVALID_DBM else DBM_FLOOR

        xs = [self.x_of(rf_to_mhz(rf)) for rf in range(rep.num_channels)]
        upper = [QPointF(x, self.y_of(val(v))) for x, v in zip(xs, rep.max_dbm)]
        lower = [QPointF(x, self.y_of(val(v))) for x, v in zip(xs, rep.min_dbm)]
        p.setPen(QPen(QColor(70, 130, 220, 170), 1))
        p.setBrush(QColor(70, 130, 220, 70))
        p.drawPolygon(QPolygonF(upper + lower[::-1]))

        avg = [QPointF(x, self.y_of(val(v))) for x, v in zip(xs, rep.avg_dbm)]
        p.setPen(QPen(QColor(20, 60, 160), 2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPolyline(QPolygonF(avg))
        p.setBrush(QColor(20, 60, 160))
        for pt in avg:
            p.drawEllipse(pt, 2.5, 2.5)

        y = self.y_of(BUSY_THRESHOLD_DBM)
        p.setPen(QPen(QColor(200, 30, 30), 1, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(self.plot_rect().left(), y), QPointF(self.plot_rect().right(), y))
        p.setPen(QColor(200, 30, 30))
        p.drawText(QPointF(self.plot_rect().right() - 150, y - 4),
                   f"busy threshold {BUSY_THRESHOLD_DBM} dBm")


class BusyPlot(ChannelPlot):
    """Percentage of samples above the busy threshold, per channel."""

    def __init__(self) -> None:
        super().__init__(f"Busy: % of samples above {BUSY_THRESHOLD_DBM} dBm",
                         0, 100, 20, "% busy")

    def draw_data(self, p: QPainter, rep: Report) -> None:
        width = self.x_of(2403.6) - self.x_of(2402)
        base = self.y_of(0)
        p.setPen(Qt.PenStyle.NoPen)
        for rf, busy in enumerate(rep.busy_pct):
            x = self.x_of(rf_to_mhz(rf))
            top = self.y_of(busy)
            color = QColor(220, 90, 40) if busy >= 10 else QColor(240, 170, 90)
            p.setBrush(color)
            p.drawRect(QRectF(x - width / 2, top, width, base - top))


class Waterfall(QWidget):
    """Scrolling history of the per-channel maximum, newest report at the top.

    Each report is drawn as a band exactly WATERFALL_ROW_PX logical pixels tall,
    rounded to whole physical pixels. That way each update moves the picture
    down by exactly one row. (Squeezing all HISTORY_ROWS into the widget height
    made Qt drop a different subset of rows on every update, so the image
    flickered instead of scrolling.) Only the reports that fit are shown.
    """

    def __init__(self) -> None:
        super().__init__()
        self._rows: deque[list[int]] = deque(maxlen=HISTORY_ROWS)
        self._num_channels = 40
        self.setMinimumHeight(160)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def add(self, values: list[int]) -> None:
        self._num_channels = len(values)
        self._rows.appendleft(values)
        self.update()

    def clear(self) -> None:
        self._rows.clear()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(25, 25, 25))
        left, right = ChannelPlot.MARGIN_L, ChannelPlot.MARGIN_R
        top, bottom = 8, 22
        w = self.width() - left - right
        h = self.height() - top - bottom
        if w <= 0 or h <= 0:
            return

        # Work in physical pixels so that every row is the same whole number
        # of pixels high, whatever the display scaling is.
        dpr = self.devicePixelRatioF()
        row_dev = max(1, round(WATERFALL_ROW_PX * dpr))
        w_dev = max(1, round(w * dpr))
        visible = min(len(self._rows), int(h * dpr) // row_dev)
        if visible > 0:
            img = QImage(self._num_channels, visible, QImage.Format.Format_RGB32)
            for y in range(visible):
                for x, v in enumerate(self._rows[y]):
                    img.setPixelColor(x, y, heat_color(v))
            # Nearest-neighbour scaling with an integer vertical factor: each
            # report becomes exactly row_dev physical pixels tall.
            img = img.scaled(w_dev, visible * row_dev,
                             Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.FastTransformation)
            img.setDevicePixelRatio(dpr)
            painter.drawImage(QPointF(left, top), img)

        painter.setPen(QColor(200, 200, 200))
        font = QFont()
        font.setPointSize(8)
        painter.setFont(font)
        for mhz in range(2402, 2482, 10):
            x = left + (mhz - 2401) / 80 * w
            painter.drawText(QRectF(x - 25, self.height() - bottom + 4, 50, 14),
                             Qt.AlignmentFlag.AlignHCenter, f"{mhz}")
        painter.drawText(QRectF(0, top, left - 4, 14), Qt.AlignmentFlag.AlignRight, "newest")
        shown = min(len(self._rows), int(h * dpr) // row_dev)
        if shown > 1:
            y_old = top + shown * row_dev / dpr
            painter.drawText(QRectF(0, min(y_old, top + h) - 14, left - 4, 14),
                             Qt.AlignmentFlag.AlignRight, f"{shown - 1} ago")

        # Color legend.
        lx = self.width() - right + 15
        for i in range(h):
            dbm = DBM_CEIL - (DBM_CEIL - DBM_FLOOR) * i / max(h - 1, 1)
            painter.setPen(heat_color(dbm))
            painter.drawLine(lx, top + i, lx + 12, top + i)
        painter.setPen(QColor(200, 200, 200))
        painter.drawText(lx + 15, top + 10, f"{DBM_CEIL}")
        painter.drawText(lx + 15, top + h, f"{DBM_FLOOR}")
        painter.drawText(lx - 5, top + h // 2, "dBm")


class MainWindow(QMainWindow):
    def __init__(self, args: argparse.Namespace) -> None:
        super().__init__()
        self.setWindowTitle("2.4 GHz Channel Scan")
        self.resize(1100, 850)
        self._args = args
        self._thread: QThread | None = None
        self._reader: SerialReader | None = None
        self._csv_file = None
        self._csv_writer = None
        self._report_count = 0
        self._last: Report | None = None

        central = QWidget()
        layout = QVBoxLayout(central)

        # Connection bar.
        bar = QHBoxLayout()
        self.port_box = QComboBox()
        self.port_box.setMinimumWidth(320)
        refresh_btn = QPushButton("Refresh")
        refresh_btn.clicked.connect(self.refresh_ports)
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.clicked.connect(self.toggle_connection)
        self.wifi_box = QCheckBox("Show Wi-Fi 1/6/11")
        self.wifi_box.setChecked(True)
        self.wifi_box.toggled.connect(self._set_wifi_visible)
        self.record_box = QCheckBox("Record CSV…")
        self.record_box.toggled.connect(self.toggle_recording)
        clear_btn = QPushButton("Clear history")
        clear_btn.clicked.connect(self.clear_history)
        bar.addWidget(QLabel("Port:"))
        bar.addWidget(self.port_box)
        bar.addWidget(refresh_btn)
        bar.addWidget(self.connect_btn)
        bar.addStretch(1)
        bar.addWidget(self.wifi_box)
        bar.addWidget(self.record_box)
        bar.addWidget(clear_btn)
        layout.addLayout(bar)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self._build_energy_chart())
        splitter.addWidget(self._build_busy_chart())
        splitter.addWidget(self._wrap("Waterfall (per-channel max, dBm)", self._build_waterfall()))
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(500)
        self.log_view.setFont(QFont("Menlo", 9))
        splitter.addWidget(self._wrap("Device log", self.log_view))
        splitter.setSizes([320, 180, 220, 100])
        layout.addWidget(splitter, 1)

        self.setCentralWidget(central)
        self.setStatusBar(QStatusBar())
        self.refresh_ports()

        if args.file:
            self.port_box.setEnabled(False)
            QTimer.singleShot(0, self.toggle_connection)
        elif args.port:
            idx = self.port_box.findData(args.port)
            if idx < 0:
                self.port_box.addItem(args.port, args.port)
                idx = self.port_box.count() - 1
            self.port_box.setCurrentIndex(idx)
            QTimer.singleShot(0, self.toggle_connection)

    # ----- Widgets ------------------------------------------------------------

    @staticmethod
    def _wrap(title: str, widget: QWidget) -> QWidget:
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)
        label = QLabel(title)
        label.setStyleSheet("font-weight: bold;")
        v.addWidget(label)
        v.addWidget(widget, 1)
        return box

    def _build_energy_chart(self) -> EnergyPlot:
        self.energy_plot = EnergyPlot()
        return self.energy_plot

    def _build_busy_chart(self) -> BusyPlot:
        self.busy_plot = BusyPlot()
        return self.busy_plot

    def _build_waterfall(self) -> Waterfall:
        self.waterfall = Waterfall()
        return self.waterfall

    # ----- Connection ---------------------------------------------------------

    def refresh_ports(self) -> None:
        current = self.port_box.currentData()
        self.port_box.clear()
        ports = sorted(serial.tools.list_ports.comports(), key=lambda p: p.device)
        # Prefer the Silicon Labs / J-Link VCOM. On macOS, /dev/cu.* is the
        # right device to open; /dev/tty.* blocks waiting for carrier detect.
        preferred = -1
        for p in ports:
            if sys.platform == "darwin" and p.device.startswith("/dev/tty."):
                continue
            label = f"{p.device}  —  {p.description}"
            self.port_box.addItem(label, p.device)
            text = f"{p.description} {p.manufacturer or ''}".lower()
            if preferred < 0 and ("j-link" in text or "silicon labs" in text
                                  or "usbmodem" in p.device):
                preferred = self.port_box.count() - 1
        idx = self.port_box.findData(current) if current else -1
        self.port_box.setCurrentIndex(idx if idx >= 0 else max(preferred, 0))

    def toggle_connection(self) -> None:
        if self._thread is not None:
            self._stop_reader()
            return
        port = None if self._args.file else self.port_box.currentData()
        if not self._args.file and not port:
            self.statusBar().showMessage("No serial port selected.")
            return

        self._reader = SerialReader(port, self._args.baud, self._args.file,
                                    self._args.replay_delay)
        self._thread = QThread(self)
        self._reader.moveToThread(self._thread)
        self._thread.started.connect(self._reader.run)
        self._reader.report.connect(self.on_report)
        self._reader.text.connect(self.log_view.appendPlainText)
        self._reader.error.connect(self.on_error)
        self._reader.finished.connect(self._on_reader_finished)
        self._thread.start()

        source = self._args.file or port
        self.connect_btn.setText("Disconnect")
        self.port_box.setEnabled(False)
        self.statusBar().showMessage(f"Reading {source}… waiting for first report")

    def _stop_reader(self) -> None:
        if self._reader:
            self._reader.stop()
        if self._thread:
            self._thread.quit()
            self._thread.wait(2000)

    def _on_reader_finished(self) -> None:
        if self._thread:
            self._thread.quit()
            self._thread.wait(2000)
        self._thread = None
        self._reader = None
        self.connect_btn.setText("Connect")
        self.port_box.setEnabled(not self._args.file)
        if self._args.file:
            self.statusBar().showMessage(f"Replay finished: {self._report_count} reports")

    def on_error(self, message: str) -> None:
        self.statusBar().showMessage(f"Error: {message}")
        self.log_view.appendPlainText(f"[GUI] error: {message}")

    # ----- Data ---------------------------------------------------------------

    def on_report(self, rep: Report) -> None:
        self._report_count += 1
        n = rep.num_channels

        self.energy_plot.set_report(rep)
        self.busy_plot.set_report(rep)
        self.waterfall.add(rep.max_dbm)

        busiest = sorted(range(n), key=lambda rf: (rep.busy_pct[rf], rep.max_dbm[rf]),
                         reverse=True)[:3]
        quietest = sorted(range(n), key=lambda rf: (rep.busy_pct[rf], rep.avg_dbm[rf]))[:3]
        fmt = lambda rf: f"RF{rf}/BLE{rf_to_ble(rf)} ({rf_to_mhz(rf)} MHz)"
        self.statusBar().showMessage(
            f"Report #{self._report_count} ({rep.passes} passes) at "
            f"{time.strftime('%H:%M:%S', time.localtime(rep.timestamp))} — "
            f"busiest: {', '.join(fmt(c) for c in busiest)} — "
            f"quietest: {', '.join(fmt(c) for c in quietest)}")

        if self._csv_writer:
            row = [f"{rep.timestamp:.3f}", rep.passes]
            for rf in range(n):
                row += [rep.min_dbm[rf], rep.avg_dbm[rf], rep.max_dbm[rf], rep.busy_pct[rf]]
            self._csv_writer.writerow(row)
            self._csv_file.flush()

    def clear_history(self) -> None:
        self.waterfall.clear()

    def _set_wifi_visible(self, visible: bool) -> None:
        self.energy_plot.set_wifi_visible(visible)
        self.busy_plot.set_wifi_visible(visible)

    def toggle_recording(self, on: bool) -> None:
        if on:
            path, _ = QFileDialog.getSaveFileName(
                self, "Record reports to CSV",
                time.strftime("channel_scan_%Y%m%d_%H%M%S.csv"), "CSV (*.csv)")
            if not path:
                self.record_box.setChecked(False)
                return
            self._csv_file = open(path, "w", newline="")
            self._csv_writer = csv.writer(self._csv_file)
            header = ["timestamp", "passes"]
            for rf in range(40):
                header += [f"rf{rf}_min", f"rf{rf}_avg", f"rf{rf}_max", f"rf{rf}_busy"]
            self._csv_writer.writerow(header)
            self.statusBar().showMessage(f"Recording to {path}")
        elif self._csv_file:
            self._csv_file.close()
            self._csv_file = None
            self._csv_writer = None

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self._stop_reader()
        if self._csv_file:
            self._csv_file.close()
        super().closeEvent(event)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", help="serial port to open on start-up")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    parser.add_argument("--file", help="replay a saved serial log instead of a port")
    parser.add_argument("--replay-delay", type=float, default=1.0,
                        help="seconds between reports when replaying (default 1)")
    parser.add_argument("--screenshot", help=argparse.SUPPRESS)
    parser.add_argument("--screenshot-after", type=float, default=4.0, help=argparse.SUPPRESS)
    args = parser.parse_args()

    app = QApplication(sys.argv)
    win = MainWindow(args)
    win.show()
    if args.screenshot:
        # Development aid: save a screenshot after a few seconds and quit.
        QTimer.singleShot(int(args.screenshot_after * 1000), lambda: (win.grab().save(args.screenshot), app.quit()))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

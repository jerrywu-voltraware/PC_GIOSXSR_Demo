"""Read-only table of the measurements in a saved recording file."""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

from PyQt6 import sip
from PyQt6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PyQt6.QtWidgets import (QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
                             QMessageBox, QPushButton, QTableView, QVBoxLayout, QWidget)
from qasync import asyncSlot

from ..protocol import dynamic_alert_text
from ..session_store import export_recording_csv
from .modal import run_modal

HEADERS = ("時間", "VRECT (mV)", "IRECT (mA)", "VOUT (mV)", "IOUT (mA)", "溫度 (°C)",
           "VRECT_MIN (mV)", "VRECT_SET (mV)", "VRECT_HIGH (mV)", "Alert", "Tester")
_ALERT_COLUMN, _TESTER_COLUMN = 9, 10


def _alert_cell(value):
    return f"0x{value:02X} {dynamic_alert_text(value)}" if isinstance(value, int) else str(value)


class MeasurementModel(QAbstractTableModel):
    """Cells are formatted on demand; recordings can hold hundreds of thousands of rows."""

    def __init__(self, rows, parent=None):
        super().__init__(parent)
        self.rows = rows

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole:
            return HEADERS[section] if orientation == Qt.Orientation.Horizontal else section + 1
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        column = index.column()
        if role == Qt.ItemDataRole.TextAlignmentRole:
            left = column in (0, _ALERT_COLUMN)
            side = Qt.AlignmentFlag.AlignLeft if left else Qt.AlignmentFlag.AlignRight
            return side | Qt.AlignmentFlag.AlignVCenter
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        value = self.rows[index.row()][column]
        if value is None:
            return ""
        if column == 0:
            return value.replace("T", " ")
        if column == _ALERT_COLUMN:
            return _alert_cell(value)
        if column == _TESTER_COLUMN and isinstance(value, int):
            return f"0x{value:02X}"
        return str(value)


class RecordingViewer(QWidget):
    def __init__(self, recording, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.recording = recording
        self._export_task = None
        self.setWindowTitle(f"紀錄檢視 · {recording.path.name}")

        started = (f"{recording.started_at:%Y-%m-%d %H:%M:%S}" if recording.started_at else "未知")
        minutes, seconds = divmod(int(recording.duration_s), 60)
        hours, minutes = divmod(minutes, 60)
        summary = [f"裝置：{recording.device_name}", f"開始時間：{started}",
                   f"紀錄長度：{hours:02d}:{minutes:02d}:{seconds:02d}",
                   f"量測筆數：{len(recording.rows)}"]
        if recording.failed_count:
            summary.append(f"讀取失敗：{recording.failed_count}")
        self.summary_label = self._label("　".join(summary))
        self.export_btn = QPushButton("匯出 CSV")
        self.export_btn.clicked.connect(self._export_csv)
        top = QHBoxLayout()
        top.addWidget(self.summary_label, 1)
        top.addWidget(self.export_btn)

        self.model = MeasurementModel(recording.rows, self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.empty_label = self._label("這個紀錄檔沒有任何成功的量測。")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setVisible(bool(recording.rows))
        self.empty_label.setVisible(not recording.rows)
        self.status_label = self._label("")
        self.status_label.hide()

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.empty_label, 1)
        layout.addWidget(self.status_label)
        self._size_columns()

    def _label(self, text):
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)  # File contents are not markup.
        label.setWordWrap(True)
        return label

    def _size_columns(self):
        # Fixed widths from the widest expected text: measuring every row would stall the UI.
        self.ensurePolished()
        metrics = self.table.fontMetrics()
        header = self.table.horizontalHeader()
        header.ensurePolished()
        # Alert text varies a lot in length, so measure each distinct value once.
        alerts = {row[_ALERT_COLUMN] for row in self.model.rows} - {None}
        for column, title in enumerate(HEADERS):
            samples = ["0000-00-00 00:00:00.000" if column == 0 else "000000"]
            if column == _ALERT_COLUMN:
                samples += map(_alert_cell, alerts)
            self.table.setColumnWidth(column, max(*map(metrics.horizontalAdvance, samples),
                                                  header.fontMetrics().horizontalAdvance(title)) + 24)
        width = (sum(self.table.columnWidth(c) for c in range(len(HEADERS)))
                 + self.table.verticalHeader().fontMetrics().horizontalAdvance("000000") + 70)
        screen = self.screen().availableGeometry()
        self.resize(min(width, screen.width() - 40), min(600, screen.height() - 80))

    def _show_status(self, text):
        self.status_label.setText(text)
        self.status_label.show()

    @asyncSlot()
    async def _export_csv(self):
        if self._export_task:
            return
        source = self.recording.path
        proposed = source.with_name(source.stem + f"-export-{datetime.now():%H%M%S}.csv")
        path, _ = await run_modal(QFileDialog.getSaveFileName, self, "匯出量測 CSV", str(proposed),
                                  "CSV (*.csv)", options=QFileDialog.Option.DontConfirmOverwrite)
        if not path or sip.isdeleted(self):
            return
        if Path(path).exists():
            await run_modal(QMessageBox.warning, self, "匯出 CSV",
                            "匯出檔已存在，請使用新的檔名；既有檔案不會被覆寫。")
            return
        self._export_task = asyncio.current_task()
        self.export_btn.setEnabled(False)
        self.export_btn.setText("匯出中…")
        try:
            exported = await asyncio.to_thread(export_recording_csv, source, path)
            self._show_status(f"CSV 已匯出：{exported}")
        except Exception as exc:
            self._show_status(f"匯出失敗：{exc}")
            await run_modal(QMessageBox.warning, self, "匯出失敗", str(exc))
        finally:
            self._export_task = None
            self.export_btn.setEnabled(True)
            self.export_btn.setText("匯出 CSV")
            if self.isHidden():  # Closed while exporting.
                self.deleteLater()

    async def wait_export(self):
        if self._export_task:
            await asyncio.shield(self._export_task)

    def closeEvent(self, event):
        super().closeEvent(event)
        if not self._export_task:
            self.deleteLater()  # Release the rows.

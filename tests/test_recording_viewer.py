"""Saved recording viewer: displayed values, export parity and read-only access."""
import asyncio
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6 import sip
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtWidgets import QApplication, QMessageBox

from app.protocol import dynamic_alert_text
from app.session_store import SessionRecorder, export_recording_csv, load_recording
from app.windows.main_window import MainWindow
from app.windows.recording_viewer import RecordingViewer

AT = '2026-03-04T05:06:07.089+00:00'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Reading:
    valid = True
    raw = None
    vrect_mv, irect_ma, vout_mv, iout_ma, temperature_c = 5000, 410, 4900, 390, 36
    vrect_min_mv, vrect_set_mv, vrect_high_mv = 4000, 5200, 6000
    pru_alert, tester_cmd = 2, 0

    def __init__(self, validity=0xFC, **values):
        self.optional_fields_validity = validity
        self.__dict__.update(values)


class RecordingViewerTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.path = self.folder / '紀錄 #1.sqlite'
        with patch('app.windows.main_window.UpdateController'):
            self.window = MainWindow(check_updates=False)
        self.window.show()

    async def asyncTearDown(self):
        if not self.window._closed:
            await self.window._shutdown()
        self.temp.cleanup()

    async def make_recording(self, readings=True):
        recorder = await SessionRecorder.create(self.path, {'device_name': 'Test <PRU>'})
        if readings:
            recorder.record_sample(Reading(), at=AT)
            recorder.record_sample(error='read timed out', at=AT)
            recorder.record_sample(Reading(validity=0, pru_alert=0x80, tester_cmd=0x1F), at=AT)
        recorder.record_event('marker', 'not a measurement', at=AT)
        await recorder.close()
        return recorder

    def cells(self, viewer, row):
        return [viewer.model.data(viewer.model.index(row, column))
                for column in range(viewer.model.columnCount())]

    async def test_shows_measurements_without_touching_the_file(self):
        await self.make_recording()
        before = digest(self.path)
        viewer = await self.window.open_recording(self.path)
        local = load_recording(self.path).rows[0][0].replace('T', ' ')
        self.assertRegex(local, r'^2026-03-0\d \d\d:\d\d:07\.089$')
        self.assertEqual(viewer.model.rowCount(), 2)
        self.assertEqual(self.cells(viewer, 0), [local, '5000', '410', '4900', '390', '36',
                                                 '4000', '5200', '6000', '0x02 PRU Charge Port', '0x00'])
        self.assertEqual(self.cells(viewer, 1), [local, '5000', '410', '', '', '',
                                                 '', '', '', '0x80 Over-voltage', '0x1F'])
        self.assertIn(self.path.name, viewer.windowTitle())
        text = viewer.summary_label.text()
        for part in ('Test <PRU>', '量測筆數：2', '讀取失敗：1'):
            self.assertIn(part, text)
        self.assertFalse(viewer.isModal())
        self.assertIs(viewer.parent(), self.window)
        self.assertTrue(viewer.table.isVisible())
        self.assertFalse(viewer.empty_label.isVisible())
        self.assertEqual(digest(self.path), before)

    def test_dynamic_alert_text(self):
        self.assertEqual(dynamic_alert_text(0), '無警報')
        self.assertEqual(dynamic_alert_text(2), 'PRU Charge Port')
        self.assertEqual(dynamic_alert_text(130), 'Over-voltage, PRU Charge Port')
        self.assertEqual(dynamic_alert_text(255).split(', '), [
            'Over-voltage', 'Over-current', 'Over-temp', 'PRU Self Protection', 'Charge Complete',
            'Wired Charger Detect', 'PRU Charge Port', 'Adjust Power Response'])
        self.assertEqual(dynamic_alert_text(None), '')

    async def test_export_matches_recorder_and_never_overwrites(self):
        recorder = await self.make_recording()
        before = digest(self.path)
        expected = (await recorder.export_csv(self.folder / 'recorder.csv')).read_bytes()
        viewer = await self.window.open_recording(self.path)
        destination = self.folder / 'viewer.csv'
        dialog = 'app.windows.recording_viewer.QFileDialog.getSaveFileName'
        with patch(dialog, return_value=(str(destination), '')):
            await viewer._export_csv()
        self.assertEqual(destination.read_bytes(), expected)
        destination.write_text('keep')
        with patch(dialog, return_value=(str(destination), '')), \
                patch('app.windows.recording_viewer.QMessageBox.warning') as warning:
            await viewer._export_csv()
        warning.assert_called_once()
        self.assertEqual(destination.read_text(), 'keep')
        with self.assertRaises(FileExistsError):
            export_recording_csv(self.path, destination)
        self.assertEqual(digest(self.path), before)

    async def test_no_successful_reading_shows_explanation(self):
        await self.make_recording(readings=False)
        viewer = await self.window.open_recording(self.path)
        self.assertTrue(viewer.empty_label.isVisible())
        self.assertFalse(viewer.table.isVisible())
        self.assertNotIn('讀取失敗', viewer.summary_label.text())

    async def test_unreadable_files_show_a_message(self):
        await self.make_recording()
        whole = self.path.read_bytes()
        text = self.folder / 'text.sqlite'
        text.write_text('not a database ' * 100)
        damaged = self.folder / 'damaged.sqlite'
        damaged.write_bytes(whole[:len(whole) // 2])
        empty = self.folder / 'empty.sqlite'
        empty.write_bytes(b'')
        other = self.folder / 'other.sqlite'
        with closing(sqlite3.connect(other)) as connection:
            connection.execute('CREATE TABLE records (id INTEGER)')
        for path in (text, damaged, empty, other, self.folder / 'missing.sqlite'):
            with self.subTest(path.name):
                before = digest(path) if path.exists() else None
                with patch('app.windows.main_window.QMessageBox.warning') as warning:
                    self.assertIsNone(await self.window.open_recording(path))
                warning.assert_called_once()
                self.assertRegex(warning.call_args.args[2], '紀錄檔|讀不到')
                self.assertEqual(digest(path) if path.exists() else None, before)
        self.assertEqual(self.window.findChildren(RecordingViewer), [])

    async def test_opening_the_file_being_recorded_does_not_disturb_it(self):
        recorder = await SessionRecorder.create(self.path)
        try:
            recorder.record_sample(Reading())
            await recorder.flush()
            viewer = await self.window.open_recording(self.path)
            self.assertEqual(viewer.model.rowCount(), 1)
            recorder.record_sample(Reading(vrect_mv=5100))
            await recorder.flush()
            self.assertEqual((recorder.sample_count, recorder.error), (2, ''))
            self.assertEqual(len(load_recording(self.path).rows), 2)
        finally:
            await recorder.close()

    async def test_menu_shortcut_and_closing_main_window_closes_viewers(self):
        await self.make_recording()
        menus = [action.text() for action in self.window.menuBar().actions()]
        self.assertEqual(menus, ['檔案', 'Help'])
        self.assertEqual(self.window.open_recording_action.shortcut().toString(), 'Ctrl+O')
        with patch('app.windows.main_window.QFileDialog.getOpenFileName',
                   return_value=(str(self.path), '')):
            self.window.open_recording_action.trigger()
            for _ in range(200):
                if self.window.findChildren(RecordingViewer):
                    break
                await asyncio.sleep(.01)
        viewer, = self.window.findChildren(RecordingViewer)
        self.assertTrue(viewer.isVisible())
        self.window.close()
        for _ in range(200):
            if self.window._closed:
                break
            await asyncio.sleep(.01)
        self.assertTrue(self.window._closed)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        self.assertTrue(sip.isdeleted(viewer))
        self.assertFalse([w for w in QApplication.topLevelWidgets() if w.isVisible()])

    async def test_closing_main_window_during_an_export_finishes_it_without_an_error(self):
        await self.make_recording()
        viewer = await self.window.open_recording(self.path)
        other = await self.window.open_recording(self.path)
        destination = self.folder / 'export.csv'
        release = threading.Event()

        def slow_export(*args):
            release.wait(5)
            return export_recording_csv(*args)

        module = 'app.windows.recording_viewer.'
        with patch(module + 'export_recording_csv', slow_export), \
                patch(module + 'QFileDialog.getSaveFileName', return_value=(str(destination), '')), \
                patch.object(QMessageBox, 'warning') as warning:
            exporting = viewer._export_csv()
            while not viewer._export_task:
                await asyncio.sleep(0)
            closing_window = asyncio.ensure_future(self.window._shutdown())
            await asyncio.sleep(.05)
            self.assertFalse(closing_window.done())
            release.set()
            while not closing_window.done():
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
                await asyncio.sleep(0)
            await exporting
        warning.assert_not_called()
        self.assertEqual(len(destination.read_text('utf-8-sig').splitlines()), 3)
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        self.assertTrue(sip.isdeleted(viewer) and sip.isdeleted(other))


if __name__ == '__main__':
    unittest.main()

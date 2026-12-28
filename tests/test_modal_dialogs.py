"""PRU polling must survive the save dialogs opened from coroutines.

Real PruTestPage, qasync loop and QFileDialog (offscreen); only BLE is fake.
A blocking dialog opened inside a task step runs a nested Qt loop in which asyncio
cannot resume the polling task, so that wakeup is lost and polling stops for good.
"""
import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import qasync
from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QFileDialog

from app.constants import UUID_PRU_STATIC_READ
from app.windows.pru_test_page import PruTestPage

STATIC = bytes.fromhex("0001000510047B50980850146810DC0500000000")
DYNAMIC = bytes.fromhex("FC75130000401324033C98086810501402000000")
DIALOG_SECONDS = 1.2


class FakeBle:
    is_connected = True
    address = "00:00:00:00:00:00"
    device = None
    device_names = {}

    def __init__(self):
        self.reads = 0

    def set_notification_callback(self, callback): pass
    def find_target_service(self): return object()
    async def discover(self): pass
    async def enable_notify(self, uuid): pass
    async def disable_all_notify(self): pass

    async def read_pru(self, uuid):
        await asyncio.sleep(.05)
        if uuid == UUID_PRU_STATIC_READ:
            return STATIC
        self.reads += 1
        return DYNAMIC


class ModalDialogPollingTest(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        previous_cwd = Path.cwd()
        work = tempfile.TemporaryDirectory(prefix="pru-modal-", ignore_cleanup_errors=True)
        self.addCleanup(work.cleanup)
        self.addCleanup(os.chdir, previous_cwd)  # Runs before the directory is removed.
        self.work = Path(work.name)
        os.chdir(self.work)
        self.loop = qasync.QEventLoop(self.app)
        asyncio.set_event_loop(self.loop)
        self.addCleanup(asyncio.set_event_loop, None)
        self.addCleanup(self.loop.close)

    def test_polling_and_recording_survive_save_dialogs(self):
        self.loop.run_until_complete(self._scenario())

    async def _scenario(self):
        errors = []
        asyncio.get_running_loop().set_exception_handler(lambda loop, context: errors.append(context))
        ble = FakeBle()
        page = PruTestPage(ble)
        page.show()
        try:
            await asyncio.wait_for(page.enter_page(), 3)
            page.controller.set_poll_interval(.5)
            await asyncio.sleep(.7)
            self.assertGreater(ble.reads, 0, "polling never started")

            await self._through_dialog(page, ble, page._toggle_recording, recording_before=False)
            self.assertTrue(page.controller.recording, page._record_error)

            await self._through_dialog(page, ble, page._export_csv, recording_before=True)
            self.assertEqual(page._record_error, "")
            self.assertEqual(len(list(self.work.glob("*.csv"))), 1)
            self.assertEqual(errors, [])
        finally:
            recorder = page.controller and page.controller.recorder
            task = page.leave_page(force=True)
            if task:
                done, _ = await asyncio.wait({task}, timeout=3)
                if not done and recorder:
                    # A failed run must not hang on the non-daemon writer thread.
                    await recorder.close()
                self.assertTrue(done, "leave_page(force=True) did not finish")
                task.result()
            page.close()
            page.deleteLater()
        self.assertEqual(errors, [])

    async def _through_dialog(self, page, ble, slot, recording_before):
        """Run a slot, accept its dialog after a while, check data keeps flowing."""
        def samples():
            recorder = page.controller.recorder
            return recorder.sample_count if recorder else 0

        seen = {}

        def accept():
            dialog = QApplication.activeModalWidget()
            if isinstance(dialog, QFileDialog):
                seen["reads"] = ble.reads - reads
                seen["samples"] = samples() - stored
                dialog.accept()

        reads, stored = ble.reads, samples()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(accept)
        started = time.monotonic()
        timer.start(int(DIALOG_SECONDS * 1000))
        await asyncio.wait_for(slot(), 5)
        self.assertGreaterEqual(time.monotonic() - started, DIALOG_SECONDS * .9)
        self.assertIn("reads", seen, "the file dialog did not open")
        self.assertGreater(seen["reads"], 0, "no dynamic reads while the dialog was open")
        if recording_before:
            self.assertGreater(seen["samples"], 0, "nothing recorded while the dialog was open")

        reads, stored = ble.reads, samples()
        await asyncio.sleep(1.2)
        self.assertGreaterEqual(ble.reads - reads, 2, "polling stopped after the dialog closed")
        self.assertGreater(samples(), stored, "no samples stored after the dialog closed")


if __name__ == "__main__":
    unittest.main()

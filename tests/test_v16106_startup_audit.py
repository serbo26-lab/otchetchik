"""Exercise startup failure handling, exception hook and actual window lifecycle."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sqlite3
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PySide6.QtCore import QLockFile
from PySide6.QtWidgets import QMessageBox

from src.uk728 import app, db, paths


class StartupAuditTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        override = patch.object(paths, "app_dir", return_value=self.root)
        override.start()
        self.addCleanup(override.stop)
        self.qt = Mock()
        self.qt.exec.return_value = 0
        for target, replacement in (
            ("QApplication", Mock(return_value=self.qt)),
            ("install_dialog_translation", Mock()),
            ("install_exception_hook", Mock()),
            ("MainWindow", Mock()),
        ):
            patcher = patch.object(app, target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_restore_failure_stops_before_database_open(self):
        with patch.object(app, "apply_pending_restore", side_effect=ValueError("synthetic restore")), \
             patch.object(db, "init_db") as init, patch.object(QMessageBox, "critical") as critical:
            self.assertEqual(app.main(), 1)
        init.assert_not_called()
        app.MainWindow.assert_not_called()
        self.qt.exec.assert_not_called()
        self.assertIn("synthetic restore", critical.call_args.args[2])

    def test_migration_failure_stops_before_window_open(self):
        with patch.object(app, "apply_pending_restore", return_value=None), \
             patch.object(db, "init_db", side_effect=sqlite3.OperationalError("synthetic database")), \
             patch.object(QMessageBox, "critical") as critical:
            self.assertEqual(app.main(), 1)
        app.MainWindow.assert_not_called()
        self.qt.exec.assert_not_called()
        self.assertIn("synthetic database", critical.call_args.args[2])

    def test_missing_assistant_does_not_block_startup(self):
        missing = self.root / "missing.db"
        self.qt.exec.return_value = 7
        with patch.object(app.assistant_source, "configured_source_path", return_value=missing), \
             patch.object(app.assistant_source, "synchronize") as sync:
            self.assertEqual(app.main(), 7)
        sync.assert_not_called()
        self.assertFalse(missing.exists())
        window = app.MainWindow.return_value
        window.show.assert_called_once()
        self.assertIn("не найдена", window.backups_tab.update_assistant_status.call_args.args[0])

    def test_assistant_read_failure_does_not_block_startup(self):
        source = self.root / "synthetic.db"
        source.write_bytes(b"synthetic invalid database")
        with patch.object(app.assistant_source, "configured_source_path", return_value=source), \
             patch.object(app.assistant_source, "synchronize", side_effect=ValueError("synthetic read error")):
            self.assertEqual(app.main(), 0)
        self.assertEqual(source.read_bytes(), b"synthetic invalid database")
        window = app.MainWindow.return_value
        self.assertIn("synthetic read error", window.backups_tab.update_assistant_status.call_args.args[0])

    def test_window_creation_failure_returns_nonzero(self):
        app.MainWindow.side_effect = RuntimeError("synthetic widget error")
        with patch.object(QMessageBox, "critical") as critical:
            self.assertEqual(app.main(), 1)
        self.qt.exec.assert_not_called()
        self.assertIn("synthetic widget error", critical.call_args.args[2])

    def test_restore_notice_and_sync_success(self):
        source = self.root / "synthetic.db"
        source.touch()
        protected = self.root / "protected.db"

        def immediate(_delay, _context, callback):
            callback()

        with patch.object(app, "apply_pending_restore", return_value=protected), \
             patch.object(app.assistant_source, "configured_source_path", return_value=source), \
             patch.object(app.assistant_source, "synchronize") as sync, \
             patch.object(app.QTimer, "singleShot", side_effect=immediate), \
             patch.object(QMessageBox, "information") as notice:
            self.assertEqual(app.main(), 0)
        sync.assert_called_once_with()
        self.assertIn(str(protected), notice.call_args.args[2])


    def test_second_instance_never_opens_database_or_restores(self):
        lock = QLockFile(str(paths.data_dir() / ".reporter.lock"))
        lock.setStaleLockTime(0)
        self.assertTrue(lock.tryLock(0))
        self.addCleanup(lock.unlock)
        with patch.object(app, "apply_pending_restore") as restore, \
             patch.object(db, "init_db") as init, patch.object(QMessageBox, "critical") as critical:
            self.assertEqual(app.main(), 1)
        restore.assert_not_called()
        init.assert_not_called()
        app.MainWindow.assert_not_called()
        self.assertIn("Закройте другой экземпляр", critical.call_args.args[2])

    def test_lock_is_released_after_startup_failure_and_normal_exit(self):
        with patch.object(app, "apply_pending_restore", side_effect=ValueError("synthetic failure")), \
             patch.object(QMessageBox, "critical"):
            self.assertEqual(app.main(), 1)
        with patch.object(app.assistant_source, "configured_source_path",
                          return_value=self.root / "missing.db"):
            self.assertEqual(app.main(), 0)
        lock = QLockFile(str(paths.data_dir() / ".reporter.lock"))
        self.assertTrue(lock.tryLock(0))
        lock.unlock()


class ApplicationHookTests(unittest.TestCase):
    def test_exception_hook_displays_original_failure(self):
        previous = sys.excepthook
        self.addCleanup(setattr, sys, "excepthook", previous)
        with patch.object(QMessageBox, "critical") as critical:
            app.install_exception_hook()
            error = ValueError("synthetic exception")
            sys.excepthook(type(error), error, None)
        self.assertIn("synthetic exception", critical.call_args.args[2])

    def test_application_directory_source_and_frozen_modes(self):
        with patch.object(sys, "frozen", False, create=True):
            self.assertEqual(paths.app_dir(), Path(paths.__file__).resolve().parents[2])
        with patch.object(sys, "frozen", True, create=True):
            self.assertEqual(paths.app_dir(), Path(sys.executable).resolve().parent)


if __name__ == "__main__":
    unittest.main()

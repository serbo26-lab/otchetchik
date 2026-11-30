"""V1.6.10 backup recovery must never silently lose existing report data."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QMessageBox

from src.uk728 import backup_restore, db, paths
from src.uk728.backup_restore import (
    verify_backup, stage_restore, pending_restore,
    cancel_restore, apply_pending_restore,
)
from src.uk728.paths import db_path, data_dir, make_backup, cleanup_backups
from src.uk728.app import MainWindow


class BackupRestorationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        p = patch("src.uk728.paths.app_dir", return_value=Path(self.tmp.name))
        p.start()
        self.addCleanup(p.stop)
        db.init_db()

    def create_company(self, name):
        return db.execute("INSERT INTO companies(name) VALUES(?)", (name,))

    def count_companies(self):
        return db.row("SELECT COUNT(*) AS n FROM companies")["n"]

    def test_verified_restore_is_only_applied_on_next_start_and_has_guard(self):
        self.create_company("В резервной копии")
        snapshot = make_backup("manual")
        result = verify_backup(snapshot)
        self.assertEqual(result["companies"], 1)
        self.create_company("После резервной копии")
        self.assertEqual(self.count_companies(), 2)
        request = stage_restore(snapshot)
        self.assertTrue(request["sha256"])
        self.assertEqual(self.count_companies(), 2)
        self.assertIsNotNone(pending_restore())
        # This simulates the next program start, before any widgets open.
        guard = apply_pending_restore()
        self.assertIsNotNone(guard)
        self.assertTrue(guard.exists())
        self.assertEqual(self.count_companies(), 1)
        self.assertIsNone(pending_restore())
        self.assertEqual(verify_backup(guard)["companies"], 2)
        with sqlite3.connect(guard) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM companies WHERE name='После резервной копии'").fetchone()[0], 1
            )

    def test_cancel_does_not_touch_current_database(self):
        self.create_company("Исходная")
        snapshot = make_backup("manual")
        record = stage_restore(snapshot)
        staged = data_dir() / "backups" / record["snapshot"]
        self.assertTrue(staged.is_file())
        self.create_company("Новая")
        self.assertTrue(cancel_restore())
        self.assertFalse(staged.exists())
        self.assertIsNone(pending_restore())
        self.assertIsNone(apply_pending_restore())
        self.assertEqual(self.count_companies(), 2)

    def test_invalid_or_unrelated_sqlite_backup_is_rejected(self):
        path = data_dir() / "backups" / "invalid.db"
        path.write_bytes(b"not sqlite at all")
        with self.assertRaises(ValueError):
            verify_backup(path)
        with self.assertRaises(ValueError):
            stage_restore(path)
        self.assertIsNone(pending_restore())
        unrelated = data_dir() / "backups" / "unrelated.db"
        with sqlite3.connect(unrelated) as conn:
            conn.execute("CREATE TABLE other(id INTEGER)")
        with self.assertRaisesRegex(ValueError, "полной базой"):
            verify_backup(unrelated)
        self.assertIsNone(pending_restore())

    def test_restore_rejects_source_changed_after_confirmation(self):
        self.create_company("Synthetic original")
        source = make_backup("manual")
        preview = verify_backup(source, include_digest=True)
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("UPDATE companies SET name='Synthetic changed'")
        with self.assertRaisesRegex(ValueError, "изменилась после подтверждения"):
            stage_restore(source, expected_digest=preview["logical_digest"])
        self.assertIsNone(pending_restore())
        self.assertEqual(self.count_companies(), 1)

    def test_restore_rechecks_staged_snapshot_after_guard_creation(self):
        self.create_company("Synthetic original")
        source = make_backup("manual")
        request = stage_restore(source)
        self.create_company("Synthetic later")
        staged = data_dir() / "backups" / request["snapshot"]

        def backup_and_change(reason):
            guard = make_backup(reason)
            with closing(sqlite3.connect(staged)) as conn, conn:
                conn.execute("UPDATE companies SET name='Synthetic changed'")
            return guard

        with patch("src.uk728.backup_restore.make_backup", side_effect=backup_and_change):
            with self.assertRaisesRegex(ValueError, "была изменена"):
                apply_pending_restore()
        self.assertEqual(self.count_companies(), 2)
        self.assertIsNotNone(pending_restore())
        cancel_restore()

    def test_changed_staged_file_does_not_modify_live_database(self):
        self.create_company("Актуальная")
        snapshot = make_backup("manual")
        stage_restore(snapshot)
        self.create_company("Позже")
        record = pending_restore()
        staged = data_dir() / "backups" / record["snapshot"]
        staged.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "была изменена"):
            apply_pending_restore()
        self.assertEqual(self.count_companies(), 2)
        self.assertIsNotNone(pending_restore())
        cancel_restore()

    def test_cannot_replace_an_unprocessed_request(self):
        self.create_company("Проверка")
        original = make_backup("manual")
        req = stage_restore(original)
        with self.assertRaises(RuntimeError):
            stage_restore(original)
        self.assertEqual(pending_restore()["sha256"], req["sha256"])

    def test_reject_future_schema_version_without_creating_request(self):
        future = data_dir() / "backups" / "future.db"
        with sqlite3.connect(db_path()) as current, sqlite3.connect(future) as dst:
            current.backup(dst)
        with sqlite3.connect(future) as conn:
            conn.execute("UPDATE app_meta SET value='999' WHERE key='schema_version'")
            conn.commit()
        with self.assertRaisesRegex(ValueError, "новее поддерживаемой"):
            verify_backup(future)
        with self.assertRaises(ValueError):
            stage_restore(future)
        self.assertIsNone(pending_restore())

    def test_no_backup_prevents_any_destructive_restore(self):
        self.create_company("Текущая")
        previous = make_backup("manual")
        stage_restore(previous)
        self.create_company("Не удалять")
        with patch("src.uk728.backup_restore.make_backup", side_effect=OSError("no space")):
            with self.assertRaisesRegex(OSError, "no space"):
                apply_pending_restore()
        self.assertEqual(self.count_companies(), 2)
        self.assertIsNotNone(pending_restore())

    def test_cleanup_only_rotates_auto_backups_not_safety_or_manual(self):
        self.create_company("Хранение")
        manual = make_backup("manual")
        safety = make_backup("before_restore")
        # Automatic backups only occur after real changes. Two different
        # versions are needed to check that retention removes only autos.
        self.create_company("Версия 1")
        old_auto = make_backup("auto")
        self.create_company("Версия 2")
        newer_auto = make_backup("auto")
        cleanup_backups(max_files=1)
        self.assertTrue(manual.exists())
        self.assertTrue(safety.exists())
        self.assertFalse(old_auto.exists())
        self.assertTrue(newer_auto.exists())

    def test_archive_ui_can_check_and_stage_copy(self):
        window = MainWindow()
        self.addCleanup(window.close)
        self.create_company("Архив")
        copy = make_backup("manual")
        page = window.backups_tab
        page.refresh()
        index = next(
            i for i in range(page.archive_list.count())
            if page.archive_list.item(i).data(0x0100) == str(copy)
        )
        page.archive_list.setCurrentRow(index)
        self.assertTrue(page.check_button.isEnabled())
        self.assertTrue(page.restore_button.isEnabled())
        page.check_backup()
        self.assertIn("Копия проверена", page.info.toPlainText())
        with patch("src.uk728.app.QMessageBox.question", return_value=QMessageBox.Yes), \
             patch("src.uk728.app.QMessageBox.information"):
            page.restore_selected()
        self.assertIsNotNone(pending_restore())
        self.assertFalse(page.restore_button.isEnabled())
        self.assertTrue(page.cancel_button.isEnabled())
        with patch("src.uk728.app.QMessageBox.question", return_value=QMessageBox.Yes):
            page.cancel_pending()
        self.assertIsNone(pending_restore())

    def test_created_copy_is_selected_and_check_state_follows_selection(self):
        window = MainWindow()
        self.addCleanup(window.close)
        page = window.backups_tab
        self.create_company("Synthetic one")
        first = make_backup("manual")
        self.create_company("Synthetic two")
        page.backup_now()
        selected = page._selected_path()
        self.assertIsNotNone(selected)
        self.assertNotEqual(selected, first)
        page.check_backup()
        self.assertEqual(page._checked_path, selected)
        index = next(i for i in range(page.archive_list.count())
                     if page.archive_list.item(i).data(0x0100) == str(first))
        page.archive_list.setCurrentRow(index)
        self.assertIsNone(page._checked_path)
        self.assertIn(first.name, page.info.toPlainText())
        self.assertNotIn("Копия проверена", page.info.toPlainText())
        with patch("src.uk728.backups_ui.verify_backup", side_effect=ValueError("Synthetic damaged copy")), \
             patch.object(QMessageBox, "warning"):
            page.check_backup()
        self.assertFalse(page.restore_button.isEnabled())
        self.assertIn("Synthetic damaged copy", page.info.toPlainText())
        page.check_backup()
        self.assertTrue(page.restore_button.isEnabled())

    def test_invalid_restore_request_can_be_quarantined_without_touching_db(self):
        window = MainWindow()
        self.addCleanup(window.close)
        self.create_company("Synthetic unchanged")
        page = window.backups_tab
        marker = data_dir() / ".restore_request.json"
        raw = '{"snapshot":"../../other.db"}'
        marker.write_text(raw, encoding="utf-8")
        page.refresh()
        self.assertIn("повреждена", page.pending_message.text())
        self.assertFalse(page.external_button.isEnabled())
        self.assertTrue(page.cancel_button.isEnabled())
        self.assertNotIn("Восстановление подготовлено", page.pending_message.text())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            page.cancel_pending()
        self.assertTrue(marker.is_file())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.cancel_pending()
        self.assertFalse(marker.exists())
        saved = list(data_dir().glob(".restore_request_invalid_*.json"))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].read_text(encoding="utf-8"), raw)
        self.assertEqual(self.count_companies(), 1)
        self.assertTrue(page.external_button.isEnabled())

    def test_pending_record_cannot_point_outside_backups_directory(self):
        marker = data_dir() / ".restore_request.json"
        marker.write_text('{"snapshot":"../../other.db"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Неверный путь"):
            pending_restore()
        marker.unlink()


    def test_restore_rolls_back_valid_but_different_data(self):
        self.create_company("Учебная копия")
        source = make_backup("manual")
        stage_restore(source)
        self.create_company("Учебное актуальное изменение")
        before = paths._logical_digest(db_path())
        copy = backup_restore._copy_database
        calls = []

        def copy_and_change(source_path, target_path):
            calls.append(source_path)
            copy(source_path, target_path)
            if len(calls) == 1:
                with closing(sqlite3.connect(target_path)) as conn, conn:
                    conn.execute("UPDATE companies SET name='Учебная подмена'")

        with patch.object(backup_restore, "_copy_database", side_effect=copy_and_change):
            with self.assertRaisesRegex(ValueError, "не совпадают"):
                apply_pending_restore()
        self.assertEqual(len(calls), 2)
        self.assertEqual(paths._logical_digest(db_path()), before)
        self.assertEqual(paths._logical_digest(calls[1]), before)
        self.assertIsNotNone(pending_restore())
        self.assertIsNotNone(apply_pending_restore())
        self.assertEqual(self.count_companies(), 1)

    def test_restore_without_live_database_is_published_only_after_verification(self):
        self.create_company("Учебная копия")
        source = make_backup("manual")
        stage_restore(source)
        db_path().unlink()
        copy = backup_restore._copy_database

        def copy_and_change(source_path, target_path):
            copy(source_path, target_path)
            with closing(sqlite3.connect(target_path)) as conn, conn:
                conn.execute("UPDATE companies SET name='Учебная подмена'")

        with patch.object(backup_restore, "_copy_database", side_effect=copy_and_change):
            with self.assertRaisesRegex(ValueError, "не совпадают"):
                apply_pending_restore()
        self.assertFalse(db_path().exists())
        self.assertFalse(list(data_dir().glob(".restore_new_*")))
        self.assertIsNotNone(pending_restore())
        self.assertIsNone(apply_pending_restore())
        self.assertEqual(paths._logical_digest(db_path()), paths._logical_digest(source))
        self.assertIsNone(pending_restore())

    def test_stage_failure_removes_temporary_files_and_keeps_live_data(self):
        self.create_company("Учебная организация")
        source = make_backup("manual")
        before = paths._logical_digest(db_path())
        replace = backup_restore.os.replace

        def reject_marker(source_path, target_path):
            if target_path == backup_restore._marker_path():
                raise OSError("synthetic marker write failure")
            return replace(source_path, target_path)

        with patch.object(backup_restore.os, "replace", side_effect=reject_marker):
            with self.assertRaisesRegex(OSError, "marker write failure"):
                stage_restore(source)
        self.assertIsNone(pending_restore())
        self.assertFalse(list((data_dir() / "backups").glob(".restore_pending_*")))
        self.assertFalse(list(data_dir().glob(".restore_request.tmp")))
        self.assertEqual(paths._logical_digest(db_path()), before)

    def test_missing_live_guard_does_not_modify_database(self):
        self.create_company("Учебная организация")
        source = make_backup("manual")
        stage_restore(source)
        self.create_company("Учебное новое изменение")
        before = paths._logical_digest(db_path())
        with patch.object(backup_restore, "make_backup", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "защитить"):
                apply_pending_restore()
        self.assertEqual(paths._logical_digest(db_path()), before)
        self.assertIsNotNone(pending_restore())


    def test_new_backups_and_staged_snapshots_are_standalone(self):
        self.create_company("Учебная организация")
        with closing(db.connect()) as live:
            self.assertEqual(live.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            with live:
                live.execute("INSERT INTO companies(name) VALUES('Учебная запись WAL')")
            before = paths._logical_digest(db_path())
            source = make_backup("manual")
            self.assertEqual(paths._logical_digest(source), before)
            self.assertEqual(live.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        request = stage_restore(source)
        staged = data_dir() / "backups" / request["snapshot"]
        for snapshot in (source, staged):
            with closing(sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            self.assertEqual(paths._logical_digest(snapshot), before)
            for suffix in ("-wal", "-shm", "-journal"):
                self.assertFalse(snapshot.with_name(snapshot.name + suffix).exists())
        self.assertTrue(cancel_restore())
        self.assertFalse(list(staged.parent.glob(staged.name + "*")))


if __name__ == "__main__":
    unittest.main()

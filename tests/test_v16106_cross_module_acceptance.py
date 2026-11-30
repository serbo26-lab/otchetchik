"""Cross-module acceptance of editor, archive and startup failure paths."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PySide6.QtCore import Qt, QCoreApplication, QEvent
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QMessageBox, QFileDialog, QTableWidgetSelectionRange

from src.uk728 import app, db, paths, backup_restore, backups_ui, ui_editors
from src.uk728.directory_ui import WorksTab, CategoriesTab
from src.uk728.templates_ui import TemplatesTab
from src.uk728.property_ui import HousesTab
from src.uk728.backups_ui import BackupsTab


BUSY = "synthetic database busy"
WORK = "Учебная работа"
SECTION = "Содержание"
WORK_SQL = "SELECT * FROM work_items WHERE is_active=1"


class RemainingModuleAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])
        cls.qt.setQuitOnLastWindowClosed(False)

    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        override = patch.object(paths, "app_dir", return_value=self.root)
        override.start()
        self.addCleanup(override.stop)
        db.init_db()
        # Isolate the synthetic fixtures from the application's default directory.
        for table in ("template_items", "templates", "work_items", "work_categories"):
            db.execute(f"DELETE FROM {table}")

    def _page(self, cls):
        page = cls()
        self.addCleanup(self._dispose, page)
        return page

    def _dispose(self, page):
        if isinstance(page, app.MainWindow):
            page.timer.stop()
            page.context_timer.stop()
            page._layout_timer.stop()
            page.reports_tab._autosave_timer.stop()
        page.close()
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.qt.processEvents()

    def _digest(self):
        return paths._logical_digest(paths.db_path())

    def _category(self, name, parent=None):
        return db.execute("INSERT INTO work_categories(name,parent_id,section,unit) VALUES(?,?,?,?)",
                          (name, parent, SECTION, "шт."))

    def _works(self):
        first = self._category("Учебная категория А")
        second = self._category("Учебная категория Б")
        child = self._category("Учебная подкатегория", first)
        self._category("Учебная вторая подкатегория", second)
        page = self._page(WorksTab)
        page.category_combo.setCurrentIndex(page.category_combo.findData(first))
        page.subcategory_combo.setCurrentIndex(page.subcategory_combo.findData(child))
        return page, first, second, child

    def _work_row(self, page):
        page.add_row()
        row = page.table.rowCount() - 1
        page.table.set_value(row, 3, WORK)
        page.table.set_value(row, 4, SECTION)
        page.table.set_value(row, 6, "12")
        return row

    def _template(self):
        work = db.execute("INSERT INTO work_items(name,category,unit,default_price) VALUES(?,?,?,?)",
                          (WORK, SECTION, "шт.", 3))
        ident = db.execute("INSERT INTO templates(name,category) VALUES(?,?)",
                           ("Учебный шаблон", SECTION))
        page = self._page(TemplatesTab)
        self.assertEqual(page.current_id, ident)
        page.work_combo.setCurrentIndex(page.work_combo.findData(work))
        return page, work

    def _house(self):
        company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        house = db.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                           (company, "Учебный дом", 100))
        page = self._page(HousesTab)
        self.assertEqual(page.current_id, house)
        return page, house

    def test_category_reload_failure_preserves_both_selections(self):
        page, first, _, child = self._works()
        with patch.object(db, "named_rows", side_effect=sqlite3.OperationalError(BUSY)):
            with self.assertRaisesRegex(sqlite3.OperationalError, BUSY):
                page.reload_category_combo()
        self.assertEqual(page.category_combo.currentData(), first)
        self.assertEqual(page.subcategory_combo.currentData(), child)
        self.assertFalse(page.category_combo.signalsBlocked())
        self.assertFalse(page.subcategory_combo.signalsBlocked())

    def test_subcategory_reload_failure_before_parent_reload_is_atomic(self):
        page, first, _, child = self._works()
        with patch.object(page, "_subcategory_records", side_effect=sqlite3.OperationalError(BUSY)):
            with self.assertRaisesRegex(sqlite3.OperationalError, BUSY):
                page.reload_category_combo()
        self.assertEqual(page.category_combo.currentData(), first)
        self.assertEqual(page.subcategory_combo.currentData(), child)

    def test_category_switch_read_failure_rolls_back_selection(self):
        page, first, second, child = self._works()
        with patch.object(page, "_subcategory_records", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.category_combo.setCurrentIndex(page.category_combo.findData(second))
        warning.assert_called_once()
        self.assertEqual(page.category_combo.currentData(), first)
        self.assertEqual(page.subcategory_combo.currentData(), child)
        self.assertTrue(page.add_from_category_button.isEnabled())
        self.assertFalse(page.category_combo.signalsBlocked())

    def test_category_switch_retry_after_read_failure(self):
        page, first, second, _ = self._works()
        with patch.object(page, "_subcategory_records", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning"):
            page.category_combo.setCurrentIndex(page.category_combo.findData(second))
        self.assertEqual(page.category_combo.currentData(), first)
        page.category_combo.setCurrentIndex(page.category_combo.findData(second))
        self.assertEqual(page.category_combo.currentData(), second)
        self.assertIsNone(page.subcategory_combo.currentData())
        self.assertEqual(page.subcategory_combo.count(), 2)

    def test_category_refresh_preserves_outer_signal_block(self):
        page, first, _, child = self._works()
        page.category_combo.blockSignals(True)
        page.subcategory_combo.blockSignals(True)
        page.reload_category_combo()
        self.assertTrue(page.category_combo.signalsBlocked())
        self.assertTrue(page.subcategory_combo.signalsBlocked())
        self.assertEqual(page.category_combo.currentData(), first)
        self.assertEqual(page.subcategory_combo.currentData(), child)

    def test_works_reconcile_ids_without_postcommit_external_read(self):
        page = self._page(WorksTab)
        self._work_row(page)
        with patch.object(db, "named_rows", side_effect=sqlite3.OperationalError(BUSY)):
            page.save(refresh_after=False)
        self.assertFalse(page.has_unsaved_changes())
        ident = int(page.table.value(0, 0))
        self.assertEqual(db.row("SELECT id FROM work_items WHERE name=?", (WORK,))[0], ident)
        page.table.set_value(0, 6, "15")
        page.save(refresh_after=False)
        self.assertEqual(db.row("SELECT COUNT(*) FROM work_items WHERE name=?", (WORK,))[0], 1)
        self.assertEqual(db.row("SELECT default_price FROM work_items WHERE id=?", (ident,))[0], 15)

    def test_works_reconcile_update_and_archive_in_same_snapshot(self):
        page = self._page(WorksTab)
        self._work_row(page)
        page.save()
        ident = int(page.table.value(0, 0))
        page.table.removeRow(0)
        with patch.object(db, "named_rows", side_effect=sqlite3.OperationalError(BUSY)):
            page.save(refresh_after=False)
        self.assertEqual(db.row("SELECT is_active FROM work_items WHERE id=?", (ident,))[0], 0)
        self.assertFalse(page.has_unsaved_changes())
        self.assertEqual(page.table.rowCount(), 0)

    def test_category_invalid_hidden_id_aborts_before_write(self):
        parent = self._category("Учебная категория")
        self._category("Учебная подкатегория", parent)
        page = self._page(CategoriesTab)
        self.assertEqual(page.current_id, parent)
        before = self._digest()
        original = page.sub_table.value(0, 0)
        for value in ("1.5", "invalid", str(2**63)):
            with self.subTest(value=value):
                page.sub_table.set_value(0, 0, value)
                with patch.object(QMessageBox, "warning") as warning:
                    self.assertFalse(page.save(refresh_after=False))
                warning.assert_called_once()
                self.assertEqual(self._digest(), before)
        page.sub_table.set_value(0, 0, original)

    def test_template_reload_failure_preserves_previous_work_choices(self):
        page, work = self._template()
        before = page.work_combo.count()
        with patch.object(db, "named_rows", side_effect=sqlite3.OperationalError(BUSY)):
            with self.assertRaisesRegex(sqlite3.OperationalError, BUSY):
                page.reload_work_combo()
        self.assertEqual(page.work_combo.currentData(), work)
        self.assertEqual(page.work_combo.count(), before)
        self.assertFalse(page.work_combo.signalsBlocked())

    def test_template_section_change_failure_disables_add_button(self):
        page, work = self._template()
        with patch.object(db, "named_rows", side_effect=sqlite3.OperationalError(BUSY)):
            page.category.setCurrentText("Управление")
        self.assertEqual(page.work_combo.currentData(), work)
        self.assertFalse(page.add_item_button.isEnabled())
        self.assertFalse(page.work_combo.signalsBlocked())
        page.category.setCurrentText(SECTION)
        self.assertTrue(page.add_item_button.isEnabled())

    def test_template_reload_respects_existing_signal_block(self):
        page, work = self._template()
        page.work_combo.blockSignals(True)
        page.reload_work_combo()
        self.assertTrue(page.work_combo.signalsBlocked())
        self.assertEqual(page.work_combo.currentData(), work)

    def test_template_validation_read_failure_keeps_pending_edit(self):
        page, _ = self._template()
        page.add_work_to_template()
        page.table.set_value(0, 5, "2")
        before = self._digest()
        with patch.object(db, "row", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertTrue(page.has_unsaved_changes())
        self.assertEqual(self._digest(), before)
        page.save(refresh_after=False)
        self.assertFalse(page.has_unsaved_changes())

    def test_house_component_sum_overflow_is_rejected_without_write(self):
        page, _ = self._house()
        before = self._digest()
        page.residential_area.setText("1e308")
        page.non_residential_area.setText("1e308")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertEqual(self._digest(), before)
        self.assertTrue(page.has_unsaved_changes())

    def test_house_zero_exponent_does_not_expand_huge_text(self):
        page, house = self._house()
        page.residential_area.setText("0e-1000000")
        page.non_residential_area.setText("0")
        self.assertEqual(page.area.text(), "0")
        page.save(refresh_after=False)
        self.assertEqual(db.row("SELECT total_area FROM houses WHERE id=?", (house,))[0], 0)

    def test_house_area_overflow_can_be_corrected_and_saved(self):
        page, house = self._house()
        page.residential_area.setText("1e308")
        page.non_residential_area.setText("1e308")
        page.residential_area.setText("125,5")
        page.non_residential_area.setText("25,25")
        self.assertEqual(float(page.area.text().replace(",", ".")), 150.75)
        page.save(refresh_after=False)
        self.assertEqual(db.row("SELECT total_area FROM houses WHERE id=?", (house,))[0], 150.75)

    def test_house_inverted_management_dates_do_not_save(self):
        page, house = self._house()
        before = self._digest()
        page.start.setText("31.12.2025")
        page.end.setText("01.01.2025")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertEqual(self._digest(), before)
        page.end.setText("31.12.2026")
        page.save(refresh_after=False)
        self.assertEqual(db.row("SELECT management_end FROM houses WHERE id=?", (house,))[0], "2026-12-31")

    def test_backup_archive_still_refreshes_when_assistant_status_read_fails(self):
        backup = paths.make_backup("manual")
        page = self._page(BackupsTab)
        with patch.object(page, "update_assistant_status", side_effect=sqlite3.OperationalError(BUSY)):
            page.refresh()
        self.assertEqual(page.archive_list.count(), 1)
        self.assertEqual(page.archive_list.item(0).data(Qt.UserRole), str(backup))
        self.assertIn(BUSY, page.assistant_summary.text())
        self.assertFalse(page.assistant_sync_button.isEnabled())

    def test_backup_creation_success_is_not_reported_as_failed_on_list_error(self):
        page = self._page(BackupsTab)
        with patch.object(page, "refresh", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.backup_now()
        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[1], "Копия создана")
        copies = list((paths.data_dir() / "backups").glob("reporting_728_manual_*.db"))
        self.assertEqual(len(copies), 1)
        self.assertEqual(backup_restore.verify_backup(copies[0])["schema_version"],
                         int(db.row("SELECT value FROM app_meta WHERE key='schema_version'")[0]))

    def test_pending_restore_blocks_external_file_picker(self):
        backup_restore.stage_restore(paths.make_backup("manual"))
        page = self._page(BackupsTab)
        self.assertFalse(page.external_button.isEnabled())
        with patch.object(QFileDialog, "getOpenFileName") as picker:
            page.choose_external()
        picker.assert_not_called()

    def test_cancel_restore_confirmation_cannot_cancel_replacement_request(self):
        first = paths.make_backup("manual")
        backup_restore.stage_restore(first)
        db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        second = paths.make_backup("manual")
        page = self._page(BackupsTab)
        before = self._digest()
        replacement = {}

        def confirm(*_args):
            backup_restore.cancel_restore()
            replacement.update(backup_restore.stage_restore(second))
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=confirm), \
             patch.object(QMessageBox, "warning") as warning:
            page.cancel_pending()
        warning.assert_called_once()
        self.assertEqual(backup_restore.pending_restore(), replacement)
        self.assertEqual(self._digest(), before)

    def test_cancel_restore_when_request_already_disappeared_skips_confirmation(self):
        backup_restore.stage_restore(paths.make_backup("manual"))
        page = self._page(BackupsTab)
        backup_restore.cancel_restore()
        with patch.object(QMessageBox, "question") as confirm:
            page.cancel_pending()
        confirm.assert_not_called()
        self.assertFalse(page.cancel_button.isEnabled())

    def test_cancel_restore_confirmation_no_preserves_request(self):
        expected = backup_restore.stage_restore(paths.make_backup("manual"))
        page = self._page(BackupsTab)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            page.cancel_pending()
        self.assertEqual(backup_restore.pending_restore(), expected)

    def test_cancel_restore_confirmation_yes_removes_only_request(self):
        backup = paths.make_backup("manual")
        backup_restore.stage_restore(backup)
        page = self._page(BackupsTab)
        before = self._digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.cancel_pending()
        self.assertIsNone(backup_restore.pending_restore())
        self.assertTrue(backup.is_file())
        self.assertEqual(self._digest(), before)

    def test_multi_cell_copy_with_embedded_line_break_keeps_clipboard(self):
        table = self._page(lambda: ui_editors.CopyPasteTable(2, 2))
        table.set_value(0, 0, "Учебная\nстрока")
        table.set_value(0, 1, "Учебное значение")
        table.setRangeSelected(QTableWidgetSelectionRange(0, 0, 0, 1), True)
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        clipboard.setText("Учебное исходное значение")
        with patch.object(QMessageBox, "warning") as warning:
            table.copy_selection()
        warning.assert_called_once()
        self.assertEqual(clipboard.text(), "Учебное исходное значение")

    def test_paste_reservation_exception_rolls_back_appended_rows(self):
        table = self._page(lambda: ui_editors.CopyPasteTable(1, 2))
        table.allow_paste_append = True
        table.set_value(0, 0, WORK)
        table.setCurrentCell(0, 0)
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        clipboard.setText("A\nB\nC")

        def add_row():
            table.insertRow(table.rowCount())
            if table.rowCount() == 3:
                raise sqlite3.OperationalError(BUSY)

        table.context_add_handler = add_row
        with patch.object(QMessageBox, "warning") as warning:
            table.paste_selection()
        warning.assert_called_once()
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.value(0, 0), WORK)

    def test_context_read_errors_do_not_escape_main_window_timer(self):
        window = self._page(app.MainWindow)
        for exception in (OSError(BUSY), ValueError(BUSY)):
            with self.subTest(exception=exception), \
                 patch.object(window, "_refresh_sidebar_company", side_effect=exception):
                window.refresh_context()
                self.assertIn("недоступен", window.page_header.context.text())
        window.refresh_context()
        self.assertNotIn("недоступен", window.page_header.context.text())

    def test_auto_backup_saves_without_unnecessary_editor_reload(self):
        window = self._page(app.MainWindow)
        window.navigate(3)
        self.assertIs(window.tabs.currentWidget(), window.works_tab)
        with patch.object(window.works_tab, "save", return_value=True) as save, \
             patch.object(app, "make_backup", return_value=None) as backup:
            window.auto_backup()
        save.assert_called_once_with(refresh_after=False)
        backup.assert_called_once_with("auto")

    def test_startup_assistant_status_failure_does_not_block_application(self):
        qt = Mock()
        qt.exec.return_value = 7
        window = Mock()
        window.backups_tab.update_assistant_status.side_effect = sqlite3.OperationalError(BUSY)
        with patch.object(app, "MainWindow", return_value=window), \
             patch.object(app, "apply_pending_restore", return_value=None), \
             patch.object(app.assistant_source, "configured_source_path", return_value=self.root / "missing.db"):
            self.assertEqual(app._run_locked(qt), 7)
        window.backups_tab._show_sync_status.assert_called_once()
        qt.exec.assert_called_once()


if __name__ == "__main__":
    unittest.main()

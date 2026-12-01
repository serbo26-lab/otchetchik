"""UI fault injection: selections, modal confirmations and committed data."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import Qt, QCoreApplication, QEvent
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QMessageBox

from src.uk728 import db, paths, assistant_source, ui_editors
from src.uk728.app import MainWindow
from src.uk728.backups_ui import BackupsTab
from src.uk728.mass_apply_ui import MassApplyTab
from test_v1614_assistant_source import source_fixture


BUSY = "synthetic database busy"
SQL = "SELECT id,name FROM companies"
COMPANY = "Учебная УО"
HOUSE = "Учебный дом"


class SharedUIAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])
        cls.qt.setQuitOnLastWindowClosed(False)

    def _combo(self, *, placeholder=True):
        combo = ui_editors.ClickComboBox()
        self.addCleanup(combo.close)
        if placeholder:
            combo.addItem("Выберите запись", None)
        combo.addItem("Учебная запись", 1)
        combo.addItem("Учебная запись", 2)
        combo.setCurrentIndex(combo.findData(2))
        return combo

    def _table(self):
        table = ui_editors.CopyPasteTable(2, 2)
        self.addCleanup(table.close)
        for row in range(2):
            for col in range(2):
                table.set_value(row, col, f"{row}:{col}")
        table.selectRow(0)
        return table

    def test_combo_restores_exact_id_not_duplicate_label(self):
        combo = self._combo()
        ui_editors.restore_combo_selection(combo, 1, "Учебная запись")
        self.assertEqual(combo.currentData(), 1)

    def test_deleted_selection_uses_placeholder_instead_of_namesake(self):
        combo = self._combo()
        combo.removeItem(combo.findData(2))
        ui_editors.restore_combo_selection(combo, 2, "Учебная запись")
        self.assertIsNone(combo.currentData())
        self.assertEqual(combo.currentIndex(), 0)

    def test_deleted_selection_without_placeholder_remains_unselected(self):
        combo = self._combo(placeholder=False)
        combo.removeItem(combo.findData(2))
        ui_editors.restore_combo_selection(combo, 2, "Учебная запись")
        self.assertEqual(combo.currentIndex(), -1)

    def test_text_only_selection_remains_supported(self):
        combo = self._combo()
        ui_editors.restore_combo_selection(combo, None, "Учебная запись")
        self.assertEqual(combo.currentData(), 1)

    def test_combo_database_failure_keeps_previous_items_and_selection(self):
        combo = self._combo()
        with patch.object(db, "rows", side_effect=sqlite3.OperationalError(BUSY)):
            with self.assertRaisesRegex(sqlite3.OperationalError, BUSY):
                ui_editors.fill_combo(combo, SQL)
        self.assertEqual(combo.currentData(), 2)
        self.assertEqual(combo.count(), 3)
        self.assertFalse(combo.signalsBlocked())

    def test_combo_bad_row_shape_does_not_clear_existing_choices(self):
        combo = self._combo()
        with patch.object(db, "rows", return_value=[{"name": "Учебная запись"}]):
            with self.assertRaises(KeyError):
                ui_editors.fill_combo(combo, SQL)
        self.assertEqual(combo.count(), 3)
        self.assertEqual(combo.currentData(), 2)

    def test_combo_refresh_preserves_outer_signal_block(self):
        combo = self._combo()
        combo.blockSignals(True)
        with patch.object(db, "rows", return_value=[{"id": 2, "name": "Учебное изменение"}]):
            ui_editors.fill_combo(combo, SQL, empty="Выберите запись")
        self.assertTrue(combo.signalsBlocked())
        self.assertEqual(combo.currentData(), 2)
        self.assertEqual(combo.currentText(), "Учебное изменение")

    def test_combo_refresh_without_preserve_selects_first_new_choice(self):
        combo = self._combo()
        with patch.object(db, "rows", return_value=[{"id": 3, "name": "Учебное изменение"}]):
            ui_editors.fill_combo(combo, SQL, preserve=False)
        self.assertEqual(combo.currentData(), 3)

    def test_disabled_table_cannot_be_modified_by_clipboard(self):
        table = self._table()
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        clipboard.setText("Учебное изменение")
        table.setEnabled(False)
        table.paste_selection()
        self.assertEqual(table.value(0, 0), "0:0")

    def test_disabled_or_fixed_table_cannot_delete_rows(self):
        table = self._table()
        table.allow_context_delete = False
        self.assertFalse(table.delete_selected_rows(confirmed=True))
        table.allow_context_delete = True
        table.setEnabled(False)
        self.assertFalse(table.delete_selected_rows(confirmed=True))
        self.assertEqual(table.rowCount(), 2)

    def test_delete_confirmation_does_not_act_on_changed_selection(self):
        table = self._table()

        def confirm(*_args):
            table.clearSelection()
            table.selectRow(1)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=confirm), \
             patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(table.delete_selected_rows())
        warning.assert_called_once()
        self.assertEqual(table.rowCount(), 2)

    def test_delete_confirmation_does_not_act_on_changed_row(self):
        table = self._table()

        def confirm(*_args):
            table.item(0, 0).setText("Учебное изменение")
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=confirm), \
             patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(table.delete_selected_rows())
        warning.assert_called_once()
        self.assertEqual(table.value(0, 0), "Учебное изменение")
        self.assertEqual(table.rowCount(), 2)

    def test_delete_confirmation_preserves_unselected_rows(self):
        table = self._table()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(table.delete_selected_rows())
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.value(0, 0), "1:0")

    def test_delete_confirmation_cancel_keeps_all_rows(self):
        table = self._table()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            self.assertFalse(table.delete_selected_rows())
        self.assertEqual(table.rowCount(), 2)

    def test_numeric_editor_rejects_nonzero_underflow(self):
        for value in ("1e-400", "-1e-400", "1e-1000000"):
            with self.subTest(value=value):
                self.assertIn("малое", ui_editors.numeric_error(value, "Учебное число"))
        for value in ("0", "1e-300", "1 200,50"):
            self.assertIsNone(ui_editors.numeric_error(value, "Учебное число"))


class PageFaultAcceptanceTests(unittest.TestCase):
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
        self.company = db.execute("INSERT INTO companies(name) VALUES(?)", (COMPANY,))
        self.house = db.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                                (self.company, HOUSE, 100))
        self.report = db.create_report(self.company, self.house, 2025)

    def _window(self):
        window = MainWindow()
        self.addCleanup(self._dispose, window)
        return window

    def _dispose(self, window):
        window.timer.stop()
        window.context_timer.stop()
        window._layout_timer.stop()
        window.reports_tab._autosave_timer.stop()
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.qt.processEvents()

    def _reports(self):
        page = self._window().reports_tab
        page.company_filter.setCurrentIndex(page.company_filter.findData(self.company))
        page.house_filter.setCurrentIndex(page.house_filter.findData(self.house))
        page.year_filter.setValue(2025)
        self.assertEqual(page.current_id, self.report)
        return page

    def test_report_year_filter_read_failure_restores_previous_context(self):
        page = self._reports()
        previous = page._current_report_filters()
        with patch.object(db, "named_rows", side_effect=sqlite3.OperationalError(BUSY)):
            page.year_filter.setValue(2026)
        self.assertEqual(page._current_report_filters(), previous)
        self.assertEqual(page.current_id, self.report)
        self.assertEqual(page.list.currentItem().data(Qt.UserRole), self.report)
        self.assertFalse(page.list.signalsBlocked())

    def test_report_house_query_failure_preserves_old_list(self):
        page = self._reports()
        old_items = [page.house_filter.itemData(i) for i in range(page.house_filter.count())]
        with patch.object(db, "rows", side_effect=sqlite3.OperationalError(BUSY)):
            with self.assertRaisesRegex(sqlite3.OperationalError, BUSY):
                page.reload_houses_filter(refresh=False)
        self.assertEqual([page.house_filter.itemData(i) for i in range(page.house_filter.count())], old_items)
        self.assertEqual(page.house_filter.currentData(), self.house)
        self.assertFalse(page.house_filter.signalsBlocked())

    def test_report_template_read_failure_preserves_existing_choices(self):
        page = self._reports()
        combo = page.content_template_combo
        before = [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]
        with patch.object(db, "named_rows", side_effect=sqlite3.OperationalError(BUSY)):
            with self.assertRaisesRegex(sqlite3.OperationalError, BUSY):
                page._fill_template_combo(combo, "Содержание")
        self.assertEqual([(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())], before)
        self.assertFalse(combo.signalsBlocked())

    def test_report_list_read_failure_does_not_unbind_existing_editor(self):
        page = self._reports()
        with patch.object(db, "named_rows", side_effect=sqlite3.OperationalError(BUSY)):
            with self.assertRaisesRegex(sqlite3.OperationalError, BUSY):
                page.refresh()
        self.assertEqual(page.current_id, self.report)
        self.assertTrue(page.report_tabs.isEnabled())
        self.assertFalse(page.list.signalsBlocked())

    def test_report_delete_modal_cannot_delete_newly_selected_rows(self):
        page = self._reports()
        for name in ("Учебная первая", "Учебная вторая"):
            page.add_content_row({"name": name})
        page.flush_autosave()
        table = page.content_table
        table.selectRow(0)
        before = db.load_report_bundle(self.report)

        def confirm(*_args):
            table.clearSelection()
            table.selectRow(1)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=confirm):
            page._delete_selected_report_rows(table)
        page.flush_autosave()
        self.assertEqual(table.rowCount(), 2)
        self.assertEqual(db.load_report_bundle(self.report), before)

    def test_mass_target_refresh_failure_retains_checks(self):
        page = MassApplyTab()
        self.addCleanup(page.close)
        page.company.setCurrentIndex(page.company.findData(self.company))
        page.house_list.item(0).setCheckState(Qt.Checked)
        with patch.object(db, "named_rows", side_effect=sqlite3.OperationalError(BUSY)):
            with self.assertRaisesRegex(sqlite3.OperationalError, BUSY):
                page._load_target_houses()
        self.assertEqual(page.selected_house_ids(), [self.house])
        self.assertFalse(page.house_list.signalsBlocked())

    def test_mass_company_change_failure_restores_previous_company(self):
        other = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная другая УО",))
        page = MassApplyTab()
        self.addCleanup(page.close)
        page.company.setCurrentIndex(page.company.findData(self.company))
        page.house_list.item(0).setCheckState(Qt.Checked)
        with patch.object(db, "named_rows", side_effect=sqlite3.OperationalError(BUSY)):
            page.company.setCurrentIndex(page.company.findData(other))
        self.assertEqual(page.company.currentData(), self.company)
        self.assertEqual(page.selected_house_ids(), [self.house])
        self.assertFalse(page.apply_button.isEnabled())
        self.assertIn(BUSY, page.status_label.text())

    def test_sync_committed_even_if_interface_reload_fails(self):
        window = self._window()
        page = window.backups_tab
        source = self.root / "synthetic.db"
        source_fixture(source)
        with patch.object(window, "reload_after_assistant_sync", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page._apply_assistant_sync(source, remember=True)
        warning.assert_called_once()
        self.assertIn("Данные сохранены", warning.call_args.args[1])
        self.assertIn("Синхронизация сохранена", page.assistant_summary.text())
        self.assertIsNotNone(db.row("SELECT id FROM companies WHERE assistant_source_id='org-001'"))

    def test_sync_status_read_failure_disables_retry_until_refresh(self):
        page = BackupsTab()
        self.addCleanup(page.close)
        with patch.object(page, "update_assistant_status", side_effect=sqlite3.OperationalError(BUSY)):
            page._show_sync_status("Учебное сообщение")
        self.assertFalse(page.assistant_sync_button.isEnabled())
        self.assertIn(BUSY, page.assistant_summary.text())

    def test_failed_sync_with_failed_status_refresh_has_no_unhandled_exception(self):
        page = BackupsTab()
        self.addCleanup(page.close)
        before = paths._logical_digest(paths.db_path())
        with patch.object(assistant_source, "synchronize", side_effect=OSError("synthetic source failure")), \
             patch.object(page, "update_assistant_status", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page._apply_assistant_sync()
        warning.assert_called_once()
        self.assertFalse(page.assistant_sync_button.isEnabled())
        self.assertEqual(paths._logical_digest(paths.db_path()), before)


if __name__ == "__main__":
    unittest.main()

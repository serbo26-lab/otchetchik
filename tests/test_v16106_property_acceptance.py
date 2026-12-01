"""Fault injection for property and template editors. Synthetic data only."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QListWidgetItem, QMessageBox

from src.uk728 import db, paths, property_ui
from src.uk728.property_ui import CompaniesTab, HousesTab
from src.uk728.templates_ui import TemplatesTab


BUSY = "synthetic read failure"
NOTES = "Учебное несохраненное примечание"


class PropertyEditorAuditTests(unittest.TestCase):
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
        self.company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная А",))
        self.other_company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная Б",))

    def _page(self, cls):
        page = cls()
        self.addCleanup(page.close)
        return page

    def _select(self, page, ident):
        for index in range(page.list.count()):
            if page.list.item(index).data(Qt.UserRole) == ident:
                page.list.setCurrentRow(index)
                self.assertEqual(page.current_id, ident)
                return
        self.fail(f"Missing synthetic record {ident}")

    def _houses(self):
        first = db.execute("INSERT INTO houses(company_id,address) VALUES(?,?)",
                           (self.company, "Учебный А"))
        second = db.execute("INSERT INTO houses(company_id,address) VALUES(?,?)",
                            (self.company, "Учебный Б"))
        page = self._page(HousesTab)
        page.company_filter.setCurrentIndex(page.company_filter.findData(self.company))
        self._select(page, first)
        return page, first, second

    def _companies(self):
        page = self._page(CompaniesTab)
        self._select(page, self.company)
        return page, self.company, self.other_company

    def _digest(self):
        return paths._logical_digest(paths.db_path())

    def _changed_selection_at_confirmation(self, page, first, second, delete):
        before = self._digest()

        def confirm(*_args):
            self._select(page, second)
            page.notes.setPlainText(NOTES)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=confirm), \
             patch.object(QMessageBox, "warning") as warning, \
             patch.object(property_ui, "make_backup") as backup:
            delete()
        warning.assert_called_once()
        backup.assert_not_called()
        self.assertEqual(page.current_id, second)
        self.assertEqual(page.notes.toPlainText(), NOTES)
        self.assertTrue(page.has_unsaved_changes())
        self.assertEqual(self._digest(), before)
        self.assertNotEqual(first, second)

    def test_company_confirmation_cannot_delete_previously_selected_record(self):
        page, first, second = self._companies()
        self._changed_selection_at_confirmation(page, first, second, page.delete_company)

    def test_house_confirmation_cannot_delete_previously_selected_record(self):
        page, first, second = self._houses()
        self._changed_selection_at_confirmation(page, first, second, page.delete_house)

    def _changed_selection_during_backup(self, page, second, delete):
        before = self._digest()

        def backup(_reason):
            self._select(page, second)
            page.notes.setPlainText(NOTES)
            return self.root / "synthetic-backup.db"

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(QMessageBox, "warning") as warning, \
             patch.object(property_ui, "make_backup", side_effect=backup):
            delete()
        warning.assert_called_once()
        self.assertEqual(page.current_id, second)
        self.assertEqual(page.notes.toPlainText(), NOTES)
        self.assertEqual(self._digest(), before)

    def test_company_selection_change_during_backup_aborts_delete(self):
        page, _, second = self._companies()
        self._changed_selection_during_backup(page, second, page.delete_company)

    def test_house_selection_change_during_backup_aborts_delete(self):
        page, _, second = self._houses()
        self._changed_selection_during_backup(page, second, page.delete_house)

    def test_house_filter_failure_keeps_previous_house_and_selection(self):
        page, first, _ = self._houses()
        before = self._digest()
        with patch.object(db, "rows", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.company_filter.setCurrentIndex(page.company_filter.findData(self.other_company))
        warning.assert_called_once()
        self.assertEqual(page.company_filter.currentData(), self.company)
        self.assertEqual(page.current_id, first)
        self.assertEqual(page.list.currentItem().data(Qt.UserRole), first)
        self.assertEqual(page.address.toPlainText(), "Учебный А")
        self.assertFalse(page.company_filter.signalsBlocked())
        self.assertEqual(self._digest(), before)

    def test_house_filter_failure_after_successful_save_keeps_saved_edit(self):
        page, first, _ = self._houses()
        page.notes.setPlainText(NOTES)
        original = db.rows

        def rows(sql, params=()):
            if sql.startswith("SELECT * FROM houses WHERE company_id="):
                raise sqlite3.OperationalError(BUSY)
            return original(sql, params)

        with patch.object(db, "rows", side_effect=rows), patch.object(QMessageBox, "warning"):
            page.company_filter.setCurrentIndex(page.company_filter.findData(self.other_company))
        self.assertEqual(page.current_id, first)
        self.assertEqual(page.notes.toPlainText(), NOTES)
        self.assertFalse(page.has_unsaved_changes())
        self.assertEqual(db.row("SELECT notes FROM houses WHERE id=?", (first,))[0], NOTES)

    def test_house_filter_can_retry_after_read_failure(self):
        page, _, _ = self._houses()
        third = db.execute("INSERT INTO houses(company_id,address) VALUES(?,?)",
                           (self.other_company, "Учебный В"))
        target = page.company_filter.findData(self.other_company)
        with patch.object(db, "rows", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning"):
            page.company_filter.setCurrentIndex(target)
        page.company_filter.setCurrentIndex(target)
        self.assertEqual(page.current_id, third)
        self.assertEqual(page.company_filter.currentData(), self.other_company)
        self.assertEqual(page.list.count(), 1)

    def test_list_formatting_failure_does_not_clear_company_selection(self):
        page, first, _ = self._companies()
        before = page.list.currentItem().text()
        records = [{"id": first}, {"id": self.other_company}]

        def make_item(record):
            if record["id"] == self.other_company:
                raise ValueError(BUSY)
            return QListWidgetItem("Учебная замена")

        with self.assertRaisesRegex(ValueError, BUSY):
            page._replace_record_list(records, make_item)
        self.assertEqual(page.list.count(), 2)
        self.assertEqual(page.list.currentItem().text(), before)
        self.assertEqual(page.current_id, first)
        self.assertFalse(page.list.signalsBlocked())

    def test_successful_company_delete_keeps_other_company(self):
        page, first, second = self._companies()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.delete_company()
        self.assertIsNone(db.row("SELECT id FROM companies WHERE id=?", (first,)))
        self.assertIsNotNone(db.row("SELECT id FROM companies WHERE id=?", (second,)))
        self.assertEqual(page.list.count(), 1)

    def test_successful_house_delete_keeps_other_house(self):
        page, first, second = self._houses()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.delete_house()
        self.assertIsNone(db.row("SELECT id FROM houses WHERE id=?", (first,)))
        self.assertIsNotNone(db.row("SELECT id FROM houses WHERE id=?", (second,)))
        self.assertEqual(page.list.count(), 1)

    def test_house_delete_is_cancelled_when_backup_unavailable(self):
        page, first, _ = self._houses()
        before = self._digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(QMessageBox, "warning") as warning, \
             patch.object(property_ui, "make_backup", return_value=None):
            page.delete_house()
        warning.assert_called_once()
        self.assertEqual(page.current_id, first)
        self.assertEqual(self._digest(), before)

    def test_company_delete_is_cancelled_when_backup_unavailable(self):
        page, first, _ = self._companies()
        before = self._digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(QMessageBox, "warning") as warning, \
             patch.object(property_ui, "make_backup", return_value=None):
            page.delete_company()
        warning.assert_called_once()
        self.assertEqual(page.current_id, first)
        self.assertEqual(self._digest(), before)

    def _template(self):
        ident = db.execute("INSERT INTO templates(name,category) VALUES(?,?)",
                           ("Учебный шаблон", "Содержание"))
        work = db.execute("INSERT INTO work_items(name,category,unit) VALUES(?,?,?)",
                          ("Учебная работа", "Содержание", "шт."))
        page = self._page(TemplatesTab)
        self._select(page, ident)
        page.work_combo.setCurrentIndex(page.work_combo.findData(work))
        page.add_work_to_template()
        page.table.set_value(0, 5, "2")
        page.save(refresh_after=False)
        self.assertEqual(page.table.rowCount(), 1)
        return page

    def test_template_bad_row_identity_is_reported_before_any_write(self):
        page = self._template()
        original = page.table.value(0, 0)
        before = self._digest()
        for value in ("1.5", "invalid", str(2**63)):
            with self.subTest(value=value):
                page.table.set_value(0, 0, value)
                with patch.object(QMessageBox, "warning") as warning:
                    self.assertFalse(page.save(refresh_after=False))
                warning.assert_called_once()
                self.assertEqual(self._digest(), before)
        page.table.set_value(0, 0, original)

    def test_template_bad_work_identity_is_reported_before_any_write(self):
        page = self._template()
        original = page.table.value(0, 1)
        before = self._digest()
        for value in ("1.5", "invalid", str(2**63)):
            with self.subTest(value=value):
                page.table.set_value(0, 1, value)
                with patch.object(QMessageBox, "warning") as warning:
                    self.assertFalse(page.save(refresh_after=False))
                warning.assert_called_once()
                self.assertEqual(self._digest(), before)
        page.table.set_value(0, 1, original)

    def test_template_valid_edit_saves_after_invalid_reference_is_corrected(self):
        page = self._template()
        original = page.table.value(0, 1)
        page.table.set_value(0, 1, "invalid")
        with patch.object(QMessageBox, "warning"):
            self.assertFalse(page.save(refresh_after=False))
        page.table.set_value(0, 1, original)
        page.table.set_value(0, 5, "4")
        page.save(refresh_after=False)
        self.assertFalse(page.has_unsaved_changes())
        self.assertEqual(db.row("SELECT plan_qty FROM template_items WHERE template_id=?",
                                (page.current_id,))[0], 4)


if __name__ == "__main__":
    unittest.main()

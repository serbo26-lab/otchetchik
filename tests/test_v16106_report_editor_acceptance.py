"""Whole-report editor acceptance: saves, modal races and error paths."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import Qt, QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from src.uk728 import db, paths, reports_ui, template_storage
from src.uk728.reports_ui import ReportsTab, AddFromReferenceDialog, CreateReportDialog
from src.uk728.ui_editors import SECTION_CONTENT, SECTION_REPAIR, SECTION_MANAGEMENT


BUSY = "synthetic database busy"
WORK = "Учебная работа"
NOTES = "Учебное примечание"
SECTION_KEYS = {SECTION_CONTENT: "content", SECTION_REPAIR: "repair",
                SECTION_MANAGEMENT: "management"}


class ReportEditorAcceptanceTests(unittest.TestCase):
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
        self.company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        self.house = db.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                                (self.company, "Учебный дом", 100))
        self.report = db.create_report(self.company, self.house, 2025)
        self.page = ReportsTab()
        self.addCleanup(self._dispose)
        self.page.company_filter.setCurrentIndex(self.page.company_filter.findData(self.company))
        self.page.house_filter.setCurrentIndex(self.page.house_filter.findData(self.house))
        self.page.year_filter.setValue(2025)
        self.assertEqual(self.page.current_id, self.report)

    def _dispose(self):
        self.page._autosave_timer.stop()
        self.page.close()
        self.page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.qt.processEvents()

    def _bundle(self):
        return db.load_report_bundle(self.report)

    def _second_report(self):
        second = db.create_report(self.company, self.house, 2025,
                                  "2025-07-01", "2025-12-31", True)
        self.page.refresh()
        return second

    def _select(self, rid):
        for index in range(self.page.list.count()):
            if self.page.list.item(index).data(Qt.UserRole) == rid:
                self.page.list.setCurrentRow(index)
                self.assertEqual(self.page.current_id, rid)
                return
        self.fail("Missing synthetic report")

    def _work(self, section=SECTION_CONTENT, name=WORK):
        return db.execute("INSERT INTO work_items(name,category,unit,default_price) VALUES(?,?,?,?)",
                          (name + " " + section, section, "шт.", 3))

    def _template(self, section=SECTION_CONTENT, name=WORK, work=None):
        tid = db.execute("INSERT INTO templates(name,category) VALUES(?,?)",
                         ("Учебный шаблон " + section, section))
        db.execute("INSERT INTO template_items(template_id,work_item_id,name,unit,unit_price,plan_qty) "
                   "VALUES(?,?,?,?,?,?)", (tid, work, name, "шт.", 3, 2))
        self.page.reload_template_combo()
        combo = {SECTION_CONTENT: self.page.content_template_combo,
                 SECTION_REPAIR: self.page.repair_template_combo,
                 SECTION_MANAGEMENT: self.page.management_template_combo}[section]
        combo.setCurrentIndex(combo.findData(tid))
        return tid, combo

    def _apply(self, section, combo):
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.page.apply_template(section, combo)

    def test_inserted_row_identity_keeps_provenance_metadata_in_all_sections(self):
        for section, key in SECTION_KEYS.items():
            with self.subTest(section=section):
                _, combo = self._template(section, work=self._work(section))
                self._apply(section, combo)
                table = self.page._template_target_table(section)
                item = table.item(0, 0)
                metadata = item.data(Qt.UserRole)
                self.assertEqual(metadata["source"], reports_ui.TEMPLATE_SOURCE)
                self.assertEqual(metadata["is_manual"], 0)
                self.page.flush_autosave()
                self.assertIs(table.item(0, 0), item)
                self.assertEqual(item.data(Qt.UserRole), metadata)
                row = self._bundle()[key][0]
                self.assertEqual(int(item.text()), row["id"])
                self.assertEqual(row["source"], metadata["source"])
                self.assertEqual(row["is_manual"], 0)

    def test_template_metadata_survives_repeated_saves_and_manual_edit(self):
        _, combo = self._template()
        self._apply(SECTION_CONTENT, combo)
        self.page.flush_autosave()
        first = self._bundle()["content"][0]
        self.page.notes.setPlainText(NOTES)
        self.page.flush_autosave()
        self.assertEqual(self._bundle()["content"][0], first)
        self.page.content_table.set_value(0, 2, "Учебная измененная работа")
        self.page.flush_autosave()
        changed = self._bundle()["content"][0]
        self.assertEqual(changed["id"], first["id"])
        self.assertEqual(changed["source"], first["source"])
        self.assertEqual(changed["is_manual"], 1)

    def test_finance_swapped_payer_labels_cannot_transfer_amounts(self):
        table = self.page.finance_table
        table.set_value(0, 3, "100")
        table.set_value(1, 3, "20")
        self.page.flush_autosave()
        before = self._bundle()
        first, second = table.value(0, 1), table.value(1, 1)
        table.set_value(0, 1, second)
        table.set_value(1, 1, first)
        self.page.notes.setPlainText(NOTES)
        with self.assertRaisesRegex(ValueError, "идентификатор плательщика"):
            self.page.flush_autosave()
        self.assertEqual(self._bundle(), before)
        self.assertTrue(self.page._dirty_report)
        table.set_value(0, 1, first)
        table.set_value(1, 1, second)
        self.page.flush_autosave()
        self.assertEqual(self._bundle()["financials"], before["financials"])
        self.assertEqual(self._bundle()["report"]["notes"], NOTES)

    def test_finance_swapped_hidden_ids_do_not_rebind_rows(self):
        table = self.page.finance_table
        before = self._bundle()
        first, second = table.value(0, 0), table.value(1, 0)
        table.set_value(0, 0, second)
        table.set_value(1, 0, first)
        with self.assertRaisesRegex(ValueError, "идентификатор плательщика"):
            self.page.flush_autosave()
        self.assertEqual(self._bundle(), before)

    def test_finance_invalid_hidden_id_rolls_back_pending_section_changes(self):
        self.page.add_content_row({"name": WORK})
        before = self._bundle()
        self.page.finance_table.set_value(0, 0, "invalid")
        with self.assertRaises(ValueError):
            self.page.flush_autosave()
        self.assertEqual(self._bundle(), before)
        self.assertEqual(self.page.content_table.value(0, 0), "")
        self.assertTrue(self.page._dirty_report)

    def test_report_section_invalid_ids_never_rebind_rows(self):
        page = self.page
        for section in SECTION_KEYS:
            page.add_blank_report_row(section)
            page._template_target_table(section).set_value(0, 2, WORK)
        page.flush_autosave()
        before = self._bundle()
        for section in SECTION_KEYS:
            table = page._template_target_table(section)
            for column in (0, 1):
                old = table.value(0, column)
                for value in ("1.5", str(2**63), "invalid"):
                    with self.subTest(section=section, column=column, value=value):
                        table.set_value(0, column, value)
                        with self.assertRaises(ValueError):
                            page.flush_autosave()
                        self.assertEqual(self._bundle(), before)
                table.set_value(0, column, old)
        page.flush_autosave()

    def test_template_content_change_during_confirmation_cancels_whole_application(self):
        tid, combo = self._template()
        def change(*_args):
            db.execute("UPDATE template_items SET plan_qty=9 WHERE template_id=?", (tid,))
            return QMessageBox.Yes
        with patch.object(QMessageBox, "question", side_effect=change), \
             patch.object(QMessageBox, "warning") as warning:
            self.page.apply_template(SECTION_CONTENT, combo)
        warning.assert_called_once()
        self.assertEqual(self.page.content_table.rowCount(), 0)
        self.assertFalse(self.page._dirty_report)
        self._apply(SECTION_CONTENT, combo)
        self.assertEqual(float(self.page.content_table.value(0, 5)), 9)

    def test_template_deleted_during_confirmation_cancels_application(self):
        tid, combo = self._template()
        def change(*_args):
            db.execute("DELETE FROM templates WHERE id=?", (tid,))
            return QMessageBox.Yes
        with patch.object(QMessageBox, "question", side_effect=change), \
             patch.object(QMessageBox, "warning") as warning:
            self.page.apply_template(SECTION_CONTENT, combo)
        warning.assert_called_once()
        self.assertEqual(combo.findData(tid), -1)
        self.assertEqual(self.page.content_table.rowCount(), 0)

    def test_template_switch_report_during_confirmation_never_adds_rows(self):
        second = self._second_report()
        _, combo = self._template()
        def change(*_args):
            self._select(second)
            return QMessageBox.Yes
        with patch.object(QMessageBox, "question", side_effect=change):
            self.page.apply_template(SECTION_CONTENT, combo)
        self.assertEqual(self.page.current_id, second)
        self.assertEqual(self.page.content_table.rowCount(), 0)
        self.assertFalse(self.page._dirty_report)

    def test_template_confirmation_cancel_never_adds_rows(self):
        _, combo = self._template()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            self.page.apply_template(SECTION_CONTENT, combo)
        self.assertEqual(self.page.content_table.rowCount(), 0)

    def test_template_read_failure_before_confirmation_is_reported(self):
        _, combo = self._template()
        with patch.object(self.page, "_template_snapshot", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "question") as confirm, \
             patch.object(QMessageBox, "warning") as warning:
            self.page.apply_template(SECTION_CONTENT, combo)
        warning.assert_called_once()
        confirm.assert_not_called()
        self.assertEqual(self.page.content_table.rowCount(), 0)

    def test_template_read_failure_after_confirmation_is_reported(self):
        tid, combo = self._template()
        snapshot = self.page._template_snapshot(tid)
        with patch.object(self.page, "_template_snapshot",
                          side_effect=[snapshot, sqlite3.OperationalError(BUSY)]), \
             patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(QMessageBox, "warning") as warning:
            self.page.apply_template(SECTION_CONTENT, combo)
        warning.assert_called_once()
        self.assertEqual(self.page.content_table.rowCount(), 0)

    def test_unnamed_template_row_aborts_before_any_append(self):
        tid, combo = self._template()
        db.execute("INSERT INTO template_items(template_id,name,unit_price,plan_qty,position) VALUES(?,?,?,?,?)",
                   (tid, "", 2, 1, 2))
        with patch.object(QMessageBox, "warning") as warning:
            self._apply(SECTION_CONTENT, combo)
        warning.assert_called_once()
        self.assertEqual(self.page.content_table.rowCount(), 0)
        self.assertFalse(self.page._dirty_report)

    def test_template_wrong_section_item_is_skipped(self):
        tid, combo = self._template()
        work = self._work(SECTION_REPAIR)
        db.execute("INSERT INTO template_items(template_id,work_item_id,name,unit_price,plan_qty) VALUES(?,?,?,?,?)",
                   (tid, work, "Учебная другая работа", 2, 1))
        self._apply(SECTION_CONTENT, combo)
        self.assertEqual(self.page.content_table.rowCount(), 1)
        self.assertEqual(self.page.content_table.value(0, 2), WORK)

    def test_template_underflow_aborts_before_any_append(self):
        tid, combo = self._template()
        db.execute("INSERT INTO template_items(template_id,name,unit_price,plan_qty,position) VALUES(?,?,?,?,?)",
                   (tid, "Учебная малая работа", 1e-200, 1e-200, 2))
        with patch.object(QMessageBox, "warning") as warning:
            self._apply(SECTION_CONTENT, combo)
        warning.assert_called_once()
        self.assertEqual(self.page.content_table.rowCount(), 0)

    def test_template_product_underflow_detected_at_storage_boundary(self):
        with self.assertRaisesRegex(ValueError, "малый"):
            template_storage.template_item_cost({"unit_price": 1e-200, "plan_qty": 1e-200})
        self.assertEqual(template_storage.template_item_cost({"unit_price": 0, "plan_qty": 1e-200}), 0)

    def test_reference_constructor_read_failure_is_reported(self):
        with patch.object(reports_ui, "AddFromReferenceDialog", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            self.page.add_from_reference(SECTION_CONTENT)
        warning.assert_called_once()
        self.assertEqual(self.page.content_table.rowCount(), 0)

    def test_reference_selected_row_read_failure_is_reported(self):
        work = self._work()
        with patch.object(reports_ui, "AddFromReferenceDialog") as factory, \
             patch.object(db, "row", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            factory.return_value.exec.return_value = QDialog.Accepted
            factory.return_value.selected_id = work
            self.page.add_from_reference(SECTION_CONTENT)
        warning.assert_called_once()
        self.assertEqual(self.page.content_table.rowCount(), 0)

    def test_reference_switch_report_during_modal_never_adds_work(self):
        second = self._second_report()
        work = self._work()
        def choose(dialog):
            self._select(second)
            dialog.selected_id = work
            return QDialog.Accepted
        with patch.object(AddFromReferenceDialog, "exec", new=choose):
            self.page.add_from_reference(SECTION_CONTENT)
        self.assertEqual(self.page.current_id, second)
        self.assertEqual(self.page.content_table.rowCount(), 0)

    def test_reference_all_three_sections_add_correct_kind(self):
        for section, key in SECTION_KEYS.items():
            work = self._work(section)
            def choose(dialog, wid=work):
                dialog.selected_id = wid
                return QDialog.Accepted
            with patch.object(AddFromReferenceDialog, "exec", new=choose):
                self.page.add_from_reference(section)
            self.page.flush_autosave()
            self.assertEqual(self._bundle()[key][0]["work_item_id"], work)

    def test_unknown_section_does_not_add_management_row(self):
        with patch.object(reports_ui, "AddFromReferenceDialog") as dialog:
            self.page.add_from_reference("invalid")
            self.page.add_blank_report_row("invalid")
        dialog.assert_not_called()
        self.assertEqual(self.page.management_table.rowCount(), 0)

    def test_created_report_list_failure_does_not_bind_old_editor_to_new_id(self):
        with patch.object(reports_ui, "CreateReportDialog") as factory, \
             patch.object(self.page, "refresh", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(self.page, "msg") as messages:
            factory.return_value.exec.return_value = QDialog.Accepted
            factory.return_value.values.return_value = (2025, "2025-07-01", "2025-12-31", True)
            self.page.create_report()
        self.assertIsNone(self.page.current_id)
        self.assertFalse(self.page.report_tabs.isEnabled())
        self.assertEqual(db.row("SELECT COUNT(*) FROM reports")[0], 2)
        self.assertTrue(any("Отчет создан" in c.args[0] for c in messages.call_args_list))

    def test_deleted_report_list_failure_does_not_rebind_deleted_editor(self):
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(self.page, "refresh", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(self.page, "msg") as messages:
            self.page.delete_report()
        self.assertIsNone(db.row("SELECT id FROM reports WHERE id=?", (self.report,)))
        self.assertIsNone(self.page.current_id)
        self.assertFalse(self.page.report_tabs.isEnabled())
        self.assertTrue(any("Отчет удален" in c.args[0] for c in messages.call_args_list))

    def test_committed_save_list_failure_does_not_report_uncommitted_edit(self):
        self.page.notes.setPlainText(NOTES)
        with patch.object(self.page, "refresh", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(self.page, "msg") as messages:
            self.page.save()
        self.assertFalse(self.page._dirty_report)
        self.assertEqual(self.page.current_id, self.report)
        self.assertEqual(self._bundle()["report"]["notes"], NOTES)
        self.assertTrue(any("Отчет сохранен, но список" in c.args[0] for c in messages.call_args_list))

    def test_conflict_confirmation_cannot_discard_new_edit_during_modal(self):
        self.page.notes.setPlainText(NOTES)
        db.execute("UPDATE reports SET notes=? WHERE id=?", ("Учебное внешнее изменение", self.report))
        def confirm(*_args):
            self.page.notes.setPlainText("Учебное новое примечание")
            return QMessageBox.Yes
        with patch.object(QMessageBox, "question", side_effect=confirm):
            self.page.save_manually()
        self.assertTrue(self.page._dirty_report)
        self.assertEqual(self.page.notes.toPlainText(), "Учебное новое примечание")
        self.assertEqual(self._bundle()["report"]["notes"], "Учебное внешнее изменение")

    def test_export_confirmation_cannot_authorize_new_review_snapshot(self):
        self.assertFalse(self.page.run_review()["errors"])
        def confirm(*_args):
            self.page.notes.setPlainText(NOTES)
            self.page.run_review()
            return QMessageBox.Yes
        with patch.object(QMessageBox, "question", side_effect=confirm), \
             patch.object(reports_ui, "export_xlsx") as export:
            self.page.export("xlsx")
        export.assert_not_called()
        self.assertEqual(self._bundle()["report"]["notes"], NOTES)

    def test_work_list_import_does_not_reload_different_current_report(self):
        second = self._second_report()
        def confirm():
            self._select(second)
            self.page.run_review()
            return QDialog.Accepted
        with patch("src.uk728.assistant_work_list_ui.AssistantWorkListDialog") as factory:
            factory.return_value.exec.side_effect = confirm
            factory.return_value.import_result = SimpleNamespace(added_content=1, added_repair=0)
            self.page.import_assistant_work_list()
        self.assertEqual(self.page.current_id, second)
        self.assertFalse(self.page._review_dirty)
        self.assertEqual(self.page._review_snapshot[0], second)

    def test_work_list_import_keeps_new_pending_edits(self):
        def confirm():
            self.page.notes.setPlainText(NOTES)
            return QDialog.Accepted
        with patch("src.uk728.assistant_work_list_ui.AssistantWorkListDialog") as factory, \
             patch.object(self.page, "_load_current") as reload:
            factory.return_value.exec.side_effect = confirm
            factory.return_value.import_result = SimpleNamespace(added_content=1, added_repair=0)
            self.page.import_assistant_work_list()
        reload.assert_not_called()
        self.assertTrue(self.page._dirty_report)
        self.assertEqual(self.page.notes.toPlainText(), NOTES)

    def test_work_list_import_cancel_and_zero_changes_do_not_reload(self):
        with patch("src.uk728.assistant_work_list_ui.AssistantWorkListDialog") as factory, \
             patch.object(self.page, "_load_current") as reload:
            factory.return_value.exec.return_value = QDialog.Rejected
            self.page.import_assistant_work_list()
            factory.return_value.exec.return_value = QDialog.Accepted
            factory.return_value.import_result = SimpleNamespace(added_content=0, added_repair=0)
            self.page.import_assistant_work_list()
        reload.assert_not_called()

    def test_management_total_rejects_text_and_preserves_manual_amount(self):
        self.page.management_cost.setText("42")
        self.page.add_management_row({"name": WORK, "cost": "invalid"})
        self.page.recalc_management_total()
        self.assertEqual(self.page.management_cost.text(), "42")

    def test_create_dialog_rejects_start_outside_year(self):
        dialog = CreateReportDialog(2025)
        self.addCleanup(dialog.close)
        dialog.period_start.setText("31.12.2024")
        dialog.accept()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertFalse(dialog.create_button.isEnabled())
        self.assertIn("начала", dialog.period_hint.text())

    def test_export_all_failure_does_not_open_directory(self):
        self.page.run_review()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(QMessageBox, "exec", return_value=0), \
             patch.object(reports_ui, "export_xlsx", side_effect=OSError(BUSY)), \
             patch.object(reports_ui, "export_docx", side_effect=OSError(BUSY)), \
             patch.object(reports_ui, "export_pdf", side_effect=OSError(BUSY)), \
             patch.object(reports_ui.QDesktopServices, "openUrl") as open_url:
            self.page.export("all")
        self.assertIn("ошибок — 3", self.page.export_result.text())
        open_url.assert_not_called()


if __name__ == "__main__":
    unittest.main()

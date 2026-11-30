"""Final report-editor and UI acceptance: exercise concrete remaining branches."""
import unittest
from unittest.mock import Mock, patch
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent, QGuiApplication
from PySide6.QtWidgets import (
    QComboBox, QDialog, QMessageBox, QTableWidgetSelectionRange,
    QWidget, QSpinBox, QLineEdit, QTextEdit, QPushButton,
)

from src.uk728 import app, db, reports_ui, mass_apply_ui, ui_editors, ui_components, ui_shell
from src.uk728.mass_apply_ui import MassApplyTab
from src.uk728.reports_ui import AddFromReferenceDialog, CreateReportDialog
from src.uk728.ui_editors import CopyPasteTable, SECTION_REPAIR, SECTION_MANAGEMENT
from audit_final_fixture import FinalFixture, BUSY, NAME, CONTENT, WORK


class FinalReportsTests(FinalFixture, unittest.TestCase):
    def test_reference_dialog_empty_section_disables_accept(self):
        dialog = self.page(lambda: AddFromReferenceDialog(CONTENT))
        self.assertFalse(dialog.add_button.isEnabled())
        dialog.accept()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertIsNone(dialog.selected_id)

    def test_reference_search_preserves_selected_work(self):
        first = self.work()
        second = db.execute("INSERT INTO work_items(name,category,unit) VALUES(?,?,?)",
                            (NAME, CONTENT, "шт."))
        dialog = self.page(lambda: AddFromReferenceDialog(CONTENT))
        dialog.combo.setCurrentIndex(dialog.combo.findData(second))
        dialog.search.setText(NAME)
        self.assertEqual(dialog.combo.currentData(), second)
        dialog.accept()
        self.assertEqual(dialog.selected_id, second)
        self.assertNotEqual(first, second)

    def test_create_dialog_wrong_end_year_and_inverted_period(self):
        dialog = self.page(lambda: CreateReportDialog(2025))
        for start, end in (("01.01.2025", "01.01.2026"), ("31.12.2025", "01.01.2025")):
            with self.subTest(start=start, end=end):
                dialog.period_start.setText(start)
                dialog.period_end.setText(end)
                dialog.accept()
                self.assertFalse(dialog.create_button.isEnabled())
                self.assertNotEqual(dialog.result(), QDialog.Accepted)
        dialog.fill_full_year()
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.Accepted)

    def test_report_unselected_actions_are_non_destructive(self):
        page = self.reports()
        page.year_filter.setValue(2026)
        self.assertIsNone(page.current_id)
        before = self.digest()
        with patch.object(reports_ui, "ReportSigningDialog") as signer, \
             patch.object(QMessageBox, "question") as confirm, \
             patch.object(reports_ui, "AddFromReferenceDialog") as reference:
            page._open_signing()
            page._go_to_report_section(2)
            page.delete_report()
            page.add_from_reference(CONTENT)
            page.import_assistant_work_list()
            page.apply_template(CONTENT, page.content_template_combo)
            page.save(silent=True)
            page.save()
            page.export("xlsx")
        confirm.assert_not_called()
        signer.assert_not_called()
        reference.assert_not_called()
        self.assertEqual(self.digest(), before)

    def test_report_signing_accept_invalidates_review(self):
        page = self.reports()
        page.run_review()
        self.assertFalse(page._review_dirty)
        with patch.object(reports_ui, "ReportSigningDialog") as factory:
            factory.return_value.exec.return_value = QDialog.Accepted
            page._open_signing()
        self.assertTrue(page._review_dirty)
        self.assertTrue(all(not button.isEnabled() for button in page.export_buttons.values()))

    def test_report_signing_cancel_preserves_review(self):
        page = self.reports()
        page.run_review()
        saved = page._review_snapshot
        with patch.object(reports_ui, "ReportSigningDialog") as factory:
            factory.return_value.exec.return_value = QDialog.Rejected
            page._open_signing()
        self.assertIs(page._review_snapshot, saved)

    def test_report_signing_read_error_is_handled(self):
        page = self.reports()
        with patch.object(reports_ui, "ReportSigningDialog", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page._open_signing()
        warning.assert_called_once()
        self.assertEqual(page.current_id, self.report)

    def test_report_navigation_to_visible_section_focuses_control(self):
        page = self.reports()
        page.show()
        self.qt.processEvents()
        with patch.object(page, "_focus_report_section", wraps=page._focus_report_section) as focus:
            page._go_to_report_section(1)
        self.assertEqual(page.report_tabs.currentIndex(), 1)
        focus.assert_called_once_with(1)

    def test_report_row_deletion_without_selection_or_on_cancel(self):
        page = self.reports()
        page.add_content_row({"name": WORK})
        table = page.content_table
        table.clearSelection()
        with patch.object(QMessageBox, "question") as confirm:
            page._delete_selected_report_rows(table)
        confirm.assert_not_called()
        table.selectRow(0)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            page._delete_selected_report_rows(table)
        self.assertEqual(table.rowCount(), 1)

    def test_report_row_deletion_rechecks_selection(self):
        page = self.reports()
        table = page.content_table
        page.add_content_row({"name": WORK})
        page.add_content_row({"name": NAME})
        table.selectRow(0)

        def change(*_args):
            table.clearSelection()
            table.selectRow(1)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=change):
            page._delete_selected_report_rows(table)
        self.assertEqual(table.rowCount(), 2)
        self.assertEqual(table.value(0, 2), WORK)
        self.assertEqual(table.value(1, 2), NAME)

    def test_report_company_filter_read_failure_preserves_old_choices(self):
        page = self.reports()
        second = db.execute("INSERT INTO companies(name) VALUES(?)", (WORK,))
        page.reload_filters()
        original = [(page.house_filter.itemText(i), page.house_filter.itemData(i))
                    for i in range(page.house_filter.count())]
        before = self.digest()
        with patch.object(page, "reload_houses_filter", side_effect=sqlite3.OperationalError(BUSY)):
            page.company_filter.setCurrentIndex(page.company_filter.findData(second))
        current = [(page.house_filter.itemText(i), page.house_filter.itemData(i))
                   for i in range(page.house_filter.count())]
        self.assertEqual(current, original)
        self.assertEqual(page.company_filter.currentData(), self.company)
        self.assertEqual(page.house_filter.currentData(), self.house)
        self.assertEqual(page.current_id, self.report)
        self.assertEqual(self.digest(), before)

    def test_report_filter_failure_preserves_year(self):
        page = self.reports()
        with patch.object(page, "refresh", side_effect=OSError(BUSY)):
            page.year_filter.setValue(2026)
        self.assertEqual(page.year_filter.value(), 2025)
        self.assertEqual(page.current_id, self.report)

    def test_create_report_without_house_does_not_open_dialog(self):
        second = db.execute("INSERT INTO houses(company_id,address) VALUES(?,?)", (self.company, WORK))
        page = self.reports()
        page.house_filter.setCurrentIndex(page.house_filter.findData(None))
        self.assertIsNone(page.house_filter.currentData())
        before = self.digest()
        with patch.object(reports_ui, "CreateReportDialog") as dialog:
            page.create_report()
        dialog.assert_not_called()
        self.assertEqual(self.digest(), before)
        self.assertIsNotNone(second)

    def test_create_dialog_accepted_but_pending_save_failed(self):
        page = self.reports()
        dialog = Mock()
        dialog.exec.return_value = QDialog.Accepted
        dialog.values.return_value = (2026, "2026-01-01", "2026-12-31", False)
        with patch.object(page, "_save_before_filter_change", return_value=False), \
             patch.object(db, "create_report") as create:
            self.assertIsNone(page._create_from_dialog(dialog, self.company, self.house))
        create.assert_not_called()

    def test_report_delete_confirmation_cancel(self):
        page = self.reports()
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No), \
             patch.object(reports_ui, "make_backup") as backup:
            page.delete_report()
        backup.assert_not_called()
        self.assertEqual(self.digest(), before)

    def test_report_delete_backup_failure_leaves_report(self):
        page = self.reports()
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(reports_ui, "make_backup", return_value=None), \
             patch.object(QMessageBox, "warning") as warning:
            page.delete_report()
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)
        self.assertEqual(page.current_id, self.report)

    def test_report_invalid_price_preserves_plan_and_actual_amounts(self):
        page = self.reports()
        page.add_content_row({"name": WORK, "unit_price": 2, "plan_qty": 3, "actual_qty": 4})
        page.flush_autosave()
        before = self.digest()
        table = page.content_table
        table.set_value(0, 4, "invalid")
        self.assertEqual(float(table.value(0, 6)), 6)
        self.assertEqual(float(table.value(0, 8)), 8)
        with self.assertRaises(ValueError):
            page.flush_autosave()
        self.assertEqual(self.digest(), before)
        table.set_value(0, 4, "3")
        page.flush_autosave()
        self.assertEqual(float(table.value(0, 6)), 9)
        self.assertEqual(float(table.value(0, 8)), 12)

    def test_report_invalid_actual_quantity_does_not_replace_valid_amount(self):
        page = self.reports()
        page.add_content_row({"name": WORK, "unit_price": 2, "plan_qty": 3, "actual_qty": 4})
        page.flush_autosave()
        table = page.content_table
        table.set_value(0, 7, "invalid")
        self.assertEqual(float(table.value(0, 8)), 8)
        table.set_value(0, 5, "5")
        self.assertEqual(float(table.value(0, 6)), 10)
        self.assertEqual(float(table.value(0, 8)), 8)
        with self.assertRaises(ValueError):
            page.flush_autosave()
        table.set_value(0, 7, "6")
        page.flush_autosave()
        self.assertEqual(float(table.value(0, 8)), 12)

    def test_management_invalid_operand_preserves_previous_calculation(self):
        page = self.reports()
        page.add_management_row({"name": WORK, "unit_price": 2, "qty": 3})
        page.flush_autosave()
        before = self.digest()
        table = page.management_table
        table.set_value(0, 5, "invalid")
        self.assertEqual(float(table.value(0, 6)), 6)
        with self.assertRaises(ValueError):
            page.flush_autosave()
        self.assertEqual(self.digest(), before)
        table.set_value(0, 5, "7")
        page.flush_autosave()
        self.assertEqual(float(table.value(0, 6)), 14)

    def test_calculators_ignore_out_of_range_rows(self):
        page = self.reports()
        with patch.object(page, "_set_content_value_silent") as content, \
             patch.object(page, "_set_management_value_silent") as management:
            for index in (-1, 0, 10):
                page.recalc_content_row(index)
                page.recalc_management_row(index)
            page.on_content_item_changed(None)
            page.on_management_item_changed(None)
        content.assert_not_called()
        management.assert_not_called()

    def test_management_total_without_rows_keeps_manual_value(self):
        page = self.reports()
        page.management_cost.setText("42")
        page.recalc_management_total()
        self.assertEqual(page.management_cost.text(), "42")

    def test_template_selection_missing_does_not_open_confirmation(self):
        page = self.reports()
        self.assertIsNone(page.content_template_combo.currentData())
        with patch.object(QMessageBox, "question") as confirm:
            page.apply_template(CONTENT, page.content_template_combo)
        confirm.assert_not_called()

    def test_report_template_selection_changed_during_confirmation(self):
        tid = self.template()
        second = db.execute("INSERT INTO templates(name,category) VALUES(?,?)", (WORK, CONTENT))
        page = self.reports()
        combo = page.content_template_combo
        combo.setCurrentIndex(combo.findData(tid))

        def change(*_args):
            combo.setCurrentIndex(combo.findData(second))
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=change):
            page.apply_template(CONTENT, combo)
        self.assertEqual(page.content_table.rowCount(), 0)

    def test_reapply_template_with_duplicate_name_adds_no_rows(self):
        tid = self.template()
        db.execute("INSERT INTO template_items(template_id,name,unit,unit_price,plan_qty) VALUES(?,?,?,?,?)",
                   (tid, WORK, "шт.", 2, 3))
        page = self.reports()
        page.add_content_row({"name": WORK})
        page.flush_autosave()
        combo = page.content_template_combo
        combo.setCurrentIndex(combo.findData(tid))
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.apply_template(CONTENT, combo)
        self.assertEqual(page.content_table.rowCount(), 1)
        self.assertEqual(self.digest(), before)

    def test_report_reference_cancelled_does_not_add_row(self):
        page = self.reports()
        with patch.object(reports_ui, "AddFromReferenceDialog") as factory:
            factory.return_value.exec.return_value = QDialog.Rejected
            page.add_from_reference(SECTION_REPAIR)
        self.assertEqual(page.repair_table.rowCount(), 0)

    def test_reference_changed_section_cannot_add_old_work(self):
        ident = self.work(SECTION_MANAGEMENT)
        page = self.reports()
        with patch.object(reports_ui, "AddFromReferenceDialog") as factory, \
             patch.object(QMessageBox, "warning") as warning:
            factory.return_value.exec.return_value = QDialog.Accepted
            factory.return_value.selected_id = ident
            page.add_from_reference(CONTENT)
        warning.assert_called_once()
        self.assertEqual(page.content_table.rowCount(), 0)

    def test_report_export_unknown_format_never_reads_bundle(self):
        page = self.reports()
        with patch.object(db, "load_report_bundle") as load:
            page.export("unknown")
        load.assert_not_called()

    def test_report_warning_free_review_does_not_require_confirmation(self):
        page = self.reports()
        page.run_review()
        rid, fingerprint, result = page._review_snapshot
        page._review_snapshot = (rid, fingerprint, dict(result, errors=[], warnings=[]))
        with patch.object(QMessageBox, "question") as question:
            self.assertEqual(page._reviewed_export_id(), self.report)
        question.assert_not_called()


class FinalMassAndShellTests(FinalFixture, unittest.TestCase):
    def mass_page(self):
        ident = self.work()
        self.make_report()
        page = self.page(MassApplyTab)
        page.company.setCurrentIndex(page.company.findData(self.company))
        page.work.setCurrentIndex(page.work.findData(ident))
        page.year.setValue(2025)
        page.mode.setCurrentIndex(page.mode.findData("fixed"))
        page.total.setText("30")
        for index in range(page.house_list.count()):
            page.house_list.item(index).setCheckState(Qt.Checked)
        page.preview()
        self.assertTrue(page.apply_button.isEnabled())
        return page

    def test_mass_write_protective_backup_failure_prevents_changes(self):
        page = self.mass_page()
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(mass_apply_ui, "make_backup", return_value=None), \
             patch.object(mass_apply_ui, "apply_mass_plan") as write:
            page.apply()
        write.assert_not_called()
        self.assertEqual(self.digest(), before)
        self.assertTrue(page._preview_dirty)

    def test_mass_preview_modified_during_backup_prevents_write(self):
        page = self.mass_page()
        before = self.digest()

        def backup(_reason):
            page.total.setText("40")
            return self.root / "synthetic.db"

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(mass_apply_ui, "make_backup", side_effect=backup), \
             patch.object(mass_apply_ui, "apply_mass_plan") as write:
            page.apply()
        write.assert_not_called()
        self.assertTrue(page._preview_dirty)
        self.assertEqual(self.digest(), before)

    def test_mass_preview_cancelled_during_confirmation(self):
        page = self.mass_page()

        def change(*_args):
            page.total.setText("40")
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=change), \
             patch.object(mass_apply_ui, "make_backup") as backup:
            page.apply()
        backup.assert_not_called()
        self.assertTrue(page._preview_dirty)

    def test_mass_reload_preserves_active_work_and_company(self):
        page = self.mass_page()
        before = page.work.currentData()
        page.reload()
        self.assertEqual(page.company.currentData(), self.company)
        self.assertEqual(page.work.currentData(), before)

    def test_main_auto_backup_reports_created_file(self):
        window = self.page(app.MainWindow)
        path = self.root / "synthetic-backup.db"
        with patch.object(app, "make_backup", return_value=path):
            window.auto_backup()
        self.assertIn(path.name, window.statusBar().currentMessage())

    def test_main_close_event_rejected_if_pending_form_invalid(self):
        window = self.page(app.MainWindow)
        event = QCloseEvent()
        with patch.object(window.company_tab, "save", return_value=False):
            window.closeEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertEqual(window.page_header.save_status.property("state"), "error")

    def test_main_sync_from_non_editable_tab_does_not_save_forms(self):
        window = self.page(app.MainWindow)
        window.navigate(7)
        with patch.object(window.company_tab, "save") as company_save, \
             patch.object(window.reports_tab, "flush_autosave") as report_save:
            self.assertTrue(window.save_before_assistant_sync())
        company_save.assert_not_called()
        report_save.assert_not_called()

    def test_main_ignores_non_save_notifications(self):
        window = self.page(app.MainWindow)
        window.set_save_status("idle")
        window.notification_received("Учебное уведомление")
        self.assertEqual(window.page_header.save_status.property("state"), "idle")

    def test_sidebar_invalid_selection_keeps_current_page(self):
        sidebar = self.page(lambda: ui_shell.NavigationSidebar("light"))
        sidebar.select(2)
        for index in (-1, len(ui_shell.PAGES)):
            sidebar.select(index)
            self.assertEqual(sidebar.navigation.currentRow(), 2)

    def test_flow_layout_ignores_hidden_actions_when_measuring(self):
        container = self.page(QWidget)
        layout = ui_shell.ActionFlowLayout(container)
        first = QPushButton("A", container)
        second = QPushButton("B", container)
        layout.addWidget(first)
        layout.addWidget(second)
        container.show()
        self.qt.processEvents()
        second.hide()
        self.assertEqual(layout.count(), 2)
        self.assertIsNone(layout.itemAt(99))
        self.assertGreater(layout.heightForWidth(200), 0)
        self.assertIsNotNone(layout.takeAt(1))
        self.assertEqual(layout.count(), 1)

    def test_context_combo_none_returns_blank(self):
        self.assertEqual(ui_components._selected_combo(None), "")

    def test_quiet_action_keeps_explicit_role(self):
        panel = self.page(lambda: ui_components.ActionPanel("Учебная панель"))
        button = QPushButton("Учебное действие")
        panel.add_action(button, role="quiet")
        self.assertEqual(button.objectName(), "QuietAction")


class FinalSharedTableTests(FinalFixture, unittest.TestCase):
    def table(self, rows=2, cols=3):
        table = self.page(lambda: CopyPasteTable(rows, cols))
        for row in range(rows):
            for col in range(cols):
                table.set_value(row, col, f"{row}:{col}")
        return table

    def clipboard(self, text):
        clipboard = QGuiApplication.clipboard()
        self.addCleanup(clipboard.clear)
        clipboard.setText(text)
        return clipboard

    def test_copy_without_range_uses_visible_current_item(self):
        table = self.table()
        table.setCurrentCell(0, 0)
        table.clearSelection()
        clipboard = self.clipboard("old")
        table.copy_selection()
        self.assertEqual(clipboard.text(), "0:0")
        table.setColumnHidden(0, True)
        table.clearSelection()
        clipboard.setText("old")
        table.copy_selection()
        self.assertEqual(clipboard.text(), "old")

    def test_copy_selection_all_hidden_leaves_clipboard(self):
        table = self.table()
        table.setRangeSelected(QTableWidgetSelectionRange(0, 0, 0, 0), True)
        table.setRowHidden(0, True)
        clipboard = self.clipboard("old")
        table.copy_selection()
        self.assertEqual(clipboard.text(), "old")

    def test_paste_disabled_and_empty_clipboard_do_not_modify_table(self):
        table = self.table()
        table.setCurrentCell(0, 0)
        self.clipboard("new")
        table.setEnabled(False)
        table.paste_selection()
        self.assertEqual(table.value(0, 0), "0:0")
        table.setEnabled(True)
        self.clipboard("")
        table.paste_selection()
        self.assertEqual(table.value(0, 0), "0:0")

    def test_paste_all_columns_hidden_ignores_clipboard(self):
        table = self.table()
        table.setCurrentCell(0, 0)
        for col in range(table.columnCount()):
            table.setColumnHidden(col, True)
        self.clipboard("new")
        table.paste_selection()
        self.assertEqual(table.value(0, 0), "0:0")

    def test_paste_too_many_rows_is_rejected_before_mutation(self):
        table = self.table()
        table.allow_paste_append = True
        self.clipboard("\n".join(["new"] * 1001))
        with patch.object(QMessageBox, "warning") as warning:
            table.paste_selection()
        warning.assert_called_once()
        self.assertEqual(table.rowCount(), 2)
        self.assertEqual(table.value(0, 0), "0:0")

    def test_paste_oversized_column_rectangle_is_atomic(self):
        table = self.table()
        table.setCurrentCell(0, 2)
        self.clipboard("a\tb")
        with patch.object(QMessageBox, "warning") as warning:
            table.paste_selection()
        warning.assert_called_once()
        self.assertEqual(table.value(0, 2), "0:2")

    def test_paste_missing_item_and_read_only_cell(self):
        table = self.table(1, 3)
        table.takeItem(0, 0)
        item = table.item(0, 1)
        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
        table.setCurrentCell(0, 0)
        self.clipboard("A\tB\tC")
        table.paste_selection()
        self.assertEqual(table.value(0, 0), "A")
        self.assertEqual(table.value(0, 1), "0:1")
        self.assertEqual(table.value(0, 2), "C")

    def test_paste_visible_rows_success_keeps_hidden_values(self):
        table = self.table(3, 2)
        table.setRowHidden(1, True)
        table.setCurrentCell(0, 0)
        self.clipboard("A\nB")
        table.paste_selection()
        self.assertEqual([table.value(row, 0) for row in range(3)], ["A", "1:0", "B"])

    def test_paste_without_business_handler_adds_rows(self):
        table = self.table(1, 2)
        table.allow_paste_append = True
        table.setCurrentCell(0, 0)
        self.clipboard("A\nB")
        table.paste_selection()
        self.assertEqual(table.rowCount(), 2)
        self.assertEqual(table.value(1, 0), "B")

    def test_delete_action_guard_and_selection_change(self):
        table = self.table()
        table.selectRow(0)
        table.allow_context_delete = False
        self.assertFalse(table.delete_selected_rows(confirmed=True))
        table.allow_context_delete = True

        def change(*_args):
            table.clearSelection()
            table.selectRow(1)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=change), \
             patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(table.delete_selected_rows())
        warning.assert_called_once()
        self.assertEqual(table.rowCount(), 2)

    def test_combo_selection_without_record_id_uses_text(self):
        combo = self.page(QComboBox)
        combo.addItems(["A", "B"])
        ui_editors.restore_combo_selection(combo, None, "B")
        self.assertEqual(combo.currentText(), "B")
        ui_editors.restore_combo_selection(combo, None, "missing")
        self.assertEqual(combo.currentText(), "A")

    def test_clear_widgets_preserves_spinbox_default(self):
        container = self.page(QWidget)
        line = QLineEdit(container)
        text = QTextEdit(container)
        combo = QComboBox(container)
        spin = QSpinBox(container)
        line.setText("old")
        text.setPlainText("old")
        combo.addItems(["A", "B"])
        combo.setCurrentIndex(1)
        spin.setValue(42)
        ui_editors.clear_widgets([line, text, combo, spin])
        self.assertEqual(line.text(), "")
        self.assertEqual(text.toPlainText(), "")
        self.assertEqual(combo.currentText(), "A")
        self.assertEqual(spin.value(), 42)


if __name__ == "__main__":
    unittest.main()

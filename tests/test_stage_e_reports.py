"""Stage E: guided reports, review gating, row safety and unchanged exporters."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PySide6.QtCore import Qt, QCoreApplication, QEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QDialog

from src.uk728 import db, paths
from src.uk728.app import MainWindow
from src.uk728.reports_ui import AddFromReferenceDialog, CreateReportDialog
from src.uk728.report_review import inspect_report, bundle_fingerprint


class ReportWorkflowTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.filesystem = patch("src.uk728.paths.app_dir", return_value=Path(self.tmp.name))
        self.filesystem.start()
        self.addCleanup(self.filesystem.stop)
        db.init_db()
        self.window = MainWindow()
        self.addCleanup(self._dispose_window)
        self.company_id = db.execute("INSERT INTO companies(name) VALUES(?)", ("УК Для Отчетности",))
        self.house_id = db.execute(
            "INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
            (self.company_id, "Многоквартирный дом № 4", 1200),
        )
        self.report_id = db.create_report(self.company_id, self.house_id, 2025)
        self.page = self.window.reports_tab
        self.page.reload_filters()
        self.page.company_filter.setCurrentIndex(
            self.page.company_filter.findData(self.company_id)
        )
        self.page.house_filter.setCurrentIndex(self.page.house_filter.findData(self.house_id))
        self.page.year_filter.setValue(2025)
        self.page.refresh()
        self.assertEqual(self.page.current_id, self.report_id)

    def _dispose_window(self):
        self.window.timer.stop()
        self.window.context_timer.stop()
        self.window._layout_timer.stop()
        self.window.reports_tab._autosave_timer.stop()
        self.window.close()
        self.window.reports_tab._autosave_timer.stop()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def test_real_autosave_timer_persists_last_edit(self):
        self.page.notes.setPlainText("Учебное первое изменение")
        self.page.notes.setPlainText("Учебное последнее изменение")
        self.assertTrue(self.page._autosave_timer.isActive())
        timeout = QSignalSpy(self.page._autosave_timer.timeout)
        with patch.object(self.page, "msg", wraps=self.page.msg) as messages:
            for _ in range(100):
                if timeout.count():
                    break
                QTest.qWait(100)
        self.assertGreater(timeout.count(), 0, "Actual Qt autosave timer did not fire")
        self.assertFalse(self.page._dirty_report, str(messages.call_args_list))
        saved = db.row("SELECT notes FROM reports WHERE id=?", (self.report_id,))
        self.assertEqual(saved["notes"], "Учебное последнее изменение")

    def test_autosave_timer_failure_preserves_edit_and_allows_retry(self):
        self.page.claim_pret.setText("не число")
        self.page._autosave_timer.stop()
        self.page._autosave_current_report()
        self.assertTrue(self.page._dirty_report)
        self.assertEqual(self.page.claim_pret.text(), "не число")
        self.assertEqual(db.row("SELECT pretensions_count FROM report_claims WHERE report_id=?",
                                (self.report_id,))[0], 0)
        self.page.claim_pret.setText("3")
        self.page.flush_autosave()
        self.assertFalse(self.page._dirty_report)
        self.assertEqual(db.row("SELECT pretensions_count FROM report_claims WHERE report_id=?",
                                (self.report_id,))[0], 3)

    def test_switch_to_other_report_restores_selection_when_save_fails(self):
        other = db.create_report(self.company_id, self.house_id, 2025,
                                 "2025-02-01", "2025-06-30")
        self.page.refresh()
        self.page.claim_pret.setText("не число")
        target = next(i for i in range(self.page.list.count())
                      if self.page.list.item(i).data(Qt.UserRole) == other)
        self.page.list.setCurrentRow(target)
        self.assertEqual(self.page.current_id, self.report_id)
        self.assertEqual(self.page.list.currentItem().data(Qt.UserRole), self.report_id)
        self.assertEqual(self.page.claim_pret.text(), "не число")
        self.assertTrue(self.page._dirty_report)
        self.page.claim_pret.setText("2")
        self.page.list.setCurrentRow(target)
        self.assertEqual(self.page.current_id, other)
        self.assertEqual(db.row("SELECT pretensions_count FROM report_claims WHERE report_id=?",
                                (self.report_id,))[0], 2)

    def test_management_total_overflow_preserves_manual_total(self):
        self.page.management_cost.setText("42")
        for name in ("Учебная строка А", "Учебная строка Б"):
            self.page.add_management_row({"name": name, "cost": 1e308})
        self.page.recalc_management_total()
        self.assertEqual(self.page.management_cost.text(), "42")
        for row, value in enumerate(("10", "20")):
            self.page.management_table.set_value(row, 6, value)
        self.page.recalc_management_total()
        self.assertEqual(self.page.management_cost.text(), "30")
        self.page.flush_autosave()

    def test_calculated_cost_overflow_rolls_back_all_report_edits(self):
        self.page.notes.setPlainText("Учебное изменение")
        self.page.add_content_row({"name": "Учебная работа", "unit_price": 1e308,
                                   "plan_qty": 2, "actual_qty": 0})
        self.page.content_table.set_value(0, 6, "")
        self.page._autosave_timer.stop()
        before = paths._logical_digest(paths.db_path())
        with self.assertRaisesRegex(ValueError, "переполнение"):
            self.page.flush_autosave()
        self.assertEqual(paths._logical_digest(paths.db_path()), before)
        self.assertTrue(self.page._dirty_report)
        self.assertEqual(self.page.notes.toPlainText(), "Учебное изменение")
        self.page.content_table.set_value(0, 4, "10")
        self.page.flush_autosave()
        bundle = db.load_report_bundle(self.report_id)
        self.assertEqual(bundle["content"][0]["plan_cost"], 20)
        self.assertEqual(bundle["report"]["notes"], "Учебное изменение")

    def test_report_context_and_six_stages(self):
        self.assertEqual(self.page.report_tabs.count(), 6)
        self.assertEqual(self.page.report_tabs.tabText(5), "Проверка и выгрузка")
        self.assertTrue(self.page.save_button.isEnabled())
        self.assertTrue(self.page.delete_report_btn.isEnabled())
        self.assertTrue(self.page.create_report_btn.isEnabled())

    def test_direct_report_workflow_all_sections_without_directory_or_template(self):
        page = self.page
        before = db.load_report_bundle(self.report_id)
        page.year_filter.setValue(2026)

        def accept_period(dialog):
            dialog.year.setValue(2026)
            dialog.fill_full_year()
            dialog.accept()
            return dialog.result()

        with patch.object(CreateReportDialog, "exec", new=accept_period):
            page.create_report()
        rid = page.current_id
        self.assertIsNotNone(rid)
        self.assertNotEqual(rid, self.report_id)
        page._go_to_report_section(1)
        page.add_blank_report_row("Содержание")
        for col, value in ((2, "Учебная уборка"), (3, "шт."), (4, "10"), (5, "2"), (7, "1")):
            page.content_table.set_value(0, col, value)
        page._go_to_report_section(2)
        page.repair_start.setText("10")
        page.repair_accrual.setText("100")
        page.repair_work_cost.setText("60")
        page.repair_end.setText("50")
        page.add_blank_report_row("Текущий ремонт")
        for col, value in ((2, "Учебный ремонт"), (3, "Решение ОСС"), (4, "60"), (5, "1 шт."), (6, "Учебный акт")):
            page.repair_table.set_value(0, col, value)
        page._go_to_report_section(3)
        page.add_blank_report_row("Управление")
        for col, value in ((2, "Учебная услуга"), (3, "усл."), (4, "100"), (5, "1")):
            page.management_table.set_value(0, col, value)
        page.management_cost.setText("75")
        page._go_to_report_section(4)
        page.claim_pret.setText("1")
        page.claim_lawsuits.setText("1")
        page.claim_amount.setText("5")
        for col, value in ((2, "10"), (3, "100"), (4, "80"), (5, "30")):
            page.finance_table.set_value(0, col, value)
        page._go_to_report_section(5)
        result = page.run_review()
        self.assertFalse(result["errors"])
        self.assertTrue(page.export_buttons["all"].isEnabled())
        saved = db.load_report_bundle(rid)
        self.assertEqual(saved["report"]["year"], 2026)
        self.assertEqual(saved["content"][0]["actual_cost"], 10)
        self.assertEqual(saved["repair"][0]["cost"], 60)
        self.assertEqual(saved["management"][0]["cost"], 100)
        self.assertEqual(saved["report"]["management_cost"], 75)
        self.assertEqual(saved["claims"]["recovered_amount"], 5)
        self.assertEqual(saved["financials"][0]["debt_end"], 30)
        self.assertEqual(db.load_report_bundle(self.report_id), before)
        page.year_filter.setValue(2025)
        page.refresh()
        self.assertEqual(page.current_id, self.report_id)
        page.year_filter.setValue(2026)
        page.refresh()
        self.assertEqual(page.current_id, rid)
        self.assertEqual(float(page.management_cost.text()), 75.0)

    def test_export_controls_follow_review_and_clear_stale_results(self):
        page = self.page
        self.assertTrue(all(not button.isEnabled() for button in page.export_buttons.values()))
        page.run_review()
        self.assertTrue(all(button.isEnabled() for button in page.export_buttons.values()))
        self.assertTrue(page.review_text.toPlainText())
        page.notes.setPlainText("Synthetic pending review change")
        self.assertEqual(page.review_text.toPlainText(), "")
        self.assertTrue(all(not button.isEnabled() for button in page.export_buttons.values()))
        page.period_start.setText("2025-12-31")
        page.period_end.setText("2025-01-01")
        result = page.run_review()
        self.assertTrue(result["errors"])
        self.assertTrue(all(not button.isEnabled() for button in page.export_buttons.values()))
        page.period_start.setText("2025-01-01")
        page.period_end.setText("2025-12-31")
        self.assertFalse(page.run_review()["errors"])
        self.assertTrue(all(button.isEnabled() for button in page.export_buttons.values()))

    def test_saved_review_only_and_warnings(self):
        result = self.page.run_review()
        self.assertIsNotNone(result)
        self.assertFalse(result["errors"])
        self.assertTrue(result["warnings"])
        self.assertFalse(self.page._review_dirty)
        self.assertIn("не является юридической экспертизой", self.page.review_text.toPlainText())
        self.assertIn("Содержание", self.page.review_text.toPlainText())

    def test_review_detects_inverted_period_and_blocks_export(self):
        self.page.period_start.setText("2025-12-31")
        self.page.period_end.setText("2025-01-01")
        result = self.page.run_review()
        self.assertTrue(any("дата начала позже" in x for x in result["errors"]))
        with patch("src.uk728.reports_ui.export_docx") as exporter:
            self.page.export("docx")
        exporter.assert_not_called()
        self.assertIn("заблокирован", self.page.review_status.text())

    def test_cannot_export_without_review_or_after_new_edit(self):
        with patch("src.uk728.reports_ui.export_xlsx") as exporter:
            self.page.export("xlsx")
        exporter.assert_not_called()
        self.assertIn("Сначала", self.page.review_status.text())
        self.page.run_review()
        self.page.notes.setPlainText("Новое примечание после проверки")
        self.assertTrue(self.page._review_dirty)
        with patch("src.uk728.reports_ui.export_xlsx") as exporter:
            self.page.export("xlsx")
        exporter.assert_not_called()
        self.assertTrue(self.page._review_dirty)

    def test_external_database_change_invalidates_export(self):
        self.page.run_review()
        db.execute("UPDATE reports SET notes=? WHERE id=?", ("Изменено извне", self.report_id))
        with patch("src.uk728.reports_ui.export_xlsx") as exporter:
            self.page.export("xlsx")
        exporter.assert_not_called()
        self.assertTrue(self.page._review_dirty)
        self.assertIn("повторите", self.page.review_status.text().lower())

    def test_export_uses_existing_generator_after_review_and_confirmation(self):
        self.page.run_review()
        expected_path = Path(self.tmp.name) / "official_728.xlsx"
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes) as confirm,
            patch.object(QMessageBox, "exec", return_value=0),
            patch("src.uk728.reports_ui.make_backup", return_value=Path(self.tmp.name) / "backup.db"),
            patch("src.uk728.reports_ui.export_xlsx", return_value=expected_path) as exporter,
        ):
            self.page.export("xlsx")
        confirm.assert_called_once()
        exporter.assert_called_once_with(self.report_id, bundle=db.load_report_bundle(self.report_id))
        self.assertFalse(self.page._review_dirty)

    def test_change_during_warning_confirmation_blocks_export(self):
        self.page.run_review()

        def change_and_confirm(*args):
            db.execute("UPDATE reports SET notes=? WHERE id=?", ("Synthetic edit", self.report_id))
            return QMessageBox.Yes

        with (
            patch.object(QMessageBox, "question", side_effect=change_and_confirm),
            patch("src.uk728.reports_ui.export_xlsx") as exporter,
        ):
            self.page.export("xlsx")
        exporter.assert_not_called()
        self.assertTrue(self.page._review_dirty)

    def test_partial_export_lists_success_and_failure_and_allows_single_retry(self):
        page = self.page
        page.run_review()
        reviewed = db.load_report_bundle(self.report_id)
        target = Path(self.tmp.name)
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            patch.object(QMessageBox, "exec", return_value=0),
            patch("src.uk728.reports_ui.export_xlsx", return_value=target / "synthetic.xlsx") as xlsx,
            patch("src.uk728.reports_ui.export_docx", side_effect=PermissionError("Synthetic locked file")) as docx,
            patch("src.uk728.reports_ui.export_pdf", return_value=target / "synthetic.pdf") as pdf,
            patch.object(page, "_show_export_result", wraps=page._show_export_result) as result,
        ):
            page.export("all")
            self.assertEqual(result.call_args.args, (
                [("Excel", target / "synthetic.xlsx"), ("PDF", target / "synthetic.pdf")],
                [("Word", "Synthetic locked file")],
            ))
            self.assertIn("успешно — 2", page.export_result.text())
            self.assertIn("Word", page.export_result.text())
            self.assertTrue(page.export_buttons["docx"].isEnabled())
            docx.side_effect = None
            docx.return_value = target / "synthetic.docx"
            page.export("docx")
        xlsx.assert_called_once_with(self.report_id, bundle=reviewed)
        pdf.assert_called_once_with(self.report_id, bundle=reviewed)
        self.assertEqual(docx.call_count, 2)
        self.assertIn("успешно — 1", page.export_result.text())
        page.notes.setPlainText("Synthetic new edit")
        self.assertTrue(page.export_result.isHidden())

    def test_all_formats_use_same_reviewed_snapshot(self):
        self.page.run_review()
        reviewed = db.load_report_bundle(self.report_id)
        target = Path(self.tmp.name) / "synthetic.xlsx"

        def first_export(report_id, *, bundle):
            self.assertEqual(report_id, self.report_id)
            self.assertEqual(bundle, reviewed)
            db.execute("UPDATE reports SET notes=? WHERE id=?", ("Synthetic later edit", report_id))
            return target

        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            patch.object(QMessageBox, "exec", return_value=0),
            patch("src.uk728.reports_ui.export_xlsx", side_effect=first_export) as xlsx,
            patch("src.uk728.reports_ui.export_docx", return_value=target) as docx,
            patch("src.uk728.reports_ui.export_pdf", return_value=target) as pdf,
        ):
            self.page.export("all")
        for exporter in (xlsx, docx, pdf):
            exporter.assert_called_once_with(self.report_id, bundle=reviewed)
        self.assertNotEqual(db.load_report_bundle(self.report_id), reviewed)

    def test_financial_and_claim_row_ids_survive_repeated_autosave(self):
        before = db.load_report_bundle(self.report_id)
        financial_ids = {row["payer_type"]: row["id"] for row in before["financials"]}
        claim_id = before["claims"]["id"]
        self.page.finance_table.set_value(0, 3, "875")
        self.page.flush_autosave()
        self.page.save(silent=True, refresh_after=False)
        after = db.load_report_bundle(self.report_id)
        self.assertEqual(financial_ids, {row["payer_type"]: row["id"] for row in after["financials"]})
        self.assertEqual(claim_id, after["claims"]["id"])
        self.assertEqual(after["financials"][0]["accrued"], 875)

    def test_financial_validation_rolls_back_earlier_section_writes(self):
        before = db.load_report_bundle(self.report_id)
        self.page.notes.setPlainText("Synthetic pending change")
        self.page.add_content_row({
            "name": "Synthetic work", "unit": "шт.", "unit_price": 3,
            "plan_qty": 2, "actual_qty": 1,
        })
        table = self.page.finance_table
        original_payer = table.value(1, 1)
        table.set_value(1, 1, table.value(0, 1))
        try:
            with self.assertRaisesRegex(ValueError, "Повторяется вид плательщика"):
                self.page.save(silent=True, refresh_after=False)
            self.assertEqual(db.load_report_bundle(self.report_id), before)
            self.assertEqual(self.page.content_table.value(0, 0), "")
            self.assertTrue(self.page._dirty_report)
        finally:
            table.set_value(1, 1, original_payer)
            self.page.flush_autosave()
        saved = db.load_report_bundle(self.report_id)
        self.assertEqual(saved["report"]["notes"], "Synthetic pending change")
        self.assertEqual(len(saved["content"]), 1)
        self.assertEqual(int(self.page.content_table.value(0, 0)), saved["content"][0]["id"])

    def test_finance_payer_identity_cannot_be_cleared_renamed_or_removed(self):
        page = self.page
        table = page.finance_table
        table.set_value(1, 3, "875")
        page.flush_autosave()
        before = db.load_report_bundle(self.report_id)
        original = [table.value(1, col) for col in range(table.columnCount())]
        page.notes.setPlainText("Synthetic pending change")
        try:
            for invalid in ("", "Synthetic replacement"):
                with self.subTest(payer=invalid):
                    table.set_value(1, 1, invalid)
                    with self.assertRaisesRegex(ValueError, "плательщик"):
                        page.flush_autosave()
                    self.assertEqual(db.load_report_bundle(self.report_id), before)
            table.removeRow(1)
            with self.assertRaisesRegex(ValueError, "состав плательщиков"):
                page.flush_autosave()
            self.assertEqual(db.load_report_bundle(self.report_id), before)
        finally:
            if table.rowCount() == 1:
                table.insertRow(1)
            for col, value in enumerate(original):
                table.set_value(1, col, value)
            page.flush_autosave()
        saved = db.load_report_bundle(self.report_id)
        self.assertEqual(saved["financials"], before["financials"])
        self.assertEqual(saved["report"]["notes"], "Synthetic pending change")

    def test_creation_period_validation_and_full_year_reset(self):
        dialog = CreateReportDialog(2025)
        self.addCleanup(dialog.close)
        self.assertTrue(dialog.create_button.isEnabled())
        dialog.period_start.setText("31.12.2025")
        dialog.period_end.setText("01.01.2025")
        self.assertFalse(dialog.create_button.isEnabled())
        self.assertIn("раньше", dialog.period_hint.text())
        dialog.accept()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        dialog.period_start.setText("01.07.2025")
        dialog.period_end.setText("01.01.2026")
        self.assertFalse(dialog.create_button.isEnabled())
        dialog.period_end.setText("31.12.2025")
        self.assertTrue(dialog.create_button.isEnabled())
        dialog.show_period.setChecked(True)
        self.assertEqual(dialog.values(), (2025, "2025-07-01", "2025-12-31", True))
        dialog.fill_full_year()
        self.assertEqual(dialog.values(), (2025, "2025-01-01", "2025-12-31", False))

    def test_duplicate_create_keeps_dialog_values_for_retry(self):
        page = self.page
        with patch("src.uk728.reports_ui.CreateReportDialog") as factory, \
             patch.object(QMessageBox, "warning") as warning:
            dialog = factory.return_value
            dialog.exec.side_effect = [QDialog.Accepted, QDialog.Accepted]
            dialog.values.side_effect = [(2025, "2025-01-01", "2025-12-31", False),
                                         (2025, "2025-07-01", "2025-12-31", True)]
            page.create_report()
        warning.assert_called_once()
        self.assertEqual(dialog.exec.call_count, 2)
        self.assertNotEqual(page.current_id, self.report_id)
        self.assertEqual(db.load_report_bundle(page.current_id)["report"]["period_start"], "2025-07-01")

    def test_manual_save_reveals_invalid_finance_cell_without_losing_edit(self):
        page = self.page
        page.finance_table.set_value(0, 3, "not a number")
        with patch.object(QMessageBox, "warning") as warning:
            page.save_manually()
        warning.assert_called_once()
        self.assertEqual(page.report_tabs.currentIndex(), 4)
        self.assertEqual(page.finance_table.currentRow(), 0)
        self.assertEqual(page.finance_table.currentColumn(), 3)
        self.assertEqual(page.finance_table.value(0, 3), "not a number")
        self.assertTrue(page._dirty_report)
        page.finance_table.set_value(0, 3, "250")
        page.flush_autosave()
        self.assertEqual(db.load_report_bundle(self.report_id)["financials"][0]["accrued"], 250)

    def test_reference_search_and_empty_selection(self):
        first = db.execute("INSERT INTO work_items(name,category,group_name) VALUES(?,?,?)",
                           ("Synthetic cleaning", "Содержание", "Synthetic group"))
        db.execute("INSERT INTO work_items(name,category) VALUES(?,?)",
                   ("Synthetic repair", "Текущий ремонт"))
        dialog = AddFromReferenceDialog("Содержание")
        self.addCleanup(dialog.close)
        self.assertGreaterEqual(dialog.combo.findData(first), 0)
        self.assertNotIn("Synthetic repair", [dialog.combo.itemText(i) for i in range(dialog.combo.count())])
        dialog.search.setText("not found")
        self.assertFalse(dialog.add_button.isEnabled())
        dialog.accept()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        dialog.search.setText("synthetic group")
        self.assertEqual(dialog.combo.count(), 1)
        self.assertTrue(dialog.add_button.isEnabled())
        dialog.add_button.click()
        self.assertEqual(dialog.selected_id, first)

    def test_reference_archived_during_selection_is_not_added(self):
        wid = db.execute("INSERT INTO work_items(name,category) VALUES(?,?)",
                         ("Synthetic work", "Содержание"))

        def archive_and_accept(dialog):
            dialog.selected_id = wid
            db.execute("UPDATE work_items SET is_active=0 WHERE id=?", (wid,))
            return QDialog.Accepted

        with patch.object(AddFromReferenceDialog, "exec", new=archive_and_accept), \
             patch.object(QMessageBox, "warning") as warning:
            self.page.add_from_reference("Содержание")
        warning.assert_called_once()
        self.assertEqual(self.page.content_table.rowCount(), 0)

    def test_template_action_requires_available_template_and_rechecks_section(self):
        db.execute("DELETE FROM template_items")
        db.execute("DELETE FROM templates")
        self.page.reload_template_combo()
        combo = self.page.content_template_combo
        button = self.page._template_apply_buttons[combo]
        self.assertFalse(button.isEnabled())
        tid = db.execute("INSERT INTO templates(name,category) VALUES(?,?)",
                         ("Synthetic template", "Содержание"))
        self.page.reload_template_combo()
        combo.setCurrentIndex(combo.findData(tid))
        self.assertTrue(button.isEnabled())

        def change_section(*args):
            db.execute("UPDATE templates SET category=? WHERE id=?", ("Текущий ремонт", tid))
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=change_section), \
             patch.object(QMessageBox, "warning") as warning:
            button.click()
        warning.assert_called_once()
        self.assertFalse(button.isEnabled())
        self.assertEqual(self.page.content_table.rowCount(), 0)

    def test_duplicate_template_application_skips_existing_work(self):
        wid = db.execute(
            "INSERT INTO work_items(name,category,unit,default_price) VALUES(?,?,?,?)",
            ("Уборка территории", "Содержание", "м²", 5),
        )
        tid = db.execute("INSERT INTO templates(name,category) VALUES(?,?)",
                         ("Тестовый шаблон", "Содержание"))
        db.execute(
            """INSERT INTO template_items
               (template_id,work_item_id,name,unit,unit_price,plan_qty)
               VALUES(?,?,?,?,?,?)""",
            (tid, wid, "Уборка территории", "м²", 5, 1200),
        )
        self.page.reload_template_combo()
        combo = self.page.content_template_combo
        combo.setCurrentIndex(combo.findData(tid))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.page.apply_template("Содержание", combo)
            first = self.page.content_table.rowCount()
            self.page.apply_template("Содержание", combo)
        self.assertEqual(first, 1)
        self.assertEqual(self.page.content_table.rowCount(), 1)
        self.page.flush_autosave()
        self.assertEqual(len(db.load_report_bundle(self.report_id)["content"]), 1)

    def test_template_overflow_does_not_partially_modify_report(self):
        tid = db.execute("INSERT INTO templates(name,category) VALUES(?,?)",
                         ("Synthetic template", "Содержание"))
        for name, price, quantity, position in (
                ("Synthetic valid", 10, 2, 1), ("Synthetic invalid", 1e308, 2, 2)):
            db.execute(
                "INSERT INTO template_items(template_id,name,unit,unit_price,plan_qty,position) "
                "VALUES(?,?,?,?,?,?)", (tid, name, "шт.", price, quantity, position))
        self.page.reload_template_combo()
        combo = self.page.content_template_combo
        combo.setCurrentIndex(combo.findData(tid))
        before = paths._logical_digest(paths.db_path())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(QMessageBox, "warning") as warning:
            self.page.apply_template("Содержание", combo)
        warning.assert_called_once()
        self.assertEqual(self.page.content_table.rowCount(), 0)
        self.assertEqual(paths._logical_digest(paths.db_path()), before)
        self.assertFalse(self.page._dirty_report)
        db.execute("UPDATE template_items SET unit_price=20 WHERE template_id=? AND position=2",
                   (tid,))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.page.apply_template("Содержание", combo)
        self.assertEqual(self.page.content_table.rowCount(), 2)
        self.page.flush_autosave()
        self.assertEqual([r["plan_cost"] for r in db.load_report_bundle(self.report_id)["content"]],
                         [20, 40])

    def test_select_and_remove_report_rows_with_confirmation(self):
        self.page.add_content_row({
            "name": "Ручная работа", "unit_price": 10, "plan_qty": 2,
            "actual_qty": 2,
        })
        self.assertEqual(self.page.content_table.rowCount(), 1)
        self.page.content_table.selectRow(0)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.page._delete_selected_report_rows(self.page.content_table)
        self.assertEqual(self.page.content_table.rowCount(), 0)
        self.assertTrue(self.page._dirty_report)

    def test_clearing_saved_name_preserves_row_and_pending_edits(self):
        self.page.add_content_row({
            "name": "Учебная услуга", "unit_price": 10, "plan_qty": 2,
            "actual_qty": 1,
        })
        self.page.flush_autosave()
        table = self.page.content_table
        record_id = int(table.value(0, 0))
        table.set_value(0, 2, "")
        table.set_value(0, 5, "3")
        try:
            with self.assertRaisesRegex(ValueError, "наименование"):
                self.page.flush_autosave()
            stored = db.row("SELECT * FROM report_content_items WHERE id=?", (record_id,))
            self.assertEqual(stored["name"], "Учебная услуга")
            self.assertEqual(stored["plan_qty"], 2)
            self.assertTrue(self.page._dirty_report)
            self.assertEqual(table.value(0, 2), "")
            self.assertEqual(float(table.value(0, 5).replace(",", ".")), 3)
        finally:
            # Keep the test independent of modal close handling.
            table.set_value(0, 2, "Учебная услуга")
            self.page.flush_autosave()
        stored = db.row("SELECT * FROM report_content_items WHERE id=?", (record_id,))
        self.assertEqual(stored["plan_qty"], 3)
        self.assertEqual(stored["name"], "Учебная услуга")

    def test_tab_navigation_undoes_failed_save(self):
        self.page.report_tabs.setCurrentIndex(0)
        self.page.period_start.setText("2025-02-01")
        self.assertTrue(self.page._dirty_report)
        with patch.object(self.page, "flush_autosave", side_effect=OSError("read only")):
            self.page.report_tabs.setCurrentIndex(1)
        self.assertEqual(self.page.report_tabs.currentIndex(), 0)
        self.assertEqual(self.page.period_start.text(), "2025-02-01")
        # Avoid teardown trying to commit while a test simulates a failed write.
        self.page._dirty_report = False
        self.page._autosave_timer.stop()


class ReportReviewUnitTests(TestCase):
    def test_report_bundle_fingerprint_and_structural_validation(self):
        bundle = {
            "report": {"id": 4, "year": 2025, "period_start": "2025-01-01",
                       "period_end": "2025-12-31", "show_period_note": 1,
                       "management_cost": 100},
            "company": {"name": "УК"},
            "house": {"address": "Дом № 1"},
            "content": [{"name": "Содержание"}],
            "repair": [],
            "management": [{"name": "Управление", "cost": 120}],
            "financials": [{"payer_type": "Собственники"}],
        }
        result = inspect_report(bundle)
        self.assertFalse(result["errors"])
        self.assertTrue(any("Итоговая сумма" in x for x in result["warnings"]))
        first_hash = bundle_fingerprint(bundle)
        bundle["report"]["management_cost"] = 120
        self.assertNotEqual(first_hash, bundle_fingerprint(bundle))
        self.assertFalse(any("Итоговая сумма" in x for x in inspect_report(bundle)["warnings"]))


if __name__ == "__main__":
    import unittest
    unittest.main()

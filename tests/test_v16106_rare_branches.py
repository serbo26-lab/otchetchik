"""Coverage-driven failure injection for remaining rare paths."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from contextlib import closing
from decimal import InvalidOperation, localcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from src.uk728 import (
    app, assistant_source, assistant_work_list as imports, assistant_work_list_ui,
    backup_restore, db, mass_apply_logic as bulk, paths, report_signing,
    report_storage, reports_ui, template_storage, ui_editors,
)
from src.uk728.backups_ui import BackupsTab
from src.uk728.reports_ui import ReportsTab
from test_v1617_worklist_import import synthetic_source


BUSY = "synthetic failure"
DAY = "2025-12-31"
WORK = "Учебная работа покрытия"
HOUSE = "Учебный дом покрытия"
COMPANY = "Учебная УО покрытия"
MARKER = ".restore_request.json"
CONTENT = "Содержание"


class RareStorageBranches(unittest.TestCase):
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

    def _digest(self):
        return paths._logical_digest(paths.db_path())

    def _source_report(self):
        source = self.root / "assistant-synthetic.db"
        synthetic_source(source)
        assistant_source.synchronize(source, save_path=True)
        company = db.row("SELECT id FROM companies WHERE assistant_source_id=?", ("uo-example",))[0]
        house = db.row("SELECT id FROM houses WHERE assistant_source_id=?", ("house-example",))[0]
        return source, db.create_report(company, house, 2025)

    def _inputs(self):
        work = db.execute("INSERT INTO work_items(name,category,unit) VALUES(?,?,?)",
                          (WORK, CONTENT, "шт."))
        return {"company_id": self.company, "work_id": work, "year": 2025,
                "house_ids": [self.house], "mode": "area", "rate": "2"}

    def test_source_area_invalid_text(self):
        with self.assertRaisesRegex(assistant_source.AssistantSourceError, "некорректная площадь"):
            assistant_source._decimal("invalid", house_id="synthetic")

    def test_source_default_regular_path_has_precedence(self):
        for folder in ("GIS JKH Assistant", "GIS-JKH-Assistant"):
            path = self.root / folder / "data.db"
            path.parent.mkdir()
            path.touch()
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root), "XDG_DATA_HOME": str(self.root)}):
            self.assertEqual(assistant_source.default_source_path(), self.root / "GIS JKH Assistant" / "data.db")

    def test_source_default_path_without_config_or_existing_file(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root), "XDG_DATA_HOME": str(self.root)}):
            self.assertEqual(assistant_source.default_source_path(), self.root / "GIS JKH Assistant" / "data.db")
        self.assertFalse((self.root / "GIS JKH Assistant").exists())

    def test_house_total_retains_local_value_if_component_missing(self):
        self.assertEqual(assistant_source._effective_house_total(
            {"id": "synthetic", "total_area": None, "residential_area": None,
             "non_residential_area": None},
            {"residential_area": None, "non_residential_area": 10, "total_area": 100}), 100)

    def test_source_duplicate_organization_ids(self):
        for rows in ([{"id": ""}], [{"id": "synthetic"}, {"id": "synthetic"}]):
            with self.subTest(rows=rows), self.assertRaisesRegex(
                    assistant_source.AssistantSourceError, "повторный или пустой"):
                assistant_source._validate_organization_ids(rows)

    def test_worklist_invalid_database_is_readonly(self):
        file = self.root / "invalid.db"
        file.write_bytes(b"synthetic invalid database")
        before = self._digest()
        with self.assertRaisesRegex(imports.WorkListImportError, "Не удалось прочитать"):
            imports._source_snapshot(file, "house-example", 2025)
        self.assertEqual(file.read_bytes(), b"synthetic invalid database")
        self.assertEqual(self._digest(), before)

    def test_worklist_duplicate_annual_lists_rejected(self):
        file, _ = self._source_report()
        with closing(sqlite3.connect(file)) as conn, conn:
            conn.execute("INSERT INTO work_lists SELECT 'duplicate',house_id,base_year,start_year,"
                         "start_month,end_year,end_month,status FROM work_lists")
        with self.assertRaisesRegex(imports.WorkListImportError, "несколько перечней"):
            imports._source_snapshot(file, "house-example", 2025)

    def test_worklist_invalid_list_id_rejected(self):
        file, _ = self._source_report()
        with closing(sqlite3.connect(file)) as conn, conn:
            conn.execute("UPDATE work_lists SET id='list-2025 '")
        with self.assertRaisesRegex(imports.WorkListImportError, "идентификатор"):
            imports._source_snapshot(file, "house-example", 2025)

    def test_worklist_candidate_decimal_exception(self):
        item = {"id": "synthetic", "work_name": WORK, "unit_name": "шт.",
                "price": "1e200", "volume": "1e200", "quantity": "1", "cost": "1"}
        with localcontext() as context:
            context.Emax = 99
            result = imports._candidate(item, False)
        self.assertIn("диапазон", result.problem)

    def test_worklist_candidate_missing_name(self):
        result = imports._candidate({"id": "synthetic", "work_name": ""}, False)
        self.assertIn("наименование", result.problem)

    def test_worklist_selections_must_be_mapping(self):
        preview = imports.Preview(self.report, 2025, "synthetic", self.root / "missing.db",
                                  "synthetic", "", "", "", ())
        for value in (None, [], "item", 1):
            with self.subTest(value=value), self.assertRaises(imports.WorkListImportError):
                imports.apply_selected(preview, value)

    def test_worklist_protective_backup_failure_prevents_write(self):
        file, report = self._source_report()
        before = self._digest()
        original = file.read_bytes()
        preview = imports.read_preview(report)
        with patch.object(imports, "make_backup", return_value=None):
            with self.assertRaisesRegex(imports.WorkListImportError, "защитную копию"):
                imports.apply_selected(preview, {"item-content": (imports.CONTENT, "м²")})
        self.assertEqual(self._digest(), before)
        self.assertEqual(file.read_bytes(), original)

    def test_backup_invalid_marker_json_and_shape(self):
        marker = paths.data_dir() / MARKER
        for raw in ("{", "[]", "null", "123"):
            with self.subTest(raw=raw):
                marker.write_text(raw, encoding="utf-8")
                with self.assertRaises(ValueError):
                    backup_restore.pending_restore()
        marker.unlink()

    def test_backup_missing_required_table_rejected(self):
        copy = paths.make_backup("manual")
        with closing(sqlite3.connect(copy)) as conn, conn:
            conn.execute("DROP TABLE report_claims")
        with self.assertRaises(ValueError):
            backup_restore.verify_backup(copy)

    def test_backup_changed_after_verification_rejected(self):
        copy = paths.make_backup("manual")
        before = self._digest()
        with self.assertRaisesRegex(ValueError, "изменилась"):
            backup_restore.stage_restore(copy, expected_digest="0" * 64)
        self.assertIsNone(backup_restore.pending_restore())
        self.assertEqual(self._digest(), before)

    def test_backup_restored_contents_mismatch(self):
        copy = paths.make_backup("manual")
        with self.assertRaisesRegex(ValueError, "не совпадают"):
            backup_restore._verify_restored_data(copy, "0" * 64)

    def test_backup_cancel_invalid_request_preserves_marker(self):
        marker = paths.data_dir() / MARKER
        marker.write_text("{", encoding="utf-8")
        before = self._digest()
        with self.assertRaises(ValueError):
            backup_restore.cancel_restore()
        self.assertEqual(marker.read_text(encoding="utf-8"), "{")
        self.assertEqual(self._digest(), before)

    def test_db_missing_schema_version_is_legacy(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE app_meta(key TEXT,value TEXT)")
            self.assertIsNone(db.read_schema_version(conn))

    def test_db_missing_report_editor_snapshot(self):
        with closing(db.connect()) as conn:
            with self.assertRaisesRegex(ValueError, "Отчет не найден"):
                db.read_report_editor_snapshot(conn, 999999)

    def test_db_schema_upgrade_without_backup_refuses_to_write(self):
        db.execute("UPDATE app_meta SET value='12' WHERE key='schema_version'")
        before = self._digest()
        with patch.object(db, "make_backup", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "копию"):
                db.init_db()
        self.assertEqual(self._digest(), before)

    def test_unknown_report_storage_section_is_rejected(self):
        with closing(db.connect()) as conn:
            with self.assertRaisesRegex(ValueError, "Unknown report section"):
                report_storage.sync_report_rows(conn, "invalid", self.report, [])

    def test_missing_template_save_rejected(self):
        with closing(db.connect()) as conn:
            with self.assertRaisesRegex(ValueError, "не существует"):
                template_storage.save_template(conn, 999999, WORK, CONTENT, "", [])

    def test_signing_missing_report_invalid_date_and_changed_context(self):
        with self.assertRaisesRegex(ValueError, "Отчет не найден"):
            report_signing.save_selection(999999, DAY, [1])
        with closing(db.connect()) as conn:
            with self.assertRaisesRegex(ValueError, "дату подписания"):
                report_signing.available_people(conn, {}, "invalid")
        with self.assertRaisesRegex(ValueError, "Отчет изменился"):
            report_signing.save_selection(self.report, DAY, [1], expected_context={})

    def test_signing_empty_image_is_not_encoded(self):
        self.assertIsNone(report_signing._encoded_image({}))
        self.assertIsNone(report_signing._encoded_image({"content": b""}))

    def test_bulk_missing_company_work_section_and_house(self):
        inputs = self._inputs()
        before = self._digest()
        no_work = dict(inputs, work_id=999999)
        no_house = dict(inputs, house_ids=[999999])
        bad_mode = dict(inputs, mode="invalid")
        bad_year = dict(inputs, year=1999)
        with closing(db.connect()) as conn:
            with self.assertRaisesRegex(ValueError, "не существует"):
                bulk.build_plan(conn, no_work)
            with self.assertRaisesRegex(ValueError, "Список домов изменился"):
                bulk.build_plan(conn, no_house)
            with self.assertRaisesRegex(ValueError, "способ расчета"):
                bulk.validate_inputs(bad_mode)
            with self.assertRaisesRegex(ValueError, "отчетный год"):
                bulk.validate_inputs(bad_year)
        self.assertEqual(self._digest(), before)

    def test_bulk_unrecognized_section_in_existing_work(self):
        inputs = self._inputs()
        db.execute("UPDATE work_items SET category='Учебный раздел' WHERE id=?", (inputs["work_id"],))
        with closing(db.connect()) as conn:
            with self.assertRaisesRegex(ValueError, "раздел формы"):
                bulk.build_plan(conn, inputs)

    def test_bulk_nonfinite_house_area_rejected(self):
        inputs = self._inputs()
        db.execute("UPDATE houses SET total_area=? WHERE id=?", (float("inf"), self.house))
        with closing(db.connect()) as conn:
            with self.assertRaisesRegex(ValueError, "площадь"):
                bulk.build_plan(conn, inputs)

    def test_bulk_decimal_exception_translated(self):
        inputs = bulk.validate_inputs(self._inputs())
        rows = [{"action": "insert", "area": "100"}]
        with patch.object(bulk, "_calculate_row", side_effect=InvalidOperation):
            with self.assertRaisesRegex(ValueError, "диапазон"):
                bulk._calculate_rows(inputs, rows)

    def test_bulk_preview_invalidated_when_work_removed(self):
        inputs = self._inputs()
        with closing(db.connect()) as conn:
            preview = bulk.build_plan(conn, inputs)
        db.execute("UPDATE work_items SET is_active=0 WHERE id=?", (inputs["work_id"],))
        before = self._digest()
        with closing(db.connect()) as conn:
            with self.assertRaises(bulk.OutdatedPreview):
                bulk.apply_plan(conn, preview)
            self.assertFalse(conn.in_transaction)
        self.assertEqual(self._digest(), before)


class RareUIBranches(unittest.TestCase):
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

    def _page(self, cls):
        page = cls()
        self.addCleanup(self._dispose, page)
        return page

    def _dispose(self, page):
        if isinstance(page, app.MainWindow):
            for timer in (page.timer, page.context_timer, page._layout_timer, page.reports_tab._autosave_timer):
                timer.stop()
        elif isinstance(page, ReportsTab):
            page._autosave_timer.stop()
        page.close()
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.qt.processEvents()

    def _reports(self):
        page = self._page(ReportsTab)
        page.company_filter.setCurrentIndex(page.company_filter.findData(self.company))
        page.house_filter.setCurrentIndex(page.house_filter.findData(self.house))
        page.year_filter.setValue(2025)
        self.assertEqual(page.current_id, self.report)
        return page

    def _worklist_dialog(self):
        file = self.root / "synthetic.db"
        synthetic_source(file)
        assistant_source.synchronize(file, save_path=True)
        company = db.row("SELECT id FROM companies WHERE assistant_source_id='uo-example'")[0]
        house = db.row("SELECT id FROM houses WHERE assistant_source_id='house-example'")[0]
        report = db.create_report(company, house, 2025)
        return self._page(lambda: assistant_work_list_ui.AssistantWorkListDialog(report))

    def test_report_review_read_failure_disables_export(self):
        page = self._reports()
        with patch.object(db, "load_report_bundle", side_effect=sqlite3.OperationalError(BUSY)):
            self.assertIsNone(page.run_review())
        self.assertTrue(page._review_dirty)
        self.assertIsNone(page._review_snapshot)
        self.assertIn(BUSY, page.review_status.text())

    def test_report_review_without_selection(self):
        page = self._reports()
        page.year_filter.setValue(2026)
        self.assertIsNone(page.current_id)
        self.assertIsNone(page.run_review())
        self.assertIn("выберите отчет", page.review_status.text())

    def test_report_export_review_read_failure_is_not_exported(self):
        page = self._reports()
        page.run_review()
        with patch.object(db, "load_report_bundle", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(reports_ui, "export_xlsx") as export:
            page.export("xlsx")
        self.assertTrue(page._review_dirty)
        export.assert_not_called()

    def test_report_export_second_read_failure_is_not_exported(self):
        page = self._reports()
        page.run_review()
        with patch.object(db, "load_report_bundle", side_effect=OSError(BUSY)):
            self.assertIsNone(page._checked_export_bundle(self.report))
        self.assertTrue(page._review_dirty)

    def test_report_export_rejects_review_for_different_report(self):
        page = self._reports()
        page.run_review()
        _, fingerprint, result = page._review_snapshot
        page._review_snapshot = (999999, fingerprint, result)
        self.assertIsNone(page._reviewed_export_id())
        self.assertTrue(page._review_dirty)

    def test_report_invalid_review_errors_block_export(self):
        page = self._reports()
        page.run_review()
        rid, fingerprint, result = page._review_snapshot
        page._review_snapshot = (rid, fingerprint, dict(result, errors=[BUSY]))
        with patch.object(QMessageBox, "question") as question:
            self.assertIsNone(page._reviewed_export_id())
        question.assert_not_called()
        self.assertIn("Экспорт заблокирован", page.review_status.text())

    def test_report_cancel_warning_does_not_export(self):
        page = self._reports()
        page.run_review()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No), \
             patch.object(reports_ui, "export_xlsx") as export:
            page.export("xlsx")
        export.assert_not_called()

    def test_report_creation_dialog_failure_is_handled(self):
        page = self._reports()
        with patch.object(reports_ui, "CreateReportDialog", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.create_report()
        warning.assert_called_once()
        self.assertEqual(page.current_id, self.report)

    def test_report_creation_retries_after_write_failure(self):
        page = self._reports()
        dialog = Mock()
        dialog.exec.side_effect = [QDialog.Accepted, QDialog.Rejected]
        dialog.values.return_value = (2026, "2026-01-01", "2026-12-31", False)
        with patch.object(db, "create_report", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            self.assertIsNone(page._create_from_dialog(dialog, self.company, self.house))
        warning.assert_called_once()
        self.assertEqual(dialog.exec.call_count, 2)
        self.assertEqual(page.current_id, self.report)

    def test_report_creation_context_changed_before_confirmation(self):
        page = self._reports()
        dialog = Mock()
        dialog.exec.return_value = QDialog.Accepted
        dialog.values.return_value = (2026, "2026-01-01", "2026-12-31", False)
        with patch.object(db, "create_report") as create:
            self.assertIsNone(page._create_from_dialog(dialog, self.company, 999999))
        create.assert_not_called()

    def test_report_reference_deleted_after_selection(self):
        page = self._reports()
        with patch.object(reports_ui, "AddFromReferenceDialog") as factory, \
             patch.object(QMessageBox, "warning") as warning:
            factory.return_value.exec.return_value = QDialog.Accepted
            factory.return_value.selected_id = 999999
            page.add_from_reference(CONTENT)
        warning.assert_called_once()
        self.assertEqual(page.content_table.rowCount(), 0)

    def test_report_import_dialog_read_failure(self):
        page = self._reports()
        with patch.object(assistant_work_list_ui, "AssistantWorkListDialog",
                          side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.import_assistant_work_list()
        warning.assert_called_once()
        self.assertEqual(page.current_id, self.report)

    def test_report_section_navigation_save_failure_keeps_section(self):
        page = self._reports()
        before = page.report_tabs.currentIndex()
        with patch.object(page, "flush_autosave", side_effect=ValueError(BUSY)):
            page._go_to_report_section(1)
        self.assertEqual(page.report_tabs.currentIndex(), before)

    def test_worklist_apply_disabled_does_not_read_source(self):
        dialog = self._worklist_dialog()
        self.assertFalse(dialog.apply_button.isEnabled())
        with patch.object(assistant_work_list_ui, "apply_selected") as apply:
            dialog._apply()
        apply.assert_not_called()

    def test_worklist_repair_confirmation_cancel(self):
        dialog = self._worklist_dialog()
        choice = dialog.choices[1]
        choice.setCurrentIndex(choice.findData(imports.REPAIR))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No), \
             patch.object(assistant_work_list_ui, "apply_selected") as apply:
            dialog._apply()
        apply.assert_not_called()
        self.assertIsNone(dialog.import_result)

    def test_worklist_repair_confirmation_changed_selection_aborts(self):
        dialog = self._worklist_dialog()
        choice = dialog.choices[1]
        choice.setCurrentIndex(choice.findData(imports.REPAIR))

        def change(*_args):
            choice.setCurrentIndex(choice.findData(imports.SKIP))
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=change), \
             patch.object(QMessageBox, "warning") as warning, \
             patch.object(assistant_work_list_ui, "apply_selected") as apply:
            dialog._apply()
        warning.assert_called_once()
        apply.assert_not_called()
        self.assertIsNone(dialog.import_result)

    def test_worklist_apply_failure_keeps_selection_for_retry(self):
        dialog = self._worklist_dialog()
        choice = dialog.choices[0]
        choice.setCurrentIndex(choice.findData(imports.CONTENT))
        with patch.object(assistant_work_list_ui, "apply_selected", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            dialog._apply()
        warning.assert_called_once()
        self.assertTrue(dialog.apply_button.isEnabled())
        self.assertEqual(choice.currentData(), imports.CONTENT)

    def test_backup_check_without_selection(self):
        page = self._page(BackupsTab)
        page.archive_list.setCurrentRow(-1)
        with patch("src.uk728.backups_ui.verify_backup") as verify:
            page.check_backup()
        verify.assert_not_called()

    def test_backup_selected_invalid_copy_disables_restore(self):
        copy = paths.make_backup("manual")
        page = self._page(BackupsTab)
        page.archive_list.setCurrentRow(0)
        with patch("src.uk728.backups_ui.verify_backup", side_effect=ValueError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.check_backup()
        warning.assert_called_once()
        self.assertTrue(page._check_failed)
        self.assertFalse(page.restore_button.isEnabled())
        self.assertTrue(copy.exists())

    def test_backup_confirm_invalid_copy_never_stages(self):
        page = self._page(BackupsTab)
        with patch.object(QMessageBox, "warning") as warning, \
             patch("src.uk728.backups_ui.stage_restore") as stage:
            page._confirm_restore(self.root / "absent.db")
        warning.assert_called_once()
        stage.assert_not_called()

    def test_backup_cancel_invalid_request_preserves_original_marker(self):
        marker = paths.data_dir() / MARKER
        marker.write_text("{", encoding="utf-8")
        page = self._page(BackupsTab)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            page.cancel_pending()
        self.assertEqual(marker.read_text(encoding="utf-8"), "{")

    def test_backup_quarantine_failure_is_recoverable(self):
        marker = paths.data_dir() / MARKER
        marker.write_text("{", encoding="utf-8")
        page = self._page(BackupsTab)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch("src.uk728.backups_ui.quarantine_invalid_restore_request", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.cancel_pending()
        warning.assert_called_once()
        self.assertTrue(marker.exists())

    def test_main_window_context_failure_hides_stale_next_action(self):
        window = self._page(app.MainWindow)
        window._next_page = 3
        window.page_header.next_button.show()
        with patch.object(window, "_refresh_sidebar_company", side_effect=OSError(BUSY)):
            window.refresh_context()
        self.assertIsNone(window._next_page)
        self.assertTrue(window.page_header.next_button.isHidden())

    def test_main_window_runtime_context_failure_hides_stale_next_action(self):
        window = self._page(app.MainWindow)
        window._next_page = 3
        with patch.object(window, "_refresh_sidebar_company", side_effect=RuntimeError(BUSY)):
            window.refresh_context()
        self.assertIsNone(window._next_page)
        self.assertTrue(window.page_header.next_button.isHidden())

    def test_main_window_failed_automatic_backup_marks_error(self):
        window = self._page(app.MainWindow)
        with patch.object(app, "make_backup", side_effect=OSError(BUSY)):
            window.auto_backup()
        self.assertEqual(window.page_header.save_status.property("state"), "error")
        self.assertIn(BUSY, window.statusBar().currentMessage())

    def test_main_window_invalid_navigation_indices_are_ignored(self):
        window = self._page(app.MainWindow)
        before = window.tabs.currentIndex()
        for index in (-1, window.tabs.count()):
            window.navigate(index)
        self.assertEqual(window.tabs.currentIndex(), before)

    def test_optional_suggestion_query_failure_keeps_explicit_choices(self):
        with patch.object(db, "rows", side_effect=sqlite3.OperationalError(BUSY)):
            self.assertEqual(ui_editors.distinct_texts("work_items", "unit", ["шт.", "ШТ.", ""]), ["шт."])

    def test_shared_row_get_missing_sqlite_field_returns_default(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT 1 AS value").fetchone()
            self.assertEqual(ui_editors.row_get(row, "absent", 42), 42)


if __name__ == "__main__":
    unittest.main()

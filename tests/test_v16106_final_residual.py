"""Acceptance checks for the remaining reachable error branches."""
from contextlib import closing
from decimal import Decimal
import sqlite3
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QDialog, QMessageBox, QMainWindow

from src.uk728 import (
    app, assistant_source, assistant_work_list, backup_restore, backups_ui, db,
    mass_apply_logic, paths, reports_ui, signatories, signing_store,
    ui_editors,
)
from src.uk728.backups_ui import BackupsTab
from src.uk728.directory_ui import CategoriesTab
from src.uk728.property_ui import CompaniesTab, HousesTab
from src.uk728.templates_ui import TemplatesTab
from src.uk728.signatories import SignatoryListDialog
from audit_final_fixture import FinalFixture, BUSY, NAME, NOTES, WORK
from test_v16106_defensive_branches import ink_image


class FinalResidualStorageTests(FinalFixture, unittest.TestCase):
    def test_underflow_and_large_claim_are_rejected_in_editor(self):
        for raw, label in (("1e-400", "малое"), ("9007199254740992", "большое")):
            with self.subTest(raw=raw):
                self.assertIn(label, ui_editors.numeric_error(raw, "Количество", whole=True))
        self.assertIsNone(ui_editors.numeric_error("9007199254740991", "Количество", whole=True))

    def test_source_area_uses_local_nonresidential_component(self):
        house = {"id": "synthetic", "total_area": None, "residential_area": 50,
                 "non_residential_area": None}
        existing = {"total_area": 60, "residential_area": 40, "non_residential_area": 20}
        self.assertEqual(assistant_source._effective_house_total(house, existing), 70)

    def test_explicit_skip_selection_never_writes_or_creates_backup(self):
        imports = assistant_work_list
        report_id = self.make_report()
        candidate = imports.Candidate("synthetic", "", WORK, "шт.", Decimal(1),
                                      Decimal(1), Decimal(1))
        preview = imports.Preview(report_id, 2025, "synthetic", self.root / "absent.db",
                                  "synthetic", "", "", "", (candidate,))
        before = self.digest()
        with patch.object(imports, "_verify_source") as source, \
             patch.object(imports, "make_backup") as backup:
            result = imports.apply_selected(preview, {"synthetic": (imports.SKIP, "")})
        source.assert_not_called()
        backup.assert_not_called()
        self.assertEqual(result, imports.ImportResult())
        self.assertEqual(self.digest(), before)

    def test_ambiguous_bulk_rows_are_not_overwritten(self):
        inputs = {"company_id": self.company, "override_manual": True,
                  "update_existing": True, "create_missing": True}
        reports = [{"company_id": self.company, "status": "Черновик"}]
        existing = {"is_manual": 0}
        result = mass_apply_logic._choose_action(inputs, reports, self.make_report(),
                                                [existing, dict(existing)], existing)
        self.assertEqual(result, "skip_ambiguous")

    def test_seed_defaults_preserves_existing_categories_works_and_templates(self):
        self.category()
        self.work()
        self.template()
        before = self.digest()
        with closing(db.connect()) as conn, conn:
            db.seed_defaults(conn)
        self.assertEqual(self.digest(), before)

    def test_integrity_check_result_is_not_ignored(self):
        copy = paths.make_backup("manual")
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = ("synthetic integrity failure",)
        before = self.digest()
        with patch.object(backup_restore, "_read_only", return_value=conn):
            with self.assertRaisesRegex(ValueError, "целостности"):
                backup_restore.verify_backup(copy)
        conn.close.assert_called_once()
        self.assertEqual(self.digest(), before)

    def test_backup_digest_rejects_bad_integrity_result(self):
        copy = paths.make_backup("manual")
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = ("synthetic integrity failure",)
        with patch.object(paths.sqlite3, "connect", return_value=conn):
            with self.assertRaisesRegex(sqlite3.DatabaseError, "integrity"):
                paths._logical_digest(copy, require_integrity=True)
        conn.close.assert_called_once()

    def test_failed_snapshot_integrity_does_not_publish_backup(self):
        before = self.digest()
        folder = paths.data_dir() / "backups"
        names = set(folder.iterdir())
        source = Mock()
        destination = Mock()
        destination.execute.return_value.fetchone.return_value = ("synthetic integrity failure",)
        with patch.object(paths.sqlite3, "connect", side_effect=[source, destination]), \
             patch.object(paths, "finalize_standalone_copy"):
            with self.assertRaisesRegex(RuntimeError, "целостности"):
                paths.make_backup("manual")
        self.assertEqual(set(folder.iterdir()), names)
        self.assertEqual(self.digest(), before)
        source.close.assert_called_once()
        destination.close.assert_called_once()

    def test_pending_logical_digest_mismatch_rejects_restore(self):
        copy = paths.make_backup("manual")
        record = {"sha256": backup_restore._sha256(copy),
                  "summary": {"logical_digest": "0" * 64}}
        before = self.digest()
        with self.assertRaisesRegex(ValueError, "изменена"):
            backup_restore._verify_pending_snapshot(copy, record)
        self.assertEqual(self.digest(), before)

    def test_signatory_owner_arguments_must_be_unambiguous(self):
        before = self.digest()
        for owner in ({}, {"company_id": self.company, "house_id": self.house}):
            with self.subTest(owner=owner):
                with self.assertRaises(ValueError):
                    signatories.save_local_signatory({"full_name": NAME}, **owner)
                with self.assertRaises(ValueError):
                    SignatoryListDialog(**owner)
        self.assertEqual(self.digest(), before)


class FinalResidualInterfaceTests(FinalFixture, unittest.TestCase):
    def test_template_invalid_section_keeps_existing_data(self):
        ident = self.template()
        page = self.page(TemplatesTab)
        page.category.setCurrentText("Неизвестный раздел")
        before = self.digest()
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)
        self.assertEqual(page.current_id, ident)

    def test_failed_form_commit_blocks_refresh_on_all_editors(self):
        self.category()
        self.template()
        for cls in (CompaniesTab, HousesTab, CategoriesTab, TemplatesTab):
            page = self.page(cls)
            before = self.digest()
            with self.subTest(editor=cls.__name__), \
                 patch.object(page, "_commit_form_before_load", return_value=False), \
                 patch.object(db, "named_rows") as named, \
                 patch.object(db, "rows") as rows:
                page.refresh()
                if cls is HousesTab:
                    page.reload()
                named.assert_not_called()
                rows.assert_not_called()
            self.assertEqual(self.digest(), before)

    def test_category_delete_backup_refusal_keeps_record_active(self):
        ident = self.category()
        page = self.page(CategoriesTab)
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch("src.uk728.directory_ui.make_backup", return_value=None), \
             patch.object(QMessageBox, "warning") as warning:
            page.delete_category()
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)
        self.assertEqual(page.current_id, ident)

    def test_house_combined_area_overflow_is_rejected_without_write(self):
        page = self.page(HousesTab)
        page.residential_area.setText("1e308")
        page.non_residential_area.setText("1e308")
        before = self.digest()
        self.assertEqual(page.area.text(), "Переполнение")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertIsNone(page._house_area_values())
            self.assertFalse(page.save(refresh_after=False))
        self.assertEqual(warning.call_count, 2)
        self.assertEqual(self.digest(), before)

    def test_house_company_filter_read_error_restores_previous_selection(self):
        other = db.execute("INSERT INTO companies(name) VALUES(?)", (WORK,))
        page = self.page(HousesTab)
        page.company_filter.setCurrentIndex(page.company_filter.findData(self.company))
        before = self.digest()
        with patch.object(page, "refresh", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.company_filter.setCurrentIndex(page.company_filter.findData(other))
        warning.assert_called_once()
        self.assertEqual(page.company_filter.currentData(), self.company)
        self.assertEqual(page.current_id, self.house)
        self.assertEqual(self.digest(), before)

    def test_company_conflict_reload_failure_retains_unsaved_form(self):
        page = self.page(CompaniesTab)
        page.notes.setPlainText(NOTES)
        db.execute("UPDATE companies SET notes='synthetic concurrent edit' WHERE id=?",
                   (self.company,))
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(page, "refresh", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save_manually())
        warning.assert_called_once()
        self.assertTrue(page.has_unsaved_changes())
        self.assertEqual(page.notes.toPlainText(), NOTES)
        self.assertEqual(self.digest(), before)

    def test_report_manual_conflict_cannot_discard_later_edit(self):
        page = self.reports()
        page.notes.setPlainText(NOTES)
        db.execute("UPDATE reports SET notes='synthetic concurrent edit' WHERE id=?",
                   (self.report,))
        before = self.digest()

        def change(*_args):
            page.notes.setPlainText(WORK)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=change):
            page.save_manually()
        self.assertTrue(page._dirty_report)
        self.assertEqual(page.notes.toPlainText(), WORK)
        self.assertEqual(self.digest(), before)

    def test_report_review_invalid_number_focuses_actual_field(self):
        page = self.reports()
        page.claim_pret.setText("invalid")
        before = self.digest()
        self.assertIsNone(page.run_review())
        self.assertEqual(page.report_tabs.currentIndex(), 4)
        self.assertTrue(page._dirty_report)
        self.assertEqual(self.digest(), before)

    def test_readonly_signatory_without_image_never_opens_picker(self):
        ident = self.person()
        db.execute("UPDATE signatories SET assistant_source_id='synthetic' WHERE id=?", (ident,))
        card = self.page(lambda: SignatoryListDialog(company_id=self.company))
        before = self.digest()
        with patch.object(signatories.QFileDialog, "getOpenFileName") as picker:
            card._edit_image("signature")
        picker.assert_not_called()
        self.assertFalse(card.signature_button.isEnabled())
        self.assertEqual(self.digest(), before)

    def test_readonly_signature_can_be_viewed_but_not_saved(self):
        ident = self.person()
        signing_store.save_signature(ident, ink_image())
        db.execute("UPDATE signatories SET assistant_source_id='synthetic' WHERE id=?", (ident,))
        card = self.page(lambda: SignatoryListDialog(company_id=self.company))
        before = self.digest()
        with patch.object(signatories, "ActImageDialog") as factory, \
             patch.object(signing_store, "save_signature") as save:
            factory.return_value.exec.return_value = QDialog.Accepted
            factory.return_value.windowTitle.return_value = "Учебное изображение"
            card._edit_image("signature")
        factory.return_value.save_button.hide.assert_called_once()
        save.assert_not_called()
        self.assertEqual(self.digest(), before)

    def test_restore_cancel_read_error_does_not_remove_request(self):
        source = paths.make_backup("manual")
        backup_restore.stage_restore(source)
        page = self.page(BackupsTab)
        before = self.digest()
        original = backup_restore.pending_restore()
        with patch.object(backups_ui, "pending_restore", side_effect=[OSError(BUSY), original]), \
             patch.object(QMessageBox, "warning") as warning, \
             patch.object(backups_ui, "cancel_restore") as cancel:
            page.cancel_pending()
        warning.assert_called_once()
        cancel.assert_not_called()
        self.assertEqual(backup_restore.pending_restore(), original)
        self.assertEqual(self.digest(), before)

    def test_restore_cancel_rejects_replaced_request(self):
        source = paths.make_backup("manual")
        backup_restore.stage_restore(source)
        page = self.page(BackupsTab)
        before = self.digest()
        original = backup_restore.pending_restore()
        altered = dict(original, sha256="0" * 64)
        with patch.object(backups_ui, "pending_restore", side_effect=[original, altered, original]), \
             patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(QMessageBox, "warning") as warning, \
             patch.object(backups_ui, "cancel_restore") as cancel:
            page.cancel_pending()
        warning.assert_called_once()
        cancel.assert_not_called()
        self.assertEqual(backup_restore.pending_restore(), original)
        self.assertEqual(self.digest(), before)

    def test_unrecognized_saved_theme_defaults_to_light(self):
        settings = Mock()
        settings.value.return_value = "invalid-theme"
        with patch.object(app, "QSettings", return_value=settings):
            window = self.page(app.MainWindow)
        self.assertEqual(window._theme, "light")

    def test_main_context_does_not_follow_absent_company(self):
        window = self.page(app.MainWindow)
        window._active_company_id = 999999
        before = window.company_tab.current_id
        window._apply_company_context(window.company_tab)
        self.assertEqual(window.company_tab.current_id, before)
        window._apply_company_context(window.backups_tab)
        self.assertEqual(window._active_company_id, 999999)

    def test_report_empty_or_partial_export_results_keep_valid_files(self):
        page = self.reports()
        path = self.root / "synthetic.xlsx"
        path.write_bytes(b"synthetic export")
        message = Mock()
        open_button, close_button = Mock(), Mock()
        message.addButton.side_effect = [open_button, close_button]
        message.clickedButton.return_value = open_button
        with patch.object(reports_ui, "QMessageBox") as factory, \
             patch.object(reports_ui.QDesktopServices, "openUrl", return_value=False):
            factory.return_value = message
            page._show_export_result([("Excel", path)], [("PDF", BUSY)])
            factory.warning.assert_called_once()
        self.assertTrue(path.is_file())
        self.assertIn("успешно — 1", page.export_result.text())
        self.assertIn("ошибок — 1", page.export_result.text())

    def test_message_from_plain_qmainwindow_does_not_require_callback(self):
        window = self.page(QMainWindow)
        page = ui_editors.BaseTab(window)
        window.setCentralWidget(page)
        page.msg(NOTES)
        self.assertEqual(window.statusBar().currentMessage(), NOTES)


if __name__ == "__main__":
    unittest.main()

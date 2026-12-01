"""Final fault matrix for persistence, archive and startup boundaries."""
from contextlib import closing
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QMessageBox

from src.uk728 import (
    app, assistant_source, assistant_work_list, backup_restore, backups_ui, db,
    exporters, mass_apply_logic, paths, signing_export, report_signing, signatories,
    signing_store,
)
from src.uk728.backups_ui import BackupsTab
from test_v1617_worklist_import import synthetic_source
from test_v16106_defensive_branches import ink_image
from audit_final_fixture import FinalFixture, BUSY, NAME, CONTENT, DAY, WORK


class FinalStorageTests(FinalFixture, unittest.TestCase):
    def test_backup_does_not_accept_live_wal_as_standalone(self):
        path = paths.db_path()
        with closing(db.connect()) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            with self.assertRaisesRegex(sqlite3.DatabaseError, "standalone"):
                paths._logical_digest(path, require_integrity=True)
        self.assertIsNotNone(paths.make_backup("manual"))

    def test_backup_rotation_locked_file_does_not_remove_manual_guard(self):
        self.assertIsNotNone(paths.make_backup("auto"))
        auto = next((paths.data_dir() / "backups").glob("reporting_728_auto_*.db"))
        guard = paths.make_backup("manual")
        original = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == auto:
                raise PermissionError(BUSY)
            return original(path, *args, **kwargs)

        with patch.object(Path, "unlink", new=unlink):
            paths.cleanup_backups(max_files=0)
        self.assertTrue(auto.is_file())
        self.assertTrue(guard.is_file())

    def test_restore_snapshot_changed_during_copy_rolls_back_staging(self):
        source = paths.make_backup("manual")
        original = backup_restore.verify_backup
        before = self.digest()
        archive = set((paths.data_dir() / "backups").iterdir())

        def verify(path, **kwargs):
            result = original(path, **kwargs)
            if path != source and kwargs.get("include_digest"):
                result["logical_digest"] = "0" * 64
            return result

        with patch.object(backup_restore, "verify_backup", side_effect=verify):
            with self.assertRaisesRegex(ValueError, "изменилась"):
                backup_restore.stage_restore(source)
        self.assertEqual(self.digest(), before)
        self.assertEqual(set((paths.data_dir() / "backups").iterdir()), archive)
        self.assertIsNone(backup_restore.pending_restore())

    def test_backup_partial_unique_index_is_not_full_constraint(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript("CREATE TABLE sample(a INTEGER,b INTEGER);"
                               "CREATE UNIQUE INDEX full_key ON sample(a);"
                               "CREATE UNIQUE INDEX partial_key ON sample(b) WHERE b>0;"
                               "CREATE INDEX ordinary_key ON sample(a,b);")
            self.assertEqual(backup_restore._unique_keys(conn, "sample"), {("a",)})

    def test_seed_category_returns_existing_identity(self):
        with closing(db.connect()) as conn, conn:
            first = db._insert_category(conn, NAME, CONTENT, "шт.")
            second = db._insert_category(conn, NAME, CONTENT, "шт.")
            self.assertEqual(first, second)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM work_categories").fetchone()[0], 1)

    def test_report_export_bundle_must_belong_to_requested_report(self):
        ident = self.make_report()
        bundle = db.load_report_bundle(ident)
        with self.assertRaisesRegex(ValueError, "другому отчету"):
            exporters._export_bundle(ident + 1, bundle)

    def test_signer_position_is_rendered_only_when_permitted(self):
        ident = self.make_report()
        signer = signatories.save_local_signatory(
            {"full_name": NAME, "position": WORK, "basis_kind": "Устав", "valid_from": DAY},
            company_id=self.company)
        report_signing.save_selection(ident, DAY, [signer])
        elements = signing_export.signing_elements(db.load_report_bundle(ident))
        self.assertTrue(any(WORK in text for text, _ in elements))
        report_signing.save_selection(ident, DAY, [signer], privacy="all_identity")
        elements = signing_export.signing_elements(db.load_report_bundle(ident))
        self.assertFalse(any(WORK in text or NAME in text for text, _ in elements))

    def test_bulk_actions_protect_manual_and_existing_rows(self):
        existing = {"is_manual": 1}
        reports = [{"company_id": self.company, "status": "Черновик"}]
        inputs = {"company_id": self.company, "override_manual": True,
                  "update_existing": False, "create_missing": False}
        self.assertEqual(mass_apply_logic._choose_action(inputs, reports, 1, [existing], existing),
                         "skip_exists")
        inputs["update_existing"] = True
        self.assertEqual(mass_apply_logic._choose_action(inputs, reports, 1, [existing], existing),
                         "update")

    def test_source_linked_house_moves_only_without_existing_reports(self):
        source = self.root / "synthetic-source.db"
        synthetic_source(source)
        assistant_source.synchronize(source, save_path=True)
        before = db.row("SELECT id,company_id FROM houses WHERE assistant_source_id='house-example'")
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("INSERT INTO management_organizations VALUES(?,?,?)",
                         ("other-example", WORK, "0"))
            conn.execute("UPDATE houses SET organization_id='other-example' WHERE id='house-example'")
        data = source.read_bytes()
        assistant_source.synchronize(source, save_path=True)
        after = db.row("SELECT id,company_id FROM houses WHERE assistant_source_id='house-example'")
        self.assertEqual(before["id"], after["id"])
        self.assertNotEqual(before["company_id"], after["company_id"])
        self.assertEqual(source.read_bytes(), data)

    def test_source_local_component_combines_with_new_source_component(self):
        house = {"id": "synthetic", "total_area": None, "residential_area": None,
                 "non_residential_area": 20}
        existing = {"total_area": 70, "residential_area": 50, "non_residential_area": None}
        self.assertEqual(assistant_source._effective_house_total(house, existing), 70)

    def test_worklist_selected_invalid_candidate_rejected(self):
        source = self.root / "synthetic-source.db"
        synthetic_source(source)
        assistant_source.synchronize(source, save_path=True)
        company = db.row("SELECT id FROM companies WHERE assistant_source_id='uo-example'")[0]
        house = db.row("SELECT id FROM houses WHERE assistant_source_id='house-example'")[0]
        ident = db.create_report(company, house, 2025)
        preview = assistant_work_list.read_preview(ident)
        selections = {"item-invalid": (assistant_work_list.CONTENT, "шт.")}
        before = self.digest()
        with self.assertRaisesRegex(assistant_work_list.WorkListImportError, "ошибочные"):
            assistant_work_list.apply_selected(preview, selections)
        self.assertEqual(self.digest(), before)


class FinalArchiveAndStartupTests(FinalFixture, unittest.TestCase):
    def test_archive_manual_copy_without_live_database_reports_failure(self):
        page = self.page(BackupsTab)
        with patch.object(backups_ui, "make_backup", return_value=None), \
             patch.object(QMessageBox, "warning") as warning:
            page.backup_now()
        warning.assert_called_once()
        self.assertEqual(page.archive_list.count(), 0)

    def test_restore_stage_failure_keeps_live_database_and_archive(self):
        source = paths.make_backup("manual")
        page = self.page(BackupsTab)
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(backups_ui, "stage_restore", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page._confirm_restore(source)
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)
        self.assertIsNone(backup_restore.pending_restore())

    def test_restore_stage_succeeds_despite_archive_refresh_failure(self):
        source = paths.make_backup("manual")
        page = self.page(BackupsTab)
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(page, "refresh", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning, \
             patch.object(QMessageBox, "information") as info:
            page._confirm_restore(source)
        warning.assert_called_once()
        info.assert_called_once()
        self.assertIsNotNone(backup_restore.pending_restore())
        self.assertTrue(page.cancel_button.isEnabled())
        self.assertEqual(self.digest(), before)

    def test_restore_cancel_after_commit_refresh_failure_updates_controls(self):
        source = paths.make_backup("manual")
        backup_restore.stage_restore(source)
        page = self.page(BackupsTab)
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(page, "refresh", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.cancel_pending()
        warning.assert_called_once()
        self.assertIsNone(backup_restore.pending_restore())
        self.assertFalse(page.cancel_button.isEnabled())
        self.assertEqual(self.digest(), before)

    def test_restore_quarantine_after_commit_refresh_failure_is_not_fatal(self):
        marker = paths.data_dir() / ".restore_request.json"
        marker.write_text("{", encoding="utf-8")
        page = self.page(BackupsTab)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(page, "refresh", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.cancel_pending()
        warning.assert_called_once()
        self.assertFalse(marker.exists())
        archived = list(paths.data_dir().glob(".restore_request_invalid_*.json"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0].read_text(encoding="utf-8"), "{")

    def test_main_sync_saved_but_reload_failed_is_distinguished(self):
        window = self.page(app.MainWindow)
        page = window.backups_tab
        result = Mock(organizations=1, houses=1, signatories=0,
                      new_organizations=1, new_houses=1, unchanged=False,
                      missing_area=1, missing_management_start=1)
        with patch.object(window, "save_before_assistant_sync", return_value=True), \
             patch.object(assistant_source, "synchronize", return_value=result), \
             patch.object(window, "reload_after_assistant_sync", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page._apply_assistant_sync()
        warning.assert_called_once()
        self.assertIn("сохранена", page.assistant_summary.text())

    def test_source_sync_missing_date_and_area_are_reported(self):
        page = self.page(BackupsTab)
        result = Mock(organizations=1, houses=1, signatories=0,
                      new_organizations=0, new_houses=0, unchanged=True,
                      missing_area=1, missing_management_start=1)
        with patch.object(assistant_source, "synchronize", return_value=result):
            page._apply_assistant_sync()
        text = page.assistant_summary.text()
        self.assertIn("отсутствует общая площадь", text)
        self.assertIn("не указана дата начала", text)
        self.assertIn("Изменений", text)

    def test_source_sync_failure_never_reloads_main_window(self):
        window = self.page(app.MainWindow)
        with patch.object(window, "save_before_assistant_sync", return_value=True), \
             patch.object(assistant_source, "synchronize", side_effect=OSError(BUSY)), \
             patch.object(window, "reload_after_assistant_sync") as reload, \
             patch.object(QMessageBox, "warning") as warning:
            window.backups_tab._apply_assistant_sync()
        warning.assert_called_once()
        reload.assert_not_called()

    def test_corrupt_signature_settings_disable_image_actions(self):
        ident = self.person()
        image = ink_image()
        signing_store.save_signature(ident, image)
        db.execute("UPDATE signatory_images SET settings='{' WHERE person_id=?", (ident,))
        card = self.page(lambda: signatories.SignatoryListDialog(company_id=self.company))
        self.assertFalse(card.signature_button.isEnabled())
        self.assertFalse(card.remove_signature_button.isEnabled())
        self.assertIn("Не удалось прочитать", card.image_info.text())
        # Replacing the settings through the storage API restores access.
        signing_store.save_signature(ident, image)
        card._update_image_actions()
        self.assertTrue(card.signature_button.isEnabled())
        self.assertTrue(card.remove_signature_button.isEnabled())


if __name__ == "__main__":
    unittest.main()

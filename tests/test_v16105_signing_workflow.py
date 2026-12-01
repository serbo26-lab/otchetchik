"""GUI workflow with synthetic images and no real personal data."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tempfile
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from src.uk728 import db, paths, report_signing, signatories, signing_store
from src.uk728.act_image_dialog import ActImageDialog
from src.uk728.report_signing_dialog import ReportSigningDialog
from test_v1698_signing_storage import synthetic_image


class SigningWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = patch.object(paths, "app_dir", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        self.company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        self.house = db.execute("INSERT INTO houses(company_id,address) VALUES(?,?)",
                                (self.company, "Учебный дом"))
        self.report = db.create_report(self.company, self.house, 2025)
        self.director = signatories.save_local_signatory(
            {"full_name":"Учебный руководитель", "basis_kind":"Устав", "valid_from":"2025-01-01"},
            company_id=self.company)
        self.resident = signatories.save_local_signatory(
            {"full_name":"Учебный представитель"}, house_id=self.house)

    def test_signing_refresh_error_disables_save_and_recovers(self):
        dialog = ReportSigningDialog(self.report)
        self.addCleanup(dialog.close)
        dialog.list.item(0).setCheckState(Qt.Checked)
        self.assertTrue(dialog.save_button.isEnabled())
        before = report_signing.read_snapshot(self.report)
        with patch.object(report_signing, "available_people",
                          side_effect=sqlite3.OperationalError("synthetic busy")):
            dialog._refresh()
        self.assertIn("synthetic busy", dialog.status.text())
        self.assertEqual(dialog.list.count(), 0)
        self.assertFalse(dialog.save_button.isEnabled())
        self.assertEqual(report_signing.read_snapshot(self.report), before)
        dialog._refresh()
        self.assertEqual(dialog.list.count(), 2)
        dialog.list.item(0).setCheckState(Qt.Checked)
        self.assertTrue(dialog.save_button.isEnabled())

    def test_corrupt_signatory_card_cannot_be_saved_to_report(self):
        before = report_signing.read_snapshot(self.report)
        for data in ("[]", '{"full_name":42}', '{"full_name":""}'):
            with self.subTest(data=data):
                db.execute("UPDATE signatories SET data_json=? WHERE id=?", (data, self.director))
                with self.assertRaisesRegex(ValueError, "Некорректная карточка"):
                    report_signing.save_selection(self.report, "2025-12-31", [self.director])
                self.assertEqual(report_signing.read_snapshot(self.report), before)

    def test_card_image_workflow_and_report_dialog(self):
        source = self.root / "synthetic.png"
        source.write_bytes(synthetic_image())
        card = signatories.SignatoryListDialog(company_id=self.company)
        self.addCleanup(card.close)
        card.show()
        self.app.processEvents()
        self.assertTrue(card.signature_button.isEnabled())

        def edit(dialog):
            field = "width_mm" if dialog.kind == "signature" else "size_mm"
            dialog.fields[field].setValue(30 if dialog.kind == "signature" else 35)
            return QDialog.Accepted

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(source), "")), \
             patch.object(ActImageDialog, "exec", new=edit):
            card.signature_button.click()
            card.stamp_button.click()
        self.assertEqual(signing_store.read_signature(self.director)["settings"]["width_mm"], 30)
        self.assertEqual(signing_store.read_options(self.company)["stamp_settings"]["size_mm"], 35)
        card.insert_images.setChecked(True)
        original = signing_store.read_signature(self.director)
        with patch.object(ActImageDialog, "exec", return_value=QDialog.Rejected):
            card.signature_button.click()
        self.assertEqual(signing_store.read_signature(self.director), original)
        card.close()

        dialog = ReportSigningDialog(self.report)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.images.isChecked())
        self.assertIn("Подтвердите", dialog.images.toolTip())
        self.assertEqual(dialog.list.count(), 2)
        for index in range(dialog.list.count()):
            dialog.list.item(index).setCheckState(Qt.Checked)
        dialog.images.setChecked(True)
        dialog.privacy.setCurrentIndex(dialog.privacy.findData("house_identity"))
        self.assertTrue(dialog.save_button.isEnabled())
        dialog.save_button.click()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        snapshot = report_signing.read_snapshot(self.report)
        block = report_signing.public_block(snapshot)
        self.assertEqual(len(block["people"]), 2)
        self.assertIsNotNone(block["people"][0]["image"])
        self.assertEqual(block["people"][1]["name"], report_signing.HIDDEN)
        self.assertIsNone(block["people"][1]["image"])
        self.assertEqual(block["stamp"]["settings"]["size_mm"], 35)


    def test_signature_editor_rejects_selection_change(self):
        second = signatories.save_local_signatory(
            {"full_name": "Учебный второй руководитель", "basis_kind": "Устав",
             "valid_from": "2025-01-01"}, company_id=self.company)
        signing_store.save_signature(self.director, synthetic_image(), "first.png")
        card = signatories.SignatoryListDialog(company_id=self.company)
        self.addCleanup(card.close)
        card.refresh(self.director)
        original = signing_store.read_signature(self.director)

        def switch_person(dialog):
            card.refresh(second)
            return QDialog.Accepted

        with patch.object(ActImageDialog, "exec", new=switch_person), \
             patch.object(QMessageBox, "warning") as warning:
            card.signature_button.click()
        warning.assert_called_once()
        self.assertEqual(signing_store.read_signature(self.director), original)
        self.assertEqual(signing_store.read_signature(second), {})

    def test_signature_editor_rejects_concurrent_replacement(self):
        signing_store.save_signature(self.director, synthetic_image(), "first.png")
        card = signatories.SignatoryListDialog(company_id=self.company)
        self.addCleanup(card.close)

        def update_externally(dialog):
            signing_store.save_signature(self.director, synthetic_image(), "new.png")
            return QDialog.Accepted

        with patch.object(ActImageDialog, "exec", new=update_externally), \
             patch.object(QMessageBox, "warning") as warning:
            card.signature_button.click()
        warning.assert_called_once()
        self.assertEqual(signing_store.read_signature(self.director)["name"], "new.png")

    def test_remove_image_rejects_change_during_confirmation(self):
        signing_store.save_signature(self.director, synthetic_image(), "first.png")
        card = signatories.SignatoryListDialog(company_id=self.company)
        self.addCleanup(card.close)

        def update_externally(*args):
            signing_store.save_signature(self.director, synthetic_image(), "new.png")
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=update_externally), \
             patch.object(QMessageBox, "warning") as warning:
            card.remove_signature_button.click()
        warning.assert_called_once()
        self.assertEqual(signing_store.read_signature(self.director)["name"], "new.png")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            card.remove_signature_button.click()
        self.assertEqual(signing_store.read_signature(self.director), {})

    def test_stamp_removal_rejects_newer_settings(self):
        signing_store.save_options(self.company, stamp=synthetic_image(), stamp_name="first.png")
        card = signatories.SignatoryListDialog(company_id=self.company)
        self.addCleanup(card.close)

        def update_externally(*args):
            signing_store.save_options(self.company, stamp_name="new.png")
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=update_externally), \
             patch.object(QMessageBox, "warning") as warning:
            card.remove_stamp_button.click()
        warning.assert_called_once()
        self.assertEqual(signing_store.read_options(self.company)["stamp_name"], "new.png")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            card.remove_stamp_button.click()
        self.assertIsNone(signing_store.read_options(self.company)["stamp"])

    def test_remove_report_signing_cancel_and_confirm(self):
        before = report_signing.save_selection(self.report, "2025-12-31", [self.director])
        dialog = ReportSigningDialog(self.report)
        self.addCleanup(dialog.close)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            dialog._remove()
        self.assertEqual(report_signing.read_snapshot(self.report), before)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dialog._remove()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(report_signing.read_snapshot(self.report), {})


    def test_person_dialog_add_edit_delete_lifecycle(self):
        card = signatories.SignatoryListDialog(house_id=self.house)
        self.addCleanup(card.close)

        def add_person(editor):
            editor.fields["full_name"].setText("Учебный второй представитель")
            editor._save()
            return editor.result()

        with patch.object(signatories.PersonEditor, "exec", new=add_person):
            card.add_person()
        records = signatories.list_signatories(house_id=self.house)
        self.assertEqual(len(records), 2)
        added = card._selected()["id"]
        self.assertNotEqual(added, self.resident)

        def edit_person(editor):
            editor.fields["premises"].setText("Учебное помещение")
            editor._save()
            return editor.result()

        with patch.object(signatories.PersonEditor, "exec", new=edit_person):
            card.edit_button.click()
        self.assertEqual(card._selected()["premises"], "Учебное помещение")
        self.assertEqual(card._selected()["id"], added)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            card.delete_button.click()
        self.assertEqual(len(signatories.list_signatories(house_id=self.house)), 2)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            card.delete_button.click()
        self.assertEqual([r["id"] for r in signatories.list_signatories(house_id=self.house)],
                         [self.resident])

    def test_stale_person_editor_cannot_overwrite_external_edit(self):
        card = signatories.SignatoryListDialog(house_id=self.house)
        self.addCleanup(card.close)

        def concurrent_edit(editor):
            signatories.save_local_signatory(
                {"full_name": "Учебное новое имя"}, house_id=self.house, existing_id=self.resident)
            editor.fields["full_name"].setText("Учебное устаревшее имя")
            editor._save()
            self.assertNotEqual(editor.result(), QDialog.Accepted)
            self.assertEqual(editor.fields["full_name"].text(), "Учебное устаревшее имя")
            return QDialog.Rejected

        with patch.object(signatories.PersonEditor, "exec", new=concurrent_edit), \
             patch.object(QMessageBox, "warning") as warning:
            card.edit_button.click()
        warning.assert_called_once()
        self.assertEqual(signatories.list_signatories(house_id=self.house)[0]["full_name"],
                         "Учебное новое имя")

    def test_stale_person_delete_is_rejected_after_confirmation(self):
        card = signatories.SignatoryListDialog(house_id=self.house)
        self.addCleanup(card.close)

        def concurrent_edit(*args):
            signatories.save_local_signatory(
                {"full_name": "Учебное новое имя"}, house_id=self.house, existing_id=self.resident)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=concurrent_edit), \
             patch.object(QMessageBox, "warning") as warning:
            card.delete_button.click()
        warning.assert_called_once()
        self.assertEqual(signatories.list_signatories(house_id=self.house)[0]["full_name"],
                         "Учебное новое имя")
        card.refresh()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            card.delete_button.click()
        self.assertEqual(signatories.list_signatories(house_id=self.house), [])

    def test_imported_person_dialog_is_readonly_and_cannot_delete(self):
        db.execute("UPDATE signatories SET assistant_source_id=? WHERE id=?",
                   ("synthetic-source-person", self.resident))
        card = signatories.SignatoryListDialog(house_id=self.house)
        self.addCleanup(card.close)

        def inspect_person(editor):
            self.assertTrue(editor.readonly)
            self.assertFalse(editor.fields["full_name"].isEnabled())
            self.assertIsNone(editor.persist)
            return QDialog.Rejected

        self.assertFalse(card.delete_button.isEnabled())
        with patch.object(signatories.PersonEditor, "exec", new=inspect_person):
            card.edit_button.click()
        with patch.object(QMessageBox, "question") as question:
            card.delete_selected()
        question.assert_not_called()
        self.assertEqual(signatories.list_signatories(house_id=self.house)[0]["id"], self.resident)

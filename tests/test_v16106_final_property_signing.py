"""Remaining business-editor paths, selected from the 777-test coverage inventory."""
import sqlite3
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from src.uk728 import db, directory_ui, property_ui, signatories, signing_store, templates_ui
from src.uk728.directory_ui import CategoriesTab, WorksTab
from src.uk728.property_ui import CompaniesTab, HousesTab
from src.uk728.templates_ui import TemplatesTab
from src.uk728.signatories import PersonEditor, SignatoryListDialog
from src.uk728.ui_editors import SECTION_REPAIR
from src.uk728.ui_labels import NOT_SELECTED
from test_v16106_defensive_branches import ink_image
from audit_final_fixture import FinalFixture, BUSY, NAME, NOTES, CONTENT, DAY, WORK


class PropertyAndDirectoryFinalTests(FinalFixture, unittest.TestCase):
    def test_unselected_property_actions_are_non_destructive(self):
        second = db.execute("INSERT INTO companies(name) VALUES(?)", (WORK,))
        company = self.page(CompaniesTab)
        house = self.page(HousesTab)
        self.assertIsNone(company.current_id)
        self.assertIsNone(house.current_id)
        before = self.digest()
        with patch.object(QMessageBox, "question") as confirm, \
             patch.object(property_ui, "SignatoryListDialog") as signer:
            company.open_signatories()
            company.delete_company()
            company.save()
            house.open_house_signatories()
            house.open_org_signatories()
            house.delete_house()
            house.add_house()
            house.save()
        confirm.assert_not_called()
        signer.assert_not_called()
        self.assertEqual(self.digest(), before)
        self.assertIsNotNone(second)

    def test_company_failed_save_blocks_new_card_and_signatories(self):
        page = self.page(CompaniesTab)
        before = self.digest()
        with patch.object(page, "save", return_value=False), \
             patch.object(property_ui, "SignatoryListDialog") as signer:
            page.add_company()
            page.open_signatories()
        signer.assert_not_called()
        self.assertEqual(self.digest(), before)
        self.assertEqual(page.current_id, self.company)

    def test_house_failed_save_blocks_add_and_signatory_dialogs(self):
        page = self.page(HousesTab)
        before = self.digest()
        with patch.object(page, "save", return_value=False), \
             patch.object(property_ui, "SignatoryListDialog") as signer:
            page.add_house()
            page.open_org_signatories()
            page.open_house_signatories()
        signer.assert_not_called()
        self.assertEqual(self.digest(), before)

    def test_linked_company_and_house_cannot_be_deleted(self):
        db.execute("UPDATE companies SET assistant_source_id='synthetic-company' WHERE id=?", (self.company,))
        db.execute("UPDATE houses SET assistant_source_id='synthetic-house' WHERE id=?", (self.house,))
        company = self.page(CompaniesTab)
        house = self.page(HousesTab)
        before = self.digest()
        with patch.object(QMessageBox, "question") as confirm:
            company.delete_company()
            house.delete_house()
        confirm.assert_not_called()
        self.assertFalse(company.delete_button.isEnabled())
        self.assertFalse(house.delete_button.isEnabled())
        self.assertEqual(self.digest(), before)

    def test_company_delete_confirmation_cancel(self):
        ident = db.execute("INSERT INTO companies(name) VALUES(?)", (WORK,))
        page = self.page(CompaniesTab)
        self.select(page, ident)
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No), \
             patch.object(property_ui, "make_backup") as backup:
            page.delete_company()
        backup.assert_not_called()
        self.assertEqual(self.digest(), before)

    def test_house_delete_confirmation_cancel(self):
        page = self.page(HousesTab)
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No), \
             patch.object(property_ui, "make_backup") as backup:
            page.delete_house()
        backup.assert_not_called()
        self.assertEqual(self.digest(), before)

    def test_new_relation_during_company_delete_prevents_removal(self):
        ident = db.execute("INSERT INTO companies(name) VALUES(?)", (WORK,))
        page = self.page(CompaniesTab)
        self.select(page, ident)

        def backup(_reason):
            db.execute("INSERT INTO houses(company_id,address) VALUES(?,?)", (ident, NAME))
            return self.root / "synthetic.db"

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(property_ui, "make_backup", side_effect=backup), \
             patch.object(QMessageBox, "warning") as warning:
            page.delete_company()
        warning.assert_called_once()
        self.assertIsNotNone(db.row("SELECT id FROM companies WHERE id=?", (ident,)))
        self.assertEqual(db.row("SELECT COUNT(*) FROM houses WHERE company_id=?", (ident,))[0], 1)

    def test_new_report_during_house_delete_prevents_removal(self):
        page = self.page(HousesTab)

        def backup(_reason):
            self.make_report()
            return self.root / "synthetic.db"

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(property_ui, "make_backup", side_effect=backup), \
             patch.object(QMessageBox, "warning") as warning:
            page.delete_house()
        warning.assert_called_once()
        self.assertIsNotNone(db.row("SELECT id FROM houses WHERE id=?", (self.house,)))
        self.assertEqual(db.row("SELECT house_id FROM reports WHERE id=?", (self.report,))[0], self.house)

    def test_company_and_house_signatory_read_failure_does_not_escape(self):
        company = self.page(CompaniesTab)
        house = self.page(HousesTab)
        before = self.digest()
        for action in (company.open_signatories, house.open_org_signatories, house.open_house_signatories):
            with self.subTest(action=action.__name__), \
                 patch.object(property_ui, "SignatoryListDialog", side_effect=sqlite3.OperationalError(BUSY)), \
                 patch.object(QMessageBox, "warning") as warning:
                action()
                warning.assert_called_once()
        self.assertEqual(self.digest(), before)

    def test_company_signatory_modal_updates_summary_after_save(self):
        page = self.page(CompaniesTab)
        self.person()
        with patch.object(property_ui, "SignatoryListDialog") as factory:
            page.open_signatories()
        factory.assert_called_once_with(parent=page, company_id=self.company)
        self.assertIn("1", page.sign_summary.text())

    def test_house_signatory_dialogs_use_their_actual_owner(self):
        page = self.page(HousesTab)
        with patch.object(property_ui, "SignatoryListDialog") as factory:
            page.open_org_signatories()
            factory.assert_called_once_with(parent=page, company_id=self.company)
            factory.reset_mock()
            page.open_house_signatories()
            factory.assert_called_once_with(parent=page, house_id=self.house)

    def test_house_negative_area_does_not_save(self):
        page = self.page(HousesTab)
        before = self.digest()
        page.area.setText("-1")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)

    def test_house_invalid_date_and_inverted_contract_dates(self):
        page = self.page(HousesTab)
        before = self.digest()
        page.start.setText("31.02.2025")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        page.start.setText("")
        page.agreement_valid_from.setText("31.12.2025")
        page.agreement_valid_to.setText("01.01.2025")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)

    def test_linked_house_missing_area_message_and_local_save(self):
        db.execute("UPDATE houses SET assistant_source_id='synthetic-house',assistant_area_missing=1,"
                   "assistant_residential_missing=1,assistant_non_residential_missing=1 WHERE id=?", (self.house,))
        page = self.page(HousesTab)
        self.assertTrue(page.area.isEnabled())
        page.residential_area.setText("50")
        page.non_residential_area.setText("25")
        page.save(refresh_after=False)
        self.assertEqual(db.row("SELECT total_area FROM houses WHERE id=?", (self.house,))[0], 75)

    def test_linked_house_invalid_disabled_date_blocks_save_without_rewrite(self):
        db.execute("UPDATE houses SET assistant_source_id='synthetic-house',management_start='invalid' WHERE id=?",
                   (self.house,))
        page = self.page(HousesTab)
        page.notes.setPlainText(NOTES)
        page.start.setText("invalid")
        before = self.digest()
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)

    def test_manual_conflict_confirmation_cannot_discard_new_form_edit(self):
        page = self.page(CompaniesTab)
        page.notes.setPlainText(NOTES)
        db.execute("UPDATE companies SET notes='external synthetic update' WHERE id=?", (self.company,))

        def change(*_args):
            page.notes.setPlainText(WORK)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=change), \
             patch.object(page, "refresh", wraps=page.refresh) as reload:
            self.assertFalse(page.save_manually())
        reload.assert_not_called()
        self.assertEqual(page.notes.toPlainText(), WORK)
        self.assertTrue(page.has_unsaved_changes())

    def test_category_unselected_actions_do_not_write(self):
        page = self.page(CategoriesTab)
        before = self.digest()
        with patch.object(QMessageBox, "question") as confirm:
            page.add_subcategory()
            page.delete_category()
            page.save()
        confirm.assert_not_called()
        self.assertEqual(self.digest(), before)

    def test_category_failed_save_prevents_new_category(self):
        self.category()
        page = self.page(CategoriesTab)
        before = self.digest()
        with patch.object(page, "save", return_value=False):
            page.add_category()
        self.assertEqual(self.digest(), before)

    def test_category_add_subcategory_inherits_parent_defaults(self):
        ident = self.category()
        page = self.page(CategoriesTab)
        self.assertEqual(page.current_id, ident)
        page.unit.setCurrentText(NOT_SELECTED)
        page.add_subcategory()
        page.sub_table.set_value(0, 2, NOT_SELECTED)
        page.sub_table.set_value(0, 3, NOT_SELECTED)
        page.unit.setCurrentText("шт.")
        page.save(refresh_after=False)
        row = db.row("SELECT section,unit FROM work_categories WHERE parent_id=?", (ident,))
        self.assertEqual(tuple(row), (CONTENT, "шт."))

    def test_category_save_invalid_section_or_price_keeps_data(self):
        self.category()
        page = self.page(CategoriesTab)
        before = self.digest()
        page.section.setCurrentText(NOT_SELECTED)
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        page.section.setCurrentText(CONTENT)
        page.price.setText("invalid")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)

    def test_category_deleting_subcategory_requires_backup(self):
        ident = self.category()
        child = self.category(ident)
        page = self.page(CategoriesTab)
        page.sub_table.removeRow(0)
        before = self.digest()
        with patch.object(directory_ui, "make_backup", return_value=None), \
             patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)
        self.assertEqual(db.row("SELECT is_active FROM work_categories WHERE id=?", (child,))[0], 1)

    def test_category_delete_cancel_preserves_subcategories(self):
        ident = self.category()
        self.category(ident)
        page = self.page(CategoriesTab)
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No), \
             patch.object(directory_ui, "make_backup") as backup:
            page.delete_category()
        backup.assert_not_called()
        self.assertEqual(self.digest(), before)

    def test_works_missing_category_does_not_append(self):
        page = self.page(WorksTab)
        page.add_from_category()
        self.assertEqual(page.table.rowCount(), 0)

    def test_works_category_read_failure_keeps_table(self):
        ident = self.category()
        page = self.page(WorksTab)
        page.category_combo.setCurrentIndex(page.category_combo.findData(ident))
        with patch.object(db, "row", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.add_from_category()
        warning.assert_called_once()
        self.assertEqual(page.table.rowCount(), 0)

    def test_works_category_archived_before_add_is_rejected(self):
        ident = self.category()
        page = self.page(WorksTab)
        page.category_combo.setCurrentIndex(page.category_combo.findData(ident))
        db.execute("UPDATE work_categories SET is_active=0 WHERE id=?", (ident,))
        with patch.object(QMessageBox, "warning") as warning:
            page.add_from_category()
        warning.assert_called_once()
        self.assertEqual(page.table.rowCount(), 0)
        self.assertIsNone(page.category_combo.currentData())

    def test_works_add_from_parent_without_subcategory(self):
        ident = self.category()
        page = self.page(WorksTab)
        page.category_combo.setCurrentIndex(page.category_combo.findData(ident))
        page.add_from_category()
        self.assertEqual(page.table.rowCount(), 1)
        self.assertEqual(page.table.value(0, 3), NAME)
        self.assertEqual(page.table.value(0, 2), "")

    def test_works_hidden_invalid_row_is_revealed_on_save(self):
        self.work()
        page = self.page(WorksTab)
        page.table.set_value(0, 6, "invalid")
        page.work_search.setText("not a matching name")
        self.assertTrue(page.table.isRowHidden(0))
        before = self.digest()
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertFalse(page.table.isRowHidden(0))
        self.assertEqual(self.digest(), before)

    def test_works_remove_last_row_requires_backup(self):
        ident = self.work()
        page = self.page(WorksTab)
        page.table.removeRow(0)
        before = self.digest()
        with patch.object(directory_ui, "make_backup", return_value=None), \
             patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)
        page.save(refresh_after=False)
        self.assertEqual(db.row("SELECT is_active FROM work_items WHERE id=?", (ident,))[0], 0)

    def test_templates_unselected_actions_do_not_write(self):
        page = self.page(TemplatesTab)
        before = self.digest()
        page.add_work_to_template()
        page.delete_template()
        page.save()
        self.assertEqual(self.digest(), before)

    def test_template_failed_save_blocks_new_template(self):
        self.template()
        page = self.page(TemplatesTab)
        before = self.digest()
        with patch.object(page, "save", return_value=False):
            page.add_template()
        self.assertEqual(self.digest(), before)

    def test_template_no_work_selected(self):
        self.template()
        page = self.page(TemplatesTab)
        page.add_work_to_template()
        self.assertEqual(page.table.rowCount(), 0)

    def test_template_work_read_failure_and_removed_work(self):
        ident = self.work()
        self.template()
        page = self.page(TemplatesTab)
        page.work_combo.setCurrentIndex(page.work_combo.findData(ident))
        with patch.object(db, "row", side_effect=OSError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            page.add_work_to_template()
        warning.assert_called_once()
        db.execute("UPDATE work_items SET is_active=0 WHERE id=?", (ident,))
        with patch.object(QMessageBox, "warning") as warning:
            page.add_work_to_template()
        warning.assert_called_once()
        self.assertEqual(page.table.rowCount(), 0)

    def test_template_duplicate_work_focuses_existing_row(self):
        ident = self.work()
        self.template()
        page = self.page(TemplatesTab)
        page.work_combo.setCurrentIndex(page.work_combo.findData(ident))
        page.add_work_to_template()
        page.add_work_to_template()
        self.assertEqual(page.table.rowCount(), 1)
        self.assertEqual(page.table.currentRow(), 0)

    def test_template_legacy_row_without_work_id_remains_editable(self):
        ident = self.template()
        db.execute("INSERT INTO template_items(template_id,name,unit,unit_price,plan_qty) VALUES(?,?,?,?,?)",
                   (ident, WORK, "шт.", 3, 1))
        page = self.page(TemplatesTab)
        page.table.set_value(0, 5, "2")
        page.save(refresh_after=False)
        row = db.row("SELECT work_item_id,plan_qty FROM template_items WHERE template_id=?", (ident,))
        self.assertEqual(tuple(row), (None, 2))

    def test_template_invalid_number_and_section_prevent_save(self):
        ident = self.work()
        self.template()
        page = self.page(TemplatesTab)
        page.work_combo.setCurrentIndex(page.work_combo.findData(ident))
        page.add_work_to_template()
        before = self.digest()
        page.table.set_value(0, 4, "invalid")
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        page.table.set_value(0, 4, "3")
        page.category.setCurrentText(SECTION_REPAIR)
        with patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(page.save(refresh_after=False))
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)

    def test_template_delete_backup_failure_and_cancel(self):
        ident = self.template()
        page = self.page(TemplatesTab)
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            page.delete_template()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(templates_ui, "make_backup", return_value=None), \
             patch.object(QMessageBox, "warning") as warning:
            page.delete_template()
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)
        self.assertEqual(page.current_id, ident)


class SignatoryFinalTests(FinalFixture, unittest.TestCase):
    def card(self, *, company=True):
        return self.page(lambda: SignatoryListDialog(
            **({"company_id": self.company} if company else {"house_id": self.house})))

    def test_person_editor_validation_and_persistence_error(self):
        persist = Mock(side_effect=sqlite3.OperationalError(BUSY))
        editor = self.page(lambda: PersonEditor(persist=persist))
        with patch.object(QMessageBox, "warning") as warning:
            editor._save()
        warning.assert_called_once()
        persist.assert_not_called()
        editor.fields["full_name"].setText(NAME)
        with patch.object(QMessageBox, "warning") as warning:
            editor._save()
        warning.assert_called_once()
        self.assertNotEqual(editor.result(), QDialog.Accepted)

    def test_person_editor_persistence_success_returns_id(self):
        persist = Mock(return_value=42)
        editor = self.page(lambda: PersonEditor(persist=persist))
        editor.fields["full_name"].setText(NAME)
        editor._save()
        self.assertEqual(editor.saved_id, 42)
        self.assertEqual(editor.result(), QDialog.Accepted)
        self.assertEqual(persist.call_args.args[0]["full_name"], NAME)

    def test_corrupted_card_records_fail_with_controlled_error(self):
        ident = self.person()
        for raw in ("null", "[]", "{"):
            db.execute("UPDATE signatories SET data_json=? WHERE id=?", (raw, ident))
            before = self.digest()
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "Повреждены"):
                signatories.list_signatories(company_id=self.company)
            self.assertEqual(self.digest(), before)
        with self.assertRaisesRegex(ValueError, "Повреждены"):
            signatories.save_local_signatory(
                {"full_name": WORK, "basis_kind": "Устав", "valid_from": DAY}, company_id=self.company)

    def test_signatory_wrong_owner_cannot_update_or_delete(self):
        ident = self.person()
        before = self.digest()
        fields = {"full_name": WORK}
        with self.assertRaisesRegex(ValueError, "другому"):
            signatories.save_local_signatory(fields, house_id=self.house, existing_id=ident)
        with self.assertRaisesRegex(ValueError, "другому"):
            signatories.delete_local_signatory(ident, house_id=self.house)
        self.assertEqual(self.digest(), before)

    def test_linked_signatory_cannot_be_deleted_or_rewritten(self):
        ident = self.person()
        db.execute("UPDATE signatories SET assistant_source_id='synthetic-person' WHERE id=?", (ident,))
        before = self.digest()
        fields = {"full_name": WORK, "basis_kind": "Устав", "valid_from": DAY}
        with self.assertRaises(ValueError):
            signatories.save_local_signatory(fields, company_id=self.company, existing_id=ident)
        with self.assertRaises(ValueError):
            signatories.delete_local_signatory(ident, company_id=self.company)
        card = self.card()
        with patch.object(QMessageBox, "question") as confirm, \
             patch.object(signatories, "PersonEditor") as editor:
            card.delete_selected()
            card.open_selected()
        confirm.assert_not_called()
        self.assertTrue(editor.call_args.kwargs["readonly"])
        self.assertIsNone(editor.call_args.kwargs["persist"])
        self.assertEqual(self.digest(), before)

    def test_house_card_without_people_has_no_person_actions(self):
        card = self.card(company=False)
        self.assertFalse(card.edit_button.isEnabled())
        self.assertFalse(card.signature_button.isEnabled())
        with patch.object(signatories, "PersonEditor") as editor, \
             patch.object(QFileDialog, "getOpenFileName") as picker:
            card.open_selected()
            card.delete_selected()
            card._edit_image("signature")
            card._remove_image("signature")
        editor.assert_not_called()
        picker.assert_not_called()

    def test_image_default_failure_reverts_checkbox(self):
        self.person()
        card = self.card()
        before = self.digest()
        with patch.object(signing_store, "save_options", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            card.insert_images.setChecked(True)
        warning.assert_called_once()
        self.assertFalse(card.insert_images.isChecked())
        self.assertEqual(self.digest(), before)

    def test_signatory_refresh_read_failure_preserves_current_selection(self):
        ident = self.person()
        card = self.card()
        with patch.object(signatories, "list_signatories", side_effect=OSError(BUSY)):
            with self.assertRaisesRegex(OSError, BUSY):
                card.refresh()
        self.assertEqual(card.list.count(), 1)
        self.assertEqual(card._selected()["id"], ident)

    def test_signatory_postcommit_refresh_failure_disables_stale_actions(self):
        ident = self.person()
        card = self.card()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(signatories, "list_signatories", side_effect=sqlite3.OperationalError(BUSY)), \
             patch.object(QMessageBox, "warning") as warning:
            card.delete_selected()
        warning.assert_called_once()
        self.assertIsNone(db.row("SELECT id FROM signatories WHERE id=?", (ident,)))
        self.assertEqual(card.list.count(), 0)
        self.assertFalse(card.delete_button.isEnabled())
        self.assertFalse(card.stamp_button.isEnabled())

    def test_signatory_delete_confirmation_cannot_delete_changed_selection(self):
        first = self.person()
        second = self.person(name=WORK)
        card = self.card()
        before = self.digest()

        def change(*_args):
            card.list.setCurrentRow(1)
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=change), \
             patch.object(QMessageBox, "warning") as warning:
            card.delete_selected()
        warning.assert_called_once()
        self.assertEqual(card._selected()["id"], second)
        self.assertEqual(self.digest(), before)
        self.assertNotEqual(first, second)

    def test_signatory_delete_backup_failure(self):
        self.person()
        card = self.card()
        before = self.digest()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(signatories, "make_backup", return_value=None), \
             patch.object(QMessageBox, "warning") as warning:
            card.delete_selected()
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)

    def test_signatory_image_picker_cancel_and_corrupt_file(self):
        self.person()
        card = self.card()
        before = self.digest()
        with patch.object(QFileDialog, "getOpenFileName", return_value=("", "")):
            card._edit_image("signature")
        path = self.root / "bad.png"
        path.write_bytes(b"synthetic")
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(path), "")), \
             patch.object(QMessageBox, "warning") as warning:
            card._edit_image("signature")
        warning.assert_called_once()
        self.assertEqual(self.digest(), before)

    def test_signatory_remove_image_cancel_and_read_error(self):
        ident = self.person()
        signing_store.save_signature(ident, ink_image())
        card = self.card()
        before = self.digest()
        with patch.object(signatories, "signing_store") as store, \
             patch.object(QMessageBox, "warning") as warning:
            store.read_signature.side_effect = ValueError(BUSY)
            card._remove_image("signature")
        warning.assert_called_once()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            card._remove_image("signature")
        self.assertEqual(self.digest(), before)

    def test_signatory_remove_stamp_and_signature_write_errors(self):
        ident = self.person()
        image = ink_image()
        signing_store.save_signature(ident, image)
        signing_store.save_options(self.company, stamp=image)
        card = self.card()
        before = self.digest()
        for kind, method in (("stamp", "save_options"), ("signature", "save_signature")):
            with self.subTest(kind=kind), \
                 patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
                 patch.object(signing_store, method, side_effect=ValueError(BUSY)), \
                 patch.object(QMessageBox, "warning") as warning:
                card._remove_image(kind)
                warning.assert_called_once()
        self.assertEqual(self.digest(), before)


if __name__ == "__main__":
    unittest.main()

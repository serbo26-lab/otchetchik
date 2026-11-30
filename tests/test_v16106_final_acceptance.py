"""Final regression: recoverable invalid signing data and lossless export."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from copy import deepcopy
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docx import Document
from openpyxl import load_workbook
from pypdf import PdfReader
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from src.uk728 import db, exporters, paths, report_review, report_signing, signatories, utils
from src.uk728.report_signing_dialog import ReportSigningDialog


EXPORTERS = (exporters.export_docx, exporters.export_xlsx, exporters.export_pdf)
DAY = "2025-12-31"
BAD_SNAPSHOTS = ("{", "null", "[]", "0", '{"people":[]}', '{"privacy":"invalid"}')
SNAPSHOT_SQL = "SELECT snapshot_json FROM report_signing WHERE report_id=?"
INVALID = "Некорректный снимок"
SYNTHETIC_PERSON = "Учебный подписант"


class FinalAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])
        cls.qt.setQuitOnLastWindowClosed(False)

    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        override = patch.object(paths, "app_dir", return_value=Path(folder.name))
        override.start()
        self.addCleanup(override.stop)
        db.init_db()
        self.company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        self.house = db.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                                (self.company, "Учебный дом", 120))
        self.report = db.create_report(self.company, self.house, 2025)
        self.person = signatories.save_local_signatory(
            {"full_name": SYNTHETIC_PERSON, "basis_kind": "Устав", "valid_from": "2025-01-01"},
            company_id=self.company)
        db.execute("INSERT INTO report_content_items(report_id,name,unit_price,plan_qty,plan_cost) "
                   "VALUES(?,?,?,?,?)", (self.report, "Учебная работа", 2, 3, 6))

    def _raw_snapshot(self, value):
        db.execute("INSERT INTO report_signing(report_id,snapshot_json) VALUES(?,?) "
                   "ON CONFLICT(report_id) DO UPDATE SET snapshot_json=excluded.snapshot_json",
                   (self.report, value))

    def _dialog(self):
        dialog = ReportSigningDialog(self.report)
        self.addCleanup(dialog.close)
        return dialog

    def _exports(self):
        return {p for p in (paths.data_dir() / "exports").rglob("*") if p.is_file()}

    def _bundle(self):
        return db.load_report_bundle(self.report)

    def _book(self, bundle=None):
        book = load_workbook(exporters.export_xlsx(self.report, bundle=bundle))
        self.addCleanup(book.close)
        return book.active

    def test_invalid_signing_json_keeps_report_readable_but_blocks_export(self):
        for raw in BAD_SNAPSHOTS:
            with self.subTest(raw=raw):
                self._raw_snapshot(raw)
                before = paths._logical_digest(paths.db_path())
                bundle = self._bundle()
                self.assertEqual(bundle["report"]["id"], self.report)
                self.assertTrue(any("снимок" in e or "режим" in e for e in report_review.inspect_report(bundle)["errors"]))
                for generator in EXPORTERS:
                    with self.assertRaises(ValueError):
                        generator(self.report, bundle=bundle)
                self.assertEqual(paths._logical_digest(paths.db_path()), before)
        self.assertEqual(self._exports(), set())

    def test_malformed_snapshot_opens_editor_without_automatic_consent(self):
        for raw in BAD_SNAPSHOTS:
            with self.subTest(raw=raw):
                self._raw_snapshot(raw)
                dialog = self._dialog()
                self.assertFalse(dialog.images.isChecked())
                self.assertEqual(dialog.privacy.currentData(), "all_identity")
                self.assertFalse(dialog.save_button.isEnabled())
                self.assertEqual(dialog._selected(), [])
                dialog.reject()
                self.assertEqual(db.row(SNAPSHOT_SQL, (self.report,))[0], raw)

    def test_corrupt_snapshot_can_be_explicitly_removed(self):
        self._raw_snapshot("{")
        dialog = self._dialog()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dialog._remove()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(report_signing.read_snapshot(self.report), {})
        self.assertFalse(report_review.inspect_report(self._bundle())["errors"])

    def test_corrupt_snapshot_removal_cancel_preserves_original(self):
        self._raw_snapshot("null")
        dialog = self._dialog()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            dialog._remove()
        self.assertEqual(db.row(SNAPSHOT_SQL, (self.report,))[0], "null")

    def test_corrupt_snapshot_can_be_replaced_after_explicit_selection(self):
        self._raw_snapshot("[]")
        dialog = self._dialog()
        dialog.list.item(0).setCheckState(Qt.Checked)
        self.assertTrue(dialog.save_button.isEnabled())
        dialog._save()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        snapshot = report_signing.read_snapshot(self.report)
        self.assertEqual(snapshot["privacy"], "all_identity")
        self.assertFalse(snapshot["insert_images"])
        self.assertEqual(snapshot["people"][0]["id"], self.person)

    def test_repair_dialog_cannot_remove_newer_corrupt_snapshot(self):
        self._raw_snapshot("{")
        dialog = self._dialog()
        self._raw_snapshot("[")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), \
             patch.object(QMessageBox, "warning") as warning:
            dialog._remove()
        warning.assert_called_once()
        self.assertEqual(db.row(SNAPSHOT_SQL, (self.report,))[0], "[")

    def test_repair_dialog_cannot_replace_newer_valid_snapshot(self):
        self._raw_snapshot("[]")
        dialog = self._dialog()
        dialog.list.item(0).setCheckState(Qt.Checked)
        saved = report_signing.save_selection(self.report, DAY, [self.person])
        with patch.object(QMessageBox, "warning") as warning:
            dialog._save()
        warning.assert_called_once()
        self.assertEqual(report_signing.read_snapshot(self.report), saved)

    def test_invalid_signatory_date_does_not_crash_editor(self):
        import json
        raw = db.row("SELECT data_json FROM signatories WHERE id=?", (self.person,))[0]
        data = json.loads(raw)
        for value in (42, ["2025-01-01"], {"date": DAY}):
            with self.subTest(value=value):
                db.execute("UPDATE signatories SET data_json=? WHERE id=?",
                           (json.dumps(data | {"valid_from": value}), self.person))
                dialog = self._dialog()
                self.assertFalse(dialog.save_button.isEnabled())
                self.assertEqual(dialog.list.count(), 0)
                with self.assertRaises(ValueError):
                    report_signing.save_selection(self.report, DAY, [self.person])

    def test_signer_ids_cannot_be_boolean_or_fractional(self):
        for value in (True, float(self.person), self.person + .5, 2**63):
            with self.subTest(value=value), self.assertRaises(ValueError):
                report_signing.save_selection(self.report, DAY, [value])
        self.assertEqual(report_signing.read_snapshot(self.report), {})

    def test_excel_reserved_error_tokens_remain_literal_strings(self):
        tokens = ("#N/A", "#REF!", "#DIV/0!", "=1+1", "#VALUE!")
        for token in tokens:
            db.execute("INSERT INTO report_content_items(report_id,name) VALUES(?,?)", (self.report, token))
        sheet = self._book()
        for token in tokens:
            cell = next(cell for row in sheet.iter_rows() for cell in row if cell.value == token)
            self.assertEqual(cell.data_type, "s")

    def test_excel_header_reserved_error_token_remains_literal(self):
        bundle = self._bundle()
        bundle["company"]["name"] = "#N/A"
        sheet = self._book(bundle)
        cell = next(cell for row in sheet.iter_rows() for cell in row if cell.value == "#N/A")
        self.assertEqual(cell.data_type, "s")

    def test_excel_rejects_oversized_work_name_without_truncation(self):
        bundle = self._bundle()
        bundle["content"][0]["name"] = "а" * 32768
        before = self._exports()
        with self.assertRaisesRegex(ValueError, "32767"):
            exporters.export_xlsx(self.report, bundle=bundle)
        self.assertEqual(self._exports(), before)
        self.assertEqual(len(bundle["content"][0]["name"]), 32768)

    def test_excel_rejects_oversized_company_name_without_creating_file(self):
        bundle = self._bundle()
        bundle["company"]["name"] = "а" * 32768
        with self.assertRaisesRegex(ValueError, "32767"):
            exporters.export_xlsx(self.report, bundle=bundle)
        self.assertFalse(self._exports())

    def test_excel_rejects_oversized_signing_block_without_creating_file(self):
        report_signing.save_selection(self.report, DAY, [self.person])
        bundle = self._bundle()
        bundle["signing"]["people"][0]["name"] = "а" * 32768
        with self.assertRaisesRegex(ValueError, "32767"):
            exporters.export_xlsx(self.report, bundle=bundle)
        self.assertFalse(self._exports())

    def test_excel_text_limit_counts_utf16_units(self):
        utils.validate_xlsx_text("а" * 32767)
        utils.validate_xlsx_text("😀" * 16383)
        with self.assertRaisesRegex(ValueError, "32767"):
            utils.validate_xlsx_text("😀" * 16384)

    def test_claim_counts_are_normalized_in_every_export(self):
        bundle = self._bundle()
        bundle["claims"]["pretensions_count"] = "3.0"
        bundle["claims"]["lawsuits_count"] = "2e1"
        original = deepcopy(bundle)
        sheet = self._book(bundle)
        row = next(row for row in sheet.values if row[1:3] == (3, 20))
        self.assertEqual(row[0], 1)
        document = Document(exporters.export_docx(self.report, bundle=bundle))
        self.assertEqual([c.text for c in document.tables[2].rows[1].cells][1:3], ["3", "20"])
        pdf = PdfReader(str(exporters.export_pdf(self.report, bundle=bundle)))
        text = " ".join(" ".join((p.extract_text() or "").split()) for p in pdf.pages)
        self.assertIn("1 3 20 0", text)
        self.assertEqual(bundle, original)

    def test_excel_preserves_counts_above_fifteen_digits_exactly(self):
        bundle = self._bundle()
        bundle["claims"]["pretensions_count"] = 2**53 - 1
        sheet = self._book(bundle)
        cell = next(cell for row in sheet.iter_rows() for cell in row if cell.value == str(2**53 - 1))
        self.assertEqual(cell.data_type, "s")

    def test_local_date_format_recognizes_full_year(self):
        report = self._bundle()["report"]
        report["period_start"] = "01.01.2025"
        report["period_end"] = "31.12.2025"
        report["show_period_note"] = 0
        self.assertEqual(exporters._period_line(report), "")
        report["show_period_note"] = 1
        self.assertIn("01.01.2025", exporters._period_line(report))

    def test_parse_date_invalid_types_are_rejected_without_crash(self):
        for value in (True, 20251231, [], ["2025-12-31"], {}, None):
            with self.subTest(value=value):
                self.assertIsNone(utils.parse_date(value))
        self.assertEqual(utils.parse_date(DAY), date(2025, 12, 31))


if __name__ == "__main__":
    unittest.main()

"""Regression tests for numeric overflow and fail-closed signing metadata."""
from contextlib import closing
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.uk728 import db, paths, report_signing, signatories
from src.uk728.exporters import export_docx, export_pdf, export_xlsx
from src.uk728.mass_apply_logic import build_plan
from src.uk728.report_review import inspect_report


class CalculationPrivacyAuditTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        patcher = patch.object(paths, "app_dir", return_value=Path(folder.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        self.company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        self.houses = [
            db.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                       (self.company, f"Учебный дом {index}", 1e308))
            for index in range(2)
        ]
        self.report = db.create_report(self.company, self.houses[0], 2025)

    def test_bulk_overflow_rejected_even_when_each_amount_is_finite(self):
        work = db.execute("INSERT INTO work_items(name,category,unit) VALUES(?,?,?)",
                          ("Учебная услуга", "Содержание", "м²"))
        inputs = dict(company_id=self.company, work_id=work, year=2025,
                      house_ids=self.houses, mode="area", rate="1", create_missing=True)
        before = paths._logical_digest(paths.db_path())
        with closing(db.connect()) as conn:
            with self.assertRaisesRegex(ValueError, "Общая стоимость"):
                build_plan(conn, inputs)
        self.assertEqual(paths._logical_digest(paths.db_path()), before)

    def test_overflow_in_every_section_is_reported_before_export(self):
        bundle = db.load_report_bundle(self.report)
        cases = (
            ("content", "plan_cost", "Содержание"),
            ("content", "actual_cost", "Содержание"),
            ("repair", "cost", "Текущий ремонт"),
            ("management", "cost", "Управление"),
            ("financials", "debt_start", "Начисления"),
            ("financials", "accrued", "Начисления"),
            ("financials", "paid", "Начисления"),
            ("financials", "debt_end", "Начисления"),
        )
        for key, field, title in cases:
            with self.subTest(key=key, field=field):
                entries = [
                    {"name": "Учебная строка", "payer_type": payer, field: 1e308}
                    for payer in ("Собственники", "Наниматели")
                ]
                errors = inspect_report({**bundle, key: entries})["errors"]
                self.assertTrue(any(title in error and "итоговая сумма" in error
                                    for error in errors), errors)

    def test_export_overflow_never_creates_partial_files(self):
        bundle = db.load_report_bundle(self.report)
        bundle["content"] = [
            {"name": "Учебная строка", "plan_cost": 1e308},
            {"name": "Учебная строка 2", "plan_cost": 1e308},
        ]
        for exporter in (export_xlsx, export_docx, export_pdf):
            with self.subTest(exporter=exporter.__name__):
                with self.assertRaisesRegex(ValueError, "Итоговая сумма"):
                    exporter(self.report, bundle=bundle)
        self.assertFalse(any(path.is_file() for path in paths.data_dir().joinpath("exports").rglob("*")))

    def test_malformed_signing_metadata_blocks_all_formats(self):
        bundle = db.load_report_bundle(self.report)
        bundle["signing"] = []
        for exporter in (export_xlsx, export_docx, export_pdf):
            with self.subTest(exporter=exporter.__name__):
                with self.assertRaisesRegex(ValueError, "снимок"):
                    exporter(self.report, bundle=bundle)
        self.assertFalse(any(path.is_file() for path in paths.data_dir().joinpath("exports").rglob("*")))

    def _snapshot(self):
        person = signatories.save_local_signatory(
            {"full_name": "Учебный представитель"}, house_id=self.houses[0])
        return person, report_signing.save_selection(
            self.report, "2025-12-31", [person], privacy="house_identity")

    def test_unknown_side_cannot_bypass_privacy_or_report_review(self):
        _, snapshot = self._snapshot()
        snapshot["people"][0]["side"] = "unknown"
        snapshot["people"][0]["image"] = {"content": "PRIVATE_MARK"}
        snapshot["insert_images"] = True
        with self.assertRaisesRegex(ValueError, "снимок"):
            report_signing.public_block(snapshot)
        db.execute("UPDATE report_signing SET snapshot_json=? WHERE report_id=?",
                   (json.dumps(snapshot), self.report))
        errors = inspect_report(db.load_report_bundle(self.report))["errors"]
        self.assertTrue(any("снимок подписантов" in error for error in errors))

    def test_malformed_consent_cannot_enable_image_export(self):
        person, snapshot = self._snapshot()
        for value in ("false", "true", 1, None, [], {}):
            with self.subTest(value=value):
                broken = {**snapshot, "insert_images": value}
                with self.assertRaises(ValueError):
                    report_signing.public_block(broken)
                with self.assertRaises(ValueError):
                    report_signing.save_selection(
                        self.report, "2025-12-31", [person], insert_images=value)
                self.assertEqual(report_signing.read_snapshot(self.report), snapshot)

    def test_stamp_not_exported_without_company_representative(self):
        _, snapshot = self._snapshot()
        snapshot.update(insert_images=True, privacy="full",
                        stamp={"content": "PRIVATE_STAMP"})
        self.assertIsNone(report_signing.public_block(snapshot)["stamp"])

    def test_malformed_snapshot_fields_rejected(self):
        _, snapshot = self._snapshot()
        for changes in ({"date": 123}, {"date": "2025-02-30"},
                        {"people": []}, {"people": [None]},
                        {"privacy": []}, {"privacy": "unknown"}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    report_signing.public_block({**snapshot, **changes})


    def test_saved_invalid_claim_counts_block_review_and_all_exports(self):
        for field in ("pretensions_count", "lawsuits_count"):
            for value in (-1, 1.5, 2**53, "invalid"):
                with self.subTest(field=field, value=value):
                    db.execute(f"UPDATE report_claims SET {field}=? WHERE report_id=?",
                               (value, self.report))
                    bundle = db.load_report_bundle(self.report)
                    errors = inspect_report(bundle)["errors"]
                    self.assertTrue(any("целое неотрицательное" in error for error in errors))
                    for exporter in (export_xlsx, export_docx, export_pdf):
                        with self.assertRaisesRegex(ValueError, "целое неотрицательное"):
                            exporter(self.report)
                    db.execute(f"UPDATE report_claims SET {field}=0 WHERE report_id=?",
                               (self.report,))
        self.assertFalse(any(path.is_file() for path in paths.data_dir().joinpath("exports").rglob("*")))

    def test_claim_counts_exact_integer_boundary_is_accepted(self):
        bundle = db.load_report_bundle(self.report)
        for value in (0, 1, 2**53 - 1):
            with self.subTest(value=value):
                bundle["claims"]["pretensions_count"] = value
                bundle["claims"]["lawsuits_count"] = value
                self.assertFalse(inspect_report(bundle)["errors"])


    def test_invalid_saved_numbers_cannot_be_formatted_as_zero_or_infinity(self):
        cases = (
            ("house", "total_area"),
            ("report", "management_cost"),
            ("report", "repair_end_balance"),
            ("content", "unit_price"),
            ("content", "actual_qty"),
            ("repair", "cost"),
            ("management", "qty"),
            ("financials", "paid"),
            ("claims", "recovered_amount"),
        )
        for section, field in cases:
            for value in ("invalid", float("inf"), float("nan")):
                with self.subTest(section=section, field=field, value=value):
                    bundle = db.load_report_bundle(self.report)
                    if isinstance(bundle[section], list):
                        if not bundle[section]:
                            bundle[section].append({"name": "Учебная строка"})
                        bundle[section][0][field] = value
                    else:
                        bundle[section][field] = value
                    self.assertTrue(any("некорректное число" in error
                                        for error in inspect_report(bundle)["errors"]))
                    for exporter in (export_xlsx, export_docx, export_pdf):
                        with self.assertRaisesRegex(ValueError, "некорректное число"):
                            exporter(self.report, bundle=bundle)
        self.assertFalse(any(path.is_file() for path in paths.data_dir().joinpath("exports").rglob("*")))


if __name__ == "__main__":
    unittest.main()

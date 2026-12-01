"""Acceptance of Appendix 2 export semantics and document layout."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docx import Document
from docx.oxml.ns import qn
from openpyxl import load_workbook
from pypdf import PdfReader

from src.uk728 import db, exporters, paths, report_review


EXPORTERS = (exporters.export_docx, exporters.export_xlsx, exporters.export_pdf)
OWNER = "Платежи собственников помещений в многоквартирном доме"
TENANT = "Платежи нанимателей помещений в многоквартирном доме"
WORK = "Учебная работа"
AREA = "без учета помещений, входящих в состав общего имущества"
CLAIMS = "в том числе исполненных после отчетного периода"
EXTRA = "дополнительные услуги (оказываемые на основании решений общего собрания"


class ExportAcceptanceTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        override = patch.object(paths, "app_dir", return_value=Path(folder.name))
        override.start()
        self.addCleanup(override.stop)
        db.init_db()
        company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        house = db.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                           (company, "Учебный дом", 1234.5))
        self.report = db.create_report(company, house, 2025)
        db.execute("INSERT INTO report_content_items(report_id,name,unit_price,plan_qty,plan_cost,actual_qty,actual_cost) "
                   "VALUES(?,?,?,?,?,?,?)", (self.report, WORK, 5, 4, 20, 2, 10))
        db.execute("UPDATE report_financials SET accrued=10 WHERE report_id=?", (self.report,))
        self.bundle = db.load_report_bundle(self.report)

    def _file(self, suffix):
        generator = {"docx": exporters.export_docx, "xlsx": exporters.export_xlsx,
                     "pdf": exporters.export_pdf}[suffix]
        return generator(self.report, bundle=self.bundle)

    def _word(self):
        return Document(self._file("docx"))

    def _excel(self):
        wb = load_workbook(self._file("xlsx"), data_only=True)
        self.addCleanup(wb.close)
        return wb.active

    def _pdf(self):
        return PdfReader(str(self._file("pdf")))

    def _text(self, suffix):
        if suffix == "docx":
            doc = self._word()
            parts = [p.text for p in doc.paragraphs]
            parts.extend(cell.text for table in doc.tables for row in table.rows for cell in row.cells)
        elif suffix == "xlsx":
            parts = [str(v) for row in self._excel().values for v in row if v is not None]
        else:
            parts = [page.extract_text() or "" for page in self._pdf().pages]
        return " ".join(" ".join(parts).split())

    def _existing_exports(self):
        return set((paths.data_dir() / "exports").rglob("*.*"))

    def test_area_excludes_common_property_in_all_formats(self):
        for suffix in ("docx", "xlsx", "pdf"):
            with self.subTest(suffix=suffix):
                self.assertIn(AREA, self._text(suffix))

    def test_claims_include_enforcement_after_reporting_period(self):
        for suffix in ("docx", "xlsx", "pdf"):
            with self.subTest(suffix=suffix):
                self.assertIn(CLAIMS, self._text(suffix))

    def test_claims_include_applications_for_court_order(self):
        for suffix in ("docx", "xlsx", "pdf"):
            with self.subTest(suffix=suffix):
                self.assertIn("заявлений на выдачу судебного приказа", self._text(suffix))

    def test_section_five_mentions_additional_services_by_owners_decision(self):
        for suffix in ("docx", "xlsx", "pdf"):
            with self.subTest(suffix=suffix):
                self.assertIn(EXTRA, self._text(suffix))

    def test_repair_accrual_describes_housing_maintenance_fee(self):
        for suffix in ("docx", "xlsx", "pdf"):
            with self.subTest(suffix=suffix):
                self.assertIn("в составе платы за содержание жилого помещения", self._text(suffix))

    def test_repair_act_is_optional_when_no_signed_act(self):
        for suffix in ("docx", "xlsx", "pdf"):
            with self.subTest(suffix=suffix):
                self.assertIn("при наличии подписанного акта", self._text(suffix))

    def test_both_nonzero_payer_rows_are_present(self):
        for suffix in ("docx", "xlsx", "pdf"):
            with self.subTest(suffix=suffix):
                text = self._text(suffix)
                self.assertIn(OWNER, text)
                self.assertIn(TENANT, text)

    def test_word_page_is_a4(self):
        section = self._word().sections[0]
        self.assertAlmostEqual(section.page_width.mm, 210, places=1)
        self.assertAlmostEqual(section.page_height.mm, 297, places=1)

    def test_word_tables_fit_printable_page(self):
        doc = self._word()
        section = doc.sections[0]
        available = section.page_width - section.left_margin - section.right_margin
        for table in doc.tables:
            with self.subTest(columns=len(table.columns)):
                self.assertLessEqual(sum(column.width for column in table.columns), available + 4000)
                self.assertFalse(table.autofit)

    def test_word_tables_repeat_header_on_following_pages(self):
        for table in self._word().tables:
            self.assertIsNotNone(table.rows[0]._tr.trPr.find(qn("w:tblHeader")))

    def test_excel_fits_one_page_wide_without_limiting_height(self):
        sheet = self._excel()
        self.assertTrue(sheet.sheet_properties.pageSetUpPr.fitToPage)
        self.assertEqual(sheet.page_setup.fitToWidth, 1)
        self.assertEqual(sheet.page_setup.fitToHeight, 0)

    def test_excel_long_headers_have_more_than_default_height(self):
        sheet = self._excel()
        headers = [row[0].row for row in sheet.iter_rows()
                   if row[0].value == "N п/п"]
        self.assertEqual(len(headers), 4)
        self.assertGreater(sheet.row_dimensions[headers[2]].height, 42)

    def test_excel_long_section_title_has_wrapped_height(self):
        sheet = self._excel()
        row = next(row[0] for row in sheet.iter_rows()
                   if str(row[0].value).startswith("5. Сведения"))
        self.assertGreater(sheet.row_dimensions[row.row].height, 42)
        self.assertTrue(row.alignment.wrap_text)

    def test_excel_long_work_name_gets_additional_height(self):
        self.bundle["content"][0]["name"] = WORK + " " + "длинное наименование " * 20
        sheet = self._excel()
        row = next(row for row in sheet.iter_rows()
                   if row[1].value == self.bundle["content"][0]["name"])
        self.assertGreater(sheet.row_dimensions[row[0].row].height, 42)

    def test_excel_height_is_bounded_by_format_limit(self):
        self.assertEqual(exporters._row_height(["x" * 100000], [10]), 409)
        self.assertGreaterEqual(exporters._row_height([""], [10]), 18)

    def test_pdf_proportions_are_scaled_to_frame(self):
        widths = exporters._fit_pdf_columns([10, 30, 60], 50)
        self.assertEqual(widths, [5, 15, 30])
        self.assertEqual(exporters._fit_pdf_columns([10, 20], 50), [10, 20])

    def test_pdf_large_report_is_paginated_and_retains_last_row(self):
        self.bundle["content"] = [
            dict(self.bundle["content"][0], name=f"Учебная строка {index:03d}")
            for index in range(120)
        ]
        reader = self._pdf()
        text = " ".join(" ".join((page.extract_text() or "").split()) for page in reader.pages)
        self.assertGreater(len(reader.pages), 2)
        self.assertIn("Учебная строка 000", text)
        self.assertIn("Учебная строка 119", text)
        self.assertGreater(text.count("Наименование работы (услуги)"), 1)

    def test_pdf_font_missing_fails_before_file_creation(self):
        before = self._existing_exports()
        with patch.object(exporters.Path, "is_file", return_value=False):
            with self.assertRaisesRegex(ValueError, "кириллицы"):
                exporters.export_pdf(self.report, bundle=self.bundle)
        self.assertEqual(self._existing_exports(), before)

    def test_invalid_year_rejected_in_all_formats_without_partial_file(self):
        before = self._existing_exports()
        for year in ("../outside", 2025.5, True, 1999, 2101, None):
            modified = deepcopy(self.bundle)
            modified["report"]["year"] = year
            for generator in EXPORTERS:
                with self.subTest(year=year, generator=generator.__name__), self.assertRaises(ValueError):
                    generator(self.report, bundle=modified)
        self.assertEqual(self._existing_exports(), before)

    def test_review_rejects_fractional_year(self):
        self.bundle["report"]["year"] = 2025.5
        self.assertIn("Некорректный отчетный год.", report_review.inspect_report(self.bundle)["errors"])

    def test_review_warns_about_manual_plan_cost_without_overwriting(self):
        self.bundle["content"][0]["plan_cost"] = 0
        review = report_review.inspect_report(self.bundle)
        self.assertTrue(any("графа 6" in text for text in review["warnings"]))
        self.assertEqual(exporters._content_rows(self.bundle)[0][5], "0")

    def test_review_warns_about_actual_cost_without_overwriting(self):
        self.bundle["content"][0]["actual_cost"] = 7
        review = report_review.inspect_report(self.bundle)
        self.assertTrue(any("графа 8" in text for text in review["warnings"]))
        self.assertEqual(exporters._content_rows(self.bundle)[0][7], "7")

    def test_matching_products_do_not_trigger_formula_warning(self):
        review = report_review.inspect_report(self.bundle)
        self.assertFalse(any("графа 6" in text or "графа 8" in text for text in review["warnings"]))

    def test_all_three_generators_leave_database_unchanged(self):
        before = paths._logical_digest(paths.db_path())
        for generator in EXPORTERS:
            generator(self.report, bundle=self.bundle)
        self.assertEqual(paths._logical_digest(paths.db_path()), before)


if __name__ == "__main__":
    unittest.main()

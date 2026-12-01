"""Regression tests for the second Windows EXE acceptance pass (synthetic data)."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication
from pypdf import PdfReader

from src.uk728 import db, exporters, paths
from src.uk728.app import MainWindow
from src.uk728.mass_apply_logic import build_plan, apply_plan, OutdatedPreview
from src.uk728.utils import management_period


class AcceptanceFollowupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        override = patch.object(paths, "app_dir", return_value=Path(folder.name))
        override.start()
        self.addCleanup(override.stop)
        db.init_db()
        self.cid = db.execute("INSERT INTO companies(name) VALUES(?)", ("Synthetic company",))
        self.wid = db.execute("INSERT INTO work_items(name,category) VALUES(?,?)",
                              ("Synthetic work", "Содержание"))
        self.hid = self.house("A", "2025-08-01", "")
        self.other = self.house("B", "2026-01-01", "")
        self.inputs = dict(company_id=self.cid, work_id=self.wid, year=2025,
                           house_ids=[self.hid, self.other], mode="area", rate="2",
                           create_missing=True, update_existing=False, override_manual=False)

    def house(self, name, start, end):
        return db.execute("INSERT INTO houses(company_id,address,total_area,management_start,management_end) "
                          "VALUES(?,?,?,?,?)", (self.cid, name, 1000, start, end))

    def window(self):
        w = MainWindow()
        self.addCleanup(w.close)
        w.resize(1320, 850)
        w.show()
        self.app.processEvents()
        return w

    def test_period_intersection(self):
        self.assertEqual(management_period(2025, "", ""), ("2025-01-01", "2025-12-31", False))
        self.assertEqual(management_period(2025, "01.08.2025", "2025-11-30"),
                         ("2025-08-01", "2025-11-30", True))
        self.assertEqual(management_period(2025, "", "2025-02-01"),
                         ("2025-01-01", "2025-02-01", True))
        for first, last in (("bad", ""), ("", "bad"), ("2026-01-01", ""), ("2025-10-01", "2025-09-01")):
            self.assertIsNone(management_period(2025, first, last))

    def test_bulk_period_is_visible_and_committed_without_prorating(self):
        with closing(db.connect()) as conn:
            plan = build_plan(conn, self.inputs)
            a, b = plan["rows"]
            self.assertEqual(a["new_period"], ("2025-08-01", "2025-12-31", True))
            self.assertEqual(b["action"], "skip_period")
            self.assertEqual(plan["summary"]["cost"], 2000)
            apply_plan(conn, plan)
            r = conn.execute("SELECT period_start,period_end,show_period_note FROM reports").fetchall()
            self.assertEqual([tuple(x) for x in r], [("2025-08-01", "2025-12-31", 1)])
            self.assertEqual(conn.execute("SELECT plan_cost FROM report_content_items").fetchone()[0], 2000)

    def test_changed_period_invalidates_plan(self):
        with closing(db.connect()) as conn:
            plan = build_plan(conn, self.inputs)
            db.execute("UPDATE houses SET management_start=? WHERE id=?", ("2025-09-01", self.hid))
            with self.assertRaises(OutdatedPreview):
                apply_plan(conn, plan)
            self.assertEqual(conn.execute("SELECT count(*) FROM reports").fetchone()[0], 0)

    def test_bulk_header_updates_without_timer_and_preview_has_dates(self):
        w = self.window()
        w.navigate(5)
        ui = w.mass_tab
        ui.company.setCurrentIndex(ui.company.findData(self.cid))
        ui.work.setCurrentIndex(ui.work.findData(self.wid))
        ui.year.setValue(2025)
        ui._check_all(True)
        ui.create_missing.setChecked(True)
        ui.rate.setText("2")
        # No processEvents() or timer: the signal updates the active context immediately.
        self.assertIn("Год: 2025", w.page_header.context.text())
        self.assertIn("Домов выбрано: 2", w.page_header.context.text())
        ui.preview()
        self.assertIn("01.08.2025", ui.table.value(0, 3))
        self.assertIn("31.12.2025", ui.table.value(0, 3))
        self.assertIn("периода управления", ui.table.value(1, 7))
        self.assertIn("не пересчитываются", ui._confirmation_text(ui._preview_plan))
        ui._check_all(False)
        self.assertIn("Домов выбрано: 0", w.page_header.context.text())
        self.assertFalse(ui.apply_button.isEnabled())

    def test_create_button_is_visible_without_scrolling(self):
        w = self.window()
        w.navigate(6)
        page = w.reports_tab
        page.company_filter.setCurrentIndex(page.company_filter.findData(self.cid))
        page.house_filter.setCurrentIndex(page.house_filter.findData(self.hid))
        page.year_filter.setValue(2025)
        self.app.processEvents()
        bar = w.workspace_scroll.verticalScrollBar()
        bar.setValue(0)
        self.app.processEvents()
        self.assertTrue(page.create_report_btn.visibleRegion().contains(page.create_report_btn.rect().center()))
        db.create_report(self.cid, self.hid, 2025, "2025-08-01", "2025-12-31", True)
        page.refresh()
        self.app.processEvents()
        bar.setValue(0)
        self.app.processEvents()
        self.assertTrue(page.create_report_btn.visibleRegion().contains(page.create_report_btn.rect().center()))

    def test_pdf_section_introductions_stay_with_table_and_headers_are_readable(self):
        rid = db.create_report(self.cid, self.hid, 2025)
        bundle = db.load_report_bundle(rid)
        for count in (2, 20, 33, 46, 65):
            bundle["content"] = [
                dict(name=f"Synthetic row {i:03d} " + ("длинное наименование работы " * 3 if i % 7 == 0 else ""),
                     unit="усл.", unit_price=2, plan_qty=1, actual_qty=1, plan_cost=2, actual_cost=2)
                for i in range(count)
            ]
            reader = PdfReader(str(exporters.export_pdf(rid, bundle=bundle)))
            pages = [" ".join((p.extract_text() or "").split()) for p in reader.pages]
            joined = " ".join(pages)
            self.assertIn("1. За отчетный период", pages[0], count)
            self.assertIn("Synthetic row 000", pages[0], count)
            self.assertIn("информационно- телекоммуникационной", joined)
            self.assertIn("Единица измерения работы (услуги)", joined)
            self.assertIn("Цена (стоимость) единицы работы (услуги), руб.", joined)
            self.assertIn(f"Synthetic row {count-1:03d}", joined)
            for title, header in (
                ("1. За отчетный период", "Наименование работы (услуги)"),
                ("2. За отчетный период", "Основание проведения работы"),
                ("4. Сведения о претензионно-исковой работе", "Количество направленных претензий"),
                ("5. Сведения о начислениях", "Вид платежа"),
            ):
                page = next(p for p in pages if title in p)
                self.assertIn(header, page, (count, title))


if __name__ == "__main__":
    unittest.main()

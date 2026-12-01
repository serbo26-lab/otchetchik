"""Regression coverage for the Windows EXE manual acceptance findings.

Only synthetic fixtures; no production database, paths or report values.
"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import Qt, QPoint
from PySide6.QtWidgets import QApplication, QDialog

from src.uk728 import db
from src.uk728.app import MainWindow
from src.uk728.report_review import inspect_report
from src.uk728.reports_ui import CreateReportDialog


class RepairReviewTests(unittest.TestCase):
    def bundle(self):
        return {
            "report": {
                "id": 1, "year": 2025, "period_start": "2025-01-01",
                "period_end": "2025-12-31", "repair_start_balance": 2000,
                "repair_accrual": 10000, "repair_work_cost": 0,
                "repair_end_balance": 0,
            },
            "house": {"address": "Учебный дом", "total_area": 750},
            "company": {"name": "Учебная УО"},
            "repair": [{"name": "Учебная работа", "cost": 5000}],
        }

    def repair_warnings(self, bundle):
        return [
            warning for warning in inspect_report(bundle)["warnings"]
            if warning.startswith("Текущий ремонт:")
        ]

    def test_inconsistent_manual_values_are_reported_but_not_changed(self):
        bundle = self.bundle()
        original = copy.deepcopy(bundle)
        warnings = self.repair_warnings(bundle)
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("итога таблицы" in warning for warning in warnings))
        self.assertTrue(any("остаток на конец" in warning for warning in warnings))
        self.assertEqual(bundle, original)

    def test_consistent_signed_balance_and_empty_section(self):
        bundle = self.bundle()
        bundle["report"].update(
            repair_start_balance=-1000, repair_accrual=4000,
            repair_work_cost=5000, repair_end_balance=-2000,
        )
        self.assertEqual(self.repair_warnings(bundle), [])
        bundle["repair"] = []
        self.assertEqual(len(self.repair_warnings(bundle)), 1)
        bundle["report"].update(repair_work_cost=0, repair_end_balance=3000)
        self.assertEqual(self.repair_warnings(bundle), [])

    def test_invalid_and_overflowing_numbers_do_not_crash_review(self):
        for value in ("invalid", float("inf")):
            bundle = self.bundle()
            bundle["report"]["repair_work_cost"] = value
            self.assertTrue(inspect_report(bundle)["errors"])
        bundle = self.bundle()
        bundle["repair"][0]["cost"] = "invalid"
        self.assertTrue(inspect_report(bundle)["errors"])
        bundle["repair"] = [{"name": "Учебная работа", "cost": 1e308}] * 2
        self.assertTrue(inspect_report(bundle)["errors"])
        bundle["report"].update(repair_start_balance=1e308, repair_accrual=1e308)
        self.assertTrue(any("остаток" in warning for warning in self.repair_warnings(bundle)))


class ManualAcceptanceUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])
        cls.qt.setQuitOnLastWindowClosed(False)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        ctx = patch("src.uk728.paths.app_dir", return_value=Path(temp.name))
        ctx.start()
        self.addCleanup(ctx.stop)
        db.init_db()
        self.cid = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        self.hid = db.execute(
            "INSERT INTO houses(company_id,address,total_area,management_start,management_end) VALUES(?,?,?,?,?)",
            (self.cid, "Учебный дом", 750, "2025-07-01", "2026-03-15"),
        )

    def dialog(self, year, **kwargs):
        dlg = CreateReportDialog(year, **kwargs)
        self.addCleanup(dlg.close)
        return dlg

    def test_period_suggestion_and_explicit_full_year(self):
        dlg = self.dialog(2025, management_start="01.07.2025", management_end="2026-03-15")
        self.assertEqual(dlg.values(), (2025, "2025-07-01", "2025-12-31", True))
        dlg.year.setValue(2026)
        self.assertEqual(dlg.values(), (2026, "2026-01-01", "2026-03-15", True))
        dlg.year.setValue(2027)
        self.assertFalse(dlg.create_button.isEnabled())
        self.assertIn("не пересекается", dlg.period_hint.text())
        dlg.fill_full_year()
        self.assertTrue(dlg.create_button.isEnabled())
        self.assertEqual(dlg.values(), (2027, "2027-01-01", "2027-12-31", False))
        self.assertEqual(self.dialog(2025).values(), (2025, "2025-01-01", "2025-12-31", False))

    def window(self):
        window = MainWindow()
        self.addCleanup(window.close)
        window.resize(1320, 850)
        window.show()
        self.qt.processEvents()
        return window

    def test_create_report_uses_house_dates_and_autosave_updates_label(self):
        window = self.window()
        window.navigate(6)
        page = window.reports_tab
        page.company_filter.setCurrentIndex(page.company_filter.findData(self.cid))
        page.house_filter.setCurrentIndex(page.house_filter.findData(self.hid))
        page.year_filter.setValue(2025)
        with patch.object(CreateReportDialog, "exec", return_value=QDialog.Accepted):
            page.create_report()
        rid = page.current_id
        self.assertIsNotNone(rid)
        saved = db.load_report_bundle(rid)["report"]
        self.assertEqual((saved["period_start"], saved["period_end"], saved["show_period_note"]),
                         ("2025-07-01", "2025-12-31", 1))
        item = page.list.currentItem()
        self.assertIn("2025-07-01", item.text())
        page.period_start.setText("2025-07-15")
        page.flush_autosave()
        self.assertEqual(page.current_id, rid)
        self.assertIs(page.list.currentItem(), item)
        self.assertIn("2025-07-15", item.text())
        self.assertEqual(item.toolTip(), item.text())
        self.assertEqual(db.load_report_bundle(rid)["report"]["period_start"], "2025-07-15")

    def test_primary_actions_above_lists_and_scroll_reset(self):
        window = self.window()
        for index, page, action in (
            (0, window.company_tab, window.company_tab.add_button),
            (1, window.houses_tab, window.houses_tab.add_button),
            (6, window.reports_tab, window.reports_tab.create_report_btn),
        ):
            window.navigate(index)
            self.qt.processEvents()
            self.assertLessEqual(page.list.maximumHeight(), 240)
            self.assertLess(action.mapTo(page, QPoint(0, 0)).y(),
                            page.list.mapTo(page, QPoint(0, 0)).y())
        window.navigate(5)
        self.qt.processEvents()
        bar = window.workspace_scroll.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        bar.setValue(bar.maximum())
        window.navigate(7)
        self.qt.processEvents()
        self.assertEqual(bar.value(), 0)


if __name__ == "__main__":
    unittest.main()

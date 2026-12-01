"""Independent engineering acceptance: state transitions, scale, and invariants."""
from contextlib import closing
from decimal import Decimal
from random import Random
import sqlite3
from time import perf_counter
import unittest
from unittest.mock import Mock, patch

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from src.uk728 import backup_restore, db, exporters, mass_apply_logic, paths, reports_ui
from src.uk728.report_storage import COLUMNS
from src.uk728.property_ui import CompaniesTab, HousesTab
from src.uk728.directory_ui import CategoriesTab
from src.uk728.templates_ui import TemplatesTab
from src.uk728.ui_editors import SECTION_CONTENT, SECTION_REPAIR, SECTION_MANAGEMENT
from audit_final_fixture import FinalFixture, WORK


class EngineeringInvariantTests(FinalFixture, unittest.TestCase):
    def test_small_manual_change_is_preserved_and_protected(self):
        page = self.reports()
        page.add_content_row({"name": WORK, "unit_price": 2, "plan_qty": 1,
                              "actual_qty": 1, "source": reports_ui.MASS_SOURCE})
        page.flush_autosave()
        first = db.load_report_bundle(self.report)["content"][0]
        self.assertEqual(first["is_manual"], 0)
        page.content_table.set_value(0, 8, "2.0000001")
        page.flush_autosave()
        row = db.load_report_bundle(self.report)["content"][0]
        self.assertEqual(row["actual_cost"], 2.0000001)
        self.assertEqual(row["id"], first["id"])
        self.assertEqual(row["is_manual"], 1)
        self.assertEqual(row["source"], first["source"])

    def test_template_edit_before_first_autosave_is_manual(self):
        page = self.reports()
        for section, key in ((SECTION_CONTENT, "content"), (SECTION_REPAIR, "repair"),
                             (SECTION_MANAGEMENT, "management")):
            with self.subTest(section=section):
                item = {"name": WORK, "unit_price": 2, "plan_qty": 1,
                        "source": reports_ui.TEMPLATE_SOURCE}
                page._append_template_item(section, {**item, "work_item_id": None, "unit": "шт."}, 2)
                table = page._template_target_table(section)
                table.set_value(0, 2, "Synthetic edited work")
                page.flush_autosave()
                row = db.load_report_bundle(self.report)[key][0]
                self.assertEqual(row["name"], "Synthetic edited work")
                self.assertEqual(row["is_manual"], 1)
                self.assertEqual(row["source"], reports_ui.TEMPLATE_SOURCE)

    def test_untouched_template_remains_automatic_in_all_sections(self):
        page = self.reports()
        for section, key in ((SECTION_CONTENT, "content"), (SECTION_REPAIR, "repair"),
                             (SECTION_MANAGEMENT, "management")):
            with self.subTest(section=section):
                page._append_template_item(section, {
                    "name": WORK, "work_item_id": None, "unit": "шт.",
                    "unit_price": 2, "plan_qty": 1}, 2)
                page.flush_autosave()
                row = db.load_report_bundle(self.report)[key][0]
                self.assertEqual(row["is_manual"], 0)

    def test_snapshot_stall_is_bounded(self):
        source, destination = Mock(), Mock()

        def stalled(_target, *, pages, progress, sleep):
            self.assertGreater(pages, 0)
            self.assertGreater(sleep, 0)
            progress(sqlite3.SQLITE_BUSY, 100, 100)
            progress(sqlite3.SQLITE_LOCKED, 100, 100)

        source.backup.side_effect = stalled
        with patch.object(paths, "monotonic", side_effect=[0, 0.5, 2]):
            with self.assertRaisesRegex(TimeoutError, "копирование не продвигается"):
                paths.copy_sqlite_snapshot(source, destination, stall_timeout=1)

    def test_snapshot_progress_extends_deadline(self):
        source, destination = Mock(), Mock()

        def progressing(_target, *, pages, progress, sleep):
            for status, remaining in ((sqlite3.SQLITE_OK, 100), (sqlite3.SQLITE_OK, 50),
                                      (sqlite3.SQLITE_BUSY, 50), (sqlite3.SQLITE_DONE, 0)):
                progress(status, remaining, 200)

        source.backup.side_effect = progressing
        with patch.object(paths, "monotonic", side_effect=[0, 0.5, 1.3, 2.1, 4]):
            paths.copy_sqlite_snapshot(source, destination, stall_timeout=1)
        source.backup.assert_called_once()

    def test_both_financial_payers_and_numbered_headers_in_all_formats(self):
        from docx import Document
        from openpyxl import load_workbook
        from pypdf import PdfReader

        ident = self.make_report()
        book = load_workbook(exporters.export_xlsx(ident))
        self.addCleanup(book.close)
        sheet = book.active
        rows = list(sheet.values)
        header_indexes = [i for i, row in enumerate(rows) if row[0] == "N п/п"]
        self.assertEqual(len(header_indexes), 4)
        self.assertEqual(rows[header_indexes[0]+2][:8], tuple(range(1, 9)))
        for index, columns in zip(header_indexes[1:], (6, 4, 6)):
            self.assertEqual(rows[index+1][:columns], tuple(range(1, columns+1)))
        first = header_indexes[0] + 1
        self.assertIn(f"E{first}:F{first}", {str(r) for r in sheet.merged_cells.ranges})
        self.assertIn(f"G{first}:H{first}", {str(r) for r in sheet.merged_cells.ranges})
        financial = rows[header_indexes[-1]+2:header_indexes[-1]+4]
        self.assertEqual([row[0] for row in financial], [1, 2])
        self.assertIn("нанимателей", financial[1][1])
        self.assertEqual(financial[1][2:6], ("0", "0", "0", "0"))
        doc = Document(exporters.export_docx(ident))
        self.assertEqual([len(t.columns) for t in doc.tables], [8, 6, 4, 6])
        self.assertEqual([c.text for c in doc.tables[0].rows[2].cells],
                         [str(i) for i in range(1, 9)])
        self.assertIn("нанимателей", doc.tables[-1].rows[3].cells[1].text)
        text = " ".join(" ".join((p.extract_text() or "").split())
                        for p in PdfReader(str(exporters.export_pdf(ident))).pages)
        self.assertIn("По перечню работ", text)
        self.assertIn("Выполнено", text)
        self.assertIn("Платежи нанимателей", text)

    def test_missing_legacy_payer_is_blank_and_duplicate_is_rejected(self):
        row = {"payer_type": "Наниматели", "debt_start": 0, "accrued": 0,
               "paid": 0, "debt_end": 0}
        values = exporters._financial_table_rows({"financials": [row]})
        self.assertEqual(values[0][2:], ["", "", "", ""])
        self.assertEqual(values[1][2:], ["0", "0", "0", "0"])
        with self.assertRaisesRegex(ValueError, "повторяется"):
            exporters._financial_table_rows({"financials": [row, dict(row)]})

    def test_manual_row_cannot_be_overwritten_without_consent(self):
        work = self.work()
        ident = self.make_report()
        db.execute("INSERT INTO report_content_items(report_id,work_item_id,name,actual_cost,is_manual) "
                   "VALUES(?,?,?,?,?)", (ident, work, WORK, 17, 1))
        inputs = {"company_id": self.company, "work_id": work, "year": 2025,
                  "house_ids": [self.house], "mode": "fixed", "total": "25",
                  "update_existing": True, "override_manual": False}
        before = self.digest()
        with closing(db.connect()) as conn:
            plan = mass_apply_logic.build_plan(conn, inputs)
            self.assertEqual(plan["rows"][0]["action"], "skip_manual")
            with self.assertRaisesRegex(ValueError, "Нет изменений"):
                mass_apply_logic.apply_plan(conn, plan)
        self.assertEqual(self.digest(), before)
        inputs["override_manual"] = True
        with closing(db.connect()) as conn:
            plan = mass_apply_logic.build_plan(conn, inputs)
            self.assertEqual(plan["rows"][0]["action"], "update")
            mass_apply_logic.apply_plan(conn, plan)
        self.assertEqual(db.load_report_bundle(ident)["content"][0]["actual_cost"], 25)

    def test_create_failures_do_not_bind_wrong_record(self):
        self.category()
        self.template()
        for factory, method, table in ((CompaniesTab, "add_company", "companies"),
                                       (HousesTab, "add_house", "houses"),
                                       (CategoriesTab, "add_category", "work_categories"),
                                       (TemplatesTab, "add_template", "templates")):
            page = self.page(factory)
            if isinstance(page, HousesTab):
                page.company_filter.setCurrentIndex(page.company_filter.findData(self.company))
            with self.subTest(editor=factory.__name__):
                old_id = page.current_id
                before = self.digest()
                with patch.object(db, "execute", side_effect=sqlite3.OperationalError("synthetic")), \
                     patch.object(QMessageBox, "warning") as warning:
                    getattr(page, method)()
                warning.assert_called_once()
                self.assertEqual(page.current_id, old_id)
                self.assertEqual(self.digest(), before)
                count = db.row(f"SELECT COUNT(*) FROM {table}")[0]
                with patch.object(page, "refresh", side_effect=sqlite3.OperationalError("synthetic")):
                    getattr(page, method)()
                self.assertIsNone(page.current_id)
                self.assertFalse(page.has_unsaved_changes())
                self.assertEqual(db.row(f"SELECT COUNT(*) FROM {table}")[0], count + 1)
                page.refresh()
                self.assertEqual(page.list.count(), count + 1)

    def test_saved_report_year_follows_editor_without_losing_selection(self):
        page = self.reports()
        ident = self.report
        page.year.setValue(2026)
        page.notes.setPlainText("Synthetic moved report")
        page.flush_autosave()
        self.assertEqual(page.year_filter.value(), 2026)
        self.assertEqual(page.current_id, ident)
        self.assertEqual(db.load_report_bundle(ident)["report"]["year"], 2026)
        self.assertEqual(page.notes.toPlainText(), "Synthetic moved report")
        self.assertFalse(page._dirty_report)

    def test_explicit_filter_change_is_not_overridden_by_year_save(self):
        page = self.reports()
        ident = self.report
        other = db.create_report(self.company, self.house, 2024)
        page.year.setValue(2026)
        page.year_filter.setValue(2024)
        self.assertEqual(page.current_id, other)
        self.assertEqual(page.year_filter.value(), 2024)
        self.assertEqual(db.load_report_bundle(ident)["report"]["year"], 2026)

    def test_seeded_navigation_and_autosave_match_independent_state(self):
        rng = Random(728)
        targets = {}
        for number in range(4):
            house = db.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                               (self.company, f"Synthetic house {number}", 100+number))
            for year in (2024, 2025, 2026):
                ident = db.create_report(self.company, house, year)
                db.execute("INSERT INTO report_content_items(report_id,name,unit_price,plan_qty,plan_cost,"
                           "actual_qty,actual_cost,is_manual,position) VALUES(?,?,?,?,?,?,?,?,?)",
                           (ident, WORK, 3, 2, 6, 0, 0, 0, 1))
                targets[(house, year)] = ident
        expected = {ident: (0, "") for ident in targets.values()}
        page = self.reports()
        choices = list(targets)
        for step in range(45):
            house, year = rng.choice(choices)
            page.house_filter.setCurrentIndex(page.house_filter.findData(house))
            page.year_filter.setValue(year)
            ident = targets[(house, year)]
            self.assertEqual(page.current_id, ident)
            qty = rng.randrange(20)
            note = f"Synthetic edit {step}"
            page.content_table.set_value(0, 7, str(qty))
            page.notes.setPlainText(note)
            expected[ident] = (qty, note)
            if step % 15 == 0:
                QTest.qWait(800)
                self.assertFalse(page._dirty_report)
        page.flush_autosave()
        for ident, (qty, note) in expected.items():
            bundle = db.load_report_bundle(ident)
            self.assertEqual(bundle["content"][0]["actual_qty"], qty)
            self.assertEqual(bundle["content"][0]["actual_cost"], qty * 3)
            self.assertEqual(bundle["report"]["notes"], note)
        # Reopening reads the same persisted model, not the old widget state.
        reopened = self.page(reports_ui.ReportsTab)
        reopened.company_filter.setCurrentIndex(reopened.company_filter.findData(self.company))
        reopened.house_filter.setCurrentIndex(reopened.house_filter.findData(house))
        reopened.year_filter.setValue(year)
        self.assertEqual(reopened.current_id, targets[(house, year)])
        self.assertEqual(reopened.notes.toPlainText(), expected[targets[(house, year)]][1])


class EngineeringScaleTests(FinalFixture, unittest.TestCase):
    def test_large_database_queries_are_indexed_and_bulk_operation_is_consistent(self):
        start = perf_counter()
        work = self.work()
        houses = []
        report_ids = []
        with closing(db.connect()) as conn, conn:
            conn.execute(db.BEGIN_IMMEDIATE_SQL)
            for number in range(200):
                house = conn.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                                     (self.company, f"Synthetic house {number:03d}", 100+number)).lastrowid
                houses.append(house)
                for year in (2023, 2024, 2025, 2026):
                    report_ids.append(db.create_report_in_conn(conn, self.company, house, year))
            for table in COLUMNS:
                conn.executemany(f"INSERT INTO {table}(report_id,name,position) VALUES(?,?,?)",
                                 ((rid, f"Synthetic row {pos}", pos)
                                  for rid in report_ids for pos in range(1, 16)))
            conn.commit()
        print(f"ENGINEERING scale seed: {len(report_ids)} reports, {len(report_ids)*45} work rows, "
              f"{perf_counter()-start:.3f}s", flush=True)
        target = report_ids[-1]
        with closing(db.connect()) as conn:
            for table in COLUMNS:
                plan = " ".join(str(row[3]) for row in conn.execute(
                    f"EXPLAIN QUERY PLAN SELECT * FROM {table} WHERE report_id=? ORDER BY position,id",
                    (target,)))
                self.assertIn("SEARCH", plan.upper(), plan)
                self.assertIn("report_id=?", plan, plan)
            steps = []
            conn.set_progress_handler(lambda: steps.append(1) or 0, 100)
            for _ in range(50):
                snapshot = db.read_report_editor_snapshot(conn, target)
                self.assertEqual(len(snapshot["content"]), 15)
            conn.set_progress_handler(None, 0)
            # Deterministic VM operation budget, independent of runner speed.
            self.assertLess(len(steps), 1500)
        inputs = {"company_id": self.company, "work_id": work, "year": 2026,
                  "house_ids": houses, "mode": "monthly", "rate": "2.5", "months": 12}
        start = perf_counter()
        with closing(db.connect()) as conn:
            plan = mass_apply_logic.build_plan(conn, inputs)
            self.assertEqual(plan["summary"]["insert"], 200)
            expected = sum(Decimal(100+n) * Decimal("2.5") * 12 for n in range(200))
            self.assertEqual(Decimal(str(plan["summary"]["cost"])), expected)
            self.assertEqual(mass_apply_logic.apply_plan(conn, plan), plan["summary"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM report_content_items WHERE work_item_id=?",
                                          (work,)).fetchone()[0], 200)
            self.assertIsNone(conn.execute("PRAGMA foreign_key_check").fetchone())
        print(f"ENGINEERING scale bulk preview+apply: {perf_counter()-start:.3f}s", flush=True)
        before = self.digest()
        start = perf_counter()
        copy = paths.make_backup("manual")
        self.assertEqual(paths._logical_digest(copy, require_integrity=True), before)
        self.assertEqual(backup_restore.verify_backup(copy)["reports"], len(report_ids))
        self.assertEqual(self.digest(), before)
        print(f"ENGINEERING scale backup+verification: {perf_counter()-start:.3f}s", flush=True)


if __name__ == "__main__":
    unittest.main()

"""Financial calculation boundary and transactional acceptance tests."""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.uk728 import assistant_work_list as imports, db, paths, report_storage, template_storage, utils
from src.uk728 import mass_apply_logic as bulk


class NumericBoundaryTests(unittest.TestCase):
    def test_valid_sqlite_id_boundaries(self):
        for value in (1, "1", 2**63 - 1, str(2**63 - 1)):
            with self.subTest(value=value):
                self.assertEqual(utils.record_id(value), int(value))

    def test_empty_identity_sentinels(self):
        for value in (None, "", 0, "0"):
            with self.subTest(value=value):
                self.assertEqual(utils.record_id(value, allow_empty=True), 0)
                with self.assertRaises(ValueError):
                    utils.record_id(value)

    def test_invalid_id_types_are_not_truncated(self):
        for value in (True, False, 1.5, 1.0, 0.0, Decimal("1"), "1.5", "1e0", "١", [], {}, -1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                utils.record_id(value, allow_empty=True)

    def test_out_of_range_ids(self):
        for value in (2**63, str(2**63), "9" * 100):
            with self.subTest(value=value), self.assertRaises(ValueError):
                utils.record_id(value)

    def test_valid_total_accepts_localized_numbers_and_blanks(self):
        self.assertEqual(utils.finite_total(["1 200,50", "3\xa0000,25", None, "", -200.75]), 4000)

    def test_total_rejects_unparseable_values(self):
        for value in ("invalid", "1,2,3", [], {}, True):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "некорректное число"):
                utils.finite_total([10, value, 20])

    def test_total_rejects_nonfinite_values(self):
        for value in (float("inf"), float("nan"), "1e309", "-Infinity"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                utils.finite_total([10, value])

    def test_total_rejects_overflow_even_with_finite_operands(self):
        with self.assertRaisesRegex(ValueError, "диапазон"):
            utils.finite_total([1e308, 1e308])

    def test_exact_foreign_key_comparison_above_float_precision(self):
        key = "work_item_id"
        self.assertFalse(report_storage.same_business_data({key: 2**53}, {key: 2**53 + 1}, (key,)))
        self.assertTrue(report_storage.same_business_data({key: 2**53}, {key: 2**53}, (key,)))

    def test_bulk_amount_underflow_is_not_zero(self):
        for value in ("1e-400", "1e-1000000"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "малое"):
                bulk.amount(value, "Учебная ставка", strictly_positive=True)
        self.assertEqual(bulk.amount("0", "Учебная ставка"), Decimal(0))

    def test_bulk_product_underflow_is_not_zero(self):
        with self.assertRaisesRegex(ValueError, "диапазон"):
            bulk._calculate_row(Decimal("1e-200"), "area", Decimal("1e-200"),
                                Decimal(0), Decimal(0), 12, None)

    def test_bulk_split_preserves_zero_cent_shares_and_total(self):
        result = bulk._split_cents(Decimal("0.01"), [Decimal(1), Decimal(1), Decimal(1)])
        self.assertEqual(result, [Decimal("0.01"), Decimal(0), Decimal(0)])
        self.assertEqual(sum(result), Decimal("0.01"))

    def test_bulk_split_rejects_zero_and_negative_weights(self):
        for areas in ([], [Decimal(0)], [Decimal(-1), Decimal(2)]):
            with self.subTest(areas=areas), self.assertRaises(ValueError):
                bulk._split_cents(Decimal(10), areas)

    def test_import_rejects_unrepresentably_small_source_amount(self):
        for value in ("1e-400", "-1", "1e309", "NaN", ""):
            with self.subTest(value=value), self.assertRaises(imports.WorkListImportError):
                imports._parse_amount(value, "Учебное число")
        self.assertEqual(imports._parse_amount("0", "Учебное число"), 0)

    def test_import_rejects_underflow_of_product_of_representable_operands(self):
        row = {"id": "synthetic", "work_name": "Учебная работа", "unit_name": "шт.",
               "price": "1e-200", "volume": "1e-200", "quantity": "1", "cost": "0"}
        item = imports._candidate(row, False)
        self.assertIn("диапазон", item.problem)

    def test_import_rejects_underflow_of_combined_quantity(self):
        row = {"id": "synthetic", "work_name": "Учебная работа", "unit_name": "шт.",
               "price": "1", "volume": "1e-200", "quantity": "1e-200", "cost": "0"}
        self.assertTrue(imports._candidate(row, False).problem)

    def test_import_valid_zero_and_quantity_product(self):
        row = {"id": "synthetic", "work_name": "Учебная работа", "unit_name": "шт.",
               "price": "0", "volume": "2", "quantity": "3", "cost": "0"}
        item = imports._candidate(row, False)
        self.assertFalse(item.problem)
        self.assertEqual(item.plan_qty, 6)
        self.assertEqual(item.plan_cost, 0)

    def test_import_rejects_malformed_selection_pairs(self):
        from types import SimpleNamespace
        item = imports.Candidate("synthetic", "", "Учебная работа", "шт.",
                                 Decimal(1), Decimal(1), Decimal(1))
        preview = SimpleNamespace(items=(item,))
        for pair in (None, "xx", (imports.CONTENT,), (imports.CONTENT, "шт.", "extra"),
                     (imports.CONTENT, 123), ("unknown", "шт.")):
            with self.subTest(pair=pair), self.assertRaises(imports.WorkListImportError):
                imports._requested_rows(preview, {"synthetic": pair})


class FinancialStorageTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        override = patch.object(paths, "app_dir", return_value=Path(folder.name))
        override.start()
        self.addCleanup(override.stop)
        db.init_db()
        self.company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        self.house = db.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                                (self.company, "Учебный дом", 100))
        self.work = db.execute("INSERT INTO work_items(name,category) VALUES(?,?)",
                               ("Учебная работа", "Содержание"))
        self.report = db.create_report(self.company, self.house, 2025)

    def _inputs(self, **changes):
        return dict(company_id=self.company, work_id=self.work, year=2025,
                    house_ids=[self.house], mode="fixed", total="10", create_missing=True) | changes

    def test_bulk_invalid_ids_and_year_do_not_modify_database(self):
        before = paths._logical_digest(paths.db_path())
        with closing(db.connect()) as conn:
            for changes in ({"company_id": float(self.company)}, {"work_id": self.work + .5},
                            {"year": 2025.5}, {"house_ids": [self.house + .5]},
                            {"house_ids": None}, {"house_ids": str(self.house)}):
                raw = self._inputs(**changes)
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    bulk.build_plan(conn, raw)
        self.assertEqual(paths._logical_digest(paths.db_path()), before)

    def test_bulk_invalid_flags_do_not_authorize_overwrite(self):
        before = paths._logical_digest(paths.db_path())
        with closing(db.connect()) as conn:
            for key in ("create_missing", "update_existing", "override_manual"):
                for flag in ("false", "true", 0, 1, None):
                    raw = self._inputs(**{key: flag})
                    with self.subTest(key=key, flag=flag), self.assertRaisesRegex(ValueError, "флаг"):
                        bulk.build_plan(conn, raw)
        self.assertEqual(paths._logical_digest(paths.db_path()), before)

    def test_bulk_numeric_string_ids_remain_supported(self):
        raw = self._inputs(company_id=str(self.company), work_id=str(self.work),
                           year="2025", house_ids=[str(self.house), str(self.house)])
        with closing(db.connect()) as conn:
            plan = bulk.build_plan(conn, raw)
            self.assertEqual(plan["inputs"]["house_ids"], [self.house])
            self.assertEqual(plan["summary"]["cost"], 10)
            bulk.apply_plan(conn, plan)
        self.assertEqual(db.load_report_bundle(self.report)["content"][0]["plan_cost"], 10)

    def test_bulk_calculation_underflow_is_readonly(self):
        db.execute("UPDATE houses SET total_area=? WHERE id=?", (1e-200, self.house))
        raw = self._inputs(mode="area", rate="1e-200")
        before = paths._logical_digest(paths.db_path())
        with closing(db.connect()) as conn:
            with self.assertRaisesRegex(ValueError, "диапазон"):
                bulk.build_plan(conn, raw)
        self.assertEqual(paths._logical_digest(paths.db_path()), before)

    def test_fractional_report_row_id_rejected_without_any_write(self):
        for table in report_storage.COLUMNS:
            with self.subTest(table=table), closing(db.connect()) as conn:
                with conn:
                    conn.execute(f"INSERT INTO {table}(report_id,name) VALUES(?,?)",
                                 (self.report, "Учебная строка"))
                row = dict(conn.execute(f"SELECT * FROM {table} WHERE report_id=?",
                                        (self.report,)).fetchone())
                baseline = conn.total_changes
                invalid = row | {"id": row["id"] + .5, "name": "Учебное изменение"}
                with self.assertRaisesRegex(ValueError, "Отчет не сохранен"):
                    report_storage.sync_report_rows(conn, table, self.report, [invalid])
                self.assertEqual(conn.total_changes, baseline)

    def test_invalid_work_reference_rejected_before_report_write(self):
        with closing(db.connect()) as conn:
            table = "report_content_items"
            with conn:
                conn.execute(f"INSERT INTO {table}(report_id,name) VALUES(?,?)",
                             (self.report, "Учебная строка"))
            row = dict(conn.execute(f"SELECT * FROM {table} WHERE report_id=?",
                                    (self.report,)).fetchone())
            baseline = conn.total_changes
            for value in (True, self.work + .5, 2**63):
                invalid = row | {"work_item_id": value}
                with self.subTest(value=value), self.assertRaises(ValueError):
                    report_storage.sync_report_rows(conn, table, self.report, [invalid])
            self.assertEqual(conn.total_changes, baseline)

    def test_numeric_string_work_reference_preserves_provenance(self):
        db.execute("INSERT INTO report_content_items(report_id,work_item_id,name,source,is_manual,position) VALUES(?,?,?,?,?,?)",
                   (self.report, self.work, "Учебная строка", "synthetic", 0, 1))
        with closing(db.connect()) as conn:
            row = dict(conn.execute("SELECT * FROM report_content_items WHERE report_id=?",
                                    (self.report,)).fetchone())
            baseline = conn.total_changes
            with conn:
                report_storage.sync_report_rows(conn, "report_content_items", self.report,
                                                [row | {"work_item_id": str(self.work)}])
            self.assertEqual(conn.total_changes, baseline)

    def test_invalid_template_ids_do_not_partially_save(self):
        template = db.execute("INSERT INTO templates(name) VALUES(?)", ("Учебный шаблон",))
        item = dict(work_item_id=self.work, name="Учебная строка", unit="шт.", unit_price=2, plan_qty=3)
        with closing(db.connect()) as conn:
            with conn:
                saved = template_storage.save_template(conn, template, "Учебный шаблон", "Содержание", "", [item])
            row_id = saved[0][1]
            before = conn.total_changes
            for changes in ({"id": row_id + .5}, {"work_item_id": self.work + .5}, {"id": True}):
                invalid = item | changes
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    template_storage.save_template(conn, template, "Учебное изменение", "Содержание", "", [invalid])
            self.assertEqual(conn.total_changes, before)
            self.assertEqual(conn.execute("SELECT name FROM templates WHERE id=?", (template,)).fetchone()[0],
                             "Учебный шаблон")


if __name__ == "__main__":
    unittest.main()

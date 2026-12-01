"""Targeted coverage of defensive branches across storage, calculations and signing."""
from contextlib import closing
from datetime import date
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from src.uk728 import (
    act_images, assistant_source as source, assistant_work_list as imports,
    backup_restore, db, exporters, mass_apply_logic as bulk, paths,
    report_review, report_signing, signatories, signing_store, utils,
)


ORG = "synthetic-org"
HOUSE = "synthetic-house"
DAY = "2025-12-31"
NAME = "Учебный подписант"


def ink_image():
    picture = Image.new("RGB", (80, 40), "white")
    ImageDraw.Draw(picture).line((5, 5, 70, 30), fill="black", width=3)
    stream = BytesIO()
    picture.save(stream, format="PNG")
    return stream.getvalue()


class BoundaryBranchTests(unittest.TestCase):
    def test_optional_number_defaults_and_invalid_text(self):
        for value in (None, "", " ", "invalid", "1,2,3"):
            with self.subTest(value=value):
                self.assertEqual(utils.to_float(value, default=42), 42)
        self.assertEqual(utils.to_float("1\xa0200,25"), 1200.25)

    def test_date_object_and_missing_date_conversion(self):
        day = date(2025, 12, 31)
        self.assertEqual(utils.format_date(day), "31.12.2025")
        self.assertEqual(utils.iso_date(day), DAY)
        self.assertEqual(utils.format_date(None), "")
        self.assertEqual(utils.iso_date(None), "")

    def test_total_underflow_rejected_without_losing_small_amount(self):
        for value in ("1e-400", "-1e-400"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "малое"):
                utils.finite_total([0, value])
        self.assertEqual(utils.finite_total(["1e-300", 0]), 1e-300)

    def test_invalid_image_kind(self):
        with self.assertRaisesRegex(ValueError, "Неизвестный вид"):
            act_images.normalize_image_settings(kind="unknown")

    def test_image_numeric_conversion_failure(self):
        for value in ("invalid", [], 10**500):
            with self.subTest(value=type(value)), self.assertRaisesRegex(ValueError, "размер"):
                act_images.normalize_image_settings({"width_mm": value}, kind="signature")

    def test_image_crop_requires_coordinate_sequence(self):
        for crop in ("0011", {"0": 0, "0.1": 0, "0.9": 0, "1": 0}, [0, 0, 10**500, 1]):
            with self.subTest(crop=type(crop)), self.assertRaisesRegex(ValueError, "область"):
                act_images.normalize_image_settings({"crop": crop}, kind="signature")

    def test_image_rotation_is_exact_integer(self):
        for rotation in (False, 90.0, "90"):
            with self.subTest(rotation=rotation), self.assertRaisesRegex(ValueError, "Поворот"):
                act_images.normalize_image_settings({"rotation": rotation}, kind="stamp")

    def test_image_background_flag_is_not_truthy_string(self):
        for value in ("false", "0", None, [], 2):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "фона"):
                act_images.normalize_image_settings({"remove_background": value}, kind="stamp")
        for value in (0, False, 1, True):
            self.assertIs(act_images.normalize_image_settings(
                {"remove_background": value}, kind="stamp")["remove_background"], bool(value))

    def test_image_input_wrong_type_rejected(self):
        for value in (None, "PNG", [1, 2], 42):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "PNG или JPEG"):
                act_images.decode_act_image(value)

    def test_image_header_with_excessive_dimensions_rejected(self):
        # Mock just the decoder metadata: no enormous pixel allocation.
        fake = Mock()
        fake.size = (8001, 1)
        fake.width, fake.height = fake.size
        opened = Mock()
        opened.__enter__ = Mock(return_value=fake)
        opened.__exit__ = Mock(return_value=False)
        content = ink_image()
        with patch.object(act_images.Image, "open", return_value=opened):
            with self.assertRaisesRegex(ValueError, "8000"):
                act_images.decode_act_image(content)

    def test_image_oversized_file_rejected_before_read(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.png"
            with path.open("wb") as handle:
                handle.truncate(5 * 1024 * 1024 + 1)
            with self.assertRaisesRegex(ValueError, "5 МБ"):
                act_images.load_act_image(path)

    def test_image_without_visible_ink_rejected(self):
        white = Image.new("RGB", (8, 8), "white")
        stream = BytesIO()
        white.save(stream, format="PNG")
        content = stream.getvalue()
        with self.assertRaisesRegex(ValueError, "нет видимой"):
            act_images.prepare_act_image(content, kind="signature")

    def test_bulk_localized_nonbreaking_space(self):
        self.assertEqual(bulk.amount("1\xa0200,50", "Ставка"), Decimal("1200.50"))

    def test_bulk_invalid_months_and_missing_work(self):
        inputs = {"mode": "monthly", "company_id": 1, "work_id": 2, "year": 2025,
                  "house_ids": [1], "rate": "1", "months": 12}
        for value in (0, 13, "1.5", "invalid"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "месяцев"):
                bulk.validate_inputs(dict(inputs, months=value))
        with self.assertRaisesRegex(ValueError, "организацию и работу"):
            bulk.validate_inputs(dict(inputs, work_id=None))

    def test_bulk_invalid_decimal_read_from_database(self):
        with self.assertRaisesRegex(ValueError, "числовой показатель"):
            bulk._decimal("invalid")

    def test_bulk_other_company_and_protected_report_actions(self):
        self.assertEqual(bulk._report_skip_action(
            {"company_id": 1}, [{"company_id": 2, "status": "Черновик"}], 1),
            "skip_other_company")
        for status in ("Размещен", "Размещён", "Архив"):
            self.assertEqual(bulk._report_skip_action(
                {"company_id": 1}, [{"company_id": 1, "status": status}], 1),
                "skip_protected_report")

    def test_bulk_zero_area_does_not_override_protection(self):
        self.assertEqual(bulk._check_area_action("area", Decimal(0), "skip_manual"), "skip_manual")
        self.assertEqual(bulk._check_area_action("area", Decimal(0), "create"), "skip_area")

    def test_export_period_invalid_year_types_do_not_crash_formatter(self):
        for value in ("invalid", [], float("inf")):
            with self.subTest(value=value):
                result = exporters._period_line({"year": value, "period_start": "2025-01-01",
                                                "period_end": DAY})
                self.assertIn("01.01.2025", result)

    def test_export_empty_table_has_blank_bordered_row(self):
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Border
        workbook = Workbook()
        sheet = workbook.active
        try:
            end = exporters._write_xlsx_table(
                sheet, 1, ["A", "B"], [], 2,
                (Font(bold=True), PatternFill(), Border(), Font()))
            self.assertEqual(end, 3)
            self.assertEqual(sheet["A2"].value, "")
        finally:
            workbook.close()

    def test_report_review_missing_identity_and_invalid_dates(self):
        result = report_review.inspect_report({
            "report": {"year": 2025, "period_start": "invalid", "period_end": "invalid",
                       "publish_date": "invalid", "show_period_note": True}
        })
        joined = " ".join(result["errors"])
        for fragment in ("Отчет не выбран", "начала управления", "окончания управления",
                         "даты не заполнены", "даты размещения"):
            self.assertIn(fragment, joined)

    def test_report_review_warning_free_rendering(self):
        rendered = report_review.review_text({
            "errors": [], "warnings": [],
            "counts": {"content": 1, "repair": 1, "management": 1, "financials": 2}})
        self.assertIn("Замечаний по полноте основных полей нет", rendered)


class StorageBranchTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        override = patch.object(paths, "app_dir", return_value=self.root)
        override.start()
        self.addCleanup(override.stop)
        db.init_db()
        self.company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        self.house = db.execute("INSERT INTO houses(company_id,address,total_area) VALUES(?,?,?)",
                                (self.company, "Учебный дом", 100))
        self.report = db.create_report(self.company, self.house, 2025)

    def _digest(self):
        return paths._logical_digest(paths.db_path())

    def _source(self):
        path = self.root / "synthetic-assistant.db"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE management_organizations(id TEXT PRIMARY KEY, name TEXT, ogrn TEXT);
                CREATE TABLE houses(id TEXT PRIMARY KEY, organization_id TEXT, address TEXT,
                    charge_area TEXT, management_start_date TEXT);
                CREATE TABLE act_people(id TEXT, organization_id TEXT, house_id TEXT, data_json TEXT);
                CREATE TABLE act_organization_options(organization_id TEXT, insert_images TEXT);
            """)
            conn.execute("INSERT INTO management_organizations VALUES(?,?,?)", (ORG, "Учебная УО", "0"))
            conn.execute("INSERT INTO houses VALUES(?,?,?,?,?)", (HOUSE, ORG, "Учебный дом", "100", DAY))
        return path

    def _reject_source(self, path, message):
        digest = self._digest()
        original = path.read_bytes()
        archives = set((paths.data_dir() / "backups").glob("reporting_728_*.db"))
        with self.assertRaisesRegex(source.AssistantSourceError, message):
            source.synchronize(path, save_path=True)
        self.assertEqual(self._digest(), digest)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(set((paths.data_dir() / "backups").glob("reporting_728_*.db")), archives)

    def test_source_missing_required_column(self):
        path = self._source()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("ALTER TABLE houses DROP COLUMN address")
        self._reject_source(path, "не хватает полей")

    def test_source_invalid_sqlite_file(self):
        path = self.root / "broken.db"
        path.write_bytes(b"not a database")
        self._reject_source(path, "SQLite")

    def test_source_area_underflow_is_not_missing_or_zero(self):
        path = self._source()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE houses SET charge_area='1e-400'")
        self._reject_source(path, "некорректная площадь")

    def test_source_house_id_whitespace_does_not_create_false_link(self):
        path = self._source()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE houses SET id=id || ' '")
        self._reject_source(path, "корректный ID")

    def test_source_house_owner_whitespace_is_not_normalized_to_other_record(self):
        path = self._source()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE houses SET organization_id=organization_id || ' '")
        self._reject_source(path, "корректный ID")

    def test_source_invalid_date_rejected_before_local_backup(self):
        path = self._source()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE houses SET management_start_date='31.02.2025'")
        self._reject_source(path, "Дата начала управления")

    def test_source_orphan_person_rejected_before_local_backup(self):
        path = self._source()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("INSERT INTO act_people VALUES(?,?,?,?)",
                         ("synthetic-person", "absent", None, json.dumps({"full_name": NAME})))
        self._reject_source(path, "отсутствующую УО")

    def test_source_orphan_signing_options_rejected_before_local_backup(self):
        path = self._source()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("INSERT INTO act_organization_options VALUES(?,?)", ("absent", "1"))
        self._reject_source(path, "отсутствующей УО")

    def test_source_legacy_invalid_image_is_not_imported(self):
        self.assertIsNone(source._source_image({"signature": b"legacy invalid"}, "signature"))

    def test_source_current_invalid_image_is_rejected(self):
        with self.assertRaisesRegex(source.AssistantSourceError, "Некорректное изображение"):
            source._source_image({"signature": b"broken", "signature_settings": "{}"}, "signature")

    def test_source_flag_blank_defaults_to_false(self):
        for value in (None, "", "0", 0):
            self.assertIs(source._source_flag(value), False)

    def test_source_default_legacy_path_without_creating_directories(self):
        # Patch path lookup, not the real operating system.
        legacy = self.root / "GIS-JKH-Assistant" / "data.db"
        legacy.parent.mkdir()
        legacy.touch()
        with patch.dict("os.environ", {"LOCALAPPDATA": str(self.root), "XDG_DATA_HOME": str(self.root)}):
            self.assertEqual(source.default_source_path(), legacy)
        self.assertFalse((self.root / "GIS JKH Assistant").exists())

    def test_missing_signatory_owner_mapping_rolls_back(self):
        before = self._digest()
        with closing(db.connect()) as conn, conn:
            with self.assertRaisesRegex(source.AssistantSourceError, "сопоставить подписанта"):
                source._sync_people(conn, [{"id": "synthetic", "organization_id": "absent",
                                           "house_id": "", "data": {}, "image": None}], {})
        self.assertEqual(self._digest(), before)

    def _worklist(self, item_id="synthetic-item"):
        path = self.root / "synthetic-list.db"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE work_lists(id TEXT, house_id TEXT, base_year INTEGER, start_year INTEGER,
                    start_month INTEGER, end_year INTEGER, end_month INTEGER, status TEXT);
                CREATE TABLE work_list_items(id TEXT, work_list_id TEXT, position INTEGER,
                    work_name TEXT, work_code TEXT, price TEXT, volume TEXT, quantity TEXT,
                    cost TEXT, unit_name TEXT);
            """)
            conn.execute("INSERT INTO work_lists VALUES(?,?,?,?,?,?,?,?)",
                         ("synthetic-list", HOUSE, 2025, 2025, 1, 2025, 12, "placed"))
            conn.execute("INSERT INTO work_list_items VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (item_id, "synthetic-list", 1, "Учебная работа", "", "2", "3", "4", "24", "шт."))
        return path

    def test_worklist_missing_file_and_missing_table(self):
        missing = self.root / "missing.db"
        with self.assertRaisesRegex(imports.WorkListImportError, "недоступен"):
            imports._source_snapshot(missing, HOUSE, 2025)
        with closing(sqlite3.connect(missing)):
            pass
        with self.assertRaisesRegex(imports.WorkListImportError, "нет перечней"):
            imports._source_snapshot(missing, HOUSE, 2025)

    def test_worklist_missing_required_column(self):
        path = self._worklist()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("ALTER TABLE work_list_items DROP COLUMN price")
        with self.assertRaisesRegex(imports.WorkListImportError, "несовместим"):
            imports._source_snapshot(path, HOUSE, 2025)

    def test_worklist_no_list_and_empty_list(self):
        path = self._worklist()
        with self.assertRaisesRegex(imports.WorkListImportError, "нет перечня"):
            imports._source_snapshot(path, HOUSE, 2026)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("DELETE FROM work_list_items")
        with self.assertRaisesRegex(imports.WorkListImportError, "пуст"):
            imports._source_snapshot(path, HOUSE, 2025)

    def test_worklist_whitespace_item_identity_rejected(self):
        path = self._worklist("synthetic-item ")
        with self.assertRaisesRegex(imports.WorkListImportError, "идентификаторы"):
            imports._source_snapshot(path, HOUSE, 2025)

    def test_worklist_invalid_amount_and_missing_report(self):
        for value in ("invalid", "", None):
            with self.subTest(value=value), self.assertRaises(imports.WorkListImportError):
                imports._parse_amount(value, "Цена")
        with closing(db.connect()) as conn:
            with self.assertRaisesRegex(imports.WorkListImportError, "не существует"):
                imports._report_digest(conn, 999999)

    def test_worklist_empty_selection_performs_no_read_or_backup(self):
        preview = imports.Preview(self.report, 2025, HOUSE, self.root / "missing.db",
                                  "synthetic", "", "", "", ())
        with patch.object(imports, "_verify_source") as read, patch.object(imports, "make_backup") as backup:
            self.assertEqual(imports.apply_selected(preview, {}), imports.ImportResult())
        read.assert_not_called()
        backup.assert_not_called()

    def test_signing_unknown_option_and_missing_owner(self):
        before = self._digest()
        with self.assertRaisesRegex(ValueError, "Неизвестная настройка"):
            signing_store.save_options(self.company, unknown=True)
        with self.assertRaisesRegex(ValueError, "Параметры связанной"):
            signing_store.save_options(999999, insert_images=1)
        self.assertEqual(self._digest(), before)

    def test_signing_option_invalid_flags_are_not_coerced(self):
        before = self._digest()
        for key in ("insert_images", "customer_signature_placeholder"):
            for value in ("0", "false", 2, 0.5, None):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, "флаг"):
                    signing_store.save_options(self.company, **{key: value})
        self.assertEqual(self._digest(), before)

    def test_signing_option_expected_snapshot_and_transaction_lock(self):
        expected = signing_store.read_options(self.company)
        signing_store.save_options(self.company, expected=expected, insert_images=True)
        before = self._digest()
        with self.assertRaisesRegex(ValueError, "изменились"):
            signing_store.save_options(self.company, expected=expected, insert_images=False)
        self.assertEqual(self._digest(), before)
        self.assertEqual(signing_store.read_options(self.company)["insert_images"], 1)

    def test_signing_options_nonexistent_owner_never_writes(self):
        before = self._digest()
        content = ink_image()
        with self.assertRaises(ValueError):
            signing_store.save_signature(999999, content)
        self.assertEqual(self._digest(), before)

    def test_signing_empty_selection_and_invalid_date(self):
        with self.assertRaisesRegex(ValueError, "хотя бы одного"):
            report_signing.save_selection(self.report, DAY, [])
        with self.assertRaisesRegex(ValueError, "дату"):
            report_signing.save_selection(self.report, "invalid", [1])

    def test_signatory_house_owner_and_authority_validation(self):
        for fields in ({"full_name": ""}, {"full_name": NAME, "valid_from": "invalid"},
                       {"full_name": NAME, "valid_from": DAY, "valid_to": "2025-01-01"},
                       {"full_name": NAME, "basis_kind": "Иное"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                signatories.save_local_signatory(fields, house_id=self.house)
        self.assertEqual(signatories.count_signatories(house_id=self.house), 0)

    def test_signatory_organization_requires_start_and_basis(self):
        for fields in ({"full_name": NAME}, {"full_name": NAME, "valid_from": DAY}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                signatories.save_local_signatory(fields, company_id=self.company)

    def test_signatory_invalid_owner_combinations(self):
        for args in ({}, {"company_id": self.company, "house_id": self.house}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                signatories.list_signatories(**args)
            self.assertEqual(signatories.count_signatories(**args), 0)

    def test_schema_negative_version_and_incomplete_migration_statement(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("CREATE TABLE app_meta(key TEXT,value TEXT)")
            conn.execute("INSERT INTO app_meta VALUES('schema_version','-1')")
            with self.assertRaisesRegex(ValueError, "номер версии"):
                db.read_schema_version(conn)
            with self.assertRaisesRegex(ValueError, "Незавершенная"):
                db._execute_schema(conn, "CREATE TABLE unfinished(")
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='unfinished'").fetchone())

    def test_backup_finalize_refuses_nonstandalone_journal(self):
        conn = Mock()
        conn.execute.return_value.fetchone.return_value = ("wal",)
        with self.assertRaisesRegex(RuntimeError, "автономную"):
            paths.finalize_standalone_copy(conn)

    def test_backup_missing_path_and_cancel_without_request(self):
        with self.assertRaisesRegex(ValueError, "не найден"):
            backup_restore.verify_backup(self.root / "missing.db")
        self.assertFalse(backup_restore.cancel_restore())

    def test_backup_invalid_request_quarantine_requires_invalid_marker(self):
        before = self._digest()
        with self.assertRaisesRegex(ValueError, "изменилась"):
            backup_restore.quarantine_invalid_restore_request()
        self.assertEqual(self._digest(), before)


if __name__ == "__main__":
    unittest.main()

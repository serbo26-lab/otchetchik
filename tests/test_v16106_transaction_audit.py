"""SQLite failure injection and concurrent modification regressions."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.uk728 import db, paths, signatories, signing_store
from test_v1698_signing_storage import synthetic_image


class TransactionAuditTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        patcher = patch.object(paths, "app_dir", return_value=Path(folder.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_failed_initial_seed_rolls_back_all_tables(self):
        original = db.seed_defaults

        def fail_after_seed(conn):
            original(conn)
            raise sqlite3.OperationalError("synthetic interrupted seed")

        with patch.object(db, "seed_defaults", side_effect=fail_after_seed):
            with self.assertRaisesRegex(sqlite3.OperationalError, "interrupted seed"):
                db.init_db()
        with closing(sqlite3.connect(paths.db_path())) as conn:
            self.assertEqual(conn.execute("SELECT name FROM sqlite_master").fetchall(), [])
        db.init_db()
        self.assertEqual(db.row("SELECT COUNT(*) FROM work_items")[0], 7)

    def test_failed_late_migration_restores_schema_and_data(self):
        db.init_db()
        db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        db.execute("ALTER TABLE houses DROP COLUMN agreement_valid_to")
        db.execute("UPDATE app_meta SET value='12' WHERE key='schema_version'")
        baseline = paths._logical_digest(paths.db_path())
        original = db._table_columns

        def fail_late(conn, table):
            if table == "work_categories":
                raise sqlite3.OperationalError("synthetic late migration failure")
            return original(conn, table)

        with patch.object(db, "_table_columns", side_effect=fail_late):
            with self.assertRaisesRegex(sqlite3.OperationalError, "late migration failure"):
                db.init_db()
        self.assertEqual(paths._logical_digest(paths.db_path()), baseline)
        backups = list((paths.data_dir() / "backups").glob("reporting_728_before_schema_*.db"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(paths._logical_digest(backups[0]), baseline)
        db.init_db()
        self.assertEqual(db.row("SELECT value FROM app_meta WHERE key='schema_version'")[0],
                         str(db.SCHEMA_VERSION))
        self.assertEqual(db.row("SELECT name FROM companies")[0], "Учебная УО")
        with closing(db.connect()) as conn:
            self.assertIn("agreement_valid_to", db._table_columns(conn, "houses"))

    def test_report_creation_rolls_back_if_claims_insert_fails(self):
        db.init_db()
        company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        house = db.execute("INSERT INTO houses(company_id,address) VALUES(?,?)",
                           (company, "Учебный дом"))
        db.execute("""CREATE TRIGGER synthetic_claims_failure BEFORE INSERT ON report_claims
                      BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        before = paths._logical_digest(paths.db_path())
        with self.assertRaises(sqlite3.IntegrityError):
            db.create_report(company, house, 2025)
        self.assertEqual(paths._logical_digest(paths.db_path()), before)

    def test_signatory_deletion_rejects_changed_image_during_backup(self):
        db.init_db()
        company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        person = signatories.save_local_signatory(
            {"full_name": "Учебный руководитель", "basis_kind": "Устав",
             "valid_from": "2025-01-01"}, company_id=company)
        signing_store.save_signature(person, synthetic_image(), "first.png")

        def backup_and_edit(reason):
            guard = paths.make_backup(reason)
            signing_store.save_signature(person, synthetic_image(), "second.png")
            return guard

        with patch.object(signatories, "make_backup", side_effect=backup_and_edit):
            with self.assertRaisesRegex(ValueError, "изменились"):
                signatories.delete_local_signatory(person, company_id=company)
        self.assertEqual(signing_store.read_signature(person)["name"], "second.png")
        self.assertIsNotNone(db.row("SELECT id FROM signatories WHERE id=?", (person,)))
        signatories.delete_local_signatory(person, company_id=company)
        self.assertIsNone(db.row("SELECT id FROM signatories WHERE id=?", (person,)))
        self.assertEqual(signing_store.read_signature(person), {})

    def test_schema_helper_does_not_commit_and_rejects_incomplete_sql(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.execute("BEGIN")
            db._execute_schema(conn, "CREATE TABLE synthetic(id INTEGER);")
            self.assertTrue(conn.in_transaction)
            with self.assertRaisesRegex(ValueError, "Незавершенная"):
                db._execute_schema(conn, "CREATE TABLE unfinished(")
            conn.rollback()
            self.assertEqual(conn.execute("SELECT name FROM sqlite_master").fetchall(), [])


    def test_invalid_previous_balances_prevent_report_creation(self):
        db.init_db()
        company = db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная УО",))
        house = db.execute("INSERT INTO houses(company_id,address) VALUES(?,?)",
                           (company, "Учебный дом"))
        previous = db.create_report(company, house, 2025)
        for table, field in (("reports", "repair_end_balance"),
                             ("report_financials", "debt_end")):
            condition = "id=?" if table == "reports" else "report_id=?"
            for invalid in ("invalid", float("inf"), float("-inf")):
                with self.subTest(table=table, invalid=invalid):
                    db.execute(f"UPDATE {table} SET {field}=? WHERE {condition}",
                               (invalid, previous))
                    before = paths._logical_digest(paths.db_path())
                    with self.assertRaisesRegex(ValueError, "Некорректный остаток"):
                        db.create_report(company, house, 2026)
                    self.assertEqual(paths._logical_digest(paths.db_path()), before)
            db.execute(f"UPDATE {table} SET {field}=? WHERE {condition}", (100, previous))
        created = db.create_report(company, house, 2026)
        bundle = db.load_report_bundle(created)
        self.assertEqual(bundle["report"]["repair_start_balance"], 100)
        self.assertEqual([row["debt_start"] for row in bundle["financials"]], [100, 100])


if __name__ == "__main__":
    unittest.main()

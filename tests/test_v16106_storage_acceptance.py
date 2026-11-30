"""Storage subsystem acceptance matrix. All records are synthetic."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from src.uk728 import assistant_source, assistant_work_list, backup_restore, db, paths, signing_store


ORG = "synthetic-org"
HOUSE = "synthetic-house"
SOURCE = "synthetic_assistant.db"
ARCHIVE_PATTERN = "reporting_728_*.db"
MARKER = ".restore_request.json"
SYNTHETIC_COMPANY = "Учебная УО"
SOURCE_ERROR = assistant_source.AssistantSourceError


class StorageAcceptanceTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        override = patch.object(paths, "app_dir", return_value=self.root)
        override.start()
        self.addCleanup(override.stop)
        db.init_db()

    def _digest(self):
        return paths._logical_digest(paths.db_path())

    def _archive(self):
        return set((paths.data_dir() / "backups").glob(ARCHIVE_PATTERN))

    def _source(self):
        source = self.root / SOURCE
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.executescript("""
                CREATE TABLE management_organizations(id TEXT PRIMARY KEY, name TEXT, ogrn TEXT);
                CREATE TABLE houses(id TEXT PRIMARY KEY, organization_id TEXT, address TEXT);
                CREATE TABLE act_organization_options(organization_id TEXT, insert_images TEXT,
                    customer_signature_placeholder TEXT);
                CREATE TABLE act_people(id TEXT, organization_id TEXT, house_id TEXT, data_json TEXT);
            """)
            conn.execute("INSERT INTO management_organizations VALUES(?,?,?)", (ORG, SYNTHETIC_COMPANY, "0"))
            conn.execute("INSERT INTO houses VALUES(?,?,?)", (HOUSE, ORG, "Учебный дом"))
        return source

    def _assert_source_rejected(self, source, message):
        before = self._digest()
        archive = self._archive()
        source_hash = hashlib.sha256(source.read_bytes()).digest()
        with self.assertRaisesRegex(SOURCE_ERROR, message):
            assistant_source.synchronize(source, save_path=True)
        self.assertEqual(self._digest(), before)
        self.assertEqual(self._archive(), archive)
        self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), source_hash)

    def _new_copy(self):
        db.execute("INSERT INTO companies(name) VALUES(?)", (SYNTHETIC_COMPANY,))
        return paths.make_backup("manual")

    def _assert_copy_rejected(self, copy, message):
        before = self._digest()
        archive = self._archive()
        with self.assertRaisesRegex(ValueError, message):
            backup_restore.verify_backup(copy)
        with self.assertRaisesRegex(ValueError, message):
            backup_restore.stage_restore(copy)
        self.assertEqual(self._digest(), before)
        self.assertEqual(self._archive(), archive)
        self.assertIsNone(backup_restore.pending_restore())

    def test_connection_failure_closes_partially_initialized_handle(self):
        connection = MagicMock()
        connection.execute.side_effect = sqlite3.OperationalError("synthetic setup failure")
        target = paths.db_path()
        with patch.object(db.sqlite3, "connect", return_value=connection):
            with self.assertRaisesRegex(sqlite3.OperationalError, "setup failure"):
                db.connect(target)
        connection.close.assert_called_once()

    def test_wal_unavailable_does_not_disable_other_connection_settings(self):
        connection = MagicMock()

        def execute(statement):
            if statement == "PRAGMA journal_mode = WAL":
                raise sqlite3.OperationalError("synthetic busy")
            return None

        connection.execute.side_effect = execute
        target = paths.db_path()
        with patch.object(db.sqlite3, "connect", return_value=connection):
            self.assertIs(db.connect(target), connection)
        connection.execute.assert_any_call("PRAGMA foreign_keys = ON")
        connection.execute.assert_any_call("PRAGMA busy_timeout = 30000")
        connection.close.assert_not_called()

    def test_invalid_backup_reason_does_not_create_files(self):
        before = self._digest()
        archive = self._archive()
        for reason in ("../outside", "nested/name", "bad\\name", "", None, "name:stream"):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, "Недопустимое имя"):
                    paths.make_backup(reason)
        self.assertEqual(self._archive(), archive)
        self.assertEqual(self._digest(), before)

    def test_missing_live_database_does_not_create_empty_backup(self):
        paths.db_path().unlink()
        self.assertIsNone(paths.make_backup("manual"))
        self.assertFalse(paths.db_path().exists())
        self.assertEqual(self._archive(), set())

    def test_matching_standalone_backup_is_reused(self):
        copy = self._new_copy()
        self.assertEqual(paths.make_backup("before_assistant_sync", reuse_existing=True), copy)
        self.assertIsNone(paths.make_backup("auto"))
        self.assertEqual(self._archive(), {copy})

    def test_identical_wal_backup_is_not_reused(self):
        copy = self._new_copy()
        with closing(sqlite3.connect(copy)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        self.assertEqual(paths._logical_digest(copy), self._digest())
        new_copy = paths.make_backup("before_assistant_sync", reuse_existing=True)
        self.assertNotEqual(new_copy, copy)
        self.assertEqual(paths._logical_digest(new_copy), self._digest())
        with closing(sqlite3.connect(new_copy)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")

    def test_integrity_failure_never_skips_protective_backup(self):
        copy = self._new_copy()
        original = paths._logical_digest

        def reject_old(path, *, require_integrity=False):
            if path == copy and require_integrity:
                raise sqlite3.DatabaseError("synthetic index corruption")
            return original(path, require_integrity=require_integrity)

        with patch.object(paths, "_logical_digest", side_effect=reject_old):
            new_copy = paths.make_backup("before_assistant_sync", reuse_existing=True)
        self.assertNotEqual(new_copy, copy)
        self.assertEqual(paths._logical_digest(new_copy), self._digest())

    def test_backup_failure_removes_private_sqlite_sidecars(self):
        before = self._digest()
        folder = paths.data_dir() / "backups"

        def fail_after_copy(conn):
            temporary = Path(conn.execute("PRAGMA database_list").fetchone()[2])
            temporary.with_name(temporary.name + "-journal").write_bytes(b"synthetic")
            raise RuntimeError("synthetic finalization failure")

        with patch.object(paths, "finalize_standalone_copy", side_effect=fail_after_copy):
            with self.assertRaisesRegex(RuntimeError, "finalization failure"):
                paths.make_backup("manual")
        self.assertFalse(list(folder.iterdir()))
        self.assertEqual(self._digest(), before)

    def test_archive_rotation_failure_does_not_invalidate_published_backup(self):
        with patch.object(paths, "cleanup_backups", side_effect=OSError("synthetic archive lock")):
            with self.assertLogs(paths.__name__, level="WARNING"):
                copy = paths.make_backup("manual")
        self.assertTrue(copy.is_file())
        self.assertEqual(paths._logical_digest(copy), self._digest())

    def test_restore_rejects_hard_link_to_live_database(self):
        alias = self.root / "alias.db"
        os.link(paths.db_path(), alias)
        before = self._digest()
        with self.assertRaisesRegex(ValueError, "рабочую базу"):
            backup_restore.stage_restore(alias)
        self.assertEqual(self._digest(), before)
        self.assertIsNone(backup_restore.pending_restore())

    def test_assistant_source_rejects_hard_link_to_live_database(self):
        alias = self.root / SOURCE
        os.link(paths.db_path(), alias)
        self._assert_source_rejected(alias, "собственная база")

    def test_work_list_source_rejects_hard_link_to_live_database(self):
        alias = self.root / SOURCE
        os.link(paths.db_path(), alias)
        before = self._digest()
        with self.assertRaisesRegex(assistant_work_list.WorkListImportError, "база Отчётчика"):
            assistant_work_list._source_snapshot(alias, HOUSE, 2025)
        self.assertEqual(self._digest(), before)

    def test_pending_snapshot_cannot_be_hard_link_to_live_database(self):
        name = ".restore_pending_" + "a" * 32 + ".db"
        snapshot = paths.data_dir() / "backups" / name
        os.link(paths.db_path(), snapshot)
        marker = paths.data_dir() / MARKER
        marker.write_text(json.dumps({"snapshot": name, "sha256": "a" * 64}), encoding="utf-8")
        before = self._digest()
        with self.assertRaises(ValueError):
            backup_restore.apply_pending_restore()
        with self.assertRaises(ValueError):
            backup_restore.cancel_restore()
        preserved = backup_restore.quarantine_invalid_restore_request()
        self.assertTrue(preserved.is_file())
        self.assertEqual(self._digest(), before)
        self.assertTrue(snapshot.is_file())

    def test_current_backup_requires_primary_key(self):
        copy = self._new_copy()
        with closing(sqlite3.connect(copy)) as conn, conn:
            conn.execute("DROP TABLE report_signing")
            conn.execute("CREATE TABLE report_signing(report_id INTEGER, snapshot_json TEXT)")
        self._assert_copy_rejected(copy, "первичный ключ")

    def test_current_backup_requires_unique_payer_key(self):
        copy = self._new_copy()
        with closing(sqlite3.connect(copy)) as conn, conn:
            conn.execute("DROP TABLE report_financials")
            conn.execute("""CREATE TABLE report_financials(
                id INTEGER PRIMARY KEY, report_id INTEGER REFERENCES reports(id) ON DELETE CASCADE,
                payer_type TEXT, debt_start REAL, accrued REAL, paid REAL, debt_end REAL, notes TEXT)""")
        self._assert_copy_rejected(copy, "ограничение уникальности")

    def test_current_backup_requires_cascading_report_relationship(self):
        copy = self._new_copy()
        with closing(sqlite3.connect(copy)) as conn, conn:
            conn.execute("DROP TABLE report_signing")
            conn.execute("CREATE TABLE report_signing(report_id INTEGER PRIMARY KEY, snapshot_json TEXT)")
        self._assert_copy_rejected(copy, "обязательная связь")

    def test_legacy_backup_can_still_be_migrated(self):
        copy = self._new_copy()
        with closing(sqlite3.connect(copy)) as conn, conn:
            conn.execute("DROP TABLE report_signing")
            conn.execute("UPDATE app_meta SET value='12' WHERE key='schema_version'")
        self.assertEqual(backup_restore.verify_backup(copy)["schema_version"], 12)
        backup_restore.stage_restore(copy)
        guard = backup_restore.apply_pending_restore()
        self.assertTrue(guard.is_file())
        db.init_db()
        self.assertEqual(backup_restore.verify_backup(paths.db_path())["schema_version"], db.SCHEMA_VERSION)
        self.assertEqual(db.row("SELECT name FROM companies")[0], SYNTHETIC_COMPANY)

    def test_restore_cleanup_failure_does_not_report_uncommitted_restore(self):
        copy = self._new_copy()
        expected = paths._logical_digest(copy)
        request = backup_restore.stage_restore(copy)
        staged = paths.data_dir() / "backups" / request["snapshot"]
        db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебное изменение",))
        before = self._digest()
        original = paths.remove_private_snapshot

        def fail_for_staged(path):
            if path.resolve() == staged.resolve():
                raise PermissionError("synthetic lock")
            return original(path)

        with patch.object(paths, "remove_private_snapshot", side_effect=fail_for_staged):
            with self.assertLogs(paths.__name__, level="WARNING"):
                guard = backup_restore.apply_pending_restore()
        self.assertIsNone(backup_restore.pending_restore())
        self.assertEqual(self._digest(), expected)
        self.assertEqual(paths._logical_digest(guard), before)
        self.assertTrue(staged.is_file())

    def test_cancel_cleanup_failure_keeps_database_and_clears_request(self):
        copy = self._new_copy()
        request = backup_restore.stage_restore(copy)
        staged = paths.data_dir() / "backups" / request["snapshot"]
        before = self._digest()
        with patch.object(paths, "remove_private_snapshot", side_effect=PermissionError("synthetic lock")):
            with self.assertLogs(paths.__name__, level="WARNING"):
                self.assertTrue(backup_restore.cancel_restore())
        self.assertIsNone(backup_restore.pending_restore())
        self.assertTrue(staged.is_file())
        self.assertEqual(self._digest(), before)

    def test_cancel_removes_only_staged_file_and_its_sidecars(self):
        copy = self._new_copy()
        request = backup_restore.stage_restore(copy)
        staged = paths.data_dir() / "backups" / request["snapshot"]
        sidecars = [staged.with_name(staged.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
        for sidecar in sidecars:
            sidecar.write_bytes(b"synthetic")
        self.assertTrue(backup_restore.cancel_restore())
        self.assertFalse(staged.exists())
        self.assertTrue(all(not sidecar.exists() for sidecar in sidecars))
        self.assertTrue(copy.exists())

    def test_duplicate_organization_signing_options_rejected_before_backup(self):
        source = self._source()
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.executemany("INSERT INTO act_organization_options VALUES(?,?,?)",
                             [(ORG, "0", "0"), (ORG, "1", "1")])
        self._assert_source_rejected(source, "Повторный или пустой ID")

    def test_empty_organization_signing_options_owner_rejected(self):
        source = self._source()
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("INSERT INTO act_organization_options VALUES('', '0', '0')")
        self._assert_source_rejected(source, "Повторный или пустой ID")

    def test_invalid_source_signing_flags_rejected_before_backup(self):
        source = self._source()
        for flag in ("2", "-1", "false", "invalid"):
            with self.subTest(flag=flag):
                with closing(sqlite3.connect(source)) as conn, conn:
                    conn.execute("DELETE FROM act_organization_options")
                    conn.execute("INSERT INTO act_organization_options VALUES(?,?,?)", (ORG, flag, "0"))
                self._assert_source_rejected(source, "Некорректный флаг")

    def test_text_zero_and_one_signing_flags_are_not_python_truthiness(self):
        source = self._source()
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("INSERT INTO act_organization_options VALUES(?,?,?)", (ORG, "0", "1"))
        assistant_source.synchronize(source, save_path=True)
        company = db.row("SELECT id FROM companies WHERE assistant_source_id=?", (ORG,))[0]
        options = signing_store.read_options(company)
        self.assertFalse(options["insert_images"])
        self.assertTrue(options["customer_signature_placeholder"])
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("UPDATE act_organization_options SET insert_images='1',customer_signature_placeholder='0'")
        assistant_source.synchronize(source)
        options = signing_store.read_options(company)
        self.assertTrue(options["insert_images"])
        self.assertFalse(options["customer_signature_placeholder"])

    def test_non_string_source_signatory_name_is_not_invented(self):
        source = self._source()
        for name in (42, ["synthetic"], {"name": "synthetic"}):
            with self.subTest(name=name):
                with closing(sqlite3.connect(source)) as conn, conn:
                    conn.execute("DELETE FROM act_people")
                    conn.execute("INSERT INTO act_people VALUES(?,?,?,?)",
                                 ("synthetic-person", ORG, None, json.dumps({"full_name": name})))
                self._assert_source_rejected(source, "не содержит ФИО")

    def test_equal_names_and_addresses_have_stable_source_order(self):
        source = self._source()
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("INSERT INTO management_organizations VALUES(?,?,?)",
                         ("a-org", SYNTHETIC_COMPANY, "0"))
            conn.execute("INSERT INTO houses VALUES(?,?,?)", ("a-house", "a-org", "Учебный дом"))
        snapshot = assistant_source.read_source(source)
        self.assertEqual([org["id"] for org in snapshot.organizations], ["a-org", ORG])
        self.assertEqual([house["id"] for house in snapshot.houses], ["a-house", HOUSE])
        assistant_source.synchronize(source, save_path=True)
        before = self._digest()
        archive = self._archive()
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("DELETE FROM houses WHERE id=?", ("a-house",))
            conn.execute("INSERT INTO houses VALUES(?,?,?)", ("a-house", "a-org", "Учебный дом"))
            conn.execute("DELETE FROM management_organizations WHERE id=?", ("a-org",))
            conn.execute("INSERT INTO management_organizations VALUES(?,?,?)", ("a-org", SYNTHETIC_COMPANY, "0"))
        self.assertTrue(assistant_source.synchronize(source).unchanged)
        self.assertEqual(self._digest(), before)
        self.assertEqual(self._archive(), archive)


if __name__ == "__main__":
    unittest.main()

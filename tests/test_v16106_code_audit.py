"""Audit regressions: malformed restore metadata, import overflow, Windows paths."""
from contextlib import closing
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.uk728 import assistant_source, db, paths
from src.uk728.backup_restore import (
    apply_pending_restore, pending_restore, quarantine_invalid_restore_request, stage_restore,
)


class AuditStorageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        patcher = patch.object(paths, "app_dir", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()

    def test_restore_metadata_validation_does_not_modify_live_database(self):
        db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная организация",))
        copy = paths.make_backup("manual")
        request = stage_restore(copy)
        db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная новая запись",))
        marker = paths.data_dir() / ".restore_request.json"
        baseline = paths._logical_digest(paths.db_path())
        variants = (
            {"sha256": None}, {"sha256": 123}, {"sha256": "bad"},
            {"summary": []}, {"summary": "invalid"},
            {"summary": {"logical_digest": 123}},
            {"summary": {"logical_digest": "bad"}},
        )
        for fields in variants:
            with self.subTest(fields=fields):
                marker.write_text(json.dumps(request | fields), encoding="utf-8")
                with self.assertRaises(ValueError):
                    pending_restore()
                with self.assertRaises(ValueError):
                    apply_pending_restore()
                self.assertEqual(paths._logical_digest(paths.db_path()), baseline)
                saved = quarantine_invalid_restore_request()
                self.assertTrue(saved.is_file())
                self.assertFalse(marker.exists())
                self.assertTrue((paths.data_dir() / "backups" / request["snapshot"]).is_file())

    def test_area_overflow_rejected_without_changes_to_either_database(self):
        source = self.root / "synthetic_assistant.db"
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.executescript("""
                CREATE TABLE management_organizations(id TEXT, name TEXT, ogrn TEXT);
                CREATE TABLE houses(id TEXT, organization_id TEXT, address TEXT,
                                    residential_area TEXT, non_residential_area TEXT, charge_area TEXT);
                INSERT INTO management_organizations VALUES('org-test','Учебная УО','0');
                INSERT INTO houses VALUES('house-test','org-test','Учебный объект','100','200','300');
            """)
        assistant_source.synchronize(source)
        original = paths._logical_digest(paths.db_path())
        initial_backups = set((paths.data_dir() / "backups").glob("*.db"))
        for values in (("100", "200", "1e309"), ("1e309", "200", "300"),
                       ("1e308", "1e308", None)):
            with self.subTest(values=values):
                with closing(sqlite3.connect(source)) as conn, conn:
                    conn.execute("UPDATE houses SET residential_area=?,non_residential_area=?,charge_area=?", values)
                source_digest = hashlib.sha256(source.read_bytes()).digest()
                with self.assertRaises(assistant_source.AssistantSourceError):
                    assistant_source.synchronize(source)
                self.assertEqual(paths._logical_digest(paths.db_path()), original)
                self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), source_digest)
                self.assertEqual(set((paths.data_dir() / "backups").glob("*.db")), initial_backups)

    def test_windows_device_names_and_control_characters(self):
        for name in ("CON", "nul.txt", "COM1", "LPT9.db", "AUX", "PRN"):
            with self.subTest(name=name):
                self.assertEqual(paths.safe_filename(name), "_" + name)
        self.assertEqual(paths.safe_filename("Учебный\x00дом"), "Учебный_дом")
        self.assertEqual(paths.safe_filename("Обычный дом"), "Обычный дом")
        folder = paths.export_dir("CON", 2025, "NUL")
        self.assertEqual(folder.name, "_NUL")
        self.assertEqual(folder.parent.parent.name, "_CON")
        self.assertTrue(folder.is_dir())


    def test_export_year_cannot_escape_exports_directory(self):
        root = (paths.data_dir() / "exports").resolve()
        for year in ("../../outside", "..", "CON", "C:/outside"):
            with self.subTest(year=year):
                folder = paths.export_dir("Учебная УО", year, "Учебный дом")
                self.assertTrue(folder.resolve().is_relative_to(root))
                self.assertEqual(folder.parent.parent.parent.resolve(), root)

    def test_backup_rotation_survives_disappearing_archive_entry(self):
        db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебная запись",))
        old = paths.make_backup("auto")
        db.execute("INSERT INTO companies(name) VALUES(?)", ("Учебное изменение",))
        current = paths.make_backup("auto")
        manual = paths.make_backup("manual")
        original_stat = Path.stat

        def stat_or_fail(path, *args, **kwargs):
            if path == old:
                raise FileNotFoundError("synthetic unavailable archive")
            return original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", new=stat_or_fail):
            paths.cleanup_backups(max_files=1)
        self.assertTrue(current.exists())
        self.assertTrue(manual.exists())
        self.assertTrue(old.exists())
        paths.cleanup_backups(max_files=1)
        self.assertFalse(old.exists())


    def test_combined_source_and_local_area_overflow_rolls_back_sync(self):
        source = self.root / "synthetic_assistant.db"
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.executescript("""
                CREATE TABLE management_organizations(id TEXT, name TEXT, ogrn TEXT);
                CREATE TABLE houses(id TEXT, organization_id TEXT, address TEXT,
                                    residential_area TEXT, non_residential_area TEXT, charge_area TEXT);
                INSERT INTO management_organizations VALUES('org-test','Учебная УО','0');
                INSERT INTO houses VALUES('house-test','org-test','Учебный объект',NULL,'100',NULL);
            """)
        assistant_source.synchronize(source)
        db.execute("UPDATE houses SET residential_area=?,total_area=? WHERE assistant_source_id=?",
                   (1e308, 1e308, "house-test"))
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("UPDATE houses SET non_residential_area='1e308'")
            conn.execute("UPDATE management_organizations SET name='Учебное изменение'")
        before = paths._logical_digest(paths.db_path())
        source_digest = hashlib.sha256(source.read_bytes()).digest()
        with self.assertRaisesRegex(assistant_source.AssistantSourceError, "сумма площадей"):
            assistant_source.synchronize(source)
        self.assertEqual(paths._logical_digest(paths.db_path()), before)
        self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), source_digest)
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("UPDATE houses SET non_residential_area='200'")
        db.execute("UPDATE houses SET residential_area=300,total_area=400 WHERE assistant_source_id=?",
                   ("house-test",))
        assistant_source.synchronize(source)
        self.assertEqual(db.row("SELECT total_area FROM houses WHERE assistant_source_id=?",
                                ("house-test",))[0], 500)
        self.assertTrue(assistant_source.synchronize(source).unchanged)

    def test_whitespace_in_organization_id_is_rejected_before_backup(self):
        source = self.root / "synthetic_assistant.db"
        with closing(sqlite3.connect(source)) as conn, conn:
            conn.executescript("""
                CREATE TABLE management_organizations(id TEXT, name TEXT, ogrn TEXT);
                CREATE TABLE houses(id TEXT, organization_id TEXT, address TEXT);
                INSERT INTO management_organizations VALUES(' org-test ','Учебная УО','0');
                INSERT INTO houses VALUES('house-test','org-test','Учебный объект');
            """)
        before = paths._logical_digest(paths.db_path())
        backups = set((paths.data_dir() / "backups").glob("*.db"))
        with self.assertRaisesRegex(assistant_source.AssistantSourceError, "некорректный ID УО"):
            assistant_source.synchronize(source)
        self.assertEqual(paths._logical_digest(paths.db_path()), before)
        self.assertEqual(set((paths.data_dir() / "backups").glob("*.db")), backups)


if __name__ == "__main__":
    unittest.main()

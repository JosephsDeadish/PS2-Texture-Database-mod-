import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from automatic_backups import (
    BackupSettings,
    apply_backup_retention,
    create_automatic_backup,
    load_backup_settings,
    save_backup_failure_diagnostics,
    save_backup_settings,
)
from database import SQLiteCatalog


class AutomaticBackupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database_path = self.root / "catalog.ps2tdb"
        self.backup_directory = self.root / "backups"
        self.settings = BackupSettings(
            enabled=True,
            directory=str(self.backup_directory),
            retention_count=3,
            retention_age_days=30,
            storage_limit_mb=20,
        )

    def make_catalog(self):
        catalog = SQLiteCatalog(self.database_path)
        catalog.import_records([{
            "id": "backup-target",
            "game": "Backup Test",
            "game_serial": "SLUS-00001",
            "path": "",
            "file_name": "0000000000000001.png",
            "pcsx2_identifier": "0000000000000001",
        }])
        return catalog

    def test_settings_validate_and_round_trip_atomically(self):
        filename = self.root / "settings.json"
        save_backup_settings(filename, self.settings)
        self.assertEqual(load_backup_settings(filename), self.settings)
        with self.assertRaisesRegex(ValueError, "Choose a backup directory"):
            BackupSettings(enabled=True).validated()
        with self.assertRaisesRegex(ValueError, "interval"):
            BackupSettings(interval_minutes=0).validated()

    def test_failure_diagnostics_replace_previous_log_and_bound_detail(self):
        filename = self.root / "backup-failure.log"
        save_backup_failure_diagnostics(filename, ValueError("old failure"))
        save_backup_failure_diagnostics(filename, ValueError("x" * 140000 + " new failure"))
        contents = filename.read_text(encoding="utf-8")
        self.assertNotIn("old failure", contents)
        self.assertIn("new failure", contents)
        self.assertLess(len(contents), 131200)
        self.assertEqual(list(self.root.glob(".backup-failure.log.*.tmp")), [])

    def test_backup_uses_sqlite_snapshot_and_keeps_metadata_only(self):
        catalog = self.make_catalog()
        try:
            backup, removed = create_automatic_backup(
                self.database_path,
                self.settings,
                now=datetime(2026, 12, 23, tzinfo=timezone.utc),
            )
        finally:
            catalog.close()
        self.assertTrue(backup.is_file())
        self.assertEqual(removed, [])
        self.assertTrue(backup.name.startswith("ps2tdb-auto-"))
        with SQLiteCatalog(backup) as verified:
            self.assertIsNotNone(verified.get_texture("backup-target"))

    def test_concurrent_backups_serialize_idempotent_schema_upgrade(self):
        catalog = self.make_catalog()
        with catalog.transaction() as connection:
            connection.execute("DROP TABLE scan_summary_items")
            connection.execute("DROP TABLE scan_summaries")
            connection.execute("PRAGMA user_version=24")
        catalog.close()

        migration_barrier = threading.Barrier(2)
        migrate = SQLiteCatalog._migrate_v24_to_v25

        def synchronized_migration(instance):
            migration_barrier.wait(timeout=10)
            return migrate(instance)

        with patch.object(
            SQLiteCatalog, "_migrate_v24_to_v25", synchronized_migration,
        ):
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [
                    workers.submit(
                        create_automatic_backup,
                        self.database_path,
                        self.settings,
                    )
                    for _ in range(2)
                ]
                backups = [future.result(timeout=30)[0] for future in futures]

        self.assertEqual(len(set(backups)), 2)
        for backup in backups:
            SQLiteCatalog._validate_backup_file(backup)
        with SQLiteCatalog(self.database_path) as upgraded:
            self.assertEqual(
                upgraded.connection.execute("PRAGMA user_version").fetchone()[0],
                25,
            )

    def test_retention_uses_verified_count_age_and_storage_but_keeps_latest(self):
        catalog = self.make_catalog()
        catalog.close()
        backups = []
        for day in range(5):
            backup, _ = create_automatic_backup(
                self.database_path,
                self.settings,
                now=datetime(2026, 1, 1 + day, tzinfo=timezone.utc),
            )
            backups.append(backup)
        settings = BackupSettings(
            enabled=True,
            directory=str(self.backup_directory),
            retention_count=2,
            retention_age_days=365,
            storage_limit_mb=20,
        )
        apply_backup_retention(
            self.backup_directory,
            settings,
            now=datetime(2026, 1, 10, tzinfo=timezone.utc).timestamp(),
        )
        valid = sorted(self.backup_directory.glob("ps2tdb-auto-*.ps2tdb"))
        self.assertEqual(len(valid), 2)
        for path in valid:
            SQLiteCatalog._validate_backup_file(path)

    def test_failed_or_unverified_new_backup_never_runs_retention(self):
        catalog = self.make_catalog()
        old_backup, _ = create_automatic_backup(
            self.database_path,
            self.settings,
            now=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        catalog.close()

        def write_invalid(_catalog, filename):
            Path(filename).write_bytes(b"not a database")

        with patch.object(SQLiteCatalog, "backup_to", write_invalid):
            with self.assertRaises(sqlite3.DatabaseError):
                create_automatic_backup(
                    self.database_path,
                    self.settings,
                    now=datetime(2026, 1, 2, tzinfo=timezone.utc),
                )
        self.assertTrue(old_backup.is_file())
        SQLiteCatalog._validate_backup_file(old_backup)

    def test_retention_never_deletes_the_only_verified_backup(self):
        catalog = self.make_catalog()
        catalog.close()
        backup, _ = create_automatic_backup(
            self.database_path,
            self.settings,
            now=datetime(2020, 1, 1, tzinfo=timezone.utc),
        )
        removed = apply_backup_retention(
            self.backup_directory,
            BackupSettings(
                enabled=True,
                directory=str(self.backup_directory),
                retention_age_days=1,
                retention_count=1,
                storage_limit_mb=1,
            ),
            now=datetime(2026, 12, 23, tzinfo=timezone.utc).timestamp(),
        )
        self.assertEqual(removed, [])
        self.assertTrue(backup.is_file())


if __name__ == "__main__":
    unittest.main()

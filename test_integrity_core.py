import errno
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from database import SCHEMA_VERSION, SQLiteCatalog


class SQLiteCatalogIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database_path = self.root / "catalog.sqlite"

    @staticmethod
    def record(texture_id, path):
        return {
            "id": texture_id,
            "game": "Integrity Test Game",
            "game_serial": "SLUS-00001",
            "path": str(path),
            "file_name": f"{texture_id}.png",
            "pcsx2_identifier": texture_id,
        }

    def test_backup_is_validated_and_published(self):
        destination = self.root / "nested" / "backup.sqlite"
        with SQLiteCatalog(self.database_path) as catalog:
            catalog.import_records([
                self.record("present", self.root / "not-present.png"),
            ])
            catalog.backup_to(destination)

        with SQLiteCatalog(destination) as backup:
            self.assertEqual(backup.table_count("textures"), 1)
            self.assertEqual(
                backup.connection.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
        self.assertEqual(list(destination.parent.glob("*.backup")), [])
        self.assertEqual(list(destination.parent.glob(".*.backup")), [])
        self.assertEqual(list(destination.parent.glob(".*.backup-*")), [])

    def test_backup_validation_failure_preserves_existing_destination(self):
        destination = self.root / "backup.sqlite"
        destination.write_bytes(b"keep this destination")
        original_validate = SQLiteCatalog._validate_backup_file

        def corrupt_then_validate(filename):
            connection = sqlite3.connect(filename)
            try:
                connection.execute("DROP TABLE entities")
                connection.commit()
            finally:
                connection.close()
            original_validate(filename)

        with SQLiteCatalog(self.database_path) as catalog:
            with patch.object(
                SQLiteCatalog, "_validate_backup_file", side_effect=corrupt_then_validate
            ):
                with self.assertRaisesRegex(sqlite3.DatabaseError, "schema validation"):
                    catalog.backup_to(destination)
        self.assertEqual(destination.read_bytes(), b"keep this destination")
        self.assertEqual(list(self.root.glob(".*.backup")), [])

    def test_backup_validation_reports_actual_and_expected_schema_versions(self):
        destination = self.root / "backup.sqlite"
        with SQLiteCatalog(self.database_path) as catalog:
            catalog.backup_to(destination)
        with sqlite3.connect(destination) as connection:
            connection.execute(f"PRAGMA user_version={SCHEMA_VERSION - 1}")
        with self.assertRaisesRegex(
            sqlite3.DatabaseError,
            rf"schema version {SCHEMA_VERSION - 1}, expected {SCHEMA_VERSION}",
        ):
            SQLiteCatalog._validate_backup_file(destination)

    def test_backup_publication_failure_preserves_existing_destination(self):
        destination = self.root / "backup.sqlite"
        destination.write_bytes(b"keep this destination")
        with SQLiteCatalog(self.database_path) as catalog:
            with patch("database.os.replace", side_effect=OSError("publish failed")):
                with self.assertRaisesRegex(OSError, "publish failed"):
                    catalog.backup_to(destination)
        self.assertEqual(destination.read_bytes(), b"keep this destination")
        self.assertEqual(list(self.root.glob(".*.backup")), [])

    def test_backup_link_failure_does_not_replace_a_raced_destination(self):
        destination = self.root / "backup.sqlite"

        def race_then_fail_link(_source, target):
            Path(target).write_bytes(b"created by another writer")
            raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

        with SQLiteCatalog(self.database_path) as catalog:
            with patch("database.os.link", side_effect=race_then_fail_link):
                with self.assertRaises(OSError):
                    catalog.backup_to(destination)

        self.assertEqual(
            destination.read_bytes(),
            b"created by another writer",
        )
        self.assertEqual(list(self.root.glob(".*.backup")), [])

    def test_integrity_report_bounds_samples_and_separates_missing_files(self):
        with SQLiteCatalog(self.database_path) as catalog:
            catalog.import_records([
                self.record("missing-a", self.root / "private-a.png"),
                self.record("missing-b", self.root / "private-b.png"),
            ])
            catalog.connection.execute(
                "UPDATE textures SET local_path_key='incorrect' WHERE id='missing-a'"
            )
            catalog.connection.commit()
            external = sqlite3.connect(self.database_path)
            try:
                external.execute("PRAGMA foreign_keys=OFF")
                external.execute(
                    "INSERT INTO texture_hashes(texture_id,kind,value) "
                    "VALUES ('absent-texture','legacy','hash')"
                )
                external.commit()
            finally:
                external.close()

            report = catalog.integrity_report(max_examples=1)

        self.assertFalse(report["ok"])
        self.assertTrue(report["integrity_check"]["ok"])
        self.assertEqual(report["foreign_key_check"]["violation_count"], 1)
        self.assertEqual(len(report["foreign_key_check"]["violations"]), 1)
        mismatch = report["domain_checks"]["textures_path_key_mismatches"]
        self.assertEqual(mismatch["count"], 1)
        self.assertEqual(mismatch["examples"], ["missing-a"])
        self.assertEqual(report["missing_files"]["count"], 2)
        self.assertEqual(len(report["missing_files"]["examples"]), 1)
        self.assertNotIn(str(self.root), repr(report))

    def test_integrity_report_does_not_treat_missing_files_as_corruption(self):
        with SQLiteCatalog(self.database_path) as catalog:
            catalog.import_records([
                self.record("missing", self.root / "not-here.png"),
            ])
            report = catalog.integrity_report(max_examples=0)

        self.assertTrue(report["ok"])
        self.assertEqual(report["missing_files"]["count"], 1)
        self.assertEqual(report["missing_files"]["examples"], [])
        self.assertEqual(report["integrity_check"]["errors"], [])

    def test_integrity_report_detects_hierarchical_entity_cycles(self):
        with SQLiteCatalog(self.database_path) as catalog:
            first = catalog.create_entity("First")
            second = catalog.create_entity("Second")
            relation = catalog.connection.execute(
                "SELECT name FROM entity_relation_types WHERE hierarchical=1 LIMIT 1"
            ).fetchone()["name"]
            catalog.connection.executemany(
                """INSERT INTO entity_relationships(
                       source_entity_id,target_entity_id,relation_type,metadata_json
                   ) VALUES(?,?,?,'{}')""",
                ((first, second, relation), (second, first, relation)),
            )
            catalog.connection.commit()

            report = catalog.integrity_report(max_examples=10)

        cycles = report["domain_checks"]["hierarchical_entity_cycles"]
        self.assertEqual(cycles["count"], 2)
        self.assertEqual(set(cycles["examples"]), {first, second})

    def test_restore_validates_and_atomically_replaces_destination(self):
        backup_path = self.root / "backup.sqlite"
        destination = self.root / "restored.sqlite"
        with SQLiteCatalog(self.database_path) as catalog:
            catalog.import_records([self.record("restore-me", "")])
            catalog.backup_to(backup_path)

        destination.write_bytes(b"old destination")
        SQLiteCatalog.restore_from(backup_path, destination)
        with SQLiteCatalog(destination) as restored:
            self.assertIsNotNone(restored.get_texture("restore-me"))
        self.assertEqual(list(self.root.glob(".*.restore")), [])
        self.assertEqual(list(self.root.glob(".*.restore-*")), [])

    def test_restore_includes_committed_wal_data(self):
        destination = self.root / "restored-from-live.sqlite"
        with SQLiteCatalog(self.database_path) as live_catalog:
            live_catalog.import_records([
                self.record("committed-in-wal", self.root / "unavailable.png"),
            ])
            SQLiteCatalog.restore_from(self.database_path, destination)

        with SQLiteCatalog(destination) as restored:
            self.assertIsNotNone(restored.get_texture("committed-in-wal"))
        self.assertEqual(list(self.root.glob(".*.restore-*")), [])

    def test_restore_rejects_corrupt_backup_without_changing_destination(self):
        corrupt_backup = self.root / "corrupt.sqlite"
        corrupt_backup.write_bytes(b"not a sqlite database")
        destination = self.root / "destination.sqlite"
        destination.write_bytes(b"keep destination")

        with self.assertRaises(sqlite3.DatabaseError):
            SQLiteCatalog.restore_from(corrupt_backup, destination)
        self.assertEqual(destination.read_bytes(), b"keep destination")
        self.assertEqual(list(self.root.glob(".*.restore")), [])

    def test_restore_refuses_wal_shm_and_journal_sidecars(self):
        backup_path = self.root / "backup.sqlite"
        with SQLiteCatalog(self.database_path) as catalog:
            catalog.backup_to(backup_path)

        destination = self.root / "destination.sqlite"
        destination.write_bytes(b"keep destination")
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(f"{destination}{suffix}")
            sidecar.write_bytes(f"keep {suffix}".encode())
            with self.subTest(sidecar=suffix):
                with self.assertRaisesRegex(ValueError, "SQLite sidecars"):
                    SQLiteCatalog.restore_from(backup_path, destination)
                self.assertEqual(destination.read_bytes(), b"keep destination")
                self.assertEqual(sidecar.read_bytes(), f"keep {suffix}".encode())
            sidecar.unlink()

    def test_backup_and_restore_reject_same_file_aliases(self):
        with SQLiteCatalog(self.database_path) as catalog:
            with self.assertRaisesRegex(ValueError, "separate SQLite"):
                catalog.backup_to(self.database_path)
        with self.assertRaisesRegex(ValueError, "separate backup"):
            SQLiteCatalog.restore_from(self.database_path, self.database_path)


if __name__ == "__main__":
    unittest.main()

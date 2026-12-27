import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from database import SCHEMA_VERSION, SQLiteCatalog


class FileVersionClassificationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / "replacements" / "backups" / "texture.png"
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b"first version")
        self.catalog_path = self.root / "catalog.sqlite"
        self.catalog = SQLiteCatalog(self.catalog_path)
        self.addCleanup(lambda: self.catalog.close())
        self.catalog.import_records([self.record()])

    def record(self, **overrides):
        result = {
            "id": "target", "game": "Game", "game_serial": "SLUS-00001",
            "executable_crc": "A1B2C3D4", "region": "NTSC-U", "revision": "1.00",
            "path": str(self.path), "file_name": "000000000000ABCD.png",
            "pcsx2_identifier": "000000000000ABCD", "pcsx2_identifier_explicit": True,
            "source_kind": "replacement",
            "file_sha256": hashlib.sha256(self.path.read_bytes()).hexdigest(),
        }
        result.update(overrides)
        return result

    def version(self):
        return self.catalog.file_versions("target")[0]

    def confirm(self, version, **values):
        self.catalog.set_file_version_classification(
            "target", version["id"], expected=version, **values,
        )

    def test_confirm_rescan_and_new_content_are_independent(self):
        version = self.version()
        self.assertEqual((version["classification_status"], version["replacement_location"]),
                         ("suggested", "backup"))
        self.confirm(version, classification="original", dump_organization="organized")
        self.catalog.integrate_scanned_records([self.record(source_kind="dump")])
        reviewed = self.version()
        self.assertEqual(
            (reviewed["classification"], reviewed["classification_status"],
             reviewed["dump_organization"]),
            ("original", "confirmed", "organized"),
        )
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.catalog_path)
        self.assertEqual(self.version()["classification_status"], "confirmed")
        self.path.write_bytes(b"second version")
        self.catalog.attach_file_versions([("target", self.record())])
        versions = self.catalog.file_versions("target")
        self.assertEqual(len(versions), 2)
        old = next(item for item in versions if item["id"] == version["id"])
        new = next(item for item in versions if item["id"] != version["id"])
        self.assertEqual((old["classification"], old["classification_status"]),
                         ("original", "confirmed"))
        self.assertFalse(old["available"])
        self.assertEqual((new["classification"], new["classification_status"]),
                         ("replacement", "suggested"))
        self.assertEqual(self.path.read_bytes(), b"second version")

    def test_stale_review_and_changed_file_are_rejected(self):
        snapshot = self.version()
        self.confirm(snapshot, classification="replacement", replacement_location="backup")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.confirm(snapshot, classification="original")
        snapshot = self.version()
        self.path.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.confirm(snapshot, classification="original")
        self.assertEqual(self.version()["classification"], "replacement")
        with self.assertRaisesRegex(ValueError, "match"):
            self.confirm(self.version(), classification="original",
                         replacement_location="backup")

    def test_independent_version_documentation_is_persisted_and_validated(self):
        version = self.version()
        self.confirm(
            version, classification="replacement", replacement_location="backup",
            notes="Original dump comparison confirmed this backup.",
            confidence=0.92,
            provenance={"source": "manual comparison", "review_id": "review-7"},
        )
        saved = self.version()
        self.assertEqual(saved["notes"], "Original dump comparison confirmed this backup.")
        self.assertEqual(saved["confidence"], 0.92)
        self.assertEqual(saved["provenance"], {
            "source": "manual comparison", "review_id": "review-7",
        })
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.catalog_path)
        self.assertEqual(self.version()["provenance"]["source"], "manual comparison")

        saved = self.version()
        for fields in (
            {"confidence": 1.01},
            {"confidence": True},
            {"notes": "n" * 5001},
            {"provenance": {"bad": ["nested"]}},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.confirm(saved, classification="replacement", **fields)
        self.assertEqual(self.version()["notes"], saved["notes"])

    def test_release_conflict_is_not_attached(self):
        with self.assertRaisesRegex(ValueError, "identity"):
            self.catalog.attach_file_versions([
                ("target", self.record(executable_crc="DEADBEEF")),
            ])
        self.assertEqual(len(self.catalog.file_versions("target")), 1)

    def test_confirmed_role_survives_texture_level_correction(self):
        source = self.version()
        self.confirm(source, classification="original", dump_organization="organized")
        self.assertEqual(self.version()["source_kind"], "replacement")
        self.catalog.apply_catalog_corrections([{
            "texture_id": "target", "source_kind": "dump",
            "expected_source_kind": "replacement",
        }])
        version = self.version()
        self.assertEqual(
            (version["classification"], version["classification_status"],
             version["source_kind"], version["dump_organization"]),
            ("original", "confirmed", "replacement", "organized"),
        )

    def test_scan_undo_does_not_remove_later_review(self):
        other = SQLiteCatalog(self.root / "other.sqlite")
        self.addCleanup(other.close)
        result = other.integrate_scanned_records([self.record()])
        version = other.file_versions("target")[0]
        other.set_file_version_classification(
            "target", version["id"], expected=version, classification="replacement",
            replacement_location="backup",
        )
        with self.assertRaisesRegex(ValueError, "reviewed"):
            other.undo_scanned_import(result.undo_token)
        self.assertEqual(other.file_versions("target")[0]["classification_status"],
                         "confirmed")

    def test_rescan_updates_unconfirmed_evidence_and_undo_restores_it(self):
        before = self.version()
        result = self.catalog.integrate_scanned_records([self.record(source_kind="dump")])
        after = self.version()
        self.assertEqual((after["source_kind"], after["classification"],
                          after["replacement_location"], after["workflow_status"]),
                         ("dump", "original", "unknown", "unverified"))
        self.catalog.undo_scanned_import(result.undo_token)
        restored = self.version()
        for field in ("source_kind", "classification", "classification_status",
                      "replacement_location", "workflow_status"):
            self.assertEqual(restored[field], before[field])

    def test_rescan_evidence_undo_rejects_later_review(self):
        result = self.catalog.integrate_scanned_records([self.record(source_kind="dump")])
        self.confirm(self.version(), classification="original")
        with self.assertRaisesRegex(ValueError, "reviewed"):
            self.catalog.undo_scanned_import(result.undo_token)

    def test_rescan_refreshes_unconfirmed_folder_evidence(self):
        with patch("database.classify_folder_location", return_value={
            "source_kind": "replacement", "dump_organization": "unspecified",
            "replacement_location": "active",
        }):
            result = self.catalog.integrate_scanned_records([self.record()])
        self.assertEqual(self.version()["replacement_location"], "active")
        self.catalog.undo_scanned_import(result.undo_token)
        self.assertEqual(self.version()["replacement_location"], "backup")

    def test_rescan_without_source_evidence_clears_only_unconfirmed_suggestions(self):
        result = self.catalog.integrate_scanned_records([self.record(source_kind="")])
        version = self.version()
        self.assertEqual(
            (version["source_kind"], version["classification"],
             version["classification_status"], version["replacement_location"],
             version["workflow_status"]),
            ("", "unknown", "unverified", "unknown", "unverified"),
        )
        self.catalog.undo_scanned_import(result.undo_token)
        self.confirm(self.version(), classification="original", dump_organization="organized")
        self.catalog.integrate_scanned_records([self.record(source_kind="")])
        version = self.version()
        self.assertEqual(
            (version["source_kind"], version["classification"],
             version["classification_status"], version["dump_organization"],
             version["workflow_status"]),
            ("", "original", "confirmed", "organized", "confirmed"),
        )

    def test_path_repair_undo_rejects_later_review(self):
        missing = str(self.root / "missing.png")
        self.catalog.connection.execute(
            "UPDATE textures SET local_path=?,local_path_key=catalog_path_key(?) WHERE id=?",
            (missing, missing, "target"),
        )
        result = self.catalog.integrate_scanned_records([self.record()])
        self.assertTrue(result.undo_token)
        self.confirm(self.version(), classification="original")
        with self.assertRaisesRegex(ValueError, "reviewed"):
            self.catalog.undo_scanned_import(result.undo_token)

    def test_availability_undo_rejects_later_review_but_not_earlier_review(self):
        original = self.version()
        self.confirm(original, classification="replacement", replacement_location="backup")
        self.path.write_bytes(b"second version")
        result = self.catalog.integrate_scanned_records([self.record()])
        self.catalog.undo_scanned_import(result.undo_token)
        self.assertEqual(len(self.catalog.file_versions("target")), 1)

        result = self.catalog.integrate_scanned_records([self.record()])
        old = next(item for item in self.catalog.file_versions("target")
                   if item["id"] == original["id"])
        self.confirm(old, classification="original")
        with self.assertRaisesRegex(ValueError, "reviewed"):
            self.catalog.undo_scanned_import(result.undo_token)

    def test_hashing_precedes_write_lock_and_stat_is_rechecked(self):
        snapshot = self.version()
        verify = self.catalog.verify_file_version_for_classification
        def verify_unlocked(expected):
            self.assertFalse(self.catalog.connection.in_transaction)
            return verify(expected)
        with patch.object(self.catalog, "verify_file_version_for_classification",
                          side_effect=verify_unlocked):
            self.confirm(snapshot, classification="replacement")
        snapshot = self.version()
        signature = verify(snapshot)
        self.path.write_bytes(b"modified after verification")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.catalog.set_file_version_classification(
                "target", snapshot["id"], expected=snapshot,
                classification="original", verified_signature=signature,
            )
        self.assertEqual(self.version()["classification"], "replacement")

    def test_available_version_without_hash_requires_rescan(self):
        self.catalog.connection.execute(
            "UPDATE texture_file_versions SET file_sha256='' WHERE texture_id='target'"
        )
        snapshot = self.version()
        with self.assertRaisesRegex(ValueError, "no recorded SHA-256"):
            self.confirm(snapshot, classification="replacement")

    def test_copy_preserves_confirmed_role_but_not_path_workflow(self):
        source = self.version()
        self.confirm(source, classification="replacement", replacement_location="backup")
        destination = self.root / "elsewhere" / self.path.name
        destination.parent.mkdir()
        destination.write_bytes(self.path.read_bytes())
        self.catalog.apply_organization_associations([{
            "texture_id": "target", "version_id": source["id"],
            "source": str(self.path), "destination": str(destination),
        }], "copy")
        copy = next(item for item in self.catalog.file_versions("target")
                    if item["local_path"] == str(destination))
        self.assertEqual((copy["classification"], copy["classification_status"]),
                         ("replacement", "confirmed"))
        self.assertGreaterEqual(copy["classification_revision"], 1)
        self.assertEqual((copy["replacement_location"], copy["workflow_status"]),
                         ("unknown", "unverified"))
        original = next(item for item in self.catalog.file_versions("target")
                        if item["id"] == source["id"])
        self.assertEqual(original["replacement_location"], "backup")

    def test_copy_after_path_scan_prevents_undo_of_reviewed_metadata(self):
        self.confirm(self.version(), classification="replacement", replacement_location="backup")
        self.catalog.connection.execute(
            "UPDATE textures SET local_path='',local_path_key='' WHERE id='target'"
        )
        result = self.catalog.integrate_scanned_records([self.record()])
        source = self.version()
        destination = self.root / "elsewhere" / self.path.name
        destination.parent.mkdir()
        destination.write_bytes(self.path.read_bytes())
        self.catalog.apply_organization_associations([{
            "texture_id": "target", "version_id": source["id"],
            "source": str(self.path), "destination": str(destination),
        }], "copy")
        with self.assertRaisesRegex(ValueError, "reviewed"):
            self.catalog.undo_scanned_import(result.undo_token)

    def test_legacy_undo_tokens_are_conservatively_guarded(self):
        for schema, reviewed in ((15, False), (16, False), (16, True)):
            with self.subTest(schema=schema, reviewed=reviewed):
                path = self.root / f"old-{schema}-{reviewed}.sqlite"
                with SQLiteCatalog(path) as old:
                    old.import_records([self.record()])
                    if reviewed:
                        version = old.file_versions("target")[0]
                        old.set_file_version_classification(
                            "target", version["id"], expected=version,
                            classification="replacement", replacement_location="backup",
                        )
                    old.connection.execute(
                        "UPDATE textures SET local_path='',local_path_key='' WHERE id='target'"
                    )
                    old.connection.commit()
                    result = old.integrate_scanned_records([self.record()])
                    self.assertTrue(result.undo_token)
                    old.connection.execute("DROP TABLE scan_undo_version_reviews")
                    old.connection.execute("DROP TABLE scan_undo_version_evidence")
                    if schema == 15:
                        for column in (
                            "workflow_status", "classification_revision",
                            "replacement_location", "dump_organization",
                            "classification_status",
                        ):
                            old.connection.execute(
                                f"ALTER TABLE texture_file_versions DROP COLUMN {column}"
                            )
                    old.connection.execute(f"PRAGMA user_version={schema}")
                with SQLiteCatalog(path) as migrated:
                    if reviewed:
                        with self.assertRaisesRegex(ValueError, "reviewed"):
                            migrated.undo_scanned_import(result.undo_token)
                    else:
                        migrated.undo_scanned_import(result.undo_token)
                        self.assertEqual(migrated.get_texture("target")["path"], "")

    def test_v15_migration_preserves_existing_version_as_unconfirmed(self):
        version_id = self.version()["id"]
        for column in ("workflow_status", "classification_revision", "replacement_location",
                       "dump_organization", "classification_status"):
            self.catalog.connection.execute(
                f"ALTER TABLE texture_file_versions DROP COLUMN {column}"
            )
        self.catalog.connection.execute("PRAGMA user_version=15")
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.catalog_path)
        migrated = self.version()
        self.assertEqual(migrated["id"], version_id)
        self.assertEqual(migrated["classification"], "replacement")
        self.assertEqual(migrated["classification_status"], "suggested")
        self.assertEqual(migrated["replacement_location"], "unknown")
        self.assertEqual(self.catalog.connection.execute(
            "PRAGMA user_version"
        ).fetchone()[0], SCHEMA_VERSION)

    def test_v20_migration_adds_empty_version_documentation(self):
        version_id = self.version()["id"]
        for column in ("provenance_json", "confidence", "notes"):
            self.catalog.connection.execute(
                f"ALTER TABLE texture_file_versions DROP COLUMN {column}"
            )
        self.catalog.connection.execute("PRAGMA user_version=20")
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.catalog_path)
        migrated = self.version()
        self.assertEqual(migrated["id"], version_id)
        self.assertEqual(migrated["notes"], "")
        self.assertIsNone(migrated["confidence"])
        self.assertEqual(migrated["provenance"], {})
        self.assertEqual(
            self.catalog.connection.execute("PRAGMA user_version").fetchone()[0],
            SCHEMA_VERSION,
        )


if __name__ == "__main__":
    unittest.main()

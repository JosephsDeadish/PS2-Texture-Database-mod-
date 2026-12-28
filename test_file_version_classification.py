import hashlib
import tempfile
import threading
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

    def test_rejection_persists_rescan_rules_and_reconsideration(self):
        snapshot = self.version()
        entry = {"version_id": snapshot["id"], "expected": snapshot}
        self.catalog.decide_file_version_suggestions("target", [entry], "reject")
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.catalog_path)
        rejected = self.version()
        self.assertEqual(rejected["classification_status"], "unverified")
        self.assertEqual(rejected["workflow_status"], "unverified")
        self.assertEqual(len(rejected["rejections"]), 1)
        self.catalog.integrate_scanned_records([self.record()])
        self.catalog.apply_folder_workflow_rules(self.root, [{
            "name": "backups", "classification": "replacement", "workflow_state": "backup",
        }])
        rejected = self.version()
        self.assertEqual((rejected["classification_status"], rejected["workflow_status"]),
                         ("unverified", "unverified"))
        self.catalog.decide_file_version_suggestions(
            "target", [{"version_id": rejected["id"], "expected": rejected}], "reconsider",
        )
        restored = self.version()
        self.assertEqual((restored["classification"], restored["replacement_location"]),
                         ("replacement", "backup"))
        self.assertEqual(restored["classification_status"], "suggested")
        self.assertEqual(restored["rejections"], [])

    def test_v23_migration_preserves_existing_versions(self):
        before = self.version()
        self.catalog.connection.execute("DROP TABLE scan_summary_items")
        self.catalog.connection.execute("DROP TABLE scan_summaries")
        self.catalog.connection.execute("DROP TABLE local_version_rejections")
        self.catalog.connection.execute("PRAGMA user_version=23")
        self.catalog.connection.commit()
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.catalog_path)
        self.assertEqual(self.catalog.connection.execute("PRAGMA user_version").fetchone()[0],
                         SCHEMA_VERSION)
        after = self.version()
        for key in ("id", "texture_id", "file_sha256", "classification",
                    "classification_status", "replacement_location"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after["rejections"], [])

    def test_bulk_rejection_is_atomic_undoable_and_stale_safe(self):
        second = self.root / "replacements" / "active" / "second.png"
        second.parent.mkdir(parents=True)
        second.write_bytes(b"second")
        self.catalog.attach_file_versions([("target", self.record(
            path=second, file_sha256=hashlib.sha256(second.read_bytes()).hexdigest(),
        ))])
        snapshots = self.catalog.file_versions("target")
        entries = [{"version_id": v["id"], "expected": v} for v in snapshots]
        stale = [dict(item, expected=dict(item["expected"])) for item in entries]
        stale[-1]["expected"]["classification_revision"] += 1
        with self.assertRaisesRegex(ValueError, "changed"):
            self.catalog.decide_file_version_suggestions("target", stale, "reject")
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaisesRegex(ValueError, "cancelled"):
            self.catalog.decide_file_version_suggestions(
                "target", entries, "reject", cancel_event=cancelled,
            )
        token = self.catalog.create_catalog_undo_capture()
        self.assertEqual(self.catalog.decide_file_version_suggestions(
            "target", entries, "reject",
        ), 2)
        self.catalog.finalize_catalog_undo_capture(token)
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))
        self.catalog.apply_catalog_undo_capture(token, undo=False)
        self.assertTrue(all(v["rejections"] for v in self.catalog.file_versions("target")))
        rejected = self.catalog.file_versions("target")
        token = self.catalog.create_catalog_undo_capture()
        self.catalog.decide_file_version_suggestions("target", [
            {"version_id": v["id"], "expected": v} for v in rejected
        ], "reconsider")
        self.catalog.finalize_catalog_undo_capture(token)
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        self.assertTrue(all(v["rejections"] for v in self.catalog.file_versions("target")))
        self.catalog.apply_catalog_undo_capture(token, undo=False)
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))

    def test_large_suggestion_decisions_are_atomic_and_undoable(self):
        records = []
        for index in range(500):
            path = self.root / "large-decisions" / f"{index:04}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            content = f"version-{index}".encode()
            path.write_bytes(content)
            records.append(("target", self.record(
                path=path, file_sha256=hashlib.sha256(content).hexdigest(),
            )))
        self.catalog.attach_file_versions(records)
        snapshots = self.catalog.file_versions("target")
        entries = [
            {"version_id": v["id"], "expected": v,
             "verified_signature": self.catalog.verify_file_version_for_classification(v)}
            for v in snapshots
        ]
        self.assertEqual(len(entries), 501)
        stale = list(entries)
        stale[-1] = dict(stale[-1], expected=dict(stale[-1]["expected"]))
        stale[-1]["expected"]["classification_revision"] += 1
        with self.assertRaisesRegex(ValueError, "changed"):
            self.catalog.decide_file_version_suggestions("target", stale, "reject")
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))

        class CancelLate:
            calls = 0
            def is_set(self):
                self.calls += 1
                return self.calls > 1000

        with self.assertRaisesRegex(ValueError, "cancelled"):
            self.catalog.decide_file_version_suggestions(
                "target", entries, "reject", cancel_event=CancelLate(),
            )
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))
        with self.assertRaisesRegex(ValueError, "unique"):
            self.catalog.decide_file_version_suggestions(
                "target", (entry for entry in [*entries, entries[0]]), "reject",
            )
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))
        for decision in ("reject", "reconsider"):
            current = self.catalog.file_versions("target")
            entries = [
                {"version_id": v["id"], "expected": v,
                 "verified_signature": self.catalog.verify_file_version_for_classification(v)}
                for v in current
            ]
            token = self.catalog.create_catalog_undo_capture()
            self.assertEqual(
                self.catalog.decide_file_version_suggestions(
                    "target", (entry for entry in entries), decision,
                ), 501,
            )
            self.catalog.finalize_catalog_undo_capture(token)
            self.assertTrue(all(
                bool(v["rejections"]) == (decision == "reject")
                for v in self.catalog.file_versions("target")
            ))
            self.catalog.apply_catalog_undo_capture(token, undo=True)
            self.assertTrue(all(
                bool(v["rejections"]) == (decision != "reject")
                for v in self.catalog.file_versions("target")
            ))
            self.catalog.apply_catalog_undo_capture(token, undo=False)
            self.assertTrue(all(
                bool(v["rejections"]) == (decision == "reject")
                for v in self.catalog.file_versions("target")
            ))

    def test_decisions_reject_changed_bytes_and_cancel_during_transaction(self):
        second = self.root / "replacements" / "active" / "second.png"
        second.parent.mkdir(parents=True)
        second.write_bytes(b"second")
        self.catalog.attach_file_versions([("target", self.record(
            path=second, file_sha256=hashlib.sha256(second.read_bytes()).hexdigest(),
        ))])
        snapshots = self.catalog.file_versions("target")
        entries = [{"version_id": v["id"], "expected": v} for v in snapshots]
        self.path.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.catalog.decide_file_version_suggestions("target", entries, "reject")
        self.path.write_bytes(b"first version")

        class CancelAfterFirstUpdate:
            calls = 0
            def is_set(self):
                self.calls += 1
                return self.calls >= 4

        with self.assertRaisesRegex(ValueError, "cancelled"):
            self.catalog.decide_file_version_suggestions(
                "target", entries, "reject", cancel_event=CancelAfterFirstUpdate(),
            )
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))

    def test_rejection_never_overwrites_confirmed_metadata_or_other_versions(self):
        original = self.version()
        self.confirm(original, classification="replacement", replacement_location="backup",
                     notes="confirmed")
        confirmed = self.version()
        with self.assertRaisesRegex(ValueError, "no suggestion"):
            self.catalog.decide_file_version_suggestions("target", [{
                "version_id": confirmed["id"], "expected": confirmed,
            }], "reject")
        self.assertEqual(self.version()["notes"], "confirmed")
        self.path.write_bytes(b"new content")
        self.catalog.attach_file_versions([("target", self.record())])
        new = next(v for v in self.catalog.file_versions("target") if v["id"] != original["id"])
        self.catalog.decide_file_version_suggestions("target", [{
            "version_id": new["id"], "expected": new,
        }], "reject")
        old = next(v for v in self.catalog.file_versions("target") if v["id"] == original["id"])
        self.assertEqual((old["classification_status"], old["notes"]), ("confirmed", "confirmed"))

    def test_reject_workflow_suggestion_preserves_confirmed_role(self):
        version = self.version()
        self.catalog.connection.execute(
            "UPDATE texture_file_versions SET classification_status='confirmed' WHERE id=?",
            (version["id"],),
        )
        self.catalog.connection.commit()
        version = self.version()
        self.catalog.decide_file_version_suggestions("target", [{
            "version_id": version["id"], "expected": version,
        }], "reject")
        result = self.version()
        self.assertEqual((result["classification"], result["classification_status"]),
                         ("replacement", "confirmed"))
        self.assertEqual((result["replacement_location"], result["workflow_status"]),
                         ("unknown", "unverified"))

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

    def test_bulk_classification_rolls_back_when_any_snapshot_is_stale(self):
        second_path = self.root / "replacements" / "active" / "second.png"
        second_path.parent.mkdir(parents=True)
        second_path.write_bytes(b"second version")
        self.catalog.attach_file_versions([
            ("target", self.record(path=second_path, file_sha256=hashlib.sha256(
                second_path.read_bytes(),
            ).hexdigest())),
        ])
        snapshots = self.catalog.file_versions("target")
        before = {
            item["id"]: item["classification_status"] for item in snapshots
        }
        entries = [
            {
                "version_id": item["id"],
                "expected": dict(item),
                "verified_signature": self.catalog.verify_file_version_for_classification(
                    item,
                ),
                "classification": "replacement",
                "replacement_location": "active",
            }
            for item in snapshots
        ]
        entries[-1]["expected"]["classification_revision"] += 1

        with self.assertRaisesRegex(ValueError, "changed"):
            self.catalog.set_file_version_classifications("target", entries)

        current = {item["id"]: item for item in self.catalog.file_versions("target")}
        self.assertEqual(
            {version_id: item["classification_status"] for version_id, item in current.items()},
            before,
        )

    def test_bulk_classification_undo_and_redo_replay_all_versions(self):
        second_path = self.root / "replacements" / "active" / "second.png"
        second_path.parent.mkdir(parents=True)
        second_path.write_bytes(b"second version")
        self.catalog.attach_file_versions([
            ("target", self.record(
                path=second_path,
                file_sha256=hashlib.sha256(second_path.read_bytes()).hexdigest(),
            )),
        ])
        snapshots = self.catalog.file_versions("target")
        before = {
            item["id"]: (item["classification"], item["classification_status"])
            for item in snapshots
        }
        entries = [
            {
                "version_id": item["id"], "expected": item,
                "verified_signature": self.catalog.verify_file_version_for_classification(
                    item,
                ),
                "classification": "replacement",
                "replacement_location": "inactive",
            }
            for item in snapshots
        ]
        token = self.catalog.create_catalog_undo_capture()
        self.assertEqual(
            self.catalog.set_file_version_classifications("target", entries), 2,
        )
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(token), 0)

        self.assertEqual(
            self.catalog.apply_catalog_undo_capture(token, undo=True), 2,
        )
        restored = {
            item["id"]: (item["classification"], item["classification_status"])
            for item in self.catalog.file_versions("target")
        }
        self.assertEqual(restored, before)
        self.assertEqual(
            self.catalog.apply_catalog_undo_capture(token, undo=False), 2,
        )
        self.assertTrue(all(
            item["classification_status"] == "confirmed"
            and item["replacement_location"] == "inactive"
            for item in self.catalog.file_versions("target")
        ))

    def test_bulk_classification_exceeds_one_batch_atomically_and_is_undoable(self):
        records = []
        for index in range(1004):
            path = self.root / "large-review" / f"version-{index:04}.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            content = f"version-{index}".encode()
            path.write_bytes(content)
            records.append(("target", self.record(
                path=path, file_sha256=hashlib.sha256(content).hexdigest(),
            )))
        self.catalog.attach_file_versions(records)
        snapshots = self.catalog.file_versions("target")
        self.assertEqual(len(snapshots), 1005)
        entries = [
            {
                "version_id": item["id"],
                "expected": dict(item),
                "verified_signature": self.catalog.verify_file_version_for_classification(
                    item,
                ),
                "classification": "replacement",
                "replacement_location": "inactive",
            }
            for item in snapshots
        ]

        token = self.catalog.create_catalog_undo_capture()
        self.assertEqual(
            self.catalog.set_file_version_classifications("target", entries), 1005,
        )
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(token), 0)
        self.assertTrue(all(
            item["classification_status"] == "confirmed"
            and item["replacement_location"] == "inactive"
            for item in self.catalog.file_versions("target")
        ))
        self.assertEqual(
            self.catalog.apply_catalog_undo_capture(token, undo=True), 1005,
        )
        self.assertTrue(all(
            item["classification_status"] != "confirmed"
            for item in self.catalog.file_versions("target")
        ))
        self.assertEqual(
            self.catalog.apply_catalog_undo_capture(token, undo=False), 1005,
        )

    def test_bulk_classification_bounds_iterable_consumption(self):
        consumed = []

        def entries():
            for index in range(10_000):
                consumed.append(index)
                yield {}

        with self.assertRaisesRegex(ValueError, "iterables are limited to 500"):
            self.catalog.set_file_version_classifications("target", entries())
        self.assertEqual(len(consumed), 501)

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

    def test_folder_workflow_rules_match_selected_root_and_prefer_nested_rule(self):
        nested_path = self.path.parent / "active" / "nested.png"
        sibling_path = self.path.parent.parent / "backups-other" / "sibling.png"
        for path in (nested_path, sibling_path):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"other version")
            self.catalog.attach_file_versions([(
                "target",
                self.record(
                    path=str(path),
                    file_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                ),
            )])
        before = {
            version["local_path"]: version
            for version in self.catalog.file_versions("target")
        }
        result = self.catalog.apply_folder_workflow_rules(
            str(self.path.parent) + "/",
            [
                {"name": "replacements", "classification": "original",
                 "workflow_state": "organized"},
                {"name": "BACKUPS", "classification": "replacement",
                 "workflow_state": "inactive"},
                {"name": "Active", "classification": "replacement",
                 "workflow_state": "active"},
            ],
        )
        self.assertEqual(
            (result["processed"], result["matched"], result["updated"]),
            (2, 2, 2),
        )
        after = {
            version["local_path"]: version
            for version in self.catalog.file_versions("target")
        }
        self.assertEqual(after[str(self.path)]["replacement_location"], "inactive")
        self.assertEqual(after[str(nested_path)]["replacement_location"], "active")
        self.assertEqual(
            after[str(sibling_path)]["classification_revision"],
            before[str(sibling_path)]["classification_revision"],
        )
        self.assertEqual(
            after[str(sibling_path)]["replacement_location"],
            before[str(sibling_path)]["replacement_location"],
        )
        self.assertEqual(
            self.catalog.apply_folder_workflow_rules(
                self.path.parent,
                [{"name": "replacements", "classification": "original",
                  "workflow_state": "organized"}],
            )["matched"],
            0,
        )
        self.confirm(
            after[str(self.path)],
            classification="original", dump_organization="organized",
        )
        protected = self.catalog.apply_folder_workflow_rules(
            self.path.parent,
            [{"name": "Backups", "classification": "replacement",
              "workflow_state": "backup"}],
        )
        self.assertEqual(protected["protected"], 1)
        current = {
            version["local_path"]: version
            for version in self.catalog.file_versions("target")
        }
        self.assertEqual(
            (current[str(self.path)]["classification"],
             current[str(self.path)]["dump_organization"],
             current[str(self.path)]["workflow_status"]),
            ("original", "organized", "confirmed"),
        )

    def test_folder_workflow_rules_bulk_suggest_without_overwriting_confirmed_data(self):
        nested_path = self.root / "replacements" / "backups" / "active" / "second.png"
        nested_path.parent.mkdir(parents=True)
        nested_path.write_bytes(b"second version")
        self.catalog.attach_file_versions([(
            "target",
            self.record(
                path=str(nested_path),
                source_kind="dump",
                file_sha256=hashlib.sha256(nested_path.read_bytes()).hexdigest(),
            ),
        )])
        before_files = (self.path.read_bytes(), nested_path.read_bytes())
        before_identity = self.catalog.get_texture("target")
        versions_before = {
            item["local_path"]: item
            for item in self.catalog.file_versions("target")
        }
        token = self.catalog.create_catalog_undo_capture()
        result = self.catalog.apply_folder_workflow_rules(
            self.root,
            [
                {
                    "name": "Backups", "classification": "replacement",
                    "workflow_state": "inactive",
                },
                {
                    "name": "Active", "classification": "replacement",
                    "workflow_state": "active",
                },
            ],
        )
        self.assertEqual(
            {key: result[key] for key in ("processed", "matched", "updated", "protected")},
            {"processed": 2, "matched": 2, "updated": 2, "protected": 0},
        )
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(token), 0)
        suggested = {
            item["local_path"]: item
            for item in self.catalog.file_versions("target")
        }
        self.assertEqual(
            suggested[str(self.path)]["replacement_location"], "inactive",
        )
        self.assertEqual(
            suggested[str(nested_path)]["replacement_location"], "active",
        )
        self.assertEqual(
            suggested[str(nested_path)]["source_kind"], "dump",
        )
        self.assertEqual(
            suggested[str(nested_path)]["classification_revision"],
            versions_before[str(nested_path)]["classification_revision"] + 1,
        )
        self.assertEqual(
            suggested[str(nested_path)]["provenance"],
            versions_before[str(nested_path)]["provenance"],
        )
        with self.assertRaisesRegex(ValueError, "changed"):
            self.catalog.set_file_version_classification(
                "target", versions_before[str(nested_path)]["id"],
                expected=versions_before[str(nested_path)],
                classification="replacement",
            )
        self.assertEqual(
            self.catalog.get_texture("target")["pcsx2_identifier"],
            before_identity["pcsx2_identifier"],
        )
        self.assertEqual(self.path.read_bytes(), before_files[0])
        self.assertEqual(nested_path.read_bytes(), before_files[1])
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        undone = {
            item["local_path"]: item
            for item in self.catalog.file_versions("target")
        }
        self.assertEqual(
            undone[str(nested_path)]["classification_revision"],
            versions_before[str(nested_path)]["classification_revision"],
        )
        self.assertEqual(
            undone[str(nested_path)]["replacement_location"],
            versions_before[str(nested_path)]["replacement_location"],
        )
        self.catalog.apply_catalog_undo_capture(token, undo=False)

        versions = {
            item["local_path"]: item
            for item in self.catalog.file_versions("target")
        }
        self.confirm(
            versions[str(self.path)],
            classification="original", dump_organization="organized",
        )
        protected_snapshot = next(
            item for item in self.catalog.file_versions("target")
            if item["local_path"] == str(self.path)
        )
        applied = self.catalog.apply_folder_workflow_rules(
            self.root,
            [
                {
                    "name": "Backups", "classification": "replacement",
                    "workflow_state": "backup",
                },
                {
                    "name": "Active", "classification": "replacement",
                    "workflow_state": "inactive",
                },
            ],
        )
        self.assertEqual(
            {key: applied[key] for key in ("matched", "updated", "protected")},
            {"matched": 2, "updated": 1, "protected": 1},
        )
        after = {
            item["local_path"]: item for item in self.catalog.file_versions("target")
        }
        self.assertEqual(
            (
                after[str(self.path)]["classification"],
                after[str(self.path)]["classification_status"],
                after[str(self.path)]["dump_organization"],
                after[str(self.path)]["workflow_status"],
                after[str(self.path)]["classification_revision"],
            ),
            (
                protected_snapshot["classification"],
                "confirmed",
                protected_snapshot["dump_organization"],
                "confirmed",
                protected_snapshot["classification_revision"],
            ),
        )
        self.assertEqual(
            after[str(nested_path)]["replacement_location"], "inactive",
        )
        self.assertEqual(after[str(nested_path)]["source_kind"], "dump")

    def test_folder_workflow_rule_cancellation_rolls_back_and_reports_processed_rows(self):
        progress = []
        cancellation = threading.Event()

        def cancel_after_batch(count, total):
            progress.append((count, total))
            cancellation.set()

        before = self.version()
        with self.assertRaisesRegex(InterruptedError, "cancelled"):
            self.catalog.apply_folder_workflow_rules(
                self.root,
                [{
                    "name": "Backups", "classification": "replacement",
                    "workflow_state": "inactive",
                }],
                cancel_event=cancellation,
                progress_callback=cancel_after_batch,
            )
        self.assertEqual(progress, [(1, 1)])
        after = self.version()
        self.assertEqual(
            (
                after["classification"], after["classification_status"],
                after["replacement_location"], after["workflow_status"],
                after["classification_revision"],
            ),
            (
                before["classification"], before["classification_status"],
                before["replacement_location"], before["workflow_status"],
                before["classification_revision"],
            ),
        )

    def test_folder_workflow_rule_cancellation_rolls_back_after_a_full_batch(self):
        from database import _path_key

        rows = [
            (
                f"cancel-version-{index:04}", "target",
                str(self.root / "replacements" / "backups" / f"extra-{index:04}.png"),
                _path_key(str(self.root / "replacements" / "backups" / f"extra-{index:04}.png")),
            )
            for index in range(1004)
        ]
        self.catalog.connection.executemany(
            """INSERT INTO texture_file_versions(
                   id,texture_id,local_path,local_path_key
               ) VALUES(?,?,?,?)""",
            rows,
        )
        cancellation = threading.Event()
        progress = []

        def cancel_after_first_batch(processed, total):
            progress.append((processed, total))
            cancellation.set()

        with self.assertRaisesRegex(InterruptedError, "cancelled"):
            self.catalog.apply_folder_workflow_rules(
                self.root / "replacements",
                [{
                    "name": "Backups", "classification": "replacement",
                    "workflow_state": "inactive",
                }],
                cancel_event=cancellation,
                progress_callback=cancel_after_first_batch,
            )
        self.assertEqual(progress, [(500, 1005)])
        self.assertEqual(
            self.catalog.connection.execute(
                """SELECT COUNT(*) FROM texture_file_versions
                   WHERE id LIKE 'cancel-version-%' AND workflow_status='suggested'"""
            ).fetchone()[0],
            0,
        )

    def test_folder_workflow_rules_validate_paths_and_states(self):
        for root, rules in (
            (".", [{"name": "Backups", "classification": "replacement",
                    "workflow_state": "backup"}]),
            (str(self.root), [{"name": "Backup", "classification": "original",
                               "workflow_state": "backup"}]),
            (str(self.root), [{"name": "../unsafe", "classification": "original",
                               "workflow_state": "organized"}]),
        ):
            with self.subTest(root=root, rules=rules), self.assertRaises(ValueError):
                self.catalog.apply_folder_workflow_rules(root, rules)

    def test_folder_workflow_rules_process_more_than_one_thousand_indexed_versions(self):
        from database import _path_key

        rows = []
        for index in range(1205):
            path = self.root / "replacements" / "backups" / f"extra-{index:04}.png"
            rows.append((
                f"synthetic-version-{index:04}", "target", str(path), _path_key(str(path)),
            ))
        self.catalog.connection.executemany(
            """INSERT INTO texture_file_versions(
                   id,texture_id,local_path,local_path_key
               ) VALUES(?,?,?,?)""",
            rows,
        )
        progress = []
        result = self.catalog.apply_folder_workflow_rules(
            self.root / "replacements",
            [{
                "name": "Backups", "classification": "replacement",
                "workflow_state": "inactive",
            }],
            progress_callback=lambda processed, total: progress.append((processed, total)),
        )
        self.assertEqual(result["processed"], 1206)
        self.assertEqual(result["updated"], 1206)
        self.assertEqual(progress[-1], (1206, 1206))
        self.assertGreaterEqual(len(progress), 3)
        self.assertEqual(
            self.catalog.connection.execute(
                """SELECT COUNT(*) FROM texture_file_versions
                   WHERE local_path_key LIKE ? AND replacement_location='inactive'
                     AND workflow_status='suggested'""",
                (_path_key(str(self.root / "replacements")) + "/%",),
            ).fetchone()[0],
            1206,
        )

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

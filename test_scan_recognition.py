import unittest
from pathlib import Path

from database import ScanCancelled, SQLiteCatalog


class SQLiteScanRecognitionTests(unittest.TestCase):
    def setUp(self):
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)

    def record(self, **overrides):
        record = {
            "id": "known-texture",
            "game": "Example Game",
            "game_serial": "SLUS-12345",
            "executable_crc": "AB12CD34",
            "region": "NTSC-U",
            "revision": "1.01",
            "path": "",
            "file_name": "000000000000ABCD.png",
            "pcsx2_identifier": "000000000000ABCD",
            "pcsx2_identifier_explicit": True,
            "file_sha256": "a" * 64,
            "decoded_pixel_hash": "b" * 64,
            "rgb_hash": "c" * 64,
            "alpha_hash": "d" * 64,
            "perceptual_hash": "e" * 16,
            "description": "Catalog description",
            "tags": ["confirmed"],
            "metadata": {"source": "community"},
            "related": [],
        }
        record.update(overrides)
        return record

    def test_exact_identity_repairs_only_missing_path_and_is_undoable(self):
        existing = self.record(
            id="known-texture",
            related=[{"id": "related-texture", "relation": "same_scene"}],
        )
        related = self.record(
            id="related-texture",
            file_name="other.png",
            pcsx2_identifier="other-target",
        )
        self.catalog.import_records([existing, related])
        scanned = self.record(
            id="scanner-generated-id",
            path=str(Path(__file__).resolve()),
            file_sha256="f" * 64,
            decoded_pixel_hash="1" * 64,
            description="Scanner description must not replace catalog data",
            tags=["scanner-tag"],
            metadata={"source": "scanner"},
            related=[],
        )

        result = self.catalog.integrate_scanned_records([scanned])

        self.assertEqual((result.imported, result.recognized), (0, 1))
        self.assertEqual(result.decisions[0].action, "recognized")
        self.assertEqual(
            self.catalog.get_texture("known-texture")["path"],
            str(Path(__file__).resolve()),
        )
        stored = self.catalog.get_texture("known-texture")
        self.assertEqual(stored["description"], "Catalog description")
        self.assertEqual(stored["tags"], ["confirmed"])
        self.assertEqual(stored["metadata"], {"source": "community"})
        self.assertEqual(stored["file_sha256"], "a" * 64)
        self.assertEqual(stored["decoded_pixel_hash"], "b" * 64)
        self.assertEqual(stored["revision"], "1.01")
        self.assertEqual(stored["related"], [
            {"id": "related-texture", "relation": "same_scene"},
        ])

        self.assertEqual(self.catalog.undo_scanned_import(result.undo_token), 1)
        self.assertEqual(self.catalog.get_texture("known-texture")["path"], "")

    def test_valid_existing_path_is_never_overwritten(self):
        original_path = str(Path(__file__).resolve())
        scanned_path = str(Path(__file__).with_name("database.py").resolve())
        self.catalog.import_records([self.record(path=original_path)])

        result = self.catalog.integrate_scanned_records([
            self.record(path=scanned_path, id="different-id"),
        ])

        self.assertEqual(result.recognized, 1)
        self.assertIsNotNone(result.undo_token)
        self.assertEqual(self.catalog.get_texture("known-texture")["path"], original_path)
        self.assertEqual(len(self.catalog.file_versions("known-texture")), 2)
        self.catalog.undo_scanned_import(result.undo_token)
        self.assertEqual(len(self.catalog.file_versions("known-texture")), 1)

    def test_no_hash_only_recognition_and_distinct_targets_survive_same_hash(self):
        self.catalog.import_records([self.record()])
        implicit = self.record(
            id="implicit",
            file_name="new-implicit.png",
            pcsx2_identifier="new-implicit",
            pcsx2_identifier_explicit=False,
            file_sha256="a" * 64,
        )
        explicit_new_target = self.record(
            id="same-content-new-target",
            file_name="new-target.png",
            pcsx2_identifier="new-target",
            file_sha256="a" * 64,
            decoded_pixel_hash="b" * 64,
        )

        result = self.catalog.integrate_scanned_records([implicit, explicit_new_target])

        self.assertEqual(result.imported, 2)
        added = self.catalog.get_texture("same-content-new-target")
        self.assertIsNotNone(added)
        self.assertEqual(added["file_sha256"], "a" * 64)
        self.assertEqual(added["pcsx2_identifier"], "new-target")
        self.assertFalse(self.catalog.get_texture("implicit")["pcsx2_identifier_explicit"])
        self.assertEqual(self.catalog.table_count("textures"), 3)

    def test_release_conflict_and_ambiguity_do_not_add_duplicates(self):
        original = self.record(id="release-one")
        alternate = self.record(
            id="release-two",
            revision="2.00",
            file_name="000000000000ABCD.png",
            pcsx2_identifier="000000000000ABCD",
        )
        self.catalog.import_records([original, alternate])

        conflict = self.catalog.integrate_scanned_records([
            self.record(id="wrong-release", revision="3.00"),
        ])
        ambiguous = self.catalog.integrate_scanned_records([
            self.record(id="unknown-release", revision=""),
        ])

        self.assertEqual(conflict.conflicts, 1)
        self.assertEqual(conflict.decisions[0].action, "conflict")
        self.assertEqual(ambiguous.ambiguous, 1)
        self.assertEqual(ambiguous.decisions[0].action, "ambiguous")
        self.assertEqual(self.catalog.table_count("textures"), 2)

    def test_scan_identity_conflict_is_a_hard_stop(self):
        result = self.catalog.integrate_scanned_records([
            self.record(id="conflicted", scan_identity_conflict=True),
        ])

        self.assertEqual(result.conflicts, 1)
        self.assertEqual(result.imported, 0)
        self.assertEqual(result.recognized, 0)
        self.assertEqual(self.catalog.table_count("textures"), 0)

    def test_inferred_filename_identity_recognizes_explicit_target_without_promotion(self):
        explicit = self.record(
            id="explicit-target",
            path="",
            pcsx2_identifier_explicit=True,
        )
        self.catalog.import_records([explicit])
        inferred = self.record(
            id="scanner-inferred",
            path=str(Path(__file__).resolve()),
            pcsx2_identifier_explicit=False,
        )

        result = self.catalog.integrate_scanned_records([inferred])

        self.assertEqual(result.recognized, 1)
        self.assertEqual(result.imported, 0)
        self.assertTrue(
            self.catalog.get_texture("explicit-target")["pcsx2_identifier_explicit"]
        )

    def test_repeated_implicit_scan_recognizes_its_own_import(self):
        scanned = self.record(
            id="auto-imported",
            file_name="inferred-target.png",
            pcsx2_identifier="inferred-target",
            pcsx2_identifier_explicit=False,
            path=str(Path(__file__).resolve()),
            related=[],
        )

        first = self.catalog.integrate_scanned_records([scanned])
        second = self.catalog.integrate_scanned_records([
            dict(scanned, id="later-scan-id", description="scanner changed this")
        ])

        self.assertEqual(first.imported, 1)
        self.assertEqual(second.recognized, 1)
        stored = self.catalog.get_texture("auto-imported")
        self.assertFalse(stored["pcsx2_identifier_explicit"])
        self.assertEqual(stored["description"], "Catalog description")

    def test_selected_serial_and_explicit_target_can_add_new_record(self):
        baseline = self.record(id="baseline")
        self.catalog.import_records([baseline])
        scanned = self.record(
            id="flat-path-entry",
            game="SLUS-12345",
            game_serial="SLUS 12345",
            file_name="flat-target.png",
            pcsx2_identifier="flat-target",
            path=str(Path(__file__).resolve()),
            related=[],
        )

        result = self.catalog.integrate_scanned_records([scanned])

        self.assertEqual(result.imported, 1)
        added = self.catalog.get_texture("flat-path-entry")
        self.assertEqual(added["game_serial"], "SLUS-12345")
        self.assertEqual(added["pcsx2_identifier"], "flat-target")
        self.assertEqual(added["game"], "Example Game")
        titles = {
            row["normalized_title"] for row in self.catalog.connection.execute(
                "SELECT normalized_title FROM game_titles WHERE game_id=?",
                (added["game_id"],),
            )
        }
        self.assertNotIn("slus-12345", titles)

    def test_serial_placeholder_and_bundled_title_do_not_replace_catalog_title(self):
        self.catalog.import_records([self.record(id="serial-title")])
        match = self.catalog.integrate_scanned_records([
            self.record(id="placeholder-scan", game="SLUS-12345")
        ])
        self.assertEqual(match.recognized, 1)
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT title FROM games WHERE disc_serial='SLUS-12345'"
            ).fetchone()["title"],
            "Example Game",
        )

        bundled = self.record(
            id="community-titled-game",
            game="Community spelling",
            game_serial="SCUS-97328",
        )
        self.catalog.import_records([bundled])
        known_title = self.catalog.integrate_scanned_records([
            self.record(
                id="bundled-title-scan",
                game="Gran Turismo 4",
                game_serial="SCUS-97328",
            )
        ])
        self.assertEqual(known_title.recognized, 1)
        titles = {
            row["title"] for row in self.catalog.connection.execute(
                "SELECT title FROM games WHERE disc_serial='SCUS-97328'"
            )
        }
        self.assertEqual(titles, {"Community spelling"})

    def test_import_undo_removes_added_row_and_its_imported_relationship(self):
        self.catalog.import_records([self.record(id="existing")])
        scanned = self.record(
            id="added",
            file_name="added.png",
            pcsx2_identifier="added-target",
            folder="ScanOnly",
            related=[{"id": "existing", "relation": "same_scene"}],
        )

        result = self.catalog.integrate_scanned_records([scanned])

        self.assertEqual(result.imported, 1)
        self.assertEqual(
            self.catalog.get_texture("added")["related"],
            [{"id": "existing", "relation": "same_scene"}],
        )
        self.assertIn("ScanOnly", self.catalog.folders())
        self.assertEqual(self.catalog.undo_scanned_import(result.undo_token), 1)
        self.assertIsNone(self.catalog.get_texture("added"))
        self.assertEqual(self.catalog.get_texture("existing")["related"], [])
        self.assertNotIn("ScanOnly", self.catalog.folders())

    def test_undo_rejects_relationships_added_after_scan(self):
        self.catalog.import_records([self.record(id="existing")])
        result = self.catalog.integrate_scanned_records([
            self.record(
                id="added-later-link",
                file_name="added.png",
                pcsx2_identifier="added-target",
                related=[],
            ),
        ])
        self.catalog.connection.execute(
            """INSERT INTO texture_relationships(
                   source_texture_id,target_texture_id,relation_type
               ) VALUES('existing','added-later-link','later')"""
        )
        self.catalog.connection.commit()

        with self.assertRaisesRegex(ValueError, "Relationships changed"):
            self.catalog.undo_scanned_import(result.undo_token)
        self.assertIsNotNone(self.catalog.get_texture("added-later-link"))

    def test_cancellation_rolls_back_the_whole_scan_import(self):
        calls = 0

        def cancel_after_staging():
            nonlocal calls
            calls += 1
            return calls >= 3

        with self.assertRaises(ScanCancelled):
            self.catalog.integrate_scanned_records([
                self.record(id="cancel-a", file_name="a.png", pcsx2_identifier="target-a"),
                self.record(id="cancel-b", file_name="b.png", pcsx2_identifier="target-b"),
            ], cancel_check=cancel_after_staging)

        self.assertEqual(self.catalog.table_count("textures"), 0)

    def test_scan_duplicate_target_with_release_disagreement_is_rejected(self):
        first = self.record(id="scan-a", revision="1.01")
        second = self.record(id="scan-b", revision="2.00")

        result = self.catalog.integrate_scanned_records([first, second])

        self.assertEqual(result.conflicts, 2)
        self.assertEqual(result.imported, 0)
        self.assertEqual(self.catalog.table_count("textures"), 0)

    def test_scan_duplicate_target_with_different_content_is_rejected(self):
        first = self.record(id="scan-a", path="/root-a/target.png")
        second = self.record(
            id="scan-b",
            path="/root-b/target.png",
            file_sha256="f" * 64,
        )

        result = self.catalog.integrate_scanned_records([first, second])

        self.assertEqual(result.conflicts, 2)
        self.assertEqual(result.imported, 0)
        self.assertEqual(self.catalog.table_count("textures"), 0)

    def test_decision_details_are_bounded_but_counts_are_exact(self):
        records = [
            self.record(
                id=f"invalid-{index}",
                pcsx2_identifier_explicit=False,
                pcsx2_identifier="not-the-filename-stem",
            )
            for index in range(510)
        ]

        result = self.catalog.integrate_scanned_records(records)

        self.assertEqual(result.total_scanned, 510)
        self.assertEqual(result.skipped, 510)
        self.assertEqual(len(result.decisions), 500)
        self.assertEqual(result.decisions_omitted, 10)

    def test_conflict_decisions_are_prioritized_in_the_bounded_sample(self):
        records = [
            self.record(
                id=f"invalid-{index}",
                pcsx2_identifier_explicit=False,
                pcsx2_identifier="not-the-filename-stem",
            )
            for index in range(500)
        ]
        records.append(self.record(id="conflicted", scan_identity_conflict=True))

        result = self.catalog.integrate_scanned_records(records)

        self.assertEqual(result.total_scanned, 501)
        self.assertEqual(result.skipped, 500)
        self.assertEqual(result.conflicts, 1)
        self.assertEqual(len(result.decisions), 500)
        self.assertEqual(result.decisions_omitted, 1)
        self.assertEqual(result.decisions[0].action, "conflict")

    def test_missing_release_evidence_prevents_relinking_specific_catalog_release(self):
        self.catalog.import_records([self.record(id="specific-release")])
        scanned = self.record(
            id="without-release-evidence",
            path=str(Path(__file__).resolve()),
            executable_crc="",
            region="",
            revision="",
        )

        result = self.catalog.integrate_scanned_records([scanned])

        self.assertEqual(result.ambiguous, 1)
        self.assertEqual(result.imported, 0)
        self.assertEqual(self.catalog.get_texture("specific-release")["path"], "")

    def test_undo_history_can_be_discarded(self):
        result = self.catalog.integrate_scanned_records([
            self.record(id="discarded-undo"),
        ])

        self.assertEqual(result.imported, 1)
        self.assertGreater(self.catalog.discard_scanned_import_undo(result.undo_token), 0)
        with self.assertRaisesRegex(ValueError, "no remaining changes"):
            self.catalog.undo_scanned_import(result.undo_token)
        self.assertIsNotNone(self.catalog.get_texture("discarded-undo"))


if __name__ == "__main__":
    unittest.main()

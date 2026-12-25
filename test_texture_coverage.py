import tempfile
import unittest
from pathlib import Path

from database import SQLiteCatalog


class TextureCoverageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)

    def record(
        self,
        texture_id,
        *,
        serial="SLUS-12345",
        game="Example Game",
        path="",
        source_kind="",
        description="",
        folder="",
        tags=(),
        metadata=None,
        filename="00000000ABCDEF01.png",
    ):
        return {
            "id": texture_id,
            "game": game,
            "game_serial": serial,
            "executable_crc": "AB12CD34",
            "region": "NTSC-U",
            "revision": "1.00",
            "path": str(path) if path else "",
            "file_name": filename,
            "pcsx2_identifier": Path(filename).stem,
            "pcsx2_identifier_explicit": True,
            "file_sha256": "",
            "source_kind": source_kind,
            "description": description,
            "folder": folder,
            "tags": list(tags),
            "metadata": metadata or {},
            "related": [],
        }

    def local_file(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_summary_counts_distinct_targets_not_local_versions(self):
        original = self.local_file("original/00000000ABCDEF01.png", b"dump")
        replacement1 = self.local_file("replacement-a/00000000ABCDEF01.png", b"replacement one")
        replacement2 = self.local_file("replacement-b/00000000ABCDEF01.png", b"replacement two")
        orphan_replacement = self.local_file("orphan/00000000ABCDEF01.png", b"orphan")
        self.catalog.import_records([
            self.record(
                "known-target", path=original, source_kind="dump",
                description="Manually documented target", tags=("confirmed",),
            ),
            self.record(
                "missing-original", serial="SLUS-54321", game="Other Game",
                path=self.root / "not-present.png", source_kind="dump",
            ),
            self.record(
                "replacement-only", serial="SLUS-11111", game="Replacement-only game",
                path=orphan_replacement, source_kind="replacement",
            ),
            self.record(
                "community-only", serial="SLUS-22222", game="Community game",
                description="Portable documentation without local images",
            ),
        ])
        for texture_id, path in (
            ("known-target", replacement1), ("known-target", replacement2),
        ):
            self.catalog.integrate_scanned_records([self.record(
                f"scan-{path.parent.name}", path=path, source_kind="replacement",
            )])

        summary = self.catalog.coverage_summary()
        self.assertEqual(summary["target_count"], 4)
        self.assertEqual(summary["documented_targets"], 2)
        self.assertEqual(summary["undocumented_targets"], 2)
        self.assertEqual(summary["known_original_targets"], 2)
        self.assertEqual(summary["available_original_targets"], 1)
        self.assertEqual(summary["targets_with_replacements"], 2)
        self.assertEqual(summary["targets_without_replacements"], 2)
        self.assertEqual(summary["replacements_without_original_target"], 1)
        self.assertEqual(summary["targets_with_missing_versions"], 1)
        self.assertEqual(summary["targets_with_multiple_replacements"], 1)
        rows, total = self.catalog.coverage_page(missing_replacement=True, limit=1)
        self.assertEqual(total, 2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["available_replacement_version_count"], 0)
        self.assertEqual(replacement1.read_bytes(), b"replacement one")
        self.assertEqual(replacement2.read_bytes(), b"replacement two")

    def test_same_filename_in_different_games_remains_two_targets(self):
        self.catalog.import_records([
            self.record("target-one", path="", serial="SLUS-11111", game="Game One"),
            self.record("target-two", path="", serial="SLUS-22222", game="Game Two"),
        ])
        summary = self.catalog.coverage_summary()
        self.assertEqual(summary["target_count"], 2)
        first, total = self.catalog.coverage_page(
            game_identity=("serial", "SLUS-11111")
        )
        self.assertEqual(total, 1)
        self.assertEqual(first[0]["texture_id"], "target-one")

    def test_nested_entity_and_category_filters_deduplicate_a_target(self):
        self.catalog.import_records([
            self.record("target-with-associations", tags=("interior",)),
        ])
        root_entity = self.catalog.create_entity("World", "Location")
        child_entity = self.catalog.create_entity("Temple", "Location")
        self.catalog.add_entity_relationship(child_entity, root_entity, "part of")
        role_id = self.catalog.add_texture_role("Environment")
        with self.catalog.transaction() as connection:
            connection.execute(
                """INSERT INTO texture_entity_associations(
                       id,texture_id,entity_id,role_id,usage_context,confirmation_status
                   ) VALUES('association','target-with-associations',?,?,?,'confirmed')""",
                (child_entity, role_id, "Interior"),
            )
        parent_category = self.catalog.add_category("Places")
        child_category = self.catalog.add_category("Ruins", parent_id=parent_category)
        self.catalog.set_texture_category("target-with-associations", child_category)

        for filters in (
            {"entity_id": root_entity},
            {"category_id": parent_category},
            {"role": "environment"},
            {"usage_context": "interior"},
            {"tag": "INTERIOR"},
        ):
            rows, total = self.catalog.coverage_page(**filters)
            self.assertEqual(total, 1, filters)
            self.assertEqual([row["texture_id"] for row in rows],
                             ["target-with-associations"], filters)
            self.assertIn("Temple", rows[0]["usage_associations"])

    def test_folder_filename_suggestion_is_not_documentation(self):
        self.catalog.import_records([
            self.record(
                "suggested-only",
                description="Organized dumps / Characters / Dragon Nanny",
                metadata={"description_origin": "folder_filename_suggestion"},
            ),
        ])

        self.assertEqual(self.catalog.coverage_summary()["documented_targets"], 0)
        self.assertEqual(self.catalog.coverage_summary()["undocumented_targets"], 1)
        rows, total = self.catalog.game_library_page(
            documentation_filter="No documentation",
        )
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["documented_count"], 0)

        self.catalog.update_texture_fields(
            "suggested-only",
            {"description": "A character texture showing Dragon Nanny."},
        )
        self.assertEqual(self.catalog.coverage_summary()["documented_targets"], 1)
        self.assertNotIn(
            "description_origin",
            self.catalog.get_texture("suggested-only")["metadata"],
        )

    def test_legacy_catalog_corrections_are_paged_explicit_and_version_aware(self):
        generated = "Dumps Not Organized / Characters / Dragon Nanny"
        self.catalog.import_records([
            self.record(
                "legacy-suggestion", path=self.root / "Dumps Not Organized"
                / "Characters" / "Dragon_Nanny.png",
                source_kind="", filename="Dragon_Nanny.png",
                folder="Dumps Not Organized/Characters",
                description=generated,
            ),
            self.record(
                "authored-description", path=self.root / "Dumps Not Organized"
                / "Characters" / "hand-edited.png",
                source_kind="", filename="hand-edited.png",
                folder="Dumps Not Organized/Characters",
                description="Keep my carefully written notes.",
            ),
        ])

        suggestions, total = self.catalog.catalog_correction_page(
            correction_filter="description",
        )
        self.assertEqual(total, 1)
        self.assertEqual(suggestions[0]["id"], "legacy-suggestion")
        self.assertTrue(suggestions[0]["generated_description_match"])
        self.assertEqual(suggestions[0]["suggested_source_kind"], "dump")
        source_rows, source_total = self.catalog.catalog_correction_page(
            correction_filter="source",
        )
        self.assertEqual(source_total, 2)
        self.assertEqual(len(source_rows), 2)
        matching_source_rows, matching_source_total = (
            self.catalog.catalog_correction_page(
                query="hand-edited", correction_filter="source", limit=1,
            )
        )
        self.assertEqual(matching_source_total, 1)
        self.assertEqual(matching_source_rows[0]["id"], "authored-description")

        self.catalog.connection.execute(
            """UPDATE texture_file_versions
               SET source_kind='replacement',classification='replacement'
               WHERE texture_id='authored-description'"""
        )
        token = self.catalog.create_catalog_undo_capture()
        changed = self.catalog.apply_catalog_corrections([{
            "texture_id": "legacy-suggestion",
            "mark_generated_description": True,
            "source_kind": "dump",
            "expected_source_kind": "",
        }, {
            "texture_id": "authored-description",
            "source_kind": "dump",
            "expected_source_kind": "",
        }])
        self.assertEqual(changed, 3)
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(token), 0)
        repaired = self.catalog.get_texture("legacy-suggestion")
        self.assertEqual(repaired["description"], generated)
        self.assertEqual(
            repaired["metadata"]["description_origin"],
            "folder_filename_suggestion",
        )
        self.assertEqual(repaired["source_kind"], "dump")
        versions = self.catalog.file_versions("legacy-suggestion")
        self.assertEqual(versions[0]["source_kind"], "dump")
        self.assertEqual(versions[0]["classification"], "original")
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        reverted = self.catalog.get_texture("legacy-suggestion")
        self.assertEqual(reverted["description"], generated)
        self.assertEqual(reverted["metadata"], {})
        self.assertEqual(reverted["source_kind"], "")
        reverted_version = self.catalog.file_versions("legacy-suggestion")[0]
        self.assertEqual(reverted_version["source_kind"], "")
        self.assertEqual(reverted_version["classification"], "unknown")
        authored_reverted = self.catalog.get_texture("authored-description")
        self.assertEqual(
            authored_reverted["description"],
            "Keep my carefully written notes.",
        )
        self.assertEqual(authored_reverted["source_kind"], "")
        reverted_authored_version = self.catalog.file_versions(
            "authored-description"
        )[0]
        self.assertEqual(reverted_authored_version["source_kind"], "replacement")
        self.assertEqual(reverted_authored_version["classification"], "replacement")

        unchanged = self.catalog.get_texture("authored-description")
        self.assertEqual(unchanged["description"], "Keep my carefully written notes.")
        self.assertEqual(unchanged["metadata"], {})

    def test_catalog_correction_rejects_stale_source_without_partial_update(self):
        self.catalog.import_records([
            self.record(
                "stale-correction",
                filename="Dragon_Nanny.png",
                folder="Dumps Not Organized/Characters",
                description="Dumps Not Organized / Characters / Dragon Nanny",
            ),
        ])
        self.catalog.update_texture_fields(
            "stale-correction", {"source_kind": "replacement"},
        )
        with self.assertRaisesRegex(ValueError, "source type changed"):
            self.catalog.apply_catalog_corrections([{
                "texture_id": "stale-correction",
                "mark_generated_description": True,
                "source_kind": "dump",
                "expected_source_kind": "",
            }])
        record = self.catalog.get_texture("stale-correction")
        self.assertNotIn("description_origin", record["metadata"])
        self.assertEqual(record["source_kind"], "replacement")


if __name__ == "__main__":
    unittest.main()

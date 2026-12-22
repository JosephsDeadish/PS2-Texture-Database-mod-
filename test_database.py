import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from database import SCHEMA_VERSION, SQLiteCatalog, _clean_record, migrate_legacy_catalog


class SQLiteCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "catalog.sqlite"

    def remove_encyclopedia_schema(self, catalog):
        catalog.connection.commit()
        catalog.connection.execute("PRAGMA foreign_keys=OFF")
        for table in (
            "entity_revisions", "entity_search_terms", "entity_categories",
            "texture_categories", "texture_entity_associations", "entity_relationships",
            "entity_games", "entity_aliases", "entities", "categories",
            "entity_relation_types", "texture_roles", "entity_types",
        ):
            catalog.connection.execute(f"DROP TABLE {table}")
        catalog.connection.execute("PRAGMA foreign_keys=ON")

    def record(self, **overrides):
        result = {
            "id": "texture-a",
            "game": "Example Game",
            "game_serial": "SLUS-12345",
            "executable_crc": "AB12CD34",
            "region": "NTSC-U",
            "revision": "1.01",
            "path": str(Path(self.temporary.name) / "local" / "texture.png"),
            "file_name": "000000000000ABCD.png",
            "pcsx2_identifier": "000000000000ABCD",
            "pcsx2_identifier_explicit": True,
            "file_sha256": "a" * 64,
            "decoded_pixel_hash": "b" * 64,
            "rgb_hash": "c" * 64,
            "alpha_hash": "d" * 64,
            "perceptual_hash": "e" * 16,
            "width": 256,
            "height": 128,
            "image_format": "png",
            "alpha": True,
            "transparency": {"mode": "rgba"},
            "palette": {"entries": 16},
            "mipmap_count": 4,
            "description": "A test tree texture",
            "tags": ["tree", "green"],
            "folder": "World/Trees",
            "metadata": {"source": "scanner"},
            "alpha_notes": (
                r"Source: C:\Users\player\texture.png and /home/player/texture.png "
                r"or \\server\share\secret.png"
            ),
        }
        result.update(overrides)
        return result

    def test_schema_version_and_identity_fields_round_trip(self):
        record = self.record(pcsx2_identifier="different-replacement-target")
        with SQLiteCatalog(self.path) as catalog:
            self.assertEqual(catalog.connection.execute("PRAGMA user_version").fetchone()[0],
                             SCHEMA_VERSION)
            self.assertEqual(catalog.import_records([record], ["Empty"]), 1)
            stored = catalog.search(limit=10)[0]
            for field in (
                "game_serial", "executable_crc", "region", "revision", "pcsx2_identifier",
                "pcsx2_identifier_explicit",
                "file_sha256", "decoded_pixel_hash", "rgb_hash", "alpha_hash",
                "perceptual_hash", "width", "height", "image_format", "alpha",
                "transparency", "palette", "mipmap_count", "tags",
            ):
                source_key = "sha256" if field == "file_sha256" else field
                expected = record.get(source_key)
                if field == "file_sha256":
                    expected = record["file_sha256"]
                self.assertEqual(stored[field], expected)
            self.assertEqual(stored["path"], record["path"])
            self.assertEqual(catalog.folders(), ["Empty", "World/Trees"])
            self.assertEqual(catalog.table_count("texture_hashes"), 5)
            self.assertEqual(catalog.table_count("visual_assets"), 1)

    def test_game_correction_preserves_relationships_and_rejects_identity_collisions(self):
        first = self.record(id="first", related=[{"id": "second", "relation": "same_scene"}])
        second = self.record(
            id="second", file_name="other.png", pcsx2_identifier="other-target",
            related=[], path="",
        )
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([first, second])
            catalog.register_contributor("contributor-a", "Contributor A")
            catalog.record_revision("first", {"note": "prior"}, "contributor-a")
            changed = catalog.update_game_group(("serial", "SLUS-12345"), {
                "game": "Corrected Title", "region": "NTSC-U",
            })
            self.assertEqual(changed, 2)
            self.assertEqual(catalog.get_texture("first")["game"], "Corrected Title")
            self.assertEqual(len(catalog.search(query="Corrected Title", limit=10)), 2)
            self.assertEqual(catalog.get_texture("first")["related"], [
                {"id": "second", "relation": "same_scene"},
            ])
            self.assertEqual(catalog.revision_history("first")[0]["payload"], {"note": "prior"})
            self.assertEqual(catalog.revision_history("first")[1]["contributor_id"], None)

            catalog.import_records([self.record(
                id="collision", game="Another", game_serial="SLUS-99999",
                file_name="000000000000ABCD.png",
                pcsx2_identifier="000000000000ABCD",
                related=[],
            )])
            with self.assertRaisesRegex(ValueError, "collides"):
                catalog.update_game_group(("serial", "SLUS-12345"), {"game_serial": "SLUS-99999"})
            self.assertEqual(catalog.get_texture("first")["game_serial"], "SLUS-12345")

    def test_relink_updates_only_file_metadata_and_keeps_relationships(self):
        target = Path(self.temporary.name) / "new.png"
        target.write_bytes(b"new local bytes")
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="relink-a", related=[{"id": "relink-b", "relation": "paired"}]),
                self.record(id="relink-b", file_name="b.png", pcsx2_identifier="target-b",
                            related=[], path=""),
            ])
            catalog.register_contributor("contributor-a", "Contributor A")
            catalog.record_revision("relink-a", {"note": "before"}, "contributor-a")
            before_b = catalog.get_texture("relink-b")
            changed = catalog.relink_texture("relink-a", target, {
                "file_size": target.stat().st_size,
                "file_sha256": "f" * 64,
                "image_format": "png",
                "width": 32, "height": 16, "alpha": False,
            })
            self.assertEqual(changed["path"], str(target.resolve()))
            self.assertEqual(changed["file_name"], "new.png")
            self.assertEqual(changed["pcsx2_identifier"], "000000000000ABCD")
            self.assertEqual(changed["decoded_pixel_hash"], "b" * 64)
            self.assertEqual(changed["related"], [
                {"id": "relink-b", "relation": "paired"},
            ])
            self.assertEqual(catalog.get_texture("relink-b"), before_b)
            self.assertEqual(catalog.revision_history("relink-a")[0]["payload"], {"note": "before"})

    def test_scoped_exports_and_portable_manifest_keep_history_without_paths(self):
        manifest = Path(self.temporary.name) / "subset.ps2tdb.json"
        sqlite_export = Path(self.temporary.name) / "subset.ps2tdb"
        first = self.record(id="selected", path="/private/local/selected.png")
        second = self.record(
            id="omitted", file_name="other.png", pcsx2_identifier="other-target",
            folder="Other", path="/private/local/omitted.png", related=[],
        )
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([first, second], ["Empty"])
            catalog.register_contributor("contributor-a", "Contributor A")
            catalog.record_revision("selected", {"description": "history"}, "contributor-a")
            self.assertEqual(catalog.export_subset(sqlite_export, texture_ids=["selected"]), 1)
            self.assertEqual(catalog.export_manifest(manifest, folders=["World"]), 1)
            self.assertEqual(catalog.import_manifest(manifest), 0)
            self.assertEqual(catalog.get_texture("selected")["path"], first["path"])
        with SQLiteCatalog(sqlite_export) as exported:
            self.assertEqual(exported.table_count("textures"), 1)
            self.assertEqual(exported.revision_history("selected")[0]["contributor_id"], "contributor-a")
        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual([row["id"] for row in data["textures"]], ["selected"])
        self.assertNotIn("/private/local/selected.png", manifest.read_text(encoding="utf-8"))
        self.assertEqual(data["contributors"], [
            {"id": "contributor-a", "display_name": "Contributor A"},
        ])
        imported_path = Path(self.temporary.name) / "imported.sqlite"
        with SQLiteCatalog(imported_path) as imported:
            self.assertEqual(imported.import_manifest(manifest), 1)
            self.assertEqual(imported.import_manifest(manifest), 0)
            self.assertEqual(imported.revision_history("selected")[0]["payload"], {
                "description": "history",
            })
            self.assertEqual(imported.get_texture("selected")["path"], "")

    def test_schema_v1_migrates_and_builds_path_keys(self):
        record = self.record(
            id="migration", file_sha256="", path=r"C:\Games\Textures\Tree.PNG",
        )
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([record])
            self.remove_encyclopedia_schema(catalog)
            catalog.connection.execute("DROP INDEX textures_path_key_idx")
            catalog.connection.execute("DROP INDEX textures_replacement_target_idx")
            catalog.connection.execute("ALTER TABLE textures DROP COLUMN local_path_key")
            catalog.connection.execute(
                "ALTER TABLE textures DROP COLUMN pcsx2_identifier_explicit"
            )
            catalog.connection.execute("PRAGMA user_version = 1")
        with SQLiteCatalog(self.path) as migrated:
            self.assertEqual(
                migrated.connection.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            path_key = migrated.connection.execute(
                "SELECT local_path_key FROM textures WHERE id='migration'"
            ).fetchone()[0]
            self.assertEqual(path_key, "c:/games/textures/tree.png")

    def test_schema_v2_migrates_replacement_target_index(self):
        with SQLiteCatalog(self.path) as catalog:
            self.remove_encyclopedia_schema(catalog)
            catalog.connection.execute("DROP INDEX textures_replacement_target_idx")
            catalog.connection.execute(
                "ALTER TABLE textures DROP COLUMN pcsx2_identifier_explicit"
            )
            catalog.connection.execute("PRAGMA user_version = 2")
        with SQLiteCatalog(self.path) as migrated:
            self.assertEqual(
                migrated.connection.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            indexes = {
                row["name"] for row in migrated.connection.execute("PRAGMA index_list(textures)")
            }
            self.assertIn("textures_replacement_target_idx", indexes)

    def test_schema_v3_migrates_missing_provenance_as_explicit(self):
        record = self.record()
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([record])
            self.remove_encyclopedia_schema(catalog)
            catalog.connection.execute(
                "ALTER TABLE textures DROP COLUMN pcsx2_identifier_explicit"
            )
            catalog.connection.execute("PRAGMA user_version = 3")
        with SQLiteCatalog(self.path) as migrated:
            self.assertEqual(
                migrated.connection.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            self.assertTrue(migrated.search(limit=1)[0]["pcsx2_identifier_explicit"])

    def test_schema_v4_migrates_encyclopedia_without_losing_catalog_data(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record()])
            catalog.register_contributor("curator", "Curator")
            catalog.record_revision("texture-a", {"note": "original"}, "curator")
            self.remove_encyclopedia_schema(catalog)
            catalog.connection.execute("PRAGMA user_version = 4")
        with SQLiteCatalog(self.path) as migrated:
            self.assertEqual(migrated.connection.execute("PRAGMA user_version").fetchone()[0],
                             SCHEMA_VERSION)
            self.assertEqual(migrated.get_texture("texture-a")["pcsx2_identifier"],
                             "000000000000ABCD")
            self.assertEqual(migrated.revision_history("texture-a")[0]["contributor_id"],
                             "curator")
            self.assertTrue(migrated.entity_types())

    def test_derived_replacement_identifier_remains_implicit_after_round_trip(self):
        record = self.record(
            id="derived-id", file_name="derived.png", pcsx2_identifier="derived",
            pcsx2_identifier_explicit=False,
        )
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([record])
            self.assertFalse(catalog.search(limit=1)[0]["pcsx2_identifier_explicit"])

    def test_distinct_replacement_identifiers_are_never_deduplicated_by_hash(self):
        first = self.record()
        second = self.record(
            id="texture-b", file_name="replacement.png",
            pcsx2_identifier="different-replacement-target",
        )
        with SQLiteCatalog(self.path) as catalog:
            self.assertEqual(catalog.import_records([first, second]), 2)
            self.assertEqual(catalog.table_count("textures"), 2)
            self.assertEqual(catalog.table_count("visual_assets"), 1)
            self.assertEqual(catalog.connection.execute(
                "SELECT COUNT(*) FROM visual_asset_textures"
            ).fetchone()[0], 2)
            self.assertEqual(catalog.connection.execute(
                "SELECT COUNT(*) FROM texture_relationships"
            ).fetchone()[0], 0)

    def test_records_without_ids_receive_deterministic_replacement_ids(self):
        record = self.record()
        record.pop("id")
        with SQLiteCatalog(self.path) as catalog:
            first = catalog.import_records([record])
            first_id = catalog.search(limit=1)[0]["id"]
            second_import = catalog.import_records([record])
            self.assertEqual(second_import, 0)
            self.assertEqual(catalog.table_count("textures"), 1)
        second_path = Path(self.temporary.name) / "second.sqlite"
        with SQLiteCatalog(second_path) as catalog:
            catalog.import_records([record])
            second_id = catalog.search(limit=1)[0]["id"]
        self.assertEqual(first, 1)
        self.assertEqual(first_id, second_id)

    def test_game_releases_and_variant_relationships_are_separate(self):
        original = self.record()
        variant = self.record(
            id="variant", file_name="variant.png", pcsx2_identifier="replacement-variant",
            variant_of="texture-a", region="PAL",
        )
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([original, variant])
            self.assertEqual(catalog.table_count("games"), 2)
            relationship = catalog.connection.execute(
                "SELECT source_texture_id, target_texture_id, relation_type "
                "FROM texture_relationships"
            ).fetchone()
            self.assertEqual(tuple(relationship), ("variant", "texture-a", "variant_of"))

    def test_search_uses_fts_and_indexed_fallback(self):
        records = [
            self.record(id=f"texture-{index}", file_name=f"item{index}.png")
            for index in range(3)
        ]
        for enable_fts in (True, False):
            with self.subTest(enable_fts=enable_fts), SQLiteCatalog(
                self.path if enable_fts else Path(self.temporary.name) / "fallback.sqlite",
                enable_fts=enable_fts,
            ) as catalog:
                catalog.import_records(records)
                self.assertEqual(len(catalog.search("tree texture", limit=2)), 2)
                self.assertEqual(catalog.search("doesnotexist"), [])
                self.assertEqual(len(catalog.search(limit=1)), 1)
                self.assertEqual(len(catalog.search(limit=2, offset=1)), 2)

    def test_query_page_filters_sorts_and_returns_only_requested_rows(self):
        records = [
            self.record(
                id="row-a", file_name="a.png", description="stone wall",
                game="Example Game", game_serial="SLUS-12345", width=64, height=64,
                folder="World",
            ),
            self.record(
                id="row-b", file_name="b.png", description="stone floor",
                game="Other Game", game_serial="SLUS-54321", width=128, height=64,
                folder="Interiors",
            ),
            self.record(
                id="row-c", file_name="c.png", description="metal wall",
                game="Example Game", game_serial="SLUS-12345", width=None, height=None,
                folder="",
            ),
        ]
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records(records)
            page, count = catalog.query_page(
                query="stone", dimensions="Landscape", sort_column="file",
                limit=1, offset=0,
            )
            self.assertEqual(count, 1)
            self.assertEqual([row["id"] for row in page], ["row-b"])
            page, count = catalog.query_page(
                game_identity=("serial", "SLUS-12345"),
                folder="World",
                sort_column="file",
                limit=1,
            )
            self.assertEqual(count, 1)
            self.assertEqual([row["id"] for row in page], ["row-a"])
            page, count = catalog.query_page(dimensions="Unknown", limit=1)
            self.assertEqual(count, 1)
            self.assertEqual([row["id"] for row in page], ["row-c"])

    def test_compare_reports_additions_differences_and_ambiguous_releases(self):
        baseline_path = Path(self.temporary.name) / "baseline.sqlite"
        incoming_path = Path(self.temporary.name) / "incoming.sqlite"
        baseline = self.record()
        changed = self.record(
            id="changed",
            description=(
                "Updated from /home/player/private.png — keep this note; "
                "relative private/file.png; relative Windows private\\file.png; "
                "file URI file:///home/player/private.png"
            ),
            tags=["green", "tree"],
        )
        addition = self.record(
            id="addition", file_name="new.png", pcsx2_identifier="new-target",
            file_sha256="f" * 64,
        )
        ambiguous = self.record(
            id="ambiguous", file_name=baseline["file_name"],
            pcsx2_identifier=baseline["pcsx2_identifier"],
            region="PAL",
        )
        with SQLiteCatalog(baseline_path) as current, SQLiteCatalog(incoming_path) as other:
            current.import_records([baseline])
            other.import_records([changed, addition, ambiguous])
            before_count = current.table_count("textures")
            comparison = current.compare(other)

            self.assertEqual(comparison["new_count"], 1)
            self.assertEqual(comparison["shared_count"], 1)
            self.assertEqual(comparison["different_count"], 1)
            self.assertEqual(comparison["ambiguous_count"], 1)
            self.assertFalse(comparison["details_truncated"])
            self.assertEqual(comparison["new_textures"][0]["file_name"], "new.png")
            self.assertEqual(comparison["differences"][0]["fields"], ["description"])
            self.assertEqual(
                comparison["differences"][0]["field_values"]["description"]["selected"],
                "Updated from [local path omitted] — keep this note; "
                "relative [local path omitted]; relative Windows [local path omitted]; "
                "file URI [local path omitted]",
            )
            self.assertEqual(
                comparison["ambiguous"][0]["file_name"], baseline["file_name"]
            )
            self.assertEqual(comparison["ambiguous"][0]["reason"], "release_mismatch")
            self.assertEqual(comparison["ambiguous"][0]["incoming_release"]["region"], "PAL")
            self.assertEqual(current.table_count("textures"), before_count)

            capped = current.compare(other, detail_limit=0)
            self.assertEqual(capped["new_count"], 1)
            self.assertEqual(capped["different_count"], 1)
            self.assertEqual(capped["ambiguous_count"], 1)
            self.assertEqual(capped["new_textures"], [])
            self.assertEqual(capped["differences"], [])
            self.assertEqual(capped["ambiguous"], [])
            self.assertTrue(capped["details_truncated"])

    def test_compare_matches_replacement_target_independently_of_local_path(self):
        baseline_path = Path(self.temporary.name) / "baseline.sqlite"
        incoming_path = Path(self.temporary.name) / "incoming.sqlite"
        entry = self.record(
            file_sha256="", path=r"C:\Game\Textures\Tree.PNG",
        )
        with SQLiteCatalog(baseline_path) as current, SQLiteCatalog(incoming_path) as other:
            current.import_records([entry])
            other.import_records([dict(
                entry, id="incoming", path="c:/game/textures/tree.png",
                description="Different note",
            )])
            comparison = current.compare(other)
            self.assertEqual(comparison["shared_count"], 1)
            self.assertEqual(comparison["different_count"], 1)
            self.assertEqual(comparison["new_count"], 0)

    def test_compare_marks_missing_serial_as_ambiguous(self):
        baseline_path = Path(self.temporary.name) / "baseline.sqlite"
        incoming_path = Path(self.temporary.name) / "incoming.sqlite"
        baseline = self.record()
        incoming = self.record(id="incoming", game="Different Title", game_serial="")
        with SQLiteCatalog(baseline_path) as current, SQLiteCatalog(incoming_path) as other:
            current.import_records([baseline])
            other.import_records([incoming])
            comparison = current.compare(other)
            self.assertEqual(comparison["new_count"], 0)
            self.assertEqual(comparison["ambiguous_count"], 1)
            self.assertEqual(comparison["ambiguous"][0]["reason"], "missing_serial")

    def test_compare_distinguishes_duplicate_exact_matches(self):
        baseline_path = Path(self.temporary.name) / "baseline.sqlite"
        incoming_path = Path(self.temporary.name) / "incoming.sqlite"
        with SQLiteCatalog(baseline_path) as current, SQLiteCatalog(incoming_path) as other:
            current.import_records([
                self.record(id="current-a"),
                self.record(id="current-b"),
            ])
            other.import_records([self.record(id="incoming")])
            comparison = current.compare(other)
            self.assertEqual(comparison["ambiguous_count"], 1)
            self.assertEqual(
                comparison["ambiguous"][0]["reason"], "multiple_exact_matches"
            )

    def test_compare_rejects_bad_other_catalog_and_detail_limit(self):
        with SQLiteCatalog(self.path) as catalog:
            with self.assertRaises(TypeError):
                catalog.compare(object())
            with self.assertRaises(ValueError):
                catalog.compare(catalog, detail_limit=-1)

    def test_merge_adds_new_records_and_preserves_relationships(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        first = self.record(id="source-a", file_name="a.png", pcsx2_identifier="target-a")
        second = self.record(
            id="source-b", file_name="b.png", pcsx2_identifier="target-b",
            file_sha256="f" * 64, related=[{"id": "source-a", "relation": "variant_of"}],
        )
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as incoming:
            incoming.import_records([first, second], ["Other/Folder"])
            result = target.merge_from(incoming)
            self.assertEqual(result, {
                "added": 2, "updated": 0, "skipped": 0, "unresolved": 0,
            })
            self.assertEqual(target.table_count("textures"), 2)
            relationship = target.connection.execute(
                "SELECT source_texture_id, target_texture_id, relation_type "
                "FROM texture_relationships"
            ).fetchone()
            self.assertEqual(tuple(relationship), ("source-b", "source-a", "variant_of"))
            self.assertIn("Other/Folder", target.folders())

    def test_merge_preserves_contributors_revisions_relationships_and_redacts_paths(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        first = self.record(
            id="source-a", path="/private/contributor/tree.png", file_name="tree.png",
            pcsx2_identifier="tree-target",
            metadata={"local_path": "/private/contributor/metadata.txt"},
        )
        second = self.record(
            id="source-b", path="/private/contributor/variant.png", file_name="variant.png",
            pcsx2_identifier="variant-target", file_sha256="f" * 64,
            decoded_pixel_hash="1" * 64,
            related=[{"id": "source-a", "relation": "same_scene"}],
        )
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as incoming:
            incoming.import_records([first, second])
            incoming.register_contributor("community-id", "Community Curator")
            incoming.record_revision(
                "source-a", {"description": "Contributed metadata"},
                "community-id", "accepted",
            )
            incoming.record_revision(
                "source-b", {"description": "Related texture"}, "community-id", "unreviewed",
            )
            incoming.connection.execute(
                "UPDATE visual_assets SET metadata_json='{\"curated\":\"asset note\"}'"
            )
            result = target.merge_from(incoming)
            self.assertEqual(result["added"], 2)
            self.assertEqual(target.get_texture("source-a")["path"], "")
            self.assertEqual(target.get_texture("source-b")["path"], "")
            self.assertNotEqual(
                target.get_texture("source-a")["metadata"]["local_path"],
                "/private/contributor/metadata.txt",
            )
            self.assertEqual(
                target.connection.execute(
                    "SELECT COUNT(*) FROM visual_asset_textures"
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                target.connection.execute(
                    "SELECT metadata_json FROM visual_assets WHERE decoded_pixel_hash=?",
                    ("b" * 64,),
                ).fetchone()[0],
                '{"curated":"asset note"}',
            )
            self.assertEqual(
                target.connection.execute(
                    "SELECT relation_type FROM texture_relationships"
                ).fetchone()[0],
                "same_scene",
            )
            self.assertEqual(
                target.revision_history("source-a")[0]["contributor_id"], "community-id"
            )
            self.assertEqual(target.revision_history("source-a")[0]["moderation_status"],
                             "accepted")
            second_result = target.merge_from(incoming)
            self.assertEqual(second_result["added"], 0)
            self.assertEqual(
                target.connection.execute("SELECT COUNT(*) FROM record_revisions").fetchone()[0],
                2,
            )
            self.assertEqual(
                target.connection.execute("SELECT COUNT(*) FROM contributors").fetchone()[0],
                1,
            )

    def test_merge_updates_hash_and_visual_asset_indexes(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        current = self.record(id="current")
        incoming = self.record(
            id="incoming", file_sha256="f" * 64, decoded_pixel_hash="1" * 64,
        )
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as other:
            target.import_records([current])
            other.import_records([incoming])
            result = target.merge_from(other, {
                "incoming": {
                    "action": "update", "target_id": "current",
                    "fields": {
                        "file_sha256": "incoming",
                        "decoded_pixel_hash": "incoming",
                    },
                },
            })
            self.assertEqual(result["updated"], 1)
            self.assertEqual(target._record_by_id("current")["file_sha256"], "f" * 64)
            self.assertEqual(
                target.connection.execute(
                    "SELECT value FROM texture_hashes WHERE texture_id='current' "
                    "AND kind='file_sha256'"
                ).fetchone()[0],
                "f" * 64,
            )
            self.assertEqual(target.table_count("visual_assets"), 1)
            self.assertEqual(
                target.connection.execute(
                    "SELECT decoded_pixel_hash FROM visual_assets"
                ).fetchone()[0],
                "1" * 64,
            )

    def test_merge_requires_explicit_choices_for_conflicts_and_applies_fields(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        current = self.record(id="current", description="Original")
        incoming = self.record(id="incoming", description="Curated update")
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as other:
            target.import_records([current])
            other.import_records([incoming])
            unresolved = target.merge_from(other)
            self.assertEqual(unresolved["unresolved"], 1)
            self.assertEqual(target._record_by_id("current")["description"], "Original")

            applied = target.merge_from(other, {
                "incoming": {
                    "action": "update",
                    "target_id": "current",
                    "fields": {"description": "incoming", "tags": "current"},
                },
            })
            self.assertEqual(applied, {
                "added": 0, "updated": 1, "skipped": 0, "unresolved": 0,
            })
            self.assertEqual(target._record_by_id("current")["description"], "Curated update")
            self.assertEqual(target.revision_history("current")[0]["moderation_status"], "unreviewed")
            self.assertEqual(target.search("curated update")[0]["id"], "current")

    def test_merge_can_combine_tags_without_replacing_existing_order(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        current = self.record(id="current", tags=["Tree", "World"], folder="World")
        incoming = self.record(
            id="incoming", tags=["tree", "Nature"], folder="World/Trees"
        )
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as other:
            target.import_records([current])
            other.import_records([incoming])
            target.merge_from(other, {
                "incoming": {
                    "action": "update", "target_id": "current",
                    "fields": {"tags": "combine", "folder": "combine"},
                },
            })
            self.assertEqual(target.get_texture("current")["tags"], ["Tree", "World", "Nature"])
            self.assertEqual(target.get_texture("current")["folder"], "World/Trees")

    def test_visual_asset_metadata_conflicts_require_explicit_resolution(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        current = self.record(id="current")
        incoming = self.record(id="incoming", description="Updated note")
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as other:
            target.import_records([current])
            other.import_records([incoming])
            with target.transaction() as connection:
                connection.execute(
                    "UPDATE visual_assets SET metadata_json='{\"existing\":\"kept\"}'"
                )
            with other.transaction() as connection:
                connection.execute(
                    "UPDATE visual_assets SET metadata_json='{\"incoming\":\"preserved\"}'"
                )
            comparison = target.compare(other)
            self.assertIn("visual_asset_metadata", comparison["differences"][0]["field_keys"])
            unresolved = target.merge_from(other)
            self.assertEqual(unresolved["unresolved"], 1)
            self.assertEqual(target.visual_asset_metadata("current"), {"existing": "kept"})
            target.register_contributor("merge-actor", "Local Curator")
            target.merge_from(other, {
                "incoming": {
                    "action": "update", "target_id": "current",
                    "fields": {
                        "description": "incoming",
                        "visual_asset_metadata": "current",
                    },
                },
            }, contributor_id="merge-actor")
            self.assertEqual(target.visual_asset_metadata("current"), {"existing": "kept"})
            target.merge_from(other, {
                "incoming": {
                    "action": "update", "target_id": "current",
                    "fields": {
                        "description": "incoming",
                        "visual_asset_metadata": "incoming",
                    },
                },
            }, contributor_id="merge-actor")
            self.assertEqual(target.visual_asset_metadata("current"), {"incoming": "preserved"})
            latest = target.revision_history("current")[0]
            self.assertEqual(latest["contributor_id"], "merge-actor")

    def test_new_replacement_does_not_overwrite_shared_asset_metadata(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        first = self.record(id="first", pcsx2_identifier="replacement-a")
        second = self.record(
            id="second", file_name="other.png", pcsx2_identifier="replacement-b",
            decoded_pixel_hash="b" * 64,
        )
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as incoming:
            target.import_records([first])
            incoming.import_records([second])
            with target.transaction() as connection:
                connection.execute(
                    "UPDATE visual_assets SET metadata_json='{\"existing\":\"kept\"}'"
                )
            with incoming.transaction() as connection:
                connection.execute(
                    "UPDATE visual_assets SET metadata_json='{\"incoming\":\"not selected\"}'"
                )
            result = target.merge_from(incoming)
            self.assertEqual(result["added"], 1)
            self.assertEqual(result["unresolved"], 1)
            self.assertEqual(
                target.visual_asset_metadata("first"), {"existing": "kept"}
            )
            self.assertEqual(target.table_count("textures"), 2)

    def test_merge_surfaces_and_updates_metadata_only_conflicts(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        current = self.record(id="current", metadata={"source": "scanner"})
        incoming = self.record(id="incoming", metadata={"source": "curator"})
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as other:
            target.import_records([current])
            other.import_records([incoming])
            comparison = target.compare(other)
            self.assertEqual(comparison["differences"][0]["fields"], ["metadata"])
            self.assertEqual(target.merge_from(other)["unresolved"], 1)
            result = target.merge_from(other, {
                "incoming": {
                    "action": "update", "target_id": "current",
                    "fields": {"metadata": "incoming"},
                },
            })
            self.assertEqual(result["updated"], 1)
            self.assertEqual(target._record_by_id("current")["metadata"], {"source": "curator"})

    def test_merge_title_mapping_keeps_aliases_under_correct_game_identity(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        current = self.record(
            id="current", game="Name A", game_serial="", executable_crc="",
            region="", revision="",
        )
        incoming = self.record(
            id="incoming", game="Name B", game_serial="SLUS-12345",
            executable_crc="", region="", revision="",
        )
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as other:
            target.import_records([current])
            other.import_records([incoming])
            target.merge_from(other, {
                "incoming": {
                    "action": "update", "target_id": "current",
                    "fields": {"game": "incoming", "game_serial": "incoming"},
                },
            })
            old_identity = SQLiteCatalog._game_id(_clean_record(current))
            new_identity = SQLiteCatalog._game_id(_clean_record(incoming))
            titles = {
                row["game_id"]: row["title"]
                for row in target.connection.execute(
                    "SELECT game_id, title FROM game_titles"
                )
            }
            self.assertEqual(titles[old_identity], "Name A")
            self.assertEqual(titles[new_identity], "Name B")

    def test_merge_keeps_distinct_replacement_identifiers_with_matching_hashes(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        first = self.record(id="first", file_name="first.png", pcsx2_identifier="replacement-1")
        second = self.record(
            id="second", file_name="second.png", pcsx2_identifier="replacement-2",
        )
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as other:
            target.import_records([first])
            other.import_records([second])
            result = target.merge_from(other)
            self.assertEqual(result["added"], 1)
            self.assertEqual(target.table_count("textures"), 2)
            self.assertEqual(target.table_count("visual_assets"), 1)

    def test_merge_rolls_back_all_changes_for_invalid_field_choice(self):
        destination = Path(self.temporary.name) / "merge-destination.sqlite"
        source = Path(self.temporary.name) / "merge-source.sqlite"
        new_record = self.record(id="new", file_name="new.png", pcsx2_identifier="new-target")
        current = self.record(id="current", description="Original")
        incoming = self.record(id="incoming", description="Changed")
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as other:
            target.import_records([current])
            other.import_records([new_record, incoming])
            with self.assertRaises(ValueError):
                target.merge_from(other, {
                    "incoming": {
                        "action": "update", "target_id": "current",
                        "fields": {"pcsx2_identifier": "incoming"},
                    },
                })
            self.assertEqual(target.table_count("textures"), 1)
            self.assertEqual(target._record_by_id("current")["description"], "Original")

    def test_import_legacy_json_csv_and_tsv(self):
        for suffix in (".json", ".csv", ".txt"):
            legacy = Path(self.temporary.name) / f"legacy{suffix}"
            if suffix == ".json":
                legacy_record = self.record(
                    id=f"id-{suffix}", sha256="f" * 64, file_name="source.png",
                )
                legacy.write_text(json.dumps({
                    "schema_version": 1, "folders": ["Empty"],
                    "textures": [legacy_record],
                }), encoding="utf-8")
            else:
                with legacy.open("w", newline="", encoding="utf-8") as stream:
                    writer = csv.DictWriter(
                        stream,
                        fieldnames=(
                            "record_type", "id", "game", "game_serial", "path", "file_name",
                            "sha256", "tags", "alpha", "folder",
                        ),
                        dialect=csv.excel_tab if suffix == ".txt" else csv.excel,
                    )
                    writer.writeheader()
                    writer.writerow({"record_type": "folder", "folder": "Empty"})
                    writer.writerow({
                        "record_type": "texture", "id": f"id-{suffix}", "game": "Example",
                        "game_serial": "SLUS-12345", "path": "/local/source.png",
                        "file_name": "source.png", "sha256": "f" * 64, "tags": "one; two",
                        "alpha": "false", "folder": "World",
                    })
            target = Path(self.temporary.name) / f"target{suffix}.sqlite"
            with SQLiteCatalog(target) as catalog:
                self.assertEqual(catalog.import_legacy(legacy), 1)
                item = catalog.search(limit=1)[0]
                self.assertEqual(
                    item["path"],
                    legacy_record["path"] if suffix == ".json" else "/local/source.png",
                )
                self.assertEqual(item["tags"], ["one", "two"] if suffix == ".csv" or suffix == ".txt"
                                 else ["tree", "green"])
                self.assertIn("Empty", catalog.folders())

    def test_legacy_migration_verifies_backup_and_preserves_source(self):
        source = Path(self.temporary.name) / "legacy.json"
        source.write_text(json.dumps({"textures": [self.record()], "folders": ["Empty"]}),
                          encoding="utf-8")
        original = source.read_bytes()
        destination, backup, count = migrate_legacy_catalog(source)
        self.assertEqual(destination, source.with_suffix(".ps2tdb"))
        self.assertEqual(backup, source.with_suffix(".json.bak"))
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(count, 1)
        with SQLiteCatalog(destination) as catalog:
            self.assertEqual(catalog.table_count("textures"), 1)
            self.assertEqual(catalog.folders(), ["Empty", "World/Trees"])

    def test_legacy_migration_never_overwrites_existing_backup_or_target(self):
        source = Path(self.temporary.name) / "legacy.csv"
        source.write_text("record_type,id,game,path,file_name\n", encoding="utf-8")
        backup = source.with_suffix(".csv.bak")
        backup.write_text("keep backup", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            migrate_legacy_catalog(source)
        self.assertEqual(backup.read_text(encoding="utf-8"), "keep backup")
        backup.unlink()
        destination = source.with_suffix(".ps2tdb")
        destination.write_text("keep target", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            migrate_legacy_catalog(source)
        self.assertEqual(destination.read_text(encoding="utf-8"), "keep target")

    def test_legacy_export_round_trips_json_csv_and_tsv(self):
        source = self.record(
            alpha_notes="Observed in game", tags=["tree", "one;two", "comma,tag"],
            related=[{"id": "target", "relation": "variant_of"}],
        )
        target_record = self.record(
            id="target", file_name="replacement.png", pcsx2_identifier="replacement-target",
        )
        for suffix in (".json", ".csv", ".txt"):
            with self.subTest(suffix=suffix):
                origin = Path(self.temporary.name) / f"origin{suffix}.sqlite"
                exported = Path(self.temporary.name) / f"exported{suffix}"
                target = Path(self.temporary.name) / f"roundtrip{suffix}.sqlite"
                with SQLiteCatalog(origin) as catalog:
                    catalog.import_records([source, target_record], ["Empty"])
                    self.assertEqual(catalog.export_legacy(exported), 2)
                with SQLiteCatalog(target) as migrated:
                    self.assertEqual(migrated.import_legacy(exported), 2)
                    result = migrated.search(limit=1)[0]
                    self.assertEqual(result["id"], source["id"])
                    self.assertEqual(result["description"], source["description"])
                    self.assertEqual(result["tags"], ["tree", "one;two", "comma,tag"])
                    self.assertEqual(result["file_sha256"], source["file_sha256"])
                    self.assertEqual(result["decoded_pixel_hash"], source["decoded_pixel_hash"])
                    self.assertEqual(result["executable_crc"], source["executable_crc"])
                    self.assertEqual(result["region"], source["region"])
                    self.assertEqual(result["transparency"], source["transparency"])
                    self.assertEqual(result["metadata"], source["metadata"])
                    self.assertEqual(migrated.table_count("texture_relationships"), 1)
                    self.assertIn("Empty", migrated.folders())

    def test_export_failure_preserves_existing_destination(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record()])
            destination = Path(self.temporary.name) / "existing.json"
            destination.write_text("original", encoding="utf-8")
            with patch("database.json.dump", side_effect=TypeError("serialization failed")):
                with self.assertRaisesRegex(TypeError, "serialization failed"):
                    catalog.export_legacy(destination)
            self.assertEqual(destination.read_text(encoding="utf-8"), "original")

    def test_import_failure_rolls_back_records_folders_and_relationships(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record()])
            with self.assertRaises(ValueError):
                catalog.import_records([
                    self.record(id="new", folder="Transient"),
                    self.record(id="new", folder="Transient"),
                ])
            self.assertEqual(catalog.table_count("textures"), 1)
            self.assertNotIn("Transient", catalog.folders())
            with self.assertRaises(sqlite3.IntegrityError):
                catalog.import_records([
                    self.record(id="variant", variant_of="missing-target")
                ])
            self.assertEqual(catalog.table_count("textures"), 1)

    def test_malformed_records_and_unknown_schema_rejected(self):
        with SQLiteCatalog(self.path) as catalog:
            for invalid in (
                self.record(id="bad-alpha", alpha="sometimes"),
                self.record(id="bad-serial", game_serial="unknown"),
                self.record(id="bad-hash", file_sha256="not-a-hash"),
                self.record(id="short-sha", file_sha256="a" * 32),
                self.record(id="bad-crc", executable_crc="not-crc"),
            ):
                with self.subTest(invalid=invalid["id"]), self.assertRaises(ValueError):
                    catalog.import_records([invalid])
            self.assertEqual(catalog.table_count("textures"), 0)

        newer = Path(self.temporary.name) / "newer.sqlite"
        connection = sqlite3.connect(newer)
        connection.execute("PRAGMA user_version = 999")
        connection.close()
        with self.assertRaisesRegex(ValueError, "Unsupported SQLite catalog schema version"):
            SQLiteCatalog(newer)

        malformed = Path(self.temporary.name) / "malformed.sqlite"
        connection = sqlite3.connect(malformed)
        connection.execute("PRAGMA user_version = 1")
        connection.close()
        with self.assertRaisesRegex(ValueError, "schema is missing required columns"):
            SQLiteCatalog(malformed)

    def test_manifest_is_versioned_and_does_not_export_local_path(self):
        record = self.record(
            file_name=r"C:\Users\player\texture.png",
            related=[{"id": "zz-target", "relation": "variant_of"}],
            alpha_notes="Observed in game",
            metadata={"note": r"Source: \\server\Users\Jane Doe\secret.png; curated note remains"},
        )
        target_record = self.record(
            id="zz-target", file_name="replacement.png",
            pcsx2_identifier="replacement-target",
        )
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([record, target_record], ["Empty"])
            manifest_path = Path(self.temporary.name) / "share.json"
            self.assertEqual(catalog.export_manifest(manifest_path), 2)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["manifest_version"], 1)
            self.assertEqual(manifest["folders"], ["Empty", "World/Trees"])
            exported = manifest["textures"][0]
            self.assertNotIn("path", exported)
            self.assertNotIn("local_path", exported)
            self.assertNotIn(record["path"], manifest_path.read_text(encoding="utf-8"))
            self.assertNotIn(r"C:\Users\player\texture.png", manifest_path.read_text(encoding="utf-8"))
            self.assertNotIn(r"\\server\Users\Jane Doe\secret.png", manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(exported["alpha_notes"], "Observed in game")
            self.assertEqual(
                exported["metadata"],
                {"note": "Source: [local path omitted]; curated note remains"},
            )
            self.assertEqual(exported["file_name"], "texture.png")
            imported = Path(self.temporary.name) / "contributed.json"
            imported.write_text(json.dumps(manifest), encoding="utf-8")
            other = Path(self.temporary.name) / "contributed.sqlite"
            with SQLiteCatalog(other) as target:
                self.assertEqual(target.import_manifest(imported), 2)
                self.assertEqual(target.search()[0]["path"], "")
                self.assertEqual(target.table_count("texture_relationships"), 1)

    def test_manifest_redacts_absolute_paths_with_spaces(self):
        examples = (
            r"Windows: C:\Users\Jane Doe\secret.png, note remains",
            r"Network: \\server\Users\Jane Doe\secret.png; note remains",
            "Unix: /home/jane doe/secret.png — note remains",
            "Source: (/home/jane doe/secret.png) — note remains",
            "File URI: file:///home/jane/secret.png — note remains",
            "Relative: private/secret.png; note remains",
            r"Relative Windows: private\secret.png; note remains",
        )
        for index, note in enumerate(examples):
            with self.subTest(note=note):
                path = Path(self.temporary.name) / f"private-{index}.sqlite"
                output = Path(self.temporary.name) / f"private-{index}.json"
                record = self.record(
                    id=f"private-{index}",
                    alpha_notes=note,
                    description=(
                        "See https://example.com/path for details; alpha / ignored; "
                        "the /literal/ delimiters remain"
                    ),
                    metadata={"private": note},
                )
                with SQLiteCatalog(path) as catalog:
                    catalog.import_records([record])
                    catalog.export_manifest(output)
                serialized = output.read_text(encoding="utf-8")
                self.assertNotIn("Jane", serialized)
                self.assertNotIn("/home/jane", serialized)
                self.assertNotIn(r"\\server", serialized)
                self.assertIn("note remains", serialized)
                if note.startswith("Source:"):
                    self.assertIn("([local path omitted]) — note remains", serialized)
                self.assertIn("https://example.com/path for details", serialized)
                self.assertIn("alpha / ignored", serialized)
                self.assertIn("the /literal/ delimiters remain", serialized)

    def test_import_rejects_absolute_database_folder_paths(self):
        with SQLiteCatalog(self.path) as catalog:
            with self.assertRaisesRegex(ValueError, "must be relative"):
                catalog.import_records([self.record(folder="/home/user/private")])
            with self.assertRaisesRegex(ValueError, "must be relative"):
                catalog.import_records([self.record(folder=r"C:\Users\user\private")])
            with self.assertRaisesRegex(ValueError, "must be relative"):
                catalog.import_records([], folders=["/home/user/private"])
            with self.assertRaisesRegex(ValueError, "must not contain parent"):
                catalog.import_records([], folders=["World/../private"])
            self.assertEqual(catalog.table_count("textures"), 0)
            self.assertEqual(catalog.folders(), [])

    def test_failed_manifest_version_is_rejected(self):
        manifest = Path(self.temporary.name) / "bad-manifest.json"
        manifest.write_text('{"manifest_version": 9, "textures": []}', encoding="utf-8")
        with SQLiteCatalog(self.path) as catalog, self.assertRaises(ValueError):
            catalog.import_manifest(manifest)

    def test_database_backup_is_supported_by_sqlite_online_backup_api(self):
        backup = Path(self.temporary.name) / "backup.sqlite"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record()])
            catalog.backup_to(backup)
            with self.assertRaises(ValueError):
                catalog.backup_to(self.path)
        with SQLiteCatalog(backup) as copy:
            self.assertEqual(copy.table_count("textures"), 1)
            self.assertEqual(copy.search()[0]["file_name"], "000000000000ABCD.png")

    def test_revision_history_tracks_contributor_and_moderation_cursor(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record()])
            catalog.register_contributor("community-user", "Texture Curator")
            first = catalog.record_revision(
                "texture-a", {"description": "First contribution"},
                "community-user", "accepted",
            )
            second = catalog.record_revision(
                "texture-a", {"tags": ["review"]}, moderation_status="unreviewed",
            )
            self.assertEqual((first, second), (1, 2))
            history = catalog.revision_history("texture-a")
            self.assertEqual(history[0]["contributor_id"], "community-user")
            self.assertEqual(history[0]["moderation_status"], "accepted")
            self.assertEqual(history[0]["payload"], {"description": "First contribution"})
            self.assertEqual(catalog.revisions_since(history[0]["id"], limit=1)[0]["revision"], 2)
            with self.assertRaises(ValueError):
                catalog.record_revision("texture-a", {}, moderation_status="pending")

    def test_sqlite_undo_capture_replays_bulk_fields_without_losing_relationships(self):
        first = self.record(
            id="undo-first",
            related=[{"id": "undo-second", "relation": "same_scene"}],
        )
        second = self.record(
            id="undo-second", file_name="second.png", pcsx2_identifier="second-target",
            related=[],
        )
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([first, second])
            catalog.register_contributor("curator", "Catalog Curator")
            catalog.record_revision(
                "undo-first", {"description": "Historical value"}, "curator", "accepted"
            )
            revision_count = len(catalog.revision_history("undo-first"))
            relationship = [
                tuple(row) for row in catalog.connection.execute(
                    "SELECT source_texture_id, target_texture_id, relation_type "
                    "FROM texture_relationships"
                )
            ]
            token = catalog.create_undo_capture(
                ("description", "tags"), texture_ids=("undo-first", "undo-second")
            )
            self.assertEqual(
                catalog.update_textures_fields(
                    catalog.undo_capture_texture_ids(token),
                    {"description": "Bulk edited", "tags": ["bulk"]},
                ),
                2,
            )
            self.assertEqual(catalog.finalize_undo_capture(token), 2)

            catalog.apply_undo_capture(token, undo=True)
            self.assertEqual(catalog.get_texture("undo-first")["description"], first["description"])
            self.assertEqual(catalog.get_texture("undo-first")["tags"], first["tags"])
            self.assertEqual(catalog.get_texture("undo-second")["description"], second["description"])
            self.assertEqual(
                [tuple(row) for row in catalog.connection.execute(
                    "SELECT source_texture_id, target_texture_id, relation_type "
                    "FROM texture_relationships"
                )],
                relationship,
            )
            self.assertEqual(
                catalog.revision_history("undo-first")[0]["contributor_id"], "curator"
            )
            self.assertGreaterEqual(
                len(catalog.revision_history("undo-first")), revision_count
            )

            catalog.apply_undo_capture(token, undo=False)
            self.assertEqual(catalog.get_texture("undo-first")["description"], "Bulk edited")
            self.assertEqual(catalog.get_texture("undo-second")["tags"], ["bulk"])

    def test_bulk_update_cancellation_rolls_back_every_record(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="cancel-a"),
                self.record(id="cancel-b", file_name="b.png", pcsx2_identifier="target-b"),
            ])
            class CancelAfterFirstRecord:
                checks = 0

                def is_set(self):
                    self.checks += 1
                    return self.checks > 1

            cancellation = CancelAfterFirstRecord()
            with self.assertRaises(InterruptedError):
                catalog.update_textures_fields(
                    ("cancel-a", "cancel-b"), {"description": "Cancelled"},
                    cancel_event=cancellation,
                )
            self.assertEqual(catalog.get_texture("cancel-a")["description"],
                             "A test tree texture")
            self.assertEqual(catalog.get_texture("cancel-b")["description"],
                             "A test tree texture")

    def test_bulk_tag_append_and_remove_are_case_insensitive_and_transactional(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="tag-edit", tags=["Tree", "green"])])
            catalog.update_textures_fields(
                ("tag-edit",), {}, tag_operation=("Append", ["green", "forest"])
            )
            self.assertEqual(catalog.get_texture("tag-edit")["tags"], ["Tree", "green", "forest"])
            catalog.update_textures_fields(
                ("tag-edit",), {}, tag_operation=("Remove", ["TREE"])
            )
            self.assertEqual(catalog.get_texture("tag-edit")["tags"], ["green", "forest"])

    def test_ten_thousand_rows_remain_paginated_and_searchable(self):
        with SQLiteCatalog(self.path) as catalog:
            records = (
                self.record(
                    id=f"large-{index:05d}",
                    game=f"Game {index % 100}",
                    game_serial=f"SLUS-{index % 100000:05d}",
                    file_name=f"texture-{index:05d}.png",
                    pcsx2_identifier=f"target-{index:05d}",
                    file_sha256=f"{index:064x}",
                    decoded_pixel_hash="f" * 64,
                    description="synthetic catalog entry",
                )
                for index in range(10_000)
            )
            self.assertEqual(catalog.import_records(records), 10_000)
            self.assertEqual(catalog.table_count("textures"), 10_000)
            self.assertEqual(len(catalog.search("synthetic catalog", limit=25)), 25)
            self.assertEqual(len(catalog.search("synthetic catalog", limit=25, offset=9990)), 10)

    def test_entity_collections_categories_relationships_and_manifest_round_trip(self):
        manifest = Path(self.temporary.name) / "encyclopedia.json"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="encyclopedia-texture", related=[])])
            parent = catalog.create_entity(
                "Forest", "Location", aliases=["Woodland"],
                game_identity=("serial", "SLUS-12345"),
            )
            child = catalog.create_entity(
                "Ancient Tree", "Landmark",
                game_identity=("serial", "SLUS-12345"),
            )
            catalog.add_entity_relationship(child, parent, "part of")
            catalog.assign_entity_category(child, "builtin:environment.vegetation")
            catalog.associate_texture(
                "encyclopedia-texture", child, role="Bark", usage_context="Forest area",
                confirmation_status="confirmed",
            )
            self.assertEqual(catalog.search_entities("Woodland")[1], 1)
            self.assertEqual(catalog.query_entity_textures(child)[1], 1)
            self.assertEqual(
                catalog.query_entity_textures(parent, include_nested=True)[1], 1
            )
            catalog.export_manifest(manifest)

        imported_path = Path(self.temporary.name) / "round-trip.sqlite"
        with SQLiteCatalog(imported_path) as imported:
            self.assertEqual(imported.import_manifest(manifest), 1)
            self.assertEqual(imported.import_manifest(manifest), 0)
            entity_id = imported.search_entities("Ancient Tree", limit=1)[0][0]["id"]
            entity = imported.get_entity(entity_id)
            self.assertEqual(entity["categories"][0]["id"], "builtin:environment.vegetation")
            self.assertEqual(imported.texture_entities("encyclopedia-texture")[0]["role"], "Bark")
            parent_entity = imported.search_entities("Forest", limit=1)[0][0]
            self.assertEqual(
                imported.query_entity_textures(parent_entity["id"], include_nested=True)[1], 1
            )

    def test_related_entities_and_category_search_are_paginated_by_identity(self):
        with SQLiteCatalog(self.path) as catalog:
            parent = catalog.create_entity("Region", "Location")
            children = [
                catalog.create_entity("House", "Building") for _ in range(53)
            ]
            for child in children:
                catalog.add_entity_relationship(child, parent, "located within")
                catalog.assign_entity_category(child, "builtin:building.houses")
            first, count = catalog.related_entities_page(parent, limit=50)
            second, count2 = catalog.related_entities_page(parent, limit=50, offset=50)
            self.assertEqual((count, count2, len(first), len(second)), (53, 53, 50, 3))
            self.assertEqual({row["entity_id"] for row in first + second}, set(children))
            self.assertTrue(all(row["direction"] == "incoming" for row in first + second))
            reverse, count = catalog.related_entities_page(children[0])
            self.assertEqual((count, reverse[0]["entity_id"], reverse[0]["direction"]),
                             (1, parent, "outgoing"))
            page, count = catalog.search_entities(
                category_id="builtin:buildings", limit=10, offset=10,
            )
            self.assertEqual((count, len(page)), (53, 10))

    def test_texture_file_order_offset_matches_query_page(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="z", file_name="z.png", pcsx2_identifier="target-z"),
                self.record(id="a", file_name="A.png", pcsx2_identifier="target-a"),
                self.record(id="b", file_name="b.png", pcsx2_identifier="target-b"),
            ])
            rows, _ = catalog.query_page(sort_column="file", limit=10)
            for index, row in enumerate(rows):
                self.assertEqual(catalog.texture_file_order_offset(row["id"]), index)
            self.assertIsNone(catalog.texture_file_order_offset("missing"))


if __name__ == "__main__":
    unittest.main()

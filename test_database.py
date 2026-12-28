import csv
import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
import uuid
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
            "entity_identity_mappings", "catalog_metadata",
        ):
            catalog.connection.execute(f"DROP TABLE IF EXISTS {table}")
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

    def test_schema_v6_migration_assigns_catalog_identity(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record()])
            catalog.connection.execute("DROP TABLE catalog_metadata")
            catalog.connection.execute("PRAGMA user_version = 6")
        with SQLiteCatalog(self.path) as migrated:
            self.assertEqual(
                migrated.connection.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            identity = migrated._catalog_identity()
            self.assertEqual(len(identity), 36)
            self.assertTrue(migrated.get_texture("texture-a"))

    def test_scan_redo_preserves_import_identity_relationships_and_search(self):
        with SQLiteCatalog(self.path) as catalog:
            records = [
                self.record(
                    id="scan-a", path=str(Path(__file__).resolve()),
                    related=[{"id": "scan-b", "relation": "same_scene"}],
                ),
                self.record(
                    id="scan-b", path=str(Path(__file__).resolve()),
                    file_name="another-target.png", pcsx2_identifier="another-target",
                ),
            ]
            result = catalog.integrate_scanned_records(records)
            self.assertEqual(result.imported, 2)
            from scan_staging import ScanStagingStore

            signature = ScanStagingStore.record_signature(1, records[0])
            catalog.archive_scan_recognition_reviews(uuid.uuid4().hex, [{
                "sequence": 1, "record": records[0], "suggestion": {},
                "status": "rejected", "record_signature": signature,
                "evidence_signature": ScanStagingStore.evidence_signature(signature, {}),
                "texture_id": "scan-a",
            }])
            archive = [
                dict(row) for row in catalog.connection.execute(
                    "SELECT * FROM scan_recognition_reviews"
                )
            ]
            before = [catalog.get_texture(record["id"]) for record in records]
            relationships = [
                tuple(row) for row in catalog.connection.execute(
                    """SELECT source_texture_id,target_texture_id,relation_type
                       FROM texture_relationships
                       ORDER BY source_texture_id,target_texture_id,relation_type"""
                )
            ]
            versions = [
                dict(row) for row in catalog.connection.execute(
                    "SELECT * FROM texture_file_versions ORDER BY id"
                )
            ]
            for _ in range(2):
                self.assertEqual(catalog.undo_scanned_import(result.undo_token), 2)
                self.assertIsNone(catalog.get_texture("scan-a"))
                self.assertEqual(catalog.connection.execute(
                    "SELECT COUNT(*) FROM texture_relationships"
                ).fetchone()[0], 0)
                with self.assertRaisesRegex(ValueError, "already undone"):
                    catalog.undo_scanned_import(result.undo_token)
                self.assertEqual(catalog.redo_scanned_import(result.undo_token), 2)
                self.assertEqual(
                    [catalog.get_texture(record["id"]) for record in records], before
                )
                self.assertEqual([
                    tuple(row) for row in catalog.connection.execute(
                        """SELECT source_texture_id,target_texture_id,relation_type
                           FROM texture_relationships
                           ORDER BY source_texture_id,target_texture_id,relation_type"""
                    )
                ], relationships)
                self.assertEqual([
                    dict(row) for row in catalog.connection.execute(
                        "SELECT * FROM texture_file_versions ORDER BY id"
                    )
                ], versions)
                self.assertEqual(len(catalog.search(query="tree")), 2)
                self.assertEqual([
                    dict(row) for row in catalog.connection.execute(
                        "SELECT * FROM scan_recognition_reviews"
                    )
                ], archive)
            catalog.discard_scanned_import_undo(result.undo_token)
            with self.assertRaisesRegex(ValueError, "no remaining redo"):
                catalog.redo_scanned_import(result.undo_token)
            with self.assertRaisesRegex(ValueError, "no remaining changes"):
                catalog.undo_scanned_import(result.undo_token)

    def test_scan_redo_rejects_intervening_edits_and_retains_capture(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(path="")])
            result = catalog.integrate_scanned_records([
                self.record(id="scanner-id", path=str(Path(__file__).resolve()))
            ])
            after = catalog.get_texture("texture-a")
            self.assertEqual(catalog.undo_scanned_import(result.undo_token), 1)
            with catalog.transaction() as connection:
                connection.execute(
                    "UPDATE textures SET description='Later edit' WHERE id='texture-a'"
                )
            with self.assertRaisesRegex(ValueError, "changed after undo"):
                catalog.redo_scanned_import(result.undo_token)
            self.assertEqual(catalog.get_texture("texture-a")["path"], "")
            self.assertEqual(catalog.get_texture("texture-a")["description"], "Later edit")
            with catalog.transaction() as connection:
                connection.execute(
                    "UPDATE textures SET description=? WHERE id='texture-a'",
                    (after["description"],),
                )
            self.assertEqual(catalog.redo_scanned_import(result.undo_token), 1)
            self.assertEqual(catalog.get_texture("texture-a"), after)

    def test_scan_redo_rejects_recreated_identity_without_partial_replay(self):
        with SQLiteCatalog(self.path) as catalog:
            result = catalog.integrate_scanned_records([
                self.record(id="scan-a"),
                self.record(
                    id="scan-b", file_name="another-target.png",
                    pcsx2_identifier="another-target",
                ),
            ])
            catalog.undo_scanned_import(result.undo_token)
            catalog.import_records([self.record(id="scan-b", description="Later import")])
            with self.assertRaises(ValueError):
                catalog.redo_scanned_import(result.undo_token)
            self.assertIsNone(catalog.get_texture("scan-a"))
            self.assertEqual(catalog.get_texture("scan-b")["description"], "Later import")

    def test_scan_redo_rejects_new_replacement_collision_and_release_changes(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(
                id="existing", file_name="existing.png", pcsx2_identifier="existing",
            )])
            result = catalog.integrate_scanned_records([self.record(id="scan-a")])
            catalog.undo_scanned_import(result.undo_token)
            catalog.import_records([self.record(id="different-id")])
            with self.assertRaisesRegex(ValueError, "changed after undo"):
                catalog.redo_scanned_import(result.undo_token)
            self.assertIsNone(catalog.get_texture("scan-a"))
            catalog.delete_texture("different-id")
            with catalog.transaction() as connection:
                connection.execute("UPDATE games SET revision='Different revision'")
            with self.assertRaisesRegex(ValueError, "changed after undo"):
                catalog.redo_scanned_import(result.undo_token)
            self.assertIsNone(catalog.get_texture("scan-a"))

    def test_schema_v7_migration_preserves_local_file_associations(self):
        source = Path(self.temporary.name) / "legacy-local.png"
        source.write_bytes(b"local original texture")
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(path=str(source), source_kind="dump"),
            ])
            for table in (
                "texture_file_versions", "scan_undo_added", "scan_undo_paths",
                "scan_undo_games", "scan_undo_folders", "scan_undo_assets",
                "scan_undo_relationships", "scan_undo_versions",
                "scan_undo_version_states",
            ):
                catalog.connection.execute(f"DROP TABLE {table}")
            catalog.connection.execute("PRAGMA user_version=7")
        with SQLiteCatalog(self.path) as migrated:
            versions = migrated.file_versions("texture-a")
            self.assertEqual(len(versions), 1)
            self.assertEqual(versions[0]["local_path"], str(source))
            self.assertTrue(versions[0]["available"])
            self.assertTrue(versions[0]["is_preferred"])
            self.assertEqual(versions[0]["classification"], "original")

    def test_catalog_correction_rejection_is_evidence_scoped_and_undoable(self):
        generated = "World / Trees / 000000000000ABCD"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(description=generated)])
            rows, count = catalog.catalog_correction_page(
                correction_filter="description",
            )
            self.assertEqual(count, 1)
            row = rows[0]
            token = catalog.create_catalog_undo_capture()
            rejected = catalog.reject_catalog_corrections([{
                "texture_id": row["id"],
                "evidence_signatures": {
                    "description": row["description_evidence_signature"],
                },
            }])
            self.assertEqual(rejected, 1)
            self.assertEqual(catalog.finalize_catalog_undo_capture(token), 1)
            self.assertEqual(
                catalog.catalog_correction_page(
                    correction_filter="description",
                )[1],
                0,
            )

            catalog.apply_catalog_undo_capture(token, undo=True)
            self.assertEqual(
                catalog.catalog_correction_page(
                    correction_filter="description",
                )[1],
                1,
            )
            catalog.apply_catalog_undo_capture(token, undo=False)
            self.assertEqual(
                catalog.catalog_correction_page(
                    correction_filter="description",
                )[1],
                0,
            )

    def test_catalog_correction_rejection_refuses_stale_evidence(self):
        generated = "World / Trees / 000000000000ABCD"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(description=generated)])
            row = catalog.catalog_correction_page(
                correction_filter="description",
            )[0][0]
            with self.assertRaisesRegex(ValueError, "evidence changed"):
                catalog.reject_catalog_corrections([{
                    "texture_id": row["id"],
                    "evidence_signatures": {"description": "0" * 64},
                }])

    def test_catalog_correction_rejection_does_not_hide_changed_evidence(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(description="World / Trees / 000000000000ABCD"),
            ])
            initial = catalog.catalog_correction_page(
                correction_filter="description",
            )[0][0]
            catalog.reject_catalog_corrections([{
                "texture_id": initial["id"],
                "evidence_signatures": {
                    "description": initial["description_evidence_signature"],
                },
            }])
            catalog.update_texture_fields("texture-a", {
                "folder": "World/Leaves",
                "description": "World / Leaves / 000000000000ABCD",
            })

            current, count = catalog.catalog_correction_page(
                correction_filter="description",
            )
            self.assertEqual(count, 1)
            self.assertNotEqual(
                current[0]["description_evidence_signature"],
                initial["description_evidence_signature"],
            )

    def test_schema_v12_migration_adds_region_fingerprint_indexes(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="v12-fingerprint")])
            catalog.connection.execute("DROP TABLE atlas_region_fingerprint_bands")
            catalog.connection.execute("DROP TABLE atlas_region_fingerprints")
            catalog.connection.execute("PRAGMA user_version=12")
        with SQLiteCatalog(self.path) as migrated:
            self.assertEqual(
                migrated.connection.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            self.assertEqual(
                migrated.connection.execute(
                    "SELECT COUNT(*) FROM pragma_index_list('atlas_region_fingerprints') "
                    "WHERE name='atlas_region_fingerprints_exact_idx'"
                ).fetchone()[0],
                1,
            )

    def test_schema_v19_migration_adds_correction_exceptions(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.connection.execute("DROP TABLE catalog_correction_exceptions")
            catalog.connection.execute("PRAGMA user_version=19")
        with SQLiteCatalog(self.path) as migrated:
            self.assertEqual(
                migrated.connection.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            self.assertEqual(
                migrated.connection.execute(
                    "SELECT COUNT(*) FROM pragma_table_info('catalog_correction_exceptions')"
                ).fetchone()[0],
                3,
            )

    def test_schema_v14_migration_adds_variant_navigation_index(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.connection.execute("DROP INDEX texture_relationships_target_idx")
            catalog.connection.execute("PRAGMA user_version=14")
        with SQLiteCatalog(self.path) as migrated:
            self.assertEqual(
                migrated.connection.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            self.assertEqual(
                migrated.connection.execute(
                    "SELECT COUNT(*) FROM pragma_index_list('texture_relationships') "
                    "WHERE name='texture_relationships_target_idx'"
                ).fetchone()[0],
                1,
            )

    def test_local_file_versions_export_without_local_files(self):
        source = Path(self.temporary.name) / "private-version.png"
        source.write_bytes(b"texture data")
        destination = Path(self.temporary.name) / "metadata-only.ps2tdb.json"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(path=str(source))])
            catalog.export_manifest(destination)

        payload = destination.read_text(encoding="utf-8")
        self.assertNotIn(str(source), payload)
        self.assertEqual(len(json.loads(payload)["texture_file_versions"]), 1)
        self.assertNotIn("texture data", payload)

    def test_manifest_file_versions_round_trip_and_old_v1(self):
        manifest = Path(self.temporary.name) / "versions.json"
        old_manifest = Path(self.temporary.name) / "old.json"
        private_path = str(Path(self.temporary.name) / "private" / "alternate.dds")
        with SQLiteCatalog(self.path) as source:
            source.import_records([
                self.record(source_kind="dump"),
                self.record(id="other-release", revision="1.02", source_kind="dump"),
                self.record(id="other-target", file_name="other.png",
                            pcsx2_identifier="other", source_kind="dump"),
            ])
            with source.transaction() as connection:
                version_id, _ = source._insert_file_version(
                    connection,
                    _clean_record(self.record(
                        path=private_path, source_kind="replacement", image_format="dds",
                        file_sha256="f" * 64,
                        transparency={"mode": "rgba", "notes": private_path,
                                      "image_bytes": "deadbeef"},
                    )),
                    "texture-a",
                )
                source._insert_image_fingerprint(
                    connection, "texture-a",
                    {"algorithm": "phash64", "version": 1, "digest": "1" * 16,
                     "image_role": "replacement", "source_file_sha256": "f" * 64,
                     "characteristics": {
                         "source": private_path, "alpha_min": 0,
                         "normalized_rgb_16": "deadbeef", "image_bytes": "deadbeef",
                     }},
                    file_version_id=version_id,
                )
            source.export_manifest(manifest)
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(source.import_manifest(manifest), 0)
            self.assertEqual(
                source.connection.execute(
                    "SELECT local_path FROM texture_file_versions WHERE id=?", (version_id,)
                ).fetchone()["local_path"], private_path,
            )
            self.assertNotIn(private_path, json.dumps(payload))
            self.assertNotIn("deadbeef", json.dumps(payload))
            versions = payload["texture_file_versions"]
            self.assertEqual(len(versions), 4)
            self.assertFalse(any(
                {"local_path", "local_path_key", "available"} & version.keys()
                for version in versions
            ))
            alternate = next(item for item in versions if item["id"] == version_id)
            self.assertEqual((alternate["classification"], alternate["image_format"]),
                             ("replacement", "dds"))
            self.assertEqual(
                (alternate["dump_organization"], alternate["replacement_location"],
                 alternate["workflow_status"]),
                ("unknown", "unknown", "unverified"),
            )
            self.assertEqual(alternate["target"]["game_serial"], "SLUS-12345")
            self.assertEqual(alternate["target"]["revision"], "1.01")
            self.assertEqual(alternate["target"]["pcsx2_identifier"], "000000000000ABCD")
            self.assertEqual(alternate["fingerprints"][0]["digest"], "1" * 16)
            self.assertEqual(alternate["fingerprints"][0]["characteristics"], {"alpha_min": 0})
            self.assertEqual(alternate["transparency"], {"mode": "rgba"})
            self.assertFalse(any(
                fp["digest"] == "1" * 16
                for texture in payload["textures"] for fp in texture["fingerprints"]
            ))
            scoped = Path(self.temporary.name) / "scoped.json"
            source.export_manifest(scoped, texture_ids=["other-release"])
            scoped_payload = json.loads(scoped.read_text(encoding="utf-8"))
            self.assertEqual(
                {item["id"] for item in scoped_payload["texture_file_versions"]},
                {item["id"] for item in versions if item["texture_id"] == "other-release"},
            )
            foreign_payload = dict(payload)
            foreign_payload["texture_file_versions"] = [
                dict(alternate, texture_id="other-release")
            ]
            foreign_file = Path(self.temporary.name) / "foreign-release.json"
            foreign_file.write_text(json.dumps(foreign_payload), encoding="utf-8")
            with SQLiteCatalog(Path(self.temporary.name) / "foreign-release.sqlite") as other:
                with self.assertRaisesRegex(ValueError, "exact release"):
                    other.import_manifest(foreign_file)
                self.assertIsNone(other.get_texture("texture-a"))
                self.assertIsNone(other.get_texture("other-release"))
            old_payload = dict(payload)
            del old_payload["texture_file_versions"]
            old_payload["future_member"] = {"ignored": True}
            old_manifest.write_text(json.dumps(old_payload), encoding="utf-8")
            alternate.update({"local_path": private_path, "available": 1,
                              "future_field": "ignored"})
            manifest.write_text(json.dumps(payload), encoding="utf-8")

        with SQLiteCatalog(Path(self.temporary.name) / "old.sqlite") as old:
            self.assertEqual(old.import_manifest(old_manifest), 3)
            self.assertEqual(old.file_versions("texture-a"), [])
        with SQLiteCatalog(Path(self.temporary.name) / "recipient.sqlite") as recipient:
            self.assertEqual(recipient.import_manifest(manifest), 3)
            self.assertEqual(recipient.import_manifest(manifest), 0)
            imported = recipient.file_versions("texture-a")
            self.assertEqual({item["image_format"] for item in imported}, {"png", "dds"})
            self.assertTrue(all(not item["local_path"] and not item["available"]
                                for item in imported))
            self.assertEqual(len(recipient.file_versions("other-release")), 1)
            self.assertEqual(len(recipient.file_versions("other-target")), 1)
            fingerprint = recipient.connection.execute(
                "SELECT digest FROM image_fingerprints WHERE file_version_id=? "
                "AND algorithm_version=1", (version_id,)
            ).fetchone()
            self.assertEqual(fingerprint["digest"], "1" * 16)
            self.assertIsNone(recipient.connection.execute(
                "SELECT 1 FROM image_fingerprints WHERE file_version_id IS NULL AND digest=?",
                ("1" * 16,),
            ).fetchone())

    def test_manifest_file_version_duplicates_and_collisions_roll_back(self):
        manifest = Path(self.temporary.name) / "versions.json"
        with SQLiteCatalog(self.path) as source:
            source.import_records([self.record()])
            source.export_manifest(manifest)
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        version = payload["texture_file_versions"][0]
        with SQLiteCatalog(Path(self.temporary.name) / "recipient.sqlite") as recipient:
            duplicate = dict(payload)
            duplicate["texture_file_versions"] = [version, dict(version)]
            manifest.write_text(json.dumps(duplicate), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Duplicate texture file version"):
                recipient.import_manifest(manifest)
            self.assertIsNone(recipient.get_texture("texture-a"))
            missing = dict(payload)
            missing["texture_file_versions"] = [dict(version, texture_id="not-in-manifest")]
            manifest.write_text(json.dumps(missing), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "exact manifest texture"):
                recipient.import_manifest(manifest)
            self.assertIsNone(recipient.get_texture("texture-a"))
            manifest.write_text(json.dumps(payload), encoding="utf-8")
            recipient.import_manifest(manifest)
            before = recipient.file_versions("texture-a")
            collision = dict(version, image_format="dds")
            payload["texture_file_versions"] = [collision]
            manifest.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "identity conflicts"):
                recipient.import_manifest(manifest)
            self.assertEqual(recipient.file_versions("texture-a"), before)

            payload["texture_file_versions"] = [dict(version, texture_id="other-release")]
            manifest.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "exact manifest texture"):
                recipient.import_manifest(manifest)
            self.assertEqual(recipient.file_versions("texture-a"), before)

            payload["texture_file_versions"] = [dict(version, target=dict(
                version["target"], revision="1.02"
            ))]
            manifest.write_text(json.dumps(payload), encoding="utf-8")
            with SQLiteCatalog(Path(self.temporary.name) / "foreign.sqlite") as foreign:
                with self.assertRaisesRegex(ValueError, "exact release"):
                    foreign.import_manifest(manifest)
                self.assertIsNone(foreign.get_texture("texture-a"))

    def test_portable_manifest_scope_preview_matches_release_folder_and_selection(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(
                    id="scope-selected", revision="1.00",
                    folder="World/Trees/Forest",
                    description=r"Seen at C:\Users\private\notes.txt",
                ),
                self.record(
                    id="scope-other-folder", revision="1.00",
                    folder="World/Buildings",
                ),
                self.record(
                    id="scope-other-release", revision="2.00",
                    folder="World/Trees/Forest",
                ),
            ])
            release_id = catalog.connection.execute(
                """SELECT id FROM games
                   WHERE disc_serial='SLUS-12345' AND executable_crc='AB12CD34'
                     AND region='NTSC-U' AND revision='1.00'"""
            ).fetchone()["id"]

            count, preview = catalog.portable_manifest_scope_preview(
                game_ids=(release_id,), folders=("World/Trees",),
            )

            self.assertEqual(count, 1)
            self.assertEqual([row["id"] for row in preview], ["scope-selected"])
            self.assertNotIn(r"C:\Users\private", preview[0]["description"])
            self.assertEqual(
                catalog.portable_manifest_scope_preview(
                    texture_ids=("scope-selected", "scope-other-folder"),
                )[0],
                2,
            )
            identity_count, identity_preview = catalog.portable_manifest_scope_preview(
                game_identities=(("serial", "SLUS-12345"),),
                limit=20,
            )
            self.assertEqual(identity_count, 3)
            self.assertEqual(len(identity_preview), 3)
            self.assertGreaterEqual(
                catalog.portable_manifest_scope_preview()[0], 3,
            )

    def test_portable_manifest_entity_scope_previews_nested_associations_on_request(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="entity-parent-texture"),
                self.record(id="entity-child-texture", revision="2.00"),
                self.record(id="entity-unrelated-texture", revision="3.00"),
            ])
            parent = catalog.create_entity("Scope building", "Building")
            child = catalog.create_entity("Scope room", "Room")
            catalog.add_entity_relationship(child, parent, "part of")
            catalog.associate_texture("entity-parent-texture", parent)
            catalog.associate_texture("entity-child-texture", child)

            direct_count, direct = catalog.portable_manifest_scope_preview(
                entity_ids=(parent,),
            )
            nested_count, nested = catalog.portable_manifest_scope_preview(
                entity_ids=(parent,), include_nested_entities=True,
            )

            self.assertEqual(
                {row["id"] for row in direct}, {"entity-parent-texture"},
            )
            self.assertEqual(direct_count, 1)
            self.assertEqual(
                {row["id"] for row in nested},
                {"entity-parent-texture", "entity-child-texture"},
            )
            self.assertEqual(nested_count, 2)

    def test_entity_manifest_export_is_scoped_and_metadata_only(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="selected-texture", path="/private/selected.png"),
                self.record(id="unrelated-texture", path="/private/unrelated.png"),
            ])
            selected = catalog.create_entity("Selected entity", "Character")
            unrelated = catalog.create_entity("Unrelated entity", "Character")
            catalog.associate_texture("selected-texture", selected)
            catalog.associate_texture("unrelated-texture", unrelated)
            destination = Path(self.temporary.name) / "entity.ps2tdb.json"

            count = catalog.export_manifest(destination, entity_ids=(selected,))

            manifest = json.loads(destination.read_text(encoding="utf-8"))
            self.assertEqual(count, 1)
            self.assertEqual(
                [record["id"] for record in manifest["textures"]],
                ["selected-texture"],
            )
            self.assertEqual(
                [entity["id"] for entity in manifest["entities"]],
                [selected],
            )
            self.assertNotIn("/private/selected.png", destination.read_text(encoding="utf-8"))
            self.assertNotIn("/private/unrelated.png", destination.read_text(encoding="utf-8"))
            self.assertEqual(manifest["source_catalog_id"], catalog._catalog_identity())

    def test_catalog_generated_v1_matching_hashes_preserve_manager_metadata(self):
        exported = Path(self.temporary.name) / "manager-compatible.json"
        recipient_path = Path(self.temporary.name) / "manager-recipient.sqlite"
        private_source = Path(self.temporary.name) / "private-manager-source.png"
        private_source.write_bytes(b"PRIVATE TEXTURE BYTES")
        matching_hash = "f" * 64
        records = [
            self.record(
                id="manager-target-a", revision="1.00", region="NTSC-U",
                file_name="target-a.png", pcsx2_identifier="target-a",
                file_sha256=matching_hash, path=str(private_source),
            ),
            self.record(
                id="manager-target-b", revision="2.00", region="NTSC-U",
                file_name="target-b.png", pcsx2_identifier="target-b",
                file_sha256=matching_hash, path=str(private_source),
            ),
            self.record(
                id="manager-pal-target", revision="1.00", region="PAL",
                file_name="pal-target.png", pcsx2_identifier="target-a",
                file_sha256=matching_hash, path=str(private_source),
            ),
        ]

        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records(records)
            category = catalog.add_category("Manager vegetation")
            catalog.set_texture_category("manager-target-a", category)
            entity = catalog.create_entity(
                "Manager wall", "Building",
                game_identity=("serial", "SLUS-12345"),
            )
            catalog.assign_entity_category(entity, category)
            catalog.associate_texture(
                "manager-target-a", entity, role="Bark",
                usage_context="Exterior wall", confirmation_status="confirmed",
            )
            catalog.export_manifest(exported)

        payload = json.loads(exported.read_text(encoding="utf-8"))
        payload["future_manager_extension"] = {"ignored": "by this consumer"}
        for texture in payload["textures"]:
            texture["future_optional_field"] = {"value": "unknown"}
        exported.write_text(json.dumps(payload), encoding="utf-8")
        text = exported.read_text(encoding="utf-8")
        self.assertNotIn(str(private_source), text)
        self.assertNotIn("PRIVATE TEXTURE BYTES", text)
        self.assertNotIn("local_path", text)
        self.assertNotIn('"path"', text)

        with SQLiteCatalog(recipient_path) as recipient:
            self.assertEqual(recipient.import_manifest(exported), 3)
            self.assertEqual(recipient.import_manifest(exported), 0)
            identity_releases = {
                (
                    item["game_serial"], item["revision"], item["region"],
                    item["pcsx2_identifier"],
                )
                for item in recipient.search(limit=10)
            }
            self.assertEqual(identity_releases, {
                ("SLUS-12345", "1.00", "NTSC-U", "target-a"),
                ("SLUS-12345", "2.00", "NTSC-U", "target-b"),
                ("SLUS-12345", "1.00", "PAL", "target-a"),
            })
            self.assertEqual(
                {item["file_sha256"] for item in recipient.search(limit=10)},
                {matching_hash},
            )
            self.assertEqual(recipient.get_texture("manager-target-a")["path"], "")
            categories = recipient.connection.execute(
                """SELECT c.name FROM texture_categories tc
                   JOIN categories c ON c.id=tc.category_id
                   WHERE tc.texture_id='manager-target-a'"""
            ).fetchall()
            self.assertEqual({item["name"] for item in categories}, {"Manager vegetation"})
            associations = recipient.texture_entities("manager-target-a")
            self.assertEqual(len(associations), 1)
            self.assertEqual(associations[0]["role"], "Bark")
            self.assertEqual(associations[0]["usage_context"], "Exterior wall")
            self.assertEqual(associations[0]["confirmation_status"], "confirmed")

    def test_manifest_late_malformed_metadata_rolls_back_all_changes(self):
        manifest = Path(self.temporary.name) / "malformed-manager-metadata.json"
        manifest.write_text(json.dumps({
            "manifest_version": 1,
            "folders": ["Must not persist"],
            "textures": [self.record(id="valid-before-malformed", related=[])],
            "contributors": [{"id": "curator", "display_name": "Manager Curator"}],
            "categories": [{"name": "Missing required category id"}],
        }), encoding="utf-8")

        with SQLiteCatalog(self.path) as catalog:
            identity = catalog._catalog_identity()
            with self.assertRaisesRegex(ValueError, "Malformed category"):
                catalog.import_manifest(manifest)
            self.assertEqual(catalog.table_count("textures"), 0)
            self.assertEqual(catalog.folders(), [])
            self.assertEqual(
                catalog.connection.execute(
                    "SELECT COUNT(*) FROM categories WHERE name='Missing required category id'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                catalog.connection.execute(
                    "SELECT COUNT(*) FROM contributors WHERE id='curator'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(catalog._catalog_identity(), identity)

    def test_manifest_release_id_scope_keeps_regions_and_replacement_targets_distinct(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(
                    id="selected-target-a", revision="1.00",
                    pcsx2_identifier="target-a", path="/private/a.png",
                ),
                self.record(
                    id="selected-target-b", revision="1.00",
                    pcsx2_identifier="target-b", path="/private/b.png",
                ),
                self.record(
                    id="other-revision", revision="2.00",
                    pcsx2_identifier="target-a", path="/private/revision.png",
                ),
                self.record(
                    id="other-region", region="PAL", pcsx2_identifier="target-a",
                    path="/private/region.png",
                ),
            ])
            release_id = catalog.connection.execute(
                """SELECT id FROM games
                   WHERE disc_serial='SLUS-12345' AND executable_crc='AB12CD34'
                     AND region='NTSC-U' AND revision='1.00'"""
            ).fetchone()["id"]
            destination = Path(self.temporary.name) / "release.json"

            count = catalog.export_manifest(destination, game_ids=(release_id,))

            payload = json.loads(destination.read_text(encoding="utf-8"))
            self.assertEqual(count, 2)
            self.assertEqual(
                {record["id"] for record in payload["textures"]},
                {"selected-target-a", "selected-target-b"},
            )
            self.assertEqual(
                {record["pcsx2_identifier"] for record in payload["textures"]},
                {"target-a", "target-b"},
            )
            text = destination.read_text(encoding="utf-8")
            self.assertNotIn("/private/", text)

    def test_manifest_release_and_folder_scopes_intersect(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="selected-folder-release", revision="1.00",
                            folder="World/Trees/Forest"),
                self.record(id="wrong-folder", revision="1.00",
                            folder="World/Buildings"),
                self.record(id="wrong-release", revision="2.00",
                            folder="World/Trees/Forest"),
            ])
            release_id = catalog.connection.execute(
                """SELECT id FROM games
                   WHERE disc_serial='SLUS-12345' AND revision='1.00'"""
            ).fetchone()["id"]
            destination = Path(self.temporary.name) / "release-folder.json"

            self.assertEqual(
                catalog.export_manifest(
                    destination, game_ids=(release_id,), folders=("World/Trees",),
                ),
                1,
            )
            payload = json.loads(destination.read_text(encoding="utf-8"))
            self.assertEqual(
                [item["id"] for item in payload["textures"]],
                ["selected-folder-release"],
            )

    def test_manifest_round_trip_preserves_lod_family_attribution_and_context(self):
        exported = Path(self.temporary.name) / "lod-family.json"
        destination_path = Path(self.temporary.name) / "recipient.sqlite"
        records = [
            self.record(
                id=f"lod-{context}", pcsx2_identifier=f"target-{context}",
                description=f"{context} wall", tags=["wall", context],
                path=f"/private/{context}.png",
            )
            for context in ("interior", "exterior")
        ]
        with SQLiteCatalog(self.path) as source:
            source.import_records(records)
            game_id = source.connection.execute(
                "SELECT id FROM games WHERE disc_serial='SLUS-12345'"
            ).fetchone()["id"]
            family = source.create_entity(
                "Wall LOD family", "LOD family", game_id=game_id,
                confirmation_status="confirmed",
                metadata={"lod_release_game_id": game_id},
            )
            for context in ("interior", "exterior"):
                source.associate_texture(
                    f"lod-{context}", family, role="LOD member",
                    usage_context=context, confirmation_status="confirmed",
                )
            source.register_contributor("curator", "Local Curator")
            source.record_revision(
                "lod-interior", {"description": "Reviewed family member"},
                contributor_id="curator", moderation_status="accepted",
            )
            source.export_manifest(exported)

        with SQLiteCatalog(destination_path) as recipient:
            self.assertEqual(recipient.import_manifest(exported), 2)
            imported_family = recipient.get_entity(family)
            self.assertEqual(imported_family["entity_type"], "LOD family")
            self.assertEqual(imported_family["confirmation_status"], "confirmed")
            self.assertEqual(
                {item["usage_context"] for texture_id in ("lod-interior", "lod-exterior")
                 for item in recipient.texture_entities(texture_id)
                 if item["entity_id"] == family},
                {"interior", "exterior"},
            )
            self.assertEqual(recipient.revision_history("lod-interior")[0]["contributor_id"],
                             "curator")
            self.assertEqual(recipient.import_manifest(exported), 0)
        self.assertNotIn("/private/", exported.read_text(encoding="utf-8"))

    def test_example_manifest_v1_is_importable_and_path_redacted(self):
        example = Path(__file__).parent / "examples" / "portable-manifest-v1.json"
        payload = json.loads(example.read_text(encoding="utf-8"))
        with SQLiteCatalog(self.path) as catalog:
            self.assertEqual(catalog.import_manifest(example), 2)
            self.assertEqual(catalog.import_manifest(example), 0)
            textures = catalog.search(limit=10)
            self.assertEqual(
                {item["pcsx2_identifier"] for item in textures},
                {"F00D0001", "F00D0002"},
            )
            self.assertEqual(
                {item["description"] for item in textures},
                {"House exterior wall texture", "House interior wall texture"},
            )
            self.assertEqual(
                {(item["game_serial"], item["revision"], item["region"])
                 for item in textures},
                {("SLUS-12345", "1.00", "NTSC-U")},
            )
            self.assertEqual(payload["manifest_version"], 1)
            self.assertEqual(len(payload["textures"]), 2)
            self.assertEqual(payload["textures"][0]["width"], 256)
            self.assertTrue(payload["textures"][0]["transparency"]["has_transparency"])
        self.assertNotIn("local_path", payload["textures"][0])
        self.assertNotIn("/private/", example.read_text(encoding="utf-8"))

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

    def test_scoped_export_can_select_one_exact_release(self):
        destination = Path(self.temporary.name) / "one-release.ps2tdb"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="release-one", game_serial="SLUS-12345", revision="1.00"),
                self.record(
                    id="release-two", game_serial="SLUS-12345", revision="1.01",
                    executable_crc="CD34EF56", pcsx2_identifier="target-two",
                ),
                self.record(
                    id="another-game", game_serial="SLES-54321", revision="1.00",
                    pcsx2_identifier="target-three",
                ),
            ])
            release_id = catalog.connection.execute(
                "SELECT game_id FROM textures WHERE id='release-one'"
            ).fetchone()["game_id"]
            other_release_id = catalog.connection.execute(
                "SELECT game_id FROM textures WHERE id='release-two'"
            ).fetchone()["game_id"]
            self.assertNotEqual(release_id, other_release_id)
            self.assertEqual(catalog.export_subset(destination, game_ids=[release_id]), 1)
        with SQLiteCatalog(destination) as exported:
            self.assertEqual(exported.table_count("textures"), 1)
            self.assertIsNotNone(exported.get_texture("release-one"))
            self.assertIsNone(exported.get_texture("release-two"))
            self.assertIsNone(exported.get_texture("another-game"))

    def test_collection_search_can_remain_scoped_to_one_release(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(
                    id="scoped-a", game_serial="SLUS-12345", folder="Characters",
                    tags=["hero"],
                ),
                self.record(
                    id="scoped-b", game_serial="SLES-54321", folder="Stages",
                    tags=["level"],
                ),
            ])
            game_id = catalog.connection.execute(
                "SELECT game_id FROM textures WHERE id='scoped-a'"
            ).fetchone()["game_id"]
            choices, total = catalog.search_collections(game_id=game_id)
            self.assertEqual(total, len(choices))
            self.assertIn("Characters", {item["label"] for item in choices})
            self.assertNotIn("Stages", {item["label"] for item in choices})
            self.assertIn("hero", {item["label"] for item in choices})
            self.assertNotIn("level", {item["label"] for item in choices})

    def test_manifest_export_uses_one_read_snapshot_and_streams_progress(self):
        destination = Path(self.temporary.name) / "snapshot.ps2tdb.json"
        progress = []
        writer_ran = False
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="snapshot-original")])

            def write_during_export(update):
                nonlocal writer_ran
                progress.append(update)
                if update["phase"] == "textures" and not writer_ran:
                    writer_ran = True
                    with SQLiteCatalog(self.path) as concurrent:
                        concurrent.import_records([
                            self.record(
                                id="snapshot-concurrent",
                                game="Concurrent Game",
                                game_serial="SLUS-99999",
                                file_name="concurrent.png",
                                pcsx2_identifier="concurrent",
                                path="",
                            )
                        ])

            self.assertEqual(
                catalog.export_manifest(destination, progress_callback=write_during_export),
                1,
            )

        manifest = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["id"] for item in manifest["textures"]],
            ["snapshot-original"],
        )
        self.assertTrue(any(item["phase"] == "textures" for item in progress))
        self.assertTrue(any(item["phase"] == "folders" for item in progress))

    def test_manifest_export_cancellation_preserves_destination_and_cleans_temporary(self):
        destination = Path(self.temporary.name) / "cancelled.ps2tdb.json"
        destination.write_text("previous export", encoding="utf-8")
        cancel = threading.Event()
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="cancel-me")])

            def cancel_after_texture(update):
                if update["phase"] == "textures":
                    cancel.set()

            with self.assertRaisesRegex(InterruptedError, "canceled"):
                catalog.export_manifest(
                    destination,
                    progress_callback=cancel_after_texture,
                    cancel_event=cancel,
                )

        self.assertEqual(destination.read_text(encoding="utf-8"), "previous export")
        self.assertEqual(
            sorted(path.name for path in Path(self.temporary.name).iterdir()),
            ["cancelled.ps2tdb.json", "catalog.sqlite"],
        )

    def test_scoped_manifest_cancellation_cleans_staging_and_preserves_destination(self):
        destination = Path(self.temporary.name) / "scoped-cancel.ps2tdb.json"
        destination.write_text("previous export", encoding="utf-8")
        cancel = threading.Event()
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="scoped-cancel")])

            def cancel_after_filter(update):
                if update["phase"] == "filter":
                    cancel.set()

            with self.assertRaisesRegex(InterruptedError, "canceled"):
                catalog.export_manifest(
                    destination,
                    texture_ids=("scoped-cancel",),
                    progress_callback=cancel_after_filter,
                    cancel_event=cancel,
                )

        self.assertEqual(destination.read_text(encoding="utf-8"), "previous export")
        self.assertEqual(
            sorted(path.name for path in Path(self.temporary.name).iterdir()),
            ["catalog.sqlite", "scoped-cancel.ps2tdb.json"],
        )

    def test_scoped_manifest_export_uses_one_snapshot_during_copy(self):
        destination = Path(self.temporary.name) / "scoped-snapshot.ps2tdb.json"
        writer_ran = False
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="scoped-snapshot-original")])

            def write_during_copy(update):
                nonlocal writer_ran
                if update["phase"] == "snapshot" and not writer_ran:
                    writer_ran = True
                    with SQLiteCatalog(self.path) as concurrent:
                        concurrent.import_records([
                            self.record(
                                id="scoped-snapshot-concurrent",
                                game="Concurrent Game",
                                game_serial="SLUS-99999",
                                file_name="concurrent.png",
                                pcsx2_identifier="concurrent",
                                path="",
                            )
                        ])

            self.assertEqual(
                catalog.export_manifest(
                    destination,
                    texture_ids=("scoped-snapshot-original",),
                    progress_callback=write_during_copy,
                ),
                1,
            )

        manifest = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["id"] for item in manifest["textures"]],
            ["scoped-snapshot-original"],
        )

    def test_scoped_export_keeps_only_associated_entities_and_ancestors(self):
        sqlite_export = Path(self.temporary.name) / "scoped.sqlite"
        manifest = Path(self.temporary.name) / "scoped.json"
        secret = "OUTOFSCOPEMARKERQZX"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="selected"),
                self.record(id="omitted", file_name="other.png",
                            pcsx2_identifier="different", description=secret),
            ])
            parent = catalog.create_entity("Parent", "Location")
            grandparent = catalog.create_entity("Grandparent", "Location")
            selected = catalog.create_entity("Selected", "Object")
            sibling = catalog.create_entity(secret, "Private type")
            unrelated_child = catalog.create_entity("Other child", "Object")
            catalog.add_entity_relationship(selected, parent, "part of")
            catalog.add_entity_relationship(parent, grandparent, "located within")
            catalog.add_entity_relationship(selected, sibling, "related to")
            catalog.add_entity_relationship(unrelated_child, parent, "part of")
            catalog.associate_texture("selected", selected, role="Selected role")
            catalog.associate_texture("omitted", sibling, role="Private role")
            used_parent = catalog.add_category("Used parent")
            used_child = catalog.add_category("Used child", used_parent)
            catalog.assign_entity_category(selected, used_child)
            private_category = catalog.add_category("Private category")
            catalog.assign_entity_category(sibling, private_category)
            catalog.export_subset(sqlite_export, texture_ids=["selected"])
            catalog.export_manifest(manifest, texture_ids=["selected"])
            self.assertIsNotNone(catalog.get_entity(sibling))
            self.assertIsNotNone(catalog.get_texture("omitted"))
        with SQLiteCatalog(sqlite_export) as exported:
            self.assertEqual({row["id"] for row in exported.connection.execute(
                "SELECT id FROM entities"
            )}, {selected, parent, grandparent})
            self.assertEqual({row["id"] for row in exported.connection.execute(
                "SELECT id FROM categories WHERE is_custom=1"
            )}, {used_parent, used_child})
            self.assertEqual([row["name"] for row in exported.connection.execute(
                "SELECT name FROM texture_roles WHERE is_custom=1"
            )], ["Selected role"])
            self.assertFalse(exported.connection.execute(
                "SELECT 1 FROM entity_types WHERE name='Private type'"
            ).fetchone())
            if exported.fts5_available:
                self.assertFalse(exported.connection.execute(
                    "SELECT 1 FROM texture_search WHERE texture_id='omitted'"
                ).fetchone())
        self.assertNotIn(secret.encode(), sqlite_export.read_bytes())
        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual({row["id"] for row in data["entities"]},
                         {selected, parent, grandparent})
        self.assertNotIn(secret, manifest.read_text(encoding="utf-8"))

    def test_scoped_export_rejects_source_path_and_filesystem_aliases(self):
        hardlink = Path(self.temporary.name) / "hardlink.sqlite"
        symlink = Path(self.temporary.name) / "symlink.sqlite"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="selected"),
                self.record(id="unselected", file_name="other.png",
                            pcsx2_identifier="different"),
            ])
            aliases = [self.path]
            try:
                os.link(self.path, hardlink)
            except OSError:
                pass
            else:
                aliases.append(hardlink)
            try:
                symlink.symlink_to(self.path)
            except OSError:
                pass
            else:
                aliases.append(symlink)
            with patch.object(catalog, "backup_to") as backup:
                for destination in aliases:
                    with self.subTest(destination=destination):
                        with self.assertRaisesRegex(ValueError, "separate SQLite"):
                            catalog.export_subset(destination, texture_ids=["selected"])
                backup.assert_not_called()
            self.assertEqual(catalog.table_count("textures"), 2)
        with SQLiteCatalog(self.path) as reopened:
            self.assertEqual(reopened.table_count("textures"), 2)
            self.assertIsNotNone(reopened.get_texture("unselected"))

    def test_scoped_export_protects_source_after_working_directory_changes(self):
        previous = os.getcwd()
        try:
            os.chdir(self.path.parent)
            relative = os.path.relpath(self.path, start=self.path.parent)
            with SQLiteCatalog(relative) as catalog:
                catalog.import_records([self.record(id="selected")])
                os.chdir(previous)
                with patch.object(catalog, "backup_to") as backup:
                    with self.assertRaisesRegex(ValueError, "separate SQLite"):
                        catalog.export_subset(self.path, texture_ids=["selected"])
                    backup.assert_not_called()
        finally:
            os.chdir(previous)

    def test_manifest_export_rejects_source_path_and_filesystem_aliases(self):
        hardlink = Path(self.temporary.name) / "manifest-hardlink.json"
        symlink = Path(self.temporary.name) / "manifest-symlink.json"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="selected"),
                self.record(id="unselected", file_name="other.png",
                            pcsx2_identifier="different"),
            ])
            aliases = [self.path]
            try:
                os.link(self.path, hardlink)
            except OSError:
                pass
            else:
                aliases.append(hardlink)
            try:
                symlink.symlink_to(self.path)
            except OSError:
                pass
            else:
                aliases.append(symlink)
            with patch.object(catalog, "export_subset") as scoped_export, \
                    patch("database.tempfile.NamedTemporaryFile") as temporary_file:
                for destination in aliases:
                    for options in ({}, {"texture_ids": ["selected"]}):
                        with self.subTest(destination=destination, options=options):
                            with self.assertRaisesRegex(ValueError, "separate SQLite"):
                                catalog.export_manifest(destination, **options)
                scoped_export.assert_not_called()
                temporary_file.assert_not_called()
            self.assertEqual(catalog.table_count("textures"), 2)
        with SQLiteCatalog(self.path) as reopened:
            self.assertEqual(reopened.table_count("textures"), 2)
            self.assertIsNotNone(reopened.get_texture("unselected"))

    def test_legacy_and_report_exports_reject_source_and_filesystem_aliases(self):
        hardlink = Path(self.temporary.name) / "legacy-hardlink.json"
        symlink = Path(self.temporary.name) / "report-symlink.txt"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="selected")])
            aliases = [self.path]
            try:
                os.link(self.path, hardlink)
            except OSError:
                pass
            else:
                aliases.append(hardlink)
            try:
                symlink.symlink_to(self.path)
            except OSError:
                pass
            else:
                aliases.append(symlink)
            with patch("database.tempfile.NamedTemporaryFile") as temporary_file:
                for destination in aliases:
                    for export in (catalog.export_legacy, catalog.write_readable_report):
                        with self.subTest(destination=destination, export=export.__name__):
                            with self.assertRaisesRegex(ValueError, "separate SQLite"):
                                export(destination)
                temporary_file.assert_not_called()
            legacy = Path(self.temporary.name) / "ordinary.json"
            report = Path(self.temporary.name) / "ordinary.txt"
            self.assertEqual(catalog.export_legacy(legacy), 1)
            self.assertEqual(catalog.write_readable_report(report), 1)
            self.assertEqual(json.loads(legacy.read_text(encoding="utf-8"))["textures"][0]["id"],
                             "selected")
            self.assertIn("Example Game", report.read_text(encoding="utf-8"))
        with SQLiteCatalog(self.path) as reopened:
            self.assertIsNotNone(reopened.get_texture("selected"))

    def test_scoped_export_uses_private_staging_and_cleans_up_on_failure(self):
        destination = Path(self.temporary.name) / "private-subset.sqlite"
        destination.write_bytes(b"existing destination")
        observed_directories = []
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="selected"),
                self.record(id="unselected", file_name="other.png",
                            pcsx2_identifier="different", description="private staged data"),
            ])
            populate = catalog._populate_scoped_export

            def failing_population(filename, **kwargs):
                staged = Path(filename)
                observed_directories.append(staged.parent)
                self.assertNotEqual(staged.parent.parent, destination.parent)
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(staged.parent.stat().st_mode), 0o700)
                populate(staged, **kwargs)
                self.assertTrue(staged.exists())
                raise RuntimeError("interrupted scoped export")

            with patch.object(
                catalog, "backup_to", side_effect=AssertionError("full backup used")
            ), patch.object(
                catalog, "_populate_scoped_export", side_effect=failing_population
            ):
                with self.assertRaisesRegex(RuntimeError, "interrupted scoped export"):
                    catalog.export_subset(destination, texture_ids=["selected"])
            self.assertEqual(destination.read_bytes(), b"existing destination")
            self.assertEqual(catalog.table_count("textures"), 2)
            self.assertEqual(len(observed_directories), 1)
            self.assertFalse(observed_directories[0].exists())

            def successful_population(filename, **kwargs):
                staged = Path(filename)
                observed_directories.append(staged.parent)
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(staged.parent.stat().st_mode), 0o700)
                populate(staged, **kwargs)

            failed_publications = []

            def failing_replace(source, target):
                failed_publications.append(Path(source))
                raise OSError("publication failed")

            with patch.object(catalog, "backup_to", side_effect=AssertionError("full backup used")), \
                    patch.object(catalog, "_populate_scoped_export",
                                 side_effect=successful_population), \
                    patch("database.os.replace", side_effect=failing_replace):
                with self.assertRaisesRegex(OSError, "publication failed"):
                    catalog.export_subset(destination, texture_ids=["selected"])
            self.assertEqual(destination.read_bytes(), b"existing destination")
            self.assertFalse(observed_directories[-1].exists())
            self.assertEqual(len(failed_publications), 1)
            self.assertFalse(failed_publications[0].exists())

            replace = os.replace
            published = []

            def checked_replace(source, target):
                staged = Path(source)
                self.assertEqual(staged.parent.resolve(), destination.parent.resolve())
                self.assertNotIn(b"private staged data", staged.read_bytes())
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(staged.stat().st_mode), 0o600)
                published.append(staged)
                replace(source, target)

            with patch.object(catalog, "backup_to", side_effect=AssertionError("full backup used")), \
                    patch.object(catalog, "_populate_scoped_export",
                                 side_effect=successful_population), \
                    patch("database.os.replace", side_effect=checked_replace):
                self.assertEqual(catalog.export_subset(destination, texture_ids=["selected"]), 1)
            self.assertFalse(observed_directories[-1].exists())
            self.assertEqual(len(published), 1)
            self.assertFalse(published[0].exists())
        with SQLiteCatalog(destination) as exported:
            self.assertEqual(exported.table_count("textures"), 1)
            self.assertIsNotNone(exported.get_texture("selected"))
            self.assertIsNone(exported.get_texture("unselected"))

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

    def test_variant_navigation_pages_only_explicit_base_and_sibling_links(self):
        records = [
            self.record(id="base", pcsx2_identifier="base-target"),
            self.record(
                id="variant-a", file_name="variant-a.png",
                pcsx2_identifier="variant-target-a", variant_of="base",
                region="PAL",
            ),
            self.record(
                id="variant-b", file_name="variant-b.png",
                pcsx2_identifier="variant-target-b", variant_of="base",
                region="NTSC-J",
            ),
            self.record(
                id="variant-c", file_name="variant-c.png",
                pcsx2_identifier="variant-target-c", variant_of="variant-a",
                region="NTSC-K",
            ),
            self.record(
                id="unrelated-same-image.png", file_name="unrelated.png",
                pcsx2_identifier="unrelated-target", file_sha256="a" * 64,
            ),
        ]
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records(records)
            first_page, total = catalog.texture_variant_page(
                "variant-a", limit=1,
            )
            second_page, second_total = catalog.texture_variant_page(
                "variant-a", limit=1, offset=1,
            )
            third_page, third_total = catalog.texture_variant_page(
                "variant-a", limit=1, offset=2,
            )

            self.assertEqual(total, 3)
            self.assertEqual(second_total, 3)
            self.assertEqual(third_total, 3)
            self.assertEqual(
                {
                    first_page[0]["id"], second_page[0]["id"],
                    third_page[0]["id"],
                },
                {"base", "variant-b", "variant-c"},
            )
            family_page, family_total = catalog.texture_variant_page(
                "base", limit=50,
            )
            self.assertEqual(family_total, 3)
            self.assertEqual(
                {
                    (item["id"], item["pcsx2_identifier"], item["region"])
                    for item in family_page
                },
                {
                    ("variant-a", "variant-target-a", "PAL"),
                    ("variant-b", "variant-target-b", "NTSC-J"),
                    ("variant-c", "variant-target-c", "NTSC-K"),
                },
            )
            with self.assertRaisesRegex(ValueError, "Variant pages"):
                catalog.texture_variant_page("base", limit=201)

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

    def test_universal_search_covers_release_entities_roles_identifiers_and_hashes(self):
        first_record = self.record(
            id="spyro-roof", game="Spyro: Example Release",
            game_serial="SLUS-12345", region="NTSC-U", revision="1.00",
            file_name="replacement-roof-001.png",
            pcsx2_identifier="replacement-roof-001",
            description="Stone roof texture", decoded_pixel_hash="f" * 64,
            file_sha256="1" * 64, path="",
        )
        second_record = self.record(
            id="other-roof", game="Different Example",
            game_serial="SLES-54321", region="PAL", revision="2.00",
            file_name="other-stone.png", pcsx2_identifier="other-stone-target",
            decoded_pixel_hash="f" * 64, file_sha256="2" * 64,
            description="Portable metadata for a windmill", folder="", path="",
        )
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([first_record, second_record])
            spyro_game_id = catalog.connection.execute(
                "SELECT id FROM games WHERE disc_serial='SLUS-12345'"
            ).fetchone()["id"]
            other_game_id = catalog.connection.execute(
                "SELECT id FROM games WHERE disc_serial='SLES-54321'"
            ).fetchone()["id"]
            spyro = catalog.create_entity(
                "Spyro", "Character", aliases=("Purple Dragon",),
                game_identity=("serial", "SLUS-12345"),
            )
            tor_farm = catalog.create_entity(
                "Tor's Farm", "Location", game_identity=("serial", "SLUS-12345"),
            )
            house = catalog.create_entity(
                "Tor's House", "Building", game_identity=("serial", "SLUS-12345"),
            )
            other_spyro = catalog.create_entity(
                "Spyro", "Character", game_identity=("serial", "SLES-54321"),
            )
            catalog.add_entity_relationship(house, tor_farm, "part of")
            catalog.associate_texture(
                "spyro-roof", spyro, role="Roof", usage_context="Exterior",
            )
            category = catalog.add_category("Architecture")
            catalog.set_texture_category("spyro-roof", category)
            catalog.assign_entity_category(house, category)

            self.assertEqual(catalog.universal_search("Purple Dragon")["Entities"]["total"], 1)
            self.assertEqual(catalog.universal_search("Tor's House")["Entities"]["items"][0]["id"],
                             house)
            self.assertEqual(catalog.universal_search("Tor's Farm")["Entities"]["items"][0]["id"],
                             tor_farm)
            self.assertEqual(catalog.universal_search("Roof")["Textures"]["items"][0]["id"],
                             "spyro-roof")
            self.assertEqual(catalog.universal_search("Architecture")["Textures"]["total"], 1)
            self.assertIn(
                house,
                {row["id"] for row in catalog.universal_search("Architecture")["Entities"]["items"]},
            )
            self.assertEqual(
                catalog.universal_search("replacement-roof-001.png")["Textures"]["items"][0]["id"],
                "spyro-roof",
            )
            duplicate_hash = catalog.universal_search("f" * 64)["Textures"]
            self.assertEqual(
                {row["id"] for row in duplicate_hash["items"]},
                {"spyro-roof", "other-roof"},
            )
            self.assertEqual(
                catalog.universal_search(
                    "f" * 64, result_type="Textures", release_id=spyro_game_id
                )["Textures"]["items"][0]["id"],
                "spyro-roof",
            )
            self.assertEqual(
                catalog.universal_search(
                    "f" * 64, result_type="Textures", release_id=other_game_id
                )["Textures"]["items"][0]["id"],
                "other-roof",
            )
            self.assertEqual(
                catalog.universal_search("SLUS12345")["Games"]["items"][0]["id"],
                spyro_game_id,
            )
            identical_entity_names = catalog.universal_search(
                "Spyro", result_type="Entities"
            )["Entities"]["items"]
            self.assertEqual(
                {row["id"] for row in identical_entity_names if row["name"] == "Spyro"},
                {spyro, other_spyro},
            )
            spyro_game_serials = {
                row["games"][0]["disc_serial"]
                for row in identical_entity_names if row["name"] == "Spyro"
            }
            self.assertEqual(spyro_game_serials, {"SLUS-12345", "SLES-54321"})
            self.assertEqual(
                catalog.universal_search("windmill")["Textures"]["items"][0]["id"],
                "other-roof",
            )
            releases = catalog.game_release_choices(("serial", "SLUS-12345"))
            self.assertEqual([release["id"] for release in releases], [spyro_game_id])
            self.assertIn("NTSC-U", releases[0]["label"])
            release_rows, release_count = catalog.query_page(
                release_id=spyro_game_id, limit=10
            )
            self.assertEqual(release_count, 1)
            self.assertEqual(release_rows[0]["id"], "spyro-roof")
            unclassified_rows, unclassified_count = catalog.query_page(
                unclassified_only=True, limit=10
            )
            self.assertEqual(unclassified_count, 1)
            self.assertEqual(unclassified_rows[0]["id"], "other-roof")
            collections = catalog.collection_choices()
            self.assertEqual(
                {
                    row["label"]: row["texture_count"] for row in collections
                    if row["kind"] == "folder"
                },
                {"World/Trees": 1, "(Unfiled)": 1},
            )

    def test_game_library_page_filters_and_counts_releases_in_sql(self):
        records = [
            self.record(
                id=f"library-texture-{index:02}",
                game=f"Library Game {index:02}",
                game_serial=f"SLUS-{30000 + index}",
                description="Documented" if index == 29 else "",
                tags=[],
            )
            for index in range(30)
        ]
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records(records)
            page, total = catalog.game_library_page(limit=5, offset=25)
            self.assertEqual(total, 30)
            self.assertEqual(len(page), 5)
            self.assertEqual(page[0]["title"], "Library Game 25")
            self.assertEqual(page[0]["texture_count"], 1)
            self.assertEqual(page[0]["local_texture_count"], 0)

            documented, documented_total = catalog.game_library_page(
                documentation_filter="Fully documented",
            )
            self.assertEqual(documented_total, 1)
            self.assertEqual(documented[0]["title"], "Library Game 29")
            self.assertEqual(documented[0]["documented_count"], 1)

            favorites = [
                row["id"] for row in catalog.connection.execute(
                    """SELECT id FROM games
                       WHERE disc_serial IN ('SLUS-30000','SLUS-30029')"""
                )
            ]
            favorite_page, favorite_total = catalog.game_library_page(
                limit=2, favorite_ids=favorites,
            )
            self.assertEqual(favorite_total, 30)
            self.assertEqual(
                {row["disc_serial"] for row in favorite_page},
                {"SLUS-30000", "SLUS-30029"},
            )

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

    def test_query_page_matches_full_row_sort_for_all_orders_and_filters(self):
        records = [
            self.record(
                id=f"row-{i:02}", game=("Example Game" if i % 2 else "Another Game"),
                game_serial=("SLUS-12345" if i % 2 else "SLUS-54321"),
                file_name=f"{i % 4}.png", pcsx2_identifier=f"target-{i}",
                path="", folder=("World" if i % 3 else ""),
                width=(None if i % 4 == 0 else 64 * (i % 3 + 1)),
                height=(None if i % 4 == 0 else 64),
                alpha=(None if i % 3 == 0 else bool(i % 2)),
            )
            for i in range(24)
        ]
        columns = {
            "game": ("g.title COLLATE NOCASE",),
            "file": ("t.pcsx2_filename COLLATE NOCASE",),
            "folder": ("t.folder COLLATE NOCASE",),
            "file_status": ("catalog_file_available(t.local_path)",),
            "size": ("t.width", "t.height"),
            "alpha": ("t.alpha",),
        }
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records(records)
            for sort, expressions in columns.items():
                for descending in (False, True):
                    for folder in ("All folders", "World"):
                        with self.subTest(sort=sort, descending=descending, folder=folder):
                            nulls = " OR ".join(
                                f"{col} IS NULL" + (f" OR {col}=''" if "COLLATE" in col else "")
                                for col in expressions
                            )
                            direction = "DESC" if descending else "ASC"
                            order = ", ".join(f"{col} {direction}" for col in expressions)
                            where = "" if folder == "All folders" else "WHERE t.folder=?"
                            params = () if folder == "All folders" else (folder,)
                            expected = [row["id"] for row in catalog.connection.execute(
                                f"""SELECT t.id FROM textures t JOIN games g ON g.id=t.game_id
                                    {where} ORDER BY CASE WHEN {nulls} THEN 1 ELSE 0 END,
                                    {order},t.id ASC""", params,
                            )]
                            actual = []
                            for offset in range(0, len(expected) + 3, 3):
                                page, count = catalog.query_page(
                                    folder=folder, sort_column=sort, descending=descending,
                                    limit=3, offset=offset,
                                )
                                self.assertEqual(count, len(expected))
                                actual.extend(row["id"] for row in page)
                            self.assertEqual(actual, expected)

            catalog.update_texture_fields("row-01", {"folder": "Changed"})
            page, count = catalog.query_page(folder="Changed")
            self.assertEqual(count, 1)
            self.assertEqual([row["id"] for row in page], ["row-01"])

    def test_search_page_shared_results_match_legacy_query_and_update_indexes(self):
        records = [
            self.record(
                id=f"shared-{i:02}", game=("Example Game" if i % 2 else "Another Game"),
                game_serial=("SLUS-12345" if i % 2 else "SLUS-54321"),
                file_name=f"{i % 4}.png", pcsx2_identifier=f"target-{i}",
                path="", description="shared foliage" if i % 3 else "shared stone",
                folder="World" if i % 3 else "",
                width=None if i % 4 == 0 else 64 * (i % 3 + 1),
                height=None if i % 4 == 0 else 64,
                alpha=None if i % 3 == 0 else bool(i % 2),
            )
            for i in range(24)
        ]
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records(records)
            region = catalog.create_atlas_region(
                "shared-00", name="Canopy detail", description="canopy foliage",
                reference_width=256, reference_height=128,
                x=1, y=1, width=20, height=20,
            )
            fts_available = catalog.fts5_available
            for use_fts in (False, fts_available):
                catalog.fts5_available = use_fts
                for query in ("shared", "canopy foliage", "missingterm"):
                    for sort in ("game", "file", "folder", "file_status", "size", "alpha"):
                        for descending in (False, True):
                            for folder in ("All folders", "World"):
                                for offset in (0, 3, 100):
                                    options = dict(
                                        query=query, sort_column=sort, descending=descending,
                                        folder=folder, limit=3, offset=offset,
                                    )
                                    with self.subTest(fts=use_fts, **options):
                                        with patch.object(sqlite3, "sqlite_version_info", (3, 34, 0)):
                                            expected = catalog.query_page(**options)
                                        self.assertEqual(catalog.query_page(**options), expected)
            catalog.fts5_available = fts_available
            catalog.update_texture_fields("shared-01", {"description": "uniquelysearchable"})
            self.assertEqual(
                [row["id"] for row in catalog.query_page(query="uniquelysearchable")[0]],
                ["shared-01"],
            )
            catalog.update_atlas_region(region, description="newcanopy")
            self.assertEqual(catalog.query_page(query="canopy foliage")[1], 0)
            self.assertEqual(catalog.query_page(query="newcanopy")[1], 1)

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 35, 0), "SQLite materialized CTE unavailable")
    def test_search_page_evaluates_full_text_candidates_once(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(description="searchable texture")])
            statements = []
            catalog.connection.set_trace_callback(statements.append)
            try:
                page, total = catalog.query_page(query="searchable", offset=50)
            finally:
                catalog.connection.set_trace_callback(None)
            self.assertEqual(page, [])
            self.assertEqual(total, 1)
            queries = [sql for sql in statements if "WITH filtered AS MATERIALIZED" in sql]
            self.assertEqual(len(queries), 1)
            self.assertEqual(queries[0].count("WHERE texture_search MATCH"), int(catalog.fts5_available))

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
            self.assertNotIn("/home/player/texture.png", target.get_texture("source-a")["alpha_notes"])
            self.assertNotIn("C:\\Users\\player", target.get_texture("source-a")["alpha_notes"])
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

    def test_merge_accepts_explicit_safe_contributor_remapping(self):
        destination = Path(self.temporary.name) / "remapped-destination.sqlite"
        source = Path(self.temporary.name) / "remapped-source.sqlite"
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as incoming:
            target.register_contributor("curator", "Local Curator")
            generated = "curator:" + hashlib.sha256(
                "Community Curator".encode("utf-8")
            ).hexdigest()[:12]
            target.register_contributor(generated, "Existing unrelated contributor")
            incoming.import_records([self.record(id="incoming-texture")])
            incoming.register_contributor("curator", "Community Curator")
            incoming.record_revision(
                "incoming-texture", {"description": "Incoming attribution"}, "curator",
            )

            plans = target.plan_contributor_mappings(incoming)
            self.assertEqual(len(plans), 1)
            self.assertTrue(plans[0]["mapping_conflicts"])
            mapping = {"curator": "community-curator-2"}
            validated = target.plan_contributor_mappings(incoming, mapping)
            self.assertFalse(validated[0]["mapping_conflicts"])

            counts = target.merge_from(incoming, contributor_mappings=mapping)

            self.assertEqual(counts["added"], 1)
            self.assertEqual(
                target.revision_history("incoming-texture")[0]["contributor_id"],
                "community-curator-2",
            )
            self.assertEqual(
                target.connection.execute(
                    "SELECT display_name FROM contributors WHERE id=?",
                    ("curator",),
                ).fetchone()[0],
                "Local Curator",
            )
            self.assertEqual(
                target.connection.execute(
                    "SELECT display_name FROM contributors WHERE id=?",
                    ("community-curator-2",),
                ).fetchone()[0],
                "Community Curator",
            )

    def test_contributor_mapping_rejects_occupied_duplicate_and_malformed_ids(self):
        destination = Path(self.temporary.name) / "invalid-map-destination.sqlite"
        source = Path(self.temporary.name) / "invalid-map-source.sqlite"
        with SQLiteCatalog(destination) as target, SQLiteCatalog(source) as incoming:
            target.register_contributor("curator", "Local Curator")
            target.register_contributor("occupied", "Other Local Curator")
            generated = "curator:" + hashlib.sha256(
                "Community Curator".encode("utf-8")
            ).hexdigest()[:12]
            target.register_contributor(generated, "Existing unrelated contributor")
            incoming.register_contributor("curator", "Community Curator")
            incoming.register_contributor("second", "Second Community Curator")

            for mapping in (
                {"curator": "occupied"},
                {"curator": "same", "second": "same"},
            ):
                with self.subTest(mapping=mapping):
                    plans = target.plan_contributor_mappings(incoming, mapping)
                    self.assertTrue(any(plan["mapping_conflicts"] for plan in plans))
                    with self.assertRaisesRegex(ValueError, "collision"):
                        target.merge_from(incoming, contributor_mappings=mapping)
            for mapping in (
                {"curator": ""},
                {"curator": "x" * 513},
                {"missing": "new-id"},
            ):
                with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                    target.plan_contributor_mappings(incoming, mapping)
            self.assertEqual(
                target.connection.execute(
                    "SELECT COUNT(*) FROM contributors"
                ).fetchone()[0],
                3,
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

    def test_legacy_json_import_spools_records_and_keeps_idless_list_compatibility(self):
        first_record = self.record(id="first")
        second_record = self.record(file_name="generated-id.png")
        second_record.pop("id")
        legacy = Path(self.temporary.name) / "legacy-list.json"
        legacy.write_text(
            json.dumps([first_record, second_record]), encoding="utf-8",
        )
        with SQLiteCatalog(self.path) as catalog:
            with patch(
                "database.json.load",
                side_effect=AssertionError("legacy JSON must not be materialized"),
            ):
                self.assertEqual(catalog.import_legacy(legacy), 2)
            self.assertEqual(catalog.table_count("textures"), 2)
            self.assertTrue(catalog.get_texture("first"))
            self.assertEqual(
                catalog.search(query="generated-id.png", limit=2)[0]["file_name"],
                "generated-id.png",
            )

    def test_legacy_migration_verifies_backup_and_preserves_source(self):
        source = Path(self.temporary.name) / "legacy.json"
        source.write_text(json.dumps({"textures": [self.record()], "folders": ["Empty"]}),
                          encoding="utf-8")
        original = source.read_bytes()
        destination, backup, count = migrate_legacy_catalog(source)
        self.assertEqual(destination, source.with_suffix(".ps2tdb").resolve())
        self.assertEqual(backup, source.with_suffix(".json.bak").resolve())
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

    def test_manifest_import_rolls_back_streamed_records_on_late_conflict(self):
        manifest_path = Path(self.temporary.name) / "conflicting.json"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="existing", related=[])])
            manifest = {
                "manifest_version": 1,
                "folders": ["New folder"],
                "textures": [
                    self.record(id="new", file_name="new.png", related=[]),
                    self.record(id="existing", description="Conflicting", related=[]),
                ],
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(sqlite3.IntegrityError):
                catalog.import_manifest(manifest_path)
            self.assertIsNone(catalog.get_texture("new"))
            self.assertNotIn("New folder", catalog.folders())
            self.assertEqual(catalog.get_texture("existing")["description"], "A test tree texture")

    def test_manifest_ignores_foreign_local_file_state_and_keeps_attribution(self):
        manifest_path = Path(self.temporary.name) / "foreign.json"
        foreign_file = Path(self.temporary.name) / "foreign.png"
        foreign_file.write_bytes(b"not an imported texture")
        records = [
            self.record(
                id=f"foreign-{target}", revision="1.00",
                pcsx2_identifier=target, path=str(foreign_file),
                local_path=str(foreign_file), file_mtime_ns=1,
                file_ctime_ns=2, file_inode=3, related=[],
            )
            for target in ("target-a", "target-b")
        ]
        manifest = {
            "manifest_version": 1,
            "textures": records,
            "contributors": [{"id": "curator", "display_name": "Curator"}],
            "revisions": [{
                "texture_id": "foreign-target-a", "revision": 1,
                "contributor_id": "curator", "created_at": "2024-01-01",
                "payload": {"description": "Reviewed"}, "moderation_status": "accepted",
            }],
            "foreign_extension": {"ignored": True},
        }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        exported = Path(self.temporary.name) / "roundtrip.json"
        with SQLiteCatalog(self.path) as catalog:
            self.assertEqual(catalog.import_manifest(manifest_path), 2)
            self.assertEqual(catalog.import_manifest(manifest_path), 0)
            for record in records:
                imported = catalog.get_texture(record["id"])
                self.assertEqual(imported["path"], "")
                self.assertEqual(imported["revision"], "1.00")
                self.assertEqual(imported["pcsx2_identifier"], record["pcsx2_identifier"])
                self.assertEqual(catalog.file_versions(record["id"]), [])
            self.assertEqual(
                catalog.revision_history("foreign-target-a")[0]["contributor_id"], "curator"
            )
            catalog.export_manifest(exported)
            self.assertNotIn(str(foreign_file), exported.read_text(encoding="utf-8"))
            self.assertTrue(foreign_file.is_file())

    def test_manifest_foreign_file_state_does_not_replace_recipient_file(self):
        manifest_path = Path(self.temporary.name) / "existing.json"
        local_file = Path(self.temporary.name) / "recipient.png"
        local_file.write_bytes(b"recipient texture")
        original = self.record(path=str(local_file), related=[])
        incoming = {
            **original, "path": "/foreign/source.png", "local_path": "/foreign/other.png",
            "file_mtime_ns": 10, "file_ctime_ns": 20, "file_inode": 30,
        }
        manifest_path.write_text(json.dumps({
            "manifest_version": 1, "textures": [incoming],
        }), encoding="utf-8")
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([original])
            before = catalog.file_versions("texture-a")
            self.assertEqual(catalog.import_manifest(manifest_path), 0)
            self.assertEqual(catalog.get_texture("texture-a")["path"], str(local_file))
            self.assertEqual(catalog.file_versions("texture-a"), before)

            incoming.pop("file_name")
            incoming["original_filename"] = original["file_name"]
            manifest_path.write_text(json.dumps({
                "manifest_version": 1, "textures": [incoming],
            }), encoding="utf-8")
            self.assertEqual(catalog.import_manifest(manifest_path), 0)
            self.assertEqual(catalog.import_manifest(manifest_path), 0)
            self.assertEqual(catalog.get_texture("texture-a")["path"], str(local_file))

            incoming.pop("original_filename")
            manifest_path.write_text(json.dumps({
                "manifest_version": 1,
                "textures": [self.record(id="new", related=[]), incoming],
                "folders": ["Must not persist"],
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "filename"):
                catalog.import_manifest(manifest_path)
            self.assertIsNone(catalog.get_texture("new"))
            self.assertNotIn("Must not persist", catalog.folders())
            self.assertEqual(catalog.get_texture("texture-a")["path"], str(local_file))
            self.assertEqual(catalog.file_versions("texture-a"), before)

            incoming["file_name"] = original["file_name"]
            incoming["revision"] = "2.00"
            manifest_path.write_text(json.dumps({
                "manifest_version": 1, "textures": [
                    self.record(id="new", related=[]), incoming,
                ], "folders": ["Must not persist"],
            }), encoding="utf-8")
            with self.assertRaises(sqlite3.IntegrityError):
                catalog.import_manifest(manifest_path)
            self.assertIsNone(catalog.get_texture("new"))
            self.assertNotIn("Must not persist", catalog.folders())
            self.assertEqual(catalog.get_texture("texture-a")["path"], str(local_file))
            self.assertEqual(catalog.file_versions("texture-a"), before)

    def test_manifest_foreign_path_cannot_supply_missing_filename_and_rolls_back(self):
        manifest_path = Path(self.temporary.name) / "missing-name.json"
        manifest_path.write_text(json.dumps({
            "manifest_version": 1,
            "folders": ["Must not persist"],
            "textures": [
                self.record(id="valid", related=[]),
                self.record(id="invalid", file_name="", path="/foreign/texture.png",
                            local_path="/foreign/other.png", related=[]),
            ],
        }), encoding="utf-8")
        with SQLiteCatalog(self.path) as catalog:
            identity = catalog._catalog_identity()
            with self.assertRaisesRegex(ValueError, "filename"):
                catalog.import_manifest(manifest_path, source_identity_fallback=str(uuid.uuid4()))
            self.assertEqual(catalog.table_count("textures"), 0)
            self.assertEqual(catalog.folders(), [])
            self.assertEqual(catalog._catalog_identity(), identity)

    def test_manifest_import_streams_arrays_and_resolves_forward_references(self):
        manifest_path = Path(self.temporary.name) / "forward-references.json"
        first = self.record(id="first", related=[{
            "id": "later", "relation": "variant_of",
        }])
        later = self.record(id="later", file_name="later.png", related=[])
        manifest_path.write_text(
            json.dumps({
                "manifest_version": 1,
                "revisions": [],
                "textures": [first, later],
                "folders": ["World/Trees"],
            }),
            encoding="utf-8",
        )
        with SQLiteCatalog(self.path) as catalog, patch.object(
            json, "load", side_effect=AssertionError("full JSON load is forbidden")
        ) as load:
            self.assertEqual(catalog.import_manifest(manifest_path), 2)
            load.assert_not_called()
            self.assertEqual(catalog.table_count("texture_relationships"), 1)
            self.assertEqual(catalog.folders(), ["World/Trees"])

    def test_malformed_manifest_after_texture_array_leaves_catalog_unchanged(self):
        manifest_path = Path(self.temporary.name) / "malformed-after-textures.json"
        manifest_path.write_text(
            '{"manifest_version":1,"textures":['
            + json.dumps(self.record(id="must-not-import"))
            + '],"folders":["Must not persist"],"contributors":[}',
            encoding="utf-8",
        )
        with SQLiteCatalog(self.path) as catalog:
            identity = catalog._catalog_identity()
            with self.assertRaisesRegex(ValueError, "Malformed"):
                catalog.import_manifest(
                    manifest_path, source_identity_fallback=str(uuid.uuid4())
                )
            self.assertEqual(catalog.table_count("textures"), 0)
            self.assertNotIn("Must not persist", catalog.folders())
            self.assertEqual(catalog._catalog_identity(), identity)

    def test_streamed_manifest_rejects_non_json_whitespace_and_constants(self):
        manifest_path = Path(self.temporary.name) / "non-json.json"
        malformed = (
            '{\u00a0"manifest_version":1,"textures":[]}',
            '{"manifest_version":1,"textures":[],"extra":NaN}',
            '{"manifest_version":1,"textures":[],"extra":Infinity}',
        )
        with SQLiteCatalog(self.path) as catalog:
            for content in malformed:
                with self.subTest(content=content):
                    manifest_path.write_text(content, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        catalog.import_manifest(manifest_path)
            self.assertEqual(catalog.table_count("textures"), 0)

    def test_streamed_manifest_resolves_nested_categories_without_loading_array(self):
        manifest_path = Path(self.temporary.name) / "nested-categories.json"
        manifest_path.write_text(
            json.dumps({
                "manifest_version": 1,
                "textures": [],
                "categories": [
                    {"id": "child", "name": "Child", "parent_id": "parent"},
                    {"id": "parent", "name": "Parent", "parent_id": None},
                ],
            }),
            encoding="utf-8",
        )
        with SQLiteCatalog(self.path) as catalog:
            self.assertEqual(catalog.import_manifest(manifest_path), 0)
            self.assertEqual(
                catalog.connection.execute(
                    "SELECT parent_id FROM categories WHERE id='child'"
                ).fetchone()["parent_id"],
                "parent",
            )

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

    def test_bulk_search_updates_scan_fts_once_and_remain_undoable(self):
        with SQLiteCatalog(self.path) as catalog:
            if not catalog.fts5_available:
                self.skipTest("SQLite FTS5 is unavailable")
            catalog.import_records([
                self.record(id=f"batch-{index}", file_name=f"batch-{index}.png",
                            pcsx2_identifier=f"batch-target-{index}", related=[])
                for index in range(3)
            ])
            token = catalog.create_undo_capture(
                ("description",), texture_ids=("batch-0", "batch-1")
            )
            statements = []
            catalog.connection.set_trace_callback(statements.append)
            try:
                self.assertEqual(catalog.update_textures_fields(
                    catalog.undo_capture_texture_ids(token),
                    {"description": "uniquebatchsearch"},
                ), 2)
            finally:
                catalog.connection.set_trace_callback(None)
            deletes = [
                sql for sql in statements
                if sql.lstrip().upper().startswith("DELETE FROM TEXTURE_SEARCH ")
            ]
            self.assertEqual(len(deletes), 1)
            self.assertEqual(
                {row["id"] for row in catalog.search("uniquebatchsearch")},
                {"batch-0", "batch-1"},
            )
            self.assertEqual(catalog.finalize_undo_capture(token), 2)
            catalog.apply_undo_capture(token, undo=True)
            self.assertEqual(catalog.search("uniquebatchsearch"), [])
            catalog.apply_undo_capture(token, undo=False)
            self.assertEqual(len(catalog.search("uniquebatchsearch")), 2)
            self.assertEqual(len(catalog.revision_history("batch-0")), 1)

    def test_bulk_search_updates_rollback_if_cancelled_after_last_record(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="late-cancel", related=[])])

            class CancelAtCommit:
                checks = 0

                def is_set(self):
                    self.checks += 1
                    return self.checks > 1

            with self.assertRaises(InterruptedError):
                catalog.update_textures_fields(
                    ("late-cancel",), {"description": "uniquecancelsearch"},
                    cancel_event=CancelAtCommit(),
                )
            self.assertEqual(catalog.get_texture("late-cancel")["description"],
                             "A test tree texture")
            self.assertEqual(catalog.search("uniquecancelsearch"), [])
            self.assertEqual(catalog.revision_history("late-cancel"), [])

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

    def test_merge_encyclopedia_preserves_portable_data_and_is_idempotent(self):
        source_path = Path(self.temporary.name) / "encyclopedia-source.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            target.register_contributor("author", "Other author")
            source.register_contributor("author", "Source author")
            source.import_records([self.record(id="source-texture")])
            parent = source.create_entity("Forest", "Location", aliases=["Woodland"],
                                          game_identity=("serial", "SLUS-12345"),
                                          contributor_id="author")
            child = source.create_entity("Tree", "Landmark", contributor_id="author")
            category = source.add_category("Special trees", "builtin:environment.vegetation")
            source.assign_entity_category(child, category)
            source.set_texture_category("source-texture", category, contributor_id="author")
            source.add_entity_relationship(child, parent, "part of",
                                           metadata={"note": "/home/player/secret.png"})
            source.associate_texture("source-texture", child, role="Bark",
                                     contributor_id="author",
                                     metadata={"path": "/home/player/secret.png"})
            preview = target.compare(source)["encyclopedia"]
            self.assertEqual(preview["new_count"], 2)
            self.assertEqual(preview["source_metadata_counts"]["entity_relationships"], 1)
            target.merge_from(source)
            self.assertEqual(target.get_texture("source-texture")["path"], "")
            self.assertEqual(target.search_entities("Woodland")[1], 1)
            self.assertEqual(target.query_entity_textures(parent, include_nested=True)[1], 1)
            self.assertEqual(target.texture_entities("source-texture")[0]["role"], "Bark")
            mapped_author = target.get_entity(child)["contributor_id"]
            self.assertNotEqual(mapped_author, "author")
            self.assertEqual(target.connection.execute(
                "SELECT display_name FROM contributors WHERE id=?", (mapped_author,)
            ).fetchone()[0], "Source author")
            for table in ("entity_relationships", "texture_entity_associations", "entity_revisions"):
                for row in target.connection.execute(f"SELECT * FROM {table}"):
                    self.assertNotIn("/home/player/secret.png", str(tuple(row)))
            before = {table: target.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in (
                "entities", "entity_revisions", "entity_relationships", "entity_aliases",
                "entity_categories", "texture_categories", "texture_entity_associations",
            )}
            target.merge_from(source)
            self.assertEqual(before, {
                table: target.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in before
            })
            self.assertNotEqual(source.get_texture("source-texture")["path"], "")

    def test_merge_revision_history_uses_fixed_timestamps_and_is_idempotent(self):
        source_path = Path(self.temporary.name) / "fixed-timestamps-source.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            source.register_contributor("time-author", "Timestamp Curator")
            source.import_records([self.record(id="time-texture")])
            source.record_revision(
                "time-texture", {"note": "fixed texture revision"},
                contributor_id="time-author",
            )
            source.connection.execute(
                "UPDATE record_revisions SET created_at=? WHERE texture_id=?",
                ("2024-01-02T03:04:05Z", "time-texture"),
            )
            entity_id = source.create_entity(
                "Deterministic entity", "Object", contributor_id="time-author",
            )
            source.update_entity(entity_id, description="A later, fixed revision")
            source.connection.execute(
                "UPDATE entity_revisions SET created_at=? WHERE entity_id=? AND revision=1",
                ("2024-01-01T03:04:05Z", entity_id),
            )
            source.connection.execute(
                "UPDATE entity_revisions SET created_at=? WHERE entity_id=? AND revision=2",
                ("2024-01-03T03:04:05Z", entity_id),
            )
            source.connection.commit()

            target.merge_from(source)
            target_entity = target.search_entities("Deterministic entity")[0][0]
            texture_revisions = target.revision_history("time-texture")
            entity_revisions = [
                dict(row) for row in target.connection.execute(
                    """SELECT created_at FROM entity_revisions WHERE entity_id=?
                       ORDER BY revision""",
                    (target_entity["id"],),
                )
            ]
            self.assertEqual(
                [item["created_at"] for item in texture_revisions],
                ["2024-01-02T03:04:05Z"],
            )
            self.assertEqual(
                [item["created_at"] for item in entity_revisions],
                ["2024-01-01T03:04:05Z", "2024-01-03T03:04:05Z"],
            )
            counts_before = (
                len(texture_revisions), len(entity_revisions),
            )
            target.merge_from(source)
            entity_revisions_after = target.connection.execute(
                "SELECT COUNT(*) FROM entity_revisions WHERE entity_id=?",
                (target_entity["id"],),
            ).fetchone()[0]
            self.assertEqual(
                (
                    len(target.revision_history("time-texture")),
                    entity_revisions_after,
                ),
                counts_before,
            )

    def test_merge_remaps_identical_custom_vocabulary_and_all_references(self):
        source_path = Path(self.temporary.name) / "vocabulary-source.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            target.import_records([self.record(id="target")])
            source.import_records([self.record(id="source")])
            target_type = target.add_entity_type("Landmark", "A notable place")
            source_type = source.add_entity_type("Landmark", "A notable place")
            target_role = target.add_texture_role("Stone surface", "Visible stone")
            source_role = source.add_texture_role("Stone surface", "Visible stone")
            target_parent = target.add_category("Landscapes", description="Outdoor")
            source_parent = source.add_category("Landscapes", description="Outdoor")
            target_child = target.add_category("Rocks", target_parent, "Rock surfaces")
            source_child = source.add_category("Rocks", source_parent, "Rock surfaces")
            source_leaf = source.add_category("Pebbles", source_child, "Small rocks")
            self.assertNotEqual((target_type, target_role, target_parent, target_child),
                                (source_type, source_role, source_parent, source_child))
            existing = target.create_entity("Stone", "Landmark")
            incoming = source.create_entity("Stone", "Landmark")
            exact = source.create_entity("Pebble", "Landmark")
            row = list(source.connection.execute(
                "SELECT * FROM entities WHERE id=?", (exact,)
            ).fetchone())
            row[1] = target_type
            target.connection.execute("INSERT INTO entities VALUES(?,?,?,?,?,?,?,?)", row)
            target.connection.commit()
            source.assign_entity_category(incoming, source_child)
            source.set_texture_category("source", source_leaf)
            source.associate_texture("source", incoming, role="Stone surface")

            preview = target.compare(source)["encyclopedia"]
            self.assertEqual(preview["shared_count"], 1)
            self.assertEqual(preview["ambiguous"][0]["candidate_ids"], [existing])
            decisions = {incoming: {"action": "keep", "target_id": existing}}
            target.merge_from(source, entity_choices=decisions)
            self.assertEqual(target.get_entity(existing)["categories"][0]["id"], target_child)
            self.assertEqual(target.connection.execute(
                "SELECT parent_id FROM categories WHERE id=?", (source_leaf,)
            ).fetchone()[0], target_child)
            self.assertEqual(tuple(target.connection.execute(
                "SELECT texture_id,category_id FROM texture_categories"
            ).fetchone()), ("target", source_leaf))
            self.assertEqual(tuple(target.connection.execute(
                "SELECT texture_id,entity_id,role_id FROM texture_entity_associations"
            ).fetchone()), ("target", existing, target_role))
            self.assertIsNone(target.connection.execute(
                "SELECT id FROM entity_types WHERE id=?", (source_type,)
            ).fetchone())
            target.merge_from(source, entity_choices=decisions)
            self.assertEqual(target.connection.execute(
                "SELECT COUNT(*) FROM texture_entity_associations"
            ).fetchone()[0], 1)

    def test_merge_rejects_different_custom_vocabulary_definitions_atomically(self):
        for kind in ("entity_types", "texture_roles", "categories"):
            with self.subTest(kind=kind):
                target_path = Path(self.temporary.name) / f"target-{kind}.sqlite"
                source_path = Path(self.temporary.name) / f"source-{kind}.sqlite"
                with SQLiteCatalog(target_path) as target, SQLiteCatalog(source_path) as source:
                    source.import_records([self.record(id="incoming")])
                    if kind == "entity_types":
                        target.add_entity_type("Custom", "one")
                        source.add_entity_type("Custom", "two")
                    elif kind == "texture_roles":
                        target.add_texture_role("Custom", "one")
                        source.add_texture_role("Custom", "two")
                    else:
                        target_parent = target.add_category("Parent", description="same")
                        source_parent = source.add_category("Parent", description="same")
                        target.add_category("Child", target_parent, "one")
                        source.add_category("Child", source_parent, "two")
                    with self.assertRaisesRegex(ValueError, "definition conflict"):
                        target.merge_from(source)
                    self.assertIsNone(target.get_texture("incoming"))

    def test_merge_rejects_vocabulary_id_and_name_double_collision(self):
        source_path = Path(self.temporary.name) / "collision.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            occupied = target.add_entity_type("Occupied", "definition")
            target.add_entity_type("Matching", "definition")
            source_id = source.add_entity_type("Matching", "definition")
            source.connection.execute(
                "UPDATE entity_types SET id=? WHERE id=?", (occupied, source_id)
            )
            source.connection.commit()
            with self.assertRaisesRegex(ValueError, "definition conflict"):
                target.merge_from(source)

    def test_merge_rejects_collapsing_duplicate_source_root_categories(self):
        source_path = Path(self.temporary.name) / "duplicate-root.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            target.add_category("Shared root")
            source.add_category("Shared root")
            source.connection.execute(
                "INSERT INTO categories(id,name,parent_id,description,is_custom) "
                "VALUES('second-root','Shared root',NULL,'',1)"
            )
            source.connection.commit()
            with self.assertRaisesRegex(ValueError, "definition conflict"):
                target.merge_from(source)
            self.assertEqual(target.connection.execute(
                "SELECT COUNT(*) FROM categories WHERE name='Shared root'"
            ).fetchone()[0], 1)

    def test_encyclopedia_merge_requires_explicit_identity_and_maps_texture(self):
        source_path = Path(self.temporary.name) / "source.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            target.import_records([self.record(id="target-texture")])
            source.import_records([self.record(id="source-texture")])
            existing = target.create_entity("Tree", "Object", description="current")
            incoming = source.create_entity("Tree", "Object", description="incoming")
            source.associate_texture("source-texture", incoming, role="Bark")
            comparison = target.compare(source)["encyclopedia"]
            self.assertEqual(comparison["ambiguous"][0]["candidate_ids"], [existing])
            with self.assertRaisesRegex(ValueError, "Unresolved encyclopedia entity"):
                target.merge_from(source)
            self.assertEqual(target.connection.execute(
                "SELECT COUNT(*) FROM texture_entity_associations"
            ).fetchone()[0], 0)
            decision = {incoming: {"action": "keep", "target_id": existing}}
            target.merge_from(source, entity_choices=decision)
            self.assertEqual(target.get_entity(existing)["description"], "current")
            self.assertEqual(target.texture_entities("target-texture")[0]["entity_id"], existing)
            target.merge_from(source, entity_choices=decision)
            self.assertEqual(target.connection.execute(
                "SELECT COUNT(*) FROM texture_entity_associations"
            ).fetchone()[0], 1)

    def test_encyclopedia_merge_blocks_unresolved_texture_and_metadata_conflicts(self):
        source_path = Path(self.temporary.name) / "source.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            target.import_records([self.record(id="target", description="current")])
            source.import_records([self.record(id="incoming", description="incoming")])
            entity = source.create_entity("Tree", "Object")
            source.associate_texture("incoming", entity)
            with self.assertRaisesRegex(ValueError, "unresolved texture"):
                target.merge_from(source)
            self.assertIsNone(target.get_entity(entity))
            self.assertEqual(target.get_texture("target")["description"], "current")
            target.connection.execute(
                "UPDATE entity_types SET description='different' WHERE id='builtin:object'"
            )
            target.connection.commit()
            with self.assertRaisesRegex(ValueError, "definition conflict"):
                target.merge_from(source)
            self.assertIsNone(target.get_entity(entity))

    def test_encyclopedia_merge_rejects_mapped_hierarchy_cycle_atomically(self):
        source_path = Path(self.temporary.name) / "source.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            a = target.create_entity("A", "Object")
            b = target.create_entity("B", "Object")
            target.add_entity_relationship(a, b, "part of")
            source_a = source.create_entity("A", "Object")
            source_b = source.create_entity("B", "Object")
            source.add_entity_relationship(source_b, source_a, "part of")
            source.import_records([self.record(id="new-texture")])
            decisions = {
                source_a: {"action": "keep", "target_id": a},
                source_b: {"action": "keep", "target_id": b},
            }
            with self.assertRaisesRegex(ValueError, "hierarchy cycle"):
                target.merge_from(source, entity_choices=decisions)
            self.assertIsNone(target.get_texture("new-texture"))
            self.assertEqual(target.connection.execute(
                "SELECT COUNT(*) FROM entity_relationships"
            ).fetchone()[0], 1)

    def test_compare_entity_details_are_bounded_and_source_schema_is_not_executed(self):
        source_path = Path(self.temporary.name) / "source.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            for _ in range(25):
                target.create_entity("Tree", "Object")
            source.create_entity("Tree", "Object")
            preview = target.compare(source)["encyclopedia"]
            self.assertEqual(preview["ambiguous"][0]["candidate_count"], 25)
            self.assertEqual(len(preview["ambiguous"][0]["candidate_ids"]), 20)
            self.assertTrue(preview["details_truncated"])
            source.connection.execute(
                "CREATE VIEW unsafe_view AS SELECT catalog_file_available('/private')"
            )
            source.connection.commit()
            with self.assertRaisesRegex(ValueError, "views or triggers"):
                target.compare(source)
            with self.assertRaisesRegex(ValueError, "views or triggers"):
                target.merge_from(source)

    def test_merge_same_entity_id_requires_matching_game_context(self):
        source_path = Path(self.temporary.name) / "source.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            target.import_records([self.record(id="target", game_serial="SLUS-54321")])
            source.import_records([self.record(id="incoming")])
            entity = source.create_entity("Tree", "Object",
                                          game_identity=("serial", "SLUS-12345"))
            row = source.connection.execute(
                "SELECT * FROM entities WHERE id=?", (entity,)
            ).fetchone()
            target.connection.execute("INSERT INTO entities VALUES(?,?,?,?,?,?,?,?)", tuple(row))
            game_id = target.connection.execute("SELECT id FROM games").fetchone()[0]
            target.connection.execute("INSERT INTO entity_games VALUES(?,?)", (entity, game_id))
            target.connection.commit()
            preview = target.compare(source)["encyclopedia"]
            self.assertEqual(preview["different_count"], 1)
            self.assertTrue(preview["differences"][0]["game_context_differs"])
            with self.assertRaisesRegex(ValueError, "Unresolved encyclopedia entity"):
                target.merge_from(source)
            with self.assertRaisesRegex(ValueError, "game contexts conflict"):
                target.merge_from(source, entity_choices={
                    entity: {"action": "keep", "target_id": entity}
                })
            self.assertIsNone(target.get_texture("incoming"))

    def test_merge_rejects_texture_mapped_to_different_entity_game(self):
        source_path = Path(self.temporary.name) / "source.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            target.import_records([self.record(id="target", region="PAL")])
            source.import_records([self.record(id="incoming", region="NTSC-U")])
            entity = source.create_entity("Tree", "Object",
                                          game_identity=("serial", "SLUS-12345"))
            source.associate_texture("incoming", entity)
            with self.assertRaisesRegex(ValueError, "texture and entity game contexts conflict"):
                target.merge_from(source, {"incoming": {"action": "skip", "target_id": "target"}})
            self.assertIsNone(target.get_entity(entity))

    def test_merge_rejects_conflicting_association_metadata_without_overwriting(self):
        source_path = Path(self.temporary.name) / "source.sqlite"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            source.import_records([self.record(id="source")])
            entity = source.create_entity("Tree", "Object")
            source.associate_texture("source", entity, confirmation_status="confirmed")
            target.merge_from(source)
            source.connection.execute(
                "UPDATE texture_entity_associations SET confirmation_status='suggested'"
            )
            source.connection.commit()
            with self.assertRaisesRegex(ValueError, "association conflict"):
                target.merge_from(source)
            self.assertEqual(target.connection.execute(
                "SELECT confirmation_status FROM texture_entity_associations"
            ).fetchone()[0], "confirmed")

    def test_lod_family_merge_choices_apply_complete_reviewed_membership_and_order(self):
        for action in ("existing", "incoming", "manual"):
            with self.subTest(action=action):
                target_path = Path(self.temporary.name) / f"lod-{action}-target.sqlite"
                source_path = Path(self.temporary.name) / f"lod-{action}-source.sqlite"
                with SQLiteCatalog(target_path) as target, SQLiteCatalog(source_path) as source:
                    records = [
                        ("local-a", "slot-a", "base.png"),
                        ("local-b", "slot-b", "middle.png"),
                    ]
                    target.import_records([
                        self.record(id=texture_id, pcsx2_identifier=identifier,
                                    file_name=filename, path="")
                        for texture_id, identifier, filename in records
                    ])
                    source.import_records([
                        self.record(id=texture_id, pcsx2_identifier=identifier,
                                    file_name=filename, path="")
                        for texture_id, identifier, filename in (
                            ("source-a", "slot-a", "base.png"),
                            ("source-b", "slot-b", "middle.png"),
                            ("source-c", "slot-c", "distant.png"),
                        )
                    ])
                    target_release = target.get_texture("local-a")["game_id"]
                    source_release = source.get_texture("source-a")["game_id"]
                    target_family = target.save_lod_family(
                        ("local-a", "local-b"), "Shared LOD family",
                        "Existing family notes",
                        member_annotations={
                            "local-a": {"role": "Base level", "usage_context": "Gameplay"},
                            "local-b": {"role": "Middle level", "usage_context": "Gameplay"},
                        },
                    )
                    source_family = source.save_lod_family(
                        ("source-c", "source-a", "source-b"), "Shared LOD family",
                        "Incoming family notes",
                        member_annotations={
                            "source-a": {"role": "Base level", "usage_context": "Gameplay"},
                            "source-b": {"role": "Distant level", "usage_context": "Cutscene"},
                            "source-c": {"role": "Distant level", "usage_context": "Gameplay"},
                        },
                    )
                    self.assertEqual(target_release, source_release)
                    entity_choices = {
                        source_family: {
                            "action": "update",
                            "target_id": target_family,
                            "fields": {
                                "description": "current",
                                "metadata_json": "current",
                            },
                        },
                    }
                    family_conflict = target.compare_lod_family_merge(
                        source, entity_choices=entity_choices,
                    )[0]
                    self.assertTrue(family_conflict["membership_differs"])
                    self.assertTrue(family_conflict["annotations_differ"])
                    if action == "manual":
                        members = [
                            {"texture_id": "local-a", "source": "current"},
                            {"texture_id": "local-b", "source": "incoming"},
                            {"texture_id": "source-c", "source": "incoming"},
                        ]
                    else:
                        members = []
                    decision = {
                        "target_family_id": target_family,
                        "action": action,
                        "members": members,
                        "current_signature": family_conflict["current_signature"],
                        "incoming_signature": family_conflict["incoming_signature"],
                    }
                    target.merge_from(
                        source,
                        entity_choices=entity_choices,
                        lod_family_choices={source_family: decision},
                    )
                    family_members = [
                        member["id"] for member in target.lod_family_members(target_family)
                    ]
                    if action == "existing":
                        self.assertEqual(family_members, ["local-a", "local-b"])
                    elif action == "incoming":
                        self.assertEqual(family_members, ["source-c", "local-a", "local-b"])
                    else:
                        self.assertEqual(family_members, ["local-a", "local-b", "source-c"])
                    incoming_annotation = target.connection.execute(
                        """SELECT a.usage_context,a.metadata_json
                           FROM texture_entity_associations a
                           WHERE a.entity_id=? AND a.texture_id='local-b'""",
                        (target_family,),
                    ).fetchone()
                    if action == "manual":
                        self.assertEqual(incoming_annotation["usage_context"], "")
                        self.assertEqual(
                            json.loads(incoming_annotation["metadata_json"])[
                                "lod_member_role"
                            ],
                            "Distant level",
                        )

    def test_lod_family_merge_rejects_stale_complete_family_evidence_atomically(self):
        target_path = Path(self.temporary.name) / "lod-stale-target.sqlite"
        source_path = Path(self.temporary.name) / "lod-stale-source.sqlite"
        with SQLiteCatalog(target_path) as target, SQLiteCatalog(source_path) as source:
            target.import_records([
                self.record(id="local-a", pcsx2_identifier="slot-a", file_name="a.png", path=""),
                self.record(id="local-b", pcsx2_identifier="slot-b", file_name="b.png", path=""),
            ])
            source.import_records([
                self.record(id="source-a", pcsx2_identifier="slot-a", file_name="a.png", path=""),
                self.record(id="source-b", pcsx2_identifier="slot-b", file_name="b.png", path=""),
                self.record(id="source-c", pcsx2_identifier="slot-c", file_name="c.png", path=""),
            ])
            target_family = target.save_lod_family(
                ("local-a", "local-b"), "Stale family", "Current notes",
            )
            source_family = source.save_lod_family(
                ("source-a", "source-b", "source-c"), "Stale family", "Incoming notes",
            )
            entity_choices = {
                source_family: {
                    "action": "update", "target_id": target_family,
                    "fields": {"description": "current", "metadata_json": "current"},
                },
            }
            conflict = target.compare_lod_family_merge(
                source, entity_choices=entity_choices,
            )[0]
            decision = {
                "target_family_id": target_family,
                "action": "incoming",
                "current_signature": conflict["current_signature"],
                "incoming_signature": conflict["incoming_signature"],
            }
            target.connection.execute(
                "UPDATE entities SET description='Changed after review' WHERE id=?",
                (target_family,),
            )
            target.connection.commit()
            before = (
                tuple(target.connection.execute(
                    "SELECT * FROM entities WHERE id=?", (target_family,),
                ).fetchone()),
                tuple(tuple(row) for row in target.connection.execute(
                    "SELECT * FROM texture_entity_associations ORDER BY id",
                )),
                target.table_count("textures"),
            )

            with self.assertRaisesRegex(ValueError, "evidence is stale"):
                target.merge_from(
                    source,
                    entity_choices=entity_choices,
                    lod_family_choices={source_family: decision},
                )

            after = (
                tuple(target.connection.execute(
                    "SELECT * FROM entities WHERE id=?", (target_family,),
                ).fetchone()),
                tuple(tuple(row) for row in target.connection.execute(
                    "SELECT * FROM texture_entity_associations ORDER BY id",
                )),
                target.table_count("textures"),
            )
            self.assertEqual(after, before)
            self.assertIsNone(target.get_texture("source-c"))

    def test_set_entity_game_identity_resolves_serial_and_name_and_can_clear(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="release-one", related=[]),
                self.record(
                    id="release-two", executable_crc="CD34EF56", revision="1.02",
                    related=[],
                ),
                self.record(
                    id="named-game", game="Unnamed serial game", game_serial="",
                    executable_crc="", region="", revision="", related=[],
                ),
            ])
            entity = catalog.create_entity("Entity", "Character")
            self.assertTrue(catalog.set_entity_game_identity(
                entity, ("serial", "SLUS-12345"),
            ))
            games = catalog.get_entity(entity)["games"]
            self.assertEqual(len(games), 2)
            self.assertEqual({game["revision"] for game in games}, {"1.01", "1.02"})
            self.assertFalse(catalog.set_entity_game_identity(
                entity, ("serial", "SLUS-12345"),
            ))
            with self.assertRaisesRegex(ValueError, "no longer in this catalog"):
                catalog.set_entity_game_identity(entity, ("serial", "SLUS-99999"))
            self.assertEqual(len(catalog.get_entity(entity)["games"]), 2)
            self.assertTrue(catalog.set_entity_game_identity(
                entity, ("name", "Unnamed serial game"),
            ))
            self.assertEqual(
                [game["title"] for game in catalog.get_entity(entity)["games"]],
                ["Unnamed serial game"],
            )
            self.assertTrue(catalog.set_entity_game_identity(entity, None))
            self.assertEqual(catalog.get_entity(entity)["games"], [])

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
            self.assertEqual(
                catalog.texture_usage_summaries(["encyclopedia-texture"])["encyclopedia-texture"],
                {"roles": "Bark", "usages": "Forest area"},
            )
            self.assertEqual(catalog.texture_usage_summaries([]), {})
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

    def test_entity_search_batches_aliases_and_distinct_texture_counts(self):
        with SQLiteCatalog(self.path) as catalog:
            first = catalog.create_entity(
                "First entity", "Character", aliases=("Zulu", "Alpha"),
            )
            second = catalog.create_entity("Second entity", "Character")
            catalog.create_entity("Third entity", "Character")
            catalog.import_records([
                self.record(id="entity-texture-a", file_name="a.png"),
                self.record(id="entity-texture-b", file_name="b.png"),
            ])
            catalog.associate_texture(
                "entity-texture-a", first, role="Character portrait",
            )
            catalog.associate_texture(
                "entity-texture-a", first, role="Character concept",
            )
            catalog.associate_texture(
                "entity-texture-b", second, role="Character portrait",
            )

            statements = []
            catalog.connection.set_trace_callback(statements.append)
            page, total = catalog.search_entities(limit=2)
            catalog.connection.set_trace_callback(None)

            self.assertEqual(total, 3)
            self.assertEqual([row["id"] for row in page], [first, second])
            self.assertEqual(page[0]["aliases"], ["Alpha", "Zulu"])
            self.assertEqual(page[0]["texture_count"], 1)
            self.assertEqual(page[1]["aliases"], [])
            self.assertEqual(page[1]["texture_count"], 1)
            self.assertEqual(len(statements), 4)

    def test_entity_search_enrichment_batches_large_pages(self):
        with SQLiteCatalog(self.path) as catalog:
            type_id = catalog.add_entity_type("Batch benchmark")
            entities = [
                (f"entity-{index:04d}", f"Batch entity {index:04d}")
                for index in range(501)
            ]
            with catalog.transaction() as connection:
                connection.executemany(
                    """INSERT INTO entities(
                           id,entity_type_id,name,description,confirmation_status,metadata_json
                       ) VALUES(?,?,?,'','unverified','{}')""",
                    ((identifier, type_id, name) for identifier, name in entities),
                )
                connection.executemany(
                    """INSERT INTO entity_aliases(entity_id,alias,normalized_alias)
                       VALUES(?,?,?)""",
                    (
                        (identifier, f"Alias {name}", f"alias {name}".casefold())
                        for identifier, name in entities
                    ),
                )

            statements = []
            catalog.connection.set_trace_callback(statements.append)
            page, total = catalog.search_entities(limit=501)
            catalog.connection.set_trace_callback(None)

            self.assertEqual((total, len(page)), (501, 501))
            self.assertTrue(all(row["texture_count"] == 0 for row in page))
            self.assertTrue(all(len(row["aliases"]) == 1 for row in page))
            self.assertEqual(len(statements), 6)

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

    def test_quick_documentation_is_searchable_undoable_and_virtual(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="doc-a", file_name="a.png", pcsx2_identifier="doc-a",
                            metadata={"scanner": "first"}),
                self.record(id="doc-b", file_name="b.png", pcsx2_identifier="doc-b",
                            metadata={"scanner": "second"}),
            ])
            category_id = catalog.add_category("Buildings")
            entity_id = catalog.create_entity("Farm", "Building")
            token = catalog.create_documentation_undo_capture(("doc-a", "doc-b"))

            catalog.apply_documentation(
                ("doc-a", "doc-b"),
                fields={
                    "display_name": "Farmhouse wall",
                    "description": "Exterior timber",
                    "tags_add": ["farm", "wood"],
                    "folder": "Places/Farm",
                },
                category_id=category_id,
                entity_id=entity_id,
                role="Wall",
                usage_context="Exterior",
                confirmation_status="confirmed",
            )
            self.assertEqual(catalog.finalize_documentation_undo_capture(token), 2)

            texture = catalog.get_texture("doc-a")
            self.assertEqual(texture["metadata"], {
                "scanner": "first", "display_name": "Farmhouse wall",
            })
            self.assertEqual(texture["description"], "Exterior timber")
            self.assertEqual(texture["tags"], ["tree", "green", "farm", "wood"])
            self.assertEqual(catalog.texture_entities("doc-a")[0]["role"], "Wall")
            self.assertEqual(catalog.texture_entities("doc-a")[0]["usage_context"], "Exterior")
            self.assertEqual(catalog.search("Farmhouse wall", limit=10)[0]["id"], "doc-a")
            self.assertEqual(
                catalog.query_page(
                    virtual_collection=("category", category_id), limit=10
                )[1],
                2,
            )
            self.assertEqual(
                catalog.query_page(
                    virtual_collection=("entity", entity_id), limit=10
                )[1],
                2,
            )
            self.assertEqual(
                catalog.query_page(
                    virtual_collection=("tag", "farm"), limit=10
                )[1],
                2,
            )
            self.assertEqual(
                catalog.query_page(review_missing=("name",), limit=10)[1],
                0,
            )
            self.assertEqual(
                catalog.query_page(review_missing=("local_image",), limit=10)[1],
                2,
            )
            catalog.save_documentation_preset(
                "Exterior wall", {"role": "Wall", "usage": "Exterior"}
            )
            catalog.remember_documentation_values({
                "category": category_id, "entity": entity_id,
                "role": "Wall", "usage": "Exterior",
            })
            self.assertEqual(
                catalog.documentation_presets()["Exterior wall"]["role"], "Wall"
            )
            self.assertEqual(
                catalog.recent_documentation_values()["usage"], ["Exterior"]
            )
            self.assertEqual(catalog.apply_documentation_undo(token, undo=True), 2)
            self.assertNotIn("display_name", catalog.get_texture("doc-a")["metadata"])
            self.assertEqual(
                catalog.connection.execute(
                    "SELECT COUNT(*) FROM texture_categories WHERE texture_id='doc-a'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(catalog.texture_entities("doc-a"), [])
            catalog.apply_documentation_undo(token, undo=False)
            self.assertEqual(
                catalog.get_texture("doc-b")["metadata"]["display_name"],
                "Farmhouse wall",
            )
            manifest = Path(self.temporary.name) / "documented.ps2tdb.json"
            catalog.export_manifest(manifest)
            imported_path = Path(self.temporary.name) / "imported.ps2tdb"
            with SQLiteCatalog(imported_path) as imported:
                imported.import_manifest(manifest)
                self.assertEqual(
                    imported.get_texture("doc-a")["metadata"]["display_name"],
                    "Farmhouse wall",
                )
                self.assertEqual(
                    imported.texture_entities("doc-a")[0]["usage_context"], "Exterior"
                )
                self.assertEqual(
                    imported.query_page(
                        virtual_collection=("category", category_id), limit=10
                    )[1],
                    2,
                )

    def test_missing_preferred_image_queues_distinguish_version_availability(self):
        alternate_path = Path(self.temporary.name) / "alternate" / "texture.png"
        alternate_path.parent.mkdir(parents=True)
        alternate_path.write_bytes(b"local alternative")
        preferred_path = Path(self.temporary.name) / "available" / "preferred.png"
        preferred_path.parent.mkdir(parents=True)
        preferred_path.write_bytes(b"preferred")
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="no-local-version", path="/missing/preferred.png"),
                self.record(
                    id="alternate-version", path="/missing/alternate.png",
                    pcsx2_identifier="alternate-target",
                ),
                self.record(
                    id="preferred-available", path=str(preferred_path),
                    pcsx2_identifier="available-target",
                ),
            ])
            catalog.connection.execute(
                """INSERT INTO texture_file_versions(
                       id,texture_id,local_path,local_path_key,available
                   ) VALUES(?,?,?,?,1)""",
                (
                    "available-alternative", "alternate-version",
                    str(alternate_path), str(alternate_path).casefold(),
                ),
            )
            catalog.connection.commit()

            no_versions, no_version_count = catalog.query_page(
                review_missing=("no_available_version",), limit=10,
            )
            alternatives, alternative_count = catalog.query_page(
                review_missing=("alternate_available_version",), limit=10,
            )

        self.assertEqual(no_version_count, 1)
        self.assertEqual([item["id"] for item in no_versions], ["no-local-version"])
        self.assertEqual(alternative_count, 1)
        self.assertEqual([item["id"] for item in alternatives], ["alternate-version"])

    def test_quick_documentation_rolls_back_all_textures_on_identity_mismatch(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(id="doc-valid", game_serial="SLUS-12345"),
                self.record(
                    id="doc-other-game", game="Another Game", game_serial="SLES-54321",
                    file_name="other.png", pcsx2_identifier="other-game-target",
                ),
            ])
            category_id = catalog.add_category("Buildings")
            entity_id = catalog.create_entity(
                "Farm", "Building", game_identity=("serial", "SLUS-12345")
            )
            token = catalog.create_documentation_undo_capture(
                ("doc-valid", "doc-other-game")
            )
            with self.assertRaisesRegex(ValueError, "associated with each selected texture"):
                catalog.apply_documentation(
                    ("doc-valid", "doc-other-game"),
                    fields={"display_name": "Farmhouse"},
                    category_id=category_id,
                    entity_id=entity_id,
                    role="Wall",
                )
            catalog.discard_documentation_undo_capture(token)
            self.assertNotIn(
                "display_name", catalog.get_texture("doc-valid")["metadata"]
            )
            self.assertEqual(
                catalog.connection.execute(
                    "SELECT COUNT(*) FROM texture_categories"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(catalog.texture_entities("doc-valid"), [])

    def test_atlas_regions_search_browse_round_trip_and_keep_exact_boundaries(self):
        manifest = Path(self.temporary.name) / "atlas.ps2tdb.json"
        scoped_manifest = Path(self.temporary.name) / "atlas-scoped.ps2tdb.json"
        imported_path = Path(self.temporary.name) / "atlas-imported.ps2tdb"
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="atlas-texture")])
            version = catalog.file_versions("atlas-texture")[0]
            category_id = catalog.add_category("Forest details")
            entity_id = catalog.create_entity(
                "Oak tree", "Vegetation", game_identity=("serial", "SLUS-12345")
            )
            region_id = catalog.create_atlas_region(
                "atlas-texture",
                name="Canopy detail",
                description="Tree leaves canopy",
                reference_width=256,
                reference_height=128,
                x=17,
                y=9,
                width=51,
                height=27,
                file_version_id=version["id"],
                image_role="original",
                layout_sha256="a" * 64,
                tags=("leaf", "foliage"),
                category_ids=(category_id,),
                entity_associations=({
                    "entity_id": entity_id,
                    "role": "Character atlas",
                    "usage_context": "Canopy",
                    "confirmation_status": "confirmed",
                },),
            )
            region = catalog.atlas_regions("atlas-texture")[0]
            self.assertEqual(
                (region["pixel_x"], region["pixel_y"], region["pixel_width"],
                 region["pixel_height"]),
                (17, 9, 51, 27),
            )
            self.assertAlmostEqual(region["x_norm"], 17 / 256)
            self.assertEqual(region["categories"][0]["id"], category_id)
            self.assertEqual(region["entities"][0]["entity_id"], entity_id)
            self.assertEqual(
                catalog.search_atlas_regions("canopy tree", texture_id="atlas-texture")[0]["id"],
                region_id,
            )
            self.assertEqual(catalog.query_page(query="canopy foliage", limit=10)[1], 1)
            catalog.fts5_available = False
            self.assertEqual(catalog.query_page(query="canopy foliage", limit=10)[1], 1)
            catalog.fts5_available = True
            self.assertEqual(
                catalog.query_entity_textures(entity_id, limit=10)[0][0]["id"],
                "atlas-texture",
            )
            self.assertEqual(
                catalog.query_entity_textures(entity_id, limit=10)[0][0][
                    "documentation_status"
                ],
                "Confirmed",
            )
            self.assertEqual(
                catalog.query_page(
                    virtual_collection=("entity", entity_id), limit=10
                )[1],
                1,
            )
            self.assertEqual(
                catalog.query_page(
                    virtual_collection=("category", category_id), limit=10
                )[1],
                1,
            )
            catalog.export_manifest(manifest)
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertIn("atlas_regions", payload)
            self.assertNotIn("file_version_id", payload["atlas_regions"][0])
            self.assertNotIn("local_path", payload["atlas_regions"][0])
            catalog.export_manifest(scoped_manifest, texture_ids=("atlas-texture",))

        with SQLiteCatalog(imported_path) as imported:
            imported.import_manifest(manifest)
            region = imported.atlas_regions("atlas-texture")[0]
            self.assertEqual(region["id"], region_id)
            self.assertEqual(
                (region["pixel_x"], region["pixel_y"], region["pixel_width"],
                 region["pixel_height"]),
                (17, 9, 51, 27),
            )
            self.assertEqual(region["entities"][0]["name"], "Oak tree")
        with SQLiteCatalog(Path(self.temporary.name) / "atlas-scoped-import.ps2tdb") as scoped:
            scoped.import_manifest(scoped_manifest)
            self.assertEqual(scoped.atlas_regions("atlas-texture")[0]["id"], region_id)
            self.assertGreaterEqual(
                scoped.connection.execute(
                    "SELECT COUNT(*) FROM atlas_region_revisions WHERE region_id=?",
                    (region_id,),
                ).fetchone()[0],
                1,
            )

    def test_atlas_layout_changes_require_explicit_confirmation(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="atlas-layout")])
            base = catalog.file_versions("atlas-layout")[0]
            region_id = catalog.create_atlas_region(
                "atlas-layout",
                name="Door",
                reference_width=256,
                reference_height=128,
                x=32,
                y=16,
                width=64,
                height=32,
                file_version_id=base["id"],
                layout_sha256="a" * 64,
            )
            alternate = dict(self.record(
                path=str(Path(self.temporary.name) / "alternate.png"),
                width=512, height=256, file_sha256="f" * 64,
            ))
            catalog.attach_file_versions((("atlas-layout", alternate),))
            second = next(
                item for item in catalog.file_versions("atlas-layout")
                if item["file_sha256"] == "f" * 64
            )
            pending = next(
                item for item in catalog.atlas_regions(
                    "atlas-layout", file_version_id=second["id"],
                ) if item["id"] == region_id
            )
            self.assertTrue(pending["layout_review_required"])
            self.assertIsNone(pending["display_bounds"])
            catalog.confirm_atlas_region_layout(region_id, second["id"])
            confirmed = catalog.atlas_regions(
                "atlas-layout", file_version_id=second["id"],
            )[0]
            self.assertFalse(confirmed["layout_review_required"])
            self.assertEqual(confirmed["display_bounds"], (64, 32, 128, 64))

    def test_atlas_region_history_restores_edits_and_rejects_divergence(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="atlas-history")])
            region_id = catalog.create_atlas_region(
                "atlas-history", name="Panel", reference_width=256,
                reference_height=128, x=10, y=12, width=20, height=22,
            )
            before = catalog.atlas_region_state(region_id)
            catalog.update_atlas_region(region_id, x=11, y=12, width=20, height=22)
            after = catalog.atlas_region_state(region_id)
            catalog.restore_atlas_region_state(
                region_id, before, expected_state=after,
            )
            self.assertEqual(
                catalog.atlas_regions("atlas-history")[0]["pixel_x"], 10
            )
            undone = catalog.atlas_region_state(region_id)
            catalog.restore_atlas_region_state(
                region_id, after, expected_state=undone,
            )
            self.assertEqual(catalog.atlas_regions("atlas-history")[0]["pixel_x"], 11)
            catalog.update_atlas_region(region_id, name="Concurrent edit")
            with self.assertRaisesRegex(ValueError, "changed after this action"):
                catalog.restore_atlas_region_state(
                    region_id, after, expected_state=after,
                )

    def test_atlas_region_merge_preserves_metadata_and_rejects_conflicts(self):
        source_path = Path(self.temporary.name) / "atlas-source.ps2tdb"
        with SQLiteCatalog(self.path) as target, SQLiteCatalog(source_path) as source:
            target.import_records([self.record(id="atlas-merge")])
            source.import_records([self.record(id="atlas-merge")])
            region_id = source.create_atlas_region(
                "atlas-merge", name="Window", reference_width=256,
                reference_height=128, x=10, y=12, width=20, height=22,
                region_id="stable-window-region",
            )
            target.merge_from(source)
            self.assertEqual(target.atlas_regions("atlas-merge")[0]["id"], region_id)
            source.update_atlas_region(region_id, name="Conflicting window")
            with self.assertRaisesRegex(ValueError, "Atlas region metadata conflict"):
                target.merge_from(source)
            self.assertEqual(target.atlas_regions("atlas-merge")[0]["name"], "Window")

    def test_atlas_region_rejects_out_of_reference_bounds(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(id="atlas-bounds")])
            with self.assertRaisesRegex(ValueError, "fit inside"):
                catalog.create_atlas_region(
                    "atlas-bounds", name="Out of bounds",
                    reference_width=32, reference_height=16,
                    x=30, y=0, width=4, height=4,
                )

    def test_fingerprint_result_pages_reuse_disk_cache_and_invalidate_inputs(self):
        query = [{"algorithm": "phash64", "version": 1, "digest": "0" * 16}]
        cache = Path(self.temporary.name) / "fingerprint-results.sqlite"
        progress = []
        with SQLiteCatalog(self.path) as catalog:
            for index in range(3):
                texture_id = f"cache-texture-{index}"
                catalog.import_records([self.record(
                    id=texture_id, file_name=f"{index}.png",
                    pcsx2_identifier=f"cache-target-{index}",
                )])
                catalog._insert_image_fingerprint(catalog.connection, texture_id, {
                    "algorithm": "phash64", "version": 1,
                    "digest": f"{index:016x}",
                })
            catalog.connection.commit()
            exhaustive = catalog.search_similar_textures(
                query, max_hamming=64, limit=3,
            )

            first = catalog.search_similar_textures(
                query, max_hamming=64, limit=1, offset=0,
                result_cache_path=cache, result_cache_token="catalog-state-a",
                progress_callback=lambda done, total: progress.append((done, total)),
            )
            self.assertEqual(first["total"], 3)
            self.assertTrue(progress)
            progress.clear()
            second = catalog.search_similar_textures(
                query, max_hamming=64, limit=1, offset=1,
                result_cache_path=cache, result_cache_token="catalog-state-a",
                progress_callback=lambda done, total: progress.append((done, total)),
            )
            third = catalog.search_similar_textures(
                query, max_hamming=64, limit=1, offset=2,
                result_cache_path=cache, result_cache_token="catalog-state-a",
                progress_callback=lambda done, total: progress.append((done, total)),
            )
            self.assertEqual(progress, [])
            self.assertEqual(
                [item["texture_id"] for item in (
                    first["results"] + second["results"] + third["results"]
                )],
                [item["texture_id"] for item in exhaustive["results"]],
            )

            progress.clear()
            invalidated = catalog.search_similar_textures(
                query, max_hamming=64, limit=1, offset=1,
                result_cache_path=cache, result_cache_token="catalog-state-b",
                progress_callback=lambda done, total: progress.append((done, total)),
            )
            self.assertTrue(progress)
            self.assertEqual(invalidated["total"], 3)
            progress.clear()
            changed_parameters = catalog.search_similar_textures(
                query, max_hamming=0, limit=3,
                result_cache_path=cache, result_cache_token="catalog-state-a",
                progress_callback=lambda done, total: progress.append((done, total)),
            )
            self.assertTrue(progress)
            self.assertEqual(changed_parameters["total"], 1)

    def test_atlas_region_fingerprint_pages_reuse_disk_cache(self):
        query = [{"algorithm": "phash64", "version": 1, "digest": "0" * 16}]
        cache = Path(self.temporary.name) / "region-fingerprint-results.sqlite"
        progress = []
        with SQLiteCatalog(self.path) as catalog:
            for index in range(3):
                texture_id = f"cache-region-texture-{index}"
                catalog.import_records([self.record(
                    id=texture_id, file_name=f"region-{index}.png",
                    pcsx2_identifier=f"region-target-{index}",
                )])
                region_id = catalog.create_atlas_region(
                    texture_id, name=f"Region {index}", region_id=f"cache-region-{index}",
                    reference_width=16, reference_height=16,
                    x=0, y=0, width=8, height=8,
                )
                catalog._insert_atlas_region_fingerprint(
                    catalog.connection, region_id, "a" * 64, {
                        "algorithm": "phash64", "version": 1,
                        "digest": f"{index:016x}", "width": 8, "height": 8,
                    },
                )
            catalog.connection.commit()
            first = catalog.search_similar_atlas_regions(
                query, max_hamming=64, limit=1, offset=0,
                result_cache_path=cache, result_cache_token="catalog-state-a",
                progress_callback=lambda done, total: progress.append((done, total)),
            )
            self.assertEqual(first["total"], 3)
            self.assertTrue(progress)
            progress.clear()
            second = catalog.search_similar_atlas_regions(
                query, max_hamming=64, limit=1, offset=1,
                result_cache_path=cache, result_cache_token="catalog-state-a",
                progress_callback=lambda done, total: progress.append((done, total)),
            )
            self.assertEqual(progress, [])
            self.assertEqual(
                {first["results"][0]["region_id"], second["results"][0]["region_id"]},
                {"cache-region-0", "cache-region-1"},
            )

    def test_atlas_region_fingerprints_are_optional_searchable_and_portable(self):
        import hashlib
        import json

        from PIL import Image
        from image_fingerprints import fingerprint_region_image

        original_path = Path(self.temporary.name) / "region-source.png"
        with Image.new("RGBA", (64, 48), (22, 80, 140, 180)) as source:
            for y in range(12, 36):
                for x in range(10, 34):
                    source.putpixel((x, y), (x * 3, y * 4, 240 - x, 255))
            source.save(original_path)
        digest = hashlib.sha256(original_path.read_bytes()).hexdigest()
        second_path = Path(self.temporary.name) / "region-source-copy.png"
        second_path.write_bytes(original_path.read_bytes())
        second_digest = hashlib.sha256(second_path.read_bytes()).hexdigest()

        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([
                self.record(
                    id="atlas-fingerprint-a", path=str(original_path),
                    file_sha256=digest, width=64, height=48,
                ),
                self.record(
                    id="atlas-fingerprint-b", game="Different Release",
                    game_serial="SLUS-54321", pcsx2_identifier="different-target",
                    file_name="000000000000DCBA.png", path=str(second_path),
                    file_sha256=second_digest, width=64, height=48,
                ),
            ])
            regions = []
            for texture_id in ("atlas-fingerprint-a", "atlas-fingerprint-b"):
                version = catalog.file_versions(texture_id)[0]
                regions.append(catalog.create_atlas_region(
                    texture_id,
                    name="Blue emblem",
                    reference_width=64, reference_height=48,
                    x=10, y=12, width=24, height=24,
                    file_version_id=version["id"],
                    layout_sha256=version["file_sha256"],
                ))
            cancelled = catalog.generate_atlas_region_fingerprints(
                (regions[0],), cancel_check=lambda: True,
            )
            self.assertTrue(cancelled["cancelled"])
            self.assertEqual(catalog.atlas_region_fingerprints(regions[0]), [])

            generated = catalog.generate_atlas_region_fingerprints(regions)
            self.assertEqual(generated["fingerprinted"], 2)
            fingerprints = catalog.atlas_region_fingerprints(regions[0])
            self.assertEqual(
                {item["algorithm"] for item in fingerprints},
                {"rgba_sha256", "rgb_sha256", "alpha_sha256", "phash64", "alpha_phash64"},
            )
            self.assertTrue(all(
                len(item["digest"]) in (16, 64) for item in fingerprints
            ))
            repeated = catalog.generate_atlas_region_fingerprints(regions)
            self.assertEqual(repeated["unchanged"], 2)

            with Image.open(original_path) as source:
                crop = source.crop((10, 12, 34, 36))
                try:
                    query = fingerprint_region_image(crop)
                finally:
                    crop.close()
            search = catalog.search_similar_atlas_regions(query)
            self.assertEqual(search["total"], 2)
            truncated = catalog.search_similar_atlas_regions(
                query, candidate_limit=1,
            )
            self.assertIsNone(truncated["candidate_limit"])
            self.assertEqual(truncated["candidate_count"], 2)
            self.assertFalse(truncated["candidates_truncated"])
            self.assertEqual(truncated["candidate_search_notice"], "")
            self.assertEqual(truncated["total"], search["total"])
            self.assertEqual(
                {item["name"] for item in search["results"]}, {"Blue emblem"},
            )
            self.assertEqual(
                {item["game_serial"] for item in search["results"]},
                {"SLUS-12345", "SLUS-54321"},
            )
            self.assertTrue(all(
                "Exact RGBA region pixels" in item["evidence"]
                for item in search["results"]
            ))
            perceptual_query = {
                "fingerprints": [
                    dict(item) for item in query["fingerprints"]
                    if item["algorithm"] == "phash64"
                ],
            }
            perceptual_query["fingerprints"][0]["digest"] = format(
                int(perceptual_query["fingerprints"][0]["digest"], 16) ^ 1, "016x",
            )
            perceptual = catalog.search_similar_atlas_regions(
                perceptual_query, max_hamming=1,
            )
            self.assertEqual(perceptual["total"], 2)
            self.assertTrue(all(
                any("Perceptual region pattern" in evidence
                    for evidence in item["evidence"])
                for item in perceptual["results"]
            ))
            filtered = catalog.search_similar_atlas_regions(
                query, game_serial="SLUS54321", limit=1,
            )
            self.assertEqual(filtered["total"], 1)
            self.assertEqual(
                filtered["results"][0]["texture_id"], "atlas-fingerprint-b",
            )

            contribution = Path(self.temporary.name) / "regions.json"
            catalog.export_manifest(
                contribution, texture_ids=("atlas-fingerprint-a",),
            )
            payload = contribution.read_text(encoding="utf-8")
            self.assertNotIn(str(original_path), payload)
            self.assertNotIn("source_file_sha256", payload)
            self.assertNotIn("thumbnail", payload.casefold())
            self.assertEqual(
                len(json.loads(payload)["atlas_region_fingerprints"]), 5,
            )
            before_edit = catalog.atlas_region_state(regions[0])
            catalog.update_atlas_region(regions[0], name="Edited emblem")
            after_edit = catalog.atlas_region_state(regions[0])
            catalog.restore_atlas_region_state(
                regions[0], before_edit, expected_state=after_edit,
            )
            self.assertEqual(
                len(catalog.atlas_region_fingerprints(regions[0])), 5,
            )

            imported_path = Path(self.temporary.name) / "regions-imported.sqlite"
            with SQLiteCatalog(imported_path) as imported:
                imported.import_manifest(contribution)
                self.assertEqual(
                    len(imported.atlas_region_fingerprints(regions[0])), 5,
                )
                self.assertEqual(
                    imported.search_similar_atlas_regions(query)["total"], 1,
                )
                merged_path = Path(self.temporary.name) / "regions-merged.sqlite"
                with SQLiteCatalog(merged_path) as merged:
                    merged.import_records([self.record(
                        id="atlas-fingerprint-a", path=str(original_path),
                        file_sha256=digest, width=64, height=48,
                    )])
                    local_version = merged.file_versions("atlas-fingerprint-a")[0]
                    merged.merge_from(imported)
                    wrong_path = Path(self.temporary.name) / "wrong-atlas-layout.png"
                    with Image.new("RGBA", (64, 48), (250, 1, 2, 255)) as wrong:
                        wrong.save(wrong_path)
                    wrong_digest = hashlib.sha256(wrong_path.read_bytes()).hexdigest()
                    merged.attach_file_versions(((
                        "atlas-fingerprint-a",
                        self.record(
                            id="atlas-fingerprint-a", path=str(wrong_path),
                            source_kind="replacement", file_sha256=wrong_digest,
                            width=64, height=48,
                        ),
                    ),))
                    wrong_version = next(
                        item for item in merged.file_versions("atlas-fingerprint-a")
                        if item["file_sha256"] == wrong_digest
                    )
                    merged.connection.execute(
                        "UPDATE atlas_regions SET file_version_id=? WHERE id=?",
                        (wrong_version["id"], regions[0]),
                    )
                    merged.merge_from(imported)
                    self.assertEqual(
                        len(merged.atlas_region_fingerprints(regions[0])), 5,
                    )
                    self.assertEqual(
                        merged.atlas_region_state(regions[0])["region"]["file_version_id"],
                        local_version["id"],
                    )
                    self.assertEqual(
                        merged.generate_atlas_region_fingerprints((regions[0],))[
                            "unchanged"
                        ],
                        1,
                    )
                    merged.connection.execute(
                        "UPDATE texture_file_versions SET available=0 WHERE id=?",
                        (local_version["id"],),
                    )
                    merged.merge_from(imported)
                    self.assertIsNone(
                        merged.atlas_region_state(regions[0])["region"]["file_version_id"],
                    )

            with Image.new("RGBA", (64, 48), (2, 4, 6, 8)) as changed:
                changed.save(original_path)
            stale = catalog.generate_atlas_region_fingerprints((regions[0],))
            self.assertEqual(stale["skipped"], 1)
            self.assertIn("changed since this version", stale["errors"][0]["error"])


class SQLiteCatalogUndoCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "catalog.sqlite"

    def record(self, **overrides):
        row = {
            "id": "texture",
            "game": "Undo Test Game",
            "game_serial": "SLUS-12345",
            "executable_crc": "AB12CD34",
            "region": "NTSC-U",
            "revision": "1.00",
            "path": "",
            "file_name": "0000000000000001.png",
            "pcsx2_identifier": "0000000000000001",
            "pcsx2_identifier_explicit": True,
            "description": "documented",
            "tags": ["initial"],
            "related": [],
        }
        row.update(overrides)
        return row

    def test_entity_categories_relationships_and_folders_undo_redo(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record()])
            entity = catalog.create_entity("Original", "Character")
            related = catalog.create_entity("Related", "Character")
            before_revisions = catalog.connection.execute(
                "SELECT COUNT(*) FROM entity_revisions WHERE entity_id=?", (entity,)
            ).fetchone()[0]

            token = catalog.create_catalog_undo_capture()
            catalog.update_entity(entity, name="Renamed")
            catalog.add_entity_relationship(entity, related, "related to")
            category = catalog.add_category("Undo Test Category")
            catalog.assign_entity_category(entity, category)
            catalog.set_texture_category("texture", category)
            catalog.associate_texture("texture", entity, role="Character")
            catalog.add_folder("Virtual/Characters")
            self.assertGreater(catalog.finalize_catalog_undo_capture(token), 0)

            self.assertEqual(catalog.get_entity(entity)["name"], "Renamed")
            self.assertEqual(len(catalog.get_entity(entity)["relationships"]), 1)
            self.assertIn("Virtual/Characters", catalog.folders())
            self.assertGreater(
                catalog.connection.execute(
                    "SELECT COUNT(*) FROM entity_revisions WHERE entity_id=?", (entity,)
                ).fetchone()[0],
                before_revisions,
            )

            catalog.apply_catalog_undo_capture(token, undo=True)
            self.assertEqual(catalog.get_entity(entity)["name"], "Original")
            self.assertEqual(catalog.get_entity(entity)["relationships"], [])
            self.assertNotIn(
                "Undo Test Category", [item["name"] for item in catalog.categories()]
            )
            self.assertNotIn("Virtual/Characters", catalog.folders())
            self.assertEqual(
                catalog.connection.execute(
                    "SELECT COUNT(*) FROM entity_revisions WHERE entity_id=?", (entity,)
                ).fetchone()[0],
                before_revisions + 1,
                "undo retains the append-only entity revision history",
            )

            catalog.apply_catalog_undo_capture(token, undo=False)
            self.assertEqual(catalog.get_entity(entity)["name"], "Renamed")
            self.assertEqual(len(catalog.get_entity(entity)["relationships"]), 1)
            self.assertIn("Virtual/Characters", catalog.folders())

    def test_texture_removal_restores_associations_and_local_versions(self):
        local_path = Path(self.temporary.name) / "source.png"
        local_path.write_bytes(b"synthetic local source")
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record(path=str(local_path))])
            entity = catalog.create_entity("Character", "Character")
            catalog.associate_texture("texture", entity, role="Character")
            catalog.register_contributor("contributor", "Contributor")
            catalog.record_revision("texture", {"note": "attributed"}, "contributor")
            revisions_before = catalog.revision_history("texture")
            versions_before = catalog.file_versions("texture")
            token = catalog.create_catalog_undo_capture()
            self.assertTrue(catalog.delete_texture("texture"))
            self.assertGreater(catalog.finalize_catalog_undo_capture(token), 0)
            self.assertIsNone(catalog.get_texture("texture"))

            catalog.apply_catalog_undo_capture(token, undo=True)
            restored = catalog.get_texture("texture")
            self.assertEqual(restored["description"], "documented")
            self.assertEqual(catalog.revision_history("texture"), revisions_before)
            self.assertEqual(catalog.file_versions("texture"), versions_before)
            self.assertTrue(local_path.is_file())

            catalog.apply_catalog_undo_capture(token, undo=False)
            self.assertIsNone(catalog.get_texture("texture"))
            self.assertTrue(local_path.is_file())

    def test_community_merge_capture_reverts_and_reapplies_imported_metadata(self):
        source_path = Path(self.temporary.name) / "community.sqlite"
        with SQLiteCatalog(self.path) as current, SQLiteCatalog(source_path) as imported:
            current.import_records([self.record(id="existing")])
            imported.import_records([
                self.record(
                    id="community-texture", file_name="0000000000000002.png",
                    pcsx2_identifier="0000000000000002",
                )
            ])
            contributor = imported.register_contributor("community", "Community Author")
            entity = imported.create_entity(
                "Community Character", "Character", contributor_id=contributor,
            )
            imported.associate_texture(
                "community-texture", entity, role="Character",
                confirmation_status="confirmed", contributor_id=contributor,
            )
            token = current.create_catalog_undo_capture()
            result = current.merge_from(imported)
            self.assertEqual(result["added"], 1)
            self.assertGreater(current.finalize_catalog_undo_capture(token), 0)

            current.apply_catalog_undo_capture(token, undo=True)
            self.assertIsNone(current.get_texture("community-texture"))
            self.assertIsNone(current.get_entity(entity))
            self.assertIsNotNone(current.get_texture("existing"))

            current.apply_catalog_undo_capture(token, undo=False)
            self.assertEqual(current.get_entity(entity)["contributor_id"], contributor)
            self.assertEqual(
                current.connection.execute(
                    "SELECT COUNT(*) FROM texture_entity_associations "
                    "WHERE texture_id='community-texture' AND entity_id=?",
                    (entity,),
                ).fetchone()[0],
                1,
            )

    def test_undo_refuses_intervening_catalog_changes(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record()])
            token = catalog.create_catalog_undo_capture()
            catalog.update_texture_fields("texture", {"description": "captured"})
            catalog.finalize_catalog_undo_capture(token)
            catalog.update_texture_fields("texture", {"description": "later edit"})
            with self.assertRaisesRegex(ValueError, "changed after this action"):
                catalog.apply_catalog_undo_capture(token, undo=True)
            self.assertEqual(catalog.get_texture("texture")["description"], "later edit")

    def test_catalog_capture_stream_transfers_inverse_for_redo(self):
        with SQLiteCatalog(self.path) as catalog:
            catalog.import_records([self.record()])
            token = catalog.create_catalog_undo_capture()
            catalog.update_texture_fields("texture", {"description": "captured"})
            catalog.finalize_catalog_undo_capture(token)
            with SQLiteCatalog(self.path) as worker:
                worker._ensure_catalog_undo_capture()
                rows = catalog.catalog_undo_capture_rows(token, limit=1)
                self.assertEqual(len(rows), 1)
                self.assertEqual(
                    worker.import_catalog_undo_capture_rows(
                        token, (tuple(row[1:]) for row in rows), _prepared=True,
                    ),
                    1,
                )
                output_token = worker.create_catalog_undo_capture()
                worker.connection.execute("BEGIN IMMEDIATE")
                worker.apply_catalog_undo_capture(
                    token, undo=True, _prepared=True,
                )
                output_count = worker.finalize_catalog_undo_capture(
                    output_token, _prepared=True,
                )
                output_rows = worker.catalog_undo_capture_rows(
                    output_token, limit=10, _prepared=True,
                )
                catalog.import_catalog_undo_capture_rows(
                    output_token,
                    ((row[1], row[2], row[4], row[3]) for row in output_rows),
                )
                worker.connection.commit()

            self.assertEqual(
                catalog.get_texture("texture")["description"], "documented",
            )
            self.assertGreater(output_count, 0)
            catalog.discard_catalog_undo_capture(token)
            catalog.apply_catalog_undo_capture(output_token, undo=False)
            self.assertEqual(catalog.get_texture("texture")["description"], "captured")


if __name__ == "__main__":
    unittest.main()

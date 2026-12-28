import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from database import SQLiteCatalog
import texture_organization
from texture_organization import (
    OrganizationCancelled,
    OrganizationError,
    build_organization_plan,
    execute_organization_plan,
    recover_organization_operation,
)


class TextureOrganizationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source_root = self.root / "source"
        self.destination_root = self.root / "organized"
        self.source_root.mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def write_source(self, relative: str, content: bytes = b"texture bytes") -> Path:
        path = self.source_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def item(self, path: Path, **values):
        return {
            "texture_id": values.pop("texture_id", "texture-1"),
            "game_id": values.pop("game_id", "game-1"),
            "game": values.pop("game", "Example Game"),
            "game_serial": values.pop("game_serial", "SLUS-12345"),
            "region": values.pop("region", "US"),
            "revision": values.pop("revision", "1.0"),
            "categories": values.pop("categories", [["Environment", "Terrain"]]),
            "entities": values.pop("entities", []),
            "roles": values.pop("roles", ["Ground"]),
            "usage_contexts": values.pop("usage_contexts", []),
            "folder": values.pop("folder", ""),
            "versions": values.pop("versions", [{
                "id": values.pop("version_id", "version-1"),
                "local_path": str(path),
                "available": path.is_file(),
                "file_size": path.stat().st_size if path.is_file() else None,
                "file_sha256": (
                    hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
                ),
                "classification": values.pop("classification", "replacement"),
            }]),
            **values,
        }

    def test_flat_replacement_organization_preserves_filename_and_contents(self):
        source = self.write_source("replacements/ABCDEF12.png", b"\x00replacement\xff")
        item = self.item(source)
        plan = build_organization_plan([item], self.destination_root)
        entry = plan.files[0]
        self.assertEqual(Path(entry.destination).name, "ABCDEF12.png")
        self.assertIn("SLUS-12345", entry.destination)
        self.assertEqual(entry.status, "ready")

        seen = []
        result = execute_organization_plan(
            plan, approved_source_roots=[self.source_root],
            association_callback=lambda files, mode: seen.append((files, mode)),
        )
        destination = Path(entry.destination)
        self.assertEqual(destination.read_bytes(), source.read_bytes())
        self.assertEqual(source.read_bytes(), b"\x00replacement\xff")
        self.assertEqual(result["completed"], 1)
        self.assertEqual(seen[0][1], "copy")

    def test_nested_entity_path_and_multiple_associations_are_not_guessed(self):
        source = self.write_source("source/one.png")
        item = self.item(
            source, entities=[["World", "Forest", "Clearing"]],
            categories=[["Environment", "Terrain"]],
        )
        plan = build_organization_plan(
            [item], self.destination_root, hierarchy=("game", "entity", "role"),
        )
        self.assertIn("World", plan.files[0].destination)
        self.assertIn("Clearing", plan.files[0].destination)

        ambiguous = self.item(
            source, entities=[["World", "Forest"], ["World", "Cave"]],
        )
        ambiguous_plan = build_organization_plan(
            [ambiguous], self.destination_root, hierarchy=("game", "entity"),
        )
        self.assertEqual(ambiguous_plan.files[0].status, "ambiguous")
        self.assertEqual(len(ambiguous_plan.files[0].candidates), 2)
        with self.assertRaises(OrganizationError):
            execute_organization_plan(
                ambiguous_plan, approved_source_roots=[self.source_root],
            )

    def test_ambiguous_destinations_include_all_rules_and_explain_associations(self):
        source = self.write_source("source/one.png")
        item = self.item(
            source, entities=[["World", "Forest"], ["World", "Cave"]],
            roles=["Wall", "Floor"], usage_contexts=["Interior"],
        )
        plan = build_organization_plan(
            [item], self.destination_root,
            hierarchy=("game", "entity", "role", "usage"),
        )
        entry = plan.files[0]
        self.assertEqual(entry.status, "ambiguous")
        self.assertIn("entity, role", entry.reason)
        self.assertEqual(len(entry.candidates), 4)
        self.assertEqual(
            {Path(path).relative_to(self.destination_root).parts for path in entry.candidates},
            {
                ("Example Game", "World", location, role, "Interior", "one.png")
                for location in ("Forest", "Cave") for role in ("Wall", "Floor")
            },
        )
        selected = Path(entry.candidates[-1]).relative_to(self.destination_root)
        resolved = build_organization_plan(
            [item], self.destination_root,
            hierarchy=("game", "entity", "role", "usage"),
            overrides={"version-1": selected},
        ).files[0]
        self.assertEqual(resolved.status, "ready")
        self.assertEqual(Path(resolved.destination), self.destination_root / selected)
        self.assertTrue(source.is_file())

    def test_ambiguous_destination_previews_are_bounded_and_keep_later_rules(self):
        source = self.write_source("source/one.png")
        item = self.item(
            source, entities=[[f"Location {i}"] for i in range(100)],
            roles=["Wall"],
        )
        entry = build_organization_plan(
            [item], self.destination_root, hierarchy=("entity", "role"),
        ).files[0]
        self.assertEqual(entry.status, "ambiguous")
        self.assertEqual(len(entry.candidates), 64)
        self.assertIn("first 64", entry.reason)
        self.assertTrue(all(Path(path).parent.name == "Wall" for path in entry.candidates))

    def test_duplicate_associations_do_not_make_a_destination_ambiguous(self):
        source = self.write_source("source/one.png")
        item = self.item(source, entities=[["World"], ["World"]])
        entry = build_organization_plan(
            [item], self.destination_root, hierarchy=("entity", "role"),
        ).files[0]
        self.assertEqual(entry.status, "ready")
        self.assertEqual(Path(entry.destination).parent.name, "Ground")

    def test_distinct_games_and_releases_do_not_share_target_paths(self):
        first = self.write_source("first/texture.png", b"same")
        second = self.write_source("second/texture.png", b"same")
        plan = build_organization_plan([
            self.item(first, texture_id="first", game_id="us-release",
                      game_serial="SLUS-12345", region="US"),
            self.item(second, texture_id="second", game_id="jp-release",
                      game_serial="SLPS-12345", region="JP"),
        ], self.destination_root, hierarchy=("game", "release"))
        self.assertNotEqual(plan.files[0].destination, plan.files[1].destination)

    def test_multiple_local_versions_are_planned_and_classified_separately(self):
        original = self.write_source("original/texture.png", b"original")
        replacement = self.write_source("replacement/texture.png", b"replacement")
        item = self.item(original, versions=[
            {
                "id": "original-v", "local_path": str(original), "available": True,
                "classification": "original", "file_size": original.stat().st_size,
            },
            {
                "id": "replacement-v", "local_path": str(replacement), "available": True,
                "classification": "replacement", "file_size": replacement.stat().st_size,
            },
        ])
        plan = build_organization_plan(
            [item], self.destination_root,
            hierarchy=("game", "classification"),
        )
        self.assertEqual(len(plan.files), 2)
        self.assertNotEqual(plan.files[0].destination, plan.files[1].destination)

    def test_missing_file_destination_conflict_and_identical_file_are_reported(self):
        missing = self.source_root / "missing.png"
        missing_item = self.item(missing)
        missing_item["versions"][0]["available"] = False
        missing_plan = build_organization_plan([missing_item], self.destination_root)
        self.assertEqual(missing_plan.files[0].status, "missing")

        source = self.write_source("replace/texture.png", b"new")
        planned = build_organization_plan([self.item(source)], self.destination_root)
        destination = Path(planned.files[0].destination)
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"different")
        conflict = build_organization_plan([self.item(source)], self.destination_root)
        self.assertEqual(conflict.files[0].status, "conflict")
        with self.assertRaises(OrganizationError):
            execute_organization_plan(
                conflict, approved_source_roots=[self.source_root],
            )

        same = build_organization_plan([self.item(source)], self.destination_root)
        destination.write_bytes(source.read_bytes())
        identical = build_organization_plan([self.item(source)], self.destination_root)
        self.assertEqual(identical.files[0].status, "identical")
        self.assertEqual(identical.additional_bytes, 0)

    def test_identical_target_collision_within_plan_requires_review(self):
        first = self.write_source("a/shared.png", b"same")
        second = self.write_source("b/shared.png", b"same")
        plan = build_organization_plan([
            self.item(first, texture_id="a"),
            self.item(second, texture_id="b"),
        ], self.destination_root)
        self.assertEqual({item.status for item in plan.files}, {"ambiguous"})
        self.assertGreater(plan.ambiguous, 0)

    def test_move_registers_associations_but_retains_source_when_safe_unlink_is_unavailable(self):
        source = self.write_source("replacement/file.png", b"moving")
        plan = build_organization_plan([self.item(source)], self.destination_root)
        destination = Path(plan.files[0].destination)
        observations = []

        def update_associations(files, mode):
            observations.append((mode, source.exists(), destination.is_file()))

        result = execute_organization_plan(
            plan, mode="move", approved_source_roots=[self.source_root],
            association_callback=update_associations,
        )
        self.assertEqual(observations, [("move", True, True)])
        self.assertTrue(source.is_file())
        self.assertEqual(destination.read_bytes(), b"moving")
        self.assertEqual(result["incomplete"], 1)
        journal = json.loads(Path(result["journal"]).read_text(encoding="utf-8"))
        self.assertEqual(journal["files"][0]["state"], "source_retained")
        self.assertTrue(Path(result["journal"]).is_file())

    def test_cancellation_and_association_failure_roll_back_staged_copy(self):
        source = self.write_source("replacement/file.png")
        cancelled_plan = build_organization_plan([self.item(source)], self.destination_root)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(OrganizationCancelled):
            execute_organization_plan(
                cancelled_plan, approved_source_roots=[self.source_root],
                cancel_event=cancel,
            )
        self.assertFalse(Path(cancelled_plan.files[0].destination).exists())
        self.assertTrue(source.is_file())

        failed_plan = build_organization_plan([self.item(source)], self.destination_root)

        def fail_update(_files, _mode):
            raise RuntimeError("simulated catalog failure")

        with self.assertRaisesRegex(
            OrganizationError, "simulated catalog failure.*safe removal is unavailable",
        ):
            execute_organization_plan(
                failed_plan, approved_source_roots=[self.source_root],
                association_callback=fail_update,
            )
        self.assertTrue(Path(failed_plan.files[0].destination).is_file())
        self.assertTrue(source.is_file())

    def test_overwrite_requires_explicit_destination_approval(self):
        source = self.write_source("replacement/file.png", b"replacement")
        plan = build_organization_plan([self.item(source)], self.destination_root)
        destination = Path(plan.files[0].destination)
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"existing")
        plan = build_organization_plan([self.item(source)], self.destination_root)
        result = execute_organization_plan(
            plan, approved_source_roots=[self.source_root],
            overwrite_destinations=[destination],
        )
        self.assertEqual(destination.read_bytes(), b"replacement")
        backup = Path(result["journal"]).parent / f"{Path(result['journal']).stem}-backup"
        self.assertEqual(next(backup.iterdir()).read_bytes(), b"existing")

    def test_interrupted_move_can_be_completed_without_losing_file(self):
        source = self.write_source("replacement/file.png", b"moving")
        destination = self.destination_root / "Game" / "file.png"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(source.read_bytes())
        journal = (
            self.destination_root / ".texture-organization-operations" / "interrupted.json"
        )
        journal.parent.mkdir(parents=True)
        journal.write_text(json.dumps({
            "version": 1, "mode": "move", "state": "associations_updated",
            "destination_root": str(self.destination_root), "files": [{
                "source": str(source), "destination": str(destination),
                "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "state": "copied", "created": True, "backup": "",
            }], "approved_source_roots": [str(self.source_root)],
        }), encoding="utf-8")
        result = recover_organization_operation(journal, action="complete")
        self.assertEqual(result["action"], "complete")
        self.assertTrue(source.is_file())
        self.assertTrue(destination.is_file())
        recovered = json.loads(journal.read_text(encoding="utf-8"))
        self.assertEqual(recovered["files"][0]["state"], "source_retained")

    def test_interrupted_install_is_rolled_back_without_removing_unrelated_file(self):
        source = self.write_source("replacement/file.png", b"moving")
        destination = self.destination_root / "Game" / "file.png"
        destination.parent.mkdir(parents=True)
        temporary = destination.with_name(".file.png.installing")
        temporary.write_bytes(source.read_bytes())
        destination.hardlink_to(temporary)
        journal = (
            self.destination_root / ".texture-organization-operations" / "interrupted.json"
        )
        journal.parent.mkdir(parents=True)
        journal.write_text(json.dumps({
            "version": 1, "mode": "copy", "state": "preparing",
            "destination_root": str(self.destination_root),
            "approved_source_roots": [str(self.source_root)],
            "files": [{
                "texture_id": "texture-1", "version_id": "version-1",
                "source": str(source), "destination": str(destination),
                "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "state": "installing", "created": True, "same_path": False,
                "temporary_path": str(temporary), "backup": "",
            }],
        }), encoding="utf-8")
        with self.assertRaisesRegex(OrganizationError, "safe removal is unavailable"):
            recover_organization_operation(journal, action="rollback")
        self.assertTrue(destination.is_file())
        self.assertTrue(temporary.is_file())
        self.assertTrue(source.is_file())
        recovered = json.loads(journal.read_text(encoding="utf-8"))
        self.assertEqual(recovered["state"], "recovery_required")

    def test_unlink_refuses_a_changed_source(self):
        source = self.write_source("replacement/file.png", b"original")
        signature, digest = texture_organization._stable_file_snapshot(source)
        source.write_bytes(b"externally changed")
        with self.assertRaisesRegex(OrganizationError, "changed immediately"):
            texture_organization._unlink_if_unchanged(source, signature, digest)
        self.assertEqual(source.read_bytes(), b"externally changed")

    def test_unlink_retains_source_replaced_after_verification(self):
        source = self.write_source("replacement/file.png", b"original")
        signature, digest = texture_organization._stable_file_snapshot(source)
        actual_snapshot = texture_organization._stable_file_snapshot

        def snapshot_then_replace(path):
            result = actual_snapshot(path)
            path.write_bytes(b"concurrent replacement")
            return result

        with mock.patch.object(
            texture_organization, "_stable_file_snapshot", side_effect=snapshot_then_replace,
        ):
            self.assertFalse(
                texture_organization._unlink_if_unchanged(source, signature, digest)
            )
        self.assertEqual(source.read_bytes(), b"concurrent replacement")

    def test_unlink_missing_source_is_not_reported_as_removed(self):
        source = self.write_source("replacement/file.png", b"original")
        signature, digest = texture_organization._stable_file_snapshot(source)
        source.unlink()
        with self.assertRaises(FileNotFoundError):
            texture_organization._unlink_if_unchanged(source, signature, digest)
        self.assertFalse(source.exists())

    def test_invalid_filename_and_symlink_sources_are_flagged(self):
        reserved = self.write_source("CON.png", b"reserved")
        plan = build_organization_plan([self.item(reserved)], self.destination_root)
        self.assertEqual(plan.files[0].status, "unsafe")

        actual = self.write_source("real.png")
        link = self.source_root / "link.png"
        try:
            link.symlink_to(actual)
        except OSError:
            self.skipTest("Symlinks are unavailable on this platform.")
        linked_plan = build_organization_plan([self.item(link)], self.destination_root)
        self.assertEqual(linked_plan.files[0].status, "unsafe")

    def catalog_record(self, source: Path, texture_id: str = "catalog-texture"):
        return {
            "id": texture_id,
            "game": "Catalog Game",
            "game_serial": "SLUS-22222",
            "executable_crc": "ABCDEF01",
            "region": "US",
            "revision": "1.0",
            "path": str(source),
            "file_name": source.name,
            "pcsx2_identifier": source.stem,
            "pcsx2_identifier_explicit": True,
            "file_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "source_kind": "replacement",
            "description": "Documented texture",
            "tags": ["environment", "forest"],
        }

    def test_catalog_copy_registers_new_version_and_keeps_source_and_fingerprints(self):
        source = self.write_source("flat/00000000ABCDEF01.png", b"catalog texture")
        catalog_path = self.root / "copy.sqlite"
        with SQLiteCatalog(catalog_path) as catalog:
            catalog.import_records([self.catalog_record(source)])
            original_version = catalog.file_versions("catalog-texture")[0]
            with catalog.transaction() as connection:
                catalog._insert_image_fingerprint(
                    connection, "catalog-texture", {
                        "algorithm": "phash64", "version": 1,
                        "digest": "0123456789abcdef",
                        "image_role": "replacement", "width": 16, "height": 16,
                    }, file_version_id=original_version["id"],
                )
            items, total = catalog.organization_page(
                texture_ids=["catalog-texture"],
            )
            self.assertEqual(total, 1)
            plan = build_organization_plan(items, self.destination_root)
            execute_organization_plan(
                plan, approved_source_roots=[self.source_root],
                association_callback=catalog.apply_organization_associations,
            )
            versions = catalog.file_versions("catalog-texture")
            self.assertEqual(len(versions), 2)
            self.assertTrue(source.is_file())
            self.assertTrue(any(item["is_preferred"] for item in versions))
            self.assertEqual(
                catalog.connection.execute(
                    """SELECT COUNT(*) FROM image_fingerprints
                       WHERE texture_id='catalog-texture' AND file_version_id=?""",
                    (original_version["id"],),
                ).fetchone()[0],
                2,
            )
            copied_version = next(item for item in versions if not item["is_preferred"])
            self.assertEqual(
                catalog.connection.execute(
                    """SELECT COUNT(*) FROM image_fingerprints
                       WHERE texture_id='catalog-texture' AND file_version_id=?""",
                    (copied_version["id"],),
                ).fetchone()[0],
                2,
            )
            repeated_items, _ = catalog.organization_page(
                texture_ids=["catalog-texture"],
            )
            repeated_plan = build_organization_plan(
                repeated_items, self.destination_root,
            )
            self.assertTrue(all(item.status == "identical" for item in repeated_plan.files))
            execute_organization_plan(
                repeated_plan, approved_source_roots=[self.source_root],
                association_callback=catalog.apply_organization_associations,
            )
            self.assertEqual(len(catalog.file_versions("catalog-texture")), 2)
            manifest = self.root / "copy-manifest.json"
            catalog.export_manifest(manifest, texture_ids=["catalog-texture"])
            self.assertNotIn(str(source), manifest.read_text(encoding="utf-8"))
            self.assertNotIn(str(self.destination_root), manifest.read_text(encoding="utf-8"))

    def test_catalog_move_rebinds_only_the_moved_version(self):
        source = self.write_source("flat/00000000ABCDEF02.png", b"move me")
        untouched = self.write_source("flat/00000000ABCDEF03.png", b"other version")
        catalog_path = self.root / "move.sqlite"
        with SQLiteCatalog(catalog_path) as catalog:
            catalog.import_records([
                self.catalog_record(source, "move-texture"),
                self.catalog_record(untouched, "untouched-texture"),
            ])
            original_version_id = catalog.file_versions("move-texture")[0]["id"]
            items, _ = catalog.organization_page(texture_ids=["move-texture"])
            plan = build_organization_plan(items, self.destination_root)
            execute_organization_plan(
                plan, mode="move", approved_source_roots=[self.source_root],
                association_callback=catalog.apply_organization_associations,
            )
            current = catalog.get_texture("move-texture")
            versions = catalog.file_versions("move-texture")
            self.assertTrue(source.is_file())
            self.assertEqual(Path(current["path"]), Path(plan.files[0].destination))
            self.assertEqual(len(versions), 1)
            self.assertEqual(versions[0]["id"], original_version_id)
            self.assertEqual(Path(versions[0]["local_path"]), Path(plan.files[0].destination))
            self.assertTrue(untouched.is_file())
            self.assertEqual(
                catalog.get_texture("untouched-texture")["path"], str(untouched),
            )

    def test_move_to_existing_catalog_version_preserves_history_without_active_stale_paths(self):
        source = self.write_source("flat/00000000ABCDEF05.png", b"same bytes")
        with SQLiteCatalog(self.root / "existing-destination.sqlite") as catalog:
            catalog.import_records([self.catalog_record(source, "existing-destination")])
            items, _ = catalog.organization_page(
                texture_ids=["existing-destination"],
            )
            first_plan = build_organization_plan(items, self.destination_root)
            execute_organization_plan(
                first_plan, approved_source_roots=[self.source_root],
                association_callback=catalog.apply_organization_associations,
            )
            old_version_id = next(
                item["id"] for item in catalog.file_versions("existing-destination")
                if item["local_path"] == str(source)
            )
            with catalog.transaction() as connection:
                connection.execute(
                    """INSERT INTO atlas_regions(
                           id,texture_id,file_version_id,image_role,layout_sha256,
                           reference_width,reference_height,x_norm,y_norm,width_norm,
                           height_norm,pixel_x,pixel_y,pixel_width,pixel_height,name
                       ) VALUES('region-1','existing-destination',?,'replacement',
                                'layout-hash',8,8,0,0,0.5,0.5,0,0,4,4,'Region')""",
                    (old_version_id,),
                )
                connection.execute(
                    """INSERT INTO atlas_region_revisions(
                           region_id,revision,payload_json
                       ) VALUES('region-1',1,'{}')"""
                )
            all_versions, _ = catalog.organization_page(
                texture_ids=["existing-destination"],
            )
            move_plan = build_organization_plan(
                all_versions, self.destination_root,
            )
            execute_organization_plan(
                move_plan, mode="move", approved_source_roots=[self.source_root],
                association_callback=catalog.apply_organization_associations,
            )
            versions = catalog.file_versions("existing-destination")
            historical = next(item for item in versions if item["id"] == old_version_id)
            preferred = next(item for item in versions if item["is_preferred"])
            self.assertTrue(source.is_file())
            self.assertFalse(historical["available"])
            self.assertTrue(preferred["available"])
            self.assertEqual(
                Path(preferred["local_path"]),
                Path(move_plan.files[0].destination),
            )
            region = catalog.connection.execute(
                "SELECT file_version_id FROM atlas_regions WHERE id='region-1'"
            ).fetchone()
            self.assertEqual(region["file_version_id"], preferred["id"])
            self.assertEqual(
                catalog.connection.execute(
                    "SELECT COUNT(*) FROM atlas_region_revisions WHERE region_id='region-1'"
                ).fetchone()[0],
                1,
            )

    def test_catalog_organization_page_includes_nested_classification_metadata(self):
        source = self.write_source("flat/00000000ABCDEF04.png")
        with SQLiteCatalog(self.root / "metadata.sqlite") as catalog:
            catalog.import_records([self.catalog_record(source, "metadata-texture")])
            root_category = catalog.add_category("World")
            child_category = catalog.add_category("Forest", parent_id=root_category)
            catalog.set_texture_category("metadata-texture", child_category)
            with catalog.transaction() as connection:
                connection.execute(
                    """INSERT INTO entities(id,entity_type_id,name)
                       VALUES('entity-parent','builtin:location','World')"""
                )
                connection.execute(
                    """INSERT INTO entities(id,entity_type_id,name)
                       VALUES('entity-child','builtin:location','Clearing')"""
                )
                connection.execute(
                    """INSERT INTO entity_relation_types(name,hierarchical,is_custom)
                       VALUES('contains',1,0)
                       ON CONFLICT(name) DO UPDATE SET hierarchical=1"""
                )
                connection.execute(
                    """INSERT INTO entity_relationships(
                           source_entity_id,target_entity_id,relation_type
                       ) VALUES('entity-child','entity-parent','contains')"""
                )
                role_id = connection.execute(
                    "SELECT id FROM texture_roles WHERE name='Ground'"
                ).fetchone()["id"]
                connection.execute(
                    """INSERT INTO texture_entity_associations(
                           id,texture_id,entity_id,role_id,usage_context,
                           confirmation_status,metadata_json
                       ) VALUES('association-1','metadata-texture','entity-child',?,
                               'Interior','confirmed','{}')""",
                    (role_id,),
                )
            items, _ = catalog.organization_page(texture_ids=["metadata-texture"])
            item = items[0]
            self.assertEqual(item["categories"], [["World", "Forest"]])
            self.assertEqual(item["entities"], [["World", "Clearing"]])
            self.assertEqual(item["roles"], ["Ground"])
            self.assertEqual(item["usage_contexts"], ["Interior"])
            self.assertEqual(item["tags"], ["environment", "forest"])

    def test_directory_scoped_catalog_page_is_sql_paginated(self):
        inside = self.write_source("folder/inside.png", b"in")
        self.write_source("elsewhere/outside.png", b"out")
        with SQLiteCatalog(self.root / "directory.sqlite") as catalog:
            catalog.import_records([
                self.catalog_record(inside, "inside"),
                self.catalog_record(self.source_root / "elsewhere/outside.png", "outside"),
            ])
            items, total = catalog.organization_page(
                source_directory=self.source_root / "folder", limit=1, offset=0,
            )
            self.assertEqual(total, 1)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], "inside")

    def test_selected_texture_search_filters_before_pagination(self):
        paths = [
            self.write_source(f"selected/{name}.png", name.encode())
            for name in ("no-match", "needle-late", "needle-last")
        ]
        records = [
            self.catalog_record(path, texture_id)
            for path, texture_id in zip(paths, ("other", "match-late", "match-last"))
        ]
        records[1]["description"] = "A needle in the description"
        records[2]["description"] = "Another needle"
        with SQLiteCatalog(self.root / "selected-search.sqlite") as catalog:
            catalog.import_records(records)
            first_page, total = catalog.organization_page(
                texture_ids=["other", "match-late", "match-last"],
                query="needle", limit=1, offset=0,
            )
            second_page, second_total = catalog.organization_page(
                texture_ids=["other", "match-late", "match-last"],
                query="needle", limit=1, offset=1,
            )
            self.assertEqual(total, 2)
            self.assertEqual(second_total, 2)
            self.assertEqual([item["id"] for item in first_page], ["match-late"])
            self.assertEqual([item["id"] for item in second_page], ["match-last"])

    def test_local_directory_search_filters_scope_and_counts_before_pagination(self):
        paths = [
            self.write_source("review/match-one.png", b"one"),
            self.write_source("review/no-match.png", b"two"),
            self.write_source("review/match-two.png", b"three"),
            self.write_source("elsewhere/outside-match.png", b"four"),
        ]
        records = [
            self.catalog_record(path, texture_id)
            for path, texture_id in zip(
                paths, ("inside-one", "inside-other", "inside-two", "outside"),
            )
        ]
        records[0]["description"] = "needle one"
        records[2]["description"] = "needle two"
        records[3]["description"] = "needle outside"
        with SQLiteCatalog(self.root / "directory-search.sqlite") as catalog:
            catalog.import_records(records)
            first_page, total = catalog.organization_page(
                source_directory=self.source_root / "review",
                query="needle", limit=1, offset=0,
            )
            second_page, second_total = catalog.organization_page(
                source_directory=self.source_root / "review",
                query="needle", limit=1, offset=1,
            )
            self.assertEqual(total, 2)
            self.assertEqual(second_total, 2)
            self.assertEqual([item["id"] for item in first_page], ["inside-one"])
            self.assertEqual([item["id"] for item in second_page], ["inside-two"])


if __name__ == "__main__":
    unittest.main()

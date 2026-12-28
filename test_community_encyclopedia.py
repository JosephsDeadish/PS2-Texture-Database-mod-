from contextlib import contextmanager
import hashlib
import os
import tkinter as tk
from tkinter import ttk
import unittest
from pathlib import Path
import shutil
import tempfile
import uuid
from unittest.mock import Mock, patch

from PIL import Image

import app
from app import TextureDatabaseApp
from database import SQLiteCatalog


def logical_snapshot(catalog):
    table_names = [
        row["name"] for row in catalog.connection.execute(
            """SELECT name FROM sqlite_master
               WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"""
        )
    ]
    return {
        table: tuple(
            tuple(row) for row in catalog.connection.execute(f'SELECT * FROM "{table}"')
        )
        for table in table_names
    }


class CommunityEncyclopediaMergeTests(unittest.TestCase):
    def setUp(self):
        self.current = SQLiteCatalog(":memory:")
        self.incoming = SQLiteCatalog(":memory:")
        # Keep SQLite in-memory while giving merge_from distinct catalog identities.
        self.current.filename = "independent-current-memory-catalog"
        self.incoming.filename = "independent-incoming-memory-catalog"
        self.addCleanup(self.incoming.close)
        self.addCleanup(self.current.close)

    @staticmethod
    def texture_record(texture_id, filename, identifier, **overrides):
        record = {
            "id": texture_id,
            "game": "Community Test Game",
            "game_serial": "SLUS-12345",
            "file_name": filename,
            "pcsx2_identifier": identifier,
            "pcsx2_identifier_explicit": True,
            "description": "Stone wall",
            "tags": ["stone", "wall"],
            "path": "",
            "related": [],
        }
        record.update(overrides)
        return record

    @staticmethod
    def logical_snapshot(catalog):
        return logical_snapshot(catalog)

    def build_encyclopedia_contributions(self):
        shared_current = self.texture_record(
            "current-shared", "shared-wall.png", "shared-wall-target",
            path="/local/catalog/shared-wall.png",
        )
        shared_incoming = self.texture_record(
            "incoming-shared", "shared-wall.png", "shared-wall-target",
            path="/source/private/shared-wall.png",
        )
        self.current.import_records([shared_current])
        self.incoming.import_records([
            shared_incoming,
            self.texture_record(
                "incoming-interior-texture", "interior-wall.png", "interior-wall-target",
                path="/source/private/interior-wall.png",
            ),
        ])

        self.current.register_contributor("local-curator", "Local Curator")
        self.current_entity = self.current.create_entity(
            "The Keep",
            "Other",
            description="Recipient's established description",
            aliases=("Old Keep",),
            game_identity=("serial", "SLUS-12345"),
            confirmation_status="confirmed",
            contributor_id="local-curator",
        )

        self.incoming.register_contributor("community-curator", "Community Curator")
        incoming_keep = self.incoming.create_entity(
            "The Keep",
            "Other",
            description="An independently cataloged keep",
            aliases=("Stone Keep",),
            game_identity=("serial", "SLUS-12345"),
            confirmation_status="suggested",
            contributor_id="community-curator",
        )
        incoming_alternate_identity = self.incoming.create_entity(
            "The Keep",
            "Other",
            description="A separately cataloged interpretation",
            aliases=("Second Keep",),
            game_identity=("serial", "SLUS-12345"),
            confirmation_status="suggested",
            contributor_id="community-curator",
        )
        interior = self.incoming.create_entity(
            "Keep interior",
            "Other",
            description="The inner stone hall",
            game_identity=("serial", "SLUS-12345"),
            confirmation_status="confirmed",
            contributor_id="community-curator",
        )
        exterior = self.incoming.create_entity(
            "Keep exterior",
            "Other",
            description="The outer stone wall",
            game_identity=("serial", "SLUS-12345"),
            confirmation_status="confirmed",
            contributor_id="community-curator",
        )
        category = self.incoming.add_category(
            "Architecture", description="Built structures",
        )
        subcategory = self.incoming.add_category(
            "Stonework", parent_id=category, description="Stone surfaces",
        )
        self.incoming.assign_entity_category(incoming_keep, category)
        self.incoming.assign_entity_category(interior, subcategory)
        self.incoming.assign_entity_category(exterior, subcategory)
        self.incoming.add_entity_relationship(
            incoming_keep, interior, "contains",
            metadata={"evidence": "interior plan"},
        )
        self.incoming.add_entity_relationship(
            incoming_keep, exterior, "contains",
            metadata={"evidence": "exterior photograph"},
        )

        self.incoming.associate_texture(
            "incoming-shared", incoming_keep, role="Masonry",
            usage_context="exterior", confirmation_status="confirmed",
            metadata={"surface": "outer wall"}, contributor_id="community-curator",
        )
        self.incoming.associate_texture(
            "incoming-shared", interior, role="Wall surface",
            usage_context="interior", confirmation_status="confirmed",
            metadata={"surface": "inner hall"}, contributor_id="community-curator",
        )
        self.incoming.associate_texture(
            "incoming-shared", exterior, role="Wall surface",
            usage_context="exterior", confirmation_status="suggested",
            metadata={"surface": "outer face"}, contributor_id="community-curator",
        )
        self.incoming.associate_texture(
            "incoming-interior-texture", interior, role="Wall surface",
            usage_context="interior", confirmation_status="confirmed",
            metadata={"placement": "north wall"}, contributor_id="community-curator",
        )
        self.incoming.set_texture_category(
            "incoming-shared", subcategory,
            confirmation_status="confirmed", contributor_id="community-curator",
        )
        self.incoming.set_texture_category(
            "incoming-interior-texture", subcategory,
            confirmation_status="suggested", contributor_id="community-curator",
        )
        self.incoming.record_revision(
            "incoming-shared", {"note": "Shared masonry texture submitted"},
            contributor_id="community-curator", moderation_status="accepted",
        )
        return {
            "incoming_keep": incoming_keep,
            "incoming_alternate_identity": incoming_alternate_identity,
            "interior": interior,
            "exterior": exterior,
            "category": category,
            "subcategory": subcategory,
            "shared_current": "current-shared",
            "shared_incoming": "incoming-shared",
        }

    def test_merge_maps_independent_entities_and_preserves_classification_and_provenance(self):
        identities = self.build_encyclopedia_contributions()
        source_before = self.logical_snapshot(self.incoming)
        source_paths = {
            texture_id: self.incoming.get_texture(texture_id)["path"]
            for texture_id in ("incoming-shared", "incoming-interior-texture")
        }

        comparison = self.current.compare(self.incoming)
        encyclopedia = comparison["encyclopedia"]
        self.assertEqual(encyclopedia["ambiguous_count"], 2)
        self.assertEqual(
            {entry["incoming_id"] for entry in encyclopedia["ambiguous"]},
            {identities["incoming_keep"], identities["incoming_alternate_identity"]},
        )
        self.assertEqual(encyclopedia["new_count"], 2)

        choices = {
            identities["incoming_keep"]: {
                "action": "keep",
                "target_id": self.current_entity,
            },
            identities["incoming_alternate_identity"]: {"action": "add"},
        }
        first_counts = self.current.merge_from(
            self.incoming, entity_choices=choices,
        )

        self.assertEqual(first_counts["added"], 1)
        self.assertEqual(first_counts["unresolved"], 0)
        self.assertEqual(
            self.current.get_entity(self.current_entity)["description"],
            "Recipient's established description",
        )
        self.assertEqual(
            self.current.get_entity(identities["incoming_alternate_identity"])["description"],
            "A separately cataloged interpretation",
        )
        self.assertEqual(
            self.current.get_texture("current-shared")["path"],
            "/local/catalog/shared-wall.png",
        )
        self.assertEqual(
            self.current.get_texture("incoming-interior-texture")["path"],
            "",
        )
        self.assertEqual(
            {entity["name"] for entity in self.current.get_entity(self.current_entity)["relationships"]},
            {"Keep interior", "Keep exterior"},
        )
        relationship_metadata = self.current.connection.execute(
            """SELECT metadata_json FROM entity_relationships
               WHERE source_entity_id=? AND target_entity_id=? AND relation_type='contains'""",
            (self.current_entity, identities["interior"]),
        ).fetchone()
        self.assertIn("interior plan", relationship_metadata["metadata_json"])
        self.assertCountEqual(
            self.current.get_entity(self.current_entity)["aliases"],
            ["Old Keep", "Stone Keep"],
        )

        interior = self.current.get_entity(identities["interior"])
        exterior = self.current.get_entity(identities["exterior"])
        self.assertEqual(interior["categories"][0]["name"], "Stonework")
        self.assertEqual(exterior["categories"][0]["name"], "Stonework")
        self.assertEqual(
            self.current.entity_texture_contexts(identities["interior"]),
            ["interior"],
        )
        self.assertEqual(
            self.current.entity_texture_contexts(identities["exterior"]),
            ["exterior"],
        )
        interior_rows, interior_count = self.current.query_entity_textures(
            identities["interior"], usage_context="interior",
        )
        self.assertEqual(interior_count, 2)
        self.assertEqual(
            {row["id"] for row in interior_rows},
            {"current-shared", "incoming-interior-texture"},
        )
        shared_links = self.current.texture_entities("current-shared")
        self.assertEqual(
            {row["name"] for row in shared_links},
            {"The Keep", "Keep interior", "Keep exterior"},
        )
        self.assertEqual(
            {row["role"] for row in shared_links},
            {"Masonry", "Wall surface"},
        )

        category_ids = {
            row["name"]: row["id"] for row in self.current.categories()
        }
        self.assertIn("Architecture", category_ids)
        stonework = next(
            row for row in self.current.categories() if row["name"] == "Stonework"
        )
        self.assertEqual(stonework["parent_id"], category_ids["Architecture"])
        self.assertEqual(
            tuple(self.current.connection.execute(
                """SELECT c.name,tc.confirmation_status,tc.contributor_id
                   FROM texture_categories tc JOIN categories c ON c.id=tc.category_id
                   WHERE tc.texture_id='current-shared'"""
            ).fetchone()),
            ("Stonework", "confirmed", "community-curator"),
        )
        association = self.current.connection.execute(
            """SELECT confirmation_status,contributor_id,metadata_json
               FROM texture_entity_associations
               WHERE texture_id='current-shared' AND entity_id=? AND usage_context='interior'""",
            (identities["interior"],),
        ).fetchone()
        self.assertEqual(association["confirmation_status"], "confirmed")
        self.assertEqual(association["contributor_id"], "community-curator")
        self.assertIn("inner hall", association["metadata_json"])
        revisions = self.current.revision_history("current-shared")
        self.assertEqual(
            [(revision["contributor_id"], revision["moderation_status"])
             for revision in revisions],
            [("community-curator", "accepted")],
        )
        entity_revision = self.current.connection.execute(
            """SELECT contributor_id FROM entity_revisions
               WHERE entity_id=? ORDER BY revision DESC LIMIT 1""",
            (identities["interior"],),
        ).fetchone()
        self.assertEqual(entity_revision["contributor_id"], "community-curator")

        first_association_count = self.current.connection.execute(
            "SELECT COUNT(*) FROM texture_entity_associations"
        ).fetchone()[0]
        first_entity_revision_count = self.current.connection.execute(
            "SELECT COUNT(*) FROM entity_revisions"
        ).fetchone()[0]
        destination_after_first_merge = self.logical_snapshot(self.current)
        second_counts = self.current.merge_from(self.incoming)
        self.assertEqual(second_counts["added"], 0)
        self.assertEqual(second_counts["unresolved"], 0)
        self.assertEqual(
            self.current.connection.execute(
                "SELECT COUNT(*) FROM texture_entity_associations"
            ).fetchone()[0],
            first_association_count,
        )
        self.assertEqual(
            self.current.connection.execute(
                "SELECT COUNT(*) FROM entity_revisions"
            ).fetchone()[0],
            first_entity_revision_count,
        )
        self.assertEqual(
            self.logical_snapshot(self.current),
            destination_after_first_merge,
        )
        self.assertEqual(self.logical_snapshot(self.incoming), source_before)
        self.assertEqual(
            {texture_id: self.incoming.get_texture(texture_id)["path"]
             for texture_id in source_paths},
            source_paths,
        )

    def test_entity_identity_mappings_are_scoped_to_the_source_catalog(self):
        target = self.current
        first_source = self.incoming
        target_entity = target.create_entity("Shared identity", "Other")
        source_entity = first_source.create_entity(
            "Shared identity", "Other", description="First source interpretation"
        )
        target.merge_from(first_source, entity_choices={
            source_entity: {"action": "keep", "target_id": target_entity},
        })
        saved = target.connection.execute(
            "SELECT source_entity_id,target_entity_id FROM entity_identity_mappings"
        ).fetchone()
        self.assertEqual(
            saved["source_entity_id"],
            f"{first_source._catalog_identity()}:{source_entity}",
        )

        unrelated_source = SQLiteCatalog(":memory:")
        self.addCleanup(unrelated_source.close)
        unrelated_source_id = source_entity
        entity_type_id = unrelated_source.connection.execute(
            "SELECT id FROM entity_types WHERE name='Other'"
        ).fetchone()["id"]
        unrelated_source.connection.execute(
            """INSERT INTO entities(
                   id,entity_type_id,name,description,confirmation_status,metadata_json
               ) VALUES(?,?,?,'Unrelated source data','unverified','{}')""",
            (unrelated_source_id, entity_type_id, "Shared identity"),
        )
        unrelated_source._refresh_entity_search(
            unrelated_source.connection, unrelated_source_id
        )
        with self.assertRaisesRegex(ValueError, "Unresolved encyclopedia entity"):
            target.merge_from(unrelated_source)

    def test_comparison_previews_contributor_remapping_and_merge_preserves_attribution(self):
        self.current.register_contributor("curator", "Local Curator")
        incoming_name = "Community Curator /home/community/curator"
        normalized_name = "Community Curator [local path omitted]"
        self.incoming.register_contributor("curator", incoming_name)
        self.incoming.import_records([
            self.texture_record("community-texture", "community.png", "community-target"),
        ])
        entity_id = self.incoming.create_entity(
            "Community building", "Building", contributor_id="curator",
        )
        self.incoming.associate_texture(
            "community-texture", entity_id, role="Wall",
            contributor_id="curator", confirmation_status="suggested",
        )
        current_before = self.logical_snapshot(self.current)
        incoming_before = self.logical_snapshot(self.incoming)

        preview = self.current.compare(self.incoming)["encyclopedia"]
        expected_id = "curator:" + hashlib.sha256(normalized_name.encode()).hexdigest()[:12]
        self.assertEqual(preview["source_contributor_count"], 1)
        self.assertEqual(preview["contributor_conflict_count"], 1)
        self.assertEqual(preview["contributor_conflicts"], [{
            "incoming_id": "curator",
            "current_display_name": "Local Curator",
            "incoming_display_name": normalized_name,
            "mapped_id": expected_id,
            "mapping_conflicts": False,
            "incoming_id_collision": False,
        }])
        self.assertEqual(self.logical_snapshot(self.current), current_before)
        self.assertEqual(self.logical_snapshot(self.incoming), incoming_before)

        self.current.merge_from(self.incoming)
        self.assertEqual(
            self.current.get_entity(entity_id)["contributor_id"], expected_id,
        )
        association = self.current.connection.execute(
            """SELECT contributor_id FROM texture_entity_associations
               WHERE texture_id='community-texture' AND entity_id=?""",
            (entity_id,),
        ).fetchone()
        self.assertEqual(association["contributor_id"], expected_id)
        self.assertEqual(self.logical_snapshot(self.incoming), incoming_before)

    def test_comparison_flags_contributor_remap_collision_before_atomic_merge_rejection(self):
        self.current.register_contributor("curator", "Local Curator")
        self.incoming.register_contributor("curator", "Community Curator")
        mapped_id = "curator:" + hashlib.sha256(
            b"Community Curator"
        ).hexdigest()[:12]
        self.incoming.register_contributor(mapped_id, "Another Contributor")
        self.incoming.import_records([
            self.texture_record("unsafe-texture", "unsafe.png", "unsafe-target"),
        ])
        entity_id = self.incoming.create_entity(
            "Unsafe building", "Building", contributor_id="curator",
        )
        self.current.register_contributor(mapped_id, "Unrelated Contributor")
        current_before = self.logical_snapshot(self.current)

        preview = self.current.compare(self.incoming)["encyclopedia"]
        self.assertTrue(preview["contributor_conflicts"][0]["mapping_conflicts"])
        self.assertTrue(preview["contributor_conflicts"][0]["incoming_id_collision"])
        self.assertEqual(preview["contributor_conflicts"][0]["mapped_id"], mapped_id)
        with self.assertRaisesRegex(ValueError, "Contributor identity collision"):
            self.current.merge_from(self.incoming)
        self.assertEqual(self.logical_snapshot(self.current), current_before)
        self.assertIsNone(self.current.get_texture("unsafe-texture"))
        self.assertIsNone(self.current.get_entity(entity_id))

    def test_entity_comparison_supports_bounded_offset_pages(self):
        for index in range(55):
            entity_id = self.current.create_entity(f"Entity {index}", "Other")
            source_type = self.incoming.connection.execute(
                "SELECT id FROM entity_types WHERE name='Other'"
            ).fetchone()["id"]
            self.incoming.connection.execute(
                """INSERT INTO entities(
                       id,entity_type_id,name,description,confirmation_status,metadata_json
                   ) VALUES(?,?,?,'Incoming description','unverified','{}')""",
                (entity_id, source_type, f"Entity {index}"),
            )
            self.incoming._refresh_entity_search(self.incoming.connection, entity_id)

        first = self.current.compare(self.incoming, detail_limit=10, detail_offset=0)
        second = self.current.compare(self.incoming, detail_limit=10, detail_offset=10)
        self.assertEqual(first["encyclopedia"]["different_count"], 55)
        self.assertEqual(len(first["encyclopedia"]["differences"]), 10)
        self.assertTrue(first["encyclopedia"]["has_more_conflicts"])
        self.assertEqual(len(second["encyclopedia"]["differences"]), 10)
        first_ids = {
            entry["incoming_id"] for entry in first["encyclopedia"]["differences"]
        }
        second_ids = {
            entry["incoming_id"] for entry in second["encyclopedia"]["differences"]
        }
        self.assertFalse(first_ids & second_ids)

    def test_entity_conflict_accepts_selected_fields_and_combines_compatible_metadata(self):
        target_id = self.current.create_entity(
            "Field resolution", "Other", description="Existing description",
            metadata={"local": "kept"},
        )
        entity_type_id = self.incoming.connection.execute(
            "SELECT id FROM entity_types WHERE name='Other'"
        ).fetchone()["id"]
        self.incoming.connection.execute(
            """INSERT INTO entities(
                   id,entity_type_id,name,description,confirmation_status,metadata_json
               ) VALUES(?,?,?,'Incoming description','suggested','{\"remote\":\"added\"}')""",
            (target_id, entity_type_id, "Field resolution"),
        )
        self.incoming._refresh_entity_search(self.incoming.connection, target_id)

        self.current.merge_from(self.incoming, entity_choices={
            target_id: {
                "action": "update",
                "target_id": target_id,
                "fields": {
                    "description": "incoming",
                    "metadata_json": "combine",
                },
            },
        })

        entity = self.current.get_entity(target_id, include_relationships=False)
        self.assertEqual(entity["description"], "Incoming description")
        self.assertEqual(entity["metadata"], {"local": "kept", "remote": "added"})
        revision = self.current.connection.execute(
            "SELECT payload_json FROM entity_revisions WHERE entity_id=?",
            (target_id,),
        ).fetchone()
        self.assertIsNotNone(revision)

    def test_unresolved_entity_conflict_rolls_back_prior_texture_and_vocabulary_changes(self):
        self.current.import_records([
            self.texture_record("local-texture", "local.png", "local-target"),
        ])
        self.incoming.import_records([
            self.texture_record(
                "incoming-texture", "incoming.png", "incoming-target",
                folder="New community folder",
            ),
        ])
        self.current.create_entity("The Keep", "Other", description="Local identity")
        self.incoming.register_contributor("incoming-curator", "Incoming Curator")
        self.incoming.create_entity(
            "The Keep", "Other", description="Conflicting independent identity",
            contributor_id="incoming-curator",
        )
        self.incoming.add_category("New community category")
        source_before = self.logical_snapshot(self.incoming)
        texture_count_before = self.current.table_count("textures")
        category_count_before = self.current.connection.execute(
            "SELECT COUNT(*) FROM categories"
        ).fetchone()[0]
        folder_names_before = self.current.folders()

        with self.assertRaisesRegex(ValueError, "Unresolved encyclopedia entity"):
            self.current.merge_from(self.incoming)

        self.assertEqual(self.current.table_count("textures"), texture_count_before)
        self.assertEqual(
            self.current.connection.execute("SELECT COUNT(*) FROM categories").fetchone()[0],
            category_count_before,
        )
        self.assertEqual(self.current.folders(), folder_names_before)
        self.assertIsNone(self.current.get_texture("incoming-texture"))
        self.assertEqual(
            self.current.connection.execute("SELECT COUNT(*) FROM contributors").fetchone()[0],
            0,
        )
        self.assertEqual(self.logical_snapshot(self.incoming), source_before)


class EncyclopediaHierarchyQueryTests(unittest.TestCase):
    def setUp(self):
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)

    def test_representative_is_release_scoped_and_follows_only_nested_hierarchy(self):
        with tempfile.TemporaryDirectory(dir=".") as directory:
            local_a = Path(directory) / "a.png"
            local_b = Path(directory) / "b.png"
            local_a.write_bytes(b"local a")
            local_b.write_bytes(b"local b")
            self.catalog.import_records([
                {"id": "0-missing", "game": "Game", "game_serial": "SLUS-11111",
                 "region": "NTSC-U", "path": str(Path(directory) / "missing.png"),
                 "file_name": "missing.png", "pcsx2_identifier": "missing",
                 "related": []},
                {"id": "a", "game": "Game", "game_serial": "SLUS-11111",
                 "region": "NTSC-U", "path": str(local_a), "file_name": "a.png",
                 "pcsx2_identifier": "same-target", "related": []},
                {"id": "b", "game": "Game", "game_serial": "SLUS-11111",
                 "region": "PAL", "path": str(local_b), "file_name": "b.png",
                 "pcsx2_identifier": "same-target", "related": []},
            ])
            releases = {row["region"]: row["id"] for row in
                        self.catalog.connection.execute("SELECT id,region FROM games")}
            root = self.catalog.create_entity("Building", "Building")
            child = self.catalog.create_entity("Room", "Room")
            nearby = self.catalog.create_entity("Nearby", "Room")
            with self.catalog.transaction() as connection:
                for entity in (root, child, nearby):
                    for release in releases.values():
                        connection.execute(
                            "INSERT INTO entity_games(entity_id,game_id) VALUES(?,?)",
                            (entity, release),
                        )
            self.catalog.add_entity_relationship(child, root, "part of")
            self.catalog.add_entity_relationship(nearby, root, "near")
            category = self.catalog.add_category("World")
            nested = self.catalog.add_category("Buildings", parent_id=category)
            self.catalog.assign_entity_category(root, nested)
            self.catalog.associate_texture("0-missing", child)
            self.catalog.associate_texture("a", child)
            self.catalog.associate_texture("b", nearby)
            for kind, identifier in (("entity_id", root), ("category_id", category)):
                self.assertEqual(
                    self.catalog.encyclopedia_representative_texture(
                        releases["NTSC-U"], **{kind: identifier},
                    )["id"], "a",
                )
                self.assertIsNone(self.catalog.encyclopedia_representative_texture(
                    releases["PAL"], **{kind: identifier},
                ))
            self.catalog.set_texture_category("b", nested)
            self.assertEqual(self.catalog.encyclopedia_representative_texture(
                releases["PAL"], category_id=category,
            )["id"], "b")
            local_a.unlink()
            self.assertIsNone(self.catalog.encyclopedia_representative_texture(
                releases["NTSC-U"], entity_id=root,
            ))
            for kwargs in ({}, {"category_id": category, "entity_id": root}):
                with self.assertRaises(ValueError):
                    self.catalog.encyclopedia_representative_texture(releases["PAL"], **kwargs)

    def test_texture_evidence_pages_preserve_exact_links_and_atlas_status(self):
        self.catalog.import_records([
            {"id": "evidence", "game": "Game", "file_name": "a.png",
             "pcsx2_identifier": "a", "related": []},
            {"id": "other", "game": "Game", "file_name": "b.png",
             "pcsx2_identifier": "b", "related": []},
        ])
        first = self.catalog.create_entity("Room", "Room")
        second = self.catalog.create_entity("Room", "Room")
        self.catalog.associate_texture(
            "evidence", first, role="Wall", usage_context="Interior",
            confirmation_status="suggested",
        )
        self.catalog.associate_texture(
            "other", first, role="Wall", confirmation_status="confirmed",
        )
        region_id = self.catalog.create_atlas_region(
            "evidence", name="Window", reference_width=16, reference_height=16,
            x=0, y=0, width=8, height=8,
            entity_associations=[{
                "entity_id": second, "role": "Window",
                "usage_context": "Exterior", "confirmation_status": "unverified",
            }],
        )
        self.catalog.update_atlas_region(region_id, visible=False)
        first_page, count = self.catalog.texture_entity_evidence_page("evidence", limit=1)
        next_page, next_count = self.catalog.texture_entity_evidence_page(
            "evidence", limit=1, offset=1,
        )
        self.assertEqual((count, next_count), (2, 2))
        rows = first_page + next_page
        self.assertEqual({row["entity_id"] for row in rows}, {first, second})
        direct = next(row for row in rows if row["source"] == "Texture")
        atlas = next(row for row in rows if row["source"] == "Atlas region")
        self.assertEqual((direct["role"], direct["usage_context"], direct["confirmation_status"]),
                         ("Wall", "Interior", "suggested"))
        self.assertEqual((atlas["region_name"], atlas["confirmation_status"]),
                         ("Window", "unverified"))
        self.assertFalse(atlas["region_visible"])
        self.assertTrue(direct["region_visible"])
        self.assertEqual(self.catalog.texture_entity_evidence_page("missing")[1], 0)
        for kwargs in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.catalog.texture_entity_evidence_page("evidence", **kwargs)

    def test_hierarchy_pages_only_follow_hierarchical_edges_and_apply_scope(self):
        self.catalog.import_records([
            {
                "id": "hierarchy-game-one", "game": "Game One",
                "game_serial": "SLUS-12345", "file_name": "one.png",
                "pcsx2_identifier": "one", "related": [],
            },
            {
                "id": "hierarchy-game-two", "game": "Game Two",
                "game_serial": "SLUS-54321", "file_name": "two.png",
                "pcsx2_identifier": "two", "related": [],
            },
        ])
        parent = self.catalog.create_entity(
            "Old Mill", "Building", game_identity=("serial", "SLUS-12345"),
        )
        second_parent = self.catalog.create_entity(
            "Old Mill Annex", "Building", game_identity=("serial", "SLUS-12345"),
        )
        room = self.catalog.create_entity(
            "Boiler Room", "Room", game_identity=("serial", "SLUS-12345"),
        )
        exterior = self.catalog.create_entity(
            "Mill Yard", "Location", game_identity=("serial", "SLUS-54321"),
        )
        unrelated = self.catalog.create_entity("River Bend", "Location")
        self.catalog.add_entity_relationship(room, parent, "part of")
        self.catalog.add_entity_relationship(room, parent, "located within")
        self.catalog.add_entity_relationship(room, second_parent, "part of")
        self.catalog.add_entity_relationship(exterior, parent, "part of")
        self.catalog.add_entity_relationship(parent, unrelated, "near")
        category = self.catalog.add_category("Buildings")
        self.catalog.assign_entity_category(room, category)
        self.catalog.assign_entity_category(exterior, category)

        self.assertEqual(
            self.catalog.entity_hierarchy_child_counts([parent, room, unrelated]),
            {parent: 2, room: 0, unrelated: 0},
        )
        children, total = self.catalog.entity_hierarchy_children_page(
            parent, limit=1, game_identity=("serial", "SLUS-12345"),
        )
        self.assertEqual(total, 1)
        self.assertEqual(children[0]["id"], room)
        self.assertEqual(children[0]["relationships"], "located within,part of")
        self.assertEqual(children[0]["child_count"], 0)
        filtered, filtered_total = self.catalog.entity_hierarchy_children_page(
            parent, category_id=category, limit=10,
        )
        self.assertEqual(filtered_total, 2)
        self.assertEqual({row["id"] for row in filtered}, {room, exterior})
        self.assertEqual(
            self.catalog.entity_hierarchy_children_page(
                parent, game_identity=("serial", "SLUS-00000"),
            )[1],
            0,
        )
        parent_rows, parent_total = self.catalog.entity_hierarchy_parents_page(
            room, limit=1,
        )
        self.assertEqual(parent_total, 2)
        self.assertEqual(parent_rows[0]["id"], parent)
        self.assertEqual(parent_rows[0]["relationships"], "located within,part of")
        next_parent_page, next_parent_total = (
            self.catalog.entity_hierarchy_parents_page(room, limit=1, offset=1)
        )
        self.assertEqual(next_parent_total, 2)
        self.assertEqual(next_parent_page[0]["id"], second_parent)
        self.assertEqual(
            self.catalog.entity_hierarchy_parents_page(parent)[1], 0,
        )
        for kwargs in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.catalog.entity_hierarchy_children_page(parent, **kwargs)
        for kwargs in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
            with self.subTest(parent_kwargs=kwargs), self.assertRaises(ValueError):
                self.catalog.entity_hierarchy_parents_page(room, **kwargs)

    def test_game_category_and_entity_root_pages_form_a_release_scoped_tree(self):
        self.catalog.import_records([
            {
                "id": "tree-release-a", "game": "Tree Game",
                "game_serial": "SLUS-11111", "region": "NTSC-U", "revision": "1",
                "file_name": "a.png", "pcsx2_identifier": "tree-a", "related": [],
            },
            {
                "id": "tree-release-b", "game": "Tree Game",
                "game_serial": "SLUS-11111", "region": "PAL", "revision": "2",
                "file_name": "b.png", "pcsx2_identifier": "tree-b", "related": [],
            },
            {
                "id": "tree-release-c", "game": "Other Game",
                "game_serial": "SLUS-22222", "region": "NTSC-U",
                "file_name": "c.png", "pcsx2_identifier": "tree-c", "related": [],
            },
        ])
        releases = {
            row["region"]: row["id"]
            for row in self.catalog.connection.execute(
                "SELECT id,region FROM games WHERE disc_serial='SLUS-11111'"
            )
        }
        game_rows, game_total = self.catalog.game_identity_page(limit=1)
        self.assertEqual(game_total, 2)
        self.assertEqual(len(game_rows), 1)
        identity_rows, _ = self.catalog.game_identity_page(
            game_identity=("serial", "SLUS-11111"),
        )
        self.assertEqual(identity_rows[0]["release_count"], 2)

        parent = self.catalog.create_entity("Farm", "Location")
        child = self.catalog.create_entity("Kitchen", "Room")
        uncategorized = self.catalog.create_entity("Old Shed", "Building")
        with self.catalog.transaction() as connection:
            for entity_id in (parent, child, uncategorized):
                connection.execute(
                    "INSERT INTO entity_games(entity_id,game_id) VALUES(?,?)",
                    (entity_id, releases["NTSC-U"]),
                )
        self.catalog.add_entity_relationship(child, parent, "part of")
        environment = self.catalog.add_category("Environment")
        interior = self.catalog.add_category("Interiors", parent_id=environment)
        later_category = self.catalog.add_category("Z Extras")
        self.catalog.assign_entity_category(parent, environment)
        self.catalog.assign_entity_category(child, interior)
        self.catalog.set_texture_category("tree-release-a", later_category)

        categories, category_total = self.catalog.encyclopedia_categories_page(
            releases["NTSC-U"], limit=1,
        )
        self.assertEqual(category_total, 2)
        self.assertEqual(categories[0]["id"], environment)
        later_page, later_total = self.catalog.encyclopedia_categories_page(
            releases["NTSC-U"], limit=1, offset=1,
        )
        self.assertEqual(later_total, 2)
        self.assertEqual(later_page[0]["id"], later_category)
        nested, nested_total = self.catalog.encyclopedia_categories_page(
            releases["NTSC-U"], parent_category_id=environment,
        )
        self.assertEqual(nested_total, 1)
        self.assertEqual(nested[0]["id"], interior)
        roots, root_total = self.catalog.encyclopedia_entity_roots_page(
            releases["NTSC-U"], category_id=environment,
        )
        self.assertEqual(root_total, 1)
        self.assertEqual(roots[0]["id"], parent)
        untagged, untagged_total = self.catalog.encyclopedia_entity_roots_page(
            releases["NTSC-U"],
        )
        self.assertEqual(untagged_total, 1)
        self.assertEqual(untagged[0]["id"], uncategorized)
        self.assertEqual(
            self.catalog.encyclopedia_categories_page(releases["PAL"])[1], 0,
        )
        for kwargs in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.catalog.game_identity_page(**kwargs)
            with self.subTest(category_kwargs=kwargs), self.assertRaises(ValueError):
                self.catalog.encyclopedia_categories_page(releases["NTSC-U"], **kwargs)
            with self.subTest(entity_kwargs=kwargs), self.assertRaises(ValueError):
                self.catalog.encyclopedia_entity_roots_page(releases["NTSC-U"], **kwargs)


class EncyclopediaMergeDialogTests(unittest.TestCase):
    def test_real_tk_dialog_returns_explicit_keep_and_add_decisions(self):
        if app.tk is None:
            self.skipTest("Tk is unavailable")
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk display is unavailable")
        self.addCleanup(root.destroy)
        root.withdraw()

        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window.root = root
        comparison = {
            "encyclopedia": {
                "differences": [
                    {
                        "incoming_id": "incoming-update",
                        "current_id": "existing-update",
                        "name": "Field review",
                        "entity_type_id": "type-place",
                        "current": ("type-place", "Field review", "Existing", "confirmed", "{}"),
                        "incoming": ("type-place", "Field review", "Incoming", "suggested", "{}"),
                    },
                    {
                        "incoming_id": "incoming-update-2",
                        "current_id": "existing-update-2",
                        "name": "Second field review",
                        "entity_type_id": "type-place",
                        "current": ("type-place", "Second field review", "Existing", "confirmed", "{}"),
                        "incoming": ("type-place", "Second field review", "Incoming", "suggested", "{}"),
                    },
                ],
                "different_count": 2,
                "ambiguous_count": 2,
                "ambiguous": [
                    {
                        "incoming_id": "incoming-keep",
                        "name": "The Keep",
                        "entity_type_id": "type-place",
                        "candidate_ids": ["existing-keep"],
                    },
                    {
                        "incoming_id": "incoming-add",
                        "name": "The Other Keep",
                        "entity_type_id": "type-place",
                        "candidate_ids": ["existing-other"],
                    },
                ],
            },
        }
        callback_errors = []

        def descendants(parent):
            for child in parent.winfo_children():
                yield child
                yield from descendants(child)

        def make_choices():
            try:
                dialogs = [
                    child for child in root.winfo_children()
                    if isinstance(child, tk.Toplevel)
                    and child.title() == "Resolve encyclopedia entities"
                ]
                if not dialogs:
                    root.after(10, make_choices)
                    return
                dialog = dialogs[0]
                tree = next(
                    widget for widget in descendants(dialog) if isinstance(widget, ttk.Treeview)
                )
                chooser = next(
                    widget for widget in descendants(dialog)
                    if isinstance(widget, ttk.Combobox) and widget.cget("width") == 56
                )
                buttons = {
                    widget.cget("text"): widget
                    for widget in descendants(dialog) if isinstance(widget, ttk.Button)
                }
                comparison_tables = [
                    widget for widget in descendants(dialog)
                    if isinstance(widget, ttk.Treeview)
                    and widget is not tree
                ]
                self.assertEqual(len(comparison_tables), 1)
                field_table = comparison_tables[0]
                advanced_toggle = next(
                    widget for widget in descendants(dialog)
                    if isinstance(widget, ttk.Checkbutton)
                    and widget.cget("text") == "Show internal identifiers"
                )
                self.assertFalse(advanced_toggle.instate(["selected"]))
                review_status = next(
                    widget for widget in descendants(dialog)
                    if isinstance(widget, ttk.Label)
                    and widget.cget("textvariable")
                    and "conflicts ·" in root.getvar(widget.cget("textvariable"))
                )
                review_text = root.getvar(review_status.cget("textvariable"))
                self.assertIn("4 conflicts", review_text)
                self.assertIn("2 field differences", review_text)
                self.assertIn("2 ambiguous", review_text)

                for item_id, expected in (
                    ("entity-2", ("Keep existing:", None)),
                    ("entity-3", (None, "Keep both: add incoming separately")),
                ):
                    tree.selection_set(item_id)
                    root.update()
                    choices = chooser.cget("values")
                    expected_choice = next(
                        (
                            value for value in choices
                            if (
                                expected[0] is not None
                                and value.startswith(expected[0])
                            ) or (
                                expected[1] is not None
                                and value.startswith(expected[1])
                            )
                        ),
                        None,
                    )
                    if expected_choice is None:
                        raise AssertionError(
                            f"Missing dialog resolution {expected}; available={choices}"
                        )
                    chooser.set(expected_choice)
                    buttons["Apply choice to selected entity"].invoke()
                advanced_toggle.invoke()
                root.update()
                advanced_frame = next(
                    widget for widget in descendants(dialog)
                    if isinstance(widget, ttk.LabelFrame)
                    and widget.cget("text") == "Advanced identifiers"
                )
                advanced_details = next(
                    widget for widget in descendants(advanced_frame)
                    if isinstance(widget, ttk.Label)
                )
                advanced_text = root.getvar(advanced_details.cget("textvariable"))
                self.assertIn("incoming-add", advanced_text)
                advanced_toggle.invoke()
                tree.selection_set("entity-0", "entity-1")
                root.update()
                compared_fields = [
                    field_table.item(item_id, "values")
                    for item_id in field_table.get_children()
                ]
                self.assertTrue(
                    any(values and values[0] == "Description" for values in compared_fields)
                )
                fields = [
                    widget for widget in descendants(dialog)
                    if isinstance(widget, ttk.Combobox)
                ]
                field_picker = next(widget for widget in fields if widget.cget("width") == 28)
                field_choice = next(widget for widget in fields if widget.cget("width") == 14)
                field_picker.set("description")
                field_choice.set("incoming")
                buttons["Set for selected entities"].invoke()
                update_choice = "Apply selected field resolutions"
                for item_id in ("entity-0", "entity-1"):
                    tree.selection_set(item_id)
                    root.update()
                    chooser.set(update_choice)
                    buttons["Apply choice to selected entity"].invoke()
                buttons["Continue merge"].invoke()
            except BaseException as error:
                callback_errors.append(error)
                for child in root.winfo_children():
                    if isinstance(child, tk.Toplevel):
                        child.destroy()

        root.after(10, make_choices)
        result = window._resolve_sqlite_entity_conflicts(comparison)
        self.assertEqual(callback_errors, [])
        self.assertEqual(result, {
            "incoming-keep": {"action": "keep", "target_id": "existing-keep"},
            "incoming-add": {"action": "add"},
            "incoming-update": {
                "action": "update", "target_id": "existing-update",
                "fields": {"description": "incoming"},
            },
            "incoming-update-2": {
                "action": "update", "target_id": "existing-update-2",
                "fields": {"description": "incoming"},
            },
        })

    def test_lod_family_dialog_shows_local_previews_and_returns_manual_order(self):
        if app.tk is None:
            self.skipTest("Tk is unavailable")
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk display is unavailable")
        self.addCleanup(root.destroy)
        root.withdraw()
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        root_path = Path(temporary.name)
        current = SQLiteCatalog(root_path / "current.sqlite")
        imported = SQLiteCatalog(root_path / "incoming.sqlite")
        self.addCleanup(imported.close)
        self.addCleanup(current.close)
        make_record = CommunityEncyclopediaMergeTests.texture_record
        for catalog, records in (
            (current, (("current-a", "slot-a", "a.png"),
                       ("current-b", "slot-b", "b.png"))),
            (imported, (("source-b", "slot-b", "b.png"),
                        ("source-c", "slot-c", "c.png"))),
        ):
            prepared = []
            for texture_id, identifier, filename in records:
                image_path = root_path / f"{catalog.filename}-{filename}"
                Image.new("RGBA", (8, 8), (30, 100, 160, 255)).save(image_path)
                prepared.append(make_record(
                    texture_id, filename, identifier, path=str(image_path),
                ))
            catalog.import_records(prepared)

        conflict = {
            "incoming_family_id": "incoming-family",
            "target_family_id": "current-family",
            "current_signature": "current-evidence",
            "incoming_signature": "incoming-evidence",
            "current_documentation": {
                "name": "Terrain LOD", "description": "Current notes",
                "metadata": {"tags": ["terrain"]},
            },
            "incoming_documentation": {
                "name": "Terrain LOD", "description": "Incoming notes",
                "metadata": {"tags": ["terrain", "distant"]},
            },
            "current_members": [
                {
                    "texture_id": texture_id, "pcsx2_identifier": identifier,
                    "file_name": f"{identifier}.png", "width": 8, "height": 8,
                    "role": "LOD family member", "usage_context": "",
                    "metadata": {"lod_member_role": "Base level"},
                }
                for texture_id, identifier in (
                    ("current-a", "slot-a"), ("current-b", "slot-b"),
                )
            ],
            "incoming_members": [
                {
                    "texture_id": source_id, "target_texture_id": target_id,
                    "pcsx2_identifier": identifier, "file_name": f"{identifier}.png",
                    "width": 8, "height": 8,
                    "role": "LOD family member", "usage_context": "",
                    "metadata": {"lod_member_role": "Distant level"},
                }
                for source_id, target_id, identifier in (
                    ("source-b", "current-b", "slot-b"),
                    ("source-c", "source-c", "slot-c"),
                )
            ],
            "unresolved_member_ids": [],
        }
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window.root = root
        window._bind_copy_menu = Mock()
        callback_errors = []
        dialog_state = {"configured": False, "preview_waits": 0}

        def drive_dialog():
            try:
                dialog = next(
                    (
                        child for child in root.winfo_children()
                        if isinstance(child, tk.Toplevel)
                        and child.title().startswith("Resolve LOD family:")
                    ),
                    None,
                )
                if dialog is None:
                    root.after(10, drive_dialog)
                    return
                descendants = []

                def collect(parent):
                    for child in parent.winfo_children():
                        descendants.append(child)
                        collect(child)

                collect(dialog)
                table = next(
                    widget for widget in descendants
                    if isinstance(widget, ttk.Treeview)
                )
                order_list = next(
                    widget for widget in descendants if isinstance(widget, tk.Listbox)
                )
                resolution = next(
                    widget for widget in descendants
                    if isinstance(widget, ttk.Combobox)
                )
                buttons = {
                    widget.cget("text"): widget for widget in descendants
                    if isinstance(widget, ttk.Button)
                }
                previews = dialog_state.get("previews")
                if previews is None:
                    visual_comparison = next(
                        widget for widget in descendants
                        if isinstance(widget, ttk.LabelFrame)
                        and widget.cget("text") == "Visual comparison"
                    )
                    previews = [
                        widget for widget in visual_comparison.winfo_children()
                        if isinstance(widget, ttk.Label)
                    ]
                    dialog_state["previews"] = previews
                self.assertEqual(len(previews), 2)
                self.assertIn(
                    "Visual comparison",
                    [
                        widget.cget("text") for widget in descendants
                        if isinstance(widget, ttk.LabelFrame)
                    ],
                )
                if not dialog_state["configured"]:
                    resolution.set("Manually assemble and order")
                    table.selection_set("current-b")
                    root.update()
                    buttons["Use incoming member"].invoke()
                    order_list.selection_clear(0, "end")
                    order_list.selection_set(2)
                    buttons["Move up"].invoke()
                    root.update()
                    dialog_state["configured"] = True
                if all(widget.cget("image") for widget in previews):
                    buttons["Continue merge"].invoke()
                    return
                dialog_state["preview_waits"] += 1
                if dialog_state["preview_waits"] >= 40:
                    self.fail("Local previews did not render in the LOD comparison dialog")
                root.after(50, drive_dialog)
            except BaseException as error:
                callback_errors.append(error)
                for child in root.winfo_children():
                    if isinstance(child, tk.Toplevel):
                        child.destroy()

        root.after(10, drive_dialog)
        result = window._resolve_sqlite_lod_family_conflicts(
            current, imported, [conflict],
        )
        self.assertEqual(callback_errors, [])
        self.assertEqual(result, {
            "incoming-family": {
                "target_family_id": "current-family",
                "action": "manual",
                "members": [
                    {"texture_id": "current-a", "source": "current"},
                    {"texture_id": "source-c", "source": "incoming"},
                    {"texture_id": "current-b", "source": "incoming"},
                ],
                "current_signature": "current-evidence",
                "incoming_signature": "incoming-evidence",
            },
        })


class EncyclopediaMergeGuiEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.project_root = Path(__file__).resolve().parent
        self.file_prefix = f".community-encyclopedia-e2e-{uuid.uuid4().hex}"
        self.destination_path = self.project_root / f"{self.file_prefix}-catalog.ps2tdb"
        self.working_path = self.project_root / f"{self.file_prefix}-working.ps2tdb"
        self.source_path = self.project_root / f"{self.file_prefix}-source.ps2tdb"
        self.addCleanup(self._remove_artifacts)

    def _remove_artifacts(self):
        for path in self.project_root.glob(f"{self.file_prefix}*"):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)

    def test_merge_through_gui_then_save_and_reopen_keeps_source_unchanged(self):
        if app.tk is None:
            self.skipTest("Tk is unavailable")
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk display is unavailable")
        self.addCleanup(root.destroy)

        make_record = CommunityEncyclopediaMergeTests.texture_record
        with SQLiteCatalog(self.destination_path) as original:
            original.import_records([
                make_record(
                    "local-shared", "shared-wall.png", "shared-wall-target",
                    path="/local/catalog/shared-wall.png",
                ),
            ])
            original.register_contributor("local-curator", "Local Curator")
            local_entity_id = original.create_entity(
                "The Keep",
                "Other",
                description="Recipient's established description",
                aliases=("Old Keep",),
                game_identity=("serial", "SLUS-12345"),
                confirmation_status="confirmed",
                contributor_id="local-curator",
            )
            original.backup_to(self.working_path)

        source = SQLiteCatalog(self.source_path)
        source.import_records([
            make_record(
                "source-shared", "shared-wall.png", "shared-wall-target",
                path="/private/source/shared-wall.png",
            ),
            make_record(
                "source-only", "interior-wall.png", "interior-wall-target",
                path="/private/source/interior-wall.png",
            ),
        ])
        source.register_contributor("community-curator", "Community Curator")
        source_entity_id = source.create_entity(
            "The Keep",
            "Other",
            description="An independently created encyclopedia identity",
            aliases=("Stone Keep",),
            game_identity=("serial", "SLUS-12345"),
            confirmation_status="suggested",
            contributor_id="community-curator",
        )
        category_id = source.add_category("Architecture")
        source.assign_entity_category(source_entity_id, category_id)
        source.associate_texture(
            "source-shared", source_entity_id, role="Wall surface",
            usage_context="interior", confirmation_status="confirmed",
            metadata={"placement": "inner hall"}, contributor_id="community-curator",
        )
        source.associate_texture(
            "source-only", source_entity_id, role="Wall surface",
            usage_context="interior", confirmation_status="confirmed",
            metadata={"placement": "north wall"}, contributor_id="community-curator",
        )
        source.set_texture_category(
            "source-shared", category_id,
            confirmation_status="confirmed", contributor_id="community-curator",
        )
        source.record_revision(
            "source-shared", {"note": "Community texture evidence"},
            contributor_id="community-curator", moderation_status="accepted",
        )
        source_before = logical_snapshot(source)
        source_shared_path = source.get_texture("source-shared")["path"]
        source_only_path = source.get_texture("source-only")["path"]
        source.close()
        source_digest_before = hashlib.sha256(self.source_path.read_bytes()).hexdigest()

        current = SQLiteCatalog(self.working_path)
        self.addCleanup(current.close)
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window.root = root
        window._catalog = app.TextureCatalog()
        window.sqlite_catalog = current
        window._sqlite_compat_override = False
        window._sqlite_dirty = False
        window._sqlite_undo_history = []
        window._sqlite_redo_history = []
        window.database_path = self.destination_path
        window._source_signature = TextureDatabaseApp._file_signature(self.destination_path)
        window._confirm_detail_draft = Mock(return_value=True)
        window._comparison_texts = set()
        window.dark_mode = tk.BooleanVar(master=root, value=False)
        window._attach_tooltip = Mock()
        window._bind_copy_menu = Mock()
        window.table = Mock()
        window.table.selection.return_value = ()
        window.folder_picker = Mock()
        window.clear_details = Mock()
        window.refresh = Mock()

        callback_errors = []
        dialog_steps = []

        def descendants(parent):
            for child in parent.winfo_children():
                yield child
                yield from descendants(child)

        def drive_merge_dialogs():
            try:
                dialogs = [
                    child for child in root.winfo_children()
                    if isinstance(child, tk.Toplevel)
                ]
                comparison = next(
                    (dialog for dialog in dialogs if dialog.title() == "Database comparison"),
                    None,
                )
                if comparison is not None and "comparison" not in dialog_steps:
                    if not comparison.winfo_ismapped():
                        root.after(10, drive_merge_dialogs)
                        return
                    preview_text = next(
                        widget for widget in descendants(comparison)
                        if isinstance(widget, tk.Text)
                    )
                    self.assertIn("Encyclopedia entities:", preview_text.get("1.0", "end"))
                    dialog_steps.append("comparison")
                    comparison.destroy()
                    root.after(10, drive_merge_dialogs)
                    return

                resolution = next(
                    (
                        dialog for dialog in dialogs
                        if dialog.title() == "Resolve encyclopedia entities"
                    ),
                    None,
                )
                if resolution is not None and "resolution" not in dialog_steps:
                    tree = next(
                        widget for widget in descendants(resolution)
                        if isinstance(widget, ttk.Treeview)
                    )
                    chooser = next(
                        widget for widget in descendants(resolution)
                        if isinstance(widget, ttk.Combobox) and widget.cget("width") == 56
                    )
                    buttons = {
                        widget.cget("text"): widget
                        for widget in descendants(resolution)
                        if isinstance(widget, ttk.Button)
                    }
                    first_row = tree.get_children()[0]
                    tree.selection_set(first_row)
                    root.update()
                    keep_choice = next(
                        (
                            value for value in chooser.cget("values")
                            if value.startswith("Keep existing: The Keep")
                        ),
                        None,
                    )
                    if keep_choice is None:
                        raise AssertionError(
                            "No human-readable keep-existing choice: "
                            f"{chooser.cget('values')}"
                        )
                    chooser.set(keep_choice)
                    screenshot_directory = os.environ.get(
                        "PS2TDB_ACCEPTANCE_SCREENSHOTS"
                    )
                    if screenshot_directory:
                        from PIL import ImageGrab

                        root.update()
                        with ImageGrab.grab() as screenshot:
                            screenshot.save(
                                Path(screenshot_directory)
                                / "community-merge-review.png"
                            )
                    apply_button = next(
                        button for label, button in buttons.items()
                        if label.startswith("Apply choice")
                    )
                    continue_button = next(
                        button for label, button in buttons.items()
                        if label.startswith("Continue merge")
                    )
                    candidate_notes = [
                        root.getvar(widget.cget("textvariable"))
                        for widget in descendants(resolution)
                        if isinstance(widget, ttk.Label) and widget.cget("textvariable")
                        and "Possible existing matches:" in root.getvar(
                            widget.cget("textvariable")
                        )
                    ]
                    self.assertEqual(len(candidate_notes), 1)
                    self.assertNotIn("id:", candidate_notes[0])
                    root.update()
                    self.assertTrue(continue_button.winfo_ismapped())
                    self.assertLessEqual(
                        continue_button.winfo_rooty() + continue_button.winfo_height(),
                        root.winfo_screenheight(),
                        "The merge confirmation action must remain visible on screen.",
                    )
                    apply_button.invoke()
                    dialog_steps.append("resolution")
                    continue_button.invoke()
                    return

                if len(dialog_steps) < 2:
                    root.after(10, drive_merge_dialogs)
            except BaseException as error:
                callback_errors.append(error)
                for child in root.winfo_children():
                    if isinstance(child, tk.Toplevel):
                        child.destroy()

        project_temp_directory = self.project_root

        @contextmanager
        def local_staging_directory(prefix=""):
            staging_path = project_temp_directory / (
                f"{self.file_prefix}-stage-{uuid.uuid4().hex}"
            )
            staging_path.mkdir()
            try:
                yield str(staging_path)
            finally:
                shutil.rmtree(staging_path, ignore_errors=True)

        root.after(10, drive_merge_dialogs)
        with (
            patch.object(app.filedialog, "askopenfilename", return_value=str(self.source_path)),
            patch.object(app.messagebox, "askyesno", return_value=True) as confirm_merge,
            patch.object(app.messagebox, "showinfo") as showinfo,
            patch.object(app.messagebox, "showerror") as showerror,
            patch.object(app.messagebox, "showwarning") as showwarning,
            patch.object(app.tempfile, "TemporaryDirectory", side_effect=local_staging_directory),
        ):
            window._merge_sqlite_database()

        self.assertEqual(callback_errors, [])
        confirmation_messages = [
            call.args[1] for call in confirm_merge.call_args_list
            if call.args and call.args[0] == "Confirm reviewed merge"
        ]
        self.assertEqual(len(confirmation_messages), 1)
        self.assertIn("Texture conflicts:", confirmation_messages[0])
        self.assertIn("Entity conflicts:", confirmation_messages[0])
        self.assertEqual(confirmation_messages[0].count("unresolved"), 2)
        showerror.assert_not_called()
        showwarning.assert_not_called()
        self.assertEqual(dialog_steps, ["comparison", "resolution"])
        showinfo.assert_called_once()
        self.assertTrue(window.save_database())
        current.close()

        with SQLiteCatalog(self.destination_path) as reopened:
            entity = reopened.get_entity(local_entity_id)
            self.assertEqual(entity["description"], "Recipient's established description")
            self.assertCountEqual(entity["aliases"], ["Old Keep", "Stone Keep"])
            self.assertEqual([category["name"] for category in entity["categories"]],
                             ["Architecture"])
            contexts, context_count = reopened.query_entity_textures(
                local_entity_id, usage_context="interior",
            )
            self.assertEqual(context_count, 2)
            self.assertEqual(
                {record["id"] for record in contexts},
                {"local-shared", "source-only"},
            )
            shared_association = reopened.connection.execute(
                """SELECT a.confirmation_status,a.contributor_id,a.usage_context,
                          r.name AS role,a.metadata_json
                   FROM texture_entity_associations a
                   JOIN texture_roles r ON r.id=a.role_id
                   WHERE a.texture_id='local-shared' AND a.entity_id=?""",
                (local_entity_id,),
            ).fetchone()
            self.assertEqual(shared_association["confirmation_status"], "confirmed")
            self.assertEqual(shared_association["contributor_id"], "community-curator")
            self.assertEqual(shared_association["usage_context"], "interior")
            self.assertEqual(shared_association["role"], "Wall surface")
            self.assertIn("inner hall", shared_association["metadata_json"])
            self.assertIsNone(reopened.get_entity(source_entity_id))
            self.assertEqual(reopened.get_texture("local-shared")["path"],
                             "/local/catalog/shared-wall.png")
            self.assertEqual(reopened.get_texture("source-only")["path"], "")
            self.assertEqual(
                reopened.revision_history("local-shared")[0]["contributor_id"],
                "community-curator",
            )

        source_after = SQLiteCatalog(self.source_path)
        try:
            self.assertEqual(logical_snapshot(source_after), source_before)
            self.assertEqual(
                source_after.get_texture("source-shared")["path"], source_shared_path,
            )
            self.assertEqual(
                source_after.get_texture("source-only")["path"], source_only_path,
            )
        finally:
            source_after.close()
        self.assertEqual(
            hashlib.sha256(self.source_path.read_bytes()).hexdigest(),
            source_digest_before,
        )


if __name__ == "__main__":
    unittest.main()

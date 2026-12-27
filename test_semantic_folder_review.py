import json
import queue
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

try:
    import tkinter as tk
    from tkinter import ttk
except ModuleNotFoundError:
    tk = ttk = None

import app
from app import TextureCatalog, TextureDatabaseApp
from database import SCHEMA_VERSION, SQLiteCatalog, _path_key
from game_identity import suggest_semantic_folder_categories


class SemanticFolderReviewTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / "scanned"
        self.root.mkdir()
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)

    def scan(self, relative, color, serial="SLUS-12345", revision=""):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (2, 2), color).save(path)
        entry = TextureCatalog.scan_path_entry(path, self.root, serial)
        if revision:
            entry["revision"] = revision
        result = self.catalog.integrate_scanned_records([entry])
        return result.decisions[0].texture_id

    def test_release_scope_filters_before_pagination_and_counting(self):
        first = self.scan("characters/a.png", "red", revision="1.00")
        second = self.scan("characters/b.png", "blue", revision="1.01")
        third = self.scan("characters/c.png", "green", revision="1.00")
        release = self.catalog._record_by_id(first)["game_id"]
        other_release = self.catalog._record_by_id(second)["game_id"]
        self.assertNotEqual(release, other_release)
        cursor = None
        rows = []
        while True:
            page, cursor = self.catalog.semantic_folder_suggestions_page(
                self.root, release_id=release, cursor=cursor, limit=1,
            )
            rows.extend(page)
            if cursor is None:
                break
        self.assertEqual({row["texture_id"] for row in rows}, {first, third})
        self.assertEqual(
            self.catalog.semantic_folder_suggestion_count(self.root, release_id=release),
            len(rows),
        )
        self.assertEqual(
            self.catalog.semantic_folder_suggestion_count(self.root, release_id=other_release),
            1,
        )
        self.assertEqual(
            self.catalog.semantic_folder_suggestion_count(self.root, release_id="unknown"),
            0,
        )
        all_rows, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        self.assertEqual({row["texture_id"] for row in all_rows}, {first, second, third})

    def test_decisions_reject_stale_texture_release_without_entity_suggestion(self):
        first = self.scan("characters/a.png", "red", revision="1.00")
        second = self.scan("characters/b.png", "blue", revision="1.01")
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        item = next(row for row in page if row["texture_id"] == first)
        self.assertNotIn("entity_name", item)
        other_release = self.catalog._record_by_id(second)["game_id"]
        self.catalog.connection.execute(
            "UPDATE textures SET game_id=? WHERE id=?", (other_release, first),
        )
        self.catalog.connection.commit()
        for operation in (
            self.catalog.accept_semantic_folder_suggestions,
            self.catalog.reject_semantic_folder_suggestions,
        ):
            with self.assertRaisesRegex(ValueError, "release changed"):
                operation([item])
        self.assertEqual(self.catalog.connection.execute(
            "SELECT COUNT(*) FROM texture_categories WHERE texture_id=?", (first,),
        ).fetchone()[0], 0)
        self.assertEqual(self.catalog.connection.execute(
            "SELECT COUNT(*) FROM semantic_folder_rejections WHERE texture_id=?", (first,),
        ).fetchone()[0], 0)

    def test_sly_nested_folders_are_reviewable_without_canonical_guesses(self):
        examples = (
            ("characters/Sly/Head/a.png", "builtin:characters", "Sly", "Head", "head"),
            ("characters/lady cop fox/b.png", "builtin:characters", "lady cop fox", None, None),
            ("characters/turtle/c.png", "builtin:characters", "turtle", None, None),
            ("characters/monster/d.png", "builtin:characters", "monster", None, None),
            ("metal/e.png", "builtin:misc", None, None, "material: metal"),
            ("wood/f.png", "builtin:misc", None, None, "material: wood"),
            ("stone/g.png", "builtin:misc", None, None, "material: stone"),
            ("effects/h.png", "builtin:effects", None, None, None),
            ("electronics/i.png", "builtin:objects", None, None, None),
            ("signs/j.png", "builtin:objects", None, None, None),
            ("vehicles/helicopter/k.png", "builtin:objects", "helicopter", None, None),
            ("UI/l.png", "builtin:interface", None, None, None),
            ("TBD/m.png", "builtin:misc.unknown", None, None, None),
        )
        for relative, category, name, role, context in examples:
            texture_id = self.scan(relative, "red", "SCUS-97464")
            page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
            item = next(
                item for item in page
                if item["texture_id"] == texture_id and item["category_id"] == category
            )
            self.assertEqual(item.get("entity_name"), name, relative)
            self.assertEqual(item.get("role"), role, relative)
            self.assertEqual(item.get("usage_context"), context, relative)
            self.assertNotIn(str(self.root), item["evidence"])
            self.assertEqual(item["game_id"], self.catalog._record_by_id(texture_id)["game_id"])

    def test_material_ambiguity_placeholders_and_exact_labels(self):
        cases = (
            ("characters/TBD/a.png", "builtin:characters"),
            ("characters/to_be_determined/b.png", "builtin:characters"),
            ("metal/wood/c.png", None),
            ("metal/glass/d.png", None),
            ("characters/Sly/metal/wood/e.png", "builtin:characters"),
            ("metallic/f.png", None),
            ("vehicles/TBD/g.png", "builtin:objects"),
        )
        for relative, expected in cases:
            texture_id = self.scan(relative, "blue", "SCUS-97464")
            page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
            items = [item for item in page if item["texture_id"] == texture_id]
            if expected:
                item = next(item for item in items if item["category_id"] == expected)
                self.assertNotIn("usage_context", item, relative)
                if "TBD" in relative or "to_be_determined" in relative:
                    self.assertNotIn("entity_name", item, relative)
            else:
                self.assertEqual(items, [], relative)

    def test_nested_location_material_and_texture_role_aliases_stay_reviewable(self):
        suggestions = suggest_semantic_folder_categories([
            "Dungeons", "Dragon Shores", "Interior", "Concrete", "Normal Map",
        ])
        location = next(
            item for item in suggestions
            if item["category_id"] == "builtin:location.levels"
        )
        self.assertEqual(location["confidence"], "medium")
        self.assertEqual(location["entity_name"], "Dragon Shores")
        self.assertEqual(location["entity_type"], "Location")
        self.assertEqual(location["role"], "Normal map")
        self.assertEqual(
            location["usage_context"], "interior; normal map; material: concrete",
        )
        for label, expected in (
            ("aluminium", "material: aluminum"),
            ("skin", "material: skin"),
            ("ambient_occlusion", "Ambient occlusion"),
            ("base-color", "Diffuse"),
            ("roughness", "Roughness"),
        ):
            with self.subTest(label=label):
                item = suggest_semantic_folder_categories([
                    "Characters", "Sly", label,
                ])[0]
                if expected.startswith("material:"):
                    self.assertIn(expected, item.get("usage_context", ""))
                else:
                    self.assertEqual(item.get("role"), expected)
                self.assertEqual(item["confidence"], "medium")

    def test_new_folder_evidence_rejection_and_acceptance_preserve_identity(self):
        first = self.scan("vehicles/helicopter/target-a.png", "green", "SCUS-97464", "1")
        second = self.scan("vehicles/helicopter/target-b.png", "green", "SCUS-97464", "1")
        other_release = self.scan(
            "other/vehicles/helicopter/target-c.png", "green", "SCUS-97464", "2",
        )
        self.assertEqual(len({first, second, other_release}), 3)
        first_record = self.catalog.get_texture(first)
        second_record = self.catalog.get_texture(second)
        self.assertEqual(first_record["file_sha256"], second_record["file_sha256"])
        self.assertNotEqual(first_record["pcsx2_identifier"], second_record["pcsx2_identifier"])
        self.catalog.set_texture_category(first, "builtin:effects", confirmation_status="confirmed")
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        items = {item["texture_id"]: item for item in page if item["category_id"] == "builtin:objects"}
        self.assertEqual(set(items), {first, second, other_release})
        self.assertNotEqual(items[first]["game_id"], items[other_release]["game_id"])
        self.assertEqual(self.catalog.reject_semantic_folder_suggestions([items[first]]), 1)
        self.assertEqual(self.catalog.accept_semantic_folder_suggestions([items[second]]), 1)
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        self.assertEqual(
            {item["texture_id"] for item in page if item["category_id"] == "builtin:objects"},
            {other_release},
        )
        rows = self.catalog.connection.execute(
            "SELECT category_id,confirmation_status FROM texture_categories WHERE texture_id=?",
            (first,),
        ).fetchall()
        self.assertIn(("builtin:effects", "confirmed"), {tuple(row) for row in rows})

    def test_cancellation_after_semantic_progress_rolls_back_confirmation_and_rejection(self):
        texture_id = self.scan("vehicles/helicopter/target.png", "green", "SCUS-97464")
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        suggestion = next(
            item for item in page
            if item["texture_id"] == texture_id and item["category_id"] == "builtin:objects"
        )

        for operation in ("accept_semantic_folder_suggestions",
                          "reject_semantic_folder_suggestions"):
            cancellation = threading.Event()
            progress = []

            def cancel_after_progress(count):
                progress.append(count)
                cancellation.set()

            with self.assertRaises(InterruptedError):
                getattr(self.catalog, operation)(
                    [suggestion], cancel_event=cancellation,
                    progress_callback=cancel_after_progress,
                )
            self.assertEqual(progress, [1])
            self.assertEqual(
                self.catalog.connection.execute(
                    """SELECT COUNT(*) FROM texture_categories
                       WHERE texture_id=? AND category_id='builtin:objects'""",
                    (texture_id,),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                self.catalog.connection.execute(
                    "SELECT COUNT(*) FROM semantic_folder_rejections",
                ).fetchone()[0],
                0,
            )

    def test_per_texture_folder_evidence_is_path_private_correctable_and_persistent(self):
        texture_id = self.scan(
            "Characters/Sly/Head/Interior/a.png", "orange", "SCUS-97464",
        )
        suggestions = self.catalog.semantic_folder_suggestions_for_texture(texture_id)
        character = next(
            item for item in suggestions
            if item["folder_component"] == "Characters"
        )
        self.assertEqual(character["category_id"], "builtin:characters")
        self.assertEqual(character["entity_name"], "Sly")
        self.assertEqual(character["entity_type"], "Character")
        self.assertEqual(character["role"], "Head")
        self.assertEqual(character["usage_context"], "head; interior")
        self.assertEqual(character["folder_label"], "Characters/Sly/Head/Interior")
        self.assertNotIn("local_path", character)
        self.assertNotIn(str(self.root), character["folder_label"])
        self.assertNotIn(str(self.root), character["evidence"])

        corrected = {
            **character,
            "category_id": "builtin:objects",
            "rejected_category_id": character["category_id"],
        }
        self.assertEqual(
            self.catalog.accept_semantic_folder_suggestions([corrected]), 1,
        )
        remaining = self.catalog.semantic_folder_suggestions_for_texture(texture_id)
        self.assertNotIn(
            "builtin:characters", {item["category_id"] for item in remaining},
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT confirmation_status FROM texture_categories "
                "WHERE texture_id=? AND category_id='builtin:objects'",
                (texture_id,),
            ).fetchone()["confirmation_status"],
            "confirmed",
        )
        entity = self.catalog.connection.execute(
            "SELECT e.name,et.name AS type FROM entities e "
            "JOIN entity_types et ON et.id=e.entity_type_id "
            "JOIN entity_games eg ON eg.entity_id=e.id WHERE eg.game_id=?",
            (corrected["game_id"],),
        ).fetchone()
        self.assertEqual((entity["name"], entity["type"]), ("Sly", "Character"))
        self.assertEqual(
            {
                tuple(row) for row in self.catalog.connection.execute(
                    """SELECT r.name,a.usage_context
                       FROM texture_entity_associations a
                       JOIN texture_roles r ON r.id=a.role_id
                       WHERE a.texture_id=?""",
                    (texture_id,),
                )
            },
            {("Head", "head"), ("Head", "interior")},
        )

    def test_per_texture_folder_rejection_uses_virtual_folder_evidence(self):
        texture_id = self.scan("Locations/Dragon Shores/Rooms/Kitchen/a.png", "purple")
        suggestion = self.catalog.semantic_folder_suggestions_for_texture(texture_id)[0]
        self.assertEqual(
            self.catalog.reject_semantic_folder_suggestions([suggestion]), 1,
        )
        self.assertNotIn(
            suggestion["folder_component"],
            {
                item["folder_component"]
                for item in self.catalog.semantic_folder_suggestions_for_texture(texture_id)
            },
        )
        self.catalog.update_texture_fields(texture_id, {"folder": "Locations/Changed"})
        with self.assertRaisesRegex(ValueError, "Folder evidence changed"):
            self.catalog.accept_semantic_folder_suggestions([suggestion])

    def test_entity_card_examples_are_batched_release_scoped_and_hierarchical(self):
        texture_id = self.scan("Buildings/Farm/Rooms/Kitchen/a.png", "blue")
        game_id = self.catalog.connection.execute(
            "SELECT game_id FROM textures WHERE id=?", (texture_id,),
        ).fetchone()["game_id"]
        parent = self.catalog.create_entity("Farm", "Building", game_id=game_id)
        room = self.catalog.create_entity("Kitchen", "Room", game_id=game_id)
        unrelated = self.catalog.create_entity("Nearby", "Location", game_id=game_id)
        self.catalog.add_entity_relationship(room, parent, "part of")
        self.catalog.add_entity_relationship(unrelated, parent, "near")
        self.catalog.associate_texture(texture_id, room, role="Wall")

        cards = self.catalog.encyclopedia_entity_card_examples(
            [parent, room, unrelated], release_id=game_id,
        )
        by_id = {row["id"]: row for row in cards}
        self.assertEqual(by_id[parent]["representative_texture_id"], texture_id)
        self.assertEqual(by_id[room]["representative_texture_id"], texture_id)
        self.assertIsNone(by_id[unrelated]["representative_texture_id"])
        self.assertEqual(by_id[parent]["entity_name"], "Farm")
        self.assertEqual(by_id[parent]["entity_type"], "Building")
        self.assertEqual(by_id[parent]["texture_count"], 1)
        self.assertEqual(by_id[room]["texture_count"], 1)
        self.assertEqual(by_id[room]["local_version_count"], 1)
        with self.assertRaisesRegex(ValueError, "valid game release"):
            self.catalog.encyclopedia_entity_card_examples(
                [parent], release_id="not-a-release",
            )

    def test_category_cards_page_nested_collections_with_local_examples(self):
        texture_id = self.scan("Locations/World/Rooms/Kitchen/a.png", "blue")
        game_id = self.catalog.connection.execute(
            "SELECT game_id FROM textures WHERE id=?", (texture_id,),
        ).fetchone()["game_id"]
        world = self.catalog.add_category("Test World")
        rooms = self.catalog.add_category("Test Rooms", world)
        kitchen = self.catalog.add_category("Test Kitchen", rooms)
        self.catalog.set_texture_category(texture_id, kitchen)
        entity = self.catalog.create_entity("Test Kitchen", "Room", game_id=game_id)
        self.catalog.assign_entity_category(entity, kitchen)

        cards, total = self.catalog.encyclopedia_category_card_examples(
            game_id, parent_category_id=rooms,
        )
        self.assertEqual(total, 1)
        self.assertEqual(cards[0]["category_id"], kitchen)
        self.assertEqual(cards[0]["entity_name"], "Test Kitchen")
        self.assertEqual(cards[0]["entity_type"], "Category")
        self.assertEqual(cards[0]["category_entity_count"], 1)
        self.assertEqual(cards[0]["texture_count"], 1)
        self.assertEqual(cards[0]["representative_texture_id"], texture_id)
        self.assertTrue(Path(cards[0]["path"]).is_file())

        nested, nested_total = self.catalog.encyclopedia_category_card_examples(
            game_id, parent_category_id=world,
        )
        self.assertEqual(nested_total, 1)
        self.assertEqual(nested[0]["category_id"], rooms)
        self.assertEqual(nested[0]["child_count"], 1)
        self.assertEqual(nested[0]["representative_texture_id"], texture_id)

    def test_sly_folder_rejection_survives_reopen(self):
        filename = Path(self.directory.name) / "sly.sqlite"
        persistent = SQLiteCatalog(filename)
        texture_id = self.scan_with_catalog(persistent, "vehicles/helicopter/a.png", "red")
        page, _ = persistent.semantic_folder_suggestions_page(self.root)
        item = next(item for item in page if item["texture_id"] == texture_id)
        self.assertEqual(persistent.reject_semantic_folder_suggestions([item]), 1)
        persistent.close()
        reopened = SQLiteCatalog(filename)
        self.addCleanup(reopened.close)
        page, _ = reopened.semantic_folder_suggestions_page(self.root)
        self.assertNotIn(texture_id, {item["texture_id"] for item in page})

    def test_nested_aliases_and_distinct_categories(self):
        suggestions = suggest_semantic_folder_categories(
            ["Characters", "NPC", "npcs", "room", "Noncharacters", "props"]
        )
        self.assertEqual(
            [s["category_id"] for s in suggestions],
            ["builtin:characters", "builtin:character.npc",
             "builtin:location.rooms", "builtin:objects"],
        )
        self.assertTrue(all(s["confidence"] == "medium" for s in suggestions))
        custom = suggest_semantic_folder_categories(
            ["Characters"],
            [
                {"name": "characters", "category_id": "custom:people"},
                {"name": "Characters", "category_id": "custom:cast"},
            ],
        )
        self.assertEqual(
            [item["category_id"] for item in custom],
            ["builtin:characters", "custom:people", "custom:cast"],
        )
        self.assertEqual(custom[0]["confidence"], "medium")
        self.assertTrue(all(item["confidence"] == "high" for item in custom[1:]))

    def test_contextual_rules_match_aliases_and_multiple_hierarchy_conditions(self):
        rules = [{
            "name": "Rooms",
            "aliases": ["Interior", "Chambers"],
            "category_id": "custom:house-interiors",
            "parent": "House",
            "ancestors": ["World", "Forest"],
            "path_pattern": ["World", "**", "Forest", "House", "*"],
        }]

        matched = suggest_semantic_folder_categories(
            ["World", "Game", "Forest", "House", "Interior"], rules,
        )
        wrong_parent = suggest_semantic_folder_categories(
            ["World", "Game", "Forest", "Castle", "Interior"], rules,
        )
        missing_ancestor = suggest_semantic_folder_categories(
            ["World", "Game", "House", "Interior"], rules,
        )
        sibling_alias = suggest_semantic_folder_categories(
            ["World", "Game", "Forest", "House", "Chambers"], rules,
        )

        self.assertIn("custom:house-interiors", {item["category_id"] for item in matched})
        self.assertIn("custom:house-interiors", {item["category_id"] for item in sibling_alias})
        self.assertNotIn("custom:house-interiors", {item["category_id"] for item in wrong_parent})
        self.assertNotIn("custom:house-interiors", {item["category_id"] for item in missing_ancestor})

    def test_game_and_release_conditions_gate_only_matching_custom_rules(self):
        rules = [{
            "name": "Rooms",
            "aliases": ["Interior"],
            "category_id": "custom:release-rooms",
            "game_serial": "slus_123.45",
            "release_id": "serial:SLUS-12345|crc|usa|rev1",
        }]
        components = ["Buildings", "Tor's House", "Interior"]
        exact = suggest_semantic_folder_categories(
            components, rules, game_context={
                "game_serial": "SLUS-12345",
                "release_id": "serial:SLUS-12345|crc|usa|rev1",
            },
        )
        wrong_release = suggest_semantic_folder_categories(
            components, rules, game_context={
                "game_serial": "SLUS-12345",
                "release_id": "serial:SLUS-12345|other|usa|rev1",
            },
        )
        missing_context = suggest_semantic_folder_categories(components, rules)
        self.assertIn("custom:release-rooms", {item["category_id"] for item in exact})
        self.assertNotIn("custom:release-rooms", {item["category_id"] for item in wrong_release})
        self.assertNotIn("custom:release-rooms", {item["category_id"] for item in missing_context})
        self.assertIn("builtin:buildings", {item["category_id"] for item in wrong_release})

    def test_nested_entity_hints_include_type_and_reviewable_usage_context(self):
        suggestions = suggest_semantic_folder_categories([
            "Locations", "Dragon Shores", "Buildings", "Tor's House",
            "Rooms", "Kitchen", "Interior", "Diffuse",
        ])
        by_component = {item["folder_component"]: item for item in suggestions}
        self.assertEqual(
            (by_component["Locations"]["entity_name"],
             by_component["Locations"]["entity_type"]),
            ("Dragon Shores", "Location"),
        )
        self.assertEqual(
            (by_component["Buildings"]["entity_name"],
             by_component["Buildings"]["entity_type"]),
            ("Tor's House", "Building"),
        )
        self.assertEqual(
            (by_component["Rooms"]["entity_name"],
             by_component["Rooms"]["entity_type"],
             by_component["Rooms"]["usage_context"]),
            ("Kitchen", "Room", "interior"),
        )
        creature = suggest_semantic_folder_categories(
            ["Creatures", "Gnorc", "Portrait"]
        )
        self.assertEqual(creature[0]["entity_type"], "Creature")
        character = suggest_semantic_folder_categories(
            ["Characters", "NPC", "Ada", "Head", "Diffuse"]
        )
        self.assertTrue(all("role" not in item for item in character))
        self.assertTrue(all("Head, Diffuse" in item["evidence"] for item in character))
        self.assertEqual(
            {item["role"] for item in suggestions if "role" in item}, {"Diffuse"},
        )

    def test_nested_material_and_role_suggestions_reach_review(self):
        texture_id = self.scan(
            "Locations/Dragon Shores/Buildings/Tor's House/Rooms/Kitchen/"
            "Interior/Materials/Wood/Walls/wall.png",
            "red",
        )
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        room = next(
            item for item in page
            if item["texture_id"] == texture_id and item["folder_component"] == "Rooms"
        )
        self.assertEqual(room["entity_name"], "Kitchen")
        self.assertEqual(room["entity_type"], "Room")
        self.assertEqual(room["role"], "Wall")
        self.assertEqual(room["usage_context"], "interior; material: wood")
        self.assertNotIn(str(self.root), room["evidence"])

    def test_conflicting_role_evidence_reaches_review_without_assignment(self):
        texture_id = self.scan(
            "Playable Character/Sly/Head/Diffuse/target.png", "red",
        )
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        item = next(
            item for item in page
            if item["texture_id"] == texture_id
            and item["category_id"] == "builtin:character.playable"
        )
        self.assertEqual(item["entity_name"], "Sly")
        self.assertNotIn("role", item)
        self.assertIn("Head, Diffuse", item["evidence"])
        self.assertNotIn(str(self.root), item["evidence"])
        self.assertEqual(self.catalog.accept_semantic_folder_suggestions([item]), 1)
        self.assertEqual(
            self.catalog.get_texture(texture_id)["pcsx2_identifier"], "target",
        )

    def test_ambiguous_materials_and_workflow_folders_are_not_guessed(self):
        suggestions = suggest_semantic_folder_categories([
            "Characters", "Unorganized Dumps", "Materials", "Wood", "Metal", "Walls",
        ])
        self.assertNotIn("entity_name", suggestions[0])
        room = suggest_semantic_folder_categories([
            "Rooms", "Kitchen", "Interior", "Wood", "Metal", "Walls",
        ])[0]
        self.assertEqual(room["usage_context"], "interior")
        self.assertEqual(room["role"], "Wall")

    def test_scan_review_accept_additive_and_portable(self):
        texture_id = self.scan("Characters/NPC/one.png", "red")
        self.catalog.set_texture_category(
            texture_id, "builtin:effects", confirmation_status="confirmed"
        )
        page, cursor = self.catalog.semantic_folder_suggestions_page(self.root)
        self.assertIsNone(cursor)
        self.assertEqual({s["category_id"] for s in page}, {
            "builtin:characters", "builtin:character.npc",
        })
        self.assertTrue(all(str(self.root) not in s["evidence"] for s in page))
        self.assertEqual({s["relative_folder"] for s in page}, {"Characters/NPC"})
        # A concurrent confirmed link must not be overwritten by acceptance.
        self.catalog.set_texture_category(
            texture_id, "builtin:characters", confirmation_status="confirmed",
        )
        self.assertEqual(self.catalog.accept_semantic_folder_suggestions(page), 1)
        categories = self.catalog.connection.execute(
            "SELECT category_id,confirmation_status FROM texture_categories WHERE texture_id=?",
            (texture_id,),
        ).fetchall()
        self.assertEqual({tuple(row) for row in categories}, {
            ("builtin:effects", "confirmed"), ("builtin:characters", "confirmed"),
            ("builtin:character.npc", "confirmed"),
        })
        manifest = self.root.parent / "community.json"
        self.catalog.export_manifest(manifest)
        exported = manifest.read_text(encoding="utf-8")
        self.assertNotIn(str(self.root), exported)
        self.assertNotIn("Exact folder label:", exported)
        self.assertIn("builtin:character.npc", exported)
        json.loads(exported)

    def test_review_queue_applies_release_scoped_rules(self):
        texture_id = self.scan("Rooms/Kitchen/wall.png", "red")
        category_id = self.catalog.add_category("Release rooms")
        release_id = self.catalog.connection.execute(
            "SELECT game_id FROM textures WHERE id=?", (texture_id,)
        ).fetchone()["game_id"]
        page, _ = self.catalog.semantic_folder_suggestions_page(
            self.root, rules=[{
                "name": "Rooms", "category_id": category_id,
                "release_id": release_id,
            }],
        )
        self.assertIn(category_id, {item["category_id"] for item in page})
        page, _ = self.catalog.semantic_folder_suggestions_page(
            self.root, rules=[{
                "name": "Rooms", "category_id": category_id,
                "release_id": "another-release",
            }],
        )
        self.assertNotIn(category_id, {item["category_id"] for item in page})

    def test_keyset_pages_continue_after_accept(self):
        first = self.scan("characters/a.png", "red")
        second = self.scan("characters/b.png", "blue")
        page, cursor = self.catalog.semantic_folder_suggestions_page(self.root, limit=1)
        self.assertEqual([s["texture_id"] for s in page], [first])
        self.assertIsNotNone(cursor)
        self.assertEqual(self.catalog.accept_semantic_folder_suggestions(page), 1)
        page, cursor = self.catalog.semantic_folder_suggestions_page(
            self.root, limit=1, cursor=cursor,
        )
        self.assertEqual([s["texture_id"] for s in page], [second])
        self.assertIsNone(cursor)

    def test_rejection_persists_per_version_and_texture(self):
        first = self.scan("characters/a.png", "red")
        second = self.scan("characters/b.png", "blue")
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        first_suggestion = next(
            item for item in page
            if item["texture_id"] == first and item["category_id"] == "builtin:characters"
        )
        self.assertEqual(self.catalog.reject_semantic_folder_suggestions([first_suggestion]), 1)
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        self.assertNotIn(
            (first, "builtin:characters"),
            {(item["texture_id"], item["category_id"]) for item in page},
        )
        self.assertIn(second, {item["texture_id"] for item in page})
        # A new version/evidence item under the same label is unaffected.
        third = self.scan("characters/c.png", "green")
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        self.assertIn(third, {item["texture_id"] for item in page})

    def test_rejection_persists_across_catalog_reopen_and_is_undoable(self):
        filename = Path(self.directory.name) / "semantic.sqlite"
        persistent = SQLiteCatalog(filename)
        self.addCleanup(persistent.close)
        texture_id = self.scan_with_catalog(persistent, "characters/a.png", "red")
        page, _ = persistent.semantic_folder_suggestions_page(self.root)
        selected = next(item for item in page if item["category_id"] == "builtin:characters")
        token = persistent.create_catalog_undo_capture()
        self.assertEqual(persistent.reject_semantic_folder_suggestions([selected]), 1)
        persistent.finalize_catalog_undo_capture(token)
        page, _ = persistent.semantic_folder_suggestions_page(self.root)
        self.assertNotIn(
            (texture_id, "builtin:characters"),
            {(item["texture_id"], item["category_id"]) for item in page},
        )
        manifest = Path(self.directory.name) / "portable.json"
        persistent.export_manifest(manifest)
        portable = manifest.read_text(encoding="utf-8")
        self.assertNotIn(str(self.root), portable)
        self.assertNotIn("semantic_folder_rejections", portable)
        self.assertEqual(persistent.apply_catalog_undo_capture(token, undo=True), 2)
        page, _ = persistent.semantic_folder_suggestions_page(self.root)
        self.assertIn(
            (texture_id, "builtin:characters"),
            {(item["texture_id"], item["category_id"]) for item in page},
        )
        self.assertEqual(persistent.apply_catalog_undo_capture(token, undo=False), 2)
        persistent.close()
        reopened = SQLiteCatalog(filename)
        self.addCleanup(reopened.close)
        page, _ = reopened.semantic_folder_suggestions_page(self.root)
        self.assertNotIn(
            (texture_id, "builtin:characters"),
            {(item["texture_id"], item["category_id"]) for item in page},
        )
        rejected, _ = reopened.semantic_folder_suggestions_page(self.root, rejected=True)
        self.assertEqual(reopened.reconsider_semantic_folder_suggestions(rejected), 1)
        self.assertEqual(len(reopened.semantic_folder_suggestions_page(self.root)[0]), 1)

    def test_reconsider_snapshots_undo_and_confirmed_documentation(self):
        texture_id = self.scan("characters/a.png", "red")
        original, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        original = original[0]
        self.catalog.reject_semantic_folder_suggestions([original])
        rejected, _ = self.catalog.semantic_folder_suggestions_page(self.root, rejected=True)
        self.assertEqual(len(rejected), 1)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.catalog.reject_semantic_folder_suggestions([original])

        self.catalog.set_texture_category(
            texture_id, "builtin:characters", confirmation_status="confirmed",
        )
        token = self.catalog.create_catalog_undo_capture()
        self.assertEqual(self.catalog.reconsider_semantic_folder_suggestions(rejected), 1)
        self.catalog.finalize_catalog_undo_capture(token)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.catalog.reconsider_semantic_folder_suggestions(rejected)
        self.assertEqual(self.catalog.apply_catalog_undo_capture(token, undo=True), 2)
        self.assertEqual(self.catalog.apply_catalog_undo_capture(token, undo=False), 2)
        self.assertEqual(self.catalog.connection.execute(
            "SELECT confirmation_status FROM texture_categories WHERE texture_id=? AND category_id=?",
            (texture_id, "builtin:characters"),
        ).fetchone()[0], "confirmed")
        self.assertEqual(self.catalog.semantic_folder_suggestions_page(self.root)[0], [])

    def test_filtered_rejection_large_set_cancellation_reconsideration_and_undo(self):
        texture_id = self.scan("characters/original.png", "red")
        source = (self.root / "characters/original.png").read_bytes()
        rows = []
        for index in range(605):
            path = self.root / "characters" / f"bulk-{index:04}.png"
            rows.append((f"v-{index:04}", texture_id, str(path), _path_key(str(path))))
        self.catalog.connection.executemany(
            """INSERT INTO texture_file_versions(id,texture_id,local_path,local_path_key)
               VALUES(?,?,?,?)""", rows,
        )
        self.catalog.connection.commit()
        cancellation = threading.Event()
        def cancel_after_page(count):
            if count == 201:
                cancellation.set()
        with self.assertRaises(InterruptedError):
            self.catalog.review_filtered_semantic_folder_suggestions(
                self.root, query="bulk-", cancel_event=cancellation,
                progress_callback=cancel_after_page,
            )
        self.assertEqual(self.catalog.semantic_folder_suggestion_count(
            self.root, query="bulk-", rejected=True), 0)
        token = self.catalog.create_catalog_undo_capture()
        self.assertEqual(self.catalog.review_filtered_semantic_folder_suggestions(
            self.root, query="bulk-"), 605)
        self.catalog.finalize_catalog_undo_capture(token)
        self.assertEqual(self.catalog.semantic_folder_suggestion_count(
            self.root, query="bulk-", rejected=True), 605)
        self.assertEqual(self.catalog.semantic_folder_suggestion_count(
            self.root, query="original"), 1)
        self.assertEqual(self.catalog.apply_catalog_undo_capture(token, undo=True), 1210)
        self.assertEqual(self.catalog.apply_catalog_undo_capture(token, undo=False), 1210)
        cancellation.clear()
        with self.assertRaises(InterruptedError):
            self.catalog.review_filtered_semantic_folder_suggestions(
                self.root, query="bulk-", reconsider=True, cancel_event=cancellation,
                progress_callback=cancel_after_page,
            )
        self.assertEqual(self.catalog.semantic_folder_suggestion_count(
            self.root, query="bulk-", rejected=True), 605)
        self.assertEqual(self.catalog.review_filtered_semantic_folder_suggestions(
            self.root, query="bulk-", reconsider=True), 605)
        self.assertEqual(self.catalog.semantic_folder_suggestion_count(
            self.root, query="bulk-"), 605)
        self.assertEqual((self.root / "characters/original.png").read_bytes(), source)

    def scan_with_catalog(self, catalog, relative, color):
        previous = self.catalog
        self.catalog = catalog
        try:
            return self.scan(relative, color)
        finally:
            self.catalog = previous

    def test_deep_folder_hierarchy_and_entity_hint(self):
        texture_id = self.scan(
            "World/Region/Valley/Characters/NPC/Ada/Outfits/Winter/coat.png", "red",
        )
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        selected = [item for item in page if item["texture_id"] == texture_id]
        self.assertEqual(
            {item["category_id"] for item in selected},
            {
                "builtin:location.worlds", "builtin:location.regions",
                "builtin:characters", "builtin:character.npc",
            },
        )
        entity_suggestions = {
            (item["entity_type"], item["entity_name"])
            for item in selected if item.get("entity_name")
        }
        self.assertIn(("Location", "Valley"), entity_suggestions)
        self.assertIn(("Character", "Ada"), entity_suggestions)

    def test_large_review_uses_bounded_keyset_pages(self):
        texture_id = self.scan("Characters/first.png", "red")
        canonical_root = self.root.resolve()
        rows = []
        for index in range(1000):
            path = str(canonical_root / "Characters" / f"synthetic-{index:04}.png")
            rows.append((
                f"synthetic-version-{index:04}", texture_id, path, _path_key(path),
                f"synthetic-hash-{index:04}",
            ))
        with self.catalog.transaction() as connection:
            connection.executemany(
                """INSERT INTO texture_file_versions(
                       id,texture_id,local_path,local_path_key,file_sha256
                   ) VALUES(?,?,?,?,?)""",
                rows,
            )
        cursor = None
        total = 0
        page_sizes = []
        while True:
            page, cursor = self.catalog.semantic_folder_suggestions_page(
                canonical_root, cursor=cursor, limit=100,
            )
            page_sizes.append(len(page))
            total += len(page)
            self.assertLessEqual(len(page), 100)
            if cursor is None:
                break
        self.assertEqual(total, 1001)
        self.assertEqual(max(page_sizes), 100)
        self.assertGreaterEqual(len(page_sizes), 11)

    def test_custom_semantic_rules_add_multiple_categories(self):
        self.scan("Characters/NPC/a.png", "red")
        custom_one = self.catalog.add_category("Custom people")
        custom_two = self.catalog.add_category("Custom cast")
        page, _ = self.catalog.semantic_folder_suggestions_page(
            self.root,
            rules=[
                {"name": "Characters", "category_id": custom_one},
                {"name": "characters", "category_id": custom_two},
            ],
        )
        ids = {item["category_id"] for item in page}
        self.assertIn("builtin:characters", ids)
        self.assertIn(custom_one, ids)
        self.assertIn(custom_two, ids)

    def test_entity_suggestion_creation_keeps_exact_release_and_confirmed_link(self):
        texture_id = self.scan("Characters/Ada/a.png", "red")
        game_id = self.catalog._record_by_id(texture_id)["game_id"]
        entity_id = self.catalog.create_entity(
            "Ada", game_id=game_id, confirmation_status="suggested",
        )
        association_id = self.catalog.associate_texture(
            texture_id, entity_id, confirmation_status="confirmed",
        )
        self.catalog.associate_texture(
            texture_id, entity_id, confirmation_status="suggested",
            preserve_existing=True,
        )
        association = self.catalog.connection.execute(
            "SELECT confirmation_status FROM texture_entity_associations WHERE id=?",
            (association_id,),
        ).fetchone()
        self.assertEqual(association["confirmation_status"], "confirmed")

    def test_existing_entity_search_is_scoped_to_exact_game_release(self):
        first = self.scan("Characters/Ada/a.png", "red")
        second_path = self.root / "other" / "Characters" / "Ada" / "b.png"
        second_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (2, 2), "blue").save(second_path)
        second_entry = TextureCatalog.scan_path_entry(
            second_path, self.root, "SLES-54321",
        )
        second = self.catalog.integrate_scanned_records([second_entry]).decisions[0].texture_id
        first_game = self.catalog._record_by_id(first)["game_id"]
        second_game = self.catalog._record_by_id(second)["game_id"]
        first_entity = self.catalog.create_entity(
            "Ada", game_id=first_game, confirmation_status="confirmed",
        )
        second_entity = self.catalog.create_entity(
            "Ada", game_id=second_game, confirmation_status="confirmed",
        )
        matches, total = self.catalog.search_entities("Ada", release_id=first_game, limit=100)
        self.assertEqual(total, 1)
        self.assertEqual([item["id"] for item in matches], [first_entity])
        self.assertNotIn(second_entity, {item["id"] for item in matches})

    def test_schema_v13_migration_adds_rejection_state(self):
        filename = Path(self.directory.name) / "schema-v13.sqlite"
        catalog = SQLiteCatalog(filename)
        catalog.connection.execute("DROP TABLE semantic_folder_rejections")
        catalog.connection.execute("PRAGMA user_version=13")
        catalog.close()
        migrated = SQLiteCatalog(filename)
        self.addCleanup(migrated.close)
        self.assertEqual(
            migrated.connection.execute("PRAGMA user_version").fetchone()[0],
            SCHEMA_VERSION,
        )
        self.assertTrue(migrated.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='semantic_folder_rejections'"
        ).fetchone())

    def test_workspace_semantic_rules_round_trip_without_paths(self):
        path = Path(self.directory.name) / "workspace-preferences.json"
        with patch("app._workspace_preferences_path", return_value=path):
            app._write_workspace_preferences({
                "semantic_folder_rules": [
                    {"name": "Characters", "category_id": "custom:one"},
                    {"name": "characters", "category_id": "custom:two"},
                ],
            })
            preferences = app._read_workspace_preferences()
        self.assertEqual(len(preferences["semantic_folder_rules"]), 2)
        self.assertNotIn(str(self.root), path.read_text(encoding="utf-8"))

    def test_contextual_semantic_rules_round_trip_and_invalid_conditions_are_dropped(self):
        path = Path(self.directory.name) / "contextual-workspace.json"
        expected = {
            "name": "Room", "category_id": "custom:room",
            "aliases": ["Interior", "Chamber"], "parent": "House",
            "ancestors": ["World", "Region"],
            "path_pattern": ["World", "**", "House", "*"],
        }
        with patch("app._workspace_preferences_path", return_value=path):
            app._write_workspace_preferences({
                "semantic_folder_rules": [
                    expected,
                    {"name": "Room", "category_id": "custom:bad",
                     "path_pattern": ["bad/segment"]},
                    {"name": "Room", "category_id": "custom:room",
                     "aliases": ["Interior", "interior"]},
                ],
            })
            rules = app._read_workspace_preferences()["semantic_folder_rules"]
        self.assertEqual(rules[0], expected)
        self.assertEqual(len(rules), 2)
        self.assertEqual(rules[1]["aliases"], ["Interior"])

    def test_semantic_rule_game_release_scope_round_trip_and_validation(self):
        path = Path(self.directory.name) / "scoped-workspace.json"
        expected = {
            "name": "Room", "category_id": "custom:room",
            "game_serial": "slus_123.45",
            "release_id": "serial:SLUS-12345|crc|usa|rev1",
        }
        with patch("app._workspace_preferences_path", return_value=path):
            app._write_workspace_preferences({
                "semantic_folder_rules": [
                    expected,
                    {"name": "Room", "category_id": "custom:bad",
                     "game_serial": "not-a-serial"},
                    {"name": "Room", "category_id": "custom:bad-release",
                     "release_id": " "},
                ],
            })
            rules = app._read_workspace_preferences()["semantic_folder_rules"]
        self.assertEqual(rules, [{
            **expected, "game_serial": "SLUS-12345",
        }])

    @unittest.skipIf(tk is None, "Tk is unavailable")
    def test_semantic_rule_manager_adds_removes_and_persists_rules(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.withdraw()
        self.addCleanup(root.destroy)
        path = Path(self.directory.name) / "semantic-rules.json"
        window = object.__new__(TextureDatabaseApp)
        window.root = root
        window._active_sqlite_catalog = lambda: self.catalog
        window._semantic_folder_rules = []
        with patch("app._workspace_preferences_path", return_value=path):
            window._save_workspace_preferences = lambda: app._write_workspace_preferences({
                "semantic_folder_rules": list(window._semantic_folder_rules),
            })
            window._manage_semantic_folder_rules()
            dialog = next(
                child for child in root.winfo_children()
                if isinstance(child, tk.Toplevel)
                and child.title() == "Semantic folder rules"
            )
            frame = dialog.winfo_children()[0]
            listing = next(child for child in frame.winfo_children()
                           if isinstance(child, tk.Listbox))
            fields = next(child for child in frame.winfo_children()
                          if isinstance(child, ttk.Frame))
            entries = {
                (int(child.grid_info()["row"]), int(child.grid_info()["column"])): child
                for child in fields.winfo_children() if isinstance(child, ttk.Entry)
            }
            picker = next(child for child in fields.winfo_children()
                          if isinstance(child, ttk.Combobox))
            actions = next(child for child in frame.winfo_children()
                           if isinstance(child, ttk.Frame) and child is not fields)
            buttons = {child.cget("text"): child for child in actions.winfo_children()
                       if isinstance(child, ttk.Button)}

            entries[(0, 1)].insert(0, "Arena")
            entries[(1, 1)].insert(0, "Battle room,Coliseum")
            entries[(1, 3)].insert(0, "Building")
            entries[(2, 1)].insert(0, "World,Region")
            entries[(2, 3)].insert(0, "World/**/Building/*/Arena")
            entries[(3, 1)].insert(0, "slus_123.45")
            entries[(3, 3)].insert(0, "serial:SLUS-12345|crc|usa|rev1")
            picker.set(picker["values"][0])
            buttons["Add rule"].invoke()
            self.assertEqual(listing.size(), 1)
            saved_rule = app._read_workspace_preferences()["semantic_folder_rules"][0]
            self.assertEqual(saved_rule["aliases"], ["Battle room", "Coliseum"])
            self.assertEqual(saved_rule["parent"], "Building")
            self.assertEqual(saved_rule["ancestors"], ["World", "Region"])
            self.assertEqual(
                saved_rule["path_pattern"],
                ["World", "**", "Building", "*", "Arena"],
            )
            self.assertEqual(saved_rule["game_serial"], "SLUS-12345")
            self.assertEqual(
                saved_rule["release_id"], "serial:SLUS-12345|crc|usa|rev1",
            )

            listing.selection_set(0)
            buttons["Remove selected"].invoke()
            self.assertEqual(listing.size(), 0)
            self.assertEqual(app._read_workspace_preferences()["semantic_folder_rules"], [])
            dialog.destroy()

    def test_empty_page_and_root_boundary(self):
        self.scan("aaa/a.png", "red")
        target = self.scan("characters/b.png", "blue")
        outside = self.root.parent / "scanned-other" / "characters" / "c.png"
        outside.parent.mkdir(parents=True)
        Image.new("RGB", (2, 2), "green").save(outside)
        self.catalog.integrate_scanned_records([
            TextureCatalog.scan_path_entry(outside, outside.parent.parent, "SLUS-12345")
        ])
        page, cursor = self.catalog.semantic_folder_suggestions_page(self.root, limit=1)
        self.assertEqual(page, [])
        self.assertIsNotNone(cursor)
        page, cursor = self.catalog.semantic_folder_suggestions_page(
            self.root, cursor=cursor, limit=1,
        )
        self.assertEqual([item["texture_id"] for item in page], [target])
        self.assertIsNone(cursor)

    def test_suggestions_resolve_symlinked_scan_root(self):
        target = self.scan("characters/a.png", "red")
        alias = self.root.parent / "scan-alias"
        try:
            alias.symlink_to(self.root, target_is_directory=True)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"Directory symlinks are unavailable: {error}")

        page, cursor = self.catalog.semantic_folder_suggestions_page(alias)

        self.assertIsNone(cursor)
        self.assertIn(target, {item["texture_id"] for item in page})

    def test_stale_selection_is_atomic_and_does_not_change_categories(self):
        self.scan("characters/npc/a.png", "red")
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        stale = dict(page[1], version_id="missing")
        with self.assertRaises(ValueError):
            self.catalog.accept_semantic_folder_suggestions([page[0], stale])
        self.assertEqual(self.catalog.connection.execute(
            "SELECT COUNT(*) FROM texture_categories"
        ).fetchone()[0], 0)

    @unittest.skipIf(tk is None, "Tk is unavailable")
    def test_review_dialog_bulk_edit_reject_and_accept(self):
        texture_id = self.scan("characters/npc/Ada/Head/a.png", "red")
        category_only_texture_id = self.scan(
            "characters/textures/plain.png", "blue",
        )
        self.catalog.set_texture_category(
            texture_id, "builtin:objects", confirmation_status="confirmed",
        )
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.withdraw()
        self.addCleanup(root.destroy)
        window = object.__new__(TextureDatabaseApp)
        window.root = root
        window._active_sqlite_catalog = lambda: self.catalog
        window._confirm_detail_draft = lambda: True
        window.refresh = lambda: None
        window._semantic_folder_rules = []
        window._thumbnail_generations = {}
        window._thumbnail_pending = {}
        window._semantic_review_preview_targets = {}
        window._thumbnail_tasks = queue.Queue()
        window._thumbnail_results = queue.Queue()
        window._thumbnail_threads = []
        window._thumbnail_stop = threading.Event()
        window._thumbnail_cache = {}
        catalog_capture_tokens = []
        window._push_sqlite_catalog_capture = (
            lambda _label, token: (
                catalog_capture_tokens.append(token),
                self.catalog.finalize_catalog_undo_capture(token),
            )[1]
        )
        window._push_sqlite_documentation_delta = (
            lambda token: self.catalog.finalize_documentation_undo_capture(token)
        )
        with patch.object(app.filedialog, "askdirectory", return_value=str(self.root)):
            window._review_semantic_folder_categories()
        dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
        frame = dialog.winfo_children()[0]
        tree = next(child for child in frame.winfo_children() if isinstance(child, ttk.Treeview))
        controls = next(child for child in frame.winfo_children() if isinstance(child, ttk.Frame))
        navigation = next(
            child for child in frame.winfo_children()
            if isinstance(child, ttk.Frame) and child is not controls
        )
        buttons = {child.cget("text"): child for child in controls.winfo_children()
                   if isinstance(child, ttk.Button)}
        refresh_button = next(
            child for child in navigation.winfo_children()
            if isinstance(child, ttk.Button) and child.cget("text") == "Refresh from start"
        )
        children = tree.get_children()
        self.assertEqual(len(children), 3)
        self.assertEqual(
            tree.item(children[0], "values")[1], "characters/npc/Ada/Head",
        )
        entity_suggestion = next(
            iid for iid in children
            if tree.item(iid, "values")[4].startswith("Ada · Character")
        )
        category_only_suggestion = next(
            iid for iid in children
            if not tree.item(iid, "values")[4]
            and tree.item(iid, "values")[1] == "characters/textures"
        )
        self.assertEqual(tree.item(entity_suggestion, "values")[5], "Head")
        tree.selection_set(entity_suggestion, category_only_suggestion)
        window._ensure_thumbnail_workers()
        self.addCleanup(window._stop_thumbnail_workers)
        preview = next(iter(window._semantic_review_preview_targets.values()))["label"]
        deadline = time.monotonic() + 5
        expected_preview = "2 × 2 · local preview"
        while time.monotonic() < deadline and expected_preview not in preview.cget("text"):
            root.update()
            time.sleep(0.01)
        self.assertIn(expected_preview, preview.cget("text"))
        self.assertTrue(preview.cget("image"))

        with patch.object(app.simpledialog, "askstring", return_value="Ada"):
            buttons["Create entity…"].invoke()
        entity = self.catalog.connection.execute(
            "SELECT id,confirmation_status FROM entities WHERE name='Ada'"
        ).fetchone()
        self.assertIsNotNone(entity)
        self.assertEqual(entity["confirmation_status"], "suggested")
        association = self.catalog.connection.execute(
            """SELECT a.confirmation_status,r.name AS role
               FROM texture_entity_associations a
               JOIN texture_roles r ON r.id=a.role_id
               WHERE a.texture_id=? AND a.entity_id=?""",
            (texture_id, entity["id"]),
        ).fetchone()
        self.assertEqual(association["confirmation_status"], "suggested")
        self.assertEqual(association["role"], "Head")
        self.assertEqual(self.catalog.connection.execute(
            "SELECT COUNT(*) FROM texture_entity_associations WHERE texture_id=?",
            (category_only_texture_id,),
        ).fetchone()[0], 0)

        tree.selection_set(tree.get_children()[0])
        with patch.object(window, "_save_workspace_preferences"):
            buttons["Save rule"].invoke()
        self.assertTrue(window._semantic_folder_rules)
        tree.selection_set(tree.get_children()[0])
        buttons["Remove rule"].invoke()
        self.assertFalse(window._semantic_folder_rules)

        children = tree.get_children()
        tree.selection_set(children[0])
        buttons["Reject selected"].invoke()
        self.assertEqual(len(tree.get_children()), 2)
        self.catalog.apply_catalog_undo_capture(catalog_capture_tokens[-1], undo=True)
        refresh_button.invoke()
        self.assertEqual(len(tree.get_children()), 3)
        tree.selection_set(tree.get_children())
        combo = next(child for child in controls.winfo_children() if isinstance(child, ttk.Combobox))
        combo.set(next(value for value in combo["values"] if "builtin:effects" in value))
        buttons["Edit selected"].invoke()
        buttons["Accept selected"].invoke()
        categories = self.catalog.connection.execute(
            "SELECT category_id,confirmation_status FROM texture_categories WHERE texture_id=?",
            (texture_id,),
        ).fetchall()
        self.assertEqual(
            {tuple(row) for row in categories},
            {("builtin:objects", "confirmed"), ("builtin:effects", "confirmed")},
        )
        self.scan("vehicles/helicopter/late-suggestion.png", "green")
        refresh_button.invoke()
        tree.selection_set(tree.get_children()[0])
        completed_callbacks = []
        with patch.object(self.catalog, "filename", "fixture.sqlite"), patch.object(
            window, "_start_review_classification_worker",
            side_effect=lambda *args, **kwargs: completed_callbacks.append(
                kwargs["on_complete"]
            ),
        ):
            buttons["Accept selected"].invoke()
        self.assertEqual(len(completed_callbacks), 1)
        dialog.destroy()
        root.update_idletasks()
        completed_callbacks[0](1, None)

        accepted_token = catalog_capture_tokens[-1]
        self.catalog.apply_catalog_undo_capture(accepted_token, undo=True)
        categories = self.catalog.connection.execute(
            "SELECT category_id,confirmation_status FROM texture_categories WHERE texture_id=?",
            (texture_id,),
        ).fetchall()
        self.assertEqual([tuple(row) for row in categories], [("builtin:objects", "confirmed")])
        self.catalog.apply_catalog_undo_capture(accepted_token, undo=False)
        categories = self.catalog.connection.execute(
            "SELECT category_id,confirmation_status FROM texture_categories WHERE texture_id=?",
            (texture_id,),
        ).fetchall()
        self.assertEqual(
            {tuple(row) for row in categories},
            {("builtin:objects", "confirmed"), ("builtin:effects", "confirmed")},
        )
        if dialog.winfo_exists():
            dialog.destroy()

    @unittest.skipIf(tk is None, "Tk is unavailable")
    def test_responsive_toolbar_reflows_and_restores_controls(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.geometry("420x300")
        self.addCleanup(root.destroy)
        toolbar = ttk.Frame(root)
        toolbar.pack(fill="x")
        for label in ("One", "Two", "Three", "Four", "Five"):
            ttk.Button(toolbar, text=label).pack(side="left")
        window = object.__new__(TextureDatabaseApp)

        window._bind_responsive_toolbar(toolbar, minimum_cell_width=150)
        root.update_idletasks()
        compact_positions = [
            toolbar.grid_slaves(row=row, column=column)
            for row in range(5) for column in range(5)
        ]
        self.assertGreater(sum(bool(items) for items in compact_positions), 2)

        root.geometry("900x300")
        root.update()
        positions = [
            child.grid_info()
            for child in toolbar.winfo_children()
        ]
        self.assertEqual({position["row"] for position in positions}, {0})
        self.assertEqual(len(positions), 5)
        self.assertEqual({position["column"] for position in positions}, set(range(5)))
        self.assertEqual(len(toolbar.winfo_children()), 5)

    @unittest.skipIf(tk is None, "Tk is unavailable")
    def test_local_versions_opens_review_window(self):
        texture_id = self.scan("characters/a.png", "red")
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.withdraw()
        self.addCleanup(root.destroy)
        window = object.__new__(TextureDatabaseApp)
        window.root = root
        window._detail_id = texture_id
        window._active_sqlite_catalog = lambda: self.catalog
        window._confirm_detail_draft = lambda: True
        window._bind_copy_menu = lambda table: None
        window._confirm_local_file_version = Mock()
        window._confirm_local_file_versions = Mock()
        window._decide_local_file_version_suggestions = Mock()
        window._start_local_version_suggestion_decision = Mock()
        with patch.object(app, "FileVersionReviewWindow") as review:
            window.show_local_file_versions()
            dialog = next(child for child in root.winfo_children()
                          if isinstance(child, tk.Toplevel))
            frame = dialog.winfo_children()[0]
            button = next(child for child in frame.winfo_children()
                          if isinstance(child, ttk.Button)
                          and child.cget("text") == "Review versions…")
            button.invoke()
            review.assert_called_once()
            args, callbacks = review.call_args
            self.assertEqual(args, (root, self.catalog, texture_id))
            self.assertEqual(set(callbacks), {
                "classification_callback", "bulk_classification_callback",
                "suggestion_decision_callback", "suggestion_decision_async_callback",
            })
            callbacks["classification_callback"](texture_id, "version", notes="reviewed")
            window._confirm_local_file_version.assert_called_once_with(
                self.catalog, texture_id, "version", notes="reviewed",
            )
            items = [{"version_id": "version"}]
            callbacks["bulk_classification_callback"](texture_id, items)
            window._confirm_local_file_versions.assert_called_once_with(
                self.catalog, texture_id, items,
            )
            callbacks["suggestion_decision_callback"](
                texture_id, items, "reject", cancel_event="cancel",
            )
            window._decide_local_file_version_suggestions.assert_called_once_with(
                self.catalog, texture_id, items, "reject", cancel_event="cancel",
            )
            callbacks["suggestion_decision_async_callback"](
                texture_id, items, "reconsider", on_done="done",
            )
            window._start_local_version_suggestion_decision.assert_called_once_with(
                self.catalog, texture_id, items, "reconsider", on_done="done",
            )
            dialog.destroy()


if __name__ == "__main__":
    unittest.main()

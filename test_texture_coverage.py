import json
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

    def test_description_review_includes_generated_suggestions_per_release(self):
        self.catalog.import_records([
            self.record("missing", filename="missing.png"),
            self.record(
                "suggested", filename="suggested.png",
                description="characters / hero",
                metadata={"description_origin": "folder_filename_suggestion"},
            ),
            self.record(
                "authored", filename="authored.png",
                description="Hero's jacket",
            ),
            self.record(
                "other", serial="SLUS-54321", filename="other.png",
                description="other suggestion",
                metadata={"description_origin": "folder_filename_suggestion"},
            ),
        ])
        release_id = self.catalog.get_texture("missing")["game_id"]
        rows, total = self.catalog.query_page(
            release_id=release_id, review_missing=("description",), limit=10,
        )
        self.assertEqual(total, 2)
        self.assertEqual({row["id"] for row in rows}, {"missing", "suggested"})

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

    def test_documentation_status_counts_and_filters_use_shared_four_state_model(self):
        self.catalog.import_records([
            self.record(
                "confirmed", filename="confirmed.png",
                description="Authored description",
            ),
            self.record(
                "suggested", filename="suggested.png",
                description="Folder suggestion",
                metadata={"description_origin": "folder_filename_suggestion"},
            ),
            self.record(
                "partial", filename="partial.png",
                metadata={"display_name": "Named texture"},
            ),
            self.record("undocumented", filename="undocumented.png"),
        ])

        summary = self.catalog.coverage_summary()
        self.assertEqual(summary["confirmed_targets"], 1)
        self.assertEqual(summary["suggested_targets"], 1)
        self.assertEqual(summary["partially_documented_targets"], 1)
        self.assertEqual(summary["undocumented_targets"], 1)
        self.assertEqual(summary["documented_targets"], 2)

        for status, texture_id in (
            ("Confirmed", "confirmed"),
            ("Suggested", "suggested"),
            ("Partially documented", "partial"),
            ("Undocumented", "undocumented"),
        ):
            rows, total = self.catalog.coverage_page(
                documentation_status=status,
            )
            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["texture_id"], texture_id)
            self.assertEqual(rows[0]["documentation_status"], status)

        with self.assertRaisesRegex(ValueError, "Invalid documentation status"):
            self.catalog.coverage_summary(documentation_status="Unknown")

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

    def test_duplicate_target_candidates_are_release_scoped_and_paged(self):
        first = self.record("first", filename="00000000ABCDEF01.png",
                            description="Original notes")
        first["file_sha256"] = "a" * 64
        second = self.record("second", filename="00000000ABCDEF01.DDS",
                             description="Other notes")
        second["pcsx2_identifier"] = first["pcsx2_identifier"].lower()
        second["pcsx2_identifier_explicit"] = False
        different_target = self.record("different", filename="another.png")
        different_target["file_sha256"] = first["file_sha256"]
        missing_identifier = self.record("missing-identifier", filename="missing.png")
        other_release = self.record("other-release", filename=first["file_name"])
        other_release["revision"] = "2.00"
        separate_game = self.record("other-game", serial="SLUS-54321",
                                    filename=first["file_name"])
        third = self.record("third", filename="second-target.png")
        fourth = self.record("fourth", filename="second-target.png")
        self.catalog.import_records([
            first, second, different_target, missing_identifier, other_release,
            separate_game, third, fourth,
        ])
        self.catalog.connection.execute(
            "UPDATE textures SET pcsx2_identifier='' WHERE id='missing-identifier'"
        )

        page, total = self.catalog.duplicate_target_page(limit=1)
        next_page, next_total = self.catalog.duplicate_target_page(limit=1, offset=1)
        self.assertEqual((total, next_total), (2, 2))
        candidates = page + next_page
        first_group = next(row for row in candidates
                           if row["pcsx2_identifier"] == first["pcsx2_identifier"])
        self.assertEqual(first_group["record_count"], 2)
        self.assertEqual(first_group["inferred_identifier_count"], 1)
        self.assertEqual(first_group["description_count"], 2)
        self.assertEqual(first_group["filename_key"], "00000000abcdef01")
        members, member_total = self.catalog.duplicate_target_members(
            first_group["representative_id"], limit=1,
        )
        remaining, _ = self.catalog.duplicate_target_members(
            first_group["representative_id"], limit=1, offset=1,
        )
        self.assertEqual(member_total, 2)
        self.assertEqual({row["id"] for row in members + remaining}, {"first", "second"})
        with self.assertRaises(ValueError):
            self.catalog.duplicate_target_members("missing")
        self.assertEqual(
            self.catalog.duplicate_target_page(release_id=first_group["game_id"])[1], 2,
        )
        filtered, filtered_total = self.catalog.duplicate_target_page(
            query="second-target",
        )
        self.assertEqual(filtered_total, 1)
        self.assertEqual(filtered[0]["pcsx2_identifier"], third["pcsx2_identifier"])
        description_match, description_total = self.catalog.duplicate_target_page(
            query="Other notes",
        )
        self.assertEqual(description_total, 1)
        self.assertEqual(description_match[0]["record_count"], 2)
        self.assertEqual(self.catalog.duplicate_target_page(release_id="missing")[1], 0)
        self.assertEqual(self.catalog.connection.execute(
            "SELECT COUNT(*) FROM textures"
        ).fetchone()[0], 8)
        for values in ({"limit": 0}, {"limit": 501}, {"offset": -1}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.catalog.duplicate_target_page(**values)

    def test_duplicate_target_discovery_on_read_only_connection(self):
        path = self.root / "catalog.sqlite"
        writer = SQLiteCatalog(path)
        self.addCleanup(writer.close)
        writer.import_records([self.record("one"), self.record("two")])
        reader = SQLiteCatalog.open_reader(path)
        self.addCleanup(reader.close)
        rows, total = reader.duplicate_target_page()
        self.assertEqual(total, 1)
        self.assertEqual(reader.duplicate_target_members(rows[0]["representative_id"])[1], 2)

    def test_duplicate_target_consolidation_preserves_related_records_and_undo(self):
        keep_file = self.local_file("keeper/target.png", b"original dump")
        source_file = self.local_file("source/target.png", b"replacement")
        keeper = self.record(
            "keeper", filename="00000000ABCDEF01.png",
            description="Keeper description", tags=("shared", "keeper"),
            metadata={"display_name": "Keeper name", "manual": "keep"},
        )
        source = self.record(
            "source", filename="00000000ABCDEF01.DDS",
            description="Source description", tags=("shared", "source"),
            metadata={"display_name": "Source name", "extra": "preserved"},
        )
        source["pcsx2_identifier"] = keeper["pcsx2_identifier"].lower()
        self.catalog.import_records([keeper, source])
        other = self.record(
            "external", filename="external.png", description="external",
        )
        self.catalog.import_records([other])

        role = self.catalog.add_texture_role("LOD member")
        family = self.catalog.create_entity("Stone arch LODs", "LOD family")
        object_entity = self.catalog.create_entity("Stone arch", "Object")
        category_a = self.catalog.add_category("Architecture")
        category_b = self.catalog.add_category("Ruins")
        with self.catalog.transaction() as connection:
            for texture_id, path, file_hash, usage, entity_id, category in (
                ("keeper", keep_file, "a" * 64, "LOD 0", family, category_a),
                ("source", source_file, "b" * 64, "LOD 1", family, category_b),
            ):
                path_key = str(path).replace("\\", "/").casefold()
                connection.execute(
                    """INSERT INTO texture_file_versions(
                           id,texture_id,local_path,local_path_key,file_sha256,
                           source_kind,classification,classification_status,workflow_status,
                           available
                       ) VALUES(?,?,?,?,?,'dump','original','confirmed','confirmed',1)""",
                    (f"version-{texture_id}", texture_id, str(path), path_key, file_hash),
                )
                connection.execute(
                    """INSERT INTO texture_entity_associations(
                           id,texture_id,entity_id,role_id,usage_context,
                           confirmation_status,metadata_json
                       ) VALUES(?,?,?,?,?,'confirmed','{}')""",
                    (f"family-{texture_id}", texture_id, family, role, usage),
                )
                connection.execute(
                    """INSERT INTO texture_categories(
                           texture_id,category_id,confirmation_status
                       ) VALUES(?,?,'confirmed')""",
                    (texture_id, category),
                )
                connection.execute(
                    "INSERT INTO search_terms(texture_id,term) VALUES(?,?)",
                    (texture_id, f"term-{texture_id}"),
                )
                connection.execute(
                    "INSERT INTO texture_hashes(texture_id,kind,value) VALUES(?,?,?)",
                    (texture_id, "test", f"hash-{texture_id}"),
                )
                connection.execute(
                    """INSERT INTO record_revisions(
                           texture_id,contributor_id,revision,created_at,payload_json,
                           moderation_status
                       ) VALUES(?,NULL,1,?,?,?)""",
                    (texture_id, f"2026-01-0{1 if texture_id == 'keeper' else 2}T00:00:00Z",
                     f'{{"history":"{texture_id}"}}', "accepted"),
                )
            connection.execute(
                """INSERT INTO texture_entity_associations(
                       id,texture_id,entity_id,role_id,usage_context,
                       confirmation_status,metadata_json
                   ) VALUES('source-object','source',?,?,'surface','suggested','{}')""",
                (object_entity, role),
            )
            connection.execute(
                """INSERT INTO texture_entity_associations(
                       id,texture_id,entity_id,role_id,usage_context,
                       confirmation_status,metadata_json
                   ) VALUES('keeper-object','keeper',?,?,'surface','confirmed',
                       '{"material":"stone"}')""",
                (object_entity, role),
            )
            connection.execute(
                """UPDATE texture_entity_associations SET metadata_json='{"material":"wood"}'
                   WHERE id='source-object'"""
            )
            connection.execute(
                """INSERT INTO image_fingerprints(
                       id,texture_id,file_version_id,image_role,algorithm,algorithm_version,
                       digest,source_file_sha256,width,height,characteristics_json
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "source-fingerprint", "source", "version-source", "original",
                    "phash64", 1, "abcdef0123456789", "b" * 64, 64, 64, "{}",
                ),
            )
            connection.execute(
                """INSERT INTO atlas_regions(
                       id,texture_id,file_version_id,reference_width,reference_height,
                       x_norm,y_norm,width_norm,height_norm,pixel_x,pixel_y,pixel_width,
                       pixel_height,name
                   ) VALUES('source-atlas','source','version-source',64,64,
                       0,0,0.5,0.5,0,0,32,32,'Atlas part')"""
            )
            connection.execute(
                """INSERT INTO atlas_region_search_terms(region_id,texture_id,term)
                   VALUES('source-atlas','source','atlas-query')"""
            )
            connection.execute(
                """INSERT INTO texture_relationships(
                       source_texture_id,target_texture_id,relation_type
                   ) VALUES('source','external','related')"""
            )
            connection.execute(
                """INSERT INTO visual_assets(id,decoded_pixel_hash,metadata_json)
                   VALUES('asset-source','unique-pixels','{}')"""
            )
            connection.execute(
                """INSERT INTO visual_asset_textures(visual_asset_id,texture_id)
                   VALUES('asset-source','source')"""
            )
            connection.execute(
                """INSERT INTO atlas_region_revisions(region_id,revision,created_at,payload_json)
                   VALUES('source-atlas',1,'2026-01-02T00:00:00Z','{}')"""
            )

        conflicts = self.catalog.duplicate_target_merge_conflicts("keeper", ["source"])
        self.assertEqual(
            {item["texture_id"] for item in conflicts["description"]},
            {"keeper", "source"},
        )
        self.assertEqual(
            {item["texture_id"] for item in conflicts["metadata:display_name"]},
            {"keeper", "source"},
        )
        association_conflict = next(
            field for field in conflicts if field.startswith("association_metadata:")
        )
        self.assertEqual(
            {item["texture_id"] for item in conflicts[association_conflict]},
            {"keeper", "source"},
        )
        before_count = self.catalog.connection.execute(
            "SELECT COUNT(*) FROM textures"
        ).fetchone()[0]
        with self.assertRaisesRegex(ValueError, "Choose which record"):
            self.catalog.consolidate_duplicate_target_records("keeper", ["source"])
        self.assertEqual(
            self.catalog.connection.execute("SELECT COUNT(*) FROM textures").fetchone()[0],
            before_count,
        )

        undo_token = self.catalog.create_catalog_undo_capture()
        outcome = self.catalog.consolidate_duplicate_target_records(
            "keeper", ["source"],
            conflict_choices={
                "description": "source", "metadata:display_name": "keeper",
                association_conflict: "source",
            },
        )
        self.assertEqual(outcome["merged_records"], 1)
        self.assertEqual(outcome["moved_versions"], 1)
        self.assertEqual(outcome["preserved_revisions"], 1)
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(undo_token), 0)
        self.assertIsNone(self.catalog.get_texture("source"))
        merged = self.catalog.get_texture("keeper")
        self.assertEqual(merged["description"], "Source description")
        self.assertEqual(merged["tags"], ["shared", "keeper", "source"])
        self.assertEqual(merged["metadata"]["display_name"], "Keeper name")
        self.assertEqual(merged["metadata"]["extra"], "preserved")
        self.assertEqual(len(self.catalog.file_versions("keeper")), 2)
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT file_version_id FROM image_fingerprints WHERE id='source-fingerprint'"
            ).fetchone()[0],
            "version-source",
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT texture_id,file_version_id FROM atlas_regions WHERE id='source-atlas'"
            ).fetchone()[:],
            ("keeper", "version-source"),
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT texture_id FROM atlas_region_search_terms WHERE region_id='source-atlas'"
            ).fetchone()[0],
            "keeper",
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM atlas_region_revisions WHERE region_id='source-atlas'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM texture_entity_associations WHERE texture_id='keeper'"
            ).fetchone()[0],
            3,
        )
        self.assertEqual(
            json.loads(self.catalog.connection.execute(
                """SELECT metadata_json FROM texture_entity_associations
                   WHERE id='keeper-object'"""
            ).fetchone()[0])["material"],
            "wood",
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM texture_categories WHERE texture_id='keeper'"
            ).fetchone()[0],
            2,
        )
        search_terms = {row[0] for row in self.catalog.connection.execute(
            "SELECT term FROM search_terms WHERE texture_id='keeper'"
        )}
        self.assertTrue({"term-keeper", "term-source"} <= search_terms)
        self.assertEqual(
            {row[0] for row in self.catalog.connection.execute(
                "SELECT value FROM texture_hashes WHERE texture_id='keeper'"
            )},
            {"hash-keeper", "hash-source"},
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM visual_asset_textures "
                "WHERE visual_asset_id='asset-source' AND texture_id='keeper'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM texture_relationships "
                "WHERE source_texture_id='keeper' AND target_texture_id='external'"
            ).fetchone()[0],
            1,
        )
        revisions = list(self.catalog.connection.execute(
            "SELECT revision,payload_json FROM record_revisions "
            "WHERE texture_id='keeper' ORDER BY revision"
        ))
        self.assertEqual({row["payload_json"] for row in revisions},
                         {'{"history":"keeper"}', '{"history":"source"}'})

        self.catalog.apply_catalog_undo_capture(undo_token, undo=True)
        self.assertIsNotNone(self.catalog.get_texture("source"))
        self.assertEqual(len(self.catalog.file_versions("keeper")), 1)
        self.assertEqual(len(self.catalog.file_versions("source")), 1)
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM image_fingerprints WHERE texture_id='source'"
            ).fetchone()[0],
            1,
        )
        self.catalog.apply_catalog_undo_capture(undo_token, undo=False)
        self.assertIsNone(self.catalog.get_texture("source"))
        self.assertEqual(len(self.catalog.file_versions("keeper")), 2)

        self.assertEqual(keep_file.read_bytes(), b"original dump")
        self.assertEqual(source_file.read_bytes(), b"replacement")

    def test_duplicate_target_consolidation_rejects_identity_and_metadata_conflicts(self):
        different_release = self.record(
            "same-target", serial="SLUS-12345", filename="00000000ABCDEF01.DDS",
        )
        different_release["revision"] = "2.00"
        self.catalog.import_records([
            self.record("one", serial="SLUS-12345"),
            self.record("two", serial="SLUS-54321"),
            self.record("other-release", serial="SLUS-12345", filename="other-target.png"),
            different_release,
        ])
        self.catalog.connection.execute(
            """UPDATE textures SET pcsx2_identifier='00000000abcdef01'
               WHERE id='same-target'"""
        )
        self.catalog.connection.execute(
            """UPDATE textures SET pcsx2_identifier='00000000ABCDEF01'
               WHERE id='one'"""
        )
        self.catalog.connection.execute(
            """UPDATE textures SET pcsx2_identifier='00000000abcdef01'
               WHERE id='two'"""
        )
        for keeper, sources in (
            ("one", ["two"]), ("one", ["other-release"]),
            ("one", ["same-target"]),
        ):
            with self.subTest(keeper=keeper, sources=sources), self.assertRaises(ValueError):
                self.catalog.consolidate_duplicate_target_records(keeper, sources)
        with self.assertRaises(ValueError):
            self.catalog.consolidate_duplicate_target_records("one", ["one"])
        with self.assertRaises(ValueError):
            self.catalog.duplicate_target_merge_conflicts("one", "two")

    def test_duplicate_target_consolidation_rolls_back_conflicting_local_versions(self):
        self.catalog.import_records([
            self.record("keep", filename="target.png"),
            self.record("source", filename="target.dds"),
        ])
        self.catalog.connection.execute(
            """UPDATE textures SET pcsx2_identifier='target' WHERE id IN ('keep','source')"""
        )
        with self.catalog.transaction() as connection:
            for texture_id, version_id, classification, status in (
                ("keep", "version-keep", "original", "confirmed"),
                ("source", "version-source", "replacement", "suggested"),
            ):
                connection.execute(
                    """INSERT INTO texture_file_versions(
                           id,texture_id,local_path,local_path_key,file_sha256,classification,
                           classification_status,workflow_status
                       ) VALUES(?,?,?,?,?,?,?,'unverified')""",
                    (
                        version_id, texture_id, "/shared/texture.png", "/shared/texture.png",
                        "c" * 64, classification, status,
                    ),
                )
        with self.assertRaisesRegex(ValueError, "conflicting evidence or classification"):
            self.catalog.consolidate_duplicate_target_records("keep", ["source"])
        self.assertIsNotNone(self.catalog.get_texture("source"))
        self.assertEqual(len(self.catalog.file_versions("keep")), 1)
        self.assertEqual(len(self.catalog.file_versions("source")), 1)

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

    def test_accept_folder_hints_creates_release_entities_and_preserves_contexts(self):
        first_path = self.local_file(
            "Sly3/Characters/Sly/Head/Hair/face.png", b"local texture",
        )
        second_path = self.local_file(
            "Sly3/Characters/Sly/Head/body.png", b"another release texture",
        )
        first = self.record(
            "sly-release-one", serial="SCUS-97464", game="Sly 3",
            path=first_path, filename="face.png",
        )
        second = self.record(
            "sly-release-two", serial="SCUS-97464", game="Sly 3",
            path=second_path, filename="body.png",
        )
        second["revision"] = "2.00"
        self.catalog.import_records([first, second])

        root = self.root / "Sly3"
        page, cursor = self.catalog.semantic_folder_suggestions_page(root)
        self.assertIsNone(cursor)
        candidates = {
            item["texture_id"]: item for item in page
            if item["category_id"] == "builtin:characters"
            and item.get("entity_name") == "Sly"
        }
        self.assertEqual(set(candidates), {"sly-release-one", "sly-release-two"})
        first_suggestion = candidates["sly-release-one"]
        # This test accepts the ambiguous Head/Hair context after the reviewer
        # explicitly resolves its conflicting role evidence as Head.
        first_suggestion["role"] = "Head"
        self.assertEqual(first_suggestion["role"], "Head")
        self.assertEqual(first_suggestion["usage_context"], "head; hair")
        matching, _ = self.catalog.semantic_folder_suggestions_page(
            root, query=" hair ",
        )
        self.assertEqual([item["texture_id"] for item in matching], ["sly-release-one"])
        self.assertEqual(
            self.catalog.semantic_folder_suggestion_count(root), len(page),
        )
        self.assertEqual(
            self.catalog.semantic_folder_suggestion_count(root, query="hair"), 1,
        )

        first_entity_id = self.catalog.create_entity(
            "Sly", "Character", game_id=first_suggestion["game_id"],
            confirmation_status="suggested",
        )
        association_id = self.catalog.associate_texture(
            "sly-release-one", first_entity_id, role="Head",
            usage_context="head", confirmation_status="suggested",
            metadata={"review_note": "Keep this association note."},
        )
        undo_token = self.catalog.create_catalog_undo_capture()
        self.assertEqual(
            self.catalog.accept_semantic_folder_suggestions(list(candidates.values())), 2,
        )
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(undo_token), 0)

        associations = self.catalog.texture_entities("sly-release-one")
        self.assertEqual(
            {(row["role"], row["usage_context"]) for row in associations},
            {("Head", "head"), ("Head", "hair")},
        )
        preserved = self.catalog.connection.execute(
            """SELECT confirmation_status,metadata_json
               FROM texture_entity_associations WHERE id=?""",
            (association_id,),
        ).fetchone()
        self.assertEqual(preserved["confirmation_status"], "confirmed")
        self.assertEqual(json.loads(preserved["metadata_json"]), {
            "review_note": "Keep this association note.",
        })
        entities = list(self.catalog.connection.execute(
            """SELECT e.id,e.confirmation_status,eg.game_id
               FROM entities e
               JOIN entity_types et ON et.id=e.entity_type_id
               JOIN entity_games eg ON eg.entity_id=e.id
               WHERE e.name='Sly' COLLATE NOCASE AND et.name='Character' COLLATE NOCASE
               ORDER BY eg.game_id"""
        ))
        self.assertEqual(len(entities), 2)
        self.assertEqual(
            {row["game_id"] for row in entities},
            {candidates["sly-release-one"]["game_id"],
             candidates["sly-release-two"]["game_id"]},
        )
        self.assertEqual({row["confirmation_status"] for row in entities}, {"confirmed"})
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM entity_categories WHERE entity_id=?",
                (first_entity_id,),
            ).fetchone()[0],
            1,
        )
        self.catalog.apply_catalog_undo_capture(undo_token, undo=True)
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM texture_categories "
                "WHERE texture_id IN ('sly-release-one','sly-release-two')",
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT confirmation_status FROM entities WHERE id=?",
                (first_entity_id,),
            ).fetchone()[0],
            "suggested",
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT confirmation_status FROM texture_entity_associations WHERE id=?",
                (association_id,),
            ).fetchone()[0],
            "suggested",
        )
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM texture_entity_associations "
                "WHERE texture_id='sly-release-one'",
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.catalog.connection.execute(
                """SELECT COUNT(*) FROM entities e
                   JOIN entity_games eg ON eg.entity_id=e.id
                   WHERE e.name='Sly' COLLATE NOCASE
                     AND eg.game_id=?""",
                (candidates["sly-release-two"]["game_id"],),
            ).fetchone()[0],
            0,
        )
        self.catalog.apply_catalog_undo_capture(undo_token, undo=False)
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM texture_categories "
                "WHERE texture_id IN ('sly-release-one','sly-release-two')",
            ).fetchone()[0],
            2,
        )
        self.assertEqual(
            self.catalog.accept_semantic_folder_suggestions([first_suggestion]), 0,
        )

    def test_folder_filename_suggestion_is_not_documentation(self):
        self.catalog.import_records([
            self.record(
                "suggested-only",
                description="Organized dumps / Characters / Dragon Nanny",
                metadata={"description_origin": "folder_filename_suggestion"},
            ),
        ])

        coverage = self.catalog.coverage_summary()
        self.assertEqual(coverage["documented_targets"], 0)
        self.assertEqual(coverage["suggested_targets"], 1)
        self.assertEqual(coverage["undocumented_targets"], 0)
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

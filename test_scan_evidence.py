import hashlib
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from database import SQLiteCatalog
from scan_evidence import (
    ScanCatalogEvidence, ScanEvidenceCancelled, inspect_catalog_evidence,
)


class ScanCatalogEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.catalog_path = self.root / "catalog.sqlite"
        self.catalog = SQLiteCatalog(self.catalog_path)
        self.addCleanup(self.catalog.close)
        self._add_texture("target-a", "slot-a", "target-a.png")

    @staticmethod
    def _record(identifier="slot-a", filename="target-a.png", **overrides):
        record = {
            "game": "Example Game",
            "game_serial": "SLUS 12345",
            "executable_crc": "AB12CD34",
            "region": "NTSC-U",
            "revision": "1.01",
            "pcsx2_identifier": identifier,
            "pcsx2_identifier_explicit": True,
            "file_name": filename,
            "source_kind": "replacement",
        }
        record.update(overrides)
        return record

    def _add_texture(self, texture_id, identifier, filename, **overrides):
        image = self.root / f"{texture_id}.png"
        content = b"catalog-local-version"
        image.write_bytes(content)
        record = self._record(
            identifier, filename, id=texture_id, path=str(image),
            file_sha256=hashlib.sha256(content).hexdigest(),
        )
        record.update(overrides)
        self.catalog.import_records([record])

    @staticmethod
    def _card(sequence, **overrides):
        record = ScanCatalogEvidenceTests._record(**overrides)
        return {"sequence": sequence, "record": record}

    def test_exact_release_and_target_match_reports_known_local_version(self):
        texture = self.catalog.get_texture("target-a")
        result = ScanCatalogEvidence(self.catalog_path).inspect_page([
            self._card(
                41, path=texture["path"], file_sha256=texture["file_sha256"],
                game="A different searchable display title",
            ),
        ])[0]

        self.assertEqual(result["sequence"], 41)
        self.assertEqual(result["status"], "known_target")
        self.assertEqual(result["target_identifier"], "slot-a")
        self.assertEqual(result["textures"][0]["texture_id"], "target-a")
        self.assertTrue(result["has_known_local_version"])
        self.assertEqual(result["matched_local_version_id"], result["local_versions"][0]["version_id"])
        self.assertEqual(result["local_versions"][0]["classification"], "replacement")
        self.assertEqual(result["local_version_status"], "matched")
        self.assertNotIn("local_path", result["local_versions"][0])

    def test_same_target_with_new_path_or_content_is_not_a_known_local_version(self):
        texture = self.catalog.get_texture("target-a")
        staged = self._card(
            42, path=str(self.root / "different.png"),
            file_sha256="b" * 64,
        )
        result = ScanCatalogEvidence(self.catalog_path).inspect_page([staged])[0]

        self.assertEqual(result["status"], "known_target")
        self.assertFalse(result["has_known_local_version"])
        self.assertEqual(result["local_version_status"], "new_or_changed")
        self.assertIsNone(result["matched_local_version_id"])
        self.assertEqual(
            result["competing_replacements"][0]["version_id"],
            result["local_versions"][0]["version_id"],
        )
        self.assertEqual(
            result["competing_replacements"][0]["content_evidence"],
            ["file_sha256"],
        )
        self.assertNotEqual(texture["path"], staged["record"]["path"])

    def test_target_filename_uses_catalog_extension_normalization(self):
        result = ScanCatalogEvidence(self.catalog_path).inspect_page([
            self._card(43, file_name="target-a.dds"),
        ])[0]

        self.assertEqual(result["status"], "known_target")
        self.assertEqual(result["textures"][0]["texture_id"], "target-a")

    def test_known_target_exposes_only_bounded_confirmed_path_free_documentation(self):
        target = self.catalog.get_texture("target-a")
        release_id = target["game_id"]
        category_id = self.catalog.add_category("/home/private/catalog-label")
        self.catalog.set_texture_category(
            "target-a", category_id, confirmation_status="confirmed",
        )
        suggested_category_id = self.catalog.add_category("Review only")
        self.catalog.set_texture_category(
            "target-a", suggested_category_id, confirmation_status="suggested",
        )
        entity_id = self.catalog.create_entity(
            "Safe Character", "Character",
            game_id=release_id, confirmation_status="confirmed",
        )
        self.catalog.associate_texture(
            "target-a", entity_id, role="Body", usage_context="/private/scene",
            confirmation_status="confirmed",
        )
        unsafe_entity_id = self.catalog.create_entity(
            r"C:\Users\private\entity-label", "Character",
            game_id=release_id, confirmation_status="confirmed",
        )
        self.catalog.associate_texture(
            "target-a", unsafe_entity_id, role="Face",
            confirmation_status="confirmed",
        )
        lod_id = self.catalog.create_entity(
            "Known LOD family", "LOD family", game_id=release_id,
            confirmation_status="confirmed",
            metadata={"lod_release_game_id": release_id},
        )
        self.catalog.associate_texture(
            "target-a", lod_id, role="Member", confirmation_status="confirmed",
        )
        self.catalog.connection.execute(
            """UPDATE texture_file_versions
               SET classification_status='confirmed',workflow_status='confirmed',
                   replacement_location='active'
               WHERE texture_id='target-a'""",
        )
        self.catalog.connection.commit()
        self._add_texture("target-b", "slot-b", "target-b.png")
        self.catalog.connection.execute(
            """INSERT INTO texture_entity_associations(
                   id,texture_id,entity_id,role_id,confirmation_status
               ) SELECT 'lod-member-b','target-b',?,id,'confirmed'
                 FROM texture_roles WHERE name='Member' COLLATE NOCASE""",
            (lod_id,),
        )
        self.catalog.connection.execute(
            """INSERT INTO texture_relationships(
                   source_texture_id,target_texture_id,relation_type
               ) VALUES('target-a','target-b','variant_of')""",
        )
        self.catalog.connection.commit()

        result = ScanCatalogEvidence(self.catalog_path).inspect_page([
            self._card(44),
        ])[0]

        documentation = result["target_documentation"]
        self.assertEqual(documentation["status"], "confirmed")
        self.assertEqual(
            [item["category_id"] for item in documentation["categories"]],
            [category_id],
        )
        self.assertEqual(documentation["categories"][0]["confirmation_status"], "confirmed")
        body_association = next(
            item for item in documentation["associations"] if item["role"] == "Body"
        )
        self.assertEqual(body_association["usage_context"], "")
        self.assertTrue(documentation["lod_family_members"])
        self.assertEqual(
            documentation["texture_relationships"][0]["relation_type"],
            "variant_of",
        )
        self.assertEqual(result["version_context"][0]["replacement_location"], "active")
        self.assertEqual(result["version_context"][0]["confirmation_status"], "confirmed")
        self.assertNotIn(str(self.root), str(documentation))
        self.assertNotIn("private", str(documentation).casefold())
        self.assertNotIn(str(self.root), str(result["version_context"]))

    def test_target_documentation_results_are_candidate_bounded(self):
        self.catalog.set_texture_category(
            "target-a", self.catalog.add_category("First"),
            confirmation_status="confirmed",
        )
        self.catalog.set_texture_category(
            "target-a", self.catalog.add_category("Second"),
            confirmation_status="confirmed",
        )

        result = ScanCatalogEvidence(
            self.catalog_path, max_candidates=1,
        ).inspect_page([self._card(45)])[0]

        documentation = result["target_documentation"]
        self.assertEqual(len(documentation["categories"]), 1)
        self.assertTrue(documentation["truncated"])

    def test_resolved_release_with_missing_target_is_new_target_not_hash_match(self):
        self._add_texture(
            "target-by-same-hash", "other-slot", "other.png",
            file_sha256="a" * 64,
        )
        card = self._card(2, pcsx2_identifier="new-slot", file_name="new.png")
        card["record"]["file_sha256"] = "a" * 64

        result = ScanCatalogEvidence(self.catalog_path).inspect_page([card])[0]

        self.assertEqual(result["status"], "new_target")
        self.assertEqual(result["textures"], [])
        self.assertEqual(result["reason"], "no_exact_target_match")

    def test_new_target_gets_only_bounded_review_only_image_category_hints(self):
        staged_path = self.root / "new-target.png"
        staged_path.write_bytes(b"local image")
        release_id = self.catalog.get_texture("target-a")["game_id"]
        examples = [{
            "release_id": release_id,
            "classification_status": "confirmed",
            "category_id": "builtin:environment",
            "fingerprint": {"version": 1},
        }]
        suggestion = {
            "category_id": "builtin:environment",
            "confidence": 0.6,
            "evidence": ["similar structure to a confirmed example"],
            "status": "suggested",
            "entity_name": "Forest",
            "detail_source": "folder",
            "visual_matches": [{
                "texture_id": "confirmed-example",
                "pcsx2_identifier": "known-slot",
                "image_role": "original",
                "perceptual_distance": 8,
                "normalized_rgb_difference": 0.257,
                "color_histogram_distance": 0.0,
            }],
            "path": str(self.root / "must-not-leak.png"),
        }
        with (
            patch("image_fingerprints.fingerprint_file", return_value={"version": 1}) as fingerprint,
            patch(
                "database.SQLiteCatalog.get_confirmed_image_content_examples",
                return_value=examples,
            ) as confirmed_examples,
            patch("image_fingerprints.suggest_image_content", return_value=[suggestion]) as suggest,
        ):
            result = ScanCatalogEvidence(self.catalog_path).inspect_page(
                [self._card(
                    14,
                    pcsx2_identifier="new-slot",
                    file_name="new.png",
                    path=str(staged_path),
                    folder="characters/Forest",
                )],
                include_image_content=True,
            )[0]

        self.assertEqual(result["status"], "new_target")
        self.assertEqual(result["image_content_status"], "candidates")
        self.assertEqual(result["image_content_suggestions"], [{
            "category_id": "builtin:environment",
            "confidence": 0.6,
            "evidence": ["similar structure to a confirmed example"],
            "status": "suggested",
            "entity_name": "Forest",
            "visual_matches": [{
                "texture_id": "confirmed-example",
                "pcsx2_identifier": "known-slot",
                "image_role": "original",
                "perceptual_distance": 8,
                "normalized_rgb_difference": 0.257,
                "color_histogram_distance": 0.0,
            }],
        }])
        self.assertNotIn("path", str(result["image_content_suggestions"]))
        fingerprint.assert_called_once_with(str(staged_path))
        confirmed_examples.assert_called_once_with(release_id, limit=64)
        self.assertEqual(suggest.call_args.kwargs["release_id"], release_id)
        self.assertEqual(
            suggest.call_args.kwargs["folder_components"],
            ["characters", "Forest"],
        )

    def test_new_target_suggests_shared_semantics_only_with_multiple_same_release_matches(self):
        self._add_texture("example-b", "slot-b", "example-b.png")
        release_id = self.catalog.get_texture("target-a")["game_id"]
        category_id = self.catalog.add_category("Characters")
        role_entities = []
        for texture_id in ("target-a", "example-b"):
            self.catalog.set_texture_category(
                texture_id, category_id, confirmation_status="confirmed",
            )
            entity_id = self.catalog.create_entity(
                f"Character {texture_id}", "Character", game_id=release_id,
                confirmation_status="confirmed",
            )
            role_entities.append(entity_id)
            self.catalog.associate_texture(
                texture_id, entity_id, role="Body", usage_context="cutscene",
                confirmation_status="confirmed",
            )
        examples = [
            {
                "release_id": release_id,
                "classification_status": "confirmed",
                "category_id": category_id,
                "texture_id": texture_id,
                "fingerprint": {
                    "fingerprints": [{
                        "algorithm": "rgba_sha256", "version": 1, "digest": "a" * 64,
                    }],
                },
            }
            for texture_id in ("target-a", "example-b")
        ]
        with (
            patch(
                "image_fingerprints.fingerprint_file",
                return_value={
                    "file_sha256": "c" * 64,
                    "fingerprints": [{
                        "algorithm": "rgba_sha256", "version": 1, "digest": "a" * 64,
                    }],
                },
            ),
            patch(
                "database.SQLiteCatalog.get_confirmed_image_content_examples",
                return_value=examples,
            ),
            patch("image_fingerprints.suggest_image_content", return_value=[]),
        ):
            result = ScanCatalogEvidence(self.catalog_path).inspect_page(
                [self._card(
                    46, pcsx2_identifier="new-slot", file_name="new.png",
                    path=str(self.root / "new.png"),
                )],
                include_image_content=True,
            )[0]

        suggestions = result["semantic_suggestions"]
        self.assertEqual(result["image_content_suggestions"], [])
        self.assertEqual(result["image_content_status"], "no_candidates")
        self.assertEqual(
            {item["kind"] for item in suggestions},
            {"category", "entity_type", "role", "usage_context"},
        )
        self.assertTrue(all(item["status"] == "suggested" for item in suggestions))
        self.assertTrue(all(item["support_count"] == 2 for item in suggestions))
        self.assertNotIn("Character target-a", str(suggestions))
        self.assertNotIn(role_entities[0], str(suggestions))

    def test_new_target_semantics_ignore_confirmed_examples_from_another_release(self):
        self._add_texture("example-b", "slot-b", "example-b.png")
        release_id = self.catalog.get_texture("target-a")["game_id"]
        category_id = self.catalog.add_category("Characters")
        for texture_id in ("target-a", "example-b"):
            self.catalog.set_texture_category(
                texture_id, category_id, confirmation_status="confirmed",
            )
        examples = [
            {
                "release_id": release_id if texture_id == "target-a" else "other-release",
                "classification_status": "confirmed",
                "category_id": category_id,
                "texture_id": texture_id,
                "fingerprint": {
                    "fingerprints": [{
                        "algorithm": "rgba_sha256", "version": 1, "digest": "a" * 64,
                    }],
                },
            }
            for texture_id in ("target-a", "example-b")
        ]
        with (
            patch(
                "image_fingerprints.fingerprint_file",
                return_value={"fingerprints": [{
                    "algorithm": "rgba_sha256", "version": 1, "digest": "a" * 64,
                }]},
            ),
            patch(
                "database.SQLiteCatalog.get_confirmed_image_content_examples",
                return_value=examples,
            ),
            patch("image_fingerprints.suggest_image_content", return_value=[]),
        ):
            result = ScanCatalogEvidence(self.catalog_path).inspect_page(
                [self._card(
                    47, pcsx2_identifier="new-slot", file_name="new.png",
                    path=str(self.root / "new.png"),
                )],
                include_image_content=True,
            )[0]

        self.assertEqual(result["semantic_suggestions"], [])

    def test_stale_staged_hash_suppresses_image_content_suggestions(self):
        staged = self._card(
            48, pcsx2_identifier="new-slot", file_name="new.png",
            path=str(self.root / "new.png"), file_sha256="a" * 64,
        )
        with (
            patch(
                "image_fingerprints.fingerprint_file",
                return_value={
                    "file_sha256": "b" * 64,
                    "fingerprints": [{
                        "algorithm": "rgba_sha256", "version": 1, "digest": "c" * 64,
                    }],
                },
            ),
            patch("image_fingerprints.suggest_image_content") as suggest,
        ):
            result = ScanCatalogEvidence(self.catalog_path).inspect_page(
                [staged], include_image_content=True,
            )[0]

        self.assertEqual(result["image_content_status"], "stale_scan_hash")
        self.assertEqual(result["image_content_suggestions"], [])
        self.assertEqual(result["semantic_suggestions"], [])
        suggest.assert_not_called()

    def test_ambiguous_release_never_generates_image_category_hints(self):
        self.catalog.connection.execute(
            """INSERT INTO games(id,title,disc_serial,executable_crc,region,revision)
               VALUES(?,?,?,?,?,?)""",
            ("duplicate-release", "Example Game", "SLUS-12345", "AB12CD34",
             "NTSC-U", "1.01"),
        )
        self.catalog.connection.commit()
        with patch("image_fingerprints.fingerprint_file") as fingerprint:
            result = ScanCatalogEvidence(self.catalog_path).inspect_page(
                [self._card(15, path=str(self.root / "new-target.png"))],
                include_image_content=True,
            )[0]

        self.assertEqual(result["status"], "ambiguous_release")
        self.assertEqual(result["image_content_status"], "unavailable")
        self.assertEqual(result["image_content_suggestions"], [])
        fingerprint.assert_not_called()

    def test_unavailable_staged_image_leaves_visual_hints_empty(self):
        result = ScanCatalogEvidence(self.catalog_path).inspect_page(
            [self._card(
                16,
                pcsx2_identifier="new-slot",
                file_name="new.png",
                path=str(self.root / "missing.png"),
            )],
            include_image_content=True,
        )[0]

        self.assertEqual(result["status"], "new_target")
        self.assertEqual(result["image_content_status"], "local_image_unavailable")
        self.assertEqual(result["image_content_suggestions"], [])

    def test_duplicate_full_release_is_ambiguous_and_not_matched(self):
        self.catalog.connection.execute(
            """INSERT INTO games(id,title,disc_serial,executable_crc,region,revision)
               VALUES(?,?,?,?,?,?)""",
            ("duplicate-release", "Example Game", "SLUS-12345", "AB12CD34",
             "NTSC-U", "1.01"),
        )
        self.catalog.connection.commit()

        result = ScanCatalogEvidence(self.catalog_path).inspect_page([
            self._card(6),
        ])[0]

        self.assertEqual(result["status"], "ambiguous_release")
        self.assertEqual(result["textures"], [])
        self.assertIsNone(result["release_id"])

    def test_missing_and_conflicting_release_fields_are_unconfirmed(self):
        missing = self._card(7, revision="")
        conflict = self._card(8, disc_serial="SLES-54321")

        results = ScanCatalogEvidence(self.catalog_path).inspect_page([missing, conflict])

        self.assertEqual(results[0]["status"], "missing_identity")
        self.assertEqual(results[1]["status"], "unconfirmed_conflict")
        self.assertEqual(results[1]["reason"], "conflicting_release_fields")

    def test_other_release_is_not_used_as_a_target_match(self):
        result = ScanCatalogEvidence(self.catalog_path).inspect_page([
            self._card(9, revision="1.02"),
        ])[0]

        self.assertEqual(result["status"], "unconfirmed_release")
        self.assertEqual(result["textures"], [])

    def test_unsupported_serial_remains_unconfirmed(self):
        result = ScanCatalogEvidence(self.catalog_path).inspect_page([
            self._card(12, game_serial="SLAE-12345"),
        ])[0]

        self.assertEqual(result["status"], "missing_identity")
        self.assertEqual(result["textures"], [])

    def test_truncated_exact_target_inspection_never_claims_new_target(self):
        game_id = self.catalog.connection.execute(
            "SELECT game_id FROM textures WHERE id='target-a'",
        ).fetchone()["game_id"]
        self.catalog.connection.execute(
            """INSERT INTO textures(id,game_id,pcsx2_filename,pcsx2_identifier)
               VALUES(?,?,?,?)""",
            ("target-duplicate", game_id, "target-a.png", "slot-a"),
        )
        self.catalog.connection.commit()

        result = ScanCatalogEvidence(
            self.catalog_path, max_candidates=1,
        ).inspect_page([self._card(13)])[0]

        self.assertEqual(result["status"], "evidence_truncated")
        self.assertTrue(result["candidate_inspection_truncated"])
        self.assertEqual(result["textures"], [])

    def test_lod_is_gated_on_indexed_fingerprints_and_marked_candidate(self):
        no_fingerprints = ScanCatalogEvidence(self.catalog_path).inspect_page(
            [self._card(10)], include_lod=True,
        )[0]
        self.assertEqual(no_fingerprints["lod_status"], "insufficient_indexed_fingerprints")

        fingerprint = {
            "algorithm": "phash64",
            "version": 1,
            "digest": "0123456789abcdef",
            "width": 32,
            "height": 32,
            "characteristics": {},
        }
        self.catalog._insert_image_fingerprint(
            self.catalog.connection, "target-a", fingerprint,
        )
        self.catalog.connection.commit()
        candidate = {
            "texture_id": "candidate",
            "record": {
                "pcsx2_identifier": "candidate-target",
                "file_name": "candidate.png",
                "path": "/private/local/path.png",
            },
            "image_info": {"width": 64, "height": 64},
            "confidence": "medium",
            "confidence_score": 65,
            "lod_explanation": ["similar image shape"],
        }
        with patch.object(
            SQLiteCatalog, "suggest_lod_candidates", return_value=[candidate],
        ) as suggest:
            result = ScanCatalogEvidence(self.catalog_path).inspect_page(
                [self._card(11)], include_lod=True,
            )[0]

        suggest.assert_called_once()
        self.assertEqual(result["lod_status"], "candidates")
        self.assertEqual(result["lod_candidates"][0]["review_status"], "candidate")
        self.assertNotIn("path", result["lod_candidates"][0])

    def test_page_bound_sequence_and_catalog_read_only_safety(self):
        evidence = ScanCatalogEvidence(self.catalog_path, max_page_size=1)
        with self.assertRaises(ValueError):
            evidence.inspect_page([self._card(20), self._card(21)])
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(ScanEvidenceCancelled):
            evidence.inspect_page([self._card(22)], cancel_event=cancelled)

        reader = SQLiteCatalog.open_reader(self.catalog_path)
        self.addCleanup(reader.close)
        with self.assertRaises(sqlite3.OperationalError):
            reader.connection.execute("DELETE FROM textures WHERE id='target-a'")
        self.assertEqual(
            len(inspect_catalog_evidence(self.catalog_path, [self._card(23)])), 1,
        )
        self.assertIsNotNone(self.catalog.get_texture("target-a"))

    def test_page_progress_reports_completed_records(self):
        progress = []
        results = ScanCatalogEvidence(self.catalog_path).inspect_page(
            [self._card(30), self._card(31)],
            progress_callback=lambda processed, total: progress.append(
                (processed, total)
            ),
        )

        self.assertEqual(len(results), 2)
        self.assertEqual(progress, [(1, 2), (2, 2)])


if __name__ == "__main__":
    unittest.main()

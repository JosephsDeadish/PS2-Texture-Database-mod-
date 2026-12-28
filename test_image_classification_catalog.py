import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from database import SCHEMA_VERSION, SQLiteCatalog
from image_fingerprints import fingerprint_bytes


class ImageClassificationCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "catalog.sqlite"
        self.catalog = SQLiteCatalog(self.path)
        self.addCleanup(self.cleanup_catalog)
        image = Image.new("RGBA", (64, 64))
        image.putdata([
            (x * 4, y * 4, (x * 17 + y * 23) % 256, 255)
            for y in range(64) for x in range(64)
        ])
        data = io.BytesIO()
        image.save(data, format="PNG")
        self.image_bytes = data.getvalue()
        self.fingerprint = fingerprint_bytes(self.image_bytes)
        self.add_texture("target")

    def cleanup_catalog(self):
        self.catalog.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)

    def add_texture(self, identifier, **overrides):
        fingerprint = self.fingerprint
        image_path = Path(self.temporary.name) / f"{identifier}.png"
        image_path.write_bytes(self.image_bytes)
        record = {
            "id": identifier, "game": "Example", "game_serial": "SLUS-12345",
            "region": "NTSC-U", "revision": "1.0", "executable_crc": "AB12CD34",
            "path": str(image_path),
            "file_name": f"{identifier}.png", "pcsx2_identifier": identifier,
            "pcsx2_identifier_explicit": True,
            "description": "Keep manual description", "tags": ["manual"],
            "source_kind": "dump", "folder": "Keep folder",
            "fingerprints": [
                dict(item, width=fingerprint["width"], height=fingerprint["height"],
                     characteristics=fingerprint["characteristics"])
                for item in fingerprint["fingerprints"]
            ],
        }
        record.update(overrides)
        self.catalog.import_records([record])
        if "fingerprints" not in overrides:
            self.catalog.generate_missing_fingerprints(
                texture_ids=(identifier,), force=True,
            )
        return self.catalog.connection.execute(
            "SELECT game_id FROM textures WHERE id=?", (identifier,)
        ).fetchone()["game_id"]

    def category_rows(self):
        return [
            dict(row) for row in self.catalog.connection.execute(
                "SELECT * FROM texture_categories WHERE texture_id='target'"
            )
        ]

    def test_persists_only_reviewable_evidence_and_preserves_metadata(self):
        before = self.catalog.get_texture("target")
        suggestions = self.catalog.suggest_texture_image_content("target")
        self.assertTrue(suggestions)
        self.assertTrue(all(item["status"] == "suggested" for item in suggestions))
        self.assertEqual(self.category_rows(), [])
        self.assertEqual(self.catalog.get_texture("target"), before)
        stored = self.catalog.connection.execute(
            "SELECT * FROM texture_image_content_suggestions"
        ).fetchall()
        self.assertTrue(stored)
        serialized = json.dumps([dict(row) for row in stored])
        for private in ("private", "originals", "normalized_rgb_16", "fingerprints"):
            self.assertNotIn(private, serialized)
        self.assertTrue(all(not isinstance(value, bytes)
                            for row in stored for value in row))
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.path)
        self.assertEqual(self.catalog.image_content_suggestions("target"), suggestions)

    def test_rejection_survives_reopen_and_regeneration(self):
        category = self.catalog.suggest_texture_image_content("target")[0]["category_id"]
        self.catalog.review_image_content_suggestion("target", category, status="rejected")
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.path)
        regenerated = self.catalog.suggest_texture_image_content("target")
        self.assertEqual(next(item for item in regenerated
                              if item["category_id"] == category)["status"], "rejected")
        self.assertEqual(self.category_rows(), [])

    def test_reconsideration_uses_new_fingerprints_and_keeps_rejection_history(self):
        suggestion = self.catalog.suggest_texture_image_content("target")[0]
        category = suggestion["category_id"]
        rejected_signature = suggestion["fingerprint_signature"]
        self.catalog.review_image_content_suggestion(
            "target", category, status="rejected",
        )
        image_path = Path(self.catalog.get_texture("target")["path"])
        Image.new("RGBA", (64, 64), (0, 80, 20, 255)).save(image_path)
        fresh_suggestion = {
            "category_id": category, "confidence": 0.6,
            "evidence": ["Fresh current image evidence."], "status": "suggested",
        }
        with patch(
            "image_fingerprints.suggest_image_content",
            return_value=[fresh_suggestion],
        ):
            refreshed = self.catalog.reconsider_rejected_image_suggestions("target")

        current = next(item for item in refreshed if item["category_id"] == category)
        self.assertEqual(current["status"], "suggested")
        self.assertNotEqual(current["fingerprint_signature"], rejected_signature)
        self.assertIn(
            rejected_signature, current["rejected_fingerprint_signatures"],
        )
        self.assertTrue(self.catalog.image_content_suggestion_evidence_is_current(
            "target", category,
        ))
        self.assertTrue(self.catalog.review_image_content_suggestion(
            "target", category, status="confirmed",
        ))

    def test_confirmation_rejects_fingerprints_stale_since_suggestion(self):
        suggestion = self.catalog.suggest_texture_image_content("target")[0]
        image_path = Path(self.catalog.get_texture("target")["path"])
        Image.new("RGBA", (64, 64), (1, 2, 3, 255)).save(image_path)
        with self.assertRaisesRegex(ValueError, "Current image evidence changed"):
            self.catalog.review_image_content_suggestion(
                "target", suggestion["category_id"], status="confirmed",
            )

    def test_confirmation_accepts_current_legacy_texture_path_fingerprint(self):
        with self.catalog.transaction() as connection:
            connection.execute(
                "UPDATE image_fingerprints SET file_version_id=NULL WHERE texture_id='target'"
            )
        suggestion = self.catalog.suggest_texture_image_content("target")[0]
        self.assertIsNone(
            self.catalog._image_content_fingerprint(
                "target", require_available=True,
            )["file_version_id"]
        )
        self.assertTrue(self.catalog.image_content_suggestion_evidence_is_current(
            "target", suggestion["category_id"],
        ))
        self.assertTrue(self.catalog.review_image_content_suggestion(
            "target", suggestion["category_id"], status="confirmed",
        ))

    def test_explicit_confirmation_and_catalog_undo_redo(self):
        category = self.catalog.suggest_texture_image_content("target")[0]["category_id"]
        token = self.catalog.create_catalog_undo_capture()
        self.assertTrue(self.catalog.review_image_content_suggestion(
            "target", category, status="confirmed",
        ))
        self.catalog.finalize_catalog_undo_capture(token)
        self.assertEqual(self.category_rows()[0]["confirmation_status"], "confirmed")
        self.assertGreater(self.catalog.apply_catalog_undo_capture(token, undo=True), 0)
        self.assertEqual(self.category_rows(), [])
        self.assertEqual(self.catalog.image_content_suggestions("target")[0]["status"],
                         "suggested")
        self.assertGreater(self.catalog.apply_catalog_undo_capture(token, undo=False), 0)
        self.assertEqual(self.category_rows()[0]["category_id"], category)
        with self.assertRaises(ValueError):
            self.catalog.review_image_content_suggestion("target", category, status="rejected")
        self.catalog.remove_texture_category("target", category)
        self.assertTrue(self.catalog.review_image_content_suggestion(
            "target", category, status="rejected",
        ))

    def test_confirmation_cannot_overwrite_manual_classification(self):
        manual = self.catalog.add_category("Manual")
        self.catalog.set_texture_category("target", manual)
        before = self.catalog.get_texture("target")
        category = self.catalog.suggest_texture_image_content("target")[0]["category_id"]
        with self.assertRaises(ValueError):
            self.catalog.review_image_content_suggestion("target", category, status="confirmed")
        self.assertEqual(self.category_rows()[0]["category_id"], manual)
        self.assertEqual(self.catalog.get_texture("target"), before)
        self.assertEqual(self.catalog.image_content_suggestions("target")[0]["status"],
                         "suggested")

    def test_confirmed_examples_are_exact_release_scoped_and_bounded(self):
        release = self.add_texture("same-release")
        category = self.catalog.add_category("Documented surface")
        self.catalog.set_texture_category("same-release", category)
        for identifier, overrides in (
            ("other-revision", {"revision": "1.1"}),
            ("other-region", {"region": "PAL"}),
            ("other-crc", {"executable_crc": "CD34AB12"}),
            ("other-serial", {"game_serial": "SLES-12345"}),
        ):
            self.add_texture(identifier, **overrides)
            self.catalog.set_texture_category(identifier, category)
        self.add_texture("unconfirmed")
        self.catalog.set_texture_category("unconfirmed", category,
                                          confirmation_status="suggested")
        examples = self.catalog.get_confirmed_image_content_examples(release)
        self.assertEqual(len(examples), 1)
        self.assertEqual(examples[0]["release_id"], release)
        self.assertEqual(examples[0]["category_id"], category)
        self.assertNotIn("private", json.dumps(examples))
        self.assertLessEqual(len(examples[0]["fingerprint"]["fingerprints"]), 16)
        for number in range(5):
            self.add_texture(f"example-{number}")
            self.catalog.set_texture_category(f"example-{number}", category)
        self.assertEqual(len(self.catalog.get_confirmed_image_content_examples(
            release, limit=2)), 2)
        for limit in (0, 201, True):
            with self.assertRaises(ValueError):
                self.catalog.get_confirmed_image_content_examples(release, limit=limit)
        suggestions = self.catalog.suggest_texture_image_content("target")
        matching = next(item for item in suggestions if item["category_id"] == category)
        self.assertEqual(matching["status"], "suggested")
        self.assertIn("confirmed example", matching["evidence"][0])
        self.assertEqual(self.category_rows(), [])

    def test_migration_preserves_existing_catalog(self):
        before = self.catalog.get_texture("target")
        self.catalog.connection.execute("DROP TABLE texture_image_content_suggestions")
        self.catalog.connection.execute("PRAGMA user_version=17")
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.path)
        self.assertEqual(self.catalog.connection.execute(
            "PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(self.catalog.get_texture("target"), before)
        self.assertEqual(self.catalog.image_content_suggestions("target"), [])

    def test_invalid_evidence_rolls_back_and_unknown_categories_are_ignored(self):
        valid = {"category_id": "builtin:environment", "confidence": 0.2,
                 "evidence": ["Local structure evidence."], "status": "suggested"}
        invalid = dict(valid, evidence=["C:\\private\\texture.png"])
        with patch("image_fingerprints.suggest_image_content", return_value=[valid, invalid]):
            with self.assertRaises(ValueError):
                self.catalog.suggest_texture_image_content("target")
        self.assertEqual(self.catalog.image_content_suggestions("target"), [])
        with patch("image_fingerprints.suggest_image_content",
                   return_value=[dict(valid, category_id="unknown")]):
            self.assertEqual(self.catalog.suggest_texture_image_content("target"), [])
        with self.assertRaises(ValueError):
            self.catalog.review_image_content_suggestion("target", "unknown", status="confirmed")

    def test_legacy_fingerprint_does_not_generate_content_suggestions(self):
        with self.catalog.transaction():
            self.catalog.connection.execute(
                "UPDATE image_fingerprints SET algorithm_version=0 WHERE texture_id='target'"
            )
        self.assertEqual(self.catalog.suggest_texture_image_content("target"), [])
        with self.assertRaises(ValueError):
            self.catalog.suggest_texture_image_content("missing")

    def test_generation_is_paginated_release_scoped_and_cancellable(self):
        release = self.add_texture("second")
        self.add_texture("third")
        self.add_texture("no-fingerprint", fingerprints=[])
        self.add_texture("different", revision="2.0")
        first = self.catalog.generate_image_content_suggestions(release_id=release, limit=1)
        self.assertEqual(first, {"processed": 1, "next_offset": 1,
                                 "total": 3, "cancelled": False})
        cancelled = self.catalog.generate_image_content_suggestions(
            release_id=release, offset=1, limit=2, cancel_check=lambda: True,
        )
        self.assertEqual(cancelled, {"processed": 0, "next_offset": 1,
                                     "total": 3, "cancelled": True})
        checks = iter((False, True))
        partial = self.catalog.generate_image_content_suggestions(
            release_id=release, offset=1, limit=2, cancel_check=lambda: next(checks),
        )
        self.assertEqual(partial, {"processed": 1, "next_offset": 2,
                                   "total": 3, "cancelled": True})
        final = self.catalog.generate_image_content_suggestions(
            release_id=release, offset=2, limit=2,
        )
        self.assertEqual(final["processed"], 1)
        self.assertIsNone(final["next_offset"])
        self.assertEqual(self.catalog.image_content_suggestions("different"), [])
        with patch.object(self.catalog, "get_confirmed_image_content_examples",
                          wraps=self.catalog.get_confirmed_image_content_examples) as examples:
            self.catalog.generate_image_content_suggestions(release_id=release, limit=3)
            examples.assert_called_once_with(release)
        with self.assertRaises(ValueError):
            self.catalog.generate_image_content_suggestions(limit=201)
        with self.assertRaises(ValueError):
            self.catalog.generate_image_content_suggestions(offset=-1)

    def test_selected_generation_and_persisted_review_pages_do_not_classify_on_read(self):
        self.add_texture("unselected")
        events = []
        generated = self.catalog.generate_image_content_suggestions(
            ["target"], progress=lambda done, total: events.append((done, total)),
        )
        self.assertEqual(generated["processed"], 1)
        self.assertEqual(events, [(1, 1)])
        self.assertEqual(self.catalog.image_content_suggestions("unselected"), [])
        with patch("image_fingerprints.suggest_image_content",
                   side_effect=AssertionError("Reading must not classify")):
            page = self.catalog.query_image_content_suggestions(limit=1)
            self.assertEqual(page["count"], 1)
            self.assertEqual(len(page["rows"]), 1)
            self.assertEqual(page["rows"][0]["texture_id"], "target")
            self.assertEqual(page["rows"][0]["category_name"], "Environment")
            empty = self.catalog.query_image_content_suggestions(offset=1, limit=1)
            self.assertEqual(empty["rows"], [])
            self.assertEqual(empty["count"], 1)
        category = page["rows"][0]["category_id"]
        self.catalog.review_image_content_suggestion("target", category, status="rejected")
        self.assertEqual(self.catalog.query_image_content_suggestions()["count"], 0)
        self.assertEqual(self.catalog.query_image_content_suggestions(
            status="rejected")["count"], 1)
        self.assertEqual(self.catalog.generate_image_content_suggestions([])["total"], 0)
        self.add_texture("no-fingerprint", fingerprints=[])
        self.assertEqual(self.catalog.generate_image_content_suggestions(
            ["no-fingerprint"], limit=1,
        )["total"], 0)
        with self.assertRaises(ValueError):
            self.catalog.generate_image_content_suggestions(str(number) for number in range(201))

    def test_folder_details_persist_without_automatic_entity_or_role_assignment(self):
        suggestion = {
            "category_id": "builtin:environment", "confidence": 0.32,
            "evidence": ["Reviewed folder labels suggest environmental usage."],
            "status": "suggested", "role": "Diffuse", "usage_context": "Forest",
            "entity_name": "Oak", "entity_type": "Object", "detail_source": "folder",
        }
        fingerprint = self.catalog._image_content_fingerprint("target")
        suggestion["fingerprint_signature"] = (
            self.catalog._image_content_fingerprint_signature(fingerprint)
        )
        with patch("image_fingerprints.suggest_image_content", return_value=[suggestion]):
            rows = self.catalog.suggest_texture_image_content("target")
        self.assertEqual(rows, [suggestion])
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.path)
        page_row = self.catalog.query_image_content_suggestions()["rows"][0]
        self.assertEqual({key: page_row[key] for key in suggestion}, suggestion)
        self.assertEqual(page_row["texture_id"], "target")
        self.assertEqual(page_row["game_serial"], "SLUS-12345")
        self.assertEqual(page_row["folder"], "Keep folder")
        for query in ("Oak", "Diffuse", "SLUS-12345", "target.png", "Keep folder",
                      "environmental usage"):
            with self.subTest(query=query):
                self.assertEqual(self.catalog.query_image_content_suggestions(
                    query=query, limit=1)["count"], 1)
        self.assertEqual(self.catalog.query_image_content_suggestions(
            query="unmatched")["count"], 0)
        self.assertEqual(self.catalog.query_image_content_suggestions(query="%")["count"], 0)
        searched = self.catalog.query_image_content_suggestions(query="Oak", offset=1, limit=1)
        self.assertEqual(searched["count"], 1)
        self.assertEqual(searched["rows"], [])
        self.assertEqual(self.catalog.texture_entities("target"), [])
        self.assertEqual(self.category_rows(), [])
        with patch("image_fingerprints.suggest_image_content",
                   return_value=[dict(suggestion, entity_name="C:\\private\\Oak.png")]):
            with self.assertRaises(ValueError):
                self.catalog.suggest_texture_image_content("target")
        self.assertEqual(self.catalog.image_content_suggestions("target"), rows)
        visual_only = {key: value for key, value in suggestion.items()
                       if key not in ("role", "usage_context", "entity_name",
                                      "entity_type", "detail_source")}
        with patch("image_fingerprints.suggest_image_content",
                   return_value=[dict(suggestion, detail_source="image")]):
            self.assertEqual(self.catalog.suggest_texture_image_content("target"), [visual_only])

    def test_category_only_schema_migration_preserves_rejections(self):
        category = self.catalog.suggest_texture_image_content("target")[0]["category_id"]
        self.catalog.review_image_content_suggestion("target", category, status="rejected")
        self.catalog.connection.execute(
            "ALTER TABLE texture_image_content_suggestions DROP COLUMN details_json"
        )
        self.catalog.connection.execute("PRAGMA user_version=18")
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.path)
        rows = self.catalog.image_content_suggestions("target")
        self.assertEqual(rows[0]["status"], "rejected")
        self.assertEqual(rows[0]["category_id"], category)

    def test_generation_uses_only_relative_catalog_folder_components(self):
        self.add_texture("folder-target", folder="Environment/Objects/Oak")
        with patch("image_fingerprints.suggest_image_content", return_value=[]) as classifier:
            self.catalog.suggest_texture_image_content("folder-target")
            self.assertEqual(classifier.call_args.kwargs["folder_components"],
                             ("Environment", "Objects", "Oak"))
        with self.catalog.transaction():
            self.catalog.connection.execute(
                "UPDATE textures SET folder=? WHERE id='folder-target'",
                ("C:\\private\\Objects\\Oak",),
            )
        with patch("image_fingerprints.suggest_image_content", return_value=[]) as classifier:
            self.catalog.suggest_texture_image_content("folder-target")
            self.assertEqual(classifier.call_args.kwargs["folder_components"], ())


if __name__ == "__main__":
    unittest.main()

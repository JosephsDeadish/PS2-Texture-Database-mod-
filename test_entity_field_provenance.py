import unittest
import uuid
from pathlib import Path

from database import SQLiteCatalog


class EntityFieldProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)

    def test_field_status_confidence_survive_edits_and_manifest_roundtrip(self):
        entity_id = self.catalog.create_entity(
            "Keep",
            "Building",
            description="Stone fortress",
            confirmation_status="suggested",
            metadata={
                "tags": ["stone", "wall"],
                "description_origin": "legacy note",
                "future_documentation": {"edition": "retail"},
            },
            field_provenance={
                "name": {
                    "status": "suggested",
                    "confidence": 0.62,
                    "source": "folder inference",
                },
                "description": {
                    "status": "confirmed",
                    "confidence": 0.98,
                    "source": "manual review",
                },
                "tags": {
                    "stone": {"status": "confirmed", "confidence": 1.0},
                    "wall": {"status": "suggested", "confidence": 0.7},
                },
            },
        )

        self.catalog.update_entity(
            entity_id,
            aliases=("Old Keep",),
            metadata={"new_documentation": "added"},
        )
        entity = self.catalog.get_entity(entity_id)
        provenance = entity["metadata"]["field_provenance"]
        self.assertEqual(provenance["name"]["status"], "suggested")
        self.assertEqual(provenance["description"]["status"], "confirmed")
        self.assertEqual(provenance["tags"]["stone"]["status"], "confirmed")
        self.assertEqual(entity["metadata"]["description_origin"], "legacy note")
        self.assertEqual(
            entity["metadata"]["future_documentation"], {"edition": "retail"}
        )

        # Changed fields get fresh explicit evidence; untouched tags keep theirs.
        self.catalog.update_entity(
            entity_id,
            name="The Keep",
            description="Confirmed stone fortress",
            metadata={"tags": ["wall", "masonry"]},
            field_provenance={
                "name": {
                    "status": "confirmed",
                    "confidence": 1.0,
                    "source": "curator",
                },
                "description": {
                    "status": "suggested",
                    "confidence": 0.8,
                    "source": "curator",
                },
                "tags": {"masonry": {"status": "suggested", "confidence": 0.6}},
            },
        )
        entity = self.catalog.get_entity(entity_id)
        provenance = entity["metadata"]["field_provenance"]
        self.assertEqual(provenance["name"]["status"], "confirmed")
        self.assertEqual(provenance["name"]["value"], "The Keep")
        self.assertEqual(provenance["description"]["status"], "suggested")
        self.assertEqual(provenance["description"]["value"], "Confirmed stone fortress")
        self.assertNotIn("stone", provenance["tags"])
        self.assertEqual(provenance["tags"]["wall"]["status"], "suggested")
        self.assertEqual(provenance["tags"]["masonry"]["status"], "suggested")

        manifest = Path(__file__).with_name(
            f".entity-field-provenance-{uuid.uuid4().hex}.json"
        )
        self.addCleanup(manifest.unlink, missing_ok=True)
        self.catalog.export_manifest(manifest)
        imported = SQLiteCatalog(":memory:")
        self.addCleanup(imported.close)
        imported.import_manifest(manifest)
        copied = imported.get_entity(entity_id)
        self.assertEqual(copied["metadata"], entity["metadata"])
        self.assertEqual(copied["confirmation_status"], "suggested")

    def test_legacy_metadata_does_not_gain_inferred_field_confirmation(self):
        entity_id = self.catalog.create_entity(
            "Legacy entity",
            "Other",
            description="Imported historical description",
            confirmation_status="confirmed",
            metadata={
                "description_origin": "older catalog",
                "unknown_legacy_value": ["preserve", 7],
            },
        )
        manifest = Path(__file__).with_name(
            f".entity-field-legacy-{uuid.uuid4().hex}.json"
        )
        self.addCleanup(manifest.unlink, missing_ok=True)
        self.catalog.export_manifest(manifest)
        imported = SQLiteCatalog(":memory:")
        self.addCleanup(imported.close)
        imported.import_manifest(manifest)

        entity = imported.get_entity(entity_id)
        self.assertEqual(entity["confirmation_status"], "confirmed")
        self.assertNotIn("field_provenance", entity["metadata"])
        self.assertEqual(entity["metadata"]["description_origin"], "older catalog")
        self.assertEqual(entity["metadata"]["unknown_legacy_value"], ["preserve", 7])


if __name__ == "__main__":
    unittest.main()

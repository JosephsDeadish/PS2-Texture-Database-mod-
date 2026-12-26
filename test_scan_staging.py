import tempfile
import unittest
from pathlib import Path

from scan_staging import ScanStagingStore


class ScanStagingStoreTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.filename = Path(self.temporary.name) / "staged-scan.sqlite"
        self.writer = ScanStagingStore(self.filename, create=True)
        self.addCleanup(self.writer.close)

    @staticmethod
    def record(identifier, **overrides):
        record = {
            "id": identifier,
            "game": "Example Game",
            "game_serial": "SLUS-12345",
            "executable_crc": "AB12CD34",
            "region": "NTSC-U",
            "revision": "1.01",
            "pcsx2_identifier": identifier,
            "pcsx2_identifier_explicit": True,
            "file_name": f"{identifier}.png",
            "path": f"/local/source/{identifier}.png",
            "source_kind": "dump",
            "folder": "Characters/Example",
            "width": 64,
            "height": 32,
            "image_format": "png",
            "alpha": True,
        }
        record.update(overrides)
        return record

    def test_progressive_batches_are_readable_without_committing_catalog_data(self):
        self.writer.append_batch([
            self.record("target-a", description="First target"),
            self.record("target-b", game_serial="SLES-54321", game="Other Game"),
        ])

        stats = ScanStagingStore.statistics(self.filename)
        rows, total = ScanStagingStore.read_page(self.filename, limit=1)

        self.assertEqual(stats, {
            "records": 2, "games": 2, "conflicts": 0, "duplicate_targets": 0,
            "dumps": 2, "organized_dumps": 0, "unorganized_dumps": 0,
            "replacements": 0, "backup_replacements": 0, "wip_replacements": 0,
        })
        self.assertEqual(total, 2)
        self.assertEqual(rows[0]["record"]["description"], "First target")
        self.assertEqual(rows[0]["record"]["width"], 64)
        self.assertFalse(rows[0]["identity_conflict"])
        self.assertFalse(rows[0]["duplicate_target"])

    def test_duplicate_target_and_release_conflict_are_visible_not_merged(self):
        original = self.record("target-a", file_name="active.png")
        duplicate = self.record("target-a", file_name="backup.png", source_kind="backup")
        other_release = self.record(
            "target-a", game_serial="SLES-54321", game="Other Game",
            scan_identity_conflict=True,
        )
        self.writer.append_batch([original, duplicate, other_release])

        rows, total = ScanStagingStore.read_page(self.filename, limit=10)
        stats = ScanStagingStore.statistics(self.filename)

        self.assertEqual(total, 3)
        self.assertEqual([row["sequence"] for row in rows], [1, 2, 3])
        self.assertTrue(rows[0]["duplicate_target"])
        self.assertTrue(rows[1]["duplicate_target"])
        self.assertFalse(rows[2]["duplicate_target"])
        self.assertTrue(rows[2]["identity_conflict"])
        self.assertEqual(
            stats,
            {
                "records": 3, "games": 2, "conflicts": 1, "duplicate_targets": 1,
                "dumps": 2, "organized_dumps": 0, "unorganized_dumps": 0,
                "replacements": 0, "backup_replacements": 0, "wip_replacements": 0,
            },
        )
        self.assertEqual(rows[1]["record"]["file_name"], "backup.png")

    def test_search_and_source_filter_are_sqlite_paginated(self):
        self.writer.append_batch([
            self.record("target-a", file_name="Sly body.png"),
            self.record("target-b", file_name="Sly backup.png", source_kind="backup"),
            self.record("target-c", file_name="Ratchet body.png"),
        ])

        rows, total = ScanStagingStore.read_page(
            self.filename, query="sly", source_kind="backup", limit=1,
        )
        page, page_total = ScanStagingStore.read_page(
            self.filename, limit=1, offset=2,
        )

        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["record"]["file_name"], "Sly backup.png")
        self.assertEqual(page_total, 3)
        self.assertEqual(page[0]["record"]["file_name"], "Ratchet body.png")

    def test_folder_organization_and_replacement_location_are_unconfirmed_filters(self):
        self.writer.append_batch([
            self.record("organized", folder="Dump/Organized"),
            self.record("backup", source_kind="replacement", folder="Replacement/Backup"),
            self.record(
                "wip", source_kind="replacement", folder="Replacement/WIP",
            ),
        ])

        organized, organized_total = ScanStagingStore.read_page(
            self.filename, source_kind="__organized_dump__",
        )
        backup, backup_total = ScanStagingStore.read_page(
            self.filename, source_kind="__backup_replacement__",
        )
        wip, wip_total = ScanStagingStore.read_page(
            self.filename, source_kind="__wip_replacement__",
        )
        stats = ScanStagingStore.statistics(self.filename)

        self.assertEqual(organized_total, 1)
        self.assertEqual(organized[0]["dump_organization"], "organized")
        self.assertEqual(backup_total, 1)
        self.assertEqual(backup[0]["replacement_location"], "backup")
        self.assertEqual(wip_total, 1)
        self.assertEqual(wip[0]["replacement_location"], "work in progress")
        self.assertEqual(stats["dumps"], 1)
        self.assertEqual(stats["organized_dumps"], 1)
        self.assertEqual(stats["replacements"], 2)
        self.assertEqual(stats["backup_replacements"], 1)
        self.assertEqual(stats["wip_replacements"], 1)

    def test_semantic_folder_suggestions_are_staged_as_unconfirmed_metadata(self):
        self.writer.append_batch([
            self.record(
                "character-face",
                folder="Characters/Sly/Portraits/Head/Hair/Wood",
            )
        ])

        rows, _ = ScanStagingStore.read_page(self.filename)

        self.assertEqual(rows[0]["folder_suggestions"], [{
            "category_id": "builtin:characters",
            "confidence": "medium",
            "evidence": "Exact folder label: Characters",
            "folder_component": "Characters",
            "entity_name": "Sly",
            "entity_type": "Character",
            "role": "Head",
            "usage_context": "portrait; head; hair; material: wood",
        }])

    def test_duplicate_identity_preserves_distinct_release_revision(self):
        self.writer.append_batch([
            self.record("same-target"),
            self.record("same-target", revision="1.02"),
        ])

        stats = ScanStagingStore.statistics(self.filename)
        rows, _ = ScanStagingStore.read_page(self.filename, limit=10)

        self.assertEqual(stats["games"], 2)
        self.assertEqual(stats["duplicate_targets"], 0)
        self.assertFalse(any(row["duplicate_target"] for row in rows))

    def test_page_bounds_are_validated(self):
        for arguments in ({"limit": 0}, {"offset": -1}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                ScanStagingStore.read_page(self.filename, **arguments)


if __name__ == "__main__":
    unittest.main()

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_observed_folder_facets_page_and_filter_nested_paths_across_batches(self):
        self.writer.append_batch([
            self.record(
                "body-a", path="/scan/Characters/Sly/body-a.png",
                folder="Characters/Sly",
            ),
            self.record(
                "eyes", path="/scan/Characters/Sly/eyes/eyes.png",
                folder="Characters/Sly/eyes", source_kind="replacement",
            ),
        ], folder_root="/scan")
        self.writer.append_batch([
            self.record(
                "other", path="/scan/Characters/Ratchet/body.png",
                folder="Characters/Ratchet",
            ),
            self.record(
                "room", path="/scan/Locations/Hub/room.png",
                folder="Locations/Hub",
            ),
            self.record(
                "root", path="/scan/root.png", folder="",
            ),
        ], folder_root="/scan")

        folders, total = ScanStagingStore.read_folder_page(
            self.filename, limit=2,
        )
        self.assertEqual(total, 7)
        self.assertEqual([item["folder_path"] for item in folders], [
            ".", "Characters",
        ])
        sly = next(
            item for item in ScanStagingStore.read_folder_page(
                self.filename, limit=10,
            )[0] if item["folder_path"] == "Characters/Sly"
        )
        self.assertEqual((sly["direct_records"], sly["records"]), (1, 2))
        release = ScanStagingStore.read_release_page(self.filename)[0][0]
        rows, count = ScanStagingStore.read_page(
            self.filename, folder_path="Characters/Sly",
            source_kind="replacement", game_identity=release["game_identity"],
        )
        self.assertEqual(count, 1)
        self.assertEqual(rows[0]["record"]["id"], "eyes")
        self.assertEqual(rows[0]["observed_folder"], "Characters/Sly/eyes")
        rows, count = ScanStagingStore.read_page(
            self.filename, folder_path=".",
        )
        self.assertEqual(count, 1)
        self.assertEqual(rows[0]["record"]["id"], "root")
        self.assertEqual(ScanStagingStore.read_folder_page(
            self.filename, limit=2, offset=2,
        )[1], total)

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
            "evidence": (
                "Exact folder label: Characters; conflicting exact descendant roles: Head, Hair"
            ),
            "folder_component": "Characters",
            "entity_name": "Sly",
            "entity_type": "Character",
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

    def test_release_pages_and_exact_record_filter_follow_live_batches(self):
        self.assertEqual(ScanStagingStore.read_release_page(self.filename), ([], 0))
        self.writer.append_batch([
            self.record("one"),
            self.record("two", source_kind="replacement"),
            self.record("three", revision="1.02"),
        ])
        first, total = ScanStagingStore.read_release_page(self.filename, limit=1)
        second, second_total = ScanStagingStore.read_release_page(
            self.filename, limit=1, offset=1,
        )
        self.assertEqual((total, second_total), (2, 2))
        cards = {card["revision"]: card for card in first + second}
        self.assertEqual(cards["1.01"]["staged_count"], 2)
        self.assertEqual(cards["1.02"]["staged_count"], 1)
        self.assertEqual(cards["1.01"]["title"], "Example Game")
        self.assertEqual(cards["1.01"]["game_serial"], "SLUS-12345")
        self.assertEqual(cards["1.01"]["executable_crc"], "AB12CD34")
        self.assertEqual(cards["1.01"]["region"], "NTSC-U")
        identity = cards["1.01"]["game_identity"]
        rows, filtered_total = ScanStagingStore.read_page(
            self.filename, game_identity=identity, source_kind="replacement",
            query="two", limit=1,
        )
        self.assertEqual(filtered_total, 1)
        self.assertEqual(rows[0]["record"]["id"], "two")
        self.assertEqual(ScanStagingStore.read_page(
            self.filename, game_identity=identity + "x",
        ), ([], 0))
        self.writer.append_batch([self.record("four")])
        cards_after, total_after = ScanStagingStore.read_release_page(self.filename)
        self.assertEqual(total_after, 2)
        updated = next(card for card in cards_after if card["game_identity"] == identity)
        self.assertEqual(updated["staged_count"], 3)
        self.assertEqual(ScanStagingStore.read_page(
            self.filename, game_identity=identity, limit=1, offset=1,
        )[1], 3)
        self.assertEqual(ScanStagingStore.read_release_page(
            self.filename, offset=2,
        ), ([], 2))
        for arguments in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                ScanStagingStore.read_release_page(self.filename, **arguments)

    def test_release_identity_uses_serial_and_release_fields_not_display_title(self):
        self.writer.append_batch([
            self.record("a"),
            self.record("b", game="Different title", game_serial="SLUS_123.45"),
            self.record("c", executable_crc="00000000"),
            self.record("d", region="PAL"),
            self.record("e", revision="1.02"),
            self.record("f", game_serial="SLES-12345"),
            self.record("g", revision=""),
        ])
        cards, total = ScanStagingStore.read_release_page(self.filename)
        self.assertEqual(total, 6)
        base = next(card for card in cards if card["staged_count"] == 2)
        rows, count = ScanStagingStore.read_page(
            self.filename, game_identity=base["game_identity"],
        )
        self.assertEqual(count, 2)
        self.assertEqual([row["record"]["id"] for row in rows], ["a", "b"])
        self.assertEqual(base["title"], "Example Game")

    def test_release_counters_are_incremental_and_page_order_is_stable(self):
        self.writer.append_batch([
            self.record("a"),
            self.record("b", revision="1.02"),
            self.record("c", revision="1.02"),
        ])
        before, _ = ScanStagingStore.read_release_page(self.filename)
        self.writer.append_batch([
            self.record("d"),
            self.record("e"),
            self.record("f", revision="1.02"),
        ])
        statements = []
        connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection

        with patch("scan_staging.sqlite3.connect", side_effect=traced_connect):
            first, total = ScanStagingStore.read_release_page(self.filename, limit=1)
            second, _ = ScanStagingStore.read_release_page(self.filename, limit=1, offset=1)
            _, filtered_total = ScanStagingStore.read_page(
                self.filename, game_identity=first[0]["game_identity"],
            )
        after = first + second
        self.assertEqual(total, 2)
        self.assertEqual([card["game_identity"] for card in before],
                         [card["game_identity"] for card in after])
        self.assertEqual([card["staged_count"] for card in after], [3, 3])
        self.assertEqual(filtered_total, 3)
        self.assertFalse(any("COUNT(" in statement.upper() for statement in statements))

    def test_legacy_staging_counters_are_rebuilt_once_on_writer_open(self):
        self.writer.append_batch([
            self.record("a"), self.record("b"),
            self.record("c", revision="1.02"),
        ])
        before, _ = ScanStagingStore.read_release_page(self.filename)
        self.writer.close()
        with sqlite3.connect(self.filename) as connection:
            connection.execute("ALTER TABLE staged_games RENAME TO old_staged_games")
            connection.execute("CREATE TABLE staged_games (game_identity TEXT PRIMARY KEY)")
            connection.execute(
                "INSERT INTO staged_games SELECT game_identity FROM old_staged_games"
            )
            connection.execute("DROP TABLE old_staged_games")
        self.writer = ScanStagingStore(self.filename, create=True)
        self.addCleanup(self.writer.close)
        self.assertEqual(ScanStagingStore.read_release_page(self.filename)[0], before)
        self.writer.append_batch([self.record("d")])
        cards, _ = ScanStagingStore.read_release_page(self.filename)
        counts = {card["revision"]: card["staged_count"] for card in cards}
        self.assertEqual(counts, {"1.01": 3, "1.02": 1})

    def test_release_counter_failure_rolls_back_batch(self):
        self.writer.append_batch([self.record("a")])
        self.writer.connection.execute(
            """CREATE TRIGGER reject_counts BEFORE UPDATE OF records ON staged_games
               BEGIN SELECT RAISE(ABORT, 'test failure'); END"""
        )
        self.writer.connection.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.writer.append_batch([self.record("b")])
        cards, total = ScanStagingStore.read_release_page(self.filename)
        self.assertEqual((total, cards[0]["staged_count"]), (1, 1))
        self.assertEqual(ScanStagingStore.statistics(self.filename)["records"], 1)

    def test_read_only_operations_escape_uri_path_characters(self):
        names = ["scan#fragment.sqlite"]
        if os.name != "nt":
            names.append("scan?query.sqlite")
        for name in names:
            with self.subTest(name=name):
                filename = Path(self.temporary.name) / name
                writer = ScanStagingStore(filename, create=True)
                try:
                    writer.append_batch([self.record("item")])
                    self.assertEqual(ScanStagingStore.read_page(filename)[1], 1)
                    self.assertEqual(ScanStagingStore.read_release_page(filename)[1], 1)
                    self.assertEqual(ScanStagingStore.statistics(filename)["records"], 1)
                finally:
                    writer.close()

    def test_release_scoped_suggestions_require_exact_unique_complete_catalog_match(self):
        catalog = Path(self.temporary.name) / "catalog.sqlite"
        with sqlite3.connect(catalog) as connection:
            connection.execute(
                """CREATE TABLE games (id TEXT, title TEXT, disc_serial TEXT,
                   executable_crc TEXT, region TEXT, revision TEXT)"""
            )
            connection.executemany("INSERT INTO games VALUES (?,?,?,?,?,?)", [
                ("release-1", "Example Game", "SLUS-12345", "AB12CD34", "NTSC-U", "1.01"),
                ("release-2", "Example Game", "SLUS-12345", "AB12CD34", "NTSC-U", "1.02"),
                ("release-3", "Example Game", "SLUS-12345", "AB12CD34", "NTSC-U", "1.02"),
            ])
        rules = [{
            "name": "Custom", "category_id": "custom:release",
            "release_id": "release-1",
        }, {
            "name": "Custom", "category_id": "custom:ambiguous",
            "release_id": "release-2",
        }]
        self.writer.append_batch([
            self.record("match", folder="Custom"),
            self.record("ambiguous", folder="Custom", revision="1.02"),
            self.record("missing", folder="Custom", revision=""),
            self.record("different-case", folder="Custom", game="example game"),
            self.record("conflict", folder="Custom", scan_identity_conflict=True),
            self.record("unknown", folder="Custom", revision="Unknown"),
            self.record("serial-variant", folder="Custom", game_serial="slus_123.45"),
        ], semantic_rules=rules, catalog_filename=catalog)
        rows, _ = ScanStagingStore.read_page(self.filename)
        categories = [
            [suggestion["category_id"] for suggestion in row["folder_suggestions"]]
            for row in rows
        ]
        self.assertEqual(
            categories,
            [["custom:release"], [], [], ["custom:release"], [], [], ["custom:release"]],
        )
        self.writer.append_batch([
            self.record("no-catalog", folder="Custom"),
        ], semantic_rules=rules)
        rows, _ = ScanStagingStore.read_page(self.filename, offset=7)
        self.assertEqual(rows[0]["folder_suggestions"], [])
        with sqlite3.connect(catalog) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM games").fetchone()[0], 3)


if __name__ == "__main__":
    unittest.main()

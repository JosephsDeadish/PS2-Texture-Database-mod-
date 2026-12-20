import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from app import AUTO_DETECT_GAME, TextureCatalog, TextureDatabaseApp


class CatalogIdentityTests(unittest.TestCase):
    def test_scan_detects_games_and_skips_replacements_by_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dump = root / "SLUS_203.12" / "organized dumps" / "chair.png"
            replacement = root / "SLUS_203.12" / "replacements" / "chair.png"
            unknown = root / "SLES-99999" / "dumped" / "grass.png"
            unassigned = root / "misc" / "dirt.png"
            for path in (dump, replacement, unknown, unassigned):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(path.as_posix().encode())
            catalog = TextureCatalog()
            self.assertEqual(catalog.scan(root, AUTO_DETECT_GAME), (3, 1))
            entries = {row["file_name"]: row for row in catalog.textures}
            self.assertEqual(entries["chair.png"]["game_serial"], "SLUS-20312")
            self.assertEqual(entries["chair.png"]["game"], "Grand Theft Auto III")
            self.assertEqual(entries["chair.png"]["source_kind"], "dump")
            self.assertEqual(entries["grass.png"]["game"], "SLES-99999")
            self.assertEqual(entries["grass.png"]["source_kind"], "dump")
            self.assertEqual(entries["dirt.png"]["game"], "Unassigned")
            self.assertEqual(len(catalog.search("slus-20312")), 1)

            catalog = TextureCatalog()
            self.assertEqual(catalog.scan(root, AUTO_DETECT_GAME, include_replacements=True), (4, 0))
            self.assertEqual(
                sum(row["source_kind"] == "replacement" for row in catalog.textures), 1
            )

    def test_same_serial_combines_spelling_variations_but_different_serials_do_not(self):
        catalog = TextureCatalog([{
            "game": "Game name", "path": "/SLUS-12345/dump/a.png", "sha256": "same",
        }])
        other = TextureCatalog([
            {"game": "Game naem", "path": "/slus_123.45/dump/b.png", "sha256": "same"},
            {"game": "Game name", "path": "/SLES-12345/dump/c.png", "sha256": "same"},
        ])
        self.assertEqual(catalog.compare(other)["shared_count"], 1)
        self.assertEqual(catalog.merge(other), (1, 1))
        self.assertEqual(len(catalog.textures), 2)

    def test_game_filter_and_export_distinguish_serials_with_the_same_title(self):
        catalog = TextureCatalog([
            {"game": "Game", "game_serial": "SLUS-12345", "path": "a.png"},
            {"game": "Game", "game_serial": "SLES-12345", "path": "b.png"},
            {"game": "Game", "game_serial": "", "path": "c.png"},
        ])
        self.assertEqual(
            [entry["file_name"] for entry in catalog.search(game="Game (SLUS-12345)")],
            ["a.png"],
        )
        self.assertEqual(
            [entry["file_name"] for entry in catalog.for_game("Game (SLES-12345)").textures],
            ["b.png"],
        )
        self.assertEqual([entry["file_name"] for entry in catalog.search(game="Game")], ["c.png"])

        catalog.remove(catalog.textures[-1]["id"])
        with self.assertRaisesRegex(ValueError, "Multiple game serials"):
            catalog.for_game("Game")

    def test_serial_and_source_kind_survive_each_export_format(self):
        catalog = TextureCatalog([{
            "game": "Game", "game_serial": "SLUS_123.45", "source_kind": "dump",
            "path": "a.png",
        }])
        with tempfile.TemporaryDirectory() as temporary:
            for extension in (".json", ".csv", ".txt"):
                with self.subTest(extension=extension):
                    path = Path(temporary) / ("catalog" + extension)
                    catalog.save(path)
                    entry = TextureCatalog.load(path).textures[0]
                    self.assertEqual(entry["game_serial"], "SLUS-12345")
                    self.assertEqual(entry["source_kind"], "dump")

    def test_relink_updates_source_kind_without_changing_game_identity(self):
        catalog = TextureCatalog([{
            "game": "Game", "game_serial": "SLUS-12345", "source_kind": "dump",
            "path": "old.png",
        }])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "replacements" / "new.png"
            path.parent.mkdir()
            path.write_bytes(b"texture")
            entry = catalog.relink(catalog.textures[0]["id"], path)
            self.assertEqual(entry["source_kind"], "replacement")
            self.assertEqual(entry["game_serial"], "SLUS-12345")

    def test_changing_game_identity_updates_duplicate_index(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window.catalog = TextureCatalog([{"game": "Original", "path": "a.png", "sha256": "x"}])
        entry = window.catalog.textures[0]
        window.table = Mock()
        window.table.selection.return_value = (entry["id"],)
        window.detail_vars = {
            "game": Mock(get=Mock(return_value="New")),
            "game_serial": Mock(get=Mock(return_value="")),
            "description": Mock(get=Mock(return_value="")),
            "tags": Mock(get=Mock(return_value="")),
            "folder": Mock(get=Mock(return_value="")),
            "alpha_behavior": Mock(get=Mock(return_value=entry["alpha_behavior"])),
        }
        window.alpha_notes_text = Mock()
        window.alpha_notes_text.get.return_value = ""
        window.refresh = Mock()
        window.on_select = Mock()
        window.save_details()
        _, added = window.catalog.add({"game": "New", "path": "other.png", "sha256": "x"})
        self.assertFalse(added)

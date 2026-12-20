import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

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

    def test_auto_scan_suggests_unverified_folder_label_only_for_unambiguous_serial(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = [
                root / "SLUS-99999 - Custom Title" / "dump" / "a.png",
                root / "SLUS-20312 - Wrong Label" / "dump" / "b.png",
                root / "SLES-99999" / "dump" / "c.png",
                root / "SLUS-11111 - First" / "SLES-22222 - Second" / "d.png",
                root / "SLUS-33333 - First" / "SLUS-33333 - Second" / "e.png",
            ]
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(path.name.encode())
            catalog = TextureCatalog()
            self.assertEqual(catalog.scan(root, AUTO_DETECT_GAME), (5, 0))
            entries = {entry["file_name"]: entry for entry in catalog.textures}
            self.assertEqual(entries["a.png"]["game"], "Custom Title")
            self.assertEqual(entries["b.png"]["game"], "Grand Theft Auto III")
            self.assertEqual(entries["c.png"]["game"], "SLES-99999")
            self.assertEqual(entries["d.png"]["game"], "Unassigned")
            self.assertEqual(entries["d.png"]["game_serial"], "")
            self.assertEqual(entries["e.png"]["game"], "SLUS-33333")

    def test_scan_and_add_prompts_suggest_folder_labels_conservatively(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._scan_active = False
        window.root = Mock()
        cases = [
            ("SLUS-99999 - Custom Title", "Custom Title", "Custom Title"),
            ("SLUS-20312 - Wrong Label", "Grand Theft Auto III", "Grand Theft Auto III"),
            ("SLUS-99999", "SLUS-99999", "SLUS-99999"),
            ("SLUS-11111 - First/SLES-22222 - Second", AUTO_DETECT_GAME, ""),
            ("SLUS-33333 - First/SLUS-33333 - Second", "SLUS-33333", "SLUS-33333"),
        ]
        with patch("app.filedialog") as dialogs, patch("app.simpledialog") as prompts:
            prompts.askstring.return_value = None
            for folder, scan_name, add_name in cases:
                with self.subTest(folder=folder):
                    dialogs.askdirectory.return_value = folder
                    window.scan_folder()
                    self.assertEqual(prompts.askstring.call_args.kwargs["initialvalue"], scan_name)
                    dialogs.askopenfilename.return_value = str(Path(folder) / "texture.png")
                    window.add_file()
                    self.assertEqual(prompts.askstring.call_args.kwargs["initialvalue"], add_name)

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

    def test_selector_search_and_export_group_serial_with_alternative_names(self):
        rows = [
            {"game": "SLUS-12345", "game_serial": "SLUS-12345", "path": "a.png"},
            {"game": "Zeta spelling", "game_serial": "slus_123.45", "path": "b.png"},
            {"game": "Alpha spelling", "game_serial": "SLUS-12345", "path": "c.png"},
            {"game": "Alpha spelling", "game_serial": "SLES-12345", "path": "d.png"},
            {"game": "Alpha spelling", "game_serial": "", "path": "e.png"},
        ]
        catalog = TextureCatalog(rows)
        options = catalog.game_options()
        self.assertEqual(options, TextureCatalog(reversed(rows)).game_options())
        self.assertEqual(options, [
            "Alpha spelling", "Alpha spelling (SLES-12345)", "Alpha spelling (SLUS-12345)",
        ])
        for label in ("Alpha spelling (SLUS-12345)", "Zeta spelling (SLUS-12345)",
                      "Zeta spelling", "SLUS-12345"):
            with self.subTest(label=label):
                self.assertEqual([e["file_name"] for e in catalog.search(game=label)],
                                 ["a.png", "b.png", "c.png"])
                self.assertEqual([e["file_name"] for e in catalog.for_game(label).textures],
                                 ["a.png", "b.png", "c.png"])
        self.assertEqual([e["file_name"] for e in catalog.search("zeta", game=options[2])],
                         ["a.png", "b.png", "c.png"])
        self.assertEqual([e["file_name"] for e in catalog.search("zeta b.png")], ["b.png"])
        self.assertEqual([e["file_name"] for e in catalog.search("zeta alpha c.png")], ["c.png"])
        self.assertEqual(catalog.search("zeta alpha d.png"), [])
        self.assertEqual([e["game"] for e in catalog.for_game(options[2]).textures],
                         ["SLUS-12345", "Zeta spelling", "Alpha spelling"])
        self.assertEqual([e["game"] for e in catalog.textures], [row["game"] for row in rows])
        self.assertEqual(catalog.textures[-1]["game_serial"], "")

    def test_selector_labels_do_not_collide_with_names_or_all_games(self):
        catalog = TextureCatalog([
            {"game": "Game", "game_serial": "SLUS-12345", "path": "a.png"},
            {"game": "Game (SLUS-12345)", "game_serial": "", "path": "b.png"},
            {"game": "All games", "game_serial": "", "path": "c.png"},
            {"game": "All games [no serial]", "game_serial": "", "path": "d.png"},
        ])
        options = catalog.game_options()
        self.assertEqual(len(options), 4)
        self.assertEqual(len(set(options + ["All games"])), 5)
        self.assertEqual(
            {catalog.search(game=option)[0]["file_name"] for option in options},
            {"a.png", "b.png", "c.png", "d.png"},
        )
        for option in options:
            self.assertEqual(len(catalog.for_game(option).textures), 1)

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

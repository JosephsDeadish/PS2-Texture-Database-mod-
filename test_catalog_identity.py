import copy
import csv
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import AUTO_DETECT_GAME, TextureCatalog, TextureDatabaseApp, _load_serial_title_mapping


class CatalogIdentityTests(unittest.TestCase):
    def new_window(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._pcsx2_texture_directory = None
        window._scan_discoveries_button = Mock()
        window._remember_recent_local_location = Mock()
        return window

    def test_serial_title_mapping_csv_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "titles.csv"
            path.write_text(
                '\ufeffserial,title\nslus_123.45,"A, Game"\nSLUS-12345,"a, game"\n'
                'SLES-54321,Édition\n', encoding="utf-8"
            )
            self.assertEqual(_load_serial_title_mapping(path),
                             {"SLUS-12345": "A, Game", "SLES-54321": "Édition"})
            for content in (
                "", "wrong,title\nSLUS-12345,Game\n", "serial,title\ninvalid,Game\n",
                "serial,title\nSLUS-12345,  \n", "serial,title\nSLUS-12345\n",
                "serial,title\nSLUS-12345,Game,extra\n",
                "serial,title\nSLUS-12345,Game\nslus_123.45,Other\n",
                'serial,title\nSLUS-12345,"unterminated\n',
            ):
                with self.subTest(content=content):
                    path.write_text(content, encoding="utf-8")
                    with self.assertRaises((ValueError, csv.Error)):
                        _load_serial_title_mapping(path)

    def test_load_mapping_is_atomic_session_only_and_cancel_safe(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "titles.csv"
            window = self.new_window()
            window.root = Mock()
            window.catalog = TextureCatalog([{"game": "Existing", "path": "old"}])
            window._user_title_mapping = {"SLUS-99999": "Previous"}
            before = copy.deepcopy(window.catalog.textures)
            with patch("app.filedialog") as dialogs, patch("app.messagebox") as messages:
                dialogs.askopenfilename.return_value = ""
                window.load_serial_title_mapping()
                self.assertEqual(window._user_title_mapping, {"SLUS-99999": "Previous"})
                messages.showinfo.assert_not_called()
                dialogs.askopenfilename.return_value = str(path)
                for content in (b"serial,title\nSLUS-12345,New\nbad,Invalid\n",
                                b"serial,title\n\xff,Invalid\n"):
                    path.write_bytes(content)
                    window.load_serial_title_mapping()
                    self.assertEqual(window._user_title_mapping, {"SLUS-99999": "Previous"})
                self.assertEqual(messages.showerror.call_count, 2)
                messages.showinfo.assert_not_called()
                path.write_text("serial,title\nSLUS-12345,New\nslus_123.45,new\n",
                                encoding="utf-8")
                window.load_serial_title_mapping()
                messages.showinfo.assert_called_once_with(
                    "Serial/title mapping loaded",
                    "Loaded 1 serial/title mapping for this app session only.",
                    parent=window.root,
                )
            self.assertEqual(window._user_title_mapping, {"SLUS-12345": "New"})
            self.assertEqual(window.catalog.textures, before)
            self.assertFalse(window.catalog.is_dirty)

    def test_mapping_used_in_single_folder_scan_and_added_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / "SLUS-20312 - Folder Title"
            folder.mkdir()
            path = folder / "texture.png"
            path.write_bytes(b"texture")
            window = self.new_window()
            window.catalog = TextureCatalog()
            window._user_title_mapping = {"SLUS-20312": "Mapped GTA"}
            window.root = Mock()
            window._scan_active = False
            window.refresh = Mock()
            window.table = Mock()
            window.on_select = Mock()
            with patch("app.filedialog") as dialogs, patch("app.simpledialog") as prompts:
                dialogs.askdirectory.return_value = str(folder)
                prompts.askstring.return_value = None
                window.scan_folder()
                self.assertEqual(prompts.askstring.call_args.kwargs["initialvalue"], "Mapped GTA")
                dialogs.askopenfilename.return_value = str(path)
                prompts.askstring.side_effect = lambda *args, **kwargs: kwargs["initialvalue"]
                window.add_file()
            self.assertEqual(window.catalog.textures[0]["game"], "Mapped GTA")

    def test_mapping_suggestions_and_worker_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for serial in ("SLUS-20312", "SLES-12345", "SLUS-99999", "SCUS-97328"):
                path = root / (serial + " - Folder Title") / "texture.png"
                path.parent.mkdir()
                path.write_bytes(serial.encode())
            window = self.new_window()
            window.catalog = TextureCatalog([
                {"game": "Catalog GTA", "game_serial": "SLUS-20312", "path": "old"},
                {"game": "First", "game_serial": "SLES-12345", "path": "old-a"},
                {"game": "Second", "game_serial": "SLES-12345", "path": "old-b"},
            ])
            before = copy.deepcopy(window.catalog.textures)
            window._user_title_mapping = {
                "SLUS-20312": "Mapped GTA", "SLES-12345": "Mapped Title",
                "SLUS-99999": "Mapped Unknown",
            }
            window.root = Mock()
            window.scan_button = Mock()
            window.status = Mock()
            window._scan_active = False
            window._scan_results = queue.Queue()
            real_thread = threading.Thread
            with (patch("app.filedialog") as dialogs, patch("app.simpledialog") as prompts,
                  patch("app.threading.Thread") as thread_type):
                dialogs.askdirectory.return_value = str(root)
                prompts.askstring.return_value = AUTO_DETECT_GAME
                window.scan_folder()
                options = thread_type.call_args.kwargs["kwargs"]
                window._user_title_mapping["SLES-12345"] = "Changed"
                window.catalog.textures[0]["game"] = "Changed"
                thread = real_thread(
                    target=TextureDatabaseApp._scan_folder_worker_run, kwargs=options,
                )
                thread.start()
                thread.join()
                scanned, _, error, *_ = window._scan_results.get_nowait()
                self.assertIsNone(error)
                self.assertEqual(
                    {entry["game_serial"]: entry["game"] for entry in scanned.textures},
                    {"SLUS-20312": "Catalog GTA", "SLES-12345": "Mapped Title",
                     "SLUS-99999": "Mapped Unknown", "SCUS-97328": "Gran Turismo 4"},
                )
                window.catalog.textures[0]["game"] = before[0]["game"]
                dialogs.askopenfilename.return_value = str(
                    root / "SLES-12345 - Folder Title" / "texture.png"
                )
                prompts.askstring.return_value = None
                window.add_file()
                self.assertEqual(prompts.askstring.call_args.kwargs["initialvalue"], "Changed")
            self.assertEqual(window.catalog.textures, before)
            self.assertFalse(window.catalog.is_dirty)

    def test_bulk_serial_assignment_rejects_invalid_selection_and_serial_without_changes(self):
        catalog = TextureCatalog([
            {"game": "Game", "game_serial": "", "path": "a.png"},
            {"game": "Game", "game_serial": "SLUS-12345", "path": "b.png"},
            {"game": "Other", "game_serial": "SLES-12345", "path": "c.png"},
        ])
        before = copy.deepcopy(catalog.textures)
        index = catalog._index.copy()
        for game, serial in [
            ("All games", "SLUS-12345"), ("", "SLUS-12345"),
            ("Missing", "SLUS-12345"), ("Game (SLUS-12345)", "SLUS-12345"),
            ("Other", "SLUS-12345"), ("Game", ""), ("Game", "SLUS-1234"),
            ("Game", "text SLUS-12345"), ("Game", None),
        ]:
            with self.subTest(game=game, serial=serial):
                with self.assertRaises(ValueError):
                    catalog.assign_game_serial(game, serial)
                self.assertEqual(catalog.textures, before)
                self.assertEqual(catalog._index, index)
                self.assertFalse(catalog.is_dirty)

    def test_bulk_serial_assignment_only_accepts_exact_selector_labels(self):
        catalog = TextureCatalog([
            {"game": "All games", "game_serial": "", "path": "a.png"},
            {"game": "Game (SLUS-12345)", "game_serial": "", "path": "b.png"},
            {"game": "Game", "game_serial": "SLUS-12345", "path": "c.png"},
            {"game": "Alternative", "game_serial": "SLUS-12345", "path": "d.png"},
            {"game": "game (SLUS-12345)", "game_serial": "", "path": "e.png"},
        ])
        with self.assertRaises(ValueError):
            catalog.assign_game_serial("Alternative", "SLUS-99999")
        self.assertEqual(catalog.assign_game_serial("All games [no serial]", "slus_999.99"), 1)
        entries = {entry["file_name"]: entry for entry in catalog.textures}
        self.assertEqual(entries["a.png"]["game_serial"], "SLUS-99999")
        self.assertEqual(entries["b.png"]["game_serial"], "")
        self.assertEqual(entries["e.png"]["game_serial"], "")
        self.assertEqual(entries["c.png"]["game_serial"], "SLUS-12345")

    def test_bulk_serial_assignment_combines_duplicates_and_reindexes(self):
        rows = [
            {"id": "legacy", "game": "Legacy", "game_serial": "", "path": "a.png",
             "sha256": "same", "description": "legacy description", "tags": ["legacy"],
             "alpha_behavior": "Partial transparency works", "alpha_notes": "legacy note"},
            {"id": "target", "game": "Target", "game_serial": "SLUS-12345", "path": "b.png",
             "sha256": "same", "description": "target description", "tags": ["target"],
             "width": 64, "alpha_behavior": "Alpha ignored / renders black",
             "alpha_notes": "target note"},
            {"game": "Legacy", "game_serial": "", "path": "unique.png", "sha256": "unique"},
            {"game": "Other", "game_serial": "", "path": "other.png", "sha256": "same"},
        ]
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                catalog = TextureCatalog(reversed(rows) if reverse else rows)
                self.assertEqual(catalog.serial_assignment_count("Legacy"), 2)
                self.assertEqual(catalog.assign_game_serial("Legacy", "slus_123.45"), 2)
                self.assertTrue(catalog.is_dirty)
                self.assertEqual(len(catalog.textures), 3)
                combined = next(e for e in catalog.textures
                                if e["game_serial"] == "SLUS-12345" and e["sha256"] == "same")
                self.assertEqual(set(combined["tags"]), {"legacy", "target"})
                self.assertEqual(set(combined["description"].split(" | ")),
                                 {"legacy description", "target description"})
                self.assertEqual(combined["width"], 64)
                self.assertEqual(combined["alpha_behavior"], "Conflicting reports")
                self.assertIn("legacy note", combined["alpha_notes"])
                self.assertIn("target note", combined["alpha_notes"])
                self.assertEqual(next(e for e in catalog.textures if e["game"] == "Other")["game_serial"], "")
                _, added = catalog.add({"game": "New spelling", "game_serial": "SLUS-12345",
                                        "path": "new.png", "sha256": "same"})
                self.assertFalse(added)
                _, added = catalog.add({"game": "Legacy", "game_serial": "",
                                        "path": "new.png", "sha256": "unique"})
                self.assertTrue(added)
                with tempfile.TemporaryDirectory() as temporary:
                    for extension in (".json", ".csv", ".txt"):
                        path = Path(temporary) / ("catalog" + extension)
                        catalog.save(path)
                        loaded = TextureCatalog.load(path)
                        self.assertEqual(len(loaded.textures), len(catalog.textures))
                        restored = next(e for e in loaded.textures
                                        if e["game_serial"] == "SLUS-12345" and e["sha256"] == "same")
                        self.assertEqual(set(restored["tags"]), {"legacy", "target"})
                        self.assertEqual(restored["alpha_behavior"], "Conflicting reports")

    def test_bulk_serial_assignment_combines_path_matches_without_touching_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "texture.png"
            path.write_bytes(b"original texture")
            catalog = TextureCatalog([
                {"game": "Legacy", "game_serial": "", "path": str(path), "tags": ["legacy"]},
                {"game": "Target", "game_serial": "SLUS-12345", "path": str(path),
                 "tags": ["target"]},
            ])
            self.assertEqual(catalog.assign_game_serial("Legacy", "SLUS-12345"), 1)
            self.assertEqual(len(catalog.textures), 1)
            self.assertEqual(set(catalog.textures[0]["tags"]), {"legacy", "target"})
            self.assertEqual(path.read_bytes(), b"original texture")

    def test_bulk_serial_assignment_prefers_available_collision_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            available = root / "available.png"
            available.write_bytes(b"texture")
            missing = root / "missing.png"
            for reverse, legacy_available in ((False, False), (True, False),
                                              (False, True), (True, True)):
                with self.subTest(reverse=reverse, legacy_available=legacy_available):
                    legacy_path, target_path = ((available, missing) if legacy_available
                                                else (missing, available))
                    rows = [
                        {"id": "legacy", "game": "Legacy", "game_serial": "", "path": str(legacy_path),
                         "file_name": "legacy-name.png", "source_kind": "dump", "sha256": "same",
                         "tags": ["legacy"], "description": "legacy"},
                        {"id": "target", "game": "Target", "game_serial": "SLUS-12345",
                         "path": str(target_path), "file_name": "target-name.png",
                         "source_kind": "replacement", "sha256": "same", "tags": ["target"],
                         "description": "target"},
                        {"game": "Other", "game_serial": "SLES-12345", "path": str(missing),
                         "sha256": "same", "tags": ["other"]},
                    ]
                    catalog = TextureCatalog(reversed(rows) if reverse else rows)
                    catalog.assign_game_serial("Legacy", "SLUS-12345")
                    combined = next(e for e in catalog.textures if e["game_serial"] == "SLUS-12345")
                    self.assertEqual((combined["path"], combined["file_name"], combined["source_kind"]),
                                     (str(available), "legacy-name.png" if legacy_available else "target-name.png",
                                      "dump" if legacy_available else "replacement"))
                    self.assertEqual(set(combined["tags"]), {"legacy", "target"})
                    self.assertEqual(set(combined["description"].split(" | ")), {"legacy", "target"})
                    other = next(e for e in catalog.textures if e["game_serial"] == "SLES-12345")
                    self.assertEqual((other["path"], other["tags"]), (str(missing), ["other"]))
                    _, added = catalog.add({"game": "Target", "game_serial": "SLUS-12345",
                                            "path": "another.png", "sha256": "same"})
                    self.assertFalse(added)

    def test_bulk_serial_assignment_keeps_first_source_when_both_missing(self):
        rows = [
            {"game": "Legacy", "game_serial": "", "path": "missing-a.png", "source_kind": "dump",
             "sha256": "same", "tags": ["a"]},
            {"game": "Target", "game_serial": "SLUS-12345", "path": "missing-b.png",
             "source_kind": "replacement", "sha256": "same", "tags": ["b"]},
        ]
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                ordered = list(reversed(rows)) if reverse else rows
                catalog = TextureCatalog(ordered)
                catalog.assign_game_serial("Legacy", "SLUS-12345")
                combined = catalog.textures[0]
                self.assertEqual(combined["path"], ordered[0]["path"])
                self.assertEqual(combined["source_kind"], ordered[0]["source_kind"])
                self.assertEqual(set(combined["tags"]), {"a", "b"})

    def test_bulk_serial_assignment_keeps_first_source_when_both_available(self):
        with tempfile.TemporaryDirectory() as temporary:
            paths = [Path(temporary) / "a.png", Path(temporary) / "b.png"]
            for path in paths:
                path.write_bytes(b"texture")
            rows = [
                {"game": "Legacy", "game_serial": "", "path": str(paths[0]), "sha256": "same"},
                {"game": "Target", "game_serial": "SLUS-12345", "path": str(paths[1]), "sha256": "same"},
            ]
            for reverse in (False, True):
                ordered = list(reversed(rows)) if reverse else rows
                catalog = TextureCatalog(ordered)
                catalog.assign_game_serial("Legacy", "SLUS-12345")
                self.assertEqual(catalog.textures[0]["path"], ordered[0]["path"])

    def test_normal_reindex_does_not_change_source_preference(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            available = root / "available.png"
            available.write_bytes(b"texture")
            missing = root / "missing.png"
            catalog = TextureCatalog([
                {"game": "Game", "game_serial": "SLUS-12345", "path": str(missing), "sha256": "same"},
                {"game": "Game", "game_serial": "SLUS-12345", "path": str(available), "sha256": "same"},
            ])
            self.assertEqual(catalog.textures[0]["path"], str(missing))

    def test_bulk_serial_assignment_prompt_and_confirmation(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window.catalog = TextureCatalog([
            {"game": "Legacy", "game_serial": "", "path": "a.png"},
            {"game": "Legacy", "game_serial": "", "path": "b.png"},
            {"game": "Target", "game_serial": "SLUS-12345", "path": "c.png"},
        ])
        window.root = Mock()
        window.game_filter = Mock()
        window.game_filter.get.return_value = "Legacy"
        window.reset_page = Mock()
        window.table = Mock()
        window.table.selection.return_value = ("selected-id",)
        window.clear_details = Mock()
        window.folder_picker = Mock()
        with patch("app.simpledialog") as prompt, patch("app.messagebox") as messages:
            for value in (None, "", "invalid"):
                prompt.askstring.return_value = value
                window.assign_game_serial()
            messages.askyesno.assert_not_called()
            self.assertFalse(window.catalog.is_dirty)
            prompt.askstring.return_value = "slus_123.45"
            messages.askyesno.return_value = False
            window.assign_game_serial()
            confirmation = messages.askyesno.call_args.args[1]
            self.assertIn("2 texture", confirmation)
            self.assertIn("SLUS-12345", confirmation)
            self.assertIn("will merge", confirmation)
            self.assertIn("Source texture files will not be changed", confirmation)
            self.assertIn("Unsaved texture detail edits will be discarded", confirmation)
            self.assertFalse(window.catalog.is_dirty)
            window.clear_details.assert_not_called()
            messages.askyesno.return_value = True
            window.assign_game_serial()
            self.assertTrue(window.catalog.is_dirty)
            self.assertEqual(len(window.catalog.search(game=window.game_filter.set.call_args.args[0])), 3)
            window.table.selection_remove.assert_called_once_with("selected-id")
            window.clear_details.assert_called_once()
            window.folder_picker.set.assert_called_once_with("")
            window.reset_page.assert_called_once()

    def test_bulk_serial_assignment_ui_rejects_unselected_and_serial_groups(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window.catalog = TextureCatalog([
            {"game": "Target", "game_serial": "SLUS-12345", "path": "a.png"},
        ])
        window.root = Mock()
        window.game_filter = Mock()
        with patch("app.simpledialog") as prompt, patch("app.messagebox") as messages:
            for game in ("All games", "Missing", "Target (SLUS-12345)"):
                window.game_filter.get.return_value = game
                window.assign_game_serial()
            prompt.askstring.assert_not_called()
            self.assertEqual(messages.showerror.call_count, 3)
            self.assertFalse(window.catalog.is_dirty)

    def test_rename_serial_group_preserves_records_and_round_trips(self):
        catalog = TextureCatalog([
            {"game": "Grand Theft Auto III", "game_serial": "SLUS-20312", "path": "a.png"},
            {"game": "Wrong spelling", "game_serial": "SLUS-20312", "path": "b.png"},
            {"game": "Final Fantasy X", "game_serial": "SLES-12345", "path": "a.png"},
            {"game": "Grand Theft Auto III", "game_serial": "", "path": "a.png"},
        ])
        before = copy.deepcopy(catalog.textures)
        game = next(label for label in catalog.game_options() if "SLUS-20312" in label)
        for invalid_game in ("All games", "Missing", "Grand Theft Auto III"):
            with self.subTest(game=invalid_game), self.assertRaises(ValueError):
                catalog.rename_serial_group(invalid_game, "Final Fantasy X")
        for invalid_title in ("", "  ", None):
            with self.subTest(title=invalid_title), self.assertRaises(ValueError):
                catalog.rename_serial_group(game, invalid_title)
        self.assertEqual(catalog.textures, before)
        self.assertFalse(catalog.is_dirty)
        self.assertEqual(catalog.rename_serial_group(game, " Final Fantasy X "), 2)
        self.assertTrue(catalog.is_dirty)
        for previous, current in zip(before, catalog.textures):
            expected = copy.deepcopy(previous)
            if expected["game_serial"] == "SLUS-20312":
                expected["game"] = "Final Fantasy X"
            self.assertEqual(current, expected)
        self.assertEqual(catalog.serial_title_suggestions()["SLUS-20312"], "Final Fantasy X")
        game = next(label for label in catalog.game_options() if "SLUS-20312" in label)
        catalog.mark_saved()
        self.assertEqual(catalog.rename_serial_group(game, "Final Fantasy X"), 0)
        self.assertFalse(catalog.is_dirty)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "catalog.json"
            catalog.save(path)
            self.assertEqual(
                {row["id"]: row for row in TextureCatalog.load(path).textures},
                {row["id"]: row for row in catalog.textures},
            )

    def test_rename_serial_group_confirmation_and_cancellation(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window.catalog = TextureCatalog([
            {"game": "Old", "game_serial": "SLUS-20312", "path": "a"},
            {"game": "Different", "game_serial": "SLUS-20312", "path": "b"},
            {"game": "Other", "game_serial": "SLES-12345", "path": "c"},
        ])
        window.root = Mock()
        window.game_filter = Mock()
        window.game_filter.get.return_value = next(
            label for label in window.catalog.game_options() if "SLUS-20312" in label
        )
        window.table = Mock()
        window.table.selection.return_value = ("selected-id",)
        window.clear_details = Mock()
        window.folder_picker = Mock()
        window.reset_page = Mock()
        with patch("app.simpledialog") as prompt, patch("app.messagebox") as messages:
            window._scan_active = True
            window.rename_serial_group()
            prompt.askstring.assert_not_called()
            window._scan_active = False
            for value in (None, "  "):
                prompt.askstring.return_value = value
                window.rename_serial_group()
            self.assertEqual(prompt.askstring.call_args.kwargs["initialvalue"], "Final Fantasy X")
            messages.askyesno.assert_not_called()
            prompt.askstring.return_value = "Final Fantasy X"
            messages.askyesno.return_value = False
            window.rename_serial_group()
            confirmation = messages.askyesno.call_args.args[1]
            self.assertIn("2 texture record(s)", confirmation)
            self.assertIn("regardless of other filters", confirmation)
            self.assertIn("Unsaved texture detail edits", confirmation)
            self.assertFalse(window.catalog.is_dirty)
            window.clear_details.assert_not_called()
            messages.askyesno.return_value = True
            window.rename_serial_group()
            self.assertEqual([e["game"] for e in window.catalog.textures],
                             ["Final Fantasy X", "Final Fantasy X", "Other"])
            self.assertEqual(window.game_filter.set.call_args.args[0], "Final Fantasy X (SLUS-20312)")
            window.table.selection_remove.assert_called_once_with("selected-id")
            window.clear_details.assert_called_once()
            window.reset_page.assert_called_once()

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
            self.assertEqual(entries["chair.png"]["game"], "Final Fantasy X")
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

    def test_scan_uses_bundled_database_without_guessing_conflicts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for serial, name in (("SLUS-21258", "known.png"),
                                 ("SLES-53357", "conflict.png"),
                                 ("SLUS-21258/SLES-53357", "ambiguous.png")):
                path = root / serial / "dump" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode())
            catalog = TextureCatalog()
            self.assertEqual(catalog.scan(root, AUTO_DETECT_GAME), (3, 0))
            entries = {row["file_name"]: row for row in catalog.textures}
            self.assertEqual(entries["known.png"]["game"], ".hack//G.U. Vol.1 - Rebirth")
            self.assertEqual(entries["conflict.png"]["game"], "SLES-53357")
            self.assertEqual(entries["ambiguous.png"]["game"], "Unassigned")
            self.assertEqual(entries["ambiguous.png"]["game_serial"], "")

    def test_scan_and_round_trip_additional_serial_prefixes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for folder, name in (("sccs_400.01", "game.png"),
                                 ("PAPX-90230", "demo.png"),
                                 ("SCCS-40001/PAPX-90230", "ambiguous.png")):
                path = root / folder / "dump" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode())
            catalog = TextureCatalog()
            self.assertEqual(catalog.scan(root, AUTO_DETECT_GAME, dumps_only=True), (3, 0))
            entries = {row["file_name"]: row for row in catalog.textures}
            self.assertEqual((entries["game.png"]["game_serial"], entries["game.png"]["game"]),
                             ("SCCS-40001", "Ape Escape 2"))
            self.assertEqual((entries["demo.png"]["game_serial"], entries["demo.png"]["game"]),
                             ("PAPX-90230", "Arc the Lad - Seirei no Tasogare - Premiere Disc"))
            self.assertEqual((entries["ambiguous.png"]["game_serial"], entries["ambiguous.png"]["game"]),
                             ("", "Unassigned"))
            path = root / "catalog.json"
            catalog.save(path)
            loaded = TextureCatalog.load(path)
            self.assertEqual(
                {row["id"]: row for row in loaded.textures},
                {row["id"]: row for row in catalog.textures},
            )

    def test_dumps_only_scan_filters_by_deepest_classification_and_counts_skips(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = [
                root / "dump" / "direct.png",
                root / "organized dumps" / "subfolder" / "nested.png",
                root / "dump" / "replacements" / "excluded.png",
                root / "replacements" / "organized" / "included.png",
                root / "replacements" / "excluded.png",
                root / "misc" / "unknown.png",
            ]
            for index, path in enumerate(paths):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(str(index).encode())
            (root / "misc" / "ignored.txt").write_text("not a texture")

            for include_replacements in (False, True):
                with self.subTest(include_replacements=include_replacements):
                    catalog = TextureCatalog()
                    self.assertEqual(catalog.scan(
                        root, "Game", include_replacements=include_replacements,
                        dumps_only=True,
                    ), (3, 3))
                    self.assertEqual(
                        {entry["file_name"] for entry in catalog.textures},
                        {"direct.png", "nested.png", "included.png"},
                    )
                    self.assertTrue(all(entry["source_kind"] == "dump"
                                        for entry in catalog.textures))
                    self.assertEqual(catalog.scan(root, "Game", dumps_only=True), (0, 6))

    def test_dumps_only_scans_selected_dump_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "dump"
            (root / "replacements").mkdir(parents=True)
            (root / "direct.png").write_bytes(b"direct")
            (root / "replacements" / "excluded.png").write_bytes(b"replacement")
            catalog = TextureCatalog()
            self.assertEqual(catalog.scan(root, "Game", include_replacements=True,
                                          dumps_only=True), (1, 1))
            self.assertEqual(catalog.textures[0]["file_name"], "direct.png")
            self.assertEqual(catalog.textures[0]["source_kind"], "dump")

    def test_scan_classifies_additional_dump_and_replacement_folder_names(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for folder in ("SLUS-20312/Organized Dumped Textures",
                           "SLUS-20312/Texture Replacements"):
                path = root / folder / "texture.png"
                path.parent.mkdir(parents=True)
                path.write_bytes(folder.encode())
            catalog = TextureCatalog()
            self.assertEqual(catalog.scan(root, AUTO_DETECT_GAME), (1, 1))
            entry = catalog.textures[0]
            self.assertEqual(entry["source_kind"], "dump")
            self.assertEqual(entry["game_serial"], "SLUS-20312")
            self.assertEqual(entry["game"], "Final Fantasy X")

    def test_scan_nested_reordered_organized_folders_and_preserves_relative_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dump = root / "SLUS-20312" / "Dumps Organized" / "World" / "tree.png"
            replacement = (root / "SLUS-20312" / "Dumps Organized"
                           / "Organized Replacements" / "World" / "tree.png")
            for path, content in ((dump, b"dump"), (replacement, b"replacement")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            entries = list(TextureCatalog.scan_entries(
                root, AUTO_DETECT_GAME, include_replacements=True,
            ))
            self.assertEqual(
                {(entry["source_kind"], entry["folder"]) for entry in entries},
                {
                    ("dump", "SLUS-20312/Dumps Organized/World"),
                    ("replacement", "SLUS-20312/Dumps Organized/Organized Replacements/World"),
                },
            )
            skipped = [0]
            dumps = list(TextureCatalog.scan_entries(
                root, AUTO_DETECT_GAME, dumps_only=True, skipped=skipped,
            ))
            self.assertEqual([entry["path"] for entry in dumps], [str(dump.resolve())])
            self.assertEqual(skipped, [1])

    def test_scan_applies_user_folder_rules_without_losing_nested_organization(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dump = root / "My Texture Exports" / "World" / "tree.png"
            replacement = root / "My Replacement Pack" / "World" / "tree.png"
            for path in (dump, replacement):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(path.parent.name.encode())
            rules = [
                {"name": "My Texture Exports", "source_kind": "dump"},
                {"name": "My Replacement Pack", "source_kind": "replacement"},
            ]
            scanned = list(TextureCatalog.scan_entries(
                root, "Example Game", include_replacements=True, folder_rules=rules,
            ))
            self.assertEqual(
                {entry["source_kind"]: entry["folder"] for entry in scanned},
                {
                    "dump": "My Texture Exports/World",
                    "replacement": "My Replacement Pack/World",
                },
            )
            skipped = [0]
            dumps = list(TextureCatalog.scan_entries(
                root, "Example Game", dumps_only=True, folder_rules=rules,
                skipped=skipped,
            ))
            self.assertEqual([entry["path"] for entry in dumps], [str(dump.resolve())])
            self.assertEqual(skipped, [1])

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
            self.assertEqual(entries["b.png"]["game"], "Final Fantasy X")
            self.assertEqual(entries["c.png"]["game"], "SLES-99999")
            self.assertEqual(entries["d.png"]["game"], "Unassigned")
            self.assertEqual(entries["d.png"]["game_serial"], "")
            self.assertEqual(entries["e.png"]["game"], "SLUS-33333")

    def test_scan_and_add_prompts_suggest_folder_labels_conservatively(self):
        window = self.new_window()
        window._scan_active = False
        window.root = Mock()
        cases = [
            ("SLUS-99999 - Custom Title", "Custom Title", "Custom Title"),
            ("SLUS-20312 - Wrong Label", "Final Fantasy X", "Final Fantasy X"),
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

    def test_catalog_title_snapshot_ignores_generic_and_conflicting_names(self):
        catalog = TextureCatalog([
            {"game": "My Game", "game_serial": "SLUS-12345", "path": "a.png"},
            {"game": "MY GAME", "game_serial": "slus_123.45", "path": "b.png"},
            {"game": "unassigned", "game_serial": "SLUS-12345", "path": "c.png"},
            {"game": "SLES_999.99", "game_serial": "SLUS-12345", "path": "d.png"},
            {"game": "First", "game_serial": "SLES-12345", "path": "e.png"},
            {"game": "First!", "game_serial": "SLES-12345", "path": "f.png"},
            {"game": "Unassigned", "game_serial": "SLUS-99999", "path": "g.png"},
            {"game": "No serial", "game_serial": "", "path": "SLUS-88888/h.png"},
        ])
        before = copy.deepcopy(catalog.textures)
        snapshot = catalog.serial_title_suggestions()
        self.assertEqual(snapshot, {"SLUS-12345": "My Game"})
        self.assertEqual(catalog.textures, before)
        catalog.textures[0]["game"] = "Edited"
        self.assertEqual(snapshot, {"SLUS-12345": "My Game"})
        self.assertNotIn("SLUS-12345", catalog.serial_title_suggestions())
        catalog.remove(catalog.textures[0]["id"])
        self.assertEqual(catalog.serial_title_suggestions()["SLUS-12345"], "MY GAME")
        catalog.add({"game": "Different", "game_serial": "SLUS-12345", "path": "new.png"})
        self.assertNotIn("SLUS-12345", catalog.serial_title_suggestions())

    def test_auto_scan_uses_per_serial_snapshot_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folders = [
                "SLUS-20312 - Wrong Label", "SLES-12345 - Folder Title",
                "SLUS-99999 - Folder Title", "SLES-99999",
                "SLUS-11111 - First/SLES-22222 - Second",
                "SCUS-97328 - Wrong Label",
            ]
            for index, folder in enumerate(folders):
                path = root / folder / f"{index}.png"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(str(index).encode())
            catalog = TextureCatalog([
                {"game": "Custom GTA", "game_serial": "SLUS-20312", "path": "old-a"},
                {"game": "Conflict A", "game_serial": "SLES-12345", "path": "old-b"},
                {"game": "Conflict B", "game_serial": "SLES-12345", "path": "old-c"},
                {"game": "Orphan", "game_serial": "", "path": "SLUS-99999/old-d"},
                {"game": "Conflict A", "game_serial": "SCUS-97328", "path": "old-e"},
                {"game": "Conflict B", "game_serial": "SCUS-97328", "path": "old-f"},
            ])
            before = copy.deepcopy(catalog.textures)
            self.assertEqual(catalog.scan(root, AUTO_DETECT_GAME), (6, 0))
            entries = {entry["file_name"]: entry for entry in catalog.textures}
            self.assertEqual([entries[f"{n}.png"]["game"] for n in range(6)],
                             ["Custom GTA", "Folder Title", "Folder Title",
                              "SLES-99999", "Unassigned", "Gran Turismo 4"])
            self.assertEqual(entries["4.png"]["game_serial"], "")
            self.assertEqual(catalog.textures[:len(before)], before)

    def test_direct_scan_snapshot_is_not_changed_by_new_records_or_edits(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "SLUS-12345"
            root.mkdir()
            for name in ("a.png", "b.png"):
                (root / name).write_bytes(name.encode())
            catalog = TextureCatalog([
                {"game": "Original", "game_serial": "SLUS-12345", "path": "old"}
            ])
            def edit_during_scan(_path):
                catalog.textures[0]["game"] = "Changed"
                return {}
            with patch("app.image_metadata", side_effect=edit_during_scan):
                self.assertEqual(catalog.scan(root, AUTO_DETECT_GAME), (2, 0))
            self.assertEqual([entry["game"] for entry in catalog.textures[1:]],
                             ["Original", "Original"])

    def test_scan_prompt_and_worker_use_ui_thread_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for serial in ("SLUS-20312", "SLES-12345"):
                path = root / serial / "dump" / "texture.png"
                path.parent.mkdir(parents=True)
                path.write_bytes(serial.encode())
            unknown = root / "unknown.png"
            unknown.write_bytes(b"unknown")
            replacement = root / "replacements" / "texture.png"
            replacement.parent.mkdir()
            replacement.write_bytes(b"replacement")
            window = self.new_window()
            window.catalog = TextureCatalog([
                {"game": "Custom GTA", "game_serial": "SLUS-20312", "path": "old-a"},
                {"game": "Other title", "game_serial": "SLES-12345", "path": "old-b"},
            ])
            window.root = Mock()
            window.scan_button = Mock()
            window.status = Mock()
            window._scan_active = False
            window._scan_results = queue.Queue()
            main_thread = threading.get_ident()
            calls = []
            flag_calls = []
            flags = {"dumps_only": True, "include_replacements": True}
            def read_flag(name):
                flag_calls.append((name, threading.get_ident()))
                return flags[name]
            window.dumps_only = Mock()
            window.dumps_only.get.side_effect = lambda: read_flag("dumps_only")
            window.include_replacements = Mock()
            window.include_replacements.get.side_effect = lambda: read_flag("include_replacements")
            original = window.catalog.serial_title_suggestions
            def snapshot():
                calls.append(threading.get_ident())
                return original()
            real_thread = threading.Thread
            with (patch.object(window.catalog, "serial_title_suggestions", side_effect=snapshot),
                  patch("app.filedialog") as dialogs, patch("app.simpledialog") as prompts,
                  patch("app.threading.Thread") as thread_type):
                dialogs.askdirectory.return_value = str(root)
                def accept_prompt(*args, **kwargs):
                    window.catalog.textures[1]["game"] = "Edited during prompt"
                    return AUTO_DETECT_GAME
                prompts.askstring.side_effect = accept_prompt
                window.scan_folder()
                self.assertEqual(prompts.askstring.call_args.kwargs["initialvalue"], AUTO_DETECT_GAME)
                window.catalog.textures[0]["game"] = "Edited after start"
                flags["dumps_only"] = False
                worker_options = thread_type.call_args.kwargs["kwargs"]
                thread = real_thread(
                    target=TextureDatabaseApp._scan_folder_worker_run, kwargs=worker_options,
                )
                thread.start()
                thread.join()
            scanned, skipped, error, *_ = window._scan_results.get_nowait()
            self.assertIsNone(error)
            self.assertEqual(skipped, 2)
            self.assertEqual(calls, [main_thread, main_thread])
            self.assertEqual(flag_calls, [("include_replacements", main_thread),
                                          ("dumps_only", main_thread)])
            self.assertEqual({entry["game"] for entry in scanned.textures},
                             {"Custom GTA", "Edited during prompt"})

    def test_catalog_suggestions_in_prompts_and_cancel(self):
        window = self.new_window()
        window.catalog = TextureCatalog([
            {"game": "Custom GTA", "game_serial": "SLUS-20312", "path": "old"},
        ])
        window._scan_active = False
        window.root = Mock()
        with (patch("app.filedialog") as dialogs, patch("app.simpledialog") as prompts,
              patch("app.threading.Thread") as thread_type):
            dialogs.askdirectory.return_value = "SLUS-20312 - Wrong"
            dialogs.askopenfilename.return_value = "SLUS-20312 - Wrong/texture.png"
            prompts.askstring.return_value = None
            window.scan_folder()
            self.assertEqual(prompts.askstring.call_args.kwargs["initialvalue"], "Custom GTA")
            window.add_file()
            self.assertEqual(prompts.askstring.call_args.kwargs["initialvalue"], "Custom GTA")
            thread_type.assert_not_called()
            self.assertFalse(window._scan_active)
            self.assertEqual(len(window.catalog.textures), 1)

    def test_add_file_accepts_catalog_suggestion_without_renaming_existing_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "SLUS-20312" / "new.png"
            path.parent.mkdir()
            path.write_bytes(b"new")
            window = self.new_window()
            window.catalog = TextureCatalog([
                {"game": "Custom GTA", "game_serial": "SLUS-20312", "path": "old"},
            ])
            before = copy.deepcopy(window.catalog.textures[0])
            window.root = Mock()
            window.refresh = Mock()
            window.table = Mock()
            window.on_select = Mock()
            with patch("app.filedialog") as dialogs, patch("app.simpledialog") as prompts:
                dialogs.askopenfilename.return_value = str(path)
                prompts.askstring.side_effect = lambda *args, **kwargs: kwargs["initialvalue"]
                window.add_file()
            self.assertEqual(window.catalog.textures[0], before)
            self.assertEqual(window.catalog.textures[1]["game"], "Custom GTA")
            self.assertEqual(window.catalog.textures[1]["game_serial"], "SLUS-20312")

    def test_add_file_identity_prefers_entered_serial_then_parent_over_filename(self):
        cases = (
            ("SLUS-12345/dumps/SLES-54321.png", "SLES-99999", "SLES-99999", "dump"),
            ("SLUS-12345/dumps/SLES-54321.png", "Game", "SLUS-12345", "dump"),
            ("replacements/SLES-54321.png", "Game", "SLES-54321", "replacement"),
            ("other/texture.png", "Game", "", ""),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for relative, game, serial, kind in cases:
                with self.subTest(relative=relative, game=game):
                    path = Path(temporary) / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"texture")
                    window = self.new_window()
                    window.catalog = TextureCatalog()
                    window.root = Mock()
                    window.refresh = Mock()
                    window.table = Mock()
                    window.on_select = Mock()
                    with patch("app.filedialog") as dialogs, patch("app.simpledialog") as prompts:
                        dialogs.askopenfilename.return_value = str(path)
                        prompts.askstring.return_value = game
                        window.add_file()
                    entry = window.catalog.textures[0]
                    self.assertEqual(entry["game_serial"], serial)
                    self.assertEqual(entry["source_kind"], kind)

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

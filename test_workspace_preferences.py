import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import app


class WorkspacePreferenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "workspace-preferences.json"
        self.path_patch = patch("app._workspace_preferences_path", return_value=self.path)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)

    def test_workspace_preferences_round_trip(self):
        preferences = {
            "sidebar_visible": False,
            "inspector_visible": True,
            "texture_filters_visible": False,
            "toolbar_options_visible": True,
            "show_gallery_metadata": True,
            "view_mode": "gallery",
            "thumbnail_size": 224,
            "window_geometry": "1440x900+0+30",
            "sidebar_width": 220,
            "inspector_width": 410,
            "entity_results_visible": False,
            "entity_results_width": 300,
            "inspector_tab": "Versions",
            "page_size": 250,
            "pcsx2_cover_directory": r"X:\PCSX2 portable\covers",
            "pcsx2_texture_directory": r"Y:\Games\PCSX2\textures",
            "pcsx2_installation_configs": [
                r"X:\PCSX2 portable\inis\PCSX2.ini",
                r"Y:\PCSX2\inis\PCSX2.ini",
            ],
            "pcsx2_selected_config": r"Y:\PCSX2\inis\PCSX2.ini",
            "recent_games": [{"id": "game-1", "title": "Game", "serial": "SLUS-00000"}],
            "recent_local_locations": [
                r"X:\PCSX2 portable\textures",
                r"Y:\Games\textures",
            ],
            "favorite_local_directories": [
                {"label": "PS2 dumps", "path": r"X:\Texture Archive\Dumps"},
                {"label": "Art refs", "path": r"Y:\Art References"},
            ],
            "folder_classification_rules": [
                {"name": "My Texture Exports", "source_kind": "dump"},
            ],
        }

        app._write_workspace_preferences(preferences)

        self.assertEqual(app._read_workspace_preferences(), preferences)
        self.assertEqual(json.loads(self.path.read_text())["version"], 1)
        self.assertFalse(any(path.suffix == ".tmp" for path in self.path.parent.iterdir()))

    def test_workspace_preferences_validate_external_values(self):
        self.path.write_text(json.dumps({
            "version": 1,
            "sidebar_visible": "false",
            "texture_filters_visible": "false",
            "toolbar_options_visible": 1,
            "view_mode": "unrecognized",
            "thumbnail_size": True,
            "page_size": True,
            "pcsx2_cover_directory": "bad\u0000path",
            "pcsx2_texture_directory": 42,
            "pcsx2_installation_configs": [
                r"X:\PCSX2\inis\PCSX2.ini",
                r"X:\PCSX2\inis\PCSX2.ini",
                "bad\u0000path",
                42,
            ],
            "pcsx2_selected_config": "bad\u0000path",
            "window_geometry": "1x999999999+999999+999999",
            "sidebar_width": 1000,
            "recent_games": [
                {"id": "valid", "title": "Title", "serial": ""},
                {"id": "\u0000", "title": "bad", "serial": ""},
            ],
            "recent_local_locations": [
                r"X:\Games\Textures",
                r"X:\Games\Textures",
                " ",
                "bad\u0000path",
                42,
                "z" * 4097,
                r"Y:\Recent",
            ],
            "favorite_local_directories": [
                {"label": "Dumps", "path": r"X:\Games\Dumps"},
                {"label": "duplicate path", "path": r"X:\Games\Dumps"},
                {"label": " ", "path": r"X:\bad"},
                {"label": "Valid label", "path": "bad\u0000path"},
                {"label": "Too long", "path": "x" * 4097},
            ],
            "folder_classification_rules": [
                {"name": "Custom Dump", "source_kind": "dump"},
                {"name": " custom_dump ", "source_kind": "replacement"},
                {"name": "../unsafe", "source_kind": "dump"},
                {"name": "Custom Replacement", "source_kind": "unknown"},
            ],
        }))

        self.assertEqual(
            app._read_workspace_preferences(),
            {
                "recent_games": [{"id": "valid", "title": "Title", "serial": ""}],
                "recent_local_locations": [r"X:\Games\Textures", r"Y:\Recent"],
                "favorite_local_directories": [
                    {"label": "Dumps", "path": r"X:\Games\Dumps"},
                ],
                "pcsx2_installation_configs": [r"X:\PCSX2\inis\PCSX2.ini"],
                "folder_classification_rules": [
                    {"name": "Custom Dump", "source_kind": "dump"},
                ],
            },
        )

    def test_folder_workflow_rules_are_validated_and_keep_only_unique_states(self):
        self.path.write_text(json.dumps({
            "version": 1,
            "folder_workflow_rules": [
                {
                    "name": "Backups",
                    "classification": "replacement",
                    "workflow_state": "backup",
                },
                {
                    "name": " backups ",
                    "classification": "replacement",
                    "workflow_state": "active",
                },
                {
                    "name": "Organized",
                    "classification": "original",
                    "workflow_state": "organized",
                },
                {
                    "name": "Wrong state",
                    "classification": "original",
                    "workflow_state": "backup",
                },
                {
                    "name": "../unsafe",
                    "classification": "replacement",
                    "workflow_state": "inactive",
                },
            ],
        }))

        self.assertEqual(
            app._read_workspace_preferences()["folder_workflow_rules"],
            [
                {
                    "name": "Backups",
                    "classification": "replacement",
                    "workflow_state": "backup",
                },
                {
                    "name": "Organized",
                    "classification": "original",
                    "workflow_state": "organized",
                },
            ],
        )

    def test_pcsx2_paths_and_page_size_are_validated_and_restored(self):
        self.path.write_text(json.dumps({
            "version": 1,
            "page_size": 500,
            "pcsx2_cover_directory": str(Path(self.temporary.name) / "covers"),
            "pcsx2_texture_directory": str(Path(self.temporary.name) / "external-drive" / "textures"),
        }))
        preferences = app._read_workspace_preferences()
        self.assertEqual(preferences["page_size"], 500)
        self.assertEqual(
            preferences["pcsx2_cover_directory"],
            str(Path(self.temporary.name) / "covers"),
        )
        self.assertEqual(
            preferences["pcsx2_texture_directory"],
            str(Path(self.temporary.name) / "external-drive" / "textures"),
        )

    def test_missing_or_unsupported_workspace_preferences_use_defaults(self):
        self.assertEqual(app._read_workspace_preferences(), {})
        self.path.write_text('{"version": 2, "sidebar_visible": false}')
        self.assertEqual(app._read_workspace_preferences(), {})

    def test_local_directory_helpers_keep_configured_paths_and_recent_locations_local(self):
        textures = Path(self.temporary.name) / "textures"
        covers = Path(self.temporary.name) / "covers"
        recent = Path(self.temporary.name) / "recent"
        for directory in (textures, covers, recent):
            directory.mkdir()
        window = app.TextureDatabaseApp.__new__(app.TextureDatabaseApp)
        window._pcsx2_texture_directory = textures
        window._pcsx2_cover_directory = covers
        window._recent_local_locations = [str(recent), str(textures)]
        favorite = Path(self.temporary.name) / "favorite"
        favorite.mkdir()
        window._favorite_local_directories = [
            {"label": "Archive", "path": str(favorite)},
            {"label": "Offline drive", "path": r"Z:\missing\textures"},
        ]

        self.assertEqual(
            window._local_directory_shortcuts(),
            [
                ("PCSX2 texture replacements", str(textures)),
                ("PCSX2 covers", str(covers)),
                ("Favorite · Archive", str(favorite)),
                ("Favorite · Offline drive · unavailable", r"Z:\missing\textures"),
                (f"Recent · {recent.name}", str(recent)),
            ],
        )
        self.assertEqual(
            window._preferred_local_directory(Path(self.temporary.name) / "missing"),
            str(favorite),
        )
        self.assertEqual(
            window._preferred_local_directory(Path(self.temporary.name) / "missing", recent),
            str(recent),
        )

    def test_remembering_a_texture_file_records_its_parent_and_moves_it_to_front(self):
        texture = Path(self.temporary.name) / "nested" / "texture.png"
        texture.parent.mkdir()
        texture.write_bytes(b"local image")
        window = app.TextureDatabaseApp.__new__(app.TextureDatabaseApp)
        window._recent_local_locations = [str(texture.parent), str(self.path.parent)]
        window._save_workspace_preferences = lambda: None

        window._remember_recent_local_location(texture)

        self.assertEqual(
            window._recent_local_locations,
            [str(texture.parent), str(self.path.parent)],
        )


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class FavoriteDirectoryManagerGuiTests(unittest.TestCase):
    def setUp(self):
        self.root = app.tk.Tk()
        self.addCleanup(self.root.destroy)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)

    @staticmethod
    def _descendants(widget):
        for child in widget.winfo_children():
            yield child
            yield from FavoriteDirectoryManagerGuiTests._descendants(child)

    def _open_manager(self):
        directory = Path(self.temporary.name) / "textures"
        directory.mkdir()
        window = app.TextureDatabaseApp.__new__(app.TextureDatabaseApp)
        window.root = self.root
        window._favorite_local_directories = [
            {"label": "Old label", "path": str(directory)},
        ]
        window._save_workspace_preferences = Mock()
        window._bind_copy_menu = Mock()
        window._manage_favorite_local_directories()
        self.root.update()
        dialog = self.root.winfo_children()[-1]
        return window, dialog

    def test_manager_renames_and_saves_favorite(self):
        window, dialog = self._open_manager()
        descendants = list(self._descendants(dialog))
        table = next(widget for widget in descendants if isinstance(widget, app.ttk.Treeview))
        entry = next(widget for widget in descendants if isinstance(widget, app.ttk.Entry))
        table.selection_set("0")
        self.root.update()
        entry.delete(0, "end")
        entry.insert(0, "My texture archive")
        rename = next(
            widget for widget in descendants
            if isinstance(widget, app.ttk.Button) and widget.cget("text") == "Rename"
        )
        rename.invoke()
        save = next(
            widget for widget in descendants
            if isinstance(widget, app.ttk.Button) and widget.cget("text") == "Save"
        )
        save.invoke()

        self.assertEqual(
            window._favorite_local_directories[0]["label"], "My texture archive",
        )
        window._save_workspace_preferences.assert_called_once_with()
        self.assertFalse(dialog.winfo_exists())

    def test_cancel_leaves_favorites_and_preferences_unchanged(self):
        window, dialog = self._open_manager()
        original = [dict(item) for item in window._favorite_local_directories]
        cancel = next(
            widget for widget in self._descendants(dialog)
            if isinstance(widget, app.ttk.Button) and widget.cget("text") == "Cancel"
        )
        cancel.invoke()

        self.assertEqual(window._favorite_local_directories, original)
        window._save_workspace_preferences.assert_not_called()
        self.assertFalse(dialog.winfo_exists())


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class GuidedSetupGuiTests(unittest.TestCase):
    def setUp(self):
        self.root = app.tk.Tk()
        self.addCleanup(self.root.destroy)
        from guided_setup import GuidedSetupWizard
        self.wizard_type = GuidedSetupWizard
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)

    def test_path_diagnostics_distinguish_required_scan_and_manual_paths(self):
        missing = Path(self.temporary.name) / "external" / "covers"
        text, valid = self.wizard_type._check_directory(
            str(missing), "PCSX2 covers", required=False,
        )
        self.assertTrue(valid)
        self.assertIn("external or redirected", text)
        text, valid = self.wizard_type._check_directory(
            str(missing), "First-scan folder", required=True,
        )
        self.assertFalse(valid)
        self.assertIn("does not exist", text)
        file_path = Path(self.temporary.name) / "not-a-folder"
        file_path.write_text("file")
        text, valid = self.wizard_type._check_directory(
            str(file_path), "First-scan folder", required=True,
        )
        self.assertFalse(valid)
        self.assertIn("file, not a directory", text)

    def test_saved_profile_keeps_its_manual_directory_overrides(self):
        from pcsx2_covers import Pcsx2Installation

        root = Path(self.temporary.name)
        config = root / "portable" / "PCSX2.ini"
        installation = Pcsx2Installation(
            name="Portable", config_path=config, data_root=config.parent,
            covers_directory=config.parent / "covers",
            textures_directory=config.parent / "textures",
        )
        wizard = self.wizard_type(
            self.root, [installation], root / "redirected" / "covers",
            root / "external" / "textures", selected_config=str(config),
            on_save=lambda *_values: None, on_start_scan=lambda *_values: None,
        )
        self.assertEqual(wizard.profile.get(), wizard._profile_label(installation))
        self.assertEqual(wizard.covers.get(), str(root / "redirected" / "covers"))
        self.assertEqual(wizard.textures.get(), str(root / "external" / "textures"))

    def test_starting_a_guided_scan_saves_profiles_and_passes_safe_defaults(self):
        scan_folder = Path(self.temporary.name)
        (scan_folder / "first-texture.png").write_bytes(b"texture")
        saved = []
        scans = []
        wizard = self.wizard_type(
            self.root, [], None, None,
            on_save=lambda *values: saved.append(values),
            on_start_scan=lambda *values: scans.append(values),
        )
        wizard.scan_folder.set(str(scan_folder))
        wizard.game.set("SLUS-00001")
        wizard._start_scan()
        self.root.update()
        self.assertEqual(len(saved), 1)
        self.assertEqual(
            scans,
            [(str(scan_folder), "SLUS-00001", {
                "include_replacements": False, "dumps_only": False,
                "force_rescan": False,
            })],
        )

    def test_configured_and_recent_directory_shortcuts_set_scan_folder(self):
        textures = Path(self.temporary.name) / "textures"
        recent = Path(self.temporary.name) / "recent"
        textures.mkdir()
        recent.mkdir()
        wizard = self.wizard_type(
            self.root, [], None, textures,
            directory_shortcuts=[
                ("PCSX2 texture replacements", str(textures)),
                ("Recent · recent", str(recent)),
            ],
            on_save=lambda *_values: None,
            on_start_scan=lambda *_values: None,
        )
        wizard.shortcut_picker.current(1)
        wizard.shortcut_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertEqual(wizard.scan_folder.get(), str(recent))


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class DefaultGalleryGuiTests(unittest.TestCase):
    def test_gallery_is_the_default_texture_view(self):
        try:
            root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(root.destroy)
        with patch("app._read_workspace_preferences", return_value={}):
            window = app.TextureDatabaseApp(root)

        def cleanup_window():
            window._stop_thumbnail_workers()
            window.sqlite_catalog.close()
            window._sqlite_working_directory.cleanup()

        self.addCleanup(cleanup_window)
        root.update()

        self.assertEqual(window.view_mode, "gallery")
        self.assertTrue(window._texture_actions_frame.winfo_ismapped())
        self.assertEqual(window.gallery_button.cget("text"), "Table view")

    def test_texture_toolbar_filters_and_options_are_collapsible_and_persistent(self):
        try:
            root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(root.destroy)
        with patch("app._read_workspace_preferences", return_value={}), \
                patch("app._write_workspace_preferences") as write_preferences:
            window = app.TextureDatabaseApp(root)

        def cleanup_window():
            window._stop_thumbnail_workers()
            window.sqlite_catalog.close()
            window._sqlite_working_directory.cleanup()

        self.addCleanup(cleanup_window)
        window._show_texture_workspace()
        root.update_idletasks()
        self.assertFalse(window._texture_filters_frame.winfo_ismapped())
        self.assertFalse(window._texture_actions_options.winfo_ismapped())
        with patch("app._write_workspace_preferences") as write_preferences:
            window._toggle_texture_filters()
            window._toggle_toolbar_options()
            root.update_idletasks()
            self.assertTrue(window._texture_filters_frame.winfo_ismapped())
            self.assertTrue(window._texture_actions_options.winfo_ismapped())
            self.assertIsNotNone(write_preferences.call_args)
            saved = write_preferences.call_args.args[0]
            self.assertTrue(saved["texture_filters_visible"])
            self.assertTrue(saved["toolbar_options_visible"])

            window._toggle_texture_filters()
            window._toggle_toolbar_options()
            root.update_idletasks()
            self.assertFalse(window._texture_filters_frame.winfo_ismapped())
            self.assertFalse(window._texture_actions_options.winfo_ismapped())


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class ResponsiveWindowGuiTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(self.root.destroy)
        self.root.geometry("1000x700+20+20")
        with patch("app._read_workspace_preferences", return_value={}):
            self.window = app.TextureDatabaseApp(self.root)

        def cleanup_window():
            self.window._stop_thumbnail_workers()
            self.window.sqlite_catalog.close()
            self.window._sqlite_working_directory.cleanup()

        self.addCleanup(cleanup_window)
        self.root.update()

    def test_destroyed_toolbar_cancels_pending_idle_reflow(self):
        toolbar = app.ttk.Frame(self.root)
        toolbar.pack()
        app.ttk.Button(toolbar, text="Action").pack()
        self.window._bind_responsive_toolbar(toolbar)
        pending = set(toolbar._owned_after_ids)
        self.assertTrue(pending)
        toolbar.destroy()
        self.root.update_idletasks()
        remaining = set(self.root.tk.call("after", "info"))
        self.assertFalse(pending & remaining)

    def test_backup_settings_remain_usable_with_long_history_and_small_window(self):
        self.window._backup_settings = replace(
            self.window._backup_settings,
            last_backup_path="/backup/" + "very-long-name-" * 35 + ".ps2tdb",
            last_error="Backup warning: " + "details " * 120,
        )
        self.window.open_automatic_backup_settings()
        dialog = next(
            child for child in self.root.winfo_children()
            if isinstance(child, app.tk.Toplevel)
            and child.title() == "Automatic backup settings"
        )
        self.root.update()
        for dark in (False, True):
            self.window.dark_mode.set(dark)
            self.window._apply_theme()
            for width, height in ((520, 320), (900, 600), (1100, 700)):
                dialog.geometry(f"{width}x{height}+0+0")
                self.root.update()
                self.root.update_idletasks()
                canvas = next(
                    child for child in dialog.winfo_children()
                    if isinstance(child, app.tk.Canvas)
                )
                buttons = [
                    widget for child in dialog.winfo_children()
                    for widget in child.winfo_children()
                    if isinstance(widget, app.ttk.Button)
                ]
                with self.subTest(dark=dark, size=(width, height)):
                    self.assertEqual(canvas.cget("background"),
                                     "#171c24" if dark else "#f4f6fa")
                    self.assertEqual(
                        {button.cget("text") for button in buttons},
                        {"Create backup now", "Save", "Close"},
                    )
                    for button in buttons:
                        self.assertTrue(button.winfo_ismapped())
                        self.assertLessEqual(
                            button.winfo_rootx() + button.winfo_width(),
                            dialog.winfo_rootx() + dialog.winfo_width(),
                        )
                        self.assertLessEqual(
                            button.winfo_rooty() + button.winfo_height(),
                            dialog.winfo_rooty() + dialog.winfo_height(),
                        )
                    if height == 320:
                        canvas.yview_moveto(0)
                        canvas.event_generate("<Button-5>")
                        self.root.update()
                        self.assertGreater(canvas.yview()[0], 0)
                    canvas.yview_moveto(1)
                    self.root.update_idletasks()
                    self.assertAlmostEqual(canvas.yview()[1], 1.0)
        dialog.event_generate("<Escape>")
        self.root.update()
        self.assertFalse(dialog.winfo_exists())

    def test_backup_settings_save_keeps_existing_policy(self):
        self.window.open_automatic_backup_settings()
        dialog = next(
            child for child in self.root.winfo_children()
            if isinstance(child, app.tk.Toplevel)
            and child.title() == "Automatic backup settings"
        )
        self.root.update()
        save = next(
            widget for child in dialog.winfo_children()
            for widget in child.winfo_children()
            if isinstance(widget, app.ttk.Button) and widget.cget("text") == "Save"
        )
        with patch("app.save_backup_settings") as save_settings:
            save.invoke()
        save_settings.assert_called_once_with(
            self.window._backup_settings_path, self.window._backup_settings,
        )
        self.assertFalse(dialog.winfo_exists())

    def test_toolbar_page_size_updates_the_settings_selection(self):
        self.window.page_size_picker.set("250")
        with patch.object(self.window, "_confirm_detail_draft", return_value=True), \
                patch.object(self.window, "refresh"):
            self.window.change_page_size()
        self.assertEqual(self.window.page_size, 250)
        self.assertEqual(self.window._performance_page_size_var.get(), "250")
        self.window.page_size_picker.set("500")
        with patch.object(self.window, "_confirm_detail_draft", return_value=False), \
                patch.object(self.window, "_restore_view_state"):
            self.window.change_page_size()
        self.assertEqual(self.window.page_size, 250)
        self.assertEqual(self.window._performance_page_size_var.get(), "250")

    def test_theme_updates_secondary_windows_and_classic_tk_widgets(self):
        self.window.dark_mode.set(False)
        self.window._apply_theme()
        secondary = app.tk.Toplevel(self.root)
        classic_label = app.tk.Label(secondary, text="Details")
        classic_label.pack()
        classic_text = app.tk.Text(secondary, height=2, width=16)
        classic_text.pack()
        classic_entry = app.tk.Entry(secondary)
        classic_entry.pack()
        classic_list = app.tk.Listbox(secondary, height=2)
        classic_list.pack()
        secondary.update_idletasks()
        self.root.update()

        with patch("app._save_dark_mode"):
            self.window.toggle_theme()
            self.root.update_idletasks()
            self.assertEqual(secondary.cget("background"), "#171c24")
            self.assertEqual(classic_label.cget("background"), "#171c24")
            self.assertEqual(classic_label.cget("foreground"), "#e8edf5")
            self.assertEqual(classic_text.cget("background"), "#252e3a")
            self.assertEqual(classic_entry.cget("insertbackground"), "#e8edf5")
            self.assertEqual(classic_list.cget("selectbackground"), "#314a66")

            self.window.toggle_theme()
            self.root.update_idletasks()
            self.assertEqual(secondary.cget("background"), "#f4f6fa")
            self.assertEqual(classic_label.cget("foreground"), "#1c2430")
            self.assertEqual(classic_text.cget("background"), "#ffffff")
            self.assertEqual(classic_list.cget("selectbackground"), "#dce9fa")

    def test_oversized_dialog_is_clamped_and_centered_on_its_owner(self):
        dialog = app.tk.Toplevel(self.root)
        dialog.transient(self.root)
        dialog.minsize(1400, 1100)
        dialog.geometry("1500x1200")
        app.ttk.Label(dialog, text="A review dialog").pack(padx=12, pady=12)
        self.root.update()

        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        self.assertLessEqual(dialog.winfo_width(), screen_width)
        self.assertLessEqual(dialog.winfo_height(), screen_height)
        self.assertGreaterEqual(dialog.winfo_rootx(), 0)
        self.assertGreaterEqual(dialog.winfo_rooty(), 0)
        self.assertLessEqual(dialog.winfo_rootx() + dialog.winfo_width(), screen_width)
        self.assertLessEqual(dialog.winfo_rooty() + dialog.winfo_height(), screen_height)
        expected_y = max(
            0,
            min(
                self.root.winfo_rooty()
                + (self.root.winfo_height() - dialog.winfo_height()) // 2,
                screen_height - dialog.winfo_height(),
            ),
        )
        self.assertEqual(dialog.winfo_rooty(), expected_y)
        self.assertLessEqual(
            abs(
                (dialog.winfo_rootx() + dialog.winfo_width() // 2)
                - (self.root.winfo_rootx() + self.root.winfo_width() // 2)
            ),
            2,
        )

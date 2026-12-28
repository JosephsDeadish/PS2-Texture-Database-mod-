import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
from app import TextureDatabaseApp


class ContributionExportScopeTests(unittest.TestCase):
    def test_exact_release_scope_takes_precedence_over_broad_game_identity(self):
        self.assertEqual(
            TextureDatabaseApp._contribution_export_filters(
                release_id="release-1",
                game_identity=("serial", "SLUS-12345"),
            ),
            {"game_ids": ("release-1",)},
        )

    def test_explicit_texture_selection_and_folder_scope_remain_precise(self):
        self.assertEqual(
            TextureDatabaseApp._contribution_export_filters(
                selected_ids=("texture-1",), release_id="release-1",
            ),
            {"texture_ids": ("texture-1",)},
        )
        self.assertEqual(
            TextureDatabaseApp._contribution_export_filters(
                folder="World", release_id="release-1",
            ),
            {"game_ids": ("release-1",), "folders": ("World",)},
        )


class TextureReferenceFieldTests(unittest.TestCase):
    def setUp(self):
        self.window = object.__new__(TextureDatabaseApp)
        self.window._detail_id = None
        self.window.path_label = Mock()
        self.window.file_status = Mock()
        self.window.detail_vars = {
            name: Mock()
            for name in ("game", "game_serial", "description", "tags", "folder", "alpha_behavior")
        }
        self.window.reference_vars = {
            name: Mock()
            for name in ("filename", "texture_stem", "sha256", "source_kind", "serial_candidates",
                         "title_conflicts")
        }
        self.window.folder_picker = Mock()
        self.window.alpha_notes_text = Mock()
        self.window.catalog = Mock()
        self.window.catalog.file_available.return_value = True

    def test_select_populates_copyable_pcsx2_and_content_hash_identifiers(self):
        entry = {
            "id": "texture-id",
            "path": "/textures/SLUS12345_00000000_ABCDEF01.png",
            "file_name": "SLUS12345_00000000_ABCDEF01.png",
            "game": "Example",
            "game_serial": "SLUS-12345",
            "source_kind": "dump",
            "description": "A texture",
            "tags": ["world"],
            "folder": "World",
            "alpha_behavior": "Unknown / not tested",
            "alpha_notes": "",
            "sha256": "a" * 64,
        }
        self.window._selected_entry = Mock(return_value=entry)

        self.window.on_select()

        self.window.detail_vars["game_serial"].set.assert_called_once_with("SLUS-12345")
        self.window.reference_vars["filename"].set.assert_called_once_with(entry["file_name"])
        self.window.reference_vars["texture_stem"].set.assert_called_once_with(
            Path(entry["file_name"]).stem
        )
        self.window.reference_vars["sha256"].set.assert_called_once_with(entry["sha256"])
        self.window.reference_vars["source_kind"].set.assert_called_once_with("Dump")

    def test_folder_candidates_ignore_filename_and_support_windows_paths(self):
        self.assertEqual(
            app._serial_candidates_label("/textures/SLUS-12345.png"),
            "No serial candidates found in parent folders.",
        )
        self.assertEqual(
            app._serial_candidates_label(r"C:\Games\SLUS_123.45\textures\file.png"),
            "Unverified folder candidate (display only; saved serial unchanged): SLUS-12345",
        )

    def test_folder_candidates_are_distinct_ordered_and_display_only(self):
        path = r"C:\Games\SLUS-12345\SLUS_123.45\Other (SLES-54321)\file.png"
        self.assertEqual(
            app._serial_candidates_label(path),
            "Unverified distinct folder candidates (display only; saved serial unchanged): "
            "SLUS-12345, SLES-54321",
        )

    def test_folder_candidates_do_not_replace_an_explicit_game_serial(self):
        entry = {
            "id": "assigned", "path": r"C:\Games\SLES-54321\texture.png",
            "file_name": "texture.png", "game": "Example", "game_serial": "SLUS-12345",
            "source_kind": "dump", "description": "A texture", "tags": [], "folder": "",
            "alpha_behavior": "Unknown / not tested", "alpha_notes": "", "sha256": "",
        }
        self.window._selected_entry = Mock(return_value=entry)

        self.window.on_select()

        self.window.detail_vars["game_serial"].set.assert_called_once_with("SLUS-12345")
        self.window.reference_vars["serial_candidates"].set.assert_called_once_with(
            "Unverified folder candidate (display only; saved serial unchanged): SLES-54321"
        )
        self.assertEqual(entry["game_serial"], "SLUS-12345")

    def test_conflicting_titles_are_display_only_and_use_saved_serial(self):
        entry = {
            "id": "assigned", "path": "/SLUS-20312/texture.png",
            "file_name": "texture.png", "game": "Custom", "game_serial": "SLES-53357",
            "source_kind": "dump", "description": "", "tags": [], "folder": "",
            "alpha_behavior": "Unknown / not tested", "alpha_notes": "", "sha256": "",
        }
        self.window._selected_entry = Mock(return_value=entry)
        with patch("app.conflicting_database_titles", return_value=("First", "Second")) as lookup:
            self.window.on_select()
        lookup.assert_called_once_with("SLES-53357")
        self.window.reference_vars["title_conflicts"].set.assert_called_once_with(
            "Unverified: First | Second"
        )
        self.assertEqual((entry["game"], entry["game_serial"]), ("Custom", "SLES-53357"))
        self.window.catalog.mark_dirty.assert_not_called()

    def test_clear_details_resets_reference_identifiers(self):
        self.window.detail_vars = {"game": Mock(), "game_serial": Mock()}
        self.window.reference_vars = {
            name: Mock()
            for name in ("filename", "texture_stem", "sha256", "source_kind", "serial_candidates",
                         "title_conflicts")
        }

        self.window.clear_details()

        for variable in self.window.reference_vars.values():
            variable.set.assert_called_once_with("")
        self.window.folder_picker.set.assert_called_once_with("")
        self.window.detail_vars["game_serial"].set.assert_called_once_with("")
        self.assertIsNone(self.window._detail_id)

    def test_deselection_clears_all_details(self):
        self.window._detail_id = "previous"
        self.window._selected_entry = Mock(return_value=None)
        self.window.on_select()
        self.assertIsNone(self.window._detail_id)
        for variable in self.window.reference_vars.values():
            variable.set.assert_called_once_with("")
        self.window.folder_picker.set.assert_called_once_with("")
        self.window.on_select()
        self.window.folder_picker.set.assert_called_once_with("")

    def test_select_tolerates_older_records_without_serial_or_source_kind(self):
        entry = {
            "id": "legacy", "path": "old.png", "file_name": "old.png", "game": "Old game",
            "description": "", "tags": [], "folder": "", "alpha_behavior": "",
            "alpha_notes": "", "sha256": "",
        }
        self.window._selected_entry = Mock(return_value=entry)

        self.window.on_select()

        self.window.detail_vars["game_serial"].set.assert_called_once_with("")
        self.window.reference_vars["source_kind"].set.assert_called_once_with("Unknown")

    def test_right_click_copies_local_selection_or_whole_field(self):
        self.window.root = Mock()
        self.window.copy_menu = Mock()
        field = Mock()
        field.get.return_value = "00501-987"
        field.index.side_effect = [0, 5]
        event = SimpleNamespace(widget=field, x_root=0, y_root=0)
        with patch.object(app, "ttk", SimpleNamespace(Label=str)), patch.object(
            app, "tk", SimpleNamespace(Text=list)
        ):
            for selected, expected in ((True, "00501"), (False, "00501-987")):
                field.selection_present.return_value = selected
                self.window._widget_context_menu(event)
                self.window.copy_menu.add_command.call_args_list[0].kwargs["command"]()
                self.window.root.clipboard_append.assert_called_with(expected)
                self.window.copy_menu.reset_mock()

    def test_copy_menu_and_control_click_bindings(self):
        widget = Mock()

        self.window._bind_copy_menu(widget, editable=True)

        sequences = [call.args[0] for call in widget.bind.call_args_list]
        self.assertIn("<Button-3>", sequences)
        self.assertIn("<Button-2>", sequences)
        self.assertIn("<Control-1>", sequences)

    def test_treeview_copy_menu_copies_cell_row_and_multiple_selected_rows(self):
        class Treeview:
            def __init__(tree):
                tree.rows = {
                    "first": {"text": "", "values": ("Game A", "first.png")},
                    "second": {"text": "", "values": ("Game B", "second.png")},
                }
                tree.selected = ("first", "second")

            def identify_row(tree, _y):
                return "second"

            def identify_column(tree, _x):
                return "#2"

            def selection(tree):
                return tree.selected

            def selection_set(tree, row):
                tree.selected = (row,)

            def focus(tree, _row):
                pass

            def set(tree, row, column):
                return tree.rows[row]["values"][int(column[1:]) - 1]

            def item(tree, row, option):
                return tree.rows[row][option]

            def cget(tree, option):
                return {"show": "headings"}[option]

        self.window.root = Mock()
        self.window.copy_menu = Mock()
        self.window.copy_menu.index.return_value = 2
        tree = Treeview()
        event = SimpleNamespace(widget=tree, x=10, y=20, x_root=10, y_root=20)
        with patch.object(app, "ttk", SimpleNamespace(Treeview=Treeview)):
            self.assertEqual(self.window._widget_context_menu(event), "break")

        commands = {
            call.kwargs["label"]: call.kwargs["command"]
            for call in self.window.copy_menu.add_command.call_args_list
        }
        commands["Copy cell"]()
        self.window.root.clipboard_append.assert_called_with("second.png")
        commands["Copy row"]()
        self.window.root.clipboard_append.assert_called_with("Game B\tsecond.png")
        commands["Copy selected rows"]()
        self.window.root.clipboard_append.assert_called_with(
            "Game A\tfirst.png\nGame B\tsecond.png"
        )

    def test_treeview_copy_shortcut_and_context_bindings(self):
        class Treeview:
            def __init__(tree):
                tree.bindings = []

            def bind(tree, sequence, callback, add=None):
                tree.bindings.append((sequence, callback, add))

        tree = Treeview()
        self.window.root = Mock()
        self.window.copy_menu = Mock()
        with patch.object(app, "ttk", SimpleNamespace(Treeview=Treeview)):
            self.window._bind_copy_menu(tree)

        sequences = [sequence for sequence, _callback, _add in tree.bindings]
        self.assertIn("<Button-3>", sequences)
        self.assertIn("<Button-2>", sequences)
        self.assertIn("<Control-1>", sequences)
        shortcut = next(
            callback for sequence, callback, _add in tree.bindings
            if sequence == "<Control-c>"
        )
        selected_tree = Mock()
        selected_tree.selection.return_value = ("row",)
        with patch.object(self.window, "_treeview_selection_text", return_value="copied"):
            self.assertEqual(shortcut(SimpleNamespace(widget=selected_tree)), "break")
        self.window.root.clipboard_append.assert_called_once_with("copied")

    def test_main_table_copy_shortcut_copies_the_full_selection(self):
        self.window.root = Mock()
        self.window.table = Mock()
        self.window.table.item.side_effect = [
            ("Game A", "first.png"),
            ("Game B", "second.png"),
        ]
        self.window._current_main_selection = Mock(return_value=["first", "second"])
        self.window._encyclopedia_inspector_active = False

        self.assertEqual(self.window._copy_selected_table_row(None), "break")

        self.window.root.clipboard_append.assert_called_once_with(
            "Game A\tfirst.png\nGame B\tsecond.png"
        )

    def test_right_click_copies_current_label_textvariable(self):
        self.window.root = Mock()
        self.window.copy_menu = Mock()

        class Label:
            def cget(self, option):
                return {"textvariable": "status", "text": ""}[option]

            def getvar(self, name):
                self.variable_read = name
                return "42 textures · Unsaved changes"

        label = Label()
        event = SimpleNamespace(widget=label, x_root=0, y_root=0)
        with patch.object(app, "ttk", SimpleNamespace(Label=Label)), patch.object(
            app, "tk", SimpleNamespace(Text=list)
        ):
            self.window._widget_context_menu(event)
            self.window.copy_menu.add_command.call_args_list[0].kwargs["command"]()

        self.assertEqual(label.variable_read, "status")
        self.window.root.clipboard_append.assert_called_once_with("42 textures · Unsaved changes")

    def test_right_click_copies_static_label_text(self):
        self.window.root = Mock()
        self.window.copy_menu = Mock()

        class Label:
            def cget(self, option):
                return {"textvariable": "", "text": "/textures/example.png"}[option]

        event = SimpleNamespace(widget=Label(), x_root=0, y_root=0)
        with patch.object(app, "ttk", SimpleNamespace(Label=Label)), patch.object(
            app, "tk", SimpleNamespace(Text=list)
        ):
            self.window._widget_context_menu(event)
            self.window.copy_menu.add_command.call_args_list[0].kwargs["command"]()

        self.window.root.clipboard_append.assert_called_once_with("/textures/example.png")

    def test_tooltip_is_clamped_to_screen_and_tracked_for_theme_updates(self):
        widget = Mock()
        widget.winfo_exists.return_value = True
        widget.winfo_rootx.return_value = 790
        widget.winfo_rooty.return_value = 590
        widget.winfo_height.return_value = 20
        widget.winfo_screenwidth.return_value = 800
        widget.winfo_screenheight.return_value = 600

        class Tip:
            def __init__(tip, *args, **kwargs):
                pass
            def wm_overrideredirect(tip, *_args):
                pass
            def update_idletasks(tip):
                pass
            def winfo_reqwidth(tip):
                return 200
            def winfo_reqheight(tip):
                return 30
            def wm_geometry(tip, value):
                tip.geometry = value

        class Label:
            def __init__(label, *args, **kwargs):
                label.options = kwargs
            def pack(label, **_kwargs):
                pass
            def configure(label, **kwargs):
                label.options.update(kwargs)

        self.window.dark_mode = Mock()
        self.window.dark_mode.get.return_value = True
        self.window._tooltip_windows = set()
        with patch.object(app, "tk", SimpleNamespace(
            Toplevel=Tip, Label=Label, TclError=Exception
        )):
            self.window._show_tooltip(widget, "Helpful text")

        tip = next(iter(self.window._tooltip_windows))
        self.assertEqual(tip.geometry, "+600+570")
        self.assertEqual(tip._tooltip_label.options["background"], "#30343b")


class ComparisonWindowTests(unittest.TestCase):
    def setUp(self):
        self.window = object.__new__(TextureDatabaseApp)
        self.window.root = Mock()
        self.window.root.winfo_children.return_value = []
        self.window.style = Mock()
        self.window.detail_canvas = Mock()
        self.window.alpha_notes_text = Mock()
        self.window.copy_menu = Mock()
        self.window.dark_mode = Mock()
        self.window.dark_mode.get.return_value = False
        self.window._comparison_texts = set()
        self.texts = []
        self.windows = []
        self.buttons = []

        class Text:
            def __init__(text, master, **kwargs):
                text.options = kwargs
                text.window = self.windows[-1]
                text.configure = Mock()
                text.bind = Mock()
                text.grid = Mock()
                text.yview = Mock()
                text.xview = Mock()
                text.tag_add = Mock()
                text.selection = ""
                self.texts.append(text)

            def insert(text, index, value):
                text.content = value

            def get(text, first, last):
                return text.selection if first == "sel.first" else text.content

            def tag_ranges(text, tag):
                return (1, 2) if text.selection else ()

            def winfo_toplevel(text):
                return text.window

        self.Text = Text

        def make_window(*args, **kwargs):
            window = Mock()
            self.windows.append(window)
            return window

        def make_button(*args, **kwargs):
            button = Mock()
            button.command = kwargs["command"]
            self.buttons.append(button)
            return button

        self.tk_patch = patch.object(app, "tk", SimpleNamespace(Text=Text, Toplevel=make_window))
        self.ttk_patch = patch.object(app, "ttk", SimpleNamespace(
            Frame=Mock(), Scrollbar=Mock(), Button=make_button, Label=type("Label", (), {}),
        ))
        self.tk_patch.start()
        self.ttk_patch.start()
        self.addCleanup(self.tk_patch.stop)
        self.addCleanup(self.ttk_patch.stop)

    @staticmethod
    def result(size=8):
        return {
            "new_count": size, "shared_count": size, "different_count": size,
            "new_textures": [{"game": "Game", "file_name": f"new-{i}.png"}
                             for i in range(size)],
            "differences": [{"game": "Game", "file_name": f"diff-{i}.png",
                             "fields": ["tags", "alpha notes"]} for i in range(size)],
        }

    @staticmethod
    def binding(widget, sequence):
        return next(call.args[1] for call in widget.bind.call_args_list
                    if call.args[0] == sequence)

    def test_complete_read_only_report_selection_and_copy(self):
        self.window._show_database_comparison(self.result(1000))
        text = self.texts[0]
        self.assertIn("Textures only in the selected database: 1000", text.content)
        self.assertIn("Matching textures: 1000", text.content)
        self.assertIn("Matching textures with metadata differences: 1000", text.content)
        self.assertIn("New textures:\n  Game: new-0.png", text.content)
        self.assertIn("Game: new-999.png", text.content)
        self.assertIn("Game: diff-999.png — tags, alpha notes", text.content)
        text.configure.assert_any_call(state="disabled")
        self.assertEqual(text.options["wrap"], "none")
        self.buttons[0].command()
        self.window.root.clipboard_append.assert_called_with(text.content)
        self.assertEqual(self.binding(text, "<Control-a>")(None), "break")
        text.tag_add.assert_called_with("sel", "1.0", "end-1c")
        text.selection = "selected text"
        self.binding(text, "<Button-3>")(SimpleNamespace(widget=text, x_root=0, y_root=0))
        self.window.copy_menu.add_command.call_args_list[0].kwargs["command"]()
        self.window.root.clipboard_append.assert_called_with("selected text")

    def test_empty_sections_and_independent_window_lifecycle_and_themes(self):
        self.window.dark_mode.get.return_value = True
        self.window._show_database_comparison(self.result(0))
        self.window._show_database_comparison(self.result(1))
        first, second = self.texts
        self.assertIn("New textures:\n  (None)", first.content)
        self.assertIn("Metadata differences:\n  (None)", first.content)
        first.configure.assert_any_call(
            background="#30363f", foreground="#e7e9ec", insertbackground="#e7e9ec",
            selectbackground="#3d5874", selectforeground="#e7e9ec",
        )
        self.binding(first, "<Destroy>")(SimpleNamespace(widget=first))
        self.assertEqual(self.window._comparison_texts, {second})
        first.configure.reset_mock()
        self.window.dark_mode.get.return_value = False
        self.window._apply_theme()
        first.configure.assert_not_called()
        second.configure.assert_any_call(
            background="#ffffff", foreground="#1c2430", insertbackground="#1c2430",
            selectbackground="#dce9fa", selectforeground="#1c2430",
        )
        self.binding(second, "<Destroy>")(SimpleNamespace(widget=second))
        self.assertFalse(self.window._comparison_texts)
        self.window._apply_theme()

    def test_failed_comparison_construction_destroys_window(self):
        with patch.object(self.window, "_populate_database_comparison",
                          side_effect=RuntimeError("failed")):
            with self.assertRaisesRegex(RuntimeError, "failed"):
                self.window._show_database_comparison(self.result())
        self.windows[0].destroy.assert_called_once()
        self.assertFalse(self.window._comparison_texts)

    def test_both_actual_names_serial_and_other_differences_can_be_copied(self):
        current = app.TextureCatalog([{
            "game": "Current\nGame", "game_serial": "SLUS-12345",
            "path": "a.png", "sha256": "shared", "description": "old",
        }])
        selected = app.TextureCatalog([{
            "game": "Selected\r\nSpelling", "game_serial": "SLUS-12345",
            "path": "b.png", "sha256": "shared", "description": "new",
        }])
        self.window._show_database_comparison(current.compare(selected))
        report = self.texts[0].content
        self.assertIn("description, game name", report)
        self.assertIn("    Game serial: SLUS-12345", report)
        self.assertIn("    Current database game name: Current\n      Game", report)
        self.assertIn("    Selected database game name: Selected\n      Spelling", report)
        self.buttons[0].command()
        self.window.root.clipboard_append.assert_called_with(report)

    def test_legacy_name_difference_and_missing_serial_are_safe(self):
        result = self.result(2)
        result["differences"][0]["fields"] = ["game name", "tags"]
        result["differences"][1].update(
            fields=["game name", "alpha notes"], current_game="Old", incoming_game="New")
        self.window._show_database_comparison(result)
        report = self.texts[0].content
        self.assertIn("Game: diff-0.png — game name, tags", report)
        self.assertIn("Game: diff-1.png — game name, alpha notes", report)
        self.assertIn("Current database game name: Old", report)
        self.assertIn("Selected database game name: New", report)
        self.assertNotIn("Game serial:", report)
        self.assertNotIn("None", report)

    def test_comparison_displays_copyable_unambiguous_values(self):
        current = app.TextureCatalog([{
            "game": "Game", "path": "a.png", "sha256": "same",
            "description": 'line one\n\n  "line two"\r\n',
            "tags": [], "width": 0, "alpha": False, "alpha_notes": "",
        }])
        selected = app.TextureCatalog([{
            "game": "Game", "path": "b.png", "sha256": "same",
            "description": "other\u2028next\x85end\u2029done", "tags": ["a,b", "c"], "width": None,
            "alpha": None, "alpha_notes": "note\nnext",
        }])
        self.window._show_database_comparison(current.compare(selected))
        report = self.texts[0].content
        for expected in (
            '    description:\n      Current: "line one\\n\\n  \\"line two\\""\n'
            '      Selected: "other\\u2028next\\u0085end\\u2029done"',
            '    tags:\n      Current: []\n      Selected: ["a,b", "c"]',
            '    width:\n      Current: 0\n      Selected: null',
            '    alpha channel:\n      Current: false\n      Selected: null',
            '    alpha notes:\n      Current: ""\n      Selected: "note\\nnext"',
        ):
            self.assertIn(expected, report)
        self.buttons[0].command()
        self.window.root.clipboard_append.assert_called_with(report)

    def test_compare_cancel_error_and_success(self):
        self.window.catalog = Mock()
        with patch.object(app, "filedialog", create=True) as dialog, \
             patch.object(app, "messagebox", create=True) as messages, \
             patch.object(app.TextureCatalog, "load") as load:
            dialog.askopenfilename.return_value = ""
            self.window.compare_database()
            load.assert_not_called()
            dialog.askopenfilename.return_value = "other.json"
            load.side_effect = ValueError("invalid")
            self.window.compare_database()
            messages.showerror.assert_called_once_with("Could not compare database", "invalid")
            self.assertFalse(self.texts)
            load.side_effect = None
            self.window.catalog.compare.return_value = self.result(1)
            self.window.compare_database()
            self.window.catalog.compare.assert_called_once_with(load.return_value)
            self.assertEqual(len(self.texts), 1)


if __name__ == "__main__":
    unittest.main()

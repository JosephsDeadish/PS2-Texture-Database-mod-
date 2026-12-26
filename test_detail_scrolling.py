import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
from app import TextureDatabaseApp


class Widget:
    def __init__(self, *children):
        self.children = children
        self.bindings = {}

    def bind(self, sequence, callback, add=None):
        if add == "+":
            self.bindings.setdefault(sequence, []).append(callback)
        else:
            self.bindings[sequence] = [callback]

    def winfo_children(self):
        return self.children

    def emit(self, sequence, event):
        for callback in self.bindings.get(sequence, ()):
            if callback(event) == "break":
                return "break"


class Text(Widget):
    pass


class DetailScrollingTests(unittest.TestCase):
    def setUp(self):
        self.window = object.__new__(TextureDatabaseApp)
        self.window.root = Mock()
        self.window.detail_canvas = Mock()
        self.window.root.tk.call.return_value = "win32"

    def wheel(self, delta=0, num="??"):
        return self.window._scroll_detail_canvas(SimpleNamespace(delta=delta, num=num))

    def test_windows_delta_and_high_resolution_accumulation(self):
        self.assertEqual(self.wheel(120), "break")
        self.wheel(-240)
        self.window.detail_canvas.yview_scroll.assert_any_call(-1, "units")
        self.window.detail_canvas.yview_scroll.assert_called_with(2, "units")
        self.window.detail_canvas.yview_scroll.reset_mock()
        for _ in range(119):
            self.wheel(1)
        self.window.detail_canvas.yview_scroll.assert_not_called()
        self.wheel(1)
        self.window.detail_canvas.yview_scroll.assert_called_once_with(-1, "units")

    def test_opposite_partial_deltas_cancel(self):
        self.wheel(60)
        self.wheel(-60)
        self.window.detail_canvas.yview_scroll.assert_not_called()
        self.wheel(-120)
        self.window.detail_canvas.yview_scroll.assert_called_once_with(1, "units")

    def test_macos_small_deltas_and_linux_buttons(self):
        self.window.root.tk.call.return_value = "aqua"
        self.wheel(1)
        self.wheel(-3)
        self.wheel(num=4)
        self.wheel(num=5)
        self.assertEqual(
            self.window.detail_canvas.yview_scroll.call_args_list,
            [unittest.mock.call(-1, "units"), unittest.mock.call(3, "units"),
             unittest.mock.call(-1, "units"), unittest.mock.call(1, "units")],
        )

    def test_bindings_are_local_idempotent_and_leave_text_and_context_menu_alone(self):
        context_menu = Mock()
        entry = Widget()
        label = Widget()
        label.bind("<Button-2>", context_menu)
        notes = Text()
        outside_table = Widget()
        frame = Widget(entry, label, notes)
        canvas = Widget(frame)
        existing = Mock()
        entry.bind("<MouseWheel>", existing)
        event = SimpleNamespace(delta=-120, num="??")

        with patch.object(app, "tk", SimpleNamespace(Text=Text)):
            self.window._bind_detail_scrolling(canvas)
            self.window._bind_detail_scrolling(canvas)

        for widget in (canvas, frame, entry, label):
            self.window.detail_canvas.yview_scroll.reset_mock()
            self.assertEqual(widget.emit("<MouseWheel>", event), "break")
            self.window.detail_canvas.yview_scroll.assert_called_once_with(1, "units")
            self.assertEqual(len(widget.bindings["<Button-4>"]), 1)
            self.assertEqual(len(widget.bindings["<Button-5>"]), 1)
        existing.assert_called_once_with(event)
        self.assertEqual(notes.bindings, {})
        self.assertEqual(outside_table.bindings, {})
        label.emit("<Button-2>", event)
        context_menu.assert_called_once_with(event)
        self.window.root.bind_all.assert_not_called()


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class DetailScrollingTkTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(self.root.destroy)
        self.root.geometry("1000x400")
        self.window = TextureDatabaseApp(self.root)
        self.window.view_mode = "table"
        self.window._gallery_entity_view = False
        self.window.gallery_button.configure(text="Gallery view")
        self.window.refresh()
        self.root.update()

    def test_undo_detail_edit_and_remove_preserves_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "texture.png"
            path.write_bytes(b"texture")
            window = self.window
            window.catalog = app.TextureCatalog([{
                "game": "Game", "path": str(path), "description": "Original",
                "tags": ["old"], "folder": "Existing",
            }])
            original = copy.deepcopy(window.catalog.textures)
            window.refresh()
            row = window.table.get_children()[0]
            window.table.selection_set(row)
            self.root.update()
            window.detail_vars["description"].set("Changed")
            window.detail_vars["tags"].set("new")
            window.detail_vars["folder"].set("New folder")
            self.assertTrue(window.save_details())
            self.root.update()
            with patch.object(app.messagebox, "askyesno", return_value=True):
                window.remove_texture()
            self.assertEqual(window.catalog.textures, [])
            window.undo_catalog_change()
            self.assertEqual(window.catalog.textures[0]["description"], "Changed")
            window.undo_catalog_change()
            self.assertEqual(window.catalog.textures, original)
            self.assertEqual(window.catalog.folders, ["Existing"])
            self.assertTrue(window.catalog.is_dirty)
            self.assertTrue(path.exists())

    def test_undo_refuses_to_discard_later_untracked_changes(self):
        window = self.window
        window.catalog = app.TextureCatalog([{"game": "Game", "path": "texture.png"}])
        window.refresh()
        window.table.selection_set(window.table.get_children()[0])
        self.root.update()
        window.detail_vars["description"].set("First")
        window.save_details()
        window.catalog.add({"game": "Game", "path": "later.png"})
        with patch.object(app.messagebox, "showinfo") as info:
            window.undo_catalog_change()
        info.assert_called_once()
        self.assertEqual(len(window.catalog.textures), 2)
        self.assertEqual(window.catalog.textures[0]["description"], "First")
        self.assertEqual(window._undo_history, [])

    def test_undo_respects_pending_detail_cancel(self):
        window = self.window
        window.catalog = app.TextureCatalog([{"game": "Game", "path": "texture.png"}])
        window.refresh()
        window.table.selection_set(window.table.get_children()[0])
        self.root.update()
        window.detail_vars["description"].set("Saved")
        window.save_details()
        window.detail_vars["description"].set("Draft")
        with patch.object(app.messagebox, "askyesnocancel", return_value=None):
            window.undo_catalog_change()
        self.assertEqual(window.detail_vars["description"].get(), "Draft")
        self.assertEqual(window.catalog.textures[0]["description"], "Saved")
        self.assertEqual(len(window._undo_history), 1)

    def test_saving_draft_during_undo_requires_another_undo(self):
        window = self.window
        window.catalog = app.TextureCatalog([{"game": "Game", "path": "texture.png"}])
        window.refresh()
        window.table.selection_set(window.table.get_children()[0])
        self.root.update()
        window.detail_vars["description"].set("First")
        window.save_details()
        window.detail_vars["description"].set("Second")
        with patch.object(app.messagebox, "askyesnocancel", return_value=True):
            window.undo_catalog_change()
        self.assertEqual(window.catalog.textures[0]["description"], "Second")
        self.assertEqual(len(window._undo_history), 2)
        window.undo_catalog_change()
        self.assertEqual(window.catalog.textures[0]["description"], "First")

    def test_undo_history_is_bounded_and_noops_are_not_recorded(self):
        window = self.window
        window.catalog = app.TextureCatalog([{"game": "Game", "path": "texture.png"}])
        window.refresh()
        window.table.selection_set(window.table.get_children()[0])
        self.root.update()
        window.save_details()
        self.assertEqual(window._undo_history, [])
        for value in range(6):
            window.detail_vars["description"].set(str(value))
            window.save_details()
        self.assertEqual(len(window._undo_history), 5)
        for _ in range(5):
            window.undo_catalog_change()
        self.assertEqual(window.catalog.textures[0]["description"], "0")

    def test_undo_after_save_marks_restored_catalog_dirty(self):
        window = self.window
        window.catalog = app.TextureCatalog([{"game": "Game", "path": "texture.png"}])
        window.refresh()
        window.table.selection_set(window.table.get_children()[0])
        self.root.update()
        window.detail_vars["description"].set("Changed")
        window.save_details()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "database.json"
            window.catalog.save(path)
            window._saved_catalog_snapshot = window._catalog_snapshot()
            self.assertFalse(window.catalog.is_dirty)
            window.undo_catalog_change()
            self.assertTrue(window.catalog.is_dirty)
            self.assertEqual(window.catalog.textures[0]["description"], "")
            self.assertEqual(app.TextureCatalog.load(path).textures[0]["description"], "Changed")

    def test_undo_back_to_saved_catalog_clears_dirty_indicator(self):
        window = self.window
        window.catalog = app.TextureCatalog([{"game": "Game", "path": "texture.png"}])
        window._saved_catalog_snapshot = window._catalog_snapshot()
        window.refresh()
        window.table.selection_set(window.table.get_children()[0])
        self.root.update()
        window.detail_vars["description"].set("First")
        window.save_details()
        window._saved_catalog_snapshot = window._catalog_snapshot()
        window.detail_vars["description"].set("Second")
        window.save_details()
        self.assertTrue(window.catalog.is_dirty)
        window.undo_catalog_change()
        self.assertFalse(window.catalog.is_dirty)
        self.assertEqual(window.catalog.textures[0]["description"], "First")

    def test_opening_another_catalog_clears_undo_history(self):
        window = self.window
        window.catalog = app.TextureCatalog([{"game": "Game", "path": "texture.png"}])
        window.refresh()
        window.table.selection_set(window.table.get_children()[0])
        self.root.update()
        window.detail_vars["description"].set("Changed")
        window.save_details()
        with tempfile.TemporaryDirectory() as temporary:
            replacement = Path(temporary) / "new.json"
            app.TextureCatalog([{"game": "New", "path": "other.png"}]).save(replacement)
            with (patch.object(app.filedialog, "askopenfilename", return_value=str(replacement)),
                  patch.object(app.messagebox, "askyesnocancel", return_value=False),
                  patch.object(app.messagebox, "showinfo"),
                  patch.object(app.messagebox, "showerror") as showerror):
                window.open_database()
            showerror.assert_not_called()
            self.assertEqual(
                window.sqlite_catalog.search(query="New", limit=1)[0]["game"], "New"
            )
            self.assertEqual(window.catalog.textures, [])
            self.assertEqual(window._undo_history, [])
            self.assertEqual(window._sqlite_undo_history, [])

    def test_opening_legacy_catalog_migrates_to_sqlite_and_retains_backup(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "legacy.json"
            original_catalog = app.TextureCatalog([{
                "game": "Game", "game_serial": "SLUS-12345", "path": "texture.png",
                "pcsx2_identifier": "preserved-target", "description": "Original",
            }])
            original_catalog.save(source)
            original_bytes = source.read_bytes()
            with (patch.object(app.filedialog, "askopenfilename", return_value=str(source)),
                  patch.object(app.messagebox, "showinfo"),
                  patch.object(app.messagebox, "showerror") as showerror):
                self.window.open_database()
            showerror.assert_not_called()
            self.assertEqual(
                self.window.database_path, source.with_suffix(".ps2tdb").resolve(),
            )
            self.assertTrue(source.exists())
            self.assertEqual(source.read_bytes(), original_bytes)
            self.assertEqual(source.with_suffix(".json.bak").read_bytes(), original_bytes)
            self.assertEqual(
                self.window.sqlite_catalog.search(limit=1)[0]["pcsx2_identifier"],
                "preserved-target",
            )

    def test_undo_serial_assignment_restores_deduplicated_records(self):
        window = self.window
        window.catalog = app.TextureCatalog([
            {"game": "Game", "path": "one.png", "sha256": "same", "tags": ["first"]},
            {"game": "Other", "game_serial": "SLUS-12345", "path": "two.png",
             "sha256": "same", "tags": ["second"]},
        ])
        original = copy.deepcopy(window.catalog.textures)
        window.refresh()
        window.game_filter.set("Game")
        with (patch.object(app.simpledialog, "askstring", return_value="SLUS-12345"),
              patch.object(app.messagebox, "askyesno", return_value=True)):
            window.assign_game_serial()
        self.assertEqual(len(window.catalog.textures), 1)
        window.undo_catalog_change()
        self.assertEqual(window.catalog.textures, original)
        self.assertEqual(len(window.catalog._index), 2)

    def test_undo_merge_restores_original_records_and_folders(self):
        window = self.window
        window.catalog = app.TextureCatalog([
            {"game": "Game", "path": "one.png", "sha256": "same", "tags": ["old"]}
        ], ["Existing"])
        original = copy.deepcopy(window.catalog.textures)
        imported = app.TextureCatalog([
            {"game": "Game", "path": "copy.png", "sha256": "same", "tags": ["new"]},
            {"game": "Game", "path": "new.png", "sha256": "different", "folder": "New"},
        ])
        window.refresh()
        with (patch.object(app.filedialog, "askopenfilename", return_value="import.json"),
              patch.object(app.TextureCatalog, "load", return_value=imported),
              patch.object(app.messagebox, "askyesnocancel", return_value=True),
              patch.object(app.messagebox, "showinfo")):
            window.merge_database()
        self.assertEqual(len(window.catalog.textures), 2)
        window.undo_catalog_change()
        self.assertEqual(window.catalog.textures, original)
        self.assertEqual(window.catalog.folders, ["Existing"])
        self.assertTrue(window.catalog.is_dirty)

    def test_undo_folder_assignment_and_relink(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "located.png"
            path.write_bytes(b"texture data")
            window = self.window
            window.catalog = app.TextureCatalog([{
                "game": "Game", "path": "/missing/original.png", "file_name": "original.png",
                "folder": "",
            }])
            original = copy.deepcopy(window.catalog.textures)
            window.refresh()
            row = window.table.get_children()[0]
            window.table.selection_set(row)
            self.root.update()
            window.folder_picker.set("World")
            window.assign_selected_folder()
            self.assertEqual(window.catalog.textures[0]["folder"], "World")
            window.undo_catalog_change()
            self.assertEqual(window.catalog.textures, original)
            self.assertEqual(window.catalog.folders, [])

            window.table.selection_set(row)
            self.root.update()
            with patch.object(app.filedialog, "askopenfilename", return_value=str(path)):
                window.relink_file()
            self.assertEqual(window.catalog.textures[0]["path"], str(path.resolve()))
            window.undo_catalog_change()
            self.assertEqual(window.catalog.textures, original)

    def test_folder_assignment_respects_unsaved_detail_draft(self):
        window = self.window
        window.catalog = app.TextureCatalog([{
            "game": "Game", "path": "texture.png", "description": "Original",
        }])
        window.refresh()
        row = window.table.get_children()[0]
        window.table.selection_set(row)
        self.root.update()
        window.detail_vars["description"].set("Draft")
        window.folder_picker.set("World")
        with patch.object(app.messagebox, "askyesnocancel", return_value=None):
            window.assign_selected_folder()
        self.assertEqual(window.catalog.textures[0]["folder"], "")
        self.assertEqual(window.detail_vars["description"].get(), "Draft")
        self.assertEqual(window.folder_picker.get(), "World")
        self.assertEqual(window._undo_history, [])

    def test_undo_added_file_and_created_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "texture.png"
            path.write_bytes(b"texture data")
            window = self.window
            window.catalog = app.TextureCatalog()
            window.refresh()
            with (patch.object(app.filedialog, "askopenfilename", return_value=str(path)),
                  patch.object(app.simpledialog, "askstring", return_value="Game")):
                window.add_file()
            self.assertEqual(len(window.catalog.textures), 1)
            window.undo_catalog_change()
            self.assertEqual(window.catalog.textures, [])
            with (patch.object(app.simpledialog, "askstring", return_value="World"),
                  patch.object(app.messagebox, "showinfo")):
                window.create_folder()
            self.assertEqual(window.catalog.folders, ["World"])
            window.undo_catalog_change()
            self.assertEqual(window.catalog.folders, [])

    def test_undo_serial_game_rename(self):
        window = self.window
        window.catalog = app.TextureCatalog([
            {"game": "Old title", "game_serial": "SLUS-12345", "path": "one.png"},
            {"game": "Old title", "game_serial": "SLUS-12345", "path": "two.png"},
        ])
        original = copy.deepcopy(window.catalog.textures)
        window.refresh()
        window.game_filter.set(window.catalog.game_options()[0])
        with (patch.object(app.simpledialog, "askstring", return_value="New title"),
              patch.object(app.messagebox, "askyesno", return_value=True)):
            window.rename_serial_group()
        self.assertEqual({row["game"] for row in window.catalog.textures}, {"New title"})
        window.undo_catalog_change()
        self.assertEqual(window.catalog.textures, original)

    def test_details_scroll_without_intercepting_table_notes_or_right_click(self):
        window = self.window
        canvas = window.detail_canvas
        window._toggle_advanced_details()
        reference = window._advanced_details_frame
        entry = next(child for child in reference.winfo_children()
                     if isinstance(child, app.ttk.Entry))

        canvas.yview_moveto(0)
        self.root.update()
        entry.event_generate("<MouseWheel>", delta=-120)
        self.root.update()
        self.assertGreater(canvas.yview()[0], 0)
        canvas.yview_moveto(0)
        canvas.event_generate("<Button-5>")
        self.root.update()
        self.assertGreater(canvas.yview()[0], 0)

        before = canvas.yview()
        window.alpha_notes_text.insert("1.0", "\n".join(str(i) for i in range(100)))
        window.alpha_notes_text.yview_moveto(0)
        window.table.event_generate("<MouseWheel>", delta=-120)
        window.alpha_notes_text.event_generate("<MouseWheel>", delta=-120)
        self.root.update()
        self.assertEqual(canvas.yview(), before)
        self.assertGreater(window.alpha_notes_text.yview()[0], 0)
        self.assertFalse(window.alpha_notes_text.bind("<MouseWheel>"))
        self.assertNotIn("_scroll_detail_canvas", window.path_label.bind("<Button-2>"))
        self.assertTrue(window.path_label.bind("<Button-2>"))

    def test_title_conflicts_are_copyable_without_changing_the_record(self):
        window = self.window
        window.catalog = app.TextureCatalog([
            {"game": "Custom", "game_serial": "SLES-53357", "path": "texture.png"}
        ])
        window.refresh()
        row = window.table.get_children()[0]
        window.table.selection_set(row)
        window.on_select()
        self.root.update()
        field = window.reference_vars["title_conflicts"].get()
        self.assertIn("21 Card Games", field)
        self.assertIn("Colosseum - Road to Freedom", field)
        window._toggle_advanced_details()
        reference = window._advanced_details_frame
        value = next(child for child in reference.winfo_children()
                     if isinstance(child, app.ttk.Entry)
                     and str(child.cget("textvariable")) == str(window.reference_vars["title_conflicts"]))
        button = next(child for child in reference.grid_slaves(row=int(value.grid_info()["row"]), column=2)
                      if isinstance(child, app.ttk.Button))
        button.invoke()
        self.assertEqual(self.root.clipboard_get(), field)
        self.assertEqual(window.catalog.textures[0]["game"], "Custom")
        self.assertFalse(window.catalog.is_dirty)

    def test_removing_selected_texture_clears_copyable_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "texture.png"
            path.write_bytes(b"texture")
            window = self.window
            window.catalog = app.TextureCatalog([
                {"game": "Game", "game_serial": "SLES-53357", "path": str(path),
                 "folder": "World", "sha256": "abc"}
            ])
            window.refresh()
            row = window.table.get_children()[0]
            window.table.selection_set(row)
            window.on_select()
            self.root.update()
            self.assertEqual(window.folder_picker.get(), "World")
            self.assertTrue(window.reference_vars["title_conflicts"].get())
            with patch.object(app.messagebox, "askyesno", return_value=False):
                window.remove_texture()
            self.assertEqual(window.reference_vars["filename"].get(), "texture.png")
            with patch.object(app.messagebox, "askyesno", return_value=True):
                window.remove_texture()
            self.root.update()
            self.assertFalse(window.catalog.textures)
            self.assertTrue(path.exists())
            self.assertEqual(window.folder_picker.get(), "")
            self.assertTrue(all(not variable.get() for variable in window.reference_vars.values()))
            self.assertTrue(all(not variable.get() for variable in window.detail_vars.values()))
            self.assertIsNone(window._detail_id)

    def test_deselection_clears_details_and_reselection_restores_them(self):
        window = self.window
        window.catalog = app.TextureCatalog([
            {"game": "Game", "game_serial": "SLUS-20312",
             "path": "texture.png", "folder": "World"}
        ])
        window.refresh()
        row = window.table.get_children()[0]
        window.table.selection_set(row)
        self.root.update()
        self.assertEqual(window.reference_vars["filename"].get(), "texture.png")
        window.table.selection_remove(row)
        self.root.update()
        self.assertEqual(window.reference_vars["filename"].get(), "")
        self.assertEqual(window.folder_picker.get(), "")
        window.table.selection_set(row)
        self.root.update()
        self.assertEqual(window.reference_vars["filename"].get(), "texture.png")
        self.assertEqual(window.folder_picker.get(), "World")
        self.assertFalse(window.catalog.is_dirty)

    def test_selection_change_prompts_save_discard_or_cancel(self):
        window = self.window
        window.catalog = app.TextureCatalog([
            {"game": "Game", "path": "one.png", "description": "Original"},
            {"game": "Game", "path": "two.png", "description": "Second"},
        ])
        window.refresh()
        first, second = window.table.get_children()
        window.table.selection_set(first)
        self.root.update()
        window.detail_vars["description"].set("Edited")

        with patch.object(app.messagebox, "askyesnocancel", return_value=None) as prompt:
            window.table.selection_set(second)
            window.on_select()
        prompt.assert_called_once()
        self.assertEqual(window.table.selection(), (first,))
        self.assertEqual(window.detail_vars["description"].get(), "Edited")
        self.assertEqual(window.catalog.textures[0]["description"], "Original")

        with patch.object(app.messagebox, "askyesnocancel", return_value=False):
            window.table.selection_set(second)
            window.on_select()
        self.assertEqual(window.table.selection(), (second,))
        self.assertEqual(window.catalog.textures[0]["description"], "Original")
        self.assertEqual(window.detail_vars["description"].get(), "Second")

        window.table.selection_set(first)
        window.on_select()
        window.detail_vars["description"].set("Saved edit")
        with patch.object(app.messagebox, "askyesnocancel", return_value=True):
            window.table.selection_set(second)
            window.on_select()
        self.assertEqual(window.catalog.textures[0]["description"], "Saved edit")
        self.assertEqual(window.detail_vars["description"].get(), "Second")
        self.assertTrue(window.catalog.is_dirty)

    def test_cancelled_filter_change_restores_view_and_keeps_detail_draft(self):
        window = self.window
        window.catalog = app.TextureCatalog([
            {"game": "Game", "path": "one.png", "description": "Original"},
            {"game": "Other", "path": "two.png", "description": "Second"},
        ])
        window.refresh()
        first = next(row for row in window.table.get_children()
                     if window.catalog._index and
                     window.table.item(row, "values")[1] == "one.png")
        window.table.selection_set(first)
        self.root.update()
        window.detail_vars["description"].set("Unsaved")
        window.game_filter.set("Other")
        with patch.object(app.messagebox, "askyesnocancel", return_value=None):
            window.reset_page()
        self.assertEqual(window.game_filter.get(), "All games")
        self.assertEqual(window.table.selection(), (first,))
        self.assertEqual(window.detail_vars["description"].get(), "Unsaved")
        self.assertEqual(window.catalog.textures[0]["description"], "Original")


if __name__ == "__main__":
    unittest.main()

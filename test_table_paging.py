import unittest
from copy import deepcopy
from unittest.mock import Mock, patch

import app
from app import TextureCatalog, TextureDatabaseApp


class TablePagingShortcutTests(unittest.TestCase):
    def test_handlers_delegate_and_stop_event_propagation(self):
        window = object.__new__(TextureDatabaseApp)
        window.previous_page = Mock()
        window.next_page = Mock()

        self.assertEqual(window._previous_page_shortcut(None), "break")
        self.assertEqual(window._next_page_shortcut(None), "break")
        window.previous_page.assert_called_once_with()
        window.next_page.assert_called_once_with()

    def test_copy_selected_row_and_empty_selection(self):
        window = object.__new__(TextureDatabaseApp)
        window.table = Mock()
        window.root = Mock()
        window.table.selection.return_value = ()
        self.assertEqual(window._copy_selected_table_row(None), "break")
        window.table.item.assert_not_called()
        window.root.clipboard_clear.assert_not_called()
        window.table.selection.return_value = ("row-1",)
        window.table.item.return_value = ("Game", "texture.png", 256)
        self.assertEqual(window._copy_selected_table_row(None), "break")
        window.table.item.assert_called_once_with("row-1", "values")
        window.root.clipboard_clear.assert_called_once_with()
        window.root.clipboard_append.assert_called_once_with("Game\ttexture.png\t256")


class ClearFiltersTests(unittest.TestCase):
    def test_clear_suppresses_search_trace_and_refreshes_once_with_final_values(self):
        window = object.__new__(TextureDatabaseApp)
        window._suppress_search_refresh = False
        window.current_page = 4
        window.game_filter = Mock()
        window.folder_filter = Mock()
        window.dimension_filter = Mock()
        window.missing_serial_only = Mock()
        window.search_var = Mock()
        window.search_var.set.side_effect = lambda _value: window._search_changed()
        window.refresh = Mock()

        window.clear_filters()

        window.game_filter.set.assert_called_once_with("All games")
        window.folder_filter.set.assert_called_once_with("All folders")
        window.dimension_filter.set.assert_called_once_with(app.DIMENSION_FILTERS[0])
        window.missing_serial_only.set.assert_called_once_with(False)
        window.search_var.set.assert_called_once_with("")
        self.assertEqual(window.current_page, 1)
        window.refresh.assert_called_once_with()
        self.assertFalse(window._suppress_search_refresh)
        window._search_changed()
        self.assertEqual(window.refresh.call_count, 2)


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class TablePagingShortcutTkTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(self.root.destroy)
        self.window = TextureDatabaseApp(self.root)
        self.window.catalog = TextureCatalog([
            {"game": "Game", "path": f"texture{i}.png"} for i in range(3)
        ])
        self.window.page_size = 1
        self.window.refresh()
        self.root.update()
        self.window.view_mode = "table"
        self.window.refresh()
        self.root.update()

    def send_key(self, widget, sequence):
        widget.focus_force()
        self.root.update()
        self.assertIs(self.root.focus_get(), widget)
        widget.event_generate(sequence)
        self.root.update()

    def test_table_shortcuts_navigate_clamp_and_keep_focus(self):
        window = self.window
        propagated = Mock()
        window.table.bind("<Alt-Left>", propagated, add="+")
        window.table.bind("<Alt-Right>", propagated, add="+")
        window.table.selection_set(window.table.get_children()[0])
        self.root.update()

        for key, page in (("<Alt-Left>", 1), ("<Alt-Right>", 2),
                          ("<Alt-Right>", 3), ("<Alt-Right>", 3),
                          ("<Alt-Left>", 2), ("<Alt-Left>", 1)):
            with self.subTest(key=key, page=page):
                self.send_key(window.table, key)
                self.assertEqual(window.current_page, page)
                self.assertIs(self.root.focus_get(), window.table)
                self.assertIn(f"Page {page} of 3", window.page_status.get())
        propagated.assert_not_called()
        self.assertEqual(str(window.previous_page_button["state"]), "disabled")

    def test_copy_shortcut_copies_selected_row_and_preserves_focus(self):
        window = self.window
        row = window.table.get_children()[0]
        window.table.selection_set(row)
        expected = "\t".join(map(str, window.table.item(row, "values")))
        propagated = Mock()
        window.table.bind("<Control-c>", propagated, add="+")
        self.send_key(window.table, "<Control-c>")
        self.assertEqual(self.root.clipboard_get(), expected)
        self.assertIs(self.root.focus_get(), window.table)
        self.assertTrue(window.table.bind("<Command-c>"))
        propagated.assert_not_called()
        window.table.selection_remove(row)
        self.send_key(window.table, "<Control-c>")
        self.assertEqual(self.root.clipboard_get(), expected)

    def test_text_fields_do_not_trigger_paging(self):
        window = self.window

        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        widgets = list(descendants(self.root))
        search = next(widget for widget in widgets
                      if isinstance(widget, app.ttk.Entry)
                      and str(widget.cget("textvariable")) == str(window.search_var))
        detail_entry = next(widget for widget in descendants(window.detail_canvas)
                            if isinstance(widget, app.ttk.Entry)
                            and str(widget.cget("state")) != "readonly")
        window.detail_tabs.select(window.detail_edit_tab)
        self.root.update()
        window.next_page()
        for widget in (search, detail_entry, window.alpha_notes_text):
            if widget is window.alpha_notes_text:
                window.detail_tabs.select(window.detail_advanced_tab)
                self.root.update()
            seen = Mock()
            widget.bind("<Alt-Left>", seen, add="+")
            widget.bind("<Alt-Right>", seen, add="+")
            for key in ("<Alt-Left>", "<Alt-Right>"):
                with self.subTest(widget=widget, key=key):
                    self.send_key(widget, key)
                    self.assertEqual(window.current_page, 2)
                    self.assertIs(self.root.focus_get(), widget)
            self.assertEqual(seen.call_count, 2)

    def test_empty_results_stay_on_first_page(self):
        self.window.catalog = TextureCatalog()
        self.window.refresh()
        self.assertIn("Catalog is empty", self.window.status.get())
        for key in ("<Alt-Left>", "<Alt-Right>"):
            self.send_key(self.window.table, key)
            self.assertEqual(self.window.current_page, 1)
            self.assertEqual(self.window.page_status.get(), "Page 1 of 1 · Showing 0 of 0")


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class ClearFiltersTkTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(self.root.destroy)
        self.window = TextureDatabaseApp(self.root)
        self.window.catalog = TextureCatalog([
            {"game": "Game A", "path": f"{name}_match.png", "folder": "UI",
             "width": 64, "height": 64}
            for name in ("z", "y", "a")
        ] + [{"game": "Game B", "path": "x_other.png", "width": 128, "height": 64}],
            ["Empty"])
        self.window.view_mode = "table"
        self.window._gallery_entity_view = False
        self.window.gallery_button.configure(text="Gallery view")
        self.window.page_size = 2
        self.window.page_size_picker.set("2")
        self.window.sort_column = "file"
        self.window.sort_descending = True
        self.window.refresh()
        self.window.game_filter.set("Game A")
        self.window.folder_filter.set("UI")
        self.window.dimension_filter.set("Square")
        self.window.missing_serial_button.invoke()
        self.window.search_var.set("match")
        self.root.update()

    def select_row(self, texture_id):
        self.window.table.selection_set(texture_id)
        self.window.table.event_generate("<<TreeviewSelect>>")
        self.root.update()

    def test_button_clears_all_filters_in_one_refresh_and_resets_page(self):
        window = self.window
        window.next_page()
        selected = window.table.get_children()[0]
        self.select_row(selected)
        self.assertEqual(window._detail_id, selected)
        original_textures = deepcopy(window.catalog.textures)
        original_folders = window.catalog.folders[:]
        original_dirty = window.catalog.is_dirty
        observed = []
        refresh = window.refresh

        def capture_refresh():
            observed.append((window.search_var.get(), window.game_filter.get(),
                             window.folder_filter.get(), window.dimension_filter.get(),
                             window.missing_serial_only.get(), window.current_page))
            refresh()

        with patch.object(window, "refresh", side_effect=capture_refresh):
            window.clear_filters_button.invoke()
            self.root.update()

        self.assertEqual(observed, [("", "All games", "All folders", "All dimensions", False, 1)])
        self.assertEqual(window.page_status.get(), "Page 1 of 2 · Showing 2 of 4")
        self.assertEqual(window.table.selection(), ())
        self.assertIsNone(window._detail_id)
        self.assertEqual(window.catalog.textures, original_textures)
        self.assertEqual(window.catalog.folders, original_folders)
        self.assertEqual(window.catalog.is_dirty, original_dirty)
        self.assertEqual((window.sort_column, window.sort_descending, window.page_size), ("file", True, 2))
        self.assertEqual([window.table.item(row, "values")[1] for row in window.table.get_children()],
                         ["z_match.png", "y_match.png"])

    def test_selection_and_unsaved_details_survive_when_still_on_first_page(self):
        window = self.window
        selected = window.table.get_children()[0]
        self.select_row(selected)
        window.detail_vars["description"].set("unsaved edit")
        with patch.object(app.messagebox, "askyesnocancel", return_value=None) as prompt:
            window.clear_filters_button.invoke()
        self.root.update()
        prompt.assert_called_once()
        self.assertEqual(window.table.selection(), (selected,))
        self.assertEqual(window._detail_id, selected)
        self.assertEqual(window.detail_vars["description"].get(), "unsaved edit")
        self.assertEqual(window.game_filter.get(), "Game A")
        self.assertEqual(window.page_status.get(), "Page 1 of 2 · Showing 2 of 3")
        with patch.object(app.messagebox, "askyesnocancel", return_value=False):
            window.clear_filters_button.invoke()
        self.root.update()
        self.assertEqual(window.game_filter.get(), "All games")
        self.assertEqual(window.table.selection(), (selected,))
        self.assertEqual(window._detail_id, selected)
        self.assertEqual(window.detail_vars["description"].get(), "")

    def test_empty_and_already_clear_filters_refresh_once(self):
        window = self.window
        window.catalog = TextureCatalog()
        window.refresh()
        self.assertIn("Catalog is empty", window.status.get())
        with patch.object(window, "refresh", wraps=window.refresh) as refresh:
            window.clear_filters_button.invoke()
            window.clear_filters_button.invoke()
            self.root.update()
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual(window.page_status.get(), "Page 1 of 1 · Showing 0 of 0")
        self.assertEqual((window.search_var.get(), window.game_filter.get(),
                          window.folder_filter.get(), window.dimension_filter.get()),
                         ("", "All games", "All folders", "All dimensions"))

    def test_nonempty_catalog_with_zero_matches_suggests_clearing_filters(self):
        window = self.window
        window.search_var.set("no such texture")
        self.root.update()
        status = window.status.get()
        self.assertIn("No matches", status)
        self.assertIn("Clear filters", status)


if __name__ == "__main__":
    unittest.main()

import unittest
from unittest.mock import Mock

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
        window.next_page()
        for widget in (search, detail_entry, window.alpha_notes_text):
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
        for key in ("<Alt-Left>", "<Alt-Right>"):
            self.send_key(self.window.table, key)
            self.assertEqual(self.window.current_page, 1)
            self.assertEqual(self.window.page_status.get(), "Page 1 of 1 · Showing 0 of 0")


if __name__ == "__main__":
    unittest.main()

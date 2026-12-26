import unittest
from copy import deepcopy
from unittest.mock import MagicMock, Mock, patch

import app
from app import TextureCatalog, TextureDatabaseApp


def catalog_fixture():
    return TextureCatalog([
        {"game": "Game", "game_serial": "", "path": "SLUS-12345/match.png",
         "folder": "UI", "width": 64, "height": 64},
        {"game": "Game", "game_serial": "SLUS-12345", "path": "match-serial.png",
         "folder": "UI", "width": 64, "height": 64},
        {"game": "Other", "game_serial": "", "path": "match-other.png",
         "folder": "UI", "width": 64, "height": 64},
        {"game": "Game", "game_serial": "", "path": "other.png",
         "width": 64, "height": 32},
        {"game": "Game", "game_serial": "", "path": "match-portrait.png",
         "folder": "UI", "width": 32, "height": 64},
    ])


class MissingSerialCatalogTests(unittest.TestCase):
    def test_filter_is_opt_in_combines_and_does_not_change_records(self):
        catalog = catalog_fixture()
        original = deepcopy(catalog.textures)
        original_dirty = catalog.is_dirty
        names = lambda rows: [entry["file_name"] for entry in rows]
        self.assertEqual(len(catalog.search()), 5)
        self.assertEqual(len(catalog.search("", "All games", "All folders", "All dimensions")), 5)
        self.assertEqual(names(catalog.search(missing_serial_only=True)),
                         ["match.png", "match-other.png", "other.png", "match-portrait.png"])
        self.assertEqual(names(catalog.search("match", "Game", "UI", "Square", True)),
                         ["match.png"])
        self.assertEqual(catalog.search(game="Game (SLUS-12345)", missing_serial_only=True), [])
        self.assertEqual(names(catalog.search(folder=app.UNFILED_LABEL, dimensions="Landscape",
                                              missing_serial_only=True)), ["other.png"])
        self.assertEqual(names(catalog.search(missing_serial_only=False)), names(catalog.search()))
        self.assertEqual(catalog.textures, original)
        self.assertEqual(catalog.is_dirty, original_dirty)

    def test_empty_catalog(self):
        self.assertEqual(TextureCatalog().search(missing_serial_only=True), [])


class MissingSerialHeadlessUiTests(unittest.TestCase):
    def test_refresh_passes_filter_to_catalog(self):
        window = object.__new__(TextureDatabaseApp)
        window.catalog = catalog_fixture()
        window.table = Mock()
        window.table.selection.return_value = ()
        window.table.get_children.return_value = ()
        window.game_filter = MagicMock()
        window.game_filter.get.return_value = "All games"
        window.folder_filter = MagicMock()
        window.folder_filter.get.return_value = "All folders"
        window.dimension_filter = Mock()
        window.dimension_filter.get.return_value = "All dimensions"
        window.missing_serial_only = Mock()
        window.missing_serial_only.get.return_value = True
        window.search_var = Mock()
        window.search_var.get.return_value = ""
        window.folder_picker = MagicMock()
        window.sort_column, window.sort_descending = "game", False
        window.page_size, window.current_page = 100, 1
        window.status, window.page_status = Mock(), Mock()
        window.column_labels = {}
        window.previous_page_button, window.next_page_button = Mock(), Mock()
        window.root, window.database_path = Mock(), None
        with patch.object(window.catalog, "search", wraps=window.catalog.search) as search:
            window.refresh()
        search.assert_called_once_with("", "All games", "All folders", "All dimensions",
                                       missing_serial_only=True)
        self.assertEqual(window.table.insert.call_count, 4)
        window.page_status.set.assert_called_once_with("Page 1 of 1 · Showing 4 of 4")


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class MissingSerialLiveTkTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(self.root.destroy)
        self.window = TextureDatabaseApp(self.root)
        self.window.catalog = catalog_fixture()
        self.window.page_size = 1
        self.window.sort_column = "file"
        self.window.refresh()
        self.root.update()

    def test_toggle_resets_page_and_refreshes_selection_and_details(self):
        window = self.window
        original = deepcopy(window.catalog.textures)
        window.next_page()
        self.assertEqual(window.current_page, 2)
        selected = window.table.get_children()[0]
        window.table.selection_set(selected)
        self.root.update()
        self.assertEqual(window._detail_id, selected)
        window.missing_serial_button.invoke()
        self.root.update()
        self.assertTrue(window.missing_serial_only.get())
        self.assertEqual(window.current_page, 1)
        self.assertEqual(window.page_status.get(), "Page 1 of 4 · Showing 1 of 4")
        self.assertEqual(window.table.selection(), ())
        self.assertIsNone(window._detail_id)
        retained = window.table.get_children()[0]
        window.table.selection_set(retained)
        self.root.update()
        window.detail_vars["description"].set("unsaved edit")
        with patch.object(app.messagebox, "askyesnocancel", return_value=None) as prompt:
            window.missing_serial_button.invoke()
        self.root.update()
        prompt.assert_called_once()
        self.assertEqual(window.table.selection(), (retained,))
        self.assertEqual(window._detail_id, retained)
        self.assertEqual(window.detail_vars["description"].get(), "unsaved edit")
        self.assertTrue(window.missing_serial_only.get())
        self.assertEqual(window.page_status.get(), "Page 1 of 4 · Showing 1 of 4")
        with patch.object(app.messagebox, "askyesnocancel", return_value=False):
            window.missing_serial_button.invoke()
        self.root.update()
        self.assertFalse(window.missing_serial_only.get())
        self.assertEqual(window.table.selection(), (retained,))
        self.assertEqual(window._detail_id, retained)
        self.assertEqual(window.detail_vars["description"].get(), "")
        self.assertEqual(window.catalog.textures, original)


if __name__ == "__main__":
    unittest.main()

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
from app import TextureDatabaseApp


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
            name: Mock() for name in ("filename", "texture_stem", "sha256", "source_kind")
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

    def test_clear_details_resets_reference_identifiers(self):
        self.window.detail_vars = {"game": Mock(), "game_serial": Mock()}
        self.window.reference_vars = {
            name: Mock() for name in ("filename", "texture_stem", "sha256", "source_kind")
        }

        self.window.clear_details()

        for variable in self.window.reference_vars.values():
            variable.set.assert_called_once_with("")
        self.window.detail_vars["game_serial"].set.assert_called_once_with("")
        self.assertIsNone(self.window._detail_id)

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


if __name__ == "__main__":
    unittest.main()

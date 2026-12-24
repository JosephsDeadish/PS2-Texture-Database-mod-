import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
            "show_gallery_metadata": True,
            "view_mode": "gallery",
            "thumbnail_size": 224,
            "window_geometry": "1440x900+0+30",
            "sidebar_width": 220,
            "inspector_width": 410,
            "entity_results_visible": False,
            "entity_results_width": 300,
            "inspector_tab": "Versions",
            "recent_games": [{"id": "game-1", "title": "Game", "serial": "SLUS-00000"}],
        }

        app._write_workspace_preferences(preferences)

        self.assertEqual(app._read_workspace_preferences(), preferences)
        self.assertEqual(json.loads(self.path.read_text())["version"], 1)
        self.assertFalse(any(path.suffix == ".tmp" for path in self.path.parent.iterdir()))

    def test_workspace_preferences_validate_external_values(self):
        self.path.write_text(json.dumps({
            "version": 1,
            "sidebar_visible": "false",
            "view_mode": "unrecognized",
            "thumbnail_size": True,
            "window_geometry": "1x999999999+999999+999999",
            "sidebar_width": 1000,
            "recent_games": [
                {"id": "valid", "title": "Title", "serial": ""},
                {"id": "\u0000", "title": "bad", "serial": ""},
            ],
        }))

        self.assertEqual(
            app._read_workspace_preferences(),
            {"recent_games": [{"id": "valid", "title": "Title", "serial": ""}]},
        )

    def test_missing_or_unsupported_workspace_preferences_use_defaults(self):
        self.assertEqual(app._read_workspace_preferences(), {})
        self.path.write_text('{"version": 2, "sidebar_visible": false}')
        self.assertEqual(app._read_workspace_preferences(), {})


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

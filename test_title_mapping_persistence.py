import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
from app import TextureCatalog, TextureDatabaseApp


class TitleMappingPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "config" / "title-mapping.json"
        self.path_patch = patch("app._title_mapping_config_path", return_value=self.path)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)

    def new_window(self):
        with (patch.object(TextureDatabaseApp, "_build_ui"),
              patch.object(TextureDatabaseApp, "refresh"),
              patch.object(app, "tk", SimpleNamespace(PhotoImage=Mock(), TclError=Exception))):
            window = TextureDatabaseApp(Mock())

        def cleanup_window():
            window._stop_thumbnail_workers()
            window.sqlite_catalog.close()
            window._sqlite_working_directory.cleanup()

        self.addCleanup(cleanup_window)
        return window

    def load_csv(self, window, text):
        csv_path = Path(self.directory.name) / "mapping.csv"
        csv_path.write_text(text, encoding="utf-8")
        with patch.object(app, "filedialog") as dialog:
            dialog.askopenfilename.return_value = str(csv_path)
            window.load_serial_title_mapping()

    @patch("app.messagebox")
    def test_explicit_snapshot_across_instances_and_session_replacement(self, messages):
        first = self.new_window()
        first.catalog = TextureCatalog([{"game": "Existing", "path": "old"}])
        before = copy.deepcopy(first.catalog.textures)
        self.load_csv(first, "serial,title\nslus_123.45,First\n")
        self.assertFalse(self.path.exists())
        self.assertEqual(self.new_window()._user_title_mapping, {})

        first.remember_title_mapping()
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")),
                         {"version": 1, "titles": {"SLUS-12345": "First"}})
        self.load_csv(first, "serial,title\nSLES-54321,Second\n")
        self.assertEqual(self.new_window()._user_title_mapping, {"SLUS-12345": "First"})
        first.remember_title_mapping()
        self.assertEqual(self.new_window()._user_title_mapping, {"SLES-54321": "Second"})
        self.assertEqual(first.catalog.textures, before)
        self.assertFalse(first.catalog.is_dirty)

    @patch("app.messagebox")
    def test_forget_preserves_session_and_can_save_empty_mapping(self, messages):
        window = self.new_window()
        window._user_title_mapping = {"SLUS-12345": "Game"}
        window.remember_title_mapping()
        window.forget_title_mapping()
        self.assertEqual(window._user_title_mapping, {"SLUS-12345": "Game"})
        self.assertEqual(self.new_window()._user_title_mapping, {})
        window.forget_title_mapping()
        window._user_title_mapping = {}
        window.remember_title_mapping()
        self.assertTrue(self.path.exists())
        self.assertEqual(self.new_window()._user_title_mapping, {})
        messages.showerror.assert_not_called()

    def test_corrupt_and_unreadable_config_are_ignored(self):
        self.path.parent.mkdir(parents=True)
        for content in (
            b"not json", b"\xff", b"[]", b'{"version":true,"titles":{}}',
            b'{"version":2,"titles":{}}', b'{"version":1,"titles":[]}',
            b'{"version":1,"titles":{"bad":"Game"}}',
            b'{"version":1,"titles":{"SLUS-12345":""}}',
            b'{"version":1,"titles":{"SLUS-12345":3}}',
            b'{"version":1,"titles":{"SLUS-12345":"A","SLUS-12345":"B"}}',
        ):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                self.assertEqual(self.new_window()._user_title_mapping, {})
        with patch.object(Path, "open", side_effect=PermissionError("denied")):
            self.assertEqual(self.new_window()._user_title_mapping, {})

    @patch("app.messagebox")
    def test_write_failures_preserve_saved_and_session_mappings(self, messages):
        window = self.new_window()
        window._user_title_mapping = {"SLUS-12345": "Original"}
        window.remember_title_mapping()
        old_data = self.path.read_bytes()
        window._user_title_mapping = {"SLES-54321": "Replacement"}
        for target in ("app.os.fsync", "app.os.replace"):
            with self.subTest(target=target), patch(target, side_effect=OSError("failure")):
                window.remember_title_mapping()
                self.assertEqual(self.path.read_bytes(), old_data)
                self.assertEqual(window._user_title_mapping, {"SLES-54321": "Replacement"})
                self.assertEqual(self.new_window()._user_title_mapping, {"SLUS-12345": "Original"})
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(messages.showerror.call_count, 2)

    @patch("app.messagebox")
    def test_forget_failure_keeps_saved_and_session_mappings(self, messages):
        window = self.new_window()
        window._user_title_mapping = {"SLUS-12345": "Game"}
        window.remember_title_mapping()
        with patch.object(Path, "unlink", side_effect=PermissionError("denied")):
            window.forget_title_mapping()
        self.assertEqual(self.new_window()._user_title_mapping, {"SLUS-12345": "Game"})
        self.assertEqual(window._user_title_mapping, {"SLUS-12345": "Game"})
        messages.showerror.assert_called_once()


class ConfigLocationTests(unittest.TestCase):
    def test_platform_locations_and_relative_environment_fallback(self):
        home = Path.cwd() / "home"
        local = Path.cwd() / "local"
        with patch.object(Path, "home", return_value=home):
            with patch.object(app.sys, "platform", "linux"):
                with patch.dict(app.os.environ, {"XDG_CONFIG_HOME": str(local)}):
                    self.assertEqual(app._title_mapping_config_path(),
                                     local / "PS2-Texture-Database/title-mapping.json")
                with patch.dict(app.os.environ, {"XDG_CONFIG_HOME": "relative"}):
                    self.assertEqual(app._title_mapping_config_path(),
                                     home / ".config/PS2-Texture-Database/title-mapping.json")
            with patch.object(app.sys, "platform", "darwin"):
                self.assertEqual(app._title_mapping_config_path(),
                                 home / "Library/Application Support/PS2-Texture-Database/title-mapping.json")
            with patch.object(app.sys, "platform", "win32"):
                with patch.dict(app.os.environ, {"LOCALAPPDATA": str(local)}):
                    self.assertEqual(app._title_mapping_config_path(),
                                     local / "PS2-Texture-Database/title-mapping.json")
                with patch.dict(app.os.environ, {"LOCALAPPDATA": "relative"}):
                    self.assertEqual(app._title_mapping_config_path(),
                                     home / "AppData/Local/PS2-Texture-Database/title-mapping.json")

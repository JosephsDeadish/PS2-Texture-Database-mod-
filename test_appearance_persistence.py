import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app
from app import TextureDatabaseApp


class AppearancePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "config" / "appearance.json"
        self.path_patch = patch("app._appearance_config_path", return_value=self.path)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)

    def test_round_trip_and_default(self):
        self.assertFalse(app._read_dark_mode())
        app._save_dark_mode(True)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")),
                         {"version": 1, "dark_mode": True})
        self.assertTrue(app._read_dark_mode())
        app._save_dark_mode(False)
        self.assertFalse(app._read_dark_mode())

    def test_invalid_or_unreadable_config_defaults_to_light(self):
        self.path.parent.mkdir(parents=True)
        for content in (
            b"not json", b"\xff", b"[]", b'{"version":true,"dark_mode":true}',
            b'{"version":2,"dark_mode":true}', b'{"version":1,"dark_mode":1}',
            b'{"version":1,"dark_mode":"true"}', b'{"version":1}',
        ):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                self.assertFalse(app._read_dark_mode())
        with patch.object(Path, "open", side_effect=PermissionError("denied")):
            self.assertFalse(app._read_dark_mode())

    def test_write_failures_preserve_previous_preference(self):
        app._save_dark_mode(True)
        for target in ("app.os.fsync", "app.os.replace"):
            with self.subTest(target=target), patch(target, side_effect=OSError("failure")):
                with self.assertRaises(OSError):
                    app._save_dark_mode(False)
                self.assertTrue(app._read_dark_mode())
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_toggle_keeps_session_theme_on_save_failure(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window.root = Mock()
        window.dark_mode = Mock()
        window.dark_mode.get.side_effect = (False, True)
        window._apply_theme = Mock()
        for error in (OSError("denied"), RuntimeError("no home")):
            with self.subTest(error=error):
                window.dark_mode.reset_mock()
                window.dark_mode.get.side_effect = (False, True)
                window._apply_theme.reset_mock()
                with patch("app._save_dark_mode", side_effect=error) as save, \
                        patch("app.messagebox") as messages:
                    window.toggle_theme()
                window.dark_mode.set.assert_called_once_with(True)
                window._apply_theme.assert_called_once()
                save.assert_called_once_with(True)
                self.assertIn("this session", messages.showwarning.call_args.args[1])

    def test_real_ui_restores_theme_across_instances(self):
        if app.tk is None:
            self.skipTest("Tk unavailable")
        try:
            root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(root.destroy)
        root.withdraw()
        first = TextureDatabaseApp(root)
        self.assertFalse(first.dark_mode.get())
        first.toggle_theme()
        self.assertTrue(app._read_dark_mode())
        root2 = app.tk.Toplevel(root)
        self.addCleanup(root2.destroy)
        root2.withdraw()
        second = TextureDatabaseApp(root2)
        self.assertTrue(second.dark_mode.get())
        self.assertEqual(second.theme_button.cget("text"), "☀ Light mode")
        second.toggle_theme()
        self.assertFalse(app._read_dark_mode())

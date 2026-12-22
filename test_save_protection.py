import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app
from app import TextureCatalog, TextureDatabaseApp


class AtomicSaveTests(unittest.TestCase):
    def test_failed_write_or_replace_preserves_original_and_dirty_state(self):
        for suffix in (".json", ".csv", ".txt"):
            for operation in ("app.os.fsync", "app.os.replace"):
                with self.subTest(suffix=suffix, operation=operation), tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / ("catalog" + suffix)
                    path.write_bytes(b"previous")
                    catalog = TextureCatalog()
                    catalog.add({"game": "Game", "path": "texture.png"})
                    with patch(operation, side_effect=OSError("disk error")):
                        with self.assertRaises(OSError):
                            catalog.save(path)
                    self.assertEqual(path.read_bytes(), b"previous")
                    self.assertTrue(catalog.is_dirty)
                    self.assertEqual(list(path.parent.iterdir()), [path])
                    catalog.save(path)
                    self.assertFalse(catalog.is_dirty)
                    self.assertEqual(TextureCatalog.load(path).textures[0]["game"], "Game")

    def test_serialization_failure_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "catalog.json"
            path.write_bytes(b"previous")
            catalog = TextureCatalog()
            catalog.add({"game": "Game", "path": "texture.png"})
            with patch("app.json.dump", side_effect=ValueError("invalid")):
                with self.assertRaises(ValueError):
                    catalog.save(path)
            self.assertEqual(path.read_bytes(), b"previous")
            self.assertTrue(catalog.is_dirty)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_symlink_destination_updates_target_without_replacing_link(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "target.json"
            target.write_bytes(b"previous")
            link = Path(temp) / "link.json"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            catalog = TextureCatalog([{"game": "Game", "path": "texture.png"}])
            catalog.save(link)
            self.assertTrue(link.is_symlink())
            self.assertEqual(TextureCatalog.load(target).textures[0]["game"], "Game")


class ProtectedDestinationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.texture = root / "texture.png"
        self.texture.write_bytes(b"texture")
        self.database = root / "database.json"
        self.database.write_bytes(b"database")
        self.window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        self.window.root = Mock()
        self.window.catalog = TextureCatalog()
        self.window.catalog.add({"game": "Game", "path": str(self.texture)})
        self.window.database_path = self.database
        self.window.game_filter = Mock()
        self.window.game_filter.get.return_value = "Game"
        self.window.refresh = Mock()

    def test_aliases_are_protected_for_exports_and_backups(self):
        root = self.database.parent
        aliases = [self.database, self.texture]
        for original in (self.database, self.texture):
            alias = root / (original.name + ".link")
            try:
                os.link(original, alias)
                aliases.append(alias)
            except OSError:
                pass
        with patch.object(app, "filedialog") as dialogs, patch.object(app, "messagebox") as messages:
            for destination in aliases:
                for action in (self.window.export_game_database, self.window.save_backup,
                               self.window.export_report):
                    with self.subTest(destination=destination, action=action.__name__):
                        dialogs.asksaveasfilename.return_value = str(destination)
                        action()
                        self.assertEqual(self.database.read_bytes(), b"database")
                        self.assertEqual(self.texture.read_bytes(), b"texture")
            self.assertEqual(messages.showerror.call_count, len(aliases) * 3)
            messages.showinfo.assert_not_called()
        self.assertTrue(self.window.catalog.is_dirty)

    def test_database_save_rejects_texture_and_preserves_state(self):
        self.window.database_path = self.texture
        with patch.object(app, "messagebox") as messages:
            self.assertFalse(self.window.save_database())
            messages.showerror.assert_called_once()
        self.assertEqual(self.texture.read_bytes(), b"texture")
        self.assertTrue(self.window.catalog.is_dirty)

    def test_backup_is_separate_and_keeps_catalog_dirty(self):
        backup = self.database.parent / "backup.json"
        with patch.object(app, "filedialog") as dialogs, patch.object(app, "messagebox") as messages:
            dialogs.asksaveasfilename.return_value = str(backup)
            self.window.save_backup()
            messages.showinfo.assert_called_once()
        self.assertEqual(TextureCatalog.load(backup).textures[0]["game"], "Game")
        self.assertEqual(self.database.read_bytes(), b"database")
        self.assertTrue(self.window.catalog.is_dirty)
        self.assertEqual(self.window.database_path, self.database)


if __name__ == "__main__":
    unittest.main()

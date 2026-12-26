import tempfile
import unittest
from pathlib import Path

from app import TextureCatalog


class CatalogOrganizationTests(unittest.TestCase):
    def test_saving_sorts_by_game_and_folder_without_reordering_the_catalog(self):
        catalog = TextureCatalog([
            {"game": "Zebra", "path": "z.png", "folder": "World"},
            {"game": "Alpha", "path": "b.png", "folder": "Objects"},
            {"game": "Alpha", "path": "a.png", "folder": "Objects"},
        ])
        original = [row["file_name"] for row in catalog.textures]
        with tempfile.TemporaryDirectory() as temporary:
            for suffix in (".json", ".csv", ".txt"):
                with self.subTest(suffix=suffix):
                    path = Path(temporary) / ("catalog" + suffix)
                    catalog.save(path)
                    loaded = TextureCatalog.load(path)
                    self.assertEqual(
                        [row["file_name"] for row in loaded.textures],
                        ["a.png", "b.png", "z.png"],
                    )
        self.assertEqual([row["file_name"] for row in catalog.textures], original)

    def test_saving_groups_name_variants_by_serial_and_then_by_folder(self):
        catalog = TextureCatalog([
            {"game": "Zebra spelling", "game_serial": "SLUS-12345",
             "path": "z.png", "folder": "World"},
            {"game": "Middle game", "path": "m.png"},
            {"game": "Alpha spelling", "game_serial": "SLUS-12345",
             "path": "a.png", "folder": "Objects"},
        ])
        original = [row["file_name"] for row in catalog.textures]
        with tempfile.TemporaryDirectory() as temporary:
            for suffix in (".json", ".csv", ".txt"):
                with self.subTest(suffix=suffix):
                    path = Path(temporary) / ("catalog" + suffix)
                    catalog.save(path)
                    loaded = TextureCatalog.load(path)
                    self.assertEqual(
                        [row["file_name"] for row in loaded.textures],
                        ["a.png", "z.png", "m.png"],
                    )
        self.assertEqual([row["file_name"] for row in catalog.textures], original)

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

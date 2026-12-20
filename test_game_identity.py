import unittest
from pathlib import PureWindowsPath
from unittest.mock import patch

import game_identity
from game_identity import (
    classify_folder,
    extract_serial,
    extract_serials,
    known_title,
    normalize_serial,
    serial_for_title,
)


class SerialTests(unittest.TestCase):
    def test_normalizes_common_spellings_and_other_prefixes(self):
        for raw, expected in (
            ("slus_203.12", "SLUS-20312"),
            ("SLES-53702", "SLES-53702"),
            ("SLPS 250 01", "SLPS-25001"),
            ("SCUS97328", "SCUS-97328"),
            ("SCES_531.33", "SCES-53133"),
            ("SCPS-15001", "SCPS-15001"),
            ("slpm-650-01", "SLPM-65001"),
            ("SCAJ-20001", "SCAJ-20001"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_serial(raw), expected)

    def test_rejects_nonserials_and_partial_matches(self):
        for value in (
            "", "SLUS", "SLUS-1234", "SLUS-123456", "SLUS-123.456",
            "FAKE-12345", "PS3-12345", "xSLUS-20312", "SLUS-20312x",
            "Game SLUS-20312",
        ):
            with self.subTest(value=value):
                self.assertIsNone(normalize_serial(value))
                if value != "Game SLUS-20312":
                    self.assertIsNone(extract_serial(value))

    def test_extracts_path_components_and_deduplicates(self):
        path = PureWindowsPath(r"C:\Games\GTA III [slus_203.12]\SLUS-20312\texture.png")
        self.assertEqual(extract_serials(path), ("SLUS-20312",))
        self.assertEqual(extract_serial(path), "SLUS-20312")
        self.assertEqual(extract_serial("/games/SCUS-97328.png"), "SCUS-97328")

    def test_distinct_serials_are_ambiguous_for_identity(self):
        path = "/SLUS-20312/other (SLES-53702)/image.png"
        self.assertEqual(extract_serials(path), ("SLUS-20312", "SLES-53702"))
        self.assertIsNone(extract_serial(path))

    def test_known_titles_do_not_guess(self):
        self.assertEqual(known_title("slus_209.46"), "Grand Theft Auto: San Andreas")
        self.assertEqual(known_title("SCUS-97328"), "God of War")
        self.assertIsNone(known_title("SLUS-99999"))
        self.assertIsNone(known_title("unknown"))

    def test_reverse_lookup_requires_an_exact_unambiguous_known_title(self):
        self.assertEqual(serial_for_title("  god of war  "), "SCUS-97328")
        self.assertIsNone(serial_for_title("God of"))
        self.assertIsNone(serial_for_title("God of War!"))
        self.assertIsNone(serial_for_title("Unknown"))
        with patch.dict(game_identity._KNOWN_TITLES, {"SCES-00000": "God of War"}):
            self.assertIsNone(serial_for_title("God of War"))


class FolderTests(unittest.TestCase):
    def test_recognizes_exact_components_case_insensitively(self):
        for path, expected in (
            (r"C:\games\SLUS-20312\dumps\World", "dump"),
            ("/games/organized/World", "dump"),
            ("/games/Texture_Dumps/World", "dump"),
            ("/games/organized dumps/World", "dump"),
            ("/games/organised dumps/World", "dump"),
            (r"C:\games\Replacements\World", "replacement"),
            ("/games/replacement-textures/World", "replacement"),
        ):
            with self.subTest(path=path):
                self.assertEqual(classify_folder(path), expected)

    def test_deepest_classification_wins(self):
        self.assertEqual(classify_folder("/dumps/game/replacements/World"), "replacement")
        self.assertEqual(classify_folder("/replacements/game/organized/World"), "dump")
        self.assertEqual(classify_folder("/organized dumps/game/replacements"), "replacement")
        self.assertEqual(classify_folder("/replacements/game/organised dumps"), "dump")

    def test_does_not_match_substrings_or_generic_texture_folders(self):
        for path in (
            "/games/Dump Truck/textures",
            "/games/not-replacements/textures",
            "/games/undumped/textures",
            "/games/SLUS-20312/textures",
            "/games/my_organized_collection",
        ):
            with self.subTest(path=path):
                self.assertIsNone(classify_folder(path))


if __name__ == "__main__":
    unittest.main()

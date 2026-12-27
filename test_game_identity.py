import unittest
import tempfile
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

import game_identity
from game_identity import (
    classify_folder,
    classify_folder_location,
    extract_serial,
    extract_serials,
    local_file_name,
    local_file_parent,
    known_title,
    normalize_serial,
    serial_for_title,
    suggest_folder_classifications,
    title_from_serial_folder,
)


class SemanticContextTests(unittest.TestCase):
    def test_multiple_folder_contexts_are_retained_without_duplicates(self):
        suggestions = game_identity.suggest_semantic_folder_categories([
            "Characters", "Sly", "Portraits", "Head", "Heads", "Hair", "Wood",
        ])
        character = next(item for item in suggestions
                         if item["category_id"] == "builtin:characters")
        self.assertEqual(character["entity_name"], "Sly")
        self.assertNotIn("role", character)
        self.assertIn("conflicting exact descendant roles: Head, Hair", character["evidence"])
        self.assertEqual(character["usage_context"], "portrait; head; hair; material: wood")
        self.assertEqual(character["confidence"], "medium")

    def test_exact_aliases_supply_category_entity_and_role_evidence(self):
        suggestions = game_identity.suggest_semantic_folder_categories(
            ["Playable_Character", "Sly", "ALBEDO-MAP", "Diffuse"],
        )
        self.assertEqual(suggestions, [{
            "category_id": "builtin:character.playable",
            "confidence": "medium",
            "evidence": "Exact folder label: Playable_Character; exact descendant role: Diffuse",
            "folder_component": "Playable_Character",
            "entity_name": "Sly",
            "entity_type": "Character",
            "role": "Diffuse",
        }])
        for label, category in (
            ("Armours", "equipment"), ("Environments", "environment"),
            ("Interfaces", "interface"), ("Animations", "animation"),
        ):
            with self.subTest(label=label):
                result = game_identity.suggest_semantic_folder_categories([label])
                self.assertEqual(result[0]["category_id"], f"builtin:{category}")
                self.assertEqual(result[0]["evidence"], f"Exact folder label: {label}")
        self.assertEqual(game_identity.suggest_semantic_folder_categories(
            ["Playable Character Models", "Albedo Mapping"]
        ), [])

    def test_role_conflicts_are_relative_to_each_category_and_custom_rules(self):
        rules = [{
            "name": "Characters", "category_id": "custom:people",
            "game_serial": "SLUS-12345", "release_id": "release-1",
        }]
        components = ["Characters", "Sly", "Head", "Rooms", "Kitchen", "Walls"]
        suggestions = game_identity.suggest_semantic_folder_categories(
            components, rules,
            game_context={"game_serial": "slus_123.45", "release_id": "release-1"},
        )
        by_category = {item["category_id"]: item for item in suggestions}
        for category in ("builtin:characters", "custom:people"):
            self.assertNotIn("role", by_category[category])
            self.assertIn("Head, Wall", by_category[category]["evidence"])
        self.assertEqual(by_category["builtin:location.rooms"]["role"], "Wall")
        wrong_release = game_identity.suggest_semantic_folder_categories(
            components, rules,
            game_context={"game_serial": "SLUS-12345", "release_id": "release-2"},
        )
        self.assertNotIn("custom:people", {item["category_id"] for item in wrong_release})

    def test_immediate_role_and_matching_aliases_are_not_entity_names(self):
        for components, role in (
            (["Characters", "Heads", "Head"], "Head"),
            (["Objects", "Alpha Masks", "alpha_mask"], "Alpha mask"),
        ):
            with self.subTest(components=components):
                suggestion = game_identity.suggest_semantic_folder_categories(components)[0]
                self.assertEqual(suggestion["role"], role)
                self.assertNotIn("entity_name", suggestion)
                self.assertIn(f"exact descendant role: {role}", suggestion["evidence"])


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
            ("sccs_400.01", "SCCS-40001"),
            ("papx 902 30", "PAPX-90230"),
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
        path = PureWindowsPath(r"C:\Games\Final Fantasy X [slus_203.12]\SLUS-20312\texture.png")
        self.assertEqual(extract_serials(path), ("SLUS-20312",))
        self.assertEqual(extract_serial(path), "SLUS-20312")
        self.assertEqual(extract_serial("/games/SCUS-97328.png"), "SCUS-97328")

    def test_extracts_serial_after_common_filename_punctuation(self):
        for path, expected in (
            ("Disk 1 - SLUS-20312.iso", "SLUS-20312"),
            ("SLUS.203.12.chd", "SLUS-20312"),
            ("[SLES_537.02]_game.bin", "SLES-53702"),
        ):
            with self.subTest(path=path):
                self.assertEqual(extract_serial(path), expected)
        self.assertIsNone(extract_serial("myslus-20312.iso"))
        self.assertIsNone(extract_serial("SLUS-20312extra.iso"))
        self.assertEqual(extract_serial(r"C:\Games\sccs_400.01\dump"), "SCCS-40001")
        self.assertEqual(extract_serial("/games/papx_902.30/dump"), "PAPX-90230")
        self.assertIsNone(extract_serial("/SCCS-40001/PAPX-90230/dump"))
        self.assertIsNone(extract_serial("xPAPX-90230"))

    def test_distinct_serials_are_ambiguous_for_identity(self):
        path = "/SLUS-20312/other (SLES-53702)/image.png"
        self.assertEqual(extract_serials(path), ("SLUS-20312", "SLES-53702"))
        self.assertIsNone(extract_serial(path))

    def test_known_titles_do_not_guess(self):
        self.assertEqual(known_title("slus_209.46"), "Grand Theft Auto: San Andreas")
        self.assertEqual(known_title("SCUS-97328"), "Gran Turismo 4")
        self.assertEqual(known_title("SCUS-97399"), "God of War")
        self.assertEqual(known_title("SLUS-20312"), "Final Fantasy X")
        self.assertEqual(known_title("SLUS-20062"), "Grand Theft Auto III")
        self.assertEqual(known_title("SLES-50358"), "Devil May Cry")
        self.assertEqual(known_title("SLES-50385"), "Metal Gear Solid 2: Sons of Liberty")
        self.assertEqual(known_title("SLES-82032"), "Metal Gear Solid 3: Snake Eater")
        self.assertEqual(known_title("SLPS-25198"), "Kingdom Hearts: Final Mix")
        self.assertEqual(known_title("SLPS-25250"), "Final Fantasy X-2")
        self.assertEqual(known_title("SLUS-20144"), "Metal Gear Solid 2: Sons of Liberty")
        self.assertEqual(known_title("SLUS-20669"), "Resident Evil: Dead Aim")
        self.assertEqual(known_title("SLUS-20777"), "Obscure")
        self.assertIsNone(known_title("SLUS-99999"))
        self.assertIsNone(known_title("unknown"))

    def test_reverse_lookup_requires_an_exact_unambiguous_known_title(self):
        self.assertIsNone(serial_for_title("  god of war  "))
        self.assertIsNone(serial_for_title("Metal Gear Solid 2: Sons of Liberty"))
        self.assertIsNone(serial_for_title("God of"))
        self.assertIsNone(serial_for_title("God of War!"))
        self.assertIsNone(serial_for_title("Unknown"))
        with patch.dict(game_identity._KNOWN_TITLES, {"SCES-00000": "God of War"}):
            self.assertIsNone(serial_for_title("God of War"))

    def test_supplied_database_and_conflicts(self):
        self.assertEqual(known_title("slus_212.58"), ".hack//G.U. Vol.1 - Rebirth")
        self.assertEqual(known_title("sccs_400.01"), "Ape Escape 2")
        self.assertEqual(known_title("papx_902.30"), "Arc the Lad - Seirei no Tasogare - Premiere Disc")
        self.assertEqual(known_title("SLES-50358"), "Devil May Cry")
        self.assertIsNone(known_title("SLES-53357"))
        self.assertEqual(set(game_identity.conflicting_database_titles("sles_533.57")),
                         {"21 Card Games", "Colosseum - Road to Freedom"})
        self.assertEqual(game_identity.conflicting_database_titles("SLUS-20312"), ())
        self.assertEqual(game_identity.conflicting_database_titles("invalid"), ())

    def test_read_serial_database_validates_and_rejects_conflicting_titles(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "database.csv"
            path.write_text(
                "\ufeffGameID;Name;Notes\n"
                "slus_123.45;Example;one\nSLUS-12345;example;two\n"
                "SLES-54321;First;\nSLES-54321;Second;\n"
                "invalid;Ignored;\nSLUS-33333;  ;\n",
                encoding="utf-8",
            )
            self.assertEqual(game_identity._read_serial_database(path), {"SLUS-12345": "Example"})
            self.assertEqual(game_identity._read_serial_database_candidates(path), {
                "SLUS-12345": ("Example",), "SLES-54321": ("First", "Second"),
            })
            with patch.object(game_identity, "_database_titles", return_value={"SLUS-12345": "Example"}):
                self.assertEqual(serial_for_title("  EXAMPLE "), "SLUS-12345")
            path.write_text("serial;title\nSLUS-12345;Example\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                game_identity._read_serial_database(path)

    def test_conflict_review_handles_unavailable_database(self):
        game_identity._database_title_conflicts.cache_clear()
        try:
            with patch.object(game_identity, "_read_serial_database_candidates", side_effect=OSError):
                self.assertEqual(game_identity.conflicting_database_titles("SLES-53357"), ())
        finally:
            game_identity._database_title_conflicts.cache_clear()

    def test_missing_database_preserves_vetted_titles(self):
        game_identity._database_titles.cache_clear()
        try:
            with patch.object(game_identity, "_read_serial_database", side_effect=OSError):
                self.assertIsNone(known_title("SLUS-21258"))
                self.assertEqual(known_title("SCUS-97328"), "Gran Turismo 4")
        finally:
            game_identity._database_titles.cache_clear()


class FolderTests(unittest.TestCase):
    def test_recognized_organized_dump_labels_report_organization(self):
        labels = (
            "Organized Texture", "Organized Textures", "Organized Texture Dump",
            "Dumped Textures Organized", "Texture Dump Organized",
            "Texture Dumps Organized",
            "Organised Texture", "Organised Textures", "Organised Texture Dump",
            "Dumped Textures Organised", "Texture Dump Organised",
            "Texture Dumps Organised",
        )
        for label in labels:
            with self.subTest(label=label):
                result = classify_folder_location(f"/games/SLUS-20312/{label}")
                self.assertEqual(result["source_kind"], "dump")
                self.assertEqual(result["dump_organization"], "organized")
                self.assertEqual(extract_serial(f"/games/SLUS-20312/{label}"), "SLUS-20312")

        result = classify_folder_location(
            "/games/SLUS-20312/Texture Dumps Organized/Unorganized"
        )
        self.assertEqual(result["dump_organization"], "conflicting evidence")
        self.assertEqual(
            extract_serial("/games/SLUS-20312/SLES-53702/Texture Dumps Organized"),
            None,
        )

    def test_folder_location_evidence_separates_dump_and_replacement_states(self):
        cases = (
            (
                "/games/SLUS-20884/Texture Dumps/Unorganized Dumps/World",
                ("dump", "unorganized", "unspecified"),
            ),
            (
                "/games/SLUS-20884/Organized Dumps/World",
                ("dump", "organized", "unspecified"),
            ),
            (
                "/games/SLUS-20884/Replacements/Backup/World",
                ("replacement", "unspecified", "backup"),
            ),
            (
                "/games/SLUS-20884/Replacements/WIP/World",
                ("replacement", "unspecified", "work in progress"),
            ),
            (
                "/games/SLUS-20884/Replacements/Active/World",
                ("replacement", "unspecified", "active"),
            ),
            (
                "/games/SLUS-20884/Replacements/Inactive/World",
                ("replacement", "unspecified", "inactive"),
            ),
            (
                "/games/SLUS-20884/Replacements/Active/Backup/World",
                ("replacement", "unspecified", "conflicting evidence"),
            ),
        )
        for path, expected in cases:
            with self.subTest(path=path):
                result = classify_folder_location(path)
                self.assertEqual(
                    (
                        result["source_kind"], result["dump_organization"],
                        result["replacement_location"],
                    ),
                    expected,
                )

    def test_unknown_folder_state_is_not_inferred_from_absence(self):
        self.assertEqual(
            classify_folder_location("/games/SLUS-20884/Textures/World"),
            {
                "source_kind": "unknown",
                "dump_organization": "unspecified",
                "replacement_location": "unspecified",
            },
        )
        self.assertEqual(
            classify_folder_location(
                "/games/SLUS-20884/custom-tree/active",
                source_kind="replacement",
            )["replacement_location"],
            "active",
        )
        self.assertEqual(
            classify_folder_location(
                "/games/SLUS-20884/replacements/backup",
                source_kind="dump",
            )["replacement_location"],
            "unspecified",
        )
        self.assertEqual(
            classify_folder_location(
                "/games/SLUS-20884/organized dumps",
                source_kind="replacement",
            )["dump_organization"],
            "unspecified",
        )

    def test_local_file_paths_split_windows_and_posix_separators(self):
        self.assertEqual(
            local_file_parent(r"C:\Games\Replacements\Active\texture.png"),
            r"C:\Games\Replacements\Active",
        )
        self.assertEqual(
            local_file_name(r"C:\Games\Replacements\Active\texture.png"),
            "texture.png",
        )
        self.assertEqual(
            classify_folder_location(
                local_file_parent(r"C:\Games\Replacements\Active\texture.png"),
                source_kind="replacement",
            )["replacement_location"],
            "active",
        )
        self.assertEqual(local_file_parent("/games/dumps/texture.png"), "/games/dumps")
        self.assertEqual(local_file_name("/games/dumps/texture.png"), "texture.png")

    def test_posix_file_paths_do_not_use_the_host_path_flavour(self):
        with patch.object(game_identity, "Path", PureWindowsPath):
            for path, parent, name in (
                ("/games/dumps/texture.png", "/games/dumps", "texture.png"),
                ("games/dumps/texture.png", "games/dumps", "texture.png"),
                ("texture.png", ".", "texture.png"),
                ("C:/games/dumps/texture.png", r"C:\games\dumps", "texture.png"),
                (r"\\server\share\dumps\texture.png", r"\\server\share\dumps", "texture.png"),
            ):
                with self.subTest(path=path):
                    self.assertEqual(local_file_parent(path), parent)
                    self.assertEqual(local_file_name(path), name)

    def test_title_from_serial_folder_preserves_user_label(self):
        for path, expected in (
            ("/games/SLUS-12345 - Example Game/dump", "Example Game"),
            (r"C:\games\Example Game [SLUS_123.45]\textures", "Example Game"),
            (PureWindowsPath(r"C:\games\SLUS-12345 - Example: Game"), "Example: Game"),
            ("/games/SLUS-20312 - Unverified Label", "Unverified Label"),
            ("/Example Game (USA) [Rev 1] [SLUS-12345]", "Example Game (USA) [Rev 1]"),
            ("/Example [SLUS-12345]/SLUS_123.45", "Example"),
            ("/Example [SLUS-12345]/example [SLUS_123.45]", "Example"),
        ):
            with self.subTest(path=path):
                self.assertEqual(title_from_serial_folder(path), expected)

    def test_title_from_serial_folder_rejects_ambiguous_or_generic_labels(self):
        for path in (
            "/games/SLUS-12345",
            "/games/[SLUS-12345]",
            "/Example Game/SLUS-12345",
            "/Example [SLUS-12345]/Other [SLES-54321]",
            "/Example [SLUS-12345]/Other [SLUS-12345]",
            "/SLUS-12345 - dump",
            "/replacement textures [SLUS-12345]",
            "/SLUS-12345 - Organized_Dumps",
            "/SLUS-12345 - organized replacement textures",
            "/SLUS-12345 (USA)",
            "/SLES-12345 (Europe)",
            "/SLUS-12345 (Japan) [Rev 1]",
            "/SLUS-12345 [USA] [Revision 1.02]",
            "/SLUS-12345 (Europe) [Rev A]",
            "/SLUS-12345 (Japan) (Disc 2)",
            "/SLUS-12345 [v1.0]",
            "/SLUS-12345 - !!!",
            "/Example Game/FAKE-12345",
        ):
            with self.subTest(path=path):
                self.assertIsNone(title_from_serial_folder(path))

    def test_title_from_serial_folder_recognizes_regional_video_markers(self):
        for marker in ("NTSC-U", "NTSC-J", "NTSC-E", "ntsc_u", "NTSC J",
                       "NTSC-U-C", "ntsc_u_c", "NTSC-UC", "PAL", "PAL-E"):
            with self.subTest(marker=marker):
                self.assertIsNone(title_from_serial_folder(
                    f"/SLUS-12345 ({marker}) [Rev 1]"
                ))
                self.assertEqual(
                    title_from_serial_folder(f"/Example Game ({marker}) [SLUS-12345]"),
                    f"Example Game ({marker})",
                )
        self.assertEqual(title_from_serial_folder("/SLUS-12345 - U"), "U")
        self.assertEqual(
            title_from_serial_folder("/SLUS-12345 - NTSC-Ultra"), "NTSC-Ultra"
        )
        self.assertIsNone(title_from_serial_folder("/SLUS-12345 (NTSC-U/Example)"))
        self.assertEqual(title_from_serial_folder("/SLUS-12345 - C"), "C")

    def test_recognizes_exact_components_case_insensitively(self):
        for path, expected in (
            (r"C:\games\SLUS-20312\dumps\World", "dump"),
            ("/games/organized/World", "dump"),
            ("/games/Texture_Dumps/World", "dump"),
            ("/games/Dump_Texture/World", "dump"),
            ("/games/Dumped Texture/World", "dump"),
            ("/games/Textures Dumped/World", "dump"),
            ("/games/Organized Dumped Textures/World", "dump"),
            ("/games/Organised_Texture_Dumps/World", "dump"),
            ("/games/organized texture/World", "dump"),
            ("/games/organised texture/World", "dump"),
            ("/games/organized dumps/World", "dump"),
            ("/games/organised dumps/World", "dump"),
            ("/games/Dumps Organized/World", "dump"),
            ("/games/dumps not organized/World", "dump"),
            ("/games/Dumps_Not_Organized/World", "dump"),
            ("/games/dumps not organised/World", "dump"),
            ("/games/unorganized dumps/World", "dump"),
            ("/games/sorted dumps/World", "dump"),
            ("/games/Texture_Dumps_Organised/World", "dump"),
            (r"C:\games\Replacements\World", "replacement"),
            ("/games/replacement-textures/World", "replacement"),
            ("/games/texture replacements/World", "replacement"),
            ("/games/Organized Replacement Textures/World", "replacement"),
            ("/games/Replacements Organised/World", "replacement"),
        ):
            with self.subTest(path=path):
                self.assertEqual(classify_folder(path), expected)

    def test_deepest_classification_wins(self):
        self.assertEqual(classify_folder("/dumps/game/replacements/World"), "replacement")
        self.assertEqual(classify_folder("/replacements/game/organized/World"), "dump")
        self.assertEqual(classify_folder("/organized dumps/game/replacements"), "replacement")
        self.assertEqual(classify_folder("/replacements/game/organised dumps"), "dump")
        self.assertEqual(classify_folder("/dumps/game/organized replacements"), "replacement")
        self.assertEqual(classify_folder("/replacements/game/dumps organized"), "dump")

    def test_user_rules_match_exact_components_and_deepest_folder(self):
        rules = [
            {"name": "Game Assets", "source_kind": "dump"},
            {"name": "Custom Pack", "source_kind": "replacement"},
            {"name": "dumps", "source_kind": "replacement"},
        ]
        self.assertEqual(classify_folder("/root/game_assets/World", rules), "dump")
        self.assertEqual(
            classify_folder("/root/Custom Pack/World", rules), "replacement"
        )
        self.assertEqual(classify_folder("/root/dumps/World", rules), "replacement")
        self.assertIsNone(classify_folder("/root/custom-pack-extra/World", rules))
        self.assertEqual(classify_folder("/root/Custom Pack/organized", rules), "dump")

    def test_folder_rule_suggestions_are_unconfirmed_and_skip_ambiguous_labels(self):
        suggestions = suggest_folder_classifications([
            "My Dumps Organized/World/tree.png",
            "my-dumps-organized/World/rock.png",
            "Replacements/My Replacement Pack/World/rock.png",
            "organized dumps/replacements/ambiguous.png",
        ])
        self.assertEqual(suggestions, [
            {"name": "My Dumps Organized", "source_kind": "dump", "count": 2},
            {"name": "My Replacement Pack", "source_kind": "replacement", "count": 1},
        ])

    def test_does_not_match_substrings_or_generic_texture_folders(self):
        for path in (
            "/games/Dump Truck/textures",
            "/games/not-replacements/textures",
            "/games/undumped/textures",
            "/games/SLUS-20312/textures",
            "/games/my_organized_collection",
            "/games/custom organized replacements collection",
        ):
            with self.subTest(path=path):
                self.assertIsNone(classify_folder(path))


if __name__ == "__main__":
    unittest.main()

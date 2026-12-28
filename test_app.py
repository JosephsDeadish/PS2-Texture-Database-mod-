import copy
import gc
from contextlib import closing, nullcontext
import errno
import hashlib
import json
import os
import queue
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import weakref
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, mock_open, patch

from PIL import Image

import app
from app import (
    MAX_GALLERY_ITEMS,
    MAX_THUMBNAIL_CACHE,
    MAX_VISIBLE_GALLERY_THUMBNAILS,
    PAGE_SIZE_OPTIONS,
    THUMBNAIL_RESULT_QUEUE_SIZE,
    THUMBNAIL_WORKERS,
    TextureCatalog,
    TextureDatabaseApp,
    image_metadata,
    paginate_textures,
    sort_textures,
)


def write_test_png(path: Path, *, alpha: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    color_type = 6 if alpha else 2
    pixel = bytes((255, 40, 20, 0 if alpha else 255)) if alpha else bytes((255, 40, 20))
    scanline = b"\x00" + pixel * 2
    raw = scanline * 2

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    data = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, color_type, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(data)


def write_test_dds(path: Path, *, width: int, height: int, pixel_format: str) -> None:
    if pixel_format not in {"DXT1", "DXT3", "DXT5"}:
        raise ValueError("Unsupported test DDS pixel format.")
    blocks_wide = max(1, (width + 3) // 4)
    blocks_high = max(1, (height + 3) // 4)
    block_size = 8 if pixel_format == "DXT1" else 16
    header = struct.pack(
        "<7I11I",
        124, 0x81007, height, width, blocks_wide * blocks_high * block_size,
        0, 0, *(0 for _ in range(11)),
    )
    pixel_format_header = struct.pack(
        "<II4s5I", 32, 4, pixel_format.encode("ascii"), 0, 0, 0, 0, 0,
    )
    caps = struct.pack("<5I", 0x1000, 0, 0, 0, 0)
    if pixel_format == "DXT1":
        block = struct.pack("<HHI", 0xF800, 0xF800, 0)
    elif pixel_format == "DXT3":
        block = (0xFFFFFFFFFFFFFFF0).to_bytes(8, "little")
        block += struct.pack("<HHI", 0xF800, 0xF800, 0)
    else:
        alpha_indices = sum(1 << (3 * index) for index in range(1, 16))
        block = bytes((0, 255)) + alpha_indices.to_bytes(6, "little")
        block += struct.pack("<HHI", 0xF800, 0xF800, 0)
    path.write_bytes(
        b"DDS " + header + pixel_format_header + caps
        + block * blocks_wide * blocks_high
    )


class AutomaticFingerprintPreferenceTests(unittest.TestCase):
    def test_post_scan_fingerprinting_requires_opt_in_and_is_deferred(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window.root = object()
        window._workspace_preferences = {"fingerprint_auto_after_scan": False}
        with patch.object(window, "_active_sqlite_catalog", return_value=object()), \
                patch("app._schedule_owned_callback") as schedule:
            window._maybe_start_automatic_fingerprinting(path_root="/scan-root")
        schedule.assert_not_called()

        window._workspace_preferences["fingerprint_auto_after_scan"] = True
        with patch.object(window, "_active_sqlite_catalog", return_value=object()), \
                patch("app._schedule_owned_callback") as schedule, \
                patch.object(window, "generate_missing_fingerprints") as generate:
            window._maybe_start_automatic_fingerprinting(path_root="/scan-root")
            schedule.assert_called_once()
            self.assertEqual(schedule.call_args.args[:2], (window.root, 1200))
            schedule.call_args.args[2]()
            generate.assert_called_once_with(
                automatic=True, texture_ids=None, path_root="/scan-root",
            )


class ReadableReportTests(unittest.TestCase):
    def test_support_creator_opens_patron_link_only_when_action_is_invoked(self):
        with patch("app.webbrowser.open") as open_browser:
            open_browser.assert_not_called()
            app.TextureDatabaseApp.support_creator()
        open_browser.assert_called_once_with(
            "https://www.patreon.com/cw/DeadOnTheInside",
            new=2,
            autoraise=True,
        )
    def test_groups_by_serial_and_folder_preserving_metadata(self):
        catalog = TextureCatalog([
            {
                "id": "1", "game": "Zeta", "game_serial": "SLUS_123.45",
                "file_name": "ABCD.png", "path": "/dump/ABCD.png",
                "folder": "World/Trees", "sha256": "abc", "source_kind": "dump",
                "width": 64, "height": 32, "alpha": False,
                "description": "First line\nSecond line", "tags": ["trees", "green"],
                "alpha_behavior": "Partial transparency works", "alpha_notes": "one\ntwo",
            },
            {"id": "2", "game": "Alpha", "game_serial": "slus-12345", "path": "b.png"},
            {"id": "3", "game": "Alpha", "game_serial": "SLES-12345", "path": "c.png",
             "folder": "(Unfiled)"},
            {"id": "4", "game": "Alpha", "game_serial": "", "path": "d.png"},
        ])
        before = copy.deepcopy(catalog.textures)
        report = app.readable_report(catalog.textures)

        self.assertEqual(report, app.readable_report(reversed(catalog.textures)))
        self.assertEqual(catalog.textures, before)
        self.assertFalse(catalog.is_dirty)
        self.assertEqual(report.count("Game: Alpha [serial: SLUS-12345]"), 1)
        group = report.split("Game: Alpha [serial: SLUS-12345]\n", 1)[1]
        self.assertIn("    Game: Zeta", group)
        self.assertIn("  Folder: (Unfiled)", group)
        self.assertIn('  Folder: "World/Trees"', group)
        self.assertIn("Game: Alpha [serial: SLES-12345]", report)
        self.assertIn("Game: Alpha [no serial]", report)
        self.assertIn('  Folder: "(Unfiled)"', report)
        for expected in (
            "Game serial: SLUS-12345", "PCSX2 filename stem: ABCD", "SHA-256: abc",
            "Source kind: dump", "Path: /dump/ABCD.png", "Dimensions: 64×32",
            "Alpha channel: no", "Description: First line\n      Second line",
            "Tags: trees, green", "In-game alpha behavior: Partial transparency works",
            "Alpha notes: one\n      two",
        ):
            self.assertIn(expected, report)

    def test_empty_and_missing_fields(self):
        self.assertEqual(app.readable_report([]), "PS2 Texture Database\n=====================\n\n")
        report = app.readable_report([
            {"game": "Unknown", "path": r"C:\textures\missing.png", "width": 16},
            {"game": "Unknown", "path": "other.png", "height": 32},
            {"game": "Unknown", "path": "third.png"},
        ])
        for expected in ("PCSX2 filename stem: missing", "Dimensions: 16×?",
                         "Dimensions: ?×32", "Dimensions: Unknown", "Alpha channel: unknown"):
            self.assertIn(expected, report)

    def test_export_dialog_writes_report_only(self):
        window = object.__new__(TextureDatabaseApp)
        window.catalog = TextureCatalog([{"game": "Game", "path": "texture.png"}])
        before = copy.deepcopy(window.catalog.textures)
        opener = mock_open()
        dialog = SimpleNamespace(asksaveasfilename=Mock(return_value="report.txt"))
        with patch.object(app, "filedialog", dialog), patch("builtins.open", opener):
            window.export_report()
        opener.assert_called_once_with("report.txt", "w", encoding="utf-8")
        opener().write.assert_called_once_with(app.readable_report(window.catalog.textures))
        self.assertEqual(window.catalog.textures, before)
        self.assertFalse(window.catalog.is_dirty)

    def test_export_protects_database_and_texture_paths_and_aliases(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database, texture = root / "database.json", root / "texture.png"
            database.write_text("database content", encoding="utf-8")
            texture.write_bytes(b"texture content")
            window = object.__new__(TextureDatabaseApp)
            window.database_path = database
            window.catalog = TextureCatalog([{"game": "Game", "path": str(texture)}])
            before = copy.deepcopy(window.catalog.textures)
            errors = Mock()
            dialog = SimpleNamespace(asksaveasfilename=Mock())
            with patch.object(app, "filedialog", dialog), patch.object(app, "messagebox", errors):
                def check_protected(destination):
                    errors.reset_mock()
                    dialog.asksaveasfilename.return_value = str(destination)
                    window.export_report()
                    errors.showerror.assert_called_once_with(
                        "Could not export report",
                        "Choose a destination that is not the open database or a cataloged texture.",
                    )
                    self.assertEqual(database.read_text(encoding="utf-8"), "database content")
                    self.assertEqual(texture.read_bytes(), b"texture content")

                for destination in (database, texture):
                    with self.subTest(destination=destination):
                        check_protected(destination)

                report = root / "report.txt"
                report.write_text("old report", encoding="utf-8")
                errors.reset_mock()
                dialog.asksaveasfilename.return_value = str(report)
                window.export_report()
                self.assertEqual(report.read_text(encoding="utf-8"), app.readable_report(before))
                errors.showerror.assert_not_called()
                self.assertEqual(window.catalog.textures, before)
                self.assertFalse(window.catalog.is_dirty)

                for kind in ("symlink", "hardlink"):
                    with self.subTest(alias=kind):
                        alias = root / f"{kind}.txt"
                        try:
                            if kind == "symlink":
                                alias.symlink_to(database)
                            else:
                                os.link(texture, alias)
                        except NotImplementedError as error:
                            self.skipTest(f"{kind} unavailable: {error}")
                        except OSError as error:
                            if (error.errno not in {
                                errno.EACCES, errno.EPERM, errno.ENOSYS,
                                errno.EOPNOTSUPP, errno.EROFS,
                            } and getattr(error, "winerror", None) not in (1, 50, 1314)):
                                raise
                            self.skipTest(f"{kind} unavailable: {error}")
                        check_protected(alias)

    def test_export_rejects_missing_protected_path_and_handles_errors_and_cancel(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "missing.json"
            window = object.__new__(TextureDatabaseApp)
            window.database_path = path
            window.catalog = TextureCatalog([{"game": "Game", "path": ""}])
            dialog = SimpleNamespace(asksaveasfilename=Mock(return_value=str(path)))
            errors = Mock()
            with patch.object(app, "filedialog", dialog), patch.object(app, "messagebox", errors):
                window.export_report()
                self.assertFalse(path.exists())
                errors.showerror.assert_called_once()
                errors.reset_mock()
                dialog.asksaveasfilename.return_value = ""
                window.export_report()
                errors.showerror.assert_not_called()
                dialog.asksaveasfilename.return_value = str(path) + "-other"
                with patch.object(app.os.path, "samefile", side_effect=PermissionError("access denied")):
                    window.export_report()
                errors.showerror.assert_called_once_with("Could not export report", "access denied")


class TextureCatalogTests(unittest.TestCase):
    def test_manifest_staging_streams_json_and_preserves_source_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "contribution.ps2tdb.json"
            source = Path(temporary) / "source.ps2tdb"
            with app.SQLiteCatalog(source) as catalog:
                catalog.import_records([{
                    "id": "staged-texture", "game": "Game",
                    "game_serial": "SLUS-12345", "file_name": "target.png",
                    "pcsx2_identifier": "target",
                }])
                expected_identity = catalog._catalog_identity()
                catalog.export_manifest(path)
            with patch.object(
                app.json, "load", side_effect=AssertionError("full JSON load is forbidden")
            ) as load:
                with app.TextureDatabaseApp._staged_sqlite_catalog(path) as staged:
                    self.assertEqual(staged._catalog_identity(), expected_identity)
                    self.assertEqual(staged.table_count("textures"), 1)
            load.assert_not_called()

            payload = json.loads(path.read_text(encoding="utf-8"))
            payload.pop("source_catalog_id")
            path.write_text(json.dumps(payload), encoding="utf-8")
            with app.TextureDatabaseApp._staged_sqlite_catalog(path) as first:
                fallback_identity = first._catalog_identity()
            with app.TextureDatabaseApp._staged_sqlite_catalog(path) as second:
                self.assertEqual(second._catalog_identity(), fallback_identity)

    def test_open_database_migrates_existing_legacy_file_without_tk(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "legacy.json"
            original = TextureCatalog([{
                "game": "Game",
                "path": "texture.png",
                "pcsx2_identifier": "preserved-target",
                "description": "Original",
            }])
            original.save(source)
            original_bytes = source.read_bytes()

            window = app.TextureDatabaseApp.__new__(app.TextureDatabaseApp)
            window._scan_active = False
            window.catalog = TextureCatalog()
            window._confirm_detail_draft = Mock(return_value=True)
            window.confirm_replace_catalog = Mock(return_value=True)
            window.root = Mock()
            window._catalog_snapshot = Mock(return_value=([], []))
            window.refresh = Mock()
            window._undo_history = []
            window._detail_id = None
            dialogs = SimpleNamespace(askopenfilename=Mock(return_value=str(source)))
            messages = SimpleNamespace(showinfo=Mock(), showerror=Mock())
            with patch.object(app, "filedialog", dialogs), patch.object(app, "messagebox", messages):
                window.open_database()

            self.assertEqual(window.database_path, source.with_suffix(".ps2tdb").resolve())
            self.assertEqual(source.read_bytes(), original_bytes)
            self.assertEqual(source.with_suffix(".json.bak").read_bytes(), original_bytes)
            self.assertEqual(
                window.sqlite_catalog.get_texture(
                    window.sqlite_catalog.search(limit=1)[0]["id"]
                )["pcsx2_identifier"],
                "preserved-target",
            )
            window.sqlite_catalog.close()
            window._sqlite_working_directory.cleanup()
            messages.showerror.assert_not_called()
            messages.showinfo.assert_called_once()

    def test_sqlite_gui_merge_uses_transactional_merge_and_preserves_backup(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "catalog.ps2tdb"
            source = Path(temporary) / "incoming.ps2tdb"
            current = app.SQLiteCatalog(destination)
            imported = app.SQLiteCatalog(source)
            current.import_records([{
                "id": "current", "game": "Game", "game_serial": "SLUS-12345",
                "file_name": "same.png", "pcsx2_identifier": "same-target",
                "path": "old.png", "description": "Original",
            }])
            imported.import_records([
                {
                    "id": "incoming-conflict", "game": "Game", "game_serial": "SLUS-12345",
                    "file_name": "same.png", "pcsx2_identifier": "same-target",
                    "path": "new.png", "description": "Incoming",
                },
                {
                    "id": "new-record", "game": "Other", "file_name": "new.png",
                    "pcsx2_identifier": "new-target", "path": "private/new2.png",
                },
            ])
            window = app.TextureDatabaseApp.__new__(app.TextureDatabaseApp)
            window.sqlite_catalog = current
            window._sqlite_compat_override = False
            window.database_path = destination
            with (
                patch.object(TextureCatalog, "load", side_effect=AssertionError("full load used")),
                patch.object(TextureCatalog, "save", side_effect=AssertionError("catalog rebuild used")),
            ):
                counts, backup_path = window._merge_sqlite_import(imported)
            self.assertEqual(counts["added"], 1)
            self.assertEqual(counts["unresolved"], 1)
            self.assertEqual(current.get_texture("current")["description"], "Original")
            self.assertEqual(current.get_texture("new-record")["path"], "")
            self.assertTrue(backup_path.is_file())
            with app.SQLiteCatalog(backup_path) as backup:
                self.assertEqual(backup.table_count("textures"), 1)
                self.assertEqual(backup.get_texture("current")["description"], "Original")
            self.assertEqual(current.table_count("textures"), 2)
            imported.close()
            current.close()

    def test_portable_contribution_export_omits_local_paths_and_can_be_reimported(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "share.ps2tdb.json"
            catalog = TextureCatalog([{
                "id": "portable-id",
                "game": "Game",
                "game_serial": "SLUS-12345",
                "path": str(Path(temporary) / "private" / "texture.png"),
                "file_name": "texture.png",
                "pcsx2_identifier": "preserved-target",
                "description": "Portable description",
                "tags": ["tree"],
                "metadata": {"source": "scanner"},
            }])
            window = app.TextureDatabaseApp.__new__(app.TextureDatabaseApp)
            window.catalog = catalog
            window.database_path = None
            window._confirm_detail_draft = Mock(return_value=True)
            window.root = Mock()
            dialogs = SimpleNamespace(asksaveasfilename=Mock(return_value=str(output)))
            messages = SimpleNamespace(showinfo=Mock(), showerror=Mock())
            with (
                patch.object(app, "filedialog", dialogs),
                patch.object(app, "messagebox", messages),
                patch.object(window, "_choose_contribution_export_scope", return_value={}),
            ):
                window.export_contribution()

            content = output.read_text(encoding="utf-8")
            self.assertNotIn(str(Path(temporary) / "private"), content)
            imported = app.TextureDatabaseApp._load_catalog_contribution(output)
            self.assertEqual(imported.textures[0]["path"], "")
            self.assertEqual(imported.textures[0]["pcsx2_identifier"], "preserved-target")
            self.assertEqual(imported.textures[0]["metadata"], {"source": "scanner"})
            messages.showerror.assert_not_called()
            messages.showinfo.assert_called_once()

    def test_sqlite_catalog_save_and_load_round_trip(self):
        catalog = TextureCatalog([{
            "id": "sqlite-roundtrip",
            "game": "Example",
            "game_serial": "SLUS-12345",
            "path": r"C:\PS2\texture.png",
            "file_name": "texture.png",
            "pcsx2_identifier": "replacement-target",
            "sha256": "a" * 64,
            "description": "Portable description",
            "tags": ["tree", "green"],
            "folder": "World/Trees",
        }], ["Empty"])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "catalog.ps2tdb"
            catalog.save(path)
            loaded = TextureCatalog.load(path)
        self.assertEqual(len(loaded.textures), 1)
        self.assertEqual(loaded.textures[0]["id"], "sqlite-roundtrip")
        self.assertEqual(loaded.textures[0]["pcsx2_identifier"], "replacement-target")
        self.assertTrue(loaded.textures[0]["pcsx2_identifier_explicit"])
        self.assertEqual(loaded.textures[0]["tags"], ["tree", "green"])
        self.assertEqual(loaded.folders, ["Empty", "World/Trees"])

    def test_scans_images_and_records_png_dimensions_and_alpha(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image = root / "World" / "grass.png"
            image.parent.mkdir()
            image.write_bytes(
                b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
                + (16).to_bytes(4, "big") + (8).to_bytes(4, "big")
                + bytes((8, 6, 0, 0, 0)) + b"\x00\x00\x00\x00"
                + b"\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            catalog = TextureCatalog()
            added, skipped = catalog.scan(root, "Example Game")
            self.assertEqual((added, skipped), (1, 0))
            entry = catalog.textures[0]
            self.assertEqual((entry["width"], entry["height"], entry["alpha"]), (16, 8, True))
            self.assertEqual(entry["folder"], "World")
            self.assertIn("grass", entry["description"])

    def test_search_matches_words_across_game_description_and_tags(self):
        catalog = TextureCatalog([{
            "game": "The Sims", "path": "textures/chair.png",
            "description": "wooden dining chair", "tags": ["furniture", "interior"],
        }])
        self.assertEqual(len(catalog.search("sims chair")), 1)
        self.assertEqual(len(catalog.search("wood furniture")), 1)
        self.assertEqual(len(catalog.search("wood grass")), 0)

    def test_search_matches_file_hash_with_other_filters(self):
        catalog = TextureCatalog([
            {"game": "Game", "path": "a.png", "sha256": "abc123def456", "folder": "World"},
            {"game": "Game", "path": "b.png", "sha256": "789abcdef000", "folder": "Other"},
            {"game": "Other", "path": "c.png", "sha256": "abc123def456", "folder": "World"},
        ])
        self.assertEqual(
            [entry["file_name"] for entry in catalog.search("ABC123", game="Game", folder="World")],
            ["a.png"],
        )
        self.assertEqual([entry["file_name"] for entry in catalog.search("def456 b.png")], [])

    def test_merge_deduplicates_content_and_combines_user_metadata(self):
        first = TextureCatalog([{
            "game": "Game", "path": "/first/texture.png", "sha256": "abc",
            "description": "green grass", "tags": ["nature"],
        }])
        second = TextureCatalog([{
            "game": "game", "path": "/second/texture.png", "sha256": "abc",
            "description": "lawn", "tags": ["outdoors"],
        }])
        added, merged = first.merge(second)
        self.assertEqual((added, merged), (0, 1))
        self.assertEqual(len(first.textures), 1)
        self.assertEqual(first.textures[0]["tags"], ["nature", "outdoors"])
        self.assertIn("lawn", first.textures[0]["description"])

    def test_merge_preserves_a_known_false_alpha_value(self):
        for incoming_alpha in (True, None):
            with self.subTest(incoming_alpha=incoming_alpha):
                first = TextureCatalog([{
                    "game": "Game", "path": "a.png", "sha256": "abc", "alpha": False,
                }])
                other = TextureCatalog([{
                    "game": "Game", "path": "copy.png", "sha256": "abc", "alpha": incoming_alpha,
                }])
                first.merge(other)
                self.assertIs(first.textures[0]["alpha"], False)

    def test_merge_reassigns_colliding_ids_for_distinct_textures(self):
        first = TextureCatalog([{
            "id": "shared", "game": "Game A", "path": "a.png", "sha256": "a",
        }])
        other = TextureCatalog([{
            "id": "shared", "game": "Game B", "path": "b.png", "sha256": "b",
        }])
        first.merge(other)
        self.assertEqual(len(first.textures), 2)
        self.assertEqual(len({entry["id"] for entry in first.textures}), 2)

    def test_json_and_csv_round_trip_include_folders(self):
        catalog = TextureCatalog([{
            "game": "Game", "path": "textures/a.png", "tags": ["red", "tree"],
            "folder": "World/Trees", "width": 64, "height": 32, "alpha": False,
            "alpha_behavior": "Partial transparency works", "alpha_notes": "Water test in level 2",
        }], ["Empty folder"])
        with tempfile.TemporaryDirectory() as temporary:
            for suffix in (".json", ".csv", ".txt"):
                destination = Path(temporary) / f"catalog{suffix}"
                catalog.save(destination)
                loaded = TextureCatalog.load(destination)
                self.assertEqual(loaded.textures[0]["tags"], ["red", "tree"])
                self.assertEqual(loaded.textures[0]["alpha"], False)
                self.assertIn("Empty folder", loaded.folders)
                self.assertIn("World/Trees", loaded.folders)
                self.assertEqual(loaded.textures[0]["width"], 64)
                self.assertEqual(loaded.textures[0]["alpha_behavior"], "Partial transparency works")
                self.assertEqual(loaded.textures[0]["alpha_notes"], "Water test in level 2")

    def test_old_records_default_to_unverified_alpha_behavior(self):
        catalog = TextureCatalog([{"game": "Game", "path": "a.png", "alpha": True}])
        self.assertEqual(catalog.textures[0]["alpha_behavior"], "Unknown / not tested")

    def test_search_includes_observed_alpha_behavior_and_notes(self):
        catalog = TextureCatalog([{
            "game": "Game", "path": "a.png",
            "alpha_behavior": "Alpha ignored / renders black",
            "alpha_notes": "Transparent pixels show a black square",
        }])
        self.assertEqual(len(catalog.search("black")), 1)
        self.assertEqual(len(catalog.search("square")), 1)

    def test_merge_preserves_and_flags_conflicting_alpha_observations(self):
        catalog = TextureCatalog([{
            "game": "Game", "path": "a.png", "sha256": "abc",
            "alpha_behavior": "Transparent pixels disappear",
        }])
        other = TextureCatalog([{
            "game": "Game", "path": "copy.png", "sha256": "abc",
            "alpha_behavior": "Alpha ignored / renders black",
        }])
        catalog.merge(other)
        entry = catalog.textures[0]
        self.assertEqual(entry["alpha_behavior"], "Conflicting reports")
        self.assertIn("Merged report: Transparent pixels disappear", entry["alpha_notes"])
        self.assertIn("Merged report: Alpha ignored / renders black", entry["alpha_notes"])

    def test_compare_reports_new_shared_and_changed_records_without_mutation(self):
        current = TextureCatalog([
            {
                "game": "Game", "path": "/first/shared.png", "sha256": "shared-hash",
                "description": "wood chair", "tags": ["chair"],
            },
            {"game": "Game", "path": "/first/old.png", "sha256": "old-hash"},
        ])
        other = TextureCatalog([
            {
                "game": "Game", "path": "/second/shared.png", "sha256": "shared-hash",
                "description": "wood chair", "tags": ["chair", "furniture"],
            },
            {"game": "Game", "path": "/second/new.png", "sha256": "new-hash"},
        ])
        original_current = [entry.copy() for entry in current.textures]
        original_other = [entry.copy() for entry in other.textures]

        result = current.compare(other)

        self.assertEqual(result["new_count"], 1)
        self.assertEqual(result["shared_count"], 1)
        self.assertEqual(result["different_count"], 1)
        self.assertEqual(result["new_textures"], [{"game": "Game", "file_name": "new.png"}])
        self.assertEqual(result["differences"][0]["fields"], ["tags"])
        self.assertEqual(current.textures, original_current)
        self.assertEqual(other.textures, original_other)

    def test_compare_uses_game_and_content_identity(self):
        current = TextureCatalog([{
            "game": "Game A", "path": "texture.png", "sha256": "same-hash",
        }])
        other = TextureCatalog([
            {"game": "Game B", "path": "copy.png", "sha256": "same-hash"},
            {"game": "Game A", "path": "copy.png", "sha256": "same-hash"},
        ])
        result = current.compare(other)
        self.assertEqual((result["new_count"], result["shared_count"]), (1, 1))

    def test_compare_preserves_both_names_for_same_serial_without_mutation(self):
        current = TextureCatalog([{
            "game": "Original spelling", "game_serial": "SLUS-12345",
            "path": "texture.png", "sha256": "same-hash", "tags": ["current"],
        }])
        other = TextureCatalog([{
            "game": "Alternate\nspelling", "game_serial": "SLUS-12345",
            "path": "copy.png", "sha256": "same-hash", "tags": ["selected"],
        }])
        before = copy.deepcopy((current.textures, other.textures))
        result = current.compare(other)
        self.assertEqual((result["new_count"], result["shared_count"],
                          result["different_count"]), (0, 1, 1))
        self.assertEqual(result["differences"], [{
            "game": "Alternate\nspelling", "file_name": "copy.png",
            "fields": ["game name", "tags"],
            "current_game": "Original spelling", "incoming_game": "Alternate\nspelling",
            "game_serial": "SLUS-12345",
            "field_values": {
                "game name": {"current": "Original spelling", "selected": "Alternate\nspelling"},
                "tags": {"current": ["current"], "selected": ["selected"]},
            },
        }])
        self.assertEqual((current.textures, other.textures), before)
        self.assertFalse(current.is_dirty)
        self.assertFalse(other.is_dirty)
        self.assertEqual(current.compare(current)["different_count"], 0)

    def test_compare_captures_each_changed_value_as_an_independent_snapshot(self):
        current = TextureCatalog([{
            "game": "Old", "game_serial": "SLUS-12345", "path": "a.png", "sha256": "same",
            "description": "", "tags": [], "folder": "", "source_kind": "dump",
            "width": 0, "height": None, "alpha": False, "alpha_notes": "one\n\nthree",
        }])
        selected = TextureCatalog([{
            "game": "New", "game_serial": "SLUS-12345", "path": "b.png", "sha256": "same",
            "description": "new", "tags": ["a,b", "quoted"], "folder": "World",
            "source_kind": "replacement", "width": None, "height": 32, "alpha": None,
            "alpha_behavior": "Partial transparency works", "alpha_notes": "updated",
        }])
        before = copy.deepcopy((current.textures, selected.textures))
        difference = current.compare(selected)["differences"][0]
        self.assertEqual(difference["field_values"], {
            "description": {"current": "", "selected": "new"},
            "game name": {"current": "Old", "selected": "New"},
            "source folder type": {"current": "dump", "selected": "replacement"},
            "tags": {"current": [], "selected": ["a,b", "quoted"]},
            "folder": {"current": "", "selected": "World"},
            "width": {"current": 0, "selected": None},
            "height": {"current": None, "selected": 32},
            "alpha channel": {"current": False, "selected": None},
            "in-game alpha behavior": {
                "current": "Unknown / not tested", "selected": "Partial transparency works",
            },
            "alpha notes": {"current": "one\n\nthree", "selected": "updated"},
        })
        self.assertEqual(difference["fields"], list(difference["field_values"]))
        difference["field_values"]["tags"]["selected"].append("changed")
        self.assertEqual((current.textures, selected.textures), before)
        self.assertFalse(current.is_dirty)
        self.assertFalse(selected.is_dirty)

    def test_add_uses_digest_for_per_game_duplicate_detection(self):
        catalog = TextureCatalog()
        _, added_first = catalog.add({"game": "Game", "path": "a.png", "sha256": "abc"})
        _, added_duplicate = catalog.add({"game": "Game", "path": "renamed.png", "sha256": "abc"})
        _, added_other_game = catalog.add({"game": "Other", "path": "a.png", "sha256": "abc"})
        self.assertEqual((added_first, added_duplicate, added_other_game), (True, False, True))

    def test_explicit_replacement_identifiers_are_not_deduplicated_by_matching_hash(self):
        catalog = TextureCatalog()
        _, added_first = catalog.add({
            "game": "Game", "path": "a.png", "sha256": "abc",
            "pcsx2_identifier": "replacement-a",
        })
        _, added_second = catalog.add({
            "game": "Game", "path": "b.png", "sha256": "abc",
            "pcsx2_identifier": "replacement-b",
        })
        self.assertTrue(added_first)
        self.assertTrue(added_second)
        self.assertEqual(len(catalog.textures), 2)

    def test_remove_updates_index_and_allows_adding_same_content_again(self):
        catalog = TextureCatalog([{
            "game": "Game", "path": "texture.png", "sha256": "same-hash",
        }])
        texture_id = catalog.textures[0]["id"]
        self.assertTrue(catalog.remove(texture_id))
        self.assertTrue(catalog.is_dirty)
        self.assertEqual(catalog.textures, [])
        _, added_again = catalog.add({
            "game": "Game", "path": "moved.png", "sha256": "same-hash",
        })
        self.assertTrue(added_again)

    def test_remove_unknown_id_is_a_no_op(self):
        catalog = TextureCatalog([{"game": "Game", "path": "texture.png"}])
        original = [row.copy() for row in catalog.textures]
        self.assertFalse(catalog.remove("unknown-id"))
        self.assertEqual(catalog.textures, original)
        self.assertFalse(catalog.is_dirty)

    def test_assign_folder_keeps_source_path_and_marks_dirty(self):
        catalog = TextureCatalog([{
            "game": "Game", "path": "/assets/grass.png",
        }])
        entry = catalog.textures[0]
        original_path = entry["path"]
        self.assertTrue(catalog.assign_folder(entry["id"], "World/Grass"))
        self.assertEqual(entry["folder"], "World/Grass")
        self.assertEqual(entry["path"], original_path)
        self.assertIn("World/Grass", catalog.folders)
        self.assertTrue(catalog.is_dirty)
        self.assertFalse(catalog.assign_folder(entry["id"], "World/Grass"))

    def test_search_filters_folders_including_unfiled_and_empty_folders(self):
        catalog = TextureCatalog([
            {"game": "Game", "path": "grass.png", "folder": "World/Grass"},
            {"game": "Game", "path": "chair.png", "folder": "Objects"},
            {"game": "Game", "path": "misc.png"},
        ], ["Empty"])
        self.assertEqual([entry["file_name"] for entry in catalog.search(folder="World/Grass")], ["grass.png"])
        self.assertEqual([entry["file_name"] for entry in catalog.search(folder="(Unfiled)")], ["misc.png"])
        self.assertEqual(catalog.search(folder="Empty"), [])
        self.assertEqual(len(catalog.search(folder="All folders")), 3)

    def test_dimension_filter_handles_orientation_unknown_and_combined_filters(self):
        catalog = TextureCatalog([
            {"game": "Game A", "path": "square.png", "width": 64, "height": 64, "folder": "UI"},
            {"game": "Game A", "path": "landscape.png", "width": 128, "height": 64, "folder": "UI"},
            {"game": "Game B", "path": "portrait.png", "width": 64, "height": 128, "folder": "World"},
            {"game": "Game A", "path": "unknown.png", "width": 0, "height": None, "folder": "UI"},
        ])
        self.assertEqual(
            [entry["file_name"] for entry in catalog.search(dimensions="Square")],
            ["square.png"],
        )
        self.assertEqual(
            [entry["file_name"] for entry in catalog.search(dimensions="Landscape")],
            ["landscape.png"],
        )
        self.assertEqual(
            [entry["file_name"] for entry in catalog.search(dimensions="Portrait")],
            ["portrait.png"],
        )
        self.assertEqual(
            [entry["file_name"] for entry in catalog.search(dimensions="Unknown")],
            ["unknown.png"],
        )
        combined = catalog.search(
            "landscape", game="Game A", folder="UI", dimensions="Landscape"
        )
        self.assertEqual([entry["file_name"] for entry in combined], ["landscape.png"])
        self.assertEqual(len(catalog.textures), 4)
        with self.assertRaisesRegex(ValueError, "Unknown dimension filter"):
            catalog.search(dimensions="Panorama")

    def test_for_game_exports_only_selected_game_and_referenced_folders(self):
        catalog = TextureCatalog([
            {"game": "Game A", "path": "a.png", "folder": "World/Grass"},
            {"game": "Game B", "path": "b.png", "folder": "Characters"},
        ], ["World/Grass", "World", "Unused"])
        original = [row.copy() for row in catalog.textures]
        game_catalog = catalog.for_game("Game A")
        self.assertEqual([row["game"] for row in game_catalog.textures], ["Game A"])
        self.assertEqual(game_catalog.folders, ["World", "World/Grass"])
        self.assertEqual(catalog.textures, original)
        with self.assertRaisesRegex(ValueError, "specific game"):
            catalog.for_game("All games")
        with self.assertRaisesRegex(ValueError, "No textures"):
            catalog.for_game("Missing Game")

    def test_sorting_uses_numeric_dimensions_and_keeps_unknown_last(self):
        catalog = TextureCatalog([
            {"game": "Game", "path": "wide.png", "width": 256, "height": 64},
            {"game": "Game", "path": "small.png", "width": 64, "height": 128},
            {"game": "Game", "path": "unknown.png"},
        ])
        original_order = [row["id"] for row in catalog.textures]
        ascending = sort_textures(catalog.textures, "size")
        descending = sort_textures(catalog.textures, "size", descending=True)
        self.assertEqual([row["file_name"] for row in ascending], ["small.png", "wide.png", "unknown.png"])
        self.assertEqual([row["file_name"] for row in descending], ["wide.png", "small.png", "unknown.png"])
        self.assertEqual([row["id"] for row in catalog.textures], original_order)

    def test_sorting_alpha_keeps_unknown_last_for_both_directions(self):
        catalog = TextureCatalog([
            {"game": "Game", "path": "unknown.png", "alpha": None},
            {"game": "Game", "path": "yes.png", "alpha": True},
            {"game": "Game", "path": "no.png", "alpha": False},
        ])
        for descending in (False, True):
            with self.subTest(descending=descending):
                ordered = sort_textures(catalog.textures, "alpha", descending)
                self.assertEqual(ordered[-1]["file_name"], "unknown.png")
        with self.assertRaisesRegex(ValueError, "Unknown texture sort column"):
            sort_textures(catalog.textures, "unsupported")

    def test_pagination_covers_boundaries_and_empty_or_out_of_range_pages(self):
        entries = [{"id": str(index)} for index in range(5)]
        first, pages = paginate_textures(entries, 1, 2)
        middle, _ = paginate_textures(entries, 2, 2)
        last, _ = paginate_textures(entries, 3, 2)
        beyond, _ = paginate_textures(entries, 4, 2)
        empty, empty_pages = paginate_textures([], 1, 2)
        self.assertEqual([row["id"] for row in first], ["0", "1"])
        self.assertEqual([row["id"] for row in middle], ["2", "3"])
        self.assertEqual([row["id"] for row in last], ["4"])
        self.assertEqual((pages, beyond), (3, []))
        self.assertEqual((empty, empty_pages), ([], 0))
        with self.assertRaisesRegex(ValueError, "Page size"):
            paginate_textures(entries, 1, 0)
        with self.assertRaisesRegex(ValueError, "Page number"):
            paginate_textures(entries, 0, 2)

    def test_page_navigation_updates_page_and_refreshes(self):
        window = object.__new__(TextureDatabaseApp)
        window.current_page = 1
        window.refresh = Mock()
        window.previous_page()
        window.next_page()
        self.assertEqual(window.current_page, 2)
        window.previous_page()
        self.assertEqual(window.current_page, 1)
        window.previous_page()
        self.assertEqual(window.current_page, 1)
        self.assertEqual(window.refresh.call_count, 2)

    def test_page_size_change_resets_to_first_page_and_refreshes(self):
        window = object.__new__(TextureDatabaseApp)
        window.page_size = 100
        window.current_page = 4
        window.page_size_picker = Mock()
        window.page_size_picker.get.return_value = "50"
        window.refresh = Mock()
        window.change_page_size()
        self.assertEqual(window.page_size, 50)
        self.assertEqual(window.current_page, 1)
        window.refresh.assert_called_once_with()
        self.assertIn(window.page_size, PAGE_SIZE_OPTIONS)

    def test_invalid_page_size_does_not_change_pagination(self):
        window = object.__new__(TextureDatabaseApp)
        window.page_size = 100
        window.current_page = 3
        window.page_size_picker = Mock()
        window.page_size_picker.get.return_value = "75"
        window.refresh = Mock()
        window.change_page_size()
        self.assertEqual((window.page_size, window.current_page), (100, 3))
        window.refresh.assert_not_called()

    def test_catalog_tracks_changes_until_successful_save(self):
        catalog = TextureCatalog()
        self.assertFalse(catalog.is_dirty)
        catalog.add({"game": "Game", "path": "a.png"})
        self.assertTrue(catalog.is_dirty)
        with tempfile.TemporaryDirectory() as temporary:
            catalog.save(Path(temporary) / "database.json")
        self.assertFalse(catalog.is_dirty)
        catalog.add_folder("World/Grass")
        self.assertTrue(catalog.is_dirty)

    def test_loading_duplicate_rows_keeps_one_and_combines_metadata(self):
        catalog = TextureCatalog([
            {"game": "Game", "path": "a.png", "sha256": "abc", "tags": ["grass"]},
            {"game": "game", "path": "renamed.png", "sha256": "abc", "tags": ["green"]},
        ])
        self.assertEqual(len(catalog.textures), 1)
        self.assertEqual(catalog.textures[0]["tags"], ["grass", "green"])

    def test_invalid_tag_data_is_reported_as_value_error(self):
        with self.assertRaisesRegex(ValueError, "tags"):
            TextureCatalog([{"path": "a.png", "tags": 5}])

    def test_rescanning_does_not_append_a_new_guess_to_curated_description(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image = root / "World" / "grass.png"
            image.parent.mkdir()
            image.write_bytes(b"texture data")
            catalog = TextureCatalog()
            catalog.scan(root, "Example Game")
            catalog.textures[0]["description"] = "Grass in front yard"
            catalog.scan(root, "Example Game")
            self.assertEqual(catalog.textures[0]["description"], "Grass in front yard")

    def test_file_availability_and_relink_refresh_source_metadata(self):
        catalog = TextureCatalog([{
            "game": "Game", "path": "/missing/original.png", "description": "green grass",
        }])
        entry = catalog.textures[0]
        self.assertFalse(catalog.file_available(entry))
        with tempfile.TemporaryDirectory() as temporary:
            texture = Path(temporary) / "replacement.png"
            texture.write_bytes(
                b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
                + (24).to_bytes(4, "big") + (12).to_bytes(4, "big")
                + bytes((8, 6, 0, 0, 0)) + b"\x00\x00\x00\x00"
                + b"\x00\x00\x00\x00IEND\xaeB`\x82"
            )
            updated = catalog.relink(entry["id"], texture)
            self.assertTrue(catalog.file_available(updated))
            self.assertEqual(updated["path"], str(texture.resolve()))
            self.assertEqual(updated["file_name"], "replacement.png")
            self.assertEqual((updated["width"], updated["height"], updated["alpha"]), (24, 12, True))
            self.assertTrue(updated["sha256"])
            self.assertTrue(catalog.is_dirty)

    def test_relink_rejects_missing_files_and_unknown_texture_ids(self):
        catalog = TextureCatalog([{"game": "Game", "path": "old.png"}])
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "missing.png"
            with self.assertRaisesRegex(ValueError, "does not exist"):
                catalog.relink(catalog.textures[0]["id"], missing)
            existing = Path(temporary) / "valid.png"
            existing.write_bytes(b"texture")
            with self.assertRaisesRegex(ValueError, "no longer"):
                catalog.relink("unknown-id", existing)


class ImageMetadataTests(unittest.TestCase):
    def test_png_parser_handles_transparency_chunk(self):
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "palette.png"
            image.write_bytes(
                b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
                + (3).to_bytes(4, "big") + (2).to_bytes(4, "big")
                + bytes((8, 3, 0, 0, 0)) + b"\x00\x00\x00\x00"
                + b"\x00\x00\x00\x01tRNS\x00\x00\x00\x00\x00"
                + b"\x00\x00\x00\x00IDAT"
            )
            self.assertEqual(image_metadata(image), {"width": 3, "height": 2, "alpha": True})

    def test_tim2_uses_picture_header_dimensions(self):
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "texture.tm2"
            data = bytearray(40)
            data[:4] = b"TIM2"
            data[24:28] = (4096).to_bytes(4, "little")
            data[36:40] = (64).to_bytes(2, "little") + (32).to_bytes(2, "little")
            image.write_bytes(data)
            self.assertEqual(image_metadata(image), {"width": 64, "height": 32, "alpha": None})

    def test_dxt5_is_recognized_as_having_alpha(self):
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "texture.dds"
            data = bytearray(128)
            data[:4] = b"DDS "
            data[4:8] = (124).to_bytes(4, "little")
            data[12:20] = (32).to_bytes(4, "little") + (64).to_bytes(4, "little")
            data[76:80] = (32).to_bytes(4, "little")
            data[80:84] = (4).to_bytes(4, "little")
            data[84:88] = b"DXT5"
            image.write_bytes(data)
            self.assertEqual(image_metadata(image), {"width": 64, "height": 32, "alpha": True})

    def test_bmp_does_not_assume_32bit_pixels_use_alpha(self):
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "texture.bmp"
            data = bytearray(54)
            data[:2] = b"BM"
            data[14:18] = (40).to_bytes(4, "little")
            data[18:22] = (16).to_bytes(4, "little", signed=True)
            data[22:26] = (8).to_bytes(4, "little", signed=True)
            data[28:30] = (32).to_bytes(2, "little")
            image.write_bytes(data)
            self.assertEqual(image_metadata(image), {"width": 16, "height": 8, "alpha": None})


class UnsavedChangesTests(unittest.TestCase):
    def setUp(self):
        self.window = object.__new__(TextureDatabaseApp)
        self.window.catalog = TextureCatalog()
        self.window.catalog.add({"game": "Game", "path": "texture.png"})
        self.window.root = Mock()
        self.window._scan_active = False
        self.window.save_database = Mock(return_value=True)
        # This fixture has no Tk widgets or initialized worker/database state.
        self.window._cleanup_working_database = Mock()

    def test_save_choice_must_succeed_before_replacing_catalog(self):
        dialog = SimpleNamespace(askyesnocancel=Mock(return_value=True))
        with patch.object(app, "messagebox", dialog):
            self.assertTrue(self.window.confirm_replace_catalog())
        self.window.save_database.assert_called_once_with()

        self.window.save_database.return_value = False
        with patch.object(app, "messagebox", dialog):
            self.assertFalse(self.window.confirm_replace_catalog())

    def test_cancel_prevents_replacing_or_closing(self):
        dialog = SimpleNamespace(askyesnocancel=Mock(return_value=None))
        with patch.object(app, "messagebox", dialog):
            self.assertFalse(self.window.confirm_replace_catalog())
            self.window.close()
        self.window.root.destroy.assert_not_called()

    def test_discard_allows_close_without_saving(self):
        dialog = SimpleNamespace(askyesnocancel=Mock(return_value=False))
        with patch.object(app, "messagebox", dialog):
            self.window.close()
        self.window.root.destroy.assert_called_once_with()
        self.window._cleanup_working_database.assert_called_once_with()
        self.window.save_database.assert_not_called()

    def test_replacing_catalog_requires_confirmation_to_discard_undo_history(self):
        self.window._active_sqlite_catalog = Mock(return_value=None)
        self.window._confirm_detail_draft = Mock(return_value=True)
        self.window._sqlite_undo_history = [("action",)]
        self.window._sqlite_redo_history = [("redo",)]
        self.window._organization_states = []
        self.window._sqlite_dirty = False
        dialog = SimpleNamespace(askyesno=Mock(return_value=False))
        with patch.object(app, "messagebox", dialog):
            self.assertFalse(self.window.confirm_replace_catalog())
        dialog.askyesno.assert_called_once()

    def test_saving_unchanged_details_does_not_mark_catalog_dirty(self):
        entry = self.window.catalog.textures[0]
        self.window.catalog.mark_saved()
        self.window.table = Mock()
        self.window.table.selection.return_value = (entry["id"],)
        self.window.detail_vars = {
            "game": Mock(get=lambda: entry["game"]),
            "description": Mock(get=lambda: entry["description"]),
            "tags": Mock(get=lambda: ", ".join(entry["tags"])),
            "folder": Mock(get=lambda: entry["folder"]),
            "alpha_behavior": Mock(get=lambda: entry["alpha_behavior"]),
        }
        self.window.alpha_notes_text = Mock()
        self.window.alpha_notes_text.get.return_value = entry["alpha_notes"]
        self.window.refresh = Mock()
        self.window.on_select = Mock()
        self.window.save_details()
        self.assertFalse(self.window.catalog.is_dirty)

    def test_failed_save_as_keeps_the_previous_database_path(self):
        previous = Path("previous.json")
        self.window.database_path = previous
        self.window.refresh = Mock()
        self.window.save_database = Mock(return_value=False)
        dialog = SimpleNamespace(asksaveasfilename=Mock(return_value="unwritable.json"))
        with patch.object(app, "filedialog", dialog):
            self.assertFalse(self.window.save_as())
        self.assertEqual(self.window.database_path, previous)
        self.window.refresh.assert_called_once_with()


class MergePreviewTests(unittest.TestCase):
    def setUp(self):
        self.window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        self.window.catalog = TextureCatalog([{
            "game": "Game", "path": "old.png", "sha256": "shared",
            "description": "Original", "tags": ["old"],
        }])
        self.imported = TextureCatalog([
            {"game": "Game", "path": "other.png", "sha256": "shared",
             "description": "Imported", "tags": ["new"]},
            {"game": "Game", "path": "new.png", "sha256": "new"},
        ], ["Imported folder"])
        self.window.root = Mock()
        self.window._scan_active = False
        self.window.table = Mock()
        self.selection = [self.window.catalog.textures[0]["id"]]
        self.window.table.selection.side_effect = lambda: tuple(self.selection)
        self.window.table.selection_remove.side_effect = lambda *ids: self.selection.clear()
        self.window.detail_vars = {"description": Mock()}
        self.window.alpha_notes_text = Mock()
        self.window.path_label = Mock()
        self.window.file_status = Mock()
        self.window.folder_picker = Mock()
        self.window._detail_id = self.selection[0]
        self.window.refresh = Mock()

    def test_cancel_preserves_catalog_and_unsaved_details(self):
        before = copy.deepcopy(self.window.catalog.textures)
        selected = self.selection[:]
        with (patch("app.filedialog") as dialogs,
              patch.object(TextureCatalog, "load", return_value=self.imported) as load,
              patch("app.messagebox") as messages,
              patch.object(self.window.catalog, "merge", wraps=self.window.catalog.merge) as merge):
            dialogs.askopenfilename.return_value = "selected.json"
            messages.askyesnocancel.return_value = None
            self.window.merge_database()
        load.assert_called_once_with("selected.json")
        merge.assert_not_called()
        self.assertEqual(self.window.catalog.textures, before)
        self.assertEqual(self.window.catalog.folders, [])
        self.assertFalse(self.window.catalog.is_dirty)
        self.assertEqual(self.selection, selected)
        self.assertEqual(self.window._detail_id, selected[0])
        self.window.detail_vars["description"].set.assert_not_called()
        self.window.refresh.assert_not_called()
        preview = messages.askyesnocancel.call_args.args[1]
        for text in ("selected database: 1", "Matching textures: 1",
                     "metadata differences: 1", "conflicts", "preceding prompt",
                     "current catalog changes", "Source files",
                     "review the full comparison", "both game names", "Cancel"):
            self.assertIn(text, preview)

    def test_confirm_merges_once_and_clears_stale_details(self):
        with (patch("app.filedialog") as dialogs,
              patch.object(TextureCatalog, "load", return_value=self.imported) as load,
              patch("app.messagebox") as messages,
              patch.object(self.window.catalog, "merge", wraps=self.window.catalog.merge) as merge):
            dialogs.askopenfilename.return_value = "selected.json"
            messages.askyesnocancel.return_value = True
            self.window.merge_database()
        load.assert_called_once_with("selected.json")
        merge.assert_called_once_with(self.imported)
        self.assertEqual(self.window.catalog.textures[0]["tags"], ["old", "new"])
        self.assertEqual(len(self.window.catalog.textures), 2)
        self.assertEqual(self.window.catalog.folders, ["Imported folder"])
        self.assertEqual(self.selection, [])
        self.assertIsNone(self.window._detail_id)
        self.window.detail_vars["description"].set.assert_called_once_with("")
        self.window.refresh.assert_called_once_with()
        messages.showinfo.assert_called_once()
        merged = copy.deepcopy(self.window.catalog.textures)
        with patch("app.messagebox"):
            self.window.save_details()
        self.assertEqual(self.window.catalog.textures, merged)

    def test_review_then_cancel_or_merge_without_reselecting(self):
        for final_answer in (None, True):
            with self.subTest(final_answer=final_answer):
                self.setUp()
                before = copy.deepcopy(self.window.catalog.textures)
                expected = self.window.catalog.compare(self.imported)
                preview = Mock()
                preview.winfo_exists.return_value = False
                with (patch("app.filedialog") as dialogs,
                      patch.object(TextureCatalog, "load", return_value=self.imported) as load,
                      patch("app.messagebox") as messages,
                      patch.object(self.window, "_show_database_comparison",
                                   return_value=preview) as show,
                      patch.object(self.window.catalog, "merge",
                                   wraps=self.window.catalog.merge) as merge):
                    dialogs.askopenfilename.return_value = "selected.json"
                    messages.askyesnocancel.side_effect = [False, False, final_answer]
                    self.window.merge_database()
                dialogs.askopenfilename.assert_called_once()
                load.assert_called_once_with("selected.json")
                self.assertEqual(show.call_count, 2)
                show.assert_any_call(expected)
                self.assertEqual(preview.transient.call_count, 2)
                self.assertEqual(preview.wait_visibility.call_count, 2)
                self.assertEqual(preview.grab_set.call_count, 2)
                self.assertEqual(self.window.root.wait_window.call_count, 2)
                self.assertEqual(merge.call_count, int(final_answer is True))
                if final_answer is None:
                    self.assertEqual(self.window.catalog.textures, before)
                    self.assertIsNotNone(self.window._detail_id)
                    self.window.detail_vars["description"].set.assert_not_called()
                    self.window.refresh.assert_not_called()
                else:
                    self.assertEqual(len(self.window.catalog.textures), 2)
                    self.assertIsNone(self.window._detail_id)

    def test_comparison_error_aborts_and_destroys_window(self):
        class FakeTclError(Exception):
            pass

        preview = Mock()
        preview.grab_set.side_effect = FakeTclError("grab failed")
        preview.winfo_exists.return_value = True
        with (patch("app.filedialog") as dialogs,
              patch.object(TextureCatalog, "load", return_value=self.imported),
              patch("app.messagebox") as messages,
              patch.object(app, "tk", SimpleNamespace(TclError=FakeTclError)),
              patch.object(self.window, "_show_database_comparison", return_value=preview),
              patch.object(self.window.catalog, "merge") as merge):
            dialogs.askopenfilename.return_value = "selected.json"
            messages.askyesnocancel.return_value = False
            self.window.merge_database()
        preview.destroy.assert_called_once()
        messages.showerror.assert_called_once_with(
            "Could not show comparison", "grab failed", parent=self.window.root)
        merge.assert_not_called()
        self.window.detail_vars["description"].set.assert_not_called()

    def test_comparison_creation_error_aborts_merge(self):
        class FakeTclError(Exception):
            pass

        with (patch("app.filedialog") as dialogs,
              patch.object(TextureCatalog, "load", return_value=self.imported),
              patch("app.messagebox") as messages,
              patch.object(app, "tk", SimpleNamespace(TclError=FakeTclError)),
              patch.object(self.window, "_show_database_comparison",
                           side_effect=FakeTclError("display failed")),
              patch.object(self.window.catalog, "merge") as merge):
            dialogs.askopenfilename.return_value = "selected.json"
            messages.askyesnocancel.return_value = False
            self.window.merge_database()
        messages.showerror.assert_called_once_with(
            "Could not show comparison", "display failed", parent=self.window.root)
        merge.assert_not_called()
        self.window.detail_vars["description"].set.assert_not_called()

    def test_real_comparison_is_modal_and_releases_widgets_on_close(self):
        if app.tk is None:
            self.skipTest("Tk unavailable")
        try:
            root = app.tk.Tk()
        except app.tk.TclError:
            self.skipTest("Tk display unavailable")
        self.addCleanup(root.destroy)
        self.window.root = root
        self.window._comparison_texts = set()
        self.window.dark_mode = Mock()
        self.window.dark_mode.get.return_value = False
        self.window._attach_tooltip = Mock()
        self.window._bind_copy_menu = Mock()
        observations = []

        def close_preview(attempt=0):
            windows = [child for child in root.winfo_children()
                       if isinstance(child, app.tk.Toplevel)]
            if (not windows or root.grab_current() is not windows[0]) and attempt < 100:
                root.after(10, lambda: close_preview(attempt + 1))
                return
            observations.append((len(windows), bool(windows) and root.grab_current() is windows[0],
                                 len(self.window._comparison_texts)))
            if windows:
                windows[0].destroy()

        def confirm(*args, **kwargs):
            if not observations:
                root.after(10, close_preview)
                return False
            return None

        with (patch("app.filedialog") as dialogs,
              patch.object(TextureCatalog, "load", return_value=self.imported),
              patch("app.messagebox") as messages,
              patch.object(self.window.catalog, "merge") as merge):
            dialogs.askopenfilename.return_value = "selected.json"
            messages.askyesnocancel.side_effect = confirm
            self.window.merge_database()
        self.assertEqual(observations, [(1, True, 1)])
        self.assertIsNone(root.grab_current())
        self.assertFalse(self.window._comparison_texts)
        merge.assert_not_called()

    def test_scan_started_during_confirmation_blocks_merge(self):
        with (patch("app.filedialog") as dialogs,
              patch.object(TextureCatalog, "load", return_value=self.imported),
              patch("app.messagebox") as messages,
              patch.object(self.window.catalog, "merge") as merge):
            dialogs.askopenfilename.return_value = "selected.json"
            def confirm(*args, **kwargs):
                self.window._scan_active = True
                return True
            messages.askyesnocancel.side_effect = confirm
            self.window.merge_database()
        merge.assert_not_called()
        messages.showinfo.assert_called_once()
        self.window.detail_vars["description"].set.assert_not_called()

    def test_confirm_does_not_modify_imported_database_or_texture_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            texture = root / "texture.png"
            texture.write_bytes(b"texture data")
            source = root / "source.json"
            TextureCatalog([{"game": "Game", "path": str(texture)}]).save(source)
            before_database = source.read_bytes()
            before_texture = texture.read_bytes()
            preview = Mock()
            preview.winfo_exists.return_value = False
            with (patch("app.filedialog") as dialogs, patch("app.messagebox") as messages,
                  patch.object(self.window, "_show_database_comparison", return_value=preview)):
                dialogs.askopenfilename.return_value = str(source)
                messages.askyesnocancel.side_effect = [False, True]
                self.window.merge_database()
            self.assertEqual(source.read_bytes(), before_database)
            self.assertEqual(texture.read_bytes(), before_texture)

    def test_merge_is_blocked_during_scan(self):
        self.window._scan_active = True
        with (patch("app.filedialog") as dialogs,
              patch("app.messagebox") as messages,
              patch.object(self.window.catalog, "merge", wraps=self.window.catalog.merge) as merge):
            self.window.merge_database()
        dialogs.askopenfilename.assert_not_called()
        messages.showinfo.assert_called_once()
        messages.askyesnocancel.assert_not_called()
        merge.assert_not_called()
        self.assertTrue(self.selection)
        self.window.detail_vars["description"].set.assert_not_called()

    def test_file_cancel_and_invalid_file_do_not_prompt_or_mutate(self):
        for filename in ("", "bad.json"):
            with self.subTest(filename=filename):
                before = copy.deepcopy(self.window.catalog.textures)
                with (patch("app.filedialog") as dialogs,
                      patch.object(TextureCatalog, "load", side_effect=ValueError("invalid")) as load,
                      patch("app.messagebox") as messages):
                    dialogs.askopenfilename.return_value = filename
                    self.window.merge_database()
                self.assertEqual(self.window.catalog.textures, before)
                self.assertTrue(self.selection)
                messages.askyesnocancel.assert_not_called()
                self.assertEqual(load.call_count, bool(filename))
                self.assertEqual(messages.showerror.call_count, bool(filename))


class BulkEditWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database_path = Path(self.temporary.name) / "catalog.ps2tdb"
        with app.SQLiteCatalog(self.database_path) as catalog:
            catalog.import_records([
                {
                    "id": f"texture-{index}",
                    "game": "Game",
                    "file_name": f"texture-{index}.png",
                    "description": "Original",
                }
                for index in range(3)
            ])

    def _run_worker(self, cancel=False):
        batches = queue.Queue(maxsize=3)
        batches.put(["texture-0", "texture-1", "texture-2"])
        batches.put(None)
        cancellation = threading.Event()
        if cancel:
            cancellation.set()
        results = queue.Queue(maxsize=1)
        progress = queue.Queue(maxsize=1)
        TextureDatabaseApp._bulk_edit_worker_run(
            str(self.database_path), batches, cancellation, results, progress,
            {"description": "Updated"}, None,
        )
        return results.get_nowait(), progress

    def test_bulk_edit_worker_commits_one_transaction_and_reports_result(self):
        (updated, error), progress = self._run_worker()

        self.assertIsNone(error)
        self.assertEqual(updated, 3)
        self.assertTrue(progress.empty())
        with app.SQLiteCatalog(self.database_path) as catalog:
            self.assertEqual(
                [catalog.get_texture(f"texture-{index}")["description"] for index in range(3)],
                ["Updated"] * 3,
            )

    def test_canceled_bulk_edit_rolls_back_without_partial_catalog_changes(self):
        (updated, error), _progress = self._run_worker(cancel=True)

        self.assertEqual(updated, 0)
        self.assertIsInstance(error, InterruptedError)
        with app.SQLiteCatalog(self.database_path) as catalog:
            self.assertEqual(
                [catalog.get_texture(f"texture-{index}")["description"] for index in range(3)],
                ["Original"] * 3,
            )

    def test_bulk_worker_result_supports_undo_redo_and_rejects_stale_undo(self):
        catalog = app.SQLiteCatalog(self.database_path)
        self.addCleanup(catalog.close)
        token = catalog.create_undo_capture(
            ("description",), texture_ids=("texture-0", "texture-1", "texture-2"),
        )
        captured_ids = list(catalog.undo_capture_texture_ids(token))
        batches = queue.Queue(maxsize=3)
        batches.put(captured_ids)
        batches.put(None)
        results = queue.Queue(maxsize=1)
        TextureDatabaseApp._bulk_edit_worker_run(
            str(self.database_path), batches, threading.Event(), results, queue.Queue(1),
            {"description": "Updated"}, None,
        )

        updated, error = results.get_nowait()
        self.assertIsNone(error)
        self.assertEqual(updated, 3)
        self.assertEqual(catalog.finalize_undo_capture(token), 3)
        self.assertEqual(catalog.apply_undo_capture(token, undo=True), 3)
        self.assertEqual(
            [catalog.get_texture(f"texture-{index}")["description"] for index in range(3)],
            ["Original"] * 3,
        )
        self.assertEqual(catalog.apply_undo_capture(token, undo=False), 3)
        catalog.update_textures_fields(["texture-0"], {"description": "Later edit"})
        with self.assertRaisesRegex(ValueError, "changed"):
            catalog.apply_undo_capture(token, undo=True)
        self.assertEqual(catalog.get_texture("texture-0")["description"], "Later edit")


class BackgroundScanTests(unittest.TestCase):
    def test_cover_requests_retry_when_request_queue_is_full(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._pcsx2_cover_directory = Path("/covers")
        window._cover_size = 48
        window._cover_thumbnail_generation = 2
        window._cover_thumbnail_pending = set()
        window._cover_thumbnail_deferred = {}
        window._cover_card_signatures = {}
        window._cover_thumbnail_requests = queue.Queue(maxsize=1)
        window._cover_thumbnail_results = queue.Queue()
        window._cover_thumbnail_requests.put(("older request",))
        window._cover_poll_scheduled = False
        window._browsing_game_library = False
        window.root = Mock()
        with (
            patch.object(window, "_ensure_game_cover_workers"),
            patch.object(app, "_schedule_owned_callback"),
        ):
            window._queue_game_cover_preview({"id": "game", "title": "Game"}, 2)
            self.assertIn("game", window._cover_thumbnail_deferred)
            self.assertIn("game", window._cover_thumbnail_pending)
            window._cover_thumbnail_requests.get_nowait()
            window._poll_game_cover_results()
        self.assertEqual(window._cover_thumbnail_requests.get_nowait()[:2], (2, "game"))
        self.assertFalse(window._cover_thumbnail_deferred)
        self.assertIn("game", window._cover_thumbnail_pending)

    def test_cover_workers_do_not_drop_results_when_queue_is_full(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._cover_thumbnail_workers = []
        window._cover_thumbnail_stop = threading.Event()
        window._cover_thumbnail_requests = queue.Queue()
        window._cover_thumbnail_results = queue.Queue(maxsize=1)
        window._cover_thumbnail_results.put(("existing",))
        window._cover_thumbnail_requests.put((1, "game", "", "", "", "/missing", 48))
        try:
            window._ensure_game_cover_workers()
            deadline = time.monotonic() + 2
            while window._cover_thumbnail_requests.qsize() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(window._cover_thumbnail_results.get(timeout=2), ("existing",))
            result = window._cover_thumbnail_results.get(timeout=2)
            self.assertEqual(result[:2], (1, "game"))
        finally:
            window._cover_thumbnail_stop.set()
            for worker in window._cover_thumbnail_workers:
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())

    def test_cover_diagnostics_accept_missing_serial_and_show_selected_profile(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        database.connection.execute.return_value.fetchone.return_value = {
            "title": "Game", "disc_serial": None, "executable_crc": None,
        }
        window._active_sqlite_catalog = Mock(return_value=database)
        window._game_overview_release_id = "release"
        window._pcsx2_cover_directory = Path("/missing/covers")
        window._pcsx2_selected_config = "/profile/PCSX2.ini"
        window.root = Mock()
        with patch("app.messagebox") as dialogs, patch(
            "app.cover_match_diagnostics", return_value="Directory unavailable",
        ) as diagnose:
            window._show_game_cover_diagnostics()
        diagnose.assert_called_once_with(Path("/missing/covers"), "Game", "", "")
        self.assertIn("/profile/PCSX2.ini", dialogs.showinfo.call_args.args[1])

    def setUp(self):
        self.window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        self.window.catalog = TextureCatalog([{
            "game": "Game", "path": "/old/grass.png", "sha256": "same",
            "description": "My curated grass description",
        }])
        self.window.root = Mock()
        self.window.table = Mock()
        self.window.table.selection.return_value = ()
        self.window.detail_vars = {}
        self.window.reference_vars = {}
        self.window.folder_picker = Mock()
        self.window.alpha_notes_text = Mock()
        self.window.path_label = Mock()
        self.window.file_status = Mock()
        self.window.scan_button = Mock()
        self.window.cancel_scan_button = Mock()
        self.window._scan_discoveries_button = Mock()
        self.window.scan_progress = Mock()
        self.window.status = Mock()
        self.window.refresh = Mock()
        self.window._scan_active = True
        self.window._scan_results = app.queue.Queue()
        self.window._scan_progress = app.queue.Queue()
        self.window._scan_cancel_event = app.threading.Event()
        self.window._undo_history = []
        self.window._saved_catalog_snapshot = self.window._catalog_snapshot()

    def test_catalog_scan_reports_progress_for_supported_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "texture.png").write_bytes(b"texture data")
            (root / "notes.txt").write_text("not a supported texture", encoding="utf-8")
            progress = []

            scanned = TextureCatalog()
            added, skipped = scanned.scan(
                root, "Game", progress_callback=progress.append
            )

        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual(progress, [1])

    def test_catalog_scan_observes_cancellation_before_import(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "texture.png").write_bytes(b"texture data")
            cancel_event = app.threading.Event()
            cancel_event.set()
            progress = []

            scanned = TextureCatalog()
            added, skipped = scanned.scan(
                root, "Game", progress_callback=progress.append,
                cancel_event=cancel_event,
            )

        self.assertEqual((added, skipped), (0, 0))
        self.assertEqual(progress, [])
        self.assertEqual(scanned.textures, [])

    def test_scan_results_preserve_curated_descriptions(self):
        scanned = TextureCatalog([{
            "game": "Game", "path": "/new/grass.png", "sha256": "same",
            "description": "World / grass", "folder": "World", "tags": ["plant"],
        }, {
            "game": "Game", "path": "/new/dirt.png", "sha256": "new",
            "description": "World / dirt", "folder": "World",
        }])
        self.window._scan_results.put((scanned, 1, None))

        dialog = SimpleNamespace(showinfo=Mock())
        with patch.object(app, "messagebox", dialog):
            self.window._poll_scan_result()

        self.assertEqual(len(self.window.catalog.textures), 2)
        grass = next(row for row in self.window.catalog.textures if row["sha256"] == "same")
        self.assertEqual(grass["description"], "My curated grass description")
        self.assertEqual(grass["tags"], ["plant"])
        self.assertEqual(self.window.catalog.folders, ["World"])
        self.assertFalse(self.window._scan_active)
        self.window.scan_button.configure.assert_called_once_with(state="normal")
        self.window.cancel_scan_button.configure.assert_called_once_with(state="disabled")
        self.window.scan_progress.stop.assert_called_once_with()
        self.window.refresh.assert_called_once_with()
        self.assertIn(
            "Added 1 new textures; updated 1 matching records",
            dialog.showinfo.call_args.args[1],
        )
        self.window.undo_catalog_change()
        self.assertEqual(len(self.window.catalog.textures), 1)
        self.assertEqual(self.window.catalog.textures[0]["description"], "My curated grass description")

    def test_scan_results_are_discarded_when_detail_draft_is_cancelled(self):
        scanned = TextureCatalog([{
            "game": "Game", "path": "/new/grass.png", "sha256": "new",
        }])
        self.window._scan_results.put((scanned, 0, None))
        self.window._confirm_detail_draft = Mock(return_value=False)
        original = copy.deepcopy(self.window.catalog.textures)

        self.window._poll_scan_result()

        self.assertEqual(self.window.catalog.textures, original)
        self.assertEqual(self.window._undo_history, [])
        self.window._confirm_detail_draft.assert_called_once_with()
        self.window.refresh.assert_not_called()
        self.window.status.set.assert_called_once_with(
            "Scan results discarded; texture detail edits were left unchanged."
        )

    def test_scan_errors_restore_controls_and_report_the_problem(self):
        self.window._scan_results.put((None, 0, ValueError("folder unavailable")))

        dialog = SimpleNamespace(showerror=Mock())
        with patch.object(app, "messagebox", dialog):
            self.window._poll_scan_result()

        self.assertFalse(self.window._scan_active)
        self.window.scan_button.configure.assert_called_once_with(state="normal")
        self.window.cancel_scan_button.configure.assert_called_once_with(state="disabled")
        self.window.scan_progress.stop.assert_called_once_with()
        self.window.status.set.assert_called_once_with("Could not scan folder: folder unavailable")
        dialog.showerror.assert_called_once()

    def test_integration_error_after_commit_is_not_reported_as_rollback(self):
        self.window._scan_phase = "integrating"
        self.window._scan_integration_progress = app.queue.Queue()
        self.window._scan_integration_results = app.queue.Queue()
        self.window._scan_progress_dialog = None
        self.window._monitor_import_batch = None
        self.window._scan_cancel_event.set()
        self.window._scan_integration_results.put(
            (None, 0, OSError("post-commit cleanup failed"), None)
        )
        with patch.object(app.messagebox, "showerror") as showerror:
            self.window._poll_scan_result()
        self.window.status.set.assert_called_once_with(
            "Could not add scan results: post-commit cleanup failed"
        )
        showerror.assert_called_once()

    def test_manual_cover_assignment_uses_selected_release_and_refreshes_artwork(self):
        release = {
            "id": "release-id", "title": "Example Game",
            "disc_serial": "SLUS-21306", "executable_crc": "AB12CD34",
            "region": "US", "revision": "1.00",
        }
        database = Mock()
        database.connection.execute.return_value.fetchone.return_value = release
        self.window._game_overview_release_id = "release-id"
        self.window._pcsx2_cover_directory = Path("/pcsx2/covers")
        self.window._game_overview_cover = Mock()
        self.window._cover_thumbnail_generation = 4
        self.window._cover_thumbnail_deferred = {}
        self.window._cover_card_labels = {}
        self.window._cover_card_images = {}
        self.window._cover_card_signatures = {}
        self.window._cover_thumbnail_pending = {"release-id"}
        self.window._game_library_dir_signature = ("old",)
        assigned = Path("/pcsx2/covers/SLUS-21306_AB12CD34.png")
        with (
            patch.object(self.window, "_active_sqlite_catalog", return_value=database),
            patch.object(
                app.filedialog, "askopenfilename", return_value="/tmp/selected-cover.png",
            ),
            patch.object(app, "assign_cover", return_value=assigned) as assign,
            patch.object(self.window, "_queue_game_cover_preview") as preview,
            patch.object(self.window, "_refresh_game_library_artwork") as refresh,
            patch.object(app.messagebox, "showinfo") as showinfo,
        ):
            self.window._assign_selected_game_cover()

        assign.assert_called_once_with(
            Path("/pcsx2/covers"), "SLUS-21306", "/tmp/selected-cover.png",
            crc="AB12CD34",
        )
        preview.assert_not_called()
        refresh.assert_called_once_with()
        showinfo.assert_called_once()

    def test_manual_cover_assignment_never_replaces_an_existing_cover(self):
        release = {
            "id": "release-id", "title": "Example Game",
            "disc_serial": "SLUS-21306", "executable_crc": "",
        }
        database = Mock()
        database.connection.execute.return_value.fetchone.return_value = release
        self.window._game_overview_release_id = "release-id"
        self.window._pcsx2_cover_directory = Path("/pcsx2/covers")
        with (
            patch.object(self.window, "_active_sqlite_catalog", return_value=database),
            patch.object(app.filedialog, "askopenfilename", return_value="/tmp/cover.jpg"),
            patch.object(app, "assign_cover", side_effect=FileExistsError("exists")),
            patch.object(self.window, "_refresh_game_library_artwork") as refresh,
            patch.object(app.messagebox, "showerror") as showerror,
        ):
            self.window._assign_selected_game_cover()

        refresh.assert_not_called()
        self.assertEqual(showerror.call_args.args[0], "Cover already exists")

    def test_stale_cover_thumbnail_does_not_clear_new_pending_request(self):
        self.window._cover_thumbnail_results = app.queue.Queue()
        self.window._cover_thumbnail_results.put(
            (4, "release-id", None, None, None)
        )
        self.window._cover_thumbnail_generation = 5
        self.window._cover_thumbnail_pending = {"release-id"}
        self.window._browsing_game_library = True
        self.window._cover_poll_scheduled = False
        with patch.object(app, "_schedule_owned_callback") as schedule:
            self.window._poll_game_cover_results()

        self.assertEqual(self.window._cover_thumbnail_pending, {"release-id"})
        schedule.assert_called_once()

    def test_cancelled_scan_discards_partial_results(self):
        scanned = TextureCatalog([{
            "game": "Game", "path": "/new/partial.png", "sha256": "partial",
        }])
        self.window._scan_cancel_event.set()
        self.window._scan_results.put((scanned, 0, None))
        original = [row.copy() for row in self.window.catalog.textures]

        self.window._poll_scan_result()

        self.assertEqual(self.window.catalog.textures, original)
        self.assertFalse(self.window.catalog.is_dirty)
        self.assertFalse(self.window._scan_active)
        self.window.refresh.assert_not_called()
        self.window.scan_button.configure.assert_called_once_with(state="normal")
        self.window.cancel_scan_button.configure.assert_called_once_with(state="disabled")
        self.window.scan_progress.stop.assert_called_once_with()
        self.window.status.set.assert_called_once_with(
            "Scan canceled. No scan results were added to the database."
        )

    def test_cancel_scan_sets_cooperative_event(self):
        self.window.cancel_scan()

        self.assertTrue(self.window._scan_cancel_event.is_set())
        self.window.cancel_scan_button.configure.assert_called_once_with(state="disabled")
        self.window.status.set.assert_called_once_with(
            "Canceling scan… The current file operation will finish first."
        )

    def test_database_replacement_is_blocked_until_scan_finishes(self):
        dialogs = SimpleNamespace(askopenfilename=Mock())
        messages = SimpleNamespace(showinfo=Mock())
        with patch.object(app, "filedialog", dialogs), patch.object(app, "messagebox", messages):
            self.window.open_database()

        dialogs.askopenfilename.assert_not_called()
        messages.showinfo.assert_called_once()

    def test_application_cannot_close_mid_scan(self):
        messages = SimpleNamespace(showinfo=Mock())
        with patch.object(app, "messagebox", messages):
            self.window.close()

        self.window.root.destroy.assert_not_called()
        messages.showinfo.assert_called_once()

    def test_scan_starts_a_daemon_worker_and_schedules_ui_polling(self):
        self.window._scan_active = False
        dialogs = SimpleNamespace(askdirectory=Mock(return_value="/textures"))
        prompts = SimpleNamespace(askstring=Mock(return_value="Example Game"))
        with (
            patch.object(app, "filedialog", dialogs),
            patch.object(app, "simpledialog", prompts),
            patch("app.threading.Thread") as thread_type,
        ):
            self.window.scan_folder()

        thread_type.assert_called_once()
        self.assertIs(
            thread_type.call_args.kwargs["target"],
            TextureDatabaseApp._scan_folder_worker_run,
        )
        self.assertEqual(
            thread_type.call_args.kwargs["kwargs"]["folder"], "/textures",
        )
        self.assertEqual(
            thread_type.call_args.kwargs["kwargs"]["game"], "Example Game",
        )
        self.assertNotIn("self", thread_type.call_args.kwargs["kwargs"])
        self.assertTrue(thread_type.call_args.kwargs["daemon"])
        thread_type.return_value.start.assert_called_once_with()
        self.window.root.after.assert_called_once()
        delay, callback = self.window.root.after.call_args.args
        self.assertEqual(delay, 100)
        self.assertTrue(callable(callback))
        self.assertTrue(self.window._scan_active)
        self.window.scan_button.configure.assert_called_once_with(state="disabled")
        self.window.cancel_scan_button.configure.assert_called_once_with(state="normal")
        self.window.scan_progress.start.assert_called_once_with(12)

    def test_scan_folder_uses_existing_configured_pcsx2_textures_directory(self):
        self.window._scan_active = False
        with tempfile.TemporaryDirectory() as temporary:
            self.window._pcsx2_texture_directory = Path(temporary)
            dialogs = SimpleNamespace(askdirectory=Mock(return_value="/textures"))
            prompts = SimpleNamespace(askstring=Mock(return_value="Example Game"))
            with (
                patch.object(app, "filedialog", dialogs),
                patch.object(app, "simpledialog", prompts),
                patch("app.threading.Thread") as thread_type,
            ):
                self.window.scan_folder()
            self.assertEqual(
                dialogs.askdirectory.call_args.kwargs["initialdir"], temporary,
            )
            thread_type.return_value.start.assert_called_once_with()

    def test_scan_folder_falls_back_to_recent_directory_and_remembers_selection(self):
        self.window._scan_active = False
        with tempfile.TemporaryDirectory() as temporary:
            self.window._pcsx2_texture_directory = None
            self.window._recent_local_locations = [temporary]
            dialogs = SimpleNamespace(askdirectory=Mock(return_value="/textures"))
            prompts = SimpleNamespace(askstring=Mock(return_value="Example Game"))
            with (
                patch.object(app, "filedialog", dialogs),
                patch.object(app, "simpledialog", prompts),
                patch("app.threading.Thread") as thread_type,
            ):
                self.window.scan_folder()
            self.assertEqual(
                dialogs.askdirectory.call_args.kwargs["initialdir"], temporary,
            )
            self.assertEqual(self.window._recent_local_locations[0], "/textures")
            thread_type.return_value.start.assert_called_once_with()

    def test_guided_first_scan_uses_validated_folder_without_prompts(self):
        self.window._scan_active = False
        with tempfile.TemporaryDirectory() as temporary:
            with (
                patch.object(self.window, "_confirm_detail_draft", return_value=True),
                patch.object(self.window, "_title_suggestions", return_value=[]),
                patch.object(app, "filedialog") as dialogs,
                patch.object(app, "simpledialog") as prompts,
                patch("app.threading.Thread") as thread_type,
            ):
                self.window.scan_folder(folder=temporary, game=app.AUTO_DETECT_GAME)
        dialogs.askdirectory.assert_not_called()
        prompts.askstring.assert_not_called()
        thread_type.assert_called_once()
        self.assertIs(
            thread_type.call_args.kwargs["target"],
            TextureDatabaseApp._scan_folder_worker_run,
        )
        self.assertEqual(
            thread_type.call_args.kwargs["kwargs"]["folder"], temporary,
        )
        self.assertEqual(
            thread_type.call_args.kwargs["kwargs"]["game"], app.AUTO_DETECT_GAME,
        )
        thread_type.return_value.start.assert_called_once_with()

    def test_guided_first_scan_rejects_a_folder_that_disappeared(self):
        self.window._scan_active = False
        messages = SimpleNamespace(showerror=Mock())
        with (
            patch.object(self.window, "_confirm_detail_draft", return_value=True),
            patch.object(app, "messagebox", messages),
            patch("app.threading.Thread") as thread_type,
        ):
            self.window.scan_folder(folder="/missing/texture-folder", game="")
        messages.showerror.assert_called_once()
        thread_type.assert_not_called()


class ReviewCenterCountTests(unittest.TestCase):
    def test_review_counts_use_existing_bounded_sqlite_queries(self):
        catalog = Mock()
        catalog.query_page.side_effect = [([], 18), ([], 3), ([], 2)]
        catalog.catalog_correction_page.return_value = ([], 5)
        catalog.query_image_content_suggestions.return_value = {"count": 7}
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._folder_classification_rules = [{"name": "Dump", "source_kind": "dump"}]

        self.assertEqual(
            window._review_center_fetch_counts(catalog),
            {
                "documentation": 18, "unconfirmed": 3, "corrections": 5,
                "image_content": 7,
                "missing_image": 2, "pending_evidence": 10,
            },
        )

        self.assertEqual(
            [call.kwargs["review_missing"] for call in catalog.query_page.call_args_list],
            [
                ("name", "description", "category", "entity", "role"),
                ("confirmation",),
                ("local_image",),
            ],
        )
        self.assertTrue(all(
            call.kwargs["limit"] == 1 for call in catalog.query_page.call_args_list
        ))
        catalog.catalog_correction_page.assert_called_once_with(
            query="", correction_filter="all",
            folder_rules=window._folder_classification_rules, limit=1, offset=0,
        )
        catalog.query_image_content_suggestions.assert_called_once_with(
            status="suggested", limit=1,
        )

    def test_image_content_review_page_keeps_category_display_and_evidence(self):
        catalog = Mock()
        item = {
            "texture_id": "image-item", "category_id": "builtin:environment",
            "category_name": "Environment", "confidence": 0.72,
            "evidence": ["Alpha and color evidence"], "status": "suggested",
        }
        catalog.query_image_content_suggestions.return_value = {
            "rows": [item], "count": 1,
        }
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)

        rows, count = window._review_center_fetch_source(
            catalog, "image_content", "trees", 25, 0,
        )

        self.assertEqual(count, 1)
        self.assertEqual(rows[0]["id"], "image-item")
        self.assertEqual(rows[0]["category_name"], "Environment")
        self.assertEqual(rows[0]["review_source"], "image_content")
        catalog.query_image_content_suggestions.assert_called_once_with(
            status="suggested", query="trees", offset=0, limit=25,
        )

    def test_review_counts_are_unavailable_without_sqlite_catalog(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._active_sqlite_catalog = Mock(return_value=None)
        window._review_center_count_vars = {
            key: Mock() for key in (
                "documentation", "unconfirmed", "corrections", "image_content",
            )
        }
        window.status = Mock()

        window._refresh_review_center_counts()

        for value in window._review_center_count_vars.values():
            value.set.assert_called_once_with("—")
        self.assertIn("open a SQLite catalog", window.status.set.call_args.args[0])

    def test_review_counts_are_discarded_after_catalog_switch(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        database.filename = "catalog.sqlite"
        database.connection.total_changes = 5
        database.connection.execute.return_value.fetchone.return_value = (2,)
        reader = Mock()
        window._active_sqlite_catalog = Mock(return_value=object())
        window._sqlite_background_tasks = []
        window._review_center_count_task = None
        window._review_center_catalog_marker = (
            TextureDatabaseApp._review_center_catalog_marker
        )
        window.root = object()
        callbacks = []
        finished = Mock()

        with (
            patch.object(app.SQLiteCatalog, "open_reader", return_value=nullcontext(reader)),
            patch(
                "app._schedule_owned_callback",
                side_effect=lambda _owner, _delay, callback: callbacks.append(callback),
            ),
        ):
            window._review_center_run_reader(
                "review_center_counts", database, Mock(return_value="counts"), finished,
            )
            task = window._review_center_count_task
            task["thread"].join(timeout=3)
            self.assertFalse(task["thread"].is_alive())
            callbacks.pop(0)()

        self.assertIsNone(finished.call_args.args[0])
        self.assertIn("active catalog changed", str(finished.call_args.args[1]))


class ReviewCenterQueueTests(unittest.TestCase):
    def test_all_queue_keeps_missing_preferred_image_sources_disjoint(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._folder_classification_rules = ()
        alternate = {"id": "alternate", "file_name": "alternate.png"}
        unavailable = {"id": "unavailable", "file_name": "unavailable.png"}

        class Catalog:
            connection = Mock()

            def query_image_content_suggestions(self, **_kwargs):
                return {"rows": [], "count": 0}

            def scan_recognition_review_page(self, **_kwargs):
                return [], 0

            def catalog_correction_page(self, **_kwargs):
                return [], 0

            def duplicate_target_page(self, **_kwargs):
                return [], 0

            def query_page(self, *, review_missing=(), missing_serial_only=False, **_kwargs):
                if missing_serial_only or review_missing == ("confirmation",):
                    return [], 0
                if review_missing == ("name", "description", "category", "entity", "role"):
                    return [], 0
                if review_missing == ("no_available_version",):
                    return [unavailable], 1
                if review_missing == ("alternate_available_version",):
                    return [alternate], 1
                if review_missing == ("lod_review",):
                    return [], 0
                raise AssertionError(f"Unexpected review filters: {review_missing}")

        with patch(
            "conflict_review.ConflictReviewStore.candidates_page",
            return_value=([], 0),
        ):
            rows, total = window._review_center_page(
                Catalog(), "all", "", limit=10, offset=0,
            )

        self.assertEqual(total, 2)
        self.assertEqual(
            [(row["review_source"], row["id"]) for row in rows],
            [("no_local_versions", "unavailable"),
             ("alternate_versions", "alternate")],
        )

    def test_review_center_fetches_searchable_conflict_pages(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        candidate = {
            "representative_id": "texture-id", "target": "target-id",
            "target_filename": "texture.png", "version_count": 2,
        }
        with patch(
            "conflict_review.ConflictReviewStore.candidates_page",
            return_value=([candidate], 1),
        ) as candidates_page:
            rows, total = window._review_center_fetch_source(
                database, "conflicts", "target-id", 25, 50,
            )

        candidates_page.assert_called_once_with(
            database.connection, search="target-id", limit=25, offset=50,
        )
        self.assertEqual((total, rows[0]["id"], rows[0]["pcsx2_identifier"]),
                         (1, "texture-id", "target-id"))

    def test_loading_review_queue_disables_stale_item_actions(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._review_center_cancel_task = Mock()
        window._active_sqlite_catalog = Mock(return_value=None)
        window._review_center_rows = {"old-row": {}}
        window._review_center_table = Mock()
        window._review_center_table.get_children.return_value = ()
        window._review_center_detail = Mock()
        window._review_center_queue_status = Mock()
        window._review_center_previous_button = Mock()
        window._review_center_next_button = Mock()
        window._cancel_thumbnail_requests = Mock()
        window._set_preview_canvas_text = Mock()
        window._review_center_preview = Mock()
        action_names = (
            "_review_center_mark_suggestion_button",
            "_review_center_use_folder_source_button",
            "_review_center_confirm_button", "_review_center_reject_button",
            "_review_center_open_button", "_review_center_versions_button",
            "_review_center_document_selected_button", "_review_center_item_lod_button",
            "_review_center_assign_serial_button", "_review_center_relink_button",
            "_review_center_duplicate_button", "_review_center_conflict_button",
            "_review_center_reconsider_button",
        )
        for name in action_names:
            setattr(window, name, Mock())

        window._review_center_table.selection.return_value = ()
        window._review_center_load_page()

        self.assertEqual(window._review_center_rows, {})
        for name in action_names:
            getattr(window, name).configure.assert_called_once_with(state="disabled")

    def test_review_center_fetches_duplicate_targets_as_searchable_pages(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        candidate = {
            "representative_id": "duplicate",
            "pcsx2_identifier": "target-id",
            "filename_key": "target",
            "record_count": 2,
        }
        database.duplicate_target_page.return_value = ([candidate], 1)

        rows, total = window._review_center_fetch_source(
            database, "duplicate_targets", "target-id", 25, 50,
        )

        database.duplicate_target_page.assert_called_once_with(
            query="target-id", limit=25, offset=50,
        )
        self.assertEqual((total, rows[0]["id"]), (1, "duplicate"))

    def test_review_center_routes_serial_and_file_actions_to_selected_records(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        database.connection.execute.return_value.fetchone.return_value = {
            "title": "Serial-less release", "disc_serial": "",
        }
        window._active_sqlite_catalog = Mock(return_value=database)
        window._review_center_database = database
        window._review_center_selected_row = Mock(return_value={
            "id": "serial-texture", "game_id": "release",
            "review_source": "missing_serial",
        })
        window.assign_game_serial = Mock()
        window._review_center_assign_serial()
        window.assign_game_serial.assert_called_once_with(
            identity=("name", "Serial-less release"),
        )

        window._review_center_selected_row.return_value = {
            "id": "missing-texture", "review_source": "alternate_versions",
        }
        window.relink_file = Mock()
        window._review_center_relink_file()
        window.relink_file.assert_called_once_with(texture_id="missing-texture")

    def test_encyclopedia_version_review_uses_selected_collection_texture(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        window.root = object()
        window._active_sqlite_catalog = Mock(return_value=database)
        window._encyclopedia_collection = Mock()
        window._encyclopedia_collection.selection.return_value = ("linked-texture",)
        window._encyclopedia_collection_rows = {
            "linked-texture": {"id": "linked-texture"},
        }

        with patch.object(app, "FileVersionReviewWindow", create=True) as review_window:
            window._encyclopedia_review_selected_versions()

        review_window.assert_called_once_with(
            window.root, database, "linked-texture",
        )

    def test_encyclopedia_version_and_lod_reviews_require_a_current_selection(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window.root = object()
        window._active_sqlite_catalog = Mock(return_value=Mock())
        window._encyclopedia_collection = Mock()
        window._encyclopedia_collection.selection.return_value = ("removed-row",)
        window._encyclopedia_collection_rows = {}
        window.open_lod_review = Mock()

        showinfo = Mock()
        with (
            patch.object(app, "FileVersionReviewWindow", create=True) as review_window,
            patch.object(
                app, "messagebox", SimpleNamespace(showinfo=showinfo),
                create=True,
            ),
        ):
            window._encyclopedia_review_selected_versions()
            window._encyclopedia_compare_selected_lods()

        review_window.assert_not_called()
        window.open_lod_review.assert_not_called()
        self.assertEqual(showinfo.call_count, 2)

    def test_encyclopedia_lod_review_uses_selected_collection_texture(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._encyclopedia_collection = Mock()
        window._encyclopedia_collection.selection.return_value = ("linked-texture",)
        window._encyclopedia_collection_rows = {
            "linked-texture": {"id": "linked-texture"},
        }
        window.open_lod_review = Mock()

        window._encyclopedia_compare_selected_lods()

        window.open_lod_review.assert_called_once_with("linked-texture")

    def test_standard_treeview_copy_bindings_route_menu_and_selection_once(self):
        class Treeview:
            def __init__(self):
                self.bindings = {}

            def bind(self, sequence, callback, *, add):
                self.bindings.setdefault(sequence, []).append(callback)

        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._treeview_context_menu = Mock(return_value="break")
        window._copy_treeview_selection = Mock(return_value="break")
        tree = Treeview()
        window._review_center_table = tree
        event = SimpleNamespace(widget=tree)

        with patch("app.ttk", SimpleNamespace(Treeview=Treeview)):
            window._bind_copy_menu(window._review_center_table)

        self.assertEqual(set(tree.bindings), {
            "<Button-3>", "<Button-2>", "<Control-1>",
            "<Control-c>", "<Command-c>",
        })
        for sequence, callbacks in tree.bindings.items():
            self.assertEqual(len(callbacks), 1)
            self.assertEqual(callbacks[0](event), "break")
        self.assertEqual(window._treeview_context_menu.call_count, 3)
        self.assertEqual(window._copy_treeview_selection.call_count, 2)
        window._copy_treeview_selection.assert_called_with(tree)

    def test_lod_review_uses_selected_semantic_texture_before_gallery_selection(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        window._active_sqlite_catalog = Mock(return_value=database)
        window._review_center_database = database
        window._review_center_selected_row = Mock(return_value={
            "id": "semantic-texture", "texture_id": "semantic-texture",
            "review_source": "semantic",
        })
        window._selected_texture_ids = {"gallery-texture"}
        window.open_lod_review = Mock()

        window._review_center_open_lod()

        window.open_lod_review.assert_called_once_with("semantic-texture")

    def test_lod_review_falls_back_to_gallery_selection_when_queue_is_empty(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._review_center_selected_row = Mock(return_value=None)
        window._selected_texture_ids = set()
        window._gallery_selection = {"gallery-texture"}
        window.open_lod_review = Mock()

        window._review_center_open_lod()

        window.open_lod_review.assert_called_once_with("gallery-texture")

    def test_review_center_opens_versions_for_the_selected_catalog_record(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        window.root = object()
        window._active_sqlite_catalog = Mock(return_value=database)
        window._review_center_database = database
        window._review_center_selected_row = Mock(return_value={
            "id": "review-texture",
        })

        with patch.object(app, "FileVersionReviewWindow", create=True) as review_window:
            window._review_center_open_versions()

        self.assertEqual(
            review_window.call_args.args, (window.root, database, "review-texture"),
        )
        self.assertTrue(callable(review_window.call_args.kwargs["classification_callback"]))

    def test_monitoring_event_opens_versions_only_for_its_current_catalog(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        window.root = object()
        window._monitor_workspace = {
            "database": database, "texture_id": "monitored-texture",
        }
        window._active_sqlite_catalog = Mock(return_value=database)
        window._update_monitor_details = Mock()

        with patch.object(app, "FileVersionReviewWindow", create=True) as review_window:
            window._open_monitored_versions()

        review_window.assert_called_once_with(
            window.root, database, "monitored-texture",
        )
        window._active_sqlite_catalog.return_value = Mock()
        with patch.object(app, "FileVersionReviewWindow", create=True) as review_window:
            window._open_monitored_versions()
        review_window.assert_not_called()

    def test_semantic_page_passes_search_to_database_and_keeps_empty_cursor(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        catalog = Mock()
        window._active_sqlite_catalog = Mock(return_value=catalog)
        for name in (
            "_review_center_table", "_review_center_detail",
            "_review_center_mark_suggestion_button", "_review_center_use_folder_source_button",
            "_review_center_confirm_button", "_review_center_reject_button",
            "_review_center_open_button", "_review_center_preview",
            "_review_center_versions_button",
            "_review_center_document_selected_button", "_review_center_item_lod_button",
            "_review_center_assign_serial_button", "_review_center_relink_button",
            "_review_center_duplicate_button", "_review_center_conflict_button",
            "_review_center_reconsider_button",
            "_review_center_previous_button", "_review_center_next_button",
            "_review_center_queue_status",
        ):
            setattr(window, name, Mock())
        window._review_center_rows = {}
        window._review_center_table.get_children.return_value = ()
        window._cancel_thumbnail_requests = Mock()
        window._set_preview_canvas_text = Mock()
        window._review_center_filter = Mock()
        window._review_center_filter.get.return_value = "Folder category suggestions"
        window._review_center_page_size = Mock()
        window._review_center_page_size.get.return_value = "25"
        window._review_center_search = Mock()
        window._review_center_search.get.return_value = "portrait"
        window._review_center_semantic_root = Mock()
        window._review_center_semantic_root.get.return_value = "scanned-root"
        window._review_center_semantic_cursor_stack = [None]
        window._review_center_offset = 0
        window._semantic_folder_rules = []
        window._review_center_display_semantic_page = Mock()
        reader = Mock()
        cursor = ("path-key", "version-id")
        reader.semantic_folder_suggestions_page.return_value = ([], cursor)
        reader.categories.return_value = []
        window._review_center_run_reader = Mock(
            side_effect=lambda _kind, _database, fetch, display:
                display(fetch(reader), None)
        )

        window._review_center_table.selection.return_value = ()
        window._review_center_load_page()

        reader.semantic_folder_suggestions_page.assert_called_once_with(
            "scanned-root", cursor=None, limit=25, rules=(), query="portrait",
        )
        window._review_center_display_semantic_page.assert_called_once_with(
            catalog, [], cursor, {}, "portrait",
        )
        reader.semantic_folder_suggestion_count.assert_not_called()

    def test_semantic_count_runs_only_through_background_count_operation(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        catalog = Mock()
        window._active_sqlite_catalog = Mock(return_value=catalog)
        window._review_center_filter = Mock()
        window._review_center_filter.get.return_value = "Folder category suggestions"
        window._review_center_semantic_root = Mock()
        window._review_center_semantic_root.get.return_value = "scanned-root"
        window._review_center_search = Mock()
        window._review_center_search.get.return_value = "portrait"
        window._semantic_folder_rules = [{"name": "Characters"}]
        window._review_center_queue_status = Mock()
        window._review_center_run_reader = Mock()

        window._refresh_review_center_counts()

        catalog.semantic_folder_suggestion_count.assert_not_called()
        call = window._review_center_run_reader.call_args
        self.assertEqual(call.args[:2], ("review_center_counts", catalog))
        reader = Mock()
        reader.semantic_folder_suggestion_count.return_value = 42
        self.assertEqual(call.args[2](reader), 42)
        reader.semantic_folder_suggestion_count.assert_called_once_with(
            "scanned-root", rules=({"name": "Characters"},), query="portrait",
            cancel_event=call.kwargs["cancel_event"],
        )
        call.args[3](42, None)
        self.assertIn("42 matching", window._review_center_queue_status.set.call_args.args[0])

    def test_semantic_count_cancellation_signals_event_and_interrupts_reader(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        event = threading.Event()
        connection = Mock()
        task = {"closed": False, "cancel_event": event, "connection": connection}
        window._review_center_count_task = task

        window._review_center_cancel_task("_review_center_count_task")

        self.assertTrue(event.is_set())
        self.assertTrue(task["closed"])
        connection.interrupt.assert_called_once_with()
        self.assertIsNone(window._review_center_count_task)

    def test_catalog_shutdown_cancels_semantic_count_between_keyset_batches(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        event = threading.Event()
        connection = Mock()
        task = {
            "kind": "review_center_counts", "filename": "catalog.sqlite",
            "closed": False, "cancel_event": event, "connection": connection,
        }
        window._sqlite_background_tasks = [task]

        window._stop_sqlite_background_tasks()

        self.assertTrue(event.is_set())
        self.assertTrue(task["closed"])
        connection.interrupt.assert_called_once_with()

    def test_empty_semantic_batch_keeps_next_navigation_and_explains_search(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._review_center_rows = {}
        window._review_center_semantic_cursor_stack = [None]
        window._review_center_queue_status = Mock()
        window._review_center_previous_button = Mock()
        window._review_center_next_button = Mock()
        window._review_center_refresh_history_buttons = Mock()
        cursor = ("path-key", "version-id")

        window._review_center_display_semantic_page(
            Mock(), [], cursor, {}, "portrait",
        )

        window._review_center_next_button.configure.assert_called_once_with(state="normal")
        self.assertEqual(window._review_center_semantic_next_cursor, cursor)
        self.assertIn(
            "later matching rows remain",
            window._review_center_queue_status.set.call_args.args[0],
        )

    class Catalog:
        def __init__(self):
            self.calls = []
            self.rows = {
                "documentation": [
                    {"id": "doc-1", "game": "A", "game_serial": "S1",
                     "file_name": "a.png", "path": "/local/a.png"},
                    {"id": "doc-2", "game": "B", "game_serial": "S2",
                     "file_name": "b.png", "path": "/local/b.png"},
                ],
                "unconfirmed": [
                    {"id": "unc-1", "game": "C", "game_serial": "S3",
                     "file_name": "c.png", "path": "/local/c.png"},
                ],
                "corrections": [
                    {"id": "cor-1", "game": "D", "game_serial": "S4",
                     "pcsx2_filename": "d.png", "folder": "Dump",
                     "generated_description_match": True},
                    {"id": "cor-2", "game": "E", "game_serial": "S5",
                     "pcsx2_filename": "e.png", "folder": "Replacement",
                     "suggested_source_kind": "replacement"},
                ],
            }
            self.connection = Mock()

        def query_page(
            self, *, review_missing, query, limit, offset,
            missing_serial_only=False, **_kwargs,
        ):
            if missing_serial_only or review_missing in (
                ("local_image",), ("no_available_version",),
                ("alternate_available_version",), ("lod_review",),
            ):
                return [], 0
            source = "unconfirmed" if review_missing == ("confirmation",) else "documentation"
            self.calls.append((source, query, limit, offset))
            rows = self.rows[source]
            return rows[offset:offset + limit], len(rows)

        def catalog_correction_page(self, *, query, correction_filter, folder_rules,
                                    limit, offset):
            self.calls.append(("corrections", query, limit, offset, correction_filter))
            rows = self.rows["corrections"]
            return rows[offset:offset + limit], len(rows)

        def query_image_content_suggestions(self, *, status, query, offset, limit):
            return {"rows": [], "count": 0}

        def scan_recognition_review_page(self, **_kwargs):
            return [], 0

        def duplicate_target_page(self, *, query, limit, offset):
            self.calls.append(("duplicate_targets", query, limit, offset))
            return [], 0

    def setUp(self):
        self.window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        self.window._folder_classification_rules = [{"name": "Dump"}]

    def test_all_review_types_are_source_ordered_and_page_bounded(self):
        catalog = self.Catalog()

        with patch(
            "conflict_review.ConflictReviewStore.candidates_page",
            return_value=([], 0),
        ):
            rows, total = self.window._review_center_page(
                catalog, "all", "needle", limit=3, offset=1,
            )

        self.assertEqual(total, 5)
        self.assertEqual(
            [(row["review_source"], row["id"]) for row in rows],
            [
                ("documentation", "doc-2"),
                ("unconfirmed", "unc-1"),
                ("corrections", "cor-1"),
            ],
        )
        self.assertTrue(all(call[1] == "needle" for call in catalog.calls))
        self.assertTrue(all(call[2] <= 3 for call in catalog.calls))
        self.assertEqual(
            [call[0] for call in catalog.calls[:3]],
            ["documentation", "unconfirmed", "corrections"],
        )

    def test_source_filter_uses_the_matching_paged_review_model(self):
        catalog = self.Catalog()

        rows, total = self.window._review_center_page(
            catalog, "corrections", "find me", limit=1, offset=1,
        )

        self.assertEqual(total, 2)
        self.assertEqual([row["id"] for row in rows], ["cor-2"])
        self.assertEqual(
            catalog.calls,
            [("corrections", "find me", 1, 1, "all")],
        )

    def test_correction_decision_uses_catalog_capture_for_existing_undo(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        catalog = Mock()
        catalog.filename = ":memory:"
        catalog.create_catalog_undo_capture.return_value = "capture"
        catalog.apply_catalog_corrections.return_value = 1
        connection = Mock()
        connection.execute.return_value.fetchone.return_value = {
            "folder": "Dumps/Characters", "pcsx2_filename": "texture.png",
            "suggested": "dump",
        }
        catalog.transaction.return_value = nullcontext(connection)
        window._active_sqlite_catalog = Mock(return_value=catalog)
        window._review_center_database = catalog
        window._review_center_selected_row = Mock(return_value={
            "id": "correction-1", "review_source": "corrections",
            "generated_description_match": True,
            "folder": "Dumps/Characters", "pcsx2_filename": "texture.png",
        })
        window.root = object()
        window._push_sqlite_catalog_capture = Mock(return_value=True)
        window.refresh = Mock()
        window._review_center_load_page = Mock()
        window._review_center_queue_status = Mock()

        with patch("app.messagebox") as dialogs:
            dialogs.askyesno.return_value = True
            window._review_center_apply_correction("description")

        catalog.transaction.assert_called_once_with()
        self.assertIn("catalog_suggest_source_kind", connection.execute.call_args.args[0])
        self.assertEqual(connection.execute.call_args.args[1], ("[]", "correction-1"))
        catalog.apply_catalog_corrections.assert_called_once_with([{
            "texture_id": "correction-1", "mark_generated_description": True,
        }])
        window._push_sqlite_catalog_capture.assert_called_once_with(
            "Review catalog correction", "capture",
        )
        window._review_center_load_page.assert_called_once_with()

    def test_correction_rejection_persists_exact_selected_evidence(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        catalog = Mock()
        catalog.filename = ":memory:"
        catalog.create_catalog_undo_capture.return_value = "capture"
        catalog.reject_catalog_corrections.return_value = 1
        connection = Mock()
        connection.execute.return_value.fetchone.return_value = {
            "folder": "Dumps/Characters", "pcsx2_filename": "texture.png",
            "suggested": "dump",
        }
        catalog.transaction.return_value = nullcontext(connection)
        window._active_sqlite_catalog = Mock(return_value=catalog)
        window._review_center_database = catalog
        row = {
            "id": "correction-1", "review_source": "corrections",
            "generated_description_match": True,
            "metadata": {},
            "description_evidence_signature": "description-evidence",
            "source_evidence_signature": "source-evidence",
            "suggested_source_kind": "dump",
            "source_kind": "",
            "folder": "Dumps/Characters",
            "pcsx2_filename": "texture.png",
        }
        window._review_center_selected_row = Mock(return_value=row)
        window.root = object()
        window._push_sqlite_catalog_capture = Mock(return_value=True)
        window.refresh = Mock()
        window._review_center_load_page = Mock()
        window._review_center_queue_status = Mock()

        with patch("app.messagebox") as dialogs:
            dialogs.askyesno.return_value = True
            window._review_center_apply_correction("reject", [row])

        catalog.reject_catalog_corrections.assert_called_once_with(
            [{
                "texture_id": "correction-1",
                "evidence_signatures": {
                    "description": "description-evidence",
                    "source": "source-evidence",
                },
            }],
            folder_rules=[],
        )
        window._push_sqlite_catalog_capture.assert_called_once_with(
            "Review catalog correction", "capture",
        )

    def test_undo_action_routes_through_existing_catalog_undo_history(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._sqlite_undo_history = [("sqlite catalog", "review", {}, {})]
        window.undo_catalog_change = Mock()
        window._review_center_reset_page = Mock()

        window._review_center_undo()

        window.undo_catalog_change.assert_called_once_with()
        window._review_center_reset_page.assert_called_once_with()

    def test_folder_suggestion_confirm_and_reject_use_persistent_undo_capture(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        catalog = Mock()
        catalog.filename = ":memory:"
        catalog.create_catalog_undo_capture.return_value = "capture"
        catalog.accept_semantic_folder_suggestions.return_value = 1
        catalog.reject_semantic_folder_suggestions.return_value = 1
        suggestion = {
            "id": "texture-a", "review_source": "semantic",
            "texture_id": "texture-a", "version_id": "version-a",
            "category_id": "builtin:objects", "path_key": "local-key",
            "folder_component": "Objects",
        }
        window._active_sqlite_catalog = Mock(return_value=catalog)
        window._review_center_database = catalog
        window._review_center_selected_rows = Mock(return_value=[suggestion])
        window._push_sqlite_catalog_capture = Mock(return_value=True)
        window._review_center_load_page = Mock()
        window._review_center_semantic_cursor_stack = [None]
        window._review_center_semantic_next_cursor = None
        window._review_center_semantic_root = Mock()
        window._review_center_semantic_root.get.return_value = ""
        window._review_center_search = Mock()
        window._review_center_search.get.return_value = ""
        window._review_center_queue_status = Mock()
        window.refresh = Mock()
        window.root = object()

        with patch("app.messagebox") as dialogs:
            dialogs.askyesno.return_value = True
            for decision, method in (
                ("confirm", catalog.accept_semantic_folder_suggestions),
                ("reject", catalog.reject_semantic_folder_suggestions),
            ):
                window._review_center_apply_semantic_decision(decision)
                method.assert_called_once_with([suggestion])
                window._push_sqlite_catalog_capture.assert_called_with(
                    f"{decision.title()} folder category suggestions", "capture",
                )
                catalog.create_catalog_undo_capture.assert_called()

    def test_file_backed_review_reader_runs_off_thread_and_returns_on_poll(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        database.filename = "catalog.sqlite"
        database.connection.total_changes = 5
        database.connection.execute.return_value.fetchone.return_value = (2,)
        reader = Mock()
        window._active_sqlite_catalog = Mock(return_value=database)
        window._sqlite_background_tasks = []
        window._review_center_query_task = None
        window._review_center_catalog_marker = (
            TextureDatabaseApp._review_center_catalog_marker
        )
        window.root = object()
        main_thread = threading.current_thread()
        worker_thread = []
        callback_holder = []
        finished = Mock()
        operation = Mock(side_effect=lambda _reader: (
            worker_thread.append(threading.current_thread()) or "page"
        ))

        def schedule(_owner, _delay, callback):
            callback_holder.append(callback)
            return "after"

        with (
            patch.object(app.SQLiteCatalog, "open_reader", return_value=nullcontext(reader)),
            patch("app._schedule_owned_callback", side_effect=schedule),
        ):
            window._review_center_run_reader(
                "review_center_queue", database, operation, finished,
            )
            task = window._review_center_query_task
            task["thread"].join(timeout=3)
            self.assertFalse(task["thread"].is_alive())
            callback_holder.pop(0)()

        self.assertIsNot(worker_thread[0], main_thread)
        self.assertEqual(finished.call_args.args[0], "page")
        self.assertIsNone(finished.call_args.args[1])
        operation.assert_called_once()

    def test_in_memory_review_reader_refuses_to_query_on_ui_thread(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        database.filename = ":memory:"
        database.connection.total_changes = 0
        database.connection.execute.return_value.fetchone.return_value = (0,)
        window._review_center_query_task = None
        operation = Mock()
        finished = Mock()

        window._review_center_run_reader(
            "review_center_queue", database, operation, finished,
        )

        operation.assert_not_called()
        self.assertIn("file-backed SQLite", str(finished.call_args.args[1]))


class DuplicateTargetMergeActionTests(unittest.TestCase):
    def test_merge_uses_undo_capture_and_refreshes_existing_history(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        database.create_catalog_undo_capture.return_value = "merge-capture"
        database.consolidate_duplicate_target_records.return_value = {
            "keeper_id": "keeper", "merged_records": 1, "moved_versions": 2,
            "preserved_revisions": 3,
        }
        window._active_sqlite_catalog = Mock(return_value=database)
        window._push_sqlite_catalog_capture = Mock(return_value=True)
        window.refresh = Mock()

        summary = window._apply_duplicate_target_merge(
            database, "keeper", ["source"], {"description": "source"},
        )

        self.assertEqual(summary["merged_records"], 1)
        database.consolidate_duplicate_target_records.assert_called_once_with(
            "keeper", ["source"], conflict_choices={"description": "source"},
        )
        window._push_sqlite_catalog_capture.assert_called_once_with(
            "Consolidate duplicate replacement targets", "merge-capture",
        )
        window.refresh.assert_called_once_with()

    def test_failed_duplicate_merge_discards_capture_without_history(self):
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        database = Mock()
        database.create_catalog_undo_capture.return_value = "merge-capture"
        database.consolidate_duplicate_target_records.side_effect = ValueError("stale")
        window._active_sqlite_catalog = Mock(return_value=database)
        window._push_sqlite_catalog_capture = Mock()
        window.refresh = Mock()

        with self.assertRaisesRegex(ValueError, "stale"):
            window._apply_duplicate_target_merge(
                database, "keeper", ["source"], {},
            )

        database.discard_catalog_undo_capture.assert_called_once_with("merge-capture")
        window._push_sqlite_catalog_capture.assert_not_called()
        window.refresh.assert_not_called()


class DuplicateTargetReviewGuardTests(unittest.TestCase):
    def test_in_memory_catalog_is_rejected_before_worker_or_dialog_creation(self):
        catalog = Mock()
        catalog.filename = ":memory:"
        window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        window._active_sqlite_catalog = Mock(return_value=catalog)
        window.root = object()

        with patch("app.messagebox", Mock()) as dialogs:
            window.open_duplicate_target_review()

        dialogs.showinfo.assert_called_once()
        self.assertIn("file-backed SQLite catalog", dialogs.showinfo.call_args.args[1])


class SQLiteWorkingGuiIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        preferences_patch = patch(
            "app._workspace_preferences_path",
            return_value=Path(self.temporary.name) / "workspace-preferences.json",
        )
        preferences_patch.start()
        self.addCleanup(preferences_patch.stop)
        if app.tk is None:
            self.skipTest("Tkinter is unavailable.")
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(self._cleanup_gui)
        self.window = TextureDatabaseApp(self.root)
        self.window.view_mode = "table"
        self.window._gallery_entity_view = False
        self.window.gallery_button.configure(text="Gallery view")
        self.window.refresh()

    def _cleanup_gui(self):
        if hasattr(self, "window"):
            self.window._cleanup_working_database()
        if hasattr(self, "root"):
            self.root.destroy()
        if hasattr(self, "window"):
            del self.window
        if hasattr(self, "root"):
            del self.root
        # Tk variables/widgets form cycles; finalize them on the Tk thread,
        # before the next test starts allocating objects in a worker.
        gc.collect()

    def record(self, **overrides):
        record = {
            "id": "gui-texture-a",
            "game": "GUI Test Game",
            "game_serial": "SLUS-12345",
            "path": str(Path(self.temporary.name) / "textures" / "a.png"),
            "file_name": "a.png",
            "pcsx2_identifier": "replacement-a",
            "pcsx2_identifier_explicit": True,
            "file_sha256": "a" * 64,
            "decoded_pixel_hash": "b" * 64,
            "rgb_hash": "c" * 64,
            "alpha_hash": "d" * 64,
            "perceptual_hash": "e" * 16,
            "description": "Original description",
            "tags": ["original"],
            "folder": "World",
            "metadata": {"source": "scanner"},
            "related": [{"id": "gui-texture-b", "relation": "same_scene"}],
        }
        record.update(overrides)
        return record

    def _pump_until(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(0.005)
        self.fail("Timed out waiting for the SQLite refresh worker.")

    def _entity_split_diagnostics(self):
        panes = self.window._encyclopedia_panes
        pane_widgets = [self.root.nametowidget(name) for name in panes.panes()]
        return (
            f"Entity split diagnostics: root={self.root.geometry()}, "
            f"panes_width={panes.winfo_width()}, mapped={panes.winfo_ismapped()}, "
            f"requested_panes_width={panes.winfo_reqwidth()}, "
            f"sash={panes.sashpos(0)}, "
            f"requested_sash_preference={self.window._encyclopedia_results_width}, "
            f"pane_widths={[widget.winfo_width() for widget in pane_widgets]}, "
            f"requested_pane_widths={[widget.winfo_reqwidth() for widget in pane_widgets]}, "
            f"pane_mapping={[widget.winfo_ismapped() for widget in pane_widgets]}, "
            f"inspector_width={self.window.detail_tabs.winfo_width()}, "
            f"requested_inspector_width={self.window.detail_tabs.winfo_reqwidth()}"
        )

    def _acceptance_screenshot(self, name):
        destination = os.environ.get("PS2TDB_ACCEPTANCE_SCREENSHOTS")
        if not destination:
            return
        from PIL import ImageGrab

        self.root.event_generate("<Motion>", x=5, y=5, warp=True)
        self.root.update()
        for _ in range(10):
            time.sleep(0.05)
            self.root.update()
        with ImageGrab.grab() as screenshot:
            screenshot.save(Path(destination) / f"{name}.png")

    def test_review_center_populated_layout_and_global_scan_activity(self):
        database = self.window.sqlite_catalog
        image_path = Path(self.temporary.name) / "stone-wall.png"
        with Image.new("RGB", (128, 128), (148, 110, 75)) as image:
            image.save(image_path)
        database.import_records([
            self.record(
                id="review-layout-texture", file_name="stone-wall.png",
                path=str(image_path), description="", tags=[], related=[],
            ),
        ])
        self.window._open_review_center()
        self.window._review_center_filter.set("Documentation gaps")
        self.window._review_center_reset_page()
        self._pump_until(lambda: bool(self.window._review_center_table.get_children()))
        self.window._review_center_table.selection_set(
            self.window._review_center_table.get_children()[0]
        )
        for width, height in ((900, 650), (1280, 720), (1920, 1080)):
            self.root.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                with self.subTest(width=width, height=height, dark=dark):
                    self.window.dark_mode.set(dark)
                    self.window._apply_theme()
                    self.root.update()
                    self.assertTrue(self.window._review_center_search_entry.winfo_viewable())
                    self.assertTrue(self.window._review_center_table.winfo_viewable())
                    self.assertTrue(self.window._review_center_preview.winfo_viewable())
                    self.assertTrue(self.window._review_center_tools_toggle.winfo_viewable())
                    self.assertLessEqual(
                        self.window._review_center_tools_toggle.winfo_rooty()
                        + self.window._review_center_tools_toggle.winfo_height(),
                        self.root.winfo_rooty() + self.root.winfo_height(),
                    )
                    if width == 900:
                        visible_columns = self.window._review_center_table["columns"]
                        self.assertEqual(visible_columns[:2], ("file", "game"))
                        self.assertLessEqual(
                            sum(
                                int(self.window._review_center_table.column(
                                    column, "width",
                                ))
                                for column in visible_columns[:2]
                            ),
                            self.window._review_center_table.winfo_width(),
                        )
                    if self.window._review_center_details_canvas.yview()[1] < 1:
                        self.window._review_center_details_canvas.yview_moveto(1)
                        self.root.update()
                        self.assertGreater(
                            self.window._review_center_details_canvas.yview()[0], 0,
                        )
                        self.window._review_center_details_canvas.yview_moveto(0)
                    self.window._review_center_tools_toggle.invoke()
                    self.assertTrue(self.window._review_center_tools_frame.winfo_manager())
                    self.window._review_center_tools_toggle.invoke()
                    self.assertFalse(self.window._review_center_tools_frame.winfo_manager())
                    self._acceptance_screenshot(
                        f"review-center-{width}x{height}-"
                        f"{'dark' if dark else 'light'}"
                    )

        self.window._scan_active = True
        self.window._scan_phase = "scanning"
        self.window._scan_cancel_event = threading.Event()
        self.window._set_scan_activity("Scanning… processed 42 supported files.")
        for navigate in (
            self.window._open_workspace_overview,
            self.window._open_review_center,
            self.window.open_game_library,
            self.window.open_encyclopedia,
            self.window._navigate_textures,
        ):
            navigate()
            self.root.update()
            self.assertTrue(
                self.window._scan_activity_frame.winfo_viewable(), navigate.__name__,
            )
            self.assertIn("42", self.window._scan_activity_text.get())
        self.window._scan_activity_cancel.invoke()
        self.assertTrue(self.window._scan_cancel_event.is_set())
        self.assertIn("disabled", self.window._scan_activity_cancel.state())
        self.window._finish_scan_controls()
        self.assertFalse(self.window._scan_activity_frame.winfo_manager())

    def test_review_center_is_discoverable_and_routes_unconfirmed_review(self):
        catalog = self.window._active_sqlite_catalog()
        real_open_reader = app.SQLiteCatalog.open_reader
        opened_readers = []

        def open_reader(filename):
            reader = real_open_reader(filename)
            reader.query_page = Mock(side_effect=[([], 4), ([], 2), ([], 1)])
            reader.catalog_correction_page = Mock(return_value=([], 1))
            reader.query_image_content_suggestions = Mock(return_value={"count": 0})
            opened_readers.append(reader)
            return reader

        with (
            patch.object(catalog, "query_page") as main_query_page,
            patch.object(app.SQLiteCatalog, "open_reader", side_effect=open_reader)
                as reader_factory,
        ):
            self.window._workspace_nav_buttons["Review Center"].invoke()
            self.assertEqual(
                [self.window._review_center_count_vars[key].get()
                 for key in ("documentation", "unconfirmed", "corrections")],
                ["Not calculated"] * 3,
            )
            main_query_page.assert_not_called()
            self.window._review_center_count_button.invoke()
            self._pump_until(
                lambda: self.window._review_center_count_vars["documentation"].get()
                == "4",
            )

        self.assertEqual(self.window._review_center_frame.winfo_manager(), "pack")
        self.assertEqual(self.window.workspace_title.get(), "Review Center")
        self.assertEqual(
            [self.window._review_center_count_vars[key].get()
             for key in ("documentation", "unconfirmed", "corrections")],
            ["4", "2", "1"],
        )
        reader_factory.assert_called_once()
        self.assertEqual(len(opened_readers), 1)
        opened_readers[0].query_page.assert_has_calls([
            unittest.mock.call(
                review_missing=(
                    "name", "description", "category", "entity", "role",
                ),
                limit=1,
            ),
            unittest.mock.call(review_missing=("confirmation",), limit=1),
        ])
        opened_readers[0].catalog_correction_page.assert_called_once()
        self.assertEqual(
            {button.cget("text") for button in (
                self.window._review_center_scan_button,
                self.window._review_center_unconfirmed_button,
                self.window._review_center_documentation_button,
                self.window._review_center_corrections_button,
                self.window._review_center_folder_categories_button,
                self.window._review_center_duplicate_targets_button,
                self.window._review_center_lod_button,
                self.window._review_center_conflict_button,
                self.window._review_center_missing_files_button,
                self.window._review_center_count_button,
                self.window._review_center_versions_button,
            )},
            {
                "Scan a folder…", "Review unconfirmed classifications",
                "Review documentation gaps", "Review catalog corrections…",
                "Review folder categories…", "Review duplicate-target candidates…",
                "Select texture for LOD review",
                "Review local file conflicts…", "Review missing local files",
                "Review local versions…", "Calculate counts",
            },
        )
        with patch.object(self.window, "open_unclassified") as open_queue:
            self.window._review_center_unconfirmed_button.invoke()
        open_queue.assert_called_once_with(review_missing=("confirmation",))
        with patch.object(self.window, "open_unclassified") as open_missing:
            self.window._review_center_missing_files_button.invoke()
        open_missing.assert_called_once_with(review_missing=("local_image",))

    @unittest.skipIf(app.tk is None, "Tkinter is unavailable")
    def test_review_center_table_has_one_standard_copy_binding_per_event(self):
        table = self.window._review_center_table
        for sequence in (
            "<Button-3>", "<Button-2>", "<Control-1>", "<Control-c>", "<Command-c>",
        ):
            with self.subTest(sequence=sequence):
                script = table.bind(sequence)
                self.assertTrue(script)
                self.assertEqual(script.count('if {"['), 1)

    def test_duplicate_target_queue_pages_candidates_and_opens_selected_record_read_only(self):
        catalog = self.window._active_sqlite_catalog()
        group_page = Mock()
        member_page = Mock()
        real_open_reader = app.SQLiteCatalog.open_reader
        opened_readers = []
        candidate = {
            "representative_id": "representative-texture",
            "game": "GUI Test Game",
            "game_serial": "SLUS-12345",
            "region": "North America",
            "revision": "1.00",
            "pcsx2_identifier": "target-a",
            "filename_key": "object.png",
            "record_count": 2,
            "description_count": 1,
            "inferred_identifier_count": 1,
        }
        members = [{
            "id": "candidate-texture",
            "pcsx2_filename": "object.png",
            "pcsx2_identifier_explicit": 0,
            "description": "",
            "version_count": 2,
            "association_count": 1,
        }]

        def open_reader(filename):
            reader = real_open_reader(filename)
            reader.duplicate_target_page = group_page
            reader.duplicate_target_members = member_page
            opened_readers.append(reader)
            return reader

        group_page.return_value = ([candidate], 1)
        member_page.return_value = (members, 2)
        with (
            patch.object(catalog, "create_catalog_undo_capture") as capture,
            patch.object(self.window, "open_texture_by_id") as open_texture,
            patch.object(
                app.SQLiteCatalog, "open_reader", side_effect=open_reader,
            ) as reader_factory,
        ):
            self.window.open_duplicate_target_review()
            dialog = self.window._duplicate_target_review_dialog
            self._pump_until(
                lambda: any(
                    isinstance(widget, app.ttk.Treeview)
                    and widget.heading("filename", "text") == "Target filename"
                    and widget.get_children()
                    for parent in dialog.winfo_children()
                    for widget in parent.winfo_children()
                ),
            )

            def descendants(widget):
                result = []
                for child in widget.winfo_children():
                    result.append(child)
                    result.extend(descendants(child))
                return result

            widgets = descendants(dialog)
            trees = [widget for widget in widgets if isinstance(widget, app.ttk.Treeview)]
            group_table = next(
                tree for tree in trees if tree.heading("filename", "text") == "Filename key"
            )
            member_table = next(
                tree for tree in trees if tree.heading("filename", "text") == "Target filename"
            )
            self.assertEqual(group_table.get_children(), ("representative-texture",))
            self.assertEqual(member_table.get_children(), ("candidate-texture",))
            self.assertEqual(member_table.item("candidate-texture", "values")[2], "Inferred")
            status_texts = [
                str(widget.tk.globalgetvar(widget.cget("textvariable")))
                for widget in widgets if isinstance(widget, app.ttk.Label)
                and widget.cget("textvariable")
            ]
            self.assertTrue(any("Review-only candidate" in text for text in status_texts))
            reader_factory.assert_called()
            self.assertEqual(len(opened_readers), 2)
            group_page.assert_called_once_with(query="", limit=50, offset=0)
            member_page.assert_called_once_with(
                "representative-texture", limit=50, offset=0,
            )
            self.assertEqual(member_table.item("candidate-texture", "values")[4:], ("2", "1"))

            member_table.selection_set("candidate-texture")
            next(
                widget for widget in widgets
                if isinstance(widget, app.ttk.Button)
                and widget.cget("text") == "Open selected texture…"
            ).invoke()

        open_texture.assert_called_once_with("candidate-texture")
        capture.assert_not_called()
        self.assertFalse(dialog.winfo_exists())

    def test_closing_duplicate_target_queue_interrupts_active_sqlite_query(self):
        catalog = self.window._active_sqlite_catalog()
        query_started = threading.Event()
        reader_closed = threading.Event()

        class SlowReader:
            def __init__(self):
                self.connection = sqlite3.connect(":memory:")

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                self.connection.close()
                reader_closed.set()

            def duplicate_target_page(self, *, query="", limit, offset):
                query_started.set()
                self.connection.execute(
                    "WITH RECURSIVE n(value) AS (VALUES(1) UNION ALL "
                    "SELECT value+1 FROM n WHERE value < 100000000) "
                    "SELECT SUM(value) FROM n"
                ).fetchone()
                return [], 0

        with patch.object(
            app.SQLiteCatalog, "open_reader",
            side_effect=lambda _filename: SlowReader(),
        ):
            self.window.open_duplicate_target_review()
            dialog = self.window._duplicate_target_review_dialog
            self.assertTrue(query_started.wait(timeout=3))
            dialog.destroy()
            self.assertTrue(
                reader_closed.wait(timeout=3),
                "closing the dialog should interrupt and close the query reader",
            )

    def test_encyclopedia_navigation_hides_review_center(self):
        self.window._workspace_nav_buttons["Review Center"].invoke()
        self.assertEqual(self.window._review_center_frame.winfo_manager(), "pack")

        self.window.open_encyclopedia()

        self.assertEqual(self.window._review_center_frame.winfo_manager(), "")
        self.assertEqual(self.window._encyclopedia_window.winfo_manager(), "pack")

    def test_destroyed_dialog_cancels_owned_callbacks_without_tk_errors(self):
        callback_errors = []
        self.root.report_callback_exception = lambda *error: callback_errors.append(error)
        callbacks_run = []
        for _ in range(5):
            dialog = app.tk.Toplevel(self.root)
            tooltip_target = app.ttk.Button(dialog, text="Tooltip target")
            tooltip_target.pack()
            self.window._attach_tooltip(tooltip_target, "Pending tooltip")
            tooltip_target.event_generate("<Enter>")
            app._schedule_owned_callback(
                dialog, 5, lambda: callbacks_run.append("destroyed dialog callback"),
            )
            tooltip_target.destroy()
            dialog.destroy()
        finished = app.tk.BooleanVar(master=self.root, value=False)
        app._schedule_owned_callback(self.root, 30, lambda: finished.set(True))
        self.root.wait_variable(finished)
        self.assertEqual(callbacks_run, [])
        self.assertEqual(callback_errors, [])

    def test_gui_cleanup_finalizes_tk_cycles_before_later_worker_collection(self):
        finalized_on = []
        unraisable = []
        original_del = app.tk.Variable.__del__

        def record_finalizer(variable):
            finalized_on.append(threading.current_thread())
            original_del(variable)

        application = weakref.ref(self.window)
        root = weakref.ref(self.root)
        variable = app.tk.StringVar(master=self.root, value="cyclic variable")
        variable.cycle = variable
        variable_ref = weakref.ref(variable)
        del variable
        with patch.object(app.tk.Variable, "__del__", record_finalizer), \
                patch.object(sys, "unraisablehook", unraisable.append):
            self._cleanup_gui()
            worker = threading.Thread(target=gc.collect)
            worker.start()
            worker.join()
        self.assertIsNone(variable_ref())
        self.assertIsNone(application())
        self.assertIsNone(root())
        self.assertTrue(finalized_on)
        self.assertTrue(all(thread is threading.main_thread() for thread in finalized_on))
        self.assertEqual(unraisable, [])

    def test_destroyed_dialog_releases_variable_trace_callback(self):
        dialog = app.tk.Toplevel(self.root)
        variable = app.tk.StringVar(master=self.root)
        changes = []
        app._trace_owned_variable(dialog, variable, "write", lambda *_: changes.append(variable.get()))
        variable.set("open")
        dialog.destroy()
        variable.set("closed")
        self.assertEqual(changes, ["open"])
        self.assertEqual(variable.trace_info(), [])

    def test_destroyed_child_releases_timer_capture_on_ui_thread(self):
        finalized_on = []

        class Capture:
            def __del__(self):
                finalized_on.append(threading.current_thread())

        dialog = app.tk.Toplevel(self.root)
        capture = Capture()
        reference = weakref.ref(capture)
        callbacks = []
        app._schedule_owned_callback(
            dialog, 10000, lambda value=capture: callbacks.append(value),
        )
        del capture
        dialog.destroy()
        del dialog
        gc.collect()
        self.assertIsNone(reference())
        self.assertEqual(finalized_on, [threading.current_thread()])
        self.root.update()
        self.assertEqual(callbacks, [])

    def test_new_catalog_uses_sqlite_working_database(self):
        self.assertIsInstance(self.window.sqlite_catalog, app.SQLiteCatalog)
        self.assertEqual(self.window.sqlite_catalog.table_count("textures"), 0)
        self.assertEqual(self.window.catalog.textures, [])

    def test_workspace_navigation_and_collapsible_panels_preserve_state(self):
        self.root.geometry("1280x720")
        self.root.update()
        pane_width = self.window._workspace_pane.winfo_width()
        self.assertGreaterEqual(
            self.window._workspace_pane.sashpos(0),
            min(720, max(0, pane_width - 280)),
        )
        self.assertTrue(self.window.inspector_toggle_button.winfo_ismapped())
        self.assertGreaterEqual(
            self.window.inspector_toggle_button.winfo_width(),
            self.window.inspector_toggle_button.winfo_reqwidth(),
        )
        self.window.sqlite_catalog.import_records([self.record(id="workspace-row", related=[])])
        self.window.refresh()
        self._pump_until(lambda: self.window.table.exists("workspace-row"))
        self.window.table.selection_set("workspace-row")
        self.window.on_select()
        self.window.detail_vars["description"].set("Unsaved description")
        self.window._toggle_workspace_inspector()
        self.assertNotIn(str(self.window._workspace_inspector), self.window._workspace_pane.panes())
        self.window._toggle_workspace_sidebar()
        self.assertFalse(self.window._sidebar_contents.winfo_manager())
        self.window._toggle_workspace_sidebar()
        self.window._toggle_workspace_inspector()
        self.root.update()
        self.assertIn(str(self.window._workspace_inspector), self.window._workspace_pane.panes())
        self.assertGreaterEqual(
            self.window._workspace_pane.sashpos(0),
            min(720, max(
                0, self.window._workspace_pane.winfo_width() - 280,
            )),
        )
        self.assertEqual(self.window.detail_vars["description"].get(), "Unsaved description")
        self.assertEqual(self.window._detail_id, "workspace-row")
        with patch.object(self.window, "_confirm_detail_draft", return_value=False):
            self.window._workspace_navigate(self.window._open_workspace_overview)
        self.assertFalse(self.window._workspace_overview.winfo_manager())
        with patch.object(self.window, "_confirm_detail_draft", return_value=True):
            self.window._workspace_navigate(self.window._open_workspace_overview)
        self.assertTrue(self.window._workspace_overview.winfo_manager())
        with patch.object(self.window, "_confirm_detail_draft", return_value=True):
            self.window._navigate_gallery()
        self._pump_until(lambda: self.window._sqlite_query_task is None)
        self.assertEqual(self.window.view_mode, "gallery")
        self.assertEqual(self.window.detail_vars["description"].get(), "Unsaved description")

    def test_encyclopedia_inspector_width_and_browse_mode_preferences_restore(self):
        self.root.geometry("1280x720")
        self.window.open_encyclopedia()
        self.root.update()

        self.window._set_encyclopedia_inspector_width(460)
        self.root.geometry("800x720")
        self.root.update()
        self.assertLess(int(self.window._workspace_pane.cget("width")), 460)
        self.assertEqual(self.window._workspace_inspector_width, 460)

        self.root.geometry("1280x720")
        self.root.update()
        self.assertEqual(int(self.window._workspace_pane.cget("width")), 460)
        handle = self.window._encyclopedia_inspector_resize_handle
        self.window.dark_mode.set(True)
        self.window._apply_theme()
        self.assertEqual(handle.cget("background"), "#364252")
        self.window.dark_mode.set(False)
        self.window._apply_theme()
        self.assertEqual(handle.cget("background"), "#dce2eb")

        self.window._encyclopedia_toggle_hierarchy()
        preferences = app._read_workspace_preferences()
        self.assertEqual(preferences["encyclopedia_browse_mode"], "hierarchy")
        self.window._encyclopedia_window.destroy()
        self.root.update()
        self.window.open_encyclopedia()
        self.root.update()
        self.assertEqual(self.window._encyclopedia_browse_mode, "hierarchy")
        self.assertEqual(
            app._read_workspace_preferences()["inspector_width"], 460,
        )

    def test_leaving_encyclopedia_hides_its_inspector_resize_handle(self):
        self.window.open_encyclopedia()
        self.root.update()
        handle = self.window._encyclopedia_inspector_resize_handle
        destinations = (
            self.window._open_workspace_overview,
            self.window._show_game_overview_workspace,
            self.window._show_universal_search_workspace,
            self.window._open_review_center,
            self.window._show_texture_workspace,
        )
        for destination in destinations:
            self.window.open_encyclopedia()
            self.root.update()
            self.assertTrue(handle.winfo_manager())
            destination()
            self.root.update()
            self.assertFalse(self.window._workspace_showing_encyclopedia)
            self.assertFalse(handle.winfo_manager())

    def test_adaptively_hidden_results_reopen_with_one_click(self):
        self.root.geometry("900x700")
        self.window.open_encyclopedia()
        self.root.update()
        listing = str(self.window._encyclopedia_listing_frame)
        panes = self.window._encyclopedia_panes
        button = self.window._encyclopedia_results_toggle_button
        self.assertTrue(self.window._encyclopedia_results_adaptive_hidden)
        self.assertNotIn(listing, panes.panes())
        self.assertEqual(button.cget("text"), "Show results")

        button.invoke()
        self.root.update()
        self.assertIn(listing, panes.panes())
        self.assertTrue(self.window._encyclopedia_results_visible)
        self.assertEqual(button.cget("text"), "Hide results")
        self.root.geometry("920x700")
        self.root.update()
        self.assertIn(listing, panes.panes())

        self.root.geometry("1280x800")
        self.root.update()
        self.assertIn(listing, panes.panes())
        self.assertFalse(self.window._encyclopedia_results_adaptive_override)
        self.root.geometry("900x700")
        self.root.update()
        self.assertNotIn(listing, panes.panes())
        self.assertTrue(self.window._encyclopedia_results_adaptive_hidden)
        button.invoke()
        self.root.update()
        self.assertIn(listing, panes.panes())

        button.invoke()
        self.root.update()
        self.assertNotIn(listing, panes.panes())
        self.assertFalse(self.window._encyclopedia_results_visible)
        self.root.geometry("1280x800")
        self.root.update()
        self.assertNotIn(listing, panes.panes())

    def test_game_library_renders_release_cards_from_the_current_sqlite_page(self):
        self.window.sqlite_catalog.import_records([
            self.record(id="library-release-texture", related=[]),
        ])

        self.window.open_game_library()
        self.root.update()

        self.assertTrue(self.window._browsing_game_library)
        cards = self.window._game_library_cards.winfo_children()
        self.assertEqual(len(cards), 1)
        self.assertTrue(
            any(
                child.winfo_class() == "TLabel"
                and "GUI Test Game" in child.cget("text")
                for child in cards[0].winfo_children()
            )
        )
        self.assertTrue(any(
            "Confirmed 1 · Suggested 0 · Partial 0 · Undocumented 0" in text
            for text in [
                child.cget("text") for child in cards[0].winfo_children()
                if child.winfo_class() == "TLabel"
            ]
        ))
        self.assertTrue(any(
            "0 local" in text for text in [
                child.cget("text") for child in cards[0].winfo_children()
                if child.winfo_class() == "TLabel"
            ]
        ))

    def test_game_library_filters_apply_before_pagination(self):
        records = [
            self.record(
                id=f"library-filter-{index:02}",
                game=f"Library Game {index:02}",
                game_serial=f"SLUS-{30000 + index}",
                description="Documented" if index == 29 else "",
                tags=[],
                related=[],
            )
            for index in range(30)
        ]
        self.window.sqlite_catalog.import_records(records)
        self.window._universal_page_size = 5
        self.window.open_game_library()
        self.root.update()

        self.assertEqual(len(self.window._game_library_rows), 5)
        self.assertEqual(len(self.window._game_library_page_rows), 5)
        self.assertEqual(
            str(self.window._universal_next.cget("state")), "normal",
        )

        self.window._game_documentation_var.set("Fully documented")
        self.window._change_game_documentation_filter()
        self._pump_until(
            lambda: [
                game["title"] for game in self.window._game_library_page_rows
            ] == ["Library Game 29"],
        )
        self.assertEqual(
            [game["title"] for game in self.window._game_library_page_rows],
            ["Library Game 29"],
        )
        self.assertEqual(
            self.window._universal_page_status.get(),
            "Games: 1 · Showing 1–1 in each category",
        )

        self.window._game_documentation_var.set("All games")
        self.window._change_game_documentation_filter()
        self.window._pcsx2_cover_directory = Path(self.temporary.name) / "covers"
        self.window._game_library_missing_var.set(True)
        with patch(
            "app.find_cover",
            side_effect=lambda _directory, title, *_args: (
                None if title == "Library Game 29" else Path("cover.jpg")
            ),
        ):
            self.window._toggle_game_library_missing_covers()
        self._pump_until(
            lambda: [
                game["title"] for game in self.window._game_library_page_rows
            ] == ["Library Game 29"],
        )
        self.assertEqual(
            [game["title"] for game in self.window._game_library_page_rows],
            ["Library Game 29"],
        )
        self.assertEqual(
            self.window._universal_page_status.get(),
            "Games: 1 · Showing 1–1 in each category",
        )

    def test_bulk_cover_download_skips_existing_art_and_cancels_active_request(self):
        cover_directory = Path(self.temporary.name) / "pcsx2-covers"
        cover_directory.mkdir()
        existing_cover = cover_directory / "SLUS-30000.jpg"
        with Image.new("RGB", (32, 48), (90, 130, 170)) as cover:
            cover.save(existing_cover, format="JPEG")
        original_cover = existing_cover.read_bytes()
        games = [
            {
                "id": "covered-release",
                "title": "Covered Game",
                "disc_serial": "SLUS-30000",
                "executable_crc": "",
            },
            {
                "id": "missing-release",
                "title": "Missing Game",
                "disc_serial": "SLUS-30001",
                "executable_crc": "",
            },
        ]
        self.window._pcsx2_cover_directory = cover_directory
        request_started = threading.Event()

        def wait_for_cancellation(_cover_dir, _serial, *, cancel_event, **_kwargs):
            request_started.set()
            if not cancel_event.wait(timeout=3):
                raise TimeoutError("the GUI did not cancel the active cover request")
            raise OSError("network request interrupted during cancellation")

        with (
            patch.object(
                app.messagebox, "askyesno",
                side_effect=(False, False, True),
            ),
            patch.object(
                app, "download_cover", side_effect=wait_for_cancellation,
            ) as download,
        ):
            self.window._start_cover_downloads(games)
            self.assertTrue(
                request_started.wait(timeout=3),
                f"cover worker ended early: alive="
                f"{self.window._cover_download_thread.is_alive()}, "
                f"results={list(self.window._cover_download_results.queue)}",
            )
            dialog = self.window._cover_download_dialog
            cancel_button = next(
                widget for widget in dialog.winfo_children()[0].winfo_children()
                if isinstance(widget, app.ttk.Button)
                and widget.cget("text") == "Cancel"
            )
            cancel_button.invoke()
            self._pump_until(
                lambda: (
                    not self.window._cover_download_thread.is_alive()
                    and self.window._cover_download_widgets[0].get() == "Cancelled"
                ),
            )
            download.assert_called_once()
            self.assertEqual(download.call_args.args, (cover_directory, "SLUS-30001"))
            self.assertIn("failed 0", self.window._cover_download_widgets[2].get())
        self.assertEqual(existing_cover.read_bytes(), original_cover)

    def test_game_overview_is_distinct_and_opens_release_scoped_views(self):
        self.root.geometry("900x650+0+0")
        self._pump_until(lambda: bool(self.root.winfo_ismapped()))
        self.window.sqlite_catalog.import_records([
            self.record(id="overview-release-texture", related=[]),
        ])
        game = self.window.sqlite_catalog.connection.execute(
            "SELECT id,title FROM games LIMIT 1"
        ).fetchone()
        self.window.open_game_overview(game["id"])
        self._pump_until(
            lambda: not self.window._game_overview_summary.get().startswith("Loading"),
        )

        self.assertTrue(self.window._game_overview_frame.winfo_ismapped())
        encyclopedia = getattr(self.window, "_encyclopedia_window", None)
        self.assertTrue(
            encyclopedia is None or not encyclopedia.winfo_ismapped()
        )
        self.assertEqual(self.window._game_overview_title.get(), game["title"])
        self.assertIn("1 known catalog textures", self.window._game_overview_summary.get())
        secondary = self.window._overview_download_cover_button.master
        primary = secondary.master.winfo_children()[0]
        for width, height in ((900, 650), (1280, 900)):
            self.root.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                self.window.dark_mode.set(dark)
                self.root.update()
                self.assertEqual(self.window.dark_mode.get(), dark)
                for button in (*primary.winfo_children(), *secondary.winfo_children()):
                    with self.subTest(width=width, dark=dark, button=button.cget("text")):
                        self.assertTrue(button.winfo_ismapped())
                        self.assertGreaterEqual(
                            button.winfo_width(), button.winfo_reqwidth(),
                        )
                        self.assertLessEqual(
                            button.winfo_rootx() + button.winfo_width(),
                            self.root.winfo_rootx() + self.root.winfo_width(),
                        )
                        self.assertLessEqual(
                            button.winfo_rooty() + button.winfo_height(),
                            self.root.winfo_rooty() + self.root.winfo_height(),
                        )
        self.assertGreaterEqual(
            self.window._overview_download_cover_button.winfo_width(),
            self.window._overview_download_cover_button.winfo_reqwidth(),
        )
        self.window._overview_open_textures()
        self._pump_until(lambda: self.window.table.exists("overview-release-texture"))
        self.assertEqual(
            self.window._sqlite_release_filters[self.window.release_filter.get()],
            game["id"],
        )

    def test_gallery_cards_grow_to_show_long_metadata_without_clipping(self):
        gallery_window = app.tk.Toplevel(self.root)
        gallery_window.geometry("500x600")
        parent = app.ttk.Frame(gallery_window)
        parent.pack(fill="both", expand=True)
        gallery_window.update()
        row = {
            "id": "long-gallery-card",
            "file_name": "a-very-long-texture-file-name-that-needs-wrapping.png",
            "path": str(Path(self.temporary.name) / "missing-texture.png"),
            "width": 256, "height": 128, "alpha": True,
            "source_kind": "replacement", "variant_of": "",
            "texture_roles": "A detailed semantic role and use " * 18,
            "usage_contexts": "A lengthy scene description " * 12,
            "display_name": "A very long gallery title " * 10,
            "tags": [], "description": "", "metadata": {},
        }

        self.window._render_gallery("entity", parent, [row])
        gallery_window.update()

        card = self.window._gallery_cards[("entity", row["id"])]
        self.assertGreater(card["size"], 192)
        content_bottom = max(
            child.winfo_y() + child.winfo_height()
            for child in card["frame"].winfo_children()
        )
        self.assertGreater(card["frame"].winfo_height(), self.window.thumbnail_size + 194)
        self.assertGreaterEqual(card["frame"].winfo_height(), content_bottom)

    def test_organization_workspace_fits_populated_target_sizes_in_both_themes(self):
        source = Path(self.temporary.name) / "organization-source" / "layout.png"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"organization layout fixture")
        self.window.sqlite_catalog.import_records([
            self.record(
                id="organization-layout-texture",
                path=str(source),
                file_name=source.name,
                related=[],
            ),
        ])
        self.window.refresh()
        self.root.update()

        for width, height in ((900, 650), (1280, 720), (1920, 1080)):
            self.root.geometry(f"{width}x{height}+0+0")
            self.root.update()
            for dark in (False, True):
                with self.subTest(width=width, height=height, dark=dark):
                    self.window.dark_mode.set(dark)
                    self.window._apply_theme()
                    self.root.update()
                    self.window.open_organization_workspace()
                    self.root.update()
                    dialog = next(
                        widget for widget in self.root.winfo_children()
                        if isinstance(widget, app.tk.Toplevel)
                        and widget.title() == "Texture organization"
                    )
                    self.assertTrue(dialog.winfo_ismapped())
                    self.assertLessEqual(dialog.winfo_width(), width)
                    self.assertLessEqual(dialog.winfo_height(), height)
                    self.assertGreaterEqual(dialog.winfo_rootx(), self.root.winfo_rootx())
                    self.assertGreaterEqual(dialog.winfo_rooty(), self.root.winfo_rooty())
                    self.assertLessEqual(
                        dialog.winfo_rootx() + dialog.winfo_width(),
                        self.root.winfo_rootx() + self.root.winfo_width(),
                    )
                    self.assertLessEqual(
                        dialog.winfo_rooty() + dialog.winfo_height(),
                        self.root.winfo_rooty() + self.root.winfo_height(),
                    )
                    self.assertTrue(dialog._organization_scope_picker.winfo_viewable())
                    self.assertTrue(dialog._organization_search_entry.winfo_viewable())
                    self.assertTrue(dialog._organization_horizontal_scroll.winfo_viewable())
                    self.assertTrue(
                        dialog._organization_folder_horizontal_scroll.winfo_viewable(),
                    )
                    self.assertEqual(
                        str(dialog._organization_run_button.cget("state")), "normal",
                    )

                    dialog._organization_plan_button.invoke()
                    self.root.update()
                    self.assertEqual(
                        len(dialog._organization_preview.get_children()), 1,
                    )
                    for widget in (
                        dialog._organization_scope_picker,
                        dialog._organization_search_entry,
                        dialog._organization_plan_button,
                        dialog._organization_preview,
                        dialog._organization_folder_tree,
                        dialog._organization_folder_horizontal_scroll,
                        dialog._organization_run_button,
                    ):
                        self.assertLessEqual(
                            widget.winfo_rootx() + widget.winfo_width(),
                            dialog.winfo_rootx() + dialog.winfo_width(),
                        )
                    self._acceptance_screenshot(
                        f"organization-{width}x{height}-"
                        f"{'dark' if dark else 'light'}",
                    )
                    dialog.destroy()
                    self.root.update()

    def test_inspector_actions_and_encyclopedia_filters_adapt_to_narrow_width(self):
        self.window.open_encyclopedia()
        self.window._resize_detail_action_labels(SimpleNamespace(width=320))
        self.assertEqual(
            [button.cget("text") for button in self.window._detail_action_buttons],
            ["Save", "Next →", "Discard", "Batch…"],
        )
        self.window._resize_detail_action_labels(SimpleNamespace(width=480))
        self.assertEqual(
            self.window.save_detail_button.cget("text"), "Save documentation",
        )

        self.window._resize_encyclopedia_search_filters(SimpleNamespace(width=700))
        self.assertEqual(
            (
                int(self.window._encyclopedia_type_filter.cget("width")),
                int(self.window._encyclopedia_category_filter_picker.cget("width")),
            ),
            (11, 12),
        )
        self.window._resize_encyclopedia_game_filters(SimpleNamespace(width=700))
        self.assertEqual(
            (
                int(self.window._encyclopedia_game_filter_picker.cget("width")),
                int(self.window._encyclopedia_release_filter_picker.cget("width")),
            ),
            (14, 18),
        )
        self.window._resize_encyclopedia_collection_filters(
            SimpleNamespace(width=350),
        )
        self.assertEqual(
            self.window._encyclopedia_nested_toggle.cget("text"),
            "Include nested",
        )
        self.assertEqual(
            (
                int(self.window._encyclopedia_context_picker.cget("width")),
                int(self.window._encyclopedia_role_filter_picker.cget("width")),
            ),
            (9, 10),
        )
        self.window._resize_encyclopedia_collection_filters(
            SimpleNamespace(width=800),
        )
        self.assertEqual(
            self.window._encyclopedia_nested_toggle.cget("text"),
            "Include nested entities",
        )
        self.assertEqual(
            (
                int(self.window._encyclopedia_context_picker.cget("width")),
                int(self.window._encyclopedia_role_filter_picker.cget("width")),
            ),
            (14, 16),
        )

    def test_encyclopedia_collection_reclaims_narrow_width_and_restores_preview(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(
            id="responsive-encyclopedia-texture",
            file_name="responsive-encyclopedia.png",
            pcsx2_identifier="responsive-encyclopedia",
            related=[],
        )])
        entity_id = database.create_entity("Responsive Entity", "Character")
        database.associate_texture(
            "responsive-encyclopedia-texture", entity_id, role="Body",
        )
        self.window.open_encyclopedia()
        self.window._encyclopedia_search_var.set("Responsive Entity")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_open_entity(entity_id)
        self.root.update()
        pane = self.window._encyclopedia_collection_pane
        preview = self.window._encyclopedia_preview_frame
        self.assertIn(
            "responsive-encyclopedia-texture",
            self.window._encyclopedia_collection.get_children(),
        )
        for dark in (False, True):
            self.window.dark_mode.set(dark)
            self.window._apply_theme()
            self.root.update()
            self.assertEqual(self.window.dark_mode.get(), dark)
        pane.add(preview, weight=1)
        self.window._encyclopedia_preview_button.configure(text="Hide preview")

        self.window._resize_encyclopedia_collection_pane(
            SimpleNamespace(width=700),
        )
        self.assertNotIn(str(preview), pane.panes())
        self.assertEqual(
            self.window._encyclopedia_preview_button.cget("text"), "Show preview",
        )
        self.assertTrue(self.window._encyclopedia_collection.cget("xscrollcommand"))

        self.window._resize_encyclopedia_collection_pane(
            SimpleNamespace(width=860),
        )
        self.assertIn(str(preview), pane.panes())
        self.assertEqual(
            self.window._encyclopedia_preview_button.cget("text"), "Hide preview",
        )
        self.window._encyclopedia_toggle_preview()
        self.window._resize_encyclopedia_collection_pane(
            SimpleNamespace(width=700),
        )
        self.window._resize_encyclopedia_collection_pane(
            SimpleNamespace(width=860),
        )
        self.assertNotIn(str(preview), pane.panes())

    def test_encyclopedia_gallery_and_scrollable_evidence_share_selection(self):
        self.root.geometry("900x650")
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="layout-texture", related=[])])
        building = database.create_entity(
            "Layout Mill", "Building", game_identity=("serial", "SLUS-12345"),
            description="A documented mill with a hidden room.",
        )
        room = database.create_entity("Layout Room", "Room")
        database.add_entity_relationship(room, building, "part of")
        database.associate_texture("layout-texture", room, role="Wall")
        game_id = database.connection.execute("SELECT id FROM games LIMIT 1").fetchone()[0]
        self.window.open_game_encyclopedia(game_id)
        if self.window._workspace_inspector_visible:
            self.window._toggle_workspace_inspector()
        self.window._encyclopedia_open_entity(building)
        self.window._encyclopedia_filters_button.invoke()
        self.window._encyclopedia_nested.set(True)
        self.window._encyclopedia_load_collection(reset=True)
        self.window._encyclopedia_filters_button.invoke()
        self.assertTrue(self.window._encyclopedia_nested.get())
        self.window._encyclopedia_toggle_gallery()
        self.root.update()

        tabs = self.window._encyclopedia_collection_tabs
        gallery = self.window._encyclopedia_gallery_canvas
        self.assertEqual(tabs.select(), str(self.window._encyclopedia_collection_tab))
        self.assertTrue(gallery.winfo_ismapped())
        self.assertGreater(gallery.winfo_height(), 80)
        tabs.select(self.window._encyclopedia_entity_details_tab)
        self.root.update()
        self.assertIn(
            "A documented mill with a hidden room.",
            self.window._encyclopedia_entity_details.get("1.0", "end"),
        )
        tabs.select(self.window._encyclopedia_collection_tab)
        self.window._encyclopedia_navigation_toggle.invoke()
        self.assertTrue(self.window._encyclopedia_parent_navigation.winfo_manager())
        self.window._encyclopedia_navigation_toggle.invoke()
        self.window._gallery_card_click("entity", "layout-texture", SimpleNamespace(state=0))
        self.root.update()
        self.assertEqual(self.window._detail_id, "layout-texture")
        self.assertEqual(self.window._encyclopedia_evidence_texture_id, "layout-texture")

        tabs.select(self.window._encyclopedia_evidence_tab)
        self.root.update()
        evidence = self.window._encyclopedia_evidence_canvas
        self.assertTrue(evidence.winfo_ismapped())
        self.assertGreater(evidence.winfo_height(), 80)
        self.assertLess(evidence.yview()[1], 1.0)
        evidence.yview_moveto(1.0)
        self.root.update()
        self.assertGreater(evidence.yview()[0], 0.0)
        labels = self.window._encyclopedia_evidence_picker.cget("values")
        self.window._encyclopedia_evidence_picker.current(
            next(index for index, label in enumerate(labels) if "Layout Room" in label)
        )
        self.window._encyclopedia_open_evidence_entity()
        self.assertEqual(self.window._encyclopedia_entity_id, room)
        self.assertNotIn(
            "A documented mill", self.window._encyclopedia_entity_details.get("1.0", "end"),
        )
        self.window._encyclopedia_go_back()
        self.assertEqual(self.window._encyclopedia_entity_id, building)
        self.assertIn(
            "A documented mill", self.window._encyclopedia_entity_details.get("1.0", "end"),
        )
        tabs.select(self.window._encyclopedia_collection_tab)
        self.root.update()
        self.assertTrue(gallery.winfo_ismapped())
        self.assertIn("layout-texture", self.window._encyclopedia_collection.get_children())

    def test_library_navigation_and_game_browse_keep_releases_distinct(self):
        if os.environ.get("PS2TDB_ACCEPTANCE_GEOMETRY"):
            self.root.geometry(os.environ["PS2TDB_ACCEPTANCE_GEOMETRY"] + "+0+0")
        database = self.window.sqlite_catalog
        image_dir = Path(self.temporary.name) / "game-browse"
        image_dir.mkdir()
        spyro_image = image_dir / "spyro.png"
        farm_image = image_dir / "farm.png"
        write_test_png(spyro_image)
        write_test_png(farm_image)
        database.import_records([
            self.record(
                id="spyro-game", game="Spyro: A Hero's Tail",
                game_serial="SLUS-20912", executable_crc="7A51F86E",
                region="NTSC-U", path=str(spyro_image),
                file_name="spyro.png", description="Spyro body", related=[],
            ),
            self.record(
                id="neopets-game", game="Neopets: The Darkest Faerie",
                game_serial="SCUS-97400", region="NTSC-U",
                path=str(farm_image), file_name="farm.png",
                pcsx2_identifier="farm-target", related=[],
            ),
        ])
        spyro = database.create_entity(
            "Spyro", "Character", game_identity=("serial", "SLUS-20912"),
        )
        farm = database.create_entity(
            "Tor's Farm", "Location", game_identity=("serial", "SCUS-97400"),
        )
        database.associate_texture("spyro-game", spyro, role="Body")
        database.associate_texture("neopets-game", farm, role="Terrain")

        self.assertEqual(
            set(self.window._workspace_nav_buttons),
            {
                "Home", "Review Center", "Games", "Textures", "Collections",
                "Encyclopedia", "Review Queue",
            },
        )
        self.assertEqual(self.window.detail_entity_type.get(), "")
        cover_directory = Path(self.temporary.name) / "pcsx2-covers"
        cover_directory.mkdir()
        for cover_name, color in (
            ("SLUS-20912.jpg", (100, 145, 210)),
            ("SCUS-97400.jpg", (215, 165, 90)),
        ):
            with Image.new("RGB", (160, 220), color) as cover:
                cover.save(cover_directory / cover_name, format="JPEG")
        exact_cover = cover_directory / "slus-20912_7a51f86e.PNG"
        write_test_png(exact_cover)
        self.window._pcsx2_cover_directory = cover_directory
        self.window._workspace_nav_buttons["Games"].invoke()
        self.root.update()
        self._pump_until(lambda: len(self.window._cover_card_images) == 2)
        self._acceptance_screenshot("games-page")
        game = next(
            item for item in self.window._game_library_rows
            if item["title"] == "Spyro: A Hero's Tail"
        )
        self.window.open_game_overview(game["id"])
        self._pump_until(lambda: game["id"] in self.window._cover_card_images)
        self.assertEqual(self.window._cover_card_signatures[game["id"]][0], str(exact_cover))
        self.root.update()
        self._acceptance_screenshot("game-page")
        self.assertTrue(self.window._game_overview_frame.winfo_ismapped())
        self.assertEqual(
            int(self.window._game_overview_title_label.cget("wraplength")),
            max(100, self.window._game_overview_title_label.master.winfo_width() - 24),
        )
        self.window._overview_open_encyclopedia()
        self._pump_until(lambda: game["id"] in self.window._cover_card_images)
        self.assertEqual(self.window._cover_card_signatures[game["id"]][0], str(exact_cover))
        self.root.update()
        self.assertEqual(self.window._game_browse_title.get(), game["title"])
        self.assertEqual(
            {item["id"] for item in self.window._encyclopedia_entities}, {spyro},
        )
        self.window._encyclopedia_list.selection_set(0)
        self.window._encyclopedia_load_selected()
        if not self.window._gallery_entity_view:
            self.window._encyclopedia_toggle_gallery()
        self.root.update()
        self.window._gallery_cards[("entity", "spyro-game")]["canvas"].event_generate(
            "<Button-1>"
        )
        self.root.update()
        self._acceptance_screenshot("entity-page")
        self.assertEqual(
            self.window._encyclopedia_collection.get_children(), ("spyro-game",),
        )

        self.window.open_game_texture_collection(game["id"])
        self._pump_until(lambda: self.window.table.exists("spyro-game"))
        if self.window.view_mode != "gallery":
            self.window._toggle_gallery_view()
            self._pump_until(lambda: "spyro-game" in self.window._gallery_visible_ids)
        self.window._gallery_cards[("main", "spyro-game")]["canvas"].event_generate(
            "<Button-1>"
        )
        self.root.update()
        self._acceptance_screenshot("texture-browser")
        self.window._workspace_back()
        self.root.update()
        self.assertEqual(self.window._encyclopedia_entity_id, spyro)
        self.assertEqual(self.window._encyclopedia_collection.get_children(), ("spyro-game",))
        self.window._workspace_forward()
        self.root.update()
        self.assertEqual(self.window.workspace_title.get(), "Textures")

        self.window.open_game_library()
        self.root.update()
        game = next(
            item for item in self.window._game_library_rows
            if item["title"] == "Neopets: The Darkest Faerie"
        )
        self.window.open_game_encyclopedia(game["id"])
        self.root.update()
        self.assertIsNone(self.window._encyclopedia_entity_id)
        self.assertEqual(
            {item["id"] for item in self.window._encyclopedia_entities}, {farm},
        )
        self.assertEqual(self.window._encyclopedia_collection.get_children(), ())
        self.window._open_workspace_overview()
        self._pump_until(lambda: len(self.window._cover_card_images) == 2)
        self.assertEqual(
            self.window._cover_card_signatures[
                next(item["id"] for item in self.window._recent_games
                     if item["title"] == "Spyro: A Hero's Tail")
            ][0],
            str(exact_cover),
        )

    def test_save_is_responsive_retains_undo_and_detects_concurrent_changes(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="save-target", related=[])])
        token = database.create_undo_capture(("description",), texture_ids=["save-target"])
        database.update_texture_fields("save-target", {"description": "First edit"})
        self.window._push_sqlite_delta("Edit", token)
        destination = Path(self.temporary.name) / "responsive.ps2tdb"
        started = threading.Event()
        release = threading.Event()
        original_backup = app.SQLiteCatalog.backup_to
        ticks = []

        def delayed_backup(catalog, *args, **kwargs):
            result = original_backup(catalog, *args, **kwargs)
            started.set()
            if not release.wait(5):
                raise TimeoutError("test did not release save worker")
            return result

        def during_save():
            if not started.is_set():
                self.root.after(25, during_save)
                return
            ticks.append(started.is_set())
            database.update_texture_fields("save-target", {"description": "Later edit"})
            release.set()

        with patch.object(app.SQLiteCatalog, "backup_to", delayed_backup):
            self.root.after(100, during_save)
            self.assertTrue(self.window._save_working_database(destination))
        self.assertEqual(ticks, [True])
        self.assertTrue(self.window._sqlite_dirty)
        self.assertEqual(len(self.window._sqlite_undo_history), 1)
        self.assertEqual(database.get_texture("save-target")["description"], "Later edit")
        with app.SQLiteCatalog(destination) as saved:
            self.assertEqual(saved.get_texture("save-target")["description"], "First edit")

    def test_successful_save_preserves_undo_and_metadata(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="saved-metadata", related=[])])
        database.register_contributor("save-author", "Author")
        database.record_revision("saved-metadata", {"description": "History"}, "save-author")
        token = database.create_undo_capture(("description",), texture_ids=["saved-metadata"])
        database.update_texture_fields("saved-metadata", {"description": "Saved edit"})
        self.window._push_sqlite_delta("Edit", token)
        destination = Path(self.temporary.name) / "metadata.ps2tdb"
        self.window.refresh()
        with patch.object(self.window, "refresh", side_effect=AssertionError("full refresh")):
            self.assertTrue(self.window._save_working_database(destination))
        self.assertFalse(self.window._sqlite_dirty)
        self.assertNotIn("Unsaved changes", self.window.status.get())
        self.assertTrue(self.window.status.get().endswith(str(destination.resolve())))
        self.assertEqual(self.root.title(), "PS2 Texture Database — metadata.ps2tdb")
        self.assertEqual(len(self.window._sqlite_undo_history), 1)
        with app.SQLiteCatalog(destination) as saved:
            self.assertEqual(saved.get_texture("saved-metadata")["description"], "Saved edit")
            self.assertEqual(saved.revision_history("saved-metadata")[0]["contributor_id"],
                             "save-author")
        self.window.undo_catalog_change()
        self.assertTrue(self.window._sqlite_dirty)
        self.assertEqual(database.get_texture("saved-metadata")["description"],
                         "Original description")

    def test_unchanged_save_checks_external_changes_without_copying(self):
        destination = Path(self.temporary.name) / "unchanged.ps2tdb"
        self.window.sqlite_catalog.import_records([self.record(id="unchanged", related=[])])
        self.assertTrue(self.window._save_working_database(destination))
        with patch.object(app.SQLiteCatalog, "backup_to", side_effect=AssertionError("copied")):
            self.assertTrue(self.window.save_database())
            with destination.open("ab") as stream:
                stream.write(b"external")
            with patch.object(app.messagebox, "showerror") as error:
                self.assertFalse(self.window.save_database())
            error.assert_called_once()
        self.assertTrue(destination.read_bytes().endswith(b"external"))

    def test_save_rejects_close_and_database_replacement(self):
        destination = Path(self.temporary.name) / "guarded.ps2tdb"
        original_backup = app.SQLiteCatalog.backup_to
        release = threading.Event()
        checks = []

        def delayed_backup(catalog, *args, **kwargs):
            if not release.wait(5):
                raise TimeoutError("test did not release save worker")
            return original_backup(catalog, *args, **kwargs)

        def during_save():
            checks.append(self.window.confirm_replace_catalog())
            self.window.close()
            checks.append(self.root.winfo_exists())
            release.set()

        with (
            patch.object(app.SQLiteCatalog, "backup_to", delayed_backup),
            patch.object(app.messagebox, "showinfo"),
        ):
            self.root.after(100, during_save)
            self.assertTrue(self.window._save_working_database(destination))
        self.assertEqual(checks, [False, 1])

    def test_opening_closed_wal_catalog_does_not_leave_sidecars(self):
        source = Path(self.temporary.name) / "wal-source.ps2tdb"
        with app.SQLiteCatalog(source) as catalog:
            catalog.import_records([self.record(id="wal-source", related=[])])
        self.window._install_working_database(source)
        self.window.database_path = source
        self.assertFalse(Path(f"{source}-wal").exists())
        self.assertFalse(Path(f"{source}-shm").exists())
        self.assertTrue(self.window._save_working_database(source))
        with app.SQLiteCatalog(source) as catalog:
            self.assertIsNotNone(catalog.get_texture("wal-source"))

    def test_opening_live_wal_catalog_includes_uncheckpointed_records(self):
        source = Path(self.temporary.name) / "live-source.ps2tdb"
        with app.SQLiteCatalog(source) as writer:
            writer.import_records([self.record(id="live-source", related=[])])
            self.window._install_working_database(source)
            self.assertIsNotNone(self.window.sqlite_catalog.get_texture("live-source"))

    def test_cancel_after_snapshot_preserves_existing_destination(self):
        destination = Path(self.temporary.name) / "cancel.ps2tdb"
        destination.write_bytes(b"previous")
        original_backup = app.SQLiteCatalog.backup_to
        started = threading.Event()
        release = threading.Event()

        def delayed_backup(catalog, *args, **kwargs):
            result = original_backup(catalog, *args, **kwargs)
            started.set()
            if not release.wait(5):
                raise TimeoutError("test did not release save worker")
            return result

        def cancel_save():
            if not started.is_set():
                self.root.after(25, cancel_save)
                return
            self.window._save_cancel.set()
            release.set()

        self.window._sqlite_dirty = True
        with patch.object(app.SQLiteCatalog, "backup_to", delayed_backup):
            self.root.after(50, cancel_save)
            self.assertFalse(self.window._save_working_database(destination))
        self.assertEqual(destination.read_bytes(), b"previous")
        self.assertTrue(self.window._sqlite_dirty)
        self.assertEqual(list(destination.parent.glob(".cancel.ps2tdb.*")), [])

    def test_failed_or_canceled_save_preserves_destination_and_dirty_history(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="failure-target", related=[])])
        token = database.create_undo_capture(("description",), texture_ids=["failure-target"])
        database.update_texture_fields("failure-target", {"description": "Unsaved"})
        self.window._push_sqlite_delta("Edit", token)
        destination = Path(self.temporary.name) / "failure.ps2tdb"
        destination.write_bytes(b"previous")
        with (
            patch.object(app.SQLiteCatalog, "backup_to", side_effect=OSError("disk full")),
            patch.object(app.messagebox, "showerror") as error,
        ):
            self.assertFalse(self.window._save_working_database(destination))
        error.assert_called_once()
        self.assertEqual(destination.read_bytes(), b"previous")
        self.assertTrue(self.window._sqlite_dirty)
        self.assertEqual(len(self.window._sqlite_undo_history), 1)
        self.assertIsNone(self.window.database_path)

        def cancel_backup(_catalog, _filename, *, progress_callback, cancel_event):
            cancel_event.set()
            raise InterruptedError("canceled")

        with patch.object(app.SQLiteCatalog, "backup_to", cancel_backup):
            self.assertFalse(self.window._save_working_database(destination))
        self.assertEqual(destination.read_bytes(), b"previous")
        self.assertTrue(self.window._sqlite_dirty)
        self.assertEqual(len(self.window._sqlite_undo_history), 1)

    def test_external_change_during_save_is_not_overwritten(self):
        destination = Path(self.temporary.name) / "external.ps2tdb"
        self.window.sqlite_catalog.import_records([self.record(id="external", related=[])])
        self.assertTrue(self.window._save_working_database(destination))
        self.window._sqlite_dirty = True
        original_backup = app.SQLiteCatalog.backup_to
        changed = threading.Event()
        release = threading.Event()

        def delayed_backup(catalog, *args, **kwargs):
            changed.set()
            if not release.wait(5):
                raise TimeoutError("test did not release save worker")
            return original_backup(catalog, *args, **kwargs)

        def modify_destination():
            self.assertTrue(changed.is_set())
            with destination.open("ab") as stream:
                stream.write(b"external")
            release.set()

        with (
            patch.object(app.SQLiteCatalog, "backup_to", delayed_backup),
            patch.object(app.messagebox, "showerror") as error,
        ):
            self.root.after(100, modify_destination)
            self.assertFalse(self.window.save_database())
        error.assert_called_once()
        self.assertTrue(destination.read_bytes().endswith(b"external"))
        self.assertTrue(self.window._sqlite_dirty)

    def test_sqlite_startup_does_not_snapshot_legacy_catalog(self):
        root = app.tk.Tk()
        try:
            with patch.object(
                TextureDatabaseApp, "_catalog_snapshot",
                side_effect=AssertionError("legacy snapshot used"),
            ), patch.object(
                TextureCatalog, "load", side_effect=AssertionError("legacy loader used"),
            ):
                TextureDatabaseApp(root)
        finally:
            root.destroy()

    def test_sqlite_lifecycle_browse_and_edit_do_not_materialize_legacy_catalog(self):
        source = Path(self.temporary.name) / "source.ps2tdb"
        destination = Path(self.temporary.name) / "saved.ps2tdb"
        with app.SQLiteCatalog(source) as database:
            database.import_records([
                self.record(id=f"bounded-{index}", file_name=f"{index}.png",
                            pcsx2_identifier=f"target-{index}", related=[])
                for index in range(3)
            ])

        original_init = TextureCatalog.__init__

        def reject_nonempty_catalog(instance, textures=(), folders=()):
            if textures != () or folders != ():
                raise AssertionError("legacy catalog materialization")
            original_init(instance)

        with (
            patch.object(TextureCatalog, "__init__", reject_nonempty_catalog),
            patch.object(TextureCatalog, "load", side_effect=AssertionError("legacy load")),
            patch.object(TextureCatalog, "search", side_effect=AssertionError("legacy search")),
            patch.object(self.window, "_catalog_snapshot",
                         side_effect=AssertionError("legacy snapshot")),
            patch.object(self.window, "_load_catalog_contribution",
                         side_effect=AssertionError("legacy contribution adapter")),
            patch.object(app.filedialog, "askopenfilename", return_value=str(source)),
            patch.object(self.window, "confirm_replace_catalog", return_value=True),
        ):
            self.window.open_database()
            self.window.page_size = 1
            self.window.refresh()
            self.assertEqual(len(self.window.table.get_children()), 1)
            self.window.current_page = 3
            self.window.refresh()
            self.assertEqual(len(self.window.table.get_children()), 1)
            self.window.view_mode = "gallery"
            self.window.refresh()
            self.assertLessEqual(len(self.window._gallery_visible_ids), app.MAX_GALLERY_ITEMS)
            self.window.view_mode = "table"
            self.window.refresh()
            self.window.search_var.set("GUI Test Game")
            self.window.select_all_matching()
            database = self.window.sqlite_catalog
            token = self.window._capture_bulk_selection(("description",))
            database.update_textures_fields(
                database.undo_capture_texture_ids(token), {"description": "Edited"},
            )
            self.window._push_sqlite_delta("Bulk edit", token)
            self.window.undo_catalog_change()
            self.window.redo_catalog_change()
            self.assertTrue(self.window._save_working_database(destination))
            self.window.open_database()
            self.assertEqual(self.window.sqlite_catalog.table_count("textures"), 3)
        with app.SQLiteCatalog(destination) as saved:
            for index in range(3):
                self.assertEqual(saved.get_texture(f"bounded-{index}")["description"], "Edited")

    def test_refresh_queries_sqlite_without_searching_compatibility_catalog(self):
        query_count = []
        original_query_page = app.SQLiteCatalog.query_page

        def query_page(database, **options):
            query_count.append(options)
            return original_query_page(database, **options)

        with (
            patch.object(
                app.SQLiteCatalog, "query_page", query_page,
            ),
            patch.object(
                TextureCatalog, "search",
                side_effect=AssertionError("in-memory catalog search used"),
            ),
        ):
            self.window.refresh()
        self.assertEqual(len(query_count), 1)
        self.assertEqual(self.window.catalog.textures, [])

    def test_rapid_search_debounces_and_stale_query_cannot_replace_newer_results(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="slow-match", game="SlowToken", file_name="slow.png",
                        pcsx2_identifier="slow-target", related=[]),
            self.record(id="wanted-match", game="WantedToken", file_name="wanted.png",
                        pcsx2_identifier="wanted-target", related=[]),
        ])
        self.window.refresh()
        self.root.update()
        query_started = threading.Event()
        release_query = threading.Event()
        queried = []
        original_query_page = app.SQLiteCatalog.query_page

        def delayed_query(reader, **options):
            query = options["query"]
            queried.append(query)
            if query == "SlowToken":
                query_started.set()
                release_query.wait(2)
            return original_query_page(reader, **options)

        with patch.object(app.SQLiteCatalog, "query_page", delayed_query):
            self.window.search_var.set("SlowToken")
            self._pump_until(query_started.is_set)
            old_task = self.window._sqlite_query_task
            self.window.search_var.set("WantedToken")
            self.window.search_var.set("WantedToken ")
            self.assertTrue(old_task["cancel"].is_set())
            release_query.set()
            debounce_start = time.monotonic()
            while time.monotonic() - debounce_start < 0.1:
                self.root.update()
                time.sleep(0.005)
            self.assertEqual(queried, ["SlowToken"])
            self._pump_until(
                lambda: self.window._sqlite_query_task is None
                and self.window._sqlite_query_pending is None
                and self.window._sqlite_search_debounce_after is None
            )
        self.assertEqual(queried.count("SlowToken"), 1)
        self.assertEqual(queried[-1], "WantedToken ")
        self.assertEqual(self.window.table.get_children(), ("wanted-match",))
        self.assertIn("1 matching", self.window.status.get())

    def test_database_switch_cancels_worker_and_discards_old_catalog_results(self):
        source = Path(self.temporary.name) / "replacement.ps2tdb"
        with app.SQLiteCatalog(source) as incoming:
            incoming.import_records([
                self.record(id="new-database-row", game="NewDatabase",
                            file_name="new.png", pcsx2_identifier="new-target", related=[]),
            ])
        self.window.sqlite_catalog.import_records([
            self.record(id="old-database-row", game="OldDatabase",
                        file_name="old.png", pcsx2_identifier="old-target", related=[]),
        ])
        self.window.refresh()
        self.root.update()
        query_started = threading.Event()
        release_query = threading.Event()
        original_query_page = app.SQLiteCatalog.query_page

        def blocked_query(reader, **options):
            if options["query"] == "OldDatabase":
                query_started.set()
                release_query.wait(2)
            return original_query_page(reader, **options)

        with (
            patch.object(app.SQLiteCatalog, "query_page", blocked_query),
            patch.object(app.filedialog, "askopenfilename", return_value=str(source)),
            patch.object(self.window, "confirm_replace_catalog", return_value=True),
        ):
            self.window.search_var.set("OldDatabase")
            self._pump_until(query_started.is_set)
            self.window.open_database()
            self.assertTrue(self.window._sqlite_query_task["cancel"].is_set())
            release_query.set()
            self.window.search_var.set("")
            self._pump_until(
                lambda: self.window._sqlite_query_task is None
                and self.window._sqlite_query_pending is None
                and self.window._sqlite_search_debounce_after is None
            )
        self.assertEqual(self.window.table.get_children(), ("new-database-row",))
        self.assertEqual(self.window.sqlite_catalog.table_count("textures"), 1)

    def test_stale_refresh_is_discarded_after_concurrent_metadata_edit(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="concurrent-row", game="BeforeEdit", related=[]),
        ])
        self.window.refresh()
        self.root.update()
        query_started = threading.Event()
        release_query = threading.Event()
        original_query_page = app.SQLiteCatalog.query_page
        first_query = True

        def blocked_query(reader, **options):
            nonlocal first_query
            if options["query"] == "BeforeEdit" and first_query:
                first_query = False
                query_started.set()
                release_query.wait(2)
            return original_query_page(reader, **options)

        with patch.object(app.SQLiteCatalog, "query_page", blocked_query):
            self.window.search_var.set("BeforeEdit")
            self._pump_until(query_started.is_set)
            database.update_texture_fields("concurrent-row", {"game": "AfterEdit"})
            self.window.refresh()
            release_query.set()
            self._pump_until(
                lambda: self.window._sqlite_query_task is None
                and self.window._sqlite_query_pending is None
                and self.window._sqlite_search_debounce_after is None
            )
        self.assertEqual(database.get_texture("concurrent-row")["game"], "AfterEdit")
        self.assertEqual(self.window.table.get_children(), ())

    def test_refresh_retries_when_metadata_changes_without_an_explicit_refresh(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="unrefreshed-row", game="BeforeEdit", related=[]),
        ])
        query_started = threading.Event()
        release_query = threading.Event()
        original_query_page = app.SQLiteCatalog.query_page
        query_values = []

        def blocked_query(reader, **options):
            query_values.append(options["query"])
            if options["query"] == "BeforeEdit" and not query_started.is_set():
                query_started.set()
                release_query.wait(2)
            return original_query_page(reader, **options)

        with patch.object(app.SQLiteCatalog, "query_page", blocked_query):
            self.window.search_var.set("BeforeEdit")
            self._pump_until(query_started.is_set)
            database.update_texture_fields("unrefreshed-row", {"game": "AfterEdit"})
            release_query.set()
            self._pump_until(
                lambda: self.window._sqlite_query_task is None
                and self.window._sqlite_query_pending is None
                and self.window._sqlite_search_debounce_after is None
            )
        self.assertEqual(database.get_texture("unrefreshed-row")["game"], "AfterEdit")
        self.assertEqual(self.window.table.get_children(), ())
        self.assertGreaterEqual(query_values.count("BeforeEdit"), 2)

    def test_shutdown_interrupts_and_joins_refresh_worker(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="closing-row", related=[])])
        query_started = threading.Event()
        original_query_page = app.SQLiteCatalog.query_page

        def waiting_query(reader, **options):
            query_started.set()
            task = self.window._sqlite_query_task
            task["cancel"].wait(2)
            if task["cancel"].is_set():
                raise sqlite3.OperationalError("interrupted")
            return original_query_page(reader, **options)

        with patch.object(app.SQLiteCatalog, "query_page", waiting_query):
            self.window.refresh()
            self._pump_until(query_started.is_set)
            thread = self.window._sqlite_query_task["thread"]
            self.window._cleanup_working_database_on_destroy(
                SimpleNamespace(widget=self.root)
            )
        self.assertFalse(thread.is_alive())
        self.assertIsNone(self.window._sqlite_query_task)
        self.assertIsNone(self.window._sqlite_query_pending)
        self.assertIsNone(self.window._sqlite_query_poll_after)
        self.assertTrue(self.window._sqlite_query_results.empty())
        self.window._cleanup_working_database()

    def test_stopping_catalog_readers_uses_a_bounded_gui_thread_wait(self):
        release_worker = threading.Event()
        worker = threading.Thread(target=release_worker.wait, daemon=True)
        worker.start()
        task = {
            "filename": str(self.window.sqlite_catalog.filename),
            "kind": "catalog_reader",
            "thread": worker,
            "connection": None,
        }
        self.window._sqlite_background_tasks.append(task)
        started = time.monotonic()
        self.window._stop_sqlite_background_tasks(
            self.window.sqlite_catalog.filename, wait=True,
        )
        elapsed = time.monotonic() - started
        self.assertTrue(task["closed"])
        self.assertTrue(worker.is_alive())
        self.assertLess(elapsed, 1.5)
        release_worker.set()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.window._sqlite_background_tasks.remove(task)

    def test_shutdown_defers_working_directory_cleanup_for_a_stalled_query(self):
        query_started = threading.Event()
        release_query = threading.Event()
        release_save = threading.Event()
        save_worker = threading.Thread(target=release_save.wait, daemon=True)
        save_worker.start()
        self.window._save_thread = save_worker
        self.window._save_cancel = threading.Event()
        original_query_page = app.SQLiteCatalog.query_page
        working_directory = self.window._sqlite_working_directory

        def blocked_query(reader, **options):
            query_started.set()
            release_query.wait()
            return original_query_page(reader, **options)

        with patch.object(app.SQLiteCatalog, "query_page", blocked_query):
            self.window.refresh()
            self._pump_until(query_started.is_set)
            query_task = self.window._sqlite_query_task
            query_thread = query_task["thread"]
            started = time.monotonic()
            self.window._cleanup_working_database()
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertTrue(query_thread.is_alive())
        self.assertTrue(save_worker.is_alive())
        self.assertTrue(Path(working_directory.name).exists())

        release_query.set()
        query_thread.join(timeout=3)
        self.assertFalse(query_thread.is_alive())
        self.assertTrue(Path(working_directory.name).exists())
        release_save.set()
        save_worker.join(timeout=3)
        self.assertFalse(save_worker.is_alive())
        deadline = time.monotonic() + 3
        while Path(working_directory.name).exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(Path(working_directory.name).exists())

    def test_root_destroy_defers_integrity_directory_and_finalizes_ui_on_main_thread(self):
        started = threading.Event()
        release = threading.Event()
        original = app.SQLiteCatalog.integrity_report
        finalized_on = []
        unraisable = []
        original_del = app.tk.Variable.__del__

        def blocked_report(catalog):
            started.set()
            if not release.wait(10):
                raise TimeoutError("test did not release integrity worker")
            return original(catalog)

        def record_finalizer(variable):
            finalized_on.append(threading.current_thread())
            original_del(variable)

        application = weakref.ref(self.window)
        root = weakref.ref(self.root)
        directory = Path(self.window._sqlite_working_directory.name)
        self.addCleanup(release.set)
        with patch.object(app.SQLiteCatalog, "integrity_report", blocked_report), \
                patch.object(app.tk.Variable, "__del__", record_finalizer), \
                patch.object(sys, "unraisablehook", unraisable.append):
            self.window.check_database_integrity()
            self.assertTrue(started.wait(3))
            worker = self.window._integrity_task["thread"]
            self.root.destroy()
            self.assertTrue(worker.is_alive())
            self.assertTrue(directory.exists())
            del self.window, self.root
            gc.collect()
            self.assertIsNone(application())
            self.assertIsNone(root())
            self.assertTrue(finalized_on)
            self.assertTrue(all(thread is threading.main_thread() for thread in finalized_on))
            release.set()
            worker.join(5)
            self.assertFalse(worker.is_alive())
            collector = threading.Thread(target=gc.collect)
            collector.start()
            collector.join(5)
            self.assertFalse(collector.is_alive())
            self.assertTrue(all(thread is threading.main_thread() for thread in finalized_on))
            self.assertEqual(unraisable, [])
        deadline = time.monotonic() + 3
        while directory.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(directory.exists())

    def test_shutdown_defers_scan_staging_until_integration_worker_exits(self):
        staging = Path(self.temporary.name) / "staging.sqlite"
        staging.write_bytes(b"staging")
        self.window._scan_staging_filename = str(staging)
        release = threading.Event()
        self.addCleanup(release.set)
        worker = threading.Thread(target=release.wait, daemon=True)
        worker.start()
        self.window._scan_integration_thread = worker
        self.window._cleanup_working_database()
        self.assertTrue(worker.is_alive())
        self.assertTrue(staging.exists())
        release.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        deadline = time.monotonic() + 3
        while staging.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(staging.exists())

    def test_shutdown_defers_scan_review_database_until_integration_worker_exits(self):
        review = Path(self.temporary.name) / "review.sqlite"
        review.write_bytes(b"review")
        release = threading.Event()
        self.addCleanup(release.set)
        worker = threading.Thread(target=release.wait, daemon=True)
        worker.start()
        self.window._scan_review_filename = str(review)
        self.window._scan_integration_thread = worker

        self.window._cleanup_working_database()

        self.assertTrue(worker.is_alive())
        self.assertTrue(review.exists())
        release.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        deadline = time.monotonic() + 3
        while review.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(review.exists())

    def test_scan_integration_registers_review_database_before_worker_starts(self):
        with patch.object(threading.Thread, "start"):
            self.window._start_scan_integration(Mock(), 0, quiet=True)

        review = self.window._scan_review_filename
        self.assertTrue(review)
        self.assertTrue(Path(review).exists())
        self.window._cleanup_working_database()
        self.assertFalse(Path(review).exists())

    def test_root_destroy_cancels_blocked_monitor_without_retaining_ui(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        cancellation = []
        unraisable = []

        def blocked_fingerprint(catalog, **options):
            cancellation.append(options["cancel_check"])
            started.set()
            if not release.wait(10):
                raise TimeoutError("test did not release monitor worker")
            try:
                catalog.connection.execute("SELECT 1").fetchone()
                return {"cancelled": True}
            finally:
                finished.set()

        self.addCleanup(release.set)
        application = weakref.ref(self.window)
        root = weakref.ref(self.root)
        directory = Path(self.window._sqlite_working_directory.name)
        with patch.object(
            app.SQLiteCatalog, "generate_missing_fingerprints", blocked_fingerprint,
        ), patch.object(sys, "unraisablehook", unraisable.append):
            self.window._start_monitor_fingerprint(self.window.sqlite_catalog.filename, ["id"])
            self.assertTrue(started.wait(3))
            worker = self.window._monitor_fingerprint_thread
            self.root.destroy()
            self.assertTrue(cancellation[0].is_set())
            self.assertTrue(worker.is_alive())
            self.assertTrue(directory.exists())
            del self.window, self.root
            gc.collect()
            self.assertIsNone(application())
            self.assertIsNone(root())
            release.set()
            worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertTrue(finished.is_set())
            collector = threading.Thread(target=gc.collect)
            collector.start()
            collector.join(5)
            self.assertFalse(collector.is_alive())
            self.assertEqual(unraisable, [])
        deadline = time.monotonic() + 3
        while directory.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(directory.exists())

    def test_shutdown_cancels_and_tracks_image_suggestion_generation(self):
        generation_started = threading.Event()

        def wait_for_cancel(_catalog, **options):
            generation_started.set()
            while not options["cancel_check"]():
                time.sleep(0.005)
            return {
                "processed": 0, "total": 1, "cancelled": True,
                "next_offset": None,
            }

        with patch.object(
            app.SQLiteCatalog, "generate_image_content_suggestions", wait_for_cancel,
        ):
            self.window._review_center_generate_image_suggestions()
            dialog = next(
                child for child in self.root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Generate image-content suggestions"
            )
            generate_button = next(
                child for child in dialog.winfo_children()[0].winfo_children()
                if isinstance(child, app.ttk.Frame)
            )
            start_button = generate_button.children["start"]
            start_button.invoke()
            deadline = time.monotonic() + 3
            while not generation_started.is_set() and time.monotonic() < deadline:
                self.root.update()
                time.sleep(0.005)
            self.assertTrue(generation_started.is_set())
            worker_task = next(
                task for task in self.window._sqlite_background_tasks
                if task.get("kind") == "image_content_generation"
            )
            worker = worker_task["thread"]
            self.window._cleanup_working_database()

        self.assertTrue(worker_task["cancel_event"].is_set())
        self.assertFalse(worker.is_alive())
        self.assertNotIn(worker_task, self.window._sqlite_background_tasks)

    def test_root_destroy_cancels_image_content_worker_without_late_tk_completion(self):
        generation_started = threading.Event()
        unraisable = []

        def wait_for_cancel(_catalog, **options):
            generation_started.set()
            deadline = time.monotonic() + 5
            while not options["cancel_check"]() and time.monotonic() < deadline:
                time.sleep(0.005)
            return {
                "processed": 0, "total": 1, "cancelled": True,
                "next_offset": None,
            }

        with patch.object(
            app.SQLiteCatalog, "generate_image_content_suggestions", wait_for_cancel,
        ), patch.object(sys, "unraisablehook", unraisable.append):
            self.window._review_center_generate_image_suggestions()
            dialog = next(
                child for child in self.root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Generate image-content suggestions"
            )
            start_button = next(
                child for child in dialog.winfo_children()[0].winfo_children()
                if isinstance(child, app.ttk.Frame)
            ).children["start"]
            start_button.invoke()
            deadline = time.monotonic() + 3
            while not generation_started.is_set() and time.monotonic() < deadline:
                self.root.update()
                time.sleep(0.005)
            self.assertTrue(generation_started.is_set())
            worker_task = next(
                task for task in self.window._sqlite_background_tasks
                if task.get("kind") == "image_content_generation"
            )
            worker = worker_task["thread"]
            cancel_event = worker_task["cancel_event"]
            self.root.destroy()
            self.assertTrue(cancel_event.is_set())
            worker.join(3)
            self.assertFalse(worker.is_alive())
            del start_button, dialog, self.window, self.root
            gc.collect()
            self.assertEqual(unraisable, [])

    def test_shutdown_joins_thumbnail_workers_and_prevents_restart(self):
        self.window._ensure_thumbnail_workers()
        self.window._ensure_game_cover_workers()
        workers = [
            *self.window._thumbnail_threads, *self.window._cover_thumbnail_workers,
        ]
        self.assertTrue(workers)
        self.window._cleanup_working_database()
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.window._ensure_thumbnail_workers()
        self.window._ensure_game_cover_workers()
        self.assertEqual(self.window._thumbnail_threads, [])
        self.assertEqual(self.window._cover_thumbnail_workers, [])

    def test_organization_workspace_previews_cataloged_file_and_folder_tree(self):
        source = Path(self.temporary.name) / "textures" / "00000000ABCDEF01.png"
        source.parent.mkdir()
        source.write_bytes(b"workspace preview")
        self.window.sqlite_catalog.import_records([
            self.record(
                path=str(source), file_name=source.name,
                file_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                related=[],
            )
        ])
        self.window.refresh()
        self.window.table.selection_set("gui-texture-a")

        self.window.open_organization_workspace()
        self.root.update()
        dialog = next(
            widget for widget in self.root.winfo_children()
            if isinstance(widget, app.tk.Toplevel)
            and widget.title() == "Texture organization"
        )
        widgets = []

        def collect(parent):
            for child in parent.winfo_children():
                widgets.append(child)
                collect(child)

        collect(dialog)
        preview = next(
            widget for widget in widgets
            if isinstance(widget, app.ttk.Treeview)
            and tuple(widget.cget("columns")) == (
                "source", "destination", "status", "metadata",
            )
        )
        folder_tree = next(
            widget for widget in widgets
            if isinstance(widget, app.ttk.Treeview)
            and widget.heading("#0")["text"] in ("Folder tree", "Proposed folder tree")
        )
        self.assertEqual(len(preview.get_children()), 1)
        values = preview.item(preview.get_children()[0], "values")
        self.assertEqual(Path(values[0]).name, source.name)
        self.assertIn("GUI Test Game", values[1])
        self.assertTrue(folder_tree.get_children())

    def test_add_file_writes_sqlite_and_undo_removes_the_record(self):
        texture_path = Path(self.temporary.name) / "new.png"
        texture_path.write_bytes(b"texture data")
        self.window._pcsx2_texture_directory = Path(self.temporary.name)
        file_dialog = Mock(return_value=str(texture_path))
        with (
            patch.object(app.filedialog, "askopenfilename", file_dialog),
            patch.object(app.simpledialog, "askstring", return_value="GUI Test Game"),
            patch.object(app, "_file_sha256", return_value="a" * 64),
            patch.object(app, "image_metadata", return_value={}),
        ):
            self.window.add_file()
        self.assertEqual(file_dialog.call_args.kwargs["initialdir"], self.temporary.name)
        self.assertIn(".dds", file_dialog.call_args.kwargs["filetypes"][0][1])
        self.assertEqual(self.window._recent_local_locations[0], self.temporary.name)
        self.assertEqual(self.window.sqlite_catalog.table_count("textures"), 1)
        self.assertEqual(self.window.catalog.textures, [])
        self.window.undo_catalog_change()
        self.assertEqual(self.window.sqlite_catalog.table_count("textures"), 0)

    def test_create_folder_and_undo_use_sqlite(self):
        with (
            patch.object(app.simpledialog, "askstring", return_value="New Folder"),
            patch.object(app.messagebox, "showinfo"),
        ):
            self.window.create_folder()
        self.assertEqual(
            self.window.sqlite_catalog.connection.execute(
                "SELECT name FROM folders WHERE name='New Folder'"
            ).fetchone()["name"],
            "New Folder",
        )
        self.assertEqual(self.window.catalog.folders, [])
        self.window.undo_catalog_change()
        self.assertIsNone(self.window.sqlite_catalog.connection.execute(
            "SELECT name FROM folders WHERE name='New Folder'"
        ).fetchone())

    def test_game_rename_and_serial_assignment_use_sqlite_transactions(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="unassigned", game="GUI Test Game",
                                             game_serial="", related=[])])
        self.window.refresh()
        label = next(label for label, identity in database.game_choices() if identity[0] == "name")
        self.window.game_filter.set(label)
        with (
            patch.object(app.simpledialog, "askstring", return_value="SLES-54321"),
            patch.object(app.messagebox, "askyesno", return_value=True),
        ):
            self.window.assign_game_serial()
        self.assertEqual(database.get_texture("unassigned")["game_serial"], "SLES-54321")
        self.assertEqual(self.window.catalog.textures, [])
        self.assertTrue(self.window._sqlite_dirty)

        self.window.refresh()
        label = next(label for label, identity in database.game_choices() if identity[0] == "serial")
        self.window.game_filter.set(label)
        with (
            patch.object(app.simpledialog, "askstring", return_value="Renamed Game"),
            patch.object(app.messagebox, "askyesno", return_value=True),
        ):
            self.window.rename_serial_group()
        self.assertEqual(database.get_texture("unassigned")["game"], "Renamed Game")
        self.assertEqual(self.window.catalog.textures, [])
        self.window.refresh()
        label = next(label for label, identity in database.game_choices() if identity[0] == "serial")
        self.window.game_filter.set(label)
        with (
            patch.object(app.simpledialog, "askstring", return_value="SLES-54322"),
            patch.object(app.messagebox, "askyesno", return_value=True),
        ):
            self.window.assign_game_serial()
        self.assertEqual(database.get_texture("unassigned")["game_serial"], "SLES-54322")
        self.window.refresh()
        label = next(label for label, identity in database.game_choices() if identity[0] == "serial")
        self.window.game_filter.set(label)
        with (
            patch.object(
                app.simpledialog, "askstring",
                side_effect=["PAL", "AABBCCDD", "1.02"],
            ),
            patch.object(app.messagebox, "askyesno", return_value=True),
        ):
            self.window.correct_game_release()
        updated = database.get_texture("unassigned")
        self.assertEqual((updated["region"], updated["executable_crc"], updated["revision"]),
                         ("PAL", "AABBCCDD", "1.02"))

    def test_relink_and_exports_use_authoritative_sqlite(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="exported", related=[])])
        database.register_contributor("gui-contributor", "GUI Contributor")
        database.record_revision("exported", {"note": "prior"}, "gui-contributor")
        self.window.refresh()
        self.window.table.selection_set("exported")

        texture_path = Path(self.temporary.name) / "replacement.png"
        texture_path.write_bytes(b"replacement texture")
        with (
            patch.object(app.filedialog, "askopenfilename", return_value=str(texture_path)),
            patch.object(app.messagebox, "askyesno", return_value=True),
            patch.object(app, "_file_sha256", return_value="f" * 64),
        ):
            self.window.relink_file()
        updated = database.get_texture("exported")
        self.assertEqual(updated["path"], str(texture_path.resolve()))
        self.assertEqual(updated["file_name"], "replacement.png")
        self.assertEqual(updated["pcsx2_identifier"], "replacement-a")
        self.assertEqual(self.window.catalog.textures, [])

        manifest = Path(self.temporary.name) / "selected.ps2tdb.json"
        with (
            patch.object(app.filedialog, "asksaveasfilename", return_value=str(manifest)),
            patch.object(app.messagebox, "showinfo"),
            patch.object(
                self.window, "_choose_contribution_export_scope",
                return_value={"texture_ids": ("exported",)},
            ),
        ):
            self.window.export_contribution()
        manifest_text = manifest.read_text(encoding="utf-8")
        self.assertNotIn(str(texture_path.resolve()), manifest_text)
        manifest_data = json.loads(manifest_text)
        self.assertEqual(len(manifest_data["textures"]), 1)
        self.assertEqual(manifest_data["revisions"][0]["contributor_id"], "gui-contributor")

        report = Path(self.temporary.name) / "report.txt"
        with (
            patch.object(app.filedialog, "asksaveasfilename", return_value=str(report)),
            patch.object(app.messagebox, "showinfo"),
        ):
            self.window.export_report()
        report_text = report.read_text(encoding="utf-8")
        self.assertIn("PCSX2 replacement identifier: replacement-a", report_text)
        self.assertIn("replacement.png", report_text)

    def test_individual_game_sqlite_export_reopens(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="game-export", related=[])])
        self.window.refresh()
        label = next(label for label, _identity in database.game_choices())
        self.window.game_filter.set(label)
        destination = Path(self.temporary.name) / "game.ps2tdb"
        with (
            patch.object(app.filedialog, "asksaveasfilename", return_value=str(destination)),
            patch.object(app.messagebox, "showinfo"),
        ):
            self.window.export_game_database()
        with app.SQLiteCatalog(destination) as exported:
            self.assertEqual(exported.table_count("textures"), 1)
            self.assertEqual(exported.get_texture("game-export")["pcsx2_identifier"], "replacement-a")
        self.assertEqual(self.window.catalog.textures, [])

    def test_selected_texture_export_is_scoped_and_sqlite_backed(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="selected-export", related=[]),
            self.record(id="not-selected", file_name="other.png",
                        pcsx2_identifier="other-target", related=[]),
        ])
        self.window.refresh()
        self.window.table.selection_set("selected-export")
        destination = Path(self.temporary.name) / "selection.ps2tdb"
        with (
            patch.object(app.filedialog, "asksaveasfilename", return_value=str(destination)),
            patch.object(app.messagebox, "showinfo"),
        ):
            self.window.export_selected_data()
        with app.SQLiteCatalog(destination) as exported:
            self.assertEqual(exported.table_count("textures"), 1)
            self.assertIsNotNone(exported.get_texture("selected-export"))
            self.assertIsNone(exported.get_texture("not-selected"))

    def test_compare_and_merge_use_sqlite_and_keep_source_unchanged(self):
        source = Path(self.temporary.name) / "incoming.ps2tdb"
        current_record = self.record(related=[])
        incoming_conflict = self.record(
            id="incoming-a", description="Incoming description", path="/other/user/a.png",
            related=[],
        )
        incoming_new = self.record(
            id="incoming-b", file_name="b.png", pcsx2_identifier="replacement-b",
            file_sha256="f" * 64, path="/other/user/b.png",
            related=[{"id": "incoming-a", "relation": "same_scene"}],
        )
        with app.SQLiteCatalog(source) as incoming:
            incoming.import_records([incoming_conflict, incoming_new])
            incoming.register_contributor("community", "Community Curator")
            incoming.record_revision(
                "incoming-a", {"description": "Historical incoming description"},
                "community", "accepted",
            )
        source_before = source.read_bytes()
        self.window.sqlite_catalog.import_records([current_record])
        with (
            patch.object(app.filedialog, "askopenfilename", return_value=str(source)),
            patch.object(self.window, "_show_database_comparison") as show_comparison,
            patch.object(TextureCatalog, "__init__",
                         side_effect=AssertionError("legacy catalog materialization")),
            patch.object(TextureCatalog, "load", side_effect=AssertionError("full load used")),
            patch.object(
                self.window, "_load_catalog_contribution",
                side_effect=AssertionError("legacy contribution adapter used"),
            ),
        ):
            self.window.compare_database()
        comparison = show_comparison.call_args.args[0]
        self.assertEqual(comparison["new_count"], 1)
        self.assertEqual(comparison["different_count"], 1)
        self.assertEqual(self.window.sqlite_catalog.table_count("textures"), 1)

        preview = Mock()
        preview.winfo_exists.return_value = False
        conflict = comparison["differences"][0]
        choices = {
            conflict["incoming_id"]: {
                "action": "update", "target_id": conflict["current_id"],
                "fields": {"description": "incoming"},
            },
        }
        with (
            patch.object(app.filedialog, "askopenfilename", return_value=str(source)),
            patch.object(self.window, "_show_database_comparison", return_value=preview),
            patch.object(self.window, "_resolve_sqlite_merge_conflicts", return_value=choices),
            patch.object(self.window.root, "wait_window"),
            patch.object(app.messagebox, "askyesno", return_value=True),
            patch.object(app.messagebox, "showinfo"),
            patch.object(TextureCatalog, "__init__",
                         side_effect=AssertionError("legacy catalog materialization")),
            patch.object(TextureCatalog, "load", side_effect=AssertionError("full load used")),
            patch.object(TextureCatalog, "save", side_effect=AssertionError("catalog rebuild used")),
            patch.object(
                self.window, "_load_catalog_contribution",
                side_effect=AssertionError("legacy contribution adapter used"),
            ),
        ):
            self.window.merge_database()
        self.addCleanup(self.window._last_merge_backup.unlink, missing_ok=True)
        self.assertEqual(self.window.sqlite_catalog.table_count("textures"), 2)
        identifiers = {
            row["pcsx2_identifier"] for row in self.window.sqlite_catalog.connection.execute(
                "SELECT pcsx2_identifier FROM textures ORDER BY pcsx2_identifier"
            )
        }
        self.assertEqual(identifiers, {"replacement-a", "replacement-b"})
        self.assertEqual(
            self.window.sqlite_catalog.connection.execute(
                "SELECT COUNT(*) FROM visual_asset_textures"
            ).fetchone()[0],
            2,
        )

        self.assertEqual(
            self.window.sqlite_catalog.get_texture("gui-texture-a")["description"],
            "Incoming description",
        )
        self.assertEqual(self.window.sqlite_catalog.get_texture("incoming-b")["path"], "")
        history = self.window.sqlite_catalog.revision_history("gui-texture-a")
        self.assertTrue(any(row["contributor_id"] == "community" for row in history))
        self.assertTrue(any(row["moderation_status"] == "accepted" for row in history))
        self.assertEqual(
            self.window.sqlite_catalog.connection.execute(
                "SELECT relation_type FROM texture_relationships"
            ).fetchone()["relation_type"],
            "same_scene",
        )
        self.assertEqual(source.read_bytes(), source_before)
        self.assertTrue(self.window._last_merge_backup.is_file())

        destination = Path(self.temporary.name) / "merged.ps2tdb"
        self.window.database_path = destination
        self.assertTrue(self.window._save_working_database(destination))
        with app.SQLiteCatalog(destination) as reopened:
            self.assertEqual(reopened.table_count("textures"), 2)
            self.assertEqual(reopened.get_texture("incoming-b")["path"], "")
            self.assertTrue(any(
                row["contributor_id"] == "community"
                for row in reopened.revision_history("gui-texture-a")
            ))
            self.assertEqual(
                reopened.connection.execute(
                    "SELECT relation_type FROM texture_relationships"
                ).fetchone()["relation_type"],
                "same_scene",
            )

        preview.winfo_exists.return_value = False
        with (
            patch.object(app.filedialog, "askopenfilename", return_value=str(source)),
            patch.object(self.window, "_show_database_comparison", return_value=preview),
            patch.object(self.window, "_resolve_sqlite_merge_conflicts", return_value={}),
            patch.object(self.window.root, "wait_window"),
            patch.object(app.messagebox, "askyesno", return_value=True),
            patch.object(app.messagebox, "showinfo"),
        ):
            self.window.merge_database()
        self.assertEqual(self.window.sqlite_catalog.table_count("textures"), 2)

    def test_selected_entity_export_uses_portable_metadata_manifest(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(path="/private/texture.png", related=[]),
        ])
        entity_id = database.create_entity("Export target", "Character")
        database.associate_texture("gui-texture-a", entity_id)
        self.window._encyclopedia_entity_id = entity_id
        destination = Path(self.temporary.name) / "selected.ps2tdb.json"

        with (
            patch.object(app.messagebox, "askyesno", side_effect=(False, False)),
            patch.object(app.filedialog, "asksaveasfilename", return_value=str(destination)),
            patch.object(app.messagebox, "showinfo") as showinfo,
        ):
            self.window.export_selected_entity()

        manifest_text = destination.read_text(encoding="utf-8")
        manifest = json.loads(manifest_text)
        self.assertEqual(
            [texture["id"] for texture in manifest["textures"]],
            ["gui-texture-a"],
        )
        self.assertNotIn("/private/texture.png", manifest_text)
        showinfo.assert_called_once()

    def test_merge_legacy_catalog_and_manifest_without_mutating_sources(self):
        legacy = Path(self.temporary.name) / "legacy.json"
        manifest = Path(self.temporary.name) / "community.ps2tdb.json"
        TextureCatalog([self.record(
            id="legacy-texture", file_name="legacy.png",
            pcsx2_identifier="legacy-target", path="/private/legacy.png", related=[],
        )]).save(legacy)
        with app.SQLiteCatalog(Path(self.temporary.name) / "manifest-source.ps2tdb") as source:
            source.import_records([self.record(
                id="manifest-texture", file_name="manifest.png",
                pcsx2_identifier="manifest-target", path="/private/manifest.png", related=[],
            )])
            source.export_manifest(manifest)
        source_snapshots = {path: path.read_bytes() for path in (legacy, manifest)}

        for selected in (legacy, manifest):
            preview = Mock()
            preview.winfo_exists.return_value = False
            with (
                patch.object(app.filedialog, "askopenfilename", return_value=str(selected)),
                patch.object(self.window, "_show_database_comparison", return_value=preview),
                patch.object(self.window.root, "wait_window"),
                patch.object(self.window, "_resolve_sqlite_merge_conflicts", return_value={}),
                patch.object(app.messagebox, "askyesno", return_value=True),
                patch.object(app.messagebox, "showinfo"),
            ):
                self.window.merge_database()

        self.assertEqual(self.window.sqlite_catalog.table_count("textures"), 2)
        self.assertEqual(self.window.sqlite_catalog.get_texture("legacy-texture")["path"], "")
        self.assertEqual(self.window.sqlite_catalog.get_texture("manifest-texture")["path"], "")
        self.assertEqual({path: path.read_bytes() for path in source_snapshots}, source_snapshots)

    def test_cancelled_merge_keeps_working_database_unchanged(self):
        source = Path(self.temporary.name) / "cancel-source.ps2tdb"
        with app.SQLiteCatalog(source) as incoming:
            incoming.import_records([self.record(
                id="cancel-incoming", file_name="new.png", pcsx2_identifier="new-target",
                related=[],
            )])
        before = self.window.sqlite_catalog.table_count("textures")
        preview = Mock()
        preview.winfo_exists.return_value = False
        with (
            patch.object(app.filedialog, "askopenfilename", return_value=str(source)),
            patch.object(self.window, "_show_database_comparison", return_value=preview),
            patch.object(self.window.root, "wait_window"),
            patch.object(app.messagebox, "askyesno", return_value=False),
            patch.object(self.window, "_merge_sqlite_import") as merge,
        ):
            self.window.merge_database()
        merge.assert_not_called()
        self.assertEqual(self.window.sqlite_catalog.table_count("textures"), before)

    def test_import_rejects_malformed_sqlite_without_modifying_source(self):
        source = Path(self.temporary.name) / "malformed.ps2tdb"
        connection = sqlite3.connect(source)
        connection.execute("CREATE TABLE games (not_a_catalog INTEGER)")
        connection.execute("CREATE TABLE textures (not_a_catalog INTEGER)")
        connection.execute("CREATE TABLE folders (not_a_catalog INTEGER)")
        connection.execute("PRAGMA user_version=4")
        connection.commit()
        connection.close()
        before = source.read_bytes()
        with self.assertRaises(ValueError):
            with app.TextureDatabaseApp._staged_sqlite_catalog(source):
                self.fail("malformed SQLite source was unexpectedly accepted")
        self.assertEqual(source.read_bytes(), before)

    def test_import_rejects_sqlite_triggers_and_views_before_staging(self):
        source = Path(self.temporary.name) / "schema-objects.ps2tdb"
        with app.SQLiteCatalog(source) as incoming:
            incoming.import_records([self.record(id="source-texture", related=[])])
            incoming.connection.execute(
                "CREATE TRIGGER untrusted_import_trigger AFTER INSERT ON textures "
                "BEGIN SELECT catalog_file_available('/path/not-to-be-probed'); "
                "UPDATE textures SET description='trigger ran' "
                "WHERE id='source-texture'; END"
            )
            incoming.connection.execute(
                "CREATE VIEW untrusted_import_view AS "
                "SELECT description FROM textures"
            )
            incoming.connection.execute("PRAGMA user_version = 3")
            incoming.connection.commit()
        before = source.read_bytes()

        calls = []
        original_file_available = app.SQLiteCatalog._file_available

        def track_file_available(catalog, path):
            calls.append(path)
            return original_file_available(catalog, path)

        with (
            patch.object(app.SQLiteCatalog, "_file_available", track_file_available),
            self.assertRaisesRegex(ValueError, "trigger/view"),
        ):
            with app.TextureDatabaseApp._staged_sqlite_catalog(source):
                self.fail("SQLite with trigger/view schema objects was accepted")

        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(calls, [])
        with closing(sqlite3.connect(source)) as connection, connection:
            self.assertEqual(
                connection.execute(
                    "SELECT description FROM textures WHERE id='source-texture'"
                ).fetchone()[0],
                "Original description",
            )

    def test_import_rejects_unsafe_table_and_index_ddl(self):
        unsafe_objects = (
            (
                "check-function-plain",
                "CREATE TABLE unsafe_check(value TEXT "
                "CHECK(catalog_file_available(value)))",
            ),
            (
                "check-function-double-quoted",
                'CREATE TABLE unsafe_check(value TEXT '
                'CHECK("catalog_file_available"/**/(\'/etc/passwd\')))',
            ),
            (
                "check-function-bracket-quoted",
                "CREATE TABLE unsafe_check(value TEXT "
                "CHECK([catalog_file_available]/**/('/etc/passwd')))",
            ),
            (
                "check-function-backtick-quoted",
                "CREATE TABLE unsafe_check(value TEXT "
                "CHECK(`catalog_file_available`/**/('/etc/passwd')))",
            ),
            (
                "generated-column",
                "CREATE TABLE unsafe_generated(value TEXT, derived TEXT "
                "GENERATED ALWAYS AS(length(value)) STORED)",
            ),
            (
                "expression-index",
                "CREATE INDEX unsafe_expression ON textures(length(description))",
            ),
            (
                "partial-index",
                "CREATE INDEX unsafe_partial ON textures(description) "
                "WHERE description IS NOT NULL",
            ),
        )
        for label, ddl in unsafe_objects:
            with self.subTest(schema=label):
                source = Path(self.temporary.name) / f"{label}.ps2tdb"
                with app.SQLiteCatalog(source) as incoming:
                    incoming.import_records([self.record(
                        id=f"source-{label}", related=[],
                    )])
                    incoming.connection.execute(ddl)
                    incoming.connection.execute("PRAGMA user_version = 3")
                    incoming.connection.commit()
                before = source.read_bytes()
                calls = []
                original_file_available = app.SQLiteCatalog._file_available

                def track_file_available(catalog, path):
                    calls.append(path)
                    return original_file_available(catalog, path)

                with (
                    patch.object(app.SQLiteCatalog, "_file_available", track_file_available),
                    self.assertRaises(ValueError),
                ):
                    with app.TextureDatabaseApp._staged_sqlite_catalog(source):
                        self.fail(f"unsafe {label} schema was accepted")
                self.assertEqual(source.read_bytes(), before)
                self.assertEqual(calls, [])

    def test_import_accepts_canonical_older_sqlite_schemas_without_source_mutation(self):
        for version in (1, 2, 3, 4):
            with self.subTest(version=version):
                source = Path(self.temporary.name) / f"version-{version}.ps2tdb"
                with app.SQLiteCatalog(source) as incoming:
                    incoming.import_records([self.record(
                        id=f"version-{version}-texture", related=[],
                    )])
                    incoming.register_contributor("legacy-curator", "Legacy Curator")
                    incoming.record_revision(
                        f"version-{version}-texture",
                        {"description": "Historical note"},
                        "legacy-curator",
                    )
                    connection = incoming.connection
                    connection.execute("PRAGMA foreign_keys = OFF")
                    for table in (
                        "entity_revisions", "entity_search_terms", "entity_categories",
                        "texture_categories", "texture_entity_associations",
                        "entity_relationships", "entity_games", "entity_aliases",
                        "entities", "categories", "entity_relation_types",
                        "texture_roles", "entity_types", "entity_identity_mappings",
                        "catalog_metadata",
                    ):
                        connection.execute(f"DROP TABLE {table}")
                    if version == 1:
                        connection.execute("DROP INDEX textures_path_key_idx")
                    if version < 3:
                        connection.execute("DROP INDEX textures_replacement_target_idx")
                    if version == 1:
                        connection.execute("ALTER TABLE textures DROP COLUMN local_path_key")
                    if version < 4:
                        connection.execute(
                            "ALTER TABLE textures DROP COLUMN pcsx2_identifier_explicit"
                        )
                    connection.execute(f"PRAGMA user_version = {version}")
                    connection.commit()
                before = source.read_bytes()

                with app.TextureDatabaseApp._staged_sqlite_catalog(source) as staged:
                    self.assertEqual(
                        staged.connection.execute("PRAGMA user_version").fetchone()[0],
                        app.SCHEMA_VERSION,
                    )
                    texture = staged.get_texture(f"version-{version}-texture")
                    self.assertEqual(texture["description"], "Original description")
                    self.assertTrue(texture["pcsx2_identifier_explicit"])
                    self.assertEqual(
                        staged.revision_history(f"version-{version}-texture")[0][
                            "contributor_id"
                        ],
                        "legacy-curator",
                    )
                self.assertEqual(source.read_bytes(), before)

                with app.SQLiteCatalog(source) as migrated:
                    self.assertEqual(
                        migrated.connection.execute("PRAGMA user_version").fetchone()[0],
                        app.SCHEMA_VERSION,
                    )
                migrated_source = source.read_bytes()
                with app.TextureDatabaseApp._staged_sqlite_catalog(source) as staged:
                    self.assertEqual(
                        staged.connection.execute("PRAGMA user_version").fetchone()[0],
                        app.SCHEMA_VERSION,
                    )
                    self.assertEqual(
                        staged.get_texture(f"version-{version}-texture")["description"],
                        "Original description",
                    )
                    self.assertEqual(
                        staged.revision_history(f"version-{version}-texture")[0][
                            "contributor_id"
                        ],
                        "legacy-curator",
                    )
                self.assertEqual(source.read_bytes(), migrated_source)

    def test_sqlite_merge_rolls_back_after_injected_insert_failure(self):
        source = Path(self.temporary.name) / "rollback-source.ps2tdb"
        with app.SQLiteCatalog(source) as incoming:
            incoming.import_records([self.record(
                id="rollback-incoming", file_name="new.png",
                pcsx2_identifier="new-target", related=[],
            )])
        database = self.window.sqlite_catalog
        before = database.table_count("textures")
        insert_record = database._insert_record

        def insert_then_fail(*args, **kwargs):
            insert_record(*args, **kwargs)
            raise sqlite3.IntegrityError("injected failure")

        with (
            app.TextureDatabaseApp._staged_sqlite_catalog(source) as incoming,
            patch.object(database, "_insert_record", side_effect=insert_then_fail),
            self.assertRaises(sqlite3.IntegrityError),
        ):
            self.window._merge_sqlite_import(incoming)
        self.assertEqual(database.table_count("textures"), before)
        backup = getattr(self.window, "_last_merge_backup", None)
        if backup is not None:
            backup.unlink(missing_ok=True)

    def test_conflict_dialog_applies_per_field_and_combine_tags(self):
        if os.environ.get("PS2TDB_ACCEPTANCE_GEOMETRY"):
            self.root.geometry(os.environ["PS2TDB_ACCEPTANCE_GEOMETRY"] + "+0+0")
        result = {
            "details_truncated": False, "ambiguous_count": 0,
            "differences": [{
                "incoming_id": "incoming", "current_id": "current",
                "file_name": "tree.png", "fields": ["description", "tags", "folder"],
                "field_keys": ["description", "tags", "folder"],
                "field_values": {
                    "description": {"current": "Existing note", "selected": "Incoming note"},
                    "tags": {"current": ["Tree"], "selected": ["Nature"]},
                    "folder": {"current": "World", "selected": "World/Trees"},
                },
            }],
        }

        def all_widgets(widget):
            found = [widget]
            for child in widget.winfo_children():
                found.extend(all_widgets(child))
            return found

        def resolve_dialog():
            window = next(
                child for child in self.root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
            )
            widgets = all_widgets(window)
            tree = next(widget for widget in widgets if isinstance(widget, app.ttk.Treeview))
            chooser = next(widget for widget in widgets if isinstance(widget, app.ttk.Combobox))
            buttons = {widget.cget("text"): widget for widget in widgets
                       if isinstance(widget, app.ttk.Button)}
            if os.environ.get("PS2TDB_ACCEPTANCE_SCREENSHOTS"):
                self.root.update()
                self._acceptance_screenshot("community-merge-review-light")
                self.window.toggle_theme()
                self.root.update()
                self._acceptance_screenshot("community-merge-review-dark")
                self.window.toggle_theme()
                self.root.update()
            for iid, decision in (
                ("conflict-0-0", "incoming"),
                ("conflict-0-1", "combine"),
                ("conflict-0-2", "combine"),
            ):
                tree.selection_set(iid)
                chooser.set(decision)
                buttons["Apply to selected"].invoke()
            buttons["Merge selected resolutions"].invoke()

        self.root.after(50, resolve_dialog)
        decisions = self.window._resolve_sqlite_merge_conflicts(result)
        self.assertEqual(decisions["incoming"]["action"], "update")
        self.assertEqual(decisions["incoming"]["target_id"], "current")
        self.assertEqual(
            decisions["incoming"]["fields"],
            {"description": "incoming", "tags": "combine", "folder": "combine"},
        )

    def test_entity_conflict_dialog_applies_identity_choices_per_entity(self):
        comparison = {
            "encyclopedia": {
                "differences": [{
                    "incoming_id": "incoming-same-id",
                    "current_id": "current-same-id",
                    "name": "Existing character",
                    "entity_type_id": "character",
                    "current": (
                        "character", "Existing character", "Old description",
                        "confirmed", "{}",
                    ),
                    "incoming": (
                        "character", "Incoming character", "New description",
                        "pending", '{"source":"community"}',
                    ),
                }],
                "ambiguous": [{
                    "incoming_id": "incoming-ambiguous",
                    "name": "Village",
                    "entity_type_id": "location",
                    "candidate_ids": ["village-a", "village-b"],
                    "candidate_count": 2,
                }],
            },
        }

        def all_widgets(widget):
            found = [widget]
            for child in widget.winfo_children():
                found.extend(all_widgets(child))
            return found

        def resolve_dialog():
            window = next(
                child for child in self.root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Resolve encyclopedia entities"
            )
            widgets = all_widgets(window)
            tree = next(widget for widget in widgets if isinstance(widget, app.ttk.Treeview))
            chooser = next(
                widget for widget in widgets
                if isinstance(widget, app.ttk.Combobox) and widget.cget("width") == 56
            )
            buttons = {widget.cget("text"): widget for widget in widgets
                       if isinstance(widget, app.ttk.Button)}

            keep_choice = next(
                value for value in chooser.cget("values")
                if value.startswith("Keep existing:")
            )
            chooser.set(keep_choice)
            buttons["Apply choice to selected entity"].invoke()

            tree.selection_set("entity-1")
            self.root.update()
            add_choice = (
                "Keep both: add incoming separately (preserves incoming fields)"
            )
            self.assertIn(add_choice, chooser.cget("values"))
            chooser.set(add_choice)
            buttons["Apply choice to selected entity"].invoke()
            buttons["Continue merge"].invoke()

        self.root.after(50, resolve_dialog)
        choices = self.window._resolve_sqlite_entity_conflicts(comparison)
        self.assertEqual(
            choices,
            {
                "incoming-same-id": {
                    "action": "keep", "target_id": "current-same-id",
                },
                "incoming-ambiguous": {"action": "add"},
            },
        )

    def test_entity_conflict_dialog_cancel_returns_none(self):
        comparison = {
            "encyclopedia": {
                "differences": [{
                    "incoming_id": "incoming",
                    "current_id": "current",
                    "name": "Character",
                    "entity_type_id": "character",
                    "current": ("character", "Character", "Old", "confirmed", "{}"),
                    "incoming": ("character", "Character", "New", "pending", "{}"),
                }],
                "ambiguous": [],
            },
        }

        def cancel_dialog():
            window = next(
                child for child in self.root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Resolve encyclopedia entities"
            )
            button = next(
                widget for widget in all_widgets(window)
                if isinstance(widget, app.ttk.Button) and widget.cget("text") == "Cancel"
            )
            button.invoke()

        def all_widgets(widget):
            found = [widget]
            for child in widget.winfo_children():
                found.extend(all_widgets(child))
            return found

        self.root.after(50, cancel_dialog)
        self.assertIsNone(self.window._resolve_sqlite_entity_conflicts(comparison))

    def test_entity_review_dialog_paginates_conflicts_and_preserves_choice_state(self):
        comparison = {
            "encyclopedia": {
                "differences": [],
                "ambiguous": [{
                    "incoming_id": f"incoming-{index}",
                    "name": f"Entity {index}",
                    "entity_type_id": "character",
                    "candidate_ids": [f"candidate-{index}"],
                    "candidate_count": 1,
                } for index in range(51)],
            },
        }

        def all_widgets(widget):
            found = [widget]
            for child in widget.winfo_children():
                found.extend(all_widgets(child))
            return found

        def navigate_dialog():
            window = next(
                child for child in self.root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Resolve encyclopedia entities"
            )
            widgets = all_widgets(window)
            tree = next(widget for widget in widgets if isinstance(widget, app.ttk.Treeview))
            chooser = next(
                widget for widget in widgets
                if isinstance(widget, app.ttk.Combobox) and widget.cget("width") == 56
            )
            buttons = {widget.cget("text"): widget for widget in widgets
                       if isinstance(widget, app.ttk.Button)}
            self.assertIn(
                "combine compatible description/metadata",
                next(widget.cget("text") for widget in widgets
                     if isinstance(widget, app.ttk.Label)
                     and "Field choices can" in widget.cget("text")),
            )
            add_choice = "Keep both: add incoming separately (preserves incoming fields)"
            chooser.set(add_choice)
            buttons["Apply choice to selected entity"].invoke()
            buttons["Next →"].invoke()
            self.assertEqual(tree.get_children(), ("entity-50",))
            status_label = next(
                widget for widget in widgets
                if isinstance(widget, app.ttk.Label) and widget.cget("textvariable")
                and window.getvar(widget.cget("textvariable")).startswith("Conflicts ")
            )
            self.assertEqual(
                window.getvar(status_label.cget("textvariable")),
                "Conflicts 51–51 of 51 shown (51 total)",
            )
            buttons["← Previous"].invoke()
            self.assertEqual(
                tree.item("entity-0", "values")[2],
                add_choice,
            )
            buttons["Cancel"].invoke()

        self.root.after(50, navigate_dialog)
        self.assertIsNone(self.window._resolve_sqlite_entity_conflicts(comparison))

    def test_ambiguous_candidate_limit_can_be_safely_skipped(self):
        comparison = {"encyclopedia": {"ambiguous": [{
            "incoming_id": "incoming-ambiguous",
            "name": "Unresolved character",
            "candidate_count": 21,
            "candidate_ids": [f"candidate-{index}" for index in range(20)],
        }]}}

        def all_widgets(widget):
            found = [widget]
            for child in widget.winfo_children():
                found.extend(all_widgets(child))
            return found

        def skip_record():
            window = next(
                child for child in self.root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Resolve encyclopedia entities"
            )
            widgets = all_widgets(window)
            chooser = next(
                widget for widget in widgets
                if isinstance(widget, app.ttk.Combobox) and widget.cget("width") == 56
            )
            chooser.set("Skip incoming entity and its links")
            buttons = {widget.cget("text"): widget for widget in widgets
                       if isinstance(widget, app.ttk.Button)}
            buttons["Apply choice to selected entity"].invoke()
            buttons["Continue merge"].invoke()

        self.root.after(50, skip_record)
        with patch.object(app.messagebox, "showwarning") as warning:
            choices = self.window._resolve_sqlite_entity_conflicts(comparison)
        warning.assert_not_called()
        self.assertEqual(
            choices,
            {"incoming-ambiguous": {"action": "skip"}},
        )

    def test_comparison_preview_includes_encyclopedia_counts_and_field_values(self):
        comparison = {
            "new_count": 0, "shared_count": 0, "different_count": 0,
            "ambiguous_count": 0, "new_textures": [], "differences": [], "ambiguous": [],
            "encyclopedia": {
                "new_count": 1, "shared_count": 0, "different_count": 1,
                "ambiguous_count": 1, "source_metadata_counts": {"entities": 2},
                "new_entities": [{
                    "incoming_id": "new-entity", "name": "Forest",
                    "entity_type_id": "location",
                }],
                "differences": [{
                    "incoming_id": "incoming", "current_id": "current",
                    "name": "Hero", "current": (
                        "character", "Hero", "Existing bio", "confirmed", "{}",
                    ), "incoming": (
                        "character", "Hero", "Incoming bio", "pending", "{}",
                    ),
                }],
                "ambiguous": [{
                    "incoming_id": "ambiguous", "name": "Castle",
                    "candidate_ids": ["castle-a"], "candidate_count": 1,
                }],
                "details_truncated": False,
            },
        }
        window = self.window._show_database_comparison(comparison)
        self.addCleanup(window.destroy)
        def all_widgets(widget):
            found = [widget]
            for child in widget.winfo_children():
                found.extend(all_widgets(child))
            return found

        text = next(
            widget for widget in all_widgets(window) if isinstance(widget, app.tk.Text)
        )
        content = text.get("1.0", "end")
        for expected in (
            "Encyclopedia entities:", "New: 1", "Metadata records",
            "Forest", "Incoming bio", "Existing bio", "Castle",
            "Existing entity unavailable",
        ):
            self.assertIn(expected, content)

    def test_open_edit_save_reopen_preserves_unrelated_sqlite_metadata(self):
        source = Path(self.temporary.name) / "source.ps2tdb"
        second = self.record(
            id="gui-texture-b", file_name="b.png", pcsx2_identifier="replacement-b",
            file_sha256="f" * 64, decoded_pixel_hash="b" * 64, related=[],
        )
        with app.SQLiteCatalog(source) as initial:
            initial.import_records([self.record(), second])
            initial.register_contributor("community", "Community Curator")
            initial.record_revision(
                "gui-texture-a", {"description": "Earlier contribution"},
                "community", "accepted",
            )
            original_relationships = [
                tuple(row) for row in initial.connection.execute(
                    "SELECT source_texture_id, target_texture_id, relation_type "
                    "FROM texture_relationships ORDER BY 1, 2, 3"
                )
            ]
            original_assets = [
                tuple(row) for row in initial.connection.execute(
                    "SELECT id, decoded_pixel_hash FROM visual_assets ORDER BY id"
                )
            ]

        with (
            patch.object(app.filedialog, "askopenfilename", return_value=str(source)),
            patch.object(TextureCatalog, "load", side_effect=AssertionError("full load used")),
        ):
            self.window.open_database()

        self.assertEqual(self.window.sqlite_catalog.table_count("textures"), 2)
        self.assertEqual(self.window.catalog.textures, [])
        self.assertEqual(
            self.window.sqlite_catalog.get_texture("gui-texture-a")["description"],
            "Original description",
        )

        self.window.table.selection_set("gui-texture-a")
        self.window.on_select()
        self.window.detail_vars["description"].set("Edited in the GUI")
        self.window.detail_vars["tags"].set("edited, retained")
        self.assertTrue(self.window.save_details())
        self.assertTrue(self.window._sqlite_dirty)
        self.assertEqual(
            self.window.sqlite_catalog.get_texture("gui-texture-a")["description"],
            "Edited in the GUI",
        )
        self.assertEqual(self.window.sqlite_catalog.get_texture("gui-texture-b")["description"],
                         second["description"])
        self.assertTrue(self.window.save_database())

        with app.SQLiteCatalog(source) as reopened:
            edited = reopened.get_texture("gui-texture-a")
            self.assertEqual(edited["description"], "Edited in the GUI")
            self.assertEqual(edited["tags"], ["edited", "retained"])
            self.assertEqual(edited["path"], self.record()["path"])
            self.assertEqual(edited["pcsx2_identifier"], "replacement-a")
            self.assertTrue(edited["pcsx2_identifier_explicit"])
            self.assertEqual(edited["file_sha256"], "a" * 64)
            self.assertEqual(edited["decoded_pixel_hash"], "b" * 64)
            self.assertEqual(edited["metadata"], {"source": "scanner"})
            self.assertEqual(reopened.get_texture("gui-texture-b")["description"],
                             second["description"])
            self.assertEqual(
                [tuple(row) for row in reopened.connection.execute(
                    "SELECT source_texture_id, target_texture_id, relation_type "
                    "FROM texture_relationships ORDER BY 1, 2, 3"
                )],
                original_relationships,
            )
            self.assertEqual(
                [tuple(row) for row in reopened.connection.execute(
                    "SELECT id, decoded_pixel_hash FROM visual_assets ORDER BY id"
                )],
                original_assets,
            )
            self.assertEqual(reopened.revision_history("gui-texture-a")[0]["contributor_id"],
                             "community")
            self.assertEqual(reopened.revision_history("gui-texture-a")[0]["moderation_status"],
                             "accepted")
            self.assertEqual(
                reopened.connection.execute("SELECT COUNT(*) FROM contributors").fetchone()[0],
                1,
            )

    def test_paged_selection_and_filtered_bulk_edit_support_undo_redo(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id=f"bulk-{index}", file_name=f"{index}.png",
                        pcsx2_identifier=f"bulk-target-{index}", related=[])
            for index in range(3)
        ])
        self.window.page_size = 1
        self.window.refresh()
        self.window.select_current_page()
        self.window.current_page = 2
        self.window.refresh()
        self.window.select_current_page()
        self.assertEqual(len(self.window._selected_texture_ids), 2)

        token = self.window._capture_bulk_selection(("tags",))
        database.update_textures_fields(
            database.undo_capture_texture_ids(token),
            {"tags": ["selected-page"]},
        )
        self.window._push_sqlite_delta("Bulk tag edit", token)
        self.assertEqual(
            sum("selected-page" in database.get_texture(f"bulk-{index}")["tags"]
                for index in range(3)),
            2,
        )
        self.window.undo_catalog_change()
        self.assertTrue(all(
            "selected-page" not in database.get_texture(f"bulk-{index}")["tags"]
            for index in range(3)
        ))
        with patch.object(app.messagebox, "showerror") as showerror:
            self.window.redo_catalog_change()
        showerror.assert_not_called()
        self.assertEqual(
            sum("selected-page" in database.get_texture(f"bulk-{index}")["tags"]
                for index in range(3)),
            2,
        )

        self.window.select_all_matching()
        self.assertTrue(self.window._select_all_matching)
        token = self.window._capture_bulk_selection(("description",))
        database.update_textures_fields(
            database.undo_capture_texture_ids(token),
            {"description": "All matching edited"},
        )
        self.window._push_sqlite_delta("Bulk description edit", token)
        self.assertEqual(
            sum(database.get_texture(f"bulk-{index}")["description"] == "All matching edited"
                for index in range(3)),
            3,
        )
        self.assertEqual(database.table_count("textures"), 3)
        destination = Path(self.temporary.name) / "bulk-edited.ps2tdb"
        self.assertTrue(self.window._save_working_database(destination))
        with app.SQLiteCatalog(destination) as reopened:
            self.assertTrue(all(
                reopened.get_texture(f"bulk-{index}")["description"] == "All matching edited"
                for index in range(3)
            ))

    def test_generic_sqlite_capture_is_dispatched_through_gui_undo_and_redo(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="generic-undo", related=[])])
        entity = database.create_entity("Undo Entity", "Character")
        related = database.create_entity("Related Entity", "Character")
        token = database.create_catalog_undo_capture()
        database.update_entity(entity, name="Changed Entity")
        database.add_entity_relationship(entity, related, "related to")
        category = database.add_category("Undo Test Category")
        database.assign_entity_category(entity, category)
        database.set_texture_category("generic-undo", category)
        database.associate_texture("generic-undo", entity, role="Character")
        database.add_folder("Undo/Virtual")
        self.window._push_sqlite_catalog_capture("Grouped metadata edit", token)

        with patch.object(app.messagebox, "showerror") as showerror:
            self.window.undo_catalog_change()
        showerror.assert_not_called()
        self.assertEqual(database.get_entity(entity)["name"], "Undo Entity")
        self.assertEqual(database.get_entity(entity)["relationships"], [])
        self.assertNotIn("Undo/Virtual", database.folders())
        with patch.object(app.messagebox, "showerror") as showerror:
            self.window.redo_catalog_change()
        showerror.assert_not_called()
        self.assertEqual(database.get_entity(entity)["name"], "Changed Entity")
        self.assertEqual(len(database.get_entity(entity)["relationships"]), 1)
        self.assertIn("Undo/Virtual", database.folders())

    def test_group_correction_is_one_reversible_action_and_keeps_earlier_history(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="group-a", related=[]),
            self.record(id="group-b", file_name="group-b.png",
                        pcsx2_identifier="group-target-b", related=[]),
        ])
        token = database.create_undo_capture(("description",), texture_ids=("group-a",))
        database.update_texture_fields("group-a", {"description": "First edit"})
        self.window._push_sqlite_delta("First edit", token)

        identity = ("serial", "SLUS-12345")
        token = database.create_undo_capture(("game",), game_identity=identity)
        database.update_game_group(identity, {"game": "Renamed Group"})
        self.window._push_sqlite_delta("Rename group", token)

        with patch.object(app.messagebox, "showerror") as showerror:
            self.window.undo_catalog_change()
        showerror.assert_not_called()
        self.assertEqual(database.get_texture("group-a")["game"], "GUI Test Game")
        self.assertEqual(len(self.window._sqlite_undo_history), 1)
        with patch.object(app.messagebox, "showerror") as showerror:
            self.window.undo_catalog_change()
        showerror.assert_not_called()
        self.assertEqual(database.get_texture("group-a")["description"], "Original description")
        with patch.object(app.messagebox, "showerror") as showerror:
            self.window.redo_catalog_change()
        showerror.assert_not_called()
        self.assertEqual(database.get_texture("group-a")["description"], "First edit")
        with patch.object(app.messagebox, "showerror") as showerror:
            self.window.redo_catalog_change()
        showerror.assert_not_called()
        self.assertEqual(database.get_texture("group-b")["game"], "Renamed Group")

        release_fields = ("region", "executable_crc", "revision")
        token = database.create_undo_capture(release_fields, game_identity=identity)
        database.update_game_group(identity, {"region": "NTSC-U"})
        self.window._push_sqlite_delta("Correct release", token)
        self.assertEqual(database.get_texture("group-a")["region"], "NTSC-U")
        with patch.object(app.messagebox, "showerror") as showerror:
            self.window.undo_catalog_change()
        showerror.assert_not_called()
        self.assertEqual(database.get_texture("group-a")["region"], "")

    def test_encyclopedia_gui_creates_searches_and_browses_sqlite_entities(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="encyclopedia-gui", related=[])])
        self.window.refresh()
        self.window.table.selection_set("encyclopedia-gui")
        self.window.on_select()
        self.window.open_encyclopedia()
        self.root.update()

        self.window._encyclopedia_name.set("Forest Shrine")
        self.window._encyclopedia_type.set("Location")
        self.window._encyclopedia_description.set("A stone landmark")
        self.window._encyclopedia_aliases.set("Shrine, Woods Shrine")
        matching_game = next(
            label for label, identity in self.window._encyclopedia_game_choices
            if identity == ("serial", "SLUS-12345")
        )
        self.window._encyclopedia_game.set(matching_game)
        self.window._encyclopedia_save()
        self.assertEqual(database.search_entities("Woods Shrine")[1], 1)

        self.window._encyclopedia_search_var.set("Forest Shrine")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_list.selection_set(0)
        self.window._encyclopedia_load_selected()
        self.window._encyclopedia_role.set("Wall")
        self.window._encyclopedia_usage.set("Exterior")
        self.window._encyclopedia_link_selected_texture()
        self.assertEqual(
            database.query_entity_textures(self.window._encyclopedia_entity_id)[1], 1
        )
        self.assertEqual(database.texture_entities("encyclopedia-gui")[0]["role"], "Wall")
        self.assertEqual(
            self.window._encyclopedia_collection.get_children(), ("encyclopedia-gui",)
        )

    def test_encyclopedia_collection_review_buttons_route_selected_texture(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="linked-review-texture", related=[])])
        entity_id = database.create_entity("Review Location", "Location")
        database.associate_texture(
            "linked-review-texture", entity_id, role="Wall",
            usage_context="Interior",
        )
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(entity_id)
        self.root.update()
        self.assertEqual(
            str(self.window._encyclopedia_document_button["state"]), "disabled"
        )
        self.window._encyclopedia_collection.selection_set("linked-review-texture")
        self.window._encyclopedia_texture_selected()
        self.assertEqual(
            str(self.window._encyclopedia_document_button["state"]), "normal"
        )

        with (
            patch.object(self.window, "open_quick_documentation") as document,
            patch("app.FileVersionReviewWindow") as review_window,
            patch.object(self.window, "_confirm_local_file_version") as confirm_one,
            patch.object(self.window, "_confirm_local_file_versions") as confirm_many,
            patch.object(self.window, "_decide_local_file_version_suggestions") as decide,
            patch.object(self.window, "_start_local_version_suggestion_decision") as decide_async,
            patch.object(self.window, "open_lod_review") as lod_review,
        ):
            self.window._encyclopedia_document_button.invoke()
            self.window._encyclopedia_review_versions_button.invoke()
            self.window._encyclopedia_compare_lods_button.invoke()
            callbacks = review_window.call_args.kwargs
            callbacks["classification_callback"](
                "linked-review-texture", "version-1",
                expected={"id": "version-1"}, classification="replacement",
            )
            callbacks["bulk_classification_callback"](
                "linked-review-texture", [{"version_id": "version-1"}],
            )
            callbacks["suggestion_decision_callback"](
                "linked-review-texture", [], "reject",
            )
            callbacks["suggestion_decision_async_callback"](
                "linked-review-texture", [], "reject",
            )
            callbacks["bulk_review_async_callback"](
                "linked-review-texture", [], "reject",
            )

        document.assert_called_once_with(texture_ids=["linked-review-texture"])
        review_window.assert_called_once_with(
            self.root, database, "linked-review-texture",
            classification_callback=ANY,
            bulk_classification_callback=ANY,
            suggestion_decision_callback=ANY,
            suggestion_decision_async_callback=ANY,
            bulk_review_async_callback=ANY,
        )
        confirm_one.assert_called_once_with(
            database, "linked-review-texture", "version-1",
            expected={"id": "version-1"}, classification="replacement",
        )
        confirm_many.assert_called_once_with(
            database, "linked-review-texture", [{"version_id": "version-1"}],
        )
        self.assertEqual(decide.call_count, 1)
        self.assertEqual(
            decide.call_args.args[:4], (database, "linked-review-texture", [], "reject"),
        )
        self.assertEqual(decide_async.call_count, 2)
        for call in decide_async.call_args_list:
            self.assertEqual(
                call.args[:4], (database, "linked-review-texture", [], "reject"),
            )
        lod_review.assert_called_once_with("linked-review-texture")

    def test_large_catalog_capture_replay_is_cancellable_and_supports_undo_redo(self):
        database = self.window.sqlite_catalog
        texture_ids = ["history-replay-texture"] + [
            f"history-replay-{index}" for index in range(519)
        ]
        database.import_records([
            self.record(
                id=texture_id,
                file_name=f"{index:016X}.png",
                pcsx2_identifier=f"{index:016X}",
                related=[],
            )
            for index, texture_id in enumerate(texture_ids)
        ])
        token = database.create_catalog_undo_capture()
        with database.transaction() as connection:
            connection.executemany(
                "UPDATE textures SET description='Captured description' WHERE id=?",
                ((texture_id,) for texture_id in texture_ids),
            )
        self.assertGreaterEqual(database.finalize_catalog_undo_capture(token), 500)
        self.window._register_sqlite_catalog_capture(database, "History replay test", token)
        self.assertNotEqual(database.filename, ":memory:")
        self.assertIs(self.window._active_sqlite_catalog(), database)
        self.assertGreater(database.catalog_undo_capture_count(token), 0)
        action = self.window._sqlite_undo_history[-1]
        with (
            patch.object(self.window, "_confirm_detail_draft", return_value=True),
            patch("app.messagebox") as dialogs,
        ):
            self.window.undo_catalog_change()
            self.assertTrue(self.window._bulk_edit_active)
            task = next(
                task for task in self.window._sqlite_background_tasks
                if task["kind"] == "catalog_history_replay"
            )
            task["cancel"]()
            self.assertTrue(task["cancel_event"].is_set())
            self.assertFalse(task["commit_ready"].is_set())
            self._pump_until(lambda: not self.window._bulk_edit_active)
            self.assertIs(self.window._sqlite_undo_history[-1], action)
            self.assertFalse(self.window._sqlite_redo_history)
            self.assertEqual(
                database.get_texture("history-replay-texture")["description"],
                "Captured description",
            )

            self.window.undo_catalog_change()
            stopping_task = next(
                task for task in self.window._sqlite_background_tasks
                if task["kind"] == "catalog_history_replay"
            )
            callback = stopping_task["poll_after"]
            stopping_task["stop"]()
            stopping_task["thread"].join(timeout=5)
            self.assertFalse(stopping_task["thread"].is_alive())
            with self.assertRaises(app.tk.TclError):
                self.root.tk.call("after", "info", callback)
            self.assertIs(self.window._sqlite_undo_history[-1], action)
            self.assertFalse(self.window._sqlite_redo_history)
            self.assertEqual(
                database.get_texture("history-replay-texture")["description"],
                "Captured description",
            )

            self.window.undo_catalog_change()
            self.assertTrue(self.window._bulk_edit_active)
            self._pump_until(lambda: not self.window._bulk_edit_active)
            self.assertFalse(self.window._sqlite_undo_history)
            self.assertEqual(
                database.get_texture("history-replay-texture")["description"],
                self.record(id="history-replay-texture")["description"],
            )
            self.window.redo_catalog_change()
            self.assertTrue(self.window._bulk_edit_active)
            self._pump_until(lambda: not self.window._bulk_edit_active)
        dialogs.showerror.assert_not_called()
        self.assertFalse(self.window._sqlite_redo_history)
        self.assertEqual(
            database.get_texture("history-replay-texture")["description"],
            "Captured description",
        )
        self.assertNotEqual(self.window._sqlite_undo_history[-1][2]["token"], token)
        self.assertEqual(database.catalog_undo_capture_count(token), 0)

        stale_token = database.create_catalog_undo_capture()
        with database.transaction() as connection:
            connection.executemany(
                "UPDATE textures SET description='Stale captured value' WHERE id=?",
                ((texture_id,) for texture_id in texture_ids),
            )
        database.finalize_catalog_undo_capture(stale_token)
        self.window._register_sqlite_catalog_capture(
            database, "Stale history test", stale_token,
        )
        database.update_texture_fields(
            "history-replay-texture", {"description": "Later edit"},
        )
        stale_action = self.window._sqlite_undo_history[-1]
        with (
            patch.object(self.window, "_confirm_detail_draft", return_value=True),
            patch("app.messagebox") as stale_dialogs,
        ):
            self.window.undo_catalog_change()
            self._pump_until(lambda: not self.window._bulk_edit_active)
        self.assertIs(self.window._sqlite_undo_history[-1], stale_action)
        self.assertEqual(
            database.get_texture("history-replay-texture")["description"], "Later edit",
        )
        stale_dialogs.showerror.assert_called_once()
        self.assertIn("changed after this action", stale_dialogs.showerror.call_args.args[1])

    def test_encyclopedia_evidence_preview_documentation_and_status(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="evidence-gui", related=[]),
            self.record(id="other-gui", file_name="other.png",
                        pcsx2_identifier="other-target", related=[]),
        ])
        parent = database.create_entity("Mill", "Building")
        room = database.create_entity("Boiler Room", "Room")
        database.add_entity_relationship(room, parent, "part of")
        database.associate_texture(
            "evidence-gui", room, role="Wall", usage_context="Interior",
            confirmation_status="suggested",
        )
        region = database.create_atlas_region(
            "evidence-gui", name="Window", reference_width=16, reference_height=16,
            x=0, y=0, width=8, height=8,
            entity_associations=[{"entity_id": room, "role": "Window"}],
        )
        database.update_atlas_region(region, visible=False)
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(parent)
        self.window._encyclopedia_nested.set(True)
        self.window._encyclopedia_load_collection(reset=True)
        self.window._encyclopedia_collection.selection_set("evidence-gui")
        self.root.update()
        self.window._encyclopedia_texture_selected()
        labels = self.window._encyclopedia_evidence_picker.cget("values")
        self.window._encyclopedia_evidence_picker.current(
            next(index for index, label in enumerate(labels) if " · Texture" in label)
        )
        self.assertIn("Boiler Room", self.window._encyclopedia_evidence_picker.get())
        self.assertIn("suggested", self.window._encyclopedia_evidence_picker.get())
        self.assertIn("Interior", self.window._encyclopedia_evidence_picker.get())
        self.assertTrue(any(
            "Atlas region: Window (hidden)" in label
            for label in labels
        ))
        with patch.object(self.window, "open_quick_documentation") as document:
            self.window._encyclopedia_document_selected_texture()
        document.assert_called_once_with(texture_ids=["evidence-gui"])
        self.window._encyclopedia_toggle_preview()
        self.assertIn(
            str(self.window._encyclopedia_preview_frame),
            self.window._encyclopedia_collection_pane.panes(),
        )
        self.window._encyclopedia_open_evidence_entity()
        self.assertEqual(self.window._encyclopedia_entity_id, room)
        self.window._encyclopedia_confirmation.set("confirmed")
        self.assertTrue(self.window._encyclopedia_save())
        self.assertEqual(database.get_entity(room)["confirmation_status"], "confirmed")
        self.window.undo_catalog_change()
        self.assertEqual(database.get_entity(room)["confirmation_status"], "unverified")

    def test_encyclopedia_recognition_evidence_and_decisions_are_undoable(self):
        database = self.window.sqlite_catalog
        image_path = Path(self.temporary.name) / "textures" / "recognized.png"
        write_test_png(image_path)
        database.import_records([
            self.record(
                id="recognition-gui", related=[], folder="World/Rooms",
                source_kind="dump", path=str(image_path),
                file_name=image_path.name,
            ),
        ])
        database.generate_missing_fingerprints(["recognition-gui"])
        entity_id = database.create_entity("Boiler Room", "Room")
        database.associate_texture("recognition-gui", entity_id)
        category_id = database.add_category("Room surfaces")
        fingerprint = database._image_content_fingerprint(
            "recognition-gui", require_available=True,
        )
        self.assertIsNotNone(fingerprint)
        details = {
            "role": "Wall", "detail_source": "folder",
            "fingerprint_signature":
                database._image_content_fingerprint_signature(fingerprint),
        }
        with database.transaction() as connection:
            connection.execute(
                """INSERT INTO texture_image_content_suggestions(
                       texture_id,category_id,confidence,evidence_json,status,details_json
                   ) VALUES(?,?,?,'["Repeated wall-like pattern"]','suggested',?)""",
                (
                    "recognition-gui", category_id, 0.72,
                    json.dumps(details),
                ),
            )

        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(entity_id)
        self.window._encyclopedia_collection.selection_set("recognition-gui")
        self.window._encyclopedia_texture_selected()

        self.assertIn("World/Rooms", self.window._encyclopedia_folder_evidence.get())
        self.assertIn("dump", self.window._encyclopedia_folder_evidence.get())
        self.assertIn(
            "Room surfaces · 72% · suggested",
            self.window._encyclopedia_image_suggestion_picker.get(),
        )
        self.assertIn(
            "Repeated wall-like pattern",
            self.window._encyclopedia_image_evidence_status.get(),
        )
        self.assertIn(
            "Folder-derived hints, not applied",
            self.window._encyclopedia_image_evidence_status.get(),
        )

        self.window._encyclopedia_image_confirm_button.invoke()
        self.assertEqual(
            database.image_content_suggestions("recognition-gui")[0]["status"],
            "confirmed",
        )
        self.assertEqual(
            database.connection.execute(
                "SELECT category_id FROM texture_categories WHERE texture_id=?",
                ("recognition-gui",),
            ).fetchone()["category_id"],
            category_id,
        )
        self.window.undo_catalog_change()
        self.assertEqual(
            database.image_content_suggestions("recognition-gui")[0]["status"],
            "suggested",
        )
        self.assertIsNone(database.connection.execute(
            "SELECT 1 FROM texture_categories WHERE texture_id=?",
            ("recognition-gui",),
        ).fetchone())
        self.window.redo_catalog_change()
        self.assertEqual(
            database.image_content_suggestions("recognition-gui")[0]["status"],
            "confirmed",
        )
        self.window.undo_catalog_change()
        self.window._encyclopedia_image_reject_button.invoke()
        self.assertEqual(
            database.image_content_suggestions("recognition-gui")[0]["status"],
            "rejected",
        )
        self.assertIsNone(database.connection.execute(
            "SELECT 1 FROM texture_categories WHERE texture_id=?",
            ("recognition-gui",),
        ).fetchone())
        self.window.undo_catalog_change()
        self.assertEqual(
            database.image_content_suggestions("recognition-gui")[0]["status"],
            "suggested",
        )

    def test_encyclopedia_folder_evidence_can_be_corrected_rejected_and_undone(self):
        database = self.window.sqlite_catalog
        image_path = Path(self.temporary.name) / "Characters" / "Sly" / "Head" / "a.png"
        write_test_png(image_path)
        database.import_records([
            self.record(
                id="folder-evidence-gui", path=str(image_path),
                file_name="a.png", folder="Characters/Sly/Head/Interior",
                related=[],
            ),
        ])
        entity_id = database.create_entity("Test Room", "Room")
        database.associate_texture("folder-evidence-gui", entity_id)
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(entity_id)
        self.window._encyclopedia_collection.selection_set("folder-evidence-gui")
        self.window._encyclopedia_texture_selected()

        tree = self.window._encyclopedia_folder_suggestion_tree
        labels = [tree.item(iid, "values") for iid in tree.get_children()]
        self.assertTrue(any("Characters" in values[1] for values in labels))
        self.assertNotIn(str(self.temporary.name), repr(labels))
        index = next(
            index for index, suggestion
            in enumerate(self.window._encyclopedia_folder_suggestion_rows)
            if suggestion["folder_component"] == "Characters"
        )
        tree.selection_set(str(index))
        corrected_category = next(
            label for label, identifier in self.window._encyclopedia_category_ids.items()
            if identifier == "builtin:objects"
        )
        self.window._encyclopedia_folder_suggestion_category.set(corrected_category)
        self.window._encyclopedia_folder_suggestion_entity.set("Sly")
        self.window._encyclopedia_folder_suggestion_type.set("Character")
        self.window._encyclopedia_folder_suggestion_role.set("Head")
        self.window._encyclopedia_folder_suggestion_usage.set("Interior")
        with patch("app.messagebox") as dialogs:
            dialogs.askyesno.return_value = True
            self.window._encyclopedia_apply_folder_suggestion_decision("confirm")

        self.assertEqual(
            database.connection.execute(
                "SELECT confirmation_status FROM texture_categories "
                "WHERE texture_id=? AND category_id='builtin:objects'",
                ("folder-evidence-gui",),
            ).fetchone()["confirmation_status"],
            "confirmed",
        )
        self.assertEqual(
            database.connection.execute(
                """SELECT COUNT(*) FROM semantic_folder_rejections
                   WHERE texture_id=? AND category_id='builtin:characters'""",
                ("folder-evidence-gui",),
            ).fetchone()[0],
            1,
        )
        association = database.connection.execute(
            """SELECT r.name,a.usage_context FROM texture_entity_associations a
               JOIN texture_roles r ON r.id=a.role_id
               JOIN entities e ON e.id=a.entity_id
               WHERE a.texture_id=? AND e.name='Sly'""",
            ("folder-evidence-gui",),
        ).fetchone()
        self.assertEqual(tuple(association), ("Head", "Interior"))
        self.window.undo_catalog_change()
        self.assertIsNone(database.connection.execute(
            "SELECT 1 FROM texture_categories WHERE texture_id=? "
            "AND category_id='builtin:objects'",
            ("folder-evidence-gui",),
        ).fetchone())
        self.assertEqual(database.semantic_folder_suggestions_for_texture(
            "folder-evidence-gui",
        )[index]["category_id"], "builtin:characters")

        with patch("app.messagebox") as dialogs:
            dialogs.askyesno.return_value = True
            self.window._encyclopedia_load_recognition_evidence()
            tree.selection_set(str(index))
            self.window._encyclopedia_apply_folder_suggestion_decision("reject")
        self.assertNotIn(
            "builtin:characters",
            {
                item["category_id"]
                for item in database.semantic_folder_suggestions_for_texture(
                    "folder-evidence-gui",
                )
            },
        )
        self.window.undo_catalog_change()
        self.assertIn(
            "builtin:characters",
            {
                item["category_id"]
                for item in database.semantic_folder_suggestions_for_texture(
                    "folder-evidence-gui",
                )
            },
        )

    def test_encyclopedia_entity_cards_show_bounded_local_examples(self):
        database = self.window.sqlite_catalog
        image_path = Path(self.temporary.name) / "textures" / "character.png"
        write_test_png(image_path)
        database.import_records([
            self.record(
                id="entity-card-texture", path=str(image_path),
                file_name="character.png", folder="Characters", related=[],
            ),
        ])
        entity_id = database.create_entity("Sly Cooper", "Character")
        database.associate_texture(
            "entity-card-texture", entity_id, role="Portrait",
            confirmation_status="confirmed",
        )
        category_id = database.add_category("Card Test Characters")
        database.set_texture_category("entity-card-texture", category_id)
        self.window.open_encyclopedia()
        self.assertTrue(callable(self.window._encyclopedia_change_card_size))
        self.assertTrue(callable(self.window._encyclopedia_show_category_cards))
        self.window._encyclopedia_change_card_size(160)
        self.assertEqual(self.window._encyclopedia_card_size_value.get(), "160px")
        self.window._encyclopedia_search_var.set("Sly Cooper")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_toggle_entity_cards()
        self._pump_until(
            lambda: self.window._gallery_cards.get(("entity-cards", entity_id), {})
            .get("image") is not None,
        )
        card = self.window._gallery_cards[("entity-cards", entity_id)]
        self.assertEqual(
            self.window._gallery_entries["entity-cards"][entity_id][
                "representative_texture_id"
            ],
            "entity-card-texture",
        )
        labels = [
            widget.cget("text") for widget in card["frame"].winfo_children()
            if isinstance(widget, app.ttk.Label)
        ]
        self.assertTrue(any("Sly Cooper" in label for label in labels))
        self.assertTrue(any("Character" in label for label in labels))
        self.assertTrue(any("confirmed documentation" in label for label in labels))
        self.window._gallery_card_click(
            "entity-cards", entity_id, SimpleNamespace(state=0),
        )
        self.assertEqual(self.window._encyclopedia_entity_id, entity_id)
        release_id = database.get_texture("entity-card-texture")["game_id"]
        tree = self.window._encyclopedia_hierarchy_tree
        tree.insert("", "end", iid="test-release", text="Test release")
        self.window._encyclopedia_hierarchy_nodes["test-release"] = {
            "kind": "release", "release_id": release_id,
        }
        tree.selection_set("test-release")
        self.window._encyclopedia_show_category_cards()
        self._pump_until(
            lambda: self.window._gallery_cards.get(
                ("entity-cards", category_id), {},
            ).get("image") is not None,
        )
        self.assertTrue(self.window._encyclopedia_category_cards_active)
        category_card = self.window._gallery_entries["entity-cards"][category_id]
        category_labels = [
            widget.cget("text")
            for widget in self.window._gallery_cards[
                ("entity-cards", category_id)
            ]["frame"].winfo_children()
            if isinstance(widget, app.ttk.Label)
        ]
        self.assertTrue(any("Card Test Characters" in label for label in category_labels))
        self.assertTrue(any("Category collection" in label for label in category_labels))
        with patch.object(self.window, "open_virtual_collection") as open_collection:
            self.window._encyclopedia_open_category_card(category_card)
        self.assertEqual(self.window._collection_game_id, category_card["release_id"])
        open_collection.assert_called_once_with(
            "category", category_id,
            f"{category_card['entity_name']} · {category_card['release_id']}",
        )

    def test_monitoring_preserves_per_file_recognition_and_opens_matching_review(self):
        first = app.MonitorEvent(
            kind="created", root=self.temporary.name,
            path=str(Path(self.temporary.name) / "first.png"),
        )
        second = app.MonitorEvent(
            kind="modified", root=self.temporary.name,
            path=str(Path(self.temporary.name) / "second.png"),
            classification="replacement",
        )
        self.window._monitor_import_batch = [first, second]
        self.window._monitor_activity.extend((
            (first, "Pending recognition"),
            (second, "Pending recognition"),
        ))
        review_filename = str(Path(self.temporary.name) / "monitor-review.sqlite")
        with sqlite3.connect(review_filename) as connection:
            connection.execute(
                """CREATE TABLE review_items(
                       record_number INTEGER, action TEXT, reason TEXT, texture_id TEXT,
                       evidence_json TEXT
                   )"""
            )
            connection.executemany(
                "INSERT INTO review_items VALUES(?,?,?,?,?)",
                [
                    (1, "recognized", "Exact release target", "target-one", "[]"),
                    (
                        2, "ambiguous", "Release evidence is incomplete", "",
                        json.dumps([{
                            "texture_id": "candidate-two", "game": "Game",
                            "game_serial": "SLUS-12345", "release_status": "incomplete",
                        }]),
                    ),
                ],
            )
        result = SimpleNamespace(
            undo_token=None, total_scanned=2, recognized=1, linked=0,
            ambiguous=1, imported=0, conflicts=0, skipped=0, versions_added=0,
            decisions=[
                SimpleNamespace(
                    record_number=1, action="recognized",
                    reason="Exact release target", texture_id="target-one",
                ),
                SimpleNamespace(
                    record_number=2, action="ambiguous",
                    reason="Release evidence is incomplete", texture_id=None,
                ),
            ],
        )
        with patch.object(self.window, "refresh"):
            self.window._complete_scan_integration(
                result, 0, review_filename, quiet=True,
            )

        outcomes = dict(self.window._monitor_activity)
        self.assertIn("Recognized existing replacement target", outcomes[first])
        self.assertIn("Replacement · Changed file · Ambiguous recognition", outcomes[second])
        self.assertEqual(
            self.window._monitor_event_evidence[second]["candidates"][0]["texture_id"],
            "candidate-two",
        )
        self.assertEqual(
            self.window._monitor_review_records[second], (review_filename, 2),
        )
        self.window._monitor_workspace = {
            "events": Mock(selection=Mock(return_value=("second-row",))),
            "selected_events": {"second-row": second},
        }
        with patch.object(self.window, "_show_scan_review_dialog") as open_review:
            self.window._open_monitored_review()
        open_review.assert_called_once_with(
            review_filename, selected_record_number=2,
        )

    def test_encyclopedia_documentation_edits_only_linked_selection(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="document-linked", related=[]),
            self.record(id="document-other", file_name="other.png",
                        pcsx2_identifier="different-target", related=[]),
        ])
        entity = database.create_entity("Hall", "Room")
        database.associate_texture("document-linked", entity)
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(entity)
        self.window._encyclopedia_collection.selection_set("document-linked")
        self.root.update()
        self.window._encyclopedia_texture_selected()
        self.window._selected_texture_ids = {"document-other"}
        self.window._encyclopedia_document_selected_texture()
        dialog = next(
            widget for widget in self.root.winfo_children()
            if isinstance(widget, app.tk.Toplevel)
            and widget.title() == "Quick documentation"
        )
        wrapper = dialog.winfo_children()[0]
        entry = next(
            widget for widget in wrapper.winfo_children()
            if isinstance(widget, app.ttk.Entry) and widget.grid_info().get("row") == 3
        )
        operation = next(
            widget for widget in wrapper.winfo_children()
            if isinstance(widget, app.ttk.Combobox)
            and widget.grid_info().get("row") == 3
        )
        entry.insert(0, "Hall wall")
        operation.set("Replace")
        button_frame = next(
            widget for widget in wrapper.winfo_children()
            if isinstance(widget, app.ttk.Frame)
            and any(isinstance(child, app.ttk.Button)
                    and child.cget("text") == "Save this texture"
                    for child in widget.winfo_children())
        )
        next(child for child in button_frame.winfo_children()
             if child.cget("text") == "Save this texture").invoke()
        self.assertEqual(database.get_texture("document-linked")["metadata"]["display_name"],
                         "Hall wall")
        self.assertNotIn("display_name", database.get_texture("document-other")["metadata"])
        dialog.destroy()

    def test_encyclopedia_hierarchy_local_example_tracks_selection(self):
        database = self.window.sqlite_catalog
        image_path = Path(self.temporary.name) / "nested.png"
        write_test_png(image_path)
        original = image_path.read_bytes()
        database.import_records([
            self.record(id="local-example", path=str(image_path),
                        file_name="nested.png", related=[]),
        ])
        release_id = database.connection.execute("SELECT id FROM games").fetchone()["id"]
        building = database.create_entity("Building", "Building")
        room = database.create_entity("Room", "Room")
        with database.transaction() as connection:
            for entity_id in (building, room):
                connection.execute(
                    "INSERT INTO entity_games(entity_id,game_id) VALUES(?,?)",
                    (entity_id, release_id),
                )
        database.add_entity_relationship(room, building, "part of")
        category = database.add_category("Buildings")
        database.assign_entity_category(building, category)
        database.associate_texture("local-example", room)

        self.window.open_encyclopedia()
        self.window._encyclopedia_toggle_hierarchy()
        tree = self.window._encyclopedia_hierarchy_tree
        game = tree.get_children()[0]
        tree.focus(game)
        self.window._encyclopedia_hierarchy_open(SimpleNamespace(widget=tree))
        release = tree.get_children(game)[0]
        tree.focus(release)
        self.window._encyclopedia_hierarchy_open(SimpleNamespace(widget=tree))
        category_item = tree.get_children(release)[0]
        tree.selection_set(category_item)
        self.window._encyclopedia_hierarchy_select()
        self._pump_until(lambda: self.window._encyclopedia_hierarchy_preview_image is not None)
        self.assertEqual(self.window._encyclopedia_hierarchy_preview_id, "local-example")
        self.assertGreaterEqual(
            int(self.window._encyclopedia_hierarchy_preview.cget("height")), 160,
        )
        with patch.object(self.window, "open_texture_by_id") as open_texture:
            self.window._encyclopedia_example_open_button.invoke()
        open_texture.assert_called_once_with("local-example")
        for dark in (False, True):
            self.window.dark_mode.set(dark)
            self.window._apply_theme()
            for geometry in ("900x650", "1280x720", "1920x1080"):
                self.root.geometry(geometry)
                self.root.update()
                preview = self.window._encyclopedia_hierarchy_preview
                self.assertLessEqual(
                    preview.winfo_x() + preview.winfo_width(), preview.master.winfo_width(),
                )
                self.assertTrue(preview.bind("<Return>"))
        self.assertIn(
            "Representative local example; not an identity decision",
            self.window._encyclopedia_hierarchy_preview_note.get(),
        )
        tree.focus(category_item)
        self.window._encyclopedia_hierarchy_open(SimpleNamespace(widget=tree))
        entity_item = next(iid for iid in tree.get_children(category_item)
                           if tree.item(iid, "text") == "Building")
        tree.selection_set(entity_item)
        self.window._encyclopedia_hierarchy_select()
        self._pump_until(lambda: self.window._encyclopedia_hierarchy_preview_image is not None)
        self.assertEqual(self.window._encyclopedia_hierarchy_preview_id, "local-example")
        tree.selection_set(release)
        self.window._encyclopedia_hierarchy_select()
        self.root.update()
        self.assertIsNone(self.window._encyclopedia_hierarchy_preview_id)
        self.assertEqual(
            str(self.window._encyclopedia_example_open_button["state"]), "disabled",
        )
        self.assertIsNone(self.window._encyclopedia_hierarchy_preview_image)
        tree.selection_set(category_item)
        self.window._encyclopedia_hierarchy_select()
        tree.selection_set(release)
        self.window._encyclopedia_hierarchy_select()
        self.root.update()
        self.assertIsNone(self.window._encyclopedia_hierarchy_preview_image)
        self.assertEqual(image_path.read_bytes(), original)

    def test_encyclopedia_hierarchy_expands_without_losing_search_context(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="hierarchy-texture", related=[])])
        parent = database.create_entity("Old Mill", "Building")
        child = database.create_entity("Boiler Room", "Room")
        database.add_entity_relationship(child, parent, "part of")
        self.window.open_encyclopedia()
        self.window._encyclopedia_search_var.set("Old Mill")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_toggle_hierarchy()
        self.root.update()

        tree = self.window._encyclopedia_hierarchy_tree
        self.assertEqual(
            self.window._encyclopedia_listing_heading_label.cget("text"),
            "Expandable entity hierarchy",
        )
        roots = tree.get_children()
        self.assertEqual(len(roots), 1)
        root_iid = roots[0]
        tree.focus(root_iid)
        self.window._encyclopedia_hierarchy_open(SimpleNamespace(widget=tree))
        child_iid = tree.get_children(root_iid)[0]
        self.assertEqual(tree.item(child_iid, "text"), "Boiler Room")

        tree.selection_set(child_iid)
        self.window._encyclopedia_hierarchy_select()
        self.assertEqual(self.window._encyclopedia_entity_id, child)
        self.assertEqual(self.window._encyclopedia_search_var.get(), "Old Mill")
        self.assertTrue(tree.exists(root_iid))
        parent_labels = tuple(self.window._encyclopedia_parent_picker["values"])
        self.assertEqual(len(parent_labels), 1)
        self.assertIn("Old Mill", parent_labels[0])
        self.window._encyclopedia_parent_picker.set(parent_labels[0])
        self.window._encyclopedia_open_selected_parent()
        self.assertEqual(self.window._encyclopedia_entity_id, parent)
        self.assertEqual(self.window._encyclopedia_search_var.get(), "Old Mill")
        self.window._encyclopedia_toggle_hierarchy()
        self.assertEqual(
            self.window._encyclopedia_listing_heading_label.cget("text"),
            "Entity search results",
        )
        self.assertEqual(self.window._encyclopedia_search_var.get(), "Old Mill")

    def test_encyclopedia_hierarchy_loads_children_in_bounded_pages(self):
        database = self.window.sqlite_catalog
        parent = database.create_entity("Paged Building", "Building")
        for index in range(51):
            child = database.create_entity(f"Room {index:02}", "Room")
            database.add_entity_relationship(child, parent, "part of")
        self.window.open_encyclopedia()
        self.window._encyclopedia_search_var.set("Paged Building")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_toggle_hierarchy()
        tree = self.window._encyclopedia_hierarchy_tree
        root_iid = tree.get_children()[0]
        tree.focus(root_iid)
        self.window._encyclopedia_hierarchy_open(SimpleNamespace(widget=tree))

        children = tree.get_children(root_iid)
        self.assertEqual(len(children), 51)
        more_iid = next(
            iid for iid in children
            if tree.item(iid, "text").startswith("Load next 50")
        )
        tree.selection_set(more_iid)
        self.window._encyclopedia_hierarchy_select()
        children = tree.get_children(root_iid)
        self.assertEqual(len(children), 51)
        self.assertFalse(any(
            tree.item(iid, "text").startswith("Load next")
            for iid in children
        ))
        self.assertEqual(
            sum(tree.item(iid, "text").startswith("Room ") for iid in children),
            51,
        )

    def test_encyclopedia_browses_release_categories_and_textures_without_search(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(
                id="browse-hierarchy-texture", game="Browse Game",
                game_serial="SLUS-76543", region="NTSC-U", revision="1",
                file_name="kitchen.png", pcsx2_identifier="browse-kitchen",
                related=[],
            ),
        ])
        release_id = database.connection.execute(
            "SELECT id FROM games WHERE disc_serial='SLUS-76543'"
        ).fetchone()["id"]
        farm = database.create_entity("Farm House", "Building")
        kitchen = database.create_entity("Kitchen", "Room")
        barn = database.create_entity("Barn", "Building")
        with database.transaction() as connection:
            for entity_id in (farm, kitchen, barn):
                connection.execute(
                    "INSERT INTO entity_games(entity_id,game_id) VALUES(?,?)",
                    (entity_id, release_id),
                )
        database.add_entity_relationship(kitchen, farm, "part of")
        category = database.add_category("Buildings")
        database.assign_entity_category(farm, category)
        database.set_texture_category("browse-hierarchy-texture", category)
        database.associate_texture(
            "browse-hierarchy-texture", kitchen, role="Wall",
            usage_context="Interior", confirmation_status="confirmed",
        )
        database.associate_texture(
            "browse-hierarchy-texture", farm, role="Wall",
            confirmation_status="suggested",
        )
        database.associate_texture(
            "browse-hierarchy-texture", barn, role="Wall",
            confirmation_status="suggested",
        )

        self.window.open_encyclopedia()
        self.assertEqual(self.window._encyclopedia_search_var.get(), "")
        self.window._encyclopedia_toggle_hierarchy()
        tree = self.window._encyclopedia_hierarchy_tree
        game_iid = tree.get_children()[0]
        self.assertEqual(tree.item(game_iid, "text"), "Browse Game · SLUS-76543")
        tree.focus(game_iid)
        self.window._encyclopedia_hierarchy_open(SimpleNamespace(widget=tree))
        release_iid = tree.get_children(game_iid)[0]
        self.assertIn("NTSC-U", tree.item(release_iid, "text"))
        tree.selection_set(release_iid)
        self.window._encyclopedia_hierarchy_select()
        tree.focus(release_iid)
        self.window._encyclopedia_hierarchy_open(SimpleNamespace(widget=tree))
        category_iid = tree.get_children(release_iid)[0]
        self.assertEqual(tree.item(category_iid, "text"), "Buildings")
        uncategorized_iid = next(
            iid for iid in tree.get_children(release_iid)
            if tree.item(iid, "text") == "Uncategorized entities"
        )
        tree.focus(uncategorized_iid)
        self.window._encyclopedia_hierarchy_open(SimpleNamespace(widget=tree))
        barn_iid = next(
            iid for iid in tree.get_children(uncategorized_iid)
            if tree.item(iid, "text") == "Barn"
        )
        self.assertIn(
            "direct documented: 1", tree.item(barn_iid, "values")[2],
        )
        tree.selection_set(category_iid)
        self.window._encyclopedia_hierarchy_select()
        tree.focus(category_iid)
        self.window._encyclopedia_hierarchy_open(SimpleNamespace(widget=tree))
        category_textures_iid = next(
            iid for iid in tree.get_children(category_iid)
            if tree.item(iid, "text").startswith("Browse category textures")
        )
        tree.selection_set(category_textures_iid)
        with patch.object(self.window, "open_virtual_collection") as open_collection:
            self.window._encyclopedia_hierarchy_select()
        open_collection.assert_called_once_with(
            "category", category, f"Buildings · {release_id}",
        )
        entity_iid = next(
            iid for iid in tree.get_children(category_iid)
            if tree.item(iid, "text") == "Farm House"
        )
        self.assertIn(
            "direct documented: 1", tree.item(entity_iid, "values")[2],
        )
        tree.focus(entity_iid)
        self.window._encyclopedia_hierarchy_open(SimpleNamespace(widget=tree))
        child_iid = next(
            iid for iid in tree.get_children(entity_iid)
            if tree.item(iid, "text") == "Kitchen"
        )
        tree.selection_set(child_iid)
        self.window._encyclopedia_hierarchy_select()
        self.assertEqual(self.window._encyclopedia_entity_id, kitchen)
        self.assertEqual(
            self.window._encyclopedia_parent_picker["values"][0].split(" · ")[0],
            "Farm House",
        )
        self.assertEqual(
            self.window._encyclopedia_hierarchy_tree.item(child_iid, "values")[0],
            "Room",
        )
        self.assertIn(
            "browse-hierarchy-texture",
            self.window._encyclopedia_collection.get_children(),
        )
        self.assertIn(
            "Browse Game",
            " ".join(
                widget.cget("text")
                for widget in self.window._encyclopedia_breadcrumbs.winfo_children()
                if isinstance(widget, app.ttk.Button)
            ),
        )
        tree.selection_set(category_textures_iid)
        self.window._encyclopedia_hierarchy_select()
        self._pump_until(lambda: self.window.table.exists("browse-hierarchy-texture"))
        self.assertEqual(self.window._virtual_collection_filter, ("category", category))

    def test_encyclopedia_location_navigation_contexts_and_off_page_edit(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="interior", file_name="interior.png", related=[],
                        description="Farmhouse wall"),
            self.record(id="exterior", file_name="exterior.png", related=[],
                        pcsx2_identifier="replacement-b",
                        path=str(Path(self.temporary.name) / "textures" / "b.png"),
                        description="Outside wall"),
        ])
        self.window.open_encyclopedia()
        self.root.update()

        def create(name, entity_type):
            self.window._encyclopedia_new()
            self.window._encyclopedia_name.set(name)
            self.window._encyclopedia_type.set(entity_type)
            self.window._encyclopedia_save()
            rows, count = database.search_entities(name)
            self.assertEqual(count, 1)
            return rows[0]["id"]

        region = create("Dragon Realms", "Location")
        farm = create("Tor's Farm", "Location")
        house = create("Tor's House", "Building")
        spyro = create("Spyro", "Character")
        self.window._encyclopedia_search_var.set("")
        self.window._encyclopedia_search(reset=True)
        for source, target in ((farm, "Dragon Realms"), (house, "Tor's Farm")):
            self.window._encyclopedia_open_entity(source)
            self.window._encyclopedia_related.set(target)
            self.window._encyclopedia_relation.set("located within")
            self.window._encyclopedia_add_relationship()
        self.window._encyclopedia_category.set("Houses  [builtin:building.houses]")
        self.window._encyclopedia_assign_category()
        self.window.refresh()
        for texture, context in (("interior", "Interior"), ("exterior", "Exterior")):
            self.window.table.selection_set(texture)
            self.window.on_select()
            self.window._encyclopedia_role.set("Wall")
            self.window._encyclopedia_usage.set(context)
            self.window._encyclopedia_link_selected_texture()
        self.window._encyclopedia_open_entity(spyro)
        self.window.table.selection_set("interior")
        self.window.on_select()
        self.window._encyclopedia_role.set("Body")
        self.window._encyclopedia_usage.set("")
        self.window._encyclopedia_link_selected_texture()

        self.window._encyclopedia_search_var.set("Dragon Realms")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_list.selection_set(0)
        self.window._encyclopedia_load_selected()
        for expected in (farm, house):
            index = next(
                i for i, row in enumerate(self.window._encyclopedia_related_rows)
                if row["entity_id"] == expected
            )
            self.window._encyclopedia_related_list.current(index)
            self.window._encyclopedia_related_list.event_generate("<<ComboboxSelected>>")
            self.root.update()
            self.assertEqual(self.window._encyclopedia_entity_id, expected)

        self.window._encyclopedia_context.set("Interior")
        self.window._encyclopedia_context_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        collection = self.window._encyclopedia_collection
        self.assertEqual(collection.get_children(), ("interior",))
        self.assertIn("Farmhouse wall", collection.item("interior")["values"])
        self.window._encyclopedia_context.set("Exterior")
        self.window._encyclopedia_load_collection(reset=True)
        self.assertEqual(collection.get_children(), ("exterior",))
        self.assertEqual(database.table_count("textures"), 2)

        self.window.search_var.set("no matching texture")
        self.root.update()
        collection.selection_set("exterior")
        self.window._encyclopedia_select_main_texture()
        self.assertEqual(self.window._detail_id, "exterior")
        self.window.detail_vars["description"].set("Edited outside wall")
        self.assertTrue(self.window.save_details())
        self.assertEqual(database.get_texture("exterior")["description"], "Edited outside wall")
        self.window._encyclopedia_go_back()
        self.assertEqual(self.window._encyclopedia_entity_id, farm)
        self.window._encyclopedia_nested.set(True)
        self.window._encyclopedia_load_collection(reset=True)
        self.assertEqual(set(collection.get_children()), {"interior", "exterior"})
        self.assertEqual(collection.item("interior")["values"][-1], "Nested")

        self.window._encyclopedia_search_var.set("Tor's House")
        self.window._encyclopedia_category_filter.set("Buildings  [builtin:buildings]")
        self.window._encyclopedia_search(reset=True)
        self.assertEqual([row["id"] for row in self.window._encyclopedia_entities], [house])
        self.window._encyclopedia_category_filter.set("All categories")
        self.window._encyclopedia_search_var.set("Spyro")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_list.selection_set(0)
        self.window._encyclopedia_load_selected()
        self.assertEqual(collection.get_children(), ("interior",))

    def test_inspector_opens_explicit_base_and_sibling_texture_variants(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(
                id="variant-base", file_name="base.png",
                pcsx2_identifier="base-target", related=[],
            ),
            self.record(
                id="variant-pal", file_name="pal.png",
                pcsx2_identifier="pal-target", variant_of="variant-base",
                region="PAL", related=[],
            ),
            self.record(
                id="variant-japan", file_name="japan.png",
                pcsx2_identifier="japan-target", variant_of="variant-base",
                region="NTSC-J", related=[],
            ),
        ])

        self.window.open_texture_by_id("variant-base")
        self._pump_until(lambda: self.window._detail_id == "variant-base")
        self.assertEqual(
            {
                database.get_texture(texture_id)["pcsx2_identifier"]
                for texture_id in self.window._detail_variant_navigation_labels.values()
            },
            {"pal-target", "japan-target"},
        )

        pal_label = next(
            label for label, texture_id
            in self.window._detail_variant_navigation_labels.items()
            if texture_id == "variant-pal"
        )
        self.window.detail_variant_navigation.set(pal_label)
        self.window.detail_variant_open.invoke()
        self._pump_until(lambda: self.window._detail_id == "variant-pal")
        self.assertEqual(database.get_texture("variant-pal")["region"], "PAL")
        self.assertIn(
            "variant-base",
            self.window._detail_variant_navigation_labels.values(),
        )

        japan_label = next(
            label for label, texture_id
            in self.window._detail_variant_navigation_labels.items()
            if texture_id == "variant-japan"
        )
        self.window.detail_variant_navigation.set(japan_label)
        self.window.detail_variant_open.invoke()
        self._pump_until(lambda: self.window._detail_id == "variant-japan")
        self.assertEqual(
            database.get_texture("variant-japan")["pcsx2_identifier"],
            "japan-target",
        )
        self.assertEqual(database.table_count("textures"), 3)

    def test_synthetic_entity_gallery_roles_contexts_and_nested_associations(self):
        if os.environ.get("PS2TDB_ACCEPTANCE_GEOMETRY"):
            self.root.geometry(os.environ["PS2TDB_ACCEPTANCE_GEOMETRY"] + "+0+0")
        else:
            screen_width = max(1, self.root.winfo_screenwidth())
            screen_height = max(1, self.root.winfo_screenheight())
            self.root.geometry(
                f"{min(1280, screen_width)}x{min(720, screen_height)}+0+0"
            )
        database = self.window.sqlite_catalog
        directory = Path(self.temporary.name) / "synthetic-encyclopedia"
        directory.mkdir()
        groups = {
            "Spyro": ("Body", "Head", "Eyes", "Wings", "Tail", "Distant model"),
            "Tor's House": ("Roof", "Walls", "Doors", "Windows", "Floors", "Furniture"),
            "Tor's Farm": ("Terrain", "Vegetation", "Fences", "Buildings"),
        }
        records = []
        for group, roles in groups.items():
            for role in roles:
                identifier = f"{group}-{role}"
                path = directory / (identifier.replace("/", "-") + ".png")
                index = len(records)
                with Image.new(
                    "RGB", (168, 168),
                    ((41 * index + 70) % 256, (71 * index + 100) % 256,
                     (97 * index + 130) % 256),
                ) as image:
                    for pixel in range(168):
                        image.putpixel((pixel, pixel), (255, 255, 255))
                    image.save(path)
                records.append(self.record(
                    id=identifier, file_name=path.name, path=str(path),
                    pcsx2_identifier=identifier, description=role, related=[],
                    source_kind=(
                        "dump" if group == "Spyro" and role == "Body" else ""
                    ),
                    variant_of=(
                        "Spyro-Body"
                        if group == "Spyro" and role == "Distant model" else ""
                    ),
                    metadata={"display_name": f"{group} {role}"},
                ))
        missing_spyro = self.record(
            id="Spyro-Missing image", file_name="missing-spyro.png",
            pcsx2_identifier="missing-spyro",
            path=str(directory / "not-present" / "missing-spyro.png"),
            description="A documented Spyro texture with no local image.",
            folder="Characters/Spyro", related=[],
            metadata={"display_name": "Spyro missing local image"},
        )
        records.append(missing_spyro)
        database.import_records(records)
        entities = {
            name: database.create_entity(
                name, "Character" if name == "Spyro" else "Building",
                description=f"Synthetic documentation for {name}",
                game_identity=("serial", "SLUS-12345"),
            )
            for name in groups
        }
        database.add_entity_relationship(
            entities["Tor's House"], entities["Tor's Farm"], "located within",
        )
        body_target = database.get_texture("Spyro-Body")
        version_paths = []
        for version_name, source_kind, color in (
            ("original", "dump", (70, 130, 200)),
            ("replacement", "replacement", (220, 80, 70)),
        ):
            version_directory = directory / version_name
            version_directory.mkdir()
            version_path = version_directory / body_target["file_name"]
            with Image.new("RGB", (96, 64), color) as version_image:
                version_image.save(version_path)
            version_paths.append((version_path, source_kind))
        database.attach_file_versions([
            (
                "Spyro-Body",
                TextureCatalog.scan_path_entry(
                    version_path, directory, "SLUS-12345",
                    source_kind=source_kind,
                ),
            )
            for version_path, source_kind in version_paths
        ])
        for group, roles in groups.items():
            for index, role in enumerate(roles):
                database.associate_texture(
                    f"{group}-{role}", entities[group], role=role,
                    usage_context=(
                        ("Exterior" if index % 2 == 0 else "Interior")
                        if group == "Tor's House" else ""
                    ),
                    confirmation_status="unverified",
                )
        database.associate_texture(
            "Spyro-Missing image", entities["Spyro"], role="Missing reference",
            usage_context="Character model", confirmation_status="confirmed",
        )
        database.associate_texture(
            "Tor's House-Roof", entities["Tor's Farm"], role="Buildings",
            usage_context="Exterior", confirmation_status="unverified",
        )
        database.associate_texture(
            "Spyro-Body", entities["Spyro"], role="Body",
            confirmation_status="confirmed",
        )
        rescanned_replacement = TextureCatalog.scan_path_entry(
            version_paths[-1][0], directory, "SLUS-12345",
            source_kind="replacement",
            scan_cache_lookup=database.scan_cache_entry,
        )
        scan_integration = database.integrate_scanned_records(
            [rescanned_replacement],
        )
        self.assertEqual(
            scan_integration.decisions[0].texture_id, "Spyro-Body",
        )
        self.assertEqual(
            database.get_texture("Spyro-Body")["description"], "Body",
        )
        self.assertTrue(any(
            association["entity_id"] == entities["Spyro"]
            and association["role"] == "Body"
            and association["confirmation_status"] == "confirmed"
            for association in database.texture_entities("Spyro-Body")
        ))
        database.associate_texture(
            "Tor's House-Roof", entities["Tor's House"], role="Roof",
            usage_context="Interior", confirmation_status="unverified",
        )

        self.window.open_game_library()
        self._pump_until(lambda: len(self.window._game_library_rows) == 1)
        self.assertEqual(self.window.workspace_title.get(), "Game library")
        result_action_buttons = [
            child.cget("text")
            for child in self.window._universal_previous.master.winfo_children()
            if isinstance(child, app.ttk.Button)
        ]
        self.assertIn("Open selected", result_action_buttons)
        self.assertNotIn("Explore game", result_action_buttons)
        self.root.update_idletasks()
        compact_actions = self.window._game_library_action_labels_compact
        for button, full_label, compact_label in (
            (
                self.window._download_missing_game_covers_button,
                "Download missing covers…", "Missing…",
            ),
            (
                self.window._download_selected_game_covers_button,
                "Download selected covers…", "Selected…",
            ),
        ):
            self.assertEqual(
                button.cget("text"),
                compact_label if compact_actions else full_label,
            )
            self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
            self.assertLessEqual(
                button.winfo_rootx() + button.winfo_width(),
                self.root.winfo_rootx() + self.root.winfo_width(),
            )
        self.assertEqual(
            self.window._workspace_nav_buttons["Games"].cget("style"),
            "NavActive.TButton",
        )
        self.assertEqual(
            self.window._workspace_nav_buttons["Textures"].cget("style"),
            "Nav.TButton",
        )
        self._acceptance_screenshot("games-page")
        self.window.toggle_theme()
        self.root.update()
        self._acceptance_screenshot("games-page-dark")
        self.window.toggle_theme()
        self.root.update()
        game_id = self.window._game_library_rows[0]["id"]
        self.window.open_game_overview(game_id)
        self._pump_until(
            lambda: not self.window._game_overview_summary.get().startswith("Loading"),
        )
        self._acceptance_screenshot("game-overview-light")
        self.window.toggle_theme()
        self.root.update()
        self._acceptance_screenshot("game-overview-dark")
        self.window.toggle_theme()
        self.window._overview_open_encyclopedia()
        self.root.update()
        self.assertEqual(self.window._game_browse_title.get(), "GUI Test Game")
        self.root.update_idletasks()
        if (
            self.window._encyclopedia_panes.winfo_width() < 600
            and self.window._workspace_sidebar_visible
        ):
            self.window._toggle_workspace_sidebar()
            self.root.update_idletasks()
        if (
            self.window._encyclopedia_panes.winfo_width() < 600
            and self.window._workspace_inspector_visible
        ):
            self.window._toggle_workspace_inspector()
            self.root.update_idletasks()
        self.assertGreaterEqual(
            self.window._encyclopedia_panes.winfo_width(), 600,
            self._entity_split_diagnostics(),
        )
        self.window._encyclopedia_search_var.set("Spyro")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_list.selection_set(0)
        self.window._encyclopedia_load_selected()
        if not self.window._gallery_entity_view:
            self.window._encyclopedia_toggle_gallery()
        self.root.update_idletasks()
        self.window._restore_entity_results_split()
        try:
            self._pump_until(
                lambda: self.window._encyclopedia_panes.sashpos(0) >= 240,
                timeout=10.0,
            )
        except AssertionError as error:
            self.fail(f"{error} {self._entity_split_diagnostics()}")
        self.window._gallery_cards[("entity", "Spyro-Body")]["canvas"].event_generate(
            "<Button-1>"
        )
        self.root.update()
        self.assertEqual(len(self.window._encyclopedia_panes.panes()), 2)
        self.window.detail_tabs.select(self.window.detail_edit_tab)
        screenshot_name = (
            "spyro-gallery-inspector"
            if self.window._workspace_inspector_visible else "spyro-gallery"
        )
        self._acceptance_screenshot(screenshot_name)
        self.window.toggle_theme()
        self.root.update()
        self._acceptance_screenshot("spyro-gallery-dark")
        self.window.toggle_theme()
        self.root.update()
        self.assertGreaterEqual(
            self.window._encyclopedia_panes.sashpos(0), 240,
            self._entity_split_diagnostics(),
        )
        collection = self.window._encyclopedia_collection
        self.assertEqual(len(collection.get_children()), 7)
        self.assertIn("Spyro-Missing image", collection.get_children())
        self.assertIn(
            "Missing",
            self.window._gallery_cards[
                ("entity", "Spyro-Missing image")
            ]["status"].cget("text"),
        )
        self.window._encyclopedia_role_filter.set("Eyes")
        self.window._encyclopedia_load_collection(reset=True)
        self.assertEqual(collection.get_children(), ("Spyro-Eyes",))

        self.window.open_texture_by_id("Spyro-Body")
        self._pump_until(lambda: self.window._detail_id == "Spyro-Body")
        variant_label = next(
            label for label, texture_id
            in self.window._detail_variant_navigation_labels.items()
            if texture_id == "Spyro-Distant model"
        )
        self.window.detail_variant_navigation.set(variant_label)
        self.window.detail_variant_open.invoke()
        self._pump_until(lambda: self.window._detail_id == "Spyro-Distant model")
        self.assertIn(
            {"id": "Spyro-Body", "relation": "variant_of"},
            database.get_texture("Spyro-Distant model")["related"],
        )
        lod_family = database.create_entity(
            "Spyro body LOD family", "LOD family",
            description="Synthetic base and distant-model family.",
            game_identity=("serial", "SLUS-12345"),
            metadata={
                "lod_release_game_id": body_target["game_id"],
                "tags": [],
            },
        )
        database.associate_texture(
            "Spyro-Body", lod_family, role="Base level",
            confirmation_status="confirmed",
        )
        database.associate_texture(
            "Spyro-Distant model", lod_family, role="Distant level",
            confirmation_status="confirmed",
        )
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(lod_family)
        self.root.update()
        self.assertEqual(self.window._encyclopedia_role_filter.get(), "All roles")
        self.assertEqual(
            set(self.window._encyclopedia_collection.get_children()),
            {"Spyro-Body", "Spyro-Distant model"},
        )
        self.root.update()
        self._acceptance_screenshot("spyro-lod-family")
        self.window.open_texture_by_id("Spyro-Body")
        self._pump_until(lambda: self.window._detail_id == "Spyro-Body")
        self.window.show_texture_inspector()
        inspector_window = next(
            child for child in self.root.winfo_children()
            if isinstance(child, app.tk.Toplevel)
            and child.title() == "Texture inspector"
        )
        self.root.update()
        self._acceptance_screenshot("texture-inspector-light")
        self.window.toggle_theme()
        self.root.update()
        self._acceptance_screenshot("texture-inspector-dark")
        self.window.toggle_theme()
        def comparison_widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from comparison_widgets(child)

        comparison_button = next(
            widget for widget in comparison_widgets(inspector_window)
            if isinstance(widget, app.ttk.Button)
            and widget.cget("text") == "Compare versions"
        )
        comparison_button.invoke()
        self.root.update()
        comparison_window = next(
            child for child in inspector_window.winfo_children()
            if isinstance(child, app.tk.Toplevel)
            and child.title() == "Local version comparison"
        )
        comparison_labels = [
            widget.cget("text")
            for widget in comparison_widgets(comparison_window)
            if isinstance(widget, app.ttk.Label)
        ]
        self.assertTrue(
            any("Original ·" in label for label in comparison_labels),
            repr(comparison_labels),
        )
        self.assertTrue(any(
            "Replacement ·" in label for label in comparison_labels
        ))
        close_comparison = comparison_window.protocol("WM_DELETE_WINDOW")
        if close_comparison:
            comparison_window.tk.call(close_comparison)
        close_inspector = inspector_window.protocol("WM_DELETE_WINDOW")
        if close_inspector:
            inspector_window.tk.call(close_inspector)

        self.window.open_game_overview(game_id)
        self.window._overview_open_review_queue()
        self.assertEqual(self.window._review_center_release_id, game_id)
        self.assertTrue(self.window._review_center_frame.winfo_manager())
        self.window.open_unclassified(game_id=game_id)
        review_dialog = next(
            child for child in self.root.winfo_children()
            if isinstance(child, app.tk.Toplevel)
            and child.title() == "Documentation review queue"
        )

        def review_widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from review_widgets(child)

        review_controls = list(review_widgets(review_dialog))
        local_image_control = next(
            widget for widget in review_controls
            if isinstance(widget, app.ttk.Checkbutton)
            and widget.cget("text") == "Available local image"
        )
        for widget in review_controls:
            if (
                isinstance(widget, app.ttk.Checkbutton)
                and widget is not local_image_control
                and widget.instate(["selected"])
            ):
                widget.invoke()
        next(
            widget for widget in review_controls
            if isinstance(widget, app.ttk.Button)
            and widget.cget("text") == "Review matching textures"
        ).invoke()
        self._pump_until(lambda: self.window.table.exists("Spyro-Missing image"))
        self.assertEqual(self.window._review_missing_filters, ("local_image",))
        self._acceptance_screenshot("missing-image-review")

        self.window.open_encyclopedia()
        self.window._encyclopedia_role_filter.set("All roles")
        self.window._encyclopedia_open_entity(entities["Tor's House"])
        self.assertEqual(self.window._encyclopedia_search_var.get(), "Tor's House")
        self.assertTrue(self.window._encyclopedia_list.curselection())
        self.window._encyclopedia_context.set("Interior")
        self.window._encyclopedia_load_collection(reset=True)
        self.assertEqual(
            set(collection.get_children()),
            {
                "Tor's House-Roof", "Tor's House-Walls",
                "Tor's House-Windows", "Tor's House-Furniture",
            },
        )
        self.root.update()
        self.window._gallery_cards[("entity", "Tor's House-Walls")]["canvas"].event_generate(
            "<Button-1>"
        )
        self._acceptance_screenshot("house-interior")
        self.window._encyclopedia_context.set("Exterior")
        self.window._encyclopedia_load_collection(reset=True)
        self.assertEqual(
            set(collection.get_children()),
            {"Tor's House-Roof", "Tor's House-Doors", "Tor's House-Floors"},
        )
        self.root.update()
        self.window._gallery_cards[("entity", "Tor's House-Roof")]["canvas"].event_generate(
            "<Button-1>"
        )
        self._acceptance_screenshot("house-exterior")
        roof = self.window._encyclopedia_collection_rows["Tor's House-Roof"]
        self.assertEqual(set(roof["usage_contexts"].split(",")), {"Interior", "Exterior"})

        self.window._encyclopedia_open_entity(entities["Tor's Farm"])
        self.window._encyclopedia_nested.set(True)
        self.window._encyclopedia_load_collection(reset=True)
        self.assertEqual(len(collection.get_children()), 10)
        self.assertEqual(list(collection.get_children()).count("Tor's House-Roof"), 1)
        roof = self.window._encyclopedia_collection_rows["Tor's House-Roof"]
        self.assertEqual(set(roof["texture_roles"].split(",")), {"Roof", "Buildings"})
        self.root.update()
        self.window._gallery_cards[("entity", "Tor's House-Roof")]["canvas"].event_generate(
            "<Button-1>"
        )
        self._acceptance_screenshot("farm-nested")

        self.window.detail_vars["description"].set("Documented roof")
        self.assertTrue(self.window.save_details())
        self.assertEqual(database.get_texture("Tor's House-Roof")["description"], "Documented roof")
        self.window.undo_catalog_change()
        self.assertEqual(database.get_texture("Tor's House-Roof")["description"], "Roof")
        self.window.redo_catalog_change()
        self.assertEqual(database.get_texture("Tor's House-Roof")["description"], "Documented roof")
        collection.selection_set(
            ("Tor's Farm-Terrain", "Tor's Farm-Vegetation"),
        )
        shared_category = database.add_category("Landscape")
        self.window.open_quick_documentation()
        self.root.update()
        batch_dialog = next(
            child for child in self.root.winfo_children()
            if isinstance(child, app.tk.Toplevel)
            and child.title() == "Quick documentation"
        )
        self._acceptance_screenshot("multi-selection")
        def all_widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from all_widgets(child)

        batch_widgets = list(all_widgets(batch_dialog))
        batch_category_picker = next(
            widget for widget in batch_widgets
            if isinstance(widget, app.ttk.Combobox)
            and widget.grid_info().get("row") == 7
        )
        batch_category_picker.set("Landscape")
        next(
            widget for widget in batch_widgets
            if isinstance(widget, app.ttk.Button)
            and widget.cget("text") == "Apply shared classifications"
        ).invoke()
        for texture_id in ("Tor's Farm-Terrain", "Tor's Farm-Vegetation"):
            self.assertTrue(database.connection.execute(
                "SELECT 1 FROM texture_categories WHERE texture_id=? AND category_id=?",
                (texture_id, shared_category),
            ).fetchone())
        batch_dialog.destroy()
        self.root.update()
        catalog_path = Path(self.temporary.name) / "synthetic.ps2tdb"
        self.assertTrue(self.window._save_working_database(catalog_path))
        with app.SQLiteCatalog(catalog_path) as reopened:
            self.assertEqual(reopened.get_texture("Tor's House-Roof")["description"], "Documented roof")
            manifest = Path(self.temporary.name) / "synthetic.json"
            reopened.export_manifest(manifest)
        self.assertNotIn(str(directory), manifest.read_text())
        with app.SQLiteCatalog(Path(self.temporary.name) / "imported.ps2tdb") as imported:
            self.assertGreater(imported.import_manifest(manifest), 0)
            self.assertEqual(imported.get_texture("Tor's House-Roof")["description"], "Documented roof")
            self.assertEqual(
                len(imported.texture_entities("Tor's House-Roof")), 3,
            )
            self.assertEqual(
                imported.get_texture("Spyro-Body")["path"], "",
            )
            self.assertEqual(
                {
                    "id": "Spyro-Body", "relation": "variant_of",
                } in imported.get_texture("Spyro-Distant model")["related"],
                True,
            )
            imported.register_contributor("community-curator", "Community Curator")
            imported.update_entity(
                entities["Spyro"],
                description="Incoming community proposal",
                contributor_id="community-curator",
            )
            community_entity = imported.create_entity(
                "Tor's Farm field notes", "Location",
                description="Community-contributed collection notes.",
                game_identity=("serial", "SLUS-12345"),
                contributor_id="community-curator",
            )
            imported.add_entity_relationship(
                community_entity, entities["Tor's Farm"], "located within",
            )
            imported.associate_texture(
                "Tor's House-Roof", community_entity, role="Field note",
                usage_context="Exterior", confirmation_status="confirmed",
                contributor_id="community-curator",
            )
            imported.record_revision(
                "Spyro-Body", {"note": "Community variant comparison"},
                contributor_id="community-curator",
                moderation_status="accepted",
            )
            community_manifest = Path(self.temporary.name) / "community-merge.ps2tdb.json"
            imported.export_manifest(community_manifest)

        preview = Mock()
        preview.winfo_exists.return_value = False
        with (
            patch.object(
                app.filedialog, "askopenfilename",
                return_value=str(community_manifest),
            ),
            patch.object(self.window, "_show_database_comparison", return_value=preview),
            patch.object(self.window.root, "wait_window"),
            patch.object(self.window, "_resolve_sqlite_merge_conflicts", return_value={}),
            patch.object(
                self.window, "_resolve_sqlite_entity_conflicts",
                return_value={
                    entities["Spyro"]: {
                        "action": "keep", "target_id": entities["Spyro"],
                    },
                },
            ),
            patch.object(app.messagebox, "askyesno", return_value=True),
            patch.object(app.messagebox, "showerror") as showerror,
            patch.object(app.messagebox, "showinfo"),
        ):
            self.window.merge_database()
        showerror.assert_not_called()
        self.assertEqual(
            database.get_entity(entities["Spyro"])["description"],
            "Synthetic documentation for Spyro",
        )
        self.assertIsNotNone(database.get_entity(community_entity))
        self.assertIn(
            community_entity,
            {
                item["entity_id"]
                for item in database.texture_entities("Tor's House-Roof")
            },
        )
        self.assertIn(
            {
                "entity_id": entities["Tor's Farm"],
                "relation_type": "located within",
            },
            [
                {
                    "entity_id": item["entity_id"],
                    "relation_type": item["relation_type"],
                }
                for item in database.get_entity(community_entity)["relationships"]
            ],
        )
        revision = database.revision_history("Spyro-Body")[-1]
        self.assertEqual(revision["contributor_id"], "community-curator")
        self.assertEqual(
            revision["payload"], {"note": "Community variant comparison"},
        )
        self.addCleanup(self.window._last_merge_backup.unlink, missing_ok=True)
        post_merge_path = Path(self.temporary.name) / "merged.ps2tdb"
        self.assertTrue(self.window._save_working_database(post_merge_path))
        with app.SQLiteCatalog(post_merge_path) as reopened_after_merge:
            self.assertIsNotNone(reopened_after_merge.get_entity(community_entity))
            self.assertIn(
                community_entity,
                {
                    item["entity_id"]
                    for item in reopened_after_merge.texture_entities(
                        "Tor's House-Roof"
                    )
                },
            )
            self.assertEqual(
                reopened_after_merge.get_entity(community_entity)["contributor_id"],
                "community-curator",
            )
            self.assertEqual(
                reopened_after_merge.get_entity(community_entity)["relationships"][0][
                    "relation_type"
                ],
                "located within",
            )
            self.assertEqual(
                reopened_after_merge.revision_history("Spyro-Body")[-1][
                    "contributor_id"
                ],
                "community-curator",
            )

    def test_encyclopedia_texture_navigation_respects_cancelled_edits(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="first", file_name="first.png", related=[]),
            self.record(id="second", file_name="second.png", related=[],
                        pcsx2_identifier="replacement-b",
                        path=str(Path(self.temporary.name) / "b.png")),
        ])
        entity_id = database.create_entity("Test building", "Building")
        database.associate_texture("second", entity_id)
        self.window.refresh()
        self.window.table.selection_set("first")
        self.window.on_select()
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(entity_id)
        self.window.detail_vars["description"].set("Unsaved edit")
        self.window._encyclopedia_collection.selection_set("second")
        with patch.object(app.messagebox, "askyesnocancel", return_value=None):
            self.window._encyclopedia_select_main_texture()
        self.assertEqual(self.window._detail_id, "first")
        self.assertEqual(self.window.detail_vars["description"].get(), "Unsaved edit")
        self.assertEqual(database.get_texture("first")["description"], "Original description")

    def test_workspace_history_restores_encyclopedia_filters_and_cancel(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="house-roof", related=[])])
        entity = database.create_entity("Test house", "Building")
        database.associate_texture(
            "house-roof", entity, role="Roof", usage_context="Exterior",
        )
        self.window._workspace_navigate(self.window.open_encyclopedia, "Encyclopedia")
        self.root.update()
        self.window._encyclopedia_search_var.set("house")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_open_entity(entity)
        self.window._encyclopedia_nested.set(True)
        self.window._encyclopedia_context.set("Exterior")
        self.window._encyclopedia_role_filter.set("Roof")
        self.window._encyclopedia_load_collection(reset=True)
        self.window._workspace_navigate(self.window._navigate_gallery, "Gallery")
        self.root.update()
        self.window._workspace_back()
        self.root.update()
        self.assertEqual(self.window._encyclopedia_entity_id, entity)
        self.assertEqual(self.window._encyclopedia_search_var.get(), "house")
        self.assertTrue(self.window._encyclopedia_nested.get())
        self.assertEqual(self.window._encyclopedia_context.get(), "Exterior")
        self.assertEqual(self.window._encyclopedia_role_filter.get(), "Roof")
        self.assertEqual(self.window._encyclopedia_collection.get_children(), ("house-roof",))

        self.window._encyclopedia_description.set("Unsaved entity edit")
        history_before = list(self.window._workspace_history)
        forward_before = list(self.window._workspace_forward_history)
        with patch.object(app.messagebox, "askyesnocancel", return_value=None):
            self.window._workspace_forward()
        self.assertEqual(self.window._workspace_history, history_before)
        self.assertEqual(self.window._workspace_forward_history, forward_before)
        self.assertEqual(self.window._encyclopedia_entity_id, entity)

    def test_entity_gallery_selects_shared_inspector_and_saves_next(self):
        if os.environ.get("PS2TDB_ACCEPTANCE_GEOMETRY"):
            self.root.geometry(os.environ["PS2TDB_ACCEPTANCE_GEOMETRY"] + "+0+0")
        database = self.window.sqlite_catalog
        directory = Path(self.temporary.name) / "entity-inspector"
        directory.mkdir()
        records = []
        entity = database.create_entity("Spyro", "Character")
        for index, role in enumerate(("Body", "Head", "Wings")):
            path = directory / f"{index}.png"
            write_test_png(path, alpha=False)
            records.append(self.record(
                id=f"spyro-{index}", file_name=path.name, path=str(path),
                pcsx2_identifier=f"spyro-{index}", description=role, related=[],
            ))
        database.import_records(records)
        for index, role in enumerate(("Body", "Head", "Wings")):
            database.associate_texture(
                f"spyro-{index}", entity, role=role,
                confirmation_status="unverified",
            )
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(entity)
        if not self.window._gallery_entity_view:
            self.window._encyclopedia_toggle_gallery()
        self.root.update()
        card = self.window._gallery_cards[("entity", "spyro-0")]
        card["canvas"].event_generate("<Button-1>")
        self.root.update()
        self.assertEqual(self.window._detail_id, "spyro-0")
        self.assertTrue(
            self.window._workspace_inspector.winfo_ismapped(),
            (self.window._workspace_pane.panes(), self.window._workspace_pane.pack_info(),
             self.window._workspace_pane.winfo_geometry(),
             self.window._workspace_inspector.winfo_geometry()),
        )
        self.assertTrue(self.window._encyclopedia_window.winfo_ismapped())
        self.assertEqual(self.window.detail_vars["description"].get(), "Body")
        self.window.detail_vars["display_name"].set("Spyro body")
        self.window.save_detail_next_button.invoke()
        self.root.update()
        self.assertEqual(
            database.get_texture("spyro-0")["metadata"]["display_name"], "Spyro body",
        )
        self.assertEqual(self.window._detail_id, "spyro-1")
        self.window.detail_vars["description"].set("Unsaved edit")
        self.window._encyclopedia_context.set("Exterior")
        with patch.object(app.messagebox, "askyesnocancel", return_value=None):
            self.window._encyclopedia_load_collection(reset=True)
        self.assertEqual(self.window._detail_id, "spyro-1")
        self.assertEqual(self.window.detail_vars["description"].get(), "Unsaved edit")
        self.assertEqual(self.window._encyclopedia_context.get(), "All uses")
        self.window.discard_detail_button.invoke()
        self.assertEqual(self.window.detail_vars["description"].get(), "Head")
        self.window._gallery_cards[("entity", "spyro-2")]["canvas"].event_generate(
            "<Button-1>", state=0x0004,
        )
        self.root.update()
        self.assertEqual(
            set(self.window._encyclopedia_collection.selection()),
            {"spyro-1", "spyro-2"},
        )
        self.window.more_documentation_button.invoke()
        dialog = next(
            child for child in self.root.winfo_children()
            if isinstance(child, app.tk.Toplevel)
            and child.title() == "Quick documentation"
        )
        wrapper = dialog.winfo_children()[0]
        header = wrapper.grid_slaves(row=0, column=0)[0].cget("textvariable")
        self.assertIn("of 2", self.root.getvar(header))
        self._acceptance_screenshot("multi-selection")
        dialog.destroy()

    def test_entity_navigation_preserves_or_resolves_unsaved_entity_edits(self):
        database = self.window.sqlite_catalog
        first = database.create_entity("First place", "Location")
        second = database.create_entity("Second place", "Location")
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(first)

        self.window._encyclopedia_description.set("Pending description")
        with patch.object(app.messagebox, "askyesnocancel", return_value=None):
            self.window._encyclopedia_open_entity(second)
        self.assertEqual(self.window._encyclopedia_entity_id, first)
        self.assertEqual(self.window._encyclopedia_description.get(), "Pending description")
        self.assertEqual(database.get_entity(first)["description"], "")

        with patch.object(app.messagebox, "askyesnocancel", return_value=True):
            self.window._encyclopedia_open_entity(second)
        self.assertEqual(self.window._encyclopedia_entity_id, second)
        self.assertEqual(database.get_entity(first)["description"], "Pending description")

        self.window._encyclopedia_name.set("Unsaved replacement name")
        with patch.object(app.messagebox, "askyesnocancel", return_value=False):
            self.window._encyclopedia_open_entity(first)
        self.assertEqual(self.window._encyclopedia_entity_id, first)
        self.assertEqual(database.get_entity(second)["name"], "Second place")

        self.window._encyclopedia_new()
        self.window._encyclopedia_name.set("Unsaved new place")
        with patch.object(app.messagebox, "askyesnocancel", return_value=None):
            self.window._encyclopedia_open_entity(second)
        self.assertIsNone(self.window._encyclopedia_entity_id)
        with patch.object(app.messagebox, "askyesnocancel", return_value=False):
            self.window._encyclopedia_open_entity(second)
        self.assertEqual(self.window._encyclopedia_entity_id, second)
        self.assertEqual(database.search_entities("Unsaved new place")[1], 0)

    def test_related_navigation_distinguishes_duplicate_entity_names(self):
        database = self.window.sqlite_catalog
        parent = database.create_entity("Region", "Location")
        first = database.create_entity("House", "Building")
        second = database.create_entity("House", "Building")
        database.add_entity_relationship(first, parent, "located within")
        database.add_entity_relationship(second, parent, "located within")
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(parent)
        self.assertIn(first, self.window._encyclopedia_related_ids.values())
        self.assertIn(second, self.window._encyclopedia_related_ids.values())
        values = self.window._encyclopedia_related_list["values"]
        self.assertEqual(len(values), len(set(values)))
        index = next(
            i for i, row in enumerate(self.window._encyclopedia_related_rows)
            if row["entity_id"] == second
        )
        self.window._encyclopedia_related_list.current(index)
        self.window._encyclopedia_open_related()
        self.assertEqual(self.window._encyclopedia_entity_id, second)

    def test_scoped_encyclopedia_export_and_gui_merge_preserve_entity_data(self):
        source = self.window.sqlite_catalog
        source.import_records([self.record(id="shared", related=[])])
        source.register_contributor("entity-curator", "Entity Curator")
        region = source.create_entity("Region", "Location", contributor_id="entity-curator")
        house = source.create_entity(
            "House", "Building", contributor_id="entity-curator",
            game_identity=("serial", "SLUS-12345"),
        )
        source.create_entity("Unrelated", "Character")
        source.add_entity_relationship(house, region, "located within")
        source.assign_entity_category(house, "builtin:building.houses")
        source.associate_texture(
            "shared", house, role="Wall", usage_context="Interior",
            contributor_id="entity-curator",
        )
        self.window.refresh()
        self.window.table.selection_set("shared")
        manifest = Path(self.temporary.name) / "entity.ps2tdb.json"
        with (
            patch.object(app.filedialog, "asksaveasfilename", return_value=str(manifest)),
            patch.object(app.messagebox, "showinfo"),
            patch.object(
                self.window, "_choose_contribution_export_scope",
                return_value={"texture_ids": ("shared",)},
            ),
        ):
            self.window.export_contribution()
        self.assertNotIn(self.record()["path"], manifest.read_text(encoding="utf-8"))
        with app.SQLiteCatalog(Path(self.temporary.name) / "recipient.ps2tdb") as recipient:
            self.assertEqual(recipient.import_manifest(manifest), 1)
            self.assertEqual(recipient.import_manifest(manifest), 0)
            self.assertEqual(recipient.search_entities("Unrelated")[1], 0)
            self.assertEqual(recipient.search_entities("House")[1], 1)
            self.assertEqual(recipient.get_entity(house)["contributor_id"], "entity-curator")
            self.assertEqual(recipient.get_entity(house)["categories"][0]["id"],
                             "builtin:building.houses")
            self.assertEqual(recipient.related_entities_page(house)[0][0]["entity_id"], region)
            association = recipient.texture_entities("shared")[0]
            self.assertEqual((association["role"], association["usage_context"]),
                             ("Wall", "Interior"))
            self.assertEqual(
                recipient.connection.execute(
                    "SELECT contributor_id FROM texture_entity_associations "
                    "WHERE texture_id='shared'"
                ).fetchone()["contributor_id"], "entity-curator"
            )
            self.assertEqual(recipient.get_texture("shared")["path"], "")
            data = json.loads(manifest.read_text(encoding="utf-8"))
            next(item for item in data["entities"] if item["id"] == house)["name"] = "Different house"
            conflict = Path(self.temporary.name) / "conflict.ps2tdb.json"
            conflict.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises((ValueError, sqlite3.IntegrityError)):
                recipient.import_manifest(conflict)
            self.assertEqual(recipient.get_entity(house)["name"], "House")

        with app.SQLiteCatalog(Path(self.temporary.name) / "local-recipient.ps2tdb") as recipient:
            local_path = str(Path(self.temporary.name) / "recipient-local.png")
            recipient.import_records([self.record(id="shared", related=[], path=local_path)])
            self.assertEqual(recipient.import_manifest(manifest), 0)
            self.assertEqual(recipient.get_texture("shared")["path"], local_path)

        before = source.connection.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        preview = Mock()
        preview.winfo_exists.return_value = False
        with (
            patch.object(app.filedialog, "askopenfilename", return_value=str(manifest)),
            patch.object(self.window, "_show_database_comparison", return_value=preview),
            patch.object(self.window.root, "wait_window"),
            patch.object(self.window, "_resolve_sqlite_merge_conflicts", return_value={}),
            patch.object(
                self.window, "_resolve_sqlite_entity_conflicts",
                return_value={house: {"action": "keep", "target_id": house}},
            ),
            patch.object(app.messagebox, "askyesno", return_value=True),
            patch.object(app.messagebox, "showerror") as showerror,
            patch.object(app.messagebox, "showinfo"),
        ):
            self.window.merge_database()
        showerror.assert_not_called()
        self.assertEqual(source.get_entity(house)["name"], "House")
        self.assertEqual(
            source.connection.execute("SELECT COUNT(*) FROM entities").fetchone()[0], before
        )
        self.addCleanup(self.window._last_merge_backup.unlink, missing_ok=True)

    def _import_gallery_records(self, count, *, png_ids=(), corrupt_ids=(), unsupported_ids=()):
        records = []
        png_ids = set(png_ids)
        corrupt_ids = set(corrupt_ids)
        unsupported_ids = set(unsupported_ids)
        for index in range(count):
            texture_id = f"gallery-{index:04d}"
            suffix = ".dds" if index in unsupported_ids else ".png"
            path = Path(self.temporary.name) / f"{texture_id}{suffix}"
            if index in png_ids:
                write_test_png(path, alpha=True)
            elif index in corrupt_ids:
                path.write_bytes(b"\x89PNG\r\n\x1a\nnot a valid image")
            elif index in unsupported_ids:
                path.write_bytes(b"DDS ")
            records.append(self.record(
                id=texture_id,
                path=str(path),
                file_name=f"{texture_id}{suffix}",
                pcsx2_identifier=f"replacement-{texture_id}",
                file_sha256=f"{index:064x}",
                description=f"Readable texture {index}",
                source_kind="replacement" if index % 2 else "dump",
                width=2 if index in png_ids else None,
                height=2 if index in png_ids else None,
                alpha=True if index in png_ids else None,
                variant_of="gallery-0001" if index == 0 and count > 1 else "",
                related=[],
            ))
        self.window.sqlite_catalog.import_records(records)
        self.window.refresh()
        return [f"gallery-{index:04d}" for index in range(count)]

    def _scroll_gallery_to_id(self, texture_id):
        self._pump_until(lambda: texture_id in self.window._gallery_visible_ids)
        layout = self.window._main_gallery_layout
        index = self.window._gallery_visible_ids.index(texture_id)
        row = index // layout["columns"]
        self.window.main_gallery_canvas.yview_moveto(
            layout["offsets"][row] / (layout["offsets"][-1] + 8)
        )
        self._pump_until(lambda: ("main", texture_id) in self.window._gallery_cards)

    def test_gallery_cards_show_names_sources_and_support_keyboard_and_copy(self):
        texture_ids = self._import_gallery_records(3, png_ids={0})
        database = self.window.sqlite_catalog
        database.update_texture_fields(
            texture_ids[0], {"metadata": {"display_name": "Dragon scales"}}
        )
        self.window._toggle_gallery_view()
        self._pump_until(
            lambda: self.window._sqlite_query_task is None
            and self.window._sqlite_query_pending is None
            and ("main", texture_ids[0]) in self.window._gallery_cards
        )
        card = self.window._gallery_cards[("main", texture_ids[0])]
        self.assertEqual(card["name"].cget("text"), "Dragon scales")
        self.assertEqual(card["source"].cget("text"), "Original / dump · Variant")
        self.assertIn("Local", card["status"].cget("text"))
        self.assertEqual(
            self.window._gallery_cards[("main", texture_ids[1])]["source"].cget("text"),
            "Replacement",
        )
        self.assertIn(
            "Missing",
            self.window._gallery_cards[("main", texture_ids[1])]["status"].cget("text"),
        )
        with patch.object(self.window.copy_menu, "tk_popup"), \
             patch.object(self.window, "_copy_to_clipboard") as copy_text:
            self.window._gallery_context_menu(SimpleNamespace(x_root=0, y_root=0), texture_ids[0])
            self.window.copy_menu.invoke(0)
        copy_text.assert_called_once_with("Dragon scales")

        canvas = self.window.main_gallery_canvas
        canvas.tk_focusPrev().focus_force()
        self.root.update()
        self.root.focus_get().event_generate("<Tab>")
        self.root.update()
        self.assertEqual(self.root.focus_get(), canvas)
        card["source"].event_generate("<Button-1>", x=5, y=5)
        self.root.update()
        self.assertEqual(self.window._gallery_selection, {texture_ids[0]})
        canvas.event_generate("<KeyPress-End>")
        self.root.update()
        self.assertEqual(self.window._gallery_selection, {texture_ids[-1]})
        canvas.event_generate("<Shift-KeyPress-Home>")
        self.root.update()
        self.assertEqual(self.window._gallery_selection, set(texture_ids))

        missing_card = self.window._gallery_cards[("main", texture_ids[1])]
        self.window._set_gallery_placeholder(missing_card, "Missing local image.")
        self.window.dark_mode.set(not self.window.dark_mode.get())
        self.window._apply_theme()
        self.assertEqual(
            self.window.style.lookup("GalleryHint.TLabel", "background"),
            self.window._gallery_cards[("main", texture_ids[0])]["frame"].cget("background"),
        )
        placeholder = missing_card["canvas"].find_withtag("preview-content")[0]
        self.assertEqual(
            missing_card["canvas"].itemcget(placeholder, "fill"),
            "#d0d7e2" if self.window.dark_mode.get() else "#586579",
        )

    def test_gallery_context_and_inspector_keep_exact_multigame_target(self):
        filename = "ABCDEF0123456789-00000000.png"
        paths = [Path(self.temporary.name) / f"game-{index}.png" for index in range(2)]
        for path in paths:
            write_test_png(path, alpha=True)
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(
                id=f"journey-{index}", game=f"Game {index}",
                game_serial=f"SLUS-0000{index + 1}", path=str(path),
                file_name=filename, pcsx2_identifier="ABCDEF0123456789-00000000",
                description="", tags=[], metadata={"display_name": f"Name {index}"},
                file_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                related=[], source_kind="dump",
            )
            for index, path in enumerate(paths)
        ])
        database.attach_file_versions([(
            "journey-1", self.record(
                id="journey-1", game="Game 1", game_serial="SLUS-00002",
                path=str(paths[0]), file_name=filename,
                pcsx2_identifier="ABCDEF0123456789-00000000",
                file_sha256=hashlib.sha256(paths[0].read_bytes()).hexdigest(),
                source_kind="replacement", related=[],
            ),
        )])
        database.update_texture_fields("journey-1", {
            "description": "Folder suggestion", "tags": ["scenery"],
            "metadata": {
                "display_name": "Name 1",
                "description_origin": "folder_filename_suggestion",
            },
        })
        self.window.refresh()
        self.window._toggle_gallery_view()
        self._pump_until(lambda: all(
            ("main", f"journey-{index}") in self.window._gallery_cards
            for index in range(2)
        ))
        self.window._gallery_card_click("main", "journey-0", SimpleNamespace(state=0))
        selection = set(self.window._gallery_selection)
        inspector_windows = []
        review_windows = []
        original_inspector = app.TextureInspectorWindow
        original_review = app.FileVersionReviewWindow
        def inspector_factory(*args, **kwargs):
            inspector = original_inspector(*args, **kwargs)
            inspector_windows.append(inspector)
            return inspector
        def review_factory(*args, **kwargs):
            review = original_review(*args, **kwargs)
            review_windows.append(review)
            return review
        try:
            with patch.object(self.window.copy_menu, "tk_popup"), \
                 patch.object(app, "TextureInspectorWindow", side_effect=inspector_factory), \
                 patch.object(app, "FileVersionReviewWindow", side_effect=review_factory), \
                 patch.object(self.window, "open_quick_documentation") as document:
                self.window._gallery_context_menu(
                    SimpleNamespace(x_root=0, y_root=0), "journey-1",
                )
                menu = self.window.copy_menu
                labels = {
                    menu.entrycget(index, "label"): index
                    for index in range(menu.index("end") + 1)
                    if menu.type(index) == "command"
                }
                menu.invoke(labels["Copy PCSX2 filename"])
                self.assertEqual(self.root.clipboard_get(), filename)
                menu.invoke(labels["Inspect image…"])
                inspector = inspector_windows[-1]
                self.assertEqual(inspector.texture["id"], "journey-1")
                self.assertEqual(len(inspector.versions), 2)
                self.assertIn("Name: Name 1", inspector.documentation_text.get("1.0", "end"))
                self.assertIn(
                    "Description (folder / filename suggestion): Folder suggestion",
                    inspector.documentation_text.get("1.0", "end"),
                )
                self.assertEqual(self.window._gallery_selection, selection)
                self.assertEqual(inspector._advanced_values["PCSX2 filename"].get(), filename)
                inspector.on_document()
                document.assert_called_once_with(texture_ids=["journey-1"])
                inspector.on_review_versions()
                self.assertEqual(review_windows[-1].texture_id, "journey-1")
                menu.invoke(labels["Review local versions…"])
                review = review_windows[-1]
                self.assertEqual(review.texture_id, "journey-1")
                version_id = next(iter(review.versions))
                before = review.versions[version_id]["classification_status"]
                review.table.selection_set(version_id)
                review._selection_changed()
                review.confirm_classification()
                self._pump_until(lambda: not review._classification_pending)
                self.assertIn("confirmed", review.status.get())
                self.assertEqual(review.versions[version_id]["classification_status"], "confirmed")
                self.window.undo_catalog_change()
                self.assertEqual(
                    next(v for v in database.file_versions("journey-1") if v["id"] == version_id)
                    ["classification_status"], before,
                )
                with patch.object(self.window, "_active_sqlite_catalog", return_value=None):
                    with self.assertRaisesRegex(ValueError, "active catalog changed"):
                        review.classification_callback("journey-1", version_id)
                for geometry in ("900x650", "1280x900"):
                    self.root.geometry(geometry)
                    for dark in (False, True):
                        self.window.dark_mode.set(dark)
                        self.window._apply_theme()
                        self.root.update()
                        card = self.window._gallery_cards[("main", "journey-0")]
                        self.assertIn(
                            "Documentation: Partially documented",
                            card["status"].cget("text"),
                        )
                        suggested = self.window._gallery_cards[("main", "journey-1")]
                        self.assertIn(
                            "Documentation: Suggested",
                            suggested["status"].cget("text"),
                        )
                        self.assertTrue(card["frame"].winfo_ismapped())
                canvas = self.window.main_gallery_canvas
                canvas.focus_force()
                self.root.update()
                canvas.event_generate("<Return>")
                self.root.update()
                self.assertEqual(inspector_windows[-1].texture["id"], "journey-0")
                self.assertEqual(self.window._gallery_selection, selection)
        finally:
            for review in review_windows:
                review.close()
            for inspector in inspector_windows:
                inspector.close()

    def test_gallery_selection_limit_preserves_selection_and_anchor(self):
        texture_ids = self._import_gallery_records(2)
        self.window._toggle_gallery_view()
        self._pump_until(lambda: len(self.window._gallery_visible_ids) == 2)
        self.window._gallery_card_click("main", texture_ids[0], SimpleNamespace(state=0))
        with patch("app.MAX_MANUAL_BULK_SELECTION", 1), \
             patch("app.messagebox.showinfo") as warning:
            self.window._gallery_card_click("main", texture_ids[1], SimpleNamespace(state=4))
        warning.assert_called_once()
        self.assertEqual(self.window._gallery_selection, {texture_ids[0]})
        self.assertEqual(self.window._gallery_last_selected_id, texture_ids[0])

    def test_gallery_visibility_idle_callback_is_cancelled_at_shutdown(self):
        self.root.update()
        self.window._schedule_gallery_thumbnail_visibility("main")
        after_id = self.window._gallery_visibility_after["main"]
        self.assertIn(after_id, self.root.tk.call("after", "info"))
        self.window._cleanup_working_database()
        self.assertNotIn(after_id, self.root.tk.call("after", "info"))
        self.assertEqual(self.window._gallery_visibility_after, {})
        self.window._schedule_gallery_thumbnail_visibility("main")
        self.assertEqual(self.window._gallery_visibility_after, {})

    def test_gallery_documentation_status_distinguishes_unverified_associations(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id=texture_id, file_name=f"{texture_id}.png",
                        pcsx2_identifier=texture_id, description="", tags=[],
                        metadata={}, related=[])
            for texture_id in ("suggested", "unverified", "confirmed", "undocumented")
        ])
        database.import_records([
            self.record(id="partial", file_name="partial.png", pcsx2_identifier="partial",
                        description="", tags=["blue"], metadata={}, related=[])
        ])
        entity = database.create_entity("Test entity", "Character")
        for texture_id in ("suggested", "unverified", "confirmed"):
            database.associate_texture(
                texture_id, entity, role="Body", usage_context="Gameplay",
                confirmation_status=texture_id,
            )
        self.window._toggle_gallery_view()
        self._pump_until(lambda: len(self.window._gallery_visible_ids) == 5)
        for texture_id in ("suggested", "unverified"):
            self.assertIn(
                "Documentation: Suggested",
                self.window._gallery_cards[("main", texture_id)]["status"].cget("text"),
            )
        self.assertIn(
            "Documentation: Confirmed",
            self.window._gallery_cards[("main", "confirmed")]["status"].cget("text"),
        )
        self.assertIn(
            "Documentation: Partially documented",
            self.window._gallery_cards[("main", "partial")]["status"].cget("text"),
        )
        self.assertIn(
            "Documentation: Undocumented",
            self.window._gallery_cards[("main", "undocumented")]["status"].cget("text"),
        )

    def test_review_center_displays_shared_documentation_status(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(
                id="review-status", file_name="review-status.png",
                pcsx2_identifier="review-status", description="Folder / generated",
                metadata={"description_origin": "folder_filename_suggestion"},
                related=[],
            ),
        ])
        row = database._record_by_id("review-status")
        row.update(review_source="corrections", review_kind="Documentation review")
        self.window._review_center_rows = {}
        self.window._review_center_offset = 0
        self.window._review_center_display_page(database, [row], 1, 50)
        item_id = next(iter(self.window._review_center_rows))
        self.assertEqual(
            self.window._review_center_table.item(item_id, "values")[-1],
            "Suggested",
        )

    def test_gallery_switch_is_sqlite_paged_and_selection_survives_view_changes(self):
        texture_ids = self._import_gallery_records(30, png_ids={0, 1})
        started = time.perf_counter()
        query_calls = []
        original_query_page = app.SQLiteCatalog.query_page

        def query_page(reader, **options):
            query_calls.append(options)
            return original_query_page(reader, **options)

        with patch.object(app.SQLiteCatalog, "query_page", query_page):
            self.window._toggle_gallery_view()
            self._pump_until(
                lambda: self.window._sqlite_query_task is None
                and self.window._sqlite_query_pending is None
            )
        self.assertEqual(query_calls[-1]["limit"], self.window.page_size)
        display_seconds = time.perf_counter() - started
        self.assertGreaterEqual(display_seconds, 0)
        self.assertEqual(self.window.view_mode, "gallery")
        self.assertEqual(len(self.window._gallery_visible_ids), len(texture_ids))
        self.assertNotIn("Gallery limit", self.window.page_status.get())
        self.assertLessEqual(
            len(self.window.main_gallery_contents.winfo_children()), MAX_GALLERY_ITEMS
        )
        self.assertLessEqual(
            self.window._thumbnail_tasks.qsize(),
            MAX_VISIBLE_GALLERY_THUMBNAILS * 3,
        )
        self.assertLessEqual(self.window._thumbnail_results.maxsize, THUMBNAIL_RESULT_QUEUE_SIZE)
        self.assertLessEqual(len(self.window._thumbnail_threads), THUMBNAIL_WORKERS)

        self.window._gallery_card_click("main", texture_ids[0], SimpleNamespace(state=0))
        self.window._gallery_card_click("main", texture_ids[1], SimpleNamespace(state=4))
        self.assertEqual(self.window._detail_id, texture_ids[1])
        self.assertEqual(self.window._selected_texture_ids, set(texture_ids[:2]))
        self.window._toggle_gallery_view()
        self.assertEqual(self.window.view_mode, "table")
        self.assertEqual(set(self.window.table.selection()), set(texture_ids[:2]))
        self.window._toggle_gallery_view()
        self.assertEqual(self.window._gallery_selection, set(texture_ids[:2]))

        self._pump_until(
            lambda: self.window._gallery_cards[("main", texture_ids[0])]["image"] is not None
        )
        card = self.window._gallery_cards[("main", texture_ids[0])]
        self.assertIn("Local", card["status"].cget("text"))
        self.assertLessEqual(len(self.window._thumbnail_cache), MAX_THUMBNAIL_CACHE)
        self.assertGreater(len(card["canvas"].find_withtag("checkerboard")), 0)
        manifest = Path(self.temporary.name) / "gallery-metadata-only.ps2tdb.json"
        self.window.sqlite_catalog.export_manifest(manifest)
        image_bytes = Path(self.window.sqlite_catalog.get_texture(texture_ids[0])["path"]).read_bytes()
        self.assertNotIn(image_bytes, manifest.read_bytes())
        texture_columns = {
            row["name"] for row in self.window.sqlite_catalog.connection.execute(
                "PRAGMA table_info(textures)"
            )
        }
        self.assertFalse(any("image_data" in column.casefold() for column in texture_columns))

    def test_gallery_previews_load_only_near_viewport_and_release_scrolled_photos(self):
        texture_ids = self._import_gallery_records(80, png_ids=set(range(80)))
        self.window._toggle_gallery_view()
        self._pump_until(
            lambda: self.window._sqlite_query_task is None
            and self.window._sqlite_query_pending is None
        )
        self.root.update_idletasks()
        self.root.update()
        self._pump_until(
            lambda: bool(self.window._gallery_thumbnail_visible["main"])
        )
        self.assertEqual(len(self.window._gallery_visible_ids), len(texture_ids))
        visible = self.window._gallery_thumbnail_visible["main"]
        self.assertLess(len(visible), len(texture_ids))
        self.assertLessEqual(len(visible), MAX_VISIBLE_GALLERY_THUMBNAILS)
        self.assertLessEqual(len(self.window._thumbnail_pending["main"]), MAX_VISIBLE_GALLERY_THUMBNAILS)
        self.assertLessEqual(self.window._thumbnail_tasks.qsize(), MAX_VISIBLE_GALLERY_THUMBNAILS * 3)
        self.assertLessEqual(len(self.window._thumbnail_cache), MAX_THUMBNAIL_CACHE)
        self.assertLessEqual(
            sum(
                card["image"] is not None
                for (context, _texture_id), card in self.window._gallery_cards.items()
                if context == "main"
            ),
            MAX_VISIBLE_GALLERY_THUMBNAILS,
        )
        self.window.main_gallery_canvas.yview_moveto(1)
        self.root.update()
        self._pump_until(
            lambda: (
                ("main", texture_ids[-1]) in self.window._gallery_cards
                and self.window._gallery_cards[("main", texture_ids[-1])]["image"] is not None
            )
        )
        self.assertNotIn(("main", texture_ids[0]), self.window._gallery_cards)
        self.assertLessEqual(len(self.window._thumbnail_cache), MAX_THUMBNAIL_CACHE)
        self.assertLessEqual(
            sum(
                card["image"] is not None
                for (context, _texture_id), card in self.window._gallery_cards.items()
                if context == "main"
            ),
            MAX_VISIBLE_GALLERY_THUMBNAILS,
        )

    def test_coverage_gallery_keeps_eager_previews_for_its_bounded_page(self):
        texture_ids = self._import_gallery_records(24, png_ids=set(range(24)))
        rows = [
            self.window.sqlite_catalog.get_texture(texture_id)
            for texture_id in texture_ids
        ]
        parent = app.ttk.Frame(self.root)
        parent.pack(fill="both", expand=True)
        self.root.update()
        with (
            patch.object(self.window, "_queue_gallery_thumbnail") as queue_preview,
            patch.object(self.window, "_schedule_gallery_thumbnail_visibility") as lazy,
        ):
            self.window._render_gallery("coverage", parent, rows)
        self.assertEqual(queue_preview.call_count, 24)
        self.assertTrue(all(call.args[0] == "coverage" for call in queue_preview.call_args_list))
        lazy.assert_not_called()
        parent.destroy()

    def test_coverage_gallery_pages_large_version_sets_without_full_materialization(self):
        database = self.window.sqlite_catalog
        texture_id = "large-version-coverage"
        live_path = Path(self.temporary.name) / "large-version-live.png"
        write_test_png(live_path)
        database.import_records([self.record(
            id=texture_id,
            path="",
            file_name="large-version-coverage.png",
            pcsx2_identifier="large-version-coverage",
            related=[],
        )])
        with database.transaction() as connection:
            connection.executemany(
                """INSERT INTO texture_file_versions(
                       id,texture_id,local_path,local_path_key,classification,available
                   ) VALUES(?,?,?,?,?,1)""",
                (
                    (
                        f"version-{index:04d}", texture_id,
                        str(Path(self.temporary.name) / f"missing-{index:04d}.png"),
                        f"missing-{index:04d}", "replacement",
                    )
                    for index in range(1100)
                ),
            )
            connection.execute(
                """INSERT INTO texture_file_versions(
                       id,texture_id,local_path,local_path_key,classification,available
                   ) VALUES(?,?,?,?,?,1)""",
                (
                    "version-zzzz", texture_id, str(live_path), "zzzz-live",
                    "original",
                ),
            )

        with (
            patch.object(
                database, "file_versions",
                side_effect=AssertionError("whole version list must not be loaded"),
            ),
            patch.object(database, "file_versions_page", wraps=database.file_versions_page) as page,
            patch.object(self.window, "_render_gallery") as render,
        ):
            self.window._open_missing_replacement_gallery(database, {}, self.root)

        selected = next(
            row for row in render.call_args.args[2] if row["id"] == texture_id
        )
        self.assertEqual(selected["path"], str(live_path))
        self.assertGreater(page.call_count, 8)
        self.assertTrue(all(call.kwargs["limit"] <= 128 for call in page.call_args_list))
        for child in self.root.winfo_children():
            if isinstance(child, app.tk.Toplevel) and child.title() == "Missing replacement gallery":
                child.destroy()

    def test_gallery_handles_missing_corrupt_and_unsupported_local_images(self):
        self._import_gallery_records(4, png_ids={0}, corrupt_ids={1}, unsupported_ids={3})
        self.window._toggle_gallery_view()
        cards = self.window._gallery_cards
        self._scroll_gallery_to_id("gallery-0002")
        self.assertIn(
            "Missing", cards[("main", "gallery-0002")]["status"].cget("text")
        )

        def preview_text(texture_id):
            canvas = cards[("main", texture_id)]["canvas"]
            return " ".join(
                canvas.itemcget(item, "text")
                for item in canvas.find_withtag("preview-content")
                if canvas.type(item) == "text"
            )

        for texture_id in ("gallery-0001", "gallery-0003"):
            self._scroll_gallery_to_id(texture_id)
            self._pump_until(lambda: "Preview unavailable" in preview_text(texture_id))

    def test_gallery_shows_filenames_and_local_version_workflows_in_both_themes(self):
        texture_id = self._import_gallery_records(1)[0]
        target = self.window.sqlite_catalog.get_texture(texture_id)
        version_paths = (
            ("organized dumps", "original.png", "dump"),
            ("replacements/active", "active.png", "replacement"),
            ("replacements/backups", "backup.png", "replacement"),
            ("replacements/work in progress", "wip.png", "replacement"),
        )
        versions = []
        for folder, filename, source_kind in version_paths:
            path = Path(self.temporary.name) / folder / filename
            write_test_png(path)
            version = {
                **target,
                "path": str(path),
                "file_name": target["file_name"],
                "source_kind": source_kind,
                "file_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            versions.append((texture_id, version))
        self.window.sqlite_catalog.attach_file_versions(versions)
        self.window.refresh()
        self._pump_until(
            lambda: self.window._sqlite_query_task is None
            and self.window._sqlite_query_pending is None
        )
        self.window._toggle_gallery_view()
        self._pump_until(
            lambda: texture_id in self.window._gallery_entries.get("main", {})
            and ("main", texture_id) in self.window._gallery_cards
        )

        for dark, size, expected_background in (
            (False, 128, "#f5f7fb"),
            (True, 320, "#202733"),
        ):
            with self.subTest(theme="dark" if dark else "light", size=size):
                self.window.dark_mode.set(dark)
                self.window._apply_theme()
                self.window.thumbnail_size = size
                row = self.window._gallery_entries["main"][texture_id]
                self.window._render_gallery(
                    "main", self.window.main_gallery_contents, [row],
                )
                self.root.update()
                card = self.window._gallery_cards[("main", texture_id)]
                self.assertEqual(int(card["canvas"]["width"]), size + 24)
                self.assertEqual(card["canvas"].cget("background"), expected_background)
                self.assertTrue(card["file_label"].winfo_ismapped())
                self.assertEqual(card["file_label"].cget("text"), target["file_name"])
                workflow = card["workflow"].cget("text")
                for expected in (
                    "Original dump · organized · suggested",
                    "Replacement · active · suggested",
                    "Replacement · backup · suggested",
                    "Replacement · work in progress · suggested",
                ):
                    self.assertIn(expected, workflow)
                self.assertIn(target["file_name"], card["file_label"].cget("text"))

    def test_entity_gallery_shows_bounded_local_version_evidence(self):
        texture_id = self._import_gallery_records(1, png_ids={0})[0]
        database = self.window.sqlite_catalog
        target = database.get_texture(texture_id)
        path = Path(self.temporary.name) / "replacements" / "backups" / "backup.png"
        write_test_png(path)
        database.attach_file_versions([(texture_id, {
            **target,
            "path": str(path),
            "source_kind": "replacement",
            "file_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        })])
        entity_id = database.create_entity("Test building", "Building")
        database.associate_texture(texture_id, entity_id, role="Exterior wall")
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(entity_id)
        if not self.window._gallery_entity_view:
            self.window._encyclopedia_toggle_gallery()
        self._pump_until(lambda: ("entity", texture_id) in self.window._gallery_cards)
        card = self.window._gallery_cards[("entity", texture_id)]
        self.assertIn("Replacement · backup · suggested", card["workflow"].cget("text"))
        self.assertEqual(card["name"].cget("text"), app._texture_display_title(target))
        self.assertTrue(card["source"].cget("text"))

    def test_entity_collection_gallery_keeps_shared_uses_and_context_filters(self):
        records = self._import_gallery_records(2, png_ids={0, 1})
        database = self.window.sqlite_catalog
        parent = database.create_entity("Test building", "Building")
        room = database.create_entity("Interior room", "Location")
        database.add_entity_relationship(room, parent, "part of")
        database.associate_texture(records[0], parent, role="Exterior wall", usage_context="Exterior")
        database.associate_texture(records[0], room, role="Panel", usage_context="Interior")
        database.associate_texture(records[1], room, role="Door", usage_context="Interior")
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(parent)
        self.window._encyclopedia_nested.set(True)
        self.window._encyclopedia_toggle_gallery()
        self.assertEqual(set(self.window._gallery_entries["entity"]), set(records))
        self.assertIn("Panel", self.window._gallery_cards[("entity", records[0])]["role"].cget("text"))
        self.window._encyclopedia_context.set("Interior")
        self.window._encyclopedia_load_collection(reset=True)
        self.assertEqual(set(self.window._gallery_entries["entity"]), set(records))
        self.assertTrue(all(
            "Interior" in row["usage_contexts"]
            for row in self.window._gallery_entries["entity"].values()
        ))
        self.assertTrue(any(
            not row["direct_association"]
            for row in self.window._gallery_entries["entity"].values()
        ))
        self.window._encyclopedia_collection_page(1)
        self.assertLessEqual(len(self.window._gallery_entries["entity"]), MAX_GALLERY_ITEMS)

    def test_collection_pages_and_view_switch_preserve_selected_texture(self):
        records = self._import_gallery_records(53, png_ids={30})
        database = self.window.sqlite_catalog
        character = database.create_entity("Hero", "Character")
        for index, texture_id in enumerate(records):
            database.associate_texture(
                texture_id, character, role="Wall" if index == 0 else "Body",
            )
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(character)
        self.root.update()

        table = self.window._encyclopedia_collection
        texture_id = table.get_children()[30]
        table.selection_set(texture_id)
        self.window._encyclopedia_texture_selected()
        self.window._encyclopedia_toggle_gallery()
        self.root.update()
        self.assertEqual(self.window._encyclopedia_collection_offset, 24)
        self.assertEqual(table.selection(), (texture_id,))
        self.assertEqual(self.window._encyclopedia_evidence_texture_id, texture_id)
        with patch.object(self.window, "open_quick_documentation") as document:
            self.window._encyclopedia_document_selected_texture()
        document.assert_called_once_with(texture_ids=[texture_id])

        with patch.object(self.window, "_confirm_detail_draft", return_value=False):
            self.window._encyclopedia_toggle_gallery()
        self.assertTrue(self.window._gallery_entity_view)
        self.assertEqual(table.selection(), (texture_id,))

        self.window._encyclopedia_collection_next.invoke()
        self.assertEqual(self.window._encyclopedia_collection_offset, 48)
        self.assertEqual(str(self.window._encyclopedia_collection_next["state"]), "disabled")
        self.window._encyclopedia_collection_page(1)
        self.assertEqual(self.window._encyclopedia_collection_offset, 48)
        self.assertEqual(self.window._encyclopedia_collection_status.get(), "49–53 of 53 textures")
        self.window._encyclopedia_role_filter.set("Wall")
        self.window._encyclopedia_load_collection()
        self.assertEqual(self.window._encyclopedia_collection_offset, 0)
        self.assertEqual(self.window._encyclopedia_collection_status.get(), "1–1 of 1 textures")
        self.assertEqual(str(self.window._encyclopedia_collection_next["state"]), "disabled")
        self.window._encyclopedia_role_filter.set("All roles")
        self.window._encyclopedia_load_collection()
        self.window._encyclopedia_collection_page(1)
        self.window._encyclopedia_collection_page(1)
        self.window._encyclopedia_toggle_gallery()
        self.assertEqual(self.window._encyclopedia_collection_offset, 0)
        self.assertEqual(str(self.window._encyclopedia_collection_next["state"]), "normal")

    def test_focus_collection_keeps_connected_workflow_available(self):
        records = self._import_gallery_records(2, png_ids={0, 1})
        write_test_png(Path(self.temporary.name) / f"{records[0]}.png", alpha=False)
        database = self.window.sqlite_catalog
        character = database.create_entity("Hero", "Character")
        building = database.create_entity("Mill", "Building")
        room = database.create_entity("Mill room", "Location")
        release_id = database.get_texture(records[1])["game_id"]
        family = database.create_entity(
            "Hero body LOD", "LOD family",
            metadata={"lod_release_game_id": release_id},
        )
        database.add_entity_relationship(room, building, "part of")
        database.associate_texture(records[0], room, role="Wall")
        database.associate_texture(records[1], character, role="Body")
        database.associate_texture(records[1], family, role="Body")
        self.window.open_game_encyclopedia(release_id)
        if self.window._workspace_inspector_visible:
            self.window._toggle_workspace_inspector()
        self.window._encyclopedia_open_entity(building)
        self.window._encyclopedia_nested.set(True)
        self.window._encyclopedia_load_collection(reset=True)
        self.window._encyclopedia_toggle_gallery()
        for width, height in ((900, 650), (1280, 800)):
            self.root.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                with self.subTest(width=width, dark=dark):
                    self.window.dark_mode.set(dark)
                    self.window._apply_theme()
                    self.root.update()
                    before = self.window._encyclopedia_gallery_canvas.winfo_height()
                    self.window._encyclopedia_focus_button.invoke()
                    self.root.update()
                    if width == 900:
                        if os.environ.get("PS2TDB_ACCEPTANCE_SCREENSHOTS"):
                            print(
                                f"900x650 {'dark' if dark else 'light'} gallery viewport: "
                                f"{before}px → "
                                f"{self.window._encyclopedia_gallery_canvas.winfo_height()}px",
                                flush=True,
                            )
                        self._acceptance_screenshot(
                            f"focused-collection-{'dark' if dark else 'light'}",
                        )
                    self.assertGreater(
                        self.window._encyclopedia_gallery_canvas.winfo_height(), before + 50,
                    )
                    self.assertFalse(self.window._encyclopedia_searchbar.winfo_ismapped())
                    self.assertTrue(self.window._encyclopedia_navigation_toggle.winfo_viewable())
                    self.assertIn(records[0], self.window._gallery_entries["entity"])
                    self.window._encyclopedia_focus_button.invoke()
                    self.root.update()
                    self.assertTrue(self.window._encyclopedia_searchbar.winfo_ismapped())
                    self.assertTrue(self.window._encyclopedia_breadcrumb_container.winfo_ismapped())
        self.window._encyclopedia_open_entity(room)
        self.window._encyclopedia_go_back()
        self.assertEqual(self.window._encyclopedia_entity_id, building)
        self.window._encyclopedia_open_entity(character)
        self.window._encyclopedia_open_entity(family)
        self.assertIn(records[1], self.window._gallery_entries["entity"])
        self.window._gallery_card_click("entity", records[1], SimpleNamespace(state=0))
        with patch.object(self.window, "open_quick_documentation") as document:
            self.window._encyclopedia_document_selected_texture()
        document.assert_called_once_with(texture_ids=[records[1]])
        self.window._encyclopedia_focus_button.invoke()
        self.window._show_texture_workspace()
        self.window.open_game_encyclopedia(release_id)
        self.root.update()
        self.assertFalse(self.window._encyclopedia_collection_focused)
        self.assertTrue(self.window._encyclopedia_searchbar.winfo_ismapped())
        self.assertTrue(self.window._encyclopedia_breadcrumb_container.winfo_ismapped())
        self.window._encyclopedia_open_entity(building)
        self.root.update()
        self.assertTrue(self.window._encyclopedia_breadcrumbs.winfo_children())
        self.assertEqual(self.window._game_browse_release_id, release_id)

    def test_connected_entity_navigation_pages_and_restores_history(self):
        database = self.window.sqlite_catalog
        child = database.create_entity("Boiler room", "Location")
        parents = [
            database.create_entity(f"Building {index:02}", "Building")
            for index in range(51)
        ]
        for parent in parents:
            database.add_entity_relationship(child, parent, "part of")
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(child)
        self.root.update()

        self.assertEqual(str(self.window._encyclopedia_parent_previous["state"]), "disabled")
        self.assertEqual(str(self.window._encyclopedia_parent_next["state"]), "normal")
        self.assertEqual(str(self.window._encyclopedia_related_next["state"]), "normal")
        self.window._encyclopedia_parent_next.invoke()
        self.assertIn("51–51 of 51", self.window._encyclopedia_parent_status.get())
        self.assertEqual(str(self.window._encyclopedia_parent_next["state"]), "disabled")
        self.window._encyclopedia_related_next.invoke()
        self.assertEqual(self.window._encyclopedia_related_status.get(), "51–51 of 51")
        self.assertEqual(str(self.window._encyclopedia_related_next["state"]), "disabled")
        parent_label = self.window._encyclopedia_parent_picker["values"][0]
        parent_id = self.window._encyclopedia_parent_picker_ids[parent_label]
        self.window._encyclopedia_parent_picker.set(parent_label)
        self.window._encyclopedia_open_selected_parent()
        self.assertEqual(self.window._encyclopedia_entity_id, parent_id)
        self.window._encyclopedia_go_back()
        self.assertEqual(self.window._encyclopedia_entity_id, child)
        self.window._encyclopedia_go_forward()
        self.assertEqual(self.window._encyclopedia_entity_id, parent_id)

    def test_connected_entity_layout_in_both_themes(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="layout-room-texture", related=[])])
        parent = database.create_entity("Old Mill and Waterworks", "Building")
        child = database.create_entity("Boiler Room and Maintenance", "Location")
        database.add_entity_relationship(child, parent, "part of")
        database.associate_texture("layout-room-texture", child, role="Wall")
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(parent)
        self.window._encyclopedia_open_entity(child)
        self.window._encyclopedia_navigation_toggle.invoke()
        for width, height in ((860, 700), (1280, 800), (1600, 1000)):
            self.root.geometry(f"{width}x{height}+0+0")
            self.root.update()
            if width == 860:
                self.assertTrue(self.window._encyclopedia_results_toggle_button.winfo_viewable())
                self.window._encyclopedia_results_toggle_button.invoke()
                self.window._encyclopedia_inspector_toggle_button.invoke()
            elif not self.window._encyclopedia_results_visible:
                self.window._encyclopedia_inspector_toggle_button.invoke()
                self.window._encyclopedia_results_toggle_button.invoke()
            for dark in (False, True):
                with self.subTest(width=width, dark=dark):
                    self.window.dark_mode.set(dark)
                    self.window._apply_theme()
                    self.root.update()
                    self.assertTrue(self.window._encyclopedia_parent_picker.winfo_viewable())
                    self.assertTrue(self.window._encyclopedia_related_list.winfo_viewable())
                    self.assertGreater(self.window._encyclopedia_parent_picker.winfo_width(), 100)
                    for button in (
                        self.window._encyclopedia_parent_next,
                        self.window._encyclopedia_related_next,
                    ):
                        self.assertLessEqual(
                            button.winfo_rootx() + button.winfo_width(),
                            button.master.winfo_rootx() + button.master.winfo_width(),
                        )
                    if width == 1280:
                        canvas = self.window._encyclopedia_breadcrumb_canvas
                        canvas.pack_configure(fill="none", anchor="w")
                        canvas.configure(width=240)
                        self.root.update()
                        self.assertGreater(
                            canvas.bbox("all")[2], canvas.winfo_width(),
                        )
                        self.assertLess(canvas.xview()[1], 1)
                        canvas.xview_moveto(1)
                        self.assertGreater(canvas.xview()[0], 0)
                        canvas.xview_moveto(0)
                        canvas.pack_configure(fill="x")
                        self.root.update()
                    self._acceptance_screenshot(
                        f"entity-{width}-{'dark' if dark else 'light'}",
                    )

    def test_integrated_entity_navigation_and_edit_panel(self):
        database = self.window.sqlite_catalog
        parent = database.create_entity("Building", "Building")
        child = database.create_entity("Room", "Location")
        database.add_entity_relationship(child, parent, "part of")
        self.window.open_encyclopedia()
        self.root.update()
        self.assertIs(self.window._encyclopedia_window.master, self.root)
        self.assertTrue(self.window._encyclopedia_window.winfo_ismapped())
        self.assertFalse(self.window._encyclopedia_fields.winfo_ismapped())
        self.window._encyclopedia_search_var.set("Building")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_open_entity(parent)
        self.window._encyclopedia_open_entity(child)
        self.assertEqual(self.window._encyclopedia_navigation, [parent])
        history_buttons = [
            widget for widget in self.window._encyclopedia_breadcrumbs.winfo_children()
            if isinstance(widget, app.ttk.Button)
        ]
        self.assertEqual(history_buttons[0].cget("text"), "Building")
        history_buttons[0].invoke()
        self.assertEqual(self.window._encyclopedia_entity_id, parent)
        self.window._encyclopedia_open_entity(child)
        self.window._encyclopedia_go_back()
        self.assertEqual(self.window._encyclopedia_entity_id, parent)
        self.assertEqual(self.window._encyclopedia_search_var.get(), "Building")
        self.window._toggle_encyclopedia_results()
        self.assertNotIn(
            str(self.window._encyclopedia_listing_frame),
            self.window._encyclopedia_panes.panes(),
        )
        self.assertFalse(self.window._workspace_preferences["entity_results_visible"])
        self.window._toggle_encyclopedia_results()
        self.assertIn(
            str(self.window._encyclopedia_listing_frame),
            self.window._encyclopedia_panes.panes(),
        )
        self.window._encyclopedia_toggle_edit()
        self.root.update()
        self.assertTrue(self.window._encyclopedia_fields.winfo_ismapped())
        self.window._encyclopedia_toggle_edit()
        self.window._show_texture_workspace()
        self.root.update()
        self.assertTrue(self.window.table.winfo_ismapped())
        self.window.open_encyclopedia()
        self.root.geometry("900x600")
        self.root.update()
        self.assertTrue(self.window._encyclopedia_window.winfo_ismapped())
        self.assertEqual(self.window._encyclopedia_entity_id, parent)

    def test_texture_advanced_identifiers_can_be_expanded_and_collapsed(self):
        self.root.update()
        self.assertFalse(self.window._advanced_details_frame.winfo_ismapped())
        self.window.detail_tabs.select(self.window.detail_advanced_tab)
        self.root.update()
        self.window._toggle_advanced_details()
        self.root.update()
        self.assertTrue(self.window._advanced_details_frame.winfo_ismapped())
        self.assertIn("Hide", self.window._advanced_details_button.cget("text"))
        self.window._toggle_advanced_details()
        self.root.update()
        self.assertFalse(self.window._advanced_details_frame.winfo_ismapped())

    def test_gallery_decodes_local_formats_and_dds_compression(self):
        formats = [
            ("png", "PNG", {}), ("gif", "GIF", {}), ("jpg", "JPEG", {}),
            ("bmp", "BMP", {}), ("tga", "TGA", {}), ("webp", "WEBP", {}),
            ("dds", "DDS", {"pixel_format": "DXT1"}),
            ("dds", "DDS", {"pixel_format": "DXT3"}),
            ("dds", "DDS", {"pixel_format": "DXT5"}),
        ]
        records = []
        original_bytes = {}
        for index, (suffix, image_format, options) in enumerate(formats):
            path = Path(self.temporary.name) / f"preview-{index}.{suffix}"
            if image_format == "DDS":
                write_test_dds(
                    path, width=16, height=8,
                    pixel_format=options["pixel_format"],
                )
            else:
                mode = "RGB" if image_format == "JPEG" else "RGBA"
                color = (230, 40, 20) if mode == "RGB" else (230, 40, 20, 0)
                with Image.new(mode, (16, 8), color) as image:
                    image.save(path, format=image_format, **options)
            original_bytes[path] = path.read_bytes()
            records.append(self.record(
                id=f"preview-{index}", path=str(path), file_name=path.name,
                pcsx2_identifier=f"preview-{index}", related=[],
            ))
        self.window.sqlite_catalog.import_records(records)
        self.window.refresh()
        self.window._toggle_gallery_view()
        for index in range(len(formats)):
            self._scroll_gallery_to_id(f"preview-{index}")
            self._pump_until(
                lambda: self.window._gallery_cards[("main", f"preview-{index}")]["image"] is not None
            )
            card = self.window._gallery_cards[("main", f"preview-{index}")]
            self.assertIsNotNone(card["image"], (formats[index], card["status"].cget("text")))
            self.assertEqual((card["image"].width(), card["image"].height()), (16, 8))
            if index in (7, 8):
                self.assertTrue(card["image"].transparency_get(0, 0))
        self.assertEqual(original_bytes, {path: path.read_bytes() for path in original_bytes})

    def test_gallery_decodes_in_worker_and_rejects_excessive_dimensions(self):
        valid = Path(self.temporary.name) / "valid.png"
        oversized = Path(self.temporary.name) / "oversized.png"
        unsupported = Path(self.temporary.name) / "unsupported.dds"
        write_test_png(valid)
        write_test_dds(unsupported, width=4, height=4, pixel_format="DXT1")
        unsupported_data = bytearray(unsupported.read_bytes())
        unsupported_data[84:88] = b"ZZZZ"
        unsupported.write_bytes(unsupported_data)
        data = bytearray(valid.read_bytes())
        data[16:24] = struct.pack(">II", app.MAX_THUMBNAIL_PIXELS + 1, 1)
        data[29:33] = struct.pack(">I", zlib.crc32(data[12:29]) & 0xFFFFFFFF)
        oversized.write_bytes(data)
        self.window.sqlite_catalog.import_records([
            self.record(id="valid", path=str(valid), file_name=valid.name,
                        pcsx2_identifier="valid", related=[]),
            self.record(id="oversized", path=str(oversized), file_name=oversized.name,
                        pcsx2_identifier="oversized", related=[]),
            self.record(id="unsupported", path=str(unsupported), file_name=unsupported.name,
                        pcsx2_identifier="unsupported", related=[]),
        ])
        self.window.refresh()
        calls = []
        original_open = app.Image.open

        def capture_thread(*args, **kwargs):
            calls.append(threading.current_thread().name)
            return original_open(*args, **kwargs)

        with patch("app.Image.open", side_effect=capture_thread):
            self.window._toggle_gallery_view()
            self._scroll_gallery_to_id("valid")
            self._pump_until(lambda: self.window._gallery_cards[("main", "valid")]["image"] is not None)
            for texture_id, expected in (
                ("oversized", "dimensions"),
                ("unsupported", "Preview unavailable"),
            ):
                self._scroll_gallery_to_id(texture_id)
                def preview_text():
                    canvas = self.window._gallery_cards[("main", texture_id)]["canvas"]
                    return " ".join(
                        canvas.itemcget(item, "text")
                        for item in canvas.find_withtag("preview-content")
                        if canvas.type(item) == "text"
                    )
                self._pump_until(lambda: expected in preview_text())
            self.assertTrue(calls)
            self.assertTrue(all(name.startswith("texture-thumbnail-") for name in calls))
        self.assertTrue(all(thread.is_alive() for thread in self.window._thumbnail_threads))

    def test_gallery_filter_changes_cancel_obsolete_thumbnail_requests(self):
        texture_ids = self._import_gallery_records(6, png_ids=set(range(6)))
        original_metadata = app.image_metadata

        def delayed_metadata(path):
            time.sleep(0.08)
            return original_metadata(path)

        with patch("app.image_metadata", side_effect=delayed_metadata):
            self.window._toggle_gallery_view()
            first_generation = self.window._thumbnail_generations["main"]
            self.window.search_var.set("Readable texture 5")
            self.assertGreater(self.window._thumbnail_generations["main"], first_generation)
            self._pump_until(
                lambda: self.window._gallery_visible_ids == [texture_ids[5]]
            )
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and self.window._thumbnail_pending["main"]:
                self.root.update()
                time.sleep(0.01)
            self.root.update()
        self.assertEqual(self.window._gallery_visible_ids, [texture_ids[5]])
        self.assertEqual(set(self.window._gallery_entries["main"]), {texture_ids[5]})
        self.assertLessEqual(
            self.window._thumbnail_tasks.qsize(),
            MAX_VISIBLE_GALLERY_THUMBNAILS * 3,
        )
        self.assertLessEqual(self.window._thumbnail_results.qsize(), THUMBNAIL_RESULT_QUEUE_SIZE)

    def test_large_catalog_gallery_renders_one_bounded_sqlite_page(self):
        self._import_gallery_records(1200)
        query_calls = []
        original_query_page = app.SQLiteCatalog.query_page

        def query_page(reader, **options):
            query_calls.append(options)
            return original_query_page(reader, **options)

        with patch.object(app.SQLiteCatalog, "query_page", query_page):
            self.window._toggle_gallery_view()
            self._pump_until(
                lambda: self.window._sqlite_query_task is None
                and self.window._sqlite_query_pending is None
            )
        self.assertEqual(query_calls[-1]["limit"], self.window.page_size)
        self.assertEqual(len(self.window._gallery_visible_ids), self.window.page_size)
        self.assertEqual(len(self.window._gallery_entries["main"]), self.window.page_size)
        self.assertLess(len(self.window.main_gallery_contents.winfo_children()), 50)

    def test_large_gallery_virtualizes_and_preserves_selection(self):
        self._import_gallery_records(1050, png_ids={0, 249, 499})
        self.window._toggle_gallery_view()
        for page_size in (250, 500):
            with self.subTest(page_size=page_size):
                self.window.page_size_picker.set(str(page_size))
                self.window.change_page_size()
                self._pump_until(
                    lambda: self.window._sqlite_query_task is None
                    and self.window._sqlite_query_pending is None
                    and len(self.window._gallery_visible_ids) == page_size
                )
                ids = self.window._gallery_visible_ids
                first, last = ids[0], ids[-1]
                self.window._gallery_card_click("main", first, SimpleNamespace(state=0))
                self.window.main_gallery_canvas.yview_moveto(1)
                self._pump_until(lambda: ("main", last) in self.window._gallery_cards)
                self.assertNotIn(("main", first), self.window._gallery_cards)
                self.assertLess(len(self.window._gallery_cards), 50)
                self.assertLess(len(self.window.main_gallery_contents.winfo_children()), 50)
                self.assertLess(
                    sum(1 + len(card["frame"].winfo_children())
                        for (context, _), card in self.window._gallery_cards.items()
                        if context == "main"),
                    350,
                )
                self.window._gallery_card_click("main", last, SimpleNamespace(state=4))
                self.assertEqual(self.window._gallery_selection, {first, last})
                self.window._gallery_card_click("main", first, SimpleNamespace(state=1))
                self.assertEqual(self.window._gallery_selection, set(ids))
                self.window._gallery_card_click("main", last, SimpleNamespace(state=0))
                self.window._gallery_card_click("main", first, SimpleNamespace(state=4))
                self.window.main_gallery_canvas.yview_moveto(0)
                self._pump_until(lambda: ("main", first) in self.window._gallery_cards)
                self.assertEqual(self.window._gallery_selection, {first, last})
                self.assertEqual(
                    int(self.window._gallery_cards[("main", first)]["frame"].cget("highlightthickness")),
                    2,
                )
                self.window._gallery_last_selected_id = last
                self.window._gallery_move_selection(SimpleNamespace(keysym="Left"))
                self._pump_until(lambda: ("main", ids[-2]) in self.window._gallery_cards)
                self.assertEqual(self.window._gallery_selection, {ids[-2]})
                self.window.next_page()
                self._pump_until(
                    lambda: self.window.current_page == 2
                    and self.window._sqlite_query_task is None
                    and self.window._sqlite_query_pending is None
                )
                self.assertLess(self.window.main_gallery_canvas.yview()[0], 0.01)
                self.window.previous_page()
                self._pump_until(
                    lambda: self.window.current_page == 1
                    and self.window._sqlite_query_task is None
                    and self.window._sqlite_query_pending is None
                )
                self.assertIn(ids[-2], self.window._gallery_selection)
                self.root.geometry("1100x700")
                self.root.update()
                self.assertLess(len(self.window.main_gallery_contents.winfo_children()), 50)

    def test_scan_post_commit_failure_with_late_cancel_reports_error(self):
        database = self.window.sqlite_catalog
        spool = tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
        spool.write(json.dumps(self.record(id="committed-scan", related=[])) + "\n")
        spool.seek(0)
        review = str(Path(self.temporary.name) / "scan-review.sqlite")
        integrate = app.SQLiteCatalog.integrate_scanned_records

        def fail_after_commit(catalog, *args, **kwargs):
            integrate(catalog, *args, **kwargs)
            self.window._scan_cancel_event.set()
            raise OSError("post-commit cleanup failed")

        self.window._scan_phase = "integrating"
        self.window._scan_active = True
        with patch.object(app.SQLiteCatalog, "integrate_scanned_records", fail_after_commit):
            self.window._scan_integration_worker(spool, 0, database.filename, review)
        with patch.object(app.messagebox, "showerror") as showerror:
            self.window._poll_scan_result()
        self.assertIsNotNone(database.get_texture("committed-scan"))
        self.assertIn("post-commit cleanup failed", self.window.status.get())
        self.assertNotIn("rolled back", self.window.status.get())
        showerror.assert_called_once()

    def test_universal_search_navigates_to_exact_game_release_and_entity(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(
                id="spyro-ntsc", game="Spyro Example", game_serial="SLUS-12345",
                executable_crc="11111111", region="NTSC-U", revision="1.00",
                file_name="spyro-ntsc.png", pcsx2_identifier="spyro-ntsc-target",
                related=[],
            ),
            self.record(
                id="spyro-pal", game="Spyro Example", game_serial="SLUS-12345",
                executable_crc="22222222", region="PAL", revision="1.01",
                file_name="spyro-pal.png", pcsx2_identifier="spyro-pal-target",
                related=[],
            ),
        ])
        character = database.create_entity(
            "Spyro", "Character", aliases=("Purple Dragon",),
            game_identity=("serial", "SLUS-12345"),
        )
        database.associate_texture(
            "spyro-ntsc", character, role="Roof", usage_context="Exterior",
        )
        self.window.universal_search_var.set("Purple Dragon")
        self.window.run_universal_search()
        self.root.update()
        entity_iid = f"Entities:{character}"
        self.assertIn(entity_iid, self.window._universal_results.get_children())
        self.window._universal_results.selection_set(entity_iid)
        self.window.open_universal_result()
        self.assertEqual(self.window._encyclopedia_entity_id, character)
        self.assertEqual(
            set(self.window._encyclopedia_collection.get_children()), {"spyro-ntsc"}
        )

        self.window.open_game_library()
        self.root.update()
        game_iid = next(
            iid for iid, result in self.window._universal_result_rows.items()
            if result["type"] == "Games" and result["record"]["region"] == "PAL"
        )
        self.window._universal_results.selection_set(game_iid)
        self.window.open_universal_result()
        self.assertIn("PAL", self.window._game_browse_release.get())
        self.assertEqual(self.window._game_browse_title.get(), "Spyro Example")
        self.window.open_game_texture_collection(
            self.window._universal_result_rows[game_iid]["record"]["id"]
        )
        self._pump_until(lambda: self.window.table.exists("spyro-pal"))
        self.assertIn("PAL", self.window.release_filter.get())
        self.assertEqual(self.window.table.get_children(), ("spyro-pal",))

    def test_collection_selector_searches_and_pages_beyond_500(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="collection-texture", file_name="collection.png", related=[]),
        ])
        connection = database.connection
        entity_type = connection.execute("SELECT id FROM entity_types LIMIT 1").fetchone()[0]
        role = connection.execute("SELECT id FROM texture_roles LIMIT 1").fetchone()[0]
        connection.executemany(
            "INSERT INTO entities(id,entity_type_id,name) VALUES(?,?,?)",
            ((f"entity-{i}", entity_type, f"Object {i:03d}") for i in range(525)),
        )
        connection.executemany(
            """INSERT INTO texture_entity_associations(id,texture_id,entity_id,role_id)
               VALUES(?,?,?,?)""",
            ((f"association-{i}", "collection-texture", f"entity-{i}", role)
             for i in range(525)),
        )
        connection.commit()

        with patch.object(database, "search_collections", wraps=database.search_collections) as search:
            self.window.open_collections()
            self.assertEqual(len(self.window._universal_result_rows), 25)
            self.assertEqual(search.call_args.kwargs, {"limit": 25, "offset": 0})
            self.window._page_universal_search(1)
            self.assertEqual(search.call_args.kwargs, {"limit": 25, "offset": 25})
            self.assertEqual(len(self.window._universal_result_rows), 25)
            self.window._collection_search_var.set("OBJECT 524")
            self.window._search_collections()
            self.assertEqual(self.window._universal_page, 0)
            self.assertEqual(search.call_args.kwargs, {"limit": 25, "offset": 0})
            self.assertIn("1 of 1", self.window._universal_page_status.get())
            iid = next(iter(self.window._universal_result_rows))
            self.window._universal_results.selection_set(iid)
            self.window.open_universal_result()
            self.assertEqual(self.window._virtual_collection_filter, ("entity", "entity-524"))
            self.assertEqual(self.window.table.get_children(), ("collection-texture",))

        self.window.open_collections()
        self.window._collection_search_var.set("no such collection")
        self.window._search_collections()
        self.assertEqual(self.window._universal_results.get_children(), ())
        self.assertIn("0 of 0", self.window._universal_page_status.get())
        self.window.run_universal_search()
        self.assertFalse(self.window._browsing_collections)

    def test_workspace_collections_unclassified_and_community_routes_are_real(self):
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="classified", file_name="classified.png", related=[]),
            self.record(id="unclassified", file_name="unclassified.png",
                        folder="Loose", related=[]),
        ])
        entity = database.create_entity("World object", "Object")
        database.associate_texture("classified", entity, role="Object atlas")
        self.window.open_collections()
        collection_iid = next(
            iid for iid, result in self.window._universal_result_rows.items()
            if result["record"]["collection"]["folder"] == "Loose"
        )
        self.window._universal_results.selection_set(collection_iid)
        self.window.open_universal_result()
        self.assertEqual(self.window.folder_filter.get(), "Loose")
        self.assertEqual(self.window.table.get_children(), ("unclassified",))

        category_id = database.add_category("Buildings")
        database.set_texture_category("classified", category_id)
        self.window.open_collections()
        category_iid = next(
            iid for iid, result in self.window._universal_result_rows.items()
            if result["record"]["collection"]["kind"] == "category"
            and result["record"]["collection"]["value"] == category_id
        )
        self.window._universal_results.selection_set(category_iid)
        self.window.open_universal_result()
        self.assertEqual(self.window._virtual_collection_filter, ("category", category_id))
        self.assertEqual(self.window.table.get_children(), ("classified",))

        self.window.open_unclassified()
        dialog = next(
            widget for widget in self.root.winfo_children()
            if isinstance(widget, app.tk.Toplevel)
            and widget.title() == "Documentation review queue"
        )
        def all_widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from all_widgets(child)

        review_widgets = list(all_widgets(dialog))
        for widget in review_widgets:
            if (isinstance(widget, app.ttk.Checkbutton)
                    and widget.cget("text") != "Entity association"):
                widget.invoke()
        next(widget for widget in review_widgets
             if isinstance(widget, app.ttk.Button)
             and widget.cget("text") == "Review matching textures").invoke()
        self.assertFalse(self.window._unclassified_only)
        self.assertEqual(self.window._review_missing_filters, ("entity",))
        self.assertEqual(self.window.table.get_children(), ("unclassified",))
        self.window.open_community_databases()
        dialogs = [
            widget for widget in self.root.winfo_children()
            if isinstance(widget, app.tk.Toplevel)
        ]
        self.assertTrue(any("Community databases" in dialog.title() for dialog in dialogs))
        for dialog in dialogs:
            dialog.destroy()

    def test_inspector_documentation_saves_and_undoes_classifications(self):
        database = self.window.sqlite_catalog
        self.assertIn("disabled", self.window.save_detail_button.state())
        database.import_records([
            self.record(id="inspector-documentation", related=[]),
        ])
        entity_id = database.create_entity("Spyro", "Character")
        category_id = database.add_category("Character")
        self.window.refresh()
        self._pump_until(lambda: self.window.table.exists("inspector-documentation"))
        self.window.table.selection_set("inspector-documentation")
        self.window.on_select()

        self.assertEqual(self.window.detail_vars["confirmation_status"].get(), "unverified")
        self.assertIn("display_name", self.window.detail_entries)
        category_label = next(
            label for label, identifier in self.window._detail_category_labels.items()
            if identifier == category_id
        )
        entity_label = next(
            label for label, identifier in self.window._detail_entity_labels.items()
            if identifier == entity_id
        )
        self.window.detail_vars["display_name"].set("Spyro body")
        self.window.detail_vars["description"].set("Main character body texture")
        self.window.detail_vars["tags"].set("character, body")
        self.window.detail_vars["folder"].set("Characters/Spyro")
        self.window.detail_vars["category"].set(category_label)
        self.window.detail_vars["entity"].set(entity_label)
        self.window.detail_vars["role"].set("Body")
        self.window.detail_vars["usage_context"].set("Exterior")
        self.window.detail_vars["confirmation_status"].set("confirmed")

        self.assertTrue(self.window.save_details())
        record = database.get_texture("inspector-documentation")
        self.assertEqual(record["metadata"]["display_name"], "Spyro body")
        self.assertEqual(record["description"], "Main character body texture")
        self.assertEqual(record["tags"], ["character", "body"])
        self.assertEqual(record["folder"], "Characters/Spyro")
        self.assertEqual(database.texture_entities("inspector-documentation")[0]["role"], "Body")
        self.assertEqual(
            database.texture_entities("inspector-documentation")[0]["usage_context"],
            "Exterior",
        )
        self.assertEqual(
            database.connection.execute(
                "SELECT confirmation_status FROM texture_categories WHERE texture_id=?",
                ("inspector-documentation",),
            ).fetchone()["confirmation_status"],
            "confirmed",
        )

        associations = self.window.detail_associations.get_children()
        self.window.detail_associations.selection_set(*associations)
        self.root.update()
        self.window.remove_detail_associations_button.invoke()
        self.assertEqual(database.texture_entities("inspector-documentation"), [])
        self.assertEqual(
            database.connection.execute(
                "SELECT COUNT(*) FROM texture_categories WHERE texture_id=?",
                ("inspector-documentation",),
            ).fetchone()[0],
            0,
        )
        self.window.undo_catalog_change()
        self.assertEqual(
            database.texture_entities("inspector-documentation")[0]["role"], "Body",
        )

        self.window.undo_catalog_change()
        self.assertNotIn(
            "display_name", database.get_texture("inspector-documentation")["metadata"],
        )
        self.assertEqual(database.get_texture("inspector-documentation")["description"], "Original description")
        self.assertEqual(database.texture_entities("inspector-documentation"), [])
        self.assertEqual(
            database.connection.execute(
                "SELECT COUNT(*) FROM texture_categories WHERE texture_id=?",
                ("inspector-documentation",),
            ).fetchone()[0],
            0,
        )
        self.window.redo_catalog_change()
        self.assertEqual(
            database.get_texture("inspector-documentation")["metadata"]["display_name"],
            "Spyro body",
        )

    def test_inspector_preserves_distinct_classification_statuses(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="status-texture", related=[])])
        category = database.add_category("Status category")
        entity = database.create_entity("Status entity", "Object")
        database.set_texture_category(
            "status-texture", category, confirmation_status="confirmed",
        )
        database.associate_texture(
            "status-texture", entity, role="Body",
            confirmation_status="suggested",
        )
        self.window.refresh()
        self._pump_until(lambda: self.window.table.exists("status-texture"))
        self.window.table.selection_set("status-texture")
        self.window.on_select()
        self.window.detail_vars["description"].set("Updated description")
        self.assertTrue(self.window.save_details())
        self.assertEqual(
            database.connection.execute(
                "SELECT confirmation_status FROM texture_categories WHERE texture_id=?",
                ("status-texture",),
            ).fetchone()[0],
            "confirmed",
        )
        self.assertEqual(
            database.texture_entities("status-texture")[0]["confirmation_status"],
            "suggested",
        )
        self.assertNotIn(
            "display_name", database.get_texture("status-texture")["metadata"],
        )

    def test_batch_documentation_does_not_inherit_confirmation(self):
        database = self.window.sqlite_catalog
        database.import_records([self.record(id="confirmed-texture", related=[])])
        category = database.add_category("Previously reviewed")
        database.set_texture_category(
            "confirmed-texture", category, confirmation_status="confirmed",
        )
        self.window.refresh()
        self._pump_until(lambda: self.window.table.exists("confirmed-texture"))
        self.window.table.selection_set("confirmed-texture")
        self.window.on_select()
        self.window.open_quick_documentation()
        dialog = next(
            child for child in self.root.winfo_children()
            if isinstance(child, app.tk.Toplevel)
            and child.title() == "Quick documentation"
        )
        status = next(
            widget for widget in dialog.winfo_children()[0].winfo_children()
            if isinstance(widget, app.ttk.Combobox)
            and widget.grid_info().get("row") == 12
        )
        self.assertEqual(status.get(), "unverified")
        self._acceptance_screenshot("quick-documentation")
        dialog.destroy()

    def test_quick_documentation_dialog_applies_shared_and_individual_fields(self):
        first_path = Path(self.temporary.name) / "textures" / "a.png"
        second_path = Path(self.temporary.name) / "textures" / "b.png"
        first_path.parent.mkdir(parents=True)
        write_test_png(first_path)
        write_test_png(second_path)
        original_files = (first_path.read_bytes(), second_path.read_bytes())
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(id="gui-texture-a", path=str(first_path), related=[]),
            self.record(
                id="gui-texture-b", path=str(second_path), file_name="b.png",
                pcsx2_identifier="replacement-b", related=[],
            ),
        ])
        self.window._selected_texture_ids = {"gui-texture-a", "gui-texture-b"}
        self.window.refresh()
        self.window.open_quick_documentation()
        dialog = next(
            widget for widget in self.root.winfo_children()
            if isinstance(widget, app.tk.Toplevel)
            and widget.title() == "Quick documentation"
        )
        status_picker = next(
            widget for widget in dialog.winfo_children()[0].winfo_children()
            if isinstance(widget, app.ttk.Combobox)
            and widget.grid_info().get("row") == 12
        )
        self.assertEqual(status_picker.get(), "unverified")

        def all_widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from all_widgets(child)

        widgets = list(all_widgets(dialog))
        category_picker = next(
            widget for widget in widgets
            if isinstance(widget, app.ttk.Combobox)
            and widget.grid_info().get("row") == 7
        )
        usage_picker = next(
            widget for widget in widgets
            if isinstance(widget, app.ttk.Combobox)
            and widget.grid_info().get("row") == 11
        )
        entity_picker = next(
            widget for widget in widgets
            if isinstance(widget, app.ttk.Combobox)
            and widget.grid_info().get("row") == 8
        )
        variant_picker = next(
            widget for widget in widgets
            if isinstance(widget, app.ttk.Combobox)
            and widget.grid_info().get("row") == 9
        )
        buttons = {
            widget.cget("text"): widget for widget in widgets
            if isinstance(widget, app.ttk.Button)
        }
        self.root.update()
        for button in buttons.values():
            self.assertGreaterEqual(
                button.winfo_width(), button.winfo_reqwidth(),
                f"clipped button: {button.cget('text')} at {button.grid_info()}",
            )
        create_buttons = {
            widget.grid_info().get("row"): widget for widget in widgets
            if isinstance(widget, app.ttk.Button)
            and widget.cget("text") == "Create…"
        }
        entity_type_picker = next(
            widget for widget in widgets
            if isinstance(widget, app.ttk.Combobox)
            and widget.grid_info().get("row") == 8
            and widget.grid_info().get("column") == 2
        )
        self.assertEqual(entity_type_picker.get(), "")
        entity_type_picker.set("Building")
        with patch.object(app.simpledialog, "askstring", side_effect=["Buildings", "Farm"]):
            create_buttons[7].invoke()
            create_buttons[8].invoke()
        category_id = database.connection.execute(
            """SELECT id FROM categories
               WHERE name='Buildings' COLLATE NOCASE AND parent_id IS NULL"""
        ).fetchone()["id"]
        entity_id = database.search_entities("Farm", limit=1)[0][0]["id"]
        category_picker.set("Buildings")
        entity_picker.set("Farm · Building")
        usage_picker.set("Exterior")
        buttons["Apply shared classifications"].invoke()
        self.assertEqual(
            {item["entity_id"] for item in database.texture_entities("gui-texture-a")},
            {entity_id},
        )
        self.assertEqual(
            database.connection.execute(
                "SELECT COUNT(*) FROM texture_categories WHERE category_id=?",
                (category_id,),
            ).fetchone()[0],
            2,
        )

        entries = [
            widget for widget in widgets if isinstance(widget, app.ttk.Entry)
        ]
        operations = [
            widget for widget in widgets
            if isinstance(widget, app.ttk.Combobox)
            and widget.grid_info().get("column") == 2
        ]
        entries[0].insert(0, "Farmhouse exterior")
        operations[0].set("Replace")
        variant_picker.set(next(
            value for value in variant_picker.cget("values") if "b.png" in value
        ))
        buttons["Save and next →"].invoke()
        self.assertEqual(
            database.get_texture("gui-texture-a")["metadata"]["display_name"],
            "Farmhouse exterior",
        )
        self.assertEqual(
            database.get_texture("gui-texture-a")["related"][0]["id"],
            "gui-texture-b",
        )
        entries[0].insert(0, "Farm roof")
        operations[0].set("Replace")
        buttons["Save this texture"].invoke()
        self.assertEqual(
            database.get_texture("gui-texture-b")["metadata"]["display_name"],
            "Farm roof",
        )
        self.assertEqual((first_path.read_bytes(), second_path.read_bytes()), original_files)
        for _ in range(3):
            self.window.undo_catalog_change()
        self.assertNotIn("display_name", database.get_texture("gui-texture-a")["metadata"])
        self.assertNotIn("display_name", database.get_texture("gui-texture-b")["metadata"])
        self.assertEqual(
            database.connection.execute(
                "SELECT COUNT(*) FROM texture_categories WHERE category_id=?",
                (category_id,),
            ).fetchone()[0],
            0,
        )
        self.assertEqual(database.get_texture("gui-texture-a")["related"], [])
        for _ in range(3):
            self.window.redo_catalog_change()

        destination = Path(self.temporary.name) / "documented-gui.ps2tdb"
        self.assertTrue(self.window._save_working_database(destination))
        with app.SQLiteCatalog(destination) as reopened:
            self.assertEqual(
                reopened.get_texture("gui-texture-a")["metadata"]["display_name"],
                "Farmhouse exterior",
            )
            self.assertEqual(
                reopened.get_texture("gui-texture-a")["related"][0]["id"],
                "gui-texture-b",
            )
            self.assertEqual(
                reopened.texture_entities("gui-texture-a")[0]["usage_context"],
                "Exterior",
            )

    def test_inspector_and_entity_preview_share_bounded_background_decoder(self):
        path = Path(self.temporary.name) / "shared-preview.dds"
        write_test_dds(path, width=32, height=16, pixel_format="DXT5")
        original_bytes = path.read_bytes()
        database = self.window.sqlite_catalog
        database.import_records([
            self.record(
                id="shared-preview", path=str(path), file_name=path.name,
                pcsx2_identifier="shared-preview-target", related=[],
            ),
        ])
        entity = database.create_entity("Preview entity", "Object")
        database.associate_texture(
            "shared-preview", entity, role="Object atlas", usage_context="Exterior",
        )
        category = database.add_category("Environment")
        database.set_texture_category("shared-preview", category)
        self.window.refresh()
        self.root.update()
        calls = []
        decoder = app._decode_preview_bytes

        def capture_decoder(*args, **kwargs):
            calls.append(threading.current_thread().name)
            return decoder(*args, **kwargs)

        with patch("app._decode_preview_bytes", side_effect=capture_decoder):
            self.window.table.selection_set("shared-preview")
            self.window.on_select()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and self.window._thumbnail_pending["main-detail"]:
                self.root.update()
                time.sleep(0.01)
            self.root.update()
        self.assertTrue(calls)
        self.assertTrue(all(name.startswith("texture-thumbnail-") for name in calls))
        self.assertEqual(
            (self.window._detail_preview_image.width(), self.window._detail_preview_image.height()),
            (32, 16),
        )
        self.assertGreater(
            len(self.window._detail_preview_canvas.find_withtag("checkerboard")), 0
        )
        self.assertIn("Environment", self.window._detail_classification.get())
        self.assertIn("Preview entity", self.window._detail_classification.get())
        self.assertIn("Object atlas", self.window._detail_classification.get())
        self.assertIn("Exterior", self.window._detail_classification.get())
        self.assertEqual(self.window.detail_vars["tags"].get(), "original")
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(entity)
        self.window._encyclopedia_collection.selection_set("shared-preview")
        self.window._encyclopedia_preview_selected()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self.window._thumbnail_pending["entity-detail"]:
            self.root.update()
            time.sleep(0.01)
        self.root.update()
        self.assertEqual(
            (
                self.window._encyclopedia_preview_image.width(),
                self.window._encyclopedia_preview_image.height(),
            ),
            (32, 16),
        )
        self.assertTrue(
            self.window._encyclopedia_preview_image.transparency_get(0, 0)
        )
        self.assertEqual(path.read_bytes(), original_bytes)


if __name__ == "__main__":
    unittest.main()

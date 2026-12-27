import tempfile
import threading
import time
import unittest
import os
import queue
from collections import Counter
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

import app
from app import TextureCatalog
from database import SQLiteCatalog
from scan_staging import ScanStagingStore
from PIL import Image


class StreamingScanTests(unittest.TestCase):
    def test_staged_batch_is_readable_before_scan_worker_finishes(self):
        with tempfile.TemporaryDirectory() as temporary:
            staging_filename = str(Path(temporary) / "scan-staging.sqlite")
            ScanStagingStore(staging_filename, create=True).close()
            batch_ready = threading.Event()
            continue_scan = threading.Event()
            results = queue.Queue()
            progress_live = queue.Queue(maxsize=1)
            records = [
                {
                    "id": f"texture-{index}", "game": "Example Game",
                    "game_serial": "SLUS-12345", "executable_crc": "AB12CD34",
                    "region": "NTSC-U", "revision": "1.00",
                    "pcsx2_identifier": f"texture-{index}",
                    "pcsx2_identifier_explicit": True,
                    "file_name": f"texture-{index}.png", "path": "",
                    "source_kind": "dump", "folder": "Dump",
                    "width": 32, "height": 32, "image_format": "png",
                    "alpha": False,
                }
                for index in range(25)
            ]

            def scan_entries(*_args, **kwargs):
                for index, record in enumerate(records, start=1):
                    kwargs["progress_callback"](index)
                    yield record
                batch_ready.set()
                if not continue_scan.wait(timeout=5):
                    raise TimeoutError("test did not release the scan worker")
                yield {**records[-1], "id": "texture-final", "file_name": "final.png"}

            arguments = {
                "folder": temporary, "game": "Example Game", "use_sqlite": True,
                "cache_filename": None, "force_rescan": True,
                "include_replacements": True, "title_suggestions": {},
                "dumps_only": False, "folder_rules": (),
                "cancel_event": threading.Event(), "shutdown_event": threading.Event(),
                "results": results, "progress": queue.Queue(maxsize=1),
                "staging_filename": staging_filename, "progress_live": progress_live,
            }
            with patch.object(TextureCatalog, "scan_entries", side_effect=scan_entries):
                worker = threading.Thread(
                    target=app.TextureDatabaseApp._scan_folder_worker_run,
                    kwargs=arguments, daemon=True,
                )
                worker.start()
                try:
                    self.assertTrue(batch_ready.wait(timeout=5))
                    rows, total = ScanStagingStore.read_page(
                        staging_filename, limit=50,
                    )
                    self.assertEqual(total, 25)
                    self.assertEqual(rows[0]["record"]["game_serial"], "SLUS-12345")
                    self.assertTrue(worker.is_alive())
                finally:
                    continue_scan.set()
                    worker.join(timeout=5)

            self.assertFalse(worker.is_alive())
            result = results.get_nowait()
            self.assertIsNone(result[2])
            spool = result[0]
            try:
                self.assertEqual(len(spool.readlines()), 26)
            finally:
                spool.close()

    def test_scan_entry_skip_reasons_distinguish_filtering_and_file_failures(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for directory, names in (
                ("replacement", ("replacement.png",)),
                ("dump", ("dump.png", "unreadable.png", "invalid.png")),
                ("misc", ("unknown.png",)),
            ):
                target = root / directory
                target.mkdir()
                for name in names:
                    (target / name).write_bytes(b"synthetic")

            def folder_kind(path, _rules=()):
                return {"replacement": "replacement", "dump": "dump"}.get(
                    Path(path).name, "",
                )

            def scan_entry(path, *_args, **_kwargs):
                if path.name == "unreadable.png":
                    raise OSError("permission denied")
                if path.name == "invalid.png":
                    raise ValueError("malformed image")
                return {"path": str(path), "id": path.name}

            with patch("app.classify_folder", side_effect=folder_kind), patch.object(
                TextureCatalog, "scan_path_entry", side_effect=scan_entry,
            ):
                skipped = [0]
                reasons = Counter()
                records = list(TextureCatalog.scan_entries(
                    root, "Game", skipped=skipped, skipped_reasons=reasons,
                ))
                self.assertEqual(skipped[0], 3)
                self.assertEqual(
                    reasons,
                    {
                        "replacement_excluded": 1,
                        "unreadable": 1,
                        "invalid": 1,
                    },
                )
                self.assertEqual(
                    {Path(record["path"]).name for record in records},
                    {"dump.png", "unknown.png"},
                )

                skipped = [0]
                reasons = Counter()
                list(TextureCatalog.scan_entries(
                    root, "Game", include_replacements=True, dumps_only=True,
                    skipped=skipped, skipped_reasons=reasons,
                ))
                self.assertEqual(skipped[0], 4)
                self.assertEqual(
                    reasons,
                    {"dumps_only": 2, "unreadable": 1, "invalid": 1},
                )

    def test_legacy_scan_counts_duplicate_reason_without_changing_return_tuple(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            Image.new("RGBA", (2, 2), (1, 2, 3, 255)).save(root / "one.png")
            Image.new("RGBA", (2, 2), (1, 2, 3, 255)).save(root / "two.png")
            catalog = TextureCatalog()
            reasons = Counter()
            added, skipped = catalog.scan(
                root, "SLUS-12345", skipped_reasons=reasons,
            )

        self.assertEqual((added, skipped), (1, 1))
        self.assertEqual(reasons, {"duplicate": 1})

    def test_scan_skip_summary_shows_distinct_categories_and_catalog_skips(self):
        summary = app._scan_skip_summary(
            Counter({
                "replacement_excluded": 2,
                "dumps_only": 3,
                "unreadable": 1,
                "invalid": 4,
                "duplicate": 5,
            }),
            integration_skipped=6,
        )
        self.assertEqual(
            summary,
            "replacement folders excluded: 2; excluded by Dumps only: 3; "
            "unreadable files: 1; invalid files: 4; already in catalog: 5; "
            "catalog integration skips: 6",
        )

    def test_single_file_scan_reuses_metadata_and_preserves_target_filename(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "replacements" / "00000000ABCDEF01.png"
            path.parent.mkdir()
            path.write_bytes(b"synthetic texture data")
            record = TextureCatalog.scan_path_entry(
                path, root, "SLUS-12345", source_kind="replacement",
            )
        self.assertEqual(record["file_name"], "00000000ABCDEF01.png")
        self.assertEqual(record["pcsx2_identifier"], "00000000ABCDEF01")
        self.assertEqual(record["game_serial"], "SLUS-12345")
        self.assertEqual(record["source_kind"], "replacement")
        self.assertEqual(
            record["metadata"]["description_origin"],
            "folder_filename_suggestion",
        )
        self.assertFalse(record["scan_identity_conflict"])

    def test_flat_folder_accepts_selected_serial_and_keeps_equal_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "target-a.png").write_bytes(b"identical")
            (root / "target-b.png").write_bytes(b"identical")
            records = list(TextureCatalog.scan_entries(root, "SLUS-12345"))

        self.assertEqual(len(records), 2)
        self.assertEqual({row["game_serial"] for row in records}, {"SLUS-12345"})
        self.assertEqual({row["file_name"] for row in records}, {"target-a.png", "target-b.png"})
        self.assertEqual(len({row["file_sha256"] for row in records}), 1)

    def test_conflicting_serial_is_reported_for_review(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "SLES-54321"
            root.mkdir()
            (root / "target.png").write_bytes(b"texture")
            records = list(TextureCatalog.scan_entries(root, "SLUS-12345"))

        self.assertTrue(records[0]["scan_identity_conflict"])
        self.assertEqual(records[0]["game_serial"], "SLES-54321")

    def test_cancellation_stops_before_reading_any_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "target.png").write_bytes(b"texture")
            cancelled = threading.Event()
            cancelled.set()
            records = list(TextureCatalog.scan_entries(root, "SLUS-12345", cancel_event=cancelled))
        self.assertEqual(records, [])

    def test_unchanged_file_reuses_cached_metadata_and_hashes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "Characters" / "Spyro.png"
            path.parent.mkdir()
            Image.new("RGBA", (8, 8), (255, 0, 0, 128)).save(path)
            with SQLiteCatalog(root / "catalog.sqlite") as catalog:
                original = TextureCatalog.scan_path_entry(path, root, "SLUS-12345")
                catalog.integrate_scanned_records([original])

                with SQLiteCatalog.open_reader(catalog.filename) as reader:
                    cached = reader.scan_cache_entry(path, path.stat())
                    if cached is None:
                        self.skipTest("Filesystem timestamps do not support safe cache reuse.")
                    with patch("app.image_metadata", side_effect=AssertionError("decoded")), \
                            patch("app._file_sha256", side_effect=AssertionError("hashed")):
                        rescanned = TextureCatalog.scan_path_entry(
                            path, root, "SLUS-12345",
                            scan_cache_lookup=reader.scan_cache_entry,
                        )

                    self.assertEqual(rescanned["sha256"], original["sha256"])
                    self.assertEqual(rescanned["width"], original["width"])
                    self.assertEqual(rescanned["height"], original["height"])
                    self.assertEqual(rescanned["file_mtime_ns"], path.stat().st_mtime_ns)
                    persisted = catalog.connection.execute(
                        """SELECT file_mtime_ns,file_ctime_ns,file_inode
                           FROM texture_file_versions"""
                    ).fetchone()
                    self.assertEqual(
                        tuple(persisted),
                        (
                            path.stat().st_mtime_ns, path.stat().st_ctime_ns,
                            path.stat().st_ino,
                        ),
                    )
                    coarse_signature = SimpleNamespace(
                        st_size=path.stat().st_size,
                        st_mtime_ns=path.stat().st_mtime_ns // 1_000_000_000 * 1_000_000_000,
                        st_ctime_ns=path.stat().st_ctime_ns,
                        st_ino=path.stat().st_ino,
                    )
                    self.assertIsNone(reader.scan_cache_entry(path, coarse_signature))

    def test_changed_same_size_file_misses_cache_and_force_bypasses_lookup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "target.png"
            Image.new("RGB", (8, 8), "red").save(path, compress_level=0)
            catalog = SQLiteCatalog(":memory:")
            self.addCleanup(catalog.close)
            original = TextureCatalog.scan_path_entry(path, root, "SLUS-12345")
            catalog.integrate_scanned_records([original])
            old_stat = path.stat()

            Image.new("RGB", (8, 8), "blue").save(path, compress_level=0)
            self.assertEqual(path.stat().st_size, old_stat.st_size)
            os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 3_000_000_000))
            lookup = patch.object(catalog, "scan_cache_entry", wraps=catalog.scan_cache_entry)
            with lookup as cache_lookup:
                changed = TextureCatalog.scan_path_entry(
                    path, root, "SLUS-12345", scan_cache_lookup=cache_lookup,
                )
            self.assertEqual(cache_lookup.call_count, 1)
            self.assertNotEqual(changed["sha256"], original["sha256"])
            integrated = catalog.integrate_scanned_records([changed])
            self.assertEqual(integrated.recognized, 1)
            texture_id = integrated.decisions[0].texture_id
            versions = catalog.file_versions(texture_id)
            self.assertEqual(
                {version["file_sha256"] for version in versions},
                {original["file_sha256"], changed["file_sha256"]},
            )
            self.assertEqual(
                {version["available"] for version in versions},
                {False, True},
            )

            forced_lookup = patch.object(
                catalog, "scan_cache_entry", side_effect=AssertionError("cache used")
            )
            with forced_lookup:
                forced = TextureCatalog.scan_path_entry(
                    path, root, "SLUS-12345",
                    scan_cache_lookup=catalog.scan_cache_entry, force_rescan=True,
                )
            self.assertEqual(forced["sha256"], changed["sha256"])

    def test_real_rescans_preserve_documentation_across_move_delete_and_restore(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            dump = root / "dumps" / "0000000012345678.png"
            replacement_a = root / "replacements-a" / dump.name
            replacement_b = root / "replacements-b" / dump.name
            moved_replacement = root / "renamed-replacements" / dump.name
            for path, color in (
                (dump, "red"),
                (replacement_a, "green"),
                (replacement_b, "blue"),
            ):
                path.parent.mkdir(parents=True)
                Image.new("RGB", (8, 8), color).save(path)

            with SQLiteCatalog(root / "catalog.sqlite") as catalog:
                def scan(path, source_kind):
                    return TextureCatalog.scan_path_entry(
                        path, root, "SLUS-12345", source_kind=source_kind,
                        scan_cache_lookup=catalog.scan_cache_entry,
                    )

                def is_path(version, path):
                    return os.path.normcase(os.path.normpath(version["local_path"])) == (
                        os.path.normcase(os.path.normpath(str(path)))
                    )

                imported = catalog.integrate_scanned_records([scan(dump, "dump")])
                texture_id = imported.decisions[0].texture_id
                category_id = catalog.add_category("Character body")
                entity_id = catalog.create_entity(
                    "Spyro", "Character", game_identity=("serial", "SLUS-12345"),
                )
                catalog.update_texture_fields(
                    texture_id, {"description": "Curated character texture"},
                )
                catalog.set_texture_category(texture_id, category_id)
                catalog.associate_texture(
                    texture_id, entity_id, role="Body",
                    usage_context="Character model",
                    confirmation_status="confirmed",
                )

                first_replacement = scan(replacement_a, "replacement")
                catalog.integrate_scanned_records([first_replacement])
                second_replacement = scan(replacement_b, "replacement")
                catalog.integrate_scanned_records([second_replacement])
                self.assertEqual(len(catalog.file_versions(texture_id)), 3)

                cache_reusable = (
                    catalog.scan_cache_entry(replacement_b, replacement_b.stat()) is not None
                )
                if cache_reusable:
                    with patch("app.image_metadata", side_effect=AssertionError("decoded")), \
                            patch("app._file_sha256", side_effect=AssertionError("hashed")):
                        unchanged = scan(replacement_b, "replacement")
                else:
                    unchanged = scan(replacement_b, "replacement")
                self.assertEqual(
                    unchanged["file_sha256"], second_replacement["file_sha256"],
                )
                catalog.integrate_scanned_records([unchanged])
                self.assertEqual(len(catalog.file_versions(texture_id)), 3)

                moved_replacement.parent.mkdir(parents=True)
                replacement_b.rename(moved_replacement)
                catalog.integrate_scanned_records([scan(moved_replacement, "replacement")])
                versions = catalog.file_versions(texture_id)
                self.assertEqual(len(versions), 4)
                original_versions = [
                    version for version in versions
                    if is_path(version, replacement_b)
                ]
                self.assertEqual(
                    len(original_versions), 1,
                    f"Expected one original version at {replacement_b}; stored paths: "
                    f"{[version['local_path'] for version in versions]}",
                )
                self.assertFalse(original_versions[0]["available"])
                moved_versions = [
                    version for version in versions
                    if is_path(version, moved_replacement)
                ]
                self.assertEqual(
                    len(moved_versions), 1,
                    f"Expected one moved version at {moved_replacement}; stored paths: "
                    f"{[version['local_path'] for version in versions]}",
                )
                self.assertTrue(moved_versions[0]["available"])

                replacement_a.unlink()
                self.assertFalse(next(
                    version for version in catalog.file_versions(texture_id)
                    if is_path(version, replacement_a)
                )["available"])
                replacement_a.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (8, 8), "green").save(replacement_a)
                catalog.integrate_scanned_records([scan(replacement_a, "replacement")])

                self.assertEqual(
                    catalog.get_texture(texture_id)["description"],
                    "Curated character texture",
                )
                self.assertEqual(
                    catalog.connection.execute(
                        "SELECT confirmation_status FROM texture_categories "
                        "WHERE texture_id=? AND category_id=?",
                        (texture_id, category_id),
                    ).fetchone()["confirmation_status"],
                    "confirmed",
                )
                association = catalog.texture_entities(texture_id)[0]
                self.assertEqual(
                    (association["entity_id"], association["role"],
                     association["usage_context"], association["confirmation_status"]),
                    (entity_id, "Body", "Character model", "confirmed"),
                )
                self.assertEqual(
                    sum(version["available"] for version in catalog.file_versions(texture_id)),
                    3,
                )

    def test_scan_cancellation_after_progress_stops_before_the_next_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("a.png", "b.png", "c.png"):
                Image.new("RGB", (2, 2), "navy").save(root / name)
            cancellation = threading.Event()
            progress = []

            def cancel_after_first(count):
                progress.append(count)
                if count == 1:
                    cancellation.set()

            records = list(TextureCatalog.scan_entries(
                root, "SLUS-12345", progress_callback=cancel_after_first,
                cancel_event=cancellation,
            ))

        self.assertEqual(len(records), 1)
        self.assertEqual(progress, [1])


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class ScanGuiIntegrationTests(unittest.TestCase):
    def test_live_discoveries_refresh_without_blocking_active_scan(self):
        try:
            window_root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        window_root.withdraw()
        window = app.TextureDatabaseApp(window_root)
        self.addCleanup(window_root.destroy)
        self.addCleanup(window.sqlite_catalog.close)
        self.addCleanup(window._sqlite_working_directory.cleanup)
        self.addCleanup(window._stop_thumbnail_workers)
        self.addCleanup(window._cleanup_scan_staging)
        with tempfile.TemporaryDirectory() as temporary:
            staging_filename = str(Path(temporary) / "live-scan.sqlite")
            preview_path = Path(temporary) / "texture.png"
            Image.new("RGBA", (2, 2), (10, 20, 30, 255)).save(preview_path)
            staging = ScanStagingStore(staging_filename, create=True)

            def record(name):
                replacement = name == "late-target"
                return {
                    "id": name, "game": "Example Game", "game_serial": "SLUS-12345",
                    "executable_crc": "AB12CD34", "region": "NTSC-U", "revision": "1.00",
                    "pcsx2_identifier": name, "pcsx2_identifier_explicit": True,
                    "file_name": f"{name}.png",
                    "path": str(preview_path) if name == "first-target" else "",
                    "source_kind": "replacement" if replacement else "dump",
                    "folder": "Replacement/WIP" if replacement else "Dump/Organized",
                    "width": 32, "height": 32, "image_format": "png", "alpha": False,
                }

            staging.append_batch([record("first-target")])
            staging.close()
            window._scan_staging_filename = staging_filename
            window._scan_active = True
            window._scan_phase = "scanning"
            window.open_scan_discoveries()
            dialog = window._scan_staging_window
            window_root.update()

            def descendants(widget):
                result = []
                for child in widget.winfo_children():
                    result.append(child)
                    result.extend(descendants(child))
                return result

            widgets = descendants(dialog)
            table = next(child for child in widgets if isinstance(child, app.ttk.Treeview))
            search = next(child for child in widgets if isinstance(child, app.ttk.Entry))
            source_picker = next(
                child for child in widgets if isinstance(child, app.ttk.Combobox)
            )
            preview = next(
                child for child in widgets
                if isinstance(child, app.ttk.Label)
                and "Select a staged row" in child.cget("text")
            )
            deadline = time.monotonic() + 2
            while not table.get_children() and time.monotonic() < deadline:
                window_root.update()
                time.sleep(0.01)
            self.assertEqual(len(table.get_children()), 1)
            self.assertIsNone(dialog.grab_current())
            self.assertIn("organized", table.item(table.get_children()[0], "values")[4])
            table.selection_set(table.get_children()[0])
            table.event_generate("<<TreeviewSelect>>")
            deadline = time.monotonic() + 3
            while "2 × 2" not in preview.cget("text") and time.monotonic() < deadline:
                window_root.update()
                time.sleep(0.01)
            self.assertIn("2 × 2", preview.cget("text"))

            writer = ScanStagingStore(staging_filename, create=True)
            writer.append_batch([record("late-target")])
            writer.close()
            deadline = time.monotonic() + 2
            while len(table.get_children()) < 2 and time.monotonic() < deadline:
                window_root.update()
                time.sleep(0.01)
            self.assertEqual(len(table.get_children()), 2)

            source_picker.set("Organized dump")
            source_picker.event_generate("<<ComboboxSelected>>")
            deadline = time.monotonic() + 2
            while len(table.get_children()) != 1 and time.monotonic() < deadline:
                window_root.update()
                time.sleep(0.01)
            self.assertEqual(len(table.get_children()), 1)
            source_picker.set("All source hints")
            source_picker.event_generate("<<ComboboxSelected>>")
            deadline = time.monotonic() + 2
            while len(table.get_children()) != 2 and time.monotonic() < deadline:
                window_root.update()
                time.sleep(0.01)
            self.assertEqual(len(table.get_children()), 2)

            search.insert(0, "late-target")
            deadline = time.monotonic() + 2
            while len(table.get_children()) != 1 and time.monotonic() < deadline:
                window_root.update()
                time.sleep(0.01)
            self.assertEqual(len(table.get_children()), 1)
            self.assertTrue(
                table.item(table.get_children()[0], "values")[5].startswith("late-target")
            )
            self.assertTrue(window._scan_active)

    def test_scanning_relinks_documented_texture_without_changing_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "SLUS-12345"
            folder.mkdir()
            image = folder / "target-a.png"
            image.write_bytes(b"modified replacement")
            try:
                window_root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display is unavailable: {error}")
            window_root.withdraw()
            window = app.TextureDatabaseApp(window_root)
            self.addCleanup(window_root.destroy)
            self.addCleanup(window._sqlite_working_directory.cleanup)
            self.addCleanup(window.sqlite_catalog.close)
            self.addCleanup(window._stop_thumbnail_workers)
            database = window.sqlite_catalog
            database.import_records([{
                "id": "documented", "game": "Example", "game_serial": "SLUS-12345",
                "file_name": "target-a.png", "pcsx2_identifier": "target-a",
                "pcsx2_identifier_explicit": True, "file_sha256": "a" * 64,
                "description": "Manual documentation", "tags": ["confirmed"],
            }])
            window._scan_use_sqlite = True
            window._scan_title_suggestions = {}
            window._scan_include_replacements = False
            window._scan_dumps_only = False
            window._scan_progress = app.queue.Queue(maxsize=1)
            window._scan_cancel_event = threading.Event()
            window._scan_active = True
            review_files = []

            def keep_review_file(filename, **_kwargs):
                review_files.append(filename)

            def finish_integration():
                deadline = time.monotonic() + 5
                while window._scan_active and time.monotonic() < deadline:
                    window_root.update()
                    time.sleep(0.01)
                self.assertFalse(window._scan_active, "scan integration did not finish")

            with patch.object(app.messagebox, "showinfo"), \
                    patch.object(window, "_confirm_detail_draft", return_value=True), \
                    patch.object(window, "_show_scan_review_dialog", side_effect=keep_review_file):
                window._scan_folder_worker(str(folder), "Example")
                window._poll_scan_result()
                finish_integration()
                record = database.get_texture("documented")
                self.assertTrue(Path(record["path"]).samefile(image))
                self.assertEqual(record["file_sha256"], "a" * 64)
                self.assertEqual(record["description"], "Manual documentation")
                self.assertEqual(record["tags"], ["confirmed"])
                self.assertEqual(database.table_count("textures"), 1)
                self.assertEqual(image.read_bytes(), b"modified replacement")
                window._scan_active = True
                window._scan_folder_worker(str(folder), "Example")
                window._poll_scan_result()
                finish_integration()
                self.assertEqual(database.table_count("textures"), 1)
                window.undo_catalog_change()
                self.assertEqual(database.get_texture("documented")["path"], "")
                window.redo_catalog_change()
                self.assertTrue(
                    Path(database.get_texture("documented")["path"]).samefile(image)
                )
                window.undo_catalog_change()
                self.assertEqual(database.get_texture("documented")["path"], "")
            for filename in review_files:
                window._remove_scan_review_database(filename)

    def test_integration_runs_in_worker_and_review_is_searchable_and_paginated(self):
        try:
            window_root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        window_root.withdraw()
        window = app.TextureDatabaseApp(window_root)
        self.addCleanup(window_root.destroy)
        self.addCleanup(window._stop_thumbnail_workers)
        self.addCleanup(window._sqlite_working_directory.cleanup)
        self.addCleanup(window.sqlite_catalog.close)

        def close_scan_review_if_open():
            for child in window_root.winfo_children():
                if (
                    isinstance(child, app.tk.Toplevel)
                    and child.title() == "Scan recognition review"
                ):
                    close_review = child.protocol("WM_DELETE_WINDOW")
                    if close_review:
                        child.tk.call(close_review)

        self.addCleanup(close_scan_review_if_open)
        integration_workers = []
        release_integration = threading.Event()

        def release_and_join_integration():
            release_integration.set()
            for worker in integration_workers:
                worker.join(5)

        self.addCleanup(release_and_join_integration)

        spool = tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
        for index in range(60):
            spool.write(app.json.dumps({
                "id": f"review-{index:04d}",
                "game": "Example",
                "game_serial": "SLUS-12345",
                "file_name": f"record-{index:04d}.png",
                "pcsx2_identifier": "not-the-filename-stem",
                "pcsx2_identifier_explicit": False,
                "source_kind": "replacement" if index == 0 else "",
                "path": (
                    "/local/review/replacements/active/record-0000.png"
                    if index == 0 else f"/local/review/record-{index:04d}.png"
                ),
                "related": [],
            }) + "\n")
        spool.seek(0)
        window._scan_results.put((spool, 0, None))
        window._scan_active = True
        window._scan_phase = "scanning"
        window._scan_cancel_event = threading.Event()

        def all_widgets(widget):
            for child in widget.winfo_children():
                yield child
                yield from all_widgets(child)

        with (
            patch.object(app.messagebox, "showinfo"),
            patch.object(app.messagebox, "showerror"),
            patch.object(app.messagebox, "showwarning"),
        ):
            integration_threads = []
            original_integrate = app.SQLiteCatalog.integrate_scanned_records
            integration_started = threading.Event()

            def measure_worker(*args, **kwargs):
                integration_threads.append(threading.current_thread().name)
                integration_workers.append(threading.current_thread())
                integration_started.set()
                if not release_integration.wait(10):
                    raise TimeoutError("test did not release background integration")
                return original_integrate(*args, **kwargs)

            timer_ticks = []
            responsive = app.tk.BooleanVar(master=window_root, value=False)

            def tick():
                timer_ticks.append(time.monotonic())
                if window._scan_active and len(timer_ticks) < 6:
                    window_root.after(2, tick)
                elif len(timer_ticks) >= 6:
                    responsive.set(True)

            def wait_for_variable(variable, message, timeout=5):
                deadline = time.monotonic() + timeout
                while not variable.get() and time.monotonic() < deadline:
                    window_root.update()
                    time.sleep(0.002)
                self.assertTrue(variable.get(), message)

            window_root.after(2, tick)
            with patch.object(
                app.SQLiteCatalog, "integrate_scanned_records", measure_worker
            ):
                window._poll_scan_result()
                self.assertTrue(integration_started.wait(5))
                wait_for_variable(
                    responsive, "Tk callbacks stalled during integration"
                )
                release_integration.set()
                scan_finished = app.tk.BooleanVar(master=window_root, value=False)

                def check_scan_finished():
                    if window._scan_active:
                        window_root.after(2, check_scan_finished)
                    else:
                        scan_finished.set(True)

                window_root.after(2, check_scan_finished)
                wait_for_variable(
                    scan_finished, "background integration did not finish"
                )
                for worker in integration_workers:
                    worker.join(5)
                    self.assertFalse(worker.is_alive(), "integration worker did not exit")
            self.assertFalse(window._scan_active, "background integration did not finish")
            self.assertEqual(integration_threads, ["texture-scan-integration"])
            self.assertGreater(len(timer_ticks), 5, "Tk callbacks stalled during integration")
            review_dialog = next(
                child for child in window_root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Scan recognition review"
            )
            window_root.update()
            summary = next(
                widget for widget in all_widgets(review_dialog)
                if isinstance(widget, app.ttk.Label)
                and "Discovery outcomes:" in str(widget.cget("text"))
            )
            self.assertTrue(any(
                isinstance(widget, app.ttk.Button)
                and widget.cget("text") == "Open Review Center"
                for widget in all_widgets(review_dialog)
            ))
            self.assertIn("60 skipped", str(summary.cget("text")))
            self.assertIn(
                "Saved folder rules applied: 0 local-version classifications",
                str(summary.cget("text")),
            )
            table = next(
                widget for widget in all_widgets(review_dialog)
                if isinstance(widget, app.ttk.Treeview)
            )
            self.assertTrue(any(
                isinstance(widget, app.ttk.Scrollbar)
                and str(widget.cget("orient")) == "horizontal"
                for widget in all_widgets(review_dialog)
            ))
            self.assertEqual(len(table.get_children()), 50)
            row_values = table.item("1", "values")
            self.assertIn("filename-derived: not-the-filename-stem", row_values[2])
            self.assertEqual(row_values[3], "replacement")
            self.assertEqual(row_values[4], "active")
            table.selection_set("1")
            window_root.update()
            detail_text = next(
                widget for widget in all_widgets(review_dialog)
                if isinstance(widget, app.tk.Text)
                and "Identifier evidence:" in widget.get("1.0", "end")
            ).get("1.0", "end")
            self.assertIn("Identifier evidence: inferred from the filename", detail_text)
            self.assertIn("Folder location evidence: active", detail_text)
            next_button = next(
                widget for widget in all_widgets(review_dialog)
                if isinstance(widget, app.ttk.Button) and widget.cget("text") == "Next →"
            )
            next_button.invoke()
            self.assertEqual(len(table.get_children()), 10)
            search = next(
                widget for widget in all_widgets(review_dialog)
                if isinstance(widget, app.ttk.Entry)
            )
            search.insert(0, "record-0059")
            window_root.update()
            self.assertEqual(len(table.get_children()), 1)
            self.assertEqual(
                window.sqlite_catalog.table_count("textures"), 0,
                "uncertain invalid identities must not create catalog records",
            )
            self.assertIn("ambiguous", window.status.get().casefold())
            close_scan_review_if_open()

    def test_ambiguous_match_can_be_explicitly_linked_from_review(self):
        try:
            window_root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        window_root.withdraw()
        window = app.TextureDatabaseApp(window_root)
        self.addCleanup(window_root.destroy)
        self.addCleanup(window._stop_thumbnail_workers)
        self.addCleanup(window._sqlite_working_directory.cleanup)
        self.addCleanup(window.sqlite_catalog.close)
        database = window.sqlite_catalog
        database.import_records([
            {
                "id": f"release-{revision}",
                "game": "Example",
                "game_serial": "SLUS-12345",
                "executable_crc": "AB12CD34",
                "region": "NTSC-U",
                "revision": revision,
                "file_name": "target.png",
                "pcsx2_identifier": "target",
                "pcsx2_identifier_explicit": True,
                "path": "",
                "description": f"Existing documentation {revision}",
                "tags": ["confirmed"],
            }
            for revision in ("1.00", "2.00")
        ])
        with tempfile.TemporaryDirectory() as temporary:
            local_path = Path(temporary) / "replacements" / "active" / "target.png"
            local_path.parent.mkdir(parents=True)
            local_path.write_bytes(b"scanned replacement")
            spool = tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
            spool.write(app.json.dumps({
                "id": "ambiguous-file",
                "game": "Example",
                "game_serial": "SLUS-12345",
                "file_name": "target.png",
                "pcsx2_identifier": "target",
                "pcsx2_identifier_explicit": True,
                "path": str(local_path),
                "file_sha256": "f" * 64,
                "revision": "",
                "related": [],
            }) + "\n")
            spool.seek(0)
            window._scan_results.put((spool, 0, None))
            window._scan_active = True
            window._scan_phase = "scanning"
            window._scan_cancel_event = threading.Event()

            def all_widgets(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from all_widgets(child)

            with patch.object(app.messagebox, "showinfo"):
                window._poll_scan_result()
                deadline = time.monotonic() + 10
                while window._scan_active and time.monotonic() < deadline:
                    window_root.update()
                    time.sleep(0.01)
                self.assertFalse(window._scan_active)
                review_dialog = next(
                    child for child in window_root.winfo_children()
                    if isinstance(child, app.tk.Toplevel)
                    and child.title() == "Scan recognition review"
                )
                window_root.update()
                table = next(
                    widget for widget in all_widgets(review_dialog)
                    if isinstance(widget, app.ttk.Treeview)
                )
                self.assertEqual(len(table.get_children()), 1)
                row_values = table.item(table.get_children()[0], "values")
                self.assertIn("explicit: target", row_values[2])
                self.assertEqual(row_values[4], "active")
                table.selection_set(table.get_children()[0])
                window_root.update()
                details = next(
                    widget for widget in all_widgets(review_dialog)
                    if isinstance(widget, app.tk.Text)
                    and "Identifier evidence:" in widget.get("1.0", "end")
                ).get("1.0", "end")
                self.assertIn("Identifier evidence: explicitly supplied", details)
                candidate_picker = next(
                    widget for widget in all_widgets(review_dialog)
                    if isinstance(widget, app.ttk.Combobox)
                )
                self.assertEqual(len(candidate_picker.cget("values")), 2)
                attach = next(
                    widget for widget in all_widgets(review_dialog)
                    if isinstance(widget, app.ttk.Button)
                    and widget.cget("text") == "Attach selected file(s) to target"
                )
                attach.invoke()
                window_root.update()
                self.assertEqual(len(database.file_versions("release-1.00")), 1)
                self.assertEqual(len(database.file_versions("release-2.00")), 0)
                self.assertEqual(
                    database.get_texture("release-1.00")["description"],
                    "Existing documentation 1.00",
                )
                self.assertEqual(
                    database.get_texture("release-1.00")["file_sha256"], "",
                )
                review_dialog.destroy()
                if window._scan_review_filename:
                    window._remove_scan_review_database(window._scan_review_filename)

    def test_local_file_version_dialog_selects_a_preferred_preview(self):
        try:
            window_root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        window_root.withdraw()
        window = app.TextureDatabaseApp(window_root)
        self.addCleanup(window_root.destroy)
        self.addCleanup(window._stop_thumbnail_workers)
        self.addCleanup(window._sqlite_working_directory.cleanup)
        self.addCleanup(window.sqlite_catalog.close)
        database = window.sqlite_catalog
        with tempfile.TemporaryDirectory() as temporary:
            original = Path(temporary) / "original.png"
            replacement = Path(temporary) / "replacement.png"
            original.write_bytes(b"original")
            replacement.write_bytes(b"replacement")
            database.import_records([{
                "id": "preview-target",
                "game": "Example",
                "game_serial": "SLUS-12345",
                "file_name": "target.png",
                "pcsx2_identifier": "target",
                "pcsx2_identifier_explicit": True,
                "path": str(original),
                "file_sha256": "a" * 64,
                "source_kind": "dump",
                "description": "Documentation stays unchanged",
            }])
            database.attach_file_versions([("preview-target", {
                "id": "scanned-version",
                "game": "Example",
                "game_serial": "SLUS-12345",
                "file_name": "target.png",
                "pcsx2_identifier": "target",
                "pcsx2_identifier_explicit": True,
                "path": str(replacement),
                "file_sha256": "b" * 64,
                "source_kind": "replacement",
                "width": 512,
                "height": 256,
                "image_format": "png",
            })])
            window._detail_id = "preview-target"
            window.show_local_file_versions()
            window_root.update()
            dialog = next(
                child for child in window_root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Local texture versions"
            )
            table = next(
                widget for widget in dialog.winfo_children()
                if isinstance(widget, app.ttk.Frame)
            ).winfo_children()[0]
            version = next(
                item for item in database.file_versions("preview-target")
                if item["local_path"] == str(replacement)
            )
            table.selection_set(version["id"])
            button = next(
                widget for widget in dialog.winfo_children()[0].winfo_children()
                if isinstance(widget, app.ttk.Button)
                and widget.cget("text") == "Use selected as preview"
            )
            button.invoke()
            self.assertEqual(database.get_texture("preview-target")["path"], str(replacement))
            self.assertEqual(
                database.get_texture("preview-target")["file_sha256"], "a" * 64
            )
            self.assertEqual(
                database.get_texture("preview-target")["description"],
                "Documentation stays unchanged",
            )


if __name__ == "__main__":
    unittest.main()

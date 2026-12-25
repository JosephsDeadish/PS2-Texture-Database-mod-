import tempfile
import threading
import time
import unittest
import os
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

import app
from app import TextureCatalog
from database import SQLiteCatalog
from PIL import Image


class StreamingScanTests(unittest.TestCase):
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


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class ScanGuiIntegrationTests(unittest.TestCase):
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

            def keep_review_file(filename):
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
                "path": f"/local/review/record-{index:04d}.png",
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
            table = next(
                widget for widget in all_widgets(review_dialog)
                if isinstance(widget, app.ttk.Treeview)
            )
            self.assertEqual(len(table.get_children()), 50)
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
            local_path = Path(temporary) / "target.png"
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

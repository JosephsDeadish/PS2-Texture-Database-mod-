import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from app import TextureCatalog


class StreamingScanTests(unittest.TestCase):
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
                self.assertEqual(record["path"], str(image))
                self.assertEqual(record["file_sha256"], "a" * 64)
                self.assertEqual(record["description"], "Manual documentation")
                self.assertEqual(record["tags"], ["confirmed"])
                self.assertEqual(database.table_count("textures"), 1)
                window._scan_active = True
                window._scan_folder_worker(str(folder), "Example")
                window._poll_scan_result()
                finish_integration()
                self.assertEqual(database.table_count("textures"), 1)
                window.undo_catalog_change()
                self.assertEqual(database.get_texture("documented")["path"], "")
            for filename in review_files:
                window._remove_scan_review_database(filename)


if __name__ == "__main__":
    unittest.main()

import gc
import hashlib
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import tkinter as tk
from tkinter import ttk

from database import SQLiteCatalog
from app import TextureDatabaseApp
from texture_inspector import FileVersionReviewWindow


class FileVersionReviewTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.root.withdraw()
        self.addCleanup(self.destroy_root)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.paths = [
            Path(self.directory.name) / "organized dumps" / "version-0.png",
            Path(self.directory.name) / "replacements" / "active" / "version-1.png",
            Path(self.directory.name) / "replacements" / "backups" / "version-2.png",
        ]
        for index, path in enumerate(self.paths):
            path.parent.mkdir(parents=True, exist_ok=True)
            with Image.new("RGBA", (12 + index, 10), (index * 50, 20, 30, 128)) as image:
                image.save(path)
        self.catalog = SQLiteCatalog(Path(self.directory.name) / "catalog.sqlite")
        self.addCleanup(self.catalog.close)
        self.catalog.import_records([self.record(self.paths[0], "dump")])
        self.catalog.attach_file_versions([
            ("target", self.record(path, "replacement")) for path in self.paths[1:]
        ])
        self.review = FileVersionReviewWindow(self.root, self.catalog, "target")
        self.addCleanup(self.close_review)

    @staticmethod
    def record(path, kind):
        return {
            "id": "target", "game": "Test Game", "game_serial": "SLUS-00001",
            "executable_crc": "A1B2C3D4", "region": "NTSC-U", "revision": "1.00",
            "path": str(path), "file_name": "000000000000ABCD.png",
            "pcsx2_identifier": "000000000000ABCD", "pcsx2_identifier_explicit": True,
            "source_kind": kind, "width": 12, "height": 10, "image_format": "PNG",
            "alpha": True, "transparency": {"transparent_pixels": 120},
            "file_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "decoded_pixel_hash": "b" * 64,
            "description": "Documented texture", "alpha_notes": "Alpha notes",
        }

    def close_review(self):
        if not self.review._closed:
            self.review.close()

    def destroy_root(self):
        self.review = None
        root, self.root = self.root, None
        root.destroy()
        del root
        gc.collect()

    def wait_for(self, condition):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.root.update()
            if condition():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for image comparison")

    def test_select_two_replacements_and_compare_without_mutation(self):
        source_before = [path.read_bytes() for path in self.paths]
        rows_before = [tuple(row) for row in self.catalog.connection.execute(
            "SELECT * FROM texture_file_versions ORDER BY id"
        )]
        changes_before = self.catalog.connection.total_changes
        self.assertIn("SLUS-00001", self.review.identity.get())
        self.assertIn("000000000000ABCD", self.review.identity.get())
        documentation = self.review.documentation_frame.winfo_children()[0]
        text = next(child for child in documentation.winfo_children()
                    if isinstance(child, tk.Text))
        self.assertIn("Documented texture", text.get("1.0", "end"))
        replacements = [
            item_id for item_id, item in self.review.versions.items()
            if item["classification"] == "replacement"
        ]
        rows = {
            Path(item["local_path"]).name: self.review.table.item(item_id, "values")
            for item_id, item in self.review.versions.items()
        }
        self.assertEqual(rows["version-0.png"][1], "organized")
        self.assertEqual(rows["version-1.png"][1], "active")
        self.assertEqual(rows["version-2.png"][1], "backup")
        self.assertTrue(self.review.table.cget("xscrollcommand"))
        self.review.table.selection_set(replacements)
        self.review._selection_changed()
        for widget in self.review.details:
            evidence = widget.get("1.0", "end")
            for expected in ("replacement", "png", "12 × 10", "SHA-256",
                             "b" * 64, "transparent_pixels", "Local path",
                             "Folder evidence"):
                self.assertIn(expected, evidence)
        self.review.compare()
        comparison = self.review.comparisons[-1]
        self.wait_for(lambda: all(image is not None for image in comparison.images))
        comparison_documentation = next(
            child for child in comparison.window.winfo_children()
            if isinstance(child, ttk.LabelFrame)
        )
        self.assertIn("Documented texture", next(
            child for child in comparison_documentation.winfo_children()
            if isinstance(child, tk.Text)
        ).get("1.0", "end"))
        self.assertEqual([v["classification"] for v in comparison.versions],
                         ["replacement", "replacement"])
        self.assertIn("Left:", comparison.status.get())
        self.assertNotIn("Original:", comparison.status.get())
        self.assertTrue(comparison.canvases[0].find_withtag("background"))
        for background, color in (("Black", "#000000"), ("White", "#ffffff")):
            comparison.background.set(background)
            self.assertEqual(comparison.canvases[0].cget("background"), color)
            self.assertFalse(comparison.canvases[0].find_withtag("background"))
        initial_scale = comparison.scale
        comparison.mode.set("Overlay")
        self.assertEqual(comparison.scale, initial_scale)
        self.root.update()
        self.assertTrue(hasattr(comparison, "_overlay_canvas"))
        canvas = comparison._overlay_canvas
        self.assertGreater(comparison.photos[0].width(), 1)
        with patch.object(canvas, "winfo_width", return_value=25), \
             patch.object(canvas, "winfo_height", return_value=25):
            comparison._draw_overlay()
            self.assertLessEqual(comparison.photos[0].width(), 5)
        self.assertEqual(comparison.scale, initial_scale)
        canvas.event_generate("<Configure>")
        self.root.update()
        self.assertGreater(comparison.photos[0].width(), 5)
        comparison.mode.set("Side by side")
        self.root.update()
        comparison.mode.set("Overlay")
        self.root.update()
        self.assertTrue(canvas.winfo_ismapped())
        self.assertEqual(comparison.scale, initial_scale)
        comparison.background.set("Checkerboard")
        self.assertTrue(comparison._overlay_canvas.find_withtag("background"))
        self.review.close()
        self.assertTrue(comparison._closed)
        self.assertEqual([path.read_bytes() for path in self.paths], source_before)
        self.assertEqual(self.catalog.connection.total_changes, changes_before)
        self.assertEqual([tuple(row) for row in self.catalog.connection.execute(
            "SELECT * FROM texture_file_versions ORDER BY id"
        )], rows_before)

    def test_selection_missing_and_unreadable_files_are_safe(self):
        ids = list(self.review.versions)
        with patch("texture_inspector.TextureComparisonWindow") as comparison:
            self.review.compare()
            self.assertIn("exactly two", self.review.status.get())
            self.review.table.selection_set(ids)
            self.review.compare()
            self.assertIn("exactly two", self.review.status.get())
            self.review.table.selection_set(ids[:2])
            missing = Path(self.review.versions[ids[0]]["local_path"])
            missing.unlink()
            self.review.compare()
            self.assertIn("unavailable", self.review.status.get())
            comparison.assert_not_called()
        self.review.refresh()
        self.assertFalse(self.review.versions[ids[0]]["available"])
        remaining = [item_id for item_id in ids if item_id != ids[0]]
        invalid = Path(self.review.versions[remaining[0]]["local_path"])
        invalid.write_bytes(b"not an image")
        self.review.table.selection_set(remaining)
        self.review.compare()
        comparison = self.review.comparisons[-1]
        self.wait_for(lambda: "Comparison unavailable" in comparison.status.get())
        self.assertTrue(all(image is None for image in comparison.images))

    def test_empty_and_unknown_texture(self):
        empty = FileVersionReviewWindow(self.root, self.catalog, "not-present")
        try:
            self.assertIn("not found", empty.status.get())
            self.assertEqual(empty.table.get_children(), ())
            empty.compare()
            self.assertIn("exactly two", empty.status.get())
        finally:
            empty.close()

    def test_confirm_one_version_and_reject_stale_review(self):
        source_before = [path.read_bytes() for path in self.paths]
        item_id = next(item_id for item_id, item in self.review.versions.items()
                       if item["classification"] == "replacement")
        self.review.table.selection_set(item_id)
        self.review._selection_changed()
        self.review.review_role.set("replacement")
        self.review.review_location.set("work in progress")
        self.review.review_confidence.set("87.5")
        self.review.review_provenance_source.set("Manual file comparison")
        self.review.review_notes.insert("1.0", "Verified against the local dump.")
        self.review.confirm_classification()
        self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("confirmed", self.review.status.get())
        self.assertEqual(self.review.versions[item_id]["replacement_location"],
                         "work in progress")
        self.assertEqual(self.review.versions[item_id]["confidence"], 0.875)
        self.assertEqual(
            self.review.versions[item_id]["provenance"]["source"],
            "Manual file comparison",
        )
        self.assertEqual(
            self.review.versions[item_id]["notes"],
            "Verified against the local dump.",
        )
        evidence = self.review._evidence(self.review.versions[item_id])
        self.assertIn("Manual file comparison", evidence)
        self.assertIn("Verified against the local dump.", evidence)
        values = self.review.table.item(item_id, "values")
        self.assertIn(values[1], ("active", "backup"))
        self.assertEqual(values[2], "Work in progress (confirmed)")
        stale = self.review.versions[item_id]
        self.catalog.set_file_version_classification(
            "target", item_id, expected=stale, classification="replacement",
            replacement_location="backup",
        )
        self.review.confirm_classification()
        self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("changed", self.review.status.get())
        self.assertEqual([path.read_bytes() for path in self.paths], source_before)

    def test_confirmation_hashing_does_not_block_the_window(self):
        item_id = next(iter(self.review.versions))
        self.review.table.selection_set(item_id)
        self.review._selection_changed()
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original = self.catalog.verify_file_version_for_classification

        def slow_verify(expected):
            started.set()
            release.wait(5)
            return original(expected)

        with patch.object(self.catalog, "verify_file_version_for_classification",
                          side_effect=slow_verify):
            self.review.confirm_classification()
            self.wait_for(started.is_set)
            self.assertTrue(self.review._classification_pending)
            self.root.update()
            release.set()
            self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("confirmed", self.review.status.get())

    def test_bulk_confirmation_checks_selected_files_and_preserves_notes(self):
        selected = [
            item_id for item_id, item in self.review.versions.items()
            if item["classification"] == "replacement"
        ]
        original_notes = {
            item_id: self.review.versions[item_id]["notes"] for item_id in selected
        }
        self.review.table.selection_set(selected)
        self.review._selection_changed()
        self.review.review_role.set("replacement")
        self.review.review_location.set("inactive")
        self.review.confirm_classification()
        self.wait_for(lambda: not self.review._classification_pending)

        self.assertIn("2 local version(s)", self.review.status.get())
        for item_id in selected:
            version = self.review.versions[item_id]
            self.assertEqual(version["classification_status"], "confirmed")
            self.assertEqual(version["replacement_location"], "inactive")
            self.assertEqual(version["notes"], original_notes[item_id])

    def test_bulk_confirmation_cancels_background_file_verification(self):
        selected = list(self.review.versions)[:2]
        before = {
            item_id: self.review.versions[item_id]["classification_status"]
            for item_id in selected
        }
        self.review.table.selection_set(selected)
        self.review._selection_changed()
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original = self.catalog.verify_file_version_for_classification

        def slow_verify(expected):
            started.set()
            release.wait(5)
            return original(expected)

        with patch.object(self.catalog, "verify_file_version_for_classification",
                          side_effect=slow_verify):
            self.review.confirm_classification()
            self.wait_for(started.is_set)
            self.review.cancel_classification()
            release.set()
            self.wait_for(lambda: not self.review._classification_pending)

        self.assertIn("cancelled", self.review.status.get().casefold())
        for item_id in selected:
            self.assertEqual(
                self.review.versions[item_id]["classification_status"], before[item_id],
            )

    def test_bulk_reject_and_reconsider_in_review(self):
        selected = list(self.review.versions)[:2]
        self.review.table.selection_set(selected)
        self.review.decide_suggestions("reject")
        self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("rejected", self.review.status.get().casefold())
        self.assertTrue(all(self.review.versions[item]["rejections"] for item in selected))
        self.review.decide_suggestions("reconsider")
        self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("reconsidered", self.review.status.get().casefold())
        self.assertTrue(all(not self.review.versions[item]["rejections"] for item in selected))
        self.review.decide_suggestions("reconsider")
        self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("Could not reconsider rejections", self.review.status.get())

    def test_application_records_suggestion_decisions_in_undo_history(self):
        owner = object.__new__(TextureDatabaseApp)
        owner._active_sqlite_catalog = lambda: self.catalog
        owner._review_center_refresh_history_buttons = lambda: None
        owner.refresh = lambda: None
        owner._sqlite_undo_history = []
        owner._sqlite_redo_history = []
        version = next(iter(self.review.versions.values()))
        owner._decide_local_file_version_suggestions(
            self.catalog, "target",
            [{"version_id": version["id"], "expected": version}], "reject",
        )
        token = owner._sqlite_undo_history[-1][2]["token"]
        self.assertTrue(next(v for v in self.catalog.file_versions("target")
                             if v["id"] == version["id"])["rejections"])
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        self.assertFalse(next(v for v in self.catalog.file_versions("target")
                              if v["id"] == version["id"])["rejections"])

    def test_closed_review_is_not_retained_by_classification_worker(self):
        for destroy_parent in (False, True):
            with self.subTest(destroy_parent=destroy_parent):
                parent = tk.Toplevel(self.root)
                review = FileVersionReviewWindow(parent, self.catalog, "target")
                review.table.selection_set(next(iter(review.versions)))
                started = threading.Event()
                release = threading.Event()
                workers = []
                original_start = threading.Thread.start

                def slow_verify(_expected):
                    started.set()
                    release.wait(5)
                    return None

                def start_worker(worker):
                    workers.append(worker)
                    original_start(worker)

                try:
                    with patch.object(self.catalog, "verify_file_version_for_classification",
                                      side_effect=slow_verify), \
                         patch.object(threading.Thread, "start", start_worker):
                        review.confirm_classification()
                        self.assertTrue(started.wait(5))
                        callback = review._classification_after_id
                        reference = weakref.ref(review)
                        if destroy_parent:
                            parent.destroy()
                        else:
                            review.close()
                            parent.destroy()
                        del review
                        gc.collect()
                        self.assertIsNone(reference())
                        with self.assertRaises(tk.TclError):
                            self.root.tk.call("after", "info", callback)
                finally:
                    release.set()
                    for worker in workers:
                        worker.join(timeout=5)
                        self.assertFalse(worker.is_alive())

    def test_parent_destruction_handles_already_removed_trace_command(self):
        parent = tk.Toplevel(self.root)
        review = FileVersionReviewWindow(parent, self.catalog, "target")
        errors = []
        with patch.object(self.root, "report_callback_exception",
                          side_effect=lambda *args: errors.append(args)), \
             patch.object(review.review_role, "trace_remove",
                          side_effect=tk.TclError("interpreter is shutting down")):
            review._classification_after_id = review.window.after(10000, lambda: None)
            callback = review._classification_after_id
            parent.destroy()
            self.root.update()
        self.assertTrue(review._closed)
        self.assertIsNone(review._classification_after_id)
        self.assertEqual(errors, [])
        with self.assertRaises(tk.TclError):
            self.root.tk.call("after", "info", callback)


if __name__ == "__main__":
    unittest.main()

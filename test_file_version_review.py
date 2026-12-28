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

    def test_sqlite_local_version_pages_are_bounded_and_stably_ordered(self):
        expected = self.catalog.file_versions("target")
        page1, count = self.catalog.file_versions_page("target", limit=2, offset=0)
        page2, count2 = self.catalog.file_versions_page("target", limit=2, offset=2)
        self.assertEqual(count, count2)
        self.assertEqual(count, len(expected))
        self.assertEqual([item["id"] for item in page1 + page2],
                         sorted(item["id"] for item in expected))
        self.assertEqual(self.catalog.file_versions_page(
            "target", limit=2, offset=100,
        ), ([], count))
        statements = []
        self.catalog.connection.set_trace_callback(statements.append)
        try:
            self.catalog.file_versions_page("target", limit=2)
            self.catalog.file_versions_page("target", limit=2, available_only=True)
        finally:
            self.catalog.connection.set_trace_callback(None)
        queries = [
            sql for sql in statements
            if "SELECT v.*" in sql and "ORDER BY" in sql
        ]
        self.assertEqual(len(queries), 2)
        for query in queries:
            plan = self.catalog.connection.execute("EXPLAIN QUERY PLAN " + query).fetchall()
            details = [row[3] for row in plan]
            self.assertTrue(any(
                "texture_file_versions_texture_idx" in detail for detail in details
            ), details)
            self.assertFalse(any("TEMP B-TREE" in detail for detail in details), details)
        with self.assertRaises(ValueError):
            self.catalog.file_versions_page("target", limit=1001)

    def test_available_only_counts_stored_flags_not_filesystem_state(self):
        self.paths[0].unlink()
        rows, total = self.catalog.file_versions_page(
            "target", limit=10, available_only=True,
        )
        self.assertEqual(total, 3)
        self.assertEqual(len(rows), 3)
        missing = next(row for row in rows if row["local_path"] == str(self.paths[0]))
        self.assertFalse(missing["available"])

    def test_cross_page_comparison_reloads_off_page_and_detects_deletion(self):
        self.review.close()
        self.review = FileVersionReviewWindow(
            self.root, self.catalog, "target", page_size=1,
        )
        first = self.review.table.get_children()[0]
        self.review.table.selection_set(first)
        self.review._navigate_page(1)
        second = self.review.table.get_children()[0]
        self.review.table.selection_set(second)
        self.review._selection_changed()
        with self.catalog.transaction() as connection:
            connection.execute(
                "UPDATE texture_file_versions SET notes=? WHERE id=?",
                ("Updated off page", first),
            )
        with patch("texture_inspector.TextureComparisonWindow") as comparison:
            comparison.return_value._closed = False
            self.review.compare()
            compared = comparison.call_args.args[1:3]
            self.assertEqual(compared[0]["notes"], "Updated off page")
            comparison.return_value._closed = True
            with self.catalog.transaction() as connection:
                connection.execute(
                    "DELETE FROM texture_file_versions WHERE id=?", (first,),
                )
            comparison.reset_mock()
            self.review.compare()
            comparison.assert_not_called()
            self.assertIn("removed", self.review.status.get())

    def test_rendered_selection_and_comparison_controls_in_both_themes(self):
        review = self.review
        review.window.geometry("1100x700")
        style = ttk.Style(review.window)
        style.theme_use("clam")
        for background, foreground in (("#ffffff", "#111111"), ("#252e3a", "#e8edf5")):
            with self.subTest(background=background):
                for name in ("TFrame", "TLabel", "TLabelframe", "TLabelframe.Label"):
                    style.configure(name, background=background, foreground=foreground)
                style.configure("TEntry", fieldbackground=background, foreground=foreground)
                review.clear_selection()
                self.root.update()
                self.assertEqual(str(review.compare_button["state"]), "disabled")
                ids = list(review.versions)
                review.table.selection_set(ids[0])
                review._selection_changed()
                self.root.update()
                self.assertEqual(review.selection_summary.get(), "1 version selected")
                self.assertEqual(str(review.review_notes["state"]), "normal")
                review.table.selection_set(ids[:2])
                review._selection_changed()
                self.root.update()
                self.assertIn("2 versions selected", review.selection_summary.get())
                self.assertEqual(str(review.review_notes["state"]), "disabled")
                self.assertEqual(str(review.confidence_entry["state"]), "disabled")
                self.assertEqual(str(review.compare_button["state"]), "normal")
                for widget in (review.table, review.confirm_button, review.compare_button,
                               review.cancel_classification_button, review.review_notes):
                    self.assertTrue(widget.winfo_ismapped(), str(widget))
                    self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                         review.window.winfo_rooty() + review.window.winfo_height())
                    if widget not in (review.table, review.review_notes):
                        self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth())
                review.compare_button.invoke()
                comparison = review.comparisons[-1]
                self.wait_for(lambda: all(comparison.images))
                self.assertEqual([item["id"] for item in comparison.versions], ids[:2])
                comparison.close()
                review.table.selection_set(ids[0])
                review._selection_changed()
                self.assertEqual(str(review.review_notes["state"]), "normal")

    def test_review_pages_without_full_materialization_and_refreshes_selection(self):
        self.review.close()
        self.review = FileVersionReviewWindow(
            self.root, self.catalog, "target", page_size=1,
        )
        selected = self.review.table.get_children()[0]
        self.review.table.selection_set(selected)
        with patch.object(
            self.catalog, "file_versions",
            side_effect=AssertionError("unbounded local-version read"),
        ):
            self.review.refresh()
            self.assertEqual(self.review.table.selection(), (selected,))
            self.assertIn("Page 1 of 3", self.review.page_label.get())
            self.review._navigate_page(1)
            self.assertIn("Page 2 of 3", self.review.page_label.get())
            self.assertEqual(len(self.review.table.get_children()), 1)
            self.assertEqual(self.review.table.selection(), ())
            self.assertEqual(self.review._selected_ids(), [selected])

    def test_review_refetches_page_after_total_shrinks_below_offset(self):
        self.review.close()
        self.review = FileVersionReviewWindow(
            self.root, self.catalog, "target", page_size=1,
        )
        versions = self.catalog.file_versions("target")
        with self.catalog.transaction() as connection:
            connection.executemany(
                "DELETE FROM texture_file_versions WHERE id=?",
                [(item["id"],) for item in versions[1:]],
            )
        self.review._page_offset = 2
        self.review.refresh()
        self.assertEqual(self.review._page_offset, 0)
        self.assertEqual(len(self.review.table.get_children()), 1)
        self.assertIn("Page 1 of 1", self.review.page_label.get())

    def test_preview_picker_recounts_and_clamps_after_versions_removed(self):
        owner = object.__new__(TextureDatabaseApp)
        owner.root = self.root
        owner._detail_id = "target"
        owner._active_sqlite_catalog = lambda: self.catalog
        owner._confirm_detail_draft = lambda: True
        owner._bind_copy_menu = lambda _table: None
        owner.refresh = lambda: None
        page = self.catalog.file_versions_page

        def small_pages(texture_id, *, limit, offset, **kwargs):
            records, total = page(texture_id, limit=1, offset=offset // limit, **kwargs)
            return records, total * 100

        with patch.object(self.catalog, "file_versions_page", side_effect=small_pages):
            owner.show_local_file_versions()
            dialog = next(
                child for child in self.root.winfo_children()
                if isinstance(child, tk.Toplevel)
                and child.title() == "Local texture versions"
            )
            try:
                container = dialog.winfo_children()[0]
                table = next(
                    child for child in container.winfo_children()
                    if isinstance(child, ttk.Treeview)
                )
                navigation = next(
                    child for child in container.winfo_children()
                    if isinstance(child, ttk.Frame)
                )
                next_button = next(
                    child for child in navigation.winfo_children()
                    if isinstance(child, ttk.Button) and child.cget("text") == "Next"
                )
                label = next(
                    child for child in navigation.winfo_children()
                    if isinstance(child, ttk.Label)
                )
                ids = [row["id"] for row in self.catalog.file_versions("target")]
                self.catalog.connection.executemany(
                    "DELETE FROM texture_file_versions WHERE id=?",
                    [(item_id,) for item_id in ids[1:]],
                )
                next_button.invoke()
                self.assertEqual(len(table.get_children()), 1)
                self.assertIn("Page 1 of 1", label.cget("text"))
                self.assertEqual(str(next_button.cget("state")), "disabled")
            finally:
                dialog.destroy()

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

    def test_large_suggestion_decisions_run_in_background_with_undo(self):
        records = []
        for index in range(1002):
            path = Path(self.directory.name) / "more" / f"{index:04}.png"
            path.parent.mkdir(exist_ok=True)
            content = f"version-{index}".encode()
            path.write_bytes(content)
            record = self.record(self.paths[0], "replacement")
            record.update(path=path, file_sha256=hashlib.sha256(content).hexdigest())
            records.append(("target", record))
        self.catalog.attach_file_versions(records)
        self.review.refresh()
        self._check_large_suggestion_decisions()

    def _large_filtered_selection(self):
        with self.catalog.transaction() as connection:
            connection.execute(
                "UPDATE texture_file_versions SET classification_status='confirmed', "
                "workflow_status='confirmed',notes='Confirmed original' "
                "WHERE classification='original'"
            )
            connection.executemany(
                """INSERT INTO texture_file_versions(
                       id,texture_id,local_path,local_path_key,source_kind,file_sha256,
                       available,classification,classification_status,workflow_status,notes)
                   VALUES(?,'target',?,?,'dump',?,0,'original','suggested','suggested',?)""",
                ((f"large-{index:05}", f"missing/{index}.png", f"missing/{index}.png",
                  "c" * 64, f"Individual note {index}") for index in range(10001)),
            )
        owner = object.__new__(TextureDatabaseApp)
        owner.root = self.root
        owner._active_sqlite_catalog = lambda: self.catalog
        owner._review_center_refresh_history_buttons = lambda: None
        owner.refresh = lambda: None
        owner._sqlite_undo_history = []
        owner._sqlite_redo_history = []
        self.review.bulk_review_async_callback = (
            lambda target, items, decision, **options:
                owner._start_local_version_suggestion_decision(
                    self.catalog, target, items, decision, **options,
                )
        )
        self.review.role_filter.set("original")
        self.review.status_filter.set("suggested")
        self.review._filter_changed()
        self.review.select_all_versions()
        self.wait_for(lambda: not self.review._classification_pending)
        self.assertIsNotNone(self.review._all_selection, self.review.status.get())
        self.assertGreater(self.review._all_selection.count, 10000)
        self.assertEqual(self.review._selected_version_ids, [])
        self.assertEqual(self.review._selected_versions, {})
        self.assertLessEqual(len(self.review.versions), self.review.page_size)
        return owner

    def test_filtered_select_all_over_10000_is_bounded_and_undoable(self):
        owner = self._large_filtered_selection()
        snapshot = self.review._all_selection
        with patch.object(self.catalog, "file_versions",
                      side_effect=AssertionError("Unbounded read")):
            self.review._navigate_page(1)
            self.assertIs(self.review._all_selection, snapshot)
            self.review.decide_suggestions("reject")
            self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("Completed reject", self.review.status.get())
        self.assertFalse(snapshot.filename.exists())
        self.assertEqual(self.catalog.connection.execute(
        "SELECT COUNT(*) FROM local_version_rejections WHERE version_id LIKE 'large-%'"
        ).fetchone()[0], 10001)
        self.assertEqual(self.catalog.connection.execute(
        "SELECT notes FROM texture_file_versions WHERE id='large-10000'"
        ).fetchone()[0], "Individual note 10000")
        token = owner._sqlite_undo_history[-1][2]["token"]
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        self.assertEqual(self.catalog.connection.execute(
        "SELECT COUNT(*) FROM local_version_rejections"
        ).fetchone()[0], 0)
        self.catalog.apply_catalog_undo_capture(token, undo=False)
        self.assertGreater(self.catalog.connection.execute(
        "SELECT COUNT(*) FROM local_version_rejections"
        ).fetchone()[0], 10000)

    def test_large_frozen_selection_rejects_stale_metadata_atomically(self):
        owner = self._large_filtered_selection()
        snapshot = self.review._all_selection
        with self.catalog.transaction() as connection:
            connection.execute(
                "UPDATE texture_file_versions SET notes='Changed after selection' "
                "WHERE id='large-10000'"
            )
        self.review.decide_suggestions("reject")
        self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("changed", self.review.status.get())
        self.assertEqual(owner._sqlite_undo_history, [])
        self.assertEqual(self.catalog.connection.execute(
        "SELECT COUNT(*) FROM local_version_rejections"
        ).fetchone()[0], 0)
        self.assertFalse(snapshot.filename.exists())

    def test_large_confirmation_cancellation_rolls_back_and_cleans_spools(self):
        owner = self._large_filtered_selection()
        snapshot = self.review._all_selection
        validate = SQLiteCatalog._validate_file_version_snapshot
        calls = []

        def cancel_during_write(catalog, *args):
            validate(catalog, *args)
            calls.append(1)
            if len(calls) == 20:
                self.review._classification_cancel_event.set()

        self.review.review_role.set("replacement")
        with patch.object(SQLiteCatalog, "_validate_file_version_snapshot", cancel_during_write):
            self.review.confirm_classification()
            self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("cancelled", self.review.status.get())
        self.assertEqual(owner._sqlite_undo_history, [])
        self.assertEqual(self.catalog.connection.execute(
        "SELECT COUNT(*) FROM texture_file_versions "
        "WHERE id LIKE 'large-%' AND classification_status='confirmed'"
        ).fetchone()[0], 0)
        self.assertFalse(snapshot.filename.exists())
        self.assertEqual(list(Path(self.directory.name).glob(".local-version-review-*")), [])

    def test_large_confirmation_freezes_membership_and_preserves_documentation(self):
        owner = self._large_filtered_selection()
        with self.catalog.transaction() as connection:
            connection.execute(
                """INSERT INTO texture_file_versions(
                       id,texture_id,local_path,local_path_key,source_kind,file_sha256,
                       available,classification,classification_status,workflow_status,notes)
                   VALUES('late','target','missing/late','missing/late','dump',?,
                          0,'original','suggested','suggested','Late note')""", ("d" * 64,),
            )
        self.review.review_role.set("replacement")
        self.review.confirm_classification()
        self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("Completed confirm", self.review.status.get())
        self.assertEqual(self.catalog.connection.execute(
            "SELECT COUNT(*) FROM texture_file_versions WHERE id LIKE 'large-%' "
            "AND classification='replacement' AND classification_status='confirmed'"
        ).fetchone()[0], 10001)
        self.assertEqual(self.catalog.connection.execute(
            "SELECT classification FROM texture_file_versions WHERE id='late'"
        ).fetchone()[0], "original")
        self.assertEqual(self.catalog.connection.execute(
            "SELECT COUNT(*) FROM texture_file_versions WHERE notes='Confirmed original' "
            "AND classification='original' AND classification_status='confirmed'"
        ).fetchone()[0], 1)
        self.assertEqual(self.catalog.connection.execute(
            "SELECT notes FROM texture_file_versions WHERE id='large-10000'"
        ).fetchone()[0], "Individual note 10000")
        token = owner._sqlite_undo_history[-1][2]["token"]
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        self.assertEqual(self.catalog.connection.execute(
            "SELECT classification FROM texture_file_versions WHERE id='large-10000'"
        ).fetchone()[0], "original")
        self.catalog.apply_catalog_undo_capture(token, undo=False)
        self.assertEqual(self.catalog.connection.execute(
            "SELECT classification FROM texture_file_versions WHERE id='large-10000'"
        ).fetchone()[0], "replacement")

    def test_selection_spool_creation_failure_and_dialog_close_are_clean(self):
        with patch("database.os.open", side_effect=PermissionError("Read-only directory")):
            self.review.role_filter.set("original")
            self.review._filter_changed()
            self.review.select_all_versions()
            self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("Read-only directory", self.review.status.get())
        self.assertEqual(list(Path(self.directory.name).glob(".local-version-review-*")), [])
        self.review.select_all_versions()
        self.wait_for(lambda: not self.review._classification_pending)
        selection = self.review._all_selection
        self.assertIsNotNone(selection)
        self.review.close()
        self.assertFalse(selection.filename.exists())

    def test_closing_during_filtered_capture_removes_private_spool(self):
        capture = SQLiteCatalog.capture_file_version_selection
        started = threading.Event()
        release = threading.Event()
        selections = []

        def delayed(catalog, *args, **options):
            selection = capture(catalog, *args, **options)
            selections.append(selection)
            started.set()
            release.wait(5)
            return selection

        self.review.role_filter.set("original")
        self.review._filter_changed()
        with patch.object(SQLiteCatalog, "capture_file_version_selection", delayed):
            self.review.select_all_versions()
            self.wait_for(started.is_set)
            self.review.close()
            release.set()
            self.review._selection_capture_thread.join(5)
            self.wait_for(lambda: not selections[0].filename.exists())
        self.assertEqual(list(Path(self.directory.name).glob(".local-version-review-*")), [])

    def _check_large_suggestion_decisions(self):
        owner = object.__new__(TextureDatabaseApp)
        owner.root = self.root
        owner._active_sqlite_catalog = lambda: self.catalog
        owner._review_center_refresh_history_buttons = lambda: None
        owner.refresh = lambda: None
        owner._sqlite_undo_history = []
        owner._sqlite_redo_history = []
        self.review.suggestion_decision_async_callback = (
            lambda target, items, decision, **options:
                owner._start_local_version_suggestion_decision(
                    self.catalog, target, items, decision, **options,
                )
        )
        with patch.object(
            self.catalog, "file_versions",
            side_effect=AssertionError("unbounded local-version read"),
        ):
            self.review.select_all_versions()
        selected = self.review._selected_ids()
        self.assertEqual(len(selected), 1005)
        for decision in ("reject", "reconsider"):
            self.review.decide_suggestions(decision)
            self.wait_for(lambda: not self.review._classification_pending)
            self.assertIn("rejected" if decision == "reject" else "reconsidered",
                          self.review.status.get().casefold())
            token = owner._sqlite_undo_history[-1][2]["token"]
            self.catalog.apply_catalog_undo_capture(token, undo=True)
            self.assertTrue(all(
                bool(v["rejections"]) == (decision != "reject")
                for v in self.catalog.file_versions("target")
            ))
            self.catalog.apply_catalog_undo_capture(token, undo=False)
            self.assertTrue(all(
                bool(v["rejections"]) == (decision == "reject")
                for v in self.catalog.file_versions("target")
            ))
            self.review.refresh()

    def test_suggestion_transaction_can_be_cancelled_without_blocking_tk(self):
        owner = object.__new__(TextureDatabaseApp)
        owner.root = self.root
        owner._active_sqlite_catalog = lambda: self.catalog
        owner._review_center_refresh_history_buttons = lambda: None
        owner.refresh = lambda: None
        self.review.suggestion_decision_async_callback = (
            lambda target, items, decision, **options:
                owner._start_local_version_suggestion_decision(
                    self.catalog, target, items, decision, **options,
                )
        )
        self.review.table.selection_set(list(self.review.versions))
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original = SQLiteCatalog.decide_file_version_suggestions

        def delayed(catalog, *args, **kwargs):
            result = original(catalog, *args, **kwargs)
            started.set()
            release.wait(5)
            return result

        with patch.object(SQLiteCatalog, "decide_file_version_suggestions", delayed):
            self.review.decide_suggestions("reject")
            self.wait_for(started.is_set)
            self.root.update()
            self.review.cancel_classification()
            release.set()
            self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("cancelled", self.review.status.get().casefold())
        self.assertFalse(owner._bulk_edit_active)
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))

    def test_closing_review_rolls_back_pending_suggestion_transaction(self):
        owner = object.__new__(TextureDatabaseApp)
        owner.root = self.root
        owner._active_sqlite_catalog = lambda: self.catalog
        owner._review_center_refresh_history_buttons = lambda: None
        owner.refresh = lambda: None
        self.review.suggestion_decision_async_callback = (
            lambda target, items, decision, **options:
                owner._start_local_version_suggestion_decision(
                    self.catalog, target, items, decision, **options,
                )
        )
        self.review.table.selection_set(list(self.review.versions))
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original = SQLiteCatalog.decide_file_version_suggestions

        def delayed(catalog, *args, **kwargs):
            result = original(catalog, *args, **kwargs)
            started.set()
            release.wait(5)
            return result

        with patch.object(SQLiteCatalog, "decide_file_version_suggestions", delayed):
            self.review.decide_suggestions("reject")
            self.wait_for(started.is_set)
            self.review.close()
            release.set()
            self.wait_for(lambda: not owner._bulk_edit_active)
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))
        self.assertFalse(getattr(owner, "_sqlite_undo_history", []))

    def test_suggestion_worker_stops_with_full_queue_on_teardown_or_catalog_switch(self):
        records = []
        for index in range(201):
            path = Path(self.directory.name) / "teardown" / f"{index:04}.png"
            path.parent.mkdir(exist_ok=True)
            content = f"teardown-{index}".encode()
            path.write_bytes(content)
            record = self.record(self.paths[0], "replacement")
            record.update(path=path, file_sha256=hashlib.sha256(content).hexdigest())
            records.append(("target", record))
        self.catalog.attach_file_versions(records)
        versions = self.catalog.file_versions("target")
        items = [
            {"version_id": version["id"], "expected": version,
             "verified_signature": self.catalog.verify_file_version_for_classification(version)}
            for version in versions
        ]
        for teardown in ("destroy", "switch"):
            with self.subTest(teardown=teardown):
                owner = object.__new__(TextureDatabaseApp)
                owner.root = tk.Toplevel(self.root)
                owner._active_sqlite_catalog = lambda: self.catalog
                owner._review_center_refresh_history_buttons = lambda: None
                owner.refresh = lambda: None
                finished = []
                owner._start_local_version_suggestion_decision(
                    self.catalog, "target", items, "reject",
                    cancel_event=threading.Event(), on_done=finished.append,
                )
                task = owner._sqlite_background_tasks[0]
                binding = task["destroy_binding"]
                self.assertIn(binding, owner.root.bind("<Destroy>"))
                deadline = time.monotonic() + 5
                while task["messages"].qsize() < 3 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(task["messages"].qsize(), 3)
                if teardown == "destroy":
                    owner.root.destroy()
                else:
                    owner._stop_sqlite_background_tasks(self.catalog.filename, wait=True)
                    owner._stop_sqlite_background_tasks(self.catalog.filename, wait=True)
                    self.assertNotIn(binding, owner.root.bind("<Destroy>"))
                task["thread"].join(timeout=5)
                self.assertFalse(task["thread"].is_alive())
                deadline = time.monotonic() + 5
                while task in owner._sqlite_background_tasks and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertNotIn(task, owner._sqlite_background_tasks)
                self.assertTrue(task["cancel_event"].is_set())
                self.assertFalse(owner._bulk_edit_active)
                self.root.update()
                self.assertEqual(finished, [])
                self.assertTrue(all(
                    not version["rejections"]
                    for version in self.catalog.file_versions("target")
                ))
                if teardown == "switch":
                    owner.root.destroy()

    def test_suggestion_cancellation_after_commit_keeps_success_and_undo(self):
        owner = object.__new__(TextureDatabaseApp)
        owner.root = self.root
        owner._active_sqlite_catalog = lambda: self.catalog
        owner._review_center_refresh_history_buttons = lambda: None
        owner.refresh = lambda: None
        owner._sqlite_undo_history = []
        owner._sqlite_redo_history = []
        self.review.suggestion_decision_async_callback = (
            lambda target, items, decision, **options:
                owner._start_local_version_suggestion_decision(
                    self.catalog, target, items, decision, **options,
                )
        )
        self.review.table.selection_set(list(self.review.versions))
        committed = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original_close = SQLiteCatalog.close

        def delayed_close(catalog):
            if threading.current_thread().name == "local-version-review":
                committed.set()
                release.wait(5)
            return original_close(catalog)

        with patch.object(SQLiteCatalog, "close", delayed_close):
            self.review.decide_suggestions("reject")
            self.wait_for(committed.is_set)
            self.review.cancel_classification()
            release.set()
            self.wait_for(lambda: not self.review._classification_pending)
        self.assertIn("rejected", self.review.status.get().casefold())
        self.assertTrue(all(v["rejections"] for v in self.catalog.file_versions("target")))
        token = owner._sqlite_undo_history[-1][2]["token"]
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))

    def test_application_close_cancels_active_version_review_and_waits(self):
        owner = object.__new__(TextureDatabaseApp)
        owner.root = self.root
        owner._bulk_edit_active = True
        cancellation = threading.Event()
        owner._sqlite_background_tasks = [{
            "kind": "local_version_suggestion", "cancel_event": cancellation,
            "closed": False,
        }]
        with patch("app.messagebox.showinfo") as info:
            owner.close()
        self.assertTrue(cancellation.is_set())
        self.assertTrue(self.root.winfo_exists())
        self.assertIn("wait for it to finish", info.call_args.args[1])

    def test_catalog_switch_keeps_live_worker_tracked_until_exit(self):
        owner = object.__new__(TextureDatabaseApp)
        owner.root = tk.Toplevel(self.root)
        owner._active_sqlite_catalog = lambda: self.catalog
        items = [
            {"version_id": version["id"], "expected": version,
             "verified_signature": self.catalog.verify_file_version_for_classification(version)}
            for version in self.catalog.file_versions("target")
        ]
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        original = SQLiteCatalog.decide_file_version_suggestions

        def delayed(catalog, *args, **kwargs):
            result = original(catalog, *args, **kwargs)
            started.set()
            release.wait(5)
            return result

        finished = []
        with patch.object(SQLiteCatalog, "decide_file_version_suggestions", delayed):
            owner._start_local_version_suggestion_decision(
                self.catalog, "target", items, "reject",
                cancel_event=threading.Event(), on_done=finished.append,
            )
            task = owner._sqlite_background_tasks[0]
            binding = task["destroy_binding"]
            self.wait_for(started.is_set)
            owner._stop_sqlite_background_tasks(self.catalog.filename)
            owner._stop_sqlite_background_tasks(self.catalog.filename)
            self.assertTrue(task["thread"].is_alive())
            self.assertIn(task, owner._sqlite_background_tasks)
            self.assertTrue(task["cancel_event"].is_set())
            self.assertFalse(owner._bulk_edit_active)
            self.assertIsNone(task["poll_after"])
            self.assertNotIn(binding, owner.root.bind("<Destroy>"))
            release.set()
            task["thread"].join(timeout=5)
        deadline = time.monotonic() + 5
        while task in owner._sqlite_background_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertNotIn(task, owner._sqlite_background_tasks)
        self.assertEqual(finished, [])
        self.assertTrue(all(not v["rejections"] for v in self.catalog.file_versions("target")))
        owner.root.destroy()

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

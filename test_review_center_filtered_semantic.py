import gc
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import app
from app import TextureCatalog, TextureDatabaseApp
from database import SQLiteCatalog, _path_key


class FilteredSemanticReviewTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name).resolve() / "scan"
        image = self.folder / "characters" / "original.png"
        image.parent.mkdir(parents=True)
        Image.new("RGB", (2, 2), "red").save(image)
        self.preferences = patch("app._read_workspace_preferences", return_value={})
        self.preferences.start()
        self.addCleanup(self.preferences.stop)
        self.write_preferences = patch("app._write_workspace_preferences")
        self.write_preferences.start()
        self.addCleanup(self.write_preferences.stop)
        self.root = app.tk.Tk()
        self.root.withdraw()
        self.window = TextureDatabaseApp(self.root)
        self.addCleanup(self.close_window)
        self.catalog = self.window.sqlite_catalog
        entry = TextureCatalog.scan_path_entry(image, self.folder, "SLUS-12345")
        texture_id = self.catalog.integrate_scanned_records([entry]).decisions[0].texture_id
        rows = [
            (f"bulk-{index:04}", texture_id,
             str(self.folder / "characters" / f"bulk-{index:04}.png"),
             _path_key(str(self.folder / "characters" / f"bulk-{index:04}.png")))
            for index in range(205)
        ]
        self.catalog.connection.executemany(
            "INSERT INTO texture_file_versions(id,texture_id,local_path,local_path_key) "
            "VALUES(?,?,?,?)", rows,
        )
        self.catalog.connection.commit()
        self.window._review_center_database = self.catalog
        self.window._review_center_filter.set("Folder category suggestions")
        self.window._review_center_semantic_root.set(str(self.folder))
        self.window._review_center_search.set("bulk-")
        self.window._review_center_filter_changed()
        self.wait_for(lambda: self.window._review_center_query_task is None)

    def close_window(self):
        self.window._cleanup_working_database()
        self.root.destroy()
        self.window = None
        self.root = None
        gc.collect()

    def wait_for(self, condition):
        deadline = time.monotonic() + 30
        while not condition() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.assertTrue(condition(), "background review did not finish")
        self.root.update()

    def count(self, rejected=False, query="bulk-"):
        return self.catalog.semantic_folder_suggestion_count(
            self.folder, query=query, rejected=rejected,
        )

    def invoke(self, button, answer=True):
        with patch("app.messagebox.askyesno", return_value=answer) as confirm, \
             patch("app.messagebox.showerror") as errors:
            button.invoke()
            self.wait_for(lambda: not self.window._bulk_edit_active)
            self.assertEqual(errors.call_count, 0)
            return confirm

    def test_all_pages_reject_reconsider_and_undo_redo(self):
        self.assertEqual(self.count(), 205)
        self.assertEqual(str(self.window._review_center_reject_filtered_button["state"]), "normal")
        confirm = self.invoke(self.window._review_center_reject_filtered_button)
        self.assertIn("205", confirm.call_args.args[1])
        self.assertIn("every page", confirm.call_args.args[1])
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.count(rejected=True), 205)
        self.assertEqual(self.count(query="original"), 1)
        token = self.window._sqlite_undo_history[-1][2]["token"]
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        self.assertEqual(self.count(), 205)
        self.catalog.apply_catalog_undo_capture(token, undo=False)
        self.assertEqual(self.count(rejected=True), 205)
        self.invoke(self.window._review_center_reconsider_filtered_button)
        self.assertEqual(self.count(), 205)
        self.assertEqual(self.count(rejected=True), 0)
        token = self.window._sqlite_undo_history[-1][2]["token"]
        self.catalog.apply_catalog_undo_capture(token, undo=True)
        self.assertEqual(self.count(rejected=True), 205)
        self.catalog.apply_catalog_undo_capture(token, undo=False)
        self.assertEqual(self.count(), 205)

    def test_confirmation_scope_changes_do_not_write(self):
        for field in ("root", "release", "filter", "search", "rules", "catalog", "mutation"):
            with self.subTest(field=field):
                def change_scope(*_args, **_kwargs):
                    if field == "root":
                        self.window._review_center_semantic_root.set("different")
                    elif field == "release":
                        self.window._review_center_release_id = "different"
                    elif field == "filter":
                        self.window._review_center_filter.set("Documentation gaps")
                    elif field == "search":
                        self.window._review_center_search.set("original")
                    elif field == "rules":
                        self.window._semantic_folder_rules.append({"folder": "different"})
                    elif field == "catalog":
                        self.window.sqlite_catalog = None
                    else:
                        self.catalog.connection.execute(
                            "UPDATE textures SET description='changed' WHERE id="
                            "(SELECT id FROM textures LIMIT 1)"
                        )
                        self.catalog.connection.commit()
                    return True

                with patch("app.messagebox.askyesno", side_effect=change_scope):
                    self.window._review_center_reject_filtered_button.invoke()
                    self.wait_for(lambda: not self.window._bulk_edit_active)
                self.window.sqlite_catalog = self.catalog
                self.window._review_center_semantic_root.set(str(self.folder))
                self.window._review_center_release_id = None
                self.window._review_center_filter.set("Folder category suggestions")
                self.window._review_center_search.set("bulk-")
                self.window._semantic_folder_rules = []
                self.assertEqual(self.count(), 205)
                self.assertEqual(self.count(rejected=True), 0)
                self.assertFalse(self.window._sqlite_undo_history)

    def test_scope_change_after_review_rolls_back_before_commit(self):
        original = SQLiteCatalog.review_filtered_semantic_folder_suggestions
        prepared = threading.Event()
        proceed = threading.Event()

        def pause_before_commit(catalog, root, **kwargs):
            result = original(catalog, root, **kwargs)
            prepared.set()
            if not proceed.wait(10):
                raise RuntimeError("test timed out waiting for scope change")
            return result

        with patch.object(SQLiteCatalog, "review_filtered_semantic_folder_suggestions",
                          pause_before_commit), \
             patch("app.messagebox.askyesno", return_value=True), \
             patch("app.messagebox.showerror") as errors:
            self.window._review_center_reject_filtered_button.invoke()
            try:
                self.wait_for(prepared.is_set)
                self.window._review_center_semantic_root.set("different")
            finally:
                proceed.set()
            self.wait_for(lambda: not self.window._bulk_edit_active)
            errors.assert_called_once()
        self.assertEqual(self.count(), 205)
        self.assertEqual(self.count(rejected=True), 0)
        self.assertFalse(self.window._sqlite_undo_history)

    def test_cancellation_rolls_back(self):
        original = SQLiteCatalog.review_filtered_semantic_folder_suggestions

        def cancel_during_review(catalog, root, **kwargs):
            callback = kwargs["progress_callback"]
            cancel = kwargs["cancel_event"]

            def progress(count):
                callback(count)
                if count == 201:
                    cancel.set()

            kwargs["progress_callback"] = progress
            return original(catalog, root, **kwargs)

        with patch.object(SQLiteCatalog, "review_filtered_semantic_folder_suggestions",
                          cancel_during_review):
            self.invoke(self.window._review_center_reject_filtered_button)
        self.assertEqual(self.count(), 205)
        self.assertEqual(self.count(rejected=True), 0)
        self.assertFalse(self.window._sqlite_undo_history)

    def test_exact_release_limits_all_filtered_actions(self):
        image = self.folder / "characters" / "bulk-other.png"
        Image.new("RGB", (2, 2), "blue").save(image)
        entry = TextureCatalog.scan_path_entry(image, self.folder, "SLUS-54321")
        other = self.catalog.integrate_scanned_records([entry]).decisions[0].texture_id
        other_release = self.catalog._record_by_id(other)["game_id"]
        first_release = self.catalog.connection.execute(
            "SELECT game_id FROM textures WHERE id != ?", (other,),
        ).fetchone()[0]
        self.window._review_center_release_id = first_release
        self.invoke(self.window._review_center_reject_filtered_button)
        self.assertEqual(self.catalog.semantic_folder_suggestion_count(
            self.folder, query="bulk-", release_id=first_release, rejected=True,
        ), 205)
        self.assertEqual(self.catalog.semantic_folder_suggestion_count(
            self.folder, query="bulk-", release_id=other_release,
        ), 1)
        self.invoke(self.window._review_center_reconsider_filtered_button)
        self.assertEqual(self.count(), 206)

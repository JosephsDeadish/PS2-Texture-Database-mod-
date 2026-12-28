import json
import unittest
import threading
import time
import queue
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

import app
from app import TextureCatalog, TextureDatabaseApp
from database import SQLiteCatalog


class ReviewCenterCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)
        self.catalog.import_records([
            {
                "id": texture_id, "game": "Example", "game_serial": "SLUS-12345",
                "file_name": f"{texture_id}.png", "pcsx2_identifier": texture_id,
                "pcsx2_identifier_explicit": True, "source_kind": "",
                "folder": "Dumps Not Organized/Characters",
                "description": f"Dumps Not Organized / Characters / {texture_id}",
            }
            for texture_id in ("alpha", "beta")
        ])
        self.window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        self.window._active_sqlite_catalog = Mock(return_value=self.catalog)
        self.window._review_center_database = self.catalog
        self.window._folder_classification_rules = []
        self.window.root = object()
        self.window.refresh = Mock()
        self.window._review_center_load_page = Mock()
        self.window._review_center_queue_status = Mock()
        self.window._push_sqlite_catalog_capture = Mock(side_effect=self.capture)
        self.tokens = []

    def capture(self, label, token):
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(token), 0)
        self.tokens.append(token)

    def rows(self):
        rows, total = self.window._review_center_page(
            self.catalog, "corrections", "", 50, 0,
        )
        self.assertEqual(total, 2)
        return rows

    def apply(self, action, rows, answer=True):
        with patch("app.messagebox") as dialogs:
            dialogs.askyesno.return_value = answer
            self.window._review_center_apply_correction(action, rows)
        return dialogs

    def test_paginated_search_batch_undo_and_redo_preserve_identity(self):
        searched, total = self.window._review_center_page(
            self.catalog, "corrections", "beta", 1, 0,
        )
        self.assertEqual(total, 1)
        self.assertEqual(searched[0]["id"], "beta")
        rows = self.rows()
        self.apply("description", rows)
        for texture_id in ("alpha", "beta"):
            record = self.catalog.get_texture(texture_id)
            self.assertEqual(record["metadata"]["description_origin"], "folder_filename_suggestion")
            self.assertEqual(record["pcsx2_identifier"], texture_id)
        self.catalog.apply_catalog_undo_capture(self.tokens[-1], undo=True)
        self.assertNotIn("description_origin", self.catalog.get_texture("alpha")["metadata"])
        self.catalog.apply_catalog_undo_capture(self.tokens[-1], undo=False)
        self.assertEqual(
            self.catalog.get_texture("beta")["metadata"]["description_origin"],
            "folder_filename_suggestion",
        )

    def test_stale_source_rolls_back_whole_batch(self):
        rows = self.rows()
        self.catalog.update_texture_fields("beta", {"source_kind": "replacement"})
        dialogs = self.apply("source", rows)
        dialogs.showerror.assert_called_once()
        self.assertEqual(self.catalog.get_texture("alpha")["source_kind"], "")
        self.assertEqual(self.catalog.get_texture("beta")["source_kind"], "replacement")
        self.assertEqual(self.tokens, [])

    def test_changed_folder_evidence_rejects_batch(self):
        rows = self.rows()
        self.catalog.connection.execute(
            "UPDATE textures SET folder=? WHERE id=?", ("Replacements", "beta"),
        )
        self.catalog.connection.commit()
        dialogs = self.apply("source", rows)
        dialogs.showerror.assert_called_once()
        self.assertEqual(self.catalog.get_texture("alpha")["source_kind"], "")
        self.assertEqual(self.tokens, [])

    def test_single_row_rechecks_folder_evidence_before_applying_source(self):
        row = self.rows()[0]
        self.window._review_center_selected_row = Mock(return_value=row)
        self.catalog.connection.execute(
            "UPDATE textures SET folder=? WHERE id=?", ("Replacements", row["id"]),
        )
        self.catalog.connection.commit()
        with patch("app.messagebox") as dialogs:
            dialogs.askyesno.return_value = True
            self.window._review_center_apply_correction("source")
        dialogs.showerror.assert_called_once()
        self.assertEqual(self.catalog.get_texture(row["id"])["source_kind"], "")
        self.assertEqual(self.tokens, [])

    def test_single_row_correction_still_records_undo(self):
        row = self.rows()[0]
        self.window._review_center_selected_row = Mock(return_value=row)
        with patch("app.messagebox.askyesno", return_value=True):
            self.window._review_center_apply_correction("source")
        self.assertEqual(self.catalog.get_texture(row["id"])["source_kind"], "dump")
        self.catalog.apply_catalog_undo_capture(self.tokens[-1], undo=True)
        self.assertEqual(self.catalog.get_texture(row["id"])["source_kind"], "")

    def test_mixed_ineligible_or_cancelled_selection_does_not_change_catalog(self):
        rows = self.rows()
        mixed = [rows[0], dict(rows[1], review_source="documentation")]
        dialogs = self.apply("source", mixed)
        dialogs.askyesno.assert_not_called()
        self.apply("source", rows, answer=False)
        self.assertEqual(self.catalog.get_texture("alpha")["source_kind"], "")
        self.assertEqual(self.tokens, [])

    def test_selection_enables_only_actions_supported_by_every_row(self):
        rows = self.rows()
        window = self.window
        window._review_center_table = Mock()
        window._review_center_rows = {"a": rows[0], "b": rows[1]}
        for name in (
            "_review_center_confirm_button", "_review_center_reject_button",
            "_review_center_mark_suggestion_button",
            "_review_center_use_folder_source_button",
            "_review_center_reject_correction_button", "_review_center_open_button",
            "_review_center_example_button",
            "_review_center_versions_button", "_review_center_document_selected_button",
            "_review_center_item_lod_button", "_review_center_assign_serial_button",
            "_review_center_relink_button", "_review_center_duplicate_button",
            "_review_center_conflict_button", "_review_center_reconsider_button",
            "_review_center_detail", "_review_center_preview",
            "_set_preview_canvas_text", "_cancel_thumbnail_requests",
        ):
            setattr(window, name, Mock())
        window._review_center_table.selection.return_value = ("a", "b")
        window._review_center_selection_changed()
        window._review_center_mark_suggestion_button.configure.assert_called_with(state="normal")
        window._review_center_use_folder_source_button.configure.assert_called_with(state="normal")
        window._review_center_reject_correction_button.configure.assert_called_with(
            state="normal"
        )
        self.assertIn("Selected: 2", window._review_center_detail.set.call_args.args[0])

        window._review_center_rows["b"] = dict(rows[1], review_source="documentation")
        window._review_center_selection_changed()
        window._review_center_mark_suggestion_button.configure.assert_called_with(state="disabled")
        window._review_center_use_folder_source_button.configure.assert_called_with(state="disabled")
        window._review_center_reject_correction_button.configure.assert_called_with(
            state="disabled"
        )
        window._review_center_table.selection.return_value = ()
        window._review_center_selection_changed()
        window._review_center_open_button.configure.assert_called_with(state="disabled")

        window._review_center_rows["a"] = dict(
            rows[0], review_source="image_content", status="suggested",
        )
        window._review_center_table.selection.return_value = ("a",)
        window._review_center_selection_changed()
        window._review_center_confirm_button.configure.assert_called_with(state="normal")
        window._review_center_reject_button.configure.assert_called_with(state="normal")

        window._review_center_rows["a"]["status"] = "rejected"
        window._review_center_selection_changed()
        window._review_center_confirm_button.configure.assert_called_with(state="disabled")
        window._review_center_reject_button.configure.assert_called_with(state="disabled")
        with patch("app.messagebox.askyesno") as confirm:
            window._review_center_apply_semantic_decision("confirm")
        confirm.assert_not_called()

    def test_version_availability_counts_use_bounded_target_scoped_queries(self):
        self.catalog.connection.executemany(
            """INSERT INTO texture_file_versions(
                   id,texture_id,local_path,local_path_key,available
               ) VALUES(?,?,?,?,?)""",
            [
                (f"version-{i:04}", "alpha", f"path-{i}", f"path-{i}", i % 3 != 0)
                for i in range(800)
            ] + [("other", "beta", "other-path", "other-path", 1)],
        )
        statements = []
        self.catalog.connection.set_trace_callback(statements.append)
        try:
            with patch.object(
                self.catalog, "_file_available",
                side_effect=lambda path: int(path.split("-")[-1]) % 5 != 0,
            ) as check:
                total, available = self.catalog.file_version_availability_counts("alpha")
        finally:
            self.catalog.connection.set_trace_callback(None)
        self.assertEqual(total, 800)
        self.assertEqual(available, sum(i % 3 != 0 and i % 5 != 0 for i in range(800)))
        self.assertEqual(check.call_count, sum(i % 3 != 0 for i in range(800)))
        self.assertEqual(self.catalog.file_version_availability_counts("unknown"), (0, 0))
        queries = [sql for sql in statements if "SELECT id,local_path" in sql]
        self.assertGreater(len(queries), 1)
        for query in queries:
            self.assertIn("LIMIT 256", query)
            plan = self.catalog.connection.execute("EXPLAIN QUERY PLAN " + query)
            details = [row[3] for row in plan]
            self.assertTrue(any("texture_file_versions_texture_idx" in d for d in details))
            self.assertFalse(any("TEMP B-TREE" in d for d in details))

    def test_missing_image_detail_uses_live_counts_without_loading_versions(self):
        window = self.window
        window._review_center_table = Mock()
        window._review_center_table.selection.return_value = ("selected",)
        for name in (
            "_review_center_confirm_button", "_review_center_reject_button",
            "_review_center_mark_suggestion_button", "_review_center_use_folder_source_button",
            "_review_center_reject_correction_button", "_review_center_open_button",
            "_review_center_example_button", "_review_center_versions_button",
            "_review_center_document_selected_button", "_review_center_item_lod_button",
            "_review_center_assign_serial_button", "_review_center_relink_button",
            "_review_center_duplicate_button", "_review_center_conflict_button",
            "_review_center_reconsider_button", "_review_center_detail",
            "_review_center_preview", "_set_preview_canvas_text",
            "_cancel_thumbnail_requests",
        ):
            setattr(window, name, Mock())
        with patch.object(self.catalog, "file_versions", side_effect=AssertionError), \
             patch.object(self.catalog, "file_version_availability_counts") as counts, \
             patch.object(window, "_review_center_run_reader") as run_reader:
            for source, result, text in (
                ("missing_image", (800, 0), "800 saved"),
                ("missing_image", (800, 7), "7 alternate local version"),
                ("no_local_versions", (800, 0), "800 saved"),
                ("alternate_versions", (800, 7), "7 alternative version"),
            ):
                with self.subTest(source=source, result=result):
                    window._review_center_rows = {"selected": {
                        "id": "alpha", "review_source": source, "review_kind": source,
                    }}
                    counts.return_value = result
                    window._review_center_selection_changed()
                    self.assertIn("Checking local versions",
                                  window._review_center_detail.set.call_args.args[0])
                    counts.assert_not_called()
                    operation, finished = run_reader.call_args.args[2:4]
                    finished(operation(self.catalog), None)
                    counts.assert_called_with(
                        "alpha", cancel_event=run_reader.call_args.kwargs["cancel_event"],
                    )
                    self.assertIn(text, window._review_center_detail.set.call_args.args[0])
                    counts.reset_mock()
            old_finished = run_reader.call_args.args[3]
            window._review_center_rows["selected"] = {
                "id": "beta", "review_source": "documentation",
            }
            window._review_center_detail.set.reset_mock()
            old_finished((800, 7), None)
            window._review_center_detail.set.assert_not_called()

    def test_version_availability_counts_respect_stored_and_live_file_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "available.png"
            path.write_bytes(b"image")
            missing = Path(directory) / "missing.png"
            self.catalog.connection.executemany(
                """INSERT INTO texture_file_versions(
                       id,texture_id,local_path,local_path_key,available
                   ) VALUES(?,?,?,?,?)""",
                [
                    ("live", "alpha", str(path), "live", 1),
                    ("stale", "alpha", str(missing), "stale", 1),
                    ("disabled", "alpha", str(path), "disabled", 0),
                ],
            )
            self.assertEqual(self.catalog.file_version_availability_counts("alpha"), (3, 1))
            path.unlink()
            self.assertEqual(self.catalog.file_version_availability_counts("alpha"), (3, 0))
            cancellation = threading.Event()
            cancellation.set()
            with self.assertRaises(InterruptedError):
                self.catalog.file_version_availability_counts(
                    "alpha", cancel_event=cancellation,
                )

    def test_review_center_explains_visual_example_and_opens_exact_release_record(self):
        category_id = self.catalog.add_category("Characters")
        self.catalog.set_texture_category("beta", category_id)
        target = self.catalog.get_texture("alpha")
        window = self.window
        window._review_center_rows = {
            "candidate": {
                **target,
                "id": "alpha",
                "review_source": "image_content",
                "review_kind": "Image category",
                "category_id": category_id,
                "category_name": "Characters",
                "confidence": 0.6,
                "evidence": ["Similar structure in this release"],
                "status": "suggested",
                "visual_matches": [{
                    "texture_id": "beta", "pcsx2_identifier": "beta",
                    "file_name": "beta.png", "image_role": "original",
                    "match_score": 0.72,
                    "evidence": "Exact decoded pixels match a confirmed example.",
                }],
            }
        }
        window._review_center_table = Mock()
        window._review_center_table.selection.return_value = ("candidate",)
        for name in (
            "_review_center_confirm_button", "_review_center_reject_button",
            "_review_center_mark_suggestion_button", "_review_center_use_folder_source_button",
            "_review_center_reject_correction_button", "_review_center_open_button",
            "_review_center_example_button", "_review_center_versions_button",
            "_review_center_document_selected_button", "_review_center_item_lod_button",
            "_review_center_assign_serial_button", "_review_center_relink_button",
            "_review_center_duplicate_button", "_review_center_conflict_button",
            "_review_center_reconsider_button", "_review_center_detail",
            "_review_center_preview", "_set_preview_canvas_text",
            "_cancel_thumbnail_requests",
        ):
            setattr(window, name, Mock())
        window._review_center_selection_changed()

        details = window._review_center_detail.set.call_args.args[0]
        self.assertIn("Confirmed same-release visual example", details)
        self.assertIn("target beta", details)
        self.assertIn("0.720 visual match score", details)
        window._review_center_example_button.configure.assert_any_call(state="normal")

        window._review_center_navigate_texture = Mock()
        window._review_center_selected_row = Mock(
            return_value=window._review_center_rows["candidate"],
        )
        window._review_center_open_visual_example()
        window._review_center_navigate_texture.assert_called_once_with("beta")

    def test_changed_rules_and_catalog_reject_stale_selection(self):
        rows = self.rows()
        self.window._folder_classification_rules = [
            {"name": "Dumps Not Organized", "source_kind": "replacement"},
        ]
        dialogs = self.apply("source", rows)
        dialogs.showerror.assert_called_once()
        self.assertEqual(self.catalog.get_texture("alpha")["source_kind"], "")
        self.window._review_center_database = object()
        dialogs = self.apply("source", rows)
        dialogs.askyesno.assert_not_called()
        self.assertEqual(self.tokens, [])

    def test_source_batch_keeps_confirmed_file_version_classification(self):
        self.catalog.connection.execute(
            "UPDATE textures SET local_path_key='local.png' WHERE id='alpha'"
        )
        self.catalog.connection.execute(
            """INSERT INTO texture_file_versions
               (id, texture_id, local_path, local_path_key, classification,
                classification_status)
               VALUES ('version', 'alpha', 'local.png', 'local.png',
                       'replacement', 'confirmed')"""
        )
        self.catalog.connection.commit()
        self.apply("source", self.rows())
        self.assertEqual(self.catalog.get_texture("alpha")["source_kind"], "dump")
        version = self.catalog.connection.execute(
            "SELECT classification, classification_status FROM texture_file_versions WHERE id='version'"
        ).fetchone()
        self.assertEqual(tuple(version), ("replacement", "confirmed"))
        self.catalog.apply_catalog_undo_capture(self.tokens[-1], undo=True)
        self.assertEqual(self.catalog.get_texture("alpha")["source_kind"], "")
        self.catalog.apply_catalog_undo_capture(self.tokens[-1], undo=False)
        self.assertEqual(self.catalog.get_texture("alpha")["source_kind"], "dump")

    def test_cancelled_source_batch_rolls_back_after_progress(self):
        cancellation = threading.Event()
        decisions = [
            {"texture_id": item["id"], "source_kind": "dump", "expected_source_kind": ""}
            for item in self.rows()
        ]
        progress = []

        def cancel_after_first(count):
            progress.append(count)
            cancellation.set()

        with self.assertRaises(InterruptedError):
            self.catalog.apply_catalog_corrections(
                decisions, cancel_event=cancellation,
                progress_callback=cancel_after_first,
            )
        self.assertEqual(progress, [1])
        self.assertEqual(self.catalog.get_texture("alpha")["source_kind"], "")
        self.assertEqual(self.catalog.get_texture("beta")["source_kind"], "")

    def test_cancelled_rejection_batch_does_not_save_exceptions(self):
        cancellation = threading.Event()
        decisions = [
            {
                "texture_id": row["id"],
                "evidence_signatures": {
                    "description": row["description_evidence_signature"],
                    "source": row["source_evidence_signature"],
                },
            }
            for row in self.rows()
        ]
        with self.assertRaises(InterruptedError):
            self.catalog.reject_catalog_corrections(
                decisions, cancel_event=cancellation,
                progress_callback=lambda _count: cancellation.set(),
            )
        count = self.catalog.connection.execute(
            "SELECT count(*) FROM catalog_correction_exceptions"
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_missing_serial_and_missing_image_queues_are_independently_paged(self):
        self.catalog.import_records([
            {
                "id": "missing-serial", "game": "Unknown release",
                "file_name": "missing.png", "pcsx2_identifier": "missing",
                "path": "/not-present/review-center-missing.png",
            },
        ])
        rows, total = self.window._review_center_page(
            self.catalog, "missing_serial", "", 1, 0,
        )
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["id"], "missing-serial")
        self.assertEqual(rows[0]["review_kind"], "Missing game serial")
        rows, total = self.window._review_center_page(
            self.catalog, "missing_image", "missing", 1, 0,
        )
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["id"], "missing-serial")
        self.assertEqual(rows[0]["review_kind"], "Missing local image")

    def test_document_selected_uses_only_distinct_queue_textures(self):
        self.window.open_quick_documentation = Mock()
        self.window._review_center_selected_rows = Mock(return_value=[
            {"id": "alpha"}, {"id": "alpha"}, {"id": "beta"},
        ])
        self.window._review_center_document_selected()
        self.window.open_quick_documentation.assert_called_once_with(
            texture_ids=["alpha", "beta"],
        )
        self.window._review_center_database = object()
        self.window._review_center_document_selected()
        self.window.open_quick_documentation.assert_called_once()

    def add_image_suggestions(self):
        category = self.catalog.add_category("Review category")
        with self.catalog.transaction() as connection:
            for texture_id in ("alpha", "beta"):
                connection.execute(
                    """INSERT INTO texture_image_content_suggestions(
                           texture_id,category_id,confidence,evidence_json,status,details_json
                       ) VALUES(?,?,?,'["Pattern evidence"]','suggested','{}')""",
                    (texture_id, category, 0.6),
                )
        return category

    def image_decision(self, rows, decision):
        self.window._review_center_selected_rows = Mock(return_value=rows)
        self.window._review_center_semantic_cursor_stack = [None]
        self.window._review_center_semantic_next_cursor = None
        with patch("app.messagebox") as dialogs:
            dialogs.askyesno.return_value = True
            self.window._review_center_apply_semantic_decision(decision)
        return dialogs

    def test_rejected_image_suggestions_are_visible_and_cannot_be_confirmed(self):
        self.add_image_suggestions()
        rows, total = self.window._review_center_page(
            self.catalog, "image_content", "alpha", 1, 0,
        )
        self.assertEqual(total, 1)
        self.image_decision(rows, "reject")
        rejected, total = self.window._review_center_page(
            self.catalog, "image_rejected", "alpha", 1, 0,
        )
        self.assertEqual(total, 1)
        self.assertEqual(rejected[0]["status"], "rejected")
        self.image_decision(rejected, "confirm")
        self.assertEqual(self.catalog.image_content_suggestions("alpha")[0]["status"],
                         "rejected")
        self.catalog.apply_catalog_undo_capture(self.tokens[-1], undo=True)
        self.assertEqual(self.catalog.image_content_suggestions("alpha")[0]["status"],
                         "suggested")
        self.catalog.apply_catalog_undo_capture(self.tokens[-1], undo=False)
        self.assertEqual(self.catalog.image_content_suggestions("alpha")[0]["status"],
                         "rejected")

    def test_changed_image_evidence_rolls_back_whole_batch(self):
        category = self.add_image_suggestions()
        rows, total = self.window._review_center_page(
            self.catalog, "image_content", "", 50, 0,
        )
        self.assertEqual(total, 2)
        with self.catalog.transaction() as connection:
            connection.execute(
                """UPDATE texture_image_content_suggestions SET evidence_json=?
                   WHERE texture_id=? AND category_id=?""",
                ('["New evidence"]', "beta", category),
            )
        dialogs = self.image_decision(rows, "confirm")
        dialogs.showerror.assert_called_once()
        self.assertEqual(self.tokens, [])
        self.assertEqual(self.catalog.image_content_suggestions("alpha")[0]["status"],
                         "suggested")
        self.assertEqual(self.catalog.connection.execute(
            "SELECT COUNT(*) FROM texture_categories",
        ).fetchone()[0], 0)

    def test_version_review_decision_uses_catalog_undo_and_redo(self):
        self.catalog.attach_file_versions([(
            "alpha", {
                "id": "alpha", "game": "Example", "game_serial": "SLUS-12345",
                "file_name": "alpha.png", "pcsx2_identifier": "alpha",
                "path": "/not-present/alpha.png", "source_kind": "replacement",
            },
        )])
        version = self.catalog.file_versions("alpha")[0]
        self.window._review_center_selected_row = Mock(return_value={"id": "alpha"})
        self.window._review_center_refresh_history_buttons = Mock()
        with patch("app.FileVersionReviewWindow") as review:
            self.window._review_center_open_versions()
        callback = review.call_args.kwargs["classification_callback"]
        callback(
            "alpha", version["id"], expected=version, verified_signature=None,
            classification="replacement", dump_organization="unknown",
            replacement_location="backup",
        )
        self.assertEqual(self.catalog.file_versions("alpha")[0]["replacement_location"], "backup")
        self.catalog.apply_catalog_undo_capture(self.tokens[-1], undo=True)
        self.assertEqual(
            self.catalog.file_versions("alpha")[0]["classification_status"],
            version["classification_status"],
        )
        self.catalog.apply_catalog_undo_capture(self.tokens[-1], undo=False)
        self.assertEqual(self.catalog.file_versions("alpha")[0]["replacement_location"], "backup")
        self.window._active_sqlite_catalog = Mock(return_value=object())
        with self.assertRaisesRegex(ValueError, "active catalog changed"):
            callback(
                "alpha", version["id"], expected=version, verified_signature=None,
                classification="replacement",
            )


class ReviewCenterCorrectionGuiTests(unittest.TestCase):
    def test_missing_image_count_runs_off_ui_thread_and_ignores_stale_selection(self):
        with patch("app._read_workspace_preferences", return_value={}), \
             patch("app._write_workspace_preferences"):
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display unavailable: {error}")
            window = None
            release = threading.Event()
            started = threading.Event()
            thread_ids = []
            try:
                root.withdraw()
                window = TextureDatabaseApp(root)
                catalog = window.sqlite_catalog
                catalog.import_records([{
                    "id": "alpha", "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": "alpha.png",
                }])
                row = {"id": "alpha", "review_source": "missing_image",
                       "review_kind": "Missing image"}
                selected = [row]
                window._review_center_selected_row = lambda: selected[0] if selected else None
                window._review_center_selected_rows = lambda: list(selected)

                def slow_count(_reader, _texture_id, *, cancel_event):
                    thread_ids.append(threading.get_ident())
                    started.set()
                    release.wait(5)
                    return (800, 7)

                with patch.object(SQLiteCatalog, "file_version_availability_counts", slow_count):
                    window._review_center_selection_changed()
                    self.assertTrue(started.wait(5))
                    self.assertNotEqual(thread_ids[0], threading.get_ident())
                    heartbeat = []
                    root.after(0, lambda: heartbeat.append(True))
                    root.update()
                    self.assertEqual(heartbeat, [True])
                    self.assertIn("Checking local versions", window._review_center_detail.get())
                    release.set()
                    deadline = time.monotonic() + 5
                    while ("7 alternate" not in window._review_center_detail.get()
                           and time.monotonic() < deadline):
                        root.update()
                        time.sleep(0.01)
                    self.assertIn("7 alternate", window._review_center_detail.get())
                    release.clear()
                    started.clear()
                    window._review_center_selection_changed()
                    self.assertTrue(started.wait(5))
                    selected.clear()
                    task = window._review_center_detail_task
                    window._review_center_selection_changed()
                    self.assertTrue(task["cancel_event"].is_set())
                    release.set()
                    deadline = time.monotonic() + 5
                    while task["thread"].is_alive() and time.monotonic() < deadline:
                        root.update()
                        time.sleep(0.01)
                    root.update()
                    self.assertNotIn("7 alternate", window._review_center_detail.get())
            finally:
                release.set()
                if window is not None:
                    window._cleanup_working_database()
                root.destroy()

    def test_background_rejection_is_persistent_and_undoable(self):
        with patch("app._read_workspace_preferences", return_value={}), \
             patch("app._write_workspace_preferences"):
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display unavailable: {error}")
            window = None
            try:
                root.withdraw()
                window = TextureDatabaseApp(root)
                catalog = window.sqlite_catalog
                catalog.import_records([{
                    "id": "alpha", "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": "alpha.png", "source_kind": "",
                    "folder": "Dumps Not Organized/Characters",
                    "description": "Dumps Not Organized / Characters / alpha",
                }])
                rows, _ = window._review_center_page(
                    catalog, "corrections", "", 50, 0,
                )
                window._review_center_database = catalog
                with patch("app.messagebox.askyesno", return_value=True), \
                     patch.object(window, "refresh"), \
                     patch.object(window, "_review_center_load_page"):
                    window._review_center_apply_correction("reject", rows)
                    deadline = time.monotonic() + 10
                    while window._bulk_edit_active and time.monotonic() < deadline:
                        root.update()
                        time.sleep(0.01)
                    self.assertFalse(window._bulk_edit_active)
                count = lambda: catalog.connection.execute(
                    "SELECT count(*) FROM catalog_correction_exceptions"
                ).fetchone()[0]
                self.assertEqual(count(), 2)
                token = window._sqlite_undo_history[-1][2]["token"]
                catalog.apply_catalog_undo_capture(token, undo=True)
                self.assertEqual(count(), 0)
                catalog.apply_catalog_undo_capture(token, undo=False)
                self.assertEqual(count(), 2)
            finally:
                if window is not None:
                    window._cleanup_working_database()
                root.destroy()

    def test_queue_shows_rejection_and_documents_selected_texture(self):
        with patch("app._read_workspace_preferences", return_value={}), \
             patch("app._write_workspace_preferences"):
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display unavailable: {error}")
            window = None
            try:
                root.withdraw()
                window = TextureDatabaseApp(root)
                catalog = window.sqlite_catalog
                catalog.import_records([{
                    "id": "review-image", "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": "review.png", "pcsx2_identifier": "review",
                }])
                category = catalog.add_category("Review category")
                with catalog.transaction() as connection:
                    connection.execute(
                        """INSERT INTO texture_image_content_suggestions(
                               texture_id,category_id,confidence,evidence_json,status,details_json
                           ) VALUES(?,?,?,'["Pattern evidence"]','rejected','{}')""",
                        ("review-image", category, 0.6),
                    )
                rows, total = window._review_center_page(
                    catalog, "image_rejected", "", 50, 0,
                )
                window._review_center_display_page(catalog, rows, total, 50)
                window._review_center_table.selection_set(
                    window._review_center_table.get_children(),
                )
                window._review_center_selection_changed()
                self.assertIn("Decision: rejected", window._review_center_detail.get())
                self.assertEqual(str(window._review_center_reject_button["state"]), "disabled")
                self.assertEqual(str(window._review_center_confirm_button["state"]), "disabled")
                self.assertIn("image may have changed", window._review_center_detail.get())
                with patch.object(window, "open_quick_documentation") as document:
                    window._review_center_document_selected_button.invoke()
                document.assert_called_once_with(texture_ids=["review-image"])
                self.assertEqual(
                    catalog.image_content_suggestions("review-image")[0]["status"],
                    "rejected",
                )
            finally:
                if window is not None:
                    window._cleanup_working_database()
                root.destroy()

    def test_visual_example_action_renders_and_opens_confirmed_reference(self):
        with patch("app._read_workspace_preferences", return_value={}), \
             patch("app._write_workspace_preferences"):
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display unavailable: {error}")
            window = None
            try:
                root.withdraw()
                window = TextureDatabaseApp(root)
                catalog = window.sqlite_catalog
                catalog.import_records([
                    {
                        "id": texture_id, "game": "Example",
                        "game_serial": "SLUS-12345", "file_name": f"{texture_id}.png",
                        "pcsx2_identifier": texture_id,
                        "pcsx2_identifier_explicit": True,
                    }
                    for texture_id in ("visual-candidate", "confirmed-example")
                ])
                category = catalog.add_category("Visual example category")
                catalog.set_texture_category("confirmed-example", category)
                match = {
                    "texture_id": "confirmed-example",
                    "pcsx2_identifier": "confirmed-example",
                    "file_name": "confirmed-example.png",
                    "image_role": "original", "match_score": 0.72,
                    "evidence": "Similar pattern in this release",
                }
                with catalog.transaction() as connection:
                    connection.execute(
                        """INSERT INTO texture_image_content_suggestions(
                               texture_id,category_id,confidence,evidence_json,status,details_json
                           ) VALUES(?,?,?,'["Similar pattern"]','suggested',?)""",
                        (
                            "visual-candidate", category, 0.72,
                            json.dumps({
                                "fingerprint_signature": "test-signature",
                                "visual_matches": [match],
                            }),
                        ),
                    )
                rows, total = window._review_center_page(
                    catalog, "image_content", "", 50, 0,
                )
                window._review_center_display_page(catalog, rows, total, 50)
                window._review_center_table.selection_set(
                    window._review_center_table.get_children(),
                )
                window._review_center_selection_changed()

                self.assertIn(
                    "Confirmed same-release visual example",
                    window._review_center_detail.get(),
                )
                self.assertIn(
                    "0.720 visual match score", window._review_center_detail.get(),
                )
                self.assertEqual(
                    str(window._review_center_example_button["state"]), "normal",
                )
                with patch.object(window, "open_texture_by_id") as open_texture:
                    window._review_center_example_button.invoke()
                open_texture.assert_called_once_with("confirmed-example")
                root.deiconify()
                window._open_review_center()
                for theme in ("light", "dark"):
                    window.dark_mode.set(theme == "dark")
                    window._apply_theme()
                    for geometry in ("900x650", "1280x720", "1920x1080"):
                        root.geometry(geometry)
                        root.update()
                        outer = window._review_center_details_canvas.master
                        body = outer.master
                        expected_row = 1 if body.winfo_width() < 600 else 0
                        self.assertEqual(int(outer.grid_info()["row"]), expected_row)
                        self.assertLessEqual(
                            outer.winfo_x() + outer.winfo_width(), body.winfo_width(),
                            (geometry, outer.grid_info(), outer.winfo_reqwidth(),
                             body.winfo_reqwidth(), [(str(child), child.winfo_reqwidth())
                                                    for child in outer.winfo_children()]),
                        )
                window._review_center_table.selection_remove(
                    window._review_center_table.get_children(),
                )
                window._review_center_selection_changed()
                self.assertEqual(
                    str(window._review_center_example_button["state"]), "disabled",
                )
            finally:
                if window is not None:
                    window._cleanup_working_database()
                root.destroy()

    def test_selected_corrections_can_be_applied_from_workspace_buttons(self):
        with patch("app._read_workspace_preferences", return_value={}), \
             patch("app._write_workspace_preferences"):
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display unavailable: {error}")
            window = None
            try:
                root.withdraw()
                window = TextureDatabaseApp(root)
                catalog = window.sqlite_catalog
                catalog.import_records([
                    {
                        "id": texture_id, "game": "Example", "game_serial": "SLUS-12345",
                        "file_name": f"{texture_id}.png", "source_kind": "",
                        "folder": "Dumps Not Organized/Characters",
                        "description": f"Dumps Not Organized / Characters / {texture_id}",
                    }
                    for texture_id in ("alpha", "beta")
                ])
                catalog.connection.execute(
                    "UPDATE textures SET local_path_key='local.png' WHERE id='alpha'"
                )
                catalog.connection.execute(
                    """INSERT INTO texture_file_versions
                       (id, texture_id, local_path, local_path_key, classification,
                        classification_status)
                       VALUES ('version', 'alpha', 'local.png', 'local.png',
                               'replacement', 'confirmed')"""
                )
                catalog.connection.commit()
                rows, total = window._review_center_page(
                    catalog, "corrections", "", 50, 0,
                )
                window._review_center_display_page(catalog, rows, total, 50)
                table = window._review_center_table
                table.selection_set(table.get_children())
                window._review_center_selection_changed()
                self.assertEqual(
                    str(window._review_center_use_folder_source_button["state"]), "normal"
                )
                with patch("app.messagebox.askyesno", return_value=True), \
                     patch.object(window, "refresh"), \
                     patch.object(window, "_review_center_load_page"):
                    window._review_center_use_folder_source_button.invoke()
                    self.assertTrue(window._bulk_edit_active)
                    heartbeat = []
                    root.after(0, lambda: heartbeat.append(True))
                    deadline = time.monotonic() + 10
                    while window._bulk_edit_active and time.monotonic() < deadline:
                        root.update()
                        time.sleep(0.01)
                    self.assertFalse(window._bulk_edit_active)
                    self.assertTrue(heartbeat)
                self.assertEqual(catalog.get_texture("alpha")["source_kind"], "dump")
                self.assertEqual(catalog.get_texture("beta")["source_kind"], "dump")
                version = catalog.connection.execute(
                    "SELECT classification,classification_status "
                    "FROM texture_file_versions WHERE id='version'"
                ).fetchone()
                self.assertEqual(tuple(version), ("replacement", "confirmed"))
                self.assertTrue(window._sqlite_undo_history)
                token = window._sqlite_undo_history[-1][2]["token"]
                catalog.apply_catalog_undo_capture(token, undo=True)
                self.assertEqual(catalog.get_texture("alpha")["source_kind"], "")
                catalog.apply_catalog_undo_capture(token, undo=False)
                self.assertEqual(catalog.get_texture("alpha")["source_kind"], "dump")
            finally:
                if window is not None:
                    window._cleanup_working_database()
                root.destroy()


class ReviewCorrectionWorkerTests(unittest.TestCase):
    def test_worker_rechecks_folder_evidence_before_changing_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            filename = str(Path(temporary) / "catalog.sqlite")
            catalog = SQLiteCatalog(filename)
            try:
                catalog.import_records([
                    {
                        "id": texture_id, "game": "Example", "game_serial": "SLUS-12345",
                        "file_name": f"{texture_id}.png", "source_kind": "",
                        "folder": "Dumps Not Organized/Characters",
                    }
                    for texture_id in ("alpha", "beta")
                ])
                rows, _ = catalog.catalog_correction_page(limit=50)
                decisions = [
                    {"texture_id": row["id"], "source_kind": row["suggested_source_kind"],
                     "expected_source_kind": ""}
                    for row in rows
                ]
                catalog.connection.execute(
                    "UPDATE textures SET folder='Replacements' WHERE id='beta'"
                )
                catalog.connection.commit()
                messages = queue.Queue()
                TextureDatabaseApp._review_correction_worker_run(
                    filename, "source", rows, decisions, [], threading.Event(),
                    threading.Event(), messages, queue.Queue(),
                )
                result = messages.get_nowait()
                self.assertEqual(result[0], "done")
                self.assertIsInstance(result[3], ValueError)
                self.assertEqual(catalog.get_texture("alpha")["source_kind"], "")
                self.assertEqual(catalog.get_texture("beta")["source_kind"], "")
            finally:
                catalog.close()

    def test_classification_worker_streams_corrected_semantic_decision_for_undo(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "scanned"
            source = root / "Characters" / "Sly" / "hero.png"
            source.parent.mkdir(parents=True)
            Image.new("RGB", (2, 2), "red").save(source)
            filename = str(Path(temporary) / "catalog.sqlite")
            catalog = SQLiteCatalog(filename)
            try:
                catalog.integrate_scanned_records([
                    TextureCatalog.scan_path_entry(source, root, "SCUS-97464")
                ])
                suggestions, _ = catalog.semantic_folder_suggestions_page(root)
                item = next(
                    row for row in suggestions
                    if row["category_id"] == "builtin:characters"
                )
                corrected = {
                    **item,
                    "category_id": "builtin:objects",
                    "rejected_category_id": "builtin:characters",
                }
                catalog._ensure_catalog_undo_capture()
                messages = queue.Queue(maxsize=3)
                progress = queue.Queue(maxsize=1)
                ready = threading.Event()
                worker = threading.Thread(
                    target=TextureDatabaseApp._review_classification_worker_run,
                    args=(
                        filename, "semantic", "confirm", [corrected],
                        {"root": str(root), "cursor": None, "limit": 100,
                         "rules": (), "query": ""},
                        threading.Event(), ready, messages, progress,
                    ),
                    daemon=True,
                )
                worker.start()
                token = ""
                completed = None
                while completed is None:
                    message = messages.get(timeout=10)
                    if message[0] == "capture":
                        token = message[1]
                        catalog.connection.executemany(
                            """INSERT INTO temp.gui_catalog_undo_rows(
                                   token,table_name,key_json,before_json,after_json
                               ) VALUES(?,?,?,?,?)""",
                            ((token, *row) for row in message[2]),
                        )
                        catalog.connection.commit()
                    elif message[0] == "prepared":
                        token = message[1]
                        ready.set()
                    else:
                        completed = message
                worker.join(timeout=10)
                self.assertFalse(worker.is_alive())
                self.assertIsNone(completed[3])
                self.assertGreater(completed[2], 0)
                self.assertGreater(catalog.connection.execute(
                    "SELECT COUNT(*) FROM temp.gui_catalog_undo_rows WHERE token=?",
                    (token,),
                ).fetchone()[0], 0)
                texture_id = item["texture_id"]
                self.assertTrue(catalog.connection.execute(
                    """SELECT 1 FROM texture_categories
                       WHERE texture_id=? AND category_id='builtin:objects'
                         AND confirmation_status='confirmed'""",
                    (texture_id,),
                ).fetchone())
                self.assertTrue(catalog.connection.execute(
                    """SELECT 1 FROM semantic_folder_rejections
                       WHERE texture_id=? AND category_id='builtin:characters'""",
                    (texture_id,),
                ).fetchone())
                catalog.apply_catalog_undo_capture(token, undo=True)
                self.assertFalse(catalog.connection.execute(
                    "SELECT 1 FROM texture_categories WHERE texture_id=?",
                    (texture_id,),
                ).fetchone())
                self.assertEqual(catalog.connection.execute(
                    "SELECT COUNT(*) FROM semantic_folder_rejections",
                ).fetchone()[0], 0)
                catalog.apply_catalog_undo_capture(token, undo=False)
                self.assertTrue(catalog.connection.execute(
                    """SELECT 1 FROM texture_categories
                       WHERE texture_id=? AND category_id='builtin:objects'""",
                    (texture_id,),
                ).fetchone())
            finally:
                catalog.close()

    def test_classification_worker_rejects_image_evidence_and_streams_undo(self):
        with tempfile.TemporaryDirectory() as temporary:
            filename = str(Path(temporary) / "catalog.sqlite")
            catalog = SQLiteCatalog(filename)
            try:
                catalog.import_records([{
                    "id": "texture", "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": "texture.png", "pcsx2_identifier": "texture",
                }])
                category = catalog.add_category("Image review")
                with catalog.transaction() as connection:
                    connection.execute(
                        """INSERT INTO texture_image_content_suggestions(
                               texture_id,category_id,confidence,evidence_json,status,details_json
                           ) VALUES(?,?,?,'["Pattern evidence"]','suggested',?)""",
                        ("texture", category, 0.6,
                         '{"fingerprint_signature":"fingerprint-v1"}'),
                    )
                row = {
                    "id": "texture", "texture_id": "texture",
                    "category_id": category, "review_source": "image_content",
                    "status": "suggested", "confidence": 0.6,
                    "evidence": ["Pattern evidence"],
                    "fingerprint_signature": "fingerprint-v1",
                }
                catalog._ensure_catalog_undo_capture()
                messages = queue.Queue(maxsize=3)
                ready = threading.Event()
                worker = threading.Thread(
                    target=TextureDatabaseApp._review_classification_worker_run,
                    args=(filename, "image_content", "reject", [row], {},
                          threading.Event(), ready, messages, queue.Queue()),
                    daemon=True,
                )
                worker.start()
                token = ""
                completed = None
                while completed is None:
                    message = messages.get(timeout=10)
                    if message[0] == "capture":
                        token = message[1]
                        catalog.connection.executemany(
                            """INSERT INTO temp.gui_catalog_undo_rows(
                                   token,table_name,key_json,before_json,after_json
                               ) VALUES(?,?,?,?,?)""",
                            ((token, *delta) for delta in message[2]),
                        )
                        catalog.connection.commit()
                    elif message[0] == "prepared":
                        token = message[1]
                        ready.set()
                    else:
                        completed = message
                worker.join(timeout=10)
                self.assertFalse(worker.is_alive())
                self.assertIsNone(completed[3])
                self.assertEqual(
                    catalog.image_content_suggestions("texture")[0]["status"], "rejected",
                )
                self.assertGreater(
                    catalog.connection.execute(
                        "SELECT COUNT(*) FROM temp.gui_catalog_undo_rows WHERE token=?",
                        (token,),
                    ).fetchone()[0],
                    0,
                )
                catalog.apply_catalog_undo_capture(token, undo=True)
                self.assertEqual(
                    catalog.image_content_suggestions("texture")[0]["status"], "suggested",
                )
                catalog.apply_catalog_undo_capture(token, undo=False)
                self.assertEqual(
                    catalog.image_content_suggestions("texture")[0]["status"], "rejected",
                )
            finally:
                catalog.close()

    def test_cancellation_after_undo_capture_rolls_back_whole_batch(self):
        with tempfile.TemporaryDirectory() as temporary:
            filename = str(Path(temporary) / "catalog.sqlite")
            catalog = SQLiteCatalog(filename)
            catalog.import_records([
                {
                    "id": texture_id, "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": f"{texture_id}.png", "source_kind": "",
                    "folder": "Dumps Not Organized/Characters",
                }
                for texture_id in ("alpha", "beta")
            ])
            rows, _ = catalog.catalog_correction_page(limit=50)
            decisions = [
                {"texture_id": row["id"], "source_kind": row["suggested_source_kind"],
                 "expected_source_kind": ""}
                for row in rows
            ]
            messages = queue.Queue(maxsize=3)
            progress = queue.Queue(maxsize=1)
            cancellation = threading.Event()
            ready = threading.Event()
            worker = threading.Thread(
                target=TextureDatabaseApp._review_correction_worker_run,
                args=(filename, "source", rows, decisions, [], cancellation, ready,
                      messages, progress),
                daemon=True,
            )
            worker.start()
            try:
                captures = []
                while True:
                    message = messages.get(timeout=10)
                    if message[0] == "capture":
                        captures.extend(message[2])
                    elif message[0] == "prepared":
                        self.assertTrue(captures)
                        cancellation.set()
                        ready.set()
                    else:
                        self.assertIsInstance(message[3], InterruptedError)
                        break
                worker.join(timeout=10)
                self.assertFalse(worker.is_alive())
                self.assertEqual(catalog.get_texture("alpha")["source_kind"], "")
                self.assertEqual(catalog.get_texture("beta")["source_kind"], "")
            finally:
                cancellation.set()
                ready.set()
                worker.join(timeout=10)
                catalog.close()


if __name__ == "__main__":
    unittest.main()

import unittest
from unittest.mock import Mock, patch

import app
from app import TextureDatabaseApp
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
            "_review_center_use_folder_source_button", "_review_center_open_button",
            "_review_center_versions_button", "_review_center_document_selected_button",
            "_review_center_item_lod_button",
            "_review_center_detail", "_review_center_preview",
            "_set_preview_canvas_text", "_cancel_thumbnail_requests",
        ):
            setattr(window, name, Mock())
        window._review_center_table.selection.return_value = ("a", "b")
        window._review_center_selection_changed()
        window._review_center_mark_suggestion_button.configure.assert_called_with(state="normal")
        window._review_center_use_folder_source_button.configure.assert_called_with(state="normal")
        self.assertIn("Selected: 2", window._review_center_detail.set.call_args.args[0])

        window._review_center_rows["b"] = dict(rows[1], review_source="documentation")
        window._review_center_selection_changed()
        window._review_center_mark_suggestion_button.configure.assert_called_with(state="disabled")
        window._review_center_use_folder_source_button.configure.assert_called_with(state="disabled")
        window._review_center_table.selection.return_value = ()
        window._review_center_selection_changed()
        window._review_center_open_button.configure.assert_called_with(state="disabled")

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


class ReviewCenterCorrectionGuiTests(unittest.TestCase):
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
                self.assertEqual(catalog.get_texture("alpha")["source_kind"], "dump")
                self.assertEqual(catalog.get_texture("beta")["source_kind"], "dump")
                self.assertTrue(window._sqlite_undo_history)
            finally:
                if window is not None:
                    window._cleanup_working_database()
                root.destroy()


if __name__ == "__main__":
    unittest.main()

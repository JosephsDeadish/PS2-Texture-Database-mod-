import json
import sqlite3
import tempfile
import threading
import unittest
import time
from pathlib import Path
from unittest.mock import patch

import app
from automatic_backups import BackupSettings, load_backup_settings


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class BackgroundShutdownTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.root.withdraw()
        self.window = app.TextureDatabaseApp(self.root)
        if self.window.view_mode != "table":
            self.window._toggle_gallery_view()
        self.assertEqual(self.window.view_mode, "table")
        self.addCleanup(self._destroy_root)

    def _destroy_root(self):
        try:
            self.root.destroy()
        except app.tk.TclError:
            pass

    def test_close_refuses_to_interrupt_organization(self):
        self.window._organization_states.append({"running": True})
        with patch.object(app.messagebox, "showinfo") as info:
            self.window.close()
        self.assertTrue(self.root.winfo_exists())
        self.assertIn("Organization", info.call_args.args[0])

    def test_close_requests_cancellation_of_monitor_fingerprinting(self):
        self.window._monitor_fingerprint_active = True
        with patch.object(app.messagebox, "showinfo"):
            self.window.close()
        self.assertTrue(self.root.winfo_exists())
        self.assertTrue(self.window._monitor_fingerprint_cancel.is_set())
        self.window._monitor_fingerprint_active = False

    def test_close_waits_for_sqlite_readers_before_cleaning_working_directory(self):
        filename = self.window.sqlite_catalog.filename
        working_directory = self.window._sqlite_working_directory
        reader_opened = threading.Event()
        reader_finished = threading.Event()
        task = {
            "filename": filename,
            "connection": None,
            "closed": False,
        }

        def read_catalog():
            with app.SQLiteCatalog.open_reader(filename) as reader:
                task["connection"] = reader.connection
                reader_opened.set()
                time.sleep(0.1)
            task["connection"] = None
            reader_finished.set()

        worker = threading.Thread(target=read_catalog)
        task["thread"] = worker
        self.window._sqlite_background_tasks.append(task)
        worker.start()
        self.assertTrue(reader_opened.wait(5))

        with patch.object(self.window, "_save_workspace_preferences"):
            self.window.close()

        self.assertTrue(reader_finished.is_set())
        self.assertFalse(worker.is_alive())
        self.assertFalse(Path(filename).exists())
        self.assertFalse(Path(working_directory.name).exists())

    def test_catalog_replacement_waits_for_coverage_query(self):
        self.window._coverage_queries.append({"query_pending": True, "closed": False})
        with patch.object(app.messagebox, "showinfo"):
            self.assertFalse(self.window.confirm_replace_catalog())

    def test_integrity_report_runs_off_thread_and_opens_read_only_result(self):
        self.window.check_database_integrity()
        deadline = time.monotonic() + 10
        while self.window._integrity_task is not None and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.assertIsNone(self.window._integrity_task)
        titles = [
            child.title() for child in self.root.winfo_children()
            if isinstance(child, app.tk.Toplevel)
        ]
        self.assertIn("Database integrity results", titles)

    def test_restore_creates_safety_copy_and_leaves_open_catalog_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "backup.ps2tdb"
            safety = root / "safety.ps2tdb"
            destination = root / "restored.ps2tdb"
            self.window.sqlite_catalog.backup_to(source)
            with (
                patch.object(app.filedialog, "askopenfilename", return_value=str(source)),
                patch.object(
                    app.filedialog, "asksaveasfilename",
                    side_effect=(str(safety), str(destination)),
                ),
                patch.object(app.messagebox, "askyesno", return_value=True),
                patch.object(app.messagebox, "showinfo") as info,
                patch.object(app.messagebox, "showerror") as error,
            ):
                self.window.restore_backup()
                deadline = time.monotonic() + 10
                while self.window._integrity_task is not None and time.monotonic() < deadline:
                    self.root.update()
                    time.sleep(0.01)
                self.assertIsNone(self.window._integrity_task)
                error.assert_not_called()
                self.assertTrue(info.called)
            self.assertTrue(source.is_file())
            self.assertTrue(safety.is_file())
            self.assertTrue(destination.is_file())
            self.assertEqual(self.window.sqlite_catalog.integrity_report()["ok"], True)

    def test_cancel_relink_preserves_associations_and_history(self):
        database = self.window.sqlite_catalog
        database.import_records([{
            "id": "cancel-relink", "game": "Test", "game_serial": "SLUS-00001",
            "path": "", "file_name": "0000000000000001.png",
            "pcsx2_identifier": "0000000000000001",
            "pcsx2_identifier_explicit": True, "tags": [], "related": [],
        }])
        self.window.refresh()
        deadline = time.monotonic() + 5
        while (
            not self.window.table.exists("cancel-relink")
            and time.monotonic() < deadline
        ):
            self.root.update()
            time.sleep(0.005)
        self.assertTrue(self.window.table.exists("cancel-relink"))
        self.window.table.selection_set("cancel-relink")
        previous = database.get_texture("cancel-relink")
        history = [("existing", "cancel-relink", {}, {})]
        self.window._sqlite_undo_history = history.copy()
        with (
            patch.object(app.filedialog, "askopenfilename", return_value="/unused/texture.png"),
            patch.object(app.messagebox, "askyesno", return_value=False),
        ):
            self.window.relink_file()
        self.assertEqual(database.get_texture("cancel-relink"), previous)
        self.assertEqual(self.window._sqlite_undo_history, history)

    def test_simple_actions_preserve_prior_undo_entries_up_to_limit(self):
        for index in range(8):
            self.window._push_simple_sqlite_action(
                ("create folder", str(index), {}, {"name": str(index)})
            )
        self.assertEqual(len(self.window._sqlite_undo_history), 8)
        self.assertTrue(self.window._sqlite_dirty)

    def test_automatic_backup_runs_off_thread_and_persists_last_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.window._backup_settings_path = root / "automatic-backups.json"
            self.window._backup_settings = BackupSettings(
                enabled=False,
                directory=str(root / "backups"),
            )
            with patch.object(app.messagebox, "showinfo"):
                self.assertTrue(self.window._start_automatic_backup(manual=True))
                deadline = time.monotonic() + 10
                while self.window._backup_task is not None and time.monotonic() < deadline:
                    self.root.update()
                    time.sleep(0.01)
            self.assertIsNone(self.window._backup_task)
            persisted = load_backup_settings(self.window._backup_settings_path)
            self.assertTrue(persisted.last_success_at)
            self.assertTrue(Path(persisted.last_backup_path).is_file())
            self.assertIn("Backup verified", self.window._backup_status)

    def test_backup_failure_saves_chained_traceback_and_reports_private_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.window._backup_settings_path = root / "automatic-backups.json"
            self.window._backup_settings = BackupSettings(
                enabled=False, directory=str(root / "backups"),
            )

            def failing_backup(*_args, **_kwargs):
                try:
                    raise ValueError("missing required index")
                except ValueError as error:
                    raise RuntimeError("Backup failed schema validation") from error

            with (
                patch.object(app, "create_automatic_backup", side_effect=failing_backup),
                patch.object(app.messagebox, "showerror") as dialog,
            ):
                self.assertTrue(self.window._start_automatic_backup(manual=True))
                deadline = time.monotonic() + 10
                while self.window._backup_task is not None and time.monotonic() < deadline:
                    self.root.update()
                    time.sleep(0.01)
                self.assertIsNone(self.window._backup_task)
            diagnostic = root / "backup-failure.log"
            contents = diagnostic.read_text(encoding="utf-8")
            self.assertIn("Traceback", contents)
            self.assertIn("missing required index", contents)
            self.assertIn("Backup failed schema validation", contents)
            self.assertIn(str(diagnostic), self.window._backup_status)
            self.assertIn("private local paths", dialog.call_args.args[1])
            self.assertEqual(
                load_backup_settings(self.window._backup_settings_path).last_error,
                "Backup failed schema validation",
            )

    def test_pre_merge_backup_failure_records_traceback_without_merging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.window._backup_settings_path = root / "automatic-backups.json"
            self.window._backup_settings = BackupSettings()
            current = self.window.sqlite_catalog
            with app.SQLiteCatalog(root / "incoming.sqlite") as incoming:
                with patch.object(
                    current, "backup_to",
                    side_effect=sqlite3.DatabaseError("schema validation failed"),
                ), patch.object(current, "merge_from") as merge:
                    with self.assertRaisesRegex(sqlite3.DatabaseError, "schema validation"):
                        self.window._merge_sqlite_import(incoming)
                    merge.assert_not_called()
            contents = (root / "backup-failure.log").read_text(encoding="utf-8")
            self.assertIn("Traceback", contents)
            self.assertIn("schema validation failed", contents)

    def test_pre_merge_diagnostic_failure_preserves_backup_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.window._backup_settings_path = root / "automatic-backups.json"
            self.window._backup_settings = BackupSettings()
            current = self.window.sqlite_catalog
            with app.SQLiteCatalog(root / "incoming.sqlite") as incoming:
                with patch.object(
                    current, "backup_to",
                    side_effect=sqlite3.DatabaseError("original backup failure"),
                ), patch.object(
                    app, "save_backup_failure_diagnostics",
                    side_effect=OSError("cannot write log"),
                ):
                    with self.assertRaisesRegex(sqlite3.DatabaseError, "original backup failure"):
                        self.window._merge_sqlite_import(incoming)

    def test_automatic_backup_appears_in_shared_activity_until_worker_finishes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.window._backup_settings_path = root / "automatic-backups.json"
            self.window._backup_settings = BackupSettings(
                enabled=False, directory=str(root / "backups"),
            )
            started = threading.Event()
            release = threading.Event()
            self.addCleanup(release.set)
            original_backup_to = app.SQLiteCatalog.backup_to

            def blocked_backup(catalog, filename, **kwargs):
                started.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release backup worker")
                return original_backup_to(catalog, filename, **kwargs)

            with (
                patch.object(app.SQLiteCatalog, "backup_to", blocked_backup),
                patch.object(app.messagebox, "showinfo"),
            ):
                self.assertTrue(self.window._start_automatic_backup(manual=True))
                self.assertTrue(started.wait(3))
                task = self.window._backup_task
                activity = self.window._fingerprint_activities[task["activity_key"]]
                self.assertIn("backup", activity["text"].casefold())
                self.assertIsNone(activity["cancel"])
                self.assertEqual(activity["cancel_label"], "Backup runs to completion")
                self.root.update()
                self.assertEqual(str(self.window._scan_activity_cancel.cget("state")), "disabled")

                release.set()
                deadline = time.monotonic() + 10
                while self.window._backup_task is not None and time.monotonic() < deadline:
                    self.root.update()
                    time.sleep(0.01)

            self.assertIsNone(self.window._backup_task)
            self.assertNotIn(task["activity_key"], self.window._fingerprint_activities)
            self.assertIn("Backup verified", self.window._backup_status)

    def test_backup_worker_start_failure_clears_shared_activity(self):
        with tempfile.TemporaryDirectory() as directory:
            self.window._backup_settings = BackupSettings(
                enabled=False, directory=str(Path(directory) / "backups"),
            )
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("closed")):
                self.assertFalse(self.window._start_automatic_backup())
            self.assertIsNone(self.window._backup_task)
            self.assertFalse(any(
                isinstance(key, tuple) and key[0] == "automatic-backup"
                for key in self.window._fingerprint_activities
            ))
            self.assertIn("Could not start automatic backup", self.window._backup_status)

    def test_ambiguous_organization_row_can_use_a_generated_candidate(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        source_root = Path(temporary.name)
        source = source_root / "source" / "texture.png"
        source.parent.mkdir()
        source.write_bytes(b"texture")
        item = {
            "id": "organization-target",
            "game_id": "release-organization",
            "game": "Organization Game",
            "game_serial": "SLUS-12345",
            "region": "NTSC-U",
            "revision": "1.00",
            "categories": [],
            "entities": [["World", "Forest"], ["World", "Cave"]],
            "roles": [],
            "usage_contexts": [],
            "tags": [],
            "versions": [{
                "id": "organization-version",
                "local_path": str(source),
                "available": True,
                "classification": "replacement",
            }],
        }
        organization_page = patch.object(
            self.window.sqlite_catalog, "organization_page",
            return_value=([item], 1),
        )
        organization_page.start()
        self.addCleanup(organization_page.stop)
        self.window.open_organization_workspace()
        dialog = next(
            child for child in self.root.winfo_children()
            if isinstance(child, app.tk.Toplevel)
            and child.title() == "Texture organization"
        )
        self.root.deiconify()
        dialog.geometry("900x520+0+0")
        self.root.update()
        preview = dialog._organization_preview
        for widget in (
            dialog._organization_candidate_picker,
            dialog._organization_use_candidate_button,
            dialog._organization_run_button,
        ):
            self.assertLessEqual(
                widget.winfo_rooty() + widget.winfo_height(),
                dialog.winfo_rooty() + dialog.winfo_height(),
            )
        row = preview.get_children()[0]
        self.assertEqual(preview.set(row, "status"), "Ambiguous")
        self.assertEqual(str(dialog._organization_run_button.cget("state")), "disabled")

        preview.selection_set(row)
        preview.event_generate("<<TreeviewSelect>>")
        self.root.update()
        candidate_picker = dialog._organization_candidate_picker
        self.assertEqual(len(candidate_picker.cget("values")), 2)
        self.assertEqual(
            str(dialog._organization_use_candidate_button.cget("state")), "normal",
        )
        candidate_picker.current(1)
        dialog._organization_use_candidate_button.invoke()
        self.root.update()

        resolved_row = dialog._organization_preview.get_children()[0]
        self.assertEqual(
            dialog._organization_preview.set(resolved_row, "status"), "Ready",
        )
        self.assertEqual(
            Path(dialog._organization_preview.set(resolved_row, "destination")).name,
            "texture.png",
        )
        self.assertEqual(str(dialog._organization_run_button.cget("state")), "normal")

    def test_automatic_backup_settings_workspace_opens(self):
        self.window.open_automatic_backup_settings()
        self.root.update()
        self.assertIn(
            "Automatic backup settings",
            [
                child.title() for child in self.root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
            ],
        )

    def test_open_database_recovery_detection_keeps_valid_journals_when_one_is_malformed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            operation_root = root / "organized"
            journal_directory = operation_root / ".texture-organization-operations"
            journal_directory.mkdir(parents=True)
            good = journal_directory / "interrupted.json"
            good.write_text(json.dumps({
                "version": 1,
                "mode": "copy",
                "state": "preparing",
                "destination_root": str(operation_root),
                "approved_source_roots": [],
                "files": [{
                    "source": str(root / "source.png"),
                    "destination": str(operation_root / "copy.png"),
                    "state": "planned",
                }],
            }), encoding="utf-8")
            (journal_directory / "unreadable.json").write_text(
                "{broken json", encoding="utf-8",
            )
            opened_database = root / "catalog.ps2tdb"
            opened_database.write_bytes(b"placeholder for path identity")
            self.window.database_path = opened_database
            self.window._recovery_roots = [{
                "root": str(operation_root),
                "database": str(opened_database),
            }]
            diagnostics = self.window._recovery_journal_diagnostics(opened_database)
            self.assertEqual(diagnostics["pending_count"], 1)
            self.assertEqual(diagnostics["malformed_count"], 1)
            self.window._detect_startup_recovery()
            self.assertEqual(len(self.window._pending_recovery_journals), 1)
            self.assertEqual(len(self.window._recovery_scan_errors), 1)
            self.assertIsNotNone(self.window._recovery_dialog)
            self.assertIn(
                "Interrupted organization recovery",
                [
                    child.title() for child in self.root.winfo_children()
                    if isinstance(child, app.tk.Toplevel)
                ],
            )

    def test_undo_add_refuses_to_delete_later_untracked_documentation(self):
        database = self.window.sqlite_catalog
        database.import_records([{
            "id": "added", "game": "Test", "game_serial": "SLUS-00001",
            "path": "", "file_name": "0000000000000001.png",
            "pcsx2_identifier": "0000000000000001",
            "pcsx2_identifier_explicit": True, "tags": [], "related": [],
        }])
        self.window._push_simple_sqlite_action(("add texture", "added", {}, {}))
        database.update_texture_fields("added", {"description": "Later documentation"})
        with patch.object(app.messagebox, "showinfo"):
            self.window.undo_catalog_change()
        self.assertEqual(database.get_texture("added")["description"], "Later documentation")
        self.assertEqual(len(self.window._sqlite_undo_history), 1)


if __name__ == "__main__":
    unittest.main()

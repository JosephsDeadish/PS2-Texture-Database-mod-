import gc
import io
import inspect
import json
import queue
import sqlite3
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import app
from database import SCHEMA_VERSION, SQLiteCatalog
from PIL import Image
from scan_staging import ScanStagingStore


class ScanSummaryHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(dir=".")
        self.addCleanup(self.directory.cleanup)
        self.database_path = str(Path(self.directory.name) / "catalog.sqlite")
        self.review_path = str(Path(self.directory.name) / "review.sqlite")
        self.scan_id = "a" * 32

    def run_scan(self, records, *, cancelled=False):
        results = queue.Queue()
        cancel = threading.Event()
        if cancelled:
            cancel.set()
        app.TextureDatabaseApp._scan_integration_worker_run(
            spool=io.StringIO("".join(json.dumps(record) + "\n" for record in records)),
            skipped=2, database_filename=self.database_path,
            review_filename=self.review_path, cancel_event=cancel,
            shutdown_event=threading.Event(), results=results,
            progress_queue=queue.Queue(), scan_id=self.scan_id,
            skipped_reasons={"unreadable": 2},
        )
        return results.get_nowait()

    @staticmethod
    def record(number):
        return {
            "id": f"texture-{number}", "game": "Example", "game_serial": "SLUS-12345",
            "pcsx2_identifier": f"target-{number}", "pcsx2_identifier_explicit": True,
            "file_name": f"target-{number}.png", "path": "", "width": 4, "height": 4,
        }

    def test_completed_scan_persists_paged_outcomes_export_and_undo(self):
        with SQLiteCatalog(self.database_path):
            pass
        result, _, error, _ = self.run_scan([self.record(n) for n in range(55)])
        self.assertIsNone(error)
        with SQLiteCatalog(self.database_path) as catalog:
            scans, total = catalog.scan_summary_page(limit=1)
            self.assertEqual(total, 1)
            self.assertEqual(scans[0]["summary"]["imported"], 55)
            self.assertEqual(scans[0]["summary"]["unreadable"], 2)
            page, count = catalog.scan_summary_item_page(self.scan_id, limit=10, offset=50)
            self.assertEqual((len(page), count, page[0]["record_number"]), (5, 55, 51))
            self.assertEqual(page[0]["navigable_texture_id"], "texture-50")
            output = str(Path(self.directory.name) / "report.json")
            catalog.export_scan_summary(self.scan_id, output)
            report = json.loads(Path(output).read_text(encoding="utf-8"))
            self.assertEqual(len(report["outcomes"]), 55)
            self.assertNotIn("path", Path(output).read_text(encoding="utf-8"))
            with self.assertRaises(ValueError):
                catalog.export_scan_summary(self.scan_id, self.database_path)
            catalog.undo_scanned_import(result.undo_token)
            page, _ = catalog.scan_summary_item_page(self.scan_id, limit=1)
            self.assertEqual(page[0]["action"], "imported")
            self.assertEqual(page[0]["navigable_texture_id"], "")

    def test_cancelled_scan_does_not_create_history(self):
        with SQLiteCatalog(self.database_path):
            pass
        _, _, error, _ = self.run_scan([self.record(1)], cancelled=True)
        self.assertIsNotNone(error)
        with SQLiteCatalog(self.database_path) as catalog:
            self.assertEqual(catalog.scan_summary_page()[1], 0)

    def test_v23_migration_preserves_existing_data(self):
        with SQLiteCatalog(self.database_path) as catalog:
            catalog.import_records([self.record(1)])
            record = {"id": "staged", "file_name": "example.png"}
            suggestion = {"status": "known_target"}
            signature = ScanStagingStore.record_signature(1, record)
            catalog.archive_scan_recognition_reviews("b" * 32, [{
                "sequence": 1, "record": record, "suggestion": suggestion,
                "record_signature": signature,
                "evidence_signature": ScanStagingStore.evidence_signature(signature, suggestion),
                "status": "suggested", "texture_id": "texture-1",
                "integration_action": "recognized",
            }])
            catalog.connection.executescript(
                """DROP TABLE scan_summary_items;
                   DROP TABLE scan_summaries;
                   DROP TABLE local_version_rejections;
                   PRAGMA user_version=23;"""
            )
        with SQLiteCatalog(self.database_path) as catalog:
            self.assertEqual(catalog.connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertIsNotNone(catalog.get_texture("texture-1"))
            self.assertEqual(catalog.scan_recognition_review_page()[1], 1)
            self.assertEqual(catalog.scan_summary_page()[1], 0)

    def test_summary_failure_rolls_back_scan(self):
        with SQLiteCatalog(self.database_path):
            pass
        with patch.object(SQLiteCatalog, "save_scan_summary", side_effect=ValueError("history failed")):
            _, _, error, _ = self.run_scan([self.record(1)])
        self.assertIn("history failed", str(error))
        with SQLiteCatalog(self.database_path) as catalog:
            self.assertIsNone(catalog.get_texture("texture-1"))
            self.assertEqual(catalog.scan_summary_page()[1], 0)

    def test_scans_with_same_timestamp_are_ordered_by_insertion(self):
        with SQLiteCatalog(self.database_path) as catalog:
            summary = dict.fromkeys((
                "total_scanned", "recognized", "imported", "linked", "ambiguous",
                "conflicts", "skipped", "discovery_skipped", "versions_added",
                "classifications_confirmed", "replacement_excluded", "dumps_only",
                "unreadable", "invalid", "duplicate",
            ), 0)
            catalog.save_scan_summary("f" * 32, summary, [])
            catalog.save_scan_summary("a" * 32, summary, [])
            catalog.connection.execute(
                "UPDATE scan_summaries SET created_at='2026-01-01 00:00:00'"
            )
            rows, total = catalog.scan_summary_page(limit=1)
            self.assertEqual(total, 2)
            self.assertEqual(rows[0]["scan_id"], "a" * 32)
            rows, _ = catalog.scan_summary_page(limit=1, offset=1)
            self.assertEqual(rows[0]["scan_id"], "f" * 32)
            catalog.save_scan_summary("b" * 32, summary, [])
            catalog.connection.execute(
                "UPDATE scan_summaries SET created_at='2025-01-01 00:00:00' WHERE scan_id=?",
                ("b" * 32,),
            )
            rows, _ = catalog.scan_summary_page()
            self.assertEqual([row["scan_id"] for row in rows], [
                "a" * 32, "f" * 32, "b" * 32,
            ])

    def test_scan_worker_options_match_worker_signature(self):
        window = app.TextureDatabaseApp.__new__(app.TextureDatabaseApp)
        window._scan_results = queue.Queue()
        window._scan_progress = queue.Queue(maxsize=1)
        window._semantic_folder_rules = ({"name": "rule"},)
        options = window._scan_folder_worker_options("folder", "game")
        inspect.signature(window._scan_folder_worker_run).bind(**options)
        self.assertEqual(options["semantic_folder_rules"], ({"name": "rule"},))

    def test_export_cancellation_and_write_failure_leave_destination_unchanged(self):
        with SQLiteCatalog(self.database_path):
            pass
        _, _, error, _ = self.run_scan([self.record(n) for n in range(5)])
        self.assertIsNone(error)
        output = Path(self.directory.name) / "report.json"
        output.write_text("existing", encoding="utf-8")

        class CancelDuringExport:
            calls = 0

            def is_set(self):
                self.calls += 1
                return self.calls >= 4

        with SQLiteCatalog(self.database_path) as catalog:
            with self.assertRaises(InterruptedError):
                catalog.export_scan_summary(self.scan_id, output, cancel_event=CancelDuringExport())
            self.assertEqual(output.read_text(encoding="utf-8"), "existing")
            with patch("database.os.replace", side_effect=OSError("replace failed")):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    catalog.export_scan_summary(self.scan_id, output)
            self.assertEqual(output.read_text(encoding="utf-8"), "existing")
        self.assertEqual(list(output.parent.glob(".report.json.*.tmp")), [])

    def test_reused_id_with_different_target_is_not_navigable(self):
        with SQLiteCatalog(self.database_path):
            pass
        _, _, error, _ = self.run_scan([self.record(1)])
        self.assertIsNone(error)
        with SQLiteCatalog(self.database_path) as catalog:
            catalog.delete_texture("texture-1")
            catalog.import_records([{**self.record(1), "pcsx2_identifier": "different"}])
            rows, _ = catalog.scan_summary_item_page(self.scan_id)
            self.assertEqual(rows[0]["navigable_texture_id"], "")
            self.assertEqual(catalog.scan_summary_navigable_texture(self.scan_id, 1), "")

    def test_non_linked_outcomes_do_not_navigate_and_export_omits_private_text(self):
        with SQLiteCatalog(self.database_path) as catalog:
            catalog.import_records([self.record(1)])
            summary = dict.fromkeys((
                "total_scanned", "recognized", "imported", "linked", "ambiguous",
                "conflicts", "skipped", "discovery_skipped", "versions_added",
                "classifications_confirmed", "replacement_excluded", "dumps_only",
                "unreadable", "invalid", "duplicate",
            ), 0)
            items = [{
                "record_number": 1, "action": "ambiguous", "reason": "/private/reason",
                "texture_id": "texture-1", "file_name": "/private/file.png",
                "game_serial": "SLUS-12345", "pcsx2_identifier": "target-1",
            }]
            catalog.save_scan_summary(self.scan_id, summary, items)
            rows, total = catalog.scan_summary_item_page(self.scan_id, action="ambiguous")
            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["navigable_texture_id"], "")
            report = Path(self.directory.name) / "report.json"
            catalog.export_scan_summary(self.scan_id, report)
            self.assertNotIn("/private", report.read_text(encoding="utf-8"))
            with self.assertRaises(sqlite3.IntegrityError):
                catalog.save_scan_summary(self.scan_id, summary, items)
            self.assertEqual(catalog.scan_summary_item_page(self.scan_id)[1], 1)

    def test_catalog_replacement_closes_history_and_cancels_active_export(self):
        self.addCleanup(gc.collect)
        try:
            root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.withdraw()
        window = app.TextureDatabaseApp(root)
        errors = []
        root.report_callback_exception = lambda *args: errors.append(args)
        entered = threading.Event()
        release = threading.Event()
        task = None
        output = Path(self.directory.name) / "report.json"
        output.write_text("existing", encoding="utf-8")
        try:
            summary = dict.fromkeys((
                "total_scanned", "recognized", "imported", "linked", "ambiguous",
                "conflicts", "skipped", "discovery_skipped", "versions_added",
                "classifications_confirmed", "replacement_excluded", "dumps_only",
                "unreadable", "invalid", "duplicate",
            ), 0)
            window.sqlite_catalog.save_scan_summary(self.scan_id, summary, [{
                "record_number": 1, "action": "skipped", "reason": "",
                "texture_id": "", "file_name": "example.png",
                "game_serial": "", "pcsx2_identifier": "",
            }])
            window.open_scan_summary_history()
            window.open_scan_summary_history()
            dialogs = list(window._scan_history_dialogs)
            self.assertEqual(len(dialogs), 2)
            dialog = dialogs[0]
            scans = dialog._scan_history_scans
            scans.selection_set(self.scan_id)
            scans.event_generate("<<TreeviewSelect>>")
            root.update()

            def descendants(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from descendants(child)

            export = next(
                child for child in descendants(dialog)
                if isinstance(child, app.ttk.Button)
                and child.cget("text") == "Export selected scan…"
            )
            original_export = SQLiteCatalog.export_scan_summary

            def slow_export(catalog, *args, **kwargs):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release export")
                return original_export(catalog, *args, **kwargs)

            with patch.object(app.filedialog, "asksaveasfilename", return_value=str(output)), \
                    patch.object(SQLiteCatalog, "export_scan_summary", slow_export):
                export.invoke()
                self.assertTrue(entered.wait(5))
                task = dialog._scan_history_state["export"]
                window._install_working_database()
                self.assertTrue(task["cancel_event"].is_set())
                self.assertTrue(all(not dialog.winfo_exists() for dialog in dialogs))
                self.assertEqual(window._scan_history_dialogs, {})
                release.set()
                task["thread"].join(5)
                self.assertFalse(task["thread"].is_alive())
                root.update()
                self.assertEqual(output.read_text(encoding="utf-8"), "existing")
                self.assertEqual(list(output.parent.glob(".report.json.*.tmp")), [])
                self.assertEqual(errors, [])
                window.open_scan_summary_history()
                new_dialog = next(iter(window._scan_history_dialogs))
                self.assertEqual(new_dialog._scan_history_scans.get_children(), ())
                new_dialog.destroy()
        finally:
            release.set()
            if task is not None:
                task["thread"].join(5)
            window._stop_sqlite_background_tasks(wait=True)
            window._stop_thumbnail_workers()
            window.sqlite_catalog.close()
            window._sqlite_working_directory.cleanup()
            root.destroy()

    def test_real_scan_reaches_history_and_browsable_record(self):
        try:
            root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.withdraw()
        window = app.TextureDatabaseApp(root)
        folder = Path(self.directory.name) / "SLUS-12345"
        folder.mkdir()
        Image.new("RGB", (4, 4), "blue").save(folder / "target.png")
        try:
            with patch.object(app.messagebox, "showinfo"), \
                    patch.object(window, "_show_scan_review_dialog"), \
                    patch.object(window, "open_texture_by_id") as open_texture:
                window.scan_folder(folder=str(folder), game="Example")
                deadline = time.monotonic() + 15
                while window._scan_active and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertFalse(window._scan_active)
                scans, total = window.sqlite_catalog.scan_summary_page()
                self.assertEqual(total, 1)
                rows, count = window.sqlite_catalog.scan_summary_item_page(scans[0]["scan_id"])
                self.assertEqual(count, 1)
                self.assertEqual(rows[0]["action"], "imported")
                window.open_scan_summary_history()
                dialog = next(
                    child for child in root.winfo_children()
                    if isinstance(child, app.tk.Toplevel) and child.title() == "Scan summary history"
                )
                table = dialog._scan_history_scans
                table.selection_set(table.get_children()[0])
                table.event_generate("<<TreeviewSelect>>")
                root.update()
                items = dialog._scan_history_items
                self.assertEqual(len(items.get_children()), 1)
                self.assertTrue(items.cget("xscrollcommand"))
                self.assertTrue(items.cget("yscrollcommand"))
                self.assertTrue(table.cget("xscrollcommand"))
                self.assertTrue(table.cget("yscrollcommand"))
                items.selection_set(items.get_children()[0])

                def descendants(widget):
                    for child in widget.winfo_children():
                        yield child
                        yield from descendants(child)

                button = next(
                    child for child in descendants(dialog)
                    if isinstance(child, app.ttk.Button)
                    and child.cget("text") == "Open catalog record"
                )
                button.invoke()
                open_texture.assert_called_once_with(rows[0]["texture_id"])
                self.assertTrue(items.bind("<Return>"))
                self.assertTrue(items.bind("<Double-1>"))

                export = next(
                    child for child in descendants(dialog)
                    if isinstance(child, app.ttk.Button)
                    and child.cget("text") == "Export selected scan…"
                )
                cancel = next(
                    child for child in descendants(dialog)
                    if isinstance(child, app.ttk.Button)
                    and child.cget("text") == "Cancel export"
                )
                output = Path(self.directory.name) / "gui-report.json"
                output.write_text("existing", encoding="utf-8")
                entered = threading.Event()
                release = threading.Event()
                original_export = SQLiteCatalog.export_scan_summary
                worker_threads = []

                def slow_export(catalog, *args, **kwargs):
                    worker_threads.append(threading.current_thread())
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("test did not release export")
                    return original_export(catalog, *args, **kwargs)

                with patch.object(app.filedialog, "asksaveasfilename", return_value=str(output)), \
                        patch.object(SQLiteCatalog, "export_scan_summary", slow_export):
                    export.invoke()
                    self.assertTrue(entered.wait(5))
                    self.assertIsNot(worker_threads[0], threading.current_thread())
                    self.assertEqual(str(export.cget("state")), "disabled")
                    tick = []
                    root.after(0, lambda: tick.append(True))
                    root.update()
                    self.assertEqual(tick, [True])
                    cancel.invoke()
                    release.set()
                    deadline = time.monotonic() + 5
                    while dialog._scan_history_state["export"] is not None and time.monotonic() < deadline:
                        root.update()
                        time.sleep(0.01)
                    self.assertIsNone(dialog._scan_history_state["export"])
                    self.assertEqual(output.read_text(encoding="utf-8"), "existing")

                with patch.object(app.filedialog, "asksaveasfilename", return_value=str(output)):
                    export.invoke()
                    deadline = time.monotonic() + 5
                    while dialog._scan_history_state["export"] is not None and time.monotonic() < deadline:
                        root.update()
                        time.sleep(0.01)
                    self.assertIsNone(dialog._scan_history_state["export"])
                    self.assertEqual(len(json.loads(output.read_text(encoding="utf-8"))["outcomes"]), 1)
                before_close = output.read_text(encoding="utf-8")
                entered.clear()
                release.clear()
                with patch.object(app.filedialog, "asksaveasfilename", return_value=str(output)), \
                        patch.object(SQLiteCatalog, "export_scan_summary", slow_export):
                    export.invoke()
                    self.assertTrue(entered.wait(5))
                    task = dialog._scan_history_state["export"]
                    dialog.destroy()
                    self.assertTrue(task["cancel_event"].is_set())
                    release.set()
                    task["thread"].join(5)
                    self.assertFalse(task["thread"].is_alive())
                    self.assertEqual(output.read_text(encoding="utf-8"), before_close)
        finally:
            worker = getattr(window, "_scan_staging_archive_thread", None)
            if worker is not None:
                worker.join(10)
            if window._scan_review_filename:
                window._remove_scan_review_database(window._scan_review_filename)
            window._stop_thumbnail_workers()
            window.sqlite_catalog.close()
            window._sqlite_working_directory.cleanup()
            root.destroy()


if __name__ == "__main__":
    unittest.main()

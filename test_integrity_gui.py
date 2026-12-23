import tempfile
import unittest
import time
from pathlib import Path
from unittest.mock import patch

import app


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class BackgroundShutdownTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.root.withdraw()
        self.window = app.TextureDatabaseApp(self.root)
        self.addCleanup(self.root.destroy)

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

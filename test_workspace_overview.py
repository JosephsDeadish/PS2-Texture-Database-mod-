import gc
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import app
from app import TextureDatabaseApp
from database import SQLiteCatalog


class WorkspaceOverviewTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        preferences = patch(
            "app._workspace_preferences_path",
            return_value=Path(self.directory.name) / "workspace.json",
        )
        preferences.start()
        self.addCleanup(preferences.stop)
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(str(error))
        self.window = TextureDatabaseApp(self.root)
        self.addCleanup(self.cleanup)
        self.catalog = self.window._active_sqlite_catalog()
        records = (
            ("confirmed", "Authored", {}),
            ("suggested", "Generated", {"description_origin": "folder_filename_suggestion"}),
            ("partial", "", {"display_name": "Name"}),
            ("missing", "", {}),
        )
        self.catalog.import_records([
            {
                "id": texture_id, "game": "Overview Game",
                "game_serial": "SLUS-12345", "file_name": f"{texture_id}.png",
                "description": description, "metadata": metadata,
            }
            for texture_id, description, metadata in records
        ])

    def cleanup(self):
        self.window._cleanup_working_database()
        self.root.destroy()
        del self.window
        del self.root
        gc.collect()

    def pump(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Overview reader did not complete")

    def test_counts_are_shared_statuses_and_recent_games_are_identity_checked(self):
        release_id = self.catalog.get_texture("confirmed")["game_id"]
        self.window._recent_games = [
            {"id": release_id, "title": "Overview Game", "serial": "SLUS-12345"},
            {"id": release_id, "title": "Wrong title", "serial": "SLUS-12345"},
        ]
        self.window._workspace_navigate(self.window._open_workspace_overview, "Overview")
        self.pump(lambda: self.window._workspace_overview_count_task is None)
        self.assertTrue(self.window._workspace_overview.winfo_ismapped())
        self.assertEqual(self.window._overview_stats["textures"].get(), "4")
        self.assertEqual(self.window._overview_stats["documented"].get(), "1")
        self.assertEqual(self.window._overview_stats["review"].get(), "3")
        self.assertEqual(
            self.window._overview_documentation_status.get(),
            "Documentation status · Confirmed 1 · Suggested 1 · "
            "Partially documented 1 · Undocumented 1",
        )
        self.assertEqual(len(self.window._recent_games), 1)

    def test_navigation_cancels_reader_and_prevents_stale_update(self):
        original_open_reader = SQLiteCatalog.open_reader
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def delayed_reader(filename):
            started.set()
            release.wait(5)
            return original_open_reader(filename)

        with patch.object(SQLiteCatalog, "open_reader", side_effect=delayed_reader):
            self.window._workspace_navigate(self.window._open_workspace_overview, "Overview")
            self.assertTrue(started.wait(3))
            task = self.window._workspace_overview_count_task
            tick = threading.Event()
            self.root.after(0, tick.set)
            self.root.update()
            self.assertTrue(tick.is_set())
            self.window._workspace_navigate(self.window._navigate_gallery, "Gallery")
            self.assertTrue(task["closed"])
            release.set()
            task["thread"].join(3)
            self.assertFalse(task["thread"].is_alive())
            self.root.update()
            self.assertNotEqual(self.window._overview_stats["textures"].get(), "4")

    def test_catalog_changes_during_read_report_stale_counts(self):
        original_open_reader = SQLiteCatalog.open_reader
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def delayed_reader(filename):
            started.set()
            release.wait(5)
            return original_open_reader(filename)

        with patch.object(SQLiteCatalog, "open_reader", side_effect=delayed_reader):
            self.window._workspace_navigate(self.window._open_workspace_overview, "Overview")
            self.assertTrue(started.wait(3))
            self.catalog.import_records([{
                "id": "later", "game": "Overview Game",
                "game_serial": "SLUS-12345", "file_name": "later.png",
            }])
            release.set()
            self.pump(lambda: self.window._workspace_overview_count_task is None)
        self.assertEqual(self.window._overview_stats["textures"].get(), "—")
        self.assertIn("unavailable", self.window._overview_documentation_status.get())

    def test_populated_home_navigation_and_scrolling_in_both_themes(self):
        errors = []
        self.root.report_callback_exception = lambda *error: errors.append(error)
        for dark in (False, True):
            self.window.dark_mode.set(dark)
            self.window._apply_theme()
            for geometry in ("900x650", "1280x900"):
                with self.subTest(dark=dark, geometry=geometry):
                    self.root.geometry(geometry)
                    self.window.workspace_home_button.invoke()
                    self.pump(lambda: self.window._workspace_overview_count_task is None)
                    self.root.update()
                    self.assertIn("explore a game release", self.window._overview_next_step.get())
                    self.assertFalse(self.window._overview_onboarding.winfo_manager())
                    for button in self.window._overview_action_buttons.values():
                        self.assertEqual(button.winfo_manager(), "grid")
                        self.assertLessEqual(
                            button.winfo_x() + button.winfo_width(),
                            button.master.winfo_width(),
                        )
                    self.window._overview_action_buttons["Open encyclopedia"].invoke()
                    self.root.update()
                    self.assertTrue(self.window._encyclopedia_window.winfo_ismapped())
                    self.assertEqual(
                        self.window._workspace_nav_buttons["Encyclopedia"].cget("style"),
                        "NavActive.TButton",
                    )
                    self.window.workspace_back_button.invoke()
                    self.pump(lambda: self.window._workspace_overview_count_task is None)
                    self.assertTrue(self.window._workspace_overview.winfo_ismapped())
                    self.window.workspace_forward_button.invoke()
                    self.root.update()
                    self.assertTrue(self.window._encyclopedia_window.winfo_ismapped())
                    self.window.workspace_home_button.invoke()
                    self.pump(lambda: self.window._workspace_overview_count_task is None)
                    self.window._overview_action_buttons["Browse texture gallery"].invoke()
                    self.root.update()
                    self.assertTrue(self.window._workspace_pane.winfo_ismapped())
                    with patch.object(self.window, "_confirm_detail_draft", return_value=False):
                        self.window.workspace_home_button.invoke()
                    self.assertTrue(self.window._workspace_pane.winfo_ismapped())
        self.assertEqual(errors, [])

    def test_empty_home_guided_setup_and_keyboard_access_in_both_themes(self):
        for texture_id in ("confirmed", "suggested", "partial", "missing"):
            self.catalog.delete_texture(texture_id)
        errors = []
        self.root.report_callback_exception = lambda *error: errors.append(error)
        for dark in (False, True):
            with self.subTest(dark=dark):
                self.window.dark_mode.set(dark)
                self.window._apply_theme()
                self.root.geometry("900x650")
                self.window.workspace_home_button.invoke()
                self.pump(lambda: self.window._workspace_overview_count_task is None)
                self.root.update()
                self.assertIn("no textures", self.window._overview_next_step.get())
                self.assertTrue(self.window._overview_onboarding.winfo_ismapped())
                for button in self.window._overview_onboarding_buttons.values():
                    self.assertEqual(button.winfo_manager(), "grid")
                    self.assertLessEqual(
                        button.winfo_x() + button.winfo_width(),
                        button.master.winfo_width(),
                    )
                canvas = self.window._overview_canvas
                canvas.yview_moveto(0)
                self.assertLess(canvas.yview()[1], 1)
                canvas.focus_force()
                canvas.event_generate("<Next>")
                self.root.update()
                self.assertGreater(canvas.yview()[0], 0)
                button = self.window._overview_onboarding_buttons["Guided setup and first scan…"]
                button.invoke()
                self.root.update()
                dialogs = [child for child in self.root.winfo_children()
                           if isinstance(child, app.tk.Toplevel) and child.winfo_ismapped()]
                self.assertTrue(dialogs)
                dialogs[-1].destroy()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()

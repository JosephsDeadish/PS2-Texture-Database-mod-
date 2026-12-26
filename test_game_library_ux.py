import gc
import time
import tkinter.font
import unittest
from unittest.mock import patch

import app
from app import TextureDatabaseApp


class GameLibraryUXTests(unittest.TestCase):
    def setUp(self):
        self.preferences_read = patch("app._read_workspace_preferences", return_value={})
        self.preferences_write = patch("app._write_workspace_preferences")
        self.preferences_read.start()
        self.preferences_write.start()
        self.addCleanup(self.preferences_write.stop)
        self.addCleanup(self.preferences_read.stop)
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(self._cleanup_gui)
        self.window = TextureDatabaseApp(self.root)
        self.window.sqlite_catalog.import_records([{
            "id": "library-ux-texture",
            "game": "Navigation Test Game",
            "game_serial": "SLUS-12345",
            "path": "texture.png",
            "file_name": "texture.png",
            "description": "documented texture",
            "tags": [],
            "related": [],
        }])
        self.window._game_library_table_mode = True
        self.window._workspace_navigate(self.window.open_game_library, "Game library")
        self._pump_until(
            lambda: len(self.window._game_library_table.get_children()) == 1,
        )

    def _cleanup_gui(self):
        if hasattr(self, "window"):
            self.window._cleanup_working_database()
        if hasattr(self, "root"):
            self.root.destroy()
        gc.collect()

    def _pump_until(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(0.005)
        self.fail("Timed out waiting for the game library UI.")

    def test_selected_release_opens_from_button_or_enter_with_contextual_route(self):
        table = self.window._game_library_table
        release_id = table.get_children()[0]

        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "disabled",
        )
        table.selection_set(release_id)
        table.focus(release_id)
        self.root.update()
        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "normal",
        )

        table.focus_set()
        table.event_generate("<Return>")
        self._pump_until(
            lambda: self.window._game_overview_release_id == release_id,
        )
        self.assertEqual(
            self.window.workspace_title.get(),
            "Game overview · Navigation Test Game",
        )
        self.assertEqual(
            self.window._workspace_nav_buttons["Games"].cget("style"),
            "NavActive.TButton",
        )

        self.window._workspace_back()
        self._pump_until(lambda: self.window._browsing_game_library)
        self.assertEqual(self.window.workspace_title.get(), "Game library")

    def test_open_selected_button_opens_the_focused_release(self):
        table = self.window._game_library_table
        release_id = table.get_children()[0]
        table.selection_set(release_id)
        table.focus(release_id)
        self.root.update()
        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "normal",
        )

        self.window._toggle_game_library_table()
        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "disabled",
        )
        self.window._toggle_game_library_table()
        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "disabled",
        )

        table.selection_set(release_id)
        table.focus(release_id)
        self.root.update()

        self.window._game_library_open_selected_button.invoke()

        self.assertEqual(self.window._game_overview_release_id, release_id)
        self.root.update()
        self.assertTrue(self.window._game_overview_frame.winfo_ismapped())

    def test_library_actions_remain_visible_and_operable_at_900_by_650(self):
        self.root.geometry("900x650+0+0")
        self.root.update()
        actions = self.window._game_library_table_toggle.master

        for expected_mode in (True, False, True):
            self.root.update()
            self.assertEqual(self.window._game_library_table_mode, expected_mode)
            for button in actions.winfo_children():
                with self.subTest(button=button.cget("text"), mode=expected_mode):
                    self.assertTrue(button.winfo_ismapped())
                    self.assertGreaterEqual(
                        button.winfo_width(), button.winfo_reqwidth(),
                    )
                    self.assertLessEqual(
                        button.winfo_rootx() + button.winfo_width(),
                        self.root.winfo_rootx() + self.root.winfo_width(),
                    )
                    self.assertLessEqual(
                        button.winfo_rooty() + button.winfo_height(),
                        self.root.winfo_rooty() + self.root.winfo_height(),
                    )
            self.window._game_library_table_toggle.invoke()

    def test_narrow_filters_are_visible_and_keep_release_scoping(self):
        self.window.sqlite_catalog.import_records([
            {
                "id": "library-ux-revision",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "revision": "1.01",
                "path": "revision.png",
                "file_name": "revision.png",
                "related": [],
            },
            {
                "id": "library-ux-other",
                "game": "Other Test Game",
                "game_serial": "SLES-54321",
                "path": "other.png",
                "file_name": "other.png",
                "related": [],
            },
        ])
        self.root.geometry("900x650+0+0")
        self.window.open_game_library()
        self.root.update()
        search_filters = self.window._universal_search_filters_frame
        font = tkinter.font.nametofont("TkTextFont", root=self.root)
        for sidebar_width in (176, 300):
            self.window._workspace_sidebar.configure(width=sidebar_width)
            self.root.update()
            for label, picker in (
                ("All results", self.window._universal_result_type_widget),
                ("All games", self.window._universal_game_picker),
                ("All releases", self.window._universal_release_picker),
            ):
                with self.subTest(picker=label, sidebar_width=sidebar_width):
                    caption = picker.master.winfo_children()[0]
                    self.assertTrue(caption.winfo_ismapped())
                    self.assertGreaterEqual(
                        caption.winfo_width(), caption.winfo_reqwidth(),
                    )
                    self.assertTrue(picker.winfo_ismapped())
                    self.assertGreaterEqual(picker.winfo_width(), font.measure(label) + 30)
                    self.assertLessEqual(
                        picker.winfo_rootx() + picker.winfo_width(),
                        search_filters.winfo_rootx() + search_filters.winfo_width(),
                    )

        game_label = next(
            label for label, identity in self.window._universal_game_filter_ids.items()
            if identity == ("serial", "SLUS-12345")
        )
        self.window._universal_game_picker.set(game_label)
        self.window._universal_game_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertTrue(self.window._browsing_game_library)
        self.assertEqual(len(self.window._game_library_rows), 2)

        release_label = next(
            label for label in self.window._universal_release_filter_ids
            if "1.01" in label
        )
        release_id = self.window._universal_release_filter_ids[release_label]
        self.window._universal_release_picker.set(release_label)
        self.window._universal_release_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertTrue(self.window._browsing_game_library)
        self.assertEqual(
            [row["id"] for row in self.window._game_library_rows], [release_id],
        )
        self.window._universal_release_picker.set("All releases")
        self.window._universal_release_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertTrue(self.window._browsing_game_library)
        self.assertEqual(len(self.window._game_library_rows), 2)


if __name__ == "__main__":
    unittest.main()

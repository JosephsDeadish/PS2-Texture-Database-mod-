import gc
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

import app
from app import TextureDatabaseApp
from database import SQLiteCatalog


@unittest.skipIf(app.tk is None, "Tkinter unavailable")
class ReviewGalleryNavigationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(dir=".")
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
        image_path = Path(self.directory.name).resolve() / "texture.png"
        Image.new("RGBA", (16, 16), "red").save(image_path)
        self.catalog.import_records([
            {
                "id": f"{revision}-{index:02}", "game": "Review Game",
                "game_serial": "SLUS-12345", "revision": revision,
                "executable_crc": crc, "file_name": f"{index:02}.png",
                "pcsx2_identifier": f"target-{index:02}",
                "pcsx2_identifier_explicit": True,
                **({"path": str(image_path), "source_kind": "dump"}
                   if index == 29 and revision == "1.00" else {}),
            }
            for revision, crc in (("1.00", "11111111"), ("1.01", "22222222"))
            for index in range(30)
        ])
        self.release = self.catalog.connection.execute(
            "SELECT id FROM games WHERE title=? AND revision=?",
            ("Review Game", "1.00"),
        ).fetchone()[0]

    def cleanup(self):
        self.window._cleanup_working_database()
        self.root.destroy()
        gc.collect()

    def pump(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for GUI work")

    def select_review_texture(self):
        window = self.window
        window.open_release_review(self.release, queue_label="Documentation gaps")
        self.pump(lambda: window._review_center_query_task is None)
        window._review_center_search.set("29.png")
        window._review_center_reset_page()
        self.pump(lambda: window._review_center_query_task is None)
        iid = window._review_center_table.get_children()[0]
        window._review_center_table.selection_set(iid)
        window._review_center_selection_changed()
        return window._review_center_selection_keys()

    def test_review_inspector_stays_in_context_and_handles_missing_image(self):
        window = self.window
        selected = self.select_review_texture()
        inspectors = []
        inspector_type = app.TextureInspectorWindow

        def create_inspector(*args, **kwargs):
            inspector = inspector_type(*args, **kwargs)
            inspectors.append(inspector)
            return inspector

        with patch("app.TextureInspectorWindow", side_effect=create_inspector) as create:
            window._review_center_inspect_button.invoke()
            self.assertEqual(create.call_count, 1)
            inspector = inspectors[0]
            try:
                self.pump(lambda: inspector.image is not None)
                self.assertEqual(inspector.texture_id, "1.00-29")
                self.assertEqual(window._review_center_selection_keys(), selected)
                self.assertTrue(window._review_center_frame.winfo_ismapped())
            finally:
                inspector.close()
        self.catalog.connection.execute(
            "UPDATE texture_file_versions SET available=0 WHERE texture_id=?",
            ("1.00-29",),
        )
        self.catalog.connection.commit()
        with patch("app.messagebox.showinfo") as notice:
            window._review_center_inspect_button.invoke()
        self.assertIn("No local image versions", notice.call_args.args)
        self.assertEqual(window._review_center_selection_keys(), selected)

    def test_delayed_gallery_navigation_back_and_forward_preserves_exact_context(self):
        window = self.window
        self.root.geometry("900x650")
        if window.view_mode != "gallery":
            window._toggle_gallery_view()
        window.page_size = 10
        selected = self.select_review_texture()
        started = threading.Event()
        release_worker = threading.Event()
        self.addCleanup(release_worker.set)
        open_reader = SQLiteCatalog.open_reader

        def delayed_reader(filename):
            started.set()
            release_worker.wait(5)
            return open_reader(filename)

        with patch.object(SQLiteCatalog, "open_reader", side_effect=delayed_reader):
            window._review_center_open_button.invoke()
            self.assertTrue(started.wait(2))
            self.assertTrue(window._workspace_history)
            release_worker.set()
            self.pump(lambda: window._sqlite_query_task is None
                      and window._sqlite_query_pending is None)
        self.assertEqual(window.current_page, 3)
        self.assertEqual(window._detail_id, "1.00-29")
        self.assertEqual(window._current_main_selection(), ["1.00-29"])
        self.assertEqual(window._sqlite_release_filters[window.release_filter.get()], self.release)
        self.root.update()
        layout = window._main_gallery_layout
        index = window._gallery_visible_ids.index("1.00-29")
        row = index // layout["columns"]
        top, bottom = layout["offsets"][row:row + 2]
        viewport = window.main_gallery_canvas
        self.assertGreaterEqual(top, viewport.canvasy(0) - 2)
        if bottom - top <= viewport.winfo_height():
            self.assertLessEqual(bottom, viewport.canvasy(0) + viewport.winfo_height() + 2)
        window._workspace_back()
        self.pump(lambda: window._review_center_query_task is None)
        self.assertEqual(window._review_center_release_id, self.release)
        self.assertEqual(window._review_center_filter.get(), "Documentation gaps")
        self.assertEqual(window._review_center_search.get(), "29.png")
        self.assertEqual(window._review_center_selection_keys(), selected)
        window._workspace_forward()
        self.pump(lambda: window._sqlite_query_task is None
                  and window._sqlite_query_pending is None)
        self.assertEqual(window._current_main_selection(), ["1.00-29"])
        self.assertEqual(window._sqlite_release_filters[window.release_filter.get()], self.release)

    def test_table_navigation_and_stale_review_inspection(self):
        window = self.window
        if window.view_mode == "gallery":
            window._toggle_gallery_view()
        self.select_review_texture()
        with patch.object(window, "_active_sqlite_catalog", return_value=object()), \
                patch.object(window, "show_texture_inspector") as inspect:
            window._review_center_inspect_button.invoke()
            inspect.assert_not_called()
        window._review_center_open_button.invoke()
        self.pump(lambda: window._sqlite_query_task is None
                  and window._sqlite_query_pending is None)
        self.assertEqual(window._detail_id, "1.00-29")
        self.assertEqual(window.table.selection(), ("1.00-29",))
        window._workspace_back()
        self.pump(lambda: window._review_center_query_task is None)
        self.assertEqual(window._review_center_search.get(), "29.png")

    def test_entity_gallery_scroll_and_keyboard_navigation(self):
        window = self.window
        self.root.geometry("900x650")
        entity = self.catalog.create_entity("Scrollable Character", "Character")
        for index in range(30):
            self.catalog.associate_texture(f"1.00-{index:02}", entity, role="Body")
        window.open_encyclopedia()
        window._encyclopedia_search_var.set("Scrollable Character")
        window._encyclopedia_search(reset=True)
        window._encyclopedia_open_entity(entity)
        if not window._gallery_entity_view:
            window._encyclopedia_toggle_gallery()
        self.root.update()
        canvas = window._encyclopedia_gallery_canvas
        visible = list(window._gallery_entries["entity"])
        self.assertEqual(len(visible), app.MAX_GALLERY_ITEMS)
        first_card = window._gallery_cards[("entity", visible[0])]
        first_card["name"].event_generate("<Button-5>")
        self.root.update()
        self.assertGreater(canvas.yview()[0], 0, (
            canvas.winfo_ismapped(), canvas.winfo_height(), canvas.bbox("all"),
            first_card["name"].winfo_ismapped(),
        ))
        canvas.yview_moveto(0)
        window._gallery_card_click("entity", visible[0], app.SimpleNamespace(state=0))
        canvas.focus_force()
        canvas.event_generate("<End>")
        self.root.update()
        self.assertEqual(window._encyclopedia_collection.selection(), (visible[-1],))
        self.assertGreater(canvas.yview()[0], 0)
        with patch.object(window, "show_texture_inspector") as inspect:
            canvas.event_generate("<Return>")
            inspect.assert_called_once_with(texture_id=visible[-1])

        contents = window._encyclopedia_gallery_contents
        with patch.object(contents, "winfo_width", return_value=1800):
            window._gallery_parent_configured(None, "entity", contents, canvas)
        self.assertEqual(contents.columnconfigure(5)["weight"], 1)
        with patch.object(contents, "winfo_width", return_value=300):
            window._gallery_parent_configured(None, "entity", contents, canvas)
        self.assertEqual(contents.columnconfigure(5)["weight"], 0)


if __name__ == "__main__":
    unittest.main()

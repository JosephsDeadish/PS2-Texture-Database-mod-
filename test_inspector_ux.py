import time
import tkinter as tk
import unittest
from tkinter import ttk
from unittest.mock import patch

from PIL import Image

from texture_inspector import TextureInspectorWindow


class InspectorUxTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.actions = []
        self.version = {
            "id": "version-1", "local_path": "example.png", "available": True,
            "classification": "original", "width": 64, "height": 32,
        }
        self.decoder = patch(
            "texture_inspector.decode_local_image",
            side_effect=lambda _path: (
                Image.new("RGBA", (64, 32), (1, 2, 3, 255)),
                {"width": 64, "height": 32, "format": "PNG", "has_alpha": False},
            ),
        )
        self.decoder.start()
        self.inspector = TextureInspectorWindow(
            self.root, [self.version], texture={"description": "Original notes"},
            on_annotate=lambda version: self.actions.append(("atlas", version)),
            on_document=lambda: self.actions.append("edit"),
            on_refresh_documentation=lambda: {"description": "Refreshed notes"},
            on_review_lod=lambda: self.actions.append("lod"),
        )
        self.inspector.window.geometry("680x480")
        self.wait_for(lambda: self.inspector.image is not None)

    def tearDown(self):
        self.inspector.close()
        self.root.destroy()
        self.decoder.stop()

    def wait_for(self, condition):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.root.update()
            if condition():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for inspector")

    def button(self, text):
        def find(parent):
            for child in parent.winfo_children():
                if child.winfo_class() == "TButton" and child.cget("text") == text:
                    return child
                result = find(child)
                if result:
                    return result
            return None

        result = find(self.inspector.window)
        self.assertIsNotNone(result, text)
        return result

    def assert_visible(self, widget):
        self.assertTrue(widget.winfo_ismapped())
        parent = widget.master
        while parent is not None:
            self.assertGreaterEqual(widget.winfo_rootx(), parent.winfo_rootx())
            self.assertGreaterEqual(widget.winfo_rooty(), parent.winfo_rooty())
            self.assertLessEqual(
                widget.winfo_rootx() + widget.winfo_width(),
                parent.winfo_rootx() + parent.winfo_width(),
            )
            self.assertLessEqual(
                widget.winfo_rooty() + widget.winfo_height(),
                parent.winfo_rooty() + parent.winfo_height(),
            )
            if parent == self.inspector.window:
                break
            parent = parent.master

    def test_narrow_controls_and_documentation_actions(self):
        inspector = self.inspector
        self.assertTrue(inspector._controls_wrapped)
        self.assertGreater(inspector.canvas.winfo_height(), 60)
        for widget in (
            inspector.version_picker, inspector.compare_picker, inspector.compare_button,
            inspector.mode_picker, inspector.background_picker, inspector.documentation_text,
            *(self.button(text) for text in (
                "Fit", "100%", "Atlas regions", "Edit documentation…",
                "Refresh", "Review LOD family…",
            )),
        ):
            self.assert_visible(widget)
        self.button("Edit documentation…").invoke()
        self.button("Refresh").invoke()
        self.button("Review LOD family…").invoke()
        self.button("Atlas regions").invoke()
        self.assertIn("Refreshed notes", inspector.documentation_text.get("1.0", "end"))
        self.assertEqual(self.actions, ["edit", "lod", ("atlas", self.version)])

    def test_keyboard_focus_and_scroll_advanced_identifiers(self):
        inspector = self.inspector
        inspector.advanced_section.toggle_button.focus_force()
        self.root.update()
        inspector.advanced_section.toggle_button.event_generate("<KeyPress-space>")
        inspector.advanced_section.toggle_button.event_generate("<KeyRelease-space>")
        self.root.update()
        self.assertTrue(inspector.advanced_section.expanded)
        self.assert_visible(inspector.advanced_section.toggle_button)
        entry = inspector.advanced_panel.grid_slaves(row=8, column=1)[0]
        entry.focus_force()
        self.root.update()
        view = inspector.advanced_panel.master
        self.assertGreater(view.yview()[0], 0)
        self.assertGreaterEqual(entry.winfo_rooty(), view.winfo_rooty())
        self.assertLessEqual(
            entry.winfo_rooty() + entry.winfo_height(),
            view.winfo_rooty() + view.winfo_height(),
        )
        copy = inspector.advanced_panel.grid_slaves(row=8, column=2)[0]
        copy.focus_force()
        self.root.update()
        copy.event_generate("<KeyPress-space>")
        copy.event_generate("<KeyRelease-space>")
        self.root.update()
        self.assertEqual(inspector.window.clipboard_get(), "unavailable")

    def test_keyboard_canvas_controls_and_documentation_theme(self):
        inspector = self.inspector
        inspector.actual_size()
        inspector.canvas.focus_force()
        self.root.update()
        inspector.canvas.event_generate("<KeyPress-plus>")
        self.root.update()
        self.assertAlmostEqual(inspector.scale, 1.2)
        pan = inspector.pan_x
        inspector.canvas.event_generate("<KeyPress-Right>")
        self.root.update()
        self.assertAlmostEqual(inspector.pan_x, pan + 32)
        inspector.canvas.event_generate("<KeyPress-0>")
        self.root.update()
        self.assertEqual(inspector.scale, 1)
        self.assertEqual(inspector.pan_x, 0)
        inspector.canvas.event_generate("<KeyPress-f>")
        self.root.update()
        self.assertTrue(inspector.fit)
        style = ttk.Style(inspector.window)
        style.configure("TEntry", fieldbackground="#252e3a", foreground="#e8edf5")
        inspector.documentation_text.event_generate("<<ThemeChanged>>")
        self.root.update()
        self.assertEqual(inspector.documentation_text.cget("background"), "#252e3a")
        self.assertEqual(inspector.documentation_text.cget("foreground"), "#e8edf5")

    def test_resize_preserves_zoom_and_restores_single_row(self):
        inspector = self.inspector
        self.button("100%").invoke()
        self.assertEqual(inspector.scale, 1)
        inspector.window.geometry("1000x760")
        self.root.update()
        self.assertFalse(inspector._controls_wrapped)
        self.assertEqual(inspector.scale, 1)
        self.assert_visible(self.button("Atlas regions"))
        self.button("Fit").invoke()
        inspector.window.geometry("680x480")
        self.root.update()
        self.assertTrue(inspector._controls_wrapped)
        self.assertLessEqual(inspector.image_box[2], inspector.canvas.winfo_width())
        self.assertLessEqual(inspector.image_box[3], inspector.canvas.winfo_height())


if __name__ == "__main__":
    unittest.main()

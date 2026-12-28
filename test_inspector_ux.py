import time
import tkinter as tk
import unittest
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from texture_inspector import TextureComparisonWindow, TextureInspectorWindow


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
        self.decode_mock = self.decoder.start()
        self.inspector = TextureInspectorWindow(
            self.root, [self.version], texture={"description": "Original notes"},
            on_annotate=lambda version: self.actions.append(("atlas", version)),
            on_document=lambda: self.actions.append("edit"),
            on_refresh_documentation=lambda: {"description": "Refreshed notes"},
            on_review_lod=lambda: self.actions.append("lod"),
            on_review_versions=lambda: self.actions.append("versions"),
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
        boundary = widget.winfo_toplevel()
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
            if parent == boundary:
                break
            parent = parent.master

    def test_parent_destruction_cancels_pending_decode_callbacks(self):
        parent = tk.Toplevel(self.root)
        inspector = TextureInspectorWindow(parent, [self.version])
        comparison = TextureComparisonWindow(parent, self.version, self.version)
        self.assertIsNotNone(inspector._load_poll_after_id)
        self.assertIsNotNone(comparison._load_poll_after_id)
        parent.destroy()
        self.root.update()
        for workspace in (inspector, comparison):
            self.assertTrue(workspace._closed)
            self.assertIsNone(workspace._load_poll_after_id)
            self.assertTrue(workspace._load_results.empty())
            workspace.close()
        self.assertIsNone(inspector.photo)
        self.assertEqual(comparison.photos, [None, None])

    def test_narrow_controls_and_documentation_actions(self):
        inspector = self.inspector
        self.assertGreater(inspector.canvas.winfo_height(), 90)
        for widget in (
            inspector.version_picker, inspector.compare_picker, inspector.compare_button,
            inspector.previous_version_page_button, inspector.next_version_page_button,
            inspector.pin_version_button,
            inspector.mode_picker, inspector.background_picker, inspector.evidence_label,
            inspector.review_actions, inspector.documentation_section.toggle_button,
            *(self.button(text) for text in (
                "Fit", "100%", "Atlas regions", "Edit documentation…",
                "Refresh", "Review LOD family…", "Review local versions…",
            )),
        ):
            self.assert_visible(widget)
        self.assertFalse(inspector.documentation_text.winfo_ismapped())
        self.button("Edit documentation…").invoke()
        self.button("Refresh").invoke()
        self.button("Review LOD family…").invoke()
        self.button("Review local versions…").invoke()
        self.button("Atlas regions").invoke()
        self.assertIn("Refreshed notes", inspector.documentation_text.get("1.0", "end"))
        self.assertFalse(inspector.documentation_text.winfo_ismapped())
        inspector.documentation_section.toggle()
        self.root.update()
        self.assert_visible(inspector.documentation_text)
        inspector.documentation_section.toggle()
        self.root.update()
        self.assert_visible(inspector.review_actions)
        self.assertEqual(self.actions, ["edit", "lod", "versions", ("atlas", self.version)])

    def test_populated_evidence_keeps_compact_preview_usable_in_both_themes(self):
        self.decode_mock.side_effect = lambda _path: (
            Image.new("RGBA", (128, 96), (1, 2, 3, 255)),
            {
                "width": 128, "height": 96, "format": "PNG",
                "has_alpha": True, "transparent_pixels": 128,
            },
        )
        version = dict(
            self.version, local_path="C:/Textures/Original/Dumps/organized/wood.png",
            source_kind="dump", dump_organization="organized",
            workflow_status="confirmed", classification_status="confirmed",
            is_preferred=True,
        )
        inspector = TextureInspectorWindow(
            self.root, [version],
            texture={
                "id": "wood", "display_name": "Oak Wood",
                "description": "A documented wood texture used for tree trunks.",
                "entity_associations": [{
                    "name": "Ancient Oak", "role": "Trunk", "usage_context": "Forest",
                }],
            },
            on_document=lambda: None, on_refresh_documentation=lambda: {},
            on_review_lod=lambda: None, on_review_versions=lambda: None,
        )
        try:
            self.wait_for(lambda: inspector.image is not None)
            style = ttk.Style(inspector.window)
            style.theme_use("clam")
            for theme, background, foreground, field in (
                ("light", "#f5f6f8", "#17212d", "#ffffff"),
                ("dark", "#252e3a", "#e8edf5", "#303b49"),
            ):
                style.configure("TFrame", background=background)
                style.configure("TLabel", background=background, foreground=foreground)
                style.configure("TLabelframe", background=background)
                style.configure(
                    "TLabelframe.Label", background=background, foreground=foreground,
                )
                style.configure("TButton", background=background, foreground=foreground)
                style.configure(
                    "TCombobox", fieldbackground=field, foreground=foreground,
                )
                for geometry in ("680x480", "1000x760"):
                    with self.subTest(theme=theme, geometry=geometry):
                        inspector.window.geometry(geometry)
                        self.root.update()
                        self.assertGreater(inspector.canvas.winfo_height(), 90)
                        self.assertIn("Folder hint: organized", inspector.image_info.get())
                        self.assertIn("Source: dump", inspector.status.get())
                        self.assertIn("128 × 96 · PNG", inspector.image_info.get())
                        self.assertFalse(inspector.documentation_text.winfo_ismapped())
                        for button in inspector.review_action_buttons:
                            self.assert_visible(button)
            inspector.documentation_section.toggle()
            self.root.update()
            self.assert_visible(inspector.documentation_text)
            self.assert_visible(inspector.review_actions)
        finally:
            inspector.close()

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

    def test_version_identity_documentation_and_review_action(self):
        inspector = TextureInspectorWindow(
            self.root, [
                dict(self.version, classification_status="confirmed", is_preferred=True),
                dict(self.version, id="version-2", local_path="replacement.png",
                     classification="replacement", classification_status="suggested"),
            ],
            texture={"id": "target", "display_name": "Door", "file_name": "Exact-01.png"},
            on_review_versions=lambda: self.actions.append("versions"),
        )
        try:
            inspector.window.geometry("680x480")
            self.wait_for(lambda: inspector.image is not None)
            self.assertIn("Name: Door", inspector.documentation_text.get("1.0", "end"))
            self.assertIn("Classification confirmed", inspector.version.get())
            self.assertIn("Preferred preview", inspector.version.get())
            self.assertEqual(inspector._advanced_values["PCSX2 filename"].get(), "Exact-01.png")
            inspector.version_picker.current(1)
            inspector._version_changed()
            self.assertIn("Classification suggested", inspector.version.get())
            self.assertEqual(inspector._advanced_values["Local version ID"].get(), "version-2")
            next(
                button for button in inspector.review_action_buttons
                if button.cget("text") == "Review local versions…"
            ).invoke()
            self.assertEqual(self.actions, ["versions"])
        finally:
            inspector.close()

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
        inspector._layout_controls(SimpleNamespace(width=200))
        self.assertTrue(inspector._controls_wrapped)
        inspector._layout_controls(SimpleNamespace(width=inspector.window.winfo_width()))
        self.root.update()
        self.assertFalse(inspector._controls_wrapped)
        self.assertLessEqual(inspector.image_box[2], inspector.canvas.winfo_width())
        self.assertLessEqual(inspector.image_box[3], inspector.canvas.winfo_height())

    def test_long_version_names_keep_identity_and_navigation_visible(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        long_name = "texture-" + "very-long-name-" * 35 + ".png"
        versions = [
            dict(self.version, local_path=long_name, classification_status="confirmed"),
            dict(self.version, id="version-2", local_path="replacement.png",
                 classification="replacement", classification_status="suggested"),
        ]
        inspector = TextureInspectorWindow(
            self.root, versions, on_document=lambda: None,
            on_review_lod=lambda: None, on_review_versions=lambda: None,
            on_refresh_documentation=lambda: {}, on_annotate=lambda _version: None,
        )
        try:
            self.wait_for(lambda: inspector.image is not None)
            self.assertTrue(inspector.version.get().startswith("Original · Classification confirmed"))
            self.assertTrue(inspector.compare_version.get().startswith(
                "Replacement · Classification suggested"
            ))
            inspector.pin_version_button.invoke()
            self.assertIn(long_name, inspector.compare_version.get())
            inspector.version_picker.current(1)
            inspector._version_changed()
            for background, foreground in (("#ffffff", "#111111"), ("#252e3a", "#e8edf5")):
                style.configure("TEntry", fieldbackground=background, foreground=foreground)
                for geometry in ("680x480", "900x650", "1400x900"):
                    with self.subTest(background=background, geometry=geometry):
                        inspector.window.geometry(geometry)
                        self.root.update()
                        for widget in (
                            inspector.version_picker, inspector.compare_picker,
                            inspector.compare_button, inspector.pin_version_button,
                            inspector.previous_version_page_button,
                            inspector.next_version_page_button, inspector.pin_hint_label,
                            inspector.documentation_section.toggle_button,
                            inspector.evidence_label, inspector.review_actions,
                            inspector.canvas,
                        ):
                            self.assertTrue(widget.winfo_ismapped())
                            self.assertLessEqual(
                                widget.winfo_rootx() + widget.winfo_width(),
                                inspector.window.winfo_rootx() + inspector.window.winfo_width(),
                            )
                            self.assertLessEqual(
                                widget.winfo_rooty() + widget.winfo_height(),
                                inspector.window.winfo_rooty() + inspector.window.winfo_height(),
                            )
                        self.assertGreater(inspector.canvas.winfo_height(), 90)
                        self.assertGreaterEqual(
                            inspector.pin_hint_label.winfo_width(),
                            inspector.pin_hint_label.winfo_reqwidth(),
                        )
                        if geometry == "900x650":
                            self.assertGreater(inspector.version_picker.winfo_width(), 400)
            with patch("texture_inspector.TextureComparisonWindow") as compare:
                inspector.compare_button.invoke()
            self.assertEqual(compare.call_args.args[1:3], (versions[0], versions[1]))
        finally:
            inspector.close()

    def test_comparison_rendered_controls_blend_and_keyboard_at_sizes_and_themes(self):
        other = dict(self.version, id="version-2", local_path="other.png",
                     classification="replacement")
        self.decode_mock.side_effect = lambda path: (
            Image.new("RGBA", (64, 32), (240, 20, 10, 255)
                      if path == "example.png" else (10, 30, 230, 255)),
            {"width": 64, "height": 32, "format": "PNG", "has_alpha": False},
        )
        comparison = TextureComparisonWindow(self.root, self.version, other)
        try:
            self.wait_for(lambda: all(comparison.images))
            style = ttk.Style(comparison.window)
            style.theme_use("clam")
            for theme, background, foreground in (
                ("light", "#ffffff", "#111111"),
                ("dark", "#252e3a", "#e8edf5"),
            ):
                style.configure("TFrame", background=background)
                style.configure("TLabel", background=background, foreground=foreground)
                style.configure("TLabelframe", background=background)
                style.configure("TLabelframe.Label", background=background, foreground=foreground)
                style.configure("TEntry", fieldbackground=background, foreground=foreground)
                for geometry in ("680x480", "1400x900"):
                    with self.subTest(theme=theme, geometry=geometry):
                        comparison.window.geometry(geometry)
                        comparison.mode.set("Side by side")
                        comparison.fit_to_view()
                        self.root.update()
                        for widget in (
                            comparison.layout_picker, comparison.background_picker,
                            comparison.opacity_scale, comparison.evidence_frame,
                            comparison.status_label,
                            comparison.help_label, *comparison.canvases,
                        ):
                            self.assertTrue(widget.winfo_ismapped())
                            self.assertGreater(widget.winfo_width(), 1)
                            self.assertGreaterEqual(widget.winfo_rootx(), comparison.window.winfo_rootx())
                            self.assertLessEqual(
                                widget.winfo_rootx() + widget.winfo_width(),
                                comparison.window.winfo_rootx() + comparison.window.winfo_width(),
                            )
                            self.assertLessEqual(
                                widget.winfo_rooty() + widget.winfo_height(),
                                comparison.window.winfo_rooty() + comparison.window.winfo_height(),
                            )
                        if geometry == "680x480":
                            self.assertTrue(comparison._evidence_compact)
                            self.assertGreaterEqual(
                                comparison.evidence_frame.winfo_width(),
                                comparison.evidence_frame.winfo_reqwidth(),
                            )
                            for widgets in comparison._evidence_rows:
                                for widget in widgets:
                                    self.assertLessEqual(
                                        widget.winfo_rootx() + widget.winfo_width(),
                                        comparison.evidence_frame.winfo_rootx()
                                        + comparison.evidence_frame.winfo_width(),
                                    )
                        else:
                            self.assertFalse(comparison._evidence_compact)
                        self.assertGreater(comparison.canvases[0].winfo_height(), 60)
                        comparison.mode.set("Overlay")
                        self.root.update()
                        comparison.opacity.set(0)
                        self.root.update()
                        self.assertEqual(comparison.window.tk.call(
                            str(comparison.photos[0]), "get", 10, 10,
                        ), (240, 20, 10))
                        comparison.opacity.set(100)
                        self.root.update()
                        self.assertEqual(comparison.window.tk.call(
                            str(comparison.photos[0]), "get", 10, 10,
                        ), (10, 30, 230))
                        comparison.actual_size()
                        canvas = comparison._overlay_canvas
                        canvas.focus_force()
                        self.root.update()
                        canvas.event_generate("<KeyPress-plus>")
                        self.root.update()
                        self.assertAlmostEqual(comparison.scale, 1.2)
                        canvas.event_generate("<KeyPress-Right>")
                        self.root.update()
                        self.assertEqual(comparison.offset[0], 32)
                        canvas.event_generate("<KeyPress-f>")
                        self.root.update()
                        self.assertTrue(comparison.fit)
                        self.assertEqual(comparison.offset, [0.0, 0.0])
                        self.assertLessEqual(64 * comparison.scale, canvas.winfo_width())
                        self.assertLessEqual(32 * comparison.scale, canvas.winfo_height())
        finally:
            comparison.close()


if __name__ == "__main__":
    unittest.main()

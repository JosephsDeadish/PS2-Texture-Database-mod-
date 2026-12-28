import gc
import hashlib
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from tkinter import ttk

from database import SQLiteCatalog
from texture_inspector import (
    AtlasAnnotationWindow,
    AtlasRegionSearchWindow,
    TextureComparisonWindow,
    TextureInspectorWindow,
    _recorded_workflow,
)


class TextureInspectorGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import tkinter as tk
            tk.TkVersion
        except (ImportError, RuntimeError) as error:
            raise unittest.SkipTest(f"Tkinter is unavailable: {error}")
        cls.tk = tk

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        directory = Path(self.temporary.name)
        self.original_path = directory / "synthetic-atlas-original.png"
        self.replacement_path = directory / "synthetic-atlas-replacement.png"
        self.unsupported_path = directory / "unsupported-image.bin"
        self.unsupported_path.write_bytes(b"not an image")

        with Image.new("RGBA", (96, 64), (0, 0, 0, 0)) as atlas:
            for y in range(64):
                for x in range(96):
                    atlas.putpixel(
                        (x, y),
                        (x, y * 3, 255 - x, 0 if x < 48 else 127 if y < 32 else 255),
                    )
            atlas.save(self.original_path)
        with Image.new("RGBA", (64, 48), (35, 100, 220, 180)) as replacement:
            replacement.save(self.replacement_path)

        self.catalog = SQLiteCatalog(directory / "catalog.sqlite")
        self.catalog.import_records([self._record(self.original_path, "dump")])
        self.catalog.attach_file_versions((
            ("atlas-target", self._record(self.replacement_path, "replacement")),
        ))
        self.versions = self.catalog.file_versions("atlas-target")
        self.versions.sort(key=lambda version: version["classification"])
        self.root = self.tk.Tk()
        self.root.geometry("1280x900")
        self.windows = []
        self.addCleanup(self._close_windows)

    @staticmethod
    def _record(path: Path, source_kind: str) -> dict:
        return {
            "id": "atlas-target",
            "game": "Synthetic Game",
            "game_serial": "SLUS-00001",
            "executable_crc": "A1B2C3D4",
            "region": "NTSC-U",
            "revision": "1.00",
            "path": str(path),
            "file_name": "000000000000ABCD.png",
            "pcsx2_identifier": "000000000000ABCD",
            "pcsx2_identifier_explicit": True,
            "source_kind": source_kind,
            "width": 96 if source_kind == "dump" else 64,
            "height": 64 if source_kind == "dump" else 48,
            "image_format": "png",
            "file_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "decoded_pixel_hash": "",
            "rgb_hash": "",
            "alpha_hash": "",
            "perceptual_hash": "",
            "description": "Synthetic test atlas",
            "tags": ["synthetic"],
            "related": [],
        }

    def _close_windows(self):
        for window in self.windows:
            if not getattr(window, "_closed", True):
                window.close()
        for child in list(self.root.winfo_children()):
            try:
                child.destroy()
            except self.tk.TclError:
                pass
        try:
            self.root.destroy()
        except self.tk.TclError:
            pass
        self.catalog.close()
        gc.collect()

    def _track_window(self, window):
        self.windows.append(window)
        return window

    def _pump_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(0.01)
        self.root.update()
        self.assertTrue(predicate(), "Timed out waiting for the Tk image worker.")

    def test_inspector_channels_zoom_pan_pixel_and_backgrounds(self):
        inspector = self._track_window(TextureInspectorWindow(self.root, self.versions))
        self._pump_until(lambda: inspector.image is not None)
        self.assertIn("96 × 64", inspector.image_info.get())
        self.assertEqual(inspector.metadata["format"], "PNG")

        for mode, expected in (
            ("RGBA", (30, 60, 225, 0)),
            ("RGB", (30, 60, 225, 255)),
            ("Alpha", (0, 0, 0, 255)),
            ("Red", (30, 30, 30, 255)),
            ("Green", (60, 60, 60, 255)),
            ("Blue", (225, 225, 225, 255)),
        ):
            inspector.mode.set(mode)
            inspector._draw()
            view = inspector.window.tk.call(
                str(inspector.photo), "get",
                round(30 * inspector.display_scale),
                round(20 * inspector.display_scale),
            )
            color = tuple(int(component) for component in view)
            self.assertEqual(color, expected[:3], mode)

        inspector.fit_to_view()
        self.assertLessEqual(inspector.image_box[2], inspector.canvas.winfo_width())
        self.assertLessEqual(inspector.image_box[3], inspector.canvas.winfo_height())
        inspector.actual_size()
        self.assertEqual(inspector.scale, 1)
        inspector._pixel_at(SimpleNamespace(
            x=inspector.image_box[0] + 30.5,
            y=inspector.image_box[1] + 20.5,
        ))
        self.assertIn("Pixel (30, 20) · RGBA (30, 60, 225, 0)", inspector.status.get())
        inspector._pixel_at(SimpleNamespace(
            x=inspector.image_box[0] - 0.1, y=inspector.image_box[1] + 20.5,
        ))
        self.assertIn("Pixel (30, 20)", inspector.status.get())

        x = round(inspector.image_box[0] + 30.25 * inspector.display_scale)
        y = round(inspector.image_box[1] + 20.25 * inspector.display_scale)
        source_point = (
            (x - inspector.image_box[0]) / inspector.display_scale,
            (y - inspector.image_box[1]) / inspector.display_scale,
        )
        inspector._zoom_at(x, y, 1.2)
        zoomed_point = (
            (x - inspector.image_box[0]) / inspector.display_scale,
            (y - inspector.image_box[1]) / inspector.display_scale,
        )
        self.assertAlmostEqual(source_point[0], zoomed_point[0], delta=1)
        self.assertAlmostEqual(source_point[1], zoomed_point[1], delta=1)
        start = SimpleNamespace(x=x, y=y)
        inspector._pan_start(start)
        inspector._pan_move(SimpleNamespace(x=x + 17, y=y + 9))
        self.assertGreater(inspector.pan_x, 0)

        inspector._pixel_at(SimpleNamespace(x=x, y=y))
        self.assertIn("Pixel (", inspector.status.get())
        inspector.background.set("Black")
        inspector._background_changed()
        self.assertEqual(inspector.canvas.cget("background"), "#000000")
        inspector.background.set("White")
        inspector._background_changed()
        self.assertEqual(inspector.canvas.cget("background"), "#ffffff")
        inspector.background.set("Checkerboard")
        inspector._background_changed()
        self.assertTrue(inspector.canvas.find_withtag("background"))

    def test_inspector_labels_recorded_workflow_separately_from_folder_hint(self):
        version = dict(
            self.versions[-1], classification="replacement",
            classification_status="confirmed", replacement_location="backup",
            workflow_status="confirmed",
        )
        inspector = self._track_window(TextureInspectorWindow(self.root, [version]))
        self._pump_until(lambda: inspector.image is not None)
        self.assertIn("Replacement · Classification confirmed", inspector.version.get())
        self.assertIn("Backup (confirmed)", inspector.version.get())
        self.assertIn("Backup (confirmed) · Folder hint:", inspector.image_info.get())
        self.assertEqual(version["replacement_location"], "backup")
        self.assertEqual(_recorded_workflow({
            "classification": "original", "dump_organization": "organized",
            "workflow_status": "suggested",
        }), "Organized (suggested)")
        self.assertEqual(_recorded_workflow({
            "classification": "unknown", "replacement_location": "backup",
            "workflow_status": "confirmed",
        }), "Workflow unspecified")

    def test_database_backed_inspector_paginates_without_full_catalog_read(self):
        preferred = max(self.versions, key=lambda item: item["id"])
        self.catalog.set_preferred_file_version("atlas-target", preferred["id"])
        inspector = self._track_window(TextureInspectorWindow(
            self.root, [], database=self.catalog, texture_id="atlas-target", page_size=1,
        ))
        with patch.object(
            self.catalog, "file_versions",
            side_effect=AssertionError("unbounded local-version read"),
        ):
            self._pump_until(lambda: inspector.image is not None)
            first_id = inspector.versions[inspector.version_picker.current()]["id"]
            self.assertEqual(first_id, preferred["id"])
            self.assertIn("Page 2 of 2", inspector.version_page_label.get())
            self.assertEqual(len(inspector.versions), 1)
            inspector._toggle_pinned_version()
            self.assertEqual(str(inspector.compare_button["state"]), "disabled")
            inspector._navigate_version_page(-1)
            self._pump_until(lambda: inspector.image is not None)
            self.assertIn("Page 1 of 2", inspector.version_page_label.get())
            self.assertEqual(len(inspector.versions), 1)
            current_id = inspector.versions[inspector.version_picker.current()]["id"]
            self.assertNotEqual(current_id, first_id)
            self.assertEqual(str(inspector.compare_button["state"]), "normal")
            self.assertEqual(str(inspector.compare_picker["state"]), "disabled")
            self.assertIn("Pinned:", inspector.compare_picker.get())
            with patch("texture_inspector.TextureComparisonWindow") as compare:
                inspector.compare_button.invoke()
            self.assertEqual(
                [item["id"] for item in compare.call_args.args[1:3]],
                [first_id, current_id],
            )
            inspector._toggle_pinned_version()
            self.assertEqual(str(inspector.compare_button["state"]), "disabled")

    def test_database_backed_inspector_keeps_stale_rows_visible(self):
        missing = min(self.versions, key=lambda item: item["id"])
        Path(missing["local_path"]).unlink()
        inspector = self._track_window(TextureInspectorWindow(
            self.root, [], database=self.catalog, texture_id="atlas-target", page_size=1,
        ))
        with patch.object(
            self.catalog, "file_versions",
            side_effect=AssertionError("unbounded local-version read"),
        ):
            if inspector._version_offset:
                inspector._navigate_version_page(-1)
            self.assertIn("Page 1 of 2", inspector.version_page_label.get())
            self.assertEqual(len(inspector.versions), 1)
            self.assertFalse(inspector.versions[0]["available"])
            self.assertIn("Local file unavailable", inspector.status.get())
            inspector._navigate_version_page(1)
            self.assertIn("Page 2 of 2", inspector.version_page_label.get())
            self.assertEqual(len(inspector.versions), 1)

    def test_preferred_version_remains_selected_when_not_first_in_page(self):
        preferred = max(self.versions, key=lambda item: item["id"])
        self.catalog.set_preferred_file_version("atlas-target", preferred["id"])
        inspector = self._track_window(TextureInspectorWindow(
            self.root, [], database=self.catalog, texture_id="atlas-target", page_size=2,
        ))
        with patch.object(
            self.catalog, "file_versions",
            side_effect=AssertionError("unbounded local-version read"),
        ):
            self.assertEqual(inspector.version_picker.current(), 1)
            self.assertEqual(
                inspector.versions[inspector.version_picker.current()]["id"],
                preferred["id"],
            )
            self.assertIn("Page 1 of 1", inspector.version_page_label.get())

    def test_inspector_refetches_clamped_page_when_catalog_shrinks(self):
        inspector = self._track_window(TextureInspectorWindow(
            self.root, [], database=self.catalog, texture_id="atlas-target", page_size=1,
        ))
        inspector._navigate_version_page(1)
        self.assertEqual(inspector._version_offset, 1)
        versions = self.catalog.file_versions("atlas-target")
        with self.catalog.transaction() as connection:
            connection.execute(
                "DELETE FROM texture_file_versions WHERE id=?", (versions[0]["id"],)
            )
        inspector._load_version_page(1)
        self.assertEqual(inspector._version_offset, 0)
        self.assertEqual(len(inspector.versions), 1)
        self.assertIn("Page 1 of 1", inspector.version_page_label.get())

    def test_comparison_supports_different_layouts_overlay_and_cleanup(self):
        before = self.original_path.read_bytes(), self.replacement_path.read_bytes()
        original = next(item for item in self.versions if item["classification"] == "original")
        replacement = next(item for item in self.versions if item["classification"] == "replacement")
        comparison = self._track_window(
            TextureComparisonWindow(self.root, original, replacement)
        )
        self._pump_until(lambda: all(image is not None for image in comparison.images))
        self.assertEqual(comparison.images[0].size, (96, 64))
        self.assertEqual(comparison.images[1].size, (64, 48))
        comparison.mode.set("Overlay")
        self.root.update()
        self.assertTrue(hasattr(comparison, "_overlay_canvas"))
        self.assertFalse(comparison.panel.winfo_ismapped())
        self.assertEqual(comparison._evidence_vars[1].get(), original["file_sha256"])
        comparison.mode.set("Side by side")
        self.root.update()
        self.assertTrue(comparison.panel.winfo_ismapped())
        comparison._wheel_zoom(SimpleNamespace(delta=120))
        self.assertGreater(comparison.scale, 0)
        comparison.close()
        self.assertTrue(all(image is None for image in comparison.images))
        self.assertEqual(
            (self.original_path.read_bytes(), self.replacement_path.read_bytes()), before,
        )

    def test_comparison_window_close_protocol_releases_resources(self):
        comparison = self._track_window(
            TextureComparisonWindow(self.root, self.versions[0], self.versions[1])
        )
        self._pump_until(lambda: all(image is not None for image in comparison.images))
        images = list(comparison.images)
        protocol = comparison.window.protocol("WM_DELETE_WINDOW")
        self.assertTrue(protocol)

        comparison.window.tk.call(protocol)
        self.root.update()

        self.assertTrue(comparison._closed)
        self.assertFalse(comparison.window.winfo_exists())
        self.assertFalse(comparison._load_thread.is_alive())
        self.assertEqual(comparison.images, [None, None])
        self.assertEqual(comparison.photos, [None, None])
        for image in images:
            with self.assertRaises(ValueError):
                image.getpixel((0, 0))

    def test_comparison_reports_unexpected_decode_errors(self):
        with patch("texture_inspector.decode_local_image", side_effect=RuntimeError("decode failed")):
            comparison = self._track_window(
                TextureComparisonWindow(self.root, self.versions[0], self.versions[1])
            )
            self._pump_until(lambda: "decode failed" in comparison.status.get())
        self.assertEqual(comparison.images, [None, None])

    def test_comparison_close_during_slow_decode_releases_late_image(self):
        started = threading.Event()
        release = threading.Event()
        decoded = []

        def slow_decode(_path):
            started.set()
            release.wait(5)
            image = Image.new("RGBA", (4, 4))
            decoded.append(image)
            return image, {}

        with patch("texture_inspector.decode_local_image", side_effect=slow_decode):
            comparison = TextureComparisonWindow(self.root, self.versions[0], self.versions[1])
            self.assertTrue(started.wait(5))
            worker = comparison._load_thread
            reference = weakref.ref(comparison)
            try:
                comparison.close()
                self.assertTrue(worker.is_alive())
                del comparison
                gc.collect()
                self.assertIsNone(reference())
            finally:
                release.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(decoded), 1)
            with self.assertRaises(ValueError):
                decoded[0].getpixel((0, 0))

    def test_version_selection_controls_contextual_comparison(self):
        extra = dict(self.versions[1], id="another", local_path=str(self.original_path))
        inspector = self._track_window(
            TextureInspectorWindow(self.root, self.versions + [extra])
        )
        self._pump_until(lambda: inspector.image is not None)
        self.assertTrue(inspector.version_picker.get().startswith("Original · Classification"))
        self.assertIn(self.original_path.name, inspector.version_picker.get())
        self.assertEqual(inspector._compare_indices[inspector.compare_picker.current()], 1)
        inspector.compare_picker.current(1)
        with patch("texture_inspector.TextureComparisonWindow") as comparison:
            inspector.compare_button.invoke()
            comparison.assert_called_once_with(inspector.window, self.versions[0], extra)

        inspector.version_picker.current(1)
        inspector.version_picker.event_generate("<<ComboboxSelected>>")
        self._pump_until(lambda: inspector.image is not None and inspector.image.size == (64, 48))
        self.assertEqual(inspector._compare_indices[inspector.compare_picker.current()], 2)
        with patch("texture_inspector.TextureComparisonWindow") as comparison:
            inspector.compare_button.invoke()
            comparison.assert_called_once_with(inspector.window, self.versions[1], extra)

        inspector.version_picker.current(2)
        inspector.version_picker.event_generate("<<ComboboxSelected>>")
        self._pump_until(lambda: inspector.image is not None and inspector.image.size == (96, 64))
        self.assertNotEqual(
            inspector._compare_indices[inspector.compare_picker.current()], 2,
        )

    def test_inspector_resizes_fit_and_keeps_actions_visible(self):
        inspector = self._track_window(
            TextureInspectorWindow(self.root, self.versions, on_annotate=lambda _version: None)
        )
        self._pump_until(lambda: inspector.image is not None)
        inspector.window.geometry("680x480")
        self.root.update()
        self.assertLessEqual(inspector.image_box[2], inspector.canvas.winfo_width())
        self.assertLessEqual(inspector.image_box[3], inspector.canvas.winfo_height())
        self.assertLessEqual(
            inspector.compare_button.winfo_rootx() + inspector.compare_button.winfo_width(),
            inspector.window.winfo_rootx() + inspector.window.winfo_width(),
        )
        atlas_button = next(
            child for frame in inspector.window.winfo_children()
            for child in frame.winfo_children()
            if child.winfo_class() == "TButton" and child.cget("text") == "Atlas regions"
        )
        self.assertLessEqual(
            atlas_button.winfo_rootx() + atlas_button.winfo_width(),
            inspector.window.winfo_rootx() + inspector.window.winfo_width(),
        )
        self.assertEqual(inspector.file_hash.get(), self.versions[0]["file_sha256"])
        inspector.actual_size()
        inspector.window.geometry("850x600")
        self.root.update()
        self.assertEqual(inspector.scale, 1)
        inspector.fit_to_view()
        inspector.window.geometry("680x480")
        self.root.update()
        self.assertLessEqual(inspector.image_box[2], inspector.canvas.winfo_width())
        self.assertLessEqual(inspector.image_box[3], inspector.canvas.winfo_height())

    def test_inspector_groups_documentation_and_copyable_identifiers(self):
        texture = {
            "id": "target-id",
            "game_serial": "SLUS-00001",
            "executable_crc": "A1B2C3D4",
            "region": "NTSC-U",
            "revision": "1.00",
            "pcsx2_identifier": "000000000000ABCD",
            "description": "A documented atlas.",
            "tags": ["synthetic", "atlas"],
            "categories": [{"name": "Characters"}],
            "entity_associations": [{
                "name": "Hero", "role": "Character", "usage_context": "Portrait",
            }],
        }
        refreshed = dict(texture, description="Updated atlas notes.")
        actions = []
        inspector = self._track_window(TextureInspectorWindow(
            self.root, self.versions, texture=texture,
            on_document=lambda: actions.append("edit"),
            on_refresh_documentation=lambda: refreshed,
            on_review_lod=lambda: actions.append("lod"),
        ))
        self._pump_until(lambda: inspector.image is not None)
        documentation = inspector.documentation_text.get("1.0", "end")
        for expected in (
            "A documented atlas.", "synthetic, atlas", "Characters",
            "Hero · Character · Portrait",
        ):
            self.assertIn(expected, documentation)
        self.assertFalse(inspector.advanced_section.expanded)
        inspector.advanced_section.toggle()
        self.assertTrue(inspector.advanced_section.expanded)
        self.assertEqual(
            inspector._advanced_values["Texture ID"].get(), "target-id",
        )
        self.assertIn(
            "SLUS-00001 · A1B2C3D4 · NTSC-U · 1.00",
            inspector._advanced_values["Game / release identity"].get(),
        )
        inspector._copy_identifier(inspector._advanced_values["Texture ID"].get())
        self.assertEqual(inspector.window.clipboard_get(), "target-id")
        inspector._refresh_documentation()
        self.assertIn(
            "Updated atlas notes.",
            inspector.documentation_text.get("1.0", "end"),
        )
        inspector.on_document()
        inspector.on_review_lod()
        self.assertEqual(actions, ["edit", "lod"])

    def test_advanced_identifiers_scroll_with_wheel_and_keyboard(self):
        identifier = "target-" + "long-identifier-" * 30
        inspector = self._track_window(TextureInspectorWindow(
            self.root, self.versions, texture={"id": identifier},
        ))
        self._pump_until(lambda: inspector.image is not None)
        inspector.window.geometry("680x480")
        inspector.advanced_section.set_expanded(True)
        self.root.update()
        panel = inspector.advanced_panel
        view = panel.master
        entry = panel.grid_slaves(row=0, column=1)[0]
        self.assertEqual(entry.get(), identifier)
        self.assertLess(view.yview()[1], 1)
        initial_top = view.yview()[0]

        entry.event_generate("<MouseWheel>", delta=-120)
        self.root.update()
        self.assertGreater(view.yview()[0], 0)
        entry.event_generate("<Button-4>")
        self.root.update()
        self.assertEqual(view.yview()[0], initial_top)

        view.focus_force()
        self.root.update()
        view.event_generate("<KeyPress-End>")
        self.root.update()
        self.assertEqual(view.yview()[1], 1)
        view.event_generate("<KeyPress-Home>")
        self.root.update()
        self.assertLessEqual(view.yview()[0], initial_top)
        view.event_generate("<KeyPress-Next>")
        self.root.update()
        self.assertGreater(view.yview()[0], 0)

        entry.focus_force()
        self.root.update()
        self.assertGreaterEqual(entry.winfo_rooty(), view.winfo_rooty())
        self.assertLessEqual(
            entry.winfo_rooty() + entry.winfo_height(),
            view.winfo_rooty() + view.winfo_height(),
        )
        copy = panel.grid_slaves(row=0, column=2)[0]
        copy.invoke()
        self.assertEqual(inspector.window.clipboard_get(), identifier)
        self.assertEqual(inspector.texture["id"], identifier)

    def test_comparison_requires_two_available_versions(self):
        for versions in ([], self.versions[:1]):
            inspector = self._track_window(TextureInspectorWindow(self.root, versions))
            self.root.update()
            self.assertEqual(str(inspector.compare_button["state"]), "disabled")
            with patch("texture_inspector.messagebox.showinfo") as info:
                inspector.compare()
                info.assert_called_once()

    def test_identical_version_labels_remain_distinct(self):
        duplicate = dict(self.versions[0], id="another")
        inspector = self._track_window(
            TextureInspectorWindow(self.root, [self.versions[0], duplicate])
        )
        self._pump_until(lambda: inspector.image is not None)
        inspector.version_picker.current(1)
        inspector.version_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertEqual(inspector.version_picker.current(), 1)
        with patch("texture_inspector.TextureComparisonWindow") as comparison:
            inspector.compare_button.invoke()
            comparison.assert_called_once_with(
                inspector.window, duplicate, self.versions[0],
            )

    def test_unsupported_reload_releases_previous_image_and_reports_error(self):
        missing_path = Path(self.temporary.name) / "missing.png"
        oversized_path = Path(self.temporary.name) / "oversized.png"
        with Image.new("RGBA", (2049, 2000), (1, 2, 3, 255)) as oversized:
            oversized.save(oversized_path)
        versions = [
            self.versions[0],
            dict(self.versions[0], local_path=str(missing_path)),
            dict(self.versions[0], local_path=str(self.unsupported_path)),
            dict(self.versions[0], local_path=str(oversized_path)),
        ]
        inspector = self._track_window(TextureInspectorWindow(self.root, versions))
        self._pump_until(lambda: inspector.image is not None)
        previous = inspector.image
        for index, expected in (
            (1, None), (2, "cannot identify image"), (3, "4 million pixel"),
        ):
            inspector.version_picker.current(index)
            inspector._load_version()
            self._pump_until(
                lambda: inspector.image is None and "Preview unavailable" in inspector.status.get()
            )
            if expected:
                self.assertIn(expected, inspector.status.get())
        with self.assertRaises(ValueError):
            previous.getpixel((0, 0))
        self.assertIsNone(inspector.photo)

    def test_unexpected_decode_failure_finishes_loading_with_a_visible_error(self):
        inspector = self._track_window(TextureInspectorWindow(self.root, self.versions))
        self._pump_until(lambda: inspector.image is not None)
        inspector.version_picker.current(1)
        with patch(
            "texture_inspector.decode_local_image",
            side_effect=RuntimeError("decoder worker failed"),
        ):
            inspector._load_version()
            self._pump_until(
                lambda: "Preview unavailable" in inspector.status.get()
            )
        self.assertIsNone(inspector.image)
        self.assertIn("decoder worker failed", inspector.status.get())

    def test_atlas_controls_remain_reachable_at_requested_sizes_and_themes(self):
        self.root.geometry("1280x720")
        self.root.update()
        version = next(item for item in self.versions if item["classification"] == "original")
        self.catalog.create_atlas_region(
            "atlas-target", name="Scrollable panel test", reference_width=96,
            reference_height=64, x=8, y=8, width=20, height=16,
            file_version_id=version["id"], layout_sha256=version["file_sha256"] or "",
        )
        window = self._track_window(AtlasAnnotationWindow(
            self.root, self.catalog, "atlas-target", version,
        ))
        self._pump_until(lambda: window.image is not None)
        style = ttk.Style(self.root)
        style.theme_use("clam")
        buttons = []
        pending = [window.window]
        while pending:
            widget = pending.pop()
            if isinstance(widget, ttk.Button):
                buttons.append(widget)
            pending.extend(widget.winfo_children())
        save = next(button for button in buttons if button.cget("text") == "Save region details")
        panel_canvas = window.panel_canvas
        self.assertGreater(panel_canvas.bbox("all")[3], panel_canvas.winfo_height())

        for width, height in ((900, 650), (1280, 720), (1920, 1080)):
            window.window.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                background = "#171c24" if dark else "#f4f6fa"
                foreground = "#e8edf5" if dark else "#1c2430"
                field = "#252e3a" if dark else "#ffffff"
                style.configure(".", background=background, foreground=foreground)
                style.configure("TFrame", background=background)
                style.configure("TLabel", background=background, foreground=foreground)
                style.configure(
                    "TEntry", fieldbackground=field, foreground=foreground,
                )
                style.configure(
                    "TCombobox", fieldbackground=field, foreground=foreground,
                )
                window.window.configure(background=background)
                panel_canvas.configure(background=background)
                pending = [window.window]
                while pending:
                    widget = pending.pop()
                    pending.extend(widget.winfo_children())
                    if isinstance(widget, self.tk.Listbox):
                        widget.configure(
                            background=field, foreground=foreground,
                            selectbackground="#314a66" if dark else "#dce9fa",
                            selectforeground=foreground,
                        )
                    elif isinstance(widget, self.tk.Text):
                        widget.configure(background=field, foreground=foreground)
                self.root.update()
                with self.subTest(size=(width, height), dark=dark):
                    self.assertLessEqual(window.window.winfo_width(), width)
                    self.assertLessEqual(window.window.winfo_height(), height)
                    self.assertTrue(window.canvas.winfo_ismapped())
                    self.assertTrue(panel_canvas.winfo_ismapped())
                    self.assertTrue(window.region_list.winfo_ismapped())
                    self.assertTrue(window.category_list.winfo_ismapped())
                    self.assertTrue(window.entity_list.winfo_ismapped())
                    for button in buttons:
                        self.assertTrue(button.winfo_ismapped())
                        self.assertLessEqual(
                            button.winfo_rootx() + button.winfo_width(),
                            window.window.winfo_rootx() + window.window.winfo_width(),
                        )
            if (width, height) == (900, 650):
                panel_canvas.yview_moveto(1.0)
                self.root.update()
                self.assertGreaterEqual(panel_canvas.yview()[1], 0.99)
                self.assertGreaterEqual(save.winfo_rooty(), panel_canvas.winfo_rooty())
                self.assertLessEqual(
                    save.winfo_rooty() + save.winfo_height(),
                    panel_canvas.winfo_rooty() + panel_canvas.winfo_height(),
                )
                panel_canvas.focus_force()
                before = panel_canvas.yview()[0]
                panel_canvas.event_generate("<Prior>")
                self.root.update()
                self.assertLessEqual(panel_canvas.yview()[0], before)

    def test_atlas_gui_draw_resize_move_visibility_search_and_layout_review(self):
        version = next(item for item in self.versions if item["classification"] == "original")
        source_before = self.original_path.read_bytes()
        entity_id = self.catalog.create_entity("Hero", "Character")
        category_id = self.catalog.add_category("Portrait")
        first_id = self.catalog.create_atlas_region(
            "atlas-target", name="Hero head", reference_width=96, reference_height=64,
            x=8, y=8, width=20, height=16, file_version_id=version["id"],
            layout_sha256=version["file_sha256"] or "",
        )
        overlapping_id = self.catalog.create_atlas_region(
            "atlas-target", name="Helmet", reference_width=96, reference_height=64,
            x=18, y=12, width=16, height=16, file_version_id=version["id"],
        )
        window = self._track_window(AtlasAnnotationWindow(
            self.root, self.catalog, "atlas-target", version,
            highlight_region_id=first_id,
        ))
        self._pump_until(lambda: window.image is not None)
        self.assertEqual(window._selected_region, first_id)

        window.start_drawing()
        p1 = (window.origin_x + 40 * window.scale, window.origin_y + 30 * window.scale)
        p2 = (window.origin_x + 55 * window.scale, window.origin_y + 45 * window.scale)
        with patch("texture_inspector.simpledialog.askstring", return_value="Cape"):
            window.canvas.event_generate("<ButtonPress-1>", x=round(p1[0]), y=round(p1[1]))
            window.canvas.event_generate("<B1-Motion>", x=round(p2[0]), y=round(p2[1]))
            window.canvas.event_generate("<ButtonRelease-1>", x=round(p2[0]), y=round(p2[1]))
            self.root.update()
        cape = next(region for region in window.regions.values() if region["name"] == "Cape")
        self.assertEqual(
            (cape["pixel_x"], cape["pixel_y"], cape["pixel_width"], cape["pixel_height"]),
            (40, 30, 15, 15),
        )

        target_index = list(window.regions).index(first_id)
        window.region_list.selection_clear(0, "end")
        window.region_list.selection_set(target_index)
        window._region_selected()
        before = window.regions[first_id]["pixel_x"]
        bounds = window.regions[first_id]["display_bounds"]
        center = (round(window.origin_x + (bounds[0] + 3) * window.scale),
                  round(window.origin_y + (bounds[1] + 2) * window.scale))
        window._mouse_down(SimpleNamespace(x=center[0], y=center[1]))
        window._mouse_move(SimpleNamespace(x=center[0] + 12, y=center[1]))
        window._mouse_up(SimpleNamespace(x=center[0] + 12, y=center[1]))
        self.root.update()
        moved = self.catalog.atlas_region_state(first_id)["region"]["pixel_x"]
        self.assertGreater(moved, before)

        window._select_region(overlapping_id)
        selected = self.catalog.atlas_region_state(overlapping_id)["region"]
        resize_x = round(window.origin_x + (
            selected["pixel_x"] + selected["pixel_width"]
        ) * window.scale)
        resize_y = round(window.origin_y + (
            selected["pixel_y"] + selected["pixel_height"]
        ) * window.scale)
        window._mouse_down(SimpleNamespace(x=resize_x, y=resize_y))
        window._mouse_move(SimpleNamespace(x=resize_x + 8, y=resize_y + 8))
        window._mouse_up(SimpleNamespace(x=resize_x + 8, y=resize_y + 8))
        self.root.update()
        resized = self.catalog.atlas_region_state(overlapping_id)["region"]
        self.assertGreaterEqual(resized["pixel_width"], selected["pixel_width"])

        window._select_region(first_id)
        window.name.set("Hero headpiece")
        window.usage.set("Character portrait")
        window.tags.set("hero, head")
        window.save_metadata()
        self.assertEqual(self.catalog.search_atlas_regions("headpiece")[0]["id"], first_id)
        self.assertEqual(self.catalog.search_atlas_regions("helmet")[0]["id"], overlapping_id)
        window.category_list.selection_set(
            list(window.category_ids.values()).index(category_id)
        )
        entity_label = next(
            label for label, identifier in window.entity_ids.items()
            if identifier == entity_id
        )
        window.entity_list.selection_set(list(window.entity_ids).index(entity_label))
        window.role.set("Character portrait")
        window.save_metadata()
        classified = next(
            item for item in self.catalog.atlas_regions("atlas-target")
            if item["id"] == first_id
        )
        self.assertEqual(classified["entities"][0]["role"], "Character portrait")
        self.assertEqual(classified["entities"][0]["usage_context"], "Character portrait")
        self.assertEqual(classified["categories"][0]["name"], "Portrait")

        result = self.catalog.search_atlas_regions("hero headpiece")[0]
        navigation = self._track_window(AtlasAnnotationWindow(
            self.root, self.catalog, result["texture_id"], version,
            highlight_region_id=result["id"],
        ))
        self._pump_until(lambda: navigation.image is not None)
        self.assertEqual(navigation._selected_region, first_id)

        replacement = next(
            item for item in self.versions if item["classification"] == "replacement"
        )
        replacement_editor = self._track_window(AtlasAnnotationWindow(
            self.root, self.catalog, "atlas-target", replacement,
            highlight_region_id=first_id,
        ))
        self._pump_until(lambda: replacement_editor.image is not None)
        self.assertTrue(replacement_editor.regions[first_id]["layout_review_required"])
        self.assertIsNone(replacement_editor.regions[first_id]["display_bounds"])
        replacement_editor.confirm_layout()
        projected = next(
            item for item in self.catalog.atlas_regions(
                "atlas-target", file_version_id=replacement["id"],
            ) if item["id"] == first_id
        )
        x, y, width, height = projected["display_bounds"]
        source = self.catalog.atlas_region_state(first_id)["region"]
        self.assertEqual(
            (x, y, width, height),
            (
                round(source["x_norm"] * replacement["width"]),
                round(source["y_norm"] * replacement["height"]),
                max(1, round(source["width_norm"] * replacement["width"])),
                max(1, round(source["height_norm"] * replacement["height"])),
            ),
        )

        window.visible.set(False)
        window.save_metadata()
        self.assertEqual(
            self.catalog.atlas_region_state(first_id)["region"]["visible"], 0,
        )
        self.assertNotIn(first_id, {
            region["id"] for region in self.catalog.atlas_regions(
                "atlas-target", include_hidden=False,
            )
        })

        pending = self.catalog.atlas_regions(
            "atlas-target", file_version_id=replacement["id"],
        )
        self.assertFalse(projected["layout_review_required"])
        window.delete_selected()
        self.assertIsNone(self.catalog.atlas_region_state(first_id))
        self.assertEqual(self.original_path.read_bytes(), source_before)

    def test_region_fingerprint_search_opens_and_highlights_matching_annotation(self):
        version = next(item for item in self.versions if item["classification"] == "original")
        source_before = self.original_path.read_bytes()
        region_id = self.catalog.create_atlas_region(
            "atlas-target", name="Blue emblem", reference_width=96,
            reference_height=64, x=12, y=8, width=24, height=20,
            file_version_id=version["id"], layout_sha256=version["file_sha256"],
        )
        editor = self._track_window(AtlasAnnotationWindow(
            self.root, self.catalog, "atlas-target", version,
            highlight_region_id=region_id,
        ))
        self._pump_until(lambda: editor.image is not None)
        editor.fingerprint_selected()
        self.assertEqual(
            len(self.catalog.atlas_region_fingerprints(region_id)), 5,
        )

        navigated = []
        search = self._track_window(AtlasRegionSearchWindow(
            self.root, self.catalog, str(self.original_path),
            on_navigate=navigated.append,
        ))
        self.root.update()
        self.assertIsNotNone(search.image)
        x1 = round(search.origin_x + 12 * search.scale)
        y1 = round(search.origin_y + 8 * search.scale)
        x2 = round(search.origin_x + 36 * search.scale)
        y2 = round(search.origin_y + 28 * search.scale)
        search._area_start(SimpleNamespace(x=x1, y=y1))
        search._area_end(SimpleNamespace(x=x2, y=y2))
        self.assertEqual(search.selection, (12, 8, 36, 28))
        search._search(0)
        self._pump_until(lambda: search.total == 1)
        self.assertEqual(search.total, 1)
        self.assertEqual(search.results[0]["region_id"], region_id)
        search._navigate_selected()
        self.assertEqual(navigated[0]["region_id"], region_id)
        self.assertEqual(self.original_path.read_bytes(), source_before)

    def test_region_search_background_rejects_concurrent_edits_and_cancels(self):
        search = self._track_window(AtlasRegionSearchWindow(
            self.root, self.catalog, str(self.original_path),
        ))
        search.selection = (0, 0, 8, 8)
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        callback_errors = []
        self.root.report_callback_exception = lambda *error: callback_errors.append(error)

        def delayed_search(_catalog, *_args, **kwargs):
            self.assertNotEqual(threading.current_thread(), threading.main_thread())
            started.set()
            release.wait(3)
            finished.set()
            return {"results": [], "total": 0, "offset": 0}

        with patch.object(SQLiteCatalog, "search_similar_atlas_regions", delayed_search):
            search._search(0)
            self._pump_until(started.is_set)
            self.catalog.update_texture_fields("atlas-target", {"description": "Concurrent edit"})
            release.set()
            self._pump_until(lambda: search.status.get().startswith("Catalog changed"))
            self.assertEqual(search.results, [])
            started.clear()
            finished.clear()
            release.clear()
            search._search(0)
            self._pump_until(started.is_set)
            search.close()
            release.set()
            self._pump_until(finished.is_set)
        self.assertTrue(search._search_cancel.is_set())
        self.assertEqual(callback_errors, [])


if __name__ == "__main__":
    unittest.main()

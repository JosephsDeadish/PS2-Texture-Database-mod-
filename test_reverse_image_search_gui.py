import gc
import os
import tempfile
import time
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

import app


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class ReverseImageSearchGuiTests(unittest.TestCase):
    def test_lod_review_confirms_shared_family_and_supports_undo_redo(self):
        with tempfile.TemporaryDirectory() as temporary:
            root_path = Path(temporary)
            high_path, low_path = root_path / "surface-hi.png", root_path / "surface-low.png"
            high = Image.new("RGBA", (64, 64), (30, 50, 90, 255))
            draw = ImageDraw.Draw(high)
            draw.rectangle((8, 8, 55, 55), fill=(190, 130, 45, 255))
            draw.ellipse((18, 18, 47, 47), fill=(30, 150, 120, 255))
            high.save(high_path)
            high.resize((32, 32), Image.Resampling.LANCZOS).save(low_path)
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display is unavailable: {error}")
            root.withdraw()
            window = app.TextureDatabaseApp(root)
            self.addCleanup(root.destroy)
            self.addCleanup(window._stop_thumbnail_workers)
            self.addCleanup(window._sqlite_working_directory.cleanup)
            self.addCleanup(window.sqlite_catalog.close)
            window.sqlite_catalog.import_records([
                {
                    "id": "surface-hi", "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": "surface-hi.png", "pcsx2_identifier": "surface-hi-target",
                    "pcsx2_identifier_explicit": True, "source_kind": "replacement",
                    "folder": "organized/surfaces", "path": str(high_path),
                    "description": "Individual high-resolution notes",
                },
                {
                    "id": "surface-low", "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": "surface-low.png", "pcsx2_identifier": "surface-low-target",
                    "pcsx2_identifier_explicit": True, "source_kind": "replacement",
                    "folder": "organized/surfaces", "path": str(low_path),
                    "description": "Individual low-resolution notes",
                },
            ])
            window.sqlite_catalog.generate_missing_fingerprints()
            window.sqlite_catalog.add_category("Architecture")
            window.open_lod_review("surface-hi")
            dialog = next(
                child for child in root.winfo_children()
                if isinstance(child, app.tk.Toplevel) and child.title().startswith("LOD family review")
            )
            root.deiconify()
            dialog.deiconify()
            root.update()

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            controls = list(widgets(dialog))
            label_texts = [
                item.cget("text") for item in controls if isinstance(item, app.ttk.Label)
            ]
            self.assertIn("Member role note (family only)", label_texts)
            self.assertIn("Member usage context note (family only)", label_texts)
            self.assertTrue(any("do not change association" in text for text in label_texts))
            table = next(item for item in controls if isinstance(item, app.ttk.Treeview))
            deadline = time.monotonic() + 8
            while not table.get_children() and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            self.assertIn("surface-low", table.get_children())
            comparison = next(
                item for item in controls if isinstance(item, app.ttk.Frame)
                and item.master is dialog and int(item.grid_info()["row"]) == 3
            )
            previews = [
                item for item in comparison.winfo_children()
                if isinstance(item, app.ttk.Label) and int(item.grid_info()["row"]) == 1
            ]
            self.assertEqual(len(previews), 2)
            self.assertGreaterEqual(min(item.winfo_height() for item in previews), 100)
            self.assertGreaterEqual(table.winfo_height(), 60)
            dialog.geometry("1120x720")
            root.update()
            self.assertGreaterEqual(table.winfo_height(), 60)
            self.assertGreaterEqual(min(item.winfo_height() for item in previews), 100)
            self.assertGreaterEqual(table.winfo_rooty(), dialog.winfo_rooty())
            self.assertLessEqual(
                table.winfo_rooty() + table.winfo_height(),
                dialog.winfo_rooty() + dialog.winfo_height(),
            )
            family_canvas = next(
                item for item in controls if isinstance(item, app.tk.Canvas)
                and any(
                    isinstance(child, app.ttk.LabelFrame)
                    for child in item.winfo_children()
                )
            )
            save_button = next(
                item for item in controls if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Save family"
            )
            save_button.focus_force()
            root.update()
            self.assertGreater(family_canvas.yview()[0], 0)
            self.assertLessEqual(
                save_button.winfo_rooty() + save_button.winfo_height(),
                family_canvas.winfo_rooty() + family_canvas.winfo_height(),
            )
            family_canvas.yview_moveto(0)
            table.selection_set("surface-low")
            table.event_generate("<<TreeviewSelect>>")
            deadline = time.monotonic() + 8
            while not all(str(item.cget("image")) for item in previews) and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            self.assertTrue(all(str(item.cget("image")) for item in previews))
            screenshot_directory = os.environ.get("PS2TDB_ACCEPTANCE_SCREENSHOTS")
            for dark in (False, True):
                window.dark_mode.set(dark)
                window._apply_theme()
                root.update()
                self.assertEqual(
                    family_canvas.cget("background"),
                    "#171c24" if dark else "#f4f6fa",
                )
                self.assertEqual(
                    window.style.lookup("TSpinbox", "fieldbackground"),
                    "#252e3a" if dark else "#ffffff",
                )
                if screenshot_directory:
                    from PIL import ImageGrab

                    with ImageGrab.grab() as screenshot:
                        screenshot.save(
                            Path(screenshot_directory)
                            / f"lod-720-{'dark' if dark else 'light'}.png"
                        )
            window.dark_mode.set(False)
            window._apply_theme()
            dialog.geometry("850x640")
            root.update()
            self.assertGreaterEqual(table.winfo_height(), 60)
            self.assertGreaterEqual(min(item.winfo_height() for item in previews), 100)
            self.assertLessEqual(
                table.winfo_rooty() + table.winfo_height(),
                dialog.winfo_rooty() + dialog.winfo_height(),
            )
            save_button.focus_force()
            root.update()
            self.assertLessEqual(
                save_button.winfo_rooty() + save_button.winfo_height(),
                family_canvas.winfo_rooty() + family_canvas.winfo_height(),
            )
            dialog.geometry("1120x850")
            root.update()
            self.assertGreaterEqual(min(item.winfo_height() for item in previews), 100)
            self.assertGreaterEqual(table.winfo_height(), 60)
            table.selection_set("surface-low")
            table.event_generate("<<TreeviewSelect>>")
            deadline = time.monotonic() + 8
            while not all(str(item.cget("image")) for item in previews) and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            self.assertTrue(all(str(item.cget("image")) for item in previews))
            next(
                item for item in controls if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Add selected catalog textures / suggestions"
            ).invoke()
            member_list = next(
                item for item in controls if isinstance(item, app.tk.Listbox)
                and item.master.winfo_class() == "TLabelframe"
                and int(item.grid_info()["row"]) == 2
            )
            member_list.selection_set(1)
            next(
                item for item in controls if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Move up"
            ).invoke()
            entries = {
                (int(item.grid_info()["row"]), int(item.grid_info()["column"])): item
                for item in controls if isinstance(item, app.ttk.Entry)
                and item.master.winfo_class() == "TLabelframe"
            }
            entries[(0, 2)].delete(0, "end")
            entries[(0, 2)].insert(0, "Stone arch family")
            description = next(
                item for item in controls if isinstance(item, app.tk.Text)
                and item.master.winfo_class() == "TLabelframe"
            )
            description.delete("1.0", "end")
            description.insert("1.0", "Shared arch surface documentation\nSecond line")
            entries[(5, 1)].insert(0, "stone arch, exterior")
            member_list.selection_clear(0, "end")
            member_list.selection_set(0)
            member_list.event_generate("<<ListboxSelect>>")
            root.update()
            entries[(6, 1)].insert(0, "Distant")
            entries[(7, 1)].insert(0, "Far camera")
            member_list.selection_clear(0, "end")
            member_list.selection_set(1)
            member_list.event_generate("<<ListboxSelect>>")
            root.update()
            entries[(6, 1)].insert(0, "Close-up")
            entries[(7, 1)].insert(0, "Near camera")
            category_list = next(
                item for item in controls if isinstance(item, app.tk.Listbox)
                and item.master.winfo_class() == "TLabelframe"
                and int(item.grid_info()["row"]) == 4
            )
            architecture_index = next(
                index for index in range(category_list.size())
                if category_list.get(index).startswith("Architecture (")
            )
            category_list.selection_set(architecture_index)
            next(
                item for item in controls if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Save family"
            ).invoke()
            family = window.sqlite_catalog.lod_families_for_texture("surface-hi")
            self.assertEqual(len(family), 1)
            family_id = family[0]["id"]
            self.assertEqual(
                [item["id"] for item in window.sqlite_catalog.lod_family_members(family_id)],
                ["surface-low", "surface-hi"],
            )
            self.assertEqual(
                [member_list.get(index).split(" · ")[0]
                 for index in range(member_list.size())],
                ["surface-low.png", "surface-hi.png"],
            )
            self.assertEqual(
                window.sqlite_catalog.get_entity(family_id)["description"],
                "Shared arch surface documentation\nSecond line",
            )
            family_doc = window.sqlite_catalog.get_entity(family_id)
            self.assertEqual(family_doc["metadata"]["tags"], ["stone arch", "exterior"])
            self.assertEqual([item["name"] for item in family_doc["categories"]], ["Architecture"])
            self.assertEqual(
                window.sqlite_catalog.get_texture("surface-hi")["description"],
                "Individual high-resolution notes",
            )
            member_metadata = {
                item["id"]: item["association_metadata"]
                for item in window.sqlite_catalog.lod_family_members(family_id)
            }
            self.assertEqual(member_metadata["surface-low"]["lod_member_role"], "Distant")
            self.assertEqual(member_metadata["surface-low"]["lod_usage_context"], "Far camera")
            self.assertEqual(member_metadata["surface-hi"]["lod_member_role"], "Close-up")
            self.assertEqual(member_metadata["surface-hi"]["lod_usage_context"], "Near camera")
            status_values = [
                root.getvar(item.cget("textvariable"))
                for item in controls if isinstance(item, app.ttk.Label)
                and item.cget("textvariable")
            ]
            self.assertIn(
                "Family saved. Individual texture documentation was preserved.", status_values,
            )
            self.assertEqual(member_list.curselection(), ())
            self.assertEqual(str(entries[(6, 1)].cget("state")), "disabled")
            member_list.selection_clear(0, "end")
            member_list.selection_set(0)
            member_list.event_generate("<<ListboxSelect>>")
            root.update()
            self.assertEqual(entries[(6, 1)].get(), "Distant")
            original_get_texture = window.sqlite_catalog.get_texture
            with patch.object(
                window.sqlite_catalog, "get_texture",
                side_effect=lambda identifier: (
                    None if identifier == "surface-hi" else original_get_texture(identifier)
                ),
            ), patch.object(app.messagebox, "showerror") as showerror:
                next(
                    item for item in controls if isinstance(item, app.ttk.Button)
                    and item.cget("text") == "Move down"
                ).invoke()
                self.assertEqual(member_list.get(0), "Missing texture · surface-hi")
                self.assertEqual(entries[(6, 1)].get(), "Distant")
                next(
                    item for item in controls if isinstance(item, app.ttk.Button)
                    and item.cget("text") == "Save family"
                ).invoke()
                self.assertIn("no longer exists", showerror.call_args.args[1])
                next(
                    item for item in controls if isinstance(item, app.ttk.Button)
                    and item.cget("text") == "Move up"
                ).invoke()
            entries[(6, 1)].delete(0, "end")
            entries[(6, 1)].insert(0, "Background")
            next(
                item for item in controls if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Save family"
            ).invoke()
            window.undo_catalog_change()
            self.assertEqual(
                window.sqlite_catalog.lod_family_members(family_id)[0]["association_metadata"]
                ["lod_member_role"], "Distant",
            )
            window.redo_catalog_change()
            self.assertEqual(
                window.sqlite_catalog.lod_family_members(family_id)[0]["association_metadata"]
                ["lod_member_role"], "Background",
            )
            with patch.object(window, "open_encyclopedia") as open_workspace, \
                    patch.object(window, "_encyclopedia_open_entity") as open_entity:
                next(
                    item for item in controls if isinstance(item, app.ttk.Button)
                    and item.cget("text") == "Open family documentation in Encyclopedia"
                ).invoke()
            open_workspace.assert_called_once_with()
            open_entity.assert_called_once_with(family_id)

            window.undo_catalog_change()
            window.undo_catalog_change()
            self.assertEqual(window.sqlite_catalog.lod_families_for_texture("surface-hi"), [])
            window.redo_catalog_change()
            self.assertEqual(len(window.sqlite_catalog.lod_families_for_texture("surface-hi")), 1)

    def test_selected_local_texture_searches_and_renders_match_in_background(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "same.png"
            Image.new("RGBA", (18, 18), (30, 100, 170, 255)).save(path)
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display is unavailable: {error}")
            root.withdraw()
            window = app.TextureDatabaseApp(root)
            self.addCleanup(gc.collect)
            self.addCleanup(root.destroy)
            self.addCleanup(window._stop_thumbnail_workers)
            self.addCleanup(window._sqlite_working_directory.cleanup)
            self.addCleanup(window.sqlite_catalog.close)
            window.sqlite_catalog.import_records([
                {
                    "id": "reference", "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": "reference.png", "pcsx2_identifier": "reference-target",
                    "pcsx2_identifier_explicit": True, "source_kind": "dump",
                    "path": str(path),
                },
                {
                    "id": "candidate", "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": "candidate.png", "pcsx2_identifier": "candidate-target",
                    "pcsx2_identifier_explicit": True, "source_kind": "replacement",
                    "path": str(path),
                },
            ])
            window.sqlite_catalog.generate_missing_fingerprints()
            window._selected_texture_ids = {"reference"}
            window.open_reverse_image_search()
            dialog = next(
                child for child in root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Local reverse image search"
            )

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            controls = list(widgets(dialog))
            next(
                item for item in controls
                if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Use selected texture"
            ).invoke()
            next(
                item for item in controls
                if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Search"
            ).invoke()
            table = next(item for item in controls if isinstance(item, app.ttk.Treeview))
            deadline = time.monotonic() + 8
            while not table.get_children() and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            root.update()

            self.assertEqual(len(table.get_children()), 1)
            row = table.item(table.get_children()[0], "values")
            self.assertEqual(row[3].split(" · ")[0], "candidate-target")
            self.assertEqual(row[4], "replacement")
            preview_labels = [
                item for item in widgets(dialog)
                if isinstance(item, app.ttk.Label) and item.cget("image")
            ]
            self.assertGreaterEqual(len(preview_labels), 2)

            def search_status():
                return " ".join(
                    (item.get("1.0", "end-1c") if isinstance(item, app.tk.Text)
                     else str(root.getvar(str(item.cget("textvariable")))))
                    for item in widgets(dialog)
                    if isinstance(item, app.tk.Text)
                    or (isinstance(item, app.ttk.Label) and item.cget("textvariable"))
                )

            self.assertIn("Resolution: 18 × 18 · Transparency: none", search_status())
            self.assertIn("mipmaps or resized replacements", search_status())
            self.assertEqual(
                window.sqlite_catalog.get_texture("candidate")["pcsx2_identifier"],
                "candidate-target",
            )

            for change, expected in (
                ("metadata", "Catalog changed"),
                ("reference", "Search inputs changed"),
                ("cancel", "Search cancelled"),
            ):
                started = threading.Event()
                release = threading.Event()

                def delayed_search(_catalog, *_args, **_kwargs):
                    self.assertIsNot(threading.current_thread(), threading.main_thread())
                    started.set()
                    release.wait(3)
                    return {"results": [], "total": 0, "candidate_count": 0,
                            "candidates_truncated": False}

                with patch.object(app.SQLiteCatalog, "search_similar_textures", delayed_search):
                    next(
                        item for item in controls
                        if isinstance(item, app.ttk.Button) and item.cget("text") == "Search"
                    ).invoke()
                    deadline = time.monotonic() + 3
                    while not started.is_set() and time.monotonic() < deadline:
                        root.update()
                        time.sleep(0.01)
                    self.assertTrue(started.is_set())
                    if change == "metadata":
                        window.sqlite_catalog.update_texture_fields(
                            "candidate", {"description": "Concurrent edit"},
                        )
                    elif change == "reference":
                        entry = next(item for item in controls if isinstance(item, app.ttk.Entry))
                        entry.insert("end", " changed")
                    else:
                        next(
                            item for item in controls if isinstance(item, app.ttk.Button)
                            and item.cget("text") == "Cancel search"
                        ).invoke()
                    release.set()
                    deadline = time.monotonic() + 3
                    while expected not in search_status() and time.monotonic() < deadline:
                        root.update()
                        time.sleep(0.01)
                    self.assertIn(expected, search_status())
                    self.assertEqual(len(table.get_children()), 1)
                    if change == "reference":
                        entry.delete(0, "end")
                        entry.insert(0, str(path))

            search_button = next(
                item for item in controls if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Search"
            )
            open_button = next(
                item for item in controls if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Open selected texture"
            )
            search_button.invoke()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                root.update()
                if "indexed candidates" in search_status():
                    break
                time.sleep(0.01)
            self.assertIn("indexed candidates", search_status())
            candidate_row = next(
                row for row in table.get_children()
                if "candidate-target" in table.item(row, "values")[3]
            )
            table.selection_set(candidate_row)
            root.update()
            self.assertEqual(str(open_button.cget("state")), "normal")

            window.sqlite_catalog.update_texture_fields(
                "candidate", {"description": "Changed since search"},
            )
            with patch.object(window, "open_texture_by_id",
                              wraps=window.open_texture_by_id) as open_texture:
                open_button.invoke()
                self.assertIn("Catalog changed; search again", search_status())
                open_texture.assert_not_called()
                self.assertTrue(dialog.winfo_exists())

                search_button.invoke()
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    root.update()
                    if "indexed candidates" in search_status():
                        break
                    time.sleep(0.01)
                self.assertIn("indexed candidates", search_status())
                candidate_row = next(
                    row for row in table.get_children()
                    if "candidate-target" in table.item(row, "values")[3]
                )
                table.selection_set(candidate_row)
                root.update()
                with patch.object(window, "_confirm_detail_draft", return_value=False):
                    open_button.invoke()
                self.assertTrue(dialog.winfo_exists())
                open_texture.assert_not_called()
                with patch.object(window, "_confirm_detail_draft", return_value=True):
                    root.deiconify()
                    table.focus_force()
                    root.update()
                    table.event_generate("<Return>")
                    root.update()
                self.assertFalse(dialog.winfo_exists())
                open_texture.assert_called_once_with("candidate")
                self.assertEqual(window._detail_id, "candidate")

    def test_populated_reverse_search_remains_usable_when_resized(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reference.png"
            Image.new("RGBA", (160, 160), (30, 100, 170, 255)).save(path)
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display is unavailable: {error}")
            root.withdraw()
            window = app.TextureDatabaseApp(root)
            self.addCleanup(root.destroy)
            self.addCleanup(window._stop_thumbnail_workers)
            self.addCleanup(window._sqlite_working_directory.cleanup)
            self.addCleanup(window.sqlite_catalog.close)
            long_game = "Very long game title " * 18
            window.sqlite_catalog.import_records([
                {
                    "id": texture_id, "game": game,
                    "game_serial": "SLUS-12345" if texture_id == "reference" else "SLUS-12346",
                    "file_name": texture_id + ".png",
                    "pcsx2_identifier": texture_id + "-target",
                    "pcsx2_identifier_explicit": True, "source_kind": "replacement",
                    "path": str(path),
                }
                for texture_id, game in (("reference", "Example"), ("candidate", long_game))
            ])
            window.sqlite_catalog.generate_missing_fingerprints()
            window._selected_texture_ids = {"reference"}
            window.open_reverse_image_search()
            dialog = next(
                child for child in root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Local reverse image search"
            )

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            controls = list(widgets(dialog))
            buttons = {
                item.cget("text"): item for item in controls
                if isinstance(item, app.ttk.Button)
            }
            table = next(item for item in controls if isinstance(item, app.ttk.Treeview))
            evidence = next(item for item in controls if isinstance(item, app.tk.Text))
            horizontal = next(
                item for item in controls if isinstance(item, app.ttk.Scrollbar)
                and str(item.cget("orient")) == "horizontal"
            )
            root.deiconify()
            dialog.deiconify()
            buttons["Use selected texture"].invoke()
            buttons["Search"].invoke()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                root.update()
                if table.get_children() and long_game in evidence.get("1.0", "end-1c"):
                    break
                time.sleep(0.01)
            self.assertEqual(len(table.get_children()), 1)
            self.assertIn(long_game, evidence.get("1.0", "end-1c"))
            previews = [
                item for item in controls
                if isinstance(item, app.ttk.Label) and item.cget("image")
            ]
            self.assertEqual(len(previews), 2)
            for geometry in ("800x560", "1020x690", "1200x800", "800x560"):
                dialog.geometry(geometry)
                root.update()
                self.assertGreaterEqual(
                    table.master.grid_bbox(0, 0)[3], 60,
                    f"{geometry}: {[(str(child), child.winfo_height(), child.winfo_reqheight()) for child in dialog.winfo_children()]}",
                )
                self.assertGreaterEqual(min(p.winfo_height() for p in previews), 160, geometry)
                for widget in (table, horizontal, evidence, *previews, *buttons.values()):
                    description = (
                        f"{geometry}: {widget}; dialog {dialog.winfo_width()}, "
                        f"parent {widget.master.winfo_width()}, "
                        f"widget {widget.winfo_width()}, grid {widget.master.grid_bbox()}"
                    )
                    self.assertGreaterEqual(widget.winfo_rootx(), dialog.winfo_rootx(), description)
                    self.assertGreaterEqual(widget.winfo_rooty(), dialog.winfo_rooty(), description)
                    self.assertLessEqual(
                        widget.winfo_rootx() + widget.winfo_width(),
                        dialog.winfo_rootx() + dialog.winfo_width(), description,
                    )
                    self.assertLessEqual(
                        widget.winfo_rooty() + widget.winfo_height(),
                        dialog.winfo_rooty() + dialog.winfo_height(), description,
                    )
                self.assertLess(evidence.yview()[1], 1.0)
                evidence.yview_moveto(1)
                self.assertAlmostEqual(evidence.yview()[1], 1.0)
                evidence.yview_moveto(0)
            self.assertLess(table.xview()[1], 1.0)
            table.xview_moveto(1)
            self.assertAlmostEqual(table.xview()[1], 1.0)
            dialog.destroy()

    def test_lod_reference_pages_large_version_sets_without_full_materialization(self):
        with tempfile.TemporaryDirectory() as temporary:
            live_path = Path(temporary) / "live-reference.png"
            Image.new("RGBA", (16, 16), (70, 110, 180, 255)).save(live_path)
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display is unavailable: {error}")
            root.withdraw()
            window = app.TextureDatabaseApp(root)
            self.addCleanup(root.destroy)
            self.addCleanup(window._stop_thumbnail_workers)
            self.addCleanup(window._sqlite_working_directory.cleanup)
            self.addCleanup(window.sqlite_catalog.close)
            catalog = window.sqlite_catalog
            catalog.import_records([{
                "id": "many-lod-versions", "game": "Example",
                "game_serial": "SLUS-12345", "file_name": "many-versions.png",
                "pcsx2_identifier": "many-versions-target",
                "pcsx2_identifier_explicit": True, "path": "",
                "source_kind": "dump",
            }])
            with catalog.transaction() as connection:
                connection.executemany(
                    """INSERT INTO texture_file_versions(
                           id,texture_id,local_path,local_path_key,classification,available
                       ) VALUES(?,?,?,?,?,1)""",
                    (
                        (
                            f"version-{index:04d}", "many-lod-versions",
                            str(Path(temporary) / f"missing-{index:04d}.png"),
                            f"missing-{index:04d}", "replacement",
                        )
                        for index in range(1100)
                    ),
                )
                connection.execute(
                    """INSERT INTO texture_file_versions(
                           id,texture_id,local_path,local_path_key,classification,available
                       ) VALUES(?,?,?,?,?,1)""",
                    (
                        "version-zzzz", "many-lod-versions", str(live_path),
                        "zzzz-live", "original",
                    ),
                )
            with (
                patch.object(
                    catalog, "file_versions",
                    side_effect=AssertionError("whole version list must not be loaded"),
                ),
                patch.object(
                    catalog, "file_versions_page", wraps=catalog.file_versions_page,
                ) as page,
            ):
                window.open_lod_review("many-lod-versions")
                dialog = next(
                    child for child in root.winfo_children()
                    if isinstance(child, app.tk.Toplevel)
                    and child.title().startswith("LOD family review")
                )
                self.assertGreater(page.call_count, 8)
                self.assertTrue(all(
                    call.kwargs["limit"] <= 128 for call in page.call_args_list
                ))
                dialog.destroy()

    def test_reverse_search_generates_missing_fingerprints_then_refreshes(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "shared.png"
            Image.new("RGBA", (20, 20), (55, 130, 190, 255)).save(path)
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display is unavailable: {error}")
            root.withdraw()
            window = app.TextureDatabaseApp(root)
            self.addCleanup(root.destroy)
            self.addCleanup(window._stop_thumbnail_workers)
            self.addCleanup(window._sqlite_working_directory.cleanup)
            self.addCleanup(window.sqlite_catalog.close)
            window.sqlite_catalog.import_records([
                {
                    "id": "reference", "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": "reference.png", "pcsx2_identifier": "reference-target",
                    "pcsx2_identifier_explicit": True, "source_kind": "dump",
                    "path": str(path),
                },
                {
                    "id": "candidate", "game": "Example", "game_serial": "SLUS-12345",
                    "file_name": "candidate.png", "pcsx2_identifier": "candidate-target",
                    "pcsx2_identifier_explicit": True, "source_kind": "replacement",
                    "path": str(path),
                },
            ])
            window._selected_texture_ids = {"reference"}
            window.open_reverse_image_search()
            search_dialog = next(
                child for child in root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Local reverse image search"
            )

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            controls = list(widgets(search_dialog))
            next(
                item for item in controls
                if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Use selected texture"
            ).invoke()
            next(
                item for item in controls
                if isinstance(item, app.ttk.Button) and item.cget("text") == "Search"
            ).invoke()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                root.update()
                if any(
                    isinstance(item, app.ttk.Label)
                    and "No indexed candidates" in item.cget("text")
                    for item in widgets(search_dialog)
                ):
                    break
                time.sleep(0.01)
            self.assertTrue(any(
                isinstance(item, app.tk.Text)
                and "Generate fingerprints" in item.get("1.0", "end-1c")
                for item in widgets(search_dialog)
            ))
            next(
                item for item in controls if isinstance(item, app.ttk.Button)
                and item.cget("text") == "Generate fingerprints…"
            ).invoke()
            fingerprint_dialog = next(
                child for child in root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Generate image fingerprints"
            )
            fingerprint_controls = list(widgets(fingerprint_dialog))
            next(
                item for item in fingerprint_controls
                if isinstance(item, app.ttk.Radiobutton)
                and item.cget("text") == "All available local catalog images"
            ).invoke()
            next(
                item for item in fingerprint_controls
                if isinstance(item, app.ttk.Button) and item.cget("text") == "Generate"
            ).invoke()

            deadline = time.monotonic() + 12
            table = next(
                item for item in controls if isinstance(item, app.ttk.Treeview)
            )
            while not table.get_children() and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            self.assertEqual(len(table.get_children()), 1)
            self.assertEqual(
                table.item(table.get_children()[0], "values")[3].split(" · ")[0],
                "candidate-target",
            )
            self.assertEqual(len(window.sqlite_catalog.image_fingerprints("candidate")), 6)

    def test_reverse_reference_pages_large_version_sets_without_full_materialization(self):
        with tempfile.TemporaryDirectory() as temporary:
            live_path = Path(temporary) / "live-reference.png"
            Image.new("RGBA", (16, 16), (70, 110, 180, 255)).save(live_path)
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display is unavailable: {error}")
            root.withdraw()
            window = app.TextureDatabaseApp(root)
            self.addCleanup(root.destroy)
            self.addCleanup(window._stop_thumbnail_workers)
            self.addCleanup(window._sqlite_working_directory.cleanup)
            self.addCleanup(window.sqlite_catalog.close)
            catalog = window.sqlite_catalog
            catalog.import_records([{
                "id": "many-versions", "game": "Example",
                "game_serial": "SLUS-12345", "file_name": "many-versions.png",
                "pcsx2_identifier": "many-versions-target",
                "pcsx2_identifier_explicit": True, "path": "",
                "source_kind": "dump",
            }])
            with catalog.transaction() as connection:
                connection.executemany(
                    """INSERT INTO texture_file_versions(
                           id,texture_id,local_path,local_path_key,classification,available
                       ) VALUES(?,?,?,?,?,1)""",
                    (
                        (
                            f"version-{index:04d}", "many-versions",
                            str(Path(temporary) / f"missing-{index:04d}.png"),
                            f"missing-{index:04d}", "replacement",
                        )
                        for index in range(1100)
                    ),
                )
                connection.execute(
                    """INSERT INTO texture_file_versions(
                           id,texture_id,local_path,local_path_key,classification,available
                       ) VALUES(?,?,?,?,?,1)""",
                    (
                        "version-zzzz", "many-versions", str(live_path),
                        "zzzz-live", "original",
                    ),
                )
            window._selected_texture_ids = {"many-versions"}
            with (
                patch.object(
                    catalog, "file_versions",
                    side_effect=AssertionError("whole version list must not be loaded"),
                ),
                patch.object(
                    catalog, "file_versions_page", wraps=catalog.file_versions_page,
                ) as page,
            ):
                window.open_reverse_image_search()
                dialog = next(
                    child for child in root.winfo_children()
                    if isinstance(child, app.tk.Toplevel)
                    and child.title() == "Local reverse image search"
                )

                def widgets(parent):
                    for child in parent.winfo_children():
                        yield child
                        yield from widgets(child)

                controls = list(widgets(dialog))
                next(
                    item for item in controls
                    if isinstance(item, app.ttk.Button)
                    and item.cget("text") == "Use selected texture"
                ).invoke()
                path_entry = next(
                    item for item in controls if isinstance(item, app.ttk.Entry)
                )
                self.assertEqual(path_entry.get(), str(live_path))
                self.assertGreater(page.call_count, 8)
                self.assertTrue(all(
                    call.kwargs["limit"] <= 128 for call in page.call_args_list
                ))
                dialog.destroy()

    def test_selected_fingerprint_generation_runs_off_the_tk_thread(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "selected.png"
            Image.new("RGBA", (16, 16), (90, 20, 140, 180)).save(path)
            try:
                root = app.tk.Tk()
            except app.tk.TclError as error:
                self.skipTest(f"Tk display is unavailable: {error}")
            root.withdraw()
            window = app.TextureDatabaseApp(root)
            self.addCleanup(root.destroy)
            self.addCleanup(window._stop_thumbnail_workers)
            self.addCleanup(window._sqlite_working_directory.cleanup)
            self.addCleanup(window.sqlite_catalog.close)
            window.sqlite_catalog.import_records([{
                "id": "selected", "game": "Example", "game_serial": "SLUS-12345",
                "file_name": "selected.png", "pcsx2_identifier": "selected-target",
                "pcsx2_identifier_explicit": True, "path": str(path),
                "source_kind": "replacement",
            }])
            window._selected_texture_ids = {"selected"}
            window.generate_missing_fingerprints()
            dialog = next(
                child for child in root.winfo_children()
                if isinstance(child, app.tk.Toplevel)
                and child.title() == "Generate image fingerprints"
            )

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            controls = list(widgets(dialog))
            next(
                item for item in controls
                if isinstance(item, app.ttk.Button) and item.cget("text") == "Generate"
            ).invoke()
            timer_ticks = []
            tick_after = {"id": None}

            def tick():
                timer_ticks.append(time.monotonic())
                if dialog.winfo_exists():
                    tick_after["id"] = dialog.after(5, tick)

            dialog.after(5, tick)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                root.update()
                status_text = next(
                    item.cget("text") for item in widgets(dialog)
                    if isinstance(item, app.ttk.Label)
                    and item.cget("text").startswith("Done ·")
                ) if any(
                    isinstance(item, app.ttk.Label)
                    and item.cget("text").startswith("Done ·")
                    for item in widgets(dialog)
                ) else ""
                if status_text:
                    break
                time.sleep(0.01)

            self.assertTrue(status_text)
            self.assertGreater(len(timer_ticks), 1)
            self.assertEqual(len(window.sqlite_catalog.image_fingerprints("selected")), 6)
            if tick_after["id"]:
                dialog.after_cancel(tick_after["id"])

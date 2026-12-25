import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from PIL import Image

import app
from app import TextureCatalog, TextureDatabaseApp
from database import SQLiteCatalog
from game_identity import suggest_semantic_folder_categories


class SemanticFolderReviewTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / "scanned"
        self.root.mkdir()
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)

    def scan(self, relative, color):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (2, 2), color).save(path)
        entry = TextureCatalog.scan_path_entry(path, self.root, "SLUS-12345")
        result = self.catalog.integrate_scanned_records([entry])
        return result.decisions[0].texture_id

    def test_nested_aliases_and_distinct_categories(self):
        suggestions = suggest_semantic_folder_categories(
            ["Characters", "NPC", "npcs", "room", "Noncharacters", "props"]
        )
        self.assertEqual(
            [s["category_id"] for s in suggestions],
            ["builtin:characters", "builtin:character.npc",
             "builtin:location.rooms", "builtin:objects"],
        )
        self.assertTrue(all(s["confidence"] == "medium" for s in suggestions))

    def test_scan_review_accept_additive_and_portable(self):
        texture_id = self.scan("Characters/NPC/one.png", "red")
        self.catalog.set_texture_category(
            texture_id, "builtin:effects", confirmation_status="confirmed"
        )
        page, cursor = self.catalog.semantic_folder_suggestions_page(self.root)
        self.assertIsNone(cursor)
        self.assertEqual({s["category_id"] for s in page}, {
            "builtin:characters", "builtin:character.npc",
        })
        self.assertTrue(all(str(self.root) not in s["evidence"] for s in page))
        self.assertEqual({s["relative_folder"] for s in page}, {"Characters/NPC"})
        # A concurrent confirmed link must not be overwritten by acceptance.
        self.catalog.set_texture_category(
            texture_id, "builtin:characters", confirmation_status="confirmed",
        )
        self.assertEqual(self.catalog.accept_semantic_folder_suggestions(page), 1)
        categories = self.catalog.connection.execute(
            "SELECT category_id,confirmation_status FROM texture_categories WHERE texture_id=?",
            (texture_id,),
        ).fetchall()
        self.assertEqual({tuple(row) for row in categories}, {
            ("builtin:effects", "confirmed"), ("builtin:characters", "confirmed"),
            ("builtin:character.npc", "confirmed"),
        })
        manifest = self.root.parent / "community.json"
        self.catalog.export_manifest(manifest)
        exported = manifest.read_text(encoding="utf-8")
        self.assertNotIn(str(self.root), exported)
        self.assertNotIn("Exact folder label:", exported)
        self.assertIn("builtin:character.npc", exported)
        json.loads(exported)

    def test_keyset_pages_continue_after_accept(self):
        first = self.scan("characters/a.png", "red")
        second = self.scan("characters/b.png", "blue")
        page, cursor = self.catalog.semantic_folder_suggestions_page(self.root, limit=1)
        self.assertEqual([s["texture_id"] for s in page], [first])
        self.assertIsNotNone(cursor)
        self.assertEqual(self.catalog.accept_semantic_folder_suggestions(page), 1)
        page, cursor = self.catalog.semantic_folder_suggestions_page(
            self.root, limit=1, cursor=cursor,
        )
        self.assertEqual([s["texture_id"] for s in page], [second])
        self.assertIsNone(cursor)

    def test_empty_page_and_root_boundary(self):
        self.scan("aaa/a.png", "red")
        target = self.scan("characters/b.png", "blue")
        outside = self.root.parent / "scanned-other" / "characters" / "c.png"
        outside.parent.mkdir(parents=True)
        Image.new("RGB", (2, 2), "green").save(outside)
        self.catalog.integrate_scanned_records([
            TextureCatalog.scan_path_entry(outside, outside.parent.parent, "SLUS-12345")
        ])
        page, cursor = self.catalog.semantic_folder_suggestions_page(self.root, limit=1)
        self.assertEqual(page, [])
        self.assertIsNotNone(cursor)
        page, cursor = self.catalog.semantic_folder_suggestions_page(
            self.root, cursor=cursor, limit=1,
        )
        self.assertEqual([item["texture_id"] for item in page], [target])
        self.assertIsNone(cursor)

    def test_stale_selection_is_atomic_and_does_not_change_categories(self):
        self.scan("characters/npc/a.png", "red")
        page, _ = self.catalog.semantic_folder_suggestions_page(self.root)
        stale = dict(page[1], version_id="missing")
        with self.assertRaises(ValueError):
            self.catalog.accept_semantic_folder_suggestions([page[0], stale])
        self.assertEqual(self.catalog.connection.execute(
            "SELECT COUNT(*) FROM texture_categories"
        ).fetchone()[0], 0)

    def test_review_dialog_bulk_edit_reject_and_accept(self):
        texture_id = self.scan("characters/npc/a.png", "red")
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.withdraw()
        self.addCleanup(root.destroy)
        window = object.__new__(TextureDatabaseApp)
        window.root = root
        window._active_sqlite_catalog = lambda: self.catalog
        window._confirm_detail_draft = lambda: True
        window.refresh = lambda: None
        window._push_sqlite_documentation_delta = (
            lambda token: self.catalog.finalize_documentation_undo_capture(token)
        )
        with patch.object(app.filedialog, "askdirectory", return_value=str(self.root)):
            window._review_semantic_folder_categories()
        dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
        frame = dialog.winfo_children()[0]
        tree = next(child for child in frame.winfo_children() if isinstance(child, ttk.Treeview))
        controls = next(child for child in frame.winfo_children() if isinstance(child, ttk.Frame))
        buttons = {child.cget("text"): child for child in controls.winfo_children()
                   if isinstance(child, ttk.Button)}
        children = tree.get_children()
        self.assertEqual(len(children), 2)
        self.assertEqual(tree.item(children[0], "values")[1], "characters/npc")
        tree.selection_set(children[0])
        buttons["Reject selected"].invoke()
        tree.selection_set(tree.get_children())
        combo = next(child for child in controls.winfo_children() if isinstance(child, ttk.Combobox))
        combo.set(next(value for value in combo["values"] if "builtin:effects" in value))
        buttons["Edit selected"].invoke()
        buttons["Accept selected"].invoke()
        categories = self.catalog.connection.execute(
            "SELECT category_id,confirmation_status FROM texture_categories WHERE texture_id=?",
            (texture_id,),
        ).fetchall()
        self.assertEqual([tuple(row) for row in categories], [("builtin:effects", "confirmed")])
        dialog.destroy()

    def test_local_versions_opens_review_window(self):
        texture_id = self.scan("characters/a.png", "red")
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.withdraw()
        self.addCleanup(root.destroy)
        window = object.__new__(TextureDatabaseApp)
        window.root = root
        window._detail_id = texture_id
        window._active_sqlite_catalog = lambda: self.catalog
        window._confirm_detail_draft = lambda: True
        window._bind_copy_menu = lambda table: None
        with patch.object(app, "FileVersionReviewWindow") as review:
            window.show_local_file_versions()
            dialog = next(child for child in root.winfo_children()
                          if isinstance(child, tk.Toplevel))
            frame = dialog.winfo_children()[0]
            button = next(child for child in frame.winfo_children()
                          if isinstance(child, ttk.Button)
                          and child.cget("text") == "Review versions…")
            button.invoke()
            review.assert_called_once_with(root, self.catalog, texture_id)
            dialog.destroy()


if __name__ == "__main__":
    unittest.main()

import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import tkinter as tk
from tkinter import ttk

import app
from app import TextureDatabaseApp
from database import SQLiteCatalog


class FolderWorkflowRuleGuiTests(unittest.TestCase):
    def test_rule_manager_adds_and_persists_a_reusable_state_rule(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.withdraw()
        self.addCleanup(root.destroy)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        preferences_path = Path(temporary.name) / "preferences.json"
        window = object.__new__(TextureDatabaseApp)
        window.root = root
        window._folder_workflow_rules = []
        with patch("app._workspace_preferences_path", return_value=preferences_path):
            window._save_workspace_preferences = lambda: app._write_workspace_preferences({
                "folder_workflow_rules": list(window._folder_workflow_rules),
            })
            window._manage_folder_workflow_rules()
            dialog = next(
                child for child in root.winfo_children()
                if isinstance(child, tk.Toplevel)
                and child.title() == "Folder workflow-state rules"
            )
            frame = dialog.winfo_children()[0]
            listing = next(
                child for child in frame.winfo_children()
                if isinstance(child, tk.Listbox)
            )
            fields = next(
                child for child in frame.winfo_children()
                if isinstance(child, ttk.Frame)
            )
            name_entry = next(
                child for child in fields.winfo_children()
                if isinstance(child, ttk.Entry)
            )
            selects = [
                child for child in fields.winfo_children()
                if isinstance(child, ttk.Combobox)
            ]
            actions = next(
                child for child in frame.winfo_children()
                if isinstance(child, ttk.Frame) and child is not fields
            )
            buttons = {
                child.cget("text"): child for child in actions.winfo_children()
                if isinstance(child, ttk.Button)
            }

            name_entry.insert(0, "Backups")
            selects[0].set("Replacement")
            selects[1].set("Backup")
            buttons["Add / update"].invoke()
            self.assertEqual(listing.size(), 1)
            self.assertEqual(window._folder_workflow_rules, [])
            buttons["Save"].invoke()
            self.assertEqual(
                app._read_workspace_preferences()["folder_workflow_rules"],
                [{
                    "name": "Backups",
                    "classification": "replacement",
                    "workflow_state": "backup",
                }],
            )
            dialog.destroy()

    def test_rule_creation_apply_and_undo_are_connected_in_gui(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.withdraw()
        self.addCleanup(root.destroy)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        source = directory / "replacements" / "backups" / "texture.png"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"local source bytes")
        database = SQLiteCatalog(directory / "catalog.sqlite")
        self.addCleanup(database.close)
        database.import_records([{
            "id": "target",
            "game": "Test Game",
            "game_serial": "SLUS-00001",
            "executable_crc": "A1B2C3D4",
            "region": "NTSC-U",
            "revision": "1.00",
            "path": str(source),
            "file_name": "000000000000ABCD.png",
            "pcsx2_identifier": "000000000000ABCD",
            "pcsx2_identifier_explicit": True,
            "source_kind": "dump",
            "file_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        }])
        window = object.__new__(TextureDatabaseApp)
        window.root = root
        window._active_sqlite_catalog = lambda: database
        window._folder_workflow_rules = []
        window._recent_local_locations = []
        window._preferred_local_directory = lambda: str(directory)
        window._remember_recent_local_location = Mock()
        window.refresh = Mock()
        window.status = tk.StringVar(master=root)
        window._sqlite_undo_history = []
        window._sqlite_redo_history = []
        window._sqlite_dirty = False
        window._bulk_edit_active = False
        window._set_fingerprint_activity = Mock()
        with patch("app._workspace_preferences_path", return_value=directory / "prefs.json"):
            window._save_workspace_preferences = lambda: app._write_workspace_preferences({
                "folder_workflow_rules": list(window._folder_workflow_rules),
            })
            window._manage_folder_workflow_rules()
            dialog = next(
                child for child in root.winfo_children()
                if isinstance(child, tk.Toplevel)
                and child.title() == "Folder workflow-state rules"
            )
            frame = dialog.winfo_children()[0]
            fields = next(
                child for child in frame.winfo_children()
                if isinstance(child, ttk.Frame)
            )
            next(
                child for child in fields.winfo_children()
                if isinstance(child, ttk.Entry)
            ).insert(0, "Backups")
            selects = [
                child for child in fields.winfo_children()
                if isinstance(child, ttk.Combobox)
            ]
            selects[0].set("Replacement")
            selects[1].set("Backup")
            actions = next(
                child for child in frame.winfo_children()
                if isinstance(child, ttk.Frame) and child is not fields
            )
            buttons = {
                child.cget("text"): child for child in actions.winfo_children()
                if isinstance(child, ttk.Button)
            }
            buttons["Add / update"].invoke()
            buttons["Save"].invoke()

        with patch("app.filedialog.askdirectory", return_value=str(source.parent)), \
                patch("app.messagebox.askyesno", return_value=True):
            window._apply_folder_workflow_rules()
        deadline = time.monotonic() + 5
        while window._bulk_edit_active and time.monotonic() < deadline:
            root.update()
            time.sleep(0.005)
        self.assertFalse(window._bulk_edit_active)
        version = database.file_versions("target")[0]
        self.assertEqual(
            (
                version["classification"], version["classification_status"],
                version["replacement_location"], version["workflow_status"],
                version["source_kind"],
            ),
            ("replacement", "suggested", "backup", "suggested", "dump"),
        )
        self.assertIn("1 suggestion(s) updated", window.status.get())
        self.assertEqual(len(window._sqlite_undo_history), 1)
        token = window._sqlite_undo_history[-1][2]["token"]
        database.apply_catalog_undo_capture(token, undo=True)
        undone = database.file_versions("target")[0]
        self.assertEqual(
            (undone["classification"], undone["replacement_location"],
             undone["classification_revision"]),
            ("original", "unknown", version["classification_revision"] - 1),
        )
        database.apply_catalog_undo_capture(token, undo=False)
        redone = database.file_versions("target")[0]
        self.assertEqual(
            (redone["classification"], redone["replacement_location"]),
            ("replacement", "backup"),
        )


if __name__ == "__main__":
    unittest.main()

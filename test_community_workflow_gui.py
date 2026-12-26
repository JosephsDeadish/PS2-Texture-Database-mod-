import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from tkinter import ttk

from app import TextureDatabaseApp


class CommunityWorkflowGuiTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.workflow = SimpleNamespace(
            root=self.root,
            compare_database=Mock(),
            merge_database=Mock(),
            export_contribution=Mock(),
        )

    @staticmethod
    def descendants(widget):
        for child in widget.winfo_children():
            yield child
            yield from CommunityWorkflowGuiTests.descendants(child)

    def test_hub_explains_share_scope_and_file_purposes(self):
        TextureDatabaseApp.open_community_databases(self.workflow)
        window = next(
            child for child in self.root.winfo_children()
            if isinstance(child, tk.Toplevel)
        )
        labels = [
            str(widget.cget("text"))
            for widget in self.descendants(window)
            if isinstance(widget, ttk.Label)
        ]
        text = "\n".join(labels)
        for expected in (
            "Portable contribution (.ps2tdb.json)",
            "selected rows first",
            "active game/release filters",
            "selected named folder",
            "full texture catalog",
            "source images",
            "private local file paths",
            "Full backup (.ps2tdb)",
            "private rather than sharing",
            "view-only report",
            "Contributor attribution and revision history",
            "unresolved conflicts are not silently overwritten",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)

        buttons = {
            str(widget.cget("text")): widget
            for widget in self.descendants(window)
            if isinstance(widget, ttk.Button)
        }
        buttons["Compare database…"].invoke()
        buttons["Import and merge…"].invoke()
        buttons["Export portable contribution…"].invoke()
        self.workflow.compare_database.assert_called_once_with()
        self.workflow.merge_database.assert_called_once_with()
        self.workflow.export_contribution.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()

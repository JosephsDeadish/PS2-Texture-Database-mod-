import unittest

try:
    import tkinter as tk
    from tkinter import ttk
except ImportError:
    tk = None

from conflict_review import ConflictReviewWindow, DECISIONS, DECISION_LABELS
from database import SQLiteCatalog


@unittest.skipIf(tk is None, "Tkinter is unavailable")
class ConflictReviewUXTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)
        self.review = ConflictReviewWindow(self.root, self.catalog)
        self.addCleanup(self.review.close)

    def descendants(self, widget):
        for child in widget.winfo_children():
            yield child
            yield from self.descendants(child)

    def assert_visible_in_ancestors(self, widget):
        self.assertTrue(widget.winfo_ismapped(), str(widget))
        left, top = widget.winfo_rootx(), widget.winfo_rooty()
        right, bottom = left + widget.winfo_width(), top + widget.winfo_height()
        parent = widget.master
        while parent is not None:
            self.assertGreaterEqual(left, parent.winfo_rootx(), str(widget))
            self.assertGreaterEqual(top, parent.winfo_rooty(), str(widget))
            self.assertLessEqual(right, parent.winfo_rootx() + parent.winfo_width(), str(widget))
            self.assertLessEqual(bottom, parent.winfo_rooty() + parent.winfo_height(), str(widget))
            if parent is self.review.window:
                break
            parent = parent.master

    def test_controls_and_wrapped_help_fit_at_minimum_and_after_resize(self):
        style = ttk.Style(self.root)
        original_theme = style.theme_use()
        self.addCleanup(style.theme_use, original_theme)
        self.review.selection_explanation.set(
            "Different content: Recorded file hashes differ; this alone does not establish "
            "visual difference. A decision requires valid file hashes for every version."
        )
        self.review.decision.set(DECISION_LABELS["keep-both"])
        self.review._explain_decision()
        themes = [original_theme]
        if "clam" in style.theme_names() and original_theme != "clam":
            themes.append("clam")
        for theme in themes:
            style.theme_use(theme)
            for geometry in ("800x540", "1120x760", "800x540"):
                with self.subTest(theme=theme, geometry=geometry):
                    self.review.window.geometry(geometry)
                    self.root.update()
                    widgets = list(self.descendants(self.review.window))
                    controls = [
                        widget for widget in widgets
                        if isinstance(widget, (ttk.Button, ttk.Checkbutton, ttk.Combobox, ttk.Entry))
                    ]
                    self.assertGreaterEqual(len(controls), 14)
                    for widget in controls:
                        self.assert_visible_in_ancestors(widget)
                        self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth(), str(widget))
                    labels = [widget for widget in widgets if isinstance(widget, ttk.Label)
                              and widget.master is self.review.window]
                    for label in labels:
                        self.assert_visible_in_ancestors(label)
                        self.assertLessEqual(int(label.cget("wraplength")), label.winfo_width())
                        self.assertGreaterEqual(label.winfo_height(), label.winfo_reqheight())
        decision_picker = next(
            widget for widget in self.descendants(self.review.window)
            if isinstance(widget, ttk.Combobox)
            and widget.cget("textvariable") == str(self.review.decision)
        )
        self.assertEqual(decision_picker.cget("values"),
                         tuple(DECISION_LABELS[item] for item in DECISIONS))

    def test_tree_scrollbars_and_keyboard_copy_use_displayed_values(self):
        for tree in (self.review.table, self.review.version_table):
            with self.subTest(tree=str(tree)):
                self.review.window.geometry("800x540")
                self.root.update()
                self.assertTrue(tree.cget("xscrollcommand"))
                for column in tree.cget("columns"):
                    tree.column(column, width=300, minwidth=300, stretch=False)
                self.root.update()
                tree.xview_moveto(1)
                self.assertGreater(tree.xview()[0], 0)
                tree.insert("", "end", iid="first", values=("visible", "one"))
                tree.insert("", "end", iid="second", values=("visible", "two"))
                tree.selection_set(("second", "first"))
                tree.focus_force()
                self.root.update()
                tree.event_generate("<Control-c>")
                self.root.update()
                self.assertEqual(self.root.clipboard_get(), "visible\tone\nvisible\ttwo")
                tree.selection_remove(tree.selection())
                tree.event_generate("<Control-c>")
                self.assertEqual(self.root.clipboard_get(), "visible\tone\nvisible\ttwo")


if __name__ == "__main__":
    unittest.main()

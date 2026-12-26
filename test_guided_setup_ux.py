import tempfile
import tkinter as tk
import unittest
from pathlib import Path

from guided_setup import GuidedSetupWizard


class GuidedSetupUxTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(self.root.destroy)
        self.temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temporary.cleanup)

    def make_wizard(self, *, on_save=None, on_start_scan=None):
        return GuidedSetupWizard(
            self.root, [], None, None,
            on_save=on_save or (lambda *_values: None),
            on_start_scan=on_start_scan or (lambda *_values: None),
        )

    def test_narrow_window_wraps_explanations_and_scrolls_by_keyboard(self):
        wizard = self.make_wizard()
        self.addCleanup(wizard.window.destroy)
        wizard.window.geometry("610x470")
        wizard.window.update()

        canvas_width = wizard.canvas.winfo_width()
        self.assertLessEqual(int(wizard.canvas.itemcget(wizard._body_window, "width")),
                             canvas_width)
        self.assertTrue(wizard._wrapping_labels)
        for label in wizard._wrapping_labels:
            self.assertGreater(int(label.cget("wraplength")), 0)
            self.assertLessEqual(int(label.cget("wraplength")), canvas_width)

        first, last = map(float, wizard.canvas.yview())
        self.assertLess(first, last)
        self.assertLess(last, 1.0)
        self.assertTrue(wizard.canvas.bind("<Next>"))
        wizard._scroll_page(1)
        wizard.window.update()
        self.assertGreater(float(wizard.canvas.yview()[0]), first)

    def test_path_validation_is_selectable_copyable_and_explains_manual_paths(self):
        missing_path = Path(self.temporary.name) / "detached-drive" / "covers"
        wizard = self.make_wizard()
        self.addCleanup(wizard.window.destroy)
        wizard.covers.set(str(missing_path))

        self.assertTrue(wizard._validate())
        displayed = wizard.diagnostics_text.get("1.0", "end-1c")
        self.assertIn(str(missing_path), displayed)
        self.assertIn("external or redirected", displayed)
        self.assertEqual(str(wizard.diagnostics_text.cget("state")), "disabled")
        self.assertTrue(wizard.diagnostics_text.bind("<Control-c>"))

        wizard.diagnostics_text.tag_add("sel", "1.0", "end-1c")
        wizard._copy_diagnostics()
        self.assertIn(str(missing_path), wizard.window.clipboard_get())

    def test_keyboard_shortcuts_save_or_cancel_without_changing_callbacks(self):
        saved = []
        wizard = self.make_wizard(on_save=lambda *values: saved.append(values))
        wizard.window.update()
        wizard.window.event_generate("<Control-s>")
        wizard.window.update()
        self.assertEqual(len(saved), 1)
        self.assertFalse(wizard.window.winfo_exists())

        canceled = self.make_wizard()
        canceled.window.update()
        canceled.window.event_generate("<Escape>")
        canceled.window.update()
        self.assertFalse(canceled.window.winfo_exists())

    def test_control_enter_starts_scan_with_existing_defaults(self):
        scan_folder = Path(self.temporary.name)
        (scan_folder / "dump.png").write_bytes(b"local texture")
        saved = []
        scans = []
        wizard = self.make_wizard(
            on_save=lambda *values: saved.append(values),
            on_start_scan=lambda *values: scans.append(values),
        )
        wizard.scan_folder.set(str(scan_folder))
        wizard.window.update()
        wizard.window.event_generate("<Control-Return>")
        wizard.window.update()

        self.assertEqual(len(saved), 1)
        self.assertEqual(scans, [(
            str(scan_folder), "", {
                "include_replacements": False,
                "dumps_only": False,
                "force_rescan": False,
            },
        )])
        self.assertFalse(wizard.window.winfo_exists())


if __name__ == "__main__":
    unittest.main()

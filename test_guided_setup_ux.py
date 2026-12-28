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

    def test_action_rows_fit_at_narrow_and_wide_sizes(self):
        wizard = self.make_wizard()
        self.addCleanup(wizard.window.destroy)
        errors = []
        wizard.window.report_callback_exception = lambda *error: errors.append(error)
        for geometry in ("610x470", "900x690", "1200x900"):
            wizard.window.geometry(geometry)
            wizard.window.update()
            for frame in wizard._action_rows:
                for child in frame.winfo_children():
                    self.assertEqual(child.winfo_manager(), "grid")
                    self.assertGreaterEqual(child.winfo_x(), 0)
                    self.assertLessEqual(
                        child.winfo_x() + child.winfo_width(), frame.winfo_width(),
                    )
            for label in wizard._wrapping_labels:
                self.assertLessEqual(
                    int(label.cget("wraplength")), label.master.winfo_width(),
                )
        self.assertEqual(errors, [])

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

    def test_validate_paths_checks_a_selected_scan_folder_without_starting_scan(self):
        scans = []
        saved = []
        wizard = self.make_wizard(
            on_save=lambda *values: saved.append(values),
            on_start_scan=lambda *values: scans.append(values),
        )
        self.addCleanup(wizard.window.destroy)
        wizard.window.update()

        wizard.validate_button.invoke()
        self.assertIn("checked when you start", wizard.diagnostics.get())

        missing = Path(self.temporary.name) / "missing"
        wizard.scan_folder.set(str(missing))
        wizard.validate_button.invoke()
        self.assertIn("directory does not exist", wizard.diagnostics.get())
        self.assertIn(str(missing), wizard.diagnostics.get())
        self.assertFalse(missing.exists())

        wizard.scan_folder.set(self.temporary.name)
        wizard.validate_button.invoke()
        self.assertIn("directory is empty", wizard.diagnostics.get())
        (Path(self.temporary.name) / "dump.png").write_bytes(b"texture")
        wizard.validate_button.invoke()
        self.assertIn("First-scan folder: readable directory", wizard.diagnostics.get())
        self.assertEqual(saved, [])
        self.assertEqual(scans, [])

    def test_validate_reveals_diagnostics_at_narrow_and_large_sizes(self):
        for geometry in ("610x470", "1200x900"):
            with self.subTest(geometry=geometry):
                wizard = self.make_wizard()
                try:
                    wizard.window.geometry(geometry)
                    wizard.scan_folder.set(str(Path(self.temporary.name) / "missing"))
                    wizard.window.update()
                    wizard.validate_button.invoke()
                    wizard.window.update()
                    canvas_top = wizard.canvas.winfo_rooty()
                    canvas_bottom = canvas_top + wizard.canvas.winfo_height()
                    text_top = wizard.diagnostics_text.winfo_rooty()
                    text_bottom = text_top + wizard.diagnostics_text.winfo_height()
                    self.assertGreaterEqual(text_top, canvas_top)
                    self.assertLessEqual(text_bottom, canvas_bottom)
                    self.assertTrue(wizard.validate_button.winfo_ismapped())
                    self.assertIn("directory does not exist",
                                  wizard.diagnostics_text.get("1.0", "end-1c"))
                finally:
                    wizard.window.destroy()

    def test_keyboard_shortcuts_save_or_cancel_without_changing_callbacks(self):
        saved = []
        wizard = self.make_wizard(on_save=lambda *values: saved.append(values))
        wizard.window.update()
        wizard.window.focus_force()
        wizard.window.event_generate("<Control-s>")
        wizard.window.update()
        self.assertEqual(len(saved), 1)
        self.assertFalse(wizard.window.winfo_exists())

        canceled = self.make_wizard()
        canceled.window.update()
        canceled.window.focus_force()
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
        wizard.window.focus_force()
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

    def test_scan_plan_explains_effective_options_and_preserves_choices(self):
        scans = []
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        source = folder / "dump.png"
        source.write_bytes(b"local texture")
        for geometry in ("610x470", "900x690"):
            with self.subTest(geometry=geometry):
                wizard = self.make_wizard(
                    on_start_scan=lambda *values: scans.append(values),
                )
                try:
                    wizard.scan_folder.set(str(folder))
                    wizard.window.geometry(geometry)
                    wizard.window.update()
                    self.assertIn("replacement folders are excluded", wizard.scan_plan.get())
                    options = {
                        child.cget("text"): child
                        for frame in wizard._action_rows
                        for child in frame.winfo_children()
                    }
                    options["Include replacement folders"].invoke()
                    self.assertIn("replacement, and other", wizard.scan_plan.get())
                    options["Dumps only"].invoke()
                    options["Force rescan"].invoke()
                    wizard.window.update()
                    self.assertIn("takes precedence", wizard.scan_plan.get())
                    self.assertIn("bypassed", wizard.scan_plan.get())
                    if geometry == "900x690":
                        options["Dumps only"].invoke()
                        self.assertTrue(wizard.include_replacements.get())
                        self.assertIn("replacement, and other", wizard.scan_plan.get())
                    wizard._start_scan()
                    self.assertFalse(wizard.window.winfo_exists())
                    self.assertEqual(wizard.include_replacements.trace_info(), [])
                    self.assertEqual(wizard.dumps_only.trace_info(), [])
                    self.assertEqual(wizard.force_rescan.trace_info(), [])
                    self.assertEqual(scans[-1][2], {
                        "include_replacements": True,
                        "dumps_only": geometry == "610x470",
                        "force_rescan": True,
                    })
                    self.assertEqual(source.read_bytes(), b"local texture")
                finally:
                    if wizard.window.winfo_exists():
                        wizard.window.destroy()


if __name__ == "__main__":
    unittest.main()

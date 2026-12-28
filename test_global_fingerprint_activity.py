import gc
import threading
import time
import unittest
from unittest.mock import PropertyMock, patch

import app


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class GlobalFingerprintActivityTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.window = app.TextureDatabaseApp(self.root)
        self.root.update()
        self.releases = []

    def tearDown(self):
        for event in self.releases:
            event.set()
        self.pump(lambda: not self.window._fingerprint_activities)
        self.window._cleanup_working_database()
        self.root.destroy()
        del self.window
        del self.root
        gc.collect()

    def pump(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if condition():
                return True
            time.sleep(0.01)
        return False

    def worker_catalog(self):
        entered = threading.Event()
        release = threading.Event()
        self.releases.append(release)

        class WorkerCatalog:
            def __init__(self, _filename):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def generate_missing_fingerprints(self, *args, progress, cancel_check, **kwargs):
                progress(3, 2, 1)
                entered.set()
                release.wait(5)
                cancelled = cancel_check.is_set()
                return {
                    "processed": 3, "fingerprinted": 2, "skipped": 1,
                    "unchanged": 0, "errors": [], "cancelled": cancelled,
                }

        return WorkerCatalog, entered, release

    def invoke_generate(self, dialog):
        widgets = [dialog]
        while widgets:
            widget = widgets.pop()
            if isinstance(widget, app.ttk.Button) and widget.cget("text") == "Generate":
                widget.invoke()
                return
            widgets.extend(widget.winfo_children())
        self.fail("Generate button not found")

    def test_existing_dialog_blocks_manual_and_automatic_opening(self):
        self.window.generate_missing_fingerprints()
        dialog = self.window._fingerprint_generation_dialog
        dialog.withdraw()
        self.window.generate_missing_fingerprints()
        self.root.update()
        self.assertIs(self.window._fingerprint_generation_dialog, dialog)
        self.assertNotEqual(dialog.state(), "withdrawn")
        self.window.generate_missing_fingerprints(automatic=True, path_root="scanned")
        self.assertIs(self.window._fingerprint_generation_dialog, dialog)
        self.assertEqual(
            sum(isinstance(child, app.tk.Toplevel) for child in self.root.winfo_children()), 1,
        )
        dialog.destroy()

    def test_two_deferred_automatic_requests_open_only_one_dialog(self):
        callbacks = []
        schedule = app._schedule_owned_callback

        def capture(owner, delay, callback, **kwargs):
            if delay == 1200:
                callbacks.append(callback)
                return "captured"
            return schedule(owner, delay, callback, **kwargs)

        self.window._workspace_preferences["fingerprint_auto_after_scan"] = True
        with patch.object(app, "_schedule_owned_callback", side_effect=capture):
            self.window._maybe_start_automatic_fingerprinting(path_root="first")
            self.window._maybe_start_automatic_fingerprinting(path_root="second")
            self.assertEqual(len(callbacks), 2)
            callbacks[0]()
            dialog = self.window._fingerprint_generation_dialog
            callbacks[1]()
            self.assertIs(self.window._fingerprint_generation_dialog, dialog)
            self.assertEqual(
                sum(isinstance(child, app.tk.Toplevel) for child in self.root.winfo_children()), 1,
            )
            dialog.destroy()

    def test_destroyed_running_dialog_blocks_new_generation_until_worker_finishes(self):
        catalog, entered, release = self.worker_catalog()
        with patch.object(app, "SQLiteCatalog", catalog), patch.object(self.window, "refresh"):
            self.window.generate_missing_fingerprints()
            dialog = self.window._fingerprint_generation_dialog
            self.invoke_generate(dialog)
            self.assertTrue(self.pump(entered.is_set))
            dialog.destroy()
            self.window.generate_missing_fingerprints()
            self.assertIsNone(self.window._fingerprint_generation_dialog)
            self.assertIn("still canceling", self.window.status.get())
            self.window.generate_missing_fingerprints(automatic=True, path_root="scanned")
            self.assertIsNone(self.window._fingerprint_generation_dialog)
            release.set()
            self.assertTrue(self.pump(lambda: not self.window._fingerprint_generation_running))
            self.window.generate_missing_fingerprints()
            self.assertIsNotNone(self.window._fingerprint_generation_dialog)
            self.window._fingerprint_generation_dialog.destroy()

    def test_automatic_job_progress_scan_priority_and_cancellation(self):
        catalog, entered, release = self.worker_catalog()
        with patch.object(app, "SQLiteCatalog", catalog), patch.object(self.window, "refresh"):
            self.window.generate_missing_fingerprints(
                automatic=True, path_root="scanned",
            )
            dialog = self.window._fingerprint_generation_dialog
            self.assertTrue(self.pump(entered.is_set))
            self.assertTrue(self.pump(lambda: "Processed 3" in self.window._scan_activity_text.get()))
            self.assertIsNone(dialog.grab_current())
            self.window._scan_active = True
            self.window._scan_phase = "scanning"
            self.window._scan_cancel_event = threading.Event()
            self.window._set_scan_activity("Scanning…")
            self.assertIn("Processed 3", self.window._scan_activity_text.get())
            self.window._scan_activity_cancel.invoke()
            self.assertTrue(self.window._scan_cancel_event.is_set())
            self.assertEqual(self.window._scan_activity_cancel.cget("text"), "Cancel fingerprinting")
            self.window._scan_activity_cancel.invoke()
            self.assertIn("canceling", self.window._scan_activity_text.get().lower())
            release.set()
            self.assertTrue(self.pump(lambda: not self.window._fingerprint_activities))
            self.assertIn("canceled", self.window.status.get())
            self.assertIn("Canceling scan", self.window._scan_activity_text.get())
            self.window._scan_active = False
            self.window._set_scan_activity("")
            dialog.destroy()

    def test_monitor_batch_does_not_turn_watcher_into_a_job(self):
        catalog, entered, release = self.worker_catalog()
        with patch.object(app, "SQLiteCatalog", catalog):
            self.window._start_monitor_fingerprint("catalog", ["texture"])
            self.assertTrue(self.pump(entered.is_set))
            self.assertTrue(self.pump(lambda: "processing 3" in self.window._scan_activity_text.get()))
            self.window._scan_activity_cancel.invoke()
            self.assertTrue(self.window._monitor_fingerprint_cancel.is_set())
            release.set()
            self.assertTrue(self.pump(lambda: not self.window._monitor_fingerprint_active))
            self.assertEqual(self.window._monitor_fingerprint_status, "canceled")
            self.assertFalse(self.window._scan_activity_frame.winfo_manager())

    def test_idle_running_watcher_has_no_cancel_activity(self):
        with patch.object(
            type(self.window._directory_monitor), "running",
            new_callable=PropertyMock, return_value=True,
        ):
            self.window._poll_monitor_workspace()
            self.assertFalse(self.window._scan_activity_frame.winfo_manager())
            self.assertFalse(self.window._fingerprint_activities)

    def test_organization_activity_is_global_and_uses_its_cancel_action(self):
        cancelled = threading.Event()
        self.window._set_fingerprint_activity(
            "organization", "Organizing files · 2/5", cancelled.set,
            cancel_label="Cancel organization",
        )
        self.assertTrue(self.window._scan_activity_frame.winfo_manager())
        self.assertIn("Organizing files · 2/5", self.window._scan_activity_text.get())
        self.assertEqual(
            self.window._scan_activity_cancel.cget("text"), "Cancel organization",
        )
        self.window._scan_activity_cancel.invoke()
        self.assertTrue(cancelled.is_set())
        self.window._set_fingerprint_activity("organization", "", None)
        self.assertFalse(self.window._scan_activity_frame.winfo_manager())

    def test_concurrent_jobs_keep_progress_and_cancel_the_selected_operation(self):
        first_cancel = threading.Event()
        second_cancel = threading.Event()
        self.window._set_fingerprint_activity(
            "first-job", "Import · 2/5", first_cancel.set,
            cancel_label="Cancel import",
        )
        self.window._set_fingerprint_activity(
            "second-job", "Export · 3/8", second_cancel.set,
            cancel_label="Cancel export",
        )
        self.assertIn("Import · 2/5", self.window._scan_activity_text.get())
        self.assertIn("Export · 3/8", self.window._scan_activity_text.get())
        self.window._scan_activity_selection.set("Export · 3/8")
        self.window._select_scan_activity()
        self.assertEqual(self.window._scan_activity_cancel.cget("text"), "Cancel export")
        self.window._scan_activity_cancel.invoke()
        self.assertFalse(first_cancel.is_set())
        self.assertTrue(second_cancel.is_set())
        self.window._set_fingerprint_activity("first-job", "", None)
        self.window._set_fingerprint_activity("second-job", "", None)

    def test_category_suggestion_phase_stays_visible_and_cancellable(self):
        entered = threading.Event()
        release = threading.Event()
        self.releases.append(release)

        class WorkerCatalog:
            def __init__(self, _filename):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def generate_missing_fingerprints(self, *args, **kwargs):
                return {
                    "processed": 3, "fingerprinted": 2, "skipped": 1,
                    "unchanged": 0, "errors": [], "cancelled": False,
                }

            def generate_image_content_suggestions(self, *, progress, cancel_check, **kwargs):
                progress(3, 10)
                entered.set()
                release.wait(5)
                return {"processed": 3, "cancelled": cancel_check(), "next_offset": None}

        self.window._workspace_preferences["image_content_auto_after_scan"] = True
        with patch.object(app, "SQLiteCatalog", WorkerCatalog), \
                patch.object(self.window, "refresh"), \
                patch.object(self.window, "_review_center_reset_page"):
            self.window.generate_missing_fingerprints(automatic=True, path_root="scanned")
            dialog = self.window._fingerprint_generation_dialog
            self.assertTrue(self.pump(entered.is_set))
            self.assertTrue(self.pump(lambda: "suggestions" in self.window._scan_activity_text.get()))
            self.assertIn("3 scanned textures examined", self.window._scan_activity_text.get())
            self.assertNotIn("of 10", self.window._scan_activity_text.get())
            self.window._scan_activity_cancel.invoke()
            release.set()
            self.assertTrue(self.pump(lambda: not self.window._fingerprint_activities))
            self.assertIn("canceled", self.window.status.get())
            dialog.destroy()

    def test_destroyed_dialog_cancels_but_poll_finishes_on_root(self):
        catalog, entered, release = self.worker_catalog()
        with patch.object(app, "SQLiteCatalog", catalog), patch.object(self.window, "refresh"):
            self.window.generate_missing_fingerprints(automatic=True, path_root="scanned")
            dialog = self.window._fingerprint_generation_dialog
            self.assertTrue(self.pump(entered.is_set))
            dialog.destroy()
            self.assertIn("canceling", self.window._scan_activity_text.get().lower())
            release.set()
            self.assertTrue(self.pump(lambda: not self.window._fingerprint_activities))
            self.assertIn("canceled", self.window.status.get())

    def test_simultaneous_jobs_cancel_independently(self):
        manual_catalog, manual_entered, manual_release = self.worker_catalog()
        monitor_catalog, monitor_entered, monitor_release = self.worker_catalog()

        def catalog(filename):
            return (monitor_catalog if str(filename) == "monitor" else manual_catalog)(filename)

        with patch.object(app, "SQLiteCatalog", catalog), patch.object(self.window, "refresh"):
            self.window.generate_missing_fingerprints(automatic=True, path_root="scanned")
            dialog = self.window._fingerprint_generation_dialog
            self.assertTrue(self.pump(manual_entered.is_set))
            self.window._start_monitor_fingerprint("monitor", ["texture"])
            self.assertTrue(self.pump(monitor_entered.is_set))
            self.assertTrue(self.pump(lambda: "processing 3" in self.window._scan_activity_text.get()))
            self.assertIn("Fingerprinting:", self.window._scan_activity_text.get())
            self.window._scan_activity_cancel.invoke()
            self.assertFalse(self.window._monitor_fingerprint_cancel.is_set())
            self.window._scan_activity_cancel.invoke()
            self.assertTrue(self.window._monitor_fingerprint_cancel.is_set())
            manual_release.set()
            self.assertTrue(self.pump(lambda: len(self.window._fingerprint_activities) == 1))
            self.assertIn("Monitor fingerprinting", self.window._scan_activity_text.get())
            monitor_release.set()
            self.assertTrue(self.pump(lambda: not self.window._fingerprint_activities))
            dialog.destroy()

    def test_manual_job_and_earlier_monitor_cancel_independently(self):
        manual_catalog, manual_entered, manual_release = self.worker_catalog()
        monitor_catalog, monitor_entered, monitor_release = self.worker_catalog()

        def catalog(filename):
            return (monitor_catalog if str(filename) == "monitor" else manual_catalog)(filename)

        with patch.object(app, "SQLiteCatalog", catalog), patch.object(self.window, "refresh"):
            self.window._start_monitor_fingerprint("monitor", ["texture"])
            self.assertTrue(self.pump(monitor_entered.is_set))
            self.window.generate_missing_fingerprints()
            dialog = self.window._fingerprint_generation_dialog
            self.invoke_generate(dialog)
            self.assertTrue(self.pump(manual_entered.is_set))
            self.window._scan_activity_cancel.invoke()
            self.assertTrue(self.window._monitor_fingerprint_cancel.is_set())
            self.assertIn("Fingerprinting:", self.window._scan_activity_text.get())
            monitor_release.set()
            self.assertTrue(self.pump(lambda: not self.window._monitor_fingerprint_active))
            self.assertTrue(self.window._fingerprint_generation_running)
            self.window._scan_activity_cancel.invoke()
            manual_release.set()
            self.assertTrue(self.pump(lambda: not self.window._fingerprint_generation_running))
            self.assertIn("canceled", self.window.status.get())
            dialog.destroy()

    def test_failed_worker_start_removes_activity(self):
        with patch.object(app.threading.Thread, "start", side_effect=RuntimeError("failed")):
            self.window._start_monitor_fingerprint("catalog", ["texture"])
        self.assertFalse(self.window._monitor_fingerprint_active)
        self.assertFalse(self.window._fingerprint_activities)
        self.assertIn("failed", self.window._monitor_fingerprint_status)


if __name__ == "__main__":
    unittest.main()

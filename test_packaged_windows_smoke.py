import faulthandler
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import app
import game_identity
from packaged_windows_smoke import _pump_until, run_packaged_smoke


class PackagedWindowsSmokeTests(unittest.TestCase):
    def test_packaged_smoke_blocks_network_before_application_construction(self):
        if app.tk is None:
            self.skipTest("Tk is unavailable")
        try:
            root = app.tk.Tk()
        except app.tk.TclError:
            self.skipTest("Tk display is unavailable")
        root.destroy()

        def try_network(_root):
            with socket.socket() as connection:
                connection.connect(("127.0.0.1", 1))

        with tempfile.TemporaryDirectory() as directory:
            stage_log = Path(directory) / "stages.log"
            with (
                patch.object(app, "TextureDatabaseApp", side_effect=try_network),
                patch.object(sys, "argv", ["app.py", "--packaged-smoke-test"]),
                patch.dict(os.environ, {
                    "PS2TDB_PACKAGED_SMOKE_LOG": str(stage_log),
                    "PS2TDB_PACKAGED_SMOKE_DIAGNOSTICS": "",
                }),
                patch("packaged_windows_smoke.run_packaged_smoke") as smoke,
            ):
                with self.assertRaises(SystemExit) as raised:
                    app.main()
            self.assertEqual(raised.exception.code, 1)
            self.assertIn(
                "The packaged smoke test attempted a network connection",
                stage_log.read_text(encoding="utf-8"),
            )
            smoke.assert_not_called()

    def test_network_is_rejected_during_startup_checks(self):
        root = Mock()
        root.title.return_value = "PS2 Texture Database"
        window = Mock()
        window._app_icon.width.return_value = 1
        window._app_icon.height.return_value = 1

        def try_network(_serial):
            with socket.socket() as connection:
                connection.connect(("127.0.0.1", 1))

        with (
            patch.dict(sys.modules, {"__main__": app}),
            patch.object(game_identity, "known_title", side_effect=try_network),
            patch.dict(os.environ, {
                "PS2TDB_PACKAGED_SMOKE_LOG": "",
                "PS2TDB_PACKAGED_SMOKE_DIAGNOSTICS": "",
            }),
        ):
            with self.assertRaisesRegex(AssertionError, "attempted a network connection"):
                run_packaged_smoke(root, window)

    def test_tk_callback_errors_are_not_hidden_by_completed_predicate(self):
        class Root:
            def update(self):
                pass

        def check_errors():
            raise RuntimeError("callback failed")

        with self.assertRaisesRegex(RuntimeError, "callback failed"):
            _pump_until(Root(), lambda: True, "scan", check_errors=check_errors)

    def test_diagnostics_capture_a_blocked_stage_and_failure_log(self):
        root = Mock()
        root.title.return_value = "PS2 Texture Database"
        window = Mock()
        window._app_icon.width.return_value = 1
        window._app_icon.height.return_value = 1
        start_dump = faulthandler.dump_traceback_later

        def shorten_dump(_timeout, **kwargs):
            start_dump(0.05, **kwargs)

        def block_then_fail(_serial):
            time.sleep(0.2)
            raise RuntimeError("startup check failed")

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            stage_log = Path(directory) / "stages.log"
            diagnostic_log = Path(directory) / "diagnostics.log"
            with (
                patch.dict(sys.modules, {"__main__": app}),
                patch.dict(os.environ, {
                    "PS2TDB_PACKAGED_SMOKE_LOG": str(stage_log),
                    "PS2TDB_PACKAGED_SMOKE_DIAGNOSTICS": str(diagnostic_log),
                }),
                patch.object(game_identity, "known_title", side_effect=block_then_fail),
                patch.object(faulthandler, "dump_traceback_later", side_effect=shorten_dump),
            ):
                with self.assertRaisesRegex(RuntimeError, "startup check failed"):
                    run_packaged_smoke(root, window)
            self.assertIn("startup check failed", stage_log.read_text(encoding="utf-8"))
            self.assertIn("block_then_fail", diagnostic_log.read_text(encoding="utf-8"))

    def test_scan_error_dialog_fails_and_is_logged(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            workspace = Path(directory)
            stage_log = workspace / "stages.log"
            with (
                patch.dict(sys.modules, {"__main__": app}),
                patch.dict(os.environ, {
                    "PS2TDB_PACKAGED_SMOKE_LOG": str(stage_log),
                    "PS2TDB_PACKAGED_SMOKE_DIAGNOSTICS": "",
                }),
                patch.object(app, "_workspace_preferences_path",
                             return_value=workspace / "preferences.json"),
            ):
                root = app.tk.Tk()
                window = app.TextureDatabaseApp(root)

                def fail_scan(*_args, **_kwargs):
                    window._scan_results.put((None, 0, RuntimeError("scan failed")))

                try:
                    with patch.object(
                        app.TextureDatabaseApp, "_scan_folder_worker_run",
                        side_effect=fail_scan,
                    ):
                        with self.assertRaisesRegex(AssertionError, "scan failed"):
                            run_packaged_smoke(root, window)
                finally:
                    if root.tk.call("info", "commands", "."):
                        root.destroy()
            self.assertIn("ERROR: Tk callback failed", stage_log.read_text(encoding="utf-8"))

    def test_packaged_smoke_exercises_scan_review_save_and_shutdown(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            workspace = Path(directory)
            stage_log = workspace / "stages.log"
            diagnostic_log = workspace / "diagnostics.log"
            with (
                patch.dict(sys.modules, {"__main__": app}),
                patch.dict(os.environ, {
                    "PS2TDB_PACKAGED_SMOKE_LOG": str(stage_log),
                    "PS2TDB_PACKAGED_SMOKE_DIAGNOSTICS": str(diagnostic_log),
                }),
                patch.object(app, "_workspace_preferences_path",
                             return_value=workspace / "preferences.json"),
            ):
                root = app.tk.Tk()
                window = app.TextureDatabaseApp(root)
                try:
                    run_packaged_smoke(root, window)
                finally:
                    if root.tk.call("info", "commands", "."):
                        root.destroy()
            stages = stage_log.read_text(encoding="utf-8")
            self.assertIn("START: local texture scan", stages)
            self.assertIn("PASS: scan review contains 1 item", stages)
            self.assertIn("PASS: catalog reopen and metadata persistence", stages)
            self.assertIn("PASS: clean application shutdown", stages)
            self.assertIn("periodic traceback capture stopped", diagnostic_log.read_text())


if __name__ == "__main__":
    unittest.main()

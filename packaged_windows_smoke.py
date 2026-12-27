"""Acceptance smoke test run from the bundled Windows executable."""

from __future__ import annotations

import faulthandler
import os
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import time
import traceback
from unittest.mock import patch

from PIL import Image


@contextmanager
def reject_network_connections():
    def reject_network(*_args, **_kwargs):
        raise AssertionError("The packaged smoke test attempted a network connection.")

    with ExitStack() as guards:
        for name in ("connect", "connect_ex", "send", "sendall", "sendto", "sendmsg"):
            if hasattr(socket.socket, name):
                guards.enter_context(
                    patch.object(socket.socket, name, reject_network)
                )
        for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex",
                     "gethostbyaddr", "getnameinfo"):
            guards.enter_context(patch.object(socket, name, reject_network))
        yield


def _log(message: str) -> None:
    filename = os.environ.get("PS2TDB_PACKAGED_SMOKE_LOG")
    if filename:
        with open(filename, "a", encoding="utf-8") as stream:
            stream.write(message + "\n")


def _pump_until(root, predicate, stage: str, timeout: float = 60.0, *, check_errors=None) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if check_errors:
            check_errors()
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"Timed out during packaged smoke test: {stage}")


def run_packaged_smoke(root, application) -> None:
    import __main__ as app_module
    from game_identity import known_title

    diagnostic_path = os.environ.get("PS2TDB_PACKAGED_SMOKE_DIAGNOSTICS")
    diagnostic = open(diagnostic_path, "w", encoding="utf-8") if diagnostic_path else None
    callback_errors = []

    def report_callback_exception(exc_type, exc_value, exc_traceback):
        formatted = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
        _log("ERROR: Tk callback failed\n" + formatted)
        callback_errors.append(exc_value.with_traceback(exc_traceback))

    def check_callback_errors():
        if callback_errors:
            raise callback_errors.pop(0)

    def unexpected_dialog(title, message, **_kwargs):
        raise AssertionError(f"Unexpected dialog: {title}: {message}")

    def scan_notice(title, message, **kwargs):
        if title != "Scan complete":
            unexpected_dialog(title, message, **kwargs)
        _log(f"INFO: {title}: {message}")
        scan_notices.append(title)

    def confirm_reopen(title, message, **kwargs):
        if title != "Replace catalog and clear undo history":
            unexpected_dialog(title, message, **kwargs)
        _log(f"INFO: accepted expected confirmation: {title}")
        return True

    def inspect_review(filename, **_kwargs):
        try:
            with closing(sqlite3.connect(filename)) as connection:
                count = connection.execute("SELECT COUNT(*) FROM review_items").fetchone()[0]
            assert count == 1, f"Unexpected scan review count: {count}"
            review_counts.append(count)
            _log(f"PASS: scan review contains {count} item")
        finally:
            application._remove_scan_review_database(filename)

    scan_notices = []
    review_counts = []
    original_callback_handler = root.report_callback_exception
    dialogs = ExitStack()
    try:
        if diagnostic:
            diagnostic.write("Periodic all-thread tracebacks while packaged smoke is running.\n")
            diagnostic.flush()
            faulthandler.dump_traceback_later(20, repeat=True, file=diagnostic)
        root.report_callback_exception = report_callback_exception
        for name in ("showinfo", "showwarning", "showerror", "askyesno", "askyesnocancel"):
            dialogs.enter_context(
                patch.object(app_module.messagebox, name, side_effect=unexpected_dialog)
            )
        dialogs.enter_context(reject_network_connections())
        _log("START: startup")
        root.update()
        check_callback_errors()
        assert root.title() == "PS2 Texture Database", root.title()
        assert application._app_icon is not None, "Bundled application icon did not load."
        assert application._app_icon.width() > 0 and application._app_icon.height() > 0

        bundle_root = Path(getattr(sys, "_MEIPASS", Path(app_module.__file__).parent))
        assert (bundle_root / "assets" / "panda-icon.png").is_file()
        assert (bundle_root / "assets" / "ps2-serials.csv").is_file()
        assert known_title("SLUS-20312") == "Final Fantasy X"
        _log("PASS: startup, bundled icon, and offline game serial data")

        with tempfile.TemporaryDirectory(prefix="ps2tdb-windows-smoke-") as temporary:
            workspace = Path(temporary)
            textures = workspace / "textures"
            textures.mkdir()
            image_path = textures / "fixture.png"
            with Image.new("RGB", (48, 32), (32, 96, 160)) as image:
                image.save(image_path)

            _log("START: local texture scan")
            with (
                patch.object(app_module.filedialog, "askdirectory", return_value=str(textures)),
                patch.object(
                    app_module.simpledialog, "askstring", return_value="SLUS-20312",
                ),
                patch.object(app_module.messagebox, "showinfo", side_effect=scan_notice),
                patch.object(app_module.messagebox, "showerror", side_effect=unexpected_dialog),
                patch.object(app_module.messagebox, "showwarning", side_effect=unexpected_dialog),
                patch.object(application, "_show_scan_review_dialog", side_effect=inspect_review),
            ):
                application.scan_folder()
                _pump_until(root, lambda: not application._scan_active, "folder scan",
                            check_errors=check_callback_errors)
            assert scan_notices == ["Scan complete"], scan_notices
            assert review_counts == [1], review_counts
            records, total = application.sqlite_catalog.query_page(limit=10)
            assert total == 1 and len(records) == 1, (total, records)
            texture_id = records[0]["id"]
            _log("PASS: catalog creation and local texture scan")

            _log("START: gallery browsing and local image preview")
            application.view_mode = "gallery"
            application.refresh()
            _pump_until(
                root,
                lambda: texture_id in application._gallery_visible_ids,
                "gallery rendering",
                check_errors=check_callback_errors,
            )
            _pump_until(
                root,
                lambda: not application._thumbnail_pending["main"],
                "local gallery preview",
                check_errors=check_callback_errors,
            )
            card = application._gallery_cards[("main", texture_id)]
            assert card["image"] is not None, "The local gallery preview did not decode."
            _log("PASS: gallery browsing and local image preview")

            _log("START: metadata editing")
            application.open_texture_by_id(texture_id)
            root.update()
            check_callback_errors()
            application.detail_vars["description"].set("Packaged smoke edit")
            assert application.save_details(), "Metadata editing failed."
            _log("PASS: metadata editing")

            _log("START: database save")
            destination = workspace / "smoke.ps2tdb"
            with patch.object(
                app_module.filedialog, "asksaveasfilename", return_value=str(destination),
            ):
                assert application.save_as(), "Save As did not start."
            _pump_until(
                root,
                lambda: not application._save_in_progress,
                "database save",
                check_errors=check_callback_errors,
            )
            assert destination.is_file(), "The saved catalog was not created."
            _log("PASS: database save")

            _log("START: catalog reopen")
            with (
                patch.object(
                    app_module.filedialog, "askopenfilename", return_value=str(destination),
                ),
                patch.object(app_module.messagebox, "askyesno", side_effect=confirm_reopen),
            ):
                application.open_database()
            reopened = application.sqlite_catalog.get_texture(texture_id)
            assert reopened is not None
            assert reopened["description"] == "Packaged smoke edit", reopened
            _log("PASS: catalog reopen and metadata persistence")

        _log("START: clean application shutdown")
        application.close()
        check_callback_errors()
        assert not root.tk.call("info", "commands", "."), (
            "The application window did not close."
        )
        assert application._thumbnail_stop.is_set(), "Thumbnail workers were not stopped."
        try:
            application.sqlite_catalog.connection.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            pass
        else:
            raise AssertionError("The SQLite catalog connection remained open after shutdown.")
        _log("PASS: clean application shutdown and SQLite connection release")
    except BaseException:
        _log(traceback.format_exc())
        raise
    finally:
        root.report_callback_exception = original_callback_handler
        if diagnostic:
            faulthandler.cancel_dump_traceback_later()
            diagnostic.write("Packaged smoke finished; periodic traceback capture stopped.\n")
            diagnostic.close()
        dialogs.close()

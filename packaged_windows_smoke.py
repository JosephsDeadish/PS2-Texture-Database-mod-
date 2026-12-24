"""Acceptance smoke test run from the bundled Windows executable."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import time
import traceback
from unittest.mock import patch

from PIL import Image


def _log(message: str) -> None:
    filename = os.environ.get("PS2TDB_PACKAGED_SMOKE_LOG")
    if filename:
        with open(filename, "a", encoding="utf-8") as stream:
            stream.write(message + "\n")


def _pump_until(root, predicate, stage: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"Timed out during packaged smoke test: {stage}")


def run_packaged_smoke(root, application) -> None:
    import __main__ as app_module
    from game_identity import known_title

    try:
        root.update()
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

            def reject_network(*_args, **_kwargs):
                raise AssertionError("The packaged smoke test attempted a network connection.")

            with (
                patch.object(socket.socket, "connect", reject_network),
                patch.object(app_module.filedialog, "askdirectory", return_value=str(textures)),
                patch.object(
                    app_module.simpledialog, "askstring", return_value="SLUS-20312",
                ),
            ):
                application.scan_folder()
                _pump_until(root, lambda: not application._scan_active, "folder scan")
            records, total = application.sqlite_catalog.query_page(limit=10)
            assert total == 1 and len(records) == 1, (total, records)
            texture_id = records[0]["id"]
            _log("PASS: catalog creation and local texture scan")

            application.view_mode = "gallery"
            application.refresh()
            _pump_until(
                root,
                lambda: texture_id in application._gallery_visible_ids,
                "gallery rendering",
            )
            _pump_until(
                root,
                lambda: not application._thumbnail_pending["main"],
                "local gallery preview",
            )
            card = application._gallery_cards[("main", texture_id)]
            assert card["image"] is not None, "The local gallery preview did not decode."
            _log("PASS: gallery browsing and local image preview")

            application.open_texture_by_id(texture_id)
            root.update()
            application.detail_vars["description"].set("Packaged smoke edit")
            assert application.save_details(), "Metadata editing failed."
            _log("PASS: metadata editing")

            destination = workspace / "smoke.ps2tdb"
            with patch.object(
                app_module.filedialog, "asksaveasfilename", return_value=str(destination),
            ):
                assert application.save_as(), "Save As did not start."
            _pump_until(
                root,
                lambda: not application._save_in_progress,
                "database save",
            )
            assert destination.is_file(), "The saved catalog was not created."
            _log("PASS: database save")

            with (
                patch.object(
                    app_module.filedialog, "askopenfilename", return_value=str(destination),
                ),
                patch.object(app_module.messagebox, "askyesno", return_value=True),
            ):
                application.open_database()
            reopened = application.sqlite_catalog.get_texture(texture_id)
            assert reopened is not None
            assert reopened["description"] == "Packaged smoke edit", reopened
            _log("PASS: catalog reopen and metadata persistence")

        application.close()
        assert not root.winfo_exists(), "The application window did not close."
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

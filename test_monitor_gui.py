import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from pcsx2_monitor import MonitoredDirectory


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class MonitoringGuiTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.root.withdraw()
        self.window = app.TextureDatabaseApp(self.root)
        self.addCleanup(self.window._sqlite_working_directory.cleanup)
        self.addCleanup(self.window.sqlite_catalog.close)
        self.addCleanup(self.window._stop_thumbnail_workers)
        self.addCleanup(self.window._directory_monitor.stop)
        self.addCleanup(self.root.destroy)

    @staticmethod
    def png_bytes():
        from PIL import Image
        import io

        output = io.BytesIO()
        Image.new("RGBA", (8, 8), (30, 80, 120, 255)).save(output, format="PNG")
        return output.getvalue()

    def test_monitoring_and_coverage_workspaces_open(self):
        self.window.open_monitoring_workspace()
        self.window.open_texture_coverage()
        self.root.update()
        titles = {
            widget.title() for widget in self.root.winfo_children()
            if isinstance(widget, app.tk.Toplevel)
        }
        self.assertIn("Live PCSX2 texture monitoring", titles)
        self.assertIn("Replacement target coverage", titles)
        self.assertEqual(self.window.sqlite_catalog.coverage_summary()["target_count"], 0)

    def test_stable_monitored_file_uses_existing_recognition_and_review_queue(self):
        directory = Path(self.temporary.name) / "replacement-textures"
        directory.mkdir()
        texture_path = directory / "00000000ABCDEF01.png"
        texture_path.write_bytes(self.png_bytes())
        self.window.sqlite_catalog.import_records([{
            "id": "documented-target",
            "game": "Monitor Test Game",
            "game_serial": "SLUS-12345",
            "executable_crc": "AB12CD34",
            "region": "NTSC-U",
            "revision": "1.00",
            "path": "",
            "file_name": texture_path.name,
            "pcsx2_identifier": texture_path.stem,
            "pcsx2_identifier_explicit": True,
            "description": "Manual documentation is retained",
            "tags": ["confirmed"],
            "related": [],
        }])
        self.window._directory_monitor.set_directories([
            MonitoredDirectory(
                str(directory), game_id="release", game_title="Monitor Test Game",
                game_serial="SLUS-12345", executable_crc="AB12CD34",
                region="NTSC-U", revision="1.00", classification="replacement",
            )
        ])
        self.window._directory_monitor.poll_once()
        self.window._directory_monitor.poll_once()
        with patch.object(app.messagebox, "showinfo"):
            self.window._poll_monitor_workspace()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                self.root.update()
                self.window._poll_monitor_workspace()
                if (
                    not self.window._scan_active
                    and not self.window._monitor_capture_active
                    and self.window._monitor_capture_results.empty()
                ):
                    break
                time.sleep(0.01)
        self.assertFalse(self.window._scan_active)
        record = self.window.sqlite_catalog.get_texture("documented-target")
        self.assertEqual(record["description"], "Manual documentation is retained")
        self.assertEqual(record["tags"], ["confirmed"])
        versions = self.window.sqlite_catalog.file_versions("documented-target")
        self.assertTrue(any(
            Path(item["local_path"]).resolve() == texture_path.resolve()
            and item["classification"] == "replacement" and item["available"]
            for item in versions
        ))
        self.assertTrue(texture_path.is_file())
        self.assertTrue(self.window._monitor_pending_review)

    def test_full_coverage_export_runs_in_background_and_omits_local_paths(self):
        destination = Path(self.temporary.name) / "coverage.json"
        self.window.sqlite_catalog.import_records([{
            "id": "metadata-only-target",
            "game": "Coverage Test Game",
            "game_serial": "SLUS-54321",
            "executable_crc": "CD34EF56",
            "region": "NTSC-U",
            "revision": "1.00",
            "path": "",
            "file_name": "0000000000000001.png",
            "pcsx2_identifier": "0000000000000001",
            "pcsx2_identifier_explicit": True,
            "description": "Catalog target without a local image",
            "tags": [],
            "related": [],
        }])
        with patch.object(
            app.filedialog, "asksaveasfilename", return_value=str(destination),
        ):
            self.window._export_texture_coverage(
                self.window.sqlite_catalog, {}, self.root,
            )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not destination.exists():
            self.root.update()
            time.sleep(0.01)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and "Exported metadata-only" not in self.window.status.get():
            self.root.update()
            time.sleep(0.01)
        report = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(report["summary"]["target_count"], 1)
        self.assertEqual(report["targets"][0]["texture_id"], "metadata-only-target")
        self.assertNotIn("local_path", report["targets"][0])

    def test_missing_replacement_gallery_shows_paginated_metadata_without_images(self):
        self.window.sqlite_catalog.import_records([{
            "id": "missing-replacement-target",
            "game": "Gallery Test Game",
            "game_serial": "SLUS-98765",
            "executable_crc": "EF56AB78",
            "region": "NTSC-U",
            "revision": "1.00",
            "path": "",
            "file_name": "0000000000000002.png",
            "pcsx2_identifier": "0000000000000002",
            "pcsx2_identifier_explicit": True,
            "description": "Metadata remains available without local images",
            "tags": [],
            "related": [],
        }])
        self.window._open_missing_replacement_gallery(
            self.window.sqlite_catalog, {}, self.root,
        )
        self.root.update()
        gallery = next(
            child for child in self.root.winfo_children()
            if isinstance(child, app.tk.Toplevel)
            and child.title() == "Missing replacement gallery"
        )
        self.assertIn(
            "missing-replacement-target",
            self.window._gallery_entries["coverage"],
        )
        self.assertEqual(
            self.window._thumbnail_generations["coverage"], 1,
        )
        gallery.destroy()
        self.window._cancel_thumbnail_requests("coverage")


if __name__ == "__main__":
    unittest.main()

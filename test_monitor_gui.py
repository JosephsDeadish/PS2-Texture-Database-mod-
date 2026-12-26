import gc
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from pcsx2_monitor import MonitorEvent, MonitoredDirectory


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
        self.addCleanup(self._cleanup_gui)

    def _cleanup_gui(self):
        self.window._cleanup_working_database()
        self.root.destroy()
        del self.window
        del self.root
        gc.collect()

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

    def test_monitor_history_filters_and_reviews_the_selected_pending_file(self):
        directory = Path(self.temporary.name) / "review"
        directory.mkdir()
        first_path = directory / "first.png"
        second_path = directory / "second.png"
        first_path.write_bytes(b"first")
        second_path.write_bytes(b"second")
        self.window._monitor_pending_reviews.extend((str(first_path), str(second_path)))
        for path in (first_path, second_path):
            self.window._monitor_activity.append((
                MonitorEvent(
                    kind="created", root=str(directory), path=str(path),
                    detected_at=time.time(),
                ),
                "Recognition complete",
            ))
        self.window.open_monitoring_workspace()
        state = self.window._monitor_workspace
        self.window._poll_monitor_workspace()
        state["event_query"].set("second.png")
        self.window._poll_monitor_workspace()
        visible = list(state["selected_events"].values())
        self.assertEqual([event.path for event in visible], [str(second_path)])
        state["event_query"].set("")
        state["event_status"].set("Review queued")
        self.window._poll_monitor_workspace()
        table = state["events"]
        selected_id = next(
            key for key, event in state["selected_events"].items()
            if event.path == str(second_path)
        )
        table.selection_set(selected_id)
        widgets = [state["dialog"]]
        review_button = None
        while widgets:
            widget = widgets.pop()
            if (
                isinstance(widget, app.ttk.Button)
                and widget.cget("text") == "Review selected file"
            ):
                review_button = widget
                break
            widgets.extend(widget.winfo_children())
        self.assertIsNotNone(review_button)
        with patch.object(self.window, "_show_scan_review_dialog") as show_review:
            review_button.invoke()
        show_review.assert_called_once_with(str(second_path))
        self.assertEqual(list(self.window._monitor_pending_reviews), [str(first_path)])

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
        outcomes = [outcome for _event, outcome in self.window._monitor_activity]
        self.assertNotIn("Pending recognition", outcomes)
        self.assertTrue(any("Batch review created" in outcome for outcome in outcomes))

    def test_selected_activity_preview_and_catalog_entity_navigation(self):
        image = Path(self.temporary.name) / "target.png"
        image.write_bytes(self.png_bytes())
        catalog = self.window.sqlite_catalog
        catalog.import_records([{
            "id": "monitor-target", "game": "Game", "game_serial": "SLUS-12345",
            "revision": "1.00", "path": str(image), "file_name": image.name,
            "pcsx2_identifier": "target", "pcsx2_identifier_explicit": True,
            "source_kind": "replacement", "related": [],
        }])
        record = catalog.get_texture("monitor-target")
        entity_id = catalog.create_entity("Hall", "Room")
        catalog.associate_texture("monitor-target", entity_id, role="Wall")
        event = MonitorEvent(
            kind="created", root=str(image.parent), path=str(image),
            game_id=record["game_id"], game_title="Game", game_serial="SLUS-12345",
            revision="1.00", classification="replacement", detected_at=time.time(),
        )
        self.window._monitor_activity.append((event, "Recognition complete"))
        self.window.open_monitoring_workspace()
        self.window._poll_monitor_workspace()
        state = self.window._monitor_workspace
        state["events"].selection_set("0")
        self.window._update_monitor_details()
        self.assertIn("Directory source: replacement", state["details"].cget("text"))
        self.assertIn("Catalog target: target", state["details"].cget("text"))
        self.assertIn("Entity links: 1", state["details"].cget("text"))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not state["preview"].cget("image"):
            self.root.update()
            time.sleep(0.01)
        self.assertTrue(state["preview"].cget("image"))
        context = state["preview_context"]
        generation = self.window._thumbnail_generations[context]
        second_entity = catalog.create_entity("Kitchen", "Room")
        catalog.associate_texture("monitor-target", second_entity, role="Wall")
        self.window._update_monitor_details()
        self.assertIn("Entity links: 2", state["details"].cget("text"))
        self.assertEqual(self.window._thumbnail_generations[context], generation)
        self.assertTrue(state["preview"].cget("image"))
        with patch.object(catalog, "get_texture", return_value=None):
            state["detail_key"] = None
            self.window._update_monitor_details()
            self.assertIn("No unique catalog record", state["details"].cget("text"))
        state["detail_key"] = None
        self.window._update_monitor_details()
        with patch.object(self.window, "open_texture_by_id") as open_texture:
            self.window._open_monitored_event(state["events"])
        open_texture.assert_called_once_with("monitor-target")
        with patch.object(self.window, "open_encyclopedia") as open_encyclopedia, \
             patch.object(self.window, "_encyclopedia_open_entity") as open_entity:
            self.window._open_monitored_entity()
        open_encyclopedia.assert_called_once()
        open_entity.assert_called_once_with(entity_id)
        self.assertEqual(image.read_bytes(), self.png_bytes())

    def test_selected_activity_details_invalidate_on_catalog_switch(self):
        image = Path(self.temporary.name) / "switch.png"
        image.write_bytes(self.png_bytes())
        catalog = self.window.sqlite_catalog
        catalog.import_records([{
            "id": "target", "game": "Game", "game_serial": "SLUS-11111",
            "path": str(image), "file_name": image.name, "pcsx2_identifier": "target",
            "pcsx2_identifier_explicit": True, "related": [],
        }])
        event = MonitorEvent(
            kind="created", root=str(image.parent), path=str(image),
            game_id=catalog.get_texture("target")["game_id"],
        )
        self.window._monitor_activity.append((event, "Recognition complete"))
        self.window.open_monitoring_workspace()
        self.window._poll_monitor_workspace()
        state = self.window._monitor_workspace
        state["events"].selection_set("0")
        self.window._update_monitor_details()
        self.assertIn("Catalog target: target", state["details"].cget("text"))
        context = state["preview_context"]
        generation = self.window._thumbnail_generations[context]
        with app.SQLiteCatalog(Path(self.temporary.name) / "other.sqlite") as other:
            with patch.object(self.window, "_active_sqlite_catalog", return_value=other):
                self.window._update_monitor_details()
                self.assertIn("No unique catalog record", state["details"].cget("text"))
                self.assertEqual(self.window._thumbnail_generations[context], generation)
        self.window._update_monitor_details()
        self.assertIn("Catalog target: target", state["details"].cget("text"))

    def test_monitor_navigation_rejects_wrong_release_and_ambiguous_targets(self):
        image = Path(self.temporary.name) / "shared.png"
        image.write_bytes(self.png_bytes())
        catalog = self.window.sqlite_catalog
        catalog.import_records([
            {"id": target, "game": "Game", "game_serial": serial,
             "path": str(image), "file_name": image.name, "pcsx2_identifier": target,
             "pcsx2_identifier_explicit": True, "related": []}
            for target, serial in (("first", "SLUS-11111"), ("second", "SLUS-22222"))
        ])
        first = catalog.get_texture("first")
        second = catalog.get_texture("second")
        def event_for(game_id, kind="created"):
            return MonitorEvent(
                kind=kind, root=str(image.parent), path=str(image), game_id=game_id,
                detected_at=time.time(),
            )
        self.assertEqual(self.window._monitor_event_texture(event_for(first["game_id"])), "first")
        self.assertEqual(self.window._monitor_event_texture(event_for(second["game_id"])), "second")
        self.assertIsNone(self.window._monitor_event_texture(event_for("other-release")))
        self.assertIsNone(self.window._monitor_event_texture(event_for("")))
        self.assertIsNone(self.window._monitor_event_texture(MonitorEvent(
            kind="created", root=str(image.parent), path=str(image),
            game_id=first["game_id"], game_serial="SLUS-22222",
        )))
        catalog.import_records([{
            "id": "third", "game": "Game", "game_serial": "SLUS-11111",
            "path": str(image), "file_name": "other.png", "pcsx2_identifier": "third",
            "pcsx2_identifier_explicit": True, "related": [],
        }])
        self.assertIsNone(self.window._monitor_event_texture(event_for(first["game_id"])))
        self.window._monitor_activity.append((event_for(first["game_id"], "removed"),
                                              "File removed; catalog unchanged"))
        self.window.open_monitoring_workspace()
        self.window._poll_monitor_workspace()
        state = self.window._monitor_workspace
        state["events"].selection_set("0")
        self.window._update_monitor_details()
        self.assertIn("No unique catalog record", state["details"].cget("text"))
        self.assertEqual(state["preview"].cget("text"), "Local file unavailable.")
        with patch.object(self.window, "open_texture_by_id") as open_texture:
            self.window._open_monitored_event(state["events"])
        open_texture.assert_not_called()

    def test_batch_statuses_and_removed_events_filter_separately(self):
        events = [
            MonitorEvent(kind="created", root=".", path=f"file-{index}.png")
            for index in range(2)
        ]
        for event in events:
            self.window._monitor_activity.append((event, "Pending recognition"))
        self.window._monitor_outcome_batch = events
        self.window._monitor_batch_previous_reviews = set()
        review = Path(self.temporary.name) / "review.sqlite"
        review.write_bytes(b"review")
        self.window._monitor_pending_reviews.append(str(review))
        self.window._monitor_activity.append((events[-1], "Matched 1; ambiguous 1"))
        removed = MonitorEvent(kind="removed", root=".", path="gone.png")
        self.window._directory_monitor.events.put(removed)
        self.window.open_monitoring_workspace()
        self.window._poll_monitor_workspace()
        state = self.window._monitor_workspace
        outcomes = [outcome for _event, outcome in self.window._monitor_activity]
        self.assertEqual(sum("Batch review created" in outcome for outcome in outcomes), 2)
        self.assertIn("File removed; catalog unchanged", outcomes)
        state["event_status"].set("Review queued")
        self.window._poll_monitor_workspace()
        self.assertEqual({event.path for event in state["selected_events"].values()},
                         {"file-0.png", "file-1.png"})
        state["events"].selection_set(next(iter(state["selected_events"])))
        widgets = [state["dialog"]]
        while widgets:
            widget = widgets.pop()
            if isinstance(widget, app.ttk.Button) and widget.cget("text") == "Review selected file":
                break
            widgets.extend(widget.winfo_children())
        else:
            self.fail("Review selected file button not found")
        with patch.object(self.window, "_show_scan_review_dialog") as show_review:
            widget.invoke()
        show_review.assert_called_once_with(str(review))
        self.window._poll_monitor_workspace()
        self.assertFalse(state["selected_events"])
        state["event_status"].set("Removed")
        self.window._poll_monitor_workspace()
        self.assertEqual([event.path for event in state["selected_events"].values()], ["gone.png"])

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

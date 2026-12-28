import time
import threading
import unittest
import json
import queue
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from unittest.mock import patch

import app
from PIL import Image
from scan_staging import ScanStagingStore


class ScanScopeCompletionTests(unittest.TestCase):
    def test_skip_outcomes_are_explained_and_changed_items_can_be_retried(self):
        message = app._scan_scope_completion_summary({
            "processed": 10, "total": 12, "stored": 3, "skipped": 7,
            "cancelled": True,
            "skip_reasons": {
                "decided": 2, "stale_record": 1, "stale_evidence": 2,
                "missing_record": 1, "future_outcome": 1,
            },
        })
        self.assertIn("Cancelled: 10 of 12 checked; 3 evidence saved; 7 skipped", message)
        self.assertIn("2 already decided, 3 changed, 1 missing, 1 unspecified", message)
        self.assertIn("Refresh and retry changed items", message)

    def test_old_result_without_breakdown_and_empty_result(self):
        result = {
            "processed": 2, "total": 2, "stored": 0, "skipped": 2,
            "cancelled": False,
        }
        message = app._scan_scope_completion_summary(result)
        self.assertIn("2 skipped (2 unspecified)", message)
        self.assertNotIn("retry", message)
        result.update(processed=0, total=0, skipped=0, skip_reasons={})
        message = app._scan_scope_completion_summary(result)
        self.assertIn("0 skipped. Review required.", message)
        self.assertNotIn("retry", message)


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class LiveScanGalleryTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.window = app.TextureDatabaseApp(self.root)
        self.temp = TemporaryDirectory(dir=".")
        self.filename = str(Path(self.temp.name) / "staging.sqlite")
        self.image = Path(self.temp.name) / "texture.png"
        Image.new("RGB", (4, 4), "blue").save(self.image)
        writer = ScanStagingStore(self.filename, create=True)
        self.scan_root = Path(self.temp.name) / "scan"
        self.scan_root.mkdir()
        records = []
        for index in range(65):
            folder = (
                self.scan_root / "Characters" / "Sly"
                if index < 60 else self.scan_root / "Locations" / "Hub"
            )
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"texture-{index:03}.png"
            path.write_bytes(self.image.read_bytes())
            records.append({
                "id": str(index), "game": "First" if index < 60 else "Second",
                "game_serial": "SLUS-11111" if index < 60 else "SLUS-22222",
                "pcsx2_identifier": str(index), "pcsx2_identifier_explicit": True,
                "file_name": f"texture-{index:03}.png", "path": str(path),
                "source_kind": "dump", "width": 4, "height": 4,
            })
        writer.append_batch(records, folder_root=self.scan_root)
        writer.close()
        self.window._scan_staging_filename = self.filename
        self.window._scan_active = True
        self.window._scan_phase = "scanning"
        self.window.open_scan_discoveries()
        self.dialog = self.window._scan_staging_window
        self.wait_for(lambda: bool(self.dialog._scan_discovery_state["gallery_cards"]))

    def tearDown(self):
        self.window._cleanup_scan_staging()
        self.window._stop_thumbnail_workers()
        self.window.sqlite_catalog.close()
        self.window._sqlite_working_directory.cleanup()
        self.root.destroy()
        deadline = time.monotonic() + 3
        while Path(self.filename).exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.temp.cleanup()

    def wait_for(self, predicate, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for GUI state")

    def widgets(self):
        def walk(widget):
            for child in widget.winfo_children():
                yield child
                yield from walk(child)
        return list(walk(self.dialog))

    def button(self, text):
        return next(widget for widget in self.widgets()
                    if isinstance(widget, app.ttk.Button)
                    and text in widget.cget("text"))

    def test_virtualized_gallery_size_selection_and_table(self):
        state = self.dialog._scan_discovery_state
        gallery = self.dialog._scan_gallery_canvas
        self.assertEqual(len(state["rows"]), 50)
        self.assertLess(len(state["gallery_cards"]), 50)
        first_ids = set(state["gallery_cards"])
        first = next(iter(state["gallery_cards"].values()))["button"]
        first.invoke()
        selected = state["selected"]
        self.assertTrue(selected)
        gallery.focus_force()
        gallery.event_generate("<Right>")
        self.root.update()
        self.assertNotEqual(state["selected"], selected)
        selected = state["selected"]
        self.wait_for(lambda: any(card["image"] is not None
                                  for card in state["gallery_cards"].values()))
        gallery.yview_moveto(1)
        self.wait_for(lambda: set(state["gallery_cards"]) != first_ids)
        self.assertLess(len(state["gallery_cards"]), 50)
        self.assertEqual(state["selected"], selected)

        size = next(widget for widget in self.widgets()
                    if isinstance(widget, app.ttk.Combobox)
                    and "320" in widget.cget("values"))
        size.set("320")
        size.event_generate("<<ComboboxSelected>>")
        self.wait_for(lambda: bool(state["gallery_cards"]))
        self.assertEqual(state["selected"], selected)
        table_radio = next(widget for widget in self.widgets()
                           if isinstance(widget, app.ttk.Radiobutton)
                           and widget.cget("text") == "Table")
        table_radio.invoke()
        self.root.update()
        table = next(widget for widget in self.widgets()
                     if isinstance(widget, app.ttk.Treeview))
        self.assertEqual(table.selection(), (selected,))
        self.assertEqual(len(state["gallery_cards"]), 0)
        self.assertEqual(len(table.get_children()), 50)

    def test_release_filter_refresh_timers_and_cover_cleanup(self):
        state = self.dialog._scan_discovery_state
        self.button("Second").invoke()
        self.wait_for(lambda: state["total"] == 5)
        self.assertEqual(len(state["rows"]), 5)
        self.assertEqual(state["total"], 5)
        self.wait_for(lambda: len(state["gallery_cards"]) > 1)
        selected = next(iter(state["gallery_cards"].values()))["button"]
        selected.invoke()
        first_key = next(iter(self.window._scan_staging_cover_keys))
        next(card["button"] for key, card in state["gallery_cards"].items()
             if key != state["selected"]).invoke()
        self.button("Refresh").invoke()
        self.button("Refresh").invoke()
        self.wait_for(lambda: state.get("pending_query") is None)
        self.assertEqual(state["total"], 5)
        self.assertEqual(len(self.window._scan_staging_cover_keys), 1)
        self.assertNotIn(first_key, self.window._cover_card_labels)
        timers = self.dialog.tk.call("after", "info")
        self.assertIn(self.window._scan_staging_refresh_after, timers)
        for _ in range(20):
            self.button("Refresh").invoke()
        self.assertLessEqual(len(self.dialog._owned_after_ids), 5)
        self.button("All staged releases").invoke()
        self.wait_for(lambda: state["total"] == 65)
        self.assertEqual(state["total"], 65)
        self.assertEqual(state["page"], 0)
        self.window._close_scan_discoveries_dialog()
        self.assertFalse(self.window._scan_staging_cover_keys)
        self.assertFalse(self.window._scan_staging_gallery_targets)

    def test_closing_scan_discoveries_releases_state_and_widget_references(self):
        state = self.dialog._scan_discovery_state
        dialog = self.dialog
        self.window._close_scan_discoveries_dialog()
        self.assertEqual(state, {})
        self.assertIsNone(self.window._scan_staging_window)
        for attribute in (
            "_scan_discovery_state", "_scan_image_content_status",
            "_scan_recognition_status", "_owned_after_ids",
        ):
            self.assertFalse(hasattr(dialog, attribute), attribute)

    def test_observed_folder_filter_browses_nested_paths_and_composes_with_release(self):
        state = self.dialog._scan_discovery_state
        choices = state["folder_choices"]
        character_choice = next(
            label for label, path in choices.items()
            if path == "Characters"
        )
        picker = next(
            widget for widget in self.widgets()
            if isinstance(widget, app.ttk.Combobox)
            and widget.cget("textvariable")
            and widget.cget("width") == 38
        )
        picker.set(character_choice)
        picker.event_generate("<<ComboboxSelected>>")
        self.wait_for(lambda: state["total"] == 60)
        self.assertEqual(state["folder_path"], "Characters")
        self.assertEqual(
            {row["observed_folder"] for row in state["rows"].values()},
            {"Characters/Sly"},
        )
        self.button("Second").invoke()
        self.wait_for(lambda: state["total"] == 0)
        self.assertEqual(state["folder_path"], "Characters")
        self.button("All staged releases").invoke()
        self.wait_for(lambda: state["total"] == 60)
        location_choice = next(
            label for label, path in state["folder_choices"].items()
            if path == "Locations/Hub"
        )
        picker.set(location_choice)
        picker.event_generate("<<ComboboxSelected>>")
        self.wait_for(lambda: state["total"] == 5)
        self.assertEqual(state["folder_path"], "Locations/Hub")
        for dark in (False, True):
            self.window.dark_mode.set(dark)
            self.window._apply_theme()
            self.root.update()
            self.assertTrue(picker.winfo_viewable())
            self.assertEqual(state["folder_path"], "Locations/Hub")
            self.assertEqual(
                {row["observed_folder"] for row in state["rows"].values()},
                {"Locations/Hub"},
            )

    def test_evidence_worker_cancels_stale_page(self):
        self.window._close_scan_discoveries_dialog()
        self.window._scan_cache_filename = "catalog-for-mocked-evidence.sqlite"
        started = threading.Event()
        release = threading.Event()
        calls = []

        def evidence(_filename, cards, *, cancel_event, **_kwargs):
            calls.append((threading.current_thread().name, cancel_event, len(cards)))
            if len(calls) == 1:
                started.set()
                release.wait(3)
            return [{"sequence": card["sequence"], "status": "new_target",
                     "reason": "exact", "textures": [], "local_versions": [],
                     "competing_replacements": []} for card in cards]

        self.addCleanup(release.set)
        with patch.object(app, "inspect_catalog_evidence", side_effect=evidence):
            self.window.open_scan_discoveries()
            self.dialog = self.window._scan_staging_window
            self.wait_for(started.is_set)
            self.button("Second").invoke()
            self.wait_for(lambda: self.dialog._scan_discovery_state["total"] == 5)
            self.assertTrue(calls[0][1].is_set())
            release.set()
            state = self.dialog._scan_discovery_state
            self.wait_for(lambda: len(state.get("evidence", {})) == 5)
            self.assertEqual([call[2] for call in calls], [50, 5])
            self.assertTrue(all(call[0] == "scan-catalog-evidence" for call in calls))
            self.assertEqual(set(state["evidence"]), set(state["rows"]))

    def test_exact_documented_target_navigation_rechecks_release_and_identity(self):
        self.window._close_scan_discoveries_dialog()
        database = self.window.sqlite_catalog
        database.import_records([{
            "id": "documented", "game": "Example", "game_serial": "SLUS-12345",
            "file_name": "target.png", "pcsx2_identifier": "target",
            "pcsx2_identifier_explicit": True,
        }])
        target = database.get_texture("documented")
        self.window._scan_cache_filename = database.filename

        def evidence(_filename, cards, **_kwargs):
            return [{
                "sequence": card["sequence"], "status": "known_target",
                "release_id": target["game_id"],
                "textures": [{
                    "texture_id": target["id"],
                    "pcsx2_identifier": target["pcsx2_identifier"],
                    "file_name": target["file_name"],
                }],
            } for card in cards]

        with patch.object(app, "inspect_catalog_evidence", side_effect=evidence), \
             patch.object(self.window, "open_texture_by_id") as open_texture:
            self.window.open_scan_discoveries()
            self.dialog = self.window._scan_staging_window
            state = self.dialog._scan_discovery_state
            self.wait_for(lambda: len(state.get("evidence", {})) == 50)
            next(iter(state["gallery_cards"].values()))["button"].invoke()
            button = self.button("Open documented texture")
            self.wait_for(lambda: not button.instate(("disabled",)))
            button.invoke()
            open_texture.assert_called_once_with("documented")
            database.connection.execute(
                "UPDATE textures SET pcsx2_identifier='changed' WHERE id=?",
                ("documented",),
            )
            button.invoke()
            open_texture.assert_called_once()
            self.assertTrue(button.instate(("disabled",)))

    def test_scoped_recognition_remains_on_page_change_and_cancels_on_scope_change(self):
        self.window._close_scan_discoveries_dialog()
        self.window._scan_cache_filename = "catalog-for-mocked-scope.sqlite"
        started = threading.Event()
        release = threading.Event()
        calls = []

        def recognize(_staging, _catalog, *, folder_path, game_identity,
                      cancel_event, progress_callback):
            calls.append((folder_path, game_identity, cancel_event))
            progress_callback(1, 65)
            started.set()
            release.wait(3)
            return {
                "processed": 1, "total": 65, "stored": 1, "skipped": 0,
                "cancelled": cancel_event.is_set(),
            }

        self.addCleanup(release.set)
        with patch.object(app, "recognize_staged_scope", side_effect=recognize), \
             patch.object(app, "inspect_catalog_evidence", return_value=[]):
            self.window.open_scan_discoveries()
            self.dialog = self.window._scan_staging_window
            state = self.dialog._scan_discovery_state
            self.wait_for(lambda: len(state["rows"]) == 50)
            self.button("Recognize selected scope").invoke()
            self.wait_for(started.is_set)
            self.assertEqual(calls[0][:2], (None, None))
            self.button("Next →").invoke()
            self.wait_for(lambda: state["page"] == 1)
            self.assertFalse(calls[0][2].is_set())
            self.button("Second").invoke()
            self.wait_for(lambda: calls[0][2].is_set())
            release.set()
            self.wait_for(lambda: "Cancelled:" in self.dialog._scan_scope_recognition_status.get())
            self.assertTrue(self.dialog._scan_scope_recognition_button.instate(("!disabled",)))

    def test_scoped_evidence_reappears_after_page_navigation(self):
        self.window._close_scan_discoveries_dialog()
        self.window._scan_cache_filename = "catalog-for-mocked-scope.sqlite"

        def recognize(staging, _catalog, *, progress_callback, **_kwargs):
            records = ScanStagingStore.read_records_keyset(staging, limit=100)
            writer = ScanStagingStore(staging, create=True)
            try:
                writer.save_suggestions([{
                    "sequence": row["sequence"],
                    "record_signature": row["record_signature"],
                    "expected_evidence_signature": None,
                    "suggestion": {
                        "sequence": row["sequence"], "status": "new_target",
                        "image_content_status": "candidates",
                        "image_content_suggestions": [{
                            "category_id": "builtin:characters", "confidence": 0.6,
                            "evidence": ["Folder and visual context."],
                        }],
                    },
                } for row in records])
            finally:
                writer.close()
            progress_callback(len(records), len(records))
            return {"processed": len(records), "total": len(records),
                    "stored": len(records), "skipped": 0, "cancelled": False}

        with patch.object(app, "recognize_staged_scope", side_effect=recognize), \
             patch.object(app, "inspect_catalog_evidence", return_value=[]):
            self.window.open_scan_discoveries()
            self.dialog = self.window._scan_staging_window
            state = self.dialog._scan_discovery_state
            self.wait_for(lambda: len(state["rows"]) == 50)
            self.button("Recognize selected scope").invoke()
            self.wait_for(lambda: "Completed:" in self.dialog._scan_scope_recognition_status.get())
            self.wait_for(lambda: len(state["saved_recognition"]) == 50)
            next(iter(state["gallery_cards"].values()))["button"].invoke()
            self.assertIn("builtin:characters", self.dialog._scan_image_content_details.get("1.0", "end"))
            for dark in (False, True):
                self.window.dark_mode.set(dark)
                self.window._apply_theme()
                self.root.update()
                self.assertTrue(self.dialog._scan_scope_recognition_button.winfo_viewable())
                self.assertIn(
                    "builtin:characters",
                    self.dialog._scan_image_content_details.get("1.0", "end"),
                )
            self.button("Next →").invoke()
            self.wait_for(lambda: state["page"] == 1 and len(state["saved_recognition"]) == 15
                          and bool(state["gallery_cards"]))
            next(iter(state["gallery_cards"].values()))["button"].invoke()
            self.assertIn("builtin:characters", self.dialog._scan_image_content_details.get("1.0", "end"))
            self.button("← Previous").invoke()
            self.wait_for(lambda: state["page"] == 0 and len(state["saved_recognition"]) == 50
                          and bool(state["gallery_cards"]))
            next(iter(state["gallery_cards"].values()))["button"].invoke()
            self.assertIn("builtin:characters", self.dialog._scan_image_content_details.get("1.0", "end"))

    def test_scoped_completion_displays_breakdown_and_older_results(self):
        self.window._close_scan_discoveries_dialog()
        self.window._scan_cache_filename = "catalog-for-mocked-scope.sqlite"
        results = iter((
            {
                "processed": 5, "total": 5, "stored": 1, "skipped": 4,
                "cancelled": False,
                "skip_reasons": {
                    "decided": 1, "stale_record": 1, "stale_evidence": 1,
                    "missing_record": 1,
                },
            },
            {
                "processed": 3, "total": 3, "stored": 1, "skipped": 2,
                "cancelled": False,
            },
        ))
        with patch.object(app, "recognize_staged_scope", side_effect=lambda *a, **k: next(results)), \
             patch.object(app, "inspect_catalog_evidence", return_value=[]):
            self.window.open_scan_discoveries()
            self.dialog = self.window._scan_staging_window
            self.wait_for(lambda: len(self.dialog._scan_discovery_state["rows"]) == 50)
            button = self.dialog._scan_scope_recognition_button
            button.invoke()
            status = self.dialog._scan_scope_recognition_status
            self.wait_for(lambda: "2 changed" in status.get())
            self.assertIn("1 already decided, 2 changed, 1 missing", status.get())
            self.assertIn("Refresh and retry changed items", status.get())
            self.assertTrue(button.instate(("!disabled",)))
            label = next(
                widget for widget in self.widgets()
                if isinstance(widget, app.ttk.Label)
                and str(widget.cget("textvariable")) == str(status)
            )
            for size in ("900x650", "1280x900"):
                self.dialog.geometry(size)
                for dark in (False, True):
                    with self.subTest(size=size, dark=dark):
                        self.window.dark_mode.set(dark)
                        self.window._apply_theme()
                        self.root.update()
                        self.assertTrue(label.winfo_viewable())
                        self.assertLessEqual(
                            label.winfo_width(), label.master.winfo_width(),
                        )
                        self.assertGreaterEqual(
                            label.winfo_height(), label.winfo_reqheight(),
                        )
            button.invoke()
            self.wait_for(lambda: "2 skipped (2 unspecified)" in status.get())
            self.assertNotIn("retry", status.get())
            self.assertTrue(button.instate(("!disabled",)))

    def test_page_scoped_visual_suggestions_report_progress_and_cancel_when_scope_changes(self):
        self.window._close_scan_discoveries_dialog()
        self.window._scan_cache_filename = "catalog-for-mocked-page-suggestions.sqlite"
        image_started = threading.Event()
        release_image_worker = threading.Event()
        finished_image_worker = threading.Event()
        image_calls = []

        def evidence(_filename, cards, *, include_image_content=False,
                     progress_callback=None, cancel_event, **_kwargs):
            if include_image_content:
                image_calls.append((list(cards), cancel_event))
                if progress_callback:
                    for index in range(1, len(cards) + 1):
                        progress_callback(index, len(cards))
                if len(image_calls) == 2:
                    image_started.set()
                    release_image_worker.wait(3)
                    finished_image_worker.set()
                return [{
                    "sequence": card["sequence"],
                    "image_content_status": "candidates",
                    "image_content_suggestions": [{
                        "category_id": "builtin:character",
                        "confidence": 0.72,
                        "evidence": ["Combined confirmed example and folder evidence."],
                        "status": "suggested",
                    }],
                } for card in cards]
            return [{
                "sequence": card["sequence"],
                "status": "new_target" if card["sequence"] <= 3 else "known_target",
                "reason": "exact",
                "release_id": "exact-release" if card["sequence"] <= 3 else None,
                "textures": [], "local_versions": [],
                "competing_replacements": [],
            } for card in cards]

        self.addCleanup(release_image_worker.set)
        with patch.object(app, "inspect_catalog_evidence", side_effect=evidence):
            self.window.open_scan_discoveries()
            self.dialog = self.window._scan_staging_window
            state = self.dialog._scan_discovery_state
            self.wait_for(lambda: len(state.get("evidence", {})) == 50)
            button = self.dialog._scan_image_content_button
            self.assertEqual(button.cget("text"), "Suggest categories for page (3)")
            before = ScanStagingStore.statistics(self.filename)
            button.invoke()
            self.wait_for(lambda: len(state["image_content_results"]) == 3)
            self.assertEqual([len(cards) for cards, _token in image_calls], [3])
            table = next(
                widget for widget in self.widgets()
                if isinstance(widget, app.ttk.Treeview)
            )
            table.selection_set("1")
            table.event_generate("<<TreeviewSelect>>")
            self.wait_for(lambda: "Combined confirmed example" in
                          self.dialog._scan_image_content_details.get("1.0", "end"))
            self.assertIn("72% confidence", self.dialog._scan_image_content_details.get(
                "1.0", "end",
            ))
            self.assertIn("unconfirmed", self.dialog._scan_image_content_status.get())

            button.invoke()
            self.wait_for(image_started.is_set)
            self.wait_for(lambda: "3 of 3 eligible discoveries checked"
                          in self.dialog._scan_image_content_status.get())
            cancelled = image_calls[1][1]
            self.button("Second").invoke()
            self.assertTrue(cancelled.is_set())
            self.wait_for(lambda: state["total"] == 5
                          and set(state.get("evidence", {})) == {"61", "62", "63", "64", "65"})
            release_image_worker.set()
            self.wait_for(finished_image_worker.is_set)
            self.root.update()
            self.assertFalse(state["image_content_results"])
            self.assertEqual(ScanStagingStore.statistics(self.filename), before)
            self.assertIsNone(self.dialog._scan_image_content_cancel)

    def test_visual_suggestion_batch_can_be_cancelled_explicitly(self):
        self.window._close_scan_discoveries_dialog()
        self.window._scan_cache_filename = "catalog-for-mocked-explicit-cancel.sqlite"
        image_started = threading.Event()
        release_image_worker = threading.Event()
        finished_image_worker = threading.Event()

        def evidence(_filename, cards, *, include_image_content=False,
                     progress_callback=None, cancel_event, **_kwargs):
            if include_image_content:
                if progress_callback:
                    progress_callback(1, len(cards))
                image_started.set()
                release_image_worker.wait(3)
                finished_image_worker.set()
                return [{
                    "sequence": card["sequence"],
                    "image_content_status": "no_candidates",
                    "image_content_suggestions": [],
                } for card in cards]
            return [{
                "sequence": card["sequence"],
                "status": "new_target", "reason": "exact",
                "release_id": "exact-release",
                "textures": [], "local_versions": [],
                "competing_replacements": [],
            } for card in cards]

        self.addCleanup(release_image_worker.set)
        with patch.object(app, "inspect_catalog_evidence", side_effect=evidence):
            self.window.open_scan_discoveries()
            self.dialog = self.window._scan_staging_window
            state = self.dialog._scan_discovery_state
            self.wait_for(lambda: len(state.get("evidence", {})) == 50)
            before = ScanStagingStore.statistics(self.filename)
            button = self.dialog._scan_image_content_button
            button.invoke()
            self.wait_for(image_started.is_set)
            token = self.dialog._scan_image_content_cancel
            self.assertEqual(button.cget("text"), "Cancel category batch (50)")
            button.invoke()
            self.assertTrue(token.is_set())
            self.assertIn(
                "batch cancelled",
                self.dialog._scan_image_content_status.get().casefold(),
            )
            release_image_worker.set()
            self.wait_for(finished_image_worker.is_set)
            self.root.update()
            self.assertFalse(state["image_content_results"])
            self.assertEqual(ScanStagingStore.statistics(self.filename), before)
            self.assertIsNone(self.dialog._scan_image_content_cancel)

    def test_slow_page_query_does_not_block_or_replace_new_filter(self):
        self.window._close_scan_discoveries_dialog()
        original = ScanStagingStore.read_page
        started = threading.Event()
        release = threading.Event()
        calls = []

        def blocked(*args, **kwargs):
            calls.append(threading.current_thread().name)
            if len(calls) == 1:
                started.set()
                release.wait(3)
            return original(*args, **kwargs)

        self.addCleanup(release.set)
        with patch.object(ScanStagingStore, "read_page", side_effect=blocked):
            self.window.open_scan_discoveries()
            self.dialog = self.window._scan_staging_window
            self.wait_for(started.is_set)
            search = next(widget for widget in self.widgets()
                          if isinstance(widget, app.ttk.Entry))
            search.insert(0, "texture-064")
            state = self.dialog._scan_discovery_state
            self.wait_for(lambda: state.get("pending_query", (None, ("",)))[1][0] == "texture-064")
            release.set()
            self.wait_for(lambda: state["total"] == 1)
            self.assertEqual(len(state["rows"]), 1)
            self.assertEqual(next(iter(state["rows"].values()))["record"]["file_name"],
                             "texture-064.png")
            self.assertTrue(all(name == "scan-discovery-query" for name in calls))

    def test_selected_lod_is_cancellable_and_only_shows_review_candidates(self):
        self.window._close_scan_discoveries_dialog()
        self.window._scan_cache_filename = "catalog-for-mocked-lod.sqlite"
        started = threading.Event()
        release = threading.Event()
        calls = []

        def evidence(_filename, cards, *, include_lod=False, cancel_event, **_kwargs):
            if not include_lod:
                return [{"sequence": card["sequence"], "status": "known_target",
                         "reason": "exact", "textures": [], "local_versions": [],
                         "competing_replacements": []} for card in cards]
            sequence = cards[0]["sequence"]
            calls.append((sequence, cancel_event, threading.current_thread().name))
            if len(calls) == 1:
                started.set()
                release.wait(3)
            status = "insufficient_indexed_fingerprints" if len(calls) == 2 else "candidates"
            return [{
                "sequence": sequence, "lod_status": status,
                "lod_candidates": [{
                    "file_name": f"candidate-{sequence}.png",
                    "pcsx2_identifier": "candidate", "width": 64, "height": 64,
                    "confidence": "possible", "review_status": "candidate",
                }] if status == "candidates" else [],
            }]

        def label_contains(text):
            return any(
                text in str(self.root.getvar(widget.cget("textvariable")))
                for widget in self.widgets()
                if isinstance(widget, app.ttk.Label) and widget.cget("textvariable")
            )

        self.addCleanup(release.set)
        with patch.object(app, "inspect_catalog_evidence", side_effect=evidence):
            self.window.open_scan_discoveries()
            self.dialog = self.window._scan_staging_window
            state = self.dialog._scan_discovery_state
            self.wait_for(lambda: len(state["gallery_cards"]) >= 3
                          and len(state.get("evidence", {})) == 50)
            first, second, third = list(state["gallery_cards"].values())[:3]
            first["button"].invoke()
            self.wait_for(started.is_set)
            second["button"].invoke()
            self.assertTrue(calls[0][1].is_set())
            release.set()
            self.wait_for(lambda: label_contains("indexed fingerprints or dimensions are missing"))
            third["button"].invoke()
            self.wait_for(lambda: label_contains("Possible LOD candidates"))
            rendered = "\n".join(widget.get("1.0", "end") for widget in self.widgets()
                                 if isinstance(widget, app.tk.Text))
            self.assertIn(f"candidate-{calls[-1][0]}.png", rendered)
            self.assertNotIn(f"candidate-{calls[0][0]}.png", rendered)
            self.assertIn("candidate; review only", rendered)
            self.assertTrue(all(name == "scan-catalog-lod" for _, _, name in calls))

    def test_cleanup_waits_for_staging_reader_without_blocking_tk(self):
        self.window._close_scan_discoveries_dialog()
        original = ScanStagingStore.read_page
        started = threading.Event()
        release = threading.Event()

        def blocked(*args, **kwargs):
            started.set()
            release.wait(3)
            return original(*args, **kwargs)

        self.addCleanup(release.set)
        with patch.object(ScanStagingStore, "read_page", side_effect=blocked):
            self.window.open_scan_discoveries()
            self.dialog = self.window._scan_staging_window
            self.wait_for(started.is_set)
            self.window._cleanup_scan_staging()
            self.assertTrue(Path(self.filename).exists())
            cleanup_workers = [worker for worker in threading.enumerate()
                               if worker.name == "scan-staging-cleanup"]
            self.assertTrue(cleanup_workers)
            self.assertTrue(all(worker.daemon for worker in cleanup_workers))
            tick = []
            self.root.after(1, lambda: tick.append(True))
            self.wait_for(lambda: bool(tick))
            release.set()
            self.wait_for(lambda: not Path(self.filename).exists())

    def test_review_navigation_requires_committed_target(self):
        self.window.sqlite_catalog.import_records([{
            "id": "committed", "game": "Example", "game_serial": "SLUS-12345",
            "file_name": "target.png", "pcsx2_identifier": "target",
            "pcsx2_identifier_explicit": True,
        }])
        target = self.window.sqlite_catalog.get_texture("committed")
        database = self.window.sqlite_catalog
        location_id = database.create_entity(
            "Harbor", "Location", game_id=target["game_id"],
        )
        database.associate_texture(
            "committed", location_id, confirmation_status="suggested",
        )
        atlas_entity = database.create_entity("Atlas room", "Location")
        database.create_atlas_region(
            "committed", name="Door", reference_width=32, reference_height=32,
            x=0, y=0, width=8, height=8,
            entity_associations=[{"entity_id": atlas_entity, "role": "Unspecified"}],
        )
        database.set_texture_category(
            "committed", "builtin:characters", confirmation_status="confirmed",
        )
        filename = str(Path(self.temp.name) / "review.sqlite")
        connection = app.sqlite3.connect(filename)
        connection.execute(
            "CREATE TABLE review_items(record_number INTEGER, action TEXT, reason TEXT, "
            "texture_id TEXT, file_name TEXT, game_serial TEXT, pcsx2_identifier TEXT, "
            "search_text TEXT, record_json TEXT, evidence_json TEXT)"
        )
        for number, action, texture_id in ((1, "recognized", "committed"),
                                           (2, "ambiguous", "committed")):
            connection.execute(
                "INSERT INTO review_items VALUES(?,?,?,?,?,?,?,?,?,?)",
                (number, action, "", texture_id, "target.png", "", "", "", "{}", "[]"),
            )
        connection.commit()
        connection.close()
        self.window._show_scan_review_dialog(filename)
        review = next(child for child in self.root.winfo_children()
                      if isinstance(child, app.tk.Toplevel)
                      and child.title() == "Scan recognition review")
        self.root.update()
        review.geometry("760x650")
        self.root.update()
        self.assertEqual(review.winfo_width(), 760)
        def walk(widget):
            for child in widget.winfo_children():
                yield child
                yield from walk(child)
        widgets = list(walk(review))
        table = next(widget for widget in widgets if isinstance(widget, app.ttk.Treeview))
        linked_picker = next(
            widget for widget in widgets if isinstance(widget, app.ttk.Combobox)
            and widget.cget("width") == 38
        )
        buttons = {widget.cget("text"): widget for widget in widgets
                   if isinstance(widget, app.ttk.Button)}
        self.assertLessEqual(
            linked_picker.winfo_rootx() + linked_picker.winfo_width(),
            review.winfo_rootx() + review.winfo_width(),
        )
        details = next(widget for widget in widgets if isinstance(widget, app.tk.Text))
        self.window.dark_mode.set(True)
        self.window._apply_theme()
        self.assertEqual(details.cget("background"), "#252e3a")
        self.window.dark_mode.set(False)
        self.window._apply_theme()
        self.assertEqual(details.cget("background"), "#ffffff")
        with patch.object(self.window, "open_texture_by_id") as texture, \
             patch.object(self.window, "open_game_overview") as game, \
             patch.object(self.window, "open_game_encyclopedia") as encyclopedia:
            buttons["Open committed texture"].invoke()
            buttons["Open game overview"].invoke()
            buttons["Open game encyclopedia"].invoke()
            texture.assert_called_once_with("committed")
            game.assert_called_once_with(target["game_id"])
            encyclopedia.assert_called_once_with(target["game_id"])
            table.selection_set("2")
            self.root.update()
            self.assertEqual(str(buttons["Open committed texture"].cget("state")), "disabled")
            buttons["Open committed texture"].invoke()
            texture.assert_called_once()
        with patch.object(
            self.window, "_workspace_navigate",
            side_effect=lambda action, *_args, **_kwargs: action(),
        ), patch.object(self.window, "open_encyclopedia"), patch.object(
            self.window, "_encyclopedia_open_entity",
        ) as entity, patch.object(
            self.window, "_encyclopedia_open_category_card",
        ) as category, patch.object(self.window, "open_lod_review") as lod:
            table.selection_set("1")
            self.root.update()
            values = list(linked_picker.cget("values"))
            location_index = next(i for i, value in enumerate(values) if "Harbor" in value)
            atlas_index = next(i for i, value in enumerate(values) if "Atlas room" in value)
            category_index = next(i for i, value in enumerate(values) if "Texture category" in value)
            self.assertIn("suggested", values[location_index])
            self.assertIn("atlas: Door", values[atlas_index])
            linked_picker.current(location_index)
            buttons["Open link"].invoke()
            entity.assert_called_once_with(location_id, confirm_editor_changes=False)
            linked_picker.current(atlas_index)
            buttons["Open link"].invoke()
            self.assertEqual(entity.call_args.args[0], atlas_entity)
            linked_picker.current(category_index)
            buttons["Open link"].invoke()
            category.assert_called_once_with({
                "release_id": target["game_id"],
                "category_id": "builtin:characters", "entity_name": "Characters",
            })
            buttons["Review LOD…"].invoke()
            lod.assert_called_once_with("committed")
            with patch.object(self.window, "_active_sqlite_catalog", return_value=None):
                buttons["Open link"].invoke()
                buttons["Review LOD…"].invoke()
            category.assert_called_once()
            lod.assert_called_once()
            database.remove_texture_category("committed", "builtin:characters")
            buttons["Open link"].invoke()
            category.assert_called_once()
            table.selection_set("2")
            self.root.update()
            self.assertEqual(str(buttons["Open link"].cget("state")), "disabled")
            self.assertEqual(str(buttons["Review LOD…"].cget("state")), "disabled")
        table.selection_set("1")
        self.root.update()
        values = list(linked_picker.cget("values"))
        linked_picker.current(next(i for i, value in enumerate(values) if "Harbor" in value))
        buttons["Open link"].invoke()
        self.root.update()
        self.assertEqual(self.window._encyclopedia_entity_id, location_id)
        review.destroy()
        self.assertFalse(Path(filename).exists())
        self.assertIsNone(self.window._scan_review_filename)

    def test_review_documentation_links_are_paginated_without_guessing(self):
        database = self.window.sqlite_catalog
        database.import_records([{
            "id": "committed-page", "game": "Example", "game_serial": "SLUS-12345",
            "file_name": "target.png", "pcsx2_identifier": "target",
            "pcsx2_identifier_explicit": True,
        }])
        for index in range(21):
            entity_id = database.create_entity(f"Location {index:02}", "Location")
            database.associate_texture("committed-page", entity_id)
        first, more = self.window._scan_review_documentation_page(database, "committed-page")
        second, last_more = self.window._scan_review_documentation_page(
            database, "committed-page", 20,
        )
        self.assertEqual(len(first), 20)
        self.assertTrue(more)
        self.assertEqual(len(second), 1)
        self.assertFalse(last_more)
        self.assertNotEqual(first[-1]["id"], second[0]["id"])

    def test_saved_recognition_supports_confirm_correct_and_reject(self):
        rows = ScanStagingStore.read_records_keyset(
            self.filename, after_sequence=0, limit=4,
        )
        writer = ScanStagingStore(self.filename, create=True)
        writer.save_suggestions([
            {
                "sequence": row["sequence"],
                "record_signature": row["record_signature"],
                "expected_evidence_signature": None,
                "suggestion": {
                    "status": "known_target",
                    "image_content_suggestions": [{
                        "category_id": "builtin:objects",
                        "confidence": 0.8,
                        "evidence": ["folder label"],
                    }],
                    "semantic_suggestions": [{
                        "entity_name": "Sly",
                        "entity_type": "Character",
                        "role": "Body",
                    }],
                    "folder_suggestions": [{
                        "category_id": "builtin:characters",
                        "confidence": "medium",
                        "entity_name": "Sly",
                        "entity_type": "Character",
                        "role": "Body",
                        "evidence": "Exact folder label: Characters.",
                    }],
                },
            }
            for row in rows
        ])
        writer.close()
        self.button("Refresh").invoke()
        self.wait_for(
            lambda: len(self.dialog._scan_discovery_state["saved_recognition"]) == 4
        )
        table = next(
            widget for widget in self.widgets()
            if isinstance(widget, app.ttk.Treeview)
        )

        def select(sequence):
            table.selection_set(str(sequence))
            table.event_generate("<<TreeviewSelect>>")
            self.root.update()

        with patch.object(app.messagebox, "askyesno", return_value=True):
            select(1)
            self.assertIn(
                "Folder hierarchy",
                self.dialog._scan_image_content_details.get("1.0", "end"),
            )
            self.dialog._scan_recognition_confirm_button.invoke()
            self.wait_for(lambda: self._staged_status(1) == "confirmed")

            select(2)
            with patch.object(
                app.simpledialog, "askstring",
                return_value=json.dumps({
                    "category_ids": ["builtin:objects"],
                    "associations": [],
                    "relationships": [],
                }),
            ):
                self.dialog._scan_recognition_correct_button.invoke()
            self.wait_for(lambda: self._staged_status(2) == "corrected")

            select(3)
            self.dialog._scan_recognition_reject_button.invoke()
            self.wait_for(lambda: self._staged_status(3) == "rejected")

        self.window._scan_staging_scan_id = "b" * 32
        database_filename = self.window.sqlite_catalog.filename
        self.window._finish_scan_controls()
        self.wait_for(
            lambda: self.window._scan_staging_archive_thread is None
        )
        self.wait_for(lambda: not Path(self.filename).exists())
        self.window.sqlite_catalog.close()
        self.window.sqlite_catalog = app.SQLiteCatalog(database_filename)
        archived, total = self.window.sqlite_catalog.scan_recognition_review_page(
            limit=10,
        )
        self.assertEqual(total, 4)
        self.assertEqual(
            {row["sequence"]: row["status"] for row in archived},
            {1: "confirmed", 2: "corrected", 3: "rejected", 4: "suggested"},
        )
        review_rows, review_total = self.window._review_center_page(
            self.window.sqlite_catalog, "scan_recognition", "", 10, 0,
        )
        self.assertEqual(review_total, 4)
        self.assertTrue(all(
            row["review_source"] == "scan_recognition" for row in review_rows
        ))

    def test_actual_folder_scan_decisions_survive_integration_and_reopen(self):
        self.window._cleanup_scan_staging()
        self.wait_for(lambda: not Path(self.filename).exists())
        self.window._scan_active = False
        scan_root = Path(self.temp.name) / "actual-folder-scan"
        texture_folder = scan_root / "Characters" / "Sly" / "Body"
        texture_folder.mkdir(parents=True)
        for index in range(4):
            Image.new(
                "RGBA", (16, 16), (40 + index * 30, 80, 120, 255),
            ).save(texture_folder / f"texture-{index}.png")

        integration_ready = threading.Event()
        integration_request = {}
        start_integration = app.TextureDatabaseApp._start_scan_integration

        def hold_integration(spool, skipped):
            integration_request.update(spool=spool, skipped=skipped)
            integration_ready.set()

        with patch.object(self.window, "_confirm_detail_draft", return_value=True), \
             patch.object(self.window, "_start_scan_integration", side_effect=hold_integration):
            self.window.scan_folder(str(scan_root), game="Game")
            self.wait_for(integration_ready.is_set)

        self.filename = self.window._scan_staging_filename
        self.assertTrue(self.filename)
        self.window.open_scan_discoveries()
        self.dialog = self.window._scan_staging_window
        state = self.dialog._scan_discovery_state
        self.wait_for(lambda: len(state["rows"]) == 4)
        self.button("Recognize selected scope").invoke()
        self.wait_for(lambda: "Completed:" in self.dialog._scan_scope_recognition_status.get())
        self.wait_for(lambda: len(state["saved_recognition"]) == 4)

        table = next(
            widget for widget in self.widgets()
            if isinstance(widget, app.ttk.Treeview)
        )

        def select(sequence):
            table.selection_set(str(sequence))
            table.event_generate("<<TreeviewSelect>>")
            self.root.update()

        with patch.object(app.messagebox, "askyesno", return_value=True):
            select(1)
            self.assertIn(
                "Folder hierarchy",
                self.dialog._scan_image_content_details.get("1.0", "end"),
            )
            self.dialog._scan_recognition_confirm_button.invoke()
            self.wait_for(lambda: self._staged_status(1) == "confirmed")

            select(2)
            with patch.object(
                app.simpledialog, "askstring",
                return_value=json.dumps({
                    "category_ids": ["builtin:characters"],
                    "associations": [],
                    "relationships": [],
                }),
            ):
                self.dialog._scan_recognition_correct_button.invoke()
            self.wait_for(lambda: self._staged_status(2) == "corrected")

            select(3)
            self.dialog._scan_recognition_reject_button.invoke()
            self.wait_for(lambda: self._staged_status(3) == "rejected")

        archive_errors = []
        with patch.object(app.messagebox, "showinfo"), \
             patch.object(
                 app.messagebox, "showerror",
                 side_effect=lambda title, message, **_kwargs:
                     archive_errors.append((title, message)),
             ), \
             patch.object(self.window, "_show_scan_review_dialog"), \
             patch.object(self.window, "_review_folder_classification_suggestions"):
            start_integration(
                self.window, integration_request["spool"], integration_request["skipped"],
            )
            self.wait_for(lambda: not self.window._scan_active, timeout=15)
            self.wait_for(
                lambda: getattr(self.window, "_scan_staging_archive_thread", "pending") is None,
                timeout=15,
            )
        self.wait_for(lambda: not Path(self.filename).exists())
        database_filename = self.window.sqlite_catalog.filename
        self.window.sqlite_catalog.close()
        self.window.sqlite_catalog = app.SQLiteCatalog(database_filename)
        self.assertFalse(archive_errors, archive_errors)
        archived, total = self.window.sqlite_catalog.scan_recognition_review_page(limit=10)
        self.assertEqual(total, 4)
        self.assertEqual(
            {row["sequence"]: row["status"] for row in archived},
            {1: "confirmed", 2: "corrected", 3: "rejected", 4: "suggested"},
        )

    def test_scan_worker_applies_reviewed_source_to_exact_target(self):
        worker_root = Path(self.temp.name) / "worker-source"
        image_directory = worker_root / "replacements"
        image_directory.mkdir(parents=True)
        image_path = image_directory / "000000000000ABCD.png"
        Image.new("RGBA", (8, 8), (20, 40, 60, 255)).save(image_path)
        scanned = app.TextureCatalog.scan_path_entry(
            image_path, worker_root, "SLUS-12345", source_kind="replacement",
        )
        scanned.update(
            id="worker-scan-record", game="Example Game",
            game_serial="SLUS-12345", executable_crc="AB12CD34",
            region="NTSC-U", revision="1.01",
            pcsx2_identifier="000000000000ABCD",
            pcsx2_identifier_explicit=True,
        )
        catalog_path = str(Path(self.temp.name) / "worker-catalog.sqlite")
        with app.SQLiteCatalog(catalog_path) as catalog:
            target = dict(scanned, id="worker-target", path="", source_kind="dump")
            catalog.import_records([target])
            release_id = catalog.get_texture("worker-target")["game_id"]

        staging_path = str(Path(self.temp.name) / "worker-staging.sqlite")
        writer = ScanStagingStore(staging_path, create=True)
        writer.append_batch(
            [scanned], folder_root=worker_root, catalog_filename=catalog_path,
        )
        staged = ScanStagingStore.read_records_keyset(staging_path, limit=1)[0]
        writer.save_suggestions([{
            "sequence": staged["sequence"],
            "record_signature": staged["record_signature"],
            "expected_evidence_signature": None,
            "suggestion": {
                "status": "known_target",
                "release_id": release_id,
                "textures": [{"texture_id": "worker-target"}],
                "source_proposal": {
                    "texture_id": "worker-target",
                    "classification": "replacement",
                    "dump_organization": "unknown",
                    "replacement_location": "active",
                },
            },
        }])
        saved = ScanStagingStore.read_suggestions_keyset(staging_path, limit=1)[0]
        self.assertTrue(writer.decide_suggestion(
            staged["sequence"],
            record_signature=staged["record_signature"],
            evidence_signature=saved["evidence_signature"],
            action="confirm",
        ))
        writer.close()

        results = queue.Queue()
        review_path = str(Path(self.temp.name) / "worker-review.sqlite")
        spool = TemporaryFile(mode="w+t", encoding="utf-8")
        spool.write(json.dumps(staged["record"]) + "\n")
        app.TextureDatabaseApp._scan_integration_worker_run(
            spool=spool, skipped=0, database_filename=catalog_path,
            review_filename=review_path, cancel_event=threading.Event(),
            shutdown_event=threading.Event(), results=results,
            progress_queue=queue.Queue(),
            staging_filename=staging_path,
        )
        result, skipped, error, archived_review_path = results.get_nowait()
        self.assertIsNone(error)
        self.assertEqual(skipped, 0)
        self.assertEqual(result.classifications_confirmed, 1)
        self.assertEqual(archived_review_path, review_path)
        with app.SQLiteCatalog(catalog_path) as catalog:
            version = catalog.file_versions("worker-target")[0]
            self.assertEqual(version["classification"], "replacement")
            self.assertEqual(version["classification_status"], "confirmed")
            self.assertEqual(version["replacement_location"], "active")

    def _staged_status(self, sequence):
        rows = ScanStagingStore.read_suggestions_keyset(
            self.filename, after_sequence=sequence - 1, limit=1,
        )
        return rows[0]["status"] if rows and rows[0]["sequence"] == sequence else None


if __name__ == "__main__":
    unittest.main()

import gc
import hashlib
import io
import json
import queue
import tempfile
import threading
import time
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
from pcsx2_monitor import MonitorEvent, MonitoredDirectory


class MonitoringOutcomeTests(unittest.TestCase):
    def make_window(self, events):
        window = app.TextureDatabaseApp.__new__(app.TextureDatabaseApp)
        window._monitor_activity = deque(
            ((event, "Pending recognition") for event in events), maxlen=500
        )
        window._monitor_import_batch = list(events)
        window._monitor_event_evidence = {}
        window._monitor_review_records = {}
        window._monitor_pending_reviews = deque()
        window._monitor_pending_review = None
        window._monitor_counts = dict.fromkeys(
            ("recognized", "undocumented", "ambiguous", "conflicting"), 0
        )
        window._monitor_workspace = None
        window._active_sqlite_catalog = Mock(return_value=object())
        window.refresh = Mock()
        window.status = Mock()
        return window

    def test_mixed_decisions_keep_file_specific_outcomes_and_evidence(self):
        events = [
            MonitorEvent(kind="created", root=".", path=f"file-{i}.png")
            for i in range(4)
        ]
        window = self.make_window(events)
        candidate = {"texture_id": "target-2", "game_serial": "SLUS-22222"}
        rows = [
            {"record_number": 1, "action": "recognized", "reason": "exact",
             "texture_id": "target-1", "evidence_json": "[]"},
            {"record_number": 2, "action": "ambiguous", "reason": "two releases",
             "texture_id": "", "evidence_json": json.dumps([candidate])},
        ]
        connection = Mock()
        connection.execute.return_value = rows
        connection.__enter__ = Mock(return_value=connection)
        connection.__exit__ = Mock(return_value=False)
        result = SimpleNamespace(
            undo_token=None, total_scanned=4, recognized=1, linked=1, ambiguous=1,
            imported=0, skipped=1, conflicts=0, versions_added=1,
            decisions=[SimpleNamespace(record_number=3, action="skipped",
                                       reason="invalid identifier", texture_id=None)],
        )
        with patch.object(app.sqlite3, "connect", return_value=connection), \
             patch.object(Path, "is_file", return_value=True):
            window._complete_scan_integration(result, 0, "review.sqlite", quiet=True)
        outcomes = dict(window._monitor_activity)
        self.assertIn("Recognized", outcomes[events[0]])
        self.assertIn("Ambiguous", outcomes[events[1]])
        self.assertIn("invalid identifier", outcomes[events[2]])
        self.assertEqual(outcomes[events[3]], "Recognition outcome unavailable")
        self.assertEqual(window._monitor_event_evidence[events[1]]["candidates"], [candidate])
        self.assertIsNone(window._monitor_event_evidence[events[2]]["candidates"])
        self.assertEqual(window._monitor_review_records, {events[1]: ("review.sqlite", 2)})

    def test_real_scan_decisions_map_to_their_own_events(self):
        events = [
            MonitorEvent(kind="created", root=".", path=path)
            for path in ("known.png", "new.png", "invalid.png")
        ]
        window = self.make_window(events)
        with app.SQLiteCatalog(":memory:") as catalog, app.sqlite3.connect(":memory:") as review:
            record = {
                "id": "known", "game": "Game", "game_serial": "SLUS-12345",
                "executable_crc": "AB12CD34", "region": "NTSC-U", "revision": "1.00",
                "path": "", "file_name": "known.png", "pcsx2_identifier": "known",
                "pcsx2_identifier_explicit": True, "related": [],
            }
            catalog.import_records([record])
            review.execute(
                "CREATE TABLE review_items(record_number INTEGER, action TEXT, reason TEXT, "
                "texture_id TEXT, evidence_json TEXT)"
            )

            def save(decision, _record, evidence):
                review.execute(
                    "INSERT INTO review_items VALUES(?,?,?,?,?)",
                    (decision.record_number, decision.action, decision.reason,
                     decision.texture_id, json.dumps(evidence)),
                )

            result = catalog.integrate_scanned_records([
                {**record, "id": "scan"},
                {**record, "id": "new", "file_name": "new.png", "pcsx2_identifier": "new"},
                {**record, "id": "invalid", "game_serial": ""},
            ], review_callback=save)
            window._active_sqlite_catalog.return_value = catalog
            window._sqlite_undo_history = []
            window._sqlite_redo_history = []
            with patch.object(app.sqlite3, "connect", return_value=review), \
                 patch.object(Path, "is_file", return_value=True):
                window._complete_scan_integration(result, 0, "review.sqlite", quiet=True)
            outcomes = dict(window._monitor_activity)
            self.assertIn("Recognized", outcomes[events[0]])
            self.assertIn("undocumented", outcomes[events[1]])
            self.assertIn("Not cataloged", outcomes[events[2]])
            self.assertEqual(window._monitor_review_records, {events[1]: ("review.sqlite", 2)})
            self.assertEqual(window._monitor_event_evidence[events[0]]["candidates"][0]["texture_id"],
                             "known")

    def test_integration_cancellation_and_failure_update_each_event_once(self):
        events = [
            MonitorEvent(kind="created", root=".", path=f"file-{i}.png")
            for i in range(2)
        ]
        for error, expected in (
            (InterruptedError(), "Canceled; database changes rolled back"),
            (ValueError("broken"), "Recognition failed: broken"),
        ):
            with self.subTest(error=error):
                window = self.make_window(events)
                window._scan_phase = "integrating"
                window._scan_integration_progress = queue.Queue()
                window._scan_integration_results = queue.Queue()
                window._scan_integration_results.put((None, 0, error, None))
                window._finish_scan_controls = Mock()
                window._poll_scan_result()
                self.assertEqual(list(window._monitor_activity),
                                 [(event, expected) for event in events])
                self.assertIsNone(window._monitor_import_batch)

    def test_missing_active_catalog_does_not_leave_events_pending(self):
        event = MonitorEvent(kind="created", root=".", path="file.png")
        window = self.make_window([event])
        window._active_sqlite_catalog.return_value = None
        with patch.object(window, "_remove_scan_review_database") as remove:
            window._complete_scan_integration(None, 0, "review.sqlite", quiet=True)
        remove.assert_called_once_with("review.sqlite")
        self.assertIn("outcome unavailable", window._monitor_activity[0][1])
        self.assertIsNone(window._monitor_import_batch)

    def test_unavailable_review_does_not_claim_review_was_queued(self):
        event = MonitorEvent(kind="created", root=".", path="new.png")
        window = self.make_window([event])
        result = SimpleNamespace(
            undo_token=None, total_scanned=1, recognized=0, linked=0, ambiguous=0,
            imported=1, skipped=0, conflicts=0, versions_added=0,
            decisions=[SimpleNamespace(record_number=1, action="imported",
                                       reason="new", texture_id="new-target")],
        )
        with patch.object(Path, "is_file", return_value=False):
            window._complete_scan_integration(result, 0, "missing.sqlite", quiet=True)
        self.assertIn("review details unavailable", window._monitor_activity[0][1])
        self.assertFalse(window._monitor_pending_reviews)
        self.assertFalse(window._monitor_review_records)
        self.assertIsNone(window._monitor_event_evidence[event]["candidates"])
        self.assertEqual(window._monitor_event_evidence[event]["texture_id"], "new-target")

    def test_closing_review_preserves_decisions_and_updates_only_its_events(self):
        events = [
            MonitorEvent(kind="created", root=".", path="same.png", game_serial=serial)
            for serial in ("SLUS-11111", "SLUS-22222", "SLUS-33333")
        ]
        window = self.make_window([])
        window._monitor_activity.extend([
            (events[0], "Ambiguous recognition · review queued"),
            (events[1], "Replacement · Conflicting release identity · review queued"),
            (events[2], "New undocumented target · review queued"),
        ])
        window._monitor_review_records = {
            events[0]: ("first.sqlite", 1),
            events[1]: ("first.sqlite", 2),
            events[2]: ("other.sqlite", 1),
        }
        evidence = {"action": "ambiguous", "reason": "two candidates", "candidates": []}
        window._monitor_event_evidence[events[0]] = evidence
        window._monitor_pending_reviews.extend(("first.sqlite", "other.sqlite"))
        window._monitor_pending_review = "first.sqlite"

        self.assertTrue(window._forget_monitor_review("first.sqlite"))

        self.assertEqual(list(window._monitor_activity), [
            (events[0], "Ambiguous recognition · review closed; decision may need attention"),
            (events[1], "Replacement · Conflicting release identity · "
             "review closed; decision may need attention"),
            (events[2], "New undocumented target · review queued"),
        ])
        self.assertEqual(window._monitor_review_records, {events[2]: ("other.sqlite", 1)})
        self.assertEqual(window._monitor_event_evidence[events[0]], evidence)
        self.assertEqual(list(window._monitor_pending_reviews), ["other.sqlite"])
        self.assertEqual(window._monitor_pending_review, "other.sqlite")

    def test_capture_waits_for_other_scan_and_warns_only_its_own_event(self):
        events = [
            MonitorEvent(kind="created", root=".", path="same.png", game_serial=serial)
            for serial in ("SLUS-11111", "SLUS-22222")
        ]
        window = self.make_window(events)
        window._monitor_import_batch = None
        window._monitor_poll_after = None
        window._monitor_pending_events = deque(maxlen=256)
        window._directory_monitor = SimpleNamespace(
            events=queue.Queue(), running=False, retry=Mock()
        )
        window._monitor_capture_active = True
        window._monitor_capture_batch = events
        window._monitor_capture_cancel = threading.Event()
        window._monitor_capture_activity_key = None
        window._monitor_capture_results = queue.Queue()
        spool = io.StringIO("{}\n")
        window._monitor_capture_results.put((spool, [events[1]], [(events[0], "unreadable")]))
        window._monitor_fingerprint_progress = queue.Queue()
        window._monitor_fingerprint_result = queue.Queue()
        window._monitor_fingerprint_active = False
        window._scan_active = True
        window._schedule_monitor_poll = Mock()
        window._set_scan_activity = Mock()
        window._start_scan_integration = Mock()
        window.root = object()

        with patch.object(app, "_schedule_owned_callback"):
            window._poll_monitor_workspace()
            self.assertFalse(spool.closed)
            window._start_scan_integration.assert_not_called()
            self.assertEqual(len(window._monitor_activity), 2)
            window._scan_active = False
            window._poll_monitor_workspace()

        self.assertEqual(window._monitor_import_batch, [events[1]])
        self.assertEqual(list(window._monitor_activity), [
            (events[0], "Read warning: unreadable"),
            (events[1], "Pending recognition"),
        ])
        window._start_scan_integration.assert_called_once_with(spool, 1, quiet=True)
        spool.close()

    def test_canceled_capture_closes_spool_even_after_shutdown_timeout(self):
        for shutdown in (False, True):
            with self.subTest(shutdown=shutdown):
                event = MonitorEvent(kind="created", root=".", path="file.png")
                window = self.make_window([])
                window._monitor_import_batch = None
                window._monitor_counts.update(created=0, changed=0, missing=0, replacement=0)
                window._monitor_poll_after = None
                window._monitor_pending_events = deque(maxlen=256)
                window._directory_monitor = SimpleNamespace(
                    events=queue.Queue(), running=False, retry=Mock()
                )
                window._directory_monitor.events.put(event)
                window._monitor_capture_active = False
                window._monitor_capture_cancel = threading.Event()
                window._monitor_capture_lock = threading.Lock()
                window._application_shutdown_event = threading.Event()
                window._monitor_capture_results = queue.Queue(maxsize=1)
                window._monitor_fingerprint_progress = queue.Queue()
                window._monitor_fingerprint_result = queue.Queue()
                window._monitor_fingerprint_active = False
                window._scan_active = False
                window._schedule_monitor_poll = Mock()
                window._set_fingerprint_activity = Mock()
                window.root = object()
                started, release = threading.Event(), threading.Event()
                spool = io.StringIO()

                def scan(*_args, **_kwargs):
                    started.set()
                    if not release.wait(5):
                        raise RuntimeError("capture test timed out")
                    return {"game": "Game", "game_serial": ""}

                with patch.object(app.tempfile, "TemporaryFile", return_value=spool), \
                     patch.object(app.TextureCatalog, "scan_path_entry", side_effect=scan):
                    window._poll_monitor_workspace()
                    self.assertTrue(started.wait(5))
                    window._monitor_capture_cancel.set()
                    if shutdown:
                        window._application_shutdown_event.set()
                        window._monitor_capture_thread.join(timeout=0.01)
                        self.assertTrue(window._monitor_capture_thread.is_alive())
                        with window._monitor_capture_lock:
                            self.assertTrue(window._monitor_capture_results.empty())
                    release.set()
                    window._monitor_capture_thread.join(timeout=5)
                    self.assertFalse(window._monitor_capture_thread.is_alive())
                    if shutdown:
                        self.assertTrue(window._monitor_capture_results.empty())
                    else:
                        window._poll_monitor_workspace()
                        self.assertEqual(list(window._monitor_activity),
                                         [(event, "Recognition canceled")])
                    self.assertTrue(spool.closed)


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

    def test_monitor_controls_and_long_paths_remain_accessible_at_compact_width(self):
        self.root.deiconify()
        self.window.open_monitoring_workspace()
        state = self.window._monitor_workspace
        dialog = state["dialog"]
        self.root.update()
        dialog.geometry("900x650")
        self.assertEqual(state["directories"].heading("kind", "text"), "Content type")
        event = MonitorEvent(
            kind="removed",
            root=str(Path(self.temporary.name)),
            path=str(Path(self.temporary.name) / "removed-texture.png"),
            game_title="Monitor usability test",
            game_serial="SLUS-12345",
            detected_at=time.time(),
        )
        self.window._monitor_activity.append((event, "File removed; catalog unchanged"))
        self.window._poll_monitor_workspace()
        row_id = next(
            identifier for identifier, item in state["selected_events"].items()
            if item == event
        )
        state["events"].selection_set(row_id)
        self.window._update_monitor_details()
        self.assertIn("Monitor usability test", state["details"].cget("text"))
        self.assertIn("removed-texture.png", state["details"].cget("text"))
        self.assertTrue(state["preview"].winfo_ismapped())
        self.assertTrue(state["details"].winfo_ismapped())
        detail_actions = next(
            widget for widget in state["dialog"].winfo_children()[2].winfo_children()
            if isinstance(widget, app.ttk.LabelFrame)
            and widget.cget("text") == "Selected activity"
        )
        self.assertTrue(detail_actions.winfo_ismapped())
        for tree_name in ("directories", "events"):
            tree = state[tree_name]
            tree.insert("", "end", values=("Long release " * 20,) * len(tree["columns"]))
        for dark in (False, True):
            self.window.dark_mode.set(dark)
            self.window._apply_theme()
            for _ in range(5):
                self.root.update()
            toolbar = state["controls_toolbar"]
            self.assertLessEqual(dialog.winfo_width(), 900)
            for button in toolbar.winfo_children():
                self.assertTrue(button.winfo_ismapped())
                self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                self.assertLessEqual(
                    button.winfo_rootx() + button.winfo_width(),
                    dialog.winfo_rootx() + dialog.winfo_width(),
                )
                self.assertLessEqual(
                    button.winfo_rooty() + button.winfo_height(),
                    dialog.winfo_rooty() + dialog.winfo_height(),
                )
            for tree_name in ("directories", "events"):
                tree = state[tree_name]
                tree.xview_moveto(0)
                self.root.update()
                self.assertLess(tree.xview()[1], 1.0)
                tree.xview_moveto(1)
                self.root.update()
                self.assertAlmostEqual(tree.xview()[1], 1.0)

    def test_monitor_history_filters_and_reviews_the_selected_pending_file(self):
        directory = Path(self.temporary.name) / "review"
        directory.mkdir()
        first_path = directory / "first.png"
        second_path = directory / "second.png"
        first_path.write_bytes(b"first")
        second_path.write_bytes(b"second")
        self.window._monitor_pending_reviews.extend((str(first_path), str(second_path)))
        for number, path in enumerate((first_path, second_path), 1):
            event = MonitorEvent(
                kind="created", root=str(directory), path=str(path),
                detected_at=time.time(),
            )
            self.window._monitor_activity.append((event, "Ambiguous recognition · review queued"))
            self.window._monitor_review_records[event] = (str(path), number)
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
        show_review.assert_called_once_with(str(second_path), selected_record_number=2)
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
        self.assertTrue(self.window._monitor_event_evidence)
        self.assertFalse(any("Batch result" in outcome for outcome in outcomes))

    def test_cancel_after_capture_queued_discards_spool_without_integration(self):
        event = MonitorEvent(kind="created", root=".", path="captured.png")
        spool = io.StringIO("{}\n")
        self.window._monitor_activity.append((event, "Pending recognition"))
        self.window._monitor_capture_active = True
        self.window._monitor_capture_batch = [event]
        self.window._monitor_capture_activity_key = ("monitor-capture", 1)
        self.window._monitor_capture_results.put((spool, [event], []))
        self.window._monitor_capture_cancel.set()
        with patch.object(self.window, "_start_scan_integration") as integrate:
            self.window._poll_monitor_workspace()
        integrate.assert_not_called()
        self.assertTrue(spool.closed)
        self.assertEqual(list(self.window._monitor_activity), [(event, "Recognition canceled")])
        self.assertFalse(self.window._monitor_capture_active)
        self.assertIsNone(self.window._monitor_capture_activity_key)

    def test_canceled_worker_finishes_before_next_capture_starts(self):
        first = MonitorEvent(kind="created", root=".", path="first.png")
        second = MonitorEvent(kind="created", root=".", path="second.png")
        started = threading.Event()
        release = threading.Event()

        def scan(path, *_args, **_kwargs):
            if path == first.path:
                started.set()
                self.assertTrue(release.wait(5))
            return {"game": "Game", "game_serial": ""}

        self.window._directory_monitor.events.put(first)
        with patch.object(app.TextureCatalog, "scan_path_entry", side_effect=scan), \
             patch.object(self.window, "_start_scan_integration") as integrate:
            self.window._poll_monitor_workspace()
            self.assertTrue(started.wait(5))
            self.window._directory_monitor.events.put(second)
            self.window._monitor_capture_cancel.set()
            release.set()
            self.window._monitor_capture_thread.join(5)
            self.assertFalse(self.window._monitor_capture_thread.is_alive())
            self.assertTrue(self.window._monitor_capture_active)
            self.window._poll_monitor_workspace()
            integrate.assert_not_called()
            self.assertIn((first, "Recognition canceled"), self.window._monitor_activity)
            self.assertIn((second, "Pending recognition"), self.window._monitor_activity)
            self.window._poll_monitor_workspace()
            self.window._monitor_capture_thread.join(5)
            self.assertFalse(self.window._monitor_capture_thread.is_alive())
            self.window._poll_monitor_workspace()
            integrate.assert_called_once()
            integrate.call_args.args[0].close()
            self.assertFalse(self.window._monitor_capture_cancel.is_set())
            self.assertEqual(self.window._monitor_import_batch, [second])
            self.assertIn((first, "Recognition canceled"), self.window._monitor_activity)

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
        self.assertEqual(str(state["overview_button"].cget("state")), "normal")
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
        with patch.object(self.window, "open_game_overview") as open_overview:
            self.window._open_monitored_game_overview()
        open_overview.assert_called_once_with(record["game_id"])
        self.assertEqual(image.read_bytes(), self.png_bytes())

    def test_monitor_lod_navigation_requires_fresh_unique_catalog_identity(self):
        image = Path(self.temporary.name) / "lod-target.png"
        image.write_bytes(self.png_bytes())
        catalog = self.window.sqlite_catalog
        catalog.import_records([{
            "id": "lod-target", "game": "Game", "game_serial": "SLUS-12345",
            "path": str(image), "file_name": image.name, "pcsx2_identifier": "lod-target",
            "pcsx2_identifier_explicit": True, "related": [],
        }])
        record = catalog.get_texture("lod-target")
        event = MonitorEvent(
            kind="created", root=str(image.parent), path=str(image),
            game_id=record["game_id"], game_title="Game", game_serial="SLUS-12345",
            detected_at=time.time(),
        )
        self.window._monitor_activity.append((event, "Recognition complete"))
        self.window.open_monitoring_workspace()
        self.window._poll_monitor_workspace()
        state = self.window._monitor_workspace
        self.assertEqual(state["events"].heading("event", "text"), "Event / result")
        state["events"].selection_set("0")
        self.window._update_monitor_details()
        self.assertEqual(state["texture_id"], "lod-target")
        self.assertEqual(str(state["lod_button"].cget("state")), "normal")

        with patch.object(self.window, "open_lod_review") as open_lod:
            self.window._open_monitored_lod_review()
        open_lod.assert_called_once_with("lod-target")

        catalog.create_entity("Hall", "Room")
        with patch.object(self.window, "open_lod_review") as open_lod:
            self.window._open_monitored_lod_review()
        open_lod.assert_not_called()
        self.assertEqual(state["texture_id"], "lod-target")

        with patch.object(self.window, "open_lod_review") as open_lod:
            self.window._open_monitored_lod_review()
        open_lod.assert_called_once_with("lod-target")

        with app.SQLiteCatalog(Path(self.temporary.name) / "other-catalog.sqlite") as other:
            with patch.object(self.window, "_active_sqlite_catalog", return_value=other), \
                 patch.object(self.window, "open_lod_review") as open_lod:
                self.window._open_monitored_lod_review()
            open_lod.assert_not_called()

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
            other.import_records([{
                "id": "target", "game": "Game", "game_serial": "SLUS-11111",
                "path": str(image), "file_name": image.name, "pcsx2_identifier": "target",
                "pcsx2_identifier_explicit": True, "related": [],
            }])
            with patch.object(self.window, "_active_sqlite_catalog", return_value=other):
                self.window._update_monitor_details()
                self.assertIn("Catalog target: target", state["details"].cget("text"))
                self.assertEqual(self.window._thumbnail_generations[context], generation)
                self.assertIs(state["database"], other)
                with patch.object(self.window, "open_lod_review") as open_lod:
                    self.window._open_monitored_lod_review()
                open_lod.assert_called_once_with("target")
                with patch.object(app, "FileVersionReviewWindow") as review_versions:
                    self.window._open_monitored_versions()
                review_versions.assert_called_once()
                self.assertEqual(
                    review_versions.call_args.args, (self.root, other, "target"),
                )
                self.assertTrue(all(
                    callable(review_versions.call_args.kwargs[name])
                    for name in (
                        "classification_callback",
                        "bulk_classification_callback",
                        "suggestion_decision_callback",
                        "suggestion_decision_async_callback",
                        "bulk_review_async_callback",
                    )
                ))
        self.window._update_monitor_details()
        self.assertIn("Catalog target: target", state["details"].cget("text"))

    def test_monitor_selection_survives_outcome_updates(self):
        event = MonitorEvent(
            kind="created", root=".", path="outcome-change.png", detected_at=time.time(),
        )
        self.window._monitor_activity.append((event, "Pending recognition"))
        self.window.open_monitoring_workspace()
        self.window._poll_monitor_workspace()
        state = self.window._monitor_workspace
        state["events"].selection_set("0")

        self.window._monitor_set_event_outcome(event, "Recognized existing target")
        self.window._poll_monitor_workspace()

        self.assertEqual(state["events"].selection(), ("0",))
        self.assertIs(state["selected_events"]["0"], event)
        self.assertIn("Recognized existing target", state["events"].item("0", "values")[1])

    def test_catalog_switch_requeues_discarded_pending_preview_only(self):
        image = Path(self.temporary.name) / "preview.png"
        image.write_bytes(self.png_bytes())
        event = MonitorEvent(kind="created", root=str(image.parent), path=str(image))
        self.window._monitor_activity.append((event, "Recognition complete"))
        self.window.open_monitoring_workspace()
        self.window._poll_monitor_workspace()
        state = self.window._monitor_workspace
        state["events"].selection_set("0")
        with patch.object(self.window, "_ensure_thumbnail_workers"):
            self.window._update_monitor_details()
            context, generation, texture_id, path, size = self.window._thumbnail_tasks.get_nowait()
            encoded, metadata = app._decode_preview_bytes(image.read_bytes(), size)
            result = (context, generation, texture_id, (path, 1, size), encoded, metadata, "")
            self.window._thumbnail_results.put(result)
            with app.SQLiteCatalog(Path(self.temporary.name) / "other.sqlite") as other:
                with patch.object(self.window, "_active_sqlite_catalog", return_value=other):
                    self.window._poll_thumbnail_results()
                    self.assertFalse(self.window._thumbnail_pending[context])
                    self.window._update_monitor_details()
                    self.assertEqual(self.window._thumbnail_tasks.get_nowait(),
                                     (context, generation, texture_id, path, size))
                    self.window._thumbnail_results.put(result)
                    self.root.after_cancel(self.window._thumbnail_poll_after)
                    self.window._poll_thumbnail_results()
                    self.assertTrue(state["preview"].cget("image"))
        self.window._update_monitor_details()
        self.assertTrue(self.window._thumbnail_tasks.empty())
        self.assertEqual(self.window._thumbnail_generations[context], generation)

    def test_preview_requeues_if_catalog_switches_back_before_details_refresh(self):
        image = Path(self.temporary.name) / "preview.png"
        image.write_bytes(self.png_bytes())
        event = MonitorEvent(kind="created", root=str(image.parent), path=str(image))
        self.window._monitor_activity.append((event, "Recognition complete"))
        self.window.open_monitoring_workspace()
        self.window._poll_monitor_workspace()
        state = self.window._monitor_workspace
        state["events"].selection_set("0")
        with patch.object(self.window, "_ensure_thumbnail_workers"):
            self.window._update_monitor_details()
            task = self.window._thumbnail_tasks.get_nowait()
            context, generation, texture_id, path, size = task
            encoded, metadata = app._decode_preview_bytes(image.read_bytes(), size)
            self.window._thumbnail_results.put(
                (context, generation, texture_id, (path, 1, size), encoded, metadata, "")
            )
            with app.SQLiteCatalog(Path(self.temporary.name) / "other.sqlite") as other:
                with patch.object(self.window, "_active_sqlite_catalog", return_value=other):
                    self.window._poll_thumbnail_results()
            self.window._update_monitor_details()
            self.assertEqual(self.window._thumbnail_tasks.get_nowait(), task)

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
        self.assertEqual(str(state["lod_button"].cget("state")), "disabled")
        with patch.object(self.window, "open_lod_review") as open_lod:
            self.window._open_monitored_lod_review()
        open_lod.assert_not_called()
        with patch.object(self.window, "open_texture_by_id") as open_texture:
            self.window._open_monitored_event(state["events"])
        open_texture.assert_not_called()

    def test_review_and_removed_events_filter_separately(self):
        events = [
            MonitorEvent(kind="created", root=".", path=f"file-{index}.png")
            for index in range(2)
        ]
        self.window._monitor_activity.append((events[0], "Recognized existing replacement target"))
        self.window._monitor_activity.append((events[1], "Ambiguous recognition · review queued"))
        review = Path(self.temporary.name) / "review.sqlite"
        review.write_bytes(b"review")
        self.window._monitor_pending_reviews.append(str(review))
        self.window._monitor_review_records[events[1]] = (str(review), 2)
        removed = MonitorEvent(kind="removed", root=".", path="gone.png")
        self.window._directory_monitor.events.put(removed)
        self.window.open_monitoring_workspace()
        self.window._poll_monitor_workspace()
        state = self.window._monitor_workspace
        outcomes = [outcome for _event, outcome in self.window._monitor_activity]
        self.assertIn("File removed; catalog unchanged", outcomes)
        state["event_status"].set("Review queued")
        self.window._poll_monitor_workspace()
        self.assertEqual({event.path for event in state["selected_events"].values()},
                         {"file-1.png"})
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
        show_review.assert_called_once_with(str(review), selected_record_number=2)
        self.window._poll_monitor_workspace()
        self.assertFalse(state["selected_events"])
        state["event_status"].set("Removed")
        self.window._poll_monitor_workspace()
        self.assertEqual([event.path for event in state["selected_events"].values()], ["gone.png"])

    def test_closed_review_is_not_filtered_as_completed(self):
        event = MonitorEvent(kind="created", root=".", path="uncertain.png")
        self.window._monitor_activity.append((event, "Ambiguous recognition · review queued"))
        self.window._monitor_review_records[event] = ("review.sqlite", 1)
        self.window.open_monitoring_workspace()
        self.window._forget_monitor_review("review.sqlite")
        self.window._poll_monitor_workspace()
        state = self.window._monitor_workspace
        self.assertIn("decision may need attention", next(iter(
            state["selected_event_outcomes"].values()
        )))
        state["event_status"].set("Completed")
        self.window._poll_monitor_workspace()
        self.assertFalse(state["selected_events"])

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

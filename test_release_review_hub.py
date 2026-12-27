import gc
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import app
from app import TextureDatabaseApp
from database import SQLiteCatalog
from scan_staging import ScanStagingStore


def archive_recognition(catalog, sequence, texture_id, action="recognized"):
    record = {"id": f"scan-{sequence}", "file_name": f"{sequence}.png"}
    suggestion = {"status": "known_target"}
    signature = ScanStagingStore.record_signature(sequence, record)
    catalog.archive_scan_recognition_reviews("c" * 32, [{
        "sequence": sequence, "record": record, "suggestion": suggestion,
        "record_signature": signature,
        "evidence_signature": ScanStagingStore.evidence_signature(signature, suggestion),
        "status": "suggested", "texture_id": texture_id, "integration_action": action,
    }])


class ReleaseReviewQueryTests(unittest.TestCase):
    def setUp(self):
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)
        self.window = TextureDatabaseApp.__new__(TextureDatabaseApp)
        self.window._folder_classification_rules = []
        self.catalog.import_records([
            {
                "id": f"{revision}-{index}", "game": "Same release title",
                "game_serial": "SLUS-12345", "revision": revision,
                "executable_crc": crc, "file_name": f"target-{index}.png",
                "pcsx2_identifier": f"target-{index}",
                "pcsx2_identifier_explicit": True, "folder": "Characters",
                "description": f"Characters / target {index}",
            }
            for revision, crc in (("1.00", "11111111"), ("1.01", "22222222"))
            for index in range(3)
        ])
        self.releases = dict(self.catalog.connection.execute(
            "SELECT revision,id FROM games",
        ).fetchall())

    def test_same_serial_revisions_have_exact_counts_and_bounded_rows(self):
        self.assertEqual(len(self.releases), 2)
        for revision, release_id in self.releases.items():
            counts = self.window._review_center_fetch_counts(
                self.catalog, release_id=release_id,
            )
            self.assertEqual(counts["documentation"], 3)
            self.assertEqual(counts["missing_image"], 3)
            self.assertEqual(counts["corrections"], 3)
            for source in ("documentation", "missing_image", "corrections"):
                rows, total = self.window._review_center_page(
                    self.catalog, source, "", 2, 1, release_id=release_id,
                )
                self.assertEqual(total, 3)
                self.assertEqual(len(rows), 2)
                self.assertTrue(all(row["id"].startswith(revision) for row in rows))
                self.assertEqual(len({row["id"] for row in rows}), 2)
            rows, total = self.window._review_center_page(
                self.catalog, "missing_image", "1.01", 2, 0,
                release_id=self.releases["1.00"],
            )
            self.assertEqual((rows, total), ([], 0))

    def test_recognition_queue_only_includes_linked_exact_release(self):
        for sequence, texture_id in enumerate(("1.00-0", "1.01-0", ""), 1):
            archive_recognition(self.catalog, sequence, texture_id)
        rows, total = self.window._review_center_page(
            self.catalog, "scan_recognition", "", 25, 0,
            release_id=self.releases["1.00"],
        )
        self.assertEqual(total, 1)
        self.assertEqual([row["texture_id"] for row in rows], ["1.00-0"])
        global_rows, global_total = self.window._review_center_page(
            self.catalog, "scan_recognition", "", 25, 0,
        )
        self.assertEqual(global_total, 3)
        self.assertEqual({row["texture_id"] for row in global_rows}, {
            "1.00-0", "1.01-0", "",
        })
        all_rows, _ = self.window._review_center_page(
            self.catalog, "all", "", 100, 0, release_id=self.releases["1.00"],
        )
        self.assertEqual(
            [row["texture_id"] for row in all_rows
             if row["review_source"] == "scan_recognition"],
            ["1.00-0"],
        )

    def test_duplicate_and_conflict_counts_match_exact_release_rows(self):
        for revision, release_id in self.releases.items():
            self.catalog.connection.execute(
                """INSERT INTO textures(id,game_id,pcsx2_filename,pcsx2_identifier,
                                        pcsx2_identifier_explicit)
                   VALUES(?,?,'target-0.png','target-0',1)""",
                (f"{revision}-duplicate", release_id),
            )
            for index in range(2):
                self.catalog.connection.execute(
                    """INSERT INTO texture_file_versions(
                           id,texture_id,local_path,local_path_key,file_sha256,
                           decoded_pixel_hash,source_kind,classification,available)
                       VALUES(?,?,?,?,?,?,'replacement','replacement',0)""",
                    (
                        f"{revision}-v{index}", f"{revision}-0",
                        f"missing/{revision}-{index}.png",
                        f"missing/{revision}-{index}.png",
                        str(index + 1) * 64, str(index + 2) * 64,
                    ),
                )
        self.catalog.connection.commit()
        for revision, release_id in self.releases.items():
            counts = self.window._review_center_fetch_counts(
                self.catalog, release_id=release_id,
            )
            for source in ("duplicate_targets", "conflicts"):
                rows, total = self.window._review_center_page(
                    self.catalog, source, "", 1, 0, release_id=release_id,
                )
                self.assertEqual(counts[source], 1, source)
                self.assertEqual(total, counts[source])
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["game_id"], release_id)

    def test_old_worker_cannot_publish_after_scope_change(self):
        window = self.window
        database = Mock(filename="catalog.sqlite")
        window.root = Mock()
        window._review_center_catalog_marker = Mock(return_value=(1, 1))
        window._active_sqlite_catalog = Mock(return_value=database)
        for kind, attribute in (
            ("review_center_counts", "_review_center_count_task"),
            ("review_center_queue", "_review_center_query_task"),
        ):
            with self.subTest(kind=kind):
                window._review_center_release_id = self.releases["1.00"]
                callbacks = []
                finished = Mock()
                with patch.object(
                    app.SQLiteCatalog, "open_reader", return_value=nullcontext(Mock()),
                ), patch(
                    "app._schedule_owned_callback",
                    side_effect=lambda _root, _delay, callback: callbacks.append(callback),
                ):
                    window._review_center_run_reader(
                        kind, database, Mock(return_value={"count": 99}), finished,
                    )
                    getattr(window, attribute)["thread"].join(3)
                    window._review_center_release_id = self.releases["1.01"]
                    callbacks.pop(0)()
                finished.assert_not_called()

    def test_stale_catalog_rows_cannot_open_other_catalog_textures(self):
        window = self.window
        window._review_center_selected_row = Mock(return_value={"id": "1.00-0"})
        window._review_center_database = self.catalog
        window._active_sqlite_catalog = Mock(return_value=object())
        window.open_texture_by_id = Mock()
        window._review_center_open_selected()
        window.open_texture_by_id.assert_not_called()

    def test_folder_decision_cannot_cross_release_scope(self):
        window = self.window
        window._active_sqlite_catalog = Mock(return_value=self.catalog)
        window._review_center_database = self.catalog
        window._review_center_release_id = self.releases["1.00"]
        window._review_center_selected_rows = Mock(return_value=[{
            "review_source": "semantic", "game_id": self.releases["1.01"],
        }])
        with patch("app.messagebox.askyesno") as confirm:
            window._review_center_apply_semantic_decision("confirm")
        confirm.assert_not_called()

    def test_folder_decision_aborts_if_scope_changes_during_confirmation(self):
        window = self.window
        window._active_sqlite_catalog = Mock(return_value=self.catalog)
        window._review_center_database = self.catalog
        window._review_center_release_id = self.releases["1.00"]
        window._review_center_selected_rows = Mock(return_value=[{
            "review_source": "semantic", "game_id": self.releases["1.00"],
        }])
        window.root = Mock()

        def change_scope(*args, **kwargs):
            window._review_center_release_id = self.releases["1.01"]
            return True

        with patch("app.messagebox.askyesno", side_effect=change_scope), \
                patch.object(self.catalog, "accept_semantic_folder_suggestions") as accept:
            window._review_center_apply_semantic_decision("confirm")
        accept.assert_not_called()

    def test_review_actions_pass_exact_scope_to_existing_dialogs(self):
        window = self.window
        release_id = self.releases["1.00"]
        window._review_center_release_id = release_id
        window._review_center_database = self.catalog
        window._active_sqlite_catalog = Mock(return_value=self.catalog)
        window._review_center_selected_row = Mock(return_value={
            "id": "1.00-0", "representative_id": "1.00-0",
            "pcsx2_identifier": "target-0", "review_source": "duplicate_targets",
        })
        window.open_duplicate_target_review = Mock()
        window._open_conflict_review_workspace = Mock()
        window._review_center_open_duplicate_target()
        window._review_center_open_related_conflicts()
        window.open_duplicate_target_review.assert_called_once_with(
            representative_id="1.00-0", query="target-0", release_id=release_id,
        )
        window._open_conflict_review_workspace.assert_called_once_with(
            "target-0", release_id=release_id,
        )


@unittest.skipIf(app.tk is None, "Tkinter unavailable")
class ReleaseReviewNavigationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(dir=".")
        self.addCleanup(self.directory.cleanup)
        self.preferences = patch(
            "app._workspace_preferences_path",
            return_value=Path(self.directory.name) / "workspace.json",
        )
        self.preferences.start()
        self.addCleanup(self.preferences.stop)
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(str(error))
        self.window = TextureDatabaseApp(self.root)
        self.addCleanup(self.cleanup)
        self.catalog = self.window._active_sqlite_catalog()
        self.catalog.import_records([
            {
                "id": f"r{revision}-{index}", "game": "Review Game",
                "game_serial": "SLUS-12345", "revision": revision,
                "executable_crc": crc, "file_name": f"{index}.png",
                "pcsx2_identifier": str(index), "pcsx2_identifier_explicit": True,
            }
            for revision, crc in (("1.00", "11111111"), ("1.01", "22222222"))
            for index in range(3)
        ])
        self.releases = dict(self.catalog.connection.execute(
            "SELECT revision,id FROM games WHERE title='Review Game'",
        ).fetchall())

    def cleanup(self):
        self.window._cleanup_working_database()
        self.root.destroy()
        del self.window
        del self.root
        gc.collect()

    def pump(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Review worker did not finish.")

    def test_populated_review_layout_reflows_across_themes_and_widths(self):
        window = self.window
        window.open_release_review(
            self.releases["1.00"], queue_label="Documentation gaps",
        )
        self.pump(lambda: window._review_center_query_task is None)
        self.assertTrue(window._review_center_table.get_children())
        iid = window._review_center_table.get_children()[0]
        window._review_center_table.selection_set(iid)
        window._review_center_selection_changed()
        self.assertIn("Review Game", window._review_center_detail.get())
        self.assertEqual(str(window._review_center_open_button["state"]), "normal")
        self.assertEqual(str(window._review_center_versions_button["state"]), "normal")
        self.assertEqual(
            window._review_center_count_title_labels["documentation"]["text"],
            "Documentation",
        )
        self.assertEqual(
            window._review_center_count_title_labels["missing_image"]["text"],
            "Missing images",
        )

        self.root.minsize(520, 520)
        for dark in (False, True):
            window.dark_mode.set(dark)
            window._apply_theme()
            for width, height in (
                (520, 700), (700, 700), (860, 700), (1120, 820), (1600, 980),
            ):
                self.root.geometry(f"{width}x{height}")
                self.root.update()
                self.assertEqual(bool(window.dark_mode.get()), dark)
                self.assertFalse(window._review_center_count_content.winfo_viewable())
                self.assertTrue(window._review_center_scope_entry.winfo_viewable())
                self.assertEqual(
                    window._review_center_scope_entry.get(),
                    window._review_center_scope.get(),
                )
                self.assertTrue(window._review_center_search_entry.winfo_viewable())
                self.assertTrue(window._review_center_detail_label.winfo_viewable())
                self.assertIn("Review Game", window._review_center_detail.get())
                table = window._review_center_table
                visible_rows = sum(
                    bool(bounds) and bounds[1] + bounds[3] <= table.winfo_height()
                    for bounds in (table.bbox(item) for item in table.get_children())
                )
                self.assertGreaterEqual(
                    visible_rows, 3 if width >= 860 else 2,
                    f"{width}x{height} should show meaningful queue rows",
                )
                for button in (
                    window._review_center_previous_button,
                    window._review_center_next_button,
                    window._review_center_undo_button,
                    window._review_center_redo_button,
                ):
                    self.assertTrue(button.winfo_viewable(), button.cget("text"))
                    self.assertLessEqual(
                        button.winfo_rootx() + button.winfo_width(),
                        self.root.winfo_rootx() + self.root.winfo_width(),
                    )
                expected_detail_row = (
                    1 if window._review_center_queue_body.winfo_width() < 600 else 0
                )
                self.assertEqual(
                    int(window._review_center_queue_details_outer.grid_info()["row"]),
                    expected_detail_row,
                )
                window._review_center_details_canvas.yview_moveto(1)
                self.root.update()
                self.assertGreater(
                    window._review_center_details_canvas.yview()[0], 0,
                )
                window._review_center_details_canvas.yview_moveto(0)
                window._review_center_counts_toggle.invoke()
                self.root.update()
                self.assertGreater(window._review_center_count_grid.winfo_width(), 0)
                card_columns = {
                    key: int(card.grid_info()["column"])
                    for key, card in window._review_center_count_cards.items()
                }
                count_width = window._review_center_count_grid.winfo_width()
                expected_columns = 3 if count_width >= 600 else 2 if count_width >= 400 else 1
                if width == 520:
                    self.assertLessEqual(expected_columns, 2)
                else:
                    self.assertGreaterEqual(expected_columns, 2)
                self.assertEqual(
                    card_columns["documentation"], 0,
                )
                self.assertEqual(
                    card_columns["unconfirmed"],
                    1 if expected_columns > 1 else 0,
                )
                self.assertEqual(
                    window._review_center_count_title_labels["documentation"]["text"],
                    "Docs" if expected_columns < 3 else "Documentation",
                )
                self.assertEqual(
                    window._review_center_search_controls.winfo_children()[0].winfo_manager(),
                    "grid",
                )
                self.assertTrue(all(
                    button.winfo_viewable()
                    for button in window._review_center_count_queue_buttons.values()
                ))
                for key, card in window._review_center_count_cards.items():
                    for child in (
                        window._review_center_count_title_labels[key],
                        window._review_center_count_value_labels[key],
                        window._review_center_count_queue_buttons[key],
                    ):
                        self.assertTrue(child.winfo_viewable(), key)
                        self.assertLessEqual(
                            child.winfo_rootx() + child.winfo_width(),
                            card.winfo_rootx() + card.winfo_width(),
                            key,
                        )
                window._review_center_counts_toggle.invoke()
                self.root.update()

    def test_selecting_overview_queue_restores_room_for_results(self):
        window = self.window
        window.open_release_review(self.releases["1.00"])
        self.pump(lambda: window._review_center_query_task is None)
        window._review_center_search.set("old search")
        window._review_center_counts_toggle.invoke()
        self.root.update()
        self.assertTrue(window._review_center_count_content.winfo_viewable())
        window._review_center_count_queue_buttons["documentation"].invoke()
        self.pump(lambda: window._review_center_query_task is None)
        self.assertFalse(window._review_center_count_content.winfo_viewable())
        self.assertEqual(window._review_center_filter.get(), "Documentation gaps")
        self.assertEqual(window._review_center_search.get(), "")
        self.assertEqual(window._review_center_release_id, self.releases["1.00"])
        self.assertTrue(window._review_center_table.get_children())

    def test_back_forward_retains_release_filter_page_and_selection(self):
        window = self.window
        first, second = self.releases["1.00"], self.releases["1.01"]
        window.open_release_review(first, queue_label="Missing local images")
        self.pump(lambda: window._review_center_query_task is None)
        window._review_center_search.set("0.png")
        window._review_center_page_size.set("2")
        window._review_center_reset_page()
        self.pump(lambda: window._review_center_query_task is None)
        iid = window._review_center_table.get_children()[0]
        window._review_center_table.selection_set(iid)
        selected = window._review_center_selection_keys()
        window.open_release_review(second, queue_label="Documentation gaps")
        self.pump(lambda: window._review_center_query_task is None)
        window._workspace_back()
        self.pump(lambda: window._review_center_query_task is None)
        self.assertEqual(window._review_center_release_id, first)
        self.assertEqual(window._review_center_filter.get(), "Missing local images")
        self.assertEqual(window._review_center_search.get(), "0.png")
        self.assertEqual(window._review_center_page_size.get(), "2")
        self.assertEqual(window._review_center_selection_keys(), selected)
        self.assertEqual(window._review_center_total, 1)
        window._workspace_forward()
        self.pump(lambda: window._review_center_query_task is None)
        self.assertEqual(window._review_center_release_id, second)
        self.assertEqual(window._review_center_filter.get(), "Documentation gaps")
        self.assertTrue(all(
            row["id"].startswith("r1.01") for row in window._review_center_rows.values()
        ))

    def test_large_catalog_overview_release_switch_and_scoped_conflict_review(self):
        records = []
        for revision, crc in (("1.00", "11111111"), ("1.01", "22222222")):
            records.extend({
                "id": f"large-{revision}-{index:05}",
                "game": "Review Game",
                "game_serial": "SLUS-12345",
                "revision": revision,
                "executable_crc": crc,
                "file_name": f"texture-{index:05}.png",
                "pcsx2_identifier": f"target-{index:05}",
                "pcsx2_identifier_explicit": True,
            } for index in range(5000))
        self.catalog.import_records(records)
        first_release, second_release = self.releases["1.00"], self.releases["1.01"]
        for release_id, revision in (
            (first_release, "1.00"), (second_release, "1.01"),
        ):
            texture_id = f"large-{revision}-00000"
            self.catalog.connection.execute(
                """INSERT INTO textures(
                       id,game_id,pcsx2_filename,pcsx2_identifier,
                       pcsx2_identifier_explicit
                   ) VALUES(?,?,?,?,1)""",
                (
                    f"large-{revision}-duplicate", release_id,
                    "texture-00000.png", "target-00000",
                ),
            )
            for index in range(2):
                self.catalog.connection.execute(
                    """INSERT INTO texture_file_versions(
                           id,texture_id,local_path,local_path_key,file_sha256,
                           decoded_pixel_hash,source_kind,classification,available
                       ) VALUES(?,?,?,?,?,?,'replacement','replacement',0)""",
                    (
                        f"large-{revision}-version-{index}", texture_id,
                        f"missing/{revision}-{index}.png",
                        f"missing/{revision}-{index}.png",
                        str(index + 1) * 64, str(index + 3) * 64,
                    ),
                )
        self.catalog.connection.commit()
        self.assertEqual(len(records), 10000)

        original_open_reader = SQLiteCatalog.open_reader
        first_reader_started = threading.Event()
        release_first_reader = threading.Event()
        self.addCleanup(release_first_reader.set)
        reader_calls = 0
        ui_tick = threading.Event()

        def delayed_first_reader(filename):
            nonlocal reader_calls
            reader_calls += 1
            if reader_calls == 1:
                first_reader_started.set()
                release_first_reader.wait(5)
            return original_open_reader(filename)

        with patch.object(
            app.SQLiteCatalog, "open_reader", side_effect=delayed_first_reader,
        ):
            self.window.open_game_overview(first_release)
            self.assertTrue(first_reader_started.wait(3))
            first_task = self.window._game_overview_count_task
            self.root.after(0, ui_tick.set)
            self.root.update()
            self.assertTrue(ui_tick.is_set(), "the Tk event loop must stay responsive")

            self.window.open_game_overview(second_release)
            self.pump(
                lambda: self.window._game_overview_count_task is None
                and "5,004 known catalog textures" in
                self.window._game_overview_summary.get()
            )
            self.assertTrue(first_task["closed"])
            release_first_reader.set()
            first_task["thread"].join(3)
            self.assertFalse(first_task["thread"].is_alive())
            self.assertIn(
                "5,004 known catalog textures",
                self.window._game_overview_summary.get(),
            )

            self.window.open_release_review(
                second_release, queue_label="File-version conflicts",
            )
            self.window._refresh_review_center_counts()
            self.pump(
                lambda: self.window._review_center_count_task is None
                and self.window._review_center_query_task is None
            )

        self.assertIn(
            "File-version conflicts: 1",
            self.window._review_center_aux_counts.get(),
        )
        self.assertEqual(self.window._review_center_total, 1)
        rows = self.window._review_center_table.get_children()
        self.assertEqual(len(rows), 1)
        row = self.window._review_center_rows[rows[0]]
        self.assertEqual(row["game_id"], second_release)

    def test_scope_changes_invalidate_counts_and_show_scoped_recognition(self):
        window = self.window
        window.open_release_review(self.releases["1.00"])
        window._review_center_count_button.invoke()
        self.pump(lambda: window._review_center_count_task is None)
        self.assertEqual(window._review_center_count_vars["missing_image"].get(), "3")
        state = window._review_center_capture_state()
        state["release_id"] = self.releases["1.01"]
        state["filter"] = "Scanned recognition"
        window._review_center_restore_state(state)
        self.assertTrue(all(
            value.get() == "Not calculated"
            for value in window._review_center_count_vars.values()
        ))
        self.pump(lambda: window._review_center_query_task is None)
        self.assertFalse(window._review_center_table.get_children())

    def test_recognition_history_release_and_catalog_navigation(self):
        for sequence, texture_id in enumerate(("r1.00-0", "r1.01-0", ""), 1):
            archive_recognition(self.catalog, sequence, texture_id)
        window = self.window
        window.open_release_review(
            self.releases["1.00"], queue_label="Scanned recognition",
        )
        self.pump(lambda: window._review_center_query_task is None)
        self.assertEqual(
            [row["texture_id"] for row in window._review_center_rows.values()],
            ["r1.00-0"],
        )
        window._open_review_center()
        self.pump(lambda: window._review_center_query_task is None)
        window._review_center_filter.set("Scanned recognition")
        window._review_center_filter_changed()
        self.pump(lambda: window._review_center_query_task is None)
        self.assertEqual(len(window._review_center_rows), 3)

    def test_folder_review_pages_and_counts_exact_release(self):
        root = Path(self.directory.name).resolve()
        for revision in ("1.00", "1.01"):
            path = root / "characters" / f"{revision}.png"
            self.catalog.connection.execute(
                """INSERT INTO texture_file_versions(
                       id,texture_id,local_path,local_path_key,source_kind,
                       classification,available)
                   VALUES(?,?,?,?, 'dump','original',0)""",
                (f"version-{revision}", f"r{revision}-0", str(path),
                 str(path).replace("\\", "/").casefold()),
            )
        self.catalog.connection.commit()
        window = self.window
        window._review_center_semantic_root.set(str(root))
        window.open_release_review(
            self.releases["1.00"], queue_label="Folder category suggestions",
        )
        self.pump(lambda: window._review_center_query_task is None)
        rows = list(window._review_center_rows.values())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["game_id"], self.releases["1.00"])
        window._refresh_review_center_counts()
        self.pump(lambda: window._review_center_count_task is None)
        self.assertIn("1 matching folder suggestions", window._review_center_queue_status.get())

    def test_cancelled_navigation_leaves_scope_and_filters_and_scan_untouched(self):
        window = self.window
        window._review_center_search.set("retain")
        window._game_overview_release_id = self.releases["1.00"]
        with patch.object(window._workspace_pane, "winfo_ismapped", return_value=True), \
                patch.object(window, "_confirm_detail_draft", return_value=False), \
                patch.object(window, "scan_folder") as scan:
            self.assertFalse(window.open_release_review(self.releases["1.00"]))
            window._overview_scan_game()
            scan.assert_not_called()
        self.assertIsNone(window._review_center_release_id)
        self.assertEqual(window._review_center_search.get(), "retain")

    def test_duplicate_dialog_reader_keeps_exact_release(self):
        for revision, release_id in self.releases.items():
            self.catalog.connection.execute(
                """INSERT INTO textures(id,game_id,pcsx2_filename,pcsx2_identifier,
                                        pcsx2_identifier_explicit)
                   VALUES(?,?,'0.png','0',1)""",
                (f"{revision}-duplicate", release_id),
            )
        self.catalog.connection.commit()
        read = SQLiteCatalog.open_reader
        results = []

        def open_reader(filename):
            reader = read(filename)
            query = reader.duplicate_target_page

            def page(**options):
                result = query(**options)
                results.append((options, result))
                return result

            reader.duplicate_target_page = page
            return reader

        first = self.releases["1.00"]
        with patch.object(SQLiteCatalog, "open_reader", side_effect=open_reader):
            self.window.open_duplicate_target_review(release_id=first)
            self.pump(lambda: bool(results))
            options, (rows, total) = results[0]
            self.assertEqual(options["release_id"], first)
            self.assertEqual(total, 1)
            self.assertEqual([row["game_id"] for row in rows], [first])
            dialog = next(
                widget for widget in self.root.winfo_children()
                if isinstance(widget, app.tk.Toplevel)
                and widget.title().startswith("Duplicate replacement-target")
            )
            dialog.destroy()

    def test_conflict_workspace_scope_cannot_be_cleared_by_filter(self):
        first = self.releases["1.00"]
        self.window._open_conflict_review_workspace(release_id=first)
        workspace = next(iter(self.window._conflict_review_workspaces))
        self.assertEqual(workspace.release.get(), first)
        workspace.release.set("")
        self.assertEqual(workspace._filtered_snapshot_arguments()["release"], first)
        workspace.close()

    def test_compact_counts_fit_small_window(self):
        window = self.window
        self.root.geometry("900x650")
        self.root.deiconify()
        for release_id in (None, self.releases["1.00"]):
            window._open_review_center(release_id=release_id)
            for dark in (False, True):
                window.dark_mode.set(dark)
                window._apply_theme()
                self.root.update()
                scope_buttons = [
                    child for child in window._review_center_scope_bar.winfo_children()
                    if isinstance(child, app.ttk.Button)
                ]
                self.assertEqual(
                    {button.cget("text") for button in scope_buttons},
                    {"Entire catalog", "Release overview"},
                )
                if not window._review_center_count_content.winfo_manager():
                    window._review_center_counts_toggle.invoke()
                    self.root.update()
                for button in (
                    *scope_buttons, window._review_center_count_button,
                    *window._review_center_count_queue_buttons.values(),
                ):
                    self.assertTrue(button.winfo_viewable(), button.cget("text"))
                    self.assertLessEqual(
                        button.winfo_rootx() + button.winfo_width(),
                        self.root.winfo_rootx() + self.root.winfo_width(),
                        button.cget("text"),
                    )
                window._review_center_counts_toggle.invoke()
                self.root.update()
                self.assertTrue(window._review_center_table.winfo_viewable())
                self.assertTrue(window._review_center_details_canvas.winfo_viewable())

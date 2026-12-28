import gc
import os
import time
import tkinter.font
import unittest
from unittest.mock import patch

import app
from app import TextureDatabaseApp


class GameLibraryUXTests(unittest.TestCase):
    def setUp(self):
        self.preferences_read = patch("app._read_workspace_preferences", return_value={})
        self.preferences_write = patch("app._write_workspace_preferences")
        self.preferences_read.start()
        self.preferences_write.start()
        self.addCleanup(self.preferences_write.stop)
        self.addCleanup(self.preferences_read.stop)
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        self.addCleanup(self._cleanup_gui)
        self.window = TextureDatabaseApp(self.root)
        self.window.sqlite_catalog.import_records([{
            "id": "library-ux-texture",
            "game": "Navigation Test Game",
            "game_serial": "SLUS-12345",
            "path": "texture.png",
            "file_name": "texture.png",
            "description": "documented texture",
            "tags": [],
            "related": [],
        }])
        self.window._game_library_table_mode = True
        self.window._workspace_navigate(self.window.open_game_library, "Game library")
        self._pump_until(
            lambda: len(self.window._game_library_table.get_children()) == 1,
        )

    def _cleanup_gui(self):
        if hasattr(self, "window"):
            self.window._cleanup_working_database()
        if hasattr(self, "root"):
            self.root.destroy()
        gc.collect()

    def _pump_until(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(0.005)
        self.fail("Timed out waiting for the game library UI.")

    def test_entity_page_header_tracks_navigation_save_and_view_choice(self):
        catalog = self.window.sqlite_catalog
        first = catalog.create_entity(
            "The Mill", "Building", description="A landmark beside the river.",
            game_identity=("serial", "SLUS-12345"),
        )
        second = catalog.create_entity("Mill room", "Room")
        catalog.add_entity_relationship(second, first, "part of")
        catalog.associate_texture("library-ux-texture", second, role="Wall")
        self.window._gallery_entity_view = False
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(first)
        self.root.update()
        self.assertFalse(self.window._gallery_entity_view)
        self.assertIn("The Mill", self.window._encyclopedia_summary.get())
        self.assertEqual(
            self.window._encyclopedia_header_description.get(),
            "A landmark beside the river.",
        )
        self.assertTrue(
            self.window._encyclopedia_header_description_label.winfo_manager(),
        )
        self.assertIn(
            "Documentation status: unverified",
            self.window._encyclopedia_entity_details.get("1.0", "end"),
        )
        self.assertIn(
            "SLUS-12345", self.window._encyclopedia_entity_details.get("1.0", "end"),
        )
        self.assertEqual(self.window._encyclopedia_related_status.get(), "1–1 of 1")
        self.window._encyclopedia_description.set("Edited documentation")
        with patch("app.messagebox.askyesnocancel", return_value=None):
            self.window._encyclopedia_open_entity(second)
        self.assertEqual(self.window._encyclopedia_entity_id, first)
        self.assertEqual(
            self.window._encyclopedia_header_description.get(),
            "A landmark beside the river.",
        )
        self.assertEqual(
            self.window._encyclopedia_selected_game_identity(),
            ("serial", "SLUS-12345"),
        )
        with patch("app.messagebox.showerror") as showerror:
            saved = self.window._encyclopedia_save()
        self.assertTrue(saved, showerror.call_args)
        self.assertEqual(
            [game["disc_serial"] for game in catalog.get_entity(first)["games"]],
            ["SLUS-12345"],
        )
        self.assertEqual(
            self.window._encyclopedia_header_description.get(), "Edited documentation",
        )
        self.window._encyclopedia_open_entity(second)
        self.assertEqual(
            self.window._encyclopedia_header_description.get(), "No description recorded.",
        )
        self.assertFalse(
            self.window._encyclopedia_header_description_label.winfo_manager(),
        )
        self.window._encyclopedia_go_back()
        self.assertEqual(
            self.window._encyclopedia_header_description.get(), "Edited documentation",
        )
        self.assertTrue(
            self.window._encyclopedia_header_description_label.winfo_manager(),
        )
        self.window._encyclopedia_toggle_gallery()
        self.root.update()
        self.assertTrue(self.window._encyclopedia_gallery_canvas.winfo_ismapped())
        self.window.open_encyclopedia()
        self.assertTrue(self.window._gallery_entity_view)

    def test_entity_save_preserves_exact_release_until_game_is_changed(self):
        catalog = self.window.sqlite_catalog
        catalog.import_records([
            {
                "id": "other-revision", "game": "Navigation Test Game",
                "game_serial": "SLUS-12345", "revision": "1.01",
                "path": "other-revision.png", "file_name": "other-revision.png",
                "related": [],
            },
            {
                "id": "other-game", "game": "Different Game",
                "game_serial": "SLES-54321", "path": "other-game.png",
                "file_name": "other-game.png", "related": [],
            },
        ])
        original_game = catalog.get_texture("library-ux-texture")["game_id"]
        other_game = catalog.get_texture("other-game")["game_id"]
        entity = catalog.create_entity(
            "Release-specific", "Character", game_id=original_game,
        )
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(entity)
        self.assertEqual(
            self.window._encyclopedia_selected_game_identity(),
            ("serial", "SLUS-12345"),
        )
        self.window._encyclopedia_description.set("Updated documentation")
        with patch("app.messagebox.showerror") as showerror:
            saved = self.window._encyclopedia_save()
        self.assertTrue(saved, showerror.call_args)
        self.assertEqual(
            [game["id"] for game in catalog.get_entity(entity)["games"]],
            [original_game],
        )
        self.assertEqual(
            catalog.get_entity(entity)["description"], "Updated documentation",
        )
        label = next(
            label for label, identity in self.window._encyclopedia_game_choices
            if identity == ("serial", "SLES-54321")
        )
        self.window._encyclopedia_game.set(label)
        with patch("app.messagebox.showerror") as showerror:
            saved = self.window._encyclopedia_save()
        self.assertTrue(saved, showerror.call_args)
        self.assertEqual(
            [game["id"] for game in catalog.get_entity(entity)["games"]],
            [other_game],
        )
        self.window._encyclopedia_game.set("(No game association)")
        with patch("app.messagebox.showerror") as showerror:
            saved = self.window._encyclopedia_save()
        self.assertTrue(saved, showerror.call_args)
        self.assertEqual(catalog.get_entity(entity)["games"], [])

    def test_entity_page_long_description_keeps_header_compact(self):
        self.root.geometry("900x650")
        description = ("A path through the old mill and its surrounding fields. " * 8).strip()
        entity = self.window.sqlite_catalog.create_entity(
            "The long-documented mill", "Building", description=description,
        )
        self.window.open_encyclopedia()
        self.window._encyclopedia_open_entity(entity)
        self.root.update()
        label = self.window._encyclopedia_header_description_label
        self.assertTrue(label.winfo_ismapped())
        self.assertLess(label.winfo_height(), 30)
        self.assertIn(
            description, self.window._encyclopedia_entity_details.get("1.0", "end"),
        )

    def test_selected_release_opens_from_button_or_enter_with_contextual_route(self):
        table = self.window._game_library_table
        release_id = table.get_children()[0]

        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "disabled",
        )
        table.selection_set(release_id)
        table.focus(release_id)
        self.root.update()
        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "normal",
        )

        table.focus_set()
        table.event_generate("<Return>")
        self._pump_until(
            lambda: self.window._game_overview_release_id == release_id,
        )
        self.assertEqual(
            self.window.workspace_title.get(),
            "Game overview · Navigation Test Game",
        )
        self.assertEqual(
            self.window._workspace_nav_buttons["Games"].cget("style"),
            "NavActive.TButton",
        )

        self.window._workspace_back()
        self._pump_until(lambda: self.window._browsing_game_library)
        self.assertEqual(self.window.workspace_title.get(), "Game library")

    def test_open_selected_button_opens_the_focused_release(self):
        table = self.window._game_library_table
        release_id = table.get_children()[0]
        table.selection_set(release_id)
        table.focus(release_id)
        self.root.update()
        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "normal",
        )

        self.window._toggle_game_library_table()
        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "normal",
        )
        self.window._toggle_game_library_table()
        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "normal",
        )

        table.selection_set(release_id)
        table.focus(release_id)
        self.root.update()

        self.window._game_library_open_selected_button.invoke()

        self.assertEqual(self.window._game_overview_release_id, release_id)
        self.root.update()
        self.assertTrue(self.window._game_overview_frame.winfo_ismapped())

    def test_external_cover_refresh_updates_exact_overview_release_without_navigation(self):
        self.window.sqlite_catalog.import_records([{
            "id": "library-ux-second-release",
            "game": "Navigation Test Game",
            "game_serial": "SLUS-12345",
            "executable_crc": "AB12CD34",
            "revision": "1.01",
            "path": "second-release.png",
            "file_name": "second-release.png",
            "related": [],
        }])
        self.window.open_game_library()
        self._pump_until(lambda: len(self.window._game_library_rows) == 2)
        release_id = next(
            row["id"] for row in self.window._game_library_rows
            if row["revision"] == "1.01"
        )
        with patch.object(self.window, "_queue_game_cover_preview") as queue_preview:
            self.window.open_game_overview(release_id)
            self.root.update()
            self.assertTrue(self.window._browsing_game_library)
            self.assertTrue(self.window._game_overview_frame.winfo_ismapped())

            history = list(self.window._workspace_history)
            current = self.window._workspace_current
            generation = self.window._cover_thumbnail_generation
            self.window._pcsx2_cover_directory = app.Path.cwd()
            self.window._game_library_dir_signature = ("stale",)
            with patch.object(
                self.window, "_render_game_library_cards",
            ) as render_library:
                self.window._check_external_game_covers()
                self.window._refresh_game_library_artwork()

            render_library.assert_not_called()
            self.assertEqual(queue_preview.call_count, 3)
            self.assertEqual(queue_preview.call_args.args[0]["id"], release_id)
            self.assertEqual(
                self.window._cover_thumbnail_generation, generation + 2,
            )
            self.assertEqual(self.window._workspace_history, history)
            self.assertEqual(self.window._workspace_current, current)
            self.assertTrue(self.window._game_overview_frame.winfo_ismapped())
            self.assertFalse(self.window._game_library_frame.winfo_ismapped())

        self.window._workspace_back()
        self._pump_until(
            lambda: (
                self.window._browsing_game_library
                and self.window._game_library_frame.winfo_ismapped()
            ),
        )
        self.assertEqual(self.window.workspace_title.get(), "Game library")

    def test_external_cover_refresh_does_not_reopen_nonmapped_overview(self):
        release_id = self.window._game_library_table.get_children()[0]
        self.window.open_game_overview(release_id)
        self.root.update()
        self.window._workspace_back()
        self._pump_until(
            lambda: (
                self.window._browsing_game_library
                and self.window._game_library_frame.winfo_ismapped()
            ),
        )
        history = list(self.window._workspace_history)
        current = self.window._workspace_current
        self.window._pcsx2_cover_directory = app.Path.cwd()
        self.window._game_library_dir_signature = ("stale",)

        with patch.object(self.window, "open_game_overview") as open_overview:
            self.window._check_external_game_covers()

        open_overview.assert_not_called()
        self.assertEqual(self.window._workspace_history, history)
        self.assertEqual(self.window._workspace_current, current)
        self.assertFalse(self.window._game_overview_frame.winfo_ismapped())
        self.assertTrue(self.window._game_library_frame.winfo_ismapped())
        self.assertEqual(self.window.workspace_title.get(), "Game library")

    def test_gallery_selection_feedback_and_actions_work_across_views_and_themes(self):
        self.window.sqlite_catalog.import_records([
            {
                "id": "library-selection-revision",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "revision": "1.01",
                "path": "revision.png",
                "file_name": "revision.png",
                "related": [],
            },
            {
                "id": "library-selection-other",
                "game": "Other Selection Game",
                "game_serial": "SLES-54321",
                "path": "other.png",
                "file_name": "other.png",
                "related": [],
            },
        ])
        self.window._game_library_table_mode = False
        self.window.open_game_library()
        self._pump_until(lambda: len(self.window._game_library_card_frames) == 3)
        first_id, second_id, third_id = [
            str(game["id"]) for game in self.window._game_library_rows
        ]
        for dark in (False, True):
            with self.subTest(dark=dark):
                self.window.dark_mode.set(dark)
                self.window._apply_theme()
                first = self.window._game_library_card_frames[first_id]
                first.event_generate("<Button-1>", x=8, y=8)
                self.root.update()
                self.assertEqual(self.window._game_library_selected_ids, {first_id})
                self.assertEqual(
                    self.window._game_library_selection_labels[first_id].winfo_manager(),
                    "pack",
                )
                self.assertEqual(
                    str(self.window._game_library_open_selected_button.cget("state")),
                    "normal",
                )
                self.assertEqual(
                    self.window._game_library_open_selected_button.cget("text"),
                    "Open selected (1)",
                )
                self.assertEqual(
                    str(self.window._download_selected_game_covers_button.cget("state")),
                    "normal",
                )

                self.window._game_library_card_frames[second_id].event_generate(
                    "<Button-1>", x=8, y=8, state=0x0004,
                )
                self.root.update()
                self.assertEqual(
                    self.window._game_library_selected_ids, {first_id, second_id},
                )
                self.assertEqual(
                    self.window._game_library_selection_labels[second_id].winfo_manager(),
                    "pack",
                )
                self.window._game_library_card_frames[third_id].event_generate(
                    "<Button-1>", x=8, y=8, state=0x0001,
                )
                self.root.update()
                self.assertEqual(
                    self.window._game_library_selected_ids,
                    {first_id, second_id, third_id},
                )

        with patch.object(self.window, "_start_cover_downloads") as start_downloads:
            self.window._download_selected_game_covers_button.invoke()
            self.assertEqual(
                {game["id"] for game in start_downloads.call_args.args[0]},
                {first_id, second_id, third_id},
            )

        for release_id in (first_id, second_id, third_id):
            self.window._game_library_card_frames[release_id].event_generate(
                "<Button-1>", x=8, y=8, state=0x0004,
            )
            self.root.update()
        self.assertFalse(self.window._game_library_selected_ids)
        self.assertEqual(
            str(self.window._game_library_open_selected_button.cget("state")),
            "disabled",
        )
        self.assertEqual(
            str(self.window._download_selected_game_covers_button.cget("state")),
            "disabled",
        )
        self.window._game_library_card_frames[first_id].event_generate(
            "<Button-1>", x=8, y=8,
        )
        self.root.update()
        self.window._game_library_card_frames[second_id].event_generate(
            "<Button-1>", x=8, y=8, state=0x0004,
        )
        self.root.update()
        self.window._game_library_card_frames[third_id].event_generate(
            "<Button-1>", x=8, y=8, state=0x0001,
        )
        self.root.update()

        self.window._toggle_game_library_table()
        self.assertEqual(
            set(self.window._game_library_table.selection()),
            {first_id, second_id, third_id},
        )
        self.window._game_library_table.focus(second_id)
        self.window._game_library_selection_changed()
        self.window._toggle_game_library_table()
        self.assertEqual(
            self.window._game_library_selected_ids,
            {first_id, second_id, third_id},
        )
        self.assertEqual(self.window._game_library_focus_id, second_id)
        card = self.window._game_library_card_frames[second_id]
        card.focus_force()
        self.root.update()
        card.event_generate("<KeyPress-Return>", when="now")
        self.assertEqual(self.window._game_overview_release_id, second_id)

    def test_overview_description_review_is_release_scoped_and_restores_state(self):
        catalog = self.window.sqlite_catalog
        catalog.import_records([
            {
                "id": "missing-description",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "file_name": "missing.png",
                "description": "  ",
                "related": [],
            },
            {
                "id": "other-revision",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "revision": "2.00",
                "file_name": "other.png",
                "related": [],
            },
            {
                "id": "suggested-description",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "file_name": "suggested.png",
                "description": "Folder / filename",
                "metadata": {"description_origin": "folder_filename_suggestion"},
                "related": [],
            },
        ])
        release_id = catalog.get_texture("missing-description")["game_id"]
        self.window.open_game_overview(release_id)
        self._pump_until(
            lambda: not self.window._game_overview_missing_descriptions.get().startswith(
                "Loading"
            ),
        )
        button = self.window._game_overview_review_descriptions_button
        self.assertIn(
            "Descriptions incl. suggestions: 2",
            self.window._game_overview_missing_descriptions.get(),
        )
        summary_label = self.window._game_overview_review_summary_label
        for width, height in ((900, 650), (1280, 720), (1920, 1080)):
            self.root.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                self.window.dark_mode.set(dark)
                self.window._apply_theme()
                self.root.update()
                with self.subTest(width=width, height=height, dark=dark):
                    self.assertTrue(button.winfo_ismapped())
                    self.assertTrue(summary_label.winfo_ismapped())
                    self.assertGreaterEqual(
                        button.winfo_width(), button.winfo_reqwidth(),
                    )
                    self.assertGreaterEqual(
                        summary_label.winfo_height(),
                        summary_label.winfo_reqheight(),
                    )
                    self.assertLessEqual(
                        button.winfo_rootx() + button.winfo_width(),
                        self.root.winfo_rootx() + self.root.winfo_width(),
                    )
                    self.assertLessEqual(
                        button.winfo_rooty() + button.winfo_height(),
                        self.root.winfo_rooty() + self.root.winfo_height(),
                    )
                    self.assertLessEqual(
                        summary_label.winfo_rooty()
                        + summary_label.winfo_height(),
                        self.root.winfo_rooty() + self.root.winfo_height(),
                    )

        button.invoke()
        self._pump_until(
            lambda: (
                self.window._sqlite_query_task is None
                and set(self.window.table.get_children()) == {
                    "missing-description", "suggested-description",
                }
            ),
        )
        self.assertEqual(
            self.window._sqlite_release_filters[self.window.release_filter.get()],
            release_id,
        )

        self.window.search_var.set("missing")
        self.window.refresh()
        self._pump_until(lambda: self.window._sqlite_query_task is None)
        self.window._set_current_main_selection(("missing-description",))
        self.window._workspace_back()
        self.root.update()
        self.assertTrue(self.window._game_overview_frame.winfo_ismapped())
        self.window._workspace_forward()
        self._pump_until(
            lambda: (
                self.window._sqlite_query_task is None
                and self.window.search_var.get() == "missing"
                and "missing-description" in self.window.table.selection()
            ),
        )
        self.assertEqual(self.window._review_missing_filters, ("description",))
        self.assertEqual(
            self.window._sqlite_release_filters[self.window.release_filter.get()],
            release_id,
        )
        self.assertEqual(set(self.window.table.get_children()), {"missing-description"})

    def test_library_shows_shared_documentation_state_counts_and_filters(self):
        self.window.sqlite_catalog.import_records([
            {
                "id": "suggested-status",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "file_name": "suggested-status.png",
                "description": "Folder / suggested",
                "metadata": {"description_origin": "folder_filename_suggestion"},
                "related": [],
            },
            {
                "id": "partial-status",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "file_name": "partial-status.png",
                "metadata": {"display_name": "A partial entry"},
                "related": [],
            },
            {
                "id": "undocumented-status",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "file_name": "undocumented-status.png",
                "related": [],
            },
        ])
        self.window.run_universal_search(reset=True, game_library=True)
        self._pump_until(
            lambda: len(self.window._game_library_table.get_children()) == 1,
        )
        game = self.window._game_library_rows[0]
        self.assertEqual(
            (
                game["confirmed_count"], game["suggested_count"],
                game["partial_count"], game["undocumented_count"],
            ),
            (1, 1, 1, 1),
        )
        table_row = self.window._game_library_table.item(
            self.window._game_library_table.get_children()[0], "values",
        )
        self.assertEqual(table_row[-1], "C 1 · S 1 · P 1 · U 1")

        self.window.open_game_overview(game["id"])
        self._pump_until(
            lambda: not self.window._game_overview_summary.get().startswith("Loading"),
        )
        overview = self.window._game_overview_summary.get()
        for label in ("Confirmed 1", "Suggested 1", "Partially documented 1",
                      "Undocumented 1"):
            self.assertIn(label, overview)

        self.window._game_documentation_var.set("Suggested")
        self.window._change_game_documentation_filter()
        self._pump_until(
            lambda: len(self.window._game_library_table.get_children()) == 1,
        )
        self.window._game_documentation_var.set("Fully documented")
        self.window._change_game_documentation_filter()
        self._pump_until(
            lambda: (
                self.window._sqlite_query_task is None
                and self.window._sqlite_query_pending is None
            ),
        )
        self.assertEqual(self.window._game_library_table.get_children(), ())

    def test_overview_surfaces_release_entities_and_opens_lod_families_in_context(self):
        catalog = self.window.sqlite_catalog
        catalog.import_records([
            {
                "id": "lod-overview-near",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "file_name": "near.png",
                "related": [],
            },
            {
                "id": "lod-overview-far",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "file_name": "far.png",
                "related": [],
            },
        ])
        release_id = catalog.get_texture("lod-overview-near")["game_id"]
        release = catalog.connection.execute(
            "SELECT disc_serial,title FROM games WHERE id=?", (release_id,),
        ).fetchone()
        identity = ("serial", release["disc_serial"]) if release["disc_serial"] else (
            "name", release["title"],
        )
        catalog.create_entity("Hero", "Character", game_identity=identity)
        catalog.save_lod_family(
            ("lod-overview-near", "lod-overview-far"), "Hero LOD family",
        )
        self.window.open_game_overview(release_id)
        self._pump_until(
            lambda: not self.window._game_overview_summary.get().startswith("Loading"),
        )

        summary = self.window._game_overview_summary.get()
        self.assertIn("Encyclopedia entries: 2", summary)
        self.assertIn("LOD families: 1", summary)
        self.assertIn("Local file versions: 1", summary)
        self.window._game_overview_encyclopedia_menu.invoke(
            self.window._game_overview_lod_menu_index,
        )
        self.assertEqual(self.window.workspace_title.get(), "Games")
        self.assertEqual(self.window._encyclopedia_type_var.get(), "LOD family")
        self.assertEqual(
            self.window._encyclopedia_release_filter_ids[
                self.window._encyclopedia_release_filter.get()
            ],
            release_id,
        )
        self.window._workspace_back()
        self.root.update_idletasks()
        self.assertTrue(self.window._game_overview_frame.winfo_ismapped())
        self.window._workspace_forward()
        self.assertEqual(self.window._encyclopedia_type_var.get(), "LOD family")
        self.assertEqual(
            self.window._encyclopedia_release_filter_ids[
                self.window._encyclopedia_release_filter.get()
            ],
            release_id,
        )

    def test_game_overview_entity_shortcuts_keep_release_and_navigation_context(self):
        catalog = self.window.sqlite_catalog
        catalog.import_records([{
            "id": "entity-shortcuts-other-release",
            "game": "Entity Shortcut Other Game",
            "game_serial": "SLES-54321",
            "file_name": "other.png",
            "related": [],
        }])
        release_id = catalog.get_texture("library-ux-texture")["game_id"]
        release = catalog.connection.execute(
            "SELECT title,disc_serial FROM games WHERE id=?", (release_id,),
        ).fetchone()
        release_identity = ("serial", release["disc_serial"])
        other_release_id = catalog.get_texture(
            "entity-shortcuts-other-release",
        )["game_id"]
        other_release = catalog.connection.execute(
            "SELECT title,disc_serial FROM games WHERE id=?", (other_release_id,),
        ).fetchone()

        entity_ids = {}
        for entity_type in ("Character", "Creature", "Object", "Building", "Location"):
            entity_ids[entity_type] = catalog.create_entity(
                f"Shortcut {entity_type}", entity_type,
                game_identity=release_identity,
            )
        nested_location = catalog.create_entity(
            "Shortcut Nested Location", "Location",
            game_identity=release_identity,
        )
        catalog.add_entity_relationship(
            nested_location, entity_ids["Location"], "located within",
        )
        catalog.create_entity(
            "Other Release Character", "Character",
            game_identity=("serial", other_release["disc_serial"]),
        )

        self.window.open_game_overview(release_id)
        for width, height in ((900, 650), (1280, 900)):
            self.root.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                self.window.dark_mode.set(dark)
                self.window._apply_theme()
                self.root.update()
                button = self.window._game_overview_encyclopedia_button
                self.assertTrue(button.winfo_ismapped())
                self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                self.assertEqual(
                    str(self.window._game_overview_encyclopedia_menu.cget("background")),
                    "#202733" if dark else "#ffffff",
                )
                self.assertLessEqual(
                    button.winfo_rootx() + button.winfo_width(),
                    self.root.winfo_rootx() + width,
                )
                self.assertLessEqual(
                    button.winfo_rooty() + button.winfo_height(),
                    self.root.winfo_rooty() + height,
                )
                for entity_type, menu_index in (
                    self.window._game_overview_entity_menu_indices.items()
                ):
                    with self.subTest(
                        width=width, dark=dark, entity_type=entity_type,
                    ):
                        self.assertEqual(
                            self.window._game_overview_encyclopedia_menu.entrycget(
                                menu_index, "label",
                            ),
                            f"{entity_type}s",
                        )
        for index, (entity_type, menu_index) in enumerate(
            self.window._game_overview_entity_menu_indices.items(),
        ):
            self.window._game_overview_encyclopedia_menu.invoke(menu_index)
            self.assertEqual(self.window._encyclopedia_type_var.get(), entity_type)
            self.assertEqual(
                self.window._encyclopedia_release_filter_ids[
                    self.window._encyclopedia_release_filter.get()
                ],
                release_id,
            )
            self.assertTrue(self.window._encyclopedia_entities)
            self.assertTrue(all(
                row["entity_type"] == entity_type
                for row in self.window._encyclopedia_entities
            ))
            self.assertFalse(any(
                row["name"] == "Other Release Character"
                for row in self.window._encyclopedia_entities
            ))
            if index < len(self.window._game_overview_entity_menu_indices) - 1:
                self.window.open_game_overview(release_id)
        self.assertIn(
            nested_location,
            {row["id"] for row in self.window._encyclopedia_entities},
        )
        self.window._workspace_back()
        self.root.update()
        self.assertTrue(self.window._game_overview_frame.winfo_ismapped())
        self.window._workspace_forward()
        self.assertEqual(self.window._encyclopedia_type_var.get(), "Location")
        self.assertEqual(
            self.window._encyclopedia_release_filter_ids[
                self.window._encyclopedia_release_filter.get()
            ],
            release_id,
        )

    def test_workspace_restore_discards_filter_values_missing_from_current_choices(self):
        filters = (
            (self.window.game_filter, "All games", "removed game"),
            (self.window.release_filter, "All releases", "removed release"),
            (self.window.folder_filter, "All folders", "removed folder"),
            (self.window.dimension_filter, "All dimensions", "removed dimensions"),
        )
        for widget, default, _stale in filters:
            widget["values"] = (default,)

        self.window._restore_workspace_state(
            {
                "game_filter": "removed game",
                "release_filter": "removed release",
                "folder_filter": "removed folder",
                "dimension_filter": "removed dimensions",
            },
            "Review",
        )

        for widget, default, _stale in filters:
            self.assertEqual(widget.get(), default)

    def test_library_actions_remain_visible_and_operable_at_900_by_650(self):
        self.root.geometry("900x650+0+0")
        self.root.update()
        actions = self.window._game_library_table_toggle.master

        for width, height in ((900, 650), (1280, 720), (1920, 1080)):
            self.root.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                self.window.dark_mode.set(dark)
                self.window._apply_theme()
                for expected_mode in (True, False, True):
                    if self.window._game_library_table_mode != expected_mode:
                        self.window._game_library_table_toggle.invoke()
                    self.root.update()
                    self.assertEqual(self.window._game_library_table_mode, expected_mode)
                    if width == 900:
                        self.assertEqual(
                            len({
                                int(button.grid_info()["column"])
                                for button in actions.winfo_children()
                            }),
                            3,
                        )
                    if expected_mode and width == 900:
                        scrollbar = self.window._game_library_table_xscrollbar
                        self.assertTrue(scrollbar.winfo_viewable())
                        self.assertLessEqual(
                            scrollbar.winfo_rooty() + scrollbar.winfo_height(),
                            self.root.winfo_rooty() + self.root.winfo_height(),
                        )
                        self.window._game_library_table.xview_moveto(1)
                        self.root.update()
                        self.assertGreater(
                            self.window._game_library_table.xview()[0], 0,
                        )
                        self.window._game_library_table.xview_moveto(0)
                    if expected_mode and width == 1920:
                        self.assertFalse(
                            self.window._game_library_table_xscrollbar.winfo_viewable(),
                        )
                    for button in actions.winfo_children():
                        with self.subTest(
                            width=width, height=height, dark=dark,
                            button=button.cget("text"), mode=expected_mode,
                        ):
                            self.assertTrue(button.winfo_ismapped())
                            self.assertGreaterEqual(
                                button.winfo_width(), button.winfo_reqwidth(),
                            )
                            self.assertLessEqual(
                                button.winfo_rootx() + button.winfo_width(),
                                self.root.winfo_rootx() + self.root.winfo_width(),
                            )
                            self.assertLessEqual(
                                button.winfo_rooty() + button.winfo_height(),
                                self.root.winfo_rooty() + self.root.winfo_height(),
                            )
                    self.window._game_library_table_toggle.invoke()

    def test_review_summary_opens_matching_global_queues_in_both_themes(self):
        catalog = self.window.sqlite_catalog
        catalog.import_records([{
            "id": "review-summary-extra",
            "game": "Another Release",
            "game_serial": "SLES-54321",
            "path": "extra.png",
            "file_name": "extra.png",
            "related": [],
        }])
        category = catalog.add_category("Review summary category")
        with catalog.transaction() as connection:
            connection.execute(
                """INSERT INTO texture_image_content_suggestions(
                       texture_id,category_id,confidence,evidence_json,status,details_json
                   ) VALUES(?,?,?,'[]','suggested','{}')""",
                ("review-summary-extra", category, 0.75),
            )
        queues = (
            ("documentation", "Documentation gaps"),
            ("unconfirmed", "Unconfirmed classifications"),
            ("corrections", "Catalog corrections"),
            ("image_content", "Image-content suggestions"),
        )
        self.window._workspace_nav_buttons["Review Center"].invoke()
        self.window._review_center_count_button.invoke()
        self._pump_until(
            lambda: self.window._review_center_count_vars["documentation"].get()
            not in ("Not calculated", "Counting…", "—"),
        )
        for key, label in queues:
            source = self.window._review_center_source_key(label)
            _rows, total = self.window._review_center_page(
                catalog, source, "", 50, 0,
            )
            self.assertEqual(self.window._review_center_count_vars[key].get(), f"{total:,}")

        before = catalog.connection.total_changes
        for width, height in ((900, 650), (1280, 720), (1920, 1080)):
            self.root.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                self.window.dark_mode.set(dark)
                self.window._apply_theme()
                self.root.update()
                for key, label in queues:
                    with self.subTest(width=width, dark=dark, queue=key):
                        if not self.window._review_center_count_content.winfo_manager():
                            self.window._review_center_counts_toggle.invoke()
                            self.root.update()
                        self.assertTrue(
                            self.window._review_center_count_content.winfo_viewable(),
                        )
                        button = self.window._review_center_count_queue_buttons[key]
                        self.assertTrue(button.winfo_ismapped())
                        self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                        self.assertLessEqual(
                            button.winfo_rootx() + button.winfo_width(),
                            self.root.winfo_rootx() + width,
                        )
                        self.assertLessEqual(
                            button.winfo_rooty() + button.winfo_height(),
                            self.root.winfo_rooty() + height,
                        )
                        self.window._review_center_filter.set("Scanned recognition")
                        self.window._review_center_search.set("no matching search")
                        self.window._review_center_offset = 50
                        button.invoke()
                        self.root.update_idletasks()
                        self.assertFalse(
                            self.window._review_center_count_content.winfo_viewable(),
                        )
                        self.assertEqual(self.window._review_center_filter.get(), label)
                        self.assertEqual(self.window._review_center_search.get(), "")
                        self.assertEqual(self.window._review_center_offset, 0)
                        source = self.window._review_center_source_key(label)
                        self._pump_until(
                            lambda: (
                                self.window._review_center_query_task is None
                                and all(
                                    row["review_source"] == source
                                    for row in self.window._review_center_rows.values()
                                )
                            ),
                        )
                        self.assertEqual(
                            self.window._review_center_total,
                            int(self.window._review_center_count_vars[key].get().replace(",", "")),
                        )
        self.assertEqual(catalog.connection.total_changes, before)

    def test_narrow_filters_are_visible_and_keep_release_scoping(self):
        self.window.sqlite_catalog.import_records([
            {
                "id": "library-ux-revision",
                "game": "Navigation Test Game",
                "game_serial": "SLUS-12345",
                "revision": "1.01",
                "path": "revision.png",
                "file_name": "revision.png",
                "related": [],
            },
            {
                "id": "library-ux-other",
                "game": "Other Test Game",
                "game_serial": "SLES-54321",
                "path": "other.png",
                "file_name": "other.png",
                "related": [],
            },
        ])
        self.root.geometry("900x650+0+0")
        self.window.open_game_library()
        self.root.update()
        search_filters = self.window._universal_search_filters_frame
        font = tkinter.font.nametofont("TkTextFont", root=self.root)
        for sidebar_width in (176, 300):
            self.window._workspace_sidebar.configure(width=sidebar_width)
            self.root.update()
            for label, picker in (
                ("All results", self.window._universal_result_type_widget),
                ("All games", self.window._universal_game_picker),
                ("All releases", self.window._universal_release_picker),
                ("Documentation", self.window._game_documentation_picker),
            ):
                with self.subTest(picker=label, sidebar_width=sidebar_width):
                    caption = picker.master.winfo_children()[0]
                    if label == "Documentation":
                        caption = next(
                            child for child in picker.master.winfo_children()
                            if isinstance(child, app.ttk.Label)
                            and child.cget("text") == label
                        )
                    self.assertTrue(caption.winfo_ismapped())
                    self.assertGreaterEqual(
                        caption.winfo_width(), caption.winfo_reqwidth(),
                    )
                    self.assertTrue(picker.winfo_ismapped())
                    self.assertGreaterEqual(picker.winfo_width(), font.measure(label) + 30)
                    self.assertLessEqual(
                        picker.winfo_rootx() + picker.winfo_width(),
                        search_filters.winfo_rootx() + search_filters.winfo_width(),
                    )

        game_label = next(
            label for label, identity in self.window._universal_game_filter_ids.items()
            if identity == ("serial", "SLUS-12345")
        )
        self.window._universal_game_picker.set(game_label)
        self.window._universal_game_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertTrue(self.window._browsing_game_library)
        self.assertEqual(len(self.window._game_library_rows), 2)

        release_label = next(
            label for label in self.window._universal_release_filter_ids
            if "1.01" in label
        )
        release_id = self.window._universal_release_filter_ids[release_label]
        self.window._universal_release_picker.set(release_label)
        self.window._universal_release_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertTrue(self.window._browsing_game_library)
        self.assertEqual(
            [row["id"] for row in self.window._game_library_rows], [release_id],
        )
        self.window._universal_release_picker.set("All releases")
        self.window._universal_release_picker.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertTrue(self.window._browsing_game_library)
        self.assertEqual(len(self.window._game_library_rows), 2)

    def test_cover_cards_lead_with_release_identity_and_fit_maximum_artwork(self):
        title = (
            "The Extremely Long Adventure Title with a Subtitle That Wraps "
            "Across Multiple Lines"
        )
        self.window.sqlite_catalog.import_records([{
            "id": "library-ux-long-card",
            "game": title,
            "game_serial": "SLUS-76543",
            "executable_crc": "A1B2C3D4",
            "region": "NTSC-U",
            "revision": "1.01",
            "path": "long-card.png",
            "file_name": "long-card.png",
            "description": "documented texture",
            "tags": [],
            "related": [],
        }])
        self.root.geometry("900x650+0+0")
        self.window._cover_size = 216
        self.window._game_library_table_mode = False
        self.window.open_game_library()
        self._pump_until(
            lambda: any(
                child.winfo_exists()
                for child in self.window._game_library_cards.winfo_children()
            ),
        )
        self.root.update()

        card = next(
            child for child in self.window._game_library_cards.winfo_children()
            if any(
                isinstance(widget, app.ttk.Label)
                and widget.cget("text") == title
                for widget in child.pack_slaves()
            )
        )
        packed = card.pack_slaves()
        title_label, release_label, art = packed[:3]
        self.assertEqual(title_label.cget("text"), title)
        self.assertLess(title_label.winfo_rooty(), art.winfo_rooty())
        self.assertIn("SLUS-76543", release_label.cget("text"))
        self.assertIn("Rev 1.01", release_label.cget("text"))
        self.assertIn("CRC A1B2C3D4", release_label.cget("text"))
        self.assertGreater(int(title_label.cget("wraplength")), 0)
        self.assertGreater(int(release_label.cget("wraplength")), 0)

        cover = app.tk.PhotoImage(master=self.root, width=216, height=313)
        art.configure(image=cover, text="")
        self.root.update()
        self.assertGreaterEqual(card.winfo_height(), cover.height() + 180)
        card_bottom = card.winfo_rooty() + card.winfo_height()
        for widget in card.pack_slaves():
            with self.subTest(widget=widget):
                self.assertLessEqual(
                    widget.winfo_rooty() + widget.winfo_height(), card_bottom,
                )

    def test_encyclopedia_back_forward_restores_search_context_and_history(self):
        database = self.window.sqlite_catalog
        alpha = database.create_entity("Navigation Alpha", "Location")
        beta = database.create_entity("Navigation Beta", "Location")
        gamma = database.create_entity("Navigation Gamma", "Location")
        self.window.open_encyclopedia()
        self.window._encyclopedia_type_var.set("Location")
        self.window._encyclopedia_search_var.set("Navigation Alpha")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_open_entity(alpha)
        self.window._encyclopedia_search_var.set("Navigation Beta")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_open_entity(beta)
        self.window._encyclopedia_search_var.set("Navigation Gamma")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_open_entity(gamma)

        self.window._encyclopedia_back_button.invoke()
        self.assertEqual(self.window._encyclopedia_entity_id, beta)
        self.assertEqual(self.window._encyclopedia_search_var.get(), "Navigation Beta")
        self.assertEqual(self.window._encyclopedia_type_var.get(), "Location")
        self.window._encyclopedia_back_button.invoke()
        self.assertEqual(self.window._encyclopedia_entity_id, alpha)
        self.assertEqual(self.window._encyclopedia_search_var.get(), "Navigation Alpha")

        self.window._encyclopedia_forward_button.invoke()
        self.assertEqual(self.window._encyclopedia_entity_id, beta)
        self.window._encyclopedia_forward_button.invoke()
        self.assertEqual(self.window._encyclopedia_entity_id, gamma)

        self.window._encyclopedia_visit_history(0)
        self.assertEqual(self.window._encyclopedia_entity_id, alpha)
        self.assertEqual(self.window._encyclopedia_search_var.get(), "Navigation Alpha")
        self.assertEqual(self.window._encyclopedia_forward_navigation[-1], gamma)

    def test_encyclopedia_paging_stays_within_populated_results(self):
        catalog = self.window.sqlite_catalog
        for index in range(101):
            catalog.create_entity(f"Paging example {index:03}", "Location")
        self.window.open_encyclopedia()
        self.window._encyclopedia_search_var.set("Paging example")
        self.window._encyclopedia_search(reset=True)
        previous = self.window._encyclopedia_entity_previous
        following = self.window._encyclopedia_entity_next
        self.assertEqual(str(previous.cget("state")), "disabled")
        self.assertEqual(str(following.cget("state")), "normal")
        following.invoke()
        self.assertEqual(self.window._encyclopedia_entity_status.get(), "101–101 of 101")
        self.assertEqual(str(previous.cget("state")), "normal")
        self.assertEqual(str(following.cget("state")), "disabled")
        self.window._encyclopedia_search(page_delta=1)
        self.assertEqual(self.window._encyclopedia_entity_offset, 100)
        previous.invoke()
        self.assertEqual(self.window._encyclopedia_entity_status.get(), "1–100 of 101")
        self.window._encyclopedia_search_var.set("No such paging example")
        self.window._encyclopedia_search(reset=True)
        self.assertEqual(self.window._encyclopedia_entity_status.get(), "0–0 of 0")
        self.assertEqual(str(previous.cget("state")), "disabled")
        self.assertEqual(str(following.cget("state")), "disabled")

    def test_canceled_overview_navigation_does_not_change_encyclopedia_filter(self):
        release_id = self.window.sqlite_catalog.get_texture("library-ux-texture")["game_id"]
        self.window.open_game_encyclopedia(release_id)
        self.window._encyclopedia_type_var.set("Character")
        self.window.open_game_overview(release_id)
        with patch.object(self.window, "_workspace_navigate", return_value=False):
            self.window._overview_open_lod_families()
        self.assertEqual(self.window._encyclopedia_type_var.get(), "Character")

    def test_game_encyclopedia_actions_reflow_in_both_themes(self):
        release_id = self.window.sqlite_catalog.get_texture("library-ux-texture")["game_id"]
        self.window.open_game_encyclopedia(release_id)
        self._pump_until(
            lambda: self.window._sqlite_query_task is None
            and self.window._sqlite_query_pending is None
        )
        if self.window._workspace_inspector_visible:
            self.window._encyclopedia_inspector_toggle_button.invoke()
        listing_path = str(self.window._encyclopedia_listing_frame)
        if (
            not self.window._encyclopedia_results_visible
            or listing_path not in self.window._encyclopedia_panes.panes()
        ):
            self.window._encyclopedia_results_toggle_button.invoke()
        self.window._game_browse_actions_button.invoke()
        actions = self.window._game_browse_actions
        for width, height in ((900, 650), (1280, 900)):
            self.root.geometry(f"{width}x{height}+0+0")
            self._pump_until(
                lambda: self.window._encyclopedia_entity_previous.winfo_ismapped()
                and all(button.winfo_ismapped() for button in actions.winfo_children()),
            )
            for dark in (False, True):
                with self.subTest(width=width, dark=dark):
                    self.window.dark_mode.set(dark)
                    self.window._apply_theme()
                    self.root.update()
                    for button in (
                        self.window._encyclopedia_entity_previous,
                        self.window._encyclopedia_entity_next,
                    ):
                        self.assertTrue(
                            button.winfo_ismapped(),
                            f"{button} manager={button.winfo_manager()}, "
                            f"parent={button.master} mapped={button.master.winfo_ismapped()}",
                        )
                    for button in actions.winfo_children():
                        self.assertTrue(
                            button.winfo_ismapped(),
                            f"{button.cget('text')} not mapped: {button.grid_info()}",
                        )
                        self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth())
                        self.assertLessEqual(
                            button.winfo_rootx() + button.winfo_width(),
                            self.root.winfo_rootx() + width,
                        )
                        self.assertLessEqual(
                            button.winfo_rooty() + button.winfo_height(),
                            self.root.winfo_rooty() + height,
                        )

    def test_canceled_draft_keeps_encyclopedia_history_selection_and_filters(self):
        database = self.window.sqlite_catalog
        alpha = database.create_entity("Draft Alpha", "Location")
        beta = database.create_entity("Draft Beta", "Location")
        gamma = database.create_entity("Draft Gamma", "Location")
        self.window.open_encyclopedia()
        self.window._encyclopedia_type_var.set("Location")
        for name, entity_id in (
            ("Draft Alpha", alpha), ("Draft Beta", beta), ("Draft Gamma", gamma),
        ):
            self.window._encyclopedia_search_var.set(name)
            self.window._encyclopedia_search(reset=True)
            self.window._encyclopedia_open_entity(entity_id)

        self.window._encyclopedia_go_back()
        self.assertEqual(self.window._encyclopedia_entity_id, beta)
        self.window._encyclopedia_list.selection_set(0)
        self.window._detail_id = "library-ux-texture"
        self.window._detail_baseline = self.window._detail_values()
        self.window.detail_vars["description"].set("Uncommitted inspector draft")
        self.assertTrue(self.window._detail_draft_dirty())
        self.window._encyclopedia_inspector_active = True

        def snapshot():
            return (
                self.window._encyclopedia_entity_id,
                list(self.window._encyclopedia_navigation),
                list(self.window._encyclopedia_navigation_queries),
                [dict(context) for context in self.window._encyclopedia_navigation_contexts],
                list(self.window._encyclopedia_forward_navigation),
                list(self.window._encyclopedia_forward_queries),
                [dict(context) for context in self.window._encyclopedia_forward_contexts],
                self.window._encyclopedia_search_var.get(),
                self.window._encyclopedia_type_var.get(),
                self.window._encyclopedia_category_filter.get(),
                self.window._encyclopedia_game_filter.get(),
                self.window._encyclopedia_release_filter.get(),
                self.window._encyclopedia_entity_offset,
                self.window._encyclopedia_list.curselection(),
            )

        with patch.object(self.window, "_confirm_detail_draft", return_value=False) as confirm:
            for navigate in (
                self.window._encyclopedia_go_back,
                self.window._encyclopedia_go_forward,
                lambda: self.window._encyclopedia_visit_history(0),
            ):
                before = snapshot()
                navigate()
                self.assertEqual(snapshot(), before)
            self.assertEqual(confirm.call_count, 3)

    def test_populated_entity_cards_render_at_small_and_large_sizes_in_both_themes(self):
        database = self.window.sqlite_catalog
        entity_id = database.create_entity(
            "Populated Browsing Example", "Character",
            description=(
                "A documented character with a release-scoped linked texture "
                "and a useful summary for browsing."
            ),
            confirmation_status="confirmed",
        )
        database.associate_texture(
            "library-ux-texture", entity_id, role="Portrait",
            confirmation_status="confirmed",
        )
        self.window.open_encyclopedia()
        self.window._encyclopedia_search_var.set("Populated Browsing Example")
        self.window._encyclopedia_search(reset=True)
        self.window._encyclopedia_toggle_entity_cards()

        for width, height in ((900, 650), (1280, 900)):
            self.root.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                with self.subTest(width=width, height=height, dark=dark):
                    self.window.dark_mode.set(dark)
                    self.window._apply_theme()
                    self.window._encyclopedia_render_entity_cards()
                    self._pump_until(
                        lambda: self.window._gallery_cards.get(
                            ("entity-cards", entity_id), {},
                        ).get("frame") is not None,
                    )
                    self.root.update()
                    card = self.window._gallery_cards[
                        ("entity-cards", entity_id)
                    ]["frame"]
                    labels = [
                        widget for widget in card.winfo_children()
                        if isinstance(widget, app.ttk.Label)
                    ]
                    self.assertTrue(
                        any(
                            "A documented character" in str(label.cget("text"))
                            for label in labels
                        ),
                    )
                    self.assertTrue(card.winfo_ismapped())
                    self.assertGreater(card.winfo_width(), 0)
                    self.assertGreater(card.winfo_height(), 0)
                    self.assertEqual(self.root.winfo_width(), width)
                    self.assertEqual(self.root.winfo_height(), height)

    def test_populated_encyclopedia_hierarchy_and_location_navigation(self):
        catalog = self.window.sqlite_catalog
        image = str(app.Path("assets/panda-icon.png").resolve())
        catalog.import_records([{
            "id": "location-local-example", "game": "Navigation Test Game",
            "game_serial": "SLUS-12345", "path": image,
            "file_name": "panda-icon.png", "related": [],
        }])
        release_id = catalog.get_texture("location-local-example")["game_id"]
        identity = ("serial", "SLUS-12345")
        parent = catalog.create_entity(
            "Old Mill", "Location", description="A documented mill and its rooms.",
            game_identity=identity,
        )
        child = catalog.create_entity(
            "Boiler Room", "Room", game_identity=identity,
        )
        catalog.add_entity_relationship(child, parent, "part of")
        catalog.associate_texture("location-local-example", child, role="Wall")
        category = catalog.add_category("Buildings")
        nested_category = catalog.add_category("Rooms", parent_id=category)
        catalog.assign_entity_category(parent, category)
        catalog.assign_entity_category(child, nested_category)
        self.window.open_game_encyclopedia(release_id)
        if self.window._workspace_inspector_visible:
            self.window._encyclopedia_inspector_toggle_button.invoke()
        self.window._encyclopedia_toggle_hierarchy()
        tree = self.window._encyclopedia_hierarchy_tree
        game_iid = tree.get_children()[0]
        self.window._encyclopedia_hierarchy_load_releases(game_iid, 0)
        tree.item(game_iid, open=True)
        release_iid = tree.get_children(game_iid)[0]
        self.window._encyclopedia_hierarchy_load_categories(release_iid, 0)
        tree.item(release_iid, open=True)
        category_iid = next(
            iid for iid in tree.get_children(release_iid)
            if self.window._encyclopedia_hierarchy_nodes[iid].get("category_id") == category
        )
        self.window._encyclopedia_hierarchy_load_category_contents(category_iid, 0)
        tree.item(category_iid, open=True)
        parent_iid = next(
            iid for iid in tree.get_children(category_iid)
            if self.window._encyclopedia_hierarchy_iids.get(iid) == parent
        )
        self.window._encyclopedia_hierarchy_load_children(parent_iid, 0)
        tree.item(parent_iid, open=True)
        child_iid = next(
            iid for iid in tree.get_children(parent_iid)
            if self.window._encyclopedia_hierarchy_iids.get(iid) == child
        )
        screenshots = os.environ.get("PS2TDB_ACCEPTANCE_SCREENSHOTS")
        for width, height in ((900, 650), (1280, 900)):
            self.root.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                self.window.dark_mode.set(dark)
                self.window._apply_theme()
                for page, iid in (
                    ("game", game_iid), ("category", category_iid),
                    ("entity", parent_iid), ("location", child_iid),
                ):
                    with self.subTest(width=width, dark=dark, page=page):
                        tree.selection_set(iid)
                        self.window._encyclopedia_hierarchy_select()
                        self.root.update()
                        self.assertTrue(tree.winfo_ismapped())
                        if screenshots:
                            from PIL import ImageGrab
                            with ImageGrab.grab() as screenshot:
                                screenshot.save(
                                    app.Path(screenshots)
                                    / f"encyclopedia-{page}-{width}-{'dark' if dark else 'light'}.png"
                                )
        self.root.geometry("900x650+0+0")
        tree.selection_set(child_iid)
        self.window._encyclopedia_hierarchy_select()
        self.window._encyclopedia_example_toggle_button.invoke()
        self._pump_until(
            lambda: self.window._encyclopedia_hierarchy_preview_image is not None,
        )
        self.assertEqual(
            self.window._encyclopedia_hierarchy_preview_id, "location-local-example",
        )
        self.assertTrue(tree.winfo_ismapped())
        self.assertGreater(tree.winfo_height(), 40)
        if screenshots:
            from PIL import ImageGrab
            with ImageGrab.grab() as screenshot:
                screenshot.save(app.Path(screenshots) / "encyclopedia-example-900.png")
        with patch.object(self.window, "open_texture_by_id") as open_texture:
            self.window._encyclopedia_example_open_button.invoke()
            open_texture.assert_called_once_with("location-local-example")
        self.window._encyclopedia_example_toggle_button.invoke()
        tree.selection_set(category_iid)
        self.window._encyclopedia_hierarchy_select()
        self.assertEqual(
            str(self.window._encyclopedia_category_cards_button.cget("state")), "normal",
        )
        self.window._encyclopedia_category_cards_button.invoke()
        self.assertEqual(
            self.window._encyclopedia_category_cards_scope,
            (release_id, category),
        )
        self.assertEqual(self.window._encyclopedia_category_cards_total, 1)
        self.window._encyclopedia_toggle_hierarchy()
        self.window._encyclopedia_open_entity(parent)
        self.assertEqual(self.window._encyclopedia_collection_total, 0)
        self.window._encyclopedia_nested_toggle.invoke()
        self.assertEqual(self.window._encyclopedia_collection_total, 1)
        self.window._encyclopedia_toggle_navigation()
        self.window._encyclopedia_related_list.current(0)
        with patch.object(
            self.window, "_encyclopedia_confirm_editor_changes", return_value=False,
        ):
            self.window._encyclopedia_open_related()
        self.assertEqual(self.window._encyclopedia_entity_id, parent)
        self.assertEqual(self.window._encyclopedia_related_list.get(), "")
        self.window._encyclopedia_related_list.current(0)
        self.window._encyclopedia_open_related()
        self.assertEqual(self.window._encyclopedia_entity_id, child)
        self.window._encyclopedia_parent_picker.current(0)
        with patch.object(
            self.window, "_encyclopedia_confirm_editor_changes", return_value=False,
        ):
            self.window._encyclopedia_open_selected_parent()
        self.assertEqual(self.window._encyclopedia_entity_id, child)
        self.assertEqual(self.window._encyclopedia_parent_picker.get(), "")
        self.window._encyclopedia_go_back()
        self.assertEqual(self.window._encyclopedia_entity_id, parent)

    def test_hierarchy_browse_clears_entity_and_preserves_canceled_draft(self):
        catalog = self.window.sqlite_catalog
        release_id = catalog.get_texture("library-ux-texture")["game_id"]
        entity_id = catalog.create_entity(
            "Draft room", "Room", game_identity=("serial", "SLUS-12345"),
        )
        category = catalog.add_category("Draft room category")
        catalog.assign_entity_category(entity_id, category)
        catalog.associate_texture("library-ux-texture", entity_id, role="Wall")
        self.window.open_game_encyclopedia(release_id)
        self.window._encyclopedia_toggle_hierarchy()
        tree = self.window._encyclopedia_hierarchy_tree
        game_iid = tree.get_children()[0]
        self.window._encyclopedia_hierarchy_load_releases(game_iid, 0)
        release_iid = tree.get_children(game_iid)[0]
        self.window._encyclopedia_hierarchy_load_categories(release_iid, 0)
        category_iid = next(
            iid for iid in tree.get_children(release_iid)
            if self.window._encyclopedia_hierarchy_nodes[iid].get("category_id") == category
        )
        self.window._encyclopedia_hierarchy_load_category_contents(category_iid, 0)
        entity_iid = next(
            iid for iid in tree.get_children(category_iid)
            if self.window._encyclopedia_hierarchy_iids.get(iid) == entity_id
        )
        tree.item(game_iid, open=True)
        tree.item(release_iid, open=True)
        tree.item(category_iid, open=True)
        tree.selection_set(entity_iid)
        self.window._encyclopedia_hierarchy_select()
        self.root.update()
        self.assertEqual(self.window._encyclopedia_collection_total, 1)
        self.window._encyclopedia_inspector_active = True
        with patch.object(self.window, "_confirm_detail_draft", return_value=False):
            tree.selection_set(game_iid)
            self.window._encyclopedia_hierarchy_select()
            self.root.update()
        self.assertEqual(self.window._encyclopedia_entity_id, entity_id)
        self.assertEqual(tree.selection(), (entity_iid,))
        self.window._encyclopedia_inspector_active = False
        self.window._encyclopedia_description.set("Unsaved location draft")
        previous_filter = self.window._encyclopedia_category_filter.get()
        with patch.object(
            self.window, "_encyclopedia_confirm_editor_changes", return_value=False,
        ):
            tree.selection_set(category_iid)
            self.window._encyclopedia_hierarchy_select()
            self.root.update()
        self.assertEqual(self.window._encyclopedia_entity_id, entity_id)
        self.assertEqual(tree.selection(), (entity_iid,))
        self.assertEqual(self.window._encyclopedia_description.get(), "Unsaved location draft")
        self.assertEqual(self.window._encyclopedia_category_filter.get(), previous_filter)

        with patch.object(
            self.window, "_encyclopedia_confirm_editor_changes", return_value=True,
        ):
            tree.selection_set(category_iid)
            self.window._encyclopedia_hierarchy_select()
            self.root.update()
        self.assertIsNone(self.window._encyclopedia_entity_id)
        self.assertEqual(self.window._encyclopedia_collection_total, 0)
        self.assertFalse(self.window._encyclopedia_collection.get_children())
        self.assertIsNone(self.window._encyclopedia_evidence_texture_id)
        self.assertFalse(self.window._encyclopedia_breadcrumbs.winfo_children())
        self.assertEqual(self.window._encyclopedia_description.get(), "")
        self.assertTrue(tree.winfo_ismapped())

        for iid in (game_iid, release_iid, category_iid):
            self.window._encyclopedia_open_entity(entity_id, search_if_missing=False)
            tree.selection_set(iid)
            self.window._encyclopedia_hierarchy_select()
            self.assertIsNone(self.window._encyclopedia_entity_id)
            self.assertIn("Choose a category", self.window._encyclopedia_summary.get())
        self.window._encyclopedia_go_back()
        self.assertEqual(self.window._encyclopedia_entity_id, entity_id)


if __name__ == "__main__":
    unittest.main()

import tkinter as tk
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tkinter import ttk

from app import TextureDatabaseApp


class CommunityWorkflowGuiTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.workflow = SimpleNamespace(
            root=self.root,
            compare_database=Mock(),
            merge_database=Mock(),
            export_contribution=Mock(),
        )
        self.workflow._bind_responsive_toolbar = (
            lambda toolbar, **options: TextureDatabaseApp._bind_responsive_toolbar(
                self.workflow, toolbar, **options,
            )
        )

    @staticmethod
    def descendants(widget):
        for child in widget.winfo_children():
            yield child
            yield from CommunityWorkflowGuiTests.descendants(child)

    def test_hub_explains_share_scope_and_file_purposes(self):
        TextureDatabaseApp.open_community_databases(self.workflow)
        window = next(
            child for child in self.root.winfo_children()
            if isinstance(child, tk.Toplevel)
        )
        labels = [
            str(widget.cget("text"))
            for widget in self.descendants(window)
            if isinstance(widget, ttk.Label)
        ]
        text = "\n".join(labels)
        for expected in (
            "Portable contribution (.ps2tdb.json)",
            "selected rows first",
            "active game/release filters",
            "selected named folder",
            "full texture catalog",
            "source images",
            "private local file paths",
            "Full backup (.ps2tdb)",
            "private rather than sharing",
            "view-only report",
            "Contributor attribution and revision history",
            "unresolved conflicts are not silently overwritten",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)

        buttons = {
            str(widget.cget("text")): widget
            for widget in self.descendants(window)
            if isinstance(widget, ttk.Button)
        }
        buttons["Compare database…"].invoke()
        buttons["Import and merge…"].invoke()
        buttons["Export portable contribution…"].invoke()
        self.workflow.compare_database.assert_called_once_with()
        self.workflow.merge_database.assert_called_once_with()
        self.workflow.export_contribution.assert_called_once_with()

    def test_hub_reflows_action_buttons_without_clipping_at_compact_width(self):
        self.root.deiconify()
        self.root.update()
        TextureDatabaseApp.open_community_databases(self.workflow)
        window = self.workflow._community_databases_window
        window.geometry("520x390+0+0")
        window.update()

        actions = next(
            widget for widget in self.descendants(window)
            if isinstance(widget, ttk.Frame)
            and len(widget.winfo_children()) == 3
            and all(isinstance(child, ttk.Button) for child in widget.winfo_children())
        )
        buttons = actions.winfo_children()
        self.assertTrue(all(button.winfo_manager() == "grid" for button in buttons))
        self.assertEqual(len({button.winfo_y() for button in buttons}), 2)
        self.assertTrue(all(
            button.winfo_x() >= 0
            and button.winfo_x() + button.winfo_width() <= actions.winfo_width()
            for button in buttons
        ))

    def test_hub_keeps_actions_visible_while_guidance_scrolls_at_all_target_sizes(self):
        self.root.deiconify()
        self.root.update()
        TextureDatabaseApp.open_community_databases(self.workflow)
        window = self.workflow._community_databases_window
        widgets = self.descendants(window)
        canvas = next(widget for widget in widgets if isinstance(widget, tk.Canvas))
        style = ttk.Style(self.root)
        style.theme_use("clam")
        buttons = {
            str(widget.cget("text")): widget
            for widget in self.descendants(window)
            if isinstance(widget, ttk.Button)
        }
        for width, height in ((520, 320), (900, 650), (1280, 720), (1920, 1080)):
            window.geometry(f"{width}x{height}+0+0")
            for dark in (False, True):
                background = "#171c24" if dark else "#f4f6fa"
                foreground = "#e8edf5" if dark else "#1c2430"
                style.configure(".", background=background, foreground=foreground)
                style.configure("TFrame", background=background)
                style.configure("TLabel", background=background, foreground=foreground)
                style.configure(
                    "TLabelframe", background=background, foreground=foreground,
                )
                self.root.configure(background=background)
                window.configure(background=background)
                canvas.configure(background=background)
                window.update()
                with self.subTest(size=(width, height), dark=dark):
                    for label in (
                        "Compare database…", "Import and merge…",
                        "Export portable contribution…", "Close",
                    ):
                        button = buttons[label]
                        self.assertTrue(button.winfo_ismapped())
                        self.assertGreaterEqual(button.winfo_rootx(), window.winfo_rootx())
                        self.assertLessEqual(
                            button.winfo_rootx() + button.winfo_width(),
                            window.winfo_rootx() + window.winfo_width(),
                        )
                        self.assertLessEqual(
                            button.winfo_rooty() + button.winfo_height(),
                            window.winfo_rooty() + window.winfo_height(),
                        )
                if (width, height) == (520, 320) and not dark:
                    first = canvas.yview()[0]
                    canvas.focus_force()
                    canvas.event_generate("<Next>")
                    window.update()
                    self.assertGreater(canvas.yview()[0], first)

    def test_hub_reuses_window_and_reopens_after_destroy(self):
        self.root.deiconify()
        self.root.update()
        TextureDatabaseApp.open_community_databases(self.workflow)
        first = self.workflow._community_databases_window
        first.withdraw()

        TextureDatabaseApp.open_community_databases(self.workflow)
        self.root.update()
        self.assertIs(self.workflow._community_databases_window, first)
        self.assertEqual(str(first.state()), "normal")
        self.assertEqual(
            [child for child in self.root.winfo_children()
             if isinstance(child, tk.Toplevel)],
            [first],
        )

        child = next(iter(first.winfo_children()))
        child.destroy()
        self.assertIs(self.workflow._community_databases_window, first)
        first.destroy()
        self.assertIsNone(self.workflow._community_databases_window)

        TextureDatabaseApp.open_community_databases(self.workflow)
        second = self.workflow._community_databases_window
        self.assertIsNot(second, first)
        self.assertTrue(second.winfo_exists())
        second.focus_force()
        self.root.update()
        second.event_generate("<Escape>")
        self.root.update()
        self.assertIsNone(self.workflow._community_databases_window)
        self.assertFalse(second.winfo_exists())

    def test_comparison_window_shows_remappings_collisions_and_truncation(self):
        app = object.__new__(TextureDatabaseApp)
        app.root = self.root
        app._comparison_texts = set()
        app.dark_mode = tk.BooleanVar(master=self.root, value=False)
        app._active_sqlite_catalog = Mock(return_value=None)
        app._bind_copy_menu = Mock()
        app._attach_tooltip = Mock()
        app._theme_comparison_text = Mock()
        result = {
            "new_count": 0, "shared_count": 0, "different_count": 0,
            "new_textures": [], "differences": [], "details_truncated": True,
            "encyclopedia": {
                "source_contributor_count": 2, "contributor_conflict_count": 2,
                "contributor_conflicts_truncated": True,
                "contributor_conflicts": [
                    {"incoming_id": "curator", "incoming_display_name": "Community",
                     "current_display_name": "Local", "mapped_id": "curator:123",
                     "mapping_conflicts": False},
                    {"incoming_id": "/home/private/contributor",
                     "incoming_display_name": "Other", "current_display_name": "Local",
                     "mapped_id": "collision", "mapping_conflicts": True,
                     "incoming_id_collision": True},
                ],
            },
        }
        window = app._show_database_comparison(result)
        text = next(
            widget for widget in self.descendants(window) if isinstance(widget, tk.Text)
        ).get("1.0", "end-1c")
        for expected in (
            "Incoming contributors: 2", "Identity remappings or collisions: 2",
            '"Community"', '"Local"', '"curator:123"',
            "Attribution will use the mapped id", "COLLISION",
            "mapped id also belongs to an incoming contributor",
            "omitted mappings may contain collisions",
            "complete incoming mapping is rechecked before merge",
            "[local path omitted]",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)
        self.assertNotIn("/home/private/contributor", text)
        window.destroy()

    def test_merge_blocks_unsafe_or_incomplete_contributor_mappings(self):
        for details in (
            {"contributor_conflicts": [{"mapping_conflicts": True}]},
            {"contributor_conflicts": [{"mapping_conflicts": False}],
             "contributor_conflicts_truncated": True},
        ):
            with self.subTest(details=details):
                preview = Mock()
                preview.winfo_exists.return_value = False
                comparison = {"encyclopedia": details}
                catalog = Mock()
                catalog.compare.return_value = comparison
                catalog.connection.total_changes = 0
                catalog.connection.execute.return_value.fetchone.return_value = (1,)
                workflow = SimpleNamespace(
                    root=self.root, _confirm_detail_draft=Mock(return_value=True),
                    _active_sqlite_catalog=Mock(return_value=catalog),
                    _staged_sqlite_catalog=Mock(return_value=nullcontext(object())),
                    _show_database_comparison=Mock(return_value=preview),
                    _resolve_sqlite_merge_conflicts=Mock(),
                    _resolve_sqlite_lod_family_conflicts=Mock(return_value={}),
                    _merge_sqlite_import=Mock(),
                )
                with (
                    patch("app.filedialog.askopenfilename", return_value="incoming"),
                    patch("app.messagebox.showerror") as error,
                    patch("app.messagebox.askyesno") as confirm,
                    patch.object(self.root, "wait_window"),
                ):
                    TextureDatabaseApp._merge_sqlite_database(workflow)
                workflow._show_database_comparison.assert_called_once_with(comparison)
                confirm.assert_not_called()
                workflow._resolve_sqlite_merge_conflicts.assert_not_called()
                workflow._merge_sqlite_import.assert_not_called()
                self.assertIn("truncated", error.call_args.args[1])
                self.assertIn("No merge or backup", error.call_args.args[1])

    def test_contributor_collision_dialog_accepts_valid_ids_and_rejects_occupied_ids(self):
        app = object.__new__(TextureDatabaseApp)
        app.root = self.root
        app._bind_copy_menu = Mock()
        app._attach_tooltip = Mock()
        plans = [
            {
                "incoming_id": "community-id",
                "incoming_display_name": "Community Curator",
                "current_display_name": "Local Curator",
                "mapped_id": "community-id:collision",
                "mapping_conflicts": True,
            }
        ]
        current = SimpleNamespace(
            connection=SimpleNamespace(
                execute=Mock(return_value=[{"id": "local-id"}]),
            ),
            plan_contributor_mappings=Mock(),
        )
        imported = object()
        statuses = []
        checked_mappings = []
        current.plan_contributor_mappings.side_effect = (
            lambda _imported, mappings: (
                checked_mappings.append(dict(mappings))
                or (
                    plans
                    if mappings.get("community-id") == "local-id"
                    else [{**plans[0], "mapping_conflicts": False,
                           "mapped_id": mappings["community-id"]}]
                )
            )
        )

        def revise_and_accept():
            window = next(
                child for child in self.root.winfo_children()
                if isinstance(child, tk.Toplevel)
                and child.title() == "Resolve contributor identity collisions"
            )
            widgets = list(self.descendants(window))
            table = next(widget for widget in widgets if isinstance(widget, ttk.Treeview))
            entry = next(widget for widget in widgets if isinstance(widget, ttk.Entry))
            buttons = {
                str(widget.cget("text")): widget
                for widget in widgets if isinstance(widget, ttk.Button)
            }
            table.selection_set("0")
            window.update()
            entry.delete(0, "end")
            entry.insert(0, "local-id")
            buttons["Apply ID"].invoke()
            buttons["Use mappings"].invoke()
            statuses.append(window.winfo_exists())
            entry.delete(0, "end")
            entry.insert(0, "community-curator-import")
            buttons["Apply ID"].invoke()
            buttons["Use mappings"].invoke()

        self.root.after(50, revise_and_accept)
        mappings = app._resolve_sqlite_contributor_conflicts(
            current, imported, plans,
        )

        self.assertEqual(mappings, {"community-id": "community-curator-import"})
        self.assertTrue(statuses[0])
        self.assertEqual(
            checked_mappings,
            [
                {"community-id": "local-id"},
                {"community-id": "community-curator-import"},
            ],
        )

    def test_contributor_collision_dialog_can_be_cancelled(self):
        app = object.__new__(TextureDatabaseApp)
        app.root = self.root
        app._bind_copy_menu = Mock()
        app._attach_tooltip = Mock()
        current = SimpleNamespace(connection=SimpleNamespace(execute=Mock(return_value=[])))

        def cancel_dialog():
            window = next(
                child for child in self.root.winfo_children()
                if isinstance(child, tk.Toplevel)
                and child.title() == "Resolve contributor identity collisions"
            )
            next(
                widget for widget in self.descendants(window)
                if isinstance(widget, ttk.Button) and widget.cget("text") == "Cancel"
            ).invoke()

        self.root.after(50, cancel_dialog)
        result = app._resolve_sqlite_contributor_conflicts(
            current, object(), [{
                "incoming_id": "community-id",
                "incoming_display_name": "Community",
                "current_display_name": "Local",
                "mapped_id": "collision",
                "mapping_conflicts": True,
            }],
        )

        self.assertIsNone(result)

    def test_comparison_supports_legacy_data_without_contributor_summary(self):
        app = object.__new__(TextureDatabaseApp)
        app.root = self.root
        app._comparison_texts = set()
        app.dark_mode = tk.BooleanVar(master=self.root, value=False)
        app._active_sqlite_catalog = Mock(return_value=None)
        app._bind_copy_menu = Mock()
        app._attach_tooltip = Mock()
        app._theme_comparison_text = Mock()
        window = app._show_database_comparison({
            "new_count": 0, "shared_count": 0, "different_count": 0,
            "new_textures": [], "differences": [],
        })
        text = next(
            widget for widget in self.descendants(window) if isinstance(widget, tk.Text)
        ).get("1.0", "end-1c")
        self.assertIn("Matching textures: 0", text)
        window.destroy()

    def test_entity_field_resolution_summary_lists_each_explicit_choice(self):
        summary = TextureDatabaseApp._format_entity_field_resolution_summary({
            "entity-a": {
                "action": "update",
                "fields": {
                    "description": "incoming",
                    "name": "current",
                    "metadata_json": "combine",
                },
            },
            "entity-b": {
                "action": "update",
                "fields": {
                    "description": "current",
                    "metadata_json": "incoming",
                },
            },
            "entity-c": {"action": "keep"},
        })

        self.assertEqual(
            summary,
            "Entity field choices (per resolved entity):\n"
            "  Name: keep existing 1\n"
            "  Description: keep existing 1 · use incoming 1\n"
            "  Metadata: use incoming 1 · combine 1\n"
            "Unlisted fields keep their existing values.",
        )
        self.assertEqual(
            TextureDatabaseApp._format_entity_field_resolution_summary({}),
            "Entity field choices: none.",
        )

    def test_safe_remapping_keeps_existing_review_choices(self):
        preview = Mock()
        preview.winfo_exists.return_value = False
        comparison = {
            "new_count": 0, "different_count": 1,
            "encyclopedia": {
                "new_count": 0, "different_count": 1,
                "contributor_conflicts": [{"mapping_conflicts": False}],
            },
        }
        catalog = Mock()
        catalog.compare.return_value = comparison
        catalog.connection.total_changes = 0
        catalog.connection.execute.return_value.fetchone.return_value = (1,)
        texture_choices = {"texture": {"action": "update"}}
        entity_choices = {
            "entity": {
                "action": "update",
                "fields": {
                    "description": "incoming",
                    "metadata_json": "combine",
                },
            },
        }
        workflow = SimpleNamespace(
            root=self.root, _confirm_detail_draft=Mock(return_value=True),
            _active_sqlite_catalog=Mock(return_value=catalog),
            _staged_sqlite_catalog=Mock(return_value=nullcontext("incoming")),
            _show_database_comparison=Mock(return_value=preview),
            _resolve_sqlite_merge_conflicts=Mock(return_value=texture_choices),
            _resolve_sqlite_lod_family_conflicts=Mock(return_value={}),
            _resolve_sqlite_entity_conflicts=Mock(return_value=entity_choices),
            _merge_sqlite_import=Mock(return_value=(
                {"added": 0, "updated": 1, "skipped": 0, "unresolved": 0}, "backup"
            )),
            table=Mock(), clear_details=Mock(), folder_picker=Mock(), refresh=Mock(),
        )
        workflow.table.selection.return_value = ()
        with (
            patch("app.filedialog.askopenfilename", return_value="incoming"),
            patch("app.messagebox.askyesno", return_value=True) as confirm,
            patch("app.messagebox.showinfo") as completed,
            patch.object(self.root, "wait_window"),
        ):
            TextureDatabaseApp._merge_sqlite_database(workflow)
        confirm_text = "\n".join(call.args[1] for call in confirm.call_args_list)
        self.assertIn("Description: use incoming 1", confirm_text)
        self.assertIn("Metadata: combine 1", confirm_text)
        self.assertIn(
            "Entity field choices (per resolved entity):",
            completed.call_args.args[1],
        )
        self.assertIn("Unlisted fields keep their existing values.", completed.call_args.args[1])
        workflow._merge_sqlite_import.assert_called_once_with(
            "incoming", texture_choices, entity_choices,
            contributor_mappings={}, lod_family_choices={},
        )

    def test_merge_passes_interactively_resolved_contributor_mapping(self):
        preview = Mock()
        preview.winfo_exists.return_value = False
        comparison = {
            "new_count": 0, "shared_count": 0, "different_count": 0,
            "ambiguous_count": 0,
            "encyclopedia": {
                "source_contributor_count": 1, "new_count": 0,
                "different_count": 0, "ambiguous_count": 0,
                "contributor_conflicts": [],
            },
        }
        catalog = Mock()
        catalog.compare.return_value = comparison
        catalog.connection.total_changes = 0
        catalog.connection.execute.return_value.fetchone.return_value = (1,)
        collision_plan = {
            "incoming_id": "community",
            "incoming_display_name": "Community",
            "current_display_name": "Local",
            "mapped_id": "collision",
            "mapping_conflicts": True,
        }
        catalog.plan_contributor_mappings.side_effect = [
            [collision_plan],
            [{**collision_plan, "mapped_id": "community-import",
              "mapping_conflicts": False}],
        ]
        mapping = {"community": "community-import"}
        workflow = SimpleNamespace(
            root=self.root, _scan_active=False,
            _confirm_detail_draft=Mock(return_value=True),
            _active_sqlite_catalog=Mock(return_value=catalog),
            _staged_sqlite_catalog=Mock(return_value=nullcontext("incoming")),
            _show_database_comparison=Mock(return_value=preview),
            _resolve_sqlite_contributor_conflicts=Mock(return_value=mapping),
            _resolve_sqlite_merge_conflicts=Mock(return_value={}),
            _resolve_sqlite_lod_family_conflicts=Mock(return_value={}),
            _resolve_sqlite_entity_conflicts=Mock(return_value={}),
            _merge_sqlite_import=Mock(return_value=(
                {"added": 0, "updated": 0, "skipped": 0, "unresolved": 0}, "backup"
            )),
            table=Mock(), clear_details=Mock(), folder_picker=Mock(), refresh=Mock(),
        )
        workflow.table.selection.return_value = ()
        with (
            patch("app.filedialog.askopenfilename", return_value="incoming"),
            patch("app.messagebox.askyesno", return_value=True),
            patch("app.messagebox.showinfo"),
            patch.object(self.root, "wait_window"),
        ):
            TextureDatabaseApp._merge_sqlite_database(workflow)

        workflow._resolve_sqlite_contributor_conflicts.assert_called_once()
        workflow._merge_sqlite_import.assert_called_once_with(
            "incoming", {}, {}, contributor_mappings=mapping,
            lod_family_choices={},
        )

    def test_canceled_contributor_mapping_starts_no_merge_or_backup(self):
        preview = Mock()
        preview.winfo_exists.return_value = False
        comparison = {
            "new_count": 0, "shared_count": 0, "different_count": 0,
            "encyclopedia": {"source_contributor_count": 1},
        }
        catalog = Mock()
        catalog.compare.return_value = comparison
        catalog.connection.total_changes = 0
        catalog.connection.execute.return_value.fetchone.return_value = (1,)
        catalog.plan_contributor_mappings.return_value = [{
            "incoming_id": "community", "mapping_conflicts": True,
        }]
        workflow = SimpleNamespace(
            root=self.root, _confirm_detail_draft=Mock(return_value=True),
            _active_sqlite_catalog=Mock(return_value=catalog),
            _staged_sqlite_catalog=Mock(return_value=nullcontext("incoming")),
            _show_database_comparison=Mock(return_value=preview),
            _resolve_sqlite_contributor_conflicts=Mock(return_value=None),
            _merge_sqlite_import=Mock(),
        )
        with (
            patch("app.filedialog.askopenfilename", return_value="incoming"),
            patch("app.messagebox.askyesno") as confirm,
            patch.object(self.root, "wait_window"),
        ):
            TextureDatabaseApp._merge_sqlite_database(workflow)

        workflow._merge_sqlite_import.assert_not_called()
        confirm.assert_not_called()

    def test_merge_import_revalidates_contributors_before_creating_backup(self):
        current = Mock()
        current.plan_contributor_mappings.return_value = [{
            "incoming_id": "community",
            "mapped_id": "occupied",
            "mapping_conflicts": True,
        }]
        workflow = SimpleNamespace(
            _active_sqlite_catalog=Mock(return_value=current),
            database_path=None,
        )

        with self.assertRaisesRegex(ValueError, "still collide"):
            TextureDatabaseApp._merge_sqlite_import(
                workflow, object(), contributor_mappings={"community": "occupied"},
            )

        current.backup_to.assert_not_called()
        current.merge_from.assert_not_called()

    def test_merge_rechecks_catalog_and_scan_after_final_confirmation(self):
        for change in ("scan", "catalog", "local write", "external write"):
            with self.subTest(change=change):
                preview = Mock()
                preview.winfo_exists.return_value = False
                catalog = Mock()
                catalog.compare.return_value = {"encyclopedia": {}}
                catalog.connection.total_changes = 0
                catalog.connection.execute.return_value.fetchone.return_value = (1,)
                workflow = SimpleNamespace(
                    root=self.root, _scan_active=False,
                    _confirm_detail_draft=Mock(return_value=True),
                    _active_sqlite_catalog=Mock(return_value=catalog),
                    _staged_sqlite_catalog=Mock(return_value=nullcontext("incoming")),
                    _show_database_comparison=Mock(return_value=preview),
                    _resolve_sqlite_merge_conflicts=Mock(return_value={}),
                    _resolve_sqlite_lod_family_conflicts=Mock(return_value={}),
                    _resolve_sqlite_entity_conflicts=Mock(return_value={}),
                    _merge_sqlite_import=Mock(),
                )
                confirmations = 0

                def confirm(*_args, **_kwargs):
                    nonlocal confirmations
                    confirmations += 1
                    if confirmations == 2:
                        if change == "scan":
                            workflow._scan_active = True
                        elif change == "catalog":
                            workflow._active_sqlite_catalog.return_value = Mock()
                        elif change == "local write":
                            catalog.connection.total_changes += 1
                        else:
                            catalog.connection.execute.return_value.fetchone.return_value = (2,)
                    return True

                with (
                    patch("app.filedialog.askopenfilename", return_value="incoming"),
                    patch("app.messagebox.askyesno", side_effect=confirm),
                    patch("app.messagebox.showinfo") as info,
                    patch.object(self.root, "wait_window"),
                ):
                    TextureDatabaseApp._merge_sqlite_database(workflow)
                self.assertEqual(confirmations, 2)
                workflow._merge_sqlite_import.assert_not_called()
                self.assertEqual(info.call_args.args[0], "Merge preview is stale")
                self.assertIn("No merge or backup", info.call_args.args[1])


if __name__ == "__main__":
    unittest.main()

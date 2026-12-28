import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
from app import TextureDatabaseApp


class ConflictReviewEntrypointTests(unittest.TestCase):
    def make_app(self):
        window = object.__new__(TextureDatabaseApp)
        window.root = Mock()
        window.sqlite_catalog = Mock()
        window._sqlite_compat_override = False
        window._sqlite_background_tasks = []
        window._conflict_review_workspaces = set()
        window._confirm_detail_draft = Mock(return_value=True)
        return window

    def test_open_passes_catalog_undo_and_worker_registry_and_tracks_close(self):
        owner = self.make_app()
        workspace = Mock()
        with patch.object(app, "ConflictReviewWindow", create=True, return_value=workspace) as factory:
            owner._open_conflict_review_workspace()
        factory.assert_called_once_with(
            owner.root, owner.sqlite_catalog,
            on_change=owner._push_sqlite_catalog_capture,
            background_tasks=owner._sqlite_background_tasks,
        )
        self.assertIn(workspace, owner._conflict_review_workspaces)
        event_callback = workspace.window.bind.call_args.args[1]
        event_callback(SimpleNamespace(widget=object()))
        self.assertIn(workspace, owner._conflict_review_workspaces)
        event_callback(SimpleNamespace(widget=workspace.window))
        self.assertNotIn(workspace, owner._conflict_review_workspaces)

    def test_open_requires_catalog_and_confirmed_draft(self):
        owner = self.make_app()
        owner._sqlite_compat_override = True
        with patch.object(app, "messagebox") as messagebox, \
             patch.object(app, "ConflictReviewWindow", create=True) as factory:
            owner._open_conflict_review_workspace()
            messagebox.showinfo.assert_called_once()
            factory.assert_not_called()
            owner._sqlite_compat_override = False
            owner._confirm_detail_draft.return_value = False
            owner._open_conflict_review_workspace()
            factory.assert_not_called()

    def test_switch_notifies_workspaces_before_closing_old_catalog(self):
        owner = self.make_app()
        events = []
        old = owner.sqlite_catalog
        old.filename = "old.sqlite"
        old.close.side_effect = lambda: events.append("close")
        workspace = Mock()
        workspace.on_catalog_changed.side_effect = lambda: events.append("notify")
        owner._conflict_review_workspaces.add(workspace)
        new = Mock()
        owner._working_database_from = Mock(return_value=(Mock(), new))
        owner._cancel_sqlite_query = Mock()
        owner._stop_sqlite_background_tasks = Mock()
        owner._discard_sqlite_undo_history = Mock()
        owner._defer_sqlite_directory_cleanup = Mock()
        owner._install_working_database()
        self.assertEqual(events, ["notify", "close"])
        self.assertFalse(owner._conflict_review_workspaces)
        self.assertIs(owner.sqlite_catalog, new)

    def test_legacy_catalog_override_closes_conflict_workspaces(self):
        owner = self.make_app()
        workspace = Mock()
        owner._conflict_review_workspaces.add(workspace)
        owner._cancel_sqlite_query = Mock()
        owner.catalog = object()
        workspace.on_catalog_changed.assert_called_once_with()
        self.assertFalse(owner._conflict_review_workspaces)
        self.assertIsNone(owner._active_sqlite_catalog())


@unittest.skipIf(app.tk is None, "Tkinter is unavailable")
class ConflictReviewGuiEntrypointTests(unittest.TestCase):
    def test_workspace_button_opens_real_review_and_catalog_switch_closes_it(self):
        try:
            root = app.tk.Tk()
        except app.tk.TclError as error:
            self.skipTest(f"Tk display is unavailable: {error}")
        root.withdraw()
        with tempfile.TemporaryDirectory() as directory, patch(
            "app._workspace_preferences_path", return_value=Path(directory) / "workspace.json",
        ):
            owner = None
            try:
                owner = TextureDatabaseApp(root)
                button = next(
                    child for child in owner._texture_actions_options.winfo_children()
                    if isinstance(child, app.ttk.Button)
                    and child.cget("text") == "Review file conflicts…"
                )
                button.invoke()
                self.assertEqual(len(owner._conflict_review_workspaces), 1)
                workspace = next(iter(owner._conflict_review_workspaces))
                self.assertIs(workspace.catalog, owner.sqlite_catalog)
                self.assertIs(workspace.background_tasks, owner._sqlite_background_tasks)
                self.assertEqual(workspace.on_change, owner._push_sqlite_catalog_capture)
                owner._install_working_database()
                self.assertTrue(workspace._closed)
                self.assertFalse(owner._conflict_review_workspaces)
                button.invoke()
                workspace = next(iter(owner._conflict_review_workspaces))
                owner._cleanup_working_database()
                self.assertTrue(workspace._closed)
                self.assertFalse(owner._conflict_review_workspaces)
            finally:
                if owner is not None:
                    owner._cleanup_working_database()
                root.destroy()


if __name__ == "__main__":
    unittest.main()

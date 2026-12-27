import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from database import FileVersionSelection, SQLiteCatalog
from review_temp_cleanup import (
    STALE_SECONDS, cleanup_abandoned_reviews, cleanup_on_catalog_open,
)


class ReviewTempCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).absolute()
        self.old = time.time() - STALE_SECONDS - 60

    def selection(self):
        selection = FileVersionSelection(self.directory)
        self.addCleanup(selection.close)
        return selection

    def age(self, selection):
        os.utime(selection.filename, (self.old, self.old))
        os.utime(str(selection.filename) + ".lock", (self.old, self.old))

    def abandon(self, selection):
        selection._lease.close()
        selection._lease = None
        self.age(selection)

    def test_catalog_open_cleans_old_abandoned_review(self):
        selection = self.selection()
        self.abandon(selection)
        lease = Path(str(selection.filename) + ".lock")
        with SQLiteCatalog(self.directory / "catalog.sqlite"):
            self.assertFalse(selection.filename.exists())
            self.assertFalse(lease.exists())

    def test_old_live_review_is_preserved_across_processes(self):
        selection = self.selection()
        self.age(selection)
        subprocess.run(
            [sys.executable, "-c",
             "from pathlib import Path; from review_temp_cleanup import cleanup_abandoned_reviews;"
             " import sys; cleanup_abandoned_reviews(Path(sys.argv[1]))",
             str(self.directory)],
            check=True,
        )
        self.assertTrue(selection.filename.exists())
        with selection.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM entries").fetchone()[0], 0)

    def test_unrelated_legacy_recent_and_linked_files_are_preserved(self):
        recent = self.selection()
        self.abandon(recent)
        os.utime(recent.filename, None)
        legacy = self.directory / (".local-version-review-" + "a" * 32 + ".sqlite")
        legacy.write_text("legacy or user data")
        unrelated = self.directory / "catalog.sqlite"
        unrelated.write_text("user catalog")
        fake = self.directory / (".local-version-review-" + "b" * 32 + ".sqlite")
        fake.write_text("not a review database")
        Path(str(fake) + ".lock").write_bytes(b"PS2TDB local-version-review lease v1\n")
        for path in (legacy, fake, Path(str(fake) + ".lock")):
            os.utime(path, (self.old, self.old))
        linked = self.selection()
        self.abandon(linked)
        link = self.directory / "user-copy.sqlite"
        os.link(linked.filename, link)
        cleanup_abandoned_reviews(self.directory)
        for path in (recent.filename, legacy, unrelated, fake, linked.filename, link):
            self.assertTrue(path.exists(), path)

    def test_busy_or_sidecar_database_and_cleanup_errors_are_safe(self):
        selection = self.selection()
        self.abandon(selection)
        connection = sqlite3.connect(selection.filename)
        try:
            connection.execute("BEGIN EXCLUSIVE")
            cleanup_abandoned_reviews(self.directory)
            self.assertTrue(selection.filename.exists())
        finally:
            connection.rollback()
            connection.close()
        sidecar = Path(str(selection.filename) + "-journal")
        sidecar.write_text("do not remove")
        cleanup_abandoned_reviews(self.directory)
        self.assertTrue(selection.filename.exists())
        sidecar.unlink()
        with patch("review_temp_cleanup._cleanup_one", side_effect=PermissionError):
            cleanup_abandoned_reviews(self.directory)
        self.assertTrue(selection.filename.exists())

    def test_catalog_open_retries_after_directory_iteration_failure(self):
        selection = self.selection()
        self.abandon(selection)
        catalog = self.directory / "catalog.sqlite"
        catalog.touch()
        with patch.object(Path, "iterdir", side_effect=PermissionError):
            cleanup_on_catalog_open(str(catalog))
        self.assertTrue(selection.filename.exists())
        cleanup_on_catalog_open(str(catalog))
        self.assertFalse(selection.filename.exists())
        with patch("review_temp_cleanup.cleanup_abandoned_reviews") as cleanup:
            cleanup_on_catalog_open(str(catalog))
            cleanup.assert_not_called()

    def test_catalog_open_retries_after_candidate_failure(self):
        selection = self.selection()
        self.abandon(selection)
        catalog = self.directory / "catalog.sqlite"
        catalog.touch()
        with patch("review_temp_cleanup._cleanup_one", side_effect=PermissionError):
            cleanup_on_catalog_open(str(catalog))
        self.assertTrue(selection.filename.exists())
        cleanup_on_catalog_open(str(catalog))
        self.assertFalse(selection.filename.exists())
        self.assertFalse(Path(str(selection.filename) + ".lock").exists())

    def test_close_releases_lease_if_database_unlink_fails(self):
        selection = self.selection()
        lease = selection._lease
        lease_path = Path(str(selection.filename) + ".lock")
        original_unlink = Path.unlink
        failure = PermissionError("database is busy")

        def unlink(path, *args, **kwargs):
            if path == selection.filename:
                raise failure
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            with self.assertRaises(PermissionError) as raised:
                selection.close()
        self.assertIs(raised.exception, failure)
        self.assertTrue(selection.filename.exists())
        self.assertTrue(lease.closed)
        self.assertIsNone(selection._lease)
        self.assertFalse(lease_path.exists())
        selection.close()
        self.assertFalse(selection.filename.exists())

    def test_close_preserves_database_error_if_lease_unlink_also_fails(self):
        selection = self.selection()
        lease = selection._lease
        lease_path = Path(str(selection.filename) + ".lock")
        original_unlink = Path.unlink
        failure = PermissionError("database is busy")

        def unlink(path, *args, **kwargs):
            if path == selection.filename:
                raise failure
            if path == lease_path:
                raise PermissionError("lease is busy")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            with self.assertRaises(PermissionError) as raised:
                selection.close()
        self.assertIs(raised.exception, failure)
        self.assertTrue(lease.closed)
        self.assertIsNone(selection._lease)
        lease_path.unlink()

    def test_close_reports_lease_error_inside_an_exception_handler(self):
        selection = self.selection()
        lease_path = Path(str(selection.filename) + ".lock")
        original_unlink = Path.unlink
        failure = PermissionError("lease is busy")

        def unlink(path, *args, **kwargs):
            if path == lease_path:
                raise failure
            return original_unlink(path, *args, **kwargs)

        try:
            raise ValueError("unrelated")
        except ValueError:
            with patch.object(Path, "unlink", unlink):
                with self.assertRaises(PermissionError) as raised:
                    selection.close()
        self.assertIs(raised.exception, failure)
        lease_path.unlink()


if __name__ == "__main__":
    unittest.main()

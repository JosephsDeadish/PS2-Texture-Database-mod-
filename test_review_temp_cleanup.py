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
from review_temp_cleanup import STALE_SECONDS, cleanup_abandoned_reviews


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


if __name__ == "__main__":
    unittest.main()

import tempfile
import threading
import unittest
from pathlib import Path

from app import TextureCatalog


class StreamingScanTests(unittest.TestCase):
    def test_flat_folder_accepts_selected_serial_and_keeps_equal_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "target-a.png").write_bytes(b"identical")
            (root / "target-b.png").write_bytes(b"identical")
            records = list(TextureCatalog.scan_entries(root, "SLUS-12345"))

        self.assertEqual(len(records), 2)
        self.assertEqual({row["game_serial"] for row in records}, {"SLUS-12345"})
        self.assertEqual({row["file_name"] for row in records}, {"target-a.png", "target-b.png"})
        self.assertEqual(len({row["file_sha256"] for row in records}), 1)

    def test_conflicting_serial_is_reported_for_review(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "SLES-54321"
            root.mkdir()
            (root / "target.png").write_bytes(b"texture")
            records = list(TextureCatalog.scan_entries(root, "SLUS-12345"))

        self.assertTrue(records[0]["scan_identity_conflict"])
        self.assertEqual(records[0]["game_serial"], "SLES-54321")

    def test_cancellation_stops_before_reading_any_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "target.png").write_bytes(b"texture")
            cancelled = threading.Event()
            cancelled.set()
            records = list(TextureCatalog.scan_entries(root, "SLUS-12345", cancel_event=cancelled))
        self.assertEqual(records, [])


if __name__ == "__main__":
    unittest.main()

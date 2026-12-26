import queue
import tempfile
import unittest
from pathlib import Path

from pcsx2_monitor import (
    DirectoryMonitor,
    MonitoredDirectory,
    load_directories,
    save_directories,
)


class DirectoryMonitorTests(unittest.TestCase):
    def make_monitor(self, root: Path, **options) -> DirectoryMonitor:
        return DirectoryMonitor(
            [MonitoredDirectory(
                str(root), game_id="release-a", game_title="Example",
                game_serial="SLUS-12345", executable_crc="AB12CD34",
                region="NTSC-U", revision="1.00", classification="replacement",
            )],
            interval=0.01,
            stability_samples=2,
            **options,
        )

    def event(self, monitor: DirectoryMonitor):
        return monitor.events.get_nowait()

    def test_new_and_modified_files_are_stabilized_and_duplicate_polls_are_suppressed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            monitor = self.make_monitor(root)
            path = root / "00000000ABCDEF01.png"
            path.write_bytes(b"partial")

            self.assertEqual(monitor.poll_once(), 0)
            self.assertEqual(monitor.poll_once(), 1)
            created = self.event(monitor)
            self.assertEqual(created.kind, "created")
            self.assertEqual(created.game_id, "release-a")
            self.assertEqual(created.game_serial, "SLUS-12345")
            self.assertEqual(created.classification, "replacement")
            self.assertEqual(monitor.poll_once(), 0)

            path.write_bytes(b"complete and modified")
            self.assertEqual(monitor.poll_once(), 0)
            self.assertEqual(monitor.poll_once(), 1)
            self.assertEqual(self.event(monitor).kind, "modified")
            self.assertEqual(monitor.poll_once(), 0)

    def test_file_still_being_written_is_not_emitted_until_size_stabilizes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            monitor = self.make_monitor(root)
            path = root / "dump.png"
            path.write_bytes(b"first chunk")
            monitor.poll_once()
            path.write_bytes(b"second chunk continues writing")
            self.assertEqual(monitor.poll_once(), 0)
            path.write_bytes(b"completed file contents")
            self.assertEqual(monitor.poll_once(), 0)
            self.assertEqual(monitor.poll_once(), 1)
            self.assertEqual(self.event(monitor).kind, "created")

    def test_rename_and_removal_are_reported_without_touching_source_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old_path = root / "old.png"
            old_path.write_bytes(b"keep this source")
            monitor = self.make_monitor(root)
            monitor.poll_once()
            monitor.poll_once()
            self.assertEqual(self.event(monitor).kind, "created")

            new_path = root / "new.png"
            old_path.rename(new_path)
            monitor.poll_once()
            monitor.poll_once()
            event = self.event(monitor)
            self.assertEqual((event.kind, Path(event.old_path).name, Path(event.path).name),
                             ("renamed", "old.png", "new.png"))
            self.assertTrue(new_path.is_file())

            new_path.unlink()
            monitor.poll_once()
            self.assertEqual(self.event(monitor).kind, "removed")

    def test_bounded_queue_retries_unreported_events_during_reconciliation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            monitor = self.make_monitor(root, event_capacity=1)
            paths = [root / f"{index:04}.png" for index in range(3)]
            for path in paths:
                path.write_bytes(b"texture")
            monitor.poll_once()
            self.assertEqual(monitor.poll_once(), 1)
            self.assertEqual(monitor.events.qsize(), 1)
            self.assertGreater(monitor.dropped_events, 0)
            observed = {Path(self.event(monitor).path).name}
            while len(observed) < len(paths):
                monitor.poll_once()
                observed.add(Path(self.event(monitor).path).name)
            self.assertEqual(observed, {path.name for path in paths})
            self.assertLessEqual(monitor.events.maxsize, 1)

    def test_ignores_symlinks_and_unsupported_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            supported = root / "source.png"
            supported.write_bytes(b"texture")
            (root / "notes.txt").write_text("not a texture")
            try:
                (root / "link.png").symlink_to(supported)
            except OSError:
                pass
            monitor = self.make_monitor(root)
            monitor.poll_once()
            monitor.poll_once()
            self.assertEqual(monitor.events.qsize(), 1)
            self.assertEqual(Path(self.event(monitor).path).name, "source.png")

    def test_start_pause_resume_stop_and_reconciliation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            monitor = self.make_monitor(root)
            monitor.start()
            monitor.pause()
            self.assertTrue(monitor.paused)
            path = root / "arrived.png"
            path.write_bytes(b"texture")
            monitor.poll_once()
            self.assertEqual(monitor.events.qsize(), 0)
            monitor.resume()
            monitor.poll_once()
            monitor.poll_once()
            self.assertEqual(self.event(monitor).kind, "created")
            monitor.stop()
            self.assertFalse(monitor.running)

    def test_restart_reconciliation_rediscovers_existing_local_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "already-present.png"
            path.write_bytes(b"existing file")
            first = self.make_monitor(root)
            first.poll_once()
            first.poll_once()
            self.assertEqual(self.event(first).kind, "created")
            restarted = self.make_monitor(root)
            restarted.reconcile()
            self.assertEqual(restarted.events.qsize(), 0)
            restarted.poll_once()
            self.assertEqual(self.event(restarted).kind, "created")

    def test_large_burst_stays_bounded_and_reconciles_all_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            count = 1000
            for index in range(count):
                (root / f"{index:08}.png").write_bytes(b"synthetic")
            monitor = self.make_monitor(root, event_capacity=32)
            monitor.poll_once()
            seen = set()
            while len(seen) < count:
                monitor.poll_once()
                while True:
                    try:
                        seen.add(Path(self.event(monitor).path).name)
                    except queue.Empty:
                        break
                self.assertLessEqual(monitor.events.qsize(), 32)
            self.assertEqual(len(seen), count)

    def test_directory_settings_round_trip_and_validate_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "textures"
            root.mkdir()
            settings = Path(temporary) / "config" / "monitor.json"
            directory = MonitoredDirectory(
                str(root), game_id="release", game_title="Game",
                game_serial="slus_12345", classification="dump",
            )
            save_directories(settings, [directory])
            loaded = load_directories(settings)
            self.assertEqual(loaded[0].root, str(root.resolve()))
            self.assertEqual(loaded[0].game_serial, "SLUS-12345")
            self.assertEqual(loaded[0].classification, "dump")
            non_directory = Path(temporary) / "not-a-folder"
            non_directory.write_text("not a folder")
            with self.assertRaises(ValueError):
                MonitoredDirectory(str(non_directory)).normalized()


if __name__ == "__main__":
    unittest.main()

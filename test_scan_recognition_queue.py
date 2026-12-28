import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from scan_recognition_queue import recognize_staged_scope
from scan_staging import ScanStagingStore


class ScanRecognitionQueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.filename = self.root / "staging.sqlite"
        self.writer = ScanStagingStore(self.filename, create=True)
        self.addCleanup(self.writer.close)

    def records(self, start, count, folder="Characters/Sly", serial="SLUS-11111"):
        return [{
            "id": str(index), "game": "Game", "game_serial": serial,
            "pcsx2_identifier": str(index), "pcsx2_identifier_explicit": True,
            "file_name": f"{index}.png", "path": str(self.root / folder / f"{index}.png"),
        } for index in range(start, start + count)]

    def test_scoped_batches_snapshot_and_keep_decisions(self):
        self.writer.append_batch(self.records(0, 130), folder_root=self.root)
        self.writer.append_batch(
            self.records(130, 10, "Other", "SLUS-22222"), folder_root=self.root,
        )
        identity = ScanStagingStore.read_records_keyset(
            self.filename, limit=1,
        )[0]["game_identity"]
        counts = []
        added = False

        def inspect(_catalog, rows, **kwargs):
            nonlocal added
            counts.append(len(rows))
            self.assertLessEqual(len(rows), 20)
            self.assertTrue(kwargs["include_lod"])
            if not added:
                added = True
                self.writer.append_batch(self.records(1000, 3), folder_root=self.root)
            return [{
                "sequence": row["sequence"], "status": "new_target",
                "image_content_suggestions": [{
                    "category_id": "builtin:characters",
                    "status": "suggested",
                    "visual_matches": [{
                        "texture_id": "confirmed-example",
                        "perceptual_distance": 8,
                        "normalized_rgb_difference": 0.257,
                        "color_histogram_distance": 0.0,
                    }],
                }],
            } for row in rows]

        progress = []
        with patch("scan_recognition_queue.inspect_catalog_evidence", side_effect=inspect):
            result = recognize_staged_scope(
                self.filename, "catalog.sqlite", folder_path="Characters",
                game_identity=identity, batch_size=20,
                progress_callback=lambda done, total: progress.append((done, total)),
            )
        self.assertEqual(result["processed"], 130)
        self.assertEqual(result["total"], 130)
        self.assertEqual(result["stored"], 130)
        self.assertEqual(sum(counts), 130)
        self.assertEqual(progress[-1], (130, 130))
        first = ScanStagingStore.read_suggestions_keyset(self.filename, limit=1)[0]
        self.assertEqual(
            first["suggestion"]["image_content_suggestions"][0]["visual_matches"][0],
            {
                "texture_id": "confirmed-example",
                "perceptual_distance": 8,
                "normalized_rgb_difference": 0.257,
                "color_histogram_distance": 0.0,
            },
        )
        self.assertTrue(self.writer.decide_suggestion(
            first["sequence"], record_signature=first["record_signature"],
            evidence_signature=first["evidence_signature"], action="reject",
        ))
        with patch("scan_recognition_queue.inspect_catalog_evidence", side_effect=inspect):
            again = recognize_staged_scope(
                self.filename, "catalog.sqlite", folder_path="Characters",
                game_identity=identity, batch_size=20,
            )
        self.assertEqual(again["skipped"], 1)
        self.assertEqual(again["skip_reasons"], {"decided": 1})
        self.assertEqual(
            ScanStagingStore.read_suggestions_keyset(self.filename, limit=1)[0]["status"],
            "rejected",
        )

    def test_changed_evidence_is_reported_without_replacing_it(self):
        self.writer.append_batch(self.records(0, 1), folder_root=self.root)
        staged = ScanStagingStore.read_records_keyset(self.filename, limit=1)[0]
        self.writer.save_suggestions([{
            "sequence": staged["sequence"],
            "record_signature": staged["record_signature"],
            "expected_evidence_signature": None,
            "suggestion": {"status": "original"},
        }])
        original = ScanStagingStore.read_suggestions_keyset(self.filename, limit=1)[0]

        def inspect(_catalog, rows, **_kwargs):
            self.writer.save_suggestions([{
                "sequence": staged["sequence"],
                "record_signature": staged["record_signature"],
                "expected_evidence_signature": original["evidence_signature"],
                "suggestion": {"status": "newer"},
            }])
            return [{"sequence": rows[0]["sequence"], "status": "outdated"}]

        with patch("scan_recognition_queue.inspect_catalog_evidence", side_effect=inspect):
            result = recognize_staged_scope(self.filename, "catalog.sqlite")

        self.assertEqual(result["stored"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["skip_reasons"], {"stale_evidence": 1})
        saved = ScanStagingStore.read_suggestions_keyset(self.filename, limit=1)[0]
        self.assertEqual(saved["suggestion"]["status"], "newer")

    def test_cancellation_stops_between_batches(self):
        self.writer.append_batch(self.records(0, 100), folder_root=self.root)
        cancel = threading.Event()

        def inspect(_catalog, rows, **_kwargs):
            return [{"sequence": row["sequence"]} for row in rows]

        def progress(done, _total):
            if done:
                cancel.set()

        with patch("scan_recognition_queue.inspect_catalog_evidence", side_effect=inspect):
            result = recognize_staged_scope(
                self.filename, "catalog.sqlite", batch_size=10,
                cancel_event=cancel, progress_callback=progress,
            )
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["processed"], 10)
        self.assertEqual(len(ScanStagingStore.read_suggestions_keyset(
            self.filename, limit=100,
        )), 10)

    def test_folder_hierarchy_hints_are_retained_with_recognition(self):
        record = self.records(0, 1)[0]
        record["folder"] = "Characters/Sly/Portraits/Head"
        self.writer.append_batch([record], folder_root=self.root)
        staged = ScanStagingStore.read_records_keyset(self.filename, limit=1)[0]
        self.assertTrue(staged["folder_suggestions"])

        def inspect(_catalog, rows, **_kwargs):
            return [{
                "sequence": row["sequence"], "status": "new_target",
                "image_content_status": "no_candidates",
            } for row in rows]

        with patch("scan_recognition_queue.inspect_catalog_evidence", side_effect=inspect):
            result = recognize_staged_scope(self.filename, "catalog.sqlite")

        saved = ScanStagingStore.read_suggestions_keyset(self.filename, limit=1)[0]
        self.assertEqual(result["stored"], 1)
        self.assertEqual(
            saved["suggestion"]["folder_suggestions"], staged["folder_suggestions"],
        )

    def test_large_scope_stays_in_bounded_batches(self):
        self.writer.append_batch(self.records(0, 5000), folder_root=self.root)
        sizes = []

        def inspect(_catalog, rows, **_kwargs):
            sizes.append(len(rows))
            return [{"sequence": row["sequence"]} for row in rows]

        with patch("scan_recognition_queue.inspect_catalog_evidence", side_effect=inspect):
            result = recognize_staged_scope(
                self.filename, "catalog.sqlite", batch_size=100,
            )
        self.assertEqual(result["processed"], 5000)
        self.assertEqual(len(sizes), 50)
        self.assertEqual(max(sizes), 100)

    def test_source_proposal_requires_exact_known_target(self):
        records = self.records(0, 3, "replacements/backups")
        for record in records:
            record["source_kind"] = "replacement"
        self.writer.append_batch(records, folder_root=self.root)

        def inspect(_catalog, rows, **_kwargs):
            return [{
                "sequence": row["sequence"],
                "status": "new_target" if index == 1 else "known_target",
                "release_id": "release",
                "textures": [] if index == 1 else [{"texture_id": "exact"}],
                "image_content_status": "stale_scan_hash" if index == 2 else "no_candidates",
            } for index, row in enumerate(rows)]

        with patch("scan_recognition_queue.inspect_catalog_evidence", side_effect=inspect):
            recognize_staged_scope(self.filename, "catalog.sqlite")
        first, second, third = ScanStagingStore.read_suggestions_keyset(self.filename)
        self.assertEqual(first["suggestion"]["source_proposal"], {
            "texture_id": "exact", "classification": "replacement",
            "dump_organization": "unknown", "replacement_location": "backup",
        })
        self.assertNotIn("source_proposal", second["suggestion"])
        self.assertNotIn("source_proposal", third["suggestion"])

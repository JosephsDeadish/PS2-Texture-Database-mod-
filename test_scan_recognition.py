import unittest
from pathlib import Path
import tempfile
import threading
import hashlib
import json
from unittest.mock import patch

from database import SCHEMA_VERSION, ScanCancelled, SQLiteCatalog
from scan_staging import ScanStagingStore


class SQLiteScanRecognitionTests(unittest.TestCase):
    def setUp(self):
        self.catalog = SQLiteCatalog(":memory:")
        self.addCleanup(self.catalog.close)

    def record(self, **overrides):
        record = {
            "id": "known-texture",
            "game": "Example Game",
            "game_serial": "SLUS-12345",
            "executable_crc": "AB12CD34",
            "region": "NTSC-U",
            "revision": "1.01",
            "path": "",
            "file_name": "000000000000ABCD.png",
            "pcsx2_identifier": "000000000000ABCD",
            "pcsx2_identifier_explicit": True,
            "file_sha256": "a" * 64,
            "decoded_pixel_hash": "b" * 64,
            "rgb_hash": "c" * 64,
            "alpha_hash": "d" * 64,
            "perceptual_hash": "e" * 16,
            "description": "Catalog description",
            "tags": ["confirmed"],
            "metadata": {"source": "community"},
            "related": [],
        }
        record.update(overrides)
        return record

    def test_existing_game_title_does_not_load_serial_database_for_conflict_check(self):
        game = {
            "id": "game-id",
            "title": "Example Game",
            "disc_serial": "SLUS-12345",
        }
        with patch(
            "game_identity.known_title",
            side_effect=AssertionError("matching catalog title needs no serial lookup"),
        ):
            self.assertFalse(
                self.catalog._scan_game_title_conflicts(
                    self.record(game=" Example Game "), game
                )
            )

    def test_exact_identity_repairs_only_missing_path_and_is_undoable(self):
        existing = self.record(
            id="known-texture",
            related=[{"id": "related-texture", "relation": "same_scene"}],
        )
        related = self.record(
            id="related-texture",
            file_name="other.png",
            pcsx2_identifier="other-target",
        )
        self.catalog.import_records([existing, related])
        scanned = self.record(
            id="scanner-generated-id",
            path=str(Path(__file__).resolve()),
            file_sha256="f" * 64,
            decoded_pixel_hash="1" * 64,
            description="Scanner description must not replace catalog data",
            tags=["scanner-tag"],
            metadata={"source": "scanner"},
            related=[],
        )

        result = self.catalog.integrate_scanned_records([scanned])

        self.assertEqual((result.imported, result.recognized), (0, 1))
        self.assertEqual(result.decisions[0].action, "recognized")
        self.assertEqual(
            self.catalog.get_texture("known-texture")["path"],
            str(Path(__file__).resolve()),
        )
        stored = self.catalog.get_texture("known-texture")
        self.assertEqual(stored["description"], "Catalog description")
        self.assertEqual(stored["tags"], ["confirmed"])
        self.assertEqual(stored["metadata"], {"source": "community"})
        self.assertEqual(stored["file_sha256"], "a" * 64)
        self.assertEqual(stored["decoded_pixel_hash"], "b" * 64)
        self.assertEqual(stored["revision"], "1.01")
        self.assertEqual(stored["related"], [
            {"id": "related-texture", "relation": "same_scene"},
        ])

        self.assertEqual(self.catalog.undo_scanned_import(result.undo_token), 1)
        self.assertEqual(self.catalog.get_texture("known-texture")["path"], "")

    def test_valid_existing_path_is_never_overwritten(self):
        original_path = str(Path(__file__).resolve())
        scanned_path = str(Path(__file__).with_name("database.py").resolve())
        self.catalog.import_records([self.record(path=original_path)])

        result = self.catalog.integrate_scanned_records([
            self.record(path=scanned_path, id="different-id"),
        ])

        self.assertEqual(result.recognized, 1)
        self.assertIsNotNone(result.undo_token)
        self.assertEqual(self.catalog.get_texture("known-texture")["path"], original_path)
        self.assertEqual(len(self.catalog.file_versions("known-texture")), 2)
        self.catalog.undo_scanned_import(result.undo_token)
        self.assertEqual(len(self.catalog.file_versions("known-texture")), 1)

    def test_multiple_local_versions_are_idempotent_and_keep_target_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original_path = root / "original.png"
            replacement_path = root / "replacement.png"
            relocated_path = root / "relocated.png"
            other_game_path = root / "other-game.png"
            for path, content in (
                (original_path, b"original"),
                (replacement_path, b"replacement"),
                (other_game_path, b"same-hash-replacement"),
            ):
                path.write_bytes(content)
            original = self.record(
                path=str(original_path), source_kind="dump",
                file_sha256="1" * 64, description="Pinned target documentation",
            )
            self.catalog.import_records([original])
            scan = self.record(
                id="scan-replacement", path=str(replacement_path),
                source_kind="replacement", file_sha256="2" * 64,
                decoded_pixel_hash="3" * 64, width=512, height=256,
            )

            first = self.catalog.integrate_scanned_records([scan])
            second = self.catalog.integrate_scanned_records([
                dict(scan, id="later-scan-id", description="scanner text")
            ])

            self.assertEqual(first.recognized, 1)
            self.assertEqual(first.versions_added, 1)
            self.assertEqual(second.versions_added, 0)
            self.assertEqual(
                self.catalog.connection.execute(
                    "SELECT COUNT(*) FROM texture_file_versions"
                ).fetchone()[0],
                2,
            )
            record = self.catalog.get_texture("known-texture")
            self.assertEqual(record["description"], "Pinned target documentation")
            self.assertEqual(record["file_sha256"], "1" * 64)
            versions = self.catalog.file_versions("known-texture")
            by_path = {Path(item["local_path"]).name: item for item in versions}
            self.assertEqual(by_path["original.png"]["classification"], "original")
            self.assertEqual(by_path["replacement.png"]["classification"], "replacement")
            self.assertEqual(by_path["replacement.png"]["width"], 512)
            self.assertTrue(by_path["original.png"]["is_preferred"])

            replacement_path.rename(relocated_path)
            relocated_scan = dict(scan, id="relocated-scan", path=str(relocated_path))
            self.catalog.integrate_scanned_records([relocated_scan])
            versions = self.catalog.file_versions("known-texture")
            self.assertEqual(len(versions), 3)
            self.assertTrue(
                next(item for item in versions
                     if item["local_path"] == str(original_path))["available"]
            )
            self.assertFalse(
                next(item for item in versions
                     if item["local_path"] == str(replacement_path))["available"]
            )
            self.assertTrue(
                next(item for item in versions
                     if item["local_path"] == str(relocated_path))["available"]
            )

            other_game = self.record(
                id="same-hash-other-game",
                game_serial="SLUS-54321",
                game="Another Game",
                path=str(other_game_path),
                file_sha256="2" * 64,
                pcsx2_identifier="different-target",
                file_name="different-target.png",
            )
            self.catalog.import_records([other_game])
            self.assertEqual(len(self.catalog.file_versions("same-hash-other-game")), 1)
            self.assertEqual(len(self.catalog.file_versions("known-texture")), 3)

            preferred = next(
                item for item in versions if item["local_path"] == str(relocated_path)
            )
            self.catalog.set_preferred_file_version("known-texture", preferred["id"])
            self.assertEqual(
                self.catalog.get_texture("known-texture")["path"], str(relocated_path)
            )
            self.assertEqual(
                self.catalog.get_texture("known-texture")["file_sha256"], "1" * 64
            )
            self.assertTrue(
                next(item for item in self.catalog.file_versions("known-texture")
                     if item["id"] == preferred["id"])["is_preferred"]
            )

    def test_scan_recognizes_same_explicit_target_across_image_extensions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            png = root / "source" / "000000000000ABCD.png"
            dds = root / "organized replacement" / "000000000000ABCD.DDS"
            for path, data in ((png, b"png bytes"), (dds, b"dds bytes")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            original = self.record(
                id="same-target", file_name=png.name, path=str(png),
                file_sha256="1" * 64,
            )
            self.catalog.import_records([original])
            incoming = self.record(
                id="scan-dds", file_name=dds.name, path=str(dds),
                source_kind="replacement", file_sha256="2" * 64,
                decoded_pixel_hash="3" * 64,
            )

            result = self.catalog.integrate_scanned_records([incoming])

            self.assertEqual((result.recognized, result.imported), (1, 0))
            self.assertEqual(result.versions_added, 1)
            self.assertIsNone(self.catalog.get_texture("scan-dds"))
            versions = self.catalog.file_versions("same-target")
            self.assertEqual(
                {Path(item["local_path"]).suffix.lower() for item in versions},
                {".png", ".dds"},
            )
            self.assertEqual(self.catalog.table_count("textures"), 1)
            different_target = self.record(
                id="same-id-different-target",
                file_name="000000000000EF01.png",
                pcsx2_identifier="000000000000ABCD",
                path=str(root / "other" / "000000000000EF01.png"),
                file_sha256="4" * 64,
            )
            distinct = self.catalog.integrate_scanned_records([different_target])
            self.assertEqual(distinct.imported, 1)
            self.assertEqual(self.catalog.table_count("textures"), 2)

    def test_same_scan_target_extensions_register_one_record_and_two_versions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            records = []
            for extension, digest in ((".png", "1"), (".dds", "2")):
                path = root / extension.lstrip(".") / f"target{extension}"
                path.parent.mkdir()
                path.write_bytes(extension.encode())
                records.append(self.record(
                    id=f"scan-{extension[1:]}",
                    file_name=path.name,
                    path=str(path),
                    pcsx2_identifier="same-explicit-target",
                    file_sha256=digest * 64,
                ))

            result = self.catalog.integrate_scanned_records(records)

            self.assertEqual((result.imported, result.recognized), (1, 1))
            self.assertEqual(self.catalog.table_count("textures"), 1)
            versions = self.catalog.file_versions(result.decisions[0].texture_id)
            self.assertEqual(len(versions), 2)
            self.assertEqual(
                {Path(item["local_path"]).suffix.lower() for item in versions},
                {".png", ".dds"},
            )

    def test_find_duplicate_keeps_implicit_hash_matching_without_release_metadata(self):
        existing = self.record(
            id="implicit-target", pcsx2_identifier_explicit=False,
            file_sha256="5" * 64, executable_crc="AB12CD34",
            region="NTSC-U", revision="1.01",
        )
        self.catalog.import_records([existing])
        incoming = self.record(
            id="scanned-implicit-target",
            pcsx2_identifier_explicit=False,
            file_sha256="5" * 64,
            executable_crc="", region="", revision="",
        )

        duplicate = self.catalog.find_duplicate(incoming)

        self.assertEqual(duplicate["id"], "implicit-target")

    def test_worker_connection_scan_undo_is_visible_to_primary_connection(self):
        with tempfile.TemporaryDirectory() as temporary:
            filename = Path(temporary) / "catalog.sqlite"
            with SQLiteCatalog(filename) as primary:
                incoming = self.record(
                    id="worker-scan", path=str(Path(__file__).resolve()),
                    file_name="other.png", pcsx2_identifier="other-target",
                )
                with SQLiteCatalog(filename) as worker:
                    result = worker.integrate_scanned_records([incoming])
                self.assertEqual(primary.table_count("textures"), 1)
                self.assertTrue(result.undo_token)
                self.assertEqual(primary.undo_scanned_import(result.undo_token), 1)
                self.assertEqual(primary.table_count("textures"), 0)

    def test_replaced_content_marks_old_version_unavailable_and_undo_restores_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "same-path.png"
            path.write_bytes(b"before")
            self.catalog.import_records([
                self.record(path=str(path), file_sha256="1" * 64),
            ])
            path.write_bytes(b"after")
            result = self.catalog.integrate_scanned_records([
                self.record(
                    id="replacement-content", path=str(path),
                    file_sha256="2" * 64,
                )
            ])

            versions = self.catalog.file_versions("known-texture")
            self.assertEqual(len(versions), 2)
            self.assertFalse(
                next(item for item in versions if item["file_sha256"] == "1" * 64)[
                    "available"
                ]
            )
            self.assertFalse(
                next(item for item in versions if item["file_sha256"] == "1" * 64)[
                    "is_preferred"
                ]
            )
            self.assertTrue(
                next(item for item in versions if item["file_sha256"] == "2" * 64)[
                    "available"
                ]
            )
            self.assertEqual(self.catalog.undo_scanned_import(result.undo_token), 1)
            versions = self.catalog.file_versions("known-texture")
            self.assertEqual(len(versions), 1)
            self.assertTrue(versions[0]["available"])

    def test_review_callback_failure_rolls_back_scan_and_local_versions(self):
        incoming = self.record(
            id="callback-failure", path=str(Path(__file__).resolve()),
        )

        def fail_review(*_args):
            raise RuntimeError("injected review store failure")

        with self.assertRaisesRegex(RuntimeError, "injected review"):
            self.catalog.integrate_scanned_records(
                [incoming], review_callback=fail_review,
            )
        self.assertEqual(self.catalog.table_count("textures"), 0)
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM texture_file_versions"
            ).fetchone()[0],
            0,
        )

    def _scan_record_with_file(self, path, **overrides):
        path = Path(path)
        content = path.read_bytes()
        stat = path.stat()
        return self.record(
            path=str(path),
            file_sha256=hashlib.sha256(content).hexdigest(),
            file_size=stat.st_size,
            file_mtime_ns=stat.st_mtime_ns,
            file_ctime_ns=stat.st_ctime_ns,
            file_inode=stat.st_ino,
            source_kind="replacement",
            **overrides,
        )

    @staticmethod
    def _classification_confirmation(record, *, texture_id=None):
        return {
            "status": "confirmed",
            "correction": {
                "texture_id": texture_id or record["id"],
                "classification": "replacement",
                "dump_organization": "unknown",
                "replacement_location": "active",
            },
            "evidence": {
                "record_number": 1,
                **{
                    field: record[field]
                    for field in (
                        "game_serial", "pcsx2_identifier", "file_name",
                        "executable_crc", "region", "revision", "path",
                        "file_sha256",
                    )
                },
            },
        }

    def test_confirmed_scan_classification_is_transactional_and_undoable(self):
        self.catalog.import_records([self.record(path="")])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "scan.png"
            path.write_bytes(b"scanned replacement")
            scanned = self._scan_record_with_file(path)
            confirmation = self._classification_confirmation(scanned)

            result = self.catalog.integrate_scanned_records(
                [scanned],
                classification_decision_callback=lambda number: (
                    confirmation if number == 1 else None
                ),
            )

            self.assertEqual(result.classifications_confirmed, 1)
            version = self.catalog.file_versions("known-texture")[0]
            self.assertEqual(version["classification"], "replacement")
            self.assertEqual(version["classification_status"], "confirmed")
            self.assertEqual(version["replacement_location"], "active")
            self.assertEqual(version["classification_revision"], 1)

            self.assertEqual(self.catalog.undo_scanned_import(result.undo_token), 1)
            self.assertEqual(self.catalog.file_versions("known-texture"), [])
            self.assertEqual(self.catalog.get_texture("known-texture")["path"], "")

    def test_confirmed_classification_undo_restores_preexisting_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "known.png"
            path.write_bytes(b"same local file")
            scanned = self._scan_record_with_file(path)
            existing = dict(scanned, source_kind="dump")
            self.catalog.import_records([existing])
            confirmation = self._classification_confirmation(scanned)

            result = self.catalog.integrate_scanned_records(
                [scanned],
                classification_decision_callback=lambda _number: confirmation,
            )

            self.assertEqual(result.classifications_confirmed, 1)
            current = self.catalog.file_versions("known-texture")[0]
            self.assertEqual(current["classification_status"], "confirmed")
            self.assertEqual(current["classification_revision"], 1)
            self.assertEqual(self.catalog.undo_scanned_import(result.undo_token), 1)

            restored = self.catalog.file_versions("known-texture")[0]
            self.assertEqual(restored["source_kind"], "dump")
            self.assertEqual(restored["classification"], "original")
            self.assertEqual(restored["classification_status"], "suggested")
            self.assertEqual(restored["classification_revision"], 0)

    def test_scan_does_not_overwrite_existing_confirmed_version_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "known.png"
            path.write_bytes(b"same local file")
            scanned = self._scan_record_with_file(path)
            existing = dict(scanned, source_kind="dump")
            self.catalog.import_records([existing])
            self.catalog.connection.execute(
                """UPDATE texture_file_versions SET classification='original',
                       classification_status='confirmed',dump_organization='organized',
                       workflow_status='confirmed',classification_revision=3
                   WHERE texture_id='known-texture'"""
            )
            self.catalog.connection.commit()
            confirmation = self._classification_confirmation(scanned)

            result = self.catalog.integrate_scanned_records(
                [scanned],
                classification_decision_callback=lambda _number: confirmation,
            )

            self.assertEqual(result.classifications_confirmed, 0)
            version = self.catalog.file_versions("known-texture")[0]
            self.assertEqual(version["source_kind"], "dump")
            self.assertEqual(version["classification"], "original")
            self.assertEqual(version["classification_status"], "confirmed")
            self.assertEqual(version["dump_organization"], "organized")
            self.assertEqual(version["classification_revision"], 3)

    def test_stale_scan_bytes_do_not_confirm_classification(self):
        self.catalog.import_records([self.record(path="")])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "scan.png"
            path.write_bytes(b"original scan bytes")
            scanned = self._scan_record_with_file(path)
            confirmation = self._classification_confirmation(scanned)

            def stale_confirmation(_number):
                path.write_bytes(b"changed after confirmation")
                return confirmation

            result = self.catalog.integrate_scanned_records(
                [scanned], classification_decision_callback=stale_confirmation,
            )

            self.assertEqual(result.classifications_confirmed, 0)
            version = self.catalog.file_versions("known-texture")[0]
            self.assertNotEqual(version["classification_status"], "confirmed")
            self.assertTrue(any(
                "source bytes or file signature changed" in decision.reason
                for decision in result.decisions
            ))

    def test_source_change_after_confirmation_rolls_back_before_commit(self):
        self.catalog.import_records([self.record(path="")])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "scan.png"
            path.write_bytes(b"confirmed scan bytes")
            scanned = self._scan_record_with_file(path)
            confirmation = self._classification_confirmation(scanned)

            def change_source():
                path.write_bytes(b"changed before commit")

            with self.assertRaisesRegex(ValueError, "changed before commit"):
                self.catalog.integrate_scanned_records(
                    [scanned],
                    classification_decision_callback=lambda _number: confirmation,
                    before_commit_callback=change_source,
                )

        self.assertEqual(self.catalog.file_versions("known-texture"), [])
        self.assertEqual(self.catalog.get_texture("known-texture")["path"], "")
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM scan_undo_version_evidence"
            ).fetchone()[0],
            0,
        )

    def test_classification_target_conflict_is_not_applied(self):
        self.catalog.import_records([
            self.record(path=""),
            self.record(
                id="different-release",
                revision="2.00",
                file_name="other.png",
                pcsx2_identifier="other-target",
                path="",
            ),
        ])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "scan.png"
            path.write_bytes(b"scanned replacement")
            scanned = self._scan_record_with_file(path)
            confirmation = self._classification_confirmation(
                scanned, texture_id="different-release",
            )

            result = self.catalog.integrate_scanned_records(
                [scanned],
                classification_decision_callback=lambda _number: confirmation,
            )

            self.assertEqual(result.classifications_confirmed, 0)
            version = self.catalog.file_versions("known-texture")[0]
            self.assertNotEqual(version["classification_status"], "confirmed")
            self.assertTrue(any(
                "confirmed target does not match" in decision.reason
                for decision in result.decisions
            ))

    def test_inferred_target_identity_is_never_classified(self):
        self.catalog.import_records([self.record(path="")])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "scan.png"
            path.write_bytes(b"scanned replacement")
            scanned = self._scan_record_with_file(
                path, pcsx2_identifier_explicit=False,
            )
            confirmation = self._classification_confirmation(scanned)

            result = self.catalog.integrate_scanned_records(
                [scanned],
                classification_decision_callback=lambda _number: confirmation,
            )

            self.assertEqual(result.classifications_confirmed, 0)
            version = self.catalog.file_versions("known-texture")[0]
            self.assertNotEqual(version["classification_status"], "confirmed")

    def test_classification_callback_failure_rolls_back_everything(self):
        first_target = self.record(id="first-target", path="", file_name="first.png",
                                   pcsx2_identifier="first-target")
        second_target = self.record(id="second-target", path="", file_name="second.png",
                                    pcsx2_identifier="second-target")
        self.catalog.import_records([first_target, second_target])
        with tempfile.TemporaryDirectory() as temporary:
            first_path = Path(temporary) / "first.png"
            second_path = Path(temporary) / "second.png"
            first_path.write_bytes(b"first file")
            second_path.write_bytes(b"second file")
            first = self._scan_record_with_file(
                first_path, id="first-target", file_name="first.png",
                pcsx2_identifier="first-target",
            )
            second = self._scan_record_with_file(
                second_path, id="second-target", file_name="second.png",
                pcsx2_identifier="second-target",
            )
            first_confirmation = self._classification_confirmation(first)

            def fail_second(number):
                if number == 1:
                    return first_confirmation
                raise RuntimeError("injected classification callback failure")

            with self.assertRaisesRegex(RuntimeError, "classification callback"):
                self.catalog.integrate_scanned_records(
                    [first, second],
                    classification_decision_callback=fail_second,
                )

        for table in (
            "texture_file_versions", "scan_undo_version_evidence", "scan_undo_added",
        ):
            self.assertEqual(
                self.catalog.connection.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0],
                0,
            )

    def test_cancellation_after_last_decision_still_rolls_back_before_commit(self):
        cancellation = threading.Event()

        def cancel_after_decision(_decision, _record, _evidence):
            cancellation.set()

        with self.assertRaises(ScanCancelled):
            self.catalog.integrate_scanned_records(
                [self.record(id="late-cancel")],
                cancel_check=cancellation,
                review_callback=cancel_after_decision,
            )
        self.assertEqual(self.catalog.table_count("textures"), 0)

    def test_archived_scan_recognition_decisions_survive_catalog_reopen(self):
        with tempfile.TemporaryDirectory(dir=".") as temporary:
            root = Path(temporary)
            staging_path = root / "staging.sqlite"
            stage = ScanStagingStore(staging_path, create=True)
            records = [
                {
                    **self.record(id=f"target-{index}", file_name=f"{index}.png"),
                    "path": str(root / f"{index}.png"),
                }
                for index in (1, 2)
            ]
            stage.append_batch(records)
            scanned = ScanStagingStore.read_records_keyset(
                staging_path, after_sequence=0, limit=2,
            )
            suggestions = [
                {"sequence": row["sequence"], "record_signature": row["record_signature"],
                 "expected_evidence_signature": None,
                 "suggestion": {
                     "status": "known_target", "source_proposal": None,
                     "image_content_suggestions": [{
                         "category_id": "builtin:characters", "confidence": 0.75,
                     }],
                     "semantic_suggestions": [{
                         "entity_name": "Sly", "entity_type": "Character",
                         "role": "Body", "usage_context": "texture",
                     }],
                 }}
                for row in scanned
            ]
            stage.save_suggestions(suggestions)
            saved = ScanStagingStore.read_suggestions_keyset(
                staging_path, after_sequence=0, limit=2,
            )
            self.assertTrue(stage.decide_suggestion(
                1,
                record_signature=saved[0]["record_signature"],
                evidence_signature=saved[0]["evidence_signature"],
                action="confirm",
            ))
            # Evidence changed after it was staged; archive it as stale history.
            stage.connection.execute(
                """UPDATE staged_records SET record_json=?
                   WHERE sequence=2""",
                (json.dumps(dict(records[1], file_name="changed.png")),),
            )
            stage.connection.commit()
            stage.close()

            database_path = root / "catalog.sqlite"
            catalog = SQLiteCatalog(database_path)
            current = ScanStagingStore.read_suggestions_keyset(
                staging_path, after_sequence=0, limit=2,
            )
            self.assertEqual([row["stale"] for row in current], [False, True])
            archived = []
            for item in current:
                archived.append({
                    **item,
                    "record_number": item["sequence"],
                    "stale": bool(item["stale"]),
                })
            scan_id = "a" * 32
            catalog.archive_scan_recognition_reviews(scan_id, archived)
            catalog.close()

            reopened = SQLiteCatalog(database_path)
            self.addCleanup(reopened.close)
            rows, total = reopened.scan_recognition_review_page(limit=10)
            self.assertEqual(total, 2)
            by_sequence = {row["sequence"]: row for row in rows}
            self.assertEqual(by_sequence[1]["status"], "confirmed")
            self.assertEqual(
                by_sequence[1]["suggestion"]["semantic_suggestions"][0]["entity_name"],
                "Sly",
            )
            self.assertTrue(by_sequence[2]["stale"])
            self.assertEqual(by_sequence[2]["status"], "suggested")
            self.assertEqual(
                reopened.scan_recognition_review_page(query="1.png")[1], 1,
            )

    def test_archived_history_scope_uses_only_current_linked_texture_release(self):
        first = self.record(id="first", revision="1.00")
        second = self.record(id="second", revision="1.01")
        self.catalog.import_records([first, second])
        first_release = self.catalog._record_by_id("first")["game_id"]
        second_release = self.catalog._record_by_id("second")["game_id"]
        self.assertNotEqual(first_release, second_release)
        archived = []
        links = (
            ("first", "recognized"), ("first", "imported"), ("second", "recognized"),
            ("", "recognized"), ("missing", "recognized"),
            ("first", "conflict"), ("first", "ambiguous"),
            ("first", "manually_linked"), ("first", ""),
        )
        for sequence, (texture_id, action) in enumerate(links, 1):
            record = self.record(id=f"scan-{sequence}", file_name=f"{sequence}.png")
            suggestion = {"status": "known_target", "release_id": first_release}
            signature = ScanStagingStore.record_signature(sequence, record)
            archived.append({
                "sequence": sequence, "record": record, "suggestion": suggestion,
                "record_signature": signature,
                "evidence_signature": ScanStagingStore.evidence_signature(signature, suggestion),
                "status": "confirmed" if sequence == 1 else "suggested",
                "texture_id": texture_id, "integration_action": action,
            })
        self.catalog.archive_scan_recognition_reviews("b" * 32, archived)
        page1, total = self.catalog.scan_recognition_review_page(
            release_id=first_release, limit=1, offset=0,
        )
        page2, _ = self.catalog.scan_recognition_review_page(
            release_id=first_release, limit=1, offset=1,
        )
        self.assertEqual(total, 2)
        self.assertEqual({row["sequence"] for row in page1 + page2}, {1, 2})
        self.assertEqual(self.catalog.scan_recognition_review_page(
            release_id=first_release, status="confirmed",
        )[1], 1)
        self.assertEqual(self.catalog.scan_recognition_review_page(
            release_id=first_release, query="2.png",
        )[1], 1)
        self.assertEqual(self.catalog.scan_recognition_review_page(
            release_id=second_release,
        )[1], 1)
        self.assertEqual(self.catalog.scan_recognition_review_page(
            release_id="unknown",
        )[1], 0)
        self.assertEqual(self.catalog.scan_recognition_review_page()[1], len(links))

    def test_v22_history_migrates_with_index_and_reader_preserves_rows(self):
        with tempfile.TemporaryDirectory(dir=".") as temporary:
            path = Path(temporary) / "catalog.sqlite"
            with SQLiteCatalog(path) as catalog:
                record = self.record(id="target")
                catalog.import_records([record])
                release_id = catalog._record_by_id("target")["game_id"]
                suggestion = {"status": "known_target"}
                signature = ScanStagingStore.record_signature(1, record)
                catalog.archive_scan_recognition_reviews("c" * 32, [{
                    "sequence": 1, "record": record, "suggestion": suggestion,
                    "record_signature": signature,
                    "evidence_signature": ScanStagingStore.evidence_signature(
                        signature, suggestion,
                    ),
                    "status": "suggested", "texture_id": "target",
                    "integration_action": "recognized",
                }])
                catalog.connection.execute("DROP INDEX scan_recognition_reviews_texture_idx")
                catalog.connection.execute("PRAGMA user_version=22")
                catalog.connection.commit()
            with SQLiteCatalog(path) as migrated:
                self.assertEqual(migrated.connection.execute(
                    "PRAGMA user_version",
                ).fetchone()[0], SCHEMA_VERSION)
                plan = migrated.connection.execute(
                    """EXPLAIN QUERY PLAN
                       SELECT r.scan_id FROM textures t
                       CROSS JOIN scan_recognition_reviews r
                       INDEXED BY scan_recognition_reviews_texture_idx
                       WHERE t.game_id=? AND r.texture_id=t.id
                         AND r.integration_action IN ('recognized','imported')""",
                    (release_id,),
                ).fetchall()
                detail = " ".join(row[3] for row in plan)
                self.assertIn("textures_game_idx", detail)
                self.assertIn("scan_recognition_reviews_texture_idx", detail)
            with SQLiteCatalog.open_reader(path) as reader:
                rows, total = reader.scan_recognition_review_page(release_id=release_id)
                self.assertEqual(total, 1)
                self.assertEqual(rows[0]["texture_id"], "target")

    def test_confirmed_staged_documentation_applies_to_new_exact_release_and_undoes(self):
        scanned = self._scan_record_with_file(
            Path(__file__).resolve(), id="new-recognition-target",
        )
        game_id = self.catalog._game_id(scanned)
        self.catalog.connection.execute(
            """INSERT INTO games(
                   id,title,disc_serial,executable_crc,region,revision
               ) VALUES(?,?,?,?,?,?)""",
            (
                game_id, scanned["game"], scanned["game_serial"],
                scanned["executable_crc"], scanned["region"], scanned["revision"],
            ),
        )
        entity_id = self.catalog.create_entity(
            "Sly", "Character", game_id=game_id, confirmation_status="confirmed",
        )
        role_id = self.catalog.add_texture_role("Body")
        folder_suggestions = [{
            "category_id": "builtin:characters",
            "entity_name": "Sly",
            "entity_type": "Character",
            "role": "Body",
            "usage_context": "Interior",
        }]
        suggestion = {
            "image_content_suggestions": [{
                "category_id": "builtin:objects", "confidence": 0.81,
            }],
            "semantic_suggestions": [],
        }
        record_signature = ScanStagingStore.record_signature(1, scanned)
        staged = {
            "sequence": 1,
            "record": scanned,
            "record_signature": record_signature,
            "evidence_signature": ScanStagingStore.evidence_signature(
                record_signature, suggestion,
            ),
            "suggestion": suggestion,
            "status": "confirmed",
            "correction": None,
            "folder_suggestions": folder_suggestions,
            "stale": False,
        }

        def apply(number, decision, record, scan_action_id):
            self.assertEqual(number, 1)
            if decision.action != "imported":
                return ""
            return self.catalog.apply_scan_recognition_decision(
                decision.texture_id, record, staged,
                scan_action_id=scan_action_id,
            )

        result = self.catalog.integrate_scanned_records(
            [scanned], recognition_decision_callback=apply,
        )
        self.assertEqual(result.imported, 1)
        categories = {
            row["category_id"]: row["confirmation_status"]
            for row in self.catalog.connection.execute(
                "SELECT category_id,confirmation_status FROM texture_categories "
                "WHERE texture_id=?",
                ("new-recognition-target",),
            )
        }
        self.assertEqual(categories, {
            "builtin:characters": "confirmed",
            "builtin:objects": "confirmed",
        })
        association = self.catalog.connection.execute(
            """SELECT entity_id,role_id,usage_context,confirmation_status
               FROM texture_entity_associations WHERE texture_id=?""",
            ("new-recognition-target",),
        ).fetchone()
        self.assertEqual(
            tuple(association),
            (entity_id, role_id, "Interior", "confirmed"),
        )
        self.assertIn("Applied 2 confirmed category", result.decisions[0].reason)
        self.assertEqual(self.catalog.undo_scanned_import(result.undo_token), 1)
        self.assertIsNone(self.catalog.get_texture("new-recognition-target"))

    def test_no_hash_only_recognition_and_distinct_targets_survive_same_hash(self):
        self.catalog.import_records([self.record()])
        implicit = self.record(
            id="implicit",
            file_name="new-implicit.png",
            pcsx2_identifier="new-implicit",
            pcsx2_identifier_explicit=False,
            file_sha256="a" * 64,
        )
        explicit_new_target = self.record(
            id="same-content-new-target",
            file_name="new-target.png",
            pcsx2_identifier="new-target",
            file_sha256="a" * 64,
            decoded_pixel_hash="b" * 64,
        )

        result = self.catalog.integrate_scanned_records([implicit, explicit_new_target])

        self.assertEqual(result.imported, 2)
        added = self.catalog.get_texture("same-content-new-target")
        self.assertIsNotNone(added)
        self.assertEqual(added["file_sha256"], "a" * 64)
        self.assertEqual(added["pcsx2_identifier"], "new-target")
        self.assertFalse(self.catalog.get_texture("implicit")["pcsx2_identifier_explicit"])
        self.assertEqual(self.catalog.table_count("textures"), 3)

    def test_release_conflict_and_ambiguity_do_not_add_duplicates(self):
        original = self.record(id="release-one")
        alternate = self.record(
            id="release-two",
            revision="2.00",
            file_name="000000000000ABCD.png",
            pcsx2_identifier="000000000000ABCD",
        )
        self.catalog.import_records([original, alternate])

        conflict = self.catalog.integrate_scanned_records([
            self.record(id="wrong-release", revision="3.00"),
        ])
        ambiguous = self.catalog.integrate_scanned_records([
            self.record(id="unknown-release", revision=""),
        ])

        self.assertEqual(conflict.conflicts, 1)
        self.assertEqual(conflict.decisions[0].action, "conflict")
        self.assertEqual(ambiguous.ambiguous, 1)
        self.assertEqual(ambiguous.decisions[0].action, "ambiguous")
        self.assertEqual(self.catalog.table_count("textures"), 2)

    def test_scan_identity_conflict_is_a_hard_stop(self):
        result = self.catalog.integrate_scanned_records([
            self.record(id="conflicted", scan_identity_conflict=True),
        ])

        self.assertEqual(result.conflicts, 1)
        self.assertEqual(result.imported, 0)
        self.assertEqual(result.recognized, 0)
        self.assertEqual(self.catalog.table_count("textures"), 0)

    def test_inferred_filename_identity_recognizes_explicit_target_without_promotion(self):
        explicit = self.record(
            id="explicit-target",
            path="",
            pcsx2_identifier_explicit=True,
        )
        self.catalog.import_records([explicit])
        inferred = self.record(
            id="scanner-inferred",
            path=str(Path(__file__).resolve()),
            pcsx2_identifier_explicit=False,
        )

        result = self.catalog.integrate_scanned_records([inferred])

        self.assertEqual(result.recognized, 1)
        self.assertEqual(result.imported, 0)
        self.assertTrue(
            self.catalog.get_texture("explicit-target")["pcsx2_identifier_explicit"]
        )

    def test_repeated_implicit_scan_recognizes_its_own_import(self):
        scanned = self.record(
            id="auto-imported",
            file_name="inferred-target.png",
            pcsx2_identifier="inferred-target",
            pcsx2_identifier_explicit=False,
            path=str(Path(__file__).resolve()),
            related=[],
        )

        first = self.catalog.integrate_scanned_records([scanned])
        second = self.catalog.integrate_scanned_records([
            dict(scanned, id="later-scan-id", description="scanner changed this")
        ])

        self.assertEqual(first.imported, 1)
        self.assertEqual(second.recognized, 1)
        stored = self.catalog.get_texture("auto-imported")
        self.assertFalse(stored["pcsx2_identifier_explicit"])
        self.assertEqual(stored["description"], "Catalog description")

    def test_selected_serial_and_explicit_target_can_add_new_record(self):
        baseline = self.record(id="baseline")
        self.catalog.import_records([baseline])
        scanned = self.record(
            id="flat-path-entry",
            game="SLUS-12345",
            game_serial="SLUS 12345",
            file_name="flat-target.png",
            pcsx2_identifier="flat-target",
            path=str(Path(__file__).resolve()),
            related=[],
        )

        result = self.catalog.integrate_scanned_records([scanned])

        self.assertEqual(result.imported, 1)
        added = self.catalog.get_texture("flat-path-entry")
        self.assertEqual(added["game_serial"], "SLUS-12345")
        self.assertEqual(added["pcsx2_identifier"], "flat-target")
        self.assertEqual(added["game"], "Example Game")
        titles = {
            row["normalized_title"] for row in self.catalog.connection.execute(
                "SELECT normalized_title FROM game_titles WHERE game_id=?",
                (added["game_id"],),
            )
        }
        self.assertNotIn("slus-12345", titles)

    def test_serial_placeholder_and_bundled_title_do_not_replace_catalog_title(self):
        self.catalog.import_records([self.record(id="serial-title")])
        match = self.catalog.integrate_scanned_records([
            self.record(id="placeholder-scan", game="SLUS-12345")
        ])
        self.assertEqual(match.recognized, 1)
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT title FROM games WHERE disc_serial='SLUS-12345'"
            ).fetchone()["title"],
            "Example Game",
        )

        bundled = self.record(
            id="community-titled-game",
            game="Community spelling",
            game_serial="SCUS-97328",
        )
        self.catalog.import_records([bundled])
        known_title = self.catalog.integrate_scanned_records([
            self.record(
                id="bundled-title-scan",
                game="Gran Turismo 4",
                game_serial="SCUS-97328",
            )
        ])
        self.assertEqual(known_title.recognized, 1)
        titles = {
            row["title"] for row in self.catalog.connection.execute(
                "SELECT title FROM games WHERE disc_serial='SCUS-97328'"
            )
        }
        self.assertEqual(titles, {"Community spelling"})

    def test_import_undo_removes_added_row_and_its_imported_relationship(self):
        self.catalog.import_records([self.record(id="existing")])
        scanned = self.record(
            id="added",
            file_name="added.png",
            pcsx2_identifier="added-target",
            folder="ScanOnly",
            related=[{"id": "existing", "relation": "same_scene"}],
        )

        result = self.catalog.integrate_scanned_records([scanned])

        self.assertEqual(result.imported, 1)
        self.assertEqual(
            self.catalog.get_texture("added")["related"],
            [{"id": "existing", "relation": "same_scene"}],
        )
        self.assertIn("ScanOnly", self.catalog.folders())
        self.assertEqual(self.catalog.undo_scanned_import(result.undo_token), 1)
        self.assertIsNone(self.catalog.get_texture("added"))
        self.assertEqual(self.catalog.get_texture("existing")["related"], [])
        self.assertNotIn("ScanOnly", self.catalog.folders())

    def test_undo_rejects_relationships_added_after_scan(self):
        self.catalog.import_records([self.record(id="existing")])
        result = self.catalog.integrate_scanned_records([
            self.record(
                id="added-later-link",
                file_name="added.png",
                pcsx2_identifier="added-target",
                related=[],
            ),
        ])
        self.catalog.connection.execute(
            """INSERT INTO texture_relationships(
                   source_texture_id,target_texture_id,relation_type
               ) VALUES('existing','added-later-link','later')"""
        )
        self.catalog.connection.commit()

        with self.assertRaisesRegex(ValueError, "Relationships changed"):
            self.catalog.undo_scanned_import(result.undo_token)
        self.assertIsNotNone(self.catalog.get_texture("added-later-link"))

    def test_cancellation_rolls_back_the_whole_scan_import(self):
        calls = 0

        def cancel_after_staging():
            nonlocal calls
            calls += 1
            return calls >= 3

        with self.assertRaises(ScanCancelled):
            self.catalog.integrate_scanned_records([
                self.record(id="cancel-a", file_name="a.png", pcsx2_identifier="target-a"),
                self.record(id="cancel-b", file_name="b.png", pcsx2_identifier="target-b"),
            ], cancel_check=cancel_after_staging)

        self.assertEqual(self.catalog.table_count("textures"), 0)

    def test_cancellation_after_integration_progress_rolls_back_all_records(self):
        cancellation = threading.Event()
        records = (
            self.record(
                id=f"background-cancel-{index}",
                file_name=f"cancel-{index}.png",
                pcsx2_identifier=f"cancel-{index}",
                path="",
            )
            for index in range(250)
        )

        def cancel_after_progress(result):
            if result.total_scanned >= 100:
                cancellation.set()

        with self.assertRaises(ScanCancelled):
            self.catalog.integrate_scanned_records(
                records,
                cancel_check=cancellation,
                progress_callback=cancel_after_progress,
            )
        self.assertEqual(self.catalog.table_count("textures"), 0)
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM scan_undo_added"
            ).fetchone()[0],
            0,
        )

    def test_scan_duplicate_target_with_release_disagreement_is_rejected(self):
        first = self.record(id="scan-a", revision="1.01")
        second = self.record(id="scan-b", revision="2.00")

        result = self.catalog.integrate_scanned_records([first, second])

        self.assertEqual(result.conflicts, 2)
        self.assertEqual(result.imported, 0)
        self.assertEqual(self.catalog.table_count("textures"), 0)

    def test_mixed_batch_uses_each_staged_filename_for_matching_and_conflict_evidence(self):
        self.catalog.import_records([
            self.record(id="existing-a", file_name="first.png", pcsx2_identifier="shared"),
            self.record(id="existing-b", file_name="second.png", pcsx2_identifier="shared"),
        ])
        reviews = {}
        result = self.catalog.integrate_scanned_records([
            self.record(id="scan-a", file_name="first.png", pcsx2_identifier="shared"),
            self.record(
                id="conflict-a", file_name="second.png",
                pcsx2_identifier="shared", revision="1.01",
            ),
            self.record(
                id="conflict-b", file_name="second.png",
                pcsx2_identifier="shared", revision="2.00",
            ),
            self.record(id="scan-new", file_name="third.png", pcsx2_identifier="shared"),
        ], review_callback=lambda decision, record, evidence: reviews.update(
            {decision.record_number: (decision, evidence)}
        ))

        self.assertEqual((result.imported, result.recognized, result.conflicts), (1, 1, 2))
        self.assertEqual(reviews[1][0].texture_id, "existing-a")
        for number in (2, 3):
            self.assertEqual(
                [item["texture_id"] for item in reviews[number][1]], ["existing-b"],
            )
        self.assertEqual(self.catalog.table_count("textures"), 3)
        self.assertIsNotNone(self.catalog.get_texture("scan-new"))

    def test_scan_duplicate_target_with_different_content_creates_local_versions(self):
        first = self.record(id="scan-a", path="/root-a/target.png")
        second = self.record(
            id="scan-b",
            path="/root-b/target.png",
            file_sha256="f" * 64,
        )

        result = self.catalog.integrate_scanned_records([first, second])

        self.assertEqual((result.imported, result.recognized, result.conflicts), (1, 1, 0))
        self.assertEqual(self.catalog.table_count("textures"), 1)
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT COUNT(*) FROM texture_file_versions WHERE texture_id='scan-a'"
            ).fetchone()[0],
            2,
        )

    def test_decision_details_are_bounded_but_counts_are_exact(self):
        records = [
            self.record(
                id=f"invalid-{index}",
                pcsx2_identifier_explicit=False,
                pcsx2_identifier="not-the-filename-stem",
            )
            for index in range(510)
        ]

        result = self.catalog.integrate_scanned_records(records)

        self.assertEqual(result.total_scanned, 510)
        self.assertEqual(result.skipped, 510)
        self.assertEqual(len(result.decisions), 500)
        self.assertEqual(result.decisions_omitted, 10)

    def test_conflict_decisions_are_prioritized_in_the_bounded_sample(self):
        records = [
            self.record(
                id=f"invalid-{index}",
                pcsx2_identifier_explicit=False,
                pcsx2_identifier="not-the-filename-stem",
            )
            for index in range(500)
        ]
        records.append(self.record(id="conflicted", scan_identity_conflict=True))

        result = self.catalog.integrate_scanned_records(records)

        self.assertEqual(result.total_scanned, 501)
        self.assertEqual(result.skipped, 500)
        self.assertEqual(result.conflicts, 1)
        self.assertEqual(len(result.decisions), 500)
        self.assertEqual(result.decisions_omitted, 1)
        self.assertEqual(result.decisions[0].action, "conflict")

    def test_missing_release_evidence_prevents_relinking_specific_catalog_release(self):
        self.catalog.import_records([self.record(id="specific-release")])
        scanned = self.record(
            id="without-release-evidence",
            path=str(Path(__file__).resolve()),
            executable_crc="",
            region="",
            revision="",
        )

        result = self.catalog.integrate_scanned_records([scanned])

        self.assertEqual(result.ambiguous, 1)
        self.assertEqual(result.imported, 0)
        self.assertEqual(self.catalog.get_texture("specific-release")["path"], "")

    def test_undo_history_can_be_discarded(self):
        result = self.catalog.integrate_scanned_records([
            self.record(id="discarded-undo"),
        ])

        self.assertEqual(result.imported, 1)
        self.assertGreater(self.catalog.discard_scanned_import_undo(result.undo_token), 0)
        with self.assertRaisesRegex(ValueError, "no remaining changes"):
            self.catalog.undo_scanned_import(result.undo_token)
        self.assertIsNotNone(self.catalog.get_texture("discarded-undo"))


if __name__ == "__main__":
    unittest.main()

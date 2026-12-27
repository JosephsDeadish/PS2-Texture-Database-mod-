import hashlib
from pathlib import Path
import queue
import sqlite3
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

try:
    import tkinter as tk
except ImportError:
    tk = None

from PIL import Image

from conflict_review import (
    MAX_FILTERED_BULK_VERSIONS, ConflictReviewStore, ConflictReviewWindow,
    _ConflictDecisionWorker, _ReviewWorker, _filename_key,
)
from database import SQLiteCatalog


class ConflictReviewTests(unittest.TestCase):
    def setUp(self):
        self.filename = Path(__file__).with_name(
            f".conflict-review-{uuid.uuid4().hex}.sqlite"
        )
        self.catalog = SQLiteCatalog(self.filename)
        self.addCleanup(self._cleanup_catalog)
        self.store = ConflictReviewStore(self.catalog)

    def _cleanup_catalog(self):
        try:
            self.catalog.close()
        except sqlite3.Error:
            pass
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.filename) + suffix).unlink(missing_ok=True)

    def add_game(self, game_id, title, *, serial="SLUS-00001", region="NTSC-U"):
        self.catalog.connection.execute(
            """INSERT INTO games(id,title,disc_serial,executable_crc,region,revision)
               VALUES(?,?,?,?,?,?)""",
            (game_id, title, serial, "A1B2C3D4", region, "1.00"),
        )

    def add_target(
        self, game_id, identifier, filename, *,
        hashes=None, explicit=True, version_count=2, target_id=None,
    ):
        target_id = target_id or f"target-{uuid.uuid4().hex}"
        self.catalog.connection.execute(
            """INSERT INTO textures(
                   id,game_id,pcsx2_filename,pcsx2_identifier,
                   pcsx2_identifier_explicit
               ) VALUES(?,?,?,?,?)""",
            (target_id, game_id, filename, identifier, int(explicit)),
        )
        for index in range(version_count):
            file_hash = "" if hashes is None else hashes[index]
            if file_hash == "auto":
                file_hash = hashlib.sha256(
                    f"{target_id}:{index}".encode()
                ).hexdigest()
            version_id = f"{target_id}-version-{index}"
            local_path = f"missing/{target_id}-{index}.png"
            self.catalog.connection.execute(
                """INSERT INTO texture_file_versions(
                       id,texture_id,local_path,local_path_key,file_sha256,
                       decoded_pixel_hash,source_kind,classification,
                       file_size,available
                   ) VALUES(?,?,?,?,?,?,?,?,?,0)""",
                (
                    version_id, target_id, local_path, local_path.casefold(),
                    file_hash, hashlib.sha256(
                        f"pixels:{target_id}:{index}".encode()
                    ).hexdigest(), "replacement", "replacement", 10,
                ),
            )
        return target_id

    def test_keyset_pages_cover_thousands_of_groups_once(self):
        self.add_game("release-main", "Bulk")
        for index in range(1200):
            self.add_target(
                "release-main", f"id-{index:04}", f"{index:04}.png",
                hashes=("auto", "auto"),
            )
        self.catalog.connection.commit()

        seen = []
        cursor = None
        page_sizes = []
        while True:
            page = self.store.page(limit=37, after=cursor, review_state="All")
            page_sizes.append(len(page["rows"]))
            seen.extend((row["game_id"], row["target"], row["filename_key"])
                        for row in page["rows"])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]

        self.assertEqual(len(seen), 1200)
        self.assertEqual(len(set(seen)), 1200)
        self.assertEqual(max(page_sizes), 37)
        self.assertEqual(page_sizes[-1], 1200 % 37)

    def test_review_center_conflict_candidates_search_page_and_skip_decisions(self):
        self.add_game("release-main", "Bulk")
        first_id = self.add_target(
            "release-main", "target-one", "first.png",
            hashes=("auto", "auto"), target_id="texture-one",
        )
        self.add_target(
            "release-main", "target-two", "second.png",
            hashes=("auto", "auto"), target_id="texture-two",
        )
        self.catalog.connection.commit()

        matches, count = ConflictReviewStore.candidates_page(
            self.catalog.connection, search="first.png", limit=1, offset=0,
        )
        self.assertEqual(count, 1)
        self.assertEqual(matches[0]["representative_id"], first_id)
        self.assertEqual(matches[0]["version_count"], 2)

        group = next(
            row for row in self.store.page(review_state="Needs review")["rows"]
            if row["target"] == "target-one"
        )
        self.store.save_decision(
            game_id=group["game_id"], target=group["target"],
            filename_key=group["filename_key"], expected_signature=group["signature"],
            decision="same-image",
        )
        remaining, remaining_count = ConflictReviewStore.candidates_page(
            self.catalog.connection, limit=10, offset=0,
        )
        self.assertEqual(remaining_count, 1)
        self.assertEqual([row["representative_id"] for row in remaining], ["texture-two"])

    def test_release_scoped_conflict_candidates_filter_before_grouping(self):
        self.add_game("release-a", "Release A")
        self.add_game("release-b", "Release B")
        for release_id, count in (("release-a", 3), ("release-b", 2)):
            for index in range(count):
                self.add_target(
                    release_id, f"target-{index}", f"{index:02}.png",
                    hashes=("auto", "auto"),
                    target_id=f"{release_id}-texture-{index}",
                )
        self.catalog.connection.commit()

        statements = []
        self.catalog.connection.set_trace_callback(statements.append)
        rows, total = ConflictReviewStore.candidates_page(
            self.catalog.connection, release_id="release-a", limit=1, offset=1,
        )
        self.catalog.connection.set_trace_callback(None)

        self.assertEqual(total, 3)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["game_id"], "release-a")
        self.assertEqual(rows[0]["target"], "target-1")
        grouped_queries = [
            sql for sql in statements
            if "WITH grouped AS" in sql and "SELECT COUNT(*) FROM reviewed" in sql
        ]
        self.assertEqual(len(grouped_queries), 1)
        grouped_query = grouped_queries[0]
        self.assertLess(
            grouped_query.index("AND g.id='release-a'"),
            grouped_query.index("GROUP BY g.id"),
        )

    def test_target_identity_includes_release_identifier_and_normalized_filename(self):
        self.add_game("release-upper", "Same game")
        self.add_game("release-lower", "same Game")
        self.add_target(
            "release-upper", "shared-id", "Texture.PNG",
            hashes=("auto", "auto"), target_id="main-a",
        )
        self.add_target(
            "release-upper", "shared-id", "texture.dds",
            hashes=("auto", "auto"), target_id="same-normalized-stem",
        )
        self.add_target(
            "release-upper", "shared-id", "different-stem.png",
            hashes=("auto", "auto"), target_id="different-stem",
        )
        self.add_target(
            "release-lower", "shared-id", "texture.png",
            hashes=("auto", "auto"), target_id="other-release",
        )
        self.add_target(
            "release-upper", "", "empty.png",
            hashes=("auto", "auto"), explicit=True, target_id="empty-id",
        )
        self.add_target(
            "release-upper", "inferred", "inferred.png",
            hashes=("auto", "auto"), explicit=False, target_id="inferred-id",
        )
        self.catalog.connection.commit()

        rows = self.store.page(limit=20, review_state="All")["rows"]
        keys = {(row["game_id"], row["target"], row["filename_key"]) for row in rows}
        self.assertEqual(len(rows), 3)
        self.assertIn(("release-upper", "shared-id", "texture"), keys)
        self.assertIn(("release-upper", "shared-id", "different-stem"), keys)
        self.assertIn(("release-lower", "shared-id", "texture"), keys)
        self.assertEqual(_filename_key(r"folder\Texture.PNG"), "texture")
        same_stem = next(row for row in rows if row["game_id"] == "release-upper"
                         and row["filename_key"] == "texture")
        versions = self.store.versions_page(
            same_stem["game_id"], same_stem["target"], same_stem["filename_key"],
        )["rows"]
        self.assertEqual(len(versions), 4)

    def test_reusable_preference_preview_apply_exception_and_undo(self):
        self.add_game("preference-release", "Preference fixture")
        for index, folder in enumerate(("characters", "characters", "terrain")):
            target_id = f"preference-{index}"
            self.add_target(
                "preference-release", f"target-{index}", f"surface-{index}.png",
                hashes=("auto", "auto"), target_id=target_id,
            )
            self.catalog.connection.execute(
                """UPDATE texture_file_versions
                   SET local_path=?,width=64,height=64,image_format='png',alpha=1
                   WHERE texture_id=?""",
                (f"mods/{folder}/surface-{index}.png", target_id),
            )
        self.catalog.connection.commit()

        pref_id = self.store.save_preference(
            "Character replacements",
            {
                "source_kind": "replacement", "classification": "replacement",
                "image_format": "png", "folder_component": "characters",
                "width": 64, "alpha": True,
            },
            decision="same-image",
        )
        target = self.store.page(search="target-0", review_state="All")["rows"][0]
        self.store.save_decision(
            game_id=target["game_id"], target=target["target"],
            filename_key=target["filename_key"],
            expected_signature=target["signature"], decision="keep-both",
        )
        first = self.store.preview_preference(pref_id, limit=1)
        self.assertEqual(first["total_count"], 2)
        self.assertEqual(first["undecided_count"], 1)
        self.assertTrue(first["has_more"])
        self.assertEqual(first["rows"][0]["saved_decision"], "keep-both")
        second = self.store.preview_preference(pref_id, limit=1, after=first["next_cursor"])
        self.assertEqual(len(second["rows"]), 1)
        self.assertEqual(second["rows"][0]["target"], "target-1")
        filename_only = self.store.save_preference(
            "Folder component is not a filename",
            {"folder_component": "surface-1"}, decision="keep-both",
        )
        self.assertEqual(self.store.preview_preference(filename_only)["total_count"], 0)

        captured = []

        def finish(_label, token):
            self.catalog.finalize_catalog_undo_capture(token)
            captured.append(token)

        self.assertEqual(self.store.apply_preference(pref_id, on_change=finish), 1)
        applied = self.store.preview_preference(pref_id, limit=10)
        decisions = {row["target"]: row["saved_decision"] for row in applied["rows"]}
        self.assertEqual(decisions, {"target-0": "keep-both", "target-1": "same-image"})
        self.assertEqual(applied["undecided_count"], 0)
        self.catalog.apply_catalog_undo_capture(captured[-1], undo=True)
        undone = self.store.preview_preference(pref_id, limit=10)
        decisions = {row["target"]: row["saved_decision"] for row in undone["rows"]}
        self.assertEqual(decisions, {"target-0": "keep-both", "target-1": None})
        self.assertEqual(undone["undecided_count"], 1)

    def test_sqlite_nocase_unicode_identity_and_standalone_version_page(self):
        self.add_game("release-main", "Unicode")
        for identifier, target_id in (("Straße", "unicode-sharp-s"),
                                      ("STRASSE", "unicode-ascii")):
            self.add_target(
                "release-main", identifier, "same.png",
                hashes=("auto", "auto"), target_id=target_id,
            )
        self.catalog.connection.commit()
        # This is deliberately the first query after construction: versions_page
        # must register its SQL filename-normalization function itself.
        versions = self.store.versions_page(
            "release-main", "Straße", "same", limit=10,
        )
        self.assertEqual(len(versions["rows"]), 2)

        rows = self.store.page(limit=10, review_state="All")["rows"]
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]["target_key"], rows[1]["target_key"])
        self.store.save_decisions(
            [{
                "game_id": row["game_id"], "target": row["target"],
                "filename_key": row["filename_key"], "signature": row["signature"],
            } for row in rows],
            decision="keep-both",
        )
        self.assertEqual(len(self.store.page(review_state="Reviewed")["rows"]), 2)

    def test_case_insensitive_keyset_sort_and_tiebreaks_have_no_gaps(self):
        for game_id, title in (
            ("release-c", "Same"), ("release-a", "same"), ("release-b", "SAME"),
        ):
            self.add_game(game_id, title)
            self.add_target(
                game_id, "one-target", "target.png", hashes=("auto", "auto"),
            )
        self.add_game("release-stems", "Stem tie")
        self.add_target(
            "release-stems", "same-id", "b-stem.png", hashes=("auto", "auto"),
        )
        self.add_target(
            "release-stems", "same-id", "a-stem.png", hashes=("auto", "auto"),
        )
        self.catalog.connection.commit()

        seen = []
        cursor = None
        while True:
            page = self.store.page(
                limit=1, after=cursor, sort="game", review_state="All",
            )
            seen.extend((row["game_id"], row["target"], row["filename_key"])
                        for row in page["rows"])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
        self.assertEqual(len(seen), 5)
        self.assertEqual(len(set(seen)), 5)

        tied = []
        cursor = None
        while True:
            page = self.store.page(
                limit=1, after=cursor, sort="target", search="same-id",
                review_state="All",
            )
            tied.extend(row["filename_key"] for row in page["rows"])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
        self.assertEqual(tied, ["a-stem", "b-stem"])

    def test_evidence_classification_and_filters(self):
        self.add_game("release-main", "Evidence")
        for target in ("bytes", "pixels", "roles", "unknown"):
            hashes = ("auto", "auto")
            if target == "unknown":
                hashes = ("", "auto")
            self.add_target(
                "release-main", target, f"{target}.png", hashes=hashes,
                target_id=f"evidence-{target}",
            )
        same_file_hash = hashlib.sha256(b"same file").hexdigest()
        self.catalog.connection.execute(
            """UPDATE texture_file_versions SET file_sha256=?
               WHERE texture_id='evidence-bytes'""",
            (same_file_hash,),
        )
        same_pixels = hashlib.sha256(b"same pixels").hexdigest()
        self.catalog.connection.execute(
            """UPDATE texture_file_versions SET decoded_pixel_hash=?
               WHERE texture_id='evidence-pixels'""",
            (same_pixels,),
        )
        self.catalog.connection.execute(
            """UPDATE texture_file_versions SET classification='original'
               WHERE id='evidence-roles-version-0'"""
        )
        self.catalog.connection.commit()

        evidence = {
            row["target"]: row["evidence"]
            for row in self.store.page(limit=10, review_state="All")["rows"]
        }
        self.assertEqual(evidence["bytes"], "Byte-identical")
        self.assertEqual(evidence["pixels"], "Pixel-identical")
        self.assertEqual(evidence["roles"], "Role disagreement")
        self.assertEqual(evidence["unknown"], "Hash unknown")
        self.assertEqual(
            [row["target"] for row in self.store.page(
                limit=10, evidence="Pixel-identical", review_state="All",
            )["rows"]],
            ["pixels"],
        )

    def test_decisions_persist_undo_and_reopen_after_stale_or_unknown_hash(self):
        self.add_game("release-main", "Review")
        target_id = self.add_target(
            "release-main", "known-id", "known.png", hashes=("auto", "auto"),
        )
        self.catalog.connection.commit()
        row = self.store.page(limit=1, review_state="All")["rows"][0]
        captures = []

        def capture(label, token):
            captures.append((label, token))
            self.catalog.finalize_catalog_undo_capture(token)

        key = self.store.save_decision(
            game_id=row["game_id"], target=row["target"],
            filename_key=row["filename_key"], expected_signature=row["signature"],
            decision="confirmed-distinct", on_change=capture,
        )
        self.assertEqual(captures[0][0], "Review local file conflict")
        self.assertEqual(len(key), 64)
        self.assertEqual(
            self.store.page(review_state="Reviewed")["rows"][0]["saved_decision"],
            "confirmed-distinct",
        )
        self.catalog.apply_catalog_undo_capture(captures[0][1], undo=True)
        self.assertEqual(self.store.page(review_state="Reviewed")["rows"], [])

        row = self.store.page(limit=1, review_state="All")["rows"][0]
        self.store.save_decision(
            game_id=row["game_id"], target=row["target"],
            filename_key=row["filename_key"], expected_signature=row["signature"],
            decision="keep-both",
        )
        version_id = f"{target_id}-version-1"
        self.catalog.connection.execute(
            "UPDATE texture_file_versions SET file_sha256=? WHERE id=?",
            (hashlib.sha256(b"modified source").hexdigest(), version_id),
        )
        self.catalog.connection.commit()
        changed = self.store.page(limit=1, review_state="All")["rows"][0]
        self.assertNotEqual(changed["signature"], row["signature"])
        self.assertIsNone(changed["saved_decision"])
        with self.assertRaisesRegex(ValueError, "changed"):
            self.store.save_decision(
                game_id=changed["game_id"], target=changed["target"],
                filename_key=changed["filename_key"],
                expected_signature=row["signature"], decision="same-image",
            )
        self.catalog.connection.execute(
            "UPDATE texture_file_versions SET file_sha256='' WHERE id=?",
            (version_id,),
        )
        self.catalog.connection.commit()
        unknown = self.store.page(limit=1, review_state="All")["rows"][0]
        self.assertEqual(unknown["evidence"], "Hash unknown")
        self.assertIsNone(unknown["signature"])
        self.assertFalse(unknown["can_decide"])
        with self.assertRaisesRegex(ValueError, "known file hashes"):
            self.store.save_decision(
                game_id=unknown["game_id"], target=unknown["target"],
                filename_key=unknown["filename_key"], expected_signature="",
                decision="same-image",
            )

    def test_decisions_survive_catalog_close_and_reopen(self):
        self.add_game("release-main", "Persistent")
        self.add_target(
            "release-main", "target", "target.png", hashes=("auto", "auto"),
        )
        self.catalog.connection.commit()
        row = self.store.page(limit=1, review_state="All")["rows"][0]
        self.store.save_decision(
            game_id=row["game_id"], target=row["target"],
            filename_key=row["filename_key"], expected_signature=row["signature"],
            decision="same-image",
        )
        backup = self.filename.with_name(self.filename.stem + "-backup.sqlite")
        self.addCleanup(
            lambda: [
                Path(str(backup) + suffix).unlink(missing_ok=True)
                for suffix in ("", "-wal", "-shm")
            ]
        )
        self.catalog.backup_to(backup)
        self.catalog.close()
        self.catalog = SQLiteCatalog(self.filename)
        self.store = ConflictReviewStore(self.catalog)
        page = self.store.page(review_state="Reviewed")
        self.assertEqual(page["rows"][0]["saved_decision"], "same-image")
        columns = {
            row["name"] for row in self.catalog.connection.execute(
                "PRAGMA table_info(local_conflict_review_decisions)"
            )
        }
        self.assertNotIn("local_path", columns)
        self.assertNotIn("path", columns)
        backup_catalog = SQLiteCatalog(backup)
        self.assertEqual(
            ConflictReviewStore(backup_catalog).page(review_state="Reviewed")["rows"][0][
                "saved_decision"
            ],
            "same-image",
        )
        backup_catalog.close()

    def test_bulk_decisions_are_atomic_and_undoable(self):
        self.add_game("release-main", "Bulk decisions")
        self.add_target("release-main", "target-a", "a.png", hashes=("auto", "auto"))
        self.add_target("release-main", "target-b", "b.png", hashes=("auto", "auto"))
        self.catalog.connection.commit()
        groups = self.store.page(limit=5, review_state="All")["rows"]
        self.assertEqual(len(groups), 2)
        captures = []
        self.store.save_decisions(
            [{
                "game_id": row["game_id"], "target": row["target"],
                "filename_key": row["filename_key"], "signature": row["signature"],
            } for row in groups],
            decision="keep-both",
            on_change=lambda _label, capture_token: (
                captures.append(capture_token),
                self.catalog.finalize_catalog_undo_capture(capture_token),
            ),
        )
        self.assertEqual(len(self.store.page(review_state="Reviewed")["rows"]), 2)
        self.catalog.apply_catalog_undo_capture(captures[0], undo=True)

    def test_background_filtered_decision_streams_undo_and_rechecks_hashes(self):
        self.add_game("release-main", "Bulk background")
        self.add_target("release-main", "target-a", "a.png", hashes=("auto", "auto"))
        self.add_target("release-main", "target-b", "b.png", hashes=("auto", "auto"))
        self.catalog.connection.commit()
        self.store.page(limit=10, review_state="All")
        groups = self.store.filtered_snapshot(
            limit=10, review_state="Needs review",
        )["groups"]
        self.assertEqual(len(groups), 2)

        self.catalog._ensure_catalog_undo_capture()
        parent_token = self.catalog.create_catalog_undo_capture()
        worker = _ConflictDecisionWorker(
            str(self.filename), groups, "keep-both",
        )
        worker.parent_token = parent_token
        worker.start()
        completed = None
        while completed is None:
            message = worker.messages.get(timeout=10)
            if message[0] == "capture":
                self.catalog.connection.executemany(
                    """INSERT INTO temp.gui_catalog_undo_rows(
                           token,table_name,key_json,before_json,after_json
                       ) VALUES(?,?,?,?,?)""",
                    ((parent_token, *row) for row in message[2]),
                )
                self.catalog.connection.commit()
            elif message[0] == "prepared":
                worker.ready.set()
            else:
                completed = message
        worker.thread.join(timeout=10)
        self.assertFalse(worker.thread.is_alive())
        self.assertIsNone(completed[3])
        self.assertEqual(
            {row["saved_decision"] for row in self.store.page(
                limit=10, review_state="Reviewed",
            )["rows"]},
            {"keep-both"},
        )
        self.assertGreater(self.catalog.finalize_catalog_undo_capture(parent_token), 0)
        self.catalog.apply_catalog_undo_capture(parent_token, undo=True)
        self.assertEqual(
            self.store.page(limit=10, review_state="Needs review")["total_count"], 2,
        )

        stale = self.store.filtered_snapshot(
            limit=10, review_state="Needs review",
        )
        target = stale["groups"][0]
        self.catalog.connection.execute(
            """UPDATE texture_file_versions SET file_sha256=?
               WHERE id=(SELECT v.id FROM texture_file_versions v
                         JOIN textures t ON t.id=v.texture_id
                         WHERE t.game_id=? AND t.pcsx2_identifier=? COLLATE NOCASE
                           AND conflict_review_filename_key(t.pcsx2_filename)=?
                         ORDER BY v.id LIMIT 1)""",
            (
                hashlib.sha256(b"changed").hexdigest(), target["game_id"],
                target["target"], target["filename_key"],
            ),
        )
        self.catalog.connection.commit()
        worker = _ConflictDecisionWorker(
            str(self.filename), stale["groups"], "same-image",
        )
        worker.parent_token = self.catalog.create_catalog_undo_capture()
        worker.start()
        result = None
        while result is None:
            message = worker.messages.get(timeout=10)
            if message[0] == "prepared":
                worker.ready.set()
            elif message[0] == "done":
                result = message
        worker.thread.join(timeout=10)
        self.assertIsInstance(result[3], ValueError)
        self.catalog.discard_catalog_undo_capture(worker.parent_token)
        self.assertEqual(
            self.store.page(limit=10, review_state="Needs review")["total_count"], 2,
        )

    def test_background_filtered_decision_cancellation_rolls_back_after_capture(self):
        self.add_game("release-main", "Bulk cancellation")
        self.add_target("release-main", "target-a", "a.png", hashes=("auto", "auto"))
        self.catalog.connection.commit()
        self.store.page(limit=10, review_state="All")
        groups = self.store.filtered_snapshot(
            limit=10, review_state="Needs review",
        )["groups"]
        self.catalog._ensure_catalog_undo_capture()
        parent_token = self.catalog.create_catalog_undo_capture()
        worker = _ConflictDecisionWorker(
            str(self.filename), groups, "confirmed-distinct",
        )
        worker.parent_token = parent_token
        worker.start()
        completed = None
        captures = 0
        while completed is None:
            message = worker.messages.get(timeout=10)
            if message[0] == "capture":
                captures += len(message[2])
                self.catalog.connection.executemany(
                    """INSERT INTO temp.gui_catalog_undo_rows(
                           token,table_name,key_json,before_json,after_json
                       ) VALUES(?,?,?,?,?)""",
                    ((parent_token, *row) for row in message[2]),
                )
                self.catalog.connection.commit()
            elif message[0] == "prepared":
                worker.stop()
                worker.ready.set()
            else:
                completed = message
        worker.thread.join(timeout=10)
        self.assertFalse(worker.thread.is_alive())
        self.assertGreater(captures, 0)
        self.assertIsInstance(completed[3], InterruptedError)
        self.catalog.discard_catalog_undo_capture(parent_token)
        self.assertEqual(
            self.store.page(limit=10, review_state="Needs review")["total_count"], 1,
        )

    def test_filtered_snapshot_is_bounded_and_worker_returns_read_only_snapshot(self):
        self.add_game("release-main", "Filtered snapshot")
        for index in range(3):
            self.add_target(
                "release-main", f"target-{index}", f"{index}.png",
                hashes=("auto",) * (
                    MAX_FILTERED_BULK_VERSIONS + 1 if index == 2 else 2
                ),
                version_count=MAX_FILTERED_BULK_VERSIONS + 1 if index == 2 else 2,
            )
        self.catalog.connection.commit()
        self.store.page(limit=2, review_state="All")
        dirty_before = self.catalog.connection.execute(
            "SELECT count(*) FROM local_conflict_review_dirty"
        ).fetchone()[0]

        snapshot = self.store.filtered_snapshot(
            limit=2, review_state="All", search="target-",
        )
        self.assertEqual(snapshot["candidate_count"], 2)
        self.assertEqual(snapshot["actionable_count"], 2)
        self.assertEqual(snapshot["unknown_signature_count"], 0)
        self.assertEqual(snapshot["oversized_count"], 0)
        self.assertTrue(snapshot["has_more"])
        self.assertEqual(len(snapshot["groups"]), 2)
        self.assertTrue(all(row["target"].startswith("target-") for row in snapshot["groups"]))
        self.assertFalse(self.catalog.connection.in_transaction)
        self.assertEqual(
            self.catalog.connection.execute(
                "SELECT count(*) FROM local_conflict_review_dirty"
            ).fetchone()[0],
            dirty_before,
        )
        full_bounded_page = self.store.filtered_snapshot(
            limit=10, review_state="All", search="target-",
        )
        self.assertEqual(full_bounded_page["candidate_count"], 3)
        self.assertEqual(full_bounded_page["actionable_count"], 2)
        self.assertEqual(full_bounded_page["oversized_count"], 1)
        self.assertEqual(full_bounded_page["unknown_signature_count"], 0)
        oversized = next(
            row for row in self.store.page(limit=10, review_state="All")["rows"]
            if row["target"] == "target-2"
        )
        with self.assertRaisesRegex(ValueError, "per-group version limit"):
            self.store.save_decisions(
                [{
                    "game_id": oversized["game_id"], "target": oversized["target"],
                    "filename_key": oversized["filename_key"],
                    "signature": oversized["signature"],
                }],
                decision="keep-both",
                require_undecided=True,
            )

        results = queue.Queue()
        worker = _ReviewWorker(
            str(self.filename), "filtered_snapshot",
            {"limit": 2, "review_state": "All", "search": "target-"},
        )
        worker.start(results, 7)
        worker.thread.join(timeout=5)
        self.assertFalse(worker.thread.is_alive())
        generation, result, error = results.get_nowait()
        self.assertEqual(generation, 7)
        self.assertIsNone(error)
        self.assertEqual(result["_conflict_operation"], "filtered_snapshot")
        self.assertEqual(result["arguments"]["limit"], 2)
        self.assertTrue(result["payload"]["has_more"])
        expected_revision = (
            int(self.catalog.connection.execute("PRAGMA data_version").fetchone()[0]),
            int(self.catalog.connection.total_changes),
        )
        selected = result["payload"]["groups"][0]
        self.store.save_decisions(
            [{
                "game_id": selected["game_id"], "target": selected["target"],
                "filename_key": selected["filename_key"],
                "signature": selected["signature"],
            }],
            decision="keep-both",
            require_undecided=True,
            expected_revision=expected_revision,
        )
        self.assertEqual(
            self.store.page(limit=5, review_state="Reviewed")["total_count"], 1,
        )

    def test_stale_filtered_decision_rolls_back_all_targets(self):
        self.add_game("release-main", "Stale filtered decision")
        self.add_target(
            "release-main", "target-a", "a.png", hashes=("auto", "auto"),
        )
        self.add_target(
            "release-main", "target-b", "b.png", hashes=("auto", "auto"),
        )
        self.catalog.connection.commit()
        snapshot_groups = self.store.page(
            limit=10, review_state="Needs review",
        )["rows"]
        self.assertEqual(len(snapshot_groups), 2)
        newly_decided = next(row for row in snapshot_groups if row["target"] == "target-b")
        self.store.save_decision(
            game_id=newly_decided["game_id"], target=newly_decided["target"],
            filename_key=newly_decided["filename_key"],
            expected_signature=newly_decided["signature"], decision="same-image",
        )
        changed = []

        with self.assertRaisesRegex(ValueError, "already reviewed"):
            self.store.save_decisions(
                [{
                    "game_id": row["game_id"], "target": row["target"],
                    "filename_key": row["filename_key"], "signature": row["signature"],
                } for row in snapshot_groups],
                decision="keep-both",
                require_undecided=True,
                on_change=lambda label, token: changed.append((label, token)),
            )

        decisions = {
            row["target"]: row["saved_decision"]
            for row in self.store.page(limit=10, review_state="All")["rows"]
        }
        self.assertEqual(decisions, {"target-b": "same-image", "target-a": None})
        self.assertEqual(changed, [])

    def test_selected_group_decision_can_still_replace_prior_decision(self):
        self.add_game("release-main", "Selected decision replacement")
        self.add_target(
            "release-main", "target-a", "a.png", hashes=("auto", "auto"),
        )
        self.catalog.connection.commit()
        row = self.store.page(limit=1, review_state="Needs review")["rows"][0]
        self.store.save_decision(
            game_id=row["game_id"], target=row["target"],
            filename_key=row["filename_key"], expected_signature=row["signature"],
            decision="same-image",
        )

        self.store.save_decision(
            game_id=row["game_id"], target=row["target"],
            filename_key=row["filename_key"], expected_signature=row["signature"],
            decision="keep-both",
        )

        reviewed = self.store.page(limit=1, review_state="Reviewed")["rows"][0]
        self.assertEqual(reviewed["saved_decision"], "keep-both")

    def test_filtered_apply_aborts_when_catalog_revision_changes_before_transaction(self):
        self.add_game("release-main", "Scope revision")
        self.add_target(
            "release-main", "target-a", "a.png", hashes=("auto", "auto"),
        )
        self.catalog.connection.commit()
        row = self.store.page(limit=1, review_state="Needs review")["rows"][0]
        expected_revision = (
            int(self.catalog.connection.execute("PRAGMA data_version").fetchone()[0]),
            int(self.catalog.connection.total_changes),
        )

        other = SQLiteCatalog(self.filename)
        try:
            other.connection.execute(
                "UPDATE games SET title='Changed search scope' WHERE id='release-main'"
            )
            other.connection.commit()
        finally:
            other.close()

        with self.assertRaisesRegex(ValueError, "catalog changed"):
            self.store.save_decisions(
                [{
                    "game_id": row["game_id"], "target": row["target"],
                    "filename_key": row["filename_key"], "signature": row["signature"],
                }],
                decision="keep-both",
                require_undecided=True,
                expected_revision=expected_revision,
            )

        self.assertEqual(
            self.store.page(limit=1, review_state="All")["rows"][0]["saved_decision"],
            None,
        )

    def test_filtered_apply_detects_same_connection_scope_change(self):
        self.add_game("release-main", "Same connection scope")
        self.add_target(
            "release-main", "target-a", "a.png", hashes=("auto", "auto"),
        )
        self.catalog.connection.commit()
        row = self.store.page(limit=1, review_state="Needs review")["rows"][0]
        expected_revision = (
            int(self.catalog.connection.execute("PRAGMA data_version").fetchone()[0]),
            int(self.catalog.connection.total_changes),
        )
        self.catalog.connection.execute(
            "UPDATE games SET title='Updated local scope' WHERE id='release-main'"
        )
        self.catalog.connection.commit()

        with self.assertRaisesRegex(ValueError, "catalog changed"):
            self.store.save_decisions(
                [{
                    "game_id": row["game_id"], "target": row["target"],
                    "filename_key": row["filename_key"], "signature": row["signature"],
                }],
                decision="keep-both",
                require_undecided=True,
                expected_revision=expected_revision,
            )

        self.assertEqual(
            self.store.page(limit=1, review_state="All")["rows"][0]["saved_decision"],
            None,
        )

    def test_filtered_snapshot_cancel_and_closed_window_do_not_write(self):
        status_messages = []
        applied = []

        class Variable:
            def __init__(self, value):
                self.value = value
            def get(self):
                return self.value

        window = object.__new__(ConflictReviewWindow)
        window._closed = False
        window._page_loading = False
        window._bulk_snapshot_pending = True
        window._bulk_snapshot_revision = (
            int(self.catalog.connection.execute("PRAGMA data_version").fetchone()[0]),
            int(self.catalog.connection.total_changes),
        )
        window.catalog = self.catalog
        window.store = SimpleNamespace(
            connection=self.catalog.connection,
            save_decisions=lambda *args, **kwargs: applied.append((args, kwargs)),
        )
        window.search = Variable("")
        window.release = Variable("")
        window.evidence = Variable("All evidence")
        window.review_state = Variable("Needs review")
        window.sort = Variable("game")
        window.descending = Variable(False)
        window.decision = Variable("Keep both")
        window.filtered_button = SimpleNamespace(configure=lambda **_kwargs: None)
        window.status = SimpleNamespace(set=status_messages.append)
        window.window = object()
        arguments = window._filtered_snapshot_arguments()
        result = {
            "_conflict_operation": "filtered_snapshot",
            "arguments": arguments,
            "payload": {
                "groups": [{
                    "can_decide": True, "saved_decision": None, "version_count": 2,
                }],
                "candidate_count": 1, "actionable_count": 1,
                "unknown_signature_count": 0, "oversized_count": 0,
                "limit": arguments["limit"],
                "has_more": False,
            },
        }
        with patch("conflict_review.messagebox.askyesno", return_value=False):
            window._display_filtered_snapshot(result)
        self.assertEqual(applied, [])
        self.assertIn("cancelled", status_messages[-1])

        window.review_state.value = "Reviewed"
        window._bulk_snapshot_revision = (
            int(self.catalog.connection.execute("PRAGMA data_version").fetchone()[0]),
            int(self.catalog.connection.total_changes),
        )
        reviewed_result = {
            "arguments": window._filtered_snapshot_arguments(),
            "payload": {
                "groups": [], "candidate_count": 0, "actionable_count": 0,
                "unknown_signature_count": 0, "oversized_count": 0,
                "limit": arguments["limit"], "has_more": False,
            },
        }
        with patch("conflict_review.messagebox.askyesno") as confirm:
            window._display_filtered_snapshot(reviewed_result)
        confirm.assert_not_called()
        self.assertIn("only to undecided groups", status_messages[-1])
        self.assertEqual(applied, [])

        window._closed = True
        window._bulk_snapshot_pending = True
        window._display_filtered_snapshot(result)
        self.assertEqual(applied, [])

    def test_close_waits_for_filtered_decision_before_discarding_undo(self):
        stopped = []
        withdrawn = []
        scheduled = []
        registered = []
        discarded = []
        worker = SimpleNamespace(
            parent_token="pending-capture",
            stop=lambda: stopped.append(True),
            cancel=threading.Event(),
            messages=queue.Queue(),
            progress=queue.Queue(),
            groups=[{}],
            decision="keep-both",
            error=None,
        )
        window = object.__new__(ConflictReviewWindow)
        window._closed = False
        window._close_requested = False
        window._bulk_decision_worker = worker
        window._preference_window = None
        window._poll_after = None
        window._comparisons = []
        window._workers = []
        window._pending_worker = None
        window._generation = 0
        window._bulk_snapshot_pending = True
        window._bulk_snapshot_revision = (1, 1)
        window._bulk_imported_undo_rows = 0
        window._bulk_writer_revision = (1, 1)
        window._bulk_apply_arguments = {}
        window.cancel_bulk_button = SimpleNamespace(configure=lambda **_kwargs: None)
        window.status = SimpleNamespace(set=lambda _message: None)
        window.on_change = lambda label, token: registered.append((label, token))
        window._update_filtered_button = lambda: None
        window._update_decision_button = lambda: None
        window._request_page = lambda **_kwargs: self.fail("closed workspace refreshed")
        window.catalog = SimpleNamespace(
            discard_catalog_undo_capture=discarded.append,
        )
        window.window = SimpleNamespace(
            withdraw=lambda: withdrawn.append(True),
            destroy=lambda: scheduled.append(("destroy", None)),
            after_cancel=lambda _after_id: None,
        )
        window._schedule_poll = lambda: scheduled.append(("poll", None))

        window.close()

        self.assertFalse(window._closed)
        self.assertTrue(window._close_requested)
        self.assertEqual(stopped, [True])
        self.assertEqual(withdrawn, [True])
        self.assertEqual(discarded, [])
        self.assertEqual(scheduled, [("poll", None)])

        worker.messages.put(("done", worker.parent_token, True, None))
        window._poll_filtered_decision()
        self.assertEqual(registered, [("Review local file conflict", "pending-capture")])
        self.assertEqual(discarded, [])
        self.assertTrue(window._closed)
        self.assertEqual(scheduled[-1], ("destroy", None))

    def test_registered_background_reader_closes_its_connection(self):
        self.add_game("release-main", "Worker")
        self.add_target(
            "release-main", "worker-target", "worker.png", hashes=("auto", "auto"),
        )
        self.catalog.connection.commit()
        registry = []
        results = queue.Queue()
        worker = _ReviewWorker(
            str(self.filename), "page",
            {"limit": 10, "review_state": "All"},
            background_tasks=registry,
        )
        worker.start(results, 4)
        worker.thread.join(timeout=5)

        self.assertFalse(worker.thread.is_alive())
        self.assertEqual(registry, [])
        self.assertIsNone(worker.task_state["connection"])
        generation, page, error = results.get_nowait()
        self.assertEqual(generation, 4)
        self.assertIsNone(error)
        self.assertEqual(len(page["rows"]), 1)

    def test_preference_preview_uses_bounded_worker_and_closes_connection(self):
        self.add_game("release-main", "Worker preference")
        self.add_target(
            "release-main", "worker-target", "worker.png", hashes=("auto", "auto"),
        )
        self.catalog.connection.commit()
        preference_id = self.store.save_preference(
            "Worker rule", {"source_kind": "replacement"},
            decision="same-image",
        )
        registry = []
        results = queue.Queue()
        worker = _ReviewWorker(
            str(self.filename), "preference_preview",
            {"preference_id": preference_id, "limit": 5},
            background_tasks=registry,
        )
        worker.start(results, 9)
        worker.thread.join(timeout=5)

        self.assertFalse(worker.thread.is_alive())
        self.assertEqual(registry, [])
        self.assertIsNone(worker.task_state["connection"])
        generation, result, error = results.get_nowait()
        self.assertEqual(generation, 9)
        self.assertIsNone(error)
        self.assertEqual(result["_conflict_operation"], "preference_preview")
        self.assertEqual(result["payload"]["total_count"], 1)

    def test_release_filters_and_total_count_follow_decisions_and_pages(self):
        for game_id in ("release-a", "release-b"):
            self.add_game(game_id, "Shared")
            for index in range(3):
                self.add_target(game_id, f"target-{index}", f"{index}.png",
                                hashes=("auto", "auto"))
        self.catalog.connection.commit()
        page = self.store.page(game_id="release-a", limit=1)
        self.assertEqual(page["total_count"], 3)
        self.assertEqual(self.store.page(release="release-b")["total_count"], 3)
        self.assertEqual(self.store.page(game_id="release-a", release="release-b")
                         ["total_count"], 0)
        row = page["rows"][0]
        self.store.save_decision(
            game_id=row["game_id"], target=row["target"],
            filename_key=row["filename_key"], expected_signature=row["signature"],
            decision="keep-both",
        )
        self.assertEqual(self.store.page(release="release-a", review_state="Reviewed")
                         ["total_count"], 1)
        self.assertEqual(self.store.page(release="release-a", review_state="Needs review",
                                         after=page["next_cursor"])["total_count"], 2)

    def test_external_writes_invalidate_transactionally_and_remove_inactive_groups(self):
        self.add_game("g1", "Old title")
        self.add_game("g2", "Second")
        self.add_target("g1", "Alpha", "a.png", hashes=("auto", "auto"), target_id="a")
        self.add_target("g2", "Beta", "b.png", hashes=("auto", "auto"), target_id="b")
        self.catalog.connection.commit()
        initial = self.store.page(limit=10)
        self.assertEqual(initial["total_count"], 2)
        external = sqlite3.connect(self.filename)
        self.addCleanup(external.close)
        external.execute("PRAGMA foreign_keys=ON")
        external.execute("UPDATE texture_file_versions SET classification='original' "
                         "WHERE id='a-version-0'")
        external.rollback()
        self.assertEqual(self.store.page(search="Alpha")["rows"][0]["evidence"],
                         "Different content")
        external.execute("UPDATE texture_file_versions SET classification='original',"
                         "available=1 WHERE id='a-version-0'")
        external.execute("UPDATE textures SET game_id='g2',pcsx2_identifier='Moved',"
                         "pcsx2_filename='m.dds' WHERE id='a'")
        external.execute("UPDATE games SET title='Renamed' WHERE id='g2'")
        external.commit()
        page = self.store.page(limit=10)
        self.assertEqual(page["total_count"], 2)
        moved = next(row for row in page["rows"] if row["target"] == "Moved")
        self.assertEqual((moved["game_id"], moved["filename_key"], moved["game"],
                          moved["evidence"], moved["missing_count"]),
                         ("g2", "m", "Renamed", "Role disagreement", 1))
        external.execute("DELETE FROM texture_file_versions WHERE id='a-version-0'")
        external.execute("DELETE FROM textures WHERE id='b'")
        external.commit()
        self.assertEqual(self.store.page()["total_count"], 0)
        self.assertEqual(self.catalog.connection.execute(
            "SELECT count(*) FROM local_conflict_review_groups"
        ).fetchone()[0], 0)

    def test_version_reparent_and_replace_invalidate_both_groups(self):
        self.add_game("g", "Game")
        self.add_target("g", "a", "a.png", hashes=("auto", "auto"), target_id="a")
        self.add_target("g", "b", "b.png", hashes=("auto", "auto"), target_id="b")
        self.catalog.connection.commit()
        self.assertEqual(self.store.page()["total_count"], 2)
        external = sqlite3.connect(self.filename)
        self.addCleanup(external.close)
        external.execute("UPDATE texture_file_versions SET texture_id='b' "
                         "WHERE id='a-version-0'")
        external.commit()
        rows = self.store.page()["rows"]
        self.assertEqual([(row["target"], row["version_count"]) for row in rows], [("b", 3)])
        external.execute("""INSERT OR REPLACE INTO texture_file_versions
            (id,texture_id,local_path,local_path_key,file_sha256,classification)
            VALUES('a-version-0','a','new','new',?,'replacement')""",
            (hashlib.sha256(b"replacement").hexdigest(),))
        external.commit()
        rows = self.store.page()["rows"]
        self.assertEqual({row["target"]: row["version_count"] for row in rows},
                         {"a": 2, "b": 2})

    def test_bootstrap_existing_data_and_transaction_rollback(self):
        other = self.filename.with_name(self.filename.stem + "-existing.sqlite")
        self.addCleanup(lambda: [Path(str(other) + suffix).unlink(missing_ok=True)
                                 for suffix in ("", "-wal", "-shm")])
        catalog = SQLiteCatalog(other)
        self.addCleanup(catalog.close)
        catalog.connection.execute("INSERT INTO games(id,title) VALUES('g','Existing')")
        catalog.connection.execute(
            "INSERT INTO textures(id,game_id,pcsx2_identifier,pcsx2_filename,"
            "pcsx2_identifier_explicit) VALUES('t','g','id','t.png',1)"
        )
        for i in range(2):
            catalog.connection.execute(
                "INSERT INTO texture_file_versions(id,texture_id,local_path,local_path_key,"
                "file_sha256) VALUES(?,?,?,?,?)",
                (str(i), "t", str(i), str(i), hashlib.sha256(str(i).encode()).hexdigest()),
            )
        catalog.connection.commit()
        store = ConflictReviewStore(catalog)
        before = store.page()["rows"][0]
        catalog.connection.execute("UPDATE texture_file_versions SET file_sha256=? WHERE id='0'",
                                   (hashlib.sha256(b"changed").hexdigest(),))
        changed = store.page()["rows"][0]
        self.assertNotEqual(before["signature"], changed["signature"])
        catalog.connection.rollback()
        self.assertEqual(store.page()["rows"][0]["signature"], before["signature"])
        catalog.connection.execute(
            "UPDATE textures SET pcsx2_identifier_explicit=0 WHERE id='t'"
        )
        self.assertEqual(store.page()["total_count"], 0)
        catalog.connection.rollback()
        self.assertEqual(store.page()["total_count"], 1)

    def test_warm_page_vm_work_ignores_unrelated_textures(self):
        self.add_game("g", "Game")
        for index in range(25):
            self.add_target("g", f"target-{index}", f"{index}.png",
                            hashes=("auto", "auto"))
        self.catalog.connection.commit()
        self.store.page(limit=5)

        def page_work():
            calls = [0]
            def progress():
                calls[0] += 1
                return 0
            self.catalog.connection.set_progress_handler(progress, 100)
            try:
                page = self.store.page(limit=5)
            finally:
                self.catalog.connection.set_progress_handler(None, 0)
            return calls[0], page

        baseline, page = page_work()
        statements = []
        self.catalog.connection.set_trace_callback(statements.append)
        try:
            self.store.page(limit=5, after=page["next_cursor"])
        finally:
            self.catalog.connection.set_trace_callback(None)
        self.assertFalse(any("conflict_review_signature(" in sql.lower()
                             for sql in statements))
        self.catalog.connection.executemany(
            """INSERT INTO textures(id,game_id,pcsx2_filename,pcsx2_identifier,
                                    pcsx2_identifier_explicit)
               VALUES(?,?,?,'inferred',0)""",
            ((f"unrelated-{i}", "g", f"unrelated-{i}.png") for i in range(4000)),
        )
        self.catalog.connection.commit()
        expanded, expanded_page = page_work()
        self.assertEqual(page["total_count"], expanded_page["total_count"])
        self.assertLessEqual(expanded, baseline + 2,
                             f"SQLite VM callbacks: {baseline} before, {expanded} after")

    def test_worker_interrupt_closes_connection_without_delivering_obsolete_result(self):
        started = threading.Event()
        results, registry = queue.Queue(), []
        def slow_query(connection, **_kwargs):
            started.set()
            return connection.execute(
                "WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n "
                "WHERE x<100000000) SELECT sum(x) FROM n"
            ).fetchone()
        with patch.object(ConflictReviewStore, "_page_connection", side_effect=slow_query):
            worker = _ReviewWorker(str(self.filename), "page", {}, background_tasks=registry)
            worker.start(results, 1)
            self.assertTrue(started.wait(5))
            worker.stop()
            worker.thread.join(5)
        self.assertFalse(worker.thread.is_alive())
        self.assertTrue(results.empty())
        self.assertEqual(registry, [])
        self.assertIsNone(worker.task_state["connection"])


@unittest.skipIf(tk is None, "Tkinter is unavailable")
class ConflictReviewWindowTests(unittest.TestCase):
    def test_selection_and_pending_filter_clear_stale_versions_and_explain_review(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        root.withdraw()
        self.addCleanup(root.destroy)
        catalog = SQLiteCatalog(":memory:")
        self.addCleanup(catalog.close)
        catalog.connection.execute("INSERT INTO games(id,title) VALUES('release','Game')")
        for target in ("known", "unknown"):
            catalog.connection.execute(
                """INSERT INTO textures(id,game_id,pcsx2_filename,pcsx2_identifier,
                                        pcsx2_identifier_explicit)
                   VALUES(?, 'release', ?, ?, 1)""",
                (target, target + ".png", target),
            )
            for index in range(2):
                digest = hashlib.sha256(f"{target}-{index}".encode()).hexdigest()
                if target == "unknown" and index == 0:
                    digest = ""
                catalog.connection.execute(
                    """INSERT INTO texture_file_versions(
                           id,texture_id,local_path,local_path_key,file_sha256,
                           classification,available
                       ) VALUES(?,?,?,?,?,'replacement',0)""",
                    (f"{target}-{index}", target, f"{target}-{index}.png",
                     f"{target}-{index}.png", digest),
                )
        catalog.connection.commit()
        window = ConflictReviewWindow(root, catalog)
        self.addCleanup(window.close)
        rows = {row["target"]: row for row in window.rows}
        with patch.object(window, "_start_worker") as worker:
            window.table.selection_set(rows["known"]["_tree_id"])
            window._selected_group()
            self.assertIn("file hashes differ", window.selection_explanation.get())
            self.assertEqual(str(window.save_button["state"]), "normal")
            window._display_versions(window.store.versions_page("release", "known", "known"))
            self.assertEqual(len(window.version_table.get_children()), 2)

            window.table.selection_set(rows["unknown"]["_tree_id"])
            window._selected_group()
            self.assertEqual(window.version_table.get_children(), ())
            self.assertEqual(window.versions, [])
            self.assertIn("valid file hashes", window.selection_explanation.get())
            self.assertEqual(str(window.save_button["state"]), "disabled")
            self.assertEqual(worker.call_args.args[0], "versions")

            window.decision.set("Same image")
            window._explain_decision()
            self.assertIn("records remain separate", window.decision_explanation.get())
            window.table.selection_set(rows["known"]["_tree_id"])
            window._selected_group()
            window._display_versions(window.store.versions_page("release", "known", "known"))
            window._has_more = True
            window._request_page(reset=True)
            self.assertEqual(window.version_table.get_children(), ())
            self.assertEqual(str(window.save_button["state"]), "disabled")
            self.assertIn("selection is unavailable", window.selection_explanation.get())
            with patch.object(window.store, "save_decisions") as save:
                window._save_selected_decision()
                save.assert_not_called()
            window.next_page()
            self.assertEqual(window._cursor_history, [])
            self.assertEqual(worker.call_args.args[0], "page")
            window._results.put((
                window._generation, None, sqlite3.OperationalError("query failed"),
            ))
            window._poll_results()
            self.assertFalse(window._page_loading)
            self.assertEqual(window.rows, [])
            self.assertEqual(window.table.get_children(), ())
            self.assertIn("Refresh to try again", window.selection_explanation.get())
            window._selected_group()
            with patch.object(window.store, "save_decisions") as save:
                window._save_selected_decision()
                save.assert_not_called()

        window._request_page(reset=True)
        self.assertEqual(len(window.rows), 2)
        window.table.selection_set(window.rows[0]["_tree_id"])
        window._selected_group()
        with patch.object(window.store, "page", side_effect=sqlite3.OperationalError("failed")):
            window.search.set("no matches")
            window._request_page(reset=True)
        self.assertFalse(window._page_loading)
        self.assertEqual(window.rows, [])
        self.assertEqual(window.table.get_children(), ())
        self.assertIn("Refresh to try again", window.selection_explanation.get())
        self.assertIn("failed", window.status.get())
        window.search.set("")
        window._request_page(reset=True)
        self.assertEqual(len(window.rows), 2)

    def test_real_images_compare_decide_persist_and_close_cleanly(self):
        filename = Path(__file__).with_name(
            f".conflict-review-gui-{uuid.uuid4().hex}.sqlite"
        )
        self.addCleanup(
            lambda: [
                Path(str(filename) + suffix).unlink(missing_ok=True)
                for suffix in ("", "-wal", "-shm")
            ]
        )
        catalog = SQLiteCatalog(filename)
        self.addCleanup(catalog.close)
        catalog.connection.execute(
            "INSERT INTO games(id,title) VALUES('gui-release','GUI')"
        )
        texture_id = "gui-target"
        catalog.connection.execute(
            """INSERT INTO textures(
                   id,game_id,pcsx2_filename,pcsx2_identifier,
                   pcsx2_identifier_explicit
               ) VALUES(?,?,?,?,1)""",
            (texture_id, "gui-release", "gui.png", "gui"),
        )
        image_paths = [
            Path(__file__).with_name(f".conflict-review-image-{uuid.uuid4().hex}.png")
            for _ in range(2)
        ]
        self.addCleanup(
            lambda: [path.unlink(missing_ok=True) for path in image_paths]
        )
        for index in range(2):
            with Image.new("RGBA", (16 + index, 12), (40 + index * 80, 20, 90, 255)) as image:
                image.save(image_paths[index])
            digest = hashlib.sha256(f"gui-{index}".encode()).hexdigest()
            digest = hashlib.sha256(image_paths[index].read_bytes()).hexdigest()
            catalog.connection.execute(
                """INSERT INTO texture_file_versions(
                       id,texture_id,local_path,local_path_key,file_sha256,
                       classification,available,width,height,image_format
                   ) VALUES(?,?,?,?,?,'replacement',1,?,?,?)""",
                (
                    f"gui-v{index}", texture_id, str(image_paths[index]),
                    str(image_paths[index]).casefold(), digest, 16 + index, 12, "PNG",
                ),
            )
        catalog.connection.commit()

        try:
            root = tk.Tk()
        except tk.TclError as error:
            catalog.close()
            for suffix in ("", "-wal", "-shm"):
                Path(str(filename) + suffix).unlink(missing_ok=True)
            self.skipTest(f"Tk display unavailable: {error}")
        root.withdraw()
        self.addCleanup(root.destroy)
        registry = []
        window = ConflictReviewWindow(
            root, catalog, background_tasks=registry, page_size=5,
        )

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not window.rows:
            root.update()
            time.sleep(0.01)
        self.assertEqual(len(window.rows), 1)
        target_row = window.rows[0]
        window.table.selection_set(target_row["_tree_id"])
        root.update()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(window.versions) < 2:
            root.update()
            time.sleep(0.01)
        self.assertEqual(len(window.versions), 2)
        window.version_table.selection_set(tuple(version["id"] for version in window.versions))
        window.compare_selected()
        comparison = window._comparisons[-1]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not all(comparison.images):
            root.update()
            time.sleep(0.01)
        self.assertTrue(all(image is not None for image in comparison.images))
        window.decision.set("Confirmed distinct")
        window._save_selected_decision()
        self.assertEqual(
            window.store.page(review_state="Reviewed")["rows"][0]["saved_decision"],
            "confirmed-distinct",
        )
        window._open_preferences()
        preferences = window._preference_window
        preferences.name.set("Small replacement versions")
        preferences.classification.set("replacement")
        preferences.width.set("16")
        preferences._save()
        preferences._preview()
        deadline = time.monotonic() + 5
        while (
            time.monotonic() < deadline
            and "currently undecided" not in preferences.status.get()
        ):
            root.update()
            time.sleep(0.01)
        self.assertIn("1 matching conflict groups", preferences.status.get())
        self.assertTrue(preferences.preview.get("1.0", "end").strip())
        self.assertTrue(
            all(task["filename"] == str(filename) for task in registry)
            or not registry
        )
        window.close()
        self.assertTrue(window._closed)
        self.assertFalse(registry)
        catalog.close()
        catalog = SQLiteCatalog(filename)
        self.assertEqual(
            ConflictReviewStore(catalog).page(review_state="Reviewed")["rows"][0][
                "saved_decision"
            ],
            "confirmed-distinct",
        )
        catalog.close()


class ConflictReviewLifecycleTests(unittest.TestCase):
    def test_cancelled_workspace_worker_blocks_reopened_workspace_until_exit(self):
        created = []
        filename = str(Path(__file__).with_name("reopened.sqlite"))
        release_old_worker = threading.Event()
        old_thread = threading.Thread(target=release_old_worker.wait, daemon=True)
        old_thread.start()
        self.addCleanup(release_old_worker.set)
        self.addCleanup(old_thread.join, 5)

        class FakeWorker:
            def __init__(self, _filename, operation, arguments, **_kwargs):
                self.operation, self.arguments = operation, arguments
                self.thread = None
                created.append(self)
            def start(self, _results, generation):
                self.generation = generation

        window = object.__new__(ConflictReviewWindow)
        window._closed = False
        window._workers = []
        window._pending_worker = ("page", {"search": "latest"}, 3)
        window.catalog = SimpleNamespace(filename=filename)
        window._results = queue.Queue()
        window.background_tasks = [{
            "kind": "conflict_review", "filename": filename, "thread": old_thread,
        }]
        with patch("conflict_review._ReviewWorker", FakeWorker):
            window._launch_pending()
            self.assertEqual(created, [])
            release_old_worker.set()
            old_thread.join(5)
            window._launch_pending()

        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].arguments["search"], "latest")

    def test_requests_coalesce_and_close_never_joins(self):
        created = []

        class FakeThread:
            alive = True
            def is_alive(self):
                return self.alive
            def join(self, **_kwargs):
                raise AssertionError("Tk close must not join worker threads")

        class FakeWorker:
            def __init__(self, _filename, operation, arguments, **_kwargs):
                self.operation, self.arguments = operation, arguments
                self.thread = FakeThread()
                self.stopped = False
                created.append(self)
            def start(self, _results, generation):
                self.generation = generation
            def stop(self):
                self.stopped = True

        class FakeWindow:
            def after(self, _delay, _callback):
                return "poll"
            def after_cancel(self, _token):
                pass
            def destroy(self):
                pass

        window = object.__new__(ConflictReviewWindow)
        window._closed = False
        window._generation = 0
        window._workers = []
        window._pending_worker = None
        window._poll_after = None
        window._results = queue.Queue()
        window._comparisons = []
        window.window = FakeWindow()
        window.catalog = SimpleNamespace(filename="test.sqlite")
        window.background_tasks = []
        window._page_loading = False
        displayed = []
        window._display_page = displayed.append
        window.status = SimpleNamespace(set=lambda _message: None)
        with patch("conflict_review._ReviewWorker", FakeWorker):
            window._start_worker("page", {"search": "one"})
            window._start_worker("page", {"search": "two"})
            window._start_worker("page", {"search": "three"})
            self.assertEqual(len(created), 1)
            self.assertTrue(created[0].stopped)
            window._results.put((1, {"next_cursor": None}, None))
            created[0].thread.alive = False
            window._poll_results()
            self.assertEqual(displayed, [])
            self.assertEqual(len(created), 2)
            self.assertEqual(created[1].arguments["search"], "three")
            window.close()
            self.assertTrue(created[1].stopped)
            self.assertIsNone(window._pending_worker)
            self.assertTrue(window._closed)


if __name__ == "__main__":
    unittest.main()

import hashlib
from pathlib import Path
import queue
import sqlite3
import time
import unittest
import uuid

try:
    import tkinter as tk
except ImportError:
    tk = None

from PIL import Image

from conflict_review import (
    ConflictReviewStore, ConflictReviewWindow, _ReviewWorker, _filename_key,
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


@unittest.skipIf(tk is None, "Tkinter is unavailable")
class ConflictReviewWindowTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

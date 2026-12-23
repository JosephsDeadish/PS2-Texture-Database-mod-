import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path

from texture_organization import (
    OrganizationCancelled,
    OrganizationError,
    build_organization_plan,
    execute_organization_plan,
    recover_organization_operation,
)


class TextureOrganizationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source_root = self.root / "source"
        self.destination_root = self.root / "organized"
        self.source_root.mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def write_source(self, relative: str, content: bytes = b"texture bytes") -> Path:
        path = self.source_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def item(self, path: Path, **values):
        return {
            "texture_id": values.pop("texture_id", "texture-1"),
            "game_id": values.pop("game_id", "game-1"),
            "game": values.pop("game", "Example Game"),
            "game_serial": values.pop("game_serial", "SLUS-12345"),
            "region": values.pop("region", "US"),
            "revision": values.pop("revision", "1.0"),
            "categories": values.pop("categories", [["Environment", "Terrain"]]),
            "entities": values.pop("entities", []),
            "roles": values.pop("roles", ["Ground"]),
            "usage_contexts": values.pop("usage_contexts", []),
            "folder": values.pop("folder", ""),
            "versions": values.pop("versions", [{
                "id": values.pop("version_id", "version-1"),
                "local_path": str(path),
                "available": path.is_file(),
                "file_size": path.stat().st_size if path.is_file() else None,
                "file_sha256": (
                    hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
                ),
                "classification": values.pop("classification", "replacement"),
            }]),
            **values,
        }

    def test_flat_replacement_organization_preserves_filename_and_contents(self):
        source = self.write_source("replacements/ABCDEF12.png", b"\x00replacement\xff")
        item = self.item(source)
        plan = build_organization_plan([item], self.destination_root)
        entry = plan.files[0]
        self.assertEqual(Path(entry.destination).name, "ABCDEF12.png")
        self.assertIn("SLUS-12345", entry.destination)
        self.assertEqual(entry.status, "ready")

        seen = []
        result = execute_organization_plan(
            plan, approved_source_roots=[self.source_root],
            association_callback=lambda files, mode: seen.append((files, mode)),
        )
        destination = Path(entry.destination)
        self.assertEqual(destination.read_bytes(), source.read_bytes())
        self.assertEqual(source.read_bytes(), b"\x00replacement\xff")
        self.assertEqual(result["completed"], 1)
        self.assertEqual(seen[0][1], "copy")

    def test_nested_entity_path_and_multiple_associations_are_not_guessed(self):
        source = self.write_source("source/one.png")
        item = self.item(
            source, entities=[["World", "Forest", "Clearing"]],
            categories=[["Environment", "Terrain"]],
        )
        plan = build_organization_plan(
            [item], self.destination_root, hierarchy=("game", "entity", "role"),
        )
        self.assertIn("World", plan.files[0].destination)
        self.assertIn("Clearing", plan.files[0].destination)

        ambiguous = self.item(
            source, entities=[["World", "Forest"], ["World", "Cave"]],
        )
        ambiguous_plan = build_organization_plan(
            [ambiguous], self.destination_root, hierarchy=("game", "entity"),
        )
        self.assertEqual(ambiguous_plan.files[0].status, "ambiguous")
        self.assertEqual(len(ambiguous_plan.files[0].candidates), 2)
        with self.assertRaises(OrganizationError):
            execute_organization_plan(
                ambiguous_plan, approved_source_roots=[self.source_root],
            )

    def test_distinct_games_and_releases_do_not_share_target_paths(self):
        first = self.write_source("first/texture.png", b"same")
        second = self.write_source("second/texture.png", b"same")
        plan = build_organization_plan([
            self.item(first, texture_id="first", game_id="us-release",
                      game_serial="SLUS-12345", region="US"),
            self.item(second, texture_id="second", game_id="jp-release",
                      game_serial="SLPS-12345", region="JP"),
        ], self.destination_root, hierarchy=("game", "release"))
        self.assertNotEqual(plan.files[0].destination, plan.files[1].destination)

    def test_multiple_local_versions_are_planned_and_classified_separately(self):
        original = self.write_source("original/texture.png", b"original")
        replacement = self.write_source("replacement/texture.png", b"replacement")
        item = self.item(original, versions=[
            {
                "id": "original-v", "local_path": str(original), "available": True,
                "classification": "original", "file_size": original.stat().st_size,
            },
            {
                "id": "replacement-v", "local_path": str(replacement), "available": True,
                "classification": "replacement", "file_size": replacement.stat().st_size,
            },
        ])
        plan = build_organization_plan(
            [item], self.destination_root,
            hierarchy=("game", "classification"),
        )
        self.assertEqual(len(plan.files), 2)
        self.assertNotEqual(plan.files[0].destination, plan.files[1].destination)

    def test_missing_file_destination_conflict_and_identical_file_are_reported(self):
        missing = self.source_root / "missing.png"
        missing_item = self.item(missing)
        missing_item["versions"][0]["available"] = False
        missing_plan = build_organization_plan([missing_item], self.destination_root)
        self.assertEqual(missing_plan.files[0].status, "missing")

        source = self.write_source("replace/texture.png", b"new")
        planned = build_organization_plan([self.item(source)], self.destination_root)
        destination = Path(planned.files[0].destination)
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"different")
        conflict = build_organization_plan([self.item(source)], self.destination_root)
        self.assertEqual(conflict.files[0].status, "conflict")
        with self.assertRaises(OrganizationError):
            execute_organization_plan(
                conflict, approved_source_roots=[self.source_root],
            )

        same = build_organization_plan([self.item(source)], self.destination_root)
        destination.write_bytes(source.read_bytes())
        identical = build_organization_plan([self.item(source)], self.destination_root)
        self.assertEqual(identical.files[0].status, "identical")
        self.assertEqual(identical.additional_bytes, 0)

    def test_identical_target_collision_within_plan_requires_review(self):
        first = self.write_source("a/shared.png", b"same")
        second = self.write_source("b/shared.png", b"same")
        plan = build_organization_plan([
            self.item(first, texture_id="a"),
            self.item(second, texture_id="b"),
        ], self.destination_root)
        self.assertEqual({item.status for item in plan.files}, {"ambiguous"})
        self.assertGreater(plan.ambiguous, 0)

    def test_move_registers_associations_before_removing_source(self):
        source = self.write_source("replacement/file.png", b"moving")
        plan = build_organization_plan([self.item(source)], self.destination_root)
        destination = Path(plan.files[0].destination)
        observations = []

        def update_associations(files, mode):
            observations.append((mode, source.exists(), destination.is_file()))

        result = execute_organization_plan(
            plan, mode="move", approved_source_roots=[self.source_root],
            association_callback=update_associations,
        )
        self.assertEqual(observations, [("move", True, True)])
        self.assertFalse(source.exists())
        self.assertEqual(destination.read_bytes(), b"moving")
        self.assertTrue(Path(result["journal"]).is_file())

    def test_cancellation_and_association_failure_roll_back_staged_copy(self):
        source = self.write_source("replacement/file.png")
        cancelled_plan = build_organization_plan([self.item(source)], self.destination_root)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(OrganizationCancelled):
            execute_organization_plan(
                cancelled_plan, approved_source_roots=[self.source_root],
                cancel_event=cancel,
            )
        self.assertFalse(Path(cancelled_plan.files[0].destination).exists())
        self.assertTrue(source.is_file())

        failed_plan = build_organization_plan([self.item(source)], self.destination_root)

        def fail_update(_files, _mode):
            raise RuntimeError("simulated catalog failure")

        with self.assertRaisesRegex(RuntimeError, "simulated catalog failure"):
            execute_organization_plan(
                failed_plan, approved_source_roots=[self.source_root],
                association_callback=fail_update,
            )
        self.assertFalse(Path(failed_plan.files[0].destination).exists())
        self.assertTrue(source.is_file())

    def test_overwrite_requires_explicit_destination_approval(self):
        source = self.write_source("replacement/file.png", b"replacement")
        plan = build_organization_plan([self.item(source)], self.destination_root)
        destination = Path(plan.files[0].destination)
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"existing")
        plan = build_organization_plan([self.item(source)], self.destination_root)
        result = execute_organization_plan(
            plan, approved_source_roots=[self.source_root],
            overwrite_destinations=[destination],
        )
        self.assertEqual(destination.read_bytes(), b"replacement")
        backup = Path(result["journal"]).parent / f"{Path(result['journal']).stem}-backup"
        self.assertEqual(next(backup.iterdir()).read_bytes(), b"existing")

    def test_interrupted_move_can_be_completed_without_losing_file(self):
        source = self.write_source("replacement/file.png", b"moving")
        destination = self.destination_root / "Game" / "file.png"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(source.read_bytes())
        journal = self.destination_root / "interrupted.json"
        journal.write_text(json.dumps({
            "version": 1, "mode": "move", "state": "associations_updated",
            "destination_root": str(self.destination_root), "files": [{
                "source": str(source), "destination": str(destination),
                "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "state": "copied", "created": True, "backup": "",
            }],
        }), encoding="utf-8")
        result = recover_organization_operation(journal, action="complete")
        self.assertEqual(result["action"], "complete")
        self.assertFalse(source.exists())
        self.assertTrue(destination.is_file())

    def test_invalid_filename_and_symlink_sources_are_flagged(self):
        reserved = self.write_source("CON.png", b"reserved")
        plan = build_organization_plan([self.item(reserved)], self.destination_root)
        self.assertEqual(plan.files[0].status, "unsafe")

        actual = self.write_source("real.png")
        link = self.source_root / "link.png"
        try:
            link.symlink_to(actual)
        except OSError:
            self.skipTest("Symlinks are unavailable on this platform.")
        linked_plan = build_organization_plan([self.item(link)], self.destination_root)
        self.assertEqual(linked_plan.files[0].status, "unsafe")


if __name__ == "__main__":
    unittest.main()

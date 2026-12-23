import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import texture_organization
from texture_organization import (
    OrganizationError,
    build_organization_plan,
    execute_organization_plan,
    recover_organization_operation,
)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class OrganizationRecoveryIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.sources = self.root / "sources"
        self.destination_root = self.root / "organized"
        self.sources.mkdir()
        self.destination_root.mkdir()

    def tearDown(self):
        self.temporary.cleanup()

    def make_source(self, name="source.png", content=b"original"):
        source = self.sources / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(content)
        return source

    def journal(self, rows, *, mode="copy", state="preparing"):
        journal_dir = self.destination_root / ".texture-organization-operations"
        journal_dir.mkdir(parents=True, exist_ok=True)
        path = journal_dir / "interrupted.json"
        path.write_text(json.dumps({
            "version": 1,
            "mode": mode,
            "state": state,
            "destination_root": str(self.destination_root),
            "approved_source_roots": [str(self.sources)],
            "files": rows,
        }), encoding="utf-8")
        return path

    def row(self, source, destination, *, state="copied", created=True, **extra):
        return {
            "texture_id": "texture",
            "version_id": "version",
            "source": str(source),
            "destination": str(destination),
            "source_sha256": digest(source),
            "state": state,
            "created": created,
            "same_path": False,
            "temporary_path": "",
            "backup": "",
            **extra,
        }

    def test_rollback_retains_a_created_destination_changed_after_interruption(self):
        source = self.make_source()
        destination = self.destination_root / "organized.png"
        destination.write_bytes(source.read_bytes())
        journal = self.journal([self.row(source, destination)])
        destination.write_bytes(b"new unrelated contents")

        with self.assertRaisesRegex(OrganizationError, "changed and was retained"):
            recover_organization_operation(journal, action="rollback")

        self.assertEqual(destination.read_bytes(), b"new unrelated contents")
        self.assertEqual(source.read_bytes(), b"original")

    def test_rollback_does_not_restore_backup_over_an_unrelated_destination(self):
        source = self.make_source(content=b"replacement")
        destination = self.destination_root / "existing.png"
        destination.write_bytes(b"approved old file")
        backup = (
            self.destination_root / ".texture-organization-operations"
            / "interrupted-backup" / "0.backup"
        )
        backup.parent.mkdir(parents=True)
        backup.write_bytes(destination.read_bytes())
        row = self.row(
            source, destination, state="copied", created=False,
            backup=str(backup), backup_sha256=digest(backup),
        )
        journal = self.journal([row])
        destination.write_bytes(b"changed by another process")

        with self.assertRaisesRegex(OrganizationError, "destination changed"):
            recover_organization_operation(journal, action="rollback")

        self.assertEqual(destination.read_bytes(), b"changed by another process")
        self.assertEqual(backup.read_bytes(), b"approved old file")

    def test_backup_restore_refuses_destination_changed_while_backup_is_staged(self):
        source = self.make_source(content=b"replacement")
        destination = self.destination_root / "existing.png"
        destination.write_bytes(b"replacement")
        backup = (
            self.destination_root / ".texture-organization-operations"
            / "interrupted-backup" / "0.backup"
        )
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"approved old file")
        journal = self.journal([self.row(
            source, destination, created=False,
            backup=str(backup), backup_sha256=digest(backup),
        )])
        original_copy2 = texture_organization.shutil.copy2

        def copy_then_external_edit(src, dst, *args, **kwargs):
            result = original_copy2(src, dst, *args, **kwargs)
            if Path(dst).suffix == ".recovering":
                external = destination.with_name("external-writer.png")
                external.write_bytes(b"replacement")
                external.replace(destination)
            return result

        with patch.object(
            texture_organization.shutil, "copy2", side_effect=copy_then_external_edit
        ):
            with self.assertRaisesRegex(OrganizationError, "changed during recovery"):
                recover_organization_operation(journal, action="rollback")

        self.assertEqual(destination.read_bytes(), b"replacement")
        self.assertEqual(backup.read_bytes(), b"approved old file")

    def test_backup_restore_refuses_destination_that_appears_while_staging(self):
        source = self.make_source(content=b"replacement")
        destination = self.destination_root / "existing.png"
        backup = (
            self.destination_root / ".texture-organization-operations"
            / "interrupted-backup" / "0.backup"
        )
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"approved old file")
        journal = self.journal([self.row(
            source, destination, created=False,
            backup=str(backup), backup_sha256=digest(backup),
        )])
        original_copy2 = texture_organization.shutil.copy2

        def copy_then_create_destination(src, dst, *args, **kwargs):
            result = original_copy2(src, dst, *args, **kwargs)
            if Path(dst).suffix == ".recovering":
                destination.write_bytes(b"newly appeared")
            return result

        with patch.object(
            texture_organization.shutil, "copy2", side_effect=copy_then_create_destination
        ):
            with self.assertRaisesRegex(OrganizationError, "destination appeared"):
                recover_organization_operation(journal, action="rollback")

        self.assertEqual(destination.read_bytes(), b"newly appeared")
        self.assertEqual(backup.read_bytes(), b"approved old file")

    def test_backup_restore_atomically_refuses_last_moment_destination(self):
        source = self.make_source(content=b"replacement")
        destination = self.destination_root / "existing.png"
        backup = (
            self.destination_root / ".texture-organization-operations"
            / "interrupted-backup" / "0.backup"
        )
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"approved old file")
        journal = self.journal([self.row(
            source, destination, created=False,
            backup=str(backup), backup_sha256=digest(backup),
        )])
        original_link = texture_organization.os.link

        def create_destination_then_link(src, dst, *args, **kwargs):
            destination.write_bytes(b"last-moment external file")
            return original_link(src, dst, *args, **kwargs)

        with patch.object(
            texture_organization.os, "link", side_effect=create_destination_then_link
        ):
            with self.assertRaisesRegex(OrganizationError, "without replacing"):
                recover_organization_operation(journal, action="rollback")

        self.assertEqual(destination.read_bytes(), b"last-moment external file")
        self.assertEqual(backup.read_bytes(), b"approved old file")

    def test_complete_preflights_every_destination_before_catalog_callback(self):
        first = self.make_source("first.png")
        second = self.make_source("second.png")
        destinations = [
            self.destination_root / "first.png",
            self.destination_root / "second.png",
        ]
        destinations[0].write_bytes(first.read_bytes())
        destinations[1].write_bytes(b"wrong contents")
        journal = self.journal(
            [self.row(first, destinations[0]), self.row(second, destinations[1])],
            mode="copy", state="updating_associations",
        )
        callbacks = []

        with self.assertRaisesRegex(OrganizationError, "destination is incomplete"):
            recover_organization_operation(
                journal, action="complete",
                association_callback=lambda files, mode: callbacks.append((files, mode)),
            )

        self.assertEqual(callbacks, [])
        self.assertEqual(first.read_bytes(), b"original")
        self.assertEqual(second.read_bytes(), b"original")

    def test_complete_rechecks_destination_after_association_callback(self):
        source = self.make_source(content=b"expected source")
        destination = self.destination_root / "organized.png"
        destination.write_bytes(source.read_bytes())
        journal = self.journal(
            [self.row(source, destination)],
            mode="move", state="updating_associations",
        )

        def change_destination(_files, _mode):
            destination.write_bytes(b"concurrent replacement")

        with self.assertRaisesRegex(OrganizationError, "changed during recovery"):
            recover_organization_operation(
                journal, action="complete", association_callback=change_destination,
            )

        self.assertEqual(source.read_bytes(), b"expected source")
        self.assertEqual(destination.read_bytes(), b"concurrent replacement")

    def test_move_completion_retains_a_source_that_changed_after_journaling(self):
        source = self.make_source(content=b"expected source")
        destination = self.destination_root / "organized.png"
        destination.write_bytes(source.read_bytes())
        row = self.row(source, destination, state="copied")
        journal = self.journal([row], mode="move", state="associations_updated")
        source.write_bytes(b"new source contents")

        with self.assertRaisesRegex(OrganizationError, "source changed"):
            recover_organization_operation(journal, action="complete")

        self.assertEqual(source.read_bytes(), b"new source contents")
        self.assertEqual(destination.read_bytes(), b"expected source")

    def test_move_completion_retains_a_source_already_at_its_destination(self):
        source = self.destination_root / "already-organized.png"
        source.write_bytes(b"already in place")
        row = self.row(source, source, state="copied", created=False, same_path=True)
        journal = self.journal([row], mode="move", state="associations_updated")

        recover_organization_operation(journal, action="complete")

        self.assertEqual(source.read_bytes(), b"already in place")
        payload = json.loads(journal.read_text(encoding="utf-8"))
        self.assertEqual(payload["files"][0]["state"], "source_retained")

    def test_successful_rollback_cannot_be_retried(self):
        source = self.make_source()
        destination = self.destination_root / "organized.png"
        destination.write_bytes(source.read_bytes())
        journal = self.journal([self.row(source, destination)])
        recover_organization_operation(journal, action="rollback")
        self.assertFalse(destination.exists())

        with self.assertRaisesRegex(OrganizationError, "not in a recoverable state"):
            recover_organization_operation(journal, action="rollback")
        with self.assertRaisesRegex(OrganizationError, "not in a recoverable state"):
            recover_organization_operation(journal, action="complete")

    def test_failed_association_rollback_retains_destination_changed_by_callback(self):
        source = self.make_source(content=b"planned contents")
        plan = build_organization_plan([{
            "id": "texture", "game": "Game", "game_serial": "SLUS-00001",
            "versions": [{
                "id": "version", "local_path": str(source), "available": True,
                "classification": "replacement",
            }],
        }], self.destination_root)
        destination = Path(plan.files[0].destination)

        def change_destination_then_fail(_files, _mode):
            destination.write_bytes(b"another writer's data")
            raise RuntimeError("simulated catalog failure")

        with self.assertRaisesRegex(
            OrganizationError, "Rollback could not be completed safely"
        ):
            execute_organization_plan(
                plan, approved_source_roots=[self.sources],
                association_callback=change_destination_then_fail,
            )

        self.assertEqual(destination.read_bytes(), b"another writer's data")
        self.assertEqual(source.read_bytes(), b"planned contents")

    def test_move_retains_source_modified_by_association_callback(self):
        source = self.make_source(content=b"planned contents")
        plan = build_organization_plan([{
            "id": "texture", "game": "Game", "game_serial": "SLUS-00001",
            "versions": [{
                "id": "version", "local_path": str(source), "available": True,
                "classification": "replacement",
            }],
        }], self.destination_root)
        destination = Path(plan.files[0].destination)

        def change_source(_files, _mode):
            source.write_bytes(b"new local contents")

        with self.assertRaisesRegex(OrganizationError, "source changed"):
            execute_organization_plan(
                plan, mode="move", approved_source_roots=[self.sources],
                association_callback=change_source,
            )

        self.assertEqual(source.read_bytes(), b"new local contents")
        self.assertEqual(destination.read_bytes(), b"planned contents")

    def test_move_rechecks_source_identity_immediately_before_unlink(self):
        source = self.make_source(content=b"planned contents")
        plan = build_organization_plan([{
            "id": "texture", "game": "Game", "game_serial": "SLUS-00001",
            "versions": [{
                "id": "version", "local_path": str(source), "available": True,
                "classification": "replacement",
            }],
        }], self.destination_root)
        destination = Path(plan.files[0].destination)
        original_snapshot = texture_organization._stable_file_snapshot
        source_snapshots = 0

        def replace_before_final_check(path):
            nonlocal source_snapshots
            if path == source:
                source_snapshots += 1
                if source_snapshots == 2:
                    replacement = self.sources / "replacement.png"
                    replacement.write_bytes(b"external replacement")
                    replacement.replace(source)
            return original_snapshot(path)

        with patch.object(
            texture_organization, "_stable_file_snapshot",
            side_effect=replace_before_final_check,
        ):
            with self.assertRaisesRegex(OrganizationError, "source changed immediately"):
                execute_organization_plan(
                    plan, mode="move", approved_source_roots=[self.sources],
                )

        self.assertEqual(source.read_bytes(), b"external replacement")
        self.assertEqual(destination.read_bytes(), b"planned contents")


if __name__ == "__main__":
    unittest.main()

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app
from database import SQLiteCatalog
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

    def run_terminated_process(self, source_code, expected_status, *arguments):
        result = subprocess.run(
            [sys.executable, "-c", source_code, *(str(argument) for argument in arguments)],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(
            result.returncode, expected_status,
            f"child exit status was {result.returncode}; stderr={result.stderr}",
        )

    def assert_startup_discovers(self, journal):
        window = app.TextureDatabaseApp.__new__(app.TextureDatabaseApp)
        window._recovery_roots = [{"root": str(self.destination_root), "database": ""}]
        window.database_path = None
        window.open_recovery_workspace = Mock()
        window._detect_startup_recovery()
        self.assertEqual(
            [path for path, _payload in window._pending_recovery_journals],
            [journal],
        )
        window.open_recovery_workspace.assert_called_once_with()

    def test_process_termination_before_and_after_database_commit(self):
        catalog_path = self.root / "process-recovery.sqlite"
        with SQLiteCatalog(catalog_path):
            pass
        before_commit = f"""
import os, sys
from database import SQLiteCatalog
with SQLiteCatalog(sys.argv[1]) as catalog:
    with catalog.transaction():
        catalog.create_entity("uncommitted process change", "Test")
        os._exit(71)
"""
        self.run_terminated_process(before_commit, 71, catalog_path)
        with SQLiteCatalog(catalog_path) as catalog:
            rows, total = catalog.search_entities("uncommitted process change")
            self.assertEqual((rows, total), ([], 0))

        after_commit = f"""
import os, sys
from database import SQLiteCatalog
catalog = SQLiteCatalog(sys.argv[1])
with catalog.transaction():
    catalog.create_entity("committed process change", "Test")
os._exit(72)
"""
        self.run_terminated_process(after_commit, 72, catalog_path)
        with SQLiteCatalog(catalog_path) as catalog:
            rows, total = catalog.search_entities("committed process change")
            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["name"], "committed process change")

    def test_process_termination_during_copy_is_discovered_and_recovered(self):
        source = self.make_source(content=b"texture payload" * 1000)
        child = f"""
import os, sys
from pathlib import Path
import texture_organization as organization
source = Path(sys.argv[1])
destination_root = Path(sys.argv[2])
def interrupt_copy(src, dst):
    with open(src, "rb") as input_file, open(dst, "wb") as output_file:
        output_file.write(input_file.read(32))
        output_file.flush()
        os.fsync(output_file.fileno())
    os._exit(73)
organization.shutil.copyfile = interrupt_copy
plan = organization.build_organization_plan([{{
    "id": "process-texture", "game": "Game", "game_serial": "SLUS-00001",
    "versions": [{{"id": "process-version", "local_path": str(source),
                  "available": True, "classification": "replacement"}}],
}}], destination_root)
organization.execute_organization_plan(
    plan, approved_source_roots=[source.parent],
)
"""
        result = subprocess.run(
            [sys.executable, "-c", child, str(source), str(self.destination_root)],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 73, result.stderr)
        journal = next(
            (self.destination_root / ".texture-organization-operations").glob("*.json")
        )
        payload = json.loads(journal.read_text(encoding="utf-8"))
        temporary = Path(payload["files"][0]["temporary_path"])
        self.assertEqual(temporary.read_bytes(), b"texture payload" * 2 + b"te")
        self.assertEqual(source.read_bytes(), b"texture payload" * 1000)
        self.assert_startup_discovers(journal)

        recovered = recover_organization_operation(journal, action="rollback")
        self.assertEqual(recovered["action"], "rollback")
        self.assertTrue(source.is_file())
        self.assertFalse(temporary.exists())
        self.assertFalse(Path(payload["files"][0]["destination"]).exists())

    def test_process_termination_immediately_before_source_removal_keeps_source(self):
        source = self.make_source()
        child = f"""
import os, sys
from pathlib import Path
import texture_organization as organization
source = Path(sys.argv[1])
destination_root = Path(sys.argv[2])
def terminate_before_unlink(*_args):
    os._exit(74)
organization._unlink_if_unchanged = terminate_before_unlink
plan = organization.build_organization_plan([{{
    "id": "process-texture", "game": "Game", "game_serial": "SLUS-00001",
    "versions": [{{"id": "process-version", "local_path": str(source),
                  "available": True, "classification": "replacement"}}],
}}], destination_root)
organization.execute_organization_plan(
    plan, mode="move", approved_source_roots=[source.parent],
)
"""
        result = subprocess.run(
            [sys.executable, "-c", child, str(source), str(self.destination_root)],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 74, result.stderr)
        journal = next(
            (self.destination_root / ".texture-organization-operations").glob("*.json")
        )
        self.assert_startup_discovers(journal)
        payload = json.loads(journal.read_text(encoding="utf-8"))
        destination = Path(payload["files"][0]["destination"])
        self.assertEqual(source.read_bytes(), b"original")
        recovered = recover_organization_operation(journal, action="complete")
        self.assertEqual(recovered["incomplete"], 1)
        self.assertEqual(source.read_bytes(), b"original")
        self.assertEqual(destination.read_bytes(), b"original")

    def test_process_termination_during_journal_replace_preserves_previous_journal(self):
        source = self.make_source()
        child = f"""
import os, sys
from pathlib import Path
import texture_organization as organization
source = Path(sys.argv[1])
destination_root = Path(sys.argv[2])
real_replace = organization.os.replace
def interrupt_journal_replace(src, dst, *args, **kwargs):
    destination = Path(dst)
    if destination.suffix == ".json" and destination.exists():
        os._exit(75)
    return real_replace(src, dst, *args, **kwargs)
organization.os.replace = interrupt_journal_replace
plan = organization.build_organization_plan([{{
    "id": "process-texture", "game": "Game", "game_serial": "SLUS-00001",
    "versions": [{{"id": "process-version", "local_path": str(source),
                  "available": True, "classification": "replacement"}}],
}}], destination_root)
organization.execute_organization_plan(
    plan, approved_source_roots=[source.parent],
)
"""
        result = subprocess.run(
            [sys.executable, "-c", child, str(source), str(self.destination_root)],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 75, result.stderr)
        journal = next(
            (self.destination_root / ".texture-organization-operations").glob("*.json")
        )
        payload = json.loads(journal.read_text(encoding="utf-8"))
        self.assertEqual(payload["state"], "preparing")
        self.assertEqual(payload["files"], [])
        self.assertEqual(source.read_bytes(), b"original")
        self.assert_startup_discovers(journal)
        self.assertEqual(
            recover_organization_operation(journal, action="rollback")["action"],
            "rollback",
        )
        self.assertTrue(source.is_file())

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

    def test_rollback_retains_created_destination_when_safe_unlink_is_unavailable(self):
        source = self.make_source()
        destination = self.destination_root / "organized.png"
        destination.write_bytes(source.read_bytes())
        journal = self.journal([self.row(source, destination)])
        with self.assertRaisesRegex(OrganizationError, "safe removal is unavailable"):
            recover_organization_operation(journal, action="rollback")
        self.assertTrue(destination.is_file())
        self.assertTrue(source.is_file())
        self.assertEqual(
            json.loads(journal.read_text(encoding="utf-8"))["state"],
            "recovery_required",
        )

        with self.assertRaisesRegex(OrganizationError, "safe removal is unavailable"):
            recover_organization_operation(journal, action="rollback")
        with self.assertRaisesRegex(OrganizationError, "Open the catalog"):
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
            if Path(path).resolve() == source.resolve():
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

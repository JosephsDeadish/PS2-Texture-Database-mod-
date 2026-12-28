"""Opt-in local SQLite backup policy and verified retention."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import traceback
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from database import SQLiteCatalog


@dataclass(frozen=True)
class BackupSettings:
    enabled: bool = False
    directory: str = ""
    interval_minutes: int = 60
    retention_count: int = 10
    retention_age_days: int = 30
    storage_limit_mb: int = 2048
    before_major_operations: bool = True
    last_success_at: str = ""
    last_backup_path: str = ""
    last_error: str = ""

    def validated(self) -> "BackupSettings":
        if type(self.enabled) is not bool or type(self.before_major_operations) is not bool:
            raise ValueError("Backup enabled options must be booleans.")
        for name, value, minimum, maximum in (
            ("interval", self.interval_minutes, 5, 525600),
            ("retention count", self.retention_count, 1, 1000),
            ("retention age", self.retention_age_days, 1, 36500),
            ("storage limit", self.storage_limit_mb, 1, 1048576),
        ):
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(
                    f"Backup {name} must be between {minimum} and {maximum}."
                )
        if not isinstance(self.directory, str) or "\x00" in self.directory:
            raise ValueError("Backup directory must be a valid path.")
        if self.enabled and not self.directory.strip():
            raise ValueError("Choose a backup directory before enabling automatic backups.")
        directory = Path(self.directory).expanduser() if self.directory.strip() else Path()
        if self.enabled and not directory.is_absolute():
            raise ValueError("Automatic backup directory must be an absolute path.")
        for value in (self.last_success_at, self.last_backup_path, self.last_error):
            if not isinstance(value, str) or "\x00" in value:
                raise ValueError("Backup history fields must be strings.")
        return replace(
            self,
            directory=str(directory) if self.directory.strip() else "",
        )


def load_backup_settings(filename: str | Path) -> BackupSettings:
    path = Path(filename)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return BackupSettings()
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Could not read automatic backup settings: {error}") from error
    if not isinstance(payload, dict) or type(payload.get("version")) is not int:
        raise ValueError("Malformed automatic backup settings.")
    if payload["version"] != 1:
        raise ValueError("Unsupported automatic backup settings version.")
    try:
        return BackupSettings(**payload.get("settings", {})).validated()
    except (TypeError, ValueError) as error:
        raise ValueError("Malformed automatic backup settings.") from error


def save_backup_settings(filename: str | Path, settings: BackupSettings) -> None:
    settings = settings.validated()
    path = Path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(
                {"version": 1, "settings": asdict(settings)},
                stream, ensure_ascii=False, indent=2,
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, path)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def save_backup_failure_diagnostics(filename: str | Path, error: BaseException) -> None:
    """Keep the latest backup traceback locally, without serializing frame locals."""
    path = Path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent,
    )
    try:
        detail = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(f"Backup failure: {datetime.now(timezone.utc).isoformat()}\n")
            stream.write(detail[-131072:])
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, path)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def _verified_backups(directory: Path) -> list[tuple[int, Path, int]]:
    candidates: list[tuple[int, Path]] = []
    for path in directory.glob("ps2tdb-auto-*.ps2tdb"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            SQLiteCatalog._validate_backup_file(path)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            continue
        candidates.append((stat.st_mtime_ns, path, stat.st_size))
    candidates.sort(key=lambda candidate: (candidate[0], candidate[1].name), reverse=True)
    return candidates


def apply_backup_retention(
    directory: str | Path,
    settings: BackupSettings,
    *,
    now: float | None = None,
) -> list[Path]:
    """Remove only verified, application-owned backups and retain at least one."""
    settings = settings.validated()
    root = Path(directory)
    candidates = _verified_backups(root)
    if len(candidates) <= 1:
        return []
    current_time = datetime.now(timezone.utc).timestamp() if now is None else now
    age_cutoff = current_time - settings.retention_age_days * 86400
    maximum_bytes = settings.storage_limit_mb * 1024 * 1024
    kept_bytes = 0
    kept_count = 0
    removed: list[Path] = []
    for modified_ns, path, size in candidates:
        is_latest = kept_count == 0
        exceeds_count = kept_count >= settings.retention_count
        exceeds_age = modified_ns / 1_000_000_000 < age_cutoff
        exceeds_storage = kept_bytes + size > maximum_bytes
        if not is_latest and (exceeds_count or exceeds_age or exceeds_storage):
            try:
                path.unlink()
                removed.append(path)
            except OSError:
                kept_bytes += size
                kept_count += 1
            continue
        kept_bytes += size
        kept_count += 1
    return removed


def create_automatic_backup(
    database_filename: str | Path,
    settings: BackupSettings,
    *,
    now: datetime | None = None,
) -> tuple[Path, list[Path]]:
    """Create and verify a local SQLite backup before applying retention."""
    settings = settings.validated()
    if not settings.directory:
        raise ValueError("Choose a local backup directory.")
    source = Path(database_filename).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError("The active SQLite catalog file is unavailable.")
    directory = Path(settings.directory)
    directory.mkdir(parents=True, exist_ok=True)
    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    backup_path = directory / (
        f"ps2tdb-auto-{timestamp.strftime('%Y%m%dT%H%M%S%fZ')}-"
        f"{uuid.uuid4().hex[:8]}.ps2tdb"
    )
    with SQLiteCatalog(source, enable_fts=False) as catalog:
        catalog.backup_to(backup_path)
    SQLiteCatalog._validate_backup_file(backup_path)
    removed = apply_backup_retention(directory, settings, now=timestamp.timestamp())
    return backup_path, removed

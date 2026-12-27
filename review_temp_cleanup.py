"""Lease and conservative cleanup for disk-backed local-version reviews."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time


APPLICATION_ID = 0x50535256
STALE_SECONDS = 24 * 60 * 60
_NAME = re.compile(r"\.local-version-review-([0-9a-f]{32})\.sqlite\Z")
_LEASE_CONTENT = b"PS2TDB local-version-review lease v1\n"
_cleaned_directories: set[Path] = set()
_cleaned_lock = threading.Lock()


def _lock(stream) -> None:
    if os.name == "nt":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def create_lease(filename: Path):
    """Create and hold a cross-process lease before the review database exists."""
    lease = filename.with_name(filename.name + ".lock")
    descriptor = os.open(lease, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    stream = os.fdopen(descriptor, "r+b", buffering=0)
    try:
        stream.write(_LEASE_CONTENT)
        _lock(stream)
        return stream
    except BaseException:
        stream.close()
        lease.unlink(missing_ok=True)
        raise


def cleanup_abandoned_reviews(directory: Path, *, catalog: Path | None = None,
                              now: float | None = None) -> bool:
    """Remove old, leased review files only when their lease is not held.

    Pre-lease files cannot be distinguished from an idle live review and are
    intentionally left alone. Failures are nonfatal and return False so the
    caller can retry an incomplete pass.
    """
    cutoff = (time.time() if now is None else now) - STALE_SECONDS
    succeeded = True
    try:
        candidates = directory.iterdir()
        for path in candidates:
            if not _NAME.fullmatch(path.name):
                continue
            try:
                _cleanup_one(path, cutoff, catalog)
            except (OSError, sqlite3.Error, ValueError):
                succeeded = False
                continue
    except OSError:
        succeeded = False
    return succeeded


def cleanup_on_catalog_open(filename: str) -> None:
    if filename == ":memory:":
        return
    try:
        catalog = Path(filename).absolute()
        directory = catalog.parent.resolve()
        with _cleaned_lock:
            if directory in _cleaned_directories:
                return
            if cleanup_abandoned_reviews(directory, catalog=catalog):
                _cleaned_directories.add(directory)
    except (OSError, ValueError):
        pass


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns)


def _regular_single_link(path: Path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Not a private regular file")
    return info


def _cleanup_one(path: Path, cutoff: float, catalog: Path | None) -> None:
    info = _regular_single_link(path)
    if info.st_mtime > cutoff:
        return
    if catalog is not None and os.path.samefile(path, catalog):
        return
    lease = path.with_name(path.name + ".lock")
    lease_info = _regular_single_link(lease)
    if lease_info.st_mtime > cutoff:
        return
    # Never remove SQLite sidecars or files with an unfinished transaction.
    if any(path.with_name(path.name + suffix).exists()
           for suffix in ("-journal", "-wal", "-shm")):
        return
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(lease, flags), "r+b", buffering=0) as stream:
        if _signature(os.fstat(stream.fileno())) != _signature(lease_info):
            return
        _lock(stream)
        if stream.read() != _LEASE_CONTENT:
            return
        # A recognizable lease alone is not sufficient to identify a database.
        with path.open("rb") as database:
            header = database.read(72)
        if (len(header) != 72 or header[:16] != b"SQLite format 3\x00"
                or int.from_bytes(header[68:72], "big") != APPLICATION_ID):
            return
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=0)
        try:
            connection.execute("BEGIN EXCLUSIVE")
            connection.rollback()
        finally:
            connection.close()
        if (_signature(path.lstat()) != _signature(info)
                or _signature(lease.lstat()) != _signature(lease_info)):
            return
        path.unlink()
    lease.unlink(missing_ok=True)

"""Dependency-free, offline polling for user-selected PCSX2 texture directories."""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable


SUPPORTED_TEXTURE_SUFFIXES = frozenset({
    ".bmp", ".dds", ".gif", ".jpeg", ".jpg", ".png", ".psd", ".tga",
    ".tif", ".tiff", ".tm2", ".webp", ".tex",
})
DEFAULT_EVENT_CAPACITY = 256
DEFAULT_STABILITY_SAMPLES = 2
DEFAULT_POLL_INTERVAL = 1.0


@dataclass(frozen=True)
class MonitoredDirectory:
    root: str
    game_id: str = ""
    game_title: str = ""
    game_serial: str = ""
    executable_crc: str = ""
    region: str = ""
    revision: str = ""
    classification: str = "dump"

    def normalized(self) -> "MonitoredDirectory":
        root = Path(self.root).expanduser()
        if not root.is_absolute():
            root = root.absolute()
        if root.is_symlink() or (root.exists() and not root.is_dir()):
            raise ValueError("A monitored directory must be a non-symlink folder.")
        if self.classification not in ("dump", "replacement"):
            raise ValueError("Directory classification must be dump or replacement.")
        serial = self.game_serial.strip().upper().replace("_", "-")
        return MonitoredDirectory(
            root=str(root.resolve()), game_id=self.game_id.strip(),
            game_title=self.game_title.strip(), game_serial=serial,
            executable_crc=self.executable_crc.strip().upper(),
            region=self.region.strip(), revision=self.revision.strip(),
            classification=self.classification,
        )


@dataclass(frozen=True)
class MonitorEvent:
    kind: str
    root: str
    path: str
    old_path: str = ""
    game_id: str = ""
    game_title: str = ""
    game_serial: str = ""
    executable_crc: str = ""
    region: str = ""
    revision: str = ""
    classification: str = "dump"
    size: int = 0
    mtime_ns: int = 0
    detected_at: float = 0.0


class DirectoryMonitor:
    """Poll local directory trees and debounce stable file changes.

    The event queue has a fixed maximum. When full, event signatures are left
    unacknowledged and will be offered again on the next reconciliation poll.
    """

    def __init__(
        self,
        directories: Iterable[MonitoredDirectory] = (),
        *,
        interval: float = DEFAULT_POLL_INTERVAL,
        stability_samples: int = DEFAULT_STABILITY_SAMPLES,
        event_capacity: int = DEFAULT_EVENT_CAPACITY,
        clock: Any = time.time,
    ) -> None:
        if interval <= 0 or stability_samples < 1 or event_capacity < 1:
            raise ValueError("Monitor interval, stability samples, and queue size must be positive.")
        self.interval = float(interval)
        self.stability_samples = int(stability_samples)
        self.events: queue.Queue[MonitorEvent] = queue.Queue(maxsize=event_capacity)
        self._clock = clock
        self._directories: list[MonitoredDirectory] = []
        self._snapshots: dict[str, dict[str, tuple[int, int, int, int]]] = {}
        self._candidates: dict[
            tuple[str, str], tuple[tuple[int, int, int, int], int, str]
        ] = {}
        self._reported: dict[tuple[str, str], tuple[int, int, int, int]] = {}
        self._reported_removed: set[tuple[str, str]] = set()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._paused = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error = ""
        self.dropped_events = 0
        self.poll_count = 0
        self.set_directories(directories)

    @property
    def directories(self) -> tuple[MonitoredDirectory, ...]:
        with self._lock:
            return tuple(self._directories)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    @property
    def last_error(self) -> str:
        return self._last_error

    def set_directories(self, directories: Iterable[MonitoredDirectory]) -> None:
        normalized = [item.normalized() for item in directories]
        roots = [os.path.normcase(item.root) for item in normalized]
        if len(roots) != len(set(roots)):
            raise ValueError("A directory can only be monitored once.")
        with self._lock:
            previous = {item.root for item in self._directories}
            current = {item.root for item in normalized}
            removed = previous - current
            for root in removed:
                self._snapshots.pop(root, None)
            self._directories = normalized
            valid_roots = current
            self._candidates = {
                key: value for key, value in self._candidates.items()
                if key[0] in valid_roots
            }
            self._reported = {
                key: value for key, value in self._reported.items()
                if key[0] in valid_roots
            }
            self._reported_removed = {
                key for key in self._reported_removed if key[0] in valid_roots
            }
        self._wake.set()

    def start(self) -> None:
        if self.running:
            self.resume()
            return
        self._stop.clear()
        self._paused.clear()
        self._thread = threading.Thread(
            target=self._run, name="pcsx2-directory-monitor", daemon=True,
        )
        self._thread.start()

    def pause(self) -> None:
        self._paused.set()
        self._wake.set()

    def resume(self) -> None:
        self._paused.clear()
        self._wake.set()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError("The directory monitor did not stop in time.")
        self._thread = None

    def close(self) -> None:
        self.stop()

    def reconcile(self) -> None:
        """Force an immediate full-tree poll; unchanged emitted signatures stay suppressed."""
        self._wake.set()
        if not self.running:
            self.poll_once()

    def retry(self, event: MonitorEvent) -> None:
        """Allow the current signature to be offered again after a transient read failure."""
        key = (event.root, event.path)
        self._reported.pop(key, None)
        self._wake.set()

    @staticmethod
    def _walk(root: Path) -> dict[str, tuple[int, int, int, int]]:
        current: dict[str, tuple[int, int, int, int]] = {}
        pending = [root]
        while pending:
            directory = pending.pop()
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                pending.append(Path(entry.path))
                            elif (
                                entry.is_file(follow_symlinks=False)
                                and Path(entry.name).suffix.casefold()
                                in SUPPORTED_TEXTURE_SUFFIXES
                            ):
                                stat = entry.stat(follow_symlinks=False)
                                current[entry.path] = (
                                    stat.st_size, stat.st_mtime_ns,
                                    stat.st_ctime_ns, getattr(stat, "st_ino", 0),
                                )
                        except OSError:
                            continue
            except OSError:
                continue
        return current

    def _event(
        self, directory: MonitoredDirectory, kind: str, path: str,
        signature: tuple[int, int, int, int] = (), old_path: str = "",
    ) -> MonitorEvent:
        return MonitorEvent(
            kind=kind, root=directory.root, path=path, old_path=old_path,
            game_id=directory.game_id, game_title=directory.game_title,
            game_serial=directory.game_serial,
            executable_crc=directory.executable_crc, region=directory.region,
            revision=directory.revision, classification=directory.classification,
            size=signature[0] if signature else 0,
            mtime_ns=signature[1] if signature else 0,
            detected_at=self._clock(),
        )

    def _offer(self, event: MonitorEvent) -> bool:
        try:
            self.events.put_nowait(event)
            return True
        except queue.Full:
            self.dropped_events += 1
            return False

    def poll_once(self) -> int:
        """Run one reconciliation pass, returning the number of enqueued events."""
        if self._paused.is_set():
            return 0
        enqueued = 0
        errors: list[str] = []
        with self._lock:
            directories = tuple(self._directories)
        for directory in directories:
            root = Path(directory.root)
            if not root.is_dir():
                errors.append(f"Monitored directory is unavailable: {directory.root}")
                current = {}
            else:
                current = self._walk(root)
            previous = self._snapshots.get(directory.root, {})
            previous_by_inode: dict[int, str] = {}
            previous_by_signature: dict[tuple[int, int], list[str]] = {}
            for old_path, signature in previous.items():
                if signature[3]:
                    previous_by_inode[signature[3]] = old_path
                previous_by_signature.setdefault(
                    (signature[0], signature[1]), []
                ).append(old_path)
            old_paths = set(previous) - set(current)
            new_paths = set(current) - set(previous)
            current_signature_counts: dict[tuple[int, int], int] = {}
            for signature in current.values():
                key = (signature[0], signature[1])
                current_signature_counts[key] = current_signature_counts.get(key, 0) + 1
            renamed_from: dict[str, str] = {}
            for new_path in sorted(new_paths):
                signature = current[new_path]
                inode = signature[3]
                old_path = previous_by_inode.get(inode) if inode else None
                if old_path not in old_paths:
                    signature_key = (signature[0], signature[1])
                    candidates = previous_by_signature.get(signature_key, ())
                    if (
                        len(candidates) == 1
                        and candidates[0] in old_paths
                        and current_signature_counts.get(signature_key) == 1
                    ):
                        old_path = candidates[0]
                if old_path in old_paths:
                    renamed_from[new_path] = old_path

            for old_path in sorted(old_paths):
                if old_path in renamed_from.values():
                    old_key = (directory.root, old_path)
                    self._reported.pop(old_key, None)
                    self._reported_removed.discard(old_key)
                    self._candidates.pop(old_key, None)
                    continue
                if self.events.full():
                    self.dropped_events += 1
                    break
                key = (directory.root, old_path)
                if key not in self._reported_removed:
                    if self._offer(self._event(directory, "removed", old_path)):
                        self._reported_removed.add(key)
                        self._reported.pop(key, None)
                        self._candidates.pop(key, None)
                        enqueued += 1
                    else:
                        break

            for path in sorted(current):
                signature = current[path]
                key = (directory.root, path)
                old_path = renamed_from.get(path, "")
                prior = self._candidates.get(key)
                stable_count = prior[1] + 1 if prior and prior[0] == signature else 1
                old_path = old_path or (
                    prior[2] if prior and prior[0] == signature else ""
                )
                self._candidates[key] = (signature, stable_count, old_path)
                self._reported_removed.discard(key)
                if stable_count < self.stability_samples:
                    continue
                if self._reported.get(key) == signature:
                    continue
                kind = (
                    "renamed" if old_path else
                    "created" if key not in self._reported else "modified"
                )
                if self.events.full():
                    self.dropped_events += 1
                    break
                if self._offer(self._event(directory, kind, path, signature, old_path)):
                    self._reported[key] = signature
                    enqueued += 1
                else:
                    break
            self._snapshots[directory.root] = current
        self.poll_count += 1
        self._last_error = "; ".join(errors)
        return enqueued

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._paused.is_set():
                try:
                    self.poll_once()
                except Exception as error:
                    self._last_error = str(error)
            self._wake.wait(self.interval)
            self._wake.clear()


def load_directories(filename: str | Path) -> list[MonitoredDirectory]:
    path = Path(filename)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Could not read monitored directory settings: {error}") from error
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("Unsupported monitored directory settings.")
    rows = data.get("directories")
    if not isinstance(rows, list) or len(rows) > 256:
        raise ValueError("Monitored directory settings are malformed.")
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Monitored directory settings are malformed.")
        try:
            result.append(MonitoredDirectory(**row).normalized())
        except (TypeError, ValueError) as error:
            raise ValueError("Monitored directory settings are malformed.") from error
    return result


def save_directories(filename: str | Path, directories: Iterable[MonitoredDirectory]) -> None:
    normalized = [item.normalized() for item in directories]
    if len(normalized) > 256:
        raise ValueError("At most 256 directories can be monitored.")
    path = Path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    payload = {
        "version": 1,
        "directories": [asdict(item) for item in normalized],
    }
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass

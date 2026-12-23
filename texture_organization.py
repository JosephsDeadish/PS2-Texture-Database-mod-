"""Offline planning and guarded file operations for texture organization."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable


DEFAULT_HIERARCHY = (
    "game", "release", "category", "entity", "role", "usage",
    "virtual_folder", "classification",
)
ORGANIZATION_PRESETS = {
    "Game and release": ("game", "release", "category", "entity", "role"),
    "Entity documentation": ("game", "release", "entity", "role", "usage"),
    "Texture roles": ("game", "release", "role", "usage", "category"),
    "Virtual folders": ("game", "release", "virtual_folder", "category", "role"),
    "Source classification": ("game", "release", "classification", "category", "role"),
}
_WINDOWS_RESERVED = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?$", re.IGNORECASE,
)
_INVALID_COMPONENT_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_SHA_BUFFER_SIZE = 1024 * 1024


class OrganizationError(ValueError):
    """Raised when an organization plan or operation is unsafe or ambiguous."""


class OrganizationCancelled(OrganizationError):
    """Raised when a file operation is cancelled before its database commit."""


@dataclass
class PlannedFile:
    texture_id: str
    version_id: str
    source: str
    filename: str
    destination: str = ""
    candidates: list[str] = field(default_factory=list)
    status: str = "ready"
    reason: str = ""
    size: int = 0
    sha256: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class OrganizationPlan:
    destination_root: str
    files: list[PlannedFile]
    additional_bytes: int
    conflicts: int
    missing: int
    unclassified: int
    ambiguous: int

    def page(self, offset: int = 0, limit: int = 100) -> list[PlannedFile]:
        if offset < 0 or limit < 1:
            raise ValueError("Page offset must be non-negative and limit must be positive.")
        return self.files[offset:offset + limit]


def _safe_component(value: Any) -> str:
    text = str(value or "").strip()
    text = _INVALID_COMPONENT_CHARS.sub("_", text).rstrip(" .")
    text = re.sub(r"\s+", " ", text)
    if text in ("", ".", ".."):
        return ""
    if _WINDOWS_RESERVED.fullmatch(text):
        text = f"_{text}"
    return text[:120]


def _path_values(value: Any) -> list[list[str]]:
    if not value:
        return []
    if isinstance(value, str):
        return [[part for part in value.replace("\\", "/").split("/") if part]]
    result: list[list[str]] = []
    if isinstance(value, Iterable):
        for item in value:
            if isinstance(item, dict):
                parts = item.get("path") or item.get("names") or [item.get("name", "")]
            elif isinstance(item, (tuple, list)):
                parts = item
            else:
                parts = [item]
            if isinstance(parts, str):
                parts = parts.replace("\\", "/").split("/")
            clean = [str(part).strip() for part in parts if str(part).strip()]
            if clean:
                result.append(clean)
    return result


def _release_label(item: dict[str, Any]) -> str:
    parts = [
        str(item.get("game_serial") or "").strip(),
        str(item.get("region") or "").strip(),
        str(item.get("revision") or "").strip(),
    ]
    label = " · ".join(part for part in parts if part)
    identity = str(item.get("game_id") or "").strip()
    if identity and label:
        return f"{label} [{identity}]"
    return label or identity


def _dimension_options(item: dict[str, Any], field_name: str) -> list[list[str]]:
    if field_name == "game":
        name = _safe_component(item.get("game"))
        return [[name]] if name else []
    if field_name == "release":
        label = _safe_component(_release_label(item))
        return [[label]] if label else []
    if field_name == "category":
        return [[_safe_component(part) for part in path if _safe_component(part)]
                for path in _path_values(item.get("categories"))]
    if field_name == "entity":
        return [[_safe_component(part) for part in path if _safe_component(part)]
                for path in _path_values(item.get("entities"))]
    if field_name == "role":
        values = item.get("roles") or []
        if isinstance(values, str):
            values = [part.strip() for part in values.split(",") if part.strip()]
        return [[_safe_component(value)] for value in values if _safe_component(value)]
    if field_name == "usage":
        values = item.get("usage_contexts") or []
        if isinstance(values, str):
            values = [part.strip() for part in values.split(",") if part.strip()]
        return [[_safe_component(value)] for value in values if _safe_component(value)]
    if field_name == "virtual_folder":
        folder = str(item.get("folder") or "").strip()
        return [_path_values(folder)[0]] if folder else []
    if field_name == "classification":
        classification = str(item.get("classification") or "unknown").strip()
        return [[_safe_component(classification.title())]]
    if field_name == "tag":
        values = item.get("tags") or []
        if isinstance(values, str):
            values = [part.strip() for part in values.split(",") if part.strip()]
        return [[_safe_component(value)] for value in values if _safe_component(value)]
    raise OrganizationError(f"Unsupported organization rule: {field_name}")


def _candidate_directories(
    item: dict[str, Any], hierarchy: tuple[str, ...],
) -> list[list[str]]:
    candidates: list[list[str]] = [[]]
    for dimension in hierarchy:
        options = _dimension_options(item, dimension)
        if not options:
            continue
        if len(options) > 1:
            return [path for option in options for path in (
                [*candidates[0], *option],
            )]
        candidates = [candidate + options[0] for candidate in candidates]
    return candidates


def _resolve_root(path: str | Path) -> Path:
    root = Path(path).expanduser()
    if not root.is_absolute():
        root = root.absolute()
    return Path(os.path.realpath(root))


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _reject_symlink_components(path: Path, boundary: Path) -> None:
    if not _path_is_within(path, boundary):
        raise OrganizationError("A path escapes its approved directory.")
    current = boundary
    relative = path.relative_to(boundary)
    for part in relative.parts:
        current = current / part
        try:
            if current.is_symlink():
                raise OrganizationError("Symbolic links are not allowed in operation paths.")
        except OSError as error:
            raise OrganizationError(f"Could not inspect path: {error}") from error


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(_SHA_BUFFER_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def build_organization_plan(
    items: Iterable[dict[str, Any]],
    destination_root: str | Path,
    *,
    hierarchy: Iterable[str] = DEFAULT_HIERARCHY,
    overrides: dict[str, str | Path] | None = None,
) -> OrganizationPlan:
    """Build a dry-run plan without changing files or materializing image data."""
    root = _resolve_root(destination_root)
    rules = tuple(hierarchy)
    allowed_rules = set(DEFAULT_HIERARCHY) | {"tag"}
    if len(set(rules)) != len(rules) or any(rule not in allowed_rules for rule in rules):
        raise OrganizationError("Organization hierarchy contains duplicate or unsupported rules.")
    overrides = overrides or {}
    files: list[PlannedFile] = []
    path_groups: dict[str, list[PlannedFile]] = {}
    missing = unclassified = ambiguous = 0
    for item in items:
        versions = item.get("versions")
        if not isinstance(versions, list):
            versions = [{
                "id": item.get("version_id", ""),
                "local_path": item.get("local_path") or item.get("path") or "",
                "available": bool(item.get("local_path") or item.get("path")),
                "file_size": item.get("file_size"),
                "file_sha256": item.get("file_sha256") or item.get("sha256") or "",
                "classification": item.get("classification") or "unknown",
            }]
        for version in versions:
            source_text = str(version.get("local_path") or version.get("path") or "")
            filename = Path(source_text).name
            file_plan = PlannedFile(
                texture_id=str(item.get("texture_id") or item.get("id") or ""),
                version_id=str(version.get("id") or ""),
                source=source_text,
                filename=filename,
                size=int(version.get("file_size") or 0),
                sha256=str(version.get("file_sha256") or ""),
                metadata=dict(item),
            )
            if not source_text or not filename:
                file_plan.status = "missing"
                file_plan.reason = "No local file association."
                missing += 1
                files.append(file_plan)
                continue
            source = Path(source_text).expanduser()
            if not source.is_file():
                file_plan.status = "missing"
                file_plan.reason = "The associated local file is unavailable."
                missing += 1
                files.append(file_plan)
                continue
            if source.is_symlink():
                file_plan.status = "unsafe"
                file_plan.reason = "The associated source is a symbolic link."
                files.append(file_plan)
                continue
            if _safe_component(filename) != filename:
                file_plan.status = "unsafe"
                file_plan.reason = "The exact replacement filename is not portable."
                files.append(file_plan)
                continue
            if not file_plan.size:
                file_plan.size = source.stat().st_size
            if not file_plan.sha256:
                file_plan.sha256 = sha256_file(source)
            classification = version.get("classification") or item.get("classification")
            item_with_version = dict(item, classification=classification or "unknown")
            options = _candidate_directories(item_with_version, rules)
            if not any(_dimension_options(item_with_version, rule) for rule in rules):
                file_plan.status = "unclassified"
                file_plan.reason = "No metadata matched the selected hierarchy."
                unclassified += 1
            override = overrides.get(file_plan.version_id) or overrides.get(source_text)
            if override:
                relative = Path(str(override))
                if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
                    raise OrganizationError("A destination override must be a safe relative path.")
                if any(_safe_component(part) != part for part in relative.parts):
                    raise OrganizationError("A destination edit contains an invalid path component.")
                candidate = root / relative
                if candidate.name != filename:
                    raise OrganizationError("Destination edits cannot rename replacement files.")
                options = [list(candidate.relative_to(root).parts[:-1])]
            if len(options) > 1 and not override:
                file_plan.status = "ambiguous"
                file_plan.reason = "Multiple metadata associations suggest different folders."
                file_plan.candidates = [
                    str(root.joinpath(*parts, filename)) for parts in options
                ]
                ambiguous += 1
                files.append(file_plan)
                continue
            directories = options[0] if options else ["Unclassified"]
            for component in directories:
                if not _safe_component(component):
                    raise OrganizationError("The proposed folder contains an invalid component.")
            destination = root.joinpath(*directories, filename)
            if not _path_is_within(destination, root):
                raise OrganizationError("The proposed destination escapes its approved directory.")
            if len(str(destination.relative_to(root)).encode("utf-8")) > 240:
                file_plan.status = "unsafe"
                file_plan.reason = "The proposed path is too long for portable organization."
                files.append(file_plan)
                continue
            file_plan.destination = str(destination)
            path_groups.setdefault(os.path.normcase(str(destination)).casefold(), []).append(
                file_plan
            )
            files.append(file_plan)

    conflicts = 0
    additional_bytes = 0
    for group in path_groups.values():
        if len(group) > 1:
            for entry in group:
                entry.status = "ambiguous"
                entry.reason = "Multiple source records target the same destination."
                conflicts += 1
                ambiguous += 1
            continue
        entry = group[0]
        destination = Path(entry.destination)
        if destination.exists():
            if destination.is_symlink():
                entry.status = "unsafe"
                entry.reason = "The destination is a symbolic link."
            elif destination.is_file() and sha256_file(destination) == entry.sha256:
                entry.status = "identical"
                entry.reason = "An identical destination file already exists."
            else:
                entry.status = "conflict"
                entry.reason = "A differing destination file already exists."
                conflicts += 1
        else:
            additional_bytes += entry.size
    return OrganizationPlan(
        str(root), files, additional_bytes, conflicts, missing, unclassified, ambiguous,
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
        suffix=".tmp", delete=False,
    ) as stream:
        temporary = Path(stream.name)
        json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _approved_source(path: Path, roots: tuple[Path, ...]) -> Path:
    lexical = Path(os.path.abspath(path))
    root_lexical = next(
        (root for root in roots if _path_is_within(lexical, root)),
        None,
    )
    if root_lexical is None:
        raise OrganizationError("A source file is outside the approved source directories.")
    _reject_symlink_components(lexical, root_lexical)
    resolved = Path(os.path.realpath(path))
    if not _path_is_within(resolved, root_lexical):
        raise OrganizationError("A source file is outside the approved source directories.")
    if path.is_symlink():
        raise OrganizationError("Symbolic-link source files are not allowed.")
    if not resolved.is_file():
        raise OrganizationError("A planned source file is no longer available.")
    return resolved


def execute_organization_plan(
    plan: OrganizationPlan,
    *,
    mode: str = "copy",
    approved_source_roots: Iterable[str | Path],
    overwrite_destinations: Iterable[str | Path] = (),
    cancel_event: threading.Event | None = None,
    progress: Callable[[int, int], None] | None = None,
    association_callback: Callable[[list[PlannedFile], str], None] | None = None,
) -> dict[str, Any]:
    """Copy/move planned files with a durable journal and byte-for-byte verification.

    Existing differing files require their exact destination to be present in
    ``overwrite_destinations``. A successful association callback runs after all
    destination copies have been verified and before any source is removed.
    """
    if mode not in ("copy", "move"):
        raise OrganizationError("Operation must be copy or move.")
    root = Path(plan.destination_root)
    if root.is_symlink():
        raise OrganizationError("The destination directory cannot be a symbolic link.")
    root.mkdir(parents=True, exist_ok=True)
    root = _resolve_root(root)
    roots = tuple(_resolve_root(path) for path in approved_source_roots)
    if not roots:
        raise OrganizationError("At least one approved source directory is required.")
    overwrite = {str(Path(path).absolute()) for path in overwrite_destinations}
    eligible = [item for item in plan.files if item.status in ("ready", "identical", "conflict")]
    if any(item.status in ("ambiguous", "missing", "unsafe", "unclassified") for item in plan.files):
        raise OrganizationError("Resolve or exclude missing, unsafe, unclassified, or ambiguous files.")
    journal_dir = root / ".texture-organization-operations"
    journal_path = journal_dir / f"{uuid.uuid4().hex}.json"
    journal: dict[str, Any] = {
        "version": 1, "mode": mode, "state": "preparing",
        "destination_root": str(root), "files": [],
    }
    overwrite_dir = journal_dir / f"{journal_path.stem}-backup"
    installed: list[Path] = []
    prepared: list[PlannedFile] = []
    committed = False
    _atomic_write_json(journal_path, journal)
    try:
        for index, item in enumerate(eligible, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise OrganizationCancelled("Organization was cancelled.")
            source = _approved_source(Path(item.source).expanduser(), roots)
            destination = Path(item.destination)
            if not _path_is_within(destination, root):
                raise OrganizationError("A destination is outside the approved destination directory.")
            _reject_symlink_components(destination.parent, root)
            if destination.name != source.name or destination.name != item.filename:
                raise OrganizationError("Organization cannot rename replacement files.")
            destination.parent.mkdir(parents=True, exist_ok=True)
            _reject_symlink_components(destination.parent, root)
            source_hash = sha256_file(source)
            if item.sha256 and source_hash != item.sha256:
                raise OrganizationError("A source file changed after planning.")
            item.sha256 = source_hash
            item.size = source.stat().st_size
            backup = ""
            if destination.exists():
                if destination.is_symlink() or not destination.is_file():
                    raise OrganizationError("The destination exists but is not a regular file.")
                if sha256_file(destination) == source_hash:
                    item.status = "identical"
                elif str(destination.absolute()) not in overwrite:
                    raise OrganizationError("A differing destination needs explicit approval.")
                else:
                    overwrite_dir.mkdir(parents=True, exist_ok=True)
                    backup_path = overwrite_dir / f"{len(journal['files']):08d}.backup"
                    shutil.copy2(destination, backup_path)
                    if sha256_file(backup_path) != sha256_file(destination):
                        raise OrganizationError("Could not verify the destination backup.")
                    backup = str(backup_path)
            row = {
                "texture_id": item.texture_id, "version_id": item.version_id,
                "source": str(source), "destination": str(destination),
                "source_sha256": source_hash, "size": item.size, "backup": backup,
                "created": not destination.exists(), "state": "pending",
            }
            journal["files"].append(row)
            _atomic_write_json(journal_path, journal)
            if not destination.exists() or backup:
                with tempfile.NamedTemporaryFile(
                    dir=destination.parent, prefix=f".{destination.name}.",
                    suffix=".organizing", delete=False,
                ) as temporary:
                    temporary_path = Path(temporary.name)
                try:
                    shutil.copyfile(source, temporary_path)
                    if sha256_file(temporary_path) != source_hash:
                        raise OrganizationError("Copied file contents did not verify.")
                    os.replace(temporary_path, destination)
                    installed.append(destination)
                finally:
                    temporary_path.unlink(missing_ok=True)
            elif sha256_file(destination) != source_hash:
                raise OrganizationError("The existing destination changed during planning.")
            row["state"] = "copied"
            _atomic_write_json(journal_path, journal)
            prepared.append(item)
            if progress is not None:
                progress(index, len(eligible))

        if cancel_event is not None and cancel_event.is_set():
            raise OrganizationCancelled("Organization was cancelled.")
        if association_callback is not None:
            association_callback(prepared, mode)
        committed = True
        journal["state"] = "associations_updated"
        _atomic_write_json(journal_path, journal)
        if mode == "move":
            for row in journal["files"]:
                source = Path(row["source"])
                destination = Path(row["destination"])
                if sha256_file(destination) != row["source_sha256"]:
                    raise OrganizationError(
                        "A verified destination changed; the original source was retained."
                    )
                source.unlink()
                row["state"] = "source_removed"
                _atomic_write_json(journal_path, journal)
        journal["state"] = "complete"
        _atomic_write_json(journal_path, journal)
        return {
            "completed": len(prepared), "mode": mode, "cancelled": False,
            "journal": str(journal_path),
        }
    except Exception:
        if not committed:
            for path in reversed(installed):
                path.unlink(missing_ok=True)
            for row in reversed(journal["files"]):
                backup = row.get("backup")
                if backup and Path(backup).is_file():
                    shutil.copy2(backup, row["destination"])
            journal["state"] = "rolled_back"
            _atomic_write_json(journal_path, journal)
        else:
            journal["state"] = "recovery_required"
            _atomic_write_json(journal_path, journal)
        raise


def recover_organization_operation(
    journal_path: str | Path,
    *,
    action: str = "rollback",
) -> dict[str, Any]:
    """Recover an interrupted journal by completing a move or rolling back copies."""
    path = Path(journal_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("version") != 1 or payload.get("state") == "complete":
        raise OrganizationError("This operation journal cannot be recovered.")
    root = _resolve_root(payload["destination_root"])
    if action not in ("rollback", "complete"):
        raise OrganizationError("Recovery action must be rollback or complete.")
    if action == "complete" and payload.get("state") not in (
        "associations_updated", "recovery_required",
    ):
        raise OrganizationError("Complete recovery requires committed catalog associations.")
    if action == "rollback" and payload.get("state") in (
        "associations_updated", "recovery_required",
    ):
        raise OrganizationError(
            "Catalog associations are already committed; complete recovery instead."
        )
    for row in payload.get("files", []):
        source = Path(row["source"])
        destination = Path(row["destination"])
        if not _path_is_within(destination, root):
            raise OrganizationError("The journal destination escapes its approved directory.")
        _reject_symlink_components(destination.parent, root)
        backup = Path(row["backup"]) if row.get("backup") else None
        if action == "complete":
            if not destination.is_file() or sha256_file(destination) != row["source_sha256"]:
                raise OrganizationError("The destination is incomplete and cannot be completed.")
            if payload.get("mode") == "move" and source.exists():
                if sha256_file(source) != row["source_sha256"]:
                    raise OrganizationError("The source changed; it was retained for review.")
                source.unlink()
            row["state"] = "source_removed" if payload.get("mode") == "move" else "copied"
        else:
            if backup and backup.is_file():
                shutil.copy2(backup, destination)
            elif row.get("created") and row.get("state") in ("copied", "source_removed"):
                destination.unlink(missing_ok=True)
            if payload.get("mode") == "move" and not source.exists():
                if not destination.is_file() or sha256_file(destination) != row["source_sha256"]:
                    raise OrganizationError("The move source cannot be restored safely.")
                source.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(destination, source)
                if sha256_file(source) != row["source_sha256"]:
                    source.unlink(missing_ok=True)
                    raise OrganizationError("The restored move source did not verify.")
            row["state"] = "rolled_back"
    payload["state"] = "complete" if action == "complete" else "rolled_back"
    _atomic_write_json(path, payload)
    return {"action": action, "files": len(payload.get("files", []))}

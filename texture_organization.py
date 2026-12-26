"""Offline planning and guarded file operations for texture organization."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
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
_MAX_DIRECTORY_CANDIDATES = 64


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
    if field_name == "pcsx2_serial":
        serial = _safe_component(item.get("game_serial"))
        return [[serial]] if serial else []
    if field_name == "pcsx2_replacements":
        if str(item.get("classification") or "").casefold() == "replacement":
            return [["replacements"]]
        return []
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
) -> tuple[list[list[str]], list[str], bool]:
    candidates: list[list[str]] = [[]]
    ambiguous_rules: list[str] = []
    truncated = False
    for dimension in hierarchy:
        options = list(dict.fromkeys(
            tuple(option) for option in _dimension_options(item, dimension) if option
        ))
        if not options:
            continue
        if len(options) > 1:
            ambiguous_rules.append(dimension.replace("_", " "))
        next_candidates: list[list[str]] = []
        seen: set[tuple[str, ...]] = set()
        for candidate in candidates:
            for option in options:
                path = (*candidate, *option)
                if path in seen:
                    continue
                if len(next_candidates) == _MAX_DIRECTORY_CANDIDATES:
                    truncated = True
                    break
                seen.add(path)
                next_candidates.append(list(path))
            else:
                continue
            break
        candidates = next_candidates
    return candidates, ambiguous_rules, truncated


def _resolve_root(path: str | Path) -> Path:
    root = Path(path).expanduser()
    if not root.is_absolute():
        root = root.absolute()
    return Path(os.path.realpath(root))


def _reject_symlink_path(path: str | Path) -> None:
    lexical = Path(os.path.abspath(path))
    current = Path(lexical.anchor)
    for part in lexical.parts[1:]:
        current = current / part
        if current.is_symlink():
            raise OrganizationError("Symbolic links are not allowed in operation paths.")


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _lexical_boundary(path: Path, real_root: Path) -> Path | None:
    """Find the path's lexical root spelling while matching its resolved root."""
    resolved = Path(os.path.realpath(path))
    try:
        relative = resolved.relative_to(real_root)
    except ValueError:
        return None
    boundary = path
    for _part in relative.parts:
        boundary = boundary.parent
    return boundary if Path(os.path.realpath(boundary)) == real_root else None


def _validated_path_within(path: str | Path, real_root: Path, message: str) -> Path:
    lexical = Path(os.path.abspath(path))
    resolved = Path(os.path.realpath(lexical))
    boundary = _lexical_boundary(lexical, real_root)
    if boundary is None:
        raise OrganizationError(message)
    _reject_symlink_components(lexical, boundary)
    return resolved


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
    _reject_symlink_path(destination_root)
    root = _resolve_root(destination_root)
    rules = tuple(hierarchy)
    allowed_rules = set(DEFAULT_HIERARCHY) | {
        "tag", "pcsx2_serial", "pcsx2_replacements",
    }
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
            options, ambiguous_rules, candidates_truncated = _candidate_directories(
                item_with_version, rules,
            )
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
                if file_plan.status == "unclassified":
                    file_plan.status = "ready"
                    file_plan.reason = ""
            if len(options) > 1 and not override:
                file_plan.status = "ambiguous"
                rules_text = ", ".join(ambiguous_rules)
                file_plan.reason = (
                    f"Multiple {rules_text} associations suggest different folders."
                    if rules_text else
                    "Multiple metadata associations suggest different folders."
                )
                if candidates_truncated:
                    file_plan.reason += (
                        f" Showing the first {_MAX_DIRECTORY_CANDIDATES} destinations."
                    )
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
            if os.path.abspath(source) == os.path.abspath(destination):
                file_plan.status = "identical"
                file_plan.reason = "The file is already at this destination."
            path_groups.setdefault(os.path.normcase(str(destination)).casefold(), []).append(
                file_plan
            )
            files.append(file_plan)

    conflicts = 0
    additional_bytes = 0
    for group in path_groups.values():
        if len(group) > 1:
            same_target_content = (
                len({entry.texture_id for entry in group}) == 1
                and len({entry.sha256 for entry in group}) == 1
            )
            if same_target_content:
                destination = Path(group[0].destination)
                if destination.exists() and (
                    destination.is_symlink() or not destination.is_file()
                ):
                    for entry in group:
                        entry.status = "unsafe"
                        entry.reason = "The shared destination is not a regular file."
                    continue
                if destination.is_file():
                    if sha256_file(destination) == group[0].sha256:
                        for entry in group:
                            entry.status = "identical"
                            entry.reason = "Identical content is already represented here."
                    else:
                        for entry in group:
                            entry.status = "conflict"
                            entry.reason = "A differing destination file already exists."
                        conflicts += 1
                else:
                    for entry in group:
                        entry.status = "ready"
                        entry.reason = "Identical versions share this destination path."
                    additional_bytes += group[0].size
                continue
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


def _approved_source(
    path: Path, roots: tuple[Path, ...], *, require_file: bool = True,
) -> Path:
    lexical = Path(os.path.abspath(path))
    resolved = Path(os.path.realpath(lexical))
    root = next((root for root in roots if _path_is_within(resolved, root)), None)
    if root is None:
        raise OrganizationError("A source file is outside the approved source directories.")
    resolved = _validated_path_within(
        lexical, root, "A source file is outside the approved source directories.",
    )
    if require_file and not resolved.is_file():
        raise OrganizationError("A planned source file is no longer available.")
    return resolved


def _file_identity(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino


def _stat_signature(path: Path) -> tuple[int, int, int, int, int, int]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise
    if not stat.S_ISREG(info.st_mode):
        raise OrganizationError("A file changed type during recovery.")
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def _stable_file_snapshot(path: Path) -> tuple[tuple[int, int, int, int, int, int], str]:
    before = _stat_signature(path)
    digest = sha256_file(path)
    after = _stat_signature(path)
    if before != after:
        raise OrganizationError("A file changed while it was being verified.")
    return after, digest


def _unlink_if_unchanged(
    path: Path,
    expected_signature: tuple[int, int, int, int, int, int] | list[int],
    expected_sha256: str,
) -> bool:
    """Return whether a verified file was safely removed.

    Python's portable path unlink APIs cannot atomically bind deletion to the
    inode and contents just verified. Retaining the file is the only portable
    behavior that cannot delete a concurrent replacement or modification.
    """
    current_signature, current_digest = _stable_file_snapshot(path)
    if (
        tuple(expected_signature) != current_signature
        or current_digest != expected_sha256
    ):
        raise OrganizationError("The source changed immediately before removal.")
    return False


def _recorded_identity_matches(path: Path, row: dict[str, Any]) -> bool:
    identity = row.get("temporary_identity")
    if not isinstance(identity, dict):
        return False
    try:
        return _file_identity(path) == (
            int(identity["device"]), int(identity["inode"]),
        )
    except (KeyError, OSError, TypeError, ValueError):
        return False


def _restore_backup(
    backup: Path,
    destination: Path,
    *,
    expected_destination_signature: tuple[int, int, int, int, int, int] | None,
    expected_destination_sha256: str | None,
    backup_sha256: str,
) -> None:
    with tempfile.NamedTemporaryFile(
        dir=destination.parent, prefix=f".{destination.name}.",
        suffix=".recovering", delete=False,
    ) as temporary_stream:
        temporary = Path(temporary_stream.name)
    try:
        shutil.copy2(backup, temporary)
        if sha256_file(temporary) != backup_sha256:
            raise OrganizationError("The staged recovery backup did not verify.")
        if expected_destination_signature is None:
            try:
                _stat_signature(destination)
            except FileNotFoundError:
                pass
            else:
                raise OrganizationError(
                    "A destination appeared during recovery and was retained."
                )
            try:
                os.link(temporary, destination)
            except OSError as error:
                raise OrganizationError(
                    "Could not publish the recovery backup without replacing a destination."
                ) from error
        else:
            current_signature, current_digest = _stable_file_snapshot(destination)
            if (
                current_signature != expected_destination_signature
                or current_digest != expected_destination_sha256
            ):
                raise OrganizationError(
                    "The destination changed during recovery and was retained."
                )
            os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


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
    _reject_symlink_path(plan.destination_root)
    root = Path(plan.destination_root)
    root.mkdir(parents=True, exist_ok=True)
    root = _resolve_root(root)
    source_roots = tuple(Path(path).expanduser().absolute() for path in approved_source_roots)
    for source_root in source_roots:
        _reject_symlink_path(source_root)
    roots = tuple(_resolve_root(path) for path in source_roots)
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
        "destination_root": str(root),
        "approved_source_roots": [str(source_root) for source_root in roots],
        "files": [],
    }
    overwrite_dir = journal_dir / f"{journal_path.stem}-backup"
    prepared: list[PlannedFile] = []
    committed = False
    journal_dir.mkdir(parents=True, exist_ok=True)
    _reject_symlink_components(journal_dir, root)
    _atomic_write_json(journal_path, journal)
    try:
        for index, item in enumerate(eligible, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise OrganizationCancelled("Organization was cancelled.")
            destination = Path(item.destination)
            if any(part in ("", ".", "..") for part in destination.parts):
                raise OrganizationError("The destination contains traversal components.")
            if not _path_is_within(destination, root):
                raise OrganizationError("A destination is outside the approved destination directory.")
            _reject_symlink_components(destination.parent, root)
            same_path = os.path.abspath(item.source) == os.path.abspath(destination)
            if same_path:
                source = destination
                if not source.is_file() or source.is_symlink():
                    raise OrganizationError("The already-organized file is no longer available.")
            else:
                source = _approved_source(Path(item.source).expanduser(), roots)
            if destination.name != source.name or destination.name != item.filename:
                raise OrganizationError("Organization cannot rename replacement files.")
            destination.parent.mkdir(parents=True, exist_ok=True)
            _reject_symlink_components(destination.parent, root)
            source_signature, source_hash = _stable_file_snapshot(source)
            if item.sha256 and source_hash != item.sha256:
                raise OrganizationError("A source file changed after planning.")
            item.sha256 = source_hash
            item.size = source.stat().st_size
            backup = ""
            backup_sha256 = ""
            if destination.exists():
                if destination.is_symlink() or not destination.is_file():
                    raise OrganizationError("The destination exists but is not a regular file.")
                if sha256_file(destination) == source_hash:
                    item.status = "identical"
                elif str(destination.absolute()) not in overwrite:
                    raise OrganizationError("A differing destination needs explicit approval.")
                else:
                    overwrite_dir.mkdir(parents=True, exist_ok=True)
                    _reject_symlink_components(overwrite_dir, root)
                    backup_path = overwrite_dir / f"{len(journal['files']):08d}.backup"
                    shutil.copy2(destination, backup_path)
                    if sha256_file(backup_path) != sha256_file(destination):
                        raise OrganizationError("Could not verify the destination backup.")
                    backup = str(backup_path)
                    backup_sha256 = sha256_file(backup_path)
            row = {
                "texture_id": item.texture_id, "version_id": item.version_id,
                "source": str(source), "destination": str(destination),
                "source_sha256": source_hash, "size": item.size, "backup": backup,
                "backup_sha256": backup_sha256,
                "source_identity": list(source_signature),
                "created": not destination.exists(), "same_path": same_path,
                "temporary_path": "",
                "state": "pending",
            }
            journal["files"].append(row)
            _atomic_write_json(journal_path, journal)
            if same_path:
                pass
            elif not destination.exists() or backup:
                with tempfile.NamedTemporaryFile(
                    dir=destination.parent, prefix=f".{destination.name}.",
                    suffix=".organizing", delete=False,
                ) as temporary:
                    temporary_path = Path(temporary.name)
                temporary_stat = temporary_path.stat()
                row["temporary_identity"] = {
                    "device": temporary_stat.st_dev, "inode": temporary_stat.st_ino,
                }
                row["temporary_path"] = str(temporary_path)
                row["state"] = "installing"
                _atomic_write_json(journal_path, journal)
                try:
                    shutil.copyfile(source, temporary_path)
                    if sha256_file(temporary_path) != source_hash:
                        raise OrganizationError("Copied file contents did not verify.")
                    if backup:
                        if sha256_file(destination) != sha256_file(backup):
                            raise OrganizationError(
                                "The approved destination changed before replacement."
                            )
                        os.replace(temporary_path, destination)
                    else:
                        try:
                            os.link(temporary_path, destination)
                        except FileExistsError as error:
                            raise OrganizationError(
                                "The destination appeared during the operation; review it again."
                            ) from error
                    row["state"] = "copied"
                    _atomic_write_json(journal_path, journal)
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
            journal["state"] = "updating_associations"
            _atomic_write_json(journal_path, journal)
            association_callback(prepared, mode)
        committed = True
        journal["state"] = "associations_updated"
        _atomic_write_json(journal_path, journal)
        if mode == "move":
            for row in journal["files"]:
                source = Path(row["source"])
                destination = Path(row["destination"])
                if row.get("same_path"):
                    row["state"] = "source_retained"
                    _atomic_write_json(journal_path, journal)
                    continue
                try:
                    _, destination_digest = _stable_file_snapshot(destination)
                except (OSError, OrganizationError) as error:
                    raise OrganizationError(
                        "A verified destination changed; the original source was retained."
                    ) from error
                if destination_digest != row["source_sha256"]:
                    raise OrganizationError(
                        "A verified destination changed; the original source was retained."
                    )
                removed = _unlink_if_unchanged(
                    source, row["source_identity"], row["source_sha256"],
                )
                row["state"] = "source_removed" if removed else "source_retained"
                _atomic_write_json(journal_path, journal)
        journal["state"] = "complete"
        _atomic_write_json(journal_path, journal)
        incomplete = sum(
            row.get("state") == "source_retained" and not row.get("same_path")
            for row in journal["files"]
        )
        return {
            "completed": len(prepared), "mode": mode, "cancelled": False,
            "journal": str(journal_path), "incomplete": incomplete,
        }
    except Exception as error:
        if not committed:
            try:
                for row in reversed(journal["files"]):
                    destination = Path(row["destination"])
                    backup = Path(row["backup"]) if row.get("backup") else None
                    if backup is not None:
                        if not backup.is_file() or sha256_file(backup) != row["backup_sha256"]:
                            raise OrganizationError(
                                "The recovery backup is missing or changed; it was retained."
                            )
                        expected_destination_signature = None
                        expected_destination_hash = None
                        try:
                            current_signature, digest = _stable_file_snapshot(destination)
                        except FileNotFoundError:
                            pass
                        else:
                            if digest == row["backup_sha256"]:
                                continue
                            if digest != row["source_sha256"] or (
                                row.get("temporary_identity")
                                and not _recorded_identity_matches(destination, row)
                            ):
                                raise OrganizationError(
                                    "The destination changed and was retained during rollback."
                                )
                            expected_destination_signature = current_signature
                            expected_destination_hash = digest
                        _restore_backup(
                            backup, destination,
                            expected_destination_signature=expected_destination_signature,
                            expected_destination_sha256=expected_destination_hash,
                            backup_sha256=row["backup_sha256"],
                        )
                    elif row.get("created"):
                        try:
                            current_signature, digest = _stable_file_snapshot(destination)
                        except FileNotFoundError:
                            continue
                        if (
                            digest != row["source_sha256"]
                            or (
                                row.get("temporary_identity")
                                and not _recorded_identity_matches(destination, row)
                            )
                        ):
                            raise OrganizationError(
                                "The destination changed and was retained during rollback."
                            )
                        if not _unlink_if_unchanged(
                            destination, current_signature, row["source_sha256"],
                        ):
                            raise OrganizationError(
                                "The destination was retained because safe removal is unavailable."
                            )
                journal["state"] = "rolled_back"
                _atomic_write_json(journal_path, journal)
            except Exception as rollback_error:
                journal["state"] = "recovery_required"
                journal["recovery_from_state"] = "preparing"
                _atomic_write_json(journal_path, journal)
                raise OrganizationError(
                    f"{error} Rollback could not be completed safely: {rollback_error} "
                    f"Recovery is required; see {journal_path}."
                ) from error
        else:
            journal["state"] = "recovery_required"
            _atomic_write_json(journal_path, journal)
            raise OrganizationError(
                f"{error} Recovery is required; see {journal_path}."
            ) from error
        raise


def recover_organization_operation(
    journal_path: str | Path,
    *,
    action: str = "rollback",
    association_callback: Callable[[list[PlannedFile], str], None] | None = None,
) -> dict[str, Any]:
    """Recover an interrupted journal by completing a move or rolling back copies."""
    lexical_path = Path(os.path.abspath(journal_path))
    payload = json.loads(lexical_path.read_text(encoding="utf-8"))
    if payload.get("version") != 1 or payload.get("state") == "complete":
        raise OrganizationError("This operation journal cannot be recovered.")
    root = _resolve_root(payload["destination_root"])
    journal_dir = root / ".texture-organization-operations"
    path = _validated_path_within(
        lexical_path, journal_dir,
        "The operation journal is outside its destination directory.",
    )
    source_roots = tuple(
        _resolve_root(value) for value in payload.get("approved_source_roots", [])
    )
    if not source_roots:
        raise OrganizationError("The journal does not record approved source directories.")
    if action not in ("rollback", "complete"):
        raise OrganizationError("Recovery action must be rollback or complete.")
    state = payload.get("state")
    if state in ("complete", "rolled_back") or state not in (
        "preparing", "updating_associations", "associations_updated", "recovery_required",
    ):
        raise OrganizationError("This operation journal is not in a recoverable state.")
    if action == "complete" and state not in (
        "updating_associations", "associations_updated", "recovery_required",
    ):
        raise OrganizationError("Complete recovery requires an operation ready to commit.")
    if action == "rollback" and (
        state in ("updating_associations", "associations_updated")
        or (
            state == "recovery_required"
            and payload.get("recovery_from_state") != "preparing"
        )
    ):
        raise OrganizationError(
            "Catalog associations are already committed; complete recovery instead."
        )
    if payload.get("mode") not in ("copy", "move") or not isinstance(
        payload.get("files"), list
    ):
        raise OrganizationError("The operation journal is incomplete or invalid.")

    validated_rows = []
    for row in payload["files"]:
        if not isinstance(row, dict) or row.get("state") not in (
            "pending", "installing", "copied", "source_retained", "source_removed",
        ):
            raise OrganizationError("The operation journal contains an invalid file state.")
        source = Path(row["source"])
        destination = _validated_path_within(
            row["destination"], root,
            "The journal destination escapes its approved directory.",
        )
        digest = row.get("source_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise OrganizationError("The operation journal contains an invalid source hash.")
        if not row.get("same_path"):
            _approved_source(source, source_roots, require_file=False)
        if destination.is_symlink():
            raise OrganizationError("A journal destination became a symbolic link.")
        backup = Path(row["backup"]) if row.get("backup") else None
        if backup is not None:
            backup = _validated_path_within(
                backup, journal_dir,
                "The recovery backup is outside the operation journal.",
            )
            if (
                not backup.is_file() or
                (row.get("backup_sha256") and sha256_file(backup) != row["backup_sha256"])
            ):
                raise OrganizationError("The recovery backup is missing or changed.")
        temporary = Path(row["temporary_path"]) if row.get("temporary_path") else None
        if temporary is not None:
            temporary = _validated_path_within(
                temporary, root,
                "The temporary file is outside the destination directory.",
            )
        source_signature = None
        if action == "complete":
            if not destination.is_file() or sha256_file(destination) != digest:
                raise OrganizationError("The destination is incomplete and cannot be completed.")
            if payload["mode"] == "move" and not row.get("same_path") and source.exists():
                try:
                    source_signature, source_digest = _stable_file_snapshot(source)
                except (OSError, OrganizationError) as error:
                    raise OrganizationError(
                        "The source changed; it was retained for review."
                    ) from error
                recorded_source_identity = row.get("source_identity")
                if (
                    source_digest != digest
                    or (
                        recorded_source_identity is not None
                        and tuple(recorded_source_identity) != source_signature
                    )
                ):
                    raise OrganizationError("The source changed; it was retained for review.")
        elif payload["mode"] == "move" and not source.exists():
            if not destination.is_file() or sha256_file(destination) != digest:
                raise OrganizationError("The move source cannot be restored safely.")
        validated_rows.append((row, source, destination, backup, temporary, source_signature))

    if action == "complete" and state != "associations_updated":
        if association_callback is None:
            raise OrganizationError("Open the catalog to recover its file associations.")
        prepared = [
            PlannedFile(
                texture_id=str(row["texture_id"]),
                version_id=str(row["version_id"]),
                source=str(row["source"]),
                filename=Path(row["source"]).name,
                destination=str(row["destination"]),
                size=int(row.get("size") or 0),
                sha256=str(row["source_sha256"]),
            )
            for row in payload.get("files", [])
        ]
        association_callback(prepared, payload["mode"])
        payload["state"] = "associations_updated"
        _atomic_write_json(path, payload)
    for row, source, destination, backup, temporary, source_signature in validated_rows:
        if action == "complete":
            try:
                _, destination_digest = _stable_file_snapshot(destination)
            except (OSError, OrganizationError) as error:
                raise OrganizationError(
                    "The destination changed during recovery; no source was removed."
                ) from error
            if destination_digest != row["source_sha256"]:
                raise OrganizationError(
                    "The destination changed during recovery; no source was removed."
                )
            if payload.get("mode") == "move" and row.get("same_path"):
                row["state"] = "source_retained"
            elif payload.get("mode") == "move" and source.exists():
                expected_signature = row.get("source_identity") or source_signature
                if expected_signature is None:
                    raise OrganizationError("The source identity is unavailable; it was retained.")
                removed = _unlink_if_unchanged(
                    source, expected_signature, row["source_sha256"],
                )
                row["state"] = "source_removed" if removed else "source_retained"
            elif payload.get("mode") == "move":
                row["state"] = "source_removed"
            else:
                row["state"] = "copied"
        else:
            if payload.get("mode") == "move" and not source.exists():
                if not destination.is_file() or sha256_file(destination) != row["source_sha256"]:
                    raise OrganizationError("The move source cannot be restored safely.")
                source.parent.mkdir(parents=True, exist_ok=True)
                _approved_source(source, source_roots, require_file=False)
                shutil.copy2(destination, source)
                if sha256_file(source) != row["source_sha256"]:
                    source.unlink(missing_ok=True)
                    raise OrganizationError("The restored move source did not verify.")
            if backup:
                if not backup.is_file():
                    raise OrganizationError("The required recovery backup is missing.")
                if (
                    row.get("backup_sha256")
                    and sha256_file(backup) != row["backup_sha256"]
                ):
                    raise OrganizationError("The recovery backup changed and was retained.")
                expected_destination_signature = None
                expected_destination_hash = None
                try:
                    current_signature, current_hash = _stable_file_snapshot(destination)
                except FileNotFoundError:
                    pass
                else:
                    if current_hash == row.get("backup_sha256"):
                        row["state"] = "rolled_back"
                        continue
                    if current_hash != row["source_sha256"] or (
                        row.get("temporary_identity")
                        and not _recorded_identity_matches(destination, row)
                    ):
                        raise OrganizationError(
                            "The destination changed and was retained during recovery."
                        )
                    expected_destination_signature = current_signature
                    expected_destination_hash = current_hash
                _restore_backup(
                    backup, destination,
                    expected_destination_signature=expected_destination_signature,
                    expected_destination_sha256=expected_destination_hash,
                    backup_sha256=row.get("backup_sha256") or sha256_file(backup),
                )
            elif row.get("created") and row.get("state") in (
                "installing", "copied", "source_removed",
            ):
                destination_is_ours = row.get("state") in ("copied", "source_removed")
                if (
                    not destination_is_ours and temporary is not None
                    and temporary.is_file() and destination.is_file()
                ):
                    destination_is_ours = _file_identity(temporary) == _file_identity(destination)
                if row.get("temporary_identity"):
                    destination_is_ours = _recorded_identity_matches(destination, row)
                if destination_is_ours and destination.is_file():
                    current_signature, current_digest = _stable_file_snapshot(destination)
                    if current_digest != row["source_sha256"]:
                        raise OrganizationError(
                            "The destination changed and was retained during recovery."
                        )
                    if not _unlink_if_unchanged(
                        destination, current_signature, row["source_sha256"],
                    ):
                        payload["state"] = "recovery_required"
                        payload["recovery_from_state"] = "preparing"
                        _atomic_write_json(path, payload)
                        raise OrganizationError(
                            "The destination was retained because safe removal is unavailable."
                        )
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            row["state"] = "rolled_back"
    payload["state"] = "complete" if action == "complete" else "rolled_back"
    _atomic_write_json(path, payload)
    return {
        "action": action,
        "files": len(payload.get("files", [])),
        "incomplete": sum(
            row.get("state") == "source_retained" and not row.get("same_path")
            for row in payload.get("files", [])
        ),
    }

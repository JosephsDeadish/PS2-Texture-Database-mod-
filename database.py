"""Independent SQLite catalog foundation; the desktop GUI still uses TextureCatalog."""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
import heapq
import hashlib
import json
from itertools import groupby, islice
from functools import wraps
import posixpath
import re
import sqlite3
import shutil
import math
import os
import tempfile
import time
import uuid
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

from game_identity import (
    classify_folder, classify_folder_location, local_file_parent,
    normalize_folder_component, suggest_semantic_folder_categories,
)
from documentation_status import DOCUMENTATION_STATUSES, documentation_status_sql


def _cancellable_fingerprint_search(function: Any) -> Any:
    @wraps(function)
    def search(self: Any, *args: Any, **kwargs: Any) -> Any:
        cancel = kwargs.get("cancel_event")
        self._fingerprint_search_cursor = None
        self.connection.set_progress_handler(
            lambda: int(cancel is not None and cancel.is_set()), 1000,
        )
        try:
            return function(self, *args, **kwargs)
        except sqlite3.OperationalError:
            if cancel is not None and cancel.is_set():
                raise FingerprintGenerationCancelled("Fingerprint search cancelled.") from None
            raise
        finally:
            self.connection.set_progress_handler(None, 0)
            cursor = self._fingerprint_search_cursor
            if cursor is not None:
                cursor.close()
            self._fingerprint_search_cursor = None
            cache_connection = getattr(
                self, "_fingerprint_search_cache_connection", None
            )
            if cache_connection is not None:
                cache_connection.close()
            self._fingerprint_search_cache_connection = None
            self._fingerprint_search_results_connection = None
            for table in (
                "reverse_search_candidates", "atlas_region_search_candidates",
                "fingerprint_search_results",
            ):
                self.connection.execute(f"DROP TABLE IF EXISTS temp.{table}")
    return search


def _generated_folder_description(folder: str, filename: str) -> str:
    parts = [
        part.replace("_", " ").replace("-", " ")
        for part in re.split(r"[/\\]", str(folder))
    ]
    parts.append(Path(str(filename)).stem.replace("_", " ").replace("-", " "))
    return " / ".join(part for part in parts if part and part != ".")


def _suggest_catalog_source_kind(folder: str, rules_json: str = "[]") -> str:
    try:
        rules = json.loads(rules_json)
    except (TypeError, ValueError):
        rules = []
    if not isinstance(rules, list):
        rules = []
    return classify_folder(str(folder), rules) or ""


def _catalog_correction_signature(
    correction_kind: str, description: str, folder: str, filename: str,
    source_kind: str, suggested_source_kind: str,
) -> str:
    if correction_kind == "description":
        evidence = ("description", folder or "", filename or "", description or "")
    elif correction_kind == "source":
        evidence = (
            "source", folder or "", filename or "", source_kind or "",
            suggested_source_kind or "",
        )
    else:
        raise ValueError("Unknown catalog correction evidence type.")
    return hashlib.sha256(_json(evidence).encode("utf-8")).hexdigest()


_FOLDER_MATERIALS = {
    "metal": "metal", "wood": "wood", "wooden": "wood", "stone": "stone",
    "brick": "brick", "bricks": "brick", "glass": "glass", "fabric": "fabric",
    "cloth": "fabric", "leather": "leather", "water": "water",
}
_FOLDER_PLACEHOLDERS = {
    "tbd", "to be determined", "unknown", "unclassified", "unsorted",
}
_FOLDER_OBJECT_GROUPS = {
    "electronics", "sign", "signs", "vehicle", "vehicles",
}
_FOLDER_VEHICLE_TYPES = {"helicopter", "helicopters"}


def _reviewable_folder_suggestions(
    components: list[str], rules: list[dict[str, Any]], game_context: dict[str, str],
) -> list[dict[str, str]]:
    """Augment exact folder evidence without inferring a specific game character."""
    suggestions = suggest_semantic_folder_categories(
        components, rules, game_context=game_context,
    )
    normalized = [normalize_folder_component(part) for part in components]
    materials = {_FOLDER_MATERIALS[label] for label in normalized if label in _FOLDER_MATERIALS}
    for suggestion in suggestions:
        if normalize_folder_component(suggestion.get("entity_name", "")) in _FOLDER_PLACEHOLDERS:
            for key in ("entity_name", "entity_type", "usage_context"):
                suggestion.pop(key, None)

    seen = {item["category_id"] for item in suggestions}
    for index, label in enumerate(normalized):
        category = ""
        if label in _FOLDER_OBJECT_GROUPS:
            category = "builtin:objects"
        elif label in _FOLDER_PLACEHOLDERS:
            category = "builtin:misc.unknown"
        elif label in _FOLDER_MATERIALS and len(materials) == 1 and not seen:
            category = "builtin:misc"
        if not category or category in seen:
            continue
        suggestion = {
            "category_id": category,
            "confidence": "medium" if label in _FOLDER_OBJECT_GROUPS else "low",
            "evidence": f"Exact folder label: {components[index]}",
            "folder_component": components[index],
        }
        if (
            label in {"vehicle", "vehicles"} and index + 1 < len(components)
            and normalized[index + 1] in _FOLDER_VEHICLE_TYPES
        ):
            suggestion["entity_name"] = components[index + 1].strip()
            suggestion["entity_type"] = "Object"
        suggestions.append(suggestion)
        seen.add(category)

    if len(materials) == 1:
        material_context = f"material: {next(iter(materials))}"
        for suggestion in suggestions:
            context = suggestion.get("usage_context", "")
            if "material: " not in context:
                suggestion["usage_context"] = "; ".join(
                    part for part in (context, material_context) if part
                )
    return suggestions


SCHEMA_VERSION = 23
MANIFEST_VERSION = 1
FINGERPRINT_SEARCH_CACHE_MAX_BYTES = 512 * 1024 * 1024
HASH_FIELDS = (
    "file_sha256",
    "decoded_pixel_hash",
    "rgb_hash",
    "alpha_hash",
    "perceptual_hash",
)
_UNSET_FILE_VERSION_VALUE = object()
VERSION_EVIDENCE_FIELDS = (
    "source_kind", "classification", "classification_status", "dump_organization",
    "replacement_location", "workflow_status",
)
HASH_FINGERPRINT_ALGORITHMS = {
    "file_sha256": "file_sha256",
    "decoded_pixel_hash": "rgba_sha256",
    "rgb_hash": "rgb_sha256",
    "alpha_hash": "alpha_sha256",
    "perceptual_hash": "phash64",
}
IMAGE_FINGERPRINT_ALGORITHMS = frozenset({
    "file_sha256", "rgba_sha256", "rgb_sha256", "alpha_sha256",
    "phash64", "alpha_phash64",
})
SEARCH_FIELDS = (
    "game", "game_serial", "file_name", "pcsx2_identifier", "description", "tags",
    "folder", "alpha_behavior", "alpha_notes", "source_kind",
)
TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
TEXTURE_ID_NAMESPACE = uuid.UUID("da987004-99ab-56a3-88bc-35d98d22dd55")
WINDOWS_PATH_RE = re.compile(r"(?<![\w])(?:[A-Za-z]:[\\/]|\\\\)[^,\r\n;—–]*")
FILE_URI_RE = re.compile(r"(?i)\bfile://[^\s,;—–]*")
POSIX_PATH_RE = re.compile(
    r"(?<![/\w:])/(?:/)?[^/\s][^/\r\n,;—–]*(?:/[^/\s][^/\r\n,;—–]*)*"
    r"(?!/)(?=$|[\s,;—–])"
)
RELATIVE_PATH_RE = re.compile(
    r"(?<![\w:/\\])(?:\.\.?[\\/])?(?:[\w.-]+[\\/])+[\w.-]+\.[A-Za-z0-9]{1,10}"
    r"(?=$|[\s,;)\]—–])"
)


class _ManifestJSONArray(Sequence):
    """Replayable JSON array backed by a temporary SQLite spool."""

    def __init__(self, connection: sqlite3.Connection, name: str, length: int):
        self._connection = connection
        self._name = name
        self._length = length

    def __len__(self) -> int:
        return self._length

    def __getitem__(self, index: int | slice) -> Any:
        if isinstance(index, slice):
            return list(self)[index]
        if index < 0:
            index += self._length
        if not 0 <= index < self._length:
            raise IndexError(index)
        row = self._connection.execute(
            "SELECT payload FROM manifest_items WHERE array_name=? AND ordinal=?",
            (self._name, index),
        ).fetchone()
        return json.loads(row["payload"])

    def __iter__(self) -> Iterator[Any]:
        cursor = self._connection.execute(
            "SELECT payload FROM manifest_items WHERE array_name=? ORDER BY ordinal",
            (self._name,),
        )
        for row in cursor:
            yield json.loads(row["payload"])

    def iter_unprocessed(self) -> Iterator[tuple[int, Any]]:
        cursor = self._connection.execute(
            """SELECT ordinal,payload FROM manifest_items
               WHERE array_name=? AND processed=0 ORDER BY ordinal""",
            (self._name,),
        )
        for row in cursor:
            yield row["ordinal"], json.loads(row["payload"])

    def mark_processed(self, ordinal: int) -> None:
        self._connection.execute(
            "UPDATE manifest_items SET processed=1 WHERE array_name=? AND ordinal=?",
            (self._name, ordinal),
        )


class _ManifestJSONReader:
    """Incrementally decode top-level manifest members and spool array values."""

    def __init__(
        self,
        stream: Any,
        spool: sqlite3.Connection,
        *,
        description: str = "contribution manifest",
        require_texture_ids: bool = True,
    ):
        self.stream = stream
        self.spool = spool
        self.description = description
        self.require_texture_ids = require_texture_ids
        self.decoder = json.JSONDecoder(parse_constant=self._reject_constant)
        self.buffer = ""
        self.position = 0
        self.eof = False

    def _reject_constant(self, value: str) -> None:
        raise ValueError(f"Invalid JSON constant in {self.description}: {value}")

    def _fill(self) -> None:
        if not self.eof:
            chunk = self.stream.read(64 * 1024)
            if chunk:
                self.buffer += chunk
            else:
                self.eof = True

    def _compact(self) -> None:
        if self.position:
            self.buffer = self.buffer[self.position:]
            self.position = 0

    def _skip_space(self) -> None:
        while True:
            while (self.position < len(self.buffer)
                   and self.buffer[self.position] in " \t\r\n"):
                self.position += 1
            if self.position < len(self.buffer) or self.eof:
                return
            self._compact()
            self._fill()

    def _peek(self) -> str:
        self._skip_space()
        if self.position == len(self.buffer):
            raise ValueError("Malformed contribution manifest.")
        return self.buffer[self.position]

    def _take(self, expected: str) -> None:
        if self._peek() != expected:
            raise ValueError(f"Malformed {self.description}.")
        self.position += 1

    def _decode(self) -> Any:
        self._skip_space()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.position)
                self.position = end
                return value
            except json.JSONDecodeError as error:
                if self.eof:
                    raise ValueError(f"Malformed {self.description}.") from error
                self._compact()
                self._fill()

    def _array(self, name: str) -> int:
        self._take("[")
        ordinal = 0
        if self._peek() == "]":
            self.position += 1
            return ordinal
        while True:
            value = self._decode()
            if name == "textures":
                if not isinstance(value, dict):
                    raise ValueError(f"Malformed texture record in {self.description}.")
                if self.require_texture_ids:
                    texture_id = str(value.get("id") or "").strip()
                    if not texture_id:
                        raise ValueError(
                            f"{self.description.capitalize()} texture ids must be "
                            "non-empty and unique."
                        )
                    try:
                        self.spool.execute(
                            "INSERT INTO manifest_texture_ids(id) VALUES (?)",
                            (texture_id,),
                        )
                    except sqlite3.IntegrityError as error:
                        raise ValueError(
                            f"{self.description.capitalize()} texture ids must be "
                            "non-empty and unique."
                        ) from error
            self.spool.execute(
                "INSERT INTO manifest_items(array_name,ordinal,payload) VALUES (?,?,?)",
                (name, ordinal, _json(value)),
            )
            ordinal += 1
            delimiter = self._peek()
            if delimiter == "]":
                self.position += 1
                return ordinal
            self._take(",")

    def read(self) -> tuple[dict[str, Any], dict[str, int]]:
        scalars: dict[str, Any] = {}
        arrays: dict[str, int] = {}
        self._take("{")
        if self._peek() == "}":
            self.position += 1
        else:
            while True:
                key = self._decode()
                if not isinstance(key, str) or key in scalars or key in arrays:
                    raise ValueError("Malformed contribution manifest.")
                self._take(":")
                if self._peek() == "[":
                    arrays[key] = self._array(key)
                else:
                    scalars[key] = self._decode()
                delimiter = self._peek()
                if delimiter == "}":
                    self.position += 1
                    break
                self._take(",")
        self._finish()
        return scalars, arrays

    def read_legacy_catalog(self) -> tuple[dict[str, Any], dict[str, int]]:
        if self._peek() != "[":
            return self.read()
        arrays = {"textures": self._array("textures")}
        self._finish()
        return {}, arrays

    def _finish(self) -> None:
        self._skip_space()
        if self.position != len(self.buffer) or not self.eof:
            self._compact()
            self._fill()
            self._skip_space()
        if self.position != len(self.buffer):
            raise ValueError(f"Malformed {self.description}.")


@dataclass(frozen=True)
class ScanDecision:
    record_number: int
    action: str
    reason: str
    texture_id: str | None = None


@dataclass
class ScanImportResult:
    imported: int = 0
    recognized: int = 0
    linked: int = 0
    versions_added: int = 0
    classifications_confirmed: int = 0
    candidate_matching_seconds: float = 0.0
    database_transaction_seconds: float = 0.0
    skipped: int = 0
    ambiguous: int = 0
    conflicts: int = 0
    total_scanned: int = 0
    decisions: list[ScanDecision] = field(default_factory=list)
    decisions_omitted: int = 0
    undo_token: str | None = None


SCAN_DECISION_LIMIT = 500
SCAN_DECISION_PRIORITY = {
    "conflict": 3,
    "ambiguous": 3,
    "skipped": 2,
    "recognized": 1,
    "imported": 1,
}


class ScanCancelled(InterruptedError):
    """Raised when a local scan import is cancelled and rolled back."""


class FingerprintGenerationCancelled(InterruptedError):
    """Raised when local fingerprint generation is cooperatively cancelled."""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _path_key(value: str) -> str:
    if not value:
        return ""
    return posixpath.normpath(value.replace("\\", "/")).casefold()


def _local_path_root_scope(
    path_root: str | Path, alias: str,
) -> tuple[str, tuple[str, str, str]]:
    try:
        root = Path(path_root).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError("Choose an existing local scan folder.") from error
    if not root.is_dir():
        raise ValueError("Choose an existing local scan folder.")
    key = _path_key(str(root))
    prefix = key if key.endswith("/") else key + "/"
    upper_bound = prefix[:-1] + "0"
    return (
        f"({alias}.local_path_key=? OR "
        f"({alias}.local_path_key>=? AND {alias}.local_path_key<?))",
        (key, prefix, upper_bound),
    )


_TARGET_IMAGE_EXTENSIONS = frozenset({
    ".bmp", ".dds", ".gif", ".jpeg", ".jpg", ".png", ".tga", ".webp",
})


def _pcsx2_filename_key(value: str) -> str:
    filename = re.split(r"[/\\]", value)[-1]
    suffix = Path(filename).suffix.casefold()
    if suffix in _TARGET_IMAGE_EXTENSIONS:
        filename = filename[:-len(suffix)]
    return filename.casefold()


def _redact_path(match: re.Match[str]) -> str:
    path = match.group()
    trimmed_path = path.rstrip(" \t)]}")
    return "[local path omitted]" + path[len(trimmed_path):]


def _portable(value: Any) -> Any:
    if isinstance(value, str):
        value = FILE_URI_RE.sub(_redact_path, value)
        value = WINDOWS_PATH_RE.sub(_redact_path, value)
        value = POSIX_PATH_RE.sub(_redact_path, value)
        return RELATIVE_PATH_RE.sub(_redact_path, value)
    if isinstance(value, list):
        return [_portable(item) for item in value]
    if isinstance(value, dict):
        return {_portable(key): _portable(item) for key, item in value.items()}
    return value


def _clean_file_version_provenance(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or len(value) > 32:
        raise ValueError("Version provenance must be an object with at most 32 fields.")
    cleaned: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip() or len(key) > 100:
            raise ValueError("Version provenance contains an invalid field name.")
        if isinstance(item, str):
            if len(item) > 1000:
                raise ValueError("Version provenance text must be at most 1000 characters.")
        elif item is not None and type(item) not in (bool, int, float):
            raise ValueError("Version provenance values must be scalar.")
        elif type(item) is float and not math.isfinite(item):
            raise ValueError("Version provenance numbers must be finite.")
        cleaned[key] = item
    return cleaned


def _clean_record(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Each texture record must be an object.")
    game = str(raw.get("game") or "Unassigned").strip() or "Unassigned"
    serial = str(raw.get("game_serial") or raw.get("disc_serial") or "").strip().upper()
    if serial:
        normalized_serial = re.sub(r"[\s_.-]", "", serial)
        if not re.fullmatch(r"[A-Z]{2,5}\d{5}", normalized_serial):
            raise ValueError(f"Invalid game serial: {serial}")
        serial = f"{normalized_serial[:-5]}-{normalized_serial[-5:]}"
    texture_id = str(raw.get("id") or "").strip()
    path = str(raw.get("path") or raw.get("local_path") or "").strip()
    path_name = re.split(r"[/\\]", path)[-1]
    supplied_name = str(raw.get("file_name") or raw.get("original_filename") or path_name).strip()
    file_name = re.split(r"[/\\]", supplied_name)[-1]
    if not file_name:
        raise ValueError("Texture filename must not be blank.")
    width = _optional_nonnegative_int(raw.get("width"), "width")
    height = _optional_nonnegative_int(raw.get("height"), "height")
    file_size = _optional_nonnegative_int(raw.get("file_size"), "file_size")
    file_mtime_ns = _optional_nonnegative_int(raw.get("file_mtime_ns"), "file_mtime_ns")
    file_ctime_ns = _optional_nonnegative_int(raw.get("file_ctime_ns"), "file_ctime_ns")
    file_inode = _optional_nonnegative_int(raw.get("file_inode"), "file_inode")
    alpha = _optional_bool(raw.get("alpha"))
    tags = raw.get("tags", [])
    if isinstance(tags, str):
        tags = [part.strip() for part in re.split(r"[;,]", tags) if part.strip()]
    if not isinstance(tags, (list, tuple)) or any(not isinstance(tag, str) for tag in tags):
        raise ValueError("tags must be a string or a list of strings.")
    folder_value = raw.get("folder")
    folder = _clean_folder(folder_value) if folder_value else ""
    hashes = {}
    for field in HASH_FIELDS:
        value = raw.get(field, raw.get("sha256") if field == "file_sha256" else "")
        value = str(value or "").strip().lower()
        if value and not re.fullmatch(r"[a-f0-9]{16,128}", value):
            raise ValueError(f"{field} must be a hexadecimal hash or empty.")
        if field == "file_sha256" and value and len(value) != 64:
            raise ValueError("file_sha256 must contain exactly 64 hexadecimal characters.")
        hashes[field] = value
    executable_crc = str(raw.get("executable_crc") or raw.get("crc") or "").strip().upper()
    if executable_crc and not re.fullmatch(r"[A-F0-9]{8}", executable_crc):
        raise ValueError("executable_crc must contain exactly 8 hexadecimal characters.")
    region = str(raw.get("region") or "").strip()
    revision = str(raw.get("revision") or "").strip()
    pcsx2_identifier = str(
        raw.get("pcsx2_identifier") or raw.get("texture_identifier")
        or Path(file_name).stem
    ).strip()
    if "pcsx2_identifier_explicit" in raw:
        pcsx2_identifier_explicit = _optional_bool(raw["pcsx2_identifier_explicit"]) is True
    else:
        pcsx2_identifier_explicit = bool(
            raw.get("pcsx2_identifier") or raw.get("texture_identifier")
        )
    if not texture_id:
        identity = (
            serial or game.casefold(),
            executable_crc,
            region.casefold(),
            revision.casefold(),
            file_name.casefold(),
            pcsx2_identifier.casefold(),
            hashes["file_sha256"] or _path_key(path),
        )
        texture_id = uuid.uuid5(TEXTURE_ID_NAMESPACE, _json(identity)).hex
    metadata = raw.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object.")
    return {
        "id": texture_id,
        "game": game,
        "game_serial": serial,
        "executable_crc": executable_crc,
        "region": region,
        "revision": revision,
        "path": path,
        "file_name": file_name,
        "pcsx2_identifier": pcsx2_identifier,
        "pcsx2_identifier_explicit": pcsx2_identifier_explicit,
        **hashes,
        "width": width,
        "height": height,
        "image_format": str(raw.get("image_format") or Path(file_name).suffix.lstrip(".")).lower(),
        "alpha": alpha,
        "transparency": raw.get("transparency"),
        "palette": raw.get("palette"),
        "mipmap_count": _optional_nonnegative_int(raw.get("mipmap_count"), "mipmap_count"),
        "description": str(raw.get("description") or "").strip(),
        "tags": list(dict.fromkeys(tag.strip() for tag in tags if tag.strip())),
        "source_kind": str(raw.get("source_kind") or "").strip().lower(),
        "folder": folder,
        "alpha_behavior": str(raw.get("alpha_behavior") or "").strip(),
        "alpha_notes": str(raw.get("alpha_notes") or "").strip(),
        "file_size": file_size,
        "file_mtime_ns": file_mtime_ns,
        "file_ctime_ns": file_ctime_ns,
        "file_inode": file_inode,
        "variant_of": str(raw.get("variant_of") or "").strip(),
        "related": raw.get("related", []),
        "metadata": metadata,
        "fingerprints": _clean_image_fingerprints(raw.get("fingerprints", [])),
    }


def _optional_nonnegative_int(value: Any, field: str) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a non-negative integer.")
    try:
        result = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field} must be a non-negative integer.") from error
    if result < 0:
        raise ValueError(f"{field} must be a non-negative integer.")
    return result


def _optional_bool(value: Any) -> bool | None:
    if value in (None, ""):
        return None
    if value is True or value == 1 or (isinstance(value, str) and value.casefold() in ("true", "yes", "1")):
        return True
    if value is False or value == 0 or (isinstance(value, str) and value.casefold() in ("false", "no", "0")):
        return False
    raise ValueError("alpha must be true, false, or null.")


def _clean_image_fingerprints(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 1000:
        raise ValueError("fingerprints must be a list of at most 1,000 entries.")
    fingerprints = []
    for raw in value:
        if not isinstance(raw, dict):
            raise ValueError("Each image fingerprint must be an object.")
        if any(key in raw for key in ("path", "local_path", "source_path")):
            raise ValueError("Image fingerprints must not include local file paths.")
        algorithm = raw.get("algorithm")
        version = raw.get("version")
        digest = str(raw.get("digest") or "").lower()
        if algorithm not in IMAGE_FINGERPRINT_ALGORITHMS:
            raise ValueError("Unsupported image fingerprint algorithm.")
        if type(version) is not int or version < 0:
            raise ValueError("Image fingerprint version must be a non-negative integer.")
        expected_length = 16 if algorithm in ("phash64", "alpha_phash64") else 64
        if len(digest) != expected_length or not re.fullmatch(r"[a-f0-9]+", digest):
            raise ValueError(f"Invalid digest for image fingerprint {algorithm}.")
        source_hash = str(raw.get("source_file_sha256") or "").lower()
        if source_hash and not re.fullmatch(r"[a-f0-9]{64}", source_hash):
            raise ValueError("source_file_sha256 must contain exactly 64 hexadecimal characters.")
        role = str(raw.get("image_role") or "unknown")
        if role not in ("original", "replacement", "unknown"):
            raise ValueError("Invalid image fingerprint role.")
        characteristics = raw.get("characteristics", {})
        if not isinstance(characteristics, dict):
            raise ValueError("Image fingerprint characteristics must be an object.")
        fingerprints.append({
            "algorithm": algorithm,
            "version": version,
            "digest": digest,
            "source_file_sha256": source_hash,
            "image_role": role,
            "width": _optional_nonnegative_int(raw.get("width"), "fingerprint width"),
            "height": _optional_nonnegative_int(raw.get("height"), "fingerprint height"),
            "characteristics": characteristics,
        })
    return fingerprints


def _portable_fingerprint_characteristics(value: dict[str, Any]) -> dict[str, Any]:
    """Keep bounded numeric characteristics, not downsampled pixels or image data."""
    result = {}
    for key in ("alpha_min", "alpha_max", "transparent_pixels",
                "partial_alpha_pixels", "opaque_pixels"):
        if type(value.get(key)) is int and 0 <= value[key] <= 2**63 - 1:
            result[key] = value[key]
    if type(value.get("alpha_phash64_informative")) is bool:
        result["alpha_phash64_informative"] = value["alpha_phash64_informative"]
    digest = value.get("alpha_phash64")
    if isinstance(digest, str) and re.fullmatch(r"[a-fA-F0-9]{16}", digest):
        result["alpha_phash64"] = digest
    histogram = value.get("color_histogram_16")
    if (isinstance(histogram, list) and len(histogram) == 48
            and all(type(item) in (int, float) and 0 <= item <= 1
                    and math.isfinite(item) for item in histogram)):
        result["color_histogram_16"] = histogram
    normalization = value.get("normalization")
    if isinstance(normalization, str) and len(normalization) <= 128:
        result["normalization"] = _portable(normalization)
    return result


def _portable_version_details(field: str, value: Any) -> Any:
    """Keep scalar transparency/palette descriptors, not arbitrary image payloads."""
    if value is None:
        return None
    if not isinstance(value, dict):
        return None
    allowed = {
        "transparency": {
            "mode", "has_transparency", "transparent_pixels", "partial_alpha_pixels",
            "opaque_pixels", "alpha_min", "alpha_max",
        },
        "palette": {"mode", "entries", "has_alpha"},
    }[field]
    return {
        key: _portable(item)
        for key, item in value.items()
        if key in allowed and (
            type(item) is bool
            or (type(item) is int and 0 <= item <= 2**63 - 1)
            or (key == "mode" and isinstance(item, str) and len(item) <= 64)
        )
    }


def _clean_folder(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Folder names must be non-empty strings.")
    folder = value.strip()
    if folder.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", folder):
        raise ValueError("Database folders must be relative catalog paths.")
    if ".." in re.split(r"[/\\]", folder):
        raise ValueError("Database folders must not contain parent-directory components.")
    return folder.strip("/\\")


class SQLiteCatalog:
    """Transactional SQLite store that keeps local paths outside portable manifests."""

    def __init__(self, filename: str | Path, enable_fts: bool = True) -> None:
        self.filename = str(filename)
        self.connection = sqlite3.connect(self.filename)
        self.connection.row_factory = sqlite3.Row
        self.connection.create_function("catalog_path_key", 1, _path_key, deterministic=True)
        self.connection.create_function(
            "catalog_target_filename_key", 1, _pcsx2_filename_key, deterministic=True,
        )
        self.connection.create_function("catalog_file_available", 1, self._file_available)
        self.connection.create_function(
            "catalog_generated_description", 2, _generated_folder_description,
            deterministic=True,
        )
        self.connection.create_function(
            "catalog_suggest_source_kind", 2, _suggest_catalog_source_kind,
            deterministic=True,
        )
        self.connection.create_function(
            "catalog_correction_signature", 6, _catalog_correction_signature,
            deterministic=True,
        )
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA busy_timeout = 5000")
        if self.filename != ":memory:":
            self.connection.execute("PRAGMA journal_mode = WAL")
            self.connection.execute("PRAGMA synchronous = FULL")
        self._enable_fts = enable_fts
        self.fts5_available = False
        try:
            self._initialize()
        except BaseException:
            self.connection.close()
            raise

    @classmethod
    def open_reader(cls, filename: str | Path) -> "SQLiteCatalog":
        """Open an independent read-only connection without running schema migrations."""
        instance = cls.__new__(cls)
        path = Path(filename).expanduser().resolve()
        instance.filename = str(path)
        instance.connection = sqlite3.connect(
            f"{path.as_uri()}?mode=ro", uri=True, timeout=5.0,
        )
        instance.connection.row_factory = sqlite3.Row
        instance.connection.create_function(
            "catalog_path_key", 1, _path_key, deterministic=True,
        )
        instance.connection.create_function(
            "catalog_target_filename_key", 1, _pcsx2_filename_key, deterministic=True,
        )
        instance.connection.create_function(
            "catalog_file_available", 1, cls._file_available,
        )
        instance.connection.create_function(
            "catalog_generated_description", 2, _generated_folder_description,
            deterministic=True,
        )
        instance.connection.create_function(
            "catalog_suggest_source_kind", 2, _suggest_catalog_source_kind,
            deterministic=True,
        )
        instance.connection.create_function(
            "catalog_correction_signature", 6, _catalog_correction_signature,
            deterministic=True,
        )
        instance.connection.execute("PRAGMA busy_timeout = 5000")
        instance._enable_fts = True
        instance.fts5_available = bool(instance.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='texture_search'"
        ).fetchone())
        return instance

    def scan_cache_entry(self, path: str | Path, stat: os.stat_result) -> dict[str, Any] | None:
        """Return stored image metadata only when a strong local stat signature matches."""
        signature = (
            getattr(stat, "st_size", None),
            getattr(stat, "st_mtime_ns", None),
            getattr(stat, "st_ctime_ns", None),
            getattr(stat, "st_ino", None),
        )
        if (
            any(type(value) is not int or value <= 0 for value in signature)
            or signature[1] % 1_000_000_000 == 0
            or signature[2] % 1_000_000_000 == 0
        ):
            return None
        rows = self.connection.execute(
            """SELECT DISTINCT file_sha256,decoded_pixel_hash,rgb_hash,alpha_hash,
                      perceptual_hash,width,height,image_format,alpha,transparency_json,
                      palette_json,mipmap_count,file_size,file_mtime_ns,file_ctime_ns,
                      file_inode
               FROM texture_file_versions
               WHERE local_path_key=catalog_path_key(?)
                 AND file_size=? AND file_mtime_ns=? AND file_ctime_ns=?
                 AND file_inode=? AND file_sha256!=''
               LIMIT 2""",
            (str(path), *signature),
        ).fetchall()
        if len(rows) != 1:
            return None
        result = dict(rows[0])
        try:
            result["transparency"] = (
                json.loads(result.pop("transparency_json"))
                if result.get("transparency_json") else None
            )
            result["palette"] = (
                json.loads(result.pop("palette_json"))
                if result.get("palette_json") else None
            )
        except (TypeError, ValueError):
            return None
        return result

    def close(self) -> None:
        self.connection.close()

    @staticmethod
    def _file_available(path: str | None) -> int:
        try:
            return int(bool(path and Path(path).is_file()))
        except OSError:
            return 0

    def backup_to(
        self,
        filename: str | Path,
        *,
        progress_callback: Any = None,
        cancel_event: Any = None,
    ) -> None:
        destination = Path(filename)
        self._require_separate_export_destination(destination)
        self._assert_no_sqlite_sidecars(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, staging_name = tempfile.mkstemp(
            prefix=f".{destination.name}.", suffix=".backup", dir=destination.parent
        )
        os.close(descriptor)
        staging = Path(staging_name)
        try:
            target = sqlite3.connect(staging)
            try:
                def report_backup_progress(
                    _status: int, remaining_pages: int, total_pages: int
                ) -> None:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("Export canceled while creating its snapshot.")
                    if progress_callback is not None:
                        progress_callback({
                            "phase": "snapshot",
                            "completed": total_pages - remaining_pages,
                            "total": total_pages,
                        })

                self.connection.backup(
                    target, pages=256, progress=report_backup_progress, sleep=0.01
                )
                self._finalize_staged_database(target)
            finally:
                target.close()
            if progress_callback is not None:
                progress_callback({"phase": "validation", "completed": 0, "total": 0})
            self._validate_backup_file(staging)
            self._assert_staging_has_no_sidecars(staging)
            self._assert_no_sqlite_sidecars(destination)
            if os.path.lexists(destination):
                os.replace(staging, destination)
            else:
                os.link(staging, destination)
        finally:
            self._cleanup_staging_files(staging)

    @staticmethod
    def _finalize_staged_database(connection: sqlite3.Connection) -> None:
        journal_mode = str(
            connection.execute("PRAGMA journal_mode").fetchone()[0]
        ).casefold()
        if journal_mode == "wal":
            checkpoint = connection.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)"
            ).fetchone()
            if checkpoint is not None and (
                checkpoint[0] != 0
                or (checkpoint[1] >= 0 and checkpoint[1] != checkpoint[2])
            ):
                raise sqlite3.DatabaseError(
                    "Could not checkpoint the staged SQLite database."
                )
        result = connection.execute("PRAGMA journal_mode=DELETE").fetchone()
        if result is None or str(result[0]).casefold() != "delete":
            raise sqlite3.DatabaseError(
                "Could not finalize the staged SQLite database journal."
            )

    @staticmethod
    def _assert_staging_has_no_sidecars(filename: str | Path) -> None:
        staging = Path(filename)
        sidecars = [
            suffix
            for suffix in ("-wal", "-shm", "-journal")
            if os.path.lexists(Path(f"{staging}{suffix}"))
        ]
        if sidecars:
            raise sqlite3.DatabaseError(
                "Refusing to publish a staged database with SQLite sidecars: "
                + ", ".join(sidecars)
                + "."
            )

    @staticmethod
    def _cleanup_staging_files(filename: str | Path) -> None:
        staging = Path(filename)
        for path in (
            Path(f"{staging}-wal"),
            Path(f"{staging}-shm"),
            Path(f"{staging}-journal"),
            staging,
        ):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _validate_backup_file(filename: str | Path) -> None:
        uri = f"{Path(filename).resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        try:
            integrity_errors = 0
            for row in connection.execute("PRAGMA integrity_check"):
                integrity_errors += row[0] != "ok"
            foreign_key_errors = 0
            for _row in connection.execute("PRAGMA foreign_key_check"):
                foreign_key_errors += 1
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if integrity_errors:
                raise sqlite3.DatabaseError(
                    "Backup failed SQLite integrity validation."
                )
            if foreign_key_errors:
                raise sqlite3.DatabaseError(
                    "Backup failed SQLite foreign-key validation."
                )
            if version != SCHEMA_VERSION:
                raise sqlite3.DatabaseError(
                    "Backup failed catalog schema validation."
                )
            validator = object.__new__(SQLiteCatalog)
            validator.connection = connection
            try:
                validator._validate_schema(schema_version=version)
            except ValueError as error:
                raise sqlite3.DatabaseError(
                    "Backup failed catalog schema validation."
                ) from error
        finally:
            connection.close()

    @staticmethod
    def restore_from(
        backup_filename: str | Path, destination_filename: str | Path
    ) -> None:
        """Validate and atomically restore to a closed path without SQLite sidecars."""
        source = Path(backup_filename)
        destination = Path(destination_filename)
        try:
            same_path = os.path.samefile(source, destination)
        except (FileNotFoundError, OSError):
            same_path = os.path.normcase(os.path.realpath(source)) == os.path.normcase(
                os.path.realpath(destination)
            )
        if same_path:
            raise ValueError("A restore requires separate backup and destination files.")

        SQLiteCatalog._assert_no_sqlite_sidecars(destination)
        SQLiteCatalog._validate_backup_file(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, staging_name = tempfile.mkstemp(
            prefix=f".{destination.name}.", suffix=".restore", dir=destination.parent
        )
        os.close(descriptor)
        staging = Path(staging_name)
        source_connection: sqlite3.Connection | None = None
        target_connection: sqlite3.Connection | None = None
        try:
            source_uri = f"{source.resolve().as_uri()}?mode=ro"
            source_connection = sqlite3.connect(source_uri, uri=True)
            target_connection = sqlite3.connect(staging)
            try:
                source_connection.backup(target_connection)
                SQLiteCatalog._finalize_staged_database(target_connection)
            finally:
                try:
                    target_connection.close()
                finally:
                    target_connection = None
                    source_connection.close()
                    source_connection = None
            SQLiteCatalog._validate_backup_file(staging)
            SQLiteCatalog._assert_staging_has_no_sidecars(staging)
            SQLiteCatalog._assert_no_sqlite_sidecars(destination)
            os.replace(staging, destination)
        finally:
            if target_connection is not None:
                target_connection.close()
            if source_connection is not None:
                source_connection.close()
            SQLiteCatalog._cleanup_staging_files(staging)

    @staticmethod
    def _assert_no_sqlite_sidecars(filename: str | Path) -> None:
        path = Path(filename)
        if path.is_symlink():
            raise ValueError("Cannot safely replace a symbolic-link database destination.")
        present = [
            suffix
            for suffix in ("-wal", "-shm", "-journal")
            if os.path.lexists(Path(f"{path}{suffix}"))
        ]
        if present:
            raise ValueError(
                "Cannot safely replace a database destination with SQLite sidecars: "
                + ", ".join(present)
                + ". Close the catalog and let SQLite checkpoint/clean up first."
            )

    def integrity_report(self, max_examples: int = 20) -> dict[str, Any]:
        """Return bounded SQLite/catalog diagnostics without changing catalog data.

        Missing local files are reported separately because they do not imply that
        the database itself is corrupt. File paths are deliberately omitted.
        """
        if not isinstance(max_examples, int) or isinstance(max_examples, bool):
            raise TypeError("max_examples must be an integer.")
        if not 0 <= max_examples <= 100:
            raise ValueError("max_examples must be between 0 and 100.")

        integrity_errors: list[str] = []
        integrity_error_count = 0
        try:
            for row in self.connection.execute("PRAGMA integrity_check"):
                if row[0] != "ok":
                    integrity_error_count += 1
                    if len(integrity_errors) < max_examples:
                        integrity_errors.append(str(row[0]))
        except sqlite3.DatabaseError as error:
            integrity_error_count += 1
            if max_examples:
                integrity_errors.append(str(error))

        foreign_key_violations: list[dict[str, Any]] = []
        foreign_key_violation_count = 0
        try:
            for row in self.connection.execute("PRAGMA foreign_key_check"):
                foreign_key_violation_count += 1
                if len(foreign_key_violations) < max_examples:
                    foreign_key_violations.append({
                        "table": row[0],
                        "rowid": row[1],
                        "parent": row[2],
                        "foreign_key": row[3],
                    })
        except sqlite3.DatabaseError as error:
            foreign_key_violation_count += 1
            if max_examples:
                foreign_key_violations.append({"error": str(error)})

        domain_checks: dict[str, dict[str, Any]] = {}
        for table, path_column, id_column in (
            ("textures", "local_path", "id"),
            ("texture_file_versions", "local_path", "id"),
        ):
            exists = self.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if exists is None:
                continue
            rows = self.connection.execute(
                f"""SELECT {id_column} FROM {table}
                    WHERE {path_column} != ''
                      AND local_path_key != catalog_path_key({path_column})"""
            )
            count = 0
            examples: list[str] = []
            for row in rows:
                count += 1
                if len(examples) < max_examples:
                    examples.append(str(row[0]))
            domain_checks[f"{table}_path_key_mismatches"] = {
                "count": count,
                "examples": examples,
            }

        def collect_check(name: str, query: str) -> None:
            count = 0
            examples: list[str] = []
            try:
                for row in self.connection.execute(query):
                    count += 1
                    if len(examples) < max_examples:
                        examples.append(str(row[0]))
                domain_checks[name] = {"count": count, "examples": examples}
            except sqlite3.DatabaseError as error:
                domain_checks[name] = {
                    "count": 0, "examples": [],
                    "diagnostic_error": str(error),
                }

        collect_check(
            "hierarchical_entity_cycles",
            """WITH RECURSIVE reach(start_id,node_id) AS (
                   SELECT r.source_entity_id,r.target_entity_id
                   FROM entity_relationships r
                   JOIN entity_relation_types t ON t.name=r.relation_type
                   WHERE t.hierarchical=1
                   UNION
                   SELECT reach.start_id,r.target_entity_id
                   FROM reach
                   JOIN entity_relationships r ON r.source_entity_id=reach.node_id
                   JOIN entity_relation_types t ON t.name=r.relation_type
                   WHERE t.hierarchical=1
               )
               SELECT DISTINCT start_id FROM reach WHERE start_id=node_id
               ORDER BY start_id"""
        )
        collect_check(
            "invalid_entity_relationships",
            """SELECT source_entity_id || ' → ' || target_entity_id
               FROM entity_relationships
               WHERE source_entity_id=target_entity_id
                  OR trim(relation_type)=''
               ORDER BY source_entity_id,target_entity_id"""
        )
        collect_check(
            "invalid_texture_entity_associations",
            """SELECT a.id FROM texture_entity_associations a
               LEFT JOIN textures t ON t.id=a.texture_id
               LEFT JOIN entities e ON e.id=a.entity_id
               LEFT JOIN texture_roles r ON r.id=a.role_id
               WHERE t.id IS NULL OR e.id IS NULL OR r.id IS NULL
                  OR a.confirmation_status NOT IN ('confirmed','suggested','unverified')
               ORDER BY a.id"""
        )
        collect_check(
            "invalid_community_identity_mappings",
            """SELECT source_entity_id FROM entity_identity_mappings
               WHERE trim(source_entity_id)='' OR trim(source_type_id)=''
                  OR target_entity_id=''
               ORDER BY source_entity_id"""
        )
        collect_check(
            "image_fingerprint_reference_mismatches",
            """SELECT f.id FROM image_fingerprints f
               LEFT JOIN texture_file_versions v ON v.id=f.file_version_id
               WHERE f.file_version_id IS NOT NULL
                 AND (v.id IS NULL OR v.texture_id!=f.texture_id)
               ORDER BY f.id"""
        )
        collect_check(
            "preferred_preview_reference_mismatches",
            """SELECT t.id FROM textures t
               WHERE t.local_path_key!=''
                 AND NOT EXISTS (
                     SELECT 1 FROM texture_file_versions v
                     WHERE v.texture_id=t.id AND v.local_path_key=t.local_path_key
                 )
               ORDER BY t.id"""
        )
        collect_check(
            "atlas_region_reference_mismatches",
            """SELECT r.id FROM atlas_regions r
               LEFT JOIN texture_file_versions v ON v.id=r.file_version_id
               WHERE (r.file_version_id IS NOT NULL AND
                      (v.id IS NULL OR v.texture_id!=r.texture_id))
                  OR r.reference_width<=0 OR r.reference_height<=0
                  OR r.x_norm<0 OR r.y_norm<0 OR r.width_norm<=0 OR r.height_norm<=0
                  OR r.x_norm+r.width_norm>1.000000001
                  OR r.y_norm+r.height_norm>1.000000001
                  OR r.pixel_x<0 OR r.pixel_y<0
                  OR r.pixel_width<=0 OR r.pixel_height<=0
                  OR r.pixel_x+r.pixel_width>r.reference_width
                  OR r.pixel_y+r.pixel_height>r.reference_height
                  OR (r.layout_sha256!='' AND
                      (length(r.layout_sha256)!=64 OR
                       r.layout_sha256 GLOB '*[^a-fA-F0-9]*'))
                  OR json_valid(r.compatible_layout_hashes_json)=0
                  OR json_valid(r.tags_json)=0
               ORDER BY r.id"""
        )

        supported_fingerprint_algorithms = (
            "'file_sha256','rgba_sha256','rgb_sha256','alpha_sha256',"
            "'phash64','alpha_phash64'"
        )
        unsupported_fingerprints: dict[str, Any] = {}
        for table in ("image_fingerprints", "atlas_region_fingerprints"):
            result = {"count": 0, "examples": []}
            try:
                for row in self.connection.execute(
                    f"""SELECT id FROM {table}
                        WHERE algorithm NOT IN ({supported_fingerprint_algorithms})
                           OR algorithm_version>1
                        ORDER BY id"""
                ):
                    result["count"] += 1
                    if len(result["examples"]) < max_examples:
                        result["examples"].append(str(row[0]))
            except sqlite3.DatabaseError:
                continue
            if result["count"]:
                unsupported_fingerprints[table] = result

        ambiguous_identities = {"count": 0, "examples": []}
        try:
            rows = self.connection.execute(
                """SELECT MIN(t.id) AS example_id
                   FROM textures t JOIN games g ON g.id=t.game_id
                   WHERE t.source_kind='replacement'
                   GROUP BY g.disc_serial COLLATE NOCASE,
                            g.executable_crc COLLATE NOCASE,
                            g.region COLLATE NOCASE,g.revision COLLATE NOCASE,
                            t.pcsx2_identifier COLLATE NOCASE,
                            t.pcsx2_filename COLLATE NOCASE
                   HAVING COUNT(DISTINCT t.id)>1 ORDER BY example_id"""
            )
            for row in rows:
                ambiguous_identities["count"] += 1
                if len(ambiguous_identities["examples"]) < max_examples:
                    ambiguous_identities["examples"].append(str(row["example_id"]))
        except sqlite3.DatabaseError:
            pass

        missing_file_count = 0
        missing_file_examples: list[dict[str, str]] = []
        file_sources = [("textures", "id", "local_path", None)]
        versions_exist = self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='texture_file_versions'"
        ).fetchone()
        if versions_exist is not None:
            file_sources.append(
                ("texture_file_versions", "id", "local_path", "available=1")
            )
        for table, id_column, path_column, condition in file_sources:
            where = f"{path_column} != ''"
            if condition:
                where += f" AND {condition}"
            rows = self.connection.execute(
                f"""SELECT {id_column} FROM {table}
                    WHERE {where} AND catalog_file_available({path_column})=0"""
            )
            for row in rows:
                missing_file_count += 1
                if len(missing_file_examples) < max_examples:
                    missing_file_examples.append({
                        "table": table,
                        "id": str(row[0]),
                    })

        return {
            "ok": integrity_error_count == 0 and foreign_key_violation_count == 0
            and all(check["count"] == 0 for check in domain_checks.values()),
            "integrity_check": {
                "ok": integrity_error_count == 0,
                "error_count": integrity_error_count,
                "errors": integrity_errors,
            },
            "foreign_key_check": {
                "ok": foreign_key_violation_count == 0,
                "violation_count": foreign_key_violation_count,
                "violations": foreign_key_violations,
            },
            "domain_checks": domain_checks,
            "ambiguous_identities": ambiguous_identities,
            "unsupported_fingerprint_metadata": unsupported_fingerprints,
            "missing_files": {
                "count": missing_file_count,
                "examples": missing_file_examples,
            },
        }

    def _require_separate_export_destination(self, destination: Path) -> None:
        source_filename = self.connection.execute("PRAGMA database_list").fetchone()["file"]
        if not source_filename:
            return
        try:
            same_path = os.path.samefile(destination, source_filename)
        except (FileNotFoundError, OSError):
            same_path = os.path.normcase(os.path.realpath(destination)) == os.path.normcase(
                os.path.realpath(source_filename)
            )
        if same_path:
            raise ValueError("An export must use a separate SQLite database file.")

    def __enter__(self) -> "SQLiteCatalog":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        savepoint = f"catalog_{uuid.uuid4().hex}"
        nested = self.connection.in_transaction
        self.connection.execute(
            f"SAVEPOINT {savepoint}" if nested else "BEGIN IMMEDIATE"
        )
        try:
            yield self.connection
        except BaseException:
            if nested:
                self.connection.execute(f"ROLLBACK TO {savepoint}")
                self.connection.execute(f"RELEASE {savepoint}")
            else:
                self.connection.rollback()
            raise
        else:
            if nested:
                self.connection.execute(f"RELEASE {savepoint}")
            else:
                self.connection.commit()

    def _initialize(self) -> None:
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ValueError(f"Unsupported SQLite catalog schema version: {version}")
        if version == 1:
            self._migrate_v1_to_v2()
            version = 2
        if version == 2:
            self._migrate_v2_to_v3()
            version = 3
        if version == 3:
            self._migrate_v3_to_v4()
            version = 4
        if version == 4:
            self._migrate_v4_to_v5()
            version = 5
        if version == 5:
            self._migrate_v5_to_v6()
            version = 6
        if version == 6:
            self._migrate_v6_to_v7()
            version = 7
        if version == 7:
            self._migrate_v7_to_v8()
            version = 8
        if version == 8:
            self._migrate_v8_to_v9()
            version = 9
        if version == 9:
            self._migrate_v9_to_v10()
            version = 10
        if version == 10:
            self._migrate_v10_to_v11()
            version = 11
        if version == 11:
            self._migrate_v11_to_v12()
            version = 12
        if version == 12:
            self._migrate_v12_to_v13()
            version = 13
        if version == 13:
            self._migrate_v13_to_v14()
            version = 14
        if version == 14:
            self._migrate_v14_to_v15()
            version = 15
        if version == 15:
            self._migrate_v15_to_v16()
            version = 16
        if version == 16:
            self._migrate_v16_to_v17()
            version = 17
        if version == 17:
            self._migrate_v17_to_v18()
            version = 18
        if version == 18:
            self._migrate_v18_to_v19()
            version = 19
        if version == 19:
            self._migrate_v19_to_v20()
            version = 20
        if version == 20:
            self._migrate_v20_to_v21()
            version = 21
        if version == 21:
            self._migrate_v21_to_v22()
            version = 22
        if version == 22:
            self._migrate_v22_to_v23()
            version = 23
        if version == SCHEMA_VERSION:
            self._validate_schema()
            self.fts5_available = self._enable_fts and self._has_fts()
            return
        schema = """
                CREATE TABLE games (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    disc_serial TEXT NOT NULL DEFAULT '',
                    executable_crc TEXT NOT NULL DEFAULT '',
                    region TEXT NOT NULL DEFAULT '',
                    revision TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX games_serial_idx ON games(disc_serial);
                CREATE INDEX games_crc_idx ON games(executable_crc);
                CREATE INDEX games_region_revision_idx ON games(region, revision);
                CREATE TABLE game_titles (
                    game_id TEXT NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    normalized_title TEXT NOT NULL,
                    PRIMARY KEY (game_id, normalized_title)
                );
                CREATE TABLE textures (
                    id TEXT PRIMARY KEY,
                    game_id TEXT NOT NULL REFERENCES games(id),
                    pcsx2_filename TEXT NOT NULL,
                    pcsx2_identifier TEXT NOT NULL,
                    pcsx2_identifier_explicit INTEGER NOT NULL DEFAULT 0
                        CHECK(pcsx2_identifier_explicit IN (0, 1)),
                    local_path TEXT NOT NULL DEFAULT '',
                    local_path_key TEXT NOT NULL DEFAULT '',
                    file_sha256 TEXT NOT NULL DEFAULT '',
                    decoded_pixel_hash TEXT NOT NULL DEFAULT '',
                    rgb_hash TEXT NOT NULL DEFAULT '',
                    alpha_hash TEXT NOT NULL DEFAULT '',
                    perceptual_hash TEXT NOT NULL DEFAULT '',
                    width INTEGER,
                    height INTEGER,
                    image_format TEXT NOT NULL DEFAULT '',
                    alpha INTEGER CHECK(alpha IN (0, 1) OR alpha IS NULL),
                    transparency_json TEXT,
                    palette_json TEXT,
                    mipmap_count INTEGER,
                    description TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    source_kind TEXT NOT NULL DEFAULT '',
                    folder TEXT NOT NULL DEFAULT '',
                    alpha_behavior TEXT NOT NULL DEFAULT '',
                    alpha_notes TEXT NOT NULL DEFAULT '',
                    file_size INTEGER,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX textures_game_idx ON textures(game_id);
                CREATE INDEX textures_file_hash_idx ON textures(file_sha256);
                CREATE INDEX textures_pixel_hash_idx ON textures(decoded_pixel_hash);
                CREATE INDEX textures_identifier_idx ON textures(pcsx2_identifier);
                CREATE INDEX textures_replacement_target_idx
                    ON textures(pcsx2_identifier COLLATE NOCASE, pcsx2_filename COLLATE NOCASE);
                CREATE INDEX textures_path_idx ON textures(local_path);
                CREATE INDEX textures_path_key_idx ON textures(local_path_key);
                CREATE INDEX textures_dimensions_idx ON textures(width, height);
                CREATE INDEX textures_format_idx ON textures(image_format);
                CREATE TABLE texture_hashes (
                    texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY (texture_id, kind, value)
                );
                CREATE INDEX texture_hash_value_idx ON texture_hashes(kind, value);
                CREATE TABLE visual_assets (
                    id TEXT PRIMARY KEY,
                    decoded_pixel_hash TEXT NOT NULL UNIQUE,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE visual_asset_textures (
                    visual_asset_id TEXT NOT NULL REFERENCES visual_assets(id) ON DELETE CASCADE,
                    texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                    PRIMARY KEY (visual_asset_id, texture_id)
                );
                CREATE TABLE texture_relationships (
                    source_texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                    target_texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                    relation_type TEXT NOT NULL,
                    PRIMARY KEY (source_texture_id, target_texture_id, relation_type),
                    CHECK(source_texture_id != target_texture_id)
                );
                CREATE INDEX texture_relationships_target_idx
                    ON texture_relationships(target_texture_id, relation_type, source_texture_id);
                CREATE TABLE search_terms (
                    texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                    term TEXT NOT NULL,
                    PRIMARY KEY (texture_id, term)
                );
                CREATE INDEX search_terms_term_idx ON search_terms(term, texture_id);
                CREATE TABLE folders (
                    name TEXT PRIMARY KEY
                );
                CREATE TABLE contributors (
                    id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL
                );
                CREATE TABLE record_revisions (
                    id INTEGER PRIMARY KEY,
                    texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                    contributor_id TEXT REFERENCES contributors(id) ON DELETE SET NULL,
                    revision INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    payload_json TEXT NOT NULL,
                    moderation_status TEXT NOT NULL DEFAULT 'unreviewed'
                        CHECK(moderation_status IN ('unreviewed', 'accepted', 'rejected')),
                    UNIQUE(texture_id, revision)
                );
                PRAGMA user_version = 4;
            """
        try:
            self.connection.executescript("BEGIN IMMEDIATE;\n" + schema + "\nCOMMIT;")
        except sqlite3.Error:
            self.connection.rollback()
            raise
        self._migrate_v4_to_v5()
        self._migrate_v5_to_v6()
        self._migrate_v6_to_v7()
        self._migrate_v7_to_v8()
        self._migrate_v8_to_v9()
        self._migrate_v9_to_v10()
        self._migrate_v10_to_v11()
        self._migrate_v11_to_v12()
        self._migrate_v12_to_v13()
        self._migrate_v13_to_v14()
        self._migrate_v14_to_v15()
        self._migrate_v15_to_v16()
        self._migrate_v16_to_v17()
        self._migrate_v17_to_v18()
        self._migrate_v18_to_v19()
        self._migrate_v19_to_v20()
        self._migrate_v20_to_v21()
        self._migrate_v21_to_v22()
        self._migrate_v22_to_v23()
        self.fts5_available = self._create_fts() if self._enable_fts else False

    def _migrate_v1_to_v2(self) -> None:
        try:
            self._validate_schema(schema_version=1)
            with self.transaction() as connection:
                connection.execute(
                    "ALTER TABLE textures ADD COLUMN local_path_key TEXT NOT NULL DEFAULT ''"
                )
                connection.execute(
                    "UPDATE textures SET local_path_key=catalog_path_key(local_path)"
                )
                connection.execute(
                    "CREATE INDEX textures_path_key_idx ON textures(local_path_key)"
                )
                connection.execute("PRAGMA user_version = 2")
        except sqlite3.Error as error:
            raise ValueError("Could not migrate SQLite catalog schema version 1 to 2.") from error

    def _migrate_v2_to_v3(self) -> None:
        try:
            self._validate_schema(schema_version=2)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE INDEX textures_replacement_target_idx
                       ON textures(pcsx2_identifier COLLATE NOCASE,
                                   pcsx2_filename COLLATE NOCASE)"""
                )
                connection.execute("PRAGMA user_version = 3")
        except sqlite3.Error as error:
            raise ValueError("Could not migrate SQLite catalog schema version 2 to 3.") from error

    def _migrate_v3_to_v4(self) -> None:
        try:
            self._validate_schema(schema_version=3)
            with self.transaction() as connection:
                connection.execute(
                    """ALTER TABLE textures ADD COLUMN pcsx2_identifier_explicit
                       INTEGER NOT NULL DEFAULT 0 CHECK(pcsx2_identifier_explicit IN (0, 1))"""
                )
                connection.execute(
                    "UPDATE textures SET pcsx2_identifier_explicit=1"
                )
                connection.execute("PRAGMA user_version = 4")
        except sqlite3.Error as error:
            raise ValueError("Could not migrate SQLite catalog schema version 3 to 4.") from error

    def _migrate_v4_to_v5(self) -> None:
        try:
            self._validate_schema(schema_version=4)
            with self.transaction() as connection:
                self._create_entity_schema(connection)
                connection.execute("PRAGMA user_version = 5")
        except sqlite3.Error as error:
            raise ValueError("Could not migrate SQLite catalog schema version 4 to 5.") from error

    def _migrate_v5_to_v6(self) -> None:
        try:
            self._validate_schema(schema_version=5)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE TABLE entity_identity_mappings(
                           source_entity_id TEXT PRIMARY KEY,
                           target_entity_id TEXT NOT NULL
                             REFERENCES entities(id) ON DELETE CASCADE,
                           source_type_id TEXT NOT NULL,
                           mapped_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                       )"""
                )
                connection.execute(
                    "CREATE INDEX entity_identity_target_idx "
                    "ON entity_identity_mappings(target_entity_id)"
                )
                connection.execute("PRAGMA user_version = 6")
        except sqlite3.Error as error:
            raise ValueError("Could not migrate SQLite catalog schema version 5 to 6.") from error

    def _migrate_v6_to_v7(self) -> None:
        try:
            self._validate_schema(schema_version=6)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE TABLE catalog_metadata(
                           key TEXT PRIMARY KEY,
                           value TEXT NOT NULL
                       )"""
                )
                connection.execute(
                    "INSERT INTO catalog_metadata(key,value) VALUES ('catalog_uuid',?)",
                    (str(uuid.uuid4()),),
                )
                connection.execute("PRAGMA user_version = 7")
        except sqlite3.Error as error:
            raise ValueError("Could not migrate SQLite catalog schema version 6 to 7.") from error

    def _migrate_v7_to_v8(self) -> None:
        try:
            self._validate_schema(schema_version=7)
            self.connection.executescript(
                "BEGIN IMMEDIATE;\n"
                + """
                    CREATE TABLE IF NOT EXISTS texture_file_versions(
                        id TEXT PRIMARY KEY,
                        texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                        local_path TEXT NOT NULL,
                        local_path_key TEXT NOT NULL,
                        file_sha256 TEXT NOT NULL DEFAULT '',
                        decoded_pixel_hash TEXT NOT NULL DEFAULT '',
                        rgb_hash TEXT NOT NULL DEFAULT '',
                        alpha_hash TEXT NOT NULL DEFAULT '',
                        perceptual_hash TEXT NOT NULL DEFAULT '',
                        width INTEGER,
                        height INTEGER,
                        image_format TEXT NOT NULL DEFAULT '',
                        alpha INTEGER CHECK(alpha IN (0, 1) OR alpha IS NULL),
                        transparency_json TEXT,
                        palette_json TEXT,
                        mipmap_count INTEGER,
                        source_kind TEXT NOT NULL DEFAULT '',
                        classification TEXT NOT NULL DEFAULT 'unknown'
                            CHECK(classification IN ('original', 'replacement', 'unknown')),
                        file_size INTEGER,
                        available INTEGER NOT NULL DEFAULT 0 CHECK(available IN (0, 1)),
                        UNIQUE(texture_id, local_path_key, file_sha256)
                    );
                    CREATE INDEX IF NOT EXISTS texture_file_versions_texture_idx
                        ON texture_file_versions(texture_id, id);
                    CREATE INDEX IF NOT EXISTS texture_file_versions_path_idx
                        ON texture_file_versions(local_path_key);
                    CREATE INDEX IF NOT EXISTS texture_file_versions_hash_idx
                        ON texture_file_versions(file_sha256);
                    INSERT OR IGNORE INTO texture_file_versions(
                        id,texture_id,local_path,local_path_key,file_sha256,
                        decoded_pixel_hash,rgb_hash,alpha_hash,perceptual_hash,
                        width,height,image_format,alpha,transparency_json,palette_json,
                        mipmap_count,source_kind,classification,file_size,available
                    )
                    SELECT 'legacy:' || id,id,local_path,local_path_key,file_sha256,
                           decoded_pixel_hash,rgb_hash,alpha_hash,perceptual_hash,
                           width,height,image_format,alpha,transparency_json,palette_json,
                           mipmap_count,source_kind,
                           CASE source_kind WHEN 'replacement' THEN 'replacement'
                                WHEN 'dump' THEN 'original' ELSE 'unknown' END,
                           file_size,catalog_file_available(local_path)
                    FROM textures WHERE local_path<>'';
                    CREATE TABLE IF NOT EXISTS scan_undo_added(
                        action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                        game_id TEXT NOT NULL, record_number INTEGER NOT NULL,
                        after_json TEXT, PRIMARY KEY(action_id,texture_id)
                    );
                    CREATE TABLE IF NOT EXISTS scan_undo_paths(
                        action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                        before_path TEXT NOT NULL, after_path TEXT NOT NULL,
                        PRIMARY KEY(action_id,texture_id)
                    );
                    CREATE TABLE IF NOT EXISTS scan_undo_games(
                        action_id TEXT NOT NULL, game_id TEXT NOT NULL,
                        PRIMARY KEY(action_id,game_id)
                    );
                    CREATE TABLE IF NOT EXISTS scan_undo_folders(
                        action_id TEXT NOT NULL, name TEXT NOT NULL,
                        PRIMARY KEY(action_id,name)
                    );
                    CREATE TABLE IF NOT EXISTS scan_undo_assets(
                        action_id TEXT NOT NULL, asset_id TEXT NOT NULL,
                        PRIMARY KEY(action_id,asset_id)
                    );
                    CREATE TABLE IF NOT EXISTS scan_undo_relationships(
                        action_id TEXT NOT NULL, source_id TEXT NOT NULL,
                        target_id TEXT NOT NULL, relation_type TEXT NOT NULL,
                        PRIMARY KEY(action_id,source_id,target_id,relation_type)
                    );
                    CREATE TABLE IF NOT EXISTS scan_undo_versions(
                        action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                        version_id TEXT NOT NULL,
                        PRIMARY KEY(action_id,version_id)
                    );
                    PRAGMA user_version=8;
                    """
                + "\nCOMMIT;"
            )
        except sqlite3.Error as error:
            self.connection.rollback()
            raise ValueError("Could not migrate SQLite catalog schema version 7 to 8.") from error

    def _migrate_v8_to_v9(self) -> None:
        try:
            self._validate_schema(schema_version=8)
            self.connection.executescript(
                """BEGIN IMMEDIATE;
                   CREATE TABLE IF NOT EXISTS scan_undo_version_states(
                       action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                       version_id TEXT NOT NULL,
                       before_available INTEGER NOT NULL CHECK(before_available IN (0, 1)),
                       after_available INTEGER NOT NULL CHECK(after_available IN (0, 1)),
                       PRIMARY KEY(action_id,version_id)
                   );
                   PRAGMA user_version=9;
                   COMMIT;"""
            )
        except sqlite3.Error as error:
            self.connection.rollback()
            raise ValueError("Could not migrate SQLite catalog schema version 8 to 9.") from error

    def _migrate_v9_to_v10(self) -> None:
        try:
            self._validate_schema(schema_version=9)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS image_fingerprints(
                           id TEXT PRIMARY KEY,
                           texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                           file_version_id TEXT REFERENCES texture_file_versions(id)
                             ON DELETE CASCADE,
                           image_role TEXT NOT NULL DEFAULT 'unknown'
                             CHECK(image_role IN ('original','replacement','unknown')),
                           algorithm TEXT NOT NULL,
                           algorithm_version INTEGER NOT NULL CHECK(algorithm_version >= 0),
                           digest TEXT NOT NULL,
                           source_file_sha256 TEXT NOT NULL DEFAULT '',
                           width INTEGER,
                           height INTEGER,
                           characteristics_json TEXT NOT NULL DEFAULT '{}'
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS image_fingerprints_exact_idx
                       ON image_fingerprints(algorithm,algorithm_version,digest)"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS image_fingerprints_texture_idx
                       ON image_fingerprints(texture_id,file_version_id,algorithm)"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS image_fingerprint_bands(
                           fingerprint_id TEXT NOT NULL
                             REFERENCES image_fingerprints(id) ON DELETE CASCADE,
                           band_number INTEGER NOT NULL,
                           band_value TEXT NOT NULL,
                           PRIMARY KEY(fingerprint_id,band_number)
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS image_fingerprint_bands_lookup_idx
                       ON image_fingerprint_bands(band_number,band_value,fingerprint_id)"""
                )
                algorithm_fields = {
                    "file_sha256": "file_sha256",
                    "decoded_pixel_hash": "rgba_sha256",
                    "rgb_hash": "rgb_sha256",
                    "alpha_hash": "alpha_sha256",
                    "perceptual_hash": "phash64",
                }
                for source_table in ("textures", "texture_file_versions"):
                    if source_table == "textures":
                        rows = connection.execute(
                            """SELECT t.id AS texture_id,NULL AS file_version_id,
                                      t.source_kind AS source_kind,t.width,t.height,
                                      t.file_sha256,t.decoded_pixel_hash,t.rgb_hash,
                                      t.alpha_hash,t.perceptual_hash
                               FROM textures t"""
                        )
                    else:
                        rows = connection.execute(
                            """SELECT v.texture_id,v.id AS file_version_id,
                                      v.source_kind,v.width,v.height,v.file_sha256,
                                      v.decoded_pixel_hash,v.rgb_hash,v.alpha_hash,
                                      v.perceptual_hash
                               FROM texture_file_versions v"""
                        )
                    for row in rows:
                        image_role = (
                            "replacement" if row["source_kind"] == "replacement"
                            else "original" if row["source_kind"] == "dump" else "unknown"
                        )
                        for field, algorithm in algorithm_fields.items():
                            digest = str(row[field] or "").lower()
                            if not digest:
                                continue
                            fingerprint_id = self._image_fingerprint_id(
                                row["texture_id"], row["file_version_id"], image_role,
                                algorithm, 0, digest, "",
                            )
                            connection.execute(
                                """INSERT OR IGNORE INTO image_fingerprints(
                                       id,texture_id,file_version_id,image_role,algorithm,
                                       algorithm_version,digest,width,height
                                   ) VALUES(?,?,?,?,?,0,?,?,?)""",
                                (
                                    fingerprint_id, row["texture_id"],
                                    row["file_version_id"], image_role, algorithm,
                                    digest, row["width"], row["height"],
                                ),
                            )
                connection.execute("PRAGMA user_version=10")
        except sqlite3.Error as error:
            raise ValueError("Could not migrate SQLite catalog schema version 9 to 10.") from error

    def _migrate_v10_to_v11(self) -> None:
        try:
            self._validate_schema(schema_version=10)
            with self.transaction() as connection:
                columns = {
                    row["name"] for row in connection.execute(
                        "PRAGMA table_info(texture_file_versions)"
                    )
                }
                if "file_mtime_ns" not in columns:
                    connection.execute(
                        "ALTER TABLE texture_file_versions ADD COLUMN file_mtime_ns INTEGER"
                    )
                if "file_ctime_ns" not in columns:
                    connection.execute(
                        "ALTER TABLE texture_file_versions ADD COLUMN file_ctime_ns INTEGER"
                    )
                if "file_inode" not in columns:
                    connection.execute(
                        "ALTER TABLE texture_file_versions ADD COLUMN file_inode INTEGER"
                    )
                connection.execute("PRAGMA user_version=11")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 10 to 11."
            ) from error

    def _migrate_v11_to_v12(self) -> None:
        try:
            self._validate_schema(schema_version=11)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS atlas_regions(
                           id TEXT PRIMARY KEY,
                           texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                           file_version_id TEXT REFERENCES texture_file_versions(id)
                             ON DELETE SET NULL,
                           image_role TEXT NOT NULL DEFAULT 'unknown'
                             CHECK(image_role IN ('original','replacement','unknown')),
                           layout_sha256 TEXT NOT NULL DEFAULT '',
                           reference_width INTEGER NOT NULL CHECK(reference_width > 0),
                           reference_height INTEGER NOT NULL CHECK(reference_height > 0),
                           x_norm REAL NOT NULL CHECK(x_norm >= 0 AND x_norm < 1),
                           y_norm REAL NOT NULL CHECK(y_norm >= 0 AND y_norm < 1),
                           width_norm REAL NOT NULL CHECK(width_norm > 0 AND width_norm <= 1),
                           height_norm REAL NOT NULL CHECK(height_norm > 0 AND height_norm <= 1),
                           pixel_x INTEGER NOT NULL CHECK(pixel_x >= 0),
                           pixel_y INTEGER NOT NULL CHECK(pixel_y >= 0),
                           pixel_width INTEGER NOT NULL CHECK(pixel_width > 0),
                           pixel_height INTEGER NOT NULL CHECK(pixel_height > 0),
                           name TEXT NOT NULL,
                           description TEXT NOT NULL DEFAULT '',
                           usage_context TEXT NOT NULL DEFAULT '',
                           confirmation_status TEXT NOT NULL DEFAULT 'unverified'
                             CHECK(confirmation_status IN ('confirmed','suggested','unverified')),
                           layout_status TEXT NOT NULL DEFAULT 'review_required'
                             CHECK(layout_status IN
                               ('compatible','review_required','incompatible')),
                           compatible_layout_hashes_json TEXT NOT NULL DEFAULT '[]',
                           tags_json TEXT NOT NULL DEFAULT '[]',
                           visible INTEGER NOT NULL DEFAULT 1 CHECK(visible IN (0,1)),
                           contributor_id TEXT REFERENCES contributors(id) ON DELETE SET NULL,
                           revision INTEGER NOT NULL DEFAULT 1 CHECK(revision > 0),
                           created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                           updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                           metadata_json TEXT NOT NULL DEFAULT '{}',
                           CHECK(pixel_x + pixel_width <= reference_width),
                           CHECK(pixel_y + pixel_height <= reference_height),
                           CHECK(x_norm + width_norm <= 1.000000001),
                           CHECK(y_norm + height_norm <= 1.000000001)
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS atlas_regions_texture_idx
                       ON atlas_regions(texture_id,visible,id)"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS atlas_regions_version_idx
                       ON atlas_regions(file_version_id,layout_sha256)"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS atlas_region_entities(
                           region_id TEXT NOT NULL REFERENCES atlas_regions(id) ON DELETE CASCADE,
                           entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                           role_id TEXT NOT NULL REFERENCES texture_roles(id),
                           usage_context TEXT NOT NULL DEFAULT '',
                           confirmation_status TEXT NOT NULL DEFAULT 'unverified'
                             CHECK(confirmation_status IN ('confirmed','suggested','unverified')),
                           contributor_id TEXT REFERENCES contributors(id) ON DELETE SET NULL,
                           PRIMARY KEY(region_id,entity_id,role_id,usage_context)
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS atlas_region_entities_entity_idx
                       ON atlas_region_entities(entity_id,region_id)"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS atlas_region_categories(
                           region_id TEXT NOT NULL REFERENCES atlas_regions(id) ON DELETE CASCADE,
                           category_id TEXT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                           confirmation_status TEXT NOT NULL DEFAULT 'unverified'
                             CHECK(confirmation_status IN ('confirmed','suggested','unverified')),
                           contributor_id TEXT REFERENCES contributors(id) ON DELETE SET NULL,
                           PRIMARY KEY(region_id,category_id)
                       )"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS atlas_region_search_terms(
                           region_id TEXT NOT NULL REFERENCES atlas_regions(id) ON DELETE CASCADE,
                           texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                           term TEXT NOT NULL,
                           PRIMARY KEY(region_id,term)
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS atlas_region_search_terms_lookup_idx
                       ON atlas_region_search_terms(term,texture_id,region_id)"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS atlas_region_revisions(
                           id INTEGER PRIMARY KEY,
                           region_id TEXT NOT NULL,
                           contributor_id TEXT REFERENCES contributors(id) ON DELETE SET NULL,
                           revision INTEGER NOT NULL CHECK(revision > 0),
                           created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                           payload_json TEXT NOT NULL,
                           confirmation_status TEXT NOT NULL DEFAULT 'unverified'
                             CHECK(confirmation_status IN ('confirmed','suggested','unverified')),
                           UNIQUE(region_id,revision)
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS atlas_region_revisions_region_idx
                       ON atlas_region_revisions(region_id,revision)"""
                )
                connection.execute("PRAGMA user_version=12")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 11 to 12."
            ) from error

    def _migrate_v12_to_v13(self) -> None:
        try:
            self._validate_schema(schema_version=12)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS atlas_region_fingerprints(
                           id TEXT PRIMARY KEY,
                           region_id TEXT NOT NULL REFERENCES atlas_regions(id)
                             ON DELETE CASCADE,
                           layout_sha256 TEXT NOT NULL,
                           algorithm TEXT NOT NULL,
                           algorithm_version INTEGER NOT NULL CHECK(algorithm_version >= 0),
                           digest TEXT NOT NULL,
                           width INTEGER NOT NULL CHECK(width > 0),
                           height INTEGER NOT NULL CHECK(height > 0),
                           characteristics_json TEXT NOT NULL DEFAULT '{}',
                           UNIQUE(region_id,layout_sha256,algorithm,algorithm_version)
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS atlas_region_fingerprints_exact_idx
                       ON atlas_region_fingerprints(algorithm,algorithm_version,digest)"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS atlas_region_fingerprints_region_idx
                       ON atlas_region_fingerprints(region_id,layout_sha256,algorithm)"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS atlas_region_fingerprint_bands(
                           fingerprint_id TEXT NOT NULL
                             REFERENCES atlas_region_fingerprints(id) ON DELETE CASCADE,
                           band_number INTEGER NOT NULL,
                           band_value TEXT NOT NULL,
                           PRIMARY KEY(fingerprint_id,band_number)
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS atlas_region_fingerprint_bands_lookup_idx
                       ON atlas_region_fingerprint_bands(
                           band_number,band_value,fingerprint_id
                       )"""
                )
                connection.execute("PRAGMA user_version=13")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 12 to 13."
            ) from error

    def _migrate_v13_to_v14(self) -> None:
        try:
            self._validate_schema(schema_version=13)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS semantic_folder_rejections(
                           texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                           version_id TEXT NOT NULL
                             REFERENCES texture_file_versions(id) ON DELETE CASCADE,
                           category_id TEXT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                           folder_component TEXT NOT NULL,
                           path_key TEXT NOT NULL,
                           PRIMARY KEY(
                               texture_id,version_id,category_id,folder_component,path_key
                           )
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS semantic_folder_rejections_version_idx
                       ON semantic_folder_rejections(version_id,category_id)"""
                )
                connection.execute("PRAGMA user_version=14")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 13 to 14."
            ) from error

    def _migrate_v14_to_v15(self) -> None:
        try:
            self._validate_schema(schema_version=14)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS texture_relationships_target_idx
                       ON texture_relationships(
                           target_texture_id,relation_type,source_texture_id
                       )"""
                )
                connection.execute("PRAGMA user_version=15")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 14 to 15."
            ) from error

    def _migrate_v15_to_v16(self) -> None:
        try:
            self._validate_schema(schema_version=15)
            with self.transaction() as connection:
                columns = {
                    row["name"] for row in connection.execute(
                        "PRAGMA table_info(texture_file_versions)"
                    )
                }
                additions = {
                    "classification_status": "TEXT NOT NULL DEFAULT 'unverified' "
                        "CHECK(classification_status IN ('unverified','suggested','confirmed'))",
                    "workflow_status": "TEXT NOT NULL DEFAULT 'unverified' "
                        "CHECK(workflow_status IN ('unverified','suggested','confirmed'))",
                    "dump_organization": "TEXT NOT NULL DEFAULT 'unknown' "
                        "CHECK(dump_organization IN ('unknown','organized','unorganized'))",
                    "replacement_location": "TEXT NOT NULL DEFAULT 'unknown' "
                        "CHECK(replacement_location IN "
                        "('unknown','active','inactive','backup','work in progress'))",
                    "classification_revision": "INTEGER NOT NULL DEFAULT 0 "
                        "CHECK(classification_revision >= 0)",
                }
                for name, definition in additions.items():
                    if name not in columns:
                        connection.execute(
                            f"ALTER TABLE texture_file_versions ADD COLUMN {name} {definition}"
                        )
                if "classification_status" not in columns:
                    connection.execute(
                        """UPDATE texture_file_versions SET classification_status='suggested'
                           WHERE classification!='unknown'"""
                    )
                connection.execute("PRAGMA user_version=16")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 15 to 16."
            ) from error

    def _migrate_v16_to_v17(self) -> None:
        try:
            self._validate_schema(schema_version=16)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS scan_undo_version_reviews(
                           action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                           version_id TEXT NOT NULL, classification_revision INTEGER NOT NULL,
                           PRIMARY KEY(action_id,version_id)
                       )"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS scan_undo_version_evidence(
                           action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                           version_id TEXT NOT NULL, before_json TEXT NOT NULL,
                           after_json TEXT NOT NULL, PRIMARY KEY(action_id,version_id)
                       )"""
                )
                connection.execute("PRAGMA user_version=17")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 16 to 17."
            ) from error

    def _migrate_v17_to_v18(self) -> None:
        try:
            self._validate_schema(schema_version=17)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS texture_image_content_suggestions(
                           texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                           category_id TEXT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                           confidence REAL NOT NULL CHECK(confidence >= 0 AND confidence <= 1),
                           evidence_json TEXT NOT NULL,
                           status TEXT NOT NULL CHECK(status IN ('suggested','rejected','confirmed')),
                           PRIMARY KEY(texture_id,category_id)
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS texture_image_content_suggestions_review_idx
                       ON texture_image_content_suggestions(
                           status,confidence DESC,texture_id,category_id
                       )"""
                )
                connection.execute("PRAGMA user_version=18")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 17 to 18."
            ) from error

    def _migrate_v18_to_v19(self) -> None:
        try:
            self._validate_schema(schema_version=18)
            with self.transaction() as connection:
                columns = {
                    row["name"] for row in connection.execute(
                        "PRAGMA table_info(texture_image_content_suggestions)"
                    )
                }
                if "details_json" not in columns:
                    connection.execute(
                        """ALTER TABLE texture_image_content_suggestions
                           ADD COLUMN details_json TEXT NOT NULL DEFAULT '{}'"""
                    )
                connection.execute("PRAGMA user_version=19")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 18 to 19."
            ) from error

    def _migrate_v19_to_v20(self) -> None:
        try:
            self._validate_schema(schema_version=19)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS catalog_correction_exceptions(
                           texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                           correction_kind TEXT NOT NULL
                             CHECK(correction_kind IN ('description','source')),
                           evidence_signature TEXT NOT NULL,
                           PRIMARY KEY(texture_id,correction_kind,evidence_signature)
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS catalog_correction_exceptions_lookup_idx
                       ON catalog_correction_exceptions(
                           correction_kind,evidence_signature,texture_id
                       )"""
                )
                connection.execute("PRAGMA user_version=20")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 19 to 20."
            ) from error

    def _migrate_v20_to_v21(self) -> None:
        try:
            self._validate_schema(schema_version=20)
            with self.transaction() as connection:
                columns = {
                    row["name"] for row in connection.execute(
                        "PRAGMA table_info(texture_file_versions)"
                    )
                }
                additions = {
                    "notes": "TEXT NOT NULL DEFAULT ''",
                    "confidence": "REAL CHECK(confidence IS NULL OR "
                        "(confidence >= 0 AND confidence <= 1))",
                    "provenance_json": "TEXT NOT NULL DEFAULT '{}'",
                }
                for name, definition in additions.items():
                    if name not in columns:
                        connection.execute(
                            f"ALTER TABLE texture_file_versions ADD COLUMN {name} {definition}"
                        )
                connection.execute("PRAGMA user_version=21")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 20 to 21."
            ) from error

    def _migrate_v21_to_v22(self) -> None:
        try:
            self._validate_schema(schema_version=21)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS scan_recognition_reviews(
                           scan_id TEXT NOT NULL,
                           sequence INTEGER NOT NULL CHECK(sequence > 0),
                           record_number INTEGER NOT NULL CHECK(record_number > 0),
                           record_signature TEXT NOT NULL,
                           evidence_signature TEXT NOT NULL,
                           status TEXT NOT NULL
                             CHECK(status IN ('suggested','confirmed','corrected','rejected')),
                           stale INTEGER NOT NULL DEFAULT 0 CHECK(stale IN (0,1)),
                           record_json TEXT NOT NULL,
                           suggestion_json TEXT NOT NULL,
                           correction_json TEXT,
                           observed_folder TEXT NOT NULL DEFAULT '',
                           search_text TEXT NOT NULL DEFAULT '',
                           texture_id TEXT NOT NULL DEFAULT '',
                           integration_action TEXT NOT NULL DEFAULT '',
                           integration_reason TEXT NOT NULL DEFAULT '',
                           created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                           PRIMARY KEY(scan_id,sequence)
                       )"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS scan_recognition_reviews_queue_idx
                       ON scan_recognition_reviews(status,created_at DESC,scan_id,sequence)"""
                )
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS scan_recognition_reviews_search_idx
                       ON scan_recognition_reviews(search_text,created_at DESC)"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS scan_undo_recognition_documents(
                           action_id TEXT NOT NULL,
                           texture_id TEXT NOT NULL,
                           after_json TEXT NOT NULL,
                           PRIMARY KEY(action_id,texture_id)
                       )"""
                )
                connection.execute("PRAGMA user_version=22")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 21 to 22."
            ) from error

    def _migrate_v22_to_v23(self) -> None:
        try:
            self._validate_schema(schema_version=22)
            with self.transaction() as connection:
                connection.execute(
                    """CREATE INDEX IF NOT EXISTS scan_recognition_reviews_texture_idx
                       ON scan_recognition_reviews(
                           texture_id,integration_action,created_at DESC,scan_id,sequence
                       )"""
                )
                connection.execute("PRAGMA user_version=23")
        except sqlite3.Error as error:
            raise ValueError(
                "Could not migrate SQLite catalog schema version 22 to 23."
            ) from error

    def _set_catalog_identity(self, identity: str) -> None:
        if not isinstance(identity, str) or not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-"
            r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}", identity
        ):
            raise ValueError("Invalid source catalog identity.")
        self.connection.execute(
            """INSERT INTO catalog_metadata(key,value) VALUES ('catalog_uuid',?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (str(uuid.UUID(identity)),),
        )

    def _catalog_identity(self) -> str:
        row = self.connection.execute(
            "SELECT value FROM catalog_metadata WHERE key='catalog_uuid'"
        ).fetchone()
        if row is None:
            raise ValueError("Catalog identity metadata is missing.")
        return row["value"]

    @staticmethod
    def _create_entity_schema(connection: sqlite3.Connection) -> None:
        statements = (
            """CREATE TABLE entity_types(
                   id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                   description TEXT NOT NULL DEFAULT '', is_custom INTEGER NOT NULL DEFAULT 1
                     CHECK(is_custom IN (0,1)))""",
            """CREATE TABLE texture_roles(
                   id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                   description TEXT NOT NULL DEFAULT '', is_custom INTEGER NOT NULL DEFAULT 1
                     CHECK(is_custom IN (0,1)))""",
            """CREATE TABLE categories(
                   id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE,
                   parent_id TEXT REFERENCES categories(id) ON DELETE RESTRICT,
                   description TEXT NOT NULL DEFAULT '', is_custom INTEGER NOT NULL DEFAULT 1
                     CHECK(is_custom IN (0,1)),
                   UNIQUE(name, parent_id))""",
            """CREATE INDEX categories_parent_idx ON categories(parent_id, name COLLATE NOCASE)""",
            """CREATE TABLE entities(
                   id TEXT PRIMARY KEY,
                   entity_type_id TEXT NOT NULL REFERENCES entity_types(id),
                   name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                   confirmation_status TEXT NOT NULL DEFAULT 'unverified'
                     CHECK(confirmation_status IN ('confirmed','suggested','unverified')),
                   metadata_json TEXT NOT NULL DEFAULT '{}',
                   contributor_id TEXT REFERENCES contributors(id) ON DELETE SET NULL,
                   created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
            """CREATE INDEX entities_name_idx ON entities(name COLLATE NOCASE, id)""",
            """CREATE TABLE entity_aliases(
                   entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                   alias TEXT NOT NULL, normalized_alias TEXT NOT NULL,
                   PRIMARY KEY(entity_id, normalized_alias))""",
            """CREATE INDEX entity_aliases_name_idx ON entity_aliases(normalized_alias, entity_id)""",
            """CREATE TABLE entity_games(
                   entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                   game_id TEXT NOT NULL REFERENCES games(id) ON DELETE CASCADE,
                   PRIMARY KEY(entity_id, game_id))""",
            """CREATE INDEX entity_games_game_idx ON entity_games(game_id, entity_id)""",
            """CREATE TABLE entity_relation_types(
                   name TEXT PRIMARY KEY COLLATE NOCASE, hierarchical INTEGER NOT NULL DEFAULT 0
                     CHECK(hierarchical IN (0,1)),
                   is_custom INTEGER NOT NULL DEFAULT 1 CHECK(is_custom IN (0,1)))""",
            """CREATE TABLE entity_relationships(
                   source_entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                   target_entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                   relation_type TEXT NOT NULL COLLATE NOCASE
                     REFERENCES entity_relation_types(name),
                   metadata_json TEXT NOT NULL DEFAULT '{}',
                   PRIMARY KEY(source_entity_id, target_entity_id, relation_type),
                   CHECK(source_entity_id != target_entity_id))""",
            """CREATE INDEX entity_relationships_target_idx
                   ON entity_relationships(target_entity_id, relation_type)""",
            """CREATE TABLE texture_entity_associations(
                   id TEXT PRIMARY KEY,
                   texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                   entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                   role_id TEXT NOT NULL REFERENCES texture_roles(id),
                   usage_context TEXT NOT NULL DEFAULT '',
                   confirmation_status TEXT NOT NULL DEFAULT 'unverified'
                     CHECK(confirmation_status IN ('confirmed','suggested','unverified')),
                   metadata_json TEXT NOT NULL DEFAULT '{}',
                   contributor_id TEXT REFERENCES contributors(id) ON DELETE SET NULL,
                   UNIQUE(texture_id, entity_id, role_id, usage_context))""",
            """CREATE INDEX texture_entity_entity_idx
                   ON texture_entity_associations(entity_id, texture_id)""",
            """CREATE INDEX texture_entity_role_idx
                   ON texture_entity_associations(role_id, usage_context, texture_id)""",
            """CREATE TABLE texture_categories(
                   texture_id TEXT NOT NULL REFERENCES textures(id) ON DELETE CASCADE,
                   category_id TEXT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                   confirmation_status TEXT NOT NULL DEFAULT 'unverified'
                     CHECK(confirmation_status IN ('confirmed','suggested','unverified')),
                   contributor_id TEXT REFERENCES contributors(id) ON DELETE SET NULL,
                   PRIMARY KEY(texture_id, category_id))""",
            """CREATE INDEX texture_categories_category_idx
                   ON texture_categories(category_id, texture_id)""",
            """CREATE TABLE entity_categories(
                   entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                   category_id TEXT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                   PRIMARY KEY(entity_id, category_id))""",
            """CREATE TABLE entity_search_terms(
                   entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                   term TEXT NOT NULL, PRIMARY KEY(entity_id, term))""",
            """CREATE INDEX entity_search_terms_term_idx ON entity_search_terms(term, entity_id)""",
            """CREATE TABLE entity_revisions(
                   id INTEGER PRIMARY KEY,
                   entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
                   contributor_id TEXT REFERENCES contributors(id) ON DELETE SET NULL,
                   revision INTEGER NOT NULL,
                   created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                   payload_json TEXT NOT NULL,
                   confirmation_status TEXT NOT NULL DEFAULT 'unverified',
                   UNIQUE(entity_id, revision))""",
        )
        for statement in statements:
            connection.execute(statement)

        for name in (
            "Location", "Character", "Building", "Object", "Creature", "Terrain",
            "Vegetation", "Effect", "Interface", "Collection", "Other",
        ):
            connection.execute(
                "INSERT INTO entity_types(id,name,is_custom) VALUES(?,?,0)",
                ("builtin:" + name.casefold(), name),
            )
        for name in (
            "Unspecified", "Full body atlas", "Head", "Face", "Eyes", "Hair", "Limbs",
            "Wings", "Tail", "Clothing", "Object atlas", "Environment atlas", "Sprite atlas",
            "Roof", "Wall", "Floor", "Ceiling", "Door", "Window", "Furniture", "Ground",
            "Surface detail", "Alpha mask", "Transparency mask", "Lightmap", "Shadow",
            "Reflection", "Highlight", "Decal", "Detail overlay", "Animation frame", "Unknown",
        ):
            connection.execute(
                "INSERT INTO texture_roles(id,name,is_custom) VALUES(?,?,0)",
                ("builtin:" + name.casefold().replace(" ", "-"), name),
            )
        categories = (
            ("locations", "Locations", None),
            ("location.regions", "Regions", "locations"),
            ("location.worlds", "Worlds", "locations"),
            ("location.levels", "Levels", "locations"),
            ("location.towns", "Towns", "locations"),
            ("location.rooms", "Rooms", "locations"),
            ("characters", "Characters", None),
            ("character.playable", "Playable characters", "characters"),
            ("character.npc", "NPCs", "characters"),
            ("character.enemies", "Enemies", "characters"),
            ("buildings", "Buildings", None),
            ("building.houses", "Houses", "buildings"),
            ("building.interior", "Interiors", "buildings"),
            ("building.exterior", "Exteriors", "buildings"),
            ("architecture", "Architecture", None),
            ("environment", "Environment", None),
            ("environment.terrain", "Terrain", "environment"),
            ("environment.vegetation", "Vegetation", "environment"),
            ("objects", "Objects and props", None),
            ("equipment", "Equipment", None),
            ("effects", "Effects", None),
            ("interface", "User interface", None),
            ("lighting", "Lighting and special-purpose", None),
            ("animation", "Animation and cinematics", None),
            ("misc", "Miscellaneous", None),
            ("misc.unknown", "Unknown / unclassified", "misc"),
        )
        category_ids = {key: f"builtin:{key}" for key, _, _ in categories}
        for key, name, parent in categories:
            connection.execute(
                "INSERT INTO categories(id,name,parent_id,is_custom) VALUES(?,?,?,0)",
                (category_ids[key], name, category_ids.get(parent)),
            )
        relation_types = (
            ("located within", 1), ("part of", 1), ("contains", 1),
            ("interior of", 1), ("exterior of", 1), ("used in", 0),
            ("associated with", 0), ("owned by", 0), ("shared with", 0),
            ("variant of", 0), ("replacement for", 0),
            ("animation frame of", 0), ("related to", 0),
        )
        connection.executemany(
            "INSERT INTO entity_relation_types(name,hierarchical,is_custom) VALUES(?,?,0)",
            relation_types,
        )

    def _validate_schema(self, schema_version: int = SCHEMA_VERSION) -> None:
        expected = {
            "games": {"id", "title", "disc_serial", "executable_crc", "region", "revision"},
            "game_titles": {"game_id", "title", "normalized_title"},
            "textures": {
                "id", "game_id", "pcsx2_filename", "pcsx2_identifier",
                "pcsx2_identifier_explicit", "local_path",
                "local_path_key",
                "file_sha256", "decoded_pixel_hash", "rgb_hash", "alpha_hash",
                "perceptual_hash", "width", "height", "image_format", "alpha",
                "transparency_json", "palette_json", "mipmap_count", "description",
                "tags_json", "source_kind", "folder", "alpha_behavior", "alpha_notes",
                "file_size", "metadata_json",
            },
            "texture_hashes": {"texture_id", "kind", "value"},
            "visual_assets": {"id", "decoded_pixel_hash", "metadata_json"},
            "visual_asset_textures": {"visual_asset_id", "texture_id"},
            "texture_relationships": {"source_texture_id", "target_texture_id", "relation_type"},
            "search_terms": {"texture_id", "term"},
            "folders": {"name"},
            "contributors": {"id", "display_name"},
            "record_revisions": {
                "id", "texture_id", "contributor_id", "revision", "created_at",
                "payload_json", "moderation_status",
            },
        }
        if schema_version >= 5:
            expected.update({
                "entity_types": {"id", "name", "description", "is_custom"},
                "texture_roles": {"id", "name", "description", "is_custom"},
                "categories": {"id", "name", "parent_id", "description", "is_custom"},
                "entities": {
                    "id", "entity_type_id", "name", "description", "confirmation_status",
                    "metadata_json", "contributor_id", "created_at",
                },
                "entity_aliases": {"entity_id", "alias", "normalized_alias"},
                "entity_games": {"entity_id", "game_id"},
                "entity_relation_types": {"name", "hierarchical", "is_custom"},
                "entity_relationships": {
                    "source_entity_id", "target_entity_id", "relation_type", "metadata_json",
                },
                "texture_entity_associations": {
                    "id", "texture_id", "entity_id", "role_id", "usage_context",
                    "confirmation_status", "metadata_json", "contributor_id",
                },
                "texture_categories": {
                    "texture_id", "category_id", "confirmation_status", "contributor_id",
                },
                "entity_categories": {"entity_id", "category_id"},
                "entity_search_terms": {"entity_id", "term"},
                "entity_revisions": {
                    "id", "entity_id", "contributor_id", "revision", "created_at",
                    "payload_json", "confirmation_status",
                },
            })
        if schema_version >= 6:
            expected["entity_identity_mappings"] = {
                "source_entity_id", "target_entity_id", "source_type_id", "mapped_at",
            }
        if schema_version >= 7:
            expected["catalog_metadata"] = {"key", "value"}
        if schema_version >= 8:
            expected.update({
                "texture_file_versions": {
                    "id", "texture_id", "local_path", "local_path_key", "file_sha256",
                    "decoded_pixel_hash", "rgb_hash", "alpha_hash", "perceptual_hash",
                    "width", "height", "image_format", "alpha", "transparency_json",
                    "palette_json", "mipmap_count", "source_kind", "classification",
                    "file_size", "available",
                },
                "scan_undo_added": {
                    "action_id", "texture_id", "game_id", "record_number", "after_json",
                },
                "scan_undo_paths": {
                    "action_id", "texture_id", "before_path", "after_path",
                },
                "scan_undo_games": {"action_id", "game_id"},
                "scan_undo_folders": {"action_id", "name"},
                "scan_undo_assets": {"action_id", "asset_id"},
                "scan_undo_relationships": {
                    "action_id", "source_id", "target_id", "relation_type",
                },
                "scan_undo_versions": {"action_id", "texture_id", "version_id"},
            })
        if schema_version >= 9:
            expected["scan_undo_version_states"] = {
                "action_id", "texture_id", "version_id",
                "before_available", "after_available",
            }
        if schema_version >= 10:
            expected.update({
                "image_fingerprints": {
                    "id", "texture_id", "file_version_id", "image_role", "algorithm",
                    "algorithm_version", "digest", "source_file_sha256", "width", "height",
                    "characteristics_json",
                },
                "image_fingerprint_bands": {
                    "fingerprint_id", "band_number", "band_value",
                },
            })
        if schema_version >= 11:
            expected["texture_file_versions"].update(
                {"file_mtime_ns", "file_ctime_ns", "file_inode"}
            )
        if schema_version >= 16:
            expected["texture_file_versions"].update({
                "classification_status", "dump_organization", "replacement_location",
                "classification_revision", "workflow_status",
            })
        if schema_version >= 17:
            expected["scan_undo_version_reviews"] = {
                "action_id", "texture_id", "version_id", "classification_revision",
            }
            expected["scan_undo_version_evidence"] = {
                "action_id", "texture_id", "version_id", "before_json", "after_json",
            }
        if schema_version >= 18:
            expected["texture_image_content_suggestions"] = {
                "texture_id", "category_id", "confidence", "evidence_json", "status",
            }
            if not self.connection.execute(
                """SELECT 1 FROM sqlite_master WHERE type='index'
                   AND name='texture_image_content_suggestions_review_idx'"""
            ).fetchone():
                raise ValueError("SQLite catalog schema is missing the image-content review index.")
        if schema_version >= 19:
            expected["texture_image_content_suggestions"].add("details_json")
        if schema_version >= 20:
            expected["catalog_correction_exceptions"] = {
                "texture_id", "correction_kind", "evidence_signature",
            }
            if not self.connection.execute(
                """SELECT 1 FROM sqlite_master WHERE type='index'
                   AND name='catalog_correction_exceptions_lookup_idx'"""
            ).fetchone():
                raise ValueError(
                    "SQLite catalog schema is missing the correction exception index."
                )
        if schema_version >= 21:
            expected["texture_file_versions"].update({
                "notes", "confidence", "provenance_json",
            })
        if schema_version >= 22:
            expected["scan_recognition_reviews"] = {
                "scan_id", "sequence", "record_number", "record_signature",
                "evidence_signature", "status", "record_json", "suggestion_json",
                "stale", "correction_json", "observed_folder", "search_text", "texture_id",
                "integration_action", "integration_reason", "created_at",
            }
            expected["scan_undo_recognition_documents"] = {
                "action_id", "texture_id", "after_json",
            }
            for index_name in (
                "scan_recognition_reviews_queue_idx",
                "scan_recognition_reviews_search_idx",
            ):
                if not self.connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                    (index_name,),
                ).fetchone():
                    raise ValueError(
                        f"SQLite catalog schema is missing the {index_name} index."
                    )
        if schema_version >= 23 and not self.connection.execute(
            """SELECT 1 FROM sqlite_master
               WHERE type='index' AND name='scan_recognition_reviews_texture_idx'"""
        ).fetchone():
            raise ValueError(
                "SQLite catalog schema is missing the scan recognition texture index."
            )
        if schema_version == 1:
            expected["textures"].discard("local_path_key")
        if schema_version < 4:
            expected["textures"].discard("pcsx2_identifier_explicit")
        if schema_version >= 12:
            expected.update({
                "atlas_regions": {
                    "id", "texture_id", "file_version_id", "image_role", "layout_sha256",
                    "reference_width", "reference_height", "x_norm", "y_norm", "width_norm",
                    "height_norm", "pixel_x", "pixel_y", "pixel_width", "pixel_height",
                    "name", "description", "usage_context", "confirmation_status",
                    "layout_status", "compatible_layout_hashes_json", "tags_json",
                    "visible", "contributor_id", "revision", "created_at", "updated_at",
                    "metadata_json",
                },
                "atlas_region_entities": {
                    "region_id", "entity_id", "role_id", "usage_context",
                    "confirmation_status", "contributor_id",
                },
                "atlas_region_categories": {
                    "region_id", "category_id", "confirmation_status", "contributor_id",
                },
                "atlas_region_search_terms": {"region_id", "texture_id", "term"},
                "atlas_region_revisions": {
                    "id", "region_id", "contributor_id", "revision", "created_at",
                    "payload_json", "confirmation_status",
                },
            })
        if schema_version >= 13:
            expected.update({
                "atlas_region_fingerprints": {
                    "id", "region_id", "layout_sha256", "algorithm",
                    "algorithm_version", "digest", "width", "height",
                    "characteristics_json",
                },
                "atlas_region_fingerprint_bands": {
                    "fingerprint_id", "band_number", "band_value",
                },
            })
        if schema_version >= 14:
            expected["semantic_folder_rejections"] = {
                "texture_id", "version_id", "category_id", "folder_component", "path_key",
            }
        for table, columns in expected.items():
            rows = self.connection.execute(f"PRAGMA table_info({table})").fetchall()
            actual = {row["name"] for row in rows}
            if not columns.issubset(actual):
                raise ValueError(f"SQLite catalog schema is missing required columns in {table}.")
        if schema_version >= 2:
            indexes = {
                row["name"] for row in self.connection.execute("PRAGMA index_list(textures)")
            }
            if "textures_path_key_idx" not in indexes:
                raise ValueError("SQLite catalog schema is missing the local path key index.")
        if schema_version >= 3 and "textures_replacement_target_idx" not in indexes:
            raise ValueError("SQLite catalog schema is missing the replacement target index.")
        if schema_version >= 5:
            required_indexes = {
                "categories_parent_idx",
                "entity_aliases_name_idx",
                "entity_games_game_idx",
                "entity_relationships_target_idx",
                "texture_entity_entity_idx",
                "texture_entity_role_idx",
                "texture_categories_category_idx",
                "entity_search_terms_term_idx",
            }
            existing_indexes = {
                row["name"] for row in self.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            if not required_indexes.issubset(existing_indexes):
                raise ValueError("SQLite catalog schema is missing encyclopedia search indexes.")
        if schema_version >= 6:
            existing_indexes = {
                row["name"] for row in self.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            if "entity_identity_target_idx" not in existing_indexes:
                raise ValueError("SQLite catalog schema is missing entity identity mapping index.")
        if schema_version >= 10:
            existing_indexes = {
                row["name"] for row in self.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            if not {
                "image_fingerprints_exact_idx",
                "image_fingerprints_texture_idx",
                "image_fingerprint_bands_lookup_idx",
            }.issubset(existing_indexes):
                raise ValueError("SQLite catalog schema is missing image fingerprint indexes.")
        if schema_version >= 13:
            existing_indexes = {
                row["name"] for row in self.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
            if not {
                "atlas_region_fingerprints_exact_idx",
                "atlas_region_fingerprints_region_idx",
                "atlas_region_fingerprint_bands_lookup_idx",
            }.issubset(existing_indexes):
                raise ValueError(
                    "SQLite catalog schema is missing atlas region fingerprint indexes."
                )

    def _has_fts(self) -> bool:
        row = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='texture_search'"
        ).fetchone()
        if row is None or "using fts5" not in str(row["sql"]).casefold():
            return False
        columns = {
            column["name"]
            for column in self.connection.execute("PRAGMA table_info(texture_search)")
        }
        return {"texture_id", "content"}.issubset(columns)

    def _create_fts(self) -> bool:
        try:
            self.connection.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS texture_search USING fts5("
                "texture_id UNINDEXED, content, tokenize='unicode61')"
            )
        except sqlite3.OperationalError:
            return False
        return True

    @staticmethod
    def _game_id(record: dict[str, Any]) -> str:
        identity = record["game_serial"] or record["game"].casefold()
        kind = "serial" if record["game_serial"] else "name"
        release = "|".join(
            (identity, record["executable_crc"], record["region"].casefold(),
             record["revision"].casefold())
        )
        return f"{kind}:{release}"

    @staticmethod
    def _searchable(record: dict[str, Any]) -> str:
        metadata = record.get("metadata") or {}
        display_name = metadata.get("display_name", "") if isinstance(metadata, dict) else ""
        return " ".join(
            [record[field] for field in SEARCH_FIELDS if isinstance(record[field], str)]
            + record["tags"]
            + ([display_name] if isinstance(display_name, str) else [])
        )

    def import_records(
        self, records: Iterable[dict[str, Any]], folders: Iterable[str] = ()
    ) -> int:
        count = 0
        with self.transaction() as connection:
            connection.execute(
                """CREATE TEMP TABLE import_seen_records(
                       id TEXT PRIMARY KEY, generated_id INTEGER NOT NULL,
                       fingerprint TEXT NOT NULL
                   )"""
            )
            connection.execute(
                """CREATE TEMP TABLE import_relationships(
                       source_id TEXT NOT NULL, target_id TEXT NOT NULL,
                       relation_type TEXT NOT NULL,
                       PRIMARY KEY(source_id, target_id, relation_type)
                   )"""
            )
            try:
                for folder in folders:
                    connection.execute(
                        "INSERT OR IGNORE INTO folders(name) VALUES (?)",
                        (_clean_folder(folder),),
                    )
                for raw in records:
                    record = _clean_record(raw)
                    generated_id = (
                        isinstance(raw, dict) and not str(raw.get("id") or "").strip()
                    )
                    fingerprint = self._import_fingerprint(record)
                    previous = connection.execute(
                        "SELECT generated_id, fingerprint FROM import_seen_records WHERE id=?",
                        (record["id"],),
                    ).fetchone()
                    if previous is not None:
                        if not (generated_id and previous["generated_id"]
                                and fingerprint == previous["fingerprint"]):
                            raise ValueError("Texture record ids must be unique within an import.")
                        self._collect_relationships(record, connection)
                        continue
                    connection.execute(
                        "INSERT INTO import_seen_records(id, generated_id, fingerprint) "
                        "VALUES (?, ?, ?)",
                        (record["id"], int(generated_id), fingerprint),
                    )
                    self._collect_relationships(record, connection)
                    existing = self._record_by_id(record["id"])
                    if existing is not None:
                        if not generated_id or fingerprint != self._import_fingerprint(
                            _clean_record(existing)
                        ):
                            raise sqlite3.IntegrityError(
                                f"Texture record id already exists: {record['id']}"
                            )
                        continue
                    self._insert_record(connection, record)
                    count += 1
                connection.execute(
                    """INSERT OR IGNORE INTO texture_relationships(
                           source_texture_id, target_texture_id, relation_type
                       )
                       SELECT source_id, target_id, relation_type FROM import_relationships"""
                )
            finally:
                connection.execute("DROP TABLE import_relationships")
                connection.execute("DROP TABLE import_seen_records")
        return count

    @staticmethod
    def _scan_cancelled(cancel_check: Any) -> bool:
        if cancel_check is None:
            return False
        if callable(cancel_check):
            return bool(cancel_check())
        is_set = getattr(cancel_check, "is_set", None)
        if not callable(is_set):
            raise TypeError("cancel_check must be a predicate or an event with is_set().")
        return bool(is_set())

    @staticmethod
    def _scan_release_status(
        scanned: dict[str, Any], catalog_game: sqlite3.Row | dict[str, Any]
    ) -> str:
        incomplete = False
        for field in ("executable_crc", "region", "revision"):
            incoming = scanned[field]
            existing = catalog_game[field]
            if incoming and existing and incoming.casefold() != existing.casefold():
                return "conflict"
            if bool(incoming) != bool(existing):
                incomplete = True
        return "incomplete" if incomplete else "match"

    def _scan_game_title_conflicts(
        self, record: dict[str, Any], game: sqlite3.Row | dict[str, Any]
    ) -> bool:
        title = record["game"].strip()
        if not title or title.casefold() == "unassigned":
            return False
        if title.casefold() == str(game["title"] or "").strip().casefold():
            return False
        if re.sub(r"[\s_.-]", "", title).upper() == re.sub(
            r"[\s_.-]", "", game["disc_serial"]
        ).upper():
            return False
        try:
            from game_identity import known_title

            bundled_title = known_title(game["disc_serial"])
        except (ImportError, OSError, UnicodeError, ValueError):
            bundled_title = None
        if bundled_title and title.casefold() == bundled_title.casefold():
            return False
        return self.connection.execute(
            "SELECT 1 FROM game_titles WHERE game_id=? AND normalized_title=?",
            (game["id"], title.casefold()),
        ).fetchone() is None

    def archive_scan_recognition_reviews(
        self, scan_id: str, rows: Iterable[dict[str, Any]],
    ) -> int:
        """Persist a bounded page of staging evidence and its user decision locally."""
        if not isinstance(scan_id, str) or re.fullmatch(r"[0-9a-f]{32}", scan_id) is None:
            raise ValueError("A valid local scan identifier is required.")
        batch = list(rows)
        if len(batch) > 100:
            raise ValueError("At most 100 scan-recognition reviews may be archived at once.")
        if not batch:
            return 0
        from scan_staging import ScanStagingStore

        prepared = []
        seen: set[int] = set()
        for item in batch:
            if not isinstance(item, dict):
                raise ValueError("Each archived recognition item must be an object.")
            sequence = item.get("sequence")
            record = item.get("record")
            suggestion = item.get("suggestion")
            status = item.get("status")
            record_signature = item.get("record_signature")
            evidence_signature = item.get("evidence_signature")
            correction = item.get("correction")
            stale = item.get("stale", False)
            if (
                type(sequence) is not int or sequence < 1 or sequence in seen
                or not isinstance(record, dict) or not isinstance(suggestion, dict)
                or status not in ("suggested", "confirmed", "corrected", "rejected")
                or type(stale) is not bool
                or not isinstance(record_signature, str)
                or not isinstance(evidence_signature, str)
                or (
                    correction is not None and not isinstance(correction, dict)
                )
            ):
                raise ValueError("The archived recognition evidence is malformed.")
            if (
                ScanStagingStore.record_signature(sequence, record) != record_signature
                or (
                    not stale
                    and ScanStagingStore.evidence_signature(
                        record_signature, suggestion,
                    ) != evidence_signature
                )
            ):
                raise ValueError("The archived scan-recognition record is stale.")
            encoded_record = _json(record)
            encoded_suggestion = _json(suggestion)
            encoded_correction = _json(correction) if correction is not None else None
            if (
                len(encoded_record.encode("utf-8")) > 262144
                or len(encoded_suggestion.encode("utf-8")) > 65536
                or (
                    encoded_correction is not None
                    and len(encoded_correction.encode("utf-8")) > 65536
                )
            ):
                raise ValueError("The archived recognition item exceeds its size limit.")
            if type(item.get("record_number", sequence)) is not int or (
                item.get("record_number", sequence) != sequence
            ):
                raise ValueError("Staging sequence does not match the scan record number.")
            seen.add(sequence)
            search_text = " ".join(
                str(value or "") for value in (
                    record.get("file_name"), record.get("game_serial"),
                    record.get("game"), record.get("pcsx2_identifier"),
                    item.get("observed_folder"), item.get("integration_action"),
                    item.get("integration_reason"),
                )
            ).casefold()
            prepared.append((
                scan_id, sequence, sequence, record_signature, evidence_signature,
                status, int(stale), encoded_record, encoded_suggestion, encoded_correction,
                str(item.get("observed_folder") or ""), search_text,
                str(item.get("texture_id") or ""),
                str(item.get("integration_action") or ""),
                str(item.get("integration_reason") or ""),
            ))
        with self.transaction() as connection:
            for values in prepared:
                cursor = connection.execute(
                    """INSERT INTO scan_recognition_reviews(
                           scan_id,sequence,record_number,record_signature,
                           evidence_signature,status,stale,record_json,suggestion_json,
                           correction_json,observed_folder,search_text,texture_id,
                           integration_action,integration_reason
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(scan_id,sequence) DO UPDATE SET
                         texture_id=excluded.texture_id,
                         integration_action=excluded.integration_action,
                         integration_reason=excluded.integration_reason
                       WHERE scan_recognition_reviews.record_signature=excluded.record_signature
                         AND scan_recognition_reviews.evidence_signature=excluded.evidence_signature
                         AND scan_recognition_reviews.status=excluded.status
                         AND scan_recognition_reviews.correction_json IS
                             excluded.correction_json""",
                    values,
                )
                if cursor.rowcount == 0:
                    raise ValueError(
                        "An existing archived recognition decision conflicts with this scan."
                    )
        return len(prepared)

    def scan_recognition_review_page(
        self, *, query: str = "", status: str = "all",
        limit: int = 100, offset: int = 0,
        release_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Read bounded, durable scan-recognition review history from SQLite."""
        if not isinstance(query, str) or len(query) > 200:
            raise ValueError("Recognition review search must be at most 200 characters.")
        if status not in ("all", "suggested", "confirmed", "corrected", "rejected"):
            raise ValueError("Unknown scan-recognition review status.")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Recognition review page size must be between 1 and 500.")
        if type(offset) is not int or offset < 0:
            raise ValueError("Recognition review offset must be non-negative.")
        clauses: list[str] = []
        parameters: list[Any] = []
        if release_id is not None:
            source = (
                "textures t CROSS JOIN scan_recognition_reviews r "
                "INDEXED BY scan_recognition_reviews_texture_idx"
            )
            clauses.extend((
                "t.game_id=?", "r.texture_id=t.id",
                "r.integration_action IN ('recognized','imported')",
            ))
            parameters.append(release_id)
        else:
            source = "scan_recognition_reviews r"
        if status != "all":
            clauses.append("r.status=?")
            parameters.append(status)
        normalized_query = query.strip().casefold()
        if normalized_query:
            clauses.append("r.search_text LIKE ? ESCAPE '\\'")
            escaped = normalized_query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            parameters.append(escaped + "%")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        count = int(self.connection.execute(
            "SELECT COUNT(*) FROM " + source + where, parameters,
        ).fetchone()[0])
        result = []
        for row in self.connection.execute(
            "SELECT r.* FROM " + source + where
            + " ORDER BY r.created_at DESC,r.scan_id,r.sequence LIMIT ? OFFSET ?",
            (*parameters, limit, offset),
        ):
            record = json.loads(row["record_json"])
            suggestion = json.loads(row["suggestion_json"])
            result.append({
                **dict(row),
                "record": record,
                "suggestion": suggestion,
                "correction": (
                    json.loads(row["correction_json"])
                    if row["correction_json"] is not None else None
                ),
                "id": row["texture_id"] or str(record.get("id") or ""),
                "game": str(record.get("game") or ""),
                "game_serial": str(record.get("game_serial") or ""),
                "file_name": str(record.get("file_name") or ""),
                "folder": str(row["observed_folder"] or record.get("folder") or ""),
                "pcsx2_identifier": str(record.get("pcsx2_identifier") or ""),
            })
        return result, count

    def apply_scan_recognition_decision(
        self, texture_id: str, record: dict[str, Any], staged: dict[str, Any],
        *, scan_action_id: str,
    ) -> str:
        """Apply explicitly reviewed metadata only to a newly imported exact target."""
        if (
            not isinstance(texture_id, str) or not texture_id
            or not isinstance(record, dict) or not isinstance(staged, dict)
            or staged.get("status") not in ("confirmed", "corrected")
            or staged.get("stale")
        ):
            return ""
        from scan_staging import ScanStagingStore

        sequence = staged.get("sequence")
        staged_record = staged.get("record")
        suggestion = staged.get("suggestion")
        correction = staged.get("correction") or {}
        if (
            type(sequence) is not int or sequence < 1
            or not isinstance(staged_record, dict)
            or not isinstance(suggestion, dict)
            or not isinstance(correction, dict)
            or ScanStagingStore.record_signature(sequence, staged_record)
                != staged.get("record_signature")
            or ScanStagingStore.evidence_signature(
                str(staged.get("record_signature") or ""), suggestion,
            ) != staged.get("evidence_signature")
        ):
            return " Recognition evidence was stale or invalid; no documentation was applied."
        identity_fields = (
            "game_serial", "executable_crc", "region", "revision",
            "pcsx2_identifier", "file_name", "path", "file_sha256",
        )
        if any(staged_record.get(field) != record.get(field) for field in identity_fields):
            return " Staged and imported identities differ; no documentation was applied."
        if not record.get("pcsx2_identifier_explicit"):
            return " The imported target identity is inferred; no documentation was applied."
        release_values = tuple(str(record.get(field) or "") for field in (
            "game_serial", "executable_crc", "region", "revision",
        ))
        if (
            not all(release_values)
            or re.fullmatch(r"[A-Fa-f0-9]{8}", release_values[1]) is None
        ):
            return " Release identity is incomplete; documentation remains available for review."
        release_ids = [
            str(row["id"]) for row in self.connection.execute(
                """SELECT id FROM games WHERE disc_serial=? AND executable_crc=?
                     AND region=? COLLATE NOCASE AND revision=? COLLATE NOCASE
                   ORDER BY id LIMIT 2""",
                (release_values[0], release_values[1], release_values[2], release_values[3]),
            )
        ]
        target = self.connection.execute(
            """SELECT id,game_id,pcsx2_identifier,pcsx2_identifier_explicit,
                      pcsx2_filename FROM textures WHERE id=?""",
            (texture_id,),
        ).fetchone()
        imported_by_scan = self.connection.execute(
            """SELECT 1 FROM scan_undo_added
               WHERE action_id=? AND texture_id=? LIMIT 1""",
            (scan_action_id, texture_id),
        ).fetchone()
        if (
            len(release_ids) != 1 or target is None
            or imported_by_scan is None
            or target["game_id"] != release_ids[0]
            or not target["pcsx2_identifier_explicit"]
            or target["pcsx2_identifier"].casefold()
                != str(record.get("pcsx2_identifier") or "").casefold()
            or _pcsx2_filename_key(target["pcsx2_filename"])
                != _pcsx2_filename_key(str(record.get("file_name") or ""))
        ):
            return " Exact release or replacement target could not be revalidated; no documentation was applied."

        if staged["status"] == "corrected":
            raw_categories = correction.get("category_ids", [])
            raw_associations = correction.get("associations", [])
            raw_relationships = correction.get("relationships", [])
        else:
            raw_categories = [
                item.get("category_id")
                for item in (
                    list(staged.get("folder_suggestions") or [])
                    + list(suggestion.get("image_content_suggestions") or [])
                )
                if isinstance(item, dict)
            ]
            raw_associations = []
            raw_relationships = []
            for item in (
                list(staged.get("folder_suggestions") or [])
                + list(suggestion.get("image_content_suggestions") or [])
            ):
                if isinstance(item, dict) and item.get("entity_name"):
                    raw_associations.append({
                        key: item[key] for key in (
                            "entity_id", "entity_name", "entity_type", "role",
                            "usage_context",
                        ) if key in item
                    })
        if (
            not isinstance(raw_categories, list)
            or not isinstance(raw_associations, list)
            or not isinstance(raw_relationships, list)
            or len(raw_categories) > 64 or len(raw_associations) > 64
            or len(raw_relationships) > 64
        ):
            raise ValueError("The reviewed recognition correction has invalid collections.")

        category_ids = list(dict.fromkeys(
            value for value in raw_categories
            if isinstance(value, str) and value
        ))
        if any(not isinstance(value, str) or not value for value in raw_categories):
            raise ValueError("Recognition category corrections require exact category IDs.")
        associations: list[tuple[str, str, str]] = []
        for item in raw_associations:
            if not isinstance(item, dict):
                raise ValueError("Each semantic correction must be an object.")
            entity_id = item.get("entity_id")
            entity_name = str(item.get("entity_name") or "").strip()
            entity_type = str(item.get("entity_type") or "").strip()
            if not entity_id and entity_name and entity_type:
                candidates = [
                    row["id"] for row in self.connection.execute(
                        """SELECT e.id FROM entities e
                           JOIN entity_types et ON et.id=e.entity_type_id
                           JOIN entity_games eg ON eg.entity_id=e.id
                           WHERE eg.game_id=? AND e.name=? COLLATE NOCASE
                             AND et.name=? COLLATE NOCASE
                           ORDER BY e.id LIMIT 2""",
                        (release_ids[0], entity_name, entity_type),
                    )
                ]
                entity_id = candidates[0] if len(candidates) == 1 else ""
            if not isinstance(entity_id, str) or not entity_id:
                continue
            role = str(item.get("role") or "Unspecified").strip()
            usage = str(item.get("usage_context") or "").strip()
            if not role or len(role) > 100 or len(usage) > 500 or "\x00" in usage:
                raise ValueError("Recognition role or usage context is invalid.")
            entity = self.connection.execute(
                """SELECT e.id,et.name AS entity_type,e.metadata_json
                   FROM entities e JOIN entity_types et ON et.id=e.entity_type_id
                   JOIN entity_games eg ON eg.entity_id=e.id
                   WHERE e.id=? AND eg.game_id=?""",
                (entity_id, release_ids[0]),
            ).fetchone()
            if entity is None:
                if staged["status"] == "corrected":
                    raise ValueError(
                        "The corrected entity is not associated with the exact game release."
                    )
                continue
            if entity["entity_type"].casefold() == "lod family":
                metadata = json.loads(entity["metadata_json"])
                if metadata.get("lod_release_game_id") != release_ids[0]:
                    if staged["status"] == "corrected":
                        raise ValueError("The LOD family belongs to another release.")
                    continue
            role_row = self.connection.execute(
                "SELECT id FROM texture_roles WHERE name=? COLLATE NOCASE", (role,),
            ).fetchone()
            if role_row is None:
                if staged["status"] == "corrected":
                    raise ValueError("The corrected texture role is not in the catalog.")
                continue
            associations.append((entity_id, role_row["id"], usage))

        relationships: list[tuple[str, str]] = []
        for item in raw_relationships:
            if not isinstance(item, dict):
                raise ValueError("Each texture relationship correction must be an object.")
            target_id = item.get("target_texture_id")
            relation = str(item.get("relation_type") or "").strip()
            if (
                not isinstance(target_id, str) or not target_id or target_id == texture_id
                or relation not in ("variant_of", "same_scene", "related")
            ):
                raise ValueError("Use an exact target and supported relationship type.")
            candidate = self.connection.execute(
                "SELECT game_id FROM textures WHERE id=?", (target_id,),
            ).fetchone()
            if candidate is None or candidate["game_id"] != release_ids[0]:
                raise ValueError("The related texture is not in the exact game release.")
            allowed_lod_targets = {
                str(item.get("texture_id"))
                for item in suggestion.get("lod_candidates", ())
                if isinstance(item, dict) and item.get("texture_id")
            }
            if (
                relation == "related" and allowed_lod_targets
                and target_id not in allowed_lod_targets
            ):
                raise ValueError("The selected LOD target is not in the saved candidate evidence.")
            relationships.append((target_id, relation))

        applied_categories = 0
        applied_associations = 0
        applied_relationships = 0
        with self.transaction() as connection:
            for category_id in category_ids:
                if not connection.execute(
                    "SELECT 1 FROM categories WHERE id=?", (category_id,),
                ).fetchone():
                    if staged["status"] == "corrected":
                        raise ValueError("A corrected category no longer exists.")
                    continue
                applied_categories += connection.execute(
                    """INSERT INTO texture_categories(
                           texture_id,category_id,confirmation_status,contributor_id
                       ) VALUES(?,?,'confirmed',NULL)
                       ON CONFLICT(texture_id,category_id) DO UPDATE SET
                         confirmation_status='confirmed'
                       WHERE texture_categories.confirmation_status!='confirmed'""",
                    (texture_id, category_id),
                ).rowcount
            for entity_id, role_id, usage in associations:
                applied_associations += connection.execute(
                    """INSERT OR IGNORE INTO texture_entity_associations(
                           id,texture_id,entity_id,role_id,usage_context,
                           confirmation_status,metadata_json,contributor_id
                       ) VALUES(?,?,?,?,?,'confirmed','{}',NULL)""",
                    (uuid.uuid4().hex, texture_id, entity_id, role_id, usage),
                ).rowcount
            for target_id, relation in relationships:
                applied_relationships += connection.execute(
                    """INSERT OR IGNORE INTO texture_relationships(
                           source_texture_id,target_texture_id,relation_type
                       ) VALUES(?,?,?)""",
                    (texture_id, target_id, relation),
                ).rowcount
            if applied_categories or applied_associations or applied_relationships:
                state = self._documentation_state(texture_id)
                if state is not None:
                    connection.execute(
                        """INSERT OR REPLACE INTO scan_undo_recognition_documents(
                               action_id,texture_id,after_json
                           ) VALUES(?,?,?)""",
                        (scan_action_id, texture_id, _json(state)),
                    )
        if not (applied_categories or applied_associations or applied_relationships):
            return ""
        return (
            f" Applied {applied_categories} confirmed category, "
            f"{applied_associations} confirmed entity/role, and "
            f"{applied_relationships} exact relationship decision(s)."
        )

    def integrate_scanned_records(
        self,
        records: Iterable[dict[str, Any]],
        *,
        cancel_check: Any = None,
        progress_callback: Any = None,
        review_callback: Any = None,
        classification_decision_callback: Any = None,
        recognition_decision_callback: Any = None,
        before_commit_callback: Any = None,
    ) -> ScanImportResult:
        """Recognize or add local scan entries using serial and explicit replacement identity.

        Incoming rows are staged in SQLite, so one-shot iterables such as JSONL readers are
        supported without building a second in-memory copy. Existing texture metadata and
        hashes are never merged from scan rows; a recognized row may only repair a missing
        or unavailable local path.

        ``classification_decision_callback(record_number)`` may return an explicitly
        confirmed staging decision for that JSONL record, or ``None``. The accepted
        payload is ``{"status": "confirmed", "correction": {...}, "evidence": {...}}``.
        ``correction`` must contain ``texture_id``, ``classification`` (``original`` or
        ``replacement``), ``dump_organization`` and ``replacement_location``. ``evidence``
        must contain ``record_number``, ``game_serial``, ``pcsx2_identifier``,
        ``file_name``, ``executable_crc``, ``region``, ``revision``, ``path`` and
        ``file_sha256`` captured when the user confirmed the decision. Stale evidence,
        inferred target identifiers, incomplete release evidence, authored classifications,
        and unavailable or changed source files are not applied. Callback exceptions abort
        the whole transaction.
        """
        result = ScanImportResult()
        integration_started = time.perf_counter()
        token = uuid.uuid4().hex
        retained_decisions: dict[int, ScanDecision] = {}
        decision_heap: list[tuple[int, int, int, ScanDecision]] = []
        current_record: dict[str, Any] | None = None
        current_evidence: list[dict[str, Any]] = []

        def decide(number: int, action: str, reason: str, texture_id: str | None = None) -> None:
            decision = ScanDecision(number, action, reason, texture_id)
            result.total_scanned += 1
            if action == "imported":
                result.imported += 1
            elif action == "recognized":
                result.recognized += 1
            elif action == "ambiguous":
                result.ambiguous += 1
            elif action == "conflict":
                result.conflicts += 1
            else:
                result.skipped += 1
            if recognition_decision_callback is not None:
                note = recognition_decision_callback(
                    number, decision, current_record or {}, token,
                )
                if isinstance(note, str):
                    decision = ScanDecision(
                        number, action, reason + note, texture_id,
                    )
            if review_callback is not None:
                review_callback(decision, current_record or {}, list(current_evidence))
            heap_item = (
                SCAN_DECISION_PRIORITY[action], -number, number, decision,
            )
            if len(decision_heap) < SCAN_DECISION_LIMIT:
                heapq.heappush(decision_heap, heap_item)
                retained_decisions[number] = decision
            else:
                if heap_item[:2] > decision_heap[0][0:2]:
                    removed = heapq.heapreplace(decision_heap, heap_item)
                    retained_decisions.pop(removed[2], None)
                    retained_decisions[number] = decision
                result.decisions_omitted += 1
            if progress_callback is not None and (
                result.total_scanned % 100 == 0 or action in ("ambiguous", "conflict")
            ):
                progress_callback(result)

        def cancelled() -> None:
            if self._scan_cancelled(cancel_check):
                raise ScanCancelled("Scan integration cancelled; no changes were committed.")

        def source_signature(item: os.stat_result) -> tuple[int, int, int, int]:
            return item.st_size, item.st_mtime_ns, item.st_ctime_ns, item.st_ino

        def apply_confirmed_classification(
            number: int, record: dict[str, Any], texture_id: str,
            version_id: str | None,
        ) -> str:
            if classification_decision_callback is None:
                return ""
            payload = classification_decision_callback(number)
            if payload is None or not isinstance(payload, dict):
                return ""
            if payload.get("status") != "confirmed":
                return ""
            correction = payload.get("correction")
            evidence = payload.get("evidence")
            if not isinstance(correction, dict) or not isinstance(evidence, dict):
                return " The saved classification confirmation is incomplete and was not applied."

            expected_fields = (
                "record_number", "game_serial", "pcsx2_identifier", "file_name",
                "executable_crc", "region", "revision", "path", "file_sha256",
            )
            if (
                type(evidence.get("record_number")) is not int
                or evidence["record_number"] != number
                or any(field not in evidence for field in expected_fields)
            ):
                return " The saved classification evidence is stale and was not applied."
            if (
                evidence["game_serial"] != record["game_serial"]
                or str(evidence["pcsx2_identifier"]).casefold()
                    != record["pcsx2_identifier"].casefold()
                or _pcsx2_filename_key(str(evidence["file_name"]))
                    != _pcsx2_filename_key(record["file_name"])
                or str(evidence["executable_crc"]).casefold()
                    != record["executable_crc"].casefold()
                or str(evidence["region"]).casefold() != record["region"].casefold()
                or str(evidence["revision"]).casefold() != record["revision"].casefold()
                or _path_key(str(evidence["path"])) != _path_key(record["path"])
                or str(evidence["file_sha256"]).casefold()
                    != record["file_sha256"].casefold()
            ):
                return " The saved classification evidence is stale and was not applied."

            target_id = str(correction.get("texture_id") or "")
            if (
                not target_id or target_id != texture_id or version_id is None
                or not record["pcsx2_identifier_explicit"]
            ):
                return " The confirmed target does not match an explicit scan identity; classification was not applied."
            if not all(record[field] for field in ("executable_crc", "region", "revision")):
                return " Release evidence is incomplete; classification was not applied."

            target = connection.execute(
                """SELECT t.id,t.pcsx2_filename,t.pcsx2_identifier,
                          t.pcsx2_identifier_explicit,
                          g.disc_serial,g.executable_crc,g.region,g.revision
                   FROM textures t JOIN games g ON g.id=t.game_id
                   WHERE t.id=?""",
                (target_id,),
            ).fetchone()
            if (
                target is None
                or not target["pcsx2_identifier_explicit"]
                or target["disc_serial"] != record["game_serial"]
                or target["pcsx2_identifier"].casefold()
                    != record["pcsx2_identifier"].casefold()
                or _pcsx2_filename_key(target["pcsx2_filename"])
                    != _pcsx2_filename_key(record["file_name"])
                or any(
                    not target[field]
                    or target[field].casefold() != record[field].casefold()
                    for field in ("executable_crc", "region", "revision")
                )
            ):
                return " The catalog target or release no longer matches the confirmed evidence; classification was not applied."

            classification = correction.get("classification")
            dump_organization = correction.get("dump_organization", "unknown")
            replacement_location = correction.get("replacement_location", "unknown")
            if classification not in ("original", "replacement"):
                raise ValueError("A confirmed scan classification must be original or replacement.")
            if dump_organization not in ("unknown", "organized", "unorganized"):
                raise ValueError("Invalid confirmed dump organization.")
            if replacement_location not in (
                "unknown", "active", "inactive", "backup", "work in progress",
            ):
                raise ValueError("Invalid confirmed replacement location.")
            if (classification != "original" and dump_organization != "unknown") or (
                classification != "replacement" and replacement_location != "unknown"
            ):
                raise ValueError("Confirmed workflow state must match the selected classification.")

            version = connection.execute(
                """SELECT * FROM texture_file_versions
                   WHERE id=? AND texture_id=?""",
                (version_id, target_id),
            ).fetchone()
            if (
                version is None
                or _path_key(version["local_path"]) != _path_key(record["path"])
                or version["file_sha256"].casefold() != record["file_sha256"].casefold()
                or not version["available"]
                or version["classification_status"] == "confirmed"
                or version["workflow_status"] == "confirmed"
            ):
                return " The local file version is unavailable, changed, or already authored; classification was not applied."
            expected_hash = record["file_sha256"]
            if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_hash):
                return " The scan has no verifiable file SHA-256; classification was not applied."
            try:
                source = Path(record["path"])
                before_stat = source.stat()
                digest = hashlib.sha256()
                with source.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
                after_stat = source.stat()
            except OSError:
                return " The scanned source file is unavailable; classification was not applied."
            signature = source_signature(after_stat)
            if (
                source_signature(before_stat) != signature
                or digest.hexdigest().casefold() != expected_hash.casefold()
                or (
                    record["file_size"] is not None
                    and record["file_size"] != signature[0]
                )
                or (
                    record["file_mtime_ns"] is not None
                    and record["file_mtime_ns"] != signature[1]
                )
                or (
                    record["file_ctime_ns"] is not None
                    and record["file_ctime_ns"] != signature[2]
                )
                or (
                    record["file_inode"] is not None
                    and record["file_inode"] != signature[3]
                )
            ):
                return " The scanned source bytes or file signature changed; classification was not applied."

            before = {key: version[key] for key in VERSION_EVIDENCE_FIELDS}
            previous_revision = version["classification_revision"]
            after = dict(before)
            after.update({
                "classification": classification,
                "classification_status": "confirmed",
                "dump_organization": dump_organization,
                "replacement_location": replacement_location,
                "workflow_status": "confirmed",
            })
            previous_undo = connection.execute(
                """SELECT before_json FROM scan_undo_version_evidence
                   WHERE action_id=? AND version_id=?""",
                (token, version_id),
            ).fetchone()
            if previous_undo is not None:
                undo_before = json.loads(previous_undo["before_json"])
                undo_before.setdefault("classification_revision", previous_revision)
            else:
                undo_before = dict(before)
                undo_before["classification_revision"] = previous_revision
            connection.execute(
                """INSERT INTO scan_undo_version_evidence(
                       action_id,texture_id,version_id,before_json,after_json
                   ) VALUES(?,?,?,?,?)
                   ON CONFLICT(action_id,version_id) DO UPDATE SET
                       before_json=excluded.before_json,after_json=excluded.after_json""",
                (
                    token, target_id, version_id, _json(undo_before),
                    _json(after),
                ),
            )
            connection.execute(
                """UPDATE texture_file_versions SET classification=?,
                       classification_status='confirmed',dump_organization=?,
                       replacement_location=?,workflow_status='confirmed',
                       classification_revision=classification_revision+1
                   WHERE id=? AND texture_id=?""",
                (
                    classification, dump_organization, replacement_location,
                    version_id, target_id,
                ),
            )
            connection.execute(
                """INSERT INTO scan_confirmed_source_checks(
                       action_id,record_number,local_path,file_sha256,file_size,
                       file_mtime_ns,file_ctime_ns,file_inode
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (token, number, str(source), expected_hash.casefold(), *signature),
            )
            result.classifications_confirmed += 1
            return ""

        with self.transaction() as connection:
            connection.execute(
                """CREATE TEMP TABLE IF NOT EXISTS scan_import_input(
                       action_id TEXT NOT NULL, record_number INTEGER NOT NULL,
                       record_json TEXT, serial_key TEXT NOT NULL DEFAULT '',
                       target_identifier TEXT NOT NULL DEFAULT '',
                       target_filename TEXT NOT NULL DEFAULT '',
                       release_key TEXT NOT NULL DEFAULT '',
                       content_key TEXT NOT NULL DEFAULT '',
                       PRIMARY KEY(action_id,record_number)
                   )"""
            )
            connection.execute(
                """CREATE TEMP TABLE IF NOT EXISTS scan_confirmed_source_checks(
                       action_id TEXT NOT NULL, record_number INTEGER NOT NULL,
                       local_path TEXT NOT NULL, file_sha256 TEXT NOT NULL,
                       file_size INTEGER NOT NULL, file_mtime_ns INTEGER NOT NULL,
                       file_ctime_ns INTEGER NOT NULL, file_inode INTEGER NOT NULL,
                       PRIMARY KEY(action_id,record_number)
                   )"""
            )
            connection.execute(
                """CREATE TEMP TABLE IF NOT EXISTS scan_import_groups(
                       action_id TEXT NOT NULL, serial_key TEXT NOT NULL,
                       target_identifier TEXT NOT NULL, target_filename TEXT NOT NULL,
                       record_count INTEGER NOT NULL, release_count INTEGER NOT NULL,
                       content_count INTEGER NOT NULL,
                       handled INTEGER NOT NULL DEFAULT 0,
                       PRIMARY KEY(action_id,serial_key,target_identifier,target_filename)
                   )"""
            )
            connection.execute(
                """CREATE TEMP TABLE IF NOT EXISTS scan_import_relationships(
                       action_id TEXT NOT NULL, source_id TEXT NOT NULL,
                       target_id TEXT NOT NULL, relation_type TEXT NOT NULL,
                       PRIMARY KEY(action_id,source_id,target_id,relation_type)
                   )"""
            )
            connection.execute(
                """CREATE TEMP TABLE IF NOT EXISTS scan_missing_relationships(
                       action_id TEXT NOT NULL, source_id TEXT NOT NULL,
                       PRIMARY KEY(action_id,source_id)
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS scan_undo_paths(
                       action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                       before_path TEXT NOT NULL, after_path TEXT NOT NULL,
                       PRIMARY KEY(action_id,texture_id)
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS scan_undo_added(
                       action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                           game_id TEXT NOT NULL, record_number INTEGER NOT NULL,
                           after_json TEXT,
                       PRIMARY KEY(action_id,texture_id)
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS scan_undo_games(
                       action_id TEXT NOT NULL, game_id TEXT NOT NULL,
                       PRIMARY KEY(action_id,game_id)
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS scan_undo_folders(
                       action_id TEXT NOT NULL, name TEXT NOT NULL,
                       PRIMARY KEY(action_id,name)
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS scan_undo_assets(
                       action_id TEXT NOT NULL, asset_id TEXT NOT NULL,
                       PRIMARY KEY(action_id,asset_id)
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS scan_undo_relationships(
                       action_id TEXT NOT NULL, source_id TEXT NOT NULL,
                       target_id TEXT NOT NULL, relation_type TEXT NOT NULL,
                       PRIMARY KEY(action_id,source_id,target_id,relation_type)
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS scan_undo_versions(
                       action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                       version_id TEXT NOT NULL,
                       PRIMARY KEY(action_id,version_id)
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS scan_undo_version_states(
                       action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                       version_id TEXT NOT NULL,
                       before_available INTEGER NOT NULL,
                       after_available INTEGER NOT NULL,
                       PRIMARY KEY(action_id,version_id)
                   )"""
            )
            cancelled()
            for number, raw in enumerate(records, start=1):
                cancelled()
                current_record = raw if isinstance(raw, dict) else {}
                current_evidence = []
                if not isinstance(raw, dict):
                    decide(number, "skipped", "Scan entry is not a record object.")
                    continue
                try:
                    identity_conflict = _optional_bool(raw.get("scan_identity_conflict")) is True
                except ValueError:
                    identity_conflict = True
                if identity_conflict:
                    decide(
                        number, "conflict",
                        "The scan entry has conflicting folder or selected-game serial evidence.",
                    )
                    continue
                try:
                    record = _clean_record(raw)
                    current_record = record
                    if not record["game_serial"]:
                        raise ValueError("A game serial is required for automatic recognition.")
                    if not record["pcsx2_identifier"]:
                        raise ValueError(
                            "A PCSX2 replacement identifier is required."
                        )
                    if (
                        not record["pcsx2_identifier_explicit"]
                        and record["pcsx2_identifier"].casefold()
                        != Path(record["file_name"]).stem.casefold()
                    ):
                        raise ValueError(
                            "An inferred PCSX2 identifier must match the scanned filename stem."
                        )
                    if not isinstance(record["related"], (list, tuple)):
                        raise ValueError("related must be a list of texture relationships.")
                    if record["variant_of"] and not isinstance(record["variant_of"], str):
                        raise ValueError("variant_of must be a texture identifier.")
                    for related in record["related"]:
                        if (
                            not isinstance(related, dict)
                            or not related.get("id")
                            or not related.get("relation")
                        ):
                            raise ValueError("Each related texture requires id and relation.")
                    record_json = _json(record)
                except (KeyError, TypeError, ValueError, OverflowError) as error:
                    decide(number, "skipped", f"Scan entry is incomplete or invalid: {error}")
                    continue

                serial_key = record["game_serial"]
                target_identifier = record["pcsx2_identifier"].casefold()
                target_filename = _pcsx2_filename_key(record["file_name"])
                release_key = _json([
                    record["executable_crc"].casefold(),
                    record["region"].casefold(),
                    record["revision"].casefold(),
                ])
                content_key = (
                    _json([record[field] for field in HASH_FIELDS])
                    if any(record[field] for field in HASH_FIELDS)
                    else f"path:{_path_key(record['path'])}"
                )
                connection.execute(
                    """INSERT INTO scan_import_input(
                           action_id,record_number,record_json,serial_key,
                           target_identifier,target_filename,release_key,content_key
                       ) VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        token, number, record_json, serial_key,
                        target_identifier, target_filename, release_key, content_key,
                    ),
                )

            connection.execute(
                """INSERT INTO scan_import_groups(
                       action_id,serial_key,target_identifier,target_filename,
                       record_count,release_count,content_count
                   )
                   SELECT action_id,serial_key,target_identifier,target_filename,
                          COUNT(*),COUNT(DISTINCT release_key),COUNT(DISTINCT content_key)
                   FROM scan_import_input WHERE action_id=?
                   GROUP BY action_id,serial_key,target_identifier,target_filename""",
                (token,),
            )
            staged = connection.execute(
                """SELECT i.*,g.record_count,g.release_count,g.content_count,g.handled
                   FROM scan_import_input i
                   JOIN scan_import_groups g USING(
                       action_id,serial_key,target_identifier,target_filename
                   )
                   WHERE i.action_id=? ORDER BY i.record_number""",
                (token,),
            )
            for staged_row in staged:
                cancelled()
                number = staged_row["record_number"]
                record = json.loads(staged_row["record_json"])
                current_record = record
                current_evidence = []
                if staged_row["release_count"] > 1:
                    for candidate in connection.execute(
                        """SELECT t.id,t.pcsx2_filename,t.pcsx2_identifier_explicit,t.local_path,
                                  g.title,g.disc_serial,g.executable_crc,g.region,g.revision
                           FROM textures t JOIN games g ON g.id=t.game_id
                           WHERE g.disc_serial=?
                             AND t.pcsx2_identifier=? COLLATE NOCASE
                           ORDER BY t.id""",
                        (staged_row["serial_key"], record["pcsx2_identifier"]),
                    ):
                        if (_pcsx2_filename_key(candidate["pcsx2_filename"])
                                != staged_row["target_filename"]):
                            continue
                        if len(current_evidence) < 50:
                            current_evidence.append({
                                "texture_id": candidate["id"],
                                "game": candidate["title"],
                                "game_serial": candidate["disc_serial"],
                                "executable_crc": candidate["executable_crc"],
                                "region": candidate["region"],
                                "revision": candidate["revision"],
                                "release_status": self._scan_release_status(record, candidate),
                            })
                    decide(
                        number, "conflict",
                        "Repeated scan entries identify the same replacement target but "
                        "disagree about release metadata.",
                    )
                    continue

                candidate_count = 0
                matching_count = 0
                uncertain_count = 0
                matching_candidate = None
                matching_started = time.perf_counter()
                for candidate in connection.execute(
                    """SELECT t.id,t.game_id,t.pcsx2_filename,
                              t.pcsx2_identifier_explicit,t.local_path,
                              g.title,g.disc_serial,g.executable_crc,g.region,g.revision
                       FROM textures t JOIN games g ON g.id=t.game_id
                       WHERE g.disc_serial=?
                         AND t.pcsx2_identifier=? COLLATE NOCASE
                       ORDER BY t.id""",
                    (staged_row["serial_key"], record["pcsx2_identifier"]),
                ):
                    if (_pcsx2_filename_key(candidate["pcsx2_filename"])
                            != staged_row["target_filename"]):
                        continue
                    candidate_count += 1
                    status = self._scan_release_status(record, candidate)
                    if len(current_evidence) < 50:
                        current_evidence.append({
                            "texture_id": candidate["id"],
                            "game": candidate["title"],
                            "game_serial": candidate["disc_serial"],
                            "executable_crc": candidate["executable_crc"],
                            "region": candidate["region"],
                            "revision": candidate["revision"],
                            "release_status": status,
                        })
                    if status == "match":
                        matching_count += 1
                        matching_candidate = candidate
                    elif status == "incomplete":
                        uncertain_count += 1
                result.candidate_matching_seconds += (
                    time.perf_counter() - matching_started
                )
                if candidate_count:
                    if not matching_count and uncertain_count:
                        decide(
                            number, "ambiguous",
                            "The replacement target matches, but the scan lacks release "
                            "evidence needed to identify the catalog revision.",
                        )
                        continue
                    if not matching_count:
                        decide(
                            number, "conflict",
                            "The serial and replacement target match, but release metadata "
                            "conflicts with the catalog.",
                        )
                        continue
                    if matching_count != 1 or uncertain_count:
                        decide(
                            number, "ambiguous",
                            "More than one catalog release could contain this replacement "
                            "target with the supplied release evidence.",
                        )
                        continue
                    match = matching_candidate
                    game = connection.execute(
                        "SELECT id,title,disc_serial,executable_crc,region,revision "
                        "FROM games WHERE id=?",
                        (match["game_id"],),
                    ).fetchone()
                    if self._scan_game_title_conflicts(record, game):
                        decide(
                            number, "conflict",
                            "The game title conflicts with the catalog title for this serial.",
                            match["id"],
                        )
                        continue
                    new_path = record["path"]
                    old_path = match["local_path"]
                    if (
                        new_path and new_path != old_path
                        and not self._file_available(old_path)
                    ):
                        connection.execute(
                            """INSERT INTO scan_undo_paths(
                                   action_id,texture_id,before_path,after_path
                               ) VALUES(?,?,?,?)""",
                            (token, match["id"], old_path, new_path),
                        )
                        connection.execute(
                            "UPDATE textures SET local_path=?,local_path_key=? WHERE id=?",
                            (new_path, _path_key(new_path), match["id"]),
                        )
                    _version_id, version_added = self._insert_file_version(
                        connection, record, match["id"], action_id=token,
                    )
                    result.linked += int(bool(new_path))
                    result.versions_added += int(version_added)
                    reason = (
                        "Recognized by normalized game serial and exact explicit PCSX2 "
                        "replacement identity; existing metadata and hashes were preserved."
                    )
                    reason += apply_confirmed_classification(
                        number, record, match["id"], _version_id,
                    )
                    if new_path and new_path != old_path and self._file_available(old_path):
                        reason += " The existing local file path is valid and was retained."
                    elif new_path and new_path != old_path and not old_path:
                        reason += " The missing local path was linked to the scanned file."
                    elif new_path and new_path != old_path:
                        reason += " The unavailable local path was repaired."
                    else:
                        reason += " The existing local path was unchanged."
                    decide(number, "recognized", reason, match["id"])
                    continue

                game_id = self._game_id(record)
                exact_game = connection.execute(
                    """SELECT id,title,disc_serial,executable_crc,region,revision
                       FROM games WHERE id=? AND disc_serial=?""",
                    (game_id, staged_row["serial_key"]),
                ).fetchone()
                if exact_game is None:
                    possible_release = next(
                        (
                            game for game in connection.execute(
                                """SELECT id,title,disc_serial,executable_crc,region,revision
                                   FROM games WHERE disc_serial=?""",
                                (staged_row["serial_key"],),
                            )
                            if self._scan_release_status(record, game) != "conflict"
                        ),
                        None,
                    )
                    if possible_release is not None:
                        decide(
                            number, "ambiguous",
                            "The serial has an existing release that cannot be distinguished "
                            "from this scan entry; no new texture was added.",
                        )
                        continue
                existing_id = self._record_by_id(record["id"])
                if existing_id is not None:
                    decide(
                        number, "conflict",
                        "The scan record ID already belongs to a different catalog texture.",
                        record["id"],
                    )
                    continue
                existing_game = exact_game
                if existing_game is not None:
                    if self._scan_game_title_conflicts(record, existing_game):
                        decide(
                            number, "conflict",
                            "The game title conflicts with the existing release for this serial.",
                        )
                        continue
                    if (
                        record["game"].casefold() == "unassigned"
                        or re.sub(r"[\s_.-]", "", record["game"]).upper()
                        == re.sub(r"[\s_.-]", "", existing_game["disc_serial"]).upper()
                    ):
                        record["game"] = existing_game["title"]
                    else:
                        try:
                            from game_identity import known_title

                            bundled_title = known_title(existing_game["disc_serial"])
                        except (ImportError, OSError, UnicodeError, ValueError):
                            bundled_title = None
                        if bundled_title and record["game"].casefold() == bundled_title.casefold():
                            record["game"] = existing_game["title"]
                conflicting_game_id = connection.execute(
                    """SELECT id,disc_serial,executable_crc,region,revision
                       FROM games WHERE id=?""",
                    (game_id,),
                ).fetchone()
                if conflicting_game_id is not None and (
                    conflicting_game_id["disc_serial"] != record["game_serial"]
                    or self._scan_release_status(record, conflicting_game_id) != "match"
                ):
                    decide(
                        number, "conflict",
                        "The generated release identity collides with different catalog "
                        "release metadata.",
                    )
                    continue
                if record["folder"] and not connection.execute(
                    "SELECT 1 FROM folders WHERE name=?", (record["folder"],)
                ).fetchone():
                    connection.execute(
                        """INSERT OR IGNORE INTO scan_undo_folders(action_id,name)
                           VALUES(?,?)""",
                        (token, record["folder"]),
                    )
                if record["decoded_pixel_hash"] and not connection.execute(
                    "SELECT 1 FROM visual_assets WHERE decoded_pixel_hash=?",
                    (record["decoded_pixel_hash"],),
                ).fetchone():
                    connection.execute(
                        """INSERT OR IGNORE INTO scan_undo_assets(action_id,asset_id)
                           VALUES(?,?)""",
                        (token, f"pixel:{record['decoded_pixel_hash']}"),
                    )
                if connection.execute(
                    "SELECT 1 FROM games WHERE id=?", (game_id,)
                ).fetchone() is None:
                    connection.execute(
                        "INSERT OR IGNORE INTO scan_undo_games(action_id,game_id) VALUES(?,?)",
                        (token, game_id),
                    )
                self._insert_record(connection, record)
                result.linked += int(bool(record["path"]))
                result.versions_added += int(bool(record["path"]))
                version_row = None
                if record["path"]:
                    version_row = connection.execute(
                        """SELECT id FROM texture_file_versions
                           WHERE texture_id=? AND local_path_key=? AND file_sha256=?""",
                        (record["id"], _path_key(record["path"]), record["file_sha256"]),
                    ).fetchone()
                connection.execute(
                    """INSERT INTO scan_undo_added(
                           action_id,texture_id,game_id,record_number
                       ) VALUES(?,?,?,?)""",
                    (token, record["id"], game_id, number),
                )
                if record["variant_of"]:
                    connection.execute(
                        """INSERT OR IGNORE INTO scan_import_relationships(
                               action_id,source_id,target_id,relation_type
                           ) VALUES(?,?,?,'variant_of')""",
                        (token, record["id"], record["variant_of"]),
                    )
                for related in record["related"]:
                    connection.execute(
                        """INSERT OR IGNORE INTO scan_import_relationships(
                               action_id,source_id,target_id,relation_type
                           ) VALUES(?,?,?,?)""",
                        (
                            token, record["id"], str(related["id"]),
                            str(related["relation"]),
                        ),
                    )
                decide(
                    number, "imported",
                    "Added as a new texture under the matching serial and release identity."
                    + apply_confirmed_classification(
                        number, record, record["id"],
                        version_row["id"] if version_row is not None else None,
                    ),
                    record["id"],
                )

            for relation in connection.execute(
                """SELECT source_id,target_id,relation_type
                   FROM scan_import_relationships WHERE action_id=?""",
                (token,),
            ):
                cancelled()
                if relation["source_id"] == relation["target_id"]:
                    connection.execute(
                        """INSERT OR IGNORE INTO scan_missing_relationships(
                               action_id,source_id
                           ) VALUES(?,?)""",
                        (token, relation["source_id"]),
                    )
                    continue
                endpoints = connection.execute(
                    "SELECT COUNT(*) FROM textures WHERE id IN (?,?)",
                    (relation["source_id"], relation["target_id"]),
                ).fetchone()[0]
                if endpoints != (1 if relation["source_id"] == relation["target_id"] else 2):
                    connection.execute(
                        """INSERT OR IGNORE INTO scan_missing_relationships(
                               action_id,source_id
                           ) VALUES(?,?)""",
                        (token, relation["source_id"]),
                    )
                    continue
                connection.execute(
                    """INSERT OR IGNORE INTO texture_relationships(
                           source_texture_id,target_texture_id,relation_type
                       ) VALUES(?,?,?)""",
                    (
                        relation["source_id"], relation["target_id"],
                        relation["relation_type"],
                    ),
                )

            connection.execute(
                """INSERT OR IGNORE INTO scan_undo_relationships(
                       action_id,source_id,target_id,relation_type
                   )
                   SELECT ?,r.source_texture_id,r.target_texture_id,r.relation_type
                   FROM texture_relationships r
                   WHERE r.source_texture_id IN (
                       SELECT texture_id FROM scan_undo_added WHERE action_id=?
                   )""",
                (token, token),
            )
            for row in connection.execute(
                "SELECT texture_id,record_number FROM scan_undo_added WHERE action_id=?",
                (token,),
            ):
                current = self.get_texture(row["texture_id"])
                connection.execute(
                    """UPDATE scan_undo_added SET after_json=?
                       WHERE action_id=? AND texture_id=?""",
                    (_json(current), token, row["texture_id"]),
                )
                if connection.execute(
                    """SELECT 1 FROM scan_missing_relationships
                       WHERE action_id=? AND source_id=?""",
                    (token, row["texture_id"]),
                ).fetchone():
                    decision = retained_decisions.get(row["record_number"])
                    if decision is not None:
                        decision.reason += (
                            " Relationships to missing or self-referential texture IDs "
                            "were not created."
                        )

            connection.execute("DELETE FROM scan_import_input WHERE action_id=?", (token,))
            connection.execute("DELETE FROM scan_import_groups WHERE action_id=?", (token,))
            connection.execute(
                "DELETE FROM scan_import_relationships WHERE action_id=?", (token,)
            )
            connection.execute(
                "DELETE FROM scan_missing_relationships WHERE action_id=?", (token,)
            )
            connection.execute(
                """INSERT OR IGNORE INTO scan_undo_version_reviews(
                       action_id,texture_id,version_id,classification_revision
                   )
                   SELECT ?,v.texture_id,v.id,v.classification_revision
                   FROM texture_file_versions v
                   WHERE v.texture_id IN (
                       SELECT texture_id FROM scan_undo_added WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_paths WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_versions WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_version_states WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_version_evidence WHERE action_id=?
                   )""",
                (token, token, token, token, token, token),
            )
            cancelled()
            has_undo = bool(
                connection.execute(
                    "SELECT 1 FROM scan_undo_added WHERE action_id=? "
                    "UNION ALL SELECT 1 FROM scan_undo_paths WHERE action_id=? "
                    "UNION ALL SELECT 1 FROM scan_undo_versions WHERE action_id=? "
                    "UNION ALL SELECT 1 FROM scan_undo_version_states "
                    "WHERE action_id=? "
                    "UNION ALL SELECT 1 FROM scan_undo_version_evidence "
                    "WHERE action_id=? LIMIT 1",
                    (token, token, token, token, token),
                ).fetchone()
            )
            cancelled()
            if before_commit_callback is not None:
                before_commit_callback()
            cancelled()
            source_cursor = connection.execute(
                """SELECT local_path,file_sha256,file_size,file_mtime_ns,
                          file_ctime_ns,file_inode
                   FROM scan_confirmed_source_checks WHERE action_id=?
                   ORDER BY record_number""",
                (token,),
            )
            while rows := source_cursor.fetchmany(100):
                for row in rows:
                    cancelled()
                    source = Path(row["local_path"])
                    expected_hash = row["file_sha256"]
                    expected_signature = (
                        row["file_size"], row["file_mtime_ns"],
                        row["file_ctime_ns"], row["file_inode"],
                    )
                    try:
                        before_stat = source.stat()
                        digest = hashlib.sha256()
                        with source.open("rb") as stream:
                            while chunk := stream.read(1024 * 1024):
                                cancelled()
                                digest.update(chunk)
                        after_stat = source.stat()
                    except OSError as error:
                        raise ValueError(
                            "A confirmed scan source became unavailable before commit."
                        ) from error
                    if (
                        source_signature(before_stat) != expected_signature
                        or source_signature(after_stat) != expected_signature
                        or digest.hexdigest().casefold() != expected_hash
                    ):
                        raise ValueError(
                            "A confirmed scan source changed before commit; the scan was rolled back."
                        )
            connection.execute(
                "DELETE FROM scan_confirmed_source_checks WHERE action_id=?",
                (token,),
            )
            cancelled()

        result.database_transaction_seconds = time.perf_counter() - integration_started
        result.decisions = [item[3] for item in decision_heap]
        result.decisions.sort(
            key=lambda decision: (
                -SCAN_DECISION_PRIORITY[decision.action], decision.record_number,
            )
        )
        if has_undo:
            result.undo_token = token
        return result

    def undo_scanned_import(self, token: str) -> int:
        """Undo safely and retain row deltas for an identity-preserving redo."""
        self._ensure_scan_redo_capture()
        previous = self.connection.execute(
            "SELECT * FROM temp.scan_import_redo WHERE action_id=?", (token,)
        ).fetchone()
        if previous is not None and previous["undone"]:
            raise ValueError("The scan import is already undone.")
        if self.connection.execute(
            "SELECT 1 FROM temp.gui_catalog_undo_active WHERE token!=''"
        ).fetchone():
            raise ValueError("Another catalog undo capture is active.")
        capture = self.create_catalog_undo_capture()
        try:
            with self.transaction() as connection:
                count = self._undo_scanned_import(token)
                self.finalize_catalog_undo_capture(capture, _prepared=True)
                connection.execute(
                    """INSERT OR REPLACE INTO temp.scan_import_redo(
                           action_id,capture_token,undone,changed_count
                       ) VALUES(?,?,1,?)""",
                    (token, capture, count),
                )
                connection.execute(
                    "DELETE FROM temp.scan_import_redo_targets WHERE action_id=?", (token,)
                )
                for row in connection.execute(
                    """SELECT texture_id FROM scan_undo_added WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_paths WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_versions WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_version_states WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_version_evidence WHERE action_id=?""",
                    (token,) * 5,
                ):
                    connection.execute(
                        """INSERT INTO temp.scan_import_redo_targets(
                               action_id,texture_id,state_json
                           ) VALUES(?,?,?)""",
                        (token, row["texture_id"], _json(
                            self._scan_redo_target_state(row["texture_id"], token)
                        )),
                    )
        except BaseException:
            self.connection.execute("UPDATE temp.gui_catalog_undo_active SET token=''")
            self.discard_catalog_undo_capture(capture)
            raise
        if previous is not None:
            self.discard_catalog_undo_capture(previous["capture_token"])
        return count

    def _ensure_scan_redo_capture(self) -> None:
        self._ensure_catalog_undo_capture()
        self.connection.execute(
            """CREATE TEMP TABLE IF NOT EXISTS scan_import_redo(
                   action_id TEXT PRIMARY KEY,capture_token TEXT NOT NULL,
                   undone INTEGER NOT NULL,changed_count INTEGER NOT NULL
               )"""
        )
        self.connection.execute(
            """CREATE TEMP TABLE IF NOT EXISTS scan_import_redo_targets(
                   action_id TEXT NOT NULL,texture_id TEXT NOT NULL,state_json TEXT NOT NULL,
                   PRIMARY KEY(action_id,texture_id)
               )"""
        )
        self.connection.commit()

    def _scan_redo_target_state(self, texture_id: str, token: str) -> dict[str, Any]:
        texture = self.get_texture(texture_id)
        target = self.connection.execute(
            "SELECT game_id FROM textures WHERE id=?", (texture_id,)
        ).fetchone()
        if target is None:
            target = self.connection.execute(
                """SELECT game_id,after_json FROM scan_undo_added
                   WHERE action_id=? AND texture_id=?""", (token, texture_id),
            ).fetchone()
            identity = json.loads(target["after_json"]) if target is not None else None
        else:
            identity = texture
        game = None
        peers = []
        if target is not None:
            game_row = self.connection.execute(
                "SELECT * FROM games WHERE id=?", (target["game_id"],)
            ).fetchone()
            game = dict(game_row) if game_row is not None else None
            peers = [
                dict(row) for row in self.connection.execute(
                    """SELECT id FROM textures WHERE game_id=?
                       AND pcsx2_identifier=? COLLATE NOCASE
                       AND pcsx2_filename=? COLLATE NOCASE ORDER BY id""",
                    (target["game_id"], identity["pcsx2_identifier"], identity["file_name"]),
                )
            ]
        return {
            "texture": texture,
            "game": game,
            "replacement_peers": peers,
            "documentation": self._documentation_state(texture_id),
            "versions": [
                dict(row) for row in self.connection.execute(
                    "SELECT * FROM texture_file_versions WHERE texture_id=? ORDER BY id",
                    (texture_id,),
                )
            ],
            "relationships": [
                dict(row) for row in self.connection.execute(
                    """SELECT * FROM texture_relationships
                       WHERE source_texture_id=? OR target_texture_id=?
                       ORDER BY source_texture_id,target_texture_id,relation_type""",
                    (texture_id, texture_id),
                )
            ],
        }

    def redo_scanned_import(self, token: str) -> int:
        """Restore an undone scan without rescanning files or replacing later edits."""
        self._ensure_scan_redo_capture()
        action = self.connection.execute(
            "SELECT * FROM temp.scan_import_redo WHERE action_id=?", (token,)
        ).fetchone()
        if action is None or not action["undone"]:
            raise ValueError("The scan import has no remaining redo changes.")
        if self.connection.execute(
            "SELECT 1 FROM temp.gui_catalog_undo_active WHERE token!=''"
        ).fetchone():
            raise ValueError("Another catalog undo capture is active.")
        # Prepare replay before the transaction: catalog capture setup commits.
        self._ensure_catalog_undo_capture()
        with self.transaction() as connection:
            for row in connection.execute(
                """SELECT texture_id,state_json FROM temp.scan_import_redo_targets
                   WHERE action_id=? ORDER BY texture_id""", (token,)
            ):
                if _json(
                    self._scan_redo_target_state(row["texture_id"], token)
                ) != row["state_json"]:
                    raise ValueError(
                        "A scan target changed after undo; redo was cancelled."
                    )
            self.apply_catalog_undo_capture(
                action["capture_token"], undo=True, _prepared=True,
            )
            if self.fts5_available:
                for row in connection.execute(
                    "SELECT texture_id FROM scan_undo_added WHERE action_id=?", (token,)
                ):
                    texture_id = row["texture_id"]
                    connection.execute(
                        "DELETE FROM texture_search WHERE texture_id=?", (texture_id,)
                    )
                    connection.execute(
                        "INSERT INTO texture_search(texture_id,content) VALUES(?,?)",
                        (texture_id, self._searchable(self.get_texture(texture_id))),
                    )
            connection.execute(
                "UPDATE temp.scan_import_redo SET undone=0 WHERE action_id=?", (token,)
            )
        return int(action["changed_count"])

    def _undo_scanned_import(self, token: str) -> int:
        """Undo one scan action only when its imported rows and relinks have not diverged."""
        added_count = self.connection.execute(
            "SELECT COUNT(*) FROM scan_undo_added WHERE action_id=?", (token,)
        ).fetchone()[0]
        path_count = self.connection.execute(
            "SELECT COUNT(*) FROM scan_undo_paths WHERE action_id=?", (token,)
        ).fetchone()[0]
        version_count = self.connection.execute(
            "SELECT COUNT(*) FROM scan_undo_versions WHERE action_id=?", (token,)
        ).fetchone()[0]
        version_state_count = self.connection.execute(
            "SELECT COUNT(*) FROM scan_undo_version_states WHERE action_id=?", (token,)
        ).fetchone()[0]
        evidence_count = self.connection.execute(
            "SELECT COUNT(*) FROM scan_undo_version_evidence WHERE action_id=?", (token,)
        ).fetchone()[0]
        if not (added_count or path_count or version_count or version_state_count or evidence_count):
            raise ValueError("The scan undo action has no remaining changes.")
        changed_target_count = self.connection.execute(
            """SELECT COUNT(DISTINCT texture_id) FROM (
                   SELECT texture_id FROM scan_undo_paths WHERE action_id=?
                   UNION ALL
                   SELECT texture_id FROM scan_undo_versions WHERE action_id=?
                   UNION ALL
                   SELECT texture_id FROM scan_undo_version_states WHERE action_id=?
                   UNION ALL
                   SELECT texture_id FROM scan_undo_version_evidence WHERE action_id=?
               ) WHERE texture_id NOT IN (
                   SELECT texture_id FROM scan_undo_added WHERE action_id=?
               )""",
            (token, token, token, token, token),
        ).fetchone()[0]
        with self.transaction() as connection:
            if connection.execute(
                """SELECT 1 FROM texture_file_versions v
                   LEFT JOIN scan_undo_version_reviews r
                     ON r.action_id=? AND r.version_id=v.id
                   WHERE v.texture_id IN (
                       SELECT texture_id FROM scan_undo_added WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_paths WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_versions WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_version_states WHERE action_id=?
                       UNION SELECT texture_id FROM scan_undo_version_evidence WHERE action_id=?
                   ) AND (
                       (r.version_id IS NOT NULL AND
                        v.classification_revision!=r.classification_revision)
                       OR (r.version_id IS NULL AND
                           (v.classification_revision>0 OR v.classification_status='confirmed'
                            OR v.workflow_status='confirmed'))
                   ) LIMIT 1""",
                (token, token, token, token, token, token),
            ).fetchone():
                raise ValueError(
                    "A local file version was reviewed after scanning; undo was cancelled."
                )
            added_cursor = connection.execute(
                """SELECT texture_id,after_json FROM scan_undo_added
                   WHERE action_id=? ORDER BY texture_id""",
                (token,),
            )
            while rows := added_cursor.fetchmany(100):
                for row in rows:
                    current = self.get_texture(row["texture_id"])
                    if current is None or _json(current) != row["after_json"]:
                        raise ValueError(
                            "An imported texture changed after scanning; undo was cancelled."
                        )
                    documentation = connection.execute(
                        """SELECT after_json FROM scan_undo_recognition_documents
                           WHERE action_id=? AND texture_id=?""",
                        (token, row["texture_id"]),
                    ).fetchone()
                    for table in ("texture_categories", "texture_entity_associations"):
                        if not connection.execute(
                            f"SELECT 1 FROM {table} WHERE texture_id=? LIMIT 1",
                            (row["texture_id"],),
                        ).fetchone():
                            continue
                        current_documentation = self._documentation_state(row["texture_id"])
                        if (
                            documentation is None or current_documentation is None
                            or current_documentation != json.loads(documentation["after_json"])
                        ):
                            raise ValueError(
                                "An imported texture has later documentation; undo was cancelled."
                            )
                    if connection.execute(
                        "SELECT 1 FROM record_revisions WHERE texture_id=? LIMIT 1",
                        (row["texture_id"],),
                    ).fetchone():
                        raise ValueError(
                            "An imported texture has later documentation; undo was cancelled."
                        )
                    if self._scan_relationships_diverged(token, row["texture_id"]):
                        raise ValueError(
                            "Relationships changed after scanning; undo was cancelled."
                        )

            path_cursor = connection.execute(
                """SELECT texture_id,after_path FROM scan_undo_paths
                   WHERE action_id=? ORDER BY texture_id""",
                (token,),
            )
            while rows := path_cursor.fetchmany(100):
                for row in rows:
                    current = connection.execute(
                        "SELECT local_path FROM textures WHERE id=?", (row["texture_id"],)
                    ).fetchone()
                    if current is None or current["local_path"] != row["after_path"]:
                        raise ValueError(
                            "A repaired local path changed after scanning; undo was cancelled."
                        )

            for row in connection.execute(
                """SELECT version_id,before_available,after_available
                   FROM scan_undo_version_states WHERE action_id=?""",
                (token,),
            ):
                current = connection.execute(
                    "SELECT available FROM texture_file_versions WHERE id=?",
                    (row["version_id"],),
                ).fetchone()
                if current is None or current["available"] != row["after_available"]:
                    raise ValueError(
                        "A local file version changed after scanning; undo was cancelled."
                    )
            for row in connection.execute(
                """SELECT * FROM scan_undo_version_evidence WHERE action_id=?""", (token,)
            ):
                current = connection.execute(
                    "SELECT * FROM texture_file_versions WHERE id=? AND texture_id=?",
                    (row["version_id"], row["texture_id"]),
                ).fetchone()
                if current is None or _json({
                    key: current[key] for key in VERSION_EVIDENCE_FIELDS
                }) != row["after_json"]:
                    raise ValueError(
                        "A local file version changed after scanning; undo was cancelled."
                    )

            created_games = connection.execute(
                "SELECT game_id FROM scan_undo_games WHERE action_id=?", (token,)
            )
            for game in created_games:
                if connection.execute(
                    """SELECT 1 FROM entity_games WHERE game_id=? LIMIT 1""",
                    (game["game_id"],),
                ).fetchone():
                    raise ValueError(
                        "A newly imported game's documentation changed; undo was cancelled."
                    )

            connection.execute(
                """UPDATE textures SET
                       local_path=(SELECT before_path FROM scan_undo_paths p
                                   WHERE p.action_id=? AND p.texture_id=textures.id),
                       local_path_key=catalog_path_key(
                           (SELECT before_path FROM scan_undo_paths p
                            WHERE p.action_id=? AND p.texture_id=textures.id)
                       )
                   WHERE id IN (SELECT texture_id FROM scan_undo_paths WHERE action_id=?)""",
                (token, token, token),
            )
            if added_count:
                connection.execute(
                    """DELETE FROM texture_relationships
                       WHERE source_texture_id IN (
                           SELECT texture_id FROM scan_undo_added WHERE action_id=?
                       ) OR target_texture_id IN (
                           SELECT texture_id FROM scan_undo_added WHERE action_id=?
                       )""",
                    (token, token),
                )
                if self.fts5_available:
                    connection.execute(
                        """DELETE FROM texture_search WHERE texture_id IN (
                               SELECT texture_id FROM scan_undo_added WHERE action_id=?
                           )""",
                        (token,),
                    )
                connection.execute(
                    "DELETE FROM textures WHERE id IN "
                    "(SELECT texture_id FROM scan_undo_added WHERE action_id=?)",
                    (token,),
                )
            for game in connection.execute(
                "SELECT game_id FROM scan_undo_games WHERE action_id=?", (token,)
            ):
                connection.execute(
                    """DELETE FROM games WHERE id=?
                       AND NOT EXISTS(SELECT 1 FROM textures WHERE game_id=games.id)
                       AND NOT EXISTS(SELECT 1 FROM entity_games WHERE game_id=games.id)""",
                    (game["game_id"],),
                )
            connection.execute(
                """DELETE FROM visual_assets
                   WHERE id IN (
                       SELECT asset_id FROM scan_undo_assets WHERE action_id=?
                   )
                   AND metadata_json='{}'
                   AND NOT EXISTS(
                       SELECT 1 FROM visual_asset_textures
                       WHERE visual_asset_id=visual_assets.id
                   )""",
                (token,),
            )
            connection.execute(
                """DELETE FROM folders
                   WHERE name IN (
                       SELECT name FROM scan_undo_folders WHERE action_id=?
                   )
                   AND NOT EXISTS(
                       SELECT 1 FROM textures WHERE textures.folder=folders.name
                   )""",
                (token,),
            )
            for row in connection.execute(
                "SELECT * FROM scan_undo_version_evidence WHERE action_id=?", (token,)
            ):
                before = json.loads(row["before_json"])
                connection.execute(
                    """UPDATE texture_file_versions SET source_kind=?,classification=?,
                           classification_status=?,dump_organization=?,replacement_location=?,
                           workflow_status=?,
                           classification_revision=COALESCE(?,classification_revision)
                       WHERE id=? AND texture_id=?""",
                    (*(before[key] for key in VERSION_EVIDENCE_FIELDS),
                     before.get("classification_revision"),
                     row["version_id"], row["texture_id"]),
                )
            connection.execute(
                "DELETE FROM texture_file_versions WHERE id IN "
                "(SELECT version_id FROM scan_undo_versions WHERE action_id=?)",
                (token,),
            )
            connection.execute(
                """UPDATE texture_file_versions SET available=(
                       SELECT before_available FROM scan_undo_version_states s
                       WHERE s.action_id=? AND s.version_id=texture_file_versions.id
                   ) WHERE id IN (
                       SELECT version_id FROM scan_undo_version_states WHERE action_id=?
                   )""",
                (token, token),
            )
        return added_count + changed_target_count

    def discard_scanned_import_undo(self, token: str) -> int:
        """Forget one scan undo action after its history entry is evicted or cleared."""
        self._ensure_scan_redo_capture()
        action = self.connection.execute(
            "SELECT capture_token FROM temp.scan_import_redo WHERE action_id=?", (token,)
        ).fetchone()
        if action is not None:
            self.discard_catalog_undo_capture(action["capture_token"])
        deleted = 0
        with self.transaction() as connection:
            connection.execute(
                "DELETE FROM temp.scan_import_redo WHERE action_id=?", (token,)
            )
            connection.execute(
                "DELETE FROM temp.scan_import_redo_targets WHERE action_id=?", (token,)
            )
            for table in (
                "scan_undo_added", "scan_undo_paths", "scan_undo_games",
                "scan_undo_folders", "scan_undo_relationships", "scan_undo_assets",
                "scan_undo_versions", "scan_undo_version_states",
                "scan_undo_version_reviews",                 "scan_undo_version_evidence", "scan_undo_recognition_documents",
            ):
                deleted += connection.execute(
                    f"DELETE FROM {table} WHERE action_id=?", (token,)
                ).rowcount
        return deleted

    def _scan_relationships_diverged(self, token: str, texture_id: str) -> bool:
        current_not_saved = self.connection.execute(
            """SELECT 1 FROM (
                   SELECT source_texture_id,target_texture_id,relation_type
                   FROM texture_relationships
                   WHERE source_texture_id=? OR target_texture_id=?
                   EXCEPT
                   SELECT source_id,target_id,relation_type
                   FROM scan_undo_relationships
                   WHERE action_id=? AND (source_id=? OR target_id=?)
               ) LIMIT 1""",
            (texture_id, texture_id, token, texture_id, texture_id),
        ).fetchone()
        if current_not_saved:
            return True
        saved_not_current = self.connection.execute(
            """SELECT 1 FROM (
                   SELECT source_id,target_id,relation_type
                   FROM scan_undo_relationships
                   WHERE action_id=? AND (source_id=? OR target_id=?)
                   EXCEPT
                   SELECT source_texture_id,target_texture_id,relation_type
                   FROM texture_relationships
                   WHERE source_texture_id=? OR target_texture_id=?
               ) LIMIT 1""",
            (token, texture_id, texture_id, texture_id, texture_id),
        ).fetchone()
        return saved_not_current is not None

    @staticmethod
    def _import_fingerprint(record: dict[str, Any]) -> str:
        relationship_fields = {"related", "variant_of"}
        return _json({
            field: value for field, value in record.items()
            if field not in relationship_fields
        })

    @staticmethod
    def _collect_relationships(
        record: dict[str, Any], connection: sqlite3.Connection
    ) -> None:
        if record["variant_of"]:
            connection.execute(
                "INSERT OR IGNORE INTO import_relationships(source_id, target_id, relation_type) "
                "VALUES (?, ?, 'variant_of')",
                (record["id"], record["variant_of"]),
            )
        for related in record["related"]:
            if not isinstance(related, dict) or not related.get("id") or not related.get("relation"):
                raise ValueError("Each related texture requires id and relation.")
            connection.execute(
                "INSERT OR IGNORE INTO import_relationships(source_id, target_id, relation_type) "
                "VALUES (?, ?, ?)",
                (record["id"], str(related["id"]), str(related["relation"])),
            )

    def _insert_file_version(
        self,
        connection: sqlite3.Connection,
        record: dict[str, Any],
        texture_id: str,
        *,
        action_id: str | None = None,
    ) -> tuple[str | None, bool]:
        path = record["path"]
        if not path:
            return None, False
        path_key = _path_key(path)
        version_id = uuid.uuid5(
            TEXTURE_ID_NAMESPACE,
            _json(["local-file-version", texture_id, path_key, record["file_sha256"]]),
        ).hex
        matching = connection.execute(
            """SELECT id FROM texture_file_versions
               WHERE texture_id=? AND local_path_key=? AND file_sha256=?""",
            (texture_id, path_key, record["file_sha256"]),
        ).fetchone()
        if matching is not None:
            version_id = matching["id"]
        source_kind = record["source_kind"]
        classification = (
            "replacement" if source_kind == "replacement"
            else "original" if source_kind == "dump"
            else "unknown"
        )
        location = classify_folder_location(local_file_parent(path), source_kind=source_kind)
        organization = location["dump_organization"]
        if organization not in ("organized", "unorganized"):
            organization = "unknown"
        replacement_location = location["replacement_location"]
        if replacement_location not in ("active", "inactive", "backup", "work in progress"):
            replacement_location = "unknown"
        classification_status = "suggested" if classification != "unknown" else "unverified"
        workflow_status = (
            "suggested" if organization != "unknown" or replacement_location != "unknown"
            else "unverified"
        )
        current_available = int(self._file_available(path))
        existing_versions = connection.execute(
            """SELECT id,available FROM texture_file_versions
               WHERE texture_id=? AND local_path_key=?""",
            (texture_id, path_key),
        ).fetchall()
        for existing in existing_versions:
            is_same_content = existing["id"] == version_id
            available = int(current_available and is_same_content)
            if existing["available"] == available:
                continue
            if action_id:
                connection.execute(
                    """INSERT OR IGNORE INTO scan_undo_version_states(
                           action_id,texture_id,version_id,before_available,after_available
                       ) VALUES(?,?,?,?,?)""",
                    (
                        action_id, texture_id, existing["id"],
                        existing["available"], available,
                    ),
                )
            connection.execute(
                "UPDATE texture_file_versions SET available=? WHERE id=?",
                (available, existing["id"]),
            )
        values = (
            version_id, texture_id, path, path_key,
            *(record[field] for field in HASH_FIELDS),
            record["width"], record["height"], record["image_format"],
            None if record["alpha"] is None else int(record["alpha"]),
            _json(record["transparency"]) if record["transparency"] is not None else None,
            _json(record["palette"]) if record["palette"] is not None else None,
            record["mipmap_count"], source_kind, classification, record["file_size"],
            current_available, record.get("file_mtime_ns"), record.get("file_ctime_ns"),
            record.get("file_inode"), classification_status, organization,
            replacement_location, workflow_status,
        )
        cursor = connection.execute(
            """INSERT OR IGNORE INTO texture_file_versions(
                   id,texture_id,local_path,local_path_key,file_sha256,
                   decoded_pixel_hash,rgb_hash,alpha_hash,perceptual_hash,
                   width,height,image_format,alpha,transparency_json,palette_json,
                   mipmap_count,source_kind,classification,file_size,available,
                   file_mtime_ns,file_ctime_ns,file_inode,classification_status,
                   dump_organization,replacement_location,workflow_status
               ) VALUES(""" + ",".join("?" for _ in values) + ")",
            values,
        )
        if not cursor.rowcount and matching is not None:
            previous = connection.execute(
                "SELECT * FROM texture_file_versions WHERE id=?", (version_id,)
            ).fetchone()
            before = {key: previous[key] for key in VERSION_EVIDENCE_FIELDS}
            after = dict(before)
            after["source_kind"] = source_kind
            if (
                source_kind
                and previous["source_kind"]
                and source_kind != previous["source_kind"]
                and (
                    previous["classification_status"] == "confirmed"
                    or previous["workflow_status"] == "confirmed"
                )
            ):
                after["source_kind"] = previous["source_kind"]
            if (
                previous["classification_status"] != "confirmed"
                and previous["workflow_status"] != "confirmed"
            ):
                after["classification"] = classification
                after["classification_status"] = classification_status
            effective_source = {
                "original": "dump", "replacement": "replacement",
            }.get(after["classification"], source_kind)
            if (
                previous["classification_status"] != "confirmed"
                and previous["workflow_status"] != "confirmed"
            ):
                effective_location = (
                    classify_folder_location(local_file_parent(path), source_kind=effective_source)
                    if effective_source in ("dump", "replacement")
                    else {"dump_organization": "unspecified",
                          "replacement_location": "unspecified"}
                )
                org = effective_location["dump_organization"]
                state = effective_location["replacement_location"]
                after["dump_organization"] = (
                    org if org in ("organized", "unorganized") else "unknown"
                )
                after["replacement_location"] = (
                    state if state in ("active", "inactive", "backup", "work in progress")
                    else "unknown"
                )
                after["workflow_status"] = (
                    "suggested" if after["dump_organization"] != "unknown"
                    or after["replacement_location"] != "unknown" else "unverified"
                )
            if before != after:
                if action_id:
                    connection.execute(
                        """INSERT INTO scan_undo_version_evidence(
                               action_id,texture_id,version_id,before_json,after_json
                           ) VALUES(?,?,?,?,?)
                           ON CONFLICT(action_id,version_id) DO UPDATE SET
                               after_json=excluded.after_json""",
                        (action_id, texture_id, version_id, _json(before), _json(after)),
                    )
                connection.execute(
                    """UPDATE texture_file_versions SET source_kind=?,classification=?,
                           classification_status=?,dump_organization=?,replacement_location=?,
                           workflow_status=? WHERE id=?""",
                    (*(after[key] for key in VERSION_EVIDENCE_FIELDS), version_id),
                )
        connection.execute(
            """UPDATE texture_file_versions
               SET file_size=?,file_mtime_ns=?,file_ctime_ns=?,file_inode=?
               WHERE id=? AND texture_id=?""",
            (
                record["file_size"], record.get("file_mtime_ns"),
                record.get("file_ctime_ns"), record.get("file_inode"),
                version_id, texture_id,
            ),
        )
        if cursor.rowcount and action_id:
            connection.execute(
                """INSERT OR IGNORE INTO scan_undo_versions(
                       action_id,texture_id,version_id
                   ) VALUES(?,?,?)""",
                (action_id, texture_id, version_id),
            )
        return version_id, bool(cursor.rowcount)

    def file_versions(self, texture_id: str) -> list[dict[str, Any]]:
        """Return local file versions for a documented texture target."""
        texture = self.connection.execute(
            "SELECT local_path_key FROM textures WHERE id=?", (texture_id,)
        ).fetchone()
        if texture is None:
            return []
        rows = self.connection.execute(
            """SELECT * FROM texture_file_versions WHERE texture_id=?
               ORDER BY local_path_key, file_sha256, id""",
            (texture_id,),
        )
        versions = []
        for row in rows:
            version = dict(row)
            version["provenance"] = json.loads(version.get("provenance_json") or "{}")
            version["available"] = bool(
                version["available"] and self._file_available(version["local_path"])
            )
            version["is_preferred"] = (
                bool(version["local_path_key"])
                and version["local_path_key"] == texture["local_path_key"]
                and version["available"]
            )
            versions.append(version)
        return versions

    def texture_file_workflow_summaries(
        self, texture_ids: Iterable[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Return grouped local-version workflow evidence for a bounded texture page."""
        identifiers = list(dict.fromkeys(
            str(texture_id) for texture_id in texture_ids if texture_id
        ))
        summaries: dict[str, list[dict[str, Any]]] = {
            texture_id: [] for texture_id in identifiers
        }
        for start in range(0, len(identifiers), 400):
            batch = identifiers[start:start + 400]
            placeholders = ",".join("?" for _ in batch)
            rows = self.connection.execute(
                f"""SELECT texture_id,classification,dump_organization,
                           replacement_location,workflow_status,COUNT(*) AS version_count
                    FROM texture_file_versions
                    WHERE texture_id IN ({placeholders})
                    GROUP BY texture_id,classification,dump_organization,
                             replacement_location,workflow_status
                    ORDER BY texture_id,classification,dump_organization,
                             replacement_location,workflow_status""",
                batch,
            )
            for row in rows:
                item = dict(row)
                summaries[item["texture_id"]].append(item)
        return summaries

    @staticmethod
    def verify_file_version_for_classification(expected: dict[str, Any]) -> tuple | None:
        """Hash available evidence without holding a SQLite transaction."""
        if not expected.get("available"):
            return None
        if not expected.get("file_sha256"):
            raise ValueError("This file has no recorded SHA-256; rescan before review.")
        try:
            path = Path(expected["local_path"])
            before = path.stat()
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
            after = path.stat()
        except OSError as error:
            raise ValueError("The local file is unavailable; refresh review.") from error
        def signature(stat: os.stat_result) -> tuple:
            return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino
        if signature(before) != signature(after) or digest.hexdigest() != expected["file_sha256"]:
            raise ValueError("The local file changed; rescan before review.")
        return signature(after)

    def set_file_version_classification(
        self, texture_id: str, version_id: str, *, expected: dict[str, Any],
        classification: str, dump_organization: str = "unknown",
        replacement_location: str = "unknown", verified_signature: tuple | None = None,
        notes: Any = _UNSET_FILE_VERSION_VALUE,
        confidence: Any = _UNSET_FILE_VERSION_VALUE,
        provenance: Any = _UNSET_FILE_VERSION_VALUE,
    ) -> None:
        """Confirm version classification and documentation without changing source files."""
        if classification not in ("original", "replacement", "unknown"):
            raise ValueError("Invalid file-version role.")
        if dump_organization not in ("unknown", "organized", "unorganized"):
            raise ValueError("Invalid dump organization.")
        if replacement_location not in (
            "unknown", "active", "inactive", "backup", "work in progress",
        ):
            raise ValueError("Invalid replacement location.")
        if (classification != "original" and dump_organization != "unknown") or (
            classification != "replacement" and replacement_location != "unknown"
        ):
            raise ValueError("Workflow state must match the selected role.")
        required = (
            "id", "texture_id", "local_path", "file_sha256", "source_kind", "classification",
            "classification_status", "dump_organization", "replacement_location",
            "workflow_status", "classification_revision", "available", "notes",
            "confidence", "provenance_json",
        )
        if not isinstance(expected, dict) or any(key not in expected for key in required):
            raise ValueError("A complete version snapshot is required; refresh review.")
        if expected["available"] and verified_signature is None:
            verified_signature = self.verify_file_version_for_classification(expected)
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM texture_file_versions WHERE id=? AND texture_id=?",
                (version_id, texture_id),
            ).fetchone()
            if row is None or any(
                row[key] != expected[key] for key in required if key != "available"
            ):
                raise ValueError("The local file version changed; refresh review.")
            if bool(expected.get("available")) != bool(
                row["available"] and self._file_available(row["local_path"])
            ):
                raise ValueError("The local file availability changed; refresh review.")
            if expected.get("available"):
                try:
                    stat = Path(row["local_path"]).stat()
                except OSError as error:
                    raise ValueError("The local file is unavailable; refresh review.") from error
                if (
                    (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)
                    != verified_signature
                ):
                    raise ValueError("The local file changed; rescan before review.")
            if notes is _UNSET_FILE_VERSION_VALUE:
                notes = expected["notes"]
            elif not isinstance(notes, str) or len(notes) > 5000:
                raise ValueError("Version notes must be text of at most 5000 characters.")
            if confidence is _UNSET_FILE_VERSION_VALUE:
                confidence = expected["confidence"]
            elif confidence is not None and (
                type(confidence) not in (int, float)
                or not math.isfinite(confidence) or not 0 <= confidence <= 1
            ):
                raise ValueError("Version confidence must be between 0 and 1.")
            if provenance is _UNSET_FILE_VERSION_VALUE:
                provenance = json.loads(expected["provenance_json"] or "{}")
            provenance = _clean_file_version_provenance(provenance)
            connection.execute(
                """UPDATE texture_file_versions SET classification=?,dump_organization=?,
                       replacement_location=?,classification_status='confirmed',
                       workflow_status='confirmed',notes=?,confidence=?,provenance_json=?,
                       classification_revision=classification_revision+1
                   WHERE id=? AND texture_id=?""",
                (
                    classification, dump_organization, replacement_location, notes,
                    confidence, _json(provenance), version_id, texture_id,
                ),
            )

    def set_file_version_classifications(
        self, texture_id: str, classifications: Iterable[dict[str, Any]], *,
        cancel_event: Any | None = None,
    ) -> int:
        """Confirm version states atomically, applying large sequences in batches."""
        if isinstance(classifications, Sequence):
            entries = classifications
        else:
            entries = []
            for item in classifications:
                if len(entries) == 500:
                    raise ValueError(
                        "One-shot local-version iterables are limited to 500 records."
                    )
                entries.append(item)
        if not entries:
            raise ValueError("Select one or more local versions.")
        if any(not isinstance(item, dict) for item in entries):
            raise ValueError("Each local-version review must be a record.")
        version_ids = [str(item.get("version_id") or "") for item in entries]
        if any(not version_id for version_id in version_ids) or (
            len(set(version_ids)) != len(version_ids)
        ):
            raise ValueError("Each selected local version must be unique.")
        for item in entries:
            if cancel_event is not None and cancel_event.is_set():
                raise ValueError("Local-version review was cancelled.")
            expected = item.get("expected")
            if not isinstance(expected, dict):
                raise ValueError("A complete version snapshot is required; refresh review.")
            signature = item.get("verified_signature")
            if expected.get("available") and signature is None:
                signature = self.verify_file_version_for_classification(expected)
            item["verified_signature"] = signature

        with self.transaction():
            for start in range(0, len(entries), 500):
                batch = entries[start:start + 500]
                for item in batch:
                    if cancel_event is not None and cancel_event.is_set():
                        raise ValueError("Local-version review was cancelled.")
                    self.set_file_version_classification(
                        texture_id, str(item["version_id"]),
                        expected=item["expected"],
                        verified_signature=item.get("verified_signature"),
                        **{
                            key: item[key]
                            for key in (
                                "classification", "dump_organization",
                                "replacement_location", "notes", "confidence",
                                "provenance",
                            )
                            if key in item
                        },
                    )
        return len(entries)

    def apply_folder_workflow_rules(
        self, root: str | Path, rules: Iterable[dict[str, Any]], *,
        cancel_event: Any | None = None, progress_callback: Any = None,
    ) -> dict[str, int]:
        """Apply reusable folder-state rules as suggestions to linked local versions.

        Match the selected root's name and descendant folders, preferring the
        deepest match. Indexed keyset pages bound memory while a single
        transaction provides atomic cancellation and undo capture. This does
        not scan or hash source files, change texture identity, or replace
        confirmed classifications.
        """
        try:
            root_value = os.fspath(root)
        except TypeError as error:
            raise ValueError("Choose a local folder to apply workflow rules.") from error
        if not isinstance(root_value, str) or not root_value.strip() or "\x00" in root_value:
            raise ValueError("Choose a local folder to apply workflow rules.")
        root_value = posixpath.normpath(root_value.replace("\\", "/"))
        windows_root = bool(re.match(r"^[a-zA-Z]:/", root_value))
        if not root_value.startswith("/") and not windows_root:
            raise ValueError("Choose an absolute local folder to apply workflow rules.")
        root_parts = [part for part in root_value.split("/") if part]
        if len(root_parts) < (2 if windows_root else 1):
            raise ValueError("Choose a specific folder, not a filesystem root.")
        prefix = _path_key(root_value).rstrip("/") + "/"

        raw_rules = list(rules)
        if len(raw_rules) > 100:
            raise ValueError("At most 100 folder workflow rules can be applied.")
        allowed_states = {
            "original": {"organized", "unorganized"},
            "replacement": {"active", "inactive", "backup", "work in progress"},
        }
        rules_by_name: dict[str, tuple[str, str]] = {}
        for rule in raw_rules:
            if not isinstance(rule, dict):
                raise ValueError("A folder workflow rule is malformed.")
            name = rule.get("name")
            classification = rule.get("classification")
            state = rule.get("workflow_state")
            if (
                not isinstance(name, str) or not name.strip() or len(name) > 120
                or any(char in name for char in "/\\\x00")
                or not isinstance(classification, str)
                or classification not in allowed_states
                or not isinstance(state, str)
                or state not in allowed_states[classification]
            ):
                raise ValueError("A folder workflow rule is invalid.")
            normalized = normalize_folder_component(name)
            if not normalized or normalized in rules_by_name:
                raise ValueError("Folder workflow rules must have distinct folder names.")
            rules_by_name[normalized] = (classification, state)

        if not rules_by_name:
            return {
                "processed": 0, "matched": 0, "updated": 0,
                "protected": 0, "unchanged": 0,
            }

        counts = {
            "processed": 0, "matched": 0, "updated": 0,
            "protected": 0, "unchanged": 0,
        }

        def check_cancelled() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Folder workflow rule application was cancelled.")

        with self.transaction() as connection:
            total = int(connection.execute(
                """SELECT COUNT(*) FROM texture_file_versions
                   WHERE local_path_key>=? AND local_path_key<?""",
                (prefix, prefix + chr(0x10ffff)),
            ).fetchone()[0])
            last_key = ""
            last_id = ""
            while True:
                check_cancelled()
                batch = connection.execute(
                    """SELECT id,local_path_key,classification,classification_status,
                              workflow_status,dump_organization,replacement_location
                       FROM texture_file_versions
                       WHERE local_path_key>=? AND local_path_key<?
                         AND (local_path_key>? OR (local_path_key=? AND id>?))
                       ORDER BY local_path_key,id LIMIT 500""",
                    (prefix, prefix + chr(0x10ffff), last_key, last_key, last_id),
                ).fetchall()
                if not batch:
                    break
                last_key, last_id = batch[-1]["local_path_key"], batch[-1]["id"]
                updates = []
                for row in batch:
                    counts["processed"] += 1
                    relative_parts = row["local_path_key"][len(prefix):].split("/")
                    folder_names = [normalize_folder_component(root_parts[-1])] + [
                        normalize_folder_component(part)
                        for part in relative_parts[:-1]
                    ]
                    matched_rule = next(
                        (
                            rules_by_name[name]
                            for name in reversed(folder_names)
                            if name in rules_by_name
                        ),
                        None,
                    )
                    if matched_rule is None:
                        continue
                    counts["matched"] += 1
                    if (
                        row["classification_status"] == "confirmed"
                        or row["workflow_status"] == "confirmed"
                    ):
                        counts["protected"] += 1
                        continue
                    classification, state = matched_rule
                    organization = state if classification == "original" else "unknown"
                    location = state if classification == "replacement" else "unknown"
                    if (
                        (
                            row["classification"], row["dump_organization"],
                            row["replacement_location"],
                        ) == (classification, organization, location)
                        and row["classification_status"] == "suggested"
                        and row["workflow_status"] == "suggested"
                    ):
                        counts["unchanged"] += 1
                        continue
                    updates.append((
                        classification, organization, location, row["id"],
                    ))
                check_cancelled()
                if updates:
                    connection.executemany(
                        """UPDATE texture_file_versions
                           SET classification=?,classification_status='suggested',
                               dump_organization=?,replacement_location=?,workflow_status='suggested',
                               classification_revision=classification_revision+1
                           WHERE id=?""",
                        updates,
                    )
                    counts["updated"] += len(updates)
                if callable(progress_callback):
                    progress_callback(counts["processed"], total)
                check_cancelled()
        return counts

    def duplicate_target_page(
        self, *, release_id: str | None = None, query: str = "",
        limit: int = 100, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Find possible duplicate targets within a release without modifying records."""
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError("Duplicate target pages must contain 1–500 rows.")
        conditions = [
            "t.pcsx2_identifier != ''",
            "catalog_target_filename_key(t.pcsx2_filename) != ''",
        ]
        parameters: list[Any] = []
        search_parameters: list[Any] = []
        if release_id:
            conditions.append("t.game_id=?")
            parameters.append(release_id)
        search = query.strip()
        search_condition = ""
        if search:
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            search_condition = (
                """ AND SUM(CASE WHEN
                    g.title LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR g.disc_serial LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR t.pcsx2_identifier LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR t.pcsx2_filename LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR t.description LIKE ? ESCAPE '\\' COLLATE NOCASE
                    THEN 1 ELSE 0 END)>0"""
            )
            search_parameters.extend([f"%{escaped}%"] * 5)
        grouped = """SELECT t.game_id,MIN(g.title) AS game,
                   MIN(g.disc_serial) AS game_serial,MIN(g.executable_crc) AS executable_crc,
                   MIN(g.region) AS region,MIN(g.revision) AS revision,
                   MIN(t.id) AS representative_id,
                   MIN(t.pcsx2_identifier) AS pcsx2_identifier,
                   catalog_target_filename_key(t.pcsx2_filename) AS filename_key,
                   COUNT(*) AS record_count,
                   SUM(CASE WHEN t.pcsx2_identifier_explicit=0 THEN 1 ELSE 0 END)
                       AS inferred_identifier_count,
                   COUNT(DISTINCT NULLIF(TRIM(t.description),'')) AS description_count
            FROM textures t JOIN games g ON g.id=t.game_id
            WHERE """ + " AND ".join(conditions) + """
            GROUP BY t.game_id,t.pcsx2_identifier COLLATE NOCASE,
                     catalog_target_filename_key(t.pcsx2_filename)
            HAVING COUNT(*) > 1""" + search_condition
        count = int(self.connection.execute(
            "SELECT COUNT(*) FROM (" + grouped + ")", [*parameters, *search_parameters],
        ).fetchone()[0])
        rows = self.connection.execute(
            "SELECT * FROM (" + grouped + """)
            ORDER BY game COLLATE NOCASE,game_serial COLLATE NOCASE,game_id,
                     pcsx2_identifier COLLATE NOCASE,filename_key,representative_id
            LIMIT ? OFFSET ?""",
            [*parameters, *search_parameters, limit, offset],
        )
        return [dict(row) for row in rows], count

    def duplicate_target_members(
        self, representative_id: str, *, limit: int = 100, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return a page of records belonging to a candidate target group."""
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError("Duplicate target pages must contain 1–500 rows.")
        representative = self.connection.execute(
            """SELECT game_id,pcsx2_identifier,
                      catalog_target_filename_key(pcsx2_filename) AS filename_key
               FROM textures WHERE id=?""",
            (representative_id,),
        ).fetchone()
        if representative is None or not representative["pcsx2_identifier"] \
                or not representative["filename_key"]:
            raise ValueError("The candidate target no longer exists.")
        where = """ FROM textures t
                    WHERE t.game_id=? AND t.pcsx2_identifier=? COLLATE NOCASE
                      AND catalog_target_filename_key(t.pcsx2_filename)=?"""
        parameters = (
            representative["game_id"], representative["pcsx2_identifier"],
            representative["filename_key"],
        )
        count = int(self.connection.execute(
            "SELECT COUNT(*)" + where, parameters,
        ).fetchone()[0])
        rows = self.connection.execute(
            """SELECT t.id,t.pcsx2_filename,t.pcsx2_identifier_explicit,
                      t.description,t.local_path,t.source_kind,
                      (SELECT COUNT(*) FROM texture_file_versions v
                       WHERE v.texture_id=t.id) AS version_count,
                      (SELECT COUNT(*) FROM texture_entity_associations a
                       WHERE a.texture_id=t.id) AS association_count""" + where +
            " ORDER BY t.id LIMIT ? OFFSET ?", (*parameters, limit, offset),
        )
        return [dict(row) for row in rows], count

    def duplicate_target_merge_conflicts(
        self, keeper_id: str, source_ids: Iterable[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Return explicit record-level metadata choices required for consolidation."""
        records = self._duplicate_target_merge_records(keeper_id, source_ids)
        scalar_fields = (
            "description", "source_kind", "folder", "alpha_behavior", "alpha_notes",
        )
        conflicts: dict[str, list[dict[str, Any]]] = {}

        def differing(values: list[tuple[str, Any]]) -> list[dict[str, Any]]:
            distinct: dict[str, tuple[str, Any]] = {}
            for texture_id, value in values:
                if value is None or value == "" or value == [] or value == {}:
                    continue
                distinct.setdefault(_json(value), (texture_id, value))
            if len(distinct) <= 1:
                return []
            return [
                {"texture_id": texture_id, "value": value}
                for texture_id, value in distinct.values()
            ]

        for field in scalar_fields:
            conflicts[field] = differing([
                (record["id"], record[field]) for record in records
            ])
        metadata_keys = set().union(*(record["metadata"] for record in records))
        for key in sorted(metadata_keys):
            conflicts[f"metadata:{key}"] = differing([
                (record["id"], record["metadata"].get(key)) for record in records
            ])
        ids = [record["id"] for record in records]
        association_groups: dict[
            tuple[str, str, str], list[tuple[str, dict[str, Any]]]
        ] = {}
        for texture_id in ids:
            for row in self.connection.execute(
                """SELECT entity_id,role_id,usage_context,metadata_json
                   FROM texture_entity_associations WHERE texture_id=?""",
                (texture_id,),
            ):
                key = (row["entity_id"], row["role_id"], row["usage_context"])
                association_groups.setdefault(key, []).append((
                    texture_id, json.loads(row["metadata_json"]),
                ))
        for (entity_id, role_id, usage_context), group in association_groups.items():
            metadata_keys = set().union(*(item for _, item in group))
            for key in sorted(metadata_keys):
                field = "association_metadata:" + _json(
                    [entity_id, role_id, usage_context, key]
                )
                conflicts[field] = differing([
                    (texture_id, metadata.get(key)) for texture_id, metadata in group
                ])
        return {field: choices for field, choices in conflicts.items() if choices}

    def _duplicate_target_merge_records(
        self, keeper_id: str, source_ids: Iterable[str],
    ) -> list[dict[str, Any]]:
        if isinstance(source_ids, (str, bytes)):
            raise ValueError("Source texture IDs must be supplied as a collection.")
        ids = [keeper_id, *list(source_ids)]
        if not isinstance(keeper_id, str) or not keeper_id or any(
            not isinstance(value, str) or not value for value in ids
        ):
            raise ValueError("Select a surviving texture and at least one source record.")
        if len(ids) > 5000 or len(set(ids)) != len(ids):
            raise ValueError("Texture records must be unique; select at most 4,999 sources.")
        rows = []
        for texture_id in ids:
            row = self.connection.execute(
                """SELECT t.*,g.disc_serial,g.executable_crc,g.region,g.revision
                   FROM textures t JOIN games g ON g.id=t.game_id WHERE t.id=?""",
                (texture_id,),
            ).fetchone()
            if row is None:
                raise ValueError("A selected texture no longer exists; refresh review.")
            rows.append(self._row_to_record(row))
        identity = rows[0]
        target_key = (
            identity["game_id"], identity["pcsx2_identifier"].casefold(),
            _pcsx2_filename_key(identity["file_name"]),
        )
        if not target_key[1] or not target_key[2]:
            raise ValueError("A complete replacement target identity is required.")
        if any((
            row["game_id"], row["pcsx2_identifier"].casefold(),
            _pcsx2_filename_key(row["file_name"]),
        ) != target_key for row in rows[1:]):
            raise ValueError(
                "Records must have the same release, replacement identifier, and target filename."
            )
        return rows

    @staticmethod
    def _merge_review_status(left: str, right: str) -> str:
        order = {"unverified": 0, "suggested": 1, "confirmed": 2}
        if left not in order or right not in order:
            raise ValueError("A file version has an unsupported review status.")
        return left if order[left] >= order[right] else right

    def consolidate_duplicate_target_records(
        self, keeper_id: str, source_ids: Iterable[str], *,
        conflict_choices: dict[str, str] | None = None,
    ) -> dict[str, int | str]:
        """Consolidate exact same-release replacement records without hash matching.

        `conflict_choices` maps a field name (or `metadata:<key>`) to the texture
        ID whose non-empty value should survive. Callers should wrap this in a
        catalog undo capture so every reparent/delete can be undone atomically.
        """
        if isinstance(source_ids, (str, bytes)):
            raise ValueError("Source texture IDs must be supplied as a collection.")
        ids = [keeper_id, *list(source_ids)]
        choices = conflict_choices or {}
        if not isinstance(choices, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in choices.items()
        ):
            raise ValueError("Metadata conflict choices must map fields to texture IDs.")
        moved_versions = 0
        copied_revisions = 0
        with self.transaction() as connection:
            records = self._duplicate_target_merge_records(keeper_id, ids[1:])
            conflicts = self.duplicate_target_merge_conflicts(keeper_id, ids[1:])
            unresolved = set(conflicts) - set(choices)
            if unresolved:
                raise ValueError(
                    "Choose which record's value to keep for: "
                    + ", ".join(sorted(unresolved))
                )
            for field, candidates in conflicts.items():
                selected = choices[field]
                if selected not in {item["texture_id"] for item in candidates}:
                    raise ValueError(f"Invalid record choice for metadata conflict: {field}")
            if set(choices) - set(conflicts):
                raise ValueError("A conflict choice no longer matches the selected records.")

            by_id = {record["id"]: record for record in records}
            keeper = by_id[keeper_id]
            source_records = [by_id[item] for item in ids[1:]]
            merged_metadata = dict(keeper["metadata"])
            for key in sorted(set().union(*(record["metadata"] for record in records))):
                conflict_key = f"metadata:{key}"
                candidates = [
                    record for record in records
                    if key in record["metadata"] and record["metadata"][key] not in (
                        None, "", [], {},
                    )
                ]
                if conflict_key in choices:
                    chosen_record = by_id[choices[conflict_key]]
                    merged_metadata[key] = chosen_record["metadata"][key]
                elif key not in merged_metadata and candidates:
                    merged_metadata[key] = candidates[0]["metadata"][key]

            updates: dict[str, Any] = {
                "metadata_json": _json(merged_metadata),
                "tags_json": _json(list(dict.fromkeys(
                    tag for record in records for tag in record["tags"]
                ))),
                "pcsx2_identifier_explicit": int(any(
                    record["pcsx2_identifier_explicit"] for record in records
                )),
            }
            for field in ("description", "source_kind", "folder",
                          "alpha_behavior", "alpha_notes"):
                candidates = [record for record in records if record[field]]
                if field in choices:
                    chosen = by_id[choices[field]][field]
                else:
                    chosen = candidates[0][field] if candidates else ""
                updates[field] = chosen

            # Keep the survivor's preferred local file when possible. If it has
            # none, point its summary fields at one of the preserved local versions.
            primary = keeper if keeper["path"] else next(
                (record for record in source_records if record["path"]), keeper,
            )
            primary_fields = (
                "path", "file_sha256", "decoded_pixel_hash", "rgb_hash", "alpha_hash",
                "perceptual_hash", "width", "height", "image_format", "alpha",
                "transparency", "palette", "mipmap_count", "file_size",
            )
            for field in primary_fields:
                if field != "path" or primary[field]:
                    updates["local_path" if field == "path" else (
                        f"{field}_json" if field in ("transparency", "palette")
                        else field
                    )] = (
                        _json(primary[field]) if field in ("transparency", "palette")
                        and primary[field] is not None else primary[field]
                    )
            if primary["path"]:
                updates["local_path_key"] = _path_key(primary["path"])

            # Preserve merge lineage without retaining any private local paths.
            history = merged_metadata.get("duplicate_target_consolidations", [])
            if not isinstance(history, list):
                raise ValueError(
                    "The duplicate_target_consolidations metadata key must be a list."
                )

            for source in source_records:
                source_revisions = list(connection.execute(
                    """SELECT contributor_id,revision,created_at,payload_json,moderation_status
                       FROM record_revisions WHERE texture_id=? ORDER BY revision,id""",
                    (source["id"],),
                ))
                next_revision = int(connection.execute(
                    "SELECT COALESCE(MAX(revision),0) FROM record_revisions WHERE texture_id=?",
                    (keeper_id,),
                ).fetchone()[0])
                moved_revision_map = []
                for revision in source_revisions:
                    next_revision += 1
                    connection.execute(
                        """INSERT INTO record_revisions(
                               texture_id,contributor_id,revision,created_at,payload_json,
                               moderation_status
                           ) VALUES(?,?,?,?,?,?)""",
                        (
                            keeper_id, revision["contributor_id"], next_revision,
                            revision["created_at"], revision["payload_json"],
                            revision["moderation_status"],
                        ),
                    )
                    moved_revision_map.append({
                        "revision": revision["revision"], "kept_as": next_revision,
                    })
                    copied_revisions += 1
                history.append({
                    "source_texture_id": source["id"],
                    "record_revisions": moved_revision_map,
                })

            updates["metadata_json"] = _json({
                **json.loads(updates["metadata_json"]),
                "duplicate_target_consolidations": history,
            })
            assignments = ",".join(f'"{key}"=?' for key in updates)
            connection.execute(
                f"UPDATE textures SET {assignments} WHERE id=?",
                [*updates.values(), keeper_id],
            )

            # Move versions first, retaining version IDs for fingerprints and
            # atlas references. Equivalent version rows can share a single
            # version only when every stored classification/evidence field agrees.
            version_columns = [
                row["name"] for row in connection.execute(
                    "PRAGMA table_info(texture_file_versions)"
                ) if row["name"] not in ("id", "texture_id")
            ]
            version_map: dict[str, str] = {}
            for source in source_records:
                versions = list(connection.execute(
                    "SELECT * FROM texture_file_versions WHERE texture_id=? ORDER BY id",
                    (source["id"],),
                ))
                for version in versions:
                    duplicate = connection.execute(
                        """SELECT * FROM texture_file_versions WHERE texture_id=?
                           AND local_path_key=? AND file_sha256=?""",
                        (keeper_id, version["local_path_key"], version["file_sha256"]),
                    ).fetchone()
                    if duplicate is None:
                        connection.execute(
                            "UPDATE texture_file_versions SET texture_id=? WHERE id=?",
                            (keeper_id, version["id"]),
                        )
                        version_map[version["id"]] = version["id"]
                        moved_versions += 1
                        continue
                    differs = [
                        name for name in version_columns
                        if version[name] != duplicate[name]
                        and name not in (
                            "available", "classification_status", "workflow_status",
                            "classification_revision",
                        )
                    ]
                    if differs:
                        raise ValueError(
                            "Equivalent local-version keys have conflicting evidence or "
                            "classification; review those versions before consolidation."
                        )
                    keep_version_id = duplicate["id"]
                    version_map[version["id"]] = keep_version_id
                    connection.execute(
                        """UPDATE texture_file_versions SET
                               available=?,classification_status=?,workflow_status=?,
                               classification_revision=MAX(classification_revision,?)
                           WHERE id=?""",
                        (
                            int(bool(version["available"] or duplicate["available"])),
                            self._merge_review_status(
                                duplicate["classification_status"],
                                version["classification_status"],
                            ),
                            self._merge_review_status(
                                duplicate["workflow_status"], version["workflow_status"],
                            ),
                            version["classification_revision"], keep_version_id,
                        ),
                    )
                    connection.execute(
                        "UPDATE image_fingerprints SET file_version_id=? WHERE file_version_id=?",
                        (keep_version_id, version["id"]),
                    )
                    connection.execute(
                        "UPDATE atlas_regions SET file_version_id=? WHERE file_version_id=?",
                        (keep_version_id, version["id"]),
                    )
                    rejections = list(connection.execute(
                        "SELECT * FROM semantic_folder_rejections WHERE version_id=?",
                        (version["id"],),
                    ))
                    for rejection in rejections:
                        connection.execute(
                            """INSERT OR IGNORE INTO semantic_folder_rejections(
                                   texture_id,version_id,category_id,folder_component,path_key
                               ) VALUES(?,?,?,?,?)""",
                            (
                                keeper_id, keep_version_id, rejection["category_id"],
                                rejection["folder_component"], rejection["path_key"],
                            ),
                        )
                    connection.execute(
                        "DELETE FROM texture_file_versions WHERE id=?", (version["id"],)
                    )

            # Reparent version-scoped and direct-texture records, preserving IDs
            # wherever possible so external documentation references remain valid.
            for table, columns in (
                ("texture_hashes", ("kind", "value")),
                ("search_terms", ("term",)),
                ("visual_asset_textures", ("visual_asset_id",)),
            ):
                for source in source_records:
                    rows = list(connection.execute(
                        f"SELECT * FROM {table} WHERE texture_id=?", (source["id"],)
                    ))
                    for row in rows:
                        values = [row[column] for column in columns]
                        names = ",".join(("texture_id", *columns))
                        placeholders = ",".join("?" for _ in range(len(columns) + 1))
                        connection.execute(
                            f"INSERT OR IGNORE INTO {table}({names}) VALUES({placeholders})",
                            (keeper_id, *values),
                        )
                    connection.execute(
                        f"DELETE FROM {table} WHERE texture_id=?", (source["id"],)
                    )

            for source in source_records:
                connection.execute(
                    "UPDATE image_fingerprints SET texture_id=? WHERE texture_id=?",
                    (keeper_id, source["id"]),
                )
                connection.execute(
                    "UPDATE atlas_regions SET texture_id=? WHERE texture_id=?",
                    (keeper_id, source["id"]),
                )
                connection.execute(
                    "UPDATE atlas_region_search_terms SET texture_id=? WHERE texture_id=?",
                    (keeper_id, source["id"]),
                )

                for row in list(connection.execute(
                    "SELECT * FROM texture_categories WHERE texture_id=?", (source["id"],)
                )):
                    existing = connection.execute(
                        """SELECT confirmation_status,contributor_id FROM texture_categories
                           WHERE texture_id=? AND category_id=?""",
                        (keeper_id, row["category_id"]),
                    ).fetchone()
                    if existing is None:
                        connection.execute(
                            "UPDATE texture_categories SET texture_id=? WHERE texture_id=? "
                            "AND category_id=?", (keeper_id, source["id"], row["category_id"]),
                        )
                    else:
                        status = self._merge_review_status(
                            existing["confirmation_status"], row["confirmation_status"],
                        )
                        connection.execute(
                            """UPDATE texture_categories SET confirmation_status=?,
                                   contributor_id=COALESCE(contributor_id,?)
                               WHERE texture_id=? AND category_id=?""",
                            (status, row["contributor_id"], keeper_id, row["category_id"]),
                        )
                        connection.execute(
                            "DELETE FROM texture_categories WHERE texture_id=? AND category_id=?",
                            (source["id"], row["category_id"]),
                        )

                for row in list(connection.execute(
                    "SELECT * FROM texture_entity_associations WHERE texture_id=?",
                    (source["id"],),
                )):
                    existing = connection.execute(
                        """SELECT * FROM texture_entity_associations
                           WHERE texture_id=? AND entity_id=? AND role_id=? AND usage_context=?""",
                        (keeper_id, row["entity_id"], row["role_id"], row["usage_context"]),
                    ).fetchone()
                    if existing is None:
                        connection.execute(
                            "UPDATE texture_entity_associations SET texture_id=? WHERE id=?",
                            (keeper_id, row["id"]),
                        )
                    else:
                        merged = json.loads(existing["metadata_json"])
                        incoming = json.loads(row["metadata_json"])
                        for key, value in incoming.items():
                            conflict_key = "association_metadata:" + _json([
                                row["entity_id"], row["role_id"], row["usage_context"], key,
                            ])
                            if conflict_key in choices:
                                selected_texture = choices[conflict_key]
                                merged[key] = (
                                    value if selected_texture == source["id"]
                                    else merged[key]
                                )
                            elif key not in merged or merged[key] in (None, "", [], {}):
                                merged[key] = value
                        connection.execute(
                            """UPDATE texture_entity_associations SET
                                   confirmation_status=?,metadata_json=?,
                                   contributor_id=COALESCE(contributor_id,?)
                               WHERE id=?""",
                            (
                                self._merge_review_status(
                                    existing["confirmation_status"],
                                    row["confirmation_status"],
                                ),
                                _json(merged), row["contributor_id"], existing["id"],
                            ),
                        )
                        connection.execute(
                            "DELETE FROM texture_entity_associations WHERE id=?", (row["id"],)
                        )

                # Preserve rejected semantic-folder evidence unless an exact
                # duplicate decision already exists at the survivor.
                for row in list(connection.execute(
                    "SELECT * FROM semantic_folder_rejections WHERE texture_id=?",
                    (source["id"],),
                )):
                    version_id = version_map.get(row["version_id"], row["version_id"])
                    connection.execute(
                        """INSERT OR IGNORE INTO semantic_folder_rejections(
                               texture_id,version_id,category_id,folder_component,path_key
                           ) VALUES(?,?,?,?,?)""",
                        (
                            keeper_id, version_id, row["category_id"],
                            row["folder_component"], row["path_key"],
                        ),
                    )
                    connection.execute(
                        """DELETE FROM semantic_folder_rejections WHERE texture_id=?
                           AND version_id=? AND category_id=? AND folder_component=? AND path_key=?""",
                        (
                            source["id"], row["version_id"], row["category_id"],
                            row["folder_component"], row["path_key"],
                        ),
                    )

            # Merge directed relationships without creating self-links when two
            # duplicate records already referred to each other.
            for source in source_records:
                relationships = list(connection.execute(
                    """SELECT source_texture_id,target_texture_id,relation_type
                       FROM texture_relationships WHERE source_texture_id=?
                          OR target_texture_id=?""",
                    (source["id"], source["id"]),
                ))
                for relation in relationships:
                    old_source, old_target = relation["source_texture_id"], relation["target_texture_id"]
                    new_source = keeper_id if old_source in ids[1:] else old_source
                    new_target = keeper_id if old_target in ids[1:] else old_target
                    if new_source != new_target:
                        connection.execute(
                            """INSERT OR IGNORE INTO texture_relationships(
                                   source_texture_id,target_texture_id,relation_type
                               ) VALUES(?,?,?)""",
                            (new_source, new_target, relation["relation_type"]),
                        )
                connection.execute(
                    """DELETE FROM texture_relationships WHERE source_texture_id=?
                       OR target_texture_id=?""",
                    (source["id"], source["id"]),
                )

            for source in source_records:
                connection.execute("DELETE FROM textures WHERE id=?", (source["id"],))
            connection.execute(
                """DELETE FROM visual_assets WHERE id NOT IN
                   (SELECT visual_asset_id FROM visual_asset_textures)"""
            )
        return {
            "keeper_id": keeper_id,
            "merged_records": len(ids) - 1,
            "moved_versions": moved_versions,
            "preserved_revisions": copied_revisions,
        }

    @staticmethod
    def _coverage_cte() -> str:
        status_sql = documentation_status_sql("t")
        return f"""WITH target_coverage AS (
            SELECT MIN(t.id) AS texture_id,t.game_id,g.title AS game,
                   g.disc_serial AS game_serial,g.executable_crc,g.region,g.revision,
                   MIN(t.pcsx2_identifier) AS pcsx2_identifier,
                   MIN(t.pcsx2_filename) AS pcsx2_filename,
                   COUNT(DISTINCT CASE WHEN v.classification='original'
                                       THEN v.id END) AS original_version_count,
                   COUNT(DISTINCT CASE WHEN v.classification='replacement'
                                       THEN v.id END) AS replacement_version_count,
                   COUNT(DISTINCT CASE
                       WHEN v.classification='original' AND v.available=1
                         AND catalog_file_available(v.local_path)=1 THEN v.id END)
                       AS available_original_version_count,
                   COUNT(DISTINCT CASE
                       WHEN v.classification='replacement' AND v.available=1
                         AND catalog_file_available(v.local_path)=1 THEN v.id END)
                       AS available_replacement_version_count,
                   COUNT(DISTINCT CASE
                       WHEN v.id IS NOT NULL AND (v.available=0
                         OR catalog_file_available(v.local_path)=0) THEN v.id END)
                       AS missing_version_count,
                   MAX(CASE WHEN ({status_sql})='Confirmed' THEN 1 ELSE 0 END)
                       AS has_confirmed_documentation,
                   MAX(CASE WHEN ({status_sql})='Suggested' THEN 1 ELSE 0 END)
                       AS has_suggested_documentation,
                   MAX(CASE WHEN ({status_sql})='Partially documented' THEN 1 ELSE 0 END)
                       AS has_partial_documentation
            FROM textures t JOIN games g ON g.id=t.game_id
            LEFT JOIN texture_file_versions v ON v.texture_id=t.id
            GROUP BY t.game_id,t.pcsx2_identifier COLLATE NOCASE,
                     t.pcsx2_filename COLLATE NOCASE
        ), classified_coverage AS (
            SELECT target_coverage.*,
                   CASE
                     WHEN has_confirmed_documentation=1 THEN 'Confirmed'
                     WHEN has_suggested_documentation=1 THEN 'Suggested'
                     WHEN has_partial_documentation=1 THEN 'Partially documented'
                     ELSE 'Undocumented'
                   END AS documentation_status,
                   CASE
                     WHEN has_confirmed_documentation=1
                       OR (has_suggested_documentation=0
                           AND has_partial_documentation=1) THEN 1
                     ELSE 0
                   END AS documented
            FROM target_coverage
        )"""

    def _coverage_where(
        self,
        *,
        query: str = "",
        game_identity: tuple[str, str] | None = None,
        release_id: str | None = None,
        entity_id: str | None = None,
        category_id: str | None = None,
        role: str | None = None,
        usage_context: str | None = None,
        virtual_folder: str | None = None,
        tag: str | None = None,
        missing_replacement: bool = False,
        documentation_status: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if game_identity is not None:
            kind, value = game_identity
            if kind == "serial":
                clauses.append("c.game_serial=?")
            elif kind == "name":
                clauses.append("c.game_serial='' AND c.game=?")
            else:
                raise ValueError("Invalid game identity.")
            parameters.append(value)
        if release_id:
            clauses.append("c.game_id=?")
            parameters.append(release_id)
        if missing_replacement:
            clauses.append("c.available_replacement_version_count=0")
        if documentation_status:
            if documentation_status not in DOCUMENTATION_STATUSES:
                raise ValueError("Invalid documentation status.")
            clauses.append("c.documentation_status=?")
            parameters.append(documentation_status)

        def target_exists(condition: str, values: Iterable[Any]) -> None:
            clauses.append(
                """EXISTS(SELECT 1 FROM textures ct WHERE ct.game_id=c.game_id
                   AND ct.pcsx2_identifier=c.pcsx2_identifier COLLATE NOCASE
                   AND ct.pcsx2_filename=c.pcsx2_filename COLLATE NOCASE
                   AND """ + condition + ")"
            )
            parameters.extend(values)

        if entity_id:
            target_exists(
                """EXISTS(
                     WITH RECURSIVE entity_tree(id) AS (
                       SELECT ? UNION
                       SELECT r.source_entity_id FROM entity_relationships r
                       JOIN entity_tree p ON r.target_entity_id=p.id
                       JOIN entity_relation_types rt ON rt.name=r.relation_type
                       WHERE rt.hierarchical=1
                     )
                     SELECT 1 FROM texture_entity_associations ea
                     JOIN entity_tree et ON et.id=ea.entity_id
                     WHERE ea.texture_id=ct.id
                   )""",
                (entity_id,),
            )
        if category_id:
            target_exists(
                """EXISTS(
                     WITH RECURSIVE category_tree(id) AS (
                       SELECT ? UNION ALL
                       SELECT child.id FROM categories child
                       JOIN category_tree parent ON child.parent_id=parent.id
                     )
                     SELECT 1 FROM texture_categories tc
                     JOIN category_tree tree ON tree.id=tc.category_id
                     WHERE tc.texture_id=ct.id
                   )""",
                (category_id,),
            )
        if role:
            target_exists(
                """EXISTS(SELECT 1 FROM texture_entity_associations ea
                   JOIN texture_roles r ON r.id=ea.role_id
                   WHERE ea.texture_id=ct.id AND r.name=? COLLATE NOCASE)""",
                (role,),
            )
        if usage_context:
            target_exists(
                """EXISTS(SELECT 1 FROM texture_entity_associations ea
                   WHERE ea.texture_id=ct.id AND ea.usage_context=? COLLATE NOCASE)""",
                (usage_context,),
            )
        if virtual_folder:
            target_exists("ct.folder=? COLLATE NOCASE", (virtual_folder,))
        if tag:
            target_exists(
                """EXISTS(SELECT 1 FROM json_each(ct.tags_json) j
                   WHERE j.type='text' AND j.value=? COLLATE NOCASE)""",
                (tag,),
            )
        search_join, search_params = self._search_sql(query)
        if search_join:
            clauses.append(
                """EXISTS(SELECT 1 FROM textures t JOIN games g ON g.id=t.game_id """
                + search_join + """ WHERE t.game_id=c.game_id
                     AND t.pcsx2_identifier=c.pcsx2_identifier COLLATE NOCASE
                     AND t.pcsx2_filename=c.pcsx2_filename COLLATE NOCASE)"""
            )
            parameters.extend(search_params)
        where = " WHERE " + " AND ".join(f"({item})" for item in clauses) if clauses else ""
        return where, parameters

    def coverage_summary(self, **filters: Any) -> dict[str, int]:
        """Return distinct replacement-target coverage counts from SQLite."""
        where, parameters = self._coverage_where(**filters)
        row = self.connection.execute(
            self._coverage_cte() + """ SELECT
                COUNT(*) AS target_count,
                COALESCE(SUM(CASE WHEN documentation_status IN
                    ('Confirmed','Partially documented') THEN 1 ELSE 0 END),0)
                    AS documented_targets,
                COALESCE(SUM(CASE WHEN documentation_status='Undocumented'
                                  THEN 1 ELSE 0 END),0)
                    AS undocumented_targets,
                COALESCE(SUM(CASE WHEN documentation_status='Confirmed'
                                  THEN 1 ELSE 0 END),0) AS confirmed_targets,
                COALESCE(SUM(CASE WHEN documentation_status='Suggested'
                                  THEN 1 ELSE 0 END),0) AS suggested_targets,
                COALESCE(SUM(CASE WHEN documentation_status='Partially documented'
                                  THEN 1 ELSE 0 END),0) AS partially_documented_targets,
                COALESCE(SUM(CASE WHEN original_version_count>0 THEN 1 ELSE 0 END),0)
                    AS known_original_targets,
                COALESCE(SUM(CASE WHEN available_original_version_count>0 THEN 1 ELSE 0 END),0)
                    AS available_original_targets,
                COALESCE(SUM(CASE WHEN available_replacement_version_count>0 THEN 1 ELSE 0 END),0)
                    AS targets_with_replacements,
                COALESCE(SUM(CASE WHEN available_replacement_version_count=0 THEN 1 ELSE 0 END),0)
                    AS targets_without_replacements,
                COALESCE(SUM(CASE WHEN available_replacement_version_count>0
                                  AND original_version_count=0 THEN 1 ELSE 0 END),0)
                    AS replacements_without_original_target,
                COALESCE(SUM(CASE WHEN missing_version_count>0 THEN 1 ELSE 0 END),0)
                    AS targets_with_missing_versions,
                COALESCE(SUM(CASE WHEN available_replacement_version_count>1
                                  THEN 1 ELSE 0 END),0)
                    AS targets_with_multiple_replacements
                FROM classified_coverage c""" + where,
            parameters,
        ).fetchone()
        return {key: int(row[key]) for key in row.keys()}

    def coverage_page(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        **filters: Any,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return one deterministic page of distinct target identities and local coverage."""
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError("Coverage pages must contain 1–500 rows.")
        where, parameters = self._coverage_where(**filters)
        count = int(self.connection.execute(
            self._coverage_cte() + " SELECT COUNT(*) FROM classified_coverage c" + where,
            parameters,
        ).fetchone()[0])
        rows = self.connection.execute(
            self._coverage_cte() + """ SELECT c.*,
                (SELECT group_concat(usage_label,'; ') FROM (
                    SELECT DISTINCT e.name || ' · ' || r.name ||
                           CASE WHEN ea.usage_context='' THEN ''
                                ELSE ' · ' || ea.usage_context END AS usage_label
                    FROM textures ut
                    JOIN texture_entity_associations ea ON ea.texture_id=ut.id
                    JOIN entities e ON e.id=ea.entity_id
                    JOIN texture_roles r ON r.id=ea.role_id
                    WHERE ut.game_id=c.game_id
                      AND ut.pcsx2_identifier=c.pcsx2_identifier COLLATE NOCASE
                      AND ut.pcsx2_filename=c.pcsx2_filename COLLATE NOCASE
                    ORDER BY usage_label COLLATE NOCASE LIMIT 100
                )) AS usage_associations
                FROM classified_coverage c""" + where +
            """ ORDER BY c.game COLLATE NOCASE,c.game_serial COLLATE NOCASE,
                        c.pcsx2_identifier COLLATE NOCASE,c.pcsx2_filename COLLATE NOCASE,
                        c.texture_id LIMIT ? OFFSET ?""",
            [*parameters, limit, offset],
        )
        return [dict(row) for row in rows], count

    def organization_page(
        self,
        *,
        query: str = "",
        game_identity: tuple[str, str] | None = None,
        release_id: str | None = None,
        folder: str = "All folders",
        virtual_collection: tuple[str, str] | None = None,
        texture_ids: Iterable[str] | None = None,
        source_directory: str | Path | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return one bounded page of catalog records and their organization metadata."""
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError("Organization pages must contain 1–500 rows.")
        records: list[dict[str, Any]] = []
        selected_versions: dict[str, dict[str, Any]] = {}
        if source_directory is not None:
            prefix = _path_key(str(Path(source_directory).expanduser().absolute())).rstrip("/")
            pattern = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = pattern + "/%"
            search_join, search_params = self._search_sql(query)
            version_scope = (
                """FROM texture_file_versions v
                   JOIN textures t ON t.id=v.texture_id
                   JOIN games g ON g.id=t.game_id """ + search_join +
                " WHERE v.local_path_key LIKE ? ESCAPE '\\'"
            )
            total = self.connection.execute(
                "SELECT COUNT(*) " + version_scope,
                [*search_params, pattern],
            ).fetchone()[0]
            version_rows = self.connection.execute(
                """SELECT v.* """ + version_scope +
                """ ORDER BY v.local_path_key,v.texture_id,v.id LIMIT ? OFFSET ?""",
                [*search_params, pattern, limit, offset],
            )
            for version_row in version_rows:
                version = dict(version_row)
                record = self.get_texture(version["texture_id"])
                if record is None:
                    continue
                game = self.connection.execute(
                    "SELECT title,disc_serial,region,revision FROM games WHERE id=?",
                    (record["game_id"],),
                ).fetchone()
                record.update({
                    "game": game["title"], "game_serial": game["disc_serial"],
                    "region": game["region"], "revision": game["revision"],
                    "versions": [version],
                })
                records.append(record)
            count = int(total)
        elif texture_ids is not None:
            identifiers = list(dict.fromkeys(str(value) for value in texture_ids))
            if len(identifiers) > 500:
                raise ValueError("Organization selection is limited to 500 textures per page.")
            if query.strip() and identifiers:
                search_join, search_params = self._search_sql(query)
                placeholders = ",".join("?" for _ in identifiers)
                selection_order = "CASE t.id " + " ".join(
                    "WHEN ? THEN ?" for _ in identifiers
                ) + " ELSE ? END"
                ordered_params = [
                    value for index, identifier in enumerate(identifiers)
                    for value in (identifier, index)
                ]
                matches = self.connection.execute(
                    f"""SELECT t.id FROM textures t JOIN games g ON g.id=t.game_id
                        {search_join}
                        WHERE t.id IN ({placeholders})
                        ORDER BY {selection_order}""",
                    [
                        *search_params, *identifiers, *ordered_params,
                        len(identifiers),
                    ],
                ).fetchall()
                matching_ids = [row["id"] for row in matches]
                count = len(matching_ids)
                selected = matching_ids[offset:offset + limit]
            else:
                count = len(identifiers)
                selected = identifiers[offset:offset + limit]
            for identifier in selected:
                record = self.get_texture(identifier)
                if record is None:
                    continue
                game = self.connection.execute(
                    "SELECT title,disc_serial,region,revision FROM games WHERE id=?",
                    (record["game_id"],),
                ).fetchone()
                if game is not None:
                    record.update({
                        "game": game["title"], "game_serial": game["disc_serial"],
                        "region": game["region"], "revision": game["revision"],
                    })
                records.append(record)
        else:
            records, count = self.query_page(
                query=query,
                game_identity=game_identity,
                release_id=release_id,
                folder=folder,
                virtual_collection=virtual_collection,
                limit=limit,
                offset=offset,
            )

        category_rows = {
            row["id"]: dict(row) for row in self.connection.execute(
                "SELECT id,name,parent_id FROM categories"
            )
        }

        def category_path(category_id: str) -> list[str]:
            names: list[str] = []
            visited: set[str] = set()
            current = category_rows.get(category_id)
            while current is not None and current["id"] not in visited:
                visited.add(current["id"])
                names.append(current["name"])
                current = category_rows.get(current["parent_id"])
            return list(reversed(names))

        def entity_paths(entity_id: str) -> list[list[str]]:
            paths: list[list[str]] = []

            def walk(current_id: str, names: list[str], visited: set[str]) -> None:
                if len(paths) >= 2 or len(names) > 64:
                    return
                parents = self.connection.execute(
                    """SELECT e.id,e.name FROM entity_relationships r
                       JOIN entity_relation_types rt ON rt.name=r.relation_type
                       JOIN entities e ON e.id=r.target_entity_id
                       WHERE r.source_entity_id=? AND rt.hierarchical=1
                       ORDER BY e.name COLLATE NOCASE,e.id""",
                    (current_id,),
                ).fetchall()
                parents = [row for row in parents if row["id"] not in visited]
                if not parents:
                    paths.append(list(reversed(names)))
                    return
                for parent in parents:
                    walk(parent["id"], [*names, parent["name"]], visited | {parent["id"]})

            entity = self.connection.execute(
                "SELECT name FROM entities WHERE id=?", (entity_id,)
            ).fetchone()
            if entity is not None:
                walk(entity_id, [entity["name"]], {entity_id})
            return paths

        for record in records:
            texture_id = str(record["id"])
            if "versions" not in record:
                record["versions"] = self.file_versions(texture_id)
            if not record["versions"]:
                record["versions"] = [{
                    "id": "", "local_path": record.get("path", ""),
                    "available": bool(record.get("path") and self._file_available(record["path"])),
                    "file_sha256": record.get("file_sha256", ""),
                    "file_size": record.get("file_size"),
                    "classification": (
                        "replacement" if record.get("source_kind") == "replacement"
                        else "original" if record.get("source_kind") == "dump" else "unknown"
                    ),
                }]
            categories = [
                category_path(row["category_id"])
                for row in self.connection.execute(
                    """SELECT category_id FROM texture_categories
                       WHERE texture_id=? ORDER BY category_id""",
                    (texture_id,),
                )
            ]
            associations = self.texture_entities(texture_id)
            entity_ids = list(dict.fromkeys(item["entity_id"] for item in associations))
            entities = [
                path for entity_id in entity_ids for path in entity_paths(entity_id)
            ]
            record["categories"] = categories
            record["entities"] = entities
            record["roles"] = list(dict.fromkeys(item["role"] for item in associations))
            record["usage_contexts"] = list(dict.fromkeys(
                item["usage_context"] for item in associations if item["usage_context"]
            ))
        return records, count

    def semantic_folder_suggestions_page(
        self, root: str | Path, *, cursor: tuple[str, str] | None = None,
        limit: int = 100, rules: Iterable[dict[str, str]] = (), query: str = "",
        release_id: str | None = None, rejected: bool = False,
    ) -> tuple[list[dict[str, str]], tuple[str, str] | None]:
        """Review at most one page of local versions under a root.

        The cursor is local-only; evidence contains only the matched component.
        Search is applied within each bounded version page, so a page can be
        empty even when matching suggestions remain later in the catalog.
        ``rejected=True`` returns rejected evidence still generated by the
        supplied rules, including evidence whose category was later confirmed.
        """
        if not 1 <= limit <= 200:
            raise ValueError("Folder review pages must contain 1–200 versions.")
        if not isinstance(query, str) or len(query) > 256:
            raise ValueError("Folder suggestion search must be at most 256 characters.")
        if type(rejected) is not bool:
            raise ValueError("Folder rejection filter must be a boolean.")
        needle = query.strip().casefold()
        root_path = posixpath.normpath(
            str(Path(root).expanduser().resolve()).replace("\\", "/")
        )
        prefix = _path_key(root_path).rstrip("/") + "/"
        after = cursor or ("", "")
        release_filter = " AND t.game_id=?" if release_id is not None else ""
        parameters = [prefix, prefix + chr(0x10ffff), after[0], after[0], after[1]]
        if release_id is not None:
            parameters.append(release_id)
        parameters.append(limit + 1)
        rows = list(self.connection.execute(
            """SELECT v.id,v.texture_id,v.local_path,v.local_path_key,v.classification_revision,
                      t.game_id,g.disc_serial
               FROM texture_file_versions v
               JOIN textures t ON t.id=v.texture_id
               JOIN games g ON g.id=t.game_id
               WHERE v.local_path_key>=? AND v.local_path_key<?
                 AND (v.local_path_key>? OR (v.local_path_key=? AND v.id>?))
               """ + release_filter + " ORDER BY v.local_path_key,v.id LIMIT ?",
            parameters,
        ))
        more = len(rows) > limit
        rows = rows[:limit]
        root_parts = [part for part in root_path.split("/") if part]
        candidates = []
        semantic_rules = list(rules)
        for row in rows:
            parts = [part for part in posixpath.normpath(
                row["local_path"].replace("\\", "/")
            ).split("/") if part]
            components = ([root_parts[-1]] if root_parts else []) + parts[len(root_parts):-1]
            for suggestion in _reviewable_folder_suggestions(
                components, semantic_rules, {
                    "game_serial": row["disc_serial"],
                    "release_id": row["game_id"],
                },
            ):
                candidates.append({
                    **suggestion, "texture_id": row["texture_id"],
                    "version_id": row["id"], "path_key": row["local_path_key"],
                    "file_name": parts[-1] if parts else "",
                    "relative_folder": "/".join(parts[len(root_parts):-1]) or ".",
                    "local_path": row["local_path"],
                    "game_id": row["game_id"],
                    "version_revision": row["classification_revision"],
                    **({
                        key: suggestion[key]
                        for key in ("entity_name", "entity_type", "usage_context", "role")
                        if key in suggestion
                    }),
                })
        suggestions = []
        if candidates:
            category_ids = {item["category_id"] for item in candidates}
            texture_ids = {item["texture_id"] for item in candidates}
            version_ids = {item["version_id"] for item in candidates}

            def chunks(values: Iterable[str], size: int = 300) -> Iterator[list[str]]:
                ordered = sorted(values)
                for start in range(0, len(ordered), size):
                    yield ordered[start:start + size]

            valid_categories: set[str] = set()
            for category_chunk in chunks(category_ids):
                placeholders = ",".join("?" for _ in category_chunk)
                valid_categories.update(
                    row["id"] for row in self.connection.execute(
                        f"SELECT id FROM categories WHERE id IN ({placeholders})",
                        category_chunk,
                    )
                )
            existing_links: set[tuple[str, str]] = set()
            for texture_chunk in chunks(texture_ids):
                texture_placeholders = ",".join("?" for _ in texture_chunk)
                for category_chunk in chunks(category_ids):
                    category_placeholders = ",".join("?" for _ in category_chunk)
                    existing_links.update(
                        (row["texture_id"], row["category_id"])
                        for row in self.connection.execute(
                            f"""SELECT texture_id,category_id FROM texture_categories
                                WHERE texture_id IN ({texture_placeholders})
                                  AND category_id IN ({category_placeholders})""",
                            (*texture_chunk, *category_chunk),
                        )
                    )
            rejected_keys = set()
            for version_chunk in chunks(version_ids):
                placeholders = ",".join("?" for _ in version_chunk)
                rejected_keys.update(
                    (
                        row["texture_id"], row["version_id"], row["category_id"],
                        row["folder_component"], row["path_key"],
                    )
                    for row in self.connection.execute(
                        f"""SELECT texture_id,version_id,category_id,folder_component,path_key
                            FROM semantic_folder_rejections
                            WHERE version_id IN ({placeholders})""",
                        version_chunk,
                    )
                )
            suggestions = [
                item for item in candidates
                if (
                    item["category_id"] in valid_categories
                    and (rejected or (item["texture_id"], item["category_id"]) not in existing_links)
                    and ((
                        item["texture_id"], item["version_id"], item["category_id"],
                        item["folder_component"], item["path_key"],
                    ) in rejected_keys) == rejected
                )
            ]
        if needle and suggestions:
            category_names = {}
            for category_chunk in chunks({item["category_id"] for item in suggestions}):
                placeholders = ",".join("?" for _ in category_chunk)
                category_names.update(
                    (row["id"], row["name"]) for row in self.connection.execute(
                        f"SELECT id,name FROM categories WHERE id IN ({placeholders})",
                        category_chunk,
                    )
                )
            suggestions = [
                suggestion for suggestion in suggestions
                if any(
                    needle in str(value).casefold()
                    for value in (
                        *(suggestion.get(key, "") for key in (
                            "file_name", "relative_folder", "evidence",
                            "folder_component", "entity_name", "entity_type",
                            "usage_context", "role",
                        )),
                        category_names.get(suggestion["category_id"], ""),
                    )
                )
            ]
        next_cursor = (rows[-1]["local_path_key"], rows[-1]["id"]) if more else None
        return suggestions, next_cursor

    def semantic_folder_suggestions_for_texture(
        self, texture_id: str, *, rules: Iterable[dict[str, str]] = (),
        limit: int = 100,
    ) -> list[dict[str, str]]:
        """Return bounded folder-label evidence for one texture without exposing local paths."""
        if not isinstance(texture_id, str) or not texture_id or not 1 <= limit <= 200:
            raise ValueError("Choose a texture and a suggestion limit of 1–200.")
        texture = self.connection.execute(
            """SELECT t.folder,g.disc_serial,t.game_id
               FROM textures t JOIN games g ON g.id=t.game_id WHERE t.id=?""",
            (texture_id,),
        ).fetchone()
        if texture is None or not texture["folder"]:
            return []
        try:
            folder = _clean_folder(texture["folder"])
        except ValueError:
            return []
        components = [
            component.strip() for component in re.split(r"[/\\]", folder)
            if 0 < len(component.strip()) <= 120
            and not any(ord(char) < 32 for char in component)
        ][:32]
        if not components:
            return []
        versions = self.connection.execute(
            """SELECT id,local_path_key,local_path,classification_revision FROM texture_file_versions
               WHERE texture_id=? AND available=1
               ORDER BY local_path_key,id LIMIT 100""",
            (texture_id,),
        )
        candidates: list[dict[str, str]] = []
        semantic_rules = list(rules)
        game_context = {
            "game_serial": texture["disc_serial"],
            "release_id": texture["game_id"],
        }
        for version in versions:
            if not self._file_available(version["local_path"]):
                continue
            for suggestion in _reviewable_folder_suggestions(
                components, semantic_rules, game_context,
            ):
                candidates.append({
                    **suggestion,
                    "texture_id": texture_id,
                    "version_id": version["id"],
                    "path_key": version["local_path_key"],
                    "folder_label": folder,
                    "file_name": Path(version["local_path"]).name,
                    "relative_folder": folder,
                    "game_id": texture["game_id"],
                    "version_revision": version["classification_revision"],
                })
                if len(candidates) >= limit * 2:
                    break
            if len(candidates) >= limit * 2:
                break
        if not candidates:
            return []
        filtered: list[dict[str, str]] = []
        seen = set()
        for item in candidates:
            identity = (
                item["version_id"], item["category_id"], item["folder_component"],
            )
            if identity in seen:
                continue
            seen.add(identity)
            if not self.connection.execute(
                "SELECT 1 FROM categories WHERE id=?", (item["category_id"],)
            ).fetchone():
                continue
            if self.connection.execute(
                """SELECT 1 FROM texture_categories
                   WHERE texture_id=? AND category_id=?
                     AND confirmation_status='confirmed'""",
                (texture_id, item["category_id"]),
            ).fetchone():
                continue
            if self.connection.execute(
                """SELECT 1 FROM semantic_folder_rejections
                   WHERE texture_id=? AND version_id=? AND category_id=?
                     AND folder_component=? AND path_key=?""",
                (
                    texture_id, item["version_id"], item["category_id"],
                    item["folder_component"], item["path_key"],
                ),
            ).fetchone():
                continue
            filtered.append(item)
            if len(filtered) >= limit:
                break
        return filtered

    def semantic_folder_suggestion_count(
        self, root: str | Path, *, rules: Iterable[dict[str, str]] = (),
        query: str = "", cancel_event: Any | None = None,
        release_id: str | None = None, rejected: bool = False,
    ) -> int:
        """Count semantic suggestions with bounded memory by walking keyset pages."""
        rules = tuple(rules)
        count = 0
        cursor: tuple[str, str] | None = None
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Folder suggestion counting was cancelled.")
            page, cursor = self.semantic_folder_suggestions_page(
                root, cursor=cursor, limit=200, rules=rules, query=query,
                release_id=release_id, rejected=rejected,
            )
            count += len(page)
            if cursor is None:
                return count

    def accept_semantic_folder_suggestions(
        self, suggestions: Iterable[dict[str, str]], *,
        cancel_event: Any | None = None, progress_callback: Any = None,
    ) -> int:
        """Confirm selected folder evidence and its release-scoped entity associations."""
        selected = list(suggestions)
        if len(selected) > 5000:
            raise ValueError("Select at most 5,000 folder suggestions at a time.")
        categories: set[tuple[str, str]] = set()
        entity_suggestions: list[dict[str, Any]] = []
        def check_cancelled() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Folder suggestion review was cancelled.")

        with self.transaction() as connection:
            for index, item in enumerate(selected, start=1):
                check_cancelled()
                if not isinstance(item, dict):
                    raise ValueError("A selected folder suggestion is malformed.")
                texture_id = item.get("texture_id")
                category_id = item.get("category_id")
                version_id = item.get("version_id")
                path_key = item.get("path_key")
                component = item.get("folder_component")
                if any(not isinstance(value, str) or not value for value in (
                    texture_id, category_id, version_id, path_key, component,
                )):
                    raise ValueError("A selected folder suggestion is malformed.")
                categories.add((texture_id, category_id))
                version = connection.execute(
                    """SELECT t.game_id,t.folder FROM texture_file_versions v
                       JOIN textures t ON t.id=v.texture_id
                       WHERE v.id=? AND v.texture_id=? AND v.local_path_key=?""",
                    (version_id, texture_id, path_key),
                ).fetchone()
                if version is None:
                    raise ValueError("A selected local version changed; refresh the review.")
                if item.get("game_id") != version["game_id"]:
                    raise ValueError("The texture release changed; refresh the review.")
                if (
                    item.get("folder_label") is not None
                    and item["folder_label"] != version["folder"]
                ):
                    raise ValueError("Folder evidence changed; refresh the review.")
                if not connection.execute(
                    "SELECT 1 FROM categories WHERE id=?", (category_id,)
                ).fetchone():
                    raise ValueError("A selected category no longer exists.")
                rejected_category_id = item.get("rejected_category_id")
                if rejected_category_id and rejected_category_id != category_id:
                    if not connection.execute(
                        "SELECT 1 FROM categories WHERE id=?",
                        (rejected_category_id,),
                    ).fetchone():
                        raise ValueError("The corrected-from category no longer exists.")
                    connection.execute(
                        """INSERT OR IGNORE INTO semantic_folder_rejections(
                               texture_id,version_id,category_id,folder_component,path_key
                           ) VALUES(?,?,?,?,?)""",
                        (
                            texture_id, version_id, rejected_category_id,
                            component, path_key,
                        ),
                    )
                name = item.get("entity_name", "")
                entity_type = item.get("entity_type", "")
                if bool(name) != bool(entity_type):
                    raise ValueError("A folder entity suggestion is incomplete.")
                if name:
                    game_id = item.get("game_id")
                    role = item.get("role") or "Unspecified"
                    usage_context = item.get("usage_context") or ""
                    if (
                        not isinstance(name, str) or len(name) > 120 or "\x00" in name
                        or not isinstance(entity_type, str) or len(entity_type) > 80
                        or not entity_type.strip() or "\x00" in entity_type
                        or not isinstance(game_id, str) or game_id != version["game_id"]
                        or not isinstance(role, str) or len(role) > 120 or "\x00" in role
                        or not isinstance(usage_context, str) or len(usage_context) > 1000
                        or "\x00" in usage_context
                    ):
                        raise ValueError("A folder entity suggestion is invalid or stale.")
                    entity_suggestions.append({
                        "texture_id": texture_id, "category_id": category_id,
                        "game_id": game_id, "name": name.strip(),
                        "entity_type": entity_type.strip(),
                        "role": role.strip() or "Unspecified",
                        "usage_context": usage_context,
                    })
                connection.execute(
                    """DELETE FROM semantic_folder_rejections
                       WHERE texture_id=? AND version_id=? AND category_id=?
                         AND folder_component=? AND path_key=?""",
                    (texture_id, version_id, category_id, component, path_key),
                )
                if callable(progress_callback):
                    progress_callback(index)
            count = 0
            related_changes = 0
            for texture_id, category_id in categories:
                check_cancelled()
                inserted = connection.execute(
                    """INSERT OR IGNORE INTO texture_categories(
                           texture_id,category_id,confirmation_status
                       ) VALUES (?,?,'confirmed')""",
                    (texture_id, category_id),
                ).rowcount
                count += inserted
                if not inserted:
                    count += connection.execute(
                        """UPDATE texture_categories SET confirmation_status='confirmed'
                           WHERE texture_id=? AND category_id=?
                             AND confirmation_status!='confirmed'""",
                        (texture_id, category_id),
                    ).rowcount

            entity_ids: dict[tuple[str, str, str], str] = {}
            for suggestion in entity_suggestions:
                check_cancelled()
                entity_key = (
                    suggestion["game_id"], suggestion["entity_type"].casefold(),
                    suggestion["name"].casefold(),
                )
                entity_id = entity_ids.get(entity_key)
                if entity_id is None:
                    matches = list(connection.execute(
                        """SELECT e.id,e.confirmation_status
                           FROM entities e
                           JOIN entity_types et ON et.id=e.entity_type_id
                           JOIN entity_games eg ON eg.entity_id=e.id
                           WHERE e.name=? COLLATE NOCASE AND et.name=? COLLATE NOCASE
                             AND eg.game_id=?
                           ORDER BY e.id""",
                        (
                            suggestion["name"], suggestion["entity_type"],
                            suggestion["game_id"],
                        ),
                    ))
                    if len(matches) > 1:
                        raise ValueError(
                            "Multiple exact-release entities match this folder hint; "
                            "resolve the entity ambiguity before confirming."
                        )
                    if matches:
                        entity_id = matches[0]["id"]
                        if matches[0]["confirmation_status"] != "confirmed":
                            connection.execute(
                                "UPDATE entities SET confirmation_status='confirmed' WHERE id=?",
                                (entity_id,),
                            )
                            related_changes += 1
                            self._record_entity_revision(
                                connection, entity_id,
                                {"confirmation_status": "confirmed",
                                 "review_evidence": "semantic_folder"},
                                None, "confirmed",
                            )
                    else:
                        entity_id = self.create_entity(
                            suggestion["name"], suggestion["entity_type"],
                            game_id=suggestion["game_id"],
                            confirmation_status="confirmed",
                        )
                        related_changes += 1
                    entity_ids[entity_key] = entity_id

                category_link = connection.execute(
                    """INSERT OR IGNORE INTO entity_categories(entity_id,category_id)
                       VALUES(?,?)""",
                    (entity_id, suggestion["category_id"]),
                )
                if category_link.rowcount:
                    related_changes += 1
                    self._refresh_entity_search(connection, entity_id)

                role = suggestion.get("role")
                if not role:
                    existing_roles = [
                        str(row["name"]) for row in connection.execute(
                            """SELECT DISTINCT r.name
                               FROM texture_entity_associations a
                               JOIN texture_roles r ON r.id=a.role_id
                               WHERE a.texture_id=? AND a.entity_id=?
                               ORDER BY r.name COLLATE NOCASE""",
                            (suggestion["texture_id"], entity_id),
                        )
                    ]
                    role = existing_roles[0] if len(existing_roles) == 1 else "Unspecified"
                role_row = connection.execute(
                    "SELECT id FROM texture_roles WHERE name=? COLLATE NOCASE", (role,),
                ).fetchone()
                role_id = (
                    role_row["id"] if role_row else self.add_texture_role(role)
                )
                contexts = list(dict.fromkeys(
                    part.strip() for part in suggestion["usage_context"].split(";")
                    if part.strip()
                )) or [""]
                for usage_context in contexts:
                    check_cancelled()
                    existing = connection.execute(
                        """SELECT id,confirmation_status
                           FROM texture_entity_associations
                           WHERE texture_id=? AND entity_id=? AND role_id=?
                             AND usage_context=?""",
                        (
                            suggestion["texture_id"], entity_id, role_id,
                            usage_context,
                        ),
                    ).fetchone()
                    if existing:
                        if existing["confirmation_status"] != "confirmed":
                            related_changes += connection.execute(
                                """UPDATE texture_entity_associations
                                   SET confirmation_status='confirmed' WHERE id=?""",
                                (existing["id"],),
                            ).rowcount
                    else:
                        self.associate_texture(
                            suggestion["texture_id"], entity_id, role=role,
                            usage_context=usage_context,
                            confirmation_status="confirmed",
                            metadata={"evidence_source": "semantic_folder_review"},
                            preserve_existing=True,
                        )
                        related_changes += 1
            check_cancelled()
        return count or int(bool(related_changes))

    def reject_semantic_folder_suggestions(
        self, suggestions: Iterable[dict[str, str]], *,
        cancel_event: Any | None = None, progress_callback: Any = None,
    ) -> int:
        """Persist rejection for only the selected evidence on its current version."""
        return self._review_semantic_folder_rejections(
            suggestions, reconsider=False, cancel_event=cancel_event,
            progress_callback=progress_callback,
        )

    def reconsider_semantic_folder_suggestions(
        self, suggestions: Iterable[dict[str, str]], *,
        cancel_event: Any | None = None, progress_callback: Any = None,
    ) -> int:
        """Reopen selected rejected evidence without changing confirmed documentation."""
        return self._review_semantic_folder_rejections(
            suggestions, reconsider=True, cancel_event=cancel_event,
            progress_callback=progress_callback,
        )

    def _review_semantic_folder_rejections(
        self, suggestions: Iterable[dict[str, str]], *, reconsider: bool,
        cancel_event: Any | None, progress_callback: Any,
    ) -> int:
        changed = 0
        seen_table = "semantic_review_" + uuid.uuid4().hex
        with self.transaction() as connection:
            connection.execute(
                f"CREATE TEMP TABLE {seen_table}(version_id TEXT PRIMARY KEY, revision INTEGER NOT NULL)"
            )
            for index, item in enumerate(suggestions, start=1):
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Folder suggestion review was cancelled.")
                if not isinstance(item, dict):
                    raise ValueError("A selected folder suggestion is malformed.")
                keys = ("texture_id", "version_id", "category_id", "folder_component", "path_key")
                if any(not isinstance(item.get(key), str) or not item[key] for key in keys):
                    raise ValueError("A selected folder suggestion is malformed.")
                texture_id, version_id, category_id, component, path_key = (
                    item[key] for key in keys
                )
                version = connection.execute(
                    """SELECT v.local_path_key,v.local_path,v.classification_revision,t.folder,t.game_id
                       FROM texture_file_versions v
                       JOIN textures t ON t.id=v.texture_id
                       WHERE v.id=? AND v.texture_id=?""",
                    (version_id, texture_id),
                ).fetchone()
                if version is None or version["local_path_key"] != path_key:
                    raise ValueError("A selected local version changed; refresh the review.")
                revision = item.get("version_revision")
                if type(revision) is not int:
                    raise ValueError("A complete version snapshot is required; refresh the review.")
                seen = connection.execute(
                    f"SELECT revision FROM {seen_table} WHERE version_id=?", (version_id,)
                ).fetchone()
                if (seen is None and version["classification_revision"] != revision) or (
                    seen is not None and (
                        seen["revision"] != revision
                        or version["classification_revision"] != revision + 1
                    )
                ):
                    raise ValueError("A selected local version changed; refresh the review.")
                if item.get("game_id") != version["game_id"]:
                    raise ValueError("The texture release changed; refresh the review.")
                if (
                    item.get("folder_label") is not None
                    and item["folder_label"] != version["folder"]
                ):
                    raise ValueError("Folder evidence changed; refresh the review.")
                if not connection.execute(
                    "SELECT 1 FROM categories WHERE id=?", (category_id,)
                ).fetchone():
                    raise ValueError("A selected category no longer exists.")
                directories = [
                    part for part in posixpath.normpath(
                        version["local_path"].replace("\\", "/")
                    ).split("/") if part
                ][:-1]
                if item.get("folder_label") is None and component not in directories:
                    raise ValueError("A selected folder label changed; refresh the review.")
                identity = (texture_id, version_id, category_id, component, path_key)
                exists = connection.execute(
                    """SELECT 1 FROM semantic_folder_rejections
                       WHERE texture_id=? AND version_id=? AND category_id=?
                         AND folder_component=? AND path_key=?""", identity,
                ).fetchone()
                if bool(exists) != reconsider:
                    raise ValueError("The folder suggestion changed; refresh the review.")
                if not reconsider and connection.execute(
                    """SELECT 1 FROM texture_categories
                       WHERE texture_id=? AND category_id=? AND confirmation_status='confirmed'""",
                    (texture_id, category_id),
                ).fetchone():
                    raise ValueError("The folder suggestion was confirmed; refresh the review.")
                if reconsider:
                    connection.execute(
                        """DELETE FROM semantic_folder_rejections
                           WHERE texture_id=? AND version_id=? AND category_id=?
                             AND folder_component=? AND path_key=?""", identity,
                    )
                else:
                    connection.execute(
                        """INSERT INTO semantic_folder_rejections(
                               texture_id,version_id,category_id,folder_component,path_key
                           ) VALUES(?,?,?,?,?)""",
                        identity,
                    )
                if seen is None:
                    connection.execute(
                        f"INSERT INTO {seen_table}(version_id,revision) VALUES(?,?)",
                        (version_id, revision),
                    )
                    connection.execute(
                        """UPDATE texture_file_versions
                           SET classification_revision=classification_revision+1 WHERE id=?""",
                        (version_id,),
                    )
                changed += 1
                if callable(progress_callback):
                    progress_callback(index)
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Folder suggestion review was cancelled.")
            connection.execute(f"DROP TABLE {seen_table}")
        return changed

    def review_filtered_semantic_folder_suggestions(
        self, root: str | Path, *, reconsider: bool = False,
        rules: Iterable[dict[str, str]] = (), query: str = "",
        release_id: str | None = None, cancel_event: Any | None = None,
        progress_callback: Any = None,
    ) -> int:
        """Review the current filtered set atomically using keyset pages.

        For undo/redo, wrap the call in the catalog undo-capture API. Rejected
        evidence is reconsiderable only while the same rules still generate it.
        """
        if type(reconsider) is not bool:
            raise ValueError("Reconsider must be a boolean.")
        rules = tuple(rules)
        total = 0
        cursor = None
        with self.transaction():
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Folder suggestion review was cancelled.")
                page, cursor = self.semantic_folder_suggestions_page(
                    root, cursor=cursor, limit=200, rules=rules, query=query,
                    release_id=release_id, rejected=reconsider,
                )
                operation = (
                    self.reconsider_semantic_folder_suggestions if reconsider
                    else self.reject_semantic_folder_suggestions
                )
                def progress(index: int) -> None:
                    if callable(progress_callback):
                        progress_callback(total + index)
                total += operation(page, cancel_event=cancel_event, progress_callback=progress)
                if cursor is None:
                    break
        return total

    def apply_organization_associations(self, files: Iterable[Any], mode: str) -> int:
        """Register copies or move only the local version associations being organized."""
        if mode not in ("copy", "move"):
            raise ValueError("Organization association mode must be copy or move.")
        moved = 0
        with self.transaction() as connection:
            for item in files:
                def value(key: str) -> Any:
                    return item.get(key) if isinstance(item, dict) else getattr(item, key)

                texture_id = str(value("texture_id"))
                version_id = str(value("version_id") or "")
                source = str(value("source"))
                destination = str(value("destination"))
                if not version_id:
                    raise ValueError("A local file version is required for organization.")
                if Path(source).name != Path(destination).name:
                    raise ValueError("Organization cannot rename local texture files.")
                source_version = connection.execute(
                    """SELECT * FROM texture_file_versions WHERE id=? AND texture_id=?""",
                    (version_id, texture_id),
                ).fetchone()
                if source_version is None:
                    raise ValueError("The local file version changed before organization.")
                destination_key = _path_key(destination)
                already_moved = (
                    mode == "move"
                    and _path_key(source_version["local_path"]) == destination_key
                )
                if (
                    _path_key(source_version["local_path"]) != _path_key(source)
                    and not already_moved
                ):
                    raise ValueError("The local file version path changed before organization.")
                destination_path = Path(destination)
                if not destination_path.is_file():
                    raise ValueError("The organized destination is no longer available.")
                digest = hashlib.sha256()
                with destination_path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
                destination_hash = digest.hexdigest()
                if source_version["file_sha256"] and (
                    destination_hash != source_version["file_sha256"]
                ):
                    raise ValueError("The organized file contents do not match the catalog.")
                stat = destination_path.stat()
                conflicting = connection.execute(
                    """SELECT id,file_sha256 FROM texture_file_versions
                       WHERE texture_id=? AND local_path_key=? AND id!=?""",
                    (texture_id, destination_key, version_id),
                ).fetchall()
                if any(row["file_sha256"] != destination_hash for row in conflicting):
                    raise ValueError("A differing version is already associated with this path.")

                destination_version = connection.execute(
                    """SELECT id FROM texture_file_versions
                       WHERE texture_id=? AND local_path_key=? AND file_sha256=?""",
                    (texture_id, destination_key, destination_hash),
                ).fetchone()
                if mode == "move" and destination_version is None:
                    connection.execute(
                        """UPDATE texture_file_versions SET local_path=?,local_path_key=?,
                               file_sha256=?,file_size=?,available=1,file_mtime_ns=?,
                               file_ctime_ns=?,file_inode=?
                           WHERE id=? AND texture_id=?""",
                        (
                            destination, destination_key, destination_hash, stat.st_size,
                            getattr(stat, "st_mtime_ns", None),
                            getattr(stat, "st_ctime_ns", None),
                            getattr(stat, "st_ino", None), version_id, texture_id,
                        ),
                    )
                    destination_version_id = version_id
                elif destination_version is not None:
                    destination_version_id = destination_version["id"]
                    if mode == "move" and destination_version_id != version_id:
                        destination_row = connection.execute(
                            """SELECT classification,classification_status,dump_organization,
                                      replacement_location,workflow_status FROM texture_file_versions
                               WHERE id=? AND texture_id=?""",
                            (destination_version_id, texture_id),
                        ).fetchone()
                        if destination_row["classification"] != source_version["classification"]:
                            raise ValueError(
                                "The destination version has a conflicting classification."
                            )
                        if (
                            "confirmed" in (destination_row["classification_status"],
                                            source_version["classification_status"])
                            and any(
                                destination_row[key] != source_version[key]
                                for key in ("classification_status", "dump_organization",
                                            "replacement_location", "workflow_status")
                            )
                        ):
                            raise ValueError(
                                "The destination version has conflicting reviewed metadata."
                            )
                        for fingerprint_row in connection.execute(
                            """SELECT * FROM image_fingerprints
                               WHERE texture_id=? AND file_version_id=?""",
                            (texture_id, version_id),
                        ).fetchall():
                            self._insert_image_fingerprint(
                                connection, texture_id, {
                                    "algorithm": fingerprint_row["algorithm"],
                                    "version": fingerprint_row["algorithm_version"],
                                    "digest": fingerprint_row["digest"],
                                    "source_file_sha256": fingerprint_row["source_file_sha256"],
                                    "image_role": fingerprint_row["image_role"],
                                    "width": fingerprint_row["width"],
                                    "height": fingerprint_row["height"],
                                    "characteristics": json.loads(
                                        fingerprint_row["characteristics_json"]
                                    ),
                                },
                                file_version_id=destination_version_id,
                            )
                        connection.execute(
                            """UPDATE atlas_regions SET file_version_id=?
                               WHERE texture_id=? AND file_version_id=?""",
                            (destination_version_id, texture_id, version_id),
                        )
                        connection.execute(
                            "UPDATE texture_file_versions SET available=0 WHERE id=?",
                            (version_id,),
                        )
                else:
                    destination_version_id = uuid.uuid5(
                        TEXTURE_ID_NAMESPACE,
                        _json([
                            "local-file-version", texture_id, destination_key,
                            destination_hash,
                        ]),
                    ).hex
                    columns = (
                        "id,texture_id,local_path,local_path_key,file_sha256,"
                        "decoded_pixel_hash,rgb_hash,alpha_hash,perceptual_hash,"
                        "width,height,image_format,alpha,transparency_json,palette_json,"
                        "mipmap_count,source_kind,classification,file_size,available,"
                        "file_mtime_ns,file_ctime_ns,file_inode,classification_status,"
                        "classification_revision"
                    )
                    connection.execute(
                        f"""INSERT OR IGNORE INTO texture_file_versions({columns})
                            SELECT ?,texture_id,?,?,?,decoded_pixel_hash,rgb_hash,alpha_hash,
                                   perceptual_hash,width,height,image_format,alpha,
                                   transparency_json,palette_json,mipmap_count,source_kind,
                                   classification,?,1,?,?,?,
                                   classification_status,
                                   CASE WHEN classification_status='confirmed'
                                        THEN MAX(classification_revision,1)
                                        ELSE classification_revision END
                            FROM texture_file_versions
                            WHERE id=? AND texture_id=?""",
                        (
                            destination_version_id, destination, destination_key,
                            destination_hash, stat.st_size,
                            getattr(stat, "st_mtime_ns", None),
                            getattr(stat, "st_ctime_ns", None),
                            getattr(stat, "st_ino", None), version_id, texture_id,
                        ),
                    )
                    for fingerprint_row in connection.execute(
                        """SELECT * FROM image_fingerprints
                           WHERE texture_id=? AND file_version_id=?""",
                        (texture_id, version_id),
                    ).fetchall():
                        self._insert_image_fingerprint(
                            connection, texture_id, {
                                "algorithm": fingerprint_row["algorithm"],
                                "version": fingerprint_row["algorithm_version"],
                                "digest": fingerprint_row["digest"],
                                "source_file_sha256": fingerprint_row["source_file_sha256"],
                                "image_role": fingerprint_row["image_role"],
                                "width": fingerprint_row["width"],
                                "height": fingerprint_row["height"],
                                "characteristics": json.loads(
                                    fingerprint_row["characteristics_json"]
                                ),
                            },
                            file_version_id=destination_version_id,
                        )
                current = connection.execute(
                    "SELECT local_path_key FROM textures WHERE id=?", (texture_id,)
                ).fetchone()
                if current is None:
                    raise ValueError("The texture was removed before organization.")
                if mode == "move" and current["local_path_key"] == _path_key(source):
                    connection.execute(
                        """UPDATE textures SET local_path=?,local_path_key=?
                           WHERE id=?""",
                        (destination, destination_key, texture_id),
                    )
                moved += 1
        return moved

    def generate_missing_fingerprints(
        self,
        texture_ids: Iterable[str] | None = None,
        *,
        game_serial: str = "",
        folder: str = "",
        path_root: str | Path | None = None,
        force: bool = False,
        progress: Any = None,
        cancel_check: Any = None,
        batch_size: int = 50,
    ) -> dict[str, Any]:
        """Fingerprint available local image versions in bounded, cancellable batches."""
        if not 1 <= batch_size <= 500 or type(force) is not bool:
            raise ValueError("Fingerprint batches must contain between 1 and 500 files.")
        selected_ids = (
            tuple(dict.fromkeys(str(item) for item in texture_ids if str(item)))
            if texture_ids is not None else ()
        )
        if len(selected_ids) > 5000:
            raise ValueError("Fingerprint generation is limited to 5,000 selected textures.")
        if selected_ids and (game_serial or folder or path_root):
            raise ValueError("Choose texture IDs, a game serial, a folder, or a scan root.")
        if sum(bool(value) for value in (game_serial, folder, path_root)) > 1:
            raise ValueError("Choose only one game, folder, or scan-root scope.")
        if game_serial:
            normalized = re.sub(r"[\s-]", "", game_serial).upper()
            if not re.fullmatch(r"[A-Z]{2,5}\d{5}", normalized):
                raise ValueError("Enter a valid game serial for fingerprint generation.")
            game_serial = f"{normalized[:-5]}-{normalized[-5:]}"
        if folder:
            folder = _clean_folder(folder)
        path_scope = _local_path_root_scope(path_root, "fv") if path_root else None
        if selected_ids:
            self.connection.execute(
                """CREATE TEMP TABLE IF NOT EXISTS fingerprint_selected_textures(
                       texture_id TEXT PRIMARY KEY
                   )"""
            )
            self.connection.execute("DELETE FROM fingerprint_selected_textures")
            self.connection.executemany(
                "INSERT OR IGNORE INTO fingerprint_selected_textures(texture_id) VALUES(?)",
                ((item,) for item in selected_ids),
            )
            self.connection.commit()

        from image_fingerprints import file_content_signature, fingerprint_file

        result = {
            "processed": 0, "fingerprinted": 0, "skipped": 0,
            "unchanged": 0, "errors": [], "cancelled": False,
        }

        def report_progress() -> None:
            if callable(progress):
                progress(result["processed"], result["fingerprinted"], result["skipped"])

        after_id = ""
        try:
            while True:
                if self._scan_cancelled(cancel_check):
                    raise FingerprintGenerationCancelled("Fingerprint generation cancelled.")
                selected_join = (
                    "JOIN fingerprint_selected_textures s ON s.texture_id=fv.texture_id"
                    if selected_ids else ""
                )
                scope_clauses = []
                scope_parameters: list[Any] = []
                if game_serial:
                    scope_clauses.append("g.disc_serial=? COLLATE NOCASE")
                    scope_parameters.append(game_serial)
                if folder:
                    escaped_folder = (
                        folder.replace("\\", "\\\\").replace("%", "\\%")
                        .replace("_", "\\_")
                    )
                    scope_clauses.append(
                        "(t.folder=? OR t.folder LIKE ? ESCAPE '\\')"
                    )
                    scope_parameters.extend((folder, escaped_folder + "/%"))
                if path_scope:
                    path_clause, path_parameters = path_scope
                    scope_clauses.append(path_clause)
                    scope_parameters.extend(path_parameters)
                scope_sql = (
                    " AND " + " AND ".join(scope_clauses) if scope_clauses else ""
                )
                rows = self.connection.execute(
                    f"""SELECT fv.id,fv.texture_id,fv.local_path,fv.file_sha256,
                               fv.source_kind,fv.classification,fv.width,fv.height,
                               fv.file_size,fv.file_mtime_ns,fv.file_ctime_ns,fv.file_inode,
                               (SELECT COUNT(DISTINCT CASE
                                   WHEN f.algorithm!='phash64'
                                     OR instr(f.characteristics_json,'\"normalized_rgb_16\"')>0
                                   THEN f.algorithm END)
                                FROM image_fingerprints f
                                WHERE f.file_version_id=fv.id AND f.algorithm_version=1
                                  AND f.source_file_sha256=fv.file_sha256)
                                  AS fingerprints_ready
                        FROM texture_file_versions fv
                        JOIN textures t ON t.id=fv.texture_id
                        JOIN games g ON g.id=t.game_id {selected_join}
                        WHERE fv.id>? AND fv.local_path!=''
                          AND fv.available=1
                          AND catalog_file_available(fv.local_path)=1
                          {scope_sql}
                        ORDER BY fv.id LIMIT ?""",
                    (after_id, *scope_parameters, batch_size),
                ).fetchall()
                if not rows:
                    break
                for version in rows:
                    if self._scan_cancelled(cancel_check):
                        raise FingerprintGenerationCancelled(
                            "Fingerprint generation cancelled."
                        )
                    after_id = version["id"]
                    result["processed"] += 1
                    try:
                        stat = Path(version["local_path"]).stat()
                        if version["fingerprints_ready"] == 6 and not force:
                            if (
                                version["file_size"] == stat.st_size
                                and version["file_mtime_ns"] == stat.st_mtime_ns
                                and version["file_ctime_ns"] == stat.st_ctime_ns
                                and version["file_inode"] == stat.st_ino
                            ):
                                result["unchanged"] += 1
                                report_progress()
                                continue
                            current_signature = file_content_signature(version["local_path"])
                            if current_signature["file_sha256"] == version["file_sha256"]:
                                with self.transaction() as connection:
                                    connection.execute(
                                        """UPDATE texture_file_versions
                                           SET file_size=?,file_mtime_ns=?,file_ctime_ns=?,
                                               file_inode=? WHERE id=?""",
                                        (
                                            current_signature["file_size"],
                                            current_signature["mtime_ns"],
                                            current_signature["ctime_ns"],
                                            current_signature["inode"], version["id"],
                                        ),
                                    )
                                result["unchanged"] += 1
                                report_progress()
                                continue
                        fingerprints = fingerprint_file(version["local_path"])
                        record = self._record_by_id(version["texture_id"])
                        if record is None:
                            result["skipped"] += 1
                            report_progress()
                            continue
                        record.update({
                            "path": version["local_path"],
                            "source_kind": version["source_kind"],
                            "file_size": fingerprints["file_size"],
                            "file_sha256": fingerprints["source_file_sha256"],
                            "decoded_pixel_hash": "",
                            "rgb_hash": "",
                            "alpha_hash": "",
                            "perceptual_hash": "",
                            "width": fingerprints["width"],
                            "height": fingerprints["height"],
                            "image_format": Path(version["local_path"]).suffix.lstrip(".").lower(),
                            "alpha": (
                                fingerprints["characteristics"]["alpha_min"] < 255
                            ),
                        })
                        for item in fingerprints["fingerprints"]:
                            item["image_role"] = version["classification"]
                            item["source_file_sha256"] = fingerprints["source_file_sha256"]
                            item["width"] = fingerprints["width"]
                            item["height"] = fingerprints["height"]
                            item["characteristics"] = (
                                fingerprints["characteristics"]
                                if item["algorithm"] == "phash64"
                                else {
                                    key: value for key, value in fingerprints["characteristics"].items()
                                    if key not in (
                                        "color_histogram_16", "normalized_rgb_16",
                                    )
                                }
                            )
                        file_values = {
                            "file_sha256": fingerprints["source_file_sha256"],
                            "decoded_pixel_hash": next(
                                item["digest"] for item in fingerprints["fingerprints"]
                                if item["algorithm"] == "rgba_sha256"
                            ),
                            "rgb_hash": next(
                                item["digest"] for item in fingerprints["fingerprints"]
                                if item["algorithm"] == "rgb_sha256"
                            ),
                            "alpha_hash": next(
                                item["digest"] for item in fingerprints["fingerprints"]
                                if item["algorithm"] == "alpha_sha256"
                            ),
                            "perceptual_hash": next(
                                item["digest"] for item in fingerprints["fingerprints"]
                                if item["algorithm"] == "phash64"
                            ),
                        }
                        for field, value in file_values.items():
                            record[field] = value
                        with self.transaction() as connection:
                            version_id, _inserted = self._insert_file_version(
                                connection, record, version["texture_id"],
                            )
                            if version_id is None:
                                result["skipped"] += 1
                                continue
                            current_role = connection.execute(
                                "SELECT classification FROM texture_file_versions WHERE id=?",
                                (version_id,),
                            ).fetchone()["classification"]
                            connection.execute(
                                """UPDATE texture_file_versions SET
                                       file_sha256=?,decoded_pixel_hash=?,rgb_hash=?,
                                       alpha_hash=?,perceptual_hash=?,width=?,height=?,
                                       image_format=?,alpha=?,file_size=?,file_mtime_ns=?,
                                       file_ctime_ns=?,file_inode=?
                                   WHERE id=?""",
                                (
                                    file_values["file_sha256"],
                                    file_values["decoded_pixel_hash"],
                                    file_values["rgb_hash"], file_values["alpha_hash"],
                                    file_values["perceptual_hash"], fingerprints["width"],
                                    fingerprints["height"], record["image_format"],
                                    int(record["alpha"]), fingerprints["file_size"],
                                    fingerprints["mtime_ns"], fingerprints["ctime_ns"],
                                    fingerprints["inode"], version_id,
                                ),
                            )
                            for item in fingerprints["fingerprints"]:
                                item["image_role"] = current_role
                                self._insert_image_fingerprint(
                                    connection, version["texture_id"], item,
                                    file_version_id=version_id,
                                )
                        result["fingerprinted"] += 1
                    except (OSError, ValueError, SyntaxError, NotImplementedError) as error:
                        result["skipped"] += 1
                        if len(result["errors"]) < 50:
                            result["errors"].append({
                                "texture_id": version["texture_id"],
                                "path": version["local_path"],
                                "error": str(error),
                            })
                    report_progress()
        except FingerprintGenerationCancelled:
            result["cancelled"] = True
        finally:
            if selected_ids:
                self.connection.execute("DELETE FROM fingerprint_selected_textures")
                self.connection.commit()
        return result

    @staticmethod
    def _fingerprint_group_rows(first: Any, rest: Iterable[Any]) -> Iterator[Any]:
        yield first
        yield from rest

    @staticmethod
    def _retain_search_fingerprint(
        target: dict[str, list[dict[str, Any]]], algorithm: str,
        item: dict[str, Any], queries: dict[str, list[dict[str, Any]]],
    ) -> None:
        """Retain only evidence-bearing digests, even for large version histories."""
        from image_fingerprints import (
            alpha_fingerprint_is_informative, hamming_distance,
        )

        if algorithm in ("alpha_sha256", "alpha_phash64") and not (
            alpha_fingerprint_is_informative({"algorithm": algorithm, **item})
        ):
            return
        references = queries.get(algorithm, [])
        if algorithm in ("phash64", "alpha_phash64"):
            references = [reference for reference in references if reference["version"] == 1]
            if item["version"] != 1 or not references:
                return
            distance = min(hamming_distance(item["digest"], reference["digest"])
                           for reference in references)
            previous = target.get(algorithm)
            if previous and previous[0]["search_distance"] <= distance:
                return
            item["search_distance"] = distance
        elif not any(
            reference["digest"] == item["digest"]
            and (algorithm == "file_sha256" or reference["version"] == item["version"])
            for reference in references
        ):
            return
        target[algorithm] = [item]

    @staticmethod
    def _fingerprint_search_rows(
        rows: Iterable[Any], cancel_event: Any,
    ) -> Iterator[Any]:
        for row in rows:
            if cancel_event is not None and cancel_event.is_set():
                raise FingerprintGenerationCancelled("Fingerprint search cancelled.")
            yield row

    @staticmethod
    def _fingerprint_search_progress(
        processed: int, total: int, callback: Any, cancel_event: Any,
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise FingerprintGenerationCancelled("Fingerprint search cancelled.")
        if callback is not None and (processed % 100 == 0 or processed == total):
            callback(processed, total)
        if cancel_event is not None and cancel_event.is_set():
            raise FingerprintGenerationCancelled("Fingerprint search cancelled.")

    def _fingerprint_cache_key(
        self, kind: str, fingerprints: list[dict[str, Any]], parameters: dict[str, Any],
    ) -> str:
        payload = _json({
            "kind": kind, "fingerprints": fingerprints, "parameters": parameters,
        })
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _open_fingerprint_result_cache(
        self, path: str | Path | None, key: str, cache_token: str,
    ) -> tuple[sqlite3.Connection | None, dict[str, Any] | None]:
        if path is None or not cache_token:
            self._fingerprint_search_results_connection = None
            return None, None
        filename = Path(path).expanduser().resolve()
        if filename == Path(self.filename).expanduser().resolve():
            raise ValueError("Fingerprint search results must use a separate temporary file.")
        filename.parent.mkdir(parents=True, exist_ok=True)
        if filename.exists() and filename.stat().st_size > FINGERPRINT_SEARCH_CACHE_MAX_BYTES:
            filename.unlink()
        connection = sqlite3.connect(filename)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=OFF")
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        connection.execute(
            f"PRAGMA max_page_count={FINGERPRINT_SEARCH_CACHE_MAX_BYTES // page_size}"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS fingerprint_search_results(
                   similarity REAL, evidence_count INTEGER,
                   key1 TEXT,key2 TEXT,key3 TEXT,key4 TEXT,key5 TEXT,payload TEXT
               )"""
        )
        connection.execute(
            """CREATE INDEX IF NOT EXISTS fingerprint_search_results_order_idx
               ON fingerprint_search_results(
                   similarity DESC,evidence_count DESC,key1,key2,key3,key4,key5
               )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS fingerprint_search_cache(
                   id INTEGER PRIMARY KEY CHECK(id=1),
                   cache_key TEXT NOT NULL,cache_token TEXT NOT NULL,
                   candidate_count INTEGER NOT NULL DEFAULT 0,
                   result_count INTEGER NOT NULL DEFAULT 0,
                   complete INTEGER NOT NULL DEFAULT 0
               )"""
        )
        metadata = connection.execute(
            "SELECT cache_key,cache_token,candidate_count,result_count,complete "
            "FROM fingerprint_search_cache WHERE id=1"
        ).fetchone()
        if (
            metadata is not None and metadata["cache_key"] == key
            and metadata["cache_token"] == cache_token and metadata["complete"]
        ):
            self._fingerprint_search_cache_connection = connection
            self._fingerprint_search_results_connection = connection
            return connection, dict(metadata)
        connection.execute("DELETE FROM fingerprint_search_results")
        connection.execute(
            """INSERT OR REPLACE INTO fingerprint_search_cache(
                   id,cache_key,cache_token,candidate_count,result_count,complete
               ) VALUES(1,?,?,0,0,0)""",
            (key, cache_token),
        )
        connection.commit()
        connection.execute("BEGIN")
        self._fingerprint_search_cache_connection = connection
        self._fingerprint_search_results_connection = connection
        return connection, None

    def _prepare_fingerprint_results(self) -> None:
        connection = getattr(
            self, "_fingerprint_search_results_connection", None
        ) or self.connection
        table_kind = "" if connection is not self.connection else "TEMP "
        connection.execute(
            f"""CREATE {table_kind}TABLE IF NOT EXISTS fingerprint_search_results(
                   similarity REAL, evidence_count INTEGER,
                   key1 TEXT,key2 TEXT,key3 TEXT,key4 TEXT,key5 TEXT,payload TEXT
               )"""
        )
        connection.execute("DELETE FROM fingerprint_search_results")

    def _store_fingerprint_result(
        self, candidate: dict[str, Any], keys: tuple[str, ...],
    ) -> None:
        connection = getattr(
            self, "_fingerprint_search_results_connection", None
        ) or self.connection
        try:
            connection.execute(
                "INSERT INTO fingerprint_search_results VALUES(?,?,?,?,?,?,?,?)",
                (candidate["similarity"], len(candidate["evidence"]), *keys, _json(candidate)),
            )
        except sqlite3.OperationalError as error:
            if (
                connection is self.connection
                or getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_FULL
            ):
                raise
            self._fallback_fingerprint_results(connection)
            self._store_fingerprint_result(candidate, keys)

    def _fallback_fingerprint_results(self, cache_connection: sqlite3.Connection) -> None:
        self.connection.execute(
            """CREATE TEMP TABLE IF NOT EXISTS fingerprint_search_results(
                   similarity REAL, evidence_count INTEGER,
                   key1 TEXT,key2 TEXT,key3 TEXT,key4 TEXT,key5 TEXT,payload TEXT
               )"""
        )
        cursor = cache_connection.execute("SELECT * FROM fingerprint_search_results")
        while rows := cursor.fetchmany(500):
            self.connection.executemany(
                "INSERT INTO fingerprint_search_results VALUES(?,?,?,?,?,?,?,?)",
                (tuple(row) for row in rows),
            )
        cursor.close()
        path = Path(cache_connection.execute("PRAGMA database_list").fetchone()[2])
        cache_connection.close()
        self._fingerprint_search_cache_connection = None
        self._fingerprint_search_results_connection = None
        path.unlink(missing_ok=True)
        for suffix in ("-journal", "-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)

    def _fingerprint_result_page(self, offset: int, limit: int, count: int) -> dict[str, Any]:
        connection = getattr(
            self, "_fingerprint_search_results_connection", None
        ) or self.connection
        if connection is self.connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM fingerprint_search_results"
            ).fetchone()[0]
        else:
            total = connection.execute(
                "SELECT result_count FROM fingerprint_search_cache WHERE id=1"
            ).fetchone()[0]
        page = [
            json.loads(row[0]) for row in connection.execute(
                """SELECT payload FROM fingerprint_search_results
                   ORDER BY similarity DESC,evidence_count DESC,key1,key2,key3,key4,key5
                   LIMIT ? OFFSET ?""", (limit, offset),
            )
        ]
        if connection is self.connection:
            connection.execute("DELETE FROM fingerprint_search_results")
        return {
            "results": page, "total": total, "offset": offset, "limit": limit,
            "candidate_count": count, "candidate_limit": None,
            "candidates_truncated": False, "candidate_search_notice": "",
        }

    @_cancellable_fingerprint_search
    def search_similar_textures(
        self,
        fingerprints: dict[str, Any] | list[dict[str, Any]],
        *,
        max_hamming: int = 14,
        game_serial: str = "",
        game_id: str = "",
        region: str = "",
        revision: str = "",
        image_role: str = "any",
        limit: int = 25,
        offset: int = 0,
        candidate_limit: int | None = None,
        exclude_texture_id: str = "",
        progress_callback: Any = None,
        cancel_event: Any = None,
        result_cache_path: str | Path | None = None,
        result_cache_token: str = "",
    ) -> dict[str, Any]:
        """Search all compatible fingerprints with bounded, disk-backed pagination.

        ``candidate_limit`` is retained for older callers but never truncates searches.
        Eight disjoint byte bands are complete only for Hamming thresholds below eight.
        """
        from image_fingerprints import (
            alpha_fingerprint_is_informative, fingerprint_bands, hamming_distance,
        )

        if not 0 <= max_hamming <= 64:
            raise ValueError("max_hamming must be between 0 and 64.")
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Search pages must contain 1–100 results and a non-negative offset.")
        if candidate_limit is not None and candidate_limit < 1:
            raise ValueError("candidate_limit must be positive when supplied.")
        if image_role not in ("any", "original", "replacement"):
            raise ValueError("image_role must be any, original, or replacement.")
        raw_items = fingerprints.get("fingerprints", []) if isinstance(fingerprints, dict) else fingerprints
        query_items = _clean_image_fingerprints(raw_items)
        query_characteristics = (
            fingerprints.get("characteristics", {})
            if isinstance(fingerprints, dict) else {}
        )
        if isinstance(query_characteristics, dict):
            for item in query_items:
                if not item["characteristics"]:
                    item["characteristics"] = query_characteristics
        query_items = [
            item for item in query_items
            if item["algorithm"] not in ("alpha_sha256", "alpha_phash64")
            or alpha_fingerprint_is_informative(item)
        ]
        if not query_items:
            raise ValueError("The reference image has no supported fingerprints.")
        query_by_algorithm: dict[str, list[dict[str, Any]]] = {}
        for item in query_items:
            query_by_algorithm.setdefault(item["algorithm"], []).append(item)
        cache_key = self._fingerprint_cache_key("textures", query_items, {
            "max_hamming": max_hamming, "game_serial": game_serial,
            "game_id": game_id, "region": region, "revision": revision, "image_role": image_role,
            "exclude_texture_id": exclude_texture_id,
        })
        _cache_connection, cached = self._open_fingerprint_result_cache(
            result_cache_path, cache_key, result_cache_token,
        )
        if cached is not None:
            return self._fingerprint_result_page(
                offset, limit, cached["candidate_count"],
            )

        candidate_selects = []
        candidate_parameters: list[Any] = []
        exact_algorithms = (
            "file_sha256", "rgba_sha256", "rgb_sha256", "alpha_sha256",
            "phash64", "alpha_phash64",
        )
        for algorithm in exact_algorithms:
            for item in query_by_algorithm.get(algorithm, []):
                version_clause = (
                    "f.algorithm_version IN (0,1)"
                    if algorithm == "file_sha256" and item["version"] == 1
                    else "f.algorithm_version=?"
                )
                candidate_selects.append(
                    """SELECT f.texture_id,COALESCE(f.file_version_id,'') AS version_key,
                              CASE WHEN v.id IS NOT NULL THEN v.classification ELSE f.image_role END AS image_role
                       FROM image_fingerprints f
                       LEFT JOIN texture_file_versions v ON v.id=f.file_version_id
                       WHERE f.algorithm=? AND f.digest=? AND """ + version_clause
                )
                candidate_parameters.extend((algorithm, item["digest"]))
                if version_clause == "f.algorithm_version=?":
                    candidate_parameters.append(item["version"])
        for algorithm in ("phash64", "alpha_phash64"):
            for item in query_by_algorithm.get(algorithm, []):
                if item["version"] != 1:
                    continue
                if max_hamming >= 8:
                    candidate_selects.append(
                        """SELECT f.texture_id,COALESCE(f.file_version_id,'') AS version_key,
                                  CASE WHEN v.id IS NOT NULL THEN v.classification ELSE f.image_role END AS image_role
                           FROM image_fingerprints f
                           LEFT JOIN texture_file_versions v ON v.id=f.file_version_id
                           WHERE f.algorithm=? AND f.algorithm_version=1"""
                    )
                    candidate_parameters.append(algorithm)
                    continue
                for band_number, band_value in enumerate(fingerprint_bands(item["digest"])):
                    candidate_selects.append(
                        """SELECT f.texture_id,COALESCE(f.file_version_id,'') AS version_key,
                                  CASE WHEN v.id IS NOT NULL THEN v.classification ELSE f.image_role END AS image_role
                           FROM image_fingerprint_bands b
                           JOIN image_fingerprints f ON f.id=b.fingerprint_id
                           LEFT JOIN texture_file_versions v ON v.id=f.file_version_id
                           WHERE b.band_number=? AND b.band_value=?
                             AND f.algorithm=? AND f.algorithm_version=1"""
                    )
                    candidate_parameters.extend((band_number, band_value, algorithm))
        if not candidate_selects:
            raise ValueError("The reference image has no searchable fingerprint types.")
        filter_clauses = []
        filter_parameters: list[Any] = []
        if game_id:
            filter_clauses.append("g.id=?")
            filter_parameters.append(game_id)
        if game_serial:
            filter_clauses.append("g.disc_serial=? COLLATE NOCASE")
            serial = re.sub(r"[\s-]", "", game_serial).upper()
            filter_parameters.append(
                f"{serial[:-5]}-{serial[-5:]}" if re.fullmatch(r"[A-Z]{2,5}\d{5}", serial)
                else game_serial.strip().upper()
            )
        if region:
            filter_clauses.append("g.region=? COLLATE NOCASE")
            filter_parameters.append(region.strip())
        if revision:
            filter_clauses.append("g.revision=? COLLATE NOCASE")
            filter_parameters.append(revision.strip())
        if image_role != "any":
            # A local version's explicit classification is authoritative; the
            # fingerprint role is retained as historical evidence/fallback.
            filter_clauses.append(
                "CASE WHEN v.id IS NOT NULL THEN v.classification ELSE c.image_role END=?"
            )
            filter_parameters.append(image_role)
        if exclude_texture_id:
            filter_clauses.append("c.texture_id!=?")
            filter_parameters.append(exclude_texture_id)
        filter_sql = (
            "WHERE " + " AND ".join(filter_clauses) if filter_clauses else ""
        )
        candidate_source = " UNION ".join(candidate_selects)
        groups = self.connection.execute(
            f"""WITH indexed_candidates AS ({candidate_source})
                SELECT c.texture_id,c.version_key,c.image_role
                FROM indexed_candidates c
                JOIN textures t ON t.id=c.texture_id
                JOIN games g ON g.id=t.game_id
                LEFT JOIN texture_file_versions v ON v.id=c.version_key
                {filter_sql}
                GROUP BY c.texture_id,c.version_key,c.image_role
                ORDER BY c.texture_id,c.version_key,c.image_role""",
            [*candidate_parameters, *filter_parameters],
        )
        self._fingerprint_search_cursor = groups
        self.connection.execute(
            """CREATE TEMP TABLE IF NOT EXISTS reverse_search_candidates(
                   texture_id TEXT NOT NULL,version_key TEXT NOT NULL,image_role TEXT NOT NULL,
                   PRIMARY KEY(texture_id,version_key,image_role)
               )"""
        )
        self.connection.execute("DELETE FROM reverse_search_candidates")
        self.connection.executemany(
            """INSERT OR IGNORE INTO reverse_search_candidates(
                   texture_id,version_key,image_role
               ) VALUES(?,?,?)""",
            ((row["texture_id"], row["version_key"], row["image_role"])
             for row in self._fingerprint_search_rows(groups, cancel_event)),
        )
        candidate_count = self.connection.execute(
            "SELECT COUNT(*) FROM reverse_search_candidates"
        ).fetchone()[0]
        rows = self.connection.execute(
            """SELECT t.*,g.id AS game_id,g.title AS game,g.disc_serial AS game_serial,
                      g.executable_crc,g.region,g.revision,
                      f.texture_id AS texture_id,f.file_version_id,
                      CASE WHEN v.id IS NOT NULL THEN v.classification ELSE f.image_role END AS image_role,
                      CASE WHEN v.id IS NOT NULL THEN v.classification ELSE f.image_role END
                        AS effective_image_role,
                      f.algorithm,f.algorithm_version,
                      f.digest,f.source_file_sha256,f.width AS fingerprint_width,
                      f.height AS fingerprint_height,f.characteristics_json,
                      v.local_path AS version_path,v.classification AS version_classification,
                      (v.available=1 AND catalog_file_available(v.local_path)=1)
                        AS local_image_available,
                      c.version_key
               FROM reverse_search_candidates c
               JOIN textures t ON t.id=c.texture_id
               JOIN games g ON g.id=t.game_id
               LEFT JOIN texture_file_versions v ON v.id=c.version_key
               JOIN image_fingerprints f ON f.texture_id=c.texture_id
                    AND COALESCE(f.file_version_id,'')=c.version_key
                    AND (CASE WHEN v.id IS NOT NULL THEN v.classification ELSE f.image_role END)=c.image_role
               ORDER BY c.texture_id,c.version_key,c.image_role,f.algorithm,f.algorithm_version"""
        )
        self._fingerprint_search_cursor = rows
        def candidates():
            for _key, group in groupby(
                rows, lambda row: (row["texture_id"], row["version_key"], row["effective_image_role"])
            ):
                row = next(group)
                candidate = {
                    "record": self._row_to_record(row),
                    "texture_id": row["texture_id"],
                    "version_id": row["file_version_id"],
                    "image_role": row["image_role"],
                    "local_path": row["version_path"] or "",
                    "local_image_available": bool(row["local_image_available"]),
                    "fingerprints": {},
                }
                for fingerprint in self._fingerprint_group_rows(row, group):
                    self._retain_search_fingerprint(candidate["fingerprints"], fingerprint["algorithm"], {
                        "version": fingerprint["algorithm_version"],
                        "digest": fingerprint["digest"],
                        "source_file_sha256": fingerprint["source_file_sha256"],
                        "width": fingerprint["fingerprint_width"],
                        "height": fingerprint["fingerprint_height"],
                        "characteristics": json.loads(fingerprint["characteristics_json"]),
                    }, query_by_algorithm)
                yield candidate

        self._prepare_fingerprint_results()
        for processed, candidate in enumerate(candidates(), 1):
            self._fingerprint_search_progress(
                processed, candidate_count, progress_callback, cancel_event,
            )
            evidence = []
            distances = []
            target_fingerprints = candidate["fingerprints"]
            exact_pairs = (
                ("file_sha256", "Exact file SHA-256"),
                ("rgba_sha256", "Exact decoded RGBA pixels"),
                ("rgb_sha256", "Exact RGB pixels"),
                ("alpha_sha256", "Exact alpha channel"),
            )
            for algorithm, label in exact_pairs:
                query_values = (
                    {item["digest"] for item in query_by_algorithm.get(algorithm, [])}
                    if algorithm == "file_sha256"
                    else {
                        (item["version"], item["digest"])
                        for item in query_by_algorithm.get(algorithm, [])
                    }
                )
                target_values = (
                    {item["digest"] for item in target_fingerprints.get(algorithm, [])}
                    if algorithm == "file_sha256"
                    else {
                        (item["version"], item["digest"])
                        for item in target_fingerprints.get(algorithm, [])
                    }
                )
                if query_values.intersection(target_values):
                    evidence.append(label)
            for algorithm, label in (
                ("phash64", "Perceptual image pattern"),
                ("alpha_phash64", "Transparency pattern"),
            ):
                query_values = [
                    item["digest"] for item in query_by_algorithm.get(algorithm, [])
                    if item["version"] == 1
                ]
                target_values = [
                    item["digest"] for item in target_fingerprints.get(algorithm, [])
                    if item["version"] == 1
                ]
                distance = min(
                    (
                        hamming_distance(left, right)
                        for left in query_values for right in target_values
                    ),
                    default=None,
                )
                if distance is not None and distance <= max_hamming:
                    evidence.append(f"{label} distance {distance}/64")
                    distances.append(distance)
            if not evidence:
                continue
            if any(value.startswith(("Exact file", "Exact decoded", "Exact RGB"))
                   for value in evidence):
                similarity = 100.0
            elif distances:
                similarity = round(100.0 - min(distances) * 100.0 / 64.0, 1)
            else:
                similarity = 0.0
            image_info = next(
                (items[0] for algorithm in (
                    "phash64", "rgba_sha256", "rgb_sha256", "file_sha256",
                    "alpha_phash64", "alpha_sha256",
                ) if (items := target_fingerprints.get(algorithm))),
                {},
            )
            candidate.pop("fingerprints")
            candidate.update({
                "evidence": evidence,
                "similarity": similarity,
                "record": candidate["record"],
                "image_info": {
                    "width": image_info.get("width"),
                    "height": image_info.get("height"),
                    "characteristics": image_info.get("characteristics", {}),
                },
            })
            self._store_fingerprint_result(candidate, (
                candidate["record"]["game"].casefold(),
                candidate["record"]["file_name"].casefold(), candidate["texture_id"],
                candidate["version_id"] or "", "",
            ))
        cache_connection = getattr(
            self, "_fingerprint_search_cache_connection", None
        )
        if cache_connection is not None:
            result_count = cache_connection.execute(
                "SELECT COUNT(*) FROM fingerprint_search_results"
            ).fetchone()[0]
            cache_connection.execute(
                """UPDATE fingerprint_search_cache
                   SET candidate_count=?,result_count=?,complete=1 WHERE id=1""",
                (candidate_count, result_count),
            )
            cache_connection.commit()
        return self._fingerprint_result_page(offset, limit, candidate_count)

    def suggest_lod_candidates(
        self, texture_id: str, *, limit: int = 100, max_hamming: int = 18,
        cancel_event: Any = None,
    ) -> list[dict[str, Any]]:
        """Rank review-only LOD possibilities using indexed image evidence."""
        if not 1 <= limit <= 100:
            raise ValueError("LOD candidate pages must contain 1–100 results.")
        if not 0 <= max_hamming <= 64:
            raise ValueError("max_hamming must be between 0 and 64.")
        reference = self.get_texture(texture_id)
        if reference is None:
            raise ValueError("The selected texture no longer exists.")
        fingerprints = self.image_fingerprints(texture_id)
        query = [
            item for item in fingerprints
            if item["algorithm"] in ("phash64", "alpha_phash64")
            and item["version"] == 1
        ]
        if not query:
            raise ValueError("Generate image fingerprints for this texture before LOD review.")
        reference_hashes = {
            algorithm: [item["digest"] for item in query if item["algorithm"] == algorithm]
            for algorithm in ("phash64", "alpha_phash64")
        }
        reference_info = next(
            (item for item in fingerprints if item["algorithm"] == "phash64"),
            next((item for item in fingerprints if item["algorithm"] == "rgba_sha256"), {}),
        )
        reference_width = reference_info.get("width") or reference.get("width")
        reference_height = reference_info.get("height") or reference.get("height")
        if not reference_width or not reference_height:
            raise ValueError("The selected texture has no indexed image dimensions.")
        reference_aspect = reference_width / reference_height
        results = self.search_similar_textures(
            query, max_hamming=max_hamming, game_id=reference["game_id"],
            limit=min(max(limit * 4, limit), 100), exclude_texture_id=texture_id,
            cancel_event=cancel_event,
        )
        rejected = {
            row["texture_id"] for row in self.connection.execute(
                """SELECT CASE WHEN source_texture_id=? THEN target_texture_id
                               ELSE source_texture_id END AS texture_id
                   FROM texture_relationships WHERE relation_type='lod_rejected'
                     AND (source_texture_id=? OR target_texture_id=?)""",
                (texture_id, texture_id, texture_id),
            )
        }
        reference_families = {
            item["id"] for item in self.lod_families_for_texture(texture_id)
        }
        confirmed = set()
        for family_id in reference_families:
            confirmed.update(
                item["id"] for item in self.lod_family_members(family_id)
            )
        from image_fingerprints import (
            alpha_fingerprint_is_informative, hamming_distance,
        )

        def confirmed_context(target_id: str) -> dict[str, Any]:
            categories = {
                row["id"]: row["name"] for row in self.connection.execute(
                    """SELECT c.id,c.name FROM texture_categories tc
                       JOIN categories c ON c.id=tc.category_id
                       WHERE tc.texture_id=? AND tc.confirmation_status='confirmed'""",
                    (target_id,),
                )
            }
            associations = {
                (row["entity_id"], row["role_id"], row["usage_context"]):
                    (row["entity_name"], row["role_name"], row["usage_context"])
                for row in self.connection.execute(
                    """SELECT a.entity_id,a.role_id,a.usage_context,e.name AS entity_name,
                              r.name AS role_name
                       FROM texture_entity_associations a
                       JOIN entities e ON e.id=a.entity_id
                       JOIN texture_roles r ON r.id=a.role_id
                       WHERE a.texture_id=? AND a.confirmation_status='confirmed'""",
                    (target_id,),
                )
            }
            return {"categories": categories, "associations": associations}

        reference_context = confirmed_context(texture_id)
        candidates = []
        for item in results["results"]:
            record = item["record"]
            if (
                record["game_id"] != reference["game_id"]
                or record["pcsx2_identifier"].casefold()
                == reference["pcsx2_identifier"].casefold()
                or item["texture_id"] in rejected | confirmed
            ):
                continue
            info = item.get("image_info", {})
            width, height = info.get("width"), info.get("height")
            if not width or not height:
                continue
            aspect_delta = abs((width / height) - reference_aspect) / reference_aspect
            if aspect_delta > 0.035:
                continue
            scale = max(
                width / reference_width, reference_width / width,
                height / reference_height, reference_height / height,
            )
            area_scale = (width * height) / (reference_width * reference_height)
            perceptual_distances = [
                int(match.group(1))
                for evidence in item["evidence"]
                if (match := re.search(r"Perceptual image pattern distance (\d+)/64", evidence))
            ]
            perceptual_distance = min(perceptual_distances, default=64)
            if perceptual_distance > max_hamming:
                continue
            characteristics = info.get("characteristics", {})
            reference_characteristics = reference_info.get("characteristics", {})
            reference_alpha = reference_characteristics.get("alpha_phash64", "")
            candidate_alpha = characteristics.get("alpha_phash64", "")
            raw_alpha_distance = (
                hamming_distance(reference_alpha, candidate_alpha)
                if reference_alpha and candidate_alpha else None
            )
            alpha_distance = None
            if reference_alpha and candidate_alpha:
                reference_alpha_evidence = alpha_fingerprint_is_informative({
                    "algorithm": "alpha_phash64",
                    "characteristics": reference_characteristics,
                })
                candidate_alpha_evidence = alpha_fingerprint_is_informative({
                    "algorithm": "alpha_phash64",
                    "characteristics": characteristics,
                })
                if reference_alpha_evidence and candidate_alpha_evidence:
                    alpha_distance = hamming_distance(reference_alpha, candidate_alpha)
            reference_histogram = reference_info.get("characteristics", {}).get(
                "color_histogram_16"
            )
            candidate_histogram = characteristics.get("color_histogram_16")
            color_delta = None
            if (
                isinstance(reference_histogram, list)
                and isinstance(candidate_histogram, list)
                and len(reference_histogram) == len(candidate_histogram) == 48
            ):
                try:
                    histogram_values = [
                        float(value)
                        for value in (*reference_histogram, *candidate_histogram)
                    ]
                    if all(math.isfinite(value) and 0 <= value <= 1
                           for value in histogram_values):
                        color_delta = sum(
                            abs(left - right)
                            for left, right in zip(
                                histogram_values[:48], histogram_values[48:],
                            )
                        ) / 2
                except (TypeError, ValueError):
                    pass
            reference_samples = reference_info.get("characteristics", {}).get(
                "normalized_rgb_16", ""
            )
            candidate_samples = characteristics.get("normalized_rgb_16", "")
            normalized_pixel_delta = None
            if (
                isinstance(reference_samples, str)
                and isinstance(candidate_samples, str)
                and len(reference_samples) == len(candidate_samples) == 1536
                and re.fullmatch(r"[a-fA-F0-9]{1536}", reference_samples)
                and re.fullmatch(r"[a-fA-F0-9]{1536}", candidate_samples)
            ):
                normalized_pixel_delta = sum(
                    abs(left - right)
                    for left, right in zip(
                        bytes.fromhex(reference_samples), bytes.fromhex(candidate_samples),
                    )
                ) / (768 * 255)
            from image_fingerprints import compare_normalized_samples

            multiscale = compare_normalized_samples(
                reference_samples, candidate_samples,
            )
            structure_differences = (
                [
                multiscale[f"structure_difference_{size}"]
                for size in (16, 8, 4)
                ]
                if multiscale is not None else []
            )
            structure_delta = (
                sum(structure_differences) / len(structure_differences)
                if structure_differences else None
            )
            scale_candidate = (
                1.4 <= scale <= 8
                and (area_scale >= 1.8 or area_scale <= 1 / 1.8)
            )
            recolor_candidate = (
                0.85 <= scale <= 1.2
                and perceptual_distance <= min(max_hamming, 10)
                and structure_delta is not None and structure_delta <= 0.12
                and multiscale is not None
                and min(
                    multiscale.get("edge_activity_16_left", 0),
                    multiscale.get("edge_activity_16_right", 0),
                ) >= 0.02
                and color_delta is not None and color_delta >= 0.10
                and normalized_pixel_delta is not None
                and normalized_pixel_delta >= 0.12
            )
            if not scale_candidate and not recolor_candidate:
                continue
            candidate_context = confirmed_context(item["texture_id"])
            shared_categories = sorted(
                reference_context["categories"].keys()
                & candidate_context["categories"].keys(),
                key=lambda category_id: reference_context["categories"][category_id].casefold(),
            )
            shared_associations = sorted(
                reference_context["associations"].keys()
                & candidate_context["associations"].keys(),
                key=lambda association: tuple(
                    value.casefold() for value in reference_context["associations"][association]
                ),
            )
            resized_replacement = (
                scale_candidate and perceptual_distance <= 1
                and raw_alpha_distance is not None and raw_alpha_distance <= 1
                and normalized_pixel_delta is not None
                and normalized_pixel_delta <= 0.015
            )
            if resized_replacement:
                relationship_hint = "possible_resized_version"
            elif recolor_candidate:
                relationship_hint = "possible_recolor_or_variant"
            else:
                relationship_hint = "possible_multiscale_lod"
            same_folder = bool(
                reference.get("folder")
                and reference["folder"].casefold() == record.get("folder", "").casefold()
            )
            score = (
                max(0, 40 - perceptual_distance * 2)
                + max(0, 20 - aspect_delta * 500)
                + 15
                + (10 if same_folder else 0)
                + (10 if alpha_distance is not None and alpha_distance <= 12 else 0)
                + (5 if color_delta is not None and color_delta <= 0.25 else 0)
                + min(8, len(shared_categories) * 4)
                + min(8, len(shared_associations) * 4)
            )
            warnings = []
            if resized_replacement:
                score -= 25
                warnings.append("near-identical normalized pixels suggest a resized replacement")
            if recolor_candidate:
                score = min(score - 12, 54)
                warnings.append(
                    "similar multiscale structure but different color evidence suggests "
                    "a possible recolor or related variant, not an established LOD"
                )
            elif structure_differences and max(structure_differences) <= 0.12:
                score += 5
            if (
                reference.get("mipmap_count", 0) or record.get("mipmap_count", 0)
            ) and scale in (2, 4, 8):
                score -= 20
                warnings.append("mipmap metadata and power-of-two scaling need review")
            if re.search(r"(?:frame|anim|animation)[ _.-]*\d+", record["file_name"], re.I):
                score -= 15
                warnings.append("filename resembles an animation frame")
            confidence = "high" if score >= 78 and not warnings else (
                "medium" if score >= 58 else "low"
            )
            explanations = [
                f"normalized perceptual distance {perceptual_distance}/64",
                f"resolution {width}×{height} versus {reference_width}×{reference_height}",
                f"aspect ratio differs by {aspect_delta * 100:.1f}%",
            ]
            if same_folder:
                explanations.append("same catalog folder")
            if alpha_distance is not None:
                explanations.append(f"transparency-shape distance {alpha_distance}/64")
            if color_delta is not None:
                explanations.append(f"color histogram distance {color_delta:.3f}")
            if normalized_pixel_delta is not None:
                explanations.append(
                    f"normalized RGB comparison differs by {normalized_pixel_delta:.3f}"
                )
            if multiscale is not None:
                explanations.append(
                    "normalized structure difference at 16/8/4 samples: "
                    + "/".join(
                        f"{multiscale[f'structure_difference_{size}']:.3f}"
                        for size in (16, 8, 4)
                    )
                )
            if shared_categories:
                explanations.append(
                    "shared confirmed categories: "
                    + ", ".join(
                        reference_context["categories"][category_id]
                        for category_id in shared_categories[:3]
                    )
                )
            if shared_associations:
                explanations.append(
                    "shared confirmed entity/role documentation: "
                    + "; ".join(
                        " / ".join(reference_context["associations"][association])
                        for association in shared_associations[:3]
                    )
                )
            explanations.extend(warnings)
            candidates.append({
                **item, "confidence": confidence, "confidence_score": max(0, min(100, round(score))),
                "lod_explanation": explanations, "resolution_scale": round(scale, 2),
                "review_warning": bool(warnings),
                "relationship_hint": relationship_hint,
            })
        candidates.sort(
            key=lambda item: (-item["confidence_score"], -item["similarity"],
                              item["record"]["file_name"].casefold(), item["texture_id"])
        )
        return candidates[:limit]

    def lod_families_for_texture(self, texture_id: str) -> list[dict[str, Any]]:
        texture = self.get_texture(texture_id)
        if texture is None:
            return []
        families = []
        for row in self.connection.execute(
                """SELECT e.id,e.name,e.description,e.confirmation_status,
                          e.metadata_json,MIN(a.id) AS association_id
                   FROM texture_entity_associations a
                   JOIN entities e ON e.id=a.entity_id
                   JOIN entity_types t ON t.id=e.entity_type_id
                   WHERE a.texture_id=? AND t.name='LOD family' COLLATE NOCASE
                   GROUP BY e.id ORDER BY e.name COLLATE NOCASE,e.id""",
                (texture_id,),
        ):
            metadata = json.loads(row["metadata_json"])
            if metadata.get("lod_release_game_id") == texture["game_id"]:
                item = dict(row)
                item.pop("metadata_json", None)
                families.append(item)
        return families

    def lod_family_members(self, family_id: str) -> list[dict[str, Any]]:
        family = self.get_entity(family_id)
        if family is None or family["entity_type"].casefold() != "lod family":
            raise ValueError("The selected LOD family no longer exists.")
        release_id = family["metadata"].get("lod_release_game_id")
        if (
            not isinstance(release_id, str)
            or not self.connection.execute(
                "SELECT 1 FROM games WHERE id=?", (release_id,)
            ).fetchone()
        ):
            raise ValueError("LOD family is missing a valid game-release identity.")
        members = [
            dict(row) for row in self.connection.execute(
                """SELECT t.id,t.pcsx2_identifier,t.pcsx2_filename AS file_name,
                          t.width,t.height,t.image_format,t.alpha,
                          g.title AS game,g.disc_serial AS game_serial,g.region,g.revision,
                          a.id AS association_id,a.metadata_json AS association_metadata_json
                   FROM texture_entity_associations a
                   JOIN textures t ON t.id=a.texture_id
                   JOIN games g ON g.id=t.game_id
                   JOIN texture_roles r ON r.id=a.role_id
                   WHERE a.entity_id=?
                     AND t.game_id=?
                   ORDER BY t.width*t.height DESC,t.id,
                            CASE WHEN r.name='LOD family member' COLLATE NOCASE
                                      AND a.usage_context='' THEN 0 ELSE 1 END,a.id""",
                (family_id, release_id),
            )
        ]
        unique_members = {}
        for member in members:
            unique_members.setdefault(member["id"], member)
        members = list(unique_members.values())
        explicit_order: list[tuple[int, dict[str, Any]]] = []
        unordered_members: list[dict[str, Any]] = []
        for member in members:
            try:
                metadata = json.loads(member.pop("association_metadata_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                metadata = {}
            member["association_metadata"] = metadata if isinstance(metadata, dict) else {}
            order = metadata.get("lod_order") if isinstance(metadata, dict) else None
            if isinstance(order, int) and not isinstance(order, bool) and order >= 0:
                explicit_order.append((order, member))
            else:
                unordered_members.append(member)
        order_values = [order for order, _member in explicit_order]
        if explicit_order and len(set(order_values)) == len(order_values):
            return [
                *(
                    member for _order, member in sorted(
                        explicit_order, key=lambda item: (item[0], item[1]["id"]),
                    )
                ),
                *unordered_members,
            ]
        return members

    def save_lod_family(
        self, texture_ids: Iterable[str], name: str, description: str = "",
        *, family_id: str | None = None,
        category_ids: Iterable[str] | None = None,
        tags: Iterable[str] | None = None,
        member_annotations: dict[str, dict[str, str]] | None = None,
    ) -> str:
        identifiers = list(dict.fromkeys(str(item) for item in texture_ids))
        if len(identifiers) < 2:
            raise ValueError("An LOD family requires at least two textures.")
        records = [self.get_texture(identifier) for identifier in identifiers]
        if any(record is None for record in records):
            raise ValueError("An LOD family member no longer exists.")
        if len({record["game_id"] for record in records}) != 1:
            raise ValueError("LOD family members must belong to the same game release.")
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("LOD family names must not be blank.")
        if member_annotations is not None:
            if not isinstance(member_annotations, dict) or not set(member_annotations) <= set(identifiers):
                raise ValueError("Member annotations must refer to selected LOD family members.")
            for annotation in member_annotations.values():
                if not isinstance(annotation, dict) or not set(annotation) <= {"role", "usage_context"}:
                    raise ValueError("Invalid LOD family member annotations.")
                for key, value in annotation.items():
                    if not isinstance(value, str) or "\x00" in value or len(value.strip()) > (
                        120 if key == "role" else 1000
                    ):
                        raise ValueError("LOD member role or usage context is invalid or too long.")
        existing_family = self.get_entity(family_id) if family_id else None
        if family_id and (
            existing_family is None
            or existing_family["entity_type"].casefold() != "lod family"
        ):
            raise ValueError("The selected LOD family no longer exists.")
        if category_ids is None:
            clean_categories = [
                item["id"] for item in (existing_family or {}).get("categories", [])
            ]
        elif isinstance(category_ids, str):
            clean_categories = [category_ids]
        else:
            clean_categories = list(dict.fromkeys(str(item) for item in category_ids))
        if clean_categories:
            placeholders = ",".join("?" for _ in clean_categories)
            found_categories = {
                row["id"] for row in self.connection.execute(
                    f"SELECT id FROM categories WHERE id IN ({placeholders})",
                    clean_categories,
                )
            }
            if found_categories != set(clean_categories):
                raise ValueError("A selected LOD family category no longer exists.")
        current_metadata = (existing_family or {}).get("metadata", {})
        if tags is None:
            raw_tags = current_metadata.get("tags", [])
        elif isinstance(tags, str):
            raw_tags = [tags]
        else:
            raw_tags = list(tags)
        if not isinstance(raw_tags, (list, tuple)):
            raise ValueError("LOD family tags must be a list of strings.")
        clean_tags: list[str] = []
        tag_keys: set[str] = set()
        if len(raw_tags) > 100:
            raise ValueError("LOD families support at most 100 tags.")
        for raw_tag in raw_tags:
            if not isinstance(raw_tag, str):
                raise ValueError("LOD family tags must be strings.")
            tag = raw_tag.strip()
            if not tag:
                continue
            if len(tag) > 120 or "\x00" in tag:
                raise ValueError("LOD family tags must be at most 120 characters.")
            if tag.casefold() not in tag_keys:
                tag_keys.add(tag.casefold())
                clean_tags.append(tag)
        with self.transaction():
            current_ids = {
                item["id"] for item in self.lod_family_members(family_id)
            } if family_id else set()
            for identifier in identifiers:
                if identifier not in current_ids and any(
                    item["id"] != family_id
                    for item in self.lod_families_for_texture(identifier)
                ):
                    raise ValueError(
                        "A selected texture already belongs to another LOD family. "
                        "Remove it from that family explicitly before saving."
                    )
            if family_id is None:
                family_id = self.create_entity(
                    clean_name, "LOD family", description=description,
                    game_identity=(
                        ("serial", records[0]["game_serial"])
                        if records[0]["game_serial"]
                        else ("name", records[0]["game"])
                    ),
                    confirmation_status="confirmed",
                    metadata={
                        "lod_release_game_id": records[0]["game_id"],
                        "tags": clean_tags,
                    },
                )
            else:
                family = self.get_entity(family_id)
                if family is None or family["entity_type"].casefold() != "lod family":
                    raise ValueError("The selected LOD family no longer exists.")
                release_id = family["metadata"].get("lod_release_game_id")
                if (
                    not isinstance(release_id, str)
                    or not self.connection.execute(
                        "SELECT 1 FROM games WHERE id=?", (release_id,)
                    ).fetchone()
                ):
                    raise ValueError("LOD family is missing a valid game-release identity.")
                if any(record["game_id"] != release_id for record in records):
                    raise ValueError("LOD family members must match its recorded game release.")
                self.update_entity(
                    family_id, name=clean_name, description=description,
                    metadata={**family["metadata"], "tags": clean_tags},
                )
            if category_ids is not None or existing_family is None:
                self.connection.execute(
                    "DELETE FROM entity_categories WHERE entity_id=?", (family_id,)
                )
                self.connection.executemany(
                    "INSERT INTO entity_categories(entity_id,category_id) VALUES(?,?)",
                    ((family_id, category_id) for category_id in clean_categories),
                )
            role = "LOD family member"
            current_members = self.lod_family_members(family_id)
            for member in current_members:
                if member["id"] not in identifiers:
                    self.connection.execute(
                        "DELETE FROM texture_entity_associations WHERE texture_id=? AND entity_id=?",
                        (member["id"], family_id),
                    )
            member_associations = {member["id"]: member for member in current_members}
            for order, identifier in enumerate(identifiers):
                association_metadata = {}
                existing_association = member_associations.get(identifier)
                if existing_association:
                    association_metadata = existing_association["association_metadata"].copy()
                association_metadata["lod_order"] = order
                annotation = (member_annotations or {}).get(identifier, {})
                for field, metadata_key in (
                    ("role", "lod_member_role"), ("usage_context", "lod_usage_context"),
                ):
                    if field in annotation:
                        value = annotation[field].strip()
                        if value:
                            association_metadata[metadata_key] = _portable(value)
                        else:
                            association_metadata.pop(metadata_key, None)
                if existing_association:
                    self.connection.execute(
                        "UPDATE texture_entity_associations SET metadata_json=? WHERE id=?",
                        (_json(association_metadata), existing_association["association_id"]),
                    )
                else:
                    self.associate_texture(
                        identifier, family_id, role=role,
                        confirmation_status="confirmed", metadata=association_metadata,
                    )
            for index, identifier in enumerate(identifiers):
                for other_identifier in identifiers[index + 1:]:
                    self.connection.execute(
                        """DELETE FROM texture_relationships
                           WHERE relation_type='lod_rejected'
                             AND ((source_texture_id=? AND target_texture_id=?)
                               OR (source_texture_id=? AND target_texture_id=?))""",
                        (identifier, other_identifier, other_identifier, identifier),
                    )
        return family_id

    def reject_lod_candidate(self, texture_id: str, candidate_id: str) -> None:
        if texture_id == candidate_id:
            raise ValueError("A texture cannot be rejected as its own LOD candidate.")
        source, candidate = self.get_texture(texture_id), self.get_texture(candidate_id)
        if source is None or candidate is None or source["game_id"] != candidate["game_id"]:
            raise ValueError("LOD rejections must refer to textures in the same game release.")
        with self.transaction() as connection:
            connection.executemany(
                """INSERT OR IGNORE INTO texture_relationships(
                       source_texture_id,target_texture_id,relation_type
                   ) VALUES(?,?,'lod_rejected')""",
                ((texture_id, candidate_id), (candidate_id, texture_id)),
            )

    def set_preferred_file_version(self, texture_id: str, version_id: str) -> None:
        version = self.connection.execute(
            """SELECT local_path,available FROM texture_file_versions
               WHERE id=? AND texture_id=?""",
            (version_id, texture_id),
        ).fetchone()
        if version is None:
            raise ValueError("The selected local file version does not belong to this texture.")
        if not version["available"] or not self._file_available(version["local_path"]):
            raise ValueError("The selected local file version is not available.")
        with self.transaction() as connection:
            connection.execute(
                """UPDATE textures SET local_path=?,local_path_key=? WHERE id=?""",
                (version["local_path"], _path_key(version["local_path"]), texture_id),
            )

    def attach_file_versions(
        self, associations: Iterable[tuple[str, dict[str, Any]]]
    ) -> int:
        """Attach explicitly reviewed local files to existing replacement targets."""
        cleaned = [(_clean_record(record), texture_id) for texture_id, record in associations]
        attached = 0
        with self.transaction() as connection:
            for record, texture_id in cleaned:
                target = connection.execute(
                    """SELECT t.pcsx2_filename,t.pcsx2_identifier,t.local_path,
                              g.disc_serial,g.executable_crc,g.region,g.revision
                       FROM textures t JOIN games g ON g.id=t.game_id WHERE t.id=?""",
                    (texture_id,),
                ).fetchone()
                if target is None:
                    raise ValueError(f"Unknown texture target: {texture_id}")
                if (
                    record["game_serial"] != target["disc_serial"]
                    or record["pcsx2_identifier"].casefold()
                    != target["pcsx2_identifier"].casefold()
                    or record["file_name"].casefold()
                    != target["pcsx2_filename"].casefold()
                    or any(
                        record[field] and target[field]
                        and record[field].casefold() != target[field].casefold()
                        for field in ("executable_crc", "region", "revision")
                    )
                ):
                    raise ValueError(
                        "A reviewed local file does not match the selected game and "
                        "replacement identity."
                    )
                _version_id, inserted = self._insert_file_version(
                    connection, record, texture_id,
                )
                attached += int(inserted)
                if record["path"] and not self._file_available(target["local_path"]):
                    connection.execute(
                        """UPDATE textures SET local_path=?,local_path_key=? WHERE id=?""",
                        (record["path"], _path_key(record["path"]), texture_id),
                    )
        return attached

    def _insert_record(self, connection: sqlite3.Connection, record: dict[str, Any]) -> None:
        game_id = self._game_id(record)
        connection.execute(
            """INSERT INTO games(id, title, disc_serial, executable_crc, region, revision)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 executable_crc=CASE WHEN excluded.executable_crc='' THEN games.executable_crc
                                     ELSE excluded.executable_crc END,
                 region=CASE WHEN excluded.region='' THEN games.region ELSE excluded.region END,
                 revision=CASE WHEN excluded.revision='' THEN games.revision ELSE excluded.revision END""",
            (game_id, record["game"], record["game_serial"], record["executable_crc"],
             record["region"], record["revision"]),
        )
        connection.execute(
            "INSERT OR IGNORE INTO game_titles(game_id, title, normalized_title) VALUES (?, ?, ?)",
            (game_id, record["game"], record["game"].casefold()),
        )
        if record["folder"]:
            connection.execute("INSERT OR IGNORE INTO folders(name) VALUES (?)", (record["folder"],))
        values = (
            record["id"], game_id, record["file_name"], record["pcsx2_identifier"],
            int(record["pcsx2_identifier_explicit"]),
            record["path"], _path_key(record["path"]),
            *(record[field] for field in HASH_FIELDS), record["width"], record["height"],
            record["image_format"], None if record["alpha"] is None else int(record["alpha"]),
            _json(record["transparency"]) if record["transparency"] is not None else None,
            _json(record["palette"]) if record["palette"] is not None else None,
            record["mipmap_count"], record["description"], _json(record["tags"]), record["source_kind"],
            record["folder"], record["alpha_behavior"], record["alpha_notes"], record["file_size"],
            _json(record["metadata"]),
        )
        connection.execute(
            """INSERT INTO textures(
                id, game_id, pcsx2_filename, pcsx2_identifier, pcsx2_identifier_explicit,
                local_path, local_path_key, file_sha256,
                decoded_pixel_hash, rgb_hash, alpha_hash, perceptual_hash, width, height,
                image_format, alpha, transparency_json, palette_json, mipmap_count,
                description, tags_json, source_kind, folder, alpha_behavior, alpha_notes,
                file_size, metadata_json
            ) VALUES (""" + ",".join("?" for _ in values) + ")",
            values,
        )
        version_id, _inserted = self._insert_file_version(
            connection, record, record["id"]
        )
        image_role = (
            "replacement" if record["source_kind"] == "replacement"
            else "original" if record["source_kind"] == "dump" else "unknown"
        )
        for field, algorithm in HASH_FINGERPRINT_ALGORITHMS.items():
            if record[field]:
                self._insert_image_fingerprint(
                    connection, record["id"], {
                        "algorithm": algorithm, "version": 0, "digest": record[field],
                        "image_role": image_role, "width": record["width"],
                        "height": record["height"],
                    }, file_version_id=version_id,
                )
        for fingerprint in record["fingerprints"]:
            self._insert_image_fingerprint(connection, record["id"], fingerprint)
        for kind in HASH_FIELDS:
            if record[kind]:
                connection.execute(
                    "INSERT INTO texture_hashes(texture_id, kind, value) VALUES (?, ?, ?)",
                    (record["id"], kind, record[kind]),
                )
        pixel_hash = record["decoded_pixel_hash"]
        if pixel_hash:
            asset_id = f"pixel:{pixel_hash}"
            connection.execute(
                "INSERT OR IGNORE INTO visual_assets(id, decoded_pixel_hash) VALUES (?, ?)",
                (asset_id, pixel_hash),
            )
            connection.execute(
                "INSERT INTO visual_asset_textures(visual_asset_id, texture_id) VALUES (?, ?)",
                (asset_id, record["id"]),
            )
        content = self._searchable(record)
        if self.fts5_available:
            connection.execute(
                "INSERT INTO texture_search(texture_id, content) VALUES (?, ?)",
                (record["id"], content),
            )
        terms = {term.casefold() for term in TOKEN_RE.findall(content)}
        connection.executemany(
            "INSERT OR IGNORE INTO search_terms(texture_id, term) VALUES (?, ?)",
            ((record["id"], term) for term in terms),
        )

    def import_legacy(self, filename: str | Path) -> int:
        path = Path(filename)
        if path.suffix.lower() == ".json":
            with tempfile.TemporaryDirectory(prefix="ps2tdb-legacy-import-") as staging:
                spool = sqlite3.connect(Path(staging) / "legacy-import.sqlite")
                spool.row_factory = sqlite3.Row
                try:
                    spool.execute("PRAGMA cache_size=-2048")
                    spool.execute(
                        """CREATE TABLE manifest_items(
                               array_name TEXT NOT NULL, ordinal INTEGER NOT NULL,
                               payload TEXT NOT NULL, processed INTEGER NOT NULL DEFAULT 0,
                               PRIMARY KEY(array_name,ordinal)
                           )"""
                    )
                    spool.execute(
                        "CREATE TABLE manifest_texture_ids(id TEXT PRIMARY KEY)"
                    )
                    with path.open(encoding="utf-8") as stream:
                        scalars, lengths = _ManifestJSONReader(
                            stream, spool, description="legacy JSON catalog",
                            require_texture_ids=False,
                        ).read_legacy_catalog()
                    if (
                        "textures" in scalars or "folders" in scalars
                        or type(scalars.get("schema_version", 1)) is not int
                        or scalars.get("schema_version", 1) != 1
                    ):
                        raise ValueError("Unsupported or malformed legacy JSON catalog.")
                    records = _ManifestJSONArray(
                        spool, "textures", lengths.get("textures", 0),
                    )
                    folders = _ManifestJSONArray(
                        spool, "folders", lengths.get("folders", 0),
                    )
                    if any(not isinstance(folder, str) for folder in folders):
                        raise ValueError(
                            "Legacy catalog textures and folders must be lists."
                        )
                    return self.import_records(records, folders)
                finally:
                    spool.close()
        else:
            dialect = csv.excel_tab if path.suffix.lower() == ".txt" else csv.excel
            def folders_from_csv() -> Iterator[str]:
                with path.open(newline="", encoding="utf-8-sig") as stream:
                    reader = csv.DictReader(stream, dialect=dialect)
                    if not reader.fieldnames or "record_type" not in reader.fieldnames:
                        raise ValueError(
                            "Legacy CSV/TXT database must have a record_type header."
                        )
                    for row in reader:
                        if row.get("record_type") == "folder" and row.get("folder"):
                            yield row["folder"]

            def records_from_csv() -> Iterator[dict[str, Any]]:
                with path.open(newline="", encoding="utf-8-sig") as stream:
                    reader = csv.DictReader(stream, dialect=dialect)
                    if not reader.fieldnames or "record_type" not in reader.fieldnames:
                        raise ValueError("Legacy CSV/TXT database must have a record_type header.")
                    for row in reader:
                        if row.get("record_type") == "texture":
                            row["tags"] = row.get("tags", "")
                            for field in ("transparency", "palette", "metadata"):
                                if row.get(field):
                                    try:
                                        row[field] = json.loads(row[field])
                                    except json.JSONDecodeError as error:
                                        raise ValueError(
                                            f"Legacy CSV/TXT field {field} must contain JSON."
                                        ) from error
                            if row.get("related"):
                                try:
                                    row["related"] = json.loads(row["related"])
                                except json.JSONDecodeError as error:
                                    raise ValueError(
                                        "Legacy CSV/TXT field related must contain JSON."
                                    ) from error
                            if row.get("tags", "").lstrip().startswith("["):
                                try:
                                    decoded_tags = json.loads(row["tags"])
                                except json.JSONDecodeError as error:
                                    raise ValueError(
                                        "Legacy CSV/TXT field tags must contain a JSON list."
                                    ) from error
                                if (not isinstance(decoded_tags, list)
                                        or any(not isinstance(tag, str) for tag in decoded_tags)):
                                    raise ValueError("Legacy CSV/TXT JSON tags must be a list of strings.")
                                row["tags"] = decoded_tags
                            yield row
            folders = folders_from_csv()
            records = records_from_csv()
        return self.import_records(records, folders)

    def folders(self) -> list[str]:
        return [
            row["name"] for row in self.connection.execute(
                "SELECT name FROM folders ORDER BY name COLLATE NOCASE"
            )
        ]

    def collection_choices(self) -> list[dict[str, Any]]:
        choices = [
            dict(row) for row in self.connection.execute(
                """SELECT 'folder' AS kind,f.name AS value,f.name AS folder,
                          f.name AS label,COUNT(t.id) AS texture_count
                   FROM folders f LEFT JOIN textures t ON t.folder=f.name
                   GROUP BY f.name
                   UNION ALL
                   SELECT 'folder','','','(Unfiled)',COUNT(*)
                   FROM textures WHERE folder='' GROUP BY folder HAVING COUNT(*)>0
                   ORDER BY label COLLATE NOCASE"""
            )
        ]
        choices.extend(
            dict(row) for row in self.connection.execute(
                """SELECT 'category' AS kind,c.id AS value,'' AS folder,
                          CASE WHEN p.name IS NULL THEN c.name ELSE p.name||' / '||c.name END AS label,
                          COUNT(DISTINCT tc.texture_id) AS texture_count
                   FROM categories c LEFT JOIN categories p ON p.id=c.parent_id
                   LEFT JOIN texture_categories tc ON tc.category_id=c.id
                   GROUP BY c.id
                   HAVING COUNT(DISTINCT tc.texture_id)>0
                   ORDER BY label COLLATE NOCASE LIMIT 500"""
            )
        )
        choices.extend(
            dict(row) for row in self.connection.execute(
                """SELECT 'entity' AS kind,e.id AS value,'' AS folder,
                          e.name AS label,COUNT(DISTINCT a.texture_id) AS texture_count
                   FROM entities e JOIN texture_entity_associations a ON a.entity_id=e.id
                   GROUP BY e.id ORDER BY e.name COLLATE NOCASE LIMIT 500"""
            )
        )
        choices.extend(
            dict(row) for row in self.connection.execute(
                """SELECT 'role' AS kind,r.id AS value,'' AS folder,
                          r.name AS label,COUNT(DISTINCT a.texture_id) AS texture_count
                   FROM texture_roles r JOIN texture_entity_associations a ON a.role_id=r.id
                   GROUP BY r.id ORDER BY r.name COLLATE NOCASE LIMIT 500"""
            )
        )
        choices.extend(
            dict(row) for row in self.connection.execute(
                """SELECT 'usage' AS kind,a.usage_context AS value,'' AS folder,
                          a.usage_context AS label,COUNT(DISTINCT a.texture_id) AS texture_count
                   FROM texture_entity_associations a
                   WHERE a.usage_context!=''
                   GROUP BY a.usage_context COLLATE NOCASE
                   ORDER BY a.usage_context COLLATE NOCASE LIMIT 500"""
            )
        )
        choices.extend(
            dict(row) for row in self.connection.execute(
                """SELECT 'tag' AS kind,j.value AS value,'' AS folder,
                          j.value AS label,COUNT(DISTINCT t.id) AS texture_count
                   FROM textures t,json_each(t.tags_json) j
                   WHERE j.type='text' AND j.value!=''
                   GROUP BY j.value COLLATE NOCASE
                   ORDER BY COUNT(DISTINCT t.id) DESC,j.value COLLATE NOCASE LIMIT 500"""
            )
        )
        return choices

    def search_collections(
        self, query: str = "", *, game_id: str | None = None,
        limit: int = 25, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Search collection labels while returning only one bounded page."""
        collections = """
            SELECT 0 AS kind_order,'folder' AS kind,f.name AS value,
                   f.name AS folder,f.name AS label,COUNT(t.id) AS texture_count
            FROM folders f LEFT JOIN textures t ON t.folder=f.name GROUP BY f.name
            UNION ALL
            SELECT 0,'folder','','','(Unfiled)',COUNT(*)
            FROM textures WHERE folder='' GROUP BY folder HAVING COUNT(*)>0
            UNION ALL
            SELECT 1,'category',c.id,'',
                   CASE WHEN p.name IS NULL THEN c.name ELSE p.name||' / '||c.name END,
                   COUNT(DISTINCT tc.texture_id)
            FROM categories c LEFT JOIN categories p ON p.id=c.parent_id
            JOIN texture_categories tc ON tc.category_id=c.id GROUP BY c.id
            UNION ALL
            SELECT 2,'entity',e.id,'',e.name,COUNT(DISTINCT a.texture_id)
            FROM entities e JOIN texture_entity_associations a ON a.entity_id=e.id
            GROUP BY e.id
            UNION ALL
            SELECT 3,'role',r.id,'',r.name,COUNT(DISTINCT a.texture_id)
            FROM texture_roles r JOIN texture_entity_associations a ON a.role_id=r.id
            GROUP BY r.id
            UNION ALL
            SELECT 4,'usage',a.usage_context,'',a.usage_context,COUNT(DISTINCT a.texture_id)
            FROM texture_entity_associations a WHERE a.usage_context!=''
            GROUP BY a.usage_context COLLATE NOCASE
            UNION ALL
            SELECT 5,'tag',j.value,'',j.value,COUNT(DISTINCT t.id)
            FROM textures t,json_each(t.tags_json) j
            WHERE j.type='text' AND j.value!='' GROUP BY j.value COLLATE NOCASE
        """
        if game_id is not None:
            collections = """
                SELECT 0 AS kind_order,'folder' AS kind,
                       CASE WHEN folder='' THEN '' ELSE folder END AS value,
                       folder,
                       CASE WHEN folder='' THEN '(Unfiled)' ELSE folder END AS label,
                       COUNT(*) AS texture_count
                FROM game_textures GROUP BY folder
                UNION ALL
                SELECT 1,'category',c.id,'',
                       CASE WHEN p.name IS NULL THEN c.name ELSE p.name||' / '||c.name END,
                       COUNT(DISTINCT gt.id)
                FROM categories c LEFT JOIN categories p ON p.id=c.parent_id
                JOIN texture_categories tc ON tc.category_id=c.id
                JOIN game_textures gt ON gt.id=tc.texture_id GROUP BY c.id
                UNION ALL
                SELECT 2,'entity',e.id,'',e.name,COUNT(DISTINCT gt.id)
                FROM entities e JOIN texture_entity_associations a ON a.entity_id=e.id
                JOIN game_textures gt ON gt.id=a.texture_id GROUP BY e.id
                UNION ALL
                SELECT 3,'role',r.id,'',r.name,COUNT(DISTINCT gt.id)
                FROM texture_roles r JOIN texture_entity_associations a ON a.role_id=r.id
                JOIN game_textures gt ON gt.id=a.texture_id GROUP BY r.id
                UNION ALL
                SELECT 4,'usage',a.usage_context,'',a.usage_context,COUNT(DISTINCT gt.id)
                FROM texture_entity_associations a JOIN game_textures gt ON gt.id=a.texture_id
                WHERE a.usage_context!='' GROUP BY a.usage_context COLLATE NOCASE
                UNION ALL
                SELECT 5,'tag',j.value,'',j.value,COUNT(DISTINCT gt.id)
                FROM game_textures gt,json_each(gt.tags_json) j
                WHERE j.type='text' AND j.value!='' GROUP BY j.value COLLATE NOCASE
            """
            collection_prefix = "WITH game_textures AS (SELECT * FROM textures WHERE game_id=?), "
            parameters: tuple[Any, ...] = (game_id, query.strip())
        else:
            collection_prefix = "WITH "
            parameters = (query.strip(),)
        filtered = (
            f"{collection_prefix}choices AS ({collections}) "
            "SELECT * FROM choices WHERE instr(lower(label),lower(?))>0"
        )
        term = query.strip()
        total = self.connection.execute(
            f"SELECT COUNT(*) FROM ({filtered})", parameters,
        ).fetchone()[0]
        rows = self.connection.execute(
            f"""{filtered}
                ORDER BY kind_order,CASE WHEN kind='tag' THEN -texture_count ELSE 0 END,
                         label COLLATE NOCASE,value COLLATE BINARY
                LIMIT ? OFFSET ?""",
            (*parameters, max(1, min(int(limit), 500)), max(0, int(offset))),
        )
        return [
            {key: row[key] for key in ("kind", "value", "folder", "label", "texture_count")}
            for row in rows
        ], total

    def documentation_presets(self) -> dict[str, dict[str, Any]]:
        row = self.connection.execute(
            "SELECT value FROM catalog_metadata WHERE key='documentation_presets'"
        ).fetchone()
        if row is None:
            return {}
        try:
            presets = json.loads(row["value"])
        except (TypeError, json.JSONDecodeError):
            return {}
        return presets if isinstance(presets, dict) else {}

    def save_documentation_preset(self, name: str, values: dict[str, Any]) -> None:
        clean_name = str(name).strip()
        if not clean_name or not isinstance(values, dict):
            raise ValueError("A preset needs a name and a set of values.")
        presets = self.documentation_presets()
        presets[clean_name] = _portable(values)
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO catalog_metadata(key,value)
                   VALUES('documentation_presets',?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (_json(presets),),
            )

    def recent_documentation_values(self) -> dict[str, list[str]]:
        row = self.connection.execute(
            "SELECT value FROM catalog_metadata WHERE key='documentation_recent_values'"
        ).fetchone()
        if row is None:
            return {}
        try:
            values = json.loads(row["value"])
        except (TypeError, json.JSONDecodeError):
            return {}
        return {
            key: [item for item in items if isinstance(item, str)]
            for key, items in values.items()
            if isinstance(key, str) and isinstance(items, list)
        } if isinstance(values, dict) else {}

    def remember_documentation_values(self, values: dict[str, str]) -> None:
        recent = self.recent_documentation_values()
        for key, raw_value in values.items():
            value = str(raw_value).strip()
            if not key or not value:
                continue
            previous = recent.get(key, [])
            recent[key] = [value, *(
                item for item in previous if item.casefold() != value.casefold()
            )][:12]
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO catalog_metadata(key,value)
                   VALUES('documentation_recent_values',?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (_json(recent),),
            )

    def add_folder(self, name: str) -> bool:
        folder = _clean_folder(name)
        with self.transaction() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO folders(name) VALUES (?)", (folder,)
            )
            return cursor.rowcount > 0

    def delete_empty_folder(self, name: str) -> bool:
        with self.transaction() as connection:
            cursor = connection.execute(
                "DELETE FROM folders WHERE name=? AND NOT EXISTS "
                "(SELECT 1 FROM textures WHERE folder=?)",
                (name, name),
            )
            return cursor.rowcount > 0

    def entity_types(self) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self.connection.execute(
                "SELECT id,name,description,is_custom FROM entity_types "
                "ORDER BY name COLLATE NOCASE"
            )
        ]

    def add_entity_type(self, name: str, description: str = "") -> str:
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("Entity type names must not be blank.")
        existing = self.connection.execute(
            "SELECT id FROM entity_types WHERE name=? COLLATE NOCASE", (clean_name,)
        ).fetchone()
        if existing:
            return existing["id"]
        identifier = uuid.uuid4().hex
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO entity_types(id,name,description,is_custom) VALUES(?,?,?,1)",
                (identifier, clean_name, str(description).strip()),
            )
        return identifier

    def texture_roles(self) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self.connection.execute(
                "SELECT id,name,description,is_custom FROM texture_roles "
                "ORDER BY name COLLATE NOCASE"
            )
        ]

    def add_texture_role(self, name: str, description: str = "") -> str:
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("Texture role names must not be blank.")
        existing = self.connection.execute(
            "SELECT id FROM texture_roles WHERE name=? COLLATE NOCASE", (clean_name,)
        ).fetchone()
        if existing:
            return existing["id"]
        identifier = uuid.uuid4().hex
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO texture_roles(id,name,description,is_custom) VALUES(?,?,?,1)",
                (identifier, clean_name, str(description).strip()),
            )
        return identifier

    def categories(self) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self.connection.execute(
                """SELECT c.id,c.name,c.parent_id,c.description,c.is_custom,
                          p.name AS parent_name
                   FROM categories c LEFT JOIN categories p ON p.id=c.parent_id
                   ORDER BY COALESCE(p.name,'' ) COLLATE NOCASE, c.name COLLATE NOCASE"""
            )
        ]

    def entity_relation_types(self) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self.connection.execute(
                "SELECT name,hierarchical,is_custom FROM entity_relation_types "
                "ORDER BY name COLLATE NOCASE"
            )
        ]

    def add_category(
        self, name: str, parent_id: str | None = None, description: str = ""
    ) -> str:
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("Category names must not be blank.")
        if parent_id and not self.connection.execute(
            "SELECT 1 FROM categories WHERE id=?", (parent_id,)
        ).fetchone():
            raise ValueError("The parent category no longer exists.")
        existing = self.connection.execute(
            "SELECT id FROM categories WHERE name=? COLLATE NOCASE "
            "AND parent_id IS ?",
            (clean_name, parent_id),
        ).fetchone()
        if existing:
            return existing["id"]
        identifier = uuid.uuid4().hex
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO categories(id,name,parent_id,description,is_custom) "
                "VALUES(?,?,?,?,1)",
                (identifier, clean_name, parent_id, str(description).strip()),
            )
        return identifier

    def rename_category(self, category_id: str, name: str) -> bool:
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("Category names must not be blank.")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT parent_id,name FROM categories WHERE id=?", (category_id,)
            ).fetchone()
            if row is None:
                raise ValueError("The category no longer exists.")
            if row["name"] == clean_name:
                return False
            collision = connection.execute(
                "SELECT 1 FROM categories WHERE name=? COLLATE NOCASE "
                "AND parent_id IS ? AND id!=?",
                (clean_name, row["parent_id"], category_id),
            ).fetchone()
            if collision:
                raise ValueError("A sibling category already has that name.")
            connection.execute(
                "UPDATE categories SET name=? WHERE id=?", (clean_name, category_id)
            )
            return True

    def merge_categories(self, source_id: str, target_id: str) -> int:
        if source_id == target_id:
            return 0
        with self.transaction() as connection:
            if not connection.execute(
                "SELECT 1 FROM categories WHERE id=?", (target_id,)
            ).fetchone():
                raise ValueError("The destination category no longer exists.")
            source = connection.execute(
                "SELECT id,parent_id FROM categories WHERE id=?", (source_id,)
            ).fetchone()
            if source is None:
                raise ValueError("The source category no longer exists.")
            descendants = connection.execute(
                """WITH RECURSIVE tree(id) AS (
                       SELECT id FROM categories WHERE id=?
                       UNION
                       SELECT c.id FROM categories c JOIN tree t ON c.parent_id=t.id
                   ) SELECT 1 FROM tree WHERE id=? LIMIT 1""",
                (source_id, target_id),
            ).fetchone()
            if descendants:
                raise ValueError("A category cannot be merged into its own descendant.")
            connection.execute(
                """INSERT OR IGNORE INTO texture_categories(
                       texture_id,category_id,confirmation_status,contributor_id
                   ) SELECT texture_id,?,confirmation_status,contributor_id
                     FROM texture_categories WHERE category_id=?""",
                (target_id, source_id),
            )
            connection.execute(
                "INSERT OR IGNORE INTO entity_categories(entity_id,category_id) "
                "SELECT entity_id,? FROM entity_categories WHERE category_id=?",
                (target_id, source_id),
            )
            connection.execute(
                "UPDATE categories SET parent_id=? WHERE parent_id=?",
                (target_id, source_id),
            )
            connection.execute("DELETE FROM categories WHERE id=?", (source_id,))
            return 1

    def set_texture_category(
        self, texture_id: str, category_id: str, *,
        confirmation_status: str = "confirmed",
        contributor_id: str | None = None,
    ) -> bool:
        if confirmation_status not in ("confirmed", "suggested", "unverified"):
            raise ValueError("Invalid classification confirmation status.")
        with self.transaction() as connection:
            if not connection.execute(
                "SELECT 1 FROM textures WHERE id=?", (texture_id,)
            ).fetchone():
                raise ValueError("The selected texture no longer exists.")
            if not connection.execute(
                "SELECT 1 FROM categories WHERE id=?", (category_id,)
            ).fetchone():
                raise ValueError("The selected category no longer exists.")
            cursor = connection.execute(
                """INSERT INTO texture_categories(
                       texture_id,category_id,confirmation_status,contributor_id
                   ) VALUES(?,?,?,?)
                   ON CONFLICT(texture_id,category_id) DO UPDATE SET
                     confirmation_status=excluded.confirmation_status,
                     contributor_id=COALESCE(excluded.contributor_id,
                                              texture_categories.contributor_id)""",
                (texture_id, category_id, confirmation_status, contributor_id),
            )
            return cursor.rowcount > 0

    def _image_content_fingerprint(
        self, texture_id: str, row: Any = None, *,
        path_root: str | Path | None = None, require_available: bool = False,
    ) -> dict[str, Any] | None:
        if row is None:
            scope_sql = ""
            parameters: tuple[Any, ...] = (texture_id,)
            if path_root:
                path_clause, path_parameters = _local_path_root_scope(path_root, "v")
                scope_sql = (
                    f"AND v.available=1 AND catalog_file_available(v.local_path)=1 "
                    f"AND {path_clause}"
                )
                parameters += path_parameters
            elif require_available:
                scope_sql = (
                    "AND ((f.file_version_id IS NULL "
                    "AND catalog_file_available(t.local_path)=1) "
                    "OR (v.available=1 AND catalog_file_available(v.local_path)=1))"
                )
            version_join = (
                "JOIN texture_file_versions v ON v.id=f.file_version_id"
                if path_root else
                "LEFT JOIN texture_file_versions v ON v.id=f.file_version_id"
            )
            rows = self.connection.execute(
                f"""SELECT f.*,t.game_id,
                          COALESCE(v.local_path,t.local_path) AS fingerprint_path
                   FROM image_fingerprints f
                   JOIN textures t ON t.id=f.texture_id
                   {version_join}
                   WHERE f.texture_id=? AND f.algorithm='phash64' AND f.algorithm_version=1
                     {scope_sql}
                   ORDER BY CASE WHEN v.local_path_key=t.local_path_key THEN 1 ELSE 0 END DESC,
                            CASE f.image_role WHEN 'original' THEN 0
                              WHEN 'unknown' THEN 1 ELSE 2 END, f.id
                   LIMIT {1000 if require_available else 1}""",
                parameters,
            ).fetchall()
            row = rows[0] if rows else None
            if require_available:
                from image_fingerprints import file_content_signature
                signatures: dict[str, str | None] = {}
                row = None
                for candidate in rows:
                    path = candidate["fingerprint_path"]
                    if not path or not self._file_available(path):
                        continue
                    if path not in signatures:
                        try:
                            signatures[path] = str(
                                file_content_signature(path)["file_sha256"]
                            )
                        except (OSError, ValueError):
                            signatures[path] = None
                    if signatures[path] == candidate["source_file_sha256"]:
                        row = candidate
                        break
        if row is None:
            return None
        return {
            "version": row["algorithm_version"],
            "release_id": row["game_id"] if "game_id" in row.keys() else
                self.connection.execute(
                    "SELECT game_id FROM textures WHERE id=?", (texture_id,),
                ).fetchone()["game_id"],
            "source_file_sha256": row["source_file_sha256"],
            "file_version_id": row["file_version_id"],
            "image_role": row["image_role"],
            "width": row["width"], "height": row["height"],
            "characteristics": json.loads(row["characteristics_json"]),
            "fingerprints": [
                {"algorithm": item["algorithm"], "version": item["algorithm_version"],
                 "digest": item["digest"]}
                for item in self.connection.execute(
                    """SELECT algorithm,algorithm_version,digest FROM image_fingerprints
                       WHERE texture_id=? AND file_version_id IS ? AND image_role=?
                         AND source_file_sha256=? AND algorithm_version=1
                       ORDER BY algorithm LIMIT 16""",
                    (texture_id, row["file_version_id"], row["image_role"],
                     row["source_file_sha256"]),
                )
            ],
        }

    @staticmethod
    def _image_content_fingerprint_signature(fingerprint: dict[str, Any]) -> str:
        evidence = {
            "release_id": fingerprint.get("release_id"),
            "source_file_sha256": fingerprint.get("source_file_sha256"),
            "file_version_id": fingerprint.get("file_version_id"),
            "image_role": fingerprint.get("image_role"),
            "fingerprints": sorted(
                (
                    item["algorithm"], item["version"], item["digest"],
                )
                for item in fingerprint.get("fingerprints", ())
            ),
        }
        return hashlib.sha256(_json(evidence).encode("utf-8")).hexdigest()

    def get_confirmed_image_content_examples(
        self, release_id: str, *, limit: int = 64,
    ) -> list[dict[str, Any]]:
        """Return bounded, path-free examples from one exact catalog release."""
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise ValueError("Image-content examples must be limited to 1–200 records.")
        if not release_id:
            return []
        rows = self.connection.execute(
            """SELECT f.*,c.category_id,t.id AS matched_texture_id,
                      t.pcsx2_identifier AS matched_identifier,
                      t.pcsx2_filename AS matched_file_name
               FROM textures t
               JOIN texture_categories c ON c.texture_id=t.id
               JOIN image_fingerprints f ON f.texture_id=t.id
               WHERE t.game_id=? AND c.confirmation_status='confirmed'
                 AND f.algorithm='phash64' AND f.algorithm_version=1
                 AND f.id=(SELECT f2.id FROM image_fingerprints f2
                   JOIN textures t2 ON t2.id=f2.texture_id
                   LEFT JOIN texture_file_versions v2 ON v2.id=f2.file_version_id
                   WHERE f2.texture_id=t.id AND f2.algorithm='phash64'
                     AND f2.algorithm_version=1
                   ORDER BY CASE WHEN v2.local_path_key=t2.local_path_key THEN 1 ELSE 0 END DESC,
                            CASE f2.image_role WHEN 'original' THEN 0
                              WHEN 'unknown' THEN 1 ELSE 2 END, f2.id LIMIT 1)
               ORDER BY t.id,c.category_id LIMIT ?""",
            (release_id, limit),
        ).fetchall()
        return [
            {"release_id": release_id, "classification_status": "confirmed",
             "category_id": row["category_id"],
             "texture_id": row["matched_texture_id"],
             "pcsx2_identifier": row["matched_identifier"],
             "file_name": row["matched_file_name"],
             "image_role": row["image_role"],
             "fingerprint": self._image_content_fingerprint(row["texture_id"], row)}
            for row in rows
        ]

    def suggest_texture_image_content(
        self, texture_id: str, *, folder_components: Sequence[str] | None = None,
        _confirmed_examples: list[dict[str, Any]] | None = None,
        path_root: str | Path | None = None, _reconsider_rejected: bool = False,
    ) -> list[dict[str, Any]]:
        """Persist reviewable evidence only; scanning and manual metadata stay untouched."""
        from image_fingerprints import suggest_image_content

        row = self.connection.execute(
            "SELECT game_id,folder FROM textures WHERE id=?", (texture_id,)
        ).fetchone()
        if row is None:
            raise ValueError("The selected texture no longer exists.")
        fingerprint = self._image_content_fingerprint(
            texture_id, path_root=path_root,
            require_available=_reconsider_rejected,
        )
        if fingerprint is None:
            return self.image_content_suggestions(texture_id)
        fingerprint_signature = self._image_content_fingerprint_signature(fingerprint)
        if folder_components is None:
            try:
                folder = _clean_folder(row["folder"])
            except ValueError:
                folder = ""
            folder_components = tuple(
                component.strip() for component in re.split(r"[/\\]", folder)
                if 0 < len(component.strip()) <= 120
                and not any(ord(char) < 32 for char in component)
            )[:32]
        suggestions = suggest_image_content(
            fingerprint, folder_components=folder_components,
            confirmed_examples=(
                self.get_confirmed_image_content_examples(row["game_id"])
                if _confirmed_examples is None else _confirmed_examples
            ),
            release_id=row["game_id"],
        )
        with self.transaction() as connection:
            for suggestion in suggestions[:20]:
                category_id = suggestion.get("category_id")
                if not connection.execute(
                    "SELECT 1 FROM categories WHERE id=?", (category_id,)
                ).fetchone():
                    continue
                if connection.execute(
                    """SELECT 1 FROM texture_categories WHERE texture_id=? AND category_id=?
                       AND confirmation_status='confirmed'""",
                    (texture_id, category_id),
                ).fetchone():
                    continue
                confidence = suggestion.get("confidence")
                evidence = suggestion.get("evidence")
                if (
                    not isinstance(confidence, (int, float)) or isinstance(confidence, bool)
                    or not math.isfinite(confidence) or not 0 <= confidence <= 1
                    or not isinstance(evidence, list) or not 1 <= len(evidence) <= 3
                    or any(not isinstance(item, str) or len(item) > 512
                           or "/" in re.sub(r"\d+/\d+", "", item)
                           or "\\" in item or "\x00" in item
                           for item in evidence)
                    or suggestion.get("status") != "suggested"
                ):
                    raise ValueError("Invalid or non-portable image-content evidence.")
                details = {"fingerprint_signature": fingerprint_signature}
                visual_matches = suggestion.get("visual_matches", [])
                if not isinstance(visual_matches, (list, tuple)) or len(visual_matches) > 3:
                    raise ValueError("Invalid visual example evidence.")
                retained_matches = []
                for match in visual_matches:
                    if not isinstance(match, dict):
                        raise ValueError("Invalid visual example evidence.")
                    matched_id = match.get("texture_id")
                    matched_target = match.get("pcsx2_identifier")
                    matched_name = match.get("file_name")
                    match_score = match.get("match_score")
                    match_evidence = match.get("evidence")
                    if (
                        not isinstance(matched_id, str) or not matched_id
                        or len(matched_id) > 256
                        or not isinstance(matched_target, str) or not matched_target
                        or len(matched_target) > 512
                        or not isinstance(matched_name, str) or not matched_name
                        or len(matched_name) > 255
                        or not isinstance(match_score, (int, float))
                        or isinstance(match_score, bool)
                        or not math.isfinite(match_score) or not 0 <= match_score <= 1
                        or not isinstance(match_evidence, str)
                        or not 1 <= len(match_evidence) <= 512
                        or any(ord(char) < 32 for char in match_evidence)
                    ):
                        raise ValueError("Invalid visual example evidence.")
                    exemplar = connection.execute(
                        """SELECT game_id,pcsx2_identifier,pcsx2_filename
                           FROM textures WHERE id=?""",
                        (matched_id,),
                    ).fetchone()
                    confirmed = connection.execute(
                        """SELECT 1 FROM texture_categories
                           WHERE texture_id=? AND category_id=?
                             AND confirmation_status='confirmed'""",
                        (matched_id, category_id),
                    ).fetchone()
                    exemplar_fingerprint = self._image_content_fingerprint(
                        matched_id, require_available=True,
                    )
                    if (
                        exemplar is None or exemplar["game_id"] != row["game_id"]
                        or exemplar["pcsx2_identifier"] != matched_target
                        or exemplar["pcsx2_filename"] != matched_name
                        or confirmed is None or exemplar_fingerprint is None
                        or exemplar_fingerprint.get("release_id") != row["game_id"]
                    ):
                        continue
                    retained_matches.append({
                        "texture_id": matched_id,
                        "pcsx2_identifier": matched_target,
                        "file_name": matched_name,
                        "image_role": exemplar_fingerprint.get("image_role", "unknown"),
                        "match_score": round(float(match_score), 3),
                        "evidence": match_evidence,
                        "fingerprint_signature": self._image_content_fingerprint_signature(
                            exemplar_fingerprint,
                        ),
                    })
                if retained_matches:
                    details["visual_matches"] = retained_matches
                if suggestion.get("detail_source") == "folder":
                    for key in ("role", "usage_context", "entity_name", "entity_type"):
                        value = suggestion.get(key)
                        if value is None:
                            continue
                        if (
                            not isinstance(value, str) or len(value) > 512
                            or "/" in value or "\\" in value
                            or any(ord(char) < 32 for char in value)
                        ):
                            raise ValueError("Invalid or non-portable folder suggestion details.")
                        if value.strip():
                            details[key] = value.strip()
                    if details:
                        details["detail_source"] = "folder"
                existing = connection.execute(
                    """SELECT status,details_json
                       FROM texture_image_content_suggestions
                       WHERE texture_id=? AND category_id=?""",
                    (texture_id, category_id),
                ).fetchone()
                if existing and existing["status"] == "rejected":
                    old_details = json.loads(existing["details_json"])
                    rejected_signatures = set(
                        old_details.get("rejected_fingerprint_signatures", ())
                    )
                    if old_details.get("fingerprint_signature"):
                        rejected_signatures.add(old_details["fingerprint_signature"])
                    if fingerprint_signature in rejected_signatures:
                        continue
                    details["rejected_fingerprint_signatures"] = sorted(
                        rejected_signatures,
                    )
                connection.execute(
                    """INSERT INTO texture_image_content_suggestions(
                           texture_id,category_id,confidence,evidence_json,status,details_json
                       ) VALUES(?,?,?,?,'suggested',?)
                       ON CONFLICT(texture_id,category_id) DO UPDATE SET
                         confidence=excluded.confidence,evidence_json=excluded.evidence_json,
                         status=CASE
                           WHEN texture_image_content_suggestions.status='rejected'
                             AND ?=1 THEN 'suggested'
                           ELSE texture_image_content_suggestions.status END,
                         details_json=excluded.details_json
                       WHERE texture_image_content_suggestions.status='suggested'
                          OR (?=1 AND texture_image_content_suggestions.status='rejected')""",
                    (
                        texture_id, category_id, confidence, json.dumps(evidence),
                        json.dumps(details), int(_reconsider_rejected),
                        int(_reconsider_rejected),
                    ),
                )
        return self.image_content_suggestions(texture_id)

    def reconsider_rejected_image_suggestions(
        self, texture_id: str, *, progress: Any = None, cancel_check: Any = None,
    ) -> list[dict[str, Any]]:
        """Recompute one texture's review suggestions from its current available images."""
        rejected = self.connection.execute(
            """SELECT COUNT(*) FROM texture_image_content_suggestions
               WHERE texture_id=? AND status='rejected'""",
            (texture_id,),
        ).fetchone()[0]
        if not rejected:
            raise ValueError("The selected texture has no rejected image suggestions.")
        result = self.generate_missing_fingerprints(
            texture_ids=(texture_id,), force=True, progress=progress,
            cancel_check=cancel_check,
        )
        if result["cancelled"]:
            return self.image_content_suggestions(texture_id)
        if result["errors"]:
            raise ValueError("Could not refresh current image fingerprints.")
        fingerprint = self._image_content_fingerprint(
            texture_id, require_available=True,
        )
        if fingerprint is None:
            raise ValueError(
                "No available local image version can provide current recognition evidence."
            )
        return self.suggest_texture_image_content(
            texture_id, _reconsider_rejected=True,
        )

    def image_content_suggestion_evidence_is_current(
        self, texture_id: str, category_id: str,
    ) -> bool:
        row = self.connection.execute(
            """SELECT details_json FROM texture_image_content_suggestions
               WHERE texture_id=? AND category_id=?""",
            (texture_id, category_id),
        ).fetchone()
        if row is None:
            return False
        details = json.loads(row["details_json"])
        expected = details.get("fingerprint_signature")
        if not isinstance(expected, str) or not expected:
            return False
        fingerprint = self._image_content_fingerprint(
            texture_id, require_available=True,
        )
        if (
            fingerprint is None
            or self._image_content_fingerprint_signature(fingerprint) != expected
        ):
            return False
        version_id = fingerprint.get("file_version_id")
        if version_id:
            version = self.connection.execute(
                """SELECT local_path,available FROM texture_file_versions
                   WHERE id=? AND texture_id=?""",
                (version_id, texture_id),
            ).fetchone()
            if version is None or not version["available"]:
                return False
            path = version["local_path"]
        else:
            path_row = self.connection.execute(
                "SELECT local_path FROM textures WHERE id=?", (texture_id,),
            ).fetchone()
            path = path_row["local_path"] if path_row else ""
        if not path or not self._file_available(path):
            return False
        try:
            from image_fingerprints import file_content_signature
            current = file_content_signature(path)
        except (OSError, ValueError):
            return False
        if current["file_sha256"] != fingerprint["source_file_sha256"]:
            return False
        matches = details.get("visual_matches", [])
        if not isinstance(matches, list) or len(matches) > 3:
            return False
        release_id = self.connection.execute(
            "SELECT game_id FROM textures WHERE id=?", (texture_id,),
        ).fetchone()
        if release_id is None:
            return False
        for match in matches:
            if (
                not isinstance(match, dict)
                or not isinstance(match.get("texture_id"), str)
                or not isinstance(match.get("fingerprint_signature"), str)
            ):
                return False
            exemplar = self.connection.execute(
                """SELECT game_id,pcsx2_identifier,pcsx2_filename
                   FROM textures WHERE id=?""",
                (match["texture_id"],),
            ).fetchone()
            confirmed = self.connection.execute(
                """SELECT 1 FROM texture_categories
                   WHERE texture_id=? AND category_id=?
                     AND confirmation_status='confirmed'""",
                (match["texture_id"], category_id),
            ).fetchone()
            exemplar_fingerprint = self._image_content_fingerprint(
                match["texture_id"], require_available=True,
            )
            if (
                exemplar is None or exemplar["game_id"] != release_id["game_id"]
                or exemplar["pcsx2_identifier"] != match.get("pcsx2_identifier")
                or exemplar["pcsx2_filename"] != match.get("file_name")
                or confirmed is None or exemplar_fingerprint is None
                or self._image_content_fingerprint_signature(exemplar_fingerprint)
                != match["fingerprint_signature"]
            ):
                return False
        return True

    def image_content_suggestions(self, texture_id: str) -> list[dict[str, Any]]:
        return [
            {"category_id": row["category_id"], "confidence": row["confidence"],
             "evidence": json.loads(row["evidence_json"]), "status": row["status"],
             **json.loads(row["details_json"])}
            for row in self.connection.execute(
                """SELECT category_id,confidence,evidence_json,status,details_json
                   FROM texture_image_content_suggestions WHERE texture_id=?
                   ORDER BY confidence DESC,category_id""",
                (texture_id,),
            )
        ]

    def generate_image_content_suggestions(
        self, texture_ids: Iterable[str] | None = None, *,
        release_id: str = "", path_root: str | Path | None = None,
        offset: int = 0, limit: int = 50,
        progress: Any = None, cancel_check: Any = None,
    ) -> dict[str, Any]:
        """Explicitly generate one bounded page, checking cancellation between textures."""
        if (
            type(offset) is not int or offset < 0
            or type(limit) is not int or not 1 <= limit <= 200
        ):
            raise ValueError("Choose a nonnegative offset and a page size of 1–200.")
        clauses = [
            "EXISTS(SELECT 1 FROM image_fingerprints f WHERE f.texture_id=textures.id "
            "AND f.algorithm='phash64' AND f.algorithm_version=1)"
        ]
        parameters: tuple[Any, ...] = ()
        path_scope = _local_path_root_scope(path_root, "fv") if path_root else None
        if path_scope:
            path_clause, path_parameters = path_scope
            clauses.append(
                "EXISTS(SELECT 1 FROM texture_file_versions fv "
                "WHERE fv.texture_id=textures.id AND fv.available=1 "
                "AND catalog_file_available(fv.local_path)=1 AND "
                + path_clause + ")"
            )
            parameters += path_parameters
        if release_id:
            clauses.append("game_id=?")
            parameters += (release_id,)
        if texture_ids is not None:
            if isinstance(texture_ids, (str, bytes)):
                raise ValueError("Choose a bounded collection of texture IDs.")
            selected = tuple(islice(texture_ids, 201))
            if len(selected) > 200 or any(
                not isinstance(item, str) or not item for item in selected
            ):
                raise ValueError("Choose at most 200 nonempty texture IDs per page.")
            selected = tuple(dict.fromkeys(selected))
            clauses.append("id IN (" + ",".join("?" for _ in selected) + ")"
                           if selected else "0")
            parameters += selected
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        total = self.connection.execute(
            f"SELECT COUNT(*) FROM textures {where}", parameters,
        ).fetchone()[0]
        rows = self.connection.execute(
            f"SELECT id,game_id FROM textures {where} ORDER BY id LIMIT ? OFFSET ?",
            (*parameters, limit, offset),
        ).fetchall()
        processed = 0
        cancelled = False
        examples_by_release: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            if cancel_check is not None and cancel_check():
                cancelled = True
                break
            release = row["game_id"]
            if release not in examples_by_release:
                if len(examples_by_release) >= 8:
                    del examples_by_release[next(iter(examples_by_release))]
                examples_by_release[release] = self.get_confirmed_image_content_examples(release)
            self.suggest_texture_image_content(
                row["id"], _confirmed_examples=examples_by_release[release],
                path_root=path_root,
            )
            processed += 1
            if progress is not None:
                progress(processed, len(rows))
        next_offset = offset + processed
        return {
            "processed": processed, "next_offset": next_offset if next_offset < total else None,
            "total": total, "cancelled": cancelled,
        }

    def query_image_content_suggestions(
        self, *, status: str = "suggested", release_id: str = "",
        query: str = "", offset: int = 0, limit: int = 50,
    ) -> dict[str, Any]:
        """Read a persisted review page without running image classification."""
        if status not in ("suggested", "rejected", "confirmed", ""):
            raise ValueError("Invalid image-content suggestion status.")
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("Choose a nonnegative offset and a page size of 1–200.")
        clauses = []
        parameters: list[Any] = []
        if status:
            clauses.append("s.status=?")
            parameters.append(status)
        if release_id:
            clauses.append("t.game_id=?")
            parameters.append(release_id)
        if query:
            if not isinstance(query, str) or len(query) > 1000:
                raise ValueError("Image-content search must contain at most 1,000 characters.")
            escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            fields = (
                "g.title", "g.disc_serial", "t.pcsx2_filename", "t.folder",
                "c.name", "s.evidence_json", "s.details_json",
            )
            clauses.append("(" + " OR ".join(
                f"{field} LIKE ? ESCAPE '\\' COLLATE NOCASE" for field in fields
            ) + ")")
            parameters.extend([f"%{escaped}%"] * len(fields))
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        source = (
            "FROM texture_image_content_suggestions s "
            "JOIN textures t ON t.id=s.texture_id JOIN games g ON g.id=t.game_id "
            "JOIN categories c ON c.id=s.category_id"
        )
        count = self.connection.execute(
            f"SELECT COUNT(*) {source} {where}", parameters,
        ).fetchone()[0]
        rows = [
            {"texture_id": row["texture_id"], "id": row["texture_id"],
             "category_id": row["category_id"],
             "category_name": row["category_name"],
             "confidence": row["confidence"], "evidence": json.loads(row["evidence_json"]),
             "status": row["status"], **json.loads(row["details_json"]),
             "game_id": row["game_id"], "release_id": row["game_id"],
             "game": row["game"], "game_serial": row["game_serial"],
             "folder": row["folder"], "file_name": row["file_name"],
             "pcsx2_filename": row["file_name"], "path": row["path"],
             "local_path": row["path"]}
            for row in self.connection.execute(
                f"""SELECT s.*,c.name AS category_name,
                           t.game_id,g.title AS game,g.disc_serial AS game_serial,
                           t.folder,t.pcsx2_filename AS file_name,t.local_path AS path
                    {source} {where}
                    ORDER BY s.confidence DESC,s.texture_id,s.category_id LIMIT ? OFFSET ?""",
                (*parameters, limit, offset),
            )
        ]
        return {"rows": rows, "count": count, "offset": offset, "limit": limit}

    def review_image_content_suggestion(
        self, texture_id: str, category_id: str, *, status: str,
    ) -> bool:
        """Review the category only; folder entity/role details remain uncommitted evidence."""
        if status not in ("confirmed", "rejected"):
            raise ValueError("Image-content review must explicitly confirm or reject.")
        with self.transaction() as connection:
            row = connection.execute(
                """SELECT status FROM texture_image_content_suggestions
                   WHERE texture_id=? AND category_id=?""",
                (texture_id, category_id),
            ).fetchone()
            if row is None:
                raise ValueError("The selected image-content suggestion no longer exists.")
            confirmed = connection.execute(
                """SELECT 1 FROM texture_categories WHERE texture_id=? AND category_id=?
                   AND confirmation_status='confirmed'""",
                (texture_id, category_id),
            ).fetchone()
            if status == row["status"] and (status != "confirmed" or confirmed):
                return False
            if status == "rejected" and row["status"] == "confirmed" and confirmed:
                raise ValueError("Remove a confirmed category explicitly before rejecting it.")
            if status == "confirmed":
                if not self.image_content_suggestion_evidence_is_current(
                    texture_id, category_id,
                ):
                    raise ValueError(
                        "Current image evidence changed or is unavailable; regenerate "
                        "the suggestion before confirming it."
                    )
                if connection.execute(
                    """SELECT 1 FROM texture_categories WHERE texture_id=?
                       AND confirmation_status='confirmed' AND category_id!=? LIMIT 1""",
                    (texture_id, category_id),
                ).fetchone():
                    raise ValueError("Review existing confirmed categories before confirming.")
                self.set_texture_category(texture_id, category_id)
            details = json.loads(connection.execute(
                """SELECT details_json FROM texture_image_content_suggestions
                   WHERE texture_id=? AND category_id=?""",
                (texture_id, category_id),
            ).fetchone()["details_json"])
            if status == "rejected":
                rejected_signatures = set(
                    details.get("rejected_fingerprint_signatures", ())
                )
                if details.get("fingerprint_signature"):
                    rejected_signatures.add(details["fingerprint_signature"])
                details["rejected_fingerprint_signatures"] = sorted(
                    rejected_signatures,
                )
            connection.execute(
                """UPDATE texture_image_content_suggestions SET status=?
                   ,details_json=?
                   WHERE texture_id=? AND category_id=?""",
                (status, json.dumps(details), texture_id, category_id),
            )
            return True

    def assign_entity_category(self, entity_id: str, category_id: str) -> bool:
        with self.transaction() as connection:
            for table, identifier in (("entities", entity_id), ("categories", category_id)):
                if not connection.execute(
                    f"SELECT 1 FROM {table} WHERE id=?", (identifier,)
                ).fetchone():
                    raise ValueError(f"The selected {table[:-1]} no longer exists.")
            return connection.execute(
                "INSERT OR IGNORE INTO entity_categories(entity_id,category_id) VALUES(?,?)",
                (entity_id, category_id),
            ).rowcount > 0

    def remove_texture_category(self, texture_id: str, category_id: str) -> bool:
        with self.transaction() as connection:
            return connection.execute(
                "DELETE FROM texture_categories WHERE texture_id=? AND category_id=?",
                (texture_id, category_id),
            ).rowcount > 0

    def _refresh_entity_search(self, connection: sqlite3.Connection, entity_id: str) -> None:
        entity = connection.execute(
            """SELECT e.name,e.description,e.metadata_json,t.name AS type_name
               FROM entities e JOIN entity_types t ON t.id=e.entity_type_id
               WHERE e.id=?""",
            (entity_id,),
        ).fetchone()
        if entity is None:
            return
        aliases = [
            row["alias"] for row in connection.execute(
                "SELECT alias FROM entity_aliases WHERE entity_id=?", (entity_id,)
            )
        ]
        game_terms = [
            f"{row['title']} {row['disc_serial']} {row['region']}"
            for row in connection.execute(
                """SELECT g.title,g.disc_serial,g.region FROM entity_games eg
                   JOIN games g ON g.id=eg.game_id WHERE eg.entity_id=?""",
                (entity_id,),
            )
        ]
        try:
            metadata = json.loads(entity["metadata_json"])
        except (TypeError, ValueError):
            metadata = {}
        tags = metadata.get("tags", []) if isinstance(metadata, dict) else []
        tag_terms = [
            tag for tag in tags if isinstance(tag, str)
        ] if isinstance(tags, list) else []
        terms = {
            term.casefold() for term in TOKEN_RE.findall(
                " ".join((entity["name"], entity["description"], entity["type_name"],
                          *aliases, *game_terms, *tag_terms))
            )
        }
        connection.execute("DELETE FROM entity_search_terms WHERE entity_id=?", (entity_id,))
        connection.executemany(
            "INSERT INTO entity_search_terms(entity_id,term) VALUES(?,?)",
            ((entity_id, term) for term in terms),
        )

    def create_entity(
        self,
        name: str,
        entity_type: str = "Other",
        *,
        description: str = "",
        aliases: Iterable[str] = (),
        game_identity: tuple[str, str] | None = None,
        game_id: str | None = None,
        confirmation_status: str = "unverified",
        contributor_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        field_provenance: dict[str, Any] | None = None,
    ) -> str:
        clean_name = str(name).strip()
        clean_type = str(entity_type).strip()
        if not clean_name or not clean_type:
            raise ValueError("Entity names and types must not be blank.")
        if confirmation_status not in ("confirmed", "suggested", "unverified"):
            raise ValueError("Invalid entity confirmation status.")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("Entity metadata must be an object.")
        alias_values = list(dict.fromkeys(
            str(alias).strip() for alias in aliases if str(alias).strip()
        ))
        if game_id is not None and game_identity is not None:
            raise ValueError("Choose one exact game release for an entity.")
        if game_id is not None and not self.connection.execute(
            "SELECT 1 FROM games WHERE id=?", (game_id,)
        ).fetchone():
            raise ValueError("The selected game release is no longer in this catalog.")
        type_row = self.connection.execute(
            "SELECT id FROM entity_types WHERE name=? COLLATE NOCASE", (clean_type,)
        ).fetchone()
        if type_row is None:
            type_id = self.add_entity_type(clean_type)
        else:
            type_id = type_row["id"]
        game_ids: list[str] = []
        if game_identity is not None:
            clause, parameters = self._game_identity_where(game_identity)
            game_ids = [
                row["id"] for row in self.connection.execute(
                    f"SELECT g.id FROM games g WHERE {clause} ORDER BY g.id", parameters
                )
            ]
            if not game_ids:
                raise ValueError("The selected game is no longer in this catalog.")
        elif game_id is not None:
            game_ids = [game_id]
        if contributor_id and not self.connection.execute(
            "SELECT 1 FROM contributors WHERE id=?", (contributor_id,)
        ).fetchone():
            raise ValueError("Register the contributor before creating an entity.")
        entity_metadata = _portable(metadata or {})
        entity_metadata = self._update_entity_field_provenance(
            entity_metadata, clean_name, str(description).strip(), field_provenance
        )
        entity_id = uuid.uuid4().hex
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO entities(
                       id,entity_type_id,name,description,confirmation_status,
                       metadata_json,contributor_id
                   ) VALUES(?,?,?,?,?,?,?)""",
                (
                    entity_id, type_id, clean_name, str(description).strip(),
                    confirmation_status, _json(entity_metadata), contributor_id,
                ),
            )
            connection.executemany(
                "INSERT INTO entity_aliases(entity_id,alias,normalized_alias) VALUES(?,?,?)",
                ((entity_id, alias, alias.casefold()) for alias in alias_values),
            )
            connection.executemany(
                "INSERT INTO entity_games(entity_id,game_id) VALUES(?,?)",
                ((entity_id, game_id) for game_id in game_ids),
            )
            self._refresh_entity_search(connection, entity_id)
            self._record_entity_revision(
                connection, entity_id, {
                    "created": True, "name": clean_name, "entity_type": clean_type,
                    "description": str(description).strip(), "aliases": alias_values,
                }, contributor_id, confirmation_status,
            )
        return entity_id

    @staticmethod
    def _record_entity_revision(
        connection: sqlite3.Connection, entity_id: str, payload: dict[str, Any],
        contributor_id: str | None, confirmation_status: str,
    ) -> None:
        revision = connection.execute(
            "SELECT COALESCE(MAX(revision),0)+1 FROM entity_revisions WHERE entity_id=?",
            (entity_id,),
        ).fetchone()[0]
        connection.execute(
            """INSERT INTO entity_revisions(
                   entity_id,contributor_id,revision,payload_json,confirmation_status
               ) VALUES(?,?,?,?,?)""",
            (entity_id, contributor_id, revision, _json(_portable(payload)), confirmation_status),
        )

    @staticmethod
    def _update_entity_field_provenance(
        metadata: dict[str, Any],
        name: str,
        description: str,
        updates: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Apply explicit per-field status without deriving it from entity status."""
        if updates is not None and not isinstance(updates, dict):
            raise ValueError("Entity field provenance must be an object.")
        result = dict(metadata)
        existing = result.get("field_provenance")
        if existing is None:
            if "field_provenance" in result and updates is None:
                return result
            existing = {}
        elif not isinstance(existing, dict):
            if updates is None:
                return result
            raise ValueError("Entity field provenance must be an object.")
        else:
            existing = dict(existing)

        tags = result.get("tags", [])
        if "tags" in (updates or {}) and (
            not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags)
        ):
            raise ValueError("Tag provenance requires a list of string tags.")
        tag_values = set(tags) if isinstance(tags, list) else set()

        # Provenance carrying a value is tied to that value, and cannot silently
        # follow a later edit to a different name or description.
        for field, value in (("name", name), ("description", description)):
            entry = existing.get(field)
            if isinstance(entry, dict) and "value" in entry and entry["value"] != value:
                existing.pop(field)
        tag_entries = existing.get("tags")
        if isinstance(tag_entries, dict):
            existing["tags"] = {
                tag: entry for tag, entry in tag_entries.items() if tag in tag_values
            }

        def normalized_entry(value: Any, field_name: str, field_value: str) -> dict[str, Any]:
            if not isinstance(value, dict):
                raise ValueError(f"Provenance for {field_name} must be an object.")
            entry = dict(value)
            if entry.get("status") not in ("confirmed", "suggested", "unverified"):
                raise ValueError(f"Invalid provenance status for {field_name}.")
            confidence = entry.get("confidence")
            if confidence is not None and (
                isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not math.isfinite(confidence)
                or not 0 <= confidence <= 1
            ):
                raise ValueError(f"Invalid provenance confidence for {field_name}.")
            if "source" in entry and not isinstance(entry["source"], str):
                raise ValueError(f"Invalid provenance source for {field_name}.")
            entry["value"] = field_value
            return entry

        if updates is not None:
            unsupported = set(updates) - {"name", "description", "tags"}
            if unsupported:
                raise ValueError(
                    "Unsupported entity field provenance field: "
                    + ", ".join(sorted(map(str, unsupported)))
                )
            for field, field_value in (("name", name), ("description", description)):
                if field not in updates:
                    continue
                value = updates[field]
                if value is None:
                    existing.pop(field, None)
                else:
                    existing[field] = normalized_entry(value, field, field_value)
            if "tags" in updates:
                supplied_tags = updates["tags"]
                if not isinstance(supplied_tags, dict):
                    raise ValueError("Tag provenance must map tag names to provenance.")
                current_tags = existing.get("tags")
                if current_tags is None:
                    current_tags = {}
                elif not isinstance(current_tags, dict):
                    raise ValueError("Tag provenance must be an object.")
                else:
                    current_tags = dict(current_tags)
                for tag, value in supplied_tags.items():
                    if not isinstance(tag, str) or tag not in tag_values:
                        raise ValueError("Tag provenance must refer to a current tag.")
                    if value is None:
                        current_tags.pop(tag, None)
                    else:
                        current_tags[tag] = normalized_entry(value, f"tag {tag}", tag)
                existing["tags"] = current_tags

        if existing:
            result["field_provenance"] = existing
        elif "field_provenance" in result:
            result.pop("field_provenance")
        return result

    def update_entity(
        self, entity_id: str, *, name: str | None = None,
        description: str | None = None, aliases: Iterable[str] | None = None,
        entity_type: str | None = None, confirmation_status: str | None = None,
        contributor_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        field_provenance: dict[str, Any] | None = None,
    ) -> bool:
        current = self.get_entity(entity_id)
        if current is None:
            raise ValueError("The selected entity no longer exists.")
        updated = {
            "name": current["name"] if name is None else str(name).strip(),
            "description": current["description"] if description is None
                else str(description).strip(),
            "aliases": current["aliases"] if aliases is None else list(dict.fromkeys(
                str(alias).strip() for alias in aliases if str(alias).strip()
            )),
            "entity_type": current["entity_type"] if entity_type is None
                else str(entity_type).strip(),
            "confirmation_status": current["confirmation_status"]
                if confirmation_status is None else confirmation_status,
        }
        if not updated["name"] or not updated["entity_type"]:
            raise ValueError("Entity names and types must not be blank.")
        if updated["confirmation_status"] not in ("confirmed", "suggested", "unverified"):
            raise ValueError("Invalid entity confirmation status.")
        if contributor_id and not self.connection.execute(
            "SELECT 1 FROM contributors WHERE id=?", (contributor_id,)
        ).fetchone():
            raise ValueError("Register the contributor before editing an entity.")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("Entity metadata must be an object.")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("Entity metadata must be an object.")
        updated_metadata = dict(current["metadata"])
        if metadata is not None:
            updated_metadata.update(_portable(metadata))
        updated_metadata = self._update_entity_field_provenance(
            updated_metadata, updated["name"], updated["description"], field_provenance
        )
        if not isinstance(updated_metadata, dict):
            raise ValueError("Entity metadata must be an object.")
        updated["metadata"] = updated_metadata
        if all(updated[key] == current[key] for key in updated):
            return False
        type_row = self.connection.execute(
            "SELECT id FROM entity_types WHERE name=? COLLATE NOCASE",
            (updated["entity_type"],),
        ).fetchone()
        if type_row is None:
            type_id = self.add_entity_type(updated["entity_type"])
        else:
            type_id = type_row["id"]
        with self.transaction() as connection:
            connection.execute(
                """UPDATE entities SET name=?,description=?,entity_type_id=?,
                       confirmation_status=?,metadata_json=? WHERE id=?""",
                (updated["name"], updated["description"], type_id,
                 updated["confirmation_status"], _json(updated_metadata), entity_id),
            )
            connection.execute("DELETE FROM entity_aliases WHERE entity_id=?", (entity_id,))
            connection.executemany(
                "INSERT INTO entity_aliases(entity_id,alias,normalized_alias) VALUES(?,?,?)",
                ((entity_id, alias, alias.casefold()) for alias in updated["aliases"]),
            )
            self._refresh_entity_search(connection, entity_id)
            self._record_entity_revision(
                connection, entity_id,
                {"before": {key: current[key] for key in updated}, "after": updated},
                contributor_id, updated["confirmation_status"],
            )
        return True

    def set_entity_game_identity(
        self, entity_id: str, game_identity: tuple[str, str] | None
    ) -> bool:
        if self.get_entity(entity_id) is None:
            raise ValueError("The selected entity no longer exists.")
        game_ids: list[str] = []
        if game_identity is not None:
            clause, parameters = self._game_identity_where(game_identity)
            game_ids = [
                row["id"] for row in self.connection.execute(
                    f"SELECT id FROM games WHERE {clause} ORDER BY id", parameters
                )
            ]
            if not game_ids:
                raise ValueError("The selected game is no longer in this catalog.")
        old_ids = [
            row["game_id"] for row in self.connection.execute(
                "SELECT game_id FROM entity_games WHERE entity_id=? ORDER BY game_id",
                (entity_id,),
            )
        ]
        if old_ids == game_ids:
            return False
        with self.transaction() as connection:
            connection.execute("DELETE FROM entity_games WHERE entity_id=?", (entity_id,))
            connection.executemany(
                "INSERT INTO entity_games(entity_id,game_id) VALUES(?,?)",
                ((entity_id, game_id) for game_id in game_ids),
            )
            self._refresh_entity_search(connection, entity_id)
            self._record_entity_revision(
                connection, entity_id,
                {"game_ids_before": old_ids, "game_ids_after": game_ids},
                None, "confirmed",
            )
        return True

    def get_entity(
        self, entity_id: str, *, include_relationships: bool = True
    ) -> dict[str, Any] | None:
        row = self.connection.execute(
            """SELECT e.*,t.name AS entity_type,t.description AS entity_type_description
               FROM entities e JOIN entity_types t ON t.id=e.entity_type_id WHERE e.id=?""",
            (entity_id,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["metadata"] = json.loads(result.pop("metadata_json"))
        result["aliases"] = [
            item["alias"] for item in self.connection.execute(
                "SELECT alias FROM entity_aliases WHERE entity_id=? "
                "ORDER BY normalized_alias", (entity_id,)
            )
        ]
        result["games"] = [
            dict(item) for item in self.connection.execute(
                """SELECT g.id,g.title,g.disc_serial,g.executable_crc,g.region,g.revision
                   FROM entity_games eg JOIN games g ON g.id=eg.game_id
                   WHERE eg.entity_id=? ORDER BY g.title COLLATE NOCASE,g.region""",
                (entity_id,),
            )
        ]
        result["categories"] = [
            dict(item) for item in self.connection.execute(
                """SELECT c.id,c.name,c.parent_id,ec.entity_id
                   FROM entity_categories ec JOIN categories c ON c.id=ec.category_id
                   WHERE ec.entity_id=? ORDER BY c.name COLLATE NOCASE""",
                (entity_id,),
            )
        ]
        result["relationships"] = [
            dict(item) for item in self.connection.execute(
                """SELECT * FROM (
                       SELECT r.target_entity_id AS entity_id,r.relation_type,e.name,
                              t.hierarchical
                       FROM entity_relationships r JOIN entities e ON e.id=r.target_entity_id
                       JOIN entity_relation_types t ON t.name=r.relation_type
                       WHERE r.source_entity_id=?
                       UNION ALL
                       SELECT r.source_entity_id AS entity_id,r.relation_type,e.name,
                              t.hierarchical
                       FROM entity_relationships r JOIN entities e ON e.id=r.source_entity_id
                       JOIN entity_relation_types t ON t.name=r.relation_type
                       WHERE r.target_entity_id=?
                   ) ORDER BY name COLLATE NOCASE""",
                (entity_id, entity_id),
            )
        ] if include_relationships else []
        return result

    def search_entities(
        self, query: str = "", *, game_identity: tuple[str, str] | None = None,
        release_id: str | None = None, entity_type: str | None = None,
        category_id: str | None = None,
        limit: int = 100, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        if limit < 1 or offset < 0:
            raise ValueError("limit must be positive and offset must be non-negative.")
        clauses: list[str] = []
        parameters: list[Any] = []
        terms = list(dict.fromkeys(
            term.casefold() for term in TOKEN_RE.findall(str(query))
        ))
        if terms:
            for term in terms:
                clauses.append(
                    """(EXISTS(
                           SELECT 1 FROM entity_search_terms es
                           WHERE es.entity_id=e.id AND es.term LIKE ?
                       ) OR EXISTS(
                           SELECT 1 FROM entity_categories ec
                           JOIN categories c ON c.id=ec.category_id
                           WHERE ec.entity_id=e.id AND c.name LIKE ?
                       ))"""
                )
                parameters.extend((term + "%", f"%{term}%"))
        if entity_type:
            clauses.append("et.name=? COLLATE NOCASE")
            parameters.append(entity_type)
        if category_id:
            clauses.append(
                """EXISTS(
                       SELECT 1 FROM entity_categories ec WHERE ec.entity_id=e.id
                         AND ec.category_id IN (
                             WITH RECURSIVE descendants(id) AS (
                                 SELECT ? UNION SELECT c.id FROM categories c
                                 JOIN descendants d ON c.parent_id=d.id
                             ) SELECT id FROM descendants
                         )
                   )"""
            )
            parameters.append(category_id)
        if game_identity:
            game_clause, game_parameters = self._game_identity_where(game_identity)
            clauses.append(
                f"""EXISTS(SELECT 1 FROM entity_games eg JOIN games g ON g.id=eg.game_id
                           WHERE eg.entity_id=e.id AND {game_clause})"""
            )
            parameters.extend(game_parameters)
        if release_id:
            clauses.append(
                "EXISTS(SELECT 1 FROM entity_games eg WHERE eg.entity_id=e.id AND eg.game_id=?)"
            )
            parameters.append(release_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        total = self.connection.execute(
            f"""SELECT COUNT(*) FROM entities e
                JOIN entity_types et ON et.id=e.entity_type_id{where}""",
            parameters,
        ).fetchone()[0]
        rows = self.connection.execute(
            f"""SELECT e.id,e.name,e.description,e.confirmation_status,
                       et.name AS entity_type
                FROM entities e JOIN entity_types et ON et.id=e.entity_type_id{where}
                ORDER BY CASE WHEN lower(e.name)=lower(?) THEN 0
                              WHEN EXISTS(SELECT 1 FROM entity_aliases a
                                          WHERE a.entity_id=e.id
                                            AND a.normalized_alias=lower(?)) THEN 1 ELSE 2 END,
                         e.name COLLATE NOCASE,e.id
                LIMIT ? OFFSET ?""",
            [*parameters, query.strip(), query.strip().casefold(), limit, offset],
        )
        results = [dict(row) for row in rows]
        aliases_by_entity: dict[str, list[str]] = {}
        texture_counts: dict[str, int] = {}
        entity_ids = [result["id"] for result in results]
        for start in range(0, len(entity_ids), 500):
            batch = entity_ids[start:start + 500]
            placeholders = ",".join("?" for _ in batch)
            for alias in self.connection.execute(
                f"""SELECT entity_id,alias FROM entity_aliases
                    WHERE entity_id IN ({placeholders})
                    ORDER BY entity_id,normalized_alias""",
                batch,
            ):
                aliases_by_entity.setdefault(alias["entity_id"], []).append(alias["alias"])
            for count in self.connection.execute(
                f"""SELECT entity_id,COUNT(DISTINCT texture_id) AS texture_count
                    FROM texture_entity_associations
                    WHERE entity_id IN ({placeholders})
                    GROUP BY entity_id""",
                batch,
            ):
                texture_counts[count["entity_id"]] = count["texture_count"]
        for result in results:
            result["aliases"] = aliases_by_entity.get(result["id"], [])
            result["texture_count"] = texture_counts.get(result["id"], 0)
        return results, total

    def game_release_choices(
        self, game_identity: tuple[str, str] | None = None,
    ) -> list[dict[str, str]]:
        """Return release identities and display labels for the game-library filter."""
        where = ""
        parameters: tuple[str, ...] = ()
        if game_identity is not None:
            clause, parameters = self._game_identity_where(game_identity)
            where = " WHERE " + clause
        rows = self.connection.execute(
            """SELECT g.id,g.title,g.disc_serial,g.region,g.revision,g.executable_crc
               FROM games g""" + where +
            " ORDER BY g.title COLLATE NOCASE,g.disc_serial COLLATE NOCASE,"
            "g.region COLLATE NOCASE,g.revision COLLATE NOCASE,g.executable_crc COLLATE NOCASE",
            parameters,
        )
        return [
            {
                "id": row["id"],
                "title": row["title"],
                "disc_serial": row["disc_serial"],
                "region": row["region"],
                "revision": row["revision"],
                "executable_crc": row["executable_crc"],
                "label": " · ".join(
                    value for value in (
                        row["title"],
                        row["disc_serial"],
                        row["region"],
                        f"Rev {row['revision']}" if row["revision"] else "",
                        f"CRC {row['executable_crc']}" if row["executable_crc"] else "",
                    ) if value
                ),
            }
            for row in rows
        ]

    def _universal_texture_page(
        self, query: str, *, game_identity: tuple[str, str] | None,
        release_id: str | None, limit: int, offset: int,
    ) -> tuple[list[dict[str, Any]], int]:
        terms = list(dict.fromkeys(
            term.casefold() for term in TOKEN_RE.findall(str(query))
        ))
        clauses: list[str] = []
        term_clauses: list[str] = []
        term_parameters: list[Any] = []
        for term in terms:
            pattern = f"%{term}%"
            term_clauses.append(
                """t.id IN (
                       SELECT texture_id FROM search_terms WHERE term LIKE ?
                       UNION
                       SELECT tc.texture_id FROM texture_categories tc
                       JOIN categories c ON c.id=tc.category_id WHERE c.name LIKE ?
                       UNION
                       SELECT a.texture_id FROM texture_entity_associations a
                       JOIN texture_roles r ON r.id=a.role_id
                       WHERE r.name LIKE ? OR a.usage_context LIKE ?
                   )"""
            )
            term_parameters.extend((term + "%", pattern, pattern, pattern))

        exact = str(query).strip()
        exact_clause = ""
        if exact:
            exact_clause = """(
                t.pcsx2_identifier=? COLLATE NOCASE
                OR t.pcsx2_filename=? COLLATE NOCASE
                OR t.file_sha256=? COLLATE NOCASE
                OR t.decoded_pixel_hash=? COLLATE NOCASE
                OR EXISTS(SELECT 1 FROM texture_hashes h
                          WHERE h.texture_id=t.id AND h.value=? COLLATE NOCASE)
            )"""
            exact_parameters = (exact, exact, exact, exact, exact)
            if term_clauses:
                clauses.append(
                    "(" + " AND ".join(term_clauses) + " OR " + exact_clause + ")"
                )
                parameters = [*term_parameters, *exact_parameters]
            else:
                clauses.append(exact_clause)
                parameters = list(exact_parameters)
        else:
            clauses.extend(term_clauses)
            parameters = list(term_parameters)

        if game_identity is not None:
            game_clause, game_parameters = self._game_identity_where(game_identity)
            clauses.append(game_clause)
            parameters.extend(game_parameters)
        if release_id:
            clauses.append("g.id=?")
            parameters.append(release_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        count = self.connection.execute(
            "SELECT COUNT(*) FROM textures t JOIN games g ON g.id=t.game_id" + where,
            parameters,
        ).fetchone()[0]
        priority = f"CASE WHEN {exact_clause} THEN 0 ELSE 1 END," if exact else ""
        page_parameters = list(parameters)
        if exact:
            page_parameters.extend((exact, exact, exact, exact, exact))
        page_parameters.extend((limit, offset))
        rows = self.connection.execute(
            f"""SELECT t.*,g.id AS game_id,g.title AS game,g.disc_serial AS game_serial,
                       g.executable_crc,g.region,g.revision,
                       ({documentation_status_sql("t")}) AS documentation_status
                FROM textures t JOIN games g ON g.id=t.game_id{where}
                ORDER BY {priority}g.title COLLATE NOCASE,t.pcsx2_filename COLLATE NOCASE,t.id
                LIMIT ? OFFSET ?""",
            page_parameters,
        )
        return [
            {**self._row_to_record(row), "game_id": row["game_id"]}
            for row in rows
        ], count

    def _game_search_clauses(
        self,
        query: str,
        game_identity: tuple[str, str] | None,
        release_id: str | None,
    ) -> tuple[list[str], list[Any], str]:
        terms = list(dict.fromkeys(
            term.casefold() for term in TOKEN_RE.findall(str(query))
        ))
        token_clauses: list[str] = []
        parameters: list[Any] = []
        for term in terms:
            pattern = f"%{term}%"
            token_clauses.append(
                """(g.title LIKE ? COLLATE NOCASE
                   OR g.disc_serial LIKE ? COLLATE NOCASE
                   OR g.executable_crc LIKE ? COLLATE NOCASE
                   OR g.region LIKE ? COLLATE NOCASE
                   OR g.revision LIKE ? COLLATE NOCASE
                   OR EXISTS(SELECT 1 FROM game_titles gt
                             WHERE gt.game_id=g.id
                               AND gt.normalized_title LIKE ? COLLATE NOCASE))"""
            )
            parameters.extend((pattern,) * 6)
        normalized_serial = re.sub(r"[\s_.-]", "", str(query)).upper()
        serial_match = bool(re.fullmatch(r"[A-Z]{2,5}\d{5}", normalized_serial))
        game_search = " AND ".join(token_clauses)
        if serial_match:
            serial_clause = "upper(replace(g.disc_serial,'-',''))=?"
            game_search = (
                f"({game_search} OR {serial_clause})" if game_search else serial_clause
            )
            parameters.append(normalized_serial)
        clauses = [game_search] if game_search else []
        if game_identity is not None:
            clause, values = self._game_identity_where(game_identity)
            clauses.append(clause)
            parameters.extend(values)
        if release_id:
            clauses.append("g.id=?")
            parameters.append(release_id)
        return clauses, parameters, str(query).strip()

    def universal_search(
        self, query: str = "", *, result_type: str = "All results",
        game_identity: tuple[str, str] | None = None, release_id: str | None = None,
        limit: int = 25, offset: int = 0,
    ) -> dict[str, dict[str, Any]]:
        """Search games, entities, and textures in bounded SQLite pages."""
        if limit < 1 or offset < 0:
            raise ValueError("limit must be positive and offset must be non-negative.")
        types = {
            "All results": ("Games", "Entities", "Textures"),
            "Games": ("Games",),
            "Entities": ("Entities",),
            "Textures": ("Textures",),
        }
        try:
            selected = types[result_type]
        except KeyError as error:
            raise ValueError("Unknown universal search result type.") from error
        results: dict[str, dict[str, Any]] = {}
        if "Games" in selected:
            game_clauses, game_parameters, exact = self._game_search_clauses(
                query, game_identity, release_id,
            )
            game_where = " WHERE " + " AND ".join(game_clauses) if game_clauses else ""
            total = self.connection.execute(
                "SELECT COUNT(*) FROM games g" + game_where, game_parameters
            ).fetchone()[0]
            ordering = (
                "CASE WHEN g.title=? COLLATE NOCASE THEN 0 "
                "WHEN EXISTS(SELECT 1 FROM game_titles gt WHERE gt.game_id=g.id "
                "AND gt.normalized_title=? COLLATE NOCASE) THEN 1 ELSE 2 END,"
                if exact else ""
            )
            page_parameters = list(game_parameters)
            if exact:
                page_parameters.extend((exact, exact.casefold()))
            page_parameters.extend((limit, offset))
            rows = self.connection.execute(
                f"""SELECT g.id,g.title,g.disc_serial,g.executable_crc,g.region,g.revision,
                           (SELECT COUNT(*) FROM textures t WHERE t.game_id=g.id) AS texture_count
                    FROM games g{game_where}
                    ORDER BY {ordering}g.title COLLATE NOCASE,g.disc_serial COLLATE NOCASE,
                             g.region COLLATE NOCASE,g.revision COLLATE NOCASE,g.id
                    LIMIT ? OFFSET ?""",
                page_parameters,
            )
            results["Games"] = {"items": [dict(row) for row in rows], "total": total}
        if "Entities" in selected:
            rows, total = self.search_entities(
                query, game_identity=game_identity, release_id=release_id,
                limit=limit, offset=offset,
            )
            for entity in rows:
                entity["games"] = [
                    dict(row) for row in self.connection.execute(
                        """SELECT g.id,g.title,g.disc_serial,g.region,g.revision
                           FROM entity_games eg JOIN games g ON g.id=eg.game_id
                           WHERE eg.entity_id=?
                           ORDER BY g.title COLLATE NOCASE,g.region COLLATE NOCASE""",
                        (entity["id"],),
                    )
                ]
            results["Entities"] = {"items": rows, "total": total}
        if "Textures" in selected:
            rows, total = self._universal_texture_page(
                query, game_identity=game_identity, release_id=release_id,
                limit=limit, offset=offset,
            )
            results["Textures"] = {"items": rows, "total": total}
        return results

    def game_library_page(
        self,
        query: str = "",
        *,
        game_identity: tuple[str, str] | None = None,
        release_id: str | None = None,
        documentation_filter: str = "All games",
        favorite_ids: Iterable[str] = (),
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return a filtered game-library page with per-release coverage in SQL."""
        if limit < 1 or offset < 0:
            raise ValueError("limit must be positive and offset must be non-negative.")
        if documentation_filter not in {
            "All games", "Needs documentation", "No documentation",
            "Fully documented", *DOCUMENTATION_STATUSES,
        }:
            raise ValueError("Unknown game documentation filter.")
        clauses, parameters, _exact = self._game_search_clauses(
            query, game_identity, release_id,
        )
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        having = {
            "All games": "",
            "Needs documentation": " HAVING confirmed_count<texture_count",
            "No documentation": " HAVING documented_count=0",
            "Fully documented": " HAVING confirmed_count=texture_count",
            "Confirmed": " HAVING confirmed_count>0",
            "Suggested": " HAVING suggested_count>0",
            "Partially documented": " HAVING partial_count>0",
            "Undocumented": " HAVING undocumented_count>0",
        }[documentation_filter]
        status_sql = documentation_status_sql("t")
        selected_games = f"""SELECT g.id,g.title,g.disc_serial,g.executable_crc,
                                    g.region,g.revision,COUNT(t.id) AS texture_count,
                                    COALESCE(SUM(CASE WHEN t.id IS NOT NULL
                                      AND ({status_sql})='Confirmed'
                                      THEN 1 ELSE 0 END),0) AS confirmed_count,
                                    COALESCE(SUM(CASE WHEN t.id IS NOT NULL
                                      AND ({status_sql})='Suggested'
                                      THEN 1 ELSE 0 END),0) AS suggested_count,
                                    COALESCE(SUM(CASE WHEN t.id IS NOT NULL
                                      AND ({status_sql})='Partially documented'
                                      THEN 1 ELSE 0 END),0) AS partial_count,
                                    COALESCE(SUM(CASE WHEN t.id IS NOT NULL
                                      AND ({status_sql})='Undocumented'
                                      THEN 1 ELSE 0 END),0) AS undocumented_count,
                                    COALESCE(SUM(CASE WHEN t.id IS NOT NULL
                                      AND ({status_sql}) IN
                                          ('Confirmed','Partially documented')
                                      THEN 1 ELSE 0 END),0) AS documented_count,
                                    COALESCE(SUM(CASE
                                      WHEN catalog_file_available(t.local_path)
                                      THEN 1 ELSE 0 END),0) AS local_texture_count
                             FROM games g LEFT JOIN textures t ON t.game_id=g.id
                             {where}
                             GROUP BY g.id{having}"""
        total = self.connection.execute(
            f"SELECT COUNT(*) FROM ({selected_games})", parameters,
        ).fetchone()[0]
        favorite_json = json.dumps(sorted(set(map(str, favorite_ids))))
        rows = self.connection.execute(
            f"""SELECT * FROM ({selected_games}) AS selected_games
                ORDER BY CASE WHEN EXISTS(
                             SELECT 1 FROM json_each(?) favorite
                             WHERE favorite.value=selected_games.id
                         ) THEN 0 ELSE 1 END,
                         selected_games.title COLLATE NOCASE,
                         selected_games.disc_serial COLLATE NOCASE,
                         selected_games.region COLLATE NOCASE,
                         selected_games.revision COLLATE NOCASE,
                         selected_games.id
                LIMIT ? OFFSET ?""",
            (*parameters, favorite_json, limit, offset),
        )
        return [dict(row) for row in rows], total

    def related_entities_page(
        self, entity_id: str, *, limit: int = 50, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        if limit < 1 or offset < 0:
            raise ValueError("limit must be positive and offset must be non-negative.")
        related_sql = """SELECT r.target_entity_id AS entity_id,r.relation_type,e.name,
                                'outgoing' AS direction
                         FROM entity_relationships r JOIN entities e ON e.id=r.target_entity_id
                         WHERE r.source_entity_id=?
                         UNION ALL
                         SELECT r.source_entity_id AS entity_id,r.relation_type,e.name,
                                'incoming' AS direction
                         FROM entity_relationships r JOIN entities e ON e.id=r.source_entity_id
                         WHERE r.target_entity_id=?"""
        parameters = (entity_id, entity_id)
        total = self.connection.execute(
            f"SELECT COUNT(*) FROM ({related_sql})", parameters
        ).fetchone()[0]
        rows = self.connection.execute(
            f"""SELECT * FROM ({related_sql})
                ORDER BY name COLLATE NOCASE,entity_id,relation_type,direction
                LIMIT ? OFFSET ?""",
            (*parameters, limit, offset),
        )
        return [dict(row) for row in rows], total

    def game_identity_page(
        self, *, game_identity: tuple[str, str] | None = None,
        limit: int = 50, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return a bounded page of game identities with release and texture counts."""
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Game identity pages must contain 1–100 rows.")
        where = ""
        parameters: tuple[str, ...] = ()
        if game_identity is not None:
            clause, parameters = self._game_identity_where(game_identity)
            where = " WHERE " + clause
        identities = """SELECT
                            CASE WHEN g.disc_serial!='' THEN 'serial' ELSE 'name' END
                                AS identity_kind,
                            CASE WHEN g.disc_serial!='' THEN g.disc_serial ELSE g.title END
                                AS identity_value,
                            COALESCE(
                                MIN(CASE WHEN g.disc_serial!=''
                                           AND lower(g.title) NOT IN
                                               ('unassigned',lower(g.disc_serial))
                                         THEN g.title END),
                                MIN(g.title)
                            ) AS title,
                            MIN(g.disc_serial) AS disc_serial,
                            COUNT(DISTINCT g.id) AS release_count,
                            COUNT(t.id) AS texture_count
                         FROM games g LEFT JOIN textures t ON t.game_id=g.id""" + where + """
                         GROUP BY identity_kind,identity_value"""
        total = int(self.connection.execute(
            f"SELECT COUNT(*) FROM ({identities})", parameters,
        ).fetchone()[0])
        rows = self.connection.execute(
            f"""SELECT * FROM ({identities})
                ORDER BY title COLLATE NOCASE,identity_kind,identity_value
                LIMIT ? OFFSET ?""",
            (*parameters, limit, offset),
        )
        return [dict(row) for row in rows], total

    def encyclopedia_representative_texture(
        self, release_id: str, *, category_id: str | None = None,
        entity_id: str | None = None,
    ) -> dict[str, str] | None:
        """Find a local example in one release, including hierarchical descendants.

        This is a bounded best-effort preview, not a persisted classification or
        an exhaustive search for every locally available image.
        """
        if not release_id or bool(category_id) == bool(entity_id):
            raise ValueError("Choose a release and exactly one category or entity.")
        if category_id:
            scope = """category_scope(id) AS (
                           SELECT id FROM categories WHERE id=?
                           UNION
                           SELECT c.id FROM categories c
                           JOIN category_scope p ON c.parent_id=p.id
                           LIMIT 1000
                       ),
                       entity_scope(id) AS (
                           SELECT ec.entity_id FROM entity_games eg
                           JOIN entity_categories ec ON ec.entity_id=eg.entity_id
                           JOIN category_scope c ON c.id=ec.category_id
                           WHERE eg.game_id=?
                           UNION
                           SELECT r.source_entity_id FROM entity_relationships r
                           JOIN entity_scope p ON p.id=r.target_entity_id
                           JOIN entity_relation_types rt
                             ON rt.name=r.relation_type AND rt.hierarchical=1
                           JOIN entity_games eg ON eg.entity_id=r.source_entity_id
                             AND eg.game_id=?
                           LIMIT 1000
                       )"""
            parameters: tuple[Any, ...] = (category_id, release_id, release_id)
            direct = """SELECT t.id,t.local_path FROM category_scope c
                        JOIN texture_categories tc ON tc.category_id=c.id
                        JOIN textures t ON t.id=tc.texture_id
                        WHERE t.game_id=? AND t.local_path!=''
                        LIMIT 32"""
        else:
            scope = """entity_scope(id) AS (
                           SELECT id FROM entities WHERE id=?
                           UNION
                           SELECT r.source_entity_id FROM entity_relationships r
                           JOIN entity_scope p ON p.id=r.target_entity_id
                           JOIN entity_relation_types rt
                             ON rt.name=r.relation_type AND rt.hierarchical=1
                           JOIN entity_games eg ON eg.entity_id=r.source_entity_id
                             AND eg.game_id=?
                           LIMIT 1000
                       )"""
            parameters = (entity_id, release_id)
            direct = ""
        associated = """SELECT t.id,t.local_path FROM entity_scope e
                        JOIN texture_entity_associations a ON a.entity_id=e.id
                        JOIN textures t ON t.id=a.texture_id
                        WHERE t.game_id=? AND t.local_path!=''
                        LIMIT 32"""
        for query in filter(None, (direct, associated)):
            rows = self.connection.execute(
                f"WITH RECURSIVE {scope} {query}", (*parameters, release_id),
            )
            for row in rows:
                if self._file_available(row["local_path"]):
                    return {"id": row["id"], "local_path": row["local_path"]}
        return None

    def encyclopedia_entity_card_examples(
        self, entity_ids: Iterable[str], *, release_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return one available, release-scoped local example for each bounded entity page."""
        if isinstance(entity_ids, (str, bytes)):
            raise ValueError("Choose a bounded page of entity IDs.")
        identifiers = tuple(dict.fromkeys(entity_ids))
        if len(identifiers) > 100 or any(
            not isinstance(identifier, str) or not identifier
            for identifier in identifiers
        ):
            raise ValueError("Entity card pages must contain at most 100 valid IDs.")
        if release_id is not None and (
            not isinstance(release_id, str) or not release_id
            or not self.connection.execute(
                "SELECT 1 FROM games WHERE id=?", (release_id,)
            ).fetchone()
        ):
            raise ValueError("Choose a valid game release for entity cards.")
        if not identifiers:
            return []
        requested = ",".join("(?)" for _ in identifiers)
        rows = self.connection.execute(
            f"""WITH RECURSIVE requested(id) AS (VALUES {requested}),
                    entity_scope(root_id,id) AS (
                        SELECT id,id FROM requested
                        UNION
                        SELECT scope.root_id,r.source_entity_id
                        FROM entity_scope scope
                        JOIN entity_relationships r
                          ON r.target_entity_id=scope.id
                        JOIN entity_relation_types rt
                          ON rt.name=r.relation_type AND rt.hierarchical=1
                    ),
                    entity_counts AS (
                        SELECT scope.root_id,COUNT(DISTINCT a.texture_id) AS texture_count,
                               COUNT(DISTINCT CASE
                                   WHEN a.confirmation_status='confirmed'
                                   THEN a.texture_id END
                               ) AS confirmed_association_count
                        FROM entity_scope scope
                        JOIN texture_entity_associations a ON a.entity_id=scope.id
                        JOIN textures t ON t.id=a.texture_id
                        WHERE (? IS NULL OR t.game_id=?)
                        GROUP BY scope.root_id
                    ),
                    ranked AS (
                        SELECT scope.root_id,t.id AS texture_id,t.local_path,
                               t.pcsx2_filename,t.description,t.metadata_json,
                               t.source_kind,t.width,t.height,t.alpha,
                               g.title AS game,g.disc_serial AS game_serial,
                               g.region,g.revision,
                               ROW_NUMBER() OVER (
                                   PARTITION BY scope.root_id
                                   ORDER BY (scope.id=scope.root_id) DESC,
                                            (a.confirmation_status='confirmed') DESC,
                                            g.title COLLATE NOCASE,g.disc_serial,
                                            g.executable_crc,g.region,g.revision,
                                            t.pcsx2_filename COLLATE NOCASE,t.id
                               ) AS example_rank
                        FROM entity_scope scope
                        JOIN texture_entity_associations a ON a.entity_id=scope.id
                        JOIN textures t ON t.id=a.texture_id
                        JOIN games g ON g.id=t.game_id
                        WHERE t.local_path!=''
                          AND catalog_file_available(t.local_path)=1
                          AND (? IS NULL OR t.game_id=?)
                          AND (? IS NULL OR EXISTS(
                              SELECT 1 FROM entity_games eg
                              WHERE eg.entity_id=scope.root_id AND eg.game_id=?
                          ))
                    )
                SELECT e.id,e.name AS entity_name,et.name AS entity_type,
                       e.confirmation_status,
                       COALESCE(entity_counts.texture_count,0) AS texture_count,
                       COALESCE(entity_counts.confirmed_association_count,0)
                           AS confirmed_association_count,
                       ranked.texture_id AS representative_texture_id,
                       ranked.local_path AS path,
                       ranked.pcsx2_filename AS file_name,
                       ranked.description,ranked.metadata_json,
                       ranked.source_kind,ranked.width,ranked.height,ranked.alpha,
                       ranked.game,ranked.game_serial,ranked.region,ranked.revision,
                       (SELECT COUNT(*) FROM texture_file_versions v
                        WHERE v.texture_id=ranked.texture_id) AS local_version_count,
                       (SELECT COUNT(*) FROM texture_file_versions v
                        WHERE v.texture_id=ranked.texture_id
                          AND v.classification='original') AS original_version_count,
                       (SELECT COUNT(*) FROM texture_file_versions v
                        WHERE v.texture_id=ranked.texture_id
                          AND v.classification='replacement') AS replacement_version_count,
                       (SELECT COUNT(DISTINCT a.entity_id)
                        FROM texture_entity_associations a
                        JOIN entities lod ON lod.id=a.entity_id
                        JOIN entity_types lt ON lt.id=lod.entity_type_id
                        WHERE a.texture_id=ranked.texture_id
                          AND lt.name='LOD family' COLLATE NOCASE
                       ) AS lod_family_count
                FROM requested
                JOIN entities e ON e.id=requested.id
                JOIN entity_types et ON et.id=e.entity_type_id
                LEFT JOIN entity_counts ON entity_counts.root_id=e.id
                LEFT JOIN ranked ON ranked.root_id=e.id AND ranked.example_rank=1
                ORDER BY e.name COLLATE NOCASE,e.id""",
            (
                *identifiers,
                release_id, release_id,
                release_id, release_id, release_id, release_id,
            ),
        )
        results = []
        for raw in rows:
            row = dict(raw)
            row["id"] = row["entity_id"] = row.pop("id")
            row["metadata"] = json.loads(row.pop("metadata_json") or "{}")
            row["file_name"] = row.get("file_name") or ""
            row["path"] = row.get("path") or ""
            row["local_version_count"] = int(row.get("local_version_count") or 0)
            row["original_version_count"] = int(
                row.get("original_version_count") or 0
            )
            row["replacement_version_count"] = int(
                row.get("replacement_version_count") or 0
            )
            row["lod_family_count"] = int(row.get("lod_family_count") or 0)
            results.append(row)
        return results

    def encyclopedia_categories_page(
        self, release_id: str, *, parent_category_id: str | None = None,
        limit: int = 50, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Page category branches used by entities or textures in one release."""
        if not isinstance(release_id, str) or not release_id:
            raise ValueError("Choose a game release before browsing categories.")
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Category pages must contain 1–100 rows.")
        category_tree = """WITH RECURSIVE used_categories(id) AS (
                               SELECT ec.category_id
                               FROM entity_categories ec
                               JOIN entity_games eg ON eg.entity_id=ec.entity_id
                               WHERE eg.game_id=?
                               UNION
                               SELECT tc.category_id
                               FROM texture_categories tc
                               JOIN textures t ON t.id=tc.texture_id
                               WHERE t.game_id=?
                           ),
                           relevant_categories(id) AS (
                               SELECT id FROM used_categories
                               UNION
                               SELECT c.parent_id
                               FROM categories c
                               JOIN relevant_categories rc ON rc.id=c.id
                               WHERE c.parent_id IS NOT NULL
                           )"""
        parent_clause = "c.parent_id IS ?" if parent_category_id is None else "c.parent_id=?"
        parameters: list[Any] = [release_id, release_id]
        parameters.append(parent_category_id)
        total = int(self.connection.execute(
            f"""{category_tree}
                SELECT COUNT(*) FROM categories c
                JOIN relevant_categories rc ON rc.id=c.id
                WHERE {parent_clause}""",
            parameters,
        ).fetchone()[0])
        rows = self.connection.execute(
            f"""{category_tree}
                SELECT c.id,c.name,c.parent_id,
                       (SELECT COUNT(DISTINCT ec.entity_id)
                        FROM entity_categories ec
                        JOIN entity_games eg ON eg.entity_id=ec.entity_id
                        WHERE ec.category_id=c.id AND eg.game_id=?) AS entity_count,
                       (SELECT COUNT(DISTINCT tc.texture_id)
                        FROM texture_categories tc
                        JOIN textures t ON t.id=tc.texture_id
                        WHERE tc.category_id=c.id AND t.game_id=?) AS texture_count,
                       (SELECT COUNT(*) FROM categories child
                        JOIN relevant_categories child_relevant ON child_relevant.id=child.id
                        WHERE child.parent_id=c.id) AS child_count
                FROM categories c
                JOIN relevant_categories rc ON rc.id=c.id
                WHERE {parent_clause}
                ORDER BY c.name COLLATE NOCASE,c.id
                LIMIT ? OFFSET ?""",
            (release_id, release_id, release_id, release_id,
             parent_category_id, limit, offset),
        )
        return [dict(row) for row in rows], total

    def encyclopedia_category_card_examples(
        self, release_id: str, *, parent_category_id: str | None = None,
        limit: int = 50, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return one local representative and collection counts for a category page."""
        categories, total = self.encyclopedia_categories_page(
            release_id, parent_category_id=parent_category_id,
            limit=limit, offset=offset,
        )
        cards: list[dict[str, Any]] = []
        for category in categories:
            example = self.encyclopedia_representative_texture(
                release_id, category_id=category["id"],
            )
            cards.append({
                "id": category["id"],
                "category_id": category["id"],
                "category_card": True,
                "entity_name": category["name"],
                "entity_type": "Category",
                "release_id": release_id,
                "texture_count": int(category["texture_count"]),
                "category_entity_count": int(category["entity_count"]),
                "child_count": int(category["child_count"]),
                "representative_texture_id": (
                    example["id"] if example is not None else None
                ),
                "path": example["local_path"] if example is not None else "",
                "file_name": (
                    example.get("file_name", "") if example is not None else ""
                ),
                "game": "",
                "game_serial": "",
                "source_kind": "",
                "local_version_count": 0,
                "original_version_count": 0,
                "replacement_version_count": 0,
                "lod_family_count": 0,
                "metadata": {},
                "width": None,
                "height": None,
                "alpha": None,
            })
            if example is not None:
                record = self.get_texture(example["id"])
                if record is not None:
                    cards[-1].update({
                        "file_name": record.get("file_name") or "",
                        "game": record.get("game") or "",
                        "game_serial": record.get("game_serial") or "",
                        "source_kind": record.get("source_kind") or "",
                        "width": record.get("width"),
                        "height": record.get("height"),
                        "alpha": record.get("alpha"),
                    })
        return cards, total

    def encyclopedia_entity_roots_page(
        self, release_id: str, *, category_id: str | None = None,
        limit: int = 50, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Page top-level release entities, optionally within a category subtree."""
        if not isinstance(release_id, str) or not release_id:
            raise ValueError("Choose a game release before browsing entities.")
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Entity pages must contain 1–100 rows.")
        if category_id:
            category_cte = """WITH RECURSIVE category_scope(id) AS (
                                  SELECT id FROM categories WHERE id=?
                                  UNION
                                  SELECT c.id FROM categories c
                                  JOIN category_scope parent ON c.parent_id=parent.id
                              ),
                              scoped_entities AS (
                                  SELECT e.id,e.name,et.name AS entity_type,
                                         e.confirmation_status
                                  FROM entities e
                                  JOIN entity_types et ON et.id=e.entity_type_id
                                  JOIN entity_games eg ON eg.entity_id=e.id
                                  WHERE eg.game_id=?
                                    AND EXISTS(
                                      SELECT 1 FROM entity_categories ec
                                      JOIN category_scope cs ON cs.id=ec.category_id
                                      WHERE ec.entity_id=e.id
                                    )
                              )"""
            parameters: list[Any] = [category_id, release_id]
        else:
            category_cte = """WITH scoped_entities AS (
                                  SELECT e.id,e.name,et.name AS entity_type,
                                         e.confirmation_status
                                  FROM entities e
                                  JOIN entity_types et ON et.id=e.entity_type_id
                                  JOIN entity_games eg ON eg.entity_id=e.id
                                  WHERE eg.game_id=?
                                    AND NOT EXISTS(
                                      SELECT 1 FROM entity_categories ec
                                      WHERE ec.entity_id=e.id
                                    )
                              )"""
            parameters = [release_id]
        roots = f"""{category_cte},
                    roots AS (
                        SELECT child.*
                        FROM scoped_entities child
                        WHERE NOT EXISTS(
                            SELECT 1
                            FROM entity_relationships r
                            JOIN entity_relation_types rt
                              ON rt.name=r.relation_type AND rt.hierarchical=1
                            JOIN scoped_entities parent ON parent.id=r.target_entity_id
                            WHERE r.source_entity_id=child.id
                        )
                    )"""
        total = int(self.connection.execute(
            f"{roots} SELECT COUNT(*) FROM roots", parameters,
        ).fetchone()[0])
        rows = self.connection.execute(
            f"""{roots}
                SELECT root.*,
                       (SELECT COUNT(DISTINCT a.texture_id)
                        FROM texture_entity_associations a
                        JOIN textures t ON t.id=a.texture_id
                        WHERE a.entity_id=root.id AND t.game_id=?) AS texture_count,
                       (SELECT COUNT(DISTINCT a.texture_id)
                        FROM texture_entity_associations a
                        JOIN textures t ON t.id=a.texture_id
                        WHERE a.entity_id=root.id AND t.game_id=?
                          AND a.confirmation_status='confirmed') AS documented_count,
                       (SELECT COUNT(DISTINCT r.source_entity_id)
                        FROM entity_relationships r
                        JOIN entity_relation_types rt
                          ON rt.name=r.relation_type AND rt.hierarchical=1
                        JOIN entity_games child_game
                          ON child_game.entity_id=r.source_entity_id
                         AND child_game.game_id=?
                        WHERE r.target_entity_id=root.id) AS child_count
                FROM roots root
                ORDER BY root.name COLLATE NOCASE,root.id
                LIMIT ? OFFSET ?""",
            (*parameters, release_id, release_id, release_id, limit, offset),
        )
        return [dict(row) for row in rows], total

    def entity_hierarchy_child_counts(
        self, entity_ids: Iterable[str],
    ) -> dict[str, int]:
        """Count direct hierarchical children for a bounded set of entities."""
        identifiers = list(dict.fromkeys(entity_ids))
        if len(identifiers) > 500 or any(
            not isinstance(identifier, str) or not identifier
            for identifier in identifiers
        ):
            raise ValueError("Entity hierarchy counts accept at most 500 valid IDs.")
        counts = {identifier: 0 for identifier in identifiers}
        if not identifiers:
            return counts
        placeholders = ",".join("?" for _ in identifiers)
        for row in self.connection.execute(
            f"""SELECT r.target_entity_id AS entity_id,
                       COUNT(DISTINCT r.source_entity_id) AS child_count
                FROM entity_relationships r
                JOIN entity_relation_types rt ON rt.name=r.relation_type
                WHERE rt.hierarchical=1
                  AND r.target_entity_id IN ({placeholders})
                GROUP BY r.target_entity_id""",
            identifiers,
        ):
            counts[row["entity_id"]] = int(row["child_count"])
        return counts

    def entity_hierarchy_parents_page(
        self, entity_id: str, *, limit: int = 50, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Page the distinct direct parents connected by hierarchical relationships."""
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Hierarchy pages must contain 1–100 rows.")
        parents = """SELECT e.id,e.name,et.name AS entity_type,
                            GROUP_CONCAT(DISTINCT r.relation_type) AS relationships
                     FROM entity_relationships r
                     JOIN entity_relation_types rt ON rt.name=r.relation_type
                     JOIN entities e ON e.id=r.target_entity_id
                     JOIN entity_types et ON et.id=e.entity_type_id
                     WHERE r.source_entity_id=? AND rt.hierarchical=1
                     GROUP BY e.id"""
        total = int(self.connection.execute(
            f"SELECT COUNT(*) FROM ({parents})", (entity_id,),
        ).fetchone()[0])
        rows = self.connection.execute(
            f"""SELECT parent.*,
                       (SELECT COUNT(DISTINCT a.texture_id)
                        FROM texture_entity_associations a
                        WHERE a.entity_id=parent.id) AS texture_count
                FROM ({parents}) parent
                ORDER BY parent.name COLLATE NOCASE,parent.id
                LIMIT ? OFFSET ?""",
            (entity_id, limit, offset),
        )
        return [dict(row) for row in rows], total

    def entity_hierarchy_children_page(
        self, entity_id: str, *, limit: int = 50, offset: int = 0,
        game_identity: tuple[str, str] | None = None,
        release_id: str | None = None,
        category_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Page direct child entities using only explicitly hierarchical relationships."""
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Hierarchy pages must contain 1–100 rows.")
        clauses = ["r.target_entity_id=?","rt.hierarchical=1"]
        parameters: list[Any] = [entity_id]
        if game_identity:
            game_clause, game_parameters = self._game_identity_where(game_identity)
            clauses.append(
                f"""EXISTS(SELECT 1 FROM entity_games eg JOIN games g ON g.id=eg.game_id
                           WHERE eg.entity_id=e.id AND {game_clause})"""
            )
            parameters.extend(game_parameters)
        if release_id:
            clauses.append(
                "EXISTS(SELECT 1 FROM entity_games eg "
                "WHERE eg.entity_id=e.id AND eg.game_id=?)"
            )
            parameters.append(release_id)
        if category_id:
            clauses.append(
                """EXISTS(SELECT 1 FROM entity_categories ec
                   WHERE ec.entity_id=e.id AND ec.category_id IN (
                     WITH RECURSIVE descendants(id) AS (
                       SELECT ? UNION SELECT c.id FROM categories c
                       JOIN descendants d ON c.parent_id=d.id
                     ) SELECT id FROM descendants
                   ))"""
            )
            parameters.append(category_id)
        where = " AND ".join(clauses)
        children = f"""SELECT e.id,e.name,e.description,e.confirmation_status,
                              et.name AS entity_type,
                              GROUP_CONCAT(DISTINCT r.relation_type) AS relationships
                       FROM entity_relationships r
                       JOIN entity_relation_types rt ON rt.name=r.relation_type
                       JOIN entities e ON e.id=r.source_entity_id
                       JOIN entity_types et ON et.id=e.entity_type_id
                       WHERE {where}
                       GROUP BY e.id"""
        total = int(self.connection.execute(
            f"SELECT COUNT(*) FROM ({children})", parameters,
        ).fetchone()[0])
        texture_scope = ""
        texture_parameters: list[Any] = []
        if release_id:
            texture_scope = " AND t.game_id=?"
            texture_parameters.append(release_id)
        elif game_identity:
            game_clause, game_parameters = self._game_identity_where(game_identity)
            texture_scope = (
                f" AND EXISTS(SELECT 1 FROM games g WHERE g.id=t.game_id AND {game_clause})"
            )
            texture_parameters.extend(game_parameters)
        child_scope: list[str] = []
        child_parameters: list[Any] = []
        if release_id:
            child_scope.append(
                "EXISTS(SELECT 1 FROM entity_games eg WHERE eg.entity_id=r.source_entity_id "
                "AND eg.game_id=?)"
            )
            child_parameters.append(release_id)
        elif game_identity:
            game_clause, game_parameters = self._game_identity_where(game_identity)
            child_scope.append(
                "EXISTS(SELECT 1 FROM entity_games eg JOIN games g ON g.id=eg.game_id "
                f"WHERE eg.entity_id=r.source_entity_id AND {game_clause})"
            )
            child_parameters.extend(game_parameters)
        if category_id:
            child_scope.append(
                """EXISTS(SELECT 1 FROM entity_categories ec
                   WHERE ec.entity_id=r.source_entity_id AND ec.category_id IN (
                     WITH RECURSIVE descendants(id) AS (
                       SELECT ? UNION SELECT c.id FROM categories c
                       JOIN descendants d ON c.parent_id=d.id
                     ) SELECT id FROM descendants
                   ))"""
            )
            child_parameters.append(category_id)
        scoped_child_filter = (
            " AND " + " AND ".join(child_scope) if child_scope else ""
        )
        rows = self.connection.execute(
            f"""SELECT child.*,
                       (SELECT COUNT(DISTINCT a.texture_id)
                        FROM texture_entity_associations a JOIN textures t
                          ON t.id=a.texture_id
                        WHERE a.entity_id=child.id{texture_scope}) AS texture_count,
                       (SELECT COUNT(DISTINCT r.source_entity_id)
                        FROM entity_relationships r
                        JOIN entity_relation_types rt ON rt.name=r.relation_type
                        WHERE r.target_entity_id=child.id AND rt.hierarchical=1
                          {scoped_child_filter})
                           AS child_count
                FROM ({children}) child
                ORDER BY child.name COLLATE NOCASE,child.id
                LIMIT ? OFFSET ?""",
            [
                    *texture_parameters, *child_parameters, *parameters,
                limit, offset,
            ],
        )
        return [dict(row) for row in rows], total

    def entity_texture_contexts(
        self, entity_id: str, *, include_nested: bool = False, limit: int = 100,
    ) -> list[str]:
        if limit < 1:
            raise ValueError("limit must be positive.")
        recursive = (
            """WITH RECURSIVE collection_entities(id) AS (
                   SELECT ? UNION
                   SELECT r.source_entity_id FROM entity_relationships r
                   JOIN collection_entities parent ON parent.id=r.target_entity_id
                   JOIN entity_relation_types rt ON rt.name=r.relation_type
                   WHERE rt.hierarchical=1
               )"""
            if include_nested else "WITH collection_entities(id) AS (SELECT ?)"
        )
        return [
            row["usage_context"] for row in self.connection.execute(
                recursive + """ SELECT DISTINCT a.usage_context
                    FROM texture_entity_associations a
                    JOIN collection_entities ce ON ce.id=a.entity_id
                    WHERE a.usage_context!=''
                    ORDER BY CASE WHEN LOWER(a.usage_context) IN ('interior','exterior')
                                  THEN 0 ELSE 1 END,
                             a.usage_context COLLATE NOCASE LIMIT ?""",
                (entity_id, limit),
            )
        ]

    def add_entity_relationship(
        self, source_entity_id: str, target_entity_id: str,
        relation_type: str, *, metadata: dict[str, Any] | None = None,
    ) -> bool:
        relation = str(relation_type).strip()
        if not relation or source_entity_id == target_entity_id:
            raise ValueError("Choose two different entities and a relationship type.")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("Relationship metadata must be an object.")
        type_row = self.connection.execute(
            "SELECT hierarchical FROM entity_relation_types WHERE name=? COLLATE NOCASE",
            (relation,),
        ).fetchone()
        if type_row is None:
            with self.transaction() as connection:
                connection.execute(
                    "INSERT INTO entity_relation_types(name,hierarchical,is_custom) "
                    "VALUES(?,0,1)", (relation,),
                )
            hierarchical = False
        else:
            hierarchical = bool(type_row["hierarchical"])
            relation = self.connection.execute(
                "SELECT name FROM entity_relation_types WHERE name=? COLLATE NOCASE",
                (relation,),
            ).fetchone()["name"]
        with self.transaction() as connection:
            for identifier in (source_entity_id, target_entity_id):
                if not connection.execute(
                    "SELECT 1 FROM entities WHERE id=?", (identifier,)
                ).fetchone():
                    raise ValueError("A selected entity no longer exists.")
            if hierarchical:
                cycle = connection.execute(
                    """WITH RECURSIVE ancestors(id) AS (
                           SELECT target_entity_id FROM entity_relationships
                            WHERE source_entity_id=? AND
                                  relation_type IN (SELECT name FROM entity_relation_types
                                                    WHERE hierarchical=1)
                           UNION
                           SELECT r.target_entity_id FROM entity_relationships r
                           JOIN ancestors a ON r.source_entity_id=a.id
                           JOIN entity_relation_types rt ON rt.name=r.relation_type
                           WHERE rt.hierarchical=1
                       ) SELECT 1 FROM ancestors WHERE id=? LIMIT 1""",
                    (target_entity_id, source_entity_id),
                ).fetchone()
                if cycle:
                    raise ValueError("That relationship would create a hierarchy cycle.")
            cursor = connection.execute(
                """INSERT OR IGNORE INTO entity_relationships(
                       source_entity_id,target_entity_id,relation_type,metadata_json
                   ) VALUES(?,?,?,?)""",
                (source_entity_id, target_entity_id, relation, _json(_portable(metadata or {}))),
            )
            return cursor.rowcount > 0

    def associate_texture(
        self, texture_id: str, entity_id: str, *, role: str = "Unspecified",
        usage_context: str = "", confirmation_status: str = "unverified",
        metadata: dict[str, Any] | None = None, contributor_id: str | None = None,
        preserve_existing: bool = False,
    ) -> str:
        if confirmation_status not in ("confirmed", "suggested", "unverified"):
            raise ValueError("Invalid association confirmation status.")
        role_row = self.connection.execute(
            "SELECT id FROM texture_roles WHERE name=? COLLATE NOCASE", (role.strip(),)
        ).fetchone()
        if role_row is None:
            role_id = self.add_texture_role(role)
        else:
            role_id = role_row["id"]
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("Association metadata must be an object.")
        texture = self._record_by_id(texture_id)
        entity = self.get_entity(entity_id)
        if texture is None or entity is None:
            raise ValueError("The selected texture or entity no longer exists.")
        if entity["entity_type"].casefold() == "lod family":
            release_id = entity["metadata"].get("lod_release_game_id")
            if (
                not isinstance(release_id, str)
                or not self.connection.execute(
                    "SELECT 1 FROM games WHERE id=?", (release_id,)
                ).fetchone()
                or texture["game_id"] != release_id
            ):
                raise ValueError("LOD family members must match its recorded game release.")
        entity_game_ids = {game["id"] for game in entity["games"]}
        if entity_game_ids and texture["game_id"] not in entity_game_ids:
            raise ValueError("Choose an entity associated with the texture's game.")
        if contributor_id and not self.connection.execute(
            "SELECT 1 FROM contributors WHERE id=?", (contributor_id,)
        ).fetchone():
            raise ValueError("Register the contributor before creating an association.")
        association_id = uuid.uuid4().hex
        with self.transaction() as connection:
            insert = (
                """INSERT OR IGNORE INTO texture_entity_associations(
                       id,texture_id,entity_id,role_id,usage_context,
                       confirmation_status,metadata_json,contributor_id
                   ) VALUES(?,?,?,?,?,?,?,?)"""
                if preserve_existing else
                """INSERT INTO texture_entity_associations(
                       id,texture_id,entity_id,role_id,usage_context,
                       confirmation_status,metadata_json,contributor_id
                   ) VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(texture_id,entity_id,role_id,usage_context) DO UPDATE SET
                     confirmation_status=excluded.confirmation_status,
                     metadata_json=excluded.metadata_json,
                     contributor_id=COALESCE(excluded.contributor_id,
                                              texture_entity_associations.contributor_id)"""
            )
            connection.execute(insert, (
                association_id, texture_id, entity_id, role_id,
                str(usage_context).strip(), confirmation_status,
                _json(_portable(metadata or {})), contributor_id,
            ))
            existing = connection.execute(
                """SELECT id FROM texture_entity_associations
                   WHERE texture_id=? AND entity_id=? AND role_id=? AND usage_context=?""",
                (texture_id, entity_id, role_id, str(usage_context).strip()),
            ).fetchone()
            return existing["id"]

    def create_documentation_undo_capture(self, texture_ids: Iterable[str]) -> str:
        """Capture bounded texture documentation and its normalized classifications."""
        identifiers = list(dict.fromkeys(str(item) for item in texture_ids))
        if not identifiers:
            raise ValueError("Select at least one texture to document.")
        if len(identifiers) > 5000:
            raise ValueError("Quick documentation is limited to 5,000 textures at a time.")
        token = uuid.uuid4().hex
        self.connection.execute(
            """CREATE TEMP TABLE IF NOT EXISTS gui_undo_documentation(
                   action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                   before_json TEXT NOT NULL, after_json TEXT,
                   PRIMARY KEY(action_id,texture_id)
               )"""
        )
        with self.transaction() as connection:
            for texture_id in identifiers:
                state = self._documentation_state(texture_id)
                if state is None:
                    raise ValueError("A selected texture is no longer in this catalog.")
                connection.execute(
                    """INSERT INTO gui_undo_documentation(
                           action_id,texture_id,before_json
                       ) VALUES(?,?,?)""",
                    (token, texture_id, _json(state)),
                )
        return token

    def _documentation_state(self, texture_id: str) -> dict[str, Any] | None:
        texture = self._record_by_id(texture_id)
        if texture is None:
            return None
        texture_values = {
            key: texture[key] for key in ("description", "tags", "folder", "metadata")
        }
        categories = [
            dict(row) for row in self.connection.execute(
                """SELECT texture_id,category_id,confirmation_status,contributor_id
                   FROM texture_categories WHERE texture_id=? ORDER BY category_id""",
                (texture_id,),
            )
        ]
        associations = [
            dict(row) for row in self.connection.execute(
                """SELECT id,texture_id,entity_id,role_id,usage_context,
                          confirmation_status,metadata_json,contributor_id
                   FROM texture_entity_associations WHERE texture_id=?
                   ORDER BY entity_id,role_id,usage_context""",
                (texture_id,),
            )
        ]
        relationships = [
            dict(row) for row in self.connection.execute(
                """SELECT source_texture_id,target_texture_id,relation_type
                   FROM texture_relationships WHERE source_texture_id=?
                   ORDER BY target_texture_id,relation_type""",
                (texture_id,),
            )
        ]
        return {
            "texture": texture_values,
            "categories": categories,
            "associations": associations,
            "relationships": relationships,
        }

    def apply_documentation(
        self,
        texture_ids: Iterable[str],
        *,
        fields: dict[str, Any] | None = None,
        category_id: str | None = None,
        entity_id: str | None = None,
        variant_of: str | None = None,
        role: str = "Unspecified",
        usage_context: str = "",
        confirmation_status: str = "confirmed",
    ) -> int:
        """Apply shared or individual documentation without replacing existing links."""
        identifiers = list(dict.fromkeys(str(item) for item in texture_ids))
        if not identifiers:
            return 0
        if len(identifiers) > 5000:
            raise ValueError("Quick documentation is limited to 5,000 textures at a time.")
        if confirmation_status not in ("confirmed", "suggested", "unverified"):
            raise ValueError("Invalid classification confirmation status.")
        patch = dict(fields or {})
        if set(patch) - {
            "description", "tags", "folder", "metadata", "display_name", "tags_add"
        }:
            raise ValueError("Quick documentation contains unsupported texture fields.")
        if category_id and not self.connection.execute(
            "SELECT 1 FROM categories WHERE id=?", (category_id,)
        ).fetchone():
            raise ValueError("The selected category no longer exists.")
        if entity_id and not self.connection.execute(
            "SELECT 1 FROM entities WHERE id=?", (entity_id,)
        ).fetchone():
            raise ValueError("The selected entity no longer exists.")
        if variant_of and not self.connection.execute(
            "SELECT 1 FROM textures WHERE id=?", (variant_of,)
        ).fetchone():
            raise ValueError("The selected variant texture no longer exists.")
        if variant_of in identifiers:
            raise ValueError("A texture cannot be a variant of itself.")
        role_name = str(role).strip() or "Unspecified"
        usage = str(usage_context).strip()
        changed = 0
        with self.transaction() as connection:
            for texture_id in identifiers:
                current = self._record_by_id(texture_id)
                if current is None:
                    raise ValueError("A selected texture is no longer in this catalog.")
                record_patch = {
                    field: value for field, value in patch.items()
                    if field not in ("display_name", "tags_add")
                }
                if "display_name" in patch:
                    metadata = dict(current.get("metadata") or {})
                    metadata["display_name"] = str(patch["display_name"])
                    record_patch["metadata"] = metadata
                if "tags_add" in patch:
                    tags = list(current["tags"])
                    known = {tag.casefold() for tag in tags}
                    for tag in patch["tags_add"]:
                        if tag.casefold() not in known:
                            tags.append(tag)
                            known.add(tag.casefold())
                    record_patch["tags"] = tags
                if record_patch:
                    incoming = dict(current)
                    incoming.update(record_patch)
                    normalized = _clean_record(incoming)
                    changed += int(self._update_merged_record(
                        connection, current, normalized,
                        {field: "incoming" for field in record_patch}, None,
                    ))
                if category_id:
                    changed += connection.execute(
                        """INSERT OR IGNORE INTO texture_categories(
                               texture_id,category_id,confirmation_status
                           ) VALUES(?,?,?)
                           ON CONFLICT(texture_id,category_id) DO UPDATE SET
                             confirmation_status=excluded.confirmation_status""",
                        (texture_id, category_id, confirmation_status),
                    ).rowcount
                if variant_of:
                    changed += connection.execute(
                        """INSERT OR IGNORE INTO texture_relationships(
                               source_texture_id,target_texture_id,relation_type
                           ) VALUES(?,?,'variant_of')""",
                        (texture_id, variant_of),
                    ).rowcount
                if entity_id:
                    texture = self._record_by_id(texture_id)
                    entity_games = {
                        row["game_id"] for row in connection.execute(
                            "SELECT game_id FROM entity_games WHERE entity_id=?",
                            (entity_id,),
                        )
                    }
                    if entity_games and texture["game_id"] not in entity_games:
                        raise ValueError(
                            "Choose an entity associated with each selected texture's game."
                        )
                    role_row = connection.execute(
                        "SELECT id FROM texture_roles WHERE name=? COLLATE NOCASE",
                        (role_name,),
                    ).fetchone()
                    role_id = role_row["id"] if role_row else self.add_texture_role(role_name)
                    association_id = uuid.uuid4().hex
                    changed += connection.execute(
                        """INSERT INTO texture_entity_associations(
                               id,texture_id,entity_id,role_id,usage_context,
                               confirmation_status
                           ) VALUES(?,?,?,?,?,?)
                           ON CONFLICT(texture_id,entity_id,role_id,usage_context)
                           DO UPDATE SET
                             confirmation_status=excluded.confirmation_status""",
                        (
                            association_id, texture_id, entity_id, role_id, usage,
                            confirmation_status,
                        ),
                    ).rowcount
        return changed

    def finalize_documentation_undo_capture(self, token: str) -> int:
        rows = list(self.connection.execute(
            "SELECT texture_id,before_json FROM gui_undo_documentation "
            "WHERE action_id=? ORDER BY texture_id",
            (token,),
        ))
        changed = 0
        with self.transaction() as connection:
            for row in rows:
                current = self._documentation_state(row["texture_id"])
                if current is None:
                    continue
                after_json = _json(current)
                if row["before_json"] == after_json:
                    connection.execute(
                        "DELETE FROM gui_undo_documentation WHERE action_id=? AND texture_id=?",
                        (token, row["texture_id"]),
                    )
                else:
                    connection.execute(
                        """UPDATE gui_undo_documentation SET after_json=?
                           WHERE action_id=? AND texture_id=?""",
                        (after_json, token, row["texture_id"]),
                    )
                    changed += 1
        return changed

    def apply_documentation_undo(self, token: str, *, undo: bool) -> int:
        """Restore documentation and normalized links when no later edit diverged."""
        rows = list(self.connection.execute(
            """SELECT texture_id,before_json,after_json
               FROM gui_undo_documentation WHERE action_id=? ORDER BY texture_id""",
            (token,),
        ))
        if not rows or any(row["after_json"] is None for row in rows):
            raise ValueError("The documentation undo action has no remaining changes.")
        with self.transaction() as connection:
            for row in rows:
                expected = json.loads(row["after_json"] if undo else row["before_json"])
                current = self._documentation_state(row["texture_id"])
                if current != expected:
                    raise ValueError(
                        "A texture's documentation changed after this action; undo was cancelled."
                    )
            for row in rows:
                target = json.loads(row["before_json"] if undo else row["after_json"])
                current = self._record_by_id(row["texture_id"])
                incoming = dict(current)
                incoming.update(target["texture"])
                normalized = _clean_record(incoming)
                self._update_merged_record(
                    connection, current, normalized,
                    {field: "incoming" for field in target["texture"]}, None,
                    record_revision=False,
                )
                connection.execute(
                    "DELETE FROM texture_categories WHERE texture_id=?",
                    (row["texture_id"],),
                )
                connection.executemany(
                    """INSERT INTO texture_categories(
                           texture_id,category_id,confirmation_status,contributor_id
                       ) VALUES(?,?,?,?)""",
                    (
                        (
                            item["texture_id"], item["category_id"],
                            item["confirmation_status"], item["contributor_id"],
                        )
                        for item in target["categories"]
                    ),
                )
                connection.execute(
                    "DELETE FROM texture_entity_associations WHERE texture_id=?",
                    (row["texture_id"],),
                )
                connection.executemany(
                    """INSERT INTO texture_entity_associations(
                           id,texture_id,entity_id,role_id,usage_context,
                           confirmation_status,metadata_json,contributor_id
                       ) VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        tuple(item[key] for key in (
                            "id", "texture_id", "entity_id", "role_id", "usage_context",
                            "confirmation_status", "metadata_json", "contributor_id",
                        ))
                        for item in target["associations"]
                    ),
                )
                connection.execute(
                    "DELETE FROM texture_relationships WHERE source_texture_id=?",
                    (row["texture_id"],),
                )
                connection.executemany(
                    """INSERT INTO texture_relationships(
                           source_texture_id,target_texture_id,relation_type
                       ) VALUES(?,?,?)""",
                    (
                        (
                            item["source_texture_id"], item["target_texture_id"],
                            item["relation_type"],
                        )
                        for item in target["relationships"]
                    ),
                )
        return len(rows)

    def discard_documentation_undo_capture(self, token: str) -> None:
        self.connection.execute(
            "DELETE FROM gui_undo_documentation WHERE action_id=?", (token,)
        )
        self.connection.commit()

    def remove_texture_entity_association(self, association_id: str) -> bool:
        with self.transaction() as connection:
            return connection.execute(
                "DELETE FROM texture_entity_associations WHERE id=?", (association_id,)
            ).rowcount > 0

    def texture_usage_summaries(self, texture_ids: Iterable[str]) -> dict[str, dict[str, str]]:
        """Return bounded role and usage labels for a page of texture identifiers."""
        identifiers = list(dict.fromkeys(str(texture_id) for texture_id in texture_ids))
        if not identifiers:
            return {}
        if len(identifiers) > 900:
            raise ValueError("Request usage summaries for one bounded texture page at a time.")
        placeholders = ",".join("?" for _ in identifiers)
        rows = self.connection.execute(
            f"""SELECT a.texture_id,
                       GROUP_CONCAT(DISTINCT r.name) AS roles,
                       GROUP_CONCAT(DISTINCT NULLIF(a.usage_context,'')) AS usages
                FROM texture_entity_associations a
                JOIN texture_roles r ON r.id=a.role_id
                WHERE a.texture_id IN ({placeholders})
                GROUP BY a.texture_id""",
            identifiers,
        )
        return {
            row["texture_id"]: {
                "roles": row["roles"] or "",
                "usages": row["usages"] or "",
            }
            for row in rows
        }

    def texture_entities(self, texture_id: str) -> list[dict[str, Any]]:
        return [
            dict(row) for row in self.connection.execute(
                """SELECT a.id AS association_id,a.entity_id,e.name,e.description,
                          et.name AS entity_type,r.name AS role,a.usage_context,
                          a.confirmation_status,e.confirmation_status AS entity_status
                   FROM texture_entity_associations a
                   JOIN entities e ON e.id=a.entity_id
                   JOIN entity_types et ON et.id=e.entity_type_id
                   JOIN texture_roles r ON r.id=a.role_id
                   WHERE a.texture_id=?
                   ORDER BY e.name COLLATE NOCASE,r.name COLLATE NOCASE""",
                (texture_id,),
            )
        ]

    def texture_entity_evidence_page(
        self, texture_id: str, *, limit: int = 5, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Page the explicit entity links for one texture, including atlas regions."""
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("limit must be between 1 and 100 and offset non-negative.")
        evidence = """WITH evidence AS (
            SELECT a.id AS link_id,a.entity_id,e.name AS entity_name,
                   r.name AS role,a.usage_context,a.confirmation_status,
                   'Texture' AS source,'' AS region_name,1 AS region_visible
            FROM texture_entity_associations a
            JOIN entities e ON e.id=a.entity_id
            JOIN texture_roles r ON r.id=a.role_id
            WHERE a.texture_id=?
            UNION ALL
            SELECT ar.id AS link_id,re.entity_id,e.name AS entity_name,
                   r.name AS role,re.usage_context,re.confirmation_status,
                   'Atlas region' AS source,ar.name AS region_name,ar.visible AS region_visible
            FROM atlas_regions ar
            JOIN atlas_region_entities re ON re.region_id=ar.id
            JOIN entities e ON e.id=re.entity_id
            JOIN texture_roles r ON r.id=re.role_id
            WHERE ar.texture_id=?
        )"""
        count = self.connection.execute(
            evidence + " SELECT COUNT(*) FROM evidence", (texture_id, texture_id),
        ).fetchone()[0]
        rows = self.connection.execute(
            evidence + """ SELECT * FROM evidence
                ORDER BY entity_name COLLATE NOCASE,entity_id,source,link_id,
                         role COLLATE NOCASE,usage_context
                LIMIT ? OFFSET ?""",
            (texture_id, texture_id, limit, offset),
        )
        return [dict(row) for row in rows], count

    @staticmethod
    def _atlas_bounds(
        reference_width: int, reference_height: int, x: int, y: int,
        width: int, height: int,
    ) -> tuple[float, float, float, float]:
        values = (reference_width, reference_height, x, y, width, height)
        if any(type(value) is not int for value in values):
            raise ValueError("Atlas reference dimensions and bounds must be integers.")
        if reference_width < 1 or reference_height < 1 or width < 1 or height < 1:
            raise ValueError("Atlas reference dimensions and region bounds must be positive.")
        if x < 0 or y < 0 or x + width > reference_width or y + height > reference_height:
            raise ValueError("Atlas region bounds must fit inside the reference image.")
        return (
            x / reference_width, y / reference_height,
            width / reference_width, height / reference_height,
        )

    def create_atlas_region(
        self,
        texture_id: str,
        *,
        name: str,
        reference_width: int,
        reference_height: int,
        x: int,
        y: int,
        width: int,
        height: int,
        file_version_id: str | None = None,
        image_role: str = "unknown",
        layout_sha256: str = "",
        description: str = "",
        usage_context: str = "",
        confirmation_status: str = "unverified",
        tags: Iterable[str] = (),
        category_ids: Iterable[str] = (),
        entity_associations: Iterable[dict[str, Any]] = (),
        contributor_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        region_id: str | None = None,
    ) -> str:
        """Create a metadata-only region; pixel bounds refer exactly to its reference layout."""
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("Atlas region names must not be blank.")
        if image_role not in ("original", "replacement", "unknown"):
            raise ValueError("Invalid atlas image role.")
        if confirmation_status not in ("confirmed", "suggested", "unverified"):
            raise ValueError("Invalid atlas region confirmation status.")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("Atlas region metadata must be an object.")
        if contributor_id and not self.connection.execute(
            "SELECT 1 FROM contributors WHERE id=?", (contributor_id,)
        ).fetchone():
            raise ValueError("Register the contributor before creating an atlas region.")
        if self._record_by_id(texture_id) is None:
            raise ValueError("The selected texture no longer exists.")
        if file_version_id and not self.connection.execute(
            "SELECT 1 FROM texture_file_versions WHERE id=? AND texture_id=?",
            (file_version_id, texture_id),
        ).fetchone():
            raise ValueError("The selected image version does not belong to this texture.")
        if layout_sha256 and not re.fullmatch(r"[a-fA-F0-9]{64}", layout_sha256):
            raise ValueError("Atlas layout SHA-256 must contain 64 hexadecimal characters.")
        normalized = self._atlas_bounds(
            reference_width, reference_height, x, y, width, height,
        )
        clean_tags = list(dict.fromkeys(
            str(tag).strip() for tag in tags if str(tag).strip()
        ))
        categories = tuple(dict.fromkeys(str(item) for item in category_ids))
        associations = tuple(dict(item) for item in entity_associations)
        identifier = str(region_id or uuid.uuid4().hex)
        if not identifier.strip():
            raise ValueError("Atlas region identity must not be blank.")
        valid_associations: list[tuple[str, str, str, str, str | None]] = []
        for association in associations:
            entity_id = str(association.get("entity_id") or "")
            role = str(association.get("role") or "Unspecified").strip() or "Unspecified"
            usage = str(association.get("usage_context") or "").strip()
            status = str(association.get("confirmation_status") or "unverified")
            actor = association.get("contributor_id", contributor_id)
            if status not in ("confirmed", "suggested", "unverified"):
                raise ValueError("Invalid region entity confirmation status.")
            if not self.connection.execute(
                "SELECT 1 FROM entities WHERE id=?", (entity_id,)
            ).fetchone():
                raise ValueError("Atlas region entity associations require an existing entity.")
            role_row = self.connection.execute(
                "SELECT id FROM texture_roles WHERE name=? COLLATE NOCASE", (role,)
            ).fetchone()
            role_id = role_row["id"] if role_row else self.add_texture_role(role)
            if actor and not self.connection.execute(
                "SELECT 1 FROM contributors WHERE id=?", (actor,)
            ).fetchone():
                raise ValueError("Register the contributor before associating an entity.")
            valid_associations.append((entity_id, role_id, usage, status, actor))
        with self.transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM atlas_regions WHERE id=?", (identifier,)
            ).fetchone():
                raise ValueError("Atlas region identity already exists.")
            for category_id in categories:
                if not connection.execute(
                    "SELECT 1 FROM categories WHERE id=?", (category_id,)
                ).fetchone():
                    raise ValueError("Atlas region category does not exist.")
            connection.execute(
                """INSERT INTO atlas_regions(
                       id,texture_id,file_version_id,image_role,layout_sha256,
                       reference_width,reference_height,x_norm,y_norm,width_norm,height_norm,
                       pixel_x,pixel_y,pixel_width,pixel_height,name,description,usage_context,
                       confirmation_status,layout_status,tags_json,contributor_id,metadata_json
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'compatible',?,?,?)""",
                (
                    identifier, texture_id, file_version_id, image_role,
                    layout_sha256.lower(), reference_width, reference_height, *normalized,
                    x, y, width, height, clean_name, str(description).strip(),
                    str(usage_context).strip(), confirmation_status, _json(clean_tags),
                    contributor_id, _json(_portable(metadata or {})),
                ),
            )
            for category_id in categories:
                connection.execute(
                    """INSERT INTO atlas_region_categories(
                           region_id,category_id,confirmation_status,contributor_id
                       ) VALUES(?,?,?,?)""",
                    (identifier, category_id, confirmation_status, contributor_id),
                )
            connection.executemany(
                """INSERT INTO atlas_region_entities(
                       region_id,entity_id,role_id,usage_context,confirmation_status,
                       contributor_id
                   ) VALUES(?,?,?,?,?,?)""",
                (
                    (identifier, entity_id, role_id, usage, status, actor)
                    for entity_id, role_id, usage, status, actor in valid_associations
                ),
            )
            self._refresh_atlas_region_search(connection, identifier)
            self._record_atlas_region_revision(connection, identifier, contributor_id)
        return identifier

    def _refresh_atlas_region_search(
        self, connection: sqlite3.Connection, region_id: str,
    ) -> None:
        row = connection.execute(
            "SELECT texture_id,name,description,usage_context,tags_json FROM atlas_regions WHERE id=?",
            (region_id,),
        ).fetchone()
        if row is None:
            return
        content = " ".join((
            row["name"], row["description"], row["usage_context"],
            *json.loads(row["tags_json"]),
            *(item["name"] for item in connection.execute(
                """SELECT DISTINCT e.name FROM atlas_region_entities re
                   JOIN entities e ON e.id=re.entity_id WHERE re.region_id=?""",
                (region_id,),
            )),
            *(item["name"] for item in connection.execute(
                """SELECT DISTINCT r.name FROM atlas_region_entities re
                   JOIN texture_roles r ON r.id=re.role_id WHERE re.region_id=?""",
                (region_id,),
            )),
            *(item["name"] for item in connection.execute(
                """SELECT DISTINCT c.name FROM atlas_region_categories rc
                   JOIN categories c ON c.id=rc.category_id WHERE rc.region_id=?""",
                (region_id,),
            )),
        ))
        connection.execute(
            "DELETE FROM atlas_region_search_terms WHERE region_id=?", (region_id,)
        )
        connection.executemany(
            """INSERT OR IGNORE INTO atlas_region_search_terms(region_id,texture_id,term)
               VALUES(?,?,?)""",
            (
                (region_id, row["texture_id"], term.casefold())
                for term in TOKEN_RE.findall(content)
            ),
        )

    def atlas_regions(
        self,
        texture_id: str,
        *,
        file_version_id: str | None = None,
        include_hidden: bool = True,
    ) -> list[dict[str, Any]]:
        """Return regions and only project bounds to a different layout after explicit confirmation."""
        clauses = ["r.texture_id=?"]
        params: list[Any] = [texture_id]
        if not include_hidden:
            clauses.append("r.visible=1")
        rows = self.connection.execute(
            f"""SELECT r.* FROM atlas_regions r WHERE {' AND '.join(clauses)}
                ORDER BY r.created_at,r.id""",
            params,
        )
        output = []
        target_version = None
        if file_version_id:
            target_version = self.connection.execute(
                """SELECT id,file_sha256,width,height FROM texture_file_versions
                   WHERE id=? AND texture_id=?""",
                (file_version_id, texture_id),
            ).fetchone()
        for raw in rows:
            item = dict(raw)
            item["tags"] = json.loads(item.pop("tags_json"))
            item["metadata"] = json.loads(item.pop("metadata_json"))
            item["compatible_layout_hashes"] = json.loads(
                item.pop("compatible_layout_hashes_json")
            )
            item["categories"] = [
                dict(link) for link in self.connection.execute(
                    """SELECT c.id,c.name,rc.confirmation_status,rc.contributor_id
                       FROM atlas_region_categories rc JOIN categories c ON c.id=rc.category_id
                       WHERE rc.region_id=? ORDER BY c.name COLLATE NOCASE""",
                    (item["id"],),
                )
            ]
            item["entities"] = [
                dict(link) for link in self.connection.execute(
                    """SELECT e.id AS entity_id,e.name,e.description,r.name AS role,
                              re.usage_context,re.confirmation_status,re.contributor_id
                       FROM atlas_region_entities re JOIN entities e ON e.id=re.entity_id
                       JOIN texture_roles r ON r.id=re.role_id WHERE re.region_id=?
                       ORDER BY e.name COLLATE NOCASE,r.name COLLATE NOCASE""",
                    (item["id"],),
                )
            ]
            same_layout = target_version is None or (
                item["file_version_id"] == target_version["id"]
                or bool(item["layout_sha256"])
                and item["layout_sha256"] == target_version["file_sha256"]
            )
            explicitly_compatible = bool(
                target_version
                and target_version["file_sha256"] in item["compatible_layout_hashes"]
            )
            active_version_matches = (
                item["layout_status"] != "incompatible"
                and (same_layout or explicitly_compatible)
            )
            target_width = (
                (target_version["width"] or item["reference_width"])
                if target_version and (same_layout or target_version["width"])
                else None
            )
            target_height = (
                (target_version["height"] or item["reference_height"])
                if target_version and (same_layout or target_version["height"])
                else None
            )
            if target_version and not (target_width and target_height):
                active_version_matches = False
            item["layout_review_required"] = not active_version_matches
            item["display_bounds"] = (
                (
                    round(item["x_norm"] * target_width),
                    round(item["y_norm"] * target_height),
                    max(1, round(item["width_norm"] * target_width)),
                    max(1, round(item["height_norm"] * target_height)),
                )
                if target_version and active_version_matches
                and target_width and target_height
                else (
                    item["pixel_x"], item["pixel_y"],
                    item["pixel_width"], item["pixel_height"],
                )
                if target_version is None
                else None
            )
            output.append(item)
        return output

    def search_atlas_regions(
        self, query: str, *, texture_id: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        if limit < 1:
            raise ValueError("limit must be positive.")
        terms = list(dict.fromkeys(term.casefold() for term in TOKEN_RE.findall(query)))
        if not terms:
            return []
        placeholders = ",".join("?" for _ in terms)
        texture_clause = " AND texture_id=?" if texture_id else ""
        parameters: list[Any] = [*terms]
        if texture_id:
            parameters.append(texture_id)
        parameters.append(len(terms))
        parameters.append(limit)
        rows = self.connection.execute(
            f"""SELECT region_id,texture_id FROM atlas_region_search_terms
                WHERE term IN ({placeholders}){texture_clause}
                GROUP BY region_id HAVING COUNT(DISTINCT term)=?
                ORDER BY region_id LIMIT ?""",
            parameters,
        ).fetchall()
        results = []
        for row in rows:
            region = next(
                (item for item in self.atlas_regions(row["texture_id"])
                 if item["id"] == row["region_id"]),
                None,
            )
            if region is not None:
                results.append(region)
        return results

    def confirm_atlas_region_layout(self, region_id: str, file_version_id: str) -> None:
        """Explicitly permit a region's normalized bounds on one selected local image hash."""
        with self.transaction() as connection:
            region = connection.execute(
                "SELECT texture_id,compatible_layout_hashes_json FROM atlas_regions WHERE id=?",
                (region_id,),
            ).fetchone()
            version = connection.execute(
                """SELECT file_sha256 FROM texture_file_versions
                   WHERE id=? AND texture_id=(SELECT texture_id FROM atlas_regions WHERE id=?)""",
                (file_version_id, region_id),
            ).fetchone()
            if region is None or version is None:
                raise ValueError("The selected region or image version no longer exists.")
            hashes = json.loads(region["compatible_layout_hashes_json"])
            if version["file_sha256"] and version["file_sha256"] not in hashes:
                hashes.append(version["file_sha256"])
            connection.execute(
                """UPDATE atlas_regions SET compatible_layout_hashes_json=?,
                       revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (_json(hashes), region_id),
            )
            self._record_atlas_region_revision(connection, region_id)

    def set_atlas_region_classification(
        self,
        region_id: str,
        *,
        category_ids: Iterable[str] = (),
        entity_associations: Iterable[dict[str, Any]] = (),
        contributor_id: str | None = None,
        _record_revision: bool = True,
    ) -> None:
        categories = tuple(dict.fromkeys(str(item) for item in category_ids))
        associations = tuple(dict(item) for item in entity_associations)
        texture = self.connection.execute(
            """SELECT t.game_id FROM atlas_regions r JOIN textures t ON t.id=r.texture_id
               WHERE r.id=?""",
            (region_id,),
        ).fetchone()
        if texture is None:
            raise ValueError("The selected atlas region no longer exists.")
        clean_associations = []
        for item in associations:
            entity_id = str(item.get("entity_id") or "")
            role = str(item.get("role") or "Unspecified").strip() or "Unspecified"
            usage = str(item.get("usage_context") or "").strip()
            status = item.get("confirmation_status", "unverified")
            if status not in ("confirmed", "suggested", "unverified"):
                raise ValueError("Invalid region entity confirmation status.")
            entity = self.get_entity(entity_id)
            if entity is None:
                raise ValueError("The selected region entity no longer exists.")
            entity_games = {game["id"] for game in entity["games"]}
            if entity_games and texture["game_id"] not in entity_games:
                raise ValueError("Choose an entity associated with the texture's game.")
            role_row = self.connection.execute(
                "SELECT id FROM texture_roles WHERE name=? COLLATE NOCASE", (role,)
            ).fetchone()
            role_id = role_row["id"] if role_row else self.add_texture_role(role)
            clean_associations.append(
                (entity_id, role_id, usage, status, item.get("contributor_id", contributor_id))
            )
        with self.transaction() as connection:
            for category_id in categories:
                if not connection.execute(
                    "SELECT 1 FROM categories WHERE id=?", (category_id,)
                ).fetchone():
                    raise ValueError("The selected region category no longer exists.")
            connection.execute(
                "DELETE FROM atlas_region_categories WHERE region_id=?", (region_id,)
            )
            connection.execute(
                "DELETE FROM atlas_region_entities WHERE region_id=?", (region_id,)
            )
            connection.executemany(
                """INSERT INTO atlas_region_categories(
                       region_id,category_id,confirmation_status,contributor_id
                   ) VALUES(?,?, 'unverified', ?)""",
                ((region_id, category_id, contributor_id) for category_id in categories),
            )
            connection.executemany(
                """INSERT INTO atlas_region_entities(
                       region_id,entity_id,role_id,usage_context,confirmation_status,
                       contributor_id
                   ) VALUES(?,?,?,?,?,?)""",
                (
                    (region_id, entity_id, role_id, usage, status, actor)
                    for entity_id, role_id, usage, status, actor in clean_associations
                ),
            )
            connection.execute(
                """UPDATE atlas_regions SET revision=revision+1,
                       updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (region_id,),
            )
            self._refresh_atlas_region_search(connection, region_id)
            if _record_revision:
                self._record_atlas_region_revision(
                    connection, region_id, contributor_id,
                )

    def update_atlas_region(self, region_id: str, **fields: Any) -> None:
        allowed = {
            "name", "description", "usage_context", "confirmation_status", "layout_status",
            "tags", "visible", "metadata", "x", "y", "width", "height",
            "category_ids", "entity_associations",
        }
        if set(fields) - allowed:
            raise ValueError("Unsupported atlas region field.")
        if "name" in fields and not str(fields["name"]).strip():
            raise ValueError("Atlas region names must not be blank.")
        if fields.get("confirmation_status", "unverified") not in (
            "confirmed", "suggested", "unverified",
        ):
            raise ValueError("Invalid atlas region confirmation status.")
        if fields.get("layout_status", "compatible") not in (
            "compatible", "review_required", "incompatible",
        ):
            raise ValueError("Invalid atlas region layout status.")
        if "metadata" in fields and not isinstance(fields["metadata"], dict):
            raise ValueError("Atlas region metadata must be an object.")
        with self.transaction() as connection:
            row = connection.execute(
                """SELECT reference_width,reference_height,pixel_x,pixel_y,
                          pixel_width,pixel_height,tags_json,metadata_json
                   FROM atlas_regions WHERE id=?""",
                (region_id,),
            ).fetchone()
            if row is None:
                raise ValueError("The selected atlas region no longer exists.")
            updates: dict[str, Any] = {}
            for field in ("name", "description", "usage_context", "confirmation_status",
                          "layout_status"):
                if field in fields:
                    updates[field] = (
                        str(fields[field]).strip() if field in ("name", "description", "usage_context")
                        else fields[field]
                    )
            if "tags" in fields:
                if not isinstance(fields["tags"], (list, tuple)) or any(
                    not isinstance(tag, str) for tag in fields["tags"]
                ):
                    raise ValueError("Atlas region tags must be a list of strings.")
                updates["tags_json"] = _json(list(dict.fromkeys(
                    tag.strip() for tag in fields["tags"] if tag.strip()
                )))
            if "visible" in fields:
                if type(fields["visible"]) is not bool:
                    raise ValueError("Atlas region visibility must be boolean.")
                updates["visible"] = int(fields["visible"])
            if "metadata" in fields:
                updates["metadata_json"] = _json(_portable(fields["metadata"]))
            geometry = {
                key: fields.get(key, row[column])
                for key, column in (
                    ("x", "pixel_x"), ("y", "pixel_y"),
                    ("width", "pixel_width"), ("height", "pixel_height"),
                )
            }
            if any(key in fields for key in ("x", "y", "width", "height")):
                bounds = self._atlas_bounds(
                    row["reference_width"], row["reference_height"],
                    geometry["x"], geometry["y"], geometry["width"], geometry["height"],
                )
                updates.update({
                    "pixel_x": geometry["x"], "pixel_y": geometry["y"],
                    "pixel_width": geometry["width"], "pixel_height": geometry["height"],
                    "x_norm": bounds[0], "y_norm": bounds[1],
                    "width_norm": bounds[2], "height_norm": bounds[3],
                })
            if updates:
                assignments = ",".join(f"{key}=?" for key in updates)
                connection.execute(
                    f"""UPDATE atlas_regions SET {assignments},
                               revision=revision+1,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (*updates.values(), region_id),
                )
            if "category_ids" in fields or "entity_associations" in fields:
                self.set_atlas_region_classification(
                    region_id,
                    category_ids=fields.get("category_ids", ()),
                    entity_associations=fields.get("entity_associations", ()),
                    _record_revision=False,
                )
            if updates or "category_ids" in fields or "entity_associations" in fields:
                self._refresh_atlas_region_search(connection, region_id)
                self._record_atlas_region_revision(connection, region_id)

    def delete_atlas_region(self, region_id: str) -> bool:
        with self.transaction() as connection:
            state = self.atlas_region_state(region_id)
            if state is None:
                return False
            self._record_atlas_region_revision(
                connection, region_id, state=state, deleted=True,
            )
            return connection.execute(
                "DELETE FROM atlas_regions WHERE id=?", (region_id,)
            ).rowcount > 0

    def atlas_region_state(self, region_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM atlas_regions WHERE id=?", (region_id,)
        ).fetchone()
        if row is None:
            return None
        return {
            "region": dict(row),
            "fingerprints": self.atlas_region_fingerprints(region_id),
            "entities": [
                dict(link) for link in self.connection.execute(
                    "SELECT * FROM atlas_region_entities WHERE region_id=? "
                    "ORDER BY entity_id,role_id,usage_context",
                    (region_id,),
                )
            ],
            "categories": [
                dict(link) for link in self.connection.execute(
                    "SELECT * FROM atlas_region_categories WHERE region_id=? ORDER BY category_id",
                    (region_id,),
                )
            ],
        }

    def atlas_region_fingerprints(self, region_id: str) -> list[dict[str, Any]]:
        return [
            {
                **dict(row),
                "characteristics": json.loads(row["characteristics_json"]),
            }
            for row in self.connection.execute(
                """SELECT layout_sha256,algorithm,algorithm_version,digest,width,height,
                          characteristics_json
                   FROM atlas_region_fingerprints WHERE region_id=?
                   ORDER BY layout_sha256,algorithm,algorithm_version""",
                (region_id,),
            )
        ]

    def catalog_correction_page(
        self,
        *,
        query: str = "",
        release_id: str | None = None,
        correction_filter: str = "all",
        folder_rules: Iterable[dict[str, str]] = (),
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Page legacy metadata/source corrections using exact local evidence."""
        if not 1 <= limit <= 500 or offset < 0:
            raise ValueError("Correction pages must be 1–500 rows with a non-negative offset.")
        if correction_filter not in ("all", "description", "source"):
            raise ValueError("Unknown catalog correction filter.")
        rules = [
            {"name": str(rule.get("name", "")), "source_kind": rule.get("source_kind")}
            for rule in folder_rules
            if isinstance(rule, dict) and rule.get("source_kind") in ("dump", "replacement")
        ]
        rules_json = _json(rules)
        conditions = []
        parameters: list[Any] = []
        if correction_filter in ("all", "description"):
            conditions.append(
                """(COALESCE(json_extract(t.metadata_json,'$.description_origin'),'')
                         !='folder_filename_suggestion'
                   AND TRIM(t.description)!=''
                   AND t.description=catalog_generated_description(
                       t.folder,t.pcsx2_filename)
                   AND NOT EXISTS (
                       SELECT 1 FROM catalog_correction_exceptions e
                       WHERE e.texture_id=t.id AND e.correction_kind='description'
                         AND e.evidence_signature=catalog_correction_signature(
                             'description',t.description,t.folder,t.pcsx2_filename,'',''
                         )
                   ))"""
            )
        if correction_filter in ("all", "source"):
            conditions.append(
                """catalog_suggest_source_kind(t.folder,?)!=''
                   AND t.source_kind!=catalog_suggest_source_kind(t.folder,?)
                   AND NOT EXISTS (
                       SELECT 1 FROM catalog_correction_exceptions e
                       WHERE e.texture_id=t.id AND e.correction_kind='source'
                         AND e.evidence_signature=catalog_correction_signature(
                             'source','',t.folder,t.pcsx2_filename,t.source_kind,
                             catalog_suggest_source_kind(t.folder,?)
                         )
                   )"""
            )
            parameters.extend((rules_json, rules_json, rules_json))
        where = (
            " WHERE (" + " OR ".join(f"({condition})" for condition in conditions) + ")"
            if conditions else ""
        )
        if release_id:
            where += (" AND " if where else " WHERE ") + "t.game_id=?"
            parameters.append(release_id)
        search = str(query).strip()
        if search:
            where += (" AND " if where else " WHERE ") + (
                "(g.title LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR g.disc_serial LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR t.pcsx2_filename LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR t.description LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "OR t.folder LIKE ? ESCAPE '\\' COLLATE NOCASE)"
            )
            escaped = (
                search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            parameters.extend([f"%{escaped}%"] * 5)
        from_sql = "FROM textures t JOIN games g ON g.id=t.game_id" + where
        total = self.connection.execute(
            f"SELECT COUNT(*) {from_sql}", parameters,
        ).fetchone()[0]
        rows = self.connection.execute(
            f"""SELECT t.id,t.description,t.metadata_json,t.source_kind,t.folder,
                       t.pcsx2_filename,g.title AS game,g.disc_serial AS game_serial,
                       catalog_generated_description(
                           t.folder,t.pcsx2_filename)=t.description
                           AS generated_description_match,
                       catalog_suggest_source_kind(t.folder,?) AS suggested_source_kind,
                       catalog_correction_signature(
                           'description',t.description,t.folder,t.pcsx2_filename,'',''
                       ) AS description_evidence_signature,
                       catalog_correction_signature(
                           'source','',t.folder,t.pcsx2_filename,t.source_kind,
                           catalog_suggest_source_kind(t.folder,?)
                       ) AS source_evidence_signature
                {from_sql}
                ORDER BY g.title COLLATE NOCASE,t.folder COLLATE NOCASE,
                         t.pcsx2_filename COLLATE NOCASE,t.id
                LIMIT ? OFFSET ?""",
            [rules_json, rules_json, *parameters, limit, offset],
        ).fetchall()
        result = []
        for raw in rows:
            row = dict(raw)
            row["metadata"] = json.loads(row.pop("metadata_json") or "{}")
            row["generated_description_match"] = bool(
                row["generated_description_match"]
            )
            result.append(row)
        return result, total

    def reject_catalog_corrections(
        self, decisions: Iterable[dict[str, Any]], *,
        folder_rules: Iterable[dict[str, str]] = (),
        cancel_event: Any = None,
        progress_callback: Any = None,
    ) -> int:
        """Persist rejection of exact description/source evidence, not future evidence."""
        selected = list(decisions)
        if len(selected) > 5000:
            raise ValueError("Review at most 5,000 catalog corrections at a time.")
        if any(not isinstance(item, dict) for item in selected):
            raise ValueError("Each catalog correction rejection must be an object.")
        texture_ids = [str(item.get("texture_id") or "") for item in selected]
        if len(set(texture_ids)) != len(texture_ids):
            raise ValueError("A texture may appear only once in a rejection batch.")
        changed = 0
        rules = [
            {"name": str(rule.get("name", "")), "source_kind": rule.get("source_kind")}
            for rule in folder_rules
            if isinstance(rule, dict) and rule.get("source_kind") in ("dump", "replacement")
        ]
        rules_json = _json(rules)
        with self.transaction() as connection:
            for index, item in enumerate(selected, 1):
                if self._scan_cancelled(cancel_event):
                    raise InterruptedError("Review canceled; no decisions were saved.")
                texture_id = str(item.get("texture_id") or "")
                row = connection.execute(
                    """SELECT id,description,metadata_json,source_kind,folder,
                              pcsx2_filename
                       FROM textures WHERE id=?""",
                    (texture_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("A reviewed texture no longer exists; refresh the review.")
                signatures = item.get("evidence_signatures")
                if not isinstance(signatures, dict) or not signatures:
                    raise ValueError("Refresh the correction evidence before rejecting it.")
                metadata = json.loads(row["metadata_json"] or "{}")
                expected: dict[str, str] = {}
                if (
                    row["description"] == _generated_folder_description(
                        row["folder"], row["pcsx2_filename"],
                    )
                    and row["description"].strip()
                    and metadata.get("description_origin")
                    != "folder_filename_suggestion"
                ):
                    expected["description"] = _catalog_correction_signature(
                        "description", row["description"], row["folder"],
                        row["pcsx2_filename"], "", "",
                    )
                source_kind = _suggest_catalog_source_kind(row["folder"], rules_json)
                if source_kind and source_kind != (row["source_kind"] or ""):
                    expected["source"] = _catalog_correction_signature(
                        "source", "", row["folder"], row["pcsx2_filename"],
                        row["source_kind"] or "", source_kind,
                    )
                if signatures != expected:
                    raise ValueError(
                        "Correction evidence changed since review; refresh before rejecting."
                    )
                for kind, signature in expected.items():
                    changed += connection.execute(
                        """INSERT OR IGNORE INTO catalog_correction_exceptions(
                               texture_id,correction_kind,evidence_signature
                           ) VALUES(?,?,?)""",
                        (texture_id, kind, signature),
                    ).rowcount
                if progress_callback is not None:
                    progress_callback(index)
            if self._scan_cancelled(cancel_event):
                raise InterruptedError("Review canceled; no decisions were saved.")
        return changed

    def apply_catalog_corrections(
        self, decisions: Iterable[dict[str, Any]], *,
        cancel_event: Any = None,
        progress_callback: Any = None,
    ) -> int:
        """Apply only explicitly reviewed, stale-checked source/provenance choices."""
        selected = list(decisions)
        if len(selected) > 5000:
            raise ValueError("Review at most 5,000 catalog corrections at a time.")
        if any(not isinstance(item, dict) for item in selected):
            raise ValueError("Each catalog correction must be an object.")
        if len({str(item.get("texture_id", "")) for item in selected}) != len(selected):
            raise ValueError("A texture may appear only once in a correction batch.")
        changed = 0
        with self.transaction() as connection:
            for index, item in enumerate(selected, 1):
                if self._scan_cancelled(cancel_event):
                    raise InterruptedError("Review canceled; no decisions were saved.")
                texture_id = str(item.get("texture_id") or "")
                row = connection.execute(
                    """SELECT id,description,metadata_json,source_kind,folder,
                              pcsx2_filename,local_path_key
                       FROM textures WHERE id=?""",
                    (texture_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("A reviewed texture no longer exists; refresh the review.")
                mark_suggestion = item.get("mark_generated_description", False)
                if type(mark_suggestion) is not bool:
                    raise ValueError("Generated-description review must be explicit.")
                source_kind = item.get("source_kind")
                if source_kind not in (None, "", "dump", "replacement"):
                    raise ValueError("Source type must be dump, replacement, unknown, or unchanged.")
                metadata = json.loads(row["metadata_json"] or "{}")
                if mark_suggestion:
                    if (
                        row["description"] != _generated_folder_description(
                            row["folder"], row["pcsx2_filename"],
                        )
                        or metadata.get("description_origin")
                        not in (None, "", "folder_filename_suggestion")
                    ):
                        raise ValueError(
                            "The description is not an unmarked generated suggestion; refresh review."
                        )
                    if metadata.get("description_origin") != "folder_filename_suggestion":
                        metadata["description_origin"] = "folder_filename_suggestion"
                        connection.execute(
                            "UPDATE textures SET metadata_json=? WHERE id=?",
                            (_json(metadata), texture_id),
                        )
                        changed += 1
                if source_kind is not None:
                    expected = item.get("expected_source_kind")
                    current = row["source_kind"] or ""
                    if expected not in ("", "dump", "replacement") or current != expected:
                        raise ValueError(
                            "The source type changed since review; refresh before applying."
                        )
                    if current != source_kind:
                        classification = {
                            "dump": "original",
                            "replacement": "replacement",
                            "": "unknown",
                        }[source_kind]
                        connection.execute(
                            "UPDATE textures SET source_kind=? WHERE id=?",
                            (source_kind, texture_id),
                        )
                        connection.execute(
                            """UPDATE texture_file_versions
                               SET source_kind=?,classification=?,
                                   classification_status=CASE WHEN ?='unknown'
                                       THEN 'unverified' ELSE 'suggested' END,
                                   dump_organization='unknown',replacement_location='unknown',
                                   workflow_status='unverified',
                                   classification_revision=classification_revision+1
                               WHERE texture_id=? AND local_path_key=?
                                 AND classification_status!='confirmed'""",
                            (
                                source_kind, classification, classification, texture_id,
                                row["local_path_key"],
                            ),
                        )
                        changed += 1
                if progress_callback is not None:
                    progress_callback(index)
            if self._scan_cancelled(cancel_event):
                raise InterruptedError("Review canceled; no decisions were saved.")
        return changed

    @staticmethod
    def _insert_atlas_region_fingerprint(
        connection: sqlite3.Connection,
        region_id: str,
        layout_sha256: str,
        item: dict[str, Any],
    ) -> None:
        fingerprint_id = uuid.uuid5(
            TEXTURE_ID_NAMESPACE,
            _json([
                "atlas-region-fingerprint", region_id, layout_sha256,
                item["algorithm"], item["version"],
            ]),
        ).hex
        connection.execute(
            "DELETE FROM atlas_region_fingerprint_bands WHERE fingerprint_id=?",
            (fingerprint_id,),
        )
        connection.execute(
            """INSERT INTO atlas_region_fingerprints(
                   id,region_id,layout_sha256,algorithm,algorithm_version,digest,
                   width,height,characteristics_json
               ) VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id)
               DO UPDATE SET digest=excluded.digest,width=excluded.width,
                             height=excluded.height,
                             characteristics_json=excluded.characteristics_json""",
            (
                fingerprint_id, region_id, layout_sha256, item["algorithm"],
                item["version"], item["digest"], item["width"], item["height"],
                _json(_portable(item.get("characteristics", {}))),
            ),
        )
        if item["algorithm"] in ("phash64", "alpha_phash64") and item["version"] == 1:
            for index in range(8):
                connection.execute(
                    """INSERT OR REPLACE INTO atlas_region_fingerprint_bands(
                           fingerprint_id,band_number,band_value
                       ) VALUES(?,?,?)""",
                    (
                        fingerprint_id, index,
                        item["digest"][index * 2:(index + 1) * 2],
                    ),
                )

    def generate_atlas_region_fingerprints(
        self,
        region_ids: Iterable[str],
        *,
        progress: Any = None,
        cancel_check: Any = None,
    ) -> dict[str, Any]:
        """Fingerprint only selected annotated crops from compatible local images."""
        selected = tuple(dict.fromkeys(str(item) for item in region_ids if str(item)))
        if not selected or len(selected) > 5000:
            raise ValueError("Select between 1 and 5,000 atlas regions.")
        from image_decoding import MAX_IMAGE_BYTES, decode_image_bytes
        from image_fingerprints import fingerprint_region_image

        result = {
            "processed": 0, "fingerprinted": 0, "unchanged": 0,
            "skipped": 0, "errors": [], "cancelled": False,
        }
        for region_id in selected:
            if self._scan_cancelled(cancel_check):
                result["cancelled"] = True
                break
            row = self.connection.execute(
                """SELECT r.id,r.file_version_id,r.reference_width,r.reference_height,
                          r.pixel_x,r.pixel_y,r.pixel_width,r.pixel_height,
                          r.layout_sha256,v.local_path,v.file_sha256,v.available
                   FROM atlas_regions r
                   LEFT JOIN texture_file_versions v ON v.id=r.file_version_id
                   WHERE r.id=?""",
                (region_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown atlas region: {region_id}.")
            if not row["file_version_id"] or not row["local_path"] or not row["available"]:
                raise ValueError(
                    "Region fingerprints require an available local reference image version."
                )
            result["processed"] += 1
            image = None
            crop = None
            try:
                import hashlib
                path = Path(row["local_path"])
                before = path.stat()
                if before.st_size > MAX_IMAGE_BYTES:
                    raise ValueError("The reference image exceeds the 8 MiB region limit.")
                with path.open("rb") as stream:
                    image_bytes = stream.read(MAX_IMAGE_BYTES + 1)
                if len(image_bytes) > MAX_IMAGE_BYTES:
                    raise ValueError("The reference image exceeds the 8 MiB region limit.")
                after = path.stat()
                if (before.st_size, before.st_mtime_ns) != (
                    after.st_size, after.st_mtime_ns,
                ):
                    raise ValueError("The reference image changed while it was being read.")
                actual_sha256 = hashlib.sha256(image_bytes).hexdigest()
                if row["file_sha256"] and row["file_sha256"] != actual_sha256:
                    raise ValueError(
                        "The reference image changed since this version was cataloged."
                    )
                if row["layout_sha256"] and actual_sha256 != row["layout_sha256"]:
                    raise ValueError(
                        "The reference image layout changed; confirm compatibility before "
                        "fingerprinting this region."
                    )
                image, _metadata = decode_image_bytes(
                    image_bytes, image_name=path.name,
                )
                if image.size != (row["reference_width"], row["reference_height"]):
                    raise ValueError(
                        "The reference image dimensions changed; review its atlas layout first."
                    )
                x, y = row["pixel_x"], row["pixel_y"]
                crop = image.crop((
                    x, y, x + row["pixel_width"], y + row["pixel_height"],
                ))
                fingerprints = fingerprint_region_image(crop)
                if self._scan_cancelled(cancel_check):
                    result["cancelled"] = True
                    break
                layout_sha256 = actual_sha256
                existing = self.connection.execute(
                    """SELECT COUNT(*) FROM atlas_region_fingerprints
                       WHERE region_id=? AND layout_sha256=?""",
                    (region_id, layout_sha256),
                ).fetchone()[0]
                with self.transaction() as connection:
                    for item in fingerprints["fingerprints"]:
                        item = {
                            **item,
                            "width": fingerprints["width"],
                            "height": fingerprints["height"],
                            "characteristics": fingerprints["characteristics"],
                        }
                        self._insert_atlas_region_fingerprint(
                            connection, region_id, layout_sha256, item,
                        )
                if existing == len(fingerprints["fingerprints"]):
                    result["unchanged"] += 1
                else:
                    result["fingerprinted"] += 1
            except (OSError, ValueError, sqlite3.Error) as error:
                result["skipped"] += 1
                result["errors"].append({"region_id": region_id, "error": str(error)})
            finally:
                if crop is not None:
                    crop.close()
                if image is not None:
                    image.close()
            if callable(progress):
                progress(
                    result["processed"], result["fingerprinted"], result["skipped"],
                )
        return result

    @_cancellable_fingerprint_search
    def search_similar_atlas_regions(
        self,
        fingerprints: dict[str, Any] | Iterable[dict[str, Any]],
        *,
        max_hamming: int = 14,
        game_serial: str = "",
        image_role: str = "any",
        limit: int = 25,
        offset: int = 0,
        candidate_limit: int | None = None,
        exclude_region_id: str = "",
        region: str = "",
        revision: str = "",
        progress_callback: Any = None,
        cancel_event: Any = None,
        result_cache_path: str | Path | None = None,
        result_cache_token: str = "",
    ) -> dict[str, Any]:
        """Search all compatible regions; similarity never decides texture identity.

        ``candidate_limit`` is accepted for compatibility but no longer truncates.
        """
        from image_fingerprints import fingerprint_bands, hamming_distance

        if not 0 <= max_hamming <= 64:
            raise ValueError("max_hamming must be between 0 and 64.")
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Search pages must contain 1–100 results and a non-negative offset.")
        if candidate_limit is not None and candidate_limit < 1:
            raise ValueError("candidate_limit must be positive when supplied.")
        if image_role not in ("any", "original", "replacement", "unknown"):
            raise ValueError("Invalid atlas image role.")
        raw_items = fingerprints.get("fingerprints", []) if isinstance(fingerprints, dict) \
            else fingerprints
        query_items = _clean_image_fingerprints(raw_items)
        query_items = [
            item for item in query_items
            if item["algorithm"] != "file_sha256"
        ]
        if not query_items:
            raise ValueError("The selected area has no supported region fingerprints.")
        query_by_algorithm: dict[str, list[dict[str, Any]]] = {}
        for item in query_items:
            query_by_algorithm.setdefault(item["algorithm"], []).append(item)
        cache_key = self._fingerprint_cache_key("atlas_regions", query_items, {
            "max_hamming": max_hamming, "game_serial": game_serial,
            "image_role": image_role, "exclude_region_id": exclude_region_id,
            "region": region, "revision": revision,
        })
        _cache_connection, cached = self._open_fingerprint_result_cache(
            result_cache_path, cache_key, result_cache_token,
        )
        if cached is not None:
            return self._fingerprint_result_page(
                offset, limit, cached["candidate_count"],
            )

        selects: list[str] = []
        parameters: list[Any] = []
        for algorithm in ("rgba_sha256", "rgb_sha256", "alpha_sha256"):
            for item in query_by_algorithm.get(algorithm, []):
                selects.append(
                    """SELECT region_id,layout_sha256 FROM atlas_region_fingerprints
                       WHERE algorithm=? AND algorithm_version=? AND digest=?"""
                )
                parameters.extend((algorithm, item["version"], item["digest"]))
        for algorithm in ("phash64", "alpha_phash64"):
            for item in query_by_algorithm.get(algorithm, []):
                if item["version"] != 1:
                    continue
                if max_hamming >= 8:
                    selects.append(
                        """SELECT region_id,layout_sha256 FROM atlas_region_fingerprints
                           WHERE algorithm=? AND algorithm_version=1"""
                    )
                    parameters.append(algorithm)
                    continue
                for band_number, band_value in enumerate(fingerprint_bands(item["digest"])):
                    selects.append(
                        """SELECT f.region_id,f.layout_sha256
                           FROM atlas_region_fingerprint_bands b
                           JOIN atlas_region_fingerprints f ON f.id=b.fingerprint_id
                           WHERE b.band_number=? AND b.band_value=?
                             AND f.algorithm=? AND f.algorithm_version=1"""
                    )
                    parameters.extend((band_number, band_value, algorithm))
        if not selects:
            raise ValueError("No compatible exact or perceptual region hashes were selected.")
        clauses = []
        filter_parameters: list[Any] = []
        if game_serial:
            serial = re.sub(r"[\s-]", "", game_serial).upper()
            normalized = (
                f"{serial[:-5]}-{serial[-5:]}"
                if re.fullmatch(r"[A-Z]{2,5}\d{5}", serial)
                else game_serial.strip().upper()
            )
            clauses.append("g.disc_serial=? COLLATE NOCASE")
            filter_parameters.append(normalized)
        if image_role != "any":
            clauses.append("r.image_role=?")
            filter_parameters.append(image_role)
        for field, value in (("region", region), ("revision", revision)):
            if value:
                clauses.append(f"g.{field}=? COLLATE NOCASE")
                filter_parameters.append(value.strip())
        if exclude_region_id:
            clauses.append("r.id!=?")
            filter_parameters.append(exclude_region_id)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        groups = self.connection.execute(
            f"""WITH indexed_candidates AS ({' UNION '.join(selects)})
                SELECT c.region_id,c.layout_sha256
                FROM indexed_candidates c
                JOIN atlas_regions r ON r.id=c.region_id
                JOIN textures t ON t.id=r.texture_id
                JOIN games g ON g.id=t.game_id
                {where}
                GROUP BY c.region_id,c.layout_sha256
                ORDER BY c.region_id,c.layout_sha256""",
            [*parameters, *filter_parameters],
        )
        self._fingerprint_search_cursor = groups
        self.connection.execute(
            """CREATE TEMP TABLE IF NOT EXISTS atlas_region_search_candidates(
                   region_id TEXT NOT NULL,layout_sha256 TEXT NOT NULL,
                   PRIMARY KEY(region_id,layout_sha256)
               )"""
        )
        self.connection.execute("DELETE FROM atlas_region_search_candidates")
        self.connection.executemany(
            """INSERT OR IGNORE INTO atlas_region_search_candidates(
                   region_id,layout_sha256
               ) VALUES(?,?)""",
            ((row["region_id"], row["layout_sha256"])
             for row in self._fingerprint_search_rows(groups, cancel_event)),
        )
        candidate_count = self.connection.execute(
            "SELECT COUNT(*) FROM atlas_region_search_candidates"
        ).fetchone()[0]
        rows = self.connection.execute(
            """SELECT f.region_id,f.layout_sha256,f.algorithm,f.algorithm_version,
                      f.digest,f.width,f.height,f.characteristics_json,
                      r.texture_id,r.name,r.description,r.image_role,
                      r.pixel_x,r.pixel_y,r.pixel_width,r.pixel_height,
                      t.pcsx2_identifier,t.pcsx2_filename,g.id AS game_id,g.title AS game,
                      g.disc_serial AS game_serial,g.region AS game_region,
                      g.revision AS game_revision,
                      v.id AS version_id,v.local_path,v.classification
               FROM atlas_region_search_candidates c
               JOIN atlas_region_fingerprints f
                 ON f.region_id=c.region_id AND f.layout_sha256=c.layout_sha256
               JOIN atlas_regions r ON r.id=f.region_id
               JOIN textures t ON t.id=r.texture_id
               JOIN games g ON g.id=t.game_id
               LEFT JOIN texture_file_versions v ON v.id=r.file_version_id
               ORDER BY r.id,f.layout_sha256,f.algorithm,f.algorithm_version"""
        )
        self._fingerprint_search_cursor = rows
        def candidates():
            for _key, group in groupby(
                rows, lambda row: (row["region_id"], row["layout_sha256"])
            ):
                row = next(group)
                candidate = {
                    "region_id": row["region_id"],
                    "layout_sha256": row["layout_sha256"],
                    "texture_id": row["texture_id"],
                    "name": row["name"],
                    "description": row["description"],
                    "image_role": row["image_role"],
                    "bounds": (
                        row["pixel_x"], row["pixel_y"],
                        row["pixel_width"], row["pixel_height"],
                    ),
                    "pcsx2_identifier": row["pcsx2_identifier"],
                    "pcsx2_filename": row["pcsx2_filename"],
                    "game_id": row["game_id"],
                    "game": row["game"],
                    "game_serial": row["game_serial"],
                    "game_region": row["game_region"],
                    "game_revision": row["game_revision"],
                    "version_id": row["version_id"],
                    "local_path": row["local_path"] or "",
                    "classification": row["classification"] or row["image_role"],
                    "fingerprints": {},
                }
                for fingerprint in self._fingerprint_group_rows(row, group):
                    self._retain_search_fingerprint(candidate["fingerprints"], fingerprint["algorithm"], {
                        "version": fingerprint["algorithm_version"],
                        "digest": fingerprint["digest"],
                        "width": fingerprint["width"],
                        "height": fingerprint["height"],
                        "characteristics": json.loads(fingerprint["characteristics_json"]),
                    }, query_by_algorithm)
                yield candidate
        self._prepare_fingerprint_results()
        for processed, candidate in enumerate(candidates(), 1):
            self._fingerprint_search_progress(
                processed, candidate_count, progress_callback, cancel_event,
            )
            evidence = []
            distances = []
            for algorithm, label in (
                ("rgba_sha256", "Exact RGBA region pixels"),
                ("rgb_sha256", "Exact RGB region pixels"),
                ("alpha_sha256", "Exact region alpha channel"),
            ):
                query_values = {
                    (item["version"], item["digest"])
                    for item in query_by_algorithm.get(algorithm, [])
                }
                target_values = {
                    (item["version"], item["digest"])
                    for item in candidate["fingerprints"].get(algorithm, [])
                }
                if query_values.intersection(target_values):
                    evidence.append(label)
            for algorithm, label in (
                ("phash64", "Perceptual region pattern"),
                ("alpha_phash64", "Region transparency pattern"),
            ):
                query_values = [
                    item["digest"] for item in query_by_algorithm.get(algorithm, [])
                    if item["version"] == 1
                ]
                target_values = [
                    item["digest"] for item in candidate["fingerprints"].get(algorithm, [])
                    if item["version"] == 1
                ]
                distance = min(
                    (hamming_distance(left, right) for left in query_values
                     for right in target_values),
                    default=None,
                )
                if distance is not None and distance <= max_hamming:
                    evidence.append(f"{label} distance {distance}/64")
                    distances.append(distance)
            if not evidence:
                continue
            exact = any(item.startswith(("Exact RGBA", "Exact RGB"))
                        for item in evidence)
            candidate["similarity"] = (
                100.0 if exact else round(
                    100.0 - min(distances) * 100.0 / 64.0, 1,
                ) if distances else 0.0
            )
            candidate["evidence"] = evidence
            candidate.pop("fingerprints")
            self._store_fingerprint_result(candidate, (
                candidate["game"].casefold(), candidate["name"].casefold(),
                candidate["texture_id"], candidate["region_id"], candidate["layout_sha256"],
            ))
        cache_connection = getattr(
            self, "_fingerprint_search_cache_connection", None
        )
        if cache_connection is not None:
            result_count = cache_connection.execute(
                "SELECT COUNT(*) FROM fingerprint_search_results"
            ).fetchone()[0]
            cache_connection.execute(
                """UPDATE fingerprint_search_cache
                   SET candidate_count=?,result_count=?,complete=1 WHERE id=1""",
                (candidate_count, result_count),
            )
            cache_connection.commit()
        return self._fingerprint_result_page(offset, limit, candidate_count)

    def _record_atlas_region_revision(
        self,
        connection: sqlite3.Connection,
        region_id: str,
        contributor_id: str | None = None,
        *,
        state: dict[str, Any] | None = None,
        deleted: bool = False,
    ) -> None:
        snapshot = state if state is not None else self.atlas_region_state(region_id)
        if snapshot is None:
            return
        revision = connection.execute(
            """SELECT COALESCE(MAX(revision),0)+1 FROM atlas_region_revisions
               WHERE region_id=?""",
            (region_id,),
        ).fetchone()[0]
        payload = {
            "deleted": deleted,
            "region": dict(snapshot["region"]),
            "entities": snapshot["entities"],
            "categories": snapshot["categories"],
        }
        payload["region"].pop("file_version_id", None)
        status = payload["region"].get("confirmation_status", "unverified")
        if not deleted:
            connection.execute(
                "UPDATE atlas_regions SET revision=? WHERE id=?", (revision, region_id)
            )
        connection.execute(
            """INSERT INTO atlas_region_revisions(
                   region_id,contributor_id,revision,payload_json,confirmation_status
               ) VALUES(?,?,?,?,?)""",
            (
                region_id, contributor_id or payload["region"].get("contributor_id"),
                revision, _json(_portable(payload)), status,
            ),
        )

    def restore_atlas_region_state(
        self,
        region_id: str,
        state: dict[str, Any] | None,
        *,
        expected_state: dict[str, Any] | None,
    ) -> None:
        """Restore one annotation atomically, rejecting edits made after the history action."""
        with self.transaction() as connection:
            current = self.atlas_region_state(region_id)
            comparable_current = json.loads(_json(current)) if current is not None else None
            comparable_expected = (
                json.loads(_json(expected_state)) if expected_state is not None else None
            )
            for snapshot in (comparable_current, comparable_expected):
                if snapshot is not None:
                    snapshot["region"].pop("revision", None)
                    snapshot["region"].pop("updated_at", None)
            if comparable_current != comparable_expected:
                raise ValueError(
                    "The atlas region changed after this action; undo/redo was cancelled."
                )
            connection.execute("DELETE FROM atlas_regions WHERE id=?", (region_id,))
            if state is None:
                self._record_atlas_region_revision(
                    connection, region_id, state=expected_state, deleted=True,
                )
                return
            row = state.get("region")
            entities = state.get("entities")
            categories = state.get("categories")
            fingerprints = state.get("fingerprints", [])
            if (not isinstance(row, dict) or row.get("id") != region_id
                    or not isinstance(entities, list) or not isinstance(categories, list)
                    or not isinstance(fingerprints, list)):
                raise ValueError("Invalid atlas region history state.")
            fields = (
                "id", "texture_id", "file_version_id", "image_role", "layout_sha256",
                "reference_width", "reference_height", "x_norm", "y_norm", "width_norm",
                "height_norm", "pixel_x", "pixel_y", "pixel_width", "pixel_height", "name",
                "description", "usage_context", "confirmation_status", "layout_status",
                "compatible_layout_hashes_json", "tags_json", "visible", "contributor_id",
                "revision", "created_at", "updated_at", "metadata_json",
            )
            connection.execute(
                f"INSERT INTO atlas_regions({','.join(fields)}) "
                f"VALUES({','.join('?' for _ in fields)})",
                tuple(row[field] for field in fields),
            )
            for link in entities:
                connection.execute(
                    """INSERT INTO atlas_region_entities(
                           region_id,entity_id,role_id,usage_context,
                           confirmation_status,contributor_id
                       ) VALUES(?,?,?,?,?,?)""",
                    tuple(link[key] for key in (
                        "region_id", "entity_id", "role_id", "usage_context",
                        "confirmation_status", "contributor_id",
                    )),
                )
            for link in categories:
                connection.execute(
                    """INSERT INTO atlas_region_categories(
                           region_id,category_id,confirmation_status,contributor_id
                       ) VALUES(?,?,?,?)""",
                    tuple(link[key] for key in (
                        "region_id", "category_id", "confirmation_status", "contributor_id",
                    )),
                )
            for fingerprint in fingerprints:
                self._insert_atlas_region_fingerprint(
                    connection,
                    region_id,
                    fingerprint["layout_sha256"],
                    {
                        "algorithm": fingerprint["algorithm"],
                        "version": fingerprint["algorithm_version"],
                        "digest": fingerprint["digest"],
                        "width": fingerprint["width"],
                        "height": fingerprint["height"],
                        "characteristics": fingerprint["characteristics"],
                    },
                )
            self._refresh_atlas_region_search(connection, region_id)
            self._record_atlas_region_revision(connection, region_id)

    def query_entity_textures(
        self, entity_id: str, *, include_nested: bool = False,
        usage_context: str | None = None, role: str | None = None,
        limit: int = 100, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        if limit < 1 or offset < 0:
            raise ValueError("limit must be positive and offset must be non-negative.")
        recursive = (
            """WITH RECURSIVE collection_entities(id) AS (
                   SELECT ?
                   UNION
                   SELECT r.source_entity_id FROM entity_relationships r
                   JOIN collection_entities parent ON parent.id=r.target_entity_id
                   JOIN entity_relation_types rt ON rt.name=r.relation_type
                   WHERE rt.hierarchical=1
               )"""
            if include_nested else
            "WITH collection_entities(id) AS (SELECT ?)"
        )
        links = recursive + """ , region_links(texture_id,entity_id,role_name,usage_context) AS (
                    SELECT a.texture_id,a.entity_id,r.name,a.usage_context
                    FROM texture_entity_associations a
                    JOIN texture_roles r ON r.id=a.role_id
                    UNION ALL
                    SELECT ar.texture_id,re.entity_id,r.name,re.usage_context
                    FROM atlas_region_entities re
                    JOIN atlas_regions ar ON ar.id=re.region_id
                    JOIN texture_roles r ON r.id=re.role_id
                ), matching_textures(texture_id) AS (
                    SELECT DISTINCT links.texture_id
                    FROM region_links links
                    JOIN collection_entities ce ON ce.id=links.entity_id
                    WHERE (? IS NULL OR links.usage_context=?)
                      AND (? IS NULL OR links.role_name=? COLLATE NOCASE)
                )"""
        filters = (entity_id, usage_context, usage_context, role, role)
        count = self.connection.execute(
            links + " SELECT COUNT(*) FROM matching_textures", filters,
        ).fetchone()[0]
        rows = self.connection.execute(
            links + f"""
                SELECT t.*,g.title AS game,g.disc_serial AS game_serial,
                       g.executable_crc,g.region,g.revision,
                       ({documentation_status_sql("t")}) AS documentation_status,
                       GROUP_CONCAT(DISTINCT links.role_name) AS texture_roles,
                       GROUP_CONCAT(DISTINCT NULLIF(links.usage_context,'')) AS usage_contexts,
                       MAX(CASE WHEN links.entity_id=? THEN 1 ELSE 0 END) AS direct_association
                FROM region_links links
                JOIN collection_entities ce ON ce.id=links.entity_id
                JOIN matching_textures matched ON matched.texture_id=links.texture_id
                JOIN textures t ON t.id=links.texture_id
                JOIN games g ON g.id=t.game_id
                GROUP BY t.id
                ORDER BY t.description COLLATE NOCASE,t.pcsx2_filename COLLATE NOCASE,t.id
                LIMIT ? OFFSET ?""",
            (*filters, entity_id, limit, offset),
        )
        return [
            {
                **self._row_to_record(row),
                "texture_roles": row["texture_roles"] or "",
                "usage_contexts": row["usage_contexts"] or "",
                "direct_association": bool(row["direct_association"]),
            }
            for row in rows
        ], count

    def find_duplicate(self, raw: dict[str, Any]) -> dict[str, Any] | None:
        record = _clean_record(raw)
        clauses = ["g.disc_serial=?" if record["game_serial"] else
                   "g.disc_serial='' AND g.title=? COLLATE NOCASE"]
        params: list[Any] = [record["game_serial"] or record["game"]]
        if record["pcsx2_identifier_explicit"]:
            clauses.append("t.pcsx2_identifier=? COLLATE NOCASE")
            params.append(record["pcsx2_identifier"])
        elif record["file_sha256"]:
            clauses.append("t.file_sha256=?")
            params.append(record["file_sha256"])
        else:
            clauses.append("t.local_path_key=?")
            params.append(_path_key(record["path"]))
        rows = self.connection.execute(
            """SELECT t.id FROM textures t JOIN games g ON g.id=t.game_id
               WHERE """ + " AND ".join(f"({clause})" for clause in clauses) +
            " ORDER BY t.id",
            params,
        ).fetchall()
        for row in rows:
            candidate = self.get_texture(row["id"])
            if (
                not record["pcsx2_identifier_explicit"]
                or (
                    self._same_texture_key(candidate, record)
                    and self._scan_release_status(record, candidate) == "match"
                )
            ):
                return candidate
        return None

    def game_choices(self) -> list[tuple[str, tuple[str, str]]]:
        """Return bounded selector labels and their (identity kind, value) keys."""
        identities: dict[tuple[str, str], list[str]] = {}
        for row in self.connection.execute(
            """SELECT DISTINCT title, disc_serial FROM games
               ORDER BY title COLLATE NOCASE, disc_serial COLLATE NOCASE"""
        ):
            key = ("serial", row["disc_serial"]) if row["disc_serial"] else ("name", row["title"])
            identities.setdefault(key, []).append(row["title"])
        labels: list[tuple[str, tuple[str, str]]] = []
        used = {"All games"}
        for identity in sorted(identities):
            kind, value = identity
            title = min(
                identities[identity],
                key=lambda name: (
                    kind == "serial" and name.casefold() in ("unassigned", value.casefold()),
                    name.casefold(), name,
                ),
            )
            label = title
            if kind == "serial" and value not in title:
                label = f"{title} ({value})"
            candidate, suffix_index = label, 0
            while candidate in used:
                suffix_index += 1
                suffix = "no serial" if kind == "name" else value
                candidate = f"{label} [{suffix}]" if suffix_index == 1 \
                    else f"{label} [{suffix} {suffix_index}]"
            used.add(candidate)
            labels.append((candidate, identity))
        return sorted(labels, key=lambda item: (item[0].casefold(), item[0]))

    @staticmethod
    def _game_identity_where(identity: tuple[str, str]) -> tuple[str, tuple[str, ...]]:
        kind, value = identity
        if kind == "serial":
            return "g.disc_serial=?", (value,)
        if kind == "name":
            return "g.disc_serial='' AND g.title=?", (value,)
        raise ValueError("Invalid game identity.")

    def game_group_summary(self, identity: tuple[str, str]) -> dict[str, Any]:
        clause, parameters = self._game_identity_where(identity)
        row = self.connection.execute(
            f"""SELECT MIN(g.title) AS title, MIN(g.disc_serial) AS disc_serial,
                       MIN(g.executable_crc) AS executable_crc,
                       MIN(g.region) AS region, MIN(g.revision) AS revision,
                       COUNT(t.id) AS texture_count
                FROM games g JOIN textures t ON t.game_id=g.id WHERE {clause}""",
            parameters,
        ).fetchone()
        if row is None or not row["texture_count"]:
            raise ValueError("The selected game is no longer in this catalog.")
        return dict(row)

    def update_game_group(
        self, identity: tuple[str, str], fields: dict[str, str]
    ) -> int:
        """Correct a game's title, serial, or release metadata atomically."""
        allowed = {"game", "game_serial", "region", "executable_crc", "revision"}
        if not fields or set(fields) - allowed:
            raise ValueError("Unsupported game correction fields.")
        clause, parameters = self._game_identity_where(identity)
        summary = self.game_group_summary(identity)
        title = str(fields.get("game", summary["title"])).strip()
        serial = str(fields.get("game_serial", summary["disc_serial"])).strip().upper()
        if not title:
            raise ValueError("Game title must not be blank.")
        if serial:
            normalized = re.sub(r"[\s_.-]", "", serial)
            if not re.fullmatch(r"[A-Z]{2,5}\d{5}", normalized):
                raise ValueError(f"Invalid game serial: {serial}")
            serial = f"{normalized[:-5]}-{normalized[-5:]}"

        with self.transaction() as connection:
            old_games = connection.execute(
                f"SELECT * FROM games g WHERE {clause} ORDER BY id", parameters
            ).fetchall()
            if not old_games:
                raise ValueError("The selected game is no longer in this catalog.")
            old_ids = tuple(row["id"] for row in old_games)
            connection.execute(
                "CREATE TEMP TABLE IF NOT EXISTS correction_game_ids(id TEXT PRIMARY KEY)"
            )
            connection.execute("DELETE FROM correction_game_ids")
            connection.executemany(
                "INSERT INTO correction_game_ids(id) VALUES (?)", ((item,) for item in old_ids)
            )
            if (identity[0] == "name" and serial) or (
                identity[0] == "serial" and serial != identity[1]
            ) or any(key in fields for key in ("region", "executable_crc", "revision")):
                for game in old_games:
                    crc = fields.get("executable_crc", game["executable_crc"])
                    region = fields.get("region", game["region"])
                    release_revision = fields.get("revision", game["revision"])
                    collision = connection.execute(
                        """SELECT 1 FROM textures source
                           JOIN correction_game_ids selected ON selected.id=source.game_id
                           JOIN textures target ON target.pcsx2_identifier=source.pcsx2_identifier
                                COLLATE NOCASE
                              AND target.pcsx2_filename=source.pcsx2_filename COLLATE NOCASE
                           JOIN games target_game ON target_game.id=target.game_id
                           WHERE target_game.disc_serial=?
                             AND target_game.executable_crc=?
                             AND target_game.region=? COLLATE NOCASE
                             AND target_game.revision=? COLLATE NOCASE
                             AND target.id NOT IN (
                                 SELECT id FROM textures WHERE game_id IN
                                 (SELECT id FROM correction_game_ids)
                             )
                           LIMIT 1""",
                        (serial, crc, region, release_revision),
                    ).fetchone()
                    if collision is not None:
                        raise ValueError(
                            "This correction collides with an existing replacement target. "
                            "No records were changed."
                        )

            changed = 0
            for old_game in old_games:
                crc = fields.get("executable_crc", old_game["executable_crc"])
                region = fields.get("region", old_game["region"])
                release_revision = fields.get("revision", old_game["revision"])
                target_id = self._game_id({
                    "game": title, "game_serial": serial, "executable_crc": crc,
                    "region": region, "revision": release_revision,
                })
                aliases = connection.execute(
                    "SELECT title, normalized_title FROM game_titles WHERE game_id=?",
                    (old_game["id"],),
                ).fetchall()
                connection.execute(
                    """INSERT INTO games(id, title, disc_serial, executable_crc, region, revision)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET title=excluded.title,
                           disc_serial=excluded.disc_serial""",
                    (target_id, title, serial, crc, region, release_revision),
                )
                connection.executemany(
                    "INSERT OR IGNORE INTO game_titles(game_id,title,normalized_title) "
                    "VALUES (?,?,?)",
                    ((target_id, row["title"], row["normalized_title"]) for row in aliases),
                )
                connection.execute(
                    "INSERT OR IGNORE INTO game_titles(game_id,title,normalized_title) "
                    "VALUES (?,?,?)",
                    (target_id, title, title.casefold()),
                )
                for texture in connection.execute(
                    "SELECT id FROM textures WHERE game_id=? ORDER BY id", (old_game["id"],)
                ):
                    texture_id = texture["id"]
                    connection.execute(
                        "UPDATE textures SET game_id=? WHERE id=?", (target_id, texture_id)
                    )
                    refreshed = self.get_texture(texture_id)
                    search_content = self._searchable(refreshed)
                    connection.execute("DELETE FROM search_terms WHERE texture_id=?", (texture_id,))
                    connection.executemany(
                        "INSERT OR IGNORE INTO search_terms(texture_id,term) VALUES (?,?)",
                        ((texture_id, term.casefold())
                         for term in TOKEN_RE.findall(search_content)),
                    )
                    if self.fts5_available:
                        connection.execute(
                            "DELETE FROM texture_search WHERE texture_id=?", (texture_id,)
                        )
                        connection.execute(
                            "INSERT INTO texture_search(texture_id,content) VALUES (?,?)",
                            (texture_id, search_content),
                        )
                    before = {
                        "game": old_game["title"], "game_serial": old_game["disc_serial"],
                        "executable_crc": old_game["executable_crc"],
                        "region": old_game["region"], "revision": old_game["revision"],
                    }
                    after = {
                        "game": title, "game_serial": serial, "executable_crc": crc,
                        "region": region, "revision": release_revision,
                    }
                    if before != after:
                        revision_number = connection.execute(
                            "SELECT COALESCE(MAX(revision),0)+1 FROM record_revisions "
                            "WHERE texture_id=?", (texture_id,)
                        ).fetchone()[0]
                        connection.execute(
                            """INSERT INTO record_revisions(
                                   texture_id, revision, payload_json, moderation_status
                               ) VALUES (?, ?, ?, 'unreviewed')""",
                            (texture_id, revision_number, _json({
                                "before": before, "after": after, "source": "game correction",
                            })),
                        )
                        changed += 1
            connection.execute(
                """DELETE FROM games
                   WHERE id IN (SELECT id FROM correction_game_ids)
                     AND NOT EXISTS (SELECT 1 FROM textures WHERE textures.game_id=games.id)"""
            )
            connection.execute("DELETE FROM correction_game_ids")
            return changed

    def serial_title_suggestions(self) -> dict[str, str]:
        titles: dict[str, dict[str, str]] = {}
        for row in self.connection.execute(
            """SELECT disc_serial, title FROM games WHERE disc_serial!=''
               ORDER BY title COLLATE NOCASE"""
        ):
            serial, title = row["disc_serial"], row["title"].strip()
            if not title or title.casefold() == "unassigned" or title.casefold() == serial.casefold():
                continue
            titles.setdefault(serial, {}).setdefault(title.casefold(), title)
        return {
            serial: next(iter(names.values()))
            for serial, names in titles.items() if len(names) == 1
        }

    def register_contributor(self, contributor_id: str, display_name: str) -> None:
        contributor_id = contributor_id.strip()
        display_name = display_name.strip()
        if not contributor_id or not display_name:
            raise ValueError("Contributor id and display name must not be blank.")
        with self.transaction() as connection:
            connection.execute(
                """INSERT INTO contributors(id, display_name) VALUES (?, ?)
                   ON CONFLICT(id) DO UPDATE SET display_name=excluded.display_name""",
                (contributor_id, display_name),
            )

    def record_revision(
        self,
        texture_id: str,
        payload: dict[str, Any],
        contributor_id: str | None = None,
        moderation_status: str = "unreviewed",
    ) -> int:
        if not isinstance(payload, dict):
            raise ValueError("Revision payload must be an object.")
        if moderation_status not in ("unreviewed", "accepted", "rejected"):
            raise ValueError("Unsupported moderation status.")
        payload_json = _json(payload)
        with self.transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM textures WHERE id=?", (texture_id,)
            ).fetchone() is None:
                raise ValueError("Cannot record a revision for an unknown texture.")
            if contributor_id and connection.execute(
                "SELECT 1 FROM contributors WHERE id=?", (contributor_id,)
            ).fetchone() is None:
                raise ValueError("Register the contributor before recording a revision.")
            revision = connection.execute(
                "SELECT COALESCE(MAX(revision), 0) + 1 FROM record_revisions WHERE texture_id=?",
                (texture_id,),
            ).fetchone()[0]
            connection.execute(
                """INSERT INTO record_revisions(
                       texture_id, contributor_id, revision, payload_json, moderation_status
                   ) VALUES (?, ?, ?, ?, ?)""",
                (texture_id, contributor_id, revision, payload_json, moderation_status),
            )
        return int(revision)

    def revision_history(self, texture_id: str) -> list[dict[str, Any]]:
        return [
            {
                **dict(row),
                "payload": json.loads(row["payload_json"]),
            }
            for row in self.connection.execute(
                """SELECT id, texture_id, contributor_id, revision, created_at,
                          payload_json, moderation_status
                   FROM record_revisions WHERE texture_id=? ORDER BY revision""",
                (texture_id,),
            )
        ]

    def revisions_since(self, revision_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        if revision_id < 0 or limit < 1:
            raise ValueError("revision_id must be non-negative and limit must be positive.")
        rows = self.connection.execute(
            """SELECT id, texture_id, contributor_id, revision, created_at,
                      payload_json, moderation_status
               FROM record_revisions WHERE id>? ORDER BY id LIMIT ?""",
            (revision_id, limit),
        )
        return [
            {**dict(row), "payload": json.loads(row["payload_json"])}
            for row in rows
        ]

    def import_manifest(
        self, filename: str | Path, *, source_identity_fallback: str | None = None,
    ) -> int:
        """Import v1 metadata transactionally, including optional file versions.

        Versions refer only to texture IDs and matching release/target fields in this
        manifest. Imported versions have no local file; version-specific notes and
        evidence beyond source_kind and classification_status cannot be represented
        by the current schema. Older texture-level fingerprints cannot be assigned
        to versions without evidence.
        """
        encyclopedia_fields = (
            "entity_types", "roles", "categories", "entity_relation_types", "entities",
            "entity_aliases", "entity_games", "entity_relationships", "entity_categories",
            "texture_categories", "texture_entity_associations", "entity_revisions",
            "atlas_regions", "atlas_region_entities", "atlas_region_categories",
            "atlas_region_revisions", "atlas_region_fingerprints",
        )
        with tempfile.TemporaryDirectory(prefix="ps2tdb-manifest-") as temporary:
            spool = sqlite3.connect(Path(temporary) / "manifest.sqlite")
            spool.row_factory = sqlite3.Row
            try:
                spool.execute("PRAGMA cache_size=-2048")
                spool.execute(
                    """CREATE TABLE manifest_items(
                           array_name TEXT NOT NULL, ordinal INTEGER NOT NULL,
                           payload TEXT NOT NULL, processed INTEGER NOT NULL DEFAULT 0,
                           PRIMARY KEY(array_name,ordinal)
                       )"""
                )
                spool.execute(
                    "CREATE TABLE manifest_texture_ids(id TEXT PRIMARY KEY)"
                )
                spool.execute(
                    "CREATE TABLE manifest_contributors(id TEXT PRIMARY KEY,display_name TEXT)"
                )
                spool.execute(
                    """CREATE TABLE manifest_revisions(
                           texture_id TEXT NOT NULL, revision INTEGER NOT NULL,
                           contributor_id TEXT, created_at TEXT NOT NULL, payload TEXT NOT NULL,
                           moderation_status TEXT NOT NULL,
                           PRIMARY KEY(texture_id,revision)
                       )"""
                )
                with Path(filename).open(encoding="utf-8") as stream:
                    scalars, array_lengths = _ManifestJSONReader(stream, spool).read()
                arrays = {
                    name: _ManifestJSONArray(spool, name, length)
                    for name, length in array_lengths.items()
                }
                for name in (
                    "folders", "contributors", "revisions", "texture_file_versions",
                    *encyclopedia_fields,
                ):
                    if name not in scalars:
                        arrays.setdefault(name, _ManifestJSONArray(spool, name, 0))
                data = {**scalars, **arrays}

                def manifest_array(name: str) -> Sequence:
                    value = data.get(name, [])
                    if not isinstance(value, _ManifestJSONArray):
                        raise ValueError("Unsupported or malformed contribution manifest.")
                    return value

                if (type(data.get("manifest_version")) is not int
                        or data["manifest_version"] != MANIFEST_VERSION
                        or "textures" not in arrays):
                    raise ValueError("Unsupported or malformed contribution manifest.")
                for name in (
                    "folders", "contributors", "revisions", "texture_file_versions",
                    *encyclopedia_fields,
                ):
                    manifest_array(name)
                for folder in arrays.get("folders", ()):
                    if not isinstance(folder, str):
                        raise ValueError("Manifest folders must be strings.")

                for contributor in arrays.get("contributors", ()):
                    if (not isinstance(contributor, dict)
                            or not isinstance(contributor.get("id"), str)
                            or not contributor["id"].strip()
                            or not isinstance(contributor.get("display_name"), str)
                            or not contributor["display_name"].strip()):
                        raise ValueError("Malformed contributor in contribution manifest.")
                    contributor_id = contributor["id"].strip()
                    display_name = contributor["display_name"].strip()
                    previous = spool.execute(
                        "SELECT display_name FROM manifest_contributors WHERE id=?",
                        (contributor_id,),
                    ).fetchone()
                    if previous and previous["display_name"] != display_name:
                        raise ValueError("Contributor identity conflicts within the manifest.")
                    spool.execute(
                        "INSERT OR IGNORE INTO manifest_contributors(id,display_name) VALUES (?,?)",
                        (contributor_id, display_name),
                    )
                    existing = self.connection.execute(
                        "SELECT display_name FROM contributors WHERE id=?", (contributor_id,)
                    ).fetchone()
                    if existing and existing["display_name"] != display_name:
                        raise ValueError("Contributor identity conflicts with existing metadata.")

                for revision in arrays.get("revisions", ()):
                    if (not isinstance(revision, dict)
                            or not isinstance(revision.get("texture_id"), str)
                            or type(revision.get("revision")) is not int
                            or revision["revision"] < 1
                            or not isinstance(revision.get("payload"), dict)
                            or revision.get("moderation_status", "unreviewed")
                            not in ("unreviewed", "accepted", "rejected")
                            or not isinstance(revision.get("created_at"), str)
                            or (revision.get("contributor_id") is not None
                                and not isinstance(revision.get("contributor_id"), str))):
                        raise ValueError("Malformed revision in contribution manifest.")
                    texture_id = revision["texture_id"]
                    contributor_id = revision.get("contributor_id")
                    if (spool.execute(
                            "SELECT 1 FROM manifest_texture_ids WHERE id=?", (texture_id,)
                        ).fetchone() is None and self.get_texture(texture_id) is None):
                        raise ValueError("Manifest revision refers to a missing texture.")
                    if contributor_id and spool.execute(
                            "SELECT 1 FROM manifest_contributors WHERE id=?", (contributor_id,)
                    ).fetchone() is None and self.connection.execute(
                            "SELECT 1 FROM contributors WHERE id=?", (contributor_id,)
                    ).fetchone() is None:
                        raise ValueError("Manifest revision refers to a missing contributor.")
                    values = (
                        contributor_id, revision["created_at"],
                        _json(_portable(revision["payload"])),
                        revision.get("moderation_status", "unreviewed"),
                    )
                    try:
                        spool.execute(
                            """INSERT INTO manifest_revisions(
                                   texture_id,revision,contributor_id,created_at,payload,
                                   moderation_status
                               ) VALUES (?,?,?,?,?,?)""",
                            (texture_id, revision["revision"], *values),
                        )
                    except sqlite3.IntegrityError:
                        previous = spool.execute(
                            """SELECT contributor_id,created_at,payload,moderation_status
                               FROM manifest_revisions WHERE texture_id=? AND revision=?""",
                            (texture_id, revision["revision"]),
                        ).fetchone()
                        if tuple(previous) != values:
                            raise ValueError("Revision history conflicts within the manifest.")
                    existing = self.connection.execute(
                        """SELECT contributor_id, created_at, payload_json, moderation_status
                           FROM record_revisions WHERE texture_id=? AND revision=?""",
                        (texture_id, revision["revision"]),
                    ).fetchone()
                    if existing:
                        existing_values = (
                            existing["contributor_id"], existing["created_at"],
                            _json(_portable(json.loads(existing["payload_json"]))),
                            existing["moderation_status"],
                        )
                        if existing_values != values:
                            raise ValueError(
                                "Revision history conflicts with existing catalog data."
                            )

                def records() -> Iterator[dict[str, Any]]:
                    for raw in arrays["textures"]:
                        record = dict(raw)
                        if "texture_file_versions" in array_lengths:
                            fingerprints = _clean_image_fingerprints(record.get("fingerprints", []))
                            for fingerprint in fingerprints:
                                fingerprint["characteristics"] = (
                                    _portable_fingerprint_characteristics(
                                        fingerprint["characteristics"]
                                    )
                                )
                            record["fingerprints"] = fingerprints
                        # A portable contribution cannot establish local file state.
                        # In particular, do not let local_path supply a missing filename.
                        for field in (
                            "path", "local_path", "file_mtime_ns",
                            "file_ctime_ns", "file_inode",
                        ):
                            record.pop(field, None)
                        existing = self.get_texture(str(record.get("id") or ""))
                        if existing is not None:
                            # Portable manifests omit local paths; retain the recipient's path
                            # while checking the rest of the record for an exact idempotent import.
                            cleaned = _clean_record(record)
                            cleaned["path"] = existing["path"]
                            if "texture_file_versions" in array_lengths:
                                existing["fingerprints"] = self.image_fingerprints(
                                    str(record["id"]), texture_level_only=True
                                )
                            existing_cleaned = _clean_record(existing)
                            if "texture_file_versions" in array_lengths:
                                for fingerprint in existing_cleaned["fingerprints"]:
                                    fingerprint["characteristics"] = (
                                        _portable_fingerprint_characteristics(
                                            fingerprint["characteristics"]
                                        )
                                    )
                            # Fingerprints may appear both at texture and file-version
                            # scope after import; their portable evidence is identical.
                            for item in (cleaned, existing_cleaned):
                                fingerprints = {
                                    _json(_portable(fingerprint))
                                    for fingerprint in item["fingerprints"]
                                }
                                item["fingerprints"] = [
                                    json.loads(value) for value in sorted(fingerprints)
                                ]
                            if self._import_fingerprint(_portable(cleaned)) != self._import_fingerprint(
                                _portable(existing_cleaned)
                            ):
                                raise sqlite3.IntegrityError(
                                    "Texture record id conflicts with existing metadata: "
                                    f"{record['id']}"
                                )
                            continue
                        yield record

                with self.transaction() as connection:
                    if source_identity_fallback is not None:
                        self._set_catalog_identity(
                            scalars.get("source_catalog_id") or source_identity_fallback
                        )
                    count = self.import_records(records(), arrays.get("folders", ()))
                    self._import_manifest_file_versions(
                        connection, arrays["texture_file_versions"], spool
                    )
                    for contributor in arrays.get("contributors", ()):
                        connection.execute(
                            "INSERT OR IGNORE INTO contributors(id,display_name) VALUES (?,?)",
                            (contributor["id"].strip(), contributor["display_name"].strip()),
                        )
                    for revision in arrays.get("revisions", ()):
                        values = spool.execute(
                            """SELECT contributor_id,created_at,payload,moderation_status
                               FROM manifest_revisions WHERE texture_id=? AND revision=?""",
                            (revision["texture_id"], revision["revision"]),
                        ).fetchone()
                        existing = connection.execute(
                            """SELECT 1 FROM record_revisions
                               WHERE texture_id=? AND revision=?""",
                            (revision["texture_id"], revision["revision"]),
                        ).fetchone()
                        if existing:
                            continue
                        connection.execute(
                            """INSERT INTO record_revisions(
                                   texture_id, contributor_id, revision, created_at,
                                   payload_json, moderation_status
                               ) VALUES (?, ?, ?, ?, ?, ?)""",
                            (revision["texture_id"], values["contributor_id"],
                             revision["revision"], values["created_at"],
                             values["payload"], values["moderation_status"]),
                        )
                    self._import_entity_metadata(data)
                return count
            finally:
                spool.close()

    def _import_manifest_file_versions(
        self, connection: sqlite3.Connection, versions: Sequence, spool: sqlite3.Connection,
    ) -> None:
        """Store shareable versions as unavailable, without matching on hashes or paths."""
        spool.execute("CREATE TABLE manifest_version_ids(id TEXT PRIMARY KEY)")
        columns = (
            "texture_id", *HASH_FIELDS, "width", "height", "image_format", "alpha",
            "transparency_json", "palette_json", "mipmap_count", "source_kind",
            "classification", "classification_status", "dump_organization",
            "replacement_location", "workflow_status", "file_size", "notes", "confidence",
            "provenance_json",
        )
        for item in versions:
            if not isinstance(item, dict):
                raise ValueError("Malformed texture file version.")
            version_id, texture_id = item.get("id"), item.get("texture_id")
            if (not isinstance(version_id, str) or not version_id.strip()
                    or not isinstance(texture_id, str) or not texture_id.strip()
                    or spool.execute(
                        "SELECT 1 FROM manifest_texture_ids WHERE id=?", (texture_id,)
                    ).fetchone() is None):
                raise ValueError("Texture file version requires an exact manifest texture.")
            texture = connection.execute(
                """SELECT g.title AS game,g.disc_serial AS game_serial,g.executable_crc,
                          g.region,g.revision,t.pcsx2_identifier,t.pcsx2_identifier_explicit
                   FROM textures t JOIN games g ON g.id=t.game_id WHERE t.id=?""",
                (texture_id,),
            ).fetchone()
            target_fields = (
                "game", "game_serial", "executable_crc", "region", "revision",
                "pcsx2_identifier", "pcsx2_identifier_explicit",
            )
            target = item.get("target")
            if (not isinstance(target, dict) or texture is None
                    or any(field not in target for field in target_fields)
                    or type(target.get("pcsx2_identifier_explicit")) is not bool
                    or any(
                        target[field] != _portable(
                            bool(texture[field]) if field == "pcsx2_identifier_explicit"
                            else texture[field]
                        ) for field in target_fields
                    )):
                raise ValueError("Texture file version target conflicts with its exact release.")
            try:
                spool.execute("INSERT INTO manifest_version_ids VALUES (?)", (version_id,))
            except sqlite3.IntegrityError as error:
                raise ValueError("Duplicate texture file version id.") from error
            classification = item.get("classification", "unknown")
            status = item.get("classification_status", "unverified")
            organization = item.get("dump_organization", "unknown")
            replacement_location = item.get("replacement_location", "unknown")
            workflow_status = item.get("workflow_status", "unverified")
            if (classification not in ("unknown", "original", "replacement")
                    or status not in ("unverified", "suggested", "confirmed")
                    or organization not in ("unknown", "organized", "unorganized")
                    or replacement_location not in (
                        "unknown", "active", "inactive", "backup", "work in progress",
                    )
                    or workflow_status not in ("unverified", "suggested", "confirmed")
                    or (classification != "original" and organization != "unknown")
                    or (classification != "replacement" and replacement_location != "unknown")
                    or not isinstance(item.get("image_format", ""), str)
                    or not isinstance(item.get("source_kind", ""), str)
                    or not isinstance(item.get("notes", ""), str)
                    or len(item.get("notes", "")) > 5000):
                raise ValueError("Malformed texture file version classification.")
            confidence = item.get("confidence")
            if confidence is not None and (
                type(confidence) not in (int, float)
                or not math.isfinite(confidence) or not 0 <= confidence <= 1
            ):
                raise ValueError("Malformed texture file version confidence.")
            provenance = _clean_file_version_provenance(item.get("provenance", {}))
            cleaned = _clean_record({
                **{field: item.get(field) for field in HASH_FIELDS},
                "file_name": "version", "width": item.get("width"),
                "height": item.get("height"), "alpha": item.get("alpha"),
                "mipmap_count": item.get("mipmap_count"), "file_size": item.get("file_size"),
            })
            values = (
                texture_id, *(cleaned[field] for field in HASH_FIELDS),
                cleaned["width"], cleaned["height"], item.get("image_format", ""),
                None if cleaned["alpha"] is None else int(cleaned["alpha"]),
                *(
                    _json(_portable_version_details(field, item[field]))
                    if _portable_version_details(field, item.get(field)) is not None else None
                    for field in ("transparency", "palette")
                ),
                cleaned["mipmap_count"], _portable(item.get("source_kind", "")),
                classification, status, organization, replacement_location, workflow_status,
                cleaned["file_size"], _portable(item.get("notes", "")), confidence,
                _json(_portable(provenance)),
            )
            previous = connection.execute(
                "SELECT " + ",".join(columns) + " FROM texture_file_versions WHERE id=?",
                (version_id,),
            ).fetchone()
            if previous:
                previous_values = list(previous)
                for field in ("transparency_json", "palette_json"):
                    index = columns.index(field)
                    if previous_values[index] is not None:
                        details = _portable_version_details(
                            field.removesuffix("_json"), json.loads(previous_values[index])
                        )
                        previous_values[index] = _json(details) if details is not None else None
                previous_values[columns.index("source_kind")] = _portable(
                    previous_values[columns.index("source_kind")]
                )
                if tuple(previous_values) != values:
                    raise ValueError("Texture file version identity conflicts with existing metadata.")
            else:
                connection.execute(
                    "INSERT INTO texture_file_versions(id,local_path,local_path_key,available,"
                    + ",".join(columns) + ") VALUES (?,?,?,0,"
                    + ",".join("?" for _ in columns) + ")",
                    (version_id, "", "portable:" + version_id, *values),
                )
            fingerprints = _clean_image_fingerprints(item.get("fingerprints", []))
            seen = set()
            for fingerprint in fingerprints:
                fingerprint["characteristics"] = _portable_fingerprint_characteristics(
                    fingerprint["characteristics"]
                )
                fingerprint_id = self._image_fingerprint_id(
                    texture_id, version_id, fingerprint["image_role"],
                    fingerprint["algorithm"], fingerprint["version"], fingerprint["digest"],
                    fingerprint["source_file_sha256"],
                )
                if fingerprint_id in seen:
                    raise ValueError("Duplicate file-version fingerprint.")
                seen.add(fingerprint_id)
                previous_fp = connection.execute(
                    "SELECT width,height,characteristics_json FROM image_fingerprints WHERE id=?",
                    (fingerprint_id,),
                ).fetchone()
                if previous_fp and (
                    previous_fp["width"], previous_fp["height"],
                    _json(_portable_fingerprint_characteristics(
                        json.loads(previous_fp["characteristics_json"])
                    )),
                ) != (fingerprint["width"], fingerprint["height"],
                      _json(fingerprint["characteristics"])):
                    raise ValueError("File-version fingerprint conflicts with existing metadata.")
                self._insert_image_fingerprint(
                    connection, texture_id, fingerprint, file_version_id=version_id
                )

    def _import_entity_metadata(self, data: dict[str, Any]) -> None:
        """Validate and idempotently import portable entity and classification metadata."""
        for field in (
            "entity_types", "roles", "categories", "entity_relation_types", "entities",
            "entity_aliases", "entity_games", "entity_relationships", "entity_categories",
            "texture_categories", "texture_entity_associations", "entity_revisions",
            "atlas_regions", "atlas_region_entities", "atlas_region_categories",
            "atlas_region_revisions", "atlas_region_fingerprints",
        ):
            if any(not isinstance(item, dict) for item in data.get(field, [])):
                raise ValueError(f"Malformed {field} entry in contribution manifest.")

        type_ids: dict[str, str] = {}
        role_ids: dict[str, str] = {}
        category_ids: dict[str, str] = {}
        entity_ids: dict[str, str] = {}
        valid_statuses = {"confirmed", "suggested", "unverified"}

        for item in data.get("entity_types", []):
            source_id, name = item.get("id"), item.get("name")
            if not isinstance(source_id, str) or not source_id or not isinstance(name, str) or not name.strip():
                raise ValueError("Malformed entity type in contribution manifest.")
            existing = self.connection.execute(
                "SELECT id,name FROM entity_types WHERE id=? OR name=? COLLATE NOCASE",
                (source_id, name.strip()),
            ).fetchall()
            match = next((row for row in existing if row["name"].casefold() == name.strip().casefold()), None)
            if match:
                type_ids[source_id] = match["id"]
                continue
            if existing:
                raise ValueError("Entity type identity conflicts with existing metadata.")
            self.connection.execute(
                "INSERT INTO entity_types(id,name,description,is_custom) VALUES(?,?,?,?)",
                (source_id, name.strip(), str(item.get("description") or "").strip(),
                 int(bool(item.get("is_custom", True)))),
            )
            type_ids[source_id] = source_id

        for item in data.get("roles", []):
            source_id, name = item.get("id"), item.get("name")
            if not isinstance(source_id, str) or not source_id or not isinstance(name, str) or not name.strip():
                raise ValueError("Malformed texture role in contribution manifest.")
            existing = self.connection.execute(
                "SELECT id,name FROM texture_roles WHERE id=? OR name=? COLLATE NOCASE",
                (source_id, name.strip()),
            ).fetchall()
            match = next((row for row in existing if row["name"].casefold() == name.strip().casefold()), None)
            if match:
                role_ids[source_id] = match["id"]
                continue
            if existing:
                raise ValueError("Texture role identity conflicts with existing metadata.")
            self.connection.execute(
                "INSERT INTO texture_roles(id,name,description,is_custom) VALUES(?,?,?,?)",
                (source_id, name.strip(), str(item.get("description") or "").strip(),
                 int(bool(item.get("is_custom", True)))),
            )
            role_ids[source_id] = source_id

        categories = data.get("categories", [])
        processed_categories: set[int] = set()
        while True:
            pending = 0
            progressed = False
            category_entries = (
                categories.iter_unprocessed()
                if isinstance(categories, _ManifestJSONArray)
                else enumerate(categories)
            )
            for ordinal, item in category_entries:
                if not isinstance(categories, _ManifestJSONArray) and ordinal in processed_categories:
                    continue
                source_id, name = item.get("id"), item.get("name")
                parent_source = item.get("parent_id")
                if (not isinstance(source_id, str) or not source_id
                        or not isinstance(name, str) or not name.strip()
                        or (parent_source is not None and not isinstance(parent_source, str))):
                    raise ValueError("Malformed category in contribution manifest.")
                if parent_source is not None and parent_source not in category_ids:
                    if not self.connection.execute(
                        "SELECT 1 FROM categories WHERE id=?", (parent_source,)
                    ).fetchone():
                        pending += 1
                        continue
                parent_id = category_ids.get(parent_source, parent_source)
                existing = self.connection.execute(
                    "SELECT id,name,parent_id FROM categories WHERE id=?",
                    (source_id,),
                ).fetchone()
                if existing:
                    if (existing["name"].casefold() != name.strip().casefold()
                            or existing["parent_id"] != parent_id):
                        raise ValueError("Category identity conflicts with existing metadata.")
                    category_ids[source_id] = source_id
                else:
                    match = self.connection.execute(
                        "SELECT id FROM categories WHERE name=? COLLATE NOCASE "
                        "AND parent_id IS ?",
                        (name.strip(), parent_id),
                    ).fetchone()
                    if match:
                        category_ids[source_id] = match["id"]
                    else:
                        self.connection.execute(
                            """INSERT INTO categories(id,name,parent_id,description,is_custom)
                               VALUES(?,?,?,?,?)""",
                            (source_id, name.strip(), parent_id,
                             str(item.get("description") or "").strip(),
                             int(bool(item.get("is_custom", True)))),
                        )
                        category_ids[source_id] = source_id
                if isinstance(categories, _ManifestJSONArray):
                    categories.mark_processed(ordinal)
                else:
                    processed_categories.add(ordinal)
                progressed = True
            if not pending:
                break
            if not progressed:
                raise ValueError("Category hierarchy contains missing parents or a cycle.")

        for item in data.get("entity_relation_types", []):
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Malformed entity relationship type.")
            hierarchical = bool(item.get("hierarchical", False))
            existing = self.connection.execute(
                "SELECT hierarchical FROM entity_relation_types WHERE name=? COLLATE NOCASE",
                (name.strip(),),
            ).fetchone()
            if existing:
                if bool(existing["hierarchical"]) != hierarchical:
                    raise ValueError("Entity relationship type conflicts with existing metadata.")
                continue
            self.connection.execute(
                "INSERT INTO entity_relation_types(name,hierarchical,is_custom) VALUES(?,?,?)",
                (name.strip(), int(hierarchical), int(bool(item.get("is_custom", True)))),
            )

        def entity_game_identity(item: dict[str, Any]) -> dict[str, Any]:
            return _clean_record({
                "game": item["title"], "game_serial": item.get("disc_serial", ""),
                "executable_crc": item.get("executable_crc", ""),
                "region": item.get("region", ""), "revision": item.get("revision", ""),
                "file_name": "entity-context.png",
            })

        for item in data.get("entity_games", []):
            source_id = item.get("entity_id")
            title = item.get("title")
            if (not isinstance(source_id, str) or not source_id
                    or not isinstance(title, str) or not title.strip()):
                raise ValueError("Malformed entity game association.")
            raw_game = entity_game_identity(item)
            game_id = self._game_id(raw_game)
            self.connection.execute(
                """INSERT OR IGNORE INTO games(
                       id,title,disc_serial,executable_crc,region,revision
                   ) VALUES(?,?,?,?,?,?)""",
                (game_id, raw_game["game"], raw_game["game_serial"],
                 raw_game["executable_crc"], raw_game["region"], raw_game["revision"]),
            )
            self.connection.execute(
                "INSERT OR IGNORE INTO game_titles(game_id,title,normalized_title) VALUES(?,?,?)",
                (game_id, raw_game["game"], raw_game["game"].casefold()),
            )

        for item in data.get("entities", []):
            source_id, name, entity_type = item.get("id"), item.get("name"), item.get("entity_type")
            if (not isinstance(source_id, str) or not source_id
                    or not isinstance(name, str) or not name.strip()
                    or not isinstance(entity_type, str) or not entity_type.strip()
                    or item.get("confirmation_status", "unverified") not in valid_statuses
                    or not isinstance(item.get("metadata", {}), dict)):
                raise ValueError("Malformed entity in contribution manifest.")
            if entity_type.strip().casefold() == "lod family":
                release_id = item.get("metadata", {}).get("lod_release_game_id")
                if (
                    not isinstance(release_id, str)
                    or not self.connection.execute(
                        "SELECT 1 FROM games WHERE id=?", (release_id,)
                    ).fetchone()
                ):
                    raise ValueError(
                        "LOD family entities require a valid game-release identity."
                    )
            type_row = self.connection.execute(
                "SELECT id FROM entity_types WHERE name=? COLLATE NOCASE",
                (entity_type.strip(),),
            ).fetchone()
            if type_row is None:
                type_id = self.add_entity_type(entity_type.strip())
            else:
                type_id = type_row["id"]
            values = (
                type_id, name.strip(), str(item.get("description") or "").strip(),
                item.get("confirmation_status", "unverified"),
                _json(_portable(item.get("metadata", {}))),
                item.get("contributor_id"), item.get("created_at") or "",
            )
            existing = self.connection.execute(
                """SELECT entity_type_id,name,description,confirmation_status,
                          metadata_json,contributor_id,created_at
                   FROM entities WHERE id=?""",
                (source_id,),
            ).fetchone()
            if existing:
                existing_values = (
                    existing["entity_type_id"], existing["name"], existing["description"],
                    existing["confirmation_status"], existing["metadata_json"],
                    existing["contributor_id"], existing["created_at"],
                )
                if existing_values != values:
                    raise ValueError("Entity identity conflicts with existing metadata.")
            else:
                self.connection.execute(
                    """INSERT INTO entities(
                           id,entity_type_id,name,description,confirmation_status,
                           metadata_json,contributor_id,created_at
                       ) VALUES(?,?,?,?,?,?,?,COALESCE(NULLIF(?,''),CURRENT_TIMESTAMP))""",
                    (source_id, *values),
                )
            entity_ids[source_id] = source_id

        for item in data.get("entity_aliases", []):
            source_id, alias = item.get("entity_id"), item.get("alias")
            if (not isinstance(source_id, str) or not isinstance(alias, str)
                    or not alias.strip() or source_id not in entity_ids
                    and not self.connection.execute(
                        "SELECT 1 FROM entities WHERE id=?", (source_id,)
                    ).fetchone()):
                raise ValueError("Malformed entity alias.")
            self.connection.execute(
                "INSERT OR IGNORE INTO entity_aliases(entity_id,alias,normalized_alias) "
                "VALUES(?,?,?)",
                (entity_ids.get(source_id, source_id), alias.strip(), alias.strip().casefold()),
            )

        for item in data.get("entity_games", []):
            if not self.connection.execute(
                "SELECT 1 FROM entities WHERE id=?", (item["entity_id"],)
            ).fetchone():
                raise ValueError("Entity game association refers to an unknown entity.")
            self.connection.execute(
                "INSERT OR IGNORE INTO entity_games(entity_id,game_id) VALUES(?,?)",
                (item["entity_id"], self._game_id(entity_game_identity(item))),
            )

        for item in data.get("entity_categories", []):
            entity_id = item.get("entity_id")
            category_id = category_ids.get(item.get("category_id"), item.get("category_id"))
            if (not self.connection.execute(
                    "SELECT 1 FROM entities WHERE id=?", (entity_id,)
                ).fetchone()
                    or not self.connection.execute(
                        "SELECT 1 FROM categories WHERE id=?", (category_id,)
                    ).fetchone()):
                raise ValueError("Entity category association refers to missing metadata.")
            self.connection.execute(
                "INSERT OR IGNORE INTO entity_categories(entity_id,category_id) VALUES(?,?)",
                (entity_id, category_id),
            )

        for item in data.get("entity_relationships", []):
            self.add_entity_relationship(
                item.get("source_entity_id", ""),
                item.get("target_entity_id", ""),
                item.get("relation_type", ""),
                metadata=item.get("metadata", {}),
            )

        for item in data.get("texture_categories", []):
            category_id = category_ids.get(item.get("category_id"), item.get("category_id"))
            if item.get("confirmation_status", "unverified") not in valid_statuses:
                raise ValueError("Invalid texture category confirmation status.")
            self.set_texture_category(
                item.get("texture_id", ""), category_id,
                confirmation_status=item.get("confirmation_status", "unverified"),
                contributor_id=item.get("contributor_id"),
            )

        for item in data.get("texture_entity_associations", []):
            association_id = item.get("id")
            texture_id = item.get("texture_id")
            entity_id = item.get("entity_id")
            role_id = role_ids.get(item.get("role_id"), item.get("role_id"))
            role_row = self.connection.execute(
                "SELECT id FROM texture_roles WHERE id=?", (role_id,)
            ).fetchone()
            if (not isinstance(association_id, str) or not association_id
                    or item.get("confirmation_status", "unverified") not in valid_statuses
                    or not role_row
                    or not self.connection.execute(
                        "SELECT 1 FROM textures WHERE id=?", (texture_id,)
                    ).fetchone()
                    or not self.connection.execute(
                        "SELECT 1 FROM entities WHERE id=?", (entity_id,)
                    ).fetchone()):
                raise ValueError("Malformed texture-to-entity association.")
            family = self.connection.execute(
                """SELECT t.name,e.metadata_json FROM entities e
                   JOIN entity_types t ON t.id=e.entity_type_id WHERE e.id=?""",
                (entity_id,),
            ).fetchone()
            if family["name"].casefold() == "lod family":
                release_id = json.loads(family["metadata_json"]).get("lod_release_game_id")
                texture_release = self.connection.execute(
                    "SELECT game_id FROM textures WHERE id=?", (texture_id,)
                ).fetchone()["game_id"]
                if release_id != texture_release:
                    raise ValueError(
                        "LOD family associations cannot cross game releases."
                    )
            values = (
                texture_id, entity_id, role_id, str(item.get("usage_context") or ""),
                item.get("confirmation_status", "unverified"),
                _json(_portable(item.get("metadata", {}))), item.get("contributor_id"),
            )
            existing = self.connection.execute(
                """SELECT texture_id,entity_id,role_id,usage_context,confirmation_status,
                          metadata_json,contributor_id
                   FROM texture_entity_associations WHERE id=?""",
                (association_id,),
            ).fetchone()
            if existing:
                if tuple(existing) != values:
                    raise ValueError("Texture-to-entity association conflicts with existing data.")
                continue
            unique_existing = self.connection.execute(
                """SELECT id,confirmation_status,metadata_json,contributor_id
                   FROM texture_entity_associations
                   WHERE texture_id=? AND entity_id=? AND role_id=? AND usage_context=?""",
                values[:4],
            ).fetchone()
            if unique_existing:
                if tuple(unique_existing)[1:] != values[4:]:
                    raise ValueError("Texture-to-entity usage conflicts with existing data.")
                continue
            self.connection.execute(
                """INSERT INTO texture_entity_associations(
                       id,texture_id,entity_id,role_id,usage_context,confirmation_status,
                       metadata_json,contributor_id
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (association_id, *values),
            )

        for item in data.get("entity_revisions", []):
            entity_id = item.get("entity_id")
            revision = item.get("revision")
            contributor_id = item.get("contributor_id")
            payload = item.get("payload")
            if (not isinstance(entity_id, str) or type(revision) is not int or revision < 1
                    or not isinstance(payload, dict)
                    or item.get("confirmation_status", "unverified") not in valid_statuses
                    or not self.connection.execute(
                        "SELECT 1 FROM entities WHERE id=?", (entity_id,)
                    ).fetchone()):
                raise ValueError("Malformed entity revision.")
            existing = self.connection.execute(
                """SELECT contributor_id,created_at,payload_json,confirmation_status
                   FROM entity_revisions WHERE entity_id=? AND revision=?""",
                (entity_id, revision),
            ).fetchone()
            values = (
                contributor_id, item.get("created_at", ""),
                _json(_portable(payload)), item.get("confirmation_status", "unverified"),
            )
            if existing:
                if tuple(existing) != values:
                    raise ValueError("Entity revision conflicts with existing metadata.")
                continue
            self.connection.execute(
                """INSERT INTO entity_revisions(
                       entity_id,contributor_id,revision,created_at,payload_json,
                       confirmation_status
                   ) VALUES(?,?,?,COALESCE(NULLIF(?,''),CURRENT_TIMESTAMP),?,?)""",
                (entity_id, contributor_id, revision,
                 values[1], values[2], values[3]),
            )

        for entity in self.connection.execute("SELECT id FROM entities"):
            self._refresh_entity_search(self.connection, entity["id"])
        self._import_atlas_regions(data, role_ids=role_ids, category_ids=category_ids)

    def _local_atlas_reference_version(
        self, texture_id: str, layout_sha256: str,
        width: int, height: int,
    ) -> str | None:
        if not layout_sha256:
            return None
        row = self.connection.execute(
            """SELECT v.id FROM texture_file_versions v
               JOIN textures t ON t.id=v.texture_id
               WHERE v.texture_id=? AND v.file_sha256=? AND v.width=? AND v.height=?
                 AND v.available=1 AND catalog_file_available(v.local_path)=1
               ORDER BY (v.local_path_key=t.local_path_key) DESC,
                        CASE v.classification
                          WHEN 'original' THEN 0 WHEN 'replacement' THEN 1 ELSE 2
                        END,v.id LIMIT 1""",
            (texture_id, layout_sha256, width, height),
        ).fetchone()
        return row["id"] if row else None

    def _import_atlas_regions(
        self,
        data: dict[str, Any],
        *,
        role_ids: dict[str, str],
        category_ids: dict[str, str],
    ) -> None:
        regions: dict[str, dict[str, Any]] = {}
        for item in data.get("atlas_regions", []):
            identifier = item.get("id")
            texture_id = item.get("texture_id")
            if (
                not isinstance(identifier, str) or not identifier.strip()
                or not isinstance(texture_id, str)
                or self.connection.execute(
                    "SELECT 1 FROM textures WHERE id=?", (texture_id,)
                ).fetchone() is None
                or not isinstance(item.get("name"), str) or not item["name"].strip()
                or type(item.get("reference_width")) is not int
                or type(item.get("reference_height")) is not int
                or type(item.get("pixel_x")) is not int
                or type(item.get("pixel_y")) is not int
                or type(item.get("pixel_width")) is not int
                or type(item.get("pixel_height")) is not int
                or item.get("image_role", "unknown") not in
                    ("original", "replacement", "unknown")
                or item.get("confirmation_status", "unverified") not in
                    ("confirmed", "suggested", "unverified")
                or item.get("layout_status", "review_required") not in
                    ("compatible", "review_required", "incompatible")
                or not isinstance(item.get("tags", []), list)
                or any(not isinstance(tag, str) for tag in item.get("tags", []))
                or not isinstance(item.get("compatible_layout_hashes", []), list)
                or not isinstance(item.get("metadata", {}), dict)
            ):
                raise ValueError("Malformed atlas region in contribution manifest.")
            if identifier in regions:
                raise ValueError("Atlas region identities must be unique.")
            normalized = self._atlas_bounds(
                item["reference_width"], item["reference_height"],
                item["pixel_x"], item["pixel_y"],
                item["pixel_width"], item["pixel_height"],
            )
            # Normalized coordinates are validated but recomputed from exact reference pixels.
            clean = {
                "id": identifier,
                "texture_id": texture_id,
                "image_role": item.get("image_role", "unknown"),
                "layout_sha256": str(item.get("layout_sha256") or "").lower(),
                "reference_width": item["reference_width"],
                "reference_height": item["reference_height"],
                "x_norm": normalized[0], "y_norm": normalized[1],
                "width_norm": normalized[2], "height_norm": normalized[3],
                "pixel_x": item["pixel_x"], "pixel_y": item["pixel_y"],
                "pixel_width": item["pixel_width"], "pixel_height": item["pixel_height"],
                "name": item["name"].strip(),
                "description": str(item.get("description") or "").strip(),
                "usage_context": str(item.get("usage_context") or "").strip(),
                "confirmation_status": item.get("confirmation_status", "unverified"),
                "layout_status": item.get("layout_status", "review_required"),
                "compatible_layout_hashes_json": _json(item.get("compatible_layout_hashes", [])),
                "tags_json": _json(list(dict.fromkeys(
                    tag.strip() for tag in item.get("tags", []) if tag.strip()
                ))),
                "visible": int(bool(item.get("visible", True))),
                "contributor_id": item.get("contributor_id"),
                "revision": item.get("revision", 1),
                "created_at": str(item.get("created_at") or ""),
                "updated_at": str(item.get("updated_at") or ""),
                "metadata_json": _json(_portable(item.get("metadata", {}))),
            }
            if (clean["layout_sha256"] and not re.fullmatch(r"[a-f0-9]{64}", clean["layout_sha256"])
                    or any(not re.fullmatch(r"[a-f0-9]{64}", digest)
                           for digest in json.loads(clean["compatible_layout_hashes_json"]))):
                raise ValueError("Atlas region layout fingerprints must be SHA-256 digests.")
            existing = self.connection.execute(
                """SELECT texture_id,image_role,layout_sha256,reference_width,reference_height,
                          x_norm,y_norm,width_norm,height_norm,pixel_x,pixel_y,pixel_width,
                          pixel_height,name,description,usage_context,confirmation_status,
                          layout_status,compatible_layout_hashes_json,tags_json,visible,
                          contributor_id,revision,created_at,updated_at,metadata_json,
                          file_version_id
                   FROM atlas_regions WHERE id=?""",
                (identifier,),
            ).fetchone()
            comparison = tuple(clean[key] for key in list(clean)[1:])
            if existing is not None:
                if tuple(existing)[:-1] != comparison:
                    raise ValueError(
                        f"Atlas region identity conflicts with existing metadata: {identifier}."
                    )
                if clean["layout_sha256"]:
                    local_version_id = self._local_atlas_reference_version(
                        texture_id, clean["layout_sha256"],
                        clean["reference_width"], clean["reference_height"],
                    )
                    if existing["file_version_id"] != local_version_id:
                        self.connection.execute(
                            "UPDATE atlas_regions SET file_version_id=? WHERE id=?",
                            (local_version_id, identifier),
                        )
            else:
                local_version_id = self._local_atlas_reference_version(
                    texture_id, clean["layout_sha256"],
                    clean["reference_width"], clean["reference_height"],
                )
                self.connection.execute(
                    """INSERT INTO atlas_regions(
                           id,file_version_id,texture_id,image_role,layout_sha256,reference_width,
                           reference_height,x_norm,y_norm,width_norm,height_norm,pixel_x,pixel_y,
                           pixel_width,pixel_height,name,description,usage_context,
                           confirmation_status,layout_status,compatible_layout_hashes_json,
                           tags_json,visible,contributor_id,revision,created_at,updated_at,
                           metadata_json
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (identifier, local_version_id, *comparison),
                )
            regions[identifier] = item

        for item in data.get("atlas_region_categories", []):
            region_id = item.get("region_id")
            category_id = category_ids.get(item.get("category_id"), item.get("category_id"))
            status = item.get("confirmation_status", "unverified")
            contributor_id = item.get("contributor_id")
            if (region_id not in regions or not isinstance(category_id, str)
                    or not self.connection.execute(
                        "SELECT 1 FROM categories WHERE id=?", (category_id,)
                    ).fetchone()
                    or status not in ("confirmed", "suggested", "unverified")):
                raise ValueError("Malformed atlas region category.")
            values = (region_id, category_id, status, contributor_id)
            existing = self.connection.execute(
                """SELECT region_id,category_id,confirmation_status,contributor_id
                   FROM atlas_region_categories WHERE region_id=? AND category_id=?""",
                values[:2],
            ).fetchone()
            if existing and tuple(existing) != values:
                raise ValueError("Atlas region category conflicts with existing metadata.")
            if not existing:
                self.connection.execute(
                    "INSERT INTO atlas_region_categories VALUES(?,?,?,?)", values,
                )

        for item in data.get("atlas_region_entities", []):
            region_id = item.get("region_id")
            entity_id = item.get("entity_id")
            role_id = role_ids.get(item.get("role_id"), item.get("role_id"))
            usage = str(item.get("usage_context") or "")
            status = item.get("confirmation_status", "unverified")
            contributor_id = item.get("contributor_id")
            if (region_id not in regions
                    or not self.connection.execute(
                        "SELECT 1 FROM entities WHERE id=?", (entity_id,)
                    ).fetchone()
                    or not self.connection.execute(
                        "SELECT 1 FROM texture_roles WHERE id=?", (role_id,)
                    ).fetchone()
                    or status not in ("confirmed", "suggested", "unverified")):
                raise ValueError("Malformed atlas region entity association.")
            values = (region_id, entity_id, role_id, usage, status, contributor_id)
            existing = self.connection.execute(
                """SELECT region_id,entity_id,role_id,usage_context,
                          confirmation_status,contributor_id FROM atlas_region_entities
                   WHERE region_id=? AND entity_id=? AND role_id=? AND usage_context=?""",
                values[:4],
            ).fetchone()
            if existing and tuple(existing) != values:
                raise ValueError("Atlas region entity association conflicts with existing data.")
            if not existing:
                self.connection.execute(
                    "INSERT INTO atlas_region_entities VALUES(?,?,?,?,?,?)", values,
                )
        allowed_region_algorithms = {
            "rgba_sha256", "rgb_sha256", "alpha_sha256", "phash64", "alpha_phash64",
        }
        fingerprints_by_key: dict[tuple[str, str, str, int], tuple[Any, ...]] = {}
        for item in data.get("atlas_region_fingerprints", []):
            region_id = item.get("region_id")
            layout_sha256 = item.get("layout_sha256")
            algorithm = item.get("algorithm")
            version = item.get("algorithm_version")
            digest = item.get("digest")
            width, height = item.get("width"), item.get("height")
            characteristics = item.get("characteristics", {})
            if (
                region_id not in regions
                or not isinstance(layout_sha256, str)
                or not re.fullmatch(r"[a-fA-F0-9]{64}", layout_sha256)
                or algorithm not in allowed_region_algorithms
                or type(version) is not int or version != 1
                or not isinstance(digest, str)
                or not re.fullmatch(
                    r"[a-fA-F0-9]{16}" if algorithm in ("phash64", "alpha_phash64")
                    else r"[a-fA-F0-9]{64}",
                    digest,
                )
                or type(width) is not int or width < 1
                or type(height) is not int or height < 1
                or width * height > 16_000_000
                or not isinstance(characteristics, dict)
            ):
                raise ValueError("Malformed atlas region fingerprint.")
            key = (region_id, layout_sha256.lower(), algorithm, version)
            values = (
                digest.lower(), width, height, _json(_portable(characteristics)),
            )
            previous = fingerprints_by_key.get(key)
            if previous is not None and previous != values:
                raise ValueError("Atlas region fingerprints conflict within the manifest.")
            fingerprints_by_key[key] = values
            existing = self.connection.execute(
                """SELECT digest,width,height,characteristics_json
                   FROM atlas_region_fingerprints
                   WHERE region_id=? AND layout_sha256=? AND algorithm=?
                     AND algorithm_version=?""",
                key,
            ).fetchone()
            if existing and tuple(existing) != values:
                raise ValueError("Atlas region fingerprints conflict with existing metadata.")
        for (region_id, layout_sha256, algorithm, version), values in fingerprints_by_key.items():
            fingerprint_id = uuid.uuid5(
                TEXTURE_ID_NAMESPACE,
                _json([
                    "atlas-region-fingerprint", region_id, layout_sha256,
                    algorithm, version,
                ]),
            ).hex
            self.connection.execute(
                """INSERT OR IGNORE INTO atlas_region_fingerprints(
                       id,region_id,layout_sha256,algorithm,algorithm_version,digest,
                       width,height,characteristics_json
                   ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    fingerprint_id, region_id, layout_sha256, algorithm, version,
                    *values,
                ),
            )
            if algorithm in ("phash64", "alpha_phash64") and version == 1:
                for index in range(8):
                    self.connection.execute(
                        """INSERT OR IGNORE INTO atlas_region_fingerprint_bands(
                               fingerprint_id,band_number,band_value
                           ) VALUES(?,?,?)""",
                        (fingerprint_id, index, values[0][index * 2:(index + 1) * 2]),
                    )
        for identifier in regions:
            self._refresh_atlas_region_search(self.connection, identifier)
        incoming_revisions = data.get("atlas_region_revisions", [])
        if incoming_revisions:
            for item in incoming_revisions:
                region_id = item.get("region_id")
                revision = item.get("revision")
                payload = item.get("payload")
                contributor_id = item.get("contributor_id")
                status = item.get("confirmation_status", "unverified")
                if (not isinstance(region_id, str) or not region_id
                        or type(revision) is not int or revision < 1
                        or not isinstance(payload, dict)
                        or status not in ("confirmed", "suggested", "unverified")
                        or (contributor_id is not None and not self.connection.execute(
                            "SELECT 1 FROM contributors WHERE id=?", (contributor_id,)
                        ).fetchone())):
                    raise ValueError("Malformed atlas region revision.")
                payload_json = _json(_portable(payload))
                values = (contributor_id, item.get("created_at", ""), payload_json, status)
                existing = self.connection.execute(
                    """SELECT contributor_id,created_at,payload_json,confirmation_status
                       FROM atlas_region_revisions WHERE region_id=? AND revision=?""",
                    (region_id, revision),
                ).fetchone()
                if existing:
                    if tuple(existing) != values:
                        raise ValueError("Atlas region revision conflicts with existing history.")
                    continue
                self.connection.execute(
                    """INSERT INTO atlas_region_revisions(
                           region_id,contributor_id,revision,created_at,payload_json,
                           confirmation_status
                       ) VALUES(?,?,?,COALESCE(NULLIF(?,''),CURRENT_TIMESTAMP),?,?)""",
                    (region_id, contributor_id, revision, values[1], values[2], values[3]),
                )
            for identifier in regions:
                latest = self.connection.execute(
                    """SELECT COALESCE(MAX(revision),1) FROM atlas_region_revisions
                       WHERE region_id=?""",
                    (identifier,),
                ).fetchone()[0]
                self.connection.execute(
                    "UPDATE atlas_regions SET revision=? WHERE id=?", (latest, identifier)
                )
        else:
            for identifier in regions:
                if not self.connection.execute(
                    "SELECT 1 FROM atlas_region_revisions WHERE region_id=? LIMIT 1",
                    (identifier,),
                ).fetchone():
                    self._record_atlas_region_revision(self.connection, identifier)

    def _search_sql(self, query: str) -> tuple[str, list[Any]]:
        terms = list(dict.fromkeys(term.casefold() for term in TOKEN_RE.findall(query)))
        if not terms:
            return "", []
        if self.fts5_available:
            expression = " AND ".join(f'"{term.replace(chr(34), chr(34) * 2)}"*' for term in terms)
            return (
                """JOIN (
                       SELECT texture_id FROM texture_search
                       WHERE texture_search MATCH ?
                       UNION
                       SELECT texture_id FROM atlas_region_search_terms
                       WHERE region_id IN (
                           SELECT region_id FROM atlas_region_search_terms
                           WHERE term IN (""" + ",".join("?" for _ in terms) + """)
                           GROUP BY region_id
                           HAVING COUNT(DISTINCT term)=?
                       )
                   ) matches ON matches.texture_id=t.id""",
                [expression, *terms, len(terms)],
            )
        placeholders = ",".join("?" for _ in terms)
        return (
            f"""JOIN (
                    SELECT texture_id FROM (
                        SELECT texture_id FROM search_terms
                        WHERE term IN ({placeholders})
                        GROUP BY texture_id HAVING COUNT(DISTINCT term)=?
                        UNION
                        SELECT texture_id FROM atlas_region_search_terms
                        WHERE region_id IN (
                            SELECT region_id FROM atlas_region_search_terms
                            WHERE term IN ({placeholders})
                            GROUP BY region_id HAVING COUNT(DISTINCT term)=?
                        )
                    )
                ) matches ON matches.texture_id=t.id""",
            [*terms, len(terms), *terms, len(terms)],
        )

    def search(self, query: str = "", limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        if limit < 1 or offset < 0:
            raise ValueError("limit must be positive and offset must be non-negative.")
        search_join, params = self._search_sql(query)
        params.extend((limit, offset))
        rows = self.connection.execute(
            f"""SELECT t.*, g.title AS game, g.disc_serial AS game_serial,
                       g.executable_crc, g.region, g.revision
                FROM textures t JOIN games g ON g.id=t.game_id {search_join}
                ORDER BY g.title COLLATE NOCASE, t.pcsx2_filename COLLATE NOCASE, t.id
                LIMIT ? OFFSET ?""",
            params,
        )
        return [self._row_to_record(row) for row in rows]

    def query_page(
        self,
        *,
        query: str = "",
        game_identity: tuple[str, str] | None = None,
        release_id: str | None = None,
        folder: str = "All folders",
        unfiled_label: str = "Unfiled",
        dimensions: str = "All dimensions",
        missing_serial_only: bool = False,
        unclassified_only: bool = False,
        review_missing: Iterable[str] = (),
        virtual_collection: tuple[str, str] | None = None,
        sort_column: str = "game",
        descending: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Filter, sort, count and page records in SQL; only the selected page is materialized."""
        if limit < 1 or offset < 0:
            raise ValueError("limit must be positive and offset must be non-negative.")
        sort_expressions = {
            "game": ("g.title COLLATE NOCASE",),
            "file": ("t.pcsx2_filename COLLATE NOCASE",),
            "folder": ("t.folder COLLATE NOCASE",),
            "file_status": ("catalog_file_available(t.local_path)",),
            "size": ("t.width", "t.height"),
            "alpha": ("t.alpha",),
        }
        try:
            sort_columns = sort_expressions[sort_column]
        except KeyError as error:
            raise ValueError(f"Unknown texture sort column: {sort_column}") from error

        clauses: list[str] = []
        params: list[Any] = []
        search_join, search_params = self._search_sql(query)
        from_sql = "FROM textures t JOIN games g ON g.id=t.game_id"
        if search_join.startswith("JOIN texture_search s") and "WHERE texture_search MATCH ?" in search_join:
            from_sql += " " + search_join.split(" WHERE ", 1)[0]
            clauses.append("texture_search MATCH ?")
            params.extend(search_params)
        elif search_join:
            from_sql += " " + search_join
            params.extend(search_params)
        if game_identity is not None:
            kind, value = game_identity
            if kind == "serial":
                clauses.append("g.disc_serial=?")
            elif kind == "name":
                clauses.append("g.disc_serial='' AND g.title=?")
            else:
                raise ValueError("Invalid game identity.")
            params.append(value)
        if release_id:
            clauses.append("g.id=?")
            params.append(release_id)
        if virtual_collection:
            collection_kind, collection_value = virtual_collection
            if collection_kind == "folder":
                clauses.append("t.folder=?")
            elif collection_kind == "category":
                clauses.append(
                    """EXISTS(
                         WITH RECURSIVE category_tree(id) AS (
                           SELECT id FROM categories WHERE id=?
                           UNION ALL
                           SELECT c.id FROM categories c JOIN category_tree p
                             ON c.parent_id=p.id
                         )
                         SELECT 1 FROM texture_categories tc
                         JOIN category_tree ct ON ct.id=tc.category_id
                         WHERE tc.texture_id=t.id
                         UNION ALL
                         SELECT 1 FROM atlas_region_categories rc
                         JOIN atlas_regions ar ON ar.id=rc.region_id
                         JOIN category_tree ct ON ct.id=rc.category_id
                         WHERE ar.texture_id=t.id)"""
                )
            elif collection_kind == "entity":
                clauses.append(
                    """EXISTS(
                         WITH RECURSIVE entity_tree(id) AS (
                           SELECT ?
                           UNION
                           SELECT r.source_entity_id FROM entity_relationships r
                           JOIN entity_tree p ON r.target_entity_id=p.id
                           JOIN entity_relation_types rt ON rt.name=r.relation_type
                           WHERE rt.hierarchical=1
                         )
                         SELECT 1 FROM texture_entity_associations a
                         JOIN entity_tree et ON et.id=a.entity_id
                         WHERE a.texture_id=t.id
                         UNION ALL
                         SELECT 1 FROM atlas_region_entities re
                         JOIN atlas_regions ar ON ar.id=re.region_id
                         JOIN entity_tree et ON et.id=re.entity_id
                         WHERE ar.texture_id=t.id)"""
                )
            elif collection_kind == "role":
                clauses.append(
                    "EXISTS(SELECT 1 FROM texture_entity_associations a "
                    "WHERE a.texture_id=t.id AND a.role_id=?)"
                )
            elif collection_kind == "usage":
                clauses.append(
                    "EXISTS(SELECT 1 FROM texture_entity_associations a "
                    "WHERE a.texture_id=t.id AND a.usage_context=? COLLATE NOCASE)"
                )
            elif collection_kind == "tag":
                clauses.append(
                    "EXISTS(SELECT 1 FROM json_each(t.tags_json) j "
                    "WHERE j.type='text' AND j.value=? COLLATE NOCASE)"
                )
            else:
                raise ValueError(f"Unknown virtual collection type: {collection_kind}")
            params.append(collection_value)
        if folder != "All folders":
            clauses.append("t.folder=?")
            params.append("" if folder == unfiled_label else folder)
        if dimensions == "Unknown":
            clauses.append("(t.width IS NULL OR t.width=0 OR t.height IS NULL OR t.height=0)")
        elif dimensions in ("Square", "Landscape", "Portrait"):
            clauses.append("t.width>0 AND t.height>0")
            clauses.append({
                "Square": "t.width=t.height",
                "Landscape": "t.width>t.height",
                "Portrait": "t.height>t.width",
            }[dimensions])
        elif dimensions != "All dimensions":
            raise ValueError(f"Unknown dimension filter: {dimensions}")
        if missing_serial_only:
            clauses.append("g.disc_serial=''")
        if unclassified_only:
            clauses.extend((
                "NOT EXISTS(SELECT 1 FROM texture_categories tc WHERE tc.texture_id=t.id)",
                "NOT EXISTS(SELECT 1 FROM texture_entity_associations a WHERE a.texture_id=t.id)",
            ))
        review_checks = {
            "name": (
                "COALESCE(json_extract(t.metadata_json,'$.display_name'),'')=''"
            ),
            "description": (
                "TRIM(t.description)='' OR COALESCE(json_extract("
                "t.metadata_json,'$.description_origin'),'')="
                "'folder_filename_suggestion'"
            ),
            "category": (
                "NOT EXISTS(SELECT 1 FROM texture_categories tc "
                "WHERE tc.texture_id=t.id)"
            ),
            "entity": (
                "NOT EXISTS(SELECT 1 FROM texture_entity_associations a "
                "WHERE a.texture_id=t.id)"
            ),
            "role": (
                "NOT EXISTS(SELECT 1 FROM texture_entity_associations a "
                "JOIN texture_roles r ON r.id=a.role_id "
                "WHERE a.texture_id=t.id AND r.name!='Unspecified' COLLATE NOCASE)"
            ),
            "local_image": "catalog_file_available(t.local_path)=0",
            "no_available_version": (
                "catalog_file_available(t.local_path)=0 "
                "AND NOT EXISTS(SELECT 1 FROM texture_file_versions v "
                "WHERE v.texture_id=t.id AND v.available=1 "
                "AND catalog_file_available(v.local_path)=1)"
            ),
            "alternate_available_version": (
                "catalog_file_available(t.local_path)=0 "
                "AND EXISTS(SELECT 1 FROM texture_file_versions v "
                "WHERE v.texture_id=t.id AND v.available=1 "
                "AND catalog_file_available(v.local_path)=1)"
            ),
            "lod_review": (
                "EXISTS(SELECT 1 FROM image_fingerprints f "
                "WHERE f.texture_id=t.id AND f.algorithm='phash64' "
                "AND f.algorithm_version=1) "
                "AND NOT EXISTS(SELECT 1 FROM texture_entity_associations a "
                "JOIN entities e ON e.id=a.entity_id "
                "JOIN entity_types et ON et.id=e.entity_type_id "
                "WHERE a.texture_id=t.id AND et.name='LOD family' COLLATE NOCASE)"
            ),
            "confirmation": (
                "EXISTS(SELECT 1 FROM texture_categories tc "
                "WHERE tc.texture_id=t.id AND tc.confirmation_status!='confirmed') "
                "OR EXISTS(SELECT 1 FROM texture_entity_associations a "
                "WHERE a.texture_id=t.id AND a.confirmation_status!='confirmed')"
            ),
        }
        selected_review_checks = []
        for key in dict.fromkeys(review_missing):
            try:
                selected_review_checks.append(review_checks[key])
            except KeyError as error:
                raise ValueError(f"Unknown documentation review filter: {key}") from error
        if selected_review_checks:
            clauses.append("(" + " OR ".join(
                f"({check})" for check in selected_review_checks
            ) + ")")
        where = " WHERE " + " AND ".join(f"({clause})" for clause in clauses) if clauses else ""
        direction = "DESC" if descending else "ASC"
        null_tests = " OR ".join(
            f"{column} IS NULL" + (f" OR {column}=''" if "COLLATE" in column or column == "t.folder COLLATE NOCASE" else "")
            for column in sort_columns
        )
        null_order = f"CASE WHEN {null_tests} THEN 1 ELSE 0 END ASC"
        sort_order = ", ".join(f"{column} {direction}" for column in sort_columns)
        if search_join and sqlite3.sqlite_version_info >= (3, 35, 0):
            aliases = [f"sort_{index}" for index in range(len(sort_columns))]
            selected_sort = ", ".join(
                f"{column} AS {alias}" for column, alias in zip(sort_columns, aliases)
            )
            page_nulls = " OR ".join(
                f"{alias} IS NULL" + (f" OR {alias}=''" if "COLLATE" in column else "")
                for column, alias in zip(sort_columns, aliases)
            )
            page_order = ", ".join(
                f"{alias}{' COLLATE NOCASE' if 'COLLATE NOCASE' in column else ''} {direction}"
                for column, alias in zip(sort_columns, aliases)
            )
            rows = self.connection.execute(
                f"""WITH filtered AS MATERIALIZED (
                        SELECT t.id, {selected_sort} {from_sql}{where}
                    ),
                    total AS (SELECT COUNT(*) AS result_count FROM filtered),
                    page AS (
                        SELECT id FROM filtered
                        ORDER BY CASE WHEN {page_nulls} THEN 1 ELSE 0 END,
                                 {page_order}, id ASC LIMIT ? OFFSET ?
                    )
                    SELECT total.result_count AS query_result_count, t.*,
                           g.title AS game, g.disc_serial AS game_serial,
                           g.executable_crc, g.region, g.revision,
                           ({documentation_status_sql("t")}) AS documentation_status
                    FROM total LEFT JOIN page ON 1
                    LEFT JOIN textures t ON t.id=page.id
                    LEFT JOIN games g ON g.id=t.game_id
                    ORDER BY {null_order}, {sort_order}, t.id ASC""",
                [*params, limit, offset],
            ).fetchall()
            total = rows[0]["query_result_count"]
            records = []
            for row in rows:
                if row["id"] is not None:
                    record = self._row_to_record(row)
                    record.pop("query_result_count")
                    records.append(record)
            return records, total
        total = self.connection.execute(
            f"SELECT COUNT(*) {from_sql}{where}", params
        ).fetchone()[0]
        rows = self.connection.execute(
            f"""SELECT t.*, g.title AS game, g.disc_serial AS game_serial,
                       g.executable_crc, g.region, g.revision,
                       ({documentation_status_sql("t")}) AS documentation_status
                FROM (
                    SELECT t.id {from_sql}{where}
                    ORDER BY {null_order}, {sort_order}, t.id ASC
                    LIMIT ? OFFSET ?
                ) page
                JOIN textures t ON t.id=page.id
                JOIN games g ON g.id=t.game_id
                ORDER BY {null_order}, {sort_order}, t.id ASC
                """,
            [*params, limit, offset],
        )
        return [self._row_to_record(row) for row in rows], total

    def get_texture(self, texture_id: str) -> dict[str, Any] | None:
        record = self._record_by_id(texture_id)
        if record is None:
            return None
        record["related"] = [
            {"id": row["target_texture_id"], "relation": row["relation_type"]}
            for row in self.connection.execute(
                """SELECT target_texture_id, relation_type FROM texture_relationships
                   WHERE source_texture_id=? ORDER BY target_texture_id, relation_type""",
                (texture_id,),
            )
        ]
        return record

    def texture_variant_page(
        self, texture_id: str, *, limit: int = 50, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Page the explicit connected variant family without hash matching."""
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("Variant pages must contain 1–200 records and use a non-negative offset.")
        family = """WITH RECURSIVE family(id) AS (
                         SELECT ?
                         UNION
                         SELECT r.target_texture_id FROM texture_relationships r
                         JOIN family f ON f.id=r.source_texture_id
                         WHERE r.relation_type='variant_of'
                         UNION
                         SELECT r.source_texture_id FROM texture_relationships r
                         JOIN family f ON f.id=r.target_texture_id
                         WHERE r.relation_type='variant_of'
                     )"""
        total = self.connection.execute(
            family + " SELECT COUNT(*) FROM family WHERE id<>?",
            (texture_id, texture_id),
        ).fetchone()[0]
        rows = self.connection.execute(
            family + """ SELECT t.*,g.id AS game_id,g.title AS game,
                                g.disc_serial AS game_serial,g.executable_crc,
                                g.region,g.revision
                         FROM family f JOIN textures t ON t.id=f.id
                         JOIN games g ON g.id=t.game_id
                         WHERE f.id<>?
                         ORDER BY g.title COLLATE NOCASE,g.disc_serial,
                                  g.executable_crc,g.region,g.revision,
                                  t.pcsx2_filename COLLATE NOCASE,t.id
                         LIMIT ? OFFSET ?""",
            (texture_id, texture_id, limit, offset),
        )
        return [self._row_to_record(row) for row in rows], int(total)

    def texture_file_order_offset(
        self, texture_id: str, release_id: str | None = None,
    ) -> int | None:
        """Locate a texture in ascending filename order without loading catalog rows."""
        release_filter = " WHERE game_id=?" if release_id else ""
        parameters = (release_id, texture_id) if release_id else (texture_id,)
        row = self.connection.execute(
            f"""SELECT position FROM (
                   SELECT id, ROW_NUMBER() OVER (
                       ORDER BY CASE WHEN pcsx2_filename IS NULL OR pcsx2_filename=''
                                     THEN 1 ELSE 0 END,
                                pcsx2_filename COLLATE NOCASE ASC, id ASC
                   ) - 1 AS position
                   FROM textures{release_filter}
               ) WHERE id=?""",
            parameters,
        ).fetchone()
        return int(row["position"]) if row else None

    def contains_local_path(self, path: str | Path) -> bool:
        key = _path_key(str(path))
        return self.connection.execute(
            "SELECT 1 FROM textures WHERE local_path_key=? LIMIT 1", (key,)
        ).fetchone() is not None

    def update_texture_fields(self, texture_id: str, fields: dict[str, Any]) -> bool:
        """Apply validated GUI metadata edits atomically without replacing the record."""
        if not fields:
            return False
        current = self._record_by_id(texture_id)
        if current is None:
            raise ValueError("The selected texture is no longer in this catalog.")
        incoming = dict(current)
        incoming.update(fields)
        normalized = _clean_record(incoming)
        choices = {field: "incoming" for field in fields}
        with self.transaction() as connection:
            current = self._record_by_id(texture_id)
            if current is None:
                raise ValueError("The selected texture is no longer in this catalog.")
            return self._update_merged_record(connection, current, normalized, choices, None)

    @staticmethod
    def _undo_quote_identifier(value: str) -> str:
        return '"' + value.replace('"', '""') + '"'

    def _ensure_catalog_undo_capture(self) -> None:
        self.connection.execute(
            "CREATE TEMP TABLE IF NOT EXISTS gui_catalog_undo_active(token TEXT NOT NULL)"
        )
        if not self.connection.execute(
            "SELECT 1 FROM temp.gui_catalog_undo_active LIMIT 1"
        ).fetchone():
            self.connection.execute(
                "INSERT INTO temp.gui_catalog_undo_active(token) VALUES('')"
            )
        self.connection.execute(
            """CREATE TEMP TABLE IF NOT EXISTS gui_catalog_undo_rows(
                   sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                   token TEXT NOT NULL, table_name TEXT NOT NULL, key_json TEXT NOT NULL,
                   before_json TEXT, after_json TEXT,
                   UNIQUE(token,table_name,key_json)
               )"""
        )
        for table in self.connection.execute("PRAGMA table_list").fetchall():
            name = table["name"]
            if (
                table["schema"] != "main" or table["type"] != "table"
                or name.startswith("sqlite_")
                or name.startswith(("scan_undo_", "documentation_undo_"))
            ):
                continue
            quoted = self._undo_quote_identifier(name)
            columns_info = list(self.connection.execute(f"PRAGMA main.table_info({quoted})"))
            columns = [row["name"] for row in columns_info]
            if not columns:
                continue
            rowid_table = not bool(table["wr"])
            key_columns = [
                row["name"] for row in sorted(columns_info, key=lambda row: row["pk"])
                if row["pk"]
            ]
            old_key = (
                "json_array(OLD.rowid)" if rowid_table else
                "json_array(" + ",".join(
                    f"OLD.{self._undo_quote_identifier(column)}" for column in key_columns
                ) + ")"
            )
            new_key = (
                "json_array(NEW.rowid)" if rowid_table else
                "json_array(" + ",".join(
                    f"NEW.{self._undo_quote_identifier(column)}" for column in key_columns
                ) + ")"
            )

            def image(prefix: str) -> str:
                arguments = []
                for column in columns:
                    label = column.replace("'", "''")
                    arguments.extend((
                        f"'{label}'", f"{prefix}.{self._undo_quote_identifier(column)}",
                    ))
                return "json_object(" + ",".join(arguments) + ")"

            old_json, new_json = image("OLD"), image("NEW")
            suffix = uuid.uuid5(uuid.NAMESPACE_URL, name).hex[:16]
            audit_deletions_only = name in (
                "record_revisions", "entity_revisions", "atlas_region_revisions",
            )
            operations = ("delete",) if audit_deletions_only else (
                "insert", "update", "delete",
            )
            for operation in operations:
                cases = ("same", "old", "new") if operation == "update" else ("row",)
                for case in cases:
                    trigger_name = self._undo_quote_identifier(
                        f"gui_catalog_undo_{suffix}_{operation}_{case}"
                    )
                    if operation == "insert":
                        row_key, before, after = new_key, "NULL", new_json
                    elif operation == "delete":
                        row_key, before, after = old_key, old_json, "NULL"
                    elif case == "same":
                        row_key, before, after = old_key, old_json, new_json
                    elif case == "old":
                        row_key, before, after = old_key, old_json, "NULL"
                    else:
                        row_key, before, after = new_key, "NULL", new_json
                    condition = ""
                    if operation == "update":
                        identities = [("rowid", "rowid")] if rowid_table else [
                            (column, column) for column in key_columns
                        ]
                        changed = " OR ".join(
                            f"OLD.{self._undo_quote_identifier(old)} IS NOT "
                            f"NEW.{self._undo_quote_identifier(new)}"
                            for old, new in identities
                        )
                        condition = (
                            f" WHEN NOT ({changed})" if case == "same"
                            else f" WHEN ({changed})"
                        )
                    table_literal = name.replace("'", "''")
                    body = f"""
                        INSERT INTO gui_catalog_undo_rows(
                            token,table_name,key_json,before_json,after_json
                        )
                        SELECT active.token,'{table_literal}',{row_key},{before},{after}
                        FROM gui_catalog_undo_active AS active
                        WHERE active.token!=''
                        ON CONFLICT(token,table_name,key_json) DO UPDATE
                            SET after_json=excluded.after_json
                    """
                    self.connection.execute(
                        f"""CREATE TEMP TRIGGER IF NOT EXISTS {trigger_name}
                            AFTER {operation.upper()} ON main.{quoted}{condition}
                            BEGIN {body}; END"""
                    )
        self.connection.commit()

    def create_catalog_undo_capture(self) -> str:
        """Start disk-backed row-delta recording for one catalog mutation."""
        self._ensure_catalog_undo_capture()
        token = uuid.uuid4().hex
        self.connection.execute(
            "UPDATE temp.gui_catalog_undo_active SET token=?", (token,)
        )
        self.connection.commit()
        return token

    def finalize_catalog_undo_capture(self, token: str, *, _prepared: bool = False) -> int:
        if not _prepared:
            self._ensure_catalog_undo_capture()
        active = self.connection.execute(
            "SELECT token FROM temp.gui_catalog_undo_active LIMIT 1"
        ).fetchone()
        if active is None or active["token"] != token:
            raise ValueError("The catalog undo capture is no longer active.")
        self.connection.execute("UPDATE temp.gui_catalog_undo_active SET token=''")
        self.connection.execute(
            """DELETE FROM temp.gui_catalog_undo_rows
               WHERE token=? AND before_json IS after_json""",
            (token,),
        )
        count = int(self.connection.execute(
            "SELECT COUNT(*) FROM temp.gui_catalog_undo_rows WHERE token=?", (token,)
        ).fetchone()[0])
        if not _prepared:
            self.connection.commit()
        return count

    def apply_catalog_undo_capture(
        self, token: str, *, undo: bool, _prepared: bool = False,
    ) -> int:
        """Replay row deltas atomically, rejecting intervening changes."""
        if not _prepared:
            self._ensure_catalog_undo_capture()
            self.connection.execute("UPDATE temp.gui_catalog_undo_active SET token=''")
            self.connection.commit()
        if not self.connection.execute(
            "SELECT 1 FROM temp.gui_catalog_undo_rows WHERE token=? LIMIT 1", (token,)
        ).fetchone():
            raise ValueError("The catalog undo action has no remaining changes.")
        table_cache: dict[str, tuple[list[str], bool, list[str], bool]] = {}

        def metadata(name: str) -> tuple[list[str], bool, list[str], bool]:
            if name not in table_cache:
                quoted = self._undo_quote_identifier(name)
                info = list(self.connection.execute(f"PRAGMA main.table_info({quoted})"))
                table = next(
                    row for row in self.connection.execute("PRAGMA table_list")
                    if row["schema"] == "main" and row["name"] == name
                )
                rowid_table = not bool(table["wr"])
                primary_key = [
                    row["name"] for row in sorted(info, key=lambda row: row["pk"])
                    if row["pk"]
                ]
                integer_primary_key = rowid_table and any(
                    row["pk"] == 1 and row["type"].strip().upper() == "INTEGER"
                    for row in info
                )
                table_cache[name] = (
                    [row["name"] for row in info], rowid_table,
                    primary_key, integer_primary_key,
                )
            return table_cache[name]

        def find_row(
            name: str, key: list[Any],
            table_info: tuple[list[str], bool, list[str], bool],
        ) -> dict[str, Any] | None:
            _columns, rowid_table, primary_key, _integer_primary_key = table_info
            quoted = self._undo_quote_identifier(name)
            if rowid_table:
                where, values = "rowid=?", (key[0],)
            else:
                where = " AND ".join(
                    f"{self._undo_quote_identifier(column)} IS ?"
                    for column in primary_key
                )
                values = tuple(key)
            row = self.connection.execute(
                f"SELECT * FROM main.{quoted} WHERE {where}", values
            ).fetchone()
            return dict(row) if row is not None else None

        def write_row(
            name: str, key: list[Any], target: dict[str, Any] | None,
            current: dict[str, Any] | None,
            table_info: tuple[list[str], bool, list[str], bool],
        ) -> None:
            columns, rowid_table, primary_key, integer_primary_key = table_info
            quoted = self._undo_quote_identifier(name)
            if rowid_table:
                where, key_values = "rowid=?", (key[0],)
            else:
                where = " AND ".join(
                    f"{self._undo_quote_identifier(column)} IS ?"
                    for column in primary_key
                )
                key_values = tuple(key)
            if target is None:
                if current is not None:
                    self.connection.execute(
                        f"DELETE FROM main.{quoted} WHERE {where}", key_values
                    )
                return
            if current is not None:
                assignments = ",".join(
                    f"{self._undo_quote_identifier(column)}=?" for column in columns
                )
                self.connection.execute(
                    f"UPDATE main.{quoted} SET {assignments} WHERE {where}",
                    tuple(target[column] for column in columns) + tuple(key_values),
                )
                return
            insert_columns = list(columns)
            if rowid_table and not integer_primary_key:
                insert_columns.insert(0, "rowid")
                target = {"rowid": key[0], **target}
            names = ",".join(self._undo_quote_identifier(column) for column in insert_columns)
            placeholders = ",".join("?" for _column in insert_columns)
            self.connection.execute(
                f"INSERT INTO main.{quoted}({names}) VALUES({placeholders})",
                tuple(target[column] for column in insert_columns),
            )

        cursor = self.connection.execute(
            """SELECT table_name,key_json,before_json,after_json
               FROM temp.gui_catalog_undo_rows WHERE token=? ORDER BY sequence""",
            (token,),
        )
        with self.transaction() as connection:
            connection.execute("PRAGMA defer_foreign_keys=ON")
            while batch := cursor.fetchmany(100):
                for row in batch:
                    table_info = metadata(row["table_name"])
                    key = json.loads(row["key_json"])
                    expected_json = row["after_json"] if undo else row["before_json"]
                    expected = json.loads(expected_json) if expected_json is not None else None
                    if find_row(row["table_name"], key, table_info) != expected:
                        raise ValueError(
                            "The catalog changed after this action; undo/redo was cancelled."
                        )
            order = "DESC" if undo else "ASC"
            cursor = self.connection.execute(
                """SELECT table_name,key_json,before_json,after_json
                   FROM temp.gui_catalog_undo_rows WHERE token=? ORDER BY sequence """ + order,
                (token,),
            )
            count = 0
            while batch := cursor.fetchmany(100):
                for row in batch:
                    table_info = metadata(row["table_name"])
                    key = json.loads(row["key_json"])
                    target_json = row["before_json"] if undo else row["after_json"]
                    target = json.loads(target_json) if target_json is not None else None
                    current = find_row(row["table_name"], key, table_info)
                    write_row(row["table_name"], key, target, current, table_info)
                    count += 1
        return count

    def discard_catalog_undo_capture(self, token: str) -> None:
        self.connection.execute(
            "DELETE FROM temp.gui_catalog_undo_rows WHERE token=?", (token,)
        )
        self.connection.commit()

    def create_undo_capture(
        self,
        fields: Iterable[str],
        *,
        texture_ids: Iterable[str] | None = None,
        game_identity: tuple[str, str] | None = None,
        query: str = "",
        query_game_identity: tuple[str, str] | None = None,
        folder: str = "All folders",
        dimensions: str = "All dimensions",
        missing_serial_only: bool = False,
        review_missing: Iterable[str] = (),
        virtual_collection: tuple[str, str] | None = None,
        sort_column: str = "game",
        descending: bool = False,
        limit: int = 500,
    ) -> str:
        """Store bounded per-record field deltas in SQLite TEMP storage."""
        selected_fields = tuple(dict.fromkeys(fields))
        if not selected_fields:
            raise ValueError("Undo captures require at least one field.")
        token = uuid.uuid4().hex
        self.connection.execute(
            """CREATE TEMP TABLE IF NOT EXISTS gui_undo_changes(
                   action_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                   before_json TEXT NOT NULL, after_json TEXT,
                   PRIMARY KEY(action_id, texture_id)
               )"""
        )
        self.connection.execute(
            "CREATE TEMP TABLE IF NOT EXISTS gui_undo_fields("
            "action_id TEXT PRIMARY KEY, fields_json TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TEMP TABLE IF NOT EXISTS gui_undo_selection("
            "action_id TEXT NOT NULL, texture_id TEXT NOT NULL, "
            "PRIMARY KEY(action_id, texture_id))"
        )
        self.connection.execute(
            "INSERT INTO gui_undo_fields(action_id, fields_json) VALUES (?, ?)",
            (token, _json(selected_fields)),
        )
        if texture_ids is not None:
            self.connection.executemany(
                "INSERT OR IGNORE INTO gui_undo_selection(action_id, texture_id) VALUES (?, ?)",
                ((token, str(texture_id)) for texture_id in texture_ids),
            )
            rows = self.connection.execute(
                """SELECT t.id FROM textures t
                   JOIN gui_undo_selection s ON s.texture_id=t.id AND s.action_id=?
                   ORDER BY t.id""", (token,),
            )
        elif game_identity is not None:
            clause, parameters = self._game_identity_where(game_identity)
            rows = self.connection.execute(
                f"""SELECT t.id FROM textures t JOIN games g ON g.id=t.game_id
                    WHERE {clause} ORDER BY t.id""", parameters,
            )
        else:
            offset = 0
            while True:
                page, _ = self.query_page(
                    query=query, folder=folder, dimensions=dimensions,
                    game_identity=query_game_identity,
                    missing_serial_only=missing_serial_only,
                    review_missing=review_missing,
                    virtual_collection=virtual_collection,
                    sort_column=sort_column, descending=descending,
                    limit=limit, offset=offset,
                )
                if not page:
                    break
                for record in page:
                    values = {field: record[field] for field in selected_fields}
                    self.connection.execute(
                        """INSERT INTO gui_undo_changes(action_id, texture_id, before_json)
                           VALUES (?, ?, ?)""",
                        (token, record["id"], _json(values)),
                    )
                offset += len(page)
                if len(page) < limit:
                    break
            self.connection.commit()
            return token
        for row in rows:
            record = self.get_texture(row["id"])
            values = {field: record[field] for field in selected_fields}
            self.connection.execute(
                """INSERT INTO gui_undo_changes(action_id, texture_id, before_json)
                   VALUES (?, ?, ?)""",
                (token, row["id"], _json(values)),
            )
        self.connection.commit()
        return token

    def finalize_undo_capture(self, token: str) -> int:
        fields_row = self.connection.execute(
            "SELECT fields_json FROM gui_undo_fields WHERE action_id=?", (token,)
        ).fetchone()
        if fields_row is None:
            raise ValueError("Unknown undo capture.")
        fields = json.loads(fields_row["fields_json"])
        count = 0
        with self.transaction() as connection:
            rows = connection.execute(
                "SELECT texture_id FROM gui_undo_changes WHERE action_id=? ORDER BY texture_id",
                (token,),
            )
            for row in rows:
                current = self.get_texture(row["texture_id"])
                if current is None:
                    continue
                values = {field: current[field] for field in fields}
                connection.execute(
                    """UPDATE gui_undo_changes SET after_json=?
                       WHERE action_id=? AND texture_id=?""",
                    (_json(values), token, row["texture_id"]),
                )
                count += 1
            connection.execute(
                """DELETE FROM gui_undo_changes
                   WHERE action_id=? AND (after_json IS NULL OR before_json=after_json)""",
                (token,),
            )
        return count

    def apply_undo_capture(self, token: str, *, undo: bool) -> int:
        """Apply one field-delta action atomically and reject divergent records."""
        if not self.connection.execute(
            "SELECT 1 FROM gui_undo_changes WHERE action_id=? LIMIT 1", (token,)
        ).fetchone():
            raise ValueError("The undo action has no remaining changes.")
        with self.transaction() as connection:
            check_cursor = connection.execute(
                """SELECT texture_id, before_json, after_json
                   FROM gui_undo_changes WHERE action_id=? ORDER BY texture_id""",
                (token,),
            )
            while rows := check_cursor.fetchmany(100):
                for row in rows:
                    expected = json.loads(row["after_json"] if undo else row["before_json"])
                    target = json.loads(row["before_json"] if undo else row["after_json"])
                    current = self.get_texture(row["texture_id"])
                    if current is None or any(
                        current.get(field) != value for field, value in expected.items()
                    ):
                        raise ValueError(
                            "A record changed after this action; undo/redo was cancelled."
                        )
                    candidate = dict(current)
                    candidate.update(target)
                    if any(field in target for field in (
                        "game_serial", "executable_crc", "region", "revision"
                    )):
                        collision = connection.execute(
                            """SELECT 1 FROM textures source
                               JOIN games source_game ON source_game.id=source.game_id
                               JOIN textures other ON other.pcsx2_identifier=
                                    source.pcsx2_identifier COLLATE NOCASE
                                  AND other.pcsx2_filename=
                                    source.pcsx2_filename COLLATE NOCASE
                                  AND other.id!=source.id
                               JOIN games other_game ON other_game.id=other.game_id
                               WHERE source.id=? AND other_game.disc_serial=?
                                 AND other_game.executable_crc=?
                                 AND other_game.region=? COLLATE NOCASE
                                 AND other_game.revision=? COLLATE NOCASE
                                 AND other.id NOT IN (
                                     SELECT texture_id FROM gui_undo_changes
                                     WHERE action_id=?
                                 ) LIMIT 1""",
                            (
                                row["texture_id"], candidate["game_serial"],
                                candidate["executable_crc"], candidate["region"],
                                candidate["revision"], token,
                            ),
                        ).fetchone()
                        if collision is not None:
                            raise ValueError(
                                "Undo or redo would collide with another replacement target."
                            )
            apply_cursor = connection.execute(
                """SELECT texture_id, before_json, after_json
                   FROM gui_undo_changes WHERE action_id=? ORDER BY texture_id""",
                (token,),
            )
            count = 0
            while rows := apply_cursor.fetchmany(100):
                for row in rows:
                    target = json.loads(row["before_json"] if undo else row["after_json"])
                    current = self.get_texture(row["texture_id"])
                    incoming = dict(current)
                    incoming.update(target)
                    normalized = _clean_record(incoming)
                    self._update_merged_record(
                        connection, current, normalized,
                        {field: "incoming" for field in target}, None,
                        record_revision=False,
                    )
                    count += 1
        return count

    def discard_undo_capture(self, token: str) -> None:
        self.connection.execute("DELETE FROM gui_undo_changes WHERE action_id=?", (token,))
        self.connection.execute("DELETE FROM gui_undo_fields WHERE action_id=?", (token,))
        self.connection.execute("DELETE FROM gui_undo_selection WHERE action_id=?", (token,))
        self.connection.commit()

    def undo_capture_texture_ids(self, token: str) -> Iterable[str]:
        """Yield captured texture IDs without materializing the action in memory."""
        cursor = self.connection.execute(
            "SELECT texture_id FROM gui_undo_changes WHERE action_id=? ORDER BY texture_id",
            (token,),
        )
        while rows := cursor.fetchmany(500):
            for row in rows:
                yield row["texture_id"]

    def update_textures_fields(
        self, texture_ids: Iterable[str], fields: dict[str, Any],
        cancel_event: Any = None,
        tag_operation: tuple[str, list[str]] | None = None,
        progress_callback: Any = None,
    ) -> int:
        """Apply one validated metadata patch to selected records in one transaction."""
        if not fields:
            if tag_operation is None:
                return 0
        count = 0
        processed = 0
        with self.transaction() as connection:
            search_batch = uuid.uuid4().hex if self.fts5_available else None
            if search_batch is not None:
                connection.execute(
                    """CREATE TEMP TABLE IF NOT EXISTS bulk_search_updates(
                           batch_id TEXT NOT NULL, texture_id TEXT NOT NULL,
                           content TEXT NOT NULL,
                           PRIMARY KEY(batch_id, texture_id)
                       )"""
                )
            for item in texture_ids:
                texture_id = str(item)
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Bulk edit cancelled; no changes were committed.")
                processed += 1
                current = self._record_by_id(texture_id)
                if current is None:
                    continue
                incoming = dict(current)
                incoming.update(fields)
                if tag_operation is not None:
                    operation, tags = tag_operation
                    old_tags = list(current.get("tags") or [])
                    if operation == "Append":
                        incoming["tags"] = list(dict.fromkeys([*old_tags, *tags]))
                    elif operation == "Remove":
                        removed = {tag.casefold() for tag in tags}
                        incoming["tags"] = [
                            tag for tag in old_tags if tag.casefold() not in removed
                        ]
                    else:
                        raise ValueError("Unsupported bulk tag operation.")
                normalized = _clean_record(incoming)
                choices = {field: "incoming" for field in fields}
                if tag_operation is not None:
                    choices["tags"] = "incoming"
                count += int(self._update_merged_record(
                    connection, current, normalized, choices, None,
                    search_batch=search_batch,
                ))
                if progress_callback is not None and processed % 100 == 0:
                    progress_callback(processed)
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Bulk edit cancelled; no changes were committed.")
            if search_batch is not None:
                connection.execute(
                    """DELETE FROM texture_search WHERE texture_id IN (
                           SELECT texture_id FROM temp.bulk_search_updates WHERE batch_id=?
                       )""",
                    (search_batch,),
                )
                connection.execute(
                    """INSERT INTO texture_search(texture_id, content)
                       SELECT texture_id, content FROM temp.bulk_search_updates
                       WHERE batch_id=?""",
                    (search_batch,),
                )
                connection.execute(
                    "DELETE FROM temp.bulk_search_updates WHERE batch_id=?", (search_batch,)
                )
        return count

    def relink_texture(self, texture_id: str, filename: str | Path, metadata: dict[str, Any]) -> dict[str, Any]:
        path = Path(filename).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"Texture file does not exist: {path}")
        with self.transaction() as connection:
            current = self.get_texture(texture_id)
            if current is None:
                raise ValueError("The selected texture is no longer in this catalog.")
            if connection.execute(
                """SELECT 1 FROM textures
                   WHERE game_id=? AND id!=? AND pcsx2_identifier=? COLLATE NOCASE
                     AND pcsx2_filename=? COLLATE NOCASE LIMIT 1""",
                (connection.execute("SELECT game_id FROM textures WHERE id=?",
                                    (texture_id,)).fetchone()["game_id"],
                 texture_id, current["pcsx2_identifier"], path.name),
            ).fetchone():
                raise ValueError(
                    "Another texture already uses this replacement target and filename."
                )
            fields = {
                "source_kind": metadata.get("source_kind", ""),
                "file_size": metadata.get("file_size"),
                **{field: metadata[field] for field in HASH_FIELDS if field in metadata},
                "width": metadata.get("width"),
                "height": metadata.get("height"),
                "image_format": metadata.get(
                    "image_format", path.suffix.lstrip(".").lower()
                ),
                "alpha": metadata.get("alpha"),
            }
            incoming = dict(current)
            incoming.update(fields)
            normalized = _clean_record(incoming)
            self._update_merged_record(
                connection, current, normalized,
                {field: "incoming" for field in fields}, None,
            )
            connection.execute(
            "UPDATE textures SET local_path=?, local_path_key=?, pcsx2_filename=? WHERE id=?",
            (str(path), _path_key(str(path)), path.name, texture_id),
            )
            refreshed = self.get_texture(texture_id)
            search_content = self._searchable(refreshed)
            connection.execute("DELETE FROM search_terms WHERE texture_id=?", (texture_id,))
            connection.executemany(
                "INSERT OR IGNORE INTO search_terms(texture_id,term) VALUES (?,?)",
                ((texture_id, term.casefold()) for term in TOKEN_RE.findall(search_content)),
            )
            if self.fts5_available:
                connection.execute("DELETE FROM texture_search WHERE texture_id=?", (texture_id,))
                connection.execute(
                    "INSERT INTO texture_search(texture_id,content) VALUES (?,?)",
                    (texture_id, search_content),
                )
            return refreshed

    def delete_texture(self, texture_id: str) -> bool:
        with self.transaction() as connection:
            cursor = connection.execute("DELETE FROM textures WHERE id=?", (texture_id,))
            connection.execute(
                """DELETE FROM visual_assets WHERE id NOT IN
                   (SELECT visual_asset_id FROM visual_asset_textures)"""
            )
            return cursor.rowcount > 0

    def delete_textures(self, texture_ids: Iterable[str]) -> int:
        ids = tuple(dict.fromkeys(str(texture_id) for texture_id in texture_ids))
        if not ids:
            return 0
        with self.transaction() as connection:
            connection.execute(
                "CREATE TEMP TABLE IF NOT EXISTS delete_texture_ids(id TEXT PRIMARY KEY)"
            )
            connection.execute("DELETE FROM delete_texture_ids")
            connection.executemany(
                "INSERT INTO delete_texture_ids(id) VALUES (?)", ((item,) for item in ids)
            )
            cursor = connection.execute(
                "DELETE FROM textures WHERE id IN (SELECT id FROM delete_texture_ids)"
            )
            connection.execute("DELETE FROM delete_texture_ids")
            connection.execute(
                """DELETE FROM visual_assets WHERE id NOT IN
                   (SELECT visual_asset_id FROM visual_asset_textures)"""
            )
            return cursor.rowcount

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result.pop("local_path_key", None)
        for field in ("tags_json", "transparency_json", "palette_json", "metadata_json"):
            target = field.removesuffix("_json")
            value = result.pop(field)
            result[target] = json.loads(value) if value is not None else None
        result["path"] = result.pop("local_path")
        result["file_name"] = result.pop("pcsx2_filename")
        result["pcsx2_identifier_explicit"] = bool(result["pcsx2_identifier_explicit"])
        result["sha256"] = result["file_sha256"]
        result["alpha"] = None if result["alpha"] is None else bool(result["alpha"])
        return result

    def _export_rows(self, *, texture_level_fingerprints_only: bool = False) -> Iterator[dict[str, Any]]:
        rows = self.connection.execute(
            """SELECT t.*, g.title AS game, g.disc_serial AS game_serial,
                      g.executable_crc, g.region, g.revision
               FROM textures t JOIN games g ON g.id=t.game_id
               ORDER BY t.id"""
        )
        relationships = iter(self.connection.execute(
            """SELECT source_texture_id, target_texture_id, relation_type
               FROM texture_relationships ORDER BY source_texture_id, target_texture_id, relation_type"""
        ))
        next_relationship = next(relationships, None)
        fingerprints = iter(self.connection.execute(
            """SELECT texture_id,algorithm,algorithm_version,digest,source_file_sha256,
                      image_role,width,height,characteristics_json
               FROM image_fingerprints WHERE algorithm_version>0"""
            + (" AND file_version_id IS NULL" if texture_level_fingerprints_only else "")
            + " ORDER BY texture_id,image_role,algorithm,algorithm_version,digest"
        ))
        next_fingerprint = next(fingerprints, None)
        for row in rows:
            related = []
            while next_relationship is not None and next_relationship["source_texture_id"] == row["id"]:
                related.append({
                    "id": next_relationship["target_texture_id"],
                    "relation": next_relationship["relation_type"],
                })
                next_relationship = next(relationships, None)
            record = self._row_to_record(row)
            record["related"] = related
            record["fingerprints"] = []
            while (
                next_fingerprint is not None
                and next_fingerprint["texture_id"] == row["id"]
            ):
                record["fingerprints"].append({
                    "algorithm": next_fingerprint["algorithm"],
                    "version": next_fingerprint["algorithm_version"],
                    "digest": next_fingerprint["digest"],
                    "source_file_sha256": next_fingerprint["source_file_sha256"],
                    "image_role": next_fingerprint["image_role"],
                    "width": next_fingerprint["width"],
                    "height": next_fingerprint["height"],
                    "characteristics": json.loads(
                        next_fingerprint["characteristics_json"]
                    ),
                })
                next_fingerprint = next(fingerprints, None)
            yield record

    @staticmethod
    def _same_game_identity(left: dict[str, Any], right: dict[str, Any]) -> bool:
        if left["game_serial"] or right["game_serial"]:
            return bool(left["game_serial"]) and left["game_serial"] == right["game_serial"]
        return left["game"].casefold() == right["game"].casefold()

    @staticmethod
    def _possible_game_identity(left: dict[str, Any], right: dict[str, Any]) -> bool:
        if left["game_serial"] and right["game_serial"]:
            return left["game_serial"] == right["game_serial"]
        if left["game_serial"] or right["game_serial"]:
            return True
        return left["game"].casefold() == right["game"].casefold()

    @staticmethod
    def _same_release(left: dict[str, Any], right: dict[str, Any]) -> bool:
        return all(
            (left[field] or "").casefold() == (right[field] or "").casefold()
            for field in ("executable_crc", "region", "revision")
        )

    @staticmethod
    def _same_texture_key(left: dict[str, Any], right: dict[str, Any]) -> bool:
        return (
            left["pcsx2_identifier"].casefold() == right["pcsx2_identifier"].casefold()
            and _pcsx2_filename_key(left["file_name"])
            == _pcsx2_filename_key(right["file_name"])
        )

    def _matching_records(self, record: dict[str, Any]) -> Iterator[dict[str, Any]]:
        rows = self.connection.execute(
            """SELECT t.*, g.title AS game, g.disc_serial AS game_serial,
                      g.executable_crc, g.region, g.revision
               FROM textures t JOIN games g ON g.id=t.game_id
               WHERE t.pcsx2_identifier=? COLLATE NOCASE
               ORDER BY t.id""",
            (record["pcsx2_identifier"],),
        )
        for row in rows:
            candidate = self._row_to_record(row)
            if self._possible_game_identity(candidate, record) and self._same_texture_key(
                candidate, record
            ):
                yield candidate

    @staticmethod
    def _validate_merge_source(other: "SQLiteCatalog") -> None:
        # Do not evaluate source views, virtual tables, generated columns, or triggers.
        if other.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('view','trigger') LIMIT 1"
        ).fetchone():
            raise ValueError("A merge source cannot contain views or triggers.")
        tables = (
            "games", "game_titles", "textures", "texture_hashes", "visual_assets",
            "visual_asset_textures", "texture_relationships", "search_terms", "folders",
            "contributors", "record_revisions", "entity_types", "texture_roles",
            "categories", "entities", "entity_aliases", "entity_games",
            "entity_relation_types", "entity_relationships", "texture_entity_associations",
            "texture_categories", "entity_categories", "entity_search_terms", "entity_revisions",
        )
        table_types = {
            row["name"]: row["type"]
            for row in other.connection.execute("PRAGMA table_list")
            if row["schema"] == "main"
        }
        for table in tables:
            if table_types.get(table) != "table" or any(
                row["hidden"] for row in other.connection.execute(
                    f"PRAGMA table_xinfo({table})"
                )
            ):
                raise ValueError(f"Unsafe merge source table: {table}.")
        if other.connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Merge source contains broken references.")

    @staticmethod
    def _portable_merge_texture(record: dict[str, Any]) -> dict[str, Any]:
        return {
            **record, "path": "",
            **{
                field: _portable(record[field])
                for field in (
                    "description", "tags", "metadata", "transparency", "palette",
                    "alpha_behavior", "alpha_notes", "game", "region", "revision",
                    "source_kind", "folder",
                )
            },
        }

    @staticmethod
    def _plan_contributor_mappings(
        incoming: Sequence[sqlite3.Row], existing: dict[str, str],
    ) -> list[dict[str, Any]]:
        """Plan the same deterministic attribution mapping used by comparison and merge."""
        incoming_ids = {row["id"] for row in incoming}
        available = dict(existing)
        claimed_targets: dict[str, str] = {}
        plans: list[dict[str, Any]] = []
        for row in incoming:
            source_id = row["id"]
            display_name = _portable(row["display_name"])
            source_name = available.get(source_id)
            mapped_id = source_id
            incoming_id_collision = False
            mapping_conflicts = False
            if source_name is not None and source_name != display_name:
                mapped_id = (
                    f"{source_id}:"
                    f"{hashlib.sha256(display_name.encode('utf-8')).hexdigest()[:12]}"
                )
                incoming_id_collision = (
                    mapped_id != source_id and mapped_id in incoming_ids
                )
                mapped_name = available.get(mapped_id)
                mapping_conflicts = incoming_id_collision or (
                    mapped_name is not None and mapped_name != display_name
                )
            claimed_source = claimed_targets.get(mapped_id)
            if claimed_source is not None and claimed_source != source_id:
                mapping_conflicts = True
            mapped_name = available.get(mapped_id)
            if mapped_name is not None and mapped_name != display_name:
                mapping_conflicts = True
            if not mapping_conflicts:
                available.setdefault(mapped_id, display_name)
                claimed_targets[mapped_id] = source_id
            plans.append({
                "incoming_id": source_id,
                "incoming_display_name": display_name,
                "current_display_name": source_name,
                "mapped_id": mapped_id,
                "mapping_conflicts": mapping_conflicts,
                "incoming_id_collision": incoming_id_collision,
            })
        return plans

    def plan_contributor_mappings(
        self,
        other: "SQLiteCatalog",
        overrides: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Plan contributor attribution targets and mark collisions without catalog writes."""
        if not isinstance(other, SQLiteCatalog):
            raise TypeError("other must be an SQLiteCatalog.")
        self._validate_merge_source(other)
        if overrides is None:
            overrides = {}
        if not isinstance(overrides, dict):
            raise TypeError("Contributor mappings must map incoming IDs to target IDs.")
        incoming = list(other.connection.execute(
            "SELECT id,display_name FROM contributors ORDER BY id"
        ))
        incoming_ids = {row["id"] for row in incoming}
        unknown = set(overrides) - incoming_ids
        if unknown:
            raise ValueError("A contributor mapping refers to an unknown incoming identity.")
        existing = {
            row["id"]: row["display_name"]
            for row in self.connection.execute("SELECT id,display_name FROM contributors")
        }
        plans = self._plan_contributor_mappings(incoming, existing)
        claimed: dict[str, str] = {}
        for plan in plans:
            source_id = plan["incoming_id"]
            target_id = overrides.get(source_id, plan["mapped_id"])
            if (
                not isinstance(target_id, str) or not target_id.strip()
                or len(target_id) > 512 or "\x00" in target_id
            ):
                raise ValueError("Contributor IDs must be non-empty and at most 512 characters.")
            target_id = target_id.strip()
            display_name = plan["incoming_display_name"]
            current_name = existing.get(target_id)
            previous_source = claimed.get(target_id)
            incoming_id_collision = (
                previous_source is not None and previous_source != source_id
            )
            plan.update({
                "mapped_id": target_id,
                "current_display_name": current_name,
                "incoming_id_collision": incoming_id_collision,
                "mapping_conflicts": (
                    incoming_id_collision
                    or (current_name is not None and current_name != display_name)
                ),
            })
            if not plan["mapping_conflicts"]:
                claimed[target_id] = source_id
        return plans

    def compare(
        self, other: "SQLiteCatalog", detail_limit: int = 1000, *, detail_offset: int = 0
    ) -> dict[str, Any]:
        """Compare two catalogs without changing them or materializing either catalog.

        Returned detail arrays are capped at ``detail_limit``; total counts remain
        complete and ``details_truncated`` indicates whether any details were omitted.
        Records sharing a texture key but differing in CRC, region, or revision are
        reported as ambiguous instead of being treated as an automatic match.
        """
        if not isinstance(other, SQLiteCatalog):
            raise TypeError("other must be an SQLiteCatalog.")
        self._validate_merge_source(other)
        if detail_limit < 0 or detail_offset < 0:
            raise ValueError("Comparison detail limit and offset must be non-negative.")
        fields = (
            ("description", "description"),
            ("game", "game name"),
            ("game_serial", "game serial"),
            ("source_kind", "source folder type"),
            ("tags", "tags"),
            ("metadata", "metadata"),
            ("visual_asset_metadata", "visual asset metadata"),
            ("folder", "folder"),
            ("file_sha256", "file SHA-256"),
            ("decoded_pixel_hash", "decoded pixel hash"),
            ("rgb_hash", "RGB hash"),
            ("alpha_hash", "alpha hash"),
            ("perceptual_hash", "perceptual hash"),
            ("width", "width"),
            ("height", "height"),
            ("image_format", "image format"),
            ("alpha", "alpha channel"),
            ("transparency", "transparency"),
            ("palette", "palette"),
            ("mipmap_count", "mipmap count"),
            ("file_size", "file size"),
            ("alpha_behavior", "in-game alpha behavior"),
            ("alpha_notes", "alpha notes"),
        )
        new_textures: list[dict[str, str]] = []
        differences: list[dict[str, Any]] = []
        ambiguous: list[dict[str, Any]] = []
        new_count = shared_count = different_count = ambiguous_count = 0
        nested_details_truncated = False
        release_detail_limit = min(detail_limit, 20)

        for incoming in other._export_rows():
            incoming = self._portable_merge_texture(incoming)
            exact: dict[str, Any] | None = None
            exact_count = 0
            candidate_count = 0
            identity_ambiguous_count = 0
            current_releases: list[dict[str, str]] = []
            candidate_ids: list[str] = []
            for candidate in self._matching_records(incoming):
                candidate_count += 1
                if len(candidate_ids) < release_detail_limit:
                    candidate_ids.append(candidate["id"])
                if not self._same_game_identity(candidate, incoming):
                    identity_ambiguous_count += 1
                    if len(current_releases) < release_detail_limit:
                        current_releases.append({
                            "game": candidate["game"],
                            "game_serial": candidate["game_serial"],
                            **{field: candidate[field] for field in (
                                "executable_crc", "region", "revision"
                            )},
                        })
                    continue
                if self._same_release(candidate, incoming):
                    exact_count += 1
                    if exact is None:
                        exact = candidate
                if len(current_releases) < release_detail_limit:
                    current_releases.append({
                        "game": candidate["game"],
                        "game_serial": candidate["game_serial"],
                        **{field: candidate[field] for field in (
                            "executable_crc", "region", "revision"
                        )},
                    })
                else:
                    nested_details_truncated = True
            if not candidate_count:
                new_count += 1
                if len(new_textures) < detail_limit:
                    new_textures.append({
                        "incoming_id": incoming["id"],
                        "game": incoming["game"],
                        "file_name": incoming["file_name"],
                    })
                continue
            if identity_ambiguous_count or exact_count != 1:
                ambiguous_count += 1
                if len(ambiguous) < detail_limit:
                    if len(current_releases) < candidate_count:
                        nested_details_truncated = True
                    ambiguous.append({
                        "incoming_id": incoming["id"],
                        "candidate_ids": candidate_ids,
                        "game": incoming["game"],
                        "file_name": incoming["file_name"],
                        "game_serial": incoming["game_serial"],
                        "current_releases": current_releases,
                        "matching_record_count": candidate_count,
                        "current_releases_truncated": candidate_count > len(current_releases),
                        "exact_release_match_count": exact_count,
                        "reason": (
                            "missing_serial" if identity_ambiguous_count
                            else "release_mismatch" if exact_count == 0
                            else "multiple_exact_matches"
                        ),
                        "incoming_release": {
                            field: incoming[field]
                            for field in ("executable_crc", "region", "revision")
                        },
                    })
                continue

            assert exact is not None
            current = exact
            current_asset_metadata = self.visual_asset_metadata(current["id"])
            incoming_asset_metadata = _portable(other.visual_asset_metadata(incoming["id"]))
            shared_count += 1
            changed = []
            for field, label in fields:
                if field == "visual_asset_metadata":
                    left, right = current_asset_metadata, incoming_asset_metadata
                else:
                    left, right = current[field], incoming[field]
                left = _portable(left)
                if field == "tags":
                    different = sorted(tag.casefold() for tag in left) != sorted(
                        tag.casefold() for tag in right
                    )
                else:
                    different = left != right
                if different:
                    changed.append((field, label))
            if changed:
                different_count += 1
                if len(differences) < detail_limit:
                    differences.append({
                        "incoming_id": incoming["id"],
                        "current_id": current["id"],
                        "game": incoming["game"],
                        "file_name": incoming["file_name"],
                        "fields": [label for _, label in changed],
                        "field_keys": [field for field, _ in changed],
                        "current_game": current["game"],
                        "incoming_game": incoming["game"],
                        "game_serial": incoming["game_serial"] or current["game_serial"],
                        "field_values": {
                            label: {
                                "current": (
                                    current_asset_metadata if field == "visual_asset_metadata"
                                    else current[field][:] if isinstance(current[field], list)
                                    else current[field]
                                ),
                                "selected": (
                                    incoming_asset_metadata if field == "visual_asset_metadata"
                                    else incoming[field][:] if isinstance(incoming[field], list)
                                    else incoming[field]
                                ),
                            }
                            for field, label in changed
                        },
                    })

        encyclopedia = self._compare_encyclopedia(other, detail_limit, detail_offset)
        return {
            "new_count": new_count,
            "shared_count": shared_count,
            "different_count": different_count,
            "ambiguous_count": ambiguous_count,
            "new_textures": _portable(new_textures),
            "differences": _portable(differences),
            "ambiguous": _portable(ambiguous),
            "encyclopedia": encyclopedia,
            "details_truncated": (
                new_count > len(new_textures)
                or different_count > len(differences)
                or ambiguous_count > len(ambiguous)
                or nested_details_truncated
                or encyclopedia["details_truncated"]
            ),
        }

    @staticmethod
    def _lod_family_snapshot(
        catalog: "SQLiteCatalog", family_id: str,
    ) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        family = catalog.connection.execute(
            """SELECT e.id,e.name,e.description,e.confirmation_status,e.metadata_json,
                      t.name AS entity_type
               FROM entities e JOIN entity_types t ON t.id=e.entity_type_id
               WHERE e.id=?""",
            (family_id,),
        ).fetchone()
        if family is None or family["entity_type"].casefold() != "lod family":
            raise ValueError("The selected LOD family no longer exists.")
        documentation = {
            "name": family["name"],
            "description": family["description"],
            "confirmation_status": family["confirmation_status"],
            "metadata": json.loads(family["metadata_json"]),
        }
        members = [
            {
                "association_id": row["association_id"],
                "texture_id": row["texture_id"],
                "game_id": row["game_id"],
                "pcsx2_identifier": row["pcsx2_identifier"],
                "file_name": row["file_name"],
                "file_sha256": row["file_sha256"],
                "decoded_pixel_hash": row["decoded_pixel_hash"],
                "width": row["width"],
                "height": row["height"],
                "role": row["role"],
                "usage_context": row["usage_context"],
                "confirmation_status": row["confirmation_status"],
                "metadata": json.loads(row["metadata_json"]),
                "contributor_id": row["contributor_id"],
            }
            for row in catalog.connection.execute(
                """SELECT a.id AS association_id,a.texture_id,t.game_id,
                          t.pcsx2_identifier,t.pcsx2_filename AS file_name,
                          t.file_sha256,t.decoded_pixel_hash,t.width,t.height,
                          r.name AS role,a.usage_context,a.confirmation_status,
                          a.metadata_json,a.contributor_id
                   FROM texture_entity_associations a
                   JOIN textures t ON t.id=a.texture_id
                   JOIN texture_roles r ON r.id=a.role_id
                   WHERE a.entity_id=?
                   ORDER BY a.texture_id,a.usage_context,a.id""",
                (family_id,),
            )
        ]
        signature = hashlib.sha256(_json({
            "documentation": documentation,
            "members": members,
        }).encode("utf-8")).hexdigest()
        return signature, documentation, members

    def compare_lod_family_merge(
        self,
        other: "SQLiteCatalog",
        texture_choices: dict[str, dict[str, Any]] | None = None,
        entity_choices: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Describe complete LOD family differences using reviewed identity mappings."""
        if not isinstance(other, SQLiteCatalog) or other is self:
            raise ValueError("LOD family comparison requires a separate SQLite catalog.")
        texture_choices = texture_choices or {}
        entity_choices = entity_choices or {}
        mapping_source = other._catalog_identity() + ":"

        def entity_target(incoming_id: str, row: sqlite3.Row) -> str | None:
            choice = entity_choices.get(incoming_id)
            if choice is not None:
                if choice.get("action") in ("keep", "update"):
                    target = choice.get("target_id")
                    return target if isinstance(target, str) else None
                return None
            saved = self.connection.execute(
                """SELECT target_entity_id FROM entity_identity_mappings
                   WHERE source_entity_id=?""",
                (mapping_source + incoming_id,),
            ).fetchone()
            if saved:
                return str(saved["target_entity_id"])
            if self.connection.execute(
                "SELECT 1 FROM entities WHERE id=?", (incoming_id,),
            ).fetchone():
                return incoming_id
            incoming_type = other.connection.execute(
                "SELECT name FROM entity_types WHERE id=?",
                (row["entity_type_id"],),
            ).fetchone()
            target_type = self.connection.execute(
                "SELECT id FROM entity_types WHERE name=? COLLATE NOCASE",
                (incoming_type["name"],),
            ).fetchone() if incoming_type else None
            if target_type is None:
                return None
            count, candidates = self._entity_merge_candidates(
                row, type_id=target_type["id"],
            )
            if count == 1:
                return str(candidates[0]["id"])
            return None

        def texture_target(incoming_id: str) -> str | None:
            choice = texture_choices.get(incoming_id)
            if choice is not None:
                action = choice.get("action")
                target = choice.get("target_id")
                if action == "add":
                    return incoming_id
                if action in ("skip", "update"):
                    return target if isinstance(target, str) else None
                return None
            record = other._record_by_id(incoming_id)
            if record is None:
                return None
            candidates = list(self._matching_records(record))
            exact = [
                candidate for candidate in candidates
                if self._same_game_identity(candidate, record)
                and self._same_release(candidate, record)
            ]
            if len(exact) == 1:
                return str(exact[0]["id"])
            if not candidates and not self.connection.execute(
                "SELECT 1 FROM textures WHERE id=?", (incoming_id,),
            ).fetchone():
                return incoming_id
            return None

        conflicts = []
        families = other.connection.execute(
            """SELECT e.* FROM entities e
               JOIN entity_types t ON t.id=e.entity_type_id
               WHERE t.name='LOD family' COLLATE NOCASE
               ORDER BY e.id"""
        )
        for source_family in families:
            target_family_id = entity_target(source_family["id"], source_family)
            if target_family_id is None:
                continue
            target_family = self.connection.execute(
                "SELECT id FROM entities WHERE id=?", (target_family_id,),
            ).fetchone()
            if target_family is None:
                continue
            current_signature, current_documentation, current_members = (
                self._lod_family_snapshot(self, target_family_id)
            )
            incoming_signature, incoming_documentation, incoming_members = (
                self._lod_family_snapshot(other, source_family["id"])
            )
            mapped_members = []
            unresolved_members = []
            for member in incoming_members:
                mapped_id = texture_target(member["texture_id"])
                if mapped_id is None:
                    unresolved_members.append(member["texture_id"])
                    continue
                mapped_members.append({**member, "target_texture_id": mapped_id})
            current_by_texture = {
                member["texture_id"]: member for member in current_members
            }
            incoming_by_texture = {
                member["target_texture_id"]: member for member in mapped_members
            }
            membership_differs = set(current_by_texture) != set(incoming_by_texture)
            annotations_differ = any(
                {
                    key: current_by_texture[texture_id][key]
                    for key in (
                        "role", "usage_context", "confirmation_status", "metadata",
                    )
                } != {
                    key: member[key]
                    for key in (
                        "role", "usage_context", "confirmation_status", "metadata",
                    )
                }
                for texture_id, member in incoming_by_texture.items()
                if texture_id in current_by_texture
            )
            if (
                membership_differs or annotations_differ or unresolved_members
                or current_documentation != incoming_documentation
            ):
                conflicts.append({
                    "incoming_family_id": source_family["id"],
                    "target_family_id": target_family_id,
                    "current_signature": current_signature,
                    "incoming_signature": incoming_signature,
                    "current_documentation": current_documentation,
                    "incoming_documentation": incoming_documentation,
                    "current_members": current_members,
                    "incoming_members": mapped_members,
                    "unresolved_member_ids": unresolved_members,
                    "membership_differs": membership_differs,
                    "annotations_differ": annotations_differ,
                })
        return _portable(conflicts)

    def _entity_merge_candidates(
        self, entity: sqlite3.Row, limit: int = 20, *, type_id: str | None = None,
    ) -> tuple[int, list[sqlite3.Row]]:
        parameters = (entity["id"], _portable(entity["name"]),
                      type_id if type_id is not None else entity["entity_type_id"])
        count = self.connection.execute(
            """SELECT COUNT(*) FROM entities WHERE id=? OR
               (name=? COLLATE NOCASE AND entity_type_id=?)""", parameters,
        ).fetchone()[0]
        candidates = list(self.connection.execute(
            """SELECT * FROM entities WHERE id=? OR
               (name=? COLLATE NOCASE AND entity_type_id=?) ORDER BY id LIMIT ?""",
            (*parameters, limit),
        ))
        return count, candidates

    @staticmethod
    def _portable_entity_values(
        entity: sqlite3.Row, *, type_id: str | None = None,
    ) -> tuple[Any, ...]:
        return (
            type_id if type_id is not None else entity["entity_type_id"],
            _portable(entity["name"]),
            _portable(entity["description"]), entity["confirmation_status"],
            _json(_portable(json.loads(entity["metadata_json"]))),
        )

    @staticmethod
    def _vocabulary_match(
        connection: sqlite3.Connection, table: str, values: tuple[Any, ...],
    ) -> str | None:
        """Find an identical definition, never masking an ID or name collision."""
        if table == "categories":
            matches = connection.execute(
                "SELECT * FROM categories WHERE id=? OR "
                "(name=? COLLATE NOCASE AND parent_id IS ?)", values[:3],
            ).fetchall()
        else:
            matches = connection.execute(
                f"SELECT * FROM {table} WHERE id=? OR name=? COLLATE NOCASE", values[:2],
            ).fetchall()
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError(f"Encyclopedia {table} definition conflict.")
        existing = tuple(matches[0])
        if existing[1:] != values[1:] or (
            existing[0] != values[0] and not (existing[-1] == 1 and values[-1] == 1)
        ):
            raise ValueError(f"Encyclopedia {table} definition conflict.")
        return existing[0]

    def _same_entity_game_context(
        self, entity_id: str, other: "SQLiteCatalog", incoming_id: str,
    ) -> bool:
        sql = """SELECT g.id,g.title,g.disc_serial,g.executable_crc,g.region,g.revision
                 FROM entity_games eg JOIN games g ON g.id=eg.game_id
                 WHERE eg.entity_id=? ORDER BY g.id"""
        left = self.connection.execute(sql, (entity_id,))
        right = other.connection.execute(sql, (incoming_id,))
        while True:
            current, incoming = left.fetchone(), right.fetchone()
            if current is None or incoming is None:
                return current is None and incoming is None
            if tuple(current) != tuple(incoming):
                return False

    def _compare_encyclopedia(
        self, other: "SQLiteCatalog", limit: int, offset: int = 0
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "new_count": 0, "shared_count": 0, "different_count": 0,
            "ambiguous_count": 0, "new_entities": [], "differences": [],
            "ambiguous": [], "details_truncated": False,
            "source_contributor_count": 0, "contributor_conflict_count": 0,
            "contributor_conflicts": [], "contributor_conflicts_truncated": False,
        }
        tables = (
            "entity_types", "texture_roles", "categories", "entity_relation_types",
            "entities", "entity_aliases", "entity_games", "entity_categories",
            "entity_relationships", "texture_entity_associations", "texture_categories",
            "entity_revisions",
        )
        result["source_metadata_counts"] = {
            table: other.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        }
        incoming_contributors = list(other.connection.execute(
            "SELECT id,display_name FROM contributors ORDER BY id"
        ))
        current_contributors = {
            row["id"]: row["display_name"]
            for row in self.connection.execute("SELECT id,display_name FROM contributors")
        }
        contributor_plans = self._plan_contributor_mappings(
            incoming_contributors, current_contributors,
        )
        result["source_contributor_count"] = len(incoming_contributors)
        for plan in contributor_plans:
            if (plan["mapped_id"] == plan["incoming_id"]
                    and not plan["mapping_conflicts"]):
                continue
            result["contributor_conflict_count"] += 1
            if len(result["contributor_conflicts"]) < limit:
                result["contributor_conflicts"].append({
                    **plan,
                    "current_display_name": _portable(plan["current_display_name"])
                    if plan["current_display_name"] is not None else None,
                })
            else:
                result["contributor_conflicts_truncated"] = True
        if result["contributor_conflicts_truncated"]:
            result["details_truncated"] = True
        mapping_source = other._catalog_identity() + ":"
        for entity in other.connection.execute("SELECT * FROM entities ORDER BY id"):
            source_type = other.connection.execute(
                "SELECT * FROM entity_types WHERE id=?", (entity["entity_type_id"],)
            ).fetchone()
            type_id = entity["entity_type_id"]
            if source_type is not None:
                try:
                    type_id = self._vocabulary_match(
                        self.connection, "entity_types",
                        (source_type["id"], _portable(source_type["name"]),
                         _portable(source_type["description"]), source_type["is_custom"]),
                    ) or type_id
                except ValueError:
                    pass  # The merge will reject the conflicting vocabulary definition.
            saved_mapping = self.connection.execute(
                """SELECT m.target_entity_id,m.source_type_id,e.entity_type_id
                   FROM entity_identity_mappings m
                   JOIN entities e ON e.id=m.target_entity_id
                   WHERE m.source_entity_id=?""",
                (mapping_source + entity["id"],),
            ).fetchone()
            if saved_mapping is not None:
                if (saved_mapping["source_type_id"] != entity["entity_type_id"]
                        or saved_mapping["entity_type_id"] != type_id):
                    raise ValueError(
                        f"Saved entity identity mapping conflicts with incoming type: {entity['id']}."
                    )
                candidates = list(self.connection.execute(
                    "SELECT * FROM entities WHERE id=?", (saved_mapping["target_entity_id"],)
                ))
                candidate_count = len(candidates)
            else:
                candidate_count, candidates = self._entity_merge_candidates(entity, type_id=type_id)
            detail = {"incoming_id": entity["id"], "name": _portable(entity["name"]),
                      "entity_type_id": entity["entity_type_id"]}
            if not candidate_count:
                count, key = "new_count", "new_entities"
            elif candidate_count != 1 or candidates[0]["id"] != entity["id"]:
                count, key = "ambiguous_count", "ambiguous"
                detail["candidate_ids"] = [candidate["id"] for candidate in candidates]
                detail["candidate_count"] = candidate_count
                if candidate_count > len(candidates):
                    result["details_truncated"] = True
            elif (self._portable_entity_values(candidates[0]) != self._portable_entity_values(
                      entity, type_id=type_id)
                  or candidates[0]["contributor_id"] != entity["contributor_id"]
                  or candidates[0]["created_at"] != entity["created_at"]
                  or not self._same_entity_game_context(candidates[0]["id"], other, entity["id"])
                  or (entity["contributor_id"] is not None and
                      self.connection.execute(
                          "SELECT display_name FROM contributors WHERE id=?",
                          (entity["contributor_id"],),
                      ).fetchone()[0] != other.connection.execute(
                          "SELECT display_name FROM contributors WHERE id=?",
                          (entity["contributor_id"],),
                      ).fetchone()[0])):
                count, key = "different_count", "differences"
                detail["current_id"] = candidates[0]["id"]
                detail["current"] = self._portable_entity_values(candidates[0])
                detail["incoming"] = self._portable_entity_values(entity)
                detail["game_context_differs"] = not self._same_entity_game_context(
                    candidates[0]["id"], other, entity["id"]
                )
            else:
                result["shared_count"] += 1
                continue
            result[count] += 1
            if result[count] > offset and len(result[key]) < limit:
                result[key].append(detail)
            if result[count] > offset + limit:
                result["details_truncated"] = True
        result["detail_offset"] = offset
        result["detail_limit"] = limit
        result["has_more_conflicts"] = (
            result["different_count"] > offset + len(result["differences"])
            or result["ambiguous_count"] > offset + len(result["ambiguous"])
        )
        return result

    def _record_by_id(self, texture_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            f"""SELECT t.*,g.id AS game_id,g.title AS game,g.disc_serial AS game_serial,
                      g.executable_crc, g.region, g.revision,
                      ({documentation_status_sql("t")}) AS documentation_status
               FROM textures t JOIN games g ON g.id=t.game_id
               WHERE t.id=?""",
            (texture_id,),
        ).fetchone()
        if row is None:
            return None
        record = self._row_to_record(row)
        record["fingerprints"] = self.image_fingerprints(texture_id)
        return record

    def image_fingerprints(
        self, texture_id: str, *, texture_level_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Return portable image fingerprints without exposing local file paths."""
        return [
            {
                "algorithm": row["algorithm"],
                "version": row["algorithm_version"],
                "digest": row["digest"],
                "source_file_sha256": row["source_file_sha256"],
                "image_role": row["image_role"],
                "width": row["width"],
                "height": row["height"],
                "characteristics": json.loads(row["characteristics_json"]),
            }
            for row in self.connection.execute(
                """SELECT algorithm,algorithm_version,digest,source_file_sha256,image_role,
                          width,height,characteristics_json
                   FROM image_fingerprints WHERE texture_id=? AND algorithm_version>0"""
                + (" AND file_version_id IS NULL" if texture_level_only else "")
                + " ORDER BY image_role,algorithm,algorithm_version,digest",
                (texture_id,),
            )
        ]

    @staticmethod
    def _image_fingerprint_id(
        texture_id: str, file_version_id: str | None, image_role: str,
        algorithm: str, version: int, digest: str, source_file_sha256: str,
    ) -> str:
        return uuid.uuid5(
            TEXTURE_ID_NAMESPACE,
            _json([
                "image-fingerprint", texture_id, file_version_id, image_role,
                algorithm, version, digest, source_file_sha256,
            ]),
        ).hex

    def _insert_image_fingerprint(
        self,
        connection: sqlite3.Connection,
        texture_id: str,
        fingerprint: dict[str, Any],
        *,
        file_version_id: str | None = None,
    ) -> str:
        item = _clean_image_fingerprints([fingerprint])[0]
        fingerprint_id = self._image_fingerprint_id(
            texture_id, file_version_id, item["image_role"], item["algorithm"],
            item["version"], item["digest"], item["source_file_sha256"],
        )
        connection.execute(
            """INSERT OR IGNORE INTO image_fingerprints(
                   id,texture_id,file_version_id,image_role,algorithm,algorithm_version,
                   digest,source_file_sha256,width,height,characteristics_json
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                fingerprint_id, texture_id, file_version_id, item["image_role"],
                item["algorithm"], item["version"], item["digest"],
                item["source_file_sha256"], item["width"], item["height"],
                _json(_portable(item["characteristics"])),
            ),
        )
        if item["algorithm"] == "phash64" and item["version"] == 1:
            existing = connection.execute(
                "SELECT characteristics_json FROM image_fingerprints WHERE id=?",
                (fingerprint_id,),
            ).fetchone()
            if existing is not None:
                previous = json.loads(existing["characteristics_json"])
                if (
                    "normalized_rgb_16" not in previous
                    and "normalized_rgb_16" in item["characteristics"]
                ):
                    connection.execute(
                        "UPDATE image_fingerprints SET characteristics_json=? WHERE id=?",
                        (_json(_portable(item["characteristics"])), fingerprint_id),
                    )
        if item["algorithm"] in ("phash64", "alpha_phash64") and item["version"] == 1:
            for index in range(8):
                connection.execute(
                    """INSERT OR IGNORE INTO image_fingerprint_bands(
                           fingerprint_id,band_number,band_value
                       ) VALUES(?,?,?)""",
                    (
                        fingerprint_id, index,
                        item["digest"][index * 2:(index + 1) * 2],
                    ),
                )
        return fingerprint_id

    def visual_asset_metadata(self, texture_id: str) -> dict[str, Any]:
        row = self.connection.execute(
            """SELECT va.metadata_json
               FROM visual_assets va
               JOIN visual_asset_textures vat ON vat.visual_asset_id=va.id
               WHERE vat.texture_id=?""",
            (texture_id,),
        ).fetchone()
        return json.loads(row["metadata_json"]) if row else {}

    def _update_merged_record(
        self,
        connection: sqlite3.Connection,
        current: dict[str, Any],
        incoming: dict[str, Any],
        fields: dict[str, str],
        contributor_id: str | None,
        *,
        record_revision: bool = True,
        search_batch: str | None = None,
    ) -> bool:
        allowed = {
            "description", "game", "game_serial", "executable_crc", "region", "revision",
            "source_kind", "tags", "metadata", "folder",
            *HASH_FIELDS, "width", "height", "image_format", "alpha", "transparency",
            "palette", "mipmap_count", "file_size", "alpha_behavior", "alpha_notes",
            "visual_asset_metadata",
        }
        if set(fields) - allowed:
            raise ValueError("Merge choices contain unsupported fields.")
        if any(
            value not in ("current", "incoming")
            and not (field in ("tags", "folder") and value == "combine")
            for field, value in fields.items()
        ):
            raise ValueError("Field choices must be current, incoming, or combine compatible values.")
        previous = _clean_record(current)
        current_asset_metadata = self.visual_asset_metadata(current["id"])
        incoming_asset_metadata = _portable(incoming.get("visual_asset_metadata", {}))
        existing_updated_asset = None
        if incoming.get("decoded_pixel_hash"):
            existing_updated_asset = connection.execute(
                "SELECT metadata_json FROM visual_assets WHERE decoded_pixel_hash=?",
                (incoming["decoded_pixel_hash"],),
            ).fetchone()
        existing_updated_asset_metadata = (
            json.loads(existing_updated_asset["metadata_json"])
            if existing_updated_asset is not None else {}
        )
        update_asset_metadata = (
            fields.get("visual_asset_metadata") == "incoming"
            and current_asset_metadata != incoming_asset_metadata
        )
        updated = dict(previous)
        known_fingerprints = {
            (
                item["algorithm"], item["version"], item["digest"],
                item["source_file_sha256"], item["image_role"],
            )
            for item in previous["fingerprints"]
        }
        for item in incoming["fingerprints"]:
            key = (
                item["algorithm"], item["version"], item["digest"],
                item["source_file_sha256"], item["image_role"],
            )
            if key not in known_fingerprints:
                updated["fingerprints"].append(item)
                known_fingerprints.add(key)
        for field, selected in fields.items():
            if field == "visual_asset_metadata":
                continue
            if selected == "incoming":
                updated[field] = incoming[field]
            elif selected == "combine" and field == "tags":
                merged_tags = list(previous["tags"])
                known_tags = {tag.casefold() for tag in merged_tags}
                for tag in incoming["tags"]:
                    if tag.casefold() not in known_tags:
                        merged_tags.append(tag)
                        known_tags.add(tag.casefold())
                updated[field] = merged_tags
            elif selected == "combine" and field == "folder":
                current_folder = previous["folder"]
                incoming_folder = incoming["folder"]
                if not current_folder:
                    updated[field] = incoming_folder
                elif not incoming_folder:
                    updated[field] = current_folder
                elif incoming_folder.casefold().startswith(current_folder.casefold() + "/"):
                    updated[field] = incoming_folder
                elif current_folder.casefold().startswith(incoming_folder.casefold() + "/"):
                    updated[field] = current_folder
                else:
                    raise ValueError("Only parent/child folder categories can be combined.")
            elif selected not in ("current", "combine"):
                raise ValueError(f"Unsupported field choice for {field}.")
        if (
            fields.get("description") == "incoming"
            and fields.get("metadata") != "incoming"
            and updated["metadata"].get("description_origin")
            == "folder_filename_suggestion"
        ):
            updated["metadata"] = dict(updated["metadata"])
            updated["metadata"].pop("description_origin", None)
        updated = _clean_record(updated)
        if updated == previous and not update_asset_metadata:
            return False
        asset_metadata_choice = fields.get("visual_asset_metadata")
        if asset_metadata_choice == "incoming":
            resulting_asset_metadata = incoming_asset_metadata
        elif asset_metadata_choice == "current":
            resulting_asset_metadata = current_asset_metadata
        else:
            resulting_asset_metadata = (
                existing_updated_asset_metadata
                if existing_updated_asset_metadata else current_asset_metadata
            )

        if "visual_asset_metadata" in fields:
            old_payload = _json({
                "texture": previous,
                "visual_asset_metadata": current_asset_metadata,
            })
            new_payload = _json({
                "texture": updated,
                "visual_asset_metadata": resulting_asset_metadata,
            })
        else:
            old_payload, new_payload = _json(previous), _json(updated)
        old_game_id = self._game_id(previous)
        game_id = self._game_id(updated)
        connection.execute(
            """INSERT INTO games(id, title, disc_serial, executable_crc, region, revision)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 title=CASE WHEN ? THEN excluded.title ELSE games.title END,
                 executable_crc=CASE WHEN excluded.executable_crc=''
                                     THEN games.executable_crc ELSE excluded.executable_crc END,
                 region=CASE WHEN excluded.region='' THEN games.region ELSE excluded.region END,
                 revision=CASE WHEN excluded.revision='' THEN games.revision ELSE excluded.revision END""",
            (game_id, updated["game"], updated["game_serial"], updated["executable_crc"],
             updated["region"], updated["revision"], int("game" in fields and fields["game"] == "incoming")),
        )
        for title_game_id, title in (
            (old_game_id, previous["game"]),
            (game_id, updated["game"]),
        ):
            connection.execute(
                "INSERT OR IGNORE INTO game_titles(game_id, title, normalized_title) VALUES (?, ?, ?)",
                (title_game_id, title, title.casefold()),
            )
        if updated["folder"]:
            connection.execute(
                "INSERT OR IGNORE INTO folders(name) VALUES (?)", (updated["folder"],)
            )
        connection.execute(
            """UPDATE textures SET game_id=?, file_sha256=?, decoded_pixel_hash=?,
                      rgb_hash=?, alpha_hash=?, perceptual_hash=?, image_format=?,
                      transparency_json=?, palette_json=?, mipmap_count=?, file_size=?,
                      description=?, tags_json=?, metadata_json=?, source_kind=?, folder=?, width=?,
                      height=?, alpha=?, alpha_behavior=?, alpha_notes=?
               WHERE id=?""",
            (game_id, *(updated[field] for field in HASH_FIELDS), updated["image_format"],
             _json(updated["transparency"]) if updated["transparency"] is not None else None,
             _json(updated["palette"]) if updated["palette"] is not None else None,
             updated["mipmap_count"], updated["file_size"], updated["description"],
             _json(updated["tags"]), _json(updated["metadata"]),
             updated["source_kind"], updated["folder"],
             updated["width"], updated["height"],
             None if updated["alpha"] is None else int(updated["alpha"]),
             updated["alpha_behavior"], updated["alpha_notes"], updated["id"]),
        )
        connection.execute("DELETE FROM texture_hashes WHERE texture_id=?", (updated["id"],))
        for kind in HASH_FIELDS:
            if updated[kind]:
                connection.execute(
                    "INSERT INTO texture_hashes(texture_id, kind, value) VALUES (?, ?, ?)",
                    (updated["id"], kind, updated[kind]),
                )
        for fingerprint in updated["fingerprints"]:
            self._insert_image_fingerprint(connection, updated["id"], fingerprint)
        connection.execute(
            "DELETE FROM visual_asset_textures WHERE texture_id=?", (updated["id"],)
        )
        connection.execute(
            """DELETE FROM visual_assets WHERE id NOT IN
               (SELECT visual_asset_id FROM visual_asset_textures)"""
        )
        if updated["decoded_pixel_hash"]:
            asset_id = f"pixel:{updated['decoded_pixel_hash']}"
            connection.execute(
                "INSERT OR IGNORE INTO visual_assets(id, decoded_pixel_hash) VALUES (?, ?)",
                (asset_id, updated["decoded_pixel_hash"]),
            )
            connection.execute(
                "INSERT INTO visual_asset_textures(visual_asset_id, texture_id) VALUES (?, ?)",
                (asset_id, updated["id"]),
            )
            if resulting_asset_metadata:
                connection.execute(
                    "UPDATE visual_assets SET metadata_json=? WHERE id=?",
                    (_json(resulting_asset_metadata), asset_id),
                )

        search_record = dict(updated)
        search_record["file_name"] = updated["file_name"]
        search_record["game"] = updated["game"]
        search_record["game_serial"] = updated["game_serial"]
        content = self._searchable(search_record)
        connection.execute("DELETE FROM search_terms WHERE texture_id=?", (updated["id"],))
        terms = {term.casefold() for term in TOKEN_RE.findall(content)}
        connection.executemany(
            "INSERT OR IGNORE INTO search_terms(texture_id, term) VALUES (?, ?)",
            ((updated["id"], term) for term in terms),
        )
        if self.fts5_available:
            if search_batch is None:
                connection.execute(
                    "DELETE FROM texture_search WHERE texture_id=?", (updated["id"],)
                )
                connection.execute(
                    "INSERT INTO texture_search(texture_id, content) VALUES (?, ?)",
                    (updated["id"], content),
                )
            else:
                connection.execute(
                    """INSERT INTO temp.bulk_search_updates(batch_id, texture_id, content)
                       VALUES (?, ?, ?)
                       ON CONFLICT(batch_id, texture_id) DO UPDATE SET content=excluded.content""",
                    (search_batch, updated["id"], content),
                )

        if not record_revision:
            return True
        if contributor_id and connection.execute(
            "SELECT 1 FROM contributors WHERE id=?", (contributor_id,)
        ).fetchone() is None:
            raise ValueError("Register the contributor before recording merge revisions.")
        revision = connection.execute(
            "SELECT COALESCE(MAX(revision), 0) + 1 FROM record_revisions WHERE texture_id=?",
            (updated["id"],),
        ).fetchone()[0]
        connection.execute(
            """INSERT INTO record_revisions(
                   texture_id, contributor_id, revision, payload_json, moderation_status
               ) VALUES (?, ?, ?, ?, 'unreviewed')""",
            (updated["id"], contributor_id, revision, _json({
                "before": json.loads(old_payload),
                "after": json.loads(new_payload),
                "source": "merge",
            })),
        )
        return True

    def _merge_encyclopedia(
        self, connection: sqlite3.Connection, other: "SQLiteCatalog",
        choices: dict[str, dict[str, Any]], contributor_map: dict[str, str],
        lod_family_choices: dict[str, dict[str, Any]],
    ) -> None:
        """Merge portable encyclopedia data, rejecting any unhandled conflict."""
        def contributor(identifier: str | None) -> str | None:
            if identifier is None:
                return None
            if identifier not in contributor_map:
                raise ValueError("Encyclopedia contributor is missing.")
            return contributor_map[identifier]

        def portable_json(value: str) -> str:
            return _json(_portable(json.loads(value)))

        selected_target_families: set[str] = set()
        for source_family_id, decision in lod_family_choices.items():
            if not isinstance(decision, dict):
                raise ValueError("Invalid LOD family merge choice.")
            target_family_id = decision.get("target_family_id")
            if not isinstance(target_family_id, str):
                raise ValueError("LOD family merge choice is missing its target.")
            if target_family_id in selected_target_families:
                raise ValueError("Multiple incoming LOD families cannot replace one target family.")
            selected_target_families.add(target_family_id)
            try:
                current_signature, _, _ = self._lod_family_snapshot(
                    self, target_family_id,
                )
                incoming_signature, _, _ = self._lod_family_snapshot(
                    other, source_family_id,
                )
            except ValueError as error:
                raise ValueError("LOD family evidence is stale; compare the merge again.") from error
            if (
                decision.get("current_signature") != current_signature
                or decision.get("incoming_signature") != incoming_signature
            ):
                raise ValueError("LOD family evidence is stale; compare the merge again.")

        vocabulary_maps: dict[str, dict[str, str]] = {}
        for table in ("entity_types", "texture_roles"):
            vocabulary_maps[table] = {}
            mapped_targets: set[str] = set()
            for row in other.connection.execute(f"SELECT * FROM {table} ORDER BY id"):
                values = (row["id"], _portable(row["name"]),
                          _portable(row["description"]), row["is_custom"])
                target_id = self._vocabulary_match(connection, table, values)
                if target_id is None:
                    connection.execute(f"INSERT INTO {table} VALUES(?,?,?,?)", values)
                    target_id = row["id"]
                if target_id in mapped_targets:
                    raise ValueError(f"Encyclopedia {table} definition conflict.")
                mapped_targets.add(target_id)
                vocabulary_maps[table][row["id"]] = target_id

        for row in other.connection.execute("SELECT * FROM entity_relation_types ORDER BY name"):
            values = (_portable(row["name"]), row["hierarchical"], row["is_custom"])
            existing = connection.execute(
                "SELECT * FROM entity_relation_types WHERE name=? COLLATE NOCASE",
                (values[0],),
            ).fetchone()
            if existing and tuple(existing) != values:
                raise ValueError("Encyclopedia relationship type conflict.")
            if not existing:
                connection.execute("INSERT INTO entity_relation_types VALUES(?,?,?)", values)

        pending = {row["id"]: row for row in other.connection.execute("SELECT * FROM categories")}
        category_map: dict[str, str] = {}
        mapped_categories: set[str] = set()
        while pending:
            ready = [row for row in pending.values()
                     if row["parent_id"] is None or row["parent_id"] not in pending]
            if not ready:
                raise ValueError("Category hierarchy contains a cycle.")
            for row in ready:
                parent_id = (category_map.get(row["parent_id"])
                             if row["parent_id"] is not None else None)
                if row["parent_id"] is not None and parent_id is None:
                    raise ValueError("Category hierarchy has a missing parent.")
                values = (row["id"], _portable(row["name"]), parent_id,
                          _portable(row["description"]), row["is_custom"])
                if values[2] is not None and not connection.execute(
                    "SELECT 1 FROM categories WHERE id=?", (values[2],)
                ).fetchone():
                    raise ValueError("Category hierarchy has a missing parent.")
                target_id = self._vocabulary_match(connection, "categories", values)
                if target_id is None:
                    connection.execute("INSERT INTO categories VALUES(?,?,?,?,?)", values)
                    target_id = row["id"]
                if target_id in mapped_categories:
                    raise ValueError("Encyclopedia categories definition conflict.")
                mapped_categories.add(target_id)
                category_map[row["id"]] = target_id
                del pending[row["id"]]

        entity_map: dict[str, str] = {}
        mapping_source = other._catalog_identity() + ":"
        for row in other.connection.execute("SELECT * FROM entities ORDER BY id"):
            type_id = vocabulary_maps["entity_types"][row["entity_type_id"]]
            candidate_count, candidates = self._entity_merge_candidates(row, type_id=type_id)
            choice = choices.get(row["id"])
            saved_mapping = connection.execute(
                """SELECT m.target_entity_id,m.source_type_id,e.entity_type_id
                   FROM entity_identity_mappings m
                   JOIN entities e ON e.id=m.target_entity_id
                   WHERE m.source_entity_id=?""",
                (mapping_source + row["id"],),
            ).fetchone()
            if choice is None and saved_mapping is not None:
                if (saved_mapping["source_type_id"] != row["entity_type_id"]
                        or saved_mapping["entity_type_id"] != type_id):
                    raise ValueError(
                        f"Saved entity identity mapping conflicts with incoming type: {row['id']}."
                    )
                choice = {"action": "keep", "target_id": saved_mapping["target_entity_id"]}
            values = (*self._portable_entity_values(row, type_id=type_id),
                      contributor(row["contributor_id"]),
                      row["created_at"])
            if choice is None:
                if not candidate_count:
                    action = "add"
                elif (candidate_count == 1 and candidates[0]["id"] == row["id"]
                      and (*self._portable_entity_values(candidates[0]),
                           candidates[0]["contributor_id"], candidates[0]["created_at"]) == values
                      and self._same_entity_game_context(row["id"], other, row["id"])):
                    action = "keep"
                    choice = {"target_id": row["id"]}
                else:
                    raise ValueError(f"Unresolved encyclopedia entity: {row['id']}.")
            elif isinstance(choice, dict):
                action = choice.get("action")
            else:
                raise ValueError(f"Invalid encyclopedia entity choice: {row['id']}.")
            if action == "add":
                if connection.execute("SELECT 1 FROM entities WHERE id=?", (row["id"],)).fetchone():
                    raise ValueError(f"Encyclopedia entity id already exists: {row['id']}.")
                connection.execute(
                    "INSERT INTO entities(id,entity_type_id,name,description,"
                    "confirmation_status,metadata_json,contributor_id,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)", (row["id"], *values),
                )
                entity_map[row["id"]] = row["id"]
                connection.execute(
                    """INSERT INTO entity_identity_mappings(
                           source_entity_id,target_entity_id,source_type_id
                       ) VALUES(?,?,?)
                       ON CONFLICT(source_entity_id) DO UPDATE SET
                           target_entity_id=excluded.target_entity_id,
                           source_type_id=excluded.source_type_id,
                           mapped_at=CURRENT_TIMESTAMP""",
                    (mapping_source + row["id"], row["id"], row["entity_type_id"]),
                )
            elif action == "skip":
                continue
            elif action == "keep":
                target = choice.get("target_id")
                if not isinstance(target, str) or not connection.execute(
                    """SELECT 1 FROM entities WHERE id=? AND
                       (id=? OR (name=? COLLATE NOCASE AND entity_type_id=?))""",
                    (target, row["id"], _portable(row["name"]), type_id),
                ).fetchone():
                    raise ValueError(f"Invalid encyclopedia entity target: {row['id']}.")
                current_games = connection.execute(
                    "SELECT 1 FROM entity_games WHERE entity_id=? LIMIT 1", (target,)
                ).fetchone()
                incoming_games = other.connection.execute(
                    "SELECT 1 FROM entity_games WHERE entity_id=? LIMIT 1", (row["id"],)
                ).fetchone()
                if current_games and incoming_games and not self._same_entity_game_context(
                    target, other, row["id"]
                ):
                    raise ValueError("Encyclopedia entity game contexts conflict.")
                entity_map[row["id"]] = target
                connection.execute(
                    """INSERT INTO entity_identity_mappings(
                           source_entity_id,target_entity_id,source_type_id
                       ) VALUES(?,?,?)
                       ON CONFLICT(source_entity_id) DO UPDATE SET
                           target_entity_id=excluded.target_entity_id,
                           source_type_id=excluded.source_type_id,
                           mapped_at=CURRENT_TIMESTAMP""",
                    (mapping_source + row["id"], target, row["entity_type_id"]),
                )
            elif action == "update":
                target = choice.get("target_id")
                if not isinstance(target, str) or not connection.execute(
                    """SELECT 1 FROM entities WHERE id=? AND
                       (id=? OR (name=? COLLATE NOCASE AND entity_type_id=?))""",
                    (target, row["id"], _portable(row["name"]), type_id),
                ).fetchone():
                    raise ValueError(f"Invalid encyclopedia entity target: {row['id']}.")
                fields = choice.get("fields", {})
                if not isinstance(fields, dict):
                    raise ValueError(f"Invalid encyclopedia entity fields: {row['id']}.")
                allowed = {"entity_type_id", "name", "description", "confirmation_status",
                           "metadata_json"}
                if set(fields) - allowed:
                    raise ValueError(f"Unsupported encyclopedia fields: {row['id']}.")
                if any(
                    resolution not in ("current", "incoming", "combine")
                    or (resolution == "combine" and field not in ("description", "metadata_json"))
                    for field, resolution in fields.items()
                ):
                    raise ValueError(f"Invalid encyclopedia field resolution: {row['id']}.")
                existing = connection.execute(
                    "SELECT * FROM entities WHERE id=?", (target,)
                ).fetchone()
                updated_values = {
                    "entity_type_id": existing["entity_type_id"],
                    "name": existing["name"],
                    "description": existing["description"],
                    "confirmation_status": existing["confirmation_status"],
                    "metadata_json": existing["metadata_json"],
                }
                incoming_values = {
                    "entity_type_id": type_id,
                    "name": _portable(row["name"]),
                    "description": _portable(row["description"]),
                    "confirmation_status": row["confirmation_status"],
                    "metadata_json": portable_json(row["metadata_json"]),
                }
                for field, selected in fields.items():
                    if selected == "incoming":
                        updated_values[field] = incoming_values[field]
                    elif selected == "combine" and field == "description":
                        parts = list(dict.fromkeys(
                            part for part in (
                                updated_values[field].strip(),
                                incoming_values[field].strip(),
                            ) if part
                        ))
                        updated_values[field] = "\n\n".join(parts)
                    elif selected == "combine" and field == "metadata_json":
                        current_metadata = json.loads(updated_values[field])
                        incoming_metadata = json.loads(incoming_values[field])
                        collisions = {
                            key for key in current_metadata.keys() & incoming_metadata.keys()
                            if current_metadata[key] != incoming_metadata[key]
                        }
                        if collisions:
                            raise ValueError(
                                f"Conflicting encyclopedia metadata keys for {row['id']}: "
                                + ", ".join(sorted(collisions))
                            )
                        updated_values[field] = _json({
                            **current_metadata, **incoming_metadata,
                        })
                    elif selected not in ("current", "combine"):
                        raise ValueError(f"Invalid encyclopedia field choice for {row['id']}.")
                if updated_values["confirmation_status"] not in (
                    "confirmed", "suggested", "unverified"
                ):
                    raise ValueError("Invalid encyclopedia confirmation status.")
                if updated_values != {
                    field: existing[field] for field in allowed
                }:
                    connection.execute(
                        """UPDATE entities SET entity_type_id=?,name=?,description=?,
                               confirmation_status=?,metadata_json=? WHERE id=?""",
                        tuple(updated_values[field] for field in (
                            "entity_type_id", "name", "description",
                            "confirmation_status", "metadata_json",
                        )) + (target,),
                    )
                    self._refresh_entity_search(connection, target)
                    self._record_entity_revision(
                        connection, target, {
                            "source": "community_merge",
                            "before": {field: existing[field] for field in allowed},
                            "after": updated_values,
                        }, contributor(row["contributor_id"]),
                        updated_values["confirmation_status"],
                    )
                entity_map[row["id"]] = target
                connection.execute(
                    """INSERT INTO entity_identity_mappings(
                           source_entity_id,target_entity_id,source_type_id
                       ) VALUES(?,?,?)
                       ON CONFLICT(source_entity_id) DO UPDATE SET
                           target_entity_id=excluded.target_entity_id,
                           source_type_id=excluded.source_type_id,
                           mapped_at=CURRENT_TIMESTAMP""",
                    (mapping_source + row["id"], target, row["entity_type_id"]),
                )
            else:
                raise ValueError(f"Unsupported encyclopedia entity action: {row['id']}.")

        def texture(identifier: str) -> str:
            mapped = connection.execute(
                "SELECT target_id FROM merge_id_map WHERE source_id=?", (identifier,)
            ).fetchone()
            if mapped is None or mapped["target_id"] is None:
                raise ValueError(f"Encyclopedia metadata has unresolved texture: {identifier}.")
            return mapped["target_id"]

        handled_lod_families: set[str] = set()
        for source_family_id, decision in lod_family_choices.items():
            action = decision.get("action")
            target_family_id = decision.get("target_family_id")
            if (
                action not in ("existing", "incoming", "manual")
                or entity_map.get(source_family_id) != target_family_id
            ):
                raise ValueError("Invalid or unresolved LOD family merge choice.")
            target_family = self.get_entity(target_family_id)
            if target_family is None or target_family["entity_type"].casefold() != "lod family":
                raise ValueError("The selected LOD family no longer exists.")
            release_id = target_family["metadata"].get("lod_release_game_id")
            if not isinstance(release_id, str) or not release_id:
                raise ValueError("LOD family is missing its exact release identity.")
            if action == "existing":
                handled_lod_families.add(source_family_id)
                continue

            def association_rows(
                source_catalog: "SQLiteCatalog", family_id: str,
                *, incoming: bool,
            ) -> dict[str, dict[str, Any]]:
                result: dict[str, dict[str, Any]] = {}
                for row in source_catalog.connection.execute(
                    """SELECT a.*,t.game_id,r.name AS role
                       FROM texture_entity_associations a
                       JOIN textures t ON t.id=a.texture_id
                       JOIN texture_roles r ON r.id=a.role_id
                       WHERE a.entity_id=? ORDER BY a.texture_id,a.id""",
                    (family_id,),
                ):
                    mapped_texture = texture(row["texture_id"]) if incoming else row["texture_id"]
                    if row["game_id"] != release_id:
                        raise ValueError("LOD family associations cannot cross game releases.")
                    if mapped_texture in result:
                        raise ValueError("LOD family has multiple annotations for one member.")
                    association = dict(row)
                    association["texture_id"] = mapped_texture
                    if incoming:
                        association["role_id"] = vocabulary_maps["texture_roles"].get(
                            row["role_id"]
                        )
                        association["contributor_id"] = contributor(row["contributor_id"])
                    if not association["role_id"]:
                        raise ValueError("LOD family member role is unavailable.")
                    result[mapped_texture] = association
                return result

            current_rows = association_rows(
                self, target_family_id, incoming=False,
            )
            incoming_rows = association_rows(
                other, source_family_id, incoming=True,
            )
            if action == "incoming":
                selected = [
                    (texture(item["id"]), "incoming")
                    for item in other.lod_family_members(source_family_id)
                ]
            else:
                raw_members = decision.get("members")
                if not isinstance(raw_members, list) or len(raw_members) > 5000:
                    raise ValueError("Manual LOD family membership is invalid or too large.")
                selected = []
                for member in raw_members:
                    if not isinstance(member, dict):
                        raise ValueError("Manual LOD family member choice is invalid.")
                    texture_id = member.get("texture_id")
                    source = member.get("source")
                    if source not in ("current", "incoming") or not isinstance(texture_id, str):
                        raise ValueError("Manual LOD family member choice is invalid.")
                    selected.append((texture_id, source))
            selected_ids = [texture_id for texture_id, _source in selected]
            if (
                len(selected_ids) < 2 or len(selected_ids) != len(set(selected_ids))
                or any(
                    (source == "current" and texture_id not in current_rows)
                    or (source == "incoming" and texture_id not in incoming_rows)
                    for texture_id, source in selected
                )
            ):
                raise ValueError("LOD family choices must select at least two valid members.")
            for texture_id in selected_ids:
                target_texture = self.get_texture(texture_id)
                if target_texture is None or target_texture["game_id"] != release_id:
                    raise ValueError("LOD family choices cannot cross game releases.")

            chosen_rows = []
            for order, (texture_id, source) in enumerate(selected):
                association = dict(
                    current_rows[texture_id] if source == "current"
                    else incoming_rows[texture_id]
                )
                metadata = json.loads(association["metadata_json"] or "{}")
                if not isinstance(metadata, dict):
                    raise ValueError("LOD member annotations must be an object.")
                metadata["lod_order"] = order
                association["metadata_json"] = _json(_portable(metadata))
                association["entity_id"] = target_family_id
                chosen_rows.append(association)

            connection.execute(
                "DELETE FROM texture_entity_associations WHERE entity_id=?",
                (target_family_id,),
            )
            for association in chosen_rows:
                association_id = association["id"]
                if connection.execute(
                    "SELECT 1 FROM texture_entity_associations WHERE id=?",
                    (association_id,),
                ).fetchone():
                    association_id = uuid.uuid5(
                        TEXTURE_ID_NAMESPACE,
                        f"lod-merge:{source_family_id}:{target_family_id}:"
                        f"{association['texture_id']}:{association['role_id']}:"
                        f"{association['usage_context']}",
                    ).hex
                connection.execute(
                    """INSERT INTO texture_entity_associations(
                           id,texture_id,entity_id,role_id,usage_context,
                           confirmation_status,metadata_json,contributor_id
                       ) VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        association_id, association["texture_id"], target_family_id,
                        association["role_id"], association["usage_context"],
                        association["confirmation_status"],
                        association["metadata_json"], association["contributor_id"],
                    ),
                )
            handled_lod_families.add(source_family_id)

        for row in other.connection.execute("SELECT * FROM entity_aliases"):
            entity_id = entity_map.get(row["entity_id"])
            if entity_id is None:
                continue
            alias = _portable(row["alias"])
            normalized = alias.casefold()
            existing = connection.execute(
                "SELECT alias FROM entity_aliases WHERE entity_id=? AND normalized_alias=?",
                (entity_id, normalized),
            ).fetchone()
            if existing and existing["alias"] != alias:
                raise ValueError("Encyclopedia alias conflict.")
            if not existing:
                connection.execute("INSERT INTO entity_aliases VALUES(?,?,?)",
                                   (entity_id, alias, normalized))

        for row in other.connection.execute(
            """SELECT eg.entity_id,g.* FROM entity_games eg
               JOIN games g ON g.id=eg.game_id ORDER BY eg.entity_id,g.id"""
        ):
            if row["entity_id"] not in entity_map:
                continue
            game = connection.execute("SELECT * FROM games WHERE id=?", (row["id"],)).fetchone()
            if game:
                if any(game[key] != row[key] for key in
                       ("disc_serial", "executable_crc", "region", "revision")):
                    raise ValueError("Encyclopedia game identity conflict.")
            else:
                connection.execute(
                    "INSERT INTO games VALUES(?,?,?,?,?,?)",
                    (row["id"], _portable(row["title"]), row["disc_serial"],
                     row["executable_crc"], row["region"], row["revision"]),
                )
            for title in other.connection.execute(
                "SELECT title FROM games WHERE id=? UNION SELECT title FROM game_titles "
                "WHERE game_id=?", (row["id"], row["id"]),
            ):
                clean_title = _portable(title["title"])
                existing = connection.execute(
                    "SELECT title FROM game_titles WHERE game_id=? AND normalized_title=?",
                    (row["id"], clean_title.casefold()),
                ).fetchone()
                if existing and existing["title"] != clean_title:
                    raise ValueError("Encyclopedia game title conflict.")
                if not existing:
                    connection.execute("INSERT INTO game_titles VALUES(?,?,?)",
                                       (row["id"], clean_title, clean_title.casefold()))
            connection.execute("INSERT OR IGNORE INTO entity_games VALUES(?,?)",
                               (entity_map[row["entity_id"]], row["id"]))

        for row in other.connection.execute("SELECT * FROM entity_categories"):
            if row["entity_id"] not in entity_map:
                continue
            connection.execute("INSERT OR IGNORE INTO entity_categories VALUES(?,?)",
                               (entity_map[row["entity_id"]], category_map[row["category_id"]]))

        for row in other.connection.execute("SELECT * FROM entity_relationships"):
            if (row["source_entity_id"] not in entity_map
                    or row["target_entity_id"] not in entity_map):
                continue
            source, target = entity_map[row["source_entity_id"]], entity_map[row["target_entity_id"]]
            if source == target:
                raise ValueError("Encyclopedia relationship would become self-referential.")
            values = (source, target, row["relation_type"], portable_json(row["metadata_json"]))
            existing = connection.execute(
                "SELECT metadata_json FROM entity_relationships WHERE source_entity_id=? "
                "AND target_entity_id=? AND relation_type=?", values[:3],
            ).fetchone()
            if existing:
                if existing["metadata_json"] != values[3]:
                    raise ValueError("Encyclopedia relationship metadata conflict.")
                continue
            relation_type = connection.execute(
                "SELECT hierarchical FROM entity_relation_types WHERE name=?", (values[2],)
            ).fetchone()
            if relation_type is None:
                raise ValueError("Encyclopedia relationship type is missing.")
            if relation_type["hierarchical"] and connection.execute(
                """WITH RECURSIVE ancestors(id) AS (
                       SELECT target_entity_id FROM entity_relationships r
                       JOIN entity_relation_types t ON t.name=r.relation_type
                       WHERE r.source_entity_id=? AND t.hierarchical=1
                       UNION
                       SELECT r.target_entity_id FROM entity_relationships r
                       JOIN entity_relation_types t ON t.name=r.relation_type
                       JOIN ancestors a ON r.source_entity_id=a.id WHERE t.hierarchical=1
                   ) SELECT 1 FROM ancestors WHERE id=? LIMIT 1""", (target, source),
            ).fetchone():
                raise ValueError("Encyclopedia relationship would create a hierarchy cycle.")
            connection.execute("INSERT INTO entity_relationships VALUES(?,?,?,?)", values)

        for row in other.connection.execute("SELECT * FROM texture_categories"):
            values = (texture(row["texture_id"]), category_map[row["category_id"]],
                      row["confirmation_status"], contributor(row["contributor_id"]))
            existing = connection.execute(
                "SELECT * FROM texture_categories WHERE texture_id=? AND category_id=?",
                values[:2],
            ).fetchone()
            if existing:
                if tuple(existing) != values:
                    raise ValueError("Texture category metadata conflict.")
            else:
                connection.execute("INSERT INTO texture_categories VALUES(?,?,?,?)", values)

        for row in other.connection.execute("SELECT * FROM texture_entity_associations"):
            if row["entity_id"] in handled_lod_families:
                continue
            if row["entity_id"] not in entity_map:
                continue
            target_texture = self.get_texture(texture(row["texture_id"]))
            target_entity = self.get_entity(entity_map[row["entity_id"]])
            if target_entity and target_entity["entity_type"].casefold() == "lod family":
                release_id = target_entity["metadata"].get("lod_release_game_id")
                if (
                    target_texture is None
                    or not isinstance(release_id, str)
                    or target_texture["game_id"] != release_id
                ):
                    raise ValueError(
                        "LOD family associations cannot cross game releases."
                    )
            values = (row["id"], texture(row["texture_id"]), entity_map[row["entity_id"]],
                      vocabulary_maps["texture_roles"][row["role_id"]],
                      _portable(row["usage_context"]), row["confirmation_status"],
                      portable_json(row["metadata_json"]), contributor(row["contributor_id"]))
            matches = connection.execute(
                "SELECT * FROM texture_entity_associations WHERE id=? OR "
                "(texture_id=? AND entity_id=? AND role_id=? AND usage_context=?)",
                values[:5],
            ).fetchall()
            if matches:
                if len(matches) != 1 or tuple(matches[0])[1:] != values[1:] or (
                    matches[0]["id"] != values[0] and connection.execute(
                        "SELECT 1 FROM texture_entity_associations WHERE id=?", (values[0],)
                    ).fetchone()
                ):
                    raise ValueError("Texture entity association conflict.")
            else:
                connection.execute("INSERT INTO texture_entity_associations VALUES(?,?,?,?,?,?,?,?)",
                                   values)

        for row in other.connection.execute("SELECT * FROM atlas_regions ORDER BY id"):
            target_texture_id = texture(row["texture_id"])
            local_version_id = self._local_atlas_reference_version(
                target_texture_id, row["layout_sha256"],
                row["reference_width"], row["reference_height"],
            )
            values = (
                target_texture_id, row["image_role"], row["layout_sha256"],
                row["reference_width"], row["reference_height"], row["x_norm"],
                row["y_norm"], row["width_norm"], row["height_norm"],
                row["pixel_x"], row["pixel_y"], row["pixel_width"], row["pixel_height"],
                _portable(row["name"]), _portable(row["description"]),
                _portable(row["usage_context"]), row["confirmation_status"],
                row["layout_status"], row["compatible_layout_hashes_json"],
                row["tags_json"], row["visible"], contributor(row["contributor_id"]),
                row["revision"], row["created_at"], row["updated_at"],
                portable_json(row["metadata_json"]),
            )
            existing = connection.execute(
                """SELECT texture_id,image_role,layout_sha256,reference_width,reference_height,
                          x_norm,y_norm,width_norm,height_norm,pixel_x,pixel_y,pixel_width,
                          pixel_height,name,description,usage_context,confirmation_status,
                          layout_status,compatible_layout_hashes_json,tags_json,visible,
                          contributor_id,revision,created_at,updated_at,metadata_json,
                          file_version_id
                   FROM atlas_regions WHERE id=?""",
                (row["id"],),
            ).fetchone()
            if existing:
                if tuple(existing)[:-1] != values:
                    raise ValueError(f"Atlas region metadata conflict: {row['id']}.")
                if row["layout_sha256"] and existing["file_version_id"] != local_version_id:
                    connection.execute(
                        "UPDATE atlas_regions SET file_version_id=? WHERE id=?",
                        (local_version_id, row["id"]),
                    )
            else:
                connection.execute(
                    f"""INSERT INTO atlas_regions(
                           id,texture_id,image_role,layout_sha256,reference_width,
                           reference_height,x_norm,y_norm,width_norm,height_norm,pixel_x,pixel_y,
                           pixel_width,pixel_height,name,description,usage_context,
                           confirmation_status,layout_status,compatible_layout_hashes_json,
                           tags_json,visible,contributor_id,revision,created_at,updated_at,
                           file_version_id,
                           metadata_json
                       ) VALUES({','.join('?' for _ in range(2 + len(values)))} )""",
                    (row["id"], *values[:-1], local_version_id, values[-1]),
                )
        for row in other.connection.execute("SELECT * FROM atlas_region_categories"):
            values = (
                row["region_id"], category_map[row["category_id"]],
                row["confirmation_status"], contributor(row["contributor_id"]),
            )
            existing = connection.execute(
                """SELECT region_id,category_id,confirmation_status,contributor_id
                   FROM atlas_region_categories WHERE region_id=? AND category_id=?""",
                values[:2],
            ).fetchone()
            if existing and tuple(existing) != values:
                raise ValueError("Atlas region category conflict.")
            if not existing:
                connection.execute(
                    "INSERT INTO atlas_region_categories VALUES(?,?,?,?)", values,
                )
        for row in other.connection.execute("SELECT * FROM atlas_region_entities"):
            entity_id = entity_map.get(row["entity_id"])
            if entity_id is None:
                continue
            values = (
                row["region_id"], entity_id,
                vocabulary_maps["texture_roles"][row["role_id"]],
                _portable(row["usage_context"]), row["confirmation_status"],
                contributor(row["contributor_id"]),
            )
            existing = connection.execute(
                """SELECT region_id,entity_id,role_id,usage_context,
                          confirmation_status,contributor_id FROM atlas_region_entities
                   WHERE region_id=? AND entity_id=? AND role_id=? AND usage_context=?""",
                values[:4],
            ).fetchone()
            if existing and tuple(existing) != values:
                raise ValueError("Atlas region entity association conflict.")
            if not existing:
                connection.execute(
                    "INSERT INTO atlas_region_entities VALUES(?,?,?,?,?,?)", values,
                )
        for row in other.connection.execute(
            """SELECT * FROM atlas_region_fingerprints
               ORDER BY region_id,layout_sha256,algorithm,algorithm_version"""
        ):
            key = (
                row["region_id"], row["layout_sha256"],
                row["algorithm"], row["algorithm_version"],
            )
            values = (
                row["digest"], row["width"], row["height"],
                _json(_portable(json.loads(row["characteristics_json"]))),
            )
            existing = connection.execute(
                """SELECT digest,width,height,characteristics_json
                   FROM atlas_region_fingerprints
                   WHERE region_id=? AND layout_sha256=? AND algorithm=?
                     AND algorithm_version=?""",
                key,
            ).fetchone()
            if existing and tuple(existing) != values:
                raise ValueError("Atlas region fingerprint conflict.")
            if not existing:
                self._insert_atlas_region_fingerprint(
                    connection,
                    row["region_id"],
                    row["layout_sha256"],
                    {
                        "algorithm": row["algorithm"],
                        "version": row["algorithm_version"],
                        "digest": row["digest"],
                        "width": row["width"],
                        "height": row["height"],
                        "characteristics": json.loads(row["characteristics_json"]),
                    },
                )
        for row in other.connection.execute("SELECT id FROM atlas_regions"):
            self._refresh_atlas_region_search(connection, row["id"])
        for row in other.connection.execute(
            "SELECT * FROM atlas_region_revisions ORDER BY region_id,revision,id"
        ):
            payload = portable_json(row["payload_json"])
            contributor_id = contributor(row["contributor_id"])
            revision = row["revision"]
            existing = connection.execute(
                """SELECT contributor_id,created_at,payload_json,confirmation_status
                   FROM atlas_region_revisions WHERE region_id=? AND revision=?""",
                (row["region_id"], revision),
            ).fetchone()
            values = (
                contributor_id, row["created_at"], payload, row["confirmation_status"],
            )
            if existing and tuple(existing) != values:
                revision = connection.execute(
                    """SELECT COALESCE(MAX(revision),0)+1 FROM atlas_region_revisions
                       WHERE region_id=?""",
                    (row["region_id"],),
                ).fetchone()[0]
                existing = None
            if existing is None:
                connection.execute(
                    """INSERT INTO atlas_region_revisions(
                           region_id,contributor_id,revision,created_at,payload_json,
                           confirmation_status
                       ) VALUES(?,?,?,?,?,?)""",
                    (row["region_id"], contributor_id, revision, row["created_at"],
                     payload, row["confirmation_status"]),
                )
        for row in connection.execute("SELECT id FROM atlas_regions"):
            latest = connection.execute(
                """SELECT COALESCE(MAX(revision),1) FROM atlas_region_revisions
                   WHERE region_id=?""",
                (row["id"],),
            ).fetchone()[0]
            connection.execute(
                "UPDATE atlas_regions SET revision=? WHERE id=?", (latest, row["id"])
            )

        for row in other.connection.execute("SELECT * FROM entity_revisions ORDER BY revision,id"):
            entity_id = entity_map.get(row["entity_id"])
            if entity_id is None:
                continue
            values = (contributor(row["contributor_id"]), row["created_at"],
                      portable_json(row["payload_json"]), row["confirmation_status"])
            if connection.execute(
                "SELECT 1 FROM entity_revisions WHERE entity_id=? AND contributor_id IS ? "
                "AND created_at=? AND payload_json=? AND confirmation_status=?",
                (entity_id, *values),
            ).fetchone():
                continue
            revision = row["revision"]
            if connection.execute(
                "SELECT 1 FROM entity_revisions WHERE entity_id=? AND revision=?",
                (entity_id, revision),
            ).fetchone():
                revision = connection.execute(
                    "SELECT COALESCE(MAX(revision),0)+1 FROM entity_revisions WHERE entity_id=?",
                    (entity_id,),
                ).fetchone()[0]
            connection.execute(
                "INSERT INTO entity_revisions(entity_id,revision,contributor_id,created_at,"
                "payload_json,confirmation_status) VALUES(?,?,?,?,?,?)",
                (entity_id, revision, *values),
            )
        for entity_id in set(entity_map.values()):
            if connection.execute(
                """SELECT 1 FROM texture_entity_associations a
                   JOIN textures t ON t.id=a.texture_id
                   WHERE a.entity_id=?
                     AND EXISTS(SELECT 1 FROM entity_games eg WHERE eg.entity_id=a.entity_id)
                     AND NOT EXISTS(SELECT 1 FROM entity_games eg WHERE eg.entity_id=a.entity_id
                                    AND eg.game_id=t.game_id) LIMIT 1""", (entity_id,)
            ).fetchone():
                raise ValueError("Encyclopedia texture and entity game contexts conflict.")
            self._refresh_entity_search(connection, entity_id)

    def merge_from(
        self,
        other: "SQLiteCatalog",
        choices: dict[str, dict[str, Any]] | None = None,
        *,
        include_folders: bool = True,
        contributor_id: str | None = None,
        entity_choices: dict[str, dict[str, Any]] | None = None,
        contributor_mappings: dict[str, str] | None = None,
        lod_family_choices: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, int]:
        """Apply explicit per-record merge decisions atomically.

        ``choices`` optionally maps incoming texture IDs to ``{"action": "add"}``,
        ``{"action": "skip"}``, or ``{"action": "update", "target_id": ...,
        "fields": {field: "current"|"incoming"}}``. Missing decisions are applied
        automatically only when safe: genuinely new IDs are added and exact,
        unchanged duplicates are skipped. Conflicts and ambiguities count as
        unresolved. An update target must be an exact replacement-target candidate
        from this catalog. Distinct PCSX2 identifiers remain separate even when
        their content hashes match.

        ``entity_choices`` maps incoming entity IDs to ``{"action": "add"}``
        or ``{"action": "keep", "target_id": ...}``. Keep explicitly retains
        the target's entity fields while mapping incoming links to it. Missing
        choices only add new or map identical entities; unresolved encyclopedia
        conflicts raise ValueError and roll back the entire merge.

        ``contributor_mappings`` optionally maps incoming contributor IDs to
        explicitly reviewed target IDs. Targets must be unique across incoming
        contributors and must not overwrite a differently named local contributor.

        ``lod_family_choices`` resolves complete, already-mapped families using
        existing membership, incoming membership, or an ordered manual selection.
        Reviewed source and target signatures are checked inside the transaction.
        """
        if not isinstance(other, SQLiteCatalog):
            raise TypeError("other must be an SQLiteCatalog.")
        self._validate_merge_source(other)
        if other is self:
            raise ValueError("Cannot merge a catalog into itself.")
        try:
            same_path = os.path.samefile(self.filename, other.filename)
        except (FileNotFoundError, OSError):
            same_path = os.path.normcase(os.path.realpath(self.filename)) == os.path.normcase(
                os.path.realpath(other.filename)
            )
        if same_path:
            raise ValueError("Cannot merge a catalog into itself.")
        if choices is None:
            choices = {}
        if not isinstance(choices, dict):
            raise TypeError("choices must map incoming texture IDs to decisions.")
        if entity_choices is None:
            entity_choices = {}
        if not isinstance(entity_choices, dict):
            raise TypeError("entity_choices must map incoming entity IDs to decisions.")
        if contributor_mappings is None:
            contributor_mappings = {}
        if not isinstance(contributor_mappings, dict):
            raise TypeError("contributor_mappings must map incoming IDs to target IDs.")
        if lod_family_choices is None:
            lod_family_choices = {}
        if not isinstance(lod_family_choices, dict):
            raise TypeError("lod_family_choices must map incoming family IDs to decisions.")
        for entity_id in entity_choices:
            if other.connection.execute(
                "SELECT 1 FROM entities WHERE id=?", (entity_id,)
            ).fetchone() is None:
                raise ValueError(f"Unknown incoming entity id in merge choices: {entity_id}")
        for texture_id in choices:
            if other.connection.execute(
                "SELECT 1 FROM textures WHERE id=?", (texture_id,)
            ).fetchone() is None:
                raise ValueError(f"Unknown incoming texture id in merge choices: {texture_id}")
        for family_id in lod_family_choices:
            if other.connection.execute(
                """SELECT 1 FROM entities e JOIN entity_types t ON t.id=e.entity_type_id
                   WHERE e.id=? AND t.name='LOD family' COLLATE NOCASE""",
                (family_id,),
            ).fetchone() is None:
                raise ValueError(f"Unknown incoming LOD family in merge choices: {family_id}")
        counts = {"added": 0, "updated": 0, "skipped": 0, "unresolved": 0}
        merge_actor_contributor_id = contributor_id
        with self.transaction() as connection:
            connection.execute(
                "CREATE TEMP TABLE merge_id_map(source_id TEXT PRIMARY KEY, target_id TEXT)"
            )
            try:
                incoming_contributors = list(other.connection.execute(
                    "SELECT id, display_name FROM contributors ORDER BY id"
                ))
                contributor_map: dict[str, str] = {}
                contributor_plans = self.plan_contributor_mappings(
                    other, contributor_mappings,
                )
                if any(plan["mapping_conflicts"] for plan in contributor_plans):
                    raise ValueError("Contributor identity collision during merge.")
                for contributor, plan in zip(incoming_contributors, contributor_plans):
                    source_contributor_id = contributor["id"]
                    display_name = plan["incoming_display_name"]
                    mapped_contributor_id = plan["mapped_id"]
                    connection.execute(
                        "INSERT OR IGNORE INTO contributors(id, display_name) VALUES (?, ?)",
                        (mapped_contributor_id, display_name),
                    )
                    contributor_map[source_contributor_id] = mapped_contributor_id

                if include_folders:
                    connection.executemany(
                        "INSERT OR IGNORE INTO folders(name) VALUES (?)",
                        ((_portable(folder),) for folder in other.folders()),
                    )

                for incoming in other._export_rows():
                    incoming = self._portable_merge_texture(incoming)
                    incoming["visual_asset_metadata"] = _portable(
                        other.visual_asset_metadata(incoming["id"])
                    )
                    choice = choices.get(incoming["id"])
                    if choice is not None and not isinstance(choice, dict):
                        raise ValueError(f"Invalid merge choice for {incoming['id']}.")
                    candidates = None
                    if choice is None:
                        candidates = list(self._matching_records(incoming))
                        if not candidates:
                            if connection.execute(
                                "SELECT 1 FROM textures WHERE id=?", (incoming["id"],)
                            ).fetchone():
                                counts["unresolved"] += 1
                                connection.execute(
                                    "INSERT INTO merge_id_map(source_id, target_id) VALUES (?, NULL)",
                                    (incoming["id"],),
                                )
                                continue
                            choice = {"action": "add"}
                        elif len(candidates) == 1:
                            candidate = candidates[0]
                            unchanged = (
                                self._same_game_identity(candidate, incoming)
                                and self._same_release(candidate, incoming)
                            )
                            comparison_fields = (
                                "description", "game", "game_serial", "source_kind", "tags",
                                "metadata", "visual_asset_metadata", "folder", *HASH_FIELDS,
                                "width", "height",
                                "image_format", "alpha", "transparency", "palette",
                                "mipmap_count", "file_size", "alpha_behavior", "alpha_notes",
                            )
                            for field in comparison_fields:
                                current_value = (
                                    self.visual_asset_metadata(candidate["id"])
                                    if field == "visual_asset_metadata" else candidate[field]
                                )
                                current_value = _portable(current_value)
                                incoming_value = incoming[field]
                                differs = (
                                    sorted(tag.casefold() for tag in current_value)
                                    != sorted(tag.casefold() for tag in incoming_value)
                                ) if field == "tags" else current_value != incoming_value
                                if differs:
                                    unchanged = False
                                    break
                            if unchanged:
                                choice = {
                                    "action": "skip",
                                    "target_id": candidate["id"],
                                }
                            else:
                                counts["unresolved"] += 1
                                connection.execute(
                                    "INSERT INTO merge_id_map(source_id, target_id) VALUES (?, NULL)",
                                    (incoming["id"],),
                                )
                                continue
                        else:
                            counts["unresolved"] += 1
                            connection.execute(
                                "INSERT INTO merge_id_map(source_id, target_id) VALUES (?, NULL)",
                                (incoming["id"],),
                            )
                            continue
                    action = choice.get("action")
                    if action == "skip":
                        target_id = choice.get("target_id")
                        if target_id is not None:
                            candidates = candidates or list(self._matching_records(incoming))
                            if target_id not in {candidate["id"] for candidate in candidates}:
                                raise ValueError(
                                    f"Skip target for {incoming['id']} is not an exact candidate."
                                )
                        connection.execute(
                            "INSERT INTO merge_id_map(source_id, target_id) VALUES (?, ?)",
                            (incoming["id"], target_id),
                        )
                        counts["skipped"] += 1
                        continue
                    if action == "add":
                        if next(self._matching_records(incoming), None) is not None:
                            raise ValueError(
                                f"{incoming['id']} matches an existing replacement target; "
                                "choose an explicit update or skip."
                            )
                        if connection.execute(
                            "SELECT 1 FROM textures WHERE id=?", (incoming["id"],)
                        ).fetchone():
                            raise ValueError(
                                f"Incoming texture id already exists: {incoming['id']}"
                            )
                        record = _clean_record(incoming)
                        self._insert_record(connection, record)
                        connection.execute(
                            "INSERT INTO merge_id_map(source_id, target_id) VALUES (?, ?)",
                            (incoming["id"], incoming["id"]),
                        )
                        counts["added"] += 1
                        continue
                    if action != "update":
                        raise ValueError(f"Unsupported merge action for {incoming['id']}.")

                    target_id = choice.get("target_id")
                    candidates = candidates or self._matching_records(incoming)
                    if not isinstance(candidates, dict):
                        candidates = {candidate["id"]: candidate for candidate in candidates}
                    if not isinstance(target_id, str) or target_id not in candidates:
                        raise ValueError(
                            f"Merge target for {incoming['id']} is not an exact candidate."
                        )
                    current = candidates[target_id]
                    fields = choice.get("fields", {})
                    if not isinstance(fields, dict):
                        raise ValueError(f"Field choices for {incoming['id']} must be an object.")
                    if self._update_merged_record(
                        connection, current, incoming, fields, merge_actor_contributor_id
                    ):
                        counts["updated"] += 1
                    else:
                        counts["skipped"] += 1
                    connection.execute(
                        "INSERT INTO merge_id_map(source_id, target_id) VALUES (?, ?)",
                        (incoming["id"], target_id),
                    )

                for incoming in other._export_rows():
                    source = connection.execute(
                        "SELECT target_id FROM merge_id_map WHERE source_id=?",
                        (incoming["id"],),
                    ).fetchone()
                    if source is None or source["target_id"] is None:
                        continue
                    for related in incoming["related"]:
                        target = connection.execute(
                            "SELECT target_id FROM merge_id_map WHERE source_id=?",
                            (related["id"],),
                        ).fetchone()
                        if target is None or target["target_id"] is None:
                            continue
                        if source["target_id"] == target["target_id"]:
                            continue
                        connection.execute(
                            """INSERT OR IGNORE INTO texture_relationships(
                                   source_texture_id, target_texture_id, relation_type
                               ) VALUES (?, ?, ?)""",
                            (source["target_id"], target["target_id"], related["relation"]),
                        )

                for incoming in other.connection.execute(
                    "SELECT id FROM textures ORDER BY id"
                ):
                    mapping = connection.execute(
                        "SELECT target_id FROM merge_id_map WHERE source_id=?",
                        (incoming["id"],),
                    ).fetchone()
                    if mapping is None or mapping["target_id"] is None:
                        continue
                    target_id = mapping["target_id"]
                    for revision in other.connection.execute(
                        """SELECT contributor_id, revision, created_at, payload_json,
                                  moderation_status
                           FROM record_revisions WHERE texture_id=? ORDER BY revision, id""",
                        (incoming["id"],),
                    ):
                        contributor_id = (
                            contributor_map.get(revision["contributor_id"])
                            if revision["contributor_id"] else None
                        )
                        payload = _json(_portable(json.loads(revision["payload_json"])))
                        duplicate = connection.execute(
                            """SELECT 1 FROM record_revisions
                               WHERE texture_id=? AND contributor_id IS ?
                                 AND created_at=? AND payload_json=? AND moderation_status=?
                               LIMIT 1""",
                            (target_id, contributor_id, revision["created_at"], payload,
                             revision["moderation_status"]),
                        ).fetchone()
                        if duplicate is not None:
                            continue
                        requested_revision = revision["revision"]
                        occupied = connection.execute(
                            "SELECT 1 FROM record_revisions WHERE texture_id=? AND revision=?",
                            (target_id, requested_revision),
                        ).fetchone()
                        if occupied is not None:
                            requested_revision = connection.execute(
                                "SELECT COALESCE(MAX(revision), 0) + 1 FROM record_revisions "
                                "WHERE texture_id=?", (target_id,)
                            ).fetchone()[0]
                        connection.execute(
                            """INSERT INTO record_revisions(
                                   texture_id, contributor_id, revision, created_at,
                                   payload_json, moderation_status
                               ) VALUES (?, ?, ?, ?, ?, ?)""",
                            (target_id, contributor_id, requested_revision,
                             revision["created_at"], payload, revision["moderation_status"]),
                        )

                for asset in other.connection.execute(
                    """SELECT va.decoded_pixel_hash, va.metadata_json, vat.texture_id
                       FROM visual_assets va
                       JOIN visual_asset_textures vat ON vat.visual_asset_id=va.id
                       ORDER BY va.id, vat.texture_id"""
                ):
                    mapping = connection.execute(
                        "SELECT target_id FROM merge_id_map WHERE source_id=?",
                        (asset["texture_id"],),
                    ).fetchone()
                    if mapping is None or mapping["target_id"] is None:
                        continue
                    target_asset = connection.execute(
                        "SELECT id, metadata_json FROM visual_assets "
                        "WHERE decoded_pixel_hash=?",
                        (asset["decoded_pixel_hash"],),
                    ).fetchone()
                    if target_asset is None:
                        continue
                    asset_metadata = _json(
                        _portable(json.loads(asset["metadata_json"]))
                    )
                    decision = choices.get(asset["texture_id"])
                    selected_asset_metadata = (
                        isinstance(decision, dict)
                        and decision.get("action") == "update"
                        and decision.get("fields", {}).get("visual_asset_metadata") == "incoming"
                    )
                    imported_new_asset = (
                        (
                            decision is None and mapping["target_id"] == asset["texture_id"]
                        ) or (
                            isinstance(decision, dict) and decision.get("action") == "add"
                        )
                    )
                    if asset_metadata == target_asset["metadata_json"]:
                        continue
                    if selected_asset_metadata:
                        connection.execute(
                            "UPDATE visual_assets SET metadata_json=? WHERE id=?",
                            (asset_metadata, target_asset["id"]),
                        )
                    elif imported_new_asset:
                        if target_asset["metadata_json"] == "{}":
                            connection.execute(
                                "UPDATE visual_assets SET metadata_json=? WHERE id=?",
                                (asset_metadata, target_asset["id"]),
                            )
                        else:
                            counts["unresolved"] += 1
                    connection.execute(
                        """INSERT OR IGNORE INTO visual_asset_textures(
                               visual_asset_id, texture_id
                           ) VALUES (?, ?)""",
                        (target_asset["id"], mapping["target_id"]),
                    )
                self._merge_encyclopedia(
                    connection, other, entity_choices, contributor_map,
                    lod_family_choices,
                )
            finally:
                connection.execute("DROP TABLE merge_id_map")
        return counts

    def export_legacy(self, filename: str | Path) -> int:
        destination = Path(filename)
        self._require_separate_export_destination(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        suffix = destination.suffix.lower()
        if suffix not in (".json", ".csv", ".txt"):
            raise ValueError("Legacy export requires a .json, .csv, or .txt filename.")
        temporary: Path | None = None
        count = 0
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", newline="", encoding="utf-8", dir=destination.parent,
                prefix=".catalog-export-", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                if suffix == ".json":
                    stream.write('{"schema_version": 1, "folders": ')
                    json.dump(self.folders(), stream, ensure_ascii=False)
                    stream.write(', "textures": [')
                    for record in self._export_rows():
                        if count:
                            stream.write(",")
                        record["sha256"] = record["file_sha256"]
                        json.dump(record, stream, ensure_ascii=False, separators=(",", ":"))
                        count += 1
                    stream.write("]}\n")
                else:
                    dialect = csv.excel_tab if suffix == ".txt" else csv.excel
                    fields = (
                        "record_type", "id", "game", "game_serial", "source_kind", "path",
                        "file_name", "description", "tags", "folder", "width", "height",
                        "alpha", "alpha_behavior", "alpha_notes", "file_size", "sha256",
                        "pcsx2_identifier", "executable_crc", "region", "revision",
                        "pcsx2_identifier_explicit",
                        "decoded_pixel_hash", "rgb_hash", "alpha_hash", "perceptual_hash",
                        "image_format", "transparency", "palette", "mipmap_count", "metadata",
                        "related",
                    )
                    writer = csv.DictWriter(stream, fieldnames=fields, dialect=dialect)
                    writer.writeheader()
                    for folder in self.folders():
                        writer.writerow({"record_type": "folder", "folder": folder})
                    for record in self._export_rows():
                        writer.writerow({
                            "record_type": "texture",
                            "id": record["id"],
                            "game": record["game"],
                            "game_serial": record["game_serial"],
                            "source_kind": record["source_kind"],
                            "path": record["path"],
                            "file_name": record["file_name"],
                            "description": record["description"],
                            "tags": _json(record["tags"]),
                            "folder": record["folder"],
                            "width": record["width"],
                            "height": record["height"],
                            "alpha": record["alpha"],
                            "alpha_behavior": record["alpha_behavior"],
                            "alpha_notes": record["alpha_notes"],
                            "file_size": record["file_size"],
                            "sha256": record["file_sha256"],
                            "pcsx2_identifier": record["pcsx2_identifier"],
                            "pcsx2_identifier_explicit": record["pcsx2_identifier_explicit"],
                            "executable_crc": record["executable_crc"],
                            "region": record["region"],
                            "revision": record["revision"],
                            "decoded_pixel_hash": record["decoded_pixel_hash"],
                            "rgb_hash": record["rgb_hash"],
                            "alpha_hash": record["alpha_hash"],
                            "perceptual_hash": record["perceptual_hash"],
                            "image_format": record["image_format"],
                            "transparency": _json(record["transparency"]),
                            "palette": _json(record["palette"]),
                            "mipmap_count": record["mipmap_count"],
                            "metadata": _json(record["metadata"]),
                            "related": _json(record["related"]),
                        })
                        count += 1
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return count

    def _populate_scoped_export(
        self,
        filename: Path,
        *,
        game_identities: tuple[tuple[str, str], ...],
        game_ids: tuple[str, ...],
        texture_ids: tuple[str, ...],
        folders: tuple[str, ...],
        entity_ids: tuple[str, ...],
        include_nested_entities: bool,
        include_related_entities: bool,
        progress_callback: Any,
        cancel_event: Any,
    ) -> None:
        """Create a snapshot containing only selected textures and their metadata."""
        staged = SQLiteCatalog(filename, enable_fts=self._enable_fts)
        savepoint = f"scoped_export_{uuid.uuid4().hex}"
        savepoint_created = False
        temp_tables = (
            "scoped_export_ids", "scoped_export_entities",
            "scoped_export_games", "scoped_export_release_ids",
            "scoped_export_folders",
        )
        try:
            staged.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            staged.connection.execute("PRAGMA journal_mode=DELETE")
            staged.connection.execute("BEGIN")
            staged.connection.execute("PRAGMA defer_foreign_keys=ON")
            self.connection.execute(f"SAVEPOINT {savepoint}")
            savepoint_created = True
            self.connection.execute("PRAGMA defer_foreign_keys=ON")
            for table, definition in (
                ("scoped_export_ids", "id TEXT PRIMARY KEY"),
                ("scoped_export_entities", "id TEXT PRIMARY KEY"),
                ("scoped_export_games", "kind TEXT NOT NULL, value TEXT NOT NULL"),
                ("scoped_export_release_ids", "id TEXT PRIMARY KEY"),
                ("scoped_export_folders", "name TEXT NOT NULL"),
            ):
                self.connection.execute(
                    f"CREATE TEMP TABLE {table}({definition})"
                )
            self.connection.executemany(
                "INSERT OR IGNORE INTO scoped_export_ids(id) VALUES (?)",
                ((item,) for item in texture_ids),
            )
            self.connection.executemany(
                "INSERT OR IGNORE INTO scoped_export_entities(id) VALUES (?)",
                ((item,) for item in entity_ids),
            )
            for kind, value in game_identities:
                if kind not in ("serial", "name"):
                    raise ValueError("Invalid game identity.")
                self.connection.execute(
                    "INSERT INTO scoped_export_games(kind,value) VALUES (?,?)",
                    (kind, value),
                )
            self.connection.executemany(
                "INSERT OR IGNORE INTO scoped_export_release_ids(id) VALUES (?)",
                ((item,) for item in game_ids),
            )
            self.connection.executemany(
                "INSERT INTO scoped_export_folders(name) VALUES (?)",
                ((item,) for item in folders),
            )
            unknown = self.connection.execute(
                """SELECT id FROM scoped_export_entities s
                   WHERE NOT EXISTS(SELECT 1 FROM main.entities e WHERE e.id=s.id)
                   LIMIT 1"""
            ).fetchone()
            if unknown:
                raise ValueError(f"Unknown entity selected for export: {unknown['id']}.")

            if include_nested_entities:
                self.connection.execute(
                    """WITH RECURSIVE nested(id) AS (
                           SELECT id FROM scoped_export_entities
                           UNION
                           SELECT r.source_entity_id
                           FROM main.entity_relationships r JOIN nested n
                             ON r.target_entity_id=n.id
                           JOIN main.entity_relation_types rt
                             ON rt.name=r.relation_type
                           WHERE rt.hierarchical=1
                       )
                       INSERT OR IGNORE INTO scoped_export_entities
                       SELECT id FROM nested"""
                )
            if include_related_entities:
                self.connection.execute(
                    """WITH RECURSIVE related(id) AS (
                           SELECT id FROM scoped_export_entities
                           UNION
                           SELECT CASE WHEN r.source_entity_id=related.id
                                       THEN r.target_entity_id
                                       ELSE r.source_entity_id END
                           FROM main.entity_relationships r JOIN related
                             ON r.source_entity_id=related.id
                             OR r.target_entity_id=related.id
                       )
                       INSERT OR IGNORE INTO scoped_export_entities
                       SELECT id FROM related"""
                )

            if game_identities:
                self.connection.execute(
                    """INSERT OR IGNORE INTO scoped_export_ids
                       SELECT t.id FROM main.textures t
                       JOIN main.games g ON g.id=t.game_id
                       WHERE EXISTS(
                           SELECT 1 FROM scoped_export_games sg
                           WHERE (sg.kind='serial' AND g.disc_serial=sg.value)
                              OR (sg.kind='name' AND g.disc_serial='' AND g.title=sg.value)
                       )"""
                )
            if game_ids:
                unknown_release = self.connection.execute(
                    """SELECT id FROM scoped_export_release_ids s
                       WHERE NOT EXISTS(SELECT 1 FROM main.games g WHERE g.id=s.id)
                       LIMIT 1"""
                ).fetchone()
                if unknown_release:
                    raise ValueError(
                        f"Unknown game release selected for export: "
                        f"{unknown_release['id']}."
                    )
                if not folders:
                    self.connection.execute(
                        """INSERT OR IGNORE INTO scoped_export_ids
                           SELECT id FROM main.textures
                           WHERE game_id IN (SELECT id FROM scoped_export_release_ids)"""
                    )
            if folders and not game_ids:
                self.connection.execute(
                    """INSERT OR IGNORE INTO scoped_export_ids
                       SELECT t.id FROM main.textures t
                       WHERE EXISTS(
                           SELECT 1 FROM scoped_export_folders sf
                           WHERE t.folder=sf.name
                              OR substr(t.folder,1,length(sf.name)+1)=sf.name||'/'
                       )"""
                )
            elif game_ids and folders:
                self.connection.execute(
                    """INSERT OR IGNORE INTO scoped_export_ids
                       SELECT t.id FROM main.textures t
                       WHERE t.game_id IN (SELECT id FROM scoped_export_release_ids)
                         AND EXISTS(
                           SELECT 1 FROM scoped_export_folders sf
                           WHERE t.folder=sf.name
                              OR substr(t.folder,1,length(sf.name)+1)=sf.name||'/'
                         )"""
                )
            if entity_ids:
                self.connection.execute(
                    """INSERT OR IGNORE INTO scoped_export_ids
                       SELECT texture_id FROM main.texture_entity_associations
                       WHERE entity_id IN (SELECT id FROM scoped_export_entities)
                       UNION
                       SELECT ar.texture_id FROM main.atlas_regions ar
                       JOIN main.atlas_region_entities are ON are.region_id=ar.id
                       WHERE are.entity_id IN (SELECT id FROM scoped_export_entities)"""
                )
            self.connection.execute(
                """INSERT OR IGNORE INTO scoped_export_entities
                   SELECT entity_id FROM main.texture_entity_associations
                   WHERE texture_id IN (SELECT id FROM scoped_export_ids)
                   UNION
                   SELECT are.entity_id FROM main.atlas_region_entities are
                   JOIN main.atlas_regions ar ON ar.id=are.region_id
                   WHERE ar.texture_id IN (SELECT id FROM scoped_export_ids)"""
            )
            self.connection.execute(
                """WITH RECURSIVE ancestors(id) AS (
                       SELECT id FROM scoped_export_entities
                       UNION
                       SELECT r.target_entity_id
                       FROM main.entity_relationships r JOIN ancestors a
                         ON r.source_entity_id=a.id
                       JOIN main.entity_relation_types rt
                         ON rt.name=r.relation_type
                       WHERE rt.hierarchical=1
                   )
                   INSERT OR IGNORE INTO scoped_export_entities
                   SELECT id FROM ancestors"""
            )

            copy_step = 0

            def copy_rows(
                table: str, where: str = "1", *, replace_existing: bool = False
            ) -> None:
                nonlocal copy_step
                columns = [
                    row["name"] for row in self.connection.execute(
                        f"PRAGMA main.table_info('{table}')"
                    )
                ]
                if not columns:
                    return
                quoted = ",".join(f'"{column}"' for column in columns)
                conflict = "OR REPLACE" if replace_existing else "OR IGNORE"
                cursor = self.connection.execute(
                    f"""SELECT {quoted} FROM main."{table}" WHERE {where}"""
                )
                copy_step += 1
                insert = (
                    f"""INSERT {conflict} INTO "{table}" ({quoted})
                        VALUES ({','.join('?' for _ in columns)})"""
                )
                while True:
                    self._check_export_cancelled(cancel_event)
                    batch = cursor.fetchmany(512)
                    if not batch:
                        break
                    staged.connection.executemany(insert, (tuple(row) for row in batch))
                    self._report_export_progress(
                        progress_callback, "snapshot", copy_step
                    )

            self._check_export_cancelled(cancel_event)
            self._report_export_progress(progress_callback, "snapshot", 0, 1)
            self.connection.execute("PRAGMA defer_foreign_keys=ON")

            copy_rows("catalog_metadata", replace_existing=True)
            for table in (
                "entity_types", "texture_roles",
                "entity_relation_types", "categories", "contributors",
            ):
                copy_rows(table)
            copy_rows(
                "games",
                """id IN (SELECT game_id FROM main.textures
                          WHERE id IN (SELECT id FROM scoped_export_ids))
                   OR id IN (SELECT eg.game_id FROM main.entity_games eg
                             WHERE eg.entity_id IN (SELECT id FROM scoped_export_entities))""",
            )
            copy_rows(
                "entities", "id IN (SELECT id FROM scoped_export_entities)"
            )
            copy_rows(
                "textures", "id IN (SELECT id FROM scoped_export_ids)"
            )
            copy_rows("folders", """EXISTS(
                SELECT 1 FROM main.textures t
                WHERE t.id IN (SELECT id FROM scoped_export_ids)
                  AND (t.folder=main.folders.name
                       OR substr(t.folder,1,length(main.folders.name)+1)=main.folders.name||'/')
            )""")
            copy_rows(
                "game_titles",
                """game_id IN (
                       SELECT game_id FROM main.textures
                       WHERE id IN (SELECT id FROM scoped_export_ids)
                   ) OR game_id IN (
                       SELECT game_id FROM main.entity_games
                       WHERE entity_id IN (SELECT id FROM scoped_export_entities)
                   )""",
            )
            copy_rows(
                "texture_file_versions",
                "texture_id IN (SELECT id FROM scoped_export_ids)",
            )
            copy_rows(
                "image_fingerprints",
                "texture_id IN (SELECT id FROM scoped_export_ids)",
            )
            copy_rows(
                "image_fingerprint_bands",
                """fingerprint_id IN (
                       SELECT id FROM main.image_fingerprints
                       WHERE texture_id IN (SELECT id FROM scoped_export_ids)
                   )""",
            )
            copy_rows(
                "atlas_regions",
                "texture_id IN (SELECT id FROM scoped_export_ids)",
            )
            copy_rows(
                "atlas_region_fingerprints",
                """region_id IN (SELECT id FROM main.atlas_regions
                                 WHERE texture_id IN (SELECT id FROM scoped_export_ids))""",
            )
            copy_rows(
                "atlas_region_fingerprint_bands",
                """fingerprint_id IN (
                       SELECT id FROM main.atlas_region_fingerprints
                       WHERE region_id IN (
                           SELECT id FROM main.atlas_regions
                           WHERE texture_id IN (SELECT id FROM scoped_export_ids)
                       )
                   )""",
            )
            copy_rows(
                "visual_assets",
                """id IN (
                       SELECT visual_asset_id FROM main.visual_asset_textures
                       WHERE texture_id IN (SELECT id FROM scoped_export_ids)
                   )""",
            )

            for table, where in (
                ("entity_aliases", "entity_id IN (SELECT id FROM scoped_export_entities)"),
                ("entity_categories", "entity_id IN (SELECT id FROM scoped_export_entities)"),
                ("entity_games", "entity_id IN (SELECT id FROM scoped_export_entities)"),
                ("entity_identity_mappings",
                 """source_entity_id IN (SELECT id FROM scoped_export_entities)
                    AND target_entity_id IN (SELECT id FROM scoped_export_entities)"""),
                ("entity_relationships",
                 """source_entity_id IN (SELECT id FROM scoped_export_entities)
                    AND target_entity_id IN (SELECT id FROM scoped_export_entities)"""),
                ("entity_revisions", "entity_id IN (SELECT id FROM scoped_export_entities)"),
                ("entity_search_terms", "entity_id IN (SELECT id FROM scoped_export_entities)"),
                ("record_revisions", "texture_id IN (SELECT id FROM scoped_export_ids)"),
                ("search_terms", "texture_id IN (SELECT id FROM scoped_export_ids)"),
                ("texture_hashes", "texture_id IN (SELECT id FROM scoped_export_ids)"),
                ("texture_categories", "texture_id IN (SELECT id FROM scoped_export_ids)"),
                ("texture_entity_associations",
                 "texture_id IN (SELECT id FROM scoped_export_ids)"),
                ("texture_relationships",
                 """source_texture_id IN (SELECT id FROM scoped_export_ids)
                    AND target_texture_id IN (SELECT id FROM scoped_export_ids)"""),
                ("visual_asset_textures", "texture_id IN (SELECT id FROM scoped_export_ids)"),
                ("atlas_region_entities",
                 """region_id IN (SELECT id FROM main.atlas_regions
                                  WHERE texture_id IN (SELECT id FROM scoped_export_ids))"""),
                ("atlas_region_categories",
                 """region_id IN (SELECT id FROM main.atlas_regions
                                  WHERE texture_id IN (SELECT id FROM scoped_export_ids))"""),
                ("atlas_region_search_terms",
                 """region_id IN (SELECT id FROM main.atlas_regions
                                  WHERE texture_id IN (SELECT id FROM scoped_export_ids))"""),
                ("atlas_region_revisions",
                 """region_id IN (SELECT id FROM main.atlas_regions
                                  WHERE texture_id IN (SELECT id FROM scoped_export_ids))"""),
            ):
                copy_rows(table, where)
            if self.fts5_available:
                copy_rows(
                    "texture_search",
                    "texture_id IN (SELECT id FROM scoped_export_ids)",
                )

            self._check_export_cancelled(cancel_event)
            staged.connection.execute("COMMIT")
            self.connection.execute(f"RELEASE {savepoint}")
            savepoint_created = False
            self._report_export_progress(progress_callback, "snapshot", 1, 1)
        except BaseException:
            if staged.connection.in_transaction:
                staged.connection.execute("ROLLBACK")
            if savepoint_created and self.connection.in_transaction:
                self.connection.execute(f"ROLLBACK TO {savepoint}")
                self.connection.execute(f"RELEASE {savepoint}")
            raise
        finally:
            for table in temp_tables:
                self.connection.execute(f"DROP TABLE IF EXISTS temp.{table}")
            staged.close()

    def export_subset(
        self,
        filename: str | Path,
        *,
        game_identities: Iterable[tuple[str, str]] | None = None,
        game_ids: Iterable[str] | None = None,
        texture_ids: Iterable[str] | None = None,
        folders: Iterable[str] | None = None,
        entity_ids: Iterable[str] | None = None,
        include_nested_entities: bool = False,
        include_related_entities: bool = False,
        progress_callback: Any = None,
        cancel_event: Any = None,
    ) -> int:
        """Export selected metadata and directly associated encyclopedia context."""
        destination = Path(filename).expanduser().resolve()
        self._require_separate_export_destination(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        game_identities = tuple(dict.fromkeys(game_identities or ()))
        game_ids = tuple(dict.fromkeys(str(item) for item in (game_ids or ())))
        texture_ids = tuple(dict.fromkeys(str(item) for item in (texture_ids or ())))
        folders = tuple(dict.fromkeys(str(item).strip("/\\") for item in (folders or ())))
        entity_ids = tuple(dict.fromkeys(str(item) for item in (entity_ids or ())))
        if not (game_identities or game_ids or texture_ids or folders or entity_ids):
            raise ValueError("Choose at least one game, texture, folder, or entity to export.")

        with tempfile.TemporaryDirectory(prefix="ps2tdb-subset-") as directory:
            temporary = Path(directory) / "subset.sqlite"
            self._check_export_cancelled(cancel_event)
            self._populate_scoped_export(
                temporary,
                game_identities=game_identities,
                game_ids=game_ids,
                texture_ids=texture_ids,
                folders=folders,
                entity_ids=entity_ids,
                include_nested_entities=include_nested_entities,
                include_related_entities=include_related_entities,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
            )
            with SQLiteCatalog(temporary) as subset:
                with subset.transaction() as connection:
                    conditions: list[str] = []
                    parameters: list[Any] = []
                    if game_ids:
                        conditions.append(
                            "t.game_id IN (" + ",".join("?" for _ in game_ids) + ")"
                        )
                        parameters.extend(game_ids)
                    connection.execute(
                        "CREATE TEMP TABLE subset_entities(id TEXT PRIMARY KEY)"
                    )
                    if entity_ids:
                        connection.executemany(
                            "INSERT OR IGNORE INTO subset_entities(id) VALUES (?)",
                            ((entity_id,) for entity_id in entity_ids),
                        )
                        unknown = connection.execute(
                            """SELECT id FROM subset_entities s
                               WHERE NOT EXISTS(SELECT 1 FROM entities e WHERE e.id=s.id)
                               LIMIT 1"""
                        ).fetchone()
                        if unknown:
                            raise ValueError(f"Unknown entity selected for export: {unknown['id']}.")
                        if include_nested_entities:
                            connection.execute(
                                """WITH RECURSIVE nested(id) AS (
                                       SELECT id FROM subset_entities
                                       UNION
                                       SELECT r.source_entity_id
                                       FROM entity_relationships r JOIN nested n
                                         ON r.target_entity_id=n.id
                                       JOIN entity_relation_types rt
                                         ON rt.name=r.relation_type
                                       WHERE rt.hierarchical=1
                                   )
                                   INSERT OR IGNORE INTO subset_entities
                                   SELECT id FROM nested"""
                            )
                        if include_related_entities:
                            connection.execute(
                                """WITH RECURSIVE related(id) AS (
                                       SELECT id FROM subset_entities
                                       UNION
                                       SELECT CASE WHEN r.source_entity_id=related.id
                                                   THEN r.target_entity_id
                                                   ELSE r.source_entity_id END
                                       FROM entity_relationships r JOIN related
                                         ON r.source_entity_id=related.id
                                         OR r.target_entity_id=related.id
                                   )
                                   INSERT OR IGNORE INTO subset_entities
                                   SELECT id FROM related"""
                            )
                        conditions.append(
                            """(t.id IN (
                                   SELECT texture_id FROM texture_entity_associations
                                   WHERE entity_id IN (SELECT id FROM subset_entities)
                               ) OR t.id IN (
                                   SELECT r.texture_id FROM atlas_regions r
                                   JOIN atlas_region_entities re ON re.region_id=r.id
                                   WHERE re.entity_id IN (SELECT id FROM subset_entities)
                               ))"""
                        )
                    if game_identities:
                        choices = []
                        for kind, value in game_identities:
                            if kind == "serial":
                                choices.append("g.disc_serial=?")
                            elif kind == "name":
                                choices.append("(g.disc_serial='' AND g.title=?)")
                            else:
                                raise ValueError("Invalid game identity.")
                            parameters.append(value)
                        conditions.append("(" + " OR ".join(choices) + ")")
                    if texture_ids:
                        connection.execute(
                            "CREATE TEMP TABLE subset_ids(id TEXT PRIMARY KEY)"
                        )
                        connection.executemany(
                            "INSERT OR IGNORE INTO subset_ids(id) VALUES (?)",
                            ((texture_id,) for texture_id in texture_ids),
                        )
                        conditions.append("t.id IN (SELECT id FROM subset_ids)")
                    if folders:
                        folder_parts: list[str] = []
                        for folder in folders:
                            folder_parts.append(
                                "(t.folder=? OR t.folder LIKE ? ESCAPE '\\')"
                            )
                            escaped = folder.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                            parameters.extend((folder, escaped + "/%"))
                        conditions.append("(" + " OR ".join(folder_parts) + ")")
                    where = " OR ".join(conditions)
                    connection.execute(
                        f"""DELETE FROM textures WHERE id NOT IN (
                                SELECT t.id FROM textures t
                                JOIN games g ON g.id=t.game_id
                                WHERE {where}
                            )""",
                        parameters,
                    )
                    connection.execute(
                        """DELETE FROM atlas_region_revisions
                           WHERE region_id NOT IN (SELECT id FROM atlas_regions)"""
                    )
                    if subset.fts5_available:
                        connection.execute(
                            "DELETE FROM texture_search WHERE texture_id NOT IN "
                            "(SELECT id FROM textures)"
                        )
                        connection.execute(
                            "INSERT INTO texture_search(texture_search) VALUES('optimize')"
                        )
                    connection.execute(
                        """DELETE FROM visual_assets WHERE id NOT IN
                           (SELECT visual_asset_id FROM visual_asset_textures)"""
                    )
                    connection.execute(
                        """WITH RECURSIVE linked(id) AS (
                               SELECT id FROM subset_entities
                               UNION
                               SELECT entity_id FROM texture_entity_associations
                               UNION
                               SELECT entity_id FROM atlas_region_entities
                               UNION
                               SELECT r.target_entity_id
                               FROM entity_relationships r JOIN linked
                                 ON r.source_entity_id=linked.id
                               JOIN entity_relation_types rt ON rt.name=r.relation_type
                               WHERE rt.hierarchical=1
                           )
                           DELETE FROM entities WHERE id NOT IN (SELECT id FROM linked)"""
                    )
                    connection.execute(
                        """CREATE TEMP TABLE subset_categories(id TEXT PRIMARY KEY)"""
                    )
                    connection.execute(
                        """WITH RECURSIVE retained(id) AS (
                               SELECT id FROM categories WHERE is_custom=0
                               UNION SELECT category_id FROM texture_categories
                               UNION SELECT category_id FROM entity_categories
                               UNION SELECT category_id FROM atlas_region_categories
                               UNION SELECT c.parent_id FROM categories c
                                 JOIN retained r ON r.id=c.id WHERE c.parent_id IS NOT NULL
                           ) INSERT OR IGNORE INTO subset_categories SELECT id FROM retained"""
                    )
                    while True:
                        deleted = connection.execute(
                            """DELETE FROM categories
                               WHERE id NOT IN (SELECT id FROM subset_categories)
                                 AND NOT EXISTS (
                                     SELECT 1 FROM categories child
                                     WHERE child.parent_id=categories.id
                                 )"""
                        ).rowcount
                        if not deleted:
                            break
                    if connection.execute(
                        "SELECT 1 FROM categories WHERE id NOT IN "
                        "(SELECT id FROM subset_categories) LIMIT 1"
                    ).fetchone():
                        raise ValueError("Cannot safely export a cyclic category hierarchy.")
                    for table, referenced in (
                        ("entity_types", "SELECT entity_type_id FROM entities"),
                        ("texture_roles",
                         "SELECT role_id FROM texture_entity_associations "
                         "UNION SELECT role_id FROM atlas_region_entities"),
                        ("entity_relation_types", "SELECT relation_type FROM entity_relationships"),
                    ):
                        key = "name" if table == "entity_relation_types" else "id"
                        connection.execute(
                            f"DELETE FROM {table} WHERE is_custom=1 "
                            f"AND {key} NOT IN ({referenced})"
                        )
                    connection.execute(
                        """DELETE FROM games WHERE NOT EXISTS
                           (SELECT 1 FROM textures WHERE textures.game_id=games.id)
                           AND NOT EXISTS
                           (SELECT 1 FROM entity_games WHERE entity_games.game_id=games.id)"""
                    )
                    connection.execute(
                        """DELETE FROM folders WHERE NOT EXISTS
                           (SELECT 1 FROM textures WHERE textures.folder=folders.name
                              OR textures.folder LIKE folders.name || '/%')"""
                    )
                    connection.execute(
                        """DELETE FROM contributors WHERE NOT EXISTS
                           (SELECT 1 FROM record_revisions
                            WHERE record_revisions.contributor_id=contributors.id)
                           AND NOT EXISTS
                           (SELECT 1 FROM entities WHERE entities.contributor_id=contributors.id)
                           AND NOT EXISTS
                           (SELECT 1 FROM entity_revisions
                            WHERE entity_revisions.contributor_id=contributors.id)
                           AND NOT EXISTS
                           (SELECT 1 FROM texture_entity_associations
                            WHERE texture_entity_associations.contributor_id=contributors.id)
                           AND NOT EXISTS
                           (SELECT 1 FROM texture_categories
                            WHERE texture_categories.contributor_id=contributors.id)
                           AND NOT EXISTS
                           (SELECT 1 FROM atlas_regions
                            WHERE atlas_regions.contributor_id=contributors.id)
                           AND NOT EXISTS
                           (SELECT 1 FROM atlas_region_entities
                            WHERE atlas_region_entities.contributor_id=contributors.id)
                           AND NOT EXISTS
                           (SELECT 1 FROM atlas_region_categories
                            WHERE atlas_region_categories.contributor_id=contributors.id)
                           AND NOT EXISTS
                           (SELECT 1 FROM atlas_region_revisions
                            WHERE atlas_region_revisions.contributor_id=contributors.id)"""
                    )
                    if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("Filtered export failed integrity check.")
                    self._check_export_cancelled(cancel_event)
                    self._report_export_progress(progress_callback, "filter", 1, 1)
                count = subset.table_count("textures")
                if destination.suffix.lower() in (".ps2tdb", ".sqlite", ".db"):
                    # Rebuild the copied file so deleted out-of-scope rows are not
                    # recoverable from SQLite's freelist or the copied WAL.
                    subset.connection.execute("VACUUM")
                    checkpoint = subset.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if checkpoint[0]:
                        raise sqlite3.DatabaseError("Filtered export checkpoint failed.")
                elif destination.suffix.lower() in (".json", ".csv", ".txt"):
                    subset.export_legacy(destination)
                    return count
                else:
                    raise ValueError("Unsupported export format.")
            if destination.suffix.lower() in (".ps2tdb", ".sqlite", ".db"):
                staged: Path | None = None
                try:
                    with temporary.open("rb") as source, tempfile.NamedTemporaryFile(
                        mode="wb", prefix=f".{destination.name}.",
                        dir=destination.parent, delete=False,
                    ) as output:
                        staged = Path(output.name)
                        shutil.copyfileobj(source, output)
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(staged, destination)
                finally:
                    if staged is not None:
                        staged.unlink(missing_ok=True)
            return count

    def write_readable_report(
        self,
        filename: str | Path,
        *,
        game_identity: tuple[str, str] | None = None,
        folder: str | None = None,
        texture_ids: Iterable[str] | None = None,
    ) -> int:
        """Write the human-readable report in stable SQL order without catalog materialization."""
        destination = Path(filename).expanduser().resolve()
        self._require_separate_export_destination(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        ids = tuple(dict.fromkeys(str(item) for item in (texture_ids or ())))
        temporary: Path | None = None
        count = 0
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=destination.parent,
                prefix=".texture-report-", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write("PS2 Texture Database\n=====================\n\n")
                clauses: list[str] = []
                parameters: list[Any] = []
                if game_identity is not None:
                    kind, value = game_identity
                    if kind == "serial":
                        clauses.append("g.disc_serial=?")
                    elif kind == "name":
                        clauses.append("g.disc_serial='' AND g.title=?")
                    else:
                        raise ValueError("Invalid game identity.")
                    parameters.append(value)
                if folder is not None:
                    clauses.append("t.folder=?")
                    parameters.append(folder)
                if ids:
                    stream_table = self.connection
                    stream_table.execute("CREATE TEMP TABLE IF NOT EXISTS report_ids(id TEXT PRIMARY KEY)")
                    stream_table.execute("DELETE FROM report_ids")
                    stream_table.executemany(
                        "INSERT OR IGNORE INTO report_ids(id) VALUES (?)",
                        ((item,) for item in ids),
                    )
                    clauses.append("t.id IN (SELECT id FROM report_ids)")
                where = " WHERE " + " AND ".join(clauses) if clauses else ""
                rows = self.connection.execute(
                    f"""SELECT t.*, g.title AS game, g.disc_serial AS game_serial,
                               g.executable_crc, g.region, g.revision
                        FROM textures t JOIN games g ON g.id=t.game_id
                        {where}
                        ORDER BY g.title COLLATE NOCASE, g.disc_serial COLLATE NOCASE,
                                 t.folder COLLATE NOCASE, t.pcsx2_filename COLLATE NOCASE,
                                 t.local_path_key, t.id""",
                    parameters,
                )
                previous_game: tuple[str, str] | None = None
                previous_folder: tuple[str, str] | None = None

                def field(label: str, value: Any) -> None:
                    parts = str(value).splitlines() or [""]
                    stream.write(f"    {label}: {parts[0]}\n")
                    for part in parts[1:]:
                        stream.write(f"      {part}\n")

                for raw in rows:
                    entry = self._row_to_record(raw)
                    identity = (
                        ("serial", entry["game_serial"]) if entry["game_serial"]
                        else ("name", entry["game"])
                    )
                    if identity != previous_game:
                        if previous_game is not None:
                            stream.write("\n")
                        label = (
                            f'{entry["game"]} [serial: {entry["game_serial"]}]'
                            if entry["game_serial"] else f'{entry["game"]} [no serial]'
                        )
                        stream.write(f"Game: {label}\n")
                        previous_game, previous_folder = identity, None
                    group = (identity[1], entry["folder"])
                    if group != previous_folder:
                        stream.write(
                            f'  Folder: "{entry["folder"]}"\n' if entry["folder"]
                            else "  Folder: (Unfiled)\n"
                        )
                        previous_folder = group
                    stream.write(f'  - {entry["file_name"] or "(Unknown filename)"}\n')
                    field("Game", entry["game"])
                    if entry["game_serial"]:
                        field("Game serial", entry["game_serial"])
                    field("PCSX2 filename stem", Path(entry["file_name"]).stem or "Unknown")
                    if entry["pcsx2_identifier"]:
                        field("PCSX2 replacement identifier", entry["pcsx2_identifier"])
                    field(
                        "Identifier provenance",
                        "explicit" if entry["pcsx2_identifier_explicit"] else "inferred",
                    )
                    if entry["sha256"]:
                        field("SHA-256", entry["sha256"])
                    if entry["source_kind"]:
                        field("Source kind", entry["source_kind"])
                    field("Path", entry["path"] or "Unknown")
                    width, height = entry["width"], entry["height"]
                    dimensions = f'{width if width is not None else "?"}×{height if height is not None else "?"}'
                    field("Dimensions", dimensions if width is not None or height is not None else "Unknown")
                    alpha = entry["alpha"]
                    field("Alpha channel", "yes" if alpha is True else "no" if alpha is False else "unknown")
                    if entry["transparency"]:
                        field("Transparency metadata", json.dumps(
                            entry["transparency"], ensure_ascii=False, sort_keys=True
                        ))
                    if entry["description"]:
                        field("Description", entry["description"])
                    if entry["tags"]:
                        field("Tags", ", ".join(entry["tags"]))
                    categories = entry["metadata"].get("categories", entry["metadata"].get("category"))
                    if categories:
                        field(
                            "Categories",
                            ", ".join(map(str, categories))
                            if isinstance(categories, (list, tuple, set)) else categories,
                        )
                    if entry["alpha_behavior"]:
                        field("In-game alpha behavior", entry["alpha_behavior"])
                    if entry["alpha_notes"]:
                        field("Alpha notes", entry["alpha_notes"])
                    stream.write("\n")
                    count += 1
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
            return count
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def portable_manifest_scope_preview(
        self,
        *,
        game_identities: Iterable[tuple[str, str]] | None = None,
        game_ids: Iterable[str] | None = None,
        texture_ids: Iterable[str] | None = None,
        folders: Iterable[str] | None = None,
        entity_ids: Iterable[str] | None = None,
        include_nested_entities: bool = False,
        limit: int = 5,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Count and preview metadata records for one portable contribution scope."""
        if not 1 <= limit <= 20:
            raise ValueError("Portable contribution previews must contain 1–20 records.")
        game_identities = tuple(game_identities or ())
        game_ids = tuple(game_ids or ())
        texture_ids = tuple(texture_ids or ())
        folders = tuple(folders or ())
        entity_ids = tuple(entity_ids or ())
        if any(not isinstance(value, str) or not value for value in (
            *game_ids, *texture_ids, *folders, *entity_ids,
        )):
            raise ValueError("Portable contribution scopes contain an invalid identifier.")
        if (
            len(game_ids) > 100 or len(texture_ids) > 900
            or len(folders) > 100 or len(entity_ids) > 100
            or not isinstance(include_nested_entities, bool)
        ):
            raise ValueError("Portable contribution scopes exceed the supported size.")
        if any(
            not isinstance(identity, (tuple, list)) or len(identity) != 2
            or identity[0] not in ("serial", "name")
            or not isinstance(identity[1], str) or not identity[1]
            for identity in game_identities
        ):
            raise ValueError("Portable contribution game identities are invalid.")
        where: list[str] = []
        parameters: list[Any] = []
        cte = ""
        cte_parameters: list[Any] = []
        if entity_ids:
            existing_entities = {
                row["id"] for row in self.connection.execute(
                "SELECT id FROM entities WHERE id IN ("
                + ",".join("?" for _ in entity_ids) + ")",
                entity_ids,
                )
            }
            unknown_entity = next(
                (identifier for identifier in entity_ids
                 if identifier not in existing_entities),
                None,
            )
            if unknown_entity:
                raise ValueError(
                    f"Unknown entity selected for export: {unknown_entity}."
                )
            cte = (
                "WITH RECURSIVE scoped_entities(id) AS (VALUES "
                + ",".join("(?)" for _ in entity_ids)
                + ")"
            )
            cte_parameters.extend(entity_ids)
            if include_nested_entities:
                cte += """,
                    nested_entities(id) AS (
                        SELECT id FROM scoped_entities
                        UNION
                        SELECT r.source_entity_id FROM entity_relationships r
                        JOIN nested_entities parent ON r.target_entity_id=parent.id
                        JOIN entity_relation_types rt ON rt.name=r.relation_type
                        WHERE rt.hierarchical=1
                    )"""
                entity_scope = "nested_entities"
            else:
                entity_scope = "scoped_entities"
            where.append(
                """t.id IN (
                       SELECT a.texture_id FROM texture_entity_associations a
                       WHERE a.entity_id IN (SELECT id FROM """
                + entity_scope
                + """)
                       UNION
                       SELECT ar.texture_id FROM atlas_regions ar
                       JOIN atlas_region_entities are ON are.region_id=ar.id
                       WHERE are.entity_id IN (SELECT id FROM """
                + entity_scope + """)
                   )"""
            )
        if texture_ids:
            where.append("t.id IN (" + ",".join("?" for _ in texture_ids) + ")")
            parameters.extend(texture_ids)
        if game_ids:
            where.append("t.game_id IN (" + ",".join("?" for _ in game_ids) + ")")
            parameters.extend(game_ids)
        if game_identities:
            identities = []
            for kind, value in game_identities:
                identities.append(
                    "(g.disc_serial=?)" if kind == "serial"
                    else "(g.disc_serial='' AND g.title=?)"
                )
                parameters.append(value)
            where.append("(" + " OR ".join(identities) + ")")
        if folders:
            folder_clauses = []
            for folder in folders:
                folder_clauses.append(
                    "(t.folder=? OR substr(t.folder,1,length(?)+1)=?||'/')"
                )
                parameters.extend((folder, folder, folder))
            where.append("(" + " OR ".join(folder_clauses) + ")")
        clause = " WHERE " + " AND ".join(where) if where else ""
        count = int(self.connection.execute(
            cte + " SELECT COUNT(*) FROM textures t JOIN games g ON g.id=t.game_id"
            + clause,
            (*cte_parameters, *parameters),
        ).fetchone()[0])
        rows = self.connection.execute(
            cte + """ SELECT t.id,t.pcsx2_filename AS file_name,t.pcsx2_identifier,
                      g.title AS game,g.disc_serial AS game_serial,
                      g.executable_crc,g.region,g.revision,
                      t.folder,t.description
               FROM textures t JOIN games g ON g.id=t.game_id"""
            + clause
            + """ ORDER BY g.title COLLATE NOCASE,g.disc_serial,
                         g.executable_crc,g.region,g.revision,
                         t.pcsx2_filename COLLATE NOCASE,t.id
                 LIMIT ?""",
            (*cte_parameters, *parameters, limit),
        )
        preview = [dict(row) for row in rows]
        for row in preview:
            for field in (
                "file_name", "pcsx2_identifier", "game", "game_serial",
                "folder", "description",
            ):
                row[field] = _portable(row.get(field) or "")
        return count, preview

    def export_manifest(
        self,
        filename: str | Path,
        *,
        game_identities: Iterable[tuple[str, str]] | None = None,
        game_ids: Iterable[str] | None = None,
        texture_ids: Iterable[str] | None = None,
        folders: Iterable[str] | None = None,
        entity_ids: Iterable[str] | None = None,
        include_nested_entities: bool = False,
        include_related_entities: bool = False,
        progress_callback: Any = None,
        cancel_event: Any = None,
    ) -> int:
        """Export v1, optionally including metadata-only texture file versions.

        Each version's texture_id identifies its exact release and target through
        textures; IDs do not assert content equivalence. Local paths, availability,
        workflow/install state and image bytes are never included. The current
        version model has no independent notes or detailed provenance/evidence.
        """
        destination = Path(filename)
        self._require_separate_export_destination(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        game_identities = tuple(game_identities or ())
        game_ids = tuple(game_ids or ())
        texture_ids = tuple(texture_ids or ())
        folders = tuple(folders or ())
        entity_ids = tuple(entity_ids or ())
        if game_identities or game_ids or texture_ids or folders or entity_ids:
            temporary_database = destination.with_name(
                f".{destination.name}.{uuid.uuid4().hex}.ps2tdb"
            )
            try:
                count = self.export_subset(
                    temporary_database,
                    game_identities=game_identities or None,
                    game_ids=game_ids or None,
                    texture_ids=texture_ids or None,
                    folders=folders or None,
                    entity_ids=entity_ids or None,
                    include_nested_entities=include_nested_entities,
                    include_related_entities=include_related_entities,
                    progress_callback=progress_callback,
                    cancel_event=cancel_event,
                )
                with SQLiteCatalog(temporary_database) as subset:
                    subset.export_manifest(
                        destination, progress_callback=progress_callback,
                        cancel_event=cancel_event,
                    )
                return count
            finally:
                temporary_database.unlink(missing_ok=True)
                Path(str(temporary_database) + "-wal").unlink(missing_ok=True)
                Path(str(temporary_database) + "-shm").unlink(missing_ok=True)
        temporary: Path | None = None
        count = 0
        self._check_export_cancelled(cancel_event)
        snapshot_savepoint = f"manifest_read_{uuid.uuid4().hex}"
        nested_snapshot = self.connection.in_transaction
        self.connection.execute(
            f"SAVEPOINT {snapshot_savepoint}" if nested_snapshot else "BEGIN"
        )
        snapshot_completed = False
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=destination.parent,
                prefix=".manifest-", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write('{"manifest_version": 1, "source_catalog_id": ')
                json.dump(self._catalog_identity(), stream)
                stream.write(', "folders": [')
                for index, row in enumerate(self.connection.execute(
                    "SELECT name FROM folders ORDER BY name COLLATE NOCASE"
                )):
                    self._check_export_cancelled(cancel_event)
                    if index:
                        stream.write(",")
                    json.dump(_portable(row["name"]), stream, ensure_ascii=False)
                    self._report_export_progress(progress_callback, "folders", index + 1)
                stream.write('], "textures": [')
                for full_record in self._export_rows(texture_level_fingerprints_only=True):
                    self._check_export_cancelled(cancel_event)
                    if count:
                        stream.write(",")
                    record = {
                        key: full_record[key]
                        for key in (
                            "id", "game", "game_serial", "executable_crc", "region", "revision",
                            "file_name", "pcsx2_identifier", "pcsx2_identifier_explicit",
                            *HASH_FIELDS, "width", "height",
                            "image_format", "alpha", "transparency", "palette", "mipmap_count",
                            "description", "tags", "source_kind", "folder", "alpha_behavior",
                            "alpha_notes", "file_size", "related", "metadata",
                            "fingerprints",
                        )
                    }
                    for fingerprint in record["fingerprints"]:
                        fingerprint["characteristics"] = _portable_fingerprint_characteristics(
                            fingerprint["characteristics"]
                        )
                    json.dump(_portable(record), stream, ensure_ascii=False, separators=(",", ":"))
                    count += 1
                    self._report_export_progress(progress_callback, "textures", count)
                stream.write('], "texture_file_versions": [')
                versions = self.connection.execute(
                    """SELECT v.id,v.texture_id,v.file_sha256,v.decoded_pixel_hash,v.rgb_hash,
                              v.alpha_hash,v.perceptual_hash,v.width,v.height,v.image_format,v.alpha,
                              v.transparency_json,v.palette_json,v.mipmap_count,v.source_kind,
                              v.classification,v.classification_status,v.dump_organization,
                              v.replacement_location,v.workflow_status,v.file_size,
                              v.notes,v.confidence,v.provenance_json,
                              g.title AS target_game,g.disc_serial AS target_game_serial,
                              g.executable_crc AS target_executable_crc,g.region AS target_region,
                              g.revision AS target_revision,
                              t.pcsx2_identifier AS target_pcsx2_identifier,
                              t.pcsx2_identifier_explicit AS target_pcsx2_identifier_explicit
                       FROM texture_file_versions v JOIN textures t ON t.id=v.texture_id
                       JOIN games g ON g.id=t.game_id ORDER BY v.texture_id,v.id"""
                )
                for index, row in enumerate(versions):
                    self._check_export_cancelled(cancel_event)
                    if index:
                        stream.write(",")
                    item = dict(row)
                    item["provenance"] = json.loads(item.pop("provenance_json") or "{}")
                    item["target"] = {
                        field: item.pop("target_" + field)
                        for field in (
                            "game", "game_serial", "executable_crc", "region", "revision",
                            "pcsx2_identifier", "pcsx2_identifier_explicit",
                        )
                    }
                    item["target"]["pcsx2_identifier_explicit"] = bool(
                        item["target"]["pcsx2_identifier_explicit"]
                    )
                    for field in ("transparency", "palette"):
                        value = item.pop(field + "_json")
                        item[field] = _portable_version_details(
                            field, json.loads(value) if value is not None else None
                        )
                    item["fingerprints"] = [
                        {
                            "algorithm": fp["algorithm"], "version": fp["algorithm_version"],
                            "digest": fp["digest"], "source_file_sha256": fp["source_file_sha256"],
                            "image_role": fp["image_role"], "width": fp["width"],
                            "height": fp["height"],
                            "characteristics": _portable_fingerprint_characteristics(
                                json.loads(fp["characteristics_json"])
                            ),
                        }
                        for fp in self.connection.execute(
                            """SELECT algorithm,algorithm_version,digest,source_file_sha256,
                                      image_role,width,height,characteristics_json
                               FROM image_fingerprints WHERE file_version_id=?
                                 AND algorithm_version>0
                               ORDER BY image_role,algorithm,algorithm_version,digest,id""",
                            (row["id"],),
                        )
                    ]
                    json.dump(_portable(item), stream, ensure_ascii=False, separators=(",", ":"))
                    self._report_export_progress(progress_callback, "texture_file_versions", index + 1)
                stream.write('], "contributors": [')
                contributors = self.connection.execute(
                    """SELECT id,display_name FROM contributors
                       WHERE id IN (
                           SELECT contributor_id FROM record_revisions
                           UNION SELECT contributor_id FROM entity_revisions
                           UNION SELECT contributor_id FROM entities
                           UNION SELECT contributor_id FROM texture_entity_associations
                           UNION SELECT contributor_id FROM texture_categories
                           UNION SELECT contributor_id FROM atlas_regions
                           UNION SELECT contributor_id FROM atlas_region_entities
                           UNION SELECT contributor_id FROM atlas_region_categories
                           UNION SELECT contributor_id FROM atlas_region_revisions
                       ) ORDER BY id"""
                )
                for index, contributor in enumerate(contributors):
                    self._check_export_cancelled(cancel_event)
                    if index:
                        stream.write(",")
                    json.dump(dict(contributor), stream, ensure_ascii=False, separators=(",", ":"))
                    self._report_export_progress(
                        progress_callback, "contributors", index + 1
                    )
                stream.write('], "revisions": [')
                revisions = self.connection.execute(
                    """SELECT texture_id,contributor_id,revision,created_at,
                              payload_json,moderation_status
                       FROM record_revisions ORDER BY texture_id,revision"""
                )
                for index, revision in enumerate(revisions):
                    self._check_export_cancelled(cancel_event)
                    if index:
                        stream.write(",")
                    item = dict(revision)
                    item["payload"] = _portable(json.loads(item.pop("payload_json")))
                    json.dump(_portable(item), stream, ensure_ascii=False, separators=(",", ":"))
                    self._report_export_progress(
                        progress_callback, "revisions", index + 1
                    )
                stream.write('], "entity_types": [')
                self._write_manifest_rows(
                    stream, "entity_types",
                    "SELECT id,name,description,is_custom FROM entity_types ORDER BY id",
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "roles": [')
                self._write_manifest_rows(
                    stream, "roles",
                    "SELECT id,name,description,is_custom FROM texture_roles ORDER BY id",
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "categories": [')
                self._write_manifest_rows(
                    stream,
                    "categories",
                    "SELECT id,name,parent_id,description,is_custom FROM categories "
                    "ORDER BY parent_id,name COLLATE NOCASE",
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "entity_relation_types": [')
                self._write_manifest_rows(
                    stream, "entity_relation_types",
                    "SELECT name,hierarchical,is_custom FROM entity_relation_types "
                    "ORDER BY name COLLATE NOCASE",
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "entities": [')
                self._write_manifest_rows(
                    stream,
                    "entities",
                    """SELECT e.id,t.name AS entity_type,e.name,e.description,
                              e.confirmation_status,e.metadata_json,e.contributor_id,e.created_at
                       FROM entities e JOIN entity_types t ON t.id=e.entity_type_id
                       ORDER BY e.id""",
                    json_fields=("metadata_json",),
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "entity_aliases": [')
                self._write_manifest_rows(
                    stream, "entity_aliases",
                    "SELECT entity_id,alias FROM entity_aliases "
                    "ORDER BY entity_id,normalized_alias",
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "entity_games": [')
                self._write_manifest_rows(
                    stream,
                    "entity_games",
                    """SELECT eg.entity_id,g.title,g.disc_serial,g.executable_crc,
                              g.region,g.revision
                       FROM entity_games eg JOIN games g ON g.id=eg.game_id
                       ORDER BY eg.entity_id,g.id""",
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "entity_relationships": [')
                self._write_manifest_rows(
                    stream,
                    "entity_relationships",
                    """SELECT source_entity_id,target_entity_id,relation_type,metadata_json
                       FROM entity_relationships
                       ORDER BY source_entity_id,target_entity_id,relation_type""",
                    json_fields=("metadata_json",),
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "entity_categories": [')
                self._write_manifest_rows(
                    stream, "entity_categories",
                    "SELECT entity_id,category_id FROM entity_categories "
                    "ORDER BY entity_id,category_id",
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "texture_categories": [')
                self._write_manifest_rows(
                    stream, "texture_categories",
                    """SELECT texture_id,category_id,confirmation_status,contributor_id
                       FROM texture_categories ORDER BY texture_id,category_id""",
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "texture_entity_associations": [')
                self._write_manifest_rows(
                    stream,
                    "texture_entity_associations",
                    """SELECT a.id,a.texture_id,a.entity_id,a.role_id,a.usage_context,
                              a.confirmation_status,a.metadata_json,a.contributor_id
                       FROM texture_entity_associations a
                       ORDER BY a.texture_id,a.entity_id,a.role_id,a.usage_context""",
                    json_fields=("metadata_json",),
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "entity_revisions": [')
                self._write_manifest_rows(
                    stream,
                    "entity_revisions",
                    """SELECT entity_id,contributor_id,revision,created_at,
                              payload_json,confirmation_status
                       FROM entity_revisions ORDER BY entity_id,revision""",
                    json_fields=("payload_json",),
                    renamed_json_fields={"payload_json": "payload"},
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "atlas_regions": [')
                self._write_manifest_rows(
                    stream,
                    "atlas_regions",
                    """SELECT id,texture_id,image_role,layout_sha256,reference_width,
                              reference_height,x_norm,y_norm,width_norm,height_norm,
                              pixel_x,pixel_y,pixel_width,pixel_height,name,description,
                              usage_context,confirmation_status,layout_status,
                              compatible_layout_hashes_json,tags_json,visible,contributor_id,
                              revision,created_at,updated_at,metadata_json
                       FROM atlas_regions ORDER BY texture_id,id""",
                    json_fields=(
                        "compatible_layout_hashes_json", "tags_json", "metadata_json",
                    ),
                    renamed_json_fields={
                        "compatible_layout_hashes_json": "compatible_layout_hashes",
                    },
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "atlas_region_fingerprints": [')
                self._write_manifest_rows(
                    stream,
                    "atlas_region_fingerprints",
                    """SELECT region_id,layout_sha256,algorithm,algorithm_version,digest,
                              width,height,characteristics_json
                       FROM atlas_region_fingerprints
                       ORDER BY region_id,layout_sha256,algorithm,algorithm_version""",
                    json_fields=("characteristics_json",),
                    renamed_json_fields={"characteristics_json": "characteristics"},
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "atlas_region_entities": [')
                self._write_manifest_rows(
                    stream, "atlas_region_entities",
                    """SELECT region_id,entity_id,role_id,usage_context,
                              confirmation_status,contributor_id
                       FROM atlas_region_entities ORDER BY region_id,entity_id,role_id""",
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "atlas_region_categories": [')
                self._write_manifest_rows(
                    stream, "atlas_region_categories",
                    """SELECT region_id,category_id,confirmation_status,contributor_id
                       FROM atlas_region_categories ORDER BY region_id,category_id""",
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write('], "atlas_region_revisions": [')
                self._write_manifest_rows(
                    stream, "atlas_region_revisions",
                    """SELECT region_id,contributor_id,revision,created_at,payload_json,
                              confirmation_status
                       FROM atlas_region_revisions ORDER BY region_id,revision""",
                    json_fields=("payload_json",),
                    renamed_json_fields={"payload_json": "payload"},
                    progress_callback=progress_callback, cancel_event=cancel_event,
                )
                stream.write("]}\n")
                self._check_export_cancelled(cancel_event)
                stream.flush()
                os.fsync(stream.fileno())
            self._check_export_cancelled(cancel_event)
            if nested_snapshot:
                self.connection.execute(f"RELEASE {snapshot_savepoint}")
            else:
                self.connection.commit()
            snapshot_completed = True
            os.replace(temporary, destination)
        finally:
            if not snapshot_completed and self.connection.in_transaction:
                if nested_snapshot:
                    self.connection.execute(f"ROLLBACK TO {snapshot_savepoint}")
                    self.connection.execute(f"RELEASE {snapshot_savepoint}")
                else:
                    self.connection.rollback()
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return count

    def _write_manifest_rows(
        self, stream: Any, _name: str, query: str, *,
        json_fields: tuple[str, ...] = (),
        renamed_json_fields: dict[str, str] | None = None,
        progress_callback: Any = None,
        cancel_event: Any = None,
    ) -> None:
        renamed_json_fields = renamed_json_fields or {}
        for index, row in enumerate(self.connection.execute(query)):
            self._check_export_cancelled(cancel_event)
            if index:
                stream.write(",")
            item = dict(row)
            for field in json_fields:
                value = item.pop(field)
                item[renamed_json_fields.get(field, field.removesuffix("_json"))] = (
                    json.loads(value) if value is not None else {}
                )
            json.dump(_portable(item), stream, ensure_ascii=False, separators=(",", ":"))
            self._report_export_progress(progress_callback, _name, index + 1)

    @staticmethod
    def _check_export_cancelled(cancel_event: Any) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Portable manifest export canceled.")

    @staticmethod
    def _report_export_progress(
        progress_callback: Any, phase: str, completed: int, total: int | None = None
    ) -> None:
        if progress_callback is not None:
            progress_callback({
                "phase": phase,
                "completed": completed,
                "total": total,
            })

    def table_count(self, table: str) -> int:
        allowed = {"games", "textures", "texture_hashes", "visual_assets", "texture_relationships"}
        if table not in allowed:
            raise ValueError("Unsupported table.")
        return int(self.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def import_legacy_catalog(filename: str | Path, destination: str | Path) -> int:
    """Create or extend an SQLite catalog by transactionally importing a legacy file."""
    with SQLiteCatalog(destination) as catalog:
        return catalog.import_legacy(filename)


def migrate_legacy_catalog(
    filename: str | Path, destination: str | Path | None = None
) -> tuple[Path, Path, int]:
    """Create a verified backup and atomically migrate a legacy catalog to SQLite.

    The source is never modified or deleted. Existing backup or destination files
    are not overwritten.
    """
    source = Path(filename).expanduser().resolve()
    if source.suffix.lower() not in (".json", ".csv", ".txt") or not source.is_file():
        raise ValueError("Migration source must be an existing JSON, CSV, or TXT catalog.")
    target = (
        Path(destination).expanduser().resolve()
        if destination is not None
        else source.with_suffix(".ps2tdb")
    )
    try:
        same_file = os.path.samefile(source, target)
    except (FileNotFoundError, OSError):
        same_file = os.path.normcase(os.path.realpath(source)) == os.path.normcase(
            os.path.realpath(target)
        )
    if same_file:
        raise ValueError("Migration destination must differ from the legacy catalog.")
    if target.exists():
        raise FileExistsError(f"Migration destination already exists: {target}")
    backup = source.with_suffix(source.suffix + ".bak")
    if backup.exists():
        raise FileExistsError(f"Legacy backup already exists: {backup}")

    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, backup)

    def digest(path: Path) -> str:
        value = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                value.update(block)
        return value.hexdigest()

    if digest(source) != digest(backup):
        raise OSError("Legacy backup verification failed; migration was not started.")

    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        with SQLiteCatalog(temporary) as catalog:
            imported = catalog.import_legacy(source)
            actual = int(catalog.connection.execute("SELECT COUNT(*) FROM textures").fetchone()[0])
            if actual != imported:
                raise sqlite3.DatabaseError("Imported texture count did not validate.")
            if catalog.connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("Migrated database failed its integrity check.")
        os.replace(temporary, target)
        try:
            directory_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        temporary.unlink(missing_ok=True)
        Path(str(temporary) + "-wal").unlink(missing_ok=True)
        Path(str(temporary) + "-shm").unlink(missing_ok=True)
    return target, backup, imported

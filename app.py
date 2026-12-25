#!/usr/bin/env python3
"""A standalone desktop catalog for PlayStation 2 textures."""

from __future__ import annotations

import csv
import base64
import copy
import hashlib
import io
import json
import os
import queue
import re
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import uuid
import webbrowser
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Iterator

from PIL import Image

from game_identity import (
    classify_folder, classify_folder_location, conflicting_database_titles,
    extract_serial, extract_serials, known_title, normalize_serial,
    local_file_parent, normalize_folder_component, suggest_folder_classifications,
    title_from_serial_folder,
)
from database import SCHEMA_VERSION, SQLiteCatalog, migrate_legacy_catalog
from automatic_backups import (
    BackupSettings,
    create_automatic_backup,
    load_backup_settings,
    save_backup_settings,
)
from image_fingerprints import fingerprint_file
from image_decoding import decode_image_bytes
from texture_organization import (
    ORGANIZATION_PRESETS,
    OrganizationError,
    OrganizationPlan,
    build_organization_plan,
    execute_organization_plan,
    recover_organization_operation,
)
from pcsx2_monitor import (
    DirectoryMonitor,
    MonitorEvent,
    MonitoredDirectory,
    load_directories,
    save_directories,
)
from pcsx2_covers import (
    DEFAULT_2D_SOURCE,
    DEFAULT_3D_SOURCE,
    MAX_COVER_BYTES,
    assign_cover,
    discover_installations,
    download_cover,
    find_cover,
)

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
except ModuleNotFoundError as error:
    if error.name != "tkinter":
        raise
    tk = ttk = filedialog = messagebox = simpledialog = None

if tk is not None:
    from conflict_review import ConflictReviewWindow
    from texture_inspector import (
        AtlasAnnotationWindow, FileVersionReviewWindow, TextureInspectorWindow,
    )


def _trace_owned_variable(owner: Any, variable: Any, mode: str,
                          callback: Callable[..., None]) -> None:
    """Release Tcl's Python callback reference when its owning UI is destroyed."""
    trace_id = variable.trace_add(mode, callback)

    def remove_trace(event: Any) -> None:
        if event.widget is owner:
            variable.trace_remove(mode, trace_id)

    owner.bind("<Destroy>", remove_trace, add="+")


def _schedule_owned_callback(owner: Any, delay_ms: int, callback: Callable[[], None]) -> str:
    """Schedule a Tk callback and cancel it when its owning widget is destroyed."""
    callback_ids = getattr(owner, "_owned_after_ids", None)
    if callback_ids is None:
        callback_ids = set()
        owner._owned_after_ids = callback_ids

        def cancel_owned_callbacks(event: Any) -> None:
            if event.widget is not owner:
                return
            for after_id in tuple(callback_ids):
                try:
                    owner.after_cancel(after_id)
                except tk.TclError:
                    pass
            callback_ids.clear()

        owner.bind("<Destroy>", cancel_owned_callbacks, add="+")

    scheduled: dict[str, str] = {}

    def invoke() -> None:
        after_id = scheduled.pop("id", None)
        if after_id is not None:
            callback_ids.discard(after_id)
        callback()

    after_id = owner.after(delay_ms, invoke)
    scheduled["id"] = after_id
    callback_ids.add(after_id)
    return after_id


SUPPORTED_EXTENSIONS = {
    ".bmp", ".dds", ".gif", ".jpeg", ".jpg", ".png", ".psd", ".tga",
    ".tif", ".tiff", ".tm2", ".webp", ".tex",
}
UNFILED_LABEL = "(Unfiled)"
AUTO_DETECT_GAME = "Auto-detect from folders"
PAGE_SIZE_OPTIONS = (25, 50, 100, 250, 500)
MAX_MANUAL_BULK_SELECTION = 5000
DIMENSION_FILTERS = ("All dimensions", "Square", "Landscape", "Portrait", "Unknown")
MAX_GALLERY_ITEMS = 24
MAX_VISIBLE_GALLERY_THUMBNAILS = 48
MAX_THUMBNAIL_CACHE = 48
MAX_THUMBNAIL_BYTES = 8 * 1024 * 1024
COVER_PLACEHOLDER_TEXT = "Cover artwork\nnot found locally"
MAX_THUMBNAIL_PIXELS = 4_000_000
THUMBNAIL_WORKERS = 2
THUMBNAIL_RESULT_QUEUE_SIZE = 4
THUMBNAIL_SIZE_OPTIONS = (144, 224, 320)
PREVIEW_EXTENSIONS = {".png", ".gif", ".dds", ".jpg", ".jpeg", ".bmp", ".tga", ".webp"}
CSV_FIELDS = (
    "record_type", "id", "game", "game_serial", "source_kind", "path", "file_name", "description", "tags",
    "folder", "width", "height", "alpha", "alpha_behavior", "alpha_notes",
    "file_size", "sha256", "pcsx2_identifier", "executable_crc", "region", "revision",
    "file_sha256", "decoded_pixel_hash", "rgb_hash", "alpha_hash", "perceptual_hash",
    "image_format", "transparency", "palette", "mipmap_count", "metadata", "variant_of",
    "related", "pcsx2_identifier_explicit",
)
ALPHA_BEHAVIOR_OPTIONS = (
    "Unknown / not tested",
    "Transparent pixels disappear",
    "Partial transparency works",
    "Alpha ignored / renders black",
    "Game-specific / other",
    "Conflicting reports",
)


def _texture_display_title(record: dict[str, Any]) -> str:
    metadata = record.get("metadata")
    display_name = metadata.get("display_name", "") if isinstance(metadata, dict) else ""
    return str(display_name or record.get("description") or record.get("file_name")
               or "Unnamed texture").strip()


def _png_metadata(data: bytes) -> tuple[int | None, int | None, bool | None]:
    if len(data) < 26 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None, None, None
    width, height = struct.unpack(">II", data[16:24])
    color_type = data[25]
    has_alpha = color_type in (4, 6)
    offset = 8
    while offset + 12 <= len(data):
        size = int.from_bytes(data[offset:offset + 4], "big")
        kind = data[offset + 4:offset + 8]
        if kind == b"tRNS":
            has_alpha = True
        if kind == b"IDAT" or kind == b"IEND":
            break
        offset += size + 12
    return width, height, has_alpha


def _serial_candidates_from_parent_folders(path: str | os.PathLike[str]) -> tuple[str, ...]:
    components = re.split(r"[/\\]", os.fspath(path))
    return tuple(dict.fromkeys(
        serial
        for component in components[:-1]
        for serial in extract_serials(component)
    ))


def _serial_candidates_label(path: str | os.PathLike[str]) -> str:
    candidates = _serial_candidates_from_parent_folders(path)
    if not candidates:
        return "No serial candidates found in parent folders."
    if len(candidates) == 1:
        return f"Unverified folder candidate (display only; saved serial unchanged): {candidates[0]}"
    return (
        "Unverified distinct folder candidates (display only; saved serial unchanged): "
        + ", ".join(candidates)
    )


def _jpeg_dimensions(data: bytes) -> tuple[int | None, int | None]:
    if not data.startswith(b"\xff\xd8"):
        return None, None
    offset = 2
    while offset + 4 <= len(data):
        if data[offset] != 0xFF:
            offset += 1
            continue
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset >= len(data):
            break
        marker = data[offset]
        offset += 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if offset + 2 > len(data):
            break
        length = int.from_bytes(data[offset:offset + 2], "big")
        if length < 2 or offset + length > len(data):
            break
        if marker in {
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9,
            0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        } and length >= 7:
            height, width = struct.unpack(">HH", data[offset + 3:offset + 7])
            return width, height
        offset += length
    return None, None


def _file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def image_metadata(path: str | Path) -> dict[str, int | bool | None]:
    """Read basic dimensions and alpha-channel presence without decoding images."""
    try:
        with open(path, "rb") as stream:
            data = stream.read(2 * 1024 * 1024)
    except OSError:
        return {"width": None, "height": None, "alpha": None}

    width: int | None = None
    height: int | None = None
    alpha: bool | None = None
    suffix = Path(path).suffix.lower()
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        width, height, alpha = _png_metadata(data)
    elif data.startswith((b"GIF87a", b"GIF89a")) and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        alpha = any(
            data[offset + 3] & 0x1
            for offset in range(len(data) - 4)
            if data[offset:offset + 3] == b"\x21\xf9\x04"
        )
    elif data.startswith(b"BM") and len(data) >= 30:
        width = abs(int.from_bytes(data[18:22], "little", signed=True))
        height = abs(int.from_bytes(data[22:26], "little", signed=True))
        bits = int.from_bytes(data[28:30], "little")
        header_size = int.from_bytes(data[14:18], "little") if len(data) >= 18 else 0
        compression = int.from_bytes(data[30:34], "little") if len(data) >= 34 else 0
        alpha_mask = (
            int.from_bytes(data[66:70], "little")
            if len(data) >= 70 and (header_size >= 56 or (header_size == 40 and compression == 6))
            else 0
        )
        alpha = True if alpha_mask else None if bits == 32 else False
    elif data.startswith(b"DDS ") and len(data) >= 128:
        height, width = struct.unpack("<II", data[12:20])
        pixel_flags = int.from_bytes(data[80:84], "little")
        alpha_mask = int.from_bytes(data[104:108], "little")
        fourcc = data[84:88]
        if fourcc in (b"DXT2", b"DXT3", b"DXT4", b"DXT5"):
            alpha = True
        elif fourcc == b"DX10" and len(data) >= 148:
            dxgi_format = int.from_bytes(data[128:132], "little")
            alpha_mode = int.from_bytes(data[144:148], "little") & 0x7
            if alpha_mode in (1, 2, 4):
                alpha = True
            elif alpha_mode == 3:
                alpha = False
            else:
                alpha = dxgi_format in {
                    1, 2, 3, 4, 5, 9, 10, 11, 12, 13, 14, 24, 25, 27,
                    28, 29, 30, 31, 32, 65, 74, 75, 77, 78, 87, 90, 91, 98, 99,
                }
        elif fourcc == b"DXT1":
            alpha = None
        else:
            alpha = bool(pixel_flags & 0x1 or alpha_mask)
    elif data.startswith(b"TIM2") and len(data) >= 40:
        width, height = struct.unpack("<HH", data[36:40])
    elif suffix in (".jpg", ".jpeg") or data.startswith(b"\xff\xd8"):
        width, height = _jpeg_dimensions(data)
        alpha = False if width and height else None
    elif suffix == ".tga" and len(data) >= 18:
        width, height = struct.unpack("<HH", data[12:16])
        alpha_bits = data[17] & 0x0F
        alpha = alpha_bits > 0 if data[16] in (16, 32) else False
    elif suffix == ".psd" and data.startswith(b"8BPS") and len(data) >= 22:
        height, width = struct.unpack(">II", data[14:22])
        alpha = int.from_bytes(data[12:14], "big") >= 4
    return {"width": width, "height": height, "alpha": alpha}


def _decode_preview_bytes(data: bytes, size: int) -> tuple[bytes, dict[str, Any]]:
    try:
        source, metadata = decode_image_bytes(data)
    except ValueError as error:
        if "pixel inspection limit" in str(error):
            raise ValueError("Preview skipped (image dimensions are too large).") from error
        raise
    try:
        source.thumbnail((size, size))
        output = io.BytesIO()
        source.save(output, format="PNG")
        return base64.b64encode(output.getvalue()), {
            "width": metadata["width"],
            "height": metadata["height"],
            "alpha": metadata["alpha"],
        }
    finally:
        source.close()


def _clean_entry(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Each texture record must be an object.")
    path = str(raw.get("path", "")).strip()
    file_name = str(raw.get("file_name") or Path(path).name).strip()
    game = str(raw.get("game") or "Unassigned").strip() or "Unassigned"
    if "game_serial" in raw:
        supplied_serial = str(raw.get("game_serial") or "").strip()
        serial = normalize_serial(supplied_serial)
        if supplied_serial and not serial:
            raise ValueError(f"Invalid game serial: {supplied_serial}")
    else:
        serial = extract_serial(game) or extract_serial(path)
    if game == "Unassigned" and serial:
        game = known_title(serial) or serial
    source_kind = str(raw.get("source_kind") or "").strip().lower()
    if not source_kind:
        source_kind = classify_folder("/".join(re.split(r"[/\\]", path)[:-1])) or ""
    tags = raw.get("tags", [])
    if isinstance(tags, str):
        tags = [tag.strip() for tag in re.split(r"[;,]", tags) if tag.strip()]
    elif not isinstance(tags, (list, tuple)):
        raise ValueError("Texture tags must be a string or a list of strings.")
    tags = list(dict.fromkeys(str(tag).strip() for tag in tags if str(tag).strip()))
    entry: dict[str, Any] = {
        "id": str(raw.get("id") or uuid.uuid4()),
        "game": game,
        "game_serial": serial or "",
        "source_kind": source_kind,
        "path": path,
        "file_name": file_name,
        "description": str(raw.get("description", "")).strip(),
        "tags": tags,
        "folder": str(raw.get("folder", "")).strip().strip("/\\"),
        "width": _as_int(raw.get("width")),
        "height": _as_int(raw.get("height")),
        "alpha": _as_bool_or_none(raw.get("alpha")),
        "alpha_behavior": str(raw.get("alpha_behavior") or ALPHA_BEHAVIOR_OPTIONS[0]).strip(),
        "alpha_notes": str(raw.get("alpha_notes", "")).strip(),
        "file_size": _as_int(raw.get("file_size")),
        "sha256": str(raw.get("sha256", "")).strip().lower(),
        "pcsx2_identifier": str(
            raw.get("pcsx2_identifier") or raw.get("texture_identifier")
            or Path(file_name).stem
        ).strip(),
        "pcsx2_identifier_explicit": (
            str(raw.get("pcsx2_identifier_explicit")).strip().casefold()
            not in ("", "0", "false", "no", "none")
            if "pcsx2_identifier_explicit" in raw
            else bool(raw.get("pcsx2_identifier") or raw.get("texture_identifier"))
        ),
        "executable_crc": str(raw.get("executable_crc") or "").strip().upper(),
        "region": str(raw.get("region") or "").strip(),
        "revision": str(raw.get("revision") or "").strip(),
        "file_sha256": str(raw.get("file_sha256") or raw.get("sha256") or "").strip().lower(),
        "decoded_pixel_hash": str(raw.get("decoded_pixel_hash") or "").strip().lower(),
        "rgb_hash": str(raw.get("rgb_hash") or "").strip().lower(),
        "alpha_hash": str(raw.get("alpha_hash") or "").strip().lower(),
        "perceptual_hash": str(raw.get("perceptual_hash") or "").strip().lower(),
        "image_format": str(raw.get("image_format") or Path(file_name).suffix.lstrip(".")).lower(),
        "transparency": raw.get("transparency"),
        "palette": raw.get("palette"),
        "mipmap_count": _as_int(raw.get("mipmap_count")),
        "metadata": raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {},
        "variant_of": str(raw.get("variant_of") or ""),
        "related": raw.get("related") if isinstance(raw.get("related"), list) else [],
    }
    return entry


def _as_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _as_bool_or_none(value: Any) -> bool | None:
    if value in (True, 1, "1", "true", "True", "yes", "Yes"):
        return True
    if value in (False, 0, "0", "false", "False", "no", "No"):
        return False
    return None


def _entry_key(entry: dict[str, Any]) -> tuple[str, str, str]:
    game = entry["game_serial"] or entry["game"].casefold()
    if entry.get("pcsx2_identifier_explicit"):
        replacement = "\0".join((
            entry["pcsx2_identifier"].casefold(),
            entry["file_name"].casefold(),
        ))
        return game, "pcsx2", replacement
    digest = entry["sha256"]
    if digest:
        return game, "sha256", digest
    return game, "path", os.path.normcase(os.path.normpath(entry["path"])).casefold()


def _game_label(entry: dict[str, Any]) -> str:
    game, serial = entry["game"], entry["game_serial"]
    return f"{game} ({serial})" if serial and serial not in game else game


def _game_identity(entry: dict[str, Any]) -> tuple[str, str]:
    return ("serial", entry["game_serial"]) if entry["game_serial"] else ("name", entry["game"])


def _suggest_game_title(
    serial: str | None, folder: str | Path, catalog_titles: dict[str, str]
) -> str | None:
    if not serial:
        return None
    return (catalog_titles.get(serial) or known_title(serial)
            or title_from_serial_folder(folder) or serial)


def _load_serial_title_mapping(path: str | Path) -> dict[str, str]:
    """Read and validate a complete serial/title CSV before returning it."""
    titles: dict[str, str] = {}
    with open(path, encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        header = next(reader, None)
        if not header or [field.strip().casefold() for field in header] != ["serial", "title"]:
            raise ValueError("CSV must have the headers serial,title.")
        for row in reader:
            if len(row) != 2:
                raise ValueError(f"Line {reader.line_num}: expected a serial and title.")
            serial = normalize_serial(row[0])
            title = row[1].strip()
            if not serial:
                raise ValueError(f"Line {reader.line_num}: invalid serial {row[0]!r}.")
            if not title:
                raise ValueError(f"Line {reader.line_num}: title must not be blank.")
            if serial in titles and titles[serial].casefold() != title.casefold():
                raise ValueError(f"Line {reader.line_num}: conflicting titles for {serial}.")
            titles.setdefault(serial, title)
    return titles


def _title_mapping_config_path() -> Path:
    """Choose a per-user configuration location without depending on the cwd."""
    if sys.platform == "win32":
        configured = os.environ.get("LOCALAPPDATA", "")
        base = (Path(configured) if configured and Path(configured).is_absolute()
                else Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        configured = os.environ.get("XDG_CONFIG_HOME", "")
        base = (Path(configured) if configured and Path(configured).is_absolute()
                else Path.home() / ".config")
    return base / "PS2-Texture-Database" / "title-mapping.json"


def _validate_saved_title_mapping(data: Any) -> dict[str, str]:
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("Invalid title mapping configuration.")
    titles = data.get("titles")
    if not isinstance(titles, dict):
        raise ValueError("Invalid title mapping configuration.")
    validated = {}
    for serial, title in titles.items():
        if (not isinstance(serial, str) or normalize_serial(serial) != serial
                or not isinstance(title, str) or not title.strip() or title != title.strip()):
            raise ValueError("Invalid title mapping configuration.")
        validated[serial] = title
    return validated


def _read_saved_title_mapping() -> dict[str, str]:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate configuration key.")
            result[key] = value
        return result

    try:
        with _title_mapping_config_path().open(encoding="utf-8") as stream:
            return _validate_saved_title_mapping(json.load(stream, object_pairs_hook=unique_object))
    except (OSError, UnicodeError, ValueError, RecursionError, RuntimeError):
        return {}


def _save_title_mapping(titles: dict[str, str]) -> None:
    data = {"version": 1, "titles": titles}
    _validate_saved_title_mapping(data)
    path = _title_mapping_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".title-mapping-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _appearance_config_path() -> Path:
    return _title_mapping_config_path().with_name("appearance.json")


def _workspace_preferences_path() -> Path:
    return _appearance_config_path().with_name("workspace-preferences.json")


def _read_workspace_preferences() -> dict[str, Any]:
    try:
        payload = json.loads(_workspace_preferences_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return {}
    preferences: dict[str, Any] = {}
    if type(payload.get("sidebar_visible")) is bool:
        preferences["sidebar_visible"] = payload["sidebar_visible"]
    if type(payload.get("inspector_visible")) is bool:
        preferences["inspector_visible"] = payload["inspector_visible"]
    if type(payload.get("entity_results_visible")) is bool:
        preferences["entity_results_visible"] = payload["entity_results_visible"]
    if type(payload.get("texture_filters_visible")) is bool:
        preferences["texture_filters_visible"] = payload["texture_filters_visible"]
    if type(payload.get("toolbar_options_visible")) is bool:
        preferences["toolbar_options_visible"] = payload["toolbar_options_visible"]
    if type(payload.get("show_gallery_metadata")) is bool:
        preferences["show_gallery_metadata"] = payload["show_gallery_metadata"]
    if payload.get("view_mode") in {"gallery", "table"}:
        preferences["view_mode"] = payload["view_mode"]
    if type(payload.get("thumbnail_size")) is int:
        preferences["thumbnail_size"] = min(320, max(96, payload["thumbnail_size"]))
    geometry = payload.get("window_geometry")
    if (
        isinstance(geometry, str)
        and len(geometry) <= 64
        and re.fullmatch(r"\d{3,5}x\d{3,5}[+-]\d{1,5}[+-]\d{1,5}", geometry)
    ):
        preferences["window_geometry"] = geometry
    for key in ("sidebar_width", "inspector_width", "entity_results_width"):
        value = payload.get(key)
        minimum = 180 if key == "entity_results_width" else 120
        if type(value) is int and minimum <= value <= 900:
            preferences[key] = value
    inspector_tab = payload.get("inspector_tab")
    if inspector_tab in {"Details", "Edit", "Versions", "Advanced"}:
        preferences["inspector_tab"] = inspector_tab
    recent_games = payload.get("recent_games")
    if isinstance(recent_games, list):
        preferences["recent_games"] = [
            {"id": item["id"], "title": item["title"], "serial": item["serial"]}
            for item in recent_games[:5]
            if isinstance(item, dict)
            and all(isinstance(item.get(key), str) for key in ("id", "title", "serial"))
            and all("\x00" not in item[key] for key in ("id", "title", "serial"))
        ]
    raw_folder_rules = payload.get("folder_classification_rules")
    if isinstance(raw_folder_rules, list):
        rules = []
        seen = set()
        for rule in raw_folder_rules[:100]:
            if not isinstance(rule, dict):
                continue
            name = rule.get("name")
            source_kind = rule.get("source_kind")
            if (
                not isinstance(name, str) or not name.strip()
                or len(name) > 120 or any(char in name for char in "/\\\x00")
                or source_kind not in {"dump", "replacement"}
            ):
                continue
            normalized = normalize_folder_component(name)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            rules.append({"name": name.strip(), "source_kind": source_kind})
        preferences["folder_classification_rules"] = rules
    raw_semantic_rules = payload.get("semantic_folder_rules")
    if isinstance(raw_semantic_rules, list):
        rules = []
        seen = set()
        for rule in raw_semantic_rules[:100]:
            if not isinstance(rule, dict):
                continue
            name, category_id = rule.get("name"), rule.get("category_id")
            if (
                not isinstance(name, str) or not name.strip() or len(name) > 120
                or any(char in name for char in "/\\\x00")
                or not isinstance(category_id, str) or not category_id
                or len(category_id) > 128 or "\x00" in category_id
            ):
                continue
            normalized = normalize_folder_component(name)
            if not normalized:
                continue
            aliases = rule.get("aliases", [])
            if not isinstance(aliases, list):
                if "aliases" in rule:
                    continue
                aliases = []
            clean_aliases = []
            alias_seen = {normalized}
            for alias in aliases[:20]:
                if (
                    not isinstance(alias, str) or not alias.strip()
                    or len(alias) > 120 or any(char in alias for char in "/\\\x00")
                ):
                    continue
                alias_key = normalize_folder_component(alias)
                if alias_key and alias_key not in alias_seen:
                    alias_seen.add(alias_key)
                    clean_aliases.append(alias.strip())
            parent = rule.get("parent")
            if (
                "parent" in rule and (
                    not isinstance(parent, str) or not parent.strip() or len(parent) > 120
                    or any(char in parent for char in "/\\\x00")
                )
            ):
                continue
            ancestors = rule.get("ancestors", [])
            if not isinstance(ancestors, list):
                if "ancestors" in rule:
                    continue
                ancestors = []
            clean_ancestors = []
            for ancestor in ancestors[:20]:
                if (
                    isinstance(ancestor, str) and ancestor.strip()
                    and len(ancestor) <= 120
                    and not any(char in ancestor for char in "/\\\x00")
                    and normalize_folder_component(ancestor)
                    not in {normalize_folder_component(item) for item in clean_ancestors}
                ):
                    clean_ancestors.append(ancestor.strip())
            pattern = rule.get("path_pattern", [])
            if isinstance(pattern, str):
                pattern = pattern.split("/")
            if not isinstance(pattern, list):
                pattern = []
            clean_pattern = []
            if len(pattern) > 32 or any(
                not isinstance(part, str) or not part.strip()
                or (part not in ("*", "**") and
                    (len(part) > 120 or any(char in part for char in "/\\\x00")))
                for part in pattern
            ):
                if "path_pattern" in rule:
                    continue
                pattern = []
            for part in pattern:
                clean_pattern.append(
                    part if part in ("*", "**") else part.strip()
                )
            game_serial = rule.get("game_serial")
            if "game_serial" in rule:
                if not isinstance(game_serial, str):
                    continue
                game_serial = normalize_serial(game_serial)
                if game_serial is None:
                    continue
            release_id = rule.get("release_id")
            if "release_id" in rule and (
                not isinstance(release_id, str) or not release_id.strip()
                or len(release_id) > 512 or "\x00" in release_id
            ):
                continue
            signature = (
                normalized, category_id,
                tuple(normalize_folder_component(item) for item in clean_aliases),
                normalize_folder_component(parent) if parent else "",
                tuple(normalize_folder_component(item) for item in clean_ancestors),
                tuple(
                    part if part in ("*", "**") else normalize_folder_component(part)
                    for part in clean_pattern
                ),
                game_serial or "",
                release_id.strip() if isinstance(release_id, str) else "",
            )
            if signature in seen:
                continue
            seen.add(signature)
            rules.append({
                "name": name.strip(), "category_id": category_id,
                **({"aliases": clean_aliases} if clean_aliases else {}),
                **({"parent": parent.strip()} if parent else {}),
                **({"ancestors": clean_ancestors} if clean_ancestors else {}),
                **({"path_pattern": clean_pattern} if clean_pattern else {}),
                **({"game_serial": game_serial} if game_serial else {}),
                **({"release_id": release_id.strip()} if isinstance(release_id, str) else {}),
            })
        preferences["semantic_folder_rules"] = rules
    return preferences


def _write_workspace_preferences(preferences: dict[str, Any]) -> None:
    path = _workspace_preferences_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"version": 1, **preferences}, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _read_recovery_root_index(filename: str | Path) -> list[dict[str, str]]:
    try:
        payload = json.loads(Path(filename).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return []
    entries = payload.get("entries")
    if not isinstance(entries, list) or len(entries) > 256:
        return []
    result = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        root, database = entry.get("root"), entry.get("database")
        if (
            isinstance(root, str) and root and Path(root).is_absolute()
            and isinstance(database, str) and "\x00" not in database
        ):
            result.append({"root": root, "database": database})
    return result


def _write_recovery_root_index(
    filename: str | Path, entries: Iterable[dict[str, str]],
) -> None:
    path = Path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = []
    for entry in entries:
        root = str(Path(entry["root"]).expanduser().resolve())
        database = entry.get("database", "")
        normalized = [
            value for value in normalized
            if (value["root"], value["database"]) != (root, str(database))
        ]
        normalized.append({"root": root, "database": str(database)})
    if len(normalized) > 256:
        normalized = normalized[-256:]
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"version": 1, "entries": normalized}, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _read_dark_mode() -> bool:
    try:
        with _appearance_config_path().open(encoding="utf-8") as stream:
            data = json.load(stream)
        if (isinstance(data, dict) and type(data.get("version")) is int
                and data["version"] == 1 and type(data.get("dark_mode")) is bool):
            return data["dark_mode"]
    except (OSError, UnicodeError, ValueError, RecursionError, RuntimeError):
        pass
    return False


def _save_dark_mode(dark: bool) -> None:
    path = _appearance_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".appearance-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump({"version": 1, "dark_mode": dark}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _combine_metadata(
    current: dict[str, Any], incoming: dict[str, Any], combine_descriptions: bool = True
) -> None:
    if not current["game_serial"]:
        current["game_serial"] = incoming["game_serial"]
    if current["game"] in ("Unassigned", current["game_serial"]) and incoming["game"] not in (
        "Unassigned", incoming["game_serial"]
    ):
        current["game"] = incoming["game"]
    if not current["source_kind"]:
        current["source_kind"] = incoming["source_kind"]
    current["tags"] = list(dict.fromkeys(current["tags"] + incoming["tags"]))
    if combine_descriptions:
        descriptions = current["description"].split(" | ") if current["description"] else []
        if incoming["description"] and incoming["description"] not in descriptions:
            descriptions.append(incoming["description"])
        current["description"] = " | ".join(descriptions)
    elif not current["description"]:
        current["description"] = incoming["description"]
    if not current["folder"]:
        current["folder"] = incoming["folder"]
    for field in ("width", "height", "file_size"):
        if current[field] in (None, "", 0):
            current[field] = incoming[field]
    if current["alpha"] is None:
        current["alpha"] = incoming["alpha"]
    current_behavior = current["alpha_behavior"]
    incoming_behavior = incoming["alpha_behavior"]
    unknown_behavior = ALPHA_BEHAVIOR_OPTIONS[0]
    if current_behavior == unknown_behavior:
        current["alpha_behavior"] = incoming_behavior
    elif incoming_behavior != unknown_behavior and incoming_behavior != current_behavior:
        reports = list(dict.fromkeys(
            note for note in current["alpha_notes"].splitlines() if note.strip()
        ))
        for behavior in (current_behavior, incoming_behavior):
            if behavior == "Conflicting reports":
                continue
            report = f"Merged report: {behavior}"
            if report not in reports:
                reports.append(report)
        current["alpha_behavior"] = "Conflicting reports"
        current["alpha_notes"] = "\n".join(reports)
    if incoming["alpha_notes"]:
        notes = current["alpha_notes"].splitlines()
        for note in incoming["alpha_notes"].splitlines():
            if note not in notes:
                notes.append(note)
        current["alpha_notes"] = "\n".join(notes)
    if not current["sha256"]:
        current["sha256"] = incoming["sha256"]


def _guess_description(path: Path, root: Path) -> str:
    parent = path.parent.relative_to(root)
    labels = [part.replace("_", " ").replace("-", " ") for part in parent.parts]
    labels.append(path.stem.replace("_", " ").replace("-", " "))
    return " / ".join(part for part in labels if part and part != ".")


def sort_textures(
    entries: Iterable[dict[str, Any]], column: str, descending: bool = False
) -> list[dict[str, Any]]:
    fields = {
        "game": ("game",),
        "file": ("file_name",),
        "folder": ("folder",),
        "file_status": ("path",),
        "size": ("width", "height"),
        "alpha": ("alpha",),
    }
    if column not in fields:
        raise ValueError(f"Unknown texture sort column: {column}")

    def value(entry: dict[str, Any]) -> Any:
        if column == "file_status":
            return TextureCatalog.file_available(entry)
        parts = tuple(entry[field] for field in fields[column])
        if column == "alpha":
            return None if parts[0] is None else parts[0]
        if column == "size":
            return None if any(part is None for part in parts) else parts
        return parts[0].casefold()

    known: list[tuple[Any, dict[str, Any]]] = []
    unknown: list[dict[str, Any]] = []
    for entry in entries:
        item_value = value(entry)
        if item_value is None or item_value == "":
            unknown.append(entry)
        else:
            known.append((item_value, entry))
    known.sort(key=lambda item: item[0], reverse=descending)
    return [entry for _, entry in known] + unknown


def paginate_textures(
    entries: Iterable[dict[str, Any]], page: int, page_size: int
) -> tuple[list[dict[str, Any]], int]:
    if page_size < 1:
        raise ValueError("Page size must be at least one.")
    if page < 1:
        raise ValueError("Page number must be at least one.")
    rows = list(entries)
    page_count = (len(rows) + page_size - 1) // page_size
    if page > page_count:
        return [], page_count
    start = (page - 1) * page_size
    return rows[start:start + page_size], page_count


def _scan_skip_summary(
    reasons: dict[str, int] | Counter[str] | None,
    integration_skipped: int = 0,
) -> str:
    labels = (
        ("replacement_excluded", "replacement folders excluded"),
        ("dumps_only", "excluded by Dumps only"),
        ("unreadable", "unreadable files"),
        ("invalid", "invalid files"),
        ("duplicate", "already in catalog"),
    )
    summary = [
        f"{label}: {reasons[key]:,}"
        for key, label in labels
        if reasons and reasons.get(key, 0)
    ]
    if integration_skipped:
        summary.append(f"catalog integration skips: {integration_skipped:,}")
    return "; ".join(summary) if summary else "none"


class TextureCatalog:
    """In-memory database with import, export, scanning, and deduplicating merge."""

    def __init__(
        self, textures: Iterable[dict[str, Any]] = (), folders: Iterable[str] = ()
    ) -> None:
        self.textures = [_clean_entry(row) for row in textures]
        folder_names = {str(folder).strip().strip("/\\") for folder in folders if str(folder).strip()}
        folder_names.update(entry["folder"] for entry in self.textures if entry["folder"])
        self.folders = sorted(folder_names, key=str.casefold)
        self._reindex()
        self._dirty = False

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    def mark_dirty(self) -> None:
        self._dirty = True

    def mark_saved(self) -> None:
        self._dirty = False

    def _reindex(self, prefer_available_for_serial: str | None = None) -> None:
        index: dict[tuple[str, str, str], dict[str, Any]] = {}
        unique: list[dict[str, Any]] = []
        used_ids: set[str] = set()
        for entry in self.textures:
            key = _entry_key(entry)
            existing = index.get(key)
            if existing is None:
                while entry["id"] in used_ids:
                    entry["id"] = str(uuid.uuid4())
                used_ids.add(entry["id"])
                index[key] = entry
                unique.append(entry)
            else:
                source = None
                if prefer_available_for_serial and entry["game_serial"] == prefer_available_for_serial:
                    source = existing
                    if not self.file_available(existing) and self.file_available(entry):
                        source = entry
                    source = {field: source[field] for field in ("path", "file_name", "source_kind")}
                _combine_metadata(existing, entry)
                if source is not None:
                    existing.update(source)
        self.textures = unique
        self._index = index

    @classmethod
    def load(cls, filename: str | Path) -> "TextureCatalog":
        path = Path(filename)
        if path.suffix.lower() in (".ps2tdb", ".sqlite", ".db"):
            with SQLiteCatalog(path) as database:
                return cls(database._export_rows(), database.folders())
        if path.suffix.lower() == ".json":
            with path.open(encoding="utf-8") as stream:
                data = json.load(stream)
            if isinstance(data, list):
                return cls(data)
            if not isinstance(data, dict):
                raise ValueError("Database JSON must contain a catalog object or texture list.")
            if data.get("schema_version", 1) != 1:
                raise ValueError(f"Unsupported database schema version: {data.get('schema_version')}")
            textures = data.get("textures", [])
            folders = data.get("folders", [])
            if not isinstance(textures, list) or not isinstance(folders, list):
                raise ValueError("Database textures and folders must be lists.")
            return cls(textures, folders)

        with path.open(newline="", encoding="utf-8-sig") as stream:
            dialect = csv.excel_tab if path.suffix.lower() == ".txt" else csv.excel
            reader = csv.DictReader(stream, dialect=dialect)
            if not reader.fieldnames or "record_type" not in reader.fieldnames:
                raise ValueError("CSV/TXT database must have a record_type header.")
            textures: list[dict[str, Any]] = []
            folders: list[str] = []
            for row in reader:
                if row.get("record_type") == "folder":
                    if row.get("folder"):
                        folders.append(row["folder"])
                elif row.get("record_type") == "texture":
                    row["tags"] = row.get("tags", "")
                    for field in ("transparency", "palette", "metadata", "related"):
                        if row.get(field):
                            row[field] = json.loads(row[field])
                    textures.append(row)
        return cls(textures, folders)

    def save(self, filename: str | Path) -> None:
        destination = Path(filename)
        path = destination.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        if destination.suffix.lower() in (".ps2tdb", ".sqlite", ".db"):
            temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                with SQLiteCatalog(temporary) as database:
                    database.import_records(self.textures, self.folders)
                os.replace(temporary, path)
                try:
                    directory_fd = os.open(path.parent, os.O_RDONLY)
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
            self.mark_saved()
            return
        _, labels = self._game_groups()
        group_labels = {identity: label for label, identity in labels.items()}
        textures = sorted(
            self.textures,
            key=lambda entry: (
                group_labels[_game_identity(entry)].casefold(),
                _game_identity(entry), entry["folder"].casefold(),
                entry["file_name"].casefold(), entry["path"].casefold(), entry["id"],
            ),
        )
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", newline="", encoding="utf-8", dir=path.parent,
                prefix=".catalog-", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                if destination.suffix.lower() == ".json":
                    data = {
                        "schema_version": 1,
                        "folders": self.folders,
                        "textures": textures,
                    }
                    json.dump(data, stream, indent=2, ensure_ascii=False)
                    stream.write("\n")
                else:
                    dialect = csv.excel_tab if destination.suffix.lower() == ".txt" else csv.excel
                    writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, dialect=dialect)
                    writer.writeheader()
                    for folder in self.folders:
                        writer.writerow({"record_type": "folder", "folder": folder})
                    for entry in textures:
                        row = dict(entry)
                        row["record_type"] = "texture"
                        row["tags"] = "; ".join(entry["tags"])
                        for field in ("transparency", "palette", "metadata", "related"):
                            row[field] = json.dumps(entry[field], ensure_ascii=False)
                        writer.writerow(row)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self.mark_saved()

    def add_folder(self, name: str) -> bool:
        folder = name.strip().strip("/\\")
        if not folder or folder in self.folders:
            return False
        self.folders.append(folder)
        self.folders.sort(key=str.casefold)
        self.mark_dirty()
        return True

    def assign_folder(self, texture_id: str, folder: str) -> bool:
        entry = next((row for row in self.textures if row["id"] == texture_id), None)
        if entry is None:
            return False
        folder = folder.strip().strip("/\\")
        if entry["folder"] == folder:
            return False
        if folder:
            self.add_folder(folder)
        entry["folder"] = folder
        self.mark_dirty()
        return True

    def add(self, raw: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        entry = _clean_entry(raw)
        if not entry["path"]:
            raise ValueError("A texture path is required.")
        if entry["folder"]:
            self.add_folder(entry["folder"])
        key = _entry_key(entry)
        existing = self._index.get(key)
        if existing is not None:
            previous = existing.copy()
            _combine_metadata(existing, entry, combine_descriptions=False)
            if existing != previous:
                self.mark_dirty()
            return existing, False
        self.textures.append(entry)
        self._index[key] = entry
        self.mark_dirty()
        return entry, True

    def remove(self, texture_id: str) -> bool:
        entry = next((row for row in self.textures if row["id"] == texture_id), None)
        if entry is None:
            return False
        self.textures.remove(entry)
        self._reindex()
        self.mark_dirty()
        return True

    def relink(self, texture_id: str, filename: str | Path) -> dict[str, Any]:
        path = Path(filename).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"Texture file does not exist: {path}")
        entry = next((row for row in self.textures if row["id"] == texture_id), None)
        if entry is None:
            raise ValueError("The selected texture is no longer in this catalog.")
        stat = path.stat()
        entry.update({
            "path": str(path),
            "file_name": path.name,
            "source_kind": classify_folder(path.parent) or "",
            "file_size": stat.st_size,
            "sha256": _file_sha256(path),
            **image_metadata(path),
        })
        duplicate = next(
            (row for row in self.textures
             if row is not entry and _entry_key(row) == _entry_key(entry)),
            None,
        )
        if duplicate:
            _combine_metadata(duplicate, entry)
            self.textures.remove(entry)
            entry = duplicate
        self._reindex()
        self.mark_dirty()
        return entry

    @staticmethod
    def file_available(entry: dict[str, Any]) -> bool:
        return bool(entry["path"] and Path(entry["path"]).is_file())

    def serial_title_suggestions(self) -> dict[str, str]:
        """Snapshot unambiguous human titles from explicitly assigned serials."""
        titles: dict[str, dict[str, str]] = {}
        for entry in self.textures:
            serial = normalize_serial(entry["game_serial"])
            title = entry["game"].strip()
            if not serial or not title or title.casefold() == "unassigned" or normalize_serial(title):
                continue
            titles.setdefault(serial, {}).setdefault(title.casefold(), title)
        return {
            serial: next(iter(names.values()))
            for serial, names in titles.items() if len(names) == 1
        }

    @staticmethod
    def scan_path_entry(
        filename: str | Path,
        root: str | Path,
        game: str,
        *,
        title_suggestions: dict[str, str] | None = None,
        source_kind: str | None = None,
        folder_rules: tuple[dict[str, str], ...] | list[dict[str, str]] = (),
        scan_cache_lookup: Callable[[Path, os.stat_result], dict[str, Any] | None] | None = None,
        force_rescan: bool = False,
    ) -> dict[str, Any]:
        """Create one scan record for a stable local texture file."""
        root_path = Path(root).expanduser().resolve()
        path = Path(filename).expanduser()
        try:
            path = path.resolve(strict=True)
            path.relative_to(root_path)
        except (OSError, ValueError) as error:
            raise ValueError("The scanned file is outside its selected directory.") from error
        if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            raise ValueError("The selected file is not a supported texture image.")
        if Path(filename).is_symlink():
            raise ValueError("Symbolic-link texture files are not scanned.")
        catalog_titles = dict(title_suggestions or {})
        before = path.stat()
        cached = None
        if scan_cache_lookup is not None and not force_rescan:
            try:
                cached = scan_cache_lookup(path, before)
            except (OSError, sqlite3.Error, ValueError):
                cached = None
        if cached is not None:
            metadata = {
                "width": cached.get("width"),
                "height": cached.get("height"),
                "alpha": None if cached.get("alpha") is None else bool(cached["alpha"]),
            }
            digest = str(cached.get("file_sha256") or "")
        else:
            metadata = image_metadata(path)
            digest = _file_sha256(path)
        stat = path.stat()
        if (
            before.st_size, before.st_mtime_ns, before.st_ctime_ns,
            getattr(before, "st_ino", 0),
        ) != (
            stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
            getattr(stat, "st_ino", 0),
        ):
            raise OSError("The texture is still being written.")
        folder = path.parent.relative_to(root_path).as_posix()
        path_serials = extract_serials(str(path.parent))
        selected_serial = extract_serial(game)
        serial = extract_serial(path.parent)
        identity_conflict = len(path_serials) > 1 or bool(
            serial and selected_serial and serial != selected_serial
        )
        if not identity_conflict:
            serial = serial or selected_serial
        texture_game = (
            (_suggest_game_title(serial, path.parent, catalog_titles) or "Unassigned")
            if game == AUTO_DETECT_GAME else game
        )
        entry = _clean_entry({
            "game": texture_game,
            "game_serial": serial or "",
            "source_kind": source_kind or classify_folder(path.parent, folder_rules) or "",
            "path": str(path),
            "file_name": path.name,
            "description": _guess_description(path, root_path),
            "tags": [],
            "metadata": {"description_origin": "folder_filename_suggestion"},
            "folder": "" if folder == "." else folder,
            **metadata,
            "file_size": stat.st_size,
            "sha256": digest,
            "file_sha256": digest,
            "decoded_pixel_hash": cached.get("decoded_pixel_hash", "") if cached else "",
            "rgb_hash": cached.get("rgb_hash", "") if cached else "",
            "alpha_hash": cached.get("alpha_hash", "") if cached else "",
            "perceptual_hash": cached.get("perceptual_hash", "") if cached else "",
            "image_format": (
                cached.get("image_format") or path.suffix.lstrip(".")
                if cached else path.suffix.lstrip(".")
            ),
            "transparency": cached.get("transparency") if cached else None,
            "palette": cached.get("palette") if cached else None,
            "mipmap_count": cached.get("mipmap_count") if cached else None,
        })
        entry.update({
            "file_mtime_ns": stat.st_mtime_ns,
            "file_ctime_ns": stat.st_ctime_ns,
            "file_inode": getattr(stat, "st_ino", None),
        })
        entry["scan_identity_conflict"] = identity_conflict
        return entry

    @staticmethod
    def scan_entries(
        root: str | Path, game: str, include_replacements: bool = False,
        title_suggestions: dict[str, str] | None = None,
        dumps_only: bool = False, progress_callback: Any | None = None,
        cancel_event: Any | None = None, skipped: list[int] | None = None,
        folder_rules: tuple[dict[str, str], ...] | list[dict[str, str]] = (),
        scan_cache_lookup: Callable[[Path, os.stat_result], dict[str, Any] | None] | None = None,
        force_rescan: bool = False,
        skipped_reasons: dict[str, int] | Counter[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        root_path = Path(root).expanduser().resolve()
        if not root_path.is_dir():
            raise ValueError(f"Folder does not exist: {root_path}")
        catalog_titles = dict(title_suggestions or {})
        skipped = skipped if skipped is not None else [0]

        def record_skip(reason: str) -> None:
            skipped[0] += 1
            if skipped_reasons is not None:
                skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1

        processed = 0
        for path in root_path.rglob("*"):
            if cancel_event is not None and cancel_event.is_set():
                break
            if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            processed += 1
            if progress_callback is not None:
                progress_callback(processed)
            try:
                source_kind = classify_folder(path.parent, folder_rules) or ""
                if dumps_only and source_kind != "dump":
                    record_skip("dumps_only")
                    continue
                if source_kind == "replacement" and not include_replacements:
                    record_skip("replacement_excluded")
                    continue
                yield TextureCatalog.scan_path_entry(
                    path, root_path, game, title_suggestions=catalog_titles,
                    source_kind=source_kind, folder_rules=folder_rules,
                    scan_cache_lookup=scan_cache_lookup,
                    force_rescan=force_rescan,
                )
            except OSError:
                record_skip("unreadable")
            except ValueError:
                record_skip("invalid")

    def scan(
        self, root: str | Path, game: str, include_replacements: bool = False,
        title_suggestions: dict[str, str] | None = None,
        dumps_only: bool = False,
        progress_callback: Any | None = None,
        cancel_event: Any | None = None,
        folder_rules: tuple[dict[str, str], ...] | list[dict[str, str]] = (),
        scan_cache_lookup: Callable[[Path, os.stat_result], dict[str, Any] | None] | None = None,
        force_rescan: bool = False,
        skipped_reasons: dict[str, int] | Counter[str] | None = None,
    ) -> tuple[int, int]:
        catalog_titles = (self.serial_title_suggestions() if title_suggestions is None
                          else title_suggestions)
        skipped = [0]
        added = 0
        for entry in self.scan_entries(
            root, game, include_replacements, catalog_titles, dumps_only,
            progress_callback, cancel_event, skipped, folder_rules,
            scan_cache_lookup, force_rescan, skipped_reasons,
        ):
            _, was_added = self.add(entry)
            added += int(was_added)
            if not was_added:
                skipped[0] += 1
                if skipped_reasons is not None:
                    skipped_reasons["duplicate"] = (
                        skipped_reasons.get("duplicate", 0) + 1
                    )
        return added, skipped[0]

    def merge(self, other: "TextureCatalog") -> tuple[int, int]:
        self._reindex()
        previous_folders = self.folders.copy()
        self.folders = sorted(set(self.folders).union(other.folders), key=str.casefold)
        if self.folders != previous_folders:
            self.mark_dirty()
        added = merged = 0
        used_ids = {entry["id"] for entry in self.textures}
        for incoming in other.textures:
            key = _entry_key(incoming)
            current = self._index.get(key)
            if current is None:
                current = _clean_entry(incoming)
                while current["id"] in used_ids:
                    current["id"] = str(uuid.uuid4())
                used_ids.add(current["id"])
                self.textures.append(current)
                self._index[key] = current
                added += 1
                self.mark_dirty()
                continue
            previous = current.copy()
            _combine_metadata(current, incoming)
            if current != previous:
                self.mark_dirty()
            merged += 1
        return added, merged

    def compare(self, other: "TextureCatalog") -> dict[str, Any]:
        """Summarize additions and metadata differences without changing either catalog."""
        current_by_key = {_entry_key(entry): entry for entry in self.textures}
        new_textures: list[dict[str, str]] = []
        differences: list[dict[str, Any]] = []
        shared = 0
        fields = (
            ("description", "description"),
            ("game", "game name"),
            ("game_serial", "game serial"),
            ("source_kind", "source folder type"),
            ("tags", "tags"),
            ("folder", "folder"),
            ("width", "width"),
            ("height", "height"),
            ("alpha", "alpha channel"),
            ("alpha_behavior", "in-game alpha behavior"),
            ("alpha_notes", "alpha notes"),
        )
        for incoming in other.textures:
            current = current_by_key.get(_entry_key(incoming))
            if current is None:
                new_textures.append({
                    "game": incoming["game"],
                    "file_name": incoming["file_name"],
                })
                continue
            shared += 1
            changed = [(field, label) for field, label in fields
                       if current[field] != incoming[field]]
            changed_fields = [label for _, label in changed]
            if changed_fields:
                differences.append({
                    "game": incoming["game"],
                    "file_name": incoming["file_name"],
                    "fields": changed_fields,
                    "current_game": current["game"],
                    "incoming_game": incoming["game"],
                    "game_serial": incoming["game_serial"] or current["game_serial"],
                    "field_values": {
                        label: {
                            "current": current[field][:] if isinstance(current[field], list)
                            else current[field],
                            "selected": incoming[field][:] if isinstance(incoming[field], list)
                            else incoming[field],
                        }
                        for field, label in changed
                    },
                })
        return {
            "new_count": len(new_textures),
            "shared_count": shared,
            "different_count": len(differences),
            "new_textures": new_textures,
            "differences": differences,
        }

    def search(
        self,
        query: str = "",
        game: str = "All games",
        folder: str = "All folders",
        dimensions: str = "All dimensions",
        missing_serial_only: bool = False,
    ) -> list[dict[str, Any]]:
        words = query.casefold().split()
        groups, labels = self._game_groups()
        selected = self._resolve_games(game, groups, labels) if game != "All games" else set()
        remaining_words = {}
        if words:
            for identity, entries in groups.items():
                names = " ".join({entry["game"].casefold() for entry in entries})
                remaining_words[identity] = tuple(word for word in words if word not in names)

        def dimension_matches(entry: dict[str, Any]) -> bool:
            width, height = entry["width"], entry["height"]
            if dimensions == "All dimensions":
                return True
            if dimensions == "Unknown":
                return not width or not height
            if not width or not height:
                return False
            if dimensions == "Square":
                return width == height
            if dimensions == "Landscape":
                return width > height
            if dimensions == "Portrait":
                return height > width
            raise ValueError(f"Unknown dimension filter: {dimensions}")

        def words_match(entry: dict[str, Any]) -> bool:
            remaining = remaining_words.get(_game_identity(entry), ())
            if not remaining:
                return True
            fields = " ".join(
                [entry["game_serial"], entry["source_kind"], entry["file_name"],
                 entry["path"], entry["description"], " ".join(entry["tags"]),
                 entry["folder"], entry["alpha_behavior"], entry["alpha_notes"], entry["sha256"]]
            ).casefold()
            return all(word in fields for word in remaining)

        return [
            entry for entry in self.textures
            if (game == "All games" or _game_identity(entry) in selected)
            and (not missing_serial_only or not entry["game_serial"])
            and (folder == "All folders" or
                 (not entry["folder"] if folder == UNFILED_LABEL else entry["folder"] == folder))
            and dimension_matches(entry)
            and words_match(entry)
        ]

    def _game_groups(self) -> tuple[dict, dict]:
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for entry in self.textures:
            groups.setdefault(_game_identity(entry), []).append(entry)

        labels: dict[str, tuple[str, str]] = {}
        used = {"All games"}
        # Preserve serial-less names when a serial label would otherwise collide.
        for identity in sorted(groups):
            kind, value = identity
            entries = groups[identity]
            if kind == "name":
                label = value
            else:
                preferred = min(
                    (entry["game"] for entry in entries),
                    key=lambda name: (
                        name.casefold() in ("unassigned", value.casefold()),
                        name.casefold(), name,
                    ),
                )
                label = _game_label({"game": preferred, "game_serial": value})
            candidate = label
            suffix = "no serial" if kind == "name" else value
            number = 1
            while candidate in used:
                candidate = f"{label} [{suffix}]" if number == 1 else f"{label} [{suffix} {number}]"
                number += 1
            used.add(candidate)
            labels[candidate] = identity
        return groups, labels

    def game_options(self) -> list[str]:
        """Return unique selector labels for the catalog's game identities."""
        _, labels = self._game_groups()
        return sorted(labels, key=lambda label: (label.casefold(), label))

    def serial_assignment_count(self, game: str) -> int:
        """Validate a selector label and count its serial-less records."""
        groups, labels = self._game_groups()
        identity = labels.get(game)
        if game == "All games" or identity is None:
            raise ValueError("Choose a specific game from the Game selector.")
        if identity[0] != "name":
            raise ValueError("The selected game already has a serial.")
        return len(groups[identity])

    def serial_group(self, game: str) -> tuple[str, list[dict[str, Any]]]:
        """Return the serial and records for one selected serial-bearing group."""
        groups, labels = self._game_groups()
        identity = labels.get(game)
        if game == "All games" or identity is None or identity[0] != "serial":
            raise ValueError("Choose a specific game with a serial from the Game selector.")
        return identity[1], groups[identity]

    def rename_serial_group(self, game: str, title: str) -> int:
        """Rename records for one serial without merging or changing their identity."""
        _, entries = self.serial_group(game)
        title = title.strip() if isinstance(title, str) else ""
        if not title:
            raise ValueError("Enter a non-empty game title.")
        changed = [entry for entry in entries if entry["game"] != title]
        for entry in changed:
            entry["game"] = title
        if changed:
            self.mark_dirty()
        return len(changed)

    def assign_game_serial(self, game: str, serial: str) -> int:
        """Assign a serial to one selected serial-less group and combine duplicates.

        Invalid labels and serials raise ValueError without modifying the catalog.
        Returns the number of records assigned before deduplication.
        """
        count = self.serial_assignment_count(game)
        normalized = normalize_serial(serial) if isinstance(serial, str) else None
        if not normalized:
            raise ValueError("Enter a valid game serial such as SLUS-12345.")
        _, labels = self._game_groups()
        identity = labels[game]
        for entry in self.textures:
            if _game_identity(entry) == identity:
                entry["game_serial"] = normalized
        self._reindex(prefer_available_for_serial=normalized)
        self.mark_dirty()
        return count

    @staticmethod
    def _resolve_games(game: str, groups: dict, labels: dict) -> set[tuple[str, str]]:
        if game in labels:
            return {labels[game]}
        # Accept historical per-record labels and exact names as API aliases.
        matches = {
            identity for identity, entries in groups.items()
            if any(_game_label(entry) == game for entry in entries)
        }
        return matches or {
            identity for identity, entries in groups.items()
            if any(entry["game"] == game for entry in entries)
        }

    def for_game(self, game: str) -> "TextureCatalog":
        if not game or game == "All games":
            raise ValueError("Choose a specific game to export.")
        groups, labels = self._game_groups()
        matches = self._resolve_games(game, groups, labels)
        if len(matches) > 1:
            raise ValueError("Multiple game serials share this name. Choose a specific game in the Game selector.")
        textures = [entry.copy() for entry in self.textures if _game_identity(entry) in matches]
        if not textures:
            raise ValueError(f'No textures are cataloged for "{game}".')
        referenced_folders = [entry["folder"] for entry in textures if entry["folder"]]
        folders = [
            folder for folder in self.folders
            if any(parent == folder or parent.startswith(folder + "/") for parent in referenced_folders)
        ]
        return TextureCatalog(textures, folders)


def readable_report(textures: Iterable[dict[str, Any]]) -> str:
    """Render a read-only report without changing the catalog or source files."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entry in textures:
        game = str(entry.get("game") or "Unassigned")
        serial = str(entry.get("game_serial") or "")
        identity = _game_identity({
            "game": game, "game_serial": normalize_serial(serial) or serial,
        })
        groups.setdefault(identity, []).append(entry)

    def sort_text(value: str) -> tuple[str, str]:
        return value.casefold(), value

    def group_label(identity: tuple[str, str]) -> str:
        kind, value = identity
        if kind == "name":
            return f"{value} [no serial]"
        names = [str(entry.get("game") or "Unassigned") for entry in groups[identity]]
        preferred = min(names, key=lambda name: (
            name.casefold() in ("unassigned", value.casefold()), *sort_text(name),
        ))
        return f"{preferred} [serial: {value}]"

    lines = ["PS2 Texture Database", "=====================", ""]

    def field(label: str, value: Any) -> None:
        parts = str(value).splitlines() or [""]
        lines.append(f"    {label}: {parts[0]}")
        lines.extend(f"      {part}" for part in parts[1:])

    for identity in sorted(groups, key=lambda key: (*sort_text(group_label(key)), key)):
        lines.append(f"Game: {group_label(identity)}")
        folders: dict[str, list[dict[str, Any]]] = {}
        for entry in groups[identity]:
            folders.setdefault(str(entry.get("folder") or ""), []).append(entry)
        for folder in sorted(folders, key=lambda name: (bool(name), *sort_text(name))):
            lines.append(f'  Folder: "{folder}"' if folder else "  Folder: (Unfiled)")
            for entry in sorted(folders[folder], key=lambda row: (
                *sort_text(str(row.get("file_name") or "")),
                *sort_text(str(row.get("path") or "")),
                json.dumps(row, sort_keys=True, ensure_ascii=False, default=str),
            )):
                path = str(entry.get("path") or "")
                filename = str(entry.get("file_name") or re.split(r"[/\\]", path)[-1])
                lines.append(f'  - {filename or "(Unknown filename)"}')
                field("Game", entry.get("game") or "Unassigned")
                if entry.get("game_serial"):
                    field("Game serial", entry["game_serial"])
                field("PCSX2 filename stem", Path(filename).stem or "Unknown")
                if entry.get("sha256"):
                    field("SHA-256", entry["sha256"])
                if entry.get("source_kind"):
                    field("Source kind", entry["source_kind"])
                field("Path", path or "Unknown")
                width, height = entry.get("width"), entry.get("height")
                size = f'{width if width is not None else "?"}×{height if height is not None else "?"}'
                field("Dimensions", size if width is not None or height is not None else "Unknown")
                alpha = entry.get("alpha")
                field("Alpha channel", "yes" if alpha is True else "no" if alpha is False else "unknown")
                if entry.get("description"):
                    field("Description", entry["description"])
                if entry.get("tags"):
                    tags = entry["tags"]
                    field("Tags", tags if isinstance(tags, str) else ", ".join(map(str, tags)))
                if entry.get("alpha_behavior"):
                    field("In-game alpha behavior", entry["alpha_behavior"])
                if entry.get("alpha_notes"):
                    field("Alpha notes", entry["alpha_notes"])
                lines.append("")
    return "\n".join(lines) + "\n"


def _same_report_path(destination: str | Path, source: str | Path) -> bool:
    if os.path.normcase(os.path.realpath(destination)) == os.path.normcase(os.path.realpath(source)):
        return True
    try:
        return os.path.samefile(destination, source)
    except (FileNotFoundError, NotADirectoryError):
        return False


class TextureDatabaseApp:
    @property
    def catalog(self) -> TextureCatalog:
        return self._catalog

    @catalog.setter
    def catalog(self, value: TextureCatalog) -> None:
        if hasattr(self, "sqlite_catalog"):
            self._close_conflict_review_workspaces()
            self._cancel_sqlite_query()
            self._sqlite_compat_override = True
        self._catalog = value

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("PS2 Texture Database")
        self._workspace_preferences = _read_workspace_preferences()
        self._folder_classification_rules = list(
            self._workspace_preferences.get("folder_classification_rules", ())
        )
        self._semantic_folder_rules = list(
            self._workspace_preferences.get("semantic_folder_rules", ())
        )
        self._recent_games = self._workspace_preferences.get("recent_games", [])
        saved_favorites = self._workspace_preferences.get("favorite_games", [])
        self._favorite_games = set(saved_favorites if isinstance(saved_favorites, list) else [])
        self._pcsx2_installations = discover_installations()
        configured_cover_dir = self._workspace_preferences.get("pcsx2_cover_directory")
        self._pcsx2_cover_directory = (
            Path(configured_cover_dir).expanduser()
            if isinstance(configured_cover_dir, str) and configured_cover_dir else
            self._pcsx2_installations[0].covers_directory
            if self._pcsx2_installations else None
        )
        self._cover_download_cancel = threading.Event()
        self._cover_download_thread: threading.Thread | None = None
        self._cover_download_results: queue.Queue[tuple[str, str, str | None]] = queue.Queue()
        self._cover_thumbnail_requests: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=64)
        self._cover_thumbnail_results: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=64)
        self._cover_thumbnail_workers: list[threading.Thread] = []
        self._cover_thumbnail_stop = threading.Event()
        self._cover_thumbnail_generation = 0
        self._cover_thumbnail_cache: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()
        self._cover_thumbnail_pending: set[tuple[Any, ...]] = set()
        self._cover_poll_scheduled = False
        self._cover_card_images: dict[str, Any] = {}
        self._cover_card_labels: dict[str, Any] = {}
        self._cover_card_signatures: dict[str, tuple[Any, ...] | None] = {}
        self._game_library_rows: list[dict[str, Any]] = []
        self._game_library_filtered_rows: list[dict[str, Any]] = []
        self._game_library_page_rows: list[dict[str, Any]] = []
        try:
            cover_size = int(self._workspace_preferences.get("game_cover_size", 144))
        except (TypeError, ValueError):
            cover_size = 144
        self._cover_size = cover_size if cover_size in (112, 144, 180, 216) else 144
        self._game_library_table_mode = bool(
            self._workspace_preferences.get("game_library_table_mode", False)
        )
        self._game_library_missing_covers = bool(
            self._workspace_preferences.get("game_library_missing_covers", False)
        )
        self._game_documentation_filter = self._workspace_preferences.get(
            "game_documentation_filter", "All games",
        )
        if self._game_documentation_filter not in {
            "All games", "Needs documentation", "No documentation",
            "Fully documented",
        }:
            self._game_documentation_filter = "All games"
        try:
            screen_width = max(1, int(root.winfo_screenwidth()))
            screen_height = max(1, int(root.winfo_screenheight()))
        except (tk.TclError, TypeError, ValueError):
            screen_width, screen_height = 1280, 760
        root.minsize(min(860, screen_width), min(520, screen_height))
        geometry = self._workspace_preferences.get("window_geometry", "1280x760+40+40")
        match = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)", geometry)
        if match:
            width = min(max(int(match.group(1)), min(860, screen_width)), screen_width)
            height = min(max(int(match.group(2)), min(520, screen_height)), screen_height)
            x = min(max(int(match.group(3)), 0), max(0, screen_width - width))
            y = min(max(int(match.group(4)), 0), max(0, screen_height - height))
            geometry = f"{width}x{height}+{x}+{y}"
        else:
            geometry = f"{min(1280, screen_width)}x{min(760, screen_height)}+0+0"
        self.root.geometry(geometry)
        icon_path = Path(__file__).resolve().parent / "assets" / "panda-icon.png"
        if icon_path.is_file():
            try:
                self._app_icon = tk.PhotoImage(file=str(icon_path))
                self.root.iconphoto(True, self._app_icon)
            except tk.TclError:
                pass
        self._catalog = TextureCatalog()
        self._sqlite_compat_override = False
        self._sqlite_working_directory = tempfile.TemporaryDirectory(
            prefix="ps2tdb-working-"
        )
        self.sqlite_catalog = SQLiteCatalog(
            Path(self._sqlite_working_directory.name) / "working.ps2tdb"
        )
        self._sqlite_compat_override = False
        self._sqlite_dirty = False
        self._save_in_progress = False
        self._save_cancel = None
        self._save_thread = None
        self._saved_save_marker = None
        self._sqlite_undo_history: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
        self._sqlite_redo_history: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
        self._selected_texture_ids: set[str] = set()
        self._select_all_matching = False
        self.view_mode = self._workspace_preferences.get("view_mode", "gallery")
        self.thumbnail_size = self._workspace_preferences.get("thumbnail_size", 224)
        self.show_gallery_metadata = self._workspace_preferences.get(
            "show_gallery_metadata", False
        )
        self._workspace_sidebar_visible = self._workspace_preferences.get(
            "sidebar_visible", True
        )
        self._workspace_inspector_visible = self._workspace_preferences.get(
            "inspector_visible", True
        )
        self._encyclopedia_results_visible = self._workspace_preferences.get(
            "entity_results_visible", True
        )
        self._texture_filters_visible = self._workspace_preferences.get(
            "texture_filters_visible", False
        )
        self._toolbar_options_visible = self._workspace_preferences.get(
            "toolbar_options_visible", False
        )
        self._encyclopedia_results_width = self._workspace_preferences.get(
            "entity_results_width", 280
        )
        self._gallery_visible_ids: list[str] = []
        self._gallery_selection: set[str] = set()
        self._gallery_last_selected_id: str | None = None
        self._gallery_cards: dict[tuple[str, str], dict[str, Any]] = {}
        self._gallery_checkerboards: dict[tuple[int, bool], Any] = {}
        self._gallery_thumbnail_visible: dict[str, set[str]] = {
            "main": set(), "entity": set(),
        }
        self._gallery_visibility_after: dict[str, str] = {}
        self._thumbnail_generations = {
            "main": 0, "entity": 0, "coverage": 0,
            "main-detail": 0, "entity-detail": 0,
        }
        self._semantic_review_preview_targets: dict[str, dict[str, Any]] = {}
        self._thumbnail_tasks: queue.Queue[tuple[Any, ...] | None] = queue.Queue(
            maxsize=MAX_VISIBLE_GALLERY_THUMBNAILS * 3
        )
        self._thumbnail_results: queue.Queue[tuple[Any, ...]] = queue.Queue(
            maxsize=THUMBNAIL_RESULT_QUEUE_SIZE
        )
        self._thumbnail_cache: OrderedDict[tuple[str, int, int], Any] = OrderedDict()
        self._thumbnail_threads: list[threading.Thread] = []
        self._thumbnail_stop = threading.Event()
        self._thumbnail_poll_after: str | None = None
        self._thumbnail_pending: dict[str, set[str]] = {
            "main": set(), "entity": set(), "coverage": set(),
            "main-detail": set(), "entity-detail": set(),
        }
        self._preview_messages: dict[str, str] = {}
        self._gallery_entries: dict[str, dict[str, dict[str, Any]]] = {
            "main": {}, "entity": {}, "coverage": {},
        }
        self._gallery_entity_view = self.view_mode == "gallery"
        self._sqlite_game_filters: dict[str, tuple[str, str]] = {}
        self._sqlite_release_filters: dict[str, str] = {}
        self._unclassified_only = False
        self._review_missing_filters: tuple[str, ...] = ()
        self._virtual_collection_filter: tuple[str, str] | None = None
        self._source_signature: tuple[str, str] | None = None
        self._undo_history: list[tuple[str, tuple[Any, Any], tuple[Any, Any]]] = []
        self._saved_catalog_snapshot = ([], [])
        self._user_title_mapping: dict[str, str] = _read_saved_title_mapping()
        self.database_path: Path | None = None
        self._detail_id: str | None = None
        self._detail_baseline: tuple[str, ...] | None = None
        self._view_state: tuple[Any, ...] | None = None
        self._scan_active = False
        self._scan_results: queue.Queue[tuple[Any, int, Exception | None]] = queue.Queue()
        self._scan_progress: queue.Queue[int] = queue.Queue()
        self._scan_integration_results: queue.Queue[tuple[Any, int, Exception | None, str | None]] = queue.Queue()
        self._scan_integration_progress: queue.Queue[tuple[int, int, int, int, int]] = queue.Queue(maxsize=1)
        self._scan_phase = ""
        self._scan_progress_dialog: Any = None
        self._scan_review_filename: str | None = None
        self._monitor_config_file = _title_mapping_config_path().with_name(
            "monitored-directories.json"
        )
        self._monitor_settings_error = ""
        try:
            monitored_directories = load_directories(self._monitor_config_file)
        except ValueError as error:
            monitored_directories = []
            self._monitor_settings_error = str(error)
        self._directory_monitor = DirectoryMonitor(monitored_directories)
        self._monitor_activity: deque[tuple[MonitorEvent, str]] = deque(maxlen=500)
        self._monitor_counts = {
            "created": 0, "recognized": 0, "undocumented": 0,
            "ambiguous": 0, "changed": 0, "missing": 0,
        }
        self._monitor_error_status = ""
        self._monitor_pending_events: deque[MonitorEvent] = deque(maxlen=256)
        self._monitor_capture_results: queue.Queue[tuple[Any, list[MonitorEvent], list[str]]] = (
            queue.Queue(maxsize=1)
        )
        self._monitor_capture_active = False
        self._monitor_capture_cancel = threading.Event()
        self._monitor_capture_thread: threading.Thread | None = None
        self._monitor_import_batch: list[MonitorEvent] | None = None
        self._monitor_pending_review: str | None = None
        self._monitor_pending_reviews: deque[str] = deque()
        self._monitor_workspace: dict[str, Any] | None = None
        self._monitor_poll_after: str | None = None
        self._coverage_queries: list[dict[str, Any]] = []
        self._coverage_exports: list[dict[str, Any]] = []
        self._sqlite_background_tasks: list[dict[str, Any]] = []
        self._conflict_review_workspaces: set[Any] = set()
        self._organization_states: list[dict[str, Any]] = []
        self._integrity_task: dict[str, Any] | None = None
        self._recovery_roots_path = _title_mapping_config_path().with_name(
            "organization-recovery-roots.json"
        )
        self._recovery_roots = _read_recovery_root_index(self._recovery_roots_path)
        self._pending_recovery_journals: list[tuple[Path, dict[str, Any]]] = []
        self._recovery_scan_errors: list[str] = []
        self._recovery_dialog: Any = None
        self._recovery_detection_after: str | None = None
        self._backup_settings_path = _title_mapping_config_path().with_name(
            "automatic-backups.json"
        )
        self._backup_settings_error = ""
        try:
            self._backup_settings = load_backup_settings(self._backup_settings_path)
        except ValueError as error:
            self._backup_settings = BackupSettings()
            self._backup_settings_error = str(error)
        self._backup_task: dict[str, Any] | None = None
        self._backup_timer: str | None = None
        self._backup_status = ""
        self._monitor_fingerprint_active = False
        self._monitor_fingerprint_status = ""
        self._monitor_fingerprint_cancel = threading.Event()
        self._monitor_fingerprint_progress: queue.Queue[tuple[int, int, int]] = queue.Queue(
            maxsize=1
        )
        self._monitor_fingerprint_result: queue.Queue[tuple[Any, Exception | None]] = (
            queue.Queue(maxsize=1)
        )
        self._scan_cancel_event = threading.Event()
        self._comparison_texts: set[Any] = set()
        self.page_size = 100
        self.current_page = 1
        self._suppress_search_refresh = False
        self._sqlite_query_generation = 0
        self._sqlite_query_task: dict[str, Any] | None = None
        self._sqlite_query_pending: dict[str, Any] | None = None
        self._sqlite_query_results: queue.Queue[tuple[dict[str, Any], Any, Exception | None]] = (
            queue.Queue(maxsize=1)
        )
        self._sqlite_query_poll_after: str | None = None
        self._sqlite_search_debounce_after: str | None = None
        self._working_database_shutdown = False
        self._sqlite_retired_working_directories: list[
            tuple[threading.Thread, tempfile.TemporaryDirectory[str]]
        ] = []
        self._sqlite_query_shutting_down = False
        self._build_ui()
        self.sort_column = "game"
        self.sort_descending = False
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<Destroy>", self._cleanup_working_database_on_destroy, add="+")
        self.root.bind_all("<Map>", self._position_mapped_toplevel, add="+")
        self.root.bind_all("<Control-d>", self.open_quick_documentation)
        self.root.bind_all("<Command-d>", self.open_quick_documentation)
        self.refresh()
        self._schedule_automatic_backup_check()
        self._schedule_recovery_detection(100)

    def _active_sqlite_catalog(self) -> SQLiteCatalog | None:
        if getattr(self, "_sqlite_compat_override", False):
            return None
        return getattr(self, "sqlite_catalog", None)

    def _close_conflict_review_workspaces(self) -> None:
        workspaces = getattr(self, "_conflict_review_workspaces", set())
        for workspace in tuple(workspaces):
            workspace.on_catalog_changed()
        workspaces.clear()

    def _open_conflict_review_workspace(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showinfo(
                "Local conflict review", "Open a SQLite catalog first.", parent=self.root,
            )
            return
        if not self._confirm_detail_draft():
            return
        workspace = ConflictReviewWindow(
            self.root, database, on_change=self._push_sqlite_catalog_capture,
            background_tasks=self._sqlite_background_tasks,
        )
        workspaces = self._conflict_review_workspaces
        workspaces.add(workspace)

        def forget_closed_workspace(event: Any) -> None:
            if event.widget is workspace.window:
                workspaces.discard(workspace)

        workspace.window.bind("<Destroy>", forget_closed_workspace, add="+")

    def _cancel_sqlite_query(self, *, discard_pending: bool = True) -> None:
        self._sqlite_query_generation = getattr(self, "_sqlite_query_generation", 0) + 1
        debounce_after = getattr(self, "_sqlite_search_debounce_after", None)
        if debounce_after is not None:
            try:
                self.root.after_cancel(debounce_after)
            except tk.TclError:
                pass
            self._sqlite_search_debounce_after = None
        if discard_pending:
            self._sqlite_query_pending = None
        task = getattr(self, "_sqlite_query_task", None)
        if task is not None:
            task["cancel"].set()
            connection = task.get("connection")
            if connection is not None:
                try:
                    connection.interrupt()
                except sqlite3.Error:
                    pass

    def _defer_sqlite_directory_cleanup(
        self,
        directory: tempfile.TemporaryDirectory[str] | None,
        catalog: SQLiteCatalog | None,
    ) -> None:
        if directory is None:
            return
        directory_path = Path(directory.name)
        background_threads = [
            task.get("thread")
            for task in getattr(self, "_sqlite_background_tasks", ())
            if _same_report_path(Path(task.get("filename", "")).parent, directory_path)
            and isinstance(task.get("thread"), threading.Thread)
            and task["thread"].is_alive()
        ]
        if background_threads:
            def cleanup_after_readers() -> None:
                for worker in background_threads:
                    worker.join()
                directory.cleanup()

            threading.Thread(
                target=cleanup_after_readers,
                name="sqlite-workdir-cleanup",
                daemon=False,
            ).start()
            return
        task = getattr(self, "_sqlite_query_task", None)
        if (
            task is not None
            and task["thread"].is_alive()
            and catalog is not None
            and _same_report_path(Path(task["filename"]).parent, directory_path)
        ):
            self._sqlite_retired_working_directories.append((task["thread"], directory))
        else:
            directory.cleanup()

    def _stop_sqlite_background_tasks(
        self, filename: str | Path | None = None, *, wait: bool = False,
    ) -> None:
        tasks = list(getattr(self, "_sqlite_background_tasks", ()))
        threads: list[threading.Thread] = []
        for task in tasks:
            task_filename = task.get("filename")
            if filename is not None and (
                task_filename is None
                or not _same_report_path(task_filename, filename)
            ):
                continue
            task["closed"] = True
            connection = task.get("connection")
            if connection is not None:
                try:
                    connection.interrupt()
                except sqlite3.Error:
                    pass
            thread = task.get("thread")
            if (
                wait and task.get("kind") != "conflict_review"
                and isinstance(thread, threading.Thread) and thread.is_alive()
            ):
                threads.append(thread)
        for thread in threads:
            thread.join()

    def _schedule_sqlite_query_poll(self) -> None:
        if self._sqlite_query_poll_after is None and not self._sqlite_query_shutting_down:
            self._sqlite_query_poll_after = _schedule_owned_callback(
                self.root, 25, self._poll_sqlite_query,
            )

    def _fire_sqlite_search_debounce(self) -> None:
        self._sqlite_search_debounce_after = None
        if self._sqlite_query_pending is not None:
            self._sqlite_query_pending["debounce_fired_at"] = time.perf_counter()
        self._start_pending_sqlite_refresh()

    def _request_sqlite_refresh(self, *, debounce_ms: int = 0) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        if self._sqlite_search_debounce_after is not None:
            try:
                self.root.after_cancel(self._sqlite_search_debounce_after)
            except tk.TclError:
                pass
            self._sqlite_search_debounce_after = None
        self._sqlite_query_generation += 1
        request = {
            "generation": self._sqlite_query_generation,
            "filename": database.filename,
            "requested_at": time.perf_counter(),
            "mutation_marker": (
                database.connection.total_changes,
                database.connection.execute("PRAGMA data_version").fetchone()[0],
            ),
            "query": self.search_var.get(),
            "game_filter": self.game_filter.get(),
            "release_filter": self.release_filter.get(),
            "folder_filter": self.folder_filter.get(),
            "dimensions": self.dimension_filter.get(),
            "missing_serial_only": self.missing_serial_only.get(),
            "unclassified_only": self._unclassified_only,
            "review_missing": tuple(self._review_missing_filters),
            "virtual_collection": self._virtual_collection_filter,
            "sort_column": self.sort_column,
            "descending": self.sort_descending,
            "page": self.current_page,
            "page_size": self.page_size,
            "debounce_ms": debounce_ms,
        }
        task = self._sqlite_query_task
        if task is not None:
            task["cancel"].set()
            connection = task.get("connection")
            if connection is not None:
                try:
                    connection.interrupt()
                except sqlite3.Error:
                    pass
        self._sqlite_query_pending = request
        if getattr(self, "view_mode", "table") == "gallery":
            self._cancel_thumbnail_requests("main")
        self.page_status.set("Loading results…")
        self.status.set("Searching catalog…")
        if debounce_ms:
            self._sqlite_search_debounce_after = _schedule_owned_callback(
                self.root, debounce_ms, self._fire_sqlite_search_debounce,
            )
        else:
            self._start_pending_sqlite_refresh()

    def _start_pending_sqlite_refresh(self) -> None:
        request = self._sqlite_query_pending
        if request is None or self._sqlite_query_shutting_down:
            return
        if self._sqlite_search_debounce_after is not None:
            return
        current_task = self._sqlite_query_task
        if current_task is not None:
            return
        self._sqlite_query_pending = None
        task: dict[str, Any] = {
            **request,
            "cancel": threading.Event(),
            "complete": threading.Event(),
            "connection": None,
        }
        self._sqlite_query_task = task
        results = self._sqlite_query_results

        def worker() -> None:
            result = None
            error: Exception | None = None
            reader: SQLiteCatalog | None = None
            task["worker_started_at"] = time.perf_counter()
            task["worker_stages"] = {}

            def timed_stage(name: str, operation: Any, *args: Any, **kwargs: Any) -> Any:
                started = time.perf_counter()
                try:
                    return operation(*args, **kwargs)
                finally:
                    task["worker_stages"][name] = (
                        task["worker_stages"].get(name, 0.0)
                        + time.perf_counter() - started
                    )

            try:
                if task["cancel"].is_set():
                    return
                reader = timed_stage(
                    "open_reader", SQLiteCatalog.open_reader, task["filename"],
                )
                task["connection"] = reader.connection
                reader.connection.set_progress_handler(
                    lambda: int(task["cancel"].is_set()), 1000,
                )
                reader.connection.execute("BEGIN")
                choices = timed_stage("game_choices", reader.game_choices)
                game_filters = dict(choices)
                selected_game = task["game_filter"]
                if selected_game != "All games" and selected_game not in game_filters:
                    selected_game = "All games"
                game_identity = game_filters.get(selected_game)
                releases = timed_stage(
                    "game_release_choices", reader.game_release_choices, game_identity,
                )
                release_filters = {item["label"]: item["id"] for item in releases}
                selected_release = task["release_filter"]
                if selected_release != "All releases" and selected_release not in release_filters:
                    selected_release = "All releases"
                folders = timed_stage("folders", reader.folders)
                selected_folder = task["folder_filter"]
                if selected_folder not in ("All folders", UNFILED_LABEL) and selected_folder not in folders:
                    selected_folder = "All folders"
                page_size = task["page_size"]
                page, count = timed_stage("query_page", reader.query_page,
                    query=task["query"],
                    game_identity=game_identity,
                    release_id=release_filters.get(selected_release),
                    folder=selected_folder,
                    unfiled_label=UNFILED_LABEL,
                    dimensions=task["dimensions"],
                    missing_serial_only=task["missing_serial_only"],
                    unclassified_only=task["unclassified_only"],
                    review_missing=task["review_missing"],
                    virtual_collection=task["virtual_collection"],
                    sort_column=task["sort_column"],
                    descending=task["descending"],
                    limit=page_size,
                    offset=(task["page"] - 1) * page_size,
                )
                last_page = max(1, (count + page_size - 1) // page_size)
                page_number = min(task["page"], last_page)
                if page_number != task["page"]:
                    page, count = timed_stage("query_page", reader.query_page,
                        query=task["query"],
                        game_identity=game_identity,
                        release_id=release_filters.get(selected_release),
                        folder=selected_folder,
                        unfiled_label=UNFILED_LABEL,
                        dimensions=task["dimensions"],
                        missing_serial_only=task["missing_serial_only"],
                        unclassified_only=task["unclassified_only"],
                        review_missing=task["review_missing"],
                        virtual_collection=task["virtual_collection"],
                        sort_column=task["sort_column"],
                        descending=task["descending"],
                        limit=page_size,
                        offset=(page_number - 1) * page_size,
                    )
                if not task["cancel"].is_set():
                    result = {
                        "choices": choices,
                        "game_filter": selected_game,
                        "release_filter": selected_release,
                        "release_filters": release_filters,
                        "folders": folders,
                        "folder_filter": selected_folder,
                        "page": page_number,
                        "page_size": page_size,
                        "page_results": page,
                        "result_count": count,
                        "texture_count": timed_stage(
                            "table_count", reader.table_count, "textures",
                        ),
                    }
            except Exception as caught:
                if not task["cancel"].is_set():
                    error = caught
            finally:
                if reader is not None:
                    reader.close()
                task["connection"] = None
                try:
                    task["result_ready_at"] = time.perf_counter()
                    results.put_nowait((task, result, error))
                except queue.Full:
                    pass
                task["complete"].set()

        thread = threading.Thread(target=worker, name="sqlite-texture-query", daemon=True)
        task["thread"] = thread
        task["thread_started_at"] = time.perf_counter()
        thread.start()
        if request.get("debounce_ms", 0) == 0 and task["complete"].wait(0.025):
            self._poll_sqlite_query()
        else:
            self._schedule_sqlite_query_poll()

    def _poll_sqlite_query(self) -> None:
        self._sqlite_query_poll_after = None
        try:
            task, result, error = self._sqlite_query_results.get_nowait()
        except queue.Empty:
            self._schedule_sqlite_query_poll()
        else:
            task["result_polled_at"] = time.perf_counter()
            if task is self._sqlite_query_task:
                # A published result is not proof that the worker has exited.
                task["thread"].join()
                self._sqlite_query_task = None
                database = self._active_sqlite_catalog()
                current_marker = (
                    (
                        database.connection.total_changes,
                        database.connection.execute(
                            "PRAGMA data_version"
                        ).fetchone()[0],
                    )
                    if database is not None else None
                )
                if (
                    not task["cancel"].is_set()
                    and task["generation"] == self._sqlite_query_generation
                    and database is not None
                    and Path(database.filename) == Path(task["filename"])
                ):
                    if task["mutation_marker"] != current_marker:
                        self.refresh()
                    elif error is not None:
                        self._refreshing_table = False
                        self.status.set("Could not load catalog results.")
                        messagebox.showerror(
                            "Could not refresh catalog", str(error), parent=self.root,
                        )
                    elif result is not None:
                        task["apply_started_at"] = time.perf_counter()
                        try:
                            self._apply_sqlite_refresh_result(database, task, result)
                        finally:
                            task["apply_finished_at"] = time.perf_counter()
            remaining: list[tuple[threading.Thread, tempfile.TemporaryDirectory[str]]] = []
            for worker, directory in self._sqlite_retired_working_directories:
                if worker.is_alive():
                    remaining.append((worker, directory))
                else:
                    directory.cleanup()
            self._sqlite_retired_working_directories = remaining
            if (
                self._sqlite_query_pending is not None
                and self._sqlite_search_debounce_after is None
            ):
                self._start_pending_sqlite_refresh()
        if (
            self._sqlite_query_task is not None
            or (
                self._sqlite_query_pending is not None
                and self._sqlite_search_debounce_after is None
            )
        ):
            self._schedule_sqlite_query_poll()

    def _cleanup_working_database_on_destroy(self, event: Any) -> None:
        if event.widget is not self.root:
            return
        self._cleanup_working_database()

    def _cleanup_working_database(self) -> None:
        if getattr(self, "_working_database_shutdown", False):
            return
        self._working_database_shutdown = True
        self._close_conflict_review_workspaces()
        self._sqlite_query_shutting_down = True
        self._cancel_sqlite_query()
        if self._sqlite_query_poll_after is not None:
            try:
                self.root.after_cancel(self._sqlite_query_poll_after)
            except tk.TclError:
                pass
            self._sqlite_query_poll_after = None
        save_thread = getattr(self, "_save_thread", None)
        if save_thread is not None and save_thread.is_alive():
            self._save_cancel.set()
            save_thread.join()
        query_task = self._sqlite_query_task
        query_thread = query_task.get("thread") if query_task is not None else None
        if query_thread is not None and query_thread.is_alive():
            query_thread.join()
        self._sqlite_query_task = None
        while True:
            try:
                self._sqlite_query_results.get_nowait()
            except queue.Empty:
                break
        if self._monitor_poll_after:
            try:
                self.root.after_cancel(self._monitor_poll_after)
            except tk.TclError:
                pass
            self._monitor_poll_after = None
        if self._backup_timer is not None:
            try:
                self.root.after_cancel(self._backup_timer)
            except tk.TclError:
                pass
            self._backup_timer = None
        if self._recovery_detection_after is not None:
            try:
                self.root.after_cancel(self._recovery_detection_after)
            except tk.TclError:
                pass
            self._recovery_detection_after = None
        for coverage_state in self._coverage_queries:
            coverage_state["closed"] = True
            connection = coverage_state.get("connection")
            if connection is not None:
                try:
                    connection.interrupt()
                except sqlite3.Error:
                    pass
            if coverage_state.get("poll_after") is not None:
                try:
                    self.root.after_cancel(coverage_state["poll_after"])
                except tk.TclError:
                    pass
                coverage_state["poll_after"] = None
        self._coverage_queries.clear()
        for export_state in self._coverage_exports:
            export_state["closed"] = True
            connection = export_state.get("connection")
            if connection is not None:
                try:
                    connection.interrupt()
                except sqlite3.Error:
                    pass
            if export_state.get("after") is not None:
                try:
                    self.root.after_cancel(export_state["after"])
                except tk.TclError:
                    pass
                export_state["after"] = None
        self._coverage_exports.clear()
        if self._integrity_task is not None:
            after_id = self._integrity_task.get("poll_after")
            if after_id is not None:
                try:
                    self.root.after_cancel(after_id)
                except tk.TclError:
                    pass
        self._monitor_capture_cancel.set()
        capture_thread = self._monitor_capture_thread
        if capture_thread is not None and capture_thread.is_alive():
            capture_thread.join()
        self._stop_sqlite_background_tasks(wait=True)
        try:
            pending_capture = self._monitor_capture_results.get_nowait()
            if pending_capture[0] is not None:
                pending_capture[0].close()
        except queue.Empty:
            pass
        try:
            self._directory_monitor.stop()
        except TimeoutError:
            pass
        self._stop_thumbnail_workers()
        self._cover_thumbnail_stop.set()
        for _worker in self._cover_thumbnail_workers:
            try:
                self._cover_thumbnail_requests.put_nowait(None)
            except queue.Full:
                break
        for worker in self._cover_thumbnail_workers:
            if worker.is_alive():
                worker.join()
        self._cover_thumbnail_workers.clear()
        database = getattr(self, "sqlite_catalog", None)
        if database is not None:
            database.close()
        review_filename = getattr(self, "_scan_review_filename", None)
        if review_filename:
            self._remove_scan_review_database(review_filename)
        pending_review = getattr(self, "_monitor_pending_review", None)
        pending_reviews = set(getattr(self, "_monitor_pending_reviews", ()))
        if pending_review:
            pending_reviews.add(pending_review)
        pending_reviews.discard(review_filename)
        for filename in pending_reviews:
            self._remove_scan_review_database(filename)
        temporary = getattr(self, "_sqlite_working_directory", None)
        self._defer_sqlite_directory_cleanup(temporary, database)
        workers = {worker for worker, _directory in self._sqlite_retired_working_directories}
        for worker in workers:
            if worker.is_alive() and worker is not query_thread:
                worker.join()
        for worker, directory in self._sqlite_retired_working_directories:
            if not worker.is_alive():
                directory.cleanup()
        self._sqlite_retired_working_directories = [
            (worker, directory)
            for worker, directory in self._sqlite_retired_working_directories
            if worker.is_alive()
        ]

    def _ensure_thumbnail_workers(self) -> None:
        if self._thumbnail_threads or self._thumbnail_stop.is_set():
            return
        self._thumbnail_threads = [
            threading.Thread(
                target=TextureDatabaseApp._thumbnail_worker,
                args=(
                    self._thumbnail_stop, self._thumbnail_tasks,
                    self._thumbnail_results, self._thumbnail_generations,
                ),
                name=f"texture-thumbnail-{index}",
                daemon=True,
            )
            for index in range(THUMBNAIL_WORKERS)
        ]
        for worker in self._thumbnail_threads:
            worker.start()
        self._thumbnail_poll_after = _schedule_owned_callback(
            self.root, 60, self._poll_thumbnail_results
        )

    @staticmethod
    def _thumbnail_worker(stop: threading.Event, tasks: queue.Queue,
                          results: queue.Queue, generations: dict[str, int]) -> None:
        while not stop.is_set():
            try:
                task = tasks.get(timeout=0.1)
            except queue.Empty:
                continue
            if task is None:
                return
            context, generation, texture_id, path_text, size = task
            if generation != generations.get(context):
                continue
            result: tuple[Any, ...]
            try:
                path = Path(path_text)
                stat = path.stat()
                if stat.st_size > MAX_THUMBNAIL_BYTES:
                    raise ValueError("Preview skipped (image exceeds 8 MiB).")
                with path.open("rb") as stream:
                    data = stream.read(MAX_THUMBNAIL_BYTES + 1)
                if len(data) > MAX_THUMBNAIL_BYTES:
                    raise ValueError("Preview skipped (image exceeds 8 MiB).")
                encoded, metadata = _decode_preview_bytes(data, size)
                if generation != generations.get(context):
                    continue
                cache_key = (str(path.resolve()), stat.st_mtime_ns, size)
                result = (
                    context, generation, texture_id, cache_key, encoded,
                    metadata, "",
                )
            except (OSError, ValueError, EOFError, SyntaxError, NotImplementedError, struct.error,
                    Image.DecompressionBombError) as error:
                result = (context, generation, texture_id, None, None, None,
                          f"Preview unavailable: {error}")
            while (
                not stop.is_set()
                and generation == generations.get(context)
            ):
                try:
                    results.put(result, timeout=0.1)
                    break
                except queue.Full:
                    continue

    def _poll_thumbnail_results(self) -> None:
        self._thumbnail_poll_after = None
        if self._thumbnail_stop.is_set():
            return
        while True:
            try:
                result = self._thumbnail_results.get_nowait()
            except queue.Empty:
                break
            context, generation, texture_id, cache_key, encoded, metadata, error = result
            if generation != self._thumbnail_generations.get(context):
                continue
            self._thumbnail_pending[context].discard(texture_id)
            if (
                context in getattr(self, "_gallery_thumbnail_visible", {})
                and texture_id not in self._gallery_thumbnail_visible[context]
            ):
                card = self._gallery_cards.get((context, texture_id))
                if card is not None:
                    card["preview_attempted"] = False
                continue
            if context.startswith("semantic-review-"):
                target = self._semantic_review_preview_targets.get(context)
                if (
                    target is None
                    or not target["dialog"].winfo_exists()
                    or self._active_sqlite_catalog() is not target["database"]
                ):
                    continue
                label = target["label"]
                if error:
                    label.configure(text=error, image="")
                    target["image"] = None
                    continue
                image = self._thumbnail_cache.get(cache_key)
                if image is None:
                    try:
                        image = tk.PhotoImage(data=encoded)
                    except (OSError, tk.TclError):
                        label.configure(text="Preview could not be decoded.", image="")
                        target["image"] = None
                        continue
                    self._thumbnail_cache[cache_key] = image
                    while len(self._thumbnail_cache) > MAX_THUMBNAIL_CACHE:
                        self._thumbnail_cache.popitem(last=False)
                else:
                    self._thumbnail_cache.move_to_end(cache_key)
                label.configure(
                    text=f"{metadata['width']} × {metadata['height']} · local preview",
                    image=image, compound="left",
                )
                target["image"] = image
                continue
            if context in ("main-detail", "entity-detail"):
                expected_id = (
                    getattr(self, "_detail_id", None)
                    if context == "main-detail"
                    else next(iter(self._encyclopedia_collection.selection()), None)
                )
                canvas = (
                    getattr(self, "_detail_preview_canvas", None)
                    if context == "main-detail"
                    else getattr(self, "_encyclopedia_preview", None)
                )
                if texture_id != expected_id or canvas is None or not canvas.winfo_exists():
                    continue
                if error:
                    self._set_preview_canvas_text(canvas, error)
                    continue
                image = self._thumbnail_cache.get(cache_key)
                if image is None:
                    if encoded is None:
                        self._set_preview_canvas_text(
                            canvas, "Preview could not be decoded."
                        )
                        continue
                    try:
                        image = tk.PhotoImage(data=encoded)
                    except (OSError, tk.TclError):
                        self._set_preview_canvas_text(
                            canvas, "Preview could not be decoded."
                        )
                        continue
                    self._thumbnail_cache[cache_key] = image
                    while len(self._thumbnail_cache) > MAX_THUMBNAIL_CACHE:
                        self._thumbnail_cache.popitem(last=False)
                else:
                    self._thumbnail_cache.move_to_end(cache_key)
                canvas.delete("preview-content")
                canvas.create_image(
                    max(1, canvas.winfo_width()) // 2,
                    max(1, canvas.winfo_height()) // 2,
                    image=image, tags=("preview-content",),
                )
                if context == "main-detail":
                    self._detail_preview_image = image
                else:
                    self._encyclopedia_preview_image = image
                continue
            card = self._gallery_cards.get((context, texture_id))
            if card is None:
                continue
            if error:
                self._set_gallery_placeholder(card, error)
                continue
            image = self._thumbnail_cache.get(cache_key)
            if image is None:
                try:
                    source = tk.PhotoImage(data=encoded)
                    factor = max(
                        1,
                        (source.width() + card["size"] - 1) // card["size"],
                        (source.height() + card["size"] - 1) // card["size"],
                    )
                    image = source.subsample(factor, factor) if factor > 1 else source
                except (OSError, tk.TclError):
                    self._set_gallery_placeholder(card, "Preview could not be decoded.")
                    continue
                self._thumbnail_cache[cache_key] = image
                self._thumbnail_cache.move_to_end(cache_key)
                while len(self._thumbnail_cache) > MAX_THUMBNAIL_CACHE:
                    self._thumbnail_cache.popitem(last=False)
            else:
                self._thumbnail_cache.move_to_end(cache_key)
            canvas = card["canvas"]
            canvas.delete("preview-content")
            canvas.create_image(
                card["canvas_width"] // 2, card["canvas_height"] // 2,
                image=image, tags=("preview-content",),
            )
            card["image"] = image
        self._thumbnail_poll_after = _schedule_owned_callback(
            self.root, 60, self._poll_thumbnail_results
        )

    def _stop_thumbnail_workers(self) -> None:
        stop = getattr(self, "_thumbnail_stop", None)
        if stop is None or stop.is_set():
            return
        stop.set()
        threads = getattr(self, "_thumbnail_threads", [])
        for thread in threads:
            try:
                self._thumbnail_tasks.put_nowait(None)
            except queue.Full:
                try:
                    self._thumbnail_tasks.get_nowait()
                    self._thumbnail_tasks.put_nowait(None)
                except queue.Empty:
                    pass
        if getattr(self, "_thumbnail_poll_after", None) is not None:
            try:
                self.root.after_cancel(self._thumbnail_poll_after)
            except (AttributeError, tk.TclError):
                pass
            self._thumbnail_poll_after = None
        for thread in threads:
            thread.join()
        threads.clear()

    def _cancel_thumbnail_requests(self, context: str) -> None:
        if not hasattr(self, "_thumbnail_generations"):
            return
        self._thumbnail_generations[context] += 1
        self._thumbnail_pending[context].clear()
        if context in getattr(self, "_gallery_thumbnail_visible", {}):
            self._gallery_thumbnail_visible[context].clear()
        remaining: list[tuple[Any, ...] | None] = []
        while True:
            try:
                task = self._thumbnail_tasks.get_nowait()
            except queue.Empty:
                break
            if task is not None and task[0] != context:
                remaining.append(task)
        for task in remaining:
            try:
                self._thumbnail_tasks.put_nowait(task)
            except queue.Full:
                break

    def _queue_local_preview(
        self, context: str, texture_id: str, path: Path, size: int,
    ) -> None:
        if self._preview_canvas_for_context(context) is None:
            return
        if path.suffix.casefold() not in PREVIEW_EXTENSIONS:
            self._set_preview_canvas_text(
                self._preview_canvas_for_context(context),
                f"Preview unavailable for {path.suffix or 'this file type'}.",
            )
            return
        if not path.is_file():
            self._set_preview_canvas_text(
                self._preview_canvas_for_context(context), "Missing local image."
            )
            return
        try:
            stat = path.stat()
            if stat.st_size > MAX_THUMBNAIL_BYTES:
                raise ValueError("Preview skipped (image exceeds 8 MiB).")
            cache_key = (str(path.resolve()), stat.st_mtime_ns, size)
        except (OSError, ValueError) as error:
            self._set_preview_canvas_text(
                self._preview_canvas_for_context(context), str(error)
            )
            return
        self._set_preview_canvas_text(
            self._preview_canvas_for_context(context), "Loading local preview…"
        )
        self._thumbnail_pending[context].add(texture_id)
        self._ensure_thumbnail_workers()
        if cache_key in self._thumbnail_cache:
            result = (context, self._thumbnail_generations[context], texture_id,
                      cache_key, None, {}, "")
            try:
                self._thumbnail_results.put_nowait(result)
                return
            except queue.Full:
                self._thumbnail_pending[context].discard(texture_id)
                self._set_preview_canvas_text(
                    self._preview_canvas_for_context(context),
                    "Preview queue is full; select the texture again to retry.",
                )
                return
        task = (context, self._thumbnail_generations[context], texture_id, str(path), size)
        try:
            self._thumbnail_tasks.put_nowait(task)
        except queue.Full:
            self._thumbnail_pending[context].discard(texture_id)
            self._set_preview_canvas_text(
                self._preview_canvas_for_context(context),
                "Preview queue is full; select the texture again to retry.",
            )

    def _preview_canvas_for_context(self, context: str) -> Any:
        return (
            getattr(self, "_detail_preview_canvas", None)
            if context == "main-detail"
            else getattr(self, "_encyclopedia_preview", None)
        )

    def _draw_preview_checkerboard(self, canvas: Any) -> None:
        width, height = max(1, canvas.winfo_width()), max(1, canvas.winfo_height())
        canvas.delete("checkerboard")
        background, alternate = (
            ("#32363c", "#41464e") if self.dark_mode.get()
            else ("#f0f0f0", "#ffffff")
        )
        canvas.configure(background=background)
        tile = 12
        for y in range(0, height, tile):
            for x in range(0, width, tile):
                if (x // tile + y // tile) % 2:
                    canvas.create_rectangle(
                        x, y, x + tile, y + tile,
                        fill=alternate, outline="", tags=("checkerboard",),
                    )
        canvas.tag_lower("checkerboard")

    def _set_preview_canvas_text(self, canvas: Any, text: str) -> None:
        context = (
            "main-detail" if canvas is getattr(self, "_detail_preview_canvas", None)
            else "entity-detail"
        )
        self._preview_messages[context] = text
        self._draw_preview_checkerboard(canvas)
        canvas.delete("preview-content")
        canvas.create_text(
            max(1, canvas.winfo_width()) // 2,
            max(1, canvas.winfo_height()) // 2,
            text=text, width=max(100, canvas.winfo_width() - 20),
            fill="#d0d7e2" if self.dark_mode.get() else "#586579",
            tags=("preview-content",),
        )

    def _preview_canvas_resized(self, event: Any, context: str) -> None:
        canvas = self._preview_canvas_for_context(context)
        self._draw_preview_checkerboard(canvas)
        canvas.delete("preview-content")
        texture_id = (
            getattr(self, "_detail_id", None)
            if context == "main-detail"
            else next(iter(self._encyclopedia_collection.selection()), None)
        )
        image = (
            getattr(self, "_detail_preview_image", None)
            if context == "main-detail"
            else getattr(self, "_encyclopedia_preview_image", None)
        )
        if image is not None and texture_id:
            canvas.create_image(
                max(1, event.width) // 2, max(1, event.height) // 2,
                image=image, tags=("preview-content",),
            )
        else:
            canvas.create_text(
                max(1, event.width) // 2, max(1, event.height) // 2,
                text=self._preview_messages.get(context, ""),
                width=max(100, event.width - 20),
                fill="#d0d7e2" if self.dark_mode.get() else "#586579",
                tags=("preview-content",),
            )

    def _queue_gallery_thumbnail(self, context: str, texture_id: str, entry: dict[str, Any]) -> None:
        card = self._gallery_cards[(context, texture_id)]
        if (
            card.get("preview_attempted")
            or texture_id in self._thumbnail_pending[context]
        ):
            return
        card["preview_attempted"] = True
        path = Path(str(entry.get("path") or ""))
        suffix = path.suffix.casefold()
        if suffix not in PREVIEW_EXTENSIONS:
            self._set_gallery_placeholder(
                card,
                f"Preview unavailable for {suffix or 'this file type'}.",
            )
            return
        if not path.is_file():
            self._set_gallery_placeholder(
                card, "Missing local image."
            )
            return
        try:
            stat = path.stat()
        except OSError:
            self._set_gallery_placeholder(
                card, "Local image is unavailable or unreadable."
            )
            return
        cache_key = (str(path.resolve()), stat.st_mtime_ns, self.thumbnail_size)
        image = self._thumbnail_cache.get(cache_key)
        if image is not None:
            self._thumbnail_cache.move_to_end(cache_key)
            card["canvas"].delete("preview-content")
            card["canvas"].create_image(
                card["canvas_width"] // 2, card["canvas_height"] // 2,
                image=image, tags=("preview-content",),
            )
            card["image"] = image
            return
        context_generation = self._thumbnail_generations[context]
        self._thumbnail_pending[context].add(texture_id)
        self._set_gallery_placeholder(card, "Loading local preview…")
        self._ensure_thumbnail_workers()
        task = (context, context_generation, texture_id, str(path), self.thumbnail_size)
        try:
            self._thumbnail_tasks.put_nowait(task)
        except queue.Full:
            self._thumbnail_pending[context].discard(texture_id)
            card["preview_attempted"] = False
            self._set_gallery_placeholder(card, "Preview queue is full; change page to retry.")

    def _set_gallery_placeholder(self, card: dict[str, Any], text: str) -> None:
        card["canvas"].delete("preview-content")
        card["canvas"].create_text(
            card["canvas_width"] // 2, card["canvas_height"] // 2,
            text=text, width=card["canvas_width"] - 12, justify="center",
            fill="#d0d7e2" if self.dark_mode.get() else "#586579",
            tags=("preview-content",),
        )
        card["image"] = None

    def _schedule_gallery_thumbnail_visibility(self, context: str) -> None:
        if context in self._gallery_visibility_after:
            return
        parent = getattr(
            self,
            "main_gallery_contents" if context == "main"
            else "_encyclopedia_gallery_contents",
            None,
        )
        canvas = getattr(
            self,
            "main_gallery_canvas" if context == "main"
            else "_encyclopedia_gallery_canvas",
            None,
        )
        if parent is None or canvas is None:
            return

        def update() -> None:
            self._gallery_visibility_after.pop(context, None)
            if context == "main":
                self._layout_main_gallery()
            self._update_gallery_thumbnail_visibility(context, parent, canvas)

        try:
            self._gallery_visibility_after[context] = self.root.after_idle(update)
        except (AttributeError, tk.TclError):
            pass

    def _update_gallery_thumbnail_visibility(
        self, context: str, parent: Any, canvas: Any,
    ) -> None:
        try:
            if not canvas.winfo_exists() or not parent.winfo_exists():
                return
            top = canvas.canvasy(0)
            bottom = canvas.canvasy(max(1, canvas.winfo_height()))
            if context == "main":
                base = (getattr(self, "_main_gallery_layout", None) or {}).get("base", 0)
                top -= base
                bottom -= base
        except tk.TclError:
            return
        entries = self._gallery_entries.get(context, {})
        cards = [
            (texture_id, self._gallery_cards.get((context, texture_id)))
            for texture_id in entries
        ]
        cards = [(texture_id, card) for texture_id, card in cards if card is not None]
        row_height = max(
            (
                max(card["frame"].winfo_height(), card["frame"].winfo_reqheight())
                for _texture_id, card in cards
            ),
            default=self.thumbnail_size + 48,
        )
        viewport_center = (top + bottom) / 2
        candidates = []
        for texture_id, card in cards:
            frame = card["frame"]
            y = frame.winfo_y()
            height = max(1, frame.winfo_height(), frame.winfo_reqheight())
            if y + height >= top - row_height and y <= bottom + row_height:
                center_distance = abs(y + height / 2 - viewport_center)
                candidates.append((center_distance, texture_id, card))
        candidates.sort(key=lambda candidate: candidate[0])
        visible = {
            texture_id
            for _distance, texture_id, _card
            in candidates[:MAX_VISIBLE_GALLERY_THUMBNAILS]
        }
        self._gallery_thumbnail_visible[context] = visible

        retained: list[tuple[Any, ...] | None] = []
        while True:
            try:
                task = self._thumbnail_tasks.get_nowait()
            except queue.Empty:
                break
            if task is not None and task[0] == context and task[2] not in visible:
                self._thumbnail_pending[context].discard(task[2])
                card = self._gallery_cards.get((context, task[2]))
                if card is not None:
                    card["preview_attempted"] = False
            else:
                retained.append(task)
        for index, task in enumerate(retained):
            try:
                self._thumbnail_tasks.put_nowait(task)
            except queue.Full:
                for dropped in retained[index:]:
                    if dropped is None:
                        continue
                    dropped_context, _generation, dropped_id = dropped[:3]
                    pending = self._thumbnail_pending.get(dropped_context)
                    if pending is not None:
                        pending.discard(dropped_id)
                    card = self._gallery_cards.get((dropped_context, dropped_id))
                    if card is not None:
                        card["preview_attempted"] = False
                break

        for texture_id, card in cards:
            if texture_id not in visible:
                if card["image"] is not None:
                    card["canvas"].delete("preview-content")
                    card["image"] = None
                    self._draw_gallery_checkerboard(card)
                card["preview_attempted"] = False
                continue
            if card["image"] is None and texture_id not in self._thumbnail_pending[context]:
                self._queue_gallery_thumbnail(context, texture_id, entries[texture_id])

    def _render_gallery(
        self, context: str, parent: Any, rows: list[dict[str, Any]],
        selected_ids: set[str] | None = None,
    ) -> None:
        previous_ids = self._gallery_visible_ids if context == "main" else None
        self._cancel_thumbnail_requests(context)
        for key in [key for key in self._gallery_cards if key[0] == context]:
            self._gallery_cards.pop(key, None)
        for child in parent.winfo_children():
            child.destroy()
        entries = {row["id"]: row for row in rows}
        self._gallery_entries[context] = entries
        if context == "main":
            self._gallery_visible_ids = [row["id"] for row in rows]
            self._main_gallery_layout = None
            if previous_ids != self._gallery_visible_ids:
                self.main_gallery_canvas.yview_moveto(0)
        if not rows:
            if context == "main":
                parent.configure(height=1)
            ttk.Label(
                parent, text="No textures on this page. Adjust filters or browse another page.",
                anchor="center", padding=20,
            ).grid(row=0, column=0, sticky="nsew")
            return
        if context == "main":
            database = self._active_sqlite_catalog()
            self._main_gallery_layout = {
                "rows": rows,
                "summaries": database.texture_usage_summaries(entries) if database else {},
                "columns": 0,
                "heights": [],
                "offsets": [],
            }
            self._layout_main_gallery()
            self._schedule_gallery_thumbnail_visibility(context)
            return
        self._populate_gallery_cards(
            context, parent, list(enumerate(rows)), selected_ids or set(), {},
        )

    def _populate_gallery_cards(
        self, context: str, parent: Any, indexed_rows: list[tuple[int, dict[str, Any]]],
        chosen: set[str], usage_summaries: dict[str, Any],
    ) -> None:
        size = self.thumbnail_size
        card_width = size + 42
        available_width = max(parent.winfo_width(), card_width + 16)
        columns = max(1, min(6, available_width // card_width))
        for index, row in indexed_rows:
            texture_id = row["id"]
            frame = tk.Frame(parent, borderwidth=2, relief="flat", padx=4, pady=4)
            if context != "main":
                frame.grid(
                    row=index // columns, column=index % columns,
                    padx=4, pady=4, sticky="n",
                )
            frame.configure(width=card_width)
            canvas_width, canvas_height = size + 24, size + 24
            image_canvas = tk.Canvas(
                frame, width=canvas_width, height=canvas_height,
                highlightthickness=0, borderwidth=0,
            )
            image_canvas.pack(pady=(0, 4))
            card = {
                "frame": frame, "canvas": image_canvas, "size": size,
                "canvas_width": canvas_width, "canvas_height": canvas_height,
                "status": None, "image": None, "index": index,
                "preview_attempted": False,
            }
            self._draw_gallery_checkerboard(card)
            title = _texture_display_title(row)
            name_label = ttk.Label(
                frame, text=title, width=max(16, (size + 32) // 7),
                anchor="center", justify="center", wraplength=size + 32,
                style="Gallery.TLabel",
            )
            name_label.pack(fill="x")
            file_label = ttk.Label(
                frame, text=str(row.get("file_name") or ""), anchor="center",
                justify="center", wraplength=size + 32, style="Gallery.TLabel",
            )
            if self.show_gallery_metadata:
                file_label.pack(fill="x")
            width, height = row.get("width"), row.get("height")
            dimension_label = f"{width}×{height}" if width and height else "Unknown dimensions"
            alpha_label = (
                "Transparent" if row.get("alpha") is True
                else "Opaque" if row.get("alpha") is False else "Alpha unknown"
            )
            source_kind = row.get("source_kind")
            source_label = {
                "dump": "Original / dump",
                "replacement": "Replacement",
            }.get(source_kind, "Source type unknown")
            if row.get("variant_of"):
                source_label += " · Variant"
            info = ttk.Label(
                frame, text=f"{dimension_label} · {alpha_label}\n{source_label}",
                anchor="center", justify="center", wraplength=size + 32,
                style="Gallery.TLabel",
            )
            if self.show_gallery_metadata:
                info.pack(fill="x")
            summary = row.get("texture_roles") or usage_summaries.get(
                texture_id, {}
            ).get("roles", "")
            usages = row.get("usage_contexts") or usage_summaries.get(
                texture_id, {}
            ).get("usages", "")
            if context == "entity":
                role_line = " · ".join(filter(None, (summary, usages))) or "No role or usage recorded"
                association_line = "Direct association" if row.get("direct_association") else "Nested association"
                info.configure(text=f"{dimension_label} · {alpha_label}\n{association_line}")
            else:
                role_line = " · ".join(filter(None, (summary, usages))) or "No role or usage recorded"
            role_label = ttk.Label(
                frame, text=role_line, anchor="center", justify="center",
                wraplength=size + 32, style="Gallery.TLabel",
            )
            if (self.show_gallery_metadata or context == "entity") and role_line:
                role_label.pack(fill="x")
            metadata = row.get("metadata") or {}
            has_authored_description = bool(
                row.get("description")
                and metadata.get("description_origin")
                != "folder_filename_suggestion"
            )
            has_documentation = bool(
                has_authored_description
                or row.get("tags")
                or row.get("texture_roles")
                or row.get("usage_contexts")
                or row.get("display_name")
                or metadata.get("display_name")
            )
            has_local_file = Path(str(row.get("path") or "")).is_file()
            status_text = (
                "Documented" if has_documentation
                else "Suggested · folder / filename" if row.get("description")
                else "Needs documentation"
            )
            status_text += "  ·  Local" if has_local_file else "  ·  Missing"
            status = ttk.Label(
                frame, text=status_text, anchor="center", justify="center",
                wraplength=size + 32, style="Gallery.TLabel",
            )
            status.pack(fill="x", pady=(3, 0))
            card["status"] = status
            card["role"] = role_label
            self._gallery_cards[(context, texture_id)] = card
            self._style_gallery_card(card, texture_id in chosen)
            if context == "main":
                frame.bind(
                    "<Configure>",
                    lambda _event: self._schedule_gallery_thumbnail_visibility("main"),
                )
            for widget in (
                frame, image_canvas, name_label, file_label, info, role_label, status,
            ):
                if context == "main":
                    widget.bind("<MouseWheel>", self._gallery_mousewheel)
                    widget.bind(
                        "<Button-4>",
                        lambda _event: self.main_gallery_canvas.yview_scroll(-1, "units"),
                    )
                    widget.bind(
                        "<Button-5>",
                        lambda _event: self.main_gallery_canvas.yview_scroll(1, "units"),
                    )
                widget.bind(
                    "<Button-1>",
                    lambda event, item=texture_id, view=context: self._gallery_card_click(
                        view, item, event
                    ),
                )
                widget.bind(
                    "<Button-3>",
                    lambda event, item=texture_id, view=context: self._gallery_context_menu(
                        event, item, view
                    ),
                )
                widget.bind(
                    "<Button-2>",
                    lambda event, item=texture_id, view=context: self._gallery_context_menu(
                        event, item, view
                    ),
                )
            if context == "entity":
                for widget in (frame, image_canvas, name_label, file_label, info, role_label, status):
                    widget.bind(
                        "<Double-Button-1>",
                        lambda _event, item=texture_id: self._encyclopedia_select_main_texture_id(item),
                    )
        if context == "coverage":
            for _index, row in indexed_rows:
                self._queue_gallery_thumbnail(context, row["id"], row)
        elif context != "main":
            self._schedule_gallery_thumbnail_visibility(context)
        if context != "main":
            for column in range(columns):
                parent.columnconfigure(column, weight=1)

    def _layout_main_gallery(self) -> None:
        layout = getattr(self, "_main_gallery_layout", None)
        if not layout:
            return
        parent, canvas = self.main_gallery_contents, self.main_gallery_canvas
        if not parent.winfo_exists() or not canvas.winfo_exists():
            return
        rows = layout["rows"]
        width = max(parent.winfo_width(), self.thumbnail_size + 58)
        columns = max(1, min(6, width // (self.thumbnail_size + 42)))
        if columns != layout["columns"]:
            layout["columns"] = columns
            layout["heights"] = [self.thumbnail_size + 120] * (
                (len(rows) + columns - 1) // columns
            )
        heights = layout["heights"]
        for (context, _texture_id), card in list(self._gallery_cards.items()):
            if context == "main":
                row = card["index"] // columns
                heights[row] = max(heights[row], card["frame"].winfo_reqheight() + 8)
        offsets = [8]
        for height in heights:
            offsets.append(offsets[-1] + height)
        layout["offsets"] = offsets
        total_height = offsets[-1] + 8
        top = canvas.canvasy(0)
        viewport_height = max(1, canvas.winfo_height())
        base = max(0, int(top) - 1000)
        layout["base"] = base
        window_height = min(30000, viewport_height + 2000)
        if int(parent.cget("height")) != window_height:
            parent.configure(height=window_height)
        if layout.get("window_base") != base:
            layout["window_base"] = base
            canvas.coords(self._main_gallery_window, 0, base)
        region = (0, 0, width, total_height)
        if layout.get("region") != region:
            layout["region"] = region
            canvas.configure(scrollregion=region)
        bottom = top + viewport_height
        # Keep one complete row on either side of the viewport.
        first = max(0, next((i for i in range(len(heights))
                             if offsets[i + 1] >= top), len(heights) - 1) - 1)
        last = min(len(heights), next((i for i in range(first, len(heights))
                                      if offsets[i] > bottom), len(heights)) + 1)
        wanted = {row["id"] for row in rows[first * columns:last * columns]}
        for key in [key for key in self._gallery_cards
                    if key[0] == "main" and key[1] not in wanted]:
            self._gallery_cards.pop(key)["frame"].destroy()
        missing = [
            (index, rows[index])
            for index in range(first * columns, min(len(rows), last * columns))
            if ("main", rows[index]["id"]) not in self._gallery_cards
        ]
        if missing:
            self._populate_gallery_cards(
                "main", parent, missing, self._gallery_selection, layout["summaries"],
            )
        for index in range(first * columns, min(len(rows), last * columns)):
            card = self._gallery_cards[("main", rows[index]["id"])]
            position = ((index % columns) * width // columns + 4,
                        offsets[index // columns] + 4 - base)
            if card.get("position") != position:
                card["position"] = position
                card["frame"].place(x=position[0], y=position[1])

    def _gallery_parent_configured(
        self, _event: Any, context: str, parent: Any, canvas: Any
    ) -> None:
        if context == "main":
            self._schedule_gallery_thumbnail_visibility(context)
            return
        canvas.configure(scrollregion=canvas.bbox("all"))
        entries = self._gallery_entries.get(context, {})
        columns = max(1, min(6, max(parent.winfo_width(), 1) //
                             (self.thumbnail_size + 42)))
        for column in range(columns):
            parent.columnconfigure(column, weight=1)
        for index, texture_id in enumerate(entries):
            card = self._gallery_cards.get((context, texture_id))
            if card:
                card["index"] = index
                card["frame"].grid_configure(
                    row=index // columns, column=index % columns
                )
        self._schedule_gallery_thumbnail_visibility(context)

    def _gallery_scroll_changed(
        self, context: str, scrollbar: Any, first: str, last: str,
    ) -> None:
        scrollbar.set(first, last)
        self._schedule_gallery_thumbnail_visibility(context)

    def _draw_gallery_checkerboard(self, card: dict[str, Any]) -> None:
        background = "#202733" if self.dark_mode.get() else "#f5f7fb"
        color_a = "#303b49" if self.dark_mode.get() else "#e8edf4"
        color_b = "#252f3c" if self.dark_mode.get() else "#f0f3f8"
        canvas = card["canvas"]
        canvas.configure(background=background)
        canvas.delete("checkerboard")
        key = (card["size"], bool(self.dark_mode.get()))
        image = self._gallery_checkerboards.get(key)
        if image is None:
            width, height = card["canvas_width"], card["canvas_height"]
            image = tk.PhotoImage(master=self.root, width=width, height=height)
            image.put(color_b, to=(0, 0, width, height))
            square = max(12, card["size"] // 8)
            for row, y in enumerate(range(0, height, square)):
                for column, x in enumerate(range(0, width, square)):
                    if (row + column) % 2 == 0:
                        image.put(
                            color_a,
                            to=(
                                x, y, min(width, x + square),
                                min(height, y + square),
                            ),
                        )
            self._gallery_checkerboards[key] = image
        canvas.create_image(
            0, 0, image=image, anchor="nw", tags=("checkerboard",),
        )
        canvas.tag_lower("checkerboard")
        canvas.tag_raise("preview-content")

    def _style_gallery_card(self, card: dict[str, Any], selected: bool) -> None:
        dark = self.dark_mode.get()
        card["frame"].configure(
            background="#202733" if dark else "#ffffff",
            highlightthickness=2 if selected else 0,
            highlightbackground="#719ed3" if selected else
            ("#303b49" if dark else "#e6eaf0"),
            highlightcolor="#719ed3" if selected else
            ("#303b49" if dark else "#e6eaf0"),
        )

    def _gallery_card_click(self, context: str, texture_id: str, event: Any) -> None:
        if context == "entity":
            if self._encyclopedia_collection.exists(texture_id):
                table = self._encyclopedia_collection
                visible = list(table.get_children())
                anchor = getattr(self, "_encyclopedia_last_selected_id", None)
                if event.state & 0x0001 and anchor in visible:
                    first, last = sorted((visible.index(anchor), visible.index(texture_id)))
                    table.selection_set(*visible[first:last + 1])
                elif event.state & 0x0004:
                    if texture_id in table.selection():
                        table.selection_remove(texture_id)
                    else:
                        table.selection_add(texture_id)
                else:
                    table.selection_set(texture_id)
                self._encyclopedia_last_selected_id = texture_id
                self._encyclopedia_collection.focus(texture_id)
                self._encyclopedia_texture_selected()
            return
        if context == "coverage":
            self._set_current_main_selection((texture_id,))
            self.on_select()
            return
        visible = self._gallery_visible_ids
        old_selection = set(self._gallery_selection)
        if event.state & 0x0001 and self._gallery_last_selected_id in visible:
            start = visible.index(self._gallery_last_selected_id)
            end = visible.index(texture_id)
            self._gallery_selection = set(visible[min(start, end):max(start, end) + 1])
        elif event.state & 0x0004:
            if texture_id in old_selection:
                old_selection.remove(texture_id)
            else:
                old_selection.add(texture_id)
            self._gallery_selection = old_selection
        else:
            self._gallery_selection = {texture_id}
        self._gallery_last_selected_id = (
            texture_id if texture_id in self._gallery_selection
            else next(iter(self._gallery_selection), None)
        )
        if len((self._selected_texture_ids - set(visible)) | self._gallery_selection) > MAX_MANUAL_BULK_SELECTION:
            messagebox.showinfo(
                "Selection limit",
                f"Manual selection is limited to {MAX_MANUAL_BULK_SELECTION:,} textures.",
                parent=self.root,
            )
            self._gallery_selection = old_selection
            return
        for item in visible:
            card = self._gallery_cards.get(("main", item))
            if card:
                self._style_gallery_card(card, item in self._gallery_selection)
        self.main_gallery_canvas.focus_set()
        self.on_select()

    def _encyclopedia_toggle_gallery(self) -> None:
        self._gallery_entity_view = not self._gallery_entity_view
        if self._gallery_entity_view:
            self._encyclopedia_collection_pane.forget(
                self._encyclopedia_collection_table_frame
            )
            self._encyclopedia_collection_pane.add(
                self._encyclopedia_gallery_frame, weight=2
            )
            self._encyclopedia_collection_view_button.configure(text="Table view")
        else:
            self._encyclopedia_collection_pane.forget(self._encyclopedia_gallery_frame)
            self._encyclopedia_collection_pane.insert(
                0, self._encyclopedia_collection_table_frame, weight=2
            )
            self._encyclopedia_collection_view_button.configure(text="Gallery view")
        self._encyclopedia_load_collection(reset=True)

    def _encyclopedia_select_main_texture_id(self, texture_id: str) -> None:
        if self._encyclopedia_collection.exists(texture_id):
            self._encyclopedia_collection.selection_set(texture_id)
            self._encyclopedia_collection.focus(texture_id)
        self._encyclopedia_texture_selected()

    def _gallery_context_menu(self, event: Any, texture_id: str, context: str = "main") -> str:
        entry = self._gallery_entries[context].get(texture_id)
        if entry is None:
            return "break"
        menu = self.copy_menu
        menu.delete(0, "end")
        menu.add_command(
            label="Copy display name",
            command=lambda: self._copy_to_clipboard(entry.get("description") or entry["file_name"]),
        )
        menu.add_command(
            label="Copy PCSX2 filename",
            command=lambda: self._copy_to_clipboard(entry["file_name"]),
        )
        menu.add_command(
            label="Copy hash / filename stem",
            command=lambda: self._copy_to_clipboard(Path(entry["file_name"]).stem),
        )
        menu.add_command(
            label="Copy file SHA-256",
            state="normal" if entry.get("sha256") else "disabled",
            command=lambda: self._copy_to_clipboard(entry.get("sha256") or ""),
        )
        menu.add_separator()
        menu.add_command(
            label="Review LOD family",
            command=lambda: self.open_lod_review(texture_id),
        )
        menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def _gallery_move_selection(self, event: Any) -> str:
        if not self._gallery_visible_ids:
            return "break"
        selected = self._gallery_last_selected_id
        if selected not in self._gallery_selection or selected not in self._gallery_visible_ids:
            selected = next(
                (item for item in self._gallery_visible_ids if item in self._gallery_selection),
                self._gallery_visible_ids[0],
            )
        index = self._gallery_visible_ids.index(selected)
        columns = max(1, min(6, max(self.main_gallery_contents.winfo_width(), 1) //
                             (self.thumbnail_size + 42)))
        delta = {"Left": -1, "Right": 1, "Up": -columns, "Down": columns}.get(event.keysym, 0)
        next_index = max(0, min(len(self._gallery_visible_ids) - 1, index + delta))
        self._gallery_card_click("main", self._gallery_visible_ids[next_index], SimpleNamespace(state=0))
        layout = getattr(self, "_main_gallery_layout", None)
        if layout and layout["offsets"]:
            row = next_index // layout["columns"]
            top, bottom = layout["offsets"][row:row + 2]
            canvas = self.main_gallery_canvas
            viewport_top = canvas.canvasy(0)
            viewport_height = max(1, canvas.winfo_height())
            total = layout["offsets"][-1] + 8
            if top < viewport_top:
                canvas.yview_moveto(top / total)
            elif bottom > viewport_top + viewport_height:
                canvas.yview_moveto(max(0, bottom - viewport_height) / total)
        return "break"

    def _gallery_mousewheel(self, event: Any, canvas: Any = None) -> str:
        target = canvas or self.main_gallery_canvas
        delta = -1 if getattr(event, "delta", 0) > 0 else 1
        target.yview_scroll(delta, "units")
        return "break"

    def _toggle_gallery_view(self) -> None:
        if not self._confirm_detail_draft():
            self._restore_view_state()
            return
        if self.view_mode == "table":
            self._gallery_selection = set(self.table.selection())
        else:
            selected = [
                texture_id for texture_id in self._gallery_visible_ids
                if texture_id in self._gallery_selection and self.table.exists(texture_id)
            ]
            self.table.selection_remove(*self.table.selection())
            if selected:
                self.table.selection_set(*selected)
        self.view_mode = "table" if self.view_mode == "gallery" else "gallery"
        self._gallery_entity_view = self.view_mode == "gallery"
        self.gallery_button.configure(
            text="Table view" if self.view_mode == "gallery" else "Gallery view"
        )
        self.current_page = 1
        self._save_workspace_preferences()
        self.refresh()

    def _change_thumbnail_size(self, value: Any = None) -> None:
        try:
            requested = float(
                self.thumbnail_size_picker.get() if value is None else value
            )
        except (TypeError, ValueError, tk.TclError):
            return
        size = min(THUMBNAIL_SIZE_OPTIONS, key=lambda option: abs(option - requested))
        self.thumbnail_size_value.set(f"{size}px")
        if size == self.thumbnail_size:
            return
        pending = getattr(self, "_thumbnail_size_after", None)
        if pending is not None:
            try:
                self.root.after_cancel(pending)
            except tk.TclError:
                pass
        self._pending_thumbnail_size = size
        self._thumbnail_size_after = self.root.after(
            180, self._apply_thumbnail_size_change,
        )

    def _apply_thumbnail_size_change(self) -> None:
        self._thumbnail_size_after = None
        size = getattr(self, "_pending_thumbnail_size", self.thumbnail_size)
        if size == self.thumbnail_size:
            return
        self.thumbnail_size = size
        self._thumbnail_cache.clear()
        self._save_workspace_preferences()
        if self.view_mode == "gallery":
            self.refresh()
        if self._gallery_entity_view and getattr(self, "_encyclopedia_entity_id", None):
            self._encyclopedia_load_collection(reset=True)

    @staticmethod
    def _file_signature(path: Path) -> tuple[str, str]:
        def digest(candidate: Path) -> str:
            if not candidate.is_file():
                return ""
            value = hashlib.sha256()
            with candidate.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    value.update(block)
            return value.hexdigest()

        return digest(path), digest(Path(str(path) + "-wal"))

    @staticmethod
    def _working_database_from(source: Path | None = None) -> tuple[
        tempfile.TemporaryDirectory[str], SQLiteCatalog
    ]:
        temporary = tempfile.TemporaryDirectory(prefix="ps2tdb-working-")
        filename = Path(temporary.name) / "working.ps2tdb"
        try:
            if source is not None:
                sidecars = (Path(f"{source}-wal"), Path(f"{source}-shm"),
                            Path(f"{source}-journal"))
                immutable = not any(os.path.lexists(path) for path in sidecars)
                signature = TextureDatabaseApp._file_signature(source) if immutable else None
                uri = source.resolve().as_uri() + "?mode=ro"
                if immutable:
                    uri += "&immutable=1"
                read_only = sqlite3.connect(uri, uri=True)
                destination = sqlite3.connect(filename)
                try:
                    read_only.backup(destination)
                finally:
                    destination.close()
                    read_only.close()
                if immutable and (
                    any(os.path.lexists(path) for path in sidecars)
                    or TextureDatabaseApp._file_signature(source) != signature
                ):
                    raise ValueError(
                        "The database changed while it was being opened. Try again."
                    )
            catalog = SQLiteCatalog(filename)
            return temporary, catalog
        except BaseException:
            temporary.cleanup()
            raise

    def _install_working_database(self, source: Path | None = None) -> None:
        temporary, catalog = self._working_database_from(source)
        old_catalog = getattr(self, "sqlite_catalog", None)
        old_directory = getattr(self, "_sqlite_working_directory", None)
        self._close_conflict_review_workspaces()
        self._cancel_sqlite_query()
        if old_catalog is not None:
            self._stop_sqlite_background_tasks(old_catalog.filename, wait=True)
        if old_catalog is not None:
            self._discard_sqlite_undo_history(old_catalog)
            old_catalog.close()
        self._defer_sqlite_directory_cleanup(old_directory, old_catalog)
        self.sqlite_catalog = catalog
        self._sqlite_working_directory = temporary
        self._sqlite_dirty = False
        self._sqlite_undo_history = []
        self._sqlite_redo_history = []
        self._source_signature = self._file_signature(source) if source is not None else None
        self._saved_save_marker = (
            catalog.connection.total_changes,
            catalog.connection.execute("PRAGMA data_version").fetchone()[0],
        ) if source is not None else None

    def _build_ui(self) -> None:
        self.root.option_add("*Font", "TkDefaultFont 10")
        self.dark_mode = tk.BooleanVar(value=_read_dark_mode())
        self.style = ttk.Style(self.root)
        self._tooltip_windows = set()
        self.copy_menu = tk.Menu(self.root, tearoff=False)
        menu = tk.Menu(self.root)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="Open database…", command=self.open_database)
        file_menu.add_command(label="Save database", command=self.save_database)
        file_menu.add_command(label="Save database as…", command=self.save_as)
        file_menu.add_command(label="Save backup copy…", command=self.save_backup)
        file_menu.add_command(
            label="Automatic backup settings…", command=self.open_automatic_backup_settings,
        )
        file_menu.add_command(label="Restore backup to new database…", command=self.restore_backup)
        file_menu.add_command(label="Check database integrity…", command=self.check_database_integrity)
        file_menu.add_separator()
        file_menu.add_command(label="Import and merge database…", command=self.merge_database)
        file_menu.add_command(label="Load serial/title mapping…", command=self.load_serial_title_mapping)
        file_menu.add_command(label="Remember current title mapping…", command=self.remember_title_mapping)
        file_menu.add_command(label="Forget saved title mapping…", command=self.forget_title_mapping)
        file_menu.add_command(label="Compare database…", command=self.compare_database)
        file_menu.add_command(
            label="Review local file conflicts…", command=self._open_conflict_review_workspace,
        )
        file_menu.add_command(
            label="Export portable contribution…", command=self.export_contribution
        )
        file_menu.add_command(label="Export selected game database…", command=self.export_game_database)
        file_menu.add_command(
            label="Export selected records, folder, or games…",
            command=self.export_selected_data,
        )
        file_menu.add_command(label="Assign serial to selected game…", command=self.assign_game_serial)
        file_menu.add_command(label="Rename selected serial game…", command=self.rename_serial_group)
        file_menu.add_command(
            label="Correct selected release information…",
            command=self.correct_game_release,
        )
        file_menu.add_command(label="Export readable text report…", command=self.export_report)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.close)
        menu.add_cascade(label="File", menu=file_menu)
        edit_menu = tk.Menu(menu, tearoff=False)
        edit_menu.add_command(label="Undo supported catalog change", command=self.undo_catalog_change)
        edit_menu.add_command(label="Redo", command=self.redo_catalog_change)
        menu.add_cascade(label="Edit", menu=edit_menu)
        help_menu = tk.Menu(menu, tearoff=False)
        help_menu.add_command(
            label="Support the Creator — DeadOnTheInside",
            command=self.support_creator,
        )
        menu.add_cascade(label="Help", menu=help_menu)
        self._theme_menus = (menu, file_menu, edit_menu, help_menu, self.copy_menu)
        self.root.config(menu=menu)

        toolbar = ttk.Frame(self.root, padding=(10, 10, 10, 4))
        toolbar.pack(fill="x")
        self.navigation_toggle_button = ttk.Button(
            toolbar, text="☰", width=3, command=self._toggle_workspace_sidebar,
        )
        self.navigation_toggle_button.pack(side="left", padx=(0, 6))
        self._attach_tooltip(
            self.navigation_toggle_button, "Show or hide workspace navigation."
        )
        self._workspace_history: list[
            tuple[str, Callable[[], None], dict[str, Any]]
        ] = []
        self._workspace_forward_history: list[
            tuple[str, Callable[[], None], dict[str, Any]]
        ] = []
        self._workspace_current: tuple[
            str, Callable[[], None], dict[str, Any]
        ] | None = None
        self._workspace_navigating = False
        self.workspace_back_button = ttk.Button(
            toolbar, text="←", width=3, command=self._workspace_back,
        )
        self.workspace_back_button.pack(side="left")
        self._attach_tooltip(self.workspace_back_button, "Go back to the previous workspace.")
        self.workspace_forward_button = ttk.Button(
            toolbar, text="→", width=3, command=self._workspace_forward,
        )
        self.workspace_forward_button.pack(side="left", padx=(4, 12))
        self._attach_tooltip(
            self.workspace_forward_button, "Go forward to the next workspace."
        )
        self.workspace_home_button = ttk.Button(
            toolbar, text="Home",
            command=lambda: self._workspace_navigate(
                self._open_workspace_overview, "Overview"
            ),
        )
        self.workspace_home_button.pack(side="left", padx=(0, 10))
        self._attach_tooltip(self.workspace_home_button, "Open the workspace overview.")
        self.workspace_title = tk.StringVar(value="Overview")
        ttk.Label(
            toolbar, textvariable=self.workspace_title,
            style="WorkspaceTitle.TLabel",
        ).pack(side="left", fill="x", expand=True)
        self.theme_button = ttk.Button(toolbar, command=self.toggle_theme)
        self.theme_button.pack(side="right")
        self._update_theme_button()
        self._attach_tooltip(self.theme_button, "Switch between light and dark appearance.")

        catalog_searchbar = ttk.Frame(self.root, padding=(10, 4))
        catalog_searchbar.pack(fill="x")
        ttk.Label(catalog_searchbar, text="Global search").pack(side="left")
        self.universal_search_var = tk.StringVar()
        universal_search = ttk.Entry(
            catalog_searchbar, textvariable=self.universal_search_var,
        )
        universal_search.pack(side="left", fill="x", expand=True, padx=8)
        universal_search.bind("<Return>", lambda _event: self.run_universal_search())
        self._bind_copy_menu(universal_search, editable=True)
        self._attach_tooltip(
            universal_search,
            "Search across games, releases, entities, textures, tags, categories, roles, "
            "hashes, and PCSX2 identifiers.",
        )
        ttk.Button(
            catalog_searchbar, text="Search", command=self.run_universal_search,
            style="Accent.TButton",
        ).pack(side="left")
        ttk.Button(
            catalog_searchbar, text="Clear", command=self.clear_universal_search,
        ).pack(side="left", padx=(5, 0))

        self._texture_actions_frame = ttk.Frame(self.root, padding=(10, 4))
        self._texture_actions_primary = ttk.Frame(self._texture_actions_frame)
        self._texture_actions_primary.pack(fill="x")
        self._texture_actions_options = ttk.Frame(self._texture_actions_frame)
        self.scan_button = ttk.Button(
            self._texture_actions_primary, text="Scan folder…", command=self.scan_folder,
            style="Accent.TButton",
        )
        self.scan_button.pack(side="left")
        self.cancel_scan_button = ttk.Button(
            self._texture_actions_primary, text="Cancel", command=self.cancel_scan,
            state="disabled",
        )
        self.cancel_scan_button.pack(side="left", padx=(4, 0))
        self._attach_tooltip(
            self.cancel_scan_button,
            "Stop the active scan; partial results will not be added.",
        )
        self.scan_progress = ttk.Progressbar(
            self._texture_actions_primary, mode="indeterminate", length=72,
        )
        self.scan_progress.pack(side="left", padx=(8, 6))
        self._attach_tooltip(
            self.scan_progress,
            "Shows activity while scanning; the status bar reports files processed.",
        )
        self.quick_document_button = ttk.Button(
            self._texture_actions_primary, text="Document selection",
            command=self.open_quick_documentation,
            style="Accent.TButton",
        )
        self.quick_document_button.pack(side="left", padx=(12, 0))
        self.quick_document_button.state(["disabled"])
        self._attach_tooltip(
            self.quick_document_button,
            "Document the selected texture(s): name, description, categories, entities, roles, tags and folders. Ctrl+D.",
        )
        self.gallery_button = ttk.Button(
            self._texture_actions_primary,
            text="Table view" if self.view_mode == "gallery" else "Gallery view",
            command=self._toggle_gallery_view,
        )
        self.gallery_button.pack(side="left", padx=(8, 0))
        self._attach_tooltip(
            self.gallery_button,
            "Switch between the advanced texture table and a local-preview gallery.",
        )
        self.gallery_metadata_var = tk.BooleanVar(value=self.show_gallery_metadata)
        self.gallery_metadata_check = ttk.Checkbutton(
            self._texture_actions_options, text="Show details",
            variable=self.gallery_metadata_var, command=self._toggle_gallery_metadata,
        )
        self.gallery_metadata_check.pack(side="left", padx=(8, 2))
        ttk.Label(self._texture_actions_options, text="Thumbnail").pack(
            side="left", padx=(8, 3),
        )
        self.thumbnail_size_value = tk.StringVar(value=f"{self.thumbnail_size}px")
        self.thumbnail_size_picker = ttk.Scale(
            self._texture_actions_options,
            from_=min(THUMBNAIL_SIZE_OPTIONS),
            to=max(THUMBNAIL_SIZE_OPTIONS),
            command=self._change_thumbnail_size,
            length=104,
        )
        self.thumbnail_size_picker.set(self.thumbnail_size)
        self.thumbnail_size_picker.pack(side="left")
        ttk.Label(
            self._texture_actions_options, textvariable=self.thumbnail_size_value,
        ).pack(side="left", padx=(2, 0))
        self._attach_tooltip(
            self.thumbnail_size_picker,
            "Choose the maximum gallery thumbnail size in pixels.",
        )
        self.inspector_toggle_button = ttk.Button(
            self._texture_actions_primary, text="Hide inspector",
            command=self._toggle_workspace_inspector,
        )
        self.inspector_toggle_button.pack(side="left", padx=(8, 0))
        self.toolbar_options_button = ttk.Button(
            self._texture_actions_primary,
            text="View options ▾" if not self._toolbar_options_visible else "View options ▴",
            command=self._toggle_toolbar_options,
        )
        self.toolbar_options_button.pack(side="right")
        if self._toolbar_options_visible:
            self._texture_actions_options.pack(fill="x", pady=(3, 0))
        self._texture_actions_frame.pack(fill="x")
        self._attach_tooltip(
            self.gallery_metadata_check,
            "Show filenames, dimensions, image characteristics, and usage metadata.",
        )
        self._attach_tooltip(
            self.toolbar_options_button,
            "Show or hide thumbnail, metadata and local scanning options.",
        )

        self._workspace_sidebar = ttk.Frame(self.root, padding=(8, 8), style="Sidebar.TFrame")
        self._workspace_sidebar.pack(side="left", fill="y")
        self._sidebar_toggle_button = ttk.Button(
            self._workspace_sidebar, text="☰  Navigation", command=self._toggle_workspace_sidebar
        )
        self._sidebar_toggle_button.pack(fill="x")
        self._sidebar_contents = ttk.Frame(self._workspace_sidebar, style="Sidebar.TFrame")
        self._sidebar_contents.pack(fill="both", expand=True, pady=(8, 0))
        ttk.Label(
            self._sidebar_contents, text="LIBRARY", style="SidebarHeading.TLabel"
        ).pack(anchor="w", pady=(2, 4))
        self._workspace_nav_buttons: dict[str, ttk.Button] = {}
        for label, command in (
            ("Home", self._open_workspace_overview),
            ("Review Center", self._open_review_center),
            ("Games", self.open_game_library),
            ("Encyclopedia", self.open_encyclopedia),
            ("Textures", self._navigate_textures),
            ("Collections", self.open_collections),
            ("Review Queue", self.open_unclassified),
        ):
            button = ttk.Button(
                self._sidebar_contents, text=label, style="Nav.TButton",
                command=lambda action=command, name=label: self._workspace_navigate(
                    action, name
                ),
            )
            button.pack(fill="x", pady=1)
            self._workspace_nav_buttons[label] = button
        ttk.Label(
            self._sidebar_contents, text="TOOLS", style="SidebarHeading.TLabel"
        ).pack(anchor="w", pady=(10, 4))
        for label, command in (
            ("Identify Texture", self.open_reverse_image_search),
            ("Catalog corrections…", self.open_catalog_corrections),
            ("LOD families", self.open_lod_review),
            ("Organize Files", self.open_organization_workspace),
            ("Live Monitoring", self.open_monitoring_workspace),
            ("Import & Share", self.open_community_databases),
        ):
            button = ttk.Button(
                self._sidebar_contents, text=label, style="Nav.TButton",
                command=command,
            )
            button.pack(fill="x", pady=1)
            if label == "Catalog corrections…":
                self._attach_tooltip(
                    button, "Review generated descriptions and source-folder classifications safely.",
                )
            elif label == "LOD families":
                self._attach_tooltip(
                    button, "Review related texture variants, levels of detail, and conflicts.",
                )
        ttk.Label(
            self._sidebar_contents, text="ADDITIONAL", style="SidebarHeading.TLabel"
        ).pack(anchor="w", pady=(8, 4))
        settings_menu = tk.Menu(self.root, tearoff=False)
        review_menu = tk.Menu(settings_menu, tearoff=False)
        for label, command in (
            ("Replacement coverage…", self.open_texture_coverage),
            ("Generate missing fingerprints…", self.generate_missing_fingerprints),
            ("Review catalog corrections…", self.open_catalog_corrections),
        ):
            review_menu.add_command(label=label, command=command)
        self._fingerprint_auto_after_scan = tk.BooleanVar(
            master=self.root,
            value=bool(self._workspace_preferences.get(
                "fingerprint_auto_after_scan", False,
            )),
        )

        def save_fingerprint_preference() -> None:
            self._workspace_preferences["fingerprint_auto_after_scan"] = (
                self._fingerprint_auto_after_scan.get()
            )
            self._save_workspace_preferences()

        review_menu.add_checkbutton(
            label="Auto-fingerprint after successful scans",
            variable=self._fingerprint_auto_after_scan,
            command=save_fingerprint_preference,
        )
        settings_menu.add_cascade(label="Review & identification", menu=review_menu)
        appearance_menu = tk.Menu(settings_menu, tearoff=False)
        appearance_menu.add_command(label="Switch theme", command=self.toggle_theme)
        appearance_menu.add_command(
            label="Reset workspace layout", command=self.reset_workspace_layout,
        )
        settings_menu.add_cascade(label="Appearance & layout", menu=appearance_menu)
        safety_menu = tk.Menu(settings_menu, tearoff=False)
        safety_menu.add_command(
            label="Automatic backups…", command=self.open_automatic_backup_settings,
        )
        safety_menu.add_command(label="Restore backup…", command=self.restore_backup)
        safety_menu.add_command(
            label="Check catalog integrity…", command=self.check_database_integrity,
        )
        settings_menu.add_cascade(label="Data safety", menu=safety_menu)
        ttk.Menubutton(
            self._sidebar_contents, text="Settings", menu=settings_menu,
        ).pack(fill="x", pady=1)
        ttk.Button(
            self._sidebar_contents, text="Help", style="Nav.TButton",
            command=lambda: messagebox.showinfo(
                "Workspace help",
                "Games — browse distinct releases, open a game overview, and "
                "jump to that release's textures or encyclopedia.\n\n"
                "Textures — use the gallery or table, select a texture to open "
                "its inspector, and save documentation without renaming its file.\n\n"
                "Collections — browse folders and semantic collections; opening "
                "a collection keeps its game/release scope where available.\n\n"
                "Encyclopedia — search entities, filter by game or category, and "
                "open linked textures from an entity's collection.\n\n"
                "Review Queue — inspect suggested classifications and catalog "
                "corrections before applying them.\n\n"
                "Copy — right-click a table cell or row; Ctrl+C (Cmd+C on macOS) "
                "copies selected rows.\n\n"
                "Your catalog and texture files stay local. Cover downloads are "
                "optional and start only when you request them.",
                parent=self.root,
            ),
        ).pack(fill="x", pady=1)
        ttk.Button(
            self._sidebar_contents, text="Support Creator", style="Nav.TButton",
            command=self.support_creator,
        ).pack(fill="x", pady=1)

        self._workspace_sidebar_width = self._workspace_preferences.get(
            "sidebar_width", 176
        )
        self._workspace_sidebar.configure(width=self._workspace_sidebar_width)
        self._workspace_sidebar.pack_propagate(False)
        self._sidebar_resize_handle = tk.Frame(
            self.root, width=4, cursor="sb_h_double_arrow",
            background="#364252" if self.dark_mode.get() else "#dce2eb",
        )
        self._sidebar_resize_handle.pack(side="left", fill="y")
        self._sidebar_resize_handle.bind("<ButtonPress-1>", self._start_sidebar_resize)
        self._sidebar_resize_handle.bind("<B1-Motion>", self._resize_sidebar)
        self._sidebar_resize_handle.bind("<ButtonRelease-1>", self._finish_sidebar_resize)
        if not self._workspace_sidebar_visible:
            self._sidebar_contents.pack_forget()
            self._workspace_sidebar.pack_forget()
            self._sidebar_resize_handle.pack_forget()
            self.navigation_toggle_button.configure(text="☰")

        ttk.Label(
            self._texture_actions_options, text="Scan options:",
        ).pack(side="left", padx=(10, 2))
        self.include_replacements = tk.BooleanVar(value=False)
        replacements = ttk.Checkbutton(
            self._texture_actions_options, text="Replacements",
            variable=self.include_replacements,
        )
        replacements.pack(side="left", padx=(2, 2))
        self._attach_tooltip(
            replacements, "Include replacement folders unless Dumps only is checked."
        )
        self.dumps_only = tk.BooleanVar(value=False)
        dumps_only = ttk.Checkbutton(
            self._texture_actions_options, text="Dumps only", variable=self.dumps_only,
        )
        dumps_only.pack(side="left", padx=(2, 2))
        self._attach_tooltip(
            dumps_only,
            "Scan only recognized dump/organized folders. Overrides Include replacements.",
        )
        self.force_rescan = tk.BooleanVar(value=False)
        force_rescan = ttk.Checkbutton(
            self._texture_actions_options, text="Force rescan", variable=self.force_rescan,
        )
        force_rescan.pack(side="left", padx=(2, 2))
        self._attach_tooltip(
            force_rescan,
            "Ignore cached file metadata and recompute image metadata and hashes.",
        )
        folder_rules_button = ttk.Button(
            self._texture_actions_options, text="Folder rules…",
            command=self._manage_folder_classification_rules,
        )
        folder_rules_button.pack(side="left", padx=(8, 2))
        self._attach_tooltip(
            folder_rules_button,
            "Review exact folder-name rules used to classify scanned files.",
        )
        ttk.Button(
            self._texture_actions_options, text="Review folder categories…",
            command=self._review_semantic_folder_categories,
        ).pack(side="left", padx=(2, 2))
        ttk.Button(
            self._texture_actions_options, text="Semantic rules…",
            command=self._manage_semantic_folder_rules,
        ).pack(side="left", padx=(2, 2))
        ttk.Button(
            self._texture_actions_options, text="Review file conflicts…",
            command=self._open_conflict_review_workspace,
        ).pack(side="left", padx=(2, 2))

        searchbar = ttk.Frame(self.root, padding=(10, 4))
        searchbar.pack(fill="x")
        ttk.Label(searchbar, text="Filter textures").pack(side="left")
        self.search_var = tk.StringVar()
        search = ttk.Entry(searchbar, textvariable=self.search_var)
        search.pack(side="left", fill="x", expand=True, padx=(8, 0))
        self._attach_tooltip(search, "Search game names, filenames, hashes, tags, and descriptions.")
        self._bind_copy_menu(search, editable=True)
        _trace_owned_variable(self.root, self.search_var, "write", self._search_changed)
        self.missing_serial_only = tk.BooleanVar(value=False)
        self.missing_serial_button = ttk.Checkbutton(
            searchbar, text="Missing serial only", variable=self.missing_serial_only,
            command=self.reset_page,
        )
        self.missing_serial_button.pack(side="left", padx=(8, 0))
        self._attach_tooltip(
            self.missing_serial_button, "Show only records without a game serial."
        )
        self.clear_filters_button = ttk.Button(
            searchbar, text="Clear filters", command=self.clear_filters
        )
        self.clear_filters_button.pack(side="left", padx=(8, 0))
        self._attach_tooltip(
            self.clear_filters_button, "Clear the search and all filters."
        )

        filters = ttk.Frame(self.root, padding=(10, 0, 10, 4))
        self._texture_filters_frame = filters
        ttk.Label(filters, text="Game").pack(side="left")
        self.game_filter = ttk.Combobox(filters, state="readonly", width=18)
        self.game_filter.pack(side="left", padx=(8, 0))
        self.game_filter.bind("<<ComboboxSelected>>", lambda _event: self.reset_page())
        self._attach_tooltip(self.game_filter, "Filter textures by game.")
        self._bind_copy_menu(self.game_filter)
        ttk.Label(filters, text="Release").pack(side="left", padx=(10, 0))
        self.release_filter = ttk.Combobox(
            filters, state="readonly", width=19, values=["All releases"],
        )
        self.release_filter.set("All releases")
        self.release_filter.pack(side="left", padx=(8, 0))
        self.release_filter.bind("<<ComboboxSelected>>", lambda _event: self.reset_page())
        self._attach_tooltip(
            self.release_filter, "Filter to one exact regional release or revision."
        )
        self._bind_copy_menu(self.release_filter)
        ttk.Label(filters, text="Folder").pack(side="left", padx=(10, 0))
        self.folder_filter = ttk.Combobox(filters, state="readonly", width=18)
        self.folder_filter.pack(side="left", padx=(8, 0))
        self.folder_filter.bind("<<ComboboxSelected>>", lambda _event: self.reset_page())
        self._attach_tooltip(self.folder_filter, "Filter textures by database folder.")
        self._bind_copy_menu(self.folder_filter)
        ttk.Label(filters, text="Dimensions").pack(side="left", padx=(10, 0))
        self.dimension_filter = ttk.Combobox(
            filters, state="readonly", width=11, values=DIMENSION_FILTERS
        )
        self.dimension_filter.set(DIMENSION_FILTERS[0])
        self.dimension_filter.pack(side="left", padx=(8, 0))
        self.dimension_filter.bind("<<ComboboxSelected>>", lambda _event: self.reset_page())
        self._attach_tooltip(self.dimension_filter, "Filter textures by shape: square, landscape, portrait, or unknown.")
        self._bind_copy_menu(self.dimension_filter)
        self.texture_filters_button = ttk.Button(
            searchbar,
            text="Filters ▴" if self._texture_filters_visible else "Filters ▾",
            command=self._toggle_texture_filters,
        )
        self.texture_filters_button.pack(side="left", padx=(8, 0))
        self._attach_tooltip(
            self.texture_filters_button,
            "Show or hide game, release, folder and dimensions filters.",
        )

        pane = ttk.Panedwindow(self.root, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=8)
        left = ttk.Frame(pane)
        self._texture_list_pane = left
        details = ttk.Frame(pane)
        pane.add(left, weight=3)
        pane.add(details, weight=1)
        self._workspace_pane = pane
        self._workspace_inspector = details
        self._workspace_pane_configured_width: int | None = None
        pane.bind("<Configure>", self._workspace_pane_resized, add="+")
        if not self._workspace_inspector_visible:
            pane.forget(details)
            self.inspector_toggle_button.configure(text="Show inspector")
        preview_header = ttk.Frame(details, padding=(10, 8, 10, 2))
        preview_header.pack(fill="x")
        ttk.Label(
            preview_header, text="Texture inspector",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w", pady=(0, 6))
        self._detail_preview_canvas = tk.Canvas(
            preview_header, height=132, highlightthickness=0, borderwidth=0,
        )
        self._detail_preview_canvas.pack(fill="x")
        self._detail_preview_canvas.bind(
            "<Configure>",
            lambda event: self._preview_canvas_resized(event, "main-detail"),
        )
        self._detail_action_bar = ttk.Frame(preview_header)
        self._detail_action_bar.pack(fill="x", pady=(5, 0))
        self._detail_action_bar.columnconfigure((0, 1), weight=1)
        self.save_detail_button = ttk.Button(
            self._detail_action_bar, text="Save documentation",
            command=self.save_details,
        )
        self.save_detail_button.grid(row=0, column=0, sticky="ew", padx=(0, 3), pady=2)
        self.save_detail_next_button = ttk.Button(
            self._detail_action_bar, text="Save and next →",
            command=self._save_detail_and_next,
        )
        self.save_detail_next_button.grid(row=0, column=1, sticky="ew", padx=(3, 0), pady=2)
        self.discard_detail_button = ttk.Button(
            self._detail_action_bar, text="Discard changes",
            command=self._discard_detail_draft,
        )
        self.discard_detail_button.grid(row=1, column=0, sticky="ew", padx=(0, 3), pady=2)
        self.more_documentation_button = ttk.Button(
            self._detail_action_bar, text="Batch / presets…",
            command=self.open_quick_documentation,
        )
        self.more_documentation_button.grid(row=1, column=1, sticky="ew", padx=(3, 0), pady=2)
        self._detail_action_buttons = (
            self.save_detail_button, self.save_detail_next_button,
            self.discard_detail_button, self.more_documentation_button,
        )
        self._detail_action_labels = (
            ("Save documentation", "Save"),
            ("Save and next →", "Next →"),
            ("Discard changes", "Discard"),
            ("Batch / presets…", "Batch…"),
        )
        self._detail_action_compact = None
        self._detail_action_bar.bind(
            "<Configure>", self._resize_detail_action_labels, add="+",
        )
        for button in self._detail_action_buttons:
            button.state(["disabled"])
        self._detail_preview_image = None
        self._set_preview_canvas_text(
            self._detail_preview_canvas, "Select a texture for a local preview."
        )
        self.detail_canvas = tk.Canvas(details, width=310, highlightthickness=0)
        detail_scroll = ttk.Scrollbar(details, orient="vertical", command=self.detail_canvas.yview)
        detail_scroll.pack(side="right", fill="y")
        self.detail_canvas.configure(yscrollcommand=detail_scroll.set)
        self.detail_canvas.pack(fill="both", expand=True)
        right = ttk.Frame(self.detail_canvas, padding=10)
        content = self.detail_canvas.create_window(0, 0, anchor="nw", window=right)
        self.detail_canvas.bind(
            "<Configure>", lambda e: self.detail_canvas.itemconfigure(content, width=e.width)
        )
        right.bind("<Configure>", lambda e: self.detail_canvas.configure(
            scrollregion=self.detail_canvas.bbox("all")
        ))
        self.detail_tabs = ttk.Notebook(right)
        self.detail_tabs.pack(fill="both", expand=True)
        self.detail_overview_tab = ttk.Frame(self.detail_tabs, padding=10)
        self.detail_edit_tab = ttk.Frame(self.detail_tabs, padding=10)
        self.detail_versions_tab = ttk.Frame(self.detail_tabs, padding=10)
        self.detail_advanced_tab = ttk.Frame(self.detail_tabs, padding=10)
        for tab, title in (
            (self.detail_overview_tab, "Details"),
            (self.detail_edit_tab, "Edit"),
            (self.detail_versions_tab, "Versions"),
            (self.detail_advanced_tab, "Advanced"),
        ):
            self.detail_tabs.add(tab, text=title)
        self.detail_tabs.bind(
            "<<NotebookTabChanged>>", lambda _event: self._save_workspace_preferences(),
            add="+",
        )
        columns = ("game", "file", "size", "alpha", "file_status", "folder")
        self.column_labels = {
            "game": "Game",
            "file": "Texture",
            "size": "Dimensions",
            "alpha": "Alpha",
            "file_status": "Source file",
            "folder": "Database folder",
        }
        self.table = ttk.Treeview(left, columns=columns, show="headings", selectmode="extended")
        for column, title, width in (
            ("game", "Game", 150), ("file", "Texture", 210), ("size", "Dimensions", 90),
            ("alpha", "Alpha", 65), ("file_status", "Source file", 80),
            ("folder", "Database folder", 150),
        ):
            self.table.heading(column, text=title, command=lambda col=column: self.sort_by(col))
            self.table.column(column, width=width, minwidth=55)
        scrollbar = ttk.Scrollbar(left, orient="vertical", command=self.table.yview)
        horizontal = ttk.Scrollbar(left, orient="horizontal", command=self.table.xview)
        self.table_scrollbar = scrollbar
        self.table_horizontal_scrollbar = horizontal
        self.table.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.table.grid(row=0, column=0, sticky="nsew")
        self.main_gallery_frame = ttk.Frame(left)
        self.main_gallery_canvas = tk.Canvas(
            self.main_gallery_frame, highlightthickness=0, borderwidth=0
        )
        gallery_scrollbar = ttk.Scrollbar(
            self.main_gallery_frame, orient="vertical",
            command=self.main_gallery_canvas.yview,
        )
        self.main_gallery_canvas.configure(
            yscrollcommand=lambda first, last: self._gallery_scroll_changed(
                "main", gallery_scrollbar, first, last,
            )
        )
        gallery_scrollbar.pack(side="right", fill="y")
        self.main_gallery_canvas.pack(side="left", fill="both", expand=True)
        self.main_gallery_contents = ttk.Frame(self.main_gallery_canvas, padding=8)
        self._main_gallery_window = self.main_gallery_canvas.create_window(
            0, 0, anchor="nw", window=self.main_gallery_contents
        )
        self.main_gallery_canvas.bind(
            "<Configure>",
            lambda event: self.main_gallery_canvas.itemconfigure(
                self._main_gallery_window, width=event.width
            ),
        )
        self.main_gallery_contents.bind(
            "<Configure>",
            lambda event: self._gallery_parent_configured(
                event, "main", self.main_gallery_contents, self.main_gallery_canvas
            ),
        )
        self.main_gallery_frame.grid(row=0, column=0, sticky="nsew")
        self.main_gallery_frame.grid_remove()
        self.main_gallery_canvas.bind("<Alt-Left>", self._previous_page_shortcut)
        self.main_gallery_canvas.bind("<Alt-Right>", self._next_page_shortcut)
        self.main_gallery_canvas.bind("<Left>", self._gallery_move_selection)
        self.main_gallery_canvas.bind("<Right>", self._gallery_move_selection)
        self.main_gallery_canvas.bind("<Up>", self._gallery_move_selection)
        self.main_gallery_canvas.bind("<Down>", self._gallery_move_selection)
        self.main_gallery_canvas.bind("<Control-c>", self._copy_selected_table_row)
        self.main_gallery_canvas.bind("<Command-c>", self._copy_selected_table_row)
        self.main_gallery_canvas.bind("<MouseWheel>", self._gallery_mousewheel)
        self.main_gallery_canvas.bind(
            "<Button-4>", lambda _event: self.main_gallery_canvas.yview_scroll(-1, "units")
        )
        self.main_gallery_canvas.bind(
            "<Button-5>", lambda _event: self.main_gallery_canvas.yview_scroll(1, "units")
        )
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.table.bind("<<TreeviewSelect>>", self.on_select)
        self.table.bind("<Button-3>", self._table_context_menu)
        self.table.bind("<Button-2>", self._table_context_menu)
        self.table.bind("<Control-1>", self._table_context_menu)
        self.table.bind("<Control-c>", self._copy_selected_table_row)
        self.table.bind("<Command-c>", self._copy_selected_table_row)
        self.table.bind("<Alt-Left>", self._previous_page_shortcut)
        self.table.bind("<Alt-Right>", self._next_page_shortcut)
        self._attach_tooltip(
            self.table, "Right-click to copy a cell or row. Ctrl+C (Cmd+C on macOS) copies the "
            "selected row; Ctrl/Shift select multiple rows; Alt-Left/Alt-Right changes pages."
        )
        selection_tools = ttk.Frame(left, padding=(4, 4))
        selection_tools.grid(row=1, column=0, columnspan=2, sticky="ew")
        select_page_button = ttk.Button(
            selection_tools, text="Select page", command=self.select_current_page,
        )
        select_page_button.pack(side="left")
        self._attach_tooltip(
            select_page_button, "Select only the texture rows visible on this page."
        )
        select_matching_button = ttk.Button(
            selection_tools, text="Select all matching", command=self.select_all_matching
        )
        select_matching_button.pack(side="left", padx=4)
        self._attach_tooltip(
            select_matching_button,
            "Select every texture matching the current filters, across all pages.",
        )
        clear_selection_button = ttk.Button(
            selection_tools, text="Clear selection", command=self.clear_bulk_selection,
        )
        clear_selection_button.pack(side="left")
        self._attach_tooltip(clear_selection_button, "Clear the current multi-selection.")
        self.bulk_edit_button = ttk.Button(
            selection_tools, text="Bulk edit…", command=self.bulk_edit_selected,
        )
        self.bulk_edit_button.pack(side="left", padx=4)
        self.bulk_edit_button.state(["disabled"])
        self._attach_tooltip(
            self.bulk_edit_button,
            "Edit shared documentation fields for selected textures. Select rows first; "
            "choose Select all matching to include filtered records on other pages.",
        )
        self.selection_status = tk.StringVar(value="0 selected")
        selection_count = ttk.Label(selection_tools, textvariable=self.selection_status)
        selection_count.pack(side="right")
        self._attach_tooltip(
            selection_count, "Number of texture records selected for bulk actions."
        )
        self._attach_tooltip(
            selection_tools, "Select this page or all database records matching current filters."
        )
        paging = ttk.Frame(left, padding=(4, 6))
        paging.grid(row=2, column=0, columnspan=2, sticky="ew")
        self.previous_page_button = ttk.Button(paging, text="← Previous", command=self.previous_page)
        self.previous_page_button.pack(side="left")
        self._attach_tooltip(self.previous_page_button, "Show the previous page of textures.")
        self.page_status = tk.StringVar()
        ttk.Label(paging, textvariable=self.page_status, anchor="center").pack(
            side="left", fill="x", expand=True
        )
        ttk.Label(paging, text="Rows:").pack(side="left", padx=(8, 3))
        self.page_size_picker = ttk.Combobox(
            paging,
            state="readonly",
            width=5,
            values=[str(size) for size in PAGE_SIZE_OPTIONS],
        )
        self.page_size_picker.set(str(self.page_size))
        self.page_size_picker.bind("<<ComboboxSelected>>", self.change_page_size)
        self.page_size_picker.pack(side="left")
        self._attach_tooltip(self.page_size_picker, "Choose how many textures to show on each page.")
        self._bind_copy_menu(self.page_size_picker)
        self.next_page_button = ttk.Button(paging, text="Next →", command=self.next_page)
        self.next_page_button.pack(side="right")
        self._attach_tooltip(self.next_page_button, "Show the next page of textures.")

        inspection_controls = ttk.Frame(self.detail_overview_tab)
        inspection_controls.pack(fill="x", pady=(0, 8))
        inspection_controls.columnconfigure((0, 1), weight=1)
        ttk.Button(
            inspection_controls, text="Edit documentation",
            command=lambda: self.detail_tabs.select(self.detail_edit_tab),
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Button(
            inspection_controls, text="Inspect image", command=self.show_texture_inspector,
        ).grid(row=1, column=0, sticky="ew", padx=(0, 3))
        ttk.Button(
            inspection_controls, text="Atlas regions", command=self.show_atlas_annotations,
        ).grid(row=1, column=1, sticky="ew", padx=(3, 0))
        classification = ttk.LabelFrame(
            self.detail_overview_tab, text="Classification and usage", padding=6,
        )
        classification.pack(fill="x", pady=(0, 8))
        self._detail_classification = tk.StringVar(value="No categories or entity associations.")
        classification_label = ttk.Label(
            classification, textvariable=self._detail_classification,
            wraplength=340, justify="left",
        )
        classification_label.pack(anchor="w", fill="x")
        self._bind_copy_menu(classification_label)
        self._attach_tooltip(
            classification_label,
            "Saved categories, entity associations, texture roles, and usage contexts.",
        )
        self.detail_vars = {
            name: tk.StringVar()
            for name in (
                "game", "game_serial", "display_name", "description", "tags",
                "folder", "alpha_behavior", "category", "entity", "role",
                "usage_context", "confirmation_status", "variant",
            )
        }
        for label, field in (
            ("Display name", "display_name"),
            ("Description", "description"),
            ("Game", "game"),
            ("Tags", "tags"),
            ("Virtual folder", "folder"),
        ):
            ttk.Label(
                self.detail_overview_tab, text=label,
                font=("TkDefaultFont", 9, "bold"),
            ).pack(anchor="w", pady=(6, 0))
            ttk.Label(
                self.detail_overview_tab, textvariable=self.detail_vars[field],
                wraplength=340, justify="left",
            ).pack(anchor="w", fill="x")
        self._detail_loading = False
        self._detail_saved_category = ""
        self._detail_saved_entity = ""
        self._detail_saved_role = "Unspecified"
        self._detail_saved_usage = ""
        for name in ("category", "entity", "role", "usage_context"):
            _trace_owned_variable(
                self.root, self.detail_vars[name], "write", self._detail_classification_changed,
            )
        self.reference_vars = {
            name: tk.StringVar()
            for name in ("filename", "texture_stem", "sha256", "source_kind", "serial_candidates",
                         "title_conflicts", "pcsx2_identifier", "decoded_pixel_hash",
                         "rgb_hash", "alpha_hash", "perceptual_hash", "image_format",
                         "release_evidence")
        }
        self.detail_entries: dict[str, ttk.Entry] = {}
        self._advanced_details_visible = False
        self._advanced_details_button = ttk.Button(
            self.detail_advanced_tab, text="Show advanced identifiers ▸",
            command=self._toggle_advanced_details,
        )
        self._advanced_details_button.pack(anchor="w", pady=(0, 6))
        reference = ttk.LabelFrame(
            self.detail_advanced_tab, text="Texture identifiers · right-click to copy",
            padding=8,
        )
        self._advanced_details_frame = reference
        reference.columnconfigure(1, weight=1)
        for row, (name, label) in enumerate((
            ("filename", "Filename"),
            ("texture_stem", "Hash / stem"),
            ("sha256", "File SHA-256"),
            ("source_kind", "Source kind"),
            ("serial_candidates", "Folder serial candidates"),
            ("title_conflicts", "Bundled title conflicts"),
            ("pcsx2_identifier", "PCSX2 replacement identifier"),
            ("decoded_pixel_hash", "Decoded image hash"),
            ("rgb_hash", "RGB hash"),
            ("alpha_hash", "Alpha hash"),
            ("perceptual_hash", "Perceptual hash"),
            ("image_format", "Image format"),
            ("release_evidence", "Release evidence"),
        )):
            ttk.Label(reference, text=label).grid(row=row, column=0, sticky="w", padx=(0, 6))
            variable = self.reference_vars[name]
            value = ttk.Entry(reference, width=10, textvariable=variable, state="readonly")
            value.grid(row=row, column=1, sticky="ew", pady=2)
            copy_button = ttk.Button(
                reference, text="Copy", width=5,
                command=lambda var=variable: self._copy_to_clipboard(var.get()),
            )
            copy_button.grid(row=row, column=2, padx=(4, 0))
            self._attach_tooltip(copy_button, f"Copy the {label.lower()} to the clipboard.")
            self._bind_copy_menu(value)
            tooltip = (
                "Filename without the extension; often the PCSX2 texture hash."
                if name == "texture_stem" else
                "Unverified serials found in parent folders only; this display does not modify the saved serial."
                if name == "serial_candidates" else
                "Unverified conflicting bundled titles for the saved serial. Display only; "
                "review before changing the game name."
                if name == "title_conflicts" else
                f"Select and copy the {label.lower()}."
            )
            self._attach_tooltip(value, tooltip)
        documentation = ttk.LabelFrame(
            self.detail_edit_tab, text="Texture documentation", padding=8,
        )
        documentation.pack(fill="x", pady=(0, 8))
        ttk.Label(
            documentation,
            text="New classifications start unverified. Blank category/entity values preserve existing links.",
            style="Hint.TLabel", wraplength=320, justify="left",
        ).pack(anchor="w", pady=(0, 6))
        for name, label in (
            ("display_name", "Display name"),
            ("description", "Description"),
            ("tags", "Tags (comma-separated)"),
            ("folder", "Virtual folder"),
        ):
            ttk.Label(documentation, text=label).pack(anchor="w")
            entry = ttk.Entry(documentation, textvariable=self.detail_vars[name])
            entry.pack(fill="x", pady=(2, 6))
            self.detail_entries[name] = entry
            self._bind_copy_menu(entry, editable=True)
            self._attach_tooltip(entry, f"Edit {label.lower()}.")

        database = self._active_sqlite_catalog()
        self._detail_category_choices = (
            database.categories() if database is not None else []
        )
        self._detail_entity_choices = (
            database.search_entities(limit=100)[0] if database is not None else []
        )
        self._detail_recent_values = (
            database.recent_documentation_values() if database is not None else {}
        )
        self._detail_category_labels: dict[str, str] = {}
        self._detail_entity_labels: dict[str, str] = {}
        self.detail_entity_type = tk.StringVar(value="")
        ttk.Label(documentation, text="Category").pack(anchor="w")
        category_row = ttk.Frame(documentation)
        category_row.pack(fill="x", pady=(2, 6))
        self.detail_category_picker = ttk.Combobox(
            category_row, textvariable=self.detail_vars["category"],
        )
        self.detail_category_picker.pack(side="left", fill="x", expand=True)
        self.detail_category_picker.bind("<KeyRelease>", self._search_detail_categories)
        self.detail_category_picker.bind(
            "<<ComboboxSelected>>", self._search_detail_categories,
        )
        ttk.Button(
            category_row, text="Create…",
            command=self._create_detail_category,
        ).pack(side="left", padx=(5, 0))

        ttk.Label(documentation, text="Entity").pack(anchor="w")
        entity_row = ttk.Frame(documentation)
        entity_row.pack(fill="x", pady=(2, 6))
        self.detail_entity_picker = ttk.Combobox(
            entity_row, textvariable=self.detail_vars["entity"],
        )
        self.detail_entity_picker.pack(side="left", fill="x", expand=True)
        self.detail_entity_picker.bind("<KeyRelease>", self._search_detail_entities)
        entity_types = database.entity_types() if database is not None else []
        self.detail_entity_type_picker = ttk.Combobox(
            entity_row, textvariable=self.detail_entity_type,
            values=[item["name"] for item in entity_types],
            state="readonly", width=12,
        )
        self.detail_entity_type_picker.pack(side="left", padx=(5, 0))
        self._attach_tooltip(
            self.detail_entity_type_picker,
            "Optional type for a newly created entity; existing entities retain their type.",
        )
        ttk.Button(
            entity_row, text="Create…",
            command=self._create_detail_entity,
        ).pack(side="left", padx=(5, 0))
        ttk.Label(documentation, text="Variant of (optional)").pack(anchor="w")
        self.detail_variant_picker = ttk.Combobox(
            documentation, textvariable=self.detail_vars["variant"],
        )
        self.detail_variant_picker.pack(fill="x", pady=(2, 6))
        self.detail_variant_picker.bind("<KeyRelease>", self._search_detail_variants)
        ttk.Label(documentation, text="Navigate linked variants").pack(anchor="w")
        variant_navigation = ttk.Frame(documentation)
        variant_navigation.pack(fill="x", pady=(2, 6))
        self.detail_variant_navigation = tk.StringVar()
        self.detail_variant_navigation_picker = ttk.Combobox(
            variant_navigation, textvariable=self.detail_variant_navigation,
            state="readonly",
        )
        self.detail_variant_navigation_picker.pack(
            side="left", fill="x", expand=True,
        )
        self._detail_variant_navigation_labels: dict[str, str] = {}
        self._detail_variant_navigation_offset = 0
        self._detail_variant_navigation_total = 0
        self.detail_variant_previous = ttk.Button(
            variant_navigation, text="‹",
            command=lambda: self._page_detail_variant_navigation(-1),
            width=3,
        )
        self.detail_variant_previous.pack(side="left", padx=(4, 0))
        self.detail_variant_next = ttk.Button(
            variant_navigation, text="›",
            command=lambda: self._page_detail_variant_navigation(1),
            width=3,
        )
        self.detail_variant_next.pack(side="left", padx=(2, 0))
        self.detail_variant_open = ttk.Button(
            variant_navigation, text="Open",
            command=self._open_selected_detail_variant,
        )
        self.detail_variant_open.pack(side="left", padx=(4, 0))
        self.detail_variant_navigation_status = tk.StringVar(value="No linked variants")
        ttk.Label(
            documentation, textvariable=self.detail_variant_navigation_status,
        ).pack(anchor="w", pady=(0, 4))
        self._attach_tooltip(
            self.detail_variant_navigation_picker,
            "Browse only explicit variant_of links; each PCSX2 replacement target remains distinct.",
        )
        self._set_detail_category_choices(self._detail_category_choices)
        self._set_detail_entity_choices(self._detail_entity_choices)
        self._detail_variant_labels: dict[str, str] = {}
        self._set_detail_variant_choices(
            database.search(limit=30) if database is not None else []
        )
        ttk.Label(documentation, text="Existing classifications").pack(anchor="w")
        self.detail_associations = ttk.Treeview(
            documentation, columns=("kind", "name", "details"),
            show="headings", height=3, selectmode="extended",
        )
        for column, heading, width in (
            ("kind", "Type", 60), ("name", "Name", 120), ("details", "Role / context", 120),
        ):
            self.detail_associations.heading(column, text=heading)
            self.detail_associations.column(column, width=width, minwidth=45)
        self.detail_associations.pack(fill="x", pady=(2, 4))
        self._bind_copy_menu(self.detail_associations)
        self.detail_associations.bind(
            "<<TreeviewSelect>>", self._detail_association_selection_changed,
        )
        self._detail_association_items: dict[str, tuple[str, str]] = {}
        self.remove_detail_associations_button = ttk.Button(
            documentation, text="Remove selected association(s)",
            command=self._remove_detail_associations,
        )
        self.remove_detail_associations_button.pack(anchor="w", pady=(0, 6))
        self.remove_detail_associations_button.state(["disabled"])

        recent_roles = self._detail_recent_values.get("role", [])
        role_names = list(dict.fromkeys(
            ["Unspecified", *recent_roles,
             *([item["name"] for item in database.texture_roles()]
               if database is not None else [])]
        ))
        recent_usages = self._detail_recent_values.get("usage", [])
        usage_values = list(dict.fromkeys([
            *recent_usages, "", "Interior", "Exterior", "Character", "Environment",
        ]))
        for name, label, values in (
            ("role", "Texture role", role_names),
            ("usage_context", "Usage context", usage_values),
            ("confirmation_status", "Documentation status", ("unverified", "suggested", "confirmed")),
        ):
            ttk.Label(documentation, text=label).pack(anchor="w")
            picker = ttk.Combobox(
                documentation, textvariable=self.detail_vars[name], values=values,
                state="readonly" if name == "confirmation_status" else "normal",
            )
            picker.pack(fill="x", pady=(2, 6))
            if name == "role":
                self.detail_role_picker = picker
            self._bind_copy_menu(picker, editable=name != "confirmation_status")
        ttk.Label(
            self.detail_advanced_tab, text="Quick folder assignment",
        ).pack(anchor="w")
        self.folder_picker = ttk.Combobox(
            self.detail_advanced_tab, state="readonly", width=34,
        )
        self.folder_picker.pack(fill="x", pady=(2, 8))
        self.folder_picker.bind("<<ComboboxSelected>>", self.assign_selected_folder)
        self._bind_copy_menu(self.folder_picker)
        self.path_label = ttk.Label(
            self.detail_versions_tab,
            text="Select a texture to inspect local file information.",
            wraplength=340,
        )
        self.path_label.pack(fill="x", pady=(0, 10))
        self._bind_copy_menu(self.path_label)
        self._attach_tooltip(self.path_label, "Source file path. Right-click to copy.")
        self.file_status = ttk.Label(self.detail_versions_tab, text="")
        self.file_status.pack(anchor="w", pady=(0, 6))
        relink = ttk.Button(
            self.detail_versions_tab, text="Relink / locate file…",
            command=self.relink_file,
        )
        relink.pack(anchor="w", pady=(0, 10))
        self._attach_tooltip(relink, "Choose the current source file for this database record.")
        versions_button = ttk.Button(
            self.detail_versions_tab, text="Local file versions…",
            command=self.show_local_file_versions,
        )
        versions_button.pack(anchor="w", pady=(0, 10))
        self._attach_tooltip(
            versions_button,
            "Inspect locally available original and replacement files for this target and "
            "choose which local version is used for preview.",
        )
        ttk.Label(
            self.detail_advanced_tab, text="Game identity and rendering notes",
        ).pack(anchor="w", pady=(4, 6))
        for name, label in (
            ("game", "Game"),
            ("game_serial", "Game serial (e.g. SLUS-12345)"),
        ):
            ttk.Label(self.detail_advanced_tab, text=label).pack(anchor="w")
            entry = ttk.Entry(
                self.detail_advanced_tab, textvariable=self.detail_vars[name],
            )
            entry.pack(fill="x", pady=(2, 8))
            self.detail_entries[name] = entry
            self._bind_copy_menu(entry, editable=True)
            self._attach_tooltip(entry, f"Edit {label.lower()}. Right-click for copy and paste options.")
        ttk.Label(
            self.detail_advanced_tab, text="Observed in-game alpha behavior",
        ).pack(anchor="w")
        behavior = ttk.Combobox(
            self.detail_advanced_tab, textvariable=self.detail_vars["alpha_behavior"],
            values=ALPHA_BEHAVIOR_OPTIONS,
        )
        behavior.pack(fill="x", pady=(2, 4))
        self._bind_copy_menu(behavior, editable=True)
        self._attach_tooltip(behavior, "Describe how the game renders this texture's alpha channel.")
        ttk.Label(
            self.detail_advanced_tab,
            text="A texture's alpha channel alone cannot predict how a game renders it.",
            style="Hint.TLabel",
            wraplength=340,
        ).pack(anchor="w", pady=(0, 6))
        ttk.Label(self.detail_advanced_tab, text="Alpha test notes").pack(anchor="w")
        self.alpha_notes_text = tk.Text(
            self.detail_advanced_tab, height=3, wrap="word",
        )
        self.alpha_notes_text.pack(fill="x", pady=(2, 8))
        self._bind_copy_menu(self.alpha_notes_text, editable=True)
        self._attach_tooltip(self.alpha_notes_text, "Add notes about alpha testing. Right-click for copy and paste.")
        self.folder_hint = ttk.Label(
            self.detail_advanced_tab,
            text="Tip: use paths like Characters/Player to nest folders.",
            style="Hint.TLabel",
        )
        self.folder_hint.pack(anchor="w", pady=(0, 8))
        self._attach_tooltip(
            self.save_detail_button, "Save documentation for the selected texture."
        )
        self._attach_tooltip(
            self.save_detail_next_button,
            "Save documentation, then move to the next texture in the current result set.",
        )
        self._attach_tooltip(
            self.discard_detail_button,
            "Discard unsaved inspector edits for the selected texture.",
        )
        self._attach_tooltip(
            self.more_documentation_button,
            "Apply documentation to multiple textures or reuse saved presets.",
        )
        self.remove_texture_button = ttk.Button(
            self.detail_advanced_tab, text="Remove texture from database…",
            command=self.remove_texture,
        )
        self.remove_texture_button.pack(anchor="w", pady=(8, 0))
        self.remove_texture_button.state(["disabled"])
        self._bind_detail_scrolling(self.detail_canvas)

        self._texture_workspace_widgets = (searchbar, pane)
        self.status = tk.StringVar()
        self.status_label = ttk.Label(
            self.root, textvariable=self.status, relief="sunken", anchor="w", padding=(8, 4)
        )
        self.status_label.pack(side="bottom", fill="x", before=pane)
        self._bind_copy_menu(self.status_label)
        self._attach_tooltip(self.status_label, "Database status. Right-click to copy.")

        self._universal_search_frame = ttk.Frame(self.root, padding=10)
        self._universal_browse_title = tk.StringVar(value="Search results")
        ttk.Label(
            self._universal_search_frame, textvariable=self._universal_browse_title,
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w", pady=(0, 8))
        search_filters = ttk.Frame(self._universal_search_frame)
        self._universal_search_filters_frame = search_filters
        search_filters.pack(fill="x", pady=(0, 6))
        ttk.Label(search_filters, text="Result type").pack(side="left")
        self._universal_result_type = tk.StringVar(value="All results")
        result_type_picker = ttk.Combobox(
            search_filters, textvariable=self._universal_result_type,
            values=("All results", "Games", "Entities", "Textures"),
            state="readonly", width=14,
        )
        self._universal_result_type_widget = result_type_picker
        result_type_picker.pack(side="left", padx=(5, 12))
        result_type_picker.bind(
            "<<ComboboxSelected>>", lambda _event: self.run_universal_search()
        )
        self._attach_tooltip(result_type_picker, "Limit search results to one catalog record type.")
        ttk.Label(search_filters, text="Game").pack(side="left")
        self._universal_game_filter = tk.StringVar(value="All games")
        self._universal_game_picker = ttk.Combobox(
            search_filters, textvariable=self._universal_game_filter,
            state="readonly", width=25,
        )
        self._universal_game_picker.pack(side="left", padx=(5, 12))
        self._universal_game_picker.bind(
            "<<ComboboxSelected>>", self._universal_game_changed
        )
        self._attach_tooltip(
            self._universal_game_picker, "Limit results to a game's serial identity."
        )
        ttk.Label(search_filters, text="Release").pack(side="left")
        self._universal_release_filter = tk.StringVar(value="All releases")
        self._universal_release_picker = ttk.Combobox(
            search_filters, textvariable=self._universal_release_filter,
            state="readonly", width=26,
        )
        self._universal_release_picker.pack(side="left", padx=5)
        self._universal_release_picker.bind(
            "<<ComboboxSelected>>", lambda _event: self.run_universal_search()
        )
        self._attach_tooltip(
            self._universal_release_picker,
            "Limit results to one regional release and revision.",
        )
        self._collection_search_frame = ttk.Frame(self._universal_search_frame)
        ttk.Label(self._collection_search_frame, text="Search collections").pack(side="left")
        self._collection_search_var = tk.StringVar()
        collection_search_entry = ttk.Entry(
            self._collection_search_frame, textvariable=self._collection_search_var, width=35,
        )
        collection_search_entry.pack(side="left", padx=5)
        collection_search_entry.bind(
            "<Return>", lambda _event: self._search_collections()
        )
        ttk.Button(
            self._collection_search_frame, text="Search", command=self._search_collections,
        ).pack(side="left")
        self._universal_game_filter_ids: dict[str, tuple[str, str]] = {}
        self._universal_release_filter_ids: dict[str, str] = {}

        self._universal_results = ttk.Treeview(
            self._universal_search_frame,
            columns=("type", "result", "game", "release", "details"),
            show="headings", selectmode="browse",
        )
        for column, heading, width in (
            ("type", "Type", 95), ("result", "Result", 240), ("game", "Game", 190),
            ("release", "Release", 150), ("details", "Details", 340),
        ):
            self._universal_results.heading(column, text=heading)
            self._universal_results.column(column, width=width, minwidth=70)
        results_scroll = ttk.Scrollbar(
            self._universal_search_frame, orient="vertical",
            command=self._universal_results.yview,
        )
        self._universal_results_scrollbar = results_scroll
        self._universal_results.configure(yscrollcommand=results_scroll.set)
        results_scroll.pack(side="right", fill="y")
        self._universal_results.pack(fill="both", expand=True)
        self._game_library_frame = ttk.Frame(self._universal_search_frame)
        game_library_toolbar = ttk.Frame(self._game_library_frame)
        self._game_library_toolbar = game_library_toolbar
        game_library_toolbar.pack(fill="x", padx=8, pady=(4, 6))
        game_library_filters = ttk.Frame(game_library_toolbar)
        game_library_filters.pack(fill="x")
        game_library_actions = ttk.Frame(game_library_toolbar)
        game_library_actions.pack(fill="x", pady=(4, 0))
        ttk.Label(game_library_filters, text="Cover size").pack(side="left")
        self._game_cover_size_var = tk.StringVar(value=str(self._cover_size))
        cover_size_picker = ttk.Combobox(
            game_library_filters, textvariable=self._game_cover_size_var,
            values=("112", "144", "180", "216"), state="readonly", width=5,
        )
        cover_size_picker.pack(side="left", padx=(5, 12))
        cover_size_picker.bind(
            "<<ComboboxSelected>>", self._change_game_cover_size,
        )
        self._game_library_missing_var = tk.BooleanVar(value=False)
        self._game_library_missing_var.set(self._game_library_missing_covers)
        ttk.Checkbutton(
            game_library_filters, text="Missing covers only",
            variable=self._game_library_missing_var,
            command=self._toggle_game_library_missing_covers,
        ).pack(side="left")
        self._game_documentation_var = tk.StringVar(
            value=self._game_documentation_filter,
        )
        documentation_picker = ttk.Combobox(
            game_library_filters, textvariable=self._game_documentation_var,
            values=(
                "All games", "Needs documentation",
                "No documentation", "Fully documented",
            ),
            state="readonly", width=20,
        )
        documentation_picker.pack(side="left", padx=(8, 0))
        documentation_picker.bind(
            "<<ComboboxSelected>>", self._change_game_documentation_filter,
        )
        self._game_library_table_toggle = ttk.Button(
            game_library_actions,
            text="Gallery view" if self._game_library_table_mode else "Table view",
            command=self._toggle_game_library_table,
        )
        self._game_library_table_toggle.pack(side="right", padx=(4, 0))
        self._game_library_cover_folder_button = ttk.Button(
            game_library_actions, text="Cover folder…",
            command=self._configure_pcsx2_covers,
        )
        self._game_library_cover_folder_button.pack(side="right", padx=(4, 0))
        self._game_library_refresh_covers_button = ttk.Button(
            game_library_actions, text="Refresh covers",
            command=self._refresh_game_library_artwork,
        )
        self._game_library_refresh_covers_button.pack(side="right", padx=(4, 0))
        self._download_missing_game_covers_button = ttk.Button(
            game_library_actions, text="Download missing covers…",
            command=self._download_missing_game_covers,
        )
        self._download_missing_game_covers_button.pack(side="right", padx=(4, 0))
        self._download_selected_game_covers_button = ttk.Button(
            game_library_actions, text="Download selected covers…",
            command=self._download_selected_library_covers,
        )
        self._download_selected_game_covers_button.pack(side="right", padx=(4, 0))
        self._game_library_action_labels_compact = None
        game_library_actions.bind(
            "<Configure>", self._resize_game_library_action_labels, add="+",
        )
        for button, text in (
            (self._game_library_table_toggle, "Switch between the gallery and table views."),
            (self._game_library_cover_folder_button, "Choose the PCSX2 cover-art folder."),
            (self._game_library_refresh_covers_button, "Check the selected cover folder for updated artwork."),
            (self._download_missing_game_covers_button, "Download cover artwork for catalog releases without a local cover."),
            (self._download_selected_game_covers_button, "Download cover artwork for the selected releases."),
        ):
            self._attach_tooltip(button, text)
        self._game_library_canvas = tk.Canvas(
            self._game_library_frame, highlightthickness=0, borderwidth=0,
        )
        self._game_library_scrollbar = ttk.Scrollbar(
            self._game_library_frame, orient="vertical",
            command=self._game_library_canvas.yview,
        )
        self._game_library_canvas.configure(
            yscrollcommand=self._game_library_scrollbar.set,
        )
        self._game_library_scrollbar.pack(side="right", fill="y")
        self._game_library_canvas.pack(side="left", fill="both", expand=True)
        self._game_library_cards = ttk.Frame(self._game_library_canvas, padding=8)
        self._game_library_window = self._game_library_canvas.create_window(
            0, 0, anchor="nw", window=self._game_library_cards,
        )
        self._game_library_canvas.bind("<Configure>", self._game_library_resized)
        self._game_library_cards.bind(
            "<Configure>",
            lambda _event: self._game_library_canvas.configure(
                scrollregion=self._game_library_canvas.bbox("all")
            ),
        )
        self._game_library_table = ttk.Treeview(
            self._game_library_frame,
            columns=("title", "serial", "region", "textures", "documented"),
            show="headings", selectmode="extended",
        )
        for column, heading, width in (
            ("title", "Game", 360), ("serial", "Serial", 140),
            ("region", "Region", 120), ("textures", "Known textures", 130),
            ("documented", "Documented", 120),
        ):
            self._game_library_table.heading(
                column, text=heading,
                command=lambda selected=column: self._sort_game_library_table(selected),
            )
            self._game_library_table.column(column, width=width, minwidth=80)
        self._game_library_table.bind(
            "<Double-1>", lambda _event: self._open_selected_game_library_row(),
        )
        self._bind_copy_menu(self._game_library_table)
        self._game_overview_frame = ttk.Frame(self.root, padding=24)
        self._game_overview_release_id: str | None = None
        overview_banner = ttk.Frame(
            self._game_overview_frame, style="Card.TFrame", padding=18,
        )
        overview_banner.pack(fill="x", pady=(0, 14))
        self._game_overview_cover = ttk.Label(
            overview_banner, text=COVER_PLACEHOLDER_TEXT, width=22, anchor="center",
            style="CardHint.TLabel",
        )
        self._game_overview_cover.pack(side="left", padx=(0, 20))
        overview_details = ttk.Frame(overview_banner, style="Card.TFrame")
        overview_details.pack(side="left", fill="both", expand=True)
        self._game_overview_title = tk.StringVar()
        self._game_overview_release = tk.StringVar()
        self._game_overview_title_label = ttk.Label(
            overview_details, textvariable=self._game_overview_title,
            font=("TkDefaultFont", 23, "bold"), style="Card.TLabel",
        )
        self._game_overview_title_label.pack(anchor="w", pady=(5, 6))
        self._game_overview_release_label = ttk.Label(
            overview_details, textvariable=self._game_overview_release,
            style="CardHint.TLabel",
        )
        self._game_overview_release_label.pack(anchor="w")
        self._game_overview_summary = tk.StringVar()
        self._game_overview_summary_label = ttk.Label(
            overview_details, textvariable=self._game_overview_summary,
            style="CardHint.TLabel",
        )
        self._game_overview_summary_label.pack(anchor="w", pady=(12, 0))
        overview_details.bind(
            "<Configure>", self._resize_game_overview_text, add="+",
        )
        overview_actions = ttk.Frame(overview_details, style="Card.TFrame")
        overview_actions.pack(fill="x", pady=(14, 0))
        overview_primary_actions = ttk.Frame(overview_actions, style="Card.TFrame")
        overview_primary_actions.pack(fill="x")
        overview_secondary_actions = ttk.Frame(overview_actions, style="Card.TFrame")
        overview_secondary_actions.pack(fill="x", pady=(4, 0))
        ttk.Button(
            overview_primary_actions, text="All textures",
            command=self._overview_open_textures,
        ).pack(side="left", padx=(0, 5))
        ttk.Button(
            overview_primary_actions, text="Encyclopedia",
            command=self._overview_open_encyclopedia,
        ).pack(side="left", padx=5)
        ttk.Button(
            overview_primary_actions, text="Coverage…",
            command=lambda: self.open_texture_coverage(
                release_id=self._game_overview_release_id
            ),
        ).pack(side="left", padx=5)
        ttk.Button(
            overview_secondary_actions, text="Add / scan textures…",
            command=self._overview_scan_game,
        ).pack(side="left", padx=5)
        ttk.Button(
            overview_secondary_actions, text="Import / share…",
            command=self.open_community_databases,
        ).pack(side="left", padx=5)
        self._overview_download_cover_button = ttk.Button(
            overview_secondary_actions, text="Download cover…",
            command=self._download_selected_game_cover,
        )
        self._overview_download_cover_button.pack(side="left", padx=5)
        self._overview_assign_cover_button = ttk.Button(
            overview_secondary_actions, text="Assign cover…",
            command=self._assign_selected_game_cover,
        )
        self._overview_assign_cover_button.pack(side="left", padx=5)
        self._attach_tooltip(
            self._overview_download_cover_button,
            "Download optional cover artwork to the selected PCSX2 cover folder.",
        )
        self._attach_tooltip(
            self._overview_assign_cover_button,
            "Choose a local image for this release; it is validated and copied to the PCSX2 covers folder.",
        )
        overview_navigation = ttk.Frame(self._game_overview_frame)
        overview_navigation.pack(fill="x", pady=(0, 12))
        ttk.Button(
            overview_navigation, text="Collections",
            command=self._overview_open_collections,
        ).pack(side="left", padx=(0, 5))
        ttk.Button(
            overview_navigation, text="Review queue",
            command=self._overview_open_review_queue,
        ).pack(side="left", padx=5)
        ttk.Button(
            overview_navigation, text="Export game metadata…",
            command=self._export_game_metadata,
        ).pack(side="left", padx=5)
        self._game_overview_sections = ttk.Frame(self._game_overview_frame)
        self._game_overview_sections.pack(fill="both", expand=True)
        self._universal_results.bind(
            "<Double-1>", lambda _event: self.open_universal_result()
        )
        self._bind_copy_menu(self._universal_results)
        self._attach_tooltip(
            self._universal_results,
            "Double-click to open a result. Right-click to copy cells or rows; Ctrl+C copies selected rows.",
        )
        result_actions = ttk.Frame(self._universal_search_frame)
        result_actions.pack(fill="x", pady=(6, 0))
        self._universal_previous = ttk.Button(
            result_actions, text="← Previous", command=lambda: self._page_universal_search(-1)
        )
        self._universal_previous.pack(side="left")
        self._universal_page_status = tk.StringVar(value="Enter a search term.")
        ttk.Label(
            result_actions, textvariable=self._universal_page_status, anchor="center",
        ).pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(
            result_actions, text="Open selected", command=self.open_universal_result,
        ).pack(side="right")
        self._universal_next = ttk.Button(
            result_actions, text="Next →", command=lambda: self._page_universal_search(1)
        )
        self._universal_next.pack(side="right", padx=(0, 5))
        self._universal_result_rows: dict[str, dict[str, Any]] = {}
        self._universal_page = 0
        self._universal_page_size = 25
        self._browsing_collections = False
        self._browsing_game_library = False
        self._collection_game_id: str | None = None
        self._workspace_overview = ttk.Frame(self.root, padding=(28, 22))
        ttk.Label(
            self._workspace_overview, text="Your texture library",
            font=("TkDefaultFont", 23, "bold"),
        ).pack(anchor="w", pady=(0, 4))
        ttk.Label(
            self._workspace_overview,
            text="Browse, identify, and document your local PS2 texture catalog.",
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(0, 18))
        self._overview_stats: dict[str, tk.StringVar] = {}
        stats = ttk.Frame(self._workspace_overview)
        stats.pack(fill="x", pady=(0, 20))
        for key, title, caption in (
            ("games", "Games", "Distinct game releases"),
            ("textures", "Textures", "Cataloged records"),
            ("documented", "Documented", "With descriptive metadata"),
            ("review", "For review", "Unclassified records"),
        ):
            card = ttk.Frame(stats, style="Card.TFrame", padding=(16, 13))
            card.pack(side="left", fill="x", expand=True, padx=(0, 10))
            value = tk.StringVar(value="—")
            self._overview_stats[key] = value
            ttk.Label(
                card, textvariable=value, font=("TkDefaultFont", 21, "bold"),
                style="Card.TLabel",
            ).pack(anchor="w")
            ttk.Label(
                card, text=title, font=("TkDefaultFont", 10, "bold"),
                style="Card.TLabel",
            ).pack(
                anchor="w", pady=(3, 0),
            )
            ttk.Label(card, text=caption, style="CardHint.TLabel").pack(anchor="w")

        overview_body = ttk.Frame(self._workspace_overview)
        overview_body.pack(fill="both", expand=True)
        quick_actions = ttk.Frame(overview_body, style="Card.TFrame", padding=18)
        quick_actions.pack(side="left", fill="both", expand=True, padx=(0, 10))
        ttk.Label(
            quick_actions, text="Get started", font=("TkDefaultFont", 14, "bold"),
            style="Card.TLabel",
        ).pack(anchor="w", pady=(0, 10))
        for label, action, title in (
            ("Browse texture gallery", self._navigate_gallery, "Gallery"),
            ("Explore games", self.open_game_library, "Game library"),
            ("Open encyclopedia", self.open_encyclopedia, "Encyclopedia"),
            ("Open Review Center", self._open_review_center, "Review Center"),
        ):
            ttk.Button(
                quick_actions, text=label,
                style="Accent.TButton",
                command=lambda callback=action, page=title: self._workspace_navigate(
                    callback, page
                ),
            ).pack(anchor="w", fill="x", pady=3)
        self._overview_onboarding = ttk.Frame(
            quick_actions, style="Card.TFrame", padding=(0, 12, 0, 0),
        )
        self._overview_onboarding.pack(fill="x", pady=(6, 0))
        ttk.Label(
            self._overview_onboarding,
            text="No catalog data yet. Start by scanning a local texture folder, opening "
            "a catalog, or importing a portable community database.",
            style="CardHint.TLabel", wraplength=460, justify="left",
        ).pack(anchor="w", pady=(0, 8))
        for label, action in (
            ("Scan a local folder…", self.scan_folder),
            ("Open a catalog…", self.open_database),
            ("Community databases…", self.open_community_databases),
        ):
            ttk.Button(
                self._overview_onboarding, text=label, style="Accent.TButton",
                command=action,
            ).pack(side="left", padx=(0, 6))

        recent_frame = ttk.Frame(overview_body, style="Card.TFrame", padding=18)
        recent_frame.pack(side="left", fill="both", expand=True)
        ttk.Label(
            recent_frame, text="Recently explored games",
            font=("TkDefaultFont", 14, "bold"),
            style="Card.TLabel",
        ).pack(anchor="w", pady=(0, 10))
        self._overview_recent_games = ttk.Frame(recent_frame, style="Card.TFrame")
        self._overview_recent_games.pack(fill="both", expand=True)
        ttk.Label(
            self._workspace_overview,
            text="Everything stays on this device. Community sharing uses portable metadata files.",
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(15, 0))

        self._review_center_frame = ttk.Frame(self.root, padding=(28, 22))
        ttk.Label(
            self._review_center_frame, text="Review Center",
            font=("TkDefaultFont", 23, "bold"),
        ).pack(anchor="w", pady=(0, 4))
        ttk.Label(
            self._review_center_frame,
            text=(
                "Choose an existing review workflow. Lists stay paginated and actions remain "
                "specific to each workflow; there is no global bulk approval or undo."
            ),
            style="Hint.TLabel", wraplength=900, justify="left",
        ).pack(anchor="w", pady=(0, 14))

        review_counts = ttk.Frame(self._review_center_frame)
        review_counts.pack(fill="x", pady=(0, 14))
        count_actions = ttk.Frame(review_counts)
        count_actions.pack(fill="x", pady=(0, 6))
        ttk.Label(
            count_actions, text="Counts are optional and may take time on large catalogs.",
            style="Hint.TLabel",
        ).pack(side="left")
        self._review_center_count_button = ttk.Button(
            count_actions, text="Calculate counts",
            command=self._refresh_review_center_counts,
        )
        self._review_center_count_button.pack(side="right")
        self._review_center_count_vars: dict[str, tk.StringVar] = {}
        for key, title, description in (
            ("documentation", "Documentation candidates",
             "Missing one or more default review fields"),
            ("unconfirmed", "Unconfirmed classifications",
             "Recognition or classification still needs confirmation"),
            ("corrections", "Catalog correction candidates",
             "Generated descriptions and source-folder suggestions"),
        ):
            card = ttk.Frame(review_counts, style="Card.TFrame", padding=(14, 10))
            card.pack(side="left", fill="x", expand=True, padx=(0, 8))
            value = tk.StringVar(value="—")
            self._review_center_count_vars[key] = value
            ttk.Label(
                card, textvariable=value, font=("TkDefaultFont", 19, "bold"),
                style="Card.TLabel",
            ).pack(anchor="w")
            ttk.Label(
                card, text=title, font=("TkDefaultFont", 10, "bold"),
                style="Card.TLabel",
            ).pack(anchor="w", pady=(3, 0))
            ttk.Label(
                card, text=description, style="CardHint.TLabel",
                wraplength=260, justify="left",
            ).pack(anchor="w")

        review_workflows = ttk.Frame(self._review_center_frame)
        review_workflows.pack(fill="both", expand=True)
        review_workflows.columnconfigure((0, 1, 2), weight=1, uniform="review-center")

        recognition_card = ttk.Frame(
            review_workflows, style="Card.TFrame", padding=16,
        )
        recognition_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        ttk.Label(
            recognition_card, text="Recognition & documentation",
            font=("TkDefaultFont", 13, "bold"), style="Card.TLabel",
        ).pack(anchor="w", pady=(0, 6))
        ttk.Label(
            recognition_card,
            text=(
                "Scan review keeps uncertain identity decisions in the scan workflow. "
                "Use the paginated documentation queue to continue classifying catalog records."
            ),
            style="CardHint.TLabel", wraplength=320, justify="left",
        ).pack(anchor="w", pady=(0, 10))
        self._review_center_scan_button = ttk.Button(
            recognition_card, text="Scan a folder…", command=self.scan_folder,
        )
        self._review_center_scan_button.pack(fill="x", pady=2)
        self._review_center_unconfirmed_button = ttk.Button(
            recognition_card, text="Review unconfirmed classifications",
            command=lambda: self.open_unclassified(review_missing=("confirmation",)),
        )
        self._review_center_unconfirmed_button.pack(fill="x", pady=2)
        self._review_center_documentation_button = ttk.Button(
            recognition_card, text="Review documentation gaps",
            command=self.open_unclassified,
        )
        self._review_center_documentation_button.pack(fill="x", pady=2)

        corrections_card = ttk.Frame(
            review_workflows, style="Card.TFrame", padding=16,
        )
        corrections_card.grid(row=0, column=1, sticky="nsew", padx=4)
        ttk.Label(
            corrections_card, text="Descriptions, sources & folders",
            font=("TkDefaultFont", 13, "bold"), style="Card.TLabel",
        ).pack(anchor="w", pady=(0, 6))
        ttk.Label(
            corrections_card,
            text=(
                "Inspect generated-description matches and folder-based source proposals, "
                "or review local folder category suggestions."
            ),
            style="CardHint.TLabel", wraplength=320, justify="left",
        ).pack(anchor="w", pady=(0, 10))
        self._review_center_corrections_button = ttk.Button(
            corrections_card, text="Review catalog corrections…",
            command=self.open_catalog_corrections,
        )
        self._review_center_corrections_button.pack(fill="x", pady=2)
        self._review_center_folder_categories_button = ttk.Button(
            corrections_card, text="Review folder categories…",
            command=self._review_semantic_folder_categories,
        )
        self._review_center_folder_categories_button.pack(fill="x", pady=2)

        advanced_card = ttk.Frame(
            review_workflows, style="Card.TFrame", padding=16,
        )
        advanced_card.grid(row=0, column=2, sticky="nsew", padx=(8, 0))
        ttk.Label(
            advanced_card, text="LOD & file conflicts",
            font=("TkDefaultFont", 13, "bold"), style="Card.TLabel",
        ).pack(anchor="w", pady=(0, 6))
        ttk.Label(
            advanced_card,
            text=(
                "Review possible repeated replacement targets within a game release. "
                "These are candidates only; nothing is merged or confirmed. LOD comparison "
                "and local file conflicts remain separate review workflows. The candidate "
                "search may take time on large catalogs."
            ),
            style="CardHint.TLabel", wraplength=320, justify="left",
        ).pack(anchor="w", pady=(0, 10))
        self._review_center_duplicate_targets_button = ttk.Button(
            advanced_card, text="Review duplicate-target candidates…",
            command=self.open_duplicate_target_review,
        )
        self._review_center_duplicate_targets_button.pack(fill="x", pady=2)
        self._review_center_lod_button = ttk.Button(
            advanced_card, text="Select texture for LOD review",
            command=self._review_center_open_lod,
        )
        self._review_center_lod_button.pack(fill="x", pady=2)
        self._review_center_conflict_button = ttk.Button(
            advanced_card, text="Review local file conflicts…",
            command=self._open_conflict_review_workspace,
        )
        self._review_center_conflict_button.pack(fill="x", pady=2)

        self._apply_theme()
        self.workspace_title.set("Gallery")
        self._workspace_current = (
            "Gallery", self._navigate_gallery, self._capture_workspace_state(),
        )
        self._update_workspace_navigation()
        self._update_workspace_nav_selection("Gallery")
        _schedule_owned_callback(self.root, 0, self._restore_workspace_split)
        self._apply_theme()

    def _workspace_navigate(
        self, action: Callable[[], None], title: str | None = None, *, record: bool = True,
    ) -> bool:
        encyclopedia = getattr(self, "_encyclopedia_window", None)
        if (
            encyclopedia is not None and encyclopedia.winfo_ismapped()
            and not self._encyclopedia_confirm_editor_changes()
        ):
            return False
        if (
            self._workspace_pane.winfo_ismapped()
            and not self._confirm_detail_draft()
        ):
            return False
        current = getattr(self, "_workspace_current", None)
        if record and current is not None and current[1] is not action:
            self._workspace_history.append(
                (current[0], current[1], self._capture_workspace_state())
            )
            self._workspace_forward_history.clear()
        action()
        self._workspace_current = (
            title or "Workspace", action, self._capture_workspace_state(),
        )
        self.workspace_title.set(self._workspace_current[0])
        self._update_workspace_navigation()
        self._update_workspace_nav_selection(self._workspace_current[0])
        return True

    def _update_workspace_navigation(self) -> None:
        if not hasattr(self, "workspace_back_button"):
            return
        self.workspace_back_button.configure(
            state="normal" if self._workspace_history else "disabled",
        )
        self.workspace_forward_button.configure(
            state="normal" if self._workspace_forward_history else "disabled",
        )

    def _update_workspace_nav_selection(self, title: str) -> None:
        route = {
            "Overview": "Home",
            "Review Center": "Review Center",
            "Textures": "Textures",
            "Gallery": "Textures",
            "Game library": "Games",
            "Game overview": "Games",
            "Encyclopedia": "Games",
            "Collections": "Collections",
            "Review queue": "Review Queue",
        }.get(title, title)
        for label, button in self._workspace_nav_buttons.items():
            button.configure(
                style="NavActive.TButton" if label == route else "Nav.TButton",
            )

    def _workspace_back(self) -> None:
        if not self._workspace_history:
            return
        target = self._workspace_history[-1]
        current = self._workspace_current
        state = self._capture_workspace_state()
        if self._workspace_navigate(target[1], target[0], record=False):
            self._workspace_history.pop()
            if current is not None:
                self._workspace_forward_history.append((current[0], current[1], state))
            self._restore_workspace_state(target[2], target[0])
            self._update_workspace_navigation()

    def _workspace_forward(self) -> None:
        if not self._workspace_forward_history:
            return
        target = self._workspace_forward_history[-1]
        current = self._workspace_current
        state = self._capture_workspace_state()
        if self._workspace_navigate(target[1], target[0], record=False):
            self._workspace_forward_history.pop()
            if current is not None:
                self._workspace_history.append((current[0], current[1], state))
            self._restore_workspace_state(target[2], target[0])
            self._update_workspace_navigation()

    def _capture_workspace_state(self) -> dict[str, Any]:
        state: dict[str, Any] = {
            "view_mode": self.view_mode,
            "texture_page": self.current_page,
            "selected_texture_ids": list(self._current_main_selection()),
            "gallery_selection": list(self._gallery_selection),
            "universal_query": self.universal_search_var.get(),
            "universal_page": self._universal_page,
            "universal_result_type": self._universal_result_type.get(),
            "universal_game_filter": self._universal_game_filter.get(),
            "universal_release_filter": self._universal_release_filter.get(),
            "entity_id": getattr(self, "_encyclopedia_entity_id", None),
            "entity_workspace": (
                getattr(self, "_encyclopedia_window", None) is not None
                and bool(self._encyclopedia_window.winfo_manager())
            ),
        }
        for key, widget in (
            ("texture_query", self.search_var),
            ("game_filter", self.game_filter),
            ("release_filter", self.release_filter),
            ("folder_filter", self.folder_filter),
            ("dimension_filter", self.dimension_filter),
        ):
            state[key] = widget.get()
        if hasattr(self, "_encyclopedia_search_var"):
            state.update({
                "entity_query": self._encyclopedia_search_var.get(),
                "entity_type": self._encyclopedia_type_var.get(),
                "entity_category": self._encyclopedia_category_filter.get(),
                "entity_game": self._encyclopedia_game_filter.get(),
                "entity_release": self._encyclopedia_release_filter.get(),
                "entity_offset": self._encyclopedia_entity_offset,
                "entity_nested": self._encyclopedia_nested.get(),
                "entity_context": self._encyclopedia_context.get(),
                "entity_role": self._encyclopedia_role_filter.get(),
                "entity_collection_offset": self._encyclopedia_collection_offset,
                "entity_selection": list(self._encyclopedia_collection.selection()),
            })
        return state

    def _restore_workspace_state(
        self, state: dict[str, Any], title: str,
    ) -> None:
        self.view_mode = state.get("view_mode", self.view_mode)
        self.gallery_button.configure(
            text="Table view" if self.view_mode == "gallery" else "Gallery view",
        )
        self.search_var.set(state.get("texture_query", ""))
        for key, widget in (
            ("game_filter", self.game_filter),
            ("release_filter", self.release_filter),
            ("folder_filter", self.folder_filter),
            ("dimension_filter", self.dimension_filter),
        ):
            value = state.get(key)
            if value and value in widget["values"]:
                widget.set(value)
        self.current_page = max(1, int(state.get("texture_page", 1)))
        self._selected_texture_ids = set(state.get("selected_texture_ids", ()))
        self._gallery_selection = set(state.get("gallery_selection", ()))
        self.universal_search_var.set(state.get("universal_query", ""))
        self._universal_page = max(0, int(state.get("universal_page", 0)))
        result_type = state.get("universal_result_type", "All results")
        if result_type in self._universal_result_type_widget["values"]:
            self._universal_result_type.set(result_type)
        for key, variable, choices in (
            ("universal_game_filter", self._universal_game_filter,
             self._universal_game_picker["values"]),
            ("universal_release_filter", self._universal_release_filter,
             self._universal_release_picker["values"]),
        ):
            value = state.get(key)
            if value in choices:
                variable.set(value)
        if title in {"Game library", "Games"} and not state.get("entity_workspace"):
            self.run_universal_search(reset=False, game_library=True)
        elif title in {"Textures", "Gallery"}:
            self.refresh()
        if title == "Encyclopedia" or (
            title == "Games" and state.get("entity_workspace")
        ):
            self._encyclopedia_search_var.set(state.get("entity_query", ""))
            self._encyclopedia_type_var.set(state.get("entity_type", "All types"))
            self._encyclopedia_category_filter.set(
                state.get("entity_category", "All categories")
            )
            self._encyclopedia_game_filter.set(state.get("entity_game", "All games"))
            self._refresh_encyclopedia_release_choices()
            self._encyclopedia_release_filter.set(
                state.get("entity_release", "All releases")
            )
            self._encyclopedia_entity_offset = max(0, state.get("entity_offset", 0))
            self._encyclopedia_search()
            entity_id = state.get("entity_id")
            if entity_id:
                self._encyclopedia_nested.set(state.get("entity_nested", False))
                self._encyclopedia_open_entity(entity_id, remember=False)
                self._encyclopedia_context.set(state.get("entity_context", "All uses"))
                self._encyclopedia_role_filter.set(state.get("entity_role", "All roles"))
                self._encyclopedia_collection_offset = max(
                    0, state.get("entity_collection_offset", 0)
                )
                self._encyclopedia_load_collection()
                for texture_id in state.get("entity_selection", ()):
                    if self._encyclopedia_collection.exists(texture_id):
                        self._encyclopedia_collection.selection_add(texture_id)
        if self._workspace_current is not None:
            self._workspace_current = (
                self._workspace_current[0], self._workspace_current[1],
                self._capture_workspace_state(),
            )

    def _toggle_workspace_sidebar(self) -> None:
        if self._workspace_sidebar_visible:
            self._sidebar_contents.pack_forget()
            self._workspace_sidebar.pack_forget()
            self._sidebar_resize_handle.pack_forget()
            self._workspace_sidebar_visible = False
            self.navigation_toggle_button.configure(text="☰")
        else:
            self._workspace_sidebar.pack(side="left", fill="y", before=self.status_label)
            self._sidebar_resize_handle.pack(
                side="left", fill="y", before=self.status_label,
            )
            self._workspace_sidebar.configure(width=self._workspace_sidebar_width)
            self._workspace_sidebar.pack_propagate(False)
            if not self._sidebar_contents.winfo_manager():
                self._sidebar_contents.pack(fill="both", expand=True, pady=(8, 0))
            self._workspace_sidebar_visible = True
            self.navigation_toggle_button.configure(text="☰")
            self._sidebar_toggle_button.configure(text="☰  Navigation")
        self._save_workspace_preferences()

    def _start_sidebar_resize(self, event: Any) -> None:
        self._sidebar_resize_origin = event.x_root
        self._sidebar_resize_width = self._workspace_sidebar_width

    def _resize_sidebar(self, event: Any) -> None:
        delta = event.x_root - getattr(self, "_sidebar_resize_origin", event.x_root)
        width = max(
            140, min(360, getattr(self, "_sidebar_resize_width", 176) + delta)
        )
        self._workspace_sidebar_width = width
        self._workspace_sidebar.configure(width=width)

    def _finish_sidebar_resize(self, _event: Any) -> None:
        self._save_workspace_preferences()

    def _toggle_workspace_inspector(self) -> None:
        if self._workspace_inspector_visible:
            self._workspace_pane.forget(self._workspace_inspector)
            self._workspace_inspector_visible = False
            self.inspector_toggle_button.configure(text="Show inspector")
        else:
            self._workspace_pane.add(self._workspace_inspector, weight=1)
            self._workspace_inspector_visible = True
            self.inspector_toggle_button.configure(text="Hide inspector")
            self.root.update_idletasks()
            self._restore_workspace_split()
            self._save_workspace_preferences()
            return
        self._save_workspace_preferences()

    def _toggle_toolbar_options(self) -> None:
        self._toolbar_options_visible = not self._toolbar_options_visible
        if self._toolbar_options_visible:
            self._texture_actions_options.pack(fill="x", pady=(3, 0))
        else:
            self._texture_actions_options.pack_forget()
        self.toolbar_options_button.configure(
            text="View options ▴" if self._toolbar_options_visible else "View options ▾"
        )
        self._save_workspace_preferences()

    def _toggle_texture_filters(self) -> None:
        self._texture_filters_visible = not self._texture_filters_visible
        if self._texture_filters_visible:
            self._texture_filters_frame.pack(fill="x", before=self._workspace_pane)
        else:
            self._texture_filters_frame.pack_forget()
        self.texture_filters_button.configure(
            text="Filters ▴" if self._texture_filters_visible else "Filters ▾"
        )
        self._save_workspace_preferences()

    def _toggle_gallery_metadata(self) -> None:
        self.show_gallery_metadata = self.gallery_metadata_var.get()
        self._save_workspace_preferences()
        if self.view_mode == "gallery":
            self.refresh()
        if self._gallery_entity_view and getattr(self, "_encyclopedia_entity_id", None):
            self._encyclopedia_load_collection(reset=True)

    def _save_workspace_preferences(self) -> None:
        try:
            geometry = self.root.geometry()
            if not isinstance(geometry, str):
                return
            preferences_before_save = getattr(self, "_workspace_preferences", {})
            inspector_width = preferences_before_save.get("inspector_width", 390)
            if (
                getattr(self, "_workspace_pane", None) is not None
                and self._workspace_pane.winfo_exists()
                and len(self._workspace_pane.panes()) >= 2
            ):
                pane_width = self._workspace_pane.winfo_width()
                inspector_width = max(
                    120, pane_width - self._workspace_pane.sashpos(0)
                )
            preferences = {
                "sidebar_visible": getattr(self, "_workspace_sidebar_visible", True),
                "inspector_visible": getattr(self, "_workspace_inspector_visible", True),
                "texture_filters_visible": getattr(
                    self, "_texture_filters_visible", False,
                ),
                "toolbar_options_visible": getattr(
                    self, "_toolbar_options_visible", False,
                ),
                "show_gallery_metadata": getattr(self, "show_gallery_metadata", False),
                "view_mode": getattr(self, "view_mode", "gallery"),
                "thumbnail_size": getattr(self, "thumbnail_size", 224),
                "window_geometry": geometry,
                "sidebar_width": getattr(self, "_workspace_sidebar_width", 176),
                "inspector_width": max(120, min(900, int(inspector_width))),
                "entity_results_visible": getattr(
                    self, "_encyclopedia_results_visible", True,
                ),
                "entity_results_width": max(
                    180, min(
                        900, int(getattr(self, "_encyclopedia_results_width", 320)),
                    ),
                ),
                "inspector_tab": (
                    self.detail_tabs.tab(self.detail_tabs.select(), "text")
                    if getattr(self, "detail_tabs", None) is not None
                    and self.detail_tabs.select() else
                    preferences_before_save.get("inspector_tab", "Details")
                ),
                "recent_games": getattr(self, "_recent_games", [])[:5],
                "favorite_games": sorted(getattr(self, "_favorite_games", ())),
                "pcsx2_cover_directory": (
                    str(self._pcsx2_cover_directory)
                    if getattr(self, "_pcsx2_cover_directory", None) else ""
                ),
                "game_cover_size": getattr(self, "_cover_size", 144),
                "game_library_table_mode": getattr(
                    self, "_game_library_table_mode", False,
                ),
                "game_library_missing_covers": getattr(
                    self, "_game_library_missing_covers", False,
                ),
                "game_documentation_filter": getattr(
                    self, "_game_documentation_filter", "All games",
                ),
                "folder_classification_rules": list(
                    getattr(self, "_folder_classification_rules", ())
                ),
                "semantic_folder_rules": list(
                    getattr(self, "_semantic_folder_rules", ())
                ),
            }
            _write_workspace_preferences(preferences)
            self._workspace_preferences = preferences
        except (OSError, tk.TclError, RuntimeError, ValueError):
            return

    def _review_semantic_folder_categories(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showinfo(
                "Folder category review", "Open a SQLite catalog first.", parent=self.root,
            )
            return
        if not self._confirm_detail_draft():
            return
        root = filedialog.askdirectory(title="Choose a scanned folder to review")
        if not root:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Review folder category suggestions")
        dialog.transient(self.root)
        dialog.minsize(720, 440)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame, wraplength=800,
            text=("Review local versions under the selected folder. Exact nested "
                  "folder labels are hints, not proof. Only accepted selections are confirmed; "
                  "existing categories are never changed. Rejections apply only to the selected "
                  "file version and its current folder evidence."),
        ).pack(fill="x")
        columns = (
            "file", "folder", "category", "confidence", "entity", "role", "evidence",
        )
        table = ttk.Treeview(frame, columns=columns, show="headings", selectmode="extended")
        for column, title, width in (
            ("file", "File", 180), ("folder", "Relative folder (local)", 200),
            ("category", "Category", 180),
            ("confidence", "Confidence", 90), ("entity", "Entity suggestion", 150),
            ("role", "Role suggestion", 130), ("evidence", "Evidence", 280),
        ):
            table.heading(column, text=title)
            table.column(column, width=width, minwidth=75)
        table.pack(fill="both", expand=True, pady=8)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=table.xview)
        horizontal.pack(fill="x")
        table.configure(xscrollcommand=horizontal.set)
        self._bind_copy_menu(table)
        preview = ttk.Label(frame, text="Select a suggestion to preview its local image.")
        preview.pack(fill="x", pady=(0, 8))
        preview_context = f"semantic-review-{id(dialog)}"
        self._thumbnail_generations.setdefault(preview_context, 0)
        self._thumbnail_pending.setdefault(preview_context, set())
        self._semantic_review_preview_targets[preview_context] = {
            "dialog": dialog, "label": preview, "database": database, "image": None,
        }

        def cleanup_preview(event: Any) -> None:
            if event.widget is not dialog:
                return
            self._thumbnail_generations[preview_context] += 1
            self._thumbnail_pending.pop(preview_context, None)
            self._semantic_review_preview_targets.pop(preview_context, None)

        dialog.bind("<Destroy>", cleanup_preview, add="+")
        category_rows = database.categories()
        labels = {
            f"{item['name']} ({item['id']})": item["id"] for item in category_rows
        }
        names = {identifier: label for label, identifier in labels.items()}
        selected_category = tk.StringVar()
        controls = ttk.Frame(frame)
        controls.pack(fill="x")
        ttk.Combobox(
            controls, textvariable=selected_category, values=list(labels),
            state="readonly", width=42,
        ).pack(side="left")
        rows: dict[str, dict[str, Any]] = {}
        cursor: tuple[str, str] | None = None
        next_cursor: tuple[str, str] | None = None
        status = tk.StringVar()

        def database_is_current() -> bool:
            if self._active_sqlite_catalog() is database:
                return True
            status.set("The active catalog changed. Close this review and reopen it.")
            return False

        def load_page() -> None:
            nonlocal next_cursor
            table.delete(*table.get_children())
            rows.clear()
            if not database_is_current():
                return
            try:
                page, next_cursor = database.semantic_folder_suggestions_page(
                    root, cursor=cursor,
                    rules=getattr(self, "_semantic_folder_rules", ()),
                )
            except (ValueError, sqlite3.Error) as error:
                messagebox.showerror("Folder review failed", str(error), parent=dialog)
                return
            for index, item in enumerate(page):
                iid = str(index)
                rows[iid] = item
                entity_hint = item.get("entity_name", "")
                if item.get("entity_type"):
                    entity_hint = f"{entity_hint} · {item['entity_type']}"
                if item.get("usage_context"):
                    entity_hint = f"{entity_hint} · {item['usage_context']}"
                table.insert("", "end", iid=iid, values=(
                    item["file_name"], item["relative_folder"],
                    names.get(item["category_id"], item["category_id"]),
                    item["confidence"], entity_hint, item.get("role", "—"),
                    item["evidence"],
                ))
            next_button.configure(state="normal" if next_cursor else "disabled")
            status.set(f"{len(page)} suggestions in this page of up to 100 local versions.")

        def show_preview(_event: Any = None) -> None:
            self._thumbnail_generations[preview_context] += 1
            generation = self._thumbnail_generations[preview_context]
            selected = table.selection()
            if not selected:
                preview.configure(text="Select a suggestion to preview its local image.", image="")
                self._semantic_review_preview_targets[preview_context]["image"] = None
                return
            if not database_is_current():
                preview.configure(text="The active catalog changed; preview cancelled.", image="")
                return
            item = rows.get(selected[0])
            if item is None:
                return
            preview.configure(text="Loading local preview…", image="")
            self._semantic_review_preview_targets[preview_context]["image"] = None
            self._ensure_thumbnail_workers()
            try:
                self._thumbnail_tasks.put_nowait((
                    preview_context, generation, str(item["texture_id"]),
                    str(item["local_path"]), 240,
                ))
                self._thumbnail_pending[preview_context].add(str(item["texture_id"]))
            except queue.Full:
                preview.configure(text="Preview queue is busy; try selecting the row again.")

        table.bind("<<TreeviewSelect>>", show_preview)

        def edit_selected() -> None:
            if not database_is_current():
                return
            category_id = labels.get(selected_category.get())
            if not category_id:
                return
            for iid in table.selection():
                rows[iid]["category_id"] = category_id
                table.set(iid, "category", names[category_id])

        def reject_selected() -> None:
            if not database_is_current():
                return
            selected = [rows[iid] for iid in table.selection() if iid in rows]
            if not selected:
                return
            token = None
            try:
                token = database.create_catalog_undo_capture()
                count = database.reject_semantic_folder_suggestions(selected)
                self._push_sqlite_catalog_capture("Reject folder suggestions", token)
            except (ValueError, KeyError, sqlite3.Error) as error:
                if token:
                    database.discard_catalog_undo_capture(token)
                messagebox.showerror("Could not reject suggestions", str(error), parent=dialog)
                return
            self.refresh()
            load_page()
            status.set(f"Saved {count} rejection(s) for the selected file-version evidence.")

        def save_rules() -> None:
            if not database_is_current():
                return
            selected = [rows[iid] for iid in table.selection() if iid in rows]
            additions = []
            existing = {
                (normalize_folder_component(rule["name"]), rule["category_id"])
                for rule in getattr(self, "_semantic_folder_rules", ())
            }
            for item in selected:
                name = str(item["folder_component"])
                category_id = str(item["category_id"])
                key = (normalize_folder_component(name), category_id)
                if key not in existing:
                    existing.add(key)
                    additions.append({"name": name, "category_id": category_id})
            semantic_rules = getattr(self, "_semantic_folder_rules", [])
            if len(semantic_rules) + len(additions) > 100:
                messagebox.showerror(
                    "Semantic rule limit", "Remove rules in workspace preferences first.",
                    parent=dialog,
                )
                return
            semantic_rules.extend(additions)
            self._semantic_folder_rules = semantic_rules
            self._save_workspace_preferences()
            self.refresh()
            load_page()
            status.set(f"Saved {len(additions)} reusable exact-folder category rule(s).")

        def remove_rules() -> None:
            if not database_is_current():
                return
            selected = [rows[iid] for iid in table.selection() if iid in rows]
            keys = {
                (normalize_folder_component(str(item["folder_component"])),
                 str(item["category_id"]))
                for item in selected
            }
            semantic_rules = getattr(self, "_semantic_folder_rules", [])
            retained = [
                rule for rule in semantic_rules
                if (
                    normalize_folder_component(rule["name"]),
                    rule["category_id"],
                ) not in keys
            ]
            removed = len(semantic_rules) - len(retained)
            self._semantic_folder_rules = retained
            if removed:
                self._save_workspace_preferences()
                self.refresh()
                load_page()
            status.set(f"Removed {removed} reusable exact-folder category rule(s).")

        def create_category() -> None:
            if not database_is_current():
                return
            name = simpledialog.askstring(
                "Create category", "New category name:", parent=dialog,
            )
            if not name or not name.strip():
                return
            token = database.create_catalog_undo_capture()
            try:
                category_id = database.add_category(name.strip())
                self._push_sqlite_catalog_capture("Create category", token)
            except (ValueError, sqlite3.Error) as error:
                database.discard_catalog_undo_capture(token)
                messagebox.showerror("Could not create category", str(error), parent=dialog)
                return
            category_rows = database.categories()
            labels.clear()
            names.clear()
            for item in category_rows:
                label = f"{item['name']} ({item['id']})"
                if label in labels:
                    label = f"{label} [{item['id'][:6]}]"
                labels[label] = item["id"]
                names[item["id"]] = label
            picker = next(
                child for child in controls.winfo_children()
                if isinstance(child, ttk.Combobox)
            )
            picker.configure(values=list(labels))
            selected_category.set(names[category_id])

        def create_entity() -> None:
            if not database_is_current():
                return
            selected = [rows[iid] for iid in table.selection() if iid in rows]
            entity_suggestions = [
                item for item in selected if str(item.get("entity_name", "")).strip()
            ]
            entity_names = {
                str(item.get("entity_name", "")).strip()
                for item in entity_suggestions
            }
            entity_types = {
                str(item.get("entity_type", "")).strip()
                for item in entity_suggestions
            }
            usage_contexts = {
                str(item.get("usage_context", "")).strip()
                for item in entity_suggestions
            }
            roles = {
                str(item.get("role", "")).strip()
                for item in entity_suggestions
            }
            game_ids = {str(item["game_id"]) for item in entity_suggestions}
            texture_ids = list(dict.fromkeys(
                str(item["texture_id"]) for item in entity_suggestions
            ))
            if (
                not entity_suggestions or len(entity_names) != 1 or len(entity_types) != 1
                or len(usage_contexts) > 1 or len(roles) > 1 or len(game_ids) != 1
            ):
                messagebox.showinfo(
                    "Select entity suggestions",
                    "Select rows with one entity suggestion and exact game release; "
                    "role and usage-context suggestions must also agree.",
                    parent=dialog,
                )
                return
            suggested_name = next(iter(entity_names))
            suggested_type = next(iter(entity_types))
            usage_context = next(iter(usage_contexts), "")
            role = next(iter(roles), "") or "Unspecified"
            name = simpledialog.askstring(
                "Create entity", "Review entity name:", initialvalue=suggested_name,
                parent=dialog,
            )
            if not name or not name.strip():
                return
            token = database.create_catalog_undo_capture()
            try:
                with database.transaction():
                    if not any(
                        item["name"].casefold() == suggested_type.casefold()
                        for item in database.entity_types()
                    ):
                        database.add_entity_type(suggested_type)
                    entity_id = database.create_entity(
                        name.strip(), suggested_type, game_id=next(iter(game_ids)),
                        confirmation_status="suggested",
                    )
                    for texture_id in texture_ids:
                        database.associate_texture(
                            texture_id, entity_id, role=role,
                            usage_context=usage_context,
                            confirmation_status="suggested", preserve_existing=True,
                        )
                self._push_sqlite_catalog_capture("Create entity from folder", token)
            except (ValueError, KeyError, sqlite3.Error) as error:
                database.discard_catalog_undo_capture(token)
                messagebox.showerror("Could not create entity", str(error), parent=dialog)
                return
            self.refresh()
            load_page()
            status.set(
                f"Created suggested entity {name.strip()!r} with role {role!r} "
                f"for {len(texture_ids)} texture(s)."
            )

        def choose_existing_entity() -> None:
            if not database_is_current():
                return
            selected = [rows[iid] for iid in table.selection() if iid in rows]
            entity_suggestions = [
                item for item in selected if str(item.get("entity_name", "")).strip()
            ]
            game_ids = {str(item["game_id"]) for item in entity_suggestions}
            texture_ids = list(dict.fromkeys(
                str(item["texture_id"]) for item in entity_suggestions
            ))
            roles = {
                str(item.get("role", "")).strip()
                for item in entity_suggestions
            }
            usage_contexts = {
                str(item.get("usage_context", "")).strip()
                for item in entity_suggestions
            }
            if (
                not entity_suggestions or len(game_ids) != 1
                or len(roles) > 1 or len(usage_contexts) > 1
            ):
                messagebox.showinfo(
                    "Select compatible suggestions",
                    "Select entity suggestions from one exact release with matching role and "
                    "usage-context evidence.",
                    parent=dialog,
                )
                return
            role = next(iter(roles), "") or "Unspecified"
            usage_context = next(iter(usage_contexts), "")
            query = simpledialog.askstring(
                "Choose encyclopedia entity",
                "Search entities associated with the selected exact game release:",
                parent=dialog,
            )
            if query is None:
                return
            release_id = next(iter(game_ids))
            try:
                matches, total = database.search_entities(
                    query, release_id=release_id, limit=100,
                )
            except (ValueError, sqlite3.Error) as error:
                messagebox.showerror("Could not search entities", str(error), parent=dialog)
                return
            if not matches:
                messagebox.showinfo(
                    "No matching entities",
                    "No entities matched that search within the selected game release.",
                    parent=dialog,
                )
                return

            release = database.connection.execute(
                """SELECT title,disc_serial,region,revision FROM games WHERE id=?""",
                (release_id,),
            ).fetchone()
            release_label = " · ".join(filter(None, (
                release["title"] if release else "",
                release["disc_serial"] if release else "",
                release["region"] if release else "",
                f"Revision {release['revision']}" if release and release["revision"] else "",
                f"release {release_id[:8]}",
            )))
            chooser = tk.Toplevel(dialog)
            chooser.title("Select exact-release entity")
            chooser.transient(dialog)
            panel = ttk.Frame(chooser, padding=10)
            panel.pack(fill="both", expand=True)
            ttk.Label(
                panel,
                text=(
                    f"Release scope: {release_label}. Choose an entity already associated "
                    "with this exact release; unscoped entities are excluded. Names are not "
                    "unique, so confirm the type and identifier."
                    + (f" Showing the first 100 of {total} matches." if total > 100 else "")
                ),
                wraplength=560,
            ).pack(fill="x", pady=(0, 8))
            entity_table = ttk.Treeview(
                panel, columns=("name", "type", "status", "id"),
                show="headings", selectmode="browse", height=min(12, len(matches)),
            )
            for column, title, width in (
                ("name", "Entity", 200), ("type", "Type", 130),
                ("status", "Status", 110), ("id", "Identifier", 180),
            ):
                entity_table.heading(column, text=title)
                entity_table.column(column, width=width)
            entity_table.pack(fill="both", expand=True)
            self._bind_copy_menu(entity_table)
            for item in matches:
                entity_table.insert(
                    "", "end", iid=item["id"],
                    values=(
                        item["name"], item["entity_type"],
                        item["confirmation_status"], item["id"],
                    ),
                )
            apply_button = ttk.Button(panel, text="Associate selected", state="disabled")
            apply_button.pack(side="right", pady=(8, 0))
            ttk.Button(panel, text="Cancel", command=chooser.destroy).pack(
                side="right", padx=(0, 6), pady=(8, 0),
            )

            def update_entity_selection(_event: Any = None) -> None:
                apply_button.configure(
                    state="normal" if entity_table.selection() else "disabled"
                )

            entity_table.bind("<<TreeviewSelect>>", update_entity_selection)

            def associate_selected_entity() -> None:
                if not database_is_current():
                    chooser.destroy()
                    return
                entity_selection = entity_table.selection()
                if not entity_selection:
                    return
                entity_id = entity_selection[0]
                token = None
                try:
                    token = database.create_catalog_undo_capture()
                    with database.transaction():
                        for texture_id in texture_ids:
                            database.associate_texture(
                                texture_id, entity_id, role=role,
                                usage_context=usage_context,
                                confirmation_status="suggested", preserve_existing=True,
                            )
                    self._push_sqlite_catalog_capture(
                        "Associate existing encyclopedia entity", token,
                    )
                except (ValueError, KeyError, sqlite3.Error) as error:
                    if token:
                        database.discard_catalog_undo_capture(token)
                    messagebox.showerror(
                        "Could not associate entity", str(error), parent=chooser,
                    )
                    return
                chooser.destroy()
                self.refresh()
                status.set(
                    f"Associated the selected entity with {len(texture_ids)} texture(s) "
                    "as suggested documentation."
                )

            apply_button.configure(command=associate_selected_entity)
            chooser.protocol("WM_DELETE_WINDOW", chooser.destroy)
            try:
                chooser.grab_set()
            except tk.TclError:
                pass

        def accept_selected() -> None:
            if not database_is_current():
                return
            selected = [rows[iid] for iid in table.selection()]
            if not selected:
                return
            token = None
            try:
                token = database.create_catalog_undo_capture()
                count = database.accept_semantic_folder_suggestions(selected)
                self._push_sqlite_catalog_capture("Accept folder categories", token)
            except (ValueError, KeyError, sqlite3.Error) as error:
                if token:
                    database.discard_catalog_undo_capture(token)
                messagebox.showerror("Could not accept suggestions", str(error), parent=dialog)
                return
            self.refresh()
            load_page()
            status.set(f"Confirmed {count} categories; existing classifications were preserved.")

        def next_page() -> None:
            nonlocal cursor
            cursor = next_cursor
            load_page()

        def restart() -> None:
            nonlocal cursor
            cursor = None
            load_page()

        ttk.Button(controls, text="Edit selected", command=edit_selected).pack(side="left", padx=4)
        ttk.Button(controls, text="Accept selected", command=accept_selected).pack(side="left")
        ttk.Button(controls, text="Reject selected", command=reject_selected).pack(side="left", padx=4)
        ttk.Button(controls, text="Save rule", command=save_rules).pack(side="left", padx=4)
        ttk.Button(controls, text="Remove rule", command=remove_rules).pack(side="left", padx=4)
        ttk.Button(controls, text="Create category…", command=create_category).pack(side="left")
        ttk.Button(controls, text="Create entity…", command=create_entity).pack(side="left", padx=4)
        ttk.Button(
            controls, text="Choose entity…", command=choose_existing_entity,
        ).pack(side="left")
        self._bind_responsive_toolbar(controls)
        navigation = ttk.Frame(frame)
        navigation.pack(fill="x", pady=(8, 0))
        ttk.Label(navigation, textvariable=status).pack(side="left")
        ttk.Button(navigation, text="Refresh from start", command=restart).pack(side="right")
        next_button = ttk.Button(navigation, text="Next page", command=next_page)
        next_button.pack(side="right", padx=4)
        load_page()

    def _manage_semantic_folder_rules(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showinfo(
                "Semantic folder rules", "Open a SQLite catalog first.", parent=self.root,
            )
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Semantic folder rules")
        dialog.transient(self.root)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text="Rules add review suggestions when folder labels and optional hierarchy conditions match.",
            wraplength=480,
        ).pack(fill="x", pady=(0, 8))
        listing = tk.Listbox(frame, height=10, width=64, exportselection=False)
        listing.pack(fill="both", expand=True)
        categories = database.categories()
        category_labels = {
            f"{item['name']} ({item['id']})": item["id"] for item in categories
        }
        category_names = {item["id"]: item["name"] for item in categories}
        name = tk.StringVar()
        category = tk.StringVar()
        fields = ttk.Frame(frame)
        fields.pack(fill="x", pady=(8, 0))
        ttk.Label(fields, text="Folder name").grid(row=0, column=0, sticky="w")
        ttk.Entry(fields, textvariable=name, width=20).grid(
            row=0, column=1, sticky="ew", padx=5,
        )
        ttk.Label(fields, text="Suggest category").grid(row=0, column=2, sticky="w")
        ttk.Combobox(
            fields, textvariable=category, values=list(category_labels),
            state="readonly", width=28,
        ).grid(row=0, column=3, sticky="ew", padx=5)
        aliases = tk.StringVar()
        ttk.Label(fields, text="Aliases (comma-separated)").grid(
            row=1, column=0, sticky="w", pady=(5, 0),
        )
        ttk.Entry(fields, textvariable=aliases, width=30).grid(
            row=1, column=1, sticky="ew", padx=5, pady=(5, 0),
        )
        parent = tk.StringVar()
        ttk.Label(fields, text="Required parent").grid(
            row=1, column=2, sticky="w", pady=(5, 0),
        )
        ttk.Entry(fields, textvariable=parent, width=24).grid(
            row=1, column=3, sticky="ew", padx=5, pady=(5, 0),
        )
        ancestors = tk.StringVar()
        ttk.Label(fields, text="Required ancestors").grid(
            row=2, column=0, sticky="w", pady=(5, 0),
        )
        ttk.Entry(fields, textvariable=ancestors, width=30).grid(
            row=2, column=1, sticky="ew", padx=5, pady=(5, 0),
        )
        path_pattern = tk.StringVar()
        ttk.Label(fields, text="Path pattern (/; * and ** wildcards)").grid(
            row=2, column=2, sticky="w", pady=(5, 0),
        )
        ttk.Entry(fields, textvariable=path_pattern, width=24).grid(
            row=2, column=3, sticky="ew", padx=5, pady=(5, 0),
        )
        game_serial = tk.StringVar()
        ttk.Label(fields, text="Game serial").grid(
            row=3, column=0, sticky="w", pady=(5, 0),
        )
        ttk.Entry(fields, textvariable=game_serial, width=20).grid(
            row=3, column=1, sticky="ew", padx=5, pady=(5, 0),
        )
        release_id = tk.StringVar()
        ttk.Label(fields, text="Exact release ID").grid(
            row=3, column=2, sticky="w", pady=(5, 0),
        )
        ttk.Entry(fields, textvariable=release_id, width=24).grid(
            row=3, column=3, sticky="ew", padx=5, pady=(5, 0),
        )
        fields.columnconfigure(1, weight=1)
        fields.columnconfigure(3, weight=1)
        status = tk.StringVar()

        def refresh(selected: int | None = None) -> None:
            listing.delete(0, "end")
            for rule in self._semantic_folder_rules:
                listing.insert(
                    "end",
                    f"{rule['name']}  →  "
                    f"{category_names.get(rule['category_id'], rule['category_id'])} "
                    f"({rule['category_id']})"
                    + (f" · aliases: {', '.join(rule['aliases'])}"
                       if rule.get("aliases") else "")
                    + (f" · path: {'/'.join(rule['path_pattern'])}"
                       if rule.get("path_pattern") else "")
                    + (f" · serial: {rule['game_serial']}"
                       if rule.get("game_serial") else "")
                    + (f" · release: {rule['release_id']}"
                       if rule.get("release_id") else ""),
                )
            if selected is not None and selected < listing.size():
                listing.selection_set(selected)

        def add_rule() -> None:
            folder_name = name.get().strip()
            category_id = category_labels.get(category.get())
            normalized = normalize_folder_component(folder_name)
            alias_values = [
                value.strip() for value in aliases.get().split(",")
                if value.strip()
            ]
            parent_value = parent.get().strip()
            ancestor_values = [
                value.strip() for value in ancestors.get().split(",")
                if value.strip()
            ]
            pattern_parts = [
                value.strip() for value in path_pattern.get().split("/")
                if value.strip()
            ]
            serial_value = game_serial.get().strip()
            normalized_game_serial = normalize_serial(serial_value) if serial_value else None
            release_value = release_id.get().strip()
            if (
                not normalized or len(folder_name) > 120
                or any(char in folder_name for char in "/\\\x00")
                or category_id is None
            ):
                status.set("Enter one folder name and choose a category.")
                return
            if (
                len(alias_values) > 20
                or any(len(alias) > 120 or any(char in alias for char in "/\\\x00")
                       for alias in alias_values)
                or len(parent_value) > 120
                or any(char in parent_value for char in "/\\\x00")
                or len(ancestor_values) > 20
                or any(len(item) > 120 or any(char in item for char in "/\\\x00")
                       for item in ancestor_values)
                or len(pattern_parts) > 32
                or any(part not in ("*", "**") and (
                    len(part) > 120 or any(char in part for char in "\\\x00")
                ) for part in pattern_parts)
                or (serial_value and normalized_game_serial is None)
                or len(release_value) > 512 or "\x00" in release_value
            ):
                status.set("Rule conditions contain an invalid value.")
                return
            rules = self._semantic_folder_rules
            new_rule = {"name": folder_name, "category_id": category_id}
            if alias_values:
                new_rule["aliases"] = list(dict.fromkeys(alias_values))
            if parent_value:
                new_rule["parent"] = parent_value
            if ancestor_values:
                new_rule["ancestors"] = list(dict.fromkeys(ancestor_values))
            if pattern_parts:
                new_rule["path_pattern"] = pattern_parts
            if normalized_game_serial:
                new_rule["game_serial"] = normalized_game_serial
            if release_value:
                new_rule["release_id"] = release_value
            if new_rule in rules:
                status.set("That semantic folder rule already exists.")
                return
            if len(rules) >= 100:
                status.set("The workspace supports at most 100 semantic rules.")
                return
            rules.append(new_rule)
            self._save_workspace_preferences()
            name.set("")
            aliases.set("")
            parent.set("")
            ancestors.set("")
            path_pattern.set("")
            game_serial.set("")
            release_id.set("")
            refresh(len(rules) - 1)
            status.set("Saved semantic folder rule.")

        def remove_selected() -> None:
            selected = list(listing.curselection())
            for index in reversed(selected):
                del self._semantic_folder_rules[index]
            if selected:
                self._save_workspace_preferences()
                refresh(min(selected[0], len(self._semantic_folder_rules) - 1))
            status.set(f"Removed {len(selected)} semantic folder rule(s).")

        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(actions, text="Add rule", command=add_rule).pack(side="left")
        ttk.Button(actions, text="Remove selected", command=remove_selected).pack(
            side="left", padx=5,
        )
        ttk.Label(actions, textvariable=status).pack(side="left", padx=8)
        refresh()

    def _manage_folder_classification_rules(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("Folder classification rules")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text="Rules match an exact directory name at any depth. The deepest matching folder wins.",
            wraplength=440,
        ).pack(fill="x", pady=(0, 8))
        listing = tk.Listbox(frame, height=8, width=54, exportselection=False)
        listing.pack(fill="x", expand=True)
        rules = list(self._folder_classification_rules)

        def refresh_rules(selected: int | None = None) -> None:
            listing.delete(0, "end")
            for rule in rules:
                listing.insert(
                    "end", f"{rule['name']}  →  {rule['source_kind'].title()}"
                )
            if selected is not None and selected < len(rules):
                listing.selection_set(selected)

        fields = ttk.Frame(frame)
        fields.pack(fill="x", pady=(8, 0))
        ttk.Label(fields, text="Folder name").grid(row=0, column=0, sticky="w")
        name_var = tk.StringVar()
        name_entry = ttk.Entry(fields, textvariable=name_var, width=30)
        name_entry.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        ttk.Label(fields, text="Classify as").grid(row=0, column=1, sticky="w")
        kind_var = tk.StringVar(value="Dump")
        kind_select = ttk.Combobox(
            fields, textvariable=kind_var, values=("Dump", "Replacement"),
            state="readonly", width=14,
        )
        kind_select.grid(row=1, column=1, sticky="ew")
        fields.columnconfigure(0, weight=1)

        def select_rule(_event: Any = None) -> None:
            selection = listing.curselection()
            if selection:
                rule = rules[selection[0]]
                name_var.set(rule["name"])
                kind_var.set(rule["source_kind"].title())

        listing.bind("<<ListboxSelect>>", select_rule)

        def add_rule() -> None:
            name = name_var.get().strip()
            kind = kind_var.get().casefold()
            normalized = normalize_folder_component(name)
            if (
                not name or len(name) > 120 or any(char in name for char in "/\\\x00")
                or kind not in {"dump", "replacement"}
            ):
                messagebox.showerror(
                    "Invalid folder rule",
                    "Enter one folder name (without path separators) and choose a classification.",
                    parent=dialog,
                )
                return
            selection = listing.curselection()
            if selection:
                index = selection[0]
                duplicate = next(
                    (i for i, rule in enumerate(rules)
                     if i != index and normalize_folder_component(rule["name"]) == normalized),
                    None,
                )
                if duplicate is not None:
                    messagebox.showerror(
                        "Duplicate folder rule", "That folder name already has a rule.",
                        parent=dialog,
                    )
                    return
                rules[index] = {"name": name, "source_kind": kind}
                refresh_rules(index)
                return
            if any(normalize_folder_component(rule["name"]) == normalized for rule in rules):
                messagebox.showerror(
                    "Duplicate folder rule", "That folder name already has a rule.",
                    parent=dialog,
                )
                return
            if len(rules) >= 100:
                messagebox.showerror(
                    "Folder rule limit", "Remove a rule before adding another.",
                    parent=dialog,
                )
                return
            rules.append({"name": name, "source_kind": kind})
            refresh_rules(len(rules) - 1)

        def remove_rule() -> None:
            selection = listing.curselection()
            if selection:
                index = selection[0]
                rules.pop(index)
                refresh_rules(min(index, len(rules) - 1) if rules else None)

        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(actions, text="Add / update", command=add_rule).pack(side="left")
        ttk.Button(actions, text="Remove", command=remove_rule).pack(side="left", padx=6)

        def save_and_close() -> None:
            self._folder_classification_rules = rules
            self._save_workspace_preferences()
            dialog.destroy()

        ttk.Button(
            actions, text="Save", command=save_and_close,
        ).pack(side="right")
        ttk.Button(
            actions, text="Cancel", command=dialog.destroy,
        ).pack(side="right", padx=(0, 6))
        refresh_rules()
        name_entry.focus_set()
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        try:
            dialog.grab_set()
        except tk.TclError:
            pass

    def _restore_workspace_split(self) -> None:
        width = self._workspace_preferences.get("inspector_width")
        if width and self._workspace_inspector_visible and self._workspace_pane.panes():
            available = self._workspace_pane.winfo_width()
            minimum_inspector_width = min(280, available)
            minimum_texture_list_width = min(
                720, max(0, available - minimum_inspector_width),
            )
            maximum_position = max(
                minimum_texture_list_width,
                available - minimum_inspector_width,
            )
            position = max(
                minimum_texture_list_width,
                min(
                    maximum_position,
                    available - max(minimum_inspector_width, int(width)),
                ),
            )
            try:
                self._workspace_pane.sashpos(0, position)
            except tk.TclError:
                return
        preferred_tab = self._workspace_preferences.get("inspector_tab", "Details")
        if preferred_tab in {"Details", "Edit", "Versions", "Advanced"}:
            try:
                self.detail_tabs.select(
                    next(
                        tab for tab in self.detail_tabs.tabs()
                        if self.detail_tabs.tab(tab, "text") == preferred_tab
                    )
                )
            except (StopIteration, tk.TclError, AttributeError):
                pass
        if getattr(self, "_encyclopedia_panes", None) is not None:
            _schedule_owned_callback(self.root, 0, self._restore_entity_results_split)

    def _workspace_pane_resized(self, event: Any) -> None:
        if event.widget is not self._workspace_pane:
            return
        previous_width = self._workspace_pane_configured_width
        self._workspace_pane_configured_width = event.width
        if (
            previous_width != event.width
            and self._workspace_inspector_visible
            and len(self._workspace_pane.panes()) >= 2
        ):
            self._restore_workspace_split()

    def _resize_detail_action_labels(self, event: Any) -> None:
        compact = event.width < 380
        if compact == self._detail_action_compact:
            return
        self._detail_action_compact = compact
        for button, (full_text, compact_text) in zip(
            self._detail_action_buttons, self._detail_action_labels,
        ):
            button.configure(text=compact_text if compact else full_text)

    def _resize_game_overview_text(self, event: Any) -> None:
        wraplength = max(100, event.width - 24)
        for label in (
            self._game_overview_title_label,
            self._game_overview_release_label,
            self._game_overview_summary_label,
        ):
            if int(label.cget("wraplength") or 0) != wraplength:
                label.configure(wraplength=wraplength)
        cover_label = (
            "Cover…" if event.width < 500 else "Download cover…"
        )
        if self._overview_download_cover_button.cget("text") != cover_label:
            self._overview_download_cover_button.configure(text=cover_label)

    def _bind_responsive_toolbar(
        self, toolbar: Any, *, minimum_cell_width: int = 170,
    ) -> None:
        """Reflow packed toolbar controls into a grid as their window narrows."""
        previous_columns: int | None = None
        reflow_scheduled = False

        def apply_reflow() -> None:
            nonlocal previous_columns
            width = int(toolbar.winfo_width())
            if width <= 1:
                width = int(toolbar.winfo_reqwidth())
            controls = list(toolbar.winfo_children())
            if not controls:
                return
            columns = max(1, min(len(controls), width // minimum_cell_width))
            if columns == previous_columns:
                return
            previous_columns = columns
            for control in controls:
                manager = control.winfo_manager()
                if manager == "pack":
                    control.pack_forget()
                elif manager == "grid":
                    control.grid_forget()
            for column in range(len(controls)):
                toolbar.columnconfigure(
                    column, weight=1 if column < columns else 0,
                )
            for index, control in enumerate(controls):
                control.grid(
                    row=index // columns, column=index % columns,
                    sticky="ew", padx=3, pady=2,
                )

        def reflow(_event: Any = None) -> None:
            nonlocal reflow_scheduled
            if reflow_scheduled:
                return
            reflow_scheduled = True

            def apply_when_idle() -> None:
                nonlocal reflow_scheduled
                reflow_scheduled = False
                if toolbar.winfo_exists():
                    apply_reflow()

            toolbar.after_idle(apply_when_idle)

        toolbar.bind("<Configure>", reflow, add="+")
        reflow()

    def _resize_encyclopedia_search_filters(self, event: Any) -> None:
        if event.width < 760:
            type_width, category_width = 11, 12
        elif event.width < 980:
            type_width, category_width = 14, 15
        else:
            type_width = category_width = 19
        for picker, width in (
            (self._encyclopedia_type_filter, type_width),
            (self._encyclopedia_category_filter_picker, category_width),
        ):
            if int(picker.cget("width")) != width:
                picker.configure(width=width)

    def _resize_encyclopedia_game_filters(self, event: Any) -> None:
        if event.width < 760:
            game_width, release_width = 14, 18
        elif event.width < 980:
            game_width, release_width = 20, 28
        else:
            game_width, release_width = 28, 45
        for picker, width in (
            (self._encyclopedia_game_filter_picker, game_width),
            (self._encyclopedia_release_filter_picker, release_width),
        ):
            if int(picker.cget("width")) != width:
                picker.configure(width=width)

    def _resize_encyclopedia_collection_filters(self, event: Any) -> None:
        compact = event.width < 540
        if compact == self._encyclopedia_collection_filter_compact:
            return
        self._encyclopedia_collection_filter_compact = compact
        self._encyclopedia_nested_toggle.pack_forget()
        self._encyclopedia_collection_filter_choices.pack_forget()
        if compact:
            self._encyclopedia_nested_toggle.configure(text="Include nested")
            self._encyclopedia_nested_toggle.pack(fill="x", anchor="w")
            self._encyclopedia_collection_filter_choices.pack(fill="x")
            context_width, role_width = 9, 10
        else:
            self._encyclopedia_nested_toggle.configure(text="Include nested entities")
            self._encyclopedia_nested_toggle.pack(side="left")
            self._encyclopedia_collection_filter_choices.pack(
                side="left", padx=(6, 0),
            )
            context_width, role_width = 14, 16
        self._encyclopedia_context_picker.configure(width=context_width)
        self._encyclopedia_role_filter_picker.configure(width=role_width)

    def _refresh_workspace_overview(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None or not hasattr(self, "_overview_stats"):
            return
        connection = database.connection
        stats = connection.execute(
            """SELECT
                 (SELECT COUNT(*) FROM games) AS games,
                 (SELECT COUNT(*) FROM textures) AS textures,
                 (SELECT COUNT(*) FROM textures t
                  WHERE (TRIM(t.description)!=''
                         AND COALESCE(json_extract(
                             t.metadata_json,'$.description_origin'),'')
                             !='folder_filename_suggestion')
                      OR json_array_length(t.tags_json)>0
                     OR COALESCE(json_extract(t.metadata_json,'$.display_name'),'')!=''
                     OR EXISTS(SELECT 1 FROM texture_categories tc
                               WHERE tc.texture_id=t.id)
                     OR EXISTS(SELECT 1 FROM texture_entity_associations a
                               WHERE a.texture_id=t.id)) AS documented,
                 (SELECT COUNT(*) FROM textures t
                  WHERE NOT EXISTS(SELECT 1 FROM texture_categories tc
                                   WHERE tc.texture_id=t.id)
                    AND NOT EXISTS(SELECT 1 FROM texture_entity_associations a
                                   WHERE a.texture_id=t.id)) AS review"""
        ).fetchone()
        for key in ("games", "textures", "documented", "review"):
            self._overview_stats[key].set(f"{stats[key]:,}")
        if stats["textures"]:
            self._overview_onboarding.pack_forget()
        else:
            self._overview_onboarding.pack(fill="x", pady=(6, 0))

        for child in self._overview_recent_games.winfo_children():
            child.destroy()
        visible_recent: list[dict[str, str]] = []
        for item in self._recent_games:
            release = connection.execute(
                "SELECT id,title,disc_serial FROM games WHERE id=?", (item["id"],)
            ).fetchone()
            if (
                release is None or release["title"] != item["title"]
                or release["disc_serial"] != item["serial"]
            ):
                continue
            visible_recent.append(item)
            label = release["title"]
            if release["disc_serial"]:
                label += f"  ·  {release['disc_serial']}"
            ttk.Button(
                self._overview_recent_games, text=label,
                command=lambda release_id=release["id"]: self.open_game_encyclopedia(
                    release_id
                ),
            ).pack(fill="x", pady=2)
        if not visible_recent:
            ttk.Label(
                self._overview_recent_games, text="Explore a game to see it here.",
                style="CardHint.TLabel",
            ).pack(anchor="w")
        self._recent_games = visible_recent
        self.status.set(
            f"Overview · {stats['games']:,} games · {stats['textures']:,} textures"
        )

    def reset_workspace_layout(self) -> None:
        self._workspace_sidebar_width = 176
        self._workspace_sidebar_visible = True
        self._workspace_inspector_visible = True
        self._encyclopedia_results_visible = True
        self._encyclopedia_results_width = 320
        self.show_gallery_metadata = False
        self.gallery_metadata_var.set(False)
        self.thumbnail_size = 224
        self.thumbnail_size_picker.set("224")
        self.thumbnail_size_value.set("224px")
        self.view_mode = "gallery"
        self._gallery_entity_view = True
        self._texture_filters_visible = False
        self._texture_filters_frame.pack_forget()
        self.texture_filters_button.configure(text="Filters ▾")
        self._toolbar_options_visible = False
        self._texture_actions_options.pack_forget()
        self.toolbar_options_button.configure(text="View options ▾")
        self._workspace_sidebar.pack(side="left", fill="y", before=self.status_label)
        self._sidebar_resize_handle.pack(side="left", fill="y", before=self.status_label)
        self._workspace_sidebar.configure(width=self._workspace_sidebar_width)
        self._workspace_sidebar.pack_propagate(False)
        if not self._sidebar_contents.winfo_manager():
            self._sidebar_contents.pack(fill="both", expand=True, pady=(8, 0))
        if len(self._workspace_pane.panes()) == 1:
            self._workspace_pane.add(self._workspace_inspector, weight=1)
        self.inspector_toggle_button.configure(text="Hide inspector")
        if getattr(self, "_encyclopedia_listing_frame", None) is not None:
            if str(self._encyclopedia_listing_frame) not in self._encyclopedia_panes.panes():
                self._encyclopedia_panes.insert(
                    0, self._encyclopedia_listing_frame, weight=1,
                )
            self._encyclopedia_results_toggle_button.configure(text="Hide results")
            _schedule_owned_callback(self.root, 0, self._restore_entity_results_split)
        self.gallery_button.configure(text="Table view")
        self.root.geometry(f"{min(1280, self.root.winfo_screenwidth())}x"
                           f"{min(760, self.root.winfo_screenheight())}+0+0")
        _schedule_owned_callback(self.root, 0, self._restore_workspace_split)
        self._save_workspace_preferences()
        self.refresh()

    def _open_workspace_overview(self) -> None:
        self._game_overview_frame.pack_forget()
        self._review_center_frame.pack_forget()
        encyclopedia = getattr(self, "_encyclopedia_window", None)
        if encyclopedia is not None:
            encyclopedia.pack_forget()
        self._encyclopedia_inspector_active = False
        self._universal_search_frame.pack_forget()
        self._texture_actions_frame.pack_forget()
        for widget in self._texture_workspace_widgets:
            widget.pack_forget()
        self._texture_filters_frame.pack_forget()
        self._workspace_overview.pack(
            fill="both", expand=True, before=self.status_label,
        )
        self._refresh_workspace_overview()

    def _refresh_review_center_counts(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            for value in self._review_center_count_vars.values():
                value.set("—")
            self.status.set("Review Center · open a SQLite catalog to see available counts")
            return
        try:
            fields = (
                "name", "description", "category", "entity", "role",
                "local_image", "confirmation",
            )
            _records, documentation_count = database.query_page(
                review_missing=fields, limit=1,
            )
            _records, unconfirmed_count = database.query_page(
                review_missing=("confirmation",), limit=1,
            )
            _records, correction_count = database.catalog_correction_page(
                query="", correction_filter="all",
                folder_rules=getattr(self, "_folder_classification_rules", ()),
                limit=1, offset=0,
            )
        except (sqlite3.DatabaseError, ValueError) as error:
            for value in self._review_center_count_vars.values():
                value.set("Unavailable")
            self.status.set(f"Review Center · counts unavailable: {error}")
            return
        if self._active_sqlite_catalog() is not database:
            for value in self._review_center_count_vars.values():
                value.set("Not calculated")
            self.status.set(
                "Review Center · catalog changed; calculate counts again for the active catalog"
            )
            return
        self._review_center_count_vars["documentation"].set(
            f"{documentation_count:,}"
        )
        self._review_center_count_vars["unconfirmed"].set(
            f"{unconfirmed_count:,}"
        )
        self._review_center_count_vars["corrections"].set(
            f"{correction_count:,}"
        )
        self.status.set(
            f"Review Center · {documentation_count:,} documentation candidates · "
            f"{correction_count:,} catalog correction candidates"
        )

    def _open_review_center(self) -> None:
        self._workspace_overview.pack_forget()
        self._game_overview_frame.pack_forget()
        self._universal_search_frame.pack_forget()
        self._texture_actions_frame.pack_forget()
        for widget in self._texture_workspace_widgets:
            widget.pack_forget()
        self._texture_filters_frame.pack_forget()
        encyclopedia = getattr(self, "_encyclopedia_window", None)
        if encyclopedia is not None:
            encyclopedia.pack_forget()
        self._encyclopedia_inspector_active = False
        if self._workspace_pane.winfo_manager():
            self._workspace_pane.pack_forget()
        self._review_center_frame.pack(
            fill="both", expand=True, before=self.status_label,
        )
        self.workspace_title.set("Review Center")
        self._update_workspace_nav_selection("Review Center")
        for value in self._review_center_count_vars.values():
            value.set("Not calculated")
        self.status.set(
            "Review Center · optional counts run only when you request them"
        )

    def _review_center_open_lod(self) -> None:
        selected = list(dict.fromkeys(
            list(getattr(self, "_selected_texture_ids", set()))
            + list(getattr(self, "_gallery_selection", set()))
        ))
        if not selected:
            self._show_texture_workspace()
            self.status.set(
                "Select a texture, then return to Review Center to compare its LOD candidates."
            )
            return
        self.open_lod_review(selected[0])

    def open_duplicate_target_review(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showinfo(
                "Duplicate-target review unavailable",
                "Open a SQLite catalog to review duplicate-target candidates.",
                parent=self.root,
            )
            return
        filename = str(database.filename)
        if (
            filename == ":memory:"
            or "mode=memory" in filename.lower()
            or filename.lower().startswith("file::memory:")
        ):
            messagebox.showinfo(
                "Duplicate-target review unavailable",
                "This review needs a file-backed SQLite catalog so the potentially slow "
                "search can use a separate read-only connection. The in-memory catalog "
                "was not accessed from a worker thread.",
                parent=self.root,
            )
            return

        dialog = tk.Toplevel(self.root)
        dialog.title("Duplicate replacement-target candidates")
        dialog.geometry("1120x720")
        dialog.minsize(760, 500)
        dialog.transient(self.root)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(2, weight=2)
        dialog.rowconfigure(5, weight=1)
        query_queue: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=1)
        query_alive = threading.Event()
        query_alive.set()
        query_state = {"busy": False, "kind": "", "offset": 0, "representative_id": None}
        query_marker = {
            "value": (
                database.connection.total_changes,
                database.connection.execute("PRAGMA data_version").fetchone()[0],
            ),
        }
        dialog.bind(
            "<Destroy>",
            lambda event: query_alive.clear() if event.widget is dialog else None,
            add="+",
        )

        ttk.Label(
            dialog, text=(
                "Candidates share a replacement identifier and filename within one release. "
                "Searching can take time on large catalogs. Review records manually; this view "
                "does not merge, edit, or confirm them."
            ),
            wraplength=1060, justify="left", padding=(12, 10),
        ).grid(row=0, column=0, sticky="ew")
        status_var = tk.StringVar(value="Candidate search has not finished yet.")
        ttk.Label(dialog, textvariable=status_var, padding=(12, 0, 12, 8)).grid(
            row=1, column=0, sticky="ew",
        )

        group_frame = ttk.LabelFrame(dialog, text="Candidate groups", padding=8)
        group_frame.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 8))
        group_frame.columnconfigure(0, weight=1)
        group_frame.rowconfigure(0, weight=1)
        group_columns = (
            "game", "serial", "identifier", "filename", "records",
            "descriptions", "inferred",
        )
        group_table = ttk.Treeview(
            group_frame, columns=group_columns, show="headings", selectmode="browse",
        )
        for column, label, width in (
            ("game", "Game / release", 250),
            ("serial", "Serial", 130),
            ("identifier", "Replacement identifier", 220),
            ("filename", "Filename key", 240),
            ("records", "Records", 75),
            ("descriptions", "Description variants", 125),
            ("inferred", "Inferred IDs", 90),
        ):
            group_table.heading(column, text=label)
            group_table.column(column, width=width, minwidth=65, stretch=column in (
                "game", "filename",
            ))
        group_table.grid(row=0, column=0, sticky="nsew")
        self._bind_copy_menu(group_table)
        group_scroll = ttk.Scrollbar(
            group_frame, orient="vertical", command=group_table.yview,
        )
        group_scroll.grid(row=0, column=1, sticky="ns")
        group_table.configure(yscrollcommand=group_scroll.set)

        group_nav = ttk.Frame(group_frame)
        group_nav.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        group_nav.columnconfigure(1, weight=1)
        group_offset = {"value": 0}
        group_total = {"value": 0}
        group_page_size = 50
        group_prev = ttk.Button(group_nav, text="Previous")
        group_next = ttk.Button(group_nav, text="Next")
        group_prev.grid(row=0, column=0, sticky="w")
        group_next.grid(row=0, column=2, sticky="e")
        group_page_var = tk.StringVar(value="")
        ttk.Label(group_nav, textvariable=group_page_var).grid(row=0, column=1)

        member_frame = ttk.LabelFrame(dialog, text="Records in selected group", padding=8)
        member_frame.grid(row=5, column=0, sticky="nsew", padx=10, pady=(0, 8))
        member_frame.columnconfigure(0, weight=1)
        member_frame.rowconfigure(0, weight=1)
        member_columns = ("id", "filename", "identifier", "description", "versions", "entities")
        member_table = ttk.Treeview(
            member_frame, columns=member_columns, show="headings", selectmode="browse",
        )
        for column, label, width in (
            ("id", "Texture ID", 180),
            ("filename", "Target filename", 250),
            ("identifier", "Identifier source", 120),
            ("description", "Description", 90),
            ("versions", "File versions", 95),
            ("entities", "Entity links", 85),
        ):
            member_table.heading(column, text=label)
            member_table.column(column, width=width, minwidth=65, stretch=column in (
                "id", "filename",
            ))
        member_table.grid(row=0, column=0, sticky="nsew")
        self._bind_copy_menu(member_table)
        member_scroll = ttk.Scrollbar(
            member_frame, orient="vertical", command=member_table.yview,
        )
        member_scroll.grid(row=0, column=1, sticky="ns")
        member_table.configure(yscrollcommand=member_scroll.set)

        member_nav = ttk.Frame(member_frame)
        member_nav.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        member_nav.columnconfigure(1, weight=1)
        member_offset = {"value": 0}
        member_total = {"value": 0}
        member_page_size = 50
        member_prev = ttk.Button(member_nav, text="Previous")
        member_next = ttk.Button(member_nav, text="Next")
        member_prev.grid(row=0, column=0, sticky="w")
        member_next.grid(row=0, column=2, sticky="e")
        member_page_var = tk.StringVar(value="")
        ttk.Label(member_nav, textvariable=member_page_var).grid(row=0, column=1)
        selected_group = {"id": None}

        def clear_rows(table: Any) -> None:
            for row_id in table.get_children():
                table.delete(row_id)

        def begin_query(
            kind: str, offset: int, representative_id: str | None = None,
        ) -> None:
            if query_state["busy"] or not query_alive.is_set():
                return
            query_state.update(
                busy=True, kind=kind, offset=offset,
                representative_id=representative_id,
            )
            group_table.configure(selectmode="none")
            member_table.configure(selectmode="none")
            group_prev.configure(state="disabled")
            group_next.configure(state="disabled")
            member_prev.configure(state="disabled")
            member_next.configure(state="disabled")
            if kind == "groups":
                status_var.set("Searching the catalog for candidate groups…")
            else:
                status_var.set("Loading the selected group’s records…")

            def worker() -> None:
                try:
                    with SQLiteCatalog.open_reader(filename) as reader:
                        reader.connection.set_progress_handler(
                            lambda: int(not query_alive.is_set()), 1000,
                        )
                        try:
                            if not query_alive.is_set():
                                return
                            if kind == "groups":
                                result = reader.duplicate_target_page(
                                    limit=group_page_size, offset=offset,
                                )
                            else:
                                result = reader.duplicate_target_members(
                                    representative_id, limit=member_page_size, offset=offset,
                                )
                        finally:
                            reader.connection.set_progress_handler(None, 0)
                    payload = (kind, offset, representative_id, result, None)
                except Exception as error:
                    if not query_alive.is_set():
                        return
                    payload = (kind, offset, representative_id, None, error)
                if query_alive.is_set():
                    try:
                        query_queue.put_nowait(payload)
                    except queue.Full:
                        pass

            threading.Thread(
                target=worker, name="duplicate-target-review", daemon=True,
            ).start()

        def load_member_page() -> None:
            representative_id = selected_group["id"]
            clear_rows(member_table)
            if not representative_id:
                member_total["value"] = 0
                member_page_var.set("No group selected")
                member_prev.configure(state="disabled")
                member_next.configure(state="disabled")
                return
            begin_query("members", member_offset["value"], representative_id)

        def display_member_page(rows: list[dict[str, Any]], total: int) -> None:
            member_total["value"] = total
            for row in rows:
                member_table.insert(
                    "", "end", iid=row["id"],
                    values=(
                        row["id"], row["pcsx2_filename"],
                        "Inferred" if row["pcsx2_identifier_explicit"] == 0 else "Explicit",
                        "Yes" if row["description"] else "No",
                        row["version_count"], row["association_count"],
                    ),
                )
            current_page = member_offset["value"] // member_page_size + 1
            pages = max(1, (total + member_page_size - 1) // member_page_size)
            member_page_var.set(f"Page {current_page} of {pages} · {total:,} records")
            member_prev.configure(
                state="normal" if member_offset["value"] > 0 else "disabled",
            )
            member_next.configure(
                state="normal"
                if member_offset["value"] + member_page_size < total else "disabled",
            )

        def load_group_page() -> None:
            clear_rows(group_table)
            clear_rows(member_table)
            selected_group["id"] = None
            member_page_var.set("Select a group to review its records")
            begin_query("groups", group_offset["value"])

        def display_group_page(rows: list[dict[str, Any]], total: int) -> None:
            group_total["value"] = total
            for row in rows:
                game_label = row["game"]
                if row.get("region"):
                    game_label += f" · {row['region']}"
                if row.get("revision"):
                    game_label += f" · {row['revision']}"
                group_table.insert(
                    "", "end", iid=row["representative_id"],
                    values=(
                        game_label, row["game_serial"], row["pcsx2_identifier"],
                        row["filename_key"], row["record_count"],
                        row["description_count"], row["inferred_identifier_count"],
                    ),
                )
            current_page = group_offset["value"] // group_page_size + 1
            pages = max(1, (total + group_page_size - 1) // group_page_size)
            group_page_var.set(f"Page {current_page} of {pages} · {total:,} groups")
            group_prev.configure(
                state="normal" if group_offset["value"] > 0 else "disabled",
            )
            group_next.configure(
                state="normal"
                if group_offset["value"] + group_page_size < total else "disabled",
            )
            if rows:
                representative_id = rows[0]["representative_id"]
                selected_group["id"] = representative_id
                group_table.selection_set(representative_id)
                load_member_page()
            else:
                member_page_var.set("No candidate records")
                status_var.set("No duplicate-target candidates found.")

        def on_group_selected(_event: Any = None) -> None:
            selected = group_table.selection()
            selected_id = selected[0] if selected else None
            if selected_id == selected_group["id"]:
                return
            selected_group["id"] = selected_id
            member_offset["value"] = 0
            load_member_page()

        def move_group_page(amount: int) -> None:
            group_offset["value"] = max(
                0, min(
                    group_offset["value"] + amount * group_page_size,
                    max(0, group_total["value"] - 1),
                ),
            )
            load_group_page()

        def move_member_page(amount: int) -> None:
            member_offset["value"] = max(
                0, min(
                    member_offset["value"] + amount * member_page_size,
                    max(0, member_total["value"] - 1),
                ),
            )
            load_member_page()

        def open_selected_texture() -> None:
            selected = member_table.selection()
            if not selected:
                messagebox.showinfo(
                    "Select a texture",
                    "Select a candidate record to open its existing texture review.",
                    parent=dialog,
                )
                return
            texture_id = selected[0]
            if self._active_sqlite_catalog() is not database:
                status_var.set("Catalog changed; close this review and reopen it.")
                return
            dialog.destroy()
            self.open_texture_by_id(texture_id)

        def poll_queries() -> None:
            if not query_alive.is_set() or not dialog.winfo_exists():
                return
            try:
                kind, offset, representative_id, result, error = query_queue.get_nowait()
            except queue.Empty:
                pass
            else:
                query_state["busy"] = False
                group_table.configure(selectmode="browse")
                member_table.configure(selectmode="browse")
                if self._active_sqlite_catalog() is not database or (
                    database.connection.total_changes,
                    database.connection.execute("PRAGMA data_version").fetchone()[0],
                ) != query_marker["value"]:
                    status_var.set("Catalog changed; close this review and reopen it.")
                    return
                if error is not None:
                    status_var.set(f"Candidate query failed: {error}")
                    group_prev.configure(state="disabled")
                    group_next.configure(state="disabled")
                    member_prev.configure(state="disabled")
                    member_next.configure(state="disabled")
                elif kind == "groups" and offset == group_offset["value"]:
                    display_group_page(*result)
                elif (
                    kind == "members"
                    and representative_id == selected_group["id"]
                    and offset == member_offset["value"]
                ):
                    display_member_page(*result)
                    group_selection = group_table.selection()
                    if group_selection:
                        item = group_table.item(group_selection[0], "values")
                        status_var.set(
                            f"Review-only candidate · {item[4]} matching records; "
                            "nothing was merged or confirmed."
                        )
            if query_alive.is_set():
                _schedule_owned_callback(dialog, 80, poll_queries)

        group_table.bind("<<TreeviewSelect>>", on_group_selected)
        group_prev.configure(command=lambda: move_group_page(-1))
        group_next.configure(command=lambda: move_group_page(1))
        member_prev.configure(command=lambda: move_member_page(-1))
        member_next.configure(command=lambda: move_member_page(1))
        member_table.bind("<Double-1>", lambda _event: open_selected_texture())
        buttons = ttk.Frame(dialog, padding=(10, 0, 10, 10))
        buttons.grid(row=6, column=0, sticky="ew")
        ttk.Button(
            buttons, text="Open selected texture…", command=open_selected_texture,
        ).pack(side="left")
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="right")
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        dialog.grab_set()
        self._duplicate_target_review_dialog = dialog
        load_group_page()
        _schedule_owned_callback(dialog, 80, poll_queries)

    def _navigate_textures(self) -> None:
        self._show_texture_workspace()

    def _navigate_gallery(self) -> None:
        self._show_texture_workspace()
        if self.view_mode != "gallery":
            self._toggle_gallery_view()

    def _toggle_advanced_details(self) -> None:
        self._advanced_details_visible = not self._advanced_details_visible
        if self._advanced_details_visible:
            self._advanced_details_frame.pack(
                fill="x", pady=(0, 10), after=self._advanced_details_button
            )
        else:
            self._advanced_details_frame.pack_forget()
        self._advanced_details_button.configure(
            text="Hide advanced identifiers ▾" if self._advanced_details_visible
            else "Show advanced identifiers ▸"
        )

    def _refresh_universal_filter_choices(self, database: SQLiteCatalog) -> None:
        game_choices = database.game_choices()
        self._universal_game_filter_ids = {
            label: identity for label, identity in game_choices
        }
        game_values = ["All games", *self._universal_game_filter_ids]
        selected_game = self._universal_game_filter.get()
        if selected_game not in game_values:
            selected_game = "All games"
        self._universal_game_picker["values"] = game_values
        self._universal_game_filter.set(selected_game)
        game_identity = self._universal_game_filter_ids.get(selected_game)
        releases = database.game_release_choices(game_identity)
        self._universal_release_filter_ids = {
            release["label"]: release["id"] for release in releases
        }
        release_values = ["All releases", *self._universal_release_filter_ids]
        selected_release = self._universal_release_filter.get()
        if selected_release not in release_values:
            selected_release = "All releases"
        self._universal_release_picker["values"] = release_values
        self._universal_release_filter.set(selected_release)

    def _universal_game_changed(self, _event: Any = None) -> None:
        self._universal_release_filter.set("All releases")
        database = self._active_sqlite_catalog()
        if database is not None:
            self._refresh_universal_filter_choices(database)
        self.run_universal_search()

    def run_universal_search(
        self, *, reset: bool = True, game_library: bool = False,
    ) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showinfo(
                "Search catalog", "Open or create a SQLite catalog before searching all records.",
                parent=self.root,
            )
            return
        if not self._universal_search_frame.winfo_ismapped():
            if not self._confirm_detail_draft():
                return
            self._show_universal_search_workspace()
        self._browsing_collections = False
        self._browsing_game_library = game_library
        if game_library:
            self.workspace_title.set("Game library")
            self._update_workspace_nav_selection("Game library")
        self._collection_search_frame.pack_forget()
        active_results = (
            self._game_library_frame if self._game_library_frame.winfo_manager()
            else self._universal_results
        )
        self._universal_search_filters_frame.pack(
            fill="x", pady=(0, 6), before=active_results,
        )
        if reset:
            self._universal_page = 0
        self._refresh_universal_filter_choices(database)
        game_identity = self._universal_game_filter_ids.get(
            self._universal_game_filter.get()
        )
        release_id = self._universal_release_filter_ids.get(
            self._universal_release_filter.get()
        )
        results = database.universal_search(
            self.universal_search_var.get(),
            result_type=self._universal_result_type.get(),
            game_identity=game_identity,
            release_id=release_id,
            limit=self._universal_page_size,
            offset=self._universal_page * self._universal_page_size,
        )
        self._universal_result_rows.clear()
        self._universal_results.delete(*self._universal_results.get_children())
        if game_library:
            library_options = {
                "game_identity": game_identity,
                "release_id": release_id,
                "documentation_filter": self._game_documentation_filter,
                "favorite_ids": self._favorite_games,
            }
            game_rows, game_total = database.game_library_page(
                self.universal_search_var.get(),
                limit=self._universal_page_size,
                offset=self._universal_page * self._universal_page_size,
                **library_options,
            )
            if self._game_library_missing_covers and self._pcsx2_cover_directory is not None:
                page_start = self._universal_page * self._universal_page_size
                page_end = page_start + self._universal_page_size
                selected_rows: list[dict[str, Any]] = []
                matching_count = 0
                batch_size = max(100, self._universal_page_size)
                for candidate_offset in range(0, game_total, batch_size):
                    candidates, _candidate_total = database.game_library_page(
                        self.universal_search_var.get(),
                        limit=batch_size,
                        offset=candidate_offset,
                        **library_options,
                    )
                    for game in candidates:
                        if find_cover(
                            self._pcsx2_cover_directory, game["title"],
                            game.get("disc_serial") or "",
                            game.get("executable_crc") or "",
                        ) is not None:
                            continue
                        if page_start <= matching_count < page_end:
                            selected_rows.append(game)
                        matching_count += 1
                game_rows, game_total = selected_rows, matching_count
            self._universal_results.pack_forget()
            self._universal_results_scrollbar.pack_forget()
            self._render_game_library_cards(game_rows)
            results["Games"] = {"items": game_rows, "total": game_total}
            self._game_library_frame.pack(
                fill="both", expand=True, before=self._universal_previous.master,
            )
        else:
            self._game_library_frame.pack_forget()
            self._universal_results.pack(
                fill="both", expand=True, before=self._universal_previous.master,
            )
            self._universal_results_scrollbar.pack(side="right", fill="y")
        counts: list[str] = []
        can_advance = False
        total_shown = 0
        for kind in ("Games", "Entities", "Textures"):
            group = results.get(kind)
            if group is None:
                continue
            rows = group["items"]
            total = group["total"]
            counts.append(f"{kind}: {total:,}")
            total_shown += len(rows)
            can_advance = can_advance or (
                self._universal_page * self._universal_page_size + len(rows) < total
            )
            for row in rows:
                iid = f"{kind}:{row['id']}"
                self._universal_result_rows[iid] = {"type": kind, "record": row}
                if kind == "Games":
                    release = " · ".join(
                        value for value in (
                            row["disc_serial"], row["region"],
                            f"Rev {row['revision']}" if row["revision"] else "",
                        ) if value
                    )
                    details = (
                        f"{row['texture_count']:,} textures"
                        + (f" · CRC {row['executable_crc']}" if row["executable_crc"] else "")
                    )
                    game_name = row["title"]
                elif kind == "Entities":
                    game_name = "; ".join(dict.fromkeys(
                        game["title"] for game in row["games"]
                    )) or "Unassigned game"
                    release = "; ".join(dict.fromkeys(
                        " · ".join(value for value in (
                            game["disc_serial"], game["region"],
                            f"Rev {game['revision']}" if game["revision"] else "",
                        ) if value)
                        for game in row["games"]
                    ))
                    details = (
                        f"{row['entity_type']} · {row['texture_count']:,} linked textures"
                        + (f" · {row['description']}" if row["description"] else "")
                    )
                else:
                    game_name = row["game"]
                    release = " · ".join(value for value in (
                        row["game_serial"], row["region"],
                        f"Rev {row['revision']}" if row["revision"] else "",
                    ) if value)
                    associations = database.texture_entities(row["id"])
                    roles = ", ".join(dict.fromkeys(
                        f"{item['role']}"
                        + (f" ({item['usage_context']})" if item["usage_context"] else "")
                        for item in associations
                    ))
                    details = row["file_name"] + (f" · {roles}" if roles else "")
                result_label = (
                    _texture_display_title(row)
                    if kind == "Textures" else row["name"] if kind == "Entities"
                    else row["title"]
                )
                self._universal_results.insert(
                    "", "end", iid=iid,
                    values=(kind[:-1] if kind.endswith("s") else kind, result_label,
                            game_name, release, details),
                )
        self._universal_browse_title.set(
            "Game library" if game_library else
            f"Search results · {self.universal_search_var.get().strip() or 'all catalog records'}"
        )
        range_start = self._universal_page * self._universal_page_size + 1 if total_shown else 0
        range_end = self._universal_page * self._universal_page_size + total_shown
        self._universal_page_status.set(
            f"{' · '.join(counts)} · Showing {range_start}–{range_end} in each category"
            if counts else "No matching records."
        )
        self.status.set(
            ("Game library" if game_library else "Catalog search")
            + (f" · {' · '.join(counts)}" if counts else " · No matches")
        )
        self._universal_previous.configure(
            state="normal" if self._universal_page else "disabled"
        )
        self._universal_next.configure(state="normal" if can_advance else "disabled")

    def _render_game_library_cards(self, games: list[dict[str, Any]]) -> None:
        self._game_library_rows = games
        self._game_library_filtered_rows = games
        self._game_library_page_rows = games
        for child in self._game_library_cards.winfo_children():
            child.destroy()
        self._cover_thumbnail_generation += 1
        generation = self._cover_thumbnail_generation
        self._cover_card_images.clear()
        self._cover_card_labels.clear()
        self._cover_thumbnail_pending.clear()
        width = max(1, self._game_library_canvas.winfo_width())
        card_width = max(180, self._cover_size + 62)
        columns = max(1, min(6, width // card_width))
        database = self._active_sqlite_catalog()
        if database is not None and any(
            "documented_count" not in game for game in games
        ):
            counts: dict[str, Any] = {}
            game_ids = [str(game["id"]) for game in games]
            for start in range(0, len(game_ids), 500):
                batch = game_ids[start:start + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = database.connection.execute(
                    f"""SELECT t.game_id,
                           COUNT(*) AS known_texture_count,
                           SUM(CASE WHEN catalog_file_available(t.local_path)
                                    THEN 1 ELSE 0 END) AS local_texture_count,
                               SUM(CASE WHEN (TRIM(t.description)!=''
                                         AND COALESCE(json_extract(
                                             t.metadata_json,'$.description_origin'),'')
                                             !='folder_filename_suggestion')
                                     OR COALESCE(json_extract(t.metadata_json,'$.display_name'),'')!=''
                                         OR json_array_length(t.tags_json)>0
                                     OR EXISTS(SELECT 1 FROM texture_categories tc
                                               WHERE tc.texture_id=t.id)
                                     OR EXISTS(SELECT 1 FROM texture_entity_associations a
                                               WHERE a.texture_id=t.id)
                                        THEN 1 ELSE 0 END) AS documented_count
                        FROM textures t WHERE t.game_id IN ({placeholders})
                        GROUP BY t.game_id""",
                    batch,
                ).fetchall()
                counts.update({row["game_id"]: row for row in rows})
            for game in games:
                aggregate = counts.get(game["id"])
                game["documented_count"] = (
                    aggregate["documented_count"] if aggregate else 0
                )
                game["local_texture_count"] = (
                    aggregate["local_texture_count"] if aggregate else 0
                )
        visible_ids = {str(game["id"]) for game in games}
        for game_id in tuple(self._cover_card_signatures):
            if game_id not in visible_ids:
                self._cover_card_signatures.pop(game_id, None)
        if self._game_library_table_mode:
            self._game_library_canvas.pack_forget()
            self._game_library_scrollbar.pack_forget()
            self._game_library_table.pack(fill="both", expand=True)
            self._game_library_table.delete(*self._game_library_table.get_children())
            for game in games:
                self._game_library_table.insert(
                    "", "end", iid=str(game["id"]),
                    values=(
                        game["title"], game.get("disc_serial") or "",
                        game.get("region") or "", f"{game['texture_count']:,}",
                        f"{game.get('documented_count', 0):,}",
                    ),
                )
            return
        self._game_library_table.pack_forget()
        self._game_library_scrollbar.pack(side="right", fill="y")
        self._game_library_canvas.pack(side="left", fill="both", expand=True)
        if not games:
            ttk.Label(
                self._game_library_cards, text="No games match these filters.",
                style="Hint.TLabel", padding=24,
            ).grid(row=0, column=0, sticky="w")
            return
        for index, game in enumerate(games):
            card = ttk.Frame(self._game_library_cards, style="Card.TFrame", padding=10)
            card.grid(
                row=index // columns, column=index % columns,
                sticky="nsew", padx=6, pady=6,
            )
            card.configure(width=card_width, height=self._cover_size + 142)
            card.grid_propagate(False)
            art = ttk.Label(
                card, text=COVER_PLACEHOLDER_TEXT,
                width=max(18, self._cover_size // 7),
                anchor="center", justify="center", style="CardHint.TLabel",
            )
            art.pack(anchor="center", pady=(0, 6))
            self._cover_card_labels[str(game["id"])] = art
            title_label = ttk.Label(
                card, text=game["title"], font=("TkDefaultFont", 11, "bold"),
                wraplength=card_width - 20, justify="left",
                style="Card.TLabel",
            )
            title_label.pack(anchor="w", fill="x", pady=(0, 3))
            release = " · ".join(value for value in (
                game.get("disc_serial") or "", game.get("region") or "",
                f"Rev {game['revision']}" if game.get("revision") else "",
            ) if value)
            release_label = ttk.Label(
                card, text=release or "Release details unavailable",
                style="CardHint.TLabel", wraplength=card_width - 20,
            )
            release_label.pack(anchor="w", fill="x")
            documented = int(game.get("documented_count", 0) or 0)
            known = int(game["texture_count"] or 0)
            coverage_percent = 100 * documented // known if known else 0
            details_label = ttk.Label(
                card,
                text=f"Documented {documented:,} / {known:,} · {game.get('local_texture_count', 0):,} local",
                font=("TkDefaultFont", 9), style="CardHint.TLabel",
            )
            details_label.pack(anchor="w", pady=(4, 1))
            coverage = ttk.Progressbar(
                card, mode="determinate", maximum=100, value=coverage_percent,
            )
            coverage.pack(fill="x", pady=(0, 2))
            self._attach_tooltip(
                coverage,
                f"{documented:,} of {known:,} known textures have documentation "
                f"({coverage_percent}%). This is catalog coverage, not total game coverage.",
            )
            ttk.Button(
                card,
                text="★" if str(game["id"]) in self._favorite_games else "☆",
                width=3,
                command=lambda release_id=str(game["id"]): self._toggle_game_favorite(
                    release_id
                ),
            ).place(relx=1.0, x=-4, y=2, anchor="ne")
            for widget in (card, art, title_label, release_label, details_label, coverage):
                widget.bind(
                    "<Double-1>",
                    lambda _event, release_id=str(game["id"]): self.open_game_overview(
                        release_id
                    ),
                )
            actions = ttk.Frame(card, style="Card.TFrame")
            actions.pack(anchor="w", fill="x", side="bottom")
            ttk.Button(
                actions, text="Open game",
                command=lambda release_id=game["id"]: self.open_game_overview(
                    release_id
                ),
            ).pack(side="right")
            self._queue_game_cover_preview(game, generation)
        for column in range(columns):
            self._game_library_cards.columnconfigure(column, weight=1)
        self._schedule_game_library_artwork_refresh()

    def _ensure_game_cover_workers(self) -> None:
        if self._cover_thumbnail_workers or self._cover_thumbnail_stop.is_set():
            return
        stop = self._cover_thumbnail_stop
        requests = self._cover_thumbnail_requests
        results = self._cover_thumbnail_results

        def worker() -> None:
            while not stop.is_set():
                try:
                    task = requests.get(timeout=0.2)
                except queue.Empty:
                    continue
                if task is None:
                    requests.task_done()
                    break
                generation, game_id, title, serial, crc, cover_dir, size = task
                try:
                    cover = find_cover(cover_dir, title, serial, crc)
                    png_data = None
                    signature: tuple[Any, ...] | None = None
                    if cover is not None:
                        stat = cover.stat()
                        signature = (str(cover), stat.st_mtime_ns, stat.st_size, size)
                        if stat.st_size <= MAX_COVER_BYTES:
                            with Image.open(cover) as source:
                                if source.width * source.height <= 4_000_000:
                                    source.thumbnail((size, int(size * 1.45)))
                                    thumbnail = source.convert("RGB")
                                    output = io.BytesIO()
                                    thumbnail.save(output, format="PNG")
                                    thumbnail.close()
                                    png_data = output.getvalue()
                    result = (
                        generation, game_id, signature, png_data,
                        str(cover) if cover else None,
                    )
                except (OSError, ValueError, Image.DecompressionBombError):
                    result = (generation, game_id, None, None, None)
                try:
                    results.put_nowait(result)
                except queue.Full:
                    pass
                finally:
                    requests.task_done()

        self._cover_thumbnail_workers = [
            threading.Thread(
                target=worker, name=f"game-cover-thumbnail-{index}", daemon=True,
            )
            for index in range(2)
        ]
        for thread in self._cover_thumbnail_workers:
            thread.start()

    def _queue_game_cover_preview(self, game: dict[str, Any], generation: int) -> None:
        if self._pcsx2_cover_directory is None:
            return
        game_id = str(game["id"])
        if game_id in self._cover_thumbnail_pending:
            return
        previous = self._cover_card_signatures.get(game_id)
        if previous:
            cache_key = tuple(previous[:4])
            cached = self._cover_thumbnail_cache.get(cache_key)
            if cached is not None:
                try:
                    stat = Path(previous[0]).stat()
                    if (stat.st_mtime_ns, stat.st_size) == previous[1:3]:
                        image = tk.PhotoImage(data=base64.b64encode(cached))
                        label = self._cover_card_labels.get(game_id)
                        if label is not None and label.winfo_exists():
                            label.configure(image=image, text="")
                            self._cover_card_images[game_id] = image
                        return
                except OSError:
                    pass
        self._ensure_game_cover_workers()
        self._cover_thumbnail_pending.add(game_id)
        task = (
            generation, game_id, str(game["title"]),
            str(game.get("disc_serial") or ""),
            str(game.get("executable_crc") or ""),
            str(self._pcsx2_cover_directory), self._cover_size,
        )
        try:
            self._cover_thumbnail_requests.put_nowait(task)
        except queue.Full:
            self._cover_thumbnail_pending.discard(game_id)
        if not self._cover_poll_scheduled:
            self._cover_poll_scheduled = True
            _schedule_owned_callback(self.root, 100, self._poll_game_cover_results)

    def _poll_game_cover_results(self) -> None:
        self._cover_poll_scheduled = False
        while True:
            try:
                generation, game_id, signature, data, cover_path = (
                    self._cover_thumbnail_results.get_nowait()
                )
            except queue.Empty:
                break
            if generation != self._cover_thumbnail_generation:
                continue
            self._cover_thumbnail_pending.discard(game_id)
            self._cover_card_signatures[game_id] = (
                (*signature, cover_path) if signature else None
            )
            if signature and data:
                cache_key = tuple(signature)
                self._cover_thumbnail_cache[cache_key] = data
                self._cover_thumbnail_cache.move_to_end(cache_key)
                while len(self._cover_thumbnail_cache) > 48:
                    self._cover_thumbnail_cache.popitem(last=False)
            label = self._cover_card_labels.get(game_id)
            if label is None or not label.winfo_exists():
                continue
            if data:
                image = tk.PhotoImage(data=base64.b64encode(data))
                label.configure(image=image, text="")
                self._cover_card_images[game_id] = image
            else:
                label.configure(image="", text=COVER_PLACEHOLDER_TEXT)
                self._cover_card_images.pop(game_id, None)
        if self._browsing_game_library or self._cover_thumbnail_pending:
            self._cover_poll_scheduled = True
            _schedule_owned_callback(self.root, 200, self._poll_game_cover_results)

    def _schedule_game_library_artwork_refresh(self) -> None:
        if (
            self._browsing_game_library
            or self._game_overview_frame.winfo_ismapped()
        ):
            previous = getattr(self, "_game_library_cover_refresh_after", None)
            if previous is not None:
                try:
                    self.root.after_cancel(previous)
                except tk.TclError:
                    pass
            self._game_library_cover_refresh_after = _schedule_owned_callback(
                self.root, 2500, self._check_external_game_covers,
            )

    def _check_external_game_covers(self) -> None:
        self._game_library_cover_refresh_after = None
        in_library = self._browsing_game_library
        in_game_overview = self._game_overview_frame.winfo_ismapped()
        if not in_library and not in_game_overview:
            return
        changed = False
        directory = self._pcsx2_cover_directory
        directory_signature = None
        if directory is not None:
            try:
                stat = directory.stat()
                directory_signature = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                pass
        if directory_signature != getattr(self, "_game_library_dir_signature", None):
            changed = True
            self._game_library_dir_signature = directory_signature
        for signature in tuple(self._cover_card_signatures.values()):
            if not signature:
                continue
            try:
                stat = Path(signature[0]).stat()
                if (stat.st_mtime_ns, stat.st_size) != signature[1:3]:
                    changed = True
                    break
            except OSError:
                changed = True
                break
        if changed:
            self._cover_card_signatures.clear()
            if in_library:
                self._render_game_library_cards(self._game_library_rows)
            elif self._game_overview_release_id:
                self.open_game_overview(
                    self._game_overview_release_id, _record_navigation=False,
                )
        else:
            self._schedule_game_library_artwork_refresh()

    def _refresh_game_library_artwork(self) -> None:
        if not self._browsing_game_library:
            return
        self._game_library_dir_signature = None
        self._cover_card_signatures.clear()
        self._render_game_library_cards(self._game_library_rows)

    def _change_game_cover_size(self, _event: Any = None) -> None:
        try:
            selected = int(self._game_cover_size_var.get())
        except (TypeError, ValueError):
            return
        if selected not in (112, 144, 180, 216):
            return
        self._cover_size = selected
        self._save_workspace_preferences()
        self._render_game_library_cards(self._game_library_rows)

    def _toggle_game_library_table(self) -> None:
        self._game_library_table_mode = not self._game_library_table_mode
        self._update_game_library_action_labels()
        self._save_workspace_preferences()
        self._render_game_library_cards(self._game_library_rows)

    def _resize_game_library_action_labels(self, event: Any) -> None:
        compact = event.width < 820
        if compact == self._game_library_action_labels_compact:
            return
        self._game_library_action_labels_compact = compact
        self._update_game_library_action_labels()

    def _update_game_library_action_labels(self) -> None:
        compact = bool(self._game_library_action_labels_compact)
        self._game_library_table_toggle.configure(
            text=(
                ("Gallery" if self._game_library_table_mode else "Table")
                if compact else
                ("Gallery view" if self._game_library_table_mode else "Table view")
            ),
        )
        self._game_library_cover_folder_button.configure(
            text="Folder…" if compact else "Cover folder…",
        )
        self._game_library_refresh_covers_button.configure(
            text="Refresh" if compact else "Refresh covers",
        )
        self._download_missing_game_covers_button.configure(
            text="Missing…" if compact else "Download missing covers…",
        )
        self._download_selected_game_covers_button.configure(
            text="Selected…" if compact else "Download selected covers…",
        )

    def _toggle_game_library_missing_covers(self) -> None:
        self._game_library_missing_covers = self._game_library_missing_var.get()
        self._save_workspace_preferences()
        self.run_universal_search(reset=True, game_library=True)

    def _change_game_documentation_filter(self, _event: Any = None) -> None:
        selected = self._game_documentation_var.get()
        if selected not in {
            "All games", "Needs documentation", "No documentation",
            "Fully documented",
        }:
            return
        self._game_documentation_filter = selected
        self._save_workspace_preferences()
        self.run_universal_search(reset=True, game_library=True)

    def _open_selected_game_library_row(self) -> None:
        selected = self._game_library_table.selection()
        if selected:
            self.open_game_overview(selected[0])

    def _sort_game_library_table(self, column: str) -> None:
        previous = getattr(self, "_game_library_table_sort_column", "")
        descending = (
            not getattr(self, "_game_library_table_sort_descending", False)
            if previous == column else False
        )
        self._game_library_table_sort_column = column
        self._game_library_table_sort_descending = descending
        rows = [
            (self._game_library_table.set(iid, column), iid)
            for iid in self._game_library_table.get_children("")
        ]
        if column in {"textures", "documented"}:
            rows.sort(
                key=lambda item: int(item[0].replace(",", "") or "0"),
                reverse=descending,
            )
        else:
            rows.sort(
                key=lambda item: (item[0].casefold(), item[0]),
                reverse=descending,
            )
        for index, (_value, iid) in enumerate(rows):
            self._game_library_table.move(iid, "", index)

    def _toggle_game_favorite(self, release_id: str) -> None:
        if release_id in self._favorite_games:
            self._favorite_games.remove(release_id)
        else:
            self._favorite_games.add(release_id)
        self._save_workspace_preferences()
        if self._browsing_game_library:
            self.run_universal_search(reset=False, game_library=True)

    def _configure_pcsx2_covers(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("PCSX2 cover artwork directory")
        dialog.transient(self.root)
        dialog.grab_set()
        body = ttk.Frame(dialog, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text="Choose a detected PCSX2 configuration or select its covers folder. "
                 "Artwork stays in that folder and is never copied into the catalog.",
            wraplength=560,
        ).pack(anchor="w", pady=(0, 10))
        installations = self._pcsx2_installations
        installation_names = [
            f"{item.name} — {item.covers_directory}" for item in installations
        ]
        selected_installation = tk.StringVar()
        picker = ttk.Combobox(
            body, textvariable=selected_installation,
            values=installation_names, state="readonly", width=75,
        )
        picker.pack(fill="x", pady=(0, 8))
        directory = tk.StringVar(
            value=str(self._pcsx2_cover_directory or ""),
        )
        ttk.Label(body, text="Active cover directory").pack(anchor="w")
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(2, 8))
        ttk.Entry(row, textvariable=directory).pack(side="left", fill="x", expand=True)

        def browse() -> None:
            selected = filedialog.askdirectory(
                parent=dialog, title="Select PCSX2 covers folder",
                initialdir=directory.get() or str(Path.home()),
                mustexist=False,
            )
            if selected:
                directory.set(selected)
                selected_installation.set("")

        ttk.Button(row, text="Browse…", command=browse).pack(side="left", padx=(6, 0))

        def select_detected(_event: Any = None) -> None:
            chosen = selected_installation.get()
            for installation in installations:
                if chosen.startswith(installation.name + " —"):
                    directory.set(str(installation.covers_directory))
                    break

        picker.bind("<<ComboboxSelected>>", select_detected)
        if installations:
            for option in installation_names:
                if str(self._pcsx2_cover_directory or "") in option:
                    selected_installation.set(option)
                    break
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(6, 0))

        def refresh_detected() -> None:
            self._pcsx2_installations = discover_installations()
            messagebox.showinfo(
                "PCSX2 configurations",
                f"Detected {len(self._pcsx2_installations)} configuration(s). "
                "Reopen this dialog to review them.",
                parent=dialog,
            )

        ttk.Button(buttons, text="Re-detect", command=refresh_detected).pack(side="left")

        def save() -> None:
            chosen = directory.get().strip()
            if not chosen:
                messagebox.showerror(
                    "Choose a directory", "Select a PCSX2 cover directory first.",
                    parent=dialog,
                )
                return
            self._pcsx2_cover_directory = Path(chosen).expanduser()
            self._game_library_dir_signature = None
            self._save_workspace_preferences()
            dialog.destroy()
            if self._browsing_game_library:
                self._refresh_game_library_artwork()

        ttk.Button(buttons, text="Save", command=save).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(
            side="right", padx=(0, 6),
        )

    def _download_selected_game_cover(self) -> None:
        if not self._game_overview_release_id:
            return
        database = self._active_sqlite_catalog()
        if database is None:
            return
        game = database.connection.execute(
            """SELECT id,title,disc_serial,executable_crc,region,revision
               FROM games WHERE id=?""",
            (self._game_overview_release_id,),
        ).fetchone()
        if game is not None:
            self._start_cover_downloads([dict(game)])

    def _assign_selected_game_cover(self) -> None:
        release_id = self._game_overview_release_id
        if not release_id:
            return
        database = self._active_sqlite_catalog()
        if database is None:
            return
        game = database.connection.execute(
            """SELECT id,title,disc_serial,executable_crc,region,revision
               FROM games WHERE id=?""",
            (release_id,),
        ).fetchone()
        if game is None:
            return
        if not str(game["disc_serial"] or "").strip():
            messagebox.showerror(
                "Cannot assign cover",
                "This release has no valid disc serial for PCSX2 cover matching.",
                parent=self.root,
            )
            return
        if self._pcsx2_cover_directory is None:
            if messagebox.askyesno(
                "Choose PCSX2 cover folder",
                "No PCSX2 cover folder is configured. Choose one now?",
                parent=self.root,
            ):
                self._configure_pcsx2_covers()
            return
        source = filedialog.askopenfilename(
            parent=self.root,
            title=f"Choose cover artwork for {game['title']}",
            filetypes=(
                ("Supported cover images", "*.jpg *.jpeg *.png *.webp"),
                ("JPEG images", "*.jpg *.jpeg"),
                ("PNG images", "*.png"),
                ("WebP images", "*.webp"),
            ),
        )
        if not source:
            return
        try:
            destination = assign_cover(
                self._pcsx2_cover_directory, game["disc_serial"], source,
                crc=game["executable_crc"] or "",
            )
        except FileExistsError:
            messagebox.showerror(
                "Cover already exists",
                "A cover with this release serial and CRC already exists. "
                "The existing PCSX2 artwork was not replaced.",
                parent=self.root,
            )
            return
        except (OSError, ValueError) as error:
            messagebox.showerror(
                "Could not assign cover", str(error), parent=self.root,
            )
            return

        self._game_library_dir_signature = None
        self._cover_thumbnail_generation += 1
        self._cover_card_labels = {release_id: self._game_overview_cover}
        self._cover_card_images.clear()
        self._cover_card_signatures.clear()
        self._cover_thumbnail_pending.discard(release_id)
        self._queue_game_cover_preview(
            dict(game), self._cover_thumbnail_generation,
        )
        self._refresh_game_library_artwork()
        messagebox.showinfo(
            "Cover assigned",
            f"Validated cover artwork was copied to:\n{destination}",
            parent=self.root,
        )

    def _download_missing_game_covers(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        cursor = database.connection.execute(
            """SELECT id,title,disc_serial,executable_crc,region,revision
               FROM games ORDER BY title COLLATE NOCASE,id"""
        )
        games: list[dict[str, Any]] = []
        while True:
            batch = cursor.fetchmany(128)
            if not batch:
                break
            games.extend(dict(row) for row in batch)
        if not games:
            messagebox.showinfo("Download covers", "There are no games in this catalog.")
            return
        self._start_cover_downloads(games)

    def _download_selected_library_covers(self) -> None:
        selected_ids = set(self._game_library_table.selection())
        games = [dict(game) for game in self._game_library_rows
                 if str(game["id"]) in selected_ids]
        if games:
            self._start_cover_downloads(games)

    def _start_cover_downloads(self, games: list[dict[str, Any]]) -> None:
        if self._cover_download_thread and self._cover_download_thread.is_alive():
            messagebox.showinfo(
                "Cover downloads", "A cover download operation is already running.",
                parent=self.root,
            )
            return
        if not games:
            return
        cover_dir = self._pcsx2_cover_directory
        if cover_dir is None:
            if not messagebox.askyesno(
                "Choose PCSX2 cover directory",
                "No PCSX2 cover directory is configured. Choose one now?",
                parent=self.root,
            ):
                return
            self._configure_pcsx2_covers()
            return
        use_3d = messagebox.askyesno(
            "Cover source",
            "Use the xlenore 3D cover collection (PNG)? Choose No for the default "
            "2D cover collection (JPEG).",
            parent=self.root,
        )
        source = DEFAULT_3D_SOURCE if use_3d else DEFAULT_2D_SOURCE
        extension = ".png" if use_3d else ".jpg"
        if messagebox.askyesno(
            "Custom cover source",
            "Use a custom compatible HTTPS source instead?",
            parent=self.root,
        ):
            custom = simpledialog.askstring(
                "Custom cover source",
                "Enter a direct image URL template containing ${serial}.",
                initialvalue=source, parent=self.root,
            )
            if not custom:
                return
            source = custom.strip()
            extension = Path(urllib.parse.urlsplit(source).path).suffix.lower()
            if extension not in (".jpg", ".jpeg", ".png", ".webp"):
                messagebox.showerror(
                    "Unsupported cover format",
                    "The source URL must end in .jpg, .jpeg, .png, or .webp.",
                    parent=self.root,
                )
                return
        if not messagebox.askyesno(
            "Confirm cover downloads",
            f"Download artwork for up to {len(games):,} game(s) into:\n{cover_dir}\n\n"
            "Existing artwork will be preserved and never overwritten.",
            parent=self.root,
        ):
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Downloading game covers")
        dialog.transient(self.root)
        body = ttk.Frame(dialog, padding=14)
        body.pack(fill="both", expand=True)
        status = tk.StringVar(value=f"Starting 0 of {len(games):,}")
        ttk.Label(body, textvariable=status).pack(anchor="w")
        progress = ttk.Progressbar(body, maximum=max(1, len(games)))
        progress.pack(fill="x", pady=8)
        summary = tk.StringVar(value="Downloads are opt-in and run in the background.")
        ttk.Label(body, textvariable=summary, wraplength=480).pack(anchor="w")
        cancel = ttk.Button(
            body, text="Cancel", command=self._cover_download_cancel.set,
        )
        cancel.pack(anchor="e", pady=(10, 0))
        self._cover_download_cancel.clear()
        self._cover_failed_games = []
        self._cover_download_results = queue.Queue()
        self._cover_download_dialog = dialog
        self._cover_download_widgets = (status, progress, summary, cancel)
        dialog.protocol("WM_DELETE_WINDOW", self._cover_download_cancel.set)

        def work() -> None:
            downloaded = skipped = failed = completed = 0
            failed_games: list[dict[str, Any]] = []
            for game in games:
                if self._cover_download_cancel.is_set():
                    break
                title = str(game["title"])
                serial = str(game.get("disc_serial") or "")
                try:
                    if find_cover(
                        cover_dir, title, serial, str(game.get("executable_crc") or ""),
                    ) is not None:
                        skipped += 1
                    else:
                        download_cover(
                            cover_dir, serial, source_template=source,
                            extension=extension, cancel_event=self._cover_download_cancel,
                        )
                        downloaded += 1
                except FileExistsError:
                    skipped += 1
                except InterruptedError:
                    break
                except Exception as error:
                    if self._cover_download_cancel.is_set():
                        break
                    failed += 1
                    failed_games.append(game)
                    self._cover_download_results.put(
                        ("failure", title, str(error)[:220])
                    )
                completed += 1
                self._cover_download_results.put(
                    ("progress", f"{completed}|{title}", None)
                )
            self._cover_failed_games = failed_games
            self._cover_download_last_config = (source, extension)
            self._cover_download_results.put((
                "done", f"{downloaded},{skipped},{failed},{completed}",
                "cancelled" if self._cover_download_cancel.is_set() else "",
            ))

        self._cover_download_thread = threading.Thread(
            target=work, name="optional-game-cover-downloads", daemon=True,
        )
        self._cover_download_thread.start()
        self._poll_cover_download_results()

    def _poll_cover_download_results(self) -> None:
        dialog = getattr(self, "_cover_download_dialog", None)
        try:
            if dialog is None or not dialog.winfo_exists():
                return
        except tk.TclError:
            return
        status, progress, summary, cancel = self._cover_download_widgets
        done = False
        while True:
            try:
                kind, title, detail = self._cover_download_results.get_nowait()
            except queue.Empty:
                break
            if kind == "progress":
                completed_text, game_title = title.split("|", 1)
                progress.configure(value=int(completed_text))
                status.set(f"Processed {completed_text} · {game_title}")
            elif kind == "failure":
                summary.set(f"Failed: {title} · {detail}")
            elif kind == "done":
                downloaded, skipped, failed, completed = map(int, title.split(","))
                progress.configure(value=completed)
                status.set("Cancelled" if detail == "cancelled" else "Finished")
                summary.set(
                    f"Downloaded {downloaded} · already present {skipped} · "
                    f"failed {failed} · processed {completed}"
                )
                cancel.configure(state="disabled")
                if failed:
                    ttk.Button(
                        dialog.winfo_children()[0], text="Retry failed",
                        command=self._retry_failed_cover_downloads,
                    ).pack(anchor="e", pady=(8, 0))
                done = True
        if not done:
            _schedule_owned_callback(
                self.root, 100, self._poll_cover_download_results,
            )
        elif self._browsing_game_library:
            self._refresh_game_library_artwork()
        elif self._game_overview_frame.winfo_ismapped():
            self._queue_game_cover_preview(
                self._active_sqlite_catalog().connection.execute(
                    """SELECT id,title,disc_serial,executable_crc FROM games WHERE id=?""",
                    (self._game_overview_release_id,),
                ).fetchone(),
                self._cover_thumbnail_generation,
            )

    def _retry_failed_cover_downloads(self) -> None:
        failed = getattr(self, "_cover_failed_games", [])
        if failed:
            self._start_cover_downloads(failed)

    def _overview_open_collections(self) -> None:
        self.open_collections(game_id=self._game_overview_release_id)

    def _overview_open_review_queue(self) -> None:
        self.open_unclassified(game_id=self._game_overview_release_id)

    def _export_game_metadata(self) -> None:
        release_id = self._game_overview_release_id
        database = self._active_sqlite_catalog()
        if not release_id or database is None:
            return
        destination = filedialog.asksaveasfilename(
            parent=self.root, title="Export game-specific metadata",
            defaultextension=".ps2tdb",
            filetypes=(("Portable SQLite catalog", "*.ps2tdb"), ("SQLite database", "*.sqlite")),
        )
        if not destination:
            return
        try:
            database.export_subset(
                destination, game_ids=(release_id,), include_nested_entities=True,
                include_related_entities=True,
            )
        except (OSError, sqlite3.Error, ValueError) as error:
            messagebox.showerror("Export game metadata", str(error), parent=self.root)
            return
        messagebox.showinfo(
            "Export game metadata", "The selected game's metadata was exported.",
            parent=self.root,
        )

    def _game_library_resized(self, event: Any) -> None:
        self._game_library_canvas.itemconfigure(
            self._game_library_window, width=event.width,
        )
        if getattr(self, "_browsing_game_library", False):
            self._render_game_library_cards(
                getattr(self, "_game_library_rows", [])
            )

    def _page_universal_search(self, delta: int) -> None:
        self._universal_page = max(0, self._universal_page + delta)
        if self._browsing_collections:
            self._search_collections(reset=False)
        else:
            self.run_universal_search(
                reset=False, game_library=self._browsing_game_library,
            )

    def clear_universal_search(self) -> None:
        self.universal_search_var.set("")
        self._universal_result_type.set("All results")
        self._universal_game_filter.set("All games")
        self._universal_release_filter.set("All releases")
        self._universal_page = 0
        self.run_universal_search()

    def _selected_universal_result(self) -> dict[str, Any] | None:
        selected = self._universal_results.selection()
        return self._universal_result_rows.get(selected[0]) if selected else None

    def open_universal_result(self) -> None:
        selected = self._selected_universal_result()
        if selected is None:
            return
        kind, record = selected["type"], selected["record"]
        if kind == "Games":
            self.open_game_encyclopedia(record["id"])
        elif kind == "Entities":
            self.open_encyclopedia()
            self._game_browse_header.pack_forget()
            self._game_browse_release_id = None
            self._encyclopedia_open_entity(record["id"])
        elif kind == "Textures":
            self.open_texture_by_id(record["id"])
        elif kind == "Collections":
            collection = record.get("collection", record)
            if collection.get("kind") == "folder":
                self.open_collection(collection.get("folder", ""), collection["label"])
            else:
                self.open_virtual_collection(
                    collection["kind"], collection["value"], collection["label"]
                )
        else:
            self.open_collection(record["folder"], record["label"])

    def open_game_library(self) -> None:
        self._collection_game_id = None
        self.universal_search_var.set("")
        self._universal_result_type.set("Games")
        self._universal_game_filter.set("All games")
        self._universal_release_filter.set("All releases")
        self.run_universal_search(game_library=True)

    def open_game_overview(
        self, release_id: str, *, _record_navigation: bool = True,
    ) -> None:
        if _record_navigation:
            self._workspace_navigate(
                lambda: self.open_game_overview(
                    release_id, _record_navigation=False,
                ),
                "Game overview",
            )
            return
        database = self._active_sqlite_catalog()
        if database is None:
            return
        release = database.connection.execute(
            """SELECT id,title,disc_serial,executable_crc,region,revision
               FROM games WHERE id=?""",
            (release_id,),
        ).fetchone()
        if release is None:
            return
        self._game_overview_release_id = release_id
        self._game_overview_title.set(release["title"])
        self._game_overview_release.set(" · ".join(
            value for value in (
                release["disc_serial"], release["region"],
                f"Revision {release['revision']}" if release["revision"] else "",
                f"CRC {release['executable_crc']}" if release["executable_crc"] else "",
            ) if value
        ) or "Release details unavailable")
        counts = database.connection.execute(
            """SELECT COUNT(*) AS known,
                      SUM(CASE WHEN (TRIM(description)!=''
                                 AND COALESCE(json_extract(
                                     metadata_json,'$.description_origin'),'')
                                     !='folder_filename_suggestion')
                                 OR COALESCE(json_extract(metadata_json,'$.display_name'),'')!=''
                                 OR json_array_length(tags_json)>0
                                 OR EXISTS(SELECT 1 FROM texture_categories tc
                                           WHERE tc.texture_id=textures.id)
                                 OR EXISTS(SELECT 1 FROM texture_entity_associations a
                                           WHERE a.texture_id=textures.id)
                               THEN 1 ELSE 0 END) AS documented,
                      SUM(CASE WHEN source_kind='dump'
                                AND catalog_file_available(local_path) THEN 1 ELSE 0 END)
                          AS local_originals,
                      SUM(CASE WHEN source_kind='replacement'
                                AND catalog_file_available(local_path) THEN 1 ELSE 0 END)
                          AS local_replacements,
                      SUM(CASE WHEN source_kind='replacement' THEN 1 ELSE 0 END)
                          AS known_replacements
               FROM textures WHERE game_id=?""",
            (release_id,),
        ).fetchone()
        known = counts["known"] or 0
        documented = counts["documented"] or 0
        self._game_overview_summary.set(
            f"{known:,} known catalog textures · {documented:,} documented · "
            f"{known - documented:,} undocumented\n"
            f"Local originals: {counts['local_originals'] or 0:,} · "
            f"Local replacements: {counts['local_replacements'] or 0:,} · "
            f"Known replacement records: {counts['known_replacements'] or 0:,}"
        )
        self._recent_games = [
            item for item in self._recent_games if item.get("id") != release_id
        ]
        self._recent_games.insert(0, {
            "id": release["id"], "title": release["title"],
            "serial": release["disc_serial"],
        })
        self._recent_games = self._recent_games[:5]
        self._save_workspace_preferences()
        self._show_game_overview_workspace()
        self.status.set(
            f"{release['title']} · known catalog records only"
        )
        self._cover_thumbnail_generation += 1
        self._cover_card_labels = {release_id: self._game_overview_cover}
        self._cover_card_images.clear()
        self._cover_card_signatures.clear()
        self._game_overview_cover.configure(
            image="", text=COVER_PLACEHOLDER_TEXT,
        )
        self._queue_game_cover_preview(dict(release), self._cover_thumbnail_generation)
        self._schedule_game_library_artwork_refresh()

    def _show_game_overview_workspace(self) -> None:
        self._workspace_overview.pack_forget()
        self._review_center_frame.pack_forget()
        self._universal_search_frame.pack_forget()
        self._texture_actions_frame.pack_forget()
        for widget in self._texture_workspace_widgets:
            widget.pack_forget()
        self._texture_filters_frame.pack_forget()
        encyclopedia = getattr(self, "_encyclopedia_window", None)
        if encyclopedia is not None:
            encyclopedia.pack_forget()
        self._encyclopedia_inspector_active = False
        if self._workspace_pane.winfo_manager():
            self._workspace_pane.pack_forget()
        self._game_overview_frame.pack(
            fill="both", expand=True, before=self.status_label,
        )
        self.workspace_title.set("Game overview")
        self._update_workspace_nav_selection("Game overview")

    def _overview_open_textures(self) -> None:
        if self._game_overview_release_id:
            self.open_game_texture_collection(self._game_overview_release_id)

    def _overview_open_encyclopedia(self) -> None:
        if self._game_overview_release_id:
            self.open_game_encyclopedia(self._game_overview_release_id)

    def _overview_scan_game(self) -> None:
        if self._game_overview_release_id:
            self.open_game_texture_collection(self._game_overview_release_id)
        self.scan_folder()

    def open_game_encyclopedia(
        self, release_id: str, *, _record_navigation: bool = True,
    ) -> None:
        if _record_navigation:
            self._workspace_navigate(
                lambda: self.open_game_encyclopedia(
                    release_id, _record_navigation=False,
                ),
                "Games",
            )
            return
        database = self._active_sqlite_catalog()
        if database is None:
            return
        release = database.connection.execute(
            "SELECT id,title,disc_serial,region,revision FROM games WHERE id=?", (release_id,)
        ).fetchone()
        if release is None:
            return
        recent = {
            "id": release["id"], "title": release["title"],
            "serial": release["disc_serial"],
        }
        self._recent_games = [
            item for item in self._recent_games if item.get("id") != release_id
        ]
        self._recent_games.insert(0, recent)
        self._recent_games = self._recent_games[:5]
        self._save_workspace_preferences()
        identity = (
            ("serial", release["disc_serial"]) if release["disc_serial"]
            else ("name", release["title"])
        )
        self.open_encyclopedia()
        self._encyclopedia_entity_id = None
        self._encyclopedia_list.selection_clear(0, "end")
        self._encyclopedia_collection.delete(*self._encyclopedia_collection.get_children())
        self._encyclopedia_collection_rows = {}
        self._cancel_thumbnail_requests("entity")
        for key in [key for key in self._gallery_cards if key[0] == "entity"]:
            self._gallery_cards.pop(key, None)
        for child in self._encyclopedia_gallery_contents.winfo_children():
            child.destroy()
        self._encyclopedia_summary.set("Choose a category or entity to browse.")
        self._encyclopedia_collection_status.set("Select an entity to see its textures.")
        self._encyclopedia_inspector_active = False
        self.clear_details()
        self._game_browse_release_id = release_id
        self._game_browse_title.set(release["title"])
        self._game_browse_release.set(" · ".join(
            value for value in (
                release["disc_serial"], release["region"],
                f"Revision {release['revision']}" if release["revision"] else "",
            ) if value
        ) or "Release details unavailable")
        self._game_browse_header.pack(
            fill="x", before=self._encyclopedia_searchbar,
        )
        self.workspace_title.set(release["title"])
        self._encyclopedia_search_var.set("")
        self._encyclopedia_type_var.set("All types")
        self._encyclopedia_category_filter.set("All categories")
        game_label = next(
            (label for label, value in self._encyclopedia_game_identities.items()
             if value == identity),
            "(No game association)",
        )
        self._encyclopedia_game_filter.set(game_label)
        self._refresh_encyclopedia_release_choices()
        release_label = next(
            (label for label, value in self._encyclopedia_release_filter_ids.items()
             if value == release_id),
            "All releases",
        )
        self._encyclopedia_release_filter.set(release_label)
        self._encyclopedia_search(reset=True)

    def open_game_texture_collection(
        self, release_id: str, *, _record_navigation: bool = True,
    ) -> None:
        if _record_navigation:
            self._workspace_navigate(
                lambda: self.open_game_texture_collection(
                    release_id, _record_navigation=False,
                ),
                "Textures",
            )
            return
        database = self._active_sqlite_catalog()
        if database is None:
            return
        release = database.connection.execute(
            "SELECT id,title,disc_serial FROM games WHERE id=?", (release_id,)
        ).fetchone()
        if release is None:
            return
        identity = (
            ("serial", release["disc_serial"]) if release["disc_serial"]
            else ("name", release["title"])
        )
        game_label = next(
            (label for label, value in database.game_choices() if value == identity),
            "All games",
        )
        self._show_texture_workspace()
        self._suppress_search_refresh = True
        try:
            self.search_var.set("")
            self.game_filter.set(game_label)
            self.release_filter.set("All releases")
            self.folder_filter.set("All folders")
            self.dimension_filter.set(DIMENSION_FILTERS[0])
            self.missing_serial_only.set(False)
            self._unclassified_only = False
            self._review_missing_filters = ()
            self._virtual_collection_filter = None
        finally:
            self._suppress_search_refresh = False
        self.current_page = 1
        self.refresh()
        release_label = next(
            (label for label, value in self._sqlite_release_filters.items()
             if value == release_id),
            "All releases",
        )
        self.release_filter.set(release_label)
        self.current_page = 1
        self.refresh()

    def open_texture_by_id(self, texture_id: str) -> None:
        database = self._active_sqlite_catalog()
        if database is None or not self._confirm_detail_draft():
            return
        entry = database.get_texture(texture_id)
        if entry is None:
            return
        identity = (
            ("serial", entry["game_serial"]) if entry["game_serial"]
            else ("name", entry["game"])
        )
        label = next(
            (choice for choice, value in database.game_choices() if value == identity),
            "All games",
        )
        self._show_texture_workspace()
        self._suppress_search_refresh = True
        try:
            self.search_var.set("")
            self.game_filter.set(label)
            self.folder_filter.set("All folders")
            self.dimension_filter.set(DIMENSION_FILTERS[0])
            self.missing_serial_only.set(False)
            self._unclassified_only = False
            self._review_missing_filters = ()
            self._virtual_collection_filter = None
            self.release_filter.set("All releases")
        finally:
            self._suppress_search_refresh = False
        self.sort_column = "file"
        self.sort_descending = False
        self.current_page = 1
        self.refresh()
        release_label = next(
            (choice for choice, value in self._sqlite_release_filters.items()
             if value == entry.get("game_id")),
            "All releases",
        )
        self.release_filter.set(release_label)
        offset = database.texture_file_order_offset(texture_id, entry.get("game_id"))
        page_size = self.page_size
        self.current_page = (offset // page_size + 1) if offset is not None else 1
        self.refresh()
        if self.table.exists(texture_id):
            self._set_current_main_selection((texture_id,))
            self.on_select()

    def open_collections(
        self, *, game_id: str | None = None, _record_navigation: bool = True,
    ) -> None:
        if game_id and _record_navigation:
            self._workspace_navigate(
                lambda: self.open_collections(
                    game_id=game_id, _record_navigation=False,
                ),
                "Collections",
            )
            return
        database = self._active_sqlite_catalog()
        if database is None:
            return
        if not self._universal_search_frame.winfo_ismapped():
            if not self._confirm_detail_draft():
                return
            self._show_universal_search_workspace()
        self._universal_search_filters_frame.pack_forget()
        self._game_library_frame.pack_forget()
        self._universal_results.pack(
            fill="both", expand=True, before=self._universal_previous.master,
        )
        self._universal_results_scrollbar.pack(side="right", fill="y")
        self._browsing_game_library = False
        self._collection_game_id = game_id
        self._collection_search_frame.pack(
            fill="x", pady=(0, 6), before=self._universal_results,
        )
        self._browsing_collections = True
        self._collection_search_var.set("")
        self._search_collections()

    def _search_collections(self, *, reset: bool = True) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        if reset:
            self._universal_page = 0
        search_options = (
            {"game_id": self._collection_game_id}
            if self._collection_game_id is not None else {}
        )
        choices, total = database.search_collections(
            self._collection_search_var.get(),
            limit=self._universal_page_size,
            offset=self._universal_page * self._universal_page_size,
            **search_options,
        )
        if not choices and total and self._universal_page:
            self._universal_page = (total - 1) // self._universal_page_size
            choices, total = database.search_collections(
                self._collection_search_var.get(),
                limit=self._universal_page_size,
                offset=self._universal_page * self._universal_page_size,
                **search_options,
            )
        self._universal_browse_title.set("Collections · virtual texture folders")
        self._universal_results.delete(*self._universal_results.get_children())
        self._universal_result_rows.clear()
        for index, collection in enumerate(choices):
            iid = f"collection:{index}"
            self._universal_result_rows[iid] = {
                "type": "Collections", "record": {"collection": collection},
            }
            self._universal_results.insert(
                "", "end", iid=iid,
                values=(collection["kind"].title(), collection["label"], "—", "—",
                        f"{collection['texture_count']:,} textures"),
            )
        start = self._universal_page * self._universal_page_size + 1 if choices else 0
        end = self._universal_page * self._universal_page_size + len(choices) if choices else 0
        self._universal_page_status.set(f"Showing {start:,}–{end:,} of {total:,} collections")
        self._universal_previous.configure(
            state="normal" if self._universal_page else "disabled"
        )
        self._universal_next.configure(
            state="normal" if end < total else "disabled"
        )

    def open_collection(self, folder: str, label: str | None = None) -> None:
        scoped_release_id = self._collection_game_id
        if not self._confirm_detail_draft():
            return
        self._show_texture_workspace()
        self._suppress_search_refresh = True
        try:
            self.search_var.set("")
            self.game_filter.set("All games")
            self.release_filter.set("All releases")
            self.dimension_filter.set(DIMENSION_FILTERS[0])
            self.missing_serial_only.set(False)
        finally:
            self._suppress_search_refresh = False
        self._unclassified_only = False
        self._review_missing_filters = ()
        self._virtual_collection_filter = None
        self.folder_filter.set(
            label or (UNFILED_LABEL if folder == "" else folder)
        )
        self.current_page = 1
        self.refresh()
        if scoped_release_id:
            self._apply_collection_game_scope(scoped_release_id)

    def open_virtual_collection(self, kind: str, value: str, label: str) -> None:
        scoped_release_id = self._collection_game_id
        if not self._confirm_detail_draft():
            return
        self._show_texture_workspace()
        self._suppress_search_refresh = True
        try:
            self.search_var.set("")
            self.game_filter.set("All games")
            self.release_filter.set("All releases")
            self.folder_filter.set("All folders")
            self.dimension_filter.set(DIMENSION_FILTERS[0])
            self.missing_serial_only.set(False)
        finally:
            self._suppress_search_refresh = False
        self._unclassified_only = False
        self._review_missing_filters = ()
        self._virtual_collection_filter = (kind, value)
        self.current_page = 1
        self.refresh()
        if scoped_release_id:
            self._apply_collection_game_scope(scoped_release_id)
        self.status.set(f"Virtual collection · {label}")

    def _apply_collection_game_scope(self, release_id: str) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        release = database.connection.execute(
            "SELECT title,disc_serial FROM games WHERE id=?", (release_id,)
        ).fetchone()
        if release is None:
            return
        identity = (
            ("serial", release["disc_serial"]) if release["disc_serial"]
            else ("name", release["title"])
        )
        game_label = next(
            (label for label, value in database.game_choices() if value == identity),
            "All games",
        )
        self.game_filter.set(game_label)
        self.release_filter.set("All releases")
        self.current_page = 1
        self.refresh()
        release_label = next(
            (label for label, value in self._sqlite_release_filters.items()
             if value == release_id),
            None,
        )
        if release_label:
            self.release_filter.set(release_label)
            self.refresh()

    def open_catalog_corrections(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showerror(
                "Catalog review unavailable",
                "Open or create a SQLite working catalog to review existing metadata.",
                parent=self.root,
            )
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Review existing catalog metadata")
        dialog.transient(self.root)
        dialog.geometry("1050x620")
        dialog.minsize(720, 420)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(1, weight=1)
        body = ttk.Frame(dialog, padding=12)
        body.grid(row=0, column=0, rowspan=3, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        ttk.Label(
            body,
            text=(
                "Review exact folder/filename matches and folder-based source suggestions. "
                "No description or source classification changes until you choose an action."
            ),
            wraplength=680, justify="left",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 8))
        filters = ttk.Frame(body)
        filters.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        filters.columnconfigure(0, weight=1)
        query = tk.StringVar()
        query_entry = ttk.Entry(filters, textvariable=query)
        query_entry.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        filter_kind = tk.StringVar(value="all")
        ttk.Label(filters, text="Review:").grid(row=0, column=1, padx=(0, 4))
        filter_picker = ttk.Combobox(
            filters, textvariable=filter_kind, state="readonly",
            values=("all", "description", "source"), width=18,
        )
        filter_picker.grid(row=0, column=2, padx=(0, 8))
        tree_frame = ttk.Frame(body)
        tree_frame.grid(row=2, column=0, sticky="nsew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        columns = (
            "game", "file", "description", "source", "suggestion", "folder",
        )
        table = ttk.Treeview(
            tree_frame, columns=columns, show="headings", selectmode="extended",
            height=14,
        )
        headings = {
            "game": ("Game / serial", 170),
            "file": ("Filename", 190),
            "description": ("Current description", 260),
            "source": ("Current source", 105),
            "suggestion": ("Folder suggestion", 130),
            "folder": ("Catalog folder", 210),
        }
        for name, (heading, width) in headings.items():
            table.heading(name, text=heading)
            table.column(name, width=width, minwidth=80, stretch=name in ("description", "folder"))
        vertical = ttk.Scrollbar(tree_frame, orient="vertical", command=table.yview)
        horizontal = ttk.Scrollbar(tree_frame, orient="horizontal", command=table.xview)
        table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        table.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        status = tk.StringVar(value="Loading review candidates…")
        ttk.Label(body, textvariable=status, anchor="w", wraplength=680).grid(
            row=3, column=0, sticky="ew", pady=(6, 4),
        )
        actions = ttk.Frame(body)
        actions.grid(row=4, column=0, sticky="ew")
        correction_actions = ttk.Frame(body)
        correction_actions.grid(row=5, column=0, sticky="ew", pady=(5, 0))
        current_rows: dict[str, dict[str, Any]] = {}
        page = {"offset": 0, "total": 0}
        page_size = 100

        def load_page(*_args: Any) -> None:
            current_rows.clear()
            table.delete(*table.get_children())
            try:
                rows, total = database.catalog_correction_page(
                    query=query.get(),
                    correction_filter=filter_kind.get(),
                    folder_rules=getattr(self, "_folder_classification_rules", ()),
                    limit=page_size, offset=page["offset"],
                )
            except (sqlite3.DatabaseError, ValueError) as error:
                status.set(f"Could not load review candidates: {error}")
                return
            page["total"] = total
            if page["offset"] >= total and page["offset"] > 0:
                page["offset"] = (
                    ((total - 1) // page_size) * page_size if total else 0
                )
                return load_page()
            for row in rows:
                texture_id = str(row["id"])
                current_rows[texture_id] = row
                table.insert(
                    "", "end", iid=texture_id,
                    values=(
                        f"{row['game']} · {row['game_serial']}",
                        row["pcsx2_filename"],
                        row["description"],
                        row["source_kind"] or "Unknown",
                        row["suggested_source_kind"].title()
                        if row["suggested_source_kind"] else "—",
                        row["folder"] or "(root)",
                    ),
                )
            start = page["offset"] + 1 if total else 0
            end = min(page["offset"] + len(rows), total)
            status.set(
                f"{total:,} candidates · showing {start:,}–{end:,}. "
                "Generated-description matches are exact; source types are proposals."
            )
            previous.configure(state="normal" if page["offset"] else "disabled")
            next_button.configure(
                state="normal" if page["offset"] + len(rows) < total else "disabled"
            )

        def apply(decisions: list[dict[str, Any]], label: str) -> None:
            if not decisions:
                messagebox.showinfo(
                    "Nothing to change", "Select applicable review rows first.",
                    parent=dialog,
                )
                return
            if not messagebox.askyesno(
                "Confirm catalog correction",
                f"Apply {label} to {len(decisions):,} selected record(s)? "
                "Existing descriptions and image data will be preserved.",
                parent=dialog,
            ):
                return
            token = database.create_catalog_undo_capture()
            try:
                changed = database.apply_catalog_corrections(decisions)
            except (ValueError, sqlite3.DatabaseError) as error:
                database.discard_catalog_undo_capture(token)
                messagebox.showerror("Correction not applied", str(error), parent=dialog)
                load_page()
                return
            self._push_sqlite_catalog_capture(label, token)
            self.refresh()
            load_page()
            status.set(f"Applied {label} to {changed:,} field(s). Use Edit → Undo to revert.")

        def selected_rows() -> list[dict[str, Any]]:
            return [
                current_rows[item] for item in table.selection()
                if item in current_rows
            ]

        def mark_generated() -> None:
            rows = [row for row in selected_rows() if row["generated_description_match"]]
            apply([
                {
                    "texture_id": row["id"],
                    "mark_generated_description": True,
                }
                for row in rows
            ], "mark generated descriptions as suggestions")

        def apply_folder_suggestions() -> None:
            rows = [
                row for row in selected_rows()
                if row["suggested_source_kind"]
                and row["suggested_source_kind"] != row["source_kind"]
            ]
            apply([
                {
                    "texture_id": row["id"],
                    "source_kind": row["suggested_source_kind"],
                    "expected_source_kind": row["source_kind"] or "",
                }
                for row in rows
            ], "apply folder-based source suggestions")

        def set_source_kind() -> None:
            rows = selected_rows()
            if not rows:
                messagebox.showinfo(
                    "Select textures", "Select one or more rows first.", parent=dialog,
                )
                return
            selected = simpledialog.askstring(
                "Set source type",
                "Enter dump, replacement, or unknown for the selected records:",
                parent=dialog,
            )
            if selected is None:
                return
            normalized = selected.strip().casefold()
            source_kind = {"unknown": ""}.get(normalized, normalized)
            if source_kind not in ("", "dump", "replacement"):
                messagebox.showerror(
                    "Invalid source type",
                    "Choose dump, replacement, or unknown.",
                    parent=dialog,
                )
                return
            apply([
                {
                    "texture_id": row["id"],
                    "source_kind": source_kind,
                    "expected_source_kind": row["source_kind"] or "",
                }
                for row in rows
            ], f"set source type to {normalized or 'unknown'}")

        def copy_review_row(event: Any) -> str:
            item = table.identify_row(event.y)
            column = table.identify_column(event.x)
            if not item:
                return "break"
            table.selection_set(item)
            values = table.item(item, "values")
            menu = self.copy_menu
            menu.delete(0, "end")
            if column != "#0":
                index = int(column[1:]) - 1
                menu.add_command(
                    label="Copy cell",
                    command=lambda value=values[index]: self._copy_to_clipboard(value),
                )
            menu.add_command(
                label="Copy row",
                command=lambda row_values=values: self._copy_to_clipboard(
                    "\t".join(str(value) for value in row_values)
                ),
            )
            menu.tk_popup(event.x_root, event.y_root)
            return "break"

        previous = ttk.Button(
            actions, text="← Previous", command=lambda: (
                page.update(offset=max(0, page["offset"] - page_size)), load_page()
            ),
        )
        previous.pack(side="left")
        next_button = ttk.Button(
            actions, text="Next →", command=lambda: (
                page.update(offset=page["offset"] + page_size), load_page()
            ),
        )
        next_button.pack(side="left", padx=(5, 10))
        ttk.Button(actions, text="Close", command=dialog.destroy).pack(side="right")
        ttk.Button(
            correction_actions, text="Mark generated text as suggestion",
            command=mark_generated,
        ).pack(side="left", padx=(0, 4))
        ttk.Button(
            correction_actions, text="Use folder source",
            command=apply_folder_suggestions,
        ).pack(side="left", padx=4)
        ttk.Button(
            correction_actions, text="Set source…", command=set_source_kind,
        ).pack(side="left", padx=4)
        self._bind_responsive_toolbar(actions, minimum_cell_width=150)
        self._bind_responsive_toolbar(correction_actions, minimum_cell_width=190)
        def reset_page_and_load(_event: Any = None) -> None:
            page["offset"] = 0
            load_page()

        query_entry.bind("<Return>", reset_page_and_load)
        filter_picker.bind("<<ComboboxSelected>>", reset_page_and_load)
        table.bind("<Button-3>", copy_review_row)
        table.bind("<Control-Button-1>", copy_review_row)
        table.bind(
            "<Control-c>",
            lambda event: self._copy_treeview_selection(event.widget),
            add="+",
        )
        table.bind(
            "<Command-c>",
            lambda event: self._copy_treeview_selection(event.widget),
            add="+",
        )
        load_page()
        query_entry.focus_set()
        try:
            dialog.grab_set()
        except tk.TclError:
            pass

    def open_unclassified(
        self, *, game_id: str | None = None,
        review_missing: tuple[str, ...] | None = None,
    ) -> None:
        if self._active_sqlite_catalog() is None:
            return
        if not self._confirm_detail_draft():
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Documentation review queue")
        dialog.transient(self.root)
        dialog.grab_set()
        body = ttk.Frame(dialog, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text="Show textures missing any selected documentation. Game and release filters remain available in the workspace.",
            wraplength=420,
        ).pack(anchor="w", pady=(0, 8))
        options = {
            "name": "Display name",
            "description": "Description",
            "category": "Category",
            "entity": "Entity association",
            "role": "Texture role",
            "local_image": "Available local image",
            "confirmation": "Confirmed classification",
        }
        selected = {
            name: tk.BooleanVar(
                value=review_missing is None or name in review_missing,
            )
            for name in options
        }
        for key, label in options.items():
            ttk.Checkbutton(body, text=label, variable=selected[key]).pack(anchor="w")
        ttk.Label(
            body, text="Review progress and previous/next navigation appear in the main texture workspace."
        ).pack(anchor="w", pady=8)

        def start_review() -> None:
            filters = tuple(key for key, variable in selected.items() if variable.get())
            if not filters:
                messagebox.showinfo(
                    "Choose review criteria", "Select at least one missing field.",
                    parent=dialog,
                )
                return
            self._unclassified_only = False
            self._review_missing_filters = filters
            self._virtual_collection_filter = None
            self._suppress_search_refresh = True
            try:
                self.search_var.set("")
                self.game_filter.set("All games")
                self.release_filter.set("All releases")
                self.folder_filter.set("All folders")
                self.dimension_filter.set(DIMENSION_FILTERS[0])
                self.missing_serial_only.set(False)
            finally:
                self._suppress_search_refresh = False
            self._show_texture_workspace()
            self.current_page = 1
            if game_id:
                release = self._active_sqlite_catalog().connection.execute(
                    "SELECT title,disc_serial FROM games WHERE id=?", (game_id,)
                ).fetchone()
                if release is not None:
                    identity = (
                        ("serial", release["disc_serial"]) if release["disc_serial"]
                        else ("name", release["title"])
                    )
                    game_label = next(
                        (label for label, value in self._active_sqlite_catalog().game_choices()
                         if value == identity),
                        "All games",
                    )
                    self.game_filter.set(game_label)
            self.refresh()
            if game_id:
                release_label = next(
                    (label for label, value in self._sqlite_release_filters.items()
                     if value == game_id),
                    None,
                )
                if release_label:
                    self.release_filter.set(release_label)
                    self.refresh()
            dialog.destroy()

        controls = ttk.Frame(body)
        controls.pack(fill="x", pady=(8, 0))
        ttk.Button(controls, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(controls, text="Review matching textures", command=start_review).pack(
            side="right", padx=6
        )

    def open_community_databases(self) -> None:
        window = tk.Toplevel(self.root)
        window.title("Community databases")
        window.transient(self.root)
        window.minsize(460, 220)
        body = ttk.Frame(window, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body, text="Community catalog tools",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w", pady=(0, 8))
        ttk.Label(
            body,
            text="Compare, import, and export portable metadata files locally. "
                 "Source images and private paths are not shared by default.",
            wraplength=420, justify="left",
        ).pack(anchor="w", pady=(0, 12))
        actions = ttk.Frame(body)
        actions.pack(fill="x")
        ttk.Button(
            actions, text="Compare database…", command=self.compare_database,
        ).pack(side="left")
        ttk.Button(
            actions, text="Import and merge…", command=self.merge_database,
        ).pack(side="left", padx=6)
        ttk.Button(
            actions, text="Export portable contribution…", command=self.export_contribution,
        ).pack(side="left")
        ttk.Button(body, text="Close", command=window.destroy).pack(anchor="e", pady=(16, 0))

    def open_encyclopedia(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showinfo(
                "Encyclopedia",
                "Open or create a SQLite catalog before using the encyclopedia.",
                parent=self.root,
            )
            return
        existing = getattr(self, "_encyclopedia_window", None)
        if existing is not None and existing.winfo_exists():
            self._show_encyclopedia_workspace()
            return

        window = ttk.Frame(self.root)
        self._encyclopedia_window = window
        self._show_encyclopedia_workspace()
        self._encyclopedia_entity_id = None
        self._encyclopedia_entity_offset = 0
        self._encyclopedia_collection_offset = 0
        self._encyclopedia_related_offset = 0
        self._encyclopedia_navigation = []
        self._encyclopedia_navigation_queries: list[str] = []
        self._encyclopedia_entities = []
        self._encyclopedia_game_choices = database.game_choices()
        self._encyclopedia_game_identities = {}
        self._encyclopedia_entity_types = [
            item["name"] for item in database.entity_types()
        ]
        self._encyclopedia_categories = database.categories()
        self._encyclopedia_roles = [
            item["name"] for item in database.texture_roles()
        ]
        self._encyclopedia_relations = [
            item["name"] for item in database.entity_relation_types()
        ]

        self._game_browse_header = ttk.Frame(window, padding=(8, 8, 8, 0))
        self._game_browse_title = tk.StringVar()
        self._game_browse_release = tk.StringVar()
        ttk.Label(
            self._game_browse_header, textvariable=self._game_browse_title,
            font=("TkDefaultFont", 15, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            self._game_browse_header, textvariable=self._game_browse_release,
            style="Hint.TLabel",
        ).pack(anchor="w")
        game_actions = ttk.Frame(self._game_browse_header)
        game_actions.pack(fill="x", pady=(4, 0))
        ttk.Button(
            game_actions, text="All textures",
            command=lambda: self.open_game_texture_collection(
                self._game_browse_release_id
            ),
        ).pack(side="left")
        ttk.Button(
            game_actions, text="Coverage…", command=self.open_texture_coverage,
        ).pack(side="left", padx=(4, 0))
        ttk.Button(
            game_actions, text="Add texture…", command=self.add_file,
        ).pack(side="left", padx=(4, 0))
        ttk.Button(
            game_actions, text="Import & share…", command=self.open_community_databases,
        ).pack(side="left", padx=(4, 0))

        searchbar = ttk.Frame(window, padding=8)
        self._encyclopedia_searchbar = searchbar
        searchbar.pack(fill="x")
        ttk.Label(searchbar, text="Search entities").pack(side="left")
        self._encyclopedia_search_var = tk.StringVar()
        search_entry = ttk.Entry(searchbar, textvariable=self._encyclopedia_search_var)
        search_entry.pack(side="left", fill="x", expand=True, padx=8)
        search_entry.bind("<Return>", lambda _event: self._encyclopedia_search(reset=True))
        self._attach_tooltip(search_entry, "Search entity names, aliases, descriptions, and game identities.")
        ttk.Label(searchbar, text="Type").pack(side="left")
        self._encyclopedia_type_var = tk.StringVar(value="All types")
        type_filter = ttk.Combobox(
            searchbar, textvariable=self._encyclopedia_type_var, state="readonly",
            values=["All types", *self._encyclopedia_entity_types], width=19,
        )
        type_filter.pack(side="left", padx=(6, 0))
        type_filter.bind(
            "<<ComboboxSelected>>", lambda _event: self._encyclopedia_search(reset=True)
        )
        self._attach_tooltip(type_filter, "Limit the entity search to one entity type.")
        self._encyclopedia_type_filter = type_filter
        self._encyclopedia_category_filter = tk.StringVar(value="All categories")
        self._encyclopedia_category_filter_ids = {
            f"{item['name']}  [{item['id']}]": item["id"]
            for item in self._encyclopedia_categories
        }
        category_filter = ttk.Combobox(
            searchbar, textvariable=self._encyclopedia_category_filter, state="readonly",
            values=["All categories", *self._encyclopedia_category_filter_ids], width=19,
        )
        category_filter.pack(side="left", padx=(6, 0))
        category_filter.bind(
            "<<ComboboxSelected>>", lambda _event: self._encyclopedia_search(reset=True)
        )
        self._attach_tooltip(
            category_filter, "Find entities in a category or any of its subcategories."
        )
        self._encyclopedia_category_filter_picker = category_filter
        searchbar.bind(
            "<Configure>", self._resize_encyclopedia_search_filters, add="+",
        )
        entity_game_filters = ttk.Frame(window, padding=(8, 0, 8, 6))
        entity_game_filters.pack(fill="x")
        self._encyclopedia_game_filters_frame = entity_game_filters
        ttk.Label(entity_game_filters, text="Game").pack(side="left")
        self._encyclopedia_game_filter = tk.StringVar(value="All games")
        self._encyclopedia_game_filter_ids = {
            label: identity for label, identity in self._encyclopedia_game_choices
        }
        self._encyclopedia_game_filter_picker = ttk.Combobox(
            entity_game_filters, textvariable=self._encyclopedia_game_filter,
            values=["All games", *self._encyclopedia_game_filter_ids],
            state="readonly", width=28,
        )
        self._encyclopedia_game_filter_picker.pack(side="left", padx=(6, 12))
        self._encyclopedia_game_filter_picker.bind(
            "<<ComboboxSelected>>", self._encyclopedia_game_filter_changed
        )
        self._attach_tooltip(
            self._encyclopedia_game_filter_picker, "Filter entities by game identity."
        )
        ttk.Label(entity_game_filters, text="Release").pack(side="left")
        self._encyclopedia_release_filter = tk.StringVar(value="All releases")
        self._encyclopedia_release_filter_ids: dict[str, str] = {}
        self._encyclopedia_release_filter_picker = ttk.Combobox(
            entity_game_filters, textvariable=self._encyclopedia_release_filter,
            state="readonly", width=45,
        )
        self._encyclopedia_release_filter_picker.pack(side="left", padx=6)
        self._encyclopedia_release_filter_picker.bind(
            "<<ComboboxSelected>>", lambda _event: self._encyclopedia_search(reset=True)
        )
        self._attach_tooltip(
            self._encyclopedia_release_filter_picker, "Filter entities by release."
        )
        entity_game_filters.bind(
            "<Configure>", self._resize_encyclopedia_game_filters, add="+",
        )
        self._refresh_encyclopedia_release_choices()

        panes = ttk.Panedwindow(window, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self._encyclopedia_panes = panes
        self._encyclopedia_results_split_initialized = False
        listing = ttk.Frame(panes, padding=6)
        right = ttk.Frame(panes, padding=6)
        panes.add(listing, weight=1)
        panes.add(right, weight=3)
        self._encyclopedia_listing_frame = listing
        self._encyclopedia_detail_frame = right
        self._encyclopedia_results_toggle_button = ttk.Button(
            searchbar,
            text="Hide results" if self._encyclopedia_results_visible else "Show results",
            command=self._toggle_encyclopedia_results,
        )
        self._encyclopedia_results_toggle_button.pack(side="right", padx=(8, 0))
        listing_heading = ttk.Frame(listing)
        listing_heading.pack(fill="x", pady=(0, 4))
        ttk.Label(
            listing_heading, text="Entity search results",
            font=("TkDefaultFont", 10, "bold"),
        ).pack(side="left")
        self._encyclopedia_results_count = tk.StringVar(value="0 matches")
        ttk.Label(
            listing_heading, textvariable=self._encyclopedia_results_count,
            style="Hint.TLabel",
        ).pack(side="right")
        panes.bind("<ButtonRelease-1>", self._encyclopedia_results_resized, add="+")
        panes.bind(
            "<Configure>", self._encyclopedia_results_configured, add="+",
        )
        if not self._encyclopedia_results_visible:
            panes.forget(listing)
        else:
            _schedule_owned_callback(self.root, 50, self._restore_entity_results_split)
        self._encyclopedia_list = tk.Listbox(listing, exportselection=False)
        if self.dark_mode.get():
            self._encyclopedia_list.configure(
                background="#30363f", foreground="#e7e9ec",
                selectbackground="#3d5874", selectforeground="#e7e9ec",
            )
        self._encyclopedia_list.pack(fill="both", expand=True)
        self._encyclopedia_list.bind(
            "<<ListboxSelect>>", self._encyclopedia_load_selected
        )
        self._attach_tooltip(
            self._encyclopedia_list,
            "Select an entity to edit it and browse its linked texture collection.",
        )
        entity_paging = ttk.Frame(listing)
        entity_paging.pack(fill="x", before=self._encyclopedia_list, pady=(4, 0))
        ttk.Button(
            entity_paging, text="←", command=lambda: self._encyclopedia_search(page_delta=-1)
        ).pack(side="left")
        self._encyclopedia_entity_status = tk.StringVar(value="0 entities")
        ttk.Label(entity_paging, textvariable=self._encyclopedia_entity_status).pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(
            entity_paging, text="→", command=lambda: self._encyclopedia_search(page_delta=1)
        ).pack(side="right")

        summary = ttk.Frame(right)
        summary.pack(fill="x")
        self._encyclopedia_summary = tk.StringVar(value="Select an entity to explore.")
        ttk.Label(summary, textvariable=self._encyclopedia_summary, wraplength=680).pack(
            fill="x", expand=True
        )
        summary_actions = ttk.Frame(summary)
        summary_actions.pack(fill="x", pady=(3, 0))
        self._encyclopedia_edit_button = ttk.Button(
            summary_actions, text="Edit entity", command=self._encyclopedia_toggle_edit
        )
        self._encyclopedia_edit_button.pack(side="right")
        self._encyclopedia_editing = False

        fields = ttk.LabelFrame(right, text="Entity", padding=8)
        self._encyclopedia_fields = fields
        fields.pack(fill="x")
        fields.columnconfigure(1, weight=1)
        self._encyclopedia_name = tk.StringVar()
        self._encyclopedia_type = tk.StringVar()
        self._encyclopedia_description = tk.StringVar()
        self._encyclopedia_aliases = tk.StringVar()
        self._encyclopedia_game = tk.StringVar()
        entity_fields = (
            ("Name", self._encyclopedia_name),
            ("Type", self._encyclopedia_type),
            ("Description", self._encyclopedia_description),
            ("Aliases (comma separated)", self._encyclopedia_aliases),
        )
        for row, (label, variable) in enumerate(entity_fields):
            if label == "Type":
                self._encyclopedia_type_label = ttk.Label(
                    fields, text="Existing entity type",
                )
                self._encyclopedia_type_label.grid(
                    row=row, column=0, sticky="w", padx=(0, 8), pady=3,
                )
                control = ttk.Combobox(
                    fields, textvariable=variable, values=self._encyclopedia_entity_types,
                )
            else:
                ttk.Label(fields, text=label).grid(
                    row=row, column=0, sticky="w", padx=(0, 8), pady=3,
                )
                control = ttk.Entry(fields, textvariable=variable)
            control.grid(row=row, column=1, sticky="ew", pady=3)
            self._attach_tooltip(control, f"Entity {label.lower()}.")
        ttk.Label(fields, text="Game association").grid(
            row=4, column=0, sticky="w", padx=(0, 8), pady=3
        )
        game_labels = ["(Keep existing associations)", "(No game association)"]
        for label, identity in self._encyclopedia_game_choices:
            self._encyclopedia_game_identities[label] = identity
            game_labels.append(label)
        self._encyclopedia_game_picker = ttk.Combobox(
            fields, textvariable=self._encyclopedia_game, values=game_labels,
            state="readonly",
        )
        self._encyclopedia_game_picker.grid(row=4, column=1, sticky="ew", pady=3)
        self._encyclopedia_game.set("(No game association)")
        self._attach_tooltip(
            self._encyclopedia_game_picker,
            "Associate this entity with a catalog game identity. Existing multi-release "
            "associations are retained unless a different choice is selected.",
        )
        entity_actions = ttk.Frame(fields)
        entity_actions.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(entity_actions, text="New entity", command=self._encyclopedia_new).pack(side="left")
        ttk.Button(entity_actions, text="Save entity", command=self._encyclopedia_save).pack(
            side="left", padx=5
        )
        ttk.Button(
            entity_actions, text="Link selected texture", command=self._encyclopedia_link_selected_texture
        ).pack(side="left")
        ttk.Button(
            entity_actions, text="Export entity contribution…",
            command=self.export_selected_entity,
        ).pack(side="left", padx=5)
        self._attach_tooltip(
            entity_actions,
            "Create or save entity metadata, or associate the main window's selected texture.",
        )

        organization = ttk.LabelFrame(right, text="Organization and relationships", padding=8)
        self._encyclopedia_organization = organization
        organization.pack(fill="x", pady=(8, 0))
        ttk.Label(organization, text="Category").grid(row=0, column=0, sticky="w", padx=(0, 6))
        category_labels = {
            f"{item['name']}  [{item['id']}]": item["id"]
            for item in self._encyclopedia_categories
        }
        self._encyclopedia_category_ids = category_labels
        self._encyclopedia_category = tk.StringVar()
        category_picker = ttk.Combobox(
            organization, textvariable=self._encyclopedia_category,
            values=list(category_labels), state="readonly",
        )
        category_picker.grid(row=0, column=1, sticky="ew")
        ttk.Button(
            organization, text="Assign category", command=self._encyclopedia_assign_category
        ).grid(row=0, column=2, padx=(5, 0))
        ttk.Label(organization, text="Related entity").grid(
            row=1, column=0, sticky="w", padx=(0, 6), pady=(6, 0)
        )
        self._encyclopedia_related = tk.StringVar()
        self._encyclopedia_related_picker = ttk.Combobox(
            organization, textvariable=self._encyclopedia_related, state="readonly",
        )
        self._encyclopedia_related_picker.grid(
            row=1, column=1, sticky="ew", pady=(6, 0)
        )
        self._encyclopedia_relation = tk.StringVar(value="part of")
        relation_picker = ttk.Combobox(
            organization, textvariable=self._encyclopedia_relation,
            values=self._encyclopedia_relations, width=18,
        )
        relation_picker.grid(row=1, column=2, padx=(5, 0), pady=(6, 0))
        ttk.Button(
            organization, text="Add relationship", command=self._encyclopedia_add_relationship
        ).grid(row=1, column=3, padx=(5, 0), pady=(6, 0))
        organization.columnconfigure(1, weight=1)
        self._encyclopedia_entity_info = tk.StringVar(value="Select an entity.")
        ttk.Label(
            organization, textvariable=self._encyclopedia_entity_info, wraplength=680,
        ).grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))

        navigation = ttk.Frame(right)
        self._encyclopedia_navigation_frame = navigation
        navigation.pack(fill="x", pady=(5, 0))
        ttk.Button(
            navigation, text="← Back",
            command=self._encyclopedia_go_back,
        ).pack(side="left")
        self._encyclopedia_related_list = ttk.Combobox(navigation, state="readonly")
        self._encyclopedia_related_list.pack(side="left", fill="x", expand=True, padx=4)
        self._encyclopedia_related_list.bind(
            "<<ComboboxSelected>>", lambda _event: self._encyclopedia_open_related()
        )
        ttk.Button(
            navigation, text="◀", command=lambda: self._encyclopedia_related_page(-1)
        ).pack(side="left", padx=(4, 0))
        ttk.Button(
            navigation, text="▶", command=lambda: self._encyclopedia_related_page(1)
        ).pack(side="left")
        self._encyclopedia_related_status = tk.StringVar(value="No related entities")
        ttk.Label(navigation, textvariable=self._encyclopedia_related_status).pack(side="left", padx=4)
        self._attach_tooltip(
            self._encyclopedia_related_list,
            "Choose a related location, character, or other entity to open its collection.",
        )
        self._encyclopedia_breadcrumbs = ttk.Frame(right)
        self._encyclopedia_breadcrumbs.pack(fill="x", pady=(4, 0))

        collection_frame = ttk.LabelFrame(right, text="Linked texture collection", padding=8)
        collection_frame.pack(fill="both", expand=True, pady=(8, 0))
        collection_toolbar = ttk.Frame(collection_frame)
        collection_toolbar.pack(fill="x")
        collection_toolbar_filters = ttk.Frame(collection_toolbar)
        collection_toolbar_filters.pack(fill="x")
        collection_toolbar_navigation = ttk.Frame(collection_toolbar)
        collection_toolbar_navigation.pack(fill="x", pady=(3, 0))
        self._encyclopedia_nested = tk.BooleanVar(value=False)
        nested_toggle = ttk.Checkbutton(
            collection_toolbar_filters, text="Include nested entities",
            variable=self._encyclopedia_nested,
            command=lambda: self._encyclopedia_load_collection(reset=True),
        )
        self._encyclopedia_nested_toggle = nested_toggle
        nested_toggle.pack(side="left")
        self._attach_tooltip(
            nested_toggle, "Include textures linked to child entities in the hierarchy."
        )
        self._encyclopedia_collection_filter_choices = ttk.Frame(
            collection_toolbar_filters,
        )
        self._encyclopedia_collection_filter_choices.pack(
            side="left", padx=(6, 0),
        )
        self._encyclopedia_context = tk.StringVar(value="All uses")
        self._encyclopedia_context_picker = ttk.Combobox(
            self._encyclopedia_collection_filter_choices,
            textvariable=self._encyclopedia_context,
            values=["All uses"], state="readonly", width=14,
        )
        self._encyclopedia_context_picker.pack(side="left")
        self._encyclopedia_context_picker.bind(
            "<<ComboboxSelected>>", lambda _event: self._encyclopedia_load_collection(reset=True)
        )
        self._attach_tooltip(
            self._encyclopedia_context_picker, "Filter this collection by recorded usage, such as Interior or Exterior."
        )
        self._encyclopedia_collection_view_button = ttk.Button(
            collection_toolbar_navigation,
            text="Table view" if self._gallery_entity_view else "Gallery view",
            command=self._encyclopedia_toggle_gallery,
        )
        self._encyclopedia_collection_view_button.pack(side="left", padx=(8, 0))
        self._attach_tooltip(
            self._encyclopedia_collection_view_button,
            "Switch linked textures between the table and thumbnail gallery.",
        )
        self._encyclopedia_collection_status = tk.StringVar(value="No entity selected")
        ttk.Button(
            collection_toolbar_navigation, text="←",
            command=lambda: self._encyclopedia_collection_page(-1),
        ).pack(side="left", padx=(8, 0))
        ttk.Button(
            collection_toolbar_navigation, text="→",
            command=lambda: self._encyclopedia_collection_page(1),
        ).pack(side="left", padx=(3, 0))
        ttk.Button(
            collection_toolbar_navigation, text="Classify selected",
            command=self._encyclopedia_classify_selected_texture,
        ).pack(side="left", padx=(8, 0))
        ttk.Label(
            collection_toolbar_navigation,
            textvariable=self._encyclopedia_collection_status,
        ).pack(side="right", padx=(8, 0))
        self._encyclopedia_role_filter_label = ttk.Label(
            self._encyclopedia_collection_filter_choices, text="Role",
        )
        self._encyclopedia_role_filter_label.pack(
            side="left", padx=(8, 0),
        )
        self._encyclopedia_role_filter = tk.StringVar(value="All roles")
        self._encyclopedia_role_filter_picker = ttk.Combobox(
            self._encyclopedia_collection_filter_choices,
            textvariable=self._encyclopedia_role_filter,
            values=["All roles", *self._encyclopedia_roles], state="readonly",
            width=16,
        )
        self._encyclopedia_role_filter_picker.pack(side="left", padx=(4, 0))
        self._encyclopedia_role_filter_picker.bind(
            "<<ComboboxSelected>>",
            lambda _event: self._encyclopedia_load_collection(reset=True),
        )
        self._encyclopedia_collection_filter_compact = None
        collection_toolbar_filters.bind(
            "<Configure>", self._resize_encyclopedia_collection_filters, add="+",
        )
        collection_pane = ttk.Panedwindow(collection_frame, orient="horizontal")
        collection_pane.pack(fill="both", expand=True, pady=(5, 0))
        self._encyclopedia_collection_pane = collection_pane
        collection_table_frame = ttk.Frame(collection_pane)
        collection_pane.add(collection_table_frame, weight=2)
        self._encyclopedia_collection_table_frame = collection_table_frame
        self._encyclopedia_collection = ttk.Treeview(
            collection_table_frame, columns=("game", "texture", "role", "source"), show="headings",
            height=8,
        )
        for column, title, width in (
            ("game", "Game", 150), ("texture", "Texture", 190), ("role", "Role / context", 160),
            ("source", "Linked to", 90),
        ):
            self._encyclopedia_collection.heading(column, text=title)
            self._encyclopedia_collection.column(column, width=width, minwidth=60)
        collection_scroll = ttk.Scrollbar(
            collection_table_frame, orient="vertical",
            command=self._encyclopedia_collection.yview,
        )
        self._encyclopedia_collection.configure(yscrollcommand=collection_scroll.set)
        self._encyclopedia_collection.pack(side="left", fill="both", expand=True)
        self._bind_copy_menu(self._encyclopedia_collection)
        collection_scroll.pack(side="right", fill="y")
        self._encyclopedia_collection.bind(
            "<<TreeviewSelect>>", self._encyclopedia_texture_selected
        )
        self._encyclopedia_collection.bind(
            "<Double-1>", self._encyclopedia_select_main_texture
        )
        entity_gallery_frame = ttk.Frame(collection_pane)
        self._encyclopedia_gallery_frame = entity_gallery_frame
        if self._gallery_entity_view:
            collection_pane.forget(collection_table_frame)
            collection_pane.add(entity_gallery_frame, weight=2)
        entity_gallery_canvas = tk.Canvas(
            entity_gallery_frame, highlightthickness=0, borderwidth=0,
            background="#171c24" if self.dark_mode.get() else "#f4f6fa",
        )
        self._encyclopedia_gallery_canvas = entity_gallery_canvas
        entity_gallery_scrollbar = ttk.Scrollbar(
            entity_gallery_frame, orient="vertical", command=entity_gallery_canvas.yview
        )
        entity_gallery_canvas.configure(
            yscrollcommand=lambda first, last: self._gallery_scroll_changed(
                "entity", entity_gallery_scrollbar, first, last,
            )
        )
        entity_gallery_scrollbar.pack(side="right", fill="y")
        entity_gallery_canvas.pack(side="left", fill="both", expand=True)
        self._encyclopedia_gallery_contents = ttk.Frame(
            entity_gallery_canvas, padding=8
        )
        self._encyclopedia_gallery_window = entity_gallery_canvas.create_window(
            0, 0, anchor="nw", window=self._encyclopedia_gallery_contents
        )
        entity_gallery_canvas.bind(
            "<Configure>",
            lambda event: entity_gallery_canvas.itemconfigure(
                self._encyclopedia_gallery_window, width=event.width
            ),
        )
        self._encyclopedia_gallery_contents.bind(
            "<Configure>",
            lambda event: self._gallery_parent_configured(
                event, "entity", self._encyclopedia_gallery_contents,
                entity_gallery_canvas,
            ),
        )
        entity_gallery_canvas.bind("<MouseWheel>", lambda event: self._gallery_mousewheel(event, entity_gallery_canvas))
        entity_gallery_canvas.bind(
            "<Button-4>", lambda _event: entity_gallery_canvas.yview_scroll(-1, "units")
        )
        entity_gallery_canvas.bind(
            "<Button-5>", lambda _event: entity_gallery_canvas.yview_scroll(1, "units")
        )
        preview_frame = ttk.LabelFrame(collection_pane, text="Preview", padding=5)
        self._encyclopedia_preview = tk.Canvas(
            preview_frame, height=180, highlightthickness=0, borderwidth=0,
            background="#171c24" if self.dark_mode.get() else "#f4f6fa",
        )
        self._encyclopedia_preview.pack(fill="both", expand=True)
        self._encyclopedia_preview.bind(
            "<Configure>",
            lambda event: self._preview_canvas_resized(event, "entity-detail"),
        )
        self._encyclopedia_preview_image = None
        self._set_preview_canvas_text(
            self._encyclopedia_preview, "Select a linked texture."
        )
        self._encyclopedia_role = tk.StringVar(value="Unspecified")
        self._encyclopedia_usage = tk.StringVar()
        association_tools = ttk.Frame(collection_frame)
        association_tools.pack(fill="x", pady=(5, 0))
        ttk.Label(association_tools, text="Role").pack(side="left")
        role_picker = ttk.Combobox(
            association_tools, textvariable=self._encyclopedia_role,
            values=self._encyclopedia_roles, width=18,
        )
        role_picker.pack(side="left", padx=(4, 8))
        ttk.Label(association_tools, text="Usage/context").pack(side="left")
        usage_entry = ttk.Entry(association_tools, textvariable=self._encyclopedia_usage)
        usage_entry.pack(side="left", fill="x", expand=True, padx=4)
        self._attach_tooltip(
            role_picker, "Role of the selected texture for this entity; custom roles can be typed."
        )
        self._attach_tooltip(usage_entry, "Optional in-game usage or location context.")

        window.bind("<Destroy>", self._encyclopedia_window_destroyed, add="+")
        fields.pack_forget()
        organization.pack_forget()
        self._encyclopedia_search(reset=True)
        self._encyclopedia_clean_editor_state = self._encyclopedia_editor_state()
        if self._active_sqlite_catalog() is not None:
            self._encyclopedia_update_related_choices()
        self.root.update_idletasks()
        self._restore_entity_results_split()

    def _show_encyclopedia_workspace(self) -> None:
        self._game_overview_frame.pack_forget()
        self._workspace_overview.pack_forget()
        self._review_center_frame.pack_forget()
        self._universal_search_frame.pack_forget()
        self._texture_actions_frame.pack_forget()
        for widget in self._texture_workspace_widgets:
            widget.pack_forget()
        self._texture_filters_frame.pack_forget()
        if str(self._texture_list_pane) in self._workspace_pane.panes():
            self._workspace_pane.forget(self._texture_list_pane)
        self._workspace_pane.pack(
            side="right", fill="y", padx=10, pady=8, before=self.status_label,
        )
        self._encyclopedia_window.pack(
            fill="both", expand=True, before=self.status_label,
        )
        self.workspace_title.set("Encyclopedia")
        self._update_workspace_nav_selection("Encyclopedia")
        self.status.set("Encyclopedia · browse entities and their associated textures")
        _schedule_owned_callback(self.root, 0, self._restore_entity_results_split)

    def _show_texture_workspace(self) -> None:
        self._game_overview_frame.pack_forget()
        self._workspace_overview.pack_forget()
        self._review_center_frame.pack_forget()
        encyclopedia = getattr(self, "_encyclopedia_window", None)
        if encyclopedia is not None:
            encyclopedia.pack_forget()
        self._encyclopedia_inspector_active = False
        workspace_panes = self._workspace_pane.panes()
        if str(self._texture_list_pane) not in workspace_panes:
            if workspace_panes:
                self._workspace_pane.insert(0, self._texture_list_pane, weight=3)
            else:
                self._workspace_pane.add(self._texture_list_pane, weight=3)
        self._universal_search_frame.pack_forget()
        if not self._texture_actions_frame.winfo_manager():
            before = (
                self._workspace_sidebar
                if self._workspace_sidebar.winfo_manager() else self.status_label
            )
            self._texture_actions_frame.pack(fill="x", before=before)
        searchbar, pane = self._texture_workspace_widgets
        pane.pack_forget()
        searchbar.pack(fill="x", before=self.status_label)
        pane.pack(side="top", fill="both", expand=True, padx=10, pady=8, after=searchbar)
        if self._texture_filters_visible:
            self._texture_filters_frame.pack(fill="x", before=pane)
        else:
            self._texture_filters_frame.pack_forget()
        title = "Gallery" if self.view_mode == "gallery" else "Textures"
        self.workspace_title.set(title)
        self._update_workspace_nav_selection(title)
        self.status.set(getattr(self, "_texture_workspace_status", "Texture gallery"))

    def _show_universal_search_workspace(self) -> None:
        self._game_overview_frame.pack_forget()
        self._workspace_overview.pack_forget()
        self._review_center_frame.pack_forget()
        encyclopedia = getattr(self, "_encyclopedia_window", None)
        if encyclopedia is not None:
            encyclopedia.pack_forget()
        self._encyclopedia_inspector_active = False
        self._texture_actions_frame.pack_forget()
        for widget in self._texture_workspace_widgets:
            widget.pack_forget()
        self._texture_filters_frame.pack_forget()
        self._universal_search_frame.pack(
            fill="both", expand=True, padx=10, pady=8, before=self.status_label,
        )

    def _encyclopedia_toggle_edit(self) -> None:
        self._encyclopedia_editing = not self._encyclopedia_editing
        if self._encyclopedia_editing:
            self._encyclopedia_fields.pack(fill="x", before=self._encyclopedia_navigation_frame)
            self._encyclopedia_organization.pack(
                fill="x", pady=(8, 0), before=self._encyclopedia_navigation_frame
            )
        else:
            self._encyclopedia_fields.pack_forget()
            self._encyclopedia_organization.pack_forget()
        self._encyclopedia_edit_button.configure(
            text="Done editing" if self._encyclopedia_editing else "Edit entity"
        )

    def _toggle_encyclopedia_results(self) -> None:
        panes = getattr(self, "_encyclopedia_panes", None)
        listing = getattr(self, "_encyclopedia_listing_frame", None)
        right = getattr(self, "_encyclopedia_detail_frame", None)
        if panes is None or listing is None or right is None:
            return
        listing_path = str(listing)
        if self._encyclopedia_results_visible and listing_path in panes.panes():
            if len(panes.panes()) > 1:
                try:
                    self._encyclopedia_results_width = max(180, int(panes.sashpos(0)))
                except (tk.TclError, ValueError):
                    pass
            panes.forget(listing)
            self._encyclopedia_results_visible = False
            self._encyclopedia_results_toggle_button.configure(text="Show results")
        else:
            if listing_path not in panes.panes():
                panes.insert(0, listing, weight=1)
            self._encyclopedia_results_visible = True
            self._encyclopedia_results_toggle_button.configure(text="Hide results")
            _schedule_owned_callback(self.root, 0, self._restore_entity_results_split)
        self._save_workspace_preferences()

    def _restore_entity_results_split(self) -> None:
        panes = getattr(self, "_encyclopedia_panes", None)
        listing = getattr(self, "_encyclopedia_listing_frame", None)
        if (
            panes is None or listing is None or not self._encyclopedia_results_visible
            or str(listing) not in panes.panes() or len(panes.panes()) < 2
        ):
            return
        available = panes.winfo_width()
        if available < 400 and panes.winfo_ismapped():
            _schedule_owned_callback(self.root, 50, self._restore_entity_results_split)
            return
        position = max(
            180, min(max(180, available - 360), self._encyclopedia_results_width),
        )
        try:
            panes.sashpos(0, position)
        except tk.TclError:
            return
        self._encyclopedia_results_split_initialized = True

    def _encyclopedia_results_configured(self, _event: Any = None) -> None:
        panes = getattr(self, "_encyclopedia_panes", None)
        if (
            self._encyclopedia_results_split_initialized
            or panes is None
            or not self._encyclopedia_results_visible
        ):
            return
        if panes.winfo_width() >= 400:
            self._restore_entity_results_split()

    def _encyclopedia_results_resized(self, _event: Any = None) -> None:
        panes = getattr(self, "_encyclopedia_panes", None)
        if (
            panes is None or not self._encyclopedia_results_visible
            or len(panes.panes()) < 2
        ):
            return
        try:
            self._encyclopedia_results_width = max(180, int(panes.sashpos(0)))
        except (tk.TclError, ValueError):
            return
        self._save_workspace_preferences()

    def _encyclopedia_update_breadcrumbs(self) -> None:
        database = self._active_sqlite_catalog()
        for child in self._encyclopedia_breadcrumbs.winfo_children():
            child.destroy()
        if database is None:
            return
        history = self._encyclopedia_navigation
        start = max(0, len(history) - 5)
        if history:
            ttk.Label(
                self._encyclopedia_breadcrumbs,
                text="Recently visited (not a hierarchy):",
                style="Hint.TLabel",
            ).pack(side="left", padx=(0, 5))
        for index in range(start, len(history)):
            entity = database.get_entity(history[index], include_relationships=False)
            if entity is not None:
                ttk.Button(
                    self._encyclopedia_breadcrumbs, text=entity["name"],
                    command=lambda position=index: self._encyclopedia_visit_history(position),
                ).pack(side="left", padx=(0, 3))

    def _encyclopedia_visit_history(self, index: int) -> None:
        entity_id = self._encyclopedia_navigation[index]
        if not self._encyclopedia_confirm_editor_changes():
            return
        query = (
            self._encyclopedia_navigation_queries[index]
            if index < len(self._encyclopedia_navigation_queries) else ""
        )
        del self._encyclopedia_navigation[index:]
        del self._encyclopedia_navigation_queries[index:]
        self._encyclopedia_search_var.set(query)
        self._encyclopedia_search(reset=True)
        self._encyclopedia_open_entity(
            entity_id, remember=False, confirm_editor_changes=False,
        )

    def _encyclopedia_window_destroyed(self, event: Any) -> None:
        if event.widget is getattr(self, "_encyclopedia_window", None):
            self._encyclopedia_window = None

    def _refresh_encyclopedia_release_choices(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None or not hasattr(self, "_encyclopedia_release_filter_picker"):
            return
        identity = self._encyclopedia_game_filter_ids.get(
            self._encyclopedia_game_filter.get()
        )
        releases = database.game_release_choices(identity)
        self._encyclopedia_release_filter_ids = {
            release["label"]: release["id"] for release in releases
        }
        values = ["All releases", *self._encyclopedia_release_filter_ids]
        current = self._encyclopedia_release_filter.get()
        self._encyclopedia_release_filter_picker["values"] = values
        self._encyclopedia_release_filter.set(
            current if current in values else "All releases"
        )

    def _encyclopedia_game_filter_changed(self, _event: Any = None) -> None:
        self._encyclopedia_release_filter.set("All releases")
        self._refresh_encyclopedia_release_choices()
        self._encyclopedia_search(reset=True)

    def _encyclopedia_search(self, *, reset: bool = False, page_delta: int = 0) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        if reset:
            self._encyclopedia_entity_offset = 0
        else:
            self._encyclopedia_entity_offset = max(
                0, self._encyclopedia_entity_offset + page_delta * 100
            )
        selected_type = self._encyclopedia_type_var.get()
        rows, total = database.search_entities(
            self._encyclopedia_search_var.get(),
            game_identity=self._encyclopedia_game_filter_ids.get(
                self._encyclopedia_game_filter.get()
            ),
            release_id=self._encyclopedia_release_filter_ids.get(
                self._encyclopedia_release_filter.get()
            ),
            entity_type=None if selected_type == "All types" else selected_type,
            category_id=self._encyclopedia_category_filter_ids.get(
                self._encyclopedia_category_filter.get()
            ),
            limit=100,
            offset=self._encyclopedia_entity_offset,
        )
        self._encyclopedia_entities = rows
        self._encyclopedia_results_count.set(
            f"{total:,} match{'es' if total != 1 else ''}"
        )
        self._encyclopedia_list.delete(0, "end")
        for entity in rows:
            self._encyclopedia_list.insert(
                "end",
                f"{entity['name']}  ·  {entity['entity_type']}  ·  "
                f"{entity['texture_count']} textures",
            )
        self._encyclopedia_entity_status.set(
            f"{self._encyclopedia_entity_offset + 1 if total else 0}–"
            f"{min(self._encyclopedia_entity_offset + len(rows), total)} of {total:,}"
        )
        self._encyclopedia_update_related_choices()

    def _encyclopedia_update_related_choices(self) -> None:
        if not hasattr(self, "_encyclopedia_related_picker"):
            return
        entities = [
            entity for entity in getattr(self, "_encyclopedia_entities", [])
            if entity["id"] != getattr(self, "_encyclopedia_entity_id", None)
        ]
        names = [entity["name"] for entity in entities]
        mapping = {
            (f"{entity['name']} [{entity['id']}]"
             if names.count(entity["name"]) > 1 else entity["name"]): entity["id"]
            for entity in entities
        }
        self._encyclopedia_related_ids = mapping
        self._encyclopedia_related_picker["values"] = list(mapping)
        if self._encyclopedia_related.get() not in mapping:
            self._encyclopedia_related.set("")

    def _encyclopedia_load_selected(self, _event: Any = None) -> None:
        selection = self._encyclopedia_list.curselection()
        if not selection:
            return
        self._encyclopedia_open_entity(self._encyclopedia_entities[selection[0]]["id"])

    def _encyclopedia_sync_entity_selection(self, entity_id: str | None) -> None:
        self._encyclopedia_list.selection_clear(0, "end")
        for index, entity in enumerate(self._encyclopedia_entities):
            if entity["id"] == entity_id:
                self._encyclopedia_list.selection_set(index)
                break

    def _encyclopedia_editor_state(self) -> tuple[str, ...]:
        return tuple(
            variable.get() for variable in (
                self._encyclopedia_name,
                self._encyclopedia_type,
                self._encyclopedia_description,
                self._encyclopedia_aliases,
                self._encyclopedia_game,
            )
        )

    def _encyclopedia_editor_dirty(self) -> bool:
        clean_state = getattr(self, "_encyclopedia_clean_editor_state", None)
        return clean_state is not None and self._encyclopedia_editor_state() != clean_state

    def _encyclopedia_confirm_editor_changes(self) -> bool:
        if not self._encyclopedia_editor_dirty():
            return True
        choice = messagebox.askyesnocancel(
            "Unsaved entity changes",
            "Save changes to this entity before navigating?",
            parent=self.root,
        )
        if choice is None:
            return False
        return self._encyclopedia_save() if choice else True

    def _encyclopedia_open_entity(
        self, entity_id: str, *, remember: bool = True,
        confirm_editor_changes: bool = True,
    ) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        entity = database.get_entity(entity_id, include_relationships=False)
        if entity is None:
            return
        previous = self._encyclopedia_entity_id
        if (
            previous != entity_id
            and getattr(self, "_encyclopedia_inspector_active", False)
            and not self._confirm_detail_draft()
        ):
            self._encyclopedia_sync_entity_selection(previous)
            return
        if confirm_editor_changes and not self._encyclopedia_confirm_editor_changes():
            self._encyclopedia_sync_entity_selection(previous)
            return
        previous_query = self._encyclopedia_search_var.get().strip()
        if remember and previous is not None and previous != entity_id:
            self._encyclopedia_navigation.append(previous)
            self._encyclopedia_navigation_queries.append(previous_query)
            del self._encyclopedia_navigation[:-100]
            del self._encyclopedia_navigation_queries[:-100]
        if remember:
            rows = getattr(self, "_encyclopedia_entities", [])
            if not any(row["id"] == entity_id for row in rows):
                self._encyclopedia_search_var.set(entity["name"])
                self._encyclopedia_search(reset=True)
                rows = getattr(self, "_encyclopedia_entities", [])
                if not any(row["id"] == entity_id for row in rows):
                    for variable in (
                        self._encyclopedia_game_filter,
                        self._encyclopedia_category_filter,
                        self._encyclopedia_type_var,
                        self._encyclopedia_release_filter,
                    ):
                        variable.set("")
                    self._encyclopedia_search(reset=True)
        self._encyclopedia_entity_id = entity["id"]
        self._encyclopedia_sync_entity_selection(entity["id"])
        self._encyclopedia_name.set(entity["name"])
        self._encyclopedia_type.set(entity["entity_type"])
        self._encyclopedia_type_label.configure(text="Existing entity type")
        self._encyclopedia_description.set(entity["description"])
        self._encyclopedia_aliases.set(", ".join(entity["aliases"]))
        self._encyclopedia_game.set("(Keep existing associations)")
        if len(entity["games"]) == 1:
            game = entity["games"][0]
            identity = ("serial", game["disc_serial"]) if game["disc_serial"] else (
                "name", game["title"]
            )
            label = next(
                (label for label, candidate in self._encyclopedia_game_choices
                 if candidate == identity),
                None,
            )
            if label:
                self._encyclopedia_game.set(label)
        category_names = ", ".join(item["name"] for item in entity["categories"])
        self._encyclopedia_summary.set(
            f"{entity['name']} · {entity['entity_type']}\n"
            f"{entity['description']}\nCategories: {category_names or 'none'}"
        )
        self._encyclopedia_entity_info.set(
            f"{entity['confirmation_status']} · Categories: {category_names or 'none'}"
        )
        self._encyclopedia_related_offset = 0
        self._encyclopedia_load_related()
        self._encyclopedia_update_related_choices()
        self._encyclopedia_context.set("All uses")
        self._encyclopedia_role_filter.set("All roles")
        self._encyclopedia_load_collection(reset=True)
        self._encyclopedia_update_breadcrumbs()
        self._encyclopedia_clean_editor_state = self._encyclopedia_editor_state()

    def export_selected_entity(self) -> None:
        database = self._active_sqlite_catalog()
        entity_id = getattr(self, "_encyclopedia_entity_id", None)
        parent = self.root
        if database is None or entity_id is None:
            messagebox.showinfo(
                "Select an entity",
                "Choose a saved encyclopedia entity before exporting.",
                parent=parent,
            )
            return
        entity = database.get_entity(entity_id, include_relationships=False)
        if entity is None:
            messagebox.showerror(
                "Entity unavailable", "The selected entity no longer exists.",
                parent=self.root,
            )
            return
        include_nested = messagebox.askyesno(
            "Include nested entities?",
            "Include nested entities and their directly associated texture metadata?",
            parent=parent,
        )
        include_related = messagebox.askyesno(
            "Include related entities?",
            "Include all related entities and their directly associated texture metadata?",
            parent=parent,
        )
        filename = filedialog.asksaveasfilename(
            title="Export entity contribution",
            initialfile=f"{entity['name']}.ps2tdb.json",
            defaultextension=".ps2tdb.json",
            filetypes=(("Portable contribution manifest", "*.ps2tdb.json"),
                       ("All files", "*.*")),
            parent=parent,
        )
        if not filename:
            return
        try:
            database.export_manifest(
                filename,
                entity_ids=(entity_id,),
                include_nested_entities=include_nested,
                include_related_entities=include_related,
            )
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror(
                "Could not export entity contribution", str(error),
                parent=parent,
            )
            return
        messagebox.showinfo(
            "Entity contribution exported",
            "Exported metadata only; local paths and image files are not included.",
            parent=parent,
        )

    def _save_monitored_directories(self) -> None:
        save_directories(self._monitor_config_file, self._directory_monitor.directories)
        self._directory_monitor.set_directories(self._directory_monitor.directories)

    def _take_monitor_review(self) -> str | None:
        while self._monitor_pending_reviews:
            filename = self._monitor_pending_reviews.popleft()
            if Path(filename).is_file():
                self._monitor_pending_review = (
                    self._monitor_pending_reviews[0]
                    if self._monitor_pending_reviews else None
                )
                return filename
        self._monitor_pending_review = None
        return None

    def open_monitoring_workspace(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showerror(
                "Monitoring unavailable",
                "Live monitoring requires the SQLite working catalog.",
                parent=self.root,
            )
            return
        existing = self._monitor_workspace
        if existing and existing.get("dialog") is not None:
            try:
                if existing["dialog"].winfo_exists():
                    existing["dialog"].deiconify()
                    existing["dialog"].lift()
                    return
            except tk.TclError:
                pass

        dialog = tk.Toplevel(self.root)
        dialog.title("Live PCSX2 texture monitoring")
        dialog.geometry("1050x650")
        dialog.minsize(820, 500)
        dialog.transient(self.root)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(2, weight=1)
        state: dict[str, Any] = {
            "dialog": dialog, "directories": None, "events": None,
            "status": None, "selected_events": {},
        }
        self._monitor_workspace = state

        header = ttk.Frame(dialog, padding=10)
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(
            header,
            text=(
                "Local, read-only directory polling. Files are never changed; "
                "stable arrivals use the existing recognition and review pipeline."
            ),
            wraplength=900, justify="left",
        ).grid(row=0, column=0, sticky="w")
        status = ttk.Label(header, text="Stopped")
        status.grid(row=1, column=0, sticky="w", pady=(6, 0))
        state["status"] = status

        directory_frame = ttk.LabelFrame(
            dialog, text="Monitored local directories and explicit release associations",
            padding=8,
        )
        directory_frame.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 8))
        directory_frame.columnconfigure(0, weight=1)
        directories = ttk.Treeview(
            directory_frame, columns=("release", "kind", "root"),
            show="headings", height=4, selectmode="extended",
        )
        for column, title, width in (
            ("release", "Game / release", 300),
            ("kind", "Directory content", 130),
            ("root", "Local directory", 540),
        ):
            directories.heading(column, text=title)
            directories.column(column, width=width, minwidth=100, stretch=column == "root")
        directories.grid(row=0, column=0, sticky="ew")
        self._bind_copy_menu(directories)
        state["directories"] = directories
        directory_buttons = ttk.Frame(directory_frame)
        directory_buttons.grid(row=1, column=0, sticky="w", pady=(6, 0))

        events_frame = ttk.LabelFrame(
            dialog, text="Recent discovered, changed, renamed, and missing files",
            padding=8,
        )
        events_frame.grid(row=2, column=0, sticky="nsew", padx=10, pady=(0, 8))
        events_frame.rowconfigure(0, weight=1)
        events_frame.columnconfigure(0, weight=1)
        events = ttk.Treeview(
            events_frame, columns=("time", "event", "release", "path"),
            show="headings", height=10, selectmode="browse",
        )
        for column, title, width in (
            ("time", "Detected", 135), ("event", "Activity", 130),
            ("release", "Game / release", 250), ("path", "Local file", 520),
        ):
            events.heading(column, text=title)
            events.column(column, width=width, minwidth=80, stretch=column == "path")
        events.grid(row=0, column=0, sticky="nsew")
        self._bind_copy_menu(events)
        event_scroll = ttk.Scrollbar(events_frame, orient="vertical", command=events.yview)
        events.configure(yscrollcommand=event_scroll.set)
        event_scroll.grid(row=0, column=1, sticky="ns")
        state["events"] = events
        state["selected_events"] = {}
        events.bind("<Double-1>", lambda _event: self._open_monitored_event(events))

        controls = ttk.Frame(dialog, padding=(10, 0, 10, 10))
        controls.grid(row=3, column=0, sticky="ew")
        controls.columnconfigure(0, weight=1)
        auto_fingerprint = tk.BooleanVar(value=False)
        fingerprint_limit = tk.StringVar(value="20")
        state["auto_fingerprint"] = auto_fingerprint
        state["fingerprint_limit"] = fingerprint_limit
        ttk.Label(
            controls,
            text=(
                "Coverage is based on locally available versions and documented targets, "
                "not proof that PCSX2 loaded a replacement."
            ),
            wraplength=820, justify="left",
        ).grid(row=0, column=0, sticky="w")
        buttons = ttk.Frame(controls)
        buttons.grid(row=1, column=0, sticky="w", pady=(7, 0))

        def refresh_directories() -> None:
            for child in directories.get_children():
                directories.delete(child)
            for item in self._directory_monitor.directories:
                release = " · ".join(
                    part for part in (
                        item.game_title, item.game_serial, item.region,
                        f"Rev {item.revision}" if item.revision else "",
                    ) if part
                )
                directories.insert(
                    "", "end", iid=item.root,
                    values=(release or "(unassociated)", item.classification, item.root),
                )

        def add_directory() -> None:
            add_dialog = tk.Toplevel(dialog)
            add_dialog.title("Add monitored directory")
            add_dialog.transient(dialog)
            add_dialog.resizable(False, False)
            add_dialog.columnconfigure(1, weight=1)
            releases = database.game_release_choices()
            if not releases:
                messagebox.showerror(
                    "No game releases",
                    "Import or catalog a game release before associating a monitored directory.",
                    parent=dialog,
                )
                add_dialog.destroy()
                return
            release_labels = [row["label"] for row in releases]
            release_map = {row["label"]: row for row in releases}
            root_var = tk.StringVar()
            release_var = tk.StringVar(value=release_labels[0])
            kind_var = tk.StringVar(value="Original dump")
            ttk.Label(add_dialog, text="Directory").grid(
                row=0, column=0, sticky="w", padx=10, pady=8,
            )
            ttk.Entry(add_dialog, textvariable=root_var, width=68).grid(
                row=0, column=1, sticky="ew", padx=6, pady=8,
            )

            def choose_monitor_root() -> None:
                selected_path = filedialog.askdirectory(parent=add_dialog)
                if not selected_path:
                    return
                root_var.set(selected_path)
                detected_serial = extract_serial(selected_path)
                matching_releases = [
                    row for row in releases
                    if detected_serial
                    and row["disc_serial"].casefold() == detected_serial.casefold()
                ]
                if len(matching_releases) == 1:
                    release_var.set(matching_releases[0]["label"])
                detected_kind = classify_folder(
                    selected_path, getattr(self, "_folder_classification_rules", ())
                )
                if detected_kind == "replacement":
                    kind_var.set("Replacement")
                elif detected_kind == "dump":
                    kind_var.set("Original dump")

            ttk.Button(
                add_dialog, text="Browse…",
                command=choose_monitor_root,
            ).grid(row=0, column=2, padx=(0, 10), pady=8)
            ttk.Label(add_dialog, text="Explicit game / release").grid(
                row=1, column=0, sticky="w", padx=10, pady=6,
            )
            ttk.Combobox(
                add_dialog, textvariable=release_var, values=release_labels,
                state="readonly", width=68,
            ).grid(row=1, column=1, columnspan=2, sticky="ew", padx=6, pady=6)
            ttk.Label(add_dialog, text="Directory role").grid(
                row=2, column=0, sticky="w", padx=10, pady=6,
            )
            ttk.Combobox(
                add_dialog, textvariable=kind_var,
                values=("Original dump", "Replacement"), state="readonly", width=20,
            ).grid(row=2, column=1, sticky="w", padx=6, pady=6)

            def commit_directory() -> None:
                selected = release_map.get(release_var.get())
                path = Path(root_var.get().strip()).expanduser()
                if (
                    selected is None or not root_var.get().strip()
                    or not path.is_dir() or path.is_symlink()
                ):
                    messagebox.showerror(
                        "Directory and release required",
                        "Choose an existing, non-symlink directory and an explicit game release.",
                        parent=add_dialog,
                    )
                    return
                try:
                    item = MonitoredDirectory(
                        root=str(path), game_id=selected["id"],
                        game_title=selected["title"],
                        game_serial=selected["disc_serial"],
                        executable_crc=selected["executable_crc"],
                        region=selected["region"], revision=selected["revision"],
                        classification=(
                            "replacement" if kind_var.get() == "Replacement" else "dump"
                        ),
                    ).normalized()
                    current = list(self._directory_monitor.directories)
                    if any(existing.root == item.root for existing in current):
                        raise ValueError("That directory is already monitored.")
                    current.append(item)
                    self._directory_monitor.set_directories(current)
                    self._save_monitored_directories()
                except (OSError, ValueError) as error:
                    messagebox.showerror("Could not add directory", str(error), parent=add_dialog)
                    return
                refresh_directories()
                add_dialog.destroy()

            ttk.Button(add_dialog, text="Add directory", command=commit_directory).grid(
                row=3, column=2, sticky="e", padx=10, pady=10,
            )

        def remove_directories() -> None:
            roots = set(directories.selection())
            if not roots:
                return
            remaining = [
                item for item in self._directory_monitor.directories if item.root not in roots
            ]
            self._directory_monitor.set_directories(remaining)
            try:
                self._save_monitored_directories()
            except (OSError, ValueError) as error:
                messagebox.showerror("Could not save monitored directories", str(error), parent=dialog)
            refresh_directories()

        def start_monitoring() -> None:
            if not self._directory_monitor.directories:
                messagebox.showerror(
                    "No monitored directories",
                    "Add at least one local directory with an explicit game release.",
                    parent=dialog,
                )
                return
            self._directory_monitor.start()
            self._schedule_monitor_poll()

        def pause_monitoring() -> None:
            self._directory_monitor.pause()

        def resume_monitoring() -> None:
            self._directory_monitor.resume()
            self._schedule_monitor_poll()

        def stop_monitoring() -> None:
            try:
                self._directory_monitor.stop()
            except TimeoutError as error:
                messagebox.showerror("Could not stop monitoring", str(error), parent=dialog)

        def open_review() -> None:
            filename = self._take_monitor_review()
            if filename:
                self._show_scan_review_dialog(filename)
            else:
                messagebox.showinfo(
                    "No pending review",
                    "No newly discovered or uncertain monitored files are waiting for review.",
                    parent=dialog,
                )

        ttk.Button(directory_buttons, text="Add directory…", command=add_directory).pack(
            side="left",
        )
        ttk.Button(directory_buttons, text="Remove selected", command=remove_directories).pack(
            side="left", padx=6,
        )
        ttk.Button(buttons, text="Start", command=start_monitoring).pack(side="left")
        ttk.Button(buttons, text="Pause", command=pause_monitoring).pack(side="left", padx=5)
        ttk.Button(buttons, text="Resume", command=resume_monitoring).pack(side="left")
        ttk.Button(buttons, text="Stop", command=stop_monitoring).pack(side="left", padx=5)
        ttk.Button(
            buttons, text="Reconcile now", command=self._directory_monitor.reconcile,
        ).pack(side="left")
        ttk.Button(buttons, text="Open review queue", command=open_review).pack(
            side="left", padx=5,
        )
        ttk.Button(buttons, text="Replacement coverage…", command=self.open_texture_coverage).pack(
            side="left",
        )
        ttk.Checkbutton(
            controls, text="Auto-generate fingerprints for newly recognized targets",
            variable=auto_fingerprint,
        ).grid(row=2, column=0, sticky="w", pady=(7, 0))
        ttk.Label(controls, text="Maximum targets per batch:").grid(
            row=3, column=0, sticky="w",
        )
        ttk.Spinbox(
            controls, from_=1, to=100, width=5, textvariable=fingerprint_limit,
        ).grid(row=3, column=0, sticky="w", padx=(170, 0))
        ttk.Button(
            controls, text="Cancel fingerprint generation",
            command=self._monitor_fingerprint_cancel.set,
        ).grid(row=3, column=0, sticky="w", padx=(240, 0))

        def close_workspace() -> None:
            state["dialog"] = None
            dialog.destroy()
            if self._directory_monitor.running:
                self._schedule_monitor_poll()

        dialog.protocol("WM_DELETE_WINDOW", close_workspace)
        refresh_directories()
        if self._monitor_settings_error:
            status.configure(text=f"Settings warning: {self._monitor_settings_error}")
        self._schedule_monitor_poll()

    def _schedule_monitor_poll(self) -> None:
        if self._monitor_poll_after is None:
            self._monitor_poll_after = _schedule_owned_callback(
                self.root, 200, self._poll_monitor_workspace
            )

    def _poll_monitor_workspace(self) -> None:
        if self._monitor_poll_after is not None:
            try:
                self.root.after_cancel(self._monitor_poll_after)
            except tk.TclError:
                pass
        self._monitor_poll_after = None
        state = self._monitor_workspace
        while len(self._monitor_pending_events) < self._monitor_pending_events.maxlen:
            try:
                event = self._directory_monitor.events.get_nowait()
            except queue.Empty:
                break
            self._monitor_activity.append((event, "Pending recognition"))
            self._monitor_pending_events.append(event)
            if event.kind == "created":
                self._monitor_counts["created"] += 1
            elif event.kind in ("modified", "renamed"):
                self._monitor_counts["changed"] += 1
            elif event.kind == "removed":
                self._monitor_counts["missing"] += 1

        if not self._monitor_capture_active and self._monitor_pending_events and not self._scan_active:
            batch: list[MonitorEvent] = []
            while self._monitor_pending_events and len(batch) < 32:
                batch.append(self._monitor_pending_events.popleft())
            self._monitor_capture_active = True
            self._monitor_capture_cancel.clear()

            def capture() -> None:
                spool = tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
                errors: list[str] = []
                scanned_events = []
                for event in batch:
                    if self._monitor_capture_cancel.is_set():
                        break
                    if event.kind == "removed":
                        continue
                    try:
                        game = event.game_serial or event.game_title
                        entry = TextureCatalog.scan_path_entry(
                            event.path, event.root, game,
                            source_kind=event.classification,
                        )
                        if not entry.get("scan_identity_conflict"):
                            entry.update({
                                "game": event.game_title or entry["game"],
                                "game_serial": event.game_serial or entry["game_serial"],
                                "executable_crc": event.executable_crc,
                                "region": event.region, "revision": event.revision,
                            })
                        spool.write(json.dumps(entry, ensure_ascii=False) + "\n")
                        scanned_events.append(event)
                    except (OSError, ValueError) as error:
                        errors.append(f"{event.path}: {error}")
                        if "still being written" in str(error):
                            self._directory_monitor.retry(event)
                if self._monitor_capture_cancel.is_set():
                    spool.close()
                    self._monitor_capture_active = False
                    return
                spool.seek(0)
                self._monitor_capture_results.put((spool, scanned_events, errors))

            self._monitor_capture_thread = threading.Thread(
                target=capture, name="pcsx2-monitor-recognition", daemon=True,
            )
            self._monitor_capture_thread.start()

        try:
            spool, scanned_events, errors = self._monitor_capture_results.get_nowait()
        except queue.Empty:
            spool = None
            scanned_events = []
            errors = []
        if spool is not None:
            self._monitor_capture_active = False
            for error in errors:
                self._monitor_error_status = error
                self.status.set(f"Monitoring read warning: {error}")
            if scanned_events and not self._scan_active:
                self._monitor_import_batch = scanned_events
                self._scan_active = True
                self._scan_phase = "scanning"
                self._scan_cancel_event = threading.Event()
                self._scan_integration_results = queue.Queue()
                self._scan_integration_progress = queue.Queue(maxsize=1)
                self._start_scan_integration(spool, len(errors), quiet=True)
                _schedule_owned_callback(self.root, 100, self._poll_scan_result)
            else:
                spool.close()

        fingerprint_progress = None
        while True:
            try:
                fingerprint_progress = self._monitor_fingerprint_progress.get_nowait()
            except queue.Empty:
                break
        if fingerprint_progress is not None:
            processed, fingerprinted, skipped = fingerprint_progress
            self._monitor_fingerprint_status = (
                f"processing {processed}, generated {fingerprinted}, skipped {skipped}"
            )
        try:
            fingerprint_result, fingerprint_error = self._monitor_fingerprint_result.get_nowait()
        except queue.Empty:
            fingerprint_result = fingerprint_error = None
        else:
            self._monitor_fingerprint_active = False
            if fingerprint_error:
                self._monitor_fingerprint_status = f"error: {fingerprint_error}"
            else:
                self._monitor_fingerprint_status = (
                    "canceled" if fingerprint_result.get("cancelled")
                    else f"complete · {fingerprint_result.get('fingerprinted', 0)} generated"
                )

        if state and state.get("dialog") is not None:
            try:
                dialog = state["dialog"]
                if dialog.winfo_exists():
                    directories = state["directories"]
                    if directories is not None:
                        current_roots = {
                            self._directory_monitor.directories[index].root
                            for index in range(len(self._directory_monitor.directories))
                        }
                        shown_roots = set(directories.get_children())
                        if current_roots != shown_roots:
                            for child in shown_roots:
                                directories.delete(child)
                            for item in self._directory_monitor.directories:
                                release = " · ".join(
                                    part for part in (
                                        item.game_title, item.game_serial, item.region,
                                        f"Rev {item.revision}" if item.revision else "",
                                    ) if part
                                )
                                directories.insert(
                                    "", "end", iid=item.root,
                                    values=(release, item.classification, item.root),
                                )
                    event_table = state["events"]
                    for child in event_table.get_children():
                        event_table.delete(child)
                    state["selected_events"] = {}
                    activity = list(self._monitor_activity)[-100:]
                    for index, (event, outcome) in enumerate(reversed(activity)):
                        event_table.insert(
                            "", "end", iid=str(index),
                            values=(
                                time.strftime("%H:%M:%S", time.localtime(event.detected_at)),
                                f"{event.kind.title()} · {outcome}",
                                f"{event.game_title} {event.game_serial}".strip(),
                                event.path,
                            ),
                        )
                        state["selected_events"][str(index)] = event
                    if self._directory_monitor.running:
                        monitor_status = "Paused" if self._directory_monitor.paused else "Monitoring"
                    else:
                        monitor_status = "Stopped"
                    state["status"].configure(
                        text=(
                            f"{monitor_status} · {len(self._directory_monitor.directories)} directories · "
                            f"queue {self._directory_monitor.events.qsize()}/"
                            f"{self._directory_monitor.events.maxsize} · "
                            f"missed/retried {self._directory_monitor.dropped_events} · "
                            f"new {self._monitor_counts['created']} · "
                            f"recognized {self._monitor_counts['recognized']} · "
                            f"undocumented {self._monitor_counts['undocumented']} · "
                            f"ambiguous {self._monitor_counts['ambiguous']} · "
                            f"changed {self._monitor_counts['changed']} · "
                            f"missing {self._monitor_counts['missing']} · "
                            f"pending {len(self._monitor_pending_events) + int(self._monitor_capture_active)} · "
                            f"reviews pending {len(self._monitor_pending_reviews)}"
                            + (
                                f" · error: {self._directory_monitor.last_error}"
                                if self._directory_monitor.last_error else ""
                            )
                            + (
                                f" · file warning: {self._monitor_error_status}"
                                if self._monitor_error_status else ""
                            )
                            + (
                                f" · fingerprints: {self._monitor_fingerprint_status}"
                                if self._monitor_fingerprint_status else ""
                            )
                        )
                    )
            except tk.TclError:
                state["dialog"] = None

        if (
            self._directory_monitor.running or self._monitor_pending_events
            or self._monitor_capture_active or not self._monitor_capture_results.empty()
            or self._monitor_fingerprint_active
        ):
            self._schedule_monitor_poll()

    def _open_monitored_event(self, table: Any) -> None:
        state = self._monitor_workspace or {}
        selection = table.selection()
        event = state.get("selected_events", {}).get(selection[0]) if selection else None
        if event is None:
            return
        database = self._active_sqlite_catalog()
        if database is None:
            return
        row = database.connection.execute(
            """SELECT texture_id FROM texture_file_versions
               WHERE local_path=? ORDER BY available DESC,id LIMIT 1""",
            (event.path,),
        ).fetchone()
        if row is not None:
            self.search_var.set("")
            if hasattr(self, "game_filter"):
                self.game_filter.set("All games")
            self.refresh()
            self._set_current_main_selection((row["texture_id"],))
            self.on_select()
            return
        if self._monitor_pending_review:
            filename = self._take_monitor_review()
            if filename:
                self._show_scan_review_dialog(filename)

    def open_texture_coverage(self, *, release_id: str | None = None) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showerror(
                "Coverage unavailable",
                "Replacement coverage requires the SQLite catalog.",
                parent=self.root,
            )
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Replacement target coverage")
        dialog.geometry("1120x680")
        dialog.minsize(860, 520)
        dialog.transient(self.root)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(2, weight=1)

        summary_text = tk.StringVar()
        game_choices = database.game_choices()
        game_labels = ["All games", *(label for label, _identity in game_choices)]
        game_map = {label: identity for label, identity in game_choices}
        scoped_release_id = release_id
        game_var = tk.StringVar(value="All games")
        if release_id:
            release = database.connection.execute(
                "SELECT title,disc_serial FROM games WHERE id=?", (release_id,)
            ).fetchone()
            if release is not None:
                identity = (
                    ("serial", release["disc_serial"]) if release["disc_serial"]
                    else ("name", release["title"])
                )
                game_var.set(next(
                    (label for label, value in game_choices if value == identity),
                    "All games",
                ))
        search_var = tk.StringVar()
        filter_kind = tk.StringVar(value="All classifications")
        value_var = tk.StringVar()
        missing_only = tk.BooleanVar(value=False)
        page = {
            "offset": 0, "total": 0, "records": [], "generation": 0,
            "query_pending": False, "query_results": queue.Queue(maxsize=1),
            "poll_after": None, "closed": False, "connection": None,
            "thread": None, "filename": database.filename,
        }
        self._coverage_queries.append(page)
        row_ids: dict[str, str] = {}
        header = ttk.Frame(dialog, padding=10)
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(5, weight=1)
        ttk.Label(header, text="Game").grid(row=0, column=0, sticky="w")
        game_picker = ttk.Combobox(
            header, textvariable=game_var, values=game_labels,
            state="readonly", width=28,
        )
        game_picker.grid(row=0, column=1, padx=6)
        ttk.Label(header, text="Search").grid(row=0, column=2, sticky="w")
        ttk.Entry(header, textvariable=search_var, width=24).grid(row=0, column=3, padx=6)
        filter_picker = ttk.Combobox(
            header, textvariable=filter_kind, state="readonly", width=21,
            values=(
                "All classifications", "Entity", "Category", "Role",
                "Usage context", "Virtual folder", "Tag",
            ),
        )
        filter_picker.grid(row=0, column=4, padx=6)
        value_picker = ttk.Combobox(header, textvariable=value_var, state="readonly", width=24)
        value_picker.grid(row=0, column=5, sticky="ew", padx=6)
        ttk.Checkbutton(
            header, text="Missing replacements only", variable=missing_only,
        ).grid(row=0, column=6, padx=6)
        ttk.Button(header, text="Apply", command=lambda: refresh_page(reset=True)).grid(
            row=0, column=7,
        )

        summary = ttk.Label(
            dialog, textvariable=summary_text, padding=(10, 0, 10, 8),
            wraplength=1080, justify="left",
        )
        summary.grid(row=1, column=0, sticky="ew")
        table_frame = ttk.Frame(dialog, padding=(10, 0, 10, 8))
        table_frame.grid(row=2, column=0, sticky="nsew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        table = ttk.Treeview(
            table_frame,
            columns=(
                "game", "target", "original", "replacement", "versions",
                "documentation", "associations",
            ),
            show="headings", selectmode="extended",
        )
        for column, title, width in (
            ("game", "Game / release", 250), ("target", "Replacement target", 260),
            ("original", "Originals", 90), ("replacement", "Replacements", 105),
            ("versions", "Missing versions", 110), ("documentation", "Documentation", 130),
            ("associations", "Entity usage associations", 260),
        ):
            table.heading(column, text=title)
            table.column(column, width=width, minwidth=70, stretch=column == "target")
        table.grid(row=0, column=0, sticky="nsew")
        self._bind_copy_menu(table)
        table_scroll = ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
        table.configure(yscrollcommand=table_scroll.set)
        table_scroll.grid(row=0, column=1, sticky="ns")
        footer = ttk.Frame(dialog, padding=(10, 0, 10, 10))
        footer.grid(row=3, column=0, sticky="ew")
        footer.columnconfigure(1, weight=1)
        page_label = ttk.Label(footer, text="")
        page_label.grid(row=0, column=1)

        def selected_filters() -> dict[str, Any]:
            filters: dict[str, Any] = {
                "query": search_var.get().strip(),
                "missing_replacement": missing_only.get(),
            }
            if game_var.get() != "All games":
                filters["game_identity"] = game_map[game_var.get()]
            if scoped_release_id:
                filters["release_id"] = scoped_release_id
            kind = filter_kind.get()
            value = value_var.get()
            if kind == "Entity" and value:
                filters["entity_id"] = value_map.get(value, "")
            elif kind == "Category" and value:
                filters["category_id"] = value_map.get(value, "")
            elif kind == "Role" and value:
                filters["role"] = value
            elif kind == "Usage context" and value:
                filters["usage_context"] = value
            elif kind == "Virtual folder" and value:
                filters["virtual_folder"] = value
            elif kind == "Tag" and value:
                filters["tag"] = value
            return filters

        def clear_release_scope(_event: Any = None) -> None:
            nonlocal scoped_release_id
            scoped_release_id = None

        game_picker.bind("<<ComboboxSelected>>", clear_release_scope)

        value_map: dict[str, str] = {}

        def refresh_filter_values(*_args: Any) -> None:
            kind = filter_kind.get()
            values: list[str] = []
            value_map.clear()
            if kind == "Entity":
                rows, _count = database.search_entities("", limit=250)
                for row in rows:
                    label = f"{row['name']} [{row['id'][:8]}]"
                    values.append(label)
                    value_map[label] = row["id"]
            elif kind == "Category":
                for row in database.categories():
                    label = f"{row['name']} [{row['id'][:8]}]"
                    values.append(label)
                    value_map[label] = row["id"]
            elif kind == "Role":
                values = [
                    row["name"] for row in database.connection.execute(
                        "SELECT name FROM texture_roles ORDER BY name COLLATE NOCASE LIMIT 500"
                    )
                ]
            elif kind == "Usage context":
                values = [
                    row["usage_context"] for row in database.connection.execute(
                        """SELECT DISTINCT usage_context FROM texture_entity_associations
                           WHERE usage_context!='' ORDER BY usage_context COLLATE NOCASE LIMIT 500"""
                    )
                ]
            elif kind == "Virtual folder":
                values = database.folders()[:500]
            elif kind == "Tag":
                values = [
                    row["value"] for row in database.connection.execute(
                        """SELECT DISTINCT j.value FROM textures t,json_each(t.tags_json) j
                           WHERE j.type='text' ORDER BY j.value COLLATE NOCASE LIMIT 500"""
                    )
                ]
            value_picker.configure(values=values)
            value_var.set("")
            value_picker.configure(
                state="readonly" if values else "disabled",
            )

        def display_summary(metrics: dict[str, int]) -> None:
            summary_text.set(
                f"{metrics['targets_with_replacements']} of {metrics['target_count']} "
                f"known target identities have locally available replacement images · "
                f"{metrics['known_original_targets']} targets have local original-dump history, "
                f"{metrics['available_original_targets']} have available originals · "
                f"{metrics['targets_without_replacements']} lack available replacements · "
                f"{metrics['replacements_without_original_target']} replacement targets lack "
                f"a recognized original · {metrics['targets_with_multiple_replacements']} "
                f"have multiple replacement versions · {metrics['documented_targets']} "
                f"documented / {metrics['undocumented_targets']} undocumented. "
                "These counts cover known catalog targets, not every texture in a game; "
                "a file existing here does not prove PCSX2 loaded it."
            )

        def schedule_coverage_poll() -> None:
            if not page["closed"] and page["poll_after"] is None:
                page["poll_after"] = _schedule_owned_callback(self.root, 100, poll_coverage)

        def poll_coverage() -> None:
            page["poll_after"] = None
            try:
                generation, records, total, metrics, error = (
                    page["query_results"].get_nowait()
                )
            except queue.Empty:
                generation = None
            if generation is not None and generation == page["generation"]:
                page["query_pending"] = False
                if error is not None:
                    summary_text.set(f"Coverage query unavailable: {error}")
                    return
                page["records"], page["total"] = records, total
                row_ids.clear()
                for child in table.get_children():
                    table.delete(child)
                for index, record in enumerate(records):
                    iid = str(index)
                    table.insert(
                        "", "end", iid=iid,
                        values=(
                            f"{record['game']} · {record['game_serial']} · "
                            f"{record['region']} · {record['revision']}",
                            f"{record['pcsx2_identifier']} · {record['pcsx2_filename']}",
                            f"{record['available_original_version_count']} available / "
                            f"{record['original_version_count']} known",
                            f"{record['available_replacement_version_count']} available / "
                            f"{record['replacement_version_count']} known",
                            record["missing_version_count"],
                            "Documented" if record["documented"] else "Needs review",
                            record.get("usage_associations") or "",
                        ),
                    )
                    row_ids[iid] = record["texture_id"]
                page_label.configure(
                    text=f"Page {page['offset'] // 100 + 1} of "
                    f"{max(1, (total + 99) // 100)} · {total} targets"
                )
                display_summary(metrics)
            if page["query_pending"] and not page["closed"]:
                schedule_coverage_poll()

        def refresh_page(reset: bool = False) -> None:
            if reset:
                page["offset"] = 0
            page["generation"] += 1
            generation = page["generation"]
            page["query_pending"] = True
            filters = selected_filters()
            offset = page["offset"]
            summary_text.set("Calculating paginated coverage in the background…")

            def worker() -> None:
                try:
                    with SQLiteCatalog(database.filename) as worker_catalog:
                        page["connection"] = worker_catalog.connection
                        if page["closed"]:
                            raise InterruptedError("Coverage query was cancelled.")
                        records, total = worker_catalog.coverage_page(
                            limit=100, offset=offset, **filters,
                        )
                        metrics = worker_catalog.coverage_summary(**filters)
                    outcome = (generation, records, total, metrics, None)
                except Exception as error:
                    outcome = (generation, [], 0, {}, error)
                finally:
                    page["connection"] = None
                    if page in self._sqlite_background_tasks:
                        self._sqlite_background_tasks.remove(page)
                if not page["closed"]:
                    try:
                        page["query_results"].put_nowait(outcome)
                    except queue.Full:
                        try:
                            page["query_results"].get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            page["query_results"].put_nowait(outcome)
                        except queue.Full:
                            pass

            thread = threading.Thread(
                target=worker, name="texture-coverage-query", daemon=True,
            )
            page["thread"] = thread
            self._sqlite_background_tasks.append(page)
            thread.start()
            schedule_coverage_poll()

        def change_page(delta: int) -> None:
            next_offset = page["offset"] + delta * 100
            if next_offset < 0 or next_offset >= page["total"]:
                return
            page["offset"] = next_offset
            refresh_page()

        def open_selected() -> None:
            selection = table.selection()
            texture_id = row_ids.get(selection[0]) if selection else None
            if not texture_id:
                return
            if hasattr(self, "game_filter"):
                self.game_filter.set("All games")
            if hasattr(self, "folder_filter"):
                self.folder_filter.set("All folders")
            self.search_var.set("")
            self.refresh()
            self._set_current_main_selection((texture_id,))
            self.on_select()

        ttk.Button(footer, text="← Previous", command=lambda: change_page(-1)).grid(
            row=0, column=0, sticky="w",
        )
        ttk.Button(footer, text="Next →", command=lambda: change_page(1)).grid(
            row=0, column=2, sticky="e",
        )
        ttk.Button(footer, text="Open documentation", command=open_selected).grid(
            row=1, column=0, sticky="w", pady=(7, 0),
        )
        ttk.Button(
            footer, text="Export metadata report…",
            command=lambda: self._export_texture_coverage(database, selected_filters(), dialog),
        ).grid(row=1, column=1, sticky="w", pady=(7, 0))
        ttk.Button(
            footer, text="Export selected targets…",
            command=lambda: self._export_texture_coverage(
                database, selected_filters(), dialog,
                selected_records=[
                    record for record in page["records"]
                    if record["texture_id"] in {
                        row_ids.get(iid) for iid in table.selection()
                    }
                ],
            ),
        ).grid(row=2, column=0, sticky="w", pady=(7, 0))
        ttk.Button(
            footer, text="Open missing-replacement gallery",
            command=lambda: self._open_missing_replacement_gallery(
                database, selected_filters(), dialog,
            ),
        ).grid(row=1, column=2, sticky="e", pady=(7, 0))
        filter_picker.bind("<<ComboboxSelected>>", refresh_filter_values)
        game_picker.bind("<<ComboboxSelected>>", lambda _event: refresh_page(reset=True))
        _trace_owned_variable(dialog, search_var, "write", lambda *_args: None)
        def close_coverage() -> None:
            page["closed"] = True
            connection = page.get("connection")
            if connection is not None:
                try:
                    connection.interrupt()
                except sqlite3.Error:
                    pass
            if page in self._coverage_queries:
                self._coverage_queries.remove(page)
            if page["poll_after"] is not None:
                try:
                    self.root.after_cancel(page["poll_after"])
                except tk.TclError:
                    pass
            dialog.destroy()

        dialog.protocol("WM_DELETE_WINDOW", close_coverage)
        refresh_filter_values()
        refresh_page(reset=True)

    def _export_texture_coverage(
        self, database: SQLiteCatalog, filters: dict[str, Any], parent: Any,
        *, selected_records: list[dict[str, Any]] | None = None,
    ) -> None:
        filename = filedialog.asksaveasfilename(
            parent=parent, title="Export metadata-only coverage report",
            defaultextension=".json", filetypes=(("JSON report", "*.json"),),
        )
        if not filename:
            return
        if selected_records is None:
            export_state: dict[str, Any] = {
                "after": None, "closed": False, "result": queue.Queue(maxsize=1),
                "connection": None, "thread": None, "filename": database.filename,
            }
            self._coverage_exports.append(export_state)
            self.status.set("Preparing metadata-only coverage export…")

            def export_worker() -> None:
                catalog: SQLiteCatalog | None = None
                temporary_path: str | None = None
                try:
                    catalog = SQLiteCatalog(database.filename, enable_fts=False)
                    export_state["connection"] = catalog.connection
                    if export_state["closed"]:
                        raise InterruptedError("Coverage export was cancelled.")
                    metrics = catalog.coverage_summary(**filters)
                    rows, total = catalog.coverage_page(
                        limit=500, offset=0, **filters,
                    )
                    destination = Path(filename)
                    descriptor, temporary_path = tempfile.mkstemp(
                        prefix=f".{destination.name}.",
                        suffix=".tmp",
                        dir=destination.parent,
                    )
                    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                        stream.write('{"format":')
                        json.dump("ps2-texture-target-coverage-v1", stream)
                        stream.write(',"scope_note":')
                        json.dump(
                            "Known catalog replacement targets only; this is not "
                            "full-game coverage and does not indicate that PCSX2 "
                            "loaded a replacement.",
                            stream,
                        )
                        stream.write(',"summary":')
                        json.dump(metrics, stream, ensure_ascii=False)
                        stream.write(',"targets":[')
                        written = 0
                        offset = 0
                        while rows:
                            for record in rows:
                                if written:
                                    stream.write(",")
                                json.dump(record, stream, ensure_ascii=False)
                                written += 1
                            offset += len(rows)
                            if offset >= total:
                                break
                            rows, _ = catalog.coverage_page(
                                limit=500, offset=offset, **filters,
                            )
                        stream.write("]}")
                    os.replace(temporary_path, destination)
                    temporary_path = None
                    export_state["result"].put_nowait((written, None))
                except (OSError, ValueError, sqlite3.Error) as error:
                    try:
                        export_state["result"].put_nowait((0, error))
                    except queue.Full:
                        pass
                finally:
                    if catalog is not None:
                        catalog.close()
                    export_state["connection"] = None
                    if temporary_path is not None:
                        try:
                            os.unlink(temporary_path)
                        except OSError:
                            pass
                    if export_state in self._sqlite_background_tasks:
                        self._sqlite_background_tasks.remove(export_state)

            def poll_export() -> None:
                export_state["after"] = None
                if export_state["closed"]:
                    return
                try:
                    count, error = export_state["result"].get_nowait()
                except queue.Empty:
                    export_state["after"] = _schedule_owned_callback(self.root, 100, poll_export)
                    return
                if export_state in self._coverage_exports:
                    self._coverage_exports.remove(export_state)
                if error is not None:
                    messagebox.showerror(
                        "Coverage export failed", str(error), parent=self.root,
                    )
                    self.status.set("Coverage export failed.")
                else:
                    self.status.set(
                        f"Exported metadata-only coverage report with {count} targets."
                    )

            thread = threading.Thread(
                target=export_worker,
                name="coverage-export",
                daemon=True,
            )
            export_state["thread"] = thread
            self._sqlite_background_tasks.append(export_state)
            thread.start()
            export_state["after"] = _schedule_owned_callback(self.root, 100, poll_export)
            return
        try:
            if not selected_records:
                raise ValueError("Select one or more target rows to export.")
            records = selected_records
            metrics = {
                "target_count": len(records),
                "documented_targets": sum(bool(row["documented"]) for row in records),
                "undocumented_targets": sum(not bool(row["documented"]) for row in records),
                "known_original_targets": sum(
                    row["original_version_count"] > 0 for row in records
                ),
                "available_original_targets": sum(
                    row["available_original_version_count"] > 0 for row in records
                ),
                "targets_with_replacements": sum(
                    row["available_replacement_version_count"] > 0 for row in records
                ),
                "targets_without_replacements": sum(
                    row["available_replacement_version_count"] == 0 for row in records
                ),
                "replacements_without_original_target": sum(
                    row["available_replacement_version_count"] > 0
                    and row["original_version_count"] == 0 for row in records
                ),
                "targets_with_missing_versions": sum(
                    row["missing_version_count"] > 0 for row in records
                ),
                "targets_with_multiple_replacements": sum(
                    row["available_replacement_version_count"] > 1 for row in records
                ),
            }
            payload = {
                "format": "ps2-texture-target-coverage-v1",
                "scope_note": (
                    "Known catalog replacement targets only; this is not full-game coverage "
                    "and does not indicate that PCSX2 loaded a replacement."
                ),
                "summary": metrics,
                "targets": records,
            }
            with open(filename, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
            self.status.set(f"Exported metadata-only coverage report with {len(records)} targets.")
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Coverage export failed", str(error), parent=parent)

    def _open_missing_replacement_gallery(
        self, database: SQLiteCatalog, filters: dict[str, Any], parent: Any,
    ) -> None:
        dialog = tk.Toplevel(parent)
        dialog.title("Missing replacement gallery")
        dialog.transient(parent)
        dialog.geometry("1120x700")
        dialog.minsize(860, 520)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)

        gallery_frame = ttk.Frame(dialog)
        gallery_frame.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
        gallery_frame.rowconfigure(0, weight=1)
        gallery_frame.columnconfigure(0, weight=1)
        canvas = tk.Canvas(gallery_frame, highlightthickness=0)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(gallery_frame, orient="vertical", command=canvas.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=scrollbar.set)
        cards = tk.Frame(canvas)
        window_id = canvas.create_window((0, 0), window=cards, anchor="nw")
        cards.bind(
            "<Configure>",
            lambda _event: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.bind(
            "<Configure>",
            lambda event: canvas.itemconfigure(window_id, width=event.width),
        )

        footer = ttk.Frame(dialog, padding=8)
        footer.grid(row=1, column=0, sticky="ew")
        footer.columnconfigure(1, weight=1)
        page_label = tk.StringVar(value="Page 1")
        page_number = {"value": 0}
        page_size = 24
        gallery_filters = {
            key: value for key, value in filters.items()
            if key != "missing_replacement"
        }

        def display_page(delta: int = 0) -> None:
            page_number["value"] = max(0, page_number["value"] + delta)
            rows, total = database.coverage_page(
                limit=page_size,
                offset=page_number["value"] * page_size,
                missing_replacement=True,
                **gallery_filters,
            )
            total_pages = max(1, (total + page_size - 1) // page_size)
            if page_number["value"] >= total_pages:
                page_number["value"] = total_pages - 1
                rows, total = database.coverage_page(
                    limit=page_size,
                    offset=page_number["value"] * page_size,
                    missing_replacement=True,
                    **gallery_filters,
                )
            texture_rows: list[dict[str, Any]] = []
            for target in rows:
                texture = database.get_texture(target["texture_id"])
                if texture is None:
                    continue
                versions = database.file_versions(target["texture_id"])
                local_versions = [
                    version for version in versions if version["available"]
                ]
                preferred = next(
                    (
                        version for version in local_versions
                        if version["classification"] == "original"
                    ),
                    local_versions[0] if local_versions else None,
                )
                texture["path"] = preferred["local_path"] if preferred else ""
                texture_rows.append(texture)
            self._render_gallery("coverage", cards, texture_rows)
            start = page_number["value"] * page_size + 1 if total else 0
            end = min((page_number["value"] + 1) * page_size, total)
            page_label.set(
                f"Page {page_number['value'] + 1} of {total_pages} · "
                f"Targets {start}–{end} of {total}"
            )
            previous_button.configure(state="normal" if page_number["value"] else "disabled")
            next_button.configure(
                state="normal" if page_number["value"] + 1 < total_pages else "disabled"
            )

        previous_button = ttk.Button(
            footer, text="← Previous", command=lambda: display_page(-1),
        )
        previous_button.grid(row=0, column=0, sticky="w")
        ttk.Label(footer, textvariable=page_label, anchor="center").grid(
            row=0, column=1, sticky="ew", padx=8,
        )
        next_button = ttk.Button(
            footer, text="Next →", command=lambda: display_page(1),
        )
        next_button.grid(row=0, column=2, sticky="e")
        ttk.Label(
            footer,
            text="Cards use available local originals when present; metadata remains browsable without images.",
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))

        def close_gallery() -> None:
            self._cancel_thumbnail_requests("coverage")
            dialog.destroy()

        dialog.protocol("WM_DELETE_WINDOW", close_gallery)
        display_page()

    def _remember_recovery_root(self, root: str | Path) -> None:
        entry = {
            "root": str(Path(root).expanduser().resolve()),
            "database": str(self.database_path.resolve()) if self.database_path else "",
        }
        entries = [
            item for item in self._recovery_roots
            if (item["root"], item["database"])
            != (entry["root"], entry["database"])
        ]
        entries.append(entry)
        if len(entries) > 256:
            raise OSError("The recovery index is full; remove unused roots first.")
        _write_recovery_root_index(self._recovery_roots_path, entries)
        self._recovery_roots = entries

    def _schedule_recovery_detection(self, delay_ms: int) -> None:
        previous = getattr(self, "_recovery_detection_after", None)
        if previous is not None:
            try:
                self.root.after_cancel(previous)
            except tk.TclError:
                pass
        try:
            self._recovery_detection_after = _schedule_owned_callback(
                self.root, delay_ms, self._detect_startup_recovery
            )
        except tk.TclError:
            self._recovery_detection_after = None

    def _detect_startup_recovery(self) -> None:
        self._recovery_detection_after = None
        current_database = (
            str(self.database_path.resolve())
            if self.database_path and self.database_path.exists() else ""
        )
        pending: list[tuple[Path, dict[str, Any]]] = []
        errors: list[str] = []
        for entry in self._recovery_roots:
            recorded_database = entry.get("database", "")
            if recorded_database and (
                not current_database
                or not _same_report_path(recorded_database, current_database)
            ):
                continue
            journal_directory = (
                Path(entry["root"]) / ".texture-organization-operations"
            )
            try:
                paths = sorted(journal_directory.glob("*.json"))
            except OSError as error:
                errors.append(f"{journal_directory}: {error}")
                continue
            for journal_path in paths:
                try:
                    payload = json.loads(journal_path.read_text(encoding="utf-8"))
                    if (
                        not isinstance(payload, dict)
                        or payload.get("version") != 1
                        or not isinstance(payload.get("files"), list)
                    ):
                        raise ValueError("Malformed recovery journal structure.")
                    if payload.get("state") in ("complete", "rolled_back"):
                        continue
                    payload["_catalog_path"] = entry["database"]
                    pending.append((journal_path, payload))
                except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
                    errors.append(f"{journal_path.name}: {error}")
        self._pending_recovery_journals = pending
        self._recovery_scan_errors = errors
        if pending or errors:
            self.open_recovery_workspace()

    def open_recovery_workspace(self) -> None:
        if self._recovery_dialog is not None:
            try:
                if self._recovery_dialog.winfo_exists():
                    self._recovery_dialog.lift()
                    return
            except tk.TclError:
                pass
        dialog = tk.Toplevel(self.root)
        self._recovery_dialog = dialog
        dialog.title("Interrupted organization recovery")
        dialog.transient(self.root)
        dialog.geometry("900x500")
        dialog.minsize(700, 360)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(1, weight=1)
        ttk.Label(
            dialog,
            text=(
                "Interrupted file operations are listed below. Inspect affected paths before "
                "recovering; conflicting physical operations remain blocked until resolved."
            ),
            wraplength=850, justify="left",
        ).grid(row=0, column=0, sticky="w", padx=12, pady=10)
        tree = ttk.Treeview(
            dialog, columns=("state", "files", "journal"), show="headings", height=12,
        )
        for column, heading, width in (
            ("state", "Operation state", 190),
            ("files", "Affected files", 100),
            ("journal", "Recovery journal", 560),
        ):
            tree.heading(column, text=heading)
            tree.column(column, width=width, minwidth=80)
        tree.grid(row=1, column=0, sticky="nsew", padx=12)
        self._bind_copy_menu(tree)
        status = tk.StringVar(value="")
        ttk.Label(
            dialog, textvariable=status, wraplength=850, justify="left",
        ).grid(row=2, column=0, sticky="w", padx=12, pady=8)
        buttons = ttk.Frame(dialog, padding=12)
        buttons.grid(row=3, column=0, sticky="e")
        recover_button = ttk.Button(buttons, text="Recover selected")
        recover_button.pack(side="left", padx=(0, 8))
        inspect_button = ttk.Button(buttons, text="Inspect affected files")
        inspect_button.pack(side="left", padx=(0, 8))
        defer_button = ttk.Button(buttons, text="Defer")
        defer_button.pack(side="left")
        task: dict[str, Any] = {"queue": queue.Queue(maxsize=1), "running": False}
        self._recovery_scan_task = task

        def refresh_rows() -> None:
            tree.delete(*tree.get_children())
            for index, (journal_path, payload) in enumerate(
                self._pending_recovery_journals
            ):
                tree.insert(
                    "", "end", iid=str(index),
                    values=(
                        payload.get("state", "unknown"),
                        len(payload.get("files", ())),
                        str(journal_path),
                    ),
                )
            for error in self._recovery_scan_errors:
                tree.insert(
                    "", "end", iid=f"error-{len(tree.get_children())}",
                    values=("Unreadable journal", "?", error),
                )
            if self._pending_recovery_journals or self._recovery_scan_errors:
                tree.selection_set("0")
                status.set(
                    f"{len(self._pending_recovery_journals)} recoverable operation(s) found."
                )
            elif self._recovery_scan_errors:
                status.set(
                    f"{len(self._recovery_scan_errors)} journal(s) could not be inspected; "
                    "do not delete them without reviewing the files."
                )
            else:
                status.set("No interrupted organization operations remain.")
            recover_button.configure(
                state="normal" if self._pending_recovery_journals else "disabled"
            )

        def selected_journal() -> tuple[Path, dict[str, Any]] | None:
            selection = tree.selection()
            if not selection or not selection[0].isdigit():
                return None
            index = int(selection[0])
            if index >= len(self._pending_recovery_journals):
                return None
            return self._pending_recovery_journals[index]

        def inspect() -> None:
            item = selected_journal()
            if item is None:
                messagebox.showinfo(
                    "Journal details",
                    "\n".join(self._recovery_scan_errors) or "Select a recoverable journal.",
                    parent=dialog,
                )
                return
            journal_path, payload = item
            affected = "\n".join(
                str(row.get("destination", row.get("source", "(unknown file)")))
                for row in payload.get("files", ())[:30]
                if isinstance(row, dict)
            )
            more = max(0, len(payload.get("files", ())) - 30)
            expected = payload.get("_catalog_path") or (
                "No saved catalog path is associated; completion is unavailable."
            )
            messagebox.showinfo(
                "Interrupted operation details",
                f"Journal: {journal_path}\nState: {payload.get('state')}\n"
                f"Mode: {payload.get('mode')}\nCatalog: {expected}\n\n"
                f"Affected destinations:\n{affected}"
                + (f"\n…and {more} more." if more else ""),
                parent=dialog,
            )

        def recover() -> None:
            if task["running"]:
                return
            item = selected_journal()
            if item is None:
                return
            journal_path, payload = item
            action = (
                "complete"
                if payload.get("state") in (
                    "updating_associations", "associations_updated", "recovery_required",
                )
                else "rollback"
            )
            if action == "complete" and not payload.get("_catalog_path"):
                messagebox.showerror(
                    "Catalog association unavailable",
                    "This journal is not associated with a saved catalog. Only rollback "
                    "can be safely offered.",
                    parent=dialog,
                )
                return
            if not messagebox.askyesno(
                "Confirm recovery",
                f"{'Complete' if action == 'complete' else 'Roll back'} the "
                f"{payload.get('mode', 'unknown')} operation in {journal_path.name}?\n\n"
                "The recovery worker verifies file identities and will retain files "
                "that changed externally.",
                parent=dialog,
            ):
                return
            database = self._active_sqlite_catalog()
            if database is None:
                return
            task["running"] = True
            recover_button.configure(state="disabled")
            status.set(f"Recovering operation: {action}…")

            def worker() -> None:
                try:
                    with SQLiteCatalog(database.filename) as worker_catalog:
                        result = recover_organization_operation(
                            journal_path,
                            action=action,
                            association_callback=worker_catalog.apply_organization_associations,
                        )
                    task["queue"].put((result, None, journal_path))
                except Exception as error:
                    task["queue"].put((None, error, journal_path))

            threading.Thread(
                target=worker, name="organization-recovery", daemon=True,
            ).start()

            def poll() -> None:
                if not dialog.winfo_exists():
                    return
                try:
                    result, error, recovered_path = task["queue"].get_nowait()
                except queue.Empty:
                    _schedule_owned_callback(dialog, 100, poll)
                    return
                task["running"] = False
                if error is not None:
                    messagebox.showerror("Recovery failed", str(error), parent=dialog)
                    refresh_rows()
                    return
                self._pending_recovery_journals = [
                    row for row in self._pending_recovery_journals
                    if row[0] != recovered_path
                ]
                self.status.set(
                    f"Organization recovery {result['action']} completed "
                    f"for {result['files']} journal entries."
                )
                self.refresh()
                refresh_rows()

            _schedule_owned_callback(dialog, 100, poll)

        inspect_button.configure(command=inspect)
        recover_button.configure(command=recover)

        def defer() -> None:
            if task["running"]:
                return
            self._recovery_dialog = None
            self.status.set(
                f"Recovery deferred · {len(self._pending_recovery_journals)} "
                "organization operation(s) remain."
            )
            dialog.destroy()

        defer_button.configure(command=defer)
        dialog.protocol("WM_DELETE_WINDOW", defer)
        refresh_rows()

    def open_organization_workspace(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showerror(
                "Organization unavailable",
                "Texture organization requires the SQLite working catalog.",
                parent=self.root,
            )
            return
        if self._detail_draft_dirty() and self._detail_id:
            if not self._confirm_detail_draft():
                return
        selected_ids = list(dict.fromkeys(self._current_main_selection()))
        visible_ids = list(dict.fromkeys(self._current_main_visible_ids()))
        context_id = next(iter(selected_ids or visible_ids), "")
        context_record = database.get_texture(context_id) if context_id else None

        dialog = tk.Toplevel(self.root)
        dialog.title("Texture organization")
        dialog.transient(self.root)
        dialog.geometry("1160x680")
        dialog.minsize(900, 520)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(3, weight=1)

        scope = tk.StringVar(value="Selected textures" if selected_ids else "Current filters")
        preset = tk.StringVar(value="Game and release")
        hierarchy = tk.StringVar(value=",".join(ORGANIZATION_PRESETS[preset.get()]))
        profile = tk.StringVar(value="General-purpose export")
        search = tk.StringVar(value="")
        source_directory = tk.StringVar(value="")
        approved_source = tk.StringVar(value="")
        destination_root = tk.StringVar(
            value=str(Path.home() / "PS2 Texture Organization"),
        )
        include_tags = tk.BooleanVar(value=False)
        operation = tk.StringVar(value="copy")
        summary = tk.StringVar(value="Choose a destination and generate a dry-run preview.")
        page_label = tk.StringVar(value="Page 1")
        page_state = {"number": 0, "total": 0}
        state: dict[str, Any] = {
            "items": [], "plan": None, "rows": {}, "excluded": set(),
            "overrides": {}, "running": False, "committing": False,
            "cancel": threading.Event(),
            "queue": queue.Queue(maxsize=2),
        }

        def directory_picker(variable: tk.StringVar, title: str) -> None:
            selected = filedialog.askdirectory(parent=dialog, title=title)
            if selected:
                variable.set(selected)

        def set_preset(*_args: Any) -> None:
            name = preset.get()
            if name in ORGANIZATION_PRESETS:
                hierarchy.set(",".join(ORGANIZATION_PRESETS[name]))

        def filters() -> dict[str, Any]:
            game_identity = None
            release_id = None
            if scope.get() == "Selected game's textures" and context_record:
                game_identity = (
                    context_record.get("game_serial", ""),
                    context_record.get("executable_crc", ""),
                )
                release_id = context_record.get("game_id")
            else:
                game_identity = getattr(self, "_sqlite_game_filters", {}).get(
                    self.game_filter.get()
                ) if hasattr(self, "game_filter") else None
                release_id = getattr(self, "_sqlite_release_filters", {}).get(
                    self.release_filter.get()
                ) if hasattr(self, "release_filter") else None
            return {
                "query": search.get().strip(),
                "game_identity": game_identity,
                "release_id": release_id,
                "folder": (
                    self.folder_filter.get() if hasattr(self, "folder_filter")
                    else "All folders"
                ),
                "virtual_collection": getattr(self, "_virtual_collection_filter", None),
            }

        def current_rules() -> tuple[str, ...]:
            if profile.get().startswith("PCSX2"):
                if scope.get() != "Selected game's textures" or not context_record:
                    raise OrganizationError(
                        "The verified PCSX2 layout requires one explicitly selected game release."
                    )
                if not str(context_record.get("game_serial") or "").strip():
                    raise OrganizationError("The selected release has no game serial.")
                return ("pcsx2_serial", "pcsx2_replacements")
            rules = tuple(part.strip() for part in hierarchy.get().split(",") if part.strip())
            if include_tags.get() and "tag" not in rules:
                rules += ("tag",)
            return rules

        def metadata_label(item: dict[str, Any]) -> str:
            values = []
            for key in ("categories", "entities", "roles", "usage_contexts", "tags"):
                value = item.get(key)
                if value:
                    if key in ("categories", "entities"):
                        value = "; ".join(
                            "/".join(map(str, path)) if isinstance(path, (tuple, list))
                            else str(path)
                            for path in value
                        )
                    elif isinstance(value, (list, tuple)):
                        value = ", ".join(map(str, value))
                    values.append(f"{key}: {value}")
            return " · ".join(values) or "No classification metadata"

        def load_page() -> None:
            try:
                current_scope = scope.get()
                if current_scope == "Selected textures":
                    identifiers = selected_ids
                    if not identifiers:
                        raise OrganizationError("Select one or more textures first.")
                    items, total = database.organization_page(
                        texture_ids=identifiers, limit=100,
                        offset=page_state["number"] * 100,
                    )
                elif current_scope == "Current page":
                    identifiers = visible_ids
                    if not identifiers:
                        raise OrganizationError("The current page has no textures.")
                    items, total = database.organization_page(
                        texture_ids=identifiers, limit=100,
                        offset=page_state["number"] * 100,
                    )
                elif current_scope == "Local directory":
                    folder_path = source_directory.get().strip()
                    if not folder_path:
                        raise OrganizationError("Choose a local source directory.")
                    items, total = database.organization_page(
                        source_directory=folder_path, limit=100,
                        offset=page_state["number"] * 100,
                    )
                else:
                    values = filters()
                    if current_scope == "Selected game's textures" and not context_record:
                        raise OrganizationError("Select a texture from the game to organize.")
                    items, total = database.organization_page(
                        **values, limit=100, offset=page_state["number"] * 100,
                    )
                if current_scope in (
                    "Selected textures", "Current page", "Local directory",
                ) and search.get().strip():
                    query = search.get().strip().casefold()
                    items = [
                        item for item in items
                        if query in json.dumps(item, ensure_ascii=False).casefold()
                    ]
                state["items"] = items
                page_state["total"] = total
                raw_rules = current_rules()
                if profile.get().startswith("PCSX2"):
                    if any(
                        item.get("game_id") != context_record.get("game_id")
                        for item in items
                    ):
                        raise OrganizationError("The PCSX2 preview spans more than one release.")
                    items = [
                        dict(item, versions=[
                            version for version in item.get("versions", [])
                            if version.get("classification") == "replacement"
                        ])
                        for item in items
                    ]
                plan = build_organization_plan(
                    items, destination_root.get().strip(),
                    hierarchy=raw_rules,
                    overrides=state["overrides"],
                )
                state["plan"] = plan
                for child in preview.get_children():
                    preview.delete(child)
                for child in folder_tree.get_children():
                    folder_tree.delete(child)
                state["rows"] = {}
                rows = []
                folder_nodes: dict[str, str] = {}
                for index, entry in enumerate(plan.files):
                    item = next(
                        (candidate for candidate in items
                         if candidate.get("id") == entry.texture_id),
                        {},
                    )
                    rows.append((entry, item))
                    if entry.version_id in state["excluded"]:
                        continue
                    status_text = entry.status.replace("_", " ").title()
                    details = metadata_label(item)
                    if entry.reason:
                        details = f"{details} — {entry.reason}"
                    destination = entry.destination or "; ".join(entry.candidates)
                    iid = str(index)
                    preview.insert(
                        "", "end", iid=iid,
                        values=(entry.source or "(no local file)", destination,
                                status_text, details),
                    )
                    state["rows"][iid] = (entry, item)
                    candidate_destinations = (
                        entry.candidates if entry.candidates else
                        [entry.destination] if entry.destination else []
                    )
                    for candidate_destination in candidate_destinations:
                        try:
                            relative = Path(candidate_destination).relative_to(
                                Path(plan.destination_root)
                            )
                        except ValueError:
                            continue
                        parent_parts = relative.parts[:-1]
                        accumulated: list[str] = []
                        for part in parent_parts:
                            accumulated.append(part)
                            key = "/".join(accumulated)
                            if key not in folder_nodes:
                                parent_key = "/".join(accumulated[:-1])
                                parent_iid = folder_nodes.get(parent_key, "")
                                folder_nodes[key] = folder_tree.insert(
                                    parent_iid, "end", text=part, open=True,
                                )
                state["page_items"] = rows
                page_label.set(
                    f"Page {page_state['number'] + 1} of "
                    f"{max(1, (total + 99) // 100)} · {total} records"
                )
                summary.set(
                    f"Dry run · "
                    f"{sum(entry.version_id not in state['excluded'] for entry in plan.files)} "
                    f"included files · {plan.missing} missing · "
                    f"{plan.unclassified} unclassified · {plan.ambiguous} ambiguous · "
                    f"{plan.conflicts} conflicts · "
                    f"{plan.additional_bytes:,} additional bytes"
                )
            except (OrganizationError, OSError, ValueError, sqlite3.Error) as error:
                state["plan"] = None
                summary.set(f"Preview unavailable: {error}")

        header = ttk.Frame(dialog, padding=10)
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        ttk.Label(header, text="Scope").grid(row=0, column=0, sticky="w")
        scope_picker = ttk.Combobox(
            header, textvariable=scope, state="readonly", width=29,
            values=(
                "Selected textures", "Current page", "Current filters",
                "Selected game's textures", "Local directory",
            ),
        )
        scope_picker.grid(row=0, column=1, sticky="w", padx=(6, 14))
        ttk.Label(header, text="Search").grid(row=0, column=2, sticky="w")
        search_entry = ttk.Entry(header, textvariable=search, width=30)
        search_entry.grid(row=0, column=3, sticky="ew", padx=6)
        ttk.Button(header, text="Plan / Refresh", command=load_page).grid(
            row=0, column=4, padx=(6, 0),
        )
        search_entry.bind("<Return>", lambda _event: (page_state.update(number=0), load_page()))
        scope_picker.bind(
            "<<ComboboxSelected>>", lambda _event: (page_state.update(number=0), load_page()),
        )

        paths = ttk.Frame(dialog, padding=(10, 0, 10, 8))
        paths.grid(row=1, column=0, sticky="ew")
        paths.columnconfigure(1, weight=1)
        ttk.Label(paths, text="Source directory").grid(row=0, column=0, sticky="w")
        ttk.Entry(paths, textvariable=source_directory).grid(
            row=0, column=1, sticky="ew", padx=6,
        )
        ttk.Button(
            paths, text="Browse…",
            command=lambda: directory_picker(source_directory, "Choose source directory"),
        ).grid(row=0, column=2)
        ttk.Label(paths, text="Approved source root").grid(
            row=1, column=0, sticky="w", pady=(5, 0),
        )
        ttk.Entry(paths, textvariable=approved_source).grid(
            row=1, column=1, sticky="ew", padx=6, pady=(5, 0),
        )
        ttk.Button(
            paths, text="Browse…",
            command=lambda: directory_picker(approved_source, "Choose approved source root"),
        ).grid(row=1, column=2, pady=(5, 0))
        ttk.Label(paths, text="Destination").grid(
            row=2, column=0, sticky="w", pady=(5, 0),
        )
        ttk.Entry(paths, textvariable=destination_root).grid(
            row=2, column=1, sticky="ew", padx=6, pady=(5, 0),
        )
        ttk.Button(
            paths, text="Browse…",
            command=lambda: directory_picker(destination_root, "Choose destination directory"),
        ).grid(row=2, column=2, pady=(5, 0))

        options = ttk.Frame(dialog, padding=(10, 0, 10, 6))
        options.grid(row=2, column=0, sticky="ew")
        options.columnconfigure(3, weight=1)
        ttk.Label(options, text="Preset").grid(row=0, column=0, sticky="w")
        preset_picker = ttk.Combobox(
            options, textvariable=preset, state="readonly", width=22,
            values=tuple(ORGANIZATION_PRESETS),
        )
        preset_picker.grid(row=0, column=1, sticky="w", padx=(6, 12))
        preset_picker.bind("<<ComboboxSelected>>", set_preset)
        ttk.Label(options, text="Hierarchy (advanced, comma-separated)").grid(
            row=0, column=2, sticky="w",
        )
        hierarchy_entry = ttk.Entry(options, textvariable=hierarchy, width=50)
        hierarchy_entry.grid(row=0, column=3, sticky="ew", padx=6)
        ttk.Checkbutton(options, text="Include tags", variable=include_tags).grid(
            row=1, column=0, sticky="w", pady=(5, 0),
        )
        ttk.Label(options, text="Output").grid(
            row=1, column=1, sticky="e", pady=(5, 0),
        )
        profile_picker = ttk.Combobox(
            options, textvariable=profile, state="readonly", width=33,
            values=(
                "General-purpose export",
                "PCSX2 v2.0.0 replacements (verified layout)",
            ),
        )
        profile_picker.grid(row=1, column=2, sticky="w", padx=6, pady=(5, 0))
        profile_picker.bind(
            "<<ComboboxSelected>>", lambda _event: load_page(),
        )
        ttk.Label(
            options,
            text=(
                "General exports are not PCSX2 load folders; the compatibility profile "
                "targets only the source-verified v2.0.0 layout."
            ),
        ).grid(row=1, column=3, sticky="w", padx=(8, 0), pady=(5, 0))

        table_frame = ttk.Frame(dialog, padding=(10, 0, 10, 6))
        table_frame.grid(row=3, column=0, sticky="nsew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=3)
        table_frame.columnconfigure(2, weight=1)
        preview = ttk.Treeview(
            table_frame, columns=("source", "destination", "status", "metadata"),
            show="headings", selectmode="extended",
        )
        for column, title, width in (
            ("source", "Current local file", 245),
            ("destination", "Proposed destination", 285),
            ("status", "Review", 105),
            ("metadata", "Metadata and review details", 430),
        ):
            preview.heading(column, text=title)
            preview.column(column, width=width, minwidth=80, stretch=column == "metadata")
        scroll = ttk.Scrollbar(table_frame, orient="vertical", command=preview.yview)
        preview.configure(yscrollcommand=scroll.set)
        preview.grid(row=0, column=0, sticky="nsew")
        self._bind_copy_menu(preview)
        scroll.grid(row=0, column=1, sticky="ns")
        folder_tree = ttk.Treeview(table_frame, show="tree headings", height=12)
        folder_tree.heading("#0", text="Proposed folder tree")
        folder_tree.column("#0", width=260, minwidth=140, stretch=True)
        folder_scroll = ttk.Scrollbar(
            table_frame, orient="vertical", command=folder_tree.yview,
        )
        folder_tree.configure(yscrollcommand=folder_scroll.set)
        folder_tree.grid(row=0, column=2, sticky="nsew", padx=(8, 0))
        self._bind_copy_menu(folder_tree)
        folder_scroll.grid(row=0, column=3, sticky="ns")

        def edit_destination(_event: Any) -> None:
            selection = preview.selection()
            if not selection:
                return
            entry, _item = state["rows"][selection[0]]
            if not entry.source:
                return
            default = ""
            root_text = destination_root.get().strip()
            if entry.destination and root_text:
                try:
                    default = str(Path(entry.destination).relative_to(Path(root_text)))
                except ValueError:
                    default = ""
            elif entry.candidates and root_text:
                try:
                    default = str(Path(entry.candidates[0]).relative_to(Path(root_text)))
                except ValueError:
                    default = ""
            edited = simpledialog.askstring(
                "Edit destination",
                f"Enter a relative path. The exact filename "
                f"{entry.filename!r} must remain unchanged.",
                initialvalue=default,
                parent=dialog,
            )
            if edited is None:
                return
            state["overrides"][entry.version_id or entry.source] = edited
            load_page()

        preview.bind("<Double-1>", edit_destination)

        def exclude_selected() -> None:
            for iid in preview.selection():
                entry, _item = state["rows"][iid]
                state["excluded"].add(entry.version_id)
            load_page()

        footer = ttk.Frame(dialog, padding=(10, 2, 10, 10))
        footer.grid(row=4, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=summary).grid(row=0, column=0, sticky="w")
        pages = ttk.Frame(footer)
        pages.grid(row=1, column=0, sticky="w", pady=(6, 0))

        def change_page(delta: int) -> None:
            next_page = page_state["number"] + delta
            if next_page < 0 or next_page * 100 >= page_state["total"]:
                return
            page_state["number"] = next_page
            load_page()

        ttk.Button(pages, text="Previous", command=lambda: change_page(-1)).pack(side="left")
        ttk.Label(pages, textvariable=page_label, padding=8).pack(side="left")
        ttk.Button(pages, text="Next", command=lambda: change_page(1)).pack(side="left")
        ttk.Button(pages, text="Exclude selected", command=exclude_selected).pack(
            side="left", padx=(12, 0),
        )
        ttk.Radiobutton(footer, text="Copy (default)", variable=operation, value="copy").grid(
            row=0, column=1, sticky="e",
        )
        ttk.Radiobutton(footer, text="Move", variable=operation, value="move").grid(
            row=0, column=2, sticky="e", padx=(8, 14),
        )
        progress = ttk.Progressbar(footer, mode="determinate", length=160, maximum=100)
        progress.grid(row=1, column=1, sticky="e")
        run_button = ttk.Button(footer, text="Execute operation", command=lambda: None)
        run_button.grid(row=1, column=2, sticky="e", padx=(8, 0))
        cancel_button = ttk.Button(
            footer, text="Cancel", command=state["cancel"].set, state="disabled",
        )
        cancel_button.grid(row=1, column=3, sticky="e", padx=(8, 0))
        close_button = ttk.Button(footer, text="Close", command=dialog.destroy)
        close_button.grid(row=1, column=4, sticky="e", padx=(8, 0))

        def recover_last_operation() -> None:
            journal_dir = (
                Path(destination_root.get().strip()).expanduser()
                / ".texture-organization-operations"
            )
            try:
                pending = []
                for journal_path in journal_dir.glob("*.json"):
                    payload = json.loads(journal_path.read_text(encoding="utf-8"))
                    if payload.get("state") not in ("complete", "rolled_back"):
                        pending.append((journal_path, payload))
                if not pending:
                    messagebox.showinfo(
                        "No interrupted operation",
                        "No incomplete organization journal was found in this destination.",
                        parent=dialog,
                    )
                    return
                journal_path, payload = max(
                    pending, key=lambda value: value[0].stat().st_mtime_ns,
                )
                needs_completion = payload.get("state") in (
                    "updating_associations", "associations_updated", "recovery_required",
                )
                action = "complete" if needs_completion else "rollback"
                prompt = (
                    f"Finish the committed operation in {journal_path.name}?"
                    if needs_completion else
                    f"Roll back the uncommitted operation in {journal_path.name}?"
                )
                if not messagebox.askyesno("Recover interrupted operation", prompt, parent=dialog):
                    return
                with SQLiteCatalog(database.filename) as worker_catalog:
                    result = recover_organization_operation(
                        journal_path, action=action,
                        association_callback=worker_catalog.apply_organization_associations,
                    )
                summary.set(
                    f"Recovery {result['action']} completed · {result['files']} journal entries"
                )
                self.refresh()
                load_page()
            except (OSError, ValueError, sqlite3.Error) as error:
                messagebox.showerror("Recovery failed", str(error), parent=dialog)

        ttk.Button(
            footer, text="Recover interrupted operation…",
            command=recover_last_operation,
        ).grid(row=2, column=0, sticky="w", pady=(6, 0))

        def execute() -> None:
            plan = state.get("plan")
            if plan is None:
                messagebox.showerror("Plan required", "Generate a valid plan first.", parent=dialog)
                return
            if self._pending_recovery_journals:
                messagebox.showinfo(
                    "Recovery required",
                    "Resolve or defer the interrupted organization operation before "
                    "starting another physical operation.",
                    parent=dialog,
                )
                return
            if not destination_root.get().strip():
                messagebox.showerror(
                    "Destination required", "Choose a destination directory.", parent=dialog,
                )
                return
            if Path(plan.destination_root) != Path(
                destination_root.get().strip()
            ).expanduser().resolve():
                messagebox.showerror(
                    "Refresh the preview",
                    "The destination changed. Generate a new plan before organizing files.",
                    parent=dialog,
                )
                return
            source_root = approved_source.get().strip()
            if scope.get() == "Local directory" and source_directory.get().strip():
                source_root = source_directory.get().strip()
                approved_source.set(source_root)
            if not source_root:
                messagebox.showerror(
                    "Source approval required",
                    "Choose the source directory whose files may be organized.",
                    parent=dialog,
                )
                return
            files = [
                entry for entry in plan.files
                if entry.version_id not in state["excluded"]
            ]
            if not files:
                messagebox.showerror("No files selected", "All preview rows are excluded.", parent=dialog)
                return
            if any(entry.status in ("missing", "unsafe", "unclassified", "ambiguous")
                   for entry in files):
                messagebox.showerror(
                    "Review required",
                    "Exclude or resolve every missing, unsafe, unclassified, and ambiguous row.",
                    parent=dialog,
                )
                return
            approved_overwrites: list[str] = []
            for entry in files:
                if entry.status == "conflict" and messagebox.askyesno(
                    "Replace differing destination?",
                    f"The destination already contains different data:\n\n{entry.destination}\n\n"
                    "Replace that file? A backup will be retained in the operation journal.",
                    parent=dialog,
                ):
                    approved_overwrites.append(entry.destination)
            plan_to_run = OrganizationPlan(
                plan.destination_root, files, plan.additional_bytes, plan.conflicts,
                plan.missing, plan.unclassified, plan.ambiguous,
            )
            try:
                self._remember_recovery_root(plan.destination_root)
            except OSError as error:
                messagebox.showerror(
                    "Recovery tracking unavailable",
                    f"The operation was not started because its recovery location "
                    f"could not be recorded:\n{error}",
                    parent=dialog,
                )
                return
            state["running"] = True
            state["committing"] = False
            state["cancel"].clear()
            state["pre_backup_path"] = None
            self._organization_states.append(state)
            selected_mode = operation.get()
            run_button.configure(state="disabled")
            cancel_button.configure(state="normal")
            progress.configure(value=0)
            summary.set("Preparing operation…")

            def progress_update(done: int, total: int) -> None:
                try:
                    state["queue"].put_nowait(("progress", done, total))
                except queue.Full:
                    try:
                        state["queue"].get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        state["queue"].put_nowait(("progress", done, total))
                    except queue.Full:
                        pass

            def worker() -> None:
                try:
                    backup_settings = self._backup_settings
                    if (
                        backup_settings.enabled
                        and backup_settings.before_major_operations
                    ):
                        backup_path, _removed = create_automatic_backup(
                            database.filename, backup_settings,
                        )
                        state["pre_backup_path"] = str(backup_path)
                    with SQLiteCatalog(database.filename) as worker_catalog:
                        result = execute_organization_plan(
                            plan_to_run, mode=selected_mode,
                            approved_source_roots=[source_root],
                            overwrite_destinations=approved_overwrites,
                            cancel_event=state["cancel"], progress=progress_update,
                            association_callback=worker_catalog.apply_organization_associations,
                        )
                    state["queue"].put(("done", result))
                except Exception as error:
                    state["queue"].put(("error", error))

            threading.Thread(
                target=worker, name="texture-organization", daemon=True,
            ).start()

            def poll() -> None:
                if not dialog.winfo_exists():
                    return
                try:
                    update = state["queue"].get_nowait()
                except queue.Empty:
                    _schedule_owned_callback(dialog, 100, poll)
                    return
                if update[0] == "progress":
                    done, total = update[1:]
                    progress.configure(value=100 * done / max(1, total))
                    if done >= total:
                        state["committing"] = True
                        cancel_button.configure(state="disabled")
                        summary.set(
                            f"Files copied and verified · {done}/{total} · "
                            "updating catalog associations"
                        )
                    else:
                        summary.set(f"Organizing files · {done}/{total}")
                    _schedule_owned_callback(dialog, 100, poll)
                    return
                state["running"] = False
                state["committing"] = False
                if state.get("pre_backup_path"):
                    self._record_successful_backup(state["pre_backup_path"])
                if state in self._organization_states:
                    self._organization_states.remove(state)
                run_button.configure(state="normal")
                cancel_button.configure(state="disabled")
                if update[0] == "error":
                    summary.set(f"Operation failed: {update[1]}")
                    messagebox.showerror("Organization failed", str(update[1]), parent=dialog)
                    return
                result = update[1]
                incomplete = result.get("incomplete", 0)
                outcome = (
                    f"Completed with {incomplete} source(s) retained · "
                    if incomplete else "Completed · "
                )
                summary.set(
                    f"{outcome}{result['completed']} files · {result['mode']} · "
                    f"journal: {Path(result['journal']).name}"
                )
                self.status.set(
                    f"Texture organization {('incomplete' if incomplete else 'complete')}: "
                    f"{result['completed']} files {result['mode']}d"
                    + (
                        f"; {incomplete} source(s) retained because safe deletion "
                        "is unavailable."
                        if incomplete else "."
                    )
                )
                self.refresh()
                load_page()

            _schedule_owned_callback(dialog, 100, poll)

        run_button.configure(command=execute)
        def close_workspace() -> None:
            if state["running"]:
                if state["committing"]:
                    summary.set("Catalog commit is in progress; wait for the operation to finish.")
                else:
                    state["cancel"].set()
                    summary.set("Canceling; staged files will be rolled back.")
                return
            dialog.destroy()

        dialog.protocol("WM_DELETE_WINDOW", close_workspace)
        close_button.configure(command=close_workspace)

        if context_record and context_record.get("game_serial"):
            profile_picker.configure(
                values=(
                    "General-purpose export",
                    "PCSX2 v2.0.0 replacements (verified layout)",
                )
            )
        else:
            profile_picker.configure(values=("General-purpose export",))
            profile.set("General-purpose export")
        load_page()

    def generate_missing_fingerprints(self, *, automatic: bool = False) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showerror(
                "Fingerprints unavailable",
                "Fingerprint generation requires the SQLite working catalog.",
                parent=self.root,
            )
            return
        visible_ids = list(dict.fromkeys(self._current_main_visible_ids()))
        selected_ids = list(dict.fromkeys(
            list(getattr(self, "_selected_texture_ids", set()))
            + list(getattr(self, "_gallery_selection", set()))
        ))
        selected_record = database.get_texture(
            next(iter(selected_ids), next(iter(visible_ids), ""))
        ) if selected_ids or visible_ids else None
        dialog = tk.Toplevel(self.root)
        dialog.title(
            "Background fingerprinting" if automatic else "Generate image fingerprints"
        )
        dialog.transient(self.root)
        dialog.resizable(True, False)
        dialog.minsize(560, 360)
        dialog.columnconfigure(0, weight=1)
        ttk.Label(
            dialog,
            text=(
                "A successful scan found new local image versions. Generate their "
                "fingerprints in the background; canceling keeps completed work."
                if automatic else
                "Generate versioned fingerprints from available local images."
            ),
            padding=(12, 12, 12, 6),
            wraplength=520, justify="left",
        ).grid(row=0, column=0, sticky="w")
        scope = tk.StringVar(
            value=(
                "all" if automatic else
                "selected" if selected_ids else "page" if visible_ids else "all"
            )
        )
        choices = (
            ("selected", f"Selected textures ({len(selected_ids)})", bool(selected_ids)),
            ("page", f"Current page ({len(visible_ids)})", bool(visible_ids)),
            ("game", "All local versions for game serial", True),
            ("folder", "All local versions in folder/collection", True),
            ("all", "All available local catalog images", True),
        )
        for index, (value, label, enabled) in enumerate(choices, start=1):
            control = ttk.Radiobutton(dialog, text=label, variable=scope, value=value)
            control.grid(row=index, column=0, sticky="w", padx=12, pady=2)
            if not enabled or automatic:
                control.configure(state="disabled")
        game_serial = tk.StringVar(
            value=(selected_record or {}).get("game_serial", "")
        )
        folder_name = tk.StringVar(value=(selected_record or {}).get("folder", ""))
        ttk.Label(dialog, text="Game serial").grid(
            row=6, column=0, sticky="w", padx=12, pady=(8, 0)
        )
        game_entry = ttk.Entry(dialog, textvariable=game_serial, width=34)
        game_entry.grid(row=7, column=0, sticky="ew", padx=12)
        ttk.Label(dialog, text="Folder or collection path").grid(
            row=8, column=0, sticky="w", padx=12, pady=(8, 0)
        )
        folder_entry = ttk.Entry(dialog, textvariable=folder_name, width=34)
        folder_entry.grid(row=9, column=0, sticky="ew", padx=12)
        status = ttk.Label(dialog, text="Unchanged image fingerprints are skipped.")
        status.grid(row=10, column=0, sticky="w", padx=12, pady=(8, 4))
        automatic_after_scan = self._fingerprint_auto_after_scan

        def save_automatic_preference() -> None:
            self._workspace_preferences["fingerprint_auto_after_scan"] = (
                automatic_after_scan.get()
            )
            self._save_workspace_preferences()

        ttk.Checkbutton(
            dialog,
            text="Automatically check and fingerprint images after successful scans",
            variable=automatic_after_scan, command=save_automatic_preference,
        ).grid(row=11, column=0, sticky="w", padx=12, pady=(0, 4))
        buttons = ttk.Frame(dialog, padding=12)
        buttons.grid(row=12, column=0, sticky="e")
        progress_queue: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=1)
        cancel_event = threading.Event()
        active = {"running": False}

        def finish_dialog() -> None:
            if active["running"]:
                cancel_event.set()
                status.configure(text="Canceling after the current image…")
                return
            dialog.destroy()

        def start_generation() -> None:
            if active["running"]:
                return
            selected_scope = scope.get()
            ids: list[str] | None = None
            serial = ""
            folder = ""
            if selected_scope == "selected":
                ids = selected_ids
            elif selected_scope == "page":
                ids = visible_ids
            elif selected_scope == "game":
                serial = game_serial.get().strip()
                if not serial:
                    messagebox.showerror(
                        "Game serial required", "Enter a game serial.", parent=dialog
                    )
                    return
            elif selected_scope == "folder":
                folder = folder_name.get().strip()
                if not folder:
                    messagebox.showerror(
                        "Folder required", "Enter a folder or collection path.",
                        parent=dialog,
                    )
                    return
            active["running"] = True
            cancel_event.clear()
            dialog.protocol("WM_DELETE_WINDOW", finish_dialog)
            status.configure(text="Starting background fingerprint generation…")

            def progress(processed: int, fingerprinted: int, skipped: int) -> None:
                try:
                    progress_queue.put_nowait((processed, fingerprinted, skipped))
                except queue.Full:
                    try:
                        progress_queue.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        progress_queue.put_nowait((processed, fingerprinted, skipped))
                    except queue.Full:
                        pass

            def worker() -> None:
                try:
                    with SQLiteCatalog(database.filename) as worker_catalog:
                        result = worker_catalog.generate_missing_fingerprints(
                            ids,
                            game_serial=serial,
                            folder=folder,
                            progress=progress,
                            cancel_check=cancel_event,
                        )
                    progress_queue.put(("done", result))
                except Exception as error:
                    progress_queue.put(("error", error))

            threading.Thread(
                target=worker, name="texture-fingerprint-generation", daemon=True,
            ).start()

            def poll() -> None:
                if not dialog.winfo_exists():
                    return
                try:
                    update = progress_queue.get_nowait()
                except queue.Empty:
                    _schedule_owned_callback(dialog, 100, poll)
                    return
                if len(update) == 3 and isinstance(update[0], int):
                    processed, fingerprinted, skipped = update
                    status.configure(
                        text=f"Processed {processed} · fingerprinted {fingerprinted} · "
                             f"skipped {skipped}"
                    )
                    _schedule_owned_callback(dialog, 100, poll)
                    return
                active["running"] = False
                if update[0] == "error":
                    messagebox.showerror(
                        "Fingerprint generation failed", str(update[1]), parent=dialog
                    )
                    status.configure(text="Generation failed.")
                    return
                result = update[1]
                status.configure(
                    text=f"Done · fingerprinted {result['fingerprinted']} · "
                         f"unchanged {result['unchanged']} · skipped {result['skipped']}"
                         + (" · canceled; completed work was kept." if result["cancelled"] else "")
                )
                self.status.set(
                    f"Image fingerprinting complete: {result['fingerprinted']} updated, "
                    f"{result['unchanged']} unchanged, {result['skipped']} skipped."
                )
                if hasattr(self, "refresh"):
                    self.refresh()
                buttons.children["close"].configure(text="Close")

            _schedule_owned_callback(dialog, 100, poll)

        ttk.Button(buttons, text="Generate", command=start_generation).pack(side="left")
        ttk.Button(buttons, text="Cancel / close", name="close", command=finish_dialog).pack(
            side="left", padx=(8, 0)
        )
        self._bind_responsive_toolbar(buttons, minimum_cell_width=150)
        dialog.bind("<Escape>", lambda _event: finish_dialog())
        self._fingerprint_generation_dialog = dialog
        dialog.bind("<Destroy>", lambda event: (
            setattr(self, "_fingerprint_generation_dialog", None)
            if event.widget is dialog else None
        ), add="+")
        dialog.grab_set()
        if automatic:
            _schedule_owned_callback(dialog, 0, start_generation)

    def open_lod_review(self, texture_id: str | None = None) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showerror(
                "LOD review unavailable", "LOD review requires the SQLite working catalog.",
                parent=self.root,
            )
            return
        if texture_id is None:
            selected = list(dict.fromkeys(
                list(getattr(self, "_selected_texture_ids", set()))
                + list(getattr(self, "_gallery_selection", set()))
            ))
            texture_id = selected[0] if selected else getattr(self, "_detail_id", None)
        reference = database.get_texture(texture_id) if texture_id else None
        if reference is None:
            messagebox.showinfo(
                "Select a texture", "Select a texture before reviewing possible LODs.",
                parent=self.root,
            )
            return
        initially_selected_ids = list(dict.fromkeys(
            [texture_id]
            + list(getattr(self, "_selected_texture_ids", set()))
            + list(getattr(self, "_gallery_selection", set()))
            + list(self.table.selection() if self.table.winfo_exists() else ())
        ))
        manual_members = [
            member_id for member_id in initially_selected_ids
            if (member := database.get_texture(member_id)) is not None
            and member["game_id"] == reference["game_id"]
        ]
        reference_path = reference.get("path", "")
        if not reference_path or not Path(reference_path).is_file():
            reference_path = next(
                (
                    version["local_path"] for version in database.file_versions(texture_id)
                    if version["available"] and Path(version["local_path"]).is_file()
                ),
                "",
            )

        dialog = tk.Toplevel(self.root)
        dialog.title(f"LOD family review · {reference['file_name']}")
        dialog.geometry("1120x820")
        dialog.minsize(850, 640)
        dialog.transient(self.root)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(2, weight=2)
        dialog.rowconfigure(4, weight=1)
        alive = threading.Event()
        alive.set()
        cancel_event = threading.Event()
        dialog.bind(
            "<Destroy>",
            lambda event: (alive.clear(), cancel_event.set())
            if event.widget is dialog else None,
            add="+",
        )

        heading = ttk.Frame(dialog, padding=10)
        heading.grid(row=0, column=0, sticky="ew")
        heading.columnconfigure(0, weight=1)
        ttk.Label(
            heading,
            text=(
                f"{reference['game']} · {reference['game_serial']} · "
                f"{reference['region'] or 'region unspecified'} · "
                f"{reference['revision'] or 'revision unspecified'}\n"
                f"{reference['pcsx2_identifier']} · {reference['file_name']}"
            ),
            justify="left",
        ).grid(row=0, column=0, sticky="w")
        status_var = tk.StringVar(value="Suggestions are computed from indexed local fingerprints.")
        ttk.Label(heading, textvariable=status_var).grid(row=1, column=0, sticky="w", pady=(5, 0))
        ttk.Button(heading, text="Refresh suggestions", command=lambda: load_candidates()).grid(
            row=0, column=1, rowspan=2, padx=(8, 0)
        )

        candidate_frame = ttk.Frame(dialog, padding=(10, 0, 10, 6))
        candidate_frame.grid(row=2, column=0, sticky="nsew")
        candidate_frame.columnconfigure(0, weight=1)
        candidate_frame.rowconfigure(0, weight=1)
        columns = ("confidence", "resolution", "scale", "target", "explanation")
        candidate_table = ttk.Treeview(
            candidate_frame, columns=columns, show="headings", selectmode="extended",
        )
        for column, title, width in (
            ("confidence", "Confidence", 90), ("resolution", "Resolution", 100),
            ("scale", "Scale", 65), ("target", "Replacement target / file", 250),
            ("explanation", "Evidence and cautions", 480),
        ):
            candidate_table.heading(column, text=title)
            candidate_table.column(column, width=width, minwidth=65, stretch=column in (
                "target", "explanation",
            ))
        candidate_table.grid(row=0, column=0, sticky="nsew")
        self._bind_copy_menu(candidate_table)
        candidate_scroll = ttk.Scrollbar(
            candidate_frame, orient="vertical", command=candidate_table.yview,
        )
        candidate_scroll.grid(row=0, column=1, sticky="ns")
        candidate_table.configure(yscrollcommand=candidate_scroll.set)
        results_by_id: dict[str, dict[str, Any]] = {}

        comparison = ttk.Frame(dialog, padding=(10, 2, 10, 8))
        comparison.grid(row=3, column=0, sticky="ew")
        comparison.columnconfigure(0, weight=1)
        comparison.columnconfigure(1, weight=1)
        ttk.Label(comparison, text="Reference texture").grid(row=0, column=0)
        ttk.Label(comparison, text="Selected candidate").grid(row=0, column=1)
        reference_preview = ttk.Label(
            comparison, text="No local reference image", anchor="center", relief="groove",
        )
        reference_preview.grid(row=1, column=0, sticky="ew", padx=(0, 5))
        candidate_preview = ttk.Label(
            comparison, text="Select a suggestion to compare", anchor="center",
            relief="groove",
        )
        candidate_preview.grid(row=1, column=1, sticky="ew", padx=(5, 0))
        reference_info = tk.StringVar(value="")
        candidate_info = tk.StringVar(value="")
        ttk.Label(comparison, textvariable=reference_info).grid(row=2, column=0)
        ttk.Label(comparison, textvariable=candidate_info).grid(row=2, column=1)
        ttk.Label(comparison, text="Transparency background").grid(row=3, column=0, sticky="e")
        background_var = tk.StringVar(value="checkerboard")
        ttk.Combobox(
            comparison, textvariable=background_var, values=("checkerboard", "black", "white"),
            state="readonly", width=16,
        ).grid(row=3, column=1, sticky="w")
        ttk.Label(comparison, text="Preview zoom").grid(row=4, column=0, sticky="e")
        zoom_var = tk.IntVar(value=1)
        ttk.Spinbox(
            comparison, from_=1, to=4, increment=1, textvariable=zoom_var, width=5,
        ).grid(row=4, column=1, sticky="w")
        evidence_var = tk.StringVar(value="Similar appearance is evidence only, not proof of an LOD.")
        ttk.Label(dialog, textvariable=evidence_var, padding=(10, 0, 10, 6),
                  wraplength=1060).grid(row=4, column=0, sticky="ew")

        family_panel = ttk.LabelFrame(dialog, text="Confirmed family · shared documentation", padding=8)
        family_panel.grid(row=5, column=0, sticky="ew", padx=10, pady=(0, 8))
        family_panel.columnconfigure(1, weight=1)
        family_label_to_id: dict[str, str | None] = {"Create new family": None}
        family_var = tk.StringVar(value="Create new family")
        family_picker = ttk.Combobox(
            family_panel, textvariable=family_var, state="readonly", width=36,
            values=("Create new family",),
        )
        family_picker.grid(row=0, column=0, sticky="w", padx=(0, 8))
        name_var = tk.StringVar(value=f"{Path(reference['file_name']).stem} LOD family")
        description_var = tk.StringVar(value="")
        ttk.Label(family_panel, text="Family name").grid(row=0, column=1, sticky="w")
        ttk.Entry(family_panel, textvariable=name_var).grid(
            row=0, column=2, sticky="ew", padx=(5, 0),
        )
        ttk.Label(family_panel, text="Shared description").grid(row=1, column=1, sticky="w")
        ttk.Entry(family_panel, textvariable=description_var).grid(
            row=1, column=2, sticky="ew", padx=(5, 0),
        )
        ttk.Label(family_panel, text="Members").grid(row=2, column=0, sticky="nw", pady=(6, 0))
        member_list = tk.Listbox(family_panel, height=3, exportselection=False)
        member_list.grid(row=2, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Label(family_panel, text="Shared categories").grid(
            row=3, column=0, sticky="nw", pady=(6, 0),
        )
        category_rows = database.categories()
        category_labels = {
            f"{item['name']} ({item['id']})": item["id"] for item in category_rows
        }
        category_label_to_id = {
            identifier: label for label, identifier in category_labels.items()
        }
        family_category_list = tk.Listbox(
            family_panel, height=3, selectmode="extended", exportselection=False,
        )
        family_category_list.grid(
            row=3, column=1, columnspan=2, sticky="ew", pady=(6, 0),
        )
        for label in category_labels:
            family_category_list.insert("end", label)
        ttk.Label(family_panel, text="Shared tags").grid(
            row=4, column=0, sticky="w", pady=(6, 0),
        )
        tags_var = tk.StringVar(value="")
        ttk.Entry(family_panel, textvariable=tags_var).grid(
            row=4, column=1, columnspan=2, sticky="ew", pady=(6, 0),
        )
        family_members: list[str] = list(manual_members)

        def display_members() -> None:
            member_list.delete(0, "end")
            for member_id in family_members:
                record = database.get_texture(member_id)
                if record:
                    member_list.insert(
                        "end", f"{record['file_name']} · {record['pcsx2_identifier']}"
                    )

        def load_family_members(_event: Any = None) -> None:
            family_id = family_label_to_id.get(family_var.get())
            family_members.clear()
            if family_id is None:
                family_members.extend(manual_members)
                name_var.set(f"{Path(reference['file_name']).stem} LOD family")
                description_var.set("")
                family_category_list.selection_clear(0, "end")
                tags_var.set("")
            else:
                family = database.get_entity(family_id)
                if family:
                    family_members.extend(
                        item["id"] for item in database.lod_family_members(family_id)
                    )
                    name_var.set(family["name"])
                    description_var.set(family["description"])
                    family_category_list.selection_clear(0, "end")
                    selected_categories = {
                        item["id"] for item in family["categories"]
                    }
                    for index, label in enumerate(category_labels):
                        if category_labels[label] in selected_categories:
                            family_category_list.selection_set(index)
                    tags = family["metadata"].get("tags", [])
                    tags_var.set(
                        ", ".join(tag for tag in tags if isinstance(tag, str))
                        if isinstance(tags, list) else ""
                    )
            display_members()

        def refresh_families(select_id: str | None = None) -> None:
            family_label_to_id.clear()
            family_label_to_id["Create new family"] = None
            labels = ["Create new family"]
            for family in database.lod_families_for_texture(texture_id):
                label = f"{family['name']} · {family['id'][:8]}"
                family_label_to_id[label] = family["id"]
                labels.append(label)
                if family["id"] == select_id:
                    family_var.set(label)
            if not select_id:
                family_var.set(labels[0])
            family_picker.configure(values=labels)
            load_family_members()

        def add_selected_members() -> None:
            for candidate_id in dict.fromkeys(
                [*manual_members, *candidate_table.selection()]
            ):
                if candidate_id not in family_members:
                    family_members.append(candidate_id)
            display_members()

        def remove_selected_members() -> None:
            indexes = set(member_list.curselection())
            family_members[:] = [
                member for index, member in enumerate(family_members) if index not in indexes
            ]
            display_members()

        def save_family() -> None:
            family_id = family_label_to_id.get(family_var.get())
            token = database.create_catalog_undo_capture()
            try:
                saved_id = database.save_lod_family(
                    family_members, name_var.get(), description_var.get(),
                    family_id=family_id,
                    category_ids=[
                        category_labels[family_category_list.get(index)]
                        for index in family_category_list.curselection()
                    ],
                    tags=[
                        item.strip() for item in tags_var.get().split(",")
                        if item.strip()
                    ],
                )
                if not self._push_sqlite_catalog_capture("LOD family edit", token):
                    status_var.set("No family changes to save.")
                    return
            except (ValueError, sqlite3.Error) as error:
                database.discard_catalog_undo_capture(token)
                messagebox.showerror("Could not save LOD family", str(error), parent=dialog)
                return
            self.clear_details()
            self.refresh()
            search_marker["value"] = (
                database.connection.total_changes,
                database.connection.execute("PRAGMA data_version").fetchone()[0],
            )
            status_var.set("Confirmed family saved. Individual texture documentation was preserved.")
            refresh_families(saved_id)

        def open_family_documentation() -> None:
            family_id = family_label_to_id.get(family_var.get())
            if family_id is None:
                status_var.set("Save the family before editing its encyclopedia documentation.")
                return
            if database.get_entity(family_id) is None:
                status_var.set("The selected LOD family no longer exists.")
                return
            self.open_encyclopedia()
            self._encyclopedia_open_entity(family_id)

        def reject_selected() -> None:
            selected_candidates = list(candidate_table.selection())
            if not selected_candidates:
                return
            token = database.create_catalog_undo_capture()
            try:
                for candidate_id in selected_candidates:
                    database.reject_lod_candidate(texture_id, candidate_id)
                self._push_sqlite_catalog_capture("Reject LOD suggestions", token)
            except (ValueError, sqlite3.Error) as error:
                database.discard_catalog_undo_capture(token)
                messagebox.showerror("Could not reject suggestions", str(error), parent=dialog)
                return
            self.clear_details()
            self.refresh()
            search_marker["value"] = (
                database.connection.total_changes,
                database.connection.execute("PRAGMA data_version").fetchone()[0],
            )
            load_candidates()
            status_var.set(f"Saved {len(selected_candidates)} persistent rejection(s).")

        ttk.Button(
            family_panel, text="Add selected catalog textures / suggestions",
            command=add_selected_members,
        ).grid(row=5, column=1, sticky="w", pady=(6, 0))
        ttk.Button(
            family_panel, text="Remove selected member", command=remove_selected_members,
        ).grid(row=5, column=1, sticky="e", pady=(6, 0))
        ttk.Button(family_panel, text="Save family", command=save_family).grid(
            row=5, column=2, sticky="e", pady=(6, 0),
        )
        ttk.Button(
            family_panel, text="Reject selected suggestion(s)", command=reject_selected,
        ).grid(row=5, column=0, sticky="w", pady=(6, 0))
        ttk.Button(
            family_panel, text="Open family documentation in Encyclopedia",
            command=open_family_documentation,
        ).grid(row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))

        candidate_table.bind("<<TreeviewSelect>>", lambda _event: show_candidate())
        family_picker.bind("<<ComboboxSelected>>", load_family_members)
        background_var.trace_add("write", lambda *_args: show_candidate())
        zoom_var.trace_add("write", lambda *_args: show_candidate())

        search_queue: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=1)
        preview_queue: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=4)
        preview_generation = {"value": 0}
        photos: dict[str, Any] = {"reference": None, "candidate": None}
        search_state = {"busy": False, "started": False}
        search_marker = {"value": (
            database.connection.total_changes,
            database.connection.execute("PRAGMA data_version").fetchone()[0],
        )}

        def candidate_details(candidate: dict[str, Any]) -> str:
            lines = [
                f"{candidate['confidence'].title()} confidence ({candidate['confidence_score']}%)",
                *candidate["lod_explanation"],
                "Review carefully: mipmaps, resized replacements, animation frames and "
                "regional variants can resemble LODs.",
            ]
            return " · ".join(lines)

        def show_candidate(_event: Any = None) -> None:
            selection = candidate_table.selection()
            if not selection:
                return
            candidate = results_by_id.get(selection[0])
            if candidate is None:
                return
            candidate_info.set(
                f"Resolution: {candidate['image_info'].get('width')} × "
                f"{candidate['image_info'].get('height')} · "
                f"{candidate['record']['image_format'] or 'unknown format'} · "
                f"Transparency: {'present' if candidate['image_info'].get('characteristics', {}).get('alpha_min', 255) < 255 else 'none'}"
            )
            evidence_var.set(candidate_details(candidate))
            preview_generation["value"] += 1
            generation = preview_generation["value"]
            try:
                zoom = max(1, min(4, int(zoom_var.get())))
            except (ValueError, tk.TclError):
                zoom = 1
            size = 160 * zoom
            background = background_var.get()

            def preview_worker() -> None:
                from PIL import ImageDraw

                def render(path: str) -> bytes | None:
                    if not path:
                        return None
                    try:
                        image_path = Path(path)
                        if image_path.stat().st_size > MAX_THUMBNAIL_BYTES:
                            return None
                        with image_path.open("rb") as stream:
                            data = stream.read(MAX_THUMBNAIL_BYTES + 1)
                        if len(data) > MAX_THUMBNAIL_BYTES:
                            return None
                        image, _metadata = decode_image_bytes(data, image_name=image_path.name)
                        try:
                            if background == "checkerboard":
                                base = Image.new("RGBA", image.size, (255, 255, 255, 255))
                                draw = ImageDraw.Draw(base)
                                tile = 12
                                for y in range(0, image.height, tile):
                                    for x in range(0, image.width, tile):
                                        if (x // tile + y // tile) % 2:
                                            draw.rectangle(
                                                (x, y, x + tile - 1, y + tile - 1),
                                                fill=(205, 205, 205, 255),
                                            )
                            else:
                                color = 0 if background == "black" else 255
                                base = Image.new("RGBA", image.size, (color, color, color, 255))
                            composed = Image.alpha_composite(base, image)
                            base.close()
                            composed.thumbnail((size, size))
                            output = io.BytesIO()
                            composed.save(output, format="PNG")
                            composed.close()
                            return base64.b64encode(output.getvalue())
                        finally:
                            image.close()
                    except (OSError, ValueError, EOFError, SyntaxError, NotImplementedError):
                        return None

                left, right = render(reference_path), render(candidate.get("local_path", ""))
                try:
                    preview_queue.put_nowait((generation, left, right))
                except queue.Full:
                    pass

            threading.Thread(
                target=preview_worker, name="lod-comparison-preview", daemon=True,
            ).start()

        def load_candidates() -> None:
            if search_state["busy"] or not dialog.winfo_exists():
                return
            search_state["busy"] = True
            search_state["started"] = True
            status_var.set("Searching indexed fingerprints in the same game release…")
            for row in candidate_table.get_children():
                candidate_table.delete(row)
            results_by_id.clear()
            filename = database.filename

            def search_worker() -> None:
                try:
                    with SQLiteCatalog.open_reader(filename) as reader:
                        rows = reader.suggest_lod_candidates(
                            texture_id, cancel_event=cancel_event,
                        )
                    search_queue.put_nowait(("done", rows))
                except Exception as error:
                    try:
                        search_queue.put_nowait(("error", error))
                    except queue.Full:
                        pass

            threading.Thread(
                target=search_worker, name="lod-candidate-review", daemon=True,
            ).start()

        def set_preview(label: Any, encoded: bytes | None, empty: str, key: str) -> None:
            photos[key] = None
            if encoded is None:
                label.configure(image="", text=empty)
                return
            try:
                photo = tk.PhotoImage(data=encoded)
            except (OSError, tk.TclError):
                label.configure(image="", text="Preview unavailable")
                return
            photos[key] = photo
            label.configure(image=photo, text="")

        def poll() -> None:
            if not dialog.winfo_exists():
                return
            try:
                kind, payload = search_queue.get_nowait()
                search_state["busy"] = False
                current = self._active_sqlite_catalog()
                if current is not database or (
                    database.connection.total_changes,
                    database.connection.execute("PRAGMA data_version").fetchone()[0],
                ) != search_marker["value"]:
                    status_var.set("Catalog changed; refresh LOD suggestions.")
                elif kind == "error":
                    status_var.set(str(payload))
                else:
                    for index, candidate in enumerate(payload):
                        record = candidate["record"]
                        width = candidate["image_info"].get("width", "?")
                        height = candidate["image_info"].get("height", "?")
                        candidate_table.insert(
                            "", "end", iid=candidate["texture_id"],
                            values=(
                                f"{candidate['confidence']} · {candidate['confidence_score']}%",
                                f"{width} × {height}", f"{candidate['resolution_scale']}×",
                                f"{record['pcsx2_identifier']} · {record['file_name']}",
                                "; ".join(candidate["lod_explanation"]),
                            ),
                        )
                        results_by_id[candidate["texture_id"]] = candidate
                    status_var.set(
                        f"{len(payload)} reviewable candidate(s). No relationship is confirmed automatically."
                    )
                    if payload:
                        candidate_table.selection_set(payload[0]["texture_id"])
                        show_candidate()
                    else:
                        evidence_var.set(
                            "No candidates met the visual, aspect-ratio and resolution filters. "
                            "Generate fingerprints or inspect other textures manually."
                        )
            except queue.Empty:
                pass
            try:
                generation, left, right = preview_queue.get_nowait()
                if generation == preview_generation["value"]:
                    reference_info.set(
                        f"Resolution: {reference.get('width') or '?'} × "
                        f"{reference.get('height') or '?'}"
                    )
                    set_preview(reference_preview, left, "No local reference image", "reference")
                    selected = candidate_table.selection()
                    candidate = results_by_id.get(selected[0]) if selected else None
                    set_preview(
                        candidate_preview, right,
                        "No local candidate image", "candidate",
                    )
                    if candidate:
                        candidate_info.set(
                            f"Resolution: {candidate['image_info'].get('width')} × "
                            f"{candidate['image_info'].get('height')} · "
                            f"{candidate['record']['image_format'] or 'unknown format'}"
                        )
            except queue.Empty:
                pass
            if alive.is_set():
                _schedule_owned_callback(dialog, 80, poll)

        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        refresh_families()
        display_members()
        dialog.grab_set()
        load_candidates()
        _schedule_owned_callback(dialog, 80, poll)

    def open_reverse_image_search(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showerror(
                "Image search unavailable",
                "Reverse image search requires the SQLite working catalog.",
                parent=self.root,
            )
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Local reverse image search")
        dialog.geometry("1020x690")
        dialog.minsize(800, 560)
        dialog.transient(self.root)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(3, weight=1)
        path_var = tk.StringVar()
        state = {"reference_id": None, "selected_path": ""}
        reference_fingerprints: dict[str, Any] | None = None
        reference_preview: bytes | None = None
        query_offset = 0
        query_total = 0
        result_map: dict[str, dict[str, Any]] = {}
        photo_refs: dict[str, Any] = {"reference": None, "match": None}
        job_queue: queue.Queue[tuple[Any, ...]] = queue.Queue(maxsize=1)
        search_progress: queue.Queue[tuple[int, int]] = queue.Queue(maxsize=1)
        search_cancel = threading.Event()
        worker_active = {"value": False}
        search_worker_done = threading.Event()
        search_worker_done.set()
        search_cache_directory = tempfile.TemporaryDirectory(
            prefix="ps2tdb-reverse-search-"
        )
        cache_cleanup_pending = {"value": False}

        def cancel_search(_event: Any = None) -> None:
            search_cancel.set()
            if search_worker_done.is_set():
                search_cache_directory.cleanup()
            else:
                cache_cleanup_pending["value"] = True

        dialog.bind("<Destroy>", lambda event: cancel_search()
                    if event.widget is dialog else None, add="+")

        path_row = ttk.Frame(dialog, padding=10)
        path_row.grid(row=0, column=0, sticky="ew")
        path_row.columnconfigure(0, weight=1)
        path_entry = ttk.Entry(path_row, textvariable=path_var)
        path_entry.grid(row=0, column=0, sticky="ew")

        def browse_reference() -> None:
            filename = filedialog.askopenfilename(
                title="Choose local reference image",
                filetypes=(("Supported images", "*.png *.gif *.dds *.jpg *.jpeg *.bmp *.tga *.webp *.tif *.tiff"),
                           ("All files", "*.*")),
                parent=dialog,
            )
            if filename:
                state["selected_path"] = ""
                path_var.set(filename)
                state["reference_id"] = None

        def selected_reference() -> tuple[str | None, str | None]:
            ids = list(dict.fromkeys(
                list(getattr(self, "_selected_texture_ids", set()))
                + list(getattr(self, "_gallery_selection", set()))
            ))
            if not ids and getattr(self, "_detail_id", None):
                ids = [self._detail_id]
            if not ids:
                return None, None
            record = database.get_texture(ids[0])
            if record is None:
                return None, None
            candidates = [record.get("path", "")]
            candidates.extend(
                item["local_path"] for item in database.file_versions(ids[0])
                if item["available"]
            )
            path = next((candidate for candidate in candidates if candidate and Path(candidate).is_file()), "")
            return ids[0], path

        def use_selected_reference() -> None:
            texture_id, path = selected_reference()
            if not path:
                messagebox.showinfo(
                    "No local image", "Select a texture with an available local image.",
                    parent=dialog,
                )
                return
            state["selected_path"] = path
            path_var.set(path)
            state["reference_id"] = texture_id

        _trace_owned_variable(
            dialog, path_var, "write",
            lambda *_args: state.update(reference_id=None)
            if path_var.get() != state["selected_path"] else None,
        )
        ttk.Button(path_row, text="Choose image…", command=browse_reference).grid(
            row=0, column=1, padx=(8, 0)
        )
        ttk.Button(path_row, text="Use selected texture", command=use_selected_reference).grid(
            row=0, column=2, padx=(8, 0)
        )
        self._attach_tooltip(
            path_entry,
            "Choose a local image, or use the selected texture's available local version.",
        )
        filters = ttk.Frame(dialog, padding=(10, 0, 10, 8))
        filters.grid(row=1, column=0, sticky="ew")
        filters.columnconfigure(1, weight=1)
        ttk.Label(filters, text="Game serial").grid(row=0, column=0, sticky="w")
        serial_var = tk.StringVar()
        ttk.Entry(filters, textvariable=serial_var, width=14).grid(
            row=0, column=1, sticky="w", padx=(5, 10)
        )
        ttk.Label(filters, text="Region").grid(row=0, column=2, sticky="w")
        region_var = tk.StringVar()
        ttk.Entry(filters, textvariable=region_var, width=12).grid(
            row=0, column=3, sticky="w", padx=(5, 10)
        )
        ttk.Label(filters, text="Revision").grid(row=0, column=4, sticky="w")
        revision_var = tk.StringVar()
        ttk.Entry(filters, textvariable=revision_var, width=10).grid(
            row=0, column=5, sticky="w", padx=(5, 10)
        )
        ttk.Label(filters, text="Image").grid(row=0, column=6, sticky="w")
        role_var = tk.StringVar(value="any")
        role_picker = ttk.Combobox(
            filters, textvariable=role_var, state="readonly", width=12,
            values=("any", "original", "replacement"),
        )
        role_picker.grid(row=0, column=7, sticky="w", padx=(5, 10))
        ttk.Label(filters, text="Max visual distance").grid(row=0, column=8, sticky="w")
        distance_var = tk.StringVar(value="14")
        ttk.Spinbox(
            filters, from_=0, to=64, textvariable=distance_var, width=4,
        ).grid(row=0, column=9, sticky="w", padx=(5, 0))
        self._attach_tooltip(
            role_picker, "Filter candidate fingerprints by original or replacement image role."
        )

        status_var = tk.StringVar(value="Search uses local fingerprints only.")
        ttk.Label(dialog, textvariable=status_var, padding=(10, 0, 10, 6)).grid(
            row=2, column=0, sticky="w"
        )
        results_frame = ttk.Frame(dialog, padding=(10, 0, 10, 6))
        results_frame.grid(row=3, column=0, sticky="nsew")
        results_frame.columnconfigure(0, weight=1)
        results_frame.rowconfigure(0, weight=1)
        columns = ("similarity", "game", "release", "target", "image_role", "evidence")
        table = ttk.Treeview(results_frame, columns=columns, show="headings", height=11)
        headings = {
            "similarity": ("Similarity", 90),
            "game": ("Game", 175),
            "release": ("Release", 120),
            "target": ("Replacement target / filename", 240),
            "image_role": ("Image", 90),
            "evidence": ("Match evidence", 285),
        }
        for column, (heading, width) in headings.items():
            table.heading(column, text=heading)
            table.column(column, width=width, minwidth=70, stretch=column in ("game", "target", "evidence"))
        table.grid(row=0, column=0, sticky="nsew")
        self._bind_copy_menu(table)
        scrollbar = ttk.Scrollbar(results_frame, orient="vertical", command=table.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        table.configure(yscrollcommand=scrollbar.set)

        preview_frame = ttk.Frame(dialog, padding=(10, 4, 10, 8))
        preview_frame.grid(row=4, column=0, sticky="ew")
        for index in range(2):
            preview_frame.columnconfigure(index, weight=1)
        ttk.Label(preview_frame, text="Reference image").grid(row=0, column=0)
        ttk.Label(preview_frame, text="Selected match").grid(row=0, column=1)
        reference_preview_label = ttk.Label(
            preview_frame, text="Choose an image to begin", anchor="center",
            relief="groove", width=42,
        )
        reference_preview_label.grid(row=1, column=0, sticky="ew", padx=(0, 6))
        match_preview_label = ttk.Label(
            preview_frame, text="No local match image", anchor="center",
            relief="groove", width=42,
        )
        match_preview_label.grid(row=1, column=1, sticky="ew", padx=(6, 0))
        reference_info_var = tk.StringVar(value="Resolution: unknown")
        match_info_var = tk.StringVar(value="Resolution: unknown")
        ttk.Label(preview_frame, textvariable=reference_info_var).grid(row=2, column=0)
        ttk.Label(preview_frame, textvariable=match_info_var).grid(row=2, column=1)
        evidence_var = tk.StringVar(value="Similarity is evidence only; it never merges records.")
        ttk.Label(dialog, textvariable=evidence_var, padding=(10, 0, 10, 4)).grid(
            row=5, column=0, sticky="ew"
        )
        footer = ttk.Frame(dialog, padding=10)
        footer.grid(row=6, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        footer_status = ttk.Label(footer, text="")
        footer_status.grid(row=0, column=0, sticky="w")
        buttons = ttk.Frame(footer)
        buttons.grid(row=0, column=1, sticky="e")
        search_button = ttk.Button(buttons, text="Search", command=lambda: start_search(0, True))
        search_button.pack(side="left")
        previous_button = ttk.Button(buttons, text="← Previous", state="disabled",
                                     command=lambda: start_search(max(0, query_offset - 25), False))
        previous_button.pack(side="left", padx=(8, 0))
        next_button = ttk.Button(buttons, text="Next →", state="disabled",
                                 command=lambda: start_search(query_offset + 25, False))
        next_button.pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(
            side="left", padx=(8, 0)
        )
        ttk.Button(buttons, text="Cancel search", command=cancel_search).pack(
            side="left", padx=(8, 0)
        )

        def set_image_preview(
            label: Any, encoded: bytes | None, empty_text: str, preview_key: str,
        ) -> None:
            photo_refs[preview_key] = None
            if encoded is None:
                label.configure(image="", text=empty_text)
                return
            try:
                image = tk.PhotoImage(data=encoded)
            except (OSError, tk.TclError):
                label.configure(image="", text="Preview unavailable")
                return
            photo_refs[preview_key] = image
            label.configure(image=image, text="")

        def selected_result(_event: Any = None) -> None:
            selection = table.selection()
            if not selection:
                return
            item = result_map.get(selection[0])
            if item is None:
                return
            set_image_preview(
                match_preview_label, item.get("preview"),
                "Matching record has no local image", "match",
            )
            match_info_var.set(image_info_text(item.get("image_info", {})))
            evidence_var.set(
                f"{item['record']['game']} · {item['record']['file_name']} · "
                f"{'; '.join(item['evidence'])}. Different resolutions can be LODs, "
                "mipmaps or resized replacements; similarity does not prove identity."
            )

        def image_info_text(info: dict[str, Any]) -> str:
            width, height = info.get("width"), info.get("height")
            resolution = f"{width} × {height}" if width and height else "unknown"
            alpha_min = info.get("characteristics", {}).get("alpha_min")
            transparency = (
                "unknown" if not isinstance(alpha_min, int)
                else "present" if alpha_min < 255 else "none"
            )
            return f"Resolution: {resolution} · Transparency: {transparency}"

        table.bind("<<TreeviewSelect>>", selected_result)

        def start_search(offset: int, compute_reference: bool) -> None:
            nonlocal reference_fingerprints, reference_preview, query_offset, query_total
            if worker_active["value"]:
                return
            path = path_var.get().strip()
            if not path or not Path(path).is_file():
                messagebox.showerror(
                    "Reference image required",
                    "Choose an image file or use a selected texture with a local image.",
                    parent=dialog,
                )
                return
            try:
                max_distance = int(distance_var.get())
                if not 0 <= max_distance <= 64:
                    raise ValueError
            except ValueError:
                messagebox.showerror(
                    "Invalid threshold", "Visual distance must be between 0 and 64.",
                    parent=dialog,
                )
                return
            if compute_reference:
                reference_fingerprints = None
            worker_active["value"] = True
            search_worker_done.clear()
            search_cancel.clear()
            search_filename = database.filename
            search_marker = (
                database.connection.total_changes,
                database.connection.execute("PRAGMA data_version").fetchone()[0],
            )
            search_button.configure(state="disabled")
            previous_button.configure(state="disabled")
            next_button.configure(state="disabled")
            status_var.set("Fingerprinting the reference and searching SQLite…")
            filters_value = {
                "game_serial": serial_var.get().strip(),
                "region": region_var.get().strip(),
                "revision": revision_var.get().strip(),
                "image_role": role_var.get(),
                "max_hamming": max_distance,
                "offset": offset,
                "exclude_texture_id": state["reference_id"] or "",
            }

            def worker() -> None:
                try:
                    local_reference = fingerprint_file(path) if compute_reference else reference_fingerprints
                    local_preview = None
                    try:
                        stat = Path(path).stat()
                        if stat.st_size <= MAX_THUMBNAIL_BYTES:
                            data = Path(path).read_bytes()
                            if len(data) <= MAX_THUMBNAIL_BYTES:
                                local_preview, _metadata = _decode_preview_bytes(data, 160)
                    except (OSError, ValueError, EOFError, SyntaxError, NotImplementedError,
                            struct.error, Image.DecompressionBombError):
                        pass
                    def progress(done: int, total: int) -> None:
                        try:
                            search_progress.put_nowait((done, total))
                        except queue.Full:
                            pass

                    with SQLiteCatalog.open_reader(search_filename) as worker_catalog:
                        worker_catalog.connection.execute("BEGIN")
                        search_results = worker_catalog.search_similar_textures(
                            local_reference, limit=25, cancel_event=search_cancel,
                            progress_callback=progress,
                            result_cache_path=Path(search_cache_directory.name) / "results.sqlite",
                            result_cache_token=repr((search_filename, search_marker)),
                            **filters_value
                        )
                    for item in search_results["results"]:
                        item["preview"] = None
                        local_path = item.get("local_path", "")
                        if item.get("local_image_available") and local_path:
                            try:
                                stat = Path(local_path).stat()
                                if stat.st_size <= MAX_THUMBNAIL_BYTES:
                                    data = Path(local_path).read_bytes()
                                    if len(data) <= MAX_THUMBNAIL_BYTES:
                                        item["preview"], _metadata = _decode_preview_bytes(data, 160)
                            except (OSError, ValueError, EOFError, SyntaxError, NotImplementedError,
                                    struct.error, Image.DecompressionBombError):
                                pass
                    job_queue.put(
                        ("done", path, local_reference, local_preview, offset, search_results)
                    )
                except Exception as error:
                    job_queue.put(("error", error))
                finally:
                    search_worker_done.set()
                    if cache_cleanup_pending["value"]:
                        search_cache_directory.cleanup()

            threading.Thread(
                target=worker, name="local-reverse-image-search", daemon=True,
            ).start()

            def poll() -> None:
                nonlocal reference_fingerprints, reference_preview, query_offset, query_total
                if not dialog.winfo_exists():
                    return
                try:
                    done, total = search_progress.get_nowait()
                    status_var.set(f"Searching fingerprints: {done:,} of {total:,}")
                except queue.Empty:
                    pass
                try:
                    item = job_queue.get_nowait()
                except queue.Empty:
                    _schedule_owned_callback(dialog, 100, poll)
                    return
                worker_active["value"] = False
                search_button.configure(state="normal")
                current_database = self._active_sqlite_catalog()
                if search_cancel.is_set():
                    status_var.set("Search cancelled.")
                    return
                if (
                    path_var.get().strip() != path
                    or serial_var.get().strip() != filters_value["game_serial"]
                    or region_var.get().strip() != filters_value["region"]
                    or revision_var.get().strip() != filters_value["revision"]
                    or role_var.get() != filters_value["image_role"]
                    or distance_var.get().strip() != str(max_distance)
                    or (state["reference_id"] or "") != filters_value["exclude_texture_id"]
                ):
                    status_var.set("Search inputs changed; obsolete results discarded.")
                    return
                if (
                    current_database is not database
                    or database.filename != search_filename
                    or (
                        database.connection.total_changes,
                        database.connection.execute("PRAGMA data_version").fetchone()[0],
                    ) != search_marker
                ):
                    status_var.set("Catalog changed; search again for current results.")
                    return
                if item[0] == "error":
                    status_var.set("Search could not be completed.")
                    messagebox.showerror(
                        "Reverse image search failed", str(item[1]), parent=dialog
                    )
                    return
                _kind, _path, reference_fingerprints, reference_preview, query_offset, results = item
                query_total = results["total"]
                for row_id in table.get_children():
                    table.delete(row_id)
                result_map.clear()
                for index, result in enumerate(results["results"]):
                    record = result["record"]
                    release = " · ".join(
                        part for part in (record["region"], record["revision"]) if part
                    )
                    role = result["image_role"]
                    item_id = f"result-{index}"
                    table.insert(
                        "", "end", iid=item_id,
                        values=(
                            f"{result['similarity']:.1f}%", record["game"], release,
                            f"{record['pcsx2_identifier']} · {record['file_name']}",
                            role, "; ".join(result["evidence"]),
                        ),
                    )
                    result_map[item_id] = result
                set_image_preview(
                    reference_preview_label, reference_preview,
                    "Reference preview unavailable", "reference",
                )
                reference_info_var.set(image_info_text(reference_fingerprints or {}))
                status_var.set(
                    f"{results['total']} matches · page {query_offset // 25 + 1} · "
                    f"{results['candidate_count']} indexed candidates"
                    + (" · candidate limit reached; narrow filters or threshold."
                       if results["candidates_truncated"] else "")
                )
                previous_button.configure(state="normal" if query_offset > 0 else "disabled")
                next_button.configure(
                    state="normal" if query_offset + 25 < query_total else "disabled"
                )
                table.selection_set(table.get_children()[0]) if table.get_children() else None
                if not table.get_children():
                    set_image_preview(
                        match_preview_label, None, "No matching records", "match"
                    )
                    match_info_var.set("Resolution: unknown")
                    evidence_var.set(
                        "No match exceeded the selected threshold. Try a higher distance."
                    )

            _schedule_owned_callback(dialog, 100, poll)

        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.grab_set()

    @staticmethod
    def support_creator() -> None:
        webbrowser.open(
            "https://www.patreon.com/cw/DeadOnTheInside",
            new=2,
            autoraise=True,
        )

    def _encyclopedia_load_related(self) -> None:
        database = self._active_sqlite_catalog()
        entity_id = self._encyclopedia_entity_id
        if database is None or entity_id is None:
            return
        rows, total = database.related_entities_page(
            entity_id, limit=50, offset=self._encyclopedia_related_offset,
        )
        self._encyclopedia_related_rows = rows
        labels = [
            f"{row['name']} · {row['relation_type']} "
            f"({'to' if row['direction'] == 'outgoing' else 'from'})"
            for row in rows
        ]
        self._encyclopedia_related_list["values"] = [
            f"{label} [{row['entity_id']}]" if labels.count(label) > 1 else label
            for label, row in zip(labels, rows)
        ]
        self._encyclopedia_related_list.set("")
        start = self._encyclopedia_related_offset + 1 if total else 0
        self._encyclopedia_related_status.set(
            f"{start}–{min(self._encyclopedia_related_offset + len(rows), total)} of {total}"
        )
        self._encyclopedia_related_total = total

    def _encyclopedia_related_page(self, delta: int) -> None:
        next_offset = max(0, self._encyclopedia_related_offset + delta * 50)
        if next_offset >= getattr(self, "_encyclopedia_related_total", 0):
            return
        self._encyclopedia_related_offset = next_offset
        self._encyclopedia_load_related()

    def _encyclopedia_open_related(self) -> None:
        index = self._encyclopedia_related_list.current()
        rows = getattr(self, "_encyclopedia_related_rows", [])
        if 0 <= index < len(rows):
            self._encyclopedia_open_entity(rows[index]["entity_id"])

    def _encyclopedia_go_back(self) -> None:
        if self._encyclopedia_navigation:
            if not self._encyclopedia_confirm_editor_changes():
                return
            entity_id = self._encyclopedia_navigation.pop()
            query = (
                self._encyclopedia_navigation_queries.pop()
                if self._encyclopedia_navigation_queries else ""
            )
            self._encyclopedia_search_var.set(query)
            self._encyclopedia_search(reset=True)
            self._encyclopedia_open_entity(
                entity_id, remember=False, confirm_editor_changes=False,
            )

    def _encyclopedia_new(self) -> None:
        if not self._encyclopedia_confirm_editor_changes():
            return
        self._encyclopedia_entity_id = None
        self._encyclopedia_summary.set("New entity")
        if not self._encyclopedia_editing:
            self._encyclopedia_toggle_edit()
        self._encyclopedia_name.set("")
        self._encyclopedia_type.set("Other")
        self._encyclopedia_type_label.configure(text="New entity type")
        self._encyclopedia_description.set("")
        self._encyclopedia_aliases.set("")
        self._encyclopedia_game.set("(No game association)")
        self._encyclopedia_entity_info.set("New entity · no metadata saved yet.")
        self._encyclopedia_related_rows = []
        self._encyclopedia_related_list["values"] = []
        self._encyclopedia_related_list.set("")
        self._encyclopedia_related_status.set("No related entities")
        self._encyclopedia_collection.delete(*self._encyclopedia_collection.get_children())
        self._cancel_thumbnail_requests("entity")
        for key in [key for key in self._gallery_cards if key[0] == "entity"]:
            self._gallery_cards.pop(key, None)
        for child in self._encyclopedia_gallery_contents.winfo_children():
            child.destroy()
        self._encyclopedia_collection_status.set("Save the entity before linking textures.")
        self._cancel_thumbnail_requests("entity-detail")
        self._encyclopedia_preview_image = None
        self._set_preview_canvas_text(
            self._encyclopedia_preview, "Select a linked texture."
        )
        self._encyclopedia_clean_editor_state = self._encyclopedia_editor_state()

    def _encyclopedia_selected_game_identity(self) -> tuple[str, str] | None:
        choice = self._encyclopedia_game.get()
        if choice in ("(Keep existing associations)", "(No game association)", ""):
            return None
        return self._encyclopedia_game_identities.get(choice)

    def _encyclopedia_save(self) -> bool:
        database = self._active_sqlite_catalog()
        if database is None:
            return False
        name = self._encyclopedia_name.get().strip()
        entity_type = self._encyclopedia_type.get().strip() or "Other"
        aliases = self._encyclopedia_aliases.get().split(",")
        token = database.create_catalog_undo_capture()
        try:
            identity = self._encyclopedia_selected_game_identity()
            with database.transaction():
                if self._encyclopedia_entity_id is None:
                    entity_id = database.create_entity(
                        name, entity_type, description=self._encyclopedia_description.get(),
                        aliases=aliases, game_identity=identity,
                    )
                    self._encyclopedia_entity_id = entity_id
                else:
                    entity_id = self._encyclopedia_entity_id
                    database.update_entity(
                        entity_id, name=name, entity_type=entity_type,
                        description=self._encyclopedia_description.get(), aliases=aliases,
                    )
                    choice = self._encyclopedia_game.get()
                    if choice != "(Keep existing associations)":
                        database.set_entity_game_identity(entity_id, identity)
            self._push_sqlite_catalog_capture("Save entity", token)
            self._encyclopedia_search(reset=True)
            entity = database.get_entity(entity_id)
            self._encyclopedia_entity_info.set(
                f"{entity['confirmation_status']} · Entity saved. "
                "Search results updated from SQLite."
            )
            self._encyclopedia_load_collection(reset=True)
            self.refresh()
            self._encyclopedia_clean_editor_state = self._encyclopedia_editor_state()
            return True
        except (ValueError, sqlite3.Error) as error:
            database.discard_catalog_undo_capture(token)
            messagebox.showerror("Could not save entity", str(error), parent=self.root)
            return False

    def _encyclopedia_assign_category(self) -> None:
        database = self._active_sqlite_catalog()
        entity_id = getattr(self, "_encyclopedia_entity_id", None)
        category_id = self._encyclopedia_category_ids.get(self._encyclopedia_category.get())
        if database is None or entity_id is None or category_id is None:
            return
        token = database.create_catalog_undo_capture()
        try:
            if database.assign_entity_category(entity_id, category_id):
                self._push_sqlite_catalog_capture("Assign entity category", token)
                self._encyclopedia_open_entity(entity_id, remember=False)
                self.refresh()
            else:
                database.discard_catalog_undo_capture(token)
        except (ValueError, sqlite3.Error) as error:
            database.discard_catalog_undo_capture(token)
            messagebox.showerror("Could not assign category", str(error), parent=self.root)

    def _encyclopedia_classify_selected_texture(self) -> None:
        database = self._active_sqlite_catalog()
        entry = self._selected_entry()
        category_id = self._encyclopedia_category_ids.get(self._encyclopedia_category.get())
        if database is None or entry is None or category_id is None:
            messagebox.showinfo(
                "Choose a texture and category",
                "Select a texture in the main window and a category in the encyclopedia.",
                parent=self.root,
            )
            return
        token = database.create_catalog_undo_capture()
        try:
            database.set_texture_category(entry["id"], category_id)
            self._push_sqlite_catalog_capture("Classify texture", token)
            self.refresh()
        except (ValueError, sqlite3.Error) as error:
            database.discard_catalog_undo_capture(token)
            messagebox.showerror(
                "Could not classify texture", str(error), parent=self.root
            )

    def _encyclopedia_add_relationship(self) -> None:
        database = self._active_sqlite_catalog()
        entity_id = getattr(self, "_encyclopedia_entity_id", None)
        target_id = self._encyclopedia_related_ids.get(self._encyclopedia_related.get())
        relation = self._encyclopedia_relation.get().strip()
        if database is None or entity_id is None or target_id is None:
            messagebox.showinfo(
                "Choose an entity",
                "Save and select one entity, then choose another entity from the search results.",
                parent=self.root,
            )
            return
        token = database.create_catalog_undo_capture()
        try:
            if database.add_entity_relationship(entity_id, target_id, relation):
                self._push_sqlite_catalog_capture("Add entity relationship", token)
                self._encyclopedia_open_entity(entity_id, remember=False)
                self.refresh()
            else:
                database.discard_catalog_undo_capture(token)
        except (ValueError, sqlite3.Error) as error:
            database.discard_catalog_undo_capture(token)
            messagebox.showerror(
                "Could not add relationship", str(error), parent=self.root
            )

    def _encyclopedia_link_selected_texture(self) -> None:
        database = self._active_sqlite_catalog()
        entry = self._selected_entry()
        entity_id = getattr(self, "_encyclopedia_entity_id", None)
        if database is None or entry is None or entity_id is None:
            messagebox.showinfo(
                "Choose a texture and entity",
                "Select a texture in the main window and an entity in the encyclopedia.",
                parent=self.root,
            )
            return
        token = database.create_catalog_undo_capture()
        try:
            database.associate_texture(
                entry["id"], entity_id,
                role=self._encyclopedia_role.get() or "Unspecified",
                usage_context=self._encyclopedia_usage.get(),
                confirmation_status="confirmed",
            )
            self._push_sqlite_catalog_capture("Link texture to entity", token)
            self._encyclopedia_load_collection(reset=True)
            self._encyclopedia_search()
            self.refresh()
        except (ValueError, sqlite3.Error) as error:
            database.discard_catalog_undo_capture(token)
            messagebox.showerror(
                "Could not link texture", str(error), parent=self.root
            )

    def _encyclopedia_load_collection(self, *, reset: bool = False) -> None:
        database = self._active_sqlite_catalog()
        entity_id = getattr(self, "_encyclopedia_entity_id", None)
        if database is None or entity_id is None:
            return
        if (
            getattr(self, "_encyclopedia_inspector_active", False)
            and not self._confirm_detail_draft()
        ):
            previous = getattr(self, "_encyclopedia_collection_filter_state", None)
            if previous is not None:
                nested, context, role, offset = previous
                self._encyclopedia_nested.set(nested)
                self._encyclopedia_context.set(context)
                self._encyclopedia_role_filter.set(role)
                self._encyclopedia_collection_offset = offset
            return
        selected_id = (
            self._detail_id if getattr(self, "_encyclopedia_inspector_active", False)
            else None
        )
        self._cancel_thumbnail_requests("entity-detail")
        self._encyclopedia_preview_image = None
        self._set_preview_canvas_text(
            self._encyclopedia_preview, "Select a linked texture."
        )
        if reset:
            self._encyclopedia_collection_offset = 0
        contexts = database.entity_texture_contexts(
            entity_id, include_nested=self._encyclopedia_nested.get(),
        )
        self._encyclopedia_role_filter_picker.configure(
            values=["All roles", *[item["name"] for item in database.texture_roles()]]
        )
        context = self._encyclopedia_context.get()
        if context != "All uses" and context not in contexts:
            context = "All uses"
            self._encyclopedia_context.set(context)
        self._encyclopedia_context_picker["values"] = ["All uses", *contexts]
        collection_page_size = MAX_GALLERY_ITEMS if self._gallery_entity_view else 50
        rows, count = database.query_entity_textures(
            entity_id,
            include_nested=self._encyclopedia_nested.get(),
            usage_context=None if context == "All uses" else context,
            role=(
                None if self._encyclopedia_role_filter.get() == "All roles"
                else self._encyclopedia_role_filter.get()
            ),
            limit=collection_page_size,
            offset=self._encyclopedia_collection_offset,
        )
        table = self._encyclopedia_collection
        table.delete(*table.get_children())
        for row in rows:
            table.insert(
                "", "end", iid=row["id"],
                values=(
                    row["game"],
                    _texture_display_title(row),
                    " · ".join(filter(None, (row["texture_roles"], row["usage_contexts"]))),
                    "Direct" if row["direct_association"] else "Nested",
                ),
            )
        start = self._encyclopedia_collection_offset + 1 if count else 0
        self._encyclopedia_collection_status.set(
            f"{start}–{min(self._encyclopedia_collection_offset + len(rows), count)} of "
            f"{count:,} textures"
        )
        self._encyclopedia_collection_rows = {row["id"]: row for row in rows}
        self._encyclopedia_collection_filter_state = (
            self._encyclopedia_nested.get(), self._encyclopedia_context.get(),
            self._encyclopedia_role_filter.get(), self._encyclopedia_collection_offset,
        )
        if selected_id and table.exists(selected_id):
            table.selection_set(selected_id)
        elif selected_id:
            self.clear_details()
            self._encyclopedia_inspector_active = False
        if self._gallery_entity_view:
            selected = set(self._encyclopedia_collection.selection())
            self._render_gallery(
                "entity", self._encyclopedia_gallery_contents, rows, selected
            )
        else:
            self._cancel_thumbnail_requests("entity")
            for key in [key for key in self._gallery_cards if key[0] == "entity"]:
                self._gallery_cards.pop(key, None)
            for child in self._encyclopedia_gallery_contents.winfo_children():
                child.destroy()

    def _encyclopedia_collection_page(self, delta: int) -> None:
        database = self._active_sqlite_catalog()
        if database is None or getattr(self, "_encyclopedia_entity_id", None) is None:
            return
        page_size = MAX_GALLERY_ITEMS if self._gallery_entity_view else 50
        new_offset = max(0, self._encyclopedia_collection_offset + delta * page_size)
        if new_offset == self._encyclopedia_collection_offset:
            return
        self._encyclopedia_collection_offset = new_offset
        self._encyclopedia_load_collection()

    def _encyclopedia_preview_selected(self, _event: Any = None) -> None:
        selection = self._encyclopedia_collection.selection()
        if not selection:
            self._cancel_thumbnail_requests("entity-detail")
            self._encyclopedia_preview_image = None
            self._set_preview_canvas_text(
                self._encyclopedia_preview, "Select a linked texture."
            )
            return
        entry = self._encyclopedia_collection_rows.get(selection[0])
        if entry is None:
            return
        self._cancel_thumbnail_requests("entity-detail")
        self._encyclopedia_preview_image = None
        self._queue_local_preview(
            "entity-detail", entry["id"], Path(entry["path"]), 240,
        )

    def _encyclopedia_texture_selected(self, _event: Any = None) -> None:
        self._encyclopedia_preview_selected()
        selection = self._encyclopedia_collection.selection()
        if not selection or not self._encyclopedia_window.winfo_manager():
            return
        if not getattr(self, "_encyclopedia_inspector_active", False):
            if self._detail_draft_dirty() and not self._confirm_detail_draft():
                self._encyclopedia_collection.selection_remove(*selection)
                return
            self._encyclopedia_inspector_active = True
        self.on_select()
        selected = set(self._encyclopedia_collection.selection())
        for texture_id in self._encyclopedia_collection.get_children():
            card = self._gallery_cards.get(("entity", texture_id))
            if card:
                self._style_gallery_card(card, texture_id in selected)

    def _encyclopedia_select_main_texture(self, _event: Any = None) -> None:
        selection = self._encyclopedia_collection.selection()
        if not selection:
            return
        texture_id = selection[0]
        database = self._active_sqlite_catalog()
        if database is None:
            return
        if texture_id != self._detail_id and not self._confirm_detail_draft():
            return
        if not self.table.exists(texture_id):
            offset = database.texture_file_order_offset(texture_id)
            if offset is None:
                messagebox.showinfo(
                    "Texture unavailable", "This texture is no longer in the catalog.",
                    parent=self.root,
                )
                return
            self._suppress_search_refresh = True
            try:
                self.search_var.set("")
                self.game_filter.set("All games")
                self.release_filter.set("All releases")
                self.folder_filter.set("All folders")
                self.dimension_filter.set(DIMENSION_FILTERS[0])
                self.missing_serial_only.set(False)
                self._unclassified_only = False
                self._review_missing_filters = ()
                self._virtual_collection_filter = None
            finally:
                self._suppress_search_refresh = False
            self.sort_column = "file"
            self.sort_descending = False
            self.current_page = offset // self.page_size + 1
            self._selected_texture_ids.clear()
            self._select_all_matching = False
            self.refresh()
        self.root.lift()
        if self.table.exists(texture_id):
            self._selected_texture_ids.clear()
            self.table.selection_set(texture_id)
            self.table.see(texture_id)
            self.on_select()

    def _bind_detail_scrolling(self, widget: Any) -> None:
        if isinstance(widget, tk.Text):
            return
        if not getattr(widget, "_detail_scroll_bound", False):
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                widget.bind(sequence, self._scroll_detail_canvas, add="+")
            widget._detail_scroll_bound = True
        for child in widget.winfo_children():
            self._bind_detail_scrolling(child)

    def _scroll_detail_canvas(self, event: Any) -> str:
        tk_version = str(self.root.tk.call("info", "patchlevel"))
        tk9_x11_wheel = tk_version.startswith("9.") and (
            self.root.tk.call("tk", "windowingsystem") == "x11"
        )
        if event.num == 4 or (tk9_x11_wheel and event.num == 8):
            units = -1
        elif event.num == 5 or (tk9_x11_wheel and event.num == 9):
            units = 1
        else:
            scale = 1 if self.root.tk.call("tk", "windowingsystem") == "aqua" else 120
            accumulated = getattr(self, "_detail_wheel_remainder", 0) - event.delta
            units = int(accumulated / scale)
            self._detail_wheel_remainder = accumulated - units * scale
        if units:
            self.detail_canvas.yview_scroll(units, "units")
        return "break"

    def _attach_tooltip(self, widget: Any, text: str) -> None:
        widget._tooltip_after_id = None
        widget._tooltip_window = None

        def show(_event: Any = None) -> None:
            if widget._tooltip_after_id is not None:
                try:
                    widget.after_cancel(widget._tooltip_after_id)
                except tk.TclError:
                    pass

            def show_tooltip() -> None:
                widget._tooltip_after_id = None
                self._show_tooltip(widget, text)

            widget._tooltip_after_id = _schedule_owned_callback(
                widget, 550, show_tooltip
            )

        def hide(_event: Any = None) -> None:
            if widget._tooltip_after_id is not None:
                try:
                    widget.after_cancel(widget._tooltip_after_id)
                except tk.TclError:
                    pass
                widget._tooltip_after_id = None
            if widget._tooltip_window is not None:
                tooltip_windows = getattr(self, "_tooltip_windows", set())
                tooltip_windows.discard(widget._tooltip_window)
                if widget._tooltip_window.winfo_exists():
                    widget._tooltip_window.destroy()
                widget._tooltip_window = None

        widget.bind("<Enter>", show, add="+")
        widget.bind("<Leave>", hide, add="+")
        widget.bind("<ButtonPress>", hide, add="+")
        widget.bind("<Destroy>", hide, add="+")

    def _show_tooltip(self, widget: Any, text: str) -> None:
        if not widget.winfo_exists():
            return
        tip = tk.Toplevel(widget)
        tip._skip_dialog_position = True
        tip.wm_overrideredirect(True)
        background = "#30343b" if self.dark_mode.get() else "#fff8d5"
        foreground = "#f4f4f4" if self.dark_mode.get() else "#222222"
        label = tk.Label(
            tip, text=text, justify="left", background=background,
            foreground=foreground, relief="solid", borderwidth=1,
            padx=8, pady=5,
            wraplength=max(180, min(360, widget.winfo_screenwidth() - 24)),
        )
        label.pack()
        tip.update_idletasks()
        x = widget.winfo_rootx() + 12
        y = widget.winfo_rooty() + widget.winfo_height() + 4
        width = tip.winfo_reqwidth()
        height = tip.winfo_reqheight()
        try:
            screen_width = widget.winfo_screenwidth()
            screen_height = widget.winfo_screenheight()
            x = max(0, min(x, screen_width - width))
            y = max(0, min(y, screen_height - height))
        except tk.TclError:
            pass
        tip.wm_geometry(f"+{x}+{y}")
        widget._tooltip_window = tip
        tip._tooltip_label = label
        tooltip_windows = getattr(self, "_tooltip_windows", set())
        tooltip_windows.add(tip)
        self._tooltip_windows = tooltip_windows
        widget._tooltip_after_id = None

    def _position_mapped_toplevel(self, event: Any) -> None:
        window = event.widget
        if (
            not isinstance(window, tk.Toplevel)
            or window is self.root
            or getattr(window, "_skip_dialog_position", False)
            or getattr(window, "_ps2tdb_position_scheduled", False)
        ):
            return
        window._ps2tdb_position_scheduled = True
        _schedule_owned_callback(
            window, 0, lambda target=window: self._center_toplevel(target),
        )

    def _center_toplevel(self, window: Any) -> None:
        try:
            if not window.winfo_exists():
                return
            window.update_idletasks()
            screen_width = max(1, int(window.winfo_screenwidth()))
            screen_height = max(1, int(window.winfo_screenheight()))
            frame_safety = 16
            width = min(
                max(1, screen_width - frame_safety),
                max(int(window.winfo_width()), int(window.winfo_reqwidth())),
            )
            height = min(
                max(1, screen_height - frame_safety),
                max(int(window.winfo_height()), int(window.winfo_reqheight())),
            )
            minimum_width, minimum_height = window.wm_minsize()
            window.minsize(
                min(int(minimum_width), width),
                min(int(minimum_height), height),
            )
            owner = window.master
            if owner is not None and owner.winfo_exists():
                owner.update_idletasks()
                x = owner.winfo_rootx() + (owner.winfo_width() - width) // 2
                y = owner.winfo_rooty() + (owner.winfo_height() - height) // 2
            else:
                x = (screen_width - width) // 2
                y = (screen_height - height) // 2
            x = max(0, min(x, screen_width - width))
            y = max(0, min(y, screen_height - height))
            window.geometry(f"{width}x{height}+{x}+{y}")
        except (tk.TclError, TypeError, ValueError):
            return

    def _bind_copy_menu(self, widget: Any, editable: bool = False) -> None:
        treeview_type = getattr(ttk, "Treeview", ()) if ttk is not None else ()
        if isinstance(widget, treeview_type):
            widget.bind(
                "<Button-3>", lambda event: self._treeview_context_menu(event), add="+"
            )
            widget.bind(
                "<Button-2>", lambda event: self._treeview_context_menu(event), add="+"
            )
            widget.bind(
                "<Control-1>", lambda event: self._treeview_context_menu(event), add="+"
            )
            widget.bind(
                "<Control-c>",
                lambda event: self._copy_treeview_selection(event.widget),
                add="+",
            )
            widget.bind(
                "<Command-c>",
                lambda event: self._copy_treeview_selection(event.widget),
                add="+",
            )
            return
        widget.bind("<Button-3>", lambda event: self._widget_context_menu(event, editable), add="+")
        widget.bind("<Button-2>", lambda event: self._widget_context_menu(event, editable), add="+")
        widget.bind("<Control-1>", lambda event: self._widget_context_menu(event, editable), add="+")

    def _widget_context_menu(self, event: Any, editable: bool = False) -> str:
        widget = event.widget
        treeview_type = getattr(ttk, "Treeview", ()) if ttk is not None else ()
        if isinstance(widget, treeview_type):
            return self._treeview_context_menu(event)
        menu = self.copy_menu
        menu.delete(0, "end")
        if isinstance(widget, ttk.Label):
            variable = widget.cget("textvariable")
            text = str(widget.getvar(variable)) if variable else widget.cget("text")
        elif isinstance(widget, tk.Text):
            text = widget.get("sel.first", "sel.last") if widget.tag_ranges("sel") else widget.get("1.0", "end-1c")
        else:
            text = widget.get()
            if widget.selection_present():
                text = text[widget.index("sel.first"):widget.index("sel.last")]
        menu.add_command(label="Copy", command=lambda: self._copy_to_clipboard(text))
        if editable:
            menu.add_command(label="Cut", command=lambda: widget.event_generate("<<Cut>>"))
            menu.add_command(label="Paste", command=lambda: widget.event_generate("<<Paste>>"))
        if not isinstance(widget, ttk.Label):
            menu.add_separator()
            menu.add_command(label="Select all", command=lambda: self._select_widget_all(widget))
        menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def _treeview_context_menu(self, event: Any) -> str:
        tree = event.widget
        row = tree.identify_row(event.y)
        column = tree.identify_column(event.x)
        if row and row not in tree.selection():
            tree.selection_set(row)
            tree.focus(row)
        menu = self.copy_menu
        menu.delete(0, "end")
        if row and column:
            cell = (
                tree.item(row, "text")
                if column == "#0"
                else tree.set(row, column)
            )
            menu.add_command(
                label="Copy cell",
                command=lambda value=str(cell): self._copy_to_clipboard(value),
            )
        if row:
            row_text = self._treeview_row_text(tree, row)
            menu.add_command(
                label="Copy row",
                command=lambda value=row_text: self._copy_to_clipboard(value),
            )
        if tree.selection():
            selected_text = self._treeview_selection_text(tree)
            menu.add_command(
                label="Copy selected rows",
                command=lambda value=selected_text: self._copy_to_clipboard(value),
            )
        if not row and column:
            heading = tree.heading(column, "text")
            menu.add_command(
                label="Copy column heading",
                command=lambda value=str(heading): self._copy_to_clipboard(value),
            )
        if menu.index("end") is not None:
            menu.tk_popup(event.x_root, event.y_root)
        return "break"

    @staticmethod
    def _treeview_row_text(tree: Any, row: str) -> str:
        values = tree.item(row, "values")
        if isinstance(values, str):
            values = (values,)
        show = tree.cget("show")
        if isinstance(show, str):
            show = show.split()
        parts = [str(value) for value in values]
        if "tree" in show:
            parts.insert(0, str(tree.item(row, "text") or ""))
        return "\t".join(parts)

    def _treeview_selection_text(self, tree: Any) -> str:
        return "\n".join(
            self._treeview_row_text(tree, row) for row in tree.selection()
        )

    def _copy_treeview_selection(self, tree: Any) -> str:
        if tree.selection():
            self._copy_to_clipboard(self._treeview_selection_text(tree))
        return "break"

    def _table_context_menu(self, event: Any) -> str:
        row = self.table.identify_row(event.y)
        column = self.table.identify_column(event.x)
        if not row or not column or column == "#0":
            return "break"
        if row not in self.table.selection():
            self.table.selection_set(row)
        self.table.focus(row)
        menu = self.copy_menu
        menu.delete(0, "end")
        menu.add_command(
            label="Copy cell",
            command=lambda: self._copy_to_clipboard(self.table.set(row, column)),
        )
        menu.add_command(
            label="Copy row",
            command=lambda: self._copy_table_row(row),
        )
        selected = tuple(self.table.selection())
        if len(selected) > 1:
            selected_text = self._table_selection_text(selected)
            menu.add_command(
                label="Copy selected rows",
                command=lambda value=selected_text: self._copy_to_clipboard(value),
            )
        database = self._active_sqlite_catalog()
        entry = (
            database.get_texture(row) if database is not None
            else next(
                (item for item in self.catalog.textures if item["id"] == row),
                None,
            )
        )
        if entry:
            menu.add_command(label="Copy hash / filename stem",
                             command=lambda: self._copy_to_clipboard(Path(entry["file_name"]).stem))
            menu.add_command(label="Copy file SHA-256", state="normal" if entry["sha256"] else "disabled",
                             command=lambda: self._copy_to_clipboard(entry["sha256"]))
        menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def _copy_table_row(self, row: str) -> None:
        self._copy_to_clipboard("\t".join(map(str, self.table.item(row, "values"))))

    def _table_selection_text(self, rows: Iterable[str]) -> str:
        return "\n".join(
            "\t".join(map(str, self.table.item(row, "values"))) for row in rows
        )

    def _copy_selected_table_row(self, _event: Any) -> str:
        selected = self._current_main_selection()
        if selected:
            if getattr(self, "_encyclopedia_inspector_active", False):
                self._copy_treeview_selection(self._encyclopedia_collection)
            else:
                self._copy_to_clipboard(self._table_selection_text(selected))
        return "break"

    def _copy_to_clipboard(self, value: str) -> None:
        if not value:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(value)

    @staticmethod
    def _select_widget_all(widget: Any) -> None:
        if isinstance(widget, tk.Text):
            widget.tag_add("sel", "1.0", "end-1c")
        else:
            widget.selection_range(0, "end")
            widget.icursor("end")

    def toggle_theme(self) -> None:
        self.dark_mode.set(not self.dark_mode.get())
        self._apply_theme()
        try:
            _save_dark_mode(self.dark_mode.get())
        except (OSError, RuntimeError) as error:
            messagebox.showwarning(
                "Could not save appearance",
                f"The appearance changed for this session, but could not be saved:\n{error}",
                parent=self.root,
            )

    def _update_theme_button(self) -> None:
        if hasattr(self, "theme_button"):
            self.theme_button.configure(
                text="☀ Light mode" if self.dark_mode.get() else "☾ Dark mode"
            )

    def _apply_theme(self) -> None:
        dark = self.dark_mode.get()
        self.style.theme_use("clam")
        if dark:
            background, foreground, field = "#171c24", "#e8edf5", "#252e3a"
            selected, border = "#314a66", "#364252"
            accent, surface, muted = "#82aef0", "#202733", "#a4afbf"
        else:
            background, foreground, field = "#f4f6fa", "#1c2430", "#ffffff"
            selected, border = "#dce9fa", "#dce2eb"
            accent, surface, muted = "#4c6fd2", "#ffffff", "#687588"
        self.root.configure(background=background)
        pending = list(self.root.winfo_children())
        while pending:
            widget = pending.pop()
            pending.extend(widget.winfo_children())
            try:
                if isinstance(widget, tk.Toplevel):
                    widget.configure(background=background)
                elif isinstance(widget, tk.Canvas):
                    widget.configure(background=background)
                elif isinstance(widget, tk.Text):
                    widget.configure(
                        background=field, foreground=foreground,
                        insertbackground=foreground, selectbackground=selected,
                        selectforeground=foreground,
                    )
                elif isinstance(widget, tk.Listbox):
                    widget.configure(
                        background=field, foreground=foreground,
                        selectbackground=selected, selectforeground=foreground,
                    )
                elif isinstance(widget, tk.Entry):
                    widget.configure(
                        background=field, foreground=foreground,
                        insertbackground=foreground, selectbackground=selected,
                        selectforeground=foreground,
                    )
                elif isinstance(widget, tk.Label):
                    widget.configure(background=background, foreground=foreground)
            except tk.TclError:
                continue
        entity_list = getattr(self, "_encyclopedia_list", None)
        if entity_list is not None and entity_list.winfo_exists():
            entity_list.configure(
                background=field, foreground=foreground,
                selectbackground=selected, selectforeground=foreground,
            )
        self.detail_canvas.configure(background=background)
        self.alpha_notes_text.configure(background=field, foreground=foreground,
                                        insertbackground=foreground, selectbackground=selected,
                                        selectforeground=foreground)
        self.copy_menu.configure(background=field, foreground=foreground,
                                 activebackground=selected, activeforeground=foreground)
        for option, value in (
            ("*Menu.background", surface),
            ("*Menu.foreground", foreground),
            ("*Menu.activeBackground", selected),
            ("*Menu.activeForeground", foreground),
            ("*Menu.disabledForeground", muted),
            ("*TCombobox*Listbox.background", field),
            ("*TCombobox*Listbox.foreground", foreground),
            ("*TCombobox*Listbox.selectBackground", selected),
            ("*TCombobox*Listbox.selectForeground", foreground),
        ):
            self.root.option_add(option, value)
        for menu in getattr(self, "_theme_menus", ()):
            try:
                menu.configure(
                    background=surface, foreground=foreground,
                    activebackground=selected, activeforeground=foreground,
                    disabledforeground=muted, selectcolor=accent,
                    borderwidth=0, relief="flat",
                )
            except tk.TclError:
                continue
        self.style.configure(".", background=background, foreground=foreground)
        self.style.configure("Hint.TLabel", foreground=muted)
        self.style.configure(
            "WorkspaceTitle.TLabel", font=("TkDefaultFont", 14, "bold"),
            foreground=foreground, background=background,
        )
        self.style.configure("Available.TLabel", foreground="#91deac" if dark else "#246b36")
        self.style.configure("Missing.TLabel", foreground="#ffa69f" if dark else "#a02b22")
        self.style.map("TCheckbutton", background=[("active", selected)])
        self.style.configure("TFrame", background=background)
        self.style.configure("Sidebar.TFrame", background=background)
        self.style.configure(
            "SidebarHeading.TLabel", background=background,
            foreground="#b9c2ce" if dark else "#555", font=("TkDefaultFont", 9, "bold"),
        )
        self.style.configure("TLabel", background=background, foreground=foreground)
        self.style.configure("TLabelframe", background=background, foreground=foreground)
        self.style.configure("TLabelframe.Label", background=background, foreground=foreground)
        self.style.configure(
            "TButton", background=field, foreground=foreground, bordercolor=border,
            padding=(8, 4), relief="flat", focusthickness=1,
        )
        self.style.map(
            "TButton", background=[("active", selected), ("pressed", selected)],
            foreground=[("disabled", muted), ("active", foreground)],
            focuscolor=[("focus", accent)],
        )
        self.style.configure(
            "Nav.TButton", background=background, foreground=foreground,
            anchor="w", padding=(10, 7), borderwidth=0,
        )
        self.style.map("Nav.TButton", background=[("active", selected)])
        self.style.configure(
            "NavActive.TButton", background=selected, foreground=accent,
            anchor="w", padding=(10, 7), borderwidth=0,
        )
        self.style.map("NavActive.TButton", background=[("active", selected)])
        self.style.configure("Card.TFrame", background=surface, borderwidth=0)
        self.style.configure("Card.TLabel", background=surface, foreground=foreground)
        self.style.configure("CardHint.TLabel", background=surface, foreground=muted)
        self.style.configure("Gallery.TLabel", background=surface, foreground=foreground)
        self.style.configure(
            "Accent.TButton", background=accent, foreground="#ffffff",
            padding=(9, 5), borderwidth=0, relief="flat",
            font=("TkDefaultFont", 10, "bold"),
        )
        self.style.map(
            "Accent.TButton",
            background=[("active", "#4468b8" if not dark else "#638fd1"),
                        ("pressed", "#36589f" if not dark else "#4f79b7")],
            foreground=[("disabled", muted), ("active", "#ffffff")],
        )
        self.style.configure(
            "TEntry", fieldbackground=field, foreground=foreground, padding=(6, 4),
        )
        self.style.map("TEntry", fieldbackground=[("readonly", field)])
        self.style.configure("TCombobox", fieldbackground=field, foreground=foreground)
        self.style.map(
            "TCombobox",
            fieldbackground=[("readonly", field), ("disabled", background)],
            foreground=[("readonly", foreground), ("disabled", muted)],
            selectbackground=[("readonly", selected)],
            selectforeground=[("readonly", foreground)],
        )
        self.style.configure(
            "Treeview", background=field, fieldbackground=field, foreground=foreground,
            rowheight=25, bordercolor=border,
        )
        self.style.configure(
            "Treeview.Heading", background=background, foreground=muted,
            relief="flat", padding=(8, 6),
        )
        self.style.configure("TNotebook", background=background, borderwidth=0)
        self.style.configure(
            "TNotebook.Tab", background=background, foreground=muted,
            padding=(7, 5), borderwidth=0,
        )
        self.style.map(
            "TNotebook.Tab", background=[("selected", surface), ("active", selected)],
            foreground=[("selected", accent), ("active", foreground)],
        )
        self.style.configure(
            "TScrollbar", background=background, troughcolor=background,
            bordercolor=background, arrowcolor=muted, relief="flat",
        )
        self.style.map(
            "TScrollbar",
            background=[("active", selected), ("pressed", accent)],
            arrowcolor=[("active", foreground)],
        )
        self.style.configure("TScale", background=background, troughcolor=field)
        self.style.map("Treeview", background=[("selected", selected)], foreground=[("selected", foreground)])
        for (context, texture_id), card in getattr(self, "_gallery_cards", {}).items():
            self._draw_gallery_checkerboard(card)
            self._style_gallery_card(
                card,
                texture_id in (
                    self._gallery_selection if context == "main" else
                    set(self._encyclopedia_collection.selection())
                    if hasattr(self, "_encyclopedia_collection") else set()
                ),
            )
        for context, attribute in (
            ("main-detail", "_detail_preview_canvas"),
            ("entity-detail", "_encyclopedia_preview"),
        ):
            canvas = getattr(self, attribute, None)
            if canvas is not None and canvas.winfo_exists():
                self._preview_canvas_resized(
                    SimpleNamespace(
                        width=canvas.winfo_width(), height=canvas.winfo_height(),
                    ),
                    context,
                )
        for text in self._comparison_texts:
            self._theme_comparison_text(text, background, field, foreground, selected)
        for tooltip in list(getattr(self, "_tooltip_windows", set())):
            try:
                tooltip._tooltip_label.configure(background=("#30343b" if dark else "#fff8d5"),
                                                 foreground=("#f4f4f4" if dark else "#222222"))
            except (AttributeError, tk.TclError):
                getattr(self, "_tooltip_windows", set()).discard(tooltip)
        self._update_theme_button()

    @staticmethod
    def _theme_comparison_text(text: Any, background: str, field: str,
                               foreground: str, selected: str) -> None:
        text.winfo_toplevel().configure(background=background)
        text.configure(background=field, foreground=foreground, insertbackground=foreground,
                       selectbackground=selected, selectforeground=foreground)

    def _set_texture_workspace_status(self, text: str) -> None:
        self._texture_workspace_status = text
        pane = getattr(self, "_workspace_pane", None)
        encyclopedia = getattr(self, "_encyclopedia_window", None)
        if (pane is None or pane.winfo_manager()) and not (
            encyclopedia is not None and encyclopedia.winfo_manager()
        ):
            self.status.set(text)

    def refresh(self) -> None:
        selected_ids = self._current_main_selection()
        selected = selected_ids[0] if selected_ids else None
        database = self._active_sqlite_catalog()
        if database is not None:
            self._request_sqlite_refresh()
            return
        if self._detail_draft_dirty() and self._detail_id:
            results_before_render = sort_textures(
                self.catalog.search(
                    self.search_var.get(), self.game_filter.get(), self.folder_filter.get(),
                    self.dimension_filter.get(),
                    missing_serial_only=self.missing_serial_only.get(),
                ),
                self.sort_column, self.sort_descending,
            )
            legacy_page_size = self.page_size
            page_rows, _ = paginate_textures(results_before_render, self.current_page, legacy_page_size)
            if self._detail_id not in {entry["id"] for entry in page_rows}:
                if not self._confirm_detail_draft():
                    self._restore_view_state()
                    return
        for row in self.table.get_children():
            self.table.delete(row)
        games = self.catalog.game_options()
        options = ["All games", *games]
        current_filter = self.game_filter.get() if hasattr(self, "game_filter") else "All games"
        self.game_filter["values"] = options
        self.game_filter.set(current_filter if current_filter in options else "All games")
        self._sqlite_release_filters = {}
        if hasattr(self, "release_filter"):
            self.release_filter["values"] = ["All releases"]
            self.release_filter.set("All releases")
        folder_options = ["All folders", UNFILED_LABEL, *self.catalog.folders]
        current_folder = self.folder_filter.get() if hasattr(self, "folder_filter") else "All folders"
        self.folder_filter["values"] = folder_options
        self.folder_filter.set(current_folder if current_folder in folder_options else "All folders")
        if self.dimension_filter.get() not in DIMENSION_FILTERS:
            self.dimension_filter.set(DIMENSION_FILTERS[0])
        self.folder_picker["values"] = [UNFILED_LABEL, *self.catalog.folders]
        results = sort_textures(
            self.catalog.search(
                self.search_var.get(),
                self.game_filter.get(),
                self.folder_filter.get(),
                self.dimension_filter.get(),
                missing_serial_only=self.missing_serial_only.get(),
            ),
            self.sort_column,
            self.sort_descending,
        )
        legacy_page_size = self.page_size
        total_pages = max(1, (len(results) + legacy_page_size - 1) // legacy_page_size)
        self.current_page = min(self.current_page, total_pages)
        page_results, _ = paginate_textures(results, self.current_page, legacy_page_size)
        for entry in page_results:
            dimensions = (f'{entry["width"]}×{entry["height"]}'
                          if entry["width"] and entry["height"] else "Unknown")
            alpha = "Yes" if entry["alpha"] is True else "No" if entry["alpha"] is False else "Unknown"
            file_status = "Available" if self.catalog.file_available(entry) else "Missing"
            self.table.insert("", "end", iid=entry["id"], values=(
                _game_label(entry), entry["file_name"], dimensions, alpha, file_status, entry["folder"],
            ))
        if selected and self.table.exists(selected):
            self.table.selection_set(selected)
        elif selected:
            self.clear_details()
        if getattr(self, "view_mode", "table") == "gallery":
            self.table.grid_remove()
            self.table_scrollbar.grid_remove()
            self.table_horizontal_scrollbar.grid_remove()
            self.main_gallery_frame.grid()
            self._gallery_selection = set(self._selected_texture_ids)
            if selected and self.table.exists(selected):
                self._gallery_selection.add(selected)
            self._render_gallery(
                "main", self.main_gallery_contents, page_results,
                self._gallery_selection,
            )
        elif hasattr(self, "main_gallery_frame"):
            self.main_gallery_frame.grid_remove()
            self._main_gallery_layout = None
            self.table.grid()
            self.table_scrollbar.grid()
            self.table_horizontal_scrollbar.grid()
            self._cancel_thumbnail_requests("main")
            for key in [key for key in self._gallery_cards if key[0] == "main"]:
                self._gallery_cards.pop(key, None)
            for child in self.main_gallery_contents.winfo_children():
                child.destroy()
            self._gallery_entries["main"] = {}
            self._gallery_visible_ids = []
        texture_status = (
            f"{len(self.catalog.textures)} textures · {len(games)} games · "
            f"{len(self.catalog.folders)} folders · {len(results)} matching"
            + ("" if results else " · No matches — adjust the search or filters")
            + (" · Unsaved changes" if self.catalog.is_dirty else "")
            + (f" · {self.database_path}" if self.database_path else " · New database")
        )
        self._set_texture_workspace_status(texture_status)
        for column, label in self.column_labels.items():
            marker = (" ▼" if self.sort_descending else " ▲") if column == self.sort_column else ""
            self.table.heading(column, text=label + marker)
        self.page_status.set(
            f"Page {self.current_page} of {total_pages} · Showing "
            f"{len(page_results)} of {len(results)}"
        )
        self.previous_page_button.configure(state="normal" if self.current_page > 1 else "disabled")
        self.next_page_button.configure(state="normal" if self.current_page < total_pages else "disabled")
        self.root.title(
            ("* " if self.catalog.is_dirty else "") + "PS2 Texture Database"
            + (f" — {self.database_path.name}" if self.database_path else "")
        )
        self._view_state = (
            self.search_var.get(), self.game_filter.get(), self.folder_filter.get(),
            self.release_filter.get() if hasattr(self, "release_filter") else "All releases",
            self.dimension_filter.get(), self.missing_serial_only.get(),
            getattr(self, "_unclassified_only", False),
            getattr(self, "_review_missing_filters", ()),
            getattr(self, "_virtual_collection_filter", None),
            self.current_page, self.page_size,
        )

    def _apply_sqlite_refresh_result(
        self, database: SQLiteCatalog, request: dict[str, Any], result: dict[str, Any],
    ) -> None:
        page_results = result["page_results"]
        if not getattr(self, "_encyclopedia_inspector_active", False) and (
            self._detail_draft_dirty() and self._detail_id not in {
            entry["id"] for entry in page_results
            }
        ):
            if not self._confirm_detail_draft():
                self._refreshing_table = False
                self._restore_view_state()
                return

        self._refreshing_table = True
        selected_ids = self._current_main_selection()
        selected = selected_ids[0] if selected_ids else None
        self.current_page = result["page"]
        game_choices = result["choices"]
        self._sqlite_game_filters = dict(game_choices)
        games = [label for label, _identity in game_choices]
        game_options = ("All games", *games)
        if tuple(self.game_filter["values"]) != game_options:
            self.game_filter["values"] = game_options
        if self.game_filter.get() != result["game_filter"]:
            self.game_filter.set(result["game_filter"])
        self._sqlite_release_filters = result["release_filters"]
        release_options = (
            "All releases", *self._sqlite_release_filters,
        )
        if tuple(self.release_filter["values"]) != release_options:
            self.release_filter["values"] = release_options
        if self.release_filter.get() != result["release_filter"]:
            self.release_filter.set(result["release_filter"])
        folders = result["folders"]
        folder_options = ("All folders", UNFILED_LABEL, *folders)
        if tuple(self.folder_filter["values"]) != folder_options:
            self.folder_filter["values"] = folder_options
        if self.folder_filter.get() != result["folder_filter"]:
            self.folder_filter.set(result["folder_filter"])
        folder_picker_options = (UNFILED_LABEL, *folders)
        if tuple(self.folder_picker["values"]) != folder_picker_options:
            self.folder_picker["values"] = folder_picker_options
        if self.dimension_filter.get() not in DIMENSION_FILTERS:
            self.dimension_filter.set(DIMENSION_FILTERS[0])

        for row in self.table.get_children():
            self.table.delete(row)
        for entry in page_results:
            dimensions = (
                f'{entry["width"]}×{entry["height"]}'
                if entry["width"] and entry["height"] else "Unknown"
            )
            alpha = (
                "Yes" if entry["alpha"] is True
                else "No" if entry["alpha"] is False else "Unknown"
            )
            file_status = "Available" if database._file_available(entry["path"]) else "Missing"
            self.table.insert("", "end", iid=entry["id"], values=(
                _game_label(entry), entry["file_name"], dimensions, alpha, file_status,
                entry["folder"],
            ))
        if selected and self.table.exists(selected):
            self.table.selection_set(selected)
        retained = [
            texture_id for texture_id in self._selected_texture_ids
            if self.table.exists(texture_id)
        ]
        if retained:
            self.table.selection_add(*retained)
        elif selected and not getattr(self, "_encyclopedia_inspector_active", False):
            self.clear_details()
        if getattr(self, "view_mode", "table") == "gallery":
            self.table.grid_remove()
            self.table_scrollbar.grid_remove()
            self.table_horizontal_scrollbar.grid_remove()
            self.main_gallery_frame.grid()
            self._gallery_selection = set(retained)
            if selected and self.table.exists(selected):
                self._gallery_selection.add(selected)
            self._render_gallery(
                "main", self.main_gallery_contents, page_results, self._gallery_selection,
            )
        elif hasattr(self, "main_gallery_frame"):
            self.main_gallery_frame.grid_remove()
            self._main_gallery_layout = None
            self.table.grid()
            self.table_scrollbar.grid()
            self.table_horizontal_scrollbar.grid()
            self._cancel_thumbnail_requests("main")
            for key in [key for key in self._gallery_cards if key[0] == "main"]:
                self._gallery_cards.pop(key, None)
            for child in self.main_gallery_contents.winfo_children():
                child.destroy()
            self._gallery_entries["main"] = {}
            self._gallery_visible_ids = []

        result_count = result["result_count"]
        page_size = result["page_size"]
        total_pages = max(1, (result_count + page_size - 1) // page_size)
        texture_status = (
            f'{result["texture_count"]} textures · {len(games)} games · '
            f'{len(folders)} folders · {result_count} matching'
            + ("" if result_count else " · No matches — adjust the search or filters")
            + (" · Unsaved changes" if self._sqlite_dirty else "")
            + (f" · {self.database_path}" if self.database_path else " · New database")
        )
        self._set_texture_workspace_status(texture_status)
        for column, label in self.column_labels.items():
            marker = (" ▼" if self.sort_descending else " ▲") if column == self.sort_column else ""
            self.table.heading(column, text=label + marker)
        self.page_status.set(
            f'Page {self.current_page} of {total_pages} · Showing '
            f'{len(page_results)} of {result_count}'
        )
        self.previous_page_button.configure(
            state="normal" if self.current_page > 1 else "disabled",
        )
        self.next_page_button.configure(
            state="normal" if self.current_page < total_pages else "disabled",
        )
        self.root.title(
            ("* " if self._sqlite_dirty else "") + "PS2 Texture Database"
            + (f" — {self.database_path.name}" if self.database_path else "")
        )
        self._view_state = (
            self.search_var.get(), self.game_filter.get(), self.folder_filter.get(),
            self.release_filter.get(), self.dimension_filter.get(),
            self.missing_serial_only.get(), self._unclassified_only,
            self._review_missing_filters, self._virtual_collection_filter,
            self.current_page, self.page_size,
        )
        self._refreshing_table = False
        self._update_selection_status(result_count)

    def _detail_values(self) -> tuple[str, ...]:
        values = getattr(self, "detail_vars", {})
        return (
            *(values[name].get() for name in
              (
                  "game", "game_serial", "display_name", "description", "tags",
                  "folder", "alpha_behavior", "category", "entity", "role",
                  "usage_context", "confirmation_status", "variant",
              )
              if name in values),
            self.alpha_notes_text.get("1.0", "end-1c"),
        )

    def _detail_classification_changed(self, *_args: Any) -> None:
        if getattr(self, "_detail_loading", False) or not getattr(self, "_detail_id", None):
            return
        changed = (
            self.detail_vars["category"].get() != self._detail_saved_category
            or self.detail_vars["entity"].get() != self._detail_saved_entity
            or self.detail_vars["role"].get() != self._detail_saved_role
            or self.detail_vars["usage_context"].get() != self._detail_saved_usage
        )
        if changed:
            self.detail_vars["confirmation_status"].set("unverified")

    def _set_detail_action_state(self, enabled: bool) -> None:
        for button in getattr(self, "_detail_action_buttons", ()):
            button.state(["!disabled"] if enabled else ["disabled"])
        remove_button = getattr(self, "remove_texture_button", None)
        if remove_button is not None:
            remove_button.state(["!disabled"] if enabled else ["disabled"])
        association_button = getattr(
            self, "remove_detail_associations_button", None
        )
        if association_button is not None and not enabled:
            association_button.state(["disabled"])
        more_button = getattr(self, "more_documentation_button", None)
        if enabled and self._active_sqlite_catalog() is None and more_button is not None:
            more_button.state(["disabled"])

    def _refresh_detail_association_rows(
        self,
        texture_id: str,
        categories: Iterable[dict[str, Any]],
        associations: Iterable[dict[str, Any]],
    ) -> None:
        for item_id in self.detail_associations.get_children():
            self.detail_associations.delete(item_id)
        self._detail_association_items.clear()
        category_names = []
        entity_labels = []
        for index, category in enumerate(categories):
            name = (
                f"{category['parent_name']} / {category['name']}"
                if category.get("parent_name") else category["name"]
            )
            item_id = f"category-{index}"
            self.detail_associations.insert(
                "", "end", iid=item_id,
                values=("Category", name, category["confirmation_status"]),
            )
            self._detail_association_items[item_id] = ("category", category["id"])
            category_names.append(name)
        for index, association in enumerate(associations):
            details = association["role"]
            if association["usage_context"]:
                details += f" · {association['usage_context']}"
            details += f" · {association['confirmation_status']}"
            item_id = f"entity-{index}"
            self.detail_associations.insert(
                "", "end", iid=item_id,
                values=(
                    association["entity_type"], association["name"], details,
                ),
            )
            self._detail_association_items[item_id] = (
                "entity", association["association_id"],
            )
            entity_labels.append(
                f"{association['name']} ({association['entity_type']}) · "
                f"{association['role']}"
                + (
                    f" · {association['usage_context']}"
                    if association["usage_context"] else ""
                )
            )
        self._detail_classification.set(
            f"Categories: {', '.join(category_names) or 'none'}\n"
            f"Entity uses: {'; '.join(entity_labels) or 'none'}"
        )
        self.remove_detail_associations_button.state(["disabled"])

    def _detail_association_selection_changed(self, _event: Any = None) -> None:
        button = getattr(self, "remove_detail_associations_button", None)
        if button is None:
            return
        if getattr(self, "_detail_id", None) and self.detail_associations.selection():
            button.state(["!disabled"])
        else:
            button.state(["disabled"])

    def _remove_detail_associations(self) -> None:
        database = self._active_sqlite_catalog()
        texture_id = getattr(self, "_detail_id", None)
        selected = [
            self._detail_association_items[item_id]
            for item_id in self.detail_associations.selection()
            if item_id in self._detail_association_items
        ]
        if database is None or texture_id is None or not selected:
            return
        if not self._confirm_detail_draft():
            return
        token = database.create_documentation_undo_capture((texture_id,))
        try:
            with database.transaction():
                for kind, identifier in selected:
                    if kind == "category":
                        database.remove_texture_category(texture_id, identifier)
                    else:
                        database.remove_texture_entity_association(identifier)
        except (ValueError, sqlite3.Error) as error:
            database.discard_documentation_undo_capture(token)
            messagebox.showerror(
                "Could not remove classifications", str(error), parent=self.root,
            )
            return
        self._push_sqlite_documentation_delta(token)
        self._detail_id = None
        self.on_select()

    def _set_detail_category_choices(
        self, choices: Iterable[dict[str, Any]], query: str = "",
    ) -> None:
        self._detail_category_labels.clear()
        labels = []
        folded_query = query.casefold()
        recent_ids = self._detail_recent_values.get("category", [])
        ordered_choices = sorted(
            choices,
            key=lambda item: (
                recent_ids.index(item["id"]) if item["id"] in recent_ids
                else len(recent_ids),
                item["name"].casefold(),
            ),
        )
        for item in ordered_choices:
            name = item["name"]
            label = f"{item['parent_name']} / {name}" if item.get("parent_name") else name
            if label in self._detail_category_labels:
                label = f"{label} [{item['id'][:6]}]"
            if folded_query and folded_query not in label.casefold():
                continue
            self._detail_category_labels[label] = item["id"]
            labels.append(label)
        self.detail_category_picker.configure(values=labels)

    def _search_detail_categories(self, _event: Any = None) -> None:
        self._set_detail_category_choices(
            self._detail_category_choices, self.detail_vars["category"].get().strip(),
        )

    def _set_detail_entity_choices(
        self, choices: Iterable[dict[str, Any]],
    ) -> None:
        self._detail_entity_labels.clear()
        labels = []
        recent_ids = self._detail_recent_values.get("entity", [])
        ordered_choices = sorted(
            choices,
            key=lambda item: (
                recent_ids.index(item["id"]) if item["id"] in recent_ids
                else len(recent_ids),
                item["name"].casefold(),
            ),
        )
        for item in ordered_choices:
            label = f"{item['name']} · {item['entity_type']}"
            if label in self._detail_entity_labels:
                label = f"{label} [{item['id'][:6]}]"
            self._detail_entity_labels[label] = item["id"]
            labels.append(label)
        self.detail_entity_picker.configure(values=labels)

    def _search_detail_entities(self, _event: Any = None) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        query = self.detail_vars["entity"].get().strip()
        choices, _count = database.search_entities(query, limit=30)
        self._set_detail_entity_choices(choices)

    def _set_detail_variant_choices(
        self, choices: Iterable[dict[str, Any]],
    ) -> None:
        self._detail_variant_labels.clear()
        labels = []
        for item in choices:
            if item["id"] == getattr(self, "_detail_id", None):
                continue
            label = (
                f"{_texture_display_title(item)} · {item['file_name']} · "
                f"{item['game']} [{item['id'][:6]}]"
            )
            if label in self._detail_variant_labels:
                label = f"{label} [{item['id']}]"
            self._detail_variant_labels[label] = item["id"]
            labels.append(label)
        self.detail_variant_picker.configure(values=labels)

    def _search_detail_variants(self, _event: Any = None) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        query = self.detail_vars["variant"].get().strip()
        choices = database.search(query, limit=30) if query else database.search(limit=30)
        self._set_detail_variant_choices(choices)

    def _load_detail_variant_navigation(self, *, reset: bool = False) -> None:
        database = self._active_sqlite_catalog()
        texture_id = getattr(self, "_detail_id", None)
        if (
            database is None or texture_id is None
            or not hasattr(self, "detail_variant_navigation_picker")
        ):
            return
        if reset:
            self._detail_variant_navigation_offset = 0
        page_size = 50
        choices, total = database.texture_variant_page(
            texture_id, limit=page_size,
            offset=self._detail_variant_navigation_offset,
        )
        if self._detail_variant_navigation_offset >= total and total:
            self._detail_variant_navigation_offset = (
                (total - 1) // page_size
            ) * page_size
            choices, total = database.texture_variant_page(
                texture_id, limit=page_size,
                offset=self._detail_variant_navigation_offset,
            )
        self._detail_variant_navigation_total = total
        self._detail_variant_navigation_labels.clear()
        labels = []
        for item in choices:
            release = item.get("game_serial") or item["game"]
            release_parts = [
                str(item.get(field) or "")
                for field in ("region", "revision", "executable_crc")
                if item.get(field)
            ]
            if release_parts:
                release += " [" + " / ".join(release_parts) + "]"
            label = (
                f"{_texture_display_title(item)} · {item['file_name']} · "
                f"{item.get('pcsx2_identifier') or '(no target)'} · {release}"
            )
            if label in self._detail_variant_navigation_labels:
                label += f" · {item['id'][:8]}"
            if label in self._detail_variant_navigation_labels:
                label += f" · {item['id']}"
            self._detail_variant_navigation_labels[label] = item["id"]
            labels.append(label)
        self.detail_variant_navigation_picker.configure(values=labels)
        self.detail_variant_navigation.set(labels[0] if labels else "")
        page = self._detail_variant_navigation_offset // page_size + 1
        pages = (total + page_size - 1) // page_size
        self.detail_variant_navigation_status.set(
            f"{total} linked variant{'' if total == 1 else 's'}"
            + (f" · page {page} of {pages}" if total > page_size else "")
            if total else "No linked variants"
        )
        self.detail_variant_previous.configure(
            state="normal" if self._detail_variant_navigation_offset else "disabled",
        )
        self.detail_variant_next.configure(
            state="normal"
            if self._detail_variant_navigation_offset + page_size < total
            else "disabled",
        )
        self.detail_variant_open.configure(state="normal" if labels else "disabled")

    def _page_detail_variant_navigation(self, direction: int) -> None:
        page_size = 50
        last_offset = max(
            0,
            ((self._detail_variant_navigation_total - 1) // page_size) * page_size,
        )
        self._detail_variant_navigation_offset = min(
            last_offset,
            max(0, self._detail_variant_navigation_offset + direction * page_size),
        )
        self._load_detail_variant_navigation()

    def _open_selected_detail_variant(self) -> None:
        texture_id = self._detail_variant_navigation_labels.get(
            self.detail_variant_navigation.get(),
        )
        if texture_id:
            self.open_texture_by_id(texture_id)

    def _create_detail_category(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        self._quick_document_create_category(
            database, self._detail_category_choices, self.detail_vars["category"],
            self.detail_category_picker, self._detail_category_labels,
            lambda item: (
                f"{item['parent_name']} / {item['name']}"
                if item.get("parent_name") else item["name"]
            ),
        )

    def _create_detail_entity(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        self._quick_document_create_entity(
            database, self.detail_vars["entity"], self.detail_entity_picker,
            self._detail_entity_labels, self.detail_entity_type,
        )

    def _discard_detail_draft(self) -> None:
        if getattr(self, "_detail_id", None) is None:
            return
        texture_id = self._detail_id
        self.clear_details()
        if texture_id in self._current_main_visible_ids():
            self._set_current_main_selection((texture_id,))
            self.on_select()

    def _save_detail_and_next(self) -> None:
        texture_id = getattr(self, "_detail_id", None)
        if texture_id is None or not self.save_details():
            return
        visible_ids = self._current_main_visible_ids()
        try:
            next_index = visible_ids.index(texture_id) + 1
        except ValueError:
            return
        if next_index < len(visible_ids):
            self._set_current_main_selection((visible_ids[next_index],))
            self.on_select()

    def _detail_draft_dirty(self) -> bool:
        return (
            getattr(self, "_detail_id", None) is not None
            and getattr(self, "_detail_baseline", None) is not None
            and self._detail_values() != self._detail_baseline
        )

    def _confirm_detail_draft(self) -> bool:
        if not self._detail_draft_dirty():
            return True
        answer = messagebox.askyesnocancel(
            "Unsaved texture details",
            "Save the current texture details before continuing?\n\n"
            "Choose No to discard the detail edits, or Cancel to stay here.",
            parent=self.root,
        )
        if answer is None:
            return False
        if answer:
            return self.save_details()
        self.clear_details()
        return True

    def _restore_view_state(self) -> None:
        state = self._view_state
        if state is None:
            return
        self._suppress_search_refresh = True
        try:
            (
                search, game, folder, release, dimensions, missing_serial,
                unclassified, review_missing, virtual_collection,
                self.current_page, self.page_size,
            ) = state
            self.search_var.set(search)
            self.game_filter.set(game)
            self.folder_filter.set(folder)
            if hasattr(self, "release_filter"):
                self.release_filter.set(release)
            self.dimension_filter.set(dimensions)
            self.missing_serial_only.set(missing_serial)
            self._unclassified_only = unclassified
            self._review_missing_filters = review_missing
            self._virtual_collection_filter = virtual_collection
            self.page_size_picker.set(str(self.page_size))
        finally:
            self._suppress_search_refresh = False
        self.refresh()

    def sort_by(self, column: str) -> None:
        if not self._confirm_detail_draft():
            self._restore_view_state()
            return
        if column == self.sort_column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_column = column
            self.sort_descending = False
        self.current_page = 1
        self.refresh()

    def reset_page(self) -> None:
        if not self._confirm_detail_draft():
            self._restore_view_state()
            return
        self.current_page = 1
        self.refresh()

    def _search_changed(self, *_args: str) -> None:
        if not self._suppress_search_refresh:
            self.current_page = 1
            if self._active_sqlite_catalog() is not None:
                self._request_sqlite_refresh(debounce_ms=250)
            else:
                self.reset_page()

    def clear_filters(self) -> None:
        if not self._confirm_detail_draft():
            self._restore_view_state()
            return
        self._suppress_search_refresh = True
        try:
            self.game_filter.set("All games")
            if hasattr(self, "release_filter"):
                self.release_filter.set("All releases")
            self.folder_filter.set("All folders")
            self.dimension_filter.set(DIMENSION_FILTERS[0])
            self.missing_serial_only.set(False)
            self._unclassified_only = False
            self._review_missing_filters = ()
            self._virtual_collection_filter = None
            self.search_var.set("")
        finally:
            self._suppress_search_refresh = False
        self.reset_page()

    def change_page_size(self, _event: Any = None) -> None:
        try:
            page_size = int(self.page_size_picker.get())
        except ValueError:
            return
        if page_size not in PAGE_SIZE_OPTIONS or page_size == self.page_size:
            return
        if not self._confirm_detail_draft():
            self._restore_view_state()
            return
        self.page_size = page_size
        self.current_page = 1
        self.refresh()

    def previous_page(self) -> None:
        if self.current_page > 1:
            if not self._confirm_detail_draft():
                self._restore_view_state()
                return
            self.current_page -= 1
            self.refresh()

    def _previous_page_shortcut(self, _event: Any) -> str:
        self.previous_page()
        return "break"

    def next_page(self) -> None:
        if not self._confirm_detail_draft():
            self._restore_view_state()
            return
        self.current_page += 1
        self.refresh()

    def _next_page_shortcut(self, _event: Any) -> str:
        self.next_page()
        return "break"

    def _current_main_selection(self) -> list[str]:
        if getattr(self, "_encyclopedia_inspector_active", False):
            return list(self._encyclopedia_collection.selection())
        if getattr(self, "view_mode", "table") == "gallery":
            selected = [
                texture_id for texture_id in self._gallery_visible_ids
                if texture_id in self._gallery_selection
            ]
            active = self._gallery_last_selected_id
            if active in selected:
                selected.remove(active)
                selected.insert(0, active)
            return selected
        return list(self.table.selection())

    def _current_main_visible_ids(self) -> list[str]:
        if getattr(self, "_encyclopedia_inspector_active", False):
            return list(self._encyclopedia_collection.get_children())
        if getattr(self, "view_mode", "table") == "gallery":
            return list(getattr(self, "_gallery_visible_ids", []))
        return list(self.table.get_children())

    def _set_current_main_selection(self, texture_ids: Iterable[str]) -> None:
        selected = set(texture_ids)
        if getattr(self, "_encyclopedia_inspector_active", False):
            table = self._encyclopedia_collection
            table.selection_remove(*table.selection())
            visible = [texture_id for texture_id in selected if table.exists(texture_id)]
            if visible:
                table.selection_set(*visible)
            for texture_id in table.get_children():
                card = self._gallery_cards.get(("entity", texture_id))
                if card:
                    self._style_gallery_card(card, texture_id in selected)
            return
        if getattr(self, "view_mode", "table") == "gallery":
            self._gallery_selection = selected.intersection(self._gallery_visible_ids)
            for texture_id in self._gallery_visible_ids:
                card = self._gallery_cards.get(("main", texture_id))
                if card:
                    self._style_gallery_card(card, texture_id in self._gallery_selection)
            return
        self.table.selection_remove(*self.table.selection())
        visible = [texture_id for texture_id in selected if self.table.exists(texture_id)]
        if visible:
            self.table.selection_set(*visible)

    def _selected_entry(self) -> dict[str, Any] | None:
        selected = self._current_main_selection()
        if not selected:
            return None
        database = self._active_sqlite_catalog()
        if database is not None:
            return database.get_texture(selected[0])
        return next((row for row in self.catalog.textures if row["id"] == selected[0]), None)

    def on_select(self, _event: Any = None) -> None:
        if self._active_sqlite_catalog() is not None and not getattr(
            self, "_refreshing_table", False
        ) and not getattr(self, "_encyclopedia_inspector_active", False):
            visible = set(self._current_main_visible_ids())
            chosen = set(self._current_main_selection())
            prospective = (self._selected_texture_ids - visible) | chosen
            if len(prospective) > MAX_MANUAL_BULK_SELECTION:
                messagebox.showinfo(
                    "Selection limit",
                    f"Manual selection is limited to {MAX_MANUAL_BULK_SELECTION:,} textures. "
                    "Use Select all matching for larger filtered sets.",
                    parent=self.root,
                )
                chosen = set(sorted(prospective)[:MAX_MANUAL_BULK_SELECTION])
                self._refreshing_table = True
                self._set_current_main_selection(chosen)
                self._refreshing_table = False
                prospective = (self._selected_texture_ids - visible) | chosen
            self._selected_texture_ids = prospective
            self._select_all_matching = False
            self._update_selection_status()
        entry = self._selected_entry()
        intended_id = entry["id"] if entry else None
        if self._detail_id is not None and intended_id != self._detail_id and self._detail_draft_dirty():
            previous_id = self._detail_id
            self._set_current_main_selection((previous_id,))
            if not self._confirm_detail_draft():
                return "break"
            self._set_current_main_selection((intended_id,) if intended_id is not None else ())
            database = self._active_sqlite_catalog()
            entry = database.get_texture(intended_id) if database is not None else next(
                (row for row in self.catalog.textures if row["id"] == intended_id), None
            )
        if not entry:
            if self._detail_id is not None:
                self.clear_details()
            return
        if entry["id"] == self._detail_id:
            return
        self._detail_id = entry["id"]
        self._detail_loading = True
        self.path_label.configure(text=entry["path"])
        available = TextureCatalog.file_available(entry)
        self.file_status.configure(
            text="Source file is available" if available
            else "Source file is missing — locate it to update this record",
            style="Available.TLabel" if available else "Missing.TLabel",
        )
        self.detail_vars["game"].set(entry["game"])
        if "game_serial" in self.detail_vars:
            self.detail_vars["game_serial"].set(entry.get("game_serial", ""))
        self.detail_vars["description"].set(entry["description"])
        if "display_name" in self.detail_vars:
            self.detail_vars["display_name"].set(
                (entry.get("metadata") or {}).get("display_name", "")
            )
        self.detail_vars["tags"].set(", ".join(entry["tags"]))
        self.detail_vars["folder"].set(entry["folder"])
        self.folder_picker.set(entry["folder"] or UNFILED_LABEL)
        self.detail_vars["alpha_behavior"].set(entry["alpha_behavior"])
        database = self._active_sqlite_catalog()
        if database is not None:
            self._detail_category_choices = database.categories()
            self._set_detail_category_choices(self._detail_category_choices)
            self._detail_entity_choices = database.search_entities(limit=100)[0]
            associations = database.texture_entities(entry["id"])
            entity_ids = {item["id"] for item in self._detail_entity_choices}
            for association in associations:
                if association["entity_id"] not in entity_ids:
                    entity = database.get_entity(association["entity_id"])
                    if entity is not None:
                        self._detail_entity_choices.append(entity)
                        entity_ids.add(entity["id"])
            self._set_detail_entity_choices(self._detail_entity_choices)
            self._set_detail_variant_choices(database.search(limit=30))
            variant_row = database.connection.execute(
                """SELECT target_texture_id FROM texture_relationships
                   WHERE source_texture_id=? AND relation_type='variant_of'
                   ORDER BY target_texture_id LIMIT 1""",
                (entry["id"],),
            ).fetchone()
            if variant_row is not None:
                variant_target = database.get_texture(variant_row["target_texture_id"])
                if variant_target is not None:
                    if variant_target["id"] not in self._detail_variant_labels.values():
                        self._set_detail_variant_choices(
                            [*database.search(limit=30), variant_target]
                        )
                    self.detail_vars["variant"].set(next(
                        (
                            label for label, texture_id
                            in self._detail_variant_labels.items()
                            if texture_id == variant_target["id"]
                        ),
                        "",
                    ))
            else:
                self.detail_vars["variant"].set("")
            self._load_detail_variant_navigation(reset=True)
            category_rows = [dict(row) for row in database.connection.execute(
                """SELECT c.id,c.name,c.parent_id,p.name AS parent_name,
                          tc.confirmation_status
                   FROM texture_categories tc
                   JOIN categories c ON c.id=tc.category_id
                   LEFT JOIN categories p ON p.id=c.parent_id
                   WHERE tc.texture_id=? ORDER BY c.name COLLATE NOCASE""",
                (entry["id"],),
            )]
            category_ids = {row["id"] for row in category_rows}
            self.detail_vars["category"].set(next(
                (label for label, item_id in self._detail_category_labels.items()
                 if item_id in category_ids),
                "",
            ))
            self.detail_vars["entity"].set(
                next((
                    label for label, entity_id in self._detail_entity_labels.items()
                    if associations and entity_id == associations[0]["entity_id"]
                ), "")
            )
            if associations:
                self.detail_vars["role"].set(associations[0]["role"])
                self.detail_vars["usage_context"].set(
                    associations[0]["usage_context"] or ""
                )
            else:
                self.detail_vars["role"].set("Unspecified")
                self.detail_vars["usage_context"].set("")
            self._detail_recent_values = database.recent_documentation_values()
            recent_roles = self._detail_recent_values.get("role", [])
            role_names = list(dict.fromkeys(
                [*recent_roles, *[item["name"] for item in database.texture_roles()]]
            ))
            if self.detail_vars["role"].get() not in role_names:
                role_names.insert(0, self.detail_vars["role"].get())
            self.detail_role_picker.configure(values=role_names)
            self.detail_vars["confirmation_status"].set(
                associations[0]["confirmation_status"] if associations else
                category_rows[0]["confirmation_status"] if category_rows else
                "unverified"
            )
            self._refresh_detail_association_rows(
                entry["id"], category_rows, associations,
            )
        elif hasattr(self, "_detail_classification"):
            self._detail_classification.set("Classification is available in SQLite catalogs.")
            for name in ("category", "entity", "usage_context", "variant"):
                if name in self.detail_vars:
                    self.detail_vars[name].set("")
            if "role" in self.detail_vars:
                self.detail_vars["role"].set("Unspecified")
            if "confirmation_status" in self.detail_vars:
                self.detail_vars["confirmation_status"].set("unverified")
            getattr(self, "_detail_category_labels", {}).clear()
            getattr(self, "_detail_entity_labels", {}).clear()
            if hasattr(self, "detail_variant_navigation_picker"):
                self._detail_variant_navigation_labels.clear()
                self.detail_variant_navigation_picker.configure(values=())
                self.detail_variant_navigation.set("")
                self.detail_variant_navigation_status.set(
                    "Linked variant navigation requires a SQLite catalog"
                )
                for button in (
                    self.detail_variant_previous,
                    self.detail_variant_next,
                    self.detail_variant_open,
                ):
                    button.configure(state="disabled")
        filename = entry["file_name"]
        serial = entry.get("game_serial", "")
        conflicts = conflicting_database_titles(serial)
        conflict_label = (
            "Unverified: " + " | ".join(conflicts) if conflicts else
            "No conflicting titles found (or database unavailable)." if serial else
            "No saved game serial."
        )
        reference_vars = getattr(self, "reference_vars", {})
        for field, value in (
            ("filename", filename),
            ("texture_stem", Path(filename).stem),
            ("sha256", entry["sha256"]),
            ("source_kind", {
                "dump": "Dump",
                "replacement": "Replacement",
            }.get(entry.get("source_kind", ""), "Unknown")),
            ("serial_candidates", _serial_candidates_label(entry.get("path", ""))),
            ("title_conflicts", conflict_label),
            ("pcsx2_identifier", entry.get("pcsx2_identifier") or ""),
            ("decoded_pixel_hash", entry.get("decoded_pixel_hash") or ""),
            ("rgb_hash", entry.get("rgb_hash") or ""),
            ("alpha_hash", entry.get("alpha_hash") or ""),
            ("perceptual_hash", entry.get("perceptual_hash") or ""),
            ("image_format", entry.get("image_format") or ""),
            ("release_evidence", " · ".join(filter(None, (
                entry.get("region", ""),
                f"Revision {entry['revision']}" if entry.get("revision") else "",
                f"CRC {entry['executable_crc']}" if entry.get("executable_crc") else "",
            )))),
        ):
            if field in reference_vars:
                reference_vars[field].set(value)
        self.alpha_notes_text.delete("1.0", "end")
        self.alpha_notes_text.insert("1.0", entry["alpha_notes"])
        def loaded_value(name: str, default: str = "") -> str:
            variable = self.detail_vars.get(name)
            return variable.get() if variable is not None else default

        self._detail_saved_category = loaded_value("category")
        self._detail_saved_entity = loaded_value("entity")
        self._detail_saved_role = loaded_value("role", "Unspecified")
        self._detail_saved_usage = loaded_value("usage_context")
        self._detail_saved_status = loaded_value("confirmation_status", "unverified")
        self._detail_loading = False
        self._detail_baseline = self._detail_values()
        self._set_detail_action_state(True)
        self._cancel_thumbnail_requests("main-detail")
        self._detail_preview_image = None
        self._queue_local_preview(
            "main-detail", entry["id"], Path(entry["path"]), 240,
        )

    def _matching_texture_count(self) -> int:
        database = self._active_sqlite_catalog()
        if database is None:
            return 0
        _rows, count = database.query_page(
            query=self.search_var.get(),
            game_identity=self._sqlite_game_filters.get(self.game_filter.get()),
            release_id=self._sqlite_release_filters.get(self.release_filter.get()),
            folder=self.folder_filter.get(),
            unfiled_label=UNFILED_LABEL,
            dimensions=self.dimension_filter.get(),
            missing_serial_only=self.missing_serial_only.get(),
            unclassified_only=self._unclassified_only,
            review_missing=self._review_missing_filters,
            virtual_collection=self._virtual_collection_filter,
            sort_column=self.sort_column,
            descending=self.sort_descending,
            limit=1,
            offset=0,
        )
        return count

    def _update_selection_status(self, matching_count: int | None = None) -> None:
        if not hasattr(self, "selection_status"):
            return
        if self._select_all_matching:
            count = matching_count if matching_count is not None else self._matching_texture_count()
            self.selection_status.set(f"{count:,} matching selected")
        else:
            count = len(self._selected_texture_ids)
            self.selection_status.set(f"{count:,} selected")
        has_selection = bool(count or self._current_main_selection())
        if hasattr(self, "bulk_edit_button"):
            self.bulk_edit_button.state(
                ["!disabled"] if has_selection else ["disabled"]
            )
        if hasattr(self, "quick_document_button"):
            self.quick_document_button.state(
                ["!disabled"]
                if has_selection and self._active_sqlite_catalog() is not None
                else ["disabled"]
            )

    def select_current_page(self) -> None:
        self._select_all_matching = False
        page_ids = set(self._current_main_visible_ids())
        if len(self._selected_texture_ids | page_ids) > MAX_MANUAL_BULK_SELECTION:
            messagebox.showinfo(
                "Selection limit",
                f"Manual selection is limited to {MAX_MANUAL_BULK_SELECTION:,} textures. "
                "Use Select all matching for larger filtered sets.",
                parent=self.root,
            )
            return
        self._selected_texture_ids.update(page_ids)
        self._refreshing_table = True
        self._set_current_main_selection(page_ids)
        self._refreshing_table = False
        self._update_selection_status()

    def select_all_matching(self) -> None:
        if self._active_sqlite_catalog() is None:
            messagebox.showinfo("SQLite catalog required", "Open a SQLite working catalog first.",
                                parent=self.root)
            return
        count = self._matching_texture_count()
        self._select_all_matching = True
        self._selected_texture_ids.clear()
        self._refreshing_table = True
        children = self._current_main_visible_ids()
        self._set_current_main_selection(children)
        self._refreshing_table = False
        self._update_selection_status(count)

    def clear_bulk_selection(self) -> None:
        self._select_all_matching = False
        self._selected_texture_ids.clear()
        self._refreshing_table = True
        self._set_current_main_selection(())
        self.table.selection_remove(*self.table.selection())
        self._refreshing_table = False
        self._update_selection_status()

    def _capture_bulk_selection(self, fields: tuple[str, ...]) -> str:
        database = self._active_sqlite_catalog()
        if database is None:
            raise ValueError("Bulk editing requires an open SQLite catalog.")
        if self._select_all_matching:
            return database.create_undo_capture(
                fields,
                query=self.search_var.get(),
                query_game_identity=self._sqlite_game_filters.get(self.game_filter.get()),
                folder=self.folder_filter.get(),
                dimensions=self.dimension_filter.get(),
                missing_serial_only=self.missing_serial_only.get(),
                review_missing=self._review_missing_filters,
                virtual_collection=self._virtual_collection_filter,
                sort_column=self.sort_column,
                descending=self.sort_descending,
                limit=500,
            )
        if not self._selected_texture_ids:
            raise ValueError("Select one or more textures first.")
        return database.create_undo_capture(fields, texture_ids=self._selected_texture_ids)

    def _push_sqlite_delta(self, label: str, token: str) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        count = database.finalize_undo_capture(token)
        if not count:
            database.discard_undo_capture(token)
            return
        self._sqlite_undo_history.append(("sqlite delta", label, {"token": token}, {}))
        for action in self._sqlite_redo_history:
            self._discard_sqlite_history_action(database, action)
        self._sqlite_redo_history.clear()
        while len(self._sqlite_undo_history) > 50:
            self._discard_sqlite_history_action(database, self._sqlite_undo_history.pop(0))
        self._sqlite_dirty = True

    def _push_sqlite_catalog_capture(self, label: str, token: str) -> bool:
        database = self._active_sqlite_catalog()
        if database is None:
            return False
        if not hasattr(self, "_sqlite_undo_history"):
            self._sqlite_undo_history = []
        if not hasattr(self, "_sqlite_redo_history"):
            self._sqlite_redo_history = []
        count = database.finalize_catalog_undo_capture(token)
        if not count:
            database.discard_catalog_undo_capture(token)
            return False
        self._sqlite_undo_history.append(
            ("sqlite catalog", label, {"token": token}, {})
        )
        for action in self._sqlite_redo_history:
            self._discard_sqlite_history_action(database, action)
        self._sqlite_redo_history.clear()
        while len(self._sqlite_undo_history) > 50:
            self._discard_sqlite_history_action(
                database, self._sqlite_undo_history.pop(0)
            )
        self._sqlite_dirty = True
        return True

    def _push_simple_sqlite_action(self, action: tuple[str, str, dict[str, Any], dict[str, Any]]) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            return
        if action[0] in ("add texture", "folder scan"):
            marker = (
                database.connection.total_changes,
                database.connection.execute("PRAGMA data_version").fetchone()[0],
            )
            action = (action[0], action[1], action[2], {**action[3], "mutation_marker": marker})
        self._sqlite_undo_history.append(action)
        for redo_action in self._sqlite_redo_history:
            self._discard_sqlite_history_action(database, redo_action)
        self._sqlite_redo_history.clear()
        while len(self._sqlite_undo_history) > 50:
            self._discard_sqlite_history_action(database, self._sqlite_undo_history.pop(0))
        self._sqlite_dirty = True

    @staticmethod
    def _discard_sqlite_history_action(database: SQLiteCatalog, action: tuple[Any, ...]) -> None:
        if action[0] == "sqlite delta":
            database.discard_undo_capture(action[2]["token"])
        elif action[0] == "sqlite catalog":
            database.discard_catalog_undo_capture(action[2]["token"])
        elif action[0] == "sqlite documentation":
            database.discard_documentation_undo_capture(action[2]["token"])
        elif action[0] == "recognition scan":
            database.discard_scanned_import_undo(action[2]["token"])

    def _push_sqlite_documentation_delta(self, token: str) -> bool:
        database = self._active_sqlite_catalog()
        if database is None:
            return False
        if not database.finalize_documentation_undo_capture(token):
            database.discard_documentation_undo_capture(token)
            return False
        self._sqlite_undo_history.append(
            ("sqlite documentation", "Quick documentation", {"token": token}, {})
        )
        for action in self._sqlite_redo_history:
            self._discard_sqlite_history_action(database, action)
        self._sqlite_redo_history.clear()
        while len(self._sqlite_undo_history) > 50:
            self._discard_sqlite_history_action(
                database, self._sqlite_undo_history.pop(0)
            )
        self._sqlite_dirty = True
        return True

    def _discard_sqlite_undo_history(self, database: SQLiteCatalog | None = None) -> None:
        database = database or self._active_sqlite_catalog()
        if database is not None:
            for action in (
                *getattr(self, "_sqlite_undo_history", []),
                *getattr(self, "_sqlite_redo_history", []),
            ):
                self._discard_sqlite_history_action(database, action)
        self._sqlite_undo_history = []
        self._sqlite_redo_history = []

    def open_quick_documentation(self, _event: Any = None) -> str | None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showinfo(
                "SQLite catalog required",
                "Quick documentation is available for SQLite catalogs.",
                parent=self.root,
            )
            return "break"
        if not self._confirm_detail_draft():
            return "break"
        if getattr(self, "_encyclopedia_inspector_active", False):
            chosen = self._current_main_selection()
        elif self._select_all_matching:
            count = self._matching_texture_count()
            if count > MAX_MANUAL_BULK_SELECTION:
                messagebox.showinfo(
                    "Selection limit",
                    f"Quick documentation is limited to {MAX_MANUAL_BULK_SELECTION:,} textures. "
                    "Narrow the filters or select a smaller set.",
                    parent=self.root,
                )
                return "break"
            if count:
                matches, _count = database.query_page(
                    query=self.search_var.get(),
                    game_identity=self._sqlite_game_filters.get(self.game_filter.get()),
                    release_id=self._sqlite_release_filters.get(self.release_filter.get()),
                    folder=self.folder_filter.get(),
                    unfiled_label=UNFILED_LABEL,
                    dimensions=self.dimension_filter.get(),
                    missing_serial_only=self.missing_serial_only.get(),
                    unclassified_only=self._unclassified_only,
                    review_missing=self._review_missing_filters,
                    virtual_collection=self._virtual_collection_filter,
                    sort_column=self.sort_column,
                    descending=self.sort_descending,
                    limit=count,
                    offset=0,
                )
                chosen = [item["id"] for item in matches]
            else:
                chosen = []
        else:
            chosen = list(dict.fromkeys(
                texture_id for texture_id in self._selected_texture_ids
                if database.get_texture(texture_id) is not None
            ))
        if not chosen:
            chosen = self._current_main_selection()
        if not chosen:
            messagebox.showinfo(
                "Select textures", "Select one or more textures to document.",
                parent=self.root,
            )
            return "break"
        if len(chosen) > MAX_MANUAL_BULK_SELECTION:
            messagebox.showinfo(
                "Selection limit",
                f"Quick documentation is limited to {MAX_MANUAL_BULK_SELECTION:,} selected textures.",
                parent=self.root,
            )
            return "break"
        visible_order = self._current_main_visible_ids()
        ordered_ids = [
            texture_id for texture_id in visible_order if texture_id in set(chosen)
        ]
        ordered_ids.extend(texture_id for texture_id in chosen if texture_id not in ordered_ids)

        dialog = tk.Toplevel(self.root)
        dialog.title("Quick documentation")
        dialog.transient(self.root)
        dialog.geometry("920x630")
        dialog.minsize(820, 560)
        dialog.grab_set()
        current_index = 0
        category_choices = database.categories()
        entity_choices, _ = database.search_entities(limit=100)
        role_choices = database.texture_roles()
        recent_values = database.recent_documentation_values()
        categories_by_label: dict[str, str] = {}
        entities_by_label: dict[str, str] = {}
        variants_by_label: dict[str, str] = {}

        def category_label(item: dict[str, Any]) -> str:
            name = item["name"]
            return f"{item['parent_name']} / {name}" if item.get("parent_name") else name

        def entity_label(item: dict[str, Any]) -> str:
            label = f"{item['name']} · {item['entity_type']}"
            return label if label not in entities_by_label else f"{label} [{item['id'][:6]}]"

        def refresh_category_choices() -> list[str]:
            categories_by_label.clear()
            labels = []
            for item in category_choices:
                label = category_label(item)
                if label in categories_by_label:
                    label = f"{label} [{item['id'][:6]}]"
                categories_by_label[label] = item["id"]
                labels.append(label)
            return labels

        def refresh_entity_choices(items: Iterable[dict[str, Any]]) -> list[str]:
            entities_by_label.clear()
            labels = []
            for item in items:
                label = entity_label(item)
                entities_by_label[label] = item["id"]
                labels.append(label)
            return labels

        wrapper = ttk.Frame(dialog, padding=12)
        wrapper.pack(fill="both", expand=True)
        header = tk.StringVar()
        ttk.Label(wrapper, textvariable=header, font=("TkDefaultFont", 11, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 4)
        )
        ttk.Label(
            wrapper,
            text="Blank/unchanged fields are preserved. Classifications are additive; physical filenames never change.",
            wraplength=570,
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 10))
        selection_summary = tk.StringVar()
        ttk.Label(
            wrapper, textvariable=selection_summary, style="Hint.TLabel",
            wraplength=780, justify="left",
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(0, 5))

        display_name = tk.StringVar()
        description = tk.StringVar()
        tags = tk.StringVar()
        folder = tk.StringVar()
        category = tk.StringVar()
        entity = tk.StringVar()
        variant = tk.StringVar()
        entity_type_choices = database.entity_types()
        entity_type = tk.StringVar(value="")
        role = tk.StringVar(value="Unspecified")
        usage = tk.StringVar()
        status = tk.StringVar(value="unverified")
        preset = tk.StringVar()
        operations: dict[str, tk.StringVar] = {}
        value_vars = {
            "display_name": display_name,
            "description": description,
            "tags": tags,
            "folder": folder,
        }
        operation_options = {
            "display_name": ("Keep existing", "Replace", "Clear"),
            "description": ("Keep existing", "Replace", "Clear"),
            "tags": ("Keep existing", "Replace", "Add"),
            "folder": ("Keep existing", "Replace", "Clear"),
        }
        labels = {
            "display_name": "Display name",
            "description": "Description",
            "tags": "Tags (comma-separated)",
            "folder": "Virtual folder",
        }
        for row, field in enumerate(value_vars, start=3):
            ttk.Label(wrapper, text=labels[field]).grid(
                row=row, column=0, sticky="w", pady=3
            )
            ttk.Entry(wrapper, textvariable=value_vars[field]).grid(
                row=row, column=1, sticky="ew", padx=6, pady=3
            )
            operation = tk.StringVar(value="Keep existing")
            ttk.Combobox(
                wrapper, textvariable=operation,
                values=operation_options[field], state="readonly", width=15,
            ).grid(row=row, column=2, sticky="ew", pady=3)
            operations[field] = operation

        row = 7
        ttk.Label(wrapper, text="Category").grid(row=row, column=0, sticky="w", pady=3)
        category_labels = refresh_category_choices()
        category_labels_by_id = {value: key for key, value in categories_by_label.items()}
        category_picker = ttk.Combobox(
            wrapper, textvariable=category,
            values=[
                *[category_labels_by_id[value] for value in recent_values.get("category", [])
                  if value in category_labels_by_id],
                *[value for value in category_labels
                  if value not in {
                      category_labels_by_id.get(item)
                      for item in recent_values.get("category", [])
                  }],
            ],
            width=35,
        )
        category_picker.grid(row=row, column=1, sticky="ew", padx=6, pady=3)
        ttk.Button(
            wrapper, text="Create…",
            command=lambda: self._quick_document_create_category(
                database, category_choices, category, category_picker,
                categories_by_label, category_label,
            ),
        ).grid(row=row, column=2, sticky="ew", pady=3)

        row += 1
        ttk.Label(wrapper, text="Entity").grid(row=row, column=0, sticky="w", pady=3)
        entity_labels = refresh_entity_choices(entity_choices)
        for recent_entity_id in recent_values.get("entity", []):
            recent_entity = database.get_entity(recent_entity_id)
            if recent_entity is not None and recent_entity_id not in entities_by_label.values():
                label = f"{recent_entity['name']} · {recent_entity['entity_type']}"
                if label in entities_by_label:
                    label = f"{label} [{recent_entity_id[:6]}]"
                entities_by_label[label] = recent_entity_id
                entity_labels.insert(0, label)
        entity_picker = ttk.Combobox(
            wrapper, textvariable=entity,
            values=entity_labels, width=35,
        )
        entity_picker.grid(row=row, column=1, sticky="ew", padx=6, pady=3)
        ttk.Combobox(
            wrapper, textvariable=entity_type,
            values=[item["name"] for item in entity_type_choices],
            state="readonly", width=14,
        ).grid(row=row, column=2, sticky="ew", padx=(0, 4), pady=3)
        ttk.Button(
            wrapper, text="Create…",
            command=lambda: self._quick_document_create_entity(
                database, entity, entity_picker, entities_by_label, entity_type,
            ),
        ).grid(row=row, column=3, sticky="ew", pady=3)

        def search_entity_choices(_event: Any = None) -> None:
            query = entity.get().strip()
            matches, _count = database.search_entities(query, limit=30)
            entity_picker.configure(values=refresh_entity_choices(matches))

        entity_picker.bind("<KeyRelease>", search_entity_choices)

        row += 1
        ttk.Label(wrapper, text="Variant of").grid(row=row, column=0, sticky="w", pady=3)

        def search_variant_choices(_event: Any = None) -> None:
            query = variant.get().strip()
            matches = database.search(query, limit=30) if query else database.search(limit=30)
            variants_by_label.clear()
            values = []
            for item in matches:
                label = (
                    f"{_texture_display_title(item)} · {item['file_name']} · "
                    f"{item['game']} [{item['id'][:6]}]"
                )
                variants_by_label[label] = item["id"]
                values.append(label)
            variant_picker.configure(values=values)

        initial_variant_matches = database.search(limit=30)
        for item in initial_variant_matches:
            label = (
                f"{_texture_display_title(item)} · {item['file_name']} · "
                f"{item['game']} [{item['id'][:6]}]"
            )
            variants_by_label[label] = item["id"]
        variant_picker = ttk.Combobox(
            wrapper, textvariable=variant, values=list(variants_by_label), width=54,
        )
        variant_picker.grid(row=row, column=1, columnspan=3, sticky="ew", padx=6, pady=3)
        variant_picker.bind("<KeyRelease>", search_variant_choices)

        row += 1
        ttk.Label(wrapper, text="Texture role").grid(row=row, column=0, sticky="w", pady=3)
        role_picker = ttk.Combobox(
            wrapper, textvariable=role,
            values=[
                *recent_values.get("role", []),
                *[item["name"] for item in role_choices
                  if item["name"] not in recent_values.get("role", [])],
            ], width=35,
        )
        role_picker.grid(row=row, column=1, columnspan=2, sticky="ew", padx=6, pady=3)

        row += 1
        ttk.Label(wrapper, text="Usage context").grid(row=row, column=0, sticky="w", pady=3)
        usage_picker = ttk.Combobox(
            wrapper, textvariable=usage,
            values=[
                *recent_values.get("usage", []),
                *[item for item in ("Interior", "Exterior", "Character", "Environment")
                  if item not in recent_values.get("usage", [])],
            ],
            width=35,
        )
        usage_picker.grid(row=row, column=1, columnspan=2, sticky="ew", padx=6, pady=3)

        row += 1
        ttk.Label(wrapper, text="Classification status").grid(
            row=row, column=0, sticky="w", pady=3
        )
        ttk.Combobox(
            wrapper, textvariable=status,
            values=["confirmed", "suggested", "unverified"],
            state="readonly", width=18,
        ).grid(row=row, column=1, sticky="w", padx=6, pady=3)

        row += 1
        ttk.Label(wrapper, text="Preset").grid(row=row, column=0, sticky="w", pady=3)
        preset_names = sorted(database.documentation_presets(), key=str.casefold)
        preset_picker = ttk.Combobox(
            wrapper, textvariable=preset, values=preset_names, state="readonly", width=35,
        )
        preset_picker.grid(row=row, column=1, sticky="ew", padx=6, pady=3)

        def load_preset(_event: Any = None) -> None:
            values = database.documentation_presets().get(preset.get(), {})
            for key, variable in value_vars.items():
                variable.set(values.get(key, ""))
                operations[key].set(values.get(f"{key}_operation", "Keep existing"))
            category.set(values.get("category", ""))
            entity.set(values.get("entity", ""))
            role.set(values.get("role", "Unspecified"))
            entity_type.set(values.get("entity_type", entity_type.get()))
            usage.set(values.get("usage", ""))
            status.set(values.get("status", "unverified"))

        preset_picker.bind("<<ComboboxSelected>>", load_preset)

        def values_for_preset() -> dict[str, Any]:
            values = {key: variable.get() for key, variable in value_vars.items()}
            values.update({
                f"{key}_operation": operations[key].get() for key in value_vars
            })
            values.update({
                "category": category.get(), "entity": entity.get(), "role": role.get(),
                "usage": usage.get(), "status": status.get(),
                "entity_type": entity_type.get(),
            })
            return values

        def save_preset() -> None:
            name = simpledialog.askstring("Save preset", "Preset name:", parent=dialog)
            if not name or not name.strip():
                return
            try:
                database.save_documentation_preset(name, values_for_preset())
            except (ValueError, sqlite3.Error) as error:
                messagebox.showerror("Could not save preset", str(error), parent=dialog)
                return
            names = sorted(database.documentation_presets(), key=str.casefold)
            preset_picker.configure(values=names)
            preset.set(name.strip())
            self._sqlite_dirty = True

        ttk.Button(wrapper, text="Save preset…", command=save_preset).grid(
            row=row, column=2, sticky="ew", pady=3
        )

        def load_texture(index: int) -> None:
            nonlocal current_index
            current_index = index
            texture_id = ordered_ids[index]
            record = database.get_texture(texture_id)
            if record is None:
                header.set(f"Texture {index + 1} of {len(ordered_ids)} — unavailable")
                return
            header.set(
                f"Texture {index + 1} of {len(ordered_ids)} · {record['game']} · "
                f"{record['file_name']}"
            )
            sample_names = []
            for selected_id in ordered_ids[:5]:
                selected_record = database.get_texture(selected_id)
                if selected_record is not None:
                    sample_names.append(selected_record["file_name"])
            remainder = len(ordered_ids) - len(sample_names)
            selection_summary.set(
                f"Selected ({len(ordered_ids)}): {', '.join(sample_names)}"
                + (f", and {remainder} more" if remainder > 0 else "")
            )
            display_name.set((record.get("metadata") or {}).get("display_name", ""))
            description.set(record["description"])
            tags.set(", ".join(record["tags"]))
            folder.set(record["folder"])
            for operation in operations.values():
                operation.set("Keep existing")
            category.set("")
            entity.set("")
            role.set("Unspecified")
            usage.set("")
            status.set("unverified")
            variant.set("")

        def build_patch(*, include_text: bool) -> dict[str, Any]:
            patch: dict[str, Any] = {}
            for key, variable in value_vars.items():
                if not include_text:
                    continue
                operation = operations[key].get()
                value = variable.get().strip()
                if operation == "Keep existing":
                    continue
                if key == "tags":
                    parsed = list(dict.fromkeys(
                        item.strip() for item in re.split(r"[,;]", value) if item.strip()
                    ))
                    if operation == "Add":
                        if parsed:
                            patch["tags_add"] = parsed
                    elif operation == "Replace":
                        patch["tags"] = parsed
                    continue
                patch[key] = "" if operation == "Clear" else value
            return patch

        def selected_classification() -> tuple[str | None, str | None]:
            category_id = categories_by_label.get(category.get().strip())
            entity_id = entities_by_label.get(entity.get().strip())
            if category.get().strip() and category_id is None:
                raise ValueError("Choose a category from the list or create it first.")
            if entity.get().strip() and entity_id is None:
                raise ValueError("Choose an entity from the suggestions or create it first.")
            return category_id, entity_id

        def apply_to(ids: Iterable[str], *, include_text: bool) -> bool:
            try:
                category_id, entity_id = selected_classification()
                fields = build_patch(include_text=include_text)
                variant_id = None
                if include_text and variant.get().strip():
                    variant_id = variants_by_label.get(variant.get().strip())
                    if variant_id is None:
                        raise ValueError("Choose a variant texture from the suggestions.")
                token = database.create_documentation_undo_capture(ids)
                try:
                    database.apply_documentation(
                        ids, fields=fields, category_id=category_id, entity_id=entity_id,
                        variant_of=variant_id,
                        role=role.get(), usage_context=usage.get(),
                        confirmation_status=status.get(),
                    )
                    if category_id or entity_id:
                        database.remember_documentation_values({
                            "category": category_id or "",
                            "entity": entity_id or "",
                            "role": role.get() if entity_id else "",
                            "usage": usage.get() if entity_id else "",
                        })
                except (ValueError, sqlite3.Error):
                    database.discard_documentation_undo_capture(token)
                    raise
                history_added = self._push_sqlite_documentation_delta(token)
                if category_id or entity_id:
                    self._sqlite_dirty = True
                self.refresh()
                return history_added or bool(category_id or entity_id)
            except (ValueError, sqlite3.Error) as error:
                messagebox.showerror("Could not save documentation", str(error), parent=dialog)
                return False

        buttons = ttk.Frame(wrapper)
        buttons.grid(row=row + 1, column=0, columnspan=4, sticky="ew", pady=(14, 0))
        ttk.Button(
            buttons, text="Apply shared classifications",
            command=lambda: apply_to(ordered_ids, include_text=False),
        ).pack(side="left")
        ttk.Button(
            buttons, text="Apply all fields to selected…",
            command=lambda: self._quick_document_apply_all(
                dialog, ordered_ids, apply_to,
            ),
        ).pack(side="left", padx=6)
        ttk.Button(
            buttons, text="Save this texture",
            command=lambda: apply_to((ordered_ids[current_index],), include_text=True),
        ).pack(side="right")

        def save_and_next() -> None:
            if not apply_to((ordered_ids[current_index],), include_text=True):
                return
            if current_index + 1 < len(ordered_ids):
                load_texture(current_index + 1)
            else:
                dialog.destroy()

        ttk.Button(buttons, text="Save and next →", command=save_and_next).pack(
            side="right", padx=6
        )
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="right")
        wrapper.columnconfigure(1, weight=1)
        wrapper.columnconfigure(2, weight=1, minsize=140)
        wrapper.columnconfigure(3, minsize=140)
        load_texture(0)
        display_name_entry = wrapper.grid_slaves(row=2, column=1)
        if display_name_entry:
            display_name_entry[0].focus_set()
        dialog.bind("<Control-Return>", lambda _event: save_and_next())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        return "break"

    def _quick_document_create_category(
        self, database: SQLiteCatalog, category_choices: list[dict[str, Any]],
        category: tk.StringVar, picker: Any, by_label: dict[str, str], labeler: Any,
    ) -> None:
        name = simpledialog.askstring("Create category", "Category name:", parent=self.root)
        if not name or not name.strip():
            return
        token = database.create_catalog_undo_capture()
        try:
            identifier = database.add_category(
                name.strip(), parent_id=by_label.get(category.get().strip())
            )
            category_choices[:] = database.categories()
            by_label.clear()
            labels = []
            for item in category_choices:
                label = labeler(item)
                if label in by_label:
                    label = f"{label} [{item['id'][:6]}]"
                by_label[label] = item["id"]
                labels.append(label)
            picker.configure(values=labels)
            category.set(next(label for label, item_id in by_label.items() if item_id == identifier))
            self._push_sqlite_catalog_capture("Create category", token)
        except (ValueError, sqlite3.Error) as error:
            database.discard_catalog_undo_capture(token)
            messagebox.showerror("Could not create category", str(error), parent=self.root)

    def _quick_document_create_entity(
        self, database: SQLiteCatalog, entity: tk.StringVar,
        picker: Any, by_label: dict[str, str], entity_type: tk.StringVar,
    ) -> None:
        name = simpledialog.askstring("Create entity", "Entity name:", parent=self.root)
        if not name or not name.strip():
            return
        token = database.create_catalog_undo_capture()
        try:
            identifier = database.create_entity(
                name.strip(), entity_type.get().strip() or "Other",
                confirmation_status="unverified"
            )
            choices, _ = database.search_entities(name.strip(), limit=30)
            by_label.clear()
            labels = []
            for item in choices:
                label = f"{item['name']} · {item['entity_type']}"
                if label in by_label:
                    label = f"{label} [{item['id'][:6]}]"
                by_label[label] = item["id"]
                labels.append(label)
            picker.configure(values=labels)
            entity.set(next(label for label, item_id in by_label.items() if item_id == identifier))
            self._push_sqlite_catalog_capture("Create entity", token)
        except (ValueError, sqlite3.Error) as error:
            database.discard_catalog_undo_capture(token)
            messagebox.showerror("Could not create entity", str(error), parent=self.root)

    def _quick_document_apply_all(
        self, dialog: Any, texture_ids: list[str], callback: Any,
    ) -> None:
        if not messagebox.askyesno(
            "Apply documentation to selected textures",
            f"Apply the chosen documentation fields to all {len(texture_ids):,} selected textures?",
            parent=dialog,
        ):
            return
        callback(texture_ids, include_text=True)

    def bulk_edit_selected(self) -> None:
        if not self._confirm_detail_draft():
            return
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showinfo("SQLite catalog required", "Bulk editing requires SQLite.", parent=self.root)
            return
        count = self._matching_texture_count() if self._select_all_matching else len(
            self._selected_texture_ids
        )
        if not count:
            messagebox.showinfo("Select textures", "Select one or more textures to edit.", parent=self.root)
            return

        dialog = tk.Toplevel(self.root)
        dialog.title("Bulk edit textures")
        dialog.transient(self.root)
        dialog.grab_set()
        ttk.Label(
            dialog,
            text=f"{count:,} texture(s) will be affected. Leave a field unchanged to preserve its values.",
            wraplength=480,
        ).grid(row=0, column=0, columnspan=3, sticky="w", padx=12, pady=10)

        editable = (
            ("game", "Game title", "replace"),
            ("description", "Description", "replace"),
            ("tags", "Tags", "append"),
            ("folder", "Folder", "replace"),
            ("source_kind", "Classification", "replace"),
            ("alpha_behavior", "Transparency observation", "replace"),
            ("alpha_notes", "Transparency notes", "replace"),
        )
        operation_choices = {
            "replace": ("Leave unchanged", "Replace", "Clear"),
            "append": ("Leave unchanged", "Replace", "Append", "Remove", "Clear"),
        }
        edits: dict[str, tuple[tk.StringVar, tk.StringVar]] = {}
        for row, (field, label, kind) in enumerate(editable, start=1):
            ttk.Label(dialog, text=label).grid(row=row, column=0, sticky="w", padx=12, pady=3)
            operation = tk.StringVar(value="Leave unchanged")
            value = tk.StringVar()
            ttk.Combobox(
                dialog, textvariable=operation, values=operation_choices[kind],
                state="readonly", width=18,
            ).grid(row=row, column=1, sticky="ew", padx=4, pady=3)
            ttk.Entry(dialog, textvariable=value, width=32).grid(
                row=row, column=2, sticky="ew", padx=4, pady=3
            )
            edits[field] = (operation, value)

        def commit() -> None:
            patch: dict[str, Any] = {}
            for field, (operation_var, value_var) in edits.items():
                operation = operation_var.get()
                value = value_var.get().strip()
                if operation == "Leave unchanged":
                    continue
                if operation != "Clear" and not value:
                    messagebox.showerror("Missing value", f"Enter a value for {field}.", parent=dialog)
                    return
                if field == "tags":
                    selected_tags = [part.strip() for part in re.split(r"[,;]", value) if part.strip()]
                    if operation == "Clear":
                        patch[field] = []
                    elif operation == "Replace":
                        patch[field] = list(dict.fromkeys(selected_tags))
                    else:
                        patch[field] = (operation, list(dict.fromkeys(selected_tags)))
                else:
                    patch[field] = "" if operation == "Clear" else value
            if not patch:
                dialog.destroy()
                return
            if not messagebox.askyesno(
                "Confirm bulk edit",
                f"Apply the selected changes to {count:,} texture(s)?",
                parent=dialog,
            ):
                return
            fields = tuple(patch)
            token = self._capture_bulk_selection(fields)
            cancellation = threading.Event()
            progress = tk.Toplevel(dialog)
            progress.title("Applying bulk edit")
            progress.transient(dialog)
            progress.grab_set()
            progress.protocol("WM_DELETE_WINDOW", cancellation.set)
            progress_label = tk.StringVar(value=f"Processing 0 of {count:,} textures…")
            ttk.Label(progress, textvariable=progress_label).pack(padx=16, pady=(14, 8))
            progress_bar = ttk.Progressbar(progress, maximum=count, length=360)
            progress_bar.pack(padx=16, pady=4)
            ttk.Button(
                progress, text="Cancel", command=cancellation.set
            ).pack(anchor="e", padx=16, pady=12)

            def report_progress(processed: int) -> None:
                progress_bar["value"] = processed
                progress_label.set(f"Processing {processed:,} of {count:,} textures…")
                progress.update()

            try:
                tag_operation = None
                if isinstance(patch.get("tags"), tuple):
                    operation, tags = patch.pop("tags")
                    tag_operation = (operation, tags)
                if patch or tag_operation:
                    database.update_textures_fields(
                        database.undo_capture_texture_ids(token), patch,
                        tag_operation=tag_operation,
                        cancel_event=cancellation,
                        progress_callback=report_progress,
                    )
                self._push_sqlite_delta("Bulk texture edit", token)
            except (ValueError, OSError, sqlite3.Error) as error:
                progress.destroy()
                dialog.grab_set()
                database.discard_undo_capture(token)
                messagebox.showerror("Bulk edit failed", str(error), parent=dialog)
                return
            progress.destroy()
            dialog.grab_set()
            dialog.destroy()
            self.refresh()
            messagebox.showinfo("Bulk edit complete", f"Updated {count:,} selected texture(s).",
                                parent=self.root)

        buttons = ttk.Frame(dialog)
        buttons.grid(row=len(editable) + 1, column=0, columnspan=3, sticky="e", padx=12, pady=10)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="Apply", command=commit).pack(side="right", padx=6)
        dialog.columnconfigure(2, weight=1)

    def clear_details(self) -> None:
        self._detail_id = None
        self._detail_baseline = None
        self._set_detail_action_state(False)
        self._cancel_thumbnail_requests("main-detail")
        self._detail_preview_image = None
        if hasattr(self, "_detail_preview_canvas"):
            self._set_preview_canvas_text(
                self._detail_preview_canvas, "Select a texture for a local preview."
            )
        if hasattr(self, "_detail_classification"):
            self._detail_classification.set("No categories or entity associations.")
        for variable in self.detail_vars.values():
            variable.set("")
        associations = getattr(self, "detail_associations", None)
        if associations is not None:
            for item_id in associations.get_children():
                associations.delete(item_id)
        getattr(self, "_detail_association_items", {}).clear()
        getattr(self, "_detail_category_labels", {}).clear()
        getattr(self, "_detail_entity_labels", {}).clear()
        getattr(self, "_detail_variant_labels", {}).clear()
        getattr(self, "_detail_variant_navigation_labels", {}).clear()
        variant_navigation_picker = getattr(
            self, "detail_variant_navigation_picker", None,
        )
        if variant_navigation_picker is not None:
            variant_navigation_picker.configure(values=())
        for name in ("detail_variant_previous", "detail_variant_next", "detail_variant_open"):
            button = getattr(self, name, None)
            if button is not None:
                button.configure(state="disabled")
        variant_status = getattr(self, "detail_variant_navigation_status", None)
        if variant_status is not None:
            variant_status.set("No linked variants")
        remove_associations = getattr(
            self, "remove_detail_associations_button", None
        )
        if remove_associations is not None:
            remove_associations.state(["disabled"])
        for variable in getattr(self, "reference_vars", {}).values():
            variable.set("")
        self.folder_picker.set("")
        self.alpha_notes_text.delete("1.0", "end")
        self.path_label.configure(text="Select a texture to edit its details.")
        self.file_status.configure(text="")

    def _catalog_snapshot(self) -> tuple[list[dict[str, Any]], list[str]]:
        return copy.deepcopy(self.catalog.textures), self.catalog.folders.copy()

    def _record_undo(self, action: str, before: tuple[Any, Any]) -> None:
        after = self._catalog_snapshot()
        if before == after:
            return
        history = getattr(self, "_undo_history", [])
        if history and history[-1][2] != before:
            history.clear()
        history.append((action, before, after))
        del history[:-5]
        self._undo_history = history

    def undo_catalog_change(self) -> None:
        if getattr(self, "_scan_active", False):
            messagebox.showinfo("Scan in progress", "Wait for the scan to finish before undoing.",
                                parent=self.root)
            return
        database = self._active_sqlite_catalog()
        if database is not None:
            if not self._confirm_detail_draft():
                return
            history = getattr(self, "_sqlite_undo_history", [])
            if not history:
                messagebox.showinfo("Undo", "There is no catalog change to undo.", parent=self.root)
                return
            _action, texture_id, before, after = history.pop()
            if _action == "recognition scan":
                try:
                    database.undo_scanned_import(before["token"])
                    database.discard_scanned_import_undo(before["token"])
                except (ValueError, sqlite3.Error) as error:
                    history.append((_action, texture_id, before, after))
                    messagebox.showerror("Could not undo scan", str(error), parent=self.root)
                    return
                self._sqlite_dirty = True
                self.clear_details()
                self.refresh()
                return
            if _action == "atlas region":
                try:
                    database.restore_atlas_region_state(
                        before["region_id"],
                        before["state"],
                        expected_state=after["state"],
                    )
                except (ValueError, sqlite3.Error) as error:
                    history.append((_action, texture_id, before, after))
                    messagebox.showerror("Could not undo atlas region", str(error), parent=self.root)
                    return
                self._sqlite_redo_history.append((_action, texture_id, before, after))
                self._sqlite_dirty = True
                self.clear_details()
                self.refresh()
                return
            if _action == "sqlite delta":
                token = before["token"]
                try:
                    database.apply_undo_capture(token, undo=True)
                except (ValueError, sqlite3.Error) as error:
                    history.append((_action, texture_id, before, after))
                    messagebox.showerror("Could not undo catalog change", str(error), parent=self.root)
                    return
                self._sqlite_redo_history.append((_action, texture_id, before, after))
                self._sqlite_dirty = True
                self.clear_details()
                self.refresh()
                return
            if _action == "sqlite catalog":
                token = before["token"]
                try:
                    database.apply_catalog_undo_capture(token, undo=True)
                except (ValueError, sqlite3.Error) as error:
                    history.append((_action, texture_id, before, after))
                    messagebox.showerror(
                        "Could not undo catalog change", str(error), parent=self.root
                    )
                    return
                self._sqlite_redo_history.append((_action, texture_id, before, after))
                self._sqlite_dirty = True
                self.clear_details()
                self.refresh()
                return
            if _action == "sqlite documentation":
                token = before["token"]
                try:
                    database.apply_documentation_undo(token, undo=True)
                except (ValueError, sqlite3.Error) as error:
                    history.append((_action, texture_id, before, after))
                    messagebox.showerror(
                        "Could not undo documentation", str(error), parent=self.root
                    )
                    return
                self._sqlite_redo_history.append((_action, texture_id, before, after))
                self._sqlite_dirty = True
                self.clear_details()
                self.refresh()
                return
            if _action == "add texture":
                marker = (
                    database.connection.total_changes,
                    database.connection.execute("PRAGMA data_version").fetchone()[0],
                )
                if marker != after.get("mutation_marker"):
                    history.append((_action, texture_id, before, after))
                    messagebox.showinfo(
                        "Undo unavailable",
                        "The catalog changed after this texture was added. Undo was "
                        "not applied because later documentation could be lost.",
                        parent=self.root,
                    )
                    return
                database.delete_texture(texture_id)
                self._sqlite_dirty = True
                self.table.selection_remove(*self.table.selection())
                self.refresh()
                return
            if _action == "create folder":
                if not database.delete_empty_folder(after["name"]):
                    history.append((_action, texture_id, before, after))
                    messagebox.showinfo(
                        "Undo unavailable", "The folder is now in use and cannot be undone.",
                        parent=self.root,
                    )
                    return
                self._sqlite_dirty = True
                self.refresh()
                return
            if _action == "folder scan":
                marker = (
                    database.connection.total_changes,
                    database.connection.execute("PRAGMA data_version").fetchone()[0],
                )
                if marker != after.get("mutation_marker"):
                    history.append((_action, texture_id, before, after))
                    messagebox.showinfo(
                        "Undo unavailable",
                        "The catalog changed after this scan. Undo was not applied "
                        "because later documentation could be lost.",
                        parent=self.root,
                    )
                    return
                database.delete_textures(before["ids"])
                for folder_name in before["folders"]:
                    database.delete_empty_folder(folder_name)
                self._sqlite_dirty = True
                self.refresh()
                return
            current = database.get_texture(texture_id)
            if current is None or any(current.get(field) != value for field, value in after.items()):
                history.append((_action, texture_id, before, after))
                messagebox.showinfo(
                    "Undo unavailable",
                    "The catalog changed after this action. Undo was not applied; "
                    "the existing history was retained to protect later changes.",
                    parent=self.root,
                )
                return
            try:
                database.update_texture_fields(texture_id, before)
            except (ValueError, sqlite3.Error) as error:
                history.append((_action, texture_id, before, after))
                messagebox.showerror("Could not undo catalog change", str(error), parent=self.root)
                return
            self._sqlite_dirty = True
            self.table.selection_remove(*self.table.selection())
            self.clear_details()
            self.refresh()
            return
        history = getattr(self, "_undo_history", [])
        previous_action = history[-1] if history else None
        if not self._confirm_detail_draft():
            return
        history = getattr(self, "_undo_history", [])
        if history and history[-1] is not previous_action:
            self.status.set("Texture details saved. Choose Undo again to undo the saved edit.")
            return
        if not history:
            messagebox.showinfo("Undo", "There is no catalog change to undo.", parent=self.root)
            return
        if self._catalog_snapshot() != history[-1][2]:
            history.clear()
            messagebox.showinfo(
                "Undo unavailable",
                "The catalog changed after the last undoable action. Undo history was cleared "
                "to avoid losing those later changes.",
                parent=self.root,
            )
            return
        _, before, _ = history.pop()
        self.catalog.textures, self.catalog.folders = before
        self.catalog._reindex()
        self.catalog._dirty = (
            self._catalog_snapshot() != getattr(self, "_saved_catalog_snapshot", None)
        )
        self.table.selection_remove(*self.table.selection())
        self.clear_details()
        self.refresh()

    def redo_catalog_change(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showinfo(
                "Redo", "Redo is available for SQLite catalog edits.", parent=self.root
            )
            return
        if not self._confirm_detail_draft():
            return
        history = self._sqlite_redo_history
        if not history:
            messagebox.showinfo("Redo", "There is no catalog change to redo.", parent=self.root)
            return
        action = history.pop()
        try:
            if action[0] == "atlas region":
                database.restore_atlas_region_state(
                    action[2]["region_id"],
                    action[3]["state"],
                    expected_state=action[2]["state"],
                )
            elif action[0] == "sqlite documentation":
                database.apply_documentation_undo(action[2]["token"], undo=False)
            elif action[0] == "sqlite catalog":
                database.apply_catalog_undo_capture(action[2]["token"], undo=False)
            else:
                database.apply_undo_capture(action[2]["token"], undo=False)
        except (ValueError, sqlite3.Error) as error:
            history.append(action)
            messagebox.showerror("Could not redo catalog change", str(error), parent=self.root)
            return
        self._sqlite_undo_history.append(action)
        self._sqlite_dirty = True
        self.clear_details()
        self.refresh()

    def assign_selected_folder(self, _event: Any = None) -> None:
        if not self._confirm_detail_draft():
            return
        entry = self._selected_entry()
        if not entry:
            return
        selected = self.folder_picker.get()
        folder = "" if selected == UNFILED_LABEL else selected
        database = self._active_sqlite_catalog()
        if database is not None:
            previous = entry["folder"]
            if previous == folder:
                return
            token = database.create_undo_capture(("folder",), texture_ids=(entry["id"],))
            try:
                database.update_texture_fields(entry["id"], {"folder": folder})
            except (ValueError, sqlite3.Error) as error:
                database.discard_undo_capture(token)
                messagebox.showerror("Could not assign folder", str(error), parent=self.root)
                return
            self._push_sqlite_delta("Folder assignment", token)
            self.detail_vars["folder"].set(folder)
            self._detail_id = entry["id"]
            self._detail_baseline = self._detail_values()
            self.refresh()
            if self.table.exists(entry["id"]):
                self.table.selection_set(entry["id"])
            return
        before = self._catalog_snapshot()
        if self.catalog.assign_folder(entry["id"], folder):
            self._record_undo("folder assignment", before)
            self.detail_vars["folder"].set(folder)
            self._detail_id = entry["id"]
            self._detail_baseline = self._detail_values()
            self.refresh()
            self.table.selection_set(entry["id"])

    def save_details(self) -> bool:
        database = self._active_sqlite_catalog()
        if database is not None:
            return self._save_sqlite_details(database)
        selected = self._selected_entry()
        detail_id = getattr(self, "_detail_id", None)
        entry = next(
            (row for row in self.catalog.textures if row["id"] == detail_id), None
        ) if detail_id else selected
        if detail_id and (selected is None or selected["id"] != detail_id):
            return False
        if not entry:
            messagebox.showinfo("Select a texture", "Select a texture before editing its details.")
            return False
        serial_field = self.detail_vars.get("game_serial")
        serial_text = serial_field.get().strip() if serial_field else entry["game_serial"]
        serial = normalize_serial(serial_text) if serial_text else ""
        if serial_text and not serial:
            messagebox.showerror("Invalid game serial", "Enter a serial such as SLUS-12345, or leave it blank.")
            return False
        before = self._catalog_snapshot()
        previous = entry.copy()
        previous_folders = self.catalog.folders.copy()
        entry["game"] = self.detail_vars["game"].get().strip() or "Unassigned"
        entry["game_serial"] = serial
        entry["description"] = self.detail_vars["description"].get().strip()
        metadata = dict(entry.get("metadata") or {})
        display_name_field = self.detail_vars.get("display_name")
        display_name = display_name_field.get().strip() if display_name_field else ""
        if display_name:
            metadata["display_name"] = display_name
        else:
            metadata.pop("display_name", None)
        entry["metadata"] = metadata
        entry["tags"] = list(dict.fromkeys(
            tag.strip() for tag in re.split(r"[,;]", self.detail_vars["tags"].get()) if tag.strip()
        ))
        entry["folder"] = self.detail_vars["folder"].get().strip().strip("/\\")
        entry["alpha_behavior"] = (
            self.detail_vars["alpha_behavior"].get().strip() or ALPHA_BEHAVIOR_OPTIONS[0]
        )
        entry["alpha_notes"] = self.alpha_notes_text.get("1.0", "end-1c").strip()
        if entry["folder"]:
            self.catalog.add_folder(entry["folder"])
        duplicate = next(
            (row for row in self.catalog.textures
             if row is not entry and _entry_key(row) == _entry_key(entry)),
            None,
        )
        if duplicate:
            _combine_metadata(duplicate, entry)
            self.catalog.remove(entry["id"])
            entry = duplicate
        else:
            self.catalog._reindex()
        if duplicate or entry != previous or self.catalog.folders != previous_folders:
            self.catalog.mark_dirty()
        self._record_undo("texture details", before)
        self._detail_id = None
        self._detail_baseline = None
        self.refresh()
        if self.table.exists(entry["id"]):
            self.table.selection_set(entry["id"])
            self.on_select()
        return True

    def _save_sqlite_details(self, database: SQLiteCatalog) -> bool:
        selected = self._selected_entry()
        detail_id = getattr(self, "_detail_id", None)
        entry = database.get_texture(detail_id) if detail_id else selected
        if detail_id and (selected is None or selected["id"] != detail_id):
            return False
        if not entry:
            messagebox.showinfo("Select a texture", "Select a texture before editing its details.")
            return False
        serial_field = self.detail_vars.get("game_serial")
        serial_text = serial_field.get().strip() if serial_field else entry["game_serial"]
        serial = normalize_serial(serial_text) if serial_text else ""
        if serial_text and not serial:
            messagebox.showerror(
                "Invalid game serial",
                "Enter a serial such as SLUS-12345, or leave it blank.",
                parent=self.root,
            )
            return False
        fields = {
            "game": self.detail_vars["game"].get().strip() or "Unassigned",
            "game_serial": serial,
            "alpha_behavior": self.detail_vars["alpha_behavior"].get().strip(),
            "alpha_notes": self.alpha_notes_text.get("1.0", "end-1c").strip(),
        }
        category_text = self.detail_vars["category"].get().strip()
        entity_text = self.detail_vars["entity"].get().strip()
        category_id = self._detail_category_labels.get(category_text)
        entity_id = self._detail_entity_labels.get(entity_text)
        if category_text and category_id is None:
            messagebox.showerror(
                "Choose a category", "Choose a category suggestion or create it first.",
                parent=self.root,
            )
            return False
        if entity_text and entity_id is None:
            messagebox.showerror(
                "Choose an entity", "Choose an entity suggestion or create it first.",
                parent=self.root,
            )
            return False
        variant_text = self.detail_vars["variant"].get().strip()
        variant_id = self._detail_variant_labels.get(variant_text)
        if variant_text and variant_id is None:
            messagebox.showerror(
                "Choose a variant", "Choose a texture suggestion from the list.",
                parent=self.root,
            )
            return False
        existing_variants = {
            row["target_texture_id"] for row in database.connection.execute(
                """SELECT target_texture_id FROM texture_relationships
                   WHERE source_texture_id=? AND relation_type='variant_of'""",
                (entry["id"],),
            )
        }
        if variant_id and existing_variants and variant_id not in existing_variants:
            messagebox.showerror(
                "Existing variant association",
                "This texture already has a different variant association. "
                "The inspector preserves existing relationships rather than replacing them.",
                parent=self.root,
            )
            return False
        documentation_fields = {
            "description": self.detail_vars["description"].get().strip(),
            "tags": list(dict.fromkeys(
                tag.strip() for tag in re.split(
                    r"[,;]", self.detail_vars["tags"].get()
                ) if tag.strip()
            )),
            "folder": self.detail_vars["folder"].get().strip().strip("/\\"),
        }
        display_name = self.detail_vars["display_name"].get().strip()
        if display_name != (entry.get("metadata") or {}).get("display_name", ""):
            documentation_fields["display_name"] = display_name
        category_changed = category_text != self._detail_saved_category
        entity_changed = (
            entity_text != self._detail_saved_entity
            or self.detail_vars["role"].get() != self._detail_saved_role
            or self.detail_vars["usage_context"].get() != self._detail_saved_usage
        )
        status_changed = (
            self.detail_vars["confirmation_status"].get() != self._detail_saved_status
            and not category_changed and not entity_changed
        )
        category_to_apply = category_id if category_changed or status_changed else None
        entity_to_apply = entity_id if entity_changed or status_changed else None
        documentation_token = database.create_documentation_undo_capture(
            (entry["id"],)
        )
        token = database.create_undo_capture(
            tuple(fields), texture_ids=(entry["id"],)
        )
        try:
            with database.transaction():
                database.apply_documentation(
                    (entry["id"],), fields=documentation_fields,
                    category_id=category_to_apply, entity_id=entity_to_apply,
                    variant_of=variant_id,
                    role=self.detail_vars["role"].get().strip() or "Unspecified",
                    usage_context=self.detail_vars["usage_context"].get().strip(),
                    confirmation_status=(
                        self.detail_vars["confirmation_status"].get().strip()
                        or "unverified"
                    ),
                )
                changed = database.update_texture_fields(entry["id"], fields)
        except (ValueError, sqlite3.Error) as error:
            database.discard_documentation_undo_capture(documentation_token)
            database.discard_undo_capture(token)
            messagebox.showerror(
                "Could not save documentation", str(error), parent=self.root,
            )
            return False
        self._push_sqlite_documentation_delta(documentation_token)
        if category_id or entity_id:
            database.remember_documentation_values({
                "category": category_id or "",
                "entity": entity_id or "",
                "role": self.detail_vars["role"].get().strip() if entity_id else "",
                "usage": (
                    self.detail_vars["usage_context"].get().strip()
                    if entity_id else ""
                ),
            })
            self._detail_recent_values = database.recent_documentation_values()
        if changed:
            self._push_sqlite_delta("Texture details", token)
        else:
            database.discard_undo_capture(token)
        self._detail_id = None
        self._detail_baseline = None
        self.refresh()
        if entry["id"] in self._current_main_visible_ids():
            self._set_current_main_selection((entry["id"],))
            self.on_select()
        return True

    def remove_texture(self) -> None:
        if not self._confirm_detail_draft():
            return
        entry = self._selected_entry()
        if not entry:
            messagebox.showinfo("Select a texture", "Select a texture to remove from this database.")
            return
        database = self._active_sqlite_catalog()
        if not messagebox.askyesno(
            "Remove texture",
            f'Remove "{entry["file_name"]}" from this database?\n\n'
            "The original file will not be deleted. This catalog removal can be undone.",
            parent=self.root,
        ):
            return
        if database is not None:
            token = database.create_catalog_undo_capture()
            try:
                removed = database.delete_texture(entry["id"])
            except (ValueError, sqlite3.Error) as error:
                database.discard_catalog_undo_capture(token)
                messagebox.showerror("Could not remove texture", str(error), parent=self.root)
                return
            if removed:
                self._push_sqlite_catalog_capture("Remove texture", token)
            else:
                database.discard_catalog_undo_capture(token)
            self.clear_details()
            self.refresh()
            return
        before = self._catalog_snapshot()
        self.catalog.remove(entry["id"])
        self._record_undo("remove texture", before)
        self.clear_details()
        self.refresh()

    def relink_file(self) -> None:
        if not self._confirm_detail_draft():
            return
        entry = self._selected_entry()
        if not entry:
            messagebox.showinfo("Select a texture", "Select a texture whose source file you want to locate.")
            return
        filename = filedialog.askopenfilename(
            title="Locate texture file",
            initialdir=str(Path(entry["path"]).parent) if entry["path"] else None,
        )
        if not filename:
            return
        database = self._active_sqlite_catalog()
        if database is not None:
            if not messagebox.askyesno(
                "Relink texture",
                "This changes only the catalog's local file association and can be undone. "
                "The files themselves are not changed. Continue?",
                parent=self.root,
            ):
                return
            token = database.create_catalog_undo_capture()
            try:
                path = Path(filename).expanduser().resolve()
                stat = path.stat()
                entry = database.relink_texture(
                    entry["id"],
                    path,
                    {
                        "file_size": stat.st_size,
                        "file_sha256": _file_sha256(path),
                        "image_format": path.suffix.lstrip(".").lower(),
                        "source_kind": classify_folder(
                            path.parent, getattr(self, "_folder_classification_rules", ())
                        ) or entry["source_kind"],
                        **image_metadata(path),
                    },
                )
            except (OSError, ValueError, sqlite3.Error) as error:
                database.discard_catalog_undo_capture(token)
                messagebox.showerror("Could not relink texture", str(error), parent=self.root)
                return
            self._push_sqlite_catalog_capture("Relink local file", token)
            self.refresh()
            if self.table.exists(entry["id"]):
                self.table.selection_set(entry["id"])
            self._detail_id = None
            self.on_select()
            return
        before = self._catalog_snapshot()
        try:
            entry = self.catalog.relink(entry["id"], filename)
        except (OSError, ValueError) as error:
            messagebox.showerror("Could not relink texture", str(error))
            return
        self._record_undo("relink texture", before)
        self.refresh()
        self.table.selection_set(entry["id"])
        self._detail_id = None
        self.on_select()

    def load_serial_title_mapping(self) -> None:
        filename = filedialog.askopenfilename(
            title="Load serial/title mapping",
            filetypes=(("CSV files", "*.csv"), ("All files", "*.*")),
        )
        if not filename:
            return
        try:
            titles = _load_serial_title_mapping(filename)
        except (OSError, UnicodeError, ValueError, csv.Error) as error:
            messagebox.showerror("Could not load serial/title mapping", str(error), parent=self.root)
            return
        self._user_title_mapping = titles
        count = len(titles)
        messagebox.showinfo(
            "Serial/title mapping loaded",
            f"Loaded {count} serial/title {'mapping' if count == 1 else 'mappings'} "
            "for this app session only.",
            parent=self.root,
        )

    def _title_suggestions(self) -> dict[str, str]:
        titles = dict(getattr(self, "_user_title_mapping", {}))
        database = self._active_sqlite_catalog()
        if database is not None:
            titles.update(database.serial_title_suggestions())
            return titles
        catalog = getattr(self, "catalog", None)
        if catalog is not None:
            titles.update(catalog.serial_title_suggestions())
        return titles

    def remember_title_mapping(self) -> None:
        try:
            _save_title_mapping(self._user_title_mapping)
        except (OSError, ValueError, RuntimeError) as error:
            messagebox.showerror("Could not remember title mapping", str(error), parent=self.root)
            return
        messagebox.showinfo(
            "Title mapping remembered",
            "The current mapping will be loaded in future sessions. Later changes are session-only "
            "unless you remember them again.",
            parent=self.root,
        )

    def forget_title_mapping(self) -> None:
        try:
            _title_mapping_config_path().unlink(missing_ok=True)
        except (OSError, RuntimeError) as error:
            messagebox.showerror("Could not forget title mapping", str(error), parent=self.root)
            return
        messagebox.showinfo(
            "Saved title mapping forgotten",
            "The current session mapping has not been changed.",
            parent=self.root,
        )

    def open_database(self) -> None:
        if self._scan_active:
            messagebox.showinfo(
                "Scan in progress",
                "Wait for the folder scan to finish before opening another database.",
                parent=self.root,
            )
            return
        filename = filedialog.askopenfilename(
            title="Open texture database",
            filetypes=(("Database files", "*.ps2tdb *.sqlite *.db *.json *.csv *.txt"),
                       ("All files", "*.*")),
        )
        if not filename:
            return
        if not self._confirm_detail_draft():
            return
        if not self.confirm_replace_catalog():
            return
        try:
            selected_path = Path(filename)
            if (selected_path.is_file()
                    and selected_path.suffix.lower() in (".json", ".csv", ".txt")):
                database_path, backup_path, migrated_count = migrate_legacy_catalog(filename)
                messagebox.showinfo(
                    "Legacy database migrated",
                    f"Migrated {migrated_count} textures to SQLite.\n\n"
                    f"SQLite database:\n{database_path}\n\n"
                    f"Verified legacy backup retained at:\n{backup_path}\n\n"
                    "The original database was not changed or deleted.",
                    parent=self.root,
                )
            else:
                database_path = selected_path
            self._install_working_database(database_path)
        except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError, csv.Error) as error:
            messagebox.showerror("Could not open database", str(error))
            return
        self.database_path = database_path
        self._catalog = TextureCatalog()
        self._sqlite_compat_override = False
        self._undo_history = []
        self._saved_catalog_snapshot = ([], [])
        self._detail_id = None
        self.refresh()
        self._schedule_recovery_detection(50)

    def save_database(self) -> bool:
        if not self._confirm_detail_draft():
            return False
        if self._active_sqlite_catalog() is None:
            if self.database_path is None:
                return self.save_as()
            try:
                if self._protected_destination(self.database_path, include_database=False):
                    raise ValueError("Choose a destination that is not a cataloged texture.")
                self.catalog.save(self.database_path)
            except (OSError, ValueError, sqlite3.Error) as error:
                messagebox.showerror("Could not save database", str(error))
                return False
            return True
        if self.database_path is None:
            return self.save_as()
        return self._save_working_database(self.database_path)

    def _save_working_database(self, destination: Path) -> bool:
        destination = destination.expanduser().resolve()
        if getattr(self, "_save_in_progress", False):
            messagebox.showinfo("Save in progress", "Wait for the current save to finish.",
                                parent=self.root)
            return False
        if destination.suffix.lower() in (".ps2tdb", ".sqlite", ".db"):
            return self._save_sqlite_in_background(destination)
        try:
            if self._protected_destination(destination, include_database=False):
                messagebox.showerror(
                    "Could not save database",
                    "Choose a destination that is not a cataloged texture.",
                    parent=self.root,
                )
                return False
            if (self.database_path is not None
                    and _same_report_path(destination, self.database_path)
                    and self._source_signature is not None
                    and self._file_signature(destination) != self._source_signature):
                raise ValueError(
                    "The database changed outside this application after it was opened. "
                    "Reopen it before saving to avoid overwriting those changes."
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
            self.sqlite_catalog.export_legacy(destination)
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not save database", str(error))
            return False
        self.database_path = destination
        self._source_signature = self._file_signature(destination)
        self._sqlite_dirty = False
        self._discard_sqlite_undo_history()
        self.refresh()
        return True

    def _save_sqlite_in_background(self, destination: Path) -> bool:
        try:
            protected = self._protected_destination(destination, include_database=False)
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not save database", str(error), parent=self.root)
            return False
        if protected:
            messagebox.showerror(
                "Could not save database",
                "Choose a destination that is not a cataloged texture.",
                parent=self.root,
            )
            return False
        database = self.sqlite_catalog
        marker = (
            database.connection.total_changes,
            database.connection.execute("PRAGMA data_version").fetchone()[0],
        )
        expected = (
            self._source_signature
            if self.database_path is not None
            and _same_report_path(destination, self.database_path)
            else None
        )
        unchanged = (
            expected is not None and not self._sqlite_dirty
            and marker == getattr(self, "_saved_save_marker", None)
        )
        filename = database.filename
        file_signature = TextureDatabaseApp._file_signature
        cancel = threading.Event()
        results: queue.Queue[tuple[Exception | None, tuple[str, str] | None]] = queue.Queue(1)
        progress: queue.Queue[dict[str, Any]] = queue.Queue(1)
        dialog = tk.Toplevel(self.root)
        dialog.title("Saving database")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        status = ttk.Label(
            frame,
            text="Checking for external changes…" if unchanged else "Preparing a verified snapshot…",
        )
        status.pack(anchor="w")
        bar = ttk.Progressbar(frame, mode="determinate", length=320)
        bar.pack(fill="x", pady=(8, 8))

        def request_cancel() -> None:
            cancel.set()
            status.configure(text="Cancel requested; waiting for a safe stopping point…")

        ttk.Button(frame, text="Cancel", command=request_cancel).pack(anchor="e")
        dialog.protocol("WM_DELETE_WINDOW", request_cancel)
        self._save_in_progress = True
        self._save_cancel = cancel

        def notify(update: dict[str, Any]) -> None:
            try:
                progress.put_nowait(update)
            except queue.Full:
                try:
                    progress.get_nowait()
                except queue.Empty:
                    pass
                try:
                    progress.put_nowait(update)
                except queue.Full:
                    pass

        def worker() -> None:
            temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
            try:
                exists = os.path.lexists(destination)
                initial_signature = file_signature(destination)
                if expected is not None and initial_signature != expected:
                    raise ValueError(
                        "The database changed outside this application after it was opened. "
                        "Reopen it before saving to avoid overwriting those changes."
                    )
                if unchanged:
                    if cancel.is_set():
                        raise InterruptedError("Save canceled.")
                    results.put((None, initial_signature))
                    return
                destination.parent.mkdir(parents=True, exist_ok=True)
                connection = sqlite3.connect(Path(filename).resolve().as_uri() + "?mode=ro",
                                             uri=True)
                connection.row_factory = sqlite3.Row
                try:
                    source = object.__new__(SQLiteCatalog)
                    source.connection = connection
                    source.backup_to(temporary, progress_callback=notify, cancel_event=cancel)
                finally:
                    connection.close()
                notify({"phase": "publishing"})
                signature = file_signature(temporary)
                if cancel.is_set():
                    raise InterruptedError("Save canceled before publication.")
                if (os.path.lexists(destination) != exists
                        or file_signature(destination) != initial_signature):
                    raise ValueError(
                        "The database changed outside this application while saving. "
                        "Reopen it before saving to avoid overwriting those changes."
                    )
                SQLiteCatalog._assert_no_sqlite_sidecars(destination)
                if cancel.is_set():
                    raise InterruptedError("Save canceled before publication.")
                os.replace(temporary, destination)
                results.put((None, signature))
            except Exception as error:
                results.put((error, None))
            finally:
                SQLiteCatalog._cleanup_staging_files(temporary)

        thread = threading.Thread(target=worker, name="catalog-save", daemon=True)
        self._save_thread = thread
        outcome: list[tuple[Exception | None, tuple[str, str] | None]] = []

        def poll() -> None:
            try:
                update = progress.get_nowait()
                if not cancel.is_set():
                    if update.get("phase") == "snapshot":
                        total = update.get("total", 0)
                        bar.configure(maximum=max(1, total), value=update.get("completed", 0))
                        status.configure(text="Copying and verifying the database snapshot…")
                    elif update.get("phase") == "validation":
                        status.configure(text="Verifying database integrity and relationships…")
                    else:
                        status.configure(text="Checking and publishing the saved database…")
            except queue.Empty:
                pass
            try:
                outcome.append(results.get_nowait())
            except queue.Empty:
                _schedule_owned_callback(dialog, 50, poll)
                return
            dialog.destroy()

        try:
            dialog.grab_set()
            thread.start()
            _schedule_owned_callback(dialog, 50, poll)
            self.root.wait_window(dialog)
        finally:
            if thread.is_alive():
                cancel.set()
                thread.join()
            self._save_thread = None
            self._save_cancel = None
            self._save_in_progress = False
        if not outcome:
            return False
        error, signature = outcome[0]
        if error is not None:
            if not isinstance(error, InterruptedError):
                messagebox.showerror("Could not save database", str(error), parent=self.root)
            return False
        previous_path = self.database_path
        self.database_path = destination
        self._source_signature = signature
        current_marker = (
            database.connection.total_changes,
            database.connection.execute("PRAGMA data_version").fetchone()[0],
        )
        self._sqlite_dirty = current_marker != marker
        self._saved_save_marker = marker if current_marker == marker else None
        if hasattr(self, "status"):
            status_text = self.status.get()
            previous_suffix = f" · {previous_path}" if previous_path else " · New database"
            if status_text.endswith(previous_suffix):
                status_text = status_text[:-len(previous_suffix)]
            status_text = status_text.replace(" · Unsaved changes", "")
            if self._sqlite_dirty:
                status_text += " · Unsaved changes"
            self.status.set(f"{status_text} · {destination}")
        self.root.title(
            ("* " if self._sqlite_dirty else "") + f"PS2 Texture Database — {destination.name}"
        )
        return True

    def save_as(self) -> bool:
        filename = filedialog.asksaveasfilename(
            title="Save texture database",
            defaultextension=".ps2tdb",
            filetypes=(("SQLite database", "*.ps2tdb"), ("JSON database", "*.json"),
                       ("CSV database", "*.csv"), ("Tab-separated text database", "*.txt")),
        )
        if not filename:
            return False
        if self._active_sqlite_catalog() is None:
            previous_path = self.database_path
            self.database_path = Path(filename)
            if self.save_database():
                return True
            self.database_path = previous_path
            self.refresh()
            return False
        return self._save_working_database(Path(filename))

    def _protected_destination(self, filename: str | Path, include_database: bool = True) -> bool:
        database = self._active_sqlite_catalog()
        if database is not None:
            if database.contains_local_path(filename):
                return True
            if include_database and getattr(self, "database_path", None):
                return _same_report_path(filename, self.database_path)
            return False
        paths = [entry.get("path") for entry in self.catalog.textures]
        if include_database:
            paths.append(getattr(self, "database_path", None))
        return any(path and _same_report_path(filename, path) for path in paths)

    def save_backup(self) -> None:
        if not self._confirm_detail_draft():
            return
        filename = filedialog.asksaveasfilename(
            title="Save backup copy",
            defaultextension=".ps2tdb",
            filetypes=(("SQLite database", "*.ps2tdb"), ("JSON database", "*.json"),
                       ("CSV database", "*.csv"), ("Tab-separated text database", "*.txt")),
        )
        if not filename:
            return
        try:
            if self._protected_destination(filename):
                messagebox.showerror(
                    "Could not save backup",
                    "Choose a destination that is not the open database or a cataloged texture.",
                    parent=self.root,
                )
                return
            database = self._active_sqlite_catalog()
            if database is None:
                TextureCatalog(self.catalog.textures, self.catalog.folders).save(filename)
            elif Path(filename).suffix.lower() in (".ps2tdb", ".sqlite", ".db"):
                database.backup_to(filename)
            else:
                database.export_legacy(filename)
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not save backup", str(error), parent=self.root)
            return
        messagebox.showinfo("Backup saved", f"Saved a backup copy to:\n{filename}", parent=self.root)

    def _schedule_automatic_backup_check(self) -> None:
        if getattr(self, "_backup_timer", None) is not None:
            return
        self._backup_timer = _schedule_owned_callback(
            self.root, 60_000, self._check_automatic_backup
        )

    def _record_successful_backup(self, filename: str) -> None:
        self._backup_settings = BackupSettings(
            **{
                **self._backup_settings.__dict__,
                "last_success_at": datetime.now().astimezone().isoformat(
                    timespec="seconds"
                ),
                "last_backup_path": filename,
                "last_error": "",
            }
        ).validated()
        try:
            save_backup_settings(self._backup_settings_path, self._backup_settings)
        except (OSError, ValueError) as error:
            self._backup_status = f"Backup verified, but settings could not be updated: {error}"

    def _check_automatic_backup(self) -> None:
        self._backup_timer = None
        settings = self._backup_settings
        if settings.enabled and self._backup_task is None:
            try:
                last_success = (
                    datetime.fromisoformat(settings.last_success_at).timestamp()
                    if settings.last_success_at else time.time()
                )
                due = time.time() - last_success >= settings.interval_minutes * 60
            except (TypeError, ValueError, OverflowError):
                due = True
            if due:
                self._start_automatic_backup()
        self._schedule_automatic_backup_check()

    def _start_automatic_backup(self, *, manual: bool = False) -> bool:
        if self._backup_task is not None:
            self._backup_status = "A backup is already in progress."
            return False
        if not self._backup_settings.directory:
            self._backup_status = "Choose a backup directory in Automatic backup settings."
            if manual:
                messagebox.showerror("Backup directory required", self._backup_status,
                                     parent=self.root)
            return False
        database = self._active_sqlite_catalog()
        if database is None:
            self._backup_status = "Automatic backups require an SQLite catalog."
            if manual:
                messagebox.showerror("SQLite catalog required", self._backup_status,
                                     parent=self.root)
            return False
        result_queue: queue.Queue[tuple[Any, Exception | None]] = queue.Queue(maxsize=1)
        task: dict[str, Any] = {
            "results": result_queue, "manual": manual, "poll_after": None,
        }
        self._backup_task = task
        self._backup_status = "Creating and verifying a local SQLite backup…"
        database_filename = database.filename
        settings = self._backup_settings

        def worker() -> None:
            try:
                result_queue.put((create_automatic_backup(database_filename, settings), None))
            except Exception as error:
                result_queue.put((None, error))

        def poll() -> None:
            task["poll_after"] = None
            if self._backup_task is not task:
                return
            try:
                result, error = result_queue.get_nowait()
            except queue.Empty:
                task["poll_after"] = _schedule_owned_callback(self.root, 100, poll)
                return
            self._backup_task = None
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            changes = {
                **self._backup_settings.__dict__,
                "last_error": str(error) if error else "",
            }
            if error is None:
                backup_path, removed = result
                changes.update(last_success_at=now, last_backup_path=str(backup_path))
                self._backup_status = (
                    f"Backup verified: {backup_path.name}; "
                    f"retained {max(1, len(list(Path(settings.directory).glob('ps2tdb-auto-*.ps2tdb'))))}"
                )
                if removed:
                    self._backup_status += f"; removed {len(removed)} older backup(s)"
                if manual:
                    messagebox.showinfo(
                        "Automatic backup created",
                        f"Verified backup:\n{backup_path}\n\n"
                        f"Older backups removed by retention: {len(removed)}",
                        parent=self.root,
                    )
            else:
                self._backup_status = f"Backup failed: {error}"
                if manual:
                    messagebox.showerror(
                        "Automatic backup failed", str(error), parent=self.root,
                    )
            try:
                self._backup_settings = BackupSettings(**changes).validated()
                save_backup_settings(self._backup_settings_path, self._backup_settings)
            except (OSError, ValueError) as settings_error:
                self._backup_status += f" (settings update failed: {settings_error})"
            self.status.set(self._backup_status)

        threading.Thread(
            target=worker, name="automatic-catalog-backup", daemon=True,
        ).start()
        task["poll_after"] = _schedule_owned_callback(self.root, 100, poll)
        return True

    def open_automatic_backup_settings(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("Automatic backup settings")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.columnconfigure(1, weight=1)
        settings = self._backup_settings
        enabled = tk.BooleanVar(value=settings.enabled)
        before_major = tk.BooleanVar(value=settings.before_major_operations)
        directory = tk.StringVar(value=settings.directory)
        interval = tk.StringVar(value=str(settings.interval_minutes))
        count = tk.StringVar(value=str(settings.retention_count))
        age = tk.StringVar(value=str(settings.retention_age_days))
        size = tk.StringVar(value=str(settings.storage_limit_mb))
        ttk.Checkbutton(
            dialog, text="Enable automatic local backups", variable=enabled,
        ).grid(row=0, column=0, columnspan=3, sticky="w", padx=12, pady=(12, 8))
        ttk.Label(dialog, text="Backup directory").grid(row=1, column=0, sticky="w", padx=12)
        ttk.Entry(dialog, textvariable=directory, width=58).grid(
            row=1, column=1, sticky="ew", padx=6, pady=4,
        )
        ttk.Button(
            dialog, text="Browse…",
            command=lambda: directory.set(
                filedialog.askdirectory(parent=dialog) or directory.get()
            ),
        ).grid(row=1, column=2, padx=(0, 12))

        for row, label, variable in (
            (2, "Interval (minutes; 5–525600)", interval),
            (3, "Retain at most (verified backups)", count),
            (4, "Maximum age (days)", age),
            (5, "Storage limit (MiB)", size),
        ):
            ttk.Label(dialog, text=label).grid(
                row=row, column=0, sticky="w", padx=12, pady=4,
            )
            ttk.Entry(dialog, textvariable=variable, width=14).grid(
                row=row, column=1, sticky="w", padx=6, pady=4,
            )
        ttk.Checkbutton(
            dialog, text="Create a backup before major database operations",
            variable=before_major,
        ).grid(row=6, column=0, columnspan=3, sticky="w", padx=12, pady=8)
        last_backup = (
            f"Last successful backup: {settings.last_success_at or 'none'}"
            + (f" · {settings.last_backup_path}" if settings.last_backup_path else "")
        )
        ttk.Label(
            dialog, text=last_backup, wraplength=680, justify="left",
        ).grid(row=7, column=0, columnspan=3, sticky="w", padx=12, pady=(3, 0))
        last_status = settings.last_error or self._backup_status or self._backup_settings_error
        ttk.Label(
            dialog, text=last_status or "Backups are verified before retention cleanup.",
            wraplength=680, justify="left",
        ).grid(row=8, column=0, columnspan=3, sticky="w", padx=12, pady=(3, 8))

        def save_settings() -> bool:
            try:
                candidate = BackupSettings(
                    enabled=enabled.get(),
                    directory=directory.get().strip(),
                    interval_minutes=int(interval.get()),
                    retention_count=int(count.get()),
                    retention_age_days=int(age.get()),
                    storage_limit_mb=int(size.get()),
                    before_major_operations=before_major.get(),
                    last_success_at=settings.last_success_at,
                    last_backup_path=settings.last_backup_path,
                    last_error=settings.last_error,
                ).validated()
                save_backup_settings(self._backup_settings_path, candidate)
            except (OSError, ValueError) as error:
                messagebox.showerror("Invalid backup settings", str(error), parent=dialog)
                return False
            self._backup_settings = candidate
            self._backup_settings_error = ""
            self._backup_status = (
                "Automatic backups enabled." if candidate.enabled
                else "Automatic backups disabled."
            )
            self.status.set(self._backup_status)
            return True

        buttons = ttk.Frame(dialog, padding=12)
        buttons.grid(row=9, column=0, columnspan=3, sticky="e")
        ttk.Button(
            buttons, text="Create backup now",
            command=lambda: save_settings() and self._start_automatic_backup(manual=True),
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            buttons, text="Save",
            command=lambda: save_settings() and dialog.destroy(),
        ).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="left")

    def _recovery_journal_diagnostics(self, database_filename: str | Path) -> dict[str, Any]:
        current = str(Path(database_filename).resolve())
        pending: list[dict[str, str]] = []
        malformed: list[dict[str, str]] = []
        states = {
            "preparing", "updating_associations", "associations_updated",
            "recovery_required", "complete", "rolled_back",
        }
        for entry in self._recovery_roots:
            recorded_database = entry.get("database", "")
            if recorded_database and not _same_report_path(recorded_database, current):
                continue
            directory = Path(entry["root"]) / ".texture-organization-operations"
            try:
                journal_paths = directory.glob("*.json")
                for path in journal_paths:
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                        if (
                            not isinstance(data, dict)
                            or data.get("version") != 1
                            or data.get("state") not in states
                            or not isinstance(data.get("files"), list)
                            or any(not isinstance(row, dict) for row in data["files"])
                        ):
                            raise ValueError("Invalid journal structure or state.")
                        if data["state"] not in ("complete", "rolled_back"):
                            pending.append({
                                "journal": path.name,
                                "state": str(data["state"]),
                                "affected_files": str(len(data["files"])),
                            })
                    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
                        malformed.append({"journal": path.name, "error": str(error)})
            except OSError as error:
                malformed.append({"journal": directory.name, "error": str(error)})
        return {
            "pending_count": len(pending),
            "pending": pending[:20],
            "malformed_count": len(malformed),
            "malformed": malformed[:20],
            "note": "Journal inspection is advisory; recovery revalidates every path and file.",
        }

    def check_database_integrity(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showinfo(
                "Integrity check unavailable", "Open a SQLite catalog first.", parent=self.root,
            )
            return
        if self._integrity_task is not None:
            messagebox.showinfo(
                "Integrity check in progress", "Wait for the current check to finish.",
                parent=self.root,
            )
            return
        result_queue: queue.Queue[tuple[Any, Exception | None]] = queue.Queue(maxsize=1)
        filename = database.filename
        task = {"results": result_queue}
        self._integrity_task = task
        self.status.set("Checking database integrity in the background…")

        def worker() -> None:
            try:
                with SQLiteCatalog(filename) as catalog:
                    report = catalog.integrity_report()
                report["recovery_journals"] = self._recovery_journal_diagnostics(filename)
                result_queue.put((report, None))
            except Exception as error:
                result_queue.put((None, error))

        def poll() -> None:
            task["poll_after"] = None
            try:
                report, error = result_queue.get_nowait()
            except queue.Empty:
                task["poll_after"] = _schedule_owned_callback(self.root, 100, poll)
                return
            self._integrity_task = None
            if error is not None:
                self.status.set("Database integrity check failed.")
                messagebox.showerror("Integrity check failed", str(error), parent=self.root)
                return
            dialog = tk.Toplevel(self.root)
            dialog.title("Database integrity results")
            dialog.geometry("800x560")
            dialog.columnconfigure(0, weight=1)
            dialog.rowconfigure(1, weight=1)
            heading = (
                "No checked integrity problems found"
                if report["ok"] else "Integrity problems require review"
            )
            ttk.Label(dialog, text=heading, padding=10).grid(row=0, column=0, sticky="w")
            text = tk.Text(dialog, wrap="word")
            text.grid(row=1, column=0, sticky="nsew", padx=10)
            text.insert("end", "SQLite integrity errors: ")
            text.insert("end", f"{report['integrity_check']['error_count']}\n")
            text.insert("end", "Foreign-key violations: ")
            text.insert("end", f"{report['foreign_key_check']['violation_count']}\n")
            for name, result in report["domain_checks"].items():
                text.insert("end", f"{name.replace('_', ' ').capitalize()}: {result['count']}\n")
            text.insert(
                "end", f"Missing local file references: {report['missing_files']['count']}\n\n"
                "Missing local files do not mean the database is corrupt. "
                "This check does not repair or delete anything.\n\n"
                "Diagnostic details (examples are limited):\n",
            )
            text.insert("end", json.dumps(report, ensure_ascii=False, indent=2))
            text.configure(state="disabled")
            ttk.Button(dialog, text="Close", command=dialog.destroy).grid(
                row=2, column=0, sticky="e", padx=10, pady=10,
            )
            self.status.set(heading)

        threading.Thread(target=worker, name="catalog-integrity", daemon=True).start()
        task["poll_after"] = _schedule_owned_callback(self.root, 100, poll)

    def restore_backup(self) -> None:
        database = self._active_sqlite_catalog()
        if database is None or self._integrity_task is not None:
            messagebox.showinfo(
                "Restore unavailable",
                "Open a SQLite catalog and wait for any integrity or restore task to finish.",
                parent=self.root,
            )
            return
        if not self._confirm_detail_draft():
            return
        backup = filedialog.askopenfilename(
            parent=self.root, title="Select SQLite backup to restore",
            filetypes=(("SQLite database", "*.ps2tdb *.sqlite *.db *.bak"), ("All files", "*")),
        )
        if not backup:
            return
        safety = filedialog.asksaveasfilename(
            parent=self.root, title="Save a safety backup of the current catalog",
            defaultextension=".ps2tdb", filetypes=(("SQLite database", "*.ps2tdb"),),
        )
        if not safety:
            return
        destination = filedialog.asksaveasfilename(
            parent=self.root, title="Restore to a new database file",
            defaultextension=".ps2tdb", filetypes=(("SQLite database", "*.ps2tdb"),),
        )
        if not destination:
            return
        if (
            self._protected_destination(safety)
            or self._protected_destination(destination)
            or _same_report_path(backup, safety)
            or _same_report_path(backup, destination)
            or _same_report_path(safety, destination)
        ):
            messagebox.showerror(
                "Restore unavailable",
                "Choose three separate paths that are not the open database or cataloged textures.",
                parent=self.root,
            )
            return
        if Path(destination).exists():
            messagebox.showerror(
                "Restore unavailable",
                "Choose a new destination; existing files are never replaced by restore.",
                parent=self.root,
            )
            return
        if not messagebox.askyesno(
            "Restore backup",
            "First save a verified safety copy of the current catalog, then restore "
            "the selected backup to the new file? The open catalog will not be replaced.",
            parent=self.root,
        ):
            return
        result_queue: queue.Queue[Exception | None] = queue.Queue(maxsize=1)
        filename = database.filename
        task: dict[str, Any] = {"results": result_queue}
        self._integrity_task = task
        self.status.set("Creating safety backup and restoring in the background…")

        def worker() -> None:
            temporary: str | None = None
            try:
                SQLiteCatalog._validate_backup_file(backup)
                with SQLiteCatalog(filename) as catalog:
                    catalog.backup_to(safety)
                output = Path(destination)
                descriptor, temporary = tempfile.mkstemp(
                    prefix=f".{output.name}.", suffix=".restore", dir=output.parent,
                )
                os.close(descriptor)
                os.unlink(temporary)
                SQLiteCatalog.restore_from(backup, temporary)
                os.link(temporary, output)
                result_queue.put(None)
            except Exception as error:
                result_queue.put(error)
            finally:
                if temporary is not None:
                    try:
                        os.unlink(temporary)
                    except FileNotFoundError:
                        pass

        def poll() -> None:
            task["poll_after"] = None
            try:
                error = result_queue.get_nowait()
            except queue.Empty:
                task["poll_after"] = _schedule_owned_callback(self.root, 100, poll)
                return
            self._integrity_task = None
            if error is not None:
                self.status.set("Backup restore failed; the open catalog was not replaced.")
                messagebox.showerror("Restore failed", str(error), parent=self.root)
                return
            self.status.set("Backup restored to a new database.")
            messagebox.showinfo(
                "Backup restored",
                f"Restored database:\n{destination}\n\nSafety backup:\n{safety}\n\n"
                "The current catalog is unchanged. Open the restored database when ready.",
                parent=self.root,
            )

        threading.Thread(target=worker, name="catalog-restore", daemon=True).start()
        task["poll_after"] = _schedule_owned_callback(self.root, 100, poll)

    def _merge_sqlite_import(
        self, imported: SQLiteCatalog, choices: dict[str, dict[str, Any]] | None = None,
        entity_choices: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[dict[str, int], Path]:
        current = self._active_sqlite_catalog()
        if current is None:
            raise ValueError("SQLite merging requires the authoritative SQLite working catalog.")
        if self.database_path is None:
            backup = Path(tempfile.gettempdir()) / (
                f"PS2TDB-pre-merge-{uuid.uuid4().hex[:12]}.ps2tdb"
            )
        else:
            backup = self.database_path.with_name(
                f"{self.database_path.name}.pre-merge-{uuid.uuid4().hex[:12]}.bak"
            )
        backup_settings = getattr(self, "_backup_settings", BackupSettings())
        if (
            backup_settings.enabled
            and backup_settings.before_major_operations
            and backup_settings.directory
        ):
            backup, _removed = create_automatic_backup(
                current.filename, backup_settings,
            )
            backup_settings = BackupSettings(
                **{
                    **backup_settings.__dict__,
                    "last_success_at": datetime.now().astimezone().isoformat(
                        timespec="seconds"
                    ),
                    "last_backup_path": str(backup),
                    "last_error": "",
                }
            ).validated()
            self._backup_settings = backup_settings
            settings_path = getattr(self, "_backup_settings_path", None)
            if settings_path is not None:
                save_backup_settings(settings_path, backup_settings)
        else:
            current.backup_to(backup)
        self._last_merge_backup = backup
        token = current.create_catalog_undo_capture()
        try:
            counts = current.merge_from(imported, choices, entity_choices=entity_choices)
            self._push_sqlite_catalog_capture("Import and merge community catalog", token)
        except Exception:
            current.discard_catalog_undo_capture(token)
            raise
        return counts, backup

    @staticmethod
    @contextmanager
    def _staged_sqlite_catalog(filename: str | Path) -> Iterator[SQLiteCatalog]:
        """Validate and stage an import without changing its source or using TextureCatalog."""
        source = Path(filename).expanduser().resolve()
        if not source.is_file():
            raise FileNotFoundError(source)
        digest = hashlib.sha256()
        for candidate in (source, Path(str(source) + "-wal")):
            if candidate.is_file():
                with candidate.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(block)
        stable_identity = str(uuid.uuid5(
            uuid.UUID("da987004-99ab-56a3-88bc-35d98d22dd55"), digest.hexdigest()
        ))
        with tempfile.TemporaryDirectory(prefix="ps2tdb-import-") as temporary:
            staged_path = Path(temporary) / "incoming.ps2tdb"
            if source.name.casefold().endswith((".ps2tdb.json", ".manifest.json")):
                database = SQLiteCatalog(staged_path)
                try:
                    database.import_manifest(
                        source, source_identity_fallback=stable_identity,
                    )
                    yield database
                finally:
                    database.close()
                return

            if source.suffix.lower() in (".ps2tdb", ".sqlite", ".db"):
                readonly = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
                try:
                    version = readonly.execute("PRAGMA user_version").fetchone()[0]
                    tables = {
                        row[0] for row in readonly.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
                    if not 1 <= version <= SCHEMA_VERSION or not {
                        "games", "textures", "folders"
                    }.issubset(tables):
                        raise ValueError("Selected SQLite file is not a supported catalog.")
                    schema_objects = readonly.execute(
                        "SELECT type, name, sql FROM sqlite_master "
                        "WHERE type IN ('table', 'index', 'trigger', 'view') "
                        "ORDER BY type, name"
                    ).fetchall()
                    executable_schema = [
                        (kind, name) for kind, name, _sql in schema_objects
                        if kind in ("trigger", "view")
                    ]
                    if executable_schema:
                        names = ", ".join(
                            f"{kind} {name!r}" for kind, name in executable_schema[:5]
                        )
                        if len(executable_schema) > 5:
                            names += f", and {len(executable_schema) - 5} more"
                        raise ValueError(
                            "Selected SQLite catalog contains unsupported trigger/view "
                            f"schema objects ({names}). For safety, export a portable "
                            "metadata contribution and import that instead."
                        )
                    source_schema = tuple(
                        (kind, name, sql) for kind, name, sql in schema_objects
                        if not name.startswith("sqlite_")
                    )
                    trusted_schemas = TextureDatabaseApp._trusted_sqlite_schema_signatures(
                        version,
                        has_fts=any(
                            kind == "table" and name == "texture_search"
                            for kind, name, _sql in schema_objects
                        ),
                    )
                    if source_schema not in trusted_schemas:
                        raise ValueError(
                            "Selected SQLite catalog does not match a supported, "
                            "application-generated schema. For safety, modified schema "
                            "definitions are not migrated; export a portable metadata "
                            "contribution and import that instead."
                        )
                    destination = sqlite3.connect(staged_path)
                    try:
                        readonly.backup(destination)
                    finally:
                        destination.close()
                finally:
                    readonly.close()
                database = SQLiteCatalog(staged_path)
                if version < SCHEMA_VERSION:
                    database._set_catalog_identity(stable_identity)
            else:
                database = SQLiteCatalog(staged_path)
                try:
                    database.import_legacy(source)
                    database._set_catalog_identity(stable_identity)
                except BaseException:
                    database.close()
                    raise
            try:
                yield database
            finally:
                database.close()

    @staticmethod
    def _trusted_sqlite_schema_signatures(version: int, *, has_fts: bool) -> set[tuple]:
        """Build positive schema signatures from app-owned schemas and migrations."""
        migration_starts = (version,) if version < SCHEMA_VERSION else (
            SCHEMA_VERSION, 1, 2, 3, 4,
        )
        signatures = set()
        for starting_version in migration_starts:
            with SQLiteCatalog(":memory:", enable_fts=has_fts) as canonical:
                connection = canonical.connection
                if starting_version < 5:
                    connection.execute("PRAGMA foreign_keys = OFF")
                    for table in (
                        "entity_revisions", "entity_search_terms", "entity_categories",
                        "texture_categories", "texture_entity_associations",
                        "entity_relationships", "entity_games", "entity_aliases",
                        "entities", "categories", "entity_relation_types",
                        "texture_roles", "entity_types",
                    ):
                        connection.execute(f"DROP TABLE {table}")
                if starting_version < 6:
                    connection.execute("DROP TABLE entity_identity_mappings")
                if starting_version < 7:
                    connection.execute("DROP TABLE catalog_metadata")
                if starting_version < 2:
                    connection.execute("DROP INDEX textures_path_key_idx")
                if starting_version < 3:
                    connection.execute("DROP INDEX textures_replacement_target_idx")
                if starting_version < 2:
                    connection.execute("ALTER TABLE textures DROP COLUMN local_path_key")
                if starting_version < 4:
                    connection.execute(
                        "ALTER TABLE textures DROP COLUMN pcsx2_identifier_explicit"
                    )
                connection.execute(f"PRAGMA user_version = {starting_version}")
                if starting_version < version:
                    canonical._initialize()
                signatures.add(tuple(
                    (row["type"], row["name"], row["sql"])
                    for row in connection.execute(
                        "SELECT type, name, sql FROM sqlite_master "
                        "WHERE type IN ('table', 'index', 'trigger', 'view') "
                        "AND substr(name, 1, 7) != 'sqlite_' ORDER BY type, name"
                    )
                ))
        return signatures

    @staticmethod
    def _load_catalog_contribution(filename: str | Path) -> "TextureCatalog":
        """Compatibility loader for callers outside SQLite-backed GUI workflows."""
        path = Path(filename)
        if not path.name.casefold().endswith((".ps2tdb.json", ".manifest.json")):
            return TextureCatalog.load(str(path))
        with TextureDatabaseApp._staged_sqlite_catalog(path) as database:
            return TextureCatalog(database._export_rows(), database.folders())

    @staticmethod
    def _contribution_export_filters(
        *,
        selected_ids: tuple[str, ...] = (),
        folder: str = "All folders",
        release_id: str | None = None,
        game_identity: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        if selected_ids:
            return {"texture_ids": selected_ids}
        if folder not in ("All folders", UNFILED_LABEL):
            if release_id:
                return {"game_ids": (release_id,), "folders": (folder,)}
            return {"folders": (folder,)}
        if release_id:
            return {"game_ids": (release_id,)}
        if game_identity:
            return {"game_identities": (game_identity,)}
        return {}

    def export_contribution(self) -> None:
        if not self._confirm_detail_draft():
            return
        filename = filedialog.asksaveasfilename(
            title="Export portable metadata contribution",
            defaultextension=".ps2tdb.json",
            filetypes=(("Portable PS2TDB contribution", "*.ps2tdb.json"),
                       ("JSON contribution", "*.json")),
        )
        if not filename:
            return
        try:
            if self._protected_destination(filename):
                messagebox.showerror(
                    "Could not export contribution",
                    "Choose a destination that is not the open database or a cataloged texture.",
                    parent=self.root,
                )
                return
            database = self._active_sqlite_catalog()
            selected_ids = tuple(self.table.selection()) if hasattr(self, "table") else ()
            identity = self._sqlite_game_filters.get(self.game_filter.get()) \
                if database is not None and hasattr(self, "game_filter") else None
            folder = self.folder_filter.get() if hasattr(self, "folder_filter") else "All folders"
            release_id = self._sqlite_release_filters.get(self.release_filter.get()) \
                if database is not None and hasattr(self, "release_filter") else None
            filters = self._contribution_export_filters(
                selected_ids=selected_ids, folder=folder,
                release_id=release_id, game_identity=identity,
            )
            if database is None:
                with tempfile.TemporaryDirectory(prefix="ps2tdb-export-") as temporary:
                    database_path = Path(temporary) / "catalog.ps2tdb"
                    with SQLiteCatalog(database_path) as compatibility_database:
                        compatibility_database.import_records(
                            self.catalog.textures, self.catalog.folders
                        )
                        exported = compatibility_database.export_manifest(
                            filename, **filters,
                        )
            else:
                exported = database.export_manifest(filename, **filters)
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not export contribution", str(error), parent=self.root)
            return
        messagebox.showinfo(
            "Contribution exported",
            f"Exported {exported} metadata record(s) without local texture paths "
            f"to:\n{filename}",
            parent=self.root,
        )

    def confirm_replace_catalog(self) -> bool:
        if (
            getattr(self, "_save_in_progress", False)
            or getattr(self, "_scan_active", False)
            or any(state.get("running") for state in getattr(self, "_organization_states", ()))
            or getattr(self, "_monitor_capture_active", False)
            or getattr(self, "_monitor_fingerprint_active", False)
            or getattr(self, "_coverage_exports", ())
            or any(
                state.get("query_pending")
                for state in getattr(self, "_coverage_queries", ())
            )
            or getattr(self, "_integrity_task", None) is not None
            or getattr(self, "_backup_task", None) is not None
            or getattr(self, "_recovery_scan_task", {}).get("running", False)
        ):
            messagebox.showinfo(
                "Background work in progress",
                "Wait for catalog operations to finish before replacing the current database.",
                parent=self.root,
            )
            return False
        if not self._confirm_detail_draft():
            return False
        history_count = len(getattr(self, "_sqlite_undo_history", ())) + len(
            getattr(self, "_sqlite_redo_history", ())
        )
        if history_count and not messagebox.askyesno(
            "Replace catalog and clear undo history",
            f"Replacing this catalog will discard {history_count} undo/redo action(s). "
            "Continue?",
            parent=self.root,
        ):
            return False
        dirty = self._sqlite_dirty if self._active_sqlite_catalog() is not None \
            else self.catalog.is_dirty
        if not dirty:
            return True
        answer = messagebox.askyesnocancel(
            "Unsaved changes",
            "Save changes to the current texture database before continuing?",
            parent=self.root,
        )
        if answer is None:
            return False
        if answer:
            return self.save_database()
        return True

    def close(self) -> None:
        cover_worker = getattr(self, "_cover_download_thread", None)
        if cover_worker is not None and cover_worker.is_alive():
            self._cover_download_cancel.set()
            messagebox.showinfo(
                "Cover downloads are cancelling",
                "Wait for the active cover request to stop before closing.",
                parent=self.root,
            )
            return
        if getattr(self, "_save_in_progress", False):
            messagebox.showinfo(
                "Save in progress", "Wait for the save to finish before closing.",
                parent=self.root,
            )
            return
        if getattr(self, "_scan_active", False):
            messagebox.showinfo(
                "Scan in progress",
                "Wait for the folder scan to finish before closing the application.",
                parent=self.root,
            )
            return
        if any(state.get("running") for state in getattr(self, "_organization_states", ())):
            messagebox.showinfo(
                "Organization in progress",
                "Wait for organization to finish or cancel it in its workspace before closing.",
                parent=self.root,
            )
            return
        if getattr(self, "_recovery_scan_task", {}).get("running", False):
            messagebox.showinfo(
                "Recovery in progress",
                "Wait for organization recovery to finish before closing.",
                parent=self.root,
            )
            return
        if (
            getattr(self, "_monitor_capture_active", False)
            or getattr(self, "_monitor_fingerprint_active", False)
            or getattr(self, "_coverage_exports", ())
            or getattr(self, "_backup_task", None) is not None
        ):
            if getattr(self, "_monitor_capture_active", False):
                self._monitor_capture_cancel.set()
            if getattr(self, "_monitor_fingerprint_active", False):
                self._monitor_fingerprint_cancel.set()
            self._directory_monitor.pause()
            messagebox.showinfo(
                "Background work in progress",
                "Monitoring work is paused or canceling. Wait for background tasks "
                "and backup or coverage work to finish before closing.",
                parent=self.root,
            )
            return
        if self.confirm_replace_catalog():
            self._save_workspace_preferences()
            self._cleanup_working_database()
            self.root.destroy()

    def _resolve_sqlite_merge_conflicts(
        self, result: dict[str, Any]
    ) -> dict[str, dict[str, Any]] | None:
        conflicts = result.get("differences", [])
        if not conflicts:
            return {}
        window = tk.Toplevel(self.root)
        window.title("Resolve database conflicts")
        window.geometry("1050x600")
        window.transient(self.root)
        frame = ttk.Frame(window, padding=8)
        frame.pack(fill="both", expand=True)
        warning = (
            "Choose a value for each field. Ambiguous identities and details omitted by "
            "the comparison limit will remain unresolved."
            if result.get("details_truncated") or result.get("ambiguous_count")
            else "Choose a value for each conflicting field. Tags may also be combined."
        )
        ttk.Label(frame, text=warning, wraplength=1000).pack(fill="x", pady=(0, 8))
        columns = ("record", "field", "current", "incoming", "choice")
        tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="extended")
        for column, heading, width in (
            ("record", "Incoming texture", 190), ("field", "Field", 145),
            ("current", "Existing value", 270), ("incoming", "Incoming value", 270),
            ("choice", "Resolution", 120),
        ):
            tree.heading(column, text=heading)
            tree.column(column, width=width, stretch=column in ("current", "incoming"))
        tree.pack(fill="both", expand=True)
        self._bind_copy_menu(tree)
        vertical = ttk.Scrollbar(tree, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vertical.set)
        vertical.pack(side="right", fill="y")
        rows: dict[str, tuple[str, str, str]] = {}
        resolution_by_row: dict[str, str] = {}
        skipped_ids: set[str] = set()
        for conflict_index, conflict in enumerate(conflicts):
            incoming_id = conflict.get("incoming_id")
            current_id = conflict.get("current_id")
            if not incoming_id or not current_id:
                continue
            for field_index, (field, label) in enumerate(
                zip(conflict.get("field_keys", ()), conflict.get("fields", ()))
            ):
                values = conflict.get("field_values", {}).get(label, {})
                iid = f"conflict-{conflict_index}-{field_index}"
                current_value = json.dumps(values.get("current"), ensure_ascii=False)
                incoming_value = json.dumps(values.get("selected"), ensure_ascii=False)
                tree.insert("", "end", iid=iid, values=(
                    conflict.get("file_name", incoming_id), label,
                    current_value[:240], incoming_value[:240], "Keep existing",
                ))
                rows[iid] = (incoming_id, current_id, field)
                resolution_by_row[iid] = "current"

        selection_frame = ttk.Frame(frame)
        selection_frame.pack(fill="x", pady=8)
        ttk.Label(selection_frame, text="Resolution for selected field:").pack(side="left")
        choice = tk.StringVar(value="current")
        chooser = ttk.Combobox(
            selection_frame, textvariable=choice, state="readonly",
            values=("current", "incoming", "combine"),
            width=14,
        )
        chooser.pack(side="left", padx=6)
        choice_labels = {
            "current": "Keep existing", "incoming": "Accept incoming",
            "combine": "Combine compatible",
        }

        def apply_choice(all_same_field: bool = False) -> None:
            selected = tree.selection()
            if not selected:
                return
            value = choice.get()
            if value == "combine" and rows[selected[0]][2] not in ("tags", "folder"):
                messagebox.showinfo(
                    "Cannot combine", "Combine is available only for tags or compatible "
                    "parent/child folder categories.", parent=window
                )
                return
            targets = selected
            if all_same_field:
                field = rows[selected[0]][2]
                targets = tuple(iid for iid, row in rows.items() if row[2] == field)
            for iid in targets:
                if value == "combine" and rows[iid][2] not in ("tags", "folder"):
                    continue
                source_id = rows[iid][0]
                if source_id in skipped_ids:
                    skipped_ids.discard(source_id)
                    for sibling, (sibling_source, _target, _field) in rows.items():
                        if sibling_source == source_id:
                            sibling_values = list(tree.item(sibling, "values"))
                            sibling_values[4] = choice_labels[resolution_by_row[sibling]]
                            tree.item(sibling, values=sibling_values)
                resolution_by_row[iid] = value
                values = list(tree.item(iid, "values"))
                values[4] = choice_labels[value]
                tree.item(iid, values=values)

        def skip_selected_record() -> None:
            selected = tree.selection()
            if not selected:
                return
            incoming_id = rows[selected[0]][0]
            skipped_ids.add(incoming_id)
            for iid, row in rows.items():
                if row[0] == incoming_id:
                    values = list(tree.item(iid, "values"))
                    values[4] = "Skip record"
                    tree.item(iid, values=values)

        ttk.Button(
            selection_frame, text="Apply to selected", command=apply_choice
        ).pack(side="left", padx=4)
        ttk.Button(
            selection_frame, text="Apply to all same field",
            command=lambda: apply_choice(all_same_field=True),
        ).pack(side="left", padx=4)
        ttk.Button(
            selection_frame, text="Skip selected record", command=skip_selected_record
        ).pack(side="left", padx=4)

        result_value: list[dict[str, dict[str, Any]] | None] = [None]

        def accept() -> None:
            decisions: dict[str, dict[str, Any]] = {}
            for conflict in conflicts:
                incoming_id = conflict.get("incoming_id")
                current_id = conflict.get("current_id")
                if not incoming_id or not current_id:
                    continue
                if incoming_id in skipped_ids:
                    decisions[incoming_id] = {"action": "skip", "target_id": current_id}
                    continue
                fields = {
                    field: resolution_by_row[iid]
                    for iid, (source_id, _target_id, field) in rows.items()
                    if source_id == incoming_id
                }
                decisions[incoming_id] = {
                    "action": "update", "target_id": current_id, "fields": fields,
                }
            result_value[0] = decisions
            window.destroy()

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Merge selected resolutions", command=accept).pack(
            side="right", padx=(4, 0)
        )
        ttk.Button(buttons, text="Cancel", command=window.destroy).pack(side="right")
        window.protocol("WM_DELETE_WINDOW", window.destroy)
        window.grab_set()
        self.root.wait_window(window)
        return result_value[0]

    def merge_database(self) -> None:
        if getattr(self, "_scan_active", False):
            messagebox.showinfo(
                "Scan in progress",
                "Wait for the folder scan to finish before merging another database.",
                parent=self.root,
            )
            return
        if self._active_sqlite_catalog() is not None:
            self._merge_sqlite_database()
            return
        if not self._confirm_detail_draft():
            return
        filename = filedialog.askopenfilename(
            title="Choose a database to merge",
            filetypes=(("Database files", "*.ps2tdb *.sqlite *.db *.json *.csv *.txt *.ps2tdb.json"),
                       ("All files", "*.*")),
        )
        if not filename:
            return
        try:
            imported = self._load_catalog_contribution(filename)
        except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError, csv.Error) as error:
            messagebox.showerror("Could not import database", str(error))
            return
        result = self.catalog.compare(imported)
        while True:
            answer = messagebox.askyesnocancel(
                "Confirm database merge",
                f'Textures only in the selected database: {result["new_count"]}\n'
                f'Matching textures: {result["shared_count"]}\n'
                f'Matching textures with metadata differences: {result["different_count"]}\n\n'
                "Yes: merge. No: review the full comparison, including both game names. "
                "Cancel: do not merge.\n\n"
                "Matching metadata will be combined; conflicts may be reported. "
                "Source files will not be changed.\n\n"
                "Any unsaved texture detail edits are handled by the preceding prompt. "
                "Other current catalog changes will be included in the merge.",
                parent=self.root,
            )
            if answer is None:
                return
            if answer:
                break
            try:
                window = self._show_database_comparison(result)
                try:
                    window.transient(self.root)
                    window.wait_visibility()
                    window.grab_set()
                    self.root.wait_window(window)
                finally:
                    if window.winfo_exists():
                        window.destroy()
            except tk.TclError as error:
                messagebox.showerror("Could not show comparison", str(error), parent=self.root)
                return
        if getattr(self, "_scan_active", False):
            messagebox.showinfo(
                "Scan in progress",
                "Wait for the folder scan to finish before merging another database.",
                parent=self.root,
            )
            return
        before = self._catalog_snapshot()
        merge_counts: dict[str, int] | None = None
        try:
            added, merged = self.catalog.merge(imported)
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not merge database", str(error), parent=self.root)
            return
        self._record_undo("merge database", before)
        self.table.selection_remove(*self.table.selection())
        self.clear_details()
        self.folder_picker.set("")
        self.refresh()
        summary = f"Added {added} textures; applied or skipped {merged} matching records."
        if merge_counts is not None:
            summary += (
                f"\nUnresolved conflicts or ambiguities: {merge_counts['unresolved']}."
                "\nExisting SQLite catalog was backed up before replacement."
            )
        messagebox.showinfo("Merge complete", summary, parent=self.root)

    def _merge_sqlite_database(self) -> None:
        self._last_merge_backup = None
        if not self._confirm_detail_draft():
            return
        filename = filedialog.askopenfilename(
            title="Choose a database to merge",
            filetypes=(("Database files", "*.ps2tdb *.sqlite *.db *.json *.csv *.txt *.ps2tdb.json"),
                       ("All files", "*.*")),
        )
        if not filename:
            return
        try:
            with self._staged_sqlite_catalog(filename) as imported:
                current = self._active_sqlite_catalog()
                if current is None:
                    return
                comparison = current.compare(imported)
                preview = self._show_database_comparison(comparison)
                try:
                    preview.transient(self.root)
                    preview.wait_visibility()
                    preview.grab_set()
                    self.root.wait_window(preview)
                finally:
                    if preview.winfo_exists():
                        preview.destroy()
                if getattr(self, "_scan_active", False):
                    messagebox.showinfo(
                        "Scan in progress", "Wait for the folder scan before merging.",
                        parent=self.root,
                    )
                    return
                if not messagebox.askyesno(
                    "Confirm database merge",
                    "Merge safe additions and unchanged records, then review texture and "
                    "encyclopedia conflicts? Ambiguous records remain unresolved unless you "
                    "choose a listed identity. The selected source will not be modified, and a "
                    "recoverable SQLite backup will be created before changes.",
                    parent=self.root,
                ):
                    return
                choices = self._resolve_sqlite_merge_conflicts(comparison)
                if choices is None:
                    return
                entity_choices: dict[str, dict[str, Any]] = {}
                detail_offset = 0
                while True:
                    entity_page = current.compare(
                        imported, detail_limit=50, detail_offset=detail_offset
                    )
                    encyclopedia = entity_page.get("encyclopedia") or {}
                    page_choices = self._resolve_sqlite_entity_conflicts(entity_page)
                    if page_choices is None:
                        return
                    entity_choices.update(page_choices)
                    if not encyclopedia.get("has_more_conflicts"):
                        break
                    detail_offset += 50
                texture_action_counts = {
                    action: sum(
                        choice.get("action") == action
                        for choice in choices.values()
                    )
                    for action in ("update", "skip")
                }
                entity_action_counts = {
                    action: sum(
                        choice.get("action") == action
                        for choice in entity_choices.values()
                    )
                    for action in ("keep", "update", "add", "skip")
                }
                encyclopedia_counts = comparison.get("encyclopedia") or {}
                texture_conflict_total = (
                    comparison.get("different_count", 0)
                    + comparison.get("ambiguous_count", 0)
                )
                entity_conflict_total = (
                    encyclopedia_counts.get("different_count", 0)
                    + encyclopedia_counts.get("ambiguous_count", 0)
                )
                unresolved_texture_conflicts = max(
                    0, texture_conflict_total - len(choices),
                )
                unresolved_entity_conflicts = max(
                    0, entity_conflict_total - len(entity_choices),
                )
                if not messagebox.askyesno(
                    "Confirm reviewed merge",
                    f"Incoming additions: {comparison.get('new_count', 0)} textures · "
                    f"{encyclopedia_counts.get('new_count', 0)} entities\n"
                    f"Texture conflicts: {len(choices)} resolved · "
                    f"{unresolved_texture_conflicts} unresolved "
                    f"({texture_action_counts['update']} update · "
                    f"{texture_action_counts['skip']} skip)\n"
                    f"Entity conflicts: {len(entity_choices)} resolved · "
                    f"{unresolved_entity_conflicts} unresolved "
                    f"({entity_action_counts['keep']} keep existing · "
                    f"{entity_action_counts['update']} update fields · "
                    f"{entity_action_counts['add']} keep both · "
                    f"{entity_action_counts['skip']} skip)\n"
                    "\n"
                    "Apply these choices? The source stays unchanged and a recoverable "
                    "catalog backup is created before applying the merge.",
                    parent=self.root,
                ):
                    return
                merge_counts, backup = self._merge_sqlite_import(
                    imported, choices, entity_choices
                )
        except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError, csv.Error, TypeError) as error:
            backup = getattr(self, "_last_merge_backup", None)
            detail = f"{error}\n\nRecoverable backup retained at:\n{backup}" if backup else str(error)
            messagebox.showerror("Could not merge database", detail, parent=self.root)
            return

        self.table.selection_remove(*self.table.selection())
        self.clear_details()
        self.folder_picker.set("")
        self.refresh()
        if getattr(self, "_encyclopedia_window", None) is not None:
            self._encyclopedia_search(reset=True)
            selected_entity_id = getattr(self, "_encyclopedia_entity_id", None)
            if selected_entity_id:
                self._encyclopedia_open_entity(selected_entity_id, remember=False)
        explicitly_skipped = sum(
            choice.get("action") == "skip" for choice in choices.values()
        )
        unchanged = max(0, merge_counts["skipped"] - explicitly_skipped)
        skipped = explicitly_skipped + comparison.get("ambiguous_count", 0)
        messagebox.showinfo(
            "Merge complete",
            f"Added: {merge_counts['added']}\n"
            f"Updated: {merge_counts['updated']}\n"
            f"Unchanged: {unchanged}\n"
            f"Skipped: {skipped}\n"
            f"Conflicting records detected: {comparison.get('different_count', 0)}\n"
            f"Unresolved: {merge_counts['unresolved']}\n"
            "Rejected: 0\n\n"
            f"Backup: {backup}",
            parent=self.root,
        )

    def compare_database(self) -> None:
        filename = filedialog.askopenfilename(
            title="Choose a database to compare",
            filetypes=(("Database files", "*.ps2tdb *.sqlite *.db *.json *.csv *.txt *.ps2tdb.json"),
                       ("All files", "*.*")),
        )
        if not filename:
            return
        if self._active_sqlite_catalog() is not None:
            try:
                with self._staged_sqlite_catalog(filename) as other:
                    result = self.sqlite_catalog.compare(other)
            except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError, csv.Error) as error:
                messagebox.showerror("Could not compare database", str(error))
                return
            self._show_database_comparison(result)
            return
        try:
            other = self._load_catalog_contribution(filename)
        except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError, csv.Error) as error:
            messagebox.showerror("Could not compare database", str(error))
            return
        result = self.catalog.compare(other)
        self._show_database_comparison(result)

    def _show_database_comparison(self, result: dict[str, Any]) -> tk.Toplevel:
        window = tk.Toplevel(self.root)
        try:
            self._populate_database_comparison(window, result)
        except Exception:
            window.destroy()
            raise
        return window

    def _populate_database_comparison(self, window: tk.Toplevel, result: dict[str, Any]) -> None:
        window.title("Database comparison")
        window.geometry("850x600")
        window.minsize(400, 250)

        frame = ttk.Frame(window, padding=8)
        frame.pack(fill="both", expand=True)
        text = tk.Text(frame, wrap="none", undo=False)
        vertical = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=text.xview)
        text.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        text.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")

        def lines() -> Iterable[str]:
            yield from (
                f'Textures only in the selected database: {result["new_count"]}',
                f'Matching textures: {result["shared_count"]}',
                f'Matching textures with metadata differences: {result["different_count"]}',
                f'Ambiguous matches: {result.get("ambiguous_count", 0)}',
                "",
                *self._encyclopedia_comparison_lines(result.get("encyclopedia")),
                "", "New textures:",
            )
            for entry in result["new_textures"]:
                yield f'  {entry["game"]}: {entry["file_name"]}'
            if not result["new_textures"]:
                yield "  (None)"
            yield ""
            yield "Metadata differences:"
            for entry in result["differences"]:
                summary = f'{entry["game"]}: {entry["file_name"]} — {", ".join(entry["fields"])}'
                yield from (f"  {line}" for line in summary.splitlines())
                if ("game name" in entry["fields"]
                        and "current_game" in entry and "incoming_game" in entry):
                    if entry.get("game_serial"):
                        yield f'    Game serial: {entry["game_serial"]}'
                    for label, key in (("Current database game name", "current_game"),
                                       ("Selected database game name", "incoming_game")):
                        name_lines = entry[key].splitlines() or [""]
                        yield f"    {label}: {name_lines[0]}"
                        yield from (f"      {line}" for line in name_lines[1:])
                for field in entry["fields"]:
                    values = entry.get("field_values", {}).get(field)
                    if values is None:
                        continue
                    yield f"    {field}:"
                    for label, key in (("Current", "current"), ("Selected", "selected")):
                        if key in values:
                            value = json.dumps(values[key], ensure_ascii=False)
                            for separator in ("\x85", "\u2028", "\u2029"):
                                value = value.replace(separator, f"\\u{ord(separator):04x}")
                            yield f"      {label}: {value}"
            if not result["differences"]:
                yield "  (None)"
            yield ""
            yield "Ambiguous or unresolved matches:"
            for entry in result.get("ambiguous", []):
                yield (
                    f'  {entry.get("game", "")}: {entry.get("file_name", "")} — '
                    f'{entry.get("reason", "unresolved")}'
                )
                incoming_release = entry.get("incoming_release", {})
                current_releases = entry.get("current_releases", [])
                if current_releases:
                    yield f"    Existing release candidates: {len(current_releases)}"
                    for release in current_releases:
                        yield "      " + json.dumps(release, ensure_ascii=False)
                if incoming_release:
                    yield "    Incoming release: " + json.dumps(
                        incoming_release, ensure_ascii=False
                    )
            if not result.get("ambiguous"):
                yield "  (No ambiguous matches)"
            if result.get("details_truncated"):
                yield ""
                yield "Details are capped; counts above include records not listed here."

        text.insert("1.0", "\n".join(lines()))
        text.configure(state="disabled")
        text.bind("<Destroy>", lambda event: self._comparison_texts.discard(text), add="+")
        self._comparison_texts.add(text)
        self._bind_copy_menu(text)

        def select_all(_event: Any) -> str:
            self._select_widget_all(text)
            return "break"

        text.bind("<Control-a>", select_all)
        text.bind("<Command-a>", select_all)
        self._attach_tooltip(text, "Select text to copy, or right-click for copy options.")
        copy_all = ttk.Button(frame, text="Copy all",
                              command=lambda: self._copy_to_clipboard(text.get("1.0", "end-1c")))
        copy_all.grid(row=2, column=0, sticky="e", pady=(8, 0))
        self._attach_tooltip(copy_all, "Copy the entire comparison to the clipboard.")
        dark = self.dark_mode.get()
        self._theme_comparison_text(
            text, "#22262c" if dark else "#f2f3f5", "#30363f" if dark else "#ffffff",
            "#e7e9ec" if dark else "#202124", "#3d5874" if dark else "#c8def3",
        )

    def _encyclopedia_comparison_lines(
        self, result: dict[str, Any] | None
    ) -> Iterable[str]:
        if not result:
            return
        database = self._active_sqlite_catalog()
        type_names = {
            entry["id"]: entry["name"]
            for entry in database.entity_types()
        } if database is not None else {}

        def type_label(type_id: Any) -> str:
            return type_names.get(type_id, "Other")

        def candidate_label(candidate_id: str) -> str:
            if database is None:
                return "Existing entity unavailable"
            entity = database.get_entity(candidate_id, include_relationships=False)
            if entity is None:
                return "Existing entity unavailable"
            name = entity.get("name") or "Unnamed entity"
            entity_type = entity.get("entity_type") or "Other"
            games = entity.get("games") or []
            game_labels = []
            for game in games:
                serial = game.get("disc_serial") or ""
                title = game.get("title") or ""
                game_labels.append(
                    f"{title} [{serial}]" if title and serial else title or serial
                )
            context = f" · {', '.join(game_labels)}" if game_labels else ""
            return f"{name} · {entity_type}{context}"

        yield "Encyclopedia entities:"
        yield (
            f'  New: {result.get("new_count", 0)} · Matching: {result.get("shared_count", 0)}'
            f' · Different: {result.get("different_count", 0)}'
            f' · Ambiguous: {result.get("ambiguous_count", 0)}'
        )
        source_metadata_counts = result.get("source_metadata_counts", {})
        if source_metadata_counts:
            yield "  Metadata records in selected database: " + json.dumps(
                source_metadata_counts, ensure_ascii=False, sort_keys=True
            )
        yield "  New entities:"
        for entity in result.get("new_entities", []):
            yield (
                f'    {entity.get("name", "(unnamed)")} · '
                f'{type_label(entity.get("entity_type_id"))} '
                f'(incoming id: {entity.get("incoming_id", "unavailable")})'
            )
        if not result.get("new_entities"):
            yield "    (None)"
        yield "  Entity differences:"
        for entity in result.get("differences", []):
            current = tuple(entity.get("current", ()) or ())
            incoming = tuple(entity.get("incoming", ()) or ())
            entity_name = entity.get("name") or (
                incoming[1] if len(incoming) > 1 else "Entity"
            )
            yield (
                f'    {entity_name} · '
                f'{type_label(incoming[0] if incoming else None)} '
                f'(incoming id: {entity.get("incoming_id", "unavailable")}; '
                f'existing id: {entity.get("current_id", "unavailable")})'
            )
            fields = (
                "type_id", "name", "description", "confirmation_status", "metadata_json"
            )
            current = tuple(current or ())
            incoming = tuple(incoming or ())
            for index, field in enumerate(fields):
                current_value = current[index] if len(current) > index else None
                incoming_value = incoming[index] if len(incoming) > index else None
                if current_value != incoming_value:
                    yield (
                        f"      {field}: current={json.dumps(current_value, ensure_ascii=False)}; "
                        f"incoming={json.dumps(incoming_value, ensure_ascii=False)}"
                    )
        if not result.get("differences"):
            yield "    (None)"
        yield "  Ambiguous entity matches:"
        for entity in result.get("ambiguous", []):
            candidates = entity.get("candidate_ids", [])
            entity_name = entity.get("name") or "(unnamed)"
            yield (
                f'    {entity_name} · '
                f'{type_label(entity.get("entity_type_id"))} '
                f'({entity.get("candidate_count", len(candidates))} candidate(s); '
                f'incoming id: {entity.get("incoming_id", "unavailable")})'
            )
            for candidate_id in candidates[:20]:
                yield f"      Existing candidate: {candidate_label(str(candidate_id))}"
            if entity.get("candidate_count", len(candidates)) > len(candidates):
                yield "      Additional candidates are omitted from this preview."
        if not result.get("ambiguous"):
            yield "    (None)"
        if result.get("details_truncated"):
            yield "  Entity comparison details are capped; totals include omitted entities."

    def _resolve_sqlite_entity_conflicts(
        self, comparison: dict[str, Any]
    ) -> dict[str, dict[str, Any]] | None:
        encyclopedia = comparison.get("encyclopedia") or {}
        differences = list(encyclopedia.get("differences", []))
        ambiguous = list(encyclopedia.get("ambiguous", []))
        conflicts = [
            (entry, "difference") for entry in differences
        ] + [
            (entry, "ambiguous") for entry in ambiguous
        ]
        if not conflicts:
            return {}

        window = tk.Toplevel(self.root)
        window.title("Resolve encyclopedia entities")
        available_height = max(420, window.winfo_screenheight() - 80)
        window.geometry(f"1060x{min(650, available_height)}")
        window.minsize(760, 420)
        window.transient(self.root)
        frame = ttk.Frame(window, padding=8)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text=(
                "Choose a resolution for each conflict. Field choices can keep existing values, "
                "accept incoming values, or combine compatible description/metadata. Ambiguous "
                "records can be skipped. New, unambiguous entities are imported automatically."
            ),
            wraplength=1020,
            justify="left",
        ).pack(fill="x", pady=(0, 8))

        status_var = tk.StringVar(value="")
        review_controls = ttk.Frame(frame)
        review_controls.pack(fill="x", pady=(0, 5))
        ttk.Label(review_controls, textvariable=status_var).pack(side="left")
        filter_var = tk.StringVar(value="All conflicts")
        filter_picker = ttk.Combobox(
            review_controls, textvariable=filter_var, state="readonly",
            values=(
                "All conflicts", "Needs decision", "Resolved",
                "Field differences", "Ambiguous matches",
            ),
            width=20,
        )
        filter_picker.pack(side="right")
        ttk.Label(review_controls, text="Show").pack(side="right", padx=(0, 5))
        columns = ("entity", "match", "decision")
        tree = ttk.Treeview(
            frame, columns=columns, show="headings", selectmode="extended",
            height=7,
        )
        for column, heading, width in (
            ("entity", "Incoming entity", 280),
            ("match", "Existing match", 300),
            ("decision", "Decision", 300),
        ):
            tree.heading(column, text=heading)
            tree.column(column, width=width, stretch=column == "entity")
        tree.pack(fill="both", expand=True)
        self._bind_copy_menu(tree)
        tree_scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=tree_scroll.set)
        tree_scroll.place(in_=tree, relx=1.0, rely=0, relheight=1.0, anchor="ne")
        details_frame = ttk.LabelFrame(frame, text="Field comparison")
        details_frame.pack(fill="x", pady=(6, 0))
        field_comparison = ttk.Treeview(
            details_frame, columns=("field", "existing", "incoming"),
            show="headings", height=3,
        )
        for column, heading, width in (
            ("field", "Field", 150), ("existing", "Existing", 380),
            ("incoming", "Incoming", 380),
        ):
            field_comparison.heading(column, text=heading)
            field_comparison.column(
                column, width=width, stretch=column != "field",
            )
        field_comparison.pack(fill="x", expand=True)
        self._bind_copy_menu(field_comparison)
        detail_note = tk.StringVar(value="Select a conflict to compare its values.")
        ttk.Label(
            details_frame, textvariable=detail_note, wraplength=960,
        ).pack(fill="x", anchor="w", padx=4, pady=(2, 4))
        advanced_visible = tk.BooleanVar(value=False)
        advanced = ttk.LabelFrame(frame, text="Advanced identifiers")
        advanced_values = tk.StringVar(value="")

        def toggle_advanced() -> None:
            if advanced_visible.get():
                advanced.pack(fill="x", pady=(4, 0))
            else:
                advanced.pack_forget()

        ttk.Checkbutton(
            frame, text="Show internal identifiers",
            variable=advanced_visible, command=toggle_advanced,
        ).pack(anchor="w", pady=(3, 0))
        ttk.Label(
            advanced, textvariable=advanced_values, wraplength=960,
        ).pack(fill="x", padx=5, pady=4)
        field_frame = ttk.Frame(frame)
        field_frame.pack(fill="x", pady=(6, 0))
        field_name = tk.StringVar()
        field_choice = tk.StringVar(value="current")
        field_picker = ttk.Combobox(
            field_frame, textvariable=field_name, state="readonly", width=28,
        )
        field_picker.pack(side="left")
        field_value_picker = ttk.Combobox(
            field_frame, textvariable=field_choice, state="readonly", width=14,
            values=("current", "incoming", "combine"),
        )
        field_value_picker.pack(side="left", padx=5)
        field_resolutions: dict[str, dict[str, str]] = {}

        by_row: dict[str, tuple[dict[str, Any], str]] = {}
        decision_by_id: dict[str, dict[str, Any]] = {}
        options_by_row: dict[str, dict[str, dict[str, Any]]] = {}
        row_values: dict[str, tuple[str, str]] = {}
        database = self._active_sqlite_catalog()
        type_names = {
            entry["id"]: entry["name"]
            for entry in database.entity_types()
        } if database is not None else {}

        def candidate_label(candidate_id: str) -> str:
            if database is None:
                return "Existing entity unavailable"
            entity = database.get_entity(candidate_id, include_relationships=False)
            if entity is None:
                return "Existing entity unavailable"
            name = entity.get("name") or "Unnamed entity"
            entity_type = entity.get("entity_type") or "Other"
            games = entity.get("games") or []
            game_labels = []
            for game in games:
                serial = game.get("disc_serial") or ""
                title = game.get("title") or ""
                game_labels.append(
                    f"{title} [{serial}]" if title and serial else title or serial
                )
            context = f" · {', '.join(game_labels)}" if game_labels else ""
            return f"{name} · {entity_type}{context}"

        for index, (entry, kind) in enumerate(conflicts):
            incoming_id = str(entry.get("incoming_id") or "")
            incoming = tuple(entry.get("incoming", ()) or ())
            label = str(
                entry.get("name")
                or (incoming[1] if kind == "difference" and len(incoming) > 1 else "")
                or "(unnamed entity)"
            )
            type_id = entry.get("entity_type_id")
            if kind == "difference":
                type_id = incoming[0] if incoming else type_id
            type_name = type_names.get(type_id, "Other")
            incoming_context = entry.get("game_context") or entry.get("game")
            if isinstance(incoming_context, dict):
                incoming_context = incoming_context.get("title") or incoming_context.get(
                    "disc_serial"
                )
            label = f"{label} · {type_name}"
            if incoming_context:
                label += f" · {incoming_context}"
            candidate_ids = list(entry.get("candidate_ids") or [])
            if kind == "difference":
                candidate_ids = [entry.get("current_id")] if entry.get("current_id") else []
            options: dict[str, dict[str, Any]] = {}
            for candidate_id in candidate_ids:
                if not candidate_id:
                    continue
                existing_label = candidate_label(candidate_id)
                options[f"Keep existing: {existing_label}"] = {
                    "action": "keep", "target_id": candidate_id,
                }
            options["Skip incoming entity and its links"] = {"action": "skip"}
            if kind == "difference" and candidate_ids:
                options["Apply selected field resolutions"] = {
                    "action": "update", "target_id": candidate_ids[0], "fields": {},
                }
            incoming_id_is_free = (
                database is None
                or database.get_entity(incoming_id, include_relationships=False) is None
            )
            if (
                kind == "ambiguous"
                and incoming_id not in candidate_ids
                and incoming_id_is_free
            ):
                options[
                    "Keep both: add incoming separately (preserves incoming fields)"
                ] = {"action": "add"}
            item_id = f"entity-{index}"
            existing = "; ".join(
                candidate_label(candidate_id) for candidate_id in candidate_ids
            ) if candidate_ids else "No unique match"
            by_row[item_id] = (entry, kind)
            options_by_row[item_id] = options
            row_values[item_id] = (label, existing)

        decision = tk.StringVar(value="")
        chooser = ttk.Combobox(
            frame, textvariable=decision, state="readonly", width=56, values=(),
        )
        chooser.pack(anchor="w", pady=(8, 4))

        def render_details(item_id: str) -> None:
            entry, kind = by_row[item_id]
            incoming_fields = tuple(entry.get("incoming", ()) or ())
            field_comparison.delete(*field_comparison.get_children())
            advanced_lines = [
                f"Incoming entity ID: {entry.get('incoming_id', '')}",
            ]
            if kind == "difference":
                current = tuple(entry.get("current", ()) or ())
                incoming = incoming_fields
                fields = (
                    ("entity_type_id", "Entity type"),
                    ("name", "Name"),
                    ("description", "Description"),
                    ("confirmation_status", "Review status"),
                    ("metadata_json", "Metadata"),
                )
                advanced_lines.append(
                    f"Existing entity ID: {entry.get('current_id', '')}"
                )
                detail_note.set(
                    "This is an identity match with differing fields. Choose each incoming "
                    "field deliberately; adding a duplicate is not safe."
                )
                for position, (field, label) in enumerate(fields):
                    current_value = current[position] if len(current) > position else None
                    incoming_value = incoming[position] if len(incoming) > position else None
                    if field == "entity_type_id":
                        current_value = type_names.get(current_value, "Other")
                        incoming_value = type_names.get(incoming_value, "Other")
                    field_comparison.insert(
                        "", "end", values=(
                            label,
                            json.dumps(current_value, ensure_ascii=False)[:500],
                            json.dumps(incoming_value, ensure_ascii=False)[:500],
                        ),
                    )
            else:
                candidates = entry.get("candidate_ids") or []
                advanced_lines.extend(
                    f"Existing candidate {index + 1} ID: {candidate_id}"
                    for index, candidate_id in enumerate(candidates)
                )
                incoming_name = entry.get("name") or "(unnamed entity)"
                incoming_type = type_names.get(entry.get("entity_type_id"), "Other")
                field_comparison.insert(
                    "", "end", values=(
                        "Incoming entity", "No exact match",
                        f"{incoming_name} · {incoming_type}",
                    ),
                )
                detail_note.set(
                    "Possible existing matches: " + (
                        "; ".join(candidate_label(str(item)) for item in candidates)
                        if candidates else "none"
                    )
                    + ". Keep existing maps incoming links to a candidate; Keep both adds a "
                    "separate entity only when its source identifier is free."
                )
            advanced_values.set("\n".join(advanced_lines))
            fields = (
                ("entity_type_id", "name", "description", "confirmation_status",
                 "metadata_json")
                if kind == "difference" else ()
            )
            field_picker.configure(values=fields)
            if fields and field_name.get() not in fields:
                field_name.set(fields[0])
            if not fields:
                field_name.set("")
            chooser.configure(values=tuple(options_by_row[item_id]))
            existing_decision = decision_by_id.get(str(entry.get("incoming_id") or ""))
            selected_label = next(
                (
                    label for label, payload in options_by_row[item_id].items()
                    if payload == existing_decision
                ),
                "",
            )
            decision.set(selected_label)

        def selection_changed(_event: Any = None) -> None:
            selected = tree.selection()
            if selected:
                render_details(selected[0])

        tree.bind("<<TreeviewSelect>>", selection_changed)

        def remember_field_resolution(all_selected: bool = False) -> None:
            selected = tree.selection()
            name, resolution = field_name.get(), field_choice.get()
            if not selected or not name:
                return
            if resolution == "combine" and name not in ("description", "metadata_json"):
                messagebox.showinfo(
                    "Cannot combine",
                    "Only descriptions and non-conflicting metadata keys can be combined.",
                    parent=window,
                )
                return
            targets = selected if all_selected else selected[:1]
            compatible = [
                (item_id, by_row[item_id])
                for item_id in targets
                if by_row[item_id][1] == "difference"
            ]
            if len(compatible) != len(targets):
                messagebox.showinfo(
                    "Incompatible selection",
                    "Select only conflicting entities to apply a field resolution.",
                    parent=window,
                )
                return
            for item_id, (entry, _kind) in compatible:
                incoming_id = str(entry.get("incoming_id") or "")
                field_resolutions.setdefault(incoming_id, {})[name] = resolution
                decision_by_id.pop(incoming_id, None)
            update_review_counts()

        ttk.Button(
            field_frame, text="Set field resolution", command=remember_field_resolution,
        ).pack(side="left", padx=5)
        ttk.Button(
            field_frame, text="Set for selected entities",
            command=lambda: remember_field_resolution(all_selected=True),
        ).pack(side="left")

        page_size = 50
        current_page = 0
        page_status = tk.StringVar(value="")
        navigation = ttk.Frame(frame)
        navigation.pack(fill="x", pady=(6, 0))
        previous_page = ttk.Button(navigation, text="← Previous")
        previous_page.pack(side="left")
        ttk.Label(navigation, textvariable=page_status).pack(side="left", padx=8)
        next_page = ttk.Button(navigation, text="Next →")
        next_page.pack(side="left")

        def filtered_rows() -> list[tuple[str, tuple[dict[str, Any], str]]]:
            selected_filter = filter_var.get()
            rows = list(by_row.items())
            if selected_filter == "Needs decision":
                return [
                    item for item in rows
                    if str(item[1][0].get("incoming_id") or "")
                    not in decision_by_id
                ]
            if selected_filter == "Resolved":
                return [
                    item for item in rows
                    if str(item[1][0].get("incoming_id") or "")
                    in decision_by_id
                ]
            if selected_filter == "Field differences":
                return [item for item in rows if item[1][1] == "difference"]
            if selected_filter == "Ambiguous matches":
                return [item for item in rows if item[1][1] == "ambiguous"]
            return rows

        def update_review_counts() -> None:
            resolved = sum(
                str(entry.get("incoming_id") or "") in decision_by_id
                for entry, _kind in conflicts
            )
            unresolved = len(conflicts) - resolved
            status_var.set(
                f"{len(conflicts)} conflicts · {resolved} resolved · "
                f"{unresolved} unresolved · {len(differences)} field differences · "
                f"{len(ambiguous)} ambiguous"
            )

        def populate_page() -> None:
            nonlocal current_page
            tree.delete(*tree.get_children())
            rows = filtered_rows()
            current_page = min(
                current_page, max(0, (len(rows) - 1) // page_size),
            )
            start = current_page * page_size
            visible_rows = rows[start:start + page_size]
            for item_id, (_entry, _kind) in visible_rows:
                label, existing = row_values[item_id]
                incoming_id = str(_entry.get("incoming_id") or "")
                selected_decision = decision_by_id.get(incoming_id)
                display_decision = next(
                    (
                        text for text, payload in options_by_row[item_id].items()
                        if payload == selected_decision
                    ),
                    "Needs a decision",
                )
                tree.insert(
                    "", "end", iid=item_id,
                    values=(label, existing, display_decision),
                )
            end = min(start + len(visible_rows), len(by_row))
            page_status.set(
                f"Conflicts {start + 1}–{min(start + len(visible_rows), len(rows))} "
                f"of {len(rows)} shown ({len(by_row)} total)"
            )
            update_review_counts()
            previous_page.configure(
                command=show_previous_page, state="normal" if current_page else "disabled"
            )
            next_page.configure(
                command=show_next_page,
                state="normal" if end < len(rows) else "disabled",
            )
            if visible_rows:
                tree.selection_set(visible_rows[0][0])
                render_details(visible_rows[0][0])
            else:
                field_comparison.delete(*field_comparison.get_children())
                detail_note.set("No conflicts match this filter.")

        def show_previous_page() -> None:
            nonlocal current_page
            if current_page:
                current_page -= 1
                populate_page()

        def show_next_page() -> None:
            nonlocal current_page
            if (current_page + 1) * page_size < len(filtered_rows()):
                current_page += 1
                populate_page()

        def filter_changed(_event: Any = None) -> None:
            nonlocal current_page
            current_page = 0
            populate_page()

        filter_picker.bind("<<ComboboxSelected>>", filter_changed)

        def apply_decision() -> None:
            selected = tree.selection()
            if not selected:
                return
            item_id = selected[0]
            visible_choice = decision.get()
            value = options_by_row[item_id].get(visible_choice)
            if value is None:
                return
            value = value.copy()
            entry, _kind = by_row[item_id]
            incoming_id = str(entry.get("incoming_id") or "")
            if value.get("action") == "update":
                value["fields"] = field_resolutions.get(incoming_id, {}).copy()
                if not value["fields"]:
                    messagebox.showinfo(
                        "Field choices required",
                        "Set at least one field resolution before accepting this entity.",
                        parent=window,
                    )
                    return
            decision_by_id[incoming_id] = value.copy()
            values = list(tree.item(item_id, "values"))
            values[2] = visible_choice
            tree.item(item_id, values=values)
            update_review_counts()

        resolution_actions = ttk.Frame(frame)
        resolution_actions.pack(fill="x", pady=(0, 5))
        ttk.Button(
            resolution_actions, text="Apply choice to selected entity",
            command=apply_decision,
        ).pack(side="left")
        bulk_row = ttk.Frame(resolution_actions)
        bulk_row.pack(side="right")

        def apply_bulk_entity_decision(action: str) -> None:
            selected = tree.selection()
            if not selected:
                return
            if action == "keep" and any(
                len(entry.get("candidate_ids") or (
                    [entry["current_id"]] if entry.get("current_id") else []
                )) != 1
                for entry, _kind in (by_row[item_id] for item_id in selected)
            ):
                messagebox.showinfo(
                    "Cannot bulk keep existing",
                    "Bulk Keep Existing requires exactly one existing candidate per "
                    "selected entity. Resolve ambiguous candidates individually.",
                    parent=window,
                )
                return
            for item_id in selected:
                entry, _kind = by_row[item_id]
                incoming_id = str(entry.get("incoming_id") or "")
                candidates = entry.get("candidate_ids") or (
                    [entry["current_id"]] if entry.get("current_id") else []
                )
                if action == "keep":
                    decision_by_id[incoming_id] = {
                        "action": "keep", "target_id": candidates[0],
                    }
                    display = "Keep existing"
                else:
                    decision_by_id[incoming_id] = {"action": "skip"}
                    display = "Skip incoming entity and its links"
                values = list(tree.item(item_id, "values"))
                values[2] = display
                tree.item(item_id, values=values)
            update_review_counts()

        ttk.Label(bulk_row, text="Selected entities:").pack(side="left")
        ttk.Button(
            bulk_row, text="Keep existing",
            command=lambda: apply_bulk_entity_decision("keep"),
        ).pack(side="left", padx=(5, 0))
        ttk.Button(
            bulk_row, text="Skip incoming",
            command=lambda: apply_bulk_entity_decision("skip"),
        ).pack(side="left", padx=(5, 0))
        populate_page()

        result_value: list[dict[str, dict[str, Any]] | None] = [None]

        def accept() -> None:
            missing = [
                entry.get("name", entry.get("incoming_id", "entity"))
                for entry, _kind in conflicts
                if str(entry.get("incoming_id") or "") not in decision_by_id
            ]
            if missing:
                messagebox.showinfo(
                    "Entity decisions required",
                    "Choose a resolution for every conflicting or ambiguous entity:\n"
                    + "\n".join(f"• {name}" for name in missing),
                    parent=window,
                )
                return
            result_value[0] = decision_by_id.copy()
            window.destroy()

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Continue merge", command=accept).pack(
            side="right", padx=(4, 0)
        )
        ttk.Button(buttons, text="Cancel", command=window.destroy).pack(side="right")
        window.protocol("WM_DELETE_WINDOW", window.destroy)
        window.grab_set()
        self.root.wait_window(window)
        return result_value[0]

    def rename_serial_group(self) -> None:
        if getattr(self, "_scan_active", False):
            messagebox.showerror("Could not rename game", "Wait for the scan to finish.", parent=self.root)
            return
        if not self._confirm_detail_draft():
            return
        game = self.game_filter.get()
        database = self._active_sqlite_catalog()
        if database is not None:
            identity = self._sqlite_game_filters.get(game)
            if identity is None or identity[0] != "serial":
                messagebox.showerror(
                    "Could not rename game",
                    "Choose a specific game with a serial from the Game selector.",
                    parent=self.root,
                )
                return
            try:
                summary = database.game_group_summary(identity)
            except (ValueError, sqlite3.Error) as error:
                messagebox.showerror("Could not rename game", str(error), parent=self.root)
                return
            serial = identity[1]
            title = simpledialog.askstring(
                "Rename serial game", f"Enter the title for {serial}:",
                initialvalue=known_title(serial) or summary["title"], parent=self.root,
            )
            if title is None:
                return
            title = title.strip()
            if not title:
                messagebox.showerror("Invalid game title", "Enter a non-empty game title.", parent=self.root)
                return
            if title == summary["title"]:
                return
            count = summary["texture_count"]
            if not messagebox.askyesno(
                "Confirm game rename",
                f'Change the game title to "{title}" for {count} texture record(s) with {serial}?\n\n'
                "This replaces their existing game names, regardless of other filters. "
                "Serials, other metadata, and source files will not be changed.\n\n"
                "Unsaved texture detail edits will be discarded if you proceed.",
                parent=self.root,
            ):
                return
            token = database.create_undo_capture(("game",), game_identity=identity)
            try:
                changed = database.update_game_group(identity, {"game": title})
            except (ValueError, sqlite3.Error) as error:
                database.discard_undo_capture(token)
                messagebox.showerror("Could not rename game", str(error), parent=self.root)
                return
            if changed:
                self._push_sqlite_delta("Rename game", token)
            else:
                database.discard_undo_capture(token)
            self.table.selection_remove(*self.table.selection())
            self.clear_details()
            self.folder_picker.set("")
            self.game_filter.set("All games")
            self.reset_page()
            return
        try:
            serial, entries = self.catalog.serial_group(game)
        except ValueError as error:
            messagebox.showerror("Could not rename game", str(error), parent=self.root)
            return
        title = simpledialog.askstring(
            "Rename serial game", f'Enter the title for {serial}:',
            initialvalue=known_title(serial) or entries[0]["game"], parent=self.root,
        )
        if title is None:
            return
        title = title.strip()
        if not title:
            messagebox.showerror("Invalid game title", "Enter a non-empty game title.", parent=self.root)
            return
        count = sum(entry["game"] != title for entry in entries)
        if not count:
            return
        if not messagebox.askyesno(
            "Confirm game rename",
            f'Change the game title to "{title}" for {count} texture record(s) with {serial}?\n\n'
            "This replaces their existing game names, regardless of other filters. "
            "Serials, other metadata, and source files will not be changed.\n\n"
            "Unsaved texture detail edits will be discarded if you proceed.",
            parent=self.root,
        ):
            return
        before = self._catalog_snapshot()
        self.catalog.rename_serial_group(game, title)
        self._record_undo("rename serial game", before)
        _, labels = self.catalog._game_groups()
        target = next(label for label, identity in labels.items() if identity == ("serial", serial))
        self.table.selection_remove(*self.table.selection())
        self.clear_details()
        self.folder_picker.set("")
        self.game_filter.set(target)
        self.reset_page()

    def assign_game_serial(self) -> None:
        if not self._confirm_detail_draft():
            return
        game = self.game_filter.get()
        database = self._active_sqlite_catalog()
        if database is not None:
            identity = self._sqlite_game_filters.get(game)
            if identity is None:
                messagebox.showerror(
                    "Could not assign serial",
                    "Choose a specific game from the Game selector.",
                    parent=self.root,
                )
                return
            try:
                summary = database.game_group_summary(identity)
            except (ValueError, sqlite3.Error) as error:
                messagebox.showerror("Could not assign serial", str(error), parent=self.root)
                return
            count = summary["texture_count"]
            serial = simpledialog.askstring(
                "Correct game serial",
                f'Enter the corrected serial for "{game}":',
                initialvalue=summary["disc_serial"],
                parent=self.root,
            )
            if serial is None:
                return
            normalized = normalize_serial(serial)
            if not normalized:
                messagebox.showerror(
                    "Invalid game serial", "Enter a valid game serial such as SLUS-12345.",
                    parent=self.root,
                )
                return
            if not messagebox.askyesno(
                "Confirm serial assignment",
                f'Assign {normalized} to {count} texture record(s) in "{game}"?\n\n'
                "Conflicting replacement targets will be rejected without changing the catalog. "
                "Source texture files will not be changed.\n\n"
                "Unsaved texture detail edits will be discarded if you proceed.",
                parent=self.root,
            ):
                return
            token = database.create_undo_capture(("game_serial",), game_identity=identity)
            try:
                database.update_game_group(identity, {"game_serial": normalized})
            except (ValueError, sqlite3.Error) as error:
                database.discard_undo_capture(token)
                messagebox.showerror("Could not assign serial", str(error), parent=self.root)
                return
            self._push_sqlite_delta("Assign game serial", token)
            self.table.selection_remove(*self.table.selection())
            self.clear_details()
            self.folder_picker.set("")
            self.game_filter.set("All games")
            self.reset_page()
            return
        try:
            count = self.catalog.serial_assignment_count(game)
        except ValueError as error:
            messagebox.showerror("Could not assign serial", str(error), parent=self.root)
            return
        serial = simpledialog.askstring(
            "Assign game serial", f'Enter the game serial for "{game}":',
            parent=self.root,
        )
        if serial is None:
            return
        normalized = normalize_serial(serial)
        if not normalized:
            messagebox.showerror(
                "Invalid game serial", "Enter a valid game serial such as SLUS-12345.",
                parent=self.root,
            )
            return
        if not messagebox.askyesno(
            "Confirm serial assignment",
            f'Assign {normalized} to {count} texture record(s) in "{game}"?\n\n'
            "Matching textures already in the target serial will merge, combining metadata. "
            "Source texture files will not be changed.\n\n"
            "Unsaved texture detail edits will be discarded if you proceed.",
            parent=self.root,
        ):
            return
        before = self._catalog_snapshot()
        try:
            self.catalog.assign_game_serial(game, normalized)
        except ValueError as error:
            messagebox.showerror("Could not assign serial", str(error), parent=self.root)
            return
        self._record_undo("assign game serial", before)
        _, labels = self.catalog._game_groups()
        target = next(label for label, identity in labels.items() if identity == ("serial", normalized))
        self.table.selection_remove(*self.table.selection())
        self.clear_details()
        self.folder_picker.set("")
        self.game_filter.set(target)
        self.reset_page()

    def correct_game_release(self) -> None:
        if not self._confirm_detail_draft():
            return
        database = self._active_sqlite_catalog()
        identity = self._sqlite_game_filters.get(self.game_filter.get())
        if database is None or identity is None:
            messagebox.showerror(
                "Could not correct release",
                "Choose a specific game from the Game selector in an SQLite catalog.",
                parent=self.root,
            )
            return
        try:
            summary = database.game_group_summary(identity)
        except (ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not correct release", str(error), parent=self.root)
            return
        fields: dict[str, str] = {}
        for field, label in (
            ("region", "Region"),
            ("executable_crc", "Executable CRC"),
            ("revision", "Release revision"),
        ):
            value = simpledialog.askstring(
                "Correct release information",
                f'{label} for "{self.game_filter.get()}" '
                "(leave unchanged, or enter an empty value to clear):",
                initialvalue=summary[field],
                parent=self.root,
            )
            if value is None:
                return
            fields[field] = value.strip()
        if not messagebox.askyesno(
            "Confirm release correction",
            f"Apply the release information to {summary['texture_count']} texture record(s) "
            f'for "{self.game_filter.get()}"?\n\n'
            "This applies to every release variant grouped under this game selector. "
            "Replacement-target collisions are rejected; original files remain unchanged.",
            parent=self.root,
        ):
            return
        token = database.create_undo_capture(
            ("game", "game_serial", "region", "executable_crc", "revision"),
            game_identity=identity,
        )
        try:
            changed = database.update_game_group(identity, fields)
        except (ValueError, sqlite3.Error) as error:
            database.discard_undo_capture(token)
            messagebox.showerror("Could not correct release", str(error), parent=self.root)
            return
        if changed:
            self._push_sqlite_delta("Correct game release", token)
        else:
            database.discard_undo_capture(token)
        self.table.selection_remove(*self.table.selection())
        self.clear_details()
        self.reset_page()

    def export_game_database(self) -> None:
        if not self._confirm_detail_draft():
            return
        game = self.game_filter.get()
        database = self._active_sqlite_catalog()
        identity = self._sqlite_game_filters.get(game) if database is not None else None
        if game == "All games":
            game = simpledialog.askstring(
                "Choose game",
                "Enter the exact game name to export (or use the Game selector first):",
                parent=self.root,
            )
        if not game:
            return
        if database is not None:
            if identity is None:
                candidates = [
                    candidate for label, candidate in database.game_choices()
                    if label.casefold() == game.strip().casefold()
                    or candidate[1].casefold() == game.strip().casefold()
                ]
                if len(candidates) != 1:
                    messagebox.showerror(
                        "Could not export game",
                        "Choose one unambiguous game by selecting it in the Game selector.",
                        parent=self.root,
                    )
                    return
                identity = candidates[0]
            filename = filedialog.asksaveasfilename(
                title=f"Export {game} database",
                initialfile=f"{game}.ps2tdb",
                defaultextension=".ps2tdb",
                filetypes=(
                    ("SQLite database", "*.ps2tdb"),
                    ("JSON database (reduced metadata)", "*.json"),
                    ("CSV database (reduced metadata)", "*.csv"),
                    ("Tab-separated text database (reduced metadata)", "*.txt"),
                ),
            )
            if not filename:
                return
            if self._protected_destination(filename):
                messagebox.showerror(
                    "Could not export game",
                    "Choose a destination that is not the open database or a cataloged texture.",
                    parent=self.root,
                )
                return
            suffix = Path(filename).suffix.lower()
            if suffix not in (".ps2tdb", ".sqlite", ".db") and not messagebox.askyesno(
                "Reduced metadata export",
                "This legacy format cannot preserve all SQLite metadata, including contributor "
                "attribution, revision history, and visual relationships. Continue?",
                parent=self.root,
            ):
                return
            try:
                count = database.export_subset(filename, game_identities=(identity,))
            except (OSError, ValueError, sqlite3.Error) as error:
                messagebox.showerror("Could not export game", str(error), parent=self.root)
                return
            messagebox.showinfo(
                "Game database exported",
                f'Exported {count} textures for "{game}" to:\n{filename}',
                parent=self.root,
            )
            return
        try:
            catalog = self.catalog.for_game(game.strip())
        except ValueError as error:
            messagebox.showerror("Could not export game", str(error))
            return
        filename = filedialog.asksaveasfilename(
            title=f"Export {game} database",
            initialfile=f"{game}.json",
            defaultextension=".json",
            filetypes=(("JSON database", "*.json"), ("CSV database", "*.csv"),
                       ("Tab-separated text database", "*.txt")),
        )
        if not filename:
            return
        try:
            if self._protected_destination(filename):
                messagebox.showerror(
                    "Could not export game",
                    "Choose a destination that is not the open database or a cataloged texture.",
                    parent=self.root,
                )
                return
            catalog.save(filename)
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not export game", str(error))
            return
        messagebox.showinfo(
            "Game database exported",
            f'Exported {len(catalog.textures)} textures for "{game}" to:\n{filename}',
        )

    def export_selected_data(self) -> None:
        if not self._confirm_detail_draft():
            return
        database = self._active_sqlite_catalog()
        if database is None:
            messagebox.showerror(
                "SQLite export required",
                "Selective export is available for SQLite-backed catalogs.",
                parent=self.root,
            )
            return

        selected_ids = tuple(self.table.selection()) if hasattr(self, "table") else ()
        filters: dict[str, Any] = {}
        scope = "the entire catalog"
        if selected_ids:
            filters["texture_ids"] = selected_ids
            scope = f"{len(selected_ids)} selected texture record(s)"
        else:
            folder = self.folder_filter.get() if hasattr(self, "folder_filter") else "All folders"
            if folder != "All folders":
                filters["folders"] = ("",) if folder == UNFILED_LABEL else (folder,)
                scope = f'folder "{folder}"'
            elif self.game_filter.get() != "All games":
                identity = self._sqlite_game_filters.get(self.game_filter.get())
                if identity is None:
                    messagebox.showerror(
                        "Could not export selection",
                        "The selected game is no longer available.",
                        parent=self.root,
                    )
                    return
                filters["game_identities"] = (identity,)
                scope = f'game "{self.game_filter.get()}"'
            else:
                entered = simpledialog.askstring(
                    "Choose games",
                    "Enter one or more exact game names or serials separated by commas. "
                    "Leave blank to export the entire catalog.",
                    parent=self.root,
                )
                if entered is None:
                    return
                if entered.strip():
                    choices = database.game_choices()
                    identities = []
                    for requested in (part.strip().casefold() for part in entered.split(",")):
                        matches = {
                            identity for label, identity in choices
                            if label.casefold() == requested or identity[1].casefold() == requested
                        }
                        if len(matches) != 1:
                            messagebox.showerror(
                                "Could not export games",
                                f'Game "{requested}" is missing or ambiguous.',
                                parent=self.root,
                            )
                            return
                        identities.extend(matches)
                    filters["game_identities"] = tuple(dict.fromkeys(identities))
                    scope = f"{len(filters['game_identities'])} selected game(s)"

        filename = filedialog.asksaveasfilename(
            title="Export selected catalog data",
            initialfile="PS2-Texture-Database.ps2tdb",
            defaultextension=".ps2tdb",
            filetypes=(
                ("SQLite database", "*.ps2tdb"),
                ("JSON database (reduced metadata)", "*.json"),
                ("CSV database (reduced metadata)", "*.csv"),
                ("Tab-separated text database (reduced metadata)", "*.txt"),
            ),
            parent=self.root,
        )
        if not filename:
            return
        if self._protected_destination(filename):
            messagebox.showerror(
                "Could not export catalog",
                "Choose a destination that is not the open database or a cataloged texture.",
                parent=self.root,
            )
            return
        suffix = Path(filename).suffix.lower()
        if suffix not in (".ps2tdb", ".sqlite", ".db") and not messagebox.askyesno(
            "Reduced metadata export",
            "This legacy format cannot preserve contributor attribution, revision history, "
            "visual relationships, or all SQLite provenance. Continue?",
            parent=self.root,
        ):
            return
        try:
            if filters:
                count = database.export_subset(filename, **filters)
            elif suffix in (".ps2tdb", ".sqlite", ".db"):
                database.backup_to(filename)
                count = database.table_count("textures")
            else:
                count = database.export_legacy(filename)
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not export catalog", str(error), parent=self.root)
            return
        messagebox.showinfo(
            "Catalog export complete",
            f"Exported {count} texture record(s) from {scope} to:\n{filename}",
            parent=self.root,
        )

    def export_report(self) -> None:
        if not self._confirm_detail_draft():
            return
        filename = filedialog.asksaveasfilename(
            title="Export readable texture report",
            defaultextension=".txt",
            filetypes=(("Text report", "*.txt"),),
        )
        if not filename:
            return
        try:
            if self._protected_destination(filename):
                messagebox.showerror(
                    "Could not export report",
                    "Choose a destination that is not the open database or a cataloged texture.",
                )
                return
            database = self._active_sqlite_catalog()
            if database is not None:
                identity = self._sqlite_game_filters.get(self.game_filter.get())
                database.write_readable_report(filename, game_identity=identity)
            else:
                with open(filename, "w", encoding="utf-8") as stream:
                    stream.write(readable_report(self.catalog.textures))
        except (OSError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Could not export report", str(error))

    def scan_folder(self) -> None:
        if self._scan_active:
            return
        if not self._confirm_detail_draft():
            return
        folder = filedialog.askdirectory(title="Choose a texture folder to scan")
        if not folder:
            return
        catalog_titles = self._title_suggestions()
        serial = extract_serial(folder)
        suggested_game = _suggest_game_title(serial, folder, catalog_titles) or AUTO_DETECT_GAME
        game = simpledialog.askstring(
            "Game name", "Enter a game name or serial, or use auto-detect for folders containing multiple games:",
            initialvalue=suggested_game, parent=self.root,
        )
        if not game or not game.strip():
            return
        self._scan_title_suggestions = self._title_suggestions()
        self._scan_folder_rules = tuple(
            dict(rule) for rule in getattr(self, "_folder_classification_rules", ())
        )
        self._scan_folder_suggestions = []
        scan_catalog = self._active_sqlite_catalog()
        self._scan_use_sqlite = scan_catalog is not None
        self._scan_cache_filename = (
            scan_catalog.filename
            if scan_catalog is not None and scan_catalog.filename != ":memory:"
            else None
        )
        self._scan_force_rescan = (
            self.force_rescan.get() if hasattr(self, "force_rescan") else False
        )
        self._scan_include_replacements = (
            self.include_replacements.get() if hasattr(self, "include_replacements") else False
        )
        self._scan_dumps_only = self.dumps_only.get() if hasattr(self, "dumps_only") else False
        self._scan_skipped_reasons = Counter()
        self._scan_active = True
        self._scan_phase = "scanning"
        self._scan_results = queue.Queue()
        self._scan_integration_results = queue.Queue()
        self._scan_integration_progress = queue.Queue(maxsize=1)
        self._scan_cancel_event = threading.Event()
        self._scan_progress = queue.Queue(maxsize=1)
        self.scan_button.configure(state="disabled")
        if hasattr(self, "cancel_scan_button"):
            self.cancel_scan_button.configure(state="normal")
        if hasattr(self, "scan_progress"):
            self.scan_progress.start(12)
        self.status.set(f"Scanning {folder}… The app remains available while files are read.")
        worker = threading.Thread(
            target=self._scan_folder_worker,
            args=(folder, game.strip()),
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError as error:
            self._scan_active = False
            self.scan_button.configure(state="normal")
            if hasattr(self, "cancel_scan_button"):
                self.cancel_scan_button.configure(state="disabled")
            if hasattr(self, "scan_progress"):
                self.scan_progress.stop()
            messagebox.showerror("Could not start folder scan", str(error), parent=self.root)
            return
        _schedule_owned_callback(self.root, 100, self._poll_scan_result)

    def cancel_scan(self) -> None:
        if not self._scan_active:
            return
        self._scan_cancel_event.set()
        if hasattr(self, "cancel_scan_button"):
            self.cancel_scan_button.configure(state="disabled")
        text = (
            "Canceling database integration… the SQLite transaction will roll back."
            if getattr(self, "_scan_phase", "") == "integrating"
            else "Canceling scan… The current file operation will finish first."
        )
        self.status.set(text)
        dialog = getattr(self, "_scan_progress_dialog", None)
        if dialog is not None and dialog.winfo_exists():
            dialog.status_label.configure(text=text)

    def _scan_folder_worker(self, folder: str, game: str) -> None:
        def progress(processed: int) -> None:
            try:
                self._scan_progress.put_nowait(processed)
            except queue.Full:
                pass

        spool = None
        scan_cache_reader = None
        folder_suggestions: Counter[tuple[str, str]] = Counter()
        suggestion_labels: dict[tuple[str, str], str] = {}
        known_folder_names = {
            normalize_folder_component(rule["name"])
            for rule in getattr(self, "_scan_folder_rules", ())
        }
        try:
            if getattr(self, "_scan_use_sqlite", False):
                if (
                    not getattr(self, "_scan_force_rescan", False)
                    and getattr(self, "_scan_cache_filename", None)
                ):
                    try:
                        scan_cache_reader = SQLiteCatalog.open_reader(
                            self._scan_cache_filename
                        )
                    except (OSError, sqlite3.Error):
                        scan_cache_reader = None
                spool = tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
                skipped = [0]
                skipped_reasons: Counter[str] = Counter()
                for entry in TextureCatalog.scan_entries(
                    folder, game,
                    include_replacements=getattr(self, "_scan_include_replacements", False),
                    title_suggestions=getattr(self, "_scan_title_suggestions", {}),
                    dumps_only=getattr(self, "_scan_dumps_only", False),
                    progress_callback=progress,
                    cancel_event=self._scan_cancel_event, skipped=skipped,
                    folder_rules=getattr(self, "_scan_folder_rules", ()),
                    scan_cache_lookup=(
                        scan_cache_reader.scan_cache_entry
                        if scan_cache_reader is not None else None
                    ),
                    force_rescan=getattr(self, "_scan_force_rescan", False),
                    skipped_reasons=skipped_reasons,
                ):
                    for suggestion in suggest_folder_classifications(
                        [entry.get("folder", "")],
                        known_folder_names=known_folder_names,
                    ):
                        key = (str(suggestion["name"]).casefold(),
                               str(suggestion["source_kind"]))
                        if key in folder_suggestions or len(folder_suggestions) < 100:
                            folder_suggestions[key] += 1
                            suggestion_labels.setdefault(key, str(suggestion["name"]))
                    spool.write(json.dumps(entry, ensure_ascii=False) + "\n")
                spool.seek(0)
                self._scan_folder_suggestions = [
                    {
                        "name": suggestion_labels[key],
                        "source_kind": key[1],
                        "count": count,
                    }
                    for key, count in folder_suggestions.most_common()
                ]
                self._scan_skipped_reasons = skipped_reasons
                self._scan_results.put((spool, skipped[0], None))
                return
            scanned = TextureCatalog()
            skipped_reasons = Counter()
            _, skipped = scanned.scan(
                folder, game, include_replacements=getattr(self, "_scan_include_replacements", False),
                title_suggestions=getattr(self, "_scan_title_suggestions", {}),
                dumps_only=getattr(self, "_scan_dumps_only", False),
                progress_callback=progress,
                cancel_event=self._scan_cancel_event,
                folder_rules=getattr(self, "_scan_folder_rules", ()),
                skipped_reasons=skipped_reasons,
            )
            self._scan_skipped_reasons = skipped_reasons
            self._scan_folder_suggestions = suggest_folder_classifications(
                [entry.get("folder", "") for entry in scanned.textures],
                getattr(self, "_scan_folder_rules", ()),
            )
        except Exception as error:
            self._scan_skipped_reasons = Counter()
            if spool is not None:
                spool.close()
            self._scan_results.put((None, 0, error))
            return
        finally:
            if scan_cache_reader is not None:
                scan_cache_reader.close()
        self._scan_results.put((scanned, skipped, None))

    def _show_scan_integration_progress(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("Integrating scanned textures")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        status_label = ttk.Label(
            frame, text="Preparing SQLite integration…", wraplength=440, justify="left"
        )
        status_label.pack(fill="x", pady=(0, 12))
        cancel = ttk.Button(frame, text="Cancel integration", command=self.cancel_scan)
        cancel.pack(anchor="e")
        dialog.status_label = status_label
        dialog.protocol("WM_DELETE_WINDOW", self.cancel_scan)
        self._scan_progress_dialog = dialog
        try:
            dialog.grab_set()
        except tk.TclError:
            pass

    def _close_scan_progress_dialog(self) -> None:
        dialog = getattr(self, "_scan_progress_dialog", None)
        self._scan_progress_dialog = None
        if dialog is not None:
            try:
                dialog.grab_release()
                dialog.destroy()
            except tk.TclError:
                pass

    def _start_scan_integration(
        self, spool: Any, skipped: int, *, quiet: bool = False,
    ) -> None:
        database = self._active_sqlite_catalog()
        self._scan_phase = "integrating"
        if database is None:
            spool.close()
            self._scan_integration_results.put(
                (None, skipped, ValueError("The SQLite working catalog is unavailable."), None)
            )
            return
        descriptor, review_path = tempfile.mkstemp(
            prefix="ps2tdb-scan-review-", suffix=".sqlite"
        )
        os.close(descriptor)
        if not quiet:
            self._show_scan_integration_progress()
        worker = threading.Thread(
            target=self._scan_integration_worker,
            args=(spool, skipped, database.filename, review_path),
            name="texture-scan-integration",
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError as error:
            spool.close()
            self._remove_scan_review_database(review_path)
            self._scan_integration_results.put((None, skipped, error, None))

    @staticmethod
    def _remove_scan_review_database(filename: str) -> None:
        for path in (filename, filename + "-wal", filename + "-shm"):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _scan_integration_worker(
        self, spool: Any, skipped: int, database_filename: str, review_filename: str
    ) -> None:
        review_connection = None
        try:
            review_connection = sqlite3.connect(review_filename)
            review_connection.execute(
                """CREATE TABLE review_items(
                       record_number INTEGER PRIMARY KEY,
                       action TEXT NOT NULL,
                       reason TEXT NOT NULL,
                       texture_id TEXT NOT NULL DEFAULT '',
                       file_name TEXT NOT NULL DEFAULT '',
                       game_serial TEXT NOT NULL DEFAULT '',
                       pcsx2_identifier TEXT NOT NULL DEFAULT '',
                       search_text TEXT NOT NULL,
                       record_json TEXT NOT NULL,
                       evidence_json TEXT NOT NULL
                   )"""
            )
            review_connection.execute(
                "CREATE INDEX review_items_action_idx ON review_items(action,record_number)"
            )
            review_connection.commit()
            spool.seek(0)

            def save_review(decision: Any, record: dict[str, Any], evidence: list[dict[str, Any]]) -> None:
                file_name = str(record.get("file_name") or "")
                game_serial = str(record.get("game_serial") or "")
                identifier = str(record.get("pcsx2_identifier") or "")
                search_text = " ".join((
                    file_name, game_serial, identifier, str(record.get("path") or ""),
                    decision.reason, decision.action,
                )).casefold()
                review_connection.execute(
                    """INSERT INTO review_items(
                           record_number,action,reason,texture_id,file_name,game_serial,
                           pcsx2_identifier,search_text,record_json,evidence_json
                       ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        decision.record_number, decision.action, decision.reason,
                        decision.texture_id or "", file_name, game_serial, identifier,
                        search_text, json.dumps(record, ensure_ascii=False),
                        json.dumps(evidence, ensure_ascii=False),
                    ),
                )

            def progress(result: Any) -> None:
                values = (
                    result.total_scanned, result.recognized, result.linked,
                    result.ambiguous, result.imported,
                )
                try:
                    self._scan_integration_progress.put_nowait(values)
                except queue.Full:
                    try:
                        self._scan_integration_progress.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self._scan_integration_progress.put_nowait(values)
                    except queue.Full:
                        pass

            with SQLiteCatalog(database_filename) as worker_catalog:
                result = worker_catalog.integrate_scanned_records(
                    (json.loads(line) for line in spool),
                    cancel_check=self._scan_cancel_event,
                    progress_callback=progress,
                    review_callback=save_review,
                    before_commit_callback=review_connection.commit,
                )
            review_connection.close()
            review_connection = None
            self._scan_integration_results.put((result, skipped, None, review_filename))
        except Exception as error:
            if review_connection is not None:
                review_connection.close()
            self._remove_scan_review_database(review_filename)
            self._scan_integration_results.put((None, skipped, error, None))
        finally:
            spool.close()

    def _finish_scan_controls(self) -> None:
        self._scan_phase = ""
        self._scan_active = False
        self._close_scan_progress_dialog()
        if hasattr(self, "scan_progress"):
            self.scan_progress.stop()
        if hasattr(self, "cancel_scan_button"):
            self.cancel_scan_button.configure(state="disabled")
        if hasattr(self, "scan_button"):
            self.scan_button.configure(state="normal")

    def _maybe_start_automatic_fingerprinting(self) -> None:
        if not getattr(self, "_workspace_preferences", {}).get(
            "fingerprint_auto_after_scan", False,
        ) or self._active_sqlite_catalog() is None:
            return
        current = getattr(self, "_fingerprint_generation_dialog", None)
        if current is not None:
            try:
                if current.winfo_exists():
                    return
            except tk.TclError:
                pass
        _schedule_owned_callback(
            self.root, 1200,
            lambda: self.generate_missing_fingerprints(automatic=True),
        )

    def _complete_scan_integration(
        self, result: Any, skipped: int, review_filename: str | None, *, quiet: bool = False,
    ) -> None:
        database = self._active_sqlite_catalog()
        if database is None:
            self._remove_scan_review_database(review_filename or "")
            return
        if result.undo_token:
            self._sqlite_undo_history.append((
                "recognition scan", "", {"token": result.undo_token}, {},
            ))
            for action in self._sqlite_redo_history:
                self._discard_sqlite_history_action(database, action)
            self._sqlite_redo_history.clear()
            while len(self._sqlite_undo_history) > 50:
                self._discard_sqlite_history_action(database, self._sqlite_undo_history.pop(0))
            self._sqlite_dirty = True
        self.refresh()
        skipped_summary = _scan_skip_summary(
            getattr(self, "_scan_skipped_reasons", None), result.skipped,
        )
        self.status.set(
            f"Scan complete · scanned {result.total_scanned}; matched {result.recognized}; "
            f"linked {result.linked}; ambiguous {result.ambiguous}; "
            f"undocumented {result.imported}; skipped {result.skipped + skipped} "
            f"({skipped_summary})."
        )
        if not quiet:
            messagebox.showinfo(
                "Scan complete",
                f"Scanned {result.total_scanned}; matched {result.recognized}; "
                f"linked {result.linked}; ambiguous {result.ambiguous}; "
                f"undocumented {result.imported}; conflicting {result.conflicts}; "
                f"skipped {result.skipped + skipped} ({skipped_summary}); local versions added "
                f"{result.versions_added}.\n\n"
                "Uncertain matches were not accepted automatically. Existing catalog metadata "
                "and available local files were preserved.",
                parent=self.root,
            )
        if review_filename and result.total_scanned:
            if quiet:
                self._monitor_pending_reviews.append(review_filename)
                if self._monitor_pending_review is None:
                    self._monitor_pending_review = review_filename
            else:
                self._show_scan_review_dialog(review_filename)
        if not quiet:
            _schedule_owned_callback(
                self.root, 500, self._review_folder_classification_suggestions
            )
            self._maybe_start_automatic_fingerprinting()
        if quiet and self._monitor_import_batch:
            self._monitor_counts["recognized"] += result.recognized
            self._monitor_counts["undocumented"] += result.imported
            self._monitor_counts["ambiguous"] += result.ambiguous
            event = self._monitor_import_batch[-1]
            self._monitor_activity.append((
                event,
                f"Matched {result.recognized}; new/review {result.imported}; "
                f"ambiguous {result.ambiguous}; versions {result.versions_added}",
            ))
            self._monitor_import_batch = None
            workspace = self._monitor_workspace or {}
            auto_fingerprint = workspace.get("auto_fingerprint")
            if auto_fingerprint is not None and auto_fingerprint.get():
                try:
                    limit = max(1, min(100, int(workspace["fingerprint_limit"].get())))
                except (KeyError, TypeError, ValueError):
                    limit = 20
                texture_ids = list(dict.fromkeys(
                    decision.texture_id for decision in result.decisions
                    if decision.action in ("recognized", "imported")
                    and decision.texture_id
                ))[:limit]
                if texture_ids:
                    self._start_monitor_fingerprint(database.filename, texture_ids)

    def _start_monitor_fingerprint(
        self, database_filename: str | Path, texture_ids: list[str],
    ) -> None:
        if self._monitor_fingerprint_active:
            return
        self._monitor_fingerprint_active = True
        self._monitor_fingerprint_cancel.clear()

        def progress(processed: int, fingerprinted: int, skipped: int) -> None:
            values = (processed, fingerprinted, skipped)
            try:
                self._monitor_fingerprint_progress.put_nowait(values)
            except queue.Full:
                try:
                    self._monitor_fingerprint_progress.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._monitor_fingerprint_progress.put_nowait(values)
                except queue.Full:
                    pass

        def worker() -> None:
            try:
                with SQLiteCatalog(database_filename) as worker_catalog:
                    result = worker_catalog.generate_missing_fingerprints(
                        texture_ids=texture_ids, batch_size=10,
                        cancel_check=self._monitor_fingerprint_cancel,
                        progress=progress,
                    )
                self._monitor_fingerprint_result.put((result, None))
            except Exception as error:
                self._monitor_fingerprint_result.put((None, error))

        threading.Thread(
            target=worker, name="pcsx2-monitor-fingerprints", daemon=True,
        ).start()
        self._schedule_monitor_poll()

    def _poll_scan_result(self) -> None:
        if getattr(self, "_scan_phase", "") == "integrating":
            progress = None
            while True:
                try:
                    progress = self._scan_integration_progress.get_nowait()
                except queue.Empty:
                    break
            if progress is not None and not self._scan_cancel_event.is_set():
                scanned, matched, linked, ambiguous, undocumented = progress
                text = (
                    f"Integrating… scanned {scanned}; matched {matched}; linked {linked}; "
                    f"ambiguous {ambiguous}; undocumented {undocumented}."
                )
                self.status.set(text)
                if self._scan_progress_dialog is not None:
                    self._scan_progress_dialog.status_label.configure(text=text)
            try:
                result, skipped, error, review_filename = (
                    self._scan_integration_results.get_nowait()
                )
            except queue.Empty:
                _schedule_owned_callback(self.root, 100, self._poll_scan_result)
                return
            self._finish_scan_controls()
            if error is not None:
                if isinstance(error, InterruptedError):
                    self.status.set("Scan canceled. SQLite changes were rolled back.")
                    if self._monitor_import_batch:
                        self._monitor_activity.append((
                            self._monitor_import_batch[-1], "Canceled; database changes rolled back",
                        ))
                        self._monitor_import_batch = None
                    return
                self.status.set(f"Could not add scan results: {error}")
                monitor_batch = bool(self._monitor_import_batch)
                if monitor_batch:
                    self._monitor_activity.append((
                        self._monitor_import_batch[-1], f"Recognition failed: {error}",
                    ))
                    self._monitor_import_batch = None
                if not monitor_batch:
                    messagebox.showerror("Could not add scan results", str(error), parent=self.root)
                return
            self._complete_scan_integration(
                result, skipped, review_filename,
                quiet=bool(self._monitor_import_batch),
            )
            return

        processed = 0
        while True:
            try:
                processed = self._scan_progress.get_nowait()
            except queue.Empty:
                break
        if processed and not self._scan_cancel_event.is_set():
            self.status.set(f"Scanning… processed {processed} supported files.")
        try:
            scanned, skipped, error = self._scan_results.get_nowait()
        except queue.Empty:
            if self._scan_active:
                _schedule_owned_callback(self.root, 100, self._poll_scan_result)
            return
        if self._scan_cancel_event.is_set():
            if scanned is not None and not isinstance(scanned, TextureCatalog):
                scanned.close()
            self._finish_scan_controls()
            self.status.set("Scan canceled. No scan results were added to the database.")
            return
        if error is not None:
            self._finish_scan_controls()
            self.status.set(f"Could not scan folder: {error}")
            messagebox.showerror("Could not scan folder", str(error), parent=self.root)
            return
        if not self._confirm_detail_draft():
            if scanned is not None and not isinstance(scanned, TextureCatalog):
                scanned.close()
            self._finish_scan_controls()
            self.status.set("Scan results discarded; texture detail edits were left unchanged.")
            return
        assert scanned is not None
        database = self._active_sqlite_catalog()
        if database is not None and not isinstance(scanned, TextureCatalog):
            self._start_scan_integration(scanned, skipped)
            _schedule_owned_callback(self.root, 100, self._poll_scan_result)
            return
        self._finish_scan_controls()
        if database is not None:
            existing_folders = {
                row["name"] for row in database.connection.execute("SELECT name FROM folders")
            }
            new_folders = [folder for folder in scanned.folders if folder not in existing_folders]
            new_records = []
            merged = 0
            for entry in scanned.textures:
                if database.find_duplicate(entry) is None:
                    new_records.append(entry)
                else:
                    merged += 1
            try:
                added = database.import_records(new_records, folders=scanned.folders)
            except (OSError, ValueError, sqlite3.Error) as error:
                self.status.set(f"Could not add scan results: {error}")
                messagebox.showerror("Could not add scan results", str(error), parent=self.root)
                return
            if new_records or new_folders:
                self._push_simple_sqlite_action((
                    "folder scan", "", {
                        "ids": [str(entry["id"]) for entry in new_records],
                        "folders": new_folders,
                    }, {},
                ))
            self.refresh()
            skipped_summary = _scan_skip_summary(
                getattr(self, "_scan_skipped_reasons", None),
            )
            messagebox.showinfo(
                "Scan complete",
                f"Added {added} new textures; {merged} matching records were already present; "
                f"skipped {skipped} ({skipped_summary}).",
                parent=self.root,
            )
            self._review_folder_classification_suggestions()
            self._maybe_start_automatic_fingerprinting()
            return
        before = self._catalog_snapshot()
        added = 0
        merged = 0
        for folder in scanned.folders:
            self.catalog.add_folder(folder)
        for entry in scanned.textures:
            _, was_added = self.catalog.add(entry)
            added += int(was_added)
            merged += int(not was_added)
        self._record_undo("folder scan", before)
        self.refresh()
        skipped_summary = _scan_skip_summary(
            getattr(self, "_scan_skipped_reasons", None),
        )
        messagebox.showinfo(
            "Scan complete",
            f"Added {added} new textures; updated {merged} matching records; "
            f"skipped {skipped} ({skipped_summary}).",
            parent=self.root,
        )
        self._review_folder_classification_suggestions()
        self._maybe_start_automatic_fingerprinting()

    def _review_folder_classification_suggestions(self) -> None:
        suggestions = getattr(self, "_scan_folder_suggestions", ())
        if not suggestions:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Review folder classification suggestions")
        dialog.transient(self.root)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(
            frame,
            text=(
                "Folder names containing dump or replacement terms may indicate a source type. "
                "Review selections before saving; accepted rules apply to future scans."
            ),
            wraplength=560,
        ).pack(fill="x", pady=(0, 8))
        table = ttk.Treeview(
            frame, columns=("name", "kind", "count"), show="headings",
            selectmode="extended", height=min(12, max(4, len(suggestions))),
        )
        table.heading("name", text="Folder name")
        table.heading("kind", text="Suggested type")
        table.heading("count", text="Scanned paths")
        table.column("name", width=280)
        table.column("kind", width=140, anchor="center")
        table.column("count", width=100, anchor="center")
        table.pack(fill="both", expand=True)
        self._bind_copy_menu(table)
        for index, suggestion in enumerate(suggestions):
            table.insert(
                "", "end", iid=str(index),
                values=(
                    suggestion["name"], str(suggestion["source_kind"]).title(),
                    suggestion["count"],
                ),
            )

        def accept_selected() -> None:
            additions = []
            existing = {
                normalize_folder_component(rule["name"])
                for rule in self._folder_classification_rules
            }
            for item in table.selection():
                suggestion = suggestions[int(item)]
                name = str(suggestion["name"])
                normalized = normalize_folder_component(name)
                if normalized in existing:
                    continue
                existing.add(normalized)
                additions.append({
                    "name": name,
                    "source_kind": str(suggestion["source_kind"]),
                })
            if len(self._folder_classification_rules) + len(additions) > 100:
                messagebox.showerror(
                    "Folder rule limit",
                    "Remove existing rules before accepting these suggestions.",
                    parent=dialog,
                )
                return
            self._folder_classification_rules.extend(additions)
            self._save_workspace_preferences()
            self.status.set(
                f"Saved {len(additions)} reviewed folder classification rule(s) for future scans."
            )
            dialog.destroy()

        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(
            actions, text="Accept selected", command=accept_selected,
        ).pack(side="left")
        ttk.Button(actions, text="Dismiss", command=dialog.destroy).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        try:
            dialog.grab_set()
        except tk.TclError:
            pass

    def _show_scan_review_dialog(self, filename: str) -> None:
        connection = sqlite3.connect(filename)
        connection.row_factory = sqlite3.Row
        self._scan_review_filename = filename
        dialog = tk.Toplevel(self.root)
        dialog.title("Scan recognition review")
        dialog.geometry("1050x650")
        dialog.transient(self.root)
        container = ttk.Frame(dialog, padding=10)
        container.pack(fill="both", expand=True)
        top = ttk.Frame(container)
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="Search review results:").pack(side="left")
        search_var = tk.StringVar()
        search = ttk.Entry(top, textvariable=search_var)
        search.pack(side="left", fill="x", expand=True, padx=8)
        self._bind_copy_menu(search, editable=True)
        self._attach_tooltip(
            search, "Search every scanned record by filename, serial, identifier, path, or decision."
        )
        columns = (
            "action", "game_serial", "identifier", "source", "location",
            "filename", "reason",
        )
        table = ttk.Treeview(
            container, columns=columns, show="headings", selectmode="extended", height=12,
        )
        for column, title, width in (
            ("action", "Decision", 110),
            ("game_serial", "Game serial", 100),
            ("identifier", "PCSX2 identifier evidence", 190),
            ("source", "Source kind", 100),
            ("location", "Folder state evidence", 190),
            ("filename", "Local file", 180),
            ("reason", "Recognition evidence", 360),
        ):
            table.heading(column, text=title)
            table.column(column, width=width, minwidth=80, stretch=column == "reason")
        ttk.Label(
            container,
            text="Folder states are exact-name evidence only; unspecified or conflicting "
                 "signals require human review and never change a texture's target identity.",
            wraplength=1000, justify="left",
        ).pack(fill="x", pady=(0, 5))
        horizontal = ttk.Scrollbar(container, orient="horizontal", command=table.xview)
        table.configure(xscrollcommand=horizontal.set)
        horizontal.pack(fill="x")
        table.pack(fill="both", expand=True)
        self._bind_copy_menu(table)

        pager = ttk.Frame(container)
        pager.pack(fill="x", pady=(6, 8))
        page_state = {"page": 0, "total": 0, "page_size": 50}
        page_label = ttk.Label(pager, anchor="center")
        previous = ttk.Button(pager, text="← Previous")
        next_button = ttk.Button(pager, text="Next →")
        previous.pack(side="left")
        page_label.pack(side="left", fill="x", expand=True)
        next_button.pack(side="right")

        decision_details = ttk.LabelFrame(container, text="Record and candidate evidence", padding=8)
        decision_details.pack(fill="both", expand=True, pady=(0, 8))
        details = tk.Text(decision_details, height=8, wrap="word", state="disabled")
        details.pack(fill="both", expand=True)
        self._bind_copy_menu(details)
        candidate_row = ttk.Frame(container)
        candidate_row.pack(fill="x")
        ttk.Label(candidate_row, text="Reviewed target:").pack(side="left")
        candidate_var = tk.StringVar()
        candidate_picker = ttk.Combobox(
            candidate_row, textvariable=candidate_var, state="readonly", width=70,
        )
        candidate_picker.pack(side="left", fill="x", expand=True, padx=8)
        candidate_ids: dict[str, str] = {}
        self._bind_copy_menu(candidate_picker)
        attach = ttk.Button(candidate_row, text="Attach selected file(s) to target")
        attach.pack(side="right")
        self._attach_tooltip(
            attach,
            "Explicitly link selected scan files only when the chosen target is a candidate "
            "for each selected row. Existing metadata is not replaced.",
        )

        current_rows: dict[str, sqlite3.Row] = {}

        def display_page() -> None:
            query = search_var.get().strip().casefold()
            where = " WHERE search_text LIKE ?" if query else ""
            parameters: tuple[Any, ...] = (f"%{query}%",) if query else ()
            page_state["total"] = connection.execute(
                "SELECT COUNT(*) FROM review_items" + where, parameters
            ).fetchone()[0]
            max_page = max(
                0, (page_state["total"] - 1) // page_state["page_size"]
            )
            page_state["page"] = min(page_state["page"], max_page)
            rows = connection.execute(
                """SELECT * FROM review_items""" + where
                + " ORDER BY record_number LIMIT ? OFFSET ?",
                (*parameters, page_state["page_size"],
                 page_state["page"] * page_state["page_size"]),
            ).fetchall()
            for item in table.get_children():
                table.delete(item)
            current_rows.clear()
            for row in rows:
                row_key = str(row["record_number"])
                current_rows[row_key] = row
                record = json.loads(row["record_json"])
                identifier_evidence = (
                    "explicit: " if record.get("pcsx2_identifier_explicit")
                    else "filename-derived: "
                ) + str(record.get("pcsx2_identifier") or "unknown")
                location = classify_folder_location(
                    local_file_parent(str(record.get("path") or "")),
                    source_kind=record.get("source_kind"),
                )
                location_evidence = " · ".join(
                    item for item in (
                        location["dump_organization"]
                        if location["dump_organization"] != "unspecified" else "",
                        location["replacement_location"]
                        if location["replacement_location"] != "unspecified" else "",
                    ) if item
                ) or "unspecified"
                table.insert(
                    "", "end", iid=row_key,
                    values=(
                        row["action"], row["game_serial"], identifier_evidence,
                        record.get("source_kind") or "Unknown", location_evidence,
                        row["file_name"], row["reason"],
                    ),
                )
            page_count = max(1, max_page + 1)
            page_label.configure(
                text=f"{page_state['total']} records · page {page_state['page'] + 1} of {page_count}"
            )
            previous.configure(
                command=lambda: change_page(-1),
                state="normal" if page_state["page"] else "disabled",
            )
            next_button.configure(
                command=lambda: change_page(1),
                state="normal" if page_state["page"] < max_page else "disabled",
            )
            update_candidate_choices()

        def change_page(amount: int) -> None:
            page_state["page"] = max(0, page_state["page"] + amount)
            display_page()

        def selected_rows() -> list[sqlite3.Row]:
            return [
                current_rows[key] for key in table.selection() if key in current_rows
            ]

        def update_candidate_choices(_event: Any = None) -> None:
            rows = selected_rows()
            candidate_ids.clear()
            choices = []
            if rows:
                evidence = json.loads(rows[0]["evidence_json"])
                for candidate in evidence:
                    label = (
                        f"{candidate['texture_id']} · {candidate['game']} "
                        f"({candidate['game_serial']} {candidate['region']} "
                        f"{candidate['revision']}; {candidate['release_status']})"
                    )
                    candidate_ids[label] = candidate["texture_id"]
                    choices.append(label)
            candidate_picker.configure(values=choices)
            candidate_var.set(choices[0] if choices else "")
            attach.configure(state="normal" if choices else "disabled")

        def show_selection(_event: Any = None) -> None:
            rows = selected_rows()
            update_candidate_choices()
            if not rows:
                return
            row = rows[0]
            record = json.loads(row["record_json"])
            evidence = json.loads(row["evidence_json"])
            folder_location = classify_folder_location(
                local_file_parent(str(record.get("path") or "")),
                source_kind=record.get("source_kind"),
            )
            folder_status = ", ".join(
                value for value in (
                    folder_location["dump_organization"]
                    if folder_location["dump_organization"] != "unspecified" else "",
                    folder_location["replacement_location"]
                    if folder_location["replacement_location"] != "unspecified" else "",
                ) if value
            ) or "unspecified"
            text = [
                f"Decision: {row['action']}",
                f"Reason: {row['reason']}",
                f"Local file: {record.get('path', '')}",
                f"Game: {record.get('game', '')} [{record.get('game_serial', '')}]",
                f"Replacement target: {record.get('pcsx2_identifier', '')} / "
                f"{record.get('file_name', '')}",
                "Identifier evidence: "
                + ("explicitly supplied" if record.get("pcsx2_identifier_explicit")
                   else "inferred from the filename"),
                f"Source kind: {record.get('source_kind') or 'unknown'}",
                f"Folder location evidence: {folder_status}",
                f"File SHA-256: {record.get('file_sha256', '')}",
                f"Decoded image hash: {record.get('decoded_pixel_hash', '')}",
                f"Dimensions / format: {record.get('width')} × {record.get('height')} "
                f"{record.get('image_format', '')}",
                "Release evidence: "
                f"CRC {record.get('executable_crc', '')}; region {record.get('region', '')}; "
                f"revision {record.get('revision', '')}",
                "Candidate records:",
            ]
            text.extend(
                f"  {item['texture_id']} · {item['game']} [{item['game_serial']}], "
                f"CRC {item['executable_crc']}, {item['region']} {item['revision']} "
                f"({item['release_status']})"
                for item in evidence
            )
            if not evidence:
                text.append("  No automatic candidate; do not infer identity from hash alone.")
            details.configure(state="normal")
            details.delete("1.0", "end")
            details.insert("1.0", "\n".join(text))
            details.configure(state="disabled")

        def attach_selected() -> None:
            rows = selected_rows()
            target_id = candidate_ids.get(candidate_var.get())
            if not rows or not target_id:
                return
            associations = []
            skipped_rows = 0
            for row in rows:
                evidence = json.loads(row["evidence_json"])
                if target_id not in {item["texture_id"] for item in evidence}:
                    skipped_rows += 1
                    continue
                associations.append((target_id, json.loads(row["record_json"])))
            if not associations:
                messagebox.showwarning(
                    "No compatible decisions",
                    "The selected target is not a candidate for the selected records.",
                    parent=dialog,
                )
                return
            token = self.sqlite_catalog.create_catalog_undo_capture()
            try:
                linked = self.sqlite_catalog.attach_file_versions(associations)
            except (OSError, ValueError, sqlite3.Error) as error:
                self.sqlite_catalog.discard_catalog_undo_capture(token)
                messagebox.showerror("Could not link local files", str(error), parent=dialog)
                return
            if linked:
                self._push_sqlite_catalog_capture("Link reviewed local files", token)
                self.refresh()
            else:
                self.sqlite_catalog.discard_catalog_undo_capture(token)
            for row in rows:
                if target_id in {
                    item["texture_id"] for item in json.loads(row["evidence_json"])
                }:
                    connection.execute(
                        "UPDATE review_items SET action='manually_linked' WHERE record_number=?",
                        (row["record_number"],),
                    )
            connection.commit()
            display_page()
            messagebox.showinfo(
                "Review decisions applied",
                f"Attached {linked} new local file version(s); "
                f"{skipped_rows} selected record(s) were incompatible.",
                parent=dialog,
            )

        attach.configure(command=attach_selected)
        table.bind("<<TreeviewSelect>>", show_selection)
        _trace_owned_variable(dialog, search_var, "write", lambda *_args: reset_search_page())

        def reset_search_page() -> None:
            page_state["page"] = 0
            display_page()

        def close_review() -> None:
            try:
                connection.close()
            finally:
                self._remove_scan_review_database(filename)
                self._scan_review_filename = None
                dialog.destroy()

        dialog.protocol("WM_DELETE_WINDOW", close_review)
        display_page()
        if table.get_children():
            first = table.get_children()[0]
            table.selection_set(first)
            show_selection()
        search.focus_set()

    def _available_inspection_versions(self) -> tuple[SQLiteCatalog, str, list[dict[str, Any]]] | None:
        database = self._active_sqlite_catalog()
        texture_id = self._detail_id
        if database is None or texture_id is None:
            messagebox.showinfo(
                "SQLite catalog required",
                "Image inspection requires an open SQLite catalog and selected texture.",
                parent=self.root,
            )
            return None
        versions = [item for item in database.file_versions(texture_id) if item["available"]]
        versions.sort(key=lambda item: (
            not item["is_preferred"],
            {"original": 0, "replacement": 1, "unknown": 2}.get(item["classification"], 3),
            item["local_path"].casefold(),
        ))
        if not versions:
            messagebox.showinfo(
                "No local image versions",
                "No available local image versions are linked to this texture.",
                parent=self.root,
            )
            return None
        return database, texture_id, versions

    def show_texture_inspector(self) -> None:
        if not self._confirm_detail_draft():
            return
        available = self._available_inspection_versions()
        if available is None:
            return
        database, texture_id, versions = available
        TextureInspectorWindow(
            self.root,
            versions,
            on_annotate=lambda version: self._show_atlas_annotations(
                database, texture_id, version,
            ),
        )

    def show_atlas_annotations(self) -> None:
        if not self._confirm_detail_draft():
            return
        available = self._available_inspection_versions()
        if available is None:
            return
        database, texture_id, versions = available
        version = next((item for item in versions if item["is_preferred"]), versions[0])
        self._show_atlas_annotations(database, texture_id, version)

    def _show_atlas_annotations(
        self,
        database: SQLiteCatalog,
        texture_id: str,
        version: dict[str, Any],
        *,
        highlight_region_id: str | None = None,
    ) -> None:
        matches = database.search_atlas_regions(
            self.search_var.get(), texture_id=texture_id, limit=1,
        )
        highlight = highlight_region_id or (matches[0]["id"] if matches else None)
        AtlasAnnotationWindow(
            self.root,
            database,
            texture_id,
            version,
            on_change=self._push_atlas_region_change,
            highlight_region_id=highlight,
            on_navigate_region=lambda result: self._navigate_atlas_region(
                database, result,
            ),
        )

    def _navigate_atlas_region(
        self, database: SQLiteCatalog, result: dict[str, Any],
    ) -> None:
        versions = [
            item for item in database.file_versions(result["texture_id"])
            if item["available"]
        ]
        version = next(
            (item for item in versions if item["id"] == result.get("version_id")),
            next((item for item in versions if item["is_preferred"]), None),
        )
        if version is None:
            messagebox.showinfo(
                "Local reference unavailable",
                "This matching region has no available local image version to open.",
                parent=self.root,
            )
            return
        self._show_atlas_annotations(
            database, result["texture_id"], version,
            highlight_region_id=result["region_id"],
        )

    def _push_atlas_region_change(
        self,
        region_id: str,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
    ) -> None:
        database = self._active_sqlite_catalog()
        if database is None or before == after:
            return
        self._sqlite_undo_history.append(
            ("atlas region", "Atlas region", {"region_id": region_id, "state": before},
             {"state": after})
        )
        for action in self._sqlite_redo_history:
            self._discard_sqlite_history_action(database, action)
        self._sqlite_redo_history.clear()
        while len(self._sqlite_undo_history) > 50:
            self._discard_sqlite_history_action(database, self._sqlite_undo_history.pop(0))
        self._sqlite_dirty = True

    def show_local_file_versions(self) -> None:
        if not self._confirm_detail_draft():
            return
        database = self._active_sqlite_catalog()
        texture_id = self._detail_id
        if database is None or texture_id is None:
            return
        versions = database.file_versions(texture_id)
        if not versions:
            messagebox.showinfo(
                "No local versions",
                "No locally linked file versions are available for this texture.",
                parent=self.root,
            )
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Local texture versions")
        dialog.transient(self.root)
        dialog.geometry("760x340")
        container = ttk.Frame(dialog, padding=10)
        container.pack(fill="both", expand=True)
        table = ttk.Treeview(
            container,
            columns=("preferred", "availability", "classification", "size", "format", "sha256", "path"),
            show="headings",
            height=9,
        )
        for column, title, width in (
            ("preferred", "Preview", 70), ("availability", "Status", 85),
            ("classification", "Version", 90), ("size", "Dimensions", 100),
            ("format", "Format", 70), ("sha256", "File SHA-256", 160),
            ("path", "Local file", 300),
        ):
            table.heading(column, text=title)
            table.column(column, width=width, minwidth=60, stretch=column == "path")
        table.pack(fill="both", expand=True)
        self._bind_copy_menu(table)
        version_ids: dict[str, str] = {}
        for version in versions:
            item_id = version["id"]
            version_ids[item_id] = item_id
            table.insert(
                "", "end", iid=item_id,
                values=(
                    "Preferred" if version["is_preferred"] else "",
                    "Available" if version["available"] else "Unavailable",
                    version["classification"],
                    f"{version['width'] or '?'} × {version['height'] or '?'}",
                    version["image_format"],
                    version["file_sha256"],
                    version["local_path"],
                ),
            )
        ttk.Button(
            container, text="Review versions…",
            command=lambda: FileVersionReviewWindow(self.root, database, texture_id),
        ).pack(anchor="e", pady=(8, 0))

        def choose_preview() -> None:
            selected = table.selection()
            if not selected:
                return
            token = database.create_catalog_undo_capture()
            try:
                database.set_preferred_file_version(texture_id, version_ids[selected[0]])
            except (OSError, ValueError, sqlite3.Error) as error:
                database.discard_catalog_undo_capture(token)
                messagebox.showerror(
                    "Could not select preview", str(error), parent=dialog
                )
                return
            self._push_sqlite_catalog_capture("Select preferred local image", token)
            self.refresh()
            dialog.destroy()

        ttk.Button(
            container, text="Use selected as preview", command=choose_preview
        ).pack(anchor="e", pady=(8, 0))

    def add_file(self) -> None:
        if not self._confirm_detail_draft():
            return
        filename = filedialog.askopenfilename(title="Choose a texture file")
        if not filename:
            return
        serial = extract_serial(str(Path(filename).parent))
        catalog_titles = self._title_suggestions()
        game = simpledialog.askstring(
            "Game name", "Which PS2 game is this texture for?",
            initialvalue=_suggest_game_title(serial, Path(filename).parent, catalog_titles) or "",
            parent=self.root,
        )
        if not game or not game.strip():
            return
        path = Path(filename)
        database = self._active_sqlite_catalog()
        if database is not None:
            try:
                stat = path.stat()
                record = {
                    "game": game.strip(),
                    "path": str(path.resolve()),
                    "file_name": path.name,
                    "game_serial": (
                        extract_serial(game.strip()) or serial
                        or extract_serial(str(path.resolve())) or ""
                    ),
                    "source_kind": classify_folder(
                        path.parent, getattr(self, "_folder_classification_rules", ())
                    ) or "",
                    "description": path.stem.replace("_", " ").replace("-", " "),
                    "file_size": stat.st_size,
                    "sha256": _file_sha256(path),
                    **image_metadata(path),
                }
                duplicate = database.find_duplicate(record)
                if duplicate:
                    messagebox.showinfo(
                        "Already in database",
                        "This texture is already listed for that game.",
                    )
                    return
                database.import_records([record])
                entry = database.find_duplicate(record)
                if entry is None:
                    raise sqlite3.DatabaseError("The added texture could not be retrieved.")
            except (OSError, ValueError, sqlite3.Error) as error:
                messagebox.showerror("Could not read texture", str(error))
                return
            self._push_simple_sqlite_action(
                ("add texture", entry["id"], {}, {})
            )
            self.refresh()
            self.table.selection_set(entry["id"])
            self.on_select()
            return
        before = self._catalog_snapshot()
        try:
            stat = path.stat()
            digest = _file_sha256(path)
            metadata = image_metadata(path)
            entry, added = self.catalog.add({
                "game": game.strip(), "path": str(path.resolve()), "file_name": path.name,
                "game_serial": extract_serial(game.strip()) or serial or extract_serial(str(path.resolve())) or "",
                "source_kind": classify_folder(
                    path.parent, getattr(self, "_folder_classification_rules", ())
                ) or "",
                "description": path.stem.replace("_", " ").replace("-", " "),
                "file_size": stat.st_size, "sha256": digest, **metadata,
            })
        except OSError as error:
            messagebox.showerror("Could not read texture", str(error))
            return
        self._record_undo("add texture", before)
        self.refresh()
        if added:
            self.table.selection_set(entry["id"])
            self.on_select()
        else:
            messagebox.showinfo("Already in database", "This texture is already listed for that game.")

    def create_folder(self) -> None:
        name = simpledialog.askstring(
            "Create subfolder", "Folder name (nest folders with /, e.g. Characters/Player):"
        )
        if not name:
            return
        database = self._active_sqlite_catalog()
        if database is not None:
            token = database.create_catalog_undo_capture()
            try:
                added = database.add_folder(name)
            except ValueError as error:
                database.discard_catalog_undo_capture(token)
                messagebox.showerror("Could not create folder", str(error), parent=self.root)
                return
            if not added:
                database.discard_catalog_undo_capture(token)
                messagebox.showinfo("Folder already exists", "Enter a new folder name.")
                return
            self._push_sqlite_catalog_capture("Create virtual folder", token)
            self.refresh()
            messagebox.showinfo(
                "Folder created",
                f'Created database folder "{name.strip()}". '
                "Assign it to a texture using Database subfolder.",
            )
            return
        before = self._catalog_snapshot()
        if not self.catalog.add_folder(name):
            messagebox.showinfo("Folder already exists", "Enter a new folder name.")
            return
        self._record_undo("create folder", before)
        self.refresh()
        messagebox.showinfo("Folder created", f'Created database folder "{name.strip()}". '
                            "Assign it to a texture using Database subfolder.")


def main() -> None:
    if tk is None:
        raise RuntimeError("Tk support is required to launch the desktop app. Install Python with Tk support.")
    if "--packaged-smoke-test" in sys.argv:
        root = None
        try:
            from packaged_windows_smoke import (
                reject_network_connections, run_packaged_smoke,
            )

            with reject_network_connections():
                root = tk.Tk()
                application = TextureDatabaseApp(root)
                run_packaged_smoke(root, application)
        except BaseException:
            log_path = os.environ.get("PS2TDB_PACKAGED_SMOKE_LOG")
            if log_path:
                with open(log_path, "a", encoding="utf-8") as stream:
                    stream.write(traceback.format_exc())
            if root is not None:
                root.destroy()
            raise SystemExit(1)
        return
    root = tk.Tk()
    application = TextureDatabaseApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

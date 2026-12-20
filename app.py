#!/usr/bin/env python3
"""A small, dependency-free desktop catalog for PlayStation 2 textures."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import queue
import re
import struct
import threading
import uuid
from pathlib import Path
from typing import Any, Iterable

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
except ModuleNotFoundError as error:
    if error.name != "tkinter":
        raise
    tk = ttk = filedialog = messagebox = simpledialog = None


SUPPORTED_EXTENSIONS = {
    ".bmp", ".dds", ".gif", ".jpeg", ".jpg", ".png", ".psd", ".tga",
    ".tif", ".tiff", ".tm2", ".webp", ".tex",
}
UNFILED_LABEL = "(Unfiled)"
PAGE_SIZE_OPTIONS = (25, 50, 100, 250, 500)
DIMENSION_FILTERS = ("All dimensions", "Square", "Landscape", "Portrait", "Unknown")
CSV_FIELDS = (
    "record_type", "id", "game", "path", "file_name", "description", "tags",
    "folder", "width", "height", "alpha", "alpha_behavior", "alpha_notes",
    "file_size", "sha256",
)
ALPHA_BEHAVIOR_OPTIONS = (
    "Unknown / not tested",
    "Transparent pixels disappear",
    "Partial transparency works",
    "Alpha ignored / renders black",
    "Game-specific / other",
    "Conflicting reports",
)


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


def _clean_entry(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Each texture record must be an object.")
    path = str(raw.get("path", "")).strip()
    file_name = str(raw.get("file_name") or Path(path).name).strip()
    tags = raw.get("tags", [])
    if isinstance(tags, str):
        tags = [tag.strip() for tag in re.split(r"[;,]", tags) if tag.strip()]
    elif not isinstance(tags, (list, tuple)):
        raise ValueError("Texture tags must be a string or a list of strings.")
    tags = list(dict.fromkeys(str(tag).strip() for tag in tags if str(tag).strip()))
    entry: dict[str, Any] = {
        "id": str(raw.get("id") or uuid.uuid4()),
        "game": str(raw.get("game") or "Unassigned").strip() or "Unassigned",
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
    game = entry["game"].casefold()
    digest = entry["sha256"]
    if digest:
        return game, "sha256", digest
    return game, "path", os.path.normcase(os.path.normpath(entry["path"])).casefold()


def _combine_metadata(
    current: dict[str, Any], incoming: dict[str, Any], combine_descriptions: bool = True
) -> None:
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

    def _reindex(self) -> None:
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
                _combine_metadata(existing, entry)
        self.textures = unique
        self._index = index

    @classmethod
    def load(cls, filename: str | Path) -> "TextureCatalog":
        path = Path(filename)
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
                    textures.append(row)
        return cls(textures, folders)

    def save(self, filename: str | Path) -> None:
        path = Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix.lower() == ".json":
            data = {
                "schema_version": 1,
                "folders": self.folders,
                "textures": self.textures,
            }
            with path.open("w", encoding="utf-8") as stream:
                json.dump(data, stream, indent=2, ensure_ascii=False)
                stream.write("\n")
            self.mark_saved()
            return

        dialect = csv.excel_tab if path.suffix.lower() == ".txt" else csv.excel
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, dialect=dialect)
            writer.writeheader()
            for folder in self.folders:
                writer.writerow({"record_type": "folder", "folder": folder})
            for entry in self.textures:
                row = dict(entry)
                row["record_type"] = "texture"
                row["tags"] = "; ".join(entry["tags"])
                writer.writerow(row)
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

    def scan(self, root: str | Path, game: str) -> tuple[int, int]:
        root_path = Path(root).expanduser().resolve()
        if not root_path.is_dir():
            raise ValueError(f"Folder does not exist: {root_path}")
        added = skipped = 0
        for path in root_path.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            try:
                stat = path.stat()
                metadata = image_metadata(path)
                folder = path.parent.relative_to(root_path).as_posix()
                entry, was_added = self.add({
                    "game": game,
                    "path": str(path.resolve()),
                    "file_name": path.name,
                    "description": _guess_description(path, root_path),
                    "tags": [],
                    "folder": "" if folder == "." else folder,
                    **metadata,
                    "file_size": stat.st_size,
                    "sha256": _file_sha256(path),
                })
                added += int(was_added)
                skipped += int(not was_added)
            except OSError:
                skipped += 1
        return added, skipped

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
            changed_fields = [
                label for field, label in fields if current[field] != incoming[field]
            ]
            if changed_fields:
                differences.append({
                    "game": incoming["game"],
                    "file_name": incoming["file_name"],
                    "fields": changed_fields,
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
    ) -> list[dict[str, Any]]:
        words = query.casefold().split()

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

        return [
            entry for entry in self.textures
            if (game == "All games" or entry["game"] == game)
            and (folder == "All folders" or
                 (not entry["folder"] if folder == UNFILED_LABEL else entry["folder"] == folder))
            and dimension_matches(entry)
            and all(word in " ".join(
                [entry["game"], entry["file_name"], entry["path"], entry["description"],
                 " ".join(entry["tags"]), entry["folder"], entry["alpha_behavior"],
                 entry["alpha_notes"]]
            ).casefold() for word in words)
        ]

    def for_game(self, game: str) -> "TextureCatalog":
        if not game or game == "All games":
            raise ValueError("Choose a specific game to export.")
        textures = [entry.copy() for entry in self.textures if entry["game"] == game]
        if not textures:
            raise ValueError(f'No textures are cataloged for "{game}".')
        referenced_folders = [entry["folder"] for entry in textures if entry["folder"]]
        folders = [
            folder for folder in self.folders
            if any(parent == folder or parent.startswith(folder + "/") for parent in referenced_folders)
        ]
        return TextureCatalog(textures, folders)


class TextureDatabaseApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("PS2 Texture Database")
        self.root.geometry("1120x700")
        self.root.minsize(860, 520)
        self.catalog = TextureCatalog()
        self.database_path: Path | None = None
        self._detail_id: str | None = None
        self._scan_active = False
        self._scan_results: queue.Queue[tuple[TextureCatalog | None, int, Exception | None]] = queue.Queue()
        self.page_size = 100
        self.current_page = 1
        self._build_ui()
        self.sort_column = "game"
        self.sort_descending = False
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()

    def _build_ui(self) -> None:
        self.root.option_add("*Font", "TkDefaultFont 10")
        menu = tk.Menu(self.root)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="Open database…", command=self.open_database)
        file_menu.add_command(label="Save database", command=self.save_database)
        file_menu.add_command(label="Save database as…", command=self.save_as)
        file_menu.add_separator()
        file_menu.add_command(label="Import and merge database…", command=self.merge_database)
        file_menu.add_command(label="Compare database…", command=self.compare_database)
        file_menu.add_command(label="Export selected game database…", command=self.export_game_database)
        file_menu.add_command(label="Export readable text report…", command=self.export_report)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.close)
        menu.add_cascade(label="File", menu=file_menu)
        self.root.config(menu=menu)

        toolbar = ttk.Frame(self.root, padding=(10, 10, 10, 4))
        toolbar.pack(fill="x")
        self.scan_button = ttk.Button(toolbar, text="Scan folder…", command=self.scan_folder)
        self.scan_button.pack(side="left")
        ttk.Button(toolbar, text="Add texture file…", command=self.add_file).pack(side="left", padx=6)
        ttk.Button(toolbar, text="Create subfolder…", command=self.create_folder).pack(side="left")
        ttk.Button(toolbar, text="Save", command=self.save_database).pack(side="right")

        searchbar = ttk.Frame(self.root, padding=(10, 4))
        searchbar.pack(fill="x")
        ttk.Label(searchbar, text="Search").pack(side="left")
        self.search_var = tk.StringVar()
        search = ttk.Entry(searchbar, textvariable=self.search_var)
        search.pack(side="left", fill="x", expand=True, padx=(8, 12))
        self.search_var.trace_add("write", lambda *_: self.reset_page())
        ttk.Label(searchbar, text="Game").pack(side="left")
        self.game_filter = ttk.Combobox(searchbar, state="readonly", width=22)
        self.game_filter.pack(side="left", padx=(8, 0))
        self.game_filter.bind("<<ComboboxSelected>>", lambda _event: self.reset_page())
        ttk.Label(searchbar, text="Folder").pack(side="left", padx=(10, 0))
        self.folder_filter = ttk.Combobox(searchbar, state="readonly", width=22)
        self.folder_filter.pack(side="left", padx=(8, 0))
        self.folder_filter.bind("<<ComboboxSelected>>", lambda _event: self.reset_page())
        ttk.Label(searchbar, text="Dimensions").pack(side="left", padx=(10, 0))
        self.dimension_filter = ttk.Combobox(
            searchbar, state="readonly", width=14, values=DIMENSION_FILTERS
        )
        self.dimension_filter.set(DIMENSION_FILTERS[0])
        self.dimension_filter.pack(side="left", padx=(8, 0))
        self.dimension_filter.bind("<<ComboboxSelected>>", lambda _event: self.reset_page())

        pane = ttk.Panedwindow(self.root, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=8)
        left = ttk.Frame(pane)
        right = ttk.Frame(pane, padding=12)
        pane.add(left, weight=3)
        pane.add(right, weight=2)
        columns = ("game", "file", "size", "alpha", "file_status", "folder")
        self.column_labels = {
            "game": "Game",
            "file": "Texture",
            "size": "Dimensions",
            "alpha": "Alpha",
            "file_status": "Source file",
            "folder": "Database folder",
        }
        self.table = ttk.Treeview(left, columns=columns, show="headings", selectmode="browse")
        for column, title, width in (
            ("game", "Game", 150), ("file", "Texture", 210), ("size", "Dimensions", 90),
            ("alpha", "Alpha", 65), ("file_status", "Source file", 80),
            ("folder", "Database folder", 150),
        ):
            self.table.heading(column, text=title, command=lambda col=column: self.sort_by(col))
            self.table.column(column, width=width, minwidth=55)
        scrollbar = ttk.Scrollbar(left, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scrollbar.set)
        self.table.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.table.bind("<<TreeviewSelect>>", self.on_select)
        paging = ttk.Frame(left, padding=(4, 6))
        paging.pack(fill="x")
        self.previous_page_button = ttk.Button(paging, text="← Previous", command=self.previous_page)
        self.previous_page_button.pack(side="left")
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
        self.next_page_button = ttk.Button(paging, text="Next →", command=self.next_page)
        self.next_page_button.pack(side="right")

        ttk.Label(right, text="Texture details", font=("TkDefaultFont", 13, "bold")).pack(anchor="w", pady=(0, 8))
        self.detail_vars = {
            name: tk.StringVar()
            for name in ("game", "description", "tags", "folder", "alpha_behavior")
        }
        self.detail_entries: dict[str, ttk.Entry] = {}
        ttk.Label(right, text="Quick folder assignment").pack(anchor="w")
        self.folder_picker = ttk.Combobox(right, state="readonly", width=34)
        self.folder_picker.pack(fill="x", pady=(2, 8))
        self.folder_picker.bind("<<ComboboxSelected>>", self.assign_selected_folder)
        self.path_label = ttk.Label(right, text="Select a texture to edit its details.", wraplength=340)
        self.path_label.pack(fill="x", pady=(0, 10))
        self.file_status = ttk.Label(right, text="")
        self.file_status.pack(anchor="w", pady=(0, 6))
        ttk.Button(right, text="Relink / locate file…", command=self.relink_file).pack(anchor="w", pady=(0, 10))
        for name, label in (
            ("game", "Game"), ("description", "What is this texture?"),
            ("tags", "Search tags (comma separated)"), ("folder", "Database subfolder"),
        ):
            ttk.Label(right, text=label).pack(anchor="w")
            entry = ttk.Entry(right, textvariable=self.detail_vars[name])
            entry.pack(fill="x", pady=(2, 8))
            self.detail_entries[name] = entry
        ttk.Label(right, text="Observed in-game alpha behavior").pack(anchor="w")
        behavior = ttk.Combobox(
            right, textvariable=self.detail_vars["alpha_behavior"],
            values=ALPHA_BEHAVIOR_OPTIONS,
        )
        behavior.pack(fill="x", pady=(2, 4))
        ttk.Label(
            right,
            text="A texture's alpha channel alone cannot predict how a game renders it.",
            foreground="#555",
            wraplength=340,
        ).pack(anchor="w", pady=(0, 6))
        ttk.Label(right, text="Alpha test notes").pack(anchor="w")
        self.alpha_notes_text = tk.Text(right, height=3, wrap="word")
        self.alpha_notes_text.pack(fill="x", pady=(2, 8))
        self.folder_hint = ttk.Label(right, text="Tip: use paths like Characters/Player to nest folders.",
                                     foreground="#555")
        self.folder_hint.pack(anchor="w", pady=(0, 8))
        self.save_detail_button = ttk.Button(right, text="Save texture details", command=self.save_details)
        self.save_detail_button.pack(anchor="w")
        self.remove_texture_button = ttk.Button(
            right, text="Remove texture from database…", command=self.remove_texture
        )
        self.remove_texture_button.pack(anchor="w", pady=(8, 0))

        self.status = tk.StringVar()
        ttk.Label(self.root, textvariable=self.status, relief="sunken", anchor="w", padding=(8, 4)).pack(fill="x")

    def refresh(self) -> None:
        selected = self.table.selection()[0] if self.table.selection() else None
        for row in self.table.get_children():
            self.table.delete(row)
        games = sorted({entry["game"] for entry in self.catalog.textures}, key=str.casefold)
        options = ["All games", *games]
        current_filter = self.game_filter.get() if hasattr(self, "game_filter") else "All games"
        self.game_filter["values"] = options
        self.game_filter.set(current_filter if current_filter in options else "All games")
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
            ),
            self.sort_column,
            self.sort_descending,
        )
        total_pages = max(1, (len(results) + self.page_size - 1) // self.page_size)
        self.current_page = min(self.current_page, total_pages)
        page_results, _ = paginate_textures(results, self.current_page, self.page_size)
        for entry in page_results:
            dimensions = (f'{entry["width"]}×{entry["height"]}'
                          if entry["width"] and entry["height"] else "Unknown")
            alpha = "Yes" if entry["alpha"] is True else "No" if entry["alpha"] is False else "Unknown"
            file_status = "Available" if self.catalog.file_available(entry) else "Missing"
            self.table.insert("", "end", iid=entry["id"], values=(
                entry["game"], entry["file_name"], dimensions, alpha, file_status, entry["folder"],
            ))
        if selected and self.table.exists(selected):
            self.table.selection_set(selected)
        elif selected:
            self.clear_details()
        self.status.set(
            f"{len(self.catalog.textures)} textures · {len(games)} games · "
            f"{len(self.catalog.folders)} folders · {len(results)} matching"
            + ("" if results else " · No matches — adjust the search or filters")
            + (" · Unsaved changes" if self.catalog.is_dirty else "")
            + (f" · {self.database_path}" if self.database_path else " · New database")
        )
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

    def sort_by(self, column: str) -> None:
        if column == self.sort_column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_column = column
            self.sort_descending = False
        self.current_page = 1
        self.refresh()

    def reset_page(self) -> None:
        self.current_page = 1
        self.refresh()

    def change_page_size(self, _event: Any = None) -> None:
        try:
            page_size = int(self.page_size_picker.get())
        except ValueError:
            return
        if page_size not in PAGE_SIZE_OPTIONS or page_size == self.page_size:
            return
        self.page_size = page_size
        self.current_page = 1
        self.refresh()

    def previous_page(self) -> None:
        if self.current_page > 1:
            self.current_page -= 1
            self.refresh()

    def next_page(self) -> None:
        self.current_page += 1
        self.refresh()

    def _selected_entry(self) -> dict[str, Any] | None:
        selected = self.table.selection()
        if not selected:
            return None
        return next((row for row in self.catalog.textures if row["id"] == selected[0]), None)

    def on_select(self, _event: Any = None) -> None:
        entry = self._selected_entry()
        if not entry or entry["id"] == self._detail_id:
            return
        self._detail_id = entry["id"]
        self.path_label.configure(text=entry["path"])
        self.file_status.configure(
            text="Source file is available" if self.catalog.file_available(entry)
            else "Source file is missing — locate it to update this record",
            foreground="#246b36" if self.catalog.file_available(entry) else "#a02b22",
        )
        self.detail_vars["game"].set(entry["game"])
        self.detail_vars["description"].set(entry["description"])
        self.detail_vars["tags"].set(", ".join(entry["tags"]))
        self.detail_vars["folder"].set(entry["folder"])
        self.folder_picker.set(entry["folder"] or UNFILED_LABEL)
        self.detail_vars["alpha_behavior"].set(entry["alpha_behavior"])
        self.alpha_notes_text.delete("1.0", "end")
        self.alpha_notes_text.insert("1.0", entry["alpha_notes"])

    def clear_details(self) -> None:
        self._detail_id = None
        for variable in self.detail_vars.values():
            variable.set("")
        self.alpha_notes_text.delete("1.0", "end")
        self.path_label.configure(text="Select a texture to edit its details.")
        self.file_status.configure(text="")

    def assign_selected_folder(self, _event: Any = None) -> None:
        entry = self._selected_entry()
        if not entry:
            return
        selected = self.folder_picker.get()
        folder = "" if selected == UNFILED_LABEL else selected
        if self.catalog.assign_folder(entry["id"], folder):
            self.detail_vars["folder"].set(folder)
            self._detail_id = entry["id"]
            self.refresh()
            self.table.selection_set(entry["id"])

    def save_details(self) -> None:
        entry = self._selected_entry()
        if not entry:
            messagebox.showinfo("Select a texture", "Select a texture before editing its details.")
            return
        previous = entry.copy()
        previous_folders = self.catalog.folders.copy()
        entry["game"] = self.detail_vars["game"].get().strip() or "Unassigned"
        entry["description"] = self.detail_vars["description"].get().strip()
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
        if duplicate or entry != previous or self.catalog.folders != previous_folders:
            self.catalog.mark_dirty()
        self.refresh()
        self.table.selection_set(entry["id"])
        self._detail_id = None
        self.on_select()

    def remove_texture(self) -> None:
        entry = self._selected_entry()
        if not entry:
            messagebox.showinfo("Select a texture", "Select a texture to remove from this database.")
            return
        if not messagebox.askyesno(
            "Remove texture",
            f'Remove "{entry["file_name"]}" from this database?\n\n'
            "The original file will not be deleted.",
            parent=self.root,
        ):
            return
        self.catalog.remove(entry["id"])
        self._detail_id = None
        for variable in self.detail_vars.values():
            variable.set("")
        self.alpha_notes_text.delete("1.0", "end")
        self.path_label.configure(text="Select a texture to edit its details.")
        self.file_status.configure(text="")
        self.refresh()

    def relink_file(self) -> None:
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
        try:
            entry = self.catalog.relink(entry["id"], filename)
        except (OSError, ValueError) as error:
            messagebox.showerror("Could not relink texture", str(error))
            return
        self.refresh()
        self.table.selection_set(entry["id"])
        self._detail_id = None
        self.on_select()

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
            filetypes=(("Database files", "*.json *.csv *.txt"), ("All files", "*.*")),
        )
        if not filename:
            return
        if not self.confirm_replace_catalog():
            return
        try:
            catalog = TextureCatalog.load(filename)
        except (OSError, ValueError, json.JSONDecodeError, csv.Error) as error:
            messagebox.showerror("Could not open database", str(error))
            return
        self.catalog = catalog
        self.database_path = Path(filename)
        self._detail_id = None
        self.refresh()

    def save_database(self) -> bool:
        if self.database_path is None:
            return self.save_as()
        try:
            self.catalog.save(self.database_path)
        except OSError as error:
            messagebox.showerror("Could not save database", str(error))
            return False
        self.refresh()
        return True

    def save_as(self) -> bool:
        filename = filedialog.asksaveasfilename(
            title="Save texture database",
            defaultextension=".json",
            filetypes=(("JSON database", "*.json"), ("CSV database", "*.csv"),
                       ("Tab-separated text database", "*.txt")),
        )
        if not filename:
            return False
        previous_path = self.database_path
        self.database_path = Path(filename)
        if self.save_database():
            return True
        self.database_path = previous_path
        self.refresh()
        return False

    def confirm_replace_catalog(self) -> bool:
        if not self.catalog.is_dirty:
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
        if getattr(self, "_scan_active", False):
            messagebox.showinfo(
                "Scan in progress",
                "Wait for the folder scan to finish before closing the application.",
                parent=self.root,
            )
            return
        if self.confirm_replace_catalog():
            self.root.destroy()

    def merge_database(self) -> None:
        filename = filedialog.askopenfilename(
            title="Choose a database to merge",
            filetypes=(("Database files", "*.json *.csv *.txt"), ("All files", "*.*")),
        )
        if not filename:
            return
        try:
            imported = TextureCatalog.load(filename)
        except (OSError, ValueError, json.JSONDecodeError, csv.Error) as error:
            messagebox.showerror("Could not import database", str(error))
            return
        added, merged = self.catalog.merge(imported)
        self.refresh()
        messagebox.showinfo(
            "Merge complete",
            f"Added {added} textures; combined details for {merged} matching textures.",
        )

    def compare_database(self) -> None:
        filename = filedialog.askopenfilename(
            title="Choose a database to compare",
            filetypes=(("Database files", "*.json *.csv *.txt"), ("All files", "*.*")),
        )
        if not filename:
            return
        try:
            other = TextureCatalog.load(filename)
        except (OSError, ValueError, json.JSONDecodeError, csv.Error) as error:
            messagebox.showerror("Could not compare database", str(error))
            return
        result = self.catalog.compare(other)
        lines = [
            f'Textures only in the selected database: {result["new_count"]}',
            f'Matching textures: {result["shared_count"]}',
            f'Matching textures with metadata differences: {result["different_count"]}',
        ]
        if result["new_textures"]:
            lines.extend(("", "New texture examples:"))
            for entry in result["new_textures"][:5]:
                lines.append(f'  {entry["game"]}: {entry["file_name"]}')
            if result["new_count"] > 5:
                lines.append(f'  …and {result["new_count"] - 5} more')
        if result["differences"]:
            lines.extend(("", "Metadata difference examples:"))
            for entry in result["differences"][:5]:
                lines.append(
                    f'  {entry["game"]}: {entry["file_name"]} — {", ".join(entry["fields"])}'
                )
            if result["different_count"] > 5:
                lines.append(f'  …and {result["different_count"] - 5} more')
        messagebox.showinfo("Database comparison", "\n".join(lines))

    def export_game_database(self) -> None:
        game = self.game_filter.get()
        if game == "All games":
            game = simpledialog.askstring(
                "Choose game",
                "Enter the exact game name to export (or use the Game selector first):",
                parent=self.root,
            )
        if not game:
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
            catalog.save(filename)
        except OSError as error:
            messagebox.showerror("Could not export game", str(error))
            return
        messagebox.showinfo(
            "Game database exported",
            f'Exported {len(catalog.textures)} textures for "{game}" to:\n{filename}',
        )

    def export_report(self) -> None:
        filename = filedialog.asksaveasfilename(
            title="Export readable texture report",
            defaultextension=".txt",
            filetypes=(("Text report", "*.txt"),),
        )
        if not filename:
            return
        try:
            with open(filename, "w", encoding="utf-8") as stream:
                stream.write("PS2 Texture Database\n=====================\n\n")
                for entry in sorted(self.catalog.textures, key=lambda row: (
                    row["game"].casefold(), row["file_name"].casefold()
                )):
                    size = f'{entry["width"]}×{entry["height"]}' if entry["width"] else "Unknown size"
                    alpha = "yes" if entry["alpha"] is True else "no" if entry["alpha"] is False else "unknown"
                    stream.write(f'[{entry["game"]}] {entry["file_name"]} ({size}, alpha: {alpha})\n')
                    stream.write(f'  Path: {entry["path"]}\n')
                    if entry["folder"]:
                        stream.write(f'  Folder: {entry["folder"]}\n')
                    if entry["description"]:
                        stream.write(f'  Description: {entry["description"]}\n')
                    if entry["tags"]:
                        stream.write(f'  Tags: {", ".join(entry["tags"])}\n')
                    if entry["alpha_behavior"] != ALPHA_BEHAVIOR_OPTIONS[0]:
                        stream.write(f'  In-game alpha behavior: {entry["alpha_behavior"]}\n')
                    if entry["alpha_notes"]:
                        stream.write(f'  Alpha notes: {entry["alpha_notes"]}\n')
                    stream.write("\n")
        except OSError as error:
            messagebox.showerror("Could not export report", str(error))

    def scan_folder(self) -> None:
        if self._scan_active:
            return
        folder = filedialog.askdirectory(title="Choose a texture folder to scan")
        if not folder:
            return
        game = simpledialog.askstring("Game name", "Which PS2 game are these textures for?")
        if not game or not game.strip():
            return
        self._scan_active = True
        self.scan_button.configure(state="disabled")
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
            messagebox.showerror("Could not start folder scan", str(error), parent=self.root)
            return
        self.root.after(100, self._poll_scan_result)

    def _scan_folder_worker(self, folder: str, game: str) -> None:
        try:
            scanned = TextureCatalog()
            _, skipped = scanned.scan(folder, game)
        except Exception as error:
            self._scan_results.put((None, 0, error))
            return
        self._scan_results.put((scanned, skipped, None))

    def _poll_scan_result(self) -> None:
        try:
            scanned, skipped, error = self._scan_results.get_nowait()
        except queue.Empty:
            self.root.after(100, self._poll_scan_result)
            return
        if error is not None:
            self._scan_active = False
            self.scan_button.configure(state="normal")
            self.status.set(f"Could not scan folder: {error}")
            messagebox.showerror("Could not scan folder", str(error), parent=self.root)
            return
        assert scanned is not None
        added = 0
        merged = 0
        for folder in scanned.folders:
            self.catalog.add_folder(folder)
        for entry in scanned.textures:
            _, was_added = self.catalog.add(entry)
            added += int(was_added)
            merged += int(not was_added)
        self._scan_active = False
        self.scan_button.configure(state="normal")
        self.refresh()
        messagebox.showinfo(
            "Scan complete",
            f"Added {added} new textures; updated {merged} matching records; "
            f"skipped {skipped} duplicates or unreadable files.",
            parent=self.root,
        )

    def add_file(self) -> None:
        filename = filedialog.askopenfilename(title="Choose a texture file")
        if not filename:
            return
        game = simpledialog.askstring("Game name", "Which PS2 game is this texture for?")
        if not game or not game.strip():
            return
        path = Path(filename)
        try:
            stat = path.stat()
            digest = _file_sha256(path)
            metadata = image_metadata(path)
            entry, added = self.catalog.add({
                "game": game.strip(), "path": str(path.resolve()), "file_name": path.name,
                "description": path.stem.replace("_", " ").replace("-", " "),
                "file_size": stat.st_size, "sha256": digest, **metadata,
            })
        except OSError as error:
            messagebox.showerror("Could not read texture", str(error))
            return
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
        if not self.catalog.add_folder(name):
            messagebox.showinfo("Folder already exists", "Enter a new folder name.")
            return
        self.refresh()
        messagebox.showinfo("Folder created", f'Created database folder "{name.strip()}". '
                            "Assign it to a texture using Database subfolder.")


def main() -> None:
    if tk is None:
        raise RuntimeError("Tk support is required to launch the desktop app. Install Python with Tk support.")
    root = tk.Tk()
    TextureDatabaseApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

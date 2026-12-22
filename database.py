"""Independent SQLite catalog foundation; the desktop GUI still uses TextureCatalog."""

from __future__ import annotations

import csv
import json
import os
import posixpath
import re
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator


SCHEMA_VERSION = 2
MANIFEST_VERSION = 1
HASH_FIELDS = (
    "file_sha256",
    "decoded_pixel_hash",
    "rgb_hash",
    "alpha_hash",
    "perceptual_hash",
)
SEARCH_FIELDS = (
    "game", "game_serial", "file_name", "pcsx2_identifier", "description", "tags",
    "folder", "alpha_behavior", "alpha_notes", "source_kind",
)
TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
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


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _path_key(value: str) -> str:
    if not value:
        return ""
    return posixpath.normpath(value.replace("\\", "/")).casefold()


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
    texture_id = str(raw.get("id") or uuid.uuid4()).strip()
    if not texture_id:
        raise ValueError("Texture id must not be blank.")
    path = str(raw.get("path") or raw.get("local_path") or "").strip()
    path_name = re.split(r"[/\\]", path)[-1]
    supplied_name = str(raw.get("file_name") or raw.get("original_filename") or path_name).strip()
    file_name = re.split(r"[/\\]", supplied_name)[-1]
    if not file_name:
        raise ValueError("Texture filename must not be blank.")
    width = _optional_nonnegative_int(raw.get("width"), "width")
    height = _optional_nonnegative_int(raw.get("height"), "height")
    file_size = _optional_nonnegative_int(raw.get("file_size"), "file_size")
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
    metadata = raw.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object.")
    return {
        "id": texture_id,
        "game": game,
        "game_serial": serial,
        "executable_crc": executable_crc,
        "region": str(raw.get("region") or "").strip(),
        "revision": str(raw.get("revision") or "").strip(),
        "path": path,
        "file_name": file_name,
        "pcsx2_identifier": str(raw.get("pcsx2_identifier") or raw.get("texture_identifier")
                                or Path(file_name).stem).strip(),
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
        "variant_of": str(raw.get("variant_of") or "").strip(),
        "related": raw.get("related", []),
        "metadata": metadata,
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

    def close(self) -> None:
        self.connection.close()

    def backup_to(self, filename: str | Path) -> None:
        destination = Path(filename)
        try:
            same_path = os.path.samefile(destination, self.filename)
        except (FileNotFoundError, OSError):
            same_path = os.path.normcase(os.path.realpath(destination)) == os.path.normcase(
                os.path.realpath(self.filename)
            )
        if same_path:
            raise ValueError("A backup must use a separate SQLite database file.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(destination)
        try:
            self.connection.backup(target)
        finally:
            target.close()

    def __enter__(self) -> "SQLiteCatalog":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield self.connection
        except BaseException:
            self.connection.rollback()
            raise
        else:
            self.connection.commit()

    def _initialize(self) -> None:
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ValueError(f"Unsupported SQLite catalog schema version: {version}")
        if version == 1:
            self._migrate_v1_to_v2()
            version = 2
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
                PRAGMA user_version = 2;
            """
        try:
            self.connection.executescript("BEGIN IMMEDIATE;\n" + schema + "\nCOMMIT;")
        except sqlite3.Error:
            self.connection.rollback()
            raise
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

    def _validate_schema(self, schema_version: int = SCHEMA_VERSION) -> None:
        expected = {
            "games": {"id", "title", "disc_serial", "executable_crc", "region", "revision"},
            "game_titles": {"game_id", "title", "normalized_title"},
            "textures": {
                "id", "game_id", "pcsx2_filename", "pcsx2_identifier", "local_path",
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
        if schema_version == 1:
            expected["textures"].discard("local_path_key")
        for table, columns in expected.items():
            rows = self.connection.execute(f"PRAGMA table_info({table})").fetchall()
            actual = {row["name"] for row in rows}
            if not columns.issubset(actual):
                raise ValueError(f"SQLite catalog schema is missing required columns in {table}.")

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
        return " ".join(
            [record[field] for field in SEARCH_FIELDS if isinstance(record[field], str)]
            + record["tags"]
        )

    def import_records(
        self, records: Iterable[dict[str, Any]], folders: Iterable[str] = ()
    ) -> int:
        count = 0
        seen_ids: set[str] = set()
        relationships: list[tuple[str, str, str]] = []
        with self.transaction() as connection:
            for folder in folders:
                connection.execute(
                    "INSERT OR IGNORE INTO folders(name) VALUES (?)",
                    (_clean_folder(folder),),
                )
            for raw in records:
                record = _clean_record(raw)
                if record["id"] in seen_ids:
                    raise ValueError("Texture record ids must be unique within an import.")
                seen_ids.add(record["id"])
                if record["variant_of"]:
                    relationships.append((record["id"], record["variant_of"], "variant_of"))
                for related in record["related"]:
                    if not isinstance(related, dict) or not related.get("id") or not related.get("relation"):
                        raise ValueError("Each related texture requires id and relation.")
                    relationships.append(
                        (record["id"], str(related["id"]), str(related["relation"]))
                    )
                self._insert_record(connection, record)
                count += 1
            for source, target, relation in relationships:
                connection.execute(
                    "INSERT INTO texture_relationships(source_texture_id, target_texture_id, relation_type) "
                    "VALUES (?, ?, ?)",
                    (source, target, relation),
                )
        return count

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
                id, game_id, pcsx2_filename, pcsx2_identifier, local_path, local_path_key, file_sha256,
                decoded_pixel_hash, rgb_hash, alpha_hash, perceptual_hash, width, height,
                image_format, alpha, transparency_json, palette_json, mipmap_count,
                description, tags_json, source_kind, folder, alpha_behavior, alpha_notes,
                file_size, metadata_json
            ) VALUES (""" + ",".join("?" for _ in values) + ")",
            values,
        )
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
            with path.open(encoding="utf-8") as stream:
                data = json.load(stream)
            if isinstance(data, list):
                records = data
                folders = []
            elif (isinstance(data, dict) and type(data.get("schema_version", 1)) is int
                  and data.get("schema_version", 1) == 1):
                records = data.get("textures", [])
                folders = data.get("folders", [])
                if (not isinstance(records, list) or not isinstance(folders, list)
                        or any(not isinstance(folder, str) for folder in folders)):
                    raise ValueError("Legacy catalog textures and folders must be lists.")
            else:
                raise ValueError("Unsupported or malformed legacy JSON catalog.")
        else:
            dialect = csv.excel_tab if path.suffix.lower() == ".txt" else csv.excel
            with path.open(newline="", encoding="utf-8-sig") as stream:
                reader = csv.DictReader(stream, dialect=dialect)
                if not reader.fieldnames or "record_type" not in reader.fieldnames:
                    raise ValueError("Legacy CSV/TXT database must have a record_type header.")
                folders = []
                for row in reader:
                    if row.get("record_type") == "folder" and row.get("folder"):
                        folders.append(row["folder"])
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
            records = records_from_csv()
        return self.import_records(records, folders)

    def folders(self) -> list[str]:
        return [
            row["name"] for row in self.connection.execute(
                "SELECT name FROM folders ORDER BY name COLLATE NOCASE"
            )
        ]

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

    def import_manifest(self, filename: str | Path) -> int:
        with Path(filename).open(encoding="utf-8") as stream:
            data = json.load(stream)
        if (not isinstance(data, dict) or type(data.get("manifest_version")) is not int
                or data["manifest_version"] != MANIFEST_VERSION
                or not isinstance(data.get("textures"), list)
                or not isinstance(data.get("folders", []), list)):
            raise ValueError("Unsupported or malformed contribution manifest.")
        return self.import_records(data["textures"], data.get("folders", []))

    def _search_sql(self, query: str) -> tuple[str, list[Any]]:
        terms = list(dict.fromkeys(term.casefold() for term in TOKEN_RE.findall(query)))
        if not terms:
            return "", []
        if self.fts5_available:
            expression = " AND ".join(f'"{term.replace(chr(34), chr(34) * 2)}"*' for term in terms)
            return (
                "JOIN texture_search s ON s.texture_id=t.id "
                "WHERE texture_search MATCH ?",
                [expression],
            )
        placeholders = ",".join("?" for _ in terms)
        return (
            f"""JOIN (
                    SELECT texture_id FROM search_terms
                    WHERE term IN ({placeholders})
                    GROUP BY texture_id HAVING COUNT(DISTINCT term)=?
                ) matches ON matches.texture_id=t.id""",
            [*terms, len(terms)],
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
        result["sha256"] = result["file_sha256"]
        result["alpha"] = None if result["alpha"] is None else bool(result["alpha"])
        return result

    def _export_rows(self) -> Iterator[dict[str, Any]]:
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
        if left["file_sha256"] and right["file_sha256"]:
            return left["file_sha256"].casefold() == right["file_sha256"].casefold()
        if left["file_sha256"] or right["file_sha256"]:
            return False
        left_path = _path_key(left["path"])
        right_path = _path_key(right["path"])
        return bool(left_path) and left_path == right_path

    def _matching_records(self, record: dict[str, Any]) -> Iterator[dict[str, Any]]:
        if record["file_sha256"]:
            rows = self.connection.execute(
                """SELECT t.*, g.title AS game, g.disc_serial AS game_serial,
                          g.executable_crc, g.region, g.revision
                   FROM textures t JOIN games g ON g.id=t.game_id
                   WHERE t.file_sha256=? ORDER BY t.id""",
                (record["file_sha256"],),
            )
        elif record["path"]:
            rows = self.connection.execute(
                """SELECT t.*, g.title AS game, g.disc_serial AS game_serial,
                          g.executable_crc, g.region, g.revision
                   FROM textures t JOIN games g ON g.id=t.game_id
                   WHERE t.local_path_key=? AND t.file_sha256='' ORDER BY t.id""",
                (_path_key(record["path"]),),
            )
        else:
            return
        for row in rows:
            candidate = self._row_to_record(row)
            if self._possible_game_identity(candidate, record) and self._same_texture_key(
                candidate, record
            ):
                yield candidate

    def compare(
        self, other: "SQLiteCatalog", detail_limit: int = 1000
    ) -> dict[str, Any]:
        """Compare two catalogs without changing them or materializing either catalog.

        Returned detail arrays are capped at ``detail_limit``; total counts remain
        complete and ``details_truncated`` indicates whether any details were omitted.
        Records sharing a texture key but differing in CRC, region, or revision are
        reported as ambiguous instead of being treated as an automatic match.
        """
        if not isinstance(other, SQLiteCatalog):
            raise TypeError("other must be an SQLiteCatalog.")
        if detail_limit < 0:
            raise ValueError("detail_limit must be non-negative.")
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
        new_textures: list[dict[str, str]] = []
        differences: list[dict[str, Any]] = []
        ambiguous: list[dict[str, Any]] = []
        new_count = shared_count = different_count = ambiguous_count = 0
        nested_details_truncated = False
        release_detail_limit = min(detail_limit, 20)

        for incoming in other._export_rows():
            exact: dict[str, Any] | None = None
            exact_count = 0
            candidate_count = 0
            identity_ambiguous_count = 0
            current_releases: list[dict[str, str]] = []
            for candidate in self._matching_records(incoming):
                candidate_count += 1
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
            shared_count += 1
            changed = []
            for field, label in fields:
                left, right = current[field], incoming[field]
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
                        "game": incoming["game"],
                        "file_name": incoming["file_name"],
                        "fields": [label for _, label in changed],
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
            "new_count": new_count,
            "shared_count": shared_count,
            "different_count": different_count,
            "ambiguous_count": ambiguous_count,
            "new_textures": _portable(new_textures),
            "differences": _portable(differences),
            "ambiguous": _portable(ambiguous),
            "details_truncated": (
                new_count > len(new_textures)
                or different_count > len(differences)
                or ambiguous_count > len(ambiguous)
                or nested_details_truncated
            ),
        }

    def export_legacy(self, filename: str | Path) -> int:
        destination = Path(filename)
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

    def export_manifest(self, filename: str | Path) -> int:
        destination = Path(filename)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        count = 0
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=destination.parent,
                prefix=".manifest-", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write('{"manifest_version": 1, "folders": [')
                for index, row in enumerate(self.connection.execute(
                    "SELECT name FROM folders ORDER BY name COLLATE NOCASE"
                )):
                    if index:
                        stream.write(",")
                    json.dump(_portable(row["name"]), stream, ensure_ascii=False)
                stream.write('], "textures": [')
                for full_record in self._export_rows():
                    if count:
                        stream.write(",")
                    record = {
                        key: full_record[key]
                        for key in (
                            "id", "game", "game_serial", "executable_crc", "region", "revision",
                            "file_name", "pcsx2_identifier", *HASH_FIELDS, "width", "height",
                            "image_format", "alpha", "transparency", "palette", "mipmap_count",
                            "description", "tags", "source_kind", "folder", "alpha_behavior",
                            "alpha_notes", "file_size", "related", "metadata",
                        )
                    }
                    json.dump(_portable(record), stream, ensure_ascii=False, separators=(",", ":"))
                    count += 1
                stream.write("]}\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return count

    def table_count(self, table: str) -> int:
        allowed = {"games", "textures", "texture_hashes", "visual_assets", "texture_relationships"}
        if table not in allowed:
            raise ValueError("Unsupported table.")
        return int(self.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def import_legacy_catalog(filename: str | Path, destination: str | Path) -> int:
    """Create or extend an SQLite catalog by transactionally importing a legacy file."""
    with SQLiteCatalog(destination) as catalog:
        return catalog.import_legacy(filename)

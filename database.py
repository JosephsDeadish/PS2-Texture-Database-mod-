"""Independent SQLite catalog foundation; the desktop GUI still uses TextureCatalog."""

from __future__ import annotations

import csv
import hashlib
import json
import posixpath
import re
import sqlite3
import shutil
import os
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator


SCHEMA_VERSION = 4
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
        self.connection.create_function("catalog_file_available", 1, self._file_available)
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

    @staticmethod
    def _file_available(path: str | None) -> int:
        try:
            return int(bool(path and Path(path).is_file()))
        except OSError:
            return 0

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
        if version == 2:
            self._migrate_v2_to_v3()
            version = 3
        if version == 3:
            self._migrate_v3_to_v4()
            version = 4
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
        if schema_version == 1:
            expected["textures"].discard("local_path_key")
        if schema_version < 4:
            expected["textures"].discard("pcsx2_identifier_explicit")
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

    def find_duplicate(self, raw: dict[str, Any]) -> dict[str, Any] | None:
        record = _clean_record(raw)
        clauses = ["g.disc_serial=?" if record["game_serial"] else
                   "g.disc_serial='' AND g.title=? COLLATE NOCASE"]
        params: list[Any] = [record["game_serial"] or record["game"]]
        if record["pcsx2_identifier_explicit"]:
            clauses.extend((
                "t.pcsx2_identifier=? COLLATE NOCASE",
                "t.pcsx2_filename=? COLLATE NOCASE",
            ))
            params.extend((record["pcsx2_identifier"], record["file_name"]))
        elif record["file_sha256"]:
            clauses.append("t.file_sha256=?")
            params.append(record["file_sha256"])
        else:
            clauses.append("t.local_path_key=?")
            params.append(_path_key(record["path"]))
        row = self.connection.execute(
            """SELECT t.id FROM textures t JOIN games g ON g.id=t.game_id
               WHERE """ + " AND ".join(f"({clause})" for clause in clauses) +
            " ORDER BY t.id LIMIT 1",
            params,
        ).fetchone()
        return self.get_texture(row["id"]) if row else None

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

    def import_manifest(self, filename: str | Path) -> int:
        with Path(filename).open(encoding="utf-8") as stream:
            data = json.load(stream)
        if (not isinstance(data, dict) or type(data.get("manifest_version")) is not int
                or data["manifest_version"] != MANIFEST_VERSION
                or not isinstance(data.get("textures"), list)
                or not isinstance(data.get("folders", []), list)
                or not isinstance(data.get("contributors", []), list)
                or not isinstance(data.get("revisions", []), list)):
            raise ValueError("Unsupported or malformed contribution manifest.")
        raw_records = data["textures"]
        if any(not isinstance(raw, dict) for raw in raw_records):
            raise ValueError("Malformed texture record in contribution manifest.")
        incoming_ids = {str(raw.get("id") or "").strip() for raw in raw_records}
        if "" in incoming_ids or len(incoming_ids) != len(raw_records):
            raise ValueError("Manifest texture ids must be non-empty and unique.")
        if any(not isinstance(folder, str) for folder in data.get("folders", [])):
            raise ValueError("Manifest folders must be strings.")
        contributors_by_id: dict[str, str] = {}
        for contributor in data.get("contributors", []):
            if (not isinstance(contributor, dict)
                    or not isinstance(contributor.get("id"), str)
                    or not contributor["id"].strip()
                    or not isinstance(contributor.get("display_name"), str)
                    or not contributor["display_name"].strip()):
                raise ValueError("Malformed contributor in contribution manifest.")
            contributor_id = contributor["id"].strip()
            display_name = contributor["display_name"].strip()
            if contributor_id in contributors_by_id and contributors_by_id[contributor_id] != display_name:
                raise ValueError("Contributor identity conflicts within the manifest.")
            contributors_by_id[contributor_id] = display_name
            existing = self.connection.execute(
                "SELECT display_name FROM contributors WHERE id=?", (contributor_id,)
            ).fetchone()
            if existing and existing["display_name"] != display_name:
                raise ValueError("Contributor identity conflicts with existing metadata.")
        revisions_by_key: dict[tuple[str, int], tuple[Any, ...]] = {}
        for revision in data.get("revisions", []):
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
            if texture_id not in incoming_ids and self.get_texture(texture_id) is None:
                raise ValueError("Manifest revision refers to a missing texture.")
            if contributor_id and contributor_id not in contributors_by_id \
                    and self.connection.execute(
                        "SELECT 1 FROM contributors WHERE id=?", (contributor_id,)
                    ).fetchone() is None:
                raise ValueError("Manifest revision refers to a missing contributor.")
            revision_key = (texture_id, revision["revision"])
            values = (
                contributor_id, revision["created_at"],
                _json(_portable(revision["payload"])),
                revision.get("moderation_status", "unreviewed"),
            )
            previous = revisions_by_key.get(revision_key)
            if previous is not None and previous != values:
                raise ValueError("Revision history conflicts within the manifest.")
            revisions_by_key[revision_key] = values
            existing = self.connection.execute(
                """SELECT contributor_id, created_at, payload_json, moderation_status
                   FROM record_revisions WHERE texture_id=? AND revision=?""",
                revision_key,
            ).fetchone()
            if existing:
                existing_values = (
                    existing["contributor_id"], existing["created_at"],
                    _json(_portable(json.loads(existing["payload_json"]))),
                    existing["moderation_status"],
                )
                if existing_values != values:
                    raise ValueError("Revision history conflicts with existing catalog data.")
        records = []
        for raw in raw_records:
            record = dict(raw)
            existing = self.get_texture(str(record.get("id") or ""))
            if existing is not None:
                # Portable manifests omit local paths; retain the recipient's path
                # while checking the rest of the record for an exact idempotent import.
                record["path"] = existing["path"]
                if self._import_fingerprint(_portable(_clean_record(record))) != self._import_fingerprint(
                    _portable(_clean_record(existing))
                ):
                    raise sqlite3.IntegrityError(
                        f"Texture record id conflicts with existing metadata: {record['id']}"
                    )
                continue
            records.append(record)
        count = self.import_records(records, data.get("folders", []))
        with self.transaction() as connection:
            for contributor in data.get("contributors", []):
                connection.execute(
                    "INSERT OR IGNORE INTO contributors(id,display_name) VALUES (?,?)",
                    (contributor["id"].strip(), contributor["display_name"].strip()),
                )
            for revision in data.get("revisions", []):
                texture_id = revision["texture_id"]
                contributor_id = revision.get("contributor_id")
                values = revisions_by_key[(texture_id, revision["revision"])]
                existing = connection.execute(
                    """SELECT contributor_id, created_at, payload_json, moderation_status
                       FROM record_revisions WHERE texture_id=? AND revision=?""",
                    (texture_id, revision["revision"]),
                ).fetchone()
                if existing:
                    continue
                connection.execute(
                    """INSERT INTO record_revisions(
                           texture_id, contributor_id, revision, created_at,
                           payload_json, moderation_status
                       ) VALUES (?, ?, ?, ?, ?, ?)""",
                    (texture_id, values[0], revision["revision"], *values[1:]),
                )
        return count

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

    def query_page(
        self,
        *,
        query: str = "",
        game_identity: tuple[str, str] | None = None,
        folder: str = "All folders",
        unfiled_label: str = "Unfiled",
        dimensions: str = "All dimensions",
        missing_serial_only: bool = False,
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
        if search_join and "WHERE texture_search MATCH ?" in search_join:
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
        where = " WHERE " + " AND ".join(f"({clause})" for clause in clauses) if clauses else ""
        total = self.connection.execute(
            f"SELECT COUNT(*) {from_sql}{where}", params
        ).fetchone()[0]
        direction = "DESC" if descending else "ASC"
        null_tests = " OR ".join(
            f"{column} IS NULL" + (f" OR {column}=''" if "COLLATE" in column or column == "t.folder COLLATE NOCASE" else "")
            for column in sort_columns
        )
        null_order = f"CASE WHEN {null_tests} THEN 1 ELSE 0 END ASC"
        sort_order = ", ".join(f"{column} {direction}" for column in sort_columns)
        rows = self.connection.execute(
            f"""SELECT t.*, g.title AS game, g.disc_serial AS game_serial,
                       g.executable_crc, g.region, g.revision
                {from_sql}{where}
                ORDER BY {null_order}, {sort_order}, t.id ASC
                LIMIT ? OFFSET ?""",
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
            "INSERT INTO gui_undo_fields(action_id, fields_json) VALUES (?, ?)",
            (token, _json(selected_fields)),
        )
        if texture_ids is not None:
            self.connection.execute(
                "CREATE TEMP TABLE IF NOT EXISTS gui_undo_selection("
                "action_id TEXT NOT NULL, texture_id TEXT NOT NULL, "
                "PRIMARY KEY(action_id, texture_id))"
            )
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
                    connection, current, normalized, choices, None
                ))
                if progress_callback is not None and processed % 100 == 0:
                    progress_callback(processed)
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
        return (
            left["pcsx2_identifier"].casefold() == right["pcsx2_identifier"].casefold()
            and left["file_name"].casefold() == right["file_name"].casefold()
        )

    def _matching_records(self, record: dict[str, Any]) -> Iterator[dict[str, Any]]:
        rows = self.connection.execute(
            """SELECT t.*, g.title AS game, g.disc_serial AS game_serial,
                      g.executable_crc, g.region, g.revision
               FROM textures t JOIN games g ON g.id=t.game_id
               WHERE t.pcsx2_identifier=? COLLATE NOCASE
                 AND t.pcsx2_filename=? COLLATE NOCASE
               ORDER BY t.id""",
            (record["pcsx2_identifier"], record["file_name"]),
        )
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
            incoming_asset_metadata = other.visual_asset_metadata(incoming["id"])
            shared_count += 1
            changed = []
            for field, label in fields:
                if field == "visual_asset_metadata":
                    left, right = current_asset_metadata, incoming_asset_metadata
                else:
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

    def _record_by_id(self, texture_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            """SELECT t.*, g.title AS game, g.disc_serial AS game_serial,
                      g.executable_crc, g.region, g.revision
               FROM textures t JOIN games g ON g.id=t.game_id
               WHERE t.id=?""",
            (texture_id,),
        ).fetchone()
        return self._row_to_record(row) if row is not None else None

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
            connection.execute(
                "DELETE FROM texture_search WHERE texture_id=?", (updated["id"],)
            )
            connection.execute(
                "INSERT INTO texture_search(texture_id, content) VALUES (?, ?)",
                (updated["id"], content),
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

    def merge_from(
        self,
        other: "SQLiteCatalog",
        choices: dict[str, dict[str, Any]] | None = None,
        *,
        include_folders: bool = True,
        contributor_id: str | None = None,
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
        """
        if not isinstance(other, SQLiteCatalog):
            raise TypeError("other must be an SQLiteCatalog.")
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
        for texture_id in choices:
            if other.connection.execute(
                "SELECT 1 FROM textures WHERE id=?", (texture_id,)
            ).fetchone() is None:
                raise ValueError(f"Unknown incoming texture id in merge choices: {texture_id}")
        counts = {"added": 0, "updated": 0, "skipped": 0, "unresolved": 0}
        merge_actor_contributor_id = contributor_id
        with self.transaction() as connection:
            connection.execute(
                "CREATE TEMP TABLE merge_id_map(source_id TEXT PRIMARY KEY, target_id TEXT)"
            )
            try:
                contributor_map: dict[str, str] = {}
                for contributor in other.connection.execute(
                    "SELECT id, display_name FROM contributors ORDER BY id"
                ):
                    source_contributor_id = contributor["id"]
                    display_name = contributor["display_name"]
                    existing = connection.execute(
                        "SELECT display_name FROM contributors WHERE id=?", (source_contributor_id,)
                    ).fetchone()
                    if existing is not None and existing["display_name"] != display_name:
                        suffix = hashlib.sha256(display_name.encode("utf-8")).hexdigest()[:12]
                        mapped_contributor_id = f"{source_contributor_id}:{suffix}"
                        collision = connection.execute(
                            "SELECT display_name FROM contributors WHERE id=?",
                            (mapped_contributor_id,),
                        ).fetchone()
                        if collision is not None and collision["display_name"] != display_name:
                            raise ValueError("Contributor identity collision during merge.")
                    else:
                        mapped_contributor_id = source_contributor_id
                    connection.execute(
                        "INSERT OR IGNORE INTO contributors(id, display_name) VALUES (?, ?)",
                        (mapped_contributor_id, display_name),
                    )
                    contributor_map[source_contributor_id] = mapped_contributor_id

                if include_folders:
                    connection.executemany(
                        "INSERT OR IGNORE INTO folders(name) VALUES (?)",
                        ((folder,) for folder in other.folders()),
                    )

                for incoming in other._export_rows():
                    incoming = {
                        **incoming,
                        "path": "",
                        "metadata": _portable(incoming["metadata"]),
                        "visual_asset_metadata": _portable(
                            other.visual_asset_metadata(incoming["id"])
                        ),
                    }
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
            finally:
                connection.execute("DROP TABLE merge_id_map")
        return counts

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

    def export_subset(
        self,
        filename: str | Path,
        *,
        game_identities: Iterable[tuple[str, str]] | None = None,
        texture_ids: Iterable[str] | None = None,
        folders: Iterable[str] | None = None,
    ) -> int:
        """Export a bounded SQLite snapshot subset, retaining associated metadata."""
        destination = Path(filename).expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        game_identities = tuple(dict.fromkeys(game_identities or ()))
        texture_ids = tuple(dict.fromkeys(str(item) for item in (texture_ids or ())))
        folders = tuple(dict.fromkeys(str(item).strip("/\\") for item in (folders or ())))
        if not (game_identities or texture_ids or folders):
            raise ValueError("Choose at least one game, texture, or folder to export.")

        temporary = destination.with_name(
            f".{destination.name}.{uuid.uuid4().hex}.tmp"
        )
        try:
            self.backup_to(temporary)
            with SQLiteCatalog(temporary) as subset:
                with subset.transaction() as connection:
                    conditions: list[str] = []
                    parameters: list[Any] = []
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
                        """DELETE FROM visual_assets WHERE id NOT IN
                           (SELECT visual_asset_id FROM visual_asset_textures)"""
                    )
                    connection.execute(
                        """DELETE FROM games WHERE NOT EXISTS
                           (SELECT 1 FROM textures WHERE textures.game_id=games.id)"""
                    )
                    connection.execute(
                        """DELETE FROM folders WHERE NOT EXISTS
                           (SELECT 1 FROM textures WHERE textures.folder=folders.name
                              OR textures.folder LIKE folders.name || '/%')"""
                    )
                    connection.execute(
                        """DELETE FROM contributors WHERE NOT EXISTS
                           (SELECT 1 FROM record_revisions
                            WHERE record_revisions.contributor_id=contributors.id)"""
                    )
                    if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise sqlite3.DatabaseError("Filtered export failed integrity check.")
                count = subset.table_count("textures")
                if destination.suffix.lower() in (".ps2tdb", ".sqlite", ".db"):
                    subset.connection.execute("PRAGMA wal_checkpoint(FULL)")
                elif destination.suffix.lower() in (".json", ".csv", ".txt"):
                    subset.export_legacy(destination)
                    return count
                else:
                    raise ValueError("Unsupported export format.")
            if destination.suffix.lower() in (".ps2tdb", ".sqlite", ".db"):
                os.replace(temporary, destination)
            return count
        finally:
            temporary.unlink(missing_ok=True)
            Path(str(temporary) + "-wal").unlink(missing_ok=True)
            Path(str(temporary) + "-shm").unlink(missing_ok=True)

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

    def export_manifest(
        self,
        filename: str | Path,
        *,
        game_identities: Iterable[tuple[str, str]] | None = None,
        texture_ids: Iterable[str] | None = None,
        folders: Iterable[str] | None = None,
    ) -> int:
        destination = Path(filename)
        destination.parent.mkdir(parents=True, exist_ok=True)
        game_identities = tuple(game_identities or ())
        texture_ids = tuple(texture_ids or ())
        folders = tuple(folders or ())
        if game_identities or texture_ids or folders:
            temporary_database = destination.with_name(
                f".{destination.name}.{uuid.uuid4().hex}.ps2tdb"
            )
            try:
                count = self.export_subset(
                    temporary_database,
                    game_identities=game_identities or None,
                    texture_ids=texture_ids or None,
                    folders=folders or None,
                )
                with SQLiteCatalog(temporary_database) as subset:
                    subset.export_manifest(destination)
                return count
            finally:
                temporary_database.unlink(missing_ok=True)
                Path(str(temporary_database) + "-wal").unlink(missing_ok=True)
                Path(str(temporary_database) + "-shm").unlink(missing_ok=True)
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
                            "file_name", "pcsx2_identifier", "pcsx2_identifier_explicit",
                            *HASH_FIELDS, "width", "height",
                            "image_format", "alpha", "transparency", "palette", "mipmap_count",
                            "description", "tags", "source_kind", "folder", "alpha_behavior",
                            "alpha_notes", "file_size", "related", "metadata",
                        )
                    }
                    json.dump(_portable(record), stream, ensure_ascii=False, separators=(",", ":"))
                    count += 1
                stream.write('], "contributors": [')
                contributors = self.connection.execute(
                    """SELECT DISTINCT c.id,c.display_name
                       FROM contributors c JOIN record_revisions r
                         ON r.contributor_id=c.id
                       ORDER BY c.id"""
                )
                for index, contributor in enumerate(contributors):
                    if index:
                        stream.write(",")
                    json.dump(dict(contributor), stream, ensure_ascii=False, separators=(",", ":"))
                stream.write('], "revisions": [')
                revisions = self.connection.execute(
                    """SELECT texture_id,contributor_id,revision,created_at,
                              payload_json,moderation_status
                       FROM record_revisions ORDER BY texture_id,revision"""
                )
                for index, revision in enumerate(revisions):
                    if index:
                        stream.write(",")
                    item = dict(revision)
                    item["payload"] = _portable(json.loads(item.pop("payload_json")))
                    json.dump(_portable(item), stream, ensure_ascii=False, separators=(",", ":"))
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

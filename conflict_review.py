"""Paged, local-only review of competing file versions in an SQLite catalog."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import queue
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable

try:
    import tkinter as tk
    from tkinter import messagebox, ttk
except ImportError:  # SQLite review remains usable in headless, non-GUI tools.
    tk = None
    messagebox = None
    ttk = None


DECISIONS = ("confirmed-distinct", "same-image", "keep-both")
DECISION_LABELS = {
    "confirmed-distinct": "Confirmed distinct",
    "same-image": "Same image",
    "keep-both": "Keep both",
}
DECISION_EXPLANATIONS = {
    "Confirmed distinct": "The versions represent distinct content.",
    "Same image": "The versions are considered the same image; their records remain separate.",
    "Keep both": "Keep both versions documented without asserting they are the same or distinct.",
}
EVIDENCE_EXPLANATIONS = {
    "Byte-identical": "All recorded file hashes match.",
    "Pixel-identical": "All recorded decoded pixel hashes match.",
    "Role disagreement": "Both original and replacement roles are recorded.",
    "Different content": "Recorded file hashes differ; this alone does not establish visual difference.",
    "Hash unknown": "At least one file hash is missing or invalid.",
}
EVIDENCE_VALUES = ("Byte-identical", "Pixel-identical", "Role disagreement",
                   "Different content", "Hash unknown")
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
MAX_FILTERED_BULK_GROUPS = 25
MAX_FILTERED_BULK_VERSIONS = 32
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_DECISION_TABLE = "local_conflict_review_decisions"
_PREFERENCE_TABLE = "local_conflict_review_preferences"
_CACHE_TABLE = "local_conflict_review_groups"
_DIRTY_TABLE = "local_conflict_review_dirty"
_TARGET_IMAGE_EXTENSIONS = frozenset({
    ".bmp", ".dds", ".gif", ".jpeg", ".jpg", ".png", ".tga", ".webp",
})


def _json_key(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _filename_key(value: str) -> str:
    filename = re.split(r"[/\\]", str(value or ""))[-1]
    suffix = Path(filename).suffix.casefold()
    if suffix in _TARGET_IMAGE_EXTENSIONS:
        filename = filename[:-len(suffix)]
    return filename.casefold()


def _sqlite_nocase(value: str) -> str:
    """Mirror SQLite's built-in NOCASE collation (ASCII A–Z only)."""
    return str(value).translate(str.maketrans(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz",
    ))


def _target_key(game_id: str, pcsx2_identifier: str, filename_key: str) -> str:
    return hashlib.sha256(
        _json_key([
            str(game_id), _sqlite_nocase(pcsx2_identifier), str(filename_key),
        ])
    ).hexdigest()


def _decision_key(target_key: str, signature: str) -> str:
    return hashlib.sha256(_json_key([target_key, signature])).hexdigest()


def _path_has_component(path: str, component: str) -> int:
    parts = re.split(r"[/\\]+", str(path))
    return int(
        str(component).casefold() in
        {part.casefold() for part in parts[:-1]}
    )


class _ConflictSignature:
    """Order-independent, constant-memory hash of a version/hash multiset."""

    def __init__(self) -> None:
        self.count = 0
        self.total = 0
        self.xor = 0
        self.unknown = False

    def step(
        self, version_id: Any, file_hash: Any, classification: Any,
        decoded_hash: Any,
    ) -> None:
        file_hash = str(file_hash or "").lower()
        if not _HASH_RE.fullmatch(file_hash):
            self.unknown = True
            return
        payload = _json_key([
            str(version_id), file_hash, str(classification or ""),
            str(decoded_hash or "").lower(),
        ])
        leaf = hashlib.sha256(b"conflict-review-version-v1\0" + payload).digest()
        value = int.from_bytes(leaf, "big")
        self.count += 1
        self.total = (self.total + value) % (1 << 256)
        self.xor ^= value

    def finalize(self) -> str | None:
        if self.unknown or not self.count:
            return None
        material = (
            self.count.to_bytes(8, "big")
            + self.total.to_bytes(32, "big")
            + self.xor.to_bytes(32, "big")
        )
        return hashlib.sha256(b"conflict-review-set-v1\0" + material).hexdigest()


def _register_aggregates(connection: sqlite3.Connection) -> None:
    connection.create_aggregate("conflict_review_signature", 4, _ConflictSignature)


def ensure_conflict_review_schema(connection: sqlite3.Connection) -> None:
    """Install private, rebuildable review data without SQL functions in triggers."""
    connection.execute(
        f"""CREATE TABLE IF NOT EXISTS {_DECISION_TABLE}(
                decision_key TEXT PRIMARY KEY,
                target_key TEXT NOT NULL,
                signature TEXT NOT NULL CHECK(length(signature)=64),
                decision TEXT NOT NULL CHECK(
                    decision IN ('confirmed-distinct','same-image','keep-both')
                ),
                updated_at TEXT NOT NULL
            )"""
    )
    connection.execute(
        f"""CREATE INDEX IF NOT EXISTS local_conflict_review_target_idx
            ON {_DECISION_TABLE}(target_key,signature)"""
    )
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_PREFERENCE_TABLE}(
        preference_id TEXT PRIMARY KEY, name TEXT NOT NULL,
        criteria_json TEXT NOT NULL, decision TEXT NOT NULL CHECK(
            decision IN ('confirmed-distinct','same-image','keep-both')
        ), created_at TEXT NOT NULL
    )""")
    connection.execute(
        f"CREATE INDEX IF NOT EXISTS local_conflict_review_preference_name_idx "
        f"ON {_PREFERENCE_TABLE}(name COLLATE NOCASE,preference_id)"
    )
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_CACHE_TABLE}(
        game_id TEXT NOT NULL, game TEXT NOT NULL, game_serial TEXT NOT NULL,
        executable_crc TEXT NOT NULL, region TEXT NOT NULL, revision TEXT NOT NULL,
        target TEXT NOT NULL COLLATE NOCASE, target_filename TEXT NOT NULL,
        filename_key TEXT NOT NULL, version_count INTEGER NOT NULL,
        distinct_file_hashes INTEGER NOT NULL, known_file_hash_count INTEGER NOT NULL,
        distinct_pixel_hashes INTEGER NOT NULL, known_pixel_hash_count INTEGER NOT NULL,
        original_count INTEGER NOT NULL, replacement_count INTEGER NOT NULL,
        missing_count INTEGER NOT NULL, signature TEXT, evidence TEXT NOT NULL,
        target_key TEXT NOT NULL,
        PRIMARY KEY(game_id, target, filename_key)
    )""")
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_DIRTY_TABLE}(
        game_id TEXT NOT NULL, target TEXT NOT NULL COLLATE NOCASE,
        filename TEXT NOT NULL, PRIMARY KEY(game_id,target,filename)
    )""")
    connection.execute("""CREATE TABLE IF NOT EXISTS local_conflict_review_cache_state(
        id INTEGER PRIMARY KEY CHECK(id=1), initialized INTEGER NOT NULL
    )""")
    connection.execute(
        "INSERT OR IGNORE INTO local_conflict_review_cache_state VALUES(1,0)"
    )
    for column, collation in (("game", " COLLATE NOCASE"), ("target", " COLLATE NOCASE"),
                              ("version_count", ""), ("evidence", " COLLATE NOCASE")):
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS local_conflict_review_sort_{column} "
            f"ON {_CACHE_TABLE}({column}{collation},game_id,target COLLATE NOCASE,filename_key)"
        )
    connection.execute("""CREATE INDEX IF NOT EXISTS local_conflict_review_texture_group
        ON textures(game_id,pcsx2_identifier COLLATE NOCASE)""")

    def mark_texture(prefix: str) -> str:
        return f"""INSERT OR IGNORE INTO {_DIRTY_TABLE}(game_id,target,filename)
            SELECT {prefix}.game_id,{prefix}.pcsx2_identifier,{prefix}.pcsx2_filename
            WHERE {prefix}.pcsx2_identifier_explicit=1
              AND trim({prefix}.pcsx2_identifier)<>'';"""

    def mark_version(prefix: str) -> str:
        return f"""INSERT OR IGNORE INTO {_DIRTY_TABLE}(game_id,target,filename)
            SELECT game_id,pcsx2_identifier,pcsx2_filename FROM textures
            WHERE id={prefix}.texture_id AND pcsx2_identifier_explicit=1
              AND trim(pcsx2_identifier)<>'';"""

    for name, event, body in (
        ("texture_insert", "INSERT ON textures", mark_texture("NEW")),
        ("texture_delete", "DELETE ON textures", mark_texture("OLD")),
        ("texture_update", "UPDATE OF id,game_id,pcsx2_identifier,pcsx2_filename,"
         "pcsx2_identifier_explicit ON textures", mark_texture("OLD") + mark_texture("NEW")),
        ("version_insert", "INSERT ON texture_file_versions", mark_version("NEW")),
        ("version_delete", "DELETE ON texture_file_versions", mark_version("OLD")),
        ("version_update", "UPDATE OF id,texture_id,file_sha256,decoded_pixel_hash,"
         "classification,available ON texture_file_versions",
         mark_version("OLD") + mark_version("NEW")),
    ):
        connection.execute(
            f"CREATE TRIGGER IF NOT EXISTS local_conflict_review_{name} "
            f"AFTER {event} BEGIN {body} END"
        )
    connection.execute(f"""CREATE TRIGGER IF NOT EXISTS local_conflict_review_texture_replace
        BEFORE INSERT ON textures BEGIN
            INSERT OR IGNORE INTO {_DIRTY_TABLE}(game_id,target,filename)
            SELECT game_id,pcsx2_identifier,pcsx2_filename FROM textures
            WHERE id=NEW.id AND pcsx2_identifier_explicit=1
              AND trim(pcsx2_identifier)<>'';
        END""")
    connection.execute(f"""CREATE TRIGGER IF NOT EXISTS local_conflict_review_version_replace
        BEFORE INSERT ON texture_file_versions BEGIN
            INSERT OR IGNORE INTO {_DIRTY_TABLE}(game_id,target,filename)
            SELECT t.game_id,t.pcsx2_identifier,t.pcsx2_filename
            FROM texture_file_versions v JOIN textures t ON t.id=v.texture_id
            WHERE (v.id=NEW.id OR (v.texture_id=NEW.texture_id
                    AND v.local_path_key=NEW.local_path_key AND v.file_sha256=NEW.file_sha256))
              AND t.pcsx2_identifier_explicit=1 AND trim(t.pcsx2_identifier)<>'';
        END""")
    connection.execute(f"""CREATE TRIGGER IF NOT EXISTS local_conflict_review_game_update
        AFTER UPDATE OF title,disc_serial,executable_crc,region,revision ON games
        BEGIN UPDATE {_CACHE_TABLE} SET game=NEW.title,game_serial=NEW.disc_serial,
            executable_crc=NEW.executable_crc,region=NEW.region,revision=NEW.revision
            WHERE game_id=NEW.id; END""")
    connection.execute(f"""CREATE TRIGGER IF NOT EXISTS local_conflict_review_game_delete
        AFTER DELETE ON games BEGIN
            DELETE FROM {_CACHE_TABLE} WHERE game_id=OLD.id;
            DELETE FROM {_DIRTY_TABLE} WHERE game_id=OLD.id;
        END""")
    connection.execute(f"""CREATE TRIGGER IF NOT EXISTS local_conflict_review_game_id_update
        AFTER UPDATE OF id ON games WHEN OLD.id<>NEW.id BEGIN
            DELETE FROM {_CACHE_TABLE} WHERE game_id=OLD.id;
            INSERT OR IGNORE INTO {_DIRTY_TABLE}(game_id,target,filename)
            SELECT game_id,pcsx2_identifier,pcsx2_filename FROM textures
            WHERE game_id IN (OLD.id,NEW.id) AND pcsx2_identifier_explicit=1
              AND trim(pcsx2_identifier)<>'';
        END""")


class ConflictReviewStore:
    """Bounded SQLite queries and hash-guarded local decisions for one catalog."""

    def __init__(self, catalog: Any):
        self.catalog = catalog
        self.connection = catalog.connection
        self._register_sql_functions(self.connection)
        had_transaction = self.connection.in_transaction
        ensure_conflict_review_schema(self.connection)
        if not had_transaction:
            self.connection.commit()

    @staticmethod
    def _group_ctes(scope: str = "", *, include_decisions: bool = True) -> str:
        return f"""
            WITH grouped AS (
                SELECT
                    g.id AS game_id,
                    g.title AS game,
                    g.disc_serial AS game_serial,
                    g.executable_crc,
                    g.region,
                    g.revision,
                    MIN(t.id) AS representative_id,
                    MIN(t.pcsx2_identifier COLLATE NOCASE) AS target,
                    MIN(t.pcsx2_filename) AS target_filename,
                    conflict_review_filename_key(
                        MIN(t.pcsx2_filename)
                    ) AS filename_key,
                    COUNT(v.id) AS version_count,
                    COUNT(DISTINCT CASE WHEN v.file_sha256<>'' THEN v.file_sha256 END)
                        AS distinct_file_hashes,
                    COUNT(CASE WHEN v.file_sha256<>'' THEN 1 END) AS known_file_hash_count,
                    COUNT(DISTINCT CASE
                        WHEN v.decoded_pixel_hash<>'' THEN v.decoded_pixel_hash END)
                        AS distinct_pixel_hashes,
                    COUNT(CASE WHEN v.decoded_pixel_hash<>'' THEN 1 END)
                        AS known_pixel_hash_count,
                    SUM(CASE WHEN v.classification='original' THEN 1 ELSE 0 END)
                        AS original_count,
                    SUM(CASE WHEN v.classification='replacement' THEN 1 ELSE 0 END)
                        AS replacement_count,
                    SUM(CASE WHEN v.available=0 THEN 1 ELSE 0 END) AS missing_count,
                    conflict_review_signature(
                        v.id,v.file_sha256,v.classification,v.decoded_pixel_hash
                    ) AS signature
                FROM games g
                JOIN textures t ON t.game_id=g.id
                JOIN texture_file_versions v ON v.texture_id=t.id
                WHERE t.pcsx2_identifier_explicit=1
                  AND trim(t.pcsx2_identifier)<>''
                  {scope}
                GROUP BY g.id,t.pcsx2_identifier COLLATE NOCASE,
                         conflict_review_filename_key(t.pcsx2_filename)
                HAVING COUNT(v.id)>1
            ),
            identified AS (
                SELECT grouped.*,
                       CASE
                           WHEN signature IS NOT NULL
                             AND known_file_hash_count=version_count
                             AND distinct_file_hashes=1
                             THEN 'Byte-identical'
                           WHEN known_pixel_hash_count=version_count
                             AND distinct_pixel_hashes=1 THEN 'Pixel-identical'
                           WHEN original_count>0 AND replacement_count>0
                             THEN 'Role disagreement'
                           WHEN signature IS NULL THEN 'Hash unknown'
                           ELSE 'Different content'
                       END AS evidence
                FROM grouped
            ),
            reviewed AS (
                SELECT identified.*,
                       {("d.decision AS saved_decision,d.decision_key" if include_decisions else
                         "NULL AS saved_decision,NULL AS decision_key")}
                FROM identified
                {f"""LEFT JOIN {_DECISION_TABLE} d
                  ON d.target_key=conflict_review_target_key(
                      identified.game_id,identified.target,identified.filename_key
                  )
                 AND d.signature=identified.signature""" if include_decisions else ""}
            )
        """

    def _refresh_cache(self) -> None:
        connection = self.connection
        columns = (
            "game_id,game,game_serial,executable_crc,region,revision,target,"
            "target_filename,filename_key,version_count,distinct_file_hashes,"
            "known_file_hash_count,distinct_pixel_hashes,known_pixel_hash_count,"
            "original_count,replacement_count,missing_count,signature,evidence"
        )
        select_columns = columns + ",conflict_review_target_key(game_id,target,filename_key)"
        insert_columns = columns + ",target_key"
        initialized = connection.execute(
            "SELECT initialized FROM local_conflict_review_cache_state WHERE id=1"
        ).fetchone()[0]
        if not initialized:
            connection.execute(
                self._group_ctes()
                + f" INSERT INTO {_CACHE_TABLE}({insert_columns}) "
                  f"SELECT {select_columns} FROM identified"
            )
            connection.execute(f"DELETE FROM {_DIRTY_TABLE}")
            connection.execute(
                "UPDATE local_conflict_review_cache_state SET initialized=1 WHERE id=1"
            )
            return
        # Dirty keys retain raw filenames so triggers work on any SQLite connection.
        # Process in bounded batches; distinct raw names can normalize to one group.
        while True:
            dirty = connection.execute(
                f"SELECT game_id,target,filename FROM {_DIRTY_TABLE} LIMIT 256"
            ).fetchall()
            if not dirty:
                break
            groups = {
                (row[0], _sqlite_nocase(row[1]), _filename_key(row[2]))
                for row in dirty
            }
            for game_id, target, filename_key in groups:
                connection.execute(
                    f"DELETE FROM {_CACHE_TABLE} WHERE game_id=? "
                    "AND target=? COLLATE NOCASE AND filename_key=?",
                    (game_id, target, filename_key),
                )
                scope = """AND g.id=? AND t.pcsx2_identifier=? COLLATE NOCASE
                           AND conflict_review_filename_key(t.pcsx2_filename)=?"""
                connection.execute(
                    self._group_ctes(scope)
                    + f" INSERT INTO {_CACHE_TABLE}({insert_columns}) "
                      f"SELECT {select_columns} FROM identified",
                    (game_id, target, filename_key),
                )
            connection.executemany(
                f"DELETE FROM {_DIRTY_TABLE} WHERE game_id=? AND target=? COLLATE NOCASE "
                "AND filename=?", [tuple(row) for row in dirty],
            )

    @staticmethod
    def _register_target_function(connection: sqlite3.Connection) -> None:
        connection.create_function(
            "conflict_review_target_key", 3, _target_key, deterministic=True,
        )
        connection.create_function(
            "conflict_review_filename_key", 1, _filename_key, deterministic=True,
        )
        connection.create_function(
            "conflict_review_decision_key", 2, _decision_key, deterministic=True,
        )
        connection.create_function(
            "conflict_review_path_has_component", 2, _path_has_component,
            deterministic=True,
        )

    def _register_sql_functions(self, connection: sqlite3.Connection) -> None:
        _register_aggregates(connection)
        self._register_target_function(connection)

    @staticmethod
    def _filters(
        *, search: str, evidence: str, review_state: str,
        game_id: str = "", release: str = "",
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        if game_id:
            clauses.append("game_id=?")
            parameters.append(game_id)
        if release:
            clauses.append("game_id=?")
            parameters.append(release)
        needle = search.strip()
        if needle:
            escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append(
                """(game LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR game_serial LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR region LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR revision LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR target LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR target_filename LIKE ? ESCAPE '\\' COLLATE NOCASE)"""
            )
            parameters.extend([f"%{escaped}%"] * 6)
        if evidence != "All evidence":
            clauses.append("evidence=?")
            parameters.append(evidence)
        if review_state == "Needs review":
            clauses.append("saved_decision IS NULL")
        elif review_state == "Reviewed":
            clauses.append("saved_decision IS NOT NULL")
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), parameters

    @staticmethod
    def candidates_page(
        connection: sqlite3.Connection, *, search: str = "",
        release_id: str | None = None,
        limit: int = DEFAULT_PAGE_SIZE, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Read a bounded page of undecided conflict groups without changing catalog state."""
        if not 1 <= limit <= MAX_PAGE_SIZE or offset < 0:
            raise ValueError("Conflict pages must have a valid limit and non-negative offset.")
        proxy = object.__new__(ConflictReviewStore)
        proxy.connection = connection
        proxy._register_sql_functions(connection)
        has_decisions = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (_DECISION_TABLE,),
        ).fetchone() is not None
        where, parameters = ConflictReviewStore._filters(
            search=search, evidence="All evidence", review_state="Needs review",
        )
        scope = "AND g.id=?" if release_id else ""
        scope_parameters = [release_id] if release_id else []
        ctes = ConflictReviewStore._group_ctes(
            scope=scope, include_decisions=has_decisions,
        )
        total = int(connection.execute(
            ctes + " SELECT COUNT(*) FROM reviewed" + where,
            [*scope_parameters, *parameters],
        ).fetchone()[0])
        rows = [
            dict(row) for row in connection.execute(
                ctes + """ SELECT * FROM reviewed""" + where + """
                ORDER BY game COLLATE NOCASE,game_serial COLLATE NOCASE,game_id,
                         target COLLATE NOCASE,filename_key
                LIMIT ? OFFSET ?""",
                [*scope_parameters, *parameters, limit, offset],
            )
        ]
        for row in rows:
            row["target_key"] = _target_key(
                row["game_id"], row["target"], row["filename_key"],
            )
            row["decision_label"] = DECISION_LABELS.get(row.get("saved_decision"), "")
            row["can_decide"] = bool(row["signature"])
        return rows, total

    def page(
        self,
        *,
        limit: int = DEFAULT_PAGE_SIZE,
        after: tuple[Any, str, str, str] | None = None,
        search: str = "",
        evidence: str = "All evidence",
        review_state: str = "All",
        sort: str = "game",
        descending: bool = False,
        game_id: str = "",
        release: str = "",
    ) -> dict[str, Any]:
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError(f"Page size must be between 1 and {MAX_PAGE_SIZE}.")
        if evidence != "All evidence" and evidence not in EVIDENCE_VALUES:
            raise ValueError("Unknown evidence filter.")
        if review_state not in ("All", "Needs review", "Reviewed"):
            raise ValueError("Unknown review-state filter.")
        sort_columns = {
            "game": "game",
            "target": "target",
            "versions": "version_count",
            "evidence": "evidence",
        }
        if sort not in sort_columns:
            raise ValueError("Unknown conflict sort column.")
        connection = self.connection
        self._register_sql_functions(connection)
        where, parameters = self._filters(
            search=search, evidence=evidence, review_state=review_state,
            game_id=game_id, release=release,
        )
        count_parameters = list(parameters)
        sort_expression = sort_columns[sort]
        direction = "DESC" if descending else "ASC"
        compare = "<" if descending else ">"
        text_sort = sort != "versions"
        sort_operand = (
            f"{sort_expression} COLLATE NOCASE" if text_sort else sort_expression
        )
        sort_parameter = "? COLLATE NOCASE" if text_sort else "?"
        cursor_clause = ""
        if after is not None:
            cursor_clause = f"""
                {"AND" if where else "WHERE"}
                ({sort_operand},game_id,target COLLATE NOCASE,filename_key)
                {compare} ({sort_parameter},?,?,?)
            """
            parameters.extend(after)
        sql = f"""
            WITH reviewed AS (
                SELECT c.*,d.decision AS saved_decision,d.decision_key
                FROM {_CACHE_TABLE} c
                LEFT JOIN {_DECISION_TABLE} d
                  ON d.target_key=c.target_key AND d.signature=c.signature
            )
            SELECT reviewed.* FROM reviewed
            {where}
            {cursor_clause}
            ORDER BY {sort_operand} {direction},
                     game_id {direction}, target COLLATE NOCASE {direction},
                     filename_key {direction}
            LIMIT ?
        """
        connection.execute("SAVEPOINT conflict_review_page")
        try:
            self._refresh_cache()
            if review_state == "All":
                count_sql = f"SELECT COUNT(*) FROM {_CACHE_TABLE} {where}"
            else:
                count_sql = f"""SELECT COUNT(*) FROM (
                    SELECT c.*,d.decision AS saved_decision
                    FROM {_CACHE_TABLE} c
                    LEFT JOIN {_DECISION_TABLE} d
                      ON d.target_key=c.target_key AND d.signature=c.signature
                ) {where}"""
            total_count = connection.execute(count_sql, count_parameters).fetchone()[0]
            rows = [dict(row) for row in connection.execute(sql, [*parameters, limit + 1])]
            connection.execute("RELEASE conflict_review_page")
        except BaseException:
            try:
                connection.execute("ROLLBACK TO conflict_review_page")
                connection.execute("RELEASE conflict_review_page")
            except sqlite3.Error:
                pass
            raise
        has_more = len(rows) > limit
        rows = rows[:limit]
        for row in rows:
            row["target_key"] = _target_key(
                row["game_id"], row["target"], row["filename_key"],
            )
            row["decision_label"] = DECISION_LABELS.get(row["saved_decision"], "")
            row["can_decide"] = bool(row["signature"])
        next_cursor = None
        if rows and has_more:
            last = rows[-1]
            next_cursor = (
                last[sort_columns[sort]], last["game_id"], last["target"],
                last["filename_key"],
            )
        return {"rows": rows, "has_more": has_more, "next_cursor": next_cursor,
                "total_count": total_count}

    def filtered_snapshot(
        self,
        *,
        limit: int = MAX_FILTERED_BULK_GROUPS,
        search: str = "",
        evidence: str = "All evidence",
        review_state: str = "Needs review",
        sort: str = "game",
        descending: bool = False,
        game_id: str = "",
        release: str = "",
    ) -> dict[str, Any]:
        """Capture a bounded, read-only snapshot of the filtered undecided queue."""
        if not 1 <= limit <= MAX_FILTERED_BULK_GROUPS:
            raise ValueError(
                f"Filtered bulk decisions are limited to {MAX_FILTERED_BULK_GROUPS} groups."
            )
        if evidence != "All evidence" and evidence not in EVIDENCE_VALUES:
            raise ValueError("Unknown conflict evidence filter.")
        if review_state not in ("All", "Needs review", "Reviewed"):
            raise ValueError("Unknown review-state filter.")
        sort_columns = {
            "game": "game",
            "target": "target",
            "versions": "version_count",
            "evidence": "evidence",
        }
        if sort not in sort_columns:
            raise ValueError("Unknown conflict sort column.")

        connection = self.connection
        self._register_sql_functions(connection)
        connection.execute("BEGIN")
        try:
            initialized = connection.execute(
                "SELECT initialized FROM local_conflict_review_cache_state WHERE id=1"
            ).fetchone()
            if initialized is None or not initialized[0]:
                raise ValueError("Refresh the conflict queue before applying a filtered decision.")
            if connection.execute(
                f"SELECT 1 FROM {_DIRTY_TABLE} LIMIT 1"
            ).fetchone() is not None:
                raise ValueError("The filtered conflict queue changed. Refresh it and try again.")

            where, parameters = self._filters(
                search=search, evidence=evidence, review_state=review_state,
                game_id=game_id, release=release,
            )
            undecided = f"{' AND' if where else ' WHERE'} saved_decision IS NULL"
            column = sort_columns[sort]
            direction = "DESC" if descending else "ASC"
            rows = [
                dict(row) for row in connection.execute(
                    f"""WITH reviewed AS (
                            SELECT c.*,d.decision AS saved_decision,d.decision_key
                            FROM {_CACHE_TABLE} c
                            LEFT JOIN {_DECISION_TABLE} d
                              ON d.target_key=c.target_key AND d.signature=c.signature
                        )
                        SELECT * FROM reviewed{where}{undecided}
                        ORDER BY {column} COLLATE NOCASE {direction},
                                 game_id {direction},target COLLATE NOCASE {direction},
                                 filename_key {direction}
                        LIMIT ?""",
                    [*parameters, limit + 1],
                )
            ]
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

        has_more = len(rows) > limit
        rows = rows[:limit]
        for row in rows:
            row["target_key"] = _target_key(
                row["game_id"], row["target"], row["filename_key"],
            )
            row["decision_label"] = DECISION_LABELS.get(row["saved_decision"], "")
            row["can_decide"] = bool(row["signature"])
        oversized = [
            row for row in rows
            if row["version_count"] > MAX_FILTERED_BULK_VERSIONS
        ]
        actionable = [
            row for row in rows
            if row["can_decide"] and row["version_count"] <= MAX_FILTERED_BULK_VERSIONS
        ]
        return {
            "groups": actionable,
            "candidate_count": len(rows),
            "actionable_count": len(actionable),
            "unknown_signature_count": sum(
                1 for row in rows
                if row["version_count"] <= MAX_FILTERED_BULK_VERSIONS
                and not row["can_decide"]
            ),
            "oversized_count": len(oversized),
            "has_more": has_more,
            "limit": limit,
        }

    def versions_page(
        self,
        game_id: str,
        target: str,
        filename_key: str,
        *,
        after_id: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError(f"Version page size must be between 1 and {MAX_PAGE_SIZE}.")
        self._register_sql_functions(self.connection)
        rows = self.connection.execute(
            """SELECT v.*,t.id AS texture_id,t.pcsx2_identifier,t.pcsx2_filename,
                      t.description,t.alpha_behavior,t.alpha_notes,t.folder,t.tags_json,
                      g.title AS game,g.disc_serial AS game_serial,g.region,g.revision
               FROM games g
               JOIN textures t ON t.game_id=g.id
               JOIN texture_file_versions v ON v.texture_id=t.id
               WHERE g.id=? AND t.pcsx2_identifier=? COLLATE NOCASE
                 AND t.pcsx2_identifier_explicit=1
                 AND conflict_review_filename_key(t.pcsx2_filename)=?
                 AND v.id>?
               ORDER BY v.id LIMIT ?""",
            (game_id, target, filename_key, after_id, limit + 1),
        ).fetchall()
        has_more = len(rows) > limit
        result = [dict(row) for row in rows[:limit]]
        for row in result:
            try:
                row["available"] = bool(
                    row["available"] and Path(row["local_path"]).is_file()
                )
            except OSError:
                row["available"] = False
        return {
            "rows": result,
            "has_more": has_more,
            "next_id": result[-1]["id"] if result and has_more else None,
        }

    def current_signature(
        self, game_id: str, target: str, filename_key: str,
    ) -> str | None:
        self._register_sql_functions(self.connection)
        row = self.connection.execute(
            """SELECT conflict_review_signature(
                       v.id,v.file_sha256,v.classification,v.decoded_pixel_hash
                   ) AS signature
               FROM games g
               JOIN textures t ON t.game_id=g.id
               JOIN texture_file_versions v ON v.texture_id=t.id
               WHERE g.id=? AND t.pcsx2_identifier=? COLLATE NOCASE
                 AND t.pcsx2_identifier_explicit=1
                 AND conflict_review_filename_key(t.pcsx2_filename)=?
               GROUP BY g.id,t.pcsx2_identifier COLLATE NOCASE,
                        conflict_review_filename_key(t.pcsx2_filename)
               HAVING COUNT(v.id)>1""",
            (game_id, target, filename_key),
        ).fetchone()
        return row["signature"] if row else None

    def save_decision(
        self,
        *,
        game_id: str,
        target: str,
        filename_key: str,
        expected_signature: str,
        decision: str,
        on_change: Callable[[str, str | None], Any] | None = None,
    ) -> str:
        return self.save_decisions(
            [{
                "game_id": game_id, "target": target, "filename_key": filename_key,
                "signature": expected_signature,
            }],
            decision=decision, on_change=on_change,
        )[0]

    def save_decisions(
        self,
        groups: list[dict[str, str]],
        *,
        decision: str,
        require_undecided: bool = False,
        expected_revision: tuple[int, int] | None = None,
        on_change: Callable[[str, str | None], Any] | None = None,
    ) -> list[str]:
        if decision not in DECISIONS:
            raise ValueError("Choose one of the supported non-destructive decisions.")
        if not groups:
            return []
        if require_undecided and len(groups) > MAX_FILTERED_BULK_GROUPS:
            raise ValueError(
                f"Filtered bulk decisions are limited to {MAX_FILTERED_BULK_GROUPS} groups."
            )
        if any(not _HASH_RE.fullmatch(str(group.get("signature") or ""))
               for group in groups):
            raise ValueError("A decision requires known file hashes for every version.")
        token: str | None = None
        create_capture = getattr(self.catalog, "create_catalog_undo_capture", None)
        finalize_capture = getattr(self.catalog, "finalize_catalog_undo_capture", None)
        changes_before_capture = self.connection.total_changes
        if callable(create_capture):
            token = create_capture()
        capture_changes = self.connection.total_changes - changes_before_capture
        transaction_revision = (
            (expected_revision[0], expected_revision[1] + capture_changes)
            if require_undecided and expected_revision is not None else None
        )
        changed = False
        try:
            transaction = getattr(self.catalog, "transaction", None)
            if callable(transaction):
                with transaction() as connection:
                    changed = self._apply_decisions(
                        connection, groups, decision,
                        require_undecided=require_undecided,
                        expected_revision=transaction_revision,
                    )
            else:
                connection = self.connection
                connection.execute("BEGIN IMMEDIATE")
                try:
                    changed = self._apply_decisions(
                        connection, groups, decision,
                        require_undecided=require_undecided,
                        expected_revision=transaction_revision,
                    )
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
        except BaseException:
            if token and callable(getattr(self.catalog, "discard_catalog_undo_capture", None)):
                self.catalog.discard_catalog_undo_capture(token)
            raise

        if not changed:
            if token and callable(getattr(self.catalog, "discard_catalog_undo_capture", None)):
                self.catalog.discard_catalog_undo_capture(token)
            return [
                _decision_key(
                    _target_key(
                        group["game_id"], group["target"], group["filename_key"],
                    ),
                    group["signature"],
                )
                for group in groups
            ]

        label = "Review local file conflict"
        if on_change is not None:
            try:
                on_change(label, token)
            except Exception:
                if token and callable(finalize_capture):
                    try:
                        finalize_capture(token)
                    except (ValueError, sqlite3.Error):
                        pass
                raise
        elif token and callable(finalize_capture):
            finalize_capture(token)
        return [
            _decision_key(
                _target_key(group["game_id"], group["target"], group["filename_key"]),
                group["signature"],
            )
            for group in groups
        ]

    def _apply_decisions(
        self,
        connection: sqlite3.Connection,
        groups: list[dict[str, str]],
        decision: str,
        *,
        require_undecided: bool = False,
        expected_revision: tuple[int, int] | None = None,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[int], Any] | None = None,
    ) -> bool:
        if require_undecided and expected_revision is not None:
            actual_data_version = int(
                connection.execute("PRAGMA data_version").fetchone()[0]
            )
            actual_revision = (actual_data_version, int(connection.total_changes))
            if actual_revision != expected_revision:
                raise ValueError(
                    "The catalog changed while the filtered decision was awaiting "
                    "confirmation. No decisions were saved; refresh and try again."
                )
        changed = False
        seen: set[str] = set()
        for index, group in enumerate(groups, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Conflict review canceled; no decisions were saved.")
            game_id, target = group["game_id"], group["target"]
            filename_key, expected = group["filename_key"], group["signature"]
            target_key = _target_key(game_id, target, filename_key)
            if target_key in seen:
                raise ValueError("The selection contains a duplicate target.")
            seen.add(target_key)
            if require_undecided:
                version_count = connection.execute(
                    """SELECT COUNT(*) FROM (
                           SELECT v.id
                           FROM games g
                           JOIN textures t ON t.game_id=g.id
                           JOIN texture_file_versions v ON v.texture_id=t.id
                           WHERE g.id=? AND t.pcsx2_identifier=? COLLATE NOCASE
                             AND t.pcsx2_identifier_explicit=1
                             AND conflict_review_filename_key(t.pcsx2_filename)=?
                           LIMIT ?
                       )""",
                    (
                        game_id, target, filename_key,
                        MAX_FILTERED_BULK_VERSIONS + 1,
                    ),
                ).fetchone()[0]
                if version_count > MAX_FILTERED_BULK_VERSIONS:
                    raise ValueError(
                        "A filtered target now exceeds the per-group version limit. "
                        "No decisions were saved; refresh and review it separately."
                    )
            actual = self.current_signature(game_id, target, filename_key)
            if actual != expected:
                raise ValueError(
                    "A selected target changed or has unknown hashes. "
                    "Refresh and review the selection again."
                )
            existing = connection.execute(
                f"""SELECT decision FROM {_DECISION_TABLE}
                    WHERE target_key=? AND signature=?""",
                (target_key, actual),
            ).fetchone()
            if existing is not None:
                if require_undecided:
                    raise ValueError(
                        "A filtered target was already reviewed. No decisions were saved; "
                        "refresh the conflict queue and try again."
                    )
                if existing["decision"] == decision:
                    continue
            self._write_decision(
                connection, game_id, target, filename_key, actual, decision,
            )
            changed = True
            if progress_callback is not None:
                progress_callback(index)
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Conflict review canceled; no decisions were saved.")
        return changed

    @staticmethod
    def _write_decision(
        connection: sqlite3.Connection,
        game_id: str,
        target: str,
        filename_key: str,
        signature: str,
        decision: str,
    ) -> None:
        target_key = _target_key(game_id, target, filename_key)
        connection.execute(
            f"""INSERT INTO {_DECISION_TABLE}(
                    decision_key,target_key,signature,decision,updated_at
                ) VALUES(?,?,?,?,?)
                ON CONFLICT(decision_key) DO UPDATE SET
                    decision=excluded.decision,updated_at=excluded.updated_at""",
            (
                _decision_key(target_key, signature), target_key, signature, decision,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )

    @staticmethod
    def _clean_preference_criteria(criteria: dict[str, Any]) -> dict[str, Any]:
        allowed = {"source_kind", "classification", "image_format", "folder_component",
                   "width", "height", "alpha"}
        if not isinstance(criteria, dict) or set(criteria) - allowed:
            raise ValueError("A conflict preference contains unsupported criteria.")
        cleaned: dict[str, Any] = {}
        for key in ("source_kind", "classification", "image_format", "folder_component"):
            value = criteria.get(key)
            if value is not None and value != "":
                if not isinstance(value, str) or len(value) > 160 or "\x00" in value:
                    raise ValueError("A conflict preference contains an invalid text value.")
                cleaned[key] = value.strip().casefold() if key != "folder_component" \
                    else value.strip()
        for key in ("width", "height"):
            value = criteria.get(key)
            if value is not None:
                if type(value) is not int or value < 1 or value > 131072:
                    raise ValueError("A conflict preference contains invalid dimensions.")
                cleaned[key] = value
        if "alpha" in criteria and criteria["alpha"] is not None:
            if type(criteria["alpha"]) is not bool:
                raise ValueError("A conflict preference contains an invalid alpha value.")
            cleaned["alpha"] = criteria["alpha"]
        if not cleaned:
            raise ValueError("Choose at least one version attribute for the preference.")
        return cleaned

    @staticmethod
    def _preference_match_sql(criteria: dict[str, Any], group_alias: str = "c") -> tuple[str, list[Any]]:
        clauses = [
            f"t.game_id={group_alias}.game_id",
            f"t.pcsx2_identifier={group_alias}.target COLLATE NOCASE",
            "t.pcsx2_identifier_explicit=1",
            f"conflict_review_filename_key(t.pcsx2_filename)={group_alias}.filename_key",
        ]
        parameters: list[Any] = []
        version_clauses = []
        for key in ("source_kind", "classification", "image_format"):
            if key in criteria:
                field = "image_format" if key == "image_format" else key
                version_clauses.append(f"lower(v.{field})=lower(?)")
                parameters.append(criteria[key])
        for key in ("width", "height"):
            if key in criteria:
                version_clauses.append(f"v.{key}=?")
                parameters.append(criteria[key])
        if "alpha" in criteria:
            version_clauses.append("v.alpha=?")
            parameters.append(int(criteria["alpha"]))
        if "folder_component" in criteria:
            version_clauses.append(
                "conflict_review_path_has_component(v.local_path,?)=1"
            )
            parameters.append(criteria["folder_component"])
        clauses.extend(version_clauses)
        return (
            f"EXISTS (SELECT 1 FROM textures t "
            f"JOIN texture_file_versions v ON v.texture_id=t.id "
            f"WHERE {' AND '.join(clauses)})",
            parameters,
        )

    def save_preference(
        self, name: str, criteria: dict[str, Any], *, decision: str,
        preference_id: str | None = None,
        on_change: Callable[[str, str | None], Any] | None = None,
    ) -> str:
        clean_name = str(name).strip()
        if not clean_name or len(clean_name) > 120 or "\x00" in clean_name:
            raise ValueError("Enter a preference name up to 120 characters.")
        if decision not in DECISIONS:
            raise ValueError("Choose one of the supported review decisions.")
        clean_criteria = self._clean_preference_criteria(criteria)
        if preference_id is not None and not self.connection.execute(
            f"SELECT 1 FROM {_PREFERENCE_TABLE} WHERE preference_id=?", (preference_id,),
        ).fetchone():
            raise ValueError("The selected review preference no longer exists.")
        if preference_id is None:
            preference_id = hashlib.sha256(
                _json_key([clean_name, clean_criteria, decision,
                           datetime.now(timezone.utc).isoformat()])
            ).hexdigest()
        create_capture = getattr(self.catalog, "create_catalog_undo_capture", None)
        token = create_capture() if callable(create_capture) else None
        try:
            with self.catalog.transaction() if callable(
                getattr(self.catalog, "transaction", None)
            ) else _connection_transaction(self.connection):
                if self.connection.execute(
                    f"SELECT 1 FROM {_PREFERENCE_TABLE} WHERE preference_id=?",
                    (preference_id,),
                ).fetchone():
                    self.connection.execute(
                        f"""UPDATE {_PREFERENCE_TABLE}
                            SET name=?,criteria_json=?,decision=? WHERE preference_id=?""",
                        (clean_name, _json_key(clean_criteria).decode("utf-8"),
                         decision, preference_id),
                    )
                else:
                    self.connection.execute(
                        f"""INSERT INTO {_PREFERENCE_TABLE}(
                               preference_id,name,criteria_json,decision,created_at
                           ) VALUES(?,?,?,?,?)""",
                        (
                            preference_id, clean_name,
                            _json_key(clean_criteria).decode("utf-8"),
                            decision, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        ),
                    )
        except BaseException:
            if token and callable(getattr(self.catalog, "discard_catalog_undo_capture", None)):
                self.catalog.discard_catalog_undo_capture(token)
            raise
        self._finish_preference_capture(token, "Save conflict review preference", on_change)
        return preference_id

    def delete_preference(
        self, preference_id: str, *,
        on_change: Callable[[str, str | None], Any] | None = None,
    ) -> bool:
        if not self.connection.execute(
            f"SELECT 1 FROM {_PREFERENCE_TABLE} WHERE preference_id=?", (preference_id,),
        ).fetchone():
            return False
        create_capture = getattr(self.catalog, "create_catalog_undo_capture", None)
        token = create_capture() if callable(create_capture) else None
        try:
            with self.catalog.transaction() if callable(
                getattr(self.catalog, "transaction", None)
            ) else _connection_transaction(self.connection):
                changed = self.connection.execute(
                    f"DELETE FROM {_PREFERENCE_TABLE} WHERE preference_id=?",
                    (preference_id,),
                ).rowcount > 0
        except BaseException:
            if token and callable(getattr(self.catalog, "discard_catalog_undo_capture", None)):
                self.catalog.discard_catalog_undo_capture(token)
            raise
        if changed:
            self._finish_preference_capture(
                token, "Delete conflict review preference", on_change,
            )
        elif token and callable(getattr(self.catalog, "discard_catalog_undo_capture", None)):
            self.catalog.discard_catalog_undo_capture(token)
        return changed

    def _finish_preference_capture(
        self, token: str | None, label: str,
        on_change: Callable[[str, str | None], Any] | None,
    ) -> None:
        if token is None:
            return
        finalize = getattr(self.catalog, "finalize_catalog_undo_capture", None)
        if on_change is not None:
            try:
                on_change(label, token)
            except Exception:
                if callable(finalize):
                    try:
                        finalize(token)
                    except (ValueError, sqlite3.Error):
                        pass
                raise
        elif callable(finalize):
            finalize(token)

    def list_preferences(self) -> list[dict[str, Any]]:
        return [
            {**dict(row), "criteria": json.loads(row["criteria_json"])}
            for row in self.connection.execute(
                f"SELECT * FROM {_PREFERENCE_TABLE} ORDER BY name COLLATE NOCASE,preference_id"
            )
        ]

    def preview_preference(
        self, preference_id: str, *, limit: int = 20,
        after: tuple[str, str, str, str] | None = None,
    ) -> dict[str, Any]:
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError(f"Preview page size must be between 1 and {MAX_PAGE_SIZE}.")
        self._register_sql_functions(self.connection)
        preference = self.connection.execute(
            f"SELECT criteria_json FROM {_PREFERENCE_TABLE} WHERE preference_id=?",
            (preference_id,),
        ).fetchone()
        if preference is None:
            raise ValueError("The selected review preference no longer exists.")
        criteria = self._clean_preference_criteria(json.loads(preference["criteria_json"]))
        match_sql, parameters = self._preference_match_sql(criteria)
        self.connection.execute("SAVEPOINT conflict_review_preference_preview")
        try:
            self._refresh_cache()
            where = f"WHERE {match_sql}"
            total = self.connection.execute(
                f"SELECT COUNT(*) FROM {_CACHE_TABLE} c {where}", parameters,
            ).fetchone()[0]
            undecided = self.connection.execute(
                f"""SELECT COUNT(*) FROM {_CACHE_TABLE} c
                    WHERE {match_sql} AND NOT EXISTS (
                      SELECT 1 FROM {_DECISION_TABLE} d
                      WHERE d.target_key=conflict_review_target_key(
                          c.game_id,c.target,c.filename_key)
                        AND d.signature=c.signature)""",
                parameters,
            ).fetchone()[0]
            cursor_sql = ""
            page_parameters = list(parameters)
            if after is not None:
                cursor_sql = " AND (c.game COLLATE NOCASE,c.game_id,c.target COLLATE NOCASE," \
                    "c.filename_key)>(?,?,?,?)"
                page_parameters.extend(after)
            rows = [
                dict(row) for row in self.connection.execute(
                    f"""SELECT c.*,d.decision AS saved_decision
                        FROM {_CACHE_TABLE} c
                        LEFT JOIN {_DECISION_TABLE} d
                          ON d.target_key=conflict_review_target_key(
                              c.game_id,c.target,c.filename_key)
                         AND d.signature=c.signature
                        {where}{cursor_sql}
                        ORDER BY c.game COLLATE NOCASE,c.game_id,
                                 c.target COLLATE NOCASE,c.filename_key LIMIT ?""",
                    [*page_parameters, limit + 1],
                )
            ]
            self.connection.execute("RELEASE conflict_review_preference_preview")
        except BaseException:
            self.connection.execute("ROLLBACK TO conflict_review_preference_preview")
            self.connection.execute("RELEASE conflict_review_preference_preview")
            raise
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = None
        if rows and has_more:
            last = rows[-1]
            next_cursor = (last["game"], last["game_id"], last["target"], last["filename_key"])
        return {
            "total_count": total, "undecided_count": undecided, "rows": rows,
            "has_more": has_more, "next_cursor": next_cursor,
        }

    def apply_preference(
        self, preference_id: str, *,
        on_change: Callable[[str, str | None], Any] | None = None,
    ) -> int:
        self._register_sql_functions(self.connection)
        preference = self.connection.execute(
            f"""SELECT name,criteria_json,decision FROM {_PREFERENCE_TABLE}
                WHERE preference_id=?""", (preference_id,),
        ).fetchone()
        if preference is None:
            raise ValueError("The selected review preference no longer exists.")
        criteria = self._clean_preference_criteria(json.loads(preference["criteria_json"]))
        match_sql, parameters = self._preference_match_sql(criteria)
        self.connection.execute("SAVEPOINT conflict_review_preference_cache")
        try:
            self._refresh_cache()
            self.connection.execute("RELEASE conflict_review_preference_cache")
        except BaseException:
            self.connection.execute("ROLLBACK TO conflict_review_preference_cache")
            self.connection.execute("RELEASE conflict_review_preference_cache")
            raise
        create_capture = getattr(self.catalog, "create_catalog_undo_capture", None)
        token = create_capture() if callable(create_capture) else None
        try:
            with self.catalog.transaction() if callable(
                getattr(self.catalog, "transaction", None)
            ) else _connection_transaction(self.connection):
                inserted = self.connection.execute(
                    f"""INSERT OR IGNORE INTO {_DECISION_TABLE}(
                           decision_key,target_key,signature,decision,updated_at
                       )
                       SELECT conflict_review_decision_key(
                                  conflict_review_target_key(c.game_id,c.target,c.filename_key),
                                  c.signature),
                              conflict_review_target_key(c.game_id,c.target,c.filename_key),
                              c.signature,?,?
                       FROM {_CACHE_TABLE} c
                       WHERE c.signature IS NOT NULL AND {match_sql}
                         AND NOT EXISTS (
                           SELECT 1 FROM {_DECISION_TABLE} d
                           WHERE d.target_key=conflict_review_target_key(
                               c.game_id,c.target,c.filename_key)
                             AND d.signature=c.signature)""",
                    (preference["decision"],
                     datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     *parameters),
                )
                count = inserted.rowcount
        except BaseException:
            if token and callable(getattr(self.catalog, "discard_catalog_undo_capture", None)):
                self.catalog.discard_catalog_undo_capture(token)
            raise
        if count:
            self._finish_preference_capture(
                token, f"Apply conflict preference: {preference['name']}", on_change,
            )
        elif token and callable(getattr(self.catalog, "discard_catalog_undo_capture", None)):
            self.catalog.discard_catalog_undo_capture(token)
        return count


class _ReviewWorker:
    def __init__(
        self, filename: str, operation: str, arguments: dict[str, Any],
        *, background_tasks: list[dict[str, Any]] | None = None,
    ):
        self.filename = filename
        self.operation = operation
        self.arguments = arguments
        self.cancel = threading.Event()
        self.background_tasks = background_tasks
        self.task_state: dict[str, Any] = {
            "filename": filename, "operation": operation, "kind": "conflict_review",
            "thread": None, "connection": None, "closed": False,
        }
        self.result: queue.Queue[tuple[int, Any, Exception | None]] | None = None
        self.generation = 0
        self.thread: threading.Thread | None = None

    def stop(self) -> None:
        self.cancel.set()
        connection = self.task_state.get("connection")
        if connection is not None:
            try:
                connection.interrupt()
            except sqlite3.Error:
                pass

    def start(
        self,
        result: queue.Queue[tuple[int, Any, Exception | None]],
        generation: int,
    ) -> None:
        self.result = result
        self.generation = generation

        def run() -> None:
            connection: sqlite3.Connection | None = None
            try:
                if self.task_state["closed"]:
                    return
                path = Path(self.filename).expanduser().resolve()
                mode = "ro" if self.operation == "filtered_snapshot" else "rw"
                connection = sqlite3.connect(
                    path.as_uri() + f"?mode={mode}", uri=True, timeout=0.5,
                )
                self.task_state["connection"] = connection
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA busy_timeout=500")
                _register_aggregates(connection)
                connection.create_function(
                    "conflict_review_target_key", 3, _target_key, deterministic=True,
                )
                connection.create_function(
                    "conflict_review_filename_key", 1, _filename_key, deterministic=True,
                )
                connection.set_progress_handler(
                    lambda: int(self.cancel.is_set() or self.task_state["closed"]), 1000,
                )
                if self.cancel.is_set() or self.task_state["closed"]:
                    return
                if self.operation == "page":
                    result_value = ConflictReviewStore._page_connection(
                        connection, **self.arguments
                    )
                elif self.operation == "preference_preview":
                    proxy = object.__new__(ConflictReviewStore)
                    proxy.connection = connection
                    proxy._register_sql_functions(connection)
                    result_value = ConflictReviewStore.preview_preference(
                        proxy, **self.arguments
                    )
                elif self.operation == "filtered_snapshot":
                    proxy = object.__new__(ConflictReviewStore)
                    proxy.connection = connection
                    proxy._register_sql_functions(connection)
                    result_value = ConflictReviewStore.filtered_snapshot(
                        proxy, **self.arguments
                    )
                else:
                    result_value = ConflictReviewStore._versions_connection(
                        connection, **self.arguments
                    )
                error = None
                if not self.cancel.is_set() and not self.task_state["closed"]:
                    self.result.put((
                        self.generation, (
                            {"_conflict_operation": self.operation, "payload": result_value,
                             "arguments": self.arguments}
                            if self.operation in ("preference_preview", "filtered_snapshot")
                            else result_value
                        ), error,
                    ))
            except Exception as caught:
                result_value, error = None, caught
                if not self.cancel.is_set() and not self.task_state["closed"]:
                    self.result.put((
                        self.generation, (
                            {"_conflict_operation": self.operation, "payload": result_value,
                             "arguments": self.arguments}
                            if self.operation in ("preference_preview", "filtered_snapshot")
                            else result_value
                        ), error,
                    ))
            finally:
                self.task_state["connection"] = None
                if connection is not None:
                    try:
                        connection.set_progress_handler(None, 0)
                    except sqlite3.Error:
                        pass
                    connection.close()
                self.task_state["closed"] = True
                if self.background_tasks is not None:
                    try:
                        self.background_tasks.remove(self.task_state)
                    except ValueError:
                        pass

        self.thread = threading.Thread(
            target=run, name="local-conflict-review-query", daemon=True,
        )
        self.task_state["thread"] = self.thread
        if self.background_tasks is not None:
            self.background_tasks.append(self.task_state)
        self.thread.start()


class _ConflictDecisionWorker:
    def __init__(
        self, filename: str, groups: list[dict[str, str]], decision: str,
        *, background_tasks: list[dict[str, Any]] | None = None,
    ):
        self.filename = filename
        self.groups = groups
        self.decision = decision
        self.cancel = threading.Event()
        self.ready = threading.Event()
        self.messages: queue.Queue = queue.Queue(maxsize=3)
        self.progress: queue.Queue = queue.Queue(maxsize=1)
        self.background_tasks = background_tasks
        self.task_state: dict[str, Any] = {
            "filename": filename, "operation": "filtered_decision",
            "kind": "conflict_review", "thread": None, "connection": None,
            "closed": False,
        }
        self.thread = threading.Thread(
            target=self._run, name="local-conflict-review-writer", daemon=True,
        )
        self.task_state["thread"] = self.thread

    def start(self) -> None:
        if self.background_tasks is not None:
            self.background_tasks.append(self.task_state)
        self.thread.start()

    def stop(self) -> None:
        self.cancel.set()
        connection = self.task_state.get("connection")
        if connection is not None:
            try:
                connection.interrupt()
            except sqlite3.Error:
                pass

    def _report(self, count: int) -> None:
        try:
            self.progress.put_nowait(count)
        except queue.Full:
            try:
                self.progress.get_nowait()
            except queue.Empty:
                pass
            try:
                self.progress.put_nowait(count)
            except queue.Full:
                pass

    def _run(self) -> None:
        from database import SQLiteCatalog

        catalog = None
        token = ""
        changed = False
        error = None
        committed = False
        try:
            catalog = SQLiteCatalog(self.filename)
            connection = catalog.connection
            self.task_state["connection"] = connection
            connection.set_progress_handler(
                lambda: int(self.cancel.is_set() or self.task_state["closed"]), 1000,
            )
            store = ConflictReviewStore(catalog)
            catalog._ensure_catalog_undo_capture()
            token = catalog.create_catalog_undo_capture()
            with catalog.transaction() as transaction:
                changed = store._apply_decisions(
                    transaction, self.groups, self.decision,
                    require_undecided=True, cancel_event=self.cancel,
                    progress_callback=self._report,
                )
                cursor = transaction.execute(
                    """SELECT table_name,key_json,before_json,after_json
                       FROM temp.gui_catalog_undo_rows
                       WHERE token=? AND before_json IS NOT after_json
                       ORDER BY sequence""",
                    (token,),
                )
                while batch := cursor.fetchmany(100):
                    if self.cancel.is_set():
                        raise InterruptedError(
                            "Conflict review canceled; no decisions were saved."
                        )
                    self.messages.put(("capture", token, [tuple(row) for row in batch]))
                self.messages.put(("prepared", token, changed))
                while not self.ready.wait(0.05):
                    if self.cancel.is_set():
                        raise InterruptedError(
                            "Conflict review canceled; no decisions were saved."
                        )
                if self.cancel.is_set():
                    raise InterruptedError("Conflict review canceled; no decisions were saved.")
            committed = True
        except Exception as caught:
            error = (
                InterruptedError("Conflict review canceled; no decisions were saved.")
                if self.cancel.is_set() else caught
            )
        finally:
            self.task_state["connection"] = None
            self.task_state["closed"] = True
            if catalog is not None:
                try:
                    catalog.connection.set_progress_handler(None, 0)
                    catalog.close()
                except Exception as caught:
                    if error is None and not committed:
                        error = caught
            if self.background_tasks is not None:
                try:
                    self.background_tasks.remove(self.task_state)
                except ValueError:
                    pass
        self.messages.put(("done", token, changed, error))


def _readonly_page(
    connection: sqlite3.Connection,
    *,
    limit: int = DEFAULT_PAGE_SIZE,
    after: tuple[Any, str, str, str] | None = None,
    search: str = "",
    evidence: str = "All evidence",
    review_state: str = "All",
    sort: str = "game",
    descending: bool = False,
    game_id: str = "",
    release: str = "",
) -> dict[str, Any]:
    # Keep query construction and validation identical for both worker and model paths.
    proxy = object.__new__(ConflictReviewStore)
    proxy.connection = connection
    proxy._register_sql_functions(connection)
    return ConflictReviewStore.page(
        proxy, limit=limit, after=after, search=search, evidence=evidence,
        review_state=review_state, sort=sort, descending=descending,
        game_id=game_id, release=release,
    )


def _readonly_versions(
    connection: sqlite3.Connection,
    game_id: str,
    target: str,
    filename_key: str,
    *,
    after_id: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    proxy = object.__new__(ConflictReviewStore)
    proxy.connection = connection
    return ConflictReviewStore.versions_page(
        proxy, game_id, target, filename_key, after_id=after_id, limit=limit,
    )


# Worker entry points are attached here to keep one implementation of the SQL.
ConflictReviewStore._page_connection = staticmethod(_readonly_page)  # type: ignore[attr-defined]
ConflictReviewStore._versions_connection = staticmethod(_readonly_versions)  # type: ignore[attr-defined]


class ConflictPreferenceWindow:
    """Create reusable local review rules and preview/apply them non-destructively."""

    def __init__(self, owner: ConflictReviewWindow):
        self.owner = owner
        self.window = tk.Toplevel(owner.window)
        self.window.title("Reusable conflict review preferences")
        self.window.geometry("860x650")
        self.window.transient(owner.window)
        self.preference_id: str | None = None
        self.preview_cursor: tuple[str, str, str, str] | None = None
        self.last_preview: dict[str, Any] | None = None
        self.name = tk.StringVar()
        self.source_kind = tk.StringVar()
        self.classification = tk.StringVar()
        self.image_format = tk.StringVar()
        self.folder_component = tk.StringVar()
        self.width = tk.StringVar()
        self.height = tk.StringVar()
        self.alpha = tk.StringVar(value="Any")
        self.decision = tk.StringVar(value=DECISION_LABELS[DECISIONS[0]])
        self.status = tk.StringVar(value="Preferences are local review rules only.")
        self._build()
        self.refresh()
        self.window.protocol("WM_DELETE_WINDOW", self.close)

    def _build(self) -> None:
        split = ttk.Panedwindow(self.window, orient="horizontal")
        split.pack(fill="both", expand=True, padx=8, pady=8)
        list_frame = ttk.Frame(split, padding=4)
        edit_frame = ttk.Frame(split, padding=4)
        split.add(list_frame, weight=1)
        split.add(edit_frame, weight=2)
        ttk.Label(list_frame, text="Saved preferences").pack(anchor="w")
        self.listing = ttk.Treeview(
            list_frame, columns=("name", "decision"), show="headings", height=12,
        )
        self.listing.heading("name", text="Name")
        self.listing.heading("decision", text="Decision")
        self.listing.column("name", width=170)
        self.listing.column("decision", width=120)
        self.listing.pack(fill="both", expand=True, pady=4)
        self.listing.bind("<<TreeviewSelect>>", self._selected)
        ttk.Button(list_frame, text="Delete selected", command=self._delete).pack(
            anchor="w", pady=4,
        )

        fields = (
            ("Preference name", self.name),
            ("Version source kind", self.source_kind),
            ("Version classification", self.classification),
            ("Image format", self.image_format),
            ("Source folder component", self.folder_component),
            ("Width (pixels)", self.width),
            ("Height (pixels)", self.height),
        )
        for row, (label, variable) in enumerate(fields):
            ttk.Label(edit_frame, text=label).grid(row=row, column=0, sticky="w", pady=3)
            ttk.Entry(edit_frame, textvariable=variable).grid(
                row=row, column=1, sticky="ew", padx=(8, 0), pady=3,
            )
        row = len(fields)
        ttk.Label(edit_frame, text="Transparency").grid(row=row, column=0, sticky="w", pady=3)
        ttk.Combobox(
            edit_frame, textvariable=self.alpha, state="readonly",
            values=("Any", "Transparent", "Opaque"),
        ).grid(row=row, column=1, sticky="ew", padx=(8, 0), pady=3)
        row += 1
        ttk.Label(edit_frame, text="Review decision").grid(row=row, column=0, sticky="w", pady=3)
        ttk.Combobox(
            edit_frame, textvariable=self.decision, state="readonly",
            values=tuple(DECISION_LABELS[item] for item in DECISIONS),
        ).grid(row=row, column=1, sticky="ew", padx=(8, 0), pady=3)
        row += 1
        actions = ttk.Frame(edit_frame)
        actions.grid(row=row, column=0, columnspan=2, sticky="ew", pady=(10, 4))
        ttk.Button(actions, text="Save / update", command=self._save).pack(side="left")
        ttk.Button(actions, text="Preview affected groups", command=self._preview).pack(
            side="left", padx=5,
        )
        ttk.Button(actions, text="Apply to undecided groups", command=self._apply).pack(
            side="left", padx=5,
        )
        self.more = ttk.Button(actions, text="More preview", command=self._more_preview,
                               state="disabled")
        self.more.pack(side="right")
        row += 1
        self.preview = tk.Text(edit_frame, height=14, wrap="word", state="disabled")
        self.preview.grid(row=row, column=0, columnspan=2, sticky="nsew", pady=5)
        edit_frame.columnconfigure(1, weight=1)
        edit_frame.rowconfigure(row, weight=1)
        ttk.Label(
            self.window, textvariable=self.status, anchor="w", wraplength=820, padding=8,
        ).pack(fill="x")
        ttk.Label(
            self.window,
            text="Applying a preference records local review decisions only. It never deploys "
                 "a replacement or edits, renames, or deletes texture files.",
            anchor="w", wraplength=820, padding=(8, 0, 8, 8),
        ).pack(fill="x")

    def _criteria(self) -> dict[str, Any]:
        criteria: dict[str, Any] = {}
        for key, value in (
            ("source_kind", self.source_kind.get()),
            ("classification", self.classification.get()),
            ("image_format", self.image_format.get()),
            ("folder_component", self.folder_component.get()),
        ):
            if value.strip():
                criteria[key] = value.strip()
        for key, variable in (("width", self.width), ("height", self.height)):
            text = variable.get().strip()
            if text:
                try:
                    criteria[key] = int(text)
                except ValueError as error:
                    raise ValueError(f"{key.title()} must be a whole number.") from error
        if self.alpha.get() != "Any":
            criteria["alpha"] = self.alpha.get() == "Transparent"
        return ConflictReviewStore._clean_preference_criteria(criteria)

    def refresh(self) -> None:
        for row in self.listing.get_children():
            self.listing.delete(row)
        for item in self.owner.store.list_preferences():
            self.listing.insert(
                "", "end", iid=item["preference_id"],
                values=(item["name"], DECISION_LABELS[item["decision"]]),
            )

    def _selected(self, _event: Any = None) -> None:
        selection = self.listing.selection()
        if not selection:
            return
        self.preference_id = selection[0]
        item = next(
            pref for pref in self.owner.store.list_preferences()
            if pref["preference_id"] == self.preference_id
        )
        criteria = item["criteria"]
        self.name.set(item["name"])
        self.source_kind.set(criteria.get("source_kind", ""))
        self.classification.set(criteria.get("classification", ""))
        self.image_format.set(criteria.get("image_format", ""))
        self.folder_component.set(criteria.get("folder_component", ""))
        self.width.set(str(criteria.get("width", "")))
        self.height.set(str(criteria.get("height", "")))
        self.alpha.set(
            "Any" if "alpha" not in criteria
            else "Transparent" if criteria["alpha"] else "Opaque"
        )
        self.decision.set(DECISION_LABELS[item["decision"]])
        self.preview_cursor = None
        self.last_preview = None

    def _save(self) -> None:
        decision = next(
            key for key, label in DECISION_LABELS.items() if label == self.decision.get()
        )
        try:
            self.preference_id = self.owner.store.save_preference(
                self.name.get(), self._criteria(), decision=decision,
                preference_id=self.preference_id, on_change=self.owner.on_change,
            )
            self.refresh()
            self.listing.selection_set(self.preference_id)
            self.last_preview = None
            self.status.set("Saved. Select Preview affected groups before applying this rule.")
        except (ValueError, sqlite3.Error) as error:
            self.status.set(str(error))

    def _preview(self) -> None:
        if self.preference_id is None:
            self.status.set("Save the preference before previewing affected groups.")
            return
        self.preview_cursor = None
        self.last_preview = None
        self._request_preview(after=None)

    def _more_preview(self) -> None:
        if self.preference_id is not None and self.preview_cursor is not None:
            self._request_preview(after=self.preview_cursor)

    def _request_preview(
        self, *, after: tuple[str, str, str, str] | None,
    ) -> None:
        self.status.set("Checking matching conflict groups…")
        self.owner._start_worker(
            "preference_preview",
            {"preference_id": self.preference_id, "limit": 20, "after": after},
        )

    def display_preview(self, result: dict[str, Any]) -> None:
        self.last_preview = result
        self.preview_cursor = result["next_cursor"]
        self.more.configure(state="normal" if result["has_more"] else "disabled")
        self.preview.configure(state="normal")
        if self.preview_cursor is None:
            self.preview.delete("1.0", "end")
        for item in result["rows"]:
            self.preview.insert(
                "end",
                f"{item['game']} — {item['target']} / {item['target_filename']} "
                f"({item['version_count']} versions; {item['evidence']}; "
                f"{item['saved_decision'] or 'undecided'})\n",
            )
        self.preview.configure(state="disabled")
        self.status.set(
            f"{result['total_count']} matching conflict groups; "
            f"{result['undecided_count']} currently undecided."
        )

    def _apply(self) -> None:
        if self.preference_id is None:
            self.status.set("Save a preference before applying it.")
            return
        if self.last_preview is None:
            self.status.set("Preview the matching groups before applying this preference.")
            return
        preview = self.last_preview
        if not preview["undecided_count"]:
            self.status.set("There are no undecided matching conflict groups.")
            return
        if not messagebox.askyesno(
            "Apply review preference",
            f"Record this decision for {preview['undecided_count']} currently undecided "
            "conflict groups? Existing individual decisions are preserved. No files will "
            "be changed or deployed.",
            parent=self.window,
        ):
            return
        try:
            count = self.owner.store.apply_preference(
                self.preference_id, on_change=self.owner.on_change,
            )
        except (ValueError, sqlite3.Error) as error:
            self.status.set(str(error))
            return
        self.status.set(
            f"Recorded the preference for {count} groups; texture files were not changed."
        )
        self.last_preview = None
        self.owner._request_page(reset=True)

    def _delete(self) -> None:
        selection = self.listing.selection()
        if not selection:
            return
        try:
            self.owner.store.delete_preference(
                selection[0], on_change=self.owner.on_change,
            )
            self.preference_id = None
            self.refresh()
            self.status.set("Deleted the reusable rule; existing review decisions remain.")
        except sqlite3.Error as error:
            self.status.set(str(error))

    def close(self) -> None:
        if self.owner._preference_window is self:
            self.owner._preference_window = None
        self.window.destroy()


class ConflictReviewWindow:
    """Local, paginated conflict browser. Decisions never change texture records."""

    def __init__(
        self,
        parent: tk.Misc,
        catalog: Any,
        *,
        on_change: Callable[[str, str | None], Any] | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        background_tasks: list[dict[str, Any]] | None = None,
        search_text: str = "",
        release_id: str | None = None,
    ):
        self.parent = parent
        self.catalog = catalog
        self._release_id = release_id
        self.store = ConflictReviewStore(catalog)
        self.on_change = on_change
        self.background_tasks = background_tasks
        self.page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
        self.window = tk.Toplevel(parent)
        self.window.title(
            "Local version conflict workspace"
            + (" · exact release" if release_id else "")
        )
        self.window.geometry("1120x760")
        self.window.minsize(800, 540)
        self._closed = False
        self._close_requested = False
        self._generation = 0
        self._workers: list[_ReviewWorker] = []
        self._pending_worker: tuple[str, dict[str, Any], int] | None = None
        self._page_loading = False
        self._bulk_snapshot_pending = False
        self._bulk_snapshot_revision: tuple[int, int] | None = None
        self._bulk_decision_worker: _ConflictDecisionWorker | None = None
        self._bulk_imported_undo_rows = 0
        self._bulk_writer_revision: tuple[int, int] | None = None
        self._poll_after: str | None = None
        self._results: queue.Queue[tuple[int, Any, Exception | None]] = queue.Queue()
        self._cursor: tuple[Any, str, str, str] | None = None
        self._cursor_history: list[tuple[Any, str, str, str] | None] = []
        self._has_more = False
        self.rows: list[dict[str, Any]] = []
        self.versions: list[dict[str, Any]] = []
        self._version_cursor = ""
        self._version_has_more = False
        self._comparisons: list[TextureComparisonWindow] = []
        self._preference_window: ConflictPreferenceWindow | None = None
        self.search = tk.StringVar(value=search_text)
        self.release = tk.StringVar(value=release_id or "")
        self.evidence = tk.StringVar(value="All evidence")
        self.review_state = tk.StringVar(value="Needs review")
        self.sort = tk.StringVar(value="game")
        self.descending = tk.BooleanVar(value=False)
        self.decision = tk.StringVar(value=DECISION_LABELS[DECISIONS[0]])
        self.status = tk.StringVar(value="Loading local conflict candidates…")
        self.page_status = tk.StringVar(value="Page 1")
        self.selection_explanation = tk.StringVar(value="Select a conflict group to inspect its evidence.")
        self.decision_explanation = tk.StringVar()
        self._build()
        self._explain_decision()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Destroy>", self._window_destroyed, add="+")
        self._request_page(reset=True)

    def _build(self) -> None:
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(1, weight=2)
        self.window.rowconfigure(2, weight=1)
        filters = ttk.Frame(self.window, padding=8)
        filters.grid(row=0, column=0, sticky="ew")
        filter_text = ttk.Frame(filters)
        filter_text.pack(fill="x")
        filter_choices = ttk.Frame(filters)
        filter_choices.pack(fill="x", pady=(4, 0))
        filter_sort = ttk.Frame(filters)
        filter_sort.pack(fill="x", pady=(4, 0))
        ttk.Label(filter_text, text="Filter").pack(side="left")
        search = ttk.Entry(filter_text, textvariable=self.search, width=28)
        search.pack(side="left", padx=5, fill="x", expand=True)
        search.bind("<Return>", lambda _event: self._request_page(reset=True))
        ttk.Label(filter_text, text="Release ID").pack(side="left", padx=(8, 2))
        release_entry = ttk.Entry(filter_text, textvariable=self.release, width=14)
        if self._release_id:
            release_entry.configure(state="readonly")
        release_entry.pack(side="left")
        release_entry.bind("<Return>", lambda _event: self._request_page(reset=True))
        ttk.Label(filter_choices, text="Evidence").pack(side="left")
        evidence_picker = ttk.Combobox(
            filter_choices, textvariable=self.evidence, state="readonly", width=20,
            values=("All evidence", *EVIDENCE_VALUES),
        )
        evidence_picker.pack(side="left")
        evidence_picker.bind("<<ComboboxSelected>>", lambda _event: self._request_page(reset=True))
        ttk.Label(filter_choices, text="Review").pack(side="left", padx=(8, 2))
        review_picker = ttk.Combobox(
            filter_choices, textvariable=self.review_state, state="readonly", width=15,
            values=("Needs review", "Reviewed", "All"),
        )
        review_picker.pack(side="left")
        review_picker.bind("<<ComboboxSelected>>", lambda _event: self._request_page(reset=True))
        ttk.Label(filter_sort, text="Sort").pack(side="left")
        sort_picker = ttk.Combobox(
            filter_sort, textvariable=self.sort, state="readonly", width=10,
            values=("game", "target", "versions", "evidence"),
        )
        sort_picker.pack(side="left")
        sort_picker.bind("<<ComboboxSelected>>", lambda _event: self._request_page(reset=True))
        ttk.Checkbutton(
            filter_sort, text="Descending", variable=self.descending,
            command=lambda: self._request_page(reset=True),
        ).pack(side="left", padx=4)
        ttk.Button(filter_sort, text="Refresh", command=lambda: self._request_page(reset=True)).pack(
            side="left", padx=4,
        )

        table_frame = ttk.Frame(self.window, padding=(8, 0))
        table_frame.grid(row=1, column=0, sticky="nsew")
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        columns = ("game", "release", "target", "versions", "evidence", "decision")
        self.table = ttk.Treeview(
            table_frame, columns=columns, show="headings", selectmode="extended", height=12,
        )
        headers = (
            ("game", "Game", 180), ("release", "Release", 145),
            ("target", "PCSX2 target", 180), ("versions", "Versions", 70),
            ("evidence", "Evidence", 150), ("decision", "Decision", 155),
        )
        for key, title, width in headers:
            self.table.heading(key, text=title)
            self.table.column(key, width=width, minwidth=55, stretch=key in ("game", "target"))
        yscroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
        xscroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.table.xview)
        self.table.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        self.table.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        self.table.bind("<<TreeviewSelect>>", self._selected_group)
        self.table.bind("<Control-c>", self._copy_selected_rows)

        details_frame = ttk.LabelFrame(self.window, text="Local file versions", padding=6)
        details_frame.grid(row=2, column=0, sticky="nsew", padx=8, pady=6)
        details_frame.columnconfigure(0, weight=1)
        details_frame.rowconfigure(0, weight=1)
        detail_columns = ("role", "availability", "dimensions", "sha", "file")
        self.version_table = ttk.Treeview(
            details_frame, columns=detail_columns, show="headings",
            selectmode="extended", height=6,
        )
        detail_headers = (
            ("role", "Recorded role", 105), ("availability", "Local file", 90),
            ("dimensions", "Dimensions", 100), ("sha", "File SHA-256", 240),
            ("file", "Local filename", 340),
        )
        for key, title, width in detail_headers:
            self.version_table.heading(key, text=title)
            self.version_table.column(key, width=width, minwidth=65, stretch=key == "file")
        detail_scroll = ttk.Scrollbar(
            details_frame, orient="vertical", command=self.version_table.yview,
        )
        detail_xscroll = ttk.Scrollbar(
            details_frame, orient="horizontal", command=self.version_table.xview,
        )
        self.version_table.configure(
            yscrollcommand=detail_scroll.set, xscrollcommand=detail_xscroll.set,
        )
        self.version_table.grid(row=0, column=0, sticky="nsew")
        detail_scroll.grid(row=0, column=1, sticky="ns")
        detail_xscroll.grid(row=1, column=0, sticky="ew")
        self.version_table.bind("<<TreeviewSelect>>", self._version_selected)
        self.version_table.bind("<Double-1>", lambda _event: self.compare_selected())
        self.version_table.bind("<Control-c>", self._copy_selected_rows)

        controls = ttk.Frame(self.window, padding=8)
        controls.grid(row=3, column=0, sticky="ew")
        version_controls = ttk.Frame(controls)
        version_controls.pack(fill="x")
        decision_controls = ttk.Frame(controls)
        decision_controls.pack(fill="x", pady=(4, 0))
        self.more_versions = ttk.Button(
            version_controls, text="More versions", command=self._load_more_versions, state="disabled",
        )
        self.more_versions.pack(side="left")
        ttk.Button(version_controls, text="Compare selected", command=self.compare_selected).pack(
            side="left", padx=5,
        )
        ttk.Label(decision_controls, text="Record decision").pack(side="left", padx=(0, 4))
        decision_picker = ttk.Combobox(
            decision_controls, textvariable=self.decision, state="readonly", width=20,
            values=tuple(DECISION_LABELS[item] for item in DECISIONS),
        )
        decision_picker.pack(side="left")
        decision_picker.bind("<<ComboboxSelected>>", self._explain_decision)
        self.save_button = ttk.Button(
            decision_controls, text="Save decision", command=self._save_selected_decision,
            state="disabled",
        )
        self.save_button.pack(side="left", padx=5)
        self.filtered_button = ttk.Button(
            decision_controls, text="Apply to filtered queue…",
            command=self._request_filtered_decision, state="disabled",
        )
        self.filtered_button.pack(side="left", padx=5)
        self.cancel_bulk_button = ttk.Button(
            decision_controls, text="Cancel bulk",
            command=self._cancel_filtered_decision, state="disabled",
        )
        self.cancel_bulk_button.pack(side="left", padx=5)
        ttk.Button(
            version_controls, text="Reusable preferences", command=self._open_preferences,
        ).pack(side="left", padx=5)
        ttk.Button(version_controls, text="Previous", command=self.previous_page).pack(
            side="right", padx=3,
        )
        ttk.Button(version_controls, text="Next", command=self.next_page).pack(side="right", padx=3)
        ttk.Label(version_controls, textvariable=self.page_status).pack(side="right", padx=8)
        status_label = ttk.Label(
            self.window, textvariable=self.status, anchor="w", padding=(8, 2),
        )
        status_label.grid(row=4, column=0, sticky="ew")
        selection_label = ttk.Label(
            self.window, textvariable=self.selection_explanation,
            anchor="w", padding=(8, 2),
        )
        selection_label.grid(row=5, column=0, sticky="ew")
        decision_label = ttk.Label(
            self.window, textvariable=self.decision_explanation,
            anchor="w", padding=(8, 2),
        )
        decision_label.grid(row=6, column=0, sticky="ew")
        help_label = ttk.Label(
            self.window,
            text="Evidence is a review aid, not proof. Decisions are local and non-destructive; "
                 "unknown file hashes cannot be approved. Review preferences do not deploy "
                 "replacements or modify files. Ctrl+C copies selected table rows.",
            anchor="w", padding=(8, 2),
        )
        help_label.grid(row=7, column=0, sticky="ew")
        for label in (status_label, selection_label, decision_label, help_label):
            label.bind(
                "<Configure>",
                lambda event: event.widget.configure(wraplength=max(1, event.width - 16)),
            )

    def _copy_selected_rows(self, event: Any) -> str:
        tree = event.widget
        selected = set(tree.selection())
        rows = [tree.item(item, "values") for item in tree.get_children() if item in selected]
        if rows:
            self.window.clipboard_clear()
            self.window.clipboard_append("\n".join("\t".join(map(str, row)) for row in rows))
        return "break"

    def _start_worker(self, operation: str, arguments: dict[str, Any]) -> None:
        if self._closed:
            return
        if operation != "filtered_snapshot" and getattr(
            self, "_bulk_snapshot_pending", False,
        ):
            self._bulk_snapshot_pending = False
            self._bulk_snapshot_revision = None
            self._update_filtered_button()
        self._generation += 1
        if self.catalog.filename == ":memory:":
            if operation == "filtered_snapshot":
                self._bulk_snapshot_pending = False
                self._bulk_snapshot_revision = None
                self.status.set(
                    "Filtered bulk decisions require a file-backed catalog so the "
                    "snapshot can run in the background."
                )
                self._update_filtered_button()
                return
            try:
                if operation == "page":
                    result = self.store.page(**arguments)
                    self._display_page(result)
                elif operation == "preference_preview":
                    result = self.store.preview_preference(**arguments)
                    if self._preference_window is not None:
                        self._preference_window.display_preview(result)
                else:
                    result = self.store.versions_page(**arguments)
                    self._display_versions(result)
            except (ValueError, sqlite3.Error) as error:
                if self._page_loading:
                    self.selection_explanation.set(
                        "Could not load conflict groups. Refresh to try again."
                    )
                self._page_loading = False
                self.status.set(f"Conflict query failed: {error}")
            return
        self._pending_worker = (operation, arguments, self._generation)
        for worker in self._workers:
            worker.stop()
        self._launch_pending()
        self._schedule_poll()

    def _launch_pending(self) -> None:
        self._workers = [
            worker for worker in self._workers
            if worker.thread is not None and worker.thread.is_alive()
        ]
        if self._closed or self._workers or self._pending_worker is None:
            return
        if self.background_tasks is not None and any(
            task.get("kind") == "conflict_review"
            and task.get("filename") == str(self.catalog.filename)
            and isinstance(task.get("thread"), threading.Thread)
            and task["thread"].is_alive()
            for task in self.background_tasks
        ):
            return
        operation, arguments, generation = self._pending_worker
        self._pending_worker = None
        worker = _ReviewWorker(
            str(self.catalog.filename), operation, arguments,
            background_tasks=self.background_tasks,
        )
        self._workers.append(worker)
        worker.start(self._results, generation)

    def _schedule_poll(self) -> None:
        if not self._closed and self._poll_after is None:
            self._poll_after = self.window.after(40, self._poll_results)

    def _poll_results(self) -> None:
        self._poll_after = None
        if self._closed:
            return
        self._poll_filtered_decision()
        while True:
            try:
                generation, result, error = self._results.get_nowait()
            except queue.Empty:
                break
            if generation != self._generation:
                continue
            if error is not None:
                if isinstance(result, dict) and result.get("_conflict_operation") \
                        == "filtered_snapshot":
                    self._bulk_snapshot_pending = False
                    self._bulk_snapshot_revision = None
                    self._update_filtered_button()
                if self._page_loading:
                    self.selection_explanation.set(
                        "Could not load conflict groups. Refresh to try again."
                    )
                self._page_loading = False
                text = f"Conflict query failed: {error}"
                self.status.set(text)
                if (
                    isinstance(result, dict)
                    and result.get("_conflict_operation") == "preference_preview"
                    and self._preference_window is not None
                ):
                    self._preference_window.status.set(text)
                continue
            if isinstance(result, dict) and result.get("_conflict_operation") \
                    == "preference_preview":
                if self._preference_window is not None:
                    self._preference_window.display_preview(result["payload"])
            elif isinstance(result, dict) and result.get("_conflict_operation") \
                    == "filtered_snapshot":
                self._display_filtered_snapshot(result)
            elif isinstance(result, dict) and "next_cursor" in result:
                self._display_page(result)
            else:
                self._display_versions(result)
        self._launch_pending()
        if (
            self._workers or self._pending_worker is not None
            or getattr(self, "_bulk_decision_worker", None) is not None
        ):
            self._schedule_poll()

    def _request_page(self, *, reset: bool) -> None:
        if self._closed:
            return
        self._bulk_snapshot_pending = False
        self._bulk_snapshot_revision = None
        self._update_filtered_button()
        if reset:
            self._cursor = None
            self._cursor_history.clear()
            self.page_status.set("Page 1")
        self._page_loading = True
        self.save_button.configure(state="disabled")
        self._update_filtered_button()
        self.rows = []
        self._has_more = False
        for item in self.table.get_children():
            self.table.delete(item)
        self._clear_versions()
        self.selection_explanation.set("Loading conflict groups; selection is unavailable.")
        self.status.set("Loading a bounded SQLite page…")
        self._start_worker("page", {
            "limit": self.page_size,
            "after": self._cursor,
            "search": self.search.get(),
            "release": getattr(self, "_release_id", None) or self.release.get().strip(),
            "evidence": self.evidence.get(),
            "review_state": self.review_state.get(),
            "sort": self.sort.get(),
            "descending": self.descending.get(),
        })

    def _display_page(self, page: dict[str, Any]) -> None:
        self._page_loading = False
        self.rows = page["rows"]
        self._has_more = page["has_more"]
        for item in self.table.get_children():
            self.table.delete(item)
        for row in self.rows:
            release = " · ".join(
                part for part in (
                    row["game_serial"], row["executable_crc"], row["region"], row["revision"],
                ) if part
            ) or "Unspecified release"
            row_id = self.table.insert(
                "", "end",
                values=(
                    row["game"], release,
                    f"{row['target']} · {row['target_filename']}",
                    row["version_count"],
                    row["evidence"], row["decision_label"] or "Needs review",
                ),
            )
            row["_tree_id"] = row_id
        self.status.set(
            f"Showing {len(self.rows)} of {page['total_count']} conflict groups."
        )
        self.save_button.configure(state="disabled")
        self._update_filtered_button()
        self._clear_versions()
        self.selection_explanation.set("Select a conflict group to inspect its evidence.")

    def _selected_row(self) -> dict[str, Any] | None:
        rows = self._selected_rows()
        return rows[0] if len(rows) == 1 else None

    def _selected_rows(self) -> list[dict[str, Any]]:
        selected = set(self.table.selection())
        return [row for row in self.rows if row["_tree_id"] in selected]

    def _selected_group(self, _event: Any = None) -> None:
        if self._page_loading:
            return
        row = self._selected_row()
        self._clear_versions()
        self._update_decision_button()
        if row is None:
            count = len(self._selected_rows())
            self.selection_explanation.set(
                f"{count} conflict groups selected for a bulk decision."
                if count else "Select a conflict group to inspect its evidence."
            )
            if ((self._pending_worker and self._pending_worker[0] == "versions")
                    or any(worker.operation == "versions" for worker in self._workers)):
                self._generation += 1
                self._pending_worker = None
                for worker in self._workers:
                    worker.stop()
            return
        explanation = EVIDENCE_EXPLANATIONS.get(row["evidence"], "")
        if not row.get("can_decide"):
            explanation += " A decision requires valid file hashes for every version."
        self.selection_explanation.set(f"{row['evidence']}: {explanation}")
        self._load_version_page(row, after_id="")

    def _explain_decision(self, _event: Any = None) -> None:
        explanation = DECISION_EXPLANATIONS.get(self.decision.get(), "")
        self.decision_explanation.set(f"Decision: {explanation} No files are modified.")

    def _load_version_page(self, row: dict[str, Any], *, after_id: str) -> None:
        self._start_worker("versions", {
            "game_id": row["game_id"], "target": row["target"],
            "filename_key": row["filename_key"],
            "after_id": after_id, "limit": 100,
        })

    def _clear_versions(self) -> None:
        self.versions = []
        self._version_cursor = ""
        self._version_has_more = False
        for item in self.version_table.get_children():
            self.version_table.delete(item)
        self.more_versions.configure(state="disabled")

    def _display_versions(self, page: dict[str, Any]) -> None:
        if not self._version_cursor:
            self._clear_versions()
        self._version_has_more = page["has_more"]
        for row in page["rows"]:
            self.versions.append(row)
            dimensions = (
                f"{row['width']} × {row['height']}"
                if row.get("width") is not None and row.get("height") is not None
                else "Unknown"
            )
            self.version_table.insert(
                "", "end", iid=row["id"],
                values=(
                    row["classification"], "Available" if row["available"] else "Missing",
                    dimensions, row["file_sha256"] or "Unknown",
                    Path(row["local_path"]).name if row["local_path"] else "Unknown",
                ),
            )
        self._version_cursor = page["next_id"] or self._version_cursor
        self.more_versions.configure(
            state="normal" if self._version_has_more else "disabled",
        )
        self._update_decision_button()
        if not page["rows"]:
            self.status.set("No file versions remain for this target.")

    def _load_more_versions(self) -> None:
        row = self._selected_row()
        if row is not None and self._version_cursor and self._version_has_more:
            self._load_version_page(row, after_id=self._version_cursor)

    def _update_decision_button(self) -> None:
        selected = self._selected_rows()
        state = (
            "normal" if not self._page_loading and selected
            and all(row.get("can_decide") for row in selected)
            else "disabled"
        )
        self.save_button.configure(state=state)

    def _version_selected(self, _event: Any = None) -> None:
        self._update_decision_button()

    def _filtered_snapshot_arguments(self) -> dict[str, Any]:
        return {
            "limit": MAX_FILTERED_BULK_GROUPS,
            "search": self.search.get(),
            "release": getattr(self, "_release_id", None) or self.release.get().strip(),
            "evidence": self.evidence.get(),
            "review_state": self.review_state.get(),
            "sort": self.sort.get(),
            "descending": self.descending.get(),
        }

    def _update_filtered_button(self) -> None:
        if not hasattr(self, "filtered_button"):
            return
        available = (
            not self._closed and not self._page_loading and
            not self._bulk_snapshot_pending
            and getattr(self, "_bulk_decision_worker", None) is None and
            getattr(self.catalog, "filename", None) != ":memory:"
        )
        self.filtered_button.configure(state="normal" if available else "disabled")

    def _request_filtered_decision(self) -> None:
        if self._closed or self._page_loading or self._bulk_snapshot_pending:
            return
        arguments = self._filtered_snapshot_arguments()
        self._bulk_snapshot_revision = self._catalog_revision()
        self._bulk_snapshot_pending = True
        self.save_button.configure(state="disabled")
        self._update_filtered_button()
        self.status.set("Building a bounded, read-only filtered snapshot…")
        self._start_worker("filtered_snapshot", arguments)

    def _catalog_revision(self) -> tuple[int, int]:
        data_version = int(self.store.connection.execute(
            "PRAGMA data_version"
        ).fetchone()[0])
        return data_version, int(self.store.connection.total_changes)

    def _filtered_snapshot_is_current(self) -> bool:
        return (
            self._bulk_snapshot_revision is not None
            and self._catalog_revision() == self._bulk_snapshot_revision
        )

    def _display_filtered_snapshot(self, result: dict[str, Any]) -> None:
        self._bulk_snapshot_pending = False
        self._update_filtered_button()
        if self._closed:
            return
        arguments = result.get("arguments")
        snapshot = result.get("payload")
        if arguments != self._filtered_snapshot_arguments():
            self.status.set("The filtered scope changed; refresh and request the bulk decision again.")
            return
        if not self._filtered_snapshot_is_current():
            self._bulk_snapshot_revision = None
            self.status.set("The catalog changed during the snapshot; refresh before deciding.")
            self._request_page(reset=True)
            return
        if not isinstance(snapshot, dict):
            self.status.set("The filtered snapshot was invalid; no decisions were saved.")
            return
        groups = snapshot.get("groups")
        candidate_count = snapshot.get("candidate_count")
        actionable_count = snapshot.get("actionable_count")
        unknown_count = snapshot.get("unknown_signature_count")
        oversized_count = snapshot.get("oversized_count")
        limit = snapshot.get("limit")
        if (
            not isinstance(groups, list) or not isinstance(candidate_count, int)
            or not isinstance(actionable_count, int) or not isinstance(unknown_count, int)
            or not isinstance(oversized_count, int)
            or not isinstance(limit, int) or limit != arguments["limit"]
            or not 0 <= candidate_count <= limit
            or actionable_count != len(groups)
            or candidate_count != actionable_count + unknown_count + oversized_count
            or any(not row.get("can_decide") or row.get("saved_decision") is not None
                   or row.get("version_count", MAX_FILTERED_BULK_VERSIONS + 1)
                   > MAX_FILTERED_BULK_VERSIONS for row in groups)
        ):
            self.status.set("The filtered snapshot was inconsistent; no decisions were saved.")
            return
        if not groups:
            if arguments["review_state"] == "Reviewed":
                self.status.set(
                    "The Reviewed filter contains only existing decisions; filtered bulk "
                    "decisions apply only to undecided groups."
                )
            else:
                self.status.set(
                    f"No actionable groups in the first {candidate_count} matching groups: "
                    f"{unknown_count} with unknown hashes, {oversized_count} over "
                    f"{MAX_FILTERED_BULK_VERSIONS} versions."
                    + (" Additional matching groups were not checked." if snapshot.get("has_more")
                       else "")
                )
            return

        choice = next(
            (key for key, label in DECISION_LABELS.items() if label == self.decision.get()),
            None,
        )
        if choice is None:
            self.status.set("Choose a supported decision before applying it.")
            return
        scope = (
            f"search={arguments['search']!r}; release={arguments['release']!r}; "
            f"evidence={arguments['evidence']}; review={arguments['review_state']}; "
            f"order={arguments['sort']} "
            f"{'descending' if arguments['descending'] else 'ascending'}"
        )
        details = (
            f"Apply “{DECISION_LABELS[choice]}” to {actionable_count} currently undecided "
            f"groups from the first {candidate_count} matching groups?\n\n"
            f"Filters: {scope}.\n"
        )
        if unknown_count:
            details += f"{unknown_count} group(s) in this snapshot lack valid hashes and will be skipped.\n"
        if oversized_count:
            details += (
                f"{oversized_count} group(s) have more than "
                f"{MAX_FILTERED_BULK_VERSIONS} recorded versions and will be skipped.\n"
            )
        if snapshot.get("has_more"):
            details += (
                f"Only the first {limit} matching groups are actionable; additional "
                "matching groups exist and will not be changed.\n"
            )
        else:
            details += "This snapshot contains the complete matching filtered queue.\n"
        details += (
            "Existing decisions are preserved. Signature checks and saving run in a "
            "cancellable background transaction; progress is shown and the atomic "
            "decision can be undone."
        )
        if not messagebox.askyesno(
            "Apply decision to filtered queue", details, parent=self.window,
        ):
            self._bulk_snapshot_revision = None
            self.status.set("Filtered bulk decision cancelled; no changes were made.")
            return
        if (
            self._closed or arguments != self._filtered_snapshot_arguments()
            or not self._filtered_snapshot_is_current()
        ):
            self._bulk_snapshot_revision = None
            self.status.set("The filtered scope changed; no decisions were saved.")
            if not self._closed:
                self._request_page(reset=True)
            return
        self._start_filtered_decision_worker(groups, choice, arguments)

    def _start_filtered_decision_worker(
        self, groups: list[dict[str, str]], decision: str, arguments: dict[str, Any],
    ) -> None:
        if self._closed or self._bulk_decision_worker is not None:
            return
        try:
            self.catalog._ensure_catalog_undo_capture()
            worker = _ConflictDecisionWorker(
                str(self.catalog.filename), groups, decision,
                background_tasks=self.background_tasks,
            )
            worker.parent_token = ""
            worker.start()
        except (ValueError, OSError, sqlite3.Error, RuntimeError) as error:
            self.status.set(f"Filtered bulk decision could not start: {error}")
            self._bulk_snapshot_revision = None
            self._request_page(reset=True)
            return
        self._bulk_decision_worker = worker
        self._bulk_apply_arguments = dict(arguments)
        self._bulk_imported_undo_rows = 0
        snapshot_revision = self._bulk_snapshot_revision
        self._bulk_writer_revision = (
            int(snapshot_revision[0]), int(self.catalog.connection.total_changes),
        ) if snapshot_revision is not None else None
        self._bulk_snapshot_pending = True
        self._update_filtered_button()
        self.save_button.configure(state="disabled")
        self.cancel_bulk_button.configure(state="normal")
        self.status.set(f"Applying decision to 0 of {len(groups)} filtered groups…")
        self._schedule_poll()

    def _cancel_filtered_decision(self) -> None:
        worker = getattr(self, "_bulk_decision_worker", None)
        if worker is not None:
            worker.stop()
            self.cancel_bulk_button.configure(state="disabled")
            self.status.set("Canceling filtered conflict decision…")

    def _poll_filtered_decision(self) -> None:
        worker = getattr(self, "_bulk_decision_worker", None)
        if worker is None:
            return
        latest = 0
        while True:
            try:
                latest = worker.progress.get_nowait()
            except queue.Empty:
                break
        if not worker.cancel.is_set():
            self.status.set(
                f"Applying filtered decision: {latest} of {len(worker.groups)} groups…"
            )
        try:
            message = worker.messages.get_nowait()
        except queue.Empty:
            return
        kind, worker_token = message[:2]
        if kind == "capture":
            if not worker.cancel.is_set():
                try:
                    self.catalog.connection.executemany(
                        """INSERT INTO temp.gui_catalog_undo_rows(
                               token,table_name,key_json,before_json,after_json
                           ) VALUES(?,?,?,?,?)""",
                        ((worker_token, *row) for row in message[2]),
                    )
                    self.catalog.connection.commit()
                    self._bulk_imported_undo_rows += len(message[2])
                except (ValueError, sqlite3.Error) as error:
                    self.catalog.connection.rollback()
                    worker.cancel.set()
                    worker.error = error
        elif kind == "prepared":
            expected = self._bulk_writer_revision
            current = self._catalog_revision()
            expected_total_changes = (
                expected[1] + self._bulk_imported_undo_rows
                if expected is not None else -1
            )
            if (
                expected is None
                or self._bulk_apply_arguments != self._filtered_snapshot_arguments()
                or current[0] != expected[0]
                or current[1] != expected_total_changes
            ):
                worker.cancel.set()
            else:
                try:
                    worker.parent_token = self.catalog.create_catalog_undo_capture()
                    self.catalog.connection.execute(
                        """UPDATE temp.gui_catalog_undo_rows SET token=?
                           WHERE token=?""",
                        (worker.parent_token, worker_token),
                    )
                    self.catalog.connection.commit()
                except (ValueError, sqlite3.Error) as error:
                    worker.error = error
                    worker.cancel.set()
            worker.ready.set()
        else:
            self._bulk_decision_worker = None
            self._bulk_snapshot_pending = False
            self._bulk_snapshot_revision = None
            self.cancel_bulk_button.configure(state="disabled")
            self._update_filtered_button()
            self._update_decision_button()
            changed, error = message[2:]
            error = getattr(worker, "error", None) or error
            if error is not None or not changed:
                if worker.parent_token:
                    self.catalog.discard_catalog_undo_capture(worker.parent_token)
                self.status.set(
                    "Filtered bulk decision canceled; no decisions were saved."
                    if isinstance(error, InterruptedError)
                    else f"Filtered bulk decision failed: {error}"
                    if error is not None
                    else "No filtered conflict decisions were changed."
                )
            else:
                try:
                    if self.on_change is not None:
                        self.on_change("Review local file conflict", worker.parent_token)
                    else:
                        self.catalog.finalize_catalog_undo_capture(worker.parent_token)
                    self.status.set(
                        f"Saved “{DECISION_LABELS[worker.decision]}” for "
                        f"{len(worker.groups)} filtered group(s); previous decisions "
                        "were not overwritten."
                    )
                except (ValueError, sqlite3.Error) as error:
                    self.status.set(f"Decision saved, but undo registration failed: {error}")
            if not self._closed:
                if self._close_requested:
                    self.close()
                else:
                    self._request_page(reset=True)
            return
        if not self._closed:
            self._schedule_poll()

    def _open_preferences(self) -> None:
        if self._preference_window is not None:
            try:
                self._preference_window.window.lift()
                return
            except tk.TclError:
                self._preference_window = None
        self._preference_window = ConflictPreferenceWindow(self)

    def compare_selected(self) -> None:
        if self._page_loading:
            return
        selected = self.version_table.selection()
        if len(selected) != 2:
            self.status.set("Select exactly two file versions to compare.")
            return
        by_id = {version["id"]: version for version in self.versions}
        versions = [by_id.get(version_id) for version_id in selected]
        if any(version is None or not version["available"] for version in versions):
            self.status.set("Comparison unavailable: a selected local file is missing.")
            return
        texture = {
            "description": versions[0].get("description", ""),
            "alpha_behavior": versions[0].get("alpha_behavior", ""),
            "alpha_notes": versions[0].get("alpha_notes", ""),
            "folder": versions[0].get("folder", ""),
            "tags": json.loads(versions[0].get("tags_json") or "[]"),
        }
        try:
            from texture_inspector import TextureComparisonWindow

            self._comparisons.append(
                TextureComparisonWindow(self.window, versions[0], versions[1], texture=texture)
            )
        except (OSError, ValueError, tk.TclError) as error:
            self.status.set(f"Could not open comparison: {error}")

    def _save_selected_decision(self) -> None:
        if self._page_loading:
            return
        rows = self._selected_rows()
        if not rows or any(not row.get("can_decide") for row in rows):
            if tk is None:
                raise RuntimeError("Tkinter is required to open the conflict review window.")
            return
        if len(rows) > 1 and not messagebox.askyesno(
            "Save conflict decisions",
            f"Record this decision for all {len(rows)} selected conflict groups?",
            parent=self.window,
        ):
            return
        choice = next(
            (key for key, label in DECISION_LABELS.items() if label == self.decision.get()),
            None,
        )
        if choice is None:
            return
        try:
            self.store.save_decisions(
                [{
                    "game_id": row["game_id"], "target": row["target"],
                    "filename_key": row["filename_key"], "signature": row["signature"],
                } for row in rows],
                decision=choice,
                on_change=self.on_change,
            )
        except (ValueError, sqlite3.Error) as error:
            self.status.set(str(error))
            self._request_page(reset=True)
            return
        for row in rows:
            row["saved_decision"] = choice
            row["decision_label"] = DECISION_LABELS[choice]
            self.table.set(row["_tree_id"], "decision", row["decision_label"])
        self.status.set(
            f"Saved “{DECISION_LABELS[choice]}” for {len(rows)} target(s); "
            "texture files were not changed."
        )
        self._request_page(reset=False)

    def next_page(self) -> None:
        if self._page_loading or not self._has_more or not self.rows:
            return
        self._cursor_history.append(self._cursor)
        last = self.rows[-1]
        sort_column = {
            "game": "game", "target": "target",
            "versions": "version_count", "evidence": "evidence",
        }[self.sort.get()]
        self._cursor = (
            last[sort_column], last["game_id"], last["target"], last["filename_key"],
        )
        self.page_status.set(f"Page {len(self._cursor_history) + 1}")
        self._request_page(reset=False)

    def previous_page(self) -> None:
        if self._page_loading or not self._cursor_history:
            return
        self._cursor = self._cursor_history.pop()
        self.page_status.set(f"Page {len(self._cursor_history) + 1}")
        self._request_page(reset=False)

    def _window_destroyed(self, event: Any) -> None:
        if event.widget is self.window and not self._closed:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        preference_window = getattr(self, "_preference_window", None)
        if preference_window is not None:
            preference_window.close()
        bulk_worker = getattr(self, "_bulk_decision_worker", None)
        if bulk_worker is not None:
            bulk_worker.stop()
            self._close_requested = True
            try:
                self.window.withdraw()
            except tk.TclError:
                pass
            self._schedule_poll()
            return
        self._closed = True
        self._bulk_snapshot_pending = False
        self._bulk_snapshot_revision = None
        self._generation += 1
        self._pending_worker = None
        for worker in self._workers:
            worker.stop()
        if self._poll_after is not None:
            try:
                self.window.after_cancel(self._poll_after)
            except tk.TclError:
                pass
            self._poll_after = None
        for comparison in self._comparisons:
            if not getattr(comparison, "_closed", True):
                comparison.close()
        try:
            self.window.destroy()
        except tk.TclError:
            pass

    def on_catalog_changed(self) -> None:
        """Stop all workspace workers before the owning app switches catalogs."""
        self.close()

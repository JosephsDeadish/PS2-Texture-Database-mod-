"""Disposable SQLite staging for progressive, read-only scan previews."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from itertools import islice
from pathlib import Path
from typing import Any, Iterable

from game_identity import (
    classify_folder_location, normalize_serial, suggest_semantic_folder_categories,
)


class ScanStagingCancelled(RuntimeError):
    """A staging request was cancelled; any write was rolled back."""


class ScanStagingStore:
    """Store scan discoveries outside the authoritative catalog until integration."""

    def __init__(self, filename: str | Path, *, create: bool = False) -> None:
        self.filename = str(filename)
        self.connection: sqlite3.Connection | None = None
        if create:
            self.connection = sqlite3.connect(self.filename)
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute("PRAGMA synchronous=NORMAL")
            self.connection.executescript(
                """CREATE TABLE IF NOT EXISTS staged_records(
                       sequence INTEGER PRIMARY KEY,
                       record_json TEXT NOT NULL,
                       search_text TEXT NOT NULL,
                       target_key TEXT NOT NULL,
                       game_identity TEXT NOT NULL,
                       game TEXT NOT NULL,
                       game_serial TEXT NOT NULL,
                       executable_crc TEXT NOT NULL,
                       region TEXT NOT NULL,
                       revision TEXT NOT NULL,
                       source_kind TEXT NOT NULL,
                       folder TEXT NOT NULL,
                       observed_folder TEXT NOT NULL DEFAULT '',
                       file_name TEXT NOT NULL,
                       dimensions TEXT NOT NULL,
                       image_format TEXT NOT NULL,
                       transparency TEXT NOT NULL,
                       folder_suggestions_json TEXT NOT NULL,
                       dump_organization TEXT NOT NULL,
                       replacement_location TEXT NOT NULL,
                       identity_conflict INTEGER NOT NULL
                   );
                   CREATE INDEX IF NOT EXISTS staged_records_game_idx
                       ON staged_records(game_identity,sequence);
                   CREATE INDEX IF NOT EXISTS staged_records_source_idx
                       ON staged_records(source_kind,sequence);
                   CREATE INDEX IF NOT EXISTS staged_records_target_idx
                       ON staged_records(target_key,sequence);
                   CREATE TABLE IF NOT EXISTS staged_folders(
                       folder_path TEXT PRIMARY KEY,
                       parent_path TEXT NOT NULL,
                       folder_name TEXT NOT NULL,
                       direct_records INTEGER NOT NULL DEFAULT 0,
                       records INTEGER NOT NULL DEFAULT 0
                   );
                   CREATE INDEX IF NOT EXISTS staged_folders_parent_idx
                       ON staged_folders(parent_path,folder_name COLLATE NOCASE);
                   CREATE TABLE IF NOT EXISTS staged_targets(
                       target_key TEXT PRIMARY KEY,
                       occurrence_count INTEGER NOT NULL
                   );
                   CREATE TABLE IF NOT EXISTS staged_games(
                       game_identity TEXT PRIMARY KEY,
                       records INTEGER NOT NULL DEFAULT 0
                   );
                   CREATE TABLE IF NOT EXISTS staging_stats(
                       singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                       records INTEGER NOT NULL DEFAULT 0,
                       games INTEGER NOT NULL DEFAULT 0,
                       conflicts INTEGER NOT NULL DEFAULT 0,
                       duplicate_targets INTEGER NOT NULL DEFAULT 0
                   );
                   CREATE TABLE IF NOT EXISTS staging_filter_counts(
                       filter_key TEXT PRIMARY KEY,
                       records INTEGER NOT NULL
                   );
                   CREATE TABLE IF NOT EXISTS staged_recognition(
                       sequence INTEGER PRIMARY KEY REFERENCES staged_records(sequence),
                       record_signature TEXT NOT NULL,
                       evidence_signature TEXT NOT NULL,
                       suggestion_json TEXT NOT NULL,
                       status TEXT NOT NULL CHECK(status IN
                           ('suggested','confirmed','corrected','rejected')),
                       correction_json TEXT
                   );"""
            )
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                columns = {
                    row[1] for row in self.connection.execute("PRAGMA table_info(staged_records)")
                }
                if "observed_folder" not in columns:
                    self.connection.execute(
                        "ALTER TABLE staged_records ADD COLUMN "
                        "observed_folder TEXT NOT NULL DEFAULT ''"
                    )
                self.connection.execute(
                    "CREATE INDEX IF NOT EXISTS staged_records_folder_idx "
                    "ON staged_records(observed_folder,sequence)"
                )
                columns = {
                    row[1] for row in self.connection.execute("PRAGMA table_info(staged_games)")
                }
                if "records" not in columns:
                    self.connection.execute(
                        "ALTER TABLE staged_games ADD COLUMN records INTEGER NOT NULL DEFAULT 0"
                    )
                    self.connection.execute(
                        """UPDATE staged_games SET records=(
                               SELECT COUNT(*) FROM staged_records
                               WHERE staged_records.game_identity=staged_games.game_identity
                           )"""
                    )
                self.connection.execute(
                    "INSERT OR IGNORE INTO staging_stats(singleton) VALUES(1)"
                )
                self.connection.commit()
            except BaseException:
                self.connection.rollback()
                self.connection.close()
                self.connection = None
                raise

    @staticmethod
    def _identity_key(record: dict[str, Any]) -> tuple[str, str]:
        release = [
            str(record.get(field) or "").strip().casefold()
            for field in ("game", "game_serial", "executable_crc", "region", "revision")
        ]
        if release[1]:
            release[0] = ""
            release[1] = (normalize_serial(release[1]) or release[1]).casefold()
        explicit_identifier = bool(record.get("pcsx2_identifier_explicit"))
        target = str(
            record.get("pcsx2_identifier") if explicit_identifier
            else record.get("file_name") or ""
        ).strip().casefold()
        encoded = json.dumps([release, target], ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest(), json.dumps(
            release, ensure_ascii=False, separators=(",", ":"),
        )

    def append_batch(
        self,
        records: Iterable[dict[str, Any]],
        *,
        semantic_rules: Iterable[dict[str, Any]] = (),
        catalog_filename: str | Path | None = None,
        folder_root: str | Path | None = None,
    ) -> int:
        """Stage records, optionally resolving exact releases for suggestions only."""
        connection = self.connection
        if connection is None:
            raise RuntimeError("The scan staging store is not open for writing.")
        root = (
            Path(folder_root).expanduser().resolve(strict=False)
            if folder_root is not None else None
        )
        staged = []
        folder_counts: Counter[str] = Counter()
        direct_folder_counts: Counter[str] = Counter()
        filter_counts: Counter[str] = Counter()
        semantic_rules = tuple(semantic_rules)
        suggestion_cache: dict[tuple[str, str, str], list[dict[str, str]]] = {}
        release_cache: dict[tuple[str, ...], str] = {}
        resolve_releases = catalog_filename is not None and any(
            isinstance(rule, dict) and rule.get("release_id")
            for rule in semantic_rules
        )
        for record in records:
            target_key, game_identity = self._identity_key(record)
            game = str(record.get("game") or "Unassigned")
            serial = str(record.get("game_serial") or "")
            crc = str(record.get("executable_crc") or "")
            region = str(record.get("region") or "")
            revision = str(record.get("revision") or "")
            source = str(record.get("source_kind") or "")
            folder = str(record.get("folder") or "")
            filename = str(record.get("file_name") or "")
            record_path = str(record.get("path") or record.get("local_path") or "")
            observed_folder = ""
            if record_path:
                parent = Path(record_path).expanduser().resolve(strict=False).parent
                if root is not None:
                    try:
                        observed_folder = parent.relative_to(root).as_posix()
                    except ValueError:
                        observed_folder = ""
                else:
                    observed_folder = parent.as_posix().lstrip("/")
                if observed_folder in ("", "."):
                    observed_folder = "."
                if observed_folder:
                    parts = observed_folder.split("/")
                    ancestors = ["/".join(parts[:index]) for index in range(1, len(parts) + 1)]
                    if observed_folder == ".":
                        ancestors = ["."]
                    for ancestor in ancestors:
                        folder_counts[ancestor] += 1
                    direct_folder_counts[observed_folder] += 1
            width, height = record.get("width"), record.get("height")
            dimensions = (
                f"{width} × {height}" if width and height else "Unknown"
            )
            image_format = str(
                record.get("image_format") or Path(filename).suffix.lstrip(".")
            ).upper()
            alpha = record.get("alpha")
            transparency = (
                "Yes" if alpha is True else "No" if alpha is False else "Unknown"
            )
            folder_classification = classify_folder_location(
                folder, source_kind=source,
            )
            release_id = ""
            if resolve_releases and not record.get("scan_identity_conflict"):
                release_key = tuple(
                    str(record.get(field) or "")
                    for field in ("game_serial", "executable_crc", "region", "revision")
                )
                if release_key not in release_cache:
                    release_cache[release_key] = self._resolve_catalog_release(
                        catalog_filename, record,
                    )
                release_id = release_cache[release_key]
            suggestion_key = (folder, serial, release_id)
            folder_suggestions = suggestion_cache.get(suggestion_key)
            if folder_suggestions is None:
                components = [part for part in re.split(r"[/\\]", folder) if part]
                folder_suggestions = suggest_semantic_folder_categories(
                    components, semantic_rules,
                    game_context={"game_serial": serial, "release_id": release_id},
                )
                suggestion_cache[suggestion_key] = folder_suggestions
            filter_counts[f"source:{source or 'unclassified'}"] += 1
            if source == "dump" and folder_classification["dump_organization"] in (
                "organized", "unorganized",
            ):
                filter_counts[f"__{folder_classification['dump_organization']}_dump__"] += 1
            if source == "replacement" and folder_classification["replacement_location"] in (
                "backup", "work in progress",
            ):
                location_key = (
                    "backup_replacement" if folder_classification["replacement_location"] == "backup"
                    else "wip_replacement"
                )
                filter_counts[f"__{location_key}__"] += 1
            searchable = " ".join((
                game, serial, crc, region, revision, source, folder, filename,
                str(record.get("pcsx2_identifier") or ""),
                str(record.get("description") or ""),
                str(record.get("image_format") or ""),
                observed_folder,
                folder_classification["dump_organization"],
                folder_classification["replacement_location"],
                " ".join(
                    value for suggestion in folder_suggestions
                    for value in (
                        suggestion.get("category_id", ""),
                        suggestion.get("entity_name", ""),
                        suggestion.get("entity_type", ""),
                        suggestion.get("role", ""),
                        suggestion.get("usage_context", ""),
                    )
                ),
            )).casefold()
            staged.append((
                json.dumps(record, ensure_ascii=False), searchable, target_key,
                game_identity, game, serial, crc, region, revision, source,
                folder, observed_folder, filename, dimensions, image_format, transparency,
                json.dumps(folder_suggestions, ensure_ascii=False),
                folder_classification["dump_organization"],
                folder_classification["replacement_location"],
                int(record.get("scan_identity_conflict") is True),
            ))
        if not staged:
            return 0
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.executemany(
                """INSERT INTO staged_records(
                       record_json,search_text,target_key,game_identity,game,
                       game_serial,executable_crc,region,revision,source_kind,
                       folder,observed_folder,file_name,dimensions,image_format,transparency,
                       folder_suggestions_json,dump_organization,
                       replacement_location,identity_conflict
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                staged,
            )
            connection.executemany(
                """INSERT INTO staged_folders(
                       folder_path,parent_path,folder_name,direct_records,records
                   ) VALUES(?,?,?,?,?)
                   ON CONFLICT(folder_path) DO UPDATE SET
                       direct_records=direct_records+excluded.direct_records,
                       records=records+excluded.records""",
                (
                    (
                        path,
                        path.rpartition("/")[0],
                        path.rpartition("/")[2] if path != "." else "Root files",
                        direct_folder_counts.get(path, 0),
                        count,
                    )
                    for path, count in folder_counts.items()
                ),
            )
            new_games = 0
            duplicates = 0
            conflicts = 0
            release_counts: Counter[str] = Counter()
            for row in staged:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO staged_games(game_identity) VALUES(?)",
                    (row[3],),
                )
                new_games += cursor.rowcount
                release_counts[row[3]] += 1
                conflicts += row[19]
                previous = connection.execute(
                    "SELECT occurrence_count FROM staged_targets WHERE target_key=?",
                    (row[2],),
                ).fetchone()
                if previous is not None:
                    duplicates += 1
                connection.execute(
                    """INSERT INTO staged_targets(target_key,occurrence_count)
                       VALUES(?,1)
                       ON CONFLICT(target_key) DO UPDATE SET
                           occurrence_count=occurrence_count+1""",
                    (row[2],),
                )
            connection.executemany(
                "UPDATE staged_games SET records=records+? WHERE game_identity=?",
                ((count, identity) for identity, count in release_counts.items()),
            )
            connection.execute(
                """UPDATE staging_stats SET records=records+?,games=games+?,
                       conflicts=conflicts+?,duplicate_targets=duplicate_targets+?
                   WHERE singleton=1""",
                (len(staged), new_games, conflicts, duplicates),
            )
            connection.executemany(
                """INSERT INTO staging_filter_counts(filter_key,records) VALUES(?,?)
                   ON CONFLICT(filter_key) DO UPDATE SET records=records+excluded.records""",
                filter_counts.items(),
            )
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        return len(staged)

    @staticmethod
    def _resolve_catalog_release(
        filename: str | Path, record: dict[str, Any],
    ) -> str:
        """Return an exact, uniquely matching complete release ID, or nothing."""
        values = tuple(
            str(record.get(field) or "")
            for field in ("game_serial", "executable_crc", "region", "revision")
        )
        normalized_serial = normalize_serial(values[0])
        if (
            any(value.strip().casefold() in {"", "unknown", "unassigned", "n/a", "none"}
                for value in values)
            or normalized_serial is None
            or re.fullmatch(r"[a-fA-F0-9]{8}", values[1]) is None
        ):
            return ""
        values = (normalized_serial, *values[1:])
        connection = sqlite3.connect(
            Path(filename).resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0,
        )
        try:
            rows = connection.execute(
                """SELECT id FROM games
                   WHERE disc_serial COLLATE BINARY=? AND executable_crc COLLATE BINARY=?
                     AND region COLLATE BINARY=?
                     AND revision COLLATE BINARY=? LIMIT 2""",
                values,
            ).fetchall()
            return str(rows[0][0]) if len(rows) == 1 and rows[0][0] else ""
        finally:
            connection.close()

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    @staticmethod
    def _canonical_json(value: Any) -> str:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        )

    @staticmethod
    def record_signature(sequence: int, record: dict[str, Any]) -> str:
        """SHA-256 of compact sorted-key UTF-8 JSON [sequence, record].

        JSON uses ensure_ascii=False and allow_nan=False. This signs the entire
        immutable staged record, including local paths, and its staging sequence;
        it is not a catalog identity.
        """
        if type(sequence) is not int or sequence < 1 or not isinstance(record, dict):
            raise ValueError("A positive sequence and record object are required.")
        data = ScanStagingStore._canonical_json([sequence, record])
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    @staticmethod
    def evidence_signature(record_signature: str, suggestion: dict[str, Any]) -> str:
        """SHA-256 of compact sorted-key UTF-8 JSON [record_signature, suggestion]."""
        data = ScanStagingStore._canonical_json([record_signature, suggestion])
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    @staticmethod
    def _check_cancel(cancel_event: Any) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanStagingCancelled("Staging request cancelled.")

    @staticmethod
    def _scope(
        after_sequence: int, limit: int, folder_path: str | None,
        game_identity: str | None, through_sequence: int | None = None,
    ) -> tuple[list[str], list[Any]]:
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("The sequence cursor must be a non-negative integer.")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Page size must be between 1 and 100.")
        if folder_path is not None and (not isinstance(folder_path, str) or not folder_path):
            raise ValueError("Folder must be a non-empty observed folder path or None.")
        if game_identity is not None and not isinstance(game_identity, str):
            raise ValueError("Game identity must be a string or None.")
        clauses = ["r.sequence>?"]
        params: list[Any] = [after_sequence]
        if through_sequence is not None:
            if type(through_sequence) is not int or through_sequence < 0:
                raise ValueError("The snapshot boundary must be a non-negative integer.")
            clauses.append("r.sequence<=?")
            params.append(through_sequence)
        if folder_path is not None:
            clauses.append(
                "(r.observed_folder=? OR "
                "(r.observed_folder>=? AND r.observed_folder<?))"
            )
            params.extend((folder_path, folder_path + "/", folder_path + "0"))
        if game_identity is not None:
            clauses.append("r.game_identity=?")
            params.append(game_identity)
        return clauses, params

    @staticmethod
    def _read_keyset(
        filename: str | Path, *, after_sequence: int, limit: int,
        folder_path: str | None, game_identity: str | None,
        through_sequence: int | None, status: str | None, suggestions: bool,
        cancel_event: Any, sequences: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        clauses, params = ScanStagingStore._scope(
            after_sequence, limit, folder_path, game_identity, through_sequence,
        )
        if sequences is not None:
            clauses.append("r.sequence IN (" + ",".join("?" for _ in sequences) + ")")
            params.extend(sequences)
        if status is not None:
            if status not in ("suggested", "confirmed", "corrected", "rejected"):
                raise ValueError("Unknown suggestion status.")
            clauses.append("s.status=?")
            params.append(status)
        ScanStagingStore._check_cancel(cancel_event)
        connection = sqlite3.connect(
            Path(filename).resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0,
        )
        connection.row_factory = sqlite3.Row
        if cancel_event is not None:
            connection.set_progress_handler(lambda: int(cancel_event.is_set()), 1000)
        try:
            columns = (
                ",s.record_signature AS saved_record_signature,s.evidence_signature,"
                "s.suggestion_json,s.status,s.correction_json"
                if suggestions else ""
            )
            join = " JOIN staged_recognition s ON s.sequence=r.sequence" if suggestions else ""
            rows = connection.execute(
                "SELECT r.sequence,r.record_json,r.observed_folder,r.game_identity"
                ",r.folder_suggestions_json"
                + columns + " FROM staged_records r" + join + " WHERE "
                + " AND ".join(clauses) + " ORDER BY r.sequence LIMIT ?",
                (*params, limit),
            ).fetchall()
            results = []
            for row in rows:
                ScanStagingStore._check_cancel(cancel_event)
                record = json.loads(row["record_json"])
                signature = ScanStagingStore.record_signature(row["sequence"], record)
                result = {
                    "sequence": row["sequence"], "record": record,
                    "record_signature": signature,
                    "observed_folder": row["observed_folder"],
                    "game_identity": row["game_identity"],
                    "folder_suggestions": json.loads(row["folder_suggestions_json"]),
                }
                if suggestions:
                    suggestion = json.loads(row["suggestion_json"])
                    result.update({
                        "suggestion": suggestion, "status": row["status"],
                        "correction": (
                            json.loads(row["correction_json"])
                            if row["correction_json"] is not None else None
                        ),
                        "evidence_signature": row["evidence_signature"],
                        "stale": (
                            signature != row["saved_record_signature"]
                            or ScanStagingStore.evidence_signature(signature, suggestion)
                            != row["evidence_signature"]
                        ),
                    })
                results.append(result)
            ScanStagingStore._check_cancel(cancel_event)
            return results
        except sqlite3.OperationalError as error:
            if cancel_event is not None and cancel_event.is_set():
                raise ScanStagingCancelled("Staging request cancelled.") from error
            raise
        finally:
            connection.close()

    @staticmethod
    def read_records_keyset(
        filename: str | Path, *, after_sequence: int = 0, limit: int = 100,
        folder_path: str | None = None, game_identity: str | None = None,
        through_sequence: int | None = None, cancel_event: Any = None,
    ) -> list[dict[str, Any]]:
        """Read scan records by sequence; folder includes descendants, release is exact."""
        return ScanStagingStore._read_keyset(
            filename, after_sequence=after_sequence, limit=limit,
            folder_path=folder_path, game_identity=game_identity,
            through_sequence=through_sequence, status=None,
            suggestions=False, cancel_event=cancel_event,
        )

    @staticmethod
    def read_suggestions_keyset(
        filename: str | Path, *, after_sequence: int = 0, limit: int = 100,
        folder_path: str | None = None, game_identity: str | None = None,
        status: str | None = None, through_sequence: int | None = None,
        cancel_event: Any = None,
    ) -> list[dict[str, Any]]:
        """Read saved evidence and decisions. A stale result cannot be decided."""
        return ScanStagingStore._read_keyset(
            filename, after_sequence=after_sequence, limit=limit,
            folder_path=folder_path, game_identity=game_identity,
            through_sequence=through_sequence, status=status,
            suggestions=True, cancel_event=cancel_event,
        )

    @staticmethod
    def read_suggestions_by_sequence(
        filename: str | Path, sequences: Iterable[int], *, cancel_event: Any = None,
    ) -> list[dict[str, Any]]:
        """Look up at most 100 unique sequences; return existing rows in sequence order."""
        ScanStagingStore._check_cancel(cancel_event)
        batch = list(islice(iter(sequences), 101))
        if (len(batch) > 100 or any(type(value) is not int or value < 1 for value in batch)
                or len(set(batch)) != len(batch)):
            raise ValueError("Provide at most 100 unique positive sequences.")
        if not batch:
            return []
        return ScanStagingStore._read_keyset(
            filename, after_sequence=0, limit=100, folder_path=None,
            game_identity=None, through_sequence=None, status=None, suggestions=True,
            cancel_event=cancel_event, sequences=batch,
        )

    @staticmethod
    def snapshot_scope(
        filename: str | Path, folder_path: str | None = None,
        game_identity: str | None = None, *, cancel_event: Any = None,
    ) -> tuple[int, int]:
        """Return (record count, max sequence) from one snapshot; empty maximum is 0.

        Pass max_sequence as through_sequence to subsequent keyset reads. Later
        appends are excluded; this does not freeze evidence or decision updates.
        """
        clauses, params = ScanStagingStore._scope(0, 100, folder_path, game_identity)
        ScanStagingStore._check_cancel(cancel_event)
        connection = sqlite3.connect(
            Path(filename).resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0,
        )
        if cancel_event is not None:
            connection.set_progress_handler(lambda: int(cancel_event.is_set()), 1000)
        try:
            total, maximum = connection.execute(
                "SELECT COUNT(*),COALESCE(MAX(r.sequence),0) FROM staged_records r WHERE "
                + " AND ".join(clauses), params,
            ).fetchone()
            ScanStagingStore._check_cancel(cancel_event)
            return int(total), int(maximum)
        except sqlite3.OperationalError as error:
            if cancel_event is not None and cancel_event.is_set():
                raise ScanStagingCancelled("Staging request cancelled.") from error
            raise
        finally:
            connection.close()

    def save_suggestions(
        self, items: Iterable[dict[str, Any]], *, cancel_event: Any = None,
    ) -> list[dict[str, Any]]:
        """CAS-save up to 100 evidence objects; decided suggestions are never replaced.

        Each item has sequence, record_signature, expected_evidence_signature
        (None means absent), and suggestion (a JSON object up to 64 KiB).
        Results have sequence and outcome: stored, decided, missing_record,
        stale_record, or stale_evidence. The whole batch rolls back on cancellation.
        """
        connection = self.connection
        if connection is None:
            raise RuntimeError("The scan staging store is not open for writing.")
        self._check_cancel(cancel_event)
        batch = list(islice(iter(items), 101))
        if len(batch) > 100:
            raise ValueError("At most 100 suggestions may be saved at once.")
        prepared = []
        seen = set()
        for item in batch:
            if not isinstance(item, dict):
                raise ValueError("Each suggestion must be an object.")
            sequence = item.get("sequence")
            record_sig = item.get("record_signature")
            expected = item.get("expected_evidence_signature")
            suggestion = item.get("suggestion")
            if (type(sequence) is not int or sequence < 1 or sequence in seen
                    or not isinstance(record_sig, str)
                    or (expected is not None and not isinstance(expected, str))
                    or "expected_evidence_signature" not in item
                    or not isinstance(suggestion, dict)):
                raise ValueError("Invalid suggestion item.")
            encoded = self._canonical_json(suggestion)
            if len(encoded.encode("utf-8")) > 65536:
                raise ValueError("Suggestion exceeds 64 KiB.")
            seen.add(sequence)
            prepared.append((sequence, record_sig, expected, encoded))
        self._check_cancel(cancel_event)
        if cancel_event is not None:
            connection.set_progress_handler(lambda: int(cancel_event.is_set()), 1000)
        try:
            connection.execute("BEGIN IMMEDIATE")
            results = []
            for sequence, record_sig, expected, encoded in prepared:
                self._check_cancel(cancel_event)
                row = connection.execute(
                    """SELECT r.record_json,s.record_signature,s.evidence_signature,
                              s.suggestion_json,s.status
                       FROM staged_records r LEFT JOIN staged_recognition s USING(sequence)
                       WHERE r.sequence=?""", (sequence,),
                ).fetchone()
                if row is None:
                    outcome = "missing_record"
                elif row[4] is not None and row[4] != "suggested":
                    outcome = "decided"
                elif self.record_signature(sequence, json.loads(row[0])) != record_sig:
                    outcome = "stale_record"
                elif row[2] != expected or (
                    row[2] is not None and (
                        row[1] != record_sig or
                        self.evidence_signature(record_sig, json.loads(row[3])) != row[2]
                    )
                ):
                    outcome = "stale_evidence"
                else:
                    signature = self.evidence_signature(record_sig, json.loads(encoded))
                    connection.execute(
                        """INSERT INTO staged_recognition
                           (sequence,record_signature,evidence_signature,suggestion_json,status)
                           VALUES(?,?,?,?, 'suggested')
                           ON CONFLICT(sequence) DO UPDATE SET
                               record_signature=excluded.record_signature,
                               evidence_signature=excluded.evidence_signature,
                               suggestion_json=excluded.suggestion_json""",
                        (sequence, record_sig, signature, encoded),
                    )
                    outcome = "stored"
                results.append({"sequence": sequence, "outcome": outcome})
            self._check_cancel(cancel_event)
            connection.commit()
            return results
        except BaseException as error:
            connection.rollback()
            if isinstance(error, sqlite3.OperationalError) and cancel_event is not None and cancel_event.is_set():
                raise ScanStagingCancelled("Staging request cancelled.") from error
            raise
        finally:
            connection.set_progress_handler(None, 0)

    def decide_suggestion(
        self, sequence: int, *, record_signature: str, evidence_signature: str,
        action: str, correction: dict[str, Any] | None = None,
        cancel_event: Any = None,
    ) -> bool:
        """Atomically decide current evidence; False means missing, stale or decided.

        action is confirm, correct or reject. Only correct accepts/requires a
        nonempty correction JSON object, bounded to 64 KiB. Decisions are final.
        """
        connection = self.connection
        if connection is None:
            raise RuntimeError("The scan staging store is not open for writing.")
        if (type(sequence) is not int or sequence < 1
                or not isinstance(record_signature, str)
                or not isinstance(evidence_signature, str)
                or action not in ("confirm", "correct", "reject")):
            raise ValueError("Invalid decision.")
        if action == "correct":
            if not isinstance(correction, dict) or not correction:
                raise ValueError("A correction must be a nonempty object.")
            encoded = self._canonical_json(correction)
            if len(encoded.encode("utf-8")) > 65536:
                raise ValueError("Correction exceeds 64 KiB.")
        elif correction is not None:
            raise ValueError("Only a correction decision accepts correction data.")
        else:
            encoded = None
        self._check_cancel(cancel_event)
        if cancel_event is not None:
            connection.set_progress_handler(lambda: int(cancel_event.is_set()), 1000)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT r.record_json,s.record_signature,s.evidence_signature,
                          s.suggestion_json,s.status
                   FROM staged_records r JOIN staged_recognition s USING(sequence)
                   WHERE r.sequence=?""", (sequence,),
            ).fetchone()
            valid = bool(
                row and row[4] == "suggested"
                and row[1] == record_signature and row[2] == evidence_signature
                and self.record_signature(sequence, json.loads(row[0])) == record_signature
                and self.evidence_signature(record_signature, json.loads(row[3])) == evidence_signature
            )
            if valid:
                connection.execute(
                    "UPDATE staged_recognition SET status=?,correction_json=? WHERE sequence=?",
                    ({"confirm": "confirmed", "correct": "corrected", "reject": "rejected"}[action],
                     encoded, sequence),
                )
            self._check_cancel(cancel_event)
            connection.commit()
            return valid
        except BaseException as error:
            connection.rollback()
            if isinstance(error, sqlite3.OperationalError) and cancel_event is not None and cancel_event.is_set():
                raise ScanStagingCancelled("Staging request cancelled.") from error
            raise
        finally:
            connection.set_progress_handler(None, 0)

    @staticmethod
    def read_page(
        filename: str | Path,
        *,
        query: str = "",
        source_kind: str = "",
        game_identity: str | None = None,
        folder_path: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        if limit < 1 or offset < 0:
            raise ValueError("Page size must be positive and offset non-negative.")
        connection = sqlite3.connect(
            Path(filename).resolve().as_uri() + "?mode=ro", uri=True,
            timeout=1.0,
        )
        connection.row_factory = sqlite3.Row
        clauses: list[str] = []
        parameters: list[Any] = []
        terms = [term.casefold() for term in query.split() if term]
        for term in terms:
            clauses.append("instr(search_text,?)>0")
            parameters.append(term)
        if source_kind == "__unclassified__":
            clauses.append("source_kind=''")
        elif source_kind == "__organized_dump__":
            clauses.extend(("source_kind='dump'", "dump_organization='organized'"))
        elif source_kind == "__unorganized_dump__":
            clauses.extend(("source_kind='dump'", "dump_organization='unorganized'"))
        elif source_kind == "__backup_replacement__":
            clauses.extend(("source_kind='replacement'", "replacement_location='backup'"))
        elif source_kind == "__wip_replacement__":
            clauses.extend((
                "source_kind='replacement'",
                "replacement_location='work in progress'",
            ))
        elif source_kind:
            clauses.append("source_kind=?")
            parameters.append(source_kind)
        if game_identity is not None:
            clauses.append("game_identity=?")
            parameters.append(game_identity)
        if folder_path:
            clauses.append(
                "(observed_folder=? OR "
                "(substr(observed_folder,1,length(?))=? "
                "AND substr(observed_folder,length(?)+1,1)='/'))"
            )
            parameters.extend((folder_path, folder_path, folder_path, folder_path))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        try:
            connection.execute("BEGIN")
            if game_identity is not None and not terms and not source_kind and not folder_path:
                count_row = connection.execute(
                    "SELECT records FROM staged_games WHERE game_identity=?",
                    (game_identity,),
                ).fetchone()
                total = count_row[0] if count_row else 0
            elif terms or game_identity is not None or folder_path:
                total = connection.execute(
                    "SELECT COUNT(*) FROM staged_records" + where, parameters,
                ).fetchone()[0]
            elif not source_kind:
                total = connection.execute(
                    "SELECT records FROM staging_stats WHERE singleton=1"
                ).fetchone()[0]
            else:
                count_key = (
                    f"source:{source_kind}"
                    if source_kind not in {
                        "__unclassified__", "__organized_dump__",
                        "__unorganized_dump__", "__backup_replacement__",
                        "__wip_replacement__",
                    }
                    else {
                        "__unclassified__": "source:unclassified",
                        "__organized_dump__": "__organized_dump__",
                        "__unorganized_dump__": "__unorganized_dump__",
                        "__backup_replacement__": "__backup_replacement__",
                        "__wip_replacement__": "__wip_replacement__",
                    }[source_kind]
                )
                count_row = connection.execute(
                    "SELECT records FROM staging_filter_counts WHERE filter_key=?",
                    (count_key,),
                ).fetchone()
                total = count_row[0] if count_row else 0
            rows = connection.execute(
                """SELECT r.sequence,r.record_json,r.source_kind,
                          r.folder_suggestions_json,
                          r.dump_organization,r.replacement_location,r.identity_conflict,
                          (t.occurrence_count>1) AS duplicate_target,r.observed_folder
                   FROM staged_records r JOIN staged_targets t USING(target_key)"""
                + where + " ORDER BY r.sequence LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            ).fetchall()
        finally:
            connection.close()
        results = []
        for row in rows:
            results.append({
                "sequence": int(row["sequence"]),
                "record": json.loads(row["record_json"]),
                "source_kind": row["source_kind"],
                "folder_suggestions": json.loads(row["folder_suggestions_json"]),
                "dump_organization": row["dump_organization"],
                "replacement_location": row["replacement_location"],
                "identity_conflict": bool(row["identity_conflict"]),
                "duplicate_target": bool(row["duplicate_target"]),
                "observed_folder": row["observed_folder"],
            })
        return results, int(total)

    @staticmethod
    def read_folder_page(
        filename: str | Path, *, limit: int = 50, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Read one bounded page of local, root-relative observed folders."""
        if limit < 1 or offset < 0:
            raise ValueError("Folder page size must be positive and offset non-negative.")
        connection = sqlite3.connect(
            Path(filename).resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN")
            total = connection.execute(
                "SELECT COUNT(*) FROM staged_folders"
            ).fetchone()[0]
            rows = connection.execute(
                """SELECT folder_path,parent_path,folder_name,direct_records,records
                   FROM staged_folders
                   ORDER BY folder_path COLLATE NOCASE,folder_path
                   LIMIT ? OFFSET ?""",
                (limit, offset),
            ).fetchall()
            return [dict(row) for row in rows], int(total)
        finally:
            connection.close()

    @staticmethod
    def read_release_page(
        filename: str | Path, *, limit: int = 50, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Read at most 200 release cards, ordered by stable staging identity."""
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("Release page size must be 1–200 and offset non-negative.")
        connection = sqlite3.connect(
            Path(filename).resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN")
            total = connection.execute(
                "SELECT games FROM staging_stats WHERE singleton=1"
            ).fetchone()[0]
            rows = connection.execute(
                """SELECT g.game_identity,r.game AS title,r.game_serial,
                          r.executable_crc,r.region,r.revision,
                          g.records AS staged_count
                   FROM (SELECT game_identity,records FROM staged_games
                         ORDER BY game_identity LIMIT ? OFFSET ?) AS g
                   JOIN staged_records AS r ON r.sequence=(
                       SELECT sequence FROM staged_records
                       WHERE game_identity=g.game_identity ORDER BY sequence LIMIT 1
                   )
                   ORDER BY g.game_identity""",
                (limit, offset),
            ).fetchall()
            return [dict(row) for row in rows], int(total)
        finally:
            connection.close()

    @staticmethod
    def statistics(filename: str | Path) -> dict[str, int]:
        connection = sqlite3.connect(
            Path(filename).resolve().as_uri() + "?mode=ro", uri=True,
            timeout=1.0,
        )
        try:
            records, games, conflicts, duplicates = connection.execute(
                """SELECT records,games,conflicts,duplicate_targets
                   FROM staging_stats WHERE singleton=1"""
            ).fetchone()
            filters = dict(connection.execute(
                "SELECT filter_key,records FROM staging_filter_counts"
            ))
            return {
                "records": int(records),
                "games": int(games),
                "conflicts": int(conflicts),
                "duplicate_targets": int(duplicates),
                "dumps": int(filters.get("source:dump", 0)),
                "organized_dumps": int(filters.get("__organized_dump__", 0)),
                "unorganized_dumps": int(filters.get("__unorganized_dump__", 0)),
                "replacements": int(filters.get("source:replacement", 0)),
                "backup_replacements": int(filters.get("__backup_replacement__", 0)),
                "wip_replacements": int(filters.get("__wip_replacement__", 0)),
            }
        finally:
            connection.close()

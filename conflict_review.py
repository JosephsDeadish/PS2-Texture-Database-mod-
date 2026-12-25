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
EVIDENCE_VALUES = ("Byte-identical", "Pixel-identical", "Role disagreement",
                   "Different content", "Hash unknown")
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_DECISION_TABLE = "local_conflict_review_decisions"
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
    """Install the private decision table on the active catalog, idempotently."""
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


class ConflictReviewStore:
    """Bounded SQLite queries and hash-guarded local decisions for one catalog."""

    def __init__(self, catalog: Any):
        self.catalog = catalog
        self.connection = catalog.connection
        self._register_sql_functions(self.connection)
        ensure_conflict_review_schema(self.connection)

    @staticmethod
    def _group_ctes() -> str:
        return f"""
            WITH grouped AS (
                SELECT
                    g.id AS game_id,
                    g.title AS game,
                    g.disc_serial AS game_serial,
                    g.executable_crc,
                    g.region,
                    g.revision,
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
                       d.decision AS saved_decision,
                       d.decision_key
                FROM identified
                LEFT JOIN {_DECISION_TABLE} d
                  ON d.target_key=conflict_review_target_key(
                      identified.game_id,identified.target,identified.filename_key
                  )
                 AND d.signature=identified.signature
            )
        """

    @staticmethod
    def _register_target_function(connection: sqlite3.Connection) -> None:
        connection.create_function(
            "conflict_review_target_key", 3, _target_key, deterministic=True,
        )
        connection.create_function(
            "conflict_review_filename_key", 1, _filename_key, deterministic=True,
        )

    def _register_sql_functions(self, connection: sqlite3.Connection) -> None:
        _register_aggregates(connection)
        self._register_target_function(connection)

    @staticmethod
    def _filters(
        *, search: str, evidence: str, review_state: str,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        parameters: list[Any] = []
        needle = search.strip()
        if needle:
            escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append(
                """(game LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR game_serial LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR region LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR revision LIKE ? ESCAPE '\\' COLLATE NOCASE
                    OR target LIKE ? ESCAPE '\\' COLLATE NOCASE)"""
            )
            parameters.extend([f"%{escaped}%"] * 5)
        if evidence != "All evidence":
            clauses.append("evidence=?")
            parameters.append(evidence)
        if review_state == "Needs review":
            clauses.append("saved_decision IS NULL")
        elif review_state == "Reviewed":
            clauses.append("saved_decision IS NOT NULL")
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), parameters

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
        )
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
                {"AND" if where else "WHERE"} (
                    ({sort_operand} {compare} {sort_parameter})
                    OR ({sort_operand} = {sort_parameter} AND game_id {compare} ?)
                    OR ({sort_operand} = {sort_parameter} AND game_id = ?
                        AND target COLLATE NOCASE {compare} ?)
                    OR ({sort_operand} = {sort_parameter} AND game_id = ?
                        AND target COLLATE NOCASE = ? COLLATE NOCASE
                        AND filename_key {compare} ?)
                )
            """
            parameters.extend((
                after[0], after[0], after[1], after[0], after[1], after[2],
                after[0], after[1], after[2], after[3],
            ))
        sql = self._group_ctes() + f"""
            SELECT reviewed.* FROM reviewed
            {where}
            {cursor_clause}
            ORDER BY {sort_expression} COLLATE NOCASE {direction},
                     game_id {direction}, target COLLATE NOCASE {direction},
                     filename_key {direction}
            LIMIT ?
        """
        rows = [dict(row) for row in connection.execute(sql, [*parameters, limit + 1])]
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
        return {"rows": rows, "has_more": has_more, "next_cursor": next_cursor}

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
        on_change: Callable[[str, str | None], Any] | None = None,
    ) -> list[str]:
        if decision not in DECISIONS:
            raise ValueError("Choose one of the supported non-destructive decisions.")
        if not groups:
            return []
        if any(not _HASH_RE.fullmatch(str(group.get("signature") or ""))
               for group in groups):
            raise ValueError("A decision requires known file hashes for every version.")
        token: str | None = None
        create_capture = getattr(self.catalog, "create_catalog_undo_capture", None)
        finalize_capture = getattr(self.catalog, "finalize_catalog_undo_capture", None)
        if callable(create_capture):
            token = create_capture()
        changed = False
        try:
            transaction = getattr(self.catalog, "transaction", None)
            if callable(transaction):
                with transaction() as connection:
                    changed = self._apply_decisions(connection, groups, decision)
            else:
                connection = self.connection
                connection.execute("BEGIN IMMEDIATE")
                try:
                    changed = self._apply_decisions(connection, groups, decision)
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
    ) -> bool:
        changed = False
        seen: set[str] = set()
        for group in groups:
            game_id, target = group["game_id"], group["target"]
            filename_key, expected = group["filename_key"], group["signature"]
            target_key = _target_key(game_id, target, filename_key)
            if target_key in seen:
                raise ValueError("The selection contains a duplicate target.")
            seen.add(target_key)
            actual = self.current_signature(game_id, target, filename_key)
            if actual != expected:
                raise ValueError(
                    "A selected target changed or has unknown hashes. "
                    "Refresh and review the selection again."
                )
            key = _decision_key(target_key, actual)
            existing = connection.execute(
                f"SELECT decision FROM {_DECISION_TABLE} WHERE decision_key=?",
                (key,),
            ).fetchone()
            if existing is not None and existing["decision"] == decision:
                continue
            self._write_decision(
                connection, game_id, target, filename_key, actual, decision,
            )
            changed = True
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
            "filename": filename, "thread": None, "connection": None, "closed": False,
        }
        self.result: queue.Queue[tuple[int, Any, Exception | None]] | None = None
        self.generation = 0
        self.thread: threading.Thread | None = None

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
                connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
                self.task_state["connection"] = connection
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA busy_timeout=5000")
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
                else:
                    result_value = ConflictReviewStore._versions_connection(
                        connection, **self.arguments
                    )
                error = None
                if not self.cancel.is_set() and not self.task_state["closed"]:
                    self.result.put((self.generation, result_value, error))
            except Exception as caught:
                result_value, error = None, caught
                if not self.cancel.is_set() and not self.task_state["closed"]:
                    self.result.put((self.generation, result_value, error))
            finally:
                if connection is not None:
                    try:
                        connection.set_progress_handler(None, 0)
                    except sqlite3.Error:
                        pass
                    connection.close()
                self.task_state["connection"] = None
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


def _readonly_page(
    connection: sqlite3.Connection,
    *,
    limit: int = DEFAULT_PAGE_SIZE,
    after: tuple[Any, str, str] | None = None,
    search: str = "",
    evidence: str = "All evidence",
    review_state: str = "All",
    sort: str = "game",
    descending: bool = False,
) -> dict[str, Any]:
    # Keep query construction and validation identical for both worker and model paths.
    proxy = object.__new__(ConflictReviewStore)
    proxy.connection = connection
    proxy._register_sql_functions(connection)
    return ConflictReviewStore.page(
        proxy, limit=limit, after=after, search=search, evidence=evidence,
        review_state=review_state, sort=sort, descending=descending,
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
    ):
        self.parent = parent
        self.catalog = catalog
        self.store = ConflictReviewStore(catalog)
        self.on_change = on_change
        self.background_tasks = background_tasks
        self.page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
        self.window = tk.Toplevel(parent)
        self.window.title("Local version conflict workspace")
        self.window.geometry("1120x760")
        self.window.minsize(800, 540)
        self._closed = False
        self._generation = 0
        self._workers: list[_ReviewWorker] = []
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
        self.search = tk.StringVar()
        self.evidence = tk.StringVar(value="All evidence")
        self.review_state = tk.StringVar(value="Needs review")
        self.sort = tk.StringVar(value="game")
        self.descending = tk.BooleanVar(value=False)
        self.decision = tk.StringVar(value=DECISION_LABELS[DECISIONS[0]])
        self.status = tk.StringVar(value="Loading local conflict candidates…")
        self.page_status = tk.StringVar(value="Page 1")
        self._build()
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Destroy>", self._window_destroyed, add="+")
        self._request_page(reset=True)

    def _build(self) -> None:
        filters = ttk.Frame(self.window, padding=8)
        filters.pack(fill="x")
        ttk.Label(filters, text="Filter").pack(side="left")
        search = ttk.Entry(filters, textvariable=self.search, width=28)
        search.pack(side="left", padx=5)
        search.bind("<Return>", lambda _event: self._request_page(reset=True))
        ttk.Label(filters, text="Evidence").pack(side="left", padx=(8, 2))
        evidence_picker = ttk.Combobox(
            filters, textvariable=self.evidence, state="readonly", width=20,
            values=("All evidence", *EVIDENCE_VALUES),
        )
        evidence_picker.pack(side="left")
        evidence_picker.bind("<<ComboboxSelected>>", lambda _event: self._request_page(reset=True))
        ttk.Label(filters, text="Review").pack(side="left", padx=(8, 2))
        review_picker = ttk.Combobox(
            filters, textvariable=self.review_state, state="readonly", width=15,
            values=("Needs review", "Reviewed", "All"),
        )
        review_picker.pack(side="left")
        review_picker.bind("<<ComboboxSelected>>", lambda _event: self._request_page(reset=True))
        ttk.Label(filters, text="Sort").pack(side="left", padx=(8, 2))
        sort_picker = ttk.Combobox(
            filters, textvariable=self.sort, state="readonly", width=10,
            values=("game", "target", "versions", "evidence"),
        )
        sort_picker.pack(side="left")
        sort_picker.bind("<<ComboboxSelected>>", lambda _event: self._request_page(reset=True))
        ttk.Checkbutton(
            filters, text="Descending", variable=self.descending,
            command=lambda: self._request_page(reset=True),
        ).pack(side="left", padx=4)
        ttk.Button(filters, text="Refresh", command=lambda: self._request_page(reset=True)).pack(
            side="right",
        )

        table_frame = ttk.Frame(self.window, padding=(8, 0))
        table_frame.pack(fill="both", expand=True)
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
        self.table.configure(yscrollcommand=yscroll.set)
        self.table.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")
        self.table.bind("<<TreeviewSelect>>", self._selected_group)

        details_frame = ttk.LabelFrame(self.window, text="Local file versions", padding=6)
        details_frame.pack(fill="both", expand=True, padx=8, pady=6)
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
        self.version_table.configure(yscrollcommand=detail_scroll.set)
        self.version_table.pack(side="left", fill="both", expand=True)
        detail_scroll.pack(side="right", fill="y")
        self.version_table.bind("<<TreeviewSelect>>", self._version_selected)
        self.version_table.bind("<Double-1>", lambda _event: self.compare_selected())

        controls = ttk.Frame(self.window, padding=8)
        controls.pack(fill="x")
        self.more_versions = ttk.Button(
            controls, text="More versions", command=self._load_more_versions, state="disabled",
        )
        self.more_versions.pack(side="left")
        ttk.Button(controls, text="Compare selected", command=self.compare_selected).pack(
            side="left", padx=5,
        )
        ttk.Label(controls, text="Record decision").pack(side="left", padx=(18, 4))
        decision_picker = ttk.Combobox(
            controls, textvariable=self.decision, state="readonly", width=20,
            values=tuple(DECISION_LABELS[item] for item in DECISIONS),
        )
        decision_picker.pack(side="left")
        self.save_button = ttk.Button(
            controls, text="Save decision", command=self._save_selected_decision,
            state="disabled",
        )
        self.save_button.pack(side="left", padx=5)
        ttk.Button(controls, text="Previous", command=self.previous_page).pack(
            side="right", padx=3,
        )
        ttk.Button(controls, text="Next", command=self.next_page).pack(side="right", padx=3)
        ttk.Label(controls, textvariable=self.page_status).pack(side="right", padx=8)
        ttk.Label(self.window, textvariable=self.status, anchor="w", padding=(8, 2)).pack(
            fill="x",
        )
        ttk.Label(
            self.window,
            text="Evidence is a review aid, not proof. Decisions are local and non-destructive; "
                 "unknown file hashes cannot be approved.",
            anchor="w", wraplength=1080, padding=(8, 2),
        ).pack(fill="x")

    def _start_worker(self, operation: str, arguments: dict[str, Any]) -> None:
        if self.catalog.filename == ":memory:":
            try:
                if operation == "page":
                    result = self.store.page(**arguments)
                    self._display_page(result)
                else:
                    result = self.store.versions_page(**arguments)
                    self._display_versions(result)
            except (ValueError, sqlite3.Error) as error:
                self.status.set(f"Conflict query failed: {error}")
            return
        for worker in self._workers:
            worker.cancel.set()
        self._generation += 1
        worker = _ReviewWorker(
            str(self.catalog.filename), operation, arguments,
            background_tasks=self.background_tasks,
        )
        self._workers.append(worker)
        worker.start(self._results, self._generation)
        self._schedule_poll()

    def _schedule_poll(self) -> None:
        if not self._closed and self._poll_after is None:
            self._poll_after = self.window.after(40, self._poll_results)

    def _poll_results(self) -> None:
        self._poll_after = None
        if self._closed:
            return
        while True:
            try:
                generation, result, error = self._results.get_nowait()
            except queue.Empty:
                break
            if generation != self._generation:
                continue
            if error is not None:
                self.status.set(f"Conflict query failed: {error}")
                continue
            if isinstance(result, dict) and "next_cursor" in result:
                self._display_page(result)
            else:
                self._display_versions(result)
        self._workers = [
            worker for worker in self._workers
            if worker.thread is not None and worker.thread.is_alive()
        ]
        if self._workers:
            self._schedule_poll()

    def _request_page(self, *, reset: bool) -> None:
        if self._closed:
            return
        if reset:
            self._cursor = None
            self._cursor_history.clear()
            self.page_status.set("Page 1")
        self.status.set("Loading a bounded SQLite page…")
        self._start_worker("page", {
            "limit": self.page_size,
            "after": self._cursor,
            "search": self.search.get(),
            "evidence": self.evidence.get(),
            "review_state": self.review_state.get(),
            "sort": self.sort.get(),
            "descending": self.descending.get(),
        })

    def _display_page(self, page: dict[str, Any]) -> None:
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
        self.status.set(f"Showing {len(self.rows)} conflict groups on this page.")
        self.save_button.configure(state="disabled")
        self._clear_versions()

    def _selected_row(self) -> dict[str, Any] | None:
        rows = self._selected_rows()
        return rows[0] if len(rows) == 1 else None

    def _selected_rows(self) -> list[dict[str, Any]]:
        selected = set(self.table.selection())
        return [row for row in self.rows if row["_tree_id"] in selected]

    def _selected_group(self, _event: Any = None) -> None:
        row = self._selected_row()
        if row is None:
            self._clear_versions()
            self._update_decision_button()
            return
        self.versions = []
        self._version_cursor = ""
        self._load_version_page(row, after_id="")

    def _load_version_page(self, row: dict[str, Any], *, after_id: str) -> None:
        self._start_worker("versions", {
            "game_id": row["game_id"], "target": row["target"],
            "filename_key": row["filename_key"],
            "after_id": after_id, "limit": 100,
        })

    def _clear_versions(self) -> None:
        self.versions = []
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
            "normal" if selected and all(row.get("can_decide") for row in selected)
            else "disabled"
        )
        self.save_button.configure(state=state)

    def _version_selected(self, _event: Any = None) -> None:
        self._update_decision_button()

    def compare_selected(self) -> None:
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
        if not self._has_more or not self.rows:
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
        if not self._cursor_history:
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
        self._closed = True
        self._generation += 1
        for worker in self._workers:
            worker.cancel.set()
        if self._poll_after is not None:
            try:
                self.window.after_cancel(self._poll_after)
            except tk.TclError:
                pass
            self._poll_after = None
        current = threading.current_thread()
        for worker in self._workers:
            if worker.thread is not None and worker.thread is not current:
                worker.thread.join(timeout=2.0)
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

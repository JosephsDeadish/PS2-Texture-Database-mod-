"""Bounded background recognition of one staged scan scope."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from game_identity import classify_folder_location, local_file_parent
from scan_evidence import ScanEvidenceCancelled, inspect_catalog_evidence
from scan_staging import ScanStagingCancelled, ScanStagingStore


def recognize_staged_scope(
    staging_filename: str | Path,
    catalog_filename: str | Path,
    *,
    folder_path: str | None = None,
    game_identity: str | None = None,
    cancel_event: Any = None,
    progress_callback: Any = None,
    batch_size: int = 25,
) -> dict[str, int | bool | dict[str, int]]:
    """Inspect an initial snapshot in bounded keyset pages, retaining review evidence."""
    if type(batch_size) is not int or not 1 <= batch_size <= 100:
        raise ValueError("Recognition batch size must be between 1 and 100.")
    try:
        total, max_sequence = ScanStagingStore.snapshot_scope(
            staging_filename, folder_path, game_identity, cancel_event=cancel_event,
        )
    except ScanStagingCancelled:
        return {"processed": 0, "total": 0, "stored": 0, "skipped": 0,
                "skip_reasons": {}, "cancelled": True}

    processed = 0
    stored = 0
    skipped = 0
    skip_reasons: dict[str, int] = {}
    cursor = 0
    if progress_callback:
        progress_callback(processed, total)
    if cancel_event is not None and cancel_event.is_set():
        return {"processed": 0, "total": total, "stored": 0, "skipped": 0,
                "skip_reasons": {}, "cancelled": True}
    writer = ScanStagingStore(staging_filename, create=True)
    try:
        while cursor < max_sequence:
            if cancel_event is not None and cancel_event.is_set():
                break
            rows = ScanStagingStore.read_records_keyset(
                staging_filename, after_sequence=cursor, limit=batch_size,
                folder_path=folder_path, game_identity=game_identity,
                through_sequence=max_sequence, cancel_event=cancel_event,
            )
            if not rows:
                break
            saved = ScanStagingStore.read_suggestions_by_sequence(
                staging_filename, (row["sequence"] for row in rows),
                cancel_event=cancel_event,
            )
            existing = {row["sequence"]: row for row in saved}
            evidence = inspect_catalog_evidence(
                catalog_filename, rows, page_size=batch_size,
                include_image_content=True, include_lod=True,
                cancel_event=cancel_event,
            )
            by_sequence = {row["sequence"]: row for row in rows}
            for item in evidence:
                record = by_sequence[item["sequence"]]["record"]
                item["folder_suggestions"] = by_sequence[item["sequence"]].get(
                    "folder_suggestions", [],
                )
                targets = item.get("textures", ())
                source_kind = record.get("source_kind")
                if (
                    item.get("status") == "known_target"
                    and item.get("release_id")
                    and len(targets) == 1
                    and source_kind in ("dump", "replacement")
                    and item.get("image_content_status") != "stale_scan_hash"
                ):
                    location = classify_folder_location(
                        local_file_parent(str(record.get("path") or "")),
                        source_kind=source_kind,
                    )
                    organization = location["dump_organization"]
                    replacement = location["replacement_location"]
                    item["source_proposal"] = {
                        "texture_id": targets[0]["texture_id"],
                        "classification": (
                            "original" if source_kind == "dump" else "replacement"
                        ),
                        "dump_organization": (
                            organization if organization in ("organized", "unorganized")
                            and source_kind == "dump" else "unknown"
                        ),
                        "replacement_location": (
                            replacement if replacement in (
                                "active", "inactive", "backup", "work in progress",
                            ) and source_kind == "replacement" else "unknown"
                        ),
                    }
            outcomes = writer.save_suggestions(
                ({
                    "sequence": item["sequence"],
                    "record_signature": by_sequence[item["sequence"]]["record_signature"],
                    "expected_evidence_signature": (
                        existing[item["sequence"]]["evidence_signature"]
                        if item["sequence"] in existing else None
                    ),
                    "suggestion": item,
                } for item in evidence),
                cancel_event=cancel_event,
            )
            processed += len(rows)
            stored += sum(item["outcome"] == "stored" for item in outcomes)
            skipped += sum(item["outcome"] != "stored" for item in outcomes)
            for item in outcomes:
                outcome = item["outcome"]
                if outcome != "stored":
                    skip_reasons[outcome] = skip_reasons.get(outcome, 0) + 1
            cursor = rows[-1]["sequence"]
            if progress_callback:
                progress_callback(processed, total)
    except (ScanEvidenceCancelled, ScanStagingCancelled):
        return {"processed": processed, "total": total, "stored": stored,
                "skipped": skipped, "skip_reasons": skip_reasons, "cancelled": True}
    finally:
        writer.close()
    return {
        "processed": processed, "total": total, "stored": stored,
        "skipped": skipped, "skip_reasons": skip_reasons,
        "cancelled": bool(cancel_event is not None and cancel_event.is_set()),
    }

"""Bounded, read-only catalog evidence for staged texture scan records."""

from __future__ import annotations

from itertools import islice
from pathlib import Path
import re
from typing import Any, Iterable

from database import SQLiteCatalog, _path_key, _pcsx2_filename_key
from game_identity import normalize_serial


_MAX_PAGE_SIZE = 100
_MAX_TEXT_LENGTH = 512
_RELEASE_FIELDS = ("game_serial", "executable_crc", "region", "revision")


class ScanEvidenceCancelled(RuntimeError):
    """Raised when a worker request is cancelled before its evidence is complete."""


def _text(record: dict[str, Any], key: str, *aliases: str) -> tuple[str, bool]:
    values = []
    for name in (key, *aliases):
        raw = record.get(name)
        if raw is None:
            continue
        if not isinstance(raw, str):
            return "", True
        value = raw.strip()
        if value:
            if len(value) > _MAX_TEXT_LENGTH:
                return "", True
            values.append(value)
    if len({value.casefold() for value in values}) > 1:
        return "", True
    return (values[0] if values else ""), False


class ScanCatalogEvidence:
    """Resolve staged scan records against the catalog without sharing connections.

    Each page call owns a fresh read-only ``SQLiteCatalog`` connection, making
    instances safe to reuse from worker threads. Results retain the staging
    sequence so callers can reject responses for stale scan pages.
    """

    def __init__(
        self,
        catalog_filename: str | Path,
        *,
        max_page_size: int = _MAX_PAGE_SIZE,
        max_candidates: int = 20,
    ) -> None:
        if not 1 <= max_page_size <= _MAX_PAGE_SIZE:
            raise ValueError(f"max_page_size must be between 1 and {_MAX_PAGE_SIZE}.")
        if not 1 <= max_candidates <= _MAX_PAGE_SIZE:
            raise ValueError(f"max_candidates must be between 1 and {_MAX_PAGE_SIZE}.")
        self.catalog_filename = str(catalog_filename)
        self.max_page_size = max_page_size
        self.max_candidates = max_candidates

    def inspect_page(
        self,
        staged_cards: Iterable[dict[str, Any]],
        *,
        include_lod: bool = False,
        include_image_content: bool = False,
        lod_limit: int | None = None,
        cancel_event: Any = None,
        progress_callback: Any = None,
    ) -> list[dict[str, Any]]:
        """Return evidence for at most ``max_page_size`` staging read-page cards."""
        lod_limit = min(20, self.max_candidates) if lod_limit is None else lod_limit
        if not 1 <= lod_limit <= self.max_candidates:
            raise ValueError(
                f"lod_limit must be between 1 and {self.max_candidates}."
            )
        cards = list(islice(iter(staged_cards), self.max_page_size + 1))
        if len(cards) > self.max_page_size:
            raise ValueError(
                f"At most {self.max_page_size} staged records may be inspected at once."
            )
        for card in cards:
            if not isinstance(card, dict) or type(card.get("sequence")) is not int or card["sequence"] < 1:
                raise ValueError("Each staged card must have a positive integer sequence.")
            if not isinstance(card.get("record"), dict):
                raise ValueError("Each staged card must contain a record object.")

        if not cards:
            return []
        if cancel_event is not None and cancel_event.is_set():
            raise ScanEvidenceCancelled("Catalog evidence request cancelled.")
        catalog = SQLiteCatalog.open_reader(self.catalog_filename)
        if cancel_event is not None and cancel_event.is_set():
            catalog.close()
            raise ScanEvidenceCancelled("Catalog evidence request cancelled.")
        if cancel_event is not None:
            catalog.connection.set_progress_handler(
                lambda: int(cancel_event.is_set()), 1000,
            )
        try:
            try:
                evidence = []
                for index, card in enumerate(cards, 1):
                    if cancel_event is not None and cancel_event.is_set():
                        raise ScanEvidenceCancelled(
                            "Catalog evidence request cancelled."
                        )
                    evidence.append(self._inspect_card(
                        catalog, card, include_lod, include_image_content,
                        lod_limit, cancel_event,
                    ))
                    if progress_callback is not None:
                        progress_callback(index, len(cards))
                return evidence
            except Exception as error:
                if cancel_event is not None and cancel_event.is_set():
                    raise ScanEvidenceCancelled("Catalog evidence request cancelled.") from error
                raise
        finally:
            catalog.connection.set_progress_handler(None, 0)
            catalog.close()

    def _inspect_card(
        self,
        catalog: SQLiteCatalog,
        card: dict[str, Any],
        include_lod: bool,
        include_image_content: bool,
        lod_limit: int,
        cancel_event: Any,
    ) -> dict[str, Any]:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanEvidenceCancelled("Catalog evidence request cancelled.")
        record = card["record"]
        result: dict[str, Any] = {
            "sequence": card["sequence"],
            "status": "missing_identity",
            "reason": "",
            "release_id": None,
            "target_identifier": None,
            "target_filename": None,
            "textures": [],
            "local_versions": [],
            "has_known_local_version": False,
            "local_version_status": "unknown",
            "matched_local_version_id": None,
            "competing_replacements": [],
            "candidate_inspection_truncated": False,
            "lod_status": "not_requested" if not include_lod else "unavailable",
            "lod_candidates": [],
            "image_content_status": (
                "not_requested" if not include_image_content else "unavailable"
            ),
            "image_content_suggestions": [],
        }
        if record.get("scan_identity_conflict") is True:
            result.update(status="unconfirmed_conflict", reason="staged_release_conflict")
            return result

        release_values: dict[str, str] = {}
        aliases = {
            "game_serial": ("disc_serial",),
            "executable_crc": ("crc",),
        }
        conflicted = False
        for field in _RELEASE_FIELDS:
            value, is_conflicted = _text(record, field, *aliases.get(field, ()))
            release_values[field] = value
            conflicted |= is_conflicted
        if conflicted:
            result.update(status="unconfirmed_conflict", reason="conflicting_release_fields")
            return result
        serial_input = release_values["game_serial"]
        release_values["game_serial"] = normalize_serial(serial_input) or ""
        release_values["executable_crc"] = release_values["executable_crc"].upper()
        if serial_input and not release_values["game_serial"]:
            result["reason"] = "invalid_release_identity"
            return result
        missing = [
            field for field in _RELEASE_FIELDS
            if not release_values[field]
        ]
        if missing or not re.fullmatch(r"[A-F0-9]{8}", release_values["executable_crc"]):
            result["reason"] = (
                "incomplete_release_identity"
                if missing
                else "invalid_release_identity"
            )
            return result

        release_rows = catalog.connection.execute(
            """SELECT id FROM games
               WHERE disc_serial=?
                 AND executable_crc=?
                 AND region=? COLLATE NOCASE
                 AND revision=? COLLATE NOCASE
               ORDER BY id LIMIT 2""",
            (
                release_values["game_serial"], release_values["executable_crc"],
                release_values["region"], release_values["revision"],
            ),
        ).fetchall()
        if not release_rows:
            result.update(status="unconfirmed_release", reason="no_exact_release_match")
            return result
        if len(release_rows) > 1:
            result.update(status="ambiguous_release", reason="multiple_exact_release_matches")
            return result
        release_id = str(release_rows[0]["id"])
        result["release_id"] = release_id

        identifier, identifier_conflict = _text(
            record, "pcsx2_identifier", "texture_identifier",
        )
        filename, filename_conflict = _text(
            record, "file_name", "original_filename",
        )
        if identifier_conflict or filename_conflict:
            result.update(status="unconfirmed_conflict", reason="conflicting_target_fields")
            return result
        if not identifier or not filename:
            result["reason"] = "incomplete_replacement_target"
            return result
        result["target_identifier"] = identifier
        result["target_filename"] = filename

        filename_key = _pcsx2_filename_key(filename)
        targets = catalog.connection.execute(
            """SELECT id,pcsx2_identifier,pcsx2_filename,width,height,
                      source_kind,mipmap_count
               FROM textures
               WHERE game_id=?
                 AND pcsx2_identifier=? COLLATE NOCASE
                 AND catalog_target_filename_key(pcsx2_filename)=?
               ORDER BY id LIMIT ?""",
            (release_id, identifier, filename_key, self.max_candidates + 1),
        ).fetchall()
        if len(targets) > self.max_candidates:
            result.update(
                status="evidence_truncated",
                reason="exact_target_candidates_truncated",
                candidate_inspection_truncated=True,
            )
            return result
        if len(targets) > 1:
            result.update(status="ambiguous_target", reason="multiple_exact_target_matches")
            return result

        target_id = str(targets[0]["id"]) if targets else ""
        if target_id:
            target = targets[0]
            result["textures"] = [{
                "texture_id": target_id,
                "pcsx2_identifier": target["pcsx2_identifier"],
                "file_name": target["pcsx2_filename"],
                "width": target["width"],
                "height": target["height"],
                "source_kind": target["source_kind"],
            }]
            result.update(status="known_target", reason="exact_release_and_target_match")
            versions = catalog.connection.execute(
                """SELECT id,source_kind,classification,available,local_path_key,
                          file_sha256,decoded_pixel_hash,rgb_hash,alpha_hash
                   FROM texture_file_versions
                   WHERE texture_id=?
                   ORDER BY id LIMIT ?""",
                (target_id, self.max_candidates + 1),
            ).fetchall()
            if len(versions) > self.max_candidates:
                result["candidate_inspection_truncated"] = True
                result["version_evidence_truncated"] = True
            staged_path_value = record.get("path") or record.get("local_path") or ""
            staged_path = (
                staged_path_value.strip()
                if isinstance(staged_path_value, str)
                and len(staged_path_value) <= 4096
                else ""
            )
            staged_path_key = _path_key(staged_path) if staged_path else ""
            raw_sha256 = record.get("file_sha256")
            staged_sha256 = (
                raw_sha256.strip().lower()
                if isinstance(raw_sha256, str) and len(raw_sha256) == 64
                else ""
            )
            if not re.fullmatch(r"[0-9a-f]{64}", staged_sha256):
                staged_sha256 = ""
            result["local_versions"] = [
                {
                    "version_id": row["id"],
                    "source_kind": row["source_kind"],
                    "classification": row["classification"],
                    "available": bool(row["available"]),
                }
                for row in versions[:self.max_candidates]
            ]
            matched_version = next((
                row for row in versions[:self.max_candidates]
                if staged_path_key
                and staged_sha256
                and row["local_path_key"] == staged_path_key
                and row["file_sha256"].lower() == staged_sha256
            ), None)
            result["has_known_local_version"] = matched_version is not None
            if matched_version is not None:
                result["local_version_status"] = "matched"
                result["matched_local_version_id"] = matched_version["id"]
            elif (
                len(versions) <= self.max_candidates
                and staged_path_key and staged_sha256
            ):
                result["local_version_status"] = "new_or_changed"
            result["competing_replacements"] = self._competing_replacements(
                record, versions[:self.max_candidates],
            )
        if not target_id:
            result.update(status="new_target", reason="no_exact_target_match")
            if include_image_content:
                self._suggest_image_content(
                    catalog, record, release_id, result, cancel_event,
                )
            return result

        if include_lod:
            fingerprints = catalog.image_fingerprints(target_id)
            has_indexed_shape = any(
                item.get("algorithm") == "phash64"
                and item.get("version") == 1
                and item.get("width")
                and item.get("height")
                for item in fingerprints
            )
            if has_indexed_shape:
                candidates = catalog.suggest_lod_candidates(
                    target_id, limit=lod_limit, cancel_event=cancel_event,
                )
                result["lod_candidates"] = [
                    {
                        "texture_id": item["texture_id"],
                        "pcsx2_identifier": item["record"]["pcsx2_identifier"],
                        "file_name": item["record"]["file_name"],
                        "width": item.get("image_info", {}).get("width"),
                        "height": item.get("image_info", {}).get("height"),
                        "confidence": item.get("confidence"),
                        "confidence_score": item.get("confidence_score"),
                        "evidence": item.get("lod_explanation", []),
                        "review_status": "candidate",
                    }
                    for item in candidates[:lod_limit]
                ]
                result["lod_status"] = "candidates" if result["lod_candidates"] else "no_candidates"
            else:
                result["lod_status"] = "insufficient_indexed_fingerprints"
        return result

    def _suggest_image_content(
        self,
        catalog: SQLiteCatalog,
        record: dict[str, Any],
        release_id: str,
        result: dict[str, Any],
        cancel_event: Any,
    ) -> None:
        """Return bounded, transient category hints for a new exact-release target."""
        path = record.get("path") or record.get("local_path")
        if not isinstance(path, str) or not path.strip() or len(path) > 4096:
            result["image_content_status"] = "local_image_unavailable"
            return
        try:
            from image_fingerprints import fingerprint_file, suggest_image_content

            fingerprint = fingerprint_file(path.strip())
        except (OSError, ValueError):
            result["image_content_status"] = "local_image_unavailable"
            return
        if cancel_event is not None and cancel_event.is_set():
            raise ScanEvidenceCancelled("Catalog evidence request cancelled.")
        folder = record.get("folder")
        components = (
            [part.strip() for part in re.split(r"[/\\]", folder) if part.strip()][:32]
            if isinstance(folder, str) and len(folder) <= 4096 else []
        )
        examples = catalog.get_confirmed_image_content_examples(release_id, limit=64)
        suggestions = suggest_image_content(
            fingerprint,
            folder_components=components,
            confirmed_examples=examples,
            release_id=release_id,
        )
        if cancel_event is not None and cancel_event.is_set():
            raise ScanEvidenceCancelled("Catalog evidence request cancelled.")
        result["image_content_suggestions"] = [
            {
                key: item[key]
                for key in (
                    "category_id", "confidence", "evidence", "status",
                    "entity_name", "entity_type", "role", "usage_context",
                    "visual_matches",
                )
                if key in item
            }
            for item in suggestions[:self.max_candidates]
        ]
        result["image_content_status"] = (
            "candidates" if result["image_content_suggestions"] else "no_candidates"
        )

    def _competing_replacements(
        self,
        staged_record: dict[str, Any],
        versions: list[Any],
    ) -> list[dict[str, Any]]:
        if str(staged_record.get("source_kind") or "").casefold() != "replacement":
            return []
        staged_hashes = {}
        for name in ("file_sha256", "decoded_pixel_hash", "rgb_hash", "alpha_hash"):
            raw = staged_record.get(name)
            staged_hashes[name] = (
                raw.strip().lower() if isinstance(raw, str) and len(raw) <= 128 else ""
            )
        evidence = []
        for version in versions:
            if version["classification"] != "replacement":
                continue
            known_content = [
                field for field in ("file_sha256", "decoded_pixel_hash", "rgb_hash", "alpha_hash")
                if staged_hashes[field] and version[field]
            ]
            if not known_content:
                continue
            if staged_hashes["file_sha256"] and version["file_sha256"]:
                if staged_hashes["file_sha256"] == version["file_sha256"].lower():
                    continue
                differing = ["file_sha256"]
            else:
                differing = [
                    field for field in known_content
                    if staged_hashes[field] != version[field].lower()
                ]
            if differing:
                evidence.append({
                    "version_id": version["id"],
                    "classification": "replacement",
                    "content_evidence": differing,
                    "review_status": "potential_conflict",
                })
                if len(evidence) >= self.max_candidates:
                    break
        return evidence


def inspect_catalog_evidence(
    catalog_filename: str | Path,
    staged_cards: Iterable[dict[str, Any]],
    *,
    include_lod: bool = False,
    include_image_content: bool = False,
    page_size: int = _MAX_PAGE_SIZE,
    candidate_limit: int = 20,
    cancel_event: Any = None,
    progress_callback: Any = None,
) -> list[dict[str, Any]]:
    """Convenience function for one bounded worker request."""
    return ScanCatalogEvidence(
        catalog_filename,
        max_page_size=page_size,
        max_candidates=candidate_limit,
    ).inspect_page(
        staged_cards, include_lod=include_lod,
        include_image_content=include_image_content,
        lod_limit=candidate_limit,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
    )
